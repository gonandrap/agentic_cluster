"""R6: stopping a Codex turn as the real CLI needs it. SIGTERM to `codex exec` orphans its tool
command; the host snapshots the CLI's process tree, interrupts it with SIGINT, then SIGKILLs
what is left of the tree (from its memory). A dead host's tree is left running and logged:
no record on disk names a process to kill (D71). Also R3: the host directory is outside the
cluster home. Portable: `ps` only, no `/proc`, no `/home`"""

import contextlib
import os
import signal
import subprocess
import time
import uuid

from test_host import hdir, idle_after, made, state, wait_for  # noqa: F401

from cluster import home, host, layout, sessions


def _marked(mark: str) -> list[int]:
    out = subprocess.run(["ps", "-A", "-ww", "-o", "pid=,command="], capture_output=True,
                         text=True, timeout=10).stdout
    return [int(line.split(None, 1)[0]) for line in out.splitlines()
            if mark in line and "ps -A" not in line]


def _sleeper(fake_codex):
    mark = f"R6-{uuid.uuid4().hex[:8]}"
    fake_codex.queue(tools=[{"tool_name": "Bash", "tool_input": {
        "command": f"sleep 61; echo {mark}"}}], text="never")
    return mark


def _running(conn, fake_codex, mark):
    row = sessions.spawn(conn, "o-1", "lead", prompt="sleep")
    try:
        wait_for(lambda: _marked(mark) and (state(row).get("child") or {}).get("pid"))
    except AssertionError:
        raise AssertionError(f"{_marked(mark)} {state(row)} "
                             f"{(hdir(row) / 'host.log').read_text()[-1500:]}") from None
    return row


def test_the_host_directory_is_outside_the_cluster_home(conn, made, fake_codex):  # noqa: F811
    row = sessions.spawn(conn, "o-1", "lead", prompt="first")
    idle_after(conn, row, 1)
    d = hdir(row)
    ch = home.cluster_home()
    assert d.parent == layout.hosts_cluster_dir(ch, "k-0000000a")
    assert not str(d).startswith(str(ch) + "/")
    assert fake_codex.calls()[-1]["config"]["sandbox_workspace_write"]["writable_roots"] == [
        str(ch)]


def test_a_stop_interrupts_the_cli_and_leaves_no_tool_command(conn, made,  # noqa: F811
                                                              fake_codex):
    mark = _sleeper(fake_codex)
    row = _running(conn, fake_codex, mark)
    marked = _marked(mark)
    assert "tree" not in state(row)["child"]  # D71: the snapshot stays in the host's memory
    sessions.stop(conn, row["session_id"])
    wait_for(lambda: not _marked(mark), timeout=15)
    wait_for(lambda: all(host.proc_start(p) is None for p in marked), timeout=15)
    log = (hdir(row) / "host.log").read_text()
    assert "stopped mid-turn" in log
    # R13: a SIGINT stop ends with no terminal event: a stop, never a failure
    assert "turn failed" not in log and not state(row).get("failure")


def test_a_tree_a_dead_host_left_is_left_running_and_logged(conn, made,  # noqa: F811
                                                             fake_codex):
    """The host is SIGKILLed, then the CLI is SIGTERMed: its tool command runs on as an
    orphan with no marker. The next resume does not kill it (no record names it, D71) and
    the host's log says so"""
    mark = _sleeper(fake_codex)
    row = _running(conn, fake_codex, mark)
    st = state(row)
    os.kill(st["pid"], signal.SIGKILL)
    os.kill(st["child"]["pid"], signal.SIGTERM)
    wait_for(lambda: not host.running(hdir(row)) and host.proc_start(st["child"]["pid"]) is None)
    orphans = _marked(mark)
    assert orphans  # the orphan runs on
    try:
        fake_codex.queue(text="back")
        sessions.resume(conn, row["session_id"], "again")
        idle_after(conn, row, 2)
        assert _marked(mark) == orphans
        assert "is left running" in (hdir(row) / "host.log").read_text()
    finally:
        for pid in orphans:
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGKILL)


def test_a_recorded_tree_entry_that_is_another_process_now_is_spared(tmp_path):
    d = tmp_path / "h"
    d.mkdir()
    other = subprocess.Popen(["sleep", "30"], start_new_session=True)
    try:
        host.write_json(d / "state.json", {"child": {
            "pid": 999999, "start": "x", "pgid": 999999,
            "tree": [[other.pid, "Mon Jan  1 00:00:00 2001"]]}})
        assert not host.kill_child(d, "codex", ("m",), wait=1)
        assert other.poll() is None
    finally:
        other.kill()
        other.wait()


# -- F30: a recorded tree is killed pid by pid, only what passes every check


def _lstart(epoch: float) -> str:
    return " ".join(time.strftime("%a %b %d %H:%M:%S %Y", time.localtime(epoch)).split())


def _orphan(tmp_path) -> int:
    """A process whose parent is init: started by a shell that exits at once"""
    pidfile = tmp_path / "orphan.pid"
    subprocess.run(["/bin/sh", "-c", f"sleep 30 >/dev/null 2>&1 & echo $! > {pidfile}"],
                   check=True, timeout=10)
    pid = int(pidfile.read_text())
    wait_for(lambda: host.proc_parent(pid) == 1, timeout=5)
    return pid


def _gone(pid: int) -> bool:
    return host.proc_start(pid) is None


def test_lstart_parses_in_the_c_locale():
    start = host.proc_start(os.getpid())
    assert start is not None and host.lstart_epoch(start) is not None
    assert abs(host.lstart_epoch(_lstart(1.8e9)) - 1.8e9) < 1  # type: ignore[operator]
    assert host.lstart_epoch("x") is None and host.lstart_epoch(None) is None


def test_a_start_time_is_the_same_on_every_look():
    """A recorded start matches a fresh one (Linux: procps' `lstart` moved by a second from
    one call to the next, so a recorded tree never matched and a stop killed nothing)"""
    pid = os.getpid()
    first = host.proc_start(pid)
    assert first is not None
    for _ in range(20):
        assert host.proc_start(pid) == first
        assert host.proc_starts([pid]) == {pid: first}
    assert abs(host.lstart_epoch(first) - (time.time() - _age(pid))) < 3  # type: ignore[operator]


def _age(pid: int) -> float:
    """Seconds since `pid` started, by `ps -o etime=` (portable)"""
    out = subprocess.run(["ps", "-o", "etime=", "-p", str(pid)], capture_output=True,
                         text=True, env={"LC_ALL": "C", "PATH": os.environ["PATH"]}).stdout
    secs = 0.0
    days, _, rest = out.strip().rpartition("-")
    for part in rest.split(":"):
        secs = secs * 60 + float(part)
    return secs + (float(days) * 86400 if days else 0.0)


def test_a_dead_cli_s_orphan_is_killed_only_if_it_started_after_the_turn(tmp_path):
    pid = _orphan(tmp_path)
    try:
        tree = {pid: host.proc_start(pid) or ""}
        # a turn recorded as starting later than the process: not the turn's
        assert host.kill_tree(tree, cli_pid=999999, cli_alive=False,
                              turn_start=_lstart(time.time() + 3600)) == []
        assert not _gone(pid)
        # no readable turn start: nothing
        assert host.kill_tree(tree, cli_pid=999999, cli_alive=False, turn_start="x") == []
        assert host.kill_tree(tree, cli_pid=999999, cli_alive=False,
                              turn_start=_lstart(time.time() - 3600)) == [pid]
        wait_for(lambda: _gone(pid), timeout=5)
    finally:
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGKILL)


def test_a_dead_cli_s_entry_that_is_no_orphan_is_spared(tmp_path):
    """A live process of the same user named in the record, whose parent is not init (here
    the test's own child): never killed, whatever the record says"""
    other = subprocess.Popen(["sleep", "30"], start_new_session=True)
    try:
        tree = {other.pid: host.proc_start(other.pid) or ""}
        assert host.kill_tree(tree, cli_pid=999999, cli_alive=False,
                              turn_start=_lstart(time.time() - 3600)) == []
        assert other.poll() is None
    finally:
        other.kill()
        other.wait()


def test_a_live_cli_s_tree_is_killed_only_among_its_descendants(tmp_path):
    cli = subprocess.Popen(["/bin/sh", "-c", "sleep 30 & wait"], start_new_session=True)
    stranger = subprocess.Popen(["sleep", "30"], start_new_session=True)
    try:
        wait_for(lambda: host.descendants(cli.pid), timeout=5)
        [kid] = host.descendants(cli.pid)
        tree = {p: host.proc_start(p) or "" for p in (kid, stranger.pid)}
        killed = host.kill_tree(tree, cli_pid=cli.pid, cli_alive=True,
                                turn_start=_lstart(time.time() - 3600))
        assert killed == [kid]
        assert stranger.poll() is None
    finally:
        for p in (cli, stranger):
            p.kill()
            p.wait()


def test_the_caller_and_its_ancestors_are_never_killed():
    me, parent = os.getpid(), os.getppid()
    tree = {p: host.proc_start(p) or "" for p in (me, parent)}
    for alive in (True, False):
        assert host.kill_tree(tree, cli_pid=parent, cli_alive=alive,
                              turn_start=_lstart(0)) == []
    assert {me, parent} <= host.protected()


def test_a_recorded_group_is_never_signalled(tmp_path):
    """The record names a dead CLI and, as its group, a live group of the user's: nothing in
    that group is signalled (single pids from the snapshot only)"""
    d = tmp_path / "h"
    d.mkdir()
    leader = subprocess.Popen(["sleep", "30"], start_new_session=True)
    try:
        host.write_json(d / "state.json", {"child": {
            "pid": 999999, "start": _lstart(time.time() - 3600), "pgid": leader.pid,
            "tree": []}})
        assert not host.kill_child(d, "codex", ("m",), wait=1)
        assert leader.poll() is None
    finally:
        leader.kill()
        leader.wait()


def test_a_record_whose_cli_runs_on_unverified_is_untouched(tmp_path):
    """The recorded CLI pid is the same process but not this session's CLI (no marker): its
    recorded tree is left alone, even an orphan in it"""
    d = tmp_path / "h"
    d.mkdir()
    pid = _orphan(tmp_path)
    cli = subprocess.Popen(["sleep", "30"], start_new_session=True)
    try:
        host.write_json(d / "state.json", {"child": {
            "pid": cli.pid, "start": host.proc_start(cli.pid), "pgid": cli.pid,
            "tree": [[pid, host.proc_start(pid)]]}})
        assert not host.kill_child(d, "codex", ("m",), wait=1)
        assert not _gone(pid) and cli.poll() is None
    finally:
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGKILL)
        cli.kill()
        cli.wait()


def test_the_stop_log_does_not_say_nothing_was_killed_when_the_group_kill_killed(
        tmp_path, monkeypatch):
    """N7 (e2e): the turn's tree was already gone (the CLI exited on SIGTERM) and the group
    kill took the tool commands; the log said "nothing of the turn's tree killed" anyway"""
    h = host.Host(tmp_path)
    h.tree, h.groups, h.child_start = {4242: "start"}, {4243: "start"}, "cli-start"
    monkeypatch.setattr(host, "kill_tree", lambda *_a, **_k: [])
    monkeypatch.setattr(host, "kill_groups", lambda *_a, **_k: [4243])
    h._kill_turn()  # noqa: SLF001
    h.log.close()
    log = (tmp_path / "host.log").read_text()
    assert "killed the turn's process groups [4243]" in log
    assert "nothing of the turn's tree killed" not in log
