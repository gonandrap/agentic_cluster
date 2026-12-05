"""The event log and its cursor (design 2.3, 3.1)

Events are appended in the same transaction as the change they report. A consumer's cursor is
the last `id` it handled: `read_after(N)` returns `id > N` in id order with `next_after`. Writes
serialise under BEGIN IMMEDIATE, so ids commit in order and a reader never skips one.
"""

import json
import sqlite3
from typing import Any

from . import CONTRACT, db

TYPES = frozenset({
    "accepted", "rejected", "command_failed", "cluster_state", "task_state", "session",
    "question", "claimed", "escalated", "answered", "answer_refused", "question_withdrawn",
    "edge", "edge_dropped", "pr_opened", "pr_state", "integrated", "needs_repair", "synced",
    "ready_for_main", "merged", "guard_refused", "learning", "stalled", "cleaned",
    "queue_error", "guard_unavailable", "ci_not_reported", "ci_check_skipped",
    "client_feedback", "reviewed", "reopen",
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


def read_after(conn: sqlite3.Connection, after: int, limit: int = 100) -> dict[str, Any]:
    """Events with `id > after`, oldest first, at most `limit`; `next_after` is the new cursor"""
    limit = max(1, min(limit, MAX_LIMIT))
    rows = db.retrying(lambda: conn.execute(
        "SELECT id, ts, type, project, order_id, cluster_id, payload FROM events"
        " WHERE id > ? ORDER BY id LIMIT ?", (after, limit)).fetchall(),
        db.deadline_of(conn), "events", conn)
    items = [envelope(r) for r in rows]
    return {"events": items, "next_after": items[-1]["id"] if items else after}
