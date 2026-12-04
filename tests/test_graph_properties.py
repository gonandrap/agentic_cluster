"""Property-style tests on random histories (seeded, so a failure names its seed).

Only edges that can occur are generated: declared task dependencies from a new task to
existing ones of its order, declared order dependencies from a later order to an earlier one,
and observed edges made by `tick` from touched paths, as tasks are created, touch files,
deliver, integrate, fail and orders finish, in random interleavings. After every tick: no
cycle on either level, readiness agrees with the edges, and the queue never integrates a task
before what it waits on (the "earlier delivered goes first" rule included). At the end, with
every live task delivered and the queue drained, nothing in a queue deadlocks.
"""

import random

import graph_rows as g
import pytest

from cluster import db, graph, machines

SEEDS = range(40)
STEPS = 60
PATHS = [f"src/m{i}.py" for i in range(6)] + ["uv.lock"]
WORKING = ("running", "asking", "in_queue", "repair")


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


def _state(conn, table, key, id_):
    return conn.execute(f"SELECT state FROM {table} WHERE {key} = ?", (id_,)).fetchone()[0]


def _tasks(conn, *states):
    marks = ", ".join("?" for _ in states)
    return [r[0] for r in conn.execute(
        f"SELECT task_id FROM tasks WHERE state IN ({marks}) ORDER BY rowid", states)]


def _integrate(conn, seed, tid):
    """The queue's move: only a ready task, and then every task-level target is integrated"""
    assert graph.task_ready(conn, tid), (seed, tid)
    for e in graph.edges(conn, "p"):
        if e.from_id == tid and e.level == "task":
            assert e.to_task_state == "integrated" or (
                e.kind == "observed" and e.target_dead), (seed, tid, e.edge_id)
    with db.write(conn):
        machines.move_task(conn, tid, "in_queue", "integrated")


def _check(conn, seed):
    every = graph.edges(conn, "p")
    assert _acyclic(every, "task") and _acyclic(every, "order"), seed
    for tid in [r[0] for r in conn.execute("SELECT task_id FROM tasks")]:
        waits = [e for e in every if e.from_id == tid and e.level == "task"]
        expected = _state(conn, "tasks", "task_id", tid) == "in_queue" and all(
            e.satisfied for e in waits)
        assert graph.task_ready(conn, tid) == expected, (seed, tid)


def _step(conn, rnd: random.Random, seed: int, n: int, orders: list[str]) -> None:
    live = [o for o in orders if _state(conn, "orders", "order_id", o) == "running"]
    action = rnd.random()
    if action < 0.25 and live:  # the lead creates a task, maybe on existing ones
        oid = rnd.choice(live)
        mine = [r[0] for r in conn.execute(
            "SELECT task_id FROM tasks WHERE order_id = ? AND state NOT IN"
            " ('failed', 'cancelled')", (oid,))]
        deps = rnd.sample(mine, min(len(mine), rnd.randint(0, 2))) if rnd.random() < 0.4 else []
        tid = f"t-{n}"
        g.task(conn, tid, oid, state="pending", created_at=float(n))
        with db.write(conn):
            graph.add_declared_task_deps(conn, tid, deps)
    elif action < 0.55:  # a working task touches files
        working = _tasks(conn, *WORKING)
        if working:
            g.touch(conn, rnd.choice(working), *rnd.sample(PATHS, rnd.randint(1, 2)))
    elif action < 0.65:  # a pending task spawns once its declared deps are integrated
        for tid in _tasks(conn, "pending"):
            if graph.task_spawnable(conn, tid):
                g.move_task(conn, tid, "pending", "running")
    elif action < 0.8:  # a worker delivers
        running = _tasks(conn, "running")
        if running:
            g.deliver(conn, rnd.choice(running), at=float(n))
    elif action < 0.92:  # the queue merges first-ready
        for oid in live:
            nxt = graph.next_ready(conn, oid)
            if nxt is not None:
                _integrate(conn, seed, nxt)
    elif action < 0.96:  # a task dies
        alive = _tasks(conn, "pending", "running", "in_queue")
        if alive:
            tid = rnd.choice(alive)
            g.move_task(conn, tid, _state(conn, "tasks", "task_id", tid),
                        rnd.choice(["failed", "cancelled"]))
    else:  # an order whose tasks all ended goes to main once the graph allows it
        for oid in live:
            open_tasks = conn.execute(
                "SELECT COUNT(*) FROM tasks WHERE order_id = ? AND state NOT IN"
                " ('integrated', 'failed', 'cancelled')", (oid,)).fetchone()[0]
            if not open_tasks and graph.order_ready_for_main(conn, oid):
                g.move_order(conn, oid, "running", "finishing", "merged")
                break


@pytest.mark.parametrize("seed", SEEDS)
def test_random_histories(conn, seed):
    rnd = random.Random(seed)
    orders = [f"o-{i}" for i in range(rnd.randint(1, 3))]
    for i, oid in enumerate(orders):
        g.order(conn, oid, created_at=float(i))
        if i and rnd.random() < 0.3:  # declared: a later order on an earlier one
            with db.write(conn):
                graph.add_edge(conn, kind="declared", from_type="order", from_id=oid,
                               to_type="order", to_id=orders[rnd.randrange(i)])
    for n in range(STEPS):
        _step(conn, rnd, seed, n, orders)
        graph.tick(conn)
        _check(conn, seed)
    assert not graph.tick(conn).changed, seed  # a repeated tick changes nothing

    # drain: every task that can deliver does; the queue merges until nothing is ready
    progressed = True
    while progressed:
        progressed = False
        for tid in _tasks(conn, "pending"):
            if graph.task_spawnable(conn, tid):
                g.move_task(conn, tid, "pending", "running")
                progressed = True
        for tid in _tasks(conn, "running"):
            g.deliver(conn, tid, at=1e9)
            progressed = True
        for oid in orders:
            nxt = graph.next_ready(conn, oid)
            if nxt is not None:
                _integrate(conn, seed, nxt)
                progressed = True
        graph.tick(conn)
        _check(conn, seed)

    # whatever is still queued waits, directly or through other queued tasks, on a task
    # outside the queue (pending on a dead dependency, or dead itself): never a queue deadlock
    final = graph.edges(conn, "p")

    def outside(tid: str, path: tuple[str, ...] = ()) -> bool:
        assert tid not in path, (seed, path)
        targets = {e.to_id for e in final
                   if e.from_id == tid and e.level == "task" and not e.satisfied}
        assert targets, (seed, tid)
        return any(_state(conn, "tasks", "task_id", t) != "in_queue"
                   or outside(t, (*path, tid)) for t in targets)

    for tid in _tasks(conn, "in_queue"):
        assert outside(tid), (seed, tid)
