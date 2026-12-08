"""Step 10: `cluster wait`: wakes on each kind of item, bounded digest, exact cursor, timeout,
cheap blocking, a replaced store (design 3.4, 3.5)"""

import os
import shutil
import threading
import time

import pytest
import verbworld as w

from cluster import db, events, home, machines, questions, waitverb
from cluster.cli import main
from cluster.identity import Caller


@pytest.fixture(autouse=True)
def no_session_env(monkeypatch):
    for name in ("CLUSTER_SESSION", "CLUSTER_ROLE"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def ready(conn):
    w.world(conn)
    return conn


def message(conn, to, body, sender=w.LEAD):
    with db.write(conn):
        conn.execute("INSERT INTO messages (order_id, to_session_id, sender, body, created_at)"
                     " VALUES (?, ?, ?, ?, 1)", (w.ORDER, to, sender, body))


def later(action):
    """A sleep that performs `action` (on its own connection) the first time it is called"""
    done = []

    def sleep(_s):
        if not done:
            done.append(1)
            c = db.connect()
            try:
                action(c)
            finally:
                c.close()

    return sleep


def run_wait(sid, action=None, timeout=5.0, **kw):
    return waitverb.wait(sid, timeout, poll=0.001, sleep=later(action) if action else
                         (lambda s: None), **kw)


def test_wakes_on_a_message_and_marks_it_once(ready):
    out = run_wait(w.WORKER, lambda c: message(c, w.WORKER, "use v2"))
    assert out["ok"] and out["digest"].startswith("message ") and "from s-0000lead: use v2" in (
        out["digest"])
    row = ready.execute("SELECT via, delivered_at FROM messages").fetchone()
    assert row["via"] == "wait" and row["delivered_at"]
    assert run_wait(w.WORKER, timeout=0.01)["error"] == "timed_out"


def test_lead_gets_messages_addressed_to_the_orders_lead(ready):
    out = run_wait(w.LEAD, lambda c: message(c, None, "from the client", sender="client"))
    assert "message" in out["digest"] and "from client: from the client" in out["digest"]


def test_wakes_on_an_answer_and_unparks_the_asker(ready):
    def answered(c):
        with db.write(c):
            qid = questions.ask(c, Caller("lead", w.LEAD, w.ORDER, tool_use_id="x"),
                                "squash?", 1.0)["question_id"]
            questions.apply_answer(c, qid, "squash", "client", 2.0)

    out = run_wait(w.LEAD, answered)
    assert "answer to q-" in out["digest"] and "from the client: squash" in out["digest"]
    assert w.state(ready, "sessions", "session_id", w.LEAD) == "working"
    assert questions.undelivered_answers(ready) == []


@pytest.mark.parametrize("kind,expect", [
    ("question", "question q-"),
    ("failed", f"task {w.T1} failed (crash)"),
    ("in_queue", f"task {w.T1} delivered PR 5"),
    ("integrated", f"task {w.T1} integrated PR 5"),
    ("needs_repair", f"task {w.T1} PR 5 needs repair: ci_red"),
    ("feedback", "order finishing -> running (feedback)"),
])
def test_lead_wakes_on_each_kind_of_event(ready, kind, expect):
    def act(c):
        with db.write(c):
            if kind == "question":
                questions.ask(c, Caller("worker", w.WORKER, w.ORDER, w.T1, w.LEAD, "x"),
                              "which table?", 10.0)
            elif kind == "failed":
                machines.move_task(c, w.T1, "running", "failed", reason="crash")
            elif kind == "in_queue":
                machines.move_task(c, w.T1, "running", "in_queue", sets={"pr": 5})
            elif kind == "integrated":
                events.append_for_order(c, "integrated", w.ORDER, task_id=w.T1, pr=5,
                                        merge_sha="abc", method="squash")
            elif kind == "needs_repair":
                events.append_for_order(c, "needs_repair", w.ORDER, task_id=w.T1, pr=5,
                                        cause="ci_red", repairer_session_id=w.WORKER)
            else:
                machines.move_order(c, w.ORDER, "running", "finishing", reason="complete")
                machines.move_order(c, w.ORDER, "finishing", "running", reason="feedback")

    out = run_wait(w.LEAD, act)
    assert expect in out["digest"], out["digest"]


def test_a_worker_sees_its_own_task_only(ready):
    def act(c):
        with db.write(c):
            events.append_for_order(c, "needs_repair", w.ORDER, task_id=w.T2, pr=6,
                                    cause="ci_red", repairer_session_id=w.INTEGRATOR)
            events.append_for_order(c, "needs_repair", w.ORDER, task_id=w.T1, pr=5,
                                    cause="review_fail", repairer_session_id=w.WORKER)

    out = run_wait(w.WORKER, act)
    assert out["digest"] == f"task {w.T1} PR 5 needs repair: review_fail"


def test_an_escalation_reaches_the_new_owner_and_tells_the_old(ready):
    with db.write(ready):
        qid = questions.ask(ready, Caller("worker", w.WORKER, w.ORDER, w.T1, w.LEAD, "x"),
                            "which?", 1.0)["question_id"]
    first = run_wait(w.LEAD)
    assert f"question {qid} from {w.T1} (claim/answer/escalate; whole: cluster question show" \
        f" {qid}): which?" in first["digest"]
    questions.tick(ready, 302.0)
    out = run_wait(w.LEAD)
    assert out["digest"] == f"question {qid} moved up from you to client (timeout)"


def test_digest_is_bounded_and_the_rest_waits(ready):
    for i in range(40):
        message(ready, w.WORKER, f"{i:02d} " + "x" * 150)
    out = run_wait(w.WORKER)
    assert len(out["digest"]) <= waitverb.DIGEST_MAX
    assert out["more"] and out["digest"].endswith("start cluster wait again")
    assert all(len(line) <= waitverb.LINE_MAX for line in out["digest"].splitlines())
    printed = len(out["items"])
    delivered = ready.execute("SELECT COUNT(*) FROM messages WHERE delivered_at IS NOT NULL"
                              ).fetchone()[0]
    assert 0 < printed == delivered < 40
    seen = printed
    while seen < 40:
        seen += len(run_wait(w.WORKER)["items"])
    assert seen == 40


# Two waits in tight loops can starve the writer past the 30 s busy deadline on a loaded
# 2-core runner (seen once in CI under xdist): serial run only
@pytest.mark.serial
def test_cursor_is_exact_under_two_concurrent_waits(ready):
    n = 120
    printed: list[list] = [[], []]
    stop = threading.Event()

    def writer():
        c = db.connect()
        try:
            for i in range(n):
                with db.write(c):
                    if i % 2:
                        events.append_for_order(c, "integrated", w.ORDER, task_id=f"t-{i}",
                                                pr=i, merge_sha="x", method="squash")
                    else:
                        c.execute("INSERT INTO messages (order_id, to_session_id, sender, body,"
                                  " created_at) VALUES (?, ?, 'client', ?, 1)",
                                  (w.ORDER, w.LEAD, f"m{i}"))
                    # noise for another session's eyes only
                    events.append_for_order(c, "needs_repair", w.ORDER, task_id="t-none",
                                            pr=0, cause="x", repairer_session_id="s-x")
        finally:
            c.close()
            stop.set()

    def reader(k):
        c = db.connect()
        try:
            while True:
                done = stop.is_set()
                d = waitverb.collect(c, w.LEAD, db.now())
                printed[k] += [(i["kind"], i["ref"], i["line"]) for i in d.items]
                if done and not d.items:
                    return
        finally:
            c.close()

    threads = [threading.Thread(target=writer)] + [
        threading.Thread(target=reader, args=(k,)) for k in (0, 1)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    got = [line for p in printed for _, _, line in p if "t-none" not in line]
    expected = ["message" for i in range(n) if not i % 2]
    assert len([g for g in got if g.startswith("message")]) == len(expected)
    integrated = sorted(g for g in got if g.startswith("task t-"))
    assert integrated == sorted(f"task t-{i} integrated PR {i}" for i in range(n) if i % 2)
    assert len(got) == len(set(got)) == n
    assert all(m["delivered_at"] for m in ready.execute("SELECT delivered_at FROM messages"))


def test_idle_waiters_take_no_write_lock_and_a_writer_completes_promptly(ready, monkeypatch):
    """SQLite does not queue writers: waiters that took `BEGIN IMMEDIATE` on every poll could
    starve a real writer past its busy deadline. With nothing to mark, `collect` only reads"""
    for sid in (w.LEAD, w.WORKER):
        waitverb.collect(ready, sid, db.now())  # cursors past the order's past
    real_write, idle_writes = db.write, []
    polling = threading.local()

    def counting(conn, *a, **k):
        if getattr(polling, "on", False):
            idle_writes.append(1)
        return real_write(conn, *a, **k)

    monkeypatch.setattr(db, "write", counting)
    stop = threading.Event()
    polls = [0]

    def waiter(sid):
        c = db.connect()
        polling.on = True
        try:
            while not stop.is_set():
                assert not waitverb.collect(c, sid, db.now()).items
                polls[0] += 1
        finally:
            c.close()

    threads = [threading.Thread(target=waiter, args=(sid,))
               for sid in (w.LEAD, w.WORKER) * 3]
    for t in threads:
        t.start()
    worst = 0.0
    try:
        c = db.connect(busy_deadline=10.0)
        try:
            for _ in range(30):  # writes none of the waiters is told about
                t0 = time.monotonic()
                with real_write(c):
                    c.execute("INSERT INTO messages (order_id, to_session_id, sender, body,"
                              " created_at) VALUES (?, ?, 'client', 'x', 1)",
                              (w.ORDER, w.REVIEWER))
                worst = max(worst, time.monotonic() - t0)
        finally:
            c.close()
    finally:
        stop.set()
        for t in threads:
            t.join()
    assert polls[0] > 0 and idle_writes == []  # no idle poll took the write lock
    assert worst < 5.0  # far inside the busy deadline even on a loaded runner


def test_timeout_is_distinct_through_the_cli(ready, capsys):
    w.record(ready, w.LEAD, "wait", "--timeout", "0.05", json_flag=False)
    capsys.readouterr()
    assert main(["wait", "--timeout", "0.05"]) == 1
    assert capsys.readouterr().out.strip() == (
        "timed out: nothing for you; start cluster wait again")


def test_digest_prints_plain_lines_through_the_cli(ready, capsys):
    message(ready, None, "ship it", sender="client")
    w.record(ready, w.LEAD, "wait", json_flag=False)
    capsys.readouterr()
    assert main(["wait"]) == 0
    out = capsys.readouterr().out.strip().splitlines()
    assert len(out) == 1 and out[0].endswith("from client: ship it")
    assert ready.execute("SELECT waiting_since FROM sessions WHERE session_id = ?",
                         (w.LEAD,)).fetchone()[0] is None


def test_wait_refuses_the_reviewer_and_an_unrecorded_call(ready, cli):
    assert cli("wait")[1]["error"] == "no_verb_record"
    w.record(ready, w.REVIEWER, "wait")
    assert cli("wait")[1]["error"] == "role_refused"


def test_a_fresh_session_starts_after_the_orders_past(ready):
    with db.write(ready):
        machines.move_task(ready, w.T1, "running", "failed", reason="old news")
    w.add_session(ready, "s-newlead0", "lead", created_at=db.now() + 1)
    assert run_wait("s-newlead0", timeout=0.01)["error"] == "timed_out"


def test_blocking_is_cheap_no_query_while_nothing_commits(ready, monkeypatch):
    calls = []
    real = waitverb.has_items
    monkeypatch.setattr(waitverb, "has_items", lambda c, s: calls.append(1) or real(c, s))
    ticks = []
    out = waitverb.wait(w.WORKER, None, poll=0.0, sleep=lambda s: ticks.append(s)
                        if len(ticks) < 200 else message_and_stop(ticks))
    assert out["ok"] and len(ticks) >= 200
    assert len(calls) <= 3  # once at start, once after the commit (and a forced recheck)


def message_and_stop(ticks):
    c = db.connect()
    try:
        message(c, w.WORKER, "now")
    finally:
        c.close()
    ticks.append(0)


def test_survives_a_replaced_store(ready, cluster_home):
    path = home.db_path()

    def replace(_c):
        tmp = cluster_home / "copy.db"
        c = db.connect(path)
        c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        c.close()
        shutil.copy(path, tmp)
        os.replace(tmp, path)
        for suffix in ("-wal", "-shm"):
            p = path.with_name(path.name + suffix)
            if p.exists():
                p.unlink()
        c = db.connect(path)
        try:
            message(c, w.WORKER, "after restart")
        finally:
            c.close()

    out = run_wait(w.WORKER, replace)
    assert "after restart" in out["digest"]


def test_an_ended_session_stops_waiting(ready):
    with db.write(ready):
        machines.move_session(ready, w.WORKER, "working", "ended")
    assert run_wait(w.WORKER)["error"] == "invalid_state"
