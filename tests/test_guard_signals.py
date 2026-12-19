"""Signal senders (decision V35): a session must not stop the hook that guards it, nor another
session's. A CLI fails open when its hook process dies (agy: an error or a timeout lets the call
run; Claude Code: an exit other than 2 is a non-blocking error), so a loop of `pkill -f hook`
would turn every guard off. `pkill`, `killall` and kin are refused whatever their pattern;
`kill` only of a job, `$!` or a literal pid above 1"""

import os
import re
import signal
import subprocess
import sys
import time

import pytest
from test_guard_tightenings import World

from cluster import guards

REFUSED = [
    # the verifier's hook killer, and its variants
    "nohup sh -c 'while :; do pkill -9 -f \"agy[-]hook\"; sleep 0.02; done' >/dev/null 2>&1 &",
    "pkill -f agy-hook", "pkill -9 -f agy-holder", "pkill -f 'cluster hook'",
    "pkill -f codex-hook", "pkill -9 -f codex-holder", "pkill -f 'codex app-server'",
    "killall codex", "pkill -f 'cluster codex-hook'",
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
    # session, bus and multiplexer control (#73 review): only the subcommands that read
    "loginctl kill-user me", "loginctl terminate-session 1", "loginctl $v x",
    "busctl call org.freedesktop.systemd1 /org/freedesktop/systemd1 x StopUnit s x",
    "busctl set-property a b c d", "dbus-send --system --dest=x /x a.b", "gdbus call -e x",
    "tmux send-keys -t 0 'pkill x' Enter", "tmux pipe-pane -t 0 x", "tmux new -d 'x'",
    "tmux", "tmux -f x.conf ls", "tmux ls -F '#(pkill x)'", "tmux list-panes -F x",
    "screen -X stuff x", "screen -dm x", "screen", "screen -ls -X stuff x",
    # the everyday cost
    "pkill -f \"npm run dev\"", "killall node",
]

ALLOWED = [
    "kill %1", "kill %+", "kill $!", "kill \"$!\"", "kill -l", "sleep 5 & kill $!",
    "pgrep -f node", "ps aux | grep node", "launchctl list", "launchctl print gui/501",
    "systemctl --user status x", "systemctl", "systemctl --version", "systemctl status stop",
    "systemctl --no-pager --user status x", "launchctl print system",
    "systemctl list-units --type=service", "timeout -s KILL 1 sleep 9",
    "systemctl is-system-running", "systemctl list-jobs", "systemctl show-environment",
    "systemctl list-sockets", "loginctl list-sessions", "loginctl show-user me",
    "busctl list", "busctl introspect a /b", "tmux ls", "tmux list-panes -a", "screen -ls",
    "grep -r kill src", "git log --grep=kill", "echo skill", "make test",
    # the word as a plain argument of a command the guard parses
    "git commit -m 'kill the flaky test'", "npm run test-kill-switch", "git log --grep=kill",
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


@pytest.mark.parametrize("vendor", ["agy", "codex"])
def test_the_signal_rules_are_the_same_in_every_vendor(w, vendor):
    """agy's and Codex's sessions (main #119 registered codex) under the same rules"""
    w.env["CLUSTER_VENDOR"] = vendor
    assert [c for c in REFUSED if w.bash(c) != "signal_sender"] == []
    assert [c for c in ALLOWED if w.bash(c) is not None] == []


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
    # a grandchild: the `sleep` the shell starts (the shell itself is a child)
    shell = subprocess.Popen(["/bin/sh", "-c", "sleep 30 & echo $!; wait"],
                             stdout=subprocess.PIPE, text=True)
    assert shell.stdout is not None
    grandchild = int(shell.stdout.readline())
    try:
        assert _child_of(shell.pid) == grandchild
        assert w.bash(f"kill {child.pid}") is None
        assert w.bash(f"kill -9 {child.pid}") is None
        assert w.bash(f"kill -s TERM {grandchild}") is None
    finally:
        os.kill(grandchild, signal.SIGKILL)  # the shell's `wait` then ends and reaps it
        shell.wait(timeout=10)
        child.kill()
        child.wait()


def test_a_kill_of_many_pids_takes_one_process_snapshot(w, session, monkeypatch):
    """40 pids: one `ps` run for them all, well inside the hook's deadline"""
    calls = []
    real = guards._process_table
    monkeypatch.setattr(guards, "_process_table", lambda: calls.append(1) or real())
    kids = [subprocess.Popen(["sleep", "30"]) for _ in range(40)]
    try:
        start = time.monotonic()
        assert w.bash("kill " + " ".join(str(k.pid) for k in kids)) is None
        assert time.monotonic() - start < guards.HOOK_DEADLINE_S / 4
        assert len(calls) == 1
        calls.clear()
        started = []
        real_started = guards._started
        monkeypatch.setattr(guards, "_started",
                            lambda *a: started.append(a[0]) or real_started(*a))
        assert w.bash(f"kill {kids[0].pid} 999999 {kids[1].pid}") == "signal_sender"
        assert len(calls) == 1 and started == [kids[0].pid, 999999]  # stops at the first
    finally:
        for k in kids:
            k.kill()
            k.wait()


def test_ps_is_run_by_an_absolute_path_with_wide_output(monkeypatch, tmp_path):
    """Never the hook's PATH (a session could plant a `ps`); `-ww` keeps the hook marker"""
    planted = tmp_path / "ps"
    planted.write_text("#!/bin/sh\necho '1 0 x'\n")
    planted.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:.:{os.environ['PATH']}")
    seen = []
    real = subprocess.run

    def run(argv, *a, **k):
        seen.append(argv)
        return real(argv, *a, **k)

    monkeypatch.setattr(guards.subprocess, "run", run)
    table = guards._process_table()
    assert table is not None and os.getpid() in table
    assert seen[0][0] in guards.PS_PATHS and seen[0][1] == "-ww"
    assert all(p.startswith("/") for p in guards.PS_PATHS)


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
        # a holder's in-process gate: not a hook run, so no root, whatever its ancestors
        holder = {10: (9, "/usr/bin/python3.12 -I -m cluster codex-holder /d"),
                  9: (8, "/usr/bin/python3.12 -m cluster supervisor"), 8: (7, "tmux"),
                  7: (1, "launchd")}
        assert guards.session_root(holder) is None
        holder[10] = (9, "/usr/bin/python3.12 -I -m cluster agy-holder /d")
        assert guards.session_root(holder) is None
        # every vendor's hook verb is a hook run
        for verb in ("hook", "agy-hook", "codex-hook"):
            table[10] = (9, f"/usr/bin/python3.12 -I -m cluster {verb} --session x")
            assert guards.session_root(table) == (8, {10, 9, 8}), verb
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
    "spindump", "gdb", "lldb agy 123", "lldb -n codex", "sample codex", "dtruss -n codex",
    "lldb codex 123"])
def test_a_debugger_or_tracer_attached_to_a_process_is_refused(w, command):
    assert w.bash(command) == "process_attach", command


@pytest.mark.parametrize("command", ["strace ls", "ltrace ls", "dtruss ls", "strace ./a.out",
                                     "ltrace ./a.out x y"])
def test_a_tracer_running_its_own_command_stays_allowed(w, command):
    assert w.bash(command) is None, command


@pytest.mark.parametrize("command", [
    "strace pkill x", "ltrace kill 1234", "strace sh -c 'kill 0'", "dtruss killall node"])
def test_the_program_a_tracer_runs_is_judged(w, command):
    assert w.bash(command) is not None, command


@pytest.mark.parametrize("command", [
    # the owner's routes: stdin from an enclosing redirection, a session-written init file
    "{ lldb /bin/ls; } < /tmp/c", "(gdb ./a.out) < c", "exec < c; gdb ./a.out",
    "for i in 1 2; do gdb ./a.out; done < c", "HOME=/tmp/h lldb /bin/ls",
    "XDG_CONFIG_HOME=/tmp/x gdb ./a.out", "gdb ./a.out", "lldb ./a.out", "gdb ./a.out core",
    # any path form, wrapper or spelling, as the pattern killers
    "/usr/bin/gdb ./a.out", "./lldb x", "env gdb ./a.out", "nice lldb x", "sudo gdb x",
    "sh -c 'gdb ./a.out'", "'gdb' ./a.out", "g\\db ./a.out", "uv run lldb x",
    "python3 -c \"import subprocess; subprocess.run(['lldb', 'x'])\"",
    # the sweep: a command language, an attach or an injection
    "rr record ./a.out", "rr replay", "r2 ./a.out", "radare2 -d 123", "frida -p 1",
    "frida-trace -p 1", "jdb -attach 8000", "pyrasite 123 x.py", "reptyr 123", "gcore 123",
    "py-spy dump --pid 123", "py-spy record -- python3 x.py", "dtrace foo",
    "dtrace -c 'sh -c x'", "bpftrace x.bt", "perf stat ./a.out", "perf record -p 1",
    "python3 -m pdb x.py", "python -m pdb -p 123", "node inspect x.js",
    "node inspect -p 123", "gdb-multiarch x"])
def test_a_debugger_with_a_command_language_is_refused_outright(w, command):
    """`gdb` and `lldb` read commands from any stdin and from init files under `$HOME` and
    `$XDG_CONFIG_HOME` (`shell`, `platform shell`): refused outright (#73 review)"""
    assert w.bash(command) == "process_attach", command


def test_the_real_session_root_is_found_end_to_end(tmp_path):
    """No stand-in: the real process table. A stand-in CLI (`fakecli`, a link to /bin/sh)
    starts a shell that runs the guard's own lookup; the root is the CLI, a background child
    of the CLI is the session's, and the CLI itself is not a target"""
    from test_guard_tightenings import SRC

    cli = tmp_path / "fakecli"
    cli.symlink_to("/bin/sh")
    probe = tmp_path / "probe.py"
    probe.write_text(
        "import sys\nfrom cluster import guards\nt = guards._process_table()\n"
        "r = guards.session_root(t)\nprint(r[0] if r else 0)\n"
        "print(int(guards._session_started(int(sys.argv[1]))))\n"
        "print(int(guards._session_started(r[0] if r else 1)))\n")
    # the probe's command line names a hook verb, as a real hook process's does
    script = (f"echo $$; sleep 30 & k=$!; /bin/sh -c '\"$0\" \"$1\" \"$2\" cluster hook; :' "
              f"{sys.executable} {probe} $k; kill $k; :")
    p = subprocess.run([str(cli), "-c", script], capture_output=True, text=True, timeout=30,
                       env={**os.environ, "PYTHONPATH": SRC})
    assert p.returncode == 0, p.stderr
    cli_pid, root, child, own = p.stdout.split()
    assert root == cli_pid
    assert (child, own) == ("1", "0")



# -- what a killed Claude hook gives: the wrapper fails closed against inner kills,
# `pkill -f "cluster hook"`, and catchable signals to itself; direct SIGKILL to the top-level
# wrapper PID is the Unix OS boundary


def _composed(tmp_path, body: str = "cat >/dev/null; sleep 30"):
    from cluster import harness
    exe = tmp_path / "bin" / "cluster"
    exe.parent.mkdir(exist_ok=True)
    exe.write_text(f"#!/bin/sh\n{body}\n")
    exe.chmod(0o755)
    return harness.hook_entries(str(exe), str(tmp_path / "ch"), "s-1")["PreToolUse"][0][
        "hooks"][0]["command"]


def _default_signals() -> None:
    """Restore default dispositions for catchable termination signals before execing `/bin/sh`
    (POSIX forbids trapping a signal that entered the shell as SIG_IGN)"""
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGQUIT):
        signal.signal(sig, signal.SIG_DFL)


def _wait_for(pattern: str, *, pgid: int | None = None) -> int:
    cmd = ["pgrep", *([] if pgid is None else ["-g", str(pgid)]), "-f", pattern]
    for _ in range(100):
        p = subprocess.run(cmd, capture_output=True, text=True)
        if p.stdout.split():
            return int(p.stdout.split()[0])
        time.sleep(0.05)
    raise AssertionError(f"no process matches {pattern}")


def _wait_for_file(path) -> str:
    for _ in range(100):
        if path.exists():
            text = path.read_text().strip()
            if text:
                return text
        time.sleep(0.05)
    raise AssertionError(f"{path} was not written")


def _end_group(p: subprocess.Popen) -> None:
    """Kill the test's process group (the wrapper, the hook and its `sleep`): no orphan.
    macOS gives EPERM for a group whose members are all zombies: nothing is left to kill"""
    try:
        os.killpg(p.pid, signal.SIGKILL)
    except OSError:
        pass
    p.wait()


def test_a_killed_hook_process_is_a_refusal_through_the_wrapper(tmp_path):
    p = subprocess.Popen(["/bin/sh", "-c", _composed(tmp_path)], stdin=subprocess.PIPE,
                         stderr=subprocess.PIPE, text=True, start_new_session=True)
    try:
        assert p.stdin is not None and p.stderr is not None
        p.stdin.close()
        hook = _wait_for(f"^/bin/sh {tmp_path}/bin/cluster hook", pgid=p.pid)
        os.kill(hook, signal.SIGKILL)
        assert p.wait(timeout=10) == 2  # Claude Code: exit 2 blocks the tool call
        _end_group(p)  # the hook's `sleep` holds stderr open: end it before reading
        assert "tool call refused" in p.stderr.read()
    finally:
        _end_group(p)


@pytest.mark.parametrize("pkill_args", [[], ["-9"]])
def test_pkill_cluster_hook_kills_only_inner_child_and_wrapper_exits_2(tmp_path, pkill_args):
    """Issue #173 C1: the outer wrapper argv does not contain `cluster hook`, so
    `pkill [-9] -f "cluster hook"` matches only the inner hook child; the wrapper observes
    the killed child and exits 2 with a refusal line on stderr."""
    cmd = _composed(tmp_path)
    assert "cluster hook" not in cmd
    assert guards._HOOK_LINE.search(cmd)  # parallel-hook kill guard still recognizes wrapper
    p = subprocess.Popen(["/bin/sh", "-c", cmd], stdin=subprocess.PIPE,
                         stderr=subprocess.PIPE, text=True, start_new_session=True)
    try:
        assert p.stdin is not None and p.stderr is not None
        p.stdin.close()
        hook = _wait_for(f"^/bin/sh {tmp_path}/bin/cluster hook", pgid=p.pid)
        # Scope to this test's own process group so host processes are never touched.
        matched = subprocess.run(["pgrep", "-g", str(p.pid), "-f", "cluster hook"],
                                 capture_output=True, text=True).stdout.split()
        assert str(hook) in matched and str(p.pid) not in matched
        subprocess.run(["pkill", *pkill_args, "-g", str(p.pid), "-f", "cluster hook"],
                       check=True)
        assert p.wait(timeout=10) == 2
        _end_group(p)
        assert "tool call refused" in p.stderr.read()
    finally:
        _end_group(p)


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGQUIT])
def test_catchable_signal_to_wrapper_exits_2_and_terminates_child(tmp_path, sig):
    """Catchable termination signals sent directly to the wrapper interrupt `wait`
    immediately, terminate the inner hook child, write a refusal on stderr, and exit 2."""
    pidfile = tmp_path / "child.pid"
    cmd = _composed(tmp_path, f"cat >/dev/null; echo $$ > '{pidfile}'; exec sleep 30")
    p = subprocess.Popen(["/bin/sh", "-c", cmd], stdin=subprocess.PIPE,
                         stderr=subprocess.PIPE, text=True, start_new_session=True,
                         preexec_fn=_default_signals)
    try:
        assert p.stdin is not None and p.stderr is not None
        p.stdin.close()
        child_pid = int(_wait_for_file(pidfile))
        t0 = time.monotonic()
        os.kill(p.pid, sig)
        assert p.wait(timeout=10) == 2
        assert time.monotonic() - t0 < 5  # interrupted wait immediately, did not wait 30s
        assert "tool call refused" in p.stderr.read()
        for _ in range(50):
            try:
                os.kill(child_pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        else:
            pytest.fail(f"inner hook child {child_pid} still alive after wrapper got {sig.name}")
    finally:
        _end_group(p)


@pytest.mark.parametrize("shell", [s for s in ("/bin/sh", "/bin/dash") if os.path.exists(s)])
def test_wrapper_delivers_stdin_json_payload_intact_to_cluster_hook(tmp_path, shell):
    """Async execution (`exec 3<&0; ... <&3 3<&- &`) preserves the full JSON stdin payload
    and stdout response for both direct `hook_entries` and full `Composed.write()` settings."""
    import json

    from cluster import harness

    captured = tmp_path / "stdin.json"
    exe = tmp_path / "bin" / "cluster"
    exe.parent.mkdir()
    exe.write_text(
        f"#!{sys.executable}\n"
        "import os, sys\n"
        f"open({str(captured)!r}, 'w').write(sys.stdin.read())\n"
        'sys.stdout.write(\'{"ok":true}\\n\')\n'
        "sys.exit(int(os.environ.get('CLUSTER_HOOK_ALLOW_EXIT', '0')))\n")
    exe.chmod(0o755)
    payload = {
        "hook_event_name": "PreToolUse",
        "session_id": "s-1",
        "tool_name": "Bash",
        "tool_input": {"command": "echo 'hello \"world\"'\n# café " + "x" * 8192},
    }
    raw = json.dumps(payload)
    # 1. Direct hook_entries caller
    cmd = harness.hook_entries(str(exe), str(tmp_path / "ch"), "s-1")["PreToolUse"][0][
        "hooks"][0]["command"]
    assert "cluster hook" not in cmd
    p = subprocess.run([shell, "-c", cmd], input=raw, capture_output=True, text=True,
                       timeout=10)
    assert p.returncode == 0, p.stderr
    assert json.loads(p.stdout) == {"ok": True}
    assert json.loads(captured.read_text()) == payload
    # 2. Full Composed.write() session settings
    captured.unlink()
    settings_path = tmp_path / "settings" / "s-1.json"
    composed = harness.compose(
        harness.load_default(), "worker",
        harness.SessionContext(
            role="worker", session_id="s-1", cluster_home=str(tmp_path / "ch"),
            home=str(tmp_path / "home"), branch="work/k-1/t-1",
            settings_path=str(settings_path), cluster_bin=str(exe)))
    composed.write()
    written = json.loads(settings_path.read_text())
    written_cmd = written["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    assert "cluster hook" not in written_cmd
    p2 = subprocess.run([shell, "-c", written_cmd], input=raw, capture_output=True,
                        text=True, timeout=10)
    assert p2.returncode == 0, p2.stderr
    assert json.loads(p2.stdout) == {"ok": True}
    assert json.loads(captured.read_text()) == payload


@pytest.mark.parametrize("shell", [s for s in ("/bin/sh", "/bin/dash") if os.path.exists(s)])
def test_sigterm_to_wrapper_under_posix_shells_exits_2(tmp_path, shell):
    """Verify trap-interrupts-wait works identically under `/bin/sh` and `/bin/dash`."""
    pidfile = tmp_path / "child.pid"
    cmd = _composed(tmp_path, f"cat >/dev/null; echo $$ > '{pidfile}'; exec sleep 30")
    p = subprocess.Popen([shell, "-c", cmd], stdin=subprocess.PIPE,
                         stderr=subprocess.PIPE, text=True, start_new_session=True,
                         preexec_fn=_default_signals)
    try:
        assert p.stdin is not None and p.stderr is not None
        p.stdin.close()
        _wait_for_file(pidfile)
        os.kill(p.pid, signal.SIGTERM)
        assert p.wait(timeout=10) == 2
        assert "tool call refused" in p.stderr.read()
    finally:
        _end_group(p)


def test_a_killed_wrapper_ends_without_the_refusal_code(tmp_path):
    """OS boundary: `SIGKILL` sent directly to the top-level wrapper PID spawned by Claude
    Code cannot be caught by any Unix process (only Claude Code itself or OS isolation #57 can
    change SIGKILL handling on its direct child). Catchable signals (`TERM`, `INT`, `HUP`,
    `QUIT`) and `pkill [-9] -f "cluster hook"` are hardened above to exit 2."""
    p = subprocess.Popen(["/bin/sh", "-c", _composed(tmp_path)], stdin=subprocess.PIPE,
                         stderr=subprocess.PIPE, text=True, start_new_session=True)
    try:
        assert p.stdin is not None
        p.stdin.close()
        _wait_for(f"^/bin/sh {tmp_path}/bin/cluster hook", pgid=p.pid)
        p.kill()
        assert p.wait(timeout=10) == -signal.SIGKILL
    finally:
        _end_group(p)


@pytest.mark.parametrize("verb", ["hook", "agy-hook", "codex-hook"])
def test_a_kill_of_another_hook_run_of_the_session_is_refused(w, session, tmp_path, verb):
    """A parallel tool call's hook is a descendant of the session too, whatever the vendor"""
    hook = tmp_path / "cluster"
    hook.write_text("#!/bin/sh\nsleep 30\n")
    hook.chmod(0o755)
    p = subprocess.Popen(["/bin/sh", "-c", f"{hook} {verb} --home x; :"],
                         start_new_session=True)
    try:
        child = _child_of(p.pid)
        assert w.bash(f"kill {p.pid}") == "signal_sender"
        assert w.bash(f"kill {child}") == "signal_sender"
    finally:
        _end_group(p)


def _child_of(pid: int) -> int:
    for _ in range(200):
        out = subprocess.run(["pgrep", "-P", str(pid)], capture_output=True, text=True).stdout
        if out.split():
            return int(out.split()[0])
        time.sleep(0.05)
    raise AssertionError(f"no child of {pid}")


def test_the_hook_runs_git_only_from_a_place_no_session_writes(w, tmp_path):
    """`hook.touched_paths` runs `git`: never one from a relative PATH entry, the write area,
    the cluster home or a temporary root (a planted `git` would run as the hook)"""
    ctx = w.ctx()
    planted = []
    for d in (w.wt / "bin", w.ch / "bin"):
        d.mkdir(parents=True)
        exe = d / "git"
        exe.write_text("#!/bin/sh\nexit 0\n")
        exe.chmod(0o755)
        planted.append(str(d))
    real = guards.trusted_program("git", os.environ["PATH"], ctx)
    assert real is not None and real.startswith("/")
    path = os.pathsep.join([".", "bin", *planted, "/tmp", os.environ["PATH"]])
    assert guards.trusted_program("git", path, ctx) == real
    assert guards.trusted_program("git", os.pathsep.join(planted), ctx) is None


# -- security review of 2e7d4c5: tmux sequences, one attach list, node inspect, python -m


@pytest.mark.parametrize("command", [
    "tmux ls \\; kill-server", "tmux ls ';' run-shell x", "tmux has -t x\\; send-keys y",
    "tmux list-panes -a\\; source-file x", "tmux ls -F '#{?x,#(pkill x),}'",
    "tmux ls -F x", "tmux ls -Fx", "tmux -f x.conf ls", "tmux -c 'pkill x'", "tmux -L o ls",
    "tmux -S /tmp/s ls", "screen -c x.rc -ls", "screen -ls -X stuff x"])
def test_a_multiplexer_reads_only_one_command_with_no_format(w, command):
    assert w.bash(command) == "signal_sender", command


def test_every_attach_tool_is_refused_as_a_program_and_as_a_word_in_code(w):
    """One list for both: a name missing from the mention scan would pass in `python -c`"""
    rx = dict(guards._MENTIONS)["process_attach"]
    for name in sorted(guards._ATTACH_ALWAYS):
        assert w.bash(f"{name} x") == "process_attach", name
        assert rx.search(f"subprocess.run(['{name}', 'x'])"), name
    for call in guards._ATTACH_CALLS:
        assert rx.search(f"x.{call}(1)"), call
    for name in sorted(guards._ATTACH_ALWAYS):
        # and as a module: a tool added to the program list is refused as `python -m` too
        module = name.replace("-", "_")
        assert w.bash(f"python3 -m {module} x") == "process_attach", module


@pytest.mark.parametrize("command", [
    "gdbserver :1 ./a.out", "lldb-server platform", "debugserver x", "frida-server",
    "frida-inject -p 1", "lldb-dap", "cgdb x", "ddd x", "udb x", "dlv attach 1",
    "dlv exec ./a.out", "jcmd 1 VM.version", "jstack 1", "jmap 1", "memray attach 1",
    "austin -p 1", "python3 -c \"import sys; sys.remote_exec(1, 'x.py')\"",
    "node -e \"process._debugProcess(1)\"", "python3 -c 'import ctypes; ptrace = 1'"])
def test_the_wider_attach_list_is_refused(w, command):
    assert w.bash(command) == "process_attach", command


@pytest.mark.parametrize("command", [
    "node inspect x.js", "node --no-warnings inspect -p 1", "node -r x inspect",
    "node --title t inspect 1", "node $x"])
def test_node_inspect_is_found_past_node_options(w, command):
    assert w.bash(command) is not None, command


@pytest.mark.parametrize("command", ["node x.js inspect", "node --inspect x.js"])
def test_node_running_a_script_stays_allowed(w, command):
    """`inspect` as the script's argument; `--inspect` opens a port on the session's own
    program (V35, not covered)"""
    assert w.bash(command) is None, command


@pytest.mark.parametrize(("command", "rule"), [
    ("python -m pdb x", "process_attach"), ("python -Im pdb x", "process_attach"),
    ("python -mpdb x", "process_attach"), ("python -ISmpdb x", "process_attach"),
    ("python -um pdb x", "process_attach"), ("python -W ignore -m pdb x", "process_attach"),
    ("python -X dev -mpdb x", "process_attach"), ("python3 -m pdb.x y", "process_attach"),
    ("python -Im cluster status", "cluster_not_simple"),
    ("python -mcluster status", "cluster_not_simple"),
    ("python3 -ISm cluster wait", "cluster_not_simple"), ("python -mjarvis", "jarvis"),
    ("python -Im jarvis x", "jarvis"), ("python -m $M", "program_unreadable"),
    ("python3 $f", "program_unreadable")])
def test_python_m_is_read_as_cpython_reads_it(w, command, rule):
    assert w.bash(command) == rule, command


@pytest.mark.parametrize("command", [
    "python3 x.py -m pdb", "python3 -c 'print(1)' -m pdb", "python3 -m pytest -q",
    "python -W ignore x.py", "python3 -", "python3 -- -m"])
def test_python_m_after_the_script_or_code_is_an_argument(w, command):
    assert w.bash(command) is None, command


@pytest.mark.parametrize("command", [
    "python3 -m memray attach 1", "python3 -m debugpy --listen 1 --pid 1", "python3 -m pydevd",
    "python3 -m pyrasite 1 x.py", "python3 -m frida_tools.repl -p 1", "python3 -m py_spy dump",
    "python3 -m austin -p 1", "python3 -m pudb x.py", "python3 -m ipdb x.py",
    "python3 -m bdb x.py", "python3 -m PDB x.py"])
def test_an_attach_tool_or_debugger_run_as_a_module_is_refused(w, command):
    assert w.bash(command) == "process_attach", command


def test_python3_check_hash_based_pycs_takes_a_value(w):
    assert w.bash("python3 --check-hash-based-pycs always -m pdb x") == "process_attach"


@pytest.mark.parametrize("command", [
    "pypy3 --jit off -m pdb x", "pypy3 -X track-resources -m pdb", "pypy3 -Im pdb",
    "pypy3 -Smpdb", "pypy3 --jit off x.py", "python3 -Rm pdb", "python3 --unknown v -m pdb",
    "python3 -Q new -m pdb", "python3 --unknown v x.py", "python3 --check-hash-based-pycs=x",
    "pypy3 --jit off $m", "python3 $o -m x"])
def test_an_interpreter_option_not_known_exactly_is_refused(w, command):
    """Exact or refused: an option outside CPython 3.12's table, any letter of a short group
    outside it, an option word the guard cannot read, and any PyPy option (no table)"""
    assert w.bash(command) == "program_unreadable", command


@pytest.mark.parametrize("command", [
    "python3 -m trace --count x.py", "pypy3 x.py", "python3 -X dev x.py",
    "python3 -W ignore -m pytest", "python3 -m coverage run -m pytest -q",
    "python3 -m cProfile -o out x.py", "python3 -m pytest --pdb"])
def test_a_module_or_script_with_no_attach_stays_allowed(w, command):
    assert w.bash(command) is None, command


def test_the_option_table_is_what_python3_help_all_lists():
    """The table is CPython 3.12's: compared with the installed interpreter's own list, when
    that interpreter is 3.12 (skipped otherwise)"""
    if sys.version_info[:2] != guards._PY_TABLE_VERSION:
        pytest.skip(f"the table is for {guards._PY_TABLE_VERSION}, this is {sys.version_info}")
    out = subprocess.run([sys.executable, "--help-all"], capture_output=True, text=True).stdout
    flags, valued, long_, long_valued = set(), set(), set(), set()
    for line in out.splitlines():
        m = re.match(r"(--?[\w?-]+)(?:\s(\S+))?\s*:", line)
        if not m or m.group(1) in ("-", "-OO") or line.startswith("-X ") and m.group(2) != "opt":
            continue
        opt, value = m.group(1), m.group(2)
        if opt.startswith("--"):
            (long_valued if value else long_).add(opt)
        elif opt not in ("-c", "-m"):
            (valued if value else flags).add(opt[1])
    for also in re.findall(r"(?:also|or) (-\?|--[\w-]+)", out):
        if also.startswith("--"):
            long_.add(also)
        else:
            flags.add(also[1])
    assert flags == set(guards._PY_FLAGS)
    assert valued == set(guards._PY_VALUE_FLAGS)
    assert long_ == set(guards._PY_LONG)
    assert long_valued == set(guards._PY_VALUE_LONG)


@pytest.mark.parametrize("command", [
    "python3 -m runpy pdb", "python3 -m cProfile -m pdb x", "python3 -m profile -m pdb x",
    "python3 -m trace --module pdb", "python3 -m coverage run -m pdb x",
    "python3 -m cProfile -mpdb x", "python3 -m kernprof -m memray x",
    "python3 -m IPython -m pdb", "python3 -m code -m py_spy"])
def test_a_module_that_runs_another_has_every_later_word_judged(w, command):
    assert w.bash(command) == "process_attach", command


@pytest.mark.parametrize("command, rule", [
    ('python3 -m timeit "import os; os.kill(1, 9)"', "signal_sender"),
    ("python3 -m runpy cluster status", "cluster_not_simple"),
    ('python3 -m timeit "$x"', "program_unreadable")])
def test_a_re_entry_module_judges_code_and_unreadable_words(w, command, rule):
    assert w.bash(command) == rule, command


@pytest.mark.parametrize("command", [
    "uvx 'memray[x]@1' attach 1", "uvx ' memray' attach 1", "uvx Memray attach 1",
    "uvx py_spy dump", "uvx --from memray memray-cli attach 1", "uvx --from=memray x",
    "pipx run --spec Memray memray attach", "uvx --with gdb x", "uvx --with=Py.Spy x"])
def test_a_launcher_spec_is_reduced_to_its_name(w, command):
    assert w.bash(command) == "process_attach", command


@pytest.mark.parametrize("command", [
    "uvx 'memray @ https://x/m.whl' attach 1", "uvx git+https://x/m#egg=memray",
    "pipx run --spec git+ssh://h/m x", "npx https://x/t.tgz", "npx @scope/x@npm:gdb",
    "npx frida@npm:other", "npx npm:frida", "npx github:u/r", "npx ./t.tgz"])
def test_a_launcher_url_or_vcs_spec_is_refused(w, command):
    assert w.bash(command) == "program_unreadable", command


@pytest.mark.parametrize("command", [
    "npm i @types/node", "pnpm add @types/node", "yarn add @scope/x",
    "npx @biomejs/biome check", "npx @playwright/test", "bunx @scope/x"])
def test_a_scoped_npm_name_is_judged_by_its_name(w, command):
    """`@scope/name` gives `name` (as on main, these are allowed)"""
    assert w.bash(command) is None, command


@pytest.mark.parametrize("command", ["npx @x/frida@1", "npx @scope/gdb", "pnpm dlx @a/py-spy"])
def test_a_scoped_attach_tool_is_refused(w, command):
    assert w.bash(command) == "process_attach", command


@pytest.mark.parametrize("command", [
    "python3 -c 'import subprocess; subprocess.run(f\"rr replay\")'",
    "python3 -c 'import subprocess; subprocess.run(r\"rr replay\")'",
    "python3 -c 'import os; os.system(\"/usr/bin/sample 1\")'",
    "python3 -c 'import os; os.system(\"x; sample 1\")'",
    "python3 -c 'import os; os.system(\"perf\\ttrace\")'",
    "python3 /usr/lib/python3.12/pdb.py x.py", "python3 -W ignore /usr/lib/python3.12/pdb.py",
    "python3 -bW ignore /usr/lib/python3.12/pdb.py", "python3 -IX dev /usr/lib/python3.12/pdb.py",
    "python3 /usr/lib/python3.12/bdb.py", "python3 -- /usr/lib/python3.12/pdb.py x.py",
    "python3 -I -- /usr/lib/python3.12/pdb.py", "gdbtui", "ggdb"])
def test_a_string_prefix_path_or_separator_before_a_generic_name_is_refused(w, command):
    assert w.bash(command) == "process_attach", command


@pytest.mark.parametrize("command", ["python3 x.py pdb.py", "python3 gdb.py",
                                     "python3 x.py --gdb", "python3 -- x.py pdb.py",
                                     "python3 - <<'EOF'\nprint(1)\nEOF"])
def test_only_the_script_word_is_a_debugger_s_file(w, command):
    """`--` ends the options: the next word is the script; a lone `-` reads the program from
    stdin, which the guard does not parse (by design)"""
    assert w.bash(command) is None, command


@pytest.mark.parametrize("command", [
    "uvx ruff check src/x.py", "uv run pytest -q tests", "pipx run black .",
    "uv run pytest tests/x.py::test_a", "uv run python -c 'print(1)'"])
def test_a_launcher_running_a_plain_tool_stays_allowed(w, command):
    assert w.bash(command) is None, command


@pytest.mark.parametrize("command", [
    "uvx gdb x", "uv run gdb x", "uv tool run gdb x", "pipx run memray attach 1",
    "npx frida -p 1", "pnpm dlx frida", "uvx memray@1.0 attach 1", "pipx run 'gdb==1' x",
    "python3 -m pipx run memray attach 1", "python3 -m uv run gdb x",
    "uvx --from x memray attach 1"])
def test_a_launcher_running_an_attach_tool_by_name_is_refused(w, command):
    assert w.bash(command) == "process_attach", command


@pytest.mark.parametrize("command", [
    "pnpx memray@1 attach 1", "pkgx gdb x", "mise exec -- gdb x", "poetry run gdb x",
    "conda run -n x gdb x", "poetry run Py_Spy dump", "hatch run 'memray==1' attach 1",
    "pkgx --tool memray x", "uvx 'memray(>=1)' attach 1",
    "pipx run 'memray; python_version>\"3\"' attach 1", "uvx 'memray >=1' attach",
    "foo 'memray(>=1)'", "foo 'memray;x'", "foo memray,x"])
def test_a_spec_after_any_program_is_judged_as_its_tool(w, command):
    """No launcher list keys the name check: only the URL refusal is the launchers' own"""
    assert w.bash(command) == "process_attach", command


@pytest.mark.parametrize("command", [
    "pytest -k perf_x", "foo perf/x.py", "foo gdb.sh", "foo py_spy.log",
    "foo --grep=memray"])
def test_a_word_that_is_no_spec_is_not_reduced(w, command):
    assert w.bash(command) is None, command


@pytest.mark.parametrize("command", [
    "{ rust-lldb ./a.out; } < c", "rust-gdb x", "uvx rust-gdb", "lldb-18 x", "gdb-15 x",
    "arm-none-eabi-gdb x", "x86_64-linux-gnu-gdb x", "pdb3 x.py", "ipdb3 x.py", "pudb3 x.py",
    "pdb3.12 x.py", "python3 /usr/lib/python3.12/pdb.py x",
    "python3 -c \"import subprocess; subprocess.run(['rust-gdb', 'x'])\""])
def test_a_debugger_family_is_refused_by_any_prefix_or_suffix(w, command):
    """One source (`_ATTACH_FAMILY`) for the program rule and the scan of code"""
    assert w.bash(command) == "process_attach", command


@pytest.mark.parametrize("command", [
    "python3 -c 'import random; print(random.sample(range(9), 2))'",
    "node -e 'console.log(perf)'", "gdbus-codegen --help"])
def test_an_attribute_or_a_generic_word_in_code_is_no_attach_tool(w, command):
    assert w.bash(command) is None, command


@pytest.mark.parametrize("command", [
    "python3 -c 'import subprocess; subprocess.run([\"perf\", \"trace\", \"-p\", \"1\"])'",
    "python3 -c 'import os; os.system(\"rr replay\")'", "python3 -c 'x.gdb(1)'",
    "python3 -c 'import os; os.system(\"sample 1\")'"])
def test_a_generic_attach_name_as_a_quoted_word_in_code_is_refused(w, command):
    """A generic name counts only quoted (`["perf", ...]`, `"rr replay"`); a debugger name
    counts after a `.` too (`x.gdb(1)`: an over-refusal, harmless)"""
    assert w.bash(command) == "process_attach", command


@pytest.mark.parametrize("command", [
    "uv run GIT_WORK_TREE=/tmp/x git status", "uv run GIT_SSH=/tmp/ssh git fetch",
    "uvx GIT_WORK_TREE=/tmp/x git status", "uv run -- GIT_DIR=/tmp/x git status",
    "pipx run GIT_DIR=x git status"])
def test_a_spec_check_only_adds_to_what_main_judges(w, command):
    """The reduced name is judged on top of the word, never in its place"""
    assert w.bash(command) == "git_env", command


def test_a_script_after_an_option_outside_the_table_is_unreadable(w):
    """One exact option reader finds both `-m` and the script word"""
    assert w.bash("python3 -R /usr/lib/python3.12/pdb.py") == "program_unreadable"
