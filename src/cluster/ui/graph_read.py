# cluster hook protocol 1
"""The dependency graph as the UI reads it (design 3.9): nodes and edges of one project

Step 11 builds the graph module (`cluster.graph`); until its read function is in place this is
the UI's own read of the `orders`, `tasks` and `edges` tables, behind one function so it can be
swapped for step 11's without touching the rest of the UI.

Only what bears on open work, and bounded (the page polls it every few seconds): active edges
with at least one open end, dropped edges whose both ends are still open, the newest
`MAX_EDGES`; nodes are the open orders, their tasks, and whatever a kept edge names, at most
`MAX_NODES`. An order is open while it is not terminal; a task while it is not terminal and its
order is open.
"""

import json
import sqlite3
from typing import Any

from .. import machines

OPEN_ORDER_STATES = tuple(sorted(machines.CLUSTER.states - machines.CLUSTER.terminal))
#: `integrated` has one move (the lead's reopen) but is not open work
OPEN_TASK_STATES = tuple(sorted(machines.TASK.states - machines.TASK.terminal
                                - {"integrated"}))
DEAD_TASK_STATES = tuple(sorted(machines.TASK.terminal))
MAX_EDGES = 300
MAX_NODES = 500
TITLE_MAX = 120


def _clip(title: str) -> str:
    return title if len(title) <= TITLE_MAX else title[: TITLE_MAX - 1] + "…"


def _marks(values: tuple[str, ...]) -> str:
    return ", ".join("?" for _ in values)


def read_graph(conn: sqlite3.Connection, project: str) -> dict[str, Any]:
    """`{nodes: [{type, id, order_id, title, state}], edges: [{edge_id, kind, state, reason,
    from_type, from, to_type, to, paths, created_at, level, from_order, to_order}], truncated}`
    for `project`; the caller holds the read snapshot. Edges oldest first."""
    oo = _marks(OPEN_ORDER_STATES)
    ot = _marks(OPEN_TASK_STATES)
    dt = _marks(DEAD_TASK_STATES)
    open_cte = (
        f"WITH oo AS (SELECT order_id AS id FROM orders WHERE project = ? AND state IN ({oo})),"
        f" ot AS (SELECT task_id AS id FROM tasks WHERE order_id IN (SELECT id FROM oo)"
        f" AND state IN ({ot}))")
    is_open = ("((e.{side}_type = 'order' AND e.{side}_id IN (SELECT id FROM oo))"
               " OR (e.{side}_type = 'task' AND e.{side}_id IN (SELECT id FROM ot)))")
    frm, to = is_open.format(side="from"), is_open.format(side="to")
    # Active cross-order task -> task edges keep holding the dependent order's PR to main even
    # after both tasks are `integrated`, while both orders stay open and neither task is dead.
    cross_order = (
        f"(e.from_type = 'task' AND e.to_type = 'task'"
        f" AND ft.order_id IN (SELECT id FROM oo) AND tt.order_id IN (SELECT id FROM oo)"
        f" AND ft.order_id != tt.order_id"
        f" AND ft.state NOT IN ({dt}) AND tt.state NOT IN ({dt}))")
    rows = conn.execute(
        f"{open_cte} SELECT e.*,"
        " CASE WHEN e.from_type = 'order' THEN e.from_id ELSE ft.order_id END AS from_order,"
        " CASE WHEN e.to_type = 'order' THEN e.to_id ELSE tt.order_id END AS to_order"
        " FROM edges e"
        " LEFT JOIN tasks ft ON e.from_type = 'task' AND ft.task_id = e.from_id"
        " LEFT JOIN tasks tt ON e.to_type = 'task' AND tt.task_id = e.to_id"
        " WHERE e.project = ? AND ("
        f" (e.state = 'active' AND ({frm} OR {to} OR {cross_order}))"
        f" OR (e.state = 'dropped' AND {frm} AND {to}))"
        " ORDER BY e.created_at DESC, e.rowid DESC LIMIT ?",
        (project, *OPEN_ORDER_STATES, *OPEN_TASK_STATES, project,
         *DEAD_TASK_STATES, *DEAD_TASK_STATES, MAX_EDGES + 1)).fetchall()
    truncated = len(rows) > MAX_EDGES
    edges = [{"edge_id": e["edge_id"], "kind": e["kind"], "state": e["state"],
              "reason": e["reason"], "from_type": e["from_type"], "from": e["from_id"],
              "to_type": e["to_type"], "to": e["to_id"],
              "paths": json.loads(e["paths"]) if e["paths"] else [],
              "created_at": e["created_at"],
              "level": ("order" if (e["from_type"] == "order" or e["to_type"] == "order"
                                    or e["from_order"] != e["to_order"]) else "task"),
              "from_order": e["from_order"], "to_order": e["to_order"]}
             for e in reversed(rows[:MAX_EDGES])]

    nodes: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    def node(type_: str, id_: str, order_id: str, title: str, state: str) -> None:
        nonlocal truncated
        if (type_, id_) in seen:
            return
        if len(nodes) >= MAX_NODES:
            truncated = True
            return
        seen.add((type_, id_))
        nodes.append({"type": type_, "id": id_, "order_id": order_id,
                      "title": _clip(title), "state": state})

    for o in conn.execute(f"SELECT order_id, title, state FROM orders WHERE project = ?"
                          f" AND state IN ({oo}) ORDER BY created_at, rowid",
                          (project, *OPEN_ORDER_STATES)).fetchall():
        node("order", o["order_id"], o["order_id"], o["title"], o["state"])
        for t in conn.execute("SELECT task_id, title, state FROM tasks WHERE order_id = ?"
                              " ORDER BY created_at, rowid", (o["order_id"],)):
            node("task", t["task_id"], o["order_id"], t["title"], t["state"])
    for e in edges:  # an end outside the open set that a kept edge still names
        for side in ("from", "to"):
            type_, id_ = e[side + "_type"], e[side]
            if (type_, id_) in seen:
                continue
            if type_ == "order":
                r = conn.execute("SELECT order_id, title, state FROM orders WHERE order_id = ?",
                                 (id_,)).fetchone()
            else:
                r = conn.execute("SELECT order_id, title, state FROM tasks WHERE task_id = ?",
                                 (id_,)).fetchone()
            if r is not None:
                node(type_, id_, r["order_id"], r["title"], r["state"])
    return {"nodes": nodes, "edges": edges, "truncated": truncated}

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
