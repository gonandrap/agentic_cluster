"""#69 review: an agy order's report shows `n/a` where agy's ACP reports nothing (calls
per model call, a price), not a prompt count or `~-`"""

from cluster import report


def _u(calls):
    return {"api_calls": calls, "input": 10, "cache_read": 20, "cache_write": 0,
            "cache_write_5m": 0, "cache_write_1h": 0, "output": 5, "cache_hit_rate": 0.5}


def test_the_calls_cell_is_n_a_without_per_call_usage():
    assert report._usage_cells(_u(3))[0] == "3"
    assert report._usage_cells(_u(3), per_call=False)[0] == "n/a"
    assert report._usage_cells(_u(3), per_call=False)[1:] == report._usage_cells(_u(3))[1:]


def test_an_unpriced_agy_cost_is_n_a():
    c = {"coverage": {"sessions_with_usage": 1, "sessions": 1, "calls_priced": 0,
                      "calls_read": 3},
         "lead_spend": {k: {"api_calls": 0, "usd": None} for k in
                        ("waiting", "working", "unplaced")},
         "prices_as_of": "2026-01-01", "estimated": False, "usd_total": None,
         "usd_complete": False, "usd_by_role": {}, "known_gaps": ["model_unpriced"],
         "wall_s": 1, "held_before_release_s": 0, "paused_usage_limit_s": 0,
         "paused_other_s": 0, "waiting_on_orders_s": 0, "ready_for_main_s": 0,
         "working_s": 1}
    assert "total ~-" in "\n".join(report._cost_lines(c))
    lines = "\n".join(report._cost_lines(c, per_call=False))
    assert "total n/a" in lines and "~-" not in lines.split("\n")[1]


def test_the_lead_spend_and_coverage_lines_are_n_a_too():
    """The real order turn's report still said "while working: 1 calls ~$0.00" and "calls
    priced 0/1" for an agy order"""
    c = {"coverage": {"sessions_with_usage": 1, "sessions": 1, "calls_priced": 0,
                      "calls_read": 1},
         "lead_spend": {k: {"api_calls": 1 if k == "working" else 0, "usd": 0.0} for k in
                        ("waiting", "working", "unplaced")},
         "prices_as_of": "2026-01-01", "estimated": False, "usd_total": None,
         "usd_complete": False, "usd_by_role": {}, "known_gaps": [],
         "wall_s": 1, "held_before_release_s": 0, "paused_usage_limit_s": 0,
         "paused_other_s": 0, "waiting_on_orders_s": 0, "ready_for_main_s": 0,
         "working_s": 1}
    lines = report._cost_lines(c, per_call=False)
    spend = next(x for x in lines if "cluster lead while" in x)
    cov = next(x for x in lines if "coverage" in x)
    assert "$0.00" not in spend and "1 calls" not in spend and "n/a" in spend
    assert "calls priced n/a" in cov
