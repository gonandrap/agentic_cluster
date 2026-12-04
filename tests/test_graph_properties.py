"""Property-style tests on random graphs (seeded, so a failure names its seed): no cycle is ever
committed on either level, readiness agrees with the edges, and the merge order the queue
would follow never merges a task before what it waits on"""

import random

import graph_rows as g
import pytest

from cluster import db, graph, machines
from cluster.errors import VerbError

SEEDS = range(40)
PATHS = [f"src/m{i}.py" for i in range(8)] + ["uv.lock", "CHANGELOG.md"]
STATES = ["pending", "running", "running", "running", "in_queue", "integrated", "failed",
          "cancelled"]


def _random_store(conn, rnd: random.Random) -> list[str]:
    tasks: list[str] = []
    orders = [f"o-{i}" for i in range(rnd.randint(1, 3))]
    for oid in orders:
        g.order(conn, oid)
        for j in range(rnd.randint(2, 6)):
            tid = f"t-{oid[2:]}{j}"
            g.task(conn, tid, oid, state=rnd.choice(STATES), delivered_at=rnd.random())
            g.touch(conn, tid, *rnd.sample(PATHS, rnd.randint(0, 3)))
            tasks.append(tid)
    for _ in range(rnd.randint(0, 3 * len(tasks))):  # random edges, many closing cycles
        a, b = rnd.sample(tasks, 2)
        kind = rnd.choice(["declared", "observed"])
        try:
            with db.write(conn):
                graph.add_edge(conn, kind=kind, from_type="task", from_id=a, to_type="task",
                               to_id=b)
        except VerbError as exc:
            assert exc.error == "cycle"
    if len(orders) > 1 and rnd.random() < 0.5:
        a, b = rnd.sample(orders, 2)
        try:
            with db.write(conn):
                graph.add_edge(conn, kind="declared", from_type="order", from_id=a,
                               to_type="order", to_id=b)
        except VerbError as exc:
            assert exc.error == "cycle"
    return tasks


def _acyclic(edges: list[graph.Edge], level: str) -> bool:
    adj: dict[str, set[str]] = {}
    indeg: dict[str, int] = {}
    for e in edges:
        if e.state == "active" and e.level == level:
            a, b = e.ends
            if b not in adj.setdefault(a, set()):
                adj[a].add(b)
                indeg[b] = indeg.get(b, 0) + 1
            indeg.setdefault(a, 0)
    queue = [n for n, d in indeg.items() if d == 0]
    seen = 0
    while queue:
        n = queue.pop()
        seen += 1
        for m in adj.get(n, ()):
            indeg[m] -= 1
            if indeg[m] == 0:
                queue.append(m)
    return seen == len(indeg)


def _state(conn, tid):
    return conn.execute("SELECT state FROM tasks WHERE task_id = ?", (tid,)).fetchone()[0]


@pytest.mark.parametrize("seed", SEEDS)
def test_random_graphs(conn, seed):
    rnd = random.Random(seed)
    tasks = _random_store(conn, rnd)
    graph.tick(conn)
    graph.tick(conn)

    every = graph.edges(conn, "p")
    assert _acyclic(every, "task") and _acyclic(every, "order"), seed

    # readiness agrees with the edges
    for tid in tasks:
        state = _state(conn, tid)
        waits = [e for e in every if e.from_id == tid and e.level == "task"]
        expected = state == "in_queue" and all(
            e.to_task_state == "integrated" or (e.kind == "observed" and e.target_dead)
            for e in waits)
        assert graph.task_ready(conn, tid) == expected, (seed, tid)

    # a second tick right after the first changes nothing
    assert not graph.tick(conn).changed, seed

    # every live task delivers; the queue then merges first-ready until none is ready
    for tid in tasks:
        state = _state(conn, tid)
        if state in ("running",):
            with db.write(conn):
                machines.move_task(conn, tid, "running", "in_queue")
    orders = [r[0] for r in conn.execute("SELECT order_id FROM orders")]
    progressed = True
    while progressed:
        progressed = False
        for oid in orders:
            nxt = graph.next_ready(conn, oid)
            if nxt is None:
                continue
            for e in graph.edges(conn, "p"):
                if e.from_id == nxt and e.level == "task":
                    assert e.to_task_state == "integrated" or (
                        e.kind == "observed" and e.target_dead), (seed, nxt, e.edge_id)
            with db.write(conn):
                machines.move_task(conn, nxt, "in_queue", "integrated")
            progressed = True
        graph.tick(conn)

    # no deadlock inside the queue: whatever is still queued waits, directly or through other
    # queued tasks, on a task outside the queue (pending, running, dead)
    final = graph.edges(conn, "p")

    def outside(tid: str, path: tuple[str, ...] = ()) -> bool:
        assert tid not in path, (seed, path)  # a cycle among queued tasks
        targets = {e.to_id for e in final
                   if e.from_id == tid and e.level == "task" and not e.satisfied}
        assert targets, (seed, tid)
        return any(_state(conn, t) != "in_queue" or outside(t, (*path, tid))
                   for t in targets)

    for tid in tasks:
        if _state(conn, tid) == "in_queue":
            assert outside(tid), (seed, tid)
            assert all(_state(conn, t) != "integrated" for t in
                       {e.to_id for e in final if e.from_id == tid and e.level == "task"
                        and not e.satisfied}), seed
