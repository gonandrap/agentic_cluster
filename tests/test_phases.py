"""An order's life split into phases, net of paused time (`phases`, `cost.phases` of `cluster
report`): the CI-red repair of the PR to the default branch timed, review and repair times net
of pauses, the partition identity, the edge cases, and the aggregates of `report --orders`.
Hand-written event sequences only (`costfix`)"""

import json
import random
from typing import Any

import costfix as f
import pytest

from cluster import db, ordercost, orderwait, phases, prices, report
from cluster.cli import main
from cluster.machines import CLUSTER

T0 = f.T0


def _states(conn, *moves: tuple[float, str, str, str], oid: str = "o-1") -> None:
    for t, a, b, reason in moves:
        f.ev(conn, "cluster_state", t, order_id=oid, **{"from": a, "to": b, "reason": reason})


def _hold(conn, t: float, state: str, on: bool, reason: str = "client_pause",
          oid: str = "o-1") -> None:
    f.ev(conn, "cluster_state", t, order_id=oid,
         **{"from": state, "to": state, "reason": reason, "held": on})


def _review(conn, cid: str, sid: str, pr: int, verdict: str, start: float, at: float,
            oid: str = "o-1") -> None:
    """A reviewer spawned at `start` that gave `verdict` on PR `pr` at `at`"""
    f.session(conn, sid, "reviewer", start, None, order_id=oid, task=f"t-{pr}")
    with db.write(conn):
        conn.execute("INSERT INTO commands (command_id, verb, issuer, order_id, mode, args,"
                     " args_hash, state, created_at, applied_at) VALUES (?, 'review', ?, ?,"
                     " 'S', ?, 'h', 'applied', ?, ?)",
                     (cid, sid, oid, json.dumps({"pr": pr, "verdict": verdict}), T0 + at,
                      T0 + at))


def _pr(conn, number: int, opened: float, oid: str = "o-1") -> None:
    with db.write(conn):
        conn.execute("INSERT INTO prs (order_id, number, task_id, base, state, created_at,"
                     " updated_at) VALUES (?, ?, ?, 'cluster/k', 'merged', ?, ?)",
                     (oid, number, f"t-{number}", T0 + opened, T0 + opened))


def _cost(conn, now: float, oid: str = "o-1") -> dict[str, Any]:
    with db.read(conn):
        o = conn.execute("SELECT * FROM orders WHERE order_id = ?", (oid,)).fetchone()
        return ordercost.order_cost(conn, o, prices.load(), {}, T0 + now)


def _set_state(conn, state: str, oid: str = "o-1") -> None:
    with db.write(conn):
        conn.execute("UPDATE orders SET state = ? WHERE order_id = ?", (state, oid))


def _main(v: dict[str, Any]) -> dict[str, Any]:
    """A phase's own fields, its additive sub-parts left out (`phases.SUBPARTS`)"""
    return {k: v[k] for k in ("net_s", "paused_s", "reason") if k in v}


def _balanced(ph: dict[str, Any]) -> None:
    rc = ph["reconciliation"]
    assert rc["balanced"] is True, rc
    nets = sum(ph[k]["net_s"] for k in phases.PHASES if ph[k]["net_s"] is not None)
    assert nets + ph["paused_s"] + rc["unplaced_s"] == pytest.approx(ph["wall_s"], abs=1.0)
    for k in phases.PHASES:
        for x in (ph[k]["net_s"], ph[k]["paused_s"]):
            assert x is None or x >= 0, (k, ph[k])


BUILD = ((10, "held", "starting", "release"), (12, "starting", "running", "started"))


# -- 1. the two live cases, failing first on main ----------------------------------------------


def test_a_ci_red_repair_of_the_final_pr_is_timed_not_zero(conn, cli, capsys):
    """Live case 1: the PR to main turned red, the order went back to `running` and a worker
    fixed it. The review repair stays 0 (no review failed); the CI repair is its own figure"""
    f.order(conn, "o-1", state="merged", main_pr=20)
    _states(conn, *BUILD, (300, "running", "finishing", "complete"),
            (400, "finishing", "running", "ci_red"),
            (1000, "running", "finishing", "complete"),
            (1100, "finishing", "ready_for_main", "green"),
            (1500, "ready_for_main", "merged", "merged"))
    _pr(conn, 11, 50)
    _review(conn, "c1", "s-r1", 11, "pass", 60, 120)
    code, r = cli("report", "--order", "o-1")
    assert code == 0, r
    assert r["totals"]["repair_time_s"] == 0  # the review repair, as it always was
    ph = r["cost"]["phases"]
    assert ph["ci_repair"] == {"net_s": 600.0, "paused_s": 0.0}
    assert (ph["ci_repairs"], ph["ci_repairs_completed"]) == (1, 1)
    assert ph["ci_repair_spans"] == [{"since": T0 + 400, "until": T0 + 1000, "net_s": 600.0,
                                      "paused_s": 0.0, "outcome": "repaired"}]
    assert ph["review_repair"]["net_s"] == 0
    assert ph["finishing"]["net_s"] == 100 + 100  # 300 -> 400 and 1000 -> 1100
    assert ph["review"]["net_s"] == 60
    assert ph["work"]["net_s"] == (300 - 12) - 60 + 2  # starting 10 -> 12 is work too
    assert ph["waiting_for_merge"]["net_s"] == 400
    _balanced(ph)
    capsys.readouterr()
    assert main(["report", "--order", "o-1"]) == 0
    text = capsys.readouterr().out
    assert "CI repair" in text and "CI repairs (PR to the default branch red): 1" in text


def test_a_review_with_a_75_minute_pause_inside_is_reported_net(conn, cli, capsys):
    """Live case 2: 77.7 minutes of review, about 75 of them a usage-limit pause. The gross
    figure keeps its meaning; the net one and the paused part are reported next to it"""
    f.order(conn, "o-1", state="merged", main_pr=20)
    start, verdict = 1000.0, 1000.0 + 77.7 * 60
    _states(conn, *BUILD, (1060, "running", "paused", "usage_limit"),
            (1060 + 75 * 60, "paused", "running", "usage_limit_reset"),
            (6000, "running", "finishing", "complete"),
            (6100, "finishing", "ready_for_main", "green"),
            (6200, "ready_for_main", "merged", "merged"))
    _pr(conn, 11, 900)
    _review(conn, "c1", "s-r1", 11, "pass", start, verdict)
    code, r = cli("report", "--order", "o-1")
    assert code == 0
    [p11] = [p for p in r["prs"] if p["number"] == 11]
    assert p11["review_time_s"] == pytest.approx(77.7 * 60)  # gross: unchanged
    assert p11["review_time_paused_s"] == pytest.approx(75 * 60)
    assert p11["review_time_net_s"] == pytest.approx(2.7 * 60)
    t = r["totals"]
    assert t["review_time_net_s"] == pytest.approx(2.7 * 60)
    assert t["review_time_paused_s"] == pytest.approx(75 * 60)
    ph = r["cost"]["phases"]
    assert ph["review"]["net_s"] == pytest.approx(162.0)
    assert ph["review"]["paused_s"] == pytest.approx(4500.0)
    assert ph["paused_s"] == ph["paused_usage_limit_s"] == 4500
    _balanced(ph)
    capsys.readouterr()
    assert main(["report", "--order", "o-1"]) == 0
    text = capsys.readouterr().out
    assert "net of pauses: review time 2m (paused 1h15)" in text


# -- 2. edge cases ----------------------------------------------------------------------------


def test_a_pause_that_starts_in_one_phase_and_ends_in_another(conn):
    """Paused from inside a review into work; held in place at finishing into the wait for
    the merge: each phase gets its own paused part"""
    f.order(conn, "o-1", state="merged", main_pr=20)
    _pr(conn, 11, 50)
    _review(conn, "c1", "s-r1", 11, "pass", 100, 200)
    _states(conn, *BUILD, (150, "running", "paused", "usage_limit"),
            (300, "paused", "running", "usage_limit_reset"),
            (340, "running", "finishing", "complete"))
    _hold(conn, 350, "finishing", True)
    _states(conn, (400, "finishing", "ready_for_main", "green"))
    _hold(conn, 450, "ready_for_main", False)
    _states(conn, (500, "ready_for_main", "merged", "merged"))
    ph = _cost(conn, 600)["phases"]
    assert _main(ph["review"]) == {"net_s": 50.0, "paused_s": 50.0}
    assert _main(ph["work"]) == {"net_s": (100 - 12) + 2 + 40, "paused_s": 100.0}
    assert ph["finishing"] == {"net_s": 10.0, "paused_s": 50.0}
    assert ph["waiting_for_merge"] == {"net_s": 50.0, "paused_s": 50.0}
    assert ph["paused_s"] == 250 and ph["paused_usage_limit_s"] == 150
    _balanced(ph)


def test_nested_and_repeated_pauses_count_each_second_once(conn):
    f.order(conn, "o-1", state="merged")
    _states(conn, *BUILD, (100, "running", "paused", "usage_limit"))
    _hold(conn, 120, "paused", True, reason="client_pause")  # the client takes it over
    _states(conn, (150, "paused", "running", "resume"),
            (200, "running", "paused", "client_pause"),
            (230, "paused", "running", "resume"))
    _hold(conn, 240, "running", True)
    _hold(conn, 250, "running", True)  # again, same reason: still one pause
    _hold(conn, 260, "running", False)
    _states(conn, (300, "running", "merged", "merged"))
    c = _cost(conn, 400)
    ph = c["phases"]
    assert ph["paused_s"] == 50 + 30 + 20
    assert (ph["paused_usage_limit_s"], ph["paused_other_s"]) == (20, 80)
    assert ph["paused_s"] == c["paused_usage_limit_s"] + c["paused_other_s"]
    assert _main(ph["work"]) == {"net_s": 300 - 10 - 100, "paused_s": 100.0}
    _balanced(ph)


def test_an_order_still_paused_now(conn):
    f.order(conn, "o-1", state="paused")
    _states(conn, *BUILD, (100, "running", "paused", "usage_limit"))
    ph = _cost(conn, 1000)["phases"]
    assert ph["open"] is True and ph["wall_s"] == 1000
    assert _main(ph["work"]) == {"net_s": 90.0, "paused_s": 900.0}
    assert ph["paused_s"] == 900
    _balanced(ph)


def test_an_order_cancelled_mid_ci_repair(conn):
    f.order(conn, "o-1", state="cancelled", main_pr=20)
    _states(conn, *BUILD, (300, "running", "finishing", "complete"),
            (400, "finishing", "running", "ci_red"),
            (500, "running", "paused", "client_pause"),
            (600, "paused", "running", "resume"),
            (700, "running", "cancelled", "cancel"))
    ph = _cost(conn, 900)["phases"]
    assert ph["ci_repair"] == {"net_s": 200.0, "paused_s": 100.0}
    assert (ph["ci_repairs"], ph["ci_repairs_completed"]) == (1, 0)
    assert ph["ci_repair_spans"][0]["outcome"] == "cancelled"
    assert ph["wall_s"] == 700 and ph["open"] is False
    _balanced(ph)


def test_a_ci_red_with_no_repair_after_it_and_one_still_under_way(conn):
    """Red, then the order failed at once: counted, its few seconds timed, not completed. On
    a running order, a red PR not repaired yet runs to now"""
    f.order(conn, "o-1", state="failed", main_pr=20)
    _states(conn, *BUILD, (300, "running", "finishing", "complete"),
            (400, "finishing", "running", "ci_red"), (401, "running", "failed", "lead_lost"))
    ph = _cost(conn, 900)["phases"]
    assert ph["ci_repair"]["net_s"] == 1 and ph["ci_repair_spans"][0]["outcome"] == "failed"
    assert ph["ci_repairs_completed"] == 0
    _balanced(ph)
    f.order(conn, "o-2", state="running", main_pr=21)
    _states(conn, *BUILD, (300, "running", "finishing", "complete"),
            (400, "finishing", "running", "ci_red"), oid="o-2")
    ph = _cost(conn, 900, "o-2")["phases"]
    assert ph["ci_repair"]["net_s"] == 500 and ph["ci_repair_spans"][0]["outcome"] == "open"
    _balanced(ph)


def test_several_ci_red_repairs_are_summed_and_counted(conn):
    f.order(conn, "o-1", state="merged", main_pr=20)
    _states(conn, *BUILD, (100, "running", "finishing", "complete"),
            (110, "finishing", "running", "ci_red"),
            (210, "running", "finishing", "complete"),
            (220, "finishing", "running", "ci_red"),
            (250, "running", "paused", "usage_limit"),
            (270, "paused", "running", "usage_limit_reset"),
            (520, "running", "finishing", "complete"),
            (530, "finishing", "running", "dependency_failed"),  # not a CI repair
            (560, "running", "finishing", "complete"),
            (570, "finishing", "ready_for_main", "green"),
            (600, "ready_for_main", "merged", "merged"))
    ph = _cost(conn, 700)["phases"]
    assert (ph["ci_repairs"], ph["ci_repairs_completed"]) == (2, 2)
    assert ph["ci_repair"] == {"net_s": 100 + 280, "paused_s": 20.0}
    assert [x["net_s"] for x in ph["ci_repair_spans"]] == [100, 280]
    assert ph["work"]["net_s"] == (100 - 10) + 30
    _balanced(ph)


def test_orders_from_before_the_events_existed_are_null_with_a_reason(conn):
    """No `cluster_state` event at all; a review whose start is unknown; a move back to
    `running` with no reason: null and why, never 0, their time unplaced"""
    f.order(conn, "o-1", state="merged")
    with db.write(conn):
        conn.execute("UPDATE orders SET updated_at = ? WHERE order_id = 'o-1'", (T0 + 500,))
    ph = _cost(conn, 900)["phases"]
    assert ph["held"] == {"net_s": 10.0, "paused_s": 0.0}
    for k in ("work", "review", "review_repair", "ci_repair", "finishing",
              "waiting_for_merge"):
        assert _main(ph[k]) == {"net_s": None, "paused_s": None, "reason": "no_state_events"}
        assert all(ph[k][x] is None for x in phases.SUBPARTS.get(k, ()))  # null as the phase
    assert ph["complete"] is False and ph["reconciliation"]["unplaced_s"] == 490
    _balanced(ph)

    f.order(conn, "o-2", state="merged")
    _states(conn, *BUILD, (300, "running", "finishing", "complete"),
            (500, "finishing", "merged", "merged"), oid="o-2")
    _pr(conn, 11, 20, oid="o-2")
    with db.write(conn):  # a verdict whose reviewer left no trace of its start
        conn.execute("INSERT INTO commands (command_id, verb, issuer, order_id, mode, args,"
                     " args_hash, state, created_at, applied_at) VALUES ('c9', 'review',"
                     " 's-gone', 'o-2', 'S', ?, 'h', 'applied', ?, ?)",
                     (json.dumps({"pr": 11, "verdict": "pass"}), T0 + 100, T0 + 100))
    ph = _cost(conn, 900, "o-2")["phases"]
    for k in phases.RUNNING:
        assert ph[k]["net_s"] is None and ph[k]["reason"] == "review_start_unknown"
    assert ph["finishing"]["net_s"] == 200
    assert ph["reconciliation"]["unplaced_s"] == 300 - 10
    _balanced(ph)


def test_a_move_back_to_running_with_no_reason_is_counted_not_a_null_ci_repair(conn):
    """The attributable CI repairs are still timed; the unattributed move is counted and its
    span unplaced"""
    f.order(conn, "o-1", state="merged", main_pr=20)
    _states(conn, *BUILD, (100, "running", "finishing", "complete"),
            (110, "finishing", "running", None),  # type: ignore[arg-type]
            (200, "running", "finishing", "complete"),
            (210, "finishing", "running", "ci_red"),
            (300, "running", "finishing", "complete"),
            (310, "finishing", "ready_for_main", "green"),
            (400, "ready_for_main", "merged", "merged"))
    ph = _cost(conn, 900)["phases"]
    assert ph["ci_repair"] == {"net_s": 90.0, "paused_s": 0.0}
    assert (ph["ci_repairs"], ph["ci_unattributed_moves"]) == (1, 1)
    assert ph["reconciliation"]["unplaced_s"] == 90 and ph["complete"] is False
    _balanced(ph)


def test_clock_skew_never_makes_a_duration_negative_and_the_old_fields_keep_main_values(conn):
    """Events committed later but stamped earlier (the queue stamps a move with its tick's
    start): the phases read each at the latest earlier time; the order cost's older fields
    keep main's values (raw times), and the difference is reported, not hidden"""
    f.order(conn, "o-1", state="merged", main_pr=20)
    _states(conn, *BUILD, (300, "running", "finishing", "complete"),
            (290, "finishing", "running", "ci_red"),  # stamped before the move it follows
            (280, "running", "paused", "usage_limit"),
            (500, "paused", "running", "usage_limit_reset"),
            (450, "running", "finishing", "complete"),
            (700, "finishing", "ready_for_main", "green"),
            (650, "ready_for_main", "merged", "merged"))
    c = _cost(conn, 900)
    ph = c["phases"]
    _balanced(ph)
    assert ph["ci_repair"]["net_s"] == 0 and ph["ci_repair"]["paused_s"] == 200
    assert all(x["net_s"] >= 0 and x["paused_s"] >= 0 for x in ph["ci_repair_spans"])
    assert (c["wall_s"], c["paused_usage_limit_s"], c["working_s"]) == (650, 220, 420)
    assert ph["wall_s"] == 700
    rc = ph["reconciliation"]
    assert rc["vs_cost_fields"]["wall_s"] == {"phases": 700, "cost": 650, "difference_s": 50}
    assert rc["vs_cost_fields"]["paused_s"]["difference_s"] == -20
    assert rc["agrees_with_cost_fields"] is False


#: main's values of the order cost's time fields and of the supervisor's pause helpers for
#: these sequences (computed on main's code, hard-coded): this change must not move them.
#: `(t, from, to, reason, held)`; `skew_hold` shows main's reversed spans on skewed holds,
#: frozen as they are (a follow-up, not this change)
LEGACY = {
    "skew": ([(10, "held", "starting", "release", None),
              (12, "starting", "running", "started", None),
              (300, "running", "finishing", "complete", None),
              (290, "finishing", "running", "ci_red", None),
              (280, "running", "paused", "usage_limit", None),
              (500, "paused", "running", "usage_limit_reset", None),
              (450, "running", "finishing", "complete", None),
              (700, "finishing", "ready_for_main", "green", None),
              (650, "ready_for_main", "merged", "merged", None)],
             {"wall_s": 650.0, "ended_at": 650.0, "held_before_release_s": 10.0,
              "paused_usage_limit_s": 220.0, "paused_other_s": 0, "waiting_on_orders_s": 0,
              "ready_for_main_s": 0, "working_s": 420.0, "pauses": [[280.0, 500.0]],
              "unpaused": 680.0, "last_unpaused": 500.0}),
    "nested": ([(10, "held", "starting", "release", None),
                (12, "starting", "running", "started", None),
                (100, "running", "paused", "usage_limit", None),
                (120, "paused", "paused", "client_pause", True),
                (150, "paused", "running", "resume", None),
                (200, "running", "paused", "client_pause", None),
                (230, "paused", "running", "resume", None),
                (240, "running", "running", "client_pause", True),
                (260, "running", "running", "client_pause", False),
                (300, "running", "merged", "merged", None)],
               {"wall_s": 300.0, "ended_at": 300.0, "held_before_release_s": 10.0,
                "paused_usage_limit_s": 20.0, "paused_other_s": 80.0,
                "waiting_on_orders_s": 0, "ready_for_main_s": 0, "working_s": 190.0,
                "pauses": [[100.0, 150.0], [200.0, 230.0], [240.0, 260.0]],
                "unpaused": 800.0, "last_unpaused": 260.0}),
    "skew_hold": ([(10, "held", "starting", "release", None),
                   (12, "starting", "running", "started", None),
                   (200, "running", "running", "client_pause", True),
                   (150, "running", "running", "client_pause", False),
                   (400, "running", "paused", "usage_limit", None),
                   (380, "paused", "running", "usage_limit_reset", None),
                   (600, "running", "cancelled", "cancel", None)],
                  {"wall_s": 600.0, "ended_at": 600.0, "held_before_release_s": 10.0,
                   "paused_usage_limit_s": 0, "paused_other_s": 0, "waiting_on_orders_s": 0,
                   "ready_for_main_s": 0, "working_s": 590.0,
                   "pauses": [[200.0, 150.0], [400.0, 380.0]], "unpaused": 900.0,
                   "last_unpaused": 380.0}),
}


@pytest.mark.parametrize("name", sorted(LEGACY))
def test_old_fields_and_supervisor_helpers_keep_main_values(conn, name):
    seq, want = LEGACY[name]
    oid = f"o-{name}"
    f.order(conn, oid, state="cancelled" if name == "skew_hold" else "merged")
    for t, a, b, r, held in seq:
        extra = {} if held is None else {"held": held}
        f.ev(conn, "cluster_state", t, order_id=oid, **{"from": a, "to": b, "reason": r,
                                                       **extra})
    c = _cost(conn, 900, oid)
    got = {k: (c[k] - T0 if k == "ended_at" else c[k]) for k in want
           if k not in ("pauses", "unpaused", "last_unpaused")}
    with db.read(conn):
        got["pauses"] = [[x - T0, y - T0] for x, y in orderwait.pauses(conn, oid, T0 + 900)]
        got["unpaused"] = orderwait.unpaused(conn, oid, T0, T0 + 900)
        last = orderwait.last_unpaused(conn, oid, T0 + 900)
        got["last_unpaused"] = None if last is None else last - T0
    assert got == want
    _balanced(c["phases"])


def test_a_ci_red_window_starting_after_the_end_is_empty_not_reversed():
    evs = [(10.0, {"from": "held", "to": "starting"}),
           (12.0, {"from": "starting", "to": "running"}),
           (100.0, {"from": "running", "to": "finishing"}),
           (900.0, {"from": "finishing", "to": "running", "reason": "ci_red"})]
    ph = phases.partition(pushed=0.0, end=800.0, released=10.0, open_=False, evs=evs,
                          pauses=[], waits=[], reviews={})
    [span] = ph["ci_repair_spans"]
    assert span["since"] == span["until"] == 800 and span["net_s"] == 0
    _balanced(ph)


def test_ci_repair_wins_over_a_review_repair_at_the_same_time(conn, cli):
    """A review failed while the PR to main was red: the PR's own `repair_time_net_s` counts
    its fail -> next review, the order's phases give that time to `ci_repair` (one phase per
    second); both rules are documented on both fields"""
    f.order(conn, "o-1", state="merged", main_pr=20)
    _states(conn, *BUILD, (100, "running", "finishing", "complete"),
            (110, "finishing", "running", "ci_red"),
            (700, "running", "finishing", "complete"),
            (710, "finishing", "ready_for_main", "green"),
            (800, "ready_for_main", "merged", "merged"))
    _pr(conn, 11, 120)
    _review(conn, "c1", "s-r1", 11, "fail", 130, 150)
    _review(conn, "c2", "s-r2", 11, "pass", 600, 650)
    code, r = cli("report", "--order", "o-1")
    assert code == 0
    [p11] = [p for p in r["prs"] if p["number"] == 11]
    assert p11["repair_time_net_s"] == 450
    ph = r["cost"]["phases"]
    assert ph["review_repair"]["net_s"] == 0 and ph["review"]["net_s"] == 0
    assert ph["ci_repair"]["net_s"] == 590
    _balanced(ph)


def test_partition_is_one_pass_over_its_boundaries():
    """A size bound, not a clock: the pass's steps grow linearly with the events"""
    def run(n: int) -> int:
        evs: list[tuple[float, dict]] = [(10.0, {"from": "held", "to": "starting"}),
                                         (11.0, {"from": "starting", "to": "running"})]
        t = 11.0
        for _ in range(n):
            evs.append((t + 1, {"from": "running", "to": "paused", "reason": "usage_limit"}))
            evs.append((t + 2, {"from": "paused", "to": "running", "reason": "x"}))
            evs.append((t + 3, {"from": "running", "to": "finishing", "reason": "complete"}))
            evs.append((t + 4, {"from": "finishing", "to": "running", "reason": "ci_red"}))
            t += 5
        reviews = {i: [{"started_at": 12.0 + 5 * i, "verdict_at": 14.0 + 5 * i,
                        "verdict": "fail"},
                       {"started_at": 15.0 + 5 * i, "verdict_at": 16.0 + 5 * i,
                        "verdict": "pass"}] for i in range(n)}
        pauses = ordercost.pause_spans(evs, t + 10)
        phases.partition(pushed=0.0, end=t + 10, released=10.0, open_=True, evs=evs,
                         pauses=pauses, waits=[], reviews=reviews)
        return phases.OPS[0]

    small, big = run(1000), run(4000)
    assert big <= 30 * 4000 * 4  # a constant per event
    assert big <= 4.5 * small  # linear, not quadratic (which would be 16x)


# -- 3. the partition, on random event sequences ----------------------------------------------


def _random_order(conn, rng: random.Random, oid: str) -> tuple[float, bool]:
    """A random legal life of `oid` (pauses, holds in place, CI-red repairs, waits on other
    orders, reviews, clock skew); returns the `now` to report at"""
    f.order(conn, oid, main_pr=20)
    t, state = 10.0, "starting"
    _states(conn, (t, "held", "starting", "release"), oid=oid)
    held = False
    skewed = False
    mono = t
    finishing_spans: list[tuple[float, float]] = []
    fin_since: float | None = None
    reasons = {("finishing", "running"): ["ci_red", "ci_red", "dependency_failed"],
               ("running", "paused"): ["usage_limit", "client_pause"],
               ("ready_for_main", "running"): ["feedback_review"]}
    for _ in range(rng.randint(1, 25)):
        t += rng.choice([0.0, rng.uniform(1, 400)]) - (rng.uniform(0, 30) if rng.random() < .1
                                                         else 0.0)
        if state != "paused" and rng.random() < 0.15:
            held = not held
            _hold(conn, t, state, held, reason=rng.choice(["client_pause", "usage_limit"]),
                  oid=oid)
            skewed = skewed or t < mono
            mono = max(mono, t)
            continue
        nxt = sorted(CLUSTER.moves[state])
        if rng.random() < 0.8:  # mostly live on
            nxt = [s for s in nxt if s not in CLUSTER.terminal] or nxt
        to = rng.choice(nxt)
        reason = rng.choice(reasons.get((state, to), ["x"]))
        _states(conn, (t, state, to, reason), oid=oid)
        skewed = skewed or t < mono
        mono = max(mono, t)  # as the store reads it (`orderwait.state_events`)
        if to == "finishing":
            fin_since = mono
        elif state == "finishing" and fin_since is not None:
            finishing_spans.append((fin_since, mono))
            fin_since = None
        state = to
        if to in CLUSTER.terminal:
            break
    now = mono + rng.uniform(0, 500)
    if fin_since is not None:
        finishing_spans.append((fin_since, now))
    _set_state(conn, state, oid)
    with db.write(conn):
        conn.execute("UPDATE orders SET updated_at = ? WHERE order_id = ?", (T0 + t, oid))
    for a, b in finishing_spans:  # waits on other orders, recorded as the queue ends them
        if b > a and rng.random() < 0.6:
            since = rng.uniform(a, b)
            until = rng.uniform(since, b)
            waited = orderwait.unpaused(conn, oid, T0 + since, T0 + until)
            f.ev(conn, "order_wait", until, order_id=oid, phase="ended", since=T0 + since,
                 until=T0 + until, waited_s=round(waited, 1),
                 paused_s=round(until - since - waited, 1), edges=[], on=[], reason="x")
    for n in range(rng.randint(0, 3)):  # PRs and their reviews, anywhere in the life
        _pr(conn, 30 + n, rng.uniform(10, now), oid=oid)
        at = rng.uniform(10, now)
        for k in range(rng.randint(0, 3)):
            start = at + rng.uniform(0, 200)
            at = start + rng.uniform(0, 300)
            _review(conn, f"{oid}-c{n}-{k}", f"{oid}-r{n}-{k}", 30 + n,
                    rng.choice(["pass", "fail"]), start, at, oid=oid)
    return now, skewed


@pytest.mark.parametrize("seed", range(120))
def test_phases_partition_the_order_life_and_agree_with_the_order_cost(conn, seed):
    """The identity always; the old fields agree with the phases when no time is skewed, and
    any difference is reported as it is"""
    rng = random.Random(seed)
    oid = f"o-{seed}"
    now, skewed = _random_order(conn, rng, oid)
    c = _cost(conn, now, oid)
    ph = c["phases"]
    _balanced(ph)
    assert ph["complete"] is True and ph["reconciliation"]["unplaced_s"] == 0
    rc = ph["reconciliation"]
    for k, row in rc["vs_cost_fields"].items():
        assert row["cost"] == (round(c["paused_usage_limit_s"] + c["paused_other_s"], 1)
                               if k == "paused_s" else c[k])
        assert row["difference_s"] == pytest.approx(row["phases"] - row["cost"], abs=0.11)
    if not skewed:
        assert rc["agrees_with_cost_fields"] is True, rc["vs_cost_fields"]
        assert ph["paused_usage_limit_s"] == pytest.approx(c["paused_usage_limit_s"], abs=0.2)
    assert sum(x["net_s"] for x in ph["ci_repair_spans"]) == pytest.approx(
        ph["ci_repair"]["net_s"], abs=0.1 * (1 + len(ph["ci_repair_spans"])))
    for x in ph["ci_repair_spans"]:
        assert x["until"] >= x["since"]


# -- 4. aggregates over orders ----------------------------------------------------------------


def test_report_orders_aggregates_net_figures_and_counts_the_null_ones(conn, cli, capsys):
    f.order(conn, "o-1", state="merged", main_pr=20)
    _states(conn, *BUILD, (100, "running", "paused", "usage_limit"),
            (1100, "paused", "running", "usage_limit_reset"),
            (1200, "running", "finishing", "complete"),
            (1210, "finishing", "running", "ci_red"),
            (1310, "running", "finishing", "complete"),
            (1320, "finishing", "ready_for_main", "green"),
            (1400, "ready_for_main", "merged", "merged"))
    f.order(conn, "o-2", state="merged", project="q")
    with db.write(conn):
        conn.execute("UPDATE orders SET updated_at = ? WHERE order_id = 'o-2'", (T0 + 50,))
    code, r = cli("report", "--orders", "--since", f.iso(-1))
    assert code == 0, r
    ag = r["phase_aggregates"]
    assert "net" in ag["basis"]
    work = ag["overall"]["work"]
    assert (work["orders"], work["excluded_null"]) == (1, 1)  # o-2 has no state events
    assert work["total_s"] == (1200 - 10) - 1000 + 0  # net: the 1000 s pause is not work
    assert ag["overall"]["ci_repair"]["median_s"] == 100
    assert ag["overall"]["paused"]["total_s"] == 1000
    assert ag["projects"]["q"]["held"]["orders"] == 1
    assert ag["overall"]["ci_repairs"] == 1
    assert (ag["overall"]["orders"], ag["overall"]["open_orders"]) == (2, 0)
    capsys.readouterr()
    assert main(["report", "--orders", "--since", f.iso(-1)]) == 0
    text = capsys.readouterr().out
    assert "NET of paused time" in text


def test_help_names_both_repairs():
    assert "REVIEW repair" in report.HELP and "CI repair" in report.HELP
