"""R6: stopping a Codex turn as the real CLI needs it. SIGTERM to `codex exec` orphans its tool
command; the host snapshots the CLI's process tree, interrupts it with SIGINT, then SIGKILLs
what is left of the tree. A tree a dead host left behind is killed from its record (the
orphans carry no marker). Also R3: the host directory is outside the cluster home. Portable:
`ps` only, no `/proc`, no `/home`"""

import os
import signal
import subprocess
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
        wait_for(lambda: _marked(mark) and (state(row).get("child") or {}).get("tree"))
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
    tree = state(row)["child"]["tree"]
    assert any(pid in _marked(mark) for pid, _ in tree)
    sessions.stop(conn, row["session_id"])
    wait_for(lambda: not _marked(mark), timeout=15)
    wait_for(lambda: all(host.proc_start(p) is None for p, _ in tree), timeout=15)
    log = (hdir(row) / "host.log").read_text()
    assert "stopped mid-turn" in log


def test_a_tree_a_dead_host_left_is_killed_from_its_record(conn, made,  # noqa: F811
                                                           fake_codex):
    """The host is SIGKILLed, then the CLI is SIGTERMed: its tool command runs on as an
    orphan with no marker; the next resume kills it from the recorded tree"""
    mark = _sleeper(fake_codex)
    row = _running(conn, fake_codex, mark)
    st = state(row)
    tree = st["child"]["tree"]
    os.kill(st["pid"], signal.SIGKILL)
    os.kill(st["child"]["pid"], signal.SIGTERM)
    wait_for(lambda: not host.running(hdir(row)) and host.proc_start(st["child"]["pid"]) is None)
    assert _marked(mark)  # the orphan runs on
    fake_codex.queue(text="back")
    sessions.resume(conn, row["session_id"], "again")
    wait_for(lambda: not _marked(mark), timeout=15)
    wait_for(lambda: all(host.proc_start(p) is None for p, _ in tree), timeout=15)
    idle_after(conn, row, 2)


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
