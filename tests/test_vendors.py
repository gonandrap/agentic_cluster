"""Vendors, phase 1 (docs/vendors.md): the `vendor` option end to end, schema 2, the registry,
the Claude adapter behind the interface, and teardown of a row whose vendor is not available"""

import json
import sqlite3
from pathlib import Path

import pytest
import rows

from cluster import db, doctor, harness, idempotency, layout, orders, schema, sessions, vendors
from cluster import supervisor as sv
from cluster.thin_client import orderfile
from cluster.ui import snapshot
from cluster.vendors import claude


def push(cli, order_id="o-1", *extra):
    return cli("push", "--order-id", order_id, "--project", "p", "--repo", "acme/app",
               "--default-branch", "main", "--title", f"title {order_id}", "--brief", "do it",
               "--ci-check", "ci", *extra)


def rejected(conn):
    return [json.loads(r["payload"])["reason"] for r in conn.execute(
        "SELECT payload FROM events WHERE type = 'rejected' ORDER BY id")]


# -- the registry and the Claude adapter


@pytest.fixture
def unavailable(monkeypatch):
    """Codex known but not registered: an install whose code has no adapter for a vendor the
    store names (every known vendor is registered now)"""
    monkeypatch.setattr(vendors, "REGISTERED", {k: v for k, v in vendors.REGISTERED.items()
                                                if k != "codex"})


def test_registry_runs_every_known_vendor():
    from cluster.vendors import agy, codex_vendor

    assert vendors.KNOWN == ("claude", "codex", "agy")
    assert vendors.names() == ("claude", "codex", "agy")
    assert vendors.get(None) is vendors.get("") is vendors.get("claude") is claude.VENDOR
    assert vendors.get("agy") is agy.VENDOR and vendors.get("codex") is codex_vendor.VENDOR
    with pytest.raises(vendors.UnknownVendor) as e:
        vendors.get("aider")
    assert e.value.fields["detail"] == "vendor must be one of claude, codex, agy"


def test_a_known_vendor_without_an_adapter_is_not_available(unavailable):
    for name in ("codex",):
        with pytest.raises(vendors.UnknownVendor) as e:
            vendors.get(name)
        assert e.value.error == "unknown_vendor" and "not available yet" in e.value.fields[
            "detail"]
        assert vendors.for_teardown({"vendor": name}) is None


def test_the_interface_holds_only_what_the_core_calls():
    members = {n for n in vars(vendors.Vendor) if not n.startswith("_")}
    assert members == {"name", "cli", "efforts", "check_model", "available", "version",
                       "compose", "trust", "untrust", "ensure_trusted", "start", "resume",
                       "settings_carried", "stop", "remove", "roster", "classify",
                       "doctor", "role_model", "background_wait", "live_resume",
                       "reports_per_call_usage", "explicit_cache_write",
                       "supports_subcluster", "subagent_cost_mode",
                       "reporting_capabilities", "normalize_usage",
                       "facts", "pending_pauses", "pause_taken", "verification",
                       "version_status"}
    assert vendors.Vendor.supports_subcluster is False
    assert vendors.Vendor.subagent_cost_mode == "separate_jsonl"
    assert (vendors.get("claude").supports_subcluster,
            vendors.get("claude").subagent_cost_mode) == (True, "separate_jsonl")
    assert (vendors.get("agy").supports_subcluster,
            vendors.get("agy").subagent_cost_mode) == (True, "folded_in_parent")
    assert vendors.get("claude").verification({}, start=False, subcluster=True) == ("passed", None)
    for name in vendors.names():
        v = vendors.get(name)
        assert v.reports_per_call_usage == vendors.per_call_usage(name)
        assert v.subagent_cost_mode == vendors.subagent_cost_mode(name)
    assert vendors.subagent_cost_mode(None) == "separate_jsonl"
    assert vendors.subagent_cost_mode("") == "separate_jsonl"
    assert vendors.subagent_cost_mode("codex") == "thread_stream"


def test_claude_adapter_is_todays_behaviour(tmp_path):
    v = vendors.get("claude")
    assert (v.name, v.cli, v.efforts) == ("claude", "claude", harness.EFFORTS)
    assert v.check_model("claude-opus-5[1m]") and not v.check_model("x; rm -rf /")
    bundle = harness.load_default()
    ctx = harness.SessionContext(role="worker", session_id="s-1", cluster_home="/c", home="/h",
                                 branch="work/k-1/t-1", settings_path="/c/s.json")
    assert v.compose(bundle, "worker", ctx) == harness.compose(bundle, "worker", ctx)
    assert not v.available({"PATH": str(tmp_path)})
    assert v.version({"PATH": str(tmp_path)}) is None
    for text, rc, code in [("", 127, "cli_missing"), ("usage limit reached", 1, "usage_limit"),
                           ("Please run /login", 1, "auth_failed"), ("boom", 1, "start_failed")]:
        err = v.classify(text, rc)
        assert isinstance(err, sessions.StartFailed) and err.code == code


# -- the order file


def _order(tmp_path, **extra):
    raw = {"kind": "work_order", "project": "p", "repo": "a/b", "default_branch": "main",
           "title": "t", "brief": "b", "ci_checks": ["ci"], **extra}
    return orderfile.parse(raw, tmp_path)


def test_order_file_vendor_key_becomes_the_push_flag(tmp_path):
    order = _order(tmp_path, vendor="claude")
    assert order.vendor == "claude"
    assert ("vendor", "claude") in order.push_options(tmp_path / "brief.md")
    plain = _order(tmp_path)
    assert plain.vendor is None and ("vendor", None) in plain.push_options(tmp_path / "b.md")
    with pytest.raises(orderfile.OrderFileError, match="vendor must be"):
        _order(tmp_path, vendor=3)


def test_example_order_mentions_vendor_and_still_parses():
    path = Path(__file__).parent.parent / "examples" / "orders" / "work_order.toml"
    assert "# vendor = " in path.read_text()
    assert orderfile.load(path).vendor is None


# -- push


def test_push_records_the_vendor_default_claude(cli, conn):
    assert push(cli, "o-1")[0] == 0
    assert push(cli, "o-2", "--vendor", "claude")[0] == 0
    got = dict(conn.execute("SELECT order_id, vendor FROM orders").fetchall())
    assert got == {"o-1": "claude", "o-2": "claude"}


def test_push_refuses_an_unknown_or_unavailable_vendor(cli, conn, unavailable):
    for name in ("aider", "codex"):
        code, out = push(cli, f"o-{name}", "--vendor", name)
        assert (code, out["error"]) == (1, "unknown_vendor"), out
        assert "claude" in out["detail"]
    code, out = push(cli, "o-blank", "--vendor", " ")
    assert (code, out["error"]) == (2, "bad_args")
    assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0
    assert rejected(conn) == ["unknown_vendor"] * 2 + ["bad_args"]
    code, again = push(cli, "o-codex", "--vendor", "codex")  # stored: the retry replays it
    assert (code, again["error"], again["duplicate"]) == (1, "unknown_vendor", True)


def test_push_refuses_an_effort_the_vendor_does_not_take(cli, conn):
    code, out = push(cli, "o-1", "--effort", "turbo")
    assert (code, out["error"]) == (1, "bad_effort") and "claude" in out["detail"]
    assert push(cli, "o-2", "--effort", "max")[0] == 0
    assert rejected(conn) == ["bad_effort"]


def test_one_effort_rule_and_message_for_push_task_new_and_spawn(cli, conn):
    """Review of #64: one helper, one message, wherever an effort is checked"""
    from cluster import lead_verbs, status
    from cluster.errors import VerbError
    from cluster.identity import Caller

    want = vendors.effort_refusal(vendors.get("claude"), "turbo")
    assert want == f"claude takes effort {', '.join(vendors.get('claude').efforts)}"
    assert vendors.effort_refusal(vendors.get("claude"), None) is None
    assert vendors.effort_refusal(vendors.get("claude"), "max") is None
    _, out = push(cli, "o-1", "--effort", "turbo")
    assert (out["error"], out["detail"]) == ("bad_effort", want)
    rows.order(conn, "o-2", "running", cluster_id="k-0000000a")
    lead = Caller(role="lead", session_id="s-1", order_id="o-2")
    with pytest.raises(VerbError) as task:
        lead_verbs.task_new(conn, lead, title="t", brief="b", depends_on=[], model=None,
                            effort="turbo", now=1.0)
    with pytest.raises(VerbError) as spawn:
        sessions.spawn(conn, "o-2", "lead", effort="turbo")
    assert task.value.payload()["detail"] == spawn.value.payload()["detail"] == want
    assert status.DEFAULT_VENDOR == vendors.DEFAULT


def test_a_blank_or_unknown_vendor_is_refused_alike_by_client_and_cli(cli, conn, tmp_path,
                                                                     unavailable):
    """Review of #64: the same detail from the order file and from the CLI; an unknown
    vendor's refusal names it, as `UnknownVendor` does"""
    with pytest.raises(orderfile.OrderFileError) as client:
        _order(tmp_path, vendor=" ")
    _, out = push(cli, "o-1", "--vendor", " ")
    assert out["detail"] == str(client.value)
    _, out = push(cli, "o-3", "--vendor", "codex")
    assert (out["error"], out["vendor"]) == ("unknown_vendor", "codex")
    _, again = push(cli, "o-3", "--vendor", "codex")
    assert again["vendor"] == "codex" and again["duplicate"]


def test_push_hash_without_vendor_is_unchanged(cli, conn):
    """An old push replayed hashes as before: the hash of the arguments as they were before
    `vendor` existed, key for key"""
    before = {"order_id": "o-1", "project": "p", "repo": "acme/app", "default_branch": "main",
              "title": "title o-1", "brief": "do it", "kind": "work", "pr": None,
              "depends_on": [], "model": None, "effort": None, "ci_checks": ["ci"],
              "test_cmd": None, "ci_timeout_min": 45, "bundle": None}
    a = orders.normalise(order_id="o-1", project="p", repo="acme/app", default_branch="main",
                         title="title o-1", brief="do it", ci_checks=["ci"])
    assert a.vendor == "claude" and a.digest() == idempotency.args_hash(before)
    assert push(cli, "o-1")[0] == 0
    stored = conn.execute("SELECT args_hash FROM orders WHERE order_id = 'o-1'").fetchone()[0]
    assert stored == idempotency.args_hash(before)
    code, dup = push(cli, "o-1", "--vendor", "claude")  # naming the default: the same push
    assert code == 0 and dup["duplicate"] is True
    other = orders.normalise(order_id="o-1", project="p", repo="acme/app",
                             default_branch="main", title="title o-1", brief="do it",
                             ci_checks=["ci"], vendor="codex")
    assert other.digest() == idempotency.args_hash({**before, "vendor": "codex"})


# -- schema 2


def _v1_store(path):
    c = sqlite3.connect(path)
    for statement in schema.V1:
        c.execute(statement)
    c.execute("INSERT INTO meta (key, value) VALUES ('schema_version', '1')")
    c.execute("INSERT INTO orders (order_id, cluster_id, args_hash, project, repo, kind, title,"
              " brief, ci_timeout_min, default_branch, state, created_at, updated_at)"
              " VALUES ('o-old', 'k-0000000a', 'h', 'p', 'a/b', 'work', 't', 'b', 45, 'main',"
              " 'running', 1, 1)")
    c.execute("INSERT INTO sessions (session_id, name, order_id, role, state, created_at)"
              " VALUES ('s-old', 'k-0000000a-lead-lead-1', 'o-old', 'lead', 'idle', 1)")
    c.commit()
    c.close()


def _shape(c):
    tables = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type = 'table'"
                                      " AND name NOT LIKE 'sqlite_%' ORDER BY name")]
    return {t: [tuple(r) for r in c.execute(f"PRAGMA table_info({t})")] for t in tables}


def test_a_version_1_store_migrates_in_place(cluster_home, tmp_path):
    from cluster import home

    path = home.db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    _v1_store(path)
    migrated = db.connect()
    assert schema.version(migrated) == schema.SCHEMA_VERSION
    assert migrated.execute("SELECT vendor FROM orders").fetchone()[0] == "claude"
    assert migrated.execute("SELECT vendor FROM sessions").fetchone()[0] == "claude"
    assert _shape(migrated) == _shape(db.connect(tmp_path / "fresh.db"))
    assert schema.migrate(migrated) == schema.SCHEMA_VERSION  # again: nothing to do


def test_doctor_expects_every_versions_indexes_and_lists_vendors(tmp_path, unavailable):
    assert "orders_project_state" in doctor.expected_indexes()
    assert "commands_order_verb" in doctor.expected_indexes()
    lines = doctor.vendor_lines({"PATH": str(tmp_path)})
    assert [(v["name"], v["available"], v["cli"], v["found"]) for v in lines] == [
        ("claude", True, "claude", False), ("codex", False, "codex", False),
        ("agy", True, "agy", False)]
    text = doctor.render({**doctor.doctor(), "vendors": lines})
    assert "vendor      claude: claude not on PATH" in text
    assert "vendor      codex: not available yet" in text
    assert vendors.CLI["claude"] == vendors.get("claude").cli


def test_doctor_finds_every_known_cli_and_runs_only_an_available_one(tmp_path, monkeypatch,
                                                                     unavailable):
    """Review of #64: `cli`/`found` for every known vendor; `--version` only for one this
    install runs, scrubbed; a CLI not available yet is never executed"""
    ran = tmp_path / "ran"
    for name in ("claude", "codex", "agy"):
        exe = tmp_path / name
        exe.write_text(f"#!/bin/sh\necho {name} >> {ran}\nenv >> {ran}.env\n"
                       f"echo '{name} 9.9'\n")
        exe.chmod(0o755)
    lines = doctor.vendor_lines({"PATH": str(tmp_path), "CLUSTER_SESSION": "s-x"})
    got = {v["name"]: (v["found"], v["path"], v["version"]) for v in lines}
    assert got == {"claude": (True, str(tmp_path / "claude"), "claude 9.9"),
                   "codex": (True, str(tmp_path / "codex"), None),
                   "agy": (True, str(tmp_path / "agy"), None)}  # not an x.y.z version
    assert set(ran.read_text().split()) == {"claude", "agy"}  # codex is never run
    assert "CLUSTER_SESSION" not in Path(f"{ran}.env").read_text()
    assert "(codex at " in doctor.render({**doctor.doctor(vendors=False), "vendors": lines})
    assert doctor.doctor(vendors=False)["vendors"] is None


# -- sessions


def test_a_session_takes_its_orders_vendor(conn):
    rows.order(conn, "o-1", "running", cluster_id="k-0000000a")
    lead = sessions._find_or_insert(  # noqa: SLF001
        conn, orders.order_row(conn, "o-1"), "lead", None, "go", None, None, None)
    assert lead["vendor"] == "claude"


def test_a_session_of_a_vendor_not_available_is_lost_not_resumed(conn, unavailable):
    rows.order(conn, "o-1", "running", cluster_id="k-0000000a")
    rows.session(conn, "s-1", "working", role="lead", cwd=str(layout.clone_dir("k-0000000a")))
    with db.write(conn):
        conn.execute("UPDATE sessions SET vendor = 'codex', claude_session_id = 'x'")
    d = sessions.reconcile_one(conn, "s-1", [], pidless_since={}, blocked_since={})
    assert (d.action, d.reason) == ("lost", "unknown_vendor")


def _abandoned_agy(conn):
    """The review's example: an abandoned row of a vendor this install cannot run (agy then;
    codex now that agy is registered)"""
    rows.order(conn, "o-1", "running", cluster_id="k-0000000a")
    rows.session(conn, "s-1", "working", role="lead")
    with db.write(conn):
        conn.execute("UPDATE sessions SET vendor = 'codex', claude_session_id = 'x',"
                     " short_id = 'abc', respawns = ?", (sessions.ABANDONED,))


def test_reconcile_ends_an_abandoned_row_of_an_unavailable_vendor(conn, unavailable):
    """Teardown uses `vendors.for_teardown`: nothing of agy runs here, so the retry finds
    nothing to stop and the row is `lost`, instead of an error on every tick (no `claude` call
    either: the stub on PATH fails any)"""
    _abandoned_agy(conn)
    d = sessions.reconcile_one(conn, "s-1", [], pidless_since={}, blocked_since={})
    assert (d.action, d.state) == ("lost", "lost")


def test_stop_paths_never_raise_for_an_unavailable_vendor(conn, unavailable):
    _abandoned_agy(conn)
    with db.write(conn):
        conn.execute("UPDATE sessions SET respawns = 0")
    out = sv.stop_all(conn)
    assert out["remaining"] == [] and out["stopped"] == ["s-1"]
    row = sessions.stop(conn, "s-1", end=True, remove=True)
    assert row["state"] == "ended"
    gone = sv.Supervisor(sv.Config())._gone(sessions.session_row(conn, "s-1"))  # noqa: SLF001
    assert gone is True
    assert sessions.stop_sessions(conn, "o-1") == []


# -- what the user sees


def test_status_report_and_snapshot_show_the_vendor(cli, conn, cluster_home):
    assert push(cli, "o-1")[0] == 0
    with db.write(conn):
        conn.execute("UPDATE orders SET state = 'running'")
    rows.session(conn, "s-1", "idle", role="lead")
    for args in ((), ("--order", "o-1")):
        code, out = cli("status", *args)
        assert code == 0
        [c] = out["projects"]["p"]["clusters"]
        assert c["vendor"] == "claude" and [s["vendor"] for s in c["sessions"]] == ["claude"]
    code, out = cli("report", "--order", "o-1")
    assert code == 0 and out["vendor"] == "claude"
    assert [s["vendor"] for s in out["sessions"]] == ["claude"]
    snap = snapshot.snapshot(conn, 0.0, cluster_home)
    [c] = snap["projects"]["p"]["clusters"]
    assert c["vendor"] == "claude" and c["sessions"][0]["vendor"] == "claude"
