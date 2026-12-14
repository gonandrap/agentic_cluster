"""The `cluster` modules the guard's real entries load, one per line. Run by
`test_codex_vendor.py` (`test_the_guard_hash_covers_every_module_the_hook_path_loads`).

Each case runs the entry a hooks file runs, `python -I -m cluster <verb> ...` (the
`cluster_argv` form; an installed `cluster` script runs `cluster.cli` the same way), in a fresh
interpreter, the payload on stdin. `-m` is `runpy._run_module_as_main`, called here the same way
so that, at exit, the process reports its own `sys.modules` (`-X importtime` misses the verbs'
handlers: `cli` imports them with `importlib.import_module`). The cases are every branch of a
PreToolUse call:
- Claude, `cluster hook ... PreToolUse`: allowed commands, a session verb (`cluster wait`,
  recorded: `_record_verb`), a refused command (recorded: `_record_refusal`), and malformed
  input (not JSON, no tool);
- Codex, `cluster codex-hook ...`: the same commands as shell calls (`Bash`), patch calls
  (`apply_patch`), a tool the guard does not know (`vendor_tool`), malformed flags and a
  malformed payload, non-PreToolUse event, and the self-test's `--selftest` mode;
- the holder and the self-test, imported (`cluster codex-holder` and the self-test's run decide
  the approval gate)."""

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
    codex_hook = ["codex-hook", *ident, "--dir", str(tmp), "--cwd", str(cwd)]
    calls = [("Bash", {"command": c}) for c in commands]
    calls += [
        ("apply_patch", {"command": "*** Begin Patch\n*** Update File: f\n*** End Patch\n"}),
        ("apply_patch", {"command": "*** Begin Patch\n*** Update File: /etc/x\n*** End Patch\n"}),
        ("no_such_tool", {}),
    ]
    for name, args in calls:
        call = json.dumps({"hook_event_name": "PreToolUse", "session_id": "c",
                           "cwd": str(cwd), "tool_use_id": "t", "tool_name": name,
                           "tool_input": args})
        record(codex_hook, call, env)
        record(["codex-hook", "--selftest", str(tmp)], call, env)
    record(["codex-hook", "--selftest", str(tmp)], json.dumps({
        "hook_event_name": "PreToolUse", "session_id": "c", "cwd": str(cwd),
        "tool_use_id": "t", "tool_name": "Bash",
        "tool_input": {"command": "echo SELFTEST-DENY"}}), env)
    record(["codex-hook", "--bogus", "x"], "{}", env)
    record(["codex-hook", "--home"], "{}", env)
    record(["codex-hook", "--home", str(ch)], json.dumps({
        "hook_event_name": "PreToolUse", "session_id": "c", "cwd": str(cwd),
        "tool_use_id": "t", "tool_name": "Bash", "tool_input": {"command": "ls"}}), env)
    record(codex_hook, json.dumps({"hook_event_name": "Other"}), env)
    record(codex_hook, "not json", env)
    record([], "", env, run=RUN.replace(
        'runpy._run_module_as_main("cluster", alter_argv=False)',
        "import pathlib, cluster.vendors.codex, cluster.vendors.codex_holder, "
        "cluster.vendors.codex_selftest, cluster.vendors.codex_vendor\n"
        "cluster.vendors.codex.codex_root()\n"
        "try:\n"
        "    cluster.vendors.codex.own_branch({'cluster_id': 'k-0', 'cwd': '/x/t-1'}, '/g')\n"
        "except Exception:\n"
        "    pass\n"
        "cluster.vendors.codex_selftest.state({'PATH': ''}, pathlib.Path('/tmp'))"))
print("\n".join(sorted(loaded)))
