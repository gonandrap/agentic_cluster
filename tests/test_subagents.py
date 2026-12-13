"""Vendor-neutral subagent cost seam (Decision S11): `Vendor.subagent_cost_mode`,
`vendors.subagent_cost_mode`, and `subagents.Counter` skipping `folded_in_parent` vendors
(`agy`) while keeping Claude (`separate_jsonl`) and Codex (`thread_stream`) scanning intact"""

import time

import costfix as f

from cluster import db, sessions, subagents, vendors


def test_subagent_cost_mode_helper_matches_every_registered_vendor():
    for name in vendors.names():
        assert vendors.get(name).subagent_cost_mode == vendors.subagent_cost_mode(name)
    assert vendors.subagent_cost_mode("claude") == "separate_jsonl"
    assert vendors.subagent_cost_mode(None) == "separate_jsonl"
    assert vendors.subagent_cost_mode("") == "separate_jsonl"
    assert vendors.subagent_cost_mode("unknown") == "separate_jsonl"
    assert vendors.subagent_cost_mode("agy") == "folded_in_parent"
    assert vendors.subagent_cost_mode("codex") == "thread_stream"


def test_cost_mode_and_is_folded_helpers():
    assert subagents.cost_mode() == "separate_jsonl"
    assert subagents.cost_mode({"session_id": "s-old"}) == "separate_jsonl"  # pre-schema-2 row
    assert subagents.cost_mode({"vendor": "claude"}) == "separate_jsonl"
    assert subagents.cost_mode({"vendor": "agy"}) == "folded_in_parent"
    assert subagents.cost_mode({"vendor": "codex"}) == "thread_stream"
    assert subagents.cost_mode({"vendor": "claude"}, vendor="agy") == "folded_in_parent"
    assert subagents.is_folded({"vendor": "agy"}) is True
    assert subagents.is_folded({"vendor": "claude"}) is False
    assert subagents.is_folded({"vendor": "codex"}) is False


def test_counter_counts_claude_and_skips_agy_without_dir_or_double_counting(
    conn, tmp_path, monkeypatch
):
    # Claude order: scans <stem>/subagents/*.jsonl as before
    f.order(conn, "o-claude", state="running", vendor="claude")
    c_main = f.transcript(tmp_path, "claude-w", f.prompt("go", 1) + f.call("cm1", 2))
    f.subagent(c_main, "c1", f.prompt("sub", 3) + f.call("cs1", 4, inp=33))
    f.session(conn, "s-c", "worker", 1, c_main, order_id="o-claude", task="t-1",
              state="working", vendor="claude")
    assert sessions.record_usage(conn, "s-c") is not None

    # agy order with two sessions: one with NO subagents dir, one with a stray Claude-layout file
    f.order(conn, "o-agy", state="running", vendor="agy")
    a_nodir = f.transcript(tmp_path, "agy-nodir", f.prompt("go", 1) + f.call("am1", 2, inp=50))
    a_stray = f.transcript(tmp_path, "agy-stray", f.prompt("go", 1) + f.call("am2", 2, inp=60))
    f.subagent(a_stray, "stray", f.prompt("sub", 3) + f.call("as1", 4, inp=999))
    f.session(conn, "s-a1", "worker", 1, a_nodir, order_id="o-agy", task="t-1",
              state="working", vendor="agy")
    f.session(conn, "s-a2", "worker", 2, a_stray, order_id="o-agy", task="t-2",
              state="working", vendor="agy")
    for sid in ("s-a1", "s-a2"):
        assert sessions.record_usage(conn, sid) is not None

    listed_dirs: list[str] = []
    real_listing = subagents.Counter._listing

    def spy_listing(self, d, budget):
        listed_dirs.append(str(d))
        return real_listing(self, d, budget)

    monkeypatch.setattr(subagents.Counter, "_listing", spy_listing)

    counter = subagents.Counter()
    res = counter.tick(conn, time.time())
    assert res["orders"] == 1
    assert res["calls"] == 1
    assert res["errors"] == 0
    # Only Claude's subagents directory was ever touched
    assert listed_dirs == [str(subagents.directory(str(c_main)))]

    # Claude subagent was counted
    c_view = subagents.session_view(subagents.load(conn, "o-claude"),
                                    sessions.session_row(conn, "s-c"))
    assert c_view is not None
    assert c_view["files"] == 1
    assert c_view["by_model"][f.MODEL]["api_calls"] == 1
    assert c_view["by_model"][f.MODEL]["input"] == 33
    assert "subagents_folded" not in c_view

    # agy order has no subagents meta row, no errors, no double counting, and reports folded
    assert subagents.load(conn, "o-agy") == {}
    for sid in ("s-a1", "s-a2"):
        a_view = subagents.session_view(subagents.load(conn, "o-agy"),
                                        sessions.session_row(conn, sid))
        assert a_view is not None
        assert a_view["subagents_folded"] is True
        assert a_view["by_model"] == {}
        assert a_view["files"] == 0
        assert a_view["missing"] == 0
        assert a_view["pending"] is False
        assert a_view["error"] is None


def test_counter_handles_mixed_vendor_order_and_prunes_cleanly(conn, tmp_path):
    f.order(conn, "o-mix", state="running", vendor="claude")
    c_t = f.transcript(tmp_path, "mix-c", f.prompt("go", 1) + f.call("mc1", 2))
    f.subagent(c_t, "sub1", f.call("mcs1", 3, inp=15))
    a_t = f.transcript(tmp_path, "mix-a", f.prompt("go", 1) + f.call("ma1", 2))
    f.subagent(a_t, "stray", f.call("mas1", 3, inp=888))
    f.session(conn, "s-mc", "worker", 1, c_t, order_id="o-mix", task="t-1",
              state="working", vendor="claude")
    f.session(conn, "s-ma", "worker", 2, a_t, order_id="o-mix", task="t-2",
              state="working", vendor="agy")

    counter = subagents.Counter()
    r = counter.tick(conn, time.time())
    assert (r["orders"], r["sessions"], r["calls"], r["errors"]) == (1, 1, 1, 0)
    state = subagents.load(conn, "o-mix")
    assert set(state["sessions"]) == {"s-mc"}
    assert len(state["files"]) == 1

    with db.write(conn):
        conn.execute("UPDATE orders SET state = 'merged' WHERE order_id = 'o-mix'")
    r2 = counter.tick(conn, time.time())
    assert r2["pruned"] == 1
    assert subagents.load(conn, "o-mix")["done"] is True


def test_counter_scans_thread_stream_mode_like_separate_jsonl(conn, tmp_path):
    """Codex Phase 3 (`thread_stream`) writes canonical JSONL into `<stem>/subagents/*.jsonl`
    and is scanned by `Counter` just like `separate_jsonl`"""
    f.order(conn, "o-codex", state="running", vendor="codex")
    t = f.transcript(tmp_path, "codex-w", f.prompt("go", 1) + f.call("xm1", 2))
    f.subagent(t, "thread-1", f.call("xs1", 3, inp=42))
    f.session(conn, "s-x", "worker", 1, t, order_id="o-codex", task="t-1",
              state="working", vendor="codex")

    r = subagents.Counter().tick(conn, time.time())
    assert (r["orders"], r["calls"], r["errors"]) == (1, 1, 0)
    view = subagents.session_view(subagents.load(conn, "o-codex"),
                                  sessions.session_row(conn, "s-x"))
    assert view is not None
    assert view["by_model"][f.MODEL]["input"] == 42
    assert "subagents_folded" not in view
