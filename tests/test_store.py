"""The store: location, frozen schema (design 3.1), write discipline (design 2)"""

import sqlite3

import pytest

from cluster import db, events, home, schema

#: Design 3.1's schema table, column for column
SPEC_COLUMNS = {
    "meta": "key value",
    "orders": "order_id cluster_id args_hash project repo kind pr title brief depends_on"
              " ci_checks test_cmd ci_timeout_min model effort bundle default_branch state"
              " reason lead_respawns main_pr main_pr_head synced_main_sha created_at"
              " released_at paused_at cleaned_at updated_at vendor role_models role_efforts",
    "tasks": "task_id order_id kind title brief state reason branch asked_from pr delivered_at"
             " created_at updated_at",
    "edges": "edge_id project kind from_type from_id to_type to_id paths state reason created_at",
    "sessions": "session_id name claude_session_id short_id order_id task_id role"
                " parent_session_id cwd settings_path transcript_path state start_context"
                " last_wake_calls last_wake_reads usage last_turn_at bundle model effort"
                " respawns last_hook_at transcript_offset events_after events_after_at"
                " waiting_since stopped_at stalled_at created_at vendor",
    "questions": "question_id order_id asker_session_id owner level text state deadline"
                 " claimed_by claimed_at answer answered_by answered_at answer_delivered_at"
                 " created_at",
    "messages": "id order_id to_session_id sender body created_at delivered_at via",
    "prs": "order_id number task_id base head_sha verified_sha ci_state ci_deadline"
           " review_state reviewer_session_id state url test_state review_notes merge_sha"
           " queued_at created_at updated_at",
    "touched_paths": "task_id path session_id",
    "verb_calls": "tool_use_id claude_session_id session_id command created_at consumed_at",
    "commands": "command_id verb issuer order_id mode args args_hash state result error"
                " created_at applied_at",
    "trust": "path order_id",
    "events": "id ts type project order_id cluster_id payload",
}
SPEC_PKS = {"orders": ["order_id"], "prs": ["order_id", "number"],
            "touched_paths": ["task_id", "path"], "commands": ["command_id"], "events": ["id"]}


def _tables(conn: sqlite3.Connection) -> set[str]:
    return {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")}


def test_store_lives_in_cluster_home(cluster_home, conn):
    assert home.db_path() == cluster_home / "cluster.db"
    assert (cluster_home / "cluster.db").exists()


def test_default_home_is_dot_cluster(monkeypatch, tmp_path):
    monkeypatch.delenv("CLUSTER_HOME")
    monkeypatch.setenv("HOME", str(tmp_path))
    assert home.cluster_home() == tmp_path / ".cluster"


def test_schema_is_exactly_the_spec(conn):
    assert _tables(conn) == set(SPEC_COLUMNS)
    for table, cols in SPEC_COLUMNS.items():
        info = conn.execute(f"PRAGMA table_info({table})").fetchall()
        assert [r["name"] for r in info] == cols.split(), table
        pk = [r["name"] for r in sorted(info, key=lambda r: r["pk"]) if r["pk"]]
        assert pk == SPEC_PKS.get(table, [cols.split()[0]]), table


def test_spec_indexes_and_uniques(conn):
    idx = {r[0]: r[1] for r in conn.execute(
        "SELECT name, sql FROM sqlite_master WHERE type = 'index' AND sql IS NOT NULL")}
    assert "(project, state, created_at)" in idx["orders_project_state"]
    assert "(state, created_at)" in idx["commands_state"]
    assert "(order_id, id)" in idx["events_order"]
    assert "(type, id)" in idx["events_type"]
    unique = {(t, r["name"]) for t in ("orders", "sessions")
              for r in conn.execute(f"PRAGMA index_list({t})") if r["unique"]}
    assert any(t == "orders" for t, _ in unique) and any(t == "sessions" for t, _ in unique)
    events_sql = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'events'").fetchone()[0]
    assert "AUTOINCREMENT" in events_sql


def test_schema_version_and_wal(conn):
    assert schema.version(conn) == schema.SCHEMA_VERSION == 3
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000


def test_migrate_is_idempotent_and_refuses_newer(conn):
    assert schema.migrate(conn) == 3
    assert db.connect().execute("SELECT COUNT(*) FROM meta").fetchone()[0] == 1
    conn.execute("UPDATE meta SET value = '4' WHERE key = 'schema_version'")
    with pytest.raises(schema.SchemaTooNew):
        db.connect()


def test_write_rolls_back_state_and_event_together(conn):
    with pytest.raises(RuntimeError, match="boom"), db.write(conn):
        events.append(conn, "learning", session_id="s-1", text="x")
        raise RuntimeError("boom")
    assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0


def test_events_only_inside_a_write(conn):
    with pytest.raises(RuntimeError, match="inside db.write"):
        events.append(conn, "learning", session_id="s-1", text="x")
    with pytest.raises(ValueError, match="unknown event type"), db.write(conn):
        events.append(conn, "nonsense")


def test_additive_index_on_open_keeps_version_1_both_ways(conn, cluster_home):
    """The review lookup's index: created on open, version kept at 1; a store without it (one
    made before it) gets it on the next open, and one with it still passes the v1 shape"""
    plan = " ".join(r[3] for r in conn.execute(
        "EXPLAIN QUERY PLAN SELECT args FROM commands WHERE verb = 'review' AND order_id = ?"
        " AND state = 'applied'", ("o-1",)))
    assert "commands_order_verb" in plan
    conn.execute("DROP INDEX commands_order_verb")  # a store from before the index
    again = db.connect()
    names = {r[0] for r in again.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
    assert "commands_order_verb" in names
    assert schema.version(again) == schema.SCHEMA_VERSION == 3
    assert schema.migrate(again) == 3  # nothing missing: a read only
    # older code returns early on version 1 and checks only tables and columns: unaffected
    assert _tables(again) == set(SPEC_COLUMNS)
