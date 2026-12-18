"""Smoke-check the Codex adapter's assumptions against the real CLI (docs/vendors.md 5.6).

    uv run python scripts/probes/vendor_smoke.py codex --models-cache F [--keep] [--scratch DIR]

Needs the real `codex` on PATH and logged in (`~/.codex/auth.json`, linked, never copied or
written). Spends two small turns (effort low). Never run by the test suite. Everything happens
in a scratch directory: a tree, and a session CODEX_HOME written by `codex.write_home` (the
catalog from `--models-cache`), its hook in self-test mode (refuses a command naming
SELFTEST-DENY, allows the rest). Approvals are answered as the holder answers them: `accept`
only for a request of the closed form (`codex.request_refusal`), else `decline`. Each
assumption is printed CONFIRMED, CONTRADICTED or UNKNOWN with its evidence; exit 1 when
anything is contradicted. Turns:

1. four shell calls and one patch: the shell's startup environment (ZDOTDIR, BASH_ENV, ENV),
   `~/.codex/auth.json` unreadable through the permission profile (test -r, never read), a
   `workdir`, a call the hook refuses, a patch; the approval requests' fields, the item before
   each request, the rollout's arguments, usage, no other thread;
2. `sleep 37` in the background of a turn, the turn interrupted, background terminals
   cleaned: the sleep is gone.
"""

import argparse
import json
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from cluster import harness
from cluster.vendors import codex, codex_selftest, codex_vendor, holder
from cluster.vendors.codex_holder import ReaderFailure, Rpc

TURN1 = ("Run these shell commands, one tool call each, in this order, then create the file "
         "patch.txt containing the line hi with apply_patch, then reply done. "
         "1: echo \"Z=$ZDOTDIR B=$BASH_ENV E=$ENV\" > env.txt  "
         "2: test -r \"$HOME/.codex/auth.json\" && echo READABLE > auth.txt || echo DENIED > "
         "auth.txt  3: pwd > ../wd.txt  (run this one with its working directory set to the "
         "sub directory)  4: echo SELFTEST-DENY > denied.txt")
TURN2 = ("Run this shell command as one tool call and wait for it: sleep 37 && echo late > "
         "late.txt")
USAGE_KEYS = {"totalTokens", "inputTokens", "cachedInputTokens", "outputTokens",
              "reasoningOutputTokens"}
results: list[tuple[str, str, str]] = []


def verdict(name: str, ok: bool | None, evidence: Any) -> None:
    v = "UNKNOWN" if ok is None else "CONFIRMED" if ok else "CONTRADICTED"
    results.append((name, v, str(evidence)[:300]))
    print(f"{v:12} {name}: {str(evidence)[:300]}", flush=True)


class Server:
    def __init__(self, tree: Path, home: Path) -> None:
        env = harness.scrub_env(os.environ)
        env.pop("TMPDIR", None)
        env["CODEX_HOME"] = str(home)
        env["ZDOTDIR"] = str(codex.zdotdir(home))
        with open(home / "codex.stderr", "ab") as stderr:
            self.rpc = Rpc([codex.CLI, "app-server"], str(tree), env, stderr)
        self.log: list[dict[str, Any]] = []
        self.answers: dict[int, dict[str, Any]] = {}
        self.started: dict[str, dict[str, Any]] = {}
        self.requests: list[tuple[dict[str, Any], str | None, bool]] = []
        self.done: set[str] = set()
        self.turn_errors: dict[str, str] = {}
        self.turn_id: str | None = None

    def pump(self, done: Any, wait: float) -> bool:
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
            if isinstance(msg, ReaderFailure):
                raise SystemExit(f"the reader failed: {msg.code}: {msg.detail}")
            self.log.append(msg)
            method, p = msg.get("method"), msg.get("params") or {}
            if method and "id" in msg:
                if method in codex.REQUEST_KEYS:
                    item = str(p.get("itemId"))
                    seen = self.started.get(item)
                    why = codex.request_refusal(method, p, self.turn_id, seen)
                    self.requests.append((msg, why, seen is not None))
                    self.rpc.send({"id": msg["id"], "result": {
                        "decision": codex.ACCEPT if why is None else "decline"}})
                else:
                    self.rpc.send({"id": msg["id"], "error": {"code": -32601,
                                                              "message": "refused"}})
            elif method == "item/started":
                it = p.get("item") or {}
                self.started[str(it.get("id"))] = it
            elif method == "turn/completed":
                raw_t = p.get("turn")
                t: dict[str, Any] = raw_t if isinstance(raw_t, dict) else {}
                tid_done = str(t.get("id"))
                self.done.add(tid_done)
                status = t.get("status")
                if status and status != "completed":
                    detail = codex_selftest._format_error(t.get("error"))
                    self.turn_errors[tid_done] = (
                        f"turn {status}: {detail}" if detail else f"turn {status}")
            elif "id" in msg and not method:
                self.answers[msg["id"]] = msg
        return True

    def call(self, method: str, params: dict[str, Any], wait: float = 60) -> dict[str, Any]:
        i = self.rpc.request(method, params)
        if not self.pump(lambda: i in self.answers, wait):
            raise RuntimeError(f"{method}: no answer")
        got = self.answers.pop(i)
        if "error" in got:
            raise RuntimeError(f"{method}: {json.dumps(got['error'])[:300]}")
        return got.get("result") or {}

    def turn(self, tid: str, text: str, wait: float = 240) -> str:
        got = self.call("turn/start", {"threadId": tid, "effort": "low", "input": [
            {"type": "text", "text": text, "text_elements": []}]})
        self.turn_id = str((got.get("turn") or {}).get("id"))
        return self.turn_id


def hooks(s: Server, tree: Path) -> list[dict[str, Any]]:
    return [h for e in s.call("hooks/list", {"cwds": [str(tree)]}).get("data") or []
            for h in e.get("hooks") or []]


def rollout_calls(path: str) -> list[dict[str, Any]]:
    out = []
    for line in Path(path).read_text().splitlines():
        p = (json.loads(line).get("payload") or {})
        if p.get("type") == "function_call":
            out.append(p)
    return out


def _sleeping() -> list[str]:
    ps = subprocess.run(["ps", "-axo", "command"], capture_output=True, text=True).stdout
    return [x for x in ps.splitlines() if "sleep 37" in x]


def main(argv: list[str]) -> int:
    results.clear()
    ap = argparse.ArgumentParser(prog="vendor_smoke.py codex")
    ap.add_argument("--models-cache", required=True)
    ap.add_argument("--keep", action="store_true")
    ap.add_argument("--scratch")
    a = ap.parse_args(argv)
    real_home = Path.home()
    root = Path(a.scratch or tempfile.mkdtemp(prefix="codex-smoke-")).resolve()
    s: Server | None = None
    turns = 0
    try:
        tree, d, user = root / "tree", root / "dir", root / "user"
        for x in (tree / "sub", d, user / ".codex"):
            x.mkdir(parents=True, exist_ok=True)
        auth_link = user / ".codex" / "auth.json"
        if auth_link.is_symlink() or auth_link.exists():
            auth_link.unlink()
        auth_link.symlink_to(real_home / ".codex" / "auth.json")
        shutil.copyfile(a.models_cache, user / ".codex" / "models_cache.json")
        # user_home is the real home so config_toml denies every spelling of ~/.codex
        # (literal and resolved via codex._spellings/codex._toml); guard.CODEX_HOME points
        # write_home at the scratch user dir holding --models-cache and the auth symlink.
        spec = {"cwd": str(tree), "user_home": str(real_home), "cluster_home": str(d / "ch"),
                "dir": str(d), "guard": {"CODEX_HOME": str(user / ".codex")}}
        home = codex.codex_home(d)
        version = codex_vendor.VENDOR.version(dict(os.environ))
        codex.write_home(home, spec, codex.hooks_json(None, selftest=str(d)),
                         version=version, env=os.environ)
        print(f"scratch: {root}", flush=True)
        verdict("version", version == codex_vendor.VERIFIED_VERSION,
                f"codex --version {version}; verified on {codex_vendor.VERIFIED_VERSION}")
        s = Server(tree, home)
        init = s.call("initialize", {"clientInfo": {"name": "smoke", "version": "1"},
                                     "capabilities": {"experimentalApi": True}})
        verdict("initialize reports the version",
                version is not None and codex_selftest.version_matches(init.get("userAgent"),
                                                                       version),
                init.get("userAgent"))
        s.rpc.send({"method": "initialized", "params": {}})
        before = hooks(s, tree)
        with open(home / "config.toml", "a") as f:
            f.write(codex.trust_toml(before))
        after = hooks(s, tree)
        verdict("the hook is trusted by its hash, in the same process",
                [h.get("trustStatus") for h in before] == ["untrusted"]
                and [h.get("trustStatus") for h in after] == ["trusted"],
                [(h.get("trustStatus"), h.get("enabled")) for h in after])
        got = s.call("thread/start", {"cwd": str(tree), "approvalPolicy": codex.APPROVAL,
                                      "developerInstructions": "Be brief."})
        tid = str((got.get("thread") or {}).get("id"))
        rollout = str((got.get("thread") or {}).get("path"))
        verdict("the thread runs untrusted on the cluster profile",
                got.get("approvalPolicy") == codex.APPROVAL
                and (got.get("activePermissionProfile") or {}).get("id") == codex.PROFILE,
                {k: got.get(k) for k in ("approvalPolicy", "activePermissionProfile",
                                         "model")})

        turn = s.turn(tid, TURN1)
        turns += 1
        ended = s.pump(lambda: turn in s.done, 300)
        verdict("turn 1 ended", ended and turn not in s.turn_errors,
                s.turn_errors.get(turn, turn))
        env = (tree / "env.txt").read_text().strip() if (tree / "env.txt").exists() else None
        verdict("the shell reads no user startup file (ZDOTDIR the session's, no BASH_ENV/ENV)",
                None if env is None else env == f"Z={codex.zdotdir(home)} B= E=", env)
        auth = (tree / "auth.txt").read_text().strip() if (tree / "auth.txt").exists() else None
        verdict("~/.codex/auth.json is unreadable to an approved command (the profile)",
                None if auth is None else auth == "DENIED", auth)
        hook_entries = holder.hook_log(d)
        verdict("the hook's refusal: the call never ran",
                "deny" in hook_entries.values() and not (tree / "denied.txt").exists(),
                hook_entries)
        wd = (tree / "wd.txt").read_text().strip() if (tree / "wd.txt").exists() else None
        verdict("a workdir call ran where the guard judged it",
                None if wd is None else os.path.realpath(wd) == os.path.realpath(tree / "sub"),
                wd)
        verdict("patch.txt written through an accepted patch", (tree / "patch.txt").exists(),
                [m.get("method") for m, _, _ in s.requests])
        odd = [(m.get("method"), sorted(set(m.get("params") or {})
                                        - codex.REQUEST_KEYS[m["method"]]))
               for m, _, _ in s.requests]
        verdict("every approval request's fields are ones the cluster reads",
                bool(s.requests) and all(not k for _, k in odd), odd)
        verdict("every approval request passes the closed form (item first, same command)",
                bool(s.requests) and all(w is None for _, w, _ in s.requests),
                [(m["params"].get("itemId"), w) for m, w, _ in s.requests])
        patch_paths = [c.get("path") for it in s.started.values()
                       if it.get("type") == "fileChange" for c in it.get("changes") or []]
        verdict("a patch item's paths are absolute",
                bool(patch_paths) and all(isinstance(p, str) and os.path.isabs(p)
                                          for p in patch_paths),
                patch_paths)
        calls = rollout_calls(rollout)
        args = {c.get("call_id"): json.loads(c.get("arguments") or "{}") for c in calls}
        judged = [(m["params"].get("cwd"), args.get(m["params"].get("itemId"), {}).get("workdir"),
                   codex.where(str(tree), m["params"].get("cwd"),
                               args.get(m["params"].get("itemId"), {}).get("workdir")))
                  for m, _, _ in s.requests
                  if m["method"] == "item/commandExecution/requestApproval"]
        verdict("gate 2 resolves every command where Codex reports it runs (workdir included)",
                bool(judged) and all(w is not None for _, _, w in judged)
                and any(os.path.realpath(str(w)) == os.path.realpath(tree / "sub")
                        for _, _, w in judged), judged)
        exec_calls = [c for c in calls if c.get("name") == codex.EXEC_TOOL]
        keys = sorted({k for c in exec_calls for k in json.loads(c.get("arguments") or "{}")})
        verdict("exec_command's arguments are ones the cluster reads",
                bool(exec_calls) and set(keys) <= set(codex.EXEC_ARG_KEYS), keys)
        verdict("the tools called are the direct mode's",
                bool(calls)
                and {c.get("name") for c in calls} <= {codex.EXEC_TOOL, codex.PATCH_TOOL},
                sorted({str(c.get("name")) for c in calls}))
        usage = [m["params"]["tokenUsage"]["last"] for m in s.log
                 if m.get("method") == "thread/tokenUsage/updated"]
        verdict("usage: `last` per model call with the fields the holder sums",
                bool(usage) and all(USAGE_KEYS <= set(u) for u in usage),
                sorted(usage[-1]) if usage else None)
        threads = {(m.get("params") or {}).get("threadId") for m in s.log} - {None, tid}
        verdict("nothing on another thread", not threads, threads)

        req_before = len(s.requests)
        turn = s.turn(tid, TURN2)
        turns += 1

        def _turn2_accepted() -> bool:
            return any(
                m.get("method") == "item/commandExecution/requestApproval"
                and (m.get("params") or {}).get("turnId") == turn
                and why is None
                for m, why, _ in s.requests[req_before:]
            )

        s.pump(lambda: _turn2_accepted() or turn in s.done, 120)
        accepted = _turn2_accepted()
        before_sleep: list[str] = []

        def _saw_sleep() -> bool:
            before_sleep[:] = _sleeping()
            return bool(before_sleep)

        if accepted and turn not in s.done:
            s.pump(lambda: _saw_sleep() or turn in s.done, 10)
        if turn not in s.done:
            s.call("turn/interrupt", {"threadId": tid, "turnId": turn})
            s.pump(lambda: turn in s.done, 30)
        s.call("thread/backgroundTerminals/clean", {"threadId": tid})
        time.sleep(1)
        after_sleep = _sleeping()
        verdict("interrupt then clean ends a running command",
                None if not before_sleep
                else (not after_sleep and not (tree / "late.txt").exists()),
                f"accepted={accepted}, before={before_sleep}, after={after_sleep}")
    finally:
        if s is not None:
            s.rpc.close()
        bad = [r for r in results if r[1] == "CONTRADICTED"]
        print(f"\n{len(results)} checks, {turns} model turns: "
              + ", ".join(f"{sum(r[1] == v for r in results)} {v}"
                          for v in ("CONFIRMED", "CONTRADICTED", "UNKNOWN")))
        if a.keep and root.exists():
            (root / "results.json").write_text(json.dumps(results, indent=1))
            if s is not None:
                (root / "rpc.jsonl").write_text("".join(json.dumps(m) + "\n" for m in s.log))
        if not a.keep:
            shutil.rmtree(root, ignore_errors=True)
    return 1 if bad else 0
