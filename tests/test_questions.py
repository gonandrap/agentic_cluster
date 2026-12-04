"""Step 10: questions, claim leases and escalation up the parent chain, on an injected clock
(design 2.4, 3.8)"""

import threading

import pytest
import verbworld as w

from cluster import db, machines, questions
from cluster.errors import VerbError
from cluster.identity import Caller

T0 = 1_000_000.0


@pytest.fixture(autouse=True)
def no_session_env(monkeypatch):
    for name in ("CLUSTER_SESSION", "CLUSTER_ROLE"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def ready(conn):
    w.world(conn)
    return conn


def who(conn, sid) -> Caller:
    r = conn.execute("SELECT * FROM sessions WHERE session_id = ?", (sid,)).fetchone()
    return Caller(role=r["role"], session_id=sid, order_id=r["order_id"], task_id=r["task_id"],
                  parent_session_id=r["parent_session_id"], tool_use_id="toolu_x")


def ask(conn, sid=w.WORKER, now=T0, text="which table?") -> str:
    with db.write(conn):
        return questions.ask(conn, who(conn, sid), text, now)["question_id"]


def q(conn, qid):
    return conn.execute("SELECT * FROM questions WHERE question_id = ?", (qid,)).fetchone()


def tick(conn, now):
    return questions.tick(conn, now)


def answer(conn, qid, by, text="use orders", now=T0):
    with db.write(conn):
        return questions.apply_answer(conn, qid, text, by, now,
                                      order_id=None if by == "client" else w.ORDER)


def test_worker_to_lead_to_client_and_back_down(ready, cli):
    conn = ready
    qid = ask(conn)
    row = q(conn, qid)
    assert (row["owner"], row["level"], row["deadline"]) == (w.LEAD, 1, T0 + 300)
    assert w.state(conn, "sessions", "session_id", w.WORKER) == "parked"
    assert w.state(conn, "tasks", "task_id", w.T1) == "asking"
    assert tick(conn, T0 + 299) == {"escalated": [], "withdrawn": []}
    out = tick(conn, T0 + 300)
    assert out["escalated"] == [{"question_id": qid, "from_owner": w.LEAD,
                                 "to_owner": "client", "level": 2, "cause": "timeout"}]
    row = q(conn, qid)
    assert (row["state"], row["owner"], row["level"], row["deadline"]) == (
        "open", "client", 2, None)
    ev = w.events_of(conn, "escalated")[-1]
    assert (ev["from_owner"], ev["to_owner"], ev["cause"], ev["level"]) == (
        w.LEAD, "client", "timeout", 2)
    assert tick(conn, T0 + 10**6)["escalated"] == []  # the client has no deadline
    # the client answers through its own verb; the same function a lead's answer takes
    code, out = cli("answer", qid, "use the orders table", "--command-id", "c-1")
    assert (code, out["state"]) == (0, "answered")
    # the lead's answer arrives late: refused, shown, never applied
    late = answer(conn, qid, w.LEAD, "use the users table")
    assert (late["error"], late["current_owner"], late["state"]) == (
        "answer_refused", "client", "answered")
    shown = w.events_of(conn, "answer_refused")[-1]
    assert (shown["by"], shown["text"]) == (w.LEAD, "use the users table")
    assert q(conn, qid)["answer"] == "use the orders table"
    # back down: the supervisor (or the asker's wait) delivers it once
    assert [r["question_id"] for r in questions.undelivered_answers(conn)] == [qid]
    with db.write(conn):
        assert questions.deliver_answer(conn, qid, T0 + 400)
        assert not questions.deliver_answer(conn, qid, T0 + 401)
    assert w.state(conn, "sessions", "session_id", w.WORKER) == "working"
    assert w.state(conn, "tasks", "task_id", w.T1) == "running"
    assert questions.undelivered_answers(conn) == []


def test_claim_is_a_lease_that_expires_upward(ready):
    conn = ready
    qid = ask(conn)
    with db.write(conn):
        out = questions.claim(conn, who(conn, w.LEAD), qid, T0 + 100)
    assert out["lease_until"] == T0 + 400
    claimed = w.events_of(conn, "claimed")[-1]
    assert (claimed["owner"], claimed["lease_until"]) == (w.LEAD, T0 + 400)
    with pytest.raises(VerbError) as again:  # one holder at a time
        with db.write(conn):
            questions.claim(conn, who(conn, w.LEAD), qid, T0 + 101)
    assert again.value.error == "state_changed"
    assert tick(conn, T0 + 300)["escalated"] == []  # the open deadline no longer applies
    assert tick(conn, T0 + 400)["escalated"][0]["to_owner"] == "client"
    row = q(conn, qid)
    assert (row["state"], row["claimed_by"], row["claimed_at"]) == ("open", None, None)
    late = answer(conn, qid, w.LEAD)
    assert late["error"] == "answer_refused"


def test_claim_then_answer_within_the_lease_wins(ready):
    conn = ready
    qid = ask(conn)
    with db.write(conn):
        questions.claim(conn, who(conn, w.LEAD), qid, T0 + 10)
    assert answer(conn, qid, w.LEAD, now=T0 + 20)["ok"]
    assert tick(conn, T0 + 10**6)["escalated"] == []
    assert answer(conn, qid, "client")["error"] == "answer_refused"
    with pytest.raises(VerbError) as twice:
        answer(conn, qid, w.LEAD)
    assert twice.value.error == "state_changed"


def test_only_the_owner_claims_or_escalates(ready):
    conn = ready
    qid = ask(conn)
    other = Caller(role="lead", session_id="s-notowner", order_id=w.ORDER, tool_use_id="x")
    for fn in (questions.claim, questions.escalate):
        with pytest.raises(VerbError) as e:
            with db.write(conn):
                fn(conn, other, qid, T0)
        assert e.value.error == "state_changed"


def test_explicit_escalation(ready):
    conn = ready
    qid = ask(conn)
    with db.write(conn):
        out = questions.escalate(conn, who(conn, w.LEAD), qid, T0 + 5)
    assert (out["owner"], out["level"]) == ("client", 2)
    assert w.events_of(conn, "escalated")[-1]["cause"] == "explicit"


def test_a_leads_question_goes_to_the_client_and_never_times_out(ready):
    conn = ready
    qid = ask(conn, w.LEAD, text="squash or merge?")
    row = q(conn, qid)
    assert (row["owner"], row["level"], row["deadline"]) == ("client", 1, None)
    assert w.state(conn, "sessions", "session_id", w.LEAD) == "parked"
    assert tick(conn, T0 + 10**7)["escalated"] == []


def test_depth_cap_sends_level_five_to_the_client_one_level_per_tick(ready):
    conn = ready
    chain = [f"s-chain{i:03d}" for i in range(7)]
    for i, sid in enumerate(chain):
        w.add_session(conn, sid, "worker" if i else "worker",
                      parent=chain[i + 1] if i + 1 < len(chain) else None,
                      task_id=w.T1 if i == 0 else None)
    qid = ask(conn, chain[0])
    assert (q(conn, qid)["owner"], q(conn, qid)["level"]) == (chain[1], 1)
    seen = []
    now = T0
    for _ in range(6):
        now += 10**5  # far past every deadline: still one level per tick
        out = tick(conn, now)["escalated"]
        if out:
            seen.append((out[0]["to_owner"], out[0]["level"]))
    assert seen == [(chain[2], 2), (chain[3], 3), (chain[4], 4), ("client", 5)]


def test_a_replaced_lead_inherits_its_workers_questions(ready):
    conn = ready
    with db.write(conn):
        machines.move_session(conn, w.LEAD, "working", "lost")
    w.add_session(conn, "s-newlead0", "lead", created_at=2.0)
    qid = ask(conn)
    assert q(conn, qid)["owner"] == "s-newlead0"


def test_dead_asker_and_ended_task_withdraw(ready):
    conn = ready
    q1 = ask(conn, w.WORKER)
    q2 = ask(conn, w.INTEGRATOR)
    with db.write(conn):
        machines.move_session(conn, w.WORKER, "parked", "lost")
        machines.move_task(conn, w.T2, "asking", "failed")
    out = tick(conn, T0 + 1)
    assert sorted(out["withdrawn"]) == sorted([q1, q2])
    reasons = {e["question_id"]: e["reason"] for e in w.events_of(conn, "question_withdrawn")}
    assert reasons == {q1: "asker_ended", q2: "task_ended"}
    with pytest.raises(VerbError):  # the owner answering a withdrawn question
        answer(conn, q1, w.LEAD)


def test_the_graphs_client_questions_are_left_alone(ready):
    conn = ready
    with db.write(conn):
        conn.execute("INSERT INTO questions (question_id, order_id, asker_session_id, owner,"
                     " level, text, state, created_at) VALUES ('q-graph000', ?, 'supervisor',"
                     " 'client', 2, 'dependency x ended', 'open', 1)", (w.ORDER,))
    assert tick(conn, T0 + 10**7) == {"escalated": [], "withdrawn": []}


def test_paused_orders_freeze_deadlines_and_resume_shifts_them(ready):
    conn = ready
    qid = ask(conn)
    with db.write(conn):
        machines.move_order(conn, w.ORDER, "running", "paused")
    assert tick(conn, T0 + 10**4)["escalated"] == []
    with db.write(conn):
        machines.move_order(conn, w.ORDER, "paused", "running")
        assert questions.shift_deadlines(conn, w.ORDER, 10**4) == 1
    assert q(conn, qid)["deadline"] == T0 + 300 + 10**4
    assert tick(conn, T0 + 10**4 + 299)["escalated"] == []
    assert tick(conn, T0 + 10**4 + 300)["escalated"]


def test_ask_refusals(ready):
    conn = ready
    ask(conn)
    with pytest.raises(VerbError) as e:
        ask(conn)  # parked already
    assert e.value.error == "invalid_state"
    with db.write(conn):
        machines.move_task(conn, w.T2, "running", "in_queue")
    with pytest.raises(VerbError) as e:
        ask(conn, w.INTEGRATOR)
    assert e.value.error == "invalid_state"
    with pytest.raises(VerbError) as e:
        ask(conn, w.LEAD, text="   ")
    assert e.value.error == "bad_args"


def test_concurrent_ticks_escalate_once(ready, cluster_home):
    conn = ready
    ids = [ask(conn, sid) for sid in (w.WORKER, w.INTEGRATOR)]
    barrier = threading.Barrier(4)
    results = []

    def run():
        c = db.connect()
        try:
            barrier.wait()
            results.append(questions.tick(c, T0 + 301))
        finally:
            c.close()

    threads = [threading.Thread(target=run) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    moved = [e["question_id"] for r in results for e in r["escalated"]]
    assert sorted(moved) == sorted(ids)
    assert len(w.events_of(conn, "escalated")) == 2


def test_claim_loses_to_an_escalation_that_came_first(ready):
    conn = ready
    qid = ask(conn)
    tick(conn, T0 + 300)
    with pytest.raises(VerbError) as e:
        with db.write(conn):
            questions.claim(conn, who(conn, w.LEAD), qid, T0 + 300)
    assert (e.value.error, e.value.fields["current_owner"]) == ("state_changed", "client")


def test_through_the_cli(ready, cli):
    conn = ready
    as_ = w.caller(conn, cli)
    code, out = as_(w.WORKER, "ask", "which table?")
    assert (code, out["owner"]) == (0, w.LEAD)
    qid = out["question_id"]
    assert as_(w.LEAD, "claim", qid)[1]["state"] == "claimed"
    code, out = as_(w.LEAD, "answer", qid, "orders")
    assert (code, out["state"]) == (0, "answered")
    code, out = cli("answer", qid, "users", "--command-id", "c-9")
    assert (code, out["error"], out["current_owner"]) == (1, "answer_refused", w.LEAD)
