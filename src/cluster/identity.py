"""Who is calling a session verb (design 2.2, 3.7)

A session cannot be trusted to state its own role. PreToolUse writes a `verb_calls` record
(`tool_use_id`, the payload's real Claude `session_id`, `CLUSTER_SESSION` from the hook's own
environment, the command) before an allowed `cluster` command runs. The verb then:

1. takes every unconsumed record from the last `RECORD_WINDOW_S` seconds whose shell-split
   command, past the program word, equals the verb's own argv;
2. none or several: refused (several means two sessions ran the identical command within
   the window; the caller retries). The process's own `CLUSTER_SESSION` never picks a record
   or names a caller: under `--bg` a session's process environment is not a trustworthy
   source. It only detects a mismatch: set and different from the record's session, the call
   is refused (`forged_session`);
3. consumes it by compare-and-set (`consumed_at IS NULL`), so a record serves one call: a
   replay finds nothing;
4. takes identity and role from the `sessions` row the record names, which must be live and,
   once adopted, carry the record's Claude session id (a forked copy does not).

No record at all: a process with any `CLUSTER_*` session name in its environment runs inside
a session (or pretends to) and is refused; one without is the user or the thin client, and
only verbs with a client form (`answer`, `send`) accept it. Every refusal is exit 1 with one
JSON object and a `guard_refused` event (rule `verb_*`, no command text). A session that
unsets its environment and runs a verb from a script is not stopped (design 6).
"""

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


def _find(conn: sqlite3.Connection, argv: Sequence[str], env: Mapping[str, str],
          now: float) -> sqlite3.Row | None:
    rows = conn.execute(
        "SELECT * FROM verb_calls WHERE consumed_at IS NULL AND created_at >= ?"
        " ORDER BY created_at", (now - RECORD_WINDOW_S,)).fetchall()
    matches = [r for r in rows if _argv_of(r["command"]) == list(argv)]
    if len(matches) > 1:
        raise VerbError("ambiguous_verb_record",
                        detail="several sessions ran this exact command just now; retry")
    return matches[0] if matches else None


def has_record(conn: sqlite3.Connection, verb: str, argv: Sequence[str],
               now: float | None = None) -> bool:
    """Whether a verb record matches this call (read only: decides which handler runs)"""
    ts = db.now() if now is None else now
    rows = conn.execute("SELECT command FROM verb_calls WHERE consumed_at IS NULL AND"
                        " created_at >= ?", (ts - RECORD_WINDOW_S,)).fetchall()
    return any(_argv_of(r["command"]) == [verb, *argv] for r in rows)


def authenticate(conn: sqlite3.Connection, verb: str, argv: Sequence[str],
                 env: Mapping[str, str], *, client_ok: bool = False,
                 now: float | None = None) -> Caller:
    """The caller of `cluster <verb> <argv...>`; consumes its verb record. Raises VerbError
    (exit 1) for a call that cannot be authenticated, after recording it"""
    ts = db.now() if now is None else now
    full = [verb, *argv]
    session_id: str | None = None
    refusal: VerbError | None = None
    caller: Caller | None = None
    try:
        with db.write(conn):
            rec = _find(conn, full, env, ts)
            if rec is None:
                if client_ok and not in_session(env):
                    return CLIENT_CALLER
                raise VerbError("no_verb_record", detail="no hook record for this call: run "
                                "it as one simple command from the Bash tool")
            session_id = rec["session_id"]
            cur = conn.execute("UPDATE verb_calls SET consumed_at = ? WHERE tool_use_id = ?"
                               " AND consumed_at IS NULL", (ts, rec["tool_use_id"]))
            if cur.rowcount != 1:
                raise VerbError("no_verb_record", detail="the hook record was already used")
            row = conn.execute("SELECT * FROM sessions WHERE session_id = ?",
                               (session_id,)).fetchone()
            # the record stays consumed (committed) whatever follows: a replay finds nothing
            hint = env.get("CLUSTER_SESSION")
            if hint and hint != session_id:
                refusal = VerbError("forged_session", session_id=session_id,
                                    detail="the process names another session than its record")
            elif row is None or row["state"] not in LIVE_SESSION:
                refusal = VerbError("unknown_session", session_id=session_id)
            elif (row["claude_session_id"]
                  and row["claude_session_id"] != rec["claude_session_id"]):
                refusal = VerbError("forged_session", session_id=session_id,
                                    detail="the record's Claude session is not this session's")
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
