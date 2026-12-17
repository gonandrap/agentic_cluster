"""Multi-vendor pricing, optional cache-write columns, overlay merge mode, and ordercost
pricing for agy and codex sessions (Decision E8)"""

from pathlib import Path

import costfix as f
import pytest

from cluster import ordercost, prices, sessions, subagents


def test_parse_omitted_cache_write_columns_default_to_zero_and_rejects_invalid():
    raw = {
        "meta": {"as_of": "2026-11-03"},
        "models": {
            "implicit-ok": {"input": 1.25, "output": 10.0, "cache_read": 0.3125},
            "partial-cw": {"input": 1.0, "output": 2.0, "cache_read": 0.1, "cache_write_5m": 1.25},
            "missing-req": {"input": 1.0, "output": 2.0},
            "bool-input": {"input": True, "output": 2.0, "cache_read": 0.1},
            "neg-read": {"input": 1.0, "output": 2.0, "cache_read": -0.1},
            "neg-cw5": {"input": 1.0, "output": 2.0, "cache_read": 0.1, "cache_write_5m": -1.0},
            "bool-cw1": {"input": 1.0, "output": 2.0, "cache_read": 0.1, "cache_write_1h": False},
            "str-cw5": {"input": 1.0, "output": 2.0, "cache_read": 0.1, "cache_write_5m": "bad"},
            "inf-out": {"input": 1.0, "output": float("inf"), "cache_read": 0.1},
            "nan-in": {"input": float("nan"), "output": 2.0, "cache_read": 0.1},
        },
    }
    table = prices.parse(raw, "mem")
    assert table.price("implicit-ok") == {
        "input": 1.25, "output": 10.0, "cache_read": 0.3125,
        "cache_write_5m": 0.0, "cache_write_1h": 0.0,
    }
    assert table.price("partial-cw") == {
        "input": 1.0, "output": 2.0, "cache_read": 0.1,
        "cache_write_5m": 1.25, "cache_write_1h": 0.0,
    }
    for bad in ("missing-req", "bool-input", "neg-read", "neg-cw5", "bool-cw1", "str-cw5",
                "inf-out", "nan-in"):
        assert table.price(bad) is None, bad


def test_model_cost_still_requires_cache_write_split_for_anthropic():
    table = prices.load()
    opus = table.price("claude-opus-5-5")
    assert opus is not None
    # Split present -> priced
    split = {"input": 1_000_000, "output": 0, "cache_read": 0, "cache_write": 1_000_000,
             "cache_write_5m": 1_000_000, "cache_write_1h": 0, "cache_write_unsplit": 0}
    assert prices.model_cost(split, opus) == pytest.approx(9.0)
    # cache_write > 0 lacking w5/w1 -> None
    missing_split = {"input": 1_000_000, "output": 0, "cache_read": 0, "cache_write": 100}
    assert prices.model_cost(missing_split, opus) is None
    # cache_write_unsplit > 0 -> None
    unsplit = {**split, "cache_write_unsplit": 100}
    assert prices.model_cost(unsplit, opus) is None
    # Also holds for implicit-cache models if unsplit cache writes somehow appear
    gem = table.price("gemini-2.5-pro")
    assert gem is not None
    assert prices.model_cost(missing_split, gem) is None
    assert prices.model_cost(unsplit, gem) is None


def test_shipped_prices_toml_covers_ga_gemini_and_openai_and_omits_preview_models():
    table = prices.load(Path("/nonexistent-cluster-home-for-shipped-test"))
    # Existing Anthropic Claude entries intact
    assert table.price("claude-opus-5-5") is not None
    assert table.price("claude-sonnet-4-6") is not None
    assert table.price("claude-haiku-4-5") is not None
    # GA Gemini models
    assert table.price("gemini-2.5-pro") == {
        "input": 1.25, "output": 10.0, "cache_read": 0.3125,
        "cache_write_5m": 0.0, "cache_write_1h": 0.0,
    }
    flash = table.price("gemini-2.5-flash")
    assert flash is not None and flash["input"] > 0 and flash["output"] > 0
    assert flash["cache_write_5m"] == 0.0 and flash["cache_write_1h"] == 0.0
    # GA OpenAI models
    for model in ("gpt-5.4", "gpt-5.3-codex", "gpt-5.2-codex", "gpt-5-codex", "o3", "o4-mini"):
        row = table.price(model)
        assert row is not None, model
        assert row["input"] > 0 and row["output"] > 0 and row["cache_read"] >= 0
        assert row["cache_write_5m"] == 0.0 and row["cache_write_1h"] == 0.0
    # Preview/internal models without published list prices are omitted ("never a guess")
    assert table.price("gemini-4-neon") is None
    assert table.price("gemini-4-carbon") is None
    # Pricing calculation check on gemini-2.5-pro
    counts = {"input": 1_000_000, "output": 500_000, "cache_read": 2_000_000, "cache_write": 0}
    assert prices.estimate({"gemini-2.5-pro": counts}, table) == pytest.approx(
        1.25 + 5.0 + 0.625)


def test_override_whole_table_replacement_vs_merge_overlay(tmp_path):
    # Default: whole-table replacement
    replace_home = tmp_path / "replace"
    replace_home.mkdir()
    (replace_home / "prices.toml").write_text(
        '[meta]\nas_of = "2030-01-01"\n'
        '[models.custom-only]\ninput = 1.0\noutput = 2.0\ncache_read = 0.1\n',
        encoding="utf-8",
    )
    replaced = prices.load(replace_home)
    assert replaced.price("custom-only") is not None
    assert replaced.price("claude-opus-5-5") is None
    assert replaced.price("gemini-2.5-pro") is None
    assert replaced.describe()["as_of"] == "2030-01-01"

    # Overlay merge mode: [meta] merge = true
    merge_home = tmp_path / "merge"
    merge_home.mkdir()
    (merge_home / "prices.toml").write_text(
        '[meta]\nmerge = true\nnote = "local yardstick overlay"\n'
        '[models.gemini-4-neon]\ninput = 1.25\noutput = 10.0\ncache_read = 0.3125\n'
        '[models."gemini-2.5-pro"]\ninput = 2.0\noutput = 12.0\ncache_read = 0.5\n',
        encoding="utf-8",
    )
    merged = prices.load(merge_home)
    # Adds new model
    assert merged.price("gemini-4-neon") == {
        "input": 1.25, "output": 10.0, "cache_read": 0.3125,
        "cache_write_5m": 0.0, "cache_write_1h": 0.0,
    }
    # Overrides matching shipped model
    assert merged.price("gemini-2.5-pro") == {
        "input": 2.0, "output": 12.0, "cache_read": 0.5,
        "cache_write_5m": 0.0, "cache_write_1h": 0.0,
    }
    # Preserves other shipped models across all vendors
    assert merged.price("claude-opus-5-5") is not None
    assert merged.price("gemini-2.5-flash") is not None
    assert merged.price("gpt-5.3-codex") is not None
    # Merges meta cleanly and sets a clear source string
    desc = merged.describe()
    assert desc["as_of"] == "2026-11-03"
    assert desc["note"] == "local yardstick overlay"
    assert "merged over" in desc["file"]
    assert str(merge_home / "prices.toml") in desc["file"]
    assert str(prices.SHIPPED) in desc["file"]


def test_order_cost_prices_agy_and_codex_sessions(conn, tmp_path):
    table = prices.load(Path("/nonexistent-cluster-home-for-shipped-test"))

    # Priced agy order on gemini-2.5-pro (implicit cache: w5=0, w1=0)
    f.order(conn, "o-agy", state="merged", vendor="agy")
    t_agy = f.transcript(
        tmp_path, "agy-w",
        f.prompt("go", 1) + f.call("agy-1", 2, inp=1_000_000, out=100_000, read=1_000_000,
                                   w5=0, w1=0, model="gemini-2.5-pro", split=False),
    )
    f.session(conn, "s-agy", "worker", 1, t_agy, order_id="o-agy", task="t-1", vendor="agy")
    assert sessions.record_usage(conn, "s-agy") is not None
    o_agy = conn.execute("SELECT * FROM orders WHERE order_id = 'o-agy'").fetchone()
    c_agy = ordercost.order_cost(conn, o_agy, table, {})
    assert c_agy["usd_total"] == pytest.approx(1.25 + 1.0 + 0.3125)
    assert c_agy["usd_cluster"] == pytest.approx(2.5625)
    assert c_agy["subagents_folded"] is True
    assert "model_unpriced" not in c_agy["known_gaps"]

    # Priced codex order on gpt-5.3-codex (implicit cache: w5=0, w1=0)
    f.order(conn, "o-codex", state="merged", vendor="codex")
    t_codex = f.transcript(
        tmp_path, "codex-w",
        f.prompt("go", 1) + f.call("codex-1", 2, inp=1_000_000, out=100_000, read=1_000_000,
                                   w5=0, w1=0, model="gpt-5.3-codex", split=False),
    )
    f.session(conn, "s-codex", "worker", 1, t_codex, order_id="o-codex", task="t-1",
              vendor="codex")
    assert sessions.record_usage(conn, "s-codex") is not None
    subagents.Counter().tick(conn, 100.0)
    o_codex = conn.execute("SELECT * FROM orders WHERE order_id = 'o-codex'").fetchone()
    c_codex = ordercost.order_cost(conn, o_codex, table, {})
    assert c_codex["usd_total"] == pytest.approx(1.75 + 1.4 + 0.175)
    assert c_codex["usd_cluster"] == pytest.approx(3.325)
    assert "subagents_folded" not in c_codex
    assert "model_unpriced" not in c_codex["known_gaps"]
