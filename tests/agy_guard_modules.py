"""The `cluster` modules the guard path loads, one per line: a Claude PreToolUse call through
`hook.run`, an agy call through `agy.hook_decide` (session and self-test modes), and the holder
and the self-test imported. Run in a fresh interpreter (`python -I`) by
`test_agy_selftest.py::test_the_guard_hash_covers_every_module_the_hook_path_loads`"""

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
    for command in ("git status", "grep -rn x src | head", "cat f > g", "gh pr view 1"):
        payload = {"hook_event_name": "PreToolUse", "tool_name": "Bash",
                   "tool_input": {"command": command}, "cwd": str(cwd)}
        hook.run(["PreToolUse"], json.dumps(payload), env, io.StringIO(), io.StringIO())
    argv = ["--home", str(tmp / "ch"), "--session", "s-0000aaaa", "--role", "worker",
            "--branch", "work/k-0123abcd/t-1", "--user-home", str(home), "--dir", str(tmp)]
    for name, args in (("run_command", {"CommandLine": "ls"}),
                       ("view_file", {"AbsolutePath": "/x"})):
        call = {"hookEventName": "PreToolUse", "conversationId": "c", "cwd": str(cwd),
                "toolCall": {"id": "t", "name": name, "args": args}}
        agy.hook_decide(argv, json.dumps(call))
        agy.hook_decide(["--selftest", str(tmp)], json.dumps(call))
print("\n".join(sorted(m for m in sys.modules if m == "cluster" or m.startswith("cluster."))))
