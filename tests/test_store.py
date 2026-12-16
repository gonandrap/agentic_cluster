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
              " released_at paused_at cleaned_at updated_at vendor role_models role_efforts"
              " role_subclusters validation_contract experiment_id base_sha",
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
    "experiments": "exp_id project repo default_branch title brief base_sha state winner_arm"
                   " spec_hash created_at released_at decided_at updated_at",
    "experiment_arms": "exp_id arm_name arm_order order_id description profile_json"
                       " harness_spec_json diff_stat_json created_at",
    "experiment_judgements": "judgement_id exp_id session_id judge_vendor judge_model"
                             " judge_effort seed label_map_json state winner_arm ranking_json"
                             " scores_json raw_json error created_at completed_at",
}
SPEC_PKS = {"orders": ["order_id"], "prs": ["order_id", "number"],
            "touched_paths": ["task_id", "path"], "commands": ["command_id"], "events": ["id"],
            "experiments": ["exp_id"], "experiment_arms": ["exp_id", "arm_name"],
            "experiment_judgements": ["judgement_id"]}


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
    assert "(experiment_id)" in idx["orders_experiment"]
    assert "(project, state, created_at)" in idx["experiments_project_state"]
    assert "(exp_id, created_at)" in idx["experiment_judgements_exp"]
    assert "(state, created_at)" in idx["commands_state"]
    assert "(order_id, id)" in idx["events_order"]
    assert "(type, id)" in idx["events_type"]
    unique = {(t, r["name"]) for t in ("orders", "sessions", "experiment_arms")
              for r in conn.execute(f"PRAGMA index_list({t})") if r["unique"]}
    assert any(t == "orders" for t, _ in unique) and any(t == "sessions" for t, _ in unique)
    assert any(t == "experiment_arms" for t, _ in unique)
    events_sql = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'events'").fetchone()[0]
    assert "AUTOINCREMENT" in events_sql


def test_schema_version_and_wal(conn):
    assert schema.version(conn) == schema.SCHEMA_VERSION == 5
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000


def test_migrate_is_idempotent_and_refuses_newer(conn):
    assert schema.migrate(conn) == 5
    assert db.connect().execute("SELECT COUNT(*) FROM meta").fetchone()[0] == 1
    conn.execute("UPDATE meta SET value = '6' WHERE key = 'schema_version'")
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
    assert schema.version(again) == schema.SCHEMA_VERSION == 5
    assert schema.migrate(again) == 5  # nothing missing: a read only
    # older code returns early on version 1 and checks only tables and columns: unaffected
    assert _tables(again) == set(SPEC_COLUMNS)


def _v3_store(path):
    c = sqlite3.connect(path)
    for statement in (*schema.V1, *schema.V2, *schema.V3):
        c.execute(statement)
    c.execute("INSERT INTO meta (key, value) VALUES ('schema_version', '3')")
    c.execute("INSERT INTO orders (order_id, cluster_id, args_hash, project, repo, kind, title,"
              " brief, ci_timeout_min, default_branch, state, created_at, updated_at)"
              " VALUES ('o-v3', 'k-0000000a', 'h', 'p', 'a/b', 'work', 't', 'b', 45, 'main',"
              " 'running', 1, 1)")
    c.commit()
    c.close()


def _shape(c: sqlite3.Connection) -> dict[str, list[tuple]]:
    tables = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type = 'table'"
                                      " AND name NOT LIKE 'sqlite_%' ORDER BY name")]
    return {t: [tuple(r) for r in c.execute(f"PRAGMA table_info({t})")] for t in tables}


def test_v3_store_migrates_to_v4_in_place_matching_fresh_schema(cluster_home, tmp_path):
    path = home.db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    _v3_store(path)
    migrated = db.connect()
    assert schema.version(migrated) == schema.SCHEMA_VERSION == 5
    row = migrated.execute(
        "SELECT role_subclusters, validation_contract, experiment_id, base_sha"
        " FROM orders WHERE order_id = 'o-v3'"
    ).fetchone()
    assert tuple(row) == (None, None, None, None)
    assert _shape(migrated) == _shape(db.connect(tmp_path / "fresh.db"))
    assert schema.migrate(migrated) == 5


def _v4_store(path):
    c = sqlite3.connect(path)
    for statement in (*schema.V1, *schema.V2, *schema.V3, *schema.V4):
        c.execute(statement)
    c.execute("INSERT INTO meta (key, value) VALUES ('schema_version', '4')")
    c.execute("INSERT INTO orders (order_id, cluster_id, args_hash, project, repo, kind, title,"
              " brief, ci_timeout_min, default_branch, state, created_at, updated_at)"
              " VALUES ('o-v4', 'k-0000000b', 'h', 'p', 'a/b', 'work', 't', 'b', 45, 'main',"
              " 'running', 1, 1)")
    c.execute("INSERT INTO orders (order_id, cluster_id, args_hash, project, repo, kind, title,"
              " brief, ci_timeout_min, default_branch, state, created_at, updated_at)"
              " VALUES ('o-v4-held', 'k-0000000c', 'h2', 'p', 'a/b', 'work', 't2', 'b', 45, 'main',"
              " 'held', 2, 2)")
    c.commit()
    c.close()


def test_v4_store_migrates_to_v5_in_place_matching_fresh_schema(cluster_home, tmp_path):
    path = home.db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    _v4_store(path)
    migrated = db.connect()
    assert schema.version(migrated) == schema.SCHEMA_VERSION == 5
    row = migrated.execute(
        "SELECT experiment_id, base_sha FROM orders WHERE order_id = 'o-v4'"
    ).fetchone()
    assert tuple(row) == (None, None)
    assert {"experiments", "experiment_arms", "experiment_judgements"} <= _tables(migrated)
    idx_names = {r[0] for r in migrated.execute(
        "SELECT name FROM sqlite_master WHERE type = 'index'")}
    assert {"orders_experiment", "experiments_project_state",
            "experiment_judgements_exp"} <= idx_names
    assert _shape(migrated) == _shape(db.connect(tmp_path / "fresh.db"))
    assert schema.migrate(migrated) == 5


def test_status_reads_unmigrated_v4_store_readonly(cluster_home):
    from cluster import status
    from cluster.ui import store

    path = home.db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    _v4_store(path)
    ro = store.open_readonly(path)
    assert ro is not None
    try:
        assert schema.version(ro) == 4
        assert status.has_table(ro, "experiments") is False
        out = status.status(ro)
        assert out["ok"] is True
        proj = out["projects"]["p"]
        assert proj["held"] == ["o-v4-held"]
        by_id = {c["order_id"]: c for c in proj["clusters"]}
        assert set(by_id) == {"o-v4", "o-v4-held"}
        for c in by_id.values():
            assert "experiment_id" not in c
            assert "base_sha" not in c
    finally:
        ro.close()


def test_push_args_v5_fields_hash_validation_persistence_and_status(conn):
    from cluster import idempotency, orders, status
    from cluster.errors import VerbError

    sha = "0123456789abcdef" * 2 + "01234567"
    plain = orders.normalise(order_id="o-plain", project="p", repo="acme/app",
                             default_branch="main", title="t", brief="b", ci_checks=["ci"])
    assert "experiment_id" not in plain.hashed()
    assert "base_sha" not in plain.hashed()

    with_exp = orders.normalise(order_id="o-exp", project="p", repo="acme/app",
                                default_branch="main", title="t", brief="b", ci_checks=["ci"],
                                experiment_id="exp-12345678", base_sha=sha)
    assert with_exp.hashed()["experiment_id"] == "exp-12345678"
    assert with_exp.hashed()["base_sha"] == sha
    assert with_exp.digest() == idempotency.args_hash(with_exp.hashed())
    assert orders.push(conn, with_exp)["ok"] is True

    row = conn.execute(
        "SELECT experiment_id, base_sha FROM orders WHERE order_id = 'o-exp'"
    ).fetchone()
    assert tuple(row) == ("exp-12345678", sha)

    assert status.has_table(conn, "experiments") is True
    st = status.status(conn, order_id="o-exp")
    [c] = st["projects"]["p"]["clusters"]
    assert c["experiment_id"] == "exp-12345678"
    assert c["base_sha"] == sha

    for bad_sha in ("", "abc", "A" * 40, "g" * 40, sha + "0", sha + "\n"):
        bad = orders.PushArgs(order_id="o-bad-sha", project="p", repo="acme/app",
                              default_branch="main", title="t", brief="b", ci_checks=["ci"],
                              base_sha=bad_sha)
        with pytest.raises(VerbError) as exc:
            orders.push(conn, bad)
        assert exc.value.error == "bad_args"
        assert exc.value.fields["detail"] == "base_sha must be a 40-character lowercase hex SHA"

    for bad_exp in ("", "   ", " exp-12345678 "):
        bad = orders.PushArgs(order_id="o-bad-exp", project="p", repo="acme/app",
                              default_branch="main", title="t", brief="b", ci_checks=["ci"],
                              experiment_id=bad_exp)
        with pytest.raises(VerbError) as exc:
            orders.push(conn, bad)
        assert exc.value.error == "bad_args"

    bad_norm = orders.normalise(order_id="o-bad-exp-norm", project="p", repo="acme/app",
                                default_branch="main", title="t", brief="b", ci_checks=["ci"],
                                experiment_id="   ")
    with pytest.raises(VerbError) as exc:
        orders.push(conn, bad_norm)
    assert exc.value.error == "bad_args"


def test_legacy_push_args_hash_preserved_across_v4_fields(conn):
    from cluster import idempotency, orders

    legacy = {
        "order_id": "o-1", "project": "p", "repo": "acme/app", "default_branch": "main",
        "title": "t", "brief": "b", "kind": "work", "pr": None, "depends_on": [],
        "model": None, "effort": None, "ci_checks": ["ci"], "test_cmd": None,
        "ci_timeout_min": 45, "bundle": None,
    }
    plain = orders.normalise(order_id="o-1", project="p", repo="acme/app",
                             default_branch="main", title="t", brief="b", ci_checks=["ci"])
    with_default = orders.normalise(order_id="o-1", project="p", repo="acme/app",
                                    default_branch="main", title="t", brief="b", ci_checks=["ci"],
                                    validation_contract="outer_owns_review")
    assert plain.digest() == idempotency.args_hash(legacy)
    assert with_default.digest() == plain.digest()
    assert "role_subclusters" not in plain.hashed()
    assert "validation_contract" not in plain.hashed()
    with_sub = orders.normalise(order_id="o-1", project="p", repo="acme/app",
                                default_branch="main", title="t", brief="b", ci_checks=["ci"],
                                role_subclusters={"worker": True})
    assert with_sub.digest() == idempotency.args_hash(
        {**legacy, "role_subclusters": {"worker": True}})
    assert orders.push(conn, plain)["ok"] is True
    assert orders.push(conn, with_default)["duplicate"] is True
