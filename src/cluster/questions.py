"""Questions and their escalation (design 2.4, 3.8)

A question climbs an owner chain: the asker's parent session, that session's parent, ...,
and finally `client`. `level` is the number of hops from the asker (its parent owns it at
level 1). At `MAX_LEVEL` the owner is `client` whatever the chain says (depth cap; v0 chains
are worker -> lead -> client, so it binds only with v1 sub-leads). A session owner has
`TIMEOUT_S` to answer or claim; a claim is a lease of the same length held by the owner alone.
Past either deadline `tick` moves it one level up (never more than one per tick, so no level is
skipped); `client` has no deadline. Every move goes through `machines.move_question`, guarded
on the current owner (and for a timeout on the deadline), so a claim, an answer and an
escalation racing on one question have exactly one winner.

The first valid answer wins: an answer from anyone but the current owner, or after the
question was answered or withdrawn, is refused with an `answer_refused` event that carries its
text, so the current owner sees it. The answer reaches the parked asker by `deliver_answer`:
from the asker's `cluster wait`, or from the supervisor when it resumes the session with it.
Delivery un-parks the session (`parked -> working`) and its task (`asking -> asked_from`).
A question is withdrawn when its asker's session or task or order ends.
"""

import sqlite3
from typing import Any

from . import CONTRACT, db, events, ids, machines
from .errors import VerbError
from .identity import CLIENT, Caller

TIMEOUT_S = 300.0
MAX_LEVEL = 5
MAX_TEXT = 4000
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


def parent_of(conn: sqlite3.Connection, owner: str, order_id: str) -> str:
    """The next owner above `owner`: its parent session if live, else the order's current lead
    (a replaced lead), else `client`"""
    if owner == CLIENT:
        return CLIENT
    row = conn.execute("SELECT role, parent_session_id FROM sessions WHERE session_id = ?",
                       (owner,)).fetchone()
    if row is None or row["role"] == "lead":
        return CLIENT
    parent = row["parent_session_id"]
    if parent:
        p = conn.execute("SELECT state FROM sessions WHERE session_id = ?", (parent,)).fetchone()
        if p is not None and p["state"] in LIVE_SESSION:
            return parent
    lead = current_lead(conn, order_id)
    return lead if lead and lead != owner else CLIENT


def next_owner(conn: sqlite3.Connection, owner: str, level: int,
               order_id: str) -> tuple[str, int]:
    """(owner, level) one hop up; the depth cap sends it to `client` at `MAX_LEVEL`"""
    up = level + 1
    if up >= MAX_LEVEL:
        return CLIENT, MAX_LEVEL
    return parent_of(conn, owner, order_id), up


def _deadline(owner: str, now: float) -> float | None:
    return None if owner == CLIENT else now + TIMEOUT_S


def _get(conn: sqlite3.Connection, question_id: str) -> sqlite3.Row:
    q = conn.execute("SELECT * FROM questions WHERE question_id = ?",
                     (question_id,)).fetchone()
    if q is None:
        raise VerbError("unknown_question", question_id=question_id)
    return q


def ask(conn: sqlite3.Connection, caller: Caller, text: str, now: float) -> dict[str, Any]:
    """`cluster ask` inside the caller's write: the question goes to the caller's parent and
    the caller parks (session `parked`, task `asking`)"""
    text = text.strip()
    if not text:
        raise VerbError("bad_args", detail="the question is empty")
    if len(text) > MAX_TEXT:
        raise VerbError("bad_args", detail=f"a question is at most {MAX_TEXT} characters")
    assert caller.session_id and caller.order_id
    s = conn.execute("SELECT state FROM sessions WHERE session_id = ?",
                     (caller.session_id,)).fetchone()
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
    q = _get(conn, question_id)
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
                 now: float) -> dict[str, Any]:
    """The one answer path, for a lead's `cluster answer` and the client's alike, inside the
    caller's write. A refusal is returned (not raised) so its `answer_refused` event stays"""
    text = text.strip()
    if not text:
        raise VerbError("bad_args", detail="answer text is empty")
    q = _get(conn, question_id)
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
    machines.move_question(conn, question_id, q["state"], "answered", owner=by,
                           sets={"answer": text, "answered_by": by, "answered_at": now,
                                 "deadline": None},
                           fields={"by": by}, now=now)
    return {"ok": True, "contract": CONTRACT, "question_id": question_id, "state": "answered"}


def escalate(conn: sqlite3.Connection, caller: Caller, question_id: str,
             now: float) -> dict[str, Any]:
    """The owner sends it one level up at once (`escalated`, cause `explicit`)"""
    q = _get(conn, question_id)
    if q["owner"] != caller.name or q["state"] not in OPEN:
        raise VerbError("state_changed", state=q["state"], current_owner=q["owner"])
    if caller.is_client:
        raise VerbError("invalid_state", detail="the client is the top of the chain")
    row = _move_up(conn, q, "explicit", now)
    return {"ok": True, "contract": CONTRACT, "question_id": question_id,
            "owner": row["owner"], "level": row["level"]}


def _move_up(conn: sqlite3.Connection, q: sqlite3.Row, cause: str,
             now: float) -> sqlite3.Row:
    owner, level = next_owner(conn, q["owner"], q["level"], q["order_id"])
    return machines.move_question(
        conn, q["question_id"], q["state"], "open", owner=q["owner"], cause=cause,
        sets={"owner": owner, "level": level, "deadline": _deadline(owner, now),
              "claimed_by": None, "claimed_at": None},
        fields={"to_owner": owner, "level": level}, now=now)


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


def withdraw_for_task(conn: sqlite3.Connection, task_id: str, reason: str,
                      now: float) -> list[str]:
    """Withdraw every open question asked by a session of this task"""
    qs = conn.execute(
        "SELECT q.question_id FROM questions q JOIN sessions s"
        " ON s.session_id = q.asker_session_id WHERE s.task_id = ? AND q.state IN"
        " ('open', 'claimed')", (task_id,)).fetchall()
    return [q["question_id"] for q in qs if withdraw(conn, q["question_id"], reason, now)]


def deliver_answer(conn: sqlite3.Connection, question_id: str, now: float) -> bool:
    """Hand an answer to its asker, inside the caller's write: marks it delivered (once:
    False if someone already did) and un-parks the asker's session and task"""
    db.require_write(conn)
    cur = conn.execute("UPDATE questions SET answer_delivered_at = ? WHERE question_id = ?"
                       " AND state = 'answered' AND answer_delivered_at IS NULL",
                       (now, question_id))
    if cur.rowcount != 1:
        return False
    q = _get(conn, question_id)
    s = conn.execute("SELECT state, task_id FROM sessions WHERE session_id = ?",
                     (q["asker_session_id"],)).fetchone()
    if s is None:
        return True
    still = conn.execute("SELECT 1 FROM questions WHERE asker_session_id = ? AND state IN"
                         " ('open', 'claimed') LIMIT 1", (q["asker_session_id"],)).fetchone()
    if still is not None:
        return True
    if s["state"] == "parked":
        machines.move_session(conn, q["asker_session_id"], "parked", "working", now=now)
    if s["task_id"]:
        t = conn.execute("SELECT state, asked_from FROM tasks WHERE task_id = ?",
                         (s["task_id"],)).fetchone()
        if t is not None and t["state"] == "asking" and t["asked_from"]:
            machines.move_task(conn, s["task_id"], "asking", t["asked_from"],
                               reason="answered", now=now)
    return True


def undelivered_answers(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Answered questions whose live asker has not had the answer yet: the supervisor resumes
    each parked asker with its answer, then calls `deliver_answer`"""
    return conn.execute(
        "SELECT q.question_id, q.order_id, q.asker_session_id, q.answer, q.answered_by"
        " FROM questions q JOIN sessions s ON s.session_id = q.asker_session_id"
        " WHERE q.state = 'answered' AND q.answer_delivered_at IS NULL"
        f" AND s.state IN ({','.join('?' * len(LIVE_SESSION))}) ORDER BY q.answered_at",
        LIVE_SESSION).fetchall()


def shift_deadlines(conn: sqlite3.Connection, order_id: str, by: float) -> int:
    """`resume` after `pause`: open deadlines move by the paused time (3.8)"""
    db.require_write(conn)
    cur = conn.execute("UPDATE questions SET deadline = deadline + ? WHERE order_id = ?"
                       " AND state IN ('open', 'claimed') AND deadline IS NOT NULL",
                       (by, order_id))
    return cur.rowcount


def _asker_gone(conn: sqlite3.Connection, q: sqlite3.Row) -> str | None:
    if q["asker_session_id"] == GRAPH_ASKER:
        return None
    o = conn.execute("SELECT state FROM orders WHERE order_id = ?", (q["order_id"],)).fetchone()
    if o is None or o["state"] in ("merged", "cancelled", "failed"):
        return "order_ended"
    s = conn.execute("SELECT state, task_id FROM sessions WHERE session_id = ?",
                     (q["asker_session_id"],)).fetchone()
    if s is None or s["state"] not in LIVE_SESSION:
        return "asker_ended"
    if s["task_id"]:
        t = conn.execute("SELECT state FROM tasks WHERE task_id = ?",
                         (s["task_id"],)).fetchone()
        if t is None or t["state"] in ("integrated", "failed", "cancelled"):
            return "task_ended"
    return None


def tick(conn: sqlite3.Connection, now: float | None = None) -> dict[str, Any]:
    """The supervisor's question pass, in one write: withdraw questions whose asker ended,
    then move each open or claimed question past its deadline one level up (cause
    `timeout`). Paused orders' deadlines are frozen. Safe to run concurrently and repeatedly:
    every move is a compare-and-set on owner and deadline"""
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
            if q["owner"] == CLIENT or q["deadline"] is None or q["deadline"] > ts:
                continue
            o = conn.execute("SELECT state FROM orders WHERE order_id = ?",
                             (q["order_id"],)).fetchone()
            if o["state"] == "paused":
                continue
            row = _move_up(conn, q, "timeout", ts)
            escalated.append({"question_id": q["question_id"], "from_owner": q["owner"],
                              "to_owner": row["owner"], "level": row["level"]})
    return {"escalated": escalated, "withdrawn": withdrawn}
