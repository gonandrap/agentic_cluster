# cluster hook protocol 1
"""`cluster hook`: the one hook every cluster session runs (design 3.7)

Registered by the settings file (`harness.hook_entries`) for PreToolUse with no matcher,
PostToolUse, Stop and StopFailure. The event comes from the payload's `hook_event_name`
(`cluster hook <event>` also works; an argument that disagrees with the payload is refused).
The session is identified by the payload's real `session_id` (checked against the store's
`claude_session_id` wherever the store is read) plus the identity `harness.compose` writes on
the registered hook command (`--home --session --role --branch`), which replaces any CLUSTER_*
the process inherited: a `--bg` session's hooks run in the daemon's environment. Without those
flags the settings file's `env` supplies it. Never by anything a tool call's command says.

- **PreToolUse** decides before touching the database (`guards`), from the tool input and its
  own environment. A refusal exits 2 with one short line on stderr; `guard_refused` is recorded
  best-effort afterwards. Any exception, a malformed payload, a missing identity, or a store
  locked past `HOOK_BUSY_MS` while writing a verb record also exits 2: it fails closed. An
  allowed session verb (2.2) is recorded in `verb_calls` (`tool_use_id`, Claude `session_id`,
  `CLUSTER_SESSION`, the command) before the call runs; the verb consumes that record (step 10).
  A bundle's own steps (`pre_steps`) run first and may rewrite the input; the guard checks the
  input they leave, and only that input goes out as `updatedInput`, so no step runs after the
  check. The v0 manifest has no hooks key (3.6 refuses `hooks`), so the CLI passes none.
- **PostToolUse** records hook activity (`last_hook_at`, stall detection) and the transcript's
  path when first seen (as Stop does), moves a `spawning` or
  `idle` session to `working`, records touched paths (a write tool's file; after Bash, the
  worktree's changed names from one bounded `git status`), flags a cluster clone whose
  `core.hooksPath` no longer names the pinned hooks (`guard_refused`, rule
  `hooks_path_changed`: recorded, not blocked), and hands the session its pending
  mailbox messages as `additionalContext`, marking them delivered in a transaction that
  commits only after the text is flushed (each message carries its id, so a repeat after a
  failed commit is recognisable).
- **Stop**, **StopFailure** record the turn's end (`last_turn_at`) and the transcript's path
  when first seen; the session goes `working` to `idle` (a `parked` one stays parked). They
  write no usage: the sessions step's `record_usage` is the only writer of those columns. Then,
  in a Claude Code session with an unconsumed verb record, they look in the transcript's end for
  a call the harness permission check refused (`denials`): one `verb_denied` event per call.

A PreToolUse run has a hard deadline (`guards.HOOK_DEADLINE_S`, read when the run starts): a
watchdog thread sleeps it out and, if the run has not finished, writes the refusal
(`over_budget`) to stderr and ends the process with exit 2 (`os._exit`), so a check stuck in a
system call no signal interrupts (a hung network mount) still refuses in time.

PostToolUse, Stop and StopFailure never block: a failure is one line on stderr and exit 0.
An event name the hook does not know exits 2 when the payload is shaped like a PreToolUse
(fail closed), 0 otherwise. The hook never creates the store: without one a verb call is
refused, and the other events do nothing.
"""

import json
import os
import sys
import threading
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import IO, Any

from . import guards, harness

PRE, POST, STOP, STOP_FAILURE = "PreToolUse", "PostToolUse", "Stop", "StopFailure"
SUBAGENT_STOP, USER_PROMPT_SUBMIT = "SubagentStop", "UserPromptSubmit"
NON_BLOCKING = (POST, STOP, STOP_FAILURE, SUBAGENT_STOP, USER_PROMPT_SUBMIT)
EVENTS = (PRE, *NON_BLOCKING)
#: SQLite `meta` key prefixes for per-session subagent fan-out caps (S12)
SUBAGENTS_TURN_PREFIX = "subagents_turn/"
SUBAGENTS_SESSION_PREFIX = "subagents_session/"
SUBAGENTS_STOPPED_PREFIX = "subagents_stopped/"
#: How long the hook waits for the store's write lock; past it a PreToolUse fails closed
HOOK_BUSY_MS = 2000
#: The best-effort `guard_refused` record waits less: the decision is already made
REFUSAL_BUSY_MS = 500
#: After Bash, one `git status` in the worktree, bounded in time and in names kept
STATUS_TIMEOUT_S = 2.0
MAX_TOUCHED = 500
MAILBOX_HEADER = "Messages for you through the cluster mailbox:"


#: `cluster hook --<flag> <value>`: the identity `harness.hook_entries` registers
IDENTITY_FLAGS = {"--home": "CLUSTER_HOME", "--session": "CLUSTER_SESSION",
                  "--role": "CLUSTER_ROLE", "--branch": "CLUSTER_BRANCH",
                  "--user-home": "CLUSTER_USER_HOME", **harness.GUARD_FLAGS}


def identity_env(argv: Sequence[str], environ: Mapping[str, str]
                 ) -> tuple[list[str], dict[str, str]]:
    """The rest of argv, and the environment the hook decides by: identity flags on the hook's
    own command line replace every CLUSTER_* name the process inherited (a `--bg` session's
    hooks run in the daemon's environment). Without them, the settings file's `env` is the
    source. A flag without a value or given twice is malformed"""
    rest: list[str] = []
    given: dict[str, str] = {}
    i = 0
    while i < len(argv):
        flag = argv[i]
        if flag in IDENTITY_FLAGS:
            if i + 1 >= len(argv) or IDENTITY_FLAGS[flag] in given:
                raise ValueError(f"hook argument {flag}")
            given[IDENTITY_FLAGS[flag]] = argv[i + 1]
            i += 2
            continue
        rest.append(flag)
        i += 1
    env = dict(environ)
    if given:
        # flags replace the inherited names; role and branch the settings `env` supplies
        # (compose writes both), when the command line leaves them out
        keep = ("CLUSTER_ROLE", "CLUSTER_BRANCH")
        env = {k: v for k, v in env.items() if not k.startswith("CLUSTER_") or k in keep}
        env.update(given)
    return rest, env


#: `CLUSTER_HOOK_ALLOW_EXIT=<code>` (`harness.ALLOW_ENV`, set by the PreToolUse command
#: `harness.hook_entries` composes): the exit code that means allow. The shell around it
#: (`harness.fail_closed`) allows on that code, so a process that ends without deciding (a
#: function or module cut short while an upgrade replaces the package returns None, and
#: `sys.exit(None)` is 0) is refused
ALLOW_ENV = "CLUSTER_HOOK_ALLOW_EXIT"
MID_UPGRADE = ("cluster: refused (no decision): the hook ended without deciding; the cluster"
               " is being upgraded or its install is broken: retry in a few seconds")


#: Modules without the `END_OF_MODULE` line yet (never loaded by a hook): the check passes
#: them; `tests/test_guard_truncation.py` holds every other module to the line
NO_SENTINEL = frozenset({"cluster.ordercost", "cluster.report", "cluster.thin_client.leadcost"})


def complete() -> bool:
    """Every `cluster` module this process loaded ran to its last line (`END_OF_MODULE`): none
    is a copy cut short"""
    loaded = [(name, m) for name, m in list(sys.modules.items())
              if name == "cluster" or name.startswith("cluster.")]
    return bool(loaded) and all(getattr(m, "END_OF_MODULE", None) is True
                                for name, m in loaded if name not in NO_SENTINEL)


def main(verb: str, argv: list[str]) -> int:
    """`cluster hook [--home --session --role --branch] [<event>]`: the payload on stdin.
    With `CLUSTER_HOOK_ALLOW_EXIT=N` in the environment, an allow is N, and only after the
    decision returned exactly 0 with every loaded module complete; anything else exits 2"""
    allow_exit: int | None = None
    if ALLOW_ENV in os.environ:  # read before `identity_env` drops the CLUSTER_* names
        try:
            allow_exit = int(os.environ[ALLOW_ENV])
        except ValueError:
            print(f"cluster: refused (malformed): {ALLOW_ENV} is not a code", file=sys.stderr)
            return 2
    try:
        raw = sys.stdin.read()
    except Exception as e:  # noqa: BLE001 - fail closed, whatever the event
        print(f"cluster hook: unreadable stdin: {e}", file=sys.stderr)
        return 2
    try:
        rest, env = identity_env(argv, os.environ)
    except ValueError as e:
        print(f"cluster: refused (identity): {e}", file=sys.stderr)
        return 2 if _event_of(argv, raw) in (PRE, None) else 0
    done = watchdog(guards.HOOK_DEADLINE_S) if _maybe_pre(argv, raw) else None
    try:
        code = run(rest, raw, env, sys.stdout, sys.stderr, check_agent=_check_agent)
    finally:
        if done is not None:
            sys.stdout.flush()
            done()
    if allow_exit is None:
        return code
    if type(code) is int and code == 0 and complete():
        return allow_exit
    if type(code) is int and code == 2:
        return 2
    print(MID_UPGRADE, file=sys.stderr)
    return 2


def _child_id(payload: Mapping[str, Any]) -> str | None:
    """The child subagent's own identifier from a hook payload, or None for the root session."""
    for key in ("agent_id", "child_conversation_id"):
        value = payload.get(key)
        if isinstance(value, str) and value:
            return value
    conv = payload.get("conversationId")
    root = payload.get("rootConversationId")
    if isinstance(conv, str) and conv and isinstance(root, str) and root and conv != root:
        return conv
    return None


def is_child_payload(payload: Mapping[str, Any]) -> bool:
    """Whether `payload` comes from a child subagent rather than the root session (S8, S12):
    Claude sets `agent_id`; agy sets `child_conversation_id` (via `agy._hook_answer`) or
    distinct `conversationId` and `rootConversationId`."""
    return _child_id(payload) is not None


def _payload_session_id(payload: Mapping[str, Any]) -> str | None:
    """Canonical root vendor session id from a hook payload: prefers `rootConversationId` over
    `session_id` / `conversationId` so child hooks authenticate against the parent session row."""
    for key in ("rootConversationId", "session_id", "conversationId"):
        value = payload.get(key)
        if isinstance(value, str) and value:
            return value
    raw = payload.get("session_id")
    return raw if isinstance(raw, str) else None


def _maybe_pre(argv: Sequence[str], raw: str) -> bool:
    """Whether the run may decide a tool call: anything but a known non-blocking event"""
    try:
        return _event_of(argv, raw) not in NON_BLOCKING
    except Exception:  # noqa: BLE001 - when unsure, the deadline holds
        return True


def watchdog(deadline: float, *, fd: int = 2, line: str | None = None,
             code: int = 2) -> Callable[[], None]:
    """Start a daemon thread that refuses the call `deadline` seconds from now unless the
    returned function was called first: it writes `line` to `fd` (by default the over_budget
    refusal to stderr) and exits with `code`. The check and the exit happen under one lock,
    so a run that finished first is never refused after the fact"""
    lock = threading.Lock()
    finished = False

    def fire() -> None:
        if done_event.wait(deadline):
            return
        with lock:
            if finished:
                return
            text = line or (f"cluster: refused (over_budget): the guard did not decide within "
                            f"{deadline:g}s\n")
            try:
                os.write(fd, text.encode())
            finally:
                os._exit(code)

    def done() -> None:
        nonlocal finished
        with lock:
            finished = True
        done_event.set()

    done_event = threading.Event()
    threading.Thread(target=fire, name="hook-deadline", daemon=True).start()
    return done


def _check_agent(conn: Any, session_id: str, agent_type: str | None, *,
                 home: Path | None = None) -> Any:
    from . import sessions  # imported only off the allow path

    return sessions.check_agent(conn, session_id, agent_type, home=home)


def _event_of(argv: Sequence[str], raw: str) -> str | None:
    """The event, best effort, for deciding how an early failure exits"""
    try:
        named = json.loads(raw).get("hook_event_name")
    except (ValueError, AttributeError):
        named = None
    return named or next((a for a in argv if a in EVENTS), None)


#: `sessions.check_agent`: the role check fed with the session's first payload's
#: `agent_type` (the CLI passes it; direct callers of `run` may leave it out)
AgentCheck = Callable[..., Any]


def run(argv: Sequence[str], raw: str, env: Mapping[str, str], out: IO[str], err: IO[str],
        pre_steps: Sequence[guards.PreStep] = (), check_agent: AgentCheck | None = None
        ) -> int:
    arg_event = argv[0] if argv else None
    try:
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            raise ValueError("not a JSON object")
    except ValueError as e:
        err.write(f"cluster: refused (malformed): the hook payload: {e}\n")
        return 0 if arg_event in NON_BLOCKING else 2
    named = payload.get("hook_event_name")
    if arg_event is not None and named is not None and arg_event != named:
        err.write(f"cluster: refused (malformed): event {named!r}, argument {arg_event!r}\n")
        return 2 if PRE in (arg_event, named) else 0
    event = named or arg_event
    if event == PRE:
        return pre_tool_use(payload, env, out, err, pre_steps)
    if event not in NON_BLOCKING:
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
            first = post_tool_use(payload, env, out)
        elif event in (STOP, STOP_FAILURE):
            first = stop_event(payload, env)
            _check_denied(payload, env, err)
        elif event == SUBAGENT_STOP:
            subagent_stop_event(payload, env)
            first = None
        else:
            user_prompt_submit_event(payload, env)
            first = None
        if first is not None and check_agent is not None and not is_child_payload(payload):
            # the session's first hook from its main thread: does it run as its role?
            conn = _connect(first.cluster_home, HOOK_BUSY_MS)
            try:
                check_agent(conn, first.session, payload.get("agent_type"),
                            home=Path(first.cluster_home))
            finally:
                conn.close()
    except guards.IdentityError as e:
        err.write(f"cluster hook {event}: identity: {e}\n")
    except Exception as e:  # noqa: BLE001 - these events never block (3.7)
        err.write(f"cluster hook {event}: {type(e).__name__}: {e}\n")
    return 0


# -- PreToolUse


def pre_tool_use(payload: dict[str, Any], env: Mapping[str, str], out: IO[str], err: IO[str],
                 pre_steps: Sequence[guards.PreStep] = ()) -> int:
    """The guard; 0 allows, 2 refuses. Nothing escapes: an exception refuses"""
    try:
        child = is_child_payload(payload)
        try:
            ctx = guards.context(env, payload.get("cwd"), is_child=child)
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
        if decision.refusal is None and not child and tool == "Agent":
            cap_refusal = _check_and_count_subagent(ctx, payload)
            if cap_refusal is not None:
                decision = guards.Decision(cap_refusal)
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
    # a short deadline: a PreToolUse waiting on the lock fails closed fast
    return db.connect(path, busy_deadline=busy_ms / 1000)


def _meta_int(conn: Any, key: str) -> int:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    if row is None or row["value"] is None:
        return 0
    try:
        return max(0, int(row["value"]))
    except (TypeError, ValueError):
        return 0


def _set_meta_int(conn: Any, key: str, value: int) -> None:
    conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                 (key, str(max(0, value))))


def _decrement_subagent_turn(conn: Any, session_id: str, child_id: str | None) -> None:
    """Decrement the active/in-turn subagent count for `session_id` at most once per
    `child_id` in the current turn (clamped at 0)"""
    stopped_key = SUBAGENTS_STOPPED_PREFIX + session_id
    stopped: list[str] = []
    if child_id is not None:
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (stopped_key,)).fetchone()
        if row is not None and isinstance(row["value"], str):
            try:
                parsed = json.loads(row["value"])
                if isinstance(parsed, list):
                    stopped = [x for x in parsed if isinstance(x, str)]
            except ValueError:
                stopped = []
        if child_id in stopped:
            return
    turn_key = SUBAGENTS_TURN_PREFIX + session_id
    cur = _meta_int(conn, turn_key)
    if cur <= 0:
        return
    _set_meta_int(conn, turn_key, cur - 1)
    if child_id is not None:
        stopped.append(child_id)
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                     (stopped_key, json.dumps(stopped)))


def _reset_subagent_turn(conn: Any, session_id: str) -> None:
    """Reset the active/in-turn subagent count and stopped-child set at parent turn boundary"""
    key = SUBAGENTS_TURN_PREFIX + session_id
    if _meta_int(conn, key) > 0:
        _set_meta_int(conn, key, 0)
    conn.execute("DELETE FROM meta WHERE key = ?", (SUBAGENTS_STOPPED_PREFIX + session_id,))


def _subagent_caps(conn: Any, ctx: guards.Context) -> tuple[int, int]:
    """`(max_subagents_per_turn, max_subagents_per_session)` for `ctx.role`, reading per-role
    overrides from the session's bundle manifest (defaulting to 4 and 12)"""
    default = (harness.DEFAULT_MAX_SUBAGENTS_PER_TURN, harness.DEFAULT_MAX_SUBAGENTS_PER_SESSION)
    row = conn.execute(
        "SELECT s.bundle AS session_bundle, o.bundle AS order_bundle"
        " FROM sessions s LEFT JOIN orders o ON o.order_id = s.order_id"
        " WHERE s.session_id = ?", (ctx.session,)).fetchone()
    ref = (row["session_bundle"] or row["order_bundle"]) if row is not None else None
    try:
        bundle = harness.load(harness.bundle_dir(ctx.cluster_home, ref or harness.DEFAULT_REF))
    except (harness.BundleError, OSError):
        return default
    spec = bundle.roles.get(ctx.role)
    if not isinstance(spec, dict):
        return default
    return (int(spec.get("max_subagents_per_turn", default[0])),
            int(spec.get("max_subagents_per_session", default[1])))


def _check_and_count_subagent(ctx: guards.Context,
                              payload: Mapping[str, Any]) -> guards.Refusal | None:
    """Enforce `max_subagents_per_turn` and `max_subagents_per_session` for a parent `Agent`
    PreToolUse call in one atomic write transaction; returns a Refusal when capped or when
    the payload does not match the live session row (a forked copy)"""
    from . import db

    conn = _connect(ctx.cluster_home, HOOK_BUSY_MS)
    try:
        with db.write(conn):
            row = _session(conn, ctx, payload)
            if row is None or (row["claude_session_id"] and not _payload_session_id(payload)):
                return guards.Refusal(
                    "forged_session",
                    f"payload session_id does not match live session {ctx.session}")
            max_turn, max_session = _subagent_caps(conn, ctx)
            turn_key = SUBAGENTS_TURN_PREFIX + ctx.session
            sess_key = SUBAGENTS_SESSION_PREFIX + ctx.session
            turn_count = _meta_int(conn, turn_key)
            sess_count = _meta_int(conn, sess_key)
            if sess_count >= max_session:
                return guards.Refusal(
                    "subagent_cap_exceeded",
                    f"max_subagents_per_session ({max_session}) reached for {ctx.session}")
            if turn_count >= max_turn:
                return guards.Refusal(
                    "subagent_cap_exceeded",
                    f"max_subagents_per_turn ({max_turn}) reached for {ctx.session}")
            _set_meta_int(conn, turn_key, turn_count + 1)
            _set_meta_int(conn, sess_key, sess_count + 1)
            return None
    finally:
        conn.close()


def _record_verb(ctx: guards.Context, payload: dict[str, Any], command: str) -> None:
    """The role-identity record a session verb takes its caller from (3.7). Raises on any
    failure, which refuses the call"""
    from . import db

    use_id = payload.get("tool_use_id")
    claude_id = _payload_session_id(payload)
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


def _session(conn: Any, ctx: guards.Context, payload: Mapping[str, Any]) -> Any:
    """This session's row, or None when there is none or the payload names another Claude
    session (a forked copy runs with the same environment)"""
    row = conn.execute("SELECT * FROM sessions WHERE session_id = ?", (ctx.session,)).fetchone()
    if row is None:
        return None
    claude_id = _payload_session_id(payload)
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
    # never a `git` the session could have planted (a relative PATH entry, its own tree)
    git = guards.trusted_program("git", env["PATH"], ctx)
    if git is None:
        return []
    try:
        proc = subprocess.run(
            [git, "--no-optional-locks", "-c", "core.fsmonitor=false",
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
    if ctx.is_judge or not ctx.cluster_id:
        return None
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


def post_tool_use(payload: dict[str, Any], env: Mapping[str, str], out: IO[str]
                  ) -> guards.Context | None:
    """Returns the context when this was the session's first hook (the role check's cue)"""
    from . import db, events, machines

    child = is_child_payload(payload)
    ctx = guards.context(env, payload.get("cwd"), is_child=child)
    paths = touched_paths(payload.get("tool_name"), payload.get("tool_input"), ctx)
    hooks_path = clone_hooks_path(ctx) if payload.get("tool_name") == "Bash" else None
    pinned = f"{ctx.cluster_home}/hooks/session"
    conn = _connect(ctx.cluster_home, HOOK_BUSY_MS)
    try:
        with db.write(conn):
            row = _session(conn, ctx, payload)
            if row is None:
                return None
            now = db.now()
            first = row["last_hook_at"] is None
            conn.execute("UPDATE sessions SET last_hook_at = ? WHERE session_id = ?",
                         (now, ctx.session))
            given = payload.get("transcript_path")
            if (not child and isinstance(given, str) and given.startswith("/")
                    and not row["transcript_path"]):
                # a session stopped before its first turn ends (a reviewer after its verdict)
                # still has its usage counted when it is stopped
                conn.execute("UPDATE sessions SET transcript_path = ? WHERE session_id = ?"
                             " AND transcript_path IS NULL", (given, ctx.session))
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
            context = None if child else _deliver(conn, row, now)
            if context is not None:
                # marked in this transaction, which commits only after the text is flushed:
                # a failed write rolls the marks back; a failed commit redelivers, and the
                # message ids in the text let the session see a repeat for what it is
                out.write(json.dumps({"hookSpecificOutput": {
                    "hookEventName": POST, "additionalContext": context}}) + "\n")
                out.flush()
    finally:
        conn.close()
    return ctx if first else None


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


def stop_event(payload: dict[str, Any], env: Mapping[str, str]) -> guards.Context | None:
    """The turn's end: `last_turn_at`, the transcript's path when first seen, and `working` to
    `idle` (a `parked` session stays parked). Usage is not read here: the sessions step's
    `record_usage` is its only writer"""
    from . import db, machines

    child = is_child_payload(payload)
    ctx = guards.context(env, payload.get("cwd"), is_child=child)
    conn = _connect(ctx.cluster_home, HOOK_BUSY_MS)
    try:
        with db.write(conn):
            row = _session(conn, ctx, payload)
            if row is None:
                return None
            now = db.now()
            if child:
                conn.execute("UPDATE sessions SET last_hook_at = ? WHERE session_id = ?",
                             (now, ctx.session))
                _decrement_subagent_turn(conn, ctx.session, _child_id(payload))
                return None
            first = row["last_hook_at"] is None
            sets: dict[str, Any] = {"last_turn_at": now, "last_hook_at": now}
            given = payload.get("transcript_path")
            if isinstance(given, str) and given.startswith("/") and not row["transcript_path"]:
                sets["transcript_path"] = given
            assignments = ", ".join(f"{k} = ?" for k in sets)
            conn.execute(f"UPDATE sessions SET {assignments} WHERE session_id = ?",
                         (*sets.values(), ctx.session))
            if row["state"] in ("working", "spawning"):
                machines.move_session(conn, ctx.session, row["state"], "idle", now=now)
            _reset_subagent_turn(conn, ctx.session)
    finally:
        conn.close()
    return ctx if first else None


def _check_denied(payload: dict[str, Any], env: Mapping[str, str], err: IO[str]) -> None:
    """After the turn's end is recorded: the session's calls the harness permission check
    refused (`denials`). A failure is one line and costs nothing else of the event: the
    supervisor looks again"""
    if is_child_payload(payload):
        return
    try:
        from . import denials

        ctx = guards.context(env, payload.get("cwd"), is_child=False)
        conn = _connect(ctx.cluster_home, REFUSAL_BUSY_MS)
        try:
            if _session(conn, ctx, payload) is None:
                return
            given = payload.get("transcript_path")
            denials.check(conn, ctx.session, given if isinstance(given, str)
                          and given.startswith("/") else None)
        finally:
            conn.close()
    except Exception as e:  # noqa: BLE001 - Stop never blocks (3.7)
        err.write(f"cluster hook: refused calls not checked: {type(e).__name__}: {e}\n")


def subagent_stop_event(payload: dict[str, Any], env: Mapping[str, str]) -> None:
    """A child subagent finished: record activity and decrement the per-turn count"""
    from . import db

    ctx = guards.context(env, payload.get("cwd"), is_child=True)
    conn = _connect(ctx.cluster_home, HOOK_BUSY_MS)
    try:
        with db.write(conn):
            row = _session(conn, ctx, payload)
            if row is None:
                return
            conn.execute("UPDATE sessions SET last_hook_at = ? WHERE session_id = ?",
                         (db.now(), ctx.session))
            _decrement_subagent_turn(conn, ctx.session, _child_id(payload))
    finally:
        conn.close()


def user_prompt_submit_event(payload: dict[str, Any], env: Mapping[str, str]) -> None:
    """A new parent turn starts: reset the per-turn subagent count"""
    from . import db

    child = is_child_payload(payload)
    ctx = guards.context(env, payload.get("cwd"), is_child=child)
    if child:
        return
    conn = _connect(ctx.cluster_home, HOOK_BUSY_MS)
    try:
        with db.write(conn):
            row = _session(conn, ctx, payload)
            if row is None:
                return
            _reset_subagent_turn(conn, ctx.session)
    finally:
        conn.close()

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
