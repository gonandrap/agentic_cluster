"""`stalls.order_stall`: an order waiting only on other orders' merges or on running CI waits,
it is not stalled, unless that wait is impossible or past its bound"""

import pytest
import rows

from cluster import db, graph, stalls

NOW = 1.0 + 3 * 3600  # three hours without progress: past any threshold
AFTER = 30 * 60.0


def _order(conn, oid="o-1"):
    return conn.execute("SELECT * FROM orders WHERE order_id = ?", (oid,)).fetchone()


def _ci_pending(conn, minutes: float, oid="o-1", number=7):
    with db.write(conn):
        conn.execute("INSERT INTO prs (order_id, number, task_id, state, ci_state, created_at,"
                     " updated_at) VALUES (?, ?, 't-1', 'open', 'pending', 1, ?)",
                     (oid, number, NOW - minutes * 60))


@pytest.fixture
def waits_on(monkeypatch):
    """o-1 held by the orders given (as `graph.order_wait` reports them)"""
    held: list[dict] = []
    real = graph.order_wait

    def fake(conn, order, now=None):
        if order["order_id"] == "o-1" and held:
            return {"reason": "orders", "since": 1.0, "on": held, "detail": "held by others"}
        return real(conn, order, now)

    monkeypatch.setattr(graph, "order_wait", fake)
    return held


def test_running_ci_within_the_timeout_is_not_a_stall(conn):
    rows.order(conn, "o-1", state="running")
    _ci_pending(conn, 40)  # the order's CI timeout is 45 min
    assert stalls.order_stall(conn, _order(conn), NOW, AFTER) is None


def test_ci_pending_past_the_timeout_is_a_stall_and_says_so(conn):
    rows.order(conn, "o-1", state="running")
    _ci_pending(conn, 50)
    s = stalls.order_stall(conn, _order(conn), NOW, AFTER)
    assert s is not None and [w["kind"] for w in s["waiting_on"]] == ["ci"]
    assert "past the order's CI timeout of 45 min" in s["detail"]
    assert s["held_by"] and "PR #7" in s["held_by"][0]


def test_waiting_on_another_orders_merge_is_not_a_stall(conn, waits_on):
    rows.order(conn, "o-1", state="finishing")
    rows.order(conn, "o-2", state="ready_for_main")  # waits on the user's merge: fine
    waits_on.append({"order_id": "o-2", "state": "ready_for_main"})
    assert stalls.order_stall(conn, _order(conn), NOW, AFTER) is None
    assert stalls.stalls(conn, AFTER, now=NOW) == []


@pytest.mark.parametrize("dead", ["failed", "cancelled"])
def test_waiting_on_a_failed_order_is_a_stall_naming_it(conn, waits_on, dead):
    rows.order(conn, "o-1", state="finishing")
    rows.order(conn, "o-2", state=dead)
    waits_on.append({"order_id": "o-2", "state": dead})
    s = stalls.order_stall(conn, _order(conn), NOW, AFTER)
    assert s is not None and f"it waits on order o-2, which is {dead}" in s["detail"]


def test_waiting_on_a_stalled_order_is_a_stall_naming_it(conn, waits_on):
    rows.order(conn, "o-1", state="finishing")
    rows.order(conn, "o-2", state="running")  # no progress for hours, waiting on nothing
    waits_on.append({"order_id": "o-2", "state": "running"})
    s = stalls.order_stall(conn, _order(conn), NOW, AFTER)
    assert s is not None and "it waits on order o-2, which is itself stalled" in s["detail"]
    assert {x["order_id"] for x in stalls.stalls(conn, AFTER, now=NOW)} == {"o-1", "o-2"}


def test_another_wait_kind_alongside_is_reported_as_before(conn):
    rows.order(conn, "o-1", state="running")
    _ci_pending(conn, 10)
    rows.question(conn, "q-1", state="open")
    s = stalls.order_stall(conn, _order(conn), NOW, AFTER)
    assert s is not None and {w["kind"] for w in s["waiting_on"]} == {"ci", "question"}
    assert "held_by" not in s
