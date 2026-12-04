"""`cluster hook`: the one hook every cluster session runs (design 3.7)

Registered by the settings file (`harness.hook_entries`) for PreToolUse with no matcher,
PostToolUse, Stop and StopFailure. The event comes from the payload's `hook_event_name`
(`cluster hook <event>` also works; an argument that disagrees with the payload is refused).
The session is identified by the payload's real `session_id` plus the CLUSTER_* names the
settings file puts in the hook's environment, never by anything the command line says.

- **PreToolUse** decides before touching the database (`guards`), from the tool input and its
  own environment. A refusal exits 2 with one short line on stderr; `guard_refused` is recorded
  best-effort afterwards. Any exception, a malformed payload, a missing identity, or a store
  locked past `HOOK_BUSY_MS` while writing a verb record also exits 2: it fails closed. An
  allowed session verb (2.2) is recorded in `verb_calls` (`tool_use_id`, Claude `session_id`,
  `CLUSTER_SESSION`, the command) before the call runs; the verb consumes that record (step 10).
  A bundle's own steps (`pre_steps`) run first and may rewrite the input; the guard checks the
  input they leave, and only that input goes out as `updatedInput`, so no step runs after the
  check. The v0 manifest has no hooks key (3.6 refuses `hooks`), so the CLI passes none.
- **PostToolUse** records hook activity (`last_hook_at`, stall detection), moves a `spawning` or
  `idle` session to `working`, records touched paths (a write tool's file; after Bash, the
  worktree's changed names from one bounded `git status`), flags a cluster clone whose
  `core.hooksPath` no longer names the pinned hooks (`guard_refused`, rule
  `hooks_path_changed`: recorded, not blocked), and hands the session its pending
  mailbox messages as `additionalContext`, marking them delivered in a transaction that
  commits only after the text is flushed (each message carries its id, so a repeat after a
  failed commit is recognisable).
- **Stop**, **StopFailure** record the turn's end and usage: the transcript from the stored
  offset, one API call per distinct assistant `message.id`; the session goes `working` to
  `idle` (a `parked` one stays parked) with a `session` event carrying the turn's usage.

PostToolUse, Stop and StopFailure never block: a failure is one line on stderr and exit 0.
An event name the hook does not know exits 2 when the payload is shaped like a PreToolUse
(fail closed), 0 otherwise. The hook never creates the store: without one a verb call is
refused, and the other events do nothing.
"""

import json
import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import IO, Any

from . import guards

PRE, POST, STOP, STOP_FAILURE = "PreToolUse", "PostToolUse", "Stop", "StopFailure"
EVENTS = (PRE, POST, STOP, STOP_FAILURE)
#: How long the hook waits for the store's write lock; past it a PreToolUse fails closed
HOOK_BUSY_MS = 2000
#: The best-effort `guard_refused` record waits less: the decision is already made
REFUSAL_BUSY_MS = 500
#: After Bash, one `git status` in the worktree, bounded in time and in names kept
STATUS_TIMEOUT_S = 2.0
MAX_TOUCHED = 500
#: At most this much transcript is read per Stop
MAX_TRANSCRIPT_BYTES = 64 * 1024 * 1024
MAILBOX_HEADER = "Messages for you through the cluster mailbox:"


def main(verb: str, argv: list[str]) -> int:
    """`cluster hook [<event>]`: the payload on stdin"""
    try:
        raw = sys.stdin.read()
    except Exception as e:  # noqa: BLE001 - fail closed, whatever the event
        print(f"cluster hook: unreadable stdin: {e}", file=sys.stderr)
        return 2
    return run(argv, raw, os.environ, sys.stdout, sys.stderr)


def run(argv: Sequence[str], raw: str, env: Mapping[str, str], out: IO[str], err: IO[str],
        pre_steps: Sequence[guards.PreStep] = ()) -> int:
    arg_event = argv[0] if argv else None
    try:
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            raise ValueError("not a JSON object")
    except ValueError as e:
        err.write(f"cluster: refused (malformed): the hook payload: {e}\n")
        return 0 if arg_event in (POST, STOP, STOP_FAILURE) else 2
    named = payload.get("hook_event_name")
    if arg_event is not None and named is not None and arg_event != named:
        err.write(f"cluster: refused (malformed): event {named!r}, argument {arg_event!r}\n")
        return 2 if PRE in (arg_event, named) else 0
    event = named or arg_event
    if event == PRE:
        return pre_tool_use(payload, env, out, err, pre_steps)
    if event not in (POST, STOP, STOP_FAILURE):
        if event is None:
            err.write("cluster: refused (malformed): no hook event\n")
            return 2
        if "tool_input" in payload and "tool_response" not in payload:
            # shaped like a PreToolUse: an event name the hook does not know must not allow it
            err.write(f"cluster: refused (malformed): unknown event {event!r}\n")
            return 2
        err.write(f"cluster hook: unknown event {event!r} ignored\n")
        return 0
    try:
        if event == POST:
            post_tool_use(payload, env, out)
        else:
            stop(payload, env)
    except Exception as e:  # noqa: BLE001 - these events never block (3.7)
        err.write(f"cluster hook {event}: {type(e).__name__}: {e}\n")
    return 0


# -- PreToolUse


def pre_tool_use(payload: dict[str, Any], env: Mapping[str, str], out: IO[str], err: IO[str],
                 pre_steps: Sequence[guards.PreStep] = ()) -> int:
    """The guard; 0 allows, 2 refuses. Nothing escapes: an exception refuses"""
    try:
        try:
            ctx = guards.context(env, payload.get("cwd"))
        except guards.IdentityError as e:
            err.write(f"cluster: refused (identity): {e}\n")
            return 2
        tool = payload.get("tool_name")
        original = payload.get("tool_input")
        tool_input = original
        refusal: guards.Refusal | None = None
        for step in pre_steps:
            if not isinstance(tool_input, dict) or not isinstance(tool, str):
                break
            result = step(tool, json.loads(json.dumps(tool_input)))
            if isinstance(result, guards.Refusal):
                refusal = result
                break
            if not isinstance(result, dict):
                refusal = guards.Refusal("malformed", "a bundle step returned no tool input")
                break
            tool_input = result
        decision = guards.Decision(refusal) if refusal else guards.decide(tool, tool_input, ctx)
        if decision.refusal is not None:
            err.write(f"cluster: refused ({decision.refusal.rule}): {decision.refusal.reason}\n")
            err.flush()
            _record_refusal(ctx, tool, decision.refusal.rule, err)
            return 2
        if decision.verb is not None:
            assert isinstance(tool_input, dict)
            _record_verb(ctx, payload, tool_input["command"])
        if tool_input != original:
            out.write(json.dumps({"hookSpecificOutput": {
                "hookEventName": PRE, "updatedInput": tool_input}}) + "\n")
        return 0
    except BaseException as e:  # noqa: BLE001 - fail closed on anything, a locked store included
        err.write(f"cluster: refused (internal): {type(e).__name__}: {e}\n")
        return 2


class StoreAbsent(RuntimeError):
    """The cluster store does not exist: the hook never creates it"""


def _connect(cluster_home: str, busy_ms: int) -> Any:
    from . import db, home

    path = home.db_path(Path(cluster_home))
    if not path.is_file():
        raise StoreAbsent(f"no cluster store at {path}")
    conn = db.connect(path)
    conn.execute(f"PRAGMA busy_timeout = {int(busy_ms)}")
    return conn


def _record_verb(ctx: guards.Context, payload: dict[str, Any], command: str) -> None:
    """The role-identity record a session verb takes its caller from (3.7). Raises on any
    failure, which refuses the call"""
    from . import db

    use_id = payload.get("tool_use_id")
    claude_id = payload.get("session_id")
    if not isinstance(use_id, str) or not use_id or not isinstance(claude_id, str):
        raise ValueError("a session verb needs the payload's tool_use_id and session_id")
    conn = _connect(ctx.cluster_home, HOOK_BUSY_MS)
    try:
        with db.write(conn):
            row = conn.execute("SELECT claude_session_id, session_id, command FROM verb_calls"
                               " WHERE tool_use_id = ?", (use_id,)).fetchone()
            if row is None:
                conn.execute("INSERT INTO verb_calls (tool_use_id, claude_session_id, session_id,"
                             " command, created_at) VALUES (?, ?, ?, ?, ?)",
                             (use_id, claude_id, ctx.session, command, db.now()))
            elif tuple(row) != (claude_id, ctx.session, command):
                raise ValueError(f"tool_use_id {use_id} already recorded for another call")
    finally:
        conn.close()


def _record_refusal(ctx: guards.Context, tool: Any, rule: str, err: IO[str]) -> None:
    """`guard_refused` (2.3), best-effort: no command text"""
    from . import db, events

    try:
        conn = _connect(ctx.cluster_home, REFUSAL_BUSY_MS)
        try:
            with db.write(conn):
                row = conn.execute("SELECT order_id FROM sessions WHERE session_id = ?",
                                   (ctx.session,)).fetchone()
                fields = {"session_id": ctx.session, "rule": rule,
                          "tool": tool if isinstance(tool, str) else None}
                if row is not None:
                    events.append_for_order(conn, "guard_refused", row["order_id"], **fields)
                else:
                    events.append(conn, "guard_refused", **fields)
        finally:
            conn.close()
    except StoreAbsent:
        return  # no store, nothing to record into; the refusal stands and is already explained
    except Exception as e:  # noqa: BLE001 - best effort, the refusal stands
        err.write(f"cluster hook: guard_refused not recorded: {type(e).__name__}: {e}\n")


# -- PostToolUse


def _session(conn: Any, ctx: guards.Context, payload: dict[str, Any]) -> Any:
    """This session's row, or None when there is none or the payload names another Claude
    session (a forked copy runs with the same environment)"""
    row = conn.execute("SELECT * FROM sessions WHERE session_id = ?", (ctx.session,)).fetchone()
    if row is None:
        return None
    claude_id = payload.get("session_id")
    if row["claude_session_id"] and claude_id and row["claude_session_id"] != claude_id:
        return None
    return row


def touched_paths(tool: Any, tool_input: Any, ctx: guards.Context) -> list[str]:
    """Worktree-relative paths this call touched: a write tool's file, or after Bash the
    worktree's changed and untracked names (one bounded `git status`; nothing on failure)"""
    if ctx.role not in guards.PUSHERS or not isinstance(tool_input, dict):
        return []
    root = ctx.own[0]
    if tool in guards.WRITE_TOOLS:
        path = tool_input.get("file_path", tool_input.get("notebook_path"))
        if not isinstance(path, str) or not path:
            return []
        p = os.path.normpath(path if path.startswith("/") else os.path.join(ctx.cwd, path))
        return [os.path.relpath(p, root)] if p.startswith(root + "/") else []
    if tool != "Bash" or not os.path.isdir(root):
        return []
    import subprocess

    # no repository-controlled program may run: no fsmonitor, no hooks, no global or system
    # configuration, a minimal environment
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": ctx.home, "LC_ALL": "C",
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
           "GIT_TERMINAL_PROMPT": "0"}
    try:
        proc = subprocess.run(
            ["git", "--no-optional-locks", "-c", "core.fsmonitor=false",
             "-c", f"core.hooksPath={os.devnull}", "-c", "core.untrackedCache=false",
             "-C", root, "status", "--porcelain=v1", "-z", "--untracked-files=all",
             "--ignore-submodules=all"],
            capture_output=True, timeout=STATUS_TIMEOUT_S, env=env, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0:
        return []
    entries = proc.stdout.decode("utf-8", "replace").split("\0")
    out: list[str] = []
    i = 0
    while i < len(entries) and len(out) < MAX_TOUCHED:
        entry = entries[i]
        i += 1
        if len(entry) < 4:
            continue
        out.append(entry[3:])
        if entry[0] in "RC" and i < len(entries):
            out.append(entries[i])  # the rename's source
            i += 1
    return out[:MAX_TOUCHED]


def clone_hooks_path(ctx: guards.Context) -> str | None:
    """`core.hooksPath` as the cluster clone's own config file sets it (read as a file, no git
    process); None when there is no clone"""
    path = f"{ctx.cluster_home}/clusters/{ctx.cluster_id}/clone/.git/config"
    try:
        with open(path) as f:
            text = f.read(1024 * 1024)
    except OSError:
        return None
    section, value = "", ""
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("["):
            section = line.strip("[]").split()[0].casefold() if line.strip("[]") else ""
        elif section == "core" and "=" in line:
            key, _, v = line.partition("=")
            if key.strip().casefold() == "hookspath":
                value = v.strip().strip('"')
    return value


def post_tool_use(payload: dict[str, Any], env: Mapping[str, str], out: IO[str]) -> None:
    from . import db, events, machines

    ctx = guards.context(env, payload.get("cwd"))
    paths = touched_paths(payload.get("tool_name"), payload.get("tool_input"), ctx)
    hooks_path = clone_hooks_path(ctx) if payload.get("tool_name") == "Bash" else None
    pinned = f"{ctx.cluster_home}/hooks/session"
    conn = _connect(ctx.cluster_home, HOOK_BUSY_MS)
    try:
        with db.write(conn):
            row = _session(conn, ctx, payload)
            if row is None:
                return
            now = db.now()
            conn.execute("UPDATE sessions SET last_hook_at = ? WHERE session_id = ?",
                         (now, ctx.session))
            if row["state"] in ("spawning", "idle"):
                machines.move_session(conn, ctx.session, row["state"], "working", now=now)
            if row["task_id"] and paths:
                conn.executemany(
                    "INSERT OR IGNORE INTO touched_paths (task_id, path, session_id)"
                    " VALUES (?, ?, ?)", [(row["task_id"], p, ctx.session) for p in paths])
            if hooks_path is not None and hooks_path != pinned:
                # never blocks: the supervisor re-pins it (step 5's ensure_guard)
                events.append_for_order(conn, "guard_refused", row["order_id"], ts=now,
                                        session_id=ctx.session, tool="Bash",
                                        rule="hooks_path_changed")
            context = _deliver(conn, row, now)
            if context is not None:
                # marked in this transaction, which commits only after the text is flushed:
                # a failed write rolls the marks back; a failed commit redelivers, and the
                # message ids in the text let the session see a repeat for what it is
                out.write(json.dumps({"hookSpecificOutput": {
                    "hookEventName": POST, "additionalContext": context}}) + "\n")
                out.flush()
    finally:
        conn.close()


def _deliver(conn: Any, row: Any, now: float) -> str | None:
    """Pending messages for this session (NULL `to_session_id`: the order's lead), marked
    delivered by hook in the caller's transaction; their text, or None"""
    msgs = conn.execute(
        "SELECT id, sender, body FROM messages WHERE order_id = ? AND delivered_at IS NULL"
        " AND (to_session_id = ? OR (to_session_id IS NULL AND ? = 'lead')) ORDER BY id",
        (row["order_id"], row["session_id"], row["role"])).fetchall()
    if not msgs:
        return None
    ids = [m["id"] for m in msgs]
    marks = ",".join("?" * len(ids))
    cur = conn.execute(f"UPDATE messages SET delivered_at = ?, via = 'hook'"
                       f" WHERE delivered_at IS NULL AND id IN ({marks})", (now, *ids))
    if cur.rowcount != len(ids):
        raise RuntimeError("a message was delivered twice")
    parts = [f"[message {m['id']} from {m['sender']}] {m['body']}" for m in msgs]
    return MAILBOX_HEADER + "\n\n" + "\n\n".join(parts)


# -- Stop, StopFailure


def read_turn(path: str, offset: int) -> tuple[dict[str, int], int]:
    """Usage in the transcript past `offset`: one API call per distinct assistant `message.id`
    (each content block repeats the id and the usage). Returns the turn's figures and the
    offset after the last complete line"""
    turn = {"api_calls": 0, "first_call_reads": 0, "last_call_reads": 0, "input": 0,
            "output": 0, "cache_read": 0, "cache_write": 0}
    try:
        with open(path, "rb") as f:
            size = f.seek(0, 2)
            if size < offset:
                offset = 0  # rewritten from scratch
            f.seek(offset)
            data = f.read(MAX_TRANSCRIPT_BYTES)
    except OSError:
        return turn, offset
    end = data.rfind(b"\n")
    if end < 0:
        return turn, offset
    calls: dict[str, dict[str, Any]] = {}
    for line in data[:end + 1].splitlines():
        if b'"assistant"' not in line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        msg = obj.get("message") if isinstance(obj, dict) else None
        if obj.get("type") != "assistant" or obj.get("isApiErrorMessage") or not isinstance(
                msg, dict):
            continue
        mid, usage = msg.get("id"), msg.get("usage")
        if isinstance(mid, str) and mid and isinstance(usage, dict):
            calls[mid] = usage  # insertion order is first-seen order
    reads = []
    for usage in calls.values():
        def n(key: str, u: dict[str, Any] = usage) -> int:
            v = u.get(key)
            return v if isinstance(v, int) and not isinstance(v, bool) else 0
        figures = {"input": n("input_tokens"), "output": n("output_tokens"),
                   "cache_read": n("cache_read_input_tokens"),
                   "cache_write": n("cache_creation_input_tokens")}
        for k, v in figures.items():
            turn[k] += v
        reads.append(figures["input"] + figures["cache_read"] + figures["cache_write"])
    if reads:
        turn.update(api_calls=len(reads), first_call_reads=reads[0], last_call_reads=reads[-1])
    return turn, offset + end + 1


USAGE_KEYS = ("input", "output", "cache_read", "cache_write")


def stop(payload: dict[str, Any], env: Mapping[str, str]) -> None:
    from . import db, events, machines

    ctx = guards.context(env, payload.get("cwd"))
    conn = _connect(ctx.cluster_home, HOOK_BUSY_MS)
    try:
        with db.write(conn):
            row = _session(conn, ctx, payload)
            if row is None:
                return
            now = db.now()
            given = payload.get("transcript_path")
            path = given if isinstance(given, str) and given.startswith("/") else (
                row["transcript_path"])
            turn, offset = (read_turn(path, row["transcript_offset"] or 0) if path
                            else ({"api_calls": 0}, row["transcript_offset"] or 0))
            sets: dict[str, Any] = {"last_turn_at": now, "last_hook_at": now,
                                    "transcript_offset": offset}
            if path and not row["transcript_path"]:
                sets["transcript_path"] = path
            fields: dict[str, Any] = {}
            if turn["api_calls"]:
                total = json.loads(row["usage"]) if row["usage"] else {}
                total = {k: int(total.get(k, 0)) + turn[k] for k in USAGE_KEYS}
                total["api_calls"] = int((json.loads(row["usage"]) if row["usage"] else {})
                                         .get("api_calls", 0)) + turn["api_calls"]
                start = row["start_context"]
                if start is None:
                    start = sets["start_context"] = turn["first_call_reads"]
                sets.update(usage=json.dumps(total, sort_keys=True),
                            last_wake_calls=turn["api_calls"],
                            last_wake_reads=turn["first_call_reads"])
                fields = {"api_calls": turn["api_calls"],
                          "first_call_reads": turn["first_call_reads"],
                          "last_call_reads": turn["last_call_reads"], "start_context": start,
                          "usage": {k: turn[k] for k in USAGE_KEYS}}
            assignments = ", ".join(f"{k} = ?" for k in sets)
            conn.execute(f"UPDATE sessions SET {assignments} WHERE session_id = ?",
                         (*sets.values(), ctx.session))
            if row["state"] in ("working", "spawning"):
                machines.move_session(conn, ctx.session, row["state"], "idle", fields=fields,
                                      now=now)
            elif fields:
                events.append_for_order(
                    conn, "session", row["order_id"], ts=now, session_id=ctx.session,
                    role=row["role"], task_id=row["task_id"],
                    parent_session_id=row["parent_session_id"], state=row["state"],
                    model=row["model"], transcript_path=sets.get(
                        "transcript_path", row["transcript_path"]), **fields)
    finally:
        conn.close()
