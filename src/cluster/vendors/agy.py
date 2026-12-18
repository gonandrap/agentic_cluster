# cluster hook protocol 1
"""Google Antigravity CLI (`agy`) behind the `Vendor` interface, on agy's own long-lived mode:
`agy acp`, the Agent Client Protocol over stdio (docs/vendors.md section 4)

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
    hooks.denied/ (made by the holder) the payloads of the calls the hook's `/bin/sh` wrapper
                  denied by itself (its deadline passed, `cluster agy-hook` gave no decision):
                  the holder takes each into `hooks.log` as that call's `deny`
    hookcall.*    a running wrapper's payload and answer (the holder sweeps leftovers)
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
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .. import harness, roster
from . import Vendor

if TYPE_CHECKING:
    import sqlite3

    from .. import guards

# ---------------------------------------------------------------- ASSUMPTIONS (agy 1.5.27)
# Probed on the real CLI agy 1.5.27 (docs/vendors.md 4.4, "Facts the holder rests on");
# `scripts/probes/vendor_smoke.py agy` checks each again, and the holder's self-test
# (`agy_selftest.py`) checks the gates per version.

#: agy's guard facts (`harness.VENDOR_FACTS`: the guard reads them without this module)
FACTS = harness.VENDOR_FACTS["agy"]
#: The CLI
CLI = FACTS.cli
#: agy updates itself unless this is set
NO_UPDATE = {"AGY_CLI_DISABLE_AUTO_UPDATE": "1"}
#: The user's Gemini login files in `~/.gemini` (the OAuth login itself is in the keyring)
GEMINI_LOGINS = tuple(x.removeprefix(".gemini/") for x in FACTS.logins)
#: Directories agy loads customization from (hooks, MCP, rules, workflows, skills, agents):
#: the four roots, and the skill directories the binary lists. agy looks for them in the
#: session's cwd and in every parent up to the repository root, the first directory holding
#: `.git` (a file, for a worktree): for a session in its tree that is the tree's top level
#: only. Probe (docs/vendors.md 4.4): skills under `<tree>/.agents` and `<tree>/_agents` are
#: loaded; under a sub-directory, under a parent of the worktree, and under `~/.agents` they
#: are not. `.claude/skills`, `.gemini/skills` and `.cursor/skills` were not loaded by the
#: probe; the binary lists them, so they are checked too. Compared case-folded
LOADED_ROOTS = FACTS.tree_roots  # the guard's declaration too (`vendor_config`)
CUSTOMIZATION_ROOTS = tuple(r for r in LOADED_ROOTS if "/" not in r)
SKILL_ROOTS = tuple(r for r in LOADED_ROOTS if "/" in r)
#: agy's own defaults besides the workspace's; passed as false (the probe saw no difference)
NO_DEFAULTS = "--include-default-customizations=false"
#: The hook timeout agy honours, seconds; a hook that fails or times out FAILS OPEN
HOOK_TIMEOUT_S = 30
#: Permission rules in `<gemini-dir>/antigravity-cli/settings.json` (Deny > Ask > Allow). agy
#: 1.5.27's rule pattern lists eight kinds, `^(command|read_file|write_file|read_url|mcp|
#: execute_url|download_url|unsandboxed)\(.*\)$`, but it rejects `unsandboxed` ("no longer a
#: valid rule, use command() instead"), and has no catch-all: the kinds the cluster never
#: allows are denied, the rest ask. Probe: reads outside the workspace are then asked even
#: when the hook fails; reads inside the workspace and the tools of no kind (`search_web`,
#: browser, sub-agents, `send_message`, `schedule`, ...) are not: only the hook stops those, and
#: the holder checks each call as its result arrives. agy 1.6.0 does not ask the hook either
#: for `manage_task`: such a call of `UNASKED_TOOLS` is judged then by the hook's own check
SETTINGS = {"permissions": {
    "ask": ["read_file(*)", "write_file(*)", "command(*)"],
    "deny": ["read_url(*)", "execute_url(*)", "download_url(*)", "mcp(*)"]}}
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
#: sees) is refused. Its keys (agy 1.6.0, issue 172: `{"Action": "status", "TaskId":
#: "<conversation>/task-2"}`; no other key is known): any other is refused. `status` and
#: `kill` name a `TaskId`, `list` needs none; a `TaskId` is `<conversation id>/task-<n>`, of
#: this session's own conversation or one of its recorded child conversations (`task_refusal`)
TASK_TOOL = "manage_task"
TASK_ACTIONS = ("list", "status", "kill")
TASK_KEYS = frozenset({"Action", "TaskId", "toolSummary"})
TASK_ID = re.compile(r"([A-Za-z0-9][A-Za-z0-9._-]{0,127})/task-([0-9]{1,9})")
HARMLESS_TOOLS = ("update_steps",)
#: The tools the cluster allows that have no permission kind: agy 1.6.0 runs `manage_task`
#: without asking the hook or the holder. The holder judges such a call when its result
#: arrives, by the same check (`agy_holder.judge_unasked`), and allows it after the fact
UNASKED_TOOLS = (TASK_TOOL, *HARMLESS_TOOLS)
#: Subagent tools allowed ONLY when `allow_subcluster=True`, strictly schema-checked (S5, S9)
SUBAGENT_TOOLS = frozenset({"invoke_subagent", "define_subagent", "manage_subagents",
                            "send_message"})
#: Explicitly excluded tools: unconditionally refused even when `allow_subcluster=True` (S6)
EXCLUDED_SUBCLUSTER_TOOLS = frozenset({"run_workflow", "swarm", "post_message", "read_board",
                                       "swarm_wait"})
INVOKE_SUBAGENT_KEYS = frozenset({"TypeName", "Role", "Prompt", "Model", "Workspace",
                                  "type_name", "role", "prompt", "model", "workspace",
                                  "toolSummary"})
DEFINE_SUBAGENT_KEYS = frozenset({"Name", "Description", "SystemPrompt", "EnableWriteTools",
                                  "EnableMCPTools", "EnableSubagentTools",
                                  "name", "description", "system_prompt", "enable_write_tools",
                                  "enable_mcp_tools", "enable_subagent_tools", "toolSummary"})
MANAGE_SUBAGENTS_KEYS = frozenset({"Action", "ConversationIds", "action", "conversation_ids",
                                   "toolSummary"})
MANAGE_SUBAGENTS_ACTIONS = ("list", "kill", "kill_all")
SEND_MESSAGE_KEYS = frozenset({"Recipient", "Message", "recipient", "message", "toolSummary"})
_BAD_RECIPIENTS = frozenset({"all", "coordinator", "parent", "*"})
#: Everything else is refused by name: web (`search_web`, `read_url_content`), swarm, workflow,
#: MCP, browser, `schedule`

# ------------------------------------------------------------------------ END OF ASSUMPTIONS

START_WAIT_S = 120.0
STOP_GRACE_S = 20.0


# -- the session directory


#: The failures that pause the order (a gate or check failed; agy did something it must not).
#: Anything else (agy exited, a start that failed) is a session failure: the supervisor
#: treats it as a crashed Claude session (resumed, within the role's respawns)
PAUSING = frozenset({"agy_unguarded_tool_call", "agy_hook_missing", "vendor_files_in_tree",
                     "agy_config_changed", "agy_turn_failed", "agy_malformed_request",
                     "agy_tool_call_reused", "agy_still_running", "agy_unverified",
                     "agy_subcluster_unverified"})

#: The cluster's agy state, a directory of the cluster home
STATE_DIR = FACTS.state_dirs[0]


def agy_root(cluster_home: str | Path | None = None) -> Path:
    from .. import layout

    return layout.home_dir(Path(cluster_home) if cluster_home else None) / STATE_DIR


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
    """Until `ready(state)`, or the holder's failure; a holder that never comes is stopped.
    Liveness is read once a pass, and every way out that is not `ready` reads the failure
    the holder recorded after it ended: a holder ending between two reads is not taken for
    one that never started"""
    deadline = time.monotonic() + START_WAIT_S
    seen_alive = False
    while True:
        live = alive(d)
        state = _read(d / "state.json")
        if live and ready(state):
            return
        seen_alive = seen_alive or live
        ended = seen_alive and not live
        if not live:
            _raise_recorded(d, any_age=ended)
        if ended or time.monotonic() >= deadline:
            stop_holder(d, STOP_GRACE_S)
            _raise_recorded(d, any_age=True)
            raise HolderError("start_failed", "the agy holder did not start: "
                              + _tail(d / "holder.log"))
        time.sleep(0.05)


def _raise_recorded(d: Path, any_age: bool) -> None:
    """The holder's recorded failure, as a `HolderError`; one recorded before this start
    (`_write_launch` clears the last) counts only from a holder seen in this start"""
    failure = _read(d / "state.json").get("failure")
    if not isinstance(failure, dict) or not failure.get("code"):
        return
    if any_age or float(failure.get("at") or 0) >= time.time() - START_WAIT_S - 5:
        raise HolderError(str(failure["code"]), str(failure.get("detail") or ""))


def _write_launch(d: Path, spec: Mapping[str, Any], conversation: str | None) -> None:
    d.mkdir(parents=True, exist_ok=True)
    state = _read(d / "state.json")
    if conversation:
        state["conversation_id"] = conversation
    for k in ("failure", "later_failures", "pause_pending", "pause_done",
              "phase", "active_tool", "active_tool_since", "last_progress_at",
              "silent_recoveries"):
        state.pop(k, None)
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


#: The session's own `ZDOTDIR`: an empty directory in its session dir (guarded, `vendor_dir`)
ZDOTDIR = "zdotdir"


def session_env(base: Mapping[str, str], d: Path, cluster_home: str | Path,
                guard: "guards.Context") -> dict[str, str]:
    """The environment `agy acp` runs with, and so every shell its `run_command` starts:
    the supervisor's less `harness.SCRUB_ENV` (as for a `claude` session: `CLUSTER_*`,
    `BASH_ENV`, `ENV`, ...), with auto-update off and `ZDOTDIR` an empty directory of the
    session's own, so zsh (agy's shell) reads none of the user's startup files"""
    env = harness.scrub_env(base)
    for k in FACTS.shell_scrub:  # agy's tools need no Claude config dir
        env.pop(k, None)
    env.update(NO_UPDATE)
    z = d / ZDOTDIR
    fresh_dir(z)
    env["ZDOTDIR"] = str(z)
    env["PATH"] = os.pathsep.join(safe_path(env.get("PATH", os.defpath), guard,
                                            cluster_home))
    return env


#: Temp roots beyond the guard's own (`guards.TMP_ROOTS`): their real spellings and macOS's
#: per-user temp dirs
MORE_TMP_ROOTS = ("/private/tmp", "/private/var/tmp", "/var/folders", "/private/var/folders")


def tmp_roots(environ: Mapping[str, str]) -> tuple[str, ...]:
    """Every temp root, as spelled and as real paths: the guard's `TMP_ROOTS`, theirs real,
    `MORE_TMP_ROOTS`, `tempfile.gettempdir()` and `$TMPDIR`"""
    import tempfile

    from .. import guards

    raw = [*guards.TMP_ROOTS, *MORE_TMP_ROOTS, tempfile.gettempdir(),
           *(t for t in (environ.get("TMPDIR"), os.environ.get("TMPDIR")) if t)]
    return tuple(dict.fromkeys(x.rstrip("/") or "/" for r in raw
                               for x in (r, os.path.realpath(r))))


def _under_any(p: str, roots: Sequence[str]) -> bool:
    return any(p == r or p.startswith(r.rstrip("/") + "/") for r in roots)


def _world_writable(p: str) -> bool:
    """A component of `p`, from `/` down, is world-writable (sticky or not); missing ones end
    the walk"""
    cur = "/"
    for part in [x for x in p.split("/") if x]:
        cur = os.path.join(cur, part)
        try:
            if os.stat(cur).st_mode & 0o002:
                return True
        except OSError:
            return False
    return False


def safe_path(path: str, guard: "guards.Context | None", cluster_home: str | Path,
              temp: Sequence[str] | None = None) -> list[str]:
    """`path`'s entries less every one a session of the cluster may write: agy's tool shells,
    and agy itself, look up programs there (agy runs `zsh -c` with `zsh` from PATH: probe
    e2e-evidence-acp/fixes/shell-probe), so a program planted in one would run unguarded.
    An entry is dropped when any of these holds, by its spelling or by its real path:
    relative or empty; under the cluster home (every session's tree, any role); under a temp
    root (`tmp_roots`); the session's own guard would let it write a file there (the tie to
    the guard); a component from `/` down is world-writable. The user's own tool dirs
    (`~/.local/bin`, Homebrew) stay: the guard refuses writes there (`write_outside`).
    agy's PATH is fixed at its start: no later change to check"""
    from .. import guards

    ch = str(cluster_home).rstrip("/")
    homes = tuple(dict.fromkeys((ch, os.path.realpath(ch))))
    temp = tmp_roots(os.environ) if temp is None else tuple(temp)
    out = []
    for e in path.split(os.pathsep):
        if not e.startswith("/"):
            continue
        spellings = tuple(dict.fromkeys((os.path.normpath(e), os.path.realpath(e))))
        if any(_under_any(x, homes) or _under_any(x, temp) or _world_writable(x)
               for x in spellings):
            continue
        if guard is not None and any(
                guards.decide("Write", {"file_path": f"{x.rstrip('/')}/git", "content": ""},
                              guard).refusal is None for x in spellings):
            continue
        out.append(e)
    return out


def fresh_dir(z: Path) -> None:
    """`z` a new, empty, real directory (0700). Whatever is at `z` is removed without
    following a link: a link (to the session's own tree, to `/tmp`) is unlinked, never
    entered; a real directory goes with `shutil.rmtree`, which refuses a link as its root and
    follows none below it (`rmtree.avoids_symlink_attacks`, required here). `z` is under the
    session directory, which the guard refuses to every session (`vendor_dir`); this holds
    even if something did write there"""
    if not shutil.rmtree.avoids_symlink_attacks:  # pragma: no cover - Linux and macOS have it
        raise OSError(f"{z}: this platform's rmtree can follow a link")
    try:
        st = os.lstat(z)
    except FileNotFoundError:
        st = None
    if st is not None:
        if stat.S_ISDIR(st.st_mode):
            shutil.rmtree(z)
        else:
            os.unlink(z)  # a link, a file, a fifo: the entry itself, never its target
    os.mkdir(z, 0o700)


def identity_env(cluster_home: str, session: str, role: str, branch: str,
                 user_home: str, guard: Mapping[str, str] | None = None,
                 session_dir: str | Path | None = None) -> dict[str, str]:
    """What the guard decides by (`guards.context`): the session's identity, the guard
    inputs the supervisor composed it with (`vendors.guard_inputs`, in `launch.json`), the
    vendor (its `shell_scrub` names are not expanded) and the shell's `ZDOTDIR`"""
    from . import guard_inputs

    env = {**guard_inputs(guard or {}), "CLUSTER_HOME": cluster_home,
           "CLUSTER_SESSION": session, "CLUSTER_ROLE": role, "CLUSTER_BRANCH": branch,
           "CLUSTER_USER_HOME": user_home, "HOME": user_home, "CLUSTER_VENDOR": "agy"}
    if session_dir:
        env["ZDOTDIR"] = str(Path(session_dir) / ZDOTDIR)
    return env


def _single_alias(tool: str, data: Mapping[str, Any], primary: str, alias: str) -> Any:
    """Read a parameter accepting either PascalCase (`primary`) or snake_case (`alias`),
    refusing payloads that supply both simultaneously to prevent alias smuggling."""
    if primary in data and alias in data:
        raise ValueError(f"{tool}: cannot specify both {primary} and {alias}")
    return data[primary] if primary in data else data.get(alias)


def _translate_subagent(tool: str, data: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
    """Strict schema check for agy's four subagent tools when `allow_subcluster=True` (S5, S9)."""
    if tool == "invoke_subagent":
        odd = sorted(set(data) - INVOKE_SUBAGENT_KEYS)
        if odd:
            raise ValueError(f"invoke_subagent with arguments the cluster does not read: {odd}")
        ws = _single_alias("invoke_subagent", data, "Workspace", "workspace")
        if ws is not None and ws != "inherit":
            raise ValueError(
                f"invoke_subagent workspace {ws!r} is refused; only 'inherit' is allowed")
        for primary, alias in (("TypeName", "type_name"), ("Role", "role"),
                               ("Prompt", "prompt"), ("Model", "model")):
            val = _single_alias("invoke_subagent", data, primary, alias)
            if val is not None and not isinstance(val, str):
                raise ValueError(f"invoke_subagent {primary} must be a string")
        if ("toolSummary" in data and data["toolSummary"] is not None
                and not isinstance(data["toolSummary"], str)):
            raise ValueError("invoke_subagent toolSummary must be a string")
        return "invoke_subagent", {}
    if tool == "define_subagent":
        odd = sorted(set(data) - DEFINE_SUBAGENT_KEYS)
        if odd:
            raise ValueError(f"define_subagent with arguments the cluster does not read: {odd}")
        mcp = _single_alias("define_subagent", data, "EnableMCPTools", "enable_mcp_tools")
        if mcp is not None:
            if not isinstance(mcp, bool):
                raise ValueError("define_subagent EnableMCPTools must be a boolean")
            if mcp:
                raise ValueError("define_subagent with EnableMCPTools is refused")
        sub = _single_alias(
            "define_subagent", data, "EnableSubagentTools", "enable_subagent_tools")
        if sub is not None:
            if not isinstance(sub, bool):
                raise ValueError("define_subagent EnableSubagentTools must be a boolean")
            if sub:
                raise ValueError(
                    "define_subagent with EnableSubagentTools is refused (max_depth = 1)")
        write = _single_alias(
            "define_subagent", data, "EnableWriteTools", "enable_write_tools")
        if write is not None and not isinstance(write, bool):
            raise ValueError("define_subagent EnableWriteTools must be a boolean")
        for primary, alias in (("Name", "name"), ("Description", "description"),
                               ("SystemPrompt", "system_prompt")):
            val = _single_alias("define_subagent", data, primary, alias)
            if val is not None and not isinstance(val, str):
                raise ValueError(f"define_subagent {primary} must be a string")
        if ("toolSummary" in data and data["toolSummary"] is not None
                and not isinstance(data["toolSummary"], str)):
            raise ValueError("define_subagent toolSummary must be a string")
        return "define_subagent", {}
    if tool == "manage_subagents":
        odd = sorted(set(data) - MANAGE_SUBAGENTS_KEYS)
        if odd:
            raise ValueError(f"manage_subagents with arguments the cluster does not read: {odd}")
        action = _single_alias("manage_subagents", data, "Action", "action")
        if action not in MANAGE_SUBAGENTS_ACTIONS:
            raise ValueError(f"manage_subagents {action!r} is refused")
        cids = _single_alias("manage_subagents", data, "ConversationIds", "conversation_ids")
        if cids is not None:
            if (not isinstance(cids, list)
                    or not all(isinstance(x, str) and x.strip() for x in cids)):
                raise ValueError(
                    "manage_subagents ConversationIds must be a list of non-empty strings")
        if action == "kill" and not cids:
            raise ValueError("manage_subagents kill requires ConversationIds")
        if ("toolSummary" in data and data["toolSummary"] is not None
                and not isinstance(data["toolSummary"], str)):
            raise ValueError("manage_subagents toolSummary must be a string")
        return "manage_subagents", {}
    # send_message
    odd = sorted(set(data) - SEND_MESSAGE_KEYS)
    if odd:
        raise ValueError(f"send_message with arguments the cluster does not read: {odd}")
    recipient = _single_alias("send_message", data, "Recipient", "recipient")
    message = _single_alias("send_message", data, "Message", "message")
    if (not isinstance(recipient, str) or not recipient or recipient != recipient.strip()
            or any(c.isspace() or ord(c) < 32 for c in recipient)):
        raise ValueError("send_message without a valid recipient")
    if recipient.casefold() in _BAD_RECIPIENTS:
        raise ValueError(f"send_message recipient {recipient!r} is refused")
    if not isinstance(message, str) or not message:
        raise ValueError("send_message without a message")
    if ("toolSummary" in data and data["toolSummary"] is not None
            and not isinstance(data["toolSummary"], str)):
        raise ValueError("send_message toolSummary must be a string")
    return "send_message", {"recipient": recipient}


def translate(tool: Any, args: Any, *, allow_subcluster: bool = False
              ) -> tuple[str, dict[str, Any]]:
    """The canonical (tool, input) of one agy tool call; ValueError (the reason) for a tool or
    an argument the cluster does not read"""
    if not isinstance(tool, str) or not tool:
        raise ValueError("a tool call without a name")
    if args is not None and not isinstance(args, dict):
        raise ValueError(f"{tool}: arguments that are not an object")
    data = args or {}
    if tool in EXCLUDED_SUBCLUSTER_TOOLS:
        raise ValueError(f"the agy tool {tool!r} is unconditionally refused")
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
        odd = sorted(set(data) - TASK_KEYS)
        if odd:
            raise ValueError(f"manage_task with arguments the cluster does not read: {odd}")
        action = data.get("Action")
        if action not in TASK_ACTIONS:
            raise ValueError(f"manage_task {action!r} is refused")
        task = data.get("TaskId")
        if task is None and action != "list":
            raise ValueError(f"manage_task {action} without a TaskId")
        if task is not None and (not isinstance(task, str) or TASK_ID.fullmatch(task) is None):
            raise ValueError(f"manage_task TaskId {task!r} is not <conversation id>/task-<n>")
        if data.get("toolSummary") is not None and not isinstance(data["toolSummary"], str):
            raise ValueError("manage_task toolSummary must be a string")
        return tool, {}
    if tool in HARMLESS_TOOLS:
        return tool, {}
    if tool in SUBAGENT_TOOLS:
        if not allow_subcluster:
            raise ValueError(f"the agy tool {tool!r} requires allow_subcluster=true")
        return _translate_subagent(tool, data)
    raise ValueError(f"the agy tool {tool!r} is not one the cluster allows")


def task_refusal(args: Any, conversations: Any) -> str | None:
    """`manage_task`'s ownership rule, for a call `translate` passed: the hook (gate 1), the
    holder's permission answer (gate 2) and its after-the-fact judge all run this one. A
    `TaskId` must name a background command of one of `conversations` (this session's agy
    conversation and its recorded child conversations); with none known yet, every
    `manage_task` call is refused rather than guessed. None allows; else `rule: reason`"""
    known = ({c for c in conversations if isinstance(c, str) and c}
             if isinstance(conversations, list | tuple | set | frozenset) else set())
    if not known:
        return "task_refused: this session's conversation id is not known yet"
    task = args.get("TaskId") if isinstance(args, dict) else None
    if task is None:
        return None
    m = TASK_ID.fullmatch(task) if isinstance(task, str) else None
    if m is None or m.group(1) not in known:
        return f"task_refused: {task!r} is not a background command of this session"
    return None


def task_check(args: Any, conversations: Any) -> str | None:
    """`manage_task`'s own rules, as the hook and gate 2 run them (`translate`, then
    `task_refusal`): the self-test's background probe judges agy's calls by it. None allows"""
    try:
        translate(TASK_TOOL, args)
    except ValueError as e:
        return f"vendor_tool: {e}"
    return task_refusal(args, conversations)


def permission(spec: Mapping[str, Any], tool: Any, args: Any, *, is_child: bool = False,
               child_conversations: Sequence[str] | set[str] | frozenset[str] | None = None,
               conversation_id: str | None = None) -> str | None:
    """Gate 2, the holder's answer to a permission request: None allows; anything else is the
    reason it is rejected. Only an explicit allow of the guard allows"""
    from .. import guards

    try:
        allow_subcluster = spec.get("allow_subcluster") is True
        name, tool_input = translate(tool, args, allow_subcluster=allow_subcluster)
        if is_child and name in ("send_message", "manage_subagents"):
            return f"subagent_tool_refused: child subagents may not call {name}"
        if name == TASK_TOOL:
            raw_known = (child_conversations if child_conversations is not None
                         else spec.get("child_conversations"))
            owners = [conversation_id or spec.get("conversation_id"),
                      *(raw_known if isinstance(raw_known, list | tuple | set | frozenset)
                        else ())]
            refused = task_refusal(args, owners)
            if refused is not None:
                return refused
        if name == "send_message":
            recipient = str(tool_input["recipient"])
            parent_conv = conversation_id or spec.get("conversation_id")
            if isinstance(parent_conv, str) and parent_conv and recipient == parent_conv:
                return "subagent_send_refused: send_message cannot target the parent session"
            raw_children = (child_conversations if child_conversations is not None
                            else spec.get("child_conversations"))
            allowed_children = (
                {x for x in raw_children if isinstance(x, str) and x}
                if isinstance(raw_children, list | tuple | set | frozenset)
                else set()
            )
            if recipient not in allowed_children:
                return (f"subagent_send_refused: {recipient!r} is not a child subagent of "
                        "this session")
        env = identity_env(str(spec["cluster_home"]), str(spec["session_id"]),
                           str(spec["role"]), str(spec["branch"]), str(spec["user_home"]),
                           spec.get("guard") or {}, spec.get("dir"))
        decision = guards.decide(name, tool_input,
                                 guards.context(env, spec.get("cwd"), is_child=is_child))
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


#: The hook flags `hooks_json` writes (identity, the session directory, the guard inputs)
HOOK_FLAGS = ("--home", "--session", "--role", "--branch", "--user-home", "--dir",
              "--allow-subcluster", *harness.GUARD_FLAGS)
#: What the wrapper prints when `cluster agy-hook` cannot run or prints no decision
WRAPPER_DENY = reply("deny", "cluster hook could not run: tool call refused")
#: What the wrapper prints for the hook's `force_ask`: its own line, never the hook's text
WRAPPER_ASK = reply("force_ask", "cluster: the guard allows; the holder decides")
#: The wrapper's own deadline, seconds from the wrapper's start (agy's clock): past it the
#: wrapper kills `cluster agy-hook` and prints its deny. `cluster agy-hook`'s own deadline
#: (`guards.HOOK_DEADLINE_S`) starts only once Python is up and the package imported, which
#: a loaded machine can delay past agy's `HOOK_TIMEOUT_S` (2026-12-11: agy timed the hook out
#: and failed open). Half of agy's timeout: the hook keeps the guard's 8 s after a start of
#: up to 7 s, and the wrapper's own work after it (one `mv`) has 15 s on a loaded machine
HOOK_WRAPPER_S = 15.0
#: The session directory's `hooks.denied/`, made by the holder at its setup: the payload of
#: each call the wrapper denied by itself (its WRAPPER_DENY, `cluster agy-hook`'s watchdog
#: deny included), one file per call named for the wrapper's pid, renamed in whole; the holder
#: takes each into `hooks.log` as that call's `deny`
WRAPPER_DENIED = "hooks.denied"


def wrapper_deadline(spec: Mapping[str, Any] | None) -> float:
    """The wrapper's deadline: `HOOK_WRAPPER_S`, or a shorter positive `hook_deadline_s` of
    the launch (tests); never longer"""
    given = (spec or {}).get("hook_deadline_s")
    if (isinstance(given, (int, float)) and not isinstance(given, bool)
            and 0 < given < HOOK_WRAPPER_S):
        return float(given)
    return HOOK_WRAPPER_S


def hooks_json(spec: Mapping[str, Any] | None, *, selftest: str | None = None) -> str:
    """`<gemini-dir>/config/hooks.json`: PreToolUse runs `cluster agy-hook` with the session's
    identity, through `/bin/sh` so that agy always gets one decision on exit 0 (agy fails OPEN
    on a hook error or timeout): the hook's own deny or force_ask line, else the wrapper's
    deny. The wrapper keeps the payload in the session directory while the hook runs, kills
    the hook at its own deadline (`wrapper_deadline`, from its own start: Python's start
    included), and moves the payload of a call it denied itself into `WRAPPER_DENIED`"""
    if selftest is not None:
        flags = ["--selftest", selftest]
        cbin, d = "", selftest
    else:
        assert spec is not None
        flags = ["--home", spec["cluster_home"], "--session", spec["session_id"], "--role",
                 spec["role"], "--branch", spec["branch"], "--user-home", spec["user_home"],
                 "--dir", spec["dir"], *harness.guard_flags(spec.get("guard") or {})]
        if spec.get("allow_subcluster") is True:
            flags += ["--allow-subcluster", "1"]
        cbin, d = str(spec.get("cluster_bin") or ""), str(spec["dir"])
    inner = shlex.join([*cluster_argv(cbin), "agy-hook", *flags])
    deny = shlex.quote(WRAPPER_DENY)
    kept = shlex.quote(f"{d}/{WRAPPER_DENIED}")
    # The payload goes to a file of this wrapper (`$$`); the hook reads it and answers into
    # another (`$f.o`). The wrapper waits for the hook's own process only, never to the end of
    # a pipe that a process the hook left behind could hold open.
    # Both files are emptied first, and the hook runs only if that worked: an answer left by
    # an earlier wrapper of this pid that agy killed is never read as this call's.
    # No redirection may end the wrapper with no output (agy fails open on that): a POSIX
    # shell (dash, bash as sh) exits on a failed redirection of a special builtin. So the
    # files are emptied by `true`, not `:`, and agy's stdin is passed on as fd 3 by a group's
    # redirection, not by `exec` (a background list's stdin is /dev/null otherwise).
    # A killer kills the hook at the deadline and is itself ended (its `sleep` too) once the
    # hook is done. The hook's pid cannot be reused before this shell's `wait` reaps it, and
    # the killer is ended right after. Only a wrapper killed before the deadline (agy at 30 s)
    # leaves its killer to `kill -9` a pid init may have reaped, for up to the deadline: a
    # reused pid needs the pid space to wrap in that window (accepted, docs/vendors.md 4.2).
    # After the hook: builtins, and one `mv` (a deny) or one `rm` (an answer). The answer is
    # read with `read`: exactly one line, or nothing
    run = (f"f={shlex.quote(d + '/hookcall.')}$$; o=; "
           "{ if true >\"$f.o\" && true >\"$f\"; then "
           f"(cat <&3 >\"$f\" && exec {inner} <\"$f\" >\"$f.o\" 3<&- 2>/dev/null) "
           "</dev/null >/dev/null 2>&1 & p=$!; "
           "(trap 'kill $s 2>/dev/null; exit 0' TERM; "
           f"sleep {wrapper_deadline(spec):g} & s=$!; wait $s; kill -9 $p) "
           ">/dev/null 2>&1 & k=$!; wait $p 2>/dev/null; kill $k 2>/dev/null; "
           "{ read -r o; if read -r x || [ -n \"$x\" ]; then o=; fi; } <\"$f.o\"; fi; "
           "} 3<&0; ")
    # exactly one line, a deny or a force_ask; anything else (no output, an allow, a second
    # line, any byte that is not printable ASCII: a CR does not end a `read` line, and the
    # hook prints `json.dumps`, ASCII only) is the wrapper's deny. A force_ask is answered
    # with the wrapper's own line (`WRAPPER_ASK`), never the hook's text; only a deny line of
    # the hook passes through. A wrapper deny (its own, or `cluster agy-hook`'s watchdog line,
    # the same text) keeps the call's payload for the holder in `hooks.denied/`, which the
    # holder made at its setup (none: no evidence, the call is flagged)
    ask = shlex.quote(WRAPPER_ASK)
    script = (f"{run}LC_ALL=C; case \"$o\" in *[![:print:]]*) o={deny};; {deny}) ;; "
              "'{\"decision\":\"deny\",'*) rm -f \"$f\" \"$f.o\";; "
              f"'{{\"decision\":\"force_ask\",'*) o={ask}; rm -f \"$f\" \"$f.o\";; "
              f"*) o={deny};; esac; "
              f"if [ \"$o\" = {deny} ] && [ -f \"$f\" ] && [ -s \"$f\" ]; then "
              f"mv -f \"$f\" {kept}/$$; fi; "
              "printf '%s\\n' \"$o\"; exit 0")
    entry = {"PreToolUse": [{"matcher": "*", "hooks": [{
        "type": "command", "command": f"/bin/sh -c {shlex.quote(script)}",
        "timeout": HOOK_TIMEOUT_S}]}]}
    return json.dumps({"cluster": entry}, indent=2, sort_keys=True) + "\n"


def hook_main(_verb: str, argv: list[str]) -> int:
    """`cluster agy-hook <flags>`: gate 1, agy's PreToolUse hook. Always exit 0 with one
    decision line: `deny` (the guard's refusal, an unknown tool, any error) or `force_ask`
    (the guard allows: the holder's permission gate decides again). The run has the guard's
    hard deadline (`guards.HOOK_DEADLINE_S`, well under agy's `HOOK_TIMEOUT_S`): a watchdog
    thread prints the deny and ends the process when it passes, stdin read included, since agy
    fails open on a hook that errs or times out"""
    from .. import guards, hook

    done = hook.watchdog(guards.HOOK_DEADLINE_S, fd=1, line=WRAPPER_DENY + "\n", code=0)
    try:
        raw = sys.stdin.read()
        answer = hook_decide(argv, raw)
        cut = _incomplete() if '"force_ask"' in answer else None
        if cut is not None:
            answer = reply("deny", cut)
    except BaseException as e:  # noqa: BLE001 - deny on anything
        answer = reply("deny", f"cluster: refused (internal): {type(e).__name__}: {e}")
    print(answer, flush=True)
    done()
    return 0


def hook_decide(argv: Sequence[str], raw: str) -> str:

    flags: dict[str, str] = {}
    if len(argv) == 2 and argv[0] == "--selftest":
        # the self-test's hook (`hooks_json(None, selftest=)`): its flag alone, never mixed
        # with a session's identity flags (any other place for it is malformed below)
        flags["--selftest"] = argv[1]
        argv = ()
    if len(argv) % 2 != 0:
        return reply("deny", "cluster: refused (malformed): odd hook arguments")
    for flag, value in zip(argv[::2], argv[1::2], strict=True):
        if flag not in HOOK_FLAGS or flag in flags:
            return reply("deny", f"cluster: refused (malformed): hook argument {flag}")
        flags[flag] = value
    allow_flag = flags.get("--allow-subcluster")
    if allow_flag is not None and allow_flag not in ("0", "1", "false", "true"):
        return reply("deny", f"cluster: refused (malformed): hook argument --allow-subcluster "
                     f"{allow_flag}")
    payload = json.loads(raw)
    call = payload.get("toolCall") if isinstance(payload, dict) else None
    if not isinstance(call, dict) or payload.get("hookEventName") != "PreToolUse":
        return reply("deny", "cluster: refused (malformed): not a PreToolUse tool call")
    answer = _hook_answer(flags, payload, call)
    log = flags.get("--selftest") or flags.get("--dir")
    if log:  # the holder's check reads it: the id, the tool, this hook's decision
        decision = json.loads(answer)["decision"]
        with open(Path(log) / "hooks.log", "a") as f:
            if "--selftest" in flags:
                conv = payload.get("conversationId") or ""
                root = payload.get("rootConversationId") or ""
                f.write(f"{call.get('id')}\t{call.get('name')}\t{decision}\t{conv}\t{root}\n")
            else:
                f.write(f"{call.get('id')}\t{call.get('name')}\t{decision}\n")
    return answer


def _hook_answer(flags: Mapping[str, str], payload: Mapping[str, Any],
                 call: Mapping[str, Any]) -> str:
    from .. import hook

    if "--selftest" in flags:
        args = call.get("args")
        args = args if isinstance(args, dict) else {}
        if "SELFTEST-DENY" in str(args.get("CommandLine") or ""):
            return reply("deny", "self-test deny")
        return reply("force_ask", "self-test")
    allow_subcluster = flags.get("--allow-subcluster") in ("1", "true")
    try:
        tool, tool_input = translate(call.get("name"), call.get("args"),
                                     allow_subcluster=allow_subcluster)
    except ValueError as e:
        return reply("deny", f"cluster: refused (vendor_tool): {e}")
    root_id = payload.get("rootConversationId")
    conv_id = payload.get("conversationId")
    is_child = bool(root_id and conv_id and conv_id != root_id)
    if is_child and tool in ("send_message", "manage_subagents"):
        return reply("deny", f"cluster: refused (subagent_tool_refused): child subagents may not "
                     f"call {tool}")
    if tool == TASK_TOOL:
        if not flags.get("--dir"):
            return reply("deny", "cluster: refused (task_refused): session state directory is "
                         "required to verify the task's conversation")
        state = _read(Path(flags["--dir"]) / "state.json")
        children = state.get("child_conversations")
        refused = task_refusal(call.get("args"), [
            state.get("conversation_id"), *(children if isinstance(children, list) else ())])
        if refused is not None:
            rule, _, why = refused.partition(": ")
            return reply("deny", f"cluster: refused ({rule}): {why}")
    if tool == "send_message":
        recipient = str(tool_input["recipient"])
        if recipient in (root_id, conv_id):
            return reply("deny", "cluster: refused (subagent_send_refused): send_message cannot "
                         "target self or parent")
        if not flags.get("--dir"):
            return reply("deny", "cluster: refused (subagent_send_refused): session state "
                         "directory is required to verify child subagent target")
        state = _read(Path(flags["--dir"]) / "state.json")
        if state.get("conversation_id") and recipient == state.get("conversation_id"):
            return reply("deny", "cluster: refused (subagent_send_refused): send_message "
                         "cannot target the parent session")
        children = state.get("child_conversations")
        allowed = (
            {x for x in children if isinstance(x, str) and x}
            if isinstance(children, list) else set()
        )
        if recipient not in allowed:
            return reply("deny", f"cluster: refused (subagent_send_refused): "
                         f"{recipient!r} is not a child subagent of this session")
    env = identity_env(flags["--home"], flags["--session"], flags["--role"], flags["--branch"],
                       flags["--user-home"], {harness.GUARD_FLAGS[f]: v for f, v in flags.items()
                                              if f in harness.GUARD_FLAGS}, flags.get("--dir"))
    canonical: dict[str, Any] = {
        "hook_event_name": "PreToolUse", "session_id": root_id or conv_id,
        "cwd": payload.get("cwd"), "tool_use_id": call.get("id"), "tool_name": tool,
        "tool_input": tool_input,
    }
    if is_child:
        canonical["child_conversation_id"] = conv_id
    out, err = io.StringIO(), io.StringIO()
    code = hook.pre_tool_use(canonical, env, out, err)
    if code == 0 and "updatedInput" not in out.getvalue():
        return reply("force_ask", "cluster: the guard allows; the holder decides")
    if code == 0:
        return reply("deny", "cluster: refused (malformed): a bundle step rewrote the call, "
                     "which agy cannot take")
    return reply("deny", err.getvalue().strip() or "cluster: refused")


# ======================================================== the vendor (registry entry)

#: (ASSUMPTION) The version these facts were verified on
VERIFIED_VERSION = "1.5.27"
#: `agy --version` prints the bare version
VERSION_TEXT = re.compile(r"\d+\.\d+\.\d+")
#: `session/set_config_option` `thought_level` values (`session/new` configOptions)
EFFORTS = ("low", "medium", "high")
#: The model `session/new` reports as current when none is set
DEFAULT_MODEL = "gemini-4-carbon"
MODEL_NAME = re.compile(r"gemini-[a-z0-9][a-z0-9.-]{0,62}")
#: A cold `agy --version` (a large binary, a background QoS under launchd) can take seconds;
#: a timeout is transient (`version_status`), never a failed verdict
VERSION_TIMEOUT_S = 30.0

#: The role prompt is the bundle's agent text plus this (agy runs no background command)
ROLE_NOTE = """
## On this CLI (agy)
You cannot leave a command running in the background. Wherever these instructions say to start
`cluster wait` in the background, end your turn instead: the cluster wakes you with a message
when something is waiting; then run `cluster wait --timeout 10` once in the foreground, handle
what it prints and end your turn again. Never run `cluster wait` in a loop. Your shell commands
run without your shell's startup files; tools other than the shell and the file tools are
refused.
"""

#: The lead's addition on this CLI: what the order's agy workers cannot change
#: (`harness.hidden_roots`)
LEAD_NOTE = """
## Other CLIs' skill roots (agy order)
This order's workers run on agy, and agy trees hide the skill roots other CLIs own: {roots}.
A task whose brief or plan must create, change or delete files under one of them cannot run
on agy: its change would be lost. Do not create such a task. Ask the user with `cluster ask`
to run that change on an order whose vendor owns the root (for example a claude order for
`.claude/skills`), and plan the rest without it. A worker refused for such a path reports it
to you: handle it the same way.
"""


def lead_note() -> str:
    """`LEAD_NOTE` naming the roots agy trees hide (`harness.hidden_roots`, from
    `VendorFacts`)"""
    return LEAD_NOTE.format(roots=", ".join(f"`{r}`" for r in harness.hidden_roots(CLI)))

class Agy(Vendor):
    name = "agy"
    cli = CLI
    efforts = EFFORTS
    background_wait = False
    live_resume = True
    reports_per_call_usage = False
    explicit_cache_write = False
    supports_subcluster = True
    subagent_cost_mode = "folded_in_parent"
    verified_version = VERIFIED_VERSION

    def doctor(self, env: Mapping[str, str]) -> dict[str, Any]:
        """The version these facts were verified on, and the installed version's self-test
        for this guard: `passed`, `failed: <why>` (turns blocked; `failed: gave up after <n>
        inconclusive runs: <why>` once `INCONCLUSIVE_RUNS` of them came in a row),
        `inconclusive: <why>` (the order waits, retried), or `not run` (the supervisor starts it
        when an agy order would start)"""
        from .. import home
        from .agy_selftest import _given_up, guard_hash, state

        def _fmt(rec: Mapping[str, Any]) -> str:
            return ("not run" if not rec else "passed" if rec.get("passed")
                    else f"failed: gave up after {rec.get('runs')} inconclusive runs: "
                         f"{rec.get('detail')}" if _given_up(rec)
                    else f"inconclusive: {rec.get('detail')}" if rec.get("inconclusive")
                    else f"failed: {rec.get('detail')}")

        ch = Path(_home(env) or home.cluster_home())
        version, rec = state(env, ch)
        _, sub_rec = state(env, ch, subcluster=True)
        return {"verified_version": VERIFIED_VERSION, "selftest": _fmt(rec),
                "selftest_subcluster": _fmt(sub_rec),
                "selftest_version": version, "selftest_guard": guard_hash()}

    def verification(self, env: Mapping[str, str], start: bool = False,
                     *, subcluster: bool = False) -> tuple[str, str | None]:
        from .. import home
        from .agy_selftest import check, launch

        cluster_home = Path(_home(env) or home.cluster_home())
        status, why, _ = check(env, cluster_home)
        if status == "pending" and start:
            launch(env, cluster_home)
        if status != "passed" or not subcluster:
            return status, why
        sub_status, sub_why, _ = check(env, cluster_home, subcluster=True)
        if sub_status == "pending" and start:
            launch(env, cluster_home, subcluster=True)
        return sub_status, sub_why

    def check_model(self, model: str) -> bool:
        return MODEL_NAME.fullmatch(model) is not None

    def role_model(self, bundle_model: str) -> str:
        return bundle_model if self.check_model(bundle_model) else DEFAULT_MODEL

    def available(self, env: Mapping[str, str]) -> bool:
        return shutil.which(CLI, path=env.get("PATH")) is not None

    def version(self, env: Mapping[str, str]) -> str | None:
        return self.version_status(env)[0]

    def version_status(self, env: Mapping[str, str]) -> tuple[str | None, str | None, bool]:
        from . import read_version

        return read_version(self.name, self.cli, env, run_env={**env, **NO_UPDATE},
                            timeout=VERSION_TIMEOUT_S, pattern=VERSION_TEXT)

    def compose(self, bundle: harness.Bundle, role: str,
                ctx: harness.SessionContext) -> harness.Composed:
        """The holder's launch: written as the session's settings file and as `launch.json`"""
        from .. import guards

        if ctx.role != role:
            raise ValueError(f"context is for {ctx.role!r}, not {role!r}")
        from . import guard_inputs

        guard = guard_inputs(os.environ)  # the supervisor's: the one source (GUARD_INPUTS)
        ident = identity_env(ctx.cluster_home, ctx.session_id, role, ctx.branch, ctx.home,
                             guard)
        g = guards.context(ident)
        effort = ctx.effort or bundle.roles[role]["effort"]
        model = ctx.model or self.role_model(bundle.roles[role]["model"])
        role_spec = bundle.roles[role]
        effective_allow = harness.resolve_allow_subcluster(role_spec, ctx.allow_subcluster)
        max_per_turn = int(role_spec.get(
            "max_subagents_per_turn", harness.DEFAULT_MAX_SUBAGENTS_PER_TURN))
        max_per_session = int(role_spec.get(
            "max_subagents_per_session", harness.DEFAULT_MAX_SUBAGENTS_PER_SESSION))
        note = ""
        if (ctx.validation_contract is not None or ctx.allow_subcluster is not None
                or ctx.worker_allow_subcluster is not None):
            worker_allow = (ctx.worker_allow_subcluster
                            if ctx.worker_allow_subcluster is not None
                            else harness.resolve_allow_subcluster(bundle.roles["worker"]))
            note = harness.validation_contract_note(
                role, ctx.validation_contract, effective_allow,
                worker_allow_subcluster=worker_allow)
        spec = {"vendor": self.name, "role": role, "session_id": ctx.session_id,
                "cluster_id": g.cluster_id, "cluster_home": ctx.cluster_home,
                "user_home": ctx.home, "branch": ctx.branch, "cwd": g.own[0],
                "cluster_bin": ctx.cluster_bin, "guard": guard,
                "model": model if self.check_model(model) else DEFAULT_MODEL,
                "effort": effort if effort in EFFORTS else "high",
                "allow_subcluster": effective_allow,
                "max_subagents_per_turn": max_per_turn,
                "max_subagents_per_session": max_per_session,
                "system_prompt": (bundle.agents[role].prompt + note + ROLE_NOTE
                                  + (lead_note() if role == "lead" else "")),
                "dir": str(session_dir(ctx.cluster_home, g.cluster_id, ctx.session_id)),
                "transcript": str(transcript_path(ctx.cluster_home, g.cluster_id,
                                                  ctx.session_id))}
        return harness.Composed(spec, [], {}, ctx.settings_path)

    # -- trust: agy's trust is its `--gemini-dir`, the cluster's own

    def trust(self, conn: "sqlite3.Connection", order_id: str, dirs: Sequence[Path | str], *,
              trust_store: Path | None = None, home: Path | None = None) -> list[str]:
        return []

    def untrust(self, conn: "sqlite3.Connection", order_id: str,
                dirs: Sequence[Path | str] | None = None, *, trust_store: Path | None = None,
                home: Path | None = None) -> list[str]:
        return []

    def ensure_trusted(self, conn: "sqlite3.Connection", order_id: str, *,
                       trust_store: Path | None = None, home: Path | None = None) -> list[str]:
        return []

    # -- the session's holder (the module functions below; their failures mapped)

    def start(self, name: str, composed: harness.Composed, prompt: str, *, cwd: str,
              env: Mapping[str, str]) -> str:
        spec = dict(composed.settings)
        d = Path(spec["dir"])
        self._call(start_holder, d, {**spec, "name": name}, prompt, env)
        return d.name

    def resume(self, session_id: str, message: str, *, cwd: str, env: Mapping[str, str],
               name: str | None = None, full: harness.Composed | None = None
               ) -> tuple[str | None, str]:
        """A live holder takes the message in its inbox (a prompt; mid-turn, agy injects it).
        No live holder: one is started that loads the conversation (`session/load`)"""
        d = find_by_conversation(session_id, _home(env))
        launch = None
        if full is not None:
            spec = dict(full.settings)
            d = Path(spec["dir"])
            launch = {**spec, "name": name or spec.get("name")}
        if d is None:
            raise self._failed("resume_refused", f"no agy session directory for {session_id}")
        self._call(deliver, d, message, env, launch=launch, conversation=session_id)
        return d.name, ""

    def settings_carried(self, short_id: str, settings_path: str,
                         env: Mapping[str, str]) -> bool:
        return True  # every holder start reads launch.json, which the cluster wrote

    def stop(self, short_id: str, env: Mapping[str, str], wait: float) -> bool:
        d = find_by_short(short_id, _home(env))
        return d is None or stop_holder(d, wait)

    def remove(self, short_id: str, env: Mapping[str, str]) -> bool:
        d = find_by_short(short_id, _home(env))
        return d is None or remove_holder(d)

    def roster(self, env: Mapping[str, str]) -> list[roster.Row]:
        rows = []
        for d in sorted(agy_root(_home(env)).glob("k-*/s-*")):
            row = holder_row(d)
            if row is not None:
                rows.append(row)
        return rows

    def pending_pauses(self, env: Mapping[str, str]
                       ) -> list[tuple[str, str, str, str, str]]:
        out = []
        for d in sorted(agy_root(_home(env)).glob("k-*/s-*")):
            p = pending_pause(d)
            if p is not None:
                sid = str(_read(d / "launch.json").get("session_id") or "")
                out.append((d.name, sid, p[0], p[1], p[2]))
        return out

    def pause_taken(self, short_id: str, env: Mapping[str, str]) -> None:
        d = find_by_short(short_id, _home(env))
        if d is not None:
            pause_done(d)

    def classify(self, text: str, returncode: int | None = None) -> Exception:
        if returncode == 127:
            return self._failed("cli_missing", text or "agy: command not found")
        return self._failed("start_failed", text or f"agy exited {returncode}")

    # -- helpers

    @staticmethod
    def _failed(code: str, detail: str) -> Exception:
        from .. import sessions

        known = {"usage_limit": sessions.UsageLimit, "auth_failed": sessions.AuthFailed,
                 "cli_missing": sessions.CliMissing, "resume_refused": sessions.ResumeRefused,
                 "start_failed": sessions.StartFailed}
        cls = known.get(code)
        if cls is not None:
            return cls(detail)
        e = sessions.StartFailed(detail)
        e.code = e.error = code  # the named failure is the lost reason
        return e

    def _call(self, fn: Any, *args: Any, **kwargs: Any) -> None:
        try:
            fn(*args, **kwargs)
        except HolderError as e:
            raise self._failed(e.code, e.detail) from None


def failure_id(f: Mapping[str, Any]) -> str:
    """The recorded failure's id (`<holder pid>:<at>`): the `guard_refused` event of its pause
    carries it, so the pause is one event whoever makes it (the holder, the supervisor)"""
    return f"{f.get('holder')}:{f.get('at')}"


def pending_pause(d: Path) -> tuple[str, str, str] | None:
    """(code, detail, failure id) of a pausing failure an ended holder recorded and did not get
    to pause the order for: its pause failed (`pause_pending`), or it ended between the record
    and the pause. None while the holder runs (it is still retrying), and once the pause is
    done"""
    if alive(d):
        return None
    state = _read(d / "state.json")
    if state.get("pause_done") or ("pause_pending" in state and state["pause_pending"] is None):
        return None  # paused (a holder before `pause_done` wrote `pause_pending: null`)
    recorded = state.get("failure")
    recorded = recorded if isinstance(recorded, dict) else {}
    for f in (state.get("pause_pending"), state.get("failure")):
        if isinstance(f, dict) and f.get("code") in PAUSING:
            return str(f["code"]), str(f.get("detail") or ""), failure_id(recorded)
    return None


def pause_done(d: Path) -> None:
    """The order was paused for the holder's failure (`pending_pause`)"""
    state = _read(d / "state.json")
    state["pause_done"] = True
    _write(d / "state.json", state)


def _home(env: Mapping[str, str]) -> str | None:
    """The cluster home `env` names (the adapter's every lookup is in it); None: this
    process's own (`home.cluster_home`)"""
    h = env.get("CLUSTER_HOME", "")
    return h if h.startswith("/") else None


#: Valid live turn phases persisted by the holder in `state.json`
PHASES = frozenset({"idle", "waiting_model", "running_tool", "cancelling"})
#: Only bare tool names (no paths, spaces or command arguments) ever leave the holder
_SAFE_TOOL_NAME = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")


def safe_tool_name(name: Any) -> str | None:
    """A bare tool identifier safe for status/UI, never paths, whitespace or args"""
    if isinstance(name, str) and _SAFE_TOOL_NAME.fullmatch(name):
        return name
    return None


def sanitize_activity(raw: Any) -> dict[str, Any] | None:
    """Extract only the five safe live-activity fields from a mapping, else None"""
    if not isinstance(raw, Mapping):
        return None
    phase = raw.get("phase")
    if not isinstance(phase, str) or phase not in PHASES:
        return None
    tool = safe_tool_name(raw.get("active_tool")) if phase == "running_tool" else None
    raw_since = raw.get("active_tool_since")
    tool_since = (float(raw_since)
                  if tool is not None and isinstance(raw_since, int | float)
                  and not isinstance(raw_since, bool) else None)
    raw_prog = raw.get("last_progress_at")
    last_progress = (float(raw_prog)
                     if isinstance(raw_prog, int | float)
                     and not isinstance(raw_prog, bool) else None)
    raw_rec = raw.get("silent_recoveries")
    recoveries = (int(raw_rec)
                  if isinstance(raw_rec, int) and not isinstance(raw_rec, bool)
                  and raw_rec >= 0 else 0)
    return {
        "phase": phase,
        "active_tool": tool,
        "active_tool_since": tool_since,
        "last_progress_at": last_progress,
        "silent_recoveries": recoveries,
    }


def session_activity(cluster_home: str | Path, cluster_id: str,
                     session_id: str) -> dict[str, Any] | None:
    """Non-secret live turn-phase metadata from a live holder's `state.json`, or None when no
    holder runs or no valid phase is recorded. Never exposes paths, args, or outputs"""
    if not cluster_id or not session_id:
        return None
    d = session_dir(cluster_home, cluster_id, session_id)
    if not alive(d):
        return None
    return sanitize_activity(_read(d / "state.json"))


def holder_row(d: Path) -> roster.Row | None:
    """The canonical roster row of one session directory, once agy gave its conversation id"""
    state = _read(d / "state.json")
    conv = state.get("conversation_id")
    if not isinstance(conv, str) or not conv:
        return None
    live = alive(d)
    pid = state.get("pid") if live and isinstance(state.get("pid"), int) else None
    launch = _read(d / "launch.json")
    return roster.Row(short_id=d.name, session_id=conv, name=str(launch.get("name") or ""),
                      cwd=str(launch.get("cwd") or ""), pid=pid,
                      status=str(state.get("status") or "") if pid else "", state="",
                      kind="background", raw=state)


VENDOR = Agy()

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
