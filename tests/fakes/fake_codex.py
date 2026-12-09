"""A fake `codex` CLI for tests: `codex exec --json` as codex-cli 0.174.0 behaves (probed on the
real CLI, 2026-12-07; vendors.md 5).

The executable `tests/fakes/codex` runs `main()`; tests script turns through `FakeCodex`.
State lives in the directory named by FAKE_CODEX_STATE; nothing is written anywhere else:

    $FAKE_CODEX_STATE/calls.jsonl         every invocation: argv, cwd, CODEX_HOME, prompt
    $FAKE_CODEX_STATE/hooks.jsonl         every hook run: event, tool, exit code, output
    $FAKE_CODEX_STATE/threads/<id>.json   a thread's cwd and turn count
    $FAKE_CODEX_STATE/queue/<key>/*.json  scripted turns, taken in name order; `key` is the
                                          session's CLUSTER_SESSION (read from the composed
                                          `config.toml`), else `_any`
    $FAKE_CODEX_STATE/config.json         {"await_s": <seconds to wait for a scripted turn>
                                          (default 0: the default turn)}

What it reads, as the real one: `CODEX_HOME/config.toml` (parsed: a TOML error exits 1),
`CODEX_HOME/hooks.json` (PreToolUse and PostToolUse groups; matcher `*`, `""`, omitted, or a
regex), the prompt on stdin (`-`). An unknown config key is a warning item (`--strict-config`:
exit 1, "unknown configuration field"). Hooks run only with `features.hooks` AND
`--dangerously-bypass-hook-trust` (without it nothing runs and nothing is said). Per scripted
tool call it runs every matching PreToolUse hook with the real payload (`session_id` = the
thread id, `transcript_path` the rollout under `$CODEX_HOME/sessions/YYYY/MM/DD/`, `cwd` =
a shell call's `workdir` resolved from the session's, else the session's, `hook_event_name`,
`model`, `permission_mode`, `turn_id`, `tool_name`, `tool_use_id`, `tool_input`).

Tool modes (D70): `model_catalog_json` names a catalog (missing, not JSON or without a model:
exit 1 with the real texts, before `thread.started`); the configured model's entry (else the
first) with `tool_mode: "direct"` runs the turn in direct mode, anything else (no catalog
included) in code mode. Direct: a shell call's pending `function_call` (`exec_command`, its
arguments `{cmd, workdir, tty, shell, ...}` as scripted, or `rollout_args` when given) is
written to the rollout BEFORE PreToolUse, under the payload's `tool_use_id`. Code: the rollout
gets only the JS source, under another id, and the payload's id is `exec-...`. A `tty: true`
call keeps its process's stdin open (session ids from `TTY_FIRST`); any other has it closed.
`write_stdin {session_id, chars}` fires no hook (probed) and feeds only a running `tty`
process of the turn (`stdin.jsonl` records it).

A shell call always reaches the hook as `Bash {"command": <string>}`; `apply_patch` as
`apply_patch {"command": <patch>}`. Exit 2 blocks the call (no item; exec still exits 0). An
allowed Bash call runs for real in its cwd with `shell_environment_policy.set` added; then
PostToolUse hooks run with `tool_response` the output string, and their `additionalContext` is
recorded as reaching the model (`context.jsonl`). A hook that exits with any other code, or
times out, lets the call run. Usage: `turn.completed.usage` is the thread's running total
(scripted usage is per turn; `output_tokens` includes reasoning). An effort outside the API's
set fails the turn (HTTP 400 text, rc 1). SIGTERM: exits at once, leaving the running tool
command orphaned in its own group; SIGINT: kills the tool command, exits 1.

A turn (all keys optional): {"tools": [{"tool_name", "tool_input", "files": {path: text},
"rollout_args": {...}, "raw": true}],
"usage": {...turn.completed usage}, "text": "...", "fail": "<turn.failed message>",
"stderr_fail": "<stderr text, exit 1 before thread.started>", "crash": true (SIGKILL itself
after the tools), "hang": true (sleeps until killed), "error_event": "<a transient error>"}.
"""

import contextlib
import fnmatch
import json
import os
import re
import signal
import subprocess
import sys
import time
import tomllib
import uuid
from pathlib import Path

STATE_ENV = "FAKE_CODEX_STATE"
VERSION = "codex-cli 0.174.0"
DEFAULT_USAGE = {"input_tokens": 1200, "cached_input_tokens": 200,
                 "cache_write_input_tokens": 0, "output_tokens": 50,
                 "reasoning_output_tokens": 10}
EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
BYPASS_WARNING = ("`--dangerously-bypass-hook-trust` is enabled. Enabled hooks may run without "
                  "review for this invocation.")
SHELL_NAMES = ("shell", "exec_command", "unified_exec", "Bash", "local_shell")
#: The catalog a real `codex` keeps in its home (`models_cache.json`), in the real shape; the
#: models' own mode is code mode, as the real catalog's
FAKE_MODELS_CACHE = {
    "fetched_at": "2026-12-08T14:36:51.318781Z", "etag": 'W/"fake"', "client_version": "0.174.0",
    "identity": "fake", "models": [
        {"slug": "gpt-fake", "display_name": "GPT Fake", "tool_mode": "code_mode_only",
         "shell_type": "unified_exec", "visibility": "list", "priority": 1},
        {"slug": "gpt-5.5", "display_name": "GPT-5.5", "tool_mode": "code_mode_only",
         "shell_type": "unified_exec", "visibility": "list", "priority": 2}]}
#: `exec_command` keys a scripted shell call may carry besides its command (the real schema)
EXEC_KEYS = ("workdir", "yield_time_ms", "max_output_tokens", "sandbox_permissions",
             "justification", "prefix_rule", "shell", "login", "tty")


def _state() -> Path:
    state = os.environ.get(STATE_ENV)
    if not state:
        raise SystemExit(f"fake codex: {STATE_ENV} is not set")
    return Path(state)


def _read_json(path: Path, default):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def _append(path: Path, obj: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as f:
        f.write(json.dumps(obj) + "\n")


def _emit(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


#: Config keys the fake knows (a dotted path; `*` is any one name). Anything else in
#: `config.toml` or a `-c` exits 2, so an argv or config bug cannot hide behind the fake
KNOWN_KEYS = ("model", "model_reasoning_effort", "approval_policy", "sandbox_mode",
              "developer_instructions", "check_for_update_on_startup", "web_search",
              "sandbox_workspace_write.network_access", "sandbox_workspace_write.writable_roots",
              "history.persistence", "features.hooks", "features.memories",
              "features.apps", "features.plugins", "agents.enabled",
              "shell_environment_policy.exclude", "shell_environment_policy.set.*",
              "projects.*.trust_level", "model_catalog_json")


def _leaves(table: dict, prefix: tuple[str, ...] = ()) -> list[tuple[str, ...]]:
    out = []
    for k, v in table.items():
        key = (*prefix, k)
        out += _leaves(v, key) if isinstance(v, dict) else [key]
    return out


def _known(key: str | tuple[str, ...]) -> bool:
    parts = key.split(".") if isinstance(key, str) else list(key)
    for pattern in KNOWN_KEYS:
        want = pattern.split(".")
        if len(want) == len(parts) and all(w in ("*", p) for w, p in zip(want, parts,
                                                                          strict=True)):
            return True
    return False


def _override(config: dict, item: str, unknown: list[str] | None = None) -> None:
    """`-c key=value`: the value is TOML, else a string (as the real CLI). An unknown key is
    listed in `unknown` (a warning), else refused"""
    key, sep, raw = item.partition("=")
    if not sep:
        raise SystemExit(f"fake codex: bad config override {item!r}")
    if not _known(key):
        if unknown is None:
            raise SystemExit(f"fake codex: unknown config override {item!r}")
        unknown.append(key)
    try:
        value = tomllib.loads(f"v = {raw}")["v"]
    except tomllib.TOMLDecodeError:
        value = raw
    node = config
    *path, last = key.split(".")
    for p in path:
        node = node.setdefault(p, {})
    node[last] = value


def _merge(base: dict, top: dict) -> dict:
    out = dict(base)
    for k, v in top.items():
        out[k] = _merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def parse_exec(argv: list[str]) -> dict:
    """`exec [-C dir] [--skip-git-repo-check] [-m model] [-c k=v] [--sandbox s] [--json]
    [--dangerously-bypass-hook-trust] [resume <id>] -`: strict about position (nothing but
    `-` after `resume <id>`) and about unknown flags"""
    opts: dict = {"cd": None, "resume": None, "json": False, "bypass": False, "model": None,
                  "stdin": False, "config": [], "strict": False}
    i = 0
    while i < len(argv):
        a = argv[i]
        if opts["resume"] is not None and a != "-":
            raise SystemExit(f"fake codex: {a!r} after `resume <id>`: flags go before it")
        if a in ("-C", "--cd"):
            opts["cd"] = argv[i + 1]
            i += 2
            continue
        if a in ("-m", "--model"):
            opts["model"] = argv[i + 1]
            i += 2
            continue
        if a in ("-c", "--config"):
            opts["config"].append(argv[i + 1])
            i += 2
            continue
        if a in ("-s", "--sandbox"):
            i += 2
            continue
        if a == "resume":
            if opts["resume"] is not None or i + 1 >= len(argv):
                raise SystemExit("fake codex: bad resume")
            opts["resume"] = argv[i + 1]
            i += 2
            continue
        if a == "--json":
            opts["json"] = True
        elif a == "--dangerously-bypass-hook-trust":
            opts["bypass"] = True
        elif a == "--skip-git-repo-check":
            pass
        elif a == "--strict-config":
            opts["strict"] = True
        elif a == "-":
            opts["stdin"] = True
        else:
            raise SystemExit(f"fake codex: unknown exec argument {a!r}")
        i += 1
    return opts


def _key(config: dict) -> str:
    policy = config.get("shell_environment_policy") or {}
    return str((policy.get("set") or {}).get("CLUSTER_SESSION") or "_any")


def _take_turn(state: Path, key: str) -> dict:
    wait = float(_read_json(state / "config.json", {}).get("await_s") or 0)
    deadline = time.monotonic() + wait
    while True:
        for k in (key, "_any"):
            d = state / "queue" / k
            try:
                files = sorted(p for p in d.iterdir() if p.suffix == ".json")
            except OSError:
                files = []
            for f in files:
                try:
                    taken = f.with_suffix(".taken")
                    os.rename(f, taken)
                except OSError:
                    continue  # another turn took it
                return _read_json(taken, {})
        if time.monotonic() >= deadline:
            return {}
        time.sleep(0.05)


def _matches(group: dict, tool: str) -> bool:
    pattern = group.get("matcher") or "*"  # `""` and omitted match every tool, as `*`
    return pattern == "*" or re.fullmatch(pattern, tool) is not None


def run_hooks(state: Path, hooks: dict, event: str, payload: dict, cwd: str) -> list[dict]:
    runs = []
    for group in (hooks.get("hooks") or {}).get(event, []):
        if not _matches(group, payload["tool_name"]):
            continue
        for h in group.get("hooks", []):
            try:
                p = subprocess.run(["/bin/sh", "-c", h["command"]], input=json.dumps(payload),
                                   capture_output=True, text=True, cwd=cwd,
                                   timeout=float(h.get("timeout") or 600))
                run = {"event": event, "tool": payload["tool_name"], "code": p.returncode,
                       "stdout": p.stdout, "stderr": p.stderr}
            except subprocess.TimeoutExpired:
                run = {"event": event, "tool": payload["tool_name"], "code": None,
                       "stdout": "", "stderr": "timeout"}
            runs.append(run)
            _append(state / "hooks.jsonl", {**run, "tool_input": payload.get("tool_input"),
                                            "session_id": payload["session_id"]})
    return runs


def _usage(state: Path, thread: str, turn: dict) -> dict:
    """The thread's running total after this turn (the scripted usage is the turn's own), as
    the real CLI reports it"""
    usage = dict(turn.get("usage") or DEFAULT_USAGE)
    path = state / "threads" / f"{thread}.usage.json"
    total = _read_json(path, {})
    usage = {k: total.get(k, 0) + usage.get(k, 0) for k in {*usage, *total}}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(usage))
    return usage


def _shape(tool: str, tool_input) -> tuple[str, dict]:
    """The payload the real CLI sends a hook: a shell call is `Bash {command: <string>}` (an
    argv joined, `workdir` and every other key dropped); `apply_patch` is `{command: patch}`"""
    import shlex

    data = tool_input if isinstance(tool_input, dict) else {"command": tool_input}
    if tool in SHELL_NAMES:
        command = data.get("command", data.get("cmd"))
        if isinstance(command, list):
            command = shlex.join(str(x) for x in command)
        return "Bash", {"command": str(command or "")}
    if tool in ("apply_patch", "applypatch"):
        patch = data.get("command", data.get("input", data.get("patch")))
        return "apply_patch", {"command": str(patch or "")}
    return tool, data


_running: list[subprocess.Popen] = []


def _on_int(_sig, _frame) -> None:
    for p in _running:
        with contextlib.suppress(OSError):
            os.killpg(p.pid, signal.SIGKILL)
    os._exit(1)


def _on_term(_sig, _frame) -> None:
    os._exit(143)  # the tool command, in its own group, runs on

#: The first `write_stdin` session id the fake hands out
TTY_FIRST = 1000


def tool_mode(config: dict) -> tuple[str, str]:
    """(mode, error) from `model_catalog_json`, as the real CLI reads it: no catalog is the
    models' own code mode; a missing, unparseable or empty catalog exits 1 with the real
    texts. The mode is the configured model's entry's, else the first model's"""
    path = config.get("model_catalog_json")
    if not path:
        return "code", ""
    try:
        text = Path(str(path)).read_text()
    except OSError:
        return "", "Error: No such file or directory (os error 2)"
    try:
        data = json.loads(text)
    except ValueError as e:
        return "", f"Error: failed to parse model_catalog_json path `{path}` as JSON: {e}"
    models = data.get("models") if isinstance(data, dict) else None
    if not isinstance(models, list) or not models:
        return "", f"Error: model_catalog_json path `{path}` must contain at least one model"
    entry = next((m for m in models if isinstance(m, dict)
                  and m.get("slug") == config.get("model")), models[0])
    return ("direct" if isinstance(entry, dict) and entry.get("tool_mode") == "direct"
            else "code"), ""


def _rollout_path(home: str, thread: str) -> Path:
    """`$CODEX_HOME/sessions/YYYY/MM/DD/rollout-<time>-<thread>.jsonl`, as the real one"""
    now = time.gmtime()
    return (Path(home) / "sessions" / time.strftime("%Y/%m/%d", now)
            / f"rollout-{time.strftime('%Y-%m-%dT%H-%M-%S', now)}-{thread}.jsonl")


def _record_call(rollout: Path, call_id: str, name: str, arguments: str, turn_id: str) -> None:
    """The pending call, written to the rollout before PreToolUse runs (probed), then the
    usage record the real CLI writes after it"""
    _append(rollout, {"timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ"), "type":
                      "response_item", "payload": {
                          "type": "function_call", "status": "completed",
                          "id": f"fc_{uuid.uuid4().hex}", "name": name,
                          "arguments": arguments, "call_id": call_id,
                          "internal_chat_message_metadata_passthrough": {
                              "turn_id": turn_id}}, "metadata": {"client_authored": False}})
    _append(rollout, {"type": "token_usage_record", "payload": {"turn_id": turn_id}})


def _write_stdin(state: Path, ttys: dict[int, subprocess.Popen], data: dict) -> str:
    """`write_stdin {session_id, chars}`: feeds a running `tty` process of this turn and
    ends its input; anything else has nothing to feed"""
    sid = data.get("session_id")
    p = ttys.pop(sid, None) if isinstance(sid, int) else None
    fed = p is not None and p.poll() is None
    _append(state / "stdin.jsonl", {"session_id": sid, "fed": fed})
    if p is None or not fed:
        return f"write_stdin failed: Unknown process id {sid}"
    out = p.communicate(input=str(data.get("chars") or ""), timeout=60)[0]
    with contextlib.suppress(ValueError):
        _running.remove(p)
    return out


def exec_turn(argv: list[str]) -> int:
    state = _state()
    opts = parse_exec(argv[1:])
    if not opts["json"] or not opts["stdin"]:
        print("fake codex: the cluster always runs `exec --json ... -`", file=sys.stderr)
        return 2
    home = os.environ.get("CODEX_HOME")
    if not home:
        print("fake codex: CODEX_HOME is not set", file=sys.stderr)
        return 2
    try:
        config = tomllib.loads((Path(home) / "config.toml").read_text())
    except (OSError, tomllib.TOMLDecodeError) as e:
        print(f"Error loading config.toml: {e}", file=sys.stderr)
        return 1
    unknown = [".".join(k) for k in _leaves(config) if not _known(k)]
    cwd = opts["cd"] or os.getcwd()
    # layers: CODEX_HOME's config, a TRUSTED project's `.codex/config.toml`, then `-c`
    trust = ((config.get("projects") or {}).get(cwd) or {}).get("trust_level")
    project = Path(cwd) / ".codex" / "config.toml"
    if trust == "trusted" and project.is_file():
        config = _merge(config, tomllib.loads(project.read_text()))
    for item in opts["config"]:
        _override(config, item, unknown)
    if unknown and opts["strict"]:
        print(f"Error loading config.toml: unknown configuration field `{unknown[0]}` in "
              "-c/--config override", file=sys.stderr)
        return 1
    mode, why = tool_mode(config)
    if why:
        print(why, file=sys.stderr)
        return 1
    hooks = (_read_json(Path(home) / "hooks.json", {})
             if (config.get("features") or {}).get("hooks") and opts["bypass"] else {})
    signal.signal(signal.SIGINT, _on_int)
    signal.signal(signal.SIGTERM, _on_term)
    prompt = sys.stdin.read()
    _append(state / "calls.jsonl", {"argv": argv, "cwd": cwd, "codex_home": home,
                                    "prompt": prompt, "resume": opts["resume"],
                                    "api_key": bool(os.environ.get("CODEX_API_KEY")),
                                    "hooks_on": bool(hooks), "config": config,
                                    "unknown_keys": unknown, "tool_mode": mode})
    turn = _take_turn(state, _key(config))
    if turn.get("stderr_fail"):
        print(turn["stderr_fail"], file=sys.stderr)
        return 1
    thread = opts["resume"] or str(uuid.uuid4())
    tfile = state / "threads" / f"{thread}.json"
    if opts["resume"] and not tfile.exists():
        print(f"Error: no rollout found for thread id {thread}", file=sys.stderr)
        return 1
    record = _read_json(tfile, {"cwd": cwd, "turns": 0})
    record["turns"] += 1
    tfile.parent.mkdir(parents=True, exist_ok=True)
    tfile.write_text(json.dumps(record))
    _emit({"type": "thread.started", "thread_id": thread})
    n_item = 0
    for key in unknown:
        _emit({"type": "item.completed", "item": {
            "id": f"item_{n_item}", "type": "error", "message": "Codex is ignoring 1 "
            "unrecognized configuration setting. Check for typos or deprecated settings.\n"
            f"  session-flags: `{key}` is ignored."}})
        n_item += 1
    if opts["bypass"]:
        _emit({"type": "item.completed", "item": {"id": f"item_{n_item}", "type": "error",
                                                  "message": BYPASS_WARNING}})
    turn_id = f"turn-{record['turns']}"
    _emit({"type": "turn.started"})
    effort = config.get("model_reasoning_effort")
    if effort is not None and effort not in EFFORTS:
        bad = json.dumps({"type": "error", "error": {
            "type": "invalid_request_error", "code": None, "message": "[ReasoningEffortParam] "
            f"[reasoning.effort] [invalid_enum_value] Invalid value: '{effort}'. Supported "
            "values are: 'none', 'minimal', 'low', 'medium', 'high', 'xhigh', and 'max'.",
            "param": None}, "status": 400}, indent=2)
        _emit({"type": "error", "message": bad})
        _emit({"type": "turn.failed", "error": {"message": bad}})
        return 1
    if turn.get("error_event"):
        _emit({"type": "error", "message": turn["error_event"]})
    model = config.get("model") or "gpt-fake"
    policy = config.get("shell_environment_policy") or {}
    env_set = {k: str(v) for k, v in (policy.get("set") or {}).items()}
    shell_env = {k: v for k, v in os.environ.items()
                 if not any(fnmatch.fnmatchcase(k, p) for p in policy.get("exclude") or ())}
    rollout = _rollout_path(home, thread)
    ttys: dict[int, subprocess.Popen] = {}
    for n, call in enumerate(turn.get("tools") or []):
        if call["tool_name"] == "write_stdin":  # no hook fires for it (probed)
            output = _write_stdin(state, ttys, call.get("tool_input") or {})
            _emit({"type": "item.completed", "item": {
                "id": f"item_{n_item + n + 1}", "type": "command_execution",
                "status": "completed", "aggregated_output": output, "exit_code": 0}})
            continue
        tool, tool_input = _shape(call["tool_name"], call.get("tool_input") or {})
        if call.get("raw"):  # a test sending a shape the real CLI does not
            tool, tool_input = call["tool_name"], call.get("tool_input") or {}
        given = call.get("tool_input") if isinstance(call.get("tool_input"), dict) else {}
        extra = {k: given[k] for k in EXEC_KEYS if k in given}
        run_cwd = os.path.normpath(os.path.join(cwd, extra["workdir"])) if isinstance(
            extra.get("workdir"), str) and extra["workdir"] else cwd
        shell = tool == "Bash" and call["tool_name"] in SHELL_NAMES
        if mode == "direct" and shell:
            use_id = f"call_{uuid.uuid4().hex[:24]}"
            args = {"cmd": tool_input.get("command"), **extra}
            _record_call(rollout, use_id, "exec_command", json.dumps(
                call.get("rollout_args", args)), turn_id)
        elif shell:  # code mode: the rollout holds the JS source, under another id
            use_id = f"exec-{uuid.uuid4().hex[:24]}"
            _record_call(rollout, f"call_{uuid.uuid4().hex[:24]}", "exec",
                         f"await tools.exec_command({json.dumps(tool_input)})", turn_id)
        else:
            use_id = f"call_{uuid.uuid4().hex[:24]}"
        payload = {"session_id": thread, "transcript_path": str(rollout),
                   "cwd": run_cwd if shell else cwd, "hook_event_name": "PreToolUse",
                   "model": model, "permission_mode": "bypassPermissions", "turn_id": turn_id,
                   "tool_name": tool, "tool_use_id": use_id, "tool_input": tool_input}
        pre = run_hooks(state, hooks, "PreToolUse", payload, cwd)
        blocked = next((r for r in pre if r["code"] == 2), None)
        item = {"id": f"item_{n_item + n + 1}", "type": "command_execution"}
        if blocked is not None:
            _append(state / "context.jsonl", {
                "thread": thread, "text": f"Command blocked by PreToolUse hook: "
                f"{blocked['stderr'].strip()}"})
            continue  # no item: the model is told, the stream says nothing
        output, code = "", 0
        command = tool_input.get("command") if isinstance(tool_input, dict) else None
        if tool == "Bash" and isinstance(command, str):
            tty = bool(extra.get("tty"))
            p = subprocess.Popen(["/bin/sh", "-c", command], cwd=run_cwd,
                                 stdin=subprocess.PIPE if tty else subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                 env={**shell_env, **env_set}, start_new_session=True)
            _running.append(p)
            if tty:  # a session `write_stdin` can feed, as the real one's
                ttys[TTY_FIRST + len(ttys)] = p
                output = f"Process running with session ID {TTY_FIRST + len(ttys) - 1}"
            else:
                output = p.communicate(timeout=300)[0]
                code = p.returncode
                _running.remove(p)
        for path, text in (call.get("files") or {}).items():
            target = Path(path if path.startswith("/") else os.path.join(cwd, path))
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text)
        _emit({"type": "item.completed", "item": {**item, "status": "completed",
                                                  "aggregated_output": output,
                                                  "exit_code": code}})
        post = run_hooks(state, hooks, "PostToolUse",
                         {**payload, "hook_event_name": "PostToolUse",
                          "tool_response": output}, cwd)
        for r in post:  # `additionalContext` reaches the model (probed)
            with contextlib.suppress(ValueError, AttributeError, TypeError):
                said = json.loads(r["stdout"])["hookSpecificOutput"]["additionalContext"]
                _append(state / "context.jsonl", {"thread": thread, "text": said})
    for p in ttys.values():  # the turn ends: what nobody fed gets an empty stdin
        with contextlib.suppress(OSError, subprocess.TimeoutExpired, ValueError):
            p.communicate(timeout=10)
        with contextlib.suppress(ValueError):
            _running.remove(p)
    # the model's calls are counted in the rollout as they happen (`token_count`, the thread's
    # running total, as the real one): a turn stopped from here on has reported its usage
    total = _usage(state, thread, turn)
    _append(rollout, {"timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ"), "type": "event_msg",
                      "payload": {"type": "token_count",
                                  "info": {"total_token_usage": total}}})
    if turn.get("hang"):
        while True:
            time.sleep(1)
    if turn.get("crash"):
        os.kill(os.getpid(), signal.SIGKILL)
    if turn.get("fail"):
        _emit({"type": "turn.failed", "error": {"message": turn["fail"]}})
        return 1
    _emit({"type": "item.completed", "item": {"id": "item_msg", "type": "agent_message",
                                              "text": turn.get("text", "done")}})
    _emit({"type": "turn.completed", "usage": total})
    if turn.get("linger"):  # a CLI that keeps running after its turn completed
        while True:
            time.sleep(1)
    return 0


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args == ["--version"]:
        print(VERSION)
        return 0
    if args[:1] == ["exec"]:
        return exec_turn(args)
    print(f"fake codex: unsupported command {args[:2]}", file=sys.stderr)
    return 2


class FakeCodex:
    """The fake's state, plus scripting turns"""

    def __init__(self, state_dir: Path):
        self.dir = Path(state_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self._n = 0

    def configure(self, **switches) -> None:
        path = self.dir / "config.json"
        path.write_text(json.dumps({**_read_json(path, {}), **switches}))

    def queue(self, key: str = "_any", **turn) -> None:
        """Script the next turn of session `key` (a cluster session id; `_any`: any)"""
        self._n += 1
        d = self.dir / "queue" / key
        d.mkdir(parents=True, exist_ok=True)
        name = f"{time.time_ns():020d}-{self._n:04d}"
        tmp = d / f"{name}.tmp"
        tmp.write_text(json.dumps(turn))
        os.replace(tmp, d / f"{name}.json")

    def calls(self) -> list[dict]:
        path = self.dir / "calls.jsonl"
        return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []

    def context(self) -> list[dict]:
        """What hooks told the model: PostToolUse `additionalContext`, a block's reason"""
        path = self.dir / "context.jsonl"
        return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []

    def stdin_writes(self) -> list[dict]:
        """Every `write_stdin`: the session id it named and whether it fed a process"""
        path = self.dir / "stdin.jsonl"
        return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []

    def hook_runs(self) -> list[dict]:
        path = self.dir / "hooks.jsonl"
        return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []

    def threads(self) -> dict[str, dict]:
        out = {}
        with contextlib.suppress(OSError):
            for f in (self.dir / "threads").iterdir():
                out[f.stem] = _read_json(f, {})
        return out
