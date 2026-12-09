"""Sub-parts of the order's phases (`phases`, `cost.phases`; per PR in `telemetry`): the CI-red
repairs of internal task PRs timed inside `work`, and the time a reviewer (in `review`) or a
worker (in `work`) was flagged blocked or stalled. Additive: no phase's net/paused value and no
existing field moves. Hand-written event sequences only (`costfix`)"""

import json
import random
from typing import Any

import costfix as f
import pytest
from test_phases import BUILD, _balanced, _cost, _pr, _random_order, _review, _states

from cluster import db, phases, telemetry
from cluster.cli import main

T0 = f.T0


def _spawn(conn, sid: str, role: str, task: str, t: float, oid: str = "o-1") -> None:
    f.ev(conn, "session", t, order_id=oid, session_id=sid, role=role, task_id=task,
         parent_session_id=None, state="spawning", model=None, transcript_path=None)


def _flag(conn, sid: str, role: str, task: str, t: float, reason: str = "blocked",
          oid: str = "o-1") -> None:
    f.ev(conn, "stalled", t, order_id=oid, session_id=sid, role=role, task_id=task,
         reason=reason, minutes=0)


def _task(conn, task: str, pr: int, t: float, frm: str, to: str, reason: str,
          oid: str = "o-1") -> None:
    f.ev(conn, "task_state", t, order_id=oid, task_id=task, pr=pr, reason=reason,
         **{"from": frm, "to": to})


def _pr_of(r: dict[str, Any], number: int) -> dict[str, Any]:
    [p] = [p for p in r["prs"] if p["number"] == number]
    return p


def _sub_ok(ph: dict[str, Any]) -> None:
    """Every sub-part is inside its phase: never more than its net, and blocked + stalled +
    active = net"""
    for k, fields in phases.SUBPARTS.items():
        v = ph[k]
        if v["net_s"] is None:
            assert all(v[x] is None for x in fields), v
            continue
        if v.get("ci_repair_internal_s") is not None:
            assert 0 <= v["ci_repair_internal_s"] <= v["net_s"], v
        if v["blocked_s"] is None:
            assert v["sessions_reason"] == "no_session_events"
            continue
        for x in ("blocked_s", "stalled_s", "active_s"):
            assert 0 <= v[x] <= v["net_s"], (k, v)
        assert v["blocked_s"] + v["stalled_s"] + v["active_s"] == pytest.approx(
            v["net_s"], abs=0.2), v


# -- 1. the two live cases ---------------------------------------------------------------------


def test_an_internal_pr_ci_red_repair_of_10_minutes_is_timed(conn, cli, capsys):
    """Live case 1: an internal PR (base: the integration branch) went red once; its worker
    pushed the fix 10 minutes later. Counted AND timed, per PR and inside `work`"""
    f.order(conn, "o-1", state="merged", main_pr=20)
    _states(conn, *BUILD, (2000, "running", "finishing", "complete"),
            (2100, "finishing", "ready_for_main", "green"),
            (2200, "ready_for_main", "merged", "merged"))
    _pr(conn, 11, 50)
    _spawn(conn, "s-w1", "worker", "t-11", 20)
    _task(conn, "t-11", 11, 50, "running", "in_queue", "delivered")
    _task(conn, "t-11", 11, 300, "in_queue", "repair", "ci_red")
    _task(conn, "t-11", 11, 900, "repair", "in_queue", "delivered")
    _task(conn, "t-11", 11, 1000, "in_queue", "integrated", "merged")
    _review(conn, "c1", "s-r1", 11, "pass", 950, 990)
    code, r = cli("report", "--order", "o-1")
    assert code == 0, r
    p11 = _pr_of(r, 11)
    assert p11["ci_red_repairs"] == 1  # as it was
    assert (p11["ci_red_repair_time_s"], p11["ci_red_repair_time_net_s"],
            p11["ci_red_repair_time_paused_s"], p11["ci_red_repairs_open"]) == (600, 600, 0, 0)
    assert p11["ci_red_repair_spans"] == [{"task_id": "t-11", "since": T0 + 300,
                                           "until": T0 + 900, "outcome": "repaired",
                                           "open": False}]
    t = r["totals"]
    assert (t["ci_red_repairs"], t["ci_red_repair_time_net_s"]) == (1, 600)
    ph = r["cost"]["phases"]
    work = ph["work"]
    assert work["net_s"] == (2000 - 10) - 40  # unchanged: the review 950 -> 990 is not work
    assert (work["ci_repair_internal_s"], work["ci_repairs_internal"],
            work["ci_repairs_internal_open"]) == (600, 1, 0)
    assert ph["ci_repair"]["net_s"] == 0  # the final PR never went red
    _balanced(ph)
    _sub_ok(ph)
    capsys.readouterr()
    assert main(["report", "--order", "o-1"]) == 0
    text = capsys.readouterr().out
    assert "CI repair time: PR to the default branch 0s + task PRs 10m (1 red, inside work)" \
        " = 10m" in text
    assert "1 CI-red repairs of task PRs (net 10m)" in text


def test_a_review_with_a_75_minute_blocked_loop_inside_is_split_active_and_blocked(
        conn, cli, capsys):
    """Live case 2: 4661 s of review, never paused, about 75 minutes of it the reviewer
    blocked on a prompt, re-flagged every 66 s. One episode, not 69 instants"""
    f.order(conn, "o-1", state="merged", main_pr=20)
    start, verdict = 1000.0, 1000.0 + 4661
    _states(conn, *BUILD, (6000, "running", "finishing", "complete"),
            (6100, "finishing", "ready_for_main", "green"),
            (6200, "ready_for_main", "merged", "merged"))
    _pr(conn, 11, 900)
    _spawn(conn, "s-r1", "reviewer", "t-11", start)
    for i in range(69):  # 1100 -> 5588: 68 gaps of 66 s
        _flag(conn, "s-r1", "reviewer", "t-11", 1100 + 66 * i)
    _review(conn, "c1", "s-r1", 11, "pass", start, verdict)
    code, r = cli("report", "--order", "o-1")
    assert code == 0, r
    p11 = _pr_of(r, 11)
    assert p11["review_time_s"] == p11["review_time_net_s"] == pytest.approx(4661)  # as was
    assert p11["review_time_paused_s"] == 0
    assert p11["review_blocked_s"] == pytest.approx(68 * 66)  # 4488: about 75 minutes
    assert 4400 <= p11["review_blocked_s"] <= 4600
    assert p11["review_active_s"] == pytest.approx(4661 - 68 * 66)  # 173: about 160
    assert (p11["review_blocked_episodes"], p11["review_stalled_s"]) == (1, 0)
    assert r["totals"]["review_blocked_s"] == pytest.approx(4488)
    ph = r["cost"]["phases"]
    rev = ph["review"]
    assert (rev["net_s"], rev["paused_s"]) == (4661.0, 0.0)  # unchanged
    assert (rev["blocked_s"], rev["blocked_episodes"], rev["active_s"]) == (4488.0, 1, 173.0)
    assert (rev["stalled_s"], rev["stalled_episodes"]) == (0.0, 0)
    assert ph["work"]["blocked_s"] == 0  # a reviewer's flags are not the work phase's
    _balanced(ph)
    _sub_ok(ph)
    capsys.readouterr()
    assert main(["report", "--order", "o-1"]) == 0
    text = capsys.readouterr().out
    assert "2m (+ 1h14 blocked)" in text  # the review row: active (+ blocked)
    assert "review time active 2m (+ 1h14 blocked)" in text


# -- 2. edge cases (the partition directly) ----------------------------------------------------


RUN = [(10.0, {"from": "held", "to": "starting"}), (12.0, {"from": "starting", "to": "running"})]


def _ev(t: float, typ: str, **kw: Any) -> dict[str, Any]:
    return {"ts": t, "type": typ, **kw}


def _part(evs: list[dict[str, Any]], *, end: float = 10_000.0, reviews=None, pauses=(),
          states=RUN, open_: bool = False) -> dict[str, Any]:
    ph = phases.partition(pushed=0.0, end=end, released=10.0, open_=False, evs=states,
                          pauses=pauses, waits=[], reviews=reviews or {},
                          ci_internal=phases.internal_ci_windows(evs, end),
                          episodes=phases.flag_episodes(evs, end, open_),
                          session_events=phases.has_session_events(evs))
    _balanced(ph)
    _sub_ok(ph)
    return ph


def _loop(sid: str, role: str, first: float, n: int, gap: float = 66.0,
          reason: str = "blocked") -> list[dict[str, Any]]:
    return [_ev(first + gap * i, "stalled", session_id=sid, role=role, task_id="t-1",
                reason=reason) for i in range(n)]


SPAWN_R = _ev(900.0, "session", session_id="s-r", role="reviewer", task_id="t-1",
              state="spawning")
REVIEW = {1: [{"started_at": 1000.0, "verdict_at": 2000.0, "verdict": "pass"}]}


def test_a_blocked_episode_running_past_the_review_end_counts_only_inside_it():
    ph = _part([SPAWN_R, *_loop("s-r", "reviewer", 1800.0, 6, gap=60.0)], reviews=REVIEW)
    assert ph["review"]["blocked_s"] == 200  # 1800 -> 2000; 2000 -> 2100 is after it
    assert ph["review"]["active_s"] == 800
    assert ph["work"]["blocked_s"] == 0  # not a work role: its tail is in no sub-part


def test_an_order_pause_inside_a_blocked_episode_wins_and_is_not_counted_twice():
    states = [*RUN, (1500.0, {"from": "running", "to": "paused", "reason": "usage_limit"}),
              (1800.0, {"from": "paused", "to": "running", "reason": "usage_limit_reset"})]
    pauses = [(1500.0, 1800.0, "usage_limit")]
    ph = _part([SPAWN_R, *_loop("s-r", "reviewer", 1000.0, 11, gap=100.0)], reviews=REVIEW,
               pauses=pauses, states=states)
    rev = ph["review"]
    assert (rev["net_s"], rev["paused_s"]) == (700.0, 300.0)
    assert rev["blocked_s"] == 1000 - 300  # 1000 -> 2000 blocked, less the paused 300
    assert rev["active_s"] == 0 and rev["blocked_episodes"] == 1


def _clr(sid: str, role: str, since: float, until: float, reason: str = "blocked",
         estimated: bool = False, why: str = "unblocked") -> dict[str, Any]:
    return _ev(until + 1, "stall_cleared", session_id=sid, role=role, task_id="t-1",
               reason=reason, since=since, last_seen=until, until=until, why=why,
               end_estimated=estimated)


def _one(sid: str, role: str, t: float, reason: str = "blocked") -> dict[str, Any]:
    return _ev(t, "stalled", session_id=sid, role=role, task_id="t-1", reason=reason,
               minutes=0)


LONG = {1: [{"started_at": 1000.0, "verdict_at": 5661.0, "verdict": "pass"}]}


def test_a_flag_with_its_clear_counts_flag_to_clear_never_to_the_verdict():
    """Blocked 300 s (one `stalled` event, PR 59), then active until the verdict at 5661"""
    evs = [SPAWN_R, _one("s-r", "reviewer", 1200.0), _clr("s-r", "reviewer", 1200.0, 1500.0)]
    [ep] = phases.flag_episodes(evs, 10_000.0)
    assert (ep["since"], ep["until"], ep["source"], ep["open"]) == (1200.0, 1500.0, "clear",
                                                                      False)
    rev = _part(evs, reviews=LONG)["review"]
    assert (rev["blocked_s"], rev["blocked_episodes"]) == (300.0, 1)
    assert rev["active_s"] == 4661 - 300 and rev["episodes_end_unknown"] == 0


def test_a_stalled_flag_cleared_seconds_later_counts_seconds():
    evs = [SPAWN_R, _one("s-r", "reviewer", 1300.0, "stalled"),
           _clr("s-r", "reviewer", 1300.0, 1307.0, "stalled", why="activity")]
    rev = _part(evs, reviews=LONG)["review"]
    assert (rev["stalled_s"], rev["stalled_episodes"], rev["blocked_s"]) == (7.0, 1, 0.0)


def test_two_cleared_episodes_400_s_apart_are_two_episodes_not_one_span():
    evs = [SPAWN_R, _one("s-r", "reviewer", 1200.0), _clr("s-r", "reviewer", 1200.0, 1500.0),
           _one("s-r", "reviewer", 1900.0), _clr("s-r", "reviewer", 1900.0, 2100.0)]
    assert len(phases.flag_episodes(evs, 10_000.0)) == 2
    rev = _part(evs, reviews=LONG)["review"]
    assert (rev["blocked_s"], rev["blocked_episodes"]) == (500.0, 2)  # not 900


def test_a_single_old_flag_without_a_clear_is_counted_but_never_timed():
    """Its end is unknown: null with a reason, out of blocked_s, never stretched to the
    verdict or to now, whether the order is open or not"""
    evs = [SPAWN_R, _one("s-r", "reviewer", 1200.0)]
    for open_ in (False, True):
        [ep] = phases.flag_episodes([*evs, _ev(1300.0, "session", session_id="s-r",
                                                role="reviewer", task_id="t-1",
                                                state="ended")], 10_000.0, open_)
        assert (ep["until"], ep["source"], ep["open"]) == (None, "unknown", False)
    rev = _part(evs, reviews=LONG)["review"]
    assert (rev["blocked_s"], rev["blocked_episodes"], rev["active_s"]) == (0.0, 0, 4661.0)
    assert rev["episodes_end_unknown"] == 1
    assert rev["episodes_end_unknown_reason"] == "episode_end_unknown"


def test_an_open_episode_of_a_live_session_on_an_open_order_runs_to_now():
    evs = [SPAWN_R, _one("s-r", "reviewer", 1200.0)]
    [ep] = phases.flag_episodes(evs, 3000.0, True)
    assert (ep["until"], ep["open"], ep["source"]) == (3000.0, True, "open")
    # an older flag of the same session (not its newest) is not open
    eps = phases.flag_episodes([*evs, _one("s-r", "reviewer", 2000.0, "stalled")], 3000.0, True)
    assert [(e["source"], e["until"]) for e in eps] == [("unknown", None), ("open", 3000.0)]


def test_an_estimated_end_is_kept_apart_never_in_blocked_or_stalled():
    """A restarted supervisor's guessed end: its seconds reported apart, not taken from
    active; the per-PR review parts likewise"""
    evs = [SPAWN_R, _one("s-r", "reviewer", 1200.0),
           _clr("s-r", "reviewer", 1200.0, 1800.0, estimated=True, why="restart")]
    [ep] = phases.flag_episodes(evs, 10_000.0)
    assert (ep["until"], ep["end_estimated"]) == (1800.0, True)
    rev = _part(evs, reviews=LONG)["review"]
    assert (rev["blocked_s"], rev["blocked_episodes"], rev["active_s"]) == (0.0, 0, 4661.0)
    assert (rev["end_estimated_s"], rev["episodes_end_estimated"]) == (600.0, 1)
    parts = telemetry._review_parts(LONG[1][0], [ep], True, [])
    assert (parts["blocked_s"], parts["active_s"]) == (0.0, 4661.0)
    assert (parts["end_estimated_s"], parts["episodes_end_estimated"]) == (600.0, 1)


def test_a_surfaced_re_report_is_not_a_second_flag():
    evs = [SPAWN_R, _one("s-r", "reviewer", 1200.0), _clr("s-r", "reviewer", 1200.0, 1500.0),
           {**_one("s-r", "reviewer", 1260.0), "surfaced": True}]
    assert len(phases.flag_episodes(evs, 10_000.0)) == 1


def test_flag_events_a_few_seconds_out_of_order_are_still_one_episode():
    loop = _loop("s-r", "reviewer", 1100.0, 10)
    loop[3]["ts"] += 4
    loop[4]["ts"] -= 5
    loop[5], loop[6] = loop[6], loop[5]  # committed in the other order
    rng = random.Random(7)
    for e in loop:
        e["ts"] += rng.uniform(-3, 3) if e is not loop[0] and e is not loop[-1] else 0
    eps = phases.flag_episodes([SPAWN_R, *loop], 10_000.0)
    assert len(eps) == 1 and (eps[0]["since"], eps[0]["until"]) == (1100.0, 1100.0 + 9 * 66)
    assert eps[0]["events"] == 10


def test_old_flag_runs_past_the_bound_or_of_another_reason_are_new_episodes():
    evs = [SPAWN_R, *_loop("s-r", "reviewer", 1000.0, 3),
           *_loop("s-r", "reviewer", 1132.0 + phases.EPISODE_GAP_S + 1, 2)]
    assert [e["source"] for e in phases.flag_episodes(evs, 10_000.0)] == ["run", "run"]
    evs2 = [SPAWN_R, *_loop("s-r", "reviewer", 1000.0, 3),
            *_loop("s-r", "reviewer", 1180.0, 3, reason="stalled")]
    assert len(phases.flag_episodes(evs2, 10_000.0)) == 2


def test_a_workers_cleared_flag_is_split_out_of_work():
    evs = [_ev(20.0, "session", session_id="s-w", role="worker", task_id="t-1",
               state="spawning"),
           _one("s-w", "worker", 500.0, "stalled"),
           _ev(600.0, "session", session_id="s-w", role="worker", task_id="t-1",
               state="working", usage={"api_calls": 1}),
           _clr("s-w", "worker", 500.0, 900.0, "stalled", why="activity")]
    work = _part(evs, end=2000.0)["work"]
    assert (work["stalled_s"], work["stalled_episodes"]) == (400.0, 1)
    assert work["active_s"] == work["net_s"] - 400


def test_old_orders_without_session_events_are_null_with_a_reason_never_0(conn, cli):
    f.order(conn, "o-1", state="merged", main_pr=20)
    _states(conn, *BUILD, (3000, "running", "finishing", "complete"),
            (3100, "finishing", "ready_for_main", "green"),
            (3200, "ready_for_main", "merged", "merged"))
    _pr(conn, 11, 900)
    _review(conn, "c1", "s-r1", 11, "pass", 1000, 2000)
    _flag(conn, "s-r1", "reviewer", "t-11", 1100)  # a flag, but no session history at all
    code, r = cli("report", "--order", "o-1")
    assert code == 0
    ph = r["cost"]["phases"]
    for k in ("work", "review"):
        assert ph[k]["net_s"] is not None
        assert ph[k]["blocked_s"] is None and ph[k]["active_s"] is None
        assert ph[k]["sessions_reason"] == "no_session_events"
    assert ph["work"]["ci_repair_internal_s"] == 0  # no task went red: 0, known
    p11 = _pr_of(r, 11)
    assert p11["review_blocked_s"] is None and p11["review_active_s"] is None
    assert p11["review_sessions_reason"] == "no_session_events"
    _balanced(ph)


def test_internal_ci_red_with_no_later_push_is_counted_open_to_the_end(conn, cli):
    """The task failed while red, and another task's PR is still red at the order's end
    (cancelled): both counted, timed to their end, flagged open"""
    f.order(conn, "o-1", state="cancelled", main_pr=20)
    _states(conn, *BUILD, (2000, "running", "cancelled", "cancel"))
    _pr(conn, 11, 50)
    _pr(conn, 12, 60)
    _spawn(conn, "s-w1", "worker", "t-11", 20)
    _task(conn, "t-11", 11, 100, "in_queue", "repair", "ci_red")
    _task(conn, "t-11", 11, 400, "repair", "failed", "repair_unstartable")
    _task(conn, "t-12", 12, 1500, "in_queue", "repair", "ci_red")
    code, r = cli("report", "--order", "o-1")
    assert code == 0
    p11, p12 = _pr_of(r, 11), _pr_of(r, 12)
    assert (p11["ci_red_repair_time_s"], p11["ci_red_repairs_open"]) == (300, 1)
    assert p11["ci_red_repair_spans"][0]["outcome"] == "failed"
    assert (p12["ci_red_repair_time_s"], p12["ci_red_repairs_open"]) == (500, 1)
    assert p12["ci_red_repair_spans"][0]["outcome"] == "open"
    work = r["cost"]["phases"]["work"]
    assert (work["ci_repair_internal_s"], work["ci_repairs_internal"],
            work["ci_repairs_internal_open"]) == (800, 2, 2)
    _balanced(r["cost"]["phases"])


def test_internal_ci_repair_time_outside_work_stays_in_its_phase_per_pr_counts_it_all(conn):
    """A task PR red while another PR is reviewed: the review keeps its second (the phase is
    unchanged); the PR's own figure counts the whole repair"""
    f.order(conn, "o-1", state="merged", main_pr=20)
    _states(conn, *BUILD, (3000, "running", "merged", "merged"))
    _pr(conn, 11, 50)
    _pr(conn, 12, 60)
    _spawn(conn, "s-w1", "worker", "t-11", 20)
    _task(conn, "t-11", 11, 100, "in_queue", "repair", "ci_red")
    _task(conn, "t-11", 11, 700, "repair", "in_queue", "delivered")
    _review(conn, "c1", "s-r2", 12, "pass", 200, 300)
    c = _cost(conn, 4000)
    assert c["phases"]["work"]["ci_repair_internal_s"] == 500
    assert c["phases"]["review"]["net_s"] == 100


# -- 3. the one-pass bound, and every existing field unchanged on random orders ----------------


def test_the_sub_parts_keep_partition_one_pass():
    """PR 58's bound, with as many flag episodes and internal CI repairs as events"""
    def run(n: int) -> int:
        evs: list[tuple[float, dict]] = list(RUN)
        extra: list[dict[str, Any]] = [SPAWN_R]
        t = 11.0
        for i in range(n):
            evs.append((t + 1, {"from": "running", "to": "paused", "reason": "usage_limit"}))
            evs.append((t + 2, {"from": "paused", "to": "running", "reason": "x"}))
            evs.append((t + 3, {"from": "running", "to": "finishing", "reason": "complete"}))
            evs.append((t + 4, {"from": "finishing", "to": "running", "reason": "ci_red"}))
            extra.append(_ev(t + 0.5, "stalled", session_id="s-r", role="reviewer",
                             task_id="t-1", reason="blocked"))
            extra.append(_ev(t + 0.6, "task_state", task_id=f"t-{i}", pr=i, reason="ci_red",
                             **{"from": "in_queue", "to": "repair"}))
            extra.append(_ev(t + 4.5, "task_state", task_id=f"t-{i}", pr=i,
                             reason="delivered", **{"from": "repair", "to": "in_queue"}))
            t += 5
        reviews = {i: [{"started_at": 12.0 + 5 * i, "verdict_at": 14.0 + 5 * i,
                        "verdict": "fail"},
                       {"started_at": 15.0 + 5 * i, "verdict_at": 16.0 + 5 * i,
                        "verdict": "pass"}] for i in range(n)}
        from cluster import ordercost
        phases.partition(pushed=0.0, end=t + 10, released=10.0, open_=True, evs=evs,
                         pauses=ordercost.pause_spans(evs, t + 10), waits=[],
                         reviews=reviews, ci_internal=phases.internal_ci_windows(extra, t + 10),
                         episodes=phases.flag_episodes(extra, t + 10), session_events=True)
        return phases.OPS[0]

    small, big = run(1000), run(4000)
    assert big <= 30 * 4000 * 4  # a constant per event, the same bound as PR 58's
    assert big <= 4.5 * small  # linear, not quadratic


def _random_extras(conn, rng: random.Random, oid: str, now: float) -> None:
    """Random session history, flag events (loops and single ones, any role) and internal
    CI-red repairs over the order's life"""
    roles = ["reviewer", "worker", "integrator", "lead"]
    sids = []
    for n in range(rng.randint(0, 4)):
        sid, role = f"{oid}-x{n}", rng.choice(roles)
        task = f"t-{rng.randint(1, 3)}"
        _spawn(conn, sid, role, task, rng.uniform(0, now), oid=oid)
        sids.append((sid, role, task))
    for sid, role, task in sids:
        t = rng.uniform(0, now)
        for _ in range(rng.randint(0, 12)):
            _flag(conn, sid, role, task, t, rng.choice(["blocked", "blocked", "stalled",
                                                        "worker_idle"]), oid=oid)
            t += rng.choice([rng.uniform(40, 90), rng.uniform(150, 600)]) - rng.uniform(0, 5)
            if rng.random() < 0.1:
                f.ev(conn, "session", t, order_id=oid, session_id=sid, role=role, task_id=task,
                     state=rng.choice(["idle", "working"]))
        if rng.random() < 0.6:  # flags of PR 59 on: one event, then its clear
            a = rng.uniform(0, now)
            _flag(conn, sid, role, task, a, rng.choice(["blocked", "stalled"]), oid=oid)
            reason = conn.execute("SELECT payload FROM events WHERE type = 'stalled'"
                                  " ORDER BY id DESC LIMIT 1").fetchone()["payload"]
            b = a + rng.uniform(0, 3000)
            f.ev(conn, "stall_cleared", b + rng.uniform(0, 60), order_id=oid,
                 session_id=sid, role=role, task_id=task,
                 reason=json.loads(reason)["reason"], since=T0 + a, last_seen=T0 + b,
                 until=T0 + b,
                 why="unblocked", end_estimated=rng.random() < 0.2)
    for k in range(rng.randint(0, 3)):
        a = rng.uniform(0, now)
        _task(conn, f"t-{k}", 30 + k, a, "in_queue", "repair", "ci_red", oid=oid)
        if rng.random() < 0.7:
            _task(conn, f"t-{k}", 30 + k, a + rng.uniform(0, 800), "repair",
                  rng.choice(["in_queue", "in_queue", "failed"]), "delivered", oid=oid)


@pytest.mark.parametrize("seed", range(80))
def test_sub_parts_never_move_an_existing_field_and_stay_inside_their_phase(conn, seed):
    """The same random order twice, once with session history, flags and internal CI
    repairs: every phase's net/paused, the identity and every other field are the same"""
    base_now, _ = _random_order(conn, random.Random(seed), f"a-{seed}")
    now, _ = _random_order(conn, random.Random(seed), f"b-{seed}")
    assert now == base_now
    _random_extras(conn, random.Random(1000 + seed), f"b-{seed}", now)
    plain, rich = _cost(conn, now, f"a-{seed}")["phases"], _cost(conn, now, f"b-{seed}")["phases"]
    _balanced(rich)
    _sub_ok(rich)

    def strip(ph: dict[str, Any]) -> dict[str, Any]:
        out = dict(ph)
        for k, fields in phases.SUBPARTS.items():
            out[k] = {x: y for x, y in ph[k].items() if x not in fields
                      and x not in ("sessions_reason", "episodes_end_unknown_reason")}
        return out

    assert strip(plain) == strip(rich)
    for k in phases.SUBPARTS:  # no session events in the plain one: unknown, not 0
        assert plain[k]["net_s"] is None or plain[k]["blocked_s"] is None


def test_report_orders_aggregates_the_sub_parts(conn, cli, capsys):
    f.order(conn, "o-1", state="merged", main_pr=20)
    _states(conn, *BUILD, (6000, "running", "finishing", "complete"),
            (6100, "finishing", "ready_for_main", "green"),
            (6200, "ready_for_main", "merged", "merged"))
    _pr(conn, 11, 900)
    _spawn(conn, "s-r1", "reviewer", "t-11", 1000)
    for i in range(10):
        _flag(conn, "s-r1", "reviewer", "t-11", 1100 + 60 * i)
    _review(conn, "c1", "s-r1", 11, "pass", 1000, 2000)
    _task(conn, "t-11", 11, 3000, "in_queue", "repair", "ci_red")
    _task(conn, "t-11", 11, 3300, "repair", "in_queue", "delivered")
    f.order(conn, "o-2", state="merged", project="q")
    with db.write(conn):
        conn.execute("UPDATE orders SET updated_at = ? WHERE order_id = 'o-2'", (T0 + 50,))
    code, r = cli("report", "--orders", "--since", f.iso(-1))
    assert code == 0, r
    sub = r["phase_aggregates"]["overall"]["subparts"]
    assert sub["review"]["blocked"]["total_s"] == 540
    assert sub["review"]["blocked"]["excluded_null"] == 1  # o-2: no state events
    assert sub["review"]["blocked_episodes"] == 1
    assert sub["work"]["ci_repair_internal"]["total_s"] == 300
    assert sub["work"]["ci_repairs_internal"] == 1
    assert r["phase_aggregates"]["overall"]["work"]["orders"] == 1  # the phases as they were
    capsys.readouterr()
    assert main(["report", "--orders", "--since", f.iso(-1)]) == 0
    text = capsys.readouterr().out
    assert "review: blocked" in text and "work: CI repair of task PRs" in text
