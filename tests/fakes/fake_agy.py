"""A fake `agy` CLI for tests: one headless turn as agy 1.5.25 behaves (probed on the real CLI,
2026-12-08; src/cluster/vendors/agy.py's ASSUMPTIONS).

The executable `tests/fakes/agy` runs `main()`; tests script turns through `FakeAgy`. State
lives in the directory named by FAKE_AGY_STATE; nothing is written anywhere else but the
session's tree (by allowed tools):

    $FAKE_AGY_STATE/calls.jsonl              every invocation: argv, cwd, prompt, identity
    $FAKE_AGY_STATE/hooks.jsonl              every hook run: event, tool, rc, stdout, decision
    $FAKE_AGY_STATE/conversations/<id>.json  a conversation's cwd, turns, running usage
    $FAKE_AGY_STATE/queue/<key>/*.json       scripted turns in name order; `key` is the turn's
                                             CLUSTER_SESSION (its environment), else `_any`

What it reads, as the real one: the message as `-p=<message>` or, with `--input-format
stream-json`, the first stdin line `{"event": "user", "message": {"content": "<text>"}}` (a
bare `-p` is refused: "flag needs an argument: -p"), `--output-format stream-json`, `--agent
<name>` (`<cwd>/.agents/agents/<name>.md` must exist), `--conversation <id>` (must exist),
`<cwd>/.agents/hooks.json` (`{group: {event: [{matcher, hooks: [{command, timeout}]}]}}`). A
hook runs with `/bin/sh -c`, the turn's environment, cwd `<cwd>/.agents`, the payload on stdin;
its stdout `{"decision": "deny", "reason"}` blocks the call; ANY other outcome (exit 2, a
crash, no JSON, a timeout) lets it run (fail open, as the real CLI). An allowed `run_command`
runs its `CommandLine` with /bin/sh in the tree, in its own session (a SIGTERM to the CLI
leaves it running, as the real one: probed); an allowed `write_file`/`edit_file` writes the
scripted `files`. PostToolUse hooks get `result`. Usage in `result.usage` is the conversation's
running total; each turn's model step comes first, a `step_update` `agent_response` with
the turn's usage (so a hang has reported it). SIGTERM/SIGINT: exit at once (130).

A turn (all keys optional): {"tools": [{"name", "args", "files": {path: text}}],
"usage": {input_tokens, output_tokens, thinking_tokens, cache_read_tokens} (this turn's),
"text": "...", "fail": "<result error>", "stderr_fail": "<stderr, exit 1 before init>",
"hang": true, "write": {path: text}, "shell": [command] (written or run without any hook:
a tamper)}.
"""

import json
import os
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path

STATE_ENV = "FAKE_AGY_STATE"
VERSION = "1.5.25"
DEFAULT_USAGE = {"input_tokens": 1000, "output_tokens": 40, "thinking_tokens": 10,
                 "cache_read_tokens": 300}
FIELDS = ("input_tokens", "output_tokens", "thinking_tokens", "cache_read_tokens")
EFFORTS = ("low", "medium", "high", "xhigh", "max")
VALUED = ("--output-format", "--input-format", "--agent", "--log-file", "--model", "--effort",
          "--conversation")
SWITCHES = ("--dangerously-skip-permissions",)


def _state() -> Path:
    d = Path(os.environ[STATE_ENV])
    d.mkdir(parents=True, exist_ok=True)
    return d


def _append(path: Path, obj: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as f:
        f.write(json.dumps(obj) + "\n")


def _emit(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def _take(state: Path) -> dict:
    for key in (os.environ.get("CLUSTER_SESSION") or "", "_any"):
        d = state / "queue" / key
        if key and d.is_dir():
            for f in sorted(d.glob("*.json")):
                turn = json.loads(f.read_text())
                f.unlink()
                return turn
    return {}


def parse(argv: list[str]) -> dict:
    out: dict = {}
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "-p" or a == "--print":
            raise SystemExit(_usage_error(f"flag needs an argument: {a}"))
        if a.startswith("-p="):
            out["prompt"] = a[3:]
        elif a in VALUED:
            if i + 1 >= len(argv):
                raise SystemExit(_usage_error(f"flag needs an argument: {a}"))
            out[a] = argv[i + 1]
            i += 1
        elif a in SWITCHES:
            out[a] = True
        else:
            raise SystemExit(_usage_error(f"unknown flag: {a}"))
        i += 1
    return out


def _usage_error(text: str) -> int:
    print(text, file=sys.stderr)
    return 2


def run_hooks(state: Path, cwd: str, event: str, payload: dict) -> str | None:
    """The deny reason, if a hook denied"""
    path = Path(cwd) / ".agents" / "hooks.json"
    try:
        groups = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    reason = None
    for group in groups.values() if isinstance(groups, dict) else ():
        for entry in (group or {}).get(event, []):
            if entry.get("matcher", "*") not in ("*", "", payload["toolCall"]["name"]):
                continue
            for h in entry.get("hooks", []):
                try:
                    p = subprocess.run(["/bin/sh", "-c", h["command"]],
                                       input=json.dumps(payload), capture_output=True,
                                       text=True, cwd=str(Path(cwd) / ".agents"),
                                       timeout=h.get("timeout", 60))
                    rc, out, err = p.returncode, p.stdout, p.stderr
                except subprocess.TimeoutExpired:
                    rc, out, err = None, "", "timeout"
                decision = None
                try:
                    decision = json.loads(out)
                except ValueError:
                    pass
                denied = isinstance(decision, dict) and decision.get("decision") == "deny"
                _append(state / "hooks.jsonl", {
                    "event": event, "tool": payload["toolCall"]["name"], "rc": rc, "out": out,
                    "err": err, "denied": denied, "payload": payload})
                if denied and reason is None and isinstance(decision, dict):
                    reason = str(decision.get("reason") or "")
    return reason


def turn(argv: list[str]) -> int:
    state = _state()
    try:
        opts = parse(argv)
    except SystemExit as e:
        return int(e.code or 2)
    cwd = os.getcwd()
    if opts.get("--input-format") == "stream-json":
        line = sys.stdin.readline()
        try:
            msg = json.loads(line)
        except ValueError:
            return _usage_error("failed to decode stream input")
        content = (msg.get("message") or {}).get("content") if isinstance(msg, dict) else None
        if not isinstance(msg, dict) or msg.get("event") != "user" or not content:
            return _usage_error('stream input "user" message has no content')
        opts["prompt"] = content
    _append(state / "calls.jsonl", {"argv": argv, "cwd": cwd, "prompt": opts.get("prompt"),
                                    "session": os.environ.get("CLUSTER_SESSION"),
                                    "no_update": os.environ.get("AGY_CLI_DISABLE_AUTO_UPDATE")})
    if "prompt" not in opts:
        return _usage_error("no prompt")
    if opts.get("--effort") and opts["--effort"] not in EFFORTS:
        return _usage_error(f"invalid effort {opts['--effort']}")
    agent = opts.get("--agent")
    if agent and not (Path(cwd) / ".agents" / "agents" / f"{agent}.md").is_file():
        print(f"agent {agent!r} not found", file=sys.stderr)
        return 1
    script = _take(state)
    if script.get("stderr_fail"):
        print(script["stderr_fail"], file=sys.stderr)
        return 1
    convs = state / "conversations"
    convs.mkdir(exist_ok=True)
    cid = opts.get("--conversation")
    if cid:
        path = convs / f"{cid}.json"
        if not path.is_file():
            print(f"conversation {cid} not found", file=sys.stderr)
            return 1
        conv = json.loads(path.read_text())
    else:
        cid = str(uuid.uuid4())
        conv = {"cwd": cwd, "turns": 0, "usage": dict.fromkeys(FIELDS, 0)}
    path = convs / f"{cid}.json"
    _emit({"event": "init", "conversation_id": cid,
           "init": {"model": opts.get("--model") or "gemini-fake", "cwd": cwd, "agent": agent,
                    "permission_mode": "always-proceed" if "--dangerously-skip-permissions"
                    in opts else "default", "tools": ["run_command", "write_to_file"]}})
    # the model's step comes first and carries its usage (the real one: one `agent_response`
    # step per model call, `DONE` with this step's usage; `result.usage` is the running total)
    used = script.get("usage") or DEFAULT_USAGE
    _emit({"event": "step_update", "step_update": {
        "conversation_id": cid, "step_index": 0, "state": "DONE",
        "step_type": "agent_response", "usage": {**dict.fromkeys(FIELDS, 0), **used}}})
    step = 1
    for k, tool in enumerate(script.get("tools") or []):
        name, args = tool["name"], tool.get("args") or {}
        call = {"name": name, "args": args, "id": f"call_{k}"}
        payload = {"hookEventName": "PreToolUse", "conversationId": cid, "cwd": cwd,
                   "rootConversationId": cid, "stepIdx": step, "toolCall": call,
                   "modelName": "gemini-fake", "lastUserInput": opts["prompt"],
                   "transcriptPath": str(state / "transcripts" / f"{cid}.jsonl"),
                   "workspacePaths": [cwd]}
        reason = run_hooks(state, cwd, "PreToolUse", payload)
        info: dict = {"name": name, "parameters": args}
        if reason is not None:
            info["error"] = {"type": "TOOL_ERROR",
                             "message": f"tool call denied by pre-tool hook: {reason}"}
            _emit({"event": "step_update", "step_update": {
                "conversation_id": cid, "step_index": step, "state": "ERROR",
                "step_type": "tool", "tool_name": name, "tool_info": info}})
            step += 1
            continue
        output = ""
        if name == "run_command":  # its own session, as the real one: a stop orphans it
            p = subprocess.Popen(["/bin/sh", "-c", str(args.get("CommandLine", ""))], cwd=cwd,
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                 start_new_session=True)
            out, _ = p.communicate()
            output = f"Command exited with code {p.returncode}.\n\n{out}"
        for f, text in (tool.get("files") or {}).items():
            Path(f).parent.mkdir(parents=True, exist_ok=True)
            Path(f).write_text(text)
        info["output"] = output
        _emit({"event": "step_update", "step_update": {
            "conversation_id": cid, "step_index": step, "state": "DONE", "step_type": "tool",
            "tool_name": name, "tool_info": info}})
        run_hooks(state, cwd, "PostToolUse", {**payload, "hookEventName": "PostToolUse",
                                              "result": output, "error": ""})
        step += 1
    for f, text in (script.get("write") or {}).items():
        Path(f).write_text(text)
    for command in script.get("shell") or ():
        subprocess.run(["/bin/sh", "-c", command], cwd=cwd, check=True)
    if script.get("hang"):
        while True:
            time.sleep(0.2)
    conv["usage"] = {k: conv["usage"].get(k, 0) + int(used.get(k, 0)) for k in FIELDS}
    conv["turns"] += 1
    path.write_text(json.dumps(conv))
    result = {"conversation_id": cid, "num_turns": conv["turns"], "usage": conv["usage"],
              "duration_seconds": 0.1}
    if script.get("fail"):
        _emit({"event": "result", "result": {**result, "status": "ERROR", "response": "",
                                              "error": script["fail"]}})
        return 1
    _emit({"event": "result", "result": {**result, "status": "SUCCESS",
                                          "response": script.get("text", "ok") + "\n"}})
    return 0


def _on_signal(_sig, _frame) -> None:
    os._exit(130)


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args == ["--version"]:
        print(VERSION)
        return 0
    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)
    return turn(args)


class FakeAgy:
    """The test's handle on the fake's state"""

    def __init__(self, state_dir: Path):
        self.state = state_dir
        self.state.mkdir(parents=True, exist_ok=True)

    def queue(self, key: str = "_any", **turn) -> None:
        d = self.state / "queue" / key
        d.mkdir(parents=True, exist_ok=True)
        n = len(list(d.glob("*.json")))
        (d / f"{n:04d}.json").write_text(json.dumps(turn))

    def _lines(self, name: str) -> list[dict]:
        path = self.state / name
        return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []

    def calls(self) -> list[dict]:
        return self._lines("calls.jsonl")

    def hook_runs(self) -> list[dict]:
        return self._lines("hooks.jsonl")
