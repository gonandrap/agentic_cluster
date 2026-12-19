"""A fake `agy` CLI for tests: `agy --version` and `agy acp --gemini-dir <G>`, an ACP server over
stdio shaped as agy 1.5.27 showed it (docs/vendors.md 4.4).

The executable `tests/fakes/agy` runs `main()`; tests drive it through `FakeAgy`. State lives in
the directory named by FAKE_AGY_STATE:

    config.json     switches: {"version", "agent_version" (what `initialize` reports, when it
                    differs from `--version`), "hook_crash": bool (the hook fails before it decides;
                    agy goes on, as it does when a hook fails: fail open),
                    "hook_timeout": float (agy's hook timeout, seconds: agy kills a hook
                    still running then and goes on, fail open, as agy 1.5.27 does at 30 s;
                    default 60),
                    "skip_permission": bool (tools run without a permission request: a
                    version that stopped asking),
                    "no_load_session": bool, "ignore_deny" / "ignore_reject": bool (a
                    version that runs a call the hook denied or the client rejected),
                    "acp_prefix": str (call ids over ACP are `<prefix>:<id>`, the hook's
                    `<id>`: a sub-agent's call), "hang": bool (ignores SIGTERM, a cancel
                    and the end of its stdin), "unhooked": [tool names] (tools agy runs
                    without asking the hook or the client: `manage_task` on agy 1.6.0),
                    "task_shape": "plain" (a background command's id is `task-<n>`, not
                    agy 1.6.0's `<conversation id>/task-<n>`)}
    script.jsonl    scripted turns, one per line, taken by the next prompt of any session:
                    {"actions": [...]}; a prompt with no script line opens a turn the test
                    drives through `ctl/<conversation id>/`
    ctl/<conv>/     a test's commands for an open turn (`FakeAgy.tool`, `FakeAgy.end_turn`)
    calls.jsonl     every ACP request and notification received
    pids/<pid>      the live fake processes (`kill_all`)

An action: {"tool": name, "args": {...}, "run": bool, "id": str, "fail_none": bool} (run:
really execute a run_command / write_file / read_file; otherwise "ok"; id: the call's id;
fail_none: the call fails with no output, unasked; background: a run_command that goes to the
background, not run: its output names its new task id, which `{task}` in any later string
argument stands for), {"text": "..."}, {"end": {"usage":
{...}}}, {"raw": {...}} (one message sent as is), {"exit": code} (agy exits mid-turn). Tool
calls follow agy: the PreToolUse hook from `<G>/config/hooks.json` runs first (deny: the call
fails, no permission request); a permission request follows for `force_ask` and for shell and
edit tools; reject or cancel: not run. `session/cancel` kills a running tool and ends the turn
`cancelled`. A prompt arriving mid-turn joins the turn: as agy 1.5.28 does, the open prompt is
answered at once with the turn's usage so far, and the new one carries the rest of the turn.
Conversations live in `<G>/fake-conversations/<id>.json`; `session/load` replays them.
"""

import contextlib
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any

STATE_ENV = "FAKE_AGY_STATE"
MODELS = ("gemini-4-carbon", "gemini-3.8-flash", "gemini-3.1-pro")
KIND = {"run_command": "execute", "write_file": "edit", "edit_file": "edit",
        "read_file": "read"}
USAGE = {"inputTokens": 100, "outputTokens": 10, "cachedReadTokens": 50,
         "cachedWriteTokens": 0, "thoughtTokens": 4, "totalTokens": 160}


def _state() -> Path:
    return Path(os.environ[STATE_ENV])


def _config() -> dict[str, Any]:
    try:
        return json.loads((_state() / "config.json").read_text())
    except (OSError, ValueError):
        return {}


class Server:
    def __init__(self, g: Path, cwd: str) -> None:
        self.g, self.cwd = g, cwd
        self.out = threading.Lock()
        self.answers: dict[str, Any] = {}
        self.cv = threading.Condition()
        self.sid: str | None = None
        self.turn: dict[str, Any] | None = None
        self.proc: subprocess.Popen[str] | None = None
        self.n = 0
        self.deferred: list[dict[str, Any]] = []
        self.tasks: list[str] = []  # background command ids, in order

    def send(self, obj: dict[str, Any]) -> None:
        with self.out:
            sys.stdout.write(json.dumps({"jsonrpc": "2.0", **obj}) + "\n")
            sys.stdout.flush()

    def update(self, u: dict[str, Any]) -> None:
        self.send({"method": "session/update", "params": {"sessionId": self.sid, "update": u}})

    def conv(self, sid: Any) -> Path:
        return self.g / "fake-conversations" / f"{sid}.json"

    def _write_conv(self, sid: Any, data: dict[str, Any]) -> None:
        path = self.conv(sid)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(data))
        os.replace(tmp, path)

    # -- requests

    def record(self, msg: dict[str, Any]) -> None:
        """`calls.jsonl`, written once the fake has taken `msg` (never before a mid-turn prompt
        has answered the running one and joined `self.turn`)"""
        with open(_state() / "calls.jsonl", "a") as f:
            f.write(json.dumps({"pid": os.getpid(), **msg}) + "\n")

    def handle(self, msg: dict[str, Any]) -> None:
        method, params, i = msg.get("method"), msg.get("params") or {}, msg.get("id")
        if method is None:  # an answer to our permission request
            with self.cv:
                self.answers[str(i)] = msg
                self.record(msg)
                self.cv.notify_all()
            return
        if method == "session/cancel":
            if _config().get("hang"):
                self.record(msg)
                return
            with self.cv:
                if self.turn is not None:
                    self.turn["cancelled"] = True
                    if self.proc is not None:
                        with contextlib.suppress(OSError):
                            os.killpg(self.proc.pid, signal.SIGKILL)
                self.record(msg)
                self.cv.notify_all()
            return
        result: Any = {}
        if method == "initialize":
            result = {"protocolVersion": 1, "agentCapabilities": {
                "loadSession": not _config().get("no_load_session")},
                "agentInfo": {"name": "fake", "version": _config().get(
                    "agent_version", _config().get("version", "1.5.27"))}}
        elif method == "session/new":
            self.sid = str(uuid.uuid4())
            self._write_conv(self.sid, {"cwd": params.get("cwd"), "meta": params.get("_meta"),
                                        "prompts": []})
            result = {"sessionId": self.sid}
        elif method == "session/load":
            sid = params.get("sessionId")
            if not self.conv(sid).exists():
                self.record(msg)
                return self.send({"id": i, "error": {"code": -32002,
                                                     "message": f"Session not found: {sid}"}})
            self.sid = sid
            for text in json.loads(self.conv(sid).read_text())["prompts"]:
                self.update({"sessionUpdate": "user_message_chunk",
                             "content": {"type": "text", "text": text}})
            result = {"sessionId": sid}
        elif method == "session/set_config_option":
            key, value = params.get("configId"), params.get("value")
            if (key == "model" and value not in MODELS) or (
                    key == "thought_level" and value not in ("low", "medium", "high")):
                self.record(msg)
                return self.send({"id": i, "error": {"code": -32602,
                                                     "message": f"Unknown {key}: {value}"}})
        elif method == "session/prompt":
            text = "".join(b.get("text", "") for b in params.get("prompt") or [])
            data = json.loads(self.conv(self.sid).read_text())
            data["prompts"].append(text)
            self._write_conv(self.sid, data)
            with self.cv:
                if self.turn is not None:
                    for old in self.turn["ids"]:
                        self.send({"id": old, "result": {"stopReason": "end_turn",
                                                         "usage": self.turn["usage"]}})
                    self.turn.update(ids=[i], usage=dict(USAGE))
                    self.record(msg)
                    return
                self.turn = {"ids": [i], "cancelled": False, "usage": dict(USAGE)}
                self.record(msg)
            threading.Thread(target=self.run_turn, daemon=True).start()
            return
        else:
            self.record(msg)
            return self.send({"id": i, "error": {"code": -32601, "message": "unknown"}})
        self.record(msg)
        self.send({"id": i, "result": result})

    # -- turns

    def actions(self) -> Any:
        """The scripted turn's actions, else the test's commands for this conversation"""
        script = _state() / "script.jsonl"
        lock = _state() / "script.lock"
        with open(lock, "w") as lf:
            import fcntl

            fcntl.flock(lf, fcntl.LOCK_EX)
            lines = script.read_text().splitlines() if script.exists() else []
            if lines:
                script.write_text("".join(x + "\n" for x in lines[1:]))
        if lines:
            yield from json.loads(lines[0])["actions"]
            yield {"end": {}}
            return
        ctl = _state() / "ctl" / str(self.sid)
        ctl.mkdir(parents=True, exist_ok=True)
        while True:
            for f in sorted(ctl.glob("*.json")):
                cmd = json.loads(f.read_text())
                f.unlink()
                cmd["_result"] = str(f.with_suffix(".result"))
                yield cmd
            assert self.turn is not None
            if self.turn["cancelled"]:
                return
            time.sleep(0.05)

    def run_turn(self) -> None:
        assert self.turn is not None
        text = ""
        for act in self.actions():
            if self.turn["cancelled"]:
                break
            if "tool" in act:
                res = self.tool(
                    act["tool"], act.get("args") or {}, bool(act.get("run")),
                    bool(act.get("late")), act.get("id"), bool(act.get("fail_none")),
                    act.get("_result"), child_conv=act.get("child_conv"),
                    spawn_conv=act.get("spawn_conv"),
                    root_conv=act.get("root_conv"), no_prefix=bool(act.get("no_prefix")),
                    skip_permission=act.get("skip_permission"),
                    children=act.get("children"), background=bool(act.get("background")),
                )
                if act.get("_result") and not Path(act["_result"]).exists():
                    _report(act["_result"], res)
            elif "raw" in act:
                if act.get("_result"):  # first: the holder may kill agy as the message lands
                    _report(act["_result"], {})
                self.send(act["raw"])
            elif "exit" in act:
                if act.get("_result"):
                    _report(act["_result"], {})
                (_state() / "pids" / str(os.getpid())).unlink(missing_ok=True)
                os._exit(int(act["exit"]))
            elif "text" in act:
                text += act["text"]
                self.update({"sessionUpdate": "agent_message_chunk",
                             "content": {"type": "text", "text": act["text"]}})
            elif "end" in act:
                with self.cv:
                    end_usage = act["end"].get("usage")
                    if "usage" in act["end"] and end_usage is None:
                        self.turn["usage"] = None
                    elif isinstance(end_usage, dict):
                        if self.turn["usage"] is None:
                            self.turn["usage"] = {}
                        self.turn["usage"].update(end_usage)
                if act.get("_result"):
                    _report(act["_result"], {})
                break
        with self.cv:
            ids, cancelled, usage = self.turn["ids"], self.turn["cancelled"], self.turn["usage"]
            reason = "cancelled" if cancelled else "end_turn"
            res_body: dict[str, Any] = {"stopReason": reason}
            if usage is not None and not _config().get("no_usage"):
                res_body["usage"] = usage
            for i in ids:
                self.send({"id": i, "result": res_body})
            self.turn = None
        time.sleep(0.2)
        for u in self.deferred:  # calls that went async finish after the turn
            self.update(u)
        self.deferred = []

    def hook(self, name: str, args: dict[str, Any], tid: str, *,
             child_conv: str | None = None, root_conv: str | None = None
             ) -> dict[str, Any] | None:
        try:
            hooks = json.loads((self.g / "config" / "hooks.json").read_text())
            command = hooks["cluster"]["PreToolUse"][0]["hooks"][0]["command"]
        except (OSError, ValueError, KeyError, IndexError):
            return None
        conv_id = child_conv or self.sid
        payload: dict[str, Any] = {
            "hookEventName": "PreToolUse", "conversationId": conv_id, "cwd": self.cwd,
            "workspacePaths": [self.cwd], "stepIdx": 1, "lastUserInput": "x",
            "toolCall": {"name": name, "args": args, "id": tid},
            "transcriptPath": str(self.g / "t.jsonl"),
        }
        if root_conv is not None:
            if root_conv != "":
                payload["rootConversationId"] = root_conv
        elif self.sid is not None:
            payload["rootConversationId"] = self.sid
        if _config().get("hook_crash"):
            return None  # the hook failed before it decided (or logged): agy goes on
        try:
            p = subprocess.run(["/bin/sh", "-c", command], input=json.dumps(payload),
                               text=True, capture_output=True, cwd=self.cwd,
                               timeout=float(_config().get("hook_timeout") or 60))
        except subprocess.TimeoutExpired:
            return None  # agy killed the hook (its /bin/sh) at its timeout: it goes on
        try:
            return json.loads(p.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            return None

    def tool(self, name: str, args: dict[str, Any], run: bool, late: bool = False,
             given: str | None = None, fail_none: bool = False,
             result: str | None = None, *, child_conv: str | None = None,
             spawn_conv: str | None = None, root_conv: str | None = None,
             no_prefix: bool = False, skip_permission: bool | None = None,
             children: list[dict[str, Any]] | None = None,
             background: bool = False) -> dict[str, Any]:
        """One tool call. Its result goes to the test (`result`) before agy reports the
        call's end: the holder may kill agy as that report arrives"""
        if self.tasks:
            args = {k: v.replace("{task}", self.tasks[-1]) if isinstance(v, str) else v
                    for k, v in args.items()}

        def end(res: dict[str, Any], update: dict[str, Any] | None) -> dict[str, Any]:
            if result:
                _report(result, res)
            if update is not None:
                self.update(update)
            return res

        self.n += 1
        tid = given or f"call_{os.getpid()}_{self.n}"
        is_invoke = name == "invoke_subagent"
        if child_conv and not no_prefix:
            acp_id = f"{child_conv}:{tid}"
        else:
            prefix = _config().get("acp_prefix")
            acp_id = f"{prefix}:{tid}" if (prefix and not no_prefix) else tid
        base = {"toolCallId": acp_id, "name": name, "args": args, "rawInput": args,
                "kind": KIND.get(name, "other"), "title": name}
        self.update({"sessionUpdate": "tool_call", **base, "status": "in_progress"})
        if fail_none:
            return end({"blocked": True, "reason": "failed", "asked": False},
                       {"sessionUpdate": "tool_call_update", **base, "status": "failed"})
        unhooked = name in (_config().get("unhooked") or ())
        decision = (None if unhooked else
                    self.hook(name, args, tid, child_conv=child_conv, root_conv=root_conv))
        if decision and decision.get("decision") == "deny" and not _config().get("ignore_deny"):
            out = f"tool call denied by pre-tool hook: {decision.get('reason')}"
            return end({"blocked": True, "reason": decision.get("reason"), "asked": False},
                       {"sessionUpdate": "tool_call_update", **base, "status": "failed",
                        "rawOutput": out})
        skip_perm = (_config().get("skip_permission") if skip_permission is None
                     else bool(skip_permission))
        ask = ((decision or {}).get("decision") == "force_ask"
               or base["kind"] in ("execute", "edit")) and not skip_perm and not unhooked
        if ask:
            pid = f"perm_{acp_id}"
            self.update({"sessionUpdate": "tool_call_update", **base, "status": "pending"})
            self.send({"id": pid, "method": "session/request_permission", "params": {
                "sessionId": self.sid, "toolCall": {"sessionUpdate": "tool_call", **base},
                "options": [{"optionId": "allow", "kind": "allow_once"},
                            {"optionId": "deny", "kind": "reject_once"}]}})
            with self.cv:
                while pid not in self.answers and not self.turn["cancelled"]:  # type: ignore
                    self.cv.wait(0.1)
                ans = self.answers.pop(pid, {})
            outcome = (ans.get("result") or {}).get("outcome") or {}
            if outcome.get("optionId") != "allow" and not _config().get("ignore_reject"):
                kind = {"run_command": "command"}.get(name, name)
                return end({"blocked": True, "reason": "permission", "asked": True},
                           {"sessionUpdate": "tool_call_update", **base, "status": "failed",
                            "rawOutput": f'permission check failed for {name} "x": user '
                                         f"denied permission for {kind}(x)"})
        if is_invoke:
            spawned = spawn_conv or f"child-{uuid.uuid4()}"
            final = {"sessionUpdate": "tool_call_update", **base, "status": "completed",
                     "rawOutput": {"conversationId": spawned}}
            res: dict[str, Any] = {"blocked": False, "asked": ask, "conversationId": spawned}
            if children:
                self.update(final)
                child_results = []
                for c in children:
                    if self.turn and self.turn["cancelled"]:
                        break
                    c_res = self.tool(
                        c["tool"], c.get("args") or {}, bool(c.get("run")),
                        bool(c.get("late")), c.get("id"), bool(c.get("fail_none")),
                        None, child_conv=c.get("child_conv") or spawned,
                        root_conv=c.get("root_conv"), no_prefix=bool(c.get("no_prefix")),
                        skip_permission=c.get("skip_permission"),
                    )
                    child_results.append(c_res)
                    if self.turn and isinstance(self.turn.get("usage"), dict):
                        self.turn["usage"]["inputTokens"] = (
                            self.turn["usage"].get("inputTokens", 0) + 25)
                        self.turn["usage"]["outputTokens"] = (
                            self.turn["usage"].get("outputTokens", 0) + 5)
                        self.turn["usage"]["totalTokens"] = (
                            self.turn["usage"].get("totalTokens", 0) + 30)
                res["children"] = child_results
                if result:
                    _report(result, res)
                return res
            if late:
                self.deferred.append(final)
                return end(res, None)
            return end(res, final)
        out, code = "ok", 0
        if background and name == "run_command":
            n = len(self.tasks) + 1
            task = (f"task-{n}" if _config().get("task_shape") == "plain"
                    else f"{self.sid}/task-{n}")
            self.tasks.append(task)
            out = f"Command is running in the background. TaskId: {task}"
        elif name == "manage_task" and args.get("Action") == "list":
            out = json.dumps([{"TaskId": t, "status": "running"} for t in self.tasks])
        elif name == "manage_task":
            out = json.dumps({"TaskId": args.get("TaskId"), "status": "running"})
        elif run:
            out, code = self.execute(name, args)
        failed = code != 0 or (self.turn and self.turn["cancelled"])
        final = {"sessionUpdate": "tool_call_update", **base,
                 "status": "failed" if failed else "completed",
                 "rawOutput": {"output": out, "exit_code": code}}
        res = {"blocked": False, "asked": ask, "output": out, "exit_code": code}
        if late:
            self.deferred.append(final)
            return end(res, None)
        return end(res, final)

    def execute(self, name: str, args: dict[str, Any]) -> tuple[str, int]:
        path = Path(self.cwd, str(args.get("Path") or ""))
        if name == "run_command":
            # as agy 1.5.27: `zsh -c`, zsh looked up on PATH (its own wrapper, `-f`)
            sh = shutil.which("zsh") or "/bin/sh"
            self.proc = subprocess.Popen([sh, "-c", args["CommandLine"]], cwd=self.cwd,
                                         text=True, stdout=subprocess.PIPE,
                                         stderr=subprocess.STDOUT, start_new_session=True)
            with open(_state() / "pids" / str(self.proc.pid), "w"):
                pass
            out, _ = self.proc.communicate()
            code = self.proc.returncode
            (_state() / "pids" / str(self.proc.pid)).unlink(missing_ok=True)
            self.proc = None
            return out, code
        if name == "write_file":
            path.write_text(str(args.get("Content") or ""))
            return "written", 0
        if name == "read_file":
            return path.read_text(), 0
        return "ok", 0


def main() -> int:
    argv = sys.argv[1:]
    if argv[:1] == ["--version"]:
        print(_config().get("version", "1.5.27"))
        return 0
    if argv[:1] != ["acp"] or "--gemini-dir" not in argv:
        print(f"fake agy: unsupported {argv}", file=sys.stderr)
        return 2
    g = Path(argv[argv.index("--gemini-dir") + 1])
    (_state() / "pids").mkdir(parents=True, exist_ok=True)
    me = _state() / "pids" / str(os.getpid())
    me.write_text("")
    server = Server(g, os.getcwd())

    def bye(*_: Any) -> None:
        if server.proc is not None:
            with contextlib.suppress(OSError):
                os.killpg(server.proc.pid, signal.SIGKILL)
        me.unlink(missing_ok=True)
        os._exit(0)

    signal.signal(signal.SIGTERM, signal.SIG_IGN if _config().get("hang") else bye)
    for line in sys.stdin:
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        server.handle(msg)
    while _config().get("hang"):
        time.sleep(1)
    bye()
    return 0


class FakeAgy:
    """The test's side: switches, scripted turns, commands for open turns, the calls"""

    def __init__(self, state: Path) -> None:
        self.state = state
        (state / "pids").mkdir(parents=True, exist_ok=True)

    def config(self, **kw: Any) -> None:
        # the version a fake prints is this config, not its file: forget the one
        # this process kept (`vendors.read_version` keys on the binary's stat)
        from cluster import vendors

        vendors.clear_version_cache()
        data = _read(self.state / "config.json")
        data.update(kw)
        tmp = self.state / f".config.{os.getpid()}.{threading.get_ident()}.tmp"
        tmp.write_text(json.dumps(data))
        os.replace(tmp, self.state / "config.json")

    def script(self, *turns: list[dict[str, Any]]) -> None:
        with open(self.state / "script.jsonl", "a") as f:
            for t in turns:
                f.write(json.dumps({"actions": t}) + "\n")

    def _ctl(self, conv: str, cmd: dict[str, Any], timeout: float) -> dict[str, Any]:
        d = self.state / "ctl" / conv
        d.mkdir(parents=True, exist_ok=True)
        name = f"{time.time_ns():020d}"
        tmp = d / f".{name}.tmp"
        tmp.write_text(json.dumps(cmd))
        os.replace(tmp, d / f"{name}.json")
        result = d / f"{name}.result"
        deadline = time.monotonic() + timeout
        gone_at = None
        while not result.exists():
            if time.monotonic() >= deadline:
                raise TimeoutError(f"fake agy did not run {cmd}")
            # every fake agy ended (the holder killed it): the command is never run, which
            # is an error now, not a wait for the timeout
            gone_at = (gone_at or time.monotonic()) if not self.live() else None
            if gone_at is not None and time.monotonic() - gone_at >= 3.0 \
                    and not result.exists():
                raise RuntimeError(f"fake agy ended without running {cmd}")
            time.sleep(0.02)
        return json.loads(result.read_text())

    def tool(self, conv: str, name: str, args: dict[str, Any], run: bool = False,
             timeout: float = 20.0, late: bool = False, id: str | None = None,
             fail_none: bool = False, *, child_conv: str | None = None,
             spawn_conv: str | None = None, root_conv: str | None = None,
             no_prefix: bool = False, skip_permission: bool | None = None,
             children: list[dict[str, Any]] | None = None,
             background: bool = False) -> dict[str, Any]:
        """One tool call in the open turn; `late`: its end is reported after the turn;
        `background`: a run_command that goes to the background (its task id is `{task}`)"""
        cmd: dict[str, Any] = {"tool": name, "args": args, "run": run, "late": late,
                               "id": id, "fail_none": fail_none, "background": background}
        if child_conv is not None:
            cmd["child_conv"] = child_conv
        if spawn_conv is not None:
            cmd["spawn_conv"] = spawn_conv
        if root_conv is not None:
            cmd["root_conv"] = root_conv
        if no_prefix:
            cmd["no_prefix"] = True
        if skip_permission is not None:
            cmd["skip_permission"] = skip_permission
        if children is not None:
            cmd["children"] = children
        return self._ctl(conv, cmd, timeout)

    def child_tool(self, conv: str, child_conv: str, name: str, args: dict[str, Any],
                   run: bool = False, timeout: float = 20.0, late: bool = False,
                   id: str | None = None, fail_none: bool = False, *,
                   root_conv: str | None = None, no_prefix: bool = False,
                   skip_permission: bool | None = None) -> dict[str, Any]:
        """One child subagent tool call in the open turn: hook gets
        `conversationId=child_conv, rootConversationId=conv`, ACP gets `<child_conv>:<id>`."""
        return self.tool(conv, name, args, run=run, timeout=timeout, late=late, id=id,
                         fail_none=fail_none, child_conv=child_conv, root_conv=root_conv,
                         no_prefix=no_prefix, skip_permission=skip_permission)

    def raw(self, conv: str, msg: dict[str, Any], timeout: float = 20.0) -> None:
        self._ctl(conv, {"raw": msg}, timeout)

    def exit(self, conv: str, code: int = 3, timeout: float = 20.0) -> None:
        self._ctl(conv, {"exit": code}, timeout)

    def end_turn(self, conv: str, usage: dict[str, int] | None = None,
                 timeout: float = 20.0) -> None:
        self._ctl(conv, {"end": {"usage": usage or {}}}, timeout)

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
                os.kill(pid, signal.SIGKILL)


def _report(path: str, res: dict[str, Any]) -> None:
    """A control's result, written whole (the test polls for the file)"""
    tmp = Path(path).with_suffix(".tmp-result")
    tmp.write_text(json.dumps(res))
    os.replace(tmp, path)


def _read(path: Path) -> dict[str, Any]:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
