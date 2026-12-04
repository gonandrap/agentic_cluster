"""Client verbs that change state after `push` (design 2.1)

`answer` is mode S: validated and applied in its own transaction. `feedback`, `cancel`,
`pause`, `resume` and `sync` are mode A: validated synchronously against the order's current
state, then recorded as a `pending` command the supervisor applies; their outcome arrives as
events, a failure as `command_failed`.
"""

import sqlite3
from typing import Any

from . import CONTRACT, db, events, idempotency, machines
from .errors import VerbError
from .orders import order_row

TERMINAL = machines.CLUSTER.terminal

#: Order states each A verb accepts, from the cluster table's moves (design 2.4)
ACCEPTS: dict[str, frozenset[str]] = {
    "cancel": frozenset(s for s in machines.CLUSTER.states
                        if machines.CLUSTER.legal(s, "cancelled")),
    "pause": frozenset({"running"}),
    "resume": frozenset({"paused"}),
    # Merging main needs the cluster branch, which exists once the cluster is running
    "sync": frozenset({"running", "paused", "finishing", "ready_for_main"}),
    # The PR to main exists only in ready_for_main: review -> running, merged, closed -> cancelled
    "feedback": frozenset({"ready_for_main"}),
}
FEEDBACK_KINDS = ("review", "merged", "closed")


def _ok(**fields: Any) -> dict[str, Any]:
    return {"ok": True, "contract": CONTRACT, **fields}


def record(conn: sqlite3.Connection, verb: str, command_id: str, args: dict[str, Any],
           now: float | None = None) -> dict[str, Any]:
    """Validate an A verb against the store, then record it `pending` (idempotent)"""
    digest = idempotency.command_hash(verb, args)
    with db.write(conn):
        stored = idempotency.replay_command(conn, command_id, digest)
        if stored is not None:
            return {"contract": CONTRACT, **stored}
        order_id = args.get("order_id")
        if order_id is not None:
            state = order_row(conn, order_id)["state"]
            if state not in ACCEPTS[verb]:
                raise VerbError("invalid_state", order_id=order_id, state=state,
                                accepts=sorted(ACCEPTS[verb]))
        row = idempotency.record_command(conn, command_id=command_id, verb=verb, mode="A",
                                         args=args, digest=digest, order_id=order_id, now=now)
        return _ok(**idempotency.command_view(row))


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
    """Answer a question owned by `client` (mode S). Another owner's: `answer_refused`"""
    if not text.strip():
        raise VerbError("bad_args", detail="answer text is empty")
    ts = db.now() if now is None else now
    args = {"question_id": question_id, "text": text}
    digest = idempotency.command_hash("answer", args)
    with db.write(conn):
        stored = idempotency.replay_command(conn, command_id, digest)
        if stored is not None:
            return stored
        q = conn.execute("SELECT * FROM questions WHERE question_id = ?",
                         (question_id,)).fetchone()
        if q is None:
            raise VerbError("unknown_question", question_id=question_id)
        if q["owner"] == "client":
            # Client-owned questions are never claimed: open -> answered, owner unchanged
            machines.move_question(conn, question_id, "open", "answered",
                                   guards=(("owner", "=", "client"),),
                                   sets={"answer": text, "answered_by": "client"},
                                   fields={"by": "client"}, now=ts)
            result = _ok(command_id=command_id, question_id=question_id, state="answered")
            idempotency.record_command(conn, command_id=command_id, verb="answer", mode="S",
                                       args=args, digest=digest, order_id=q["order_id"],
                                       result=result, now=ts)
            return result
        # The refusal is itself an event (design 2.3), so it commits; no command is recorded
        events.append_for_order(conn, "answer_refused", q["order_id"], ts=ts,
                                question_id=question_id, by="client", current_owner=q["owner"])
    raise VerbError("answer_refused", question_id=question_id, current_owner=q["owner"])
