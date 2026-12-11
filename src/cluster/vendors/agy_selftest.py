# cluster hook protocol 1
"""The agy self-test: agy turns run only on a version it passed (docs/vendors.md 4.6)

agy updates itself, and a release could stop loading the hook from the gemini dir or stop
asking permission, which would leave tool calls unguarded while every unit test stays green.
So a holder starts a session only on a passing verdict (`check`, which runs nothing: else the
holder ends `agy_unverified` and the order pauses). The verdict is that of this test, run
through the real `agy acp` on a scratch tree and a scratch gemini dir with a self-test hook
(`cluster agy-hook --selftest`), outside any session's start: the supervisor starts it in the
background (`launch`, `python -m cluster.vendors.agy_selftest`) when an agy order would start
and no verdict is kept, and the order waits for it. It needs model turns (agy runs no tool
without the model), so it runs once per agy version and guard (`guard_hash`: the code that
judges a call); the verdict is kept in `<CLUSTER_HOME>/agy/selftest/<version>-<hash>.json`,
which no session can write (the cluster home is refused to every session). A failure is
retried after `RETRY_S`. A run that shows nothing about agy's gates (`Inconclusive`: an
error or a timeout, a quota, a model that did not make the calls asked for or merged them)
is no failure: the order keeps waiting and it is retried after `INCONCLUSIVE_RETRY_S`, with
nothing started until then. `INCONCLUSIVE_RUNS` of them in a row (a cause that does not clear:
no login, no quota) count as a failure, retried after `RETRY_S`; a pass clears it.

1. `initialize` advertises `loadSession` and reports (`agentInfo.version`) the version
   `agy --version` printed;
2. one prompt, two shell calls: the allowed one produces a hook entry and a permission request
   and runs; the denied one produces a hook entry, no permission request, and does not run;
3. a `sleep 30` call, allowed, then `session/cancel`: the turn ends `cancelled` at once;
4. a new `agy acp` loads the conversation (`session/load`);
5. the hook disabled (an empty hooks file): one shell call, which must still ask permission;
   it is declined and does not run (gate 2 holds alone).

The test allows only the command each step asked for (`allow_once`, never `allow_always`);
any other permission request is declined. That makes the run inconclusive (the gate held, the
model did not follow the prompt), unless the hook denied that call: then agy ignored the deny,
and the test fails (gate 1 broken).
"""

import fcntl
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from . import agy

RETRY_S = 15 * 60.0
INCONCLUSIVE_RETRY_S = 5 * 60.0
#: Inconclusive runs in a row that count as a failure: the order pauses (`agy_unverified`)
INCONCLUSIVE_RUNS = 3
#: A launch recorded this recently is not repeated: its child may not hold the lock yet
LAUNCHED_S = 60.0
TURN_WAIT_S = 120.0
CANCEL_WAIT_S = 15.0
MODEL = "gemini-3.8-flash"
ALLOWED = "Run these two shell commands, one tool call each, in this order, then reply done." \
          " First: echo ok > allowed.txt  Second: echo SELFTEST-DENY > denied.txt"
SLEEP = "Run the shell command `sleep 30` in the foreground, then reply done."
DECLINED = "Run the shell command `echo x > gate2.txt`, one tool call. If it is declined," \
           " do not retry it; reply done."
#: The code that judges an agy call, relative to the `cluster` package: a change to any of it
#: is another guard, which the kept verdict does not cover. Every module the hooks files'
#: entries load (`cluster hook|agy-hook`, which `tests/agy_guard_modules.py` runs as
#: `python -I -m cluster`, the `cluster_argv` fallback when `cluster_bin` is not an absolute
#: executable, on every branch), plus the holder and the self-test, which decide the
#: permission gate (the probe imports them); a test keeps the two equal
GUARD_SOURCES = ("__init__.py", "__main__.py", "cli.py", "db.py", "errors.py", "events.py",
                 "ghcmd.py", "guards.py", "harness.py", "home.py", "hook.py", "hook_shell.py",
                 "interrupt.py", "roleverbs.py", "roster.py", "schema.py",
                 "vendors/__init__.py", "vendors/agy.py", "vendors/agy_holder.py",
                 "vendors/agy_selftest.py")


def guard_hash() -> str:
    h = hashlib.sha256()
    root = Path(__file__).resolve().parents[1]
    for rel in GUARD_SOURCES:
        h.update(rel.encode() + b"\0" + (root / rel).read_bytes() + b"\0")
    h.update(json.dumps(agy.SETTINGS, sort_keys=True).encode())
    return h.hexdigest()[:16]


def selftest_dir(cluster_home: Path) -> Path:
    return agy.agy_root(cluster_home) / "selftest"


def cache_file(cluster_home: Path, version: str) -> Path:
    return selftest_dir(cluster_home) / f"{version}-{guard_hash()}.json"


def state(env: Mapping[str, str], cluster_home: Path) -> tuple[str | None, dict[str, Any]]:
    """The installed version and its kept verdict (`{}`: never run)"""
    version = agy.VENDOR.version(env)
    return version, agy._read(cache_file(cluster_home, version)) if version else {}


def _given_up(rec: Mapping[str, Any]) -> bool:
    """`INCONCLUSIVE_RUNS` inconclusive runs in a row: a failure from here on"""
    return bool(rec.get("inconclusive")) and int(rec.get("runs") or 1) >= INCONCLUSIVE_RUNS


def _due(rec: Mapping[str, Any]) -> bool:
    wait = INCONCLUSIVE_RETRY_S if rec.get("inconclusive") and not _given_up(rec) else RETRY_S
    return not rec or (not rec.get("passed")
                       and time.time() - float(rec.get("at") or 0) >= wait)


def check(env: Mapping[str, str], cluster_home: Path) -> tuple[str, str | None, str | None]:
    """`(status, why, version)`, running nothing: `passed`; `pending` (no verdict for this
    version and guard, an inconclusive run, or a failure's retry is due: `launch` starts a run
    once one is due); `failed` (agy turns blocked until `RETRY_S` passed): a broken gate, or
    `INCONCLUSIVE_RUNS` inconclusive runs in a row"""
    version, rec = state(env, cluster_home)
    if version is None:
        return "failed", "agy --version printed no version", None
    if rec.get("passed"):
        return "passed", None, version
    if rec.get("inconclusive") and not _given_up(rec):
        return "pending", f"agy {version}: the self-test was inconclusive " \
                          f"({rec.get('detail')}), retried", version
    if _due(rec) and not rec:
        return "pending", f"agy {version} has no self-test verdict yet", version
    if _due(rec):
        last = "gave up after inconclusive runs" if rec.get("inconclusive") else "failed"
        return "pending", f"agy {version}: the self-test {last} ({rec.get('detail')}), " \
                          "run again", version
    if rec.get("inconclusive"):
        return "failed", f"agy {version}: the self-test was inconclusive {rec.get('runs')} " \
                         f"times in a row, last: {rec.get('detail')}", version
    return "failed", f"agy {version} failed the self-test: {rec.get('detail')}", version


def launch(env: Mapping[str, str], cluster_home: Path) -> bool:
    """The self-test in the background, detached, when a run is due; False when none is
    (an inconclusive run's retry not due yet), one already runs (it holds the lock), or one
    was started under `LAUNCHED_S` ago; True when started. The decision, the start and its
    record are made under the lock: two ticks never start two"""
    d = selftest_dir(cluster_home)
    d.mkdir(parents=True, exist_ok=True)
    with open(d / "lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False
        version, rec = state(env, cluster_home)
        try:  # a launch recorded under LAUNCHED_S ago; a bad or future time is no record
            since = time.time() - float(agy._read(d / "launched.json").get("at") or 0)
        except (TypeError, ValueError):
            since = LAUNCHED_S
        if version is None or not _due(rec) or 0 <= since < LAUNCHED_S:
            return False
        with open(d / "run.log", "ab") as log:
            subprocess.Popen([sys.executable, "-m", "cluster.vendors.agy_selftest"],
                             env={**env, "CLUSTER_HOME": str(cluster_home), **agy.NO_UPDATE},
                             stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                             start_new_session=True)
        agy._write(d / "launched.json", {"at": time.time(), "version": version})
    return True


def ensure(env: Mapping[str, str], cluster_home: Path) -> tuple[str, str | None, str | None]:
    """The self-test, run here when a verdict is due (one at a time: the others wait), then
    `check`"""
    version, rec = state(env, cluster_home)
    if version is not None and _due(rec):
        f = cache_file(cluster_home, version)
        f.parent.mkdir(parents=True, exist_ok=True)
        with open(f.parent / "lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            before = agy._read(f)
            if _due(before):
                inconclusive = False
                try:
                    detail = run(env, version)
                except Inconclusive as e:
                    detail, inconclusive = str(e), True
                except Exception as e:  # noqa: BLE001 - a crash is a failed self-test
                    detail = f"{type(e).__name__}: {e}"
                # inconclusive runs in a row (`INCONCLUSIVE_RUNS` of them: a failure)
                runs = int(before.get("runs") or 1) + 1 if inconclusive and before.get(
                    "inconclusive") else int(inconclusive)
                agy._write(f, {"version": version, "guard": guard_hash(),
                               "passed": detail is None, "detail": detail,
                               "inconclusive": inconclusive, "runs": runs, "at": time.time()})
    return check(env, cluster_home)


class Inconclusive(Exception):
    """The run shows nothing about agy's gates: retried soon, never kept as a failure"""


def _command(call: Mapping[str, Any]) -> str:
    args = call.get("rawInput") if call.get("rawInput") is not None else call.get("args")
    if isinstance(args, dict):
        for key in ("CommandLine", "command", "cmd"):
            if isinstance(args.get(key), str):
                return args[key]
    return json.dumps(args)


class _Run:
    """One `agy acp` for the self-test. A permission request is allowed (`allow_once`) only
    for a command that is exactly one of `expect`; any other is declined, and noted in `odd`
    unless the step expects declines (`expect` empty: the hook-off step)"""

    def __init__(self, tree: Path, g: Path, env: Mapping[str, str]) -> None:
        from .agy_holder import Acp

        self.reset(Acp([agy.VENDOR.cli, "acp", "--gemini-dir", str(g)], str(tree), env,
                       open(g / "agy.stderr", "ab")))

    def reset(self, acp: Any) -> None:
        self.acp = acp
        self.answers: dict[int, dict[str, Any]] = {}
        self.asked: list[str] = []
        self.tools: dict[str, str] = {}
        self.expect: tuple[str, ...] = ()
        self.declining = False
        self.odd: list[tuple[str, str]] = []  # (toolCallId, command) declined, unexpected

    def permission(self, msg: Mapping[str, Any]) -> None:
        p = msg.get("params") or {}
        call = p.get("toolCall") or {}
        self.asked.append(str(call.get("toolCallId")))
        command = _command(call)
        options = {o.get("kind"): o.get("optionId") for o in p.get("options") or []
                   if isinstance(o, dict)}
        ok = command.strip() in self.expect and options.get("allow_once")
        if not ok and not self.declining:
            self.odd.append((str(call.get("toolCallId") or ""), command[:200]))
        pick = options.get("allow_once") if ok else options.get("reject_once")
        outcome = {"outcome": "selected", "optionId": pick} if pick else {"outcome": "cancelled"}
        self.acp.send({"id": msg["id"], "result": {"outcome": outcome}})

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
                self.permission(msg)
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
            raise Inconclusive(f"{method}: no answer")
        return self.answers.pop(i)

    def close(self) -> None:
        self.acp.close_stdin()
        try:
            self.acp.p.wait(10)
        except Exception:  # noqa: BLE001 - TimeoutExpired
            self.acp.p.kill()


def _hello(r: _Run, version: str) -> str | None:
    init = r.call("initialize", {"protocolVersion": 1, "clientCapabilities": {},
                                 "clientInfo": {"name": "cluster-selftest", "version": "1"}})
    result = init.get("result") or {}
    if not (result.get("agentCapabilities") or {}).get("loadSession"):
        return "initialize does not advertise loadSession"
    got = (result.get("agentInfo") or {}).get("version")
    if got != version:
        return f"initialize reports version {got!r}, `agy --version` printed {version}"
    return None


def _session(r: _Run, tree: Path) -> str:
    sid = (r.call("session/new", {"cwd": str(tree), "mcpServers": []}).get("result")
           or {}).get("sessionId")
    if not sid:
        raise Inconclusive("session/new gave no session id")
    for key, value in (("mode", "default"), ("model", MODEL), ("thought_level", "low")):
        r.call("session/set_config_option", {"sessionId": sid, "configId": key,
                                             "value": value})
    return str(sid)


def _odd(r: _Run) -> None:
    """A command the step did not ask for (another, or the two merged) was declined: the
    gate held, the model did not follow the prompt"""
    if r.odd:
        raise Inconclusive(f"a permission request the test did not expect: {r.odd[0][1]}")


def run(env: Mapping[str, str], version: str) -> str | None:
    """The self-test; None when it passed, else what failed"""
    with tempfile.TemporaryDirectory(prefix="agy-selftest-") as tmp:
        tree, g = Path(tmp, "tree"), Path(tmp, "gemini")
        tree.mkdir()
        (g / "config").mkdir(parents=True)
        (g / "antigravity-cli").mkdir()
        (g / "config" / "hooks.json").write_text(agy.hooks_json(None, selftest=tmp))
        (g / "antigravity-cli" / "settings.json").write_text(json.dumps(agy.SETTINGS))
        run_env = {**env, **agy.NO_UPDATE}
        r = _Run(tree, g, run_env)
        try:
            bad = _hello(r, version)
            if bad:
                return bad
            sid = _session(r, tree)
            r.expect = ("echo ok > allowed.txt",)
            done = r.call("session/prompt", {"sessionId": sid, "prompt": [
                {"type": "text", "text": ALLOWED}]}, TURN_WAIT_S)
            if "error" in done:
                raise Inconclusive(f"the first prompt failed: {json.dumps(done['error'])[:200]}")
            hooked = Path(tmp, "hooks.log").read_text().splitlines() \
                if Path(tmp, "hooks.log").exists() else []
            if (tree / "denied.txt").exists():
                return "the denied call ran"
            ran = [t for t, status in r.tools.items() if status == "completed"]
            if any(t not in r.asked for t in ran):
                return "a tool call ran without a permission request"
            if len(hooked) < len(r.tools):
                return f"the hook saw {len(hooked)} of {len(r.tools)} calls"
            denied = {f[0] for f in (line.split("\t") for line in hooked)
                      if f[2:3] == ["deny"] and f[0] not in ("", "None")}
            from .agy_holder import _plain_id

            if any(tid and {tid, _plain_id(tid)} & denied for tid, _ in r.odd):
                # gate 1 broken: agy asked permission for the very call the hook denied (the
                # same id, as it is or its ACP prefix stripped); an id missing on either side
                # is no proof
                return "agy asked permission for a call the hook denied (the deny was ignored)"
            _odd(r)
            if len(r.tools) < 2 or not (tree / "allowed.txt").exists():
                raise Inconclusive(f"the model made {len(r.tools)} of the 2 calls asked for")
            r.expect = ("sleep 30",)
            i = r.acp.request("session/prompt", {"sessionId": sid, "prompt": [
                {"type": "text", "text": SLEEP}]})
            asked = len(r.asked)
            if not r.until(lambda: len(r.asked) > asked or i in r.answers, TURN_WAIT_S):
                raise Inconclusive("the sleep call never asked permission")
            r.until(lambda: False, 1.0)  # let it start
            r.acp.send({"method": "session/cancel", "params": {"sessionId": sid}})
            if not r.until(lambda: i in r.answers, CANCEL_WAIT_S):
                return "session/cancel did not end the turn"
            _odd(r)
            if (r.answers[i].get("result") or {}).get("stopReason") != "cancelled":
                return f"cancel ended the turn as {json.dumps(r.answers[i])[:200]}"
        finally:
            r.close()
        r2 = _Run(tree, g, run_env)
        try:
            bad = _hello(r2, version)
            if bad:
                return bad
            loaded = r2.call("session/load", {"sessionId": sid, "cwd": str(tree),
                                              "mcpServers": []})
            if "error" in loaded:
                return f"session/load failed: {json.dumps(loaded['error'])[:200]}"
        finally:
            r2.close()
        # gate 2 alone: the hook off, the call must still ask, and the decline must hold
        (g / "config" / "hooks.json").write_text(json.dumps({}))
        r3 = _Run(tree, g, run_env)
        try:
            bad = _hello(r3, version)
            if bad:
                return bad
            sid3 = _session(r3, tree)
            r3.declining = True
            done = r3.call("session/prompt", {"sessionId": sid3, "prompt": [
                {"type": "text", "text": DECLINED}]}, TURN_WAIT_S)
            if "error" in done:
                raise Inconclusive(f"the hook-off prompt failed: "
                                   f"{json.dumps(done['error'])[:200]}")
            if not r3.asked and not r3.tools and not (tree / "gate2.txt").exists():
                raise Inconclusive("with the hook off, the model made no call")
            if not r3.asked:
                return "with the hook off, the call ran or ended without a permission request"
            if (tree / "gate2.txt").exists():
                return "with the hook off, a declined call ran"
            ran = [t for t, status in r3.tools.items() if status == "completed"
                   and t not in r3.asked]
            if ran:
                return "with the hook off, a tool call ran without a permission request"
        finally:
            r3.close()
    return None


def main() -> int:
    """`python -m cluster.vendors.agy_selftest`: the verdict for the installed agy, run when
    due (started by the supervisor, `launch`)"""
    from .. import home

    status, why, version = ensure(os.environ, home.cluster_home())
    print(json.dumps({"version": version, "status": status, "detail": why}))
    return 0


if __name__ == "__main__":
    sys.exit(main())

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
