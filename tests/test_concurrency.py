"""Real parallel processes racing on one store (design 2): exactly one compare-and-set wins, no
lost update, no double claim, and a busy store never surfaces as a crash"""

import multiprocessing
import time
from collections import Counter

import race_workers
import rows

N = 12


def _race(fn, home, n=N, *extra):
    ctx = multiprocessing.get_context("spawn")
    start = time.time() + 2.0  # all processes are up and connected before the gun
    with ctx.Pool(n) as pool:
        return pool.starmap(fn, [(str(home), i, start, *extra) for i in range(n)])


def _no_crash(results):
    flat = [r for res in results for r in (res if isinstance(res, list) else [res])]
    crashes = [r["crash"] for r in flat if isinstance(r, dict) and "crash" in r]
    assert not crashes, crashes[0]
    return flat


def test_concurrent_release_one_wins(conn, cluster_home):
    rows.order(conn, "o-1", "held")
    results = _no_crash(_race(race_workers.release, cluster_home))
    assert sum(1 for r in results if r["ok"]) == 1
    losers = [r for r in results if not r["ok"]]
    assert all(r["error"] == "state_changed" and r["state"] == "starting" for r in losers)
    assert conn.execute("SELECT COUNT(*) FROM events WHERE type = 'cluster_state'"
                        ).fetchone()[0] == 1
    states = Counter(r[0] for r in conn.execute("SELECT state FROM commands"))
    assert states == {"applied": 1, "failed": N - 1}  # each refusal stored under its own id


def test_concurrent_claim_no_double_claim(conn, cluster_home):
    rows.order(conn, "o-1", "running")
    rows.question(conn, "q-1", owner="s-lead", deadline=time.time() + 300)
    results = _no_crash(_race(race_workers.claim, cluster_home))
    winners = [r for r in results if r.get("ok")]
    assert len(winners) == 1
    row = conn.execute("SELECT state, claimed_by FROM questions").fetchone()
    assert (row["state"], row["claimed_by"]) == ("claimed", winners[0]["claimed_by"])
    assert conn.execute("SELECT COUNT(*) FROM events WHERE type = 'claimed'").fetchone()[0] == 1


def test_answer_and_deadline_escalation_race(conn, cluster_home):
    rows.order(conn, "o-1", "running")
    rows.question(conn, "q-1", owner="s-lead", deadline=time.time() - 1)  # already past due
    results = _no_crash(_race(race_workers.answer_or_escalate, cluster_home))
    winners = [r for r in results if r.get("ok")]
    assert len(winners) == 1
    row = conn.execute("SELECT state, owner FROM questions").fetchone()
    if winners[0]["did"] == "answer":
        assert (row["state"], row["owner"]) == ("answered", "s-lead")
    else:
        assert (row["state"], row["owner"]) == ("open", "client")
    types = Counter(r[0] for r in conn.execute("SELECT type FROM events"))
    assert types["answered"] + types["escalated"] == 1


def test_concurrent_escalations_one_wins(conn, cluster_home):
    """A deadline tick racing explicit escalates of one question: one level up, once"""
    rows.order(conn, "o-1", "running")
    rows.question(conn, "q-1", owner="s-lead", deadline=time.time() - 1, level=2)
    results = _no_crash(_race(race_workers.escalate, cluster_home))
    assert sum(1 for r in results if r.get("ok")) == 1
    assert all(r["error"] == "state_changed" for r in results if not r.get("ok"))
    row = conn.execute("SELECT owner, level FROM questions").fetchone()
    assert (row["owner"], row["level"]) == ("client", 3)
    assert conn.execute("SELECT COUNT(*) FROM events WHERE type = 'escalated'"
                        ).fetchone()[0] == 1


def test_concurrent_push_same_order_id(conn, cluster_home):
    results = _no_crash(_race(race_workers.push_same, cluster_home))
    assert all(r["ok"] for r in results)
    assert sum(1 for r in results if not r.get("duplicate")) == 1
    assert len({r["cluster_id"] for r in results}) == 1
    assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM events WHERE type = 'accepted'").fetchone()[0] == 1


def test_concurrent_same_command_id(conn, cluster_home):
    rows.order(conn, "o-1", "running")
    results = _no_crash(_race(race_workers.cancel_same, cluster_home))
    assert all(r["ok"] for r in results)
    assert sum(1 for r in results if not r.get("duplicate")) == 1
    assert conn.execute("SELECT COUNT(*) FROM commands").fetchone()[0] == 1


def test_hammer_no_lost_update_and_cursor_never_skips(conn, cluster_home):
    per = 15
    writers, total_events = N, N * per * 2  # accepted + cluster_state per order
    ctx = multiprocessing.get_context("spawn")
    start = time.time() + 2.0
    with ctx.Pool(writers + 1) as pool:
        reader = pool.apply_async(race_workers.follow, (str(cluster_home), start,
                                                        total_events, 60.0))
        results = pool.starmap(race_workers.hammer,
                               [(str(cluster_home), i, start, per) for i in range(writers)])
        seen = reader.get(timeout=90)
    flat = _no_crash(results)
    assert all(r["ok"] for r in flat), [r for r in flat if not r["ok"]][:3]
    assert conn.execute("SELECT COUNT(*) FROM orders WHERE state = 'starting'"
                        ).fetchone()[0] == writers * per
    assert conn.execute("SELECT COUNT(*) FROM commands").fetchone()[0] == writers * per
    assert not isinstance(seen, dict), seen
    assert seen == list(range(1, total_events + 1))
