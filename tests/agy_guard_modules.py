"""The `cluster` modules the guard path loads, one per line. Run in a fresh interpreter
(`python -I`) by `test_agy_selftest.py`
(`test_the_guard_hash_covers_every_module_the_hook_path_loads`). It drives each branch a
PreToolUse call can take:
- Claude, through `hook.run`: allowed commands, a session verb (`cluster wait`, recorded:
  `_record_verb`), a refused command (recorded: `_record_refusal`), and malformed input;
- agy, through `agy.hook_decide`: a shell call and a file tool in a session, the same refused
  command and verb, a tool agy has that the guard does not know (`vendor_tool`), malformed
  flags and a malformed payload, and the self-test's `--selftest` mode;
- the holder and the self-test, imported."""

import io
import json
import sys
import tempfile
from pathlib import Path

from cluster import hook
from cluster.vendors import agy, agy_holder, agy_selftest  # noqa: F401 - loaded for the list

with tempfile.TemporaryDirectory() as d:
    tmp = Path(d)
    home = tmp / "h"
    env = {"CLUSTER_HOME": str(tmp / "ch"), "CLUSTER_SESSION": "s-0000aaaa",
           "CLUSTER_ROLE": "worker", "CLUSTER_BRANCH": "work/k-0123abcd/t-1",
           "CLUSTER_USER_HOME": str(home), "HOME": str(home), "PATH": "/usr/bin:/bin"}
    cwd = tmp / "ch" / "clusters" / "k-0123abcd" / "wt" / "t-1"
    cwd.mkdir(parents=True)
    commands = ("git status", "grep -rn x src | head", "cat f > g", "gh pr view 1",
                "cluster wait --timeout 10", "rm -rf /")
    for command in commands:
        payload = {"hook_event_name": "PreToolUse", "tool_name": "Bash",
                   "tool_input": {"command": command}, "cwd": str(cwd)}
        hook.run(["PreToolUse"], json.dumps(payload), env, io.StringIO(), io.StringIO())
    for raw in ("not json", json.dumps({"hook_event_name": "PreToolUse"})):
        hook.run(["PreToolUse"], raw, env, io.StringIO(), io.StringIO())
    argv = ["--home", str(tmp / "ch"), "--session", "s-0000aaaa", "--role", "worker",
            "--branch", "work/k-0123abcd/t-1", "--user-home", str(home), "--dir", str(tmp)]
    calls = [("run_command", {"CommandLine": c}) for c in commands]
    calls += [("view_file", {"AbsolutePath": "/x"}), ("no_such_tool", {})]
    for name, args in calls:
        call = {"hookEventName": "PreToolUse", "conversationId": "c", "cwd": str(cwd),
                "toolCall": {"id": "t", "name": name, "args": args}}
        agy.hook_decide(argv, json.dumps(call))
        agy.hook_decide(["--selftest", str(tmp)], json.dumps(call))
    agy.hook_decide(["--bogus", "x"], json.dumps({}))
    agy.hook_decide(argv, json.dumps({"hookEventName": "Other"}))
print("\n".join(sorted(m for m in sys.modules if m == "cluster" or m.startswith("cluster."))))
