"""A busy store never surfaces as a crash: bounded, jittered retry, then `busy` (exit 3)"""

import json
import os
import sqlite3
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
import rows

from cluster import db
from cluster.errors import Busy

# Wall-clock bounds (deadlines within 0.3 s) and lock holders on a timer: serial run only
pytestmark = pytest.mark.serial

HOLD = """
import sqlite3, sys, time
conn = sqlite3.connect(sys.argv[1], isolation_level=None)
conn.execute("BEGIN IMMEDIATE")
print("held", flush=True)
time.sleep(float(sys.argv[2]))
conn.commit()
"""


@contextmanager
def lock_held(path: Path, seconds: float) -> Iterator[subprocess.Popen[str]]:
    """Another process holds the write lock for `seconds`"""
    proc = subprocess.Popen([sys.executable, "-c", HOLD, str(path), str(seconds)],
                            stdout=subprocess.PIPE, text=True)
    assert proc.stdout is not None and proc.stdout.readline().strip() == "held"
    try:
        yield proc
    finally:
        proc.wait(timeout=seconds + 30)


def push_cli(order_id: str, **env: str) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-m", "cluster", "push", "--json", "--order-id", order_id,
         "--project", "p", "--repo", "a/b", "--default-branch", "main", "--title", "t",
         "--brief", "b", "--test-cmd", "true"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env={**os.environ, **env})


def test_lock_held_past_busy_timeout_but_within_deadline_others_succeed(conn, cluster_home):
    hold = db.BUSY_TIMEOUT_MS / 1000 + 1.5
    start = time.monotonic()
    with lock_held(cluster_home / "cluster.db", hold):
        procs = [push_cli(f"o-{i}") for i in range(4)]
        outs = [p.communicate(timeout=60) for p in procs]
    elapsed = time.monotonic() - start
    assert elapsed > db.BUSY_TIMEOUT_MS / 1000  # they waited out SQLite's own busy timeout
    for p, (out, err) in zip(procs, outs, strict=True):
        assert p.returncode == 0, err
        assert json.loads(out)["state"] == "held"
    assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 4


def test_lock_held_past_the_deadline_is_busy_exit_3(conn, cluster_home):
    with lock_held(cluster_home / "cluster.db", 4.0):
        proc = push_cli("o-1", CLUSTER_BUSY_DEADLINE="1")
        out, err = proc.communicate(timeout=30)
    result = json.loads(out)
    assert (proc.returncode, result["ok"], result["error"]) == (3, False, "busy"), err
    assert "Traceback" not in err
    assert 1.0 <= result["waited_s"] < 1.0 + 0.3  # the deadline bounds the whole wait


def test_short_deadline_fails_fast_in_process(conn, cluster_home):
    """The hook's case: a short `busy_deadline` also shortens SQLite's own wait"""
    fast = db.connect(busy_deadline=0.3)
    one = db.connect(busy_deadline=1.0)
    with lock_held(cluster_home / "cluster.db", 4.0):
        for c, override, deadline in ((fast, None, 0.3), (one, None, 1.0), (conn, 0.2, 0.2)):
            start = time.monotonic()
            with pytest.raises(Busy) as err, db.write(c, busy_deadline=override):
                pass
            assert deadline <= time.monotonic() - start < deadline + 0.3
            assert err.value.payload()["error"] == "busy"
        # the connection's own busy timeout is restored after a capped wait
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == db.BUSY_TIMEOUT_MS
    fast.close()
    one.close()


def _busy() -> sqlite3.OperationalError:
    return sqlite3.OperationalError("database is locked")


def test_retrying_uncontended_runs_once():
    calls = []
    assert db.retrying(lambda: calls.append(1) or "ok", 1.0, "x") == "ok"
    assert calls == [1]


def test_retrying_recovers_after_busy():
    attempts = iter([_busy(), _busy(), None])

    def step() -> str:
        exc = next(attempts)
        if exc:
            raise exc
        return "done"

    assert db.retrying(step, 5.0, "x") == "done"


def test_retrying_passes_other_errors_and_bounds_busy():
    with pytest.raises(sqlite3.OperationalError, match="no such table"):
        db.retrying(lambda: (_ for _ in ()).throw(sqlite3.OperationalError("no such table")),
                    5.0, "x")

    def always() -> None:
        raise _busy()

    start = time.monotonic()
    with pytest.raises(Busy):
        db.retrying(always, 0.2, "x")
    assert 0.2 <= time.monotonic() - start < 0.2 + 0.3


def _locked() -> sqlite3.OperationalError:
    exc = sqlite3.OperationalError("database table is locked")
    exc.sqlite_errorcode = 6  # type: ignore[attr-defined]
    return exc


def test_sqlite_locked_is_not_retried_and_is_internal(conn, cli, monkeypatch):
    calls = []

    def locked() -> None:
        calls.append(1)
        raise _locked()

    with pytest.raises(sqlite3.OperationalError, match="table is locked"):
        db.retrying(locked, 5.0, "x")
    assert calls == [1]
    with pytest.raises(sqlite3.OperationalError), db.write(conn):
        raise _locked()
    from cluster import status

    def boom(*_a, **_k):
        raise _locked()

    monkeypatch.setattr(status, "status", boom)
    code, out = cli("status")
    assert (code, out["error"]) == (4, "internal")


def test_busy_is_never_stored_as_a_command_outcome(conn):
    from cluster import idempotency

    rows.order(conn, "o-1", "running")

    def busy() -> dict:
        raise Busy(1.0, "begin: database is locked")

    with pytest.raises(Busy):
        idempotency.run(conn, command_id="c-1", verb="cancel", mode="A",
                        args={"order_id": "o-1"}, order_id="o-1", apply=busy)
    assert conn.execute("SELECT COUNT(*) FROM commands").fetchone()[0] == 0
    out = idempotency.run(conn, command_id="c-1", verb="cancel", mode="A",
                          args={"order_id": "o-1"}, order_id="o-1", apply=lambda: {})
    assert out["ok"] and out["state"] == "pending" and "duplicate" not in out


def test_event_reads_use_the_connections_deadline(cluster_home, monkeypatch):
    from cluster import events

    seen = []
    real = db.retrying

    def spy(step, deadline_s, what, conn=None):
        seen.append((what, deadline_s))
        return real(step, deadline_s, what, conn)

    c = db.connect(busy_deadline=0.7)
    monkeypatch.setattr(db, "retrying", spy)
    events.read_after(c, 0)
    assert ("events", 0.7) in seen
    c.close()


def test_busy_inside_a_body_never_escapes_raw(conn):
    with pytest.raises(Busy), db.read(conn):
        raise _busy()
    with pytest.raises(Busy), db.write(conn):
        raise _busy()
    assert not conn.in_transaction


def test_deadline_from_env(monkeypatch):
    monkeypatch.setenv(db.DEADLINE_ENV, "2.5")
    assert db.default_deadline() == 2.5
    for bad in ("x", "0", "-1"):
        monkeypatch.setenv(db.DEADLINE_ENV, bad)
        assert db.default_deadline() == db.DEFAULT_BUSY_DEADLINE_S
    monkeypatch.delenv(db.DEADLINE_ENV)
    assert db.connect().busy_deadline == db.DEFAULT_BUSY_DEADLINE_S
