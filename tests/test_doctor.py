"""`cluster doctor`: a read-only look at the home (schema, indexes, version, loop ticks)"""

import hashlib
import json
import time

from cluster import db, doctor, schema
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


def test_doctor_takes_no_other_argument(cli):
    code, out = cli("doctor", "--fix")
    assert (code, out["error"]) == (2, "bad_args")


def test_expected_indexes_cover_the_schema():
    names = doctor.expected_indexes()
    assert "orders_project_state" in names and "commands_order_verb" in names
    assert names == sorted(set(names))
