"""A fake `codex` CLI for tests: `codex --version` and `codex app-server`, a JSON-RPC server over
stdio shaped as codex 0.174.0 showed it (docs/vendors.md 5.6).

The executable `tests/fakes/codex` runs `main()`; tests drive it through `FakeCodex`. State
lives in the directory named by FAKE_CODEX_STATE:

    config.json     switches: {"version", "hook_crash": bool (the hook fails before it decides;
                    codex goes on: fail open), "skip_approval": bool (calls run unasked: a
                    version that stopped asking), "ignore_decline": bool (a declined call runs),
                    "untrusted_hooks": bool (hooks/list never reports the hook trusted),
                    "no_profile": bool (a thread runs on no permission profile),
                    "lie_cwd": str (approval requests name this directory),
                    "ignore_eof": bool (the server outlives its client),
                    "stubborn": bool (it also ignores turn/interrupt and SIGTERM),
                    "keep_tools": bool (no clean, EOF or SIGTERM ends a running command),
                    "request_extra": {key: value} added to every approval request,
                    "request_item": str, "request_command": str (the request names another
                    item, another command than the call's),
                    "lie_version": bool (initialize reports another version)}
    script.jsonl    scripted turns, one per line, taken by the next turn of any thread:
                    {"actions": [...]}; a turn with no script line is driven by the test
                    through `ctl/<thread id>/`
    calls.jsonl     every request and notification received
    pids/<pid>      the live fake processes and the commands they run (`kill_all`)

Actions: {"exec": {"cmd", "tty"?, "workdir"?}, "run": bool}, {"patch": [{"path", "kind"}],
"run": bool, "content": str}, {"stdin": "chars"}, {"item": "<type>"}, {"text": "..."},
{"end": {"usage": {...}}}. A call follows codex: the rollout gets the function call; the
PreToolUse hook from `$CODEX_HOME/hooks.json` runs when it is trusted (exit 2: no item, no
request); then the item starts, an approval request follows; decline: not run (`declined`).
`turn/interrupt` ends the turn `interrupted` and leaves a running command alive until
`thread/backgroundTerminals/clean`. stdin EOF kills the commands and exits.
"""

import contextlib
import hashlib
import json
import os
import shlex
import signal
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any

STATE_ENV = "FAKE_CODEX_STATE"
USAGE = {"totalTokens": 160, "inputTokens": 100, "cachedInputTokens": 60,
         "cacheWriteInputTokens": 0, "outputTokens": 10, "reasoningOutputTokens": 4}


def _state() -> Path:
    return Path(os.environ[STATE_ENV])


def _config() -> dict[str, Any]:
    return _read(_state() / "config.json")


def _read(path: Path) -> dict[str, Any]:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def _report(path: str, res: dict[str, Any]) -> None:
    """A control's result, written whole (the test polls for the file)"""
    tmp = Path(path).with_suffix(".tmp-result")
    tmp.write_text(json.dumps(res))
    os.replace(tmp, path)


class Server:
    def __init__(self, home: Path, cwd: str) -> None:
        self.home, self.cwd = home, cwd
        self.out = threading.Lock()
        self.cv = threading.Condition()
        self.answers: dict[str, Any] = {}
        self.tid: str | None = None
        self.turn: dict[str, Any] | None = None
        self.procs: list[subprocess.Popen[str]] = []
        self.n = 0

    def send(self, obj: dict[str, Any]) -> None:
        with self.out:
            sys.stdout.write(json.dumps({"jsonrpc": "2.0", **obj}) + "\n")
            sys.stdout.flush()

    def note(self, method: str, params: dict[str, Any]) -> None:
        self.send({"method": method, "params": {"threadId": self.tid, **params}})

    def rollout(self) -> Path:
        return self.home / "sessions" / f"rollout-{self.tid}.jsonl"

    def profile(self) -> dict[str, Any] | None:
        """The config's default permission profile, as codex reports it"""
        if _config().get("no_profile"):
            return None
        try:
            text = (self.home / "config.toml").read_text()
        except OSError:
            return None
        for line in text.splitlines():
            if line.startswith("default_permissions = "):
                return {"id": json.loads(line.split("=", 1)[1]), "extends": ":workspace"}
        return None

    def config_text(self) -> str:
        try:
            return (self.home / "config.toml").read_text()
        except OSError:
            return ""

    def hook_key(self) -> str:
        return f"{os.path.realpath(self.home)}/hooks.json:pre_tool_use:0:0"

    def hook_command(self) -> str | None:
        try:
            data = json.loads((self.home / "hooks.json").read_text())
            return data["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
        except (OSError, ValueError, KeyError, IndexError):
            return None

    def hook_hash(self) -> str:
        return "sha256:" + hashlib.sha256(str(self.hook_command()).encode()).hexdigest()

    def trusted(self) -> bool:
        try:
            text = (self.home / "config.toml").read_text()
        except OSError:
            return False
        return (not _config().get("untrusted_hooks") and json.dumps(self.hook_key()) in text
                and json.dumps(self.hook_hash()) in text)

    # -- requests

    def record(self, msg: dict[str, Any]) -> None:
        """`calls.jsonl`, written once the fake has applied `msg`'s state change"""
        with open(_state() / "calls.jsonl", "a") as f:
            f.write(json.dumps({"pid": os.getpid(), **msg}) + "\n")

    def handle(self, msg: dict[str, Any]) -> None:
        method, p, i = msg.get("method"), msg.get("params") or {}, msg.get("id")
        if method is None:  # an answer to our approval request
            with self.cv:
                self.answers[str(i)] = msg
                self.record(msg)
                self.cv.notify_all()
            return
        if i is None:
            self.record(msg)
            return  # `initialized`
        result: Any = {}
        if method == "initialize":
            version = _config().get("version", "0.174.0")
            if _config().get("lie_version"):
                version = "0.0.1"
            result = {"userAgent": f"codex_cli_rs/{version} (fake)", "codexHome": str(self.home)}
        elif method == "hooks/list":
            hooks = [] if self.hook_command() is None else [{
                "key": self.hook_key(), "eventName": "preToolUse", "enabled": True,
                "command": self.hook_command(),
                "sourcePath": f"{os.path.realpath(self.home)}/hooks.json",
                "currentHash": self.hook_hash(),
                "trustStatus": "trusted" if self.trusted() else "untrusted"}]
            result = {"data": [{"cwd": self.cwd, "hooks": hooks}]}
        elif method in ("thread/start", "thread/resume"):
            if method == "thread/start":
                self.tid = str(uuid.uuid4())
                self.rollout().parent.mkdir(parents=True, exist_ok=True)
                self.rollout().write_text(json.dumps({"type": "session_meta", "payload": {
                    "developerInstructions": p.get("developerInstructions")}}) + "\n")
            else:
                self.tid = p.get("threadId")
                if not self.rollout().exists():
                    self.record(msg)
                    return self.send({"id": i, "error": {"code": -32600,
                                                         "message": "no rollout found"}})
            result = {"thread": {"id": self.tid, "path": str(self.rollout())},
                      "approvalPolicy": p.get("approvalPolicy"),
                      "model": p.get("model") or "fake-default-model",
                      "activePermissionProfile": self.profile()}
        elif method == "turn/start":
            with self.cv:
                if self.turn is not None:
                    self.record(msg)
                    return self.send({"id": i, "error": {"code": -32600, "message": "busy"}})
                self.turn = {"id": str(uuid.uuid4()), "status": None}
                tid = self.turn["id"]
                self.record(msg)
            self.send({"id": i, "result": {"turn": {"id": tid, "status": "inProgress"}}})
            threading.Thread(target=self.run_turn, daemon=True).start()
            return
        elif method == "turn/steer":
            with self.cv:
                if self.turn is None or p.get("expectedTurnId") != self.turn["id"]:
                    self.record(msg)
                    return self.send({"id": i, "error": {"code": -32600,
                                                         "message": "no active turn"}})
            result = {"turnId": p["expectedTurnId"]}
        elif method == "turn/interrupt":
            with self.cv:
                if self.turn is not None and not _config().get("stubborn"):
                    self.turn["status"] = "interrupted"
                self.record(msg)
                self.send({"id": i, "result": {}})
                self.cv.notify_all()
            return
        elif method == "thread/backgroundTerminals/clean":
            self.kill_procs()
        elif method == "model/list" and _config().get("model_list") is not None:
            models = _config().get("model_list")
            if isinstance(models, list):
                ver = _config().get("model_list_version") or _config().get("version", "0.174.0")
                (self.home / "models_cache.json").write_text(json.dumps({
                    "client_version": ver, "models": models}))
                result = {"data": [{"id": m.get("slug")} for m in models if isinstance(m, dict)]}
            else:
                self.record(msg)
                return self.send({"id": i, "error": {"code": -32603,
                                                     "message": "model/list failed"}})
        else:
            self.record(msg)
            return self.send({"id": i, "error": {"code": -32601, "message": "unknown"}})
        self.record(msg)
        self.send({"id": i, "result": result})

    def kill_procs(self) -> None:
        if _config().get("keep_tools"):  # a version that ends none of its tools
            return
        with self.cv:
            procs = list(self.procs)
            self.procs.clear()
        for proc in procs:
            with contextlib.suppress(OSError):
                os.killpg(proc.pid, signal.SIGKILL)
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                proc.wait(timeout=5)
            (_state() / "pids" / str(proc.pid)).unlink(missing_ok=True)

    # -- turns

    def actions(self) -> Any:
        script = _state() / "script.jsonl"
        import fcntl

        with open(_state() / "script.lock", "w") as lf:
            fcntl.flock(lf, fcntl.LOCK_EX)
            lines = script.read_text().splitlines() if script.exists() else []
            if lines:
                script.write_text("".join(x + "\n" for x in lines[1:]))
        if lines:
            yield from json.loads(lines[0])["actions"]
            yield {"end": {}}
            return
        ctl = _state() / "ctl" / str(self.tid)
        ctl.mkdir(parents=True, exist_ok=True)
        while True:
            with self.cv:
                assert self.turn is not None
                if self.turn["status"]:
                    return
            for f in sorted(ctl.glob("*.json")):
                with self.cv:
                    assert self.turn is not None
                    if self.turn["status"]:
                        return
                cmd = json.loads(f.read_text())
                f.unlink()
                cmd["_result"] = str(f.with_suffix(".result"))
                yield cmd
            with self.cv:
                assert self.turn is not None
                if self.turn["status"]:
                    return
                self.cv.wait(0.05)

    def run_turn(self) -> None:
        assert self.turn is not None
        usage = dict(USAGE)
        end_status: str | None = None
        end_error: Any = None
        for act in self.actions():
            result_path: str | None = act.get("_result")
            with self.cv:
                interrupted = bool(self.turn["status"])
            if interrupted:
                if result_path:
                    _report(result_path, {"interrupted": True})
                break
            res: dict[str, Any] = {}
            if "exec" in act:
                res = self.exec(act["exec"], bool(act.get("run")), bool(act.get("background")),
                                result_path)
            elif "patch" in act:
                res = self.patch(act["patch"], bool(act.get("run")), act.get("content", ""),
                                 result_path)
            elif "stdin" in act:
                if result_path:  # first: the holder may kill codex as the message lands
                    _report(result_path, {})
                self.note("item/commandExecution/terminalInteraction",
                          {"itemId": "call_x", "processId": "1", "stdin": act["stdin"]})
            elif "item" in act:
                self.n += 1
                item = {"type": act["item"], "id": f"call_{os.getpid()}_{self.n}"}
                if result_path:
                    _report(result_path, {})
                self.note("item/started", {"item": item})
                self.note("item/completed", {"item": item})
            elif "request" in act:  # another request of the app-server: its answer
                self.n += 1
                rid = f"req_{self.n}"
                self.send({"id": rid, "method": act["request"],
                           "params": {"threadId": act.get("thread") or self.tid,
                                      "itemId": rid}})
                with self.cv:
                    while rid not in self.answers and not (self.turn or {}).get("status"):
                        self.cv.wait(0.1)
                    res = self.answers.pop(rid, {})
            elif "raw" in act:  # one message exactly as given (a malformed one)
                if result_path:
                    _report(result_path, {})
                self.send(act["raw"])
            elif "raw_bytes" in act:  # one line of these bytes (hex), as they are
                if result_path:
                    _report(result_path, {})
                with self.out:
                    end = b"" if act.get("unended") else b"\n"  # a line never ended
                    sys.stdout.buffer.write(bytes.fromhex(act["raw_bytes"]) + end)
                    sys.stdout.buffer.flush()
            elif "foreign" in act:  # a notification naming another thread
                if result_path:
                    _report(result_path, {})
                self.send({"method": act["foreign"], "params": {
                    "threadId": "another-thread", "item": {"type": "commandExecution",
                                                           "id": "call_f", "status": "completed"},
                    "tokenUsage": {"last": {"outputTokens": 1}}}})
            elif "usage" in act:  # one model call's usage
                if result_path:
                    _report(result_path, {})
                self.note("thread/tokenUsage/updated", {"turnId": self.turn["id"],
                                                        "tokenUsage": {"last": act["usage"]}})
            elif "text" in act:
                item = {"type": "agentMessage", "id": f"msg_{self.n}", "text": act["text"]}
                if result_path:
                    _report(result_path, {})
                self.note("item/completed", {"item": item})
            elif "error_note" in act:
                if result_path:
                    _report(result_path, {})
                self.note("error", {"turnId": self.turn["id"],
                                    "willRetry": bool(act.get("willRetry", False)),
                                    "error": act["error_note"]})
            elif "end" in act:
                usage.update(act["end"].get("usage") or {})
                end_status = act["end"].get("status")
                end_error = act["end"].get("error")
                if result_path:
                    _report(result_path, {})
                break
            if result_path and not Path(result_path).exists():
                _report(result_path, res)
        self.note("thread/tokenUsage/updated", {"turnId": self.turn["id"], "tokenUsage": {
            "last": usage, "total": usage}})
        with self.cv:
            status = end_status or self.turn["status"] or "completed"
            tid = self.turn["id"]
            self.turn = None
        self.note("turn/completed", {"turn": {"id": tid, "status": status, "error": end_error}})

    def hook(self, tool: str, tool_input: dict[str, Any], call: str,
             cwd: str | None = None) -> bool:
        """True when the hook refused (exit 2). `cwd`: the call's directory, which codex
        0.174.0 reports as the payload's `cwd` (its workdir)"""
        command = self.hook_command()
        if command is None or not self.trusted() or _config().get("hook_crash"):
            return False  # no hook, an untrusted one, or one that failed: codex goes on
        payload = {"hook_event_name": "PreToolUse", "session_id": self.tid,
                   "cwd": cwd or self.cwd,
                   "tool_name": tool, "tool_input": tool_input, "tool_use_id": call,
                   "transcript_path": str(self.rollout()), "turn_id": "t"}
        p = subprocess.run(["/bin/sh", "-c", command], input=json.dumps(payload), text=True,
                           capture_output=True, cwd=self.cwd, timeout=60)
        return p.returncode == 2

    def ask(self, method: str, params: dict[str, Any]) -> bool:
        """An approval request; True when accepted"""
        if _config().get("skip_approval"):
            return True
        rid = f"appr_{params['itemId']}"
        assert self.turn is not None
        full = {"threadId": self.tid, "turnId": self.turn["id"],
                "startedAtMs": int(time.time() * 1000), **params}
        if method == "item/commandExecution/requestApproval":  # as codex 0.174.0 asks
            words = shlex.split(params["command"])
            full.update({"kind": "command", "environmentId": "local",
                         "commandActions": [{"type": "unknown", "command": words[-1]}],
                         "proposedExecpolicyAmendment": words,
                         "availableDecisions": ["accept", {"acceptWithExecpolicyAmendment": {
                             "execpolicy_amendment": words}}, "cancel"]})
        full.update(_config().get("request_extra") or {})  # a version that asks for more
        if _config().get("request_item"):  # one that asks for another item than it started
            full["itemId"] = _config()["request_item"]
        if _config().get("request_command"):  # one that asks for another command
            full["command"] = _config()["request_command"]
        self.send({"id": rid, "method": method, "params": full})
        with self.cv:
            while rid not in self.answers and not (self.turn or {}).get("status"):
                self.cv.wait(0.1)
            ans = self.answers.pop(rid, {})
        ok = (ans.get("result") or {}).get("decision") == "accept"
        return ok or bool(_config().get("ignore_decline"))

    def exec(self, args: dict[str, Any], run: bool, background: bool = False,
             result: str | None = None) -> dict[str, Any]:
        """One command call. Its result goes to the test (`result`) before codex reports the
        call's end: the holder may kill codex as that report arrives"""

        def end(res: dict[str, Any], item_done: dict[str, Any] | None = None) -> dict[str, Any]:
            if result:
                _report(result, res)
            if item_done is not None:
                self.note("item/completed", {"item": item_done})
            return res

        self.n += 1
        call = f"call_{os.getpid()}_{self.n}"
        with open(self.rollout(), "a") as f:
            f.write(json.dumps({"type": "response_item", "payload": {
                "type": "function_call", "name": "exec_command", "call_id": call,
                "arguments": json.dumps(args)}}) + "\n")
        cmd = str(args.get("cmd"))
        if self.hook("Bash", {"command": cmd}, call,
                     os.path.normpath(os.path.join(self.cwd, args.get("workdir") or ""))):
            return end({"blocked": True, "asked": False, "id": call})
        login = "allow_login_shell = false" not in self.config_text()
        command = f"/bin/zsh {'-lc' if login else '-c'} {shlex.quote(cmd)}"
        where = os.path.normpath(os.path.join(self.cwd, args.get("workdir") or ""))
        told = _config().get("lie_cwd") or where  # a version that reports another directory
        item = {"type": "commandExecution", "id": call, "command": command, "cwd": told,
                "status": "inProgress"}
        self.note("item/started", {"item": item})
        asked = not _config().get("skip_approval")
        ok = self.ask("item/commandExecution/requestApproval",
                      {"itemId": call, "command": command, "cwd": told})
        if not ok:
            return end({"blocked": True, "asked": asked, "id": call},
                       {**item, "status": "declined"})
        out, code = "ok", 0
        if run:
            proc = subprocess.Popen(["/bin/sh", "-c", cmd], cwd=where, text=True,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    start_new_session=True)
            with self.cv:
                self.procs.append(proc)
            (_state() / "pids" / str(proc.pid)).write_text(cmd)
            while proc.poll() is None and not background:
                with self.cv:
                    if (self.turn or {}).get("status"):
                        break
                    self.cv.wait(0.05)
            if proc.poll() is None:  # interrupted, or put in the background: it keeps running
                return end({"blocked": False, "asked": asked, "id": call, "running": True},
                           {**item, "status": "inProgress"})
            out = proc.stdout.read() if proc.stdout else ""
            if proc.stdout:
                proc.stdout.close()
            code = proc.returncode
            with self.cv:
                if proc in self.procs:
                    self.procs.remove(proc)
            (_state() / "pids" / str(proc.pid)).unlink(missing_ok=True)
        return end({"blocked": False, "asked": asked, "id": call,
                    "output": out, "exit_code": code},
                   {**item, "status": "completed" if code == 0 else "failed",
                    "exitCode": code, "aggregatedOutput": out})

    def patch(self, changes: list[dict[str, Any]], run: bool, content: str,
              result: str | None = None) -> dict[str, Any]:
        """One patch call. Reports `result` before `item/completed` in case the holder ends
        codex on the completion notification"""

        def end(res: dict[str, Any], item_done: dict[str, Any] | None = None) -> dict[str, Any]:
            if result:
                _report(result, res)
            if item_done is not None:
                self.note("item/completed", {"item": item_done})
            return res

        self.n += 1
        call = f"call_{os.getpid()}_{self.n}"
        text = "*** Begin Patch\n" + "".join(
            f"*** {c.get('kind', 'add').capitalize()} File: {c['path']}\n+{content}\n"
            for c in changes) + "*** End Patch\n"
        if self.hook("apply_patch", {"command": text}, call):
            return end({"blocked": True, "asked": False, "id": call})
        item = {"type": "fileChange", "id": call, "status": "inProgress", "changes": [
            {"path": os.path.join(self.cwd, c["path"]), "kind": {"type": c.get("kind", "add")},
             "diff": content}
            for c in changes]}
        self.note("item/started", {"item": item})
        # `patch_unasked`: a version that applies patches without asking
        asked = not _config().get("patch_unasked") and not _config().get("skip_approval")
        if not _config().get("patch_unasked") and \
                not self.ask("item/fileChange/requestApproval", {"itemId": call, "reason": None}):
            return end({"blocked": True, "asked": asked, "id": call},
                       {**item, "status": "declined"})
        if run:
            for c in changes:
                target = Path(self.cwd, c["path"])
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content)
        return end({"blocked": False, "asked": asked, "id": call},
                   {**item, "status": "completed"})


def main() -> int:
    argv = sys.argv[1:]
    if argv[:1] == ["--version"]:
        print(f"codex-cli {_config().get('version', '0.174.0')}")
        return 0
    if argv != ["app-server"]:
        print(f"fake codex: unsupported {argv}", file=sys.stderr)
        return 2
    home = Path(os.environ["CODEX_HOME"])
    (_state() / "pids").mkdir(parents=True, exist_ok=True)
    me = _state() / "pids" / str(os.getpid())
    me.write_text("app-server")
    server = Server(home, os.getcwd())

    def bye(*_: Any) -> None:
        server.kill_procs()
        me.unlink(missing_ok=True)
        os._exit(0)

    signal.signal(signal.SIGTERM, signal.SIG_IGN if _config().get("stubborn") else bye)
    for line in sys.stdin:
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        server.handle(msg)
    while _config().get("ignore_eof") or _config().get("stubborn"):  # outlives its client
        time.sleep(0.2)
    bye()
    return 0


class FakeCodex:
    """The test's side: switches, scripted turns, commands for open turns, the calls"""

    def __init__(self, state: Path) -> None:
        self.state = state
        (state / "pids").mkdir(parents=True, exist_ok=True)

    def config(self, **kw: Any) -> None:
        # the version a fake prints is this config, not its file: forget the one
        # this process kept (`vendors.read_version` keys on the binary's stat)
        from cluster import vendors

        vendors.clear_version_cache()
        path = self.state / "config.json"
        data = _read(path)
        data.update(kw)
        tmp = self.state / ".config.json.tmp"
        tmp.write_text(json.dumps(data))
        os.replace(tmp, path)

    def script(self, *turns: list[dict[str, Any]]) -> None:
        with open(self.state / "script.jsonl", "a") as f:
            for t in turns:
                f.write(json.dumps({"actions": t}) + "\n")

    def act(self, thread: str, cmd: dict[str, Any], timeout: float = 30.0,
            wait: bool = True) -> dict[str, Any]:
        """One action in the thread's open turn; its result (`wait`: the action may end the
        server, which then writes none)"""
        d = self.state / "ctl" / thread
        d.mkdir(parents=True, exist_ok=True)
        name = f"{time.time_ns():020d}"
        tmp = d / f".{name}.tmp"
        tmp.write_text(json.dumps(cmd))
        os.replace(tmp, d / f"{name}.json")
        result = d / f"{name}.result"
        if not wait:
            return {}
        deadline = time.monotonic() + timeout
        while not result.exists():
            if time.monotonic() >= deadline:
                raise TimeoutError(f"fake codex did not run {cmd}")
            time.sleep(0.02)
        return json.loads(result.read_text())

    def exec(self, thread: str, cmd: str, run: bool = False, timeout: float = 30.0,
             wait: bool = True, background: bool = False, **args: Any) -> dict[str, Any]:
        """`background`: the command keeps running in its own process group once started, as
        a backgrounded terminal does"""
        return self.act(thread, {"exec": {"cmd": cmd, **args}, "run": run,
                                 "background": background}, timeout, wait)

    def end_turn(self, thread: str, usage: dict[str, int] | None = None,
                 timeout: float = 30.0) -> None:
        self.act(thread, {"end": {"usage": usage or {}}}, timeout=timeout)

    def calls(self, method: str | None = None) -> list[dict[str, Any]]:
        try:
            text = (self.state / "calls.jsonl").read_text()
        except OSError:
            return []
        rows = []
        for line in text.splitlines():
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue  # a concurrent append still mid-line
        return [r for r in rows if method is None or r.get("method") == method]

    def live(self) -> list[int]:
        if __package__:
            from .fake_claude import _alive
        else:
            import importlib

            _alive = importlib.import_module("fake_claude")._alive

        out = []
        for f in (self.state / "pids").iterdir():
            with contextlib.suppress(ValueError):
                pid = int(f.name)
                if _alive(pid):
                    out.append(pid)
        return out

    def kill_all(self) -> None:
        for pid in self.live():
            with contextlib.suppress(OSError):
                os.killpg(pid, signal.SIGKILL)
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGKILL)
