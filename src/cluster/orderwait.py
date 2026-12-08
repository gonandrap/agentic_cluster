"""An order held at `finishing` by another order: when the wait began, and its history

The graph holds an order's PR to the default branch while an order-level edge (declared, or
observed between tasks of two orders) points at an order that has not merged
(`graph.order_blockers`). This module only records that wait; it never decides it (the graph
does) and never changes when edges are drawn or satisfied.

    meta queue/<order_id>/order_wait   {since, edges, on}: the wait under way, written by the
                                       merge queue's `finishing` step the first time it sees
                                       the hold (`note`)

`since` is when the wait began: the later of the order's last entry into `finishing` and the
earliest of the holding edges' creation. The wait ends (`end`) when the queue finds the order
ready for main, or when the order leaves `finishing` by any move (`machines.move_order`); each
end appends an `order_wait` event `{phase: ended, since, until, waited_s, edges, on, reason}`,
and `note` appends `{phase: started, since, edges, on}` once per wait. `cluster report` sums
the ended ones (`waited_on_orders_s`).

Imports only `db` and `events`, so `machines` can call `end` from every move.
"""

import json
import sqlite3
from collections.abc import Sequence
from typing import Any

from . import db, events

#: The `meta` key of an order's wait under way
KEY = "queue/{order_id}/order_wait"


def key(order_id: str) -> str:
    return KEY.format(order_id=order_id)


def current(conn: sqlite3.Connection, order_id: str) -> dict[str, Any] | None:
    """The wait under way as the queue recorded it, or None. Opens no transaction"""
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key(order_id),)).fetchone()
    if row is None or row[0] is None:
        return None
    try:
        value = json.loads(row[0])
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def entered_finishing(conn: sqlite3.Connection, order_id: str) -> float | None:
    """When the order last moved into `finishing` (its `cluster_state` event), or None"""
    for r in conn.execute("SELECT ts, payload FROM events WHERE order_id = ? AND"
                          " type = 'cluster_state' ORDER BY id DESC", (order_id,)):
        try:
            to = json.loads(r[1]).get("to")
        except (ValueError, AttributeError):
            continue
        if to == "finishing":
            return float(r[0])
    return None


def started_at(conn: sqlite3.Connection, order_id: str, edge_created: Sequence[float],
               now: float) -> float:
    """When a wait on these edges began: the later of the last entry into `finishing` and the
    earliest edge's creation, never after `now`"""
    marks = [t for t in (entered_finishing(conn, order_id),
                         min(edge_created) if edge_created else None) if t is not None]
    return min(now, max(marks)) if marks else now


def note(conn: sqlite3.Connection, order_id: str, edge_ids: Sequence[str],
         on: Sequence[str], since: float, now: float) -> bool:
    """The queue saw the order held by these edges (on these orders): record the wait the
    first time (`order_wait` `started`), refresh its edges when they changed; `since` stays.
    Takes its own write only when something changes; True if it wrote"""
    edges_now, on_now = sorted(set(edge_ids)), sorted(set(on))
    seen = current(conn, order_id)
    if seen is not None and seen.get("edges") == edges_now and seen.get("on") == on_now:
        return False
    with db.write(conn):
        seen = current(conn, order_id)
        if seen is not None and seen.get("edges") == edges_now and seen.get("on") == on_now:
            return False
        first = seen is None
        value = {"since": since if first else seen.get("since", since), "edges": edges_now,
                 "on": on_now}
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                     (key(order_id), json.dumps(value, sort_keys=True)))
        if first:
            events.append_for_order(conn, "order_wait", order_id, ts=now, phase="started",
                                    since=value["since"], edges=edges_now, on=on_now)
    return True


def state_events(conn: sqlite3.Connection, order_id: str) -> list[tuple[float, dict[str, Any]]]:
    """The order's `cluster_state` events as `(ts, payload)`, in commit order (ids). A `ts`
    earlier than an event committed before it (clock skew) is raised to that one's: a later
    commit never happened earlier, and no duration built on these can come out negative"""
    out: list[tuple[float, dict[str, Any]]] = []
    last: float | None = None
    for r in conn.execute("SELECT ts, payload FROM events WHERE order_id = ? AND"
                          " type = 'cluster_state' ORDER BY id", (order_id,)):
        try:
            p = json.loads(r[1])
        except ValueError:
            continue
        if not isinstance(p, dict):
            continue
        ts = float(r[0]) if last is None else max(last, float(r[0]))
        last = ts
        out.append((ts, p))
    return out


def pause_spans(evs: list[tuple[float, dict[str, Any]]], now: float
                ) -> list[tuple[float, float, str]]:
    """The order's pauses as `(start, end, reason)`, from its `cluster_state` events
    (`state_events`): a move to `paused` or a hold in place (`held: true`) starts one; the
    move out of `paused`, the hold lifted (`held: false`) or the order's end closes it; one
    still on ends at `now`. Split where a pause changes its reason (a usage-limit pause the
    client takes over: `from` = `to`). The one derivation of paused time: `pauses`,
    `unpaused`, the order cost and the report's phases all read it"""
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


def pauses(conn: sqlite3.Connection, order_id: str, now: float) -> list[tuple[float, float]]:
    """The order's pauses as `(start, end)`: `pause_spans` with the splits by reason joined
    again (one pause, however many reasons it had)"""
    out: list[tuple[float, float]] = []
    for a, b, _ in pause_spans(state_events(conn, order_id), now):
        if out and out[-1][1] == a:
            out[-1] = (out[-1][0], b)
        else:
            out.append((a, b))
    return out


def unpaused(conn: sqlite3.Connection, order_id: str, start: float, end: float) -> float:
    """Seconds of `[start, end]` the order was not paused (nor held in place)"""
    total = max(0.0, end - start)
    for a, b in pauses(conn, order_id, end):
        total -= max(0.0, min(b, end) - max(a, start))
    return max(0.0, total)


def last_unpaused(conn: sqlite3.Connection, order_id: str, now: float) -> float | None:
    """When the order's last pause ended (None: never paused); `now` while one is on"""
    spans = pauses(conn, order_id, now)
    return spans[-1][1] if spans else None


#: Order states after which an order never changes
TERMINAL = ("merged", "cancelled", "failed")


def _first_ts(conn: sqlite3.Connection, sql: str, args: tuple[Any, ...]) -> float | None:
    row = conn.execute(sql, args).fetchone()
    return float(row[0]) if row is not None and row[0] is not None else None


def cleared_at(conn: sqlite3.Connection, edge_ids: Sequence[str], now: float) -> float:
    """When the last of these holding edges stopped holding: each one's drop, or its target
    order's merge (an observed edge: its target's end, merged or not); `now` while any still
    holds or the time is not in the store"""
    times = []
    for eid in edge_ids:
        e = conn.execute(
            "SELECT e.kind, e.state, CASE WHEN e.to_type = 'order' THEN e.to_id ELSE t.order_id"
            " END AS to_order FROM edges e LEFT JOIN tasks t ON e.to_type = 'task' AND"
            " t.task_id = e.to_id WHERE e.edge_id = ?", (eid,)).fetchone()
        if e is None:
            return now
        found = []
        if e["state"] != "active":
            found.append(_first_ts(conn, "SELECT MIN(ts) FROM events WHERE type = 'edge_dropped'"
                                   " AND json_extract(payload, '$.edge_id') = ?", (eid,)))
        if e["to_order"] is not None:
            ends = ("merged", "cancelled", "failed") if e["kind"] == "observed" else ("merged",)
            marks = ", ".join("?" for _ in ends)
            found.append(_first_ts(
                conn, "SELECT MIN(ts) FROM events WHERE type = 'cluster_state' AND order_id = ?"
                f" AND json_extract(payload, '$.to') IN ({marks})", (e["to_order"], *ends)))
        known = [t for t in found if t is not None]
        if not known:
            return now
        times.append(min(known))
    return min(now, max(times)) if times else now


def settle(conn: sqlite3.Connection, order_id: str, seen: dict[str, Any], now: float,
           reason: str) -> dict[str, Any]:
    """The ended form of a recorded wait: it ends when its edges stopped holding (a merge
    during a pause ends it at the merge, not at the first tick after resume), never after
    `now`; `waited_s` counts only unpaused time, `paused_s` the rest"""
    since = float(seen.get("since") or now)
    until = max(since, cleared_at(conn, seen.get("edges") or [], now))
    waited = unpaused(conn, order_id, since, until)
    return {"since": since, "until": until, "waited_s": round(waited, 1),
            "paused_s": round(max(0.0, until - since - waited), 1),
            "edges": seen.get("edges") or [], "on": seen.get("on") or [], "reason": reason}


def end(conn: sqlite3.Connection, order_id: str, now: float, reason: str) -> bool:
    """Inside the caller's write: the wait under way (if any) ended (`settle`); `order_wait`
    `ended` with how long it lasted, and the key removed. True if there was one"""
    db.require_write(conn)
    seen = current(conn, order_id)
    if seen is None:
        return False
    conn.execute("DELETE FROM meta WHERE key = ?", (key(order_id),))
    events.append_for_order(conn, "order_wait", order_id, ts=now, phase="ended",
                            **settle(conn, order_id, seen, now, reason))
    return True


def finish(conn: sqlite3.Connection, order_id: str, now: float, reason: str) -> bool:
    """`end` in a write of its own, taken only when a wait is under way"""
    if current(conn, order_id) is None:
        return False
    with db.write(conn):
        return end(conn, order_id, now, reason)


def history(conn: sqlite3.Connection, order_id: str) -> list[dict[str, Any]]:
    """The order's ended waits, oldest first: `{since, until, waited_s, edges, on, reason}`.
    Opens no transaction"""
    out = []
    for r in conn.execute("SELECT payload FROM events WHERE order_id = ? AND type = 'order_wait'"
                          " ORDER BY id", (order_id,)):
        try:
            p = json.loads(r[0])
        except ValueError:
            continue
        if isinstance(p, dict) and p.get("phase") == "ended":
            out.append({k: p.get(k) for k in ("since", "until", "waited_s", "paused_s",
                                               "edges", "on", "reason")})
    return out
