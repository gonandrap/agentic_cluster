"""`cluster doctor`: a read-only look at the home (schema, indexes, version, loop ticks)"""

import hashlib
import json
import os
import sqlite3
import time
from pathlib import Path

from cluster import db, doctor, events, harness, home, schema
from cluster import queuestate as qs
from cluster.cli import main


def _digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_doctor_without_a_store_creates_none(cli, cluster_home):
    code, out = cli("doctor")
    assert code == 0, out
    assert out["home"] == str(cluster_home) and out["db_exists"] is False
    assert out["schema_version"] is None and out["schema_expected"] == schema.SCHEMA_VERSION
    assert out["indexes"]["missing"] is None
    assert out["supervisor"] == {"last_tick": None, "age_s": None}
    assert out["client_loop"]["loop"] == "never_run"
    assert any("no store" in p for p in out["problems"])
    assert not (cluster_home / "cluster.db").exists()  # never created


def test_doctor_on_a_store(cli, conn, cluster_home):
    now = time.time()
    with db.write(conn):
        qs.put(conn, "as_of", now - 12)
    (cluster_home / "client").mkdir(parents=True, exist_ok=True)
    (cluster_home / "client" / "state.json").write_text(json.dumps({"last_tick": now - 3}))
    code, out = cli("doctor")
    assert code == 0, out
    assert out["db_exists"] is True and out["schema_version"] == schema.SCHEMA_VERSION
    idx = out["indexes"]
    assert {"events_order", "events_type", "commands_order_verb"} <= set(idx["expected"])
    assert idx["missing"] == []
    assert out["supervisor"]["last_tick"] == now - 12 and 11 <= out["supervisor"]["age_s"] < 60
    assert out["client_loop"]["loop"] == "running" and out["client_loop"]["age_s"] < 60
    assert out["problems"] == [] and out["version"]


def test_doctor_reports_a_missing_index_and_writes_nothing(cli, conn, cluster_home, capsys):
    with db.write(conn):
        conn.execute("DROP INDEX commands_order_verb")
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    path = cluster_home / "cluster.db"
    before = _digest(path)
    code, out = cli("doctor")
    assert code == 0, out
    assert out["indexes"]["missing"] == ["commands_order_verb"]
    assert any("commands_order_verb" in p for p in out["problems"])
    assert "the supervisor never ticked on this home" in out["problems"]
    # read-only: the index is not put back, the store's bytes are unchanged
    have = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
    assert "commands_order_verb" not in have
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    assert _digest(path) == before
    capsys.readouterr()
    assert main(["doctor"]) == 0
    text = capsys.readouterr().out
    assert "schema" in text and "missing: commands_order_verb" in text
    assert "supervisor  last tick never" in text


def test_doctor_reports_a_corrupt_store_and_never_crashes(cli, cluster_home):
    cluster_home.mkdir(parents=True, exist_ok=True)
    (cluster_home / "cluster.db").write_bytes(b"not a database at all" * 100)
    code, out = cli("doctor")
    assert code == 0 and out["ok"] is True, out
    assert out["schema_version"] is None
    assert any(p.startswith("store unreadable") for p in out["problems"]), out["problems"]


def test_doctor_reports_a_bad_as_of(cli, conn):
    with db.write(conn):
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('as_of', 'soon')")
    code, out = cli("doctor")
    assert code == 0, out
    assert out["supervisor"] == {"last_tick": None, "age_s": None}
    assert any("as_of is not a time" in p for p in out["problems"])


def test_doctor_reports_a_locked_store(cli, conn, monkeypatch):
    def locked(c):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(doctor.schema, "version", locked)
    code, out = cli("doctor")
    assert code == 0, out
    assert "store unreadable: OperationalError: database is locked" in out["problems"]


def test_doctor_without_a_home_and_with_unreadable_client_state(cli, cluster_home,
                                                                 monkeypatch):
    code, out = cli("doctor")
    assert code == 0 and any("no cluster home" in p for p in out["problems"]), out

    def boom(now=None):
        raise PermissionError("state.json")

    monkeypatch.setattr(doctor.whyheld, "client_loop", boom)
    code, out = cli("doctor")
    assert code == 0, out
    assert out["client_loop"]["loop"] is None
    assert any("client loop state unreadable" in p for p in out["problems"])


def test_doctor_takes_no_other_argument(cli):
    code, out = cli("doctor", "--fix")
    assert (code, out["error"]) == (2, "bad_args")


def test_expected_indexes_cover_the_schema():
    names = doctor.expected_indexes()
    assert "orders_project_state" in names and "commands_order_verb" in names
    assert names == sorted(set(names))


def test_doctor_flags_stale_supervisor_ui_holders_and_legacy_holder(
        cluster_home, conn, monkeypatch):
    import fcntl
    import subprocess
    import sys

    from cluster import procs
    from cluster.vendors import agy

    old_commit = "a" * 40
    new_commit = "b" * 40
    now = time.time()
    with db.write(conn):
        qs.put(conn, "as_of", now - 5)
    monkeypatch.setattr(doctor, "installed", lambda: ("0.2.0", new_commit))
    monkeypatch.setattr(procs, "alive", lambda pid, _started=None: True)

    procs.record("supervisor", cluster_home, pid=1001, version=("0.1.0", old_commit),
                 schema_version=schema.SCHEMA_VERSION)
    procs.record("ui", cluster_home, pid=1002, version=("0.1.0", old_commit))
    procs.record("agy-holder", cluster_home, pid=1003, version=("0.1.0", old_commit),
                 session_dir=str(cluster_home / "agy" / "k-1" / "s-1"),
                 schema_version=schema.SCHEMA_VERSION)
    procs.record("codex-holder", cluster_home, pid=1004, version=("0.1.0", old_commit),
                 session_dir=str(cluster_home / "codex" / "k-1" / "s-2"),
                 schema_version=schema.SCHEMA_VERSION)
    # One fresh holder that must NOT be flagged stale
    procs.record("agy-holder", cluster_home, pid=1005, version=("0.2.0", new_commit),
                 session_dir=str(cluster_home / "agy" / "k-1" / "s-3"),
                 schema_version=schema.SCHEMA_VERSION)

    # Legacy live holder: holds flock on lock, no proc record, no version/commit in state.json
    legacy_dir = agy.session_dir(cluster_home, "k-00001111", "s-legacy01")
    legacy_dir.mkdir(parents=True)
    locker = subprocess.Popen(
        [sys.executable, "-c",
         "import fcntl, json, os, sys, time; from pathlib import Path; "
         "d = Path(sys.argv[1]); fd = os.open(d / 'lock', os.O_RDWR | os.O_CREAT, 0o600); "
         "fcntl.flock(fd, fcntl.LOCK_EX); "
         "(d / 'state.json').write_text(json.dumps({'pid': os.getpid(), 'status': 'idle'})); "
         "time.sleep(30)", str(legacy_dir)],
    )
    try:
        deadline = time.monotonic() + 5.0
        while not agy.alive(legacy_dir) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert agy.alive(legacy_dir)
        # Ensure we didn't accidentally import fcntl unused
        assert hasattr(fcntl, "LOCK_EX") and os.getpid() > 0

        out = doctor.doctor(now=now, vendors=False)
        by_pid = {p["pid"]: p for p in out["processes"]}
        assert by_pid[1001]["stale"] is True and by_pid[1001]["kind"] == "supervisor"
        assert by_pid[1002]["stale"] is True and by_pid[1002]["kind"] == "ui"
        assert by_pid[1003]["stale"] is True and by_pid[1003]["kind"] == "agy-holder"
        assert by_pid[1004]["stale"] is True and by_pid[1004]["kind"] == "codex-holder"
        assert by_pid[1005]["stale"] is False
        assert by_pid[locker.pid]["stale"] is True and by_pid[locker.pid]["kind"] == "agy-holder"

        restart_lines = [p for p in out["problems"] if "restart it" in p]
        assert any("supervisor (pid 1001)" in p and old_commit[:12] in p and new_commit[:12] in p
                   for p in restart_lines)
        assert any("ui (pid 1002)" in p for p in restart_lines)
        assert any("agy-holder (pid 1003)" in p for p in restart_lines)
        assert any("codex-holder (pid 1004)" in p for p in restart_lines)
        assert any(f"agy-holder (pid {locker.pid})" in p and "unknown" in p
                   for p in restart_lines)
        assert not any("1005" in p for p in restart_lines)
    finally:
        locker.kill()
        locker.wait(timeout=5)


def test_doctor_detects_schema_too_new_marker_and_ignores_resolved_marker_readonly(
        cluster_home, conn, monkeypatch):
    from cluster import procs

    now = time.time()
    with db.write(conn):
        qs.put(conn, "as_of", now - 60)

    marker_path = procs.record_schema_too_new(
        cluster_home, store_schema=schema.SCHEMA_VERSION,
        code_schema=schema.SCHEMA_VERSION - 1, pid=4242, kind="supervisor",
        detail="store schema newer",
    )
    assert marker_path is not None and marker_path.is_file()

    out = doctor.doctor(now=now, vendors=False)
    assert out["schema_too_new"] is not None
    assert "marker" in out["schema_too_new"]["sources"]
    assert out["schema_too_new"]["marker"]["pid"] == 4242
    assert any("schema_too_new" in p and "supervisor" in p
               for p in out["problems"]), out["problems"]

    # After a newer supervisor tick, marker is resolved/ignored AND not deleted (read-only)
    with db.write(conn):
        qs.put(conn, "as_of", time.time() + 10)
    out2 = doctor.doctor(now=time.time() + 12, vendors=False)
    assert out2["schema_too_new"] is None
    assert not any("schema_too_new" in p for p in out2["problems"]), out2["problems"]
    assert marker_path.is_file()  # strictly read-only


def test_doctor_detects_schema_too_new_from_stale_supervisor_schema_and_stuck_tick(
        cluster_home, conn, monkeypatch):
    from cluster import procs

    old_commit = "c" * 40
    new_commit = "d" * 40
    now = time.time()
    monkeypatch.setattr(doctor, "installed", lambda: ("0.2.0", new_commit))
    monkeypatch.setattr(procs, "alive", lambda pid, _started=None: True)

    # Case 1: recorded schema_version < store schema
    with db.write(conn):
        qs.put(conn, "as_of", now - 5)
    p = procs.record("supervisor", cluster_home, pid=2001, version=("0.1.0", old_commit),
                     schema_version=schema.SCHEMA_VERSION - 1)
    out = doctor.doctor(now=now, vendors=False)
    assert out["schema_too_new"] is not None
    assert "supervisor" in out["schema_too_new"]["sources"]
    assert any("schema_too_new" in line and "supervisor" in line and "2001" in line
               for line in out["problems"]), out["problems"]
    procs.forget(p)

    # Case 2: old supervisor without schema_version whose last_tick is stale
    with db.write(conn):
        qs.put(conn, "as_of", now - doctor.SUPERVISOR_STALE_TICK_S - 30)
    procs.record("supervisor", cluster_home, pid=2002, version=("0.1.0", old_commit))
    out2 = doctor.doctor(now=now, vendors=False)
    assert out2["schema_too_new"] is not None
    assert "supervisor" in out2["schema_too_new"]["sources"]
    assert any("schema_too_new" in line and "supervisor" in line and "2002" in line
               for line in out2["problems"]), out2["problems"]


def test_doctor_detects_schema_too_new_from_live_holder_log(cluster_home, conn):
    import subprocess
    import sys

    from cluster.vendors import agy

    now = time.time()
    with db.write(conn):
        qs.put(conn, "as_of", now - 2)
    d = agy.session_dir(cluster_home, "k-00002222", "s-logerr01")
    d.mkdir(parents=True)
    (d / "holder.log").write_text(
        "starting holder\n"
        "hook PostToolUse: SchemaTooNew: store schema 6 is newer than this cluster (5)\n"
    )
    locker = subprocess.Popen(
        [sys.executable, "-c",
         "import fcntl, json, os, sys, time; from pathlib import Path; "
         "d = Path(sys.argv[1]); fd = os.open(d / 'lock', os.O_RDWR | os.O_CREAT, 0o600); "
         "fcntl.flock(fd, fcntl.LOCK_EX); "
         "(d / 'state.json').write_text(json.dumps({'pid': os.getpid(), 'status': 'idle'})); "
         "time.sleep(30)", str(d)],
    )
    try:
        deadline = time.monotonic() + 5.0
        while not agy.alive(d) and time.monotonic() < deadline:
            time.sleep(0.02)
        out = doctor.doctor(now=now, vendors=False)
        assert out["schema_too_new"] is not None
        assert "holder_log" in out["schema_too_new"]["sources"]
        assert len(out["schema_too_new"]["holders"]) == 1
        assert any("schema_too_new" in p and "agy-holder" in p and str(locker.pid) in p
                   for p in out["problems"]), out["problems"]
    finally:
        locker.kill()
        locker.wait(timeout=5)


def test_doctor_handles_corrupt_schema_too_new_marker_without_crashing(cluster_home, conn):
    from cluster import procs

    now = time.time()
    with db.write(conn):
        qs.put(conn, "as_of", now - 2)
    run = procs.run_dir(cluster_home)
    run.mkdir(parents=True, exist_ok=True)
    (run / procs.SCHEMA_TOO_NEW_FILE).write_text("{corrupt json")
    out = doctor.doctor(now=now, vendors=False)
    assert out["ok"] is True
    assert out["schema_too_new"] is None


def test_doctor_ignores_prior_holder_log_schema_too_new_after_upgrade_and_restart(
        cluster_home, conn, monkeypatch):
    import subprocess
    import sys

    from cluster import procs
    from cluster.vendors import agy

    new_commit = "e" * 40
    now = time.time()
    with db.write(conn):
        qs.put(conn, "as_of", now - 2)
    monkeypatch.setattr(doctor, "installed", lambda: ("0.2.0", new_commit))

    d = agy.session_dir(cluster_home, "k-00003333", "s-restarted")
    d.mkdir(parents=True)
    log = d / "holder.log"
    log.write_text(
        "hook PostToolUse: SchemaTooNew: store schema 6 is newer than this cluster (5)\n"
    )
    # Give the prior log an mtime predating the restarted holder
    old_ts = now - 600
    os.utime(log, (old_ts, old_ts))

    locker = subprocess.Popen(
        [sys.executable, "-c",
         "import fcntl, json, os, sys, time; from pathlib import Path; "
         "d = Path(sys.argv[1]); fd = os.open(d / 'lock', os.O_RDWR | os.O_CREAT, 0o600); "
         "fcntl.flock(fd, fcntl.LOCK_EX); "
         "(d / 'state.json').write_text(json.dumps({"
         "'pid': os.getpid(), 'status': 'idle', 'version': '0.2.0', "
         f"'commit': {new_commit!r}, 'ready_at': time.time()"
         "})); time.sleep(30)", str(d)],
    )
    try:
        deadline = time.monotonic() + 5.0
        while not agy.alive(d) and time.monotonic() < deadline:
            time.sleep(0.02)
        procs.record("agy-holder", cluster_home, pid=locker.pid, version=("0.2.0", new_commit),
                     session_dir=str(d), schema_version=schema.SCHEMA_VERSION)

        # Case 1: holder.log mtime < started_at -> ignored
        out = doctor.doctor(now=time.time(), vendors=False)
        assert out["schema_too_new"] is None
        assert not any("schema_too_new" in p for p in out["problems"]), out["problems"]

        # Case 2: healthy upgraded holder appends a benign line to holder.log (bumping mtime
        # past started_at while the old SchemaTooNew line remains in the tail) -> still ignored
        with open(log, "a") as fh:
            fh.write("healthy restarted holder message\n")
        out2 = doctor.doctor(now=time.time(), vendors=False)
        assert out2["schema_too_new"] is None
        assert not any("schema_too_new" in p for p in out2["problems"]), out2["problems"]
    finally:
        locker.kill()
        locker.wait(timeout=5)


def test_doctor_reports_unreadable_holders_only_once(cluster_home, conn, monkeypatch):
    from cluster import holders

    now = time.time()
    with db.write(conn):
        qs.put(conn, "as_of", now - 2)
    calls = 0

    def boom(_root=None):
        nonlocal calls
        calls += 1
        raise PermissionError("holders denied")

    monkeypatch.setattr(holders, "list_live_holders", boom)
    out = doctor.doctor(now=now, vendors=False)
    assert calls == 1
    matches = [p for p in out["problems"] if "holder processes unreadable" in p]
    assert len(matches) == 1, out["problems"]


def _seed_healthy_ticks(conn: sqlite3.Connection, cluster_home: Path) -> None:
    now = time.time()
    with db.write(conn):
        qs.put(conn, "as_of", now - 5)
    (cluster_home / "client").mkdir(parents=True, exist_ok=True)
    (cluster_home / "client" / "state.json").write_text(json.dumps({"last_tick": now - 2}))


def _add_order(conn: sqlite3.Connection, order_id: str, repo: str,
               state: str = "running") -> None:
    now = time.time()
    with db.write(conn):
        conn.execute(
            "INSERT INTO orders (order_id, cluster_id, args_hash, project, repo, kind, title,"
            " brief, ci_timeout_min, default_branch, state, created_at, updated_at)"
            " VALUES (?, ?, 'h', 'p', ?, 'work', 't', 'b', 45, 'main', ?, ?, ?)",
            (order_id, f"k-{order_id}", repo, state, now, now))


def _install_gh(tmp_path: Path, monkeypatch, body: str) -> Path:
    bin_dir = tmp_path / "doctor-gh-bin"
    bin_dir.mkdir(exist_ok=True)
    exe = bin_dir / "gh"
    exe.write_text("#!/bin/sh\n" + body + "\n")
    exe.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    return exe


def test_doctor_reports_inaccessible_open_order_repo_and_gh_user(
        cli, conn, cluster_home, tmp_path, monkeypatch):
    _seed_healthy_ticks(conn, cluster_home)
    _add_order(conn, "o-priv", "acme/private-repo", state="running")
    monkeypatch.setenv("GH_REPO", "should-be-cleared/repo")
    monkeypatch.setenv("CLUSTER_SESSION", "s-should-be-scrubbed")
    env_log = tmp_path / "gh-env.log"
    _install_gh(tmp_path, monkeypatch, f"""
printf '%s|%s|%s|%s\\n' "${{GH_PROMPT_DISABLED:-}}" "${{NO_COLOR:-}}" \\
  "${{GH_REPO:-}}" "${{CLUSTER_SESSION:-}}" >> '{env_log}'
if [ "$1" = "repo" ] && [ "$2" = "view" ]; then
  echo "GraphQL: Could not resolve to a Repository with the name '$3'." >&2
  exit 1
fi
if [ "$1" = "api" ] && [ "$2" = "user" ]; then
  echo '{{"login": "wrong-account"}}'
  exit 0
fi
exit 2
""")
    code, out = cli("doctor")
    assert code == 0 and out["ok"] is True, out
    assert out["gh_repos"] == [{
        "repo": "acme/private-repo",
        "ok": False,
        "user": "wrong-account",
        "error": "GraphQL: Could not resolve to a Repository with the name 'acme/private-repo'.",
    }]
    repo_problems = [p for p in out["problems"]
                     if "acme/private-repo" in p and "wrong-account" in p]
    assert len(repo_problems) == 1, out["problems"]
    assert "acme/private-repo" in doctor.render(out) and "wrong-account" in doctor.render(out)
    # supervisor env semantics: GH_PROMPT_DISABLED=1, NO_COLOR=1, GH_REPO/CLUSTER_* removed
    assert env_log.read_text().splitlines() == ["1|1||", "1|1||"]


def test_doctor_passes_when_gh_can_access_open_order_repo(
        cli, conn, cluster_home, tmp_path, monkeypatch):
    _seed_healthy_ticks(conn, cluster_home)
    _add_order(conn, "o-1", "acme/visible-repo", state="running")
    _add_order(conn, "o-2", "acme/visible-repo", state="finishing")
    calls = tmp_path / "gh-calls.log"
    _install_gh(tmp_path, monkeypatch, f"""
echo "$*" >> '{calls}'
if [ "$1" = "repo" ] && [ "$2" = "view" ] && [ "$3" = "acme/visible-repo" ]; then
  echo '{{"nameWithOwner": "acme/visible-repo"}}'
  exit 0
fi
exit 9
""")
    code, out = cli("doctor")
    assert code == 0, out
    assert out["gh_repos"] == [{
        "repo": "acme/visible-repo",
        "ok": True,
        "user": None,
        "error": None,
    }]
    assert out["problems"] == []
    # distinct repos checked once; gh api user not called on pass
    assert len(calls.read_text().splitlines()) == 1


def test_doctor_handles_gh_api_user_failure_clearly(
        cli, conn, cluster_home, tmp_path, monkeypatch):
    _seed_healthy_ticks(conn, cluster_home)
    _add_order(conn, "o-priv", "acme/private-repo", state="running")
    _install_gh(tmp_path, monkeypatch, """
if [ "$1" = "repo" ] && [ "$2" = "view" ]; then
  echo "GraphQL: Could not resolve to a Repository with the name '$3'." >&2
  exit 1
fi
if [ "$1" = "api" ] && [ "$2" = "user" ]; then
  echo "You are not logged into any GitHub hosts." >&2
  exit 4
fi
exit 2
""")
    code, out = cli("doctor")
    assert code == 0 and out["ok"] is True, out
    assert len(out["gh_repos"]) == 1
    entry = out["gh_repos"][0]
    assert entry["repo"] == "acme/private-repo" and entry["ok"] is False
    assert entry["user"] is None
    assert "not logged into" in entry["user_error"]
    assert any("acme/private-repo" in p and "gh user unknown" in p and "not logged into" in p
               for p in out["problems"]), out["problems"]


def test_doctor_ignores_terminal_orders_for_repo_checks(
        cli, conn, cluster_home, tmp_path, monkeypatch):
    _seed_healthy_ticks(conn, cluster_home)
    _add_order(conn, "o-m", "acme/merged-repo", state="merged")
    _add_order(conn, "o-c", "acme/cancelled-repo", state="cancelled")
    _add_order(conn, "o-f", "acme/failed-repo", state="failed")
    ran = tmp_path / "gh-ran"
    _install_gh(tmp_path, monkeypatch, f"touch '{ran}'\nexit 1")
    code, out = cli("doctor")
    assert code == 0, out
    assert out["gh_repos"] == []
    assert out["problems"] == []
    assert not ran.exists()


def test_doctor_deduplicates_gh_repo_resolution_queue_errors_and_ignores_unrelated(
        cli, conn, cluster_home, tmp_path, monkeypatch):
    _seed_healthy_ticks(conn, cluster_home)
    _add_order(conn, "o-open", "acme/private-repo", state="running")
    _add_order(conn, "o-done", "acme/done-repo", state="merged")
    _install_gh(tmp_path, monkeypatch, """
if [ "$1" = "repo" ] && [ "$2" = "view" ]; then
  echo '{"nameWithOwner": "'"$3"'"}'
  exit 0
fi
exit 0
""")
    with db.write(conn):
        for ts in (100.0, 200.0, 300.0):
            events.append_for_order(
                conn, "queue_error", "o-open", ts=ts, stage="gh",
                error="gh pr view exited 1: GraphQL: Could not resolve to a Repository with"
                      " the name 'acme/private-repo'.")
        # unrelated error message at stage gh
        events.append_for_order(
            conn, "queue_error", "o-open", ts=310.0, stage="gh",
            error="gh pr view exited 1: HTTP 502: bad gateway")
        # matching message at non-gh stage
        events.append_for_order(
            conn, "queue_error", "o-open", ts=320.0, stage="git",
            error="Could not resolve to a Repository")
        # matching event on a terminal order
        events.append_for_order(
            conn, "queue_error", "o-done", ts=330.0, stage="gh",
            error="GraphQL: Could not resolve to a Repository with the name 'acme/done-repo'.")

    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    path = cluster_home / "cluster.db"
    before = _digest(path)

    code, out = cli("doctor")
    assert code == 0 and out["ok"] is True, out
    assert out["gh_repo_errors"] == [{
        "order_id": "o-open",
        "repo": "acme/private-repo",
        "count": 3,
        "last_ts": 300.0,
        "error": "gh pr view exited 1: GraphQL: Could not resolve to a Repository with"
                 " the name 'acme/private-repo'.",
    }]
    err_problems = [p for p in out["problems"] if "Could not resolve to a Repository" in p]
    assert len(err_problems) == 1, out["problems"]
    assert "o-open" in err_problems[0] and "acme/private-repo" in err_problems[0]
    assert not any("502" in p or "o-done" in p for p in out["problems"])

    # strictly read-only
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    assert _digest(path) == before


def test_doctor_reports_a_git_too_old_for_the_inert_reads(monkeypatch):
    """A git before 2.31 ignores the overrides that keep a session's tree inert: every Bash
    call of a session would pause its order (`git_too_old`); doctor names it"""
    monkeypatch.setattr(harness, "git_version", lambda path, git="git": ((2, 30),
                                                                        "git version 2.30.2"))
    out = doctor.doctor(vendors=False)
    assert out["git"] == {"version": "git version 2.30.2", "minimum": "2.31", "ok": False}
    assert any("2.31" in p and "git_too_old" in p for p in out["problems"])
    assert "git         git version 2.30.2" in doctor.render(out)
    monkeypatch.setattr(harness, "git_version", lambda path, git="git": ((2, 54),
                                                                        "git version 2.54.0"))
    out = doctor.doctor(vendors=False)
    assert out["git"]["ok"] and not any("git_too_old" in p for p in out["problems"])


def test_doctor_runs_no_git_a_session_could_plant(tmp_path, monkeypatch):
    """The `git` doctor asks for its version comes from where no session writes: a planted
    one first on PATH (a temporary root, the cluster home) never runs"""
    marker = tmp_path / "ran"
    planted = home.cluster_home() / "bin"  # a place a session can write
    planted.mkdir(parents=True)
    (planted / "git").write_text(f"#!/bin/sh\ntouch {marker}\necho git version 9.99.0\n")
    (planted / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"bin:{planted}:{os.environ['PATH']}")
    monkeypatch.chdir(tmp_path)
    out = doctor.doctor(vendors=False)
    assert not marker.exists()
    assert out["git"]["ok"] and "9.99" not in out["git"]["version"]
    monkeypatch.setenv("PATH", f"{planted}")
    out = doctor.doctor(vendors=False)
    assert not marker.exists()
    assert not out["git"]["ok"] and any("no git on PATH" in p for p in out["problems"])
