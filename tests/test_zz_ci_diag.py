"""TEMPORARY CI diagnostic (to be removed): the agy stop of `sleep N & wait` on Linux"""

import os
import signal
import subprocess
import time

import pytest
from test_agy_verify import _bin, made  # noqa: F401
from test_host import hdir, state, wait_for

from cluster import host, sessions


def _ps() -> str:
    return subprocess.run(["ps", "-A", "-o", "pid=,ppid=,pgid=,sid=,stat=,lstart=,command="],
                          capture_output=True, text=True,
                          env={"LC_ALL": "C", "PATH": os.environ["PATH"]}).stdout


def _mine(mark: str) -> str:
    return "\n".join(x for x in _ps().splitlines()
                     if mark in x or "fakes/agy" in x or "host run" in x)


@pytest.mark.parametrize("n", range(3))
def test_zz_diag_agy_stop(conn, made, fake_agy, tmp_path, n):  # noqa: F811
    """As test_agy_verify's `_stop_leaves_none`: no pause before the stop"""
    mark = f"319{n}"
    fake_agy.queue(tools=[{"name": "run_command",
                           "args": {"CommandLine": f"sleep {mark} & wait"}}])
    row = sessions.spawn(conn, "o-1", "lead", prompt="go",
                         cluster_bin=_bin(tmp_path / "bin" / "cluster"))
    log = []
    try:
        wait_for(lambda: f"sleep {mark}" in _ps())
        log.append("FIRST SEEN\n" + _mine(mark))
        log.append(f"START NOW {host.proc_start(os.getpid())} /proc-path {host._procfs()}")
        wait_for(lambda: state(row).get("status") == "busy" and state(row).get("child"))
        log.append("BEFORE STOP\n" + _mine(mark))
        t = time.monotonic()
        sessions.stop(conn, row["session_id"], wait=20)
        log.append(f"STOP took {time.monotonic() - t:.2f}s")
        log.append("AFTER STOP\n" + _mine(mark))
        deadline = time.monotonic() + 10
        while f"sleep {mark}" in _ps() and time.monotonic() < deadline:
            time.sleep(0.2)
        left = _mine(mark)
        log.append("AFTER WAIT\n" + left)
        d = hdir(row)
        for name in ("host.log", "turn.err"):
            p = d / name
            log.append(f"--- {name}\n" + (p.read_text() if p.exists() else "(none)"))
    finally:
        for line in _ps().splitlines():
            if f"sleep {mark}" in line and "ps -A" not in line:
                os.kill(int(line.split()[0]), signal.SIGKILL)
    assert f"sleep {mark}" not in left, "DIAG\n" + "\n".join(log)
