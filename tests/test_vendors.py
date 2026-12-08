"""Vendors, phase 1 (docs/vendors.md 6): the `vendor` option end to end, schema 2, the registry,
the Claude adapter behind the interface, and the hook's `--vendor`"""

import io
import json
import sqlite3
import sys

import pytest
import rows

from cluster import clones, db, harness, hook, idempotency, orders, schema, sessions, vendors
from cluster.thin_client import orderfile
from cluster.ui import snapshot
from cluster.vendors import claude


def push(cli, order_id="o-1", *extra, brief="do it"):
    return cli("push", "--order-id", order_id, "--project", "p", "--repo", "acme/app",
               "--default-branch", "main", "--title", f"title {order_id}", "--brief", brief,
               "--ci-check", "ci", *extra)


def events(conn, type_):
    return [json.loads(r["payload"]) for r in conn.execute(
        "SELECT payload FROM events WHERE type = ? ORDER BY id", (type_,))]


class FakeCodex(claude.Claude):
    """A stand-in for a later phase's adapter: Claude's behaviour under another name and
    effort set"""

    name = "codex"
    cli = "codex"
    efforts = ("minimal", "low", "medium", "high", "xhigh")
    canonical_hooks = False

    def __init__(self, enabled: bool = True) -> None:
        self.enabled = enabled

    def hook_payload(self, raw: str) -> str | None:
        data = json.loads(raw)
        if "event" not in data:
            return None
        return json.dumps({"hook_event_name": data["event"], "tool_name": data["tool"],
                           "tool_input": data["input"], "cwd": data.get("cwd")})

    def hook_reply(self, reply: vendors.HookReply) -> vendors.HookReply:
        if reply.code == 2:
            return vendors.HookReply(0, json.dumps({"decision": "deny",
                                                    "reason": reply.err.strip()}), "")
        return reply


@pytest.fixture
def codex(monkeypatch):
    """`codex` registered and enabled, as phase 2 will make it"""
    fake = FakeCodex()
    monkeypatch.setitem(vendors._CACHE, "codex", fake)  # noqa: SLF001
    return fake


# -- the registry


def test_registry_has_claude_codex_and_agy_enabled():
    assert vendors.names() == ("claude", "codex", "agy")
    assert vendors.get(None) is vendors.get("claude") is vendors.get("") is claude.VENDOR
    assert vendors.get("codex").name == "codex"
    for name in ("aider", "nope"):
        assert not vendors.enabled(name)
        with pytest.raises(vendors.UnknownVendor) as e:
            vendors.get(name)
        assert e.value.error == "unknown_vendor" and e.value.fields["vendor"] == name
    assert vendors.registered("aider") is None and vendors.registered("hosted") is None


def test_a_registered_adapter_is_used_only_when_enabled(monkeypatch):
    monkeypatch.setitem(vendors._CACHE, "codex", FakeCodex(enabled=False))  # noqa: SLF001
    assert vendors.registered("codex") is not None and not vendors.enabled("codex")
    with pytest.raises(vendors.UnknownVendor):
        vendors.get("codex")
    monkeypatch.setitem(vendors._CACHE, "codex", FakeCodex())  # noqa: SLF001
    assert vendors.names() == ("claude", "codex", "agy") and vendors.get("codex").name == "codex"


def test_claude_adapter_is_todays_behaviour(tmp_path):
    v = vendors.get("claude")
    assert (v.name, v.cli, v.efforts) == ("claude", "claude", harness.EFFORTS)
    assert v.background_wait and v.mid_turn_mail and v.canonical_hooks
    assert v.check_model("claude-opus-5[1m]") and not v.check_model("x; rm -rf /")
    assert v.tree_excludes() == clones.EXCLUDES == ("/.claude/agents/cluster-*.md",)
    assert v.child_programs == ("claude",)
    assert v.guarded_paths("/h/") == ("/h/.claude", "/h/.claude.json")
    assert v.hook_payload('{"x": 1}') == '{"x": 1}'
    reply = vendors.HookReply(2, "o", "e")
    assert v.hook_reply(reply) == reply
    bundle = harness.load_default()
    ctx = harness.SessionContext(role="worker", session_id="s-1", cluster_home="/c", home="/h",
                                 branch="work/k-1/t-1", settings_path="/c/s.json")
    assert v.compose(bundle, "worker", ctx) == harness.compose(bundle, "worker", ctx)
    written = v.prepare_tree(tmp_path, bundle, ["lead"])
    assert written == [tmp_path / ".claude" / "agents" / "cluster-lead.md"]
    assert not v.available({"PATH": str(tmp_path)})


def test_claude_classify_is_sessions_classify():
    v = vendors.get("claude")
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
    order = _order(tmp_path, vendor="codex")
    assert order.vendor == "codex"
    assert ("vendor", "codex") in order.push_options(tmp_path / "brief.md")
    plain = _order(tmp_path)
    assert plain.vendor is None and ("vendor", None) in plain.push_options(tmp_path / "b.md")
    with pytest.raises(orderfile.OrderFileError, match="vendor must be"):
        _order(tmp_path, vendor=3)


def test_example_order_mentions_vendor_and_still_parses():
    from pathlib import Path

    path = Path(__file__).parent.parent / "examples" / "orders" / "work_order.toml"
    assert "# vendor = " in path.read_text()
    assert orderfile.load(path).vendor is None


# -- push


def test_push_records_the_vendor_default_claude(cli, conn):
    assert push(cli, "o-1")[0] == 0
    assert push(cli, "o-2", "--vendor", "claude")[0] == 0
    got = dict(conn.execute("SELECT order_id, vendor FROM orders").fetchall())
    assert got == {"o-1": "claude", "o-2": "claude"}


def test_push_refuses_an_unknown_vendor(cli, conn):
    for name in ("aider", "nope"):
        code, out = push(cli, f"o-{name}", "--vendor", name)
        assert (code, out["error"]) == (1, "unknown_vendor"), out
        assert "claude" in out["detail"]
    assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0
    assert [e["reason"] for e in events(conn, "rejected")] == ["unknown_vendor"] * 2
    code, again = push(cli, "o-aider", "--vendor", "aider")  # stored: the retry replays it
    assert (code, again["error"], again["duplicate"]) == (1, "unknown_vendor", True)


def test_push_refuses_an_effort_the_vendor_does_not_take(cli, conn, codex):
    code, out = push(cli, "o-1", "--effort", "turbo")
    assert (code, out["error"]) == (1, "bad_effort") and "claude" in out["detail"]
    assert push(cli, "o-2", "--effort", "max")[0] == 0
    code, out = push(cli, "o-3", "--vendor", "codex", "--effort", "max")
    assert (code, out["error"]) == (1, "bad_effort")
    assert push(cli, "o-4", "--vendor", "codex", "--effort", "minimal")[0] == 0
    assert conn.execute("SELECT vendor, effort FROM orders WHERE order_id = 'o-4'"
                        ).fetchone()[:] == ("codex", "minimal")
    assert [e["reason"] for e in events(conn, "rejected")] == ["bad_effort", "bad_effort"]


def test_push_hash_without_vendor_is_unchanged(cli, conn, codex):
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
    # naming the default is the same push; another vendor is another push
    code, dup = push(cli, "o-1", "--vendor", "claude")
    assert code == 0 and dup["duplicate"] is True
    code, out = push(cli, "o-1", "--vendor", "codex")
    assert (code, out["error"]) == (1, "order_id_reused")
    with_vendor = orders.normalise(order_id="o-1", project="p", repo="acme/app",
                                   default_branch="main", title="title o-1", brief="do it",
                                   ci_checks=["ci"], vendor="codex")
    assert with_vendor.digest() == idempotency.args_hash({**before, "vendor": "codex"})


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
    assert schema.version(migrated) == 2
    assert migrated.execute("SELECT vendor FROM orders WHERE order_id = 'o-old'"
                            ).fetchone()[0] == "claude"
    assert migrated.execute("SELECT vendor FROM sessions WHERE session_id = 's-old'"
                            ).fetchone()[0] == "claude"
    fresh = db.connect(tmp_path / "fresh.db")
    assert _shape(migrated) == _shape(fresh)
    assert schema.migrate(migrated) == 2  # again: nothing to do


def test_doctor_expects_the_indexes_of_every_version():
    from cluster import doctor

    assert "orders_project_state" in doctor.expected_indexes()
    assert "commands_order_verb" in doctor.expected_indexes()


# -- sessions


def test_a_session_takes_its_orders_vendor(conn):
    rows.order(conn, "o-1", "running", cluster_id="k-0000000a")
    lead = sessions._find_or_insert(  # noqa: SLF001
        conn, orders.order_row(conn, "o-1"), "lead", None, "go", None, None, None)
    assert lead["vendor"] == "claude"
    rows.order(conn, "o-2", "running", cluster_id="k-0000000b")
    with db.write(conn):
        conn.execute("UPDATE orders SET vendor = 'codex' WHERE order_id = 'o-2'")
    other = sessions._find_or_insert(  # noqa: SLF001
        conn, orders.order_row(conn, "o-2"), "lead", None, "go", None, None, None)
    assert other["vendor"] == "codex"


def test_spawn_checks_effort_against_the_orders_vendor(conn, codex):
    rows.order(conn, "o-1", "running", cluster_id="k-0000000a")
    with db.write(conn):
        conn.execute("UPDATE orders SET vendor = 'codex' WHERE order_id = 'o-1'")
    with pytest.raises(sessions.VerbError) as e:
        sessions.spawn(conn, "o-1", "lead", effort="max")
    assert e.value.error == "bad_args" and "minimal" in e.value.fields["detail"]


def test_a_session_of_a_vendor_not_enabled_is_an_error_not_a_crash(conn):
    rows.order(conn, "o-1", "running", cluster_id="k-0000000a")
    rows.session(conn, "s-1", "working", role="lead")
    with db.write(conn):
        conn.execute("UPDATE sessions SET vendor = 'aider', claude_session_id = 'x'")
    assert sessions.read_roster(conn) == []  # no enabled vendor has a session: no CLI call
    d = sessions.reconcile_one(conn, "s-1", [], pidless_since={}, blocked_since={})
    # nothing here could run it: lost with the reason (phase 1 review fix)
    assert (d.action, d.reason) == ("lost", "unknown_vendor")


def test_read_roster_calls_no_cli_without_sessions(conn):
    assert sessions.read_roster(conn) == []  # the blocked `claude` stub would fail the call


# -- status


def test_status_and_snapshot_show_vendors(cli, conn, cluster_home):
    assert push(cli, "o-1")[0] == 0
    with db.write(conn):
        conn.execute("UPDATE orders SET state = 'running'")
    rows.session(conn, "s-1", "idle", role="lead")
    for args in ((), ("--order", "o-1")):
        code, out = cli("status", *args)
        assert code == 0
        [c] = out["projects"]["p"]["clusters"]
        assert c["vendor"] == "claude"
        assert [s["vendor"] for s in c["sessions"]] == ["claude"]
    snap = snapshot.snapshot(conn, 0.0, cluster_home)
    [c] = snap["projects"]["p"]["clusters"]
    assert c["vendor"] == "claude" and c["sessions"][0]["vendor"] == "claude"


# -- the hook


def test_vendor_arg():
    assert hook.vendor_arg(["--home", "h", "PreToolUse"]) == (["--home", "h", "PreToolUse"],
                                                               None)
    assert hook.vendor_arg(["--vendor", "codex", "Stop"]) == (["Stop"], "codex")
    for bad in (["--vendor"], ["--vendor", "a", "--vendor", "b"]):
        with pytest.raises(ValueError):
            hook.vendor_arg(bad)


def _main(monkeypatch, argv, data):
    monkeypatch.setattr(sys, "stdin", io.StringIO(data if isinstance(data, str)
                                                  else json.dumps(data)))
    out, err = io.StringIO(), io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)
    code = hook.main("hook", argv)
    return code, out.getvalue(), err.getvalue()


PRE = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "session_id": "x",
       "tool_input": {"command": "git push origin HEAD:refs/heads/main"}}


def test_hook_vendor_flag_default_and_refusals(monkeypatch):
    # no identity: a PreToolUse is refused whatever the vendor flag says, by the guard
    code, _, err = _main(monkeypatch, [], PRE)
    assert code == 2 and "identity" in err
    assert _main(monkeypatch, ["--vendor", "claude"], PRE)[:1] == (2,)
    code, _, err = _main(monkeypatch, ["--vendor", "aider"], PRE)
    assert code == 2 and "refused (vendor)" in err
    code, _, err = _main(monkeypatch, ["--vendor"], PRE)
    assert code == 2 and "refused (vendor)" in err
    stop = {"hook_event_name": "Stop", "session_id": "x"}
    assert _main(monkeypatch, ["--vendor", "aider"], stop)[0] == 0  # never blocks


def test_hook_translates_through_a_non_canonical_adapter(monkeypatch, codex):
    code, out, err = _main(monkeypatch, ["--vendor", "codex"], {"tool": "Bash"})
    # an unreadable payload fails closed, refused in the vendor's own protocol (review fix)
    assert code == 0 and "cannot read" in json.loads(out)["reason"]
    vendor_pre = {"event": "PreToolUse", "tool": "Bash",
                  "input": {"command": "git push origin HEAD:refs/heads/main"}}
    code, out, err = _main(monkeypatch, ["--vendor", "codex"], vendor_pre)
    assert code == 0 and err == ""
    reply = json.loads(out)
    assert reply["decision"] == "deny" and "refused" in reply["reason"]
