"""The dependency graph (design 3.9): edges, cycles, readiness, dead targets, `tick`

Nodes are orders and tasks (sessions hang off them in the read view). An edge
`from -> to` means *from waits for to*. Two kinds, one table (`edges`):

- **declared**: an order's `push --depends-on` (inserted by `orders.push`) and a task's
  `task new --depends-on` (`add_declared_task_deps`). Between tasks it blocks spawn; between
  orders it blocks the later cluster's PR to `main` until the earlier merges. A new edge that
  would close a cycle is refused (`cycle`). A dead target (`failed`, `cancelled`) fails the
  dependent; the edge stays.
- **observed**: two live tasks of the project share a path (`overlap`). Later-created depends on
  earlier. Within one order it blocks the dependent's merge into the cluster branch; across
  orders it blocks the dependent cluster's PR to `main`. An edge to a dead target is dropped
  (`edge_dropped`, `target_dead`); the lead may drop one (`lead_override`).

Every edge lives on one of two levels, and a cycle is checked on its level: a **task** edge
(both ends tasks of one order) orders merges into the cluster branch; an **order** edge
(declared between orders, or observed between tasks of two orders, projected onto them) orders
PRs to `main`. Containment (an order waits for its tasks) never points back, so the two levels
cannot form a cycle together.

All writes happen inside `db.write()`; state moves only through `machines.move_*`. `tick` is
the supervisor's entry point: per project, one BEGIN IMMEDIATE transaction, so concurrent and
repeated calls serialise and the same overlap never yields a second edge or event.
"""

import json
import sqlite3
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass, field
from typing import Any, Literal

from . import CONTRACT, db, events, ids, machines, overlap
from .errors import VerbError

DEAD_TASK = ("failed", "cancelled")
DEAD_ORDER = ("cancelled", "failed")
TERMINAL_ORDER = ("merged", "cancelled", "failed")
#: Tasks whose worktree can still change (pending has none yet)
LIVE_TASK = ("running", "asking", "in_queue", "repair")
#: The `messages.sender` of what the graph tells a lead
SENDER = "supervisor"
#: Paths quoted in a message to the lead; the edge row keeps all of them
MESSAGE_PATHS = 3

Level = Literal["task", "order"]


# -- edges as rows --------------------------------------------------------------------------


@dataclass(frozen=True)
class Edge:
    edge_id: str
    project: str
    kind: str
    from_type: str
    from_id: str
    to_type: str
    to_id: str
    paths: tuple[str, ...]
    state: str
    reason: str | None
    created_at: float
    from_order: str | None
    to_order: str | None
    to_task_state: str | None
    to_order_state: str | None

    @property
    def level(self) -> Level:
        if self.from_type == self.to_type == "task" and self.from_order == self.to_order:
            return "task"
        return "order"

    @property
    def ends(self) -> tuple[str, str]:
        """The edge's (from, to) on its level"""
        if self.level == "task":
            return self.from_id, self.to_id
        return self.from_order or self.from_id, self.to_order or self.to_id

    @property
    def target_dead(self) -> bool:
        if self.to_type == "task" and (self.to_task_state is None
                                       or self.to_task_state in DEAD_TASK):
            return True
        return self.to_order_state is None or self.to_order_state in DEAD_ORDER

    @property
    def satisfied(self) -> bool:
        """The dependent no longer waits on it. A dropped edge never blocks; an observed edge
        to a dead target does not either (the next tick drops it); a declared edge to a dead
        target keeps blocking (its dependent fails)"""
        if self.state != "active":
            return True
        if self.kind == "observed" and self.target_dead:
            return True
        if self.level == "task":
            return self.to_task_state == "integrated"
        return self.to_order_state == "merged"


_EDGE_SQL = """
SELECT e.*,
       CASE WHEN e.from_type = 'order' THEN e.from_id ELSE ft.order_id END AS from_order,
       CASE WHEN e.to_type = 'order' THEN e.to_id ELSE tt.order_id END AS to_order,
       tt.state AS to_task_state,
       tor.state AS to_order_state
FROM edges e
LEFT JOIN tasks ft ON e.from_type = 'task' AND ft.task_id = e.from_id
LEFT JOIN tasks tt ON e.to_type = 'task' AND tt.task_id = e.to_id
LEFT JOIN orders tor
  ON tor.order_id = CASE WHEN e.to_type = 'order' THEN e.to_id ELSE tt.order_id END
"""


def _edge(row: sqlite3.Row) -> Edge:
    return Edge(edge_id=row["edge_id"], project=row["project"], kind=row["kind"],
                from_type=row["from_type"], from_id=row["from_id"], to_type=row["to_type"],
                to_id=row["to_id"], paths=tuple(json.loads(row["paths"] or "[]")),
                state=row["state"], reason=row["reason"], created_at=row["created_at"],
                from_order=row["from_order"], to_order=row["to_order"],
                to_task_state=row["to_task_state"], to_order_state=row["to_order_state"])


def edges(conn: sqlite3.Connection, project: str, *, active_only: bool = True) -> list[Edge]:
    where = "WHERE e.project = ?" + (" AND e.state = 'active'" if active_only else "")
    return [_edge(r) for r in conn.execute(
        f"{_EDGE_SQL} {where} ORDER BY e.created_at, e.rowid", (project,))]


def _edges_from(conn: sqlite3.Connection, from_type: str, from_id: str) -> list[Edge]:
    return [_edge(r) for r in conn.execute(
        f"{_EDGE_SQL} WHERE e.from_type = ? AND e.from_id = ? AND e.state = 'active'"
        " ORDER BY e.created_at, e.rowid", (from_type, from_id))]


# -- cycles ---------------------------------------------------------------------------------


def _node(conn: sqlite3.Connection, type_: str, id_: str) -> sqlite3.Row:
    """(order_id, project) of a node"""
    if type_ == "task":
        row = conn.execute("SELECT t.order_id, o.project FROM tasks t JOIN orders o"
                           " ON o.order_id = t.order_id WHERE t.task_id = ?", (id_,)).fetchone()
    elif type_ == "order":
        row = conn.execute("SELECT order_id, project FROM orders WHERE order_id = ?",
                           (id_,)).fetchone()
    else:
        raise ValueError(f"unknown node type {type_!r}")
    if row is None:
        raise VerbError(f"unknown_{type_}", **{f"{type_}_id": id_})
    return row


def _level_of(from_type: str, from_order: str, to_type: str, to_order: str) -> Level:
    return "task" if from_type == to_type == "task" and from_order == to_order else "order"


def _reaches(adjacency: dict[str, set[str]], start: str, goal: str) -> bool:
    seen: set[str] = set()
    stack = [start]
    while stack:
        node = stack.pop()
        if node == goal:
            return True
        if node in seen:
            continue
        seen.add(node)
        stack.extend(adjacency.get(node, ()))
    return False


def _adjacency(active: Iterable[Edge], level: Level) -> dict[str, set[str]]:
    adj: dict[str, set[str]] = {}
    for e in active:
        if e.state == "active" and e.level == level:
            a, b = e.ends
            adj.setdefault(a, set()).add(b)
    return adj


def would_cycle(conn: sqlite3.Connection, from_type: str, from_id: str, to_type: str,
                to_id: str) -> bool:
    """True if the edge `from -> to` would close a cycle among the project's active edges on
    its level (a self-loop included)"""
    f, t = _node(conn, from_type, from_id), _node(conn, to_type, to_id)
    level = _level_of(from_type, f["order_id"], to_type, t["order_id"])
    a, b = (from_id, to_id) if level == "task" else (f["order_id"], t["order_id"])
    if a == b:
        return True
    return _reaches(_adjacency(edges(conn, f["project"]), level), b, a)


def add_edge(conn: sqlite3.Connection, *, kind: str, from_type: str, from_id: str,
             to_type: str, to_id: str, paths: Sequence[str] = (),
             now: float | None = None) -> str:
    """Insert an active edge and its `edge` event inside the caller's write; refuses one that
    would close a cycle (`cycle`) or crosses projects (`bad_args`). Returns the edge id."""
    db.require_write(conn)
    if kind not in ("declared", "observed"):
        raise ValueError(f"unknown edge kind {kind!r}")
    f, t = _node(conn, from_type, from_id), _node(conn, to_type, to_id)
    if f["project"] != t["project"]:
        raise VerbError("bad_args", detail="an edge cannot cross projects")
    if would_cycle(conn, from_type, from_id, to_type, to_id):
        raise VerbError("cycle", detail=f"{from_id} -> {to_id} closes a cycle")
    ts = db.now() if now is None else now
    edge_id = ids.new_id("edge")
    listed = sorted(set(paths))
    conn.execute(
        "INSERT INTO edges (edge_id, project, kind, from_type, from_id, to_type, to_id, paths,"
        " state, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', ?)",
        (edge_id, f["project"], kind, from_type, from_id, to_type, to_id, json.dumps(listed),
         ts))
    events.append_for_order(conn, "edge", f["order_id"], ts=ts, edge_id=edge_id, kind=kind,
                            paths=listed, **{"from": from_id, "to": to_id})
    return edge_id


def add_declared_task_deps(conn: sqlite3.Connection, task_id: str, depends_on: Iterable[str],
                           *, now: float | None = None) -> list[str]:
    """The lead's `task new --depends-on t-...` (design 2.2), inside its write: each target
    must be a task of the same order and not dead (`bad_args`), and no edge may close a cycle
    (`cycle`). Returns the new edge ids."""
    own = _node(conn, "task", task_id)
    targets = sorted({d.strip() for d in depends_on if d.strip()})
    for dep in targets:
        row = conn.execute("SELECT order_id, state FROM tasks WHERE task_id = ?",
                           (dep,)).fetchone()
        if row is None:
            raise VerbError("bad_args", detail=f"dependency {dep} is not a task")
        if row["order_id"] != own["order_id"]:
            raise VerbError("bad_args", detail=f"dependency {dep} is in another order")
        if row["state"] in DEAD_TASK:
            raise VerbError("bad_args", detail=f"dependency {dep} is {row['state']}")
    return [add_edge(conn, kind="declared", from_type="task", from_id=task_id, to_type="task",
                     to_id=dep, now=now) for dep in targets]


def drop_edge(conn: sqlite3.Connection, edge_id: str, *, order_id: str,
              now: float | None = None) -> dict[str, Any]:
    """The lead's `edge drop` (design 2.2), inside its write: only an active observed edge whose
    dependent is a task of the lead's order; `edge_dropped` with `lead_override`"""
    row = conn.execute(f"{_EDGE_SQL} WHERE e.edge_id = ?", (edge_id,)).fetchone()
    if row is None:
        raise VerbError("unknown_edge", edge_id=edge_id)
    e = _edge(row)
    if e.kind != "observed":
        raise VerbError("invalid_state", edge_id=edge_id, detail="only observed edges drop")
    if e.from_order != order_id:
        raise VerbError("invalid_state", edge_id=edge_id,
                        detail="the edge's dependent is not in your order")
    machines.move_edge(conn, edge_id, "active", "dropped", reason="lead_override", now=now)
    return {"ok": True, "contract": CONTRACT, "edge_id": edge_id, "state": "dropped"}


# -- readiness ------------------------------------------------------------------------------


def task_blockers(conn: sqlite3.Connection, task_id: str) -> list[str]:
    """Edge ids that keep a task out of the cluster branch: its task-level edges whose target
    is not `integrated` (an observed edge to a dead target excepted). Edges to tasks of other
    orders never block a task's own merge; they block its cluster's PR to `main`."""
    return [e.edge_id for e in _edges_from(conn, "task", task_id)
            if e.level == "task" and not e.satisfied]


def task_ready(conn: sqlite3.Connection, task_id: str) -> bool:
    """The merge queue's test (3.10): `in_queue` and every edge target `integrated`"""
    row = conn.execute("SELECT state FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
    return row is not None and row["state"] == "in_queue" and not task_blockers(conn, task_id)


def task_spawnable(conn: sqlite3.Connection, task_id: str) -> bool:
    """A `pending` task spawns once every declared dependency is `integrated` (2.2)"""
    row = conn.execute("SELECT state FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
    if row is None or row["state"] != "pending":
        return False
    return all(e.satisfied for e in _edges_from(conn, "task", task_id) if e.kind == "declared")


def merge_order(conn: sqlite3.Connection, order_id: str) -> list[str]:
    """The order's ready PRs in the order the queue may take them: `in_queue` tasks by
    `delivered_at`, blocked ones skipped (not waited on). The queue takes the first."""
    rows = conn.execute("SELECT task_id FROM tasks WHERE order_id = ? AND state = 'in_queue'"
                        " ORDER BY delivered_at IS NULL, delivered_at, rowid", (order_id,))
    return [r["task_id"] for r in rows if not task_blockers(conn, r["task_id"])]


def next_ready(conn: sqlite3.Connection, order_id: str) -> str | None:
    """The first ready task of the order's queue, or None"""
    ready = merge_order(conn, order_id)
    return ready[0] if ready else None


def order_blockers(conn: sqlite3.Connection, order_id: str) -> list[str]:
    """Edge ids that keep the order's PR to `main` waiting: declared order edges and observed
    edges from its tasks into other orders, whose target order has not merged"""
    found = [e for e in _edges_from(conn, "order", order_id) if not e.satisfied]
    for t in conn.execute("SELECT task_id FROM tasks WHERE order_id = ?", (order_id,)):
        found += [e for e in _edges_from(conn, "task", t["task_id"])
                  if e.level == "order" and not e.satisfied]
    return [e.edge_id for e in sorted(found, key=lambda e: (e.created_at, e.edge_id))]


def order_ready_for_main(conn: sqlite3.Connection, order_id: str) -> bool:
    """The graph's part of `finishing` ("predecessors merged"): no blocking edge"""
    return not order_blockers(conn, order_id)


# -- tick -----------------------------------------------------------------------------------


@dataclass
class TickResult:
    """What one `tick` changed; empty lists everywhere means nothing did"""

    edges_added: list[str] = field(default_factory=list)
    edges_reversed: list[str] = field(default_factory=list)
    edges_widened: list[str] = field(default_factory=list)
    edges_dropped: list[str] = field(default_factory=list)
    tasks_failed: list[str] = field(default_factory=list)
    orders_failed: list[str] = field(default_factory=list)
    orders_cancelled: list[str] = field(default_factory=list)
    messages: int = 0

    @property
    def changed(self) -> bool:
        return any(v for v in asdict(self).values())

    def as_dict(self) -> dict[str, Any]:
        return {**asdict(self), "changed": self.changed}


def tick(conn: sqlite3.Connection, *, project: str | None = None,
         now: float | None = None) -> TickResult:
    """One pass of the graph over every project with a non-terminal order (or one project):
    drop observed edges to dead targets, fail dependents of dead declared targets, add or
    widen observed edges from file overlap and tell the dependent's lead. One write
    transaction per project; safe to call concurrently and repeatedly."""
    ts = db.now() if now is None else now
    result = TickResult()
    if project is not None:
        projects = [project]
    else:
        marks = ", ".join("?" for _ in TERMINAL_ORDER)
        projects = [r[0] for r in conn.execute(
            f"SELECT DISTINCT project FROM orders WHERE state NOT IN ({marks}) ORDER BY project",
            TERMINAL_ORDER)]
    for p in projects:
        with db.write(conn):
            _drop_dead_targets(conn, p, ts, result)
            _fail_dependents(conn, p, ts, result)
            _observe(conn, p, ts, result)
    return result


def _drop_dead_targets(conn: sqlite3.Connection, project: str, ts: float,
                       result: TickResult) -> None:
    for e in edges(conn, project):
        if e.kind == "observed" and e.target_dead:
            machines.move_edge(conn, e.edge_id, "active", "dropped", reason="target_dead",
                               now=ts)
            result.edges_dropped.append(e.edge_id)


#: A dependent order's move when a declared target order dies. `held` cannot fail (2.4) and
#: has created nothing, so it is cancelled; `paused` waits until resumed, then fails
_ORDER_ON_DEAD_DEP = {"held": "cancelled", "starting": "failed", "running": "failed",
                      "finishing": "failed"}


def _fail_dependents(conn: sqlite3.Connection, project: str, ts: float,
                     result: TickResult) -> None:
    """A failed declared dependency fails its dependents (2.4), to a fixpoint so a chain fails
    in one tick. Declared edges stay: they say why."""
    while True:
        moved = False
        for e in edges(conn, project):
            if e.kind != "declared" or not e.target_dead:
                continue
            if e.from_type == "task":
                row = conn.execute("SELECT state FROM tasks WHERE task_id = ?",
                                   (e.from_id,)).fetchone()
                if row is not None and row["state"] == "pending":
                    machines.move_task(conn, e.from_id, "pending", "failed",
                                       reason="dependency_failed", now=ts)
                    result.tasks_failed.append(e.from_id)
                    moved = True
            else:
                row = conn.execute("SELECT state FROM orders WHERE order_id = ?",
                                   (e.from_id,)).fetchone()
                to = _ORDER_ON_DEAD_DEP.get(row["state"]) if row is not None else None
                if row is not None and to is not None:
                    machines.move_order(conn, e.from_id, row["state"], to,
                                        reason="dependency_failed", now=ts)
                    (result.orders_failed if to == "failed"
                     else result.orders_cancelled).append(e.from_id)
                    moved = True
        if not moved:
            return


def _candidates(conn: sqlite3.Connection, project: str
                ) -> tuple[list[overlap.Candidate], dict[str, set[str]]]:
    """Tasks that may overlap, with their touched paths minus their order's ignore list"""
    live = ", ".join("?" for _ in LIVE_TASK)
    terminal = ", ".join("?" for _ in TERMINAL_ORDER)
    rows = conn.execute(
        f"SELECT t.task_id, t.order_id, t.state, t.created_at, t.rowid AS trow,"
        f" o.created_at AS ocreated, o.rowid AS orow, o.bundle, o.cluster_id"
        f" FROM tasks t JOIN orders o ON o.order_id = t.order_id"
        f" WHERE o.project = ? AND o.state NOT IN ({terminal})"
        f" AND (t.state IN ({live}) OR t.state = 'integrated')",
        (project, *TERMINAL_ORDER, *LIVE_TASK)).fetchall()
    cands: list[overlap.Candidate] = []
    paths: dict[str, set[str]] = {}
    for r in rows:
        cands.append(overlap.Candidate(
            task_id=r["task_id"], order_id=r["order_id"], rank=(r["created_at"], r["trow"]),
            order_rank=(r["ocreated"], r["orow"]), integrated=r["state"] == "integrated"))
        globs = overlap.ignore_for(r["bundle"])
        root = overlap.worktree_root(r["cluster_id"], r["task_id"])
        mine = paths.setdefault(r["task_id"], set())
        for p in conn.execute("SELECT path FROM touched_paths WHERE task_id = ?",
                              (r["task_id"],)):
            n = overlap.normalise(p["path"], root)
            if n is not None and not overlap.ignored(n, globs):
                mine.add(n)
    return cands, paths


def _observe(conn: sqlite3.Connection, project: str, ts: float, result: TickResult) -> None:
    cands, paths = _candidates(conn, project)
    if len(cands) < 2:
        return
    known: dict[frozenset[str], sqlite3.Row] = {}
    for r in conn.execute("SELECT * FROM edges WHERE project = ? AND from_type = 'task'"
                          " AND to_type = 'task' ORDER BY created_at, rowid", (project,)):
        known.setdefault(frozenset((r["from_id"], r["to_id"])), r)
    for ov in overlap.pairs(cands, paths):
        prior = known.get(frozenset((ov.dependent, ov.target)))
        if prior is not None:
            _widen(conn, prior, ov.paths, result)
            continue
        dep, tgt = ov.dependent, ov.target
        if would_cycle(conn, "task", dep, "task", tgt):
            dep, tgt = tgt, dep  # the graph is acyclic, so at most one direction closes a cycle
            if would_cycle(conn, "task", dep, "task", tgt):
                continue
            reversed_ = True
        else:
            reversed_ = False
        edge_id = add_edge(conn, kind="observed", from_type="task", from_id=dep,
                           to_type="task", to_id=tgt, paths=ov.paths, now=ts)
        result.edges_added.append(edge_id)
        if reversed_:
            result.edges_reversed.append(edge_id)
        _tell_lead(conn, edge_id, dep, tgt, ov.paths, ts)
        result.messages += 1


def _widen(conn: sqlite3.Connection, prior: sqlite3.Row, shared: Sequence[str],
           result: TickResult) -> None:
    """An active observed edge records every shared path; no new event (it is the same edge).
    A dropped or declared edge between the pair is left alone: the lead's override sticks."""
    if prior["state"] != "active" or prior["kind"] != "observed":
        return
    have = set(json.loads(prior["paths"] or "[]"))
    if set(shared) <= have:
        return
    conn.execute("UPDATE edges SET paths = ? WHERE edge_id = ?",
                 (json.dumps(sorted(have | set(shared))), prior["edge_id"]))
    result.edges_widened.append(prior["edge_id"])


def _tell_lead(conn: sqlite3.Connection, edge_id: str, dep: str, tgt: str,
               paths: Sequence[str], ts: float) -> None:
    """One message to the dependent's lead (`to_session_id` NULL: the order's current lead).
    The worker is not interrupted: it keeps working; the queue holds its PR."""
    d, t = _node(conn, "task", dep), _node(conn, "task", tgt)
    shown = ", ".join(paths[:MESSAGE_PATHS]) + (" ..." if len(paths) > MESSAGE_PATHS else "")
    if d["order_id"] == t["order_id"]:
        body = (f"edge {edge_id}: {dep} shares files with {tgt} ({shown}). {dep} keeps "
                f"working; its PR merges only after {tgt} is integrated. Override: cluster "
                f"edge drop {edge_id} --reason <why>.")
    else:
        body = (f"edge {edge_id}: {dep} shares files with {tgt} of order {t['order_id']} "
                f"({shown}). Work continues; this cluster's PR to main waits until "
                f"{t['order_id']} merges.")
    conn.execute("INSERT INTO messages (order_id, to_session_id, sender, body, created_at)"
                 " VALUES (?, NULL, ?, ?, ?)", (d["order_id"], SENDER, body, ts))


# -- the read view --------------------------------------------------------------------------


def project_graph(conn: sqlite3.Connection, project: str, *, include_terminal: bool = False,
                  include_dropped: bool = False) -> dict[str, Any]:
    """The graph of one project as the UI renders it, in one read snapshot.

    `{contract, project, nodes, edges}`. A node: `{id, kind ("order" | "task" | "session"),
    state, reason, parent (an order's: None; a task's: its order; a session's: its task or
    order), label, blocked, ready}`; `blocked` is true while an edge keeps it waiting,
    `ready` (tasks only) is the merge queue's test. An edge: `{edge_id, kind ("declared" |
    "observed"), level ("task" | "order"), from, from_type, to, to_type, paths, state, reason,
    blocking, created_at}`. Non-terminal orders with their tasks and live sessions; with
    `include_terminal` every order; every edge endpoint is always present as a node.
    """
    with db.read(conn):
        return _project_graph(conn, project, include_terminal, include_dropped)


def _project_graph(conn: sqlite3.Connection, project: str, include_terminal: bool,
                   include_dropped: bool) -> dict[str, Any]:
    shown = edges(conn, project, active_only=not include_dropped)
    marks = ", ".join("?" for _ in TERMINAL_ORDER)
    order_rows = conn.execute(
        "SELECT * FROM orders WHERE project = ?"
        + ("" if include_terminal else f" AND state NOT IN ({marks})")
        + " ORDER BY created_at, rowid",
        (project,) if include_terminal else (project, *TERMINAL_ORDER)).fetchall()
    order_ids = [o["order_id"] for o in order_rows]
    endpoint_orders = {e.from_order for e in shown} | {e.to_order for e in shown}
    for oid in sorted(o for o in endpoint_orders if o and o not in order_ids):
        row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (oid,)).fetchone()
        if row is not None:
            order_rows.append(row)
            order_ids.append(oid)
    blocking = {e.edge_id for e in shown if not e.satisfied}
    blocked_tasks = {e.from_id for e in shown if e.edge_id in blocking and e.level == "task"}
    blocked_orders = {e.from_order for e in shown if e.edge_id in blocking
                      and e.level == "order"}
    nodes: list[dict[str, Any]] = []
    for o in order_rows:
        oid = o["order_id"]
        nodes.append({"id": oid, "kind": "order", "state": o["state"], "reason": o["reason"],
                      "parent": None, "label": o["title"], "cluster_id": o["cluster_id"],
                      "blocked": oid in blocked_orders, "ready": None})
        for t in conn.execute("SELECT * FROM tasks WHERE order_id = ? ORDER BY created_at,"
                              " rowid", (oid,)):
            tid = t["task_id"]
            nodes.append({"id": tid, "kind": "task", "state": t["state"],
                          "reason": t["reason"], "parent": oid, "label": t["title"],
                          "pr": t["pr"], "blocked": tid in blocked_tasks,
                          "ready": t["state"] == "in_queue" and tid not in blocked_tasks})
        for s in conn.execute(
                "SELECT * FROM sessions WHERE order_id = ?"
                + ("" if include_terminal else " AND state NOT IN ('ended', 'lost')")
                + " ORDER BY created_at, rowid", (oid,)):
            nodes.append({"id": s["session_id"], "kind": "session", "state": s["state"],
                          "reason": None, "parent": s["task_id"] or oid, "label": s["role"],
                          "blocked": False, "ready": None})
    out_edges = [{"edge_id": e.edge_id, "kind": e.kind, "level": e.level, "from": e.from_id,
                  "from_type": e.from_type, "to": e.to_id, "to_type": e.to_type,
                  "paths": list(e.paths), "state": e.state, "reason": e.reason,
                  "blocking": e.edge_id in blocking, "created_at": e.created_at}
                 for e in shown]
    return {"contract": CONTRACT, "project": project, "nodes": nodes, "edges": out_edges}
