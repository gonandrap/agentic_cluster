# cluster hook protocol 1
"""Who is calling a session verb (design 2.2, 3.7)

A session cannot be trusted to state its own role. PreToolUse writes a `verb_calls` record
(`tool_use_id`, the payload's real Claude `session_id`, `CLUSTER_SESSION` from the hook's own
environment, the command) before an allowed `cluster` command runs. The verb then:

1. takes every unconsumed record from the last `RECORD_WINDOW_S` seconds whose shell-split
   command, past the program word, equals the verb's own argv (the candidates), and groups
   them by session: several records of one session are one caller (its own quick retries, a
   second `wait` beside a running one), and the oldest serves;
2. binds the call to a session by the directory it runs in: the live sessions whose recorded
   `cwd` (a lead's or reviewer's clone, a worker's or integrator's worktree) holds the verb's
   working directory most closely own it. When the call runs in such a directory, only those
   sessions' candidates count: two sessions in different clones or worktrees running the
   identical command at the same instant each get their own record, and a process in one
   session's directory never takes another session's record. Outside every session's
   directory (`/tmp`) no session is excluded;
3. none left: refused (`no_verb_record`), and nobody else's record is touched. Candidates of
   several sessions still left (two sessions ran the same command in the same directory, or
   both outside every session's directory): refused (`ambiguous_verb_record`) and every one
   of those candidates is consumed, so a collision costs one retry and never lingers to
   refuse the next call. The process's own `CLUSTER_SESSION` never picks a record or names a
   caller: under `--bg` a session's process environment is not a trustworthy source. It only
   detects a mismatch: set and different from the record's session, the call is refused
   (`forged_session`);
4. consumes it by compare-and-set (`consumed_at IS NULL`), so a record serves one call: a
   replay finds nothing;
5. takes identity and role from the `sessions` row the record names, which must be live and,
   once adopted, carry the record's Claude session id (a forked copy does not).

A call refused before it authenticates (bad arguments, `--help`) consumes the record it would
have taken the same way (`discard`): no exit path leaves a record behind to collide with.
No record at all: a process with any `CLUSTER_*` session name in its environment runs inside
a session (or pretends to) and is refused; one without is the user or the thin client, and
only verbs with a client form (`answer`, `send`) accept it. Every refusal is exit 1 with one
JSON object and a `guard_refused` event (rule `verb_*`, no command text). A session that
unsets its environment and runs a verb from a script is not stopped (design 6): it can take
another session's record only from outside every session's directory, within the window,
when that session is the only one that just ran that exact command.
"""

import os
import shlex
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from . import db, events
from .errors import VerbError

#: A record older than this does not authenticate anything (3.7)
RECORD_WINDOW_S = 30.0
CLIENT = "client"
#: Environment names that mark a process as running inside a cluster session
SESSION_ENV = ("CLUSTER_SESSION", "CLUSTER_ROLE")
LIVE_SESSION = ("spawning", "working", "idle", "parked")


@dataclass(frozen=True)
class Caller:
    """An authenticated session, or the client (`role == "client"`)"""

    role: str
    session_id: str | None = None
    order_id: str | None = None
    task_id: str | None = None
    parent_session_id: str | None = None
    tool_use_id: str | None = None

    @property
    def is_client(self) -> bool:
        return self.role == CLIENT

    @property
    def name(self) -> str:
        return self.session_id or CLIENT


CLIENT_CALLER = Caller(CLIENT)


def _argv_of(command: str) -> list[str] | None:
    try:
        words = shlex.split(command)
    except ValueError:
        return None
    return words[1:] if words else None


def in_session(env: Mapping[str, str]) -> bool:
    return any(env.get(k) for k in SESSION_ENV)


def record_refusal(conn: sqlite3.Connection, verb: str, rule: str,
                   session_id: str | None = None, now: float | None = None) -> None:
    """`guard_refused` for a refused verb call, best effort (no command text)"""
    try:
        with db.write(conn):
            row = None
            if session_id:
                row = conn.execute("SELECT order_id FROM sessions WHERE session_id = ?",
                                   (session_id,)).fetchone()
            fields = {"session_id": session_id, "tool": f"cluster {verb}", "rule": rule}
            if row is not None:
                events.append_for_order(conn, "guard_refused", row["order_id"], ts=now,
                                        **fields)
            else:
                events.append(conn, "guard_refused", ts=now, **fields)
    except sqlite3.Error:
        pass


def _real(path: str | None) -> str | None:
    if not path or not path.startswith("/"):
        return None
    try:
        return os.path.realpath(path)
    except (OSError, ValueError):
        return None


def _under(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip("/") + "/")


def current_dir() -> str | None:
    """This process's working directory, or None (deleted, unreadable)"""
    try:
        return os.getcwd()
    except OSError:
        return None


def owners(conn: sqlite3.Connection, cwd: str | None) -> set[str]:
    """The live sessions whose directory holds `cwd` most closely (several may share one: a
    lead and its reviewer run in the clone); empty when `cwd` is unknown or in no session's
    directory"""
    here = _real(cwd)
    if here is None:
        return set()
    marks = ",".join("?" * len(LIVE_SESSION))
    best, found = -1, set()
    for r in conn.execute(f"SELECT session_id, cwd FROM sessions WHERE cwd IS NOT NULL AND"
                          f" state IN ({marks})", LIVE_SESSION).fetchall():
        root = _real(r["cwd"])
        if root is None or not _under(here, root):
            continue
        if len(root) > best:
            best, found = len(root), {r["session_id"]}
        elif len(root) == best:
            found.add(r["session_id"])
    return found


def resolve(conn: sqlite3.Connection, argv: Sequence[str], cwd: str | None,
            now: float) -> tuple[sqlite3.Row | None, list[sqlite3.Row]]:
    """The record a call of `argv` run in `cwd` takes (or None), and the candidates it cannot
    tell apart when several sessions are left (then no record). Read only"""
    rows = conn.execute(
        "SELECT * FROM verb_calls WHERE consumed_at IS NULL AND created_at >= ?"
        " ORDER BY created_at, tool_use_id", (now - RECORD_WINDOW_S,)).fetchall()
    groups: dict[tuple[str | None, str | None], list[sqlite3.Row]] = {}
    for r in rows:
        if _argv_of(r["command"]) == list(argv):
            groups.setdefault((r["session_id"], r["claude_session_id"]), []).append(r)
    if not groups:
        return None, []
    own = owners(conn, cwd)
    if own:
        # the call runs in these sessions' directory: no other session's record is its own
        groups = {k: v for k, v in groups.items() if k[0] in own}
    if not groups:
        return None, []
    if len(groups) == 1:
        return next(iter(groups.values()))[0], []
    return None, [r for v in groups.values() for r in v]


def _consume(conn: sqlite3.Connection, recs: Sequence[sqlite3.Row], now: float) -> int:
    n = 0
    for r in recs:
        n += conn.execute("UPDATE verb_calls SET consumed_at = ? WHERE tool_use_id = ? AND"
                          " consumed_at IS NULL", (now, r["tool_use_id"])).rowcount
    return n


def discard(conn: sqlite3.Connection, verb: str, argv: Sequence[str], *,
            cwd: str | None = None, now: float | None = None) -> None:
    """A call refused before it authenticates (bad arguments, `--help`): consume the record it
    would have taken, or the candidates it could not tell apart, so nothing is left to collide
    with a later call. Best effort: never raises"""
    ts = db.now() if now is None else now
    try:
        with db.write(conn):
            rec, ambiguous = resolve(conn, [verb, *argv],
                                     current_dir() if cwd is None else cwd, ts)
            _consume(conn, [rec] if rec is not None else ambiguous, ts)
    except (sqlite3.Error, VerbError):
        pass


def has_record(conn: sqlite3.Connection, verb: str, argv: Sequence[str],
               now: float | None = None) -> bool:
    """Whether a verb record matches this call (read only: decides which handler runs)"""
    ts = db.now() if now is None else now
    rows = conn.execute("SELECT command FROM verb_calls WHERE consumed_at IS NULL AND"
                        " created_at >= ?", (ts - RECORD_WINDOW_S,)).fetchall()
    return any(_argv_of(r["command"]) == [verb, *argv] for r in rows)


def authenticate(conn: sqlite3.Connection, verb: str, argv: Sequence[str],
                 env: Mapping[str, str], *, client_ok: bool = False,
                 now: float | None = None, cwd: str | None = None) -> Caller:
    """The caller of `cluster <verb> <argv...>` run in `cwd` (default: this process's working
    directory); consumes its verb record. Raises VerbError (exit 1) for a call that cannot be
    authenticated, after recording it"""
    ts = db.now() if now is None else now
    here = current_dir() if cwd is None else cwd
    full = [verb, *argv]
    session_id: str | None = None
    refusal: VerbError | None = None
    caller: Caller | None = None
    try:
        with db.write(conn):
            rec, ambiguous = resolve(conn, full, here, ts)
            if ambiguous:
                # committed with the refusal: a collision costs one retry, never a lingering
                # record that refuses the next identical call too
                _consume(conn, ambiguous, ts)
                refusal = VerbError("ambiguous_verb_record",
                                    detail="several sessions ran this exact command in the "
                                           "same directory just now; retry")
            elif rec is None:
                if client_ok and not in_session(env):
                    return CLIENT_CALLER
                raise VerbError("no_verb_record", detail="no hook record for this call: run "
                                "it as one simple command from the Bash tool")
            else:
                session_id = rec["session_id"]
                if _consume(conn, [rec], ts) != 1:
                    raise VerbError("no_verb_record", detail="the hook record was already used")
                row = conn.execute("SELECT * FROM sessions WHERE session_id = ?",
                                   (session_id,)).fetchone()
                # the record stays consumed (committed) whatever follows: a replay finds nothing
                hint = env.get("CLUSTER_SESSION")
                if hint and hint != session_id:
                    refusal = VerbError("forged_session", session_id=session_id,
                                        detail="the process names another session than its "
                                               "record")
                elif row is None or row["state"] not in LIVE_SESSION:
                    refusal = VerbError("unknown_session", session_id=session_id)
                elif (row["claude_session_id"]
                      and row["claude_session_id"] != rec["claude_session_id"]):
                    refusal = VerbError("forged_session", session_id=session_id,
                                        detail="the record's Claude session is not this "
                                               "session's")
                else:
                    caller = Caller(role=row["role"], session_id=session_id,
                                    order_id=row["order_id"], task_id=row["task_id"],
                                    parent_session_id=row["parent_session_id"],
                                    tool_use_id=rec["tool_use_id"])
        if refusal is not None:
            raise refusal
        assert caller is not None
        return caller
    except VerbError as exc:
        record_refusal(conn, verb, f"verb_{exc.error}", session_id, ts)
        raise


def require_role(conn: sqlite3.Connection, caller: Caller, verb: str,
                 allowed: Sequence[str], now: float | None = None) -> None:
    if caller.role not in allowed:
        record_refusal(conn, verb, "verb_role", caller.session_id, now)
        raise VerbError("role_refused", role=caller.role, verb=verb, allowed=sorted(allowed))

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
