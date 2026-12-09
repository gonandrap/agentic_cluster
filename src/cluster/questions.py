# cluster hook protocol 1
"""Questions and their escalation (design 2.4, 3.8)

A question climbs an owner chain: the asker's parent session, that session's parent, ...,
and finally `client`. `level` is the number of hops from the asker (its parent owns it at
level 1). At `MAX_LEVEL` the owner is `client` whatever the chain says (depth cap; v0 chains
are worker -> lead -> client, so it binds only with v1 sub-leads). A session owner has
`TIMEOUT_S` to answer or claim; a claim is a lease of the same length held by the owner alone.
Past either deadline `tick` moves it one level up (never more than one per tick, so no level is
skipped); `client` has no deadline and never answers by itself: a question it has held past
`CLIENT_REMINDER_S` shows its order as waiting on the user (`waiting_on_client`). Every move
goes through `machines.move_question`, guarded on the current owner (and for a timeout on the
deadline), so a claim, an answer and an escalation racing on one question have one winner.

**A lost owner.** A question whose owner session ended goes, at the next tick and whatever its
deadline, to that owner's replacement (the order's current lead, when the owner was a lead) at
the same level, else one level up; cause `owner_lost`. The supervisor's lead replacement calls
`reassign_owner` at once.

**Answers.** The first valid answer wins: an answer from another session of the same order
than the current owner is refused with an `answer_refused` event that carries its text, so the
current owner sees it. A session of another order gets `unknown_question` and writes nothing:
no verb writes text into an order its caller does not belong to. The answer reaches the parked
asker complete by `deliver_answer` (`cluster question show`, a digest line that holds it whole,
or the supervisor's resume with it); delivery un-parks the session (`parked -> working`) and
its task (`asking -> asked_from`), and records `answer_delivered`. Each text the asker gets names
who decided (`answered_by_phrase`): a client answer never reads as the lead's. A client answer
to a question a lead did not ask also reaches the order's lead (`notify_lead`), a mail nothing
waits on, so the lead knows what was decided and by whom (design 3.8 "Who hears an answer").

**Withdrawal.** Automatic when the asker's session, task or order ends, except a lead's: a
lost lead's questions stay open while its order is live, for its replacement to take over
(`handover.transfer`), however long the replacement is delayed, and go when the order ends
(`lead_lost` when the lead was given up, else `order_ended`); by the asker's lead or
the client with `cluster withdraw <qid>`, which also un-parks the asker with a notice.
"""

import json
import sqlite3
from collections.abc import Mapping
from typing import Any

from . import CONTRACT, db, events, ids, machines
from .errors import VerbError
from .identity import CLIENT, Caller

TIMEOUT_S = 300.0
#: How long a client-owned question waits before its order shows "waiting on you"
CLIENT_REMINDER_S = 300.0
MAX_LEVEL = 5
MAX_TEXT = 4000
MAX_ANSWER = 64 * 1024
LIVE_SESSION = ("spawning", "working", "idle", "parked")
OPEN = ("open", "claimed")
#: The asker of the graph's own questions (graph.SENDER): no session behind it
GRAPH_ASKER = "supervisor"


def current_lead(conn: sqlite3.Connection, order_id: str) -> str | None:
    row = conn.execute(
        "SELECT session_id FROM sessions WHERE order_id = ? AND role = 'lead' AND task_id IS NULL"
        f" AND state IN ({','.join('?' * len(LIVE_SESSION))})"
        " ORDER BY created_at DESC, rowid DESC LIMIT 1", (order_id, *LIVE_SESSION)).fetchone()
    return row["session_id"] if row else None


def _session(conn: sqlite3.Connection, sid: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM sessions WHERE session_id = ?", (sid,)).fetchone()


def _live(row: sqlite3.Row | None) -> bool:
    return row is not None and row["state"] in LIVE_SESSION


def parent_of(conn: sqlite3.Connection, owner: str, order_id: str) -> str:
    """The next owner above `owner`: its parent session if live, else the order's current lead
    (a replaced lead), else `client`. A lead's parent is the client"""
    if owner == CLIENT:
        return CLIENT
    row = _session(conn, owner)
    if row is None or row["role"] == "lead":
        return CLIENT
    parent = row["parent_session_id"]
    if parent and _live(_session(conn, parent)):
        return parent
    lead = current_lead(conn, order_id)
    return lead if lead and lead != owner else CLIENT


def replacement_of(conn: sqlite3.Connection, owner: str, order_id: str) -> str | None:
    """Who takes over a lost owner's questions at the same level: a lost lead's replacement"""
    row = _session(conn, owner)
    if row is None or row["role"] != "lead":
        return None
    lead = current_lead(conn, order_id)
    return lead if lead and lead != owner else None


def next_owner(conn: sqlite3.Connection, owner: str, level: int,
               order_id: str) -> tuple[str, int]:
    """(owner, level) one hop up; the depth cap sends it to `client` at `MAX_LEVEL`"""
    up = level + 1
    if up >= MAX_LEVEL:
        return CLIENT, MAX_LEVEL
    return parent_of(conn, owner, order_id), up


def _deadline(owner: str, now: float) -> float | None:
    return None if owner == CLIENT else now + TIMEOUT_S


def _get(conn: sqlite3.Connection, question_id: str,
         caller: Caller | None = None) -> sqlite3.Row:
    """The question; a session caller of another order sees it as unknown"""
    q = conn.execute("SELECT * FROM questions WHERE question_id = ?",
                     (question_id,)).fetchone()
    if q is None or (caller is not None and not caller.is_client
                     and q["order_id"] != caller.order_id):
        raise VerbError("unknown_question", question_id=question_id)
    return q


#: The level of a question the supervisor itself puts to the client (graph.QUESTION_LEVEL)
SUPERVISOR_LEVEL = 2


def ask_client(conn: sqlite3.Connection, order_id: str, text: str, now: float) -> str:
    """A question the supervisor (no session) puts straight to `client`, inside the caller's
    write; its answer is read back by whoever asked it (nothing is delivered or un-parked)"""
    db.require_write(conn)
    text = text.strip()[:MAX_TEXT]
    qid = ids.new_id("question")
    conn.execute("INSERT INTO questions (question_id, order_id, asker_session_id, owner, level,"
                 " text, state, deadline, created_at) VALUES (?, ?, ?, ?, ?, ?, 'open', NULL, ?)",
                 (qid, order_id, GRAPH_ASKER, CLIENT, SUPERVISOR_LEVEL, text, now))
    events.append_for_order(conn, "question", order_id, ts=now, question_id=qid,
                            asker_session_id=GRAPH_ASKER, owner=CLIENT, level=SUPERVISOR_LEVEL,
                            text=text, deadline=None)
    return qid


def ask(conn: sqlite3.Connection, caller: Caller, text: str, now: float) -> dict[str, Any]:
    """`cluster ask` inside the caller's write: the question goes to the caller's parent and
    the caller parks (session `parked`, task `asking`)"""
    text = text.strip()
    if not text:
        raise VerbError("bad_args", detail="the question is empty")
    if len(text) > MAX_TEXT:
        raise VerbError("bad_args", detail=f"a question is at most {MAX_TEXT} characters")
    assert caller.session_id and caller.order_id
    s = _session(conn, caller.session_id)
    assert s is not None
    if s["state"] == "parked":
        raise VerbError("invalid_state", state="parked", detail="you already asked; end your turn")
    if caller.task_id:
        t = conn.execute("SELECT state FROM tasks WHERE task_id = ?",
                         (caller.task_id,)).fetchone()
        if t is None or t["state"] not in ("running", "repair"):
            raise VerbError("invalid_state", task_id=caller.task_id,
                            state=t["state"] if t else None)
        machines.move_task(conn, caller.task_id, t["state"], "asking", reason="question",
                           now=now)
    machines.move_session(conn, caller.session_id, s["state"], "parked", now=now)
    owner, level = next_owner(conn, caller.session_id, 0, caller.order_id)
    deadline = _deadline(owner, now)
    qid = ids.new_id("question")
    conn.execute("INSERT INTO questions (question_id, order_id, asker_session_id, owner, level,"
                 " text, state, deadline, created_at) VALUES (?, ?, ?, ?, ?, ?, 'open', ?, ?)",
                 (qid, caller.order_id, caller.session_id, owner, level, text, deadline, now))
    events.append_for_order(conn, "question", caller.order_id, ts=now, question_id=qid,
                            asker_session_id=caller.session_id, owner=owner, level=level,
                            text=text, deadline=deadline)
    return {"ok": True, "contract": CONTRACT, "question_id": qid, "owner": owner,
            "level": level, "deadline": deadline,
            "next": "end your turn now; the answer wakes you"}


def claim(conn: sqlite3.Connection, caller: Caller, question_id: str,
          now: float) -> dict[str, Any]:
    """The owner takes a lease: only it answers, and the question climbs if it has not
    answered by `lease_until`"""
    q = _get(conn, question_id, caller)
    if q["owner"] != caller.name or q["state"] != "open":
        raise VerbError("state_changed", state=q["state"], current_owner=q["owner"])
    lease = now + TIMEOUT_S
    machines.move_question(conn, question_id, "open", "claimed", owner=caller.name,
                           sets={"claimed_by": caller.name, "claimed_at": now,
                                 "deadline": lease},
                           fields={"owner": caller.name, "lease_until": lease}, now=now)
    return {"ok": True, "contract": CONTRACT, "question_id": question_id, "state": "claimed",
            "lease_until": lease}


def apply_answer(conn: sqlite3.Connection, question_id: str, text: str, by: str,
                 now: float, order_id: str | None = None) -> dict[str, Any]:
    """The one answer path, for a lead's `cluster answer` (`order_id`: the caller's order)
    and the client's (`by == "client"`, no order) alike, inside the caller's write. A refusal
    is returned (not raised) so its `answer_refused` event stays"""
    text = text.strip()
    if not text:
        raise VerbError("bad_args", detail="answer text is empty")
    if len(text) > MAX_ANSWER:
        raise VerbError("bad_args", detail=f"an answer is at most {MAX_ANSWER} bytes")
    q = conn.execute("SELECT * FROM questions WHERE question_id = ?",
                     (question_id,)).fetchone()
    if q is None or (by != CLIENT and q["order_id"] != order_id):
        # another order's question: nothing is written into that order's stream
        raise VerbError("unknown_question", question_id=question_id)
    if q["owner"] == by and q["state"] not in OPEN:
        # the owner answering twice (or after a withdrawal): a plain lost race
        raise VerbError("state_changed", state=q["state"], question_id=question_id)
    if q["owner"] != by:
        events.append_for_order(conn, "answer_refused", q["order_id"], ts=now,
                                question_id=question_id, by=by, current_owner=q["owner"],
                                state=q["state"], text=text[:MAX_TEXT])
        refusal: dict[str, Any] = {"ok": False, "error": "answer_refused",
                                   "question_id": question_id, "current_owner": q["owner"],
                                   "state": q["state"]}
        if q["state"] == "answered":
            refusal["answered_by"] = q["answered_by"]
        return refusal
    # additive: the lead hears of the client's decision on a question it did not ask (it
    # escalated it, or it climbed past it); the asker is resumed with the answer as before
    notice = (notify_lead(conn, q, f"The client answered question {question_id}", text, now)
              if by == CLIENT else None)
    machines.move_question(conn, question_id, q["state"], "answered", owner=by,
                           sets={"answer": text, "answered_by": by, "answered_at": now,
                                 "deadline": None},
                           fields={"by": by, "asker_session_id": q["asker_session_id"],
                                   "answered_by_role": role_of(conn, by),
                                   "escalated_by": escalated_by(conn, q),
                                   "lead_message_id": notice}, now=now)
    return {"ok": True, "contract": CONTRACT, "question_id": question_id, "state": "answered",
            "lead_message_id": notice}


#: The sender of the lead's notice of a client answer (no session: the cluster tells it, so it
#: is not client feedback that `complete` must account for)
NOTICE_SENDER = GRAPH_ASKER
#: Order states whose lead gets that notice: it still works toward its completion summary
#: (`finishing`: only while its lead session lives, as workers may still be repairing). Later
#: (`ready_for_main`, ended) no lead is woken for it; the `answered` event records it
NOTICE_STATES = ("starting", "running", "paused", "finishing")
NOTICE_QUESTION = 600
NOTICE_ANSWER = 3000


def role_of(conn: sqlite3.Connection, who: str | None) -> str | None:
    """`client`, `supervisor` (the graph's own questions) or the session's role; None when
    unknown"""
    if who is None or who in (CLIENT, GRAPH_ASKER):
        return who
    row = _session(conn, who)
    return row["role"] if row else None


def escalations(conn: sqlite3.Connection, order_id: str) -> dict[str, list[str]]:
    """`escalated_by` for every question of an order, in one read"""
    out: dict[str, list[str]] = {}
    for qid, frm in conn.execute(
            "SELECT json_extract(payload, '$.question_id'), json_extract(payload,"
            " '$.from_owner') FROM events WHERE order_id = ? AND type = 'escalated' AND"
            " json_extract(payload, '$.cause') = 'explicit' ORDER BY id", (order_id,)):
        out.setdefault(qid, []).append(frm)
    return out


def escalated_by(conn: sqlite3.Connection, q: Mapping[str, Any] | sqlite3.Row) -> list[str]:
    """The owners that sent this question up themselves (`escalated`, cause `explicit`),
    oldest first"""
    return [r[0] for r in conn.execute(
        "SELECT json_extract(payload, '$.from_owner') FROM events WHERE order_id = ? AND"
        " type = 'escalated' AND json_extract(payload, '$.question_id') = ? AND"
        " json_extract(payload, '$.cause') = 'explicit' ORDER BY id",
        (q["order_id"], q["question_id"]))]


def _asker_label(conn: sqlite3.Connection, sid: str) -> str:
    row = _session(conn, sid)
    if row is None:
        return sid
    task = f" of task {row['task_id']}" if row["task_id"] else ""
    return f"the {row['role']}{task}"


def _how_it_climbed(conn: sqlite3.Connection, q: sqlite3.Row) -> str:
    row = conn.execute("SELECT json_extract(payload, '$.cause') FROM events WHERE order_id = ?"
                       " AND type = 'escalated' AND json_extract(payload, '$.question_id') = ?"
                       " AND json_extract(payload, '$.to_owner') = 'client' ORDER BY id DESC"
                       " LIMIT 1", (q["order_id"], q["question_id"])).fetchone()
    cause = str(row[0]) if row and row[0] else ""
    return {"explicit": "the lead escalated it to the client",
            "timeout": "it climbed to the client unanswered",
            "owner_lost": "it went to the client when its owner ended"}.get(
        cause, "it went to the client")


def notify_lead(conn: sqlite3.Connection, q: sqlite3.Row, headline: str, text: str,
                now: float) -> int | None:
    """Inside the caller's write: mail the order's lead (whoever leads it when delivered) what
    the client decided on a question the lead did not ask, so it knows what was decided and by
    whom. Nothing waits on it. None (no mail) when the asker is a lead or the supervisor, or the
    order is past `NOTICE_STATES`"""
    asker = q["asker_session_id"]
    if role_of(conn, asker) in (None, "lead", GRAPH_ASKER, CLIENT):
        return None
    o = conn.execute("SELECT state FROM orders WHERE order_id = ?",
                     (q["order_id"],)).fetchone()
    if o is None or o["state"] not in NOTICE_STATES:
        return None
    if o["state"] == "finishing" and current_lead(conn, q["order_id"]) is None:
        return None
    qid, body = q["question_id"], text.strip()
    clipped = len(body) > NOTICE_ANSWER
    asked = q["text"] if len(q["text"]) <= NOTICE_QUESTION else q["text"][:NOTICE_QUESTION] + "..."
    goes_on = ("The asker gets it and goes on; nothing to reply." if _live(_session(conn, asker))
               else "Its asker has ended and will not get it.")
    mail = (f"{headline}, asked by {_asker_label(conn, asker)}; {_how_it_climbed(conn, q)}. "
            f"The decision is the client's, not yours or the asker's. {goes_on} Record it for "
            "your completion summary (who decided what)."
            f"\nQuestion: {asked}\nClient's answer: "
            + (body[:NOTICE_ANSWER] + f"... (whole: cluster question show {qid})"
               if clipped else body))
    cur = conn.execute("INSERT INTO messages (order_id, to_session_id, sender, body, created_at)"
                       " VALUES (?, NULL, ?, ?, ?)", (q["order_id"], NOTICE_SENDER, mail, now))
    return int(cur.lastrowid or 0)


def answered_by_phrase(conn: sqlite3.Connection, q: sqlite3.Row) -> str:
    """Who decided, as the asker is told: `the client (not your lead)`, `the client`, `your
    lead`, else the answering session's id"""
    by = q["answered_by"]
    asker_role = role_of(conn, q["asker_session_id"])
    if by == CLIENT:
        return "the client" if asker_role == "lead" else "the client (not your lead)"
    if role_of(conn, by) == "lead":
        return "your lead" if asker_role != "lead" else "the lead"
    return str(by)


def escalate(conn: sqlite3.Connection, caller: Caller, question_id: str,
             now: float) -> dict[str, Any]:
    """The owner sends it one level up at once (`escalated`, cause `explicit`)"""
    q = _get(conn, question_id, caller)
    if q["owner"] != caller.name or q["state"] not in OPEN:
        raise VerbError("state_changed", state=q["state"], current_owner=q["owner"])
    if caller.is_client:
        raise VerbError("invalid_state", detail="the client is the top of the chain")
    row = _move(conn, q, *next_owner(conn, q["owner"], q["level"], q["order_id"]),
                cause="explicit", now=now)
    return {"ok": True, "contract": CONTRACT, "question_id": question_id,
            "owner": row["owner"], "level": row["level"]}


def _move(conn: sqlite3.Connection, q: sqlite3.Row, owner: str, level: int, *, cause: str,
          now: float) -> sqlite3.Row:
    return machines.move_question(
        conn, q["question_id"], q["state"], "open", owner=q["owner"], cause=cause,
        sets={"owner": owner, "level": level, "deadline": _deadline(owner, now),
              "claimed_by": None, "claimed_at": None},
        fields={"to_owner": owner, "level": level}, now=now)


def reassign_owner(conn: sqlite3.Connection, old_sid: str, new_sid: str,
                   now: float | None = None) -> list[str]:
    """Inside the caller's write: every open or claimed question `old_sid` owns goes to
    `new_sid` at the same level with a fresh deadline (cause `owner_lost`); the supervisor
    calls it when it replaces a lead"""
    ts = db.now() if now is None else now
    db.require_write(conn)
    moved = []
    for q in conn.execute("SELECT * FROM questions WHERE owner = ? AND state IN"
                          " ('open', 'claimed') ORDER BY created_at, rowid",
                          (old_sid,)).fetchall():
        if old_sid == new_sid:
            break
        _move(conn, q, new_sid, q["level"], cause="owner_lost", now=ts)
        moved.append(q["question_id"])
    return moved


def _unpark(conn: sqlite3.Connection, asker: str, now: float) -> None:
    """The asker goes back to work once none of its questions is open"""
    s = _session(conn, asker)
    if s is None:
        return
    still = conn.execute("SELECT 1 FROM questions WHERE asker_session_id = ? AND state IN"
                         " ('open', 'claimed') LIMIT 1", (asker,)).fetchone()
    if still is not None:
        return
    if s["state"] == "parked":
        machines.move_session(conn, asker, "parked", "working", now=now)
    if s["task_id"]:
        t = conn.execute("SELECT state, asked_from FROM tasks WHERE task_id = ?",
                         (s["task_id"],)).fetchone()
        if t is not None and t["state"] == "asking" and t["asked_from"]:
            machines.move_task(conn, s["task_id"], "asking", t["asked_from"],
                               reason="answered", now=now)


def withdraw(conn: sqlite3.Connection, question_id: str, reason: str,
             now: float) -> bool:
    """An open or claimed question goes away (`question_withdrawn`); False if it already
    moved on"""
    q = _get(conn, question_id)
    if q["state"] not in OPEN:
        return False
    machines.move_question(conn, question_id, q["state"], "withdrawn", owner=q["owner"],
                           sets={"deadline": None}, fields={"reason": reason}, now=now)
    return True


def withdraw_by(conn: sqlite3.Connection, caller: Caller, question_id: str,
                now: float) -> dict[str, Any]:
    """`cluster withdraw <qid>`: the asker's lead (a lead of the question's order) or the
    client. The asker gets a notice in its mailbox and un-parks"""
    q = _get(conn, question_id, caller)
    if q["state"] not in OPEN:
        raise VerbError("state_changed", state=q["state"])
    if q["asker_session_id"] == caller.session_id:
        raise VerbError("invalid_state", detail="the asker does not withdraw its own question")
    reason = f"withdrawn_by_{'client' if caller.is_client else 'lead'}"
    withdraw(conn, question_id, reason, now)
    asker = q["asker_session_id"]
    if asker != GRAPH_ASKER:
        conn.execute("INSERT INTO messages (order_id, to_session_id, sender, body, created_at)"
                     " VALUES (?, ?, ?, ?, ?)",
                     (q["order_id"], asker, caller.name,
                      f"your question {question_id} was withdrawn by {caller.name}: "
                      f"decide yourself and name the assumption in your report", now))
        _unpark(conn, asker, now)
    return {"ok": True, "contract": CONTRACT, "question_id": question_id,
            "state": "withdrawn"}


def withdraw_for_task(conn: sqlite3.Connection, task_id: str, reason: str,
                      now: float) -> list[str]:
    """Withdraw every open question asked by a session of this task"""
    qs = conn.execute(
        "SELECT q.question_id FROM questions q JOIN sessions s"
        " ON s.session_id = q.asker_session_id WHERE s.task_id = ? AND q.state IN"
        " ('open', 'claimed')", (task_id,)).fetchall()
    return [q["question_id"] for q in qs if withdraw(conn, q["question_id"], reason, now)]


def show(conn: sqlite3.Connection, caller: Caller, question_id: str,
         now: float) -> dict[str, Any]:
    """`cluster question show <qid>`, inside the caller's write: the whole question and
    answer, for its asker or a lead of its order. The asker reading its answer is the
    delivery (it un-parks)"""
    q = _get(conn, question_id, caller)
    if caller.role != "lead" and q["asker_session_id"] != caller.session_id:
        raise VerbError("unknown_question", question_id=question_id)
    delivered = False
    if q["asker_session_id"] == caller.session_id and q["state"] == "answered":
        delivered = deliver_answer(conn, question_id, now, via="show")
    out = {"ok": True, "contract": CONTRACT, "question_id": question_id,
           "state": q["state"], "owner": q["owner"], "level": q["level"], "text": q["text"],
           "answer": q["answer"], "answered_by": q["answered_by"], "delivered": delivered}
    # additive: who asked, who sent it up, who decided (as the asker is told)
    out.update(asker_session_id=q["asker_session_id"], escalated_by=escalated_by(conn, q),
               answered_by_role=role_of(conn, q["answered_by"]),
               answered_by_phrase=answered_by_phrase(conn, q) if q["answered_by"] else None)
    return out


def deliver_answer(conn: sqlite3.Connection, question_id: str, now: float,
                   via: str | None = None) -> bool:
    """Hand a whole answer to its asker, inside the caller's write: marks it delivered (once:
    False if someone already did), records `answer_delivered` and un-parks the asker's session
    and task. `via`: `resume`, `wait`, `show` or `handover`"""
    db.require_write(conn)
    cur = conn.execute("UPDATE questions SET answer_delivered_at = ? WHERE question_id = ?"
                       " AND state = 'answered' AND answer_delivered_at IS NULL",
                       (now, question_id))
    if cur.rowcount != 1:
        return False
    q = _get(conn, question_id)
    events.append_for_order(conn, "answer_delivered", q["order_id"], ts=now,
                            question_id=question_id, session_id=q["asker_session_id"],
                            to="asker", answered_by=q["answered_by"], via=via)
    _unpark(conn, q["asker_session_id"], now)
    return True


def undelivered_answers(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Answered questions whose live asker has not had the answer yet: the supervisor resumes
    each parked asker with its whole answer, then calls `deliver_answer`"""
    return conn.execute(
        "SELECT q.question_id, q.order_id, q.asker_session_id, q.answer, q.answered_by"
        " FROM questions q JOIN sessions s ON s.session_id = q.asker_session_id"
        " WHERE q.state = 'answered' AND q.answer_delivered_at IS NULL"
        f" AND s.state IN ({','.join('?' * len(LIVE_SESSION))}) ORDER BY q.answered_at",
        LIVE_SESSION).fetchall()


#: `status` shows at most this many of an order's answered questions, the latest
ANSWERS_SHOWN = 20


def answers(conn: sqlite3.Connection, order_id: str,
            limit: int = ANSWERS_SHOWN,
            sent_up: dict[str, list[str]] | None = None) -> list[dict[str, Any]]:
    """An order's latest answered questions, oldest first, for `status`: who asked, who sent it
    up, who answered, and when each party had the answer (`asker_delivered_at`; the lead's
    latest notice of a client answer or follow-up: `lead_notice`, null when none was sent). A
    question answered before these records existed shows what its row and events hold (nulls
    for the rest)"""
    rows = conn.execute("SELECT * FROM questions WHERE order_id = ? AND state = 'answered'"
                        " ORDER BY answered_at DESC, rowid DESC LIMIT ?",
                        (order_id, limit)).fetchall()
    if not rows:
        return []
    if sent_up is None:
        sent_up = escalations(conn, order_id)
    ids_ = [r["question_id"] for r in rows]
    marks = ",".join("?" * len(ids_))
    notice: dict[str, int] = {}
    for ev in conn.execute(
            f"SELECT payload FROM events WHERE order_id = ? AND type IN ('answered',"
            f" 'client_feedback') AND json_extract(payload, '$.question_id') IN ({marks})"
            f" ORDER BY id", (order_id, *ids_)):
        p = json.loads(ev["payload"])
        if p.get("lead_message_id") is not None:  # the latest (a follow-up's) wins
            notice[p["question_id"]] = int(p["lead_message_id"])
    out = []
    for q in reversed(rows):
        mid = notice.get(q["question_id"])
        lead = None
        if mid is not None:
            m = conn.execute("SELECT delivered_at, via FROM messages WHERE id = ?",
                             (mid,)).fetchone()
            lead = {"message_id": mid, "delivered_at": m["delivered_at"] if m else None,
                    "via": m["via"] if m else None}
        out.append({"question_id": q["question_id"], "asker_session_id": q["asker_session_id"],
                    "asker_role": role_of(conn, q["asker_session_id"]),
                    "escalated_by": sent_up.get(q["question_id"], []),
                    "answered_by": q["answered_by"],
                    "answered_by_role": role_of(conn, q["answered_by"]),
                    "answered_at": q["answered_at"],
                    "asker_delivered_at": q["answer_delivered_at"], "lead_notice": lead})
    return out


def shift_deadlines(conn: sqlite3.Connection, order_id: str, by: float) -> int:
    """`resume` after `pause`: open deadlines move by the paused time (3.8)"""
    db.require_write(conn)
    cur = conn.execute("UPDATE questions SET deadline = deadline + ? WHERE order_id = ?"
                       " AND state IN ('open', 'claimed') AND deadline IS NOT NULL",
                       (by, order_id))
    return cur.rowcount


def client_since(conn: sqlite3.Connection, q: sqlite3.Row) -> float:
    """When the client became the owner: the last escalation to it, else the question's birth"""
    row = conn.execute("SELECT MAX(ts) FROM events WHERE order_id = ? AND type = 'escalated'"
                       " AND json_extract(payload, '$.question_id') = ?"
                       " AND json_extract(payload, '$.to_owner') = 'client'",
                       (q["order_id"], q["question_id"])).fetchone()
    return float(row[0]) if row and row[0] is not None else float(q["created_at"])


def waiting_on_client(conn: sqlite3.Connection, now: float | None = None,
                      order_id: str | None = None) -> list[dict[str, Any]]:
    """Open client-owned questions held past `CLIENT_REMINDER_S` (never auto-answered): the
    status and the UI show their orders as "waiting on you", oldest first"""
    ts = db.now() if now is None else now
    sql = "SELECT * FROM questions WHERE owner = 'client' AND state = 'open'"
    params: tuple[Any, ...] = ()
    if order_id is not None:
        sql, params = sql + " AND order_id = ?", (order_id,)
    out = []
    for q in conn.execute(sql + " ORDER BY created_at, rowid", params).fetchall():
        since = client_since(conn, q)
        if ts - since >= CLIENT_REMINDER_S:
            out.append({"order_id": q["order_id"], "question_id": q["question_id"],
                        "since": since, "text": q["text"][:200]})
    return sorted(out, key=lambda x: x["since"])


def _asker_gone(conn: sqlite3.Connection, q: sqlite3.Row) -> str | None:
    if q["asker_session_id"] == GRAPH_ASKER:
        return None
    o = conn.execute("SELECT state, reason FROM orders WHERE order_id = ?",
                     (q["order_id"],)).fetchone()
    if o is None or o["state"] in ("merged", "cancelled", "failed"):
        return "lead_lost" if o is not None and o["reason"] == "lead_lost" else "order_ended"
    s = _session(conn, q["asker_session_id"])
    if not _live(s):
        if s is not None and s["role"] == "lead" and s["task_id"] is None:
            # a lost lead's questions wait for its replacement (a usage limit or a pause may
            # delay it), which takes them over (`handover.transfer`)
            return None
        return "asker_ended"
    assert s is not None
    if s["task_id"]:
        t = conn.execute("SELECT state FROM tasks WHERE task_id = ?",
                         (s["task_id"],)).fetchone()
        if t is None or t["state"] in ("integrated", "failed", "cancelled"):
            return "task_ended"
    return None


def tick(conn: sqlite3.Connection, now: float | None = None) -> dict[str, Any]:
    """The supervisor's question pass, in one write: withdraw questions whose asker ended;
    hand a lost owner's questions to its replacement (or one level up) at once; move each
    open or claimed question past its deadline one level up (cause `timeout`). Paused orders'
    deadlines are frozen. Safe to run concurrently and repeatedly: every move is a
    compare-and-set on owner (and deadline)"""
    ts = db.now() if now is None else now
    escalated: list[dict[str, Any]] = []
    withdrawn: list[str] = []
    with db.write(conn):
        for q in conn.execute("SELECT * FROM questions WHERE state IN ('open', 'claimed')"
                              " ORDER BY created_at, rowid").fetchall():
            reason = _asker_gone(conn, q)
            if reason is not None:
                if withdraw(conn, q["question_id"], reason, ts):
                    withdrawn.append(q["question_id"])
                continue
            if q["owner"] == CLIENT:
                continue
            o = conn.execute("SELECT state FROM orders WHERE order_id = ?",
                             (q["order_id"],)).fetchone()
            if o["state"] == "paused":
                continue
            if not _live(_session(conn, q["owner"])):
                heir = replacement_of(conn, q["owner"], q["order_id"])
                to, level = ((heir, q["level"]) if heir else
                             next_owner(conn, q["owner"], q["level"], q["order_id"]))
                cause = "owner_lost"
            elif q["deadline"] is not None and q["deadline"] <= ts:
                to, level = next_owner(conn, q["owner"], q["level"], q["order_id"])
                cause = "timeout"
            else:
                continue
            row = _move(conn, q, to, level, cause=cause, now=ts)
            escalated.append({"question_id": q["question_id"], "from_owner": q["owner"],
                              "to_owner": row["owner"], "level": row["level"],
                              "cause": cause})
    return {"escalated": escalated, "withdrawn": withdrawn}

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
