"""A fake `claude` CLI for tests: background sessions as CLI 2.1.337 shows them.

The executable `tests/fakes/claude` runs `main()`; tests drive sessions through `FakeClaude`.
State lives in the directory named by FAKE_CLAUDE_STATE; the Claude config directory is
CLAUDE_CONFIG_DIR, as with the real CLI:

    $FAKE_CLAUDE_STATE/sessions.json   the roster; keys starting "_" are the fake's own
    $FAKE_CLAUDE_STATE/config.json     per-test switches ({"resume": "normal" | "fork"})
    $FAKE_CLAUDE_STATE/calls.jsonl     every invocation: argv and cwd
    $CLAUDE_CONFIG_DIR/.claude.json    trust: projects[<dir>].hasTrustDialogAccepted
    $CLAUDE_CONFIG_DIR/jobs/<short>/state.json            {"respawnFlags": [...]}
    $CLAUDE_CONFIG_DIR/projects/<cwd, dashed>/<id>.jsonl  transcripts

A session's process is a `sleep` holder, so its pid is real: `stop` kills it and `crash()` kills
it without the CLI knowing. A session does nothing by itself; a test scripts every turn.
"""

import contextlib
import fcntl
import json
import os
import re
import signal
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


def _alive(pid) -> bool:
    if not isinstance(pid, int):
        return False
    try:
        os.kill(pid, 0)
        stat = Path(f"/proc/{pid}/stat").read_text()
    except (OSError, ProcessLookupError):
        return False
    return stat.rsplit(")", 1)[-1].split()[0] != "Z"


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
        """The roster under the fake's lock, saved on exit; dead pids are cleared on read"""
        self.dir.mkdir(parents=True, exist_ok=True)
        with open(self.dir / "sessions.lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            rows = _read_json(self.dir / "sessions.json", [])
            for row in rows:
                if row.get("pid") is not None and not _alive(row["pid"]):
                    row["pid"] = None
                    row.pop("status", None)
            yield rows
            _write_json(self.dir / "sessions.json", rows)

    def config(self) -> dict:
        return _read_json(self.dir / "config.json", {})

    def log_call(self, argv: list[str]) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        with open(self.dir / "calls.jsonl", "a") as f:
            f.write(json.dumps({"argv": argv, "cwd": os.getcwd()}) + "\n")

    def trusted(self, path: str) -> bool:
        projects = _read_json(self.config_dir / ".claude.json", {}).get("projects", {})
        return bool(projects.get(os.path.realpath(path), {}).get("hasTrustDialogAccepted"))

    def job_state(self, short: str) -> Path:
        return self.config_dir / "jobs" / short / "state.json"

    def transcript(self, session_id: str, cwd: str) -> Path:
        return self.config_dir / "projects" / re.sub(r"[^A-Za-z0-9]", "-", cwd) / (
            session_id + ".jsonl")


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
    if window is not None and window != "auto" and not window.isdigit():
        raise CliError(f"error: invalid --autocompact value '{window}'")
    for flag in ("--settings", "--agents"):
        value = opts.get(flag)
        if value is not None and _load_json_arg(value) is None:
            raise CliError(f"error: {flag}: not JSON and not a readable JSON file: {value}")


def _load_json_arg(value: str):
    try:
        return json.loads(value if value.lstrip().startswith("{") else Path(value).read_text())
    except (OSError, ValueError):
        return None


def _in_git(path: str) -> bool:
    p = Path(path).resolve()
    return any((d / ".git").exists() for d in (p, *p.parents))


def _check_trust(state: State, cwd: str) -> None:
    if _in_git(cwd) and not state.trusted(cwd):
        raise CliError(f"Workspace not trusted. Run `claude` in {cwd} once and accept the "
                       "trust prompt, then retry.")


def _save_flags(state: State, short: str, flags: list[str]) -> None:
    path = state.job_state(short)
    data = _read_json(path, {})
    data["respawnFlags"] = flags
    _write_json(path, data)


def _new_row(state: State, sid: str, cwd: str, name: str, flags: list[str]) -> dict:
    return {"id": sid[:8], "sessionId": sid, "cwd": cwd, "kind": "background",
            "name": name, "pid": _holder(), "status": "busy", "state": "working",
            "startedAt": int(time.time() * 1000), "_flags": flags, "_stopped": False,
            "_transcript": str(state.transcript(sid, cwd))}


def _backgrounded(row: dict) -> str:
    return (f"backgrounded · {row['id']} · {row['name']}\n"
            f"  claude stop {row['id']}      stop this session")


def spawn(state: State, args: list[str]) -> str:
    flags, opts, prompt = parse_bg(args)
    cwd = os.getcwd()
    _check_trust(state, cwd)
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
    _check_trust(state, cwd)
    bare = not flags
    forced_fork = state.config().get("resume") == "fork"
    with state.sessions() as rows:
        orig = find(rows, target)
        if orig is None:
            return _revive_removed(state, rows, target, cwd, flags, prompt)
        held = orig["pid"] is not None or not orig["_stopped"]
        if forced_fork or held or not bare:
            return _fork(state, rows, orig, flags, prompt)
        orig.update(pid=_holder(), status="busy", state="working", _stopped=False)
        saved = _read_json(state.job_state(orig["id"]), {}).get("respawnFlags", [])
        orig["_flags"] = saved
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
    row = _new_row(state, sid, cwd, "", flags)
    row["_transcript"] = str(hits[0])
    rows.append(row)
    _save_flags(state, row["id"], flags)
    _append(hits[0], sid, cwd, [_user(prompt)])
    return _backgrounded(row), ""


def _fork(state, rows, orig, flags, prompt) -> tuple[str, str]:
    """A copy of the conversation under a new id: what the guards exist to prevent"""
    sid = str(uuid.uuid4())
    saved = _read_json(state.job_state(orig["id"]), {}).get("respawnFlags", [])
    row = _new_row(state, sid, orig["cwd"], orig.get("name", ""), flags or saved)
    rows.append(row)
    _save_flags(state, row["id"], row["_flags"])
    path = Path(row["_transcript"])
    path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        path.write_text(Path(orig["_transcript"]).read_text())
    _append(path, sid, row["cwd"], [_user(prompt)])
    if orig["pid"] is not None:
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
        _kill(row["pid"])
        row.update(pid=None, state="done", _stopped=True)
        row.pop("status", None)
    return f"stopped {row['id']}"


def remove(state: State, key: str) -> str:
    with state.sessions() as rows:
        row = find(rows, key)
        if row is None:
            raise CliError(f"No background session {key}")
        _kill(row["pid"])
        rows.remove(row)
    job = state.job_state(row["id"])
    job.unlink(missing_ok=True)
    with contextlib.suppress(OSError):
        job.parent.rmdir()
    return f"removed {row['id']}"


def agents(state: State, args: list[str]) -> str:
    if "--json" not in args:
        raise CliError("fake claude: only `agents --json` is modelled")
    cwd = args[args.index("--cwd") + 1] if "--cwd" in args else None
    with state.sessions() as rows:
        out = [public(r) for r in rows
               if ("--all" in args or r["pid"] is not None)
               and (cwd is None or r["cwd"].startswith(cwd))]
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
        _write_json(self.state.dir / "config.json", {**self.state.config(), "resume": mode})

    def rows(self) -> list[dict]:
        with self.state.sessions() as rows:
            return [public(r) for r in rows]

    def row(self, key: str) -> dict:
        with self.state.sessions() as rows:
            return dict(get(rows, key))

    def calls(self) -> list[dict]:
        path = self.state.dir / "calls.jsonl"
        return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []

    def respawn_flags(self, key: str) -> list[str] | None:
        return _read_json(self.state.job_state(self.row(key)["id"]), {}).get("respawnFlags")

    def transcript(self, key: str) -> list[dict]:
        path = Path(self.row(key)["_transcript"])
        return [json.loads(x) for x in path.read_text().splitlines()]

    def kill_all(self) -> None:
        with self.state.sessions() as rows:
            for row in rows:
                _kill(row["pid"])

    # what a session does

    def crash(self, key: str) -> None:
        """The process dies mid-turn: the roster keeps the row, pid null, still `working`"""
        _kill(self.row(key)["pid"])

    def usage(self, key: str, *, input: int = 3, output: int = 100, cache_read: int = 0,
              cache_write: int = 0, text: str = "", content: list | None = None) -> None:
        """One API call's assistant line, with the usage numbers the supervisor reads"""
        row = self.row(key)
        model = _flag(row["_flags"], "--model") or "claude-fake"
        message = {"id": f"msg_{uuid.uuid4().hex[:12]}", "model": model, "role": "assistant",
                   "content": content or [{"type": "text", "text": text or "..."}],
                   "stop_reason": "tool_use" if content else "end_turn",
                   "usage": {"input_tokens": input, "output_tokens": output,
                             "cache_read_input_tokens": cache_read,
                             "cache_creation_input_tokens": cache_write}}
        _append(Path(row["_transcript"]), row["sessionId"], row["cwd"],
                [{"type": "assistant", "message": message}])

    def tool(self, key: str, name: str, tool_input: dict, response: str = "ok") -> ToolCall:
        """A tool call: PreToolUse hooks (exit 2 or a deny refuses it), then PostToolUse"""
        row = self.row(key)
        use_id = f"toolu_{uuid.uuid4().hex[:12]}"
        self.usage(key, content=[{"type": "tool_use", "id": use_id, "name": name,
                                  "input": tool_input}])
        base = {"tool_name": name, "tool_input": tool_input, "tool_use_id": use_id}
        call = ToolCall(name, tool_input, blocked=False)
        call.hooks = self._hooks(row, "PreToolUse", base, matcher=name)
        for run in call.hooks:
            denied = _denies(run.stdout)
            if run.returncode == 2 or denied is not None:
                call.blocked, call.reason = True, denied or run.stderr.strip()
                break
        result = call.reason if call.blocked else response
        _append(Path(row["_transcript"]), row["sessionId"], row["cwd"], [{
            "type": "user", "message": {"role": "user", "content": [{
                "type": "tool_result", "tool_use_id": use_id, "content": result,
                "is_error": call.blocked}]}}])
        if not call.blocked:
            call.hooks += self._hooks(row, "PostToolUse", {**base, "tool_response": response},
                                      matcher=name)
        return call

    def bash(self, key: str, command: str, background: bool = False) -> ToolCall:
        tool_input: dict = {"command": command}
        if background:
            tool_input["run_in_background"] = True
        call = self.tool(key, "Bash", tool_input,
                         response="Command running in background" if background else "")
        if background and not call.blocked:
            with self.state.sessions() as rows:
                get(rows, key)["_background"] = command
        return call

    def end_turn(self, key: str, text: str = "done") -> list[HookRun]:
        """The turn ends: Stop hooks run; idle unless a background command is in flight,
        which keeps the session `busy`/`working` (probe B)"""
        self.usage(key, text=text)
        row = self.row(key)
        _append(Path(row["_transcript"]), row["sessionId"], row["cwd"],
                [{"type": "system", "subtype": "turn_duration", "durationMs": 1000}])
        runs = self._hooks(row, "Stop", {"stop_hook_active": False})
        if not row.get("_background"):
            with self.state.sessions() as rows:
                get(rows, key).update(status="idle", state="done")
        return runs

    def fail_turn(self, key: str, error: str = "API Error: 500") -> list[HookRun]:
        """The turn ends on an API error: StopFailure hooks instead of Stop"""
        row = self.row(key)
        runs = self._hooks(row, "StopFailure", {"error": error})
        with self.state.sessions() as rows:
            get(rows, key).update(status="idle", state="done")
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
            get(rows, key).update(status="busy", state="working", _background=None)
        return output

    def _hooks(self, row: dict, event: str, extra: dict, matcher: str | None = None
               ) -> list[HookRun]:
        settings = _load_json_arg(_flag(row["_flags"], "--settings") or "{}") or {}
        payload = {"session_id": row["sessionId"], "transcript_path": row["_transcript"],
                   "cwd": row["cwd"], "permission_mode": _flag(row["_flags"],
                                                              "--permission-mode") or "manual",
                   "hook_event_name": event, **extra}
        runs = []
        for group in (settings.get("hooks") or {}).get(event, []):
            pattern = group.get("matcher") or "*"
            if matcher is not None and pattern != "*" and not re.fullmatch(pattern, matcher):
                continue
            for hook in group.get("hooks", []):
                proc = subprocess.run(hook["command"], shell=True, cwd=row["cwd"],
                                      env={**_env(row), "CLAUDE_PROJECT_DIR": row["cwd"]},
                                      input=json.dumps(payload), capture_output=True,
                                      text=True, timeout=hook.get("timeout", 60))
                runs.append(HookRun(event, hook["command"], proc.returncode, proc.stdout,
                                    proc.stderr))
        return runs


def _flag(flags: list[str], name: str) -> str | None:
    return next((b for a, b in zip(flags, flags[1:], strict=False) if a == name), None)


def _env(row: dict) -> dict:
    settings = _load_json_arg(_flag(row["_flags"], "--settings") or "{}") or {}
    return {**os.environ, **{k: str(v) for k, v in (settings.get("env") or {}).items()}}


def _denies(stdout: str) -> str | None:
    """A PreToolUse hook's JSON `permissionDecision: deny`, as the reason, else None"""
    try:
        out = json.loads(stdout)["hookSpecificOutput"]
    except (ValueError, KeyError, TypeError):
        return None
    if out.get("permissionDecision") == "deny":
        return out.get("permissionDecisionReason", "denied")
    return None
