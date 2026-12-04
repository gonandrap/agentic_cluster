"""The dependency graph as the UI reads it (design 3.9): nodes and edges of one project

Step 11 builds the graph module (`cluster.graph`); until its read function is in place this is
the UI's own read of the `orders`, `tasks` and `edges` tables, behind one function so it can be
swapped for step 11's without touching the rest of the UI.
"""

import json
import sqlite3
from typing import Any

#: Orders whose node is always drawn; terminal ones appear only when an edge names them
OPEN_ORDER_STATES = ("held", "starting", "running", "paused", "finishing", "ready_for_main")


def read_graph(conn: sqlite3.Connection, project: str) -> dict[str, Any]:
    """`{nodes: [{type, id, order_id, title, state}], edges: [{edge_id, kind, state, reason,
    from_type, from, to_type, to, paths, created_at}]}` for `project`; the caller holds the
    read snapshot. Edges are every edge of the project, active and dropped, oldest first."""
    edges = [{"edge_id": e["edge_id"], "kind": e["kind"], "state": e["state"],
              "reason": e["reason"], "from_type": e["from_type"], "from": e["from_id"],
              "to_type": e["to_type"], "to": e["to_id"],
              "paths": json.loads(e["paths"]) if e["paths"] else [],
              "created_at": e["created_at"]}
             for e in conn.execute("SELECT * FROM edges WHERE project = ?"
                                   " ORDER BY created_at, rowid", (project,))]
    named = {(e[side + "_type"], e[side]) for e in edges for side in ("from", "to")}
    nodes: list[dict[str, Any]] = []
    orders = conn.execute("SELECT order_id, title, state FROM orders WHERE project = ?"
                          " ORDER BY created_at, rowid", (project,)).fetchall()
    shown = [o for o in orders
             if o["state"] in OPEN_ORDER_STATES or ("order", o["order_id"]) in named]
    for o in shown:
        nodes.append({"type": "order", "id": o["order_id"], "order_id": o["order_id"],
                      "title": o["title"], "state": o["state"]})
        for t in conn.execute("SELECT task_id, title, state FROM tasks WHERE order_id = ?"
                              " ORDER BY created_at, rowid", (o["order_id"],)):
            nodes.append({"type": "task", "id": t["task_id"], "order_id": o["order_id"],
                          "title": t["title"], "state": t["state"]})
    return {"nodes": nodes, "edges": edges}
