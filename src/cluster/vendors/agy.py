# cluster hook protocol 1
"""Google Antigravity CLI (`agy`) sessions on agy's own long-lived mode: `agy acp`, the Agent
Client Protocol over stdio (docs/vendors.md section 4). This module and the holder
(`agy_holder.py`) run and gate one session; agy is not a registered vendor here, so no order
runs on it.

agy has no daemon, so each session has one thin holder process (`cluster agy-holder <dir>`,
`agy_holder.py`) that runs one `agy acp` and speaks ACP to it. Everything the cluster keeps for
an agy session is in its session directory `<CLUSTER_HOME>/agy/<cluster_id>/<session_id>/`:
outside every tree, inside the cluster home (which the guard refuses every session):

    launch.json   what the holder runs: identity, tree, model, effort, role prompt (written here)
    state.json    what the holder reports: pid, conversation id, busy/idle, a failure
    lock          held (flock) by the live holder alone: the session's liveness. Never passed
                  to agy: agy passes the fds it inherits on to its tools' processes (4.4)
    inbox/        messages for the session, one file each (`post`); the holder prompts them
    stop          asks the holder to stop (cancel, close, then signals to its own child)
    hooks.log     the tool call ids the PreToolUse hook saw (the holder's per-turn check)
    gemini/       agy's `--gemini-dir`: `config/hooks.json` (the cluster's hook),
                  `antigravity-cli/settings.json` (permission rules), agy's conversations

The canonical transcript is `<CLUSTER_HOME>/agy/<cluster_id>/transcripts/<session_id>.jsonl`,
kept when the session is removed.

The two gates: the hook (`cluster agy-hook`) answers every tool call `deny` or `force_ask`,
never allow, so every call agy runs also reaches the holder as a permission request; the holder
answers it with the same guard decision in-process and allows only an explicit allow
(`permission`). agy fails open when the hook fails; the permission gate fails closed.
"""

import fcntl
import io
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------- ASSUMPTIONS (agy 1.5.27)
# Probed on the real CLI agy 1.5.27 (docs/vendors.md 4.4, "Facts the holder rests on").

#: The CLI
CLI = "agy"
#: agy updates itself unless this is set
NO_UPDATE = {"AGY_CLI_DISABLE_AUTO_UPDATE": "1"}
#: Directories agy loads customization from (hooks, MCP, rules, workflows, skills, agents):
#: the four roots, and the skill directories the binary lists. agy looks for them in the
#: session's cwd and in every parent up to the repository root, the first directory holding
#: `.git` (a file, for a worktree): for a session in its tree that is the tree's top level
#: only. Probe (docs/vendors.md 4.4): skills under `<tree>/.agents` and `<tree>/_agents` are
#: loaded; under a sub-directory, under a parent of the worktree, and under `~/.agents` they
#: are not. `.claude/skills`, `.gemini/skills` and `.cursor/skills` were not loaded by the
#: probe; the binary lists them, so they are checked too. Compared case-folded
CUSTOMIZATION_ROOTS = (".agents", ".agent", "_agents", "_agent")
SKILL_ROOTS = (".claude/skills", ".gemini/skills", ".cursor/skills")
LOADED_ROOTS = CUSTOMIZATION_ROOTS + SKILL_ROOTS
#: agy's own defaults besides the workspace's; passed as false (the probe saw no difference)
NO_DEFAULTS = "--include-default-customizations=false"
#: The hook timeout agy honours, seconds; a hook that fails or times out FAILS OPEN
HOOK_TIMEOUT_S = 30
#: Permission rules in `<gemini-dir>/antigravity-cli/settings.json`: every action asks
#: (Deny > Ask > Allow). Probe: reads outside the workspace are then asked even when the hook
#: fails; reads inside the workspace and `search_web` are not
SETTINGS = {"permissions": {"ask": ["read_file(*)", "write_file(*)", "command(*)",
                                    "read_url(*)", "execute_url(*)", "mcp(*)"]}}
#: What a tool call the hook denied says (its `tool_call_update` is `failed`, the
#: `rawOutput` a string starting `<HOOK_DENIED>: `; binary: `tool call denied by pre-tool
#: hook: %s`)
HOOK_DENIED = "tool call denied by pre-tool hook"
#: What a tool call whose permission request was rejected says: `permission check failed for
#: <tool> "<path>": user denied permission for <tool>(...)` (smoke runs 2 and 3)
PERMISSION_FAILED = "permission check failed for "
PERMISSION_DENIED = ": user denied permission for "
#: Tools and the arguments the cluster reads (hook payload `toolCall.args`, ACP `rawInput`)
SHELL_TOOL = "run_command"
SHELL_KEYS = frozenset({"CommandLine", "IsDaemon", "NotificationTimeoutSeconds",
                        "WaitMsBeforeAsync", "toolSummary", "BypassSandbox"})
FILE_TOOLS: dict[str, tuple[str, frozenset[str]]] = {
    "read_file": ("Read", frozenset({"Path", "StartLine", "EndLine", "ByteOffset",
                                     "toolSummary"})),
    "write_file": ("Write", frozenset({"Path", "Content", "Overwrite", "Append",
                                       "ArtifactMetadata", "toolSummary"})),
    "edit_file": ("Edit", frozenset({"Path", "Target", "Replacement", "Edits",
                                     "ArtifactMetadata", "toolSummary"})),
}
#: `manage_task` acts on the session's own background commands; `send_input` (stdin no hook
#: sees) is refused
TASK_TOOL = "manage_task"
TASK_ACTIONS = ("list", "status", "kill")
HARMLESS_TOOLS = ("update_steps",)
#: Everything else is refused by name: web (`search_web`, `read_url_content`), sub-agents,
#: MCP, browser, `send_message`, `schedule`

# ------------------------------------------------------------------------ END OF ASSUMPTIONS

START_WAIT_S = 120.0
STOP_GRACE_S = 20.0


# -- the session directory


def agy_root(cluster_home: str | Path | None = None) -> Path:
    from .. import layout

    return layout.home_dir(Path(cluster_home) if cluster_home else None) / "agy"


def session_dir(cluster_home: str | Path, cluster_id: str, session_id: str) -> Path:
    return agy_root(cluster_home) / cluster_id / session_id


def transcript_path(cluster_home: str | Path, cluster_id: str, session_id: str) -> Path:
    return agy_root(cluster_home) / cluster_id / "transcripts" / f"{session_id}.jsonl"


def gemini_dir(d: Path) -> Path:
    return d / "gemini"


def found_roots(cwd: str | Path) -> list[str]:
    """The customization roots agy would load for a session in `cwd` (`LOADED_ROOTS`): in
    `cwd` and each parent up to the first directory holding `.git`, else up to `/`"""
    here = Path(cwd)
    wanted = {r.casefold(): r for r in LOADED_ROOTS}
    found: list[str] = []
    while True:
        try:
            names = {n.casefold(): n for n in os.listdir(here)}
        except OSError as e:
            raise OSError(f"{here} cannot be listed: {e}") from None
        for key in wanted:
            first, _, rest = key.partition("/")
            if first not in names:
                continue
            if not rest:
                found.append(str(here / names[first]))
                continue
            try:
                inner = {n.casefold(): n for n in os.listdir(here / names[first])}
            except OSError:
                continue
            if rest in inner:
                found.append(str(here / names[first] / inner[rest]))
        if ".git" in names or here.parent == here:
            return sorted(found)
        here = here.parent


def find_by_short(short_id: str, cluster_home: str | Path | None = None) -> Path | None:
    found = sorted(agy_root(cluster_home).glob(f"k-*/{short_id}")) if short_id else []
    return found[0] if found else None


def find_by_conversation(conversation_id: str,
                         cluster_home: str | Path | None = None) -> Path | None:
    for d in sorted(agy_root(cluster_home).glob("k-*/s-*")):
        if _read(d / "state.json").get("conversation_id") == conversation_id:
            return d
    return None


def alive(d: Path) -> bool:
    """A holder holds the session's lock"""
    try:
        fd = os.open(d / "lock", os.O_RDONLY)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except OSError:
        return True
    finally:
        os.close(fd)
    return False


def post(d: Path, text: str) -> None:
    """A message for the session: one inbox file, written whole (temp file and rename)"""
    inbox = d / "inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    name = f"{time.time_ns():020d}-{os.getpid()}"
    tmp = inbox / f".{name}.tmp"
    tmp.write_text(text)
    os.replace(tmp, inbox / f"{name}.msg")


class HolderError(Exception):
    """A holder that could not start or take a message: a named failure"""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code, self.detail = code, detail


def start_holder(d: Path, launch: Mapping[str, Any], prompt: str,
                 env: Mapping[str, str]) -> None:
    """Write the launch, post the first prompt, start the holder; return once agy gave the
    conversation id"""
    if alive(d):
        raise HolderError("start_failed", f"a holder already runs for {d.name}")
    _write_launch(d, launch, conversation=None)
    post(d, prompt)
    _spawn(d, launch, env)
    _wait(d, lambda s: bool(s.get("conversation_id")))


def deliver(d: Path, message: str, env: Mapping[str, str], *,
            launch: Mapping[str, Any] | None = None, conversation: str | None = None) -> None:
    """A message for the session (with a new launch, when given). No live holder: one is
    started, which loads the conversation; return once it is ready"""
    if launch is not None:
        _write_launch(d, launch, conversation)
    post(d, message)
    if not alive(d):
        state = _read(d / "state.json")
        state.pop("ready_at", None)
        _write(d / "state.json", state)
        _spawn(d, _read(d / "launch.json"), env)
        _wait(d, lambda s: bool(s.get("ready_at")))


def stop_holder(d: Path, wait: float) -> bool:
    """Ask the holder to stop (it cancels the turn, closes agy's stdin, then signals its own
    child); True once its lock is free and agy's process group is empty. A holder that died
    (SIGKILL) leaves its agy running: that group is ended here"""
    if alive(d):
        (d / "stop").write_text("")
        deadline = time.monotonic() + max(wait, 0.0)
        while alive(d):
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.05)
    return reap_agy(d)


def start_time(pid: int) -> str | None:
    """A live process's start time, as `ps` prints it (None: no such process). The one place
    the cluster reads `ps`: telling the recorded agy from a later process with its pid"""
    try:
        p = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True,
                           text=True, timeout=5, env={"PATH": "/bin:/usr/bin", "LC_ALL": "C"})
    except (OSError, subprocess.SubprocessError):
        return None
    return p.stdout.strip() or None


def _group_live(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return False  # a group of another user: not the agy the holder started
    return True


def reap_agy(d: Path, grace: float = 5.0) -> bool:
    """End what is left of the agy a holder started (`agy_pgid`, `agy_started` in its state):
    its process group, SIGTERM then SIGKILL. True once the group is empty, or is proven not
    that agy's: a group id is a pid that is not reused while the group has a member, so a
    group whose leader runs with another start time is another group. Proven only with both
    start times known: a live group whose leader's start time is not known (none recorded,
    or the leader gone and its members left) is taken as that agy's, and ended"""
    state = _read(d / "state.json")
    pgid, started = state.get("agy_pgid"), state.get("agy_started")
    if not isinstance(pgid, int) or pgid <= 1 or not _group_live(pgid):
        return True
    leader = start_time(pgid)
    if isinstance(started, str) and leader is not None and leader != started:
        return True
    for sig, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, grace)):
        try:
            os.killpg(pgid, sig)
        except OSError:
            pass
        deadline = time.monotonic() + wait
        while _group_live(pgid):
            if time.monotonic() >= deadline:
                break
            time.sleep(0.05)
        else:
            return True
    return not _group_live(pgid)


def remove_holder(d: Path) -> bool:
    """Stop, then delete the session directory, agy's conversation in it included; the
    transcript is kept (usage is counted after a remove)"""
    if not stop_holder(d, STOP_GRACE_S):
        return False
    shutil.rmtree(d, ignore_errors=True)
    return not d.exists()


def _spawn(d: Path, launch: Mapping[str, Any], env: Mapping[str, str]) -> None:
    """`cluster agy-holder <dir>`, detached in its own session; the holder takes its lock or
    exits (another holder runs)"""
    if shutil.which(CLI, path=env.get("PATH")) is None:
        raise HolderError("cli_missing", "agy is not on PATH")
    (d / "stop").unlink(missing_ok=True)
    with open(d / "holder.log", "ab") as log:
        subprocess.Popen([*cluster_argv(str(launch.get("cluster_bin") or "")), "agy-holder",
                          str(d)], cwd=str(d), env=dict(env), stdin=subprocess.DEVNULL,
                         stdout=log, stderr=log, start_new_session=True)


def _wait(d: Path, ready: Any) -> None:
    """Until `ready(state)`, or the holder's failure; a holder that never comes is stopped"""
    deadline = time.monotonic() + START_WAIT_S
    seen_alive = False
    while True:
        state = _read(d / "state.json")
        failure = state.get("failure")
        if isinstance(failure, dict) and float(failure.get("at") or 0) >= time.time() - \
                START_WAIT_S - 5 and not alive(d):
            raise HolderError(str(failure.get("code") or "start_failed"),
                              str(failure.get("detail") or ""))
        if ready(state) and alive(d):
            return
        seen_alive = seen_alive or alive(d)
        if seen_alive and not alive(d):
            # the holder ended: what it recorded decides (read after it ended, not before)
            failure = _read(d / "state.json").get("failure")
            if isinstance(failure, dict) and failure.get("code"):
                raise HolderError(str(failure["code"]), str(failure.get("detail") or ""))
        if time.monotonic() >= deadline or (seen_alive and not alive(d)):
            stop_holder(d, STOP_GRACE_S)
            raise HolderError("start_failed", "the agy holder did not start: "
                              + _tail(d / "holder.log"))
        time.sleep(0.05)


def _write_launch(d: Path, spec: Mapping[str, Any], conversation: str | None) -> None:
    d.mkdir(parents=True, exist_ok=True)
    state = _read(d / "state.json")
    if conversation:
        state["conversation_id"] = conversation
    state.pop("failure", None)
    _write(d / "launch.json", dict(spec))
    _write(d / "state.json", state)


def _read(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write(path: Path, data: Mapping[str, Any]) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True))
    os.replace(tmp, path)


def _tail(path: Path) -> str:
    try:
        return path.read_text()[-300:].strip()
    except OSError:
        return ""


def cluster_argv(cluster_bin: str) -> list[str]:
    """`cluster` as the composed `cluster_bin` names it when that is an executable path, else
    this Python running the package (isolated: the tree's files are never imported)"""
    if os.path.isabs(cluster_bin) and os.access(cluster_bin, os.X_OK):
        return [cluster_bin]
    return [sys.executable, "-I", "-m", "cluster"]


# -- identity and the two gates


def identity_env(cluster_home: str, session: str, role: str, branch: str,
                 user_home: str) -> dict[str, str]:
    """What the guard decides by (`guards.context`): the session's identity"""
    return {"CLUSTER_HOME": cluster_home, "CLUSTER_SESSION": session, "CLUSTER_ROLE": role,
            "CLUSTER_BRANCH": branch, "CLUSTER_USER_HOME": user_home, "HOME": user_home}


def translate(tool: Any, args: Any) -> tuple[str, dict[str, Any]]:
    """The canonical (tool, input) of one agy tool call; ValueError (the reason) for a tool or
    an argument the cluster does not read"""
    if not isinstance(tool, str) or not tool:
        raise ValueError("a tool call without a name")
    if args is not None and not isinstance(args, dict):
        raise ValueError(f"{tool}: arguments that are not an object")
    data = args or {}
    if tool == SHELL_TOOL:
        odd = sorted(set(data) - SHELL_KEYS)
        if odd:
            raise ValueError(f"run_command with arguments the cluster does not read: {odd}")
        if data.get("IsDaemon") or data.get("BypassSandbox"):
            raise ValueError("run_command with IsDaemon or BypassSandbox")
        command = data.get("CommandLine")
        if not isinstance(command, str):
            raise ValueError("run_command without a command line")
        return "Bash", {"command": command}
    if tool in FILE_TOOLS:
        canonical, keys = FILE_TOOLS[tool]
        odd = sorted(set(data) - keys)
        if odd:
            raise ValueError(f"{tool} with arguments the cluster does not read: {odd}")
        path = data.get("Path")
        if not isinstance(path, str) or not path:
            raise ValueError(f"{tool} without a path")
        if canonical == "Write":
            return "Write", {"file_path": path, "content": str(data.get("Content") or "")}
        return canonical, {"file_path": path}
    if tool == TASK_TOOL:
        if data.get("Action") not in TASK_ACTIONS:
            raise ValueError(f"manage_task {data.get('Action')!r} is refused")
        return tool, {}
    if tool in HARMLESS_TOOLS:
        return tool, {}
    raise ValueError(f"the agy tool {tool!r} is not one the cluster allows")


def permission(spec: Mapping[str, Any], tool: Any, args: Any) -> str | None:
    """Gate 2, the holder's answer to a permission request: None allows; anything else is the
    reason it is rejected. Only an explicit allow of the guard allows"""
    from .. import guards

    try:
        name, tool_input = translate(tool, args)
        env = identity_env(str(spec["cluster_home"]), str(spec["session_id"]),
                           str(spec["role"]), str(spec["branch"]), str(spec["user_home"]))
        decision = guards.decide(name, tool_input, guards.context(env, spec.get("cwd")))
    except Exception as e:  # noqa: BLE001 - anything unexpected rejects
        return f"{type(e).__name__}: {e}"
    if decision.refusal is not None:
        return f"{decision.refusal.rule}: {decision.refusal.reason}"
    return _incomplete()


def _incomplete() -> str | None:
    """An allow (gate 2) or a `force_ask` (gate 1) stands only when every `cluster` module
    this process loaded ran to its last line (`hook.complete`): a module cut short by an
    upgrade replacing the package could otherwise decide without its checks"""
    from .. import hook

    if hook.complete():
        return None
    return hook.MID_UPGRADE


def reply(decision: str, reason: str) -> str:
    return json.dumps({"decision": decision, "reason": reason[:2000]}, separators=(",", ":"))


#: The hook flags `hooks_json` writes (identity, the session directory)
HOOK_FLAGS = ("--home", "--session", "--role", "--branch", "--user-home", "--dir")
#: What the wrapper prints when `cluster agy-hook` cannot run or prints no decision
WRAPPER_DENY = reply("deny", "cluster hook could not run: tool call refused")


def hooks_json(spec: Mapping[str, Any]) -> str:
    """`<gemini-dir>/config/hooks.json`: PreToolUse runs `cluster agy-hook` with the session's
    identity, through `/bin/sh` so that agy always gets one decision on exit 0 (agy fails OPEN
    on a hook error): the hook's own deny or force_ask line, else the wrapper's deny"""
    flags = ["--home", spec["cluster_home"], "--session", spec["session_id"], "--role",
             spec["role"], "--branch", spec["branch"], "--user-home", spec["user_home"],
             "--dir", spec["dir"]]
    cbin = str(spec.get("cluster_bin") or "")
    inner = shlex.join([*cluster_argv(cbin), "agy-hook", *flags])
    deny = shlex.quote(WRAPPER_DENY)
    # exactly one line, a deny or a force_ask; anything else (no output, an allow, a second
    # line) is the wrapper's deny
    script = (f"o=$({inner} 2>/dev/null); nl=$(printf '\\n.'); nl=${{nl%.}}; "
              f"case \"$o\" in *\"$nl\"*) o={deny};; "
              "'{\"decision\":\"deny\",'*|'{\"decision\":\"force_ask\",'*) ;; "
              f"*) o={deny};; esac; printf '%s\\n' \"$o\"; exit 0")
    entry = {"PreToolUse": [{"matcher": "*", "hooks": [{
        "type": "command", "command": f"/bin/sh -c {shlex.quote(script)}",
        "timeout": HOOK_TIMEOUT_S}]}]}
    return json.dumps({"cluster": entry}, indent=2, sort_keys=True) + "\n"


def hook_main(_verb: str, argv: list[str]) -> int:
    """`cluster agy-hook <flags>`: gate 1, agy's PreToolUse hook. Always exit 0 with one
    decision line: `deny` (the guard's refusal, an unknown tool, any error) or `force_ask`
    (the guard allows: the holder's permission gate decides again)"""
    try:
        raw = sys.stdin.read()
        answer = hook_decide(argv, raw)
        cut = _incomplete() if '"force_ask"' in answer else None
        print(answer if cut is None else reply("deny", cut))
    except BaseException as e:  # noqa: BLE001 - deny on anything
        print(reply("deny", f"cluster: refused (internal): {type(e).__name__}: {e}"))
    return 0


def hook_decide(argv: Sequence[str], raw: str) -> str:

    flags: dict[str, str] = {}
    for flag, value in zip(argv[::2], argv[1::2], strict=False):
        if flag not in HOOK_FLAGS or flag in flags:
            return reply("deny", f"cluster: refused (malformed): hook argument {flag}")
        flags[flag] = value
    payload = json.loads(raw)
    call = payload.get("toolCall") if isinstance(payload, dict) else None
    if not isinstance(call, dict) or payload.get("hookEventName") != "PreToolUse":
        return reply("deny", "cluster: refused (malformed): not a PreToolUse tool call")
    answer = _hook_answer(flags, payload, call)
    log = flags.get("--dir")
    if log:  # the holder's check reads it: the id, the tool, this hook's decision
        with open(Path(log) / "hooks.log", "a") as f:
            f.write(f"{call.get('id')}\t{call.get('name')}\t{json.loads(answer)['decision']}\n")
    return answer


def _hook_answer(flags: Mapping[str, str], payload: Mapping[str, Any],
                 call: Mapping[str, Any]) -> str:
    from .. import hook

    try:
        tool, tool_input = translate(call.get("name"), call.get("args"))
    except ValueError as e:
        return reply("deny", f"cluster: refused (vendor_tool): {e}")
    env = identity_env(flags["--home"], flags["--session"], flags["--role"], flags["--branch"],
                       flags["--user-home"])
    canonical = {"hook_event_name": "PreToolUse", "session_id": payload.get("conversationId"),
                 "cwd": payload.get("cwd"), "tool_use_id": call.get("id"), "tool_name": tool,
                 "tool_input": tool_input}
    out, err = io.StringIO(), io.StringIO()
    code = hook.pre_tool_use(canonical, env, out, err)
    if code == 0 and "updatedInput" not in out.getvalue():
        return reply("force_ask", "cluster: the guard allows; the holder decides")
    if code == 0:
        return reply("deny", "cluster: refused (malformed): a bundle step rewrote the call, "
                     "which agy cannot take")
    return reply("deny", err.getvalue().strip() or "cluster: refused")

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
