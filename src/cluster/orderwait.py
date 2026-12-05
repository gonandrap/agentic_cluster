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


def end(conn: sqlite3.Connection, order_id: str, now: float, reason: str) -> bool:
    """Inside the caller's write: the wait under way (if any) ended; `order_wait` `ended` with
    how long it lasted, and the key removed. True if there was one"""
    db.require_write(conn)
    seen = current(conn, order_id)
    if seen is None:
        return False
    conn.execute("DELETE FROM meta WHERE key = ?", (key(order_id),))
    since = float(seen.get("since") or now)
    events.append_for_order(conn, "order_wait", order_id, ts=now, phase="ended", since=since,
                            until=now, waited_s=round(max(0.0, now - since), 1),
                            edges=seen.get("edges") or [], on=seen.get("on") or [],
                            reason=reason)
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
            out.append({k: p.get(k) for k in ("since", "until", "waited_s", "edges", "on",
                                               "reason")})
    return out
