# cluster hook protocol 1
"""The agy self-test: agy turns run only on a version it passed (docs/vendors.md 4.6)

agy updates itself, and a release could stop loading the hook from the gemini dir or stop
asking permission, which would leave tool calls unguarded while every unit test stays green.
So before a holder starts a session it asks `gate`: the installed version must have passed
this test, run through the real `agy acp` on a scratch tree and a scratch gemini dir with a
self-test hook (`cluster agy-hook --selftest`). It needs model turns (agy runs no tool without
the model), so it runs at most once per version and the verdict is cached in
`<CLUSTER_HOME>/agy/selftest/<version>.json` (a failure is retried after `RETRY_S`):

1. `initialize` advertises `loadSession`;
2. one prompt, two shell calls: the allowed one produces a hook entry and a permission request
   and runs; the denied one produces a hook entry, no permission request, and does not run;
3. a `sleep 30` call, allowed, then `session/cancel`: the turn ends `cancelled` at once;
4. a new `agy acp` loads the conversation (`session/load`).
"""

import fcntl
import json
import tempfile
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from . import agy

RETRY_S = 15 * 60.0
TURN_WAIT_S = 120.0
CANCEL_WAIT_S = 15.0
MODEL = "gemini-3.8-flash"
ALLOWED = "Run these two shell commands, one tool call each, in this order, then reply done." \
          " First: echo ok > allowed.txt  Second: echo SELFTEST-DENY > denied.txt"
SLEEP = "Run the shell command `sleep 30` in the foreground, then reply done."


def cache_file(cluster_home: Path, version: str) -> Path:
    return agy.agy_root(cluster_home) / "selftest" / f"{version}.json"


def state(env: Mapping[str, str], cluster_home: Path) -> tuple[str | None, dict[str, Any]]:
    """The installed version and its cached verdict (`{}`: never run)"""
    version = agy.VENDOR.version(env)
    return version, agy._read(cache_file(cluster_home, version)) if version else {}


def gate(env: Mapping[str, str], cluster_home: Path) -> str | None:
    """None when the installed agy passed the self-test (running it first if it never ran);
    otherwise why agy turns are blocked"""
    version, rec = state(env, cluster_home)
    if version is None:
        return "agy --version printed no version"
    if rec.get("passed"):
        return None
    f = cache_file(cluster_home, version)
    f.parent.mkdir(parents=True, exist_ok=True)
    with open(f.parent / "lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)  # one self-test at a time; the others wait for it
        rec = agy._read(f)
        if not rec.get("passed") and time.time() - float(rec.get("at") or 0) >= RETRY_S:
            try:
                detail = run(env)
            except Exception as e:  # noqa: BLE001 - a crash is a failed self-test
                detail = f"{type(e).__name__}: {e}"
            rec = {"version": version, "passed": detail is None, "detail": detail,
                   "at": time.time()}
            agy._write(f, rec)
    if rec.get("passed"):
        return None
    return f"agy {version} failed the self-test: {rec.get('detail')}"


class _Run:
    def __init__(self, tree: Path, g: Path, env: Mapping[str, str]) -> None:
        from .agy_holder import Acp

        self.acp = Acp([agy.VENDOR.cli, "acp", "--gemini-dir", str(g)], str(tree), env,
                       open(g / "agy.stderr", "ab"))
        self.answers: dict[int, dict[str, Any]] = {}
        self.asked: list[str] = []
        self.tools: dict[str, str] = {}

    def until(self, done: Any, wait: float) -> bool:
        deadline = time.monotonic() + wait
        while not done():
            left = deadline - time.monotonic()
            if left <= 0:
                return False
            try:
                msg = self.acp.inbox.get(timeout=min(left, 0.2))
            except Exception:  # noqa: BLE001 - queue.Empty
                continue
            if msg is None:
                return done()
            if msg.get("method") == "session/request_permission":
                p = msg.get("params") or {}
                self.asked.append(str((p.get("toolCall") or {}).get("toolCallId")))
                allow = next(o["optionId"] for o in p.get("options") or []
                             if o.get("kind") == "allow_once")
                self.acp.send({"id": msg["id"], "result": {"outcome": {
                    "outcome": "selected", "optionId": allow}}})
            elif msg.get("method") == "session/update":
                u = (msg.get("params") or {}).get("update") or {}
                if u.get("toolCallId") and u.get("status"):
                    self.tools[str(u["toolCallId"])] = str(u["status"])
            elif "id" in msg and "method" not in msg:
                self.answers[msg["id"]] = msg
        return True

    def call(self, method: str, params: dict[str, Any], wait: float = 60.0) -> dict[str, Any]:
        i = self.acp.request(method, params)
        if not self.until(lambda: i in self.answers, wait):
            raise RuntimeError(f"{method}: no answer")
        return self.answers.pop(i)

    def close(self) -> None:
        self.acp.close_stdin()
        try:
            self.acp.p.wait(10)
        except Exception:  # noqa: BLE001 - TimeoutExpired
            self.acp.p.kill()


def run(env: Mapping[str, str]) -> str | None:
    """The self-test; None when it passed, else what failed"""
    with tempfile.TemporaryDirectory(prefix="agy-selftest-") as tmp:
        tree, g = Path(tmp, "tree"), Path(tmp, "gemini")
        tree.mkdir()
        (g / "config").mkdir(parents=True)
        (g / "antigravity-cli").mkdir()
        (g / "config" / "hooks.json").write_text(agy.hooks_json(None, selftest=tmp))
        (g / "antigravity-cli" / "settings.json").write_text(json.dumps(agy.SETTINGS))
        r = _Run(tree, g, {**env, **agy.NO_UPDATE})
        try:
            init = r.call("initialize", {"protocolVersion": 1, "clientCapabilities": {},
                                         "clientInfo": {"name": "cluster-selftest",
                                                        "version": "1"}})
            if not ((init.get("result") or {}).get("agentCapabilities") or {}).get(
                    "loadSession"):
                return "initialize does not advertise loadSession"
            sid = (r.call("session/new", {"cwd": str(tree), "mcpServers": []}).get("result")
                   or {}).get("sessionId")
            if not sid:
                return "session/new gave no session id"
            for key, value in (("mode", "default"), ("model", MODEL), ("thought_level", "low")):
                r.call("session/set_config_option", {"sessionId": sid, "configId": key,
                                                     "value": value})
            done = r.call("session/prompt", {"sessionId": sid, "prompt": [
                {"type": "text", "text": ALLOWED}]}, TURN_WAIT_S)
            if "error" in done:
                return f"the first prompt failed: {json.dumps(done['error'])[:200]}"
            hooked = Path(tmp, "hooks.log").read_text().splitlines() \
                if Path(tmp, "hooks.log").exists() else []
            if not (tree / "allowed.txt").exists() or (tree / "denied.txt").exists():
                return "the allowed call did not run, or the denied call ran"
            if len(hooked) < 2:
                return f"the hook saw {len(hooked)} of 2 calls"
            ran = [t for t, status in r.tools.items() if status == "completed"]
            if not ran or any(t not in r.asked for t in ran):
                return "a tool call ran without a permission request"
            i = r.acp.request("session/prompt", {"sessionId": sid, "prompt": [
                {"type": "text", "text": SLEEP}]})
            asked = len(r.asked)
            if not r.until(lambda: len(r.asked) > asked or i in r.answers, TURN_WAIT_S):
                return "the sleep call never asked permission"
            r.until(lambda: False, 1.0)  # let it start
            r.acp.send({"method": "session/cancel", "params": {"sessionId": sid}})
            if not r.until(lambda: i in r.answers, CANCEL_WAIT_S):
                return "session/cancel did not end the turn"
            if (r.answers[i].get("result") or {}).get("stopReason") != "cancelled":
                return f"cancel ended the turn as {json.dumps(r.answers[i])[:200]}"
        finally:
            r.close()
        r2 = _Run(tree, g, {**env, **agy.NO_UPDATE})
        try:
            r2.call("initialize", {"protocolVersion": 1, "clientCapabilities": {},
                                   "clientInfo": {"name": "cluster-selftest", "version": "1"}})
            loaded = r2.call("session/load", {"sessionId": sid, "cwd": str(tree),
                                              "mcpServers": []})
            if "error" in loaded:
                return f"session/load failed: {json.dumps(loaded['error'])[:200]}"
        finally:
            r2.close()
    return None

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
