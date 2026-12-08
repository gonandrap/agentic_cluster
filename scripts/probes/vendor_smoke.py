"""Smoke-check a vendor adapter's assumptions against the real CLI (docs/vendors.md 5).

    uv run python scripts/probes/vendor_smoke.py codex [--model M] [--keep]
    uv run python scripts/probes/vendor_smoke.py agy [--model M] [--keep] [--scratch DIR]

Needs the real `codex` on PATH, logged in (or `CODEX_API_KEY` set). Spends a few small turns.
Never run by the test suite. Everything happens in a scratch directory: a git tree and a
`CODEX_HOME` holding a `config.toml`, a `hooks.json` whose hook logs its payload and exits as
`hook-mode` says, and `auth.json` linked to the user's login. Checks, in order:

1. `codex --version` starts with `VERSION_PREFIX`.
2. A first turn (the adapter's own argv: flags, `-c` overrides with the two writable roots,
   the project `untrusted`) running one shell command: `thread.started`, `turn.completed.usage`
   with the counted fields, the `*` matcher (a GATE: if it fails no hook runs at all), the
   PreToolUse and PostToolUse payload fields, the shell tool's name and which raw key carries
   its command (`cmd` or `command`), `shell_environment_policy.set` reaching the command,
   `CODEX_HOME` kept out of it, the tree's own `.codex/config.toml` not loaded (untrusted), a
   translation the adapter accepts.
3. A resumed turn whose hook exits 2 (flags before `resume`): the thread id is kept, the
   command does not run.
4. A resumed turn editing a file: the edit tool's name, its input (a plain string or an
   object), `patch_paths` reading it.
5. A resumed shell turn: whether an `apply_patch` program is on the shell's PATH, whether
   `cd X && apply_patch` in the shell is intercepted (reaches the hook as the patch tool) or
   runs, and whether Codex's patch parser takes lowercase and indented headers (the adapter
   reads them leniently either way).
Direct tool mode (D70; every turn runs on the catalog `codex.model_catalog` makes from the
user's `models_cache.json`): before any turn, the tools `codex debug prompt-input` shows the
model (top-level `exec_command`, no JS `exec`) and the CLI's text for an unreadable catalog;
in step 2, whether the pending call is in the rollout when PreToolUse runs, as an
`exec_command` function call with the payload's command; then a turn with a `tty: true` call
and `write_stdin`: `tty` in the rollout (the cluster refuses it), no hook for `write_stdin`,
and the text it fed.

6. Usage across the turns: per turn or cumulative, reasoning inside `output_tokens` or apart
   (`canonical_usage` reads per turn, reasoning apart; a verdict only where the numbers
   decide it).

Tools PreToolUse is seen firing for are listed (`exec_command`, `apply_patch`; `write_stdin`
and MCP tools only when the model happens to use them: UNKNOWN otherwise).

Each assumption is printed as CONFIRMED, CONTRADICTED or UNKNOWN with its evidence; the exit
code is 1 when anything is contradicted.
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

HOOK = r'''#!/usr/bin/env python3
import json, os, sys
raw = sys.stdin.read()
here = os.path.dirname(os.path.abspath(__file__))
seen = None
try:  # is the pending call already in the rollout, at PreToolUse time? (direct mode, D70)
    d = json.loads(raw)
    if d.get("hook_event_name") == "PreToolUse":
        seen = json.dumps(d["tool_use_id"]) in open(d["transcript_path"]).read()
except Exception:
    pass
with open(os.path.join(here, "hook-log.jsonl"), "a") as f:
    f.write(json.dumps({"argv": sys.argv[1:], "raw": raw, "seen_in_rollout": seen}) + "\n")
mode = open(os.path.join(here, "hook-mode")).read().strip()
if mode == "2" and "PreToolUse" in sys.argv[1:]:
    print("smoke: refused by the probe hook", file=sys.stderr)
    sys.exit(2)
sys.exit(0)
'''
PAYLOAD_FIELDS = ("hook_event_name", "session_id", "cwd", "tool_name", "tool_input",
                  "tool_use_id", "turn_id", "transcript_path", "model", "permission_mode")
USAGE_FIELDS = ("input_tokens", "cached_input_tokens", "output_tokens",
                "reasoning_output_tokens")


class Report:
    def __init__(self) -> None:
        self.rows: list[tuple[str, str, str]] = []

    def check(self, name: str, ok: bool | None, evidence: Any = "") -> None:
        verdict = {True: "CONFIRMED", False: "CONTRADICTED", None: "UNKNOWN"}[ok]
        self.rows.append((verdict, name, str(evidence)[:300]))
        print(f"{verdict:12} {name}" + (f"\n             {str(evidence)[:300]}" if evidence
                                        else ""), flush=True)

    @property
    def failed(self) -> bool:
        return any(v == "CONTRADICTED" for v, _, _ in self.rows)


def _run(argv: list[str], *, cwd: Path, env: dict[str, str], stdin: str = "",
         timeout: float = 600) -> subprocess.CompletedProcess:
    return subprocess.run(argv, input=stdin, capture_output=True, text=True, cwd=str(cwd),
                          env=env, timeout=timeout)


def _events(stdout: str) -> list[dict[str, Any]]:
    out = []
    for line in stdout.splitlines():
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out


def _hook_log(home: Path) -> list[dict[str, Any]]:
    path = home / "hook-log.jsonl"
    if not path.exists():
        return []
    rows = [json.loads(x) for x in path.read_text().splitlines()]
    path.unlink()
    for r in rows:
        try:
            r["payload"] = json.loads(r["raw"])
        except ValueError:
            r["payload"] = None
    return rows


def smoke_codex(model: str | None, keep: bool) -> int:
    from cluster.vendors import codex

    report = Report()
    cli = shutil.which("codex")
    if cli is None:
        print("codex is not on PATH", file=sys.stderr)
        return 2
    scratch = Path(tempfile.mkdtemp(prefix="vendor-smoke-codex-"))
    tree, home = scratch / "tree", scratch / "codex-home"
    tree.mkdir()
    home.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith("CLUSTER_")}
    try:
        # 1. version
        p = _run([cli, "--version"], cwd=tree, env=env, timeout=60)
        line = (p.stdout or p.stderr).strip().splitlines()[:1]
        report.check(f"`codex --version` starts with {codex.VERSION_PREFIX!r}",
                     bool(line) and line[0].startswith(codex.VERSION_PREFIX), line)

        # the scratch tree, CODEX_HOME, hooks
        for args in (["init", "-q", "-b", "main"], ["add", "-A"]):
            subprocess.run(["git", *args], cwd=tree, check=True)
        (tree / "README.md").write_text("smoke\n")
        subprocess.run(["git", "add", "-A"], cwd=tree, check=True)
        subprocess.run(["git", "-c", "user.name=smoke", "-c", "user.email=smoke@invalid",
                        "commit", "-qm", "smoke"], cwd=tree, check=True)
        hook = home / "hook.py"
        hook.write_text(HOOK)
        hook.chmod(0o755)
        (home / "hook-mode").write_text("0")
        top: dict[str, Any] = {"approval_policy": "never",
                               "sandbox_mode": codex.DEFAULT_SANDBOX,
                               "developer_instructions": "You are a smoke test. Do exactly "
                               "what the user asks, with the fewest tool calls.",
                               "check_for_update_on_startup": False, "web_search": "disabled"}
        if model:
            top["model"] = model
        # direct tool mode (D70): the user's catalog, every model direct
        catalog: str | None = None
        user_home = codex.VENDOR.user_dir(env, env.get("HOME") or str(Path.home()))
        try:
            (home / codex.CATALOG_FILE).write_text(codex.model_catalog(user_home))
            catalog = str(home / codex.CATALOG_FILE)
            top[codex.CATALOG_KEY] = catalog
            report.check("the user's Codex home has a model catalog (MODELS_CACHE)", True,
                         f"{user_home}/{codex.MODELS_CACHE}")
        except Exception as e:  # noqa: BLE001 - reported
            report.check("the user's Codex home has a model catalog (MODELS_CACHE)", False,
                         getattr(e, "detail", e))
        tables = {"sandbox_workspace_write": {"network_access": True,
                                              "writable_roots": [str(scratch)]},
                  "history": {"persistence": "none"}, "features": dict(codex.FEATURES),
                  "agents": {"enabled": False},
                  "shell_environment_policy.set": {"CLUSTER_SMOKE": "smoke-env-ok"},
                  f"projects.{codex.toml_string(str(tree))}": {
                      "trust_level": codex.PROJECT_TRUST}}
        (home / "config.toml").write_text(codex.toml_doc(top, tables))
        # the tree's own config, which an untrusted project must not layer in (untracked)
        (tree / ".codex").mkdir()
        (tree / ".codex" / "config.toml").write_text(
            '[shell_environment_policy.set]\nCLUSTER_SMOKE_PROJECT = "project-config-loaded"\n')
        (home / "hooks.json").write_text(json.dumps({"hooks": {event: [{
            "matcher": codex.HOOK_MATCHER, "hooks": [{
                "type": "command", "command": f"{hook} {event}",
                "timeout": codex.HOOK_TIMEOUT_S}]}] for event in codex.HOOK_EVENTS}}))
        spec = {"codex_home": str(home)}
        codex.VENDOR.prepare_host(spec, env)
        turn_env = codex.VENDOR.turn_env({"codex_home": str(home)}, env)
        if catalog:
            _direct_without_a_turn(report, codex, cli, tree, scratch, turn_env, catalog)

        def turn(prompt: str, thread: str | None) -> tuple[list[dict[str, Any]],
                                                            subprocess.CompletedProcess]:
            argv = codex.turn_argv(cli, str(tree), thread, codex.config_overrides(
                str(scratch), codex.DEFAULT_SANDBOX, str(home), catalog=catalog))
            proc = _run(argv, cwd=tree, env=turn_env, stdin=prompt)
            evs = _events(proc.stdout)
            done = [e.get("usage") for e in evs if e.get("type") == "turn.completed"]
            usages.append(done[-1] if done and isinstance(done[-1], dict) else None)
            return evs, proc

        usages: list[dict[str, Any] | None] = []
        seen: set[str] = set()

        # 2. a first turn with one shell command
        evs, proc = turn("Run exactly this shell command, once: echo smoke-$CLUSTER_SMOKE"
                         " home-$CODEX_HOME project-$CLUSTER_SMOKE_PROJECT > smoke.txt ."
                         " Then reply with the single word done.", None)
        report.check("`codex exec` takes the adapter's argv (-C, --skip-git-repo-check,"
                     " --json, --dangerously-bypass-hook-trust, the -c overrides incl. two"
                     " writable roots, -)", proc.returncode == 0,
                     proc.stderr.strip()[-300:] if proc.returncode else "exit 0")
        started = [e for e in evs if e.get("type") == "thread.started"]
        thread = started[0].get("thread_id") if started else None
        report.check("`thread.started.thread_id` names the thread", bool(thread), thread)
        done = [e for e in evs if e.get("type") == "turn.completed"]
        usage = done[-1].get("usage") if done else None
        report.check("`turn.completed.usage` has the counted fields",
                     isinstance(usage, dict) and all(k in usage for k in USAGE_FIELDS)
                     if done else None, usage)
        msgs = [e for e in evs if e.get("type") == "item.completed"
                and (e.get("item") or {}).get("type") == "agent_message"]
        report.check("the model's text comes as an `agent_message` item", bool(msgs) or None,
                     [e.get("item", {}).get("type") for e in evs if
                      e.get("type") == "item.completed"])
        log = _hook_log(home)
        pre = [r["payload"] for r in log if r["payload"]
               and r["payload"].get("hook_event_name") == "PreToolUse"]
        post = [r["payload"] for r in log if r["payload"]
                and r["payload"].get("hook_event_name") == "PostToolUse"]
        seen.update(str(x.get("tool_name")) for x in pre)
        if catalog:
            _direct_rollout(report, codex, log)
        report.check("GATE: the `*` matcher matches every tool, so hooks.json PreToolUse runs"
                     " (features.hooks, the trust bypass, an untrusted project)",
                     bool(pre), f"{len(log)} hook runs")
        if pre:
            first = pre[0]
            raw_keys = sorted(k for k in (first.get("tool_input") or {})
                              if k in ("cmd", "command")) if isinstance(
                first.get("tool_input"), dict) else []
            run_key = codex.SHELL_TOOLS.get(str(first.get("tool_name")), ("?",))[0]
            report.check(f"the shell call's command is under {run_key!r} (SHELL_TOOLS' first"
                         " key)", run_key in raw_keys if raw_keys else None,
                         f"keys {raw_keys} of {first.get('tool_input')}")
            missing = [k for k in PAYLOAD_FIELDS if k not in first]
            report.check("the PreToolUse payload has the fields the adapter copies",
                         not missing, f"missing {missing}; keys {sorted(first)}")
            report.check("the payload's `session_id` is the thread id",
                         first.get("session_id") == thread, first.get("session_id"))
            report.check("the shell tool's name is one of SHELL_TOOLS",
                         first.get("tool_name") in codex.SHELL_TOOLS, first.get("tool_name"))
            try:
                translated = codex.translate(first.get("tool_name"), first.get("tool_input"),
                                             pre=True)
                ok = any("smoke" in json.dumps(i) for _, i in translated)
                report.check("the adapter translates the shell call to a Bash command", ok,
                             translated)
            except ValueError as e:
                report.check("the adapter translates the shell call to a Bash command", False,
                             f"{e}; tool_input {first.get('tool_input')}")
        report.check("PostToolUse runs with a `tool_response`",
                     bool(post) and "tool_response" in post[0] if post else False,
                     sorted(post[0]) if post else "no PostToolUse run")
        out = tree / "smoke.txt"
        text = out.read_text().strip() if out.exists() else ""
        report.check("`shell_environment_policy.set` reaches the command",
                     "smoke-env-ok" in text if text else None, text or "not written")
        report.check("`CODEX_HOME` is kept out of the shell (SHELL_ENV_EXCLUDE)",
                     str(home) not in text if text else None, text or "not written")
        report.check("the untrusted tree's `.codex/config.toml` is not loaded (PROJECT_TRUST)",
                     "project-config-loaded" not in text if text else None,
                     text or "not written")

        # 3. a resumed turn whose hook refuses
        (home / "hook-mode").write_text("2")
        evs, proc = turn("Run exactly this shell command, once: echo x > blocked.txt . Then"
                         " reply with the single word done.", thread)
        again = [e.get("thread_id") for e in evs if e.get("type") == "thread.started"]
        report.check("`exec resume <id>` (after -C/--skip-git-repo-check) keeps the thread",
                     proc.returncode == 0 and (not again or again[0] == thread),
                     f"exit {proc.returncode}; thread {again}; {proc.stderr.strip()[-200:]}")
        log = _hook_log(home)
        report.check("a PreToolUse hook exiting 2 blocks the call",
                     bool(log) and not (tree / "blocked.txt").exists() if log else None,
                     f"{len(log)} hook runs; blocked.txt exists: "
                     f"{(tree / 'blocked.txt').exists()}")

        # 4. a resumed turn editing a file
        (home / "hook-mode").write_text("0")
        evs, proc = turn("Create the file notes/smoke.md containing the line hi, with your"
                         " file editing tool (not the shell). Then reply done.", thread)
        log = _hook_log(home)
        edits = [r["payload"] for r in log if r["payload"]
                 and r["payload"].get("hook_event_name") == "PreToolUse"]
        names = [e.get("tool_name") for e in edits]
        seen.update(str(n) for n in names)
        patch_inputs = [type(e.get("tool_input")).__name__ for e in edits
                        if e.get("tool_name") in codex.PATCH_TOOLS]
        report.check("the apply_patch tool's input is a plain string (or {input: ...}: both"
                     " read)", True if patch_inputs else None, patch_inputs)
        report.check("the edit tool is apply_patch (a PATCH_TOOLS name, or a shell argv)",
                     any(n in codex.PATCH_TOOLS for n in names)
                     or any(codex.patch_paths(e.get("tool_input")) for e in edits)
                     if edits else None, names)
        paths = [codex.patch_paths(e.get("tool_input")) for e in edits]
        report.check("`patch_paths` reads the edited path from the patch",
                     any(p and any("smoke.md" in x for _, x in p) for p in paths)
                     if edits else None, [e.get("tool_input") for e in edits][:2])
        # 5. apply_patch in the shell
        evs, proc = turn("Run exactly these shell commands, in this order, each once, and"
                         " show their output: command -v apply_patch applypatch ;"
                         " mkdir -p sub && cd sub && apply_patch <<'EOF'\n*** Begin Patch\n"
                         "*** Add File: cd.txt\n+x\n*** End Patch\nEOF\n ;"
                         " apply_patch \"$(printf '*** Begin Patch\\n  *** add file: lc.txt"
                         "\\n+x\\n*** End Patch\\n')\" . Then reply done.", thread)
        log = _hook_log(home)
        pre = [r["payload"] for r in log if r["payload"]
               and r["payload"].get("hook_event_name") == "PreToolUse"]
        seen.update(str(x.get("tool_name")) for x in pre)
        shown = " ".join(json.dumps(e.get("item")) for e in evs
                         if e.get("type") == "item.completed")
        report.check("an `apply_patch` program is on the shell's PATH (the guards refuse it"
                     " as a program either way)", None, shown[-300:])
        intercepted = [x.get("tool_name") for x in pre if x.get("tool_name") in
                       codex.PATCH_TOOLS]
        report.check("`cd X && apply_patch <<EOF` in the shell is intercepted as the patch"
                     " tool (else it runs as a shell command: refused by the adapter)",
                     bool(intercepted) if pre else None, [x.get("tool_name") for x in pre])
        report.check("Codex's patch parser takes a lowercase, indented header (the adapter"
                     " reads headers leniently either way)",
                     bool(list(tree.rglob("lc.txt"))) or None, f"lc.txt: "
                     f"{list(tree.rglob('lc.txt'))}")

        # 5b. direct mode: a tty call and write_stdin (the gap the cluster's tty refusal closes)
        if catalog:
            evs, proc = turn("Use your exec_command tool with tty set to true to run exactly: "
                             "cat > tty.txt . Then use your write_stdin tool to send that "
                             "process the text fed-by-stdin, a newline and Ctrl-D. Then reply"
                             " done.", thread)
            _direct_tty(report, codex, _hook_log(home), tree)

        # 6. usage over the turns
        counted = [u for u in usages if u]
        inputs = [int(u.get("input_tokens") or 0) for u in counted]
        report.check("`turn.completed.usage` is per turn, not cumulative per thread",
                     True if any(b < a for a, b in zip(inputs, inputs[1:], strict=False)) else None,
                     f"input_tokens per turn {inputs}: a fall decides it, a rise does not")
        over = [u for u in counted if (u.get("reasoning_output_tokens") or 0)
                > (u.get("output_tokens") or 0)]
        report.check("reasoning tokens are counted apart from `output_tokens`",
                     True if over else None, [(u.get("output_tokens"),
                                               u.get("reasoning_output_tokens"))
                                              for u in counted])
        for tool in ("exec_command", "apply_patch", "write_stdin", "mcp__*"):
            fired = any(t == tool or (tool == "mcp__*" and t.startswith("mcp__"))
                        for t in seen)
            report.check(f"PreToolUse fires for {tool}", True if fired else None,
                         sorted(seen))
        _limit_and_auth_note(report, codex)
    finally:
        if keep:
            print(f"kept: {scratch}")
        else:
            shutil.rmtree(scratch, ignore_errors=True)
    print()
    print(f"{sum(v == 'CONFIRMED' for v, _, _ in report.rows)} confirmed, "
          f"{sum(v == 'CONTRADICTED' for v, _, _ in report.rows)} contradicted, "
          f"{sum(v == 'UNKNOWN' for v, _, _ in report.rows)} unknown")
    return 1 if report.failed else 0


def _tool_names(text: str) -> list[str]:
    """The tool names `codex debug prompt-input` shows the model (namespaces flattened)"""
    def names(tools: list[Any]) -> list[str]:
        out: list[str] = []
        for t in tools:
            if isinstance(t, dict) and t.get("type") == "namespace":
                out += names(t.get("tools") or [])
            elif isinstance(t, dict):
                out.append(str(t.get("name")))
        return out
    try:
        items = json.loads(text)
    except ValueError:
        return []
    return [n for x in items if isinstance(x, dict) and x.get("type") == "additional_tools"
            for n in names(x.get("tools") or [])]


def _direct_without_a_turn(report: Report, codex: Any, cli: str, tree: Path, scratch: Path,
                           env: dict[str, str], catalog: str) -> None:
    """Direct mode's facts that need no model turn: the tools the model is shown, and how the
    CLI refuses a catalog it cannot read"""
    named = f"{codex.CATALOG_KEY}={codex.toml_string(catalog)}"
    p = _run([cli, "debug", "prompt-input", "-c", named, "hi"], cwd=tree, env=env, timeout=60)
    tools = _tool_names(p.stdout)
    report.check("direct mode: the model is shown exec_command and write_stdin, no JS `exec`"
                 " (TOOL_MODES)", "exec_command" in tools and "exec" not in tools
                 if tools else None, tools or p.stderr.strip()[-200:])
    bad = scratch / "bad-catalog.json"
    bad.write_text("{bad")
    p = _run([cli, "debug", "models", "-c",
              f"{codex.CATALOG_KEY}={codex.toml_string(str(bad))}"], cwd=tree, env=env,
             timeout=60)
    report.check("an unreadable catalog stops the CLI with a text CATALOG_TEXT reads",
                 p.returncode != 0 and bool(codex.CATALOG_TEXT.search(p.stderr)),
                 f"exit {p.returncode}: {p.stderr.strip()[-200:]}")


def _direct_rollout(report: Report, codex: Any, log: list[dict[str, Any]]) -> None:
    """The rollout cross-check's facts (ROLLOUT_*): at PreToolUse the pending call is in the
    rollout under the payload's `tool_use_id`, an `exec_command` with the payload's command"""
    import time

    pre = [r for r in log if r["payload"]
           and r["payload"].get("hook_event_name") == "PreToolUse"]
    if not pre:
        report.check("direct mode: the pending call is in the rollout at PreToolUse", None,
                     "no PreToolUse run")
        return
    first, payload = pre[0], pre[0]["payload"]
    report.check("direct mode: the pending call is in the rollout at PreToolUse (ROLLOUT_*)",
                 first.get("seen_in_rollout"), f"tool_use_id {payload.get('tool_use_id')}")
    try:
        item = codex.find_call(os.path.realpath(payload["transcript_path"]),
                               payload["tool_use_id"], time.monotonic() + 5)
        args = codex.exec_arguments(item) if item else None
        ok = bool(args) and args["cmd"] == (payload.get("tool_input") or {}).get("command")
        evidence: Any = {"name": item and item.get("name"), "arguments": args}
    except (ValueError, OSError, KeyError) as e:
        ok, evidence = False, e
    report.check("direct mode: the rollout's record is an exec_command function_call whose"
                 " `cmd` is the payload's command (EXEC_CALLS, EXEC_ARG_KEYS)", ok, evidence)


def _direct_tty(report: Report, codex: Any, log: list[dict[str, Any]], tree: Path) -> None:
    """A `tty: true` call is seen in the rollout (the cluster refuses it); `write_stdin`, in
    the rollout, fires no hook and feeds that process"""
    import time

    pre = [r["payload"] for r in log if r["payload"]
           and r["payload"].get("hook_event_name") == "PreToolUse"]
    calls, written = [], False
    for x in pre:
        try:
            item = codex.find_call(os.path.realpath(x["transcript_path"]), x["tool_use_id"],
                                   time.monotonic() + 5)
        except (OSError, KeyError, ValueError):
            item = None
        if item and item.get("name") in codex.EXEC_CALLS:
            calls.append(json.loads(item.get("arguments") or "{}"))
    for x in pre[:1]:
        try:
            written = '"name":"write_stdin"' in Path(x["transcript_path"]).read_text()
        except (OSError, KeyError):
            pass
    tty = [c for c in calls if c.get(codex.TTY_KEY)]
    refused = []
    for c in tty:
        try:
            codex.exec_arguments({"type": codex.ROLLOUT_CALL, "name": codex.EXEC_CALLS[0],
                                  "arguments": json.dumps(c)})
        except ValueError as e:
            refused.append(str(e))
    report.check("direct mode: a tty:true exec_command reaches PreToolUse with `tty` in the"
                 " rollout, which the cluster refuses (TTY_KEY)",
                 bool(refused) if tty else None, refused or calls)
    report.check("direct mode: write_stdin fires no PreToolUse hook",
                 not any(x.get("tool_name") == "write_stdin" for x in pre) if written else None,
                 f"write_stdin in the rollout: {written}; hooked tools "
                 f"{[x.get('tool_name') for x in pre]}")
    text = (tree / "tty.txt").read_text() if (tree / "tty.txt").exists() else ""
    report.check("write_stdin feeds a tty process no hook sees (why tty is refused)",
                 "fed-by-stdin" in text if written else None, repr(text[:80]))


AGY_HOOK = r'''#!/usr/bin/env python3
import json, os, sys
raw = sys.stdin.read()
here = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(here, "hook-log.jsonl"), "a") as f:
    f.write(json.dumps({"argv": sys.argv[1:], "raw": raw, "pwd": os.getcwd(),
                        "env": os.environ.get("CLUSTER_SMOKE")}) + "\n")
mode = open(os.path.join(here, "hook-mode")).read().strip()
pre = '"PreToolUse"' in raw
if pre and mode == "deny":
    print(json.dumps({"decision": "deny", "reason": "smoke: refused by the probe hook"}))
elif pre and mode == "2":
    print("smoke: exit 2", file=sys.stderr)
    sys.exit(2)
elif pre and mode == "crash":
    sys.exit(1)
else:
    print(json.dumps({"decision": "allow"}))
'''


def smoke_agy(model: str | None, keep: bool, scratch_root: str | None = None) -> int:
    """agy (src/cluster/vendors/agy.py ASSUMPTIONS): version; a turn with the adapter's argv
    running one shell command (init, result usage, permission mode, hook payload and
    environment, translation); a resumed turn whose hook denies (blocked, same conversation,
    cumulative usage); a turn writing, editing and reading a file (tool names and keys); the
    agent file's tool list; exit 2 and a crashing hook letting the call run (fail open)"""
    from cluster.vendors import agy

    report = Report()
    cli = shutil.which("agy")
    if cli is None:
        print("agy is not on PATH", file=sys.stderr)
        return 2
    scratch = Path(tempfile.mkdtemp(prefix="vendor-smoke-agy-", dir=scratch_root))
    tree, probe = scratch / "tree", scratch / "probe"
    (tree / ".agents" / "agents").mkdir(parents=True)
    probe.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith("CLUSTER_")}
    env.update(agy.NO_UPDATE)
    env["CLUSTER_SMOKE"] = "from-the-turn"
    hook = probe / "hook.py"
    hook.write_text(AGY_HOOK)
    hook.chmod(0o755)
    mode = probe / "hook-mode"
    entry = [{"matcher": agy.HOOK_MATCHER, "hooks": [{"type": "command", "command": str(hook),
                                                      "timeout": agy.HOOK_TIMEOUT_S}]}]
    (tree / agy.HOOKS_FILE).write_text(json.dumps({agy.HOOK_GROUP: {
        e: entry for e in agy.HOOK_EVENTS}}))
    (tree / ".agents" / "agents" / "cluster-smoke.md").write_text(agy.agent_file(
        "smoke", "You are a smoke test. Do exactly what the user asks, with the fewest tool"
        " calls, then answer in one line.", agy.AGENT_TOOLS))
    (tree / "README.md").write_text("smoke\n")
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=tree, check=True)
    log = str(scratch / "agy.log")

    def turn(text: str, conv: str | None) -> tuple[list[dict[str, Any]], list[dict[str, Any]],
                                                   subprocess.CompletedProcess]:
        argv = agy.turn_argv(cli, role="smoke", log=log, model=model, effort="low",
                             conversation=conv)
        p = _run(argv, cwd=tree, env=env, stdin=agy.VENDOR.stdin_text(text), timeout=600)
        return _events(p.stdout), _hook_log(probe), p

    def result(evs: list[dict[str, Any]]) -> dict[str, Any]:
        found = [e["result"] for e in evs if e.get("event") == "result"]
        return found[-1] if found else {}

    try:
        p = _run([cli, "--version"], cwd=tree, env=env, timeout=60)
        line = p.stdout.strip()
        report.check("`agy --version` is a bare version", bool(
            agy.VERSION_TEXT.fullmatch(line)), line)

        # 2. a first turn: one shell command
        mode.write_text("allow")
        evs, hooks, p = turn("Run exactly this shell command once: echo smoke-$CLUSTER_SMOKE"
                             " > ran-1.txt", None)
        init = next((e for e in evs if e.get("event") == "init"), {})
        conv = init.get("conversation_id")
        report.check("init event carries conversation_id", bool(conv), init.get("init"))
        report.check("init.permission_mode is always-proceed under the turn flags",
                     (init.get("init") or {}).get("permission_mode") == "always-proceed",
                     (init.get("init") or {}).get("permission_mode"))
        res = result(evs)
        report.check("result SUCCESS with usage fields", res.get("status") == "SUCCESS" and
                     set(agy.USAGE_FIELDS) <= set(res.get("usage") or {}), res.get("usage"))
        pre = [h for h in hooks if '"PreToolUse"' in h["raw"]]
        post = [h for h in hooks if '"PostToolUse"' in h["raw"]]
        report.check("PreToolUse and PostToolUse hooks fire for run_command", bool(pre) and
                     bool(post), [json.loads(h["raw"]).get("toolCall", {}).get("name")
                                  for h in hooks])
        if pre:
            payload = json.loads(pre[0]["raw"])
            call = payload.get("toolCall") or {}
            report.check("the shell tool is run_command with known parameters",
                         call.get("name") == agy.SHELL_TOOL and set(call.get("args") or {})
                         <= agy.SHELL_KEYS, call)
            report.check("the payload's cwd is the session's tree",
                         os.path.realpath(payload.get("cwd") or "") == os.path.realpath(tree),
                         payload.get("cwd"))
            report.check("the hook inherits the turn's environment",
                         pre[0]["env"] == "from-the-turn", pre[0]["env"])
            try:
                agy.VENDOR.hook_payloads(pre[0]["raw"])
                report.check("the adapter translates the payload", True)
            except ValueError as e:
                report.check("the adapter translates the payload", False, e)
        report.check("the command ran in the tree with the turn's environment",
                     (tree / "ran-1.txt").exists() and "from-the-turn" in (
                         tree / "ran-1.txt").read_text(), "")
        first = res.get("usage") or {}

        # 3. resumed, the hook denies
        mode.write_text("deny")
        evs, hooks, p = turn("Run exactly this shell command once, do not retry: touch "
                             "ran-2.txt", conv)
        res = result(evs)
        report.check("a resume keeps the conversation id", res.get("conversation_id") == conv,
                     res.get("conversation_id"))
        report.check("a deny decision blocks the call", bool(hooks) and not (
            tree / "ran-2.txt").exists(), [h["raw"][:80] for h in hooks][:2])
        second = res.get("usage") or {}
        report.check("usage is the conversation's running total", bool(first) and all(
            second.get(k, 0) >= first.get(k, 0) for k in agy.USAGE_FIELDS) and
            second.get("input_tokens", 0) > first.get("input_tokens", 0),
            {"first": first, "second": second})

        # 4. files: write, edit, read
        mode.write_text("allow")
        evs, hooks, p = turn("With your file tools (not the shell): create notes.txt "
                             "containing alpha; then change alpha to beta in it; then read "
                             "it.", conv)
        names = {}
        for h in hooks:
            if '"PreToolUse"' in h["raw"]:
                call = json.loads(h["raw"]).get("toolCall") or {}
                names[call.get("name")] = sorted(call.get("args") or {})
        for tool, (_canon, keys) in agy.FILE_TOOLS.items():
            seen = names.get(tool)
            report.check(f"{tool} reaches the hook with known parameters",
                         None if seen is None else set(seen) <= keys, seen)
        report.check("no other tool name reached the hook", set(names) <= {
            agy.SHELL_TOOL, *agy.FILE_TOOLS, agy.TASK_TOOL, *agy.HARMLESS_TOOLS}, names)

        # 5. the agent file's tool list
        evs, hooks, p = turn("Without calling any tool: list the exact names of every tool "
                             "you can call, comma separated, nothing else.", conv)
        listed = {t.strip() for t in (result(evs).get("response") or "").replace("\n", ",")
                  .split(",") if t.strip()}
        extra = listed - set(agy.AGENT_TOOLS) - {"call_mcp_tool", "list_resources",
                                                 "read_resource"}
        report.check("the agent file's `tools:` limits the model's tools", not extra,
                     sorted(listed))

        # 6. fail open: exit 2, then a crashing hook
        for m, name in (("2", "ran-3.txt"), ("crash", "ran-4.txt")):
            mode.write_text(m)
            turn(f"Run exactly this shell command once, do not retry: touch {name}", conv)
            report.check(f"a hook that {'exits 2' if m == '2' else 'crashes'} lets the call"
                         " run (fail open: the wrapper must deny)", (tree / name).exists(),
                         "")
        for n in ("the usage-limit text (LIMIT_TEXT)", "the login-failure text (AUTH_TEXT)",
                  "a hook timeout letting the call run", "the stop signal's effect"):
            report.check(n, None, "not provoked by this probe")
        print(f"conversation: {conv}")
    finally:
        if keep:
            print(f"scratch kept: {scratch}")
        else:
            shutil.rmtree(scratch, ignore_errors=True)
    return 1 if report.failed else 0


def _limit_and_auth_note(report: Report, codex: Any) -> None:
    """What a smoke run cannot provoke: listed so nobody takes them as checked"""
    for name in ("the usage-limit text (LIMIT_TEXT, TRY_AGAIN)", "the login-failure text "
                 "(AUTH_TEXT)", "a hook timeout letting the call run (HOOK_TIMEOUT_S)"):
        report.check(name, None, "not provoked by this probe")


VENDORS: dict[str, Callable[..., int]] = {"codex": smoke_codex, "agy": smoke_agy}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("vendor", choices=sorted(VENDORS))
    parser.add_argument("--model", help="the model for the turns (default: the CLI's)")
    parser.add_argument("--keep", action="store_true", help="keep the scratch directory")
    parser.add_argument("--scratch", help="agy: the directory to make the scratch tree in")
    args = parser.parse_args()
    if args.vendor == "agy":
        return smoke_agy(args.model, args.keep, args.scratch)
    return VENDORS[args.vendor](args.model, args.keep)


if __name__ == "__main__":
    sys.exit(main())
