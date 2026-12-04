"""Several processes ticking the graph at once: one edge, one event, one message"""

import multiprocessing
import time

import graph_race_workers
import graph_rows as g

N = 8


def test_concurrent_ticks_make_one_edge(conn, cluster_home):
    g.order(conn, "o-1")
    g.order(conn, "o-2")
    g.task(conn, "t-1", "o-1")
    g.task(conn, "t-2", "o-1")
    g.task(conn, "t-3", "o-2")
    g.touch(conn, "t-1", "shared.py")
    g.touch(conn, "t-2", "shared.py")
    g.touch(conn, "t-3", "other.py")
    ctx = multiprocessing.get_context("spawn")
    start = time.time() + 2.0
    with ctx.Pool(N) as pool:
        results = pool.starmap(graph_race_workers.tick,
                               [(str(cluster_home), i, start) for i in range(N)])
    crashes = [r["crash"] for r in results if "crash" in r]
    assert not crashes, crashes[0]
    added = [e for r in results for e in r["added"]]
    assert len(added) == 1
    assert g.count(conn, "SELECT COUNT(*) FROM edges") == 1
    assert g.events_of(conn, "edge") == 1
    assert g.count(conn, "SELECT COUNT(*) FROM messages") == 1
