"""`cluster doctor`: a read-only look at the home (schema, indexes, version, loop ticks)"""

import hashlib
import json
import sqlite3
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


def test_doctor_names_each_vendor_its_cli_and_version(cli, cluster_home, tmp_path,
                                                      monkeypatch, capsys):
    """D-e: per registered vendor, text and --json (docs/vendors.md section 2)"""
    from cluster import doctor

    bin_ = tmp_path / "vbin"
    bin_.mkdir()
    codex = bin_ / "codex"
    codex.write_text("#!/bin/sh\necho 'codex-cli 9.9.9'\n")
    codex.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_}:/usr/bin:/bin")
    code, out = cli("doctor")
    assert code == 0, out
    by = {v["name"]: v for v in out["vendors"]}
    assert by["codex"] == {"name": "codex", "enabled": True, "cli": "codex", "found": True,
                           "version": "codex-cli 9.9.9", "verified_on": None,
                           "version_mismatch": False}
    assert by["agy"]["found"] is False and by["agy"]["version"] is None
    text = doctor.render(out)
    assert "vendor      codex: codex codex-cli 9.9.9" in text
    assert "vendor      agy: agy not on PATH" in text


def test_doctor_warns_when_agy_is_not_the_version_its_assumptions_were_verified_on(
        cli, tmp_path, monkeypatch):
    """N5: agy updates itself despite `AGY_CLI_DISABLE_AUTO_UPDATE`; doctor names the version
    found against the one the ASSUMPTIONS block was verified on"""
    from cluster import doctor
    from cluster.vendors import agy

    bin_ = tmp_path / "vbin"
    bin_.mkdir()
    fake = bin_ / "agy"
    fake.write_text("#!/bin/sh\necho 0.0.1\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_}:/usr/bin:/bin")
    code, out = cli("doctor")
    assert code == 0, out
    [a] = [v for v in out["vendors"] if v["name"] == "agy"]
    assert a["verified_on"] == agy.Agy.verified_version and a["version_mismatch"] is True
    assert (f"agy 0.0.1 (WARNING: assumptions verified on {agy.Agy.verified_version}; run"
            " scripts/probes/vendor_smoke.py agy)") in doctor.render(out)
    fake.write_text(f"#!/bin/sh\necho {agy.Agy.verified_version}\n")
    code, out = cli("doctor")
    [a] = [v for v in out["vendors"] if v["name"] == "agy"]
    assert a["version_mismatch"] is False
    assert "WARNING" not in doctor.render(out)
