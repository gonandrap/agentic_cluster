"""A fake `codex` CLI for tests: `codex exec --json` as rust-v0.174.0 documents it.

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
`CODEX_HOME/hooks.json` (PreToolUse and PostToolUse groups; matcher `*` or a regex), the
prompt on stdin (`-`). Per scripted tool call it runs every matching PreToolUse hook with a
realistic payload (`session_id` = the thread id, `transcript_path`, `cwd`, `hook_event_name`,
`model`, `permission_mode`, `turn_id`, `tool_name`, `tool_use_id`, `tool_input`); exit 2 blocks
the call (its stderr is the reason). An allowed Bash call runs for real in the session's cwd
with `shell_environment_policy.set` added; then PostToolUse hooks run. A hook that exits with
any other code, or times out, lets the call run (as the real CLI).

A turn (all keys optional): {"tools": [{"tool_name", "tool_input", "files": {path: text}}],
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
                 "cache_write_input_tokens": 0, "output_tokens": 40,
                 "reasoning_output_tokens": 10}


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
              "features.multi_agent", "features.apps", "features.plugins", "agents.enabled",
              "shell_environment_policy.exclude", "shell_environment_policy.set.*",
              "projects.*.trust_level")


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


def _override(config: dict, item: str) -> None:
    """`-c key=value`: the value is TOML, else a string (as the real CLI)"""
    key, sep, raw = item.partition("=")
    if not sep or not _known(key):
        raise SystemExit(f"fake codex: unknown config override {item!r}")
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
                  "stdin": False, "config": []}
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
    pattern = group.get("matcher") or "*"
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
    """The turn's usage in the shape `config.json` asks for (the real CLI's is unverified,
    vendors.md 5): `usage_cumulative` sums every turn of the thread so far;
    `reasoning_in_output` counts reasoning inside `output_tokens` as well"""
    switches = _read_json(state / "config.json", {})
    usage = dict(turn.get("usage") or DEFAULT_USAGE)
    if switches.get("reasoning_in_output"):
        usage["output_tokens"] = usage.get("output_tokens", 0) + usage.get(
            "reasoning_output_tokens", 0)
    if switches.get("usage_cumulative"):
        path = state / "threads" / f"{thread}.usage.json"
        total = _read_json(path, {})
        usage = {k: total.get(k, 0) + v for k, v in usage.items()}
        path.write_text(json.dumps(usage))
    return usage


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
    unknown = [k for k in _leaves(config) if not _known(k)]
    if unknown:
        print(f"fake codex: unknown config keys {unknown}", file=sys.stderr)
        return 2
    cwd = opts["cd"] or os.getcwd()
    # layers: CODEX_HOME's config, a TRUSTED project's `.codex/config.toml`, then `-c`
    trust = ((config.get("projects") or {}).get(cwd) or {}).get("trust_level")
    project = Path(cwd) / ".codex" / "config.toml"
    if trust == "trusted" and project.is_file():
        config = _merge(config, tomllib.loads(project.read_text()))
    for item in opts["config"]:
        _override(config, item)
    hooks = (_read_json(Path(home) / "hooks.json", {})
             if (config.get("features") or {}).get("hooks") else {})
    prompt = sys.stdin.read()
    _append(state / "calls.jsonl", {"argv": argv, "cwd": cwd, "codex_home": home,
                                    "prompt": prompt, "resume": opts["resume"],
                                    "api_key": bool(os.environ.get("CODEX_API_KEY")),
                                    "hooks_on": bool(hooks), "config": config})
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
    turn_id = f"turn-{record['turns']}"
    _emit({"type": "turn.started"})
    if turn.get("error_event"):
        _emit({"type": "error", "message": turn["error_event"]})
    model = config.get("model") or "gpt-fake"
    policy = config.get("shell_environment_policy") or {}
    env_set = {k: str(v) for k, v in (policy.get("set") or {}).items()}
    shell_env = {k: v for k, v in os.environ.items()
                 if not any(fnmatch.fnmatchcase(k, p) for p in policy.get("exclude") or ())}
    for n, call in enumerate(turn.get("tools") or []):
        use_id = f"call_{uuid.uuid4().hex[:10]}"
        payload = {"session_id": thread, "transcript_path": f"{home}/sessions/{thread}.jsonl",
                   "cwd": cwd, "hook_event_name": "PreToolUse", "model": model,
                   "permission_mode": "bypassPermissions", "turn_id": turn_id,
                   "tool_name": call["tool_name"], "tool_use_id": use_id,
                   "tool_input": call.get("tool_input") or {}}
        pre = run_hooks(state, hooks, "PreToolUse", payload, cwd)
        blocked = next((r for r in pre if r["code"] == 2), None)
        item = {"id": f"item_{n}", "type": "command_execution"}
        if blocked is not None:
            _emit({"type": "item.completed", "item": {**item, "status": "declined",
                                                      "aggregated_output": blocked["stderr"]}})
            continue
        output, code = "", 0
        command = (call.get("tool_input") or {}).get("command")
        if call["tool_name"] == "Bash" and isinstance(command, str):
            p = subprocess.run(["/bin/sh", "-c", command], cwd=cwd, capture_output=True,
                               text=True, env={**shell_env, **env_set}, timeout=300)
            output, code = p.stdout + p.stderr, p.returncode
        for path, text in (call.get("files") or {}).items():
            target = Path(path if path.startswith("/") else os.path.join(cwd, path))
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text)
        _emit({"type": "item.completed", "item": {**item, "status": "completed",
                                                  "aggregated_output": output,
                                                  "exit_code": code}})
        run_hooks(state, hooks, "PostToolUse",
                  {**payload, "hook_event_name": "PostToolUse",
                   "tool_response": {"output": output, "exit_code": code}}, cwd)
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
    _emit({"type": "turn.completed", "usage": _usage(state, thread, turn)})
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

    def hook_runs(self) -> list[dict]:
        path = self.dir / "hooks.jsonl"
        return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []

    def threads(self) -> dict[str, dict]:
        out = {}
        with contextlib.suppress(OSError):
            for f in (self.dir / "threads").iterdir():
                out[f.stem] = _read_json(f, {})
        return out
