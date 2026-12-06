"""A running task whose worker ended its turn with nothing delivered, asked or mailed is told to
the lead once per idle turn and listed under `stalled` (`reason: worker_idle`), end to end on
the fakes; never while the order is paused, right after a resume, or while the worker waits on
an answer"""

import pytest
from supfix import make

from cluster import reopen


@pytest.fixture
def w(conn, cli, fake_claude, fake_gh, tmp_path):
    return make(conn, cli, fake_claude, fake_gh, tmp_path)


def _lead_mail(w):
    return [r["body"] for r in w.conn.execute(
        "SELECT body FROM messages WHERE to_session_id IS NULL ORDER BY id")]


def _stalls(w):
    return [e for e in w.events("stalled") if e.get("reason") == reopen.WORKER_IDLE_REASON]


def _idle_worker(w):
    """The order running, one task, its worker ended its turn without delivering"""
    w.push()
    w.tick()
    lead = w.lead()["session_id"]
    code, t = w.as_(lead, "task", "new", "--title", "Check", "--brief", "Re-run the CI job")
    assert code == 0, t
    tid = t["task_id"]
    w.end_turn(lead)
    w.tick()
    worker = w.worker(tid)["session_id"]
    w.end_turn(worker)
    w.tick()
    assert w.session(worker)["state"] == "idle"
    return lead, tid, worker


def test_an_idle_worker_on_a_running_task_is_told_to_the_lead_once(w):
    lead, tid, worker = _idle_worker(w)
    w.tick(advance=reopen.IDLE_S - 300)  # not yet (the test clock runs ahead)
    assert _stalls(w) == []
    for _ in range(3):
        w.tick(advance=120)
    [s] = _stalls(w)  # once, not per tick
    assert (s["session_id"], s["task_id"], s["role"]) == (worker, tid, "worker")
    assert s["minutes"] >= 15
    [told] = [m for m in _lead_mail(w) if f"Task {tid} is stalled" in m]
    assert f"cluster task send {tid}" in told and f"cluster task cancel {tid}" in told
    assert "no PR delivered" in told
    # nothing moved
    assert w.task(tid)["state"] == "running"
    assert w.session(worker)["state"] == "idle" and w.session(worker)["stalled_at"] is None
    # listed where stalls are
    code, box = w.cli("inbox", "--project", "p")
    assert code == 0, box
    [row] = [x for x in box["stalled"] if x.get("reason") == reopen.WORKER_IDLE_REASON]
    assert (row["task_id"], row["session_id"], row["role"]) == (tid, worker, "worker")
    # the lead asks; the worker takes a turn: no longer listed; a new idle turn is told again
    code, out = w.as_(lead, "task", "send", tid, "what did you find? report with cluster send")
    assert code == 0, out
    w.tick()
    assert w.session(worker)["state"] == "working"  # resumed with the lead's mail
    assert not [x for x in w.cli("inbox")[1]["stalled"]
                if x.get("reason") == reopen.WORKER_IDLE_REASON]
    w.end_turn(worker)
    w.tick()
    w.tick(advance=reopen.IDLE_S + 60)
    assert len(_stalls(w)) == 2  # a new idle turn is a new notice


def test_a_cancelled_task_is_no_longer_listed(w):
    lead, tid, _worker = _idle_worker(w)
    w.tick(advance=reopen.IDLE_S + 60)
    assert len(_stalls(w)) == 1
    code, out = w.as_(lead, "task", "cancel", tid)
    assert code == 0, out
    w.tick()
    assert [x for x in w.cli("inbox")[1]["stalled"]
            if x.get("reason") == reopen.WORKER_IDLE_REASON] == []


def test_never_while_paused_nor_right_after_a_resume(w):
    _lead, _tid, worker = _idle_worker(w)
    w.tick(advance=60)
    w.client("pause", "o-1")
    w.tick()
    assert w.order()["state"] == "paused"
    for _ in range(4):
        w.tick(advance=reopen.IDLE_S / 4 + 60)
    assert _stalls(w) == []
    w.client("resume", "o-1")
    w.tick()
    assert w.order()["state"] == "running"
    w.tick()
    assert _stalls(w) == []
    if w.session(worker)["state"] == "working":
        w.end_turn(worker)
        w.tick()
    w.tick(advance=reopen.IDLE_S - 300)
    assert _stalls(w) == []
    w.tick(advance=600)
    [s] = _stalls(w)
    assert 15 <= s["minutes"] <= 21  # counted from the resume


def test_never_while_the_worker_waits_on_an_answer(w):
    lead, tid, worker = _idle_worker(w)
    w.tick()
    code, out = w.as_(worker, "ask", "Which job should I re-run?")
    assert code == 0, out
    w.end_turn(worker)
    w.tick()
    for _ in range(3):
        w.tick(advance=reopen.IDLE_S)
    assert _stalls(w) == []
    assert not [m for m in _lead_mail(w) if f"Task {tid} is stalled" in m]


def test_never_while_mail_waits_for_the_worker(w):
    _lead, tid, worker = _idle_worker(w)
    from cluster import db
    from cluster import queuestate as qs

    w.sup.config.lead_unread_s = 10 ** 9  # keep the mail stage from delivering it
    with db.write(w.conn):
        qs.tell(w.conn, "o-1", "a word for the worker", w.now, to=worker)
    assert reopen.task_idle_stall(w.conn, tid, now=w.now + reopen.IDLE_S * 2) is None
    assert _stalls(w) == []


def _other_session(w, tid, role, state):
    from cluster import db

    sid = f"s-{role[:3]}{tid[-5:]}"
    with db.write(w.conn):
        w.conn.execute(
            "INSERT INTO sessions (session_id, name, order_id, task_id, role, state,"
            " last_turn_at, created_at) VALUES (?, ?, 'o-1', ?, ?, ?, 1, ?)",
            (sid, f"name-{sid}", tid, role, state, w.now + 1))
    return sid


def test_a_lingering_idle_integrator_is_not_reported_while_the_worker_works(w):
    _lead, tid, worker = _idle_worker(w)
    from cluster import db, machines

    _other_session(w, tid, "integrator", "idle")
    with db.write(w.conn):
        machines.move_session(w.conn, worker, "idle", "working")
    assert reopen.task_idle_stall(w.conn, tid, now=w.now + reopen.IDLE_S * 3) is None
    assert _stalls(w) == []


def test_an_idle_worker_is_not_reported_while_another_session_of_the_task_works(w):
    _lead, tid, worker = _idle_worker(w)
    _other_session(w, tid, "integrator", "working")
    assert reopen.task_idle_stall(w.conn, tid, now=w.now + reopen.IDLE_S * 3) is None
    assert _stalls(w) == []


def test_the_worker_owns_the_turn_over_an_idle_integrator(w):
    _lead, tid, worker = _idle_worker(w)
    _other_session(w, tid, "integrator", "idle")  # newer, idle too
    got = reopen.task_idle_stall(w.conn, tid, now=w.now + reopen.IDLE_S * 3)
    assert got is not None and got["worker_idle"] == worker


def test_the_worker_idle_threshold_is_configurable(conn, cli, fake_claude, fake_gh, tmp_path):
    w = make(conn, cli, fake_claude, fake_gh, tmp_path, worker_idle_s=60.0)
    _lead, tid, _worker = _idle_worker(w)
    w.tick(advance=90)
    assert [e["task_id"] for e in _stalls(w)] == [tid]
