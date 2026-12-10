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
    "kill -- -123", "kill -s KILL -- -1", "kill 1",
    # targets the guard cannot read
    "kill $(pgrep -f hook)", "kill `pgrep x`", "pgrep x | xargs kill", "kill $x",
    "kill -9 $(cat pidfile)", "kill {1..3}", "kill 1*",
    # by any spelling, behind wrappers and runners, in code it cannot read
    "exec kill -9 0", "/bin/kill 0", "KILL 0", "\\kill 0", "kil''l 0", "env pkill x",
    "sudo killall node", "uv run pkill x", "bash -c 'pkill x'", "sh -c \"kill -9 $PPID\"",
    "python3 -c \"import os; os.kill(0, 9)\"", "perl -e 'kill 9, -1'",
    "node -e \"process.kill(1)\"",
    "python3 -c \"import subprocess; subprocess.run(['pkill', 'x'])\"",
    # other senders
    "killall5 -9", "skill -KILL u", "snice +5 x", "xkill", "fuser -k 8080/tcp",
    "launchctl bootout gui/501/x", "launchctl kill 9 gui/501/x", "systemctl --user kill x",
    # the everyday cost
    "pkill -f \"npm run dev\"", "killall node",
]

ALLOWED = [
    "kill %1", "kill %+", "kill $!", "kill \"$!\"", "kill 12345", "kill -9 12345",
    "kill -s TERM 12345", "kill -l", "sleep 5 & kill $!", "pgrep -f node", "ps aux | grep node",
    "launchctl list", "systemctl --user status x", "timeout -s KILL 1 sleep 9",
    "grep -r kill src", "git log --grep=kill", "echo skill", "make test",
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
    hook.write_text("#!/bin/sh\nsleep 0.3\necho deny\n")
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

