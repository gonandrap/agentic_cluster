"""A fake `claude` CLI for tests: background sessions as CLI 2.1.337 shows them.

The executable `tests/fakes/claude` runs `main()`; tests drive sessions through `FakeClaude`.
State lives in the directory named by FAKE_CLAUDE_STATE; the Claude config directory is
CLAUDE_CONFIG_DIR, as with the real CLI:

    $FAKE_CLAUDE_STATE/sessions.json   the roster; keys starting "_" are the fake's own
    $FAKE_CLAUDE_STATE/config.json     per-test switches: {"resume": "normal" | "fork",
                                       "crash_restart_s": <seconds> | null,
                                       "start_error": <stderr text> | null,
                                       "removed_resume": "same" | "fork"}
    $FAKE_CLAUDE_STATE/calls.jsonl     every invocation: argv and cwd
    $CLAUDE_CONFIG_DIR/.claude.json    trust: projects[<dir>].hasTrustDialogAccepted
    $CLAUDE_CONFIG_DIR/jobs/<short>/state.json            {"respawnFlags": [...]}
    $CLAUDE_CONFIG_DIR/projects/<cwd, dashed>/<id>.jsonl  transcripts

Roster rows as the real `agents --json --all` prints them (checked against 2.1.337): a row
without a process has NO `pid` and NO `status` key; `state` is one of working, blocked, done,
stopped, failed. A session's process is a `sleep` holder, so its pid is real: `stop` kills it
and `crash()` kills it without the CLI knowing. A session does nothing by itself; a test
scripts every turn.

Step 6 (`docs/probes/2026-12-04-step6-real-cli.md`) behaviours modelled here:
- `--agent` naming a definition found nowhere starts anyway with the default prompt; the hook
  payloads then carry no `agent_type` (with a definition they carry `agent_type: <name>`).
- A crashed (killed) session is restarted by the CLI itself, same id, `crash_restart_s` after the
  kill (default 16, as measured; null: never), with the "Continue from where you left off" user
  message; a `stop` before then cancels the restart. The restart happens lazily, at the first
  roster access past the delay.
- Trust of a linked worktree is its main checkout's: it needs no entry of its own.
- `removed_resume`: a resume of a session no longer in the roster continues it under its own
  id ("same", the default, as the probes saw for Jarvis OS) or starts a copy ("fork"), so both
  outcomes of the spec's guard 1 can be tested.
- `start_error`: a start (`--bg` without `--resume`) prints that text on stderr and exits 1, for
  start failures the probes could not provoke (usage limit, authentication).
"""

import contextlib
import ctypes
import errno
import fcntl
import functools
import json
import os
import re
import signal
import struct
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

STATE_ENV = "FAKE_CLAUDE_STATE"
VERSION = "2.1.337 (Claude Code, fake)"

VALUE_FLAGS = {"-n", "--name", "--agent", "--agents", "--settings", "--setting-sources",
               "--permission-mode", "--model", "--effort", "--autocompact", "--add-dir",
               "--debug-file", "-r", "--resume"}
BOOL_FLAGS = {"--bg", "--background", "--no-chrome"}
PERMISSION_MODES = {"acceptEdits", "auto", "bypassPermissions", "manual", "dontAsk", "plan"}
EFFORTS = {"low", "medium", "high", "xhigh", "max"}
SETTING_SOURCES = {"user", "project", "local"}
#: `claude --help`: "--autocompact <auto|tokens>  ... (auto, or at least 100k tokens)"
MIN_AUTOCOMPACT = 100_000
#: Step 6: the CLI restarted a killed `--bg` session about 16 s after the kill
CRASH_RESTART_S = 16.0
RESTART_MESSAGE = ("Continue from where you left off. Note: this session was automatically "
                   "restarted after its process exited unexpectedly; the user has not sent a new "
                   "message since the restart. Re-verify anything time-sensitive (branch state, "
                   "running processes, prior partial work) before continuing.")
#: States a stop leaves as they are; a stop of anything else reads `stopped`. Inferred: the
#: probe saw `done` after stopping finished sessions; the real roster also holds `stopped` rows.
SETTLED_STATES = {"done", "failed", "stopped"}


class CliError(Exception):
    """What the real CLI prints on stderr before exiting 1"""


# -- state


def _now() -> str:
    t = time.time()
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t)) + f".{int(t % 1 * 1000):03d}Z"


def _read_json(path: Path, default):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def _write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=1))
    tmp.replace(path)


_CTL_KERN = 1
_KERN_PROC = 14
_KERN_PROC_PID = 1
_DARWIN_SZOMB = 5
_DARWIN_KINFO_MIN = 44  # extern_proc through p_stat (36) and p_pid (40..43) on LP64 Darwin
_DARWIN_BUF_SIZE = 1024  # sizeof(struct kinfo_proc) is 648 on 64-bit Darwin


@functools.cache
def _darwin_sysctl():
    libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
    fn = libc.sysctl
    fn.argtypes = [ctypes.POINTER(ctypes.c_int), ctypes.c_uint, ctypes.c_void_p,
                   ctypes.POINTER(ctypes.c_size_t), ctypes.c_void_p, ctypes.c_size_t]
    fn.restype = ctypes.c_int
    return fn


def _darwin_alive(pid: int) -> bool:
    """Process `pid` on Darwin (after `kill(pid, 0)` found it): not `SZOMB` (`p_stat`)"""
    if ctypes.sizeof(ctypes.c_void_p) != 8:
        return True
    mib = (ctypes.c_int * 4)(_CTL_KERN, _KERN_PROC, _KERN_PROC_PID, pid)
    buf = ctypes.create_string_buffer(_DARWIN_BUF_SIZE)
    size = ctypes.c_size_t(_DARWIN_BUF_SIZE)
    ctypes.set_errno(0)
    if _darwin_sysctl()(mib, 4, buf, ctypes.byref(size), None, 0) != 0:
        return ctypes.get_errno() != errno.ESRCH
    if size.value == 0:
        return False
    if size.value < _DARWIN_KINFO_MIN or struct.unpack_from("@i", buf.raw, 40)[0] != pid:
        return True
    return buf.raw[36] != _DARWIN_SZOMB


def _proc_stat_alive(stat: str) -> bool:
    """Whether `/proc/<pid>/stat` text names a live, non-zombie process"""
    rest = stat.rsplit(")", 1)
    fields = rest[1].split() if len(rest) == 2 else []
    return bool(fields) and fields[0] != "Z"


def _alive(pid: object, *, proc: Path = Path("/proc")) -> bool:
    if not isinstance(pid, int) or isinstance(pid, bool) or not (0 < pid <= 0x7FFFFFFF):
        return False
    eperm = False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        eperm = True
    except OSError:
        return False
    if sys.platform == "darwin" and proc == Path("/proc"):
        return _darwin_alive(pid)
    try:
        stat = (proc / str(pid) / "stat").read_text()
    except PermissionError:
        return True
    except OSError:
        return eperm if (proc / "self" / "stat").exists() else True
    return _proc_stat_alive(stat)


def _no_process(row: dict) -> None:
    row.pop("pid", None)
    row.pop("status", None)


class State:
    def __init__(self, state_dir: Path, config_dir: Path):
        self.dir = Path(state_dir)
        self.config_dir = Path(config_dir)

    @classmethod
    def from_env(cls) -> "State":
        state = os.environ.get(STATE_ENV)
        if not state:
            raise CliError(f"fake claude: {STATE_ENV} is not set")
        config = os.environ.get("CLAUDE_CONFIG_DIR") or str(Path(state) / "config")
        return cls(Path(state), Path(config))

    @contextlib.contextmanager
    def sessions(self):
        """The roster under the fake's lock, saved on exit; dead processes drop their pid"""
        self.dir.mkdir(parents=True, exist_ok=True)
        with open(self.dir / "sessions.lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            rows = _read_json(self.dir / "sessions.json", [])
            delay = self.config().get("crash_restart_s", CRASH_RESTART_S)
            for row in rows:
                if "pid" in row and not _alive(row["pid"]):
                    _no_process(row)
                crashed = row.get("_crashed_at")
                if (crashed is not None and delay is not None and "pid" not in row
                        and not row.get("_stopped") and time.time() >= crashed + delay):
                    _self_restart(row)
            yield rows
            _write_json(self.dir / "sessions.json", rows)

    def config(self) -> dict:
        return _read_json(self.dir / "config.json", {})

    def log_call(self, argv: list[str]) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        with open(self.dir / "calls.jsonl", "a") as f:
            f.write(json.dumps({"argv": argv, "cwd": os.getcwd()}) + "\n")

    def trusted(self, path: str) -> bool:
        """The directory's own entry, or for a `git worktree add` tree its main checkout's
        (step 6: a worktree of a trusted clone needs no entry of its own)"""
        projects = _read_json(self.config_dir / ".claude.json", {}).get("projects", {})
        keys = [os.path.realpath(path)]
        main = _main_checkout(path)
        if main is not None:
            keys.append(main)
        return any(projects.get(k, {}).get("hasTrustDialogAccepted") for k in keys)

    def job_state(self, short: str) -> Path:
        return self.config_dir / "jobs" / short / "state.json"

    def transcript(self, session_id: str, cwd: str) -> Path:
        return self.config_dir / "projects" / re.sub(r"[^A-Za-z0-9]", "-", cwd) / (
            session_id + ".jsonl")


def _main_checkout(path: str) -> str | None:
    """For a linked worktree (`.git` is a file `gitdir: <main>/.git/worktrees/<n>`), the main
    checkout's real path"""
    for d in (Path(path).resolve(), *Path(path).resolve().parents):
        dotgit = d / ".git"
        if dotgit.is_file():
            text = dotgit.read_text().strip()
            if text.startswith("gitdir:"):
                gitdir = Path(text[len("gitdir:"):].strip())
                if gitdir.parent.name == "worktrees":
                    return os.path.realpath(gitdir.parent.parent.parent)
            return None
        if dotgit.exists():
            return None
    return None


def find(rows: list[dict], key: str) -> dict | None:
    """A roster row by short id, full session id or name"""
    return next((r for r in rows if key in (r["id"], r["sessionId"], r.get("name"))), None)


def get(rows: list[dict], key: str) -> dict:
    row = find(rows, key)
    if row is None:
        raise KeyError(key)
    return row


def public(row: dict) -> dict:
    return {k: v for k, v in row.items() if not k.startswith("_")}


def _holder() -> int:
    """The session's process: something with a real pid, gone when stopped"""
    return subprocess.Popen(["sleep", "600"], stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            start_new_session=True).pid


def _kill(pid) -> None:
    if isinstance(pid, int):
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGKILL)
        deadline = time.monotonic() + 5
        while _alive(pid) and time.monotonic() < deadline:
            time.sleep(0.01)


def _append(path: Path, session_id: str, cwd: str, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as f:
        for row in rows:
            f.write(json.dumps({"timestamp": _now(), "sessionId": session_id, "cwd": cwd,
                                **row}) + "\n")


def _user(text: str) -> dict:
    return {"type": "user", "message": {"role": "user", "content": text}}


# -- settings, as a session started with these flags in this cwd sees them


def _flag(flags: list[str], name: str) -> str | None:
    return next((b for a, b in zip(flags, flags[1:], strict=False) if a == name), None)


def _load_json_arg(value: str):
    try:
        return json.loads(value if value.lstrip().startswith("{") else Path(value).read_text())
    except (OSError, ValueError):
        return None


def _sources(flags: list[str]) -> set[str]:
    given = _flag(flags, "--setting-sources")
    return set(given.split(",")) if given is not None else set(SETTING_SOURCES)


def settings_layers(flags: list[str], cwd: str) -> list[dict]:
    """Project, then local, then the `--settings` file: the layers that carry hooks and env
    (user settings are not modelled)"""
    layers = []
    files = {"project": "settings.json", "local": "settings.local.json"}
    for source in ("project", "local"):
        if source in _sources(flags):
            layers.append(_read_json(Path(cwd) / ".claude" / files[source], {}))
    layers.append(_load_json_arg(_flag(flags, "--settings") or "{}") or {})
    return layers


def _agent_defined(name: str, flags: list[str], cwd: str, config_dir: Path) -> bool:
    inline = _load_json_arg(_flag(flags, "--agents") or "{}") or {}
    if name in inline:
        return True
    sources = _sources(flags)
    return (("project" in sources and (Path(cwd) / ".claude" / "agents" / f"{name}.md").exists())
            or ("user" in sources and (config_dir / "agents" / f"{name}.md").exists()))


# -- the CLI


def parse_bg(args: list[str]) -> tuple[list[str], dict[str, str], str]:
    """`--bg` argv to (flags as passed, without --bg and --resume; options; prompt)"""
    flags: list[str] = []
    opts: dict[str, str] = {}
    prompt: str | None = None
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--":
            prompt = " ".join(args[i + 1:])
            break
        if a in BOOL_FLAGS:
            opts[a] = "1"
            if a == "--no-chrome":
                flags.append(a)
        elif a in VALUE_FLAGS:
            if i + 1 >= len(args):
                raise CliError(f"error: option '{a}' argument missing")
            opts[a], i = args[i + 1], i + 1
            if a not in ("-r", "--resume"):
                flags += [a, args[i]]
        elif a.startswith("-"):
            raise CliError(f"error: unknown option '{a}'")
        else:
            prompt = a
        i += 1
    if prompt is None:
        raise CliError("error: --bg needs a prompt")
    _validate(opts)
    return flags, opts, prompt


def _validate(opts: dict[str, str]) -> None:
    mode = opts.get("--permission-mode")
    if mode is not None and mode not in PERMISSION_MODES:
        raise CliError(f"error: option '--permission-mode <mode>' argument '{mode}' is invalid")
    effort = opts.get("--effort")
    if effort is not None and effort not in EFFORTS:
        raise CliError(f"error: invalid effort level '{effort}'")
    sources = opts.get("--setting-sources")
    if sources is not None and not set(sources.split(",")) <= SETTING_SOURCES:
        raise CliError(f"error: invalid setting sources '{sources}'")
    window = opts.get("--autocompact")
    if window is not None and window != "auto" and (
            not window.isdigit() or int(window) < MIN_AUTOCOMPACT):
        raise CliError(f"error: --autocompact must be auto or at least 100k tokens: {window}")
    for flag in ("--settings", "--agents"):
        value = opts.get(flag)
        if value is not None and _load_json_arg(value) is None:
            raise CliError(f"error: {flag}: not JSON and not a readable JSON file: {value}")


def _in_git(path: str) -> bool:
    p = Path(path).resolve()
    return any((d / ".git").exists() for d in (p, *p.parents))


def _check_start(state: State, cwd: str, flags: list[str]) -> None:
    """Trust only. A missing agent definition is not an error (step 6): the session starts
    with the default system prompt and its hook payloads carry no `agent_type`"""
    if _in_git(cwd) and not state.trusted(cwd):
        raise CliError(f"Workspace not trusted. Run `claude` in {cwd} once and accept the "
                       "trust prompt, then retry.")


def _agent_type(state: State, flags: list[str], cwd: str) -> str | None:
    """The agent the session runs as: `--agent` when its definition is found, else None"""
    agent = _flag(flags, "--agent")
    if agent is not None and _agent_defined(agent, flags, cwd, state.config_dir):
        return agent
    return None


def _save_flags(state: State, short: str, flags: list[str]) -> None:
    """As the real CLI saves them: not in the order given (`--model` goes last)"""
    model = _flag(flags, "--model")
    if model is not None:
        i = flags.index("--model")
        flags = flags[:i] + flags[i + 2:] + ["--model", model]
    path = state.job_state(short)
    data = _read_json(path, {})
    data["respawnFlags"] = flags
    _write_json(path, data)


def _saved(state: State, short: str) -> list[str]:
    return _read_json(state.job_state(short), {}).get("respawnFlags", [])


def _new_row(state: State, sid: str, cwd: str, name: str, flags: list[str]) -> dict:
    return {"id": sid[:8], "sessionId": sid, "cwd": cwd, "kind": "background",
            "name": name, "pid": _holder(), "status": "busy", "state": "working",
            "startedAt": int(time.time() * 1000), "_flags": flags, "_stopped": False,
            "_env": dict(os.environ), "_transcript": str(state.transcript(sid, cwd)),
            "_agent": _agent_type(state, flags, cwd), "_crashed_at": None}


def _self_restart(row: dict) -> None:
    """The CLI's own restart of a crashed session: same id, a new process, and the interrupted
    turn continued (step 6)"""
    row.update(pid=_holder(), status="busy", state="working", _crashed_at=None)
    _append(Path(row["_transcript"]), row["sessionId"], row["cwd"], [_user(RESTART_MESSAGE)])


def _backgrounded(row: dict) -> str:
    return (f"backgrounded · {row['id']} · {row['name']}\n"
            f"  claude stop {row['id']}      stop this session")


def spawn(state: State, args: list[str]) -> str:
    flags, opts, prompt = parse_bg(args)
    cwd = os.getcwd()
    _check_start(state, cwd, flags)
    start_error = state.config().get("start_error")
    if start_error:
        raise CliError(start_error)
    sid = str(uuid.uuid4())
    row = _new_row(state, sid, cwd, opts.get("-n") or opts.get("--name") or "", flags)
    with state.sessions() as rows:
        rows.append(row)
    _save_flags(state, row["id"], flags)
    _append(Path(row["_transcript"]), sid, cwd, [_user(prompt)])
    return _backgrounded(row)


def resume(state: State, args: list[str]) -> tuple[str, str]:
    """`--bg --resume <id> [flags] -- <prompt>`; returns (stdout, stderr note)"""
    flags, opts, prompt = parse_bg(args)
    target = opts.get("--resume") or opts.get("-r")
    if not target:
        raise CliError("error: --resume needs a session id")
    cwd = os.getcwd()
    bare = not flags
    forced_fork = state.config().get("resume") == "fork"
    with state.sessions() as rows:
        orig = find(rows, target)
        _check_start(state, cwd, flags if orig is None or not bare else _saved(state,
                                                                             orig["id"]))
        if orig is None:
            return _revive_removed(state, rows, target, cwd, flags, prompt)
        held = "pid" in orig or not orig["_stopped"]
        if forced_fork or held or not bare:
            return _fork(state, rows, orig, flags, prompt)
        saved = _saved(state, orig["id"])
        orig.update(pid=_holder(), status="busy", state="working", _stopped=False,
                    _flags=saved, _env=dict(os.environ), _crashed_at=None,
                    _agent=_agent_type(state, saved, orig["cwd"]))
        row = dict(orig)
    _append(Path(row["_transcript"]), row["sessionId"], row["cwd"], [_user(prompt)])
    names = ", ".join(f for f in saved if f.startswith("-"))
    return _backgrounded(row), f"note: woke session {row['id']} with its saved options ({names})."


def _revive_removed(state, rows, target, cwd, flags, prompt) -> tuple[str, str]:
    """No background agent holds it: the conversation continues under the same id, with the
    flags given now, if its transcript exists"""
    hits = list((state.config_dir / "projects").glob(f"*/{target}*.jsonl"))
    if not hits:
        raise CliError(f"No conversation found with session ID: {target}")
    sid = hits[0].stem
    name = _flag(flags, "-n") or _flag(flags, "--name") or ""
    if state.config().get("removed_resume") == "fork":
        copy = str(uuid.uuid4())
        row = _new_row(state, copy, cwd, name, flags)
        Path(row["_transcript"]).parent.mkdir(parents=True, exist_ok=True)
        Path(row["_transcript"]).write_text(hits[0].read_text())
        rows.append(row)
        _save_flags(state, row["id"], flags)
        _append(Path(row["_transcript"]), copy, cwd, [_user(prompt)])
        return _backgrounded(row), f"note: started a copy as {row['id']}"
    row = _new_row(state, sid, cwd, name, flags)
    row["_transcript"] = str(hits[0])
    rows.append(row)
    _save_flags(state, row["id"], flags)
    _append(hits[0], sid, cwd, [_user(prompt)])
    return _backgrounded(row), ""


def _fork(state, rows, orig, flags, prompt) -> tuple[str, str]:
    """A copy of the conversation under a new id: what the guards exist to prevent"""
    sid = str(uuid.uuid4())
    row = _new_row(state, sid, orig["cwd"], orig.get("name", ""),
                   flags or _saved(state, orig["id"]))
    rows.append(row)
    _save_flags(state, row["id"], row["_flags"])
    path = Path(row["_transcript"])
    path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        path.write_text(Path(orig["_transcript"]).read_text())
    _append(path, sid, row["cwd"], [_user(prompt)])
    if "pid" in orig:
        why = f"session {orig['id']} is already running in the background"
    elif not orig["_stopped"]:
        why = f"session {orig['id']} is still held by the background service"
    else:
        why = (f"background session {orig['id']} keeps its own saved options, so the flags "
               "you passed")
    return _backgrounded(row), f"note: {why}; started a copy as {row['id']}"


def stop(state: State, key: str) -> str:
    with state.sessions() as rows:
        row = find(rows, key)
        if row is None:
            raise CliError(f"No background session {key}")
        _kill(row.get("pid"))
        _no_process(row)
        row["_stopped"] = True
        row["_crashed_at"] = None  # a stop cancels the CLI's own restart (step 6)
        if row["state"] not in SETTLED_STATES:
            row["state"] = "stopped"
    return f"stopped {row['id']}"


def remove(state: State, key: str) -> str:
    with state.sessions() as rows:
        row = find(rows, key)
        if row is None:
            raise CliError(f"No background session {key}")
        _kill(row.get("pid"))
        rows.remove(row)
    job = state.job_state(row["id"])
    job.unlink(missing_ok=True)
    with contextlib.suppress(OSError):
        job.parent.rmdir()
    return f"removed {row['id']}"


def _under(path: str, root: str) -> bool:
    root = root.rstrip("/") or "/"
    return path == root or path.startswith(root if root == "/" else root + "/")


def agents(state: State, args: list[str]) -> str:
    if "--json" not in args:
        raise CliError("fake claude: only `agents --json` is modelled")
    cwd = args[args.index("--cwd") + 1] if "--cwd" in args else None
    with state.sessions() as rows:
        out = [public(r) for r in rows
               if ("--all" in args or "pid" in r) and (cwd is None or _under(r["cwd"], cwd))]
    return json.dumps(out)


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    try:
        if args == ["--version"]:
            print(VERSION)
            return 0
        state = State.from_env()
        state.log_call(args)
        note = ""
        if args[:1] == ["agents"]:
            out = agents(state, args[1:])
        elif args[:1] == ["stop"] and len(args) == 2:
            out = stop(state, args[1])
        elif args[:1] == ["rm"] and len(args) == 2:
            out = remove(state, args[1])
        elif "--bg" in args or "--background" in args:
            options = args[:args.index("--")] if "--" in args else args
            if "--resume" in options or "-r" in options:
                out, note = resume(state, args)
            else:
                out = spawn(state, args)
        else:
            raise CliError(f"fake claude: not modelled: {' '.join(args)[:200]}")
    except CliError as e:
        print(str(e), file=sys.stderr)
        return 1
    if note:
        print(note, file=sys.stderr)
    print(out)
    return 0


# -- the test's side: scripting what a session does


@dataclass
class HookRun:
    event: str
    command: str
    returncode: int
    stdout: str
    stderr: str


@dataclass
class ToolCall:
    name: str
    tool_input: dict
    blocked: bool
    reason: str = ""
    hooks: list[HookRun] = field(default_factory=list)


def bash_result(stdout: str = "", stderr: str = "") -> dict:
    """Bash's `tool_response` / transcript `toolUseResult`, shaped as the real one"""
    return {"stdout": stdout, "stderr": stderr, "interrupted": False, "isImage": False,
            "noOutputExpected": False}


class FakeClaude:
    """The fake's state, plus what a test makes a session do"""

    def __init__(self, state_dir: Path, config_dir: Path):
        self.state = State(state_dir, config_dir)

    # setup and inspection

    def trust(self, path: Path | str) -> None:
        cfg = self.state.config_dir / ".claude.json"
        data = _read_json(cfg, {})
        data.setdefault("projects", {}).setdefault(os.path.realpath(path), {})[
            "hasTrustDialogAccepted"] = True
        _write_json(cfg, data)

    def set_resume(self, mode: str) -> None:
        """"normal": the modelled rules; "fork": every resume starts a copy"""
        self.configure(resume=mode)

    def configure(self, **switches) -> None:
        """Set config switches (`resume`, `crash_restart_s`, `start_error`,
        `removed_resume`)"""
        _write_json(self.state.dir / "config.json", {**self.state.config(), **switches})

    def add_interactive(self, cwd: Path | str, name: str = "") -> str:
        """A terminal session in the roster. `kind: "interactive"` is assumed: only
        background rows were on the real roster when this was checked"""
        sid = str(uuid.uuid4())
        row = _new_row(self.state, sid, str(cwd), name, [])
        row.update(kind="interactive", status="idle")
        with self.state.sessions() as rows:
            rows.append(row)
        return row["id"]

    def set_state(self, key: str, state: str, status: str | None = None) -> None:
        """Script a roster state the fake does not reach by itself (`blocked`, `failed`)"""
        with self.state.sessions() as rows:
            row = get(rows, key)
            row["state"] = state
            if status is not None and "pid" in row:
                row["status"] = status

    def rows(self) -> list[dict]:
        with self.state.sessions() as rows:
            return [public(r) for r in rows]

    def row(self, key: str) -> dict:
        with self.state.sessions() as rows:
            return dict(get(rows, key))

    def calls(self) -> list[dict]:
        path = self.state.dir / "calls.jsonl"
        return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []

    def job_state_path(self, short: str) -> Path:
        return self.state.job_state(short)

    def respawn_flags(self, key: str) -> list[str] | None:
        return _read_json(self.state.job_state(self.row(key)["id"]), {}).get("respawnFlags")

    def transcript(self, key: str) -> list[dict]:
        path = Path(self.row(key)["_transcript"])
        return [json.loads(x) for x in path.read_text().splitlines()]

    def kill_all(self) -> None:
        with self.state.sessions() as rows:
            for row in rows:
                _kill(row.get("pid"))

    # what a session does

    def crash(self, key: str) -> None:
        """The process dies mid-turn: the row loses its pid and keeps its state; the CLI
        restarts it `crash_restart_s` later unless it is stopped first"""
        with self.state.sessions() as rows:
            row = get(rows, key)
            _kill(row.get("pid"))
            _no_process(row)
            row["_crashed_at"] = time.time()

    def hook_payload(self, key: str, event: str = "PreToolUse") -> dict:
        """The common fields of the payload a hook of this session receives"""
        row = self.row(key)
        payload = {"session_id": row["sessionId"], "transcript_path": row["_transcript"],
                   "cwd": row["cwd"], "permission_mode": _flag(row["_flags"],
                                                              "--permission-mode") or "manual",
                   "hook_event_name": event}
        if row.get("_agent"):
            payload["agent_type"] = row["_agent"]
        return payload

    def usage(self, key: str, *, input: int = 3, output: int = 100, cache_read: int = 0,
              cache_write: int = 0, text: str = "", content: list | None = None) -> str:
        """One API call. As the real transcript: one line per content block, each repeating
        the message id and the same `usage`. Returns the message id"""
        row = self.row(key)
        blocks = content or [{"type": "text", "text": text or "..."}]
        message_id = f"msg_{uuid.uuid4().hex[:12]}"
        usage = {"input_tokens": input, "output_tokens": output,
                 "cache_read_input_tokens": cache_read, "cache_creation_input_tokens": cache_write}
        model = _flag(row["_flags"], "--model") or "claude-fake"
        stop = "tool_use" if blocks[-1].get("type") == "tool_use" else "end_turn"
        _append(Path(row["_transcript"]), row["sessionId"], row["cwd"], [
            {"type": "assistant", "message": {
                "id": message_id, "model": model, "role": "assistant", "content": [block],
                "stop_reason": stop if i == len(blocks) - 1 else None, "usage": usage}}
            for i, block in enumerate(blocks)])
        return message_id

    def tool(self, key: str, name: str, tool_input: dict, response: str | dict = "ok",
             thinking: str | None = None) -> ToolCall:
        """A tool call: PreToolUse hooks (exit 2 or a deny refuses it), then PostToolUse"""
        row = self.row(key)
        use_id = f"toolu_{uuid.uuid4().hex[:12]}"
        blocks = [{"type": "thinking", "thinking": thinking}] if thinking else []
        self.usage(key, content=[*blocks, {"type": "tool_use", "id": use_id, "name": name,
                                           "input": tool_input}])
        base = {"tool_name": name, "tool_input": tool_input, "tool_use_id": use_id}
        call = ToolCall(name, tool_input, blocked=False)
        call.hooks = self._hooks(row, "PreToolUse", base, matcher=name)
        for run in call.hooks:
            denied = _denies(run.stdout)
            if run.returncode == 2 or denied is not None:
                call.blocked, call.reason = True, denied or run.stderr.strip()
                break
        text = response.get("stdout", "") if isinstance(response, dict) else response
        line: dict = {"type": "user", "message": {"role": "user", "content": [{
            "type": "tool_result", "tool_use_id": use_id,
            "content": call.reason if call.blocked else text, "is_error": call.blocked}]}}
        if not call.blocked:
            line["toolUseResult"] = response
        _append(Path(row["_transcript"]), row["sessionId"], row["cwd"], [line])
        if not call.blocked:
            call.hooks += self._hooks(row, "PostToolUse", {**base, "tool_response": response},
                                      matcher=name)
        return call

    def bash(self, key: str, command: str, background: bool = False,
             stdout: str = "") -> ToolCall:
        tool_input: dict = {"command": command}
        if background:
            tool_input["run_in_background"] = True
            stdout = stdout or "Command running in background"
        call = self.tool(key, "Bash", tool_input, response=bash_result(stdout))
        if background and not call.blocked:
            with self.state.sessions() as rows:
                get(rows, key)["_background"] = command
        return call

    def end_turn(self, key: str, text: str = "done") -> list[HookRun]:
        """The model stops: Stop hooks run. One exiting 2 keeps the turn going (the session
        stays working; the next Stop has `stop_hook_active: true`). Otherwise idle, unless a
        background command is in flight, which keeps it `busy`/`working` (probe B)"""
        self.usage(key, text=text)
        row = self.row(key)
        runs = self._hooks(row, "Stop", {"stop_hook_active": bool(row.get("_stop_blocked"))})
        blocked = next((r for r in runs if r.returncode == 2), None)
        with self.state.sessions() as rows:
            live = get(rows, key)
            live["_stop_blocked"] = blocked is not None
            if blocked is None and not live.get("_background"):
                live.update(state="done")
                if "pid" in live:
                    live["status"] = "idle"
        if blocked is not None:
            _append(Path(row["_transcript"]), row["sessionId"], row["cwd"],
                    [_user(f"Stop hook feedback:\n{blocked.stderr.strip()}")])
        else:
            _append(Path(row["_transcript"]), row["sessionId"], row["cwd"],
                    [{"type": "system", "subtype": "turn_duration", "durationMs": 1000}])
        return runs

    def fail_turn(self, key: str, status: int = 500, roster_state: str = "failed"
                  ) -> list[HookRun]:
        """The turn ends on an API error: the synthetic assistant line the real transcript
        writes, then StopFailure hooks. `roster_state` is a switch: which state the real
        roster shows after an API error was not established (`failed` exists on it)"""
        row = self.row(key)
        error = f"API Error: {status}"
        _append(Path(row["_transcript"]), row["sessionId"], row["cwd"], [{
            "type": "assistant", "isApiErrorMessage": True, "apiErrorStatus": status,
            "error": "server_error", "message": {
                "id": f"msg_{uuid.uuid4().hex[:12]}", "model": "<synthetic>",
                "role": "assistant", "content": [{"type": "text", "text": error}],
                "stop_reason": "stop_sequence",
                "usage": {"input_tokens": 0, "output_tokens": 0,
                          "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}}}])
        runs = self._hooks(row, "StopFailure", {"error": error})
        self.set_state(key, roster_state, status="idle")
        return runs

    def limit_turn(self, key: str, resets_at: int | None = None,
                   roster_state: str = "failed") -> list[HookRun]:
        """The turn's API call is refused on the account's usage limit: the synthetic
        assistant line the real transcript writes (2.1.337: `apiError: usage_limit_reached`,
        the reset in `apiErrorParams.rate_limit_info.resetsAt`), no tokens, then StopFailure
        hooks. A session started just as the limit hit ends its first turn so, with 0 calls"""
        row = self.row(key)
        line = "You've hit your 5-hour limit · resets 7:10pm"
        info = {"status": "rejected", **({"resetsAt": resets_at} if resets_at else {})}
        _append(Path(row["_transcript"]), row["sessionId"], row["cwd"], [{
            "type": "assistant", "isApiErrorMessage": True, "apiError": "usage_limit_reached",
            "error": "rate_limit",
            "apiErrorParams": {"rate_limit_info": info, "plan_limit_line": line},
            "message": {"id": f"msg_{uuid.uuid4().hex[:12]}", "model": "<synthetic>",
                        "role": "assistant", "content": [{"type": "text", "text": line}],
                        "stop_reason": "stop_sequence",
                        "usage": {"input_tokens": 0, "output_tokens": 0,
                                  "cache_read_input_tokens": 0,
                                  "cache_creation_input_tokens": 0}}}])
        runs = self._hooks(row, "StopFailure", {"error": "rate_limit"})
        self.set_state(key, roster_state, status="idle")
        return runs

    def finish_background(self, key: str, timeout: float = 60) -> str:
        """The background command finishes (run now, in the session's cwd and env) and wakes
        the session with a task notification; the wake turn is then the test's to script"""
        row = self.row(key)
        command = row.get("_background")
        if not command:
            raise ValueError(f"session {key} has no background command")
        proc = subprocess.run(command, shell=True, cwd=row["cwd"], env=_env(row),
                              capture_output=True, text=True, timeout=timeout)
        output = proc.stdout + proc.stderr
        _append(Path(row["_transcript"]), row["sessionId"], row["cwd"], [
            {"type": "queue-operation", "operation": "enqueue"},
            _user(f"<task-notification><status>completed</status><exit-code>{proc.returncode}"
                  f"</exit-code><output>{output}</output></task-notification>")])
        with self.state.sessions() as rows:
            live = get(rows, key)
            live.update(state="working", _background=None)
            if "pid" in live:
                live["status"] = "busy"
        return output

    def _hooks(self, row: dict, event: str, extra: dict, matcher: str | None = None
               ) -> list[HookRun]:
        payload = {**self.hook_payload(row["id"], event), **extra}
        runs = []
        for layer in settings_layers(row["_flags"], row["cwd"]):
            for group in (layer.get("hooks") or {}).get(event, []):
                pattern = group.get("matcher") or "*"
                if matcher is not None and pattern != "*" and not re.fullmatch(pattern,
                                                                                matcher):
                    continue
                for hook in group.get("hooks", []):
                    proc = subprocess.run(hook["command"], shell=True, cwd=row["cwd"],
                                          env={**_env(row), "CLAUDE_PROJECT_DIR": row["cwd"]},
                                          input=json.dumps(payload), capture_output=True,
                                          text=True, timeout=hook.get("timeout", 60))
                    runs.append(HookRun(event, hook["command"], proc.returncode, proc.stdout,
                                        proc.stderr))
        return runs


def _env(row: dict) -> dict:
    """The environment the session process was started with, plus its settings' `env`"""
    env = dict(row.get("_env") or {})
    for layer in settings_layers(row["_flags"], row["cwd"]):
        env.update({k: str(v) for k, v in (layer.get("env") or {}).items()})
    return env


def _denies(stdout: str) -> str | None:
    """A PreToolUse hook's JSON `permissionDecision: deny`, as the reason, else None"""
    try:
        out = json.loads(stdout)["hookSpecificOutput"]
    except (ValueError, KeyError, TypeError):
        return None
    if out.get("permissionDecision") == "deny":
        return out.get("permissionDecisionReason", "denied")
    return None
