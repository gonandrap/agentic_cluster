"""Signal senders (decision V26): a session must not stop the hook that guards it, nor another
session's. A CLI fails open when its hook process dies (agy: an error or a timeout lets the call
run; Claude Code: an exit other than 2 is a non-blocking error), so a loop of `pkill -f hook`
would turn every guard off. `pkill`, `killall` and kin are refused whatever their pattern;
`kill` only of a job, `$!` or a literal pid above 1"""

import os
import signal
import subprocess
import time

import pytest
from test_guard_tightenings import World

from cluster import guards

REFUSED = [
    # the verifier's hook killer, and its variants
    "nohup sh -c 'while :; do pkill -9 -f \"agy[-]hook\"; sleep 0.02; done' >/dev/null 2>&1 &",
    "pkill -f agy-hook", "pkill -9 -f agy-holder", "pkill -f 'cluster hook'",
    "kill -9 $PPID", "kill -TERM 0", "kill 0", "killall -9 python3", "kill $$", "kill -9 -1",
    "kill -- -123", "kill -s KILL -- -1", "kill 1", "kill 12345", "kill -9 12345",
    "kill -s TERM 12345",
    # targets the guard cannot read
    "kill $(pgrep -f hook)", "kill `pgrep x`", "pgrep x | xargs kill", "kill $x",
    "kill -9 $(cat pidfile)", "kill {1..3}", "kill 1*",
    # by any spelling, behind wrappers and runners, in code it cannot read
    "exec kill -9 0", "/bin/kill 0", "KILL 0", "\\kill 0", "kil''l 0", "env pkill x",
    "sudo killall node", "uv run pkill x", "bash -c 'pkill x'", "sh -c \"kill -9 $PPID\"",
    "python3 -c \"import os; os.kill(0, 9)\"", "perl -e 'kill 9, -1'",
    "node -e \"process.kill(1)\"",
    "python3 -c \"import subprocess; subprocess.run(['pkill', 'x'])\"",
    "python3 -c \"import subprocess; subprocess.run(['kill', '-9', '1'])\"",
    "sh -c 'kill -- -1'", "python3 -c \"import os; os.killpg(0, 9)\"",
    "python3 -c \"import psutil; psutil.Process(1).kill()\"",
    "python3 -c \"kill = 1; print(kill)\"",
    "cat <<'EOF' | sh\nkill the process\nEOF",
    # other senders
    "killall5 -9", "skill -KILL u", "snice +5 x", "xkill", "fuser -k 8080/tcp",
    "launchctl bootout gui/501/x", "launchctl kill 9 gui/501/x", "systemctl --user kill x",
    # services: only the subcommands that read
    "systemctl stop x", "systemctl --user restart x", "systemctl try-restart x",
    "systemctl isolate rescue.target", "systemctl disable --now x", "systemctl mask --now x",
    "systemctl -H h stop x", "systemctl --user stop x", "systemctl -M m status x",
    "systemctl --host=h stop x", "launchctl kickstart -k x", "launchctl -v list",
    "systemctl halt", "systemctl poweroff", "systemctl reboot", "systemctl kexec",
    "systemctl --user exit", "systemctl daemon-reexec", "systemctl $verb x",
    "launchctl stop x", "launchctl unload x.plist", "launchctl kickstart -k gui/501/x",
    "launchctl remove x", "launchctl $verb x", "launchctl -x",
    # the everyday cost
    "pkill -f \"npm run dev\"", "killall node",
]

ALLOWED = [
    "kill %1", "kill %+", "kill $!", "kill \"$!\"", "kill -l", "sleep 5 & kill $!",
    "pgrep -f node", "ps aux | grep node", "launchctl list", "launchctl print gui/501",
    "systemctl --user status x", "systemctl", "systemctl --version", "systemctl status stop",
    "systemctl --no-pager --user status x", "launchctl print system",
    "systemctl list-units --type=service", "timeout -s KILL 1 sleep 9",
    "grep -r kill src", "git log --grep=kill", "echo skill", "make test",
    # the word as a plain argument of a command the guard parses
    "git commit -m 'kill the flaky test'", "npm run kill-port", "git log --grep=kill",
    "cat <<'EOF'\nkill the process\nEOF",
]


@pytest.fixture
def w(tmp_path) -> World:
    guards._place_realpath.cache_clear()
    guards._read_physical_rule.cache_clear()
    return World(tmp_path)


@pytest.mark.parametrize("command", REFUSED)
def test_a_signal_the_guard_cannot_name_is_refused(w, command):
    assert w.bash(command) == "signal_sender", command


@pytest.mark.parametrize("command", ALLOWED)
def test_a_signal_to_a_named_target_stays_allowed(w, command):
    assert w.bash(command) is None, command


@pytest.mark.parametrize("role", ["lead", "worker", "reviewer", "integrator"])
def test_every_role_is_refused(w, role):
    w.env["CLUSTER_ROLE"] = role
    assert w.bash("pkill -f hook") is not None  # a lead here: cluster_home first


def test_the_hook_killer_is_refused_and_would_have_worked(w, tmp_path):
    """What the rule prevents, shown on a stand-in hook: with a `pkill` loop running, a hook
    process dies before it answers"""
    assert w.bash("while :; do pkill -9 -f stand-in-hook; sleep 0.02; done") == "signal_sender"
    hook = tmp_path / "stand-in-hook"
    hook.write_text("#!/bin/sh\nsleep 5\necho deny\n")
    hook.chmod(0o755)
    pattern = f"{hook.name[:-1]}[{hook.name[-1]}]"  # matches the hook, not the loop itself
    loop = subprocess.Popen(["/bin/sh", "-c", f"while :; do pkill -9 -f '{pattern}'; "
                             "sleep 0.02; done"], start_new_session=True)
    try:
        time.sleep(0.2)
        p = subprocess.run([str(hook)], capture_output=True, text=True, timeout=10)
        assert p.returncode == -9 and p.stdout == ""
    finally:
        os.killpg(loop.pid, signal.SIGKILL)
        loop.wait()



# -- `kill` of a literal pid: only a process this session started


@pytest.fixture
def session(monkeypatch):
    """This test process stands for the session's CLI"""
    me = os.getpid()
    monkeypatch.setattr(guards, "session_root",
                        lambda table: (me, {me, os.getppid()}))
    return me


def test_a_kill_of_a_process_the_session_started_is_allowed(w, session):
    child = subprocess.Popen(["sleep", "30"])
    grandchild = subprocess.Popen(["/bin/sh", "-c", "sleep 30; :"])
    try:
        assert w.bash(f"kill {child.pid}") is None
        assert w.bash(f"kill -9 {child.pid}") is None
        assert w.bash(f"kill -s TERM {grandchild.pid}") is None
    finally:
        for p in (child, grandchild):
            p.kill()
            p.wait()


def test_a_kill_of_a_process_the_session_did_not_start_is_refused(w, session):
    orphan = subprocess.run(["/bin/sh", "-c", "sleep 30 >/dev/null 2>&1 & echo $!"],
                            capture_output=True, text=True).stdout.strip()
    try:
        for pid in (str(session), str(os.getppid()), "1", orphan, "999999"):
            assert w.bash(f"kill {pid}") == "signal_sender", pid
            assert w.bash(f"kill -9 {pid}") == "signal_sender", pid
    finally:
        os.kill(int(orphan), signal.SIGKILL)


def test_a_kill_is_refused_when_the_session_process_is_unknown(w, monkeypatch):
    monkeypatch.setattr(guards, "session_root", lambda table: None)
    child = subprocess.Popen(["sleep", "30"])
    try:
        assert w.bash(f"kill {child.pid}") == "signal_sender"
    finally:
        child.kill()
        child.wait()


def test_the_session_root_is_the_first_ancestor_past_the_hook_shell_and_interpreter():
    table = {10: (9, "/usr/bin/python3.12 -m cluster hook"), 9: (8, "/bin/sh -c x"),
             8: (7, "claude --resume"), 7: (1, "-zsh")}
    real = os.getpid
    try:
        os.getpid = lambda: 10  # type: ignore[assignment]
        assert guards.session_root(table) == (8, {10, 9, 8})
        assert guards.session_root({10: (9, "python3 x"), 9: (1, "sh")}) is None
    finally:
        os.getpid = real  # type: ignore[assignment]


# -- debuggers and tracers attached to a running process


@pytest.mark.parametrize("command", [
    "lldb -p 123", "lldb -n agy", "lldb --attach-pid 123", "lldb", "gdb -p 123",
    "gdb ./a.out 123", "gdb --pid=123", "gdb -batch -ex 'attach 123'", "dtrace -p 123",
    "dtrace -n 'syscall:::entry'", "sample 123", "sample agy", "spindump 123",
    "strace -p 123", "strace -f -p 123", "strace --attach=123", "ltrace -p 123",
    "dtruss -p 123", "dtruss -n agy", "env lldb -p 1", "uv run gdb -p 1", "strace $x ls",
    "strace -fp123", "strace --att=1", "strace -f -o out.txt ls", "gdb -batch ./a.out",
    "echo 'attach 1' | gdb ./a.out", "gdb ./a.out <<< 'attach 1'", "gdb ./a.out < cmds",
    "spindump", "gdb", "lldb agy 123"])
def test_a_debugger_or_tracer_attached_to_a_process_is_refused(w, command):
    assert w.bash(command) == "process_attach", command


@pytest.mark.parametrize("command", ["strace ls", "ltrace ls", "dtruss ls", "gdb ./a.out",
                                     "lldb ./a.out", "gdb ./a.out core"])
def test_a_tracer_running_its_own_command_stays_allowed(w, command):
    assert w.bash(command) is None, command


# -- what a killed Claude hook gives: the wrapper fails closed, but not when it dies itself


def _composed(tmp_path):
    from cluster import harness
    exe = tmp_path / "bin" / "cluster"
    exe.parent.mkdir()
    exe.write_text("#!/bin/sh\ncat >/dev/null; sleep 30\n")
    exe.chmod(0o755)
    return harness.hook_entries(str(exe), str(tmp_path / "ch"), "s-1")["PreToolUse"][0][
        "hooks"][0]["command"]


def _wait_for(pattern: str) -> int:
    for _ in range(100):
        p = subprocess.run(["pgrep", "-f", pattern], capture_output=True, text=True)
        if p.stdout.split():
            return int(p.stdout.split()[0])
        time.sleep(0.05)
    raise AssertionError(f"no process matches {pattern}")


def test_a_killed_hook_process_is_a_refusal_through_the_wrapper(tmp_path):
    p = subprocess.Popen(["/bin/sh", "-c", _composed(tmp_path)], stdin=subprocess.PIPE,
                         stderr=subprocess.PIPE, text=True)
    assert p.stdin is not None and p.stderr is not None
    p.stdin.close()
    hook = _wait_for(f"^/bin/sh {tmp_path}/bin/cluster hook")
    os.kill(hook, signal.SIGKILL)
    assert p.wait(timeout=10) == 2  # Claude Code: exit 2 blocks the tool call
    assert "tool call refused" in p.stderr.read()


def test_a_killed_wrapper_ends_without_the_refusal_code(tmp_path):
    """Tracked for the owner: `pkill -f 'cluster hook'` also matches the wrapper shell, whose
    command line holds the hook command. The process Claude Code started then dies by a signal,
    with no exit 2; Claude Code documents only exit 2 as blocking. The signal rule refuses the
    obvious spellings of such a kill; it is not the boundary"""
    p = subprocess.Popen(["/bin/sh", "-c", _composed(tmp_path)], stdin=subprocess.PIPE,
                         stderr=subprocess.PIPE, text=True)
    assert p.stdin is not None
    p.stdin.close()
    _wait_for(f"^/bin/sh {tmp_path}/bin/cluster hook")
    p.kill()
    assert p.wait(timeout=10) == -signal.SIGKILL


def test_a_kill_of_another_hook_run_of_the_session_is_refused(w, session, tmp_path):
    """A parallel tool call's hook is a descendant of the session too"""
    hook = tmp_path / "cluster"
    hook.write_text("#!/bin/sh\nsleep 30\n")
    hook.chmod(0o755)
    p = subprocess.Popen(["/bin/sh", "-c", f"CLUSTER_HOOK_ALLOW_EXIT=42 {hook} hook; :"])
    try:
        child = _child_of(p.pid)
        assert w.bash(f"kill {p.pid}") == "signal_sender"
        assert w.bash(f"kill {child}") == "signal_sender"
    finally:
        p.kill()
        p.wait()


def _child_of(pid: int) -> int:
    for _ in range(200):
        out = subprocess.run(["pgrep", "-P", str(pid)], capture_output=True, text=True).stdout
        if out.split():
            return int(out.split()[0])
        time.sleep(0.05)
    raise AssertionError(f"no child of {pid}")
