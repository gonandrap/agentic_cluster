"""Tests for holder process tracking, `holders.py` discovery & graceful stop, and
`schema_too_new` marker recording."""

import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from cluster import build, holders, procs, schema
from cluster.vendors import agy, codex, holder

FAKE_HOLDER_CODE = """\
import fcntl
import json
import os
import signal
import sys
import time
from pathlib import Path

d = Path(sys.argv[1])
mode = sys.argv[2]  # graceful | ignore_stop | ignore_term
home = Path(sys.argv[3]) if len(sys.argv) > 3 and sys.argv[3] else None
kind = sys.argv[4] if len(sys.argv) > 4 and sys.argv[4] else ""

d.mkdir(parents=True, exist_ok=True)
fd = os.open(d / "lock", os.O_RDWR | os.O_CREAT, 0o600)
fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

stopping = False


def on_term(*_a):
    global stopping
    if mode != "ignore_term":
        stopping = True


signal.signal(signal.SIGTERM, on_term)

state = {
    "pid": os.getpid(),
    "status": "idle",
    "version": "0.1.0",
    "commit": "1" * 40,
    "ready_at": time.time(),
}
(d / "state.json").write_text(json.dumps(state))

proc_path = None
if home is not None and kind:
    run = home / "run"
    run.mkdir(parents=True, exist_ok=True)
    proc_path = run / f"{kind}-{os.getpid()}.json"
    proc_path.write_text(json.dumps({
        "kind": kind,
        "pid": os.getpid(),
        "version": "0.1.0",
        "commit": "1" * 40,
        "started_at": time.time(),
        "start_ticks": None,
        "session_dir": str(d),
        "schema_version": 5,
    }))

try:
    deadline = time.monotonic() + 30.0
    while time.monotonic() < deadline:
        if stopping:
            break
        if mode == "graceful" and (d / "stop").exists():
            break
        time.sleep(0.02)
finally:
    state["status"] = "stopped"
    (d / "state.json").write_text(json.dumps(state))
    (d / "stop").unlink(missing_ok=True)
    if proc_path is not None:
        proc_path.unlink(missing_ok=True)
    os.close(fd)
"""


def _spawn_fake_holder(tmp_path: Path, session_dir: Path, *, mode: str = "graceful",
                       home: Path | None = None, kind: str = "") -> subprocess.Popen[str]:
    script = tmp_path / "fake_holder_proc.py"
    if not script.exists():
        script.write_text(FAKE_HOLDER_CODE)
    p = subprocess.Popen(
        [sys.executable, str(script), str(session_dir), mode,
         str(home) if home is not None else "", kind],
        text=True,
    )
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if holder.alive(session_dir) and (session_dir / "state.json").is_file():
            return p
        time.sleep(0.02)
    p.kill()
    p.wait(timeout=5)
    raise AssertionError(f"fake holder did not become ready at {session_dir}")


# -- procs extensions and schema_too_new marker


def test_procs_supports_concurrent_holders_and_optional_metadata(cluster_home, monkeypatch):
    assert "agy-holder" in procs.KINDS and "codex-holder" in procs.KINDS
    live_pids = {101, 102, 201}
    monkeypatch.setattr(procs, "alive", lambda pid, _started=None: pid in live_pids)

    # Dead record of the same kind should be cleaned up; live records preserved
    dead_path = procs.record("agy-holder", cluster_home, pid=999, version=("0.1.0", "a" * 40))
    p1 = procs.record("agy-holder", cluster_home, pid=101, version=("0.1.0", "a" * 40),
                      session_dir="/ch/agy/k-1/s-1", schema_version=4, binary="/bin/cluster")
    p2 = procs.record("agy-holder", cluster_home, pid=102, version=("0.1.0", "b" * 40),
                      session_dir="/ch/agy/k-1/s-2", schema_version=5)
    p3 = procs.record("codex-holder", cluster_home, pid=201, version=("0.1.0", "b" * 40),
                      session_dir="/ch/codex/k-1/s-3", schema_version=5)

    assert not dead_path.exists()
    assert p1.exists() and p2.exists() and p3.exists()

    listed = procs.listed(cluster_home)
    by_pid = {r["pid"]: r for r in listed}
    assert set(by_pid) == {101, 102, 201}
    assert by_pid[101]["session_dir"] == "/ch/agy/k-1/s-1"
    assert by_pid[101]["schema_version"] == 4
    assert by_pid[101]["binary"] == "/bin/cluster"
    assert by_pid[102]["session_dir"] == "/ch/agy/k-1/s-2"
    assert by_pid[201]["kind"] == "codex-holder"


def test_schema_too_new_marker_lifecycle_and_not_listed_as_proc(cluster_home, monkeypatch):
    monkeypatch.setattr(procs, "alive", lambda pid, _started=None: True)
    procs.record("supervisor", cluster_home, pid=os.getpid(), version=("0.1.0", "a" * 40))

    assert procs.schema_too_new_record(cluster_home) is None
    path1 = procs.record_schema_too_new(
        cluster_home, store_schema=6, code_schema=5, detail="first hit"
    )
    assert path1 == procs.run_dir(cluster_home) / procs.SCHEMA_TOO_NEW_FILE
    rec1 = procs.schema_too_new_record(cluster_home)
    assert rec1 is not None
    assert rec1["count"] == 1
    assert rec1["store_schema"] == 6 and rec1["code_schema"] == 5
    assert rec1["pid"] == os.getpid()
    assert rec1["kind"] == "supervisor"  # inferred from proc record
    assert rec1["detail"] == "first hit"

    time.sleep(0.01)
    procs.record_schema_too_new(
        cluster_home, store_schema=6, code_schema=5, detail="second hit"
    )
    rec2 = procs.schema_too_new_record(cluster_home)
    assert rec2 is not None
    assert rec2["count"] == 2
    assert rec2["first_ts"] == rec1["first_ts"]
    assert rec2["last_ts"] >= rec1["last_ts"]
    assert rec2["detail"] == "second hit"

    # Marker file must NEVER appear in procs.listed()
    listed = procs.listed(cluster_home, live_only=False)
    assert [r["kind"] for r in listed] == ["supervisor"]

    procs.clear_schema_too_new(cluster_home)
    assert procs.schema_too_new_record(cluster_home) is None
    procs.clear_schema_too_new(cluster_home)  # idempotent, never raises


def test_schema_migrate_records_marker_for_file_db_and_skips_memory(cluster_home):
    # File-backed store with schema newer than SCHEMA_VERSION
    cluster_home.mkdir(parents=True, exist_ok=True)
    db_file = cluster_home / "cluster.db"
    conn = sqlite3.connect(db_file)
    try:
        conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute("INSERT INTO meta (key, value) VALUES ('schema_version', ?)",
                     (str(schema.SCHEMA_VERSION + 2),))
        conn.commit()
        with pytest.raises(schema.SchemaTooNew):
            schema.migrate(conn)
        rec = procs.schema_too_new_record(cluster_home)
        assert rec is not None
        assert rec["count"] == 1
        assert rec["store_schema"] == schema.SCHEMA_VERSION + 2
        assert rec["code_schema"] == schema.SCHEMA_VERSION
        with pytest.raises(schema.SchemaTooNew):
            schema.migrate(conn)
        rec2 = procs.schema_too_new_record(cluster_home)
        assert rec2 is not None and rec2["count"] == 2
    finally:
        conn.close()

    # In-memory DB raises SchemaTooNew without touching any marker
    procs.clear_schema_too_new(cluster_home)
    mem = sqlite3.connect(":memory:")
    try:
        mem.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
        mem.execute("INSERT INTO meta (key, value) VALUES ('schema_version', ?)",
                    (str(schema.SCHEMA_VERSION + 1),))
        with pytest.raises(schema.SchemaTooNew):
            schema.migrate(mem)
        assert procs.schema_too_new_record(cluster_home) is None
    finally:
        mem.close()


# -- holders.list_live_holders and holders.stop_home_holders


def test_list_live_holders_combines_and_deduplicates_sources(cluster_home, tmp_path):
    agy_d = agy.session_dir(cluster_home, "k-00001111", "s-agy00001")
    codex_d = codex.session_dir(cluster_home, "k-00001111", "s-cdx00001")
    legacy_d = cluster_home / "agy" / "sessions" / "s-legacy01"
    # Dead session dir and selftest dir must be ignored
    dead_d = agy.session_dir(cluster_home, "k-00001111", "s-dead0001")
    dead_d.mkdir(parents=True)
    (dead_d / "lock").write_text("")
    (cluster_home / "agy" / "selftest").mkdir(parents=True)

    p_agy = _spawn_fake_holder(tmp_path, agy_d, home=cluster_home, kind="agy-holder")
    p_codex = _spawn_fake_holder(tmp_path, codex_d, home=cluster_home, kind="codex-holder")
    p_legacy = _spawn_fake_holder(tmp_path, legacy_d)  # no proc record
    (legacy_d / "holder.log").write_text("err: SchemaTooNew: store schema 9 > 5\n")

    try:
        found = holders.list_live_holders(cluster_home)
        assert len(found) == 3, found
        by_pid = {h["pid"]: h for h in found}
        assert set(by_pid) == {p_agy.pid, p_codex.pid, p_legacy.pid}
        assert by_pid[p_agy.pid]["kind"] == "agy-holder"
        assert by_pid[p_agy.pid]["has_proc_record"] is True
        assert by_pid[p_codex.pid]["kind"] == "codex-holder"
        assert by_pid[p_codex.pid]["has_proc_record"] is True
        assert by_pid[p_legacy.pid]["kind"] == "agy-holder"
        assert by_pid[p_legacy.pid]["has_proc_record"] is False
        assert by_pid[p_legacy.pid]["schema_too_new"] is not None
        assert "SchemaTooNew" in by_pid[p_legacy.pid]["schema_too_new"]

        # A holder.log whose mtime predates the current holder's started_at is ignored
        old_ts = (by_pid[p_agy.pid]["started_at"] or time.time()) - 600
        (agy_d / "holder.log").write_text("old: SchemaTooNew: store schema 6 > 5\n")
        os.utime(agy_d / "holder.log", (old_ts, old_ts))
        found2 = {h["pid"]: h for h in holders.list_live_holders(cluster_home)}
        assert found2[p_agy.pid]["schema_too_new"] is None
    finally:
        for p in (p_agy, p_codex, p_legacy):
            p.kill()
            p.wait(timeout=5)


def test_stop_home_holders_graceful_and_escalation(cluster_home, tmp_path):
    agy_d = agy.session_dir(cluster_home, "k-00002222", "s-grace001")
    codex_d = codex.session_dir(cluster_home, "k-00002222", "s-term0001")
    stubborn_d = agy.session_dir(cluster_home, "k-00002222", "s-kill0001")

    p_grace = _spawn_fake_holder(tmp_path, agy_d, mode="graceful",
                                 home=cluster_home, kind="agy-holder")
    p_term = _spawn_fake_holder(tmp_path, codex_d, mode="ignore_stop",
                                home=cluster_home, kind="codex-holder")
    p_kill = _spawn_fake_holder(tmp_path, stubborn_d, mode="ignore_term",
                                home=cluster_home, kind="agy-holder")
    try:
        res = holders.stop_home_holders(cluster_home, wait=0.4)
        assert res["remaining"] == [], res
        by_pid = {h["pid"]: h for h in res["stopped"]}
        assert set(by_pid) == {p_grace.pid, p_term.pid, p_kill.pid}
        assert by_pid[p_grace.pid]["method"] == "graceful"
        assert by_pid[p_term.pid]["method"] == "sigterm"
        assert by_pid[p_kill.pid]["method"] == "sigkill"

        for p in (p_grace, p_term, p_kill):
            p.wait(timeout=5)
        assert not agy.alive(agy_d)
        assert not holder.alive(codex_d)
        assert not agy.alive(stubborn_d)
        assert holder.read_json(agy_d / "state.json")["status"] == "stopped"
        assert holder.read_json(codex_d / "state.json")["status"] == "stopped"
        assert holders.list_live_holders(cluster_home) == []
    finally:
        for p in (p_grace, p_term, p_kill):
            if p.poll() is None:
                p.kill()
            p.wait(timeout=5)


def test_stop_home_holders_stops_proc_only_holder_and_never_signals_self(
        cluster_home, monkeypatch):
    sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        procs.record("agy-holder", cluster_home, pid=sleeper.pid, version=("0.1.0", "a" * 40))
        res = holders.stop_home_holders(cluster_home, wait=1.0)
        assert res["remaining"] == [], res
        assert [h["pid"] for h in res["stopped"]] == [sleeper.pid]
        sleeper.wait(timeout=5)
        assert procs.listed(cluster_home) == []
    finally:
        if sleeper.poll() is None:
            sleeper.kill()
        sleeper.wait(timeout=5)

    # Guard: never signal os.getpid() or pid <= 1
    signalled: list[int] = []
    real_kill = os.kill

    def spy_kill(pid: int, sig: int) -> None:
        if sig != 0:
            signalled.append(pid)
        real_kill(pid, sig)

    monkeypatch.setattr(os, "kill", spy_kill)
    procs.record("agy-holder", cluster_home, pid=os.getpid(), version=("0.1.0", "a" * 40))
    try:
        res_self = holders.stop_home_holders(cluster_home, wait=0.1)
        assert os.getpid() not in signalled
        assert res_self["stopped"] == [] and len(res_self["remaining"]) == 1
        assert "unsafe pid" in res_self["remaining"][0]["reason"]
    finally:
        for p in procs.listed(cluster_home, live_only=False):
            procs.forget(Path(p["path"]))


# -- real agy_holder and codex_holder proc tracking & graceful stop


def test_real_agy_holder_tracks_proc_state_and_stops_cleanly(cluster_home, fake_agy):
    from test_agy_holder import Run

    r = Run(cluster_home, fake_agy)
    r.start()
    try:
        r.end_turn()
        ver, commit = build.installed()
        state: dict[str, Any] = r.state
        assert state["version"] == ver
        assert state["commit"] == commit

        live = holders.list_live_holders(cluster_home)
        assert len(live) == 1, live
        assert live[0]["kind"] == "agy-holder"
        assert live[0]["has_proc_record"] is True
        assert live[0]["pid"] == state["pid"]
        assert live[0]["schema_version"] == schema.SCHEMA_VERSION
        assert os.path.realpath(live[0]["session_dir"]) == os.path.realpath(str(r.d))

        res = holders.stop_home_holders(cluster_home, wait=15.0)
        assert res["remaining"] == [], res
        assert len(res["stopped"]) == 1 and res["stopped"][0]["method"] == "graceful"
        assert not agy.alive(r.d)
        assert r.state["status"] == "stopped"
        assert holders.list_live_holders(cluster_home) == []
        assert procs.listed(cluster_home) == []
    finally:
        agy.stop_holder(r.d, 5.0)


def test_real_codex_holder_tracks_proc_state_and_stops_cleanly(cluster_home, fake_codex):
    from test_codex_holder import Run

    r = Run(cluster_home, fake_codex)
    r.start()
    try:
        r.end_turn()
        ver, commit = build.installed()
        state: dict[str, Any] = r.state
        assert state["version"] == ver
        assert state["commit"] == commit

        live = holders.list_live_holders(cluster_home)
        assert len(live) == 1, live
        assert live[0]["kind"] == "codex-holder"
        assert live[0]["has_proc_record"] is True
        assert live[0]["pid"] == state["pid"]
        assert live[0]["schema_version"] == schema.SCHEMA_VERSION
        assert os.path.realpath(live[0]["session_dir"]) == os.path.realpath(str(r.d))

        res = holders.stop_home_holders(cluster_home, wait=15.0)
        assert res["remaining"] == [], res
        assert len(res["stopped"]) == 1 and res["stopped"][0]["method"] == "graceful"
        assert not holder.alive(r.d)
        assert r.state["status"] == "stopped"
        assert holders.list_live_holders(cluster_home) == []
        assert procs.listed(cluster_home) == []
    finally:
        holder.stop_holder(r.d, 5.0)
