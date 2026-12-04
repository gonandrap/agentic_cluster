"""Sessions: starting, resuming, stopping and observing the Claude Code background sessions a
cluster runs (design 3.2, 3.4, 2.4 "Session"; build step 8)

Built to the step 6 measurements (`docs/probes/2026-12-04-step6-real-cli.md`, CLI 2.1.337):

- **Spawn** is `claude --bg -n <name> <harness.compose flags> -- <prompt>` in a trusted
  directory, with the composed `--settings` file and a scrubbed environment
  (`Composed.process_env`). The row (state `spawning`, its unique `name`) is committed before the
  CLI runs; a retry finds an unrecorded start by name in the roster and adopts it, so a crash at
  any point never doubles a session. Names are `<cluster_id>-<role>-<task_id or lead>-<n>`
  (design 3.1), `n` counting the sessions the order had for that role and task.
- **Resume is always bare**: `claude --bg --resume <id> -- <message>`. A bare resume keeps every
  saved flag; any flag on a resume starts a copy (even of a stopped session) that reuses the
  name. The guards (3.4): not in the roster: refused, `lost` (a bare resume would run without the
  settings file and flags would fork); saved `respawnFlags` without `--settings <our file>`:
  refused, `lost`; a live process, or one gone without our stop: `claude stop` and wait until the
  pid is gone; a printed short id that differs (a copy): the copy is stopped and removed, `lost`.
- **Liveness** comes from the roster row's `pid` key and that process being alive
  (`roster.Row.alive`), never from the classifier's `state`.
- **The CLI restarts a killed session itself**, same id, about 16 s later, and re-runs the
  interrupted command; `reconcile_one` waits `restart_window` (default 30 s) from when it first
  saw the session without a process before a guarded resume, which would otherwise `claude stop`
  the CLI's own restart.
- **The role must take effect**: a missing agent definition starts silently with the default
  prompt. `check_agent` compares the first hook payload's `agent_type` with `cluster-<role>`
  and stops the session (`lost`, reason `agent_missing`) otherwise.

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
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import db, events, harness, ids, layout, machines, prepush, roster, transcript, trust
from .errors import StateChanged, VerbError
from .orders import order_row

#: Seconds a session without a process that we did not stop gets to come back by itself
#: (step 6: the CLI restarted a killed session about 16 s later)
RESTART_WINDOW_S = 30.0
#: Seconds a `spawning` row may have no roster entry before it is respawned (design 3.2)
SPAWN_TIMEOUT_S = 60.0
#: A `spawning` row with no roster entry is respawned once, then `lost` (design 3.2)
SPAWN_RESPAWNS = 1
#: How long `claude stop` may take for the process to be gone
STOP_WAIT_S = 30.0
#: How long a started session may take to appear in the roster
APPEAR_WAIT_S = 15.0
CLI_TIMEOUT_S = 120
#: `--bg` reads no stdin; a longer prompt goes by its file under `prompts/`
PROMPT_ARGV_LIMIT = 64 * 1024
INTERRUPTED = "You were interrupted; continue."
MAILBOX_HEADER = "Messages for you through the cluster mailbox:"
TERMINAL = machines.SESSION.terminal
#: Roles run in the clone (cwd) and on the cluster branch; the others in a task worktree
CLONE_ROLES = ("lead", "reviewer")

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


class DuplicateName(SessionError):
    code = "duplicate_name"


class ResumeRefused(SessionError):
    code = "resume_refused"


class ResumeForked(SessionError):
    code = "resume_forked"


class StopFailed(SessionError):
    code = "stop_failed"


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
            timeout: float = CLI_TIMEOUT_S) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(["claude", *args], cwd=cwd, env=dict(env), capture_output=True,
                              text=True, timeout=timeout)
    except FileNotFoundError as e:
        raise CliMissing("claude is not on PATH") from e
    except subprocess.TimeoutExpired as e:
        raise StartFailed(f"claude {' '.join(args[:2])} took over {timeout} s") from e


def _base_env(env: Mapping[str, str] | None) -> dict[str, str]:
    return dict(os.environ if env is None else env)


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


def _wait_appear(short: str, env: Mapping[str, str], wait: float) -> roster.Row | None:
    deadline = time.monotonic() + wait
    while True:
        row = roster.by_short(roster.list_all(env), short)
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


def _lose(conn: sqlite3.Connection, session_id: str, reason: str, now: float | None = None,
          **fields: Any) -> sqlite3.Row | None:
    """Move a non-terminal session to `lost` with `reason` on its event; None if it already
    was terminal"""
    with db.write(conn):
        row = session_row(conn, session_id)
        if row["state"] in TERMINAL:
            return None
        return machines.move_session(conn, session_id, row["state"], "lost",
                                     fields={"reason": reason, **fields}, now=now)


def _record_ids(conn: sqlite3.Connection, session_id: str, entry: roster.Row) -> sqlite3.Row:
    """Adopt a roster entry: its ids go on the row, once"""
    with db.write(conn):
        conn.execute("UPDATE sessions SET claude_session_id = ?, short_id = ?"
                     " WHERE session_id = ? AND claude_session_id IS NULL",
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
           home: Path | None) -> tuple[Path, str]:
    """The session's cwd and CLUSTER_BRANCH"""
    cid = order["cluster_id"]
    if role in CLONE_ROLES:
        return layout.clone_dir(cid, home), layout.cluster_branch(cid, order["default_branch"])
    assert task_id is not None
    task = _task(conn, task_id)
    branch = task["branch"] or layout.task_branch(cid, task_id, order["default_branch"])
    return layout.task_worktree(cid, task_id, home), branch


def default_prompt(conn: sqlite3.Connection, order: sqlite3.Row, task_id: str | None) -> str:
    """The first prompt: the order's (lead) or the task's (others) title and brief"""
    if task_id is None:
        return f"Order {order['order_id']}: {order['title']}\n\n{order['brief']}"
    task = _task(conn, task_id)
    return f"Task {task_id}: {task['title']}\n\n{task['brief']}"


def _compose(conn: sqlite3.Connection, row: sqlite3.Row, order: sqlite3.Row,
             cluster_bin: str, home: Path | None) -> harness.Composed:
    bundle = _bundle(row["bundle"], home)
    _, branch = _where(conn, order, row["role"], row["task_id"], home)
    ctx = harness.SessionContext(
        role=row["role"], session_id=row["session_id"], cluster_home=str(layout.home_dir(home)),
        home=str(Path.home()), branch=branch, settings_path=row["settings_path"],
        cluster_bin=cluster_bin, model=order["model"], effort=order["effort"])
    return harness.compose(bundle, row["role"], ctx)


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
    trust.ensure_trusted(conn, order["order_id"], config=config, home=home)


def spawn_argv(name: str, composed: harness.Composed, prompt_arg: str) -> list[str]:
    """`claude` arguments of a start: never used for a resume"""
    return ["--bg", "-n", name, *composed.flags, "--", prompt_arg]


def resume_argv(claude_session_id: str, message: str) -> list[str]:
    """`claude` arguments of a resume: bare, always (step 6: any flag forks)"""
    return ["--bg", "--resume", claude_session_id, "--", message]


# -- spawn


def spawn(conn: sqlite3.Connection, order_id: str, role: str, task_id: str | None = None, *,
          prompt: str | None = None, parent_session_id: str | None = None,
          cluster_bin: str = "cluster", env: Mapping[str, str] | None = None,
          config: Path | None = None, home: Path | None = None,
          now: float | None = None) -> sqlite3.Row:
    """Start the order's `role` session (for `task_id`; none for the lead) and return its row.

    Idempotent: while the order has a non-terminal session for this role and task, that one is
    finished (if a crash left it unrecorded) and returned; nothing is started twice. Raises a
    `StartFailed` subclass (the session is then `lost` with that reason) or `DuplicateName`."""
    if role not in harness.ROLES:
        raise VerbError("bad_args", detail=f"unknown role {role!r}")
    if (role == "lead") != (task_id is None):
        raise VerbError("bad_args", detail="the lead has no task; every other role has one")
    order = order_row(conn, order_id)
    if order["state"] in machines.CLUSTER.terminal:
        raise StateChanged(order["state"])
    row = _find_or_insert(conn, order, role, task_id, prompt, parent_session_id, home, now)
    if row["claude_session_id"]:
        return row
    return _start(conn, row, order, cluster_bin=cluster_bin, env=env, config=config, home=home)


def _find_or_insert(conn: sqlite3.Connection, order: sqlite3.Row, role: str,
                    task_id: str | None, prompt: str | None, parent: str | None,
                    home: Path | None, now: float | None) -> sqlite3.Row:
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
            n = conn.execute("SELECT COUNT(*) FROM sessions WHERE order_id = ? AND role = ?"
                             " AND task_id IS ?", (order["order_id"], role, task_id)
                             ).fetchone()[0] + 1
            sid = ids.new_id("session")
            name = session_name(cid, role, task_id, n)
            path = prompt_path(cid, sid, home)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
            try:
                conn.execute(
                    "INSERT INTO sessions (session_id, name, order_id, task_id, role,"
                    " parent_session_id, cwd, settings_path, state, bundle, model, effort,"
                    " created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'spawning', ?, ?, ?, ?)",
                    (sid, name, order["order_id"], task_id, role, parent, str(cwd),
                     str(settings_path(cid, sid, home)), bundle.ref,
                     order["model"] or spec["model"], order["effort"] or spec["effort"], ts))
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
    """Run the CLI for a recorded, unstarted `spawning` row, unless the roster already has a
    session by its name (a start that happened but was not recorded): adopt that one"""
    sid = row["session_id"]
    base = _base_env(env)
    if shutil.which("claude", path=base.get("PATH")) is None:
        _lose(conn, sid, CliMissing.code)
        raise CliMissing("claude is not on PATH", session_id=sid)
    composed = _compose(conn, row, order, cluster_bin, home)
    composed.write()
    _guard(conn, row, order, config, home)
    named = roster.by_name(roster.list_all(base), row["name"])
    if len(named) > 1:
        _lose(conn, sid, DuplicateName.code)
        raise DuplicateName(f"{len(named)} roster sessions are named {row['name']}",
                            session_id=sid, short_ids=[r.short_id for r in named])
    if named:
        return _record_ids(conn, sid, named[0])
    try:
        p = _claude(spawn_argv(row["name"], composed, _prompt_arg(row, order["cluster_id"], home)),
                    row["cwd"],
                    composed.process_env(base))
        if p.returncode != 0:
            raise classify((p.stderr + "\n" + p.stdout).strip(), p.returncode)
        short = short_id_of(p.stdout)
        if short is None:
            raise StartFailed(f"claude --bg printed no session id: {p.stdout.strip()[:300]}")
        entry = _wait_appear(short, base, APPEAR_WAIT_S)
        if entry is None:
            raise StartFailed(f"session {short} never appeared in the roster")
    except StartFailed as e:
        _lose(conn, sid, e.code, detail=e.detail[:300])
        e.fields["session_id"] = sid
        raise
    return _record_ids(conn, sid, entry)


# -- the role check


def check_agent(conn: sqlite3.Connection, session_id: str, agent_type: str | None, *,
                env: Mapping[str, str] | None = None) -> bool:
    """Whether the session runs as its role. `agent_type` is the first hook payload's (absent:
    None). Step 6: a definition found nowhere starts silently with the default prompt; such a
    session is stopped and `lost` (reason `agent_missing`, its event names what ran)."""
    row = session_row(conn, session_id)
    expected = f"cluster-{row['role']}"
    if agent_type == expected:
        return True
    if row["state"] in TERMINAL:
        return False
    if row["short_id"]:
        stop_process(row["short_id"], env)
        with db.write(conn):
            conn.execute("UPDATE sessions SET stopped_at = ? WHERE session_id = ?",
                         (db.now(), session_id))
    _lose(conn, session_id, "agent_missing", agent_type=agent_type, expected=expected)
    return False


# -- resume, stop, mail


def resume(conn: sqlite3.Connection, session_id: str, message: str, *,
           env: Mapping[str, str] | None = None, config: Path | None = None,
           home: Path | None = None, stop_wait: float = STOP_WAIT_S) -> sqlite3.Row:
    """Hand a recorded session `message` by a guarded, bare resume (design 3.4). On success
    the session is `working` and not marked stopped. `ResumeRefused` and `ResumeForked` leave it
    `lost`; `StopFailed` and a `StartFailed` from the CLI leave it as it was."""
    row = session_row(conn, session_id)
    if row["state"] in TERMINAL:
        raise StateChanged(row["state"])
    cid = row["claude_session_id"]
    if not cid:
        raise ResumeRefused("never started: nothing to resume", session_id=session_id)
    order = order_row(conn, row["order_id"])
    _guard(conn, row, order, config, home)
    base = _base_env(env)
    entry = roster.by_id(roster.list_all(base), cid)
    # 1. not in the roster: a bare resume would lose the settings, flags would fork
    if entry is None:
        _lose(conn, session_id, "not_in_roster")
        raise ResumeRefused("not in the roster", session_id=session_id, reason="not_in_roster")
    # 2. the saved options must carry our settings file
    if not carries_settings(saved_flags(entry.short_id, base), row["settings_path"]):
        _lose(conn, session_id, "settings_not_carried")
        raise ResumeRefused(f"saved options lack --settings {row['settings_path']}",
                            session_id=session_id, reason="settings_not_carried")
    # 3. a process, or no process without our stop: stop it first and wait for the pid
    if entry.alive or row["stopped_at"] is None:
        if not stop_process(entry.short_id, base, stop_wait):
            raise StopFailed(f"session {entry.short_id} would not stop", session_id=session_id)
        with db.write(conn):
            conn.execute("UPDATE sessions SET stopped_at = ? WHERE session_id = ?",
                         (db.now(), session_id))
    # 4. bare resume; a different short id is a copy
    p = _claude(resume_argv(cid, message), row["cwd"], harness.scrub_env(base))
    if p.returncode != 0:
        raise classify((p.stderr + "\n" + p.stdout).strip(), p.returncode)
    got = short_id_of(p.stdout)
    if got != entry.short_id:
        if got is not None:
            stop_process(got, base, stop_wait)
            remove_process(got, base)
        _lose(conn, session_id, "forked", copy=got)
        raise ResumeForked(f"resume started a copy ({got}): {p.stderr.strip()[:200]}",
                           session_id=session_id, copy=got)
    with db.write(conn):
        conn.execute("UPDATE sessions SET stopped_at = NULL WHERE session_id = ?",
                     (session_id,))
        now_row = session_row(conn, session_id)
        if now_row["state"] in ("idle", "parked"):
            now_row = machines.move_session(conn, session_id, now_row["state"], "working",
                                            fields={"reason": "resumed"})
    return now_row


def stop(conn: sqlite3.Connection, session_id: str, *, end: bool = False,
         remove: bool = False, env: Mapping[str, str] | None = None,
         wait: float = STOP_WAIT_S) -> sqlite3.Row:
    """Stop the session's process (recorded as stopped by us, guard 3); `end` also moves it
    to `ended`, `remove` also runs `claude rm`. Idempotent."""
    row = session_row(conn, session_id)
    if row["short_id"]:
        if not stop_process(row["short_id"], env, wait):
            raise StopFailed(f"session {row['short_id']} would not stop", session_id=session_id)
        if remove:
            remove_process(row["short_id"], env)
    with db.write(conn):
        if row["short_id"]:
            conn.execute("UPDATE sessions SET stopped_at = ? WHERE session_id = ?"
                         " AND stopped_at IS NULL", (db.now(), session_id))
        row = session_row(conn, session_id)
        if end and row["state"] not in TERMINAL:
            row = machines.move_session(conn, session_id, row["state"], "ended",
                                        fields={"reason": "stopped"})
    return row


def _pending_mail(conn: sqlite3.Connection, row: sqlite3.Row) -> list[sqlite3.Row]:
    """Undelivered messages for the session (NULL `to_session_id`: the order's lead)"""
    return conn.execute(
        "SELECT id, sender, body FROM messages WHERE order_id = ? AND delivered_at IS NULL"
        " AND (to_session_id = ? OR (to_session_id IS NULL AND ? = 'lead')) ORDER BY id",
        (row["order_id"], row["session_id"], row["role"])).fetchall()


def send(conn: sqlite3.Connection, session_id: str, *, env: Mapping[str, str] | None = None,
         config: Path | None = None, home: Path | None = None) -> list[int]:
    """Deliver an idle or parked session's pending mail by guarded resume (design 3.4
    "Mailbox"; a working session gets it from PostToolUse). Returns the message ids marked
    delivered (`via = 'resume'`); none when there is no mail or the session is not idle or
    parked. At least once: a crash after the resume and before the mark resends."""
    row = session_row(conn, session_id)
    if row["state"] not in ("idle", "parked"):
        return []
    mail = _pending_mail(conn, row)
    if not mail:
        return []
    body = MAILBOX_HEADER + "\n\n" + "\n\n".join(f"[from {m['sender']}] {m['body']}"
                                                  for m in mail)
    resume(conn, session_id, body, env=env, config=config, home=home)
    ids_ = [m["id"] for m in mail]
    with db.write(conn):
        marks = ",".join("?" * len(ids_))
        conn.execute(f"UPDATE messages SET delivered_at = ?, via = 'resume'"
                     f" WHERE delivered_at IS NULL AND id IN ({marks})", (db.now(), *ids_))
    return ids_


# -- reconcile


@dataclass(frozen=True)
class Decision:
    """What `reconcile_one` did: `none` (terminal), `keep`, `wait`, `adopted`, `respawned`,
    `resumed`, `lost`, or `error` (a resume the CLI refused for a reason that may pass, such as
    a usage limit; the session is left as it was)"""

    session_id: str
    action: str
    state: str
    reason: str | None = None
    #: Other roster sessions with this session's name (forked copies): reported, never killed
    copies: list[str] = field(default_factory=list)


def reconcile_one(conn: sqlite3.Connection, session_id: str, rows: Sequence[roster.Row], *,
                  pidless_since: MutableMapping[str, float] | None = None,
                  now: float | None = None, restart_window: float = RESTART_WINDOW_S,
                  spawn_timeout: float = SPAWN_TIMEOUT_S, cluster_bin: str = "cluster",
                  env: Mapping[str, str] | None = None, config: Path | None = None,
                  home: Path | None = None) -> Decision:
    """Decide one session against a roster read (`roster.read`) and act (design 3.2):

    - unrecorded (`spawning`, no id): one roster entry by name: adopt; several: `lost`
      (`duplicate_name`); none for `spawn_timeout`: start again once, then `lost`;
    - recorded but not in the roster: `lost` (`not_in_roster`);
    - a live pid: keep;
    - no process, and we stopped it, or it is `idle`/`parked`: keep (the next message resumes);
    - no process, `working`/`spawning`, not stopped by us: wait `restart_window` from when the
      caller first saw it so (`pidless_since`, which the caller keeps between ticks: the CLI
      restarts a killed session by itself, step 6), then a guarded resume "You were
      interrupted; continue." Refused or forked: `lost`.
    """
    ts = db.now() if now is None else now
    seen = pidless_since if pidless_since is not None else {}
    row = session_row(conn, session_id)
    if row["state"] in TERMINAL:
        seen.pop(session_id, None)
        return Decision(session_id, "none", row["state"])
    cid = row["claude_session_id"]
    if not cid:
        return _reconcile_unrecorded(conn, row, rows, ts, spawn_timeout, cluster_bin, env,
                                     config, home)
    entry = roster.by_id(rows, cid)
    copies = [r.short_id for r in roster.by_name(rows, row["name"]) if r.session_id != cid]
    if entry is None:
        seen.pop(session_id, None)
        _lose(conn, session_id, "not_in_roster", now=ts)
        return Decision(session_id, "lost", "lost", "not_in_roster", copies)
    if entry.alive:
        seen.pop(session_id, None)
        return Decision(session_id, "keep", row["state"], copies=copies)
    if row["stopped_at"] is not None or row["state"] in ("idle", "parked"):
        return Decision(session_id, "keep", row["state"], copies=copies)
    since = seen.setdefault(session_id, ts)
    if ts - since < restart_window:
        return Decision(session_id, "wait", row["state"], "restart_window", copies)
    seen.pop(session_id, None)
    try:
        resumed = resume(conn, session_id, INTERRUPTED, env=env, config=config, home=home)
    except (ResumeRefused, ResumeForked) as e:
        return Decision(session_id, "lost", "lost", e.fields.get("reason") or e.code, copies)
    except SessionError as e:
        return Decision(session_id, "error", session_row(conn, session_id)["state"], e.code,
                        copies)
    return Decision(session_id, "resumed", resumed["state"], "interrupted", copies)


def _reconcile_unrecorded(conn: sqlite3.Connection, row: sqlite3.Row,
                          rows: Sequence[roster.Row], ts: float, spawn_timeout: float,
                          cluster_bin: str, env: Mapping[str, str] | None,
                          config: Path | None, home: Path | None) -> Decision:
    sid = row["session_id"]
    named = roster.by_name(rows, row["name"])
    if len(named) > 1:
        _lose(conn, sid, DuplicateName.code, now=ts)
        return Decision(sid, "lost", "lost", DuplicateName.code, [r.short_id for r in named])
    if named:
        adopted = _record_ids(conn, sid, named[0])
        return Decision(sid, "adopted", adopted["state"])
    if ts - row["created_at"] < spawn_timeout:
        return Decision(sid, "wait", row["state"], "spawning")
    if row["respawns"] >= SPAWN_RESPAWNS:
        _lose(conn, sid, "spawn_timeout", now=ts)
        return Decision(sid, "lost", "lost", "spawn_timeout")
    with db.write(conn):
        conn.execute("UPDATE sessions SET respawns = respawns + 1 WHERE session_id = ?"
                     " AND respawns = ?", (sid, row["respawns"]))
    try:
        started = _start(conn, session_row(conn, sid), order_row(conn, row["order_id"]),
                         cluster_bin=cluster_bin, env=env, config=config, home=home)
    except SessionError as e:
        return Decision(sid, "lost", session_row(conn, sid)["state"], e.code)
    return Decision(sid, "respawned", started["state"])


# -- usage


def start_context_target(bundle: harness.Bundle, role: str) -> int | None:
    """The bundle's target for the role (3.5): the lead's, or the worker's for the roles that
    run as workers"""
    targets = bundle.manifest["start_context_target"]
    if role == "lead":
        return targets["lead"]
    return targets["worker"] if role in ("worker", "integrator") else None


def record_usage(conn: sqlite3.Connection, session_id: str, *,
                 home: Path | None = None) -> transcript.Usage | None:
    """Count the transcript past the stored offset into the session's columns: the offset,
    `start_context` (once), `last_wake_calls` and `last_wake_reads` (the latest turn with
    calls), and `usage` (running totals plus `api_calls`, `context_now` and
    `start_context_target`), with a `session` event. Compare-and-set on the offset, so two
    readers never count a stretch twice; None when nothing was read or another reader won."""
    row = session_row(conn, session_id)
    if not row["transcript_path"]:
        return None
    u = transcript.usage(row["transcript_path"], row["transcript_offset"] or 0)
    if u.offset == u.from_offset == (row["transcript_offset"] or 0):
        return None
    target = None
    if row["bundle"]:
        try:
            target = start_context_target(_bundle(row["bundle"], home), row["role"])
        except harness.BundleError:
            target = None
    total = json.loads(row["usage"]) if row["usage"] else {}
    for k, v in u.totals().items():
        total[k] = int(total.get(k, 0)) + v
    if u.context_now is not None:
        total["context_now"] = u.context_now
    total["start_context_target"] = target
    sets: dict[str, Any] = {"transcript_offset": u.offset, "usage": json.dumps(total,
                                                                               sort_keys=True)}
    start = row["start_context"]
    if start is None and u.start_context is not None:
        start = sets["start_context"] = u.start_context
    wake = u.last_wake
    if wake is not None:
        sets.update(last_wake_calls=wake.api_calls, last_wake_reads=wake.first_call_reads)
    with db.write(conn):
        assignments = ", ".join(f"{k} = ?" for k in sets)
        cur = conn.execute(f"UPDATE sessions SET {assignments} WHERE session_id = ?"
                           " AND transcript_offset = ?",
                           (*sets.values(), session_id, row["transcript_offset"] or 0))
        if cur.rowcount != 1:
            return None
        if wake is not None:
            events.append_for_order(
                conn, "session", row["order_id"], session_id=session_id, role=row["role"],
                task_id=row["task_id"], parent_session_id=row["parent_session_id"],
                state=row["state"], model=row["model"], transcript_path=row["transcript_path"],
                api_calls=wake.api_calls, first_call_reads=wake.first_call_reads,
                last_call_reads=wake.last_call_reads, start_context=start,
                start_context_target=target, usage=wake.totals())
    return u


# -- cleanup (step 5's seam)


def stop_sessions(conn: sqlite3.Connection, order_id: str, *,
                  env: Mapping[str, str] | None = None,
                  wait: float = STOP_WAIT_S) -> list[str]:
    """Stop and `claude rm` every session of the order, the CLI's copies under its names and
    an unrecorded start included; non-terminal rows go to `ended`. Returns the session ids
    this run stopped, removed or ended (empty on a re-run). `cleanup.cleanup`'s
    `stop_sessions` seam: pass `stop_sessions_for(conn)`."""
    base = _base_env(env)
    rows = conn.execute("SELECT * FROM sessions WHERE order_id = ? ORDER BY created_at",
                        (order_id,)).fetchall()
    listed = roster.list_all(base)
    done: list[str] = []
    for row in rows:
        mine = [r for r in listed if r.name == row["name"]
                or (row["claude_session_id"] and r.session_id == row["claude_session_id"])]
        for entry in mine:
            if not stop_process(entry.short_id, base, wait):
                raise StopFailed(f"session {entry.short_id} would not stop",
                                 session_id=row["session_id"])
            remove_process(entry.short_id, base)
        with db.write(conn):
            current = session_row(conn, row["session_id"])
            if mine and current["claude_session_id"]:
                conn.execute("UPDATE sessions SET stopped_at = COALESCE(stopped_at, ?)"
                             " WHERE session_id = ?", (db.now(), row["session_id"]))
            ended = current["state"] not in TERMINAL
            if ended:
                machines.move_session(conn, row["session_id"], current["state"], "ended",
                                      fields={"reason": "cleanup"})
        if mine or ended:
            done.append(row["session_id"])
    return done


def stop_sessions_for(conn: sqlite3.Connection, **kw: Any) -> Callable[[str], list[str]]:
    """`stop_sessions` bound to a connection, in the shape `cleanup.cleanup` takes"""
    return lambda order_id: stop_sessions(conn, order_id, **kw)
