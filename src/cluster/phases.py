"""An order's lifetime split into phases, each net of paused time (design 2.5 "Order phases")

`partition(...)` places every second from the order's push to its end (now while it runs) in
exactly one phase, then splits each phase's seconds into paused and not paused (`net_s`,
`paused_s`). Built only from what the store keeps (the order's `cluster_state` events, its
pauses, its waits on other orders, its reviews); nothing is written, and nothing else reads it:
the supervisor and every field that existed before are computed as they were. `cluster report
--order` carries it as `cost.phases`; `cluster report --orders` lists it per order and aggregates
it (`aggregate`).

Event times: read here through `monotone` (in commit order, a time earlier than the event
committed before it is raised to that one's; the queue stamps a move with its tick's start, so
such skew is real). Only the phases read that view; the order cost's older fields read the raw
times as they always did, so on skewed events the two can differ slightly:
`reconciliation.vs_cost_fields` reports each difference.

Which phase a second is in, the first rule that matches winning:

1. `held`: before the order's release (push -> `released_at`).
2. `waiting_on_orders`: inside a wait on other orders (`orderwait`), at `finishing`.
3. by the order's state (`paused` counts as the state it paused, always `running`):
   `ready_for_main` -> `waiting_for_merge` (the human merge); `finishing` -> `finishing` (the
   PR to the default branch: sync, create, CI on its head); `starting` / `running` -> the
   first of:
   - `ci_repair`: from the PR to the default branch turning red (`finishing -> running`,
     reason `ci_red`) to the order's next move to `finishing` (the lead's `complete`: the
     repaired head goes back to CI), or its end. CI repair wins over a review or a review
     repair under way at the same time;
   - `review`: a review under way on any of its PRs (the reviewer's spawn -> its verdict);
   - `review_repair`: a failed review -> the next review of that PR starting;
   - `work`: anything else.

Paused time (`ordercost.pause_spans` of the same events) is then taken out of the phase it
fell in: `net_s` = the phase's seconds not paused, `paused_s` = those paused. Hence the
identity `reconciliation` checks: every phase's `net_s` + `paused_s` (the order's paused total)
+ `unplaced_s` = `wall_s`.

What the store does not have is null with a reason, never 0: no `cluster_state` event at all
(`no_state_events`: every state-derived phase), a review whose start is not known
(`review_start_unknown`: `review`, `review_repair` and `work`). A move from `finishing` back to
`running` that names no reason is not attributed: its span is `unplaced_s`, counted in
`ci_unattributed_moves`; the attributable CI repairs are still timed.

Cost: one sort of the span boundaries, then one pass (`OPS` counts the pass's steps).
"""

import statistics
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

#: Order states after which an order never changes
TERMINAL = ("merged", "cancelled", "failed")
#: Every phase, in the order the report prints them
PHASES = ("held", "work", "review", "review_repair", "ci_repair", "finishing",
          "waiting_on_orders", "waiting_for_merge")
#: The phases inside `starting` / `running` (and `paused`): their split needs the reviews
RUNNING = ("work", "review", "review_repair")
#: The phases whose sum the order cost calls `working_s`
WORKING = ("work", "review", "review_repair", "ci_repair", "finishing")
#: Rounding: the identity holds within this (each figure is rounded to 0.1 s)
TOLERANCE_S = 1.0
#: Steps of the last `partition`'s pass (one per boundary change and per elementary span): a
#: size bound the tests check, never read by the report
OPS = [0]

Span = tuple[float, float]
Events = Sequence[tuple[float, dict[str, Any]]]


def monotone(evs: Events) -> list[tuple[float, dict[str, Any]]]:
    """The events in commit order with their times never going back: one stamped before the
    event committed ahead of it is read at that one's time. The phases' view only"""
    out: list[tuple[float, dict[str, Any]]] = []
    last: float | None = None
    for ts, p in evs:
        last = ts if last is None else max(last, ts)
        out.append((last, p))
    return out


def end_of(evs: Events) -> float | None:
    """The first move to an end state, in `evs`' times"""
    return next((ts for ts, p in evs if p.get("to") in TERMINAL
                 and p.get("from") not in TERMINAL), None)


def _state_segments(evs: Events, pushed: float, end: float) -> list[tuple[float, float, str]]:
    """The order's state over time, `paused` replaced by the state it paused: `(from, to,
    state)`, from the push (state `held`) to `end`"""
    out: list[tuple[float, float, str]] = []
    state, since = "held", pushed
    for ts, p in evs:
        to, frm = p.get("to"), p.get("from")
        if not isinstance(to, str) or to == frm:
            continue
        if to == "paused":
            to = frm if isinstance(frm, str) and frm != "paused" else state
        t = min(max(ts, pushed), end)
        if to != state:
            if t > since:
                out.append((since, t, state))
            state, since = to, t
    if end > since:
        out.append((since, end, state))
    return out


def _ci_windows(evs: Events, end: float) -> tuple[list[dict[str, Any]], list[Span]]:
    """Each time the PR to the default branch turned red (`finishing -> running`, `ci_red`),
    until the order's next move to `finishing` (`repaired`), its end (the end state) or `end`
    (`open`); and the spans of moves back to `running` that name no reason (not attributed)"""
    wins: list[dict[str, Any]] = []
    unknown: list[Span] = []
    cur: dict[str, Any] | None = None

    def close(until: float, outcome: str) -> None:
        assert cur is not None
        if cur["kind"] == "ci_red":
            wins.append({"since": cur["since"], "until": until, "outcome": outcome})
        else:
            unknown.append((cur["since"], until))

    for ts, p in evs:
        to, frm = p.get("to"), p.get("from")
        if cur is not None and to != frm and (to == "finishing" or to in TERMINAL):
            close(ts, "repaired" if to == "finishing" else str(to))
            cur = None
        if cur is None and frm == "finishing" and to == "running":
            reason = p.get("reason")
            if reason == "ci_red":
                cur = {"kind": "ci_red", "since": ts}
            elif reason is None:
                cur = {"kind": "unknown", "since": ts}
    if cur is not None:
        close(max(cur["since"], end), "open")
    return wins, unknown


def _review_spans(reviews: Mapping[int, Sequence[Mapping[str, Any]]]
                  ) -> tuple[list[Span], list[Span], bool]:
    """Every review under way (start -> verdict) and every review repair (a failed verdict ->
    that PR's next review start), over all the order's PRs; False when a review's start is not
    known (the split of `running` cannot be placed)"""
    rev: list[Span] = []
    rep: list[Span] = []
    known = True
    for lst in reviews.values():
        for r in lst:
            if r.get("started_at") is None:
                known = False
                continue
            rev.append((float(r["started_at"]), float(r["verdict_at"])))
        for prev, nxt in zip(lst, lst[1:], strict=False):
            if prev.get("verdict") == "fail" and nxt.get("started_at") is not None:
                rep.append((float(prev["verdict_at"]), float(nxt["started_at"])))
    return rev, rep, known


def _r(x: float) -> float:
    return round(max(0.0, x), 1)


def _clamp(a: float, b: float, lo: float, hi: float) -> Span:
    """`[a, b]` inside `[lo, hi]`, never reversed (a span starting after `hi` is empty at it)"""
    a = min(max(a, lo), hi)
    return a, max(a, min(b, hi))


def partition(*, pushed: float, end: float, released: float | None, open_: bool,
              evs: Events, pauses: Sequence[tuple[float, float, str]], waits: Sequence[Span],
              reviews: Mapping[int, Sequence[Mapping[str, Any]]],
              cost_times: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """The phases object of one order (module doc). `evs`: its `cluster_state` events in the
    `monotone` view; `end`: their first end (`end_of`), else the order's end or now; `pauses`:
    `ordercost.pause_spans` of `evs`; `waits`: its waits on other orders as spans; `reviews`:
    per PR, telemetry's reviews; `cost_times`: the order cost's time fields, compared in
    `reconciliation.vs_cost_fields`"""
    OPS[0] = 0
    end = max(end, pushed)
    no_states = not any(p.get("to") != p.get("from") for _, p in evs)
    held_until = released if released is not None else (None if no_states else end)
    segs = [] if no_states else _state_segments(evs, pushed, end)
    wins, unknown_ci = _ci_windows(evs, end)
    rev, rep, reviews_known = _review_spans(reviews)

    nulls: dict[str, str] = {}
    if no_states:
        for ph in ("work", "review", "review_repair", "ci_repair", "finishing",
                   "waiting_for_merge"):
            nulls[ph] = "no_state_events"
        if held_until is None:
            nulls["held"] = "no_state_events"
    elif not reviews_known:
        for ph in RUNNING:
            nulls[ph] = "review_start_unknown"

    # the sweep: each boundary a change of one counter, applied in time order
    deltas: dict[float, list[tuple[str, int, Any]]] = {}

    def add(kind: str, spans: Iterable[Span], tag: Any = None) -> None:
        for i, (a, b) in enumerate(spans):
            a, b = _clamp(a, b, pushed, end)
            if b > a:
                deltas.setdefault(a, []).append((kind, 1, i if tag == "index" else tag))
                deltas.setdefault(b, []).append((kind, -1, None))

    add("pause", ((a, b) for a, b, _ in pauses))
    add("wait", waits)
    add("win", ((float(w["since"]), float(w["until"])) for w in wins), "index")
    add("unknown", unknown_ci)
    add("review", rev)
    add("repair", rep)
    for a, _, s in segs:
        deltas.setdefault(a, []).append(("state", 0, s))
    if held_until is not None:
        deltas.setdefault(min(max(held_until, pushed), end), [])
    cuts = sorted({pushed, end, *deltas})
    on = {"pause": 0, "wait": 0, "win": 0, "unknown": 0, "review": 0, "repair": 0}
    state, win_at = "held", -1
    acc = {ph: [0.0, 0.0] for ph in PHASES}
    per_win = [[0.0, 0.0] for _ in wins]
    unplaced = [0.0, 0.0]
    for i, t in enumerate(cuts):
        for kind, d, tag in deltas.get(t, ()):
            OPS[0] += 1
            if kind == "state":
                state = tag
                continue
            on[kind] += d
            if kind == "win" and d > 0:
                win_at = tag
        if i + 1 == len(cuts):
            break
        OPS[0] += 1
        width = cuts[i + 1] - t
        paused = 1 if on["pause"] else 0
        ph: str | None
        if held_until is not None and t < held_until:
            ph = "held"
        elif on["wait"]:
            ph = "waiting_on_orders"
        elif no_states:
            ph = None
        elif state == "held":
            ph = "work"  # released, no move recorded yet
        elif state == "ready_for_main":
            ph = "waiting_for_merge"
        elif state == "finishing":
            ph = "finishing"
        elif state in TERMINAL:
            ph = None
        elif on["win"]:
            ph = "ci_repair"
            per_win[win_at][paused] += width
        elif on["unknown"] or not reviews_known:
            ph = None
        elif on["review"]:
            ph = "review"
        elif on["repair"]:
            ph = "review_repair"
        else:
            ph = "work"
        cell = unplaced if ph is None or ph in nulls else acc[ph]
        cell[paused] += width

    out: dict[str, Any] = {"basis": "net: paused time taken out of each phase", "open": open_,
                           "wall_s": _r(end - pushed)}
    for ph in PHASES:
        if ph in nulls:
            out[ph] = {"net_s": None, "paused_s": None, "reason": nulls[ph]}
        else:
            out[ph] = {"net_s": _r(acc[ph][0]), "paused_s": _r(acc[ph][1])}
    limit = sum(b - a for a, b in (_clamp(a, b, pushed, end) for a, b, r in pauses
                                   if r == "usage_limit"))
    total_paused = sum(v[1] for v in acc.values()) + unplaced[1]
    out["paused_s"] = _r(total_paused)
    out["paused_usage_limit_s"] = _r(limit)
    out["paused_other_s"] = _r(total_paused - limit)
    spans = []
    for w, (net, p) in zip(wins, per_win, strict=True):
        a, b = _clamp(float(w["since"]), float(w["until"]), pushed, end)
        spans.append({"since": a, "until": b, "net_s": _r(net), "paused_s": _r(p),
                      "outcome": w["outcome"]})
    out["ci_repairs"] = len(wins)
    out["ci_repairs_completed"] = sum(1 for w in wins if w["outcome"] == "repaired")
    out["ci_repair_spans"] = spans
    out["ci_unattributed_moves"] = len(unknown_ci)
    out["review_repairs"] = len(rep)
    out["complete"] = not nulls and not unknown_ci
    nets = [out[ph]["net_s"] for ph in PHASES if out[ph]["net_s"] is not None]
    total = sum(nets) + out["paused_s"] + _r(unplaced[0])
    out["reconciliation"] = {
        "identity": "sum of net_s + paused_s + unplaced_s = wall_s",
        "sum_s": round(total, 1), "unplaced_s": _r(unplaced[0]),
        "difference_s": round(total - out["wall_s"], 1),
        "balanced": abs(total - out["wall_s"]) <= TOLERANCE_S,
        **_vs_cost(out, cost_times)}
    return out


def _vs_cost(out: dict[str, Any], t: Mapping[str, Any] | None) -> dict[str, Any]:
    """The phases against the order cost's older time fields (raw event times there, the
    `monotone` view here): each pair and its difference, never hidden"""
    if t is None:
        return {}
    held = out["held"]
    working = [out[k]["net_s"] for k in WORKING]
    pairs = {
        "wall_s": (out["wall_s"], t["wall_s"]),
        "held_before_release_s": (None if held["net_s"] is None
                                  else held["net_s"] + held["paused_s"],
                                  t["held_before_release_s"]),
        "paused_s": (out["paused_s"],
                     round(t["paused_usage_limit_s"] + t["paused_other_s"], 1)),
        "waiting_on_orders_s": (out["waiting_on_orders"]["net_s"], t["waiting_on_orders_s"]),
        "ready_for_main_s": (out["waiting_for_merge"]["net_s"], t["ready_for_main_s"]),
        "working_s": (None if None in working else round(sum(working), 1), t["working_s"]),
    }
    rows = {k: {"phases": a, "cost": b,
                "difference_s": None if a is None or b is None else round(a - b, 1)}
            for k, (a, b) in pairs.items()}
    diffs = [r["difference_s"] for r in rows.values() if r["difference_s"] is not None]
    return {"vs_cost_fields": rows,
            "agrees_with_cost_fields": all(abs(d) <= TOLERANCE_S for d in diffs)}


# -- aggregates over orders (`report --orders`)


def _stats(values: list[float]) -> dict[str, Any]:
    if not values:
        return {"orders": 0, "total_s": None, "mean_s": None, "median_s": None}
    return {"orders": len(values), "total_s": round(sum(values), 1),
            "mean_s": round(statistics.fmean(values), 1),
            "median_s": round(statistics.median(values), 1)}


def _block(objs: list[dict[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {"orders": len(objs),
                           "open_orders": sum(1 for o in objs if o["open"])}
    for ph in PHASES:
        vals = [float(o[ph]["net_s"]) for o in objs if o[ph]["net_s"] is not None]
        out[ph] = {**_stats(vals), "excluded_null": len(objs) - len(vals)}
    out["paused"] = {**_stats([float(o["paused_s"]) for o in objs]), "excluded_null": 0}
    out["ci_repairs"] = sum(int(o["ci_repairs"]) for o in objs)
    return out


def aggregate(costs: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Per project and overall, each phase's net seconds over the listed orders: `orders`
    counted, `total_s`, `mean_s`, `median_s`; an order whose figure for a phase is null is left
    out of that phase and counted in `excluded_null`. Open orders are included, measured to
    now (`open_orders` counts them)"""
    objs = [c for c in costs if c.get("phases") is not None]
    projects = sorted({str(c["project"]) for c in objs})
    return {"basis": "net of paused time; open orders measured to now (open_orders); orders"
                     " with a null figure are excluded from it and counted",
            "overall": _block([c["phases"] for c in objs]),
            "projects": {p: _block([c["phases"] for c in objs if c["project"] == p])
                         for p in projects}}
