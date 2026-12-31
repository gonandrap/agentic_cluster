# cluster hook protocol 1
"""The event log and its cursor (design 2.3, 3.1)

Events are appended in the same transaction as the change they report. A consumer's cursor is
the last `id` it handled: `read_after(N)` returns `id > N` in id order with `next_after`. Writes
serialise under BEGIN IMMEDIATE, so ids commit in order and a reader never skips one.

Filters (`project`, `order_id`) narrow a read to one project's or one order's events. A filtered
read first takes the highest id now (`hi`) and reads only up to it; when fewer than `limit`
events matched, every id up to `hi` was looked at, so `next_after` is `hi` and the next read
does not scan the other projects' events again. `tail(n)` returns the last `n` matching events
(oldest first) and `next_after` = `hi`: a new consumer starts near the end without a cursor.
"""

import json
import sqlite3
from typing import Any

from . import CONTRACT, db

TYPES = frozenset({
    "accepted", "rejected", "command_failed", "cluster_state", "task_state", "session",
    "question", "claimed", "escalated", "answered", "answer_refused", "question_withdrawn",
    "answer_delivered",
    "edge", "edge_dropped", "pr_opened", "pr_state", "integrated", "needs_repair", "synced",
    "ready_for_main", "merged", "guard_refused", "learning", "stalled", "cleaned",
    "queue_error", "guard_unavailable", "ci_not_reported", "ci_check_skipped",
    "client_feedback", "reviewed", "reopen", "order_wait", "review_redrive", "guard_unknown",
    "final_read_failing", "stall_cleared", "claude_unscoped", "turn_recovery",
    "experiment_created", "experiment_state", "experiment_judged", "experiment_decided",
    "verb_denied",
})
MAX_LIMIT = 1000


def append(conn: sqlite3.Connection, type_: str, *, project: str | None = None,
           order_id: str | None = None, cluster_id: str | None = None,
           ts: float | None = None, **fields: Any) -> int:
    """Append one event inside the caller's write transaction; returns its id"""
    if type_ not in TYPES:
        raise ValueError(f"unknown event type {type_!r}")
    db.require_write(conn)
    cur = conn.execute(
        "INSERT INTO events (ts, type, project, order_id, cluster_id, payload)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (db.now() if ts is None else ts, type_, project, order_id, cluster_id,
         json.dumps(fields, sort_keys=True)))
    return int(cur.lastrowid or 0)


def append_for_order(conn: sqlite3.Connection, type_: str, order_id: str,
                     ts: float | None = None, **fields: Any) -> int:
    """Append an event whose envelope (project, cluster_id) comes from the order's row"""
    row = conn.execute("SELECT project, cluster_id FROM orders WHERE order_id = ?",
                       (order_id,)).fetchone()
    project, cluster_id = (row["project"], row["cluster_id"]) if row else (None, None)
    return append(conn, type_, project=project, order_id=order_id, cluster_id=cluster_id,
                  ts=ts, **fields)


def envelope(row: sqlite3.Row) -> dict[str, Any]:
    return {"id": row["id"], "ts": row["ts"], "contract": CONTRACT, "type": row["type"],
            "project": row["project"], "order_id": row["order_id"],
            "cluster_id": row["cluster_id"], **json.loads(row["payload"])}


def _filters(project: str | None, order_id: str | None) -> tuple[str, list[Any]]:
    sql, args = "", []
    if project is not None:
        sql += " AND project = ?"
        args.append(project)
    if order_id is not None:
        sql += " AND order_id = ?"
        args.append(order_id)
    return sql, args


_COLUMNS = "SELECT id, ts, type, project, order_id, cluster_id, payload FROM events"


def _high(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT COALESCE(MAX(id), 0) FROM events").fetchone()[0])


def read_after(conn: sqlite3.Connection, after: int, limit: int = 100,
               project: str | None = None, order_id: str | None = None) -> dict[str, Any]:
    """Events with `id > after`, oldest first, at most `limit`; `next_after` is the new cursor.
    With `project` / `order_id`, only matching events (see the module's note on the cursor)"""
    limit = max(1, min(limit, MAX_LIMIT))
    if project is not None or order_id is not None:
        where, args = _filters(project, order_id)

        def filtered() -> tuple[int, list[sqlite3.Row]]:
            hi = _high(conn)
            return hi, conn.execute(_COLUMNS + " WHERE id > ? AND id <= ?" + where
                                    + " ORDER BY id LIMIT ?",
                                    (after, hi, *args, limit)).fetchall()

        hi, found = db.retrying(filtered, db.deadline_of(conn), "events", conn)
        items = [envelope(r) for r in found]
        if len(items) < limit:
            return {"events": items, "next_after": max(after, hi)}
        return {"events": items, "next_after": items[-1]["id"]}
    rows = db.retrying(lambda: conn.execute(
        "SELECT id, ts, type, project, order_id, cluster_id, payload FROM events"
        " WHERE id > ? ORDER BY id LIMIT ?", (after, limit)).fetchall(),
        db.deadline_of(conn), "events", conn)
    items = [envelope(r) for r in rows]
    return {"events": items, "next_after": items[-1]["id"] if items else after}


def tail(conn: sqlite3.Connection, n: int, project: str | None = None,
         order_id: str | None = None) -> dict[str, Any]:
    """The last `n` matching events, oldest first; `next_after` is the highest event id now,
    so `read_after(next_after)` with the same filters continues from here"""
    n = max(1, min(n, MAX_LIMIT))
    where, args = _filters(project, order_id)

    def last() -> tuple[int, list[sqlite3.Row]]:
        hi = _high(conn)
        return hi, conn.execute(_COLUMNS + " WHERE id <= ?" + where + " ORDER BY id DESC"
                                " LIMIT ?", (hi, *args, n)).fetchall()

    hi, found = db.retrying(last, db.deadline_of(conn), "events", conn)
    return {"events": [envelope(r) for r in reversed(found)], "next_after": hi}

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
