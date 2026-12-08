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
  write no usage: the sessions step's `record_usage` is the only writer of those columns.

**Vendors** (docs/vendors.md 3.3): `--vendor <name>` (default `claude`) names the session's
CLI. Its adapter turns the CLI's stdin into canonical (Claude-shaped) payloads
(`Vendor.hook_payloads`: one, or one per path of a multi-file patch, each checked, the first
refusal refusing the call; None or a ValueError refuses) and the canonical reply into the
CLI's exit code and output (`Vendor.hook_reply`); both are identity for Claude, whose reply goes
straight to the real streams. The role check takes the role the adapter names
(`Vendor.agent_type`: a payload's `agent_type`, or the composed role for a CLI whose role prompt
is in its configuration). A vendor without `mid_turn_mail` gets no mail from PostToolUse: it
waits for the turn's end and goes by resume. A vendor that is not enabled, or a payload the
adapter cannot read, fails closed. For
a vendor other than Claude every failure before the hook's own logic is a refusal, sent in the
vendor's protocol, unless the adapter positively says the event is not a pre-tool one
(`Vendor.not_pre_tool`); anything that fails while replying exits 2. The adapter is given the
hook command's event argument for a payload that names none. An adapter may end its list with
a `REFUSAL_TOOL` payload: the call is refused by its rule once the others were checked. With
several payloads, a session verb is recorded only once every payload is allowed. An adapter's
own flags on the hook command (`Vendor.hook_flags`: Codex's tool mode) are taken off first and
handed to it with the session's identity (`HookContext`): never from the payload.

PostToolUse, Stop and StopFailure never block: a failure is one line on stderr and exit 0.
An event name the hook does not know exits 2 when the payload is shaped like a PreToolUse
(fail closed), 0 otherwise. The hook never creates the store: without one a verb call is
refused, and the other events do nothing.
"""

import io
import json
import os
import signal
import sys
from collections.abc import Callable, Mapping, Sequence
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
MAILBOX_HEADER = "Messages for you through the cluster mailbox:"
#: A canonical tool an adapter emits to refuse a call (`vendors.REFUSAL_TOOL`)
REFUSAL_TOOL = "cluster:refusal"
#: `vendors.CWD_IS_THE_COMMANDS`
CWD_IS_THE_COMMANDS = "cluster:cwd_is_the_commands"


#: `cluster hook --<flag> <value>`: the identity `harness.hook_entries` registers
IDENTITY_FLAGS = {"--home": "CLUSTER_HOME", "--session": "CLUSTER_SESSION",
                  "--role": "CLUSTER_ROLE", "--branch": "CLUSTER_BRANCH",
                  "--user-home": "CLUSTER_USER_HOME", "--config-dir": "CLUSTER_CONFIG_DIR",
                  "--vendor-home": "CLUSTER_VENDOR_HOME"}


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


def vendor_arg(argv: Sequence[str]) -> tuple[list[str], str | None]:
    """argv without `--vendor <name>`, and that name (None: not given). Without a value, with
    an empty one, or given twice, is malformed"""
    rest: list[str] = []
    name: str | None = None
    i = 0
    while i < len(argv):
        if argv[i] == "--vendor":
            if i + 1 >= len(argv) or name is not None or not argv[i + 1].strip():
                raise ValueError("hook argument --vendor")
            name = argv[i + 1]
            i += 2
            continue
        rest.append(argv[i])
        i += 1
    return rest, name


def flag_args(argv: Sequence[str], flags: Sequence[str]) -> tuple[list[str], dict[str, str]]:
    """argv without the adapter's own flags (`Vendor.hook_flags`, each with a value), and
    those flags. Without a value, or given twice, is malformed"""
    rest: list[str] = []
    given: dict[str, str] = {}
    i = 0
    while i < len(argv):
        if argv[i] in flags:
            if i + 1 >= len(argv) or argv[i] in given:
                raise ValueError(f"hook argument {argv[i]}")
            given[argv[i]] = argv[i + 1]
            i += 2
            continue
        rest.append(argv[i])
        i += 1
    return rest, given


def main(verb: str, argv: list[str]) -> int:
    """`cluster hook [--vendor --home --session --role --branch] [<event>]`: the payload on
    stdin"""
    try:
        raw = sys.stdin.read()
    except Exception as e:  # noqa: BLE001 - fail closed, whatever the event
        print(f"cluster hook: unreadable stdin: {e}", file=sys.stderr)
        return 2
    try:
        from . import vendors
    except BaseException as e:  # noqa: BLE001 - nothing can be decided without it
        print(f"cluster: refused (internal): {type(e).__name__}: {e}", file=sys.stderr)
        return 2
    adapter: Any = None
    armed = False
    try:
        try:
            rest, name = vendor_arg(argv)
            adapter = vendors.get(name)
        except Exception:  # noqa: BLE001 - reported below, through `_early`
            rest = list(argv)
        armed = _arm(adapter, rest, raw)
        return _main(adapter, argv, raw)
    finally:
        if armed:
            signal.setitimer(signal.ITIMER_REAL, 0)


def _arm(adapter: Any, argv: Sequence[str], raw: str) -> bool:
    """For a call that may be a pre-tool one, the hard deadline (`guards.HOOK_DEADLINE_S`):
    a real-time timer, outside every blocking call, that refuses the call when it fires"""
    try:
        pre = _maybe_pre(argv, raw) if adapter is None or adapter.canonical_hooks else (
            not adapter.not_pre_tool(raw, _arg_event(argv)))
    except Exception:  # noqa: BLE001 - unknown: treat as a pre-tool call
        pre = True
    if not pre:
        return False

    def fire(_sig: int, _frame: Any) -> None:
        _over_deadline(adapter)

    try:
        signal.signal(signal.SIGALRM, fire)
        signal.setitimer(signal.ITIMER_REAL, guards.HOOK_DEADLINE_S)
    except (ValueError, OSError):  # not the main thread: the cooperative budgets only
        return False
    return True


def _over_deadline(adapter: Any) -> None:
    """The deadline fired: the refusal in the vendor's protocol (exit 2 when it cannot be
    made), written straight to the streams, and exit at once"""
    line = (f"cluster: refused (over_budget): the decision took more than "
            f"{guards.HOOK_DEADLINE_S:g} s\n")
    code, out, err = 2, "", line
    try:
        if adapter is not None:
            from . import vendors

            reply = adapter.hook_reply(vendors.HookReply(2, "", line))
            code, out, err = reply.code, reply.out, reply.err
    except BaseException:  # noqa: BLE001 - the plain refusal
        code, out, err = 2, "", line
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except BaseException:  # noqa: BLE001, S110 - exiting anyway
            pass
    try:
        if out:
            os.write(1, out.encode())
        os.write(2, err.encode())
    finally:
        os._exit(code)


def _main(adapter: Any, argv: list[str], raw: str) -> int:
    from . import vendors

    try:
        argv, name = vendor_arg(argv)
        adapter = vendors.get(name)
        argv, options = flag_args(argv, adapter.hook_flags)
    except Exception as e:  # noqa: BLE001 - an unknown vendor or a malformed vendor flag
        return _early(adapter, argv, raw, f"cluster: refused (vendor): {e}")
    try:
        rest, env = identity_env(argv, os.environ)
    except ValueError as e:
        return _early(adapter, argv, raw, f"cluster: refused (identity): {e}")
    try:
        payloads = adapter.hook_payloads(raw, _arg_event(argv),
                                         vendors.HookContext(options, env))
    except Exception as e:  # noqa: BLE001 - an unreadable or refused payload
        return _early(adapter, argv, raw, f"cluster: refused (vendor): {e}")
    if not payloads:
        return _early(adapter, argv, raw, f"cluster: refused (vendor): a {adapter.name} hook"
                      " payload it cannot read")
    try:
        if adapter.canonical_hooks and len(payloads) == 1:
            # the reply is the CLI's own: straight to the real streams
            code = run(rest, payloads[0], env, sys.stdout, sys.stderr, check_agent=_check_agent)
            return adapter.hook_reply(vendors.HookReply(code)).code
        out, err = _ReplyStream(adapter), io.StringIO()
        check = _agent_check(adapter, env)
        code = 0
        verbs: list[Callable[[], None]] | None = [] if len(payloads) > 1 else None
        last = len(payloads) - 1
        for k, payload in enumerate(payloads):  # one call standing for several: one
            # refusal refuses it; mail goes once, with the last (one reply object)
            code = run(rest, payload, env, out, err, check_agent=check,
                       deliver_mail=adapter.mid_turn_mail and k == last, defer=verbs)
            if code != 0:
                break
        if code == 0:
            for record in verbs or ():  # every payload allowed: now the verb records
                record()
        if out.sent:  # the mail's reply already went out (`_ReplyStream.flush`)
            sys.stderr.write(err.getvalue())
            return 0
        reply = adapter.hook_reply(vendors.HookReply(code, out.getvalue(), err.getvalue()))
        sys.stdout.write(reply.out)
        sys.stderr.write(reply.err)
        return reply.code
    except BaseException as e:  # noqa: BLE001 - a reply that cannot be made refuses
        print(f"cluster: refused (internal): {type(e).__name__}: {e}", file=sys.stderr)
        return 2


class _ReplyStream(io.StringIO):
    """The canonical stdout of a vendor's hook call. A flush (PostToolUse's mail, inside the
    transaction that marks it delivered) shapes what was written so far with the adapter's
    `hook_reply` and writes it to the real stdout at once: the marks commit only once the
    model's copy is out, and a reply the adapter refuses or a failed write raises, which
    rolls them back (G8)"""

    def __init__(self, adapter: Any) -> None:
        super().__init__()
        self.adapter = adapter
        self.sent = False

    def flush(self) -> None:
        from . import vendors

        text = self.getvalue()
        if self.sent or not text:
            return
        reply = self.adapter.hook_reply(vendors.HookReply(0, text, ""))
        if reply.code != 0 or reply.out != text:
            raise RuntimeError("the vendor's reply would not carry the text")
        sys.stdout.write(reply.out)
        sys.stdout.flush()
        self.sent = True


def _early(adapter: Any, argv: Sequence[str], raw: str, line: str) -> int:
    """A failure before the hook's own logic runs. Claude (and a vendor with no adapter):
    2 when the event is, or may be, a PreToolUse (the argument or the payload names it, or
    neither names an event), else 0. Any other vendor: a refusal unless its adapter positively
    says the event is not a pre-tool one (`Vendor.not_pre_tool`); the refusal goes out in the
    vendor's protocol (`hook_reply`). Whatever fails here exits 2"""
    try:
        if adapter is None or adapter.canonical_hooks:
            print(line, file=sys.stderr)
            code = 2 if _maybe_pre(argv, raw) else 0
            return code if adapter is None else adapter.hook_reply(_reply(code)).code
        code = 0 if adapter.not_pre_tool(raw, _arg_event(argv)) else 2
        reply = adapter.hook_reply(_reply(code, err=line + "\n"))
        sys.stdout.write(reply.out)
        sys.stderr.write(reply.err)
        return reply.code
    except BaseException as e:  # noqa: BLE001 - fail closed
        print(f"{line}\ncluster: refused (internal): {type(e).__name__}: {e}", file=sys.stderr)
        return 2


def _reply(code: int, err: str = "") -> Any:
    from . import vendors

    return vendors.HookReply(code, "", err)


def _arg_event(argv: Sequence[str]) -> str | None:
    return next((a for a in argv if a in EVENTS), None)


def _maybe_pre(argv: Sequence[str], raw: str) -> bool:
    """The event may be a PreToolUse: the argument or the payload names it, or neither names
    any event"""
    try:
        data = json.loads(raw)
        named = data.get("hook_event_name") if isinstance(data, dict) else None
    except ValueError:
        named = None
    arg = _arg_event(argv)
    return PRE in (named, arg) or (named is None and arg is None)


def _check_agent(conn: Any, session_id: str, agent_type: str | None, *,
                 home: Path | None = None) -> Any:
    from . import sessions  # imported only off the allow path

    return sessions.check_agent(conn, session_id, agent_type, home=home)


def _agent_check(adapter: Any, env: Mapping[str, str]) -> "AgentCheck":
    """The role check with the role the adapter says the session runs as
    (`Vendor.agent_type`): a payload's own `agent_type`, or the composed role"""
    def check(conn: Any, session_id: str, agent_type: str | None, *,
              home: Path | None = None) -> Any:
        return _check_agent(conn, session_id, adapter.agent_type(agent_type, env), home=home)

    return check


#: `sessions.check_agent`: the role check fed with the session's first payload's
#: `agent_type` (the CLI passes it; direct callers of `run` may leave it out)
AgentCheck = Callable[..., Any]


def run(argv: Sequence[str], raw: str, env: Mapping[str, str], out: IO[str], err: IO[str],
        pre_steps: Sequence[guards.PreStep] = (), check_agent: AgentCheck | None = None,
        deliver_mail: bool = True, defer: list[Callable[[], None]] | None = None) -> int:
    """One canonical hook call. `deliver_mail` false: PostToolUse hands no mail (a CLI whose
    PostToolUse output does not reach the model mid-turn gets it by resume at turn end).
    `defer`: an allowed session verb's record is appended there, for the caller to make once
    every payload of the call is allowed"""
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
        return pre_tool_use(payload, env, out, err, pre_steps, defer)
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
        first = (post_tool_use(payload, env, out, deliver_mail) if event == POST
                 else stop_event(payload, env))
        if first is not None and check_agent is not None and "agent_id" not in payload:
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
                 pre_steps: Sequence[guards.PreStep] = (),
                 defer: list[Callable[[], None]] | None = None) -> int:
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
        if refusal is None and payload.get(CWD_IS_THE_COMMANDS) is True and tool == "Bash":
            refusal = guards.command_cwd_refusal(ctx)
        if refusal is None and tool == REFUSAL_TOOL:
            given = tool_input if isinstance(tool_input, dict) else {}
            refusal = guards.Refusal(str(given.get("rule") or "malformed"),
                                     str(given.get("detail") or ""))
        decision = guards.Decision(refusal) if refusal else guards.decide(tool, tool_input, ctx)
        if decision.refusal is not None:
            err.write(f"cluster: refused ({decision.refusal.rule}): {decision.refusal.reason}\n")
            err.flush()
            _record_refusal(ctx, tool, decision.refusal.rule, err)
            return 2
        if decision.verb is not None:
            assert isinstance(tool_input, dict)
            command = tool_input["command"]
            if defer is not None:
                defer.append(lambda: _record_verb(ctx, payload, command))
            else:
                _record_verb(ctx, payload, command)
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


def post_tool_use(payload: dict[str, Any], env: Mapping[str, str], out: IO[str],
                  deliver_mail: bool = True) -> guards.Context | None:
    """Returns the context when this was the session's first hook (the role check's cue)"""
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
                return None
            now = db.now()
            first = row["last_hook_at"] is None
            conn.execute("UPDATE sessions SET last_hook_at = ? WHERE session_id = ?",
                         (now, ctx.session))
            given = payload.get("transcript_path")
            if isinstance(given, str) and given.startswith("/") and not row["transcript_path"]:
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
            context = _deliver(conn, row, now) if deliver_mail else None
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

    ctx = guards.context(env, payload.get("cwd"))
    conn = _connect(ctx.cluster_home, HOOK_BUSY_MS)
    try:
        with db.write(conn):
            row = _session(conn, ctx, payload)
            if row is None:
                return
            now = db.now()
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
    finally:
        conn.close()
    return ctx if first else None
