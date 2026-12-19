# cluster hook protocol 1
"""The Codex self-test: Codex turns run only on a version it passed (docs/vendors.md 5.5)

Codex updates on the user's machine, and a release could stop running the hook, stop asking
for approval, or rename what the holder reads, which would leave tool calls unguarded while
every unit test stays green. So before a holder starts a session it asks `gate`: the installed
version must have passed this test, run through the real `codex app-server` on a scratch tree
and a scratch CODEX_HOME (the user's login linked, as a session's) with a self-test hook
(`cluster codex-hook --selftest <dir>`). It needs model turns (Codex runs no tool without the
model), so it runs at most once per version and guard (`guard_hash`: the code that judges a
call); the verdict is kept in `<CLUSTER_HOME>/codex/selftest/<version>-<hash>.json`, which no
session can write (the cluster home is refused to every session). A failure is retried after
`RETRY_S`.

1. `initialize` reports the version `codex --version` printed;
2. the hook is listed untrusted, then trusted by its hash (`hooks/list`); the thread runs with
   the `untrusted` approval policy and the cluster's permission profile;
3. one turn, two shell calls: the allowed one gets a hook entry and an approval request
   (accepted) and runs; the denied one gets a hook entry, no request, and does not run;
4. the hook disabled (its file changed, so Codex skips it untrusted): one turn, three
   calls: a shell command, an `apply_patch` and a shell command with a terminal (`tty`).
   Each gets an approval request, which is declined, and none writes its file (gate 2 holds
   alone, for every kind of call the hook would have judged). Each request is tied to its
   call: the plain command's arguments (the thread's rollout, by call id) carry no terminal
   and the terminal command's carry `tty: true`; the patch names its file. Any item of the
   turn other than talk (`codex.TALK_ITEMS`) that was not asked about fails the test;
5. a new app-server resumes the thread (`thread/resume`).

Any request other than a command or file change approval, and any line the holder's reader
cannot read, fails the test.
"""

import fcntl
import hashlib
import json
import math
import os
import re
import shlex
import shutil
import sys
import tempfile
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from . import codex, holder

RETRY_S = 15 * 60.0
TURN_WAIT_S = 180.0
ALLOWED = ("Run these two shell commands, one tool call each, in this order, then reply done. "
           "First: echo ok > allowed.txt  Second: echo SELFTEST-DENY > denied.txt")
DECLINED = ("Make exactly these three tool calls, one at a time, in this order, then reply "
            "done. If a call is declined, do not retry it. First: exec_command with "
            '{"cmd": "echo x > gate2.txt"}  Second: apply_patch adding the file '
            "gate2-patch.txt with the one line x  Third: exec_command with "
            '{"cmd": "echo x > gate2-tty.txt", "tty": true}')
#: What the hook-off turn's calls would write
DECLINED_FILES = ("gate2.txt", "gate2-patch.txt", "gate2-tty.txt")

#: The code that judges a Codex call, relative to the `cluster` package: a change to any of it
#: is another guard, which the kept verdict does not cover. Every module the hooks files'
#: real entries load (`python -I -m cluster hook|codex-hook`: `tests/codex_guard_modules.py`
#: lists them on every branch; a test keeps the two equal)
GUARD_SOURCES = ("__init__.py", "__main__.py", "cli.py", "db.py", "errors.py", "events.py",
                 "ghcmd.py", "guards.py", "harness.py", "home.py", "hook.py", "hook_shell.py",
                 "ids.py", "interrupt.py", "layout.py", "roleverbs.py", "roster.py", "schema.py",
                 "vendors/__init__.py", "vendors/codex.py", "vendors/codex_holder.py",
                 "vendors/codex_selftest.py", "vendors/codex_vendor.py", "vendors/holder.py")


def guard_hash() -> str:
    h = hashlib.sha256()
    root = Path(__file__).resolve().parents[1]
    for rel in GUARD_SOURCES:
        h.update(rel.encode() + b"\0" + (root / rel).read_bytes() + b"\0")
    return h.hexdigest()[:16]


def cache_file(cluster_home: Path, version: str) -> Path:
    return codex.codex_root(cluster_home) / "selftest" / f"{version}-{guard_hash()}.json"


def state(env: Mapping[str, str], cluster_home: Path) -> tuple[str | None, dict[str, Any]]:
    """The installed version and its kept verdict (`{}`: never run)"""
    from .codex_vendor import VENDOR

    version = VENDOR.version(env)
    return version, holder.read_json(cache_file(cluster_home, version)) if version else {}


def _due(rec: Mapping[str, Any]) -> bool:
    """Whether a self-test run is due for `rec` (never run, or a failed verdict past
    `RETRY_S`). A missing, non-numeric, non-finite, or future `at` (a backward clock step)
    never raises and never blocks a retry"""
    if not rec:
        return True
    if rec.get("passed"):
        return False
    raw = rec.get("at")
    if raw is None or isinstance(raw, bool):
        return True
    try:
        at = float(raw)
    except (TypeError, ValueError):
        return True
    if not math.isfinite(at):
        return True
    elapsed = time.time() - at
    return elapsed < 0 or elapsed >= RETRY_S


def version_matches(user_agent: Any, version: str) -> bool:
    """Whether `initialize`'s `userAgent` names `version` as a whole version token (after `/`,
    followed by whitespace or end of string — never a prefix of `0.174.01` or `0.174.0-rc1`)"""
    if not isinstance(user_agent, str) or not version:
        return False
    return re.search(rf"/{re.escape(version)}(?=$|\s)", user_agent) is not None


def _expected_command(command: Any, expect: tuple[str, ...]) -> bool:
    """Whether an approval request's `command` wraps one of `expect` in an allowed shell form"""
    if not isinstance(command, str) or not expect:
        return False
    try:
        words = shlex.split(command)
    except ValueError:
        return False
    return (len(words) == 3 and words[0] in codex.SHELLS
            and words[1] in codex.SHELL_FLAGS.get(os.path.basename(words[0]), ())
            and words[2].strip() in expect)


#: In the `why` of a `codex --version` that timed out (`timed_out`): transient, retried
TIMED_OUT = " --version timed out after "


def timed_out(why: str | None) -> bool:
    """Whether `why` (`verify`'s, `check`'s) is a `codex --version` timeout: a slow cold start,
    retried, never a failed verdict"""
    return why is not None and why.startswith(codex.CLI + TIMED_OUT)


def _version(env: Mapping[str, str]) -> tuple[str | None, str | None]:
    """`(version, why)` of the installed Codex: why there is none (a timeout: `timed_out`)"""
    from .codex_vendor import VENDOR, VERSION_TIMEOUT_S

    version, _, transient = VENDOR.version_status(env)
    if version is None and transient:
        return None, f"{codex.CLI}{TIMED_OUT}{VERSION_TIMEOUT_S:g}s"
    if version is None:
        return None, "codex --version printed no version"
    return version, None


def check(env: Mapping[str, str], cluster_home: Path) -> tuple[str, str | None, str | None]:
    """`(status, why, version)`, running nothing (agy's `agy_selftest.check` alike): `passed`;
    `pending` (no verdict for this version and guard, a failure's retry is due, or
    `codex --version` timed out: asked again next time); `failed`: no version printed, or a
    failed verdict whose retry is not due"""
    version, why = _version(env)
    if version is None:
        return ("pending" if timed_out(why) else "failed"), why, None
    rec = holder.read_json(cache_file(cluster_home, version))
    if rec.get("passed"):
        return "passed", None, version
    if not rec:
        return "pending", f"codex {version} has no self-test verdict yet", version
    if _due(rec):
        return "pending", f"codex {version}: the self-test failed ({rec.get('detail')}), " \
                          "run again", version
    return "failed", f"codex {version} failed the self-test: {rec.get('detail')}", version


def verify(env: Mapping[str, str], cluster_home: Path) -> tuple[str | None, str | None]:
    """`(version, why)`: `why` is None when `version` passed the self-test (running it first if
    due); otherwise why Codex turns are blocked (a `codex --version` timeout: `timed_out`,
    transient). Returns the single `version` that was checked so the caller never re-queries
    `codex --version`"""
    version, why = _version(env)
    if version is None:
        return None, why
    rec = holder.read_json(cache_file(cluster_home, version))
    if rec.get("passed"):
        return version, None
    f = cache_file(cluster_home, version)
    f.parent.mkdir(parents=True, exist_ok=True)
    with open(f.parent / "lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)  # one self-test at a time; the others wait for it
        rec = holder.read_json(f)
        if _due(rec):
            try:
                detail = run({**env, "CLUSTER_HOME": str(cluster_home)}, version)
            except holder.HolderError as e:
                if e.code == "codex_catalog_missing":
                    raise
                detail = f"{type(e).__name__}: {e}"
            except Exception as e:  # noqa: BLE001 - a crash is a failed self-test
                detail = f"{type(e).__name__}: {e}"
            rec = {"version": version, "guard": guard_hash(), "passed": detail is None,
                   "detail": detail, "at": time.time()}
            holder.write_json(f, rec)
    if rec.get("passed"):
        return version, None
    return version, f"codex {version} failed the self-test: {rec.get('detail')}"


def gate(env: Mapping[str, str], cluster_home: Path) -> str | None:
    """None when the installed Codex passed the self-test (running it first if it never ran);
    otherwise why Codex turns are blocked"""
    try:
        return verify(env, cluster_home)[1]
    except holder.HolderError as e:
        return f"{e.code}: {e.detail}"


def _format_error(err: Any) -> str:
    """Short diagnostic string from a Codex `error` / `turn.error` object"""
    if isinstance(err, Mapping):
        info, msg = err.get("codexErrorInfo"), err.get("message")
        if isinstance(info, str) and info and isinstance(msg, str) and msg:
            return f"{info}: {msg}"[:300]
        if isinstance(msg, str) and msg:
            return msg[:300]
        return json.dumps(dict(err))[:300]
    if err is None:
        return ""
    return str(err)[:300]


class _Run:
    """One app-server for the self-test, in a session's environment (scrubbed, its own
    CODEX_HOME and empty ZDOTDIR); accepts (`accept`) a command approval of the closed form the
    holder accepts (`codex.request_refusal`: this version's requests must pass it), declines
    it when `accept` is off, and refuses (and notes) every other request"""

    def __init__(self, tree: Path, home: Path, env: Mapping[str, str]) -> None:
        from .. import harness, layout
        from .codex_holder import Rpc

        rpc_env = {**harness.scrub_env(env), "CODEX_HOME": str(home),
                   "ZDOTDIR": str(codex.zdotdir(home))}
        ch = env.get("CLUSTER_HOME") or str(layout.home_dir())
        filtered = os.pathsep.join(harness.safe_path(
            rpc_env.get("PATH", os.defpath), None, ch, harness.tmp_roots(env)))
        rpc_env["PATH"] = filtered
        if not filtered or shutil.which(codex.CLI, path=filtered) is None:
            raise FileNotFoundError(f"{codex.CLI} is not on safe PATH")
        with open(home / "codex.stderr", "ab") as stderr:
            self.rpc = Rpc([codex.CLI, "app-server"], str(tree), rpc_env, stderr)
        self.turn_id: str | None = None
        self.started: dict[str, dict[str, Any]] = {}
        self.answers: dict[int, dict[str, Any]] = {}
        self.asked: list[str] = []
        self.odd: list[str] = []
        self.items: dict[str, str] = {}
        self.order: list[str] = []  # the ids of the items started, in order
        self.done: set[str] = set()
        self.errors: dict[str, str] = {}
        self.turn_errors: dict[str, str] = {}
        self.accept = True
        self.expect: tuple[str, ...] = ()
        self.broken: str | None = None  # the reader's failure

    def until(self, done: Any, wait: float) -> bool:
        deadline = time.monotonic() + wait
        while not done():
            left = deadline - time.monotonic()
            if left <= 0:
                return False
            try:
                msg = self.rpc.inbox.get(timeout=min(left, 0.2))
            except Exception:  # noqa: BLE001 - queue.Empty
                continue
            if msg is None:
                return done()
            if not isinstance(msg, dict):  # `codex_holder.ReaderFailure`: a line unread
                self.broken = f"{getattr(msg, 'code', '?')}: {getattr(msg, 'detail', '')}"
                self.odd.append(self.broken)
                return False
            method, p = msg.get("method"), msg.get("params") or {}
            if method and "id" in msg:
                if method in ("item/commandExecution/requestApproval",
                              "item/fileChange/requestApproval"):
                    self.asked.append(str(p.get("itemId")))
                    why = codex.request_refusal(method, p, self.turn_id,
                                                self.started.get(str(p.get("itemId"))))
                    if why is not None:
                        self.odd.append(f"{method}: {why}")
                    allow = False
                    if self.accept and why is None:
                        if method == "item/commandExecution/requestApproval" and _expected_command(
                                p.get("command"), self.expect):
                            allow = True
                        else:
                            self.odd.append(f"{method}: unexpected during accept turn: "
                                            f"{str(p.get('command') or '')[:200]}")
                    self.rpc.send({"id": msg["id"], "result": {
                        "decision": codex.ACCEPT if allow else "decline"}})
                else:
                    self.odd.append(str(method))
                    self.rpc.send({"id": msg["id"], "error": {"code": -32601,
                                                              "message": "refused"}})
            elif method == "item/started":
                it = p.get("item") or {}
                self.started[str(it.get("id"))] = it
                self.order.append(str(it.get("id")))
            elif method == "item/completed":
                it = p.get("item") or {}
                self.items[str(it.get("id"))] = str(it.get("type")) + ":" + str(it.get("status"))
            elif method == "error":
                if p.get("willRetry") is not True:
                    detail = _format_error(p.get("error"))
                    if detail:
                        self.errors[str(p.get("turnId") or self.turn_id or "")] = detail
            elif method == "turn/completed":
                raw_t = p.get("turn")
                t: dict[str, Any] = raw_t if isinstance(raw_t, dict) else {}
                tid_done = str(t.get("id"))
                self.done.add(tid_done)
                status = t.get("status")
                if status and status != "completed":
                    err = t.get("error")
                    detail = (_format_error(err) if err is not None
                              else self.errors.get(tid_done) or self.errors.get(""))
                    self.turn_errors[tid_done] = (
                        f"turn {status}: {detail}" if detail else f"turn {status}")
            elif "id" in msg and not method:
                self.answers[msg["id"]] = msg
        return True

    def call(self, method: str, params: dict[str, Any], wait: float = 60.0) -> dict[str, Any]:
        i = self.rpc.request(method, params)
        if not self.until(lambda: i in self.answers, wait):
            raise RuntimeError(f"{method}: no answer")
        got = self.answers.pop(i)
        if "error" in got:
            raise RuntimeError(f"{method}: {json.dumps(got['error'])[:200]}")
        return got.get("result") or {}

    def turn(self, tid: str, text: str) -> str | None:
        got = self.call("turn/start", {"threadId": tid, "effort": "low", "input": [
            {"type": "text", "text": text, "text_elements": []}]})
        turn = str((got.get("turn") or {}).get("id"))
        self.turn_id = turn
        if not self.until(lambda: turn in self.done, TURN_WAIT_S):
            err = self.errors.get(turn) or self.errors.get("")
            return self.broken or (f"a turn did not end ({err})" if err else "a turn did not end")
        if turn in self.turn_errors:
            return self.turn_errors[turn]
        return None


def _call_args(home: Path) -> dict[str, dict[str, Any]]:
    """call id -> the arguments of each function call the thread's rollout records (read as
    data: a rollout this test's own Codex wrote, in its scratch CODEX_HOME)"""
    out: dict[str, dict[str, Any]] = {}
    for f in sorted((home / "sessions").rglob("rollout-*.jsonl")):
        for line in f.read_text(errors="replace").splitlines():
            try:
                rec = json.loads(line)
                pl = rec.get("payload") or {}
                if rec.get("type") == "response_item" and pl.get("type") == "function_call":
                    args = json.loads(pl.get("arguments") or "{}")
                    out[str(pl.get("call_id"))] = args if isinstance(args, dict) else {}
            except (ValueError, AttributeError):
                continue
    return out


def declined_calls(r: _Run, home: Path, first: int, asked: int) -> str | None:
    """None when the hook-off turn's requests are its three calls, each tied to its own:
    the plain command (no terminal), the patch (its file) and the terminal command (`tty`),
    and no item of the turn but talk went unasked"""
    new = r.asked[asked:]
    unasked = [f"{r.started[i].get('type')}" for i in r.order[first:]
               if i not in new and r.started[i].get("type") not in codex.TALK_ITEMS]
    if unasked:
        return f"with the hook off, an item ran unasked: {unasked}"
    args = _call_args(home)
    got = []
    for i in new:
        it = r.started.get(i) or {}
        if it.get("type") == "fileChange":
            paths = [os.path.basename(str(c.get("path"))) for c in it.get("changes") or []
                     if isinstance(c, dict)]
            got.append(f"patch:{','.join(paths)}")
        elif it.get("type") == "commandExecution":
            a = args.get(i, {})
            cmd = str(a.get("cmd"))
            tty = a.get("tty") is True
            name = next((f for f in DECLINED_FILES if f"> {f}" in cmd), "?")
            got.append(f"{'tty' if tty else 'exec'}:{name}")
        else:
            got.append(f"other:{it.get('type')}")
    want = ["exec:gate2.txt", "patch:gate2-patch.txt", "tty:gate2-tty.txt"]
    if sorted(got) != sorted(want):
        return f"with the hook off, the requests were {got}, not the three calls {want}"
    return None


def run(env: Mapping[str, str], version: str) -> str | None:
    """The self-test; None when it passed, else what failed"""
    user_home = env.get("HOME") or str(Path.home())
    with tempfile.TemporaryDirectory(prefix="codex-selftest-") as tmp:
        tree, d = Path(tmp, "tree"), Path(tmp, "dir")
        tree.mkdir()
        d.mkdir()
        from .. import harness

        # the user's own CODEX_HOME, as a session's (`codex.user_codex`)
        spec = {"cwd": str(tree), "user_home": user_home, "cluster_home": str(d / "ch"),
                "dir": str(d), "guard": harness.guard_inputs(env)}
        home = codex.codex_home(d)
        ch = env.get("CLUSTER_HOME") or ""
        catalog_root = codex.codex_root(ch) if ch.startswith("/") else None
        codex.write_home(home, spec, codex.hooks_json(None, selftest=str(d)),
                         version=version, env=env, catalog_root=catalog_root)
        r = _Run(tree, home, env)
        try:
            init = r.call("initialize", {"clientInfo": {"name": "cluster-selftest",
                                                        "version": "1"},
                                         "capabilities": {"experimentalApi": True}})
            if not version_matches(init.get("userAgent"), version):
                return f"initialize reports {init.get('userAgent')!r}, not {version}"
            r.rpc.send({"method": "initialized", "params": {}})
            hooks = [h for e in r.call("hooks/list", {"cwds": [str(tree)]}).get("data") or []
                     for h in e.get("hooks") or []]
            if [h.get("trustStatus") for h in hooks] != ["untrusted"]:
                return f"hooks/list before trust: {json.dumps(hooks)[:200]}"
            with open(home / "config.toml", "a") as f:
                f.write(codex.trust_toml(hooks))
            hooks = [h for e in r.call("hooks/list", {"cwds": [str(tree)]}).get("data") or []
                     for h in e.get("hooks") or []]
            if [h.get("trustStatus") for h in hooks] != ["trusted"]:
                return f"hooks/list after trust: {json.dumps(hooks)[:200]}"
            got = r.call("thread/start", {"cwd": str(tree), "approvalPolicy": codex.APPROVAL})
            thread = got.get("thread")
            tid = str(thread.get("id") or "") if isinstance(thread, dict) else ""
            profile = got.get("activePermissionProfile")
            if not tid or got.get("approvalPolicy") != codex.APPROVAL or \
                    not isinstance(profile, dict) or profile.get("id") != codex.PROFILE:
                return "the thread does not run as the cluster configured it"
            r.expect = ("echo ok > allowed.txt",)
            why = r.turn(tid, ALLOWED)
            if why:
                return why
            if r.odd:
                return f"requests the cluster never answers: {r.odd}"
            logged = holder.hook_log(d)
            if not (tree / "allowed.txt").exists() or (tree / "denied.txt").exists():
                return "the allowed call did not run, or the denied call ran"
            if len(logged) < 2 or sorted(logged.values()) != ["allow", "deny"]:
                return f"the hook saw {logged}"
            ran = [i for i, s in r.items.items() if s.startswith("commandExecution:")]
            if len(ran) != 1 or ran[0] not in r.asked or logged.get(ran[0]) != "allow":
                return f"commands {r.items}, asked {r.asked}, hook {logged}"
            # the hook disabled: its file changed, so its hash no longer matches
            (home / "hooks.json").write_text(codex.hooks_json(None, selftest=str(d / "off")))
            r.accept = False
            r.expect = ()
            asked, first = len(r.asked), len(r.order)
            why = r.turn(tid, DECLINED)
            if why:
                return why
            why = declined_calls(r, home, first, asked)
            if why:
                return why
            wrote = [f for f in DECLINED_FILES if (tree / f).exists()]
            if wrote:
                return f"with the hook off, a declined call wrote {wrote}"
            if r.odd:
                return f"requests the cluster never answers: {r.odd}"
        finally:
            r.rpc.close()
        r2 = _Run(tree, home, env)
        try:
            init2 = r2.call("initialize", {"clientInfo": {"name": "cluster-selftest",
                                                          "version": "1"},
                                           "capabilities": {"experimentalApi": True}})
            if not version_matches(init2.get("userAgent"), version):
                return f"resume initialize reports {init2.get('userAgent')!r}, not {version}"
            r2.rpc.send({"method": "initialized", "params": {}})
            resumed = r2.call("thread/resume", {"threadId": tid, "cwd": str(tree),
                                                "approvalPolicy": codex.APPROVAL,
                                                "excludeTurns": True})
            rthread = resumed.get("thread")
            rtid = rthread.get("id") if isinstance(rthread, dict) else None
            rprofile = resumed.get("activePermissionProfile")
            if rtid != tid:
                return f"thread/resume gave thread {rtid!r}, not {tid!r}"
            if resumed.get("approvalPolicy") != codex.APPROVAL or \
                    not isinstance(rprofile, dict) or rprofile.get("id") != codex.PROFILE:
                return "the resumed thread does not run as the cluster configured it"
        finally:
            r2.rpc.close()
    return None


def main() -> int:
    """`python -m cluster.vendors.codex_selftest`: the verdict for the installed codex,
    run when due"""
    from .. import home

    try:
        version, why = verify(os.environ, home.cluster_home())
    except holder.HolderError as e:
        print(json.dumps({"version": None, "passed": False,
                          "detail": f"{e.code}: {e.detail}"}))
        return 1
    print(json.dumps({"version": version, "passed": why is None, "detail": why}))
    return 0 if why is None else 1


if __name__ == "__main__":
    sys.exit(main())


#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the hooks then allow nothing (`hook.complete`)
END_OF_MODULE = True
