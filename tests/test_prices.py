"""Decision E8: multi-vendor prices.toml, optional cache-write columns, `[meta] merge = true`
overlay, and report display for priced agy/codex sessions"""

import sqlite3
from pathlib import Path
from typing import Any

import costfix as f
import pytest

from cluster import ordercost, prices, report, schema, sessions, subagents

# -- 1. parse() and model_cost() --------------------------------------------------------------


def test_classes_and_required_classes():
    assert prices.CLASSES == ("input", "output", "cache_read", "cache_write_5m", "cache_write_1h")
    assert prices.REQUIRED_CLASSES == ("input", "output", "cache_read")


def test_parse_omitted_or_none_cache_write_columns_default_to_zero():
    table = prices.parse({
        "meta": {"as_of": "2026-12-15"},
        "models": {
            "omitted": {"input": 1.25, "output": 10.0, "cache_read": 0.3125},
            "none_vals": {"input": 1, "output": 2, "cache_read": 0,
                          "cache_write_5m": None, "cache_write_1h": None},
            "partial": {"input": 2.0, "output": 8.0, "cache_read": 0.5, "cache_write_5m": 2.5},
        },
    }, source="mem")
    assert table.price("omitted") == {
        "input": 1.25, "output": 10.0, "cache_read": 0.3125,
        "cache_write_5m": 0.0, "cache_write_1h": 0.0,
    }
    assert table.price("none_vals") == {
        "input": 1.0, "output": 2.0, "cache_read": 0.0,
        "cache_write_5m": 0.0, "cache_write_1h": 0.0,
    }
    assert table.price("partial") == {
        "input": 2.0, "output": 8.0, "cache_read": 0.5,
        "cache_write_5m": 2.5, "cache_write_1h": 0.0,
    }


@pytest.mark.parametrize("bad_row", [
    {"input": 1.0, "output": 2.0},  # missing required cache_read
    {"input": 1.0, "cache_read": 0.1},  # missing required output
    {"output": 2.0, "cache_read": 0.1},  # missing required input
    {"input": None, "output": 2.0, "cache_read": 0.1},
    {"input": -1.0, "output": 2.0, "cache_read": 0.1},
    {"input": True, "output": 2.0, "cache_read": 0.1},
    {"input": 1.0, "output": 2.0, "cache_read": False},
    {"input": 1.0, "output": 2.0, "cache_read": 0.1, "cache_write_5m": -0.5},
    {"input": 1.0, "output": 2.0, "cache_read": 0.1, "cache_write_5m": True},
    {"input": 1.0, "output": 2.0, "cache_read": 0.1, "cache_write_5m": "free"},
    {"input": 1.0, "output": 2.0, "cache_read": 0.1, "cache_write_1h": -1},
    {"input": 1.0, "output": 2.0, "cache_read": 0.1, "cache_write_1h": False},
    {"input": float("nan"), "output": 2.0, "cache_read": 0.1},
    {"input": 1.0, "output": float("inf"), "cache_read": 0.1},
])
def test_parse_rejects_invalid_required_or_explicit_cache_write_rows(bad_row: dict[str, Any]):
    table = prices.parse({
        "models": {
            "bad": bad_row,
            "good": {"input": 1.0, "output": 2.0, "cache_read": 0.1},
        },
    })
    assert table.price("bad") is None
    assert table.price("good") is not None


def test_model_cost_still_rejects_unsplit_cache_writes_even_with_zero_write_prices():
    price = {"input": 1.25, "output": 10.0, "cache_read": 0.3125,
             "cache_write_5m": 0.0, "cache_write_1h": 0.0}
    # cache_write_unsplit > 0 -> None
    assert prices.model_cost({"input": 1_000_000, "output": 0, "cache_read": 0,
                              "cache_write": 10, "cache_write_5m": 0, "cache_write_1h": 0,
                              "cache_write_unsplit": 10}, price) is None
    # cache_write > 0 with missing split -> None
    assert prices.model_cost({"input": 1_000_000, "output": 0, "cache_read": 0,
                              "cache_write": 10, "cache_write_5m": None,
                              "cache_write_1h": None}, price) is None
    # cache_write == 0 with None splits (as agy/codex emit) -> exact cost
    cost = prices.model_cost({"input": 1_000_000, "output": 500_000, "cache_read": 1_000_000,
                              "cache_write": 0, "cache_write_5m": None,
                              "cache_write_1h": None, "cache_write_unsplit": 0}, price)
    assert cost == pytest.approx(1.25 + 5.0 + 0.3125)


# -- 2. load() whole-table replacement vs [meta] merge = true overlay -------------------------


def test_load_default_override_replaces_shipped_table(tmp_path: Path):
    (tmp_path / "prices.toml").write_text(
        '[meta]\nas_of = "2030-01-01"\n'
        '[models."custom-model"]\ninput = 1.0\noutput = 2.0\ncache_read = 0.1\n',
        encoding="utf-8",
    )
    table = prices.load(tmp_path)
    assert table.price("custom-model") is not None
    assert table.price("claude-opus-5-5") is None
    assert table.price("gemini-2.5-pro") is None
    assert table.price("gpt-5.4") is None
    assert table.source == str(tmp_path / "prices.toml")


@pytest.mark.parametrize("merge_line", ["merge = false", "merge = 1", 'merge = "true"'])
def test_load_merge_requires_strict_bool_true(tmp_path: Path, merge_line: str):
    (tmp_path / "prices.toml").write_text(
        f'[meta]\n{merge_line}\n'
        '[models."custom-model"]\ninput = 1.0\noutput = 2.0\ncache_read = 0.1\n',
        encoding="utf-8",
    )
    table = prices.load(tmp_path)
    assert table.price("custom-model") is not None
    assert table.price("claude-opus-5-5") is None
    assert table.price("gemini-2.5-pro") is None


def test_load_merge_true_overlays_on_shipped_table(tmp_path: Path):
    override = tmp_path / "prices.toml"
    override.write_text(
        '[meta]\nmerge = true\nnote = "custom overlay"\n\n'
        '[models."gemini-2.5-pro"]\ninput = 2.0\noutput = 12.0\ncache_read = 0.5\n\n'
        '[models.gemini-4-neon]\ninput = 1.25\noutput = 10.0\ncache_read = 0.3125\n',
        encoding="utf-8",
    )
    table = prices.load(tmp_path)
    # Shipped models retained
    assert table.price("claude-opus-5-5") is not None
    assert table.price("gpt-5.4") is not None
    assert table.price("gemini-2.5-flash") is not None
    # Overridden model updated
    assert table.price("gemini-2.5-pro") == {
        "input": 2.0, "output": 12.0, "cache_read": 0.5,
        "cache_write_5m": 0.0, "cache_write_1h": 0.0,
    }
    # New model added
    assert table.price("gemini-4-neon") == {
        "input": 1.25, "output": 10.0, "cache_read": 0.3125,
        "cache_write_5m": 0.0, "cache_write_1h": 0.0,
    }
    # Meta merged with override precedence
    assert table.meta["note"] == "custom overlay"
    assert table.meta["merge"] is True
    assert table.meta["as_of"] == "2026-11-03"
    # Source records overlay over shipped file
    assert str(override) in table.source
    assert str(prices.SHIPPED) in table.source
    assert "merged" in table.source


def test_load_invalid_override_returns_empty_table_never_raises(tmp_path: Path):
    (tmp_path / "prices.toml").write_text("[meta\nnot valid toml", encoding="utf-8")
    table = prices.load(tmp_path)
    assert table.models == {}
    assert "unreadable" in table.source


# -- 3. Shipped multi-vendor prices.toml ------------------------------------------------------


def test_shipped_prices_table_covers_anthropic_google_openai_and_omits_previews():
    table = prices.load(Path("/nonexistent-cluster-home-for-shipped-test"))
    # Golden-compatible meta + multi-vendor sources
    desc = table.describe()
    assert desc["as_of"] == "2026-11-03"
    assert set(desc["sources"]) >= {"anthropic", "google", "openai"}

    # Existing Anthropic models intact
    for model in ("claude-fable-5-2", "claude-opus-5-5", "claude-sonnet-5-5",
                  "claude-sonnet-4-6", "claude-haiku-4-5"):
        assert table.price(model) is not None

    # Google Gemini GA list prices
    assert table.price("gemini-2.5-pro") == {
        "input": 1.25, "output": 10.0, "cache_read": 0.3125,
        "cache_write_5m": 0.0, "cache_write_1h": 0.0,
    }
    assert table.price("gemini-2.5-flash") == {
        "input": 0.30, "output": 2.50, "cache_read": 0.03,
        "cache_write_5m": 0.0, "cache_write_1h": 0.0,
    }

    # OpenAI GA Codex / reasoning list prices
    for model in ("gpt-5.4", "gpt-5.3-codex", "gpt-5.2-codex", "gpt-5-codex", "o3", "o4-mini"):
        p = table.price(model)
        assert p is not None, model
        assert p["input"] > 0 and p["output"] > 0 and p["cache_read"] > 0
        assert p["cache_write_5m"] == 0.0 and p["cache_write_1h"] == 0.0

    # Preview / internal models omitted
    assert table.price("gemini-4-neon") is None
    assert table.price("gemini-4-carbon") is None

    # Sanity check estimate calculation for gemini-2.5-pro ($1.25 / $10.00 / $0.3125 per 1M)
    est = prices.estimate({
        "gemini-2.5-pro": {"input": 1_000_000, "output": 1_000_000, "cache_read": 1_000_000,
                           "cache_write": 0},
    }, table)
    assert est == pytest.approx(11.5625)


# -- 4. End-to-end order_cost() and report.render() for priced agy & codex --------------------


def test_priced_agy_order_cost_and_report_display(conn, tmp_path: Path):
    f.order(conn, "o-agy-priced", state="merged", vendor="agy")
    lead_t = f.transcript(
        tmp_path, "agy-lead",
        f.prompt("lead", 11) + f.call("agy-l1", 12, inp=100_000, out=10_000, read=200_000,
                                      w5=0, w1=0, model="gemini-2.5-pro", split=False),
    )
    work_t = f.transcript(
        tmp_path, "agy-work",
        f.prompt("work", 20) + f.call("agy-w1", 21, inp=200_000, out=20_000, read=400_000,
                                      w5=0, w1=0, model="gemini-2.5-pro", split=False),
    )
    f.session(conn, "s-lead", "lead", 11, lead_t, order_id="o-agy-priced", vendor="agy")
    f.session(conn, "s-work", "worker", 20, work_t, order_id="o-agy-priced", task="t-1",
              vendor="agy")
    for sid in ("s-lead", "s-work"):
        assert sessions.record_usage(conn, sid) is not None
    assert subagents.Counter().tick(conn, 100.0)["orders"] == 0

    o = conn.execute("SELECT * FROM orders WHERE order_id = 'o-agy-priced'").fetchone()
    c = ordercost.order_cost(conn, o, prices.load(), {}, now=f.T0 + 100)
    # lead: 0.1*1.25 + 0.01*10 + 0.2*0.3125 = 0.2875
    # work: 0.2*1.25 + 0.02*10 + 0.4*0.3125 = 0.575
    # total: 0.8625
    assert c["usd_by_role"]["lead"]["usd"] == pytest.approx(0.2875)
    assert c["usd_by_role"]["workers"]["usd"] == pytest.approx(0.575)
    assert c["usd_total"] == pytest.approx(0.8625)
    assert "model_unpriced" not in c["known_gaps"]
    assert "cache_write_unsplit" not in c["known_gaps"]
    assert c["subagents_folded"] is True

    r = report.report(conn, "o-agy-priced")
    rendered = report.render(r)
    assert "total ~$0.86" in rendered
    assert "lead $0.29" in rendered
    assert "workers $0.57" in rendered or "workers $0.58" in rendered
    assert "calls priced n/a; subagents folded into parent" in rendered
    spend_line = next(ln for ln in rendered.splitlines() if "cluster lead while" in ln)
    assert "calls" not in spend_line
    assert "~$0.29" in spend_line


def test_priced_codex_order_cost_and_report_display(conn, tmp_path: Path):
    f.order(conn, "o-codex", state="merged", vendor="codex")
    w1_t = f.transcript(
        tmp_path, "codex-w1",
        f.prompt("work", 11) + f.call("cx-1", 12, inp=400_000, out=50_000, read=800_000,
                                      w5=0, w1=0, model="gpt-5-codex", split=False),
    )
    w2_t = f.transcript(
        tmp_path, "codex-w2",
        f.prompt("review", 20) + f.call("cx-2", 21, inp=200_000, out=20_000, read=400_000,
                                        w5=0, w1=0, model="gpt-5.4", split=False),
    )
    f.session(conn, "s-w1", "worker", 11, w1_t, order_id="o-codex", task="t-1", vendor="codex")
    f.session(conn, "s-r1", "reviewer", 20, w2_t, order_id="o-codex", task="t-1", vendor="codex")
    for sid in ("s-w1", "s-r1"):
        assert sessions.record_usage(conn, sid) is not None

    o = conn.execute("SELECT * FROM orders WHERE order_id = 'o-codex'").fetchone()
    c = ordercost.order_cost(conn, o, prices.load(), {}, now=f.T0 + 100)
    # gpt-5-codex: 0.4*1.25 + 0.05*10.0 + 0.8*0.125 = 0.5 + 0.5 + 0.1 = 1.10
    # gpt-5.4:     0.2*2.50 + 0.02*15.0 + 0.4*0.25  = 0.5 + 0.3 + 0.1 = 0.90
    assert c["usd_by_role"]["workers"]["usd"] == pytest.approx(1.10)
    assert c["usd_by_role"]["reviewers"]["usd"] == pytest.approx(0.90)
    assert c["usd_total"] == pytest.approx(2.00)
    assert "model_unpriced" not in c["known_gaps"]

    r = report.report(conn, "o-codex")
    rendered = report.render(r)
    assert "total ~$2.00" in rendered
    assert "workers $1.10" in rendered
    assert "reviewers $0.90" in rendered
    assert "calls priced n/a" in rendered


def test_unpriced_agy_preview_model_keeps_total_na(conn, tmp_path: Path):
    f.order(conn, "o-agy-preview", state="merged", vendor="agy")
    t = f.transcript(
        tmp_path, "agy-prev",
        f.prompt("work", 11) + f.call("agy-p1", 12, inp=100_000, out=10_000, read=200_000,
                                      w5=0, w1=0, model="gemini-4-neon", split=False),
    )
    f.session(conn, "s-w", "worker", 11, t, order_id="o-agy-preview", task="t-1", vendor="agy")
    assert sessions.record_usage(conn, "s-w") is not None

    r = report.report(conn, "o-agy-preview")
    assert r["cost"]["usd_total"] is None
    assert "model_unpriced" in r["cost"]["known_gaps"]
    rendered = report.render(r)
    assert "total n/a" in rendered
    assert "calls priced n/a; subagents folded into parent" in rendered


def test_priced_per_call_false_with_unpriced_lead_shows_na_for_unpriced_lead_part():
    c = {
        "coverage": {"sessions_with_usage": 2, "sessions": 2, "calls_priced": 1, "calls_read": 2},
        "lead_spend": {
            "waiting": {"api_calls": 0, "usd": 0.0, "usd_complete": True},
            "working": {"api_calls": 1, "usd": 0.0, "usd_complete": False},
            "unplaced": {"api_calls": 0, "usd": None},
        },
        "prices_as_of": "2026-11-03", "estimated": False, "usd_total": 0.575,
        "usd_complete": False,
        "usd_by_role": {"lead": {"usd": None, "subagents": 0.0, "sessions": 1},
                        "workers": {"usd": 0.575, "subagents": 0.0, "sessions": 1}},
        "known_gaps": ["model_unpriced"], "subagents_folded": True,
        "wall_s": 10, "held_before_release_s": 0, "paused_usage_limit_s": 0,
        "paused_other_s": 0, "waiting_on_orders_s": 0, "ready_for_main_s": 0, "working_s": 10,
    }
    lines = report._cost_lines(c, per_call=False)
    assert "total ~$0.57" in lines[1] or "total ~$0.58" in lines[1]
    assert "lead -" in lines[1]
    spend = next(ln for ln in lines if "cluster lead while" in ln)
    assert "while working: n/a" in spend and "unplaced n/a" in spend


def test_report_is_safe_on_v4_store_without_experiment_id(tmp_path: Path):
    db_path = tmp_path / "v4.db"
    raw = sqlite3.connect(db_path)
    for stmt in (*schema.V1, *schema.V2, *schema.V3, *schema.V4):
        raw.execute(stmt)
    raw.execute("INSERT INTO meta (key, value) VALUES ('schema_version', '4')")
    raw.execute(
        "INSERT INTO orders (order_id, cluster_id, args_hash, project, repo, kind, title,"
        " brief, ci_timeout_min, default_branch, state, vendor, created_at, updated_at)"
        " VALUES ('o-v4', 'k-v4', 'h', 'p', 'o/r', 'work', 'v4 order', 'b', 45, 'main',"
        " 'merged', 'agy', ?, ?)",
        (f.T0, f.T0 + 10),
    )
    raw.commit()
    raw.close()

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        assert schema.version(conn) == 4
        cols = {r[1] for r in conn.execute("PRAGMA table_info(orders)").fetchall()}
        assert "experiment_id" not in cols
        r = report.report(conn, "o-v4")
        assert r["order_id"] == "o-v4"
        assert r["vendor"] == "agy"
        assert "order o-v4" in report.render(r)
    finally:
        conn.close()
