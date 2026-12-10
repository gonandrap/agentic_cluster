"""The `cluster` modules the guard's real entries load, one per line. Run by
`test_agy_selftest.py` (`test_the_guard_hash_covers_every_module_the_hook_path_loads`).

Each case runs the entry a hooks file runs, `python -I -m cluster <verb> ...` (the
`cluster_argv` form; an installed `cluster` script runs `cluster.cli` the same way), in a fresh
interpreter, the payload on stdin. `-m` is `runpy._run_module_as_main`, called here the same way
so that, at exit, the process reports its own `sys.modules` (`-X importtime` misses the verbs'
handlers: `cli` imports them with `importlib.import_module`). The cases are every branch of a
PreToolUse call:
- Claude, `cluster hook ... PreToolUse`: allowed commands, a session verb (`cluster wait`,
  recorded: `_record_verb`), a refused command (recorded: `_record_refusal`), and malformed
  input (not JSON, no tool);
- agy, `cluster agy-hook ...`: the same commands as shell calls, a file tool, a tool the guard
  does not know (`vendor_tool`), malformed flags and a malformed payload, and the self-test's
  `--selftest` mode;
- the holder and the self-test, imported (`cluster agy-holder` and the self-test's run decide
  the permission gate)."""

import json
import subprocess
import sys
import tempfile
from pathlib import Path

#: `python -I -m cluster <args>`, reporting the modules it loaded at exit
RUN = """
import atexit, runpy, sys
def report():
    names = {m for m in sys.modules if m == "cluster" or m.startswith("cluster.")}
    spec = getattr(sys.modules.get("__main__"), "__spec__", None)
    if spec is not None and spec.name.startswith("cluster"):
        names.add(spec.name)
    sys.stderr.write("\\nLOADED " + " ".join(sorted(names)) + "\\n")
    sys.stderr.flush()
atexit.register(report)
sys.argv = ["cluster", *sys.argv[1:]]
runpy._run_module_as_main("cluster", alter_argv=False)
"""
loaded: set[str] = set()


def record(args: list[str], stdin: str, env: dict[str, str], run: str = RUN) -> None:
    p = subprocess.run([sys.executable, "-I", "-c", run, *args], input=stdin,
                       capture_output=True, text=True, env=env, timeout=60)
    lines = [x for x in p.stderr.splitlines() if x.startswith("LOADED ")]
    assert lines, (args, p.returncode, p.stderr[-500:])
    loaded.update(lines[-1].split()[1:])


with tempfile.TemporaryDirectory() as d:
    tmp = Path(d)
    home, ch = tmp / "h", tmp / "ch"
    env = {"HOME": str(home), "PATH": "/usr/bin:/bin", "CLUSTER_HOME": str(ch)}
    cwd = ch / "clusters" / "k-0123abcd" / "wt" / "t-1"
    cwd.mkdir(parents=True)
    ident = ["--home", str(ch), "--session", "s-0000aaaa", "--role", "worker", "--branch",
             "work/k-0123abcd/t-1", "--user-home", str(home)]
    commands = ("git status", "grep -rn x src | head", "cat f > g", "gh pr view 1",
                "cluster wait --timeout 10", "rm -rf /")
    claude = ["hook", *ident, "PreToolUse"]
    for command in commands:
        record(claude, json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Bash",
                                   "tool_input": {"command": command}, "cwd": str(cwd)}), env)
    for raw in ("not json", json.dumps({"hook_event_name": "PreToolUse"})):
        record(claude, raw, env)
    agy_hook = ["agy-hook", *ident, "--dir", str(tmp)]
    calls = [("run_command", {"CommandLine": c}) for c in commands]
    calls += [("view_file", {"AbsolutePath": "/x"}), ("no_such_tool", {})]
    for name, args in calls:
        call = json.dumps({"hookEventName": "PreToolUse", "conversationId": "c",
                           "cwd": str(cwd), "toolCall": {"id": "t", "name": name,
                                                         "args": args}})
        record(agy_hook, call, env)
        record(["agy-hook", "--selftest", str(tmp)], call, env)
    record(["agy-hook", "--bogus", "x"], "{}", env)
    record(agy_hook, json.dumps({"hookEventName": "Other"}), env)
    record([], "", env, run=RUN.replace(
        'runpy._run_module_as_main("cluster", alter_argv=False)',
        "import cluster.vendors.agy_holder, cluster.vendors.agy_selftest"))
print("\n".join(sorted(loaded)))
