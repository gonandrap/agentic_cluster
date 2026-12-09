"""Vendors, phase 1 review fixes: the hook's early refusals for a vendor other than Claude,
a schema 1 store read without migrating, teardown and start with a vendor that has no adapter,
an empty `--vendor`, and the shared effort check"""

import io
import json
import sqlite3
import sys

import pytest
import rows

from cluster import cleanup, db, home, hook, lead_verbs, orders, schema, sessions, status, vendors
from cluster.identity import Caller
from cluster.vendors import claude


class Translating(claude.Claude):
    """An adapter whose protocol is not the canonical one: refuses by exit 0 and a deny"""

    name = "codex"
    cli = "codex"
    canonical_hooks = False

    def __init__(self, *, payload: object = None, not_pre: bool = False,
                 reply_raises: bool = False) -> None:
        self.payload = payload
        self.not_pre = not_pre
        self.reply_raises = reply_raises

    def hook_payload(self, raw: str) -> str | None:
        if isinstance(self.payload, Exception):
            raise self.payload
        return self.payload  # type: ignore[return-value]

    def hook_reply(self, reply: vendors.HookReply) -> vendors.HookReply:
        if self.reply_raises:
            raise RuntimeError("reply failed")
        if reply.code == 2:
            return vendors.HookReply(0, json.dumps({"decision": "deny",
                                                    "reason": reply.err.strip()}), "")
        return reply

    def not_pre_tool(self, raw: str, arg_event: str | None) -> bool:
        return self.not_pre


def _main(monkeypatch, argv, data):
    monkeypatch.setattr(sys, "stdin", io.StringIO(data))
    out, err = io.StringIO(), io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)
    return hook.main("hook", argv), out.getvalue(), err.getvalue()


POST = json.dumps({"hook_event_name": "PostToolUse", "tool_name": "Bash",
                   "tool_input": {"command": "ls"}})


@pytest.mark.parametrize("payload", [ValueError("unreadable"), None])
def test_an_early_failure_of_a_translating_vendor_refuses_in_its_protocol(monkeypatch, payload):
    monkeypatch.setitem(vendors._CACHE, "codex", Translating(payload=payload))  # noqa: SLF001
    # the payload says PostToolUse, but only the adapter may say it is not a pre-tool event
    code, out, err = _main(monkeypatch, ["--vendor", "codex", "PostToolUse"], POST)
    assert code == 0 and err == ""
    reply = json.loads(out)
    assert reply["decision"] == "deny" and "refused (vendor)" in reply["reason"]


def test_an_adapter_that_says_not_pre_tool_lets_an_early_failure_pass(monkeypatch):
    adapter = Translating(payload=None, not_pre=True)
    monkeypatch.setitem(vendors._CACHE, "codex", adapter)  # noqa: SLF001
    code, out, err = _main(monkeypatch, ["--vendor", "codex", "PostToolUse"], POST)
    assert (code, out) == (0, "") and "refused (vendor)" in err


def test_a_reply_that_fails_exits_2(monkeypatch):
    adapter = Translating(payload=None, reply_raises=True)
    monkeypatch.setitem(vendors._CACHE, "codex", adapter)  # noqa: SLF001
    code, _, err = _main(monkeypatch, ["--vendor", "codex"], POST)
    assert code == 2 and "refused (internal)" in err
    adapter.payload = POST  # the main path's reply fails too
    code, _, err = _main(monkeypatch, ["--vendor", "codex"], POST)
    assert code == 2 and "refused (internal)" in err


def test_claudes_reply_failing_exits_2(monkeypatch):
    def boom(self, reply):
        raise RuntimeError("x")

    monkeypatch.setattr(claude.Claude, "hook_reply", boom)
    code, _, err = _main(monkeypatch, [], POST)
    assert code == 2 and "refused (internal)" in err


def test_the_vendors_import_failing_exits_2(monkeypatch):
    import cluster

    monkeypatch.delattr(cluster, "vendors")
    monkeypatch.setitem(sys.modules, "cluster.vendors", None)
    code, _, err = _main(monkeypatch, [], POST)
    assert code == 2 and "refused (internal)" in err


def test_an_event_argument_naming_pre_tool_use_refuses_whatever_the_payload_says(monkeypatch):
    code, _, err = _main(monkeypatch, ["--vendor", "nope", "PreToolUse"], POST)
    assert code == 2 and "refused (vendor)" in err
    code, _, _ = _main(monkeypatch, ["--vendor", "nope", "PostToolUse"], POST)
    assert code == 0


@pytest.mark.parametrize("value", ["", "  "])
def test_hook_empty_vendor_is_refused_not_claude(monkeypatch, value):
    pre = json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Bash",
                      "tool_input": {"command": "ls"}})
    code, _, err = _main(monkeypatch, ["--vendor", value], pre)
    assert code == 2 and "refused (vendor)" in err
    with pytest.raises(ValueError):
        hook.vendor_arg(["--vendor", value])


# -- push


@pytest.mark.parametrize("value", ["", "   "])
def test_push_empty_vendor_is_bad_args(cli, conn, value):
    code, out = cli("push", "--order-id", "o-1", "--project", "p", "--repo", "acme/app",
                    "--default-branch", "main", "--title", "t", "--brief", "b",
                    "--ci-check", "ci", "--vendor", value)
    assert (code, out["error"]) == (2, "bad_args") and "vendor" in out["detail"], out
    assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0
    a = orders.normalise(order_id="o", project="p", repo="a/b", default_branch="main",
                         title="t", brief="b", vendor=value)
    assert a.vendor == ""
    assert orders.normalise(order_id="o", project="p", repo="a/b", default_branch="main",
                            title="t", brief="b").vendor == "claude"


# -- a schema 1 store, read only


def test_status_reads_a_version_1_store_without_migrating_it(cluster_home):
    path = home.db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(path)
    for statement in schema.V1:
        c.execute(statement)
    c.execute("INSERT INTO meta (key, value) VALUES ('schema_version', '1')")
    c.execute("INSERT INTO orders (order_id, cluster_id, args_hash, project, repo, kind, title,"
              " brief, ci_timeout_min, default_branch, state, created_at, updated_at)"
              " VALUES ('a', 'k-0000000a', 'h', 'p', 'acme/app', 'work', 't', 'b', 45, 'main',"
              " 'running', 1, 1)")
    c.execute("INSERT INTO sessions (session_id, name, order_id, role, state, created_at)"
              " VALUES ('s-1', 'k-0000000a-lead', 'a', 'lead', 'idle', 1)")
    c.commit()
    c.close()
    ro = sqlite3.connect(f"file:{path}?mode=ro", uri=True, isolation_level=None)
    ro.row_factory = sqlite3.Row
    try:
        out = status.status(ro)
    finally:
        ro.close()
    [cluster] = out["projects"]["p"]["clusters"]
    assert cluster["vendor"] == "claude"
    assert [s["vendor"] for s in cluster["sessions"]] == ["claude"]


# -- a vendor this install has no adapter for


def _agy(conn, state="cancelled"):
    rows.order(conn, "o-1", state, cluster_id="k-0000000a")
    with db.write(conn):
        conn.execute("UPDATE orders SET vendor = 'aider'")


def test_cleanup_skips_untrust_for_a_vendor_without_an_adapter(conn):
    _agy(conn)
    rows.session(conn, "s-1", "idle", role="lead")
    with db.write(conn):
        conn.execute("UPDATE sessions SET vendor = 'aider'")
    out = cleanup.cleanup(conn, "o-1", stop_sessions=sessions.stop_sessions_for(conn))
    assert out["removed"]["sessions"] == ["s-1"]
    assert out["notes"] == ["trust: vendor 'aider' has no adapter here; skipped"]
    assert sessions.session_row(conn, "s-1")["state"] == "ended"
    again = cleanup.cleanup(conn, "o-1", stop_sessions=sessions.stop_sessions_for(conn))
    assert again["removed"]["sessions"] == []


def test_a_claimed_start_of_a_vendor_without_an_adapter_is_lost(conn):
    _agy(conn, "running")
    rows.session(conn, "s-1", "spawning", role="lead")
    with db.write(conn):
        conn.execute("UPDATE sessions SET vendor = 'aider'")
    d = sessions.reconcile_one(conn, "s-1", [], pidless_since={}, blocked_since={}, now=1e9)
    assert (d.action, d.reason) == ("lost", "unknown_vendor")
    assert sessions.session_row(conn, "s-1")["state"] == "lost"


def test_a_resume_of_a_vendor_without_an_adapter_is_lost(conn):
    _agy(conn, "running")
    rows.session(conn, "s-1", "idle", role="lead")
    with db.write(conn):
        conn.execute("UPDATE sessions SET vendor = 'aider', claude_session_id = 'x'")
    with pytest.raises(sessions.VendorMissing):
        sessions.resume(conn, "s-1", "hello")
    assert sessions.session_row(conn, "s-1")["state"] == "lost"


def test_task_new_effort_of_an_order_without_an_adapter_is_unknown_vendor(conn):
    _agy(conn, "running")
    caller = Caller("lead", "s-1", "o-1")
    with pytest.raises(vendors.UnknownVendor), db.write(conn):
        lead_verbs.task_new(conn, caller, title="t", brief="b", depends_on=[], model=None,
                            effort="high", now=1.0)
    with pytest.raises(sessions.VerbError) as e, db.write(conn):
        rows_ = conn.execute("UPDATE orders SET vendor = 'claude'")
        del rows_
        lead_verbs.task_new(conn, caller, title="t", brief="b", depends_on=[], model=None,
                            effort="minimal", now=1.0)
    assert e.value.error == "bad_args" and "max" in e.value.fields["detail"]


def test_cleanup_keeps_each_hosted_sessions_transcript(conn, cluster_home):
    """D-d, D89: the store's `transcript_path` must still name a file after cleanup"""
    from cluster import layout

    _agy(conn)
    hosts = layout.hosts_cluster_dir(layout.home_dir(None), "k-0000000a")
    kept = hosts / "s-1"
    (kept / "inbox").mkdir(parents=True)
    (kept / "codex-home" / "sessions").mkdir(parents=True)
    (kept / "transcript.jsonl").write_text('{"type": "user"}\n')
    (kept / "stream.jsonl").write_text("raw")
    (kept / "state.json").write_text("{}")
    bare = hosts / "s-2"
    bare.mkdir()
    (bare / "host.log").write_text("x")
    cleanup.cleanup(conn, "o-1", stop_sessions=sessions.stop_sessions_for(conn))
    assert sorted(p.name for p in kept.iterdir()) == ["removed", "transcript.jsonl"]
    assert (kept / "transcript.jsonl").read_text() == '{"type": "user"}\n'
    assert not bare.exists()
