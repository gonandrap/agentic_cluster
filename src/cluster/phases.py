"""An order's lifetime split into phases, each net of paused time (design 2.5 "Order phases")

`partition(...)` places every second from the order's push to its end (now while it runs) in
exactly one phase, then splits each phase's seconds into paused and not paused (`net_s`,
`paused_s`). Built only from what the store keeps (the order's `cluster_state` events, its
pauses, its waits on other orders, its reviews); nothing is written. `cluster report --order`
carries it as `cost.phases`; `cluster report --orders` lists it per order and aggregates it
(`aggregate`).

Which phase a second is in, the first rule that matches winning:

1. `held`: before the order's release (push -> `released_at`).
2. `waiting_on_orders`: inside a wait on other orders (`orderwait`), at `finishing`.
3. by the order's state (`paused` counts as the state it paused, always `running`):
   `ready_for_main` -> `waiting_for_merge` (the human merge); `finishing` -> `finishing` (the
   PR to the default branch: sync, create, CI on its head); `starting` / `running` -> the
   first of:
   - `ci_repair`: from the PR to the default branch turning red (`finishing -> running`,
     reason `ci_red`) to the order's next move to `finishing` (the lead's `complete`: the
     repaired head goes back to CI), or its end;
   - `review`: a review under way on any of its PRs (the reviewer's spawn -> its verdict);
   - `review_repair`: a failed review -> the next review of that PR starting;
   - `work`: anything else.

Paused time (`orderwait.pause_spans`, the same spans the order cost reads) is then taken out
of the phase it fell in: `net_s` = the phase's seconds not paused, `paused_s` = those paused.
Hence the identity `reconciliation` checks: the sum of every phase's `net_s` + `paused_s`
(the order's paused total) + `unplaced_s` = `wall_s`.

What the store does not have is null with a reason, never 0: no `cluster_state` event at all
(`no_state_events`: every state-derived phase), a review whose start is not known
(`review_start_unknown`: `review`, `review_repair` and `work`), a move from `finishing` back
to `running` that names no reason (`ci_red_reason_unknown`: `ci_repair`). The seconds those
phases would hold are `unplaced_s` instead, so the identity still holds.
"""

import statistics
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from .orderwait import TERMINAL

#: Every phase, in the order the report prints them
PHASES = ("held", "work", "review", "review_repair", "ci_repair", "finishing",
          "waiting_on_orders", "waiting_for_merge")
#: The phases inside `starting` / `running` (and `paused`): their split needs the reviews
RUNNING = ("work", "review", "review_repair")
#: Round half-seconds: the identity holds within this (each figure is rounded to 0.1 s)
TOLERANCE_S = 1.0

Span = tuple[float, float]


def _clip(spans: Iterable[Span], lo: float, hi: float) -> list[Span]:
    return [(max(a, lo), min(b, hi)) for a, b in spans if min(b, hi) > max(a, lo)]


def _inside(t: float, spans: Sequence[Span]) -> bool:
    return any(a <= t < b for a, b in spans)


def _state_segments(evs: Sequence[tuple[float, dict[str, Any]]], pushed: float, end: float
                    ) -> list[tuple[float, float, str]]:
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


def _ci_windows(evs: Sequence[tuple[float, dict[str, Any]]], end: float
                ) -> tuple[list[dict[str, Any]], list[Span]]:
    """Each time the PR to the default branch turned red (`finishing -> running`, `ci_red`),
    until the order's next move to `finishing` (`repaired`), its end (the end state) or `end`
    (`open`); and the spans of moves back to `running` that name no reason (unknown cause)"""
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


def partition(*, pushed: float, end: float, released: float | None, open_: bool,
              evs: Sequence[tuple[float, dict[str, Any]]],
              pauses: Sequence[tuple[float, float, str]], waits: Sequence[Span],
              reviews: Mapping[int, Sequence[Mapping[str, Any]]]) -> dict[str, Any]:
    """The phases object of one order (module doc). `evs`: its `cluster_state` events
    (`orderwait.state_events`); `pauses`: `orderwait.pause_spans` of them; `waits`: its waits
    on other orders as spans; `reviews`: per PR, telemetry's reviews"""
    end = max(end, pushed)
    no_states = not any(p.get("to") != p.get("from") for _, p in evs)
    held_until = released if released is not None else (None if no_states else end)
    segs = [] if no_states else _state_segments(evs, pushed, end)
    wins, unknown_ci = _ci_windows(evs, end)
    rev, rep, reviews_known = _review_spans(reviews)
    paused = _clip(((a, b) for a, b, _ in pauses), pushed, end)
    waits_c = _clip(waits, pushed, end)
    win_spans = [(float(w["since"]), float(w["until"])) for w in wins]

    nulls: dict[str, str] = {}
    if no_states:
        for ph in ("work", "review", "review_repair", "ci_repair", "finishing",
                   "waiting_for_merge"):
            nulls[ph] = "no_state_events"
        if held_until is None:
            nulls["held"] = "no_state_events"
    else:
        if not reviews_known:
            for ph in RUNNING:
                nulls[ph] = "review_start_unknown"
        if unknown_ci:
            nulls["ci_repair"] = "ci_red_reason_unknown"

    def phase(t: float) -> str | None:
        """The phase of instant `t`; None: not placeable"""
        if held_until is not None and t < held_until:
            return "held"
        if _inside(t, waits_c):
            return "waiting_on_orders"
        if no_states:
            return None
        state = next((s for a, b, s in segs if a <= t < b), segs[-1][2] if segs else "held")
        if state == "held":
            return "held" if held_until is None or t < held_until else "work"
        if state == "ready_for_main":
            return "waiting_for_merge"
        if state == "finishing":
            return "finishing"
        if state in TERMINAL:
            return None
        if _inside(t, win_spans):
            return "ci_repair"
        if _inside(t, unknown_ci):
            return None
        if not reviews_known:
            return None
        if _inside(t, rev):
            return "review"
        if _inside(t, rep):
            return "review_repair"
        return "work"

    marks = {pushed, end}
    for spans in (paused, waits_c, win_spans, unknown_ci, rev, rep,
                  [(a, b) for a, b, _ in segs]):
        for a, b in spans:
            marks.update((a, b))
    if held_until is not None:
        marks.add(held_until)
    cuts = sorted(m for m in marks if pushed <= m <= end)
    acc = {ph: [0.0, 0.0] for ph in PHASES}
    unplaced = [0.0, 0.0]
    for a, b in zip(cuts, cuts[1:], strict=False):
        mid = (a + b) / 2
        ph = phase(mid)
        cell = unplaced if ph is None or ph in nulls else acc[ph]
        cell[1 if _inside(mid, paused) else 0] += b - a

    out: dict[str, Any] = {"basis": "net: paused time taken out of each phase", "open": open_,
                           "wall_s": _r(end - pushed)}
    for ph in PHASES:
        if ph in nulls:
            out[ph] = {"net_s": None, "paused_s": None, "reason": nulls[ph]}
        else:
            out[ph] = {"net_s": _r(acc[ph][0]), "paused_s": _r(acc[ph][1])}
    limit = sum(b - a for a, b, r in _clip_r(pauses, pushed, end) if r == "usage_limit")
    total_paused = sum(v[1] for v in acc.values()) + unplaced[1]
    out["paused_s"] = _r(total_paused)
    out["paused_usage_limit_s"] = _r(limit)
    out["paused_other_s"] = _r(total_paused - limit)
    # the CI-red repairs of the PR to the default branch, one by one
    spans = []
    for w in wins:
        a, b = max(w["since"], pushed), min(max(w["until"], w["since"]), end)
        gross = max(0.0, b - a)
        p = sum(max(0.0, min(b, y) - max(a, x)) for x, y in paused)
        spans.append({"since": a, "until": b, "net_s": _r(gross - p), "paused_s": _r(p),
                      "outcome": w["outcome"]})
    out["ci_repairs"] = len(wins)
    out["ci_repairs_completed"] = sum(1 for w in wins if w["outcome"] == "repaired")
    out["ci_repair_spans"] = spans
    out["review_repairs"] = len(rep)
    out["complete"] = not nulls
    nets = [out[ph]["net_s"] for ph in PHASES if out[ph]["net_s"] is not None]
    total = sum(nets) + out["paused_s"] + _r(unplaced[0])
    out["reconciliation"] = {
        "identity": "sum of net_s + paused_s + unplaced_s = wall_s",
        "sum_s": round(total, 1), "unplaced_s": _r(unplaced[0]),
        "difference_s": round(total - out["wall_s"], 1),
        "balanced": abs(total - out["wall_s"]) <= TOLERANCE_S}
    return out


def _clip_r(spans: Iterable[tuple[float, float, str]], lo: float, hi: float
            ) -> list[tuple[float, float, str]]:
    return [(max(a, lo), min(b, hi), r) for a, b, r in spans if min(b, hi) > max(a, lo)]


# -- aggregates over orders (`report --orders`)


def _stats(values: list[float]) -> dict[str, Any]:
    if not values:
        return {"orders": 0, "total_s": None, "mean_s": None, "median_s": None}
    return {"orders": len(values), "total_s": round(sum(values), 1),
            "mean_s": round(statistics.fmean(values), 1),
            "median_s": round(statistics.median(values), 1)}


def _block(objs: list[dict[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for ph in PHASES:
        vals = [float(o[ph]["net_s"]) for o in objs if o[ph]["net_s"] is not None]
        out[ph] = {**_stats(vals), "excluded_null": len(objs) - len(vals)}
    out["paused"] = {**_stats([float(o["paused_s"]) for o in objs]), "excluded_null": 0}
    out["ci_repairs"] = sum(int(o["ci_repairs"]) for o in objs)
    return out


def aggregate(costs: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Per project and overall, each phase's net seconds over the listed orders: `orders`
    counted, `total_s`, `mean_s`, `median_s`; an order whose figure for a phase is null is left
    out of that phase and counted in `excluded_null`"""
    objs = [c for c in costs if c.get("phases") is not None]
    projects = sorted({str(c["project"]) for c in objs})
    return {"basis": "net of paused time; orders with a null figure are excluded and counted",
            "overall": _block([c["phases"] for c in objs]),
            "projects": {p: _block([c["phases"] for c in objs if c["project"] == p])
                         for p in projects}}
