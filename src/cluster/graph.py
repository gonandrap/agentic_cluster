# cluster hook protocol 1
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

from . import CONTRACT, db, events, ids, machines, orderwait, overlap
from .errors import VerbError

DEAD_TASK = ("failed", "cancelled")
DEAD_ORDER = ("cancelled", "failed")
TERMINAL_ORDER = ("merged", "cancelled", "failed")
#: Tasks whose worktree can still change (pending has none yet)
LIVE_TASK = ("running", "asking", "in_queue", "repair")
#: A task whose PR is queued or merged, an order at its PR to main: they go first (overlap)
DELIVERED_TASK = ("in_queue", "repair", "integrated")
DELIVERED_ORDER = ("finishing", "ready_for_main")
#: The `messages.sender` of what the graph tells a lead
SENDER = "supervisor"
#: Paths quoted in a message to the lead; the edge row keeps all of them
MESSAGE_PATHS = 3
#: The reason an edge carries when one side touched more paths than the cap
EVERYTHING_REASON = "touches_everything"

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
    from_task_state: str | None = None
    from_order_state: str | None = None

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
    def source_dead(self) -> bool:
        """The dependent itself ended: a dead task, or a task or order whose order ended"""
        if self.from_type == "task" and self.from_task_state in DEAD_TASK:
            return True
        return self.from_order_state in TERMINAL_ORDER

    @property
    def satisfied(self) -> bool:
        """The dependent no longer waits on it. A dropped edge never blocks, nor does one from
        a dependent that ended; an observed edge to a dead target does not either (the next
        tick drops it); a declared edge to a dead target keeps blocking (see `tick`)"""
        if self.state != "active" or self.source_dead:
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
       tor.state AS to_order_state,
       ft.state AS from_task_state,
       fo.state AS from_order_state
FROM edges e
LEFT JOIN tasks ft ON e.from_type = 'task' AND ft.task_id = e.from_id
LEFT JOIN tasks tt ON e.to_type = 'task' AND tt.task_id = e.to_id
LEFT JOIN orders tor
  ON tor.order_id = CASE WHEN e.to_type = 'order' THEN e.to_id ELSE tt.order_id END
LEFT JOIN orders fo
  ON fo.order_id = CASE WHEN e.from_type = 'order' THEN e.from_id ELSE ft.order_id END
"""
#: Edges whose dependent's order has not ended: what can still hold anything
_LIVE_FROM = " AND fo.state NOT IN ('merged', 'cancelled', 'failed')"


def _edge(row: sqlite3.Row) -> Edge:
    return Edge(edge_id=row["edge_id"], project=row["project"], kind=row["kind"],
                from_type=row["from_type"], from_id=row["from_id"], to_type=row["to_type"],
                to_id=row["to_id"], paths=tuple(json.loads(row["paths"] or "[]")),
                state=row["state"], reason=row["reason"], created_at=row["created_at"],
                from_order=row["from_order"], to_order=row["to_order"],
                to_task_state=row["to_task_state"], to_order_state=row["to_order_state"],
                from_task_state=row["from_task_state"],
                from_order_state=row["from_order_state"])


def edges(conn: sqlite3.Connection, project: str, *, active_only: bool = True,
          live_only: bool = False) -> list[Edge]:
    """The project's edges in creation order. `live_only`: only those whose dependent's order
    has not ended, so the cost follows live work, not the store's history"""
    where = ("WHERE e.project = ?" + (" AND e.state = 'active'" if active_only else "")
             + (_LIVE_FROM if live_only else ""))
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
    # an ended order's edges hold nothing any more, so they cannot close a live cycle
    return _reaches(_adjacency(edges(conn, f["project"], live_only=True), level), b, a)


def add_edge(conn: sqlite3.Connection, *, kind: str, from_type: str, from_id: str,
             to_type: str, to_id: str, paths: Sequence[str] = (),
             now: float | None = None, reason: str | None = None) -> str:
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
        " state, reason, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?)",
        (edge_id, f["project"], kind, from_type, from_id, to_type, to_id, json.dumps(listed),
         reason, ts))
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


def order_blocking_edges(conn: sqlite3.Connection, order_id: str) -> list[Edge]:
    """The edges `order_blockers` names, as rows, oldest first"""
    found = [e for e in _edges_from(conn, "order", order_id) if not e.satisfied]
    for t in conn.execute("SELECT task_id FROM tasks WHERE order_id = ? AND state NOT IN"
                          " (?, ?)", (order_id, *DEAD_TASK)):
        found += [e for e in _edges_from(conn, "task", t["task_id"])
                  if e.level == "order" and not e.satisfied]
    return sorted(found, key=lambda e: (e.created_at, e.edge_id))


def order_blockers(conn: sqlite3.Connection, order_id: str) -> list[str]:
    """Edge ids that keep the order's PR to `main` waiting: declared order edges and observed
    edges from its live tasks into other orders, whose target order has not merged. A failed
    or cancelled task's edges hold nothing: its work never reaches the cluster branch"""
    return [e.edge_id for e in order_blocking_edges(conn, order_id)]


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
    orders_paused: list[str] = field(default_factory=list)
    questions: list[str] = field(default_factory=list)
    messages: int = 0

    @property
    def changed(self) -> bool:
        return any(v for v in asdict(self).values())

    def as_dict(self) -> dict[str, Any]:
        return {**asdict(self), "changed": self.changed}


def tick(conn: sqlite3.Connection, *, project: str | None = None,
         now: float | None = None) -> TickResult:
    """One pass of the graph over every project with a non-terminal order (or one project):
    drop observed edges to dead targets, settle dependents of dead declared targets, add or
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


#: Who answers the graph's questions, and the marker of a question the graph asked
CLIENT = "client"
#: The level of a client-owned question (as a lead's question that reached the client)
QUESTION_LEVEL = 2


def _question_prefix(dep: str) -> str:
    return f"dependency {dep} ended as "


def _fail_dependents(conn: sqlite3.Connection, project: str, ts: float,
                     result: TickResult) -> None:
    """Dead declared targets (2.4, 3.9), to a fixpoint so a chain settles in one tick.

    A pending dependent task fails (`dependency_failed`); declared task edges stay, they say
    why. A dependent order: `held` is cancelled (it cannot fail and has created nothing);
    `running` (or `finishing`, sent back to `running` first) is paused and the client is
    asked "continue without it, or cancel?"; `paused` gets the question without a move;
    `starting` waits until it runs. Once the client resumes it, the edge is dropped
    (`target_dead`) and the question marked answered; `cancel` ends it."""
    while True:
        moved = False
        for e in edges(conn, project, live_only=True):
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
            elif _settle_order(conn, e, ts, result):
                moved = True
        if not moved:
            break
    _withdraw_ended(conn, project, ts)


def _graph_question(conn: sqlite3.Connection, order_id: str, dep: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM questions WHERE order_id = ? AND asker_session_id = ? AND owner = ?"
        " AND substr(text, 1, ?) = ? ORDER BY created_at, rowid LIMIT 1",
        (order_id, SENDER, CLIENT, len(_question_prefix(dep)), _question_prefix(dep))
    ).fetchone()


def _settle_order(conn: sqlite3.Connection, e: Edge, ts: float, result: TickResult) -> bool:
    oid, dep = e.from_id, e.to_id
    row = conn.execute("SELECT state FROM orders WHERE order_id = ?", (oid,)).fetchone()
    state = row["state"] if row is not None else None
    if state == "held":
        machines.move_order(conn, oid, "held", "cancelled", reason="dependency_failed", now=ts)
        result.orders_cancelled.append(oid)
        return True
    if state not in ("running", "finishing", "paused"):
        return False  # starting: settled once it runs; ready_for_main: its deps merged
    asked = _graph_question(conn, oid, dep)
    if asked is None:
        if state == "finishing":
            machines.move_order(conn, oid, "finishing", "running", reason="dependency_failed",
                                now=ts)
            state = "running"
        if state == "running":
            machines.move_order(conn, oid, "running", "paused", reason="dependency_failed",
                                sets={"paused_at": ts}, now=ts)
            result.orders_paused.append(oid)
        result.questions.append(_ask_client(conn, oid, dep, e.to_order_state, ts))
        return True
    if state == "paused":
        return False  # waiting for the client's resume or cancel
    # running (or finishing) again after the question: the client resumed without it
    machines.move_edge(conn, e.edge_id, "active", "dropped", reason="target_dead", now=ts)
    result.edges_dropped.append(e.edge_id)
    if asked["state"] == "open":
        machines.move_question(conn, asked["question_id"], "open", "answered", owner=CLIENT,
                               sets={"answer": f"resumed: continue without {dep}",
                                     "answered_by": CLIENT, "answered_at": ts},
                               fields={"by": CLIENT}, now=ts)
    return True


def _ask_client(conn: sqlite3.Connection, oid: str, dep: str, dep_state: str | None,
                ts: float) -> str:
    title = conn.execute("SELECT title FROM orders WHERE order_id = ?", (dep,)).fetchone()
    text = (f"{_question_prefix(dep)}{dep_state or 'unknown'}"
            f"{f' ({title[0]})' if title else ''}: continue without it (cluster resume {oid})"
            f" or cancel (cluster cancel {oid})?")
    qid = ids.new_id("question")
    conn.execute("INSERT INTO questions (question_id, order_id, asker_session_id, owner, level,"
                 " text, state, deadline, created_at) VALUES (?, ?, ?, ?, ?, ?, 'open', NULL, ?)",
                 (qid, oid, SENDER, CLIENT, QUESTION_LEVEL, text, ts))
    events.append_for_order(conn, "question", oid, ts=ts, question_id=qid,
                            asker_session_id=SENDER, owner=CLIENT, level=QUESTION_LEVEL,
                            text=text, deadline=None)
    return qid


def _withdraw_ended(conn: sqlite3.Connection, project: str, ts: float) -> None:
    """The graph's open questions of orders that ended (cancelled by the client) go away"""
    marks = ", ".join("?" for _ in TERMINAL_ORDER)
    for q in conn.execute(
            f"SELECT q.question_id FROM questions q JOIN orders o ON o.order_id = q.order_id"
            f" WHERE o.project = ? AND o.state IN ({marks}) AND q.asker_session_id = ?"
            f" AND q.state = 'open'", (project, *TERMINAL_ORDER, SENDER)).fetchall():
        machines.move_question(conn, q["question_id"], "open", "withdrawn", owner=CLIENT,
                               fields={"reason": "order_ended"}, now=ts)


def _candidates(conn: sqlite3.Connection, project: str
                ) -> tuple[list[overlap.Candidate], dict[str, set[str]]]:
    """Tasks that may overlap, with their touched paths (normalised again, as rows may come
    from any writer) minus their order's ignore list"""
    cap = overlap.max_paths()
    live = ", ".join("?" for _ in LIVE_TASK)
    terminal = ", ".join("?" for _ in TERMINAL_ORDER)
    has_exp = any(
        r["name"] == "experiment_id"
        for r in conn.execute("PRAGMA table_info(orders)").fetchall()
    )
    exp_col = ", o.experiment_id" if has_exp else ""
    rows = conn.execute(
        f"SELECT t.task_id, t.order_id, t.state, t.created_at, t.rowid AS trow,"
        f" o.created_at AS ocreated, o.rowid AS orow, o.bundle, o.cluster_id,"
        f" o.state AS ostate{exp_col}"
        f" FROM tasks t JOIN orders o ON o.order_id = t.order_id"
        f" WHERE o.project = ? AND o.state NOT IN ({terminal})"
        f" AND (t.state IN ({live}) OR t.state = 'integrated')",
        (project, *TERMINAL_ORDER, *LIVE_TASK)).fetchall()
    cands: list[overlap.Candidate] = []
    paths: dict[str, set[str]] = {}
    for r in rows:
        exp_id = r["experiment_id"] if "experiment_id" in r.keys() else None
        cands.append(overlap.Candidate(
            task_id=r["task_id"], order_id=r["order_id"], rank=(r["created_at"], r["trow"]),
            order_rank=(r["ocreated"], r["orow"]), integrated=r["state"] == "integrated",
            delivered=r["state"] in DELIVERED_TASK,
            order_delivered=r["ostate"] in DELIVERED_ORDER,
            experiment_id=exp_id or None))
        globs = overlap.ignore_for(r["bundle"])
        root = overlap.worktree_root(r["cluster_id"], r["task_id"])
        mine = paths.setdefault(r["task_id"], set())
        for p in conn.execute("SELECT path FROM touched_paths WHERE task_id = ?",
                              (r["task_id"],)):
            n = overlap.normalise_for_record(root, p["path"])
            if n is not None and (n == overlap.EVERYTHING or not overlap.ignored(n, globs)):
                mine.add(n)
        if len(mine) > cap:  # rows written by something other than `record_paths`
            mine.clear()
            mine.add(overlap.EVERYTHING)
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
                           to_type="task", to_id=tgt, paths=ov.paths, now=ts,
                           reason=EVERYTHING_REASON if ov.everything else None)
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
    real = [p for p in paths if p != overlap.EVERYTHING]
    shown = ", ".join(real[:MESSAGE_PATHS]) + (" ..." if len(real) > MESSAGE_PATHS else "")
    if overlap.EVERYTHING in paths:
        shown = (f"one of them touched more than {overlap.max_paths()} paths, so it overlaps "
                 f"every live task" + (f"; shared: {shown}" if shown else ""))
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
    order), label, blocked, ready, waiting}`; `blocked` is true while an edge keeps it
    waiting, `ready` (tasks only) is the merge queue's test, `waiting` the line of
    `wait_reasons` or None. An edge: `{edge_id, kind ("declared" |
    "observed"), level ("task" | "order"), from, from_type, to, to_type, paths, state, reason,
    blocking, created_at}`. By default the non-terminal orders with their tasks and live
    sessions, the edges whose dependent's order has not ended, and those edges' endpoints
    (an ended order shows only its endpoint tasks): the view follows live work, not history.
    `include_terminal`: every order and edge; `include_dropped`: dropped edges too.
    """
    with db.read(conn):
        return _project_graph(conn, project, include_terminal, include_dropped)


def _project_graph(conn: sqlite3.Connection, project: str, include_terminal: bool,
                   include_dropped: bool) -> dict[str, Any]:
    # bounded by live work: by default only edges whose dependent's order has not ended
    shown = edges(conn, project, active_only=not include_dropped,
                  live_only=not include_terminal)
    marks = ", ".join("?" for _ in TERMINAL_ORDER)
    order_rows = conn.execute(
        "SELECT * FROM orders WHERE project = ?"
        + ("" if include_terminal else f" AND state NOT IN ({marks})")
        + " ORDER BY created_at, rowid",
        (project,) if include_terminal else (project, *TERMINAL_ORDER)).fetchall()
    full = {o["order_id"] for o in order_rows}
    # an edge's endpoint outside that set is shown alone: its order, and the task itself
    extra_tasks: dict[str, set[str]] = {}
    for e in shown:
        for typ, nid, oid in ((e.from_type, e.from_id, e.from_order),
                              (e.to_type, e.to_id, e.to_order)):
            if oid and oid not in full:
                bucket = extra_tasks.setdefault(oid, set())
                if typ == "task":
                    bucket.add(nid)
    for oid in sorted(extra_tasks):
        row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (oid,)).fetchone()
        if row is not None:
            order_rows.append(row)
    blocking = {e.edge_id for e in shown if not e.satisfied}
    blocked_tasks = {e.from_id for e in shown if e.edge_id in blocking and e.level == "task"}
    blocked_orders = {e.from_order for e in shown if e.edge_id in blocking
                      and e.level == "order"}
    waiting = wait_reasons(conn, project)
    nodes: list[dict[str, Any]] = []
    for o in order_rows:
        oid = o["order_id"]
        nodes.append({"id": oid, "kind": "order", "state": o["state"], "reason": o["reason"],
                      "parent": None, "label": o["title"], "cluster_id": o["cluster_id"],
                      "blocked": oid in blocked_orders, "ready": None,
                      "waiting": waiting.get(oid)})
        for t in conn.execute("SELECT * FROM tasks WHERE order_id = ? ORDER BY created_at,"
                              " rowid", (oid,)):
            tid = t["task_id"]
            if oid not in full and tid not in extra_tasks.get(oid, set()):
                continue
            nodes.append({"id": tid, "kind": "task", "state": t["state"],
                          "reason": t["reason"], "parent": oid, "label": t["title"],
                          "pr": t["pr"], "blocked": tid in blocked_tasks,
                          "ready": t["state"] == "in_queue" and tid not in blocked_tasks,
                          "waiting": waiting.get(tid)})
        if oid not in full:
            continue
        for s in conn.execute(
                "SELECT * FROM sessions WHERE order_id = ?"
                + ("" if include_terminal else " AND state NOT IN ('ended', 'lost')")
                + " ORDER BY created_at, rowid", (oid,)):
            nodes.append({"id": s["session_id"], "kind": "session", "state": s["state"],
                          "reason": None, "parent": s["task_id"] or oid, "label": s["role"],
                          "blocked": False, "ready": None, "waiting": None})
    out_edges = [{"edge_id": e.edge_id, "kind": e.kind, "level": e.level, "from": e.from_id,
                  "from_type": e.from_type, "to": e.to_id, "to_type": e.to_type,
                  "paths": list(e.paths), "state": e.state, "reason": e.reason,
                  "blocking": e.edge_id in blocking, "created_at": e.created_at}
                 for e in shown]
    return {"contract": CONTRACT, "project": project, "nodes": nodes, "edges": out_edges}


def _waits(conn: sqlite3.Connection, project: str) -> dict[str, list[tuple[Edge, str]]]:
    """Every unsatisfied edge of the project's live orders with its human line, keyed by the
    waiting task (task level) or order (order level), in creation order: the one source of
    `wait_reasons` and `order_wait`. Opens no transaction"""
    out: dict[str, list[tuple[Edge, str]]] = {}
    titles: dict[str, sqlite3.Row | None] = {}

    def title(table: str, key: str, id_: str) -> sqlite3.Row | None:
        if id_ not in titles:
            titles[id_] = conn.execute(
                f"SELECT * FROM {table} WHERE {key} = ?", (id_,)).fetchone()
        return titles[id_]

    for e in edges(conn, project, live_only=True):
        if e.satisfied:
            continue
        if e.level == "task":
            t = title("tasks", "task_id", e.to_id)
            name = t["title"] if t is not None else e.to_id
            out.setdefault(e.from_id, []).append((e, f"waiting on task {name} to integrate"))
            continue
        target = title("orders", "order_id", e.to_order or e.to_id)
        name = target["title"] if target is not None else (e.to_order or e.to_id)
        if e.kind == "declared" and e.target_dead:
            line = (f"dependency {name} ended as {e.to_order_state or 'unknown'}: waiting for "
                    f"your answer")
        else:
            branch = target["default_branch"] if target is not None else "main"
            line = f"waiting on {name}'s merge to {branch}"
        out.setdefault(e.from_order or e.from_id, []).append((e, line))
    return out


def _line(lines: list[str]) -> str:
    unique = list(dict.fromkeys(lines))
    return unique[0] + (f" (+{len(unique) - 1} more)" if len(unique) > 1 else "")


def wait_reasons(conn: sqlite3.Connection, project: str) -> dict[str, str]:
    """One human line per waiting order or task of the project's live orders, keyed by id:
    "waiting on task <title> to integrate", "waiting on <order title>'s merge to <default
    branch>", or "dependency <title> ended as <state>: waiting for your answer". Several
    reasons show the first and "(+n more)". Opens no transaction: call it inside the
    caller's read snapshot (`status`, the UI) or alone."""
    return {k: _line([line for _, line in v]) for k, v in _waits(conn, project).items()}


def order_wait(conn: sqlite3.Connection, order: sqlite3.Row,
               now: float | None = None) -> dict[str, Any] | None:
    """Why an order in `finishing` waits on other orders, or None (another state, or nothing
    holds it): `{reason: "orders", since, waited_s, on: [{order_id, title, state, main_pr,
    url}], edges: [{edge_id, kind, level, from, from_type, to, to_type, to_order, paths,
    created_at}], detail, paused_s}`; `waited_s` counts only time the order was not paused.
    Built from `_waits`, as `wait_reasons` is; `since` from the
    queue's record (`orderwait`), else when the wait began by the store
    (`orderwait.started_at`). Opens no transaction"""
    if order["state"] != "finishing":
        return None
    oid = order["order_id"]
    held = [(e, line) for e, line in _waits(conn, order["project"]).get(oid, [])
            if e.level == "order"]
    if not held:
        return None
    ts = db.now() if now is None else now
    seen = orderwait.current(conn, oid)
    since = (float(seen["since"]) if seen and seen.get("since") is not None
             else orderwait.started_at(conn, oid, [e.created_at for e, _ in held], ts))
    on: list[dict[str, Any]] = []
    for target in dict.fromkeys(e.to_order or e.to_id for e, _ in held):
        row = conn.execute("SELECT order_id, title, state, main_pr FROM orders WHERE"
                           " order_id = ?", (target,)).fetchone()
        pr = row["main_pr"] if row is not None else None
        url = None
        if pr is not None:
            got = conn.execute("SELECT url FROM prs WHERE order_id = ? AND number = ?",
                               (target, pr)).fetchone()
            url = got["url"] if got is not None else None
        on.append({"order_id": target, "title": row["title"] if row else None,
                   "state": row["state"] if row else None, "main_pr": pr, "url": url})
    clears = "; ".join(
        f"it clears when {o['order_id']}'s PR #{o['main_pr']} merges"
        if o["main_pr"] is not None
        else f"it clears when {o['order_id']} opens its PR to the default branch and it merges"
        for o in on)
    since = min(since, ts)
    waited = orderwait.unpaused(conn, oid, since, ts)  # a pause is not waiting on others
    return {"reason": "orders", "since": since, "waited_s": round(waited, 1),
            "paused_s": round(max(0.0, ts - since - waited), 1), "on": on,
            "edges": [{"edge_id": e.edge_id, "kind": e.kind, "level": e.level,
                       "from": e.from_id, "from_type": e.from_type, "to": e.to_id,
                       "to_type": e.to_type, "to_order": e.to_order, "paths": list(e.paths),
                       "created_at": e.created_at} for e, _ in held],
            "detail": f"{_line([line for _, line in held])}: {clears}"}


def long_waits(conn: sqlite3.Connection, threshold_s: float, *, project: str | None = None,
               order_id: str | None = None, now: float | None = None) -> list[dict[str, Any]]:
    """Orders in `finishing` that have waited on other orders for `threshold_s` or longer,
    oldest wait first: `{order_id, project, title, minutes, **order_wait}`, `detail` naming
    the blocking order, its PR and what clears it. Opens no transaction"""
    ts = db.now() if now is None else now
    sql, args = "SELECT * FROM orders WHERE state = 'finishing'", []
    if project is not None:
        sql += " AND project = ?"
        args.append(project)
    if order_id is not None:
        sql += " AND order_id = ?"
        args.append(order_id)
    out = []
    for o in conn.execute(sql + " ORDER BY created_at, rowid", args).fetchall():
        w = order_wait(conn, o, ts)
        if w is None or w["waited_s"] < threshold_s:
            continue
        minutes = int(w["waited_s"] // 60)
        names = ", ".join(
            f"{x['order_id']} ({x['state']}"
            + (f", PR #{x['main_pr']}" if x["main_pr"] is not None else ", no PR to main yet")
            + ")" for x in w["on"])
        out.append({"order_id": o["order_id"], "project": o["project"], "title": o["title"],
                    "minutes": minutes, **w,
                    "detail": f"order {o['order_id']} has waited {minutes} min at finishing on "
                              f"{names}: {w['detail']}"})
    return sorted(out, key=lambda x: (x["since"], x["order_id"]))

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
