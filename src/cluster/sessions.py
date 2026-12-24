# cluster hook protocol 1
"""Sessions: starting, resuming, stopping and observing the Claude Code background sessions a
cluster runs (design 3.2, 3.4, 2.4 "Session"; build step 8)

Built to the step 6 measurements (`docs/probes/2026-12-04-step6-real-cli.md`, CLI 2.1.337):

- **Spawn** is `claude --bg -n <name> <harness.compose flags> -- <prompt>` in a trusted
  directory, with the composed `--settings` file. The row (state `spawning`, its unique `name`)
  is committed before the CLI runs, and exactly one caller **claims** the start: a
  compare-and-set of `stalled_at` from NULL to the claim's time on a row with no Claude id
  (nothing else writes `stalled_at` before the ids are recorded, and recording clears it). Only
  the winner runs the CLI; a loser returns the row. Reconcile adopts an unrecorded start by
  name, and judges a claimed one only after `CLAIM_HOLD_S` (longer than the CLI timeout plus
  the roster wait), so a crash at any point never doubles a session. Names are
  `<cluster_id>-<role>-<task_id or lead>-<n>` (design 3.1), `n` counting the sessions the order
  had for that role and task; `roster.NAME_PREFIX` is the one filter for them.
- **No `CLUSTER_*` in any process environment.** Every `claude` call (start, resume, stop, rm,
  agents) runs in the caller's environment less `harness.SCRUB_ENV`, which covers `CLUSTER_*`:
  a call that finds no daemon starts one, the daemon keeps that environment and every `--bg`
  session it hosts later inherits it, the user's own included (Jarvis OS issue 1869). The
  identity travels only in the settings file: its `env` and the hook command
  (`cluster hook --home <home> --session <id>`). For the same reason the scrub list cannot be
  relied on once a daemon runs: a session takes the environment of whichever client started
  the daemon, not this call's.
- **Resume**: `claude --bg --resume <id> -- <message>`, bare, for a session the roster still
  has; any flag on such a resume starts a copy that reuses the name. A `working` session with a
  live process is refused (`SessionBusy`). The guards (3.4): 1. not in the roster: resume once
  with the full flag set and check the session id the roster then shows is the stored one; a
  different one is a copy: stopped and removed, `lost` (`fork_on_resume`); 2. saved
  `respawnFlags` without `--settings <our file>`: refused, `lost`; 3. a live process, or one
  gone without our stop: `claude stop` and wait until the pid is gone; 4. a printed short id
  that differs (a copy): the copy is stopped and removed, `lost` (`forked`).
- **Never `lost` while it may run.** A start that failed after the CLI ran, a failed role
  check, a copy: the session is stopped and removed (by short id, else by exact name) and
  `lost` only once the roster no longer lists it. Otherwise the row is **abandoned**
  (`respawns = ABANDONED`, state kept, an event) and every reconcile retries the stop.
- **Liveness** comes from the roster row's `pid` key and that process being alive
  (`roster.Row.alive`), never from the classifier's `state`.
- **The CLI restarts a killed session itself**, same id, about 16 s later, and re-runs the
  interrupted command; `reconcile_one` waits `restart_window` (default 60 s) from when it first
  saw the session without a process before a guarded resume, which would otherwise `claude stop`
  the CLI's own restart.
- **Stalled and blocked** are reported, not acted on: `working` with no hook activity for
  `STALL_S` (a lead in an unfinished `cluster wait` excepted), or the roster saying `blocked`
  for `BLOCKED_WINDOW_S`: `stalled_at` is set and one `stalled` event names the reason. A
  worker resting after its PR merged (`reopen.resting`) is never flagged, nor resumed after
  an interruption: only a reopen wakes it.
- **The role must take effect**: a missing agent definition starts silently with the default
  prompt. `check_agent` compares the first hook payload's `agent_type` with `cluster-<role>`
  and stops the session (`lost`, reason `agent_missing`) otherwise.

**Vendors** (docs/vendors.md): every CLI call goes through the adapter of the row's `vendor`
(`vendors.of`): start, resume, stop, remove, the roster, trust, composition. Teardown (stop,
remove, an abandoned row's retry) uses `vendors.for_teardown`: a row whose vendor this install
cannot run has nothing running here, and still ends. The functions here named for `claude`
(`_claude`, `stop_process`, `remove_process`, `saved_flags`) are the Claude adapter's
primitives.

Every state change goes through `machines.move_session` inside `db.write`; other columns are
plain updates. Nothing here decides what a lost session means for its task or order: that is
the supervisor's (step 9).
"""

import json
import os
import re
import shutil
import sqlite3
import subprocess
import time
from collections.abc import Callable, Mapping, MutableMapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import (
    db,
    events,
    harness,
    ids,
    integrity,
    layout,
    machines,
    orderwait,
    prepush,
    resources,
    roster,
    transcript,
    units,
    vendors,
)
from .errors import Busy, StateChanged, VerbError
from .orders import order_row, role_subcluster, role_value, validation_contract_of

#: Seconds a session without a process that we did not stop gets to come back by itself
#: (step 6: the CLI restarted a killed session about 16 s later)
#: A model name a task may ask for: letters, digits and `.-_[]`
MODEL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._\[\]-]{0,99}")
RESTART_WINDOW_S = 60.0
#: Seconds a `spawning` row may have no roster entry before it is respawned (design 3.2)
SPAWN_TIMEOUT_S = 60.0
#: A `spawning` row with no roster entry is respawned once, then `lost` (design 3.2)
SPAWN_RESPAWNS = 1
#: How long `claude stop` may take for the process to be gone
STOP_WAIT_S = 30.0
#: How long a started session may take to appear in the roster
APPEAR_WAIT_S = 15.0
CLI_TIMEOUT_S = 120
#: A claimed start is not judged before its CLI call and roster wait could have ended
CLAIM_HOLD_S = CLI_TIMEOUT_S + APPEAR_WAIT_S + 15.0
#: `working` with no hook activity this long is stalled (design 3.2)
STALL_S = 30 * 60.0
#: The roster saying `blocked` this long is reported
BLOCKED_WINDOW_S = 60.0
#: `respawns` of an abandoned row: what may run under it must be stopped before it is `lost`
ABANDONED = -1
#: `--bg` reads no stdin; a longer prompt goes by its file under `prompts/`
PROMPT_ARGV_LIMIT = 64 * 1024
INTERRUPTED = "You were interrupted; continue."
MAILBOX_HEADER = "Messages for you through the cluster mailbox:"
TERMINAL = machines.SESSION.terminal
#: Roles run in the clone (cwd) and on the cluster branch; the others in a task worktree
CLONE_ROLES = ("lead", "reviewer")
#: States a resting worker is woken from by a reopen (design 3.11)
REOPEN_STATES = ("idle", "parked", "working")

_BACKGROUNDED = re.compile(r"backgrounded\s+·\s+([0-9a-f]{6,})")
_NOT_TRUSTED = re.compile(r"Workspace not trusted", re.IGNORECASE)
#: As Jarvis OS `claude_cli.usage_limit`: the word "limit" and then a reset, or the legacy shape
_LIMIT = re.compile(r"usage limit reached|\blimits?\b.{0,60}?\bresets?\b",
                    re.IGNORECASE | re.DOTALL)
#: As Jarvis OS `claude_cli.auth_failure`
_AUTH = re.compile(r"^\s*(?:Failed to authenticate|OAuth (?:token|session) expired"
                   r"|Login expired|Please run /login|Invalid API key|API Error: 401)",
                   re.IGNORECASE | re.MULTILINE)


# -- errors: each is its own contract error code, and the event's `reason`


class SessionError(VerbError):
    """A session operation refused or failed; `error` names why"""

    code = "session_failed"

    def __init__(self, detail: str = "", **fields: Any) -> None:
        super().__init__(self.code, detail=detail[:500], **fields)
        self.detail = detail


class StartFailed(SessionError):
    code = "start_failed"


class WorkspaceNotTrusted(StartFailed):
    code = "workspace_not_trusted"


class UsageLimit(StartFailed):
    code = "usage_limit"


class AuthFailed(StartFailed):
    code = "auth_failed"


class CliMissing(StartFailed):
    code = "cli_missing"


class VendorMissing(StartFailed):
    """The session's vendor has no adapter on this install: nothing could run it"""

    code = "unknown_vendor"


class DuplicateName(SessionError):
    code = "duplicate_name"


class ResumeRefused(SessionError):
    code = "resume_refused"


class ResumeForked(SessionError):
    code = "resume_forked"


class SessionBusy(SessionError):
    """Only an idle, parked or stopped session is resumed"""

    code = "session_busy"


class StopFailed(SessionError):
    code = "stop_failed"


class FuseTripped(SessionError):
    """A new session would pass the order's safety fuse (`commands_apply.fuse_over`): nothing
    is recorded or started; the `fuse` stage pauses the order (`ceiling`)"""

    code = "fuse_tripped"


def classify(text: str, returncode: int | None = None) -> StartFailed:
    """The named error for a CLI start or resume that failed with `text` on its output"""
    if returncode == 127:
        return CliMissing(text or "claude: command not found")
    if _NOT_TRUSTED.search(text):
        return WorkspaceNotTrusted(text)
    if _LIMIT.search(text):
        return UsageLimit(text)
    if _AUTH.search(text):
        return AuthFailed(text)
    return StartFailed(text or f"claude exited {returncode}")


# -- the CLI


def _claude(args: Sequence[str], cwd: Path | str | None, env: Mapping[str, str],
            timeout: float = CLI_TIMEOUT_S, *, cluster_home: str | Path | None = None,
            guard: Any = None) -> subprocess.CompletedProcess[str]:
    """One `claude` call. A `--bg` call (a start or resume, which starts the Claude Code
    daemon when none runs) made from inside a cluster unit runs in a transient scope of its
    own (`units.scope_prefix`), so a stop of the unit never kills the daemon and its sessions;
    a scope that cannot be made runs the call plain, once. `PATH` is always filtered through
    `harness.safe_path` before looking up `claude` so neither a session nor any daemon this
    call starts inherits or executes from writable, relative, cluster-home, or temp PATH
    entries."""
    head = list(args[:list(args).index("--")] if "--" in args else args)
    ch = cluster_home if cluster_home is not None else layout.home_dir()
    run_env = dict(env)
    filtered = os.pathsep.join(harness.safe_path(
        run_env.get("PATH", os.defpath), guard, ch, harness.tmp_roots(env)))
    run_env["PATH"] = filtered
    if not filtered or shutil.which("claude", path=filtered) is None:
        raise CliMissing("claude is not on PATH")
    argv = ["claude", *args]
    res_prefix: list[str] = []
    prefix: list[str] = []
    unscoped: str | None = None
    if "--bg" in head:
        res_prefix = resources.workload_scope_prefix(ch, kind="claude")
        if res_prefix:
            prefix = res_prefix
        else:
            prefix, unscoped = units.scope_prefix()
    if unscoped is not None:
        _unscoped(unscoped, "systemd-run is not on PATH", home=Path(ch))
    try:
        if prefix:
            try:
                p = subprocess.run([*prefix, *argv], cwd=cwd, env=run_env,
                                   capture_output=True, text=True, timeout=timeout)
                if not units.scope_failed(p.returncode, p.stderr):
                    units.note_scoped(Path(ch))
                    if res_prefix:
                        resources.note_enforced_scope(ch)
                    return p
                why = (p.stderr or "").strip().splitlines()[0] if p.stderr.strip() else "failed"
            except FileNotFoundError:
                why = "systemd-run went away"
            if res_prefix:
                resources.note_unenforced(ch, f"systemd-run failed: {why}")
                unit = units.own_unit()
                if unit is not None:
                    _unscoped(unit, f"no scope: {why}", home=Path(ch))
            else:
                # the call runs plain: loudly, a daemon it starts dies with this unit's next stop
                _unscoped(units.own_unit() or "unknown", f"no scope: {why}", home=Path(ch))
        return subprocess.run(argv, cwd=cwd, env=run_env, capture_output=True,
                              text=True, timeout=timeout)
    except FileNotFoundError as e:
        raise CliMissing("claude is not on PATH") from e
    except subprocess.TimeoutExpired as e:
        raise StartFailed(f"claude {' '.join(args[:2])} took over {timeout} s") from e


def _unscoped(unit: str, reason: str, home: Path | None = None) -> None:
    """A `--bg` call runs without a scope inside `unit`: loudly, never raising. The record
    `cluster doctor` reports (`units.note_unscoped`) and one `claude_unscoped` event"""
    units.note_unscoped(unit, reason, home=home)
    try:
        db_file = layout.home_dir(home) / "cluster.db"
        if not db_file.is_file():
            return
        conn = db.connect(db_file)
        try:
            with db.write(conn):
                events.append(conn, "claude_unscoped", unit=unit, reason=reason[:300])
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 - the record stands; the call itself goes on
        pass


def _base_env(env: Mapping[str, str] | None) -> dict[str, str]:
    """The environment of every `claude` call: the caller's (default: ours) less the scrub
    list, so never a `CLUSTER_*` name: a call that starts the daemon hands it this environment
    for every session it hosts later (see the module docstring)"""
    return harness.scrub_env(os.environ if env is None else env)


def short_id_of(output: str) -> str | None:
    """The short id `claude --bg` prints (`backgrounded · <short> · <name>`)"""
    m = _BACKGROUNDED.search(output or "")
    return m.group(1) if m else None


def saved_flags(short_id: str, env: Mapping[str, str] | None = None) -> list[str] | None:
    """`respawnFlags` from `<claude config>/jobs/<short>/state.json`; None without job state"""
    e = _base_env(env)
    root = Path(e.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude").expanduser()
    try:
        flags = json.loads((root / "jobs" / short_id / "state.json").read_text())["respawnFlags"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return [str(f) for f in flags] if isinstance(flags, list) else None


def carries_settings(flags: Sequence[str] | None, settings_path: str) -> bool:
    flags = list(flags or [])
    return any(a == "--settings" and b == settings_path
               for a, b in zip(flags, flags[1:], strict=False))


def _wait_appear(v: vendors.Vendor, short: str, env: Mapping[str, str],
                 wait: float) -> roster.Row | None:
    deadline = time.monotonic() + wait
    while True:
        row = roster.by_short(v.roster(env), short)
        if row is not None or time.monotonic() >= deadline:
            return row
        time.sleep(0.1)


def stop_process(short: str, env: Mapping[str, str] | None = None,
                 wait: float = STOP_WAIT_S) -> bool:
    """`claude stop <short>`, then wait until the roster row has no live pid and the pid it had
    is gone; True when it is (also when the CLI no longer knows the session)"""
    e = _base_env(env)
    before = roster.by_short(roster.list_all(e), short)
    if before is None:
        return True
    _claude(["stop", short], None, e)  # an error is judged by the roster below
    deadline = time.monotonic() + wait
    while True:
        now = roster.by_short(roster.list_all(e), short)
        if (now is None or not now.alive) and not roster.pid_alive(before.pid):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.1)


def remove_process(short: str, env: Mapping[str, str] | None = None) -> bool:
    """`claude rm <short>`; True when it is gone from the roster"""
    e = _base_env(env)
    if roster.by_short(roster.list_all(e), short) is None:
        return True
    _claude(["rm", short], None, e)
    return roster.by_short(roster.list_all(e), short) is None


# -- rows


def session_row(conn: sqlite3.Connection, session_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
    if row is None:
        raise VerbError("unknown_session", session_id=session_id)
    return row


def session_name(cluster_id: str, role: str, task_id: str | None, n: int) -> str:
    return f"{cluster_id}-{role}-{task_id or 'lead'}-{n}"


def _lose(conn: sqlite3.Connection, session_id: str, reason: str, now: float | None = None, *,
          home: Path | None = None, **fields: Any) -> sqlite3.Row | None:
    """Move a non-terminal session to `lost` with `reason` on its event; None if it already
    was terminal"""
    with db.write(conn):
        row = session_row(conn, session_id)
        if row["state"] in TERMINAL:
            return None
        moved = machines.move_session(conn, session_id, row["state"], "lost",
                                      fields={"reason": reason, **fields}, now=now)
    count_final_usage(conn, session_id, home=home)
    return moved


def _abandon(conn: sqlite3.Connection, session_id: str, reason: str, *,
             home: Path | None = None, **fields: Any) -> None:
    """Mark a row whose session could not be confirmed gone: reconcile retries the stop and
    only then moves it to `lost` (state kept meanwhile; one event)"""
    with db.write(conn):
        row = session_row(conn, session_id)
        if row["state"] in TERMINAL or row["respawns"] == ABANDONED:
            return
        conn.execute("UPDATE sessions SET respawns = ? WHERE session_id = ?",
                     (ABANDONED, session_id))
        events.append_for_order(conn, "session", row["order_id"], session_id=session_id,
                                role=row["role"], task_id=row["task_id"],
                                parent_session_id=row["parent_session_id"], state=row["state"],
                                model=row["model"], transcript_path=row["transcript_path"],
                                reason=reason, abandoned=True, **fields)
    count_final_usage(conn, session_id, home=home)


def _stop_remove(row: sqlite3.Row, shorts: Sequence[str] | None, env: Mapping[str, str],
                 wait: float) -> bool:
    """`claude stop` and `claude rm` the given short ids (None: every roster session with the
    row's exact name); True once the roster lists none of them. A vendor this install has no
    adapter for runs nothing here: True"""
    v = vendors.for_teardown(row)
    if v is None:
        return True
    by_name = shorts is None
    if shorts is None:
        shorts = [r.short_id for r in roster.by_name(v.roster(env), row["name"])]
    for short in shorts:
        v.stop(short, env, wait)
        v.remove(short, env)
    after = v.roster(env)
    if any(roster.by_short(after, short) is not None for short in shorts):
        return False
    return not (by_name and roster.by_name(after, row["name"]))


def _finish_off(conn: sqlite3.Connection, session_id: str, reason: str, *,
                shorts: Sequence[str] | None = None, env: Mapping[str, str],
                wait: float = STOP_WAIT_S, now: float | None = None, home: Path | None = None,
                **fields: Any) -> bool:
    """Stop and remove what may run for the row (`shorts`, else its recorded short id, else
    its exact name), then `lost` with `reason` once the roster no longer lists it; else the row
    is abandoned for reconcile to retry. True when it is gone."""
    row = session_row(conn, session_id)
    if shorts is None and row["short_id"]:
        shorts = [row["short_id"]]
    try:
        gone = _stop_remove(row, shorts, env, wait)
    except (roster.RosterError, SessionError):
        gone = False
    if gone:
        _lose(conn, session_id, reason, now, home=home, **fields)
    else:
        _abandon(conn, session_id, reason, home=home, **fields)
    return gone


def _claim(conn: sqlite3.Connection, session_id: str, now: float | None = None, *,
           after: float | None = None, respawns: int | None = None) -> bool:
    """Win the right to run the CLI for an unrecorded row: compare-and-set `stalled_at` (the
    claim's time) from `after`; with `respawns`, a respawn: that count goes up by one. Exactly
    one caller wins."""
    ts = db.now() if now is None else now
    sql = ("UPDATE sessions SET stalled_at = ?{bump} WHERE session_id = ?"
           " AND claude_session_id IS NULL AND respawns >= 0 AND stalled_at IS ?"
           " AND state NOT IN ('ended', 'lost'){guard}")
    args: list[Any] = [ts, session_id, after]
    if respawns is None:
        sql = sql.format(bump="", guard="")
    else:
        sql = sql.format(bump=", respawns = respawns + 1", guard=" AND respawns = ?")
        args.append(respawns)
    with db.write(conn):
        return conn.execute(sql, args).rowcount == 1


def _record_ids(conn: sqlite3.Connection, session_id: str, entry: roster.Row) -> sqlite3.Row:
    """Adopt a roster entry: its ids go on a live, unabandoned row, once; the claim clears"""
    with db.write(conn):
        conn.execute("UPDATE sessions SET claude_session_id = ?, short_id = ?, stalled_at = NULL"
                     " WHERE session_id = ? AND claude_session_id IS NULL AND respawns >= 0"
                     " AND state NOT IN ('ended', 'lost')",
                     (entry.session_id, entry.short_id, session_id))
        row = session_row(conn, session_id)
    if row["claude_session_id"] != entry.session_id:
        raise StateChanged(row["state"])
    return row


# -- paths and composition


def settings_path(cluster_id: str, session_id: str, home: Path | None = None) -> Path:
    return layout.cluster_dir(cluster_id, home) / "settings" / f"{session_id}.json"


def prompt_path(cluster_id: str, session_id: str, home: Path | None = None) -> Path:
    return layout.cluster_dir(cluster_id, home) / "prompts" / f"{session_id}.md"


def _bundle(ref: str | None, home: Path | None) -> harness.Bundle:
    return harness.load(harness.bundle_dir(layout.home_dir(home), ref or harness.DEFAULT_REF))


def _task(conn: sqlite3.Connection, task_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
    if row is None:
        raise VerbError("unknown_task", task_id=task_id)
    return row


def _where(conn: sqlite3.Connection, order: sqlite3.Row, role: str, task_id: str | None,
           home: Path | None, *, session_id: str | None = None) -> tuple[Path, str]:
    """The session's expected cwd and CLUSTER_BRANCH, derived from layout and verified."""
    cid = order["cluster_id"]
    if role not in harness.ROLES:
        integrity.record_refusal(conn, "session_role_invalid", order_id=order["order_id"],
                                 session_id=session_id, role=role)
        raise integrity.StoreIntegrityError("session_role_invalid",
                                            f"unknown role {role!r} on session {session_id}",
                                            order_id=order["order_id"], session_id=session_id,
                                            role=role)
    if role in CLONE_ROLES:
        if role == "lead" and task_id is not None:
            integrity.record_refusal(conn, "session_role_mismatch", order_id=order["order_id"],
                                     session_id=session_id, role=role, task_id=task_id)
            raise integrity.StoreIntegrityError(
                "session_role_mismatch",
                f"lead session {session_id} must not carry task_id {task_id!r}",
                order_id=order["order_id"], session_id=session_id, role=role, task_id=task_id)
        return layout.clone_dir(cid, home), layout.cluster_branch(cid, order["default_branch"])
    if task_id is None:
        integrity.record_refusal(conn, "session_task_missing", order_id=order["order_id"],
                                 session_id=session_id, role=role)
        raise integrity.StoreIntegrityError("session_task_missing",
                                            f"{role} session {session_id} has no task_id",
                                            order_id=order["order_id"], session_id=session_id,
                                            role=role)
    task = _task(conn, task_id)
    if task["order_id"] != order["order_id"]:
        integrity.record_refusal(conn, "task_order_mismatch", order_id=order["order_id"],
                                 session_id=session_id, task_id=task_id,
                                 task_order_id=task["order_id"])
        raise integrity.StoreIntegrityError(
            "task_order_mismatch",
            f"task {task_id} belongs to order {task['order_id']!r}, not {order['order_id']!r}",
            order_id=order["order_id"], session_id=session_id, task_id=task_id)
    integrity.verify_task(conn, task, home=home, session_id=session_id)
    branch = integrity.validate_task_branch(
        task["branch"], cid, task_id, order["default_branch"],
        conn=conn, order_id=order["order_id"], session_id=session_id)
    return layout.task_worktree(cid, task_id, home), branch


def _verify_session(conn: sqlite3.Connection, row: sqlite3.Row, order: sqlite3.Row,
                    home: Path | None) -> tuple[Path, str]:
    """Verify the session's HMAC seal, cross-check its cwd against layout, and validate its
    task seal and branch (for non-clone roles). Returns `(expected_cwd, branch)`."""
    sid = str(row["session_id"])
    if row["order_id"] != order["order_id"]:
        integrity.record_refusal(conn, "session_order_mismatch", order_id=order["order_id"],
                                 session_id=sid, session_order_id=row["order_id"])
        raise integrity.StoreIntegrityError(
            "session_order_mismatch",
            f"session {sid} belongs to order {row['order_id']!r}, not {order['order_id']!r}",
            order_id=order["order_id"], session_id=sid)
    integrity.verify_session(conn, row, home=home)
    expected_cwd, branch = _where(conn, order, row["role"], row["task_id"], home, session_id=sid)
    expected_cwd = integrity.validate_session_cwd(
        row["cwd"], expected_cwd, conn=conn, order_id=order["order_id"], session_id=sid)
    return expected_cwd, branch


def default_prompt(conn: sqlite3.Connection, order: sqlite3.Row, task_id: str | None) -> str:
    """The first prompt: the order's (lead) or the task's (others) title and brief"""
    if task_id is None:
        return f"Order {order['order_id']}: {order['title']}\n\n{order['brief']}"
    task = _task(conn, task_id)
    return f"Task {task_id}: {task['title']}\n\n{task['brief']}"


def _compose(conn: sqlite3.Connection, row: sqlite3.Row, order: sqlite3.Row,
             cluster_bin: str, home: Path | None) -> harness.Composed:
    _, branch = _verify_session(conn, row, order, home)
    bundle = _bundle(row["bundle"], home)
    role = row["role"]
    allow_subcluster = harness.resolve_allow_subcluster(
        bundle.roles[role], role_subcluster(order, role))
    worker_allow_subcluster = (
        harness.resolve_allow_subcluster(
            bundle.roles["worker"], role_subcluster(order, "worker"))
        if role == "lead" else None
    )
    ctx = harness.SessionContext(
        role=role, session_id=row["session_id"], cluster_home=str(layout.home_dir(home)),
        home=str(Path.home()), branch=branch, settings_path=row["settings_path"],
        cluster_bin=cluster_bin, model=row["model"] or order["model"],
        effort=row["effort"] or order["effort"],
        allow_subcluster=allow_subcluster,
        validation_contract=validation_contract_of(order),
        worker_allow_subcluster=worker_allow_subcluster)
    return vendors.of(row).compose(bundle, role, ctx)


def recompose(conn: sqlite3.Connection, session_id: str, *, cluster_bin: str = "cluster",
              env: Mapping[str, str] | None = None, home: Path | None = None) -> None:
    """Write the session's settings file again from the store, before a resume reads it: a
    reopened task's worker runs on the task's new branch (`CLUSTER_BRANCH`, design 3.11). The
    path is the same, so the saved options still carry it (resume guard 2); a live-resume
    holder (`agy`) is stopped first so the resume starts one on the new `launch.json`"""
    row = session_row(conn, session_id)
    order = order_row(conn, row["order_id"])
    _verify_session(conn, row, order, home)
    v = vendors.for_teardown(row)
    if v is not None and v.live_resume and row["short_id"]:
        stop(conn, session_id, env=env, home=home)
    _compose(conn, row, order, cluster_bin, home).write()


def _guard(conn: sqlite3.Connection, row: sqlite3.Row, order: sqlite3.Row,
           config: Path | None, home: Path | None) -> None:
    """Step 5's guard and trust, right before the CLI runs; a repair is reported"""
    clone = layout.clone_dir(order["cluster_id"], home)
    guard = prepush.ensure_guard(clone, home)
    if guard.tampered:
        with db.write(conn):
            events.append_for_order(conn, "guard_refused", order["order_id"],
                                    session_id=row["session_id"], tool=None,
                                    rule="guard_repaired", tampered=guard.tampered)
    vendors.of(order).ensure_trusted(conn, order["order_id"], trust_store=config, home=home)


def spawn_argv(name: str, composed: harness.Composed, prompt_arg: str) -> list[str]:
    """`claude` arguments of a start: never used for a resume"""
    return ["--bg", "-n", name, *composed.flags, "--", prompt_arg]


def resume_argv(claude_session_id: str, message: str) -> list[str]:
    """`claude` arguments of a resume of a session the roster has: bare (step 6: any flag
    forks it)"""
    return ["--bg", "--resume", claude_session_id, "--", message]


def resume_full_argv(claude_session_id: str, name: str, composed: harness.Composed,
                     message: str) -> list[str]:
    """`claude` arguments of guard 1's resume of a session the roster no longer has: the
    spawn's full flag set, so it runs with our settings file again"""
    return ["--bg", "--resume", claude_session_id, "-n", name, *composed.flags, "--", message]


# -- spawn


def spawn(conn: sqlite3.Connection, order_id: str, role: str, task_id: str | None = None, *,
          prompt: str | None = None, parent_session_id: str | None = None,
          cluster_bin: str = "cluster", env: Mapping[str, str] | None = None,
          config: Path | None = None, home: Path | None = None,
          now: float | None = None, model: str | None = None,
          effort: str | None = None) -> sqlite3.Row:
    """Start the order's `role` session (for `task_id`; none for the lead) and return its row.
    `model`/`effort` (a task's `task new --model/--effort`) win over the order's per-role
    value (`--role-model/--role-effort`), which wins over the order's `--model/--effort`, which
    wins over the bundle's role; the effort must be one the order's vendor takes, the model a
    name it could take.

    Idempotent: while the order has a non-terminal session for this role and task, that one is
    returned; only the caller that claims an unrecorded row runs the CLI, so nothing is started
    twice (a loser gets the row as it is; reconcile finishes an abandoned claim). Raises a
    `StartFailed` subclass or `DuplicateName`: the session is then `lost` with that reason, or
    abandoned when what it started could not be confirmed gone (`abandoned: true`)."""
    if role not in harness.ROLES:
        raise VerbError("bad_args", detail=f"unknown role {role!r}")
    if (role == "lead") != (task_id is None):
        raise VerbError("bad_args", detail="the lead has no task; every other role has one")
    order = order_row(conn, order_id)
    v = vendors.of(order)
    why = vendors.effort_refusal(v, effort)
    if why:
        raise VerbError("bad_args", detail=why)
    if model is not None and not v.check_model(model):
        raise VerbError("bad_args", detail=f"bad model name {model!r}")
    if order["state"] in machines.CLUSTER.terminal:
        raise StateChanged(order["state"])
    row = _find_or_insert(conn, order, role, task_id, prompt, parent_session_id, home, now,
                          model=model, effort=effort)
    if row["claude_session_id"] or not _claim(conn, row["session_id"], now):
        return session_row(conn, row["session_id"])
    return _start(conn, row, order, cluster_bin=cluster_bin, env=env, config=config, home=home)


def _find_or_insert(conn: sqlite3.Connection, order: sqlite3.Row, role: str,
                    task_id: str | None, prompt: str | None, parent: str | None,
                    home: Path | None, now: float | None, *, model: str | None = None,
                    effort: str | None = None) -> sqlite3.Row:
    """The live session for (order, role, task), or a new `spawning` row committed with its
    name, settings path and prompt file before anything starts (design 3.2)"""
    cid = order["cluster_id"]
    cwd, _ = _where(conn, order, role, task_id, home)
    if role not in CLONE_ROLES and not cwd.is_dir():
        raise VerbError("no_worktree", task_id=task_id, path=str(cwd))
    text = prompt if prompt is not None else default_prompt(conn, order, task_id)
    bundle = _bundle(order["bundle"], home)
    spec = bundle.roles[role]
    ts = db.now() if now is None else now
    for _ in range(3):  # a concurrent insert of the same name: read again
        with db.write(conn):
            live = conn.execute(
                "SELECT * FROM sessions WHERE order_id = ? AND role = ? AND task_id IS ?"
                " AND state NOT IN ('ended', 'lost') ORDER BY created_at DESC LIMIT 1",
                (order["order_id"], role, task_id)).fetchone()
            if live is not None:
                return live
            from .commands_apply import fuse_over  # the fuse stage's own check

            over = fuse_over(conn, order["order_id"], ts)
            if over is not None:
                raise FuseTripped(f"order {order['order_id']} is at its safety fuse",
                                  order_id=order["order_id"], **over)
            n = conn.execute("SELECT COUNT(*) FROM sessions WHERE order_id = ? AND role = ?"
                             " AND task_id IS ?", (order["order_id"], role, task_id)
                             ).fetchone()[0] + 1
            sid = ids.new_id("session")
            name = session_name(cid, role, task_id, n)
            path = prompt_path(cid, sid, home)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
            seal = integrity.session_seal(sid, order["order_id"], role, task_id, str(cwd),
                                          home=home)
            try:
                conn.execute(
                    "INSERT INTO sessions (session_id, name, order_id, task_id, role,"
                    " parent_session_id, cwd, settings_path, state, bundle, model, effort,"
                    " vendor, created_at, seal)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'spawning', ?, ?, ?, ?, ?, ?)",
                    (sid, name, order["order_id"], task_id, role, parent, str(cwd),
                     str(settings_path(cid, sid, home)), bundle.ref,
                     model or role_value(order, "role_models", role) or order["model"]
                     or vendors.of(order).role_model(spec["model"]),
                     effort or role_value(order, "role_efforts", role) or order["effort"]
                     or spec["effort"], order["vendor"], ts, seal))
            except sqlite3.IntegrityError:
                continue
            row = session_row(conn, sid)
            events.append_for_order(conn, "session", order["order_id"], ts=ts, session_id=sid,
                                    role=role, task_id=task_id, parent_session_id=parent,
                                    state="spawning", model=row["model"], transcript_path=None)
            return row
    raise StateChanged("spawning")


def _prompt_arg(row: sqlite3.Row, cluster_id: str, home: Path | None) -> str:
    path = prompt_path(cluster_id, row["session_id"], home)
    text = path.read_text() if path.exists() else INTERRUPTED
    if len(text.encode()) <= PROMPT_ARGV_LIMIT:
        return text
    return (f"Your full instructions are in {path}: read that whole file first and follow it "
            "exactly as if it were this message.")


def _start(conn: sqlite3.Connection, row: sqlite3.Row, order: sqlite3.Row, *,
           cluster_bin: str, env: Mapping[str, str] | None, config: Path | None,
           home: Path | None) -> sqlite3.Row:
    """Run the CLI for a claimed, unrecorded row, unless the roster already has a session by
    its name (a start that happened but was not recorded): adopt that one"""
    sid = row["session_id"]
    expected_cwd, _ = _verify_session(conn, row, order, home)
    v = _adapter_or_lose(conn, row, home)
    base = _base_env(env)
    if not v.available(base):
        _lose(conn, sid, CliMissing.code, home=home)
        raise CliMissing(f"{v.cli} is not on PATH", session_id=sid)
    composed = _compose(conn, row, order, cluster_bin, home)
    composed.write()
    _guard(conn, row, order, config, home)
    named = roster.by_name(v.roster(base), row["name"])
    if len(named) > 1:
        shorts = [r.short_id for r in named]
        gone = _finish_off(conn, sid, DuplicateName.code, shorts=shorts, env=base, home=home)
        raise DuplicateName(f"{len(named)} roster sessions are named {row['name']}",
                            session_id=sid, short_ids=shorts, abandoned=not gone)
    if named:
        return _record_ids(conn, sid, named[0])
    short: str | None = None
    try:
        short = v.start(row["name"], composed, _prompt_arg(row, order["cluster_id"], home),
                        cwd=str(expected_cwd), env=base)
        entry = _wait_appear(v, short, base, APPEAR_WAIT_S)
        if entry is None:
            raise StartFailed(f"session {short} never appeared in the roster")
    except StartFailed as e:
        # the CLI ran: whatever it may have started is stopped before the row is `lost`
        gone = _finish_off(conn, sid, e.code, shorts=[short] if short else None, env=base,
                           home=home, detail=e.detail[:300])
        e.fields.update(session_id=sid, abandoned=not gone)
        raise
    return _record_ids(conn, sid, entry)


def _adapter_or_lose(conn: sqlite3.Connection, row: sqlite3.Row,
                     home: Path | None) -> vendors.Vendor:
    """The row's adapter; none on this install: nothing could run the session, so it is
    `lost` (`unknown_vendor`) and `VendorMissing` raised"""
    try:
        return vendors.of(row)
    except vendors.UnknownVendor:
        _lose(conn, row["session_id"], VendorMissing.code, home=home, vendor=row["vendor"])
        raise VendorMissing(f"vendor {row['vendor']!r} is not available here",
                            session_id=row["session_id"], reason=VendorMissing.code) from None


# -- the role check


def check_agent(conn: sqlite3.Connection, session_id: str, agent_type: str | None, *,
                env: Mapping[str, str] | None = None, home: Path | None = None) -> bool:
    """Whether the session runs as its role. `agent_type` is the first hook payload's (absent:
    None). Step 6: a definition found nowhere starts silently with the default prompt; such a
    session is stopped and removed (by short id, else by its exact name: the hook can run before
    the ids are recorded) and `lost` (reason `agent_missing`, its event names what ran). Raises
    `StopFailed` when the roster still lists it: the row is then abandoned, and reconcile
    retries the stop."""
    row = session_row(conn, session_id)
    expected = f"cluster-{row['role']}"
    if agent_type == expected:
        return True
    if row["state"] in TERMINAL:
        return False
    if not _finish_off(conn, session_id, "agent_missing", env=_base_env(env), home=home,
                       agent_type=agent_type, expected=expected):
        raise StopFailed("the session failed the role check and is still listed",
                         session_id=session_id, abandoned=True)
    return False


# -- resume, stop, mail


def resume(conn: sqlite3.Connection, session_id: str, message: str, *,
           cluster_bin: str = "cluster", env: Mapping[str, str] | None = None,
           config: Path | None = None, home: Path | None = None,
           stop_wait: float = STOP_WAIT_S, now: float | None = None) -> sqlite3.Row:
    """Hand a recorded idle, parked or stopped session `message` by a guarded resume (design
    3.4). On success the session is `working` and not marked stopped. `SessionBusy`: it is
    `working` with a live process (left as it is). `ResumeRefused` and `ResumeForked` leave it
    `lost`, or abandoned when a copy could not be confirmed gone; `StopFailed` and a
    `StartFailed` from the CLI leave it as it was."""
    row = session_row(conn, session_id)
    if row["state"] in TERMINAL:
        raise StateChanged(row["state"])
    cid = row["claude_session_id"]
    if not cid:
        raise ResumeRefused("never started: nothing to resume", session_id=session_id)
    order = order_row(conn, row["order_id"])
    expected_cwd, _ = _verify_session(conn, row, order, home)
    v = _adapter_or_lose(conn, row, home)
    _guard(conn, row, order, config, home)
    base = _base_env(env)
    entry = roster.by_id(v.roster(base), cid)
    # 1. not in the roster: once, with the full flag set; the roster must show the same id
    if entry is None:
        return _resume_full(conn, row, order, message, cluster_bin, base, home, stop_wait,
                            now=now)
    if row["state"] in ("working", "spawning") and entry.alive:
        raise SessionBusy(f"{row['state']} with a live process: not resumed",
                          session_id=session_id)
    # 2. the saved options must carry our settings file
    if not v.settings_carried(entry.short_id, row["settings_path"], base):
        _lose(conn, session_id, "settings_not_carried", home=home)
        raise ResumeRefused(f"saved options lack --settings {row['settings_path']}",
                            session_id=session_id, reason="settings_not_carried")
    # 3. a process, or no process without our stop: stop it first and wait for the pid
    if (entry.alive or row["stopped_at"] is None) and not v.live_resume:
        if not v.stop(entry.short_id, base, stop_wait):
            raise StopFailed(f"session {entry.short_id} would not stop", session_id=session_id)
        with db.write(conn):
            conn.execute("UPDATE sessions SET stopped_at = ? WHERE session_id = ?",
                         (db.now(), session_id))
    # 4. bare resume (for a stopped live-resume holder, a fresh launch clears any prior
    # recorded failure once no unapplied pause waits on it, and carries the current branch,
    # `cluster_bin` and guard inputs); a different short id is a copy
    full = None
    inbox: Path | None = None
    before_inbox: set[Path] = set()
    if v.live_resume and not entry.alive:
        for short, _sid, reason, detail, _fid in v.pending_pauses(
                {**base, "CLUSTER_HOME": str(layout.home_dir(home))}):
            if short == entry.short_id:
                err = StartFailed(detail)
                err.code = err.error = reason
                raise err
        full = _compose(conn, row, order, cluster_bin, home)
        full.write()
        sdir = full.settings.get("dir") if isinstance(full.settings, dict) else None
        inbox = Path(sdir) / "inbox" if isinstance(sdir, str) and sdir else None
        before_inbox = set(inbox.iterdir()) if inbox and inbox.is_dir() else set()
    try:
        got, said = v.resume(cid, message, cwd=str(expected_cwd), env=base,
                             name=row["name"] if full is not None else None, full=full)
    except StartFailed:
        if inbox and inbox.is_dir():  # a holder start that failed never took the posted prompt
            for p in set(inbox.iterdir()) - before_inbox:
                p.unlink(missing_ok=True)
        raise
    if got != entry.short_id:
        _drop_copy(conn, session_id, got, "forked", base, stop_wait, said, home)
    return _resumed(conn, session_id, entry.short_id, now=now)


def _resume_full(conn: sqlite3.Connection, row: sqlite3.Row, order: sqlite3.Row, message: str,
                 cluster_bin: str, base: Mapping[str, str], home: Path | None,
                 stop_wait: float, *, now: float | None = None) -> sqlite3.Row:
    """Guard 1: the roster no longer has the session, so a bare resume would run without our
    settings file; resume with the full flag set and check the id the roster then shows"""
    sid, cid = row["session_id"], row["claude_session_id"]
    expected_cwd, _ = _verify_session(conn, row, order, home)
    v = vendors.of(row)
    composed = _compose(conn, row, order, cluster_bin, home)
    composed.write()
    got, said = v.resume(cid, message, cwd=str(expected_cwd), env=base, name=row["name"],
                         full=composed)
    entry = _wait_appear(v, got, base, APPEAR_WAIT_S) if got else None
    if entry is None or entry.session_id != cid:
        _drop_copy(conn, sid, got, "fork_on_resume", base, stop_wait, said, home)
    assert entry is not None
    return _resumed(conn, sid, entry.short_id, now=now)


def _drop_copy(conn: sqlite3.Connection, session_id: str, copy: str | None, reason: str,
               base: Mapping[str, str], wait: float, stderr: str,
               home: Path | None = None) -> None:
    """A resume started a copy: stop and remove it (by short id; none printed: by name), then
    `lost` (or abandoned), and raise `ResumeForked`"""
    gone = _finish_off(conn, session_id, reason, shorts=[copy] if copy else None, env=base,
                       wait=wait, home=home, copy=copy)
    raise ResumeForked(f"resume started a copy ({copy}): {stderr.strip()[:200]}",
                       session_id=session_id, reason=reason, copy=copy, abandoned=not gone)


def _resumed(conn: sqlite3.Connection, session_id: str, short: str, *,
             now: float | None = None) -> sqlite3.Row:
    ts = db.now() if now is None else now
    with db.write(conn):
        conn.execute("UPDATE sessions SET stopped_at = NULL, stalled_at = NULL, short_id = ?"
                     " WHERE session_id = ?", (short, session_id))
        row = session_row(conn, session_id)
        if row["state"] in ("idle", "parked"):
            row = machines.move_session(conn, session_id, row["state"], "working",
                                        fields={"reason": "resumed"}, now=ts)
        else:  # a reconcile resume of an interrupted session: no move, still a resume
            events.append_for_order(
                conn, "session", row["order_id"], ts=ts, session_id=session_id, role=row["role"],
                task_id=row["task_id"], parent_session_id=row["parent_session_id"],
                state=row["state"], model=row["model"],
                transcript_path=row["transcript_path"], reason="resumed")
    return row


def stop(conn: sqlite3.Connection, session_id: str, *, end: bool = False,
         remove: bool = False, env: Mapping[str, str] | None = None,
         wait: float = STOP_WAIT_S, home: Path | None = None) -> sqlite3.Row:
    """Stop the session's process (recorded as stopped by us, guard 3); `end` also moves it
    to `ended`, `remove` also runs `claude rm`. Then its usage is counted once more
    (`count_final_usage`): a session stopped before its turn ended is not left uncounted.
    Idempotent."""
    row = session_row(conn, session_id)
    v = vendors.for_teardown(row)  # none: nothing of that vendor runs here
    if row["short_id"] and v is not None:
        base = _base_env(env)
        if not v.stop(row["short_id"], base, wait):
            raise StopFailed(f"session {row['short_id']} would not stop", session_id=session_id)
        if remove:
            v.remove(row["short_id"], base)
    with db.write(conn):
        if row["short_id"]:
            conn.execute("UPDATE sessions SET stopped_at = ? WHERE session_id = ?"
                         " AND stopped_at IS NULL", (db.now(), session_id))
        row = session_row(conn, session_id)
        if end and row["state"] not in TERMINAL:
            row = machines.move_session(conn, session_id, row["state"], "ended",
                                        fields={"reason": "stopped"})
    count_final_usage(conn, session_id, home=home)
    return row


def _pending_mail(conn: sqlite3.Connection, row: sqlite3.Row) -> list[sqlite3.Row]:
    """Undelivered messages for the session (NULL `to_session_id`: the order's lead)"""
    return conn.execute(
        "SELECT id, sender, body FROM messages WHERE order_id = ? AND delivered_at IS NULL"
        " AND (to_session_id = ? OR (to_session_id IS NULL AND ? = 'lead')) ORDER BY id",
        (row["order_id"], row["session_id"], row["role"])).fetchall()


def send(conn: sqlite3.Connection, session_id: str, *, cluster_bin: str = "cluster",
         env: Mapping[str, str] | None = None, config: Path | None = None,
         home: Path | None = None,
         states: Sequence[str] = ("idle", "parked"),
         now: float | None = None) -> list[int]:
    """Deliver an idle or parked session's pending mail by guarded resume (design 3.4
    "Mailbox"; a working session gets it from PostToolUse). Returns the message ids marked
    delivered (`via = 'resume'`); none when there is no mail or the session is not in
    `states` (a reopen also wakes a resting worker a stop left `working`: `REOPEN_STATES`).
    At least once: a crash after the resume and before the mark resends."""
    row = session_row(conn, session_id)
    if row["state"] not in states:
        return []
    mail = _pending_mail(conn, row)
    if not mail:
        return []
    body = MAILBOX_HEADER + "\n\n" + "\n\n".join(f"[from {m['sender']}] {m['body']}"
                                                  for m in mail)
    resume(conn, session_id, body, cluster_bin=cluster_bin, env=env, config=config, home=home,
           now=now)
    ids_ = [m["id"] for m in mail]
    with db.write(conn):
        marks = ",".join("?" * len(ids_))
        conn.execute(f"UPDATE messages SET delivered_at = ?, via = 'resume'"
                     f" WHERE delivered_at IS NULL AND id IN ({marks})", (db.now(), *ids_))
    return ids_


# -- reconcile


def read_roster(env: Mapping[str, str] | None = None,
                conn: sqlite3.Connection | None = None) -> list[roster.Row]:
    """One roster read per vendor this install runs, merged and filtered to the cluster's
    rows (`roster.select`). The environment as given, as `roster.read` takes it. With `conn`,
    a vendor whose CLI is not on `PATH` and that has no live session in the store is skipped
    (an install that runs only agy has no `claude`); one with a live session is read, and
    its error stands"""
    base = os.environ if env is None else env
    names = vendors.names()
    if conn is not None:
        marks = ",".join("?" * len(TERMINAL))
        live = {r[0] for r in conn.execute(
            f"SELECT DISTINCT vendor FROM sessions WHERE state NOT IN ({marks})",
            tuple(TERMINAL))}
        names = [n for n in names if n in live or vendors.get(n).available(base)]
    return [r for name in names for r in roster.select(vendors.get(name).roster(base))]


@dataclass(frozen=True)
class Decision:
    """What `reconcile_one` did: `none` (terminal), `keep`, `wait`, `adopted`, `respawned`,
    `resumed`, `lost`, `stopping` (an abandoned row whose session is still listed), `stalled`,
    `blocked`, or `error` (a call failed for a reason that may pass, such as a usage limit or
    an unreadable roster; the session is left as it was)"""

    session_id: str
    action: str
    state: str
    reason: str | None = None
    #: Other roster sessions with this session's name (forked copies): reported, never killed
    copies: list[str] = field(default_factory=list)
    #: The CLI's text behind an `error` (a usage limit's reset), for the caller to record
    detail: str = ""


#: How much of a transcript's end `turn_usage_limit` reads
LIMIT_TAIL_BYTES = 65536


def turn_usage_limit(path: str | None) -> str | None:
    """The usage-limit text when the transcript's last assistant entry is the CLI's
    usage-limit error (a turn that hit the limit mid-session, not at start), with the reset
    as `|<unix seconds>` when the entry gives one (`adapter.reset_time` reads both); None
    otherwise or when the file cannot be read"""
    if not path:
        return None
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - LIMIT_TAIL_BYTES))
            tail = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return None
    for line in reversed(tail):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict) or entry.get("type") != "assistant":
            continue
        params = entry.get("apiErrorParams") or {}
        info = params.get("rate_limit_info") or entry.get("quotaLimits") or {}
        text = str(params.get("plan_limit_line") or "")
        if entry.get("apiError") != "usage_limit_reached" and not _LIMIT.search(text):
            return None
        resets = info.get("resetsAt") if isinstance(info, dict) else None
        text = text or "usage limit reached"
        return f"{text}|{int(resets)}" if isinstance(resets, int | float) else text
    return None


#: What `turn_error` names the error a turn ended on
TURN_USAGE_LIMIT, TURN_API_ERROR = "usage_limit", "api_error"


def turn_error(path: str | None) -> tuple[str, str] | None:
    """The error the transcript's last assistant entry is, when the turn ended on one:
    (`usage_limit`, the text `turn_usage_limit` gives) or (`api_error`, the entry's text, such
    as "API Error: 529"). None when the last assistant entry is a model reply, or the file
    cannot be read. A turn that ended so did nothing after the error: no verdict, no verb"""
    hit = turn_usage_limit(path)
    if hit is not None:
        return TURN_USAGE_LIMIT, hit
    if not path:
        return None
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - LIMIT_TAIL_BYTES))
            tail = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return None
    for line in reversed(tail):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict) or entry.get("type") != "assistant":
            continue
        if not entry.get("isApiErrorMessage") and not entry.get("apiError"):
            return None
        content = (entry.get("message") or {}).get("content") or []
        text = " ".join(str(b.get("text") or "") for b in content if isinstance(b, dict))
        return TURN_API_ERROR, (text.strip() or str(entry.get("apiError") or "API error"))[:300]
    return None


def reconcile_one(conn: sqlite3.Connection, session_id: str, rows: Sequence[roster.Row], *,
                  pidless_since: MutableMapping[str, float],
                  blocked_since: MutableMapping[str, float],
                  now: float | None = None, restart_window: float = RESTART_WINDOW_S,
                  spawn_timeout: float = SPAWN_TIMEOUT_S, stall_after: float = STALL_S,
                  blocked_window: float = BLOCKED_WINDOW_S, cluster_bin: str = "cluster",
                  env: Mapping[str, str] | None = None, config: Path | None = None,
                  home: Path | None = None,
                  episodes: MutableMapping[str, float] | None = None) -> Decision:
    """Decide one session against a roster read (`read_roster`) and act (design 3.2):

    - abandoned: stop and remove what is listed for it; `lost` once nothing is;
    - unrecorded (no Claude id): one roster entry by name: adopt; several: stopped, `lost`
      (`duplicate_name`); none: wait `spawn_timeout` from its creation, or `CLAIM_HOLD_S` from
      a claim, then claim and start again once, then `lost` (`spawn_timeout`);
    - recorded but not in the roster: `working`: guarded resume (guard 1); else keep (the next
      message resumes it);
    - a live pid: keep, or `stalled` / `blocked` (reported once, `stalled_at` set);
    - no process, and we stopped it, or it is `idle`/`parked`: keep;
    - no process, `working`/`spawning`, not stopped by us: wait `restart_window` (the CLI
      restarts a killed session by itself, step 6), then a guarded resume "You were
      interrupted; continue." Refused or forked: `lost`.

    `pidless_since` and `blocked_since` (session id: when first seen so) are the caller's,
    kept between ticks; nothing here persists them. A restarted supervisor starts them empty,
    so it waits one more window, never forever. A `RosterError` or `VerbError` is caught and
    returned as `error` for this row.

    `episodes` (the caller's, kept between ticks; None: not recorded) records each flag
    episode's `stalled` event so its end is written as one `stall_cleared` event (for the
    report): nothing here decides anything from it, nor from that event."""
    try:
        return _reconcile(conn, session_id, rows, pidless_since, blocked_since,
                          db.now() if now is None else now, restart_window, spawn_timeout,
                          stall_after, blocked_window, cluster_bin, env, config, home,
                          episodes)
    except roster.RosterError as e:
        return Decision(session_id, "error", _state_of(conn, session_id), f"roster_error: {e}")
    except VerbError as e:
        return Decision(session_id, "error", _state_of(conn, session_id), e.error)


def _state_of(conn: sqlite3.Connection, session_id: str) -> str:
    row = conn.execute("SELECT state FROM sessions WHERE session_id = ?",
                       (session_id,)).fetchone()
    return row[0] if row else "unknown"


def _reconcile(conn: sqlite3.Connection, sid: str, rows: Sequence[roster.Row],
               pidless: MutableMapping[str, float], blocked: MutableMapping[str, float],
               ts: float, restart_window: float, spawn_timeout: float, stall_after: float,
               blocked_window: float, cluster_bin: str, env: Mapping[str, str] | None,
               config: Path | None, home: Path | None,
               marks: MutableMapping[str, float] | None = None) -> Decision:
    row = session_row(conn, sid)
    _resume_episodes(conn, row, rows, marks, ts)
    if row["state"] in TERMINAL or row["respawns"] == ABANDONED:
        pidless.pop(sid, None)
        _end_episodes(conn, row, marks, blocked, ts, "session_gone")
        forget_episodes(marks, sid)
        _forget_blocked(blocked, sid)
    if row["state"] in TERMINAL:
        return Decision(sid, "none", row["state"])
    if row["respawns"] == ABANDONED:
        return _retry_stop(conn, row, ts, env, home)
    cid = row["claude_session_id"]
    if not cid:
        return _reconcile_unrecorded(conn, row, rows, ts, spawn_timeout, cluster_bin, env,
                                     config, home)
    entry = roster.by_id(rows, cid)
    copies = [r.short_id for r in roster.by_name(rows, row["name"]) if r.session_id != cid]
    if entry is not None and entry.alive:
        pidless.pop(sid, None)
        return _watch(conn, row, entry, ts, blocked, stall_after, blocked_window, copies,
                      marks)
    _end_episodes(conn, row, marks, blocked, ts, "not_live")
    _forget_blocked(blocked, sid)
    if row["stopped_at"] is not None or row["state"] in ("idle", "parked"):
        return Decision(sid, "keep", row["state"], copies=copies)
    from .reopen import resting

    if resting(conn, row):  # its PR merged: only a reopen wakes it, never "continue"
        pidless.pop(sid, None)
        return Decision(sid, "keep", row["state"], copies=copies)
    if entry is not None:
        since = pidless.setdefault(sid, ts)
        if ts - since < restart_window:
            return Decision(sid, "wait", row["state"], "restart_window", copies)
    pidless.pop(sid, None)
    try:
        resumed = resume(conn, sid, INTERRUPTED, cluster_bin=cluster_bin, env=env,
                         config=config, home=home, now=ts)
    except (ResumeRefused, ResumeForked, VendorMissing) as e:
        return Decision(sid, "lost", _state_of(conn, sid), e.fields.get("reason") or e.error,
                        copies)
    return Decision(sid, "resumed", resumed["state"], "interrupted", copies)


def _retry_stop(conn: sqlite3.Connection, row: sqlite3.Row, ts: float,
                env: Mapping[str, str] | None, home: Path | None = None) -> Decision:
    """An abandoned row: stop and remove its recorded session and anything by its name"""
    base = _base_env(env)
    v = vendors.for_teardown(row)  # none: nothing of that vendor runs here
    listed = v.roster(base) if v is not None else []
    shorts = {r.short_id for r in roster.by_name(listed, row["name"])}
    if row["short_id"]:
        shorts.add(row["short_id"])
    if _finish_off(conn, row["session_id"], "abandoned", shorts=sorted(shorts), env=base,
                   now=ts, home=home):
        return Decision(row["session_id"], "lost", "lost", "abandoned")
    return Decision(row["session_id"], "stopping", row["state"], "abandoned")


#: Task states a lead waits on (its workers still have them)
_LIVE_TASK = ("pending", "running", "asking", "in_queue", "repair")


def lead_waits_on_others(conn: sqlite3.Connection, row: sqlite3.Row, now: float) -> bool:
    """A lead waiting on others, which the roster's LLM classifier reads as `blocked` (real
    run) though it is not stuck: inside a `cluster wait` whose heartbeat is fresh
    (`waitverb.STALE_WAIT_S`), or with its turn finished (`idle`, `parked`) while a question
    it asked is still open or a task of its order is not terminal. A lead blocked mid-turn
    (a permission prompt, an error) or behind a killed wait is not exempt"""
    from .waitverb import STALE_WAIT_S

    if row["role"] != "lead":
        return False
    if row["waiting_since"] is not None and now - float(row["waiting_since"]) < STALE_WAIT_S:
        return True
    if row["state"] not in ("idle", "parked"):
        return False
    if conn.execute("SELECT 1 FROM questions WHERE asker_session_id = ? AND state IN"
                    " ('open', 'claimed') LIMIT 1", (row["session_id"],)).fetchone():
        return True
    marks = ",".join("?" * len(_LIVE_TASK))
    return conn.execute(f"SELECT 1 FROM tasks WHERE order_id = ? AND state IN ({marks}) LIMIT 1",
                        (row["order_id"], *_LIVE_TASK)).fetchone() is not None


def last_resumed_at(conn: sqlite3.Connection, row: sqlite3.Row) -> float | None:
    """When the session was last resumed (`session` event with `reason: resumed`) during its
    current wake, or None. Stops at a non-usage `idle`/`parked` transition so an earlier
    wake's resume never bleeds into a later one. Opens no transaction."""
    if not row["order_id"]:
        return None
    sid = row["session_id"]
    for r in conn.execute("SELECT ts, payload FROM events WHERE order_id = ? AND"
                          " type = 'session' ORDER BY id DESC", (row["order_id"],)):
        try:
            p = json.loads(r["payload"])
        except (TypeError, ValueError):
            continue
        if not isinstance(p, dict) or p.get("session_id") != sid:
            continue
        if p.get("reason") == "resumed":
            return float(r["ts"])
        if p.get("state") in ("idle", "parked") and "usage" not in p:
            return None
    return None


def last_activity(conn: sqlite3.Connection, row: sqlite3.Row) -> float:
    """When the session's silence clock starts: the latest of `last_hook_at` (or `created_at`
    when none) and its latest resume in the current wake (`last_resumed_at`), so a session
    resumed from `idle`/`parked` or across a pause is measured from the resume rather than its
    prior idle duration. Opens no transaction."""
    base = float(row["last_hook_at"] or row["created_at"])
    resumed = last_resumed_at(conn, row)
    return max(base, resumed) if resumed is not None else base


def _watch(conn: sqlite3.Connection, row: sqlite3.Row, entry: roster.Row, ts: float,
           blocked: MutableMapping[str, float], stall_after: float, blocked_window: float,
           copies: list[str], marks: MutableMapping[str, float] | None = None) -> Decision:
    """A live session: `blocked` when the roster has said so for `blocked_window`, `stalled`
    when `working` with no hook activity for `stall_after` (a lead in an unfinished `cluster
    wait` excepted); each sets `stalled_at` and emits one `stalled` event (`reason` names
    which); hook activity after `stalled_at` clears it. A `blocked` session whose last turn
    ended on a usage limit is an `error` with reason `usage_limit` and the CLI's text in
    `detail`: the order waits for the reset, it is not nudged. A lead the roster's classifier
    calls `blocked` while it waits on others (`lead_waits_on_others`) is not: that is its job"""
    sid = row["session_id"]
    from .reopen import resting

    if resting(conn, row):  # kept for a reopen after its merge: not live work, never flagged
        _end_episodes(conn, row, marks, blocked, ts, "resting")
        _forget_blocked(blocked, sid)
        if row["stalled_at"] is not None:
            with db.write(conn):
                conn.execute("UPDATE sessions SET stalled_at = NULL WHERE session_id = ?"
                             " AND stalled_at = ?", (sid, row["stalled_at"]))
        return Decision(sid, "keep", row["state"], copies=copies)
    hook_at = float(row["last_hook_at"] or row["created_at"])
    activity = last_activity(conn, row)
    reason, minutes = None, 0
    if entry.state == "blocked":
        hit = turn_usage_limit(row["transcript_path"])
        if hit is not None:
            _end_blocked(conn, row, marks, blocked, ts, "usage_limit")
            _forget_blocked(blocked, sid)
            return Decision(sid, "error", row["state"], UsageLimit.code, copies, detail=hit)
    if entry.state == "blocked" and lead_waits_on_others(conn, row, ts):
        _end_blocked(conn, row, marks, blocked, ts, "lead_waiting")
        _forget_blocked(blocked, sid)
    elif entry.state == "blocked":
        cleared = blocked.pop(sid + _CLEARED, None)
        if cleared is not None and ts - cleared >= BLOCKED_QUIET_S:
            # cleared long enough: a new episode
            _end_blocked(conn, row, marks, blocked, ts, "unblocked", until=cleared)
            _forget_blocked(blocked, sid)
        since = blocked.setdefault(sid, ts)
        if ts - since >= blocked_window:
            reason, minutes = "blocked", int((ts - since) // 60)
        if marks is not None and sid + _FLAG in marks:  # its record: still seen blocked now
            marks[sid + _SEEN] = ts
    elif sid in blocked:
        cleared = blocked.setdefault(sid + _CLEARED, ts)
        if ts - cleared >= BLOCKED_QUIET_S:
            _end_blocked(conn, row, marks, blocked, ts, "unblocked", until=cleared)
            _forget_blocked(blocked, sid)
    waiting = row["role"] == "lead" and row["waiting_since"] is not None
    if reason is None and row["state"] == "working" and not waiting \
            and ts - activity >= stall_after:
        # paused time is no one's silence: only the order's unpaused time counts
        quiet = (orderwait.unpaused(conn, row["order_id"], activity, ts)
                 if row["order_id"] else ts - activity)
        if quiet >= stall_after:
            reason, minutes = "stalled", int(quiet // 60)
    flagged = row["stalled_at"] is not None and row["stalled_at"] >= activity
    if flagged and marks is not None and sid + _STALL in marks:
        marks[sid + _SSEEN] = ts  # its record: still seen silent now
    if not flagged and marks is not None and sid + _STALL in marks:
        # hook activity after a `stalled` flag: that episode ended at the activity
        end_at = hook_at if hook_at >= marks[sid + _STALL] else activity
        _end_stall(conn, row, marks, ts, "activity",
                   until=max(end_at, marks[sid + _STALL]))
    if reason is None:
        if row["stalled_at"] is not None and not flagged:
            with db.write(conn):
                conn.execute("UPDATE sessions SET stalled_at = NULL WHERE session_id = ?"
                             " AND stalled_at = ?", (sid, row["stalled_at"]))
        return Decision(sid, "keep", row["state"], copies=copies)
    if not flagged:
        # one `blocked` event per continuous episode: hook activity clears `stalled_at`, but
        # the episode it was told for goes on until the roster stops saying `blocked` for
        # `BLOCKED_QUIET_S`
        told = reason == "blocked" and blocked.get(sid + _TOLD) is not None
        with db.write(conn):
            cur = conn.execute("UPDATE sessions SET stalled_at = ? WHERE session_id = ?"
                               " AND stalled_at IS ?", (ts, sid, row["stalled_at"]))
            emitted = cur.rowcount == 1 and not told
            if emitted:
                events.append_for_order(conn, "stalled", row["order_id"], ts=ts,
                                        session_id=sid, minutes=minutes, reason=reason,
                                        role=row["role"], task_id=row["task_id"])
        if reason == "blocked" and cur.rowcount == 1:
            blocked[sid + _TOLD] = ts
        if emitted and marks is not None:  # the episode's record; never a decision
            if reason == "blocked":
                # one carried over a restart (`_resume_episodes`): this new event follows it
                _end_blocked(conn, row, marks, blocked, ts, "superseded", until=ts)
                marks[sid + _FLAG] = marks[sid + _SEEN] = ts
            else:
                marks[sid + _STALL] = marks[sid + _SSEEN] = ts
    return Decision(sid, reason, row["state"], reason, copies)


#: The roster must stop saying `blocked` this long before a new `blocked` episode (and its one
#: `stalled` event) can start; a shorter gap continues the episode
BLOCKED_QUIET_S = 300.0
#: Suffixes of the caller's `blocked_since` keys that keep a session's episode: when the
#: roster stopped saying `blocked`, and when the episode's event was emitted
_CLEARED, _TOLD = "#cleared", "#told"


def _forget_blocked(blocked: MutableMapping[str, float], sid: str) -> None:
    """The session's blocked episode is over: its keys go"""
    for k in (sid, sid + _CLEARED, sid + _TOLD):
        blocked.pop(k, None)


#: Suffixes of the `episodes` keys (`reconcile_one`), which only record an episode for its
#: `stall_cleared` event and are never read by a decision: a `blocked` episode's `stalled`
#: event time and when it was last seen blocked; a `stalled` (silent) episode's event time;
#: the session first seen by this process (`_resume_episodes`)
_FLAG, _SEEN, _STALL, _SSEEN, _PROC = "#flag", "#seen", "#stall", "#sseen", "#proc"
#: The `episodes` key recording that this process ran its restart pass (`end_gone_episodes`)
_BOOT = "#boot"
#: The `stalled` reasons whose episodes end with a `stall_cleared` event
EPISODE_REASONS = ("blocked", "stalled")
Marks = MutableMapping[str, float] | None


def _cleared(conn: sqlite3.Connection, row: sqlite3.Row, ts: float, *, reason: str,
             since: float, last_seen: float, until: float, why: str,
             estimated: bool = False) -> None:
    """One `stall_cleared` event: the end of the flag episode whose `stalled` event (reason
    `reason`) was written at `since`. Additive and read only by the report (`phases`): it
    changes no decision"""
    until = max(since, until)
    fields = dict(session_id=row["session_id"], role=row["role"], task_id=row["task_id"],
                  reason=reason, since=since, last_seen=min(max(since, last_seen), until),
                  until=until, why=why, end_estimated=estimated)
    if conn.in_transaction:
        events.append_for_order(conn, "stall_cleared", row["order_id"], ts=ts, **fields)
    else:
        with db.write(conn):
            events.append_for_order(conn, "stall_cleared", row["order_id"], ts=ts, **fields)


def _end_blocked(conn: sqlite3.Connection, row: sqlite3.Row, marks: Marks,
                 blocked: Mapping[str, float], ts: float, why: str,
                 until: float | None = None) -> None:
    """The `blocked` episode recorded for the session ends: its `stall_cleared`, ending at
    `until`, else when the roster was first seen not saying `blocked` (`blocked`'s cleared
    key), else now"""
    if marks is None:
        return
    sid = row["session_id"]
    flag = marks.pop(sid + _FLAG, None)
    seen = marks.pop(sid + _SEEN, None)
    if flag is None:
        return
    end = until if until is not None else blocked.get(sid + _CLEARED, ts)
    _cleared(conn, row, ts, reason="blocked", since=flag,
             last_seen=flag if seen is None else seen, until=end, why=why)


def _end_stall(conn: sqlite3.Connection, row: sqlite3.Row, marks: Marks, ts: float, why: str,
               until: float | None = None) -> None:
    """The `stalled` (silent) episode recorded for the session ends at `until` (else now)"""
    if marks is None:
        return
    flag = marks.pop(row["session_id"] + _STALL, None)
    seen = marks.pop(row["session_id"] + _SSEEN, None)
    if flag is not None:
        end = ts if until is None else until
        _cleared(conn, row, ts, reason="stalled", since=flag,
                 last_seen=min(end, flag if seen is None else seen), until=end, why=why)


def session_end(conn: sqlite3.Connection, row: sqlite3.Row) -> float | None:
    """When the session stopped being observable, as recorded: an ended session's move to its
    terminal state, else its `stopped_at`; None when not recorded"""
    if row["state"] in TERMINAL and row["order_id"]:
        for r in conn.execute("SELECT ts, payload FROM events WHERE order_id = ? AND type ="
                              " 'session' ORDER BY id DESC", (row["order_id"],)):
            p = json.loads(r["payload"])
            if p.get("session_id") == row["session_id"] and p.get("state") == row["state"]:
                return float(r["ts"])
        return None
    return None if row["stopped_at"] is None else float(row["stopped_at"])


def _gone_end(last: float, end: float | None, ts: float) -> float:
    """A no-longer-observed episode's end: the session's recorded end when it lies between
    the last time the condition was seen true and now, else that last time (never the tick)"""
    return end if end is not None and last <= end <= ts else last


def _end_episodes(conn: sqlite3.Connection, row: sqlite3.Row, marks: Marks,
                  blocked: Mapping[str, float], ts: float, why: str) -> None:
    """Both episodes of the session end because it is no longer observed (it ended, is not
    live, is resting, its order paused): at the time each was last known true, or the
    session's recorded end if that is later (and not after now)"""
    if marks is None:
        return
    sid = row["session_id"]
    if sid + _FLAG not in marks and sid + _STALL not in marks:
        return
    end = session_end(conn, row)
    if sid + _FLAG in marks:
        cleared = blocked.get(sid + _CLEARED)
        last = marks.get(sid + _SEEN, marks[sid + _FLAG])
        _end_blocked(conn, row, marks, blocked, ts, why,
                     until=cleared if cleared is not None else _gone_end(last, end, ts))
    if sid + _STALL in marks:
        last = marks.get(sid + _SSEEN, marks[sid + _STALL])
        _end_stall(conn, row, marks, ts, why, until=_gone_end(last, end, ts))


def forget_episodes(marks: Marks, sid: str) -> None:
    """Every `episodes` key of a session that is gone for good (its records already ended)"""
    if marks is not None:
        for k in (_FLAG, _SEEN, _STALL, _SSEEN, _PROC):
            marks.pop(sid + k, None)


def _first_activity(conn: sqlite3.Connection, row: sqlite3.Row, after: float) -> float | None:
    """The first recorded sign of the session acting after `after`: a `session` event of it
    (a state move, a usage count from its hooks), else None"""
    if not row["order_id"]:
        return None
    for r in conn.execute("SELECT ts, payload FROM events WHERE order_id = ? AND type ="
                          " 'session' AND ts > ? ORDER BY ts", (row["order_id"], after)):
        if json.loads(r["payload"]).get("session_id") == row["session_id"]:
            return float(r["ts"])
    return None


def _estimated_end(conn: sqlite3.Connection, row: sqlite3.Row, flag: Mapping[str, Any],
                   ts: float) -> float:
    """The best known end of an episode a restart found over (`end_estimated`), never before
    its flag nor after the session's recorded end or now. Blocked: the last re-flag
    (`stalled_at`). Silent: the first recorded activity after the flag, else the last hook
    activity if after the flag, else the session's end, else now"""
    since = float(flag["ts"])
    gone = session_end(conn, row)
    cap = ts if gone is None else min(ts, max(since, gone))
    if flag["reason"] == "blocked":
        end = float(row["stalled_at"] or since)
    else:
        first = _first_activity(conn, row, since)
        hook = row["last_hook_at"]
        if first is not None:
            end = first
        elif hook is not None and float(hook) > since:
            end = float(hook)
        else:
            end = cap
    return min(max(since, end), cap)


def _uncleared(conn: sqlite3.Connection, order_id: str, sid: str) -> dict[str, Any] | None:
    """The session's newest `blocked`/`stalled` flag with no `stall_cleared`, else None"""
    flag: dict[str, Any] | None = None
    for r in conn.execute("SELECT ts, payload FROM events WHERE order_id = ? AND type ="
                          " 'stalled' ORDER BY id DESC", (order_id,)):
        p = json.loads(r["payload"])
        if p.get("session_id") == sid and p.get("reason") in EPISODE_REASONS \
                and not p.get("surfaced"):
            flag = {**p, "ts": float(r["ts"])}
            break
    if flag is None:
        return None
    for r in conn.execute("SELECT payload FROM events WHERE order_id = ? AND type ="
                          " 'stall_cleared'", (order_id,)):
        p = json.loads(r["payload"])
        if p.get("session_id") == sid and p.get("since") == flag["ts"]:
            return None
    return flag


def _resume_episodes(conn: sqlite3.Connection, row: sqlite3.Row, rows: Sequence[roster.Row],
                     blocked: Marks, ts: float) -> None:
    """Once per session and process (a restarted supervisor has lost its episodes): the
    session's newest `blocked`/`stalled` event with no `stall_cleared` is carried on when its
    condition still holds (roster `blocked`; still flagged silent), else ended with its best
    known end (`_estimated_end`) and `end_estimated: true`. Writes only `stall_cleared`; no
    decision reads this"""
    sid = row["session_id"]
    if blocked is None or sid + _PROC in blocked:
        return
    blocked[sid + _PROC] = ts
    if not row["order_id"]:
        return
    flag = _uncleared(conn, row["order_id"], sid)
    if flag is None:
        return
    cid = row["claude_session_id"]
    entry = roster.by_id(rows, cid) if cid else None
    alive = entry is not None and entry.alive and row["state"] not in TERMINAL
    activity = last_activity(conn, row)
    if flag["reason"] == "blocked":
        if alive and entry is not None and entry.state == "blocked":
            blocked[sid + _FLAG], blocked[sid + _SEEN] = flag["ts"], ts
            return
    elif alive and row["stalled_at"] is not None and row["stalled_at"] >= activity:
        blocked[sid + _STALL] = blocked[sid + _SSEEN] = flag["ts"]
        return
    end = _estimated_end(conn, row, flag, ts)
    _cleared(conn, row, ts, reason=flag["reason"], since=flag["ts"], last_seen=flag["ts"],
             until=end, why="restart", estimated=True)


def end_gone_episodes(conn: sqlite3.Connection, marks: MutableMapping[str, float],
                      live: set[str], ts: float,
                      paused: AbstractSet[str] = frozenset()) -> None:
    """Episodes recorded in `marks` (`reconcile_one`'s `episodes`) for sessions not in `live`
    end (`_end_episodes`): one `stall_cleared` each, `order_paused` for those in `paused`
    (their order is paused, held or usage-limited), else `session_gone` (the session ended,
    its order ended), whose keys then all go. Once per process (a restart), the sessions
    neither live nor paused whose newest flag has no clear (they ended while the supervisor
    was down) get one at their recorded end, `end_estimated`. The supervisor calls it on
    each reconcile pass. Writes events only; decides nothing"""
    if _BOOT not in marks:
        marks[_BOOT] = ts
        _end_while_down(conn, live | set(paused), ts)
    sids = {k.rsplit("#", 1)[0] for k in marks if "#" in k and k != _BOOT}
    for sid in sorted(sids - live):
        why = "order_paused" if sid in paused else "session_gone"
        try:
            row = session_row(conn, sid)
        except VerbError:
            forget_episodes(marks, sid)
            continue
        _end_episodes(conn, row, marks, {}, ts, why)
        if sid not in paused:
            forget_episodes(marks, sid)


def _end_while_down(conn: sqlite3.Connection, listed: set[str], ts: float) -> None:
    """`end_gone_episodes`' restart pass: flags since the store's first `stall_cleared`
    (older ones predate it: their end stays unknown), of sessions not listed, with no
    clear: cleared at the session's recorded end (else the flag), `end_estimated`"""
    first = conn.execute("SELECT MIN(id) FROM events WHERE type = 'stall_cleared'").fetchone()
    if first is None or first[0] is None:
        return
    sids: dict[str, str] = {}
    for r in conn.execute("SELECT order_id, payload FROM events WHERE type = 'stalled'"
                          " AND id > ?", (first[0],)):
        p = json.loads(r["payload"])
        sid = p.get("session_id")
        if isinstance(sid, str) and sid not in listed and r["order_id"] \
                and p.get("reason") in EPISODE_REASONS and not p.get("surfaced"):
            sids[sid] = r["order_id"]
    for sid, oid in sorted(sids.items()):
        flag = _uncleared(conn, oid, sid)
        if flag is None:
            continue
        try:
            row = session_row(conn, sid)
        except VerbError:
            continue
        end = session_end(conn, row)
        until = float(flag["ts"]) if end is None else min(ts, max(float(flag["ts"]), end))
        _cleared(conn, row, ts, reason=flag["reason"], since=flag["ts"],
                 last_seen=flag["ts"], until=until, why="session_gone", estimated=True)


def _reconcile_unrecorded(conn: sqlite3.Connection, row: sqlite3.Row,
                          rows: Sequence[roster.Row], ts: float, spawn_timeout: float,
                          cluster_bin: str, env: Mapping[str, str] | None,
                          config: Path | None, home: Path | None) -> Decision:
    sid = row["session_id"]
    named = roster.by_name(rows, row["name"])
    if len(named) > 1:
        shorts = [r.short_id for r in named]
        if _finish_off(conn, sid, DuplicateName.code, shorts=shorts, env=_base_env(env), now=ts,
                       home=home):
            return Decision(sid, "lost", "lost", DuplicateName.code, shorts)
        return Decision(sid, "stopping", row["state"], DuplicateName.code, shorts)
    if named:
        adopted = _record_ids(conn, sid, named[0])
        return Decision(sid, "adopted", adopted["state"])
    claim = row["stalled_at"]
    if claim is not None and ts - claim < max(spawn_timeout, CLAIM_HOLD_S):
        return Decision(sid, "wait", row["state"], "claimed")
    if claim is None and ts - row["created_at"] < spawn_timeout:
        return Decision(sid, "wait", row["state"], "spawning")
    if row["respawns"] >= SPAWN_RESPAWNS:
        _lose(conn, sid, "spawn_timeout", now=ts, home=home)
        return Decision(sid, "lost", "lost", "spawn_timeout")
    if not _claim(conn, sid, ts, after=claim, respawns=row["respawns"]):
        return Decision(sid, "wait", _state_of(conn, sid), "claimed")
    try:
        started = _start(conn, session_row(conn, sid), order_row(conn, row["order_id"]),
                         cluster_bin=cluster_bin, env=env, config=config, home=home)
    except SessionError as e:
        return Decision(sid, "lost" if not e.fields.get("abandoned") else "stopping",
                        _state_of(conn, sid), e.error)
    return Decision(sid, "respawned", started["state"])


# -- usage


def start_context_target(bundle: harness.Bundle, role: str) -> int | None:
    """The bundle's target for the role (3.5): the lead's, or the worker's for the roles that
    run as workers"""
    targets = bundle.manifest["start_context_target"]
    if role == "lead":
        return targets["lead"]
    return targets["worker"] if role in ("worker", "integrator") else None


#: The resume cache writes a session's `usage` keeps (the latest)
MAX_RESUME_WRITES = 500


def record_usage(conn: sqlite3.Connection, session_id: str, *,
                 home: Path | None = None) -> transcript.Usage | None:
    """Count the transcript past the stored offset into the session's columns: the offset,
    `start_context` (the first read that sees a call), `last_wake_calls` and `last_wake_reads`
    (the latest turn with calls), and `usage` (running totals plus `api_calls`, `context_now`,
    `start_context_target`, the cache write split `cache_write_5m` / `cache_write_1h` and
    `resume_cache_writes` (the first call's cache write after each resume; these three null
    for a session counted before they existed), `by_model` (the counts per model, for
    `prices`; null likewise), and what the next read resumes from:
    `last_message_id`, the last call counted, whose lines may continue past the offset, and
    `counted_path`), with a `session` event. The only writer of these columns (the hook
    records only `transcript_path`, at its first PostToolUse or Stop, and the turn's end). A
    file shorter than the offset, or a `transcript_path` other than the one counted, adds
    nothing: the offset moves to the file's end. Compare-and-set on the offset and `usage`,
    so two readers never count a stretch twice; None when nothing changed or another reader
    won. The event carries the counted calls' first and last timestamp (`calls_first_at`,
    `calls_last_at`). The session's subagent files are counted apart (`subagents`)."""
    row = session_row(conn, session_id)
    path = row["transcript_path"]
    if not path:
        return None
    stored = row["transcript_offset"] or 0
    total = json.loads(row["usage"]) if row["usage"] else {}
    counted = total.get("counted_path")
    if counted is not None and counted != path:
        try:
            size = Path(path).stat().st_size
        except OSError:
            size = 0
        u = transcript.Usage(stored, size, [], None, reset=True)
    else:
        u = transcript.usage(path, stored, last_message_id=total.get("last_message_id"))
    if (u.offset == stored and not u.calls and counted == path
            and u.last_message_id == total.get("last_message_id")):
        return None
    target = None
    if row["bundle"]:
        try:
            target = start_context_target(_bundle(row["bundle"], home), row["role"])
        except harness.BundleError:
            target = None
    before = row["usage"]
    # nothing counted yet: the split and the resume list start now; a session counted before
    # they existed keeps them null rather than a partial number
    fresh = not int(total.get("api_calls") or 0)
    for k, v in u.totals().items():
        total[k] = int(total.get(k, 0)) + v
    split = u.cache_split()
    for k, v in split.items():
        known = fresh or total.get(k) is not None
        total[k] = int(total.get(k) or 0) + v if known and v is not None else None
    if fresh or total.get("resume_cache_writes") is not None:
        writes = list(total.get("resume_cache_writes") or [])
        writes += u.resume_cache_writes(session_start=stored == 0 and fresh)
        total["resume_cache_writes"] = writes[-MAX_RESUME_WRITES:]
    else:
        total["resume_cache_writes"] = None
    # the counts per model (a price estimate's input): kept from the session's first count
    # on; a session counted before it existed keeps it null rather than a partial one
    if fresh or isinstance(total.get("by_model"), dict):
        models = dict(total.get("by_model") or {})
        transcript.add_by_model(models, u.by_model())
        total["by_model"] = models
    else:
        total["by_model"] = None
    if u.context_now is not None:
        total["context_now"] = u.context_now
    total.update(start_context_target=target, last_message_id=u.last_message_id,
                 counted_path=path)
    sets: dict[str, Any] = {"transcript_offset": u.offset,
                            "usage": json.dumps(total, sort_keys=True)}
    start = row["start_context"]
    # a CLI that reports a turn's sum only (agy): no first call, no calls per wake (`n/a`)
    per_call = vendors.per_call_usage(row["vendor"])
    if per_call and start is None and u.start_context is not None:
        start = sets["start_context"] = u.start_context
    wake = u.last_wake
    if wake is not None and per_call:
        sets.update(last_wake_calls=wake.api_calls, last_wake_reads=wake.first_call_reads)
    with db.write(conn):
        assignments = ", ".join(f"{k} = ?" for k in sets)
        cur = conn.execute(f"UPDATE sessions SET {assignments} WHERE session_id = ?"
                           " AND transcript_offset = ? AND usage IS ?",
                           (*sets.values(), session_id, stored, before))
        if cur.rowcount != 1:
            return None
        if wake is not None:
            first_at, last_at = u.call_span()
            events.append_for_order(
                conn, "session", row["order_id"], session_id=session_id, role=row["role"],
                task_id=row["task_id"], parent_session_id=row["parent_session_id"],
                state=row["state"], model=row["model"], transcript_path=path,
                api_calls=wake.api_calls, first_call_reads=wake.first_call_reads,
                last_call_reads=wake.last_call_reads, start_context=start,
                start_context_target=target, usage=wake.totals(),
                counted={**u.totals(), **split}, calls_first_at=first_at,
                calls_last_at=last_at)
    return u


def count_final_usage(conn: sqlite3.Connection, session_id: str, *,
                      home: Path | None = None) -> transcript.Usage | None:
    """`record_usage` once more when a session is stopped or ends, whatever its role: a session
    stopped before its turn ended (a reviewer right after its verdict) would otherwise never be
    counted, since the turn-end count needs `last_turn_at`. The same offset compare-and-set as
    the turn-end count, so nothing is counted twice. Never raises for an unreadable transcript
    or a busy store: the supervisor's `turns` stage counts an ended session once more."""
    try:
        return record_usage(conn, session_id, home=home)
    except (OSError, ValueError, Busy):
        return None


# -- cleanup (step 5's seam)


def stop_sessions(conn: sqlite3.Connection, order_id: str, *,
                  env: Mapping[str, str] | None = None,
                  wait: float = STOP_WAIT_S, home: Path | None = None) -> list[str]:
    """Stop and `claude rm` every session of the order, the CLI's copies under its names and
    an unrecorded start included; non-terminal rows go to `ended`. Returns the session ids
    this run stopped, removed or ended (empty on a re-run). `cleanup.cleanup`'s
    `stop_sessions` seam: pass `stop_sessions_for(conn)`."""
    base = _base_env(env)
    rows = conn.execute("SELECT * FROM sessions WHERE order_id = ? ORDER BY created_at",
                        (order_id,)).fetchall()
    listed: dict[str, list[roster.Row]] = {}  # per vendor, read once
    done: list[str] = []
    for row in rows:
        v = vendors.for_teardown(row)
        mine: list[roster.Row] = []
        if v is not None:  # none: nothing of that vendor runs here; the row still ends
            if v.name not in listed:
                listed[v.name] = v.roster(base)
            mine = [r for r in listed[v.name] if r.name == row["name"]
                    or (row["claude_session_id"] and r.session_id == row["claude_session_id"])]
        for entry in mine:
            assert v is not None
            if not v.stop(entry.short_id, base, wait):
                raise StopFailed(f"session {entry.short_id} would not stop",
                                 session_id=row["session_id"])
            v.remove(entry.short_id, base)
        with db.write(conn):
            current = session_row(conn, row["session_id"])
            if mine and current["claude_session_id"]:
                conn.execute("UPDATE sessions SET stopped_at = COALESCE(stopped_at, ?)"
                             " WHERE session_id = ?", (db.now(), row["session_id"]))
            ended = current["state"] not in TERMINAL
            if ended:
                machines.move_session(conn, row["session_id"], current["state"], "ended",
                                      fields={"reason": "cleanup"})
        count_final_usage(conn, row["session_id"], home=home)
        if mine or ended:
            done.append(row["session_id"])
    return done


def stop_sessions_for(conn: sqlite3.Connection, **kw: Any) -> Callable[[str], list[str]]:
    """`stop_sessions` bound to a connection, in the shape `cleanup.cleanup` takes"""
    return lambda order_id: stop_sessions(conn, order_id, **kw)

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
