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

from . import CONTRACT, db, events, idempotency, machines
from .errors import VerbError
from .orders import order_row

CLUSTER = machines.CLUSTER

#: Where the main PR exists: feedback about it can arrive (design 2.4)
MAIN_PR_STATES = frozenset({"finishing", "ready_for_main"})

#: Order states each A verb accepts, from the cluster table's moves (design 2.4)
ACCEPTS: dict[str, frozenset[str]] = {
    "cancel": frozenset(s for s in CLUSTER.states if CLUSTER.legal(s, "cancelled")),
    "pause": frozenset({"running"}),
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


def _validate(conn: sqlite3.Connection, verb: str, args: dict[str, Any]) -> dict[str, Any]:
    order_id = args.get("order_id")
    if order_id is None:
        return {}
    order = order_row(conn, order_id)
    projected = projected_state(conn, order_id, order["state"])
    accepts = ACCEPTS[verb]
    to = target(verb, args)
    if projected not in accepts or (to is not None and not CLUSTER.legal(projected, to)):
        raise VerbError("invalid_state", order_id=order_id, state=order["state"],
                        projected=projected, accepts=sorted(accepts))
    if verb == "feedback" and order["main_pr"] is None:
        raise VerbError("invalid_state", order_id=order_id, state=order["state"],
                        projected=projected, detail="no PR to main yet")
    return {}


def record(conn: sqlite3.Connection, verb: str, command_id: str, args: dict[str, Any],
           now: float | None = None) -> dict[str, Any]:
    """Validate an A verb against the store, then record it `pending` (idempotent)"""
    return idempotency.run(conn, command_id=command_id, verb=verb, mode="A", args=args,
                           order_id=args.get("order_id"),
                           apply=lambda: _validate(conn, verb, args), now=now)


def feedback(conn: sqlite3.Connection, order_id: str, kind: str, text: str | None,
             command_id: str, now: float | None = None) -> dict[str, Any]:
    if kind not in FEEDBACK_KINDS:
        raise VerbError("bad_args", detail=f"--kind must be one of {', '.join(FEEDBACK_KINDS)}")
    if kind == "review" and not (text or "").strip():
        raise VerbError("bad_args", detail="review feedback needs --text")
    return record(conn, "feedback", command_id,
                  {"order_id": order_id, "kind": kind, "text": text}, now)


def sync(conn: sqlite3.Connection, order_id: str | None, project: str | None,
         command_id: str, now: float | None = None) -> dict[str, Any]:
    if (order_id is None) == (project is None):
        raise VerbError("bad_args", detail="sync takes an order id or --project, not both")
    args: dict[str, Any] = {"order_id": order_id} if order_id else {"project": project}
    return record(conn, "sync", command_id, args, now)


def answer(conn: sqlite3.Connection, question_id: str, text: str, command_id: str,
           now: float | None = None) -> dict[str, Any]:
    """Answer a question owned by `client` (mode S). Another owner's: `answer_refused`,
    recorded as an event once; a retry under the same command id replays it"""
    if not text.strip():
        raise VerbError("bad_args", detail="answer text is empty")
    ts = db.now() if now is None else now

    def apply() -> dict[str, Any]:
        q = conn.execute("SELECT * FROM questions WHERE question_id = ?",
                         (question_id,)).fetchone()
        if q is None:
            raise VerbError("unknown_question", question_id=question_id)
        if q["owner"] != "client":
            events.append_for_order(conn, "answer_refused", q["order_id"], ts=ts,
                                    question_id=question_id, by="client",
                                    current_owner=q["owner"])
            return VerbError("answer_refused", question_id=question_id,
                             current_owner=q["owner"]).payload()
        # Client-owned questions are never claimed: open -> answered, owner unchanged
        machines.move_question(conn, question_id, "open", "answered", owner="client",
                               sets={"answer": text, "answered_by": "client",
                                     "answered_at": ts},
                               fields={"by": "client"}, now=ts)
        return {"ok": True, "contract": CONTRACT, "command_id": command_id,
                "question_id": question_id, "state": "answered"}

    order = conn.execute("SELECT order_id FROM questions WHERE question_id = ?",
                         (question_id,)).fetchone()
    return idempotency.run(conn, command_id=command_id, verb="answer", mode="S",
                           args={"question_id": question_id, "text": text},
                           order_id=order["order_id"] if order else None, apply=apply, now=ts)
