"""`stalls.order_stall`: an order waiting only on other orders' merges or on running CI waits,
it is not stalled, unless that wait is impossible or past its bound"""

import graph_rows as g
import pytest
import rows

from cluster import db, doctor, graph, machines, stalls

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


# -- the live shape: an order held at `finishing` on another order's PR to main, its lead idle

HOUR = 3600.0
#: When B entered `ready_for_main` and A `finishing`: after every wall-clock stamp the setup's
#: own moves write (the graph's and the tasks' events take the clock)
T0 = db.now() + 3600.0


def _live(conn) -> float:
    """B (o-1): `ready_for_main`, its PR to main #12 waiting on the owner's merge since T0.
    A (o-2): `finishing` since T0, held by the observed edge t-2 -> t-1 on B, its lead idle
    since T0. Returns now: 15 hours later"""
    g.order(conn, "o-1", created_at=1.0)
    g.order(conn, "o-2", created_at=2.0)
    g.task(conn, "t-1", "o-1", created_at=1.0)
    g.task(conn, "t-2", "o-2", created_at=2.0)
    g.touch(conn, "t-1", "f.py")
    g.touch(conn, "t-2", "f.py")
    graph.tick(conn, now=T0 - 100)
    for t in ("t-1", "t-2"):
        g.deliver(conn, t, at=T0 - 50)
        g.move_task(conn, t, "in_queue", "integrated")
    with db.write(conn):
        machines.move_order(conn, "o-1", "running", "finishing", reason="complete", now=T0 - 10)
        machines.move_order(conn, "o-1", "finishing", "ready_for_main", now=T0)
        machines.move_order(conn, "o-2", "running", "finishing", reason="complete", now=T0)
        conn.execute("UPDATE orders SET main_pr = 12 WHERE order_id = 'o-1'")
        conn.execute("INSERT INTO prs (order_id, number, base, head_sha, state, url, created_at,"
                     " updated_at) VALUES ('o-1', 12, 'main', 'h', 'open',"
                     " 'https://example.invalid/pull/12', 1, 1)")
    for oid in ("o-1", "o-2"):
        rows.session(conn, f"s-lead-{oid}", "idle", order_id=oid, role="lead")
    with db.write(conn):
        conn.execute("UPDATE sessions SET last_turn_at = ?, last_hook_at = ?", (T0, T0))
    return T0 + 15 * HOUR


def test_the_live_shape_an_order_held_on_another_orders_merge_is_not_a_stall(conn):
    """Live: `doctor` listed A as stalled: its waits were the `order` wait on B and its own
    lead idle, which is what waiting on B means. Not a stall; still under `order_waits`, B
    named; B, waiting on the owner's merge, is not a stall either and is listed with its age"""
    now = _live(conn)
    kinds = [w["kind"] for w in stalls.waiting_on(conn, _order(conn, "o-2"), now)]
    assert sorted(kinds) == ["idle_session", "order"]
    assert stalls.order_stall(conn, _order(conn, "o-2"), now, AFTER) is None
    assert stalls.stalls(conn, AFTER, now=now) == []
    d = doctor.doctor(now=now)
    assert d["stalls"] == []
    [w] = d["order_waits"]
    assert w["order_id"] == "o-2" and [o["order_id"] for o in w["on"]] == ["o-1"]
    [o] = d["owner_waits"]
    assert (o["order_id"], o["main_pr"], o["since"]) == ("o-1", 12, T0)
    assert o["minutes"] == 15 * 60


def test_held_on_a_merge_but_a_worker_of_a_running_task_idle_is_still_a_stall(conn):
    now = _live(conn)
    rows.task(conn, "t-3", "running", order_id="o-2")
    rows.session(conn, "s-w3", "idle", order_id="o-2", task_id="t-3", role="worker")
    with db.write(conn):
        conn.execute("UPDATE sessions SET last_turn_at = ? WHERE session_id = 's-w3'", (T0,))
    s = stalls.order_stall(conn, _order(conn, "o-2"), now, AFTER)
    assert s is not None and "held_by" not in s


def test_held_on_a_stalled_order_with_its_lead_idle_is_a_stall_naming_it(conn):
    now = _live(conn)
    with db.write(conn):
        conn.execute("UPDATE orders SET state = 'running' WHERE order_id = 'o-1'")
    # B is back in `running` with its lead idle for 15 hours and nothing else: stalled
    assert stalls.order_stall(conn, _order(conn, "o-1"), now, AFTER) is not None
    s = stalls.order_stall(conn, _order(conn, "o-2"), now, AFTER)
    assert s is not None and "it waits on order o-1, which is itself stalled" in s["detail"]


def test_finishing_with_its_lead_idle_and_no_order_wait_is_still_a_stall(conn):
    """The earlier live case: `finishing`, no PR to main, no order wait, the lead idle for
    hours: a stall"""
    rows.order(conn, "o-1", state="finishing")
    rows.session(conn, "s-lead", "idle", role="lead")
    s = stalls.order_stall(conn, _order(conn), NOW, AFTER)
    assert s is not None and [w["kind"] for w in s["waiting_on"]] == ["idle_session"]
