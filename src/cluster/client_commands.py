# cluster hook protocol 1
"""Client verbs that change state after `push` (design 2.1)

`answer` is mode S: validated and applied in its own transaction. `feedback`, `cancel`,
`pause`, `resume` and `sync` are mode A: validated synchronously, then recorded as a `pending`
command the supervisor applies; their outcome arrives as events, a failure as
`command_failed`.

A mode-A verb is validated against the order's **projected** state: its stored state with the
order's pending commands applied oldest first, each only where the cluster table allows it (as
the supervisor will). So `pause` then `resume` straight after is accepted, and nothing is
accepted after a pending `cancel`.
"""

import json
import sqlite3
from typing import Any

from . import CONTRACT, db, idempotency, machines
from .errors import VerbError
from .orders import order_row

CLUSTER = machines.CLUSTER

#: Where the main PR exists: feedback about it can arrive (design 2.4)
MAIN_PR_STATES = frozenset({"finishing", "ready_for_main"})
#: Where `feedback review` joins the round already in progress: no state move, the text is
#: mailed to the lead (a `paused` order gets it when resumed)
MID_ROUND_STATES = frozenset({"running", "paused"})

#: Order states each A verb accepts, from the cluster table's moves (design 2.4)
ACCEPTS: dict[str, frozenset[str]] = {
    "cancel": frozenset(s for s in CLUSTER.states if CLUSTER.legal(s, "cancelled")),
    # `running` moves to `paused`; the other live states are held in place (commands_apply)
    "pause": frozenset({"held", "starting", "running", "finishing", "ready_for_main"}),
    "resume": frozenset({"paused"}),
    # Merging main needs the cluster branch, which exists once the cluster is running
    "sync": frozenset({"running", "paused", "finishing", "ready_for_main"}),
    "feedback": MAIN_PR_STATES,
}
FEEDBACK_KINDS = ("review", "merged", "closed")
_FEEDBACK_TO = {"review": "running", "merged": "merged", "closed": "cancelled"}


def target(verb: str, args: dict[str, Any]) -> str | None:
    """The cluster state an A command moves its order to, or None (sync moves nothing)"""
    if verb == "feedback":
        return _FEEDBACK_TO[args["kind"]]
    return {"cancel": "cancelled", "pause": "paused", "resume": "running"}.get(verb)


def projected_state(conn: sqlite3.Connection, order_id: str, state: str) -> str:
    """`state` with the order's pending commands applied oldest first, where legal"""
    for cmd in conn.execute("SELECT verb, args FROM commands WHERE order_id = ? AND"
                            " state = 'pending' ORDER BY created_at, rowid", (order_id,)):
        to = target(cmd["verb"], json.loads(cmd["args"]))
        if to is not None and CLUSTER.legal(state, to):
            state = to
    return state


def _held(conn: sqlite3.Connection, order_id: str, projected: str) -> bool:
    """A hold in place recorded, or a pending `pause` that will hold (a live state other
    than `running`)"""
    from .commands_apply import HOLDABLE, hold

    if hold(conn, order_id) is not None:
        return True
    pending = conn.execute("SELECT 1 FROM commands WHERE order_id = ? AND state = 'pending'"
                           " AND verb = 'pause' LIMIT 1", (order_id,)).fetchone()
    return pending is not None and projected in HOLDABLE


def held_refusal(order_id: str, state: str) -> VerbError:
    """`feedback review` on an order a pause holds in place: it would move the order to
    `running` with the hold still on, so it is refused until the client resumes"""
    return VerbError("order_paused", order_id=order_id, state=state,
                     detail=f"the order is paused; run `cluster resume {order_id}` first, then"
                     " send the review feedback again")


def final_refusal(conn: sqlite3.Connection, order_id: str, state: str) -> None:
    """A resume of an order whose lead start was refused for good (`refusals`): refused with
    the rule and the vendor's message, so nothing starts again for the same refusal"""
    from . import refusals

    rec = refusals.get(conn, order_id)
    if rec is not None:
        raise VerbError(refusals.REASON, order_id=order_id, state=state,
                        rule=rec.get("rule"), detail=rec.get("detail"), hint=rec.get("hint"),
                        final=True)


def _validate(conn: sqlite3.Connection, verb: str, args: dict[str, Any]) -> dict[str, Any]:
    order_id = args.get("order_id")
    if order_id is None:
        return {}
    order = order_row(conn, order_id)
    projected = projected_state(conn, order_id, order["state"])
    accepts = ACCEPTS[verb]
    to = target(verb, args)
    if verb == "resume":
        final_refusal(conn, order_id, order["state"])
    if verb in ("pause", "resume") and projected not in ("paused", "cancelled") and _held(
            conn, order_id, projected):
        # a pause held in place (no edge to `paused`): resume lifts it, pause is a no-op
        return {}
    if verb == "pause" and projected in accepts:
        return {}  # `running` moves; the others are held in place
    if verb == "feedback" and args.get("kind") == "review" and projected in MID_ROUND_STATES:
        return {}  # more guidance for the round in progress: mailed, no state move
    if verb == "pause" and order["state"] == "paused" and projected == "paused":
        from .commands_apply import auto_resumed

        if auto_resumed(conn, order):
            return {}  # becomes the client's own pause: no automatic resume lifts it
    if projected not in accepts or (to is not None and not CLUSTER.legal(projected, to)):
        raise VerbError("invalid_state", order_id=order_id, state=order["state"],
                        projected=projected, accepts=sorted(accepts))
    if verb == "feedback" and args.get("kind") == "review" and _held(conn, order_id, projected):
        raise held_refusal(order_id, order["state"])
    if verb == "feedback" and order["main_pr"] is None:
        raise VerbError("invalid_state", order_id=order_id, state=order["state"],
                        projected=projected, detail="no PR to main yet")
    return {}


def _record_in_tx(conn: sqlite3.Connection, verb: str, command_id: str, args: dict[str, Any],
                  now: float) -> dict[str, Any]:
    """Validate and record a mode-A command inside the caller's active `db.write(conn)`"""
    db.require_write(conn)
    digest = idempotency.command_hash(verb, args)
    row = conn.execute("SELECT * FROM commands WHERE command_id = ?", (command_id,)).fetchone()
    if row is not None:
        if row["args_hash"] != digest:
            raise VerbError("command_id_reused", command_id=command_id)
        return idempotency._replay(row)
    _validate(conn, verb, args)
    row = idempotency.record_command(conn, command_id=command_id, verb=verb, mode="A",
                                     args=args, digest=digest, order_id=args.get("order_id"),
                                     now=now)
    return {"ok": True, "contract": CONTRACT, **idempotency.command_view(row)}


def record(conn: sqlite3.Connection, verb: str, command_id: str, args: dict[str, Any],
           now: float | None = None) -> dict[str, Any]:
    """Validate an A verb against the store, then record it `pending` (idempotent).
    When called inside an active `db.write(conn)` transaction, shares that transaction"""
    if conn.in_transaction:
        return _record_in_tx(conn, verb, command_id, args, db.now() if now is None else now)
    return idempotency.run(conn, command_id=command_id, verb=verb, mode="A", args=args,
                           order_id=args.get("order_id"),
                           apply=lambda: _validate(conn, verb, args), now=now)


def feedback(conn: sqlite3.Connection, order_id: str, kind: str, text: str | None,
             command_id: str, now: float | None = None) -> dict[str, Any]:
    """`feedback review` in `finishing`/`ready_for_main` sends the order back to `running`;
    in `running` or `paused` (a round in progress) it is mailed to the lead as additional
    guidance and the state is kept"""
    if kind not in FEEDBACK_KINDS:
        raise VerbError("bad_args", detail=f"--kind must be one of {', '.join(FEEDBACK_KINDS)}")
    if kind == "review" and not (text or "").strip():
        raise VerbError("bad_args", detail="review feedback needs --text or --text-file")
    return record(conn, "feedback", command_id,
                  {"order_id": order_id, "kind": kind, "text": text}, now)


def sync(conn: sqlite3.Connection, order_id: str | None, project: str | None,
         command_id: str, now: float | None = None) -> dict[str, Any]:
    if (order_id is None) == (project is None):
        raise VerbError("bad_args", detail="sync takes an order id or --project, not both")
    args: dict[str, Any] = {"order_id": order_id} if order_id else {"project": project}
    return record(conn, "sync", command_id, args, now)


#: The asker's mail for a second client answer to a question the client already answered
FOLLOW_UP = "Follow-up to your question {qid} from the client:\n{text}"
_LIVE_SESSION = ("spawning", "working", "idle", "parked")


def follow_up(conn: sqlite3.Connection, question_id: str, text: str, command_id: str,
              now: float) -> dict[str, Any] | None:
    """A client answer to a question the client itself already answered (an interim `wait`,
    then the real answer): the question stays answered and the text is mailed to its asker,
    or to the order's lead once the asker has ended, as a follow-up. On a `ci_not_reported`
    question it replaces the answer instead and the queue handles it as a first answer
    (`queue.ci_follow_up`). Refused on a held or ended order, as `send` is. None for any other
    question: the normal answer path decides"""
    from . import events, mailbox, questions
    from .queue import ci_follow_up

    q = conn.execute("SELECT * FROM questions WHERE question_id = ?",
                     (question_id,)).fetchone()
    if q is None or q["state"] != "answered" or q["answered_by"] != "client":
        return None
    body = text.strip()
    if len(body) > questions.MAX_ANSWER:
        raise VerbError("bad_args", detail=f"an answer is at most {questions.MAX_ANSWER} bytes")
    order = order_row(conn, q["order_id"])
    if order["state"] in mailbox.TERMINAL_ORDER or order["state"] == "held":
        raise VerbError("invalid_state", order_id=order["order_id"], state=order["state"],
                        question_id=question_id)
    reply = {"ok": True, "contract": CONTRACT, "question_id": question_id, "state": "answered",
             "follow_up": True, "command_id": command_id}
    ci = ci_follow_up(conn, question_id, body, now)
    if ci is not None:
        events.append_for_order(conn, "client_feedback", q["order_id"], ts=now,
                                kind="follow_up", command_id=command_id,
                                question_id=question_id, text=body[:500], chars=len(body))
        return {**reply, "ci": ci}
    marks = ",".join("?" * len(_LIVE_SESSION))
    asker = conn.execute(f"SELECT session_id FROM sessions WHERE session_id = ? AND state IN"
                         f" ({marks})", (q["asker_session_id"], *_LIVE_SESSION)).fetchone()
    mail = FOLLOW_UP.format(qid=question_id, text=body)
    notice = None
    if asker is not None:
        mid = mailbox.client_to_session(conn, q["order_id"], asker["session_id"], mail, now)
        # additive: the lead hears of it too, as of the first answer (`questions.notify_lead`)
        notice = questions.notify_lead(conn, q, f"The client sent a follow-up to its answer"
                                       f" to question {question_id}", body, now)
    else:
        mid = mailbox.client_to_lead(conn, q["order_id"], mail, now)
    events.append_for_order(conn, "client_feedback", q["order_id"], ts=now, kind="follow_up",
                            command_id=command_id, question_id=question_id,
                            text=body[:500], chars=len(body), lead_message_id=notice)
    return {**reply, "message_id": mid, "to": asker["session_id"] if asker else "lead",
            "lead_message_id": notice}


def project_guard(conn: sqlite3.Connection, question_id: str, project: str | None) -> None:
    """`answer --project <p>`: refuse (`wrong_project`) a question of another project's order,
    before anything is recorded (so the refusal is never stored under the command id). A
    question whose order row is gone: `order_missing`. An unknown question passes: the answer
    path says `unknown_question`. No-op without a project"""
    if project is None:
        return
    row = conn.execute("SELECT q.order_id, o.project FROM questions q LEFT JOIN orders o"
                       " USING (order_id) WHERE q.question_id = ?", (question_id,)).fetchone()
    if row is None or row["project"] == project:
        return
    if row["project"] is None:  # its order row is gone: no project to compare with
        raise VerbError("order_missing", question_id=question_id, order_id=row["order_id"],
                        expected=project,
                        detail=f"question {question_id}'s order {row['order_id']} is not in the"
                        " store, so its project cannot be checked; nothing was recorded")
    raise VerbError("wrong_project", question_id=question_id, order_id=row["order_id"],
                    project=row["project"], expected=project,
                    detail=f"question {question_id} belongs to project {row['project']!r}"
                    f" (order {row['order_id']}), not {project!r}; nothing was recorded")


def answer(conn: sqlite3.Connection, question_id: str, text: str, command_id: str,
           now: float | None = None, project: str | None = None) -> dict[str, Any]:
    """Answer a question owned by `client` (mode S), through the one answer path a lead's
    `cluster answer` takes too (`questions.apply_answer`). Another owner's: `answer_refused`,
    recorded as an event once; a retry under the same command id replays it. One the client
    already answered: a follow-up mailed to the asker (`follow_up`). `project`: refused
    (`wrong_project`) when the question belongs to another project (`project_guard`)"""
    from . import questions

    if not text.strip():
        raise VerbError("bad_args", detail="answer text is empty")
    project_guard(conn, question_id, project)
    ts = db.now() if now is None else now

    def apply() -> dict[str, Any]:
        from .queue import ci_answer_note

        follow = follow_up(conn, question_id, text, command_id, ts)
        if follow is not None:
            return follow
        result = questions.apply_answer(conn, question_id, text, "client", ts)
        if not result.get("ok"):
            return result
        note = ci_answer_note(conn, question_id, text)
        return {**result, "command_id": command_id, **({"note": note} if note else {})}

    order = conn.execute("SELECT order_id FROM questions WHERE question_id = ?",
                         (question_id,)).fetchone()
    return idempotency.run(conn, command_id=command_id, verb="answer", mode="S",
                           args={"question_id": question_id, "text": text},
                           order_id=order["order_id"] if order else None, apply=apply, now=ts)

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
