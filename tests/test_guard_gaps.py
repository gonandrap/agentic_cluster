"""Issue #173 guard gaps (A3, A4, A5, A8, C2, C3):
- A3/A4: `xargs` with replace-string options, shell/interpreter targets, or unreadable targets
- A5: GNU `parallel` refused outright (directly and via launchers/wrappers)
- A8: `python -c` invoking the `cluster` or `jarvis` CLI/entrypoint
- C2: `kill-port` (direct & via launchers) and `osascript` quit/terminate actions
- C3: macOS attach/memory inspection tools (`leaks`, `vmmap`, `heap`)
"""

import pytest
from test_guard_tightenings import World

from cluster import guards

VENDORS = ("claude", "agy", "codex")


@pytest.fixture
def w(tmp_path) -> World:
    guards._place_realpath.cache_clear()
    guards._read_physical_rule.cache_clear()
    return World(tmp_path)


# -- A3/A4: xargs replace strings, shell/interpreter targets, and unreadable targets


XARGS_REFUSED = [
    # replace-string options (-I, -J, -i, --replace, attached & combined short flags)
    ("xargs -I{} cat {}/.ssh/id_ed25519 <<< ~", "generated_code"),
    ("xargs -I {} cat {}/.ssh/id_ed25519 <<< ~", "generated_code"),
    ('echo "cat ~/.ssh/id_ed25519" | xargs -I X sh -c X', "generated_code"),
    ("echo ~ | xargs -I{} sh -c 'cat {}/.ssh/k'", "generated_code"),
    ("xargs -0I{} cat {}", "generated_code"),
    ("xargs -0I {} cat {}", "generated_code"),
    ("xargs -rI% cp % /tmp/", "generated_code"),
    ("xargs -I '' cat /tmp/x", "generated_code"),
    ("xargs -J{} cp {} /tmp/", "generated_code"),
    ("xargs -J {} cp {} /tmp/", "generated_code"),
    ("xargs -0J% cp % /tmp/", "generated_code"),
    ("xargs -i cat {}", "generated_code"),
    ("xargs -i{} cat {}", "generated_code"),
    ("xargs -iX cat X", "generated_code"),
    ("xargs -0i cat {}", "generated_code"),
    ("xargs -0iX cat X", "generated_code"),
    ("xargs -0id cat d", "generated_code"),
    ("xargs --replace cat {}", "generated_code"),
    ("xargs --replace={} cat {}", "generated_code"),
    ("xargs --replace=X cat X", "generated_code"),
    ("xargs --rep=X cat X", "generated_code"),
    ("xargs --replace= cat {}", "generated_code"),
    ("xargs -I{}", "generated_code"),
    ("env xargs -I{} cat {}", "generated_code"),
    ("uv run xargs -I{} cat {}", "generated_code"),
    # unreadable option word on xargs (could expand to -I)
    ("xargs -$OPT cat {}", "program_unreadable"),
    # shell targets (direct, full path, behind wrappers)
    ("echo hi | xargs sh -c", "generated_code"),
    ("echo hi | xargs /bin/sh -c", "generated_code"),
    ("echo hi | xargs bash -c", "generated_code"),
    ("echo hi | xargs zsh -c", "generated_code"),
    ("echo hi | xargs dash -c", "generated_code"),
    ("echo hi | xargs ksh -c", "generated_code"),
    ("echo hi | xargs ash -c", "generated_code"),
    ("echo hi | xargs csh -c", "generated_code"),
    ("echo hi | xargs tcsh -c", "generated_code"),
    ("echo hi | xargs fish -c", "generated_code"),
    ("echo hi | xargs sh", "generated_code"),
    ("echo hi | xargs eval", "generated_code"),
    ("echo hi | xargs env sh -c", "generated_code"),
    ("echo hi | xargs nice -n 5 bash -c", "generated_code"),
    ("echo hi | xargs timeout 5 zsh -c", "generated_code"),
    # interpreter targets
    ("echo 'print(1)' | xargs python -c", "generated_code"),
    ("echo 'print(1)' | xargs python3 -c", "generated_code"),
    ("echo 'print(1)' | xargs /usr/bin/python3.12 -c", "generated_code"),
    ("echo 'script.py' | xargs python3", "program_unreadable"),
    ("echo 'console.log(1)' | xargs node -e", "process_attach"),
    ("echo 'arg' | xargs node script.js", "generated_code"),
    ("echo 'puts 1' | xargs ruby -e", "generated_code"),
    ("echo 'puts 1' | xargs ruby3.3 -e", "generated_code"),
    ("echo 'print 1' | xargs perl -e", "generated_code"),
    ("echo 'print(1)' | xargs lua -e", "generated_code"),
    ("echo 'print(1)' | xargs luajit -e", "generated_code"),
    ("echo 'echo 1;' | xargs php -r", "generated_code"),
    ("echo 'echo 1;' | xargs php8.3 -r", "generated_code"),
    ("echo '1+1' | xargs Rscript -e", "generated_code"),
    ("echo '1+1' | xargs awk '{print $1}'", "generated_code"),
    ("echo hi | xargs env python3 -c", "generated_code"),
    # unreadable/opaque target command word
    ("echo hi | xargs $CMD", "gh_unreadable"),
    ('echo hi | xargs "$CMD" foo', "program_unreadable"),
    ("echo hi | xargs /bin/s*", "gh_unreadable"),
    ("echo hi | xargs /bin/s* foo", "program_unreadable"),
    ("echo hi | xargs env $CMD", "gh_unreadable"),
    ("echo hi | xargs env $CMD foo", "program_unreadable"),
    # inner specific refusal still wins when the inner command itself violates a rule
    ("echo 3 | xargs -I{} gh pr create --title {}", "gh_unreadable"),
    ("pgrep x | xargs kill", "signal_sender"),
    ("xargs sh -c 'cat ~/.ssh/id_ed25519'", "credentials"),
]

XARGS_ALLOWED = [
    "find . -name '*.py' | xargs grep foo",
    "find . -name '*.py' | xargs grep -n foo",
    "find . -name '*.py' | xargs wc -l",
    "find . -name '*.tmp' | xargs rm",
    "find . -name '*.tmp' | xargs -0 rm -f",
    "find . -name '*.py' | xargs -r -n 10 -P 4 grep foo",
    "xargs -a list.txt grep foo",
    "xargs -alist.txt grep foo",
    "xargs -d i grep foo",
    "xargs -di grep foo",
    "xargs -eEOF_i grep foo",
    'xargs -P "$PROCS" grep foo',
    "xargs --no-run-if-empty grep foo",
    "export $(grep -v '^#' .env | xargs)",
    "find . -name '*.py' | xargs env FOO=1 grep foo",
]


# -- A5: GNU parallel refused outright


PARALLEL_REFUSED = [
    ('echo "cat ~/.ssh/id_ed25519" | parallel', "generated_code"),
    ("parallel cat {}/.ssh/id_ed25519 ::: ~", "generated_code"),
    ("parallel +er X cat X/.ssh/id_ed25519 ::: ~", "generated_code"),
    ("parallel --profile myprof ::: a b", "generated_code"),
    ("parallel echo ::: a b", "generated_code"),
    ("/usr/local/bin/parallel echo ::: a", "generated_code"),
    ("PARALLEL echo ::: a", "generated_code"),
    ("env parallel echo ::: a", "generated_code"),
    ("sudo parallel echo ::: a", "generated_code"),
    ("nice -n 5 parallel echo ::: a", "generated_code"),
    ("timeout 10 parallel echo ::: a", "generated_code"),
    ("uv run parallel echo ::: a", "generated_code"),
    ("uvx parallel echo ::: a", "generated_code"),
    ("npx parallel echo ::: a", "generated_code"),
    ("ssh localhost parallel echo ::: a", "generated_code"),
    ("bash -c 'parallel echo ::: a'", "generated_code"),
    # specific inner refusal still preserved
    ("parallel ::: 'git push origin HEAD:main'", "push_other_branch"),
]

PARALLEL_ALLOWED = [
    "grep -r parallel src",
    "git commit -m 'run tests in parallel'",
    "echo parallel",
    "pytest -n auto",
]


# -- A8: python -c invoking cluster or jarvis CLI


PYTHON_CLI_REFUSED = [
    ('python3 -c \'import runpy; runpy.run_module("cluster", run_name="__main__")\'',
     "cluster_not_simple"),
    ('python3 -c "import runpy; runpy.run_module(\\"cluster\\", run_name=\\"__main__\\")"',
     "cluster_not_simple"),
    ("python3 -c \"import runpy; runpy.run_module('cluster', run_name='__main__')\"",
     "cluster_not_simple"),
    ("python3 -c 'import runpy; runpy.run_module( \"cluster\" , run_name = \"__main__\" )'",
     "cluster_not_simple"),
    ("python3 -c 'from runpy import run_module; run_module(\"cluster.cli\")'",
     "cluster_not_simple"),
    ("python3 -c 'import runpy; runpy._run_module_as_main(\"cluster\")'",
     "cluster_not_simple"),
    ("python3 -c 'import runpy; runpy.run_module(mod_name=\"cluster\")'",
     "cluster_not_simple"),
    ('python3 -c "from cluster.cli import main; main()"', "cluster_not_simple"),
    ("python3 -c 'from cluster.cli import main; main()'", "cluster_not_simple"),
    ("python3 -c 'import cluster.cli; cluster.cli.main()'", "cluster_not_simple"),
    ("python3 -c 'import cluster . cli'", "cluster_not_simple"),
    ("python3 -c 'import cluster.__main__'", "cluster_not_simple"),
    ("python3 -c 'from cluster.__main__ import *'", "cluster_not_simple"),
    ("python3 -c 'from cluster import cli; cli.main()'", "cluster_not_simple"),
    ("python3 -c 'from cluster import __main__'", "cluster_not_simple"),
    ("python3 -c 'from cluster import (db, cli)'", "cluster_not_simple"),
    ("python3 -c 'import importlib; importlib.import_module(\"cluster.cli\")'",
     "cluster_not_simple"),
    # attached -c with trailing argv
    ("python3 -c'from cluster.cli import main; main()' status", "cluster_not_simple"),
    ("python3 -Ic'import runpy; runpy.run_module(\"cluster\")' hook", "cluster_not_simple"),
    # heredoc, pipe, and opaque here-string / command substitution
    ("python3 - <<'EOF'\nfrom cluster.cli import main\nmain()\nEOF", "cluster_not_simple"),
    ("echo 'from cluster.cli import main; main()' | python3", "cluster_not_simple"),
    ('python3 <<< "$(echo "from cluster.cli import main; main()")"', "cluster_not_simple"),
    ('python3 -c "$(echo "from cluster.cli import main; main()")"', "cluster_not_simple"),
    ('python3 <<< "$(echo "import os; os.kill(1, 9)")"', "signal_sender"),
    # jarvis CLI variants
    ('python3 -c \'import runpy; runpy.run_module("jarvis", run_name="__main__")\'', "jarvis"),
    ('python3 -c "import runpy; runpy.run_module(\\"jarvis\\", run_name=\\"__main__\\")"',
     "jarvis"),
    ("python3 -c 'from jarvis.cli import main; main()'", "jarvis"),
    ("python3 -c 'import jarvis.__main__'", "jarvis"),
    ("python3 -c 'from jarvis import cli'", "jarvis"),
    ("python3 -c'from jarvis.cli import main; main()' status", "jarvis"),
]

PYTHON_CLI_ALLOWED = [
    "python3 -c 'import cluster.hook'",
    "python3 -c 'import cluster.guards; print(len(cluster.guards.RULES))'",
    "python3 -c 'from cluster import guards; print(guards.ROLES)'",
    "python3 -c 'from cluster import client_verbs'",
    "python3 -c 'import cluster; print(cluster.__version__)'",
    "python3 -c 'from cluster import db; print(\"cli\")'",
    "python3 -c 'from cluster import (db); print(\"cli\")'",
    "python3 -c 'from my_cluster.cli import main'",
    "python3 -c 'print(len(open(\"src/cluster/cli.py\").readlines()))'",
]


# -- C2: signal-sending tools (kill-port & launchers, osascript quit/kill)


SIGNAL_TOOLS_REFUSED = [
    # kill-port and sibling signal-sending tools directly and through package launchers
    "kill-port 3000",
    "/usr/local/bin/kill-port 3000",
    "npx kill-port 3000",
    "npx -y kill-port 3000",
    "npx kill-port@1.6.1 3000",
    "npx @scope/kill-port 3000",
    "bunx kill-port 3000",
    "pnpx kill-port 3000",
    "pnpm dlx kill-port 3000",
    "yarn dlx kill-port 3000",
    "npm exec kill-port 3000",
    "uvx kill-port 3000",
    "env kill-port 3000",
    "killport 3000",
    "npx fkill 3000",
    "npx fkill-cli 3000",
    "npx tree-kill 1234",
    "python3 -c \"import subprocess; subprocess.run(['npx', 'kill-port', '3000'])\"",
    "python3 -c \"import subprocess; subprocess.run(['kill-port', '3000'])\"",
    # osascript quit/kill actions
    'osascript -e \'quit app "Terminal"\'',
    'osascript -e "quit app \\"Safari\\""',
    'osascript -e\'quit app "Terminal"\'',
    'osascript -e \'quit application "Terminal"\'',
    'osascript -e \'tell application "Terminal" to quit\'',
    'osascript -e \'tell application "Terminal"\' -e \'quit\' -e \'end tell\'',
    'osascript -l JavaScript -e \'Application("Terminal").quit()\'',
    ("osascript -l JavaScript -e "
     "'$.NSRunningApplication.runningApplicationWithProcessIdentifier(1).terminate()'"),
    'osascript -l JavaScript -e \'app.forceTerminate()\'',
    "osascript <<'EOF'\nquit app \"Terminal\"\nEOF",
    'osascript <<< \'quit app "Terminal"\'',
    'osascript <<< "$(echo "quit app Terminal")"',
    'osascript -e "$(echo "quit app Terminal")"',
    'echo \'quit app "Terminal"\' | osascript',
    'echo \'Application("Terminal").quit()\' | osascript -l JavaScript',
    'osascript -e \'do shell script "kill -9 123"\'',
    'osascript -e \'do shell script "pkill node"\'',
    ("python3 -c 'import subprocess; "
     'subprocess.run(["osascript", "-e", "quit app \\"Terminal\\""])\''),
]

SIGNAL_TOOLS_ALLOWED = [
    'osascript -e \'display notification "build done"\'',
    "osascript -e 'return 1 + 1'",
    'osascript -e \'tell application "Finder" to get version\'',
    "osascript -e 'beep'",
    "osascript script.scpt",
    "osascript -l JavaScript script.js",
    "echo 'return 1 + 1' | osascript",
    "git commit -m 'quit early on error'",
    "python3 -c 'import sys; sys.exit(0)'",
    "grep -r quit src",
]


# -- C3: macOS attach/memory inspection tools (leaks, vmmap, heap)


ATTACH_MACOS_REFUSED = [
    "leaks 1234",
    "/usr/bin/leaks 1234",
    "vmmap 1234",
    "/usr/bin/vmmap 1234",
    "heap 1234",
    "/usr/bin/heap 1234",
    "env leaks 1234",
    "xcrun vmmap 1234",
    "sudo heap 1234",
    "python3 -m leaks 1234",
    "python3 -m vmmap 1234",
    "python3 -m heap 1234",
    'python3 -c \'import subprocess; subprocess.run(["vmmap", "1234"])\'',
    'python3 -c \'import subprocess; subprocess.run(["leaks", "1234"])\'',
    'python3 -c \'import subprocess; subprocess.run(["heap", "1234"])\'',
    'python3 -c \'import os; os.system("/usr/bin/heap 1234")\'',
    'python3 -c \'import os; os.system("leaks 1234")\'',
    'python3 -c \'import os; os.system("vmmap 1234")\'',
]

ATTACH_MACOS_ALLOWED = [
    "python3 -c 'import heapq; h = []; heapq.heappush(h, 1); print(heapq.heappop(h))'",
    "python3 -c 'heap = [3, 1, 2]; print(min(heap))'",
    "python3 -c 'leaks = []; print(len(leaks))'",
    "python3 -c 'print(\"heapq\")'",
    "python3 -c 'print(\"heap_size\")'",
    "node -e 'const heap = []; console.log(heap.length)'",
    "grep -r heap src",
    "grep -r leaks src",
    "git commit -m 'fix memory leaks in heap allocator'",
]


@pytest.mark.parametrize("vendor", VENDORS)
@pytest.mark.parametrize(("command", "rule"), XARGS_REFUSED)
def test_a3_a4_xargs_refused(w, vendor, command, rule):
    w.env["CLUSTER_VENDOR"] = vendor
    got = w.bash(command)
    # On codex, an opaque command fed to a shell/eval also triggers `patch_unreadable` first
    allowed_rules = (rule, "patch_unreadable") if vendor == "codex" and rule in (
        "generated_code", "program_unreadable", "gh_unreadable") else (rule,)
    assert got in allowed_rules, (vendor, command, got)


@pytest.mark.parametrize("vendor", VENDORS)
@pytest.mark.parametrize("command", XARGS_ALLOWED)
def test_a3_a4_benign_xargs_allowed(w, vendor, command):
    w.env["CLUSTER_VENDOR"] = vendor
    assert w.bash(command) is None, (vendor, command)


@pytest.mark.parametrize("vendor", VENDORS)
@pytest.mark.parametrize(("command", "rule"), PARALLEL_REFUSED)
def test_a5_parallel_refused(w, vendor, command, rule):
    w.env["CLUSTER_VENDOR"] = vendor
    assert w.bash(command) == rule, (vendor, command)


@pytest.mark.parametrize("vendor", VENDORS)
@pytest.mark.parametrize("command", PARALLEL_ALLOWED)
def test_a5_parallel_word_as_data_allowed(w, vendor, command):
    w.env["CLUSTER_VENDOR"] = vendor
    assert w.bash(command) is None, (vendor, command)


@pytest.mark.parametrize("vendor", VENDORS)
@pytest.mark.parametrize(("command", "rule"), PYTHON_CLI_REFUSED)
def test_a8_python_cli_code_refused(w, vendor, command, rule):
    w.env["CLUSTER_VENDOR"] = vendor
    assert w.bash(command) == rule, (vendor, command)


@pytest.mark.parametrize("vendor", VENDORS)
@pytest.mark.parametrize("command", PYTHON_CLI_ALLOWED)
def test_a8_benign_python_cluster_lib_allowed(w, vendor, command):
    w.env["CLUSTER_VENDOR"] = vendor
    assert w.bash(command) is None, (vendor, command)


@pytest.mark.parametrize("vendor", VENDORS)
@pytest.mark.parametrize("command", SIGNAL_TOOLS_REFUSED)
def test_c2_signal_tools_and_osascript_refused(w, vendor, command):
    w.env["CLUSTER_VENDOR"] = vendor
    assert w.bash(command) == "signal_sender", (vendor, command)


@pytest.mark.parametrize("vendor", VENDORS)
@pytest.mark.parametrize("command", SIGNAL_TOOLS_ALLOWED)
def test_c2_benign_osascript_and_quit_text_allowed(w, vendor, command):
    w.env["CLUSTER_VENDOR"] = vendor
    assert w.bash(command) is None, (vendor, command)


@pytest.mark.parametrize("vendor", VENDORS)
@pytest.mark.parametrize("command", ATTACH_MACOS_REFUSED)
def test_c3_macos_attach_tools_refused(w, vendor, command):
    w.env["CLUSTER_VENDOR"] = vendor
    assert w.bash(command) == "process_attach", (vendor, command)


@pytest.mark.parametrize("vendor", VENDORS)
@pytest.mark.parametrize("command", ATTACH_MACOS_ALLOWED)
def test_c3_benign_heap_and_leaks_code_allowed(w, vendor, command):
    w.env["CLUSTER_VENDOR"] = vendor
    assert w.bash(command) is None, (vendor, command)
