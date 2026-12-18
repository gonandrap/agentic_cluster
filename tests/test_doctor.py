"""`cluster doctor`: a read-only look at the home (schema, indexes, version, loop ticks)"""

import hashlib
import json
import os
import sqlite3
import time
from pathlib import Path

from cluster import db, doctor, events, schema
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
