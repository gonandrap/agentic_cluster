"""One auditable list-price dollar figure per order (design 2.5 "Order cost")

`order_cost(conn, order, table, client)` builds an order's cost object from what the store keeps
(each cluster session's counted usage, its subagents' counts (`subagents`), the order's events) and,
read-only, what the thin client keeps about the client-side project lead (`leadview`): the
supervisor never calls this and never reads the client's state. `cluster report --order <id>`
carries it as `cost`; `cluster report --orders` lists it per order (`listing`), with a
reconciliation of every call read.

Contributors of an order: each cluster session's own transcript (measured), each session's
subagents (measured, `subagents`), and the client lead's share (an estimate: its turns are
attributed to the orders they name, a turn naming several split equally). Dollars are list
prices (`prices`), priced per model: a model the table does not price, or cache writes without
their 5m/1h split, leave their calls unpriced; the priced part is summed and the gap named.
`usd_total` is null, never 0, when no call could be priced.

`usd_complete`: nothing is missing (the order ended, and every session of the order and its
subagents, and the project lead's turns naming the order, counted and priced); `estimated`:
some of it is apportioned (the client lead's share). The project lead's turns naming no order
are no order's: `listing` reports them once per project (`reconciliation.projects`), with the
identity orders + project-level leftovers = the reconciled total.

Times are what the store records: the order's push (`created_at`), release, first session,
merge or other end (its `cluster_state` events), pauses (`orderwait.pauses`' spans, by the
reason that started them), waits on other orders (`orderwait`), time at `ready_for_main`. The
cluster lead's spend while the order only waited versus while it worked is an estimate (see
`_lead_spend`).
"""

import json
import sqlite3
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any

from . import CONTRACT, db, graph, leadview, orderwait, phases, prices, subagents, telemetry
from .errors import VerbError

#: Cluster roles as the listing names them
ROLE_KEYS = {"lead": "lead", "worker": "workers", "reviewer": "reviewers",
             "integrator": "integrator"}
TERMINAL = ("merged", "cancelled", "failed")
#: Token classes of `tokens_by_class`
CLASSES = ("input", "cache_read", "cache_write", "cache_write_5m", "cache_write_1h", "output",
           "api_calls")
#: Every gap reason, what it means (docs/design.md 2.5 "Order cost" lists the same)
GAPS = {
    "session_without_transcript": "a cluster session of the order has no counted usage",
    "pre_feature_session": "a session counted before per-model counts existed: tokens kept, "
                           "not priced",
    "model_unpriced": "a model the price table does not list: its calls are not priced",
    "cache_write_unsplit": "cache writes counted without their 5m/1h split: not priced",
    "subagents_not_counted": "a session whose subagents were never read (its order ended "
                             "before subagent counting existed)",
    "subagents_pending": "subagent files with bytes not read yet (read at the next ticks)",
    "subagents_capped": "a subagent file past the reader's size cap: its rest is never read",
    "subagents_lost": "bytes of a subagent file known and never read, then gone, truncated"
                      " or replaced: recorded, never cleared",
    "subagents_unreadable": "a subagent file found but never read, or a read error",
    "subagents_uncounted": "subagent calls past the per-order id bound: not counted",
    "skipped_lines": "transcript lines longer than the reader's cap were skipped",
    "client_not_measured": "no client state: the client lead's share is unknown",
    "lead_not_sighted": "the client lead was never seen working on this order",
    "lead_transcript_missing": "a project lead transcript the client could not read",
    "lead_calls_uncounted": "project lead calls past the client's id bound",
    "lead_subagents_lost": "a project lead subagent file gone with data possibly never counted",
    "order_still_running": "the order has not ended: its figures still grow",
    "no_usage_measured": "no call was measured for the order",
}
#: Gaps that leave `usd_complete` as the others decide: every other one makes it false
#: (`order_still_running` among them: an open order's figure still grows)
NOT_HIDING = ("no_usage_measured",)


# -- pricing


def _priced(by_model: dict[str, Any] | None, table: prices.Table) -> dict[str, Any]:
    """`{usd, calls, calls_priced, unpriced, unsplit}` of counts per model: `usd` the priced
    models' sum (0.0 with no call; null when calls exist and none is priced)"""
    usd = 0.0
    calls = priced = 0.0
    unpriced: list[str] = []
    unsplit: list[str] = []
    for model, c in sorted((by_model or {}).items()):
        n = float(c.get("api_calls") or 0)
        if not n and not any(int(c.get(k) or 0) for k in telemetry.BASE_KEYS[:4]):
            continue
        calls += n
        price = table.price(model)
        if price is None:
            unpriced.append(model)
            continue
        cost = prices.model_cost(c, price)
        if cost is None:
            unsplit.append(model)
            continue
        usd += cost
        priced += n
    return {"usd": (round(usd, 4) if priced or not calls else None), "calls": _num(calls),
            "calls_priced": _num(priced), "unpriced": unpriced, "unsplit": unsplit}


def _num(x: float) -> int | float:
    x = round(x, 4)
    return int(x) if x == int(x) else x


def _usd_add(a: float | None, b: float | None) -> float | None:
    """A sum of priced parts: null only when both are"""
    if a is None and b is None:
        return None
    return round((a or 0.0) + (b or 0.0), 4)


def _merge_models(into: dict[str, dict[str, Any]], more: dict[str, Any] | None) -> None:
    for model, c in (more or {}).items():
        acc = into.setdefault(model, {})
        for k, v in c.items():
            if isinstance(v, int | float) and not isinstance(v, bool):
                acc[k] = _num(float(acc.get(k) or 0) + float(v))


def _usage_add(a: dict[str, Any] | None, b: dict[str, Any] | None) -> dict[str, Any]:
    """Two reported usages summed (`api_calls` may be fractional: the client lead's)"""
    return leadview.add_usage(a or telemetry.total([]), b)


# -- times


def _cluster_events(conn: sqlite3.Connection, oid: str) -> list[tuple[float, dict[str, Any]]]:
    out = []
    for r in conn.execute("SELECT ts, payload FROM events WHERE order_id = ? AND"
                          " type = 'cluster_state' ORDER BY id", (oid,)):
        try:
            p = json.loads(r[1])
        except ValueError:
            continue
        if isinstance(p, dict):
            out.append((float(r[0]), p))
    return out


def pause_spans(evs: list[tuple[float, dict[str, Any]]], now: float
                ) -> list[tuple[float, float, str]]:
    """The order's pauses as `(start, end, reason)`: as `orderwait.pauses` (a move to `paused`
    or a hold in place starts one; the move out of `paused`, the hold lifted or the order's
    end closes it), split where a pause changes its reason (a usage-limit pause the client
    takes over: `from` = `to`)"""
    out: list[tuple[float, float, str]] = []
    start: float | None = None
    reason = ""
    for ts, p in evs:
        if p.get("to") == "paused" or p.get("held") is True:
            new = str(p.get("reason") or "")
            if start is None:
                start, reason = ts, new
            elif new != reason:
                out.append((start, ts, reason))
                start, reason = ts, new
        elif start is not None and (p.get("held") is False or p.get("from") == "paused"
                                    or p.get("to") in TERMINAL):
            out.append((start, ts, reason))
            start = None
    if start is not None:
        out.append((start, max(start, now), reason))
    return out


def _state_spans(evs: list[tuple[float, dict[str, Any]]], state: str, now: float
                 ) -> list[tuple[float, float]]:
    out: list[tuple[float, float]] = []
    start: float | None = None
    for ts, p in evs:
        if p.get("from") == p.get("to"):
            continue
        if p.get("to") == state and start is None:
            start = ts
        elif p.get("from") == state and start is not None:
            out.append((start, ts))
            start = None
    if start is not None:
        out.append((start, max(start, now)))
    return out


def _union(spans: Iterable[tuple[float, float]]) -> list[tuple[float, float]]:
    out: list[tuple[float, float]] = []
    for a, b in sorted((a, b) for a, b in spans if b > a):
        if out and a <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def _overlap(a: float, b: float, spans: list[tuple[float, float]]) -> float:
    return sum(max(0.0, min(b, y) - max(a, x)) for x, y in spans)


def _minus(spans: list[tuple[float, float]], cut: list[tuple[float, float]]) -> float:
    """Seconds of `spans` outside `cut`"""
    return sum((b - a) - _overlap(a, b, cut) for a, b in _union(spans))


def _waits(conn: sqlite3.Connection, o: sqlite3.Row, now: float
           ) -> tuple[list[tuple[float, float]], float]:
    """The order's waits on other orders, as spans, and their unpaused seconds (as `report`'s
    `waited_on_orders_s`: the ended ones, one cleared but not yet recorded, the one under way)"""
    oid = o["order_id"]
    ended = orderwait.history(conn, oid)
    waiting = graph.order_wait(conn, o, now)
    seen = orderwait.current(conn, oid)
    if waiting is None and seen is not None:
        ended.append(orderwait.settle(conn, oid, seen, now, "cleared"))
    spans = [(float(w["since"]), float(w["until"])) for w in ended
             if isinstance(w.get("since"), int | float) and isinstance(w.get("until"), int | float)]
    waited = sum(float(w.get("waited_s") or 0.0) for w in ended)
    if waiting is not None:
        spans.append((float(waiting["since"]), now))
        waited += float(waiting["waited_s"])
    return spans, round(waited, 1)


def _times(conn: sqlite3.Connection, o: sqlite3.Row, sessions: list[sqlite3.Row],
           evs: list[tuple[float, dict[str, Any]]], now: float) -> dict[str, Any]:
    pushed = float(o["created_at"])
    merged = next((ts for ts, p in evs if p.get("to") == "merged"
                   and p.get("from") != "merged"), None)
    ended = next((ts for ts, p in evs if p.get("to") in TERMINAL
                  and p.get("from") not in TERMINAL), None)
    if ended is None and o["state"] in TERMINAL:
        ended = float(o["updated_at"])
    end = ended if ended is not None else now
    released = None if o["released_at"] is None else float(o["released_at"])
    pauses = [(max(a, pushed), min(b, end), r) for a, b, r in pause_spans(evs, now)
              if min(b, end) > max(a, pushed)]
    limit = sum(b - a for a, b, r in pauses if r == "usage_limit")
    other = sum(b - a for a, b, r in pauses if r != "usage_limit")
    paused = _union((a, b) for a, b, _ in pauses)
    ready = [(a, min(b, end)) for a, b in _state_spans(evs, "ready_for_main", now)]
    wait_spans, waited = _waits(conn, o, now)
    held = max(0.0, min(released if released is not None else end, end) - pushed)
    ready_s = _minus(ready, paused)
    wall = max(0.0, end - pushed)
    # working: the wall time outside every part above, each counted once where they overlap
    idle = _union([(max(a, pushed), min(b, end)) for a, b in
                   [(pushed, pushed + held), *paused, *ready, *wait_spans]])
    first = min((float(s["created_at"]) for s in sessions), default=None)
    return {
        "pushed_at": pushed, "released_at": released, "first_session_at": first,
        "merged_at": merged, "ended_at": ended,
        "wall_s": round(wall, 1), "held_before_release_s": round(held, 1),
        "paused_usage_limit_s": round(limit, 1), "paused_other_s": round(other, 1),
        "waiting_on_orders_s": waited, "ready_for_main_s": round(ready_s, 1),
        "working_s": round(max(0.0, wall - sum(b - a for a, b in idle)), 1),
        "_waiting": _union([*paused, *ready, *wait_spans]),
        "_wait_spans": wait_spans,
    }


# -- the cluster lead while waiting


def _chunk_usd(counted: dict[str, Any], bm: dict[str, Any] | None, own_usd: float | None,
               own_calls: int, table: prices.Table) -> float | None:
    """A counted chunk of a session's own transcript in dollars: at its model's prices when
    the session ran one model, else its share of the session's dollars by calls; null when
    neither is known"""
    models = [m for m, c in (bm or {}).items() if int(c.get("api_calls") or 0)]
    if len(models) == 1:
        price = table.price(models[0])
        w5, w1 = counted.get("cache_write_5m"), counted.get("cache_write_1h")
        if price is not None and (int(counted.get("cache_write") or 0) == 0
                                  or (w5 is not None and w1 is not None)):
            return prices.model_cost({**counted, "cache_write_unsplit": 0,
                                      "cache_write_5m": w5 or 0, "cache_write_1h": w1 or 0},
                                     price)
    if own_usd is not None and own_calls:
        return own_usd * int(counted.get("api_calls") or 0) / own_calls
    return None


def _lead_spend(conn: sqlite3.Connection, oid: str, leads: list[sqlite3.Row],
                waiting: list[tuple[float, float]], total_calls: float,
                total_usd: float | None, table: prices.Table) -> dict[str, Any]:
    """The cluster lead's calls and dollars while the order only waited (paused, held in
    place, waiting on other orders, at `ready_for_main`) versus while it worked. Each counted
    chunk of a lead's own transcript (a `session` event's `counted`) is spread evenly over its
    calls' first..last timestamps (`calls_first_at`/`calls_last_at`), else placed at the
    event's time (the count, at the turn's end); each lead subagent file over its first..last
    call. The share of that span inside the waiting time is `waiting`. Chunks counted before
    `counted` existed are `unplaced`. An estimate"""
    ids = {s["session_id"]: s for s in leads}
    acc = {k: {"api_calls": 0.0, "input": 0.0, "cache_read": 0.0, "cache_write": 0.0,
               "output": 0.0, "usd": 0.0, "usd_complete": True}
           for k in ("waiting", "working")}

    def place(a: float, b: float, counts: dict[str, Any], usd: float | None) -> None:
        if b > a:
            w = _overlap(a, b, waiting) / (b - a)
        else:
            w = 1.0 if any(x <= a < y for x, y in waiting) else 0.0
        for part, f in (("waiting", w), ("working", 1.0 - w)):
            if f <= 0:
                continue
            for k in ("api_calls", "input", "cache_read", "cache_write", "output"):
                acc[part][k] += f * float(counts.get(k) or 0)
            if usd is None:
                acc[part]["usd_complete"] = False
            else:
                acc[part]["usd"] += f * usd

    if ids:
        marks = ", ".join("?" for _ in ids)
        rows = conn.execute(
            "SELECT ts, payload FROM events WHERE order_id = ? AND type = 'session' AND"
            f" json_extract(payload, '$.session_id') IN ({marks}) ORDER BY id", (oid, *ids))
        for r in rows:
            p = json.loads(r["payload"])
            counted = p.get("counted")
            if not isinstance(counted, dict) or not counted.get("api_calls"):
                continue
            s = ids[p["session_id"]]
            stored = json.loads(s["usage"]) if s["usage"] else {}
            bm = stored.get("by_model") if isinstance(stored.get("by_model"), dict) else None
            usd = _chunk_usd(counted, bm, prices.estimate(bm, table),
                             int(stored.get("api_calls") or 0), table)
            a, b = p.get("calls_first_at"), p.get("calls_last_at")
            if not (isinstance(a, int | float) and isinstance(b, int | float)):
                a = b = float(r["ts"])
            place(float(a), float(b), counted, usd)
        for cur in (subagents.load(conn, oid).get("files") or {}).values():
            sid = cur.get("session")
            if sid in ids and not subagents.is_folded(ids[sid]):
                bm = cur.get("by_model") or {}
                a, b = cur.get("first_at"), cur.get("last_at")
                if not bm or not isinstance(a, int | float) or not isinstance(b, int | float):
                    continue
                pr = _priced(bm, table)
                place(float(a), float(b), telemetry.models_usage(bm),
                      pr["usd"] if not pr["unpriced"] and not pr["unsplit"] else None)
    out: dict[str, Any] = {}
    for part, v in acc.items():
        out[part] = {k: (round(x, 4) if k == "usd" else _num(round(x, 2)))
                     for k, x in v.items() if k != "usd_complete"}
        out[part]["usd_complete"] = v["usd_complete"]
    placed = acc["waiting"]["api_calls"] + acc["working"]["api_calls"]
    placed_usd = acc["waiting"]["usd"] + acc["working"]["usd"]
    out["unplaced"] = {"api_calls": _num(round(max(0.0, total_calls - placed), 2)),
                       "usd": (None if total_usd is None
                               else round(max(0.0, total_usd - placed_usd), 4))}
    out["estimated"] = True
    out["method"] = ("lead transcript chunks spread over their calls' first..last time (else at"
                     " the count's time), lead subagent files over their first..last call;"
                     " waiting = paused, held in place, waiting on other orders or at"
                     " ready_for_main")
    return out


# -- one order


def _session_parts(s: sqlite3.Row, state: dict[str, Any], table: prices.Table
                   ) -> dict[str, Any]:
    """A cluster session's own and subagent parts, priced, and its coverage (`state`: the
    order's subagent state)"""
    stored = json.loads(s["usage"]) if s["usage"] else None
    own = telemetry.session_usage(s["usage"])
    bm = stored.get("by_model") if isinstance(stored, dict) else None
    bm = bm if isinstance(bm, dict) else None
    vendor = s["vendor"] if "vendor" in s.keys() else None
    folded = subagents.is_folded(s, vendor=vendor)
    sub = telemetry.subagents_of(subagents.session_view(state, s, vendor=vendor), table)
    gaps: list[str] = []
    if own is None:
        status, gaps = "missing", ["session_without_transcript"]
    elif bm is None:
        status, gaps = "partial", ["pre_feature_session"]
    else:
        status = "measured"
    own_priced = _priced(bm, table)
    if bm is None and own is not None and own["api_calls"]:
        own_priced = {**own_priced, "usd": None, "calls": own["api_calls"], "calls_priced": 0}
    contributor = {"kind": "session", "session_id": s["session_id"], "role": s["role"],
                   "status": status, "api_calls": None if own is None else own["api_calls"],
                   "gaps": gaps + _price_gaps(own_priced)}
    sub_c: dict[str, Any] | None = None
    sub_priced = _priced(None if sub is None else sub["by_model"], table)
    if own is not None:
        sgaps = []
        if sub is None:
            sstatus = "missing"
            sgaps = ["subagents_pending" if subagents.counting(state)
                     else "subagents_not_counted"]
        else:
            if sub["pending"]:
                sgaps.append("subagents_pending")
            if sub["capped_files"]:
                sgaps.append("subagents_capped")
            if sub["lost_files"]:
                sgaps.append("subagents_lost")
            if sub["missing"] or sub["error"]:
                sgaps.append("subagents_unreadable")
            if sub["uncounted"]:
                sgaps.append("subagents_uncounted")
            if sub["skipped_lines"]:
                sgaps.append("skipped_lines")
            sstatus = "partial" if sgaps else "measured"
        sub_c = {"kind": "subagents", "session_id": s["session_id"], "role": s["role"],
                 "status": sstatus,
                 **({} if sub is None else {k: sub[k] for k in (
                     "files", "missing", "skipped_lines", "uncounted", "capped_files",
                     "capped_bytes", "pending_files", "pending_bytes", "lost_files",
                     "lost_bytes", "error")}),
                 **({"subagents_folded": True} if folded else {}),
                 "api_calls": None if sub is None else sub["usage"]["api_calls"],
                 "gaps": sgaps + _price_gaps(sub_priced)}
    return {"own": own, "own_by_model": bm, "own_priced": own_priced, "sub": sub,
            "sub_priced": sub_priced, "contributors": [contributor]
            + ([sub_c] if sub_c is not None else [])}


def _price_gaps(p: dict[str, Any]) -> list[str]:
    return (["model_unpriced"] if p["unpriced"] else []) + (
        ["cache_write_unsplit"] if p["unsplit"] else [])


def _client_part(client: dict[str, Any], oid: str, project: str, table: prices.Table,
                 life: tuple[float, float]) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """The client lead's block and its coverage contributor. `life`: the order's push to its
    end (now while it runs)"""
    block = leadview.order_block(client, oid, table)
    if block is None:
        return None, {"kind": "client_lead", "status": "missing", "estimated": True,
                      "gaps": ["client_not_measured"]}
    gaps = []
    if not block["usage"]["api_calls"]:
        gaps.append("lead_not_sighted")
    # the lead's turns naming no order are a project figure (`report --orders`'
    # `reconciliation.projects`), never a gap of each order: they are no order's by definition.
    # What the client lost (a transcript gone with unread data, over-long lines skipped, calls
    # past the id bound) is a gap only of the orders it could concern: lost while the order
    # lived (its push to the later of its end and the lead's last call naming it), or calls
    # whose turns named it
    last = leadview.order_last(client, oid)
    hi = life[1] if last is None else max(life[1], last)
    gaps += leadview.lost_gaps(leadview.lost_data(client, project), oid, life[0], hi)
    priced = _priced(block["by_model"], table)
    status = "missing" if "lead_not_sighted" in gaps else ("partial" if gaps else "measured")
    return block, {"kind": "client_lead", "status": status, "estimated": True,
                   "api_calls": block["usage"]["api_calls"],
                   "sessions": len(block["sessions"]), "gaps": gaps + _price_gaps(priced)}


def order_cost(conn: sqlite3.Connection, o: sqlite3.Row, table: prices.Table,
               client: dict[str, Any], now: float | None = None) -> dict[str, Any]:
    """The order's cost object (inside the caller's read). `client`: the thin client's state,
    read-only (`leadview.client_state()`; {} when there is none)"""
    now = db.now() if now is None else now
    oid = o["order_id"]
    rows = conn.execute("SELECT * FROM sessions WHERE order_id = ? ORDER BY created_at,"
                        " session_id", (oid,)).fetchall()
    evs = _cluster_events(conn, oid)
    times = _times(conn, o, rows, evs, now)
    waiting = times.pop("_waiting")
    wait_spans = times.pop("_wait_spans")
    # the phases read the events in their own monotone view; every field above reads them raw,
    # as before (`reconciliation.vs_cost_fields` reports any difference)
    mono = phases.monotone(evs)
    mono_end = phases.end_of(mono)
    phase_end = (mono_end if mono_end is not None
                 else times["ended_at"] if times["ended_at"] is not None else now)
    order_evs = telemetry.order_events(conn, oid)
    phase_obj = phases.partition(
        pushed=times["pushed_at"], end=phase_end,
        released=times["released_at"], open_=times["ended_at"] is None, evs=mono,
        pauses=pause_spans(mono, now), waits=wait_spans,
        reviews=telemetry.reviews_of(conn, oid), cost_times=times,
        ci_internal=phases.internal_ci_windows(order_evs, phase_end),
        episodes=phases.flag_episodes(order_evs, phase_end, times["ended_at"] is None),
        session_events=phases.has_session_events(order_evs))
    sub_state = subagents.load(conn, oid)

    roles: dict[str, dict[str, Any]] = {}
    contributors: list[dict[str, Any]] = []
    models: dict[str, dict[str, Any]] = {}
    calls_read = calls_priced = 0.0
    with_usage = 0
    for s in rows:
        part = _session_parts(s, sub_state, table)
        contributors += part["contributors"]
        key = str(ROLE_KEYS.get(s["role"], s["role"]))
        r = roles.setdefault(key, {"sessions": 0, "own": {"usage": telemetry.total([]),
                                                          "by_model": {}, "_p": [0.0] * 3},
                                   "subagents": {"usage": telemetry.total([]),
                                                 "by_model": {}, "_p": [0.0] * 3}})
        r["sessions"] += 1
        if part["own"] is not None:
            with_usage += 1
            telemetry._add(r["own"]["usage"], part["own"])
        _merge_models(r["own"]["by_model"], part["own_by_model"])
        _acc(r["own"]["_p"], part["own_priced"])
        if part["sub"] is not None:
            telemetry._add(r["subagents"]["usage"], part["sub"]["usage"])
            _merge_models(r["subagents"]["by_model"], part["sub"]["by_model"])
        _acc(r["subagents"]["_p"], part["sub_priced"])
        for p in (part["own_priced"], part["sub_priced"]):
            calls_read += float(p["calls"])
            calls_priced += float(p["calls_priced"])
        _merge_models(models, part["own_by_model"])
        _merge_models(models, None if part["sub"] is None else part["sub"]["by_model"])

    block, client_c = _client_part(
        client, oid, o["project"], table,
        (times["pushed_at"], times["ended_at"] if times["ended_at"] is not None else now))
    contributors.append(client_c)
    client_usage = None if block is None else block["usage"]
    client_priced = _priced(None if block is None else block["by_model"], table)
    client_sub = _priced(None if block is None else block["subagents"]["by_model"], table)
    calls_read += float(client_priced["calls"])
    calls_priced += float(client_priced["calls_priced"])
    if block is not None:
        _merge_models(models, block["by_model"])

    usd_by_role: dict[str, Any] = {}
    for key in ("lead", "workers", "reviewers", "integrator", *sorted(
            k for k in roles if k not in ("lead", "workers", "reviewers", "integrator"))):
        r = roles.get(key)
        if r is None:
            usd_by_role[key] = {"usd": 0.0, "subagents": 0.0, "sessions": 0}
            continue
        r["usage"] = telemetry.total([r["own"]["usage"], r["subagents"]["usage"]])
        own, sub = r["own"].pop("_p"), r["subagents"].pop("_p")
        r["own"]["usd"], r["subagents"]["usd"] = _value(own), _value(sub)
        r["usd"] = _value([a + b for a, b in zip(own, sub, strict=True)])
        usd_by_role[key] = {"usd": r["usd"], "subagents": r["subagents"]["usd"],
                            "sessions": r["sessions"]}
    usd_by_role["client_lead"] = {
        "usd": client_priced["usd"] if block is not None else None,
        "subagents": client_sub["usd"] if block is not None else None,
        "sessions": 0 if block is None else len(block["sessions"])}

    cluster_usage = telemetry.total(r["usage"] for r in roles.values())
    all_usage = _usage_add(cluster_usage, client_usage)
    tokens = {k: all_usage.get(k) for k in CLASSES}
    priced_parts = [v["usd"] for k, v in usd_by_role.items()]
    usd_total: float | None = None
    for v in priced_parts:
        usd_total = _usd_add(usd_total, v)
    if not calls_priced:
        usd_total = None
    for model, c in models.items():
        c["estimated_usd"] = prices.estimate({model: c}, table)

    gaps = sorted({g for c in contributors for g in c["gaps"]}
                  | ({"order_still_running"} if o["state"] not in TERMINAL else set())
                  | ({"no_usage_measured"} if not calls_read else set()))
    lead_rows = [s for s in rows if s["role"] == "lead"]
    lead = roles.get("lead")
    order_folded = subagents.is_folded(o) or any(subagents.is_folded(s) for s in rows)
    out: dict[str, Any] = {
        "order_id": oid, "project": o["project"], "title": o["title"], "state": o["state"],
        **times,
        "usd_total": usd_total,
        "usd_complete": (usd_total is not None and calls_priced == calls_read
                         and not [g for g in gaps if g not in NOT_HIDING]),
        "usd_cluster": _sum_usd(r["usd"] for r in roles.values()),
        "usd_by_role": usd_by_role,
        "tokens_by_class": tokens,
        "models": dict(sorted(models.items())),
        "roles": {k: {"sessions": r["sessions"], "usage": r["usage"], "usd": r["usd"],
                      "own": r["own"], "subagents": r["subagents"]}
                  for k, r in sorted(roles.items())},
        "client_lead": None if block is None else {
            "usage": block["usage"], "by_model": block["by_model"], "usd": client_priced["usd"],
            "subagents": {"usage": block["subagents"]["usage"],
                          "by_model": block["subagents"]["by_model"],
                          "usd": client_sub["usd"]}},
        "estimated": bool(client_usage and client_usage.get("api_calls")),
        "coverage": {
            "contributors": contributors,
            "sessions": len(rows), "sessions_with_usage": with_usage,
            "sessions_ratio": None if not rows else round(with_usage / len(rows), 4),
            "calls_read": _num(calls_read), "calls_priced": _num(calls_priced),
            "calls_priced_ratio": None if not calls_read else round(calls_priced / calls_read,
                                                                    4)},
        "known_gaps": gaps,
        "lead_spend": _lead_spend(conn, oid, lead_rows, waiting,
                                  0.0 if lead is None else float(lead["usage"]["api_calls"]),
                                  None if lead is None else lead["usd"], table),
        "prices_as_of": table.describe()["as_of"],
        "phases": phase_obj,
    }
    if order_folded:
        out["subagents_folded"] = True
    return out


def _acc(acc: list[float], p: dict[str, Any]) -> None:
    """Add a priced part (`_priced`) into `[usd, calls, calls priced]`"""
    acc[0] += float(p["usd"] or 0.0)
    acc[1] += float(p["calls"])
    acc[2] += float(p["calls_priced"])


def _value(acc: list[float]) -> float | None:
    """The priced dollars of `[usd, calls, calls priced]`: 0.0 with no call, null when calls
    exist and none is priced"""
    usd, calls, priced = acc
    if not calls:
        return 0.0
    return round(usd, 4) if priced else None


def _sum_usd(values: Iterable[float | None]) -> float | None:
    out: float | None = None
    for v in values:
        out = _usd_add(out, v)
    return out


# -- the listing


def parse_time(text: str, now: float) -> float:
    """An ISO date or time (no zone: UTC), or a duration back from now (`30m`, `12h`, `7d`,
    `2w`)"""
    t = text.strip()
    units = {"m": 60, "h": 3600, "d": 86400, "w": 7 * 86400}
    if t and t[-1] in units and t[:-1].isdigit():
        return now - int(t[:-1]) * units[t[-1]]
    try:
        d = datetime.fromisoformat(t.replace("Z", "+00:00"))
    except ValueError:
        raise VerbError("bad_args", detail=f"not an ISO time nor a duration (30m, 12h, 7d,"
                        f" 2w): {text!r}") from None
    if d.tzinfo is None:
        d = d.replace(tzinfo=UTC)
    return d.timestamp()


def listing(conn: sqlite3.Connection, since: str, until: str | None = None,
            project: str | None = None, *, now: float | None = None,
            table: prices.Table | None = None) -> dict[str, Any]:
    """`report --orders`: every order pushed in [since, until) (of `project`), oldest first,
    each its cost object, and the reconciliation of every call read"""
    now = db.now() if now is None else now
    lo = parse_time(since, now)
    hi = None if until is None else parse_time(until, now)
    if hi is not None and hi < lo:
        raise VerbError("bad_args", detail="--until is before --since")
    table = table or prices.load()
    client = leadview.client_state()
    sql = "SELECT * FROM orders WHERE created_at >= ?"
    args: list[Any] = [lo]
    if hi is not None:
        sql += " AND created_at < ?"
        args.append(hi)
    if project is not None:
        sql += " AND project = ?"
        args.append(project)
    with db.read(conn):
        orders = conn.execute(sql + " ORDER BY created_at, order_id", args).fetchall()
        costs = [order_cost(conn, o, table, client, now) for o in orders]
        cluster = _cluster_reconcile(conn, costs)
        projects = sorted({c["project"] for c in costs} | ({project} if project else set()))
        totals = _project_totals(conn, costs, projects, client, table)
    client_r = leadview.reconcile(client, table, projects, [c["order_id"] for c in costs])
    return {"ok": True, "contract": CONTRACT, "since": lo, "until": hi, "project": project,
            "prices": table.describe(), "orders": costs,
            "reconciliation": {"cluster": cluster, "client_lead": client_r,
                               "projects": totals},
            "phase_aggregates": phases.aggregate(costs)}


#: The token classes and calls the project totals add up
TOTAL_KEYS = ("input", "cache_read", "cache_write", "output", "api_calls")
#: How far the two sides' priced dollars may differ: each part is rounded to 1/100 cent
USD_TOLERANCE = 0.01


def _part(usage: dict[str, Any] | None, usd: float | None, calls_priced: float
          ) -> dict[str, Any]:
    """A part of a project total: its usage, its calls priced and their dollars. Null, never
    0, when it has calls and none could be priced; `usd_partial` when only some were"""
    u = {k: _num(float((usage or {}).get(k) or 0)) for k in TOTAL_KEYS}
    calls = float(u["api_calls"])
    priced = min(float(calls_priced), calls)
    return {"usage": u, "usd": None if calls and not priced else round(usd or 0.0, 4),
            "calls_priced": _num(priced), "usd_partial": bool(priced and priced < calls)}


def _parts_add(parts: Iterable[dict[str, Any]]) -> dict[str, Any]:
    usage: dict[str, Any] = dict.fromkeys(TOTAL_KEYS, 0.0)
    usd = priced = 0.0
    for p in parts:
        for k in TOTAL_KEYS:
            usage[k] += float(p["usage"][k])
        usd += float(p["usd"] or 0.0)
        priced += float(p["calls_priced"])
    return _part(usage, usd, priced)


def _client_part_of(bm: dict[str, dict[str, Any]], table: prices.Table) -> dict[str, Any]:
    """A client bucket (exact counts per model) as a total part: its usage and priced dollars"""
    pr = _priced(leadview.shown(bm), table)
    return _part(leadview.usage_of(bm), pr["usd"], pr["calls_priced"])


def _project_totals(conn: sqlite3.Connection, costs: list[dict[str, Any]],
                    projects: list[str], client: dict[str, Any], table: prices.Table
                    ) -> dict[str, Any]:
    """Per project and overall: the listed orders' totals + the project-level leftovers (the
    project lead's turns naming no order, its turns naming orders not listed, other sessions',
    ignored and uncounted calls) against the reconciled total, rebuilt apart from the cost
    objects: every cluster session of the listed orders straight from the store (own
    transcript and subagents) plus every client-lead call of the project. Dollars are the
    priced part on both sides (`_part`: null when nothing in a part is priced, `usd_partial`
    when only some is); `balanced` when tokens agree exactly, calls and calls priced within
    rounding and dollars within a cent.
    Mixed periods, stated in `period`: the orders pushed in the window, the client lead all
    time (its buckets are not dated)"""
    def cluster_side(oids: list[str]) -> dict[str, Any]:
        out = []
        for oid in oids:
            state = subagents.load(conn, oid)
            for row in conn.execute("SELECT * FROM sessions WHERE order_id = ?", (oid,)):
                stored = json.loads(row["usage"]) if row["usage"] else {}
                bm = stored.get("by_model") if isinstance(stored, dict) else None
                own = _priced(bm if isinstance(bm, dict) else None, table)
                out.append(_part(telemetry.session_usage(row["usage"]), own["usd"],
                                 own["calls_priced"]))
                vendor = row["vendor"] if "vendor" in row.keys() else None
                view = subagents.session_view(state, row, vendor=vendor)
                if view is not None:
                    sub = _priced(view["by_model"], table)
                    out.append(_part(telemetry.models_usage(view["by_model"]), sub["usd"],
                                     sub["calls_priced"]))
        return _parts_add(out)

    read_at = (client.get("lead_usage") or {}).get("read_at") if isinstance(
        client.get("lead_usage"), dict) else None

    def block(mine: list[dict[str, Any]], p: str | None) -> dict[str, Any]:
        orders = _parts_add(_part(c["tokens_by_class"], c["usd_total"],
                                  c["coverage"]["calls_priced"]) for c in mine)
        orders["orders"] = len(mine)
        orders["orders_usd_complete"] = sum(1 for c in mine if c["usd_complete"])
        parts = leadview.project_parts(client, p, [c["order_id"] for c in mine])
        if parts is None:
            left = {k: _part(None, 0.0, 0) for k in leadview.LEFTOVERS}
            client_whole = _part(None, 0.0, 0)
        else:
            left = {k: _client_part_of(parts[k], table) for k in leadview.LEFTOVERS}
            client_whole = _parts_add(_client_part_of(bm, table) for bm in parts.values())
        un = parts["lead_not_tied_to_an_order"] if parts is not None else {}
        not_tied = {**left["lead_not_tied_to_an_order"], "period": "all_time",
                    "read_at": read_at, "measured": parts is not None,
                    "estimated_usd": prices.estimate(un, table) if parts is not None else None,
                    "unpriced_models": prices.unpriced(un, table)}
        left["lead_not_tied_to_an_order"] = not_tied
        total = _parts_add([cluster_side([c["order_id"] for c in mine]), client_whole])
        return _balance(orders, left, total)

    per = {p: block([c for c in costs if c["project"] == p], p) for p in projects}
    # overall: the listed projects summed (a project with no listed order only under --project)
    orders = _parts_add(b["orders"] for b in per.values())
    orders["orders"] = sum(b["orders"]["orders"] for b in per.values())
    orders["orders_usd_complete"] = sum(b["orders"]["orders_usd_complete"]
                                        for b in per.values())
    left = {k: _parts_add(b["leftovers"][k] for b in per.values()) for k in leadview.LEFTOVERS}
    nt = [b["lead_not_tied_to_an_order"] for b in per.values()]
    left["lead_not_tied_to_an_order"].update(
        period="all_time", read_at=read_at, measured=any(x["measured"] for x in nt),
        estimated_usd=(None if not nt or any(x["estimated_usd"] is None for x in nt)
                       else round(sum(x["estimated_usd"] for x in nt), 4)),
        unpriced_models=sorted({m for x in nt for m in x["unpriced_models"]}))
    overall = _balance(orders, left, _parts_add(b["reconciled_total"] for b in per.values()))
    return {"period": {"orders": "pushed in the window", "client_lead": "all_time"},
            "client_lead_read_at": read_at, "projects": per, "overall": overall}


def _balance(orders: dict[str, Any], left: dict[str, dict[str, Any]],
             total: dict[str, Any]) -> dict[str, Any]:
    """The identity: orders + leftovers = the reconciled total. `difference_usd` null when
    either side has no priced dollars; `balanced` needs the same tokens, calls and calls
    priced on both sides, and dollars within `USD_TOLERANCE` (or null on both)"""
    summed = _parts_add([orders, *left.values()])
    a, b = summed["usd"], total["usd"]
    diff = None if a is None or b is None else round(a - b, 4)

    def near(x: Any, y: Any) -> bool:
        return abs(float(x) - float(y)) < 0.01

    return {"orders": orders, "lead_not_tied_to_an_order": left["lead_not_tied_to_an_order"],
            "leftovers": left, "sum_of_parts": summed, "reconciled_total": total,
            "difference_usd": diff,
            "balanced": (all(summed["usage"][k] == total["usage"][k]
                             for k in TOTAL_KEYS if k != "api_calls")
                         and near(summed["usage"]["api_calls"], total["usage"]["api_calls"])
                         and near(summed["calls_priced"], total["calls_priced"])
                         and (abs(diff) <= USD_TOLERANCE if diff is not None
                              else a is None and b is None))}


def _calls_tokens(u: dict[str, Any]) -> dict[str, Any]:
    return {k: u.get(k) for k in ("input", "cache_read", "cache_write", "output", "api_calls")}


def _cluster_reconcile(conn: sqlite3.Connection, costs: list[dict[str, Any]]
                       ) -> dict[str, Any]:
    """A sum-of-parts check, not an independent recount: the listed orders' cluster-session
    calls summed straight from the store (each session's own count and its counted subagents)
    against the sum over the cost objects' roles, per project and overall. That the store
    holds every call of the transcripts is the counters' guarantee, which the tests check by
    recounting the transcripts on their own"""
    def side(oids: list[str]) -> dict[str, Any]:
        acc = telemetry.total([])
        for oid in oids:
            state = subagents.load(conn, oid)
            for row in conn.execute("SELECT * FROM sessions WHERE order_id = ?", (oid,)):
                telemetry._add(acc, telemetry.session_usage(row["usage"]) or telemetry.total([]))
                vendor = row["vendor"] if "vendor" in row.keys() else None
                view = subagents.session_view(state, row, vendor=vendor)
                if view is not None:
                    telemetry._add(acc, telemetry.models_usage(view["by_model"]))
        return _calls_tokens(acc)

    def orders_side(cs: list[dict[str, Any]]) -> dict[str, Any]:
        return _calls_tokens(telemetry.total(r["usage"] for c in cs
                                             for r in c["roles"].values()))

    out: dict[str, Any] = {"kind": "sum_of_parts", "projects": {}}
    for p in sorted({c["project"] for c in costs}):
        mine = [c for c in costs if c["project"] == p]
        store, summed = side([c["order_id"] for c in mine]), orders_side(mine)
        out["projects"][p] = {"store": store, "sum_over_orders": summed,
                              "balanced": store == summed}
    store, summed = side([c["order_id"] for c in costs]), orders_side(costs)
    out["overall"] = {"store": store, "sum_over_orders": summed, "balanced": store == summed}
    return out


def single(conn: sqlite3.Connection, order_id: str) -> dict[str, Any]:
    """The cost object of one order (`report --order`'s `cost`)"""
    with db.read(conn):
        o = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        if o is None:
            raise VerbError("unknown_order", order_id=order_id)
        return order_cost(conn, o, prices.load(), leadview.client_state())

