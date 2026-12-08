"""Who is told what when a question is answered: the asker always, named plainly by who decided;
the order's lead too when the client decided a question the lead did not ask (design 3.8
"Who hears an answer")"""

import json

import pytest
import rows
import verbworld as w

from cluster import client_commands, db, mailbox, questions, status, waitverb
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


def ask(conn, sid=w.WORKER, text="which table?", now=T0) -> str:
    with db.write(conn):
        return questions.ask(conn, who(conn, sid), text, now)["question_id"]


def escalate(conn, qid, by=w.LEAD, now=T0 + 10):
    with db.write(conn):
        return questions.escalate(conn, who(conn, by), qid, now)


def answer(conn, qid, by, text="use orders", now=T0 + 20):
    with db.write(conn):
        return questions.apply_answer(conn, qid, text, by, now,
                                      order_id=None if by == "client" else w.ORDER)


def notices(conn):
    return conn.execute("SELECT * FROM messages WHERE sender = 'supervisor' ORDER BY id"
                        ).fetchall()


def q(conn, qid):
    return conn.execute("SELECT * FROM questions WHERE question_id = ?", (qid,)).fetchone()


def the_answers(conn):
    return status.status(conn, order_id=w.ORDER)["projects"]["p"]["clusters"][0]["answers"]


@pytest.mark.parametrize("asker,label", [(w.WORKER, f"the worker of task {w.T1}"),
                                         (w.INTEGRATOR, f"the integrator of task {w.T2}"),
                                         (w.REVIEWER, "the reviewer")])
def test_a_client_answer_to_an_escalated_question_reaches_the_asker_and_the_lead(
        ready, asker, label):
    conn = ready
    qid = ask(conn, asker)
    assert escalate(conn, qid)["owner"] == "client"
    out = answer(conn, qid, "client", "use the orders table")
    assert out["ok"] and out["lead_message_id"]
    # the lead: a notice to whoever leads the order when delivered, not client feedback
    [m] = notices(conn)
    assert (m["id"], m["to_session_id"], m["delivered_at"]) == (out["lead_message_id"], None,
                                                                None)
    body = m["body"]
    assert body.startswith(f"The client answered question {qid}, asked by {label};"
                           " the lead escalated it to the client.")
    assert "The decision is the client's, not yours or the asker's" in body
    assert "Record it for your completion summary" in body
    assert "Question: which table?" in body and "Client's answer: use the orders table" in body
    assert [r["id"] for r in mailbox.pending_for(conn, who_row(conn, w.LEAD))] == [m["id"]]
    ev = w.events_of(conn, "answered")[-1]
    assert (ev["by"], ev["asker_session_id"], ev["answered_by_role"], ev["escalated_by"],
            ev["lead_message_id"]) == ("client", asker, "client", [w.LEAD], m["id"])
    # the asker: told the client decided it, never the lead; nothing waits on the lead
    row = q(conn, qid)
    assert questions.answered_by_phrase(conn, row) == "the client (not your lead)"
    assert [r["question_id"] for r in questions.undelivered_answers(conn)] == [qid]
    with db.write(conn):
        assert questions.deliver_answer(conn, qid, T0 + 30, via="resume")
    assert w.state(conn, "sessions", "session_id", asker) == "working"
    [d] = w.events_of(conn, "answer_delivered")
    assert (d["question_id"], d["session_id"], d["to"], d["answered_by"], d["via"]) == (
        qid, asker, "asker", "client", "resume")
    # status: asker, who sent it up, who answered, when each had it
    [a] = the_answers(conn)
    assert a == {"question_id": qid, "asker_session_id": asker, "asker_role": who_row(
        conn, asker)["role"], "escalated_by": [w.LEAD], "answered_by": "client",
        "answered_by_role": "client", "answered_at": T0 + 20, "asker_delivered_at": T0 + 30,
        "lead_notice": {"message_id": m["id"], "delivered_at": None, "via": None}}
    with db.write(conn):
        mailbox.mark_delivered(conn, [m["id"]], "wait", T0 + 40)
    assert the_answers(conn)[0]["lead_notice"]["delivered_at"] == T0 + 40


def who_row(conn, sid):
    return conn.execute("SELECT * FROM sessions WHERE session_id = ?", (sid,)).fetchone()


def test_the_digests_name_who_decided(ready):
    """The asker's `cluster wait` line says the client decided; the lead's wait prints its
    notice like any other mail"""
    conn = ready
    qid = ask(conn)
    escalate(conn, qid)
    answer(conn, qid, "client", "orders")
    mine = waitverb.collect(conn, w.WORKER, T0 + 30)
    assert mine.lines[0] == f"answer to {qid} from the client (not your lead): orders"
    lead = waitverb.collect(conn, w.LEAD, T0 + 30)
    mail = [i for i in lead.items if i["kind"] == "message"]
    assert len(mail) == 1 and "from supervisor" in mail[0]["line"]
    assert "The client answered question" in mail[0]["line"]


def test_a_question_that_climbed_by_timeout_still_reaches_the_lead(ready):
    conn = ready
    qid = ask(conn)
    questions.tick(conn, T0 + 300)
    assert q(conn, qid)["owner"] == "client"
    answer(conn, qid, "client", now=T0 + 400)
    [m] = notices(conn)
    assert "it climbed to the client unanswered" in m["body"]
    assert w.events_of(conn, "answered")[-1]["escalated_by"] == []


def test_a_lead_question_the_client_answers_is_delivered_once(ready):
    conn = ready
    qid = ask(conn, w.LEAD)
    assert q(conn, qid)["owner"] == "client"
    out = answer(conn, qid, "client", "squash")
    assert out["lead_message_id"] is None and notices(conn) == []
    assert questions.answered_by_phrase(conn, q(conn, qid)) == "the client"
    d = waitverb.collect(conn, w.LEAD, T0 + 30)
    assert [i["kind"] for i in d.items] == ["answer"]
    assert d.lines[0] == f"answer to {qid} from the client: squash"
    assert waitverb.collect(conn, w.LEAD, T0 + 31).lines == []
    assert len(w.events_of(conn, "answer_delivered")) == 1
    assert the_answers(conn)[0]["lead_notice"] is None


def test_a_lead_answer_says_it_came_from_the_lead(ready):
    conn = ready
    qid = ask(conn)
    out = answer(conn, qid, w.LEAD, "use orders")
    assert out["ok"] and out["lead_message_id"] is None and notices(conn) == []
    assert questions.answered_by_phrase(conn, q(conn, qid)) == "your lead"
    ev = w.events_of(conn, "answered")[-1]
    assert (ev["by"], ev["answered_by_role"], ev["escalated_by"]) == (w.LEAD, "lead", [])
    assert waitverb.collect(conn, w.WORKER, T0 + 30).lines[0] == (
        f"answer to {qid} from your lead: use orders")
    with db.write(conn):
        shown = questions.show(conn, who(conn, w.WORKER), qid, T0 + 31)
    assert (shown["answered_by_role"], shown["answered_by_phrase"]) == ("lead", "your lead")


@pytest.mark.parametrize("lead_state", ["ended", "lost"])
def test_the_lead_notice_waits_for_whoever_leads_next(ready, lead_state):
    """The lead ended or was lost: the notice is addressed to the order's lead, not a session,
    so the next lead gets it (a usage limit: test_supervisor's limited-order test)"""
    conn = ready
    qid = ask(conn)
    escalate(conn, qid)
    with db.write(conn):
        conn.execute("UPDATE sessions SET state = ? WHERE session_id = ?", (lead_state, w.LEAD))
    answer(conn, qid, "client")
    [m] = notices(conn)
    w.add_session(conn, "s-new0lead", "lead", created_at=2.0)
    assert [r["id"] for r in mailbox.pending_for(conn, who_row(conn, "s-new0lead"))] == [m["id"]]
    # and the worker proceeds now, whatever the lead's state
    assert [r["question_id"] for r in questions.undelivered_answers(conn)] == [qid]


def test_a_paused_order_still_records_the_notice_for_later(ready):
    conn = ready
    qid = ask(conn)
    escalate(conn, qid)
    with db.write(conn):
        conn.execute("UPDATE orders SET state = 'paused'")
    assert answer(conn, qid, "client")["lead_message_id"] is not None


@pytest.mark.parametrize("order_state", ["ready_for_main", "merged", "cancelled", "failed"])
def test_an_answer_after_ready_for_main_or_an_ended_order_wakes_no_lead(ready, order_state):
    conn = ready
    qid = ask(conn)
    escalate(conn, qid)
    with db.write(conn):
        conn.execute("UPDATE orders SET state = ?", (order_state,))
    out = answer(conn, qid, "client")
    assert out["ok"] and out["lead_message_id"] is None and notices(conn) == []
    assert q(conn, qid)["state"] == "answered"
    assert w.events_of(conn, "answered")[-1]["lead_message_id"] is None


def test_a_finishing_order_with_a_live_lead_gets_the_notice_and_nothing_else_moves(ready):
    """Workers may still be repairing while the order is `finishing`: the lead hears of the
    client's answer, and the notice reopens nothing, changes no state, is not client feedback
    for `complete` and holds no idle or stall clock"""
    from cluster import lead_verbs, reopen, stalls

    conn = ready
    qid = ask(conn)
    escalate(conn, qid)
    with db.write(conn):
        conn.execute("UPDATE orders SET state = 'finishing'")
    order = conn.execute("SELECT * FROM orders").fetchone()

    def checks():
        return (lead_verbs._client_feedback_unread(conn, who(conn, w.LEAD)),
                lead_verbs.feedback_this_round(conn, who(conn, w.LEAD)),
                reopen._idle_s(conn, order, w.LEAD, [T0], T0 + 900),
                stalls.order_stall(conn, order, T0 + 10_000, 60.0))

    out = answer(conn, qid, "client")
    [m] = notices(conn)
    assert out["lead_message_id"] == m["id"] and m["to_session_id"] is None
    with_notice = checks()
    with db.write(conn):
        mailbox.mark_delivered(conn, [m["id"]], "wait", T0 + 30)
    delivered = checks()
    with db.write(conn):
        conn.execute("DELETE FROM messages WHERE id = ?", (m["id"],))
    assert with_notice == delivered == checks()
    assert with_notice[:2] == (False, []) and with_notice[2] is not None
    assert conn.execute("SELECT state FROM orders").fetchone()[0] == "finishing"
    assert w.events_of(conn, "reopen") == []


def test_a_finishing_order_whose_lead_ended_gets_no_notice(ready):
    conn = ready
    qid = ask(conn)
    escalate(conn, qid)
    with db.write(conn):
        conn.execute("UPDATE orders SET state = 'finishing'")
        conn.execute("UPDATE sessions SET state = 'ended' WHERE session_id = ?", (w.LEAD,))
    assert answer(conn, qid, "client")["lead_message_id"] is None and notices(conn) == []


def test_answer_records_never_wake_a_lead_by_themselves(ready):
    """`answered` and `answer_delivered` print no line in any wait: after the lead read its
    notice, the asker's delivery leaves nothing for the lead (no LEAD_ITEMS resume for it)"""
    conn = ready
    qid = ask(conn)
    escalate(conn, qid)
    waitverb.collect(conn, w.LEAD, T0 + 15)  # the lead saw its question move up
    assert not waitverb.has_items(conn, w.LEAD)
    answer(conn, qid, "client")
    assert waitverb.has_items(conn, w.LEAD)  # the notice
    d = waitverb.collect(conn, w.LEAD, T0 + 30)
    assert [i["kind"] for i in d.items] == ["message"]
    [m] = notices(conn)  # several lines: previewed, then read whole (`cluster inbox --id`)
    with db.write(conn):
        mailbox.mark_delivered(conn, [m["id"]], "inbox", T0 + 31)
    assert not waitverb.has_items(conn, w.LEAD)
    with db.write(conn):
        assert questions.deliver_answer(conn, qid, T0 + 40, via="resume")
    assert w.events_of(conn, "answer_delivered")
    assert not waitverb.has_items(conn, w.LEAD)


def test_answering_twice(ready):
    """A second client answer is a follow-up (the lead hears of it once more); the lead's
    late answer is refused and tells nobody; a replayed command adds nothing"""
    conn = ready
    qid = ask(conn)
    escalate(conn, qid)
    first = client_commands.answer(conn, qid, "wait", "c-1", T0 + 20)
    assert first["ok"]
    again = client_commands.answer(conn, qid, "wait", "c-1", T0 + 21)
    assert again.get("duplicate") and len(notices(conn)) == 1
    follow = client_commands.answer(conn, qid, "use orders", "c-2", T0 + 22)
    assert follow["follow_up"] and follow["to"] == w.WORKER
    first_n, second_n = notices(conn)
    assert follow["lead_message_id"] == second_n["id"]
    assert second_n["body"].startswith(f"The client sent a follow-up to its answer to question"
                                       f" {qid}")
    assert "Client's answer: use orders" in second_n["body"]
    late = answer(conn, qid, w.LEAD, "use users")
    assert late["error"] == "answer_refused" and len(notices(conn)) == 2
    # status shows the latest notice the lead was sent for it (the follow-up's)
    assert the_answers(conn)[0]["lead_notice"]["message_id"] == second_n["id"]


def test_a_long_answer_is_clipped_in_the_notice_with_the_read_verb(ready):
    conn = ready
    qid = ask(conn)
    escalate(conn, qid)
    answer(conn, qid, "client", "x" * (questions.NOTICE_ANSWER + 50))
    [m] = notices(conn)
    assert m["body"].endswith(f"... (whole: cluster question show {qid})")
    assert len(m["body"]) <= mailbox.MAX_BODY


def test_questions_from_before_this_change_still_close(conn):
    """A row and events written by an older cluster (no new fields anywhere): it is answered,
    delivered and shown with nulls where nothing was recorded"""
    rows.order(conn, "o-1", "running")
    rows.session(conn, "s-asker", "parked")
    rows.question(conn, "q-old", owner="client", level=2)
    with db.write(conn):
        conn.execute("INSERT INTO events (ts, type, order_id, payload) VALUES (1, 'escalated',"
                      " 'o-1', ?)", (json.dumps({"question_id": "q-old", "to_owner": "client",
                                                 "level": 2}),))
    rows.question(conn, "q-done", state="answered", owner="client")
    with db.write(conn):
        conn.execute("UPDATE questions SET answer = 'old', answered_by = 'client',"
                     " answered_at = 2 WHERE question_id = 'q-done'")
        conn.execute("INSERT INTO events (ts, type, order_id, payload) VALUES (2, 'answered',"
                     " 'o-1', ?)", (json.dumps({"question_id": "q-done", "by": "client"}),))
    assert client_commands.answer(conn, "q-old", "yes", "c-1", 5.0)["ok"]
    with db.write(conn):
        assert questions.deliver_answer(conn, "q-done", 6.0)
        assert questions.deliver_answer(conn, "q-old", 7.0)
    assert w.state(conn, "sessions", "session_id", "s-asker") == "working"
    got = {a["question_id"]: a for a in
           status.status(conn, order_id="o-1")["projects"]["p"]["clusters"][0]["answers"]}
    assert got["q-done"]["lead_notice"] is None and got["q-done"]["escalated_by"] == []
    assert got["q-done"]["asker_delivered_at"] == 6.0
    assert got["q-old"]["lead_notice"] is not None  # the asker is a worker: the lead heard
