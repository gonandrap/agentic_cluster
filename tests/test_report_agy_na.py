"""Report display for per-turn vendors (`agy`, `codex`): non-null USD rendering, `turns`
labeling vs Claude's `calls`, `subagents_folded` note for `agy`, unpriced `n/a` fallback,
and v4 read-only store safety (Decision E8)"""

import sqlite3

import costfix as f
import pytest

from cluster import report, schema, sessions, subagents
from cluster.ui import store


def _u(calls):
    return {"api_calls": calls, "input": 10, "cache_read": 20, "cache_write": 0,
            "cache_write_5m": 0, "cache_write_1h": 0, "output": 5, "cache_hit_rate": 0.5}


def test_usage_head_and_cells_label_turns_for_per_turn_vendors():
    assert report._usage_head(per_call=True)[0] == "calls"
    assert report._usage_head(per_call=False)[0] == "turns"
    assert report._usage_head(per_call=False)[1:] == report._usage_head(per_call=True)[1:]
    assert report._usage_cells(_u(3), per_call=True)[0] == "3"
    assert report._usage_cells(_u(3), per_call=False)[0] == "3"
    assert report._usage_cells(_u(3), per_call=False)[1:] == report._usage_cells(_u(3))[1:]


def test_an_unpriced_agy_cost_is_n_a():
    c = {"coverage": {"sessions_with_usage": 1, "sessions": 1, "calls_priced": 0,
                      "calls_read": 3},
         "lead_spend": {k: {"api_calls": 0, "usd": None} for k in
                        ("waiting", "working", "unplaced")},
         "prices_as_of": "2026-11-03", "estimated": False, "usd_total": None,
         "usd_complete": False, "usd_by_role": {}, "known_gaps": ["model_unpriced"],
         "wall_s": 1, "held_before_release_s": 0, "paused_usage_limit_s": 0,
         "paused_other_s": 0, "waiting_on_orders_s": 0, "ready_for_main_s": 0,
         "working_s": 1}
    assert "total ~-" in "\n".join(report._cost_lines(c))
    lines = "\n".join(report._cost_lines(c, per_call=False))
    assert "total n/a" in lines and "~-" not in lines.split("\n")[1]
    assert "turns priced 0/3" in lines


def test_unpriced_per_turn_lead_spend_avoids_false_zero_usd_and_uses_turns():
    c = {"coverage": {"sessions_with_usage": 1, "sessions": 1, "calls_priced": 0,
                      "calls_read": 1},
         "lead_spend": {k: {"api_calls": 1 if k == "working" else 0, "usd": 0.0,
                            "usd_complete": False} for k in
                        ("waiting", "working", "unplaced")},
         "prices_as_of": "2026-11-03", "estimated": False, "usd_total": None,
         "usd_complete": False, "usd_by_role": {}, "known_gaps": ["model_unpriced"],
         "wall_s": 1, "held_before_release_s": 0, "paused_usage_limit_s": 0,
         "paused_other_s": 0, "waiting_on_orders_s": 0, "ready_for_main_s": 0,
         "working_s": 1}
    lines = report._cost_lines(c, per_call=False)
    spend = next(x for x in lines if "cluster lead while" in x)
    cov = next(x for x in lines if "coverage" in x)
    assert "$0.00" not in spend and "1 calls" not in spend
    assert "1 turns (n/a)" in spend and "unplaced 0 turns" in spend
    assert "turns priced 0/1" in cov
    assert "subagents folded into parent" not in cov


def test_priced_per_turn_cost_renders_non_null_usd_and_turns():
    c = {"coverage": {"sessions_with_usage": 2, "sessions": 2, "calls_priced": 4,
                      "calls_read": 4},
         "lead_spend": {
             "waiting": {"api_calls": 0, "usd": 0.0, "usd_complete": True},
             "working": {"api_calls": 2, "usd": 0.45, "usd_complete": True},
             "unplaced": {"api_calls": 0, "usd": 0.0},
         },
         "prices_as_of": "2026-11-03", "estimated": False, "usd_total": 1.25,
         "usd_complete": True,
         "usd_by_role": {"lead": {"usd": 0.45, "subagents": 0.0, "sessions": 1},
                         "workers": {"usd": 0.80, "subagents": 0.0, "sessions": 1}},
         "known_gaps": [], "subagents_folded": True,
         "wall_s": 10, "held_before_release_s": 0, "paused_usage_limit_s": 0,
         "paused_other_s": 0, "waiting_on_orders_s": 0, "ready_for_main_s": 0,
         "working_s": 10}
    lines = report._cost_lines(c, per_call=False)
    total_line = lines[1]
    cov = next(x for x in lines if "coverage" in x)
    spend = next(x for x in lines if "cluster lead while" in x)
    assert "total ~$1.25" in total_line
    assert "lead $0.45" in total_line and "workers $0.80" in total_line
    assert "turns priced 4/4; subagents folded into parent" in cov
    assert "while working: 2 turns ~$0.45" in spend
    assert "unplaced 0 turns" in spend


def test_agy_order_report_renders_usd_turns_and_subagents_folded(conn, tmp_path):
    f.order(conn, "o-agy", state="merged", vendor="agy")
    t = f.transcript(tmp_path, "agy-w",
                     f.prompt("go", 1) + f.call("agy-s-w-1", 2, inp=1_000_000, out=100_000,
                                                read=0, w5=0, w1=0,
                                                model="gemini-2.5-pro", split=False))
    f.session(conn, "s-w", "worker", 1, t, order_id="o-agy", task="t-1", vendor="agy")
    assert sessions.record_usage(conn, "s-w") is not None
    # Counter skips agy even when no subagents dir exists
    assert subagents.Counter().tick(conn, 100.0)["orders"] == 0

    r = report.report(conn, "o-agy")
    assert r["vendor"] == "agy"
    assert r["subagents_folded"] is True
    assert r["cost"]["subagents_folded"] is True
    assert r["cost"]["usd_total"] == pytest.approx(2.25)
    assert r["totals"]["estimated_usd_total"] == pytest.approx(2.25)
    [s] = r["sessions"]
    assert s["subagents"]["subagents_folded"] is True
    assert s["subagents"]["files"] == 0 and s["subagents"]["error"] is None
    subagent_gaps = {"subagents_not_counted", "subagents_pending", "subagents_unreadable",
                     "subagents_lost", "subagents_capped", "subagents_uncounted"}
    assert not (subagent_gaps & set(r["cost"]["known_gaps"]))

    rendered = report.render(r)
    assert "total ~$2.25" in rendered
    assert "turns priced 1/1; subagents folded into parent" in rendered
    # Table headers use "turns" instead of "calls"
    usage_header = next(ln for ln in rendered.splitlines() if ln.startswith("round  role"))
    sess_header = next(ln for ln in rendered.splitlines() if ln.startswith("session"))
    assert "turns" in usage_header and "calls" not in usage_header
    assert "turns" in sess_header and "calls" not in sess_header


def test_codex_order_report_renders_usd_and_turns_without_folded_note(conn, tmp_path):
    f.order(conn, "o-codex", state="merged", vendor="codex")
    t = f.transcript(tmp_path, "codex-w",
                     f.prompt("go", 1) + f.call("codex-s-w-1", 2, inp=1_000_000, out=100_000,
                                                read=0, w5=0, w1=0,
                                                model="gpt-5.3-codex", split=False))
    f.session(conn, "s-w", "worker", 1, t, order_id="o-codex", task="t-1", vendor="codex")
    assert sessions.record_usage(conn, "s-w") is not None

    r = report.report(conn, "o-codex")
    assert r["vendor"] == "codex"
    assert "subagents_folded" not in r
    assert "subagents_folded" not in r["cost"]
    assert r["cost"]["usd_total"] == pytest.approx(3.15)

    rendered = report.render(r)
    assert "total ~$3.15" in rendered
    assert "turns priced 1/1" in rendered
    assert "subagents folded into parent" not in rendered
    usage_header = next(ln for ln in rendered.splitlines() if ln.startswith("round  role"))
    assert "turns" in usage_header and "calls" not in usage_header


def test_claude_order_report_keeps_calls_labels(conn, tmp_path):
    f.order(conn, "o-claude", state="merged", vendor="claude")
    t = f.transcript(tmp_path, "claude-w",
                     f.prompt("go", 1) + f.call("cl-1", 2, inp=1_000_000, out=0, read=0,
                                                w5=0, w1=0, model=f.MODEL))
    f.session(conn, "s-w", "worker", 1, t, order_id="o-claude", task="t-1", vendor="claude")
    assert sessions.record_usage(conn, "s-w") is not None

    r = report.report(conn, "o-claude")
    rendered = report.render(r)
    assert "calls priced 1/1" in rendered
    assert "subagents folded into parent" not in rendered
    usage_header = next(ln for ln in rendered.splitlines() if ln.startswith("round  role"))
    assert "calls" in usage_header and "turns" not in usage_header


def test_report_is_readonly_safe_on_unmigrated_v4_store(tmp_path):
    db_path = tmp_path / "v4.db"
    raw = sqlite3.connect(db_path)
    for stmt in (*schema.V1, *schema.V2, *schema.V3, *schema.V4):
        raw.execute(stmt)
    raw.execute("INSERT INTO meta (key, value) VALUES ('schema_version', '4')")
    raw.execute(
        "INSERT INTO orders (order_id, cluster_id, args_hash, project, repo, kind, title,"
        " brief, ci_timeout_min, default_branch, state, vendor, created_at, updated_at)"
        " VALUES ('o-v4', 'k-v4', 'h', 'p', 'o/r', 'work', 'v4 agy order', 'b', 45, 'main',"
        " 'merged', 'agy', 100.0, 200.0)"
    )
    raw.commit()
    raw.close()

    ro = store.open_readonly(db_path)
    assert ro is not None
    try:
        r = report.report(ro, "o-v4")
        assert r["vendor"] == "agy"
        assert r["subagents_folded"] is True
        rendered = report.render(r)
        assert "turns priced 0/0; subagents folded into parent" in rendered
    finally:
        ro.close()
