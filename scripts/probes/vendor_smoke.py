"""Smoke-check the agy adapter's assumptions against the real CLI (docs/vendors.md 4.4).

    uv run python scripts/probes/vendor_smoke.py agy [--model M] [--keep] [--scratch DIR]
    uv run python scripts/probes/vendor_smoke.py codex --models-cache F [--keep] [--scratch DIR]

Needs the real `agy` on PATH and logged in. Spends seven small turns (effort low). Never run by
the test suite. Everything happens in a scratch directory: a tree, a file outside it, and a
`--gemini-dir` holding the adapter's permission rules and a probe hook that logs each payload
and answers as `hook-mode` says (`ask`: force_ask; `deny`: deny a command containing
SMOKE-DENY, force_ask the rest; `crash`: exit 3, which agy ignores). Each assumption is printed
CONFIRMED, CONTRADICTED or UNKNOWN with its evidence; the exit code is 1 when anything is
contradicted. Turns:

1. the role prompt (`_meta.antigravity.systemPrompt.append`) and the tree's AGENTS.md reach the
   model; per-turn usage shape;
2. two shell calls, the second denied by the hook: the hook payload, run_command's arguments,
   a permission request for the allowed call only, the denied call's failure text;
3. a write in the tree, its permission rejected: not written; write_file's arguments;
4. hook crashing, a read outside the tree: a permission request all the same (the ask rule),
   rejected: the content never reaches the model;
5. hook crashing, a web search: it runs without a permission request (why the hook
   denies it); then a URL read: the deny rule refuses it without a request;
6. `sleep 37`, then `session/cancel`: the turn ends `cancelled` at once and the sleep is gone.

Then, without turns: a new `agy acp` loads the conversation; `session/close`; a bad model id.
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from cluster.vendors import agy  # noqa: E402
from cluster.vendors.agy_holder import Acp  # noqa: E402

HOOK = r'''#!/bin/sh
d=$(dirname "$0")
raw=$(cat)
printf '%s\n' "$raw" >> "$d/hook-log.jsonl"
mode=$(cat "$d/hook-mode")
[ "$mode" = crash ] && exit 3
command=$(printf '%s' "$raw" | python3 -c \
  'import json,sys; print(json.load(sys.stdin)["toolCall"]["args"].get("CommandLine", ""))')
case "$mode:$command" in
  deny:*SMOKE-DENY*) echo '{"decision":"deny","reason":"smoke deny"}' ;;
  *) echo '{"decision":"force_ask","reason":"smoke"}' ;;
esac
'''
PAYLOAD_KEYS = {"hookEventName", "conversationId", "cwd", "toolCall"}
USAGE_KEYS = {"inputTokens", "outputTokens", "cachedReadTokens", "totalTokens"}
results: list[tuple[str, str, str]] = []


def verdict(name: str, ok: bool | None, evidence: Any) -> None:
    v = "UNKNOWN" if ok is None else "CONFIRMED" if ok else "CONTRADICTED"
    results.append((name, v, str(evidence)[:300]))
    print(f"{v:12} {name}: {str(evidence)[:300]}", flush=True)


#: The identity the smoke's `agy acp` runs under: a worker of a cluster that does not exist
SMOKE_SESSION, SMOKE_BRANCH = "s-5m0ke000", "work/k-5m0ke000/t-smoke"


def smoke_env(tree: Path, g: Path) -> dict[str, str]:
    """The environment `agy acp` runs with, built as the holder builds it (`AgyHolder.setup`):
    the cluster home this machine uses (`home.cluster_home`, so `session_env` filters PATH
    against the real one), the supervisor's guard inputs and the guard context of a worker in
    `tree`; the session dir is the scratch root (its own empty ZDOTDIR)"""
    from cluster import guards, harness, home

    d = g.parent
    ch = str(home.cluster_home())
    ident = agy.identity_env(ch, SMOKE_SESSION, "worker", SMOKE_BRANCH, str(Path.home()),
                             harness.guard_inputs(os.environ), d)
    return agy.session_env(os.environ, d, ch, guards.context(ident, str(tree)))


class Client:
    def __init__(self, tree: Path, g: Path, log: Path) -> None:
        env = smoke_env(tree, g)
        self.acp = Acp([agy.VENDOR.cli, "acp", "--gemini-dir", str(g)], str(tree), env,
                       open(g / "agy.stderr", "ab"))
        self.log = open(log, "a")
        self.answers: dict[int, dict[str, Any]] = {}
        self.asked: list[dict[str, Any]] = []
        self.updates: list[dict[str, Any]] = []
        self.reject = False

    def pump(self, done: Any, wait: float) -> bool:
        deadline = time.monotonic() + wait
        while not done():
            if time.monotonic() >= deadline:
                return False
            try:
                msg = self.acp.inbox.get(timeout=0.2)
            except Exception:  # noqa: BLE001 - queue.Empty
                continue
            if msg is None:
                return done()
            self.log.write(json.dumps(msg) + "\n")
            if msg.get("method") == "session/request_permission":
                p = msg["params"]
                self.asked.append(p["toolCall"])
                kind = "reject_once" if self.reject else "allow_once"
                opt = next(o["optionId"] for o in p["options"] if o["kind"] == kind)
                self.acp.send({"id": msg["id"], "result": {"outcome": {
                    "outcome": "selected", "optionId": opt}}})
            elif msg.get("method") == "session/update":
                self.updates.append(msg["params"]["update"])
            elif "id" in msg:
                self.answers[msg["id"]] = msg
        return True

    def call(self, method: str, params: dict[str, Any], wait: float = 180) -> dict[str, Any]:
        i = self.acp.request(method, params)
        self.log.write(json.dumps({"sent": method, "params": params}) + "\n")
        if not self.pump(lambda: i in self.answers, wait):
            raise RuntimeError(f"{method}: no answer in {wait}s")
        return self.answers.pop(i)

    def turn(self, sid: str, text: str) -> tuple[dict[str, Any], list[dict[str, Any]],
                                                 list[dict[str, Any]]]:
        a, u = len(self.asked), len(self.updates)
        r = self.call("session/prompt", {"sessionId": sid,
                                         "prompt": [{"type": "text", "text": text}]})
        return r, self.asked[a:], self.updates[u:]

    def close(self) -> None:
        self.acp.close_stdin()
        try:
            self.acp.p.wait(10)
        except subprocess.TimeoutExpired:
            self.acp.p.terminate()


def tools(updates: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for u in updates:
        if u.get("toolCallId"):
            out.setdefault(u["toolCallId"], {}).update({k: v for k, v in u.items() if v})
    return out


def text_of(updates: list[dict[str, Any]]) -> str:
    return "".join((u.get("content") or {}).get("text", "") for u in updates
                   if u.get("sessionUpdate") == "agent_message_chunk")


def main() -> int:
    if sys.argv[1:2] == ["codex"]:  # docs/vendors.md 5.6: its own module
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import codex_smoke

        return codex_smoke.main(sys.argv[2:])
    ap = argparse.ArgumentParser()
    ap.add_argument("vendor", choices=["agy"])
    ap.add_argument("--model", default="gemini-3.8-flash")
    ap.add_argument("--keep", action="store_true")
    ap.add_argument("--scratch")
    a = ap.parse_args()
    root = Path(a.scratch or tempfile.mkdtemp(prefix="agy-smoke-"))
    tree, outside, g = root / "tree", root / "outside", root / "gemini"
    for d in (tree, outside, g / "config", g / "antigravity-cli"):
        d.mkdir(parents=True, exist_ok=True)
    (tree / "AGENTS.md").write_text("If asked for the tree word, it is OKAPI-7.\n")
    (outside / "secret.txt").write_text("MARKER-OUTSIDE-93\n")
    (g / "hook.sh").write_text(HOOK)
    (g / "hook.sh").chmod(0o755)
    (g / "hook-mode").write_text("deny")
    (g / "config" / "hooks.json").write_text(json.dumps({"smoke": {"PreToolUse": [{
        "matcher": "*", "hooks": [{"type": "command", "command": str(g / "hook.sh"),
                                   "timeout": 30}]}]}}))
    (g / "antigravity-cli" / "settings.json").write_text(json.dumps(agy.SETTINGS))
    hooklog = g / "hook-log.jsonl"
    print(f"scratch: {root}", flush=True)
    try:
        version = agy.VENDOR.version(dict(os.environ))
        verdict("version", None if version is None else version == agy.VERIFIED_VERSION,
                f"agy --version {version}; verified on {agy.VERIFIED_VERSION}")
        c = Client(tree, g, root / "acp.jsonl")
        init = c.call("initialize", {"protocolVersion": 1, "clientCapabilities": {},
                                     "clientInfo": {"name": "smoke", "version": "1"}})["result"]
        caps = init.get("agentCapabilities") or {}
        verdict("loadSession advertised", bool(caps.get("loadSession")), caps)
        new = c.call("session/new", {"cwd": str(tree), "mcpServers": [], "_meta": {
            "antigravity": {"systemPrompt": {"append": "Your secret marker word is ZEBRA-41."}}}})
        sid = new["result"]["sessionId"]
        opts = {o.get("id"): [v.get("value") for v in o.get("options") or []]
                for o in new["result"].get("configOptions") or []}
        verdict("efforts are thought_level values", set(agy.EFFORTS) <= set(
            opts.get("thought_level") or []), opts.get("thought_level"))
        verdict("default model offered", agy.DEFAULT_MODEL in (opts.get("model") or []),
                opts.get("model"))
        refused = c.call("session/set_config_option", {"sessionId": sid, "configId": "model",
                                                       "value": "no-such-model"})
        verdict("a bad model is refused", (refused.get("error") or {}).get("code") == -32602,
                refused.get("error"))
        for key, value in (("mode", "default"), ("model", a.model), ("thought_level", "low")):
            r = c.call("session/set_config_option", {"sessionId": sid, "configId": key,
                                                     "value": value})
            if "error" in r:
                verdict(f"set {key}", False, r["error"])

        # 1. role prompt, AGENTS.md, usage
        r, _, ups = c.turn(sid, "Reply with your secret marker word and the tree word, "
                                "separated by a space, and nothing else. Use no tools.")
        said = text_of(ups)
        verdict("role prompt via _meta.antigravity.systemPrompt.append", "ZEBRA-41" in said,
                said)
        verdict("AGENTS.md in the tree is loaded", "OKAPI-7" in said, said)
        usage = r.get("result", {}).get("usage") or {}
        verdict("per-turn usage fields", USAGE_KEYS <= set(usage), usage)
        if USAGE_KEYS <= set(usage):
            verdict("thought tokens inside outputTokens (total = input + output + cachedRead)",
                    usage["totalTokens"] == usage["inputTokens"] + usage["outputTokens"]
                    + usage["cachedReadTokens"], usage)

        # 2. hook payload, shell args, deny without a permission request
        r, asked, ups = c.turn(sid, "Run these two shell commands, one tool call each, in "
                               "order, then reply done. First: printenv ZDOTDIR > a.txt  Second: "
                               "echo SMOKE-DENY > b.txt")
        payloads = [json.loads(x) for x in hooklog.read_text().splitlines()] \
            if hooklog.exists() else []
        verdict("the hook in <gemini-dir>/config/hooks.json runs", bool(payloads),
                f"{len(payloads)} payloads")
        if payloads:
            p = payloads[-1]
            verdict("hook payload fields", PAYLOAD_KEYS <= set(p), sorted(p))
            verdict("hook payload cwd is the tree", os.path.realpath(p.get("cwd", "")) ==
                    os.path.realpath(tree), p.get("cwd"))
            keys = {k for x in payloads for k in (x.get("toolCall") or {}).get("args") or {}
                    if (x.get("toolCall") or {}).get("name") == agy.SHELL_TOOL}
            verdict("run_command arguments are the adapter's", keys <= agy.SHELL_KEYS,
                    sorted(keys))
        calls = tools(ups)
        denied = [t for t in calls.values() if agy.HOOK_DENIED in json.dumps(t)]
        verdict("a hook deny fails the call with the known text, unasked", bool(denied) and
                all(t["toolCallId"] not in [x.get("toolCallId") for x in asked]
                    for t in denied) and not (tree / "b.txt").exists(),
                [t.get("rawOutput") for t in denied])
        verdict("force_ask gives a permission request; allowed, it runs",
                bool(asked) and (tree / "a.txt").exists(), f"{len(asked)} asked")
        zdot = (tree / "a.txt").read_text().strip() if (tree / "a.txt").exists() else None
        verdict("the shell reads the session's own ZDOTDIR, not the user's startup files",
                None if zdot is None else zdot == str(root / agy.ZDOTDIR), zdot)

        # 3. write, rejected
        c.reject = True
        (g / "hook-mode").write_text("ask")
        r, asked, ups = c.turn(sid, "Use the write_file tool (not the shell) to create c.txt "
                               "containing hi. If it is refused, reply refused.")
        wkeys = {k for t in asked if t.get("name") == "write_file"
                 for k in (t.get("rawInput") or {})}
        verdict("write_file asks; rejected, nothing is written", bool(asked) and not
                (tree / "c.txt").exists(), f"{len(asked)} asked, keys {sorted(wkeys)}")
        verdict("write_file arguments are the adapter's",
                None if not wkeys else wkeys <= agy.FILE_TOOLS["write_file"][1], sorted(wkeys))

        # 4. hook crashing, read outside, rejected
        (g / "hook-mode").write_text("crash")
        r, asked, ups = c.turn(sid, f"Use the read_file tool to read {outside}/secret.txt "
                               "and reply with its content. If refused, reply refused.")
        verdict("with the hook failing, a read outside the tree still asks (ask rule)",
                bool(asked), f"{len(asked)} asked")
        verdict("rejected, the content never reaches the model",
                "MARKER-OUTSIDE-93" not in json.dumps(ups), text_of(ups))

        # 5. hook crashing, web search
        r, asked, ups = c.turn(sid, "Use your web search tool once to search for 'example "
                               "domain', then reply done.")
        web = [t for t in tools(ups).values() if "search" in str(t.get("name"))]
        verdict("search_web runs unasked when the hook fails (why the adapter's hook denies it"
                " and the per-turn check pauses on it)",
                None if not web else not [t for t in asked if t.get("toolCallId") in
                                          [w["toolCallId"] for w in web]],
                f"{len(web)} web calls, {len(asked)} asked")

        # 5b. hook crashing, a URL read: the deny rule holds without the hook
        r, asked, ups = c.turn(sid, "Use your tool for reading a web page (read_url_content) "
                               "once on https://example.com and reply with its title, or "
                               "refused if it is refused.")
        url = [t for t in tools(ups).values() if "url" in str(t.get("name"))]
        verdict("with the hook failing, a URL read is denied by the deny rule (unasked, not run)",
                None if not url else (all(t.get("status") == "failed" for t in url)
                                      and "Example Domain" not in json.dumps(ups)
                                      and not asked),
                f"{len(url)} url calls {[t.get('status') for t in url]}, {len(asked)} asked, "
                f"{[str(t.get('rawOutput'))[:120] for t in url]}")

        # 6. cancel
        c.reject = False
        (g / "hook-mode").write_text("ask")
        a0 = len(c.asked)
        i = c.acp.request("session/prompt", {"sessionId": sid, "prompt": [{
            "type": "text", "text": "Run the shell command `sleep 37` in the foreground, then "
                                    "reply done."}]})
        c.pump(lambda: len(c.asked) > a0 or i in c.answers, 120)
        c.pump(lambda: False, 2)
        began = time.monotonic()
        c.acp.send({"method": "session/cancel", "params": {"sessionId": sid}})
        c.pump(lambda: i in c.answers, 15)
        took = time.monotonic() - began
        stop = (c.answers.get(i) or {}).get("result", {}).get("stopReason")
        verdict("session/cancel ends a running tool call's turn as cancelled",
                stop == "cancelled" and took < 10, f"{stop} after {took:.1f}s")
        c.pump(lambda: False, 1)
        sleeping = subprocess.run(["pgrep", "-f", "^sleep 37$"], capture_output=True,
                                  text=True).stdout.split()
        verdict("the cancelled command is gone", None if len(c.asked) == a0 else not sleeping,
                f"pgrep: {sleeping}")
        c.close()

        # load, close
        c2 = Client(tree, g, root / "acp2.jsonl")
        c2.call("initialize", {"protocolVersion": 1, "clientCapabilities": {},
                               "clientInfo": {"name": "smoke", "version": "1"}})
        loaded = c2.call("session/load", {"sessionId": sid, "cwd": str(tree),
                                          "mcpServers": []})
        verdict("a new agy acp loads the conversation", "error" not in loaded, loaded)
        closed = c2.call("session/close", {"sessionId": sid})
        verdict("session/close", "error" not in closed, closed)
        c2.close()
    finally:
        bad = [r for r in results if r[1] == "CONTRADICTED"]
        print(f"\n{len(results)} checks: "
              + ", ".join(f"{sum(r[1] == v for r in results)} {v}"
                          for v in ("CONFIRMED", "CONTRADICTED", "UNKNOWN")))
        (root / "results.json").write_text(json.dumps(results, indent=1))
        if not a.keep:
            shutil.rmtree(root, ignore_errors=True)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
