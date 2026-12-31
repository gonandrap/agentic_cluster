# cluster hook protocol 1
"""Messages between a lead and its own workers, and from the client to a lead (design 2.1,
2.2, 3.4)

Routing: the client writes to an order's lead (`to_session_id` NULL: whoever leads it when
it is delivered). A lead writes to a live worker or integrator of its own order, named by task
id or session id. A worker or integrator writes to its own lead (NULL: the current one).
Anything else (a reviewer, another order, a lead to a lead, a session to the client) is
refused with `message_refused`. Delivery marks `delivered_at` and `via` exactly once: the hook
mid-turn (`via='hook'`), `cluster wait` at wake (`'wait'`), `cluster inbox` (`'inbox'`) or
the supervisor's resume.
"""

import os
import sqlite3
from collections.abc import Mapping
from typing import Any

from . import CONTRACT, boundary, db, idempotency
from .errors import VerbError
from .identity import Caller
from .orders import order_row

MAX_BODY = 8000
WORKERS = ("worker", "integrator")
LIVE_SESSION = ("spawning", "working", "idle", "parked")
TERMINAL_ORDER = ("merged", "cancelled", "failed")
#: The sender of the client's messages (`messages.sender`)
CLIENT = "client"
#: `inbox` shows the undelivered messages and at most this many recent delivered ones
RECENT = 10


def _body(text: str) -> str:
    body = text.strip()
    if not body:
        raise VerbError("bad_args", detail="the message is empty")
    if len(body) > MAX_BODY:
        raise VerbError("bad_args", detail=f"a message is at most {MAX_BODY} characters")
    return body


def _insert(conn: sqlite3.Connection, order_id: str, to: str | None, sender: str, body: str,
            now: float) -> int:
    db.require_write(conn)
    cur = conn.execute("INSERT INTO messages (order_id, to_session_id, sender, body, created_at)"
                       " VALUES (?, ?, ?, ?, ?)", (order_id, to, sender, body, now))
    return int(cur.lastrowid or 0)


def client_to_lead(conn: sqlite3.Connection, order_id: str, body: str, now: float) -> int:
    """The client's message to an order's lead, inside the caller's write: the one path for
    `send <order_id>` and for review feedback (`commands_apply`); the supervisor's mail stage,
    the hook or `cluster wait` delivers it"""
    return _insert(conn, order_id, None, CLIENT, body, now)


def client_to_session(conn: sqlite3.Connection, order_id: str, session_id: str, body: str,
                      now: float) -> int:
    """The client's follow-up to the session that asked it a question (inside the caller's
    write), delivered like any other mail"""
    return _insert(conn, order_id, session_id, CLIENT, body, now)


def worker_session(conn: sqlite3.Connection, order_id: str, target: str) -> sqlite3.Row | None:
    """The live worker or integrator session of `order_id` named by task id or session id"""
    marks = ",".join("?" * len(LIVE_SESSION))
    return conn.execute(
        f"SELECT * FROM sessions WHERE order_id = ? AND role IN ('worker', 'integrator')"
        f" AND state IN ({marks}) AND (session_id = ? OR task_id = ?)"
        f" ORDER BY created_at DESC, rowid DESC LIMIT 1",
        (order_id, *LIVE_SESSION, target, target)).fetchone()


def send(conn: sqlite3.Connection, caller: Caller, target: str, text: str,
         now: float) -> dict[str, Any]:
    """A session's message, inside its write, under the routing rules above"""
    body = _body(text)
    assert caller.order_id and caller.session_id
    if caller.role == "lead":
        row = worker_session(conn, caller.order_id, target)
        if row is None:
            raise VerbError("message_refused", target=target,
                            detail="a lead messages only a live worker of its own order")
        task = conn.execute("SELECT state, pr FROM tasks WHERE task_id = ?",
                            (row["task_id"],)).fetchone()
        if task is not None and task["state"] == "integrated":
            raise VerbError("message_refused", target=target, task_id=row["task_id"],
                            pr=task["pr"],
                            detail="that task is merged and its worker rests. For information "
                            f"about its work, read its merged PR #{task['pr']} and its diff "
                            "yourself. Reopen only for a change to the code: `cluster task "
                            f"reopen {row['task_id']} --text '<the change>'`, which first "
                            "refreshes its branch")
        from . import reopen

        if row["task_id"] and reopen.awaiting(conn, row["task_id"]):
            raise VerbError("message_refused", target=target, task_id=row["task_id"],
                            detail="that task's reopen is not handed to its worker yet; send "
                            "this once the `reopen` event says `resumed`, so it lands after "
                            "the notice that the code moved")
        to: str | None = row["session_id"]
    elif caller.role in WORKERS:
        if target not in ("lead", caller.parent_session_id):
            raise VerbError("message_refused", target=target,
                            detail="a worker messages only its lead: send lead '<text>'")
        to = None
    else:
        raise VerbError("message_refused", detail=f"a {caller.role} sends no messages")
    mid = _insert(conn, caller.order_id, to, caller.session_id, body, now)
    return {"ok": True, "contract": CONTRACT, "message_id": mid, "to": to or "lead"}


def client_send(conn: sqlite3.Connection, order_id: str, text: str, command_id: str,
                now: float | None = None) -> dict[str, Any]:
    """The client's `send <order_id> <text>` (2.1): to the order's lead, mode S"""
    ts = db.now() if now is None else now
    body = _body(text)

    def apply() -> dict[str, Any]:
        order = order_row(conn, order_id)
        if order["state"] in TERMINAL_ORDER or order["state"] == "held":
            raise VerbError("invalid_state", order_id=order_id, state=order["state"])
        mid = client_to_lead(conn, order_id, body, ts)
        return {"ok": True, "contract": CONTRACT, "command_id": command_id,
                "message_id": mid, "to": "lead"}

    return idempotency.run(conn, command_id=command_id, verb="send", mode="S",
                           args={"order_id": order_id, "text": body}, order_id=order_id,
                           apply=apply, now=ts)


def pending_for(conn: sqlite3.Connection, session: sqlite3.Row) -> list[sqlite3.Row]:
    """A session's undelivered messages, oldest first (NULL `to_session_id`: the lead's)"""
    return conn.execute(
        "SELECT * FROM messages WHERE order_id = ? AND delivered_at IS NULL"
        " AND (to_session_id = ? OR (to_session_id IS NULL AND ? = 'lead')) ORDER BY id",
        (session["order_id"], session["session_id"], session["role"])).fetchall()


def mark_delivered(conn: sqlite3.Connection, message_ids: list[int], via: str,
                   now: float) -> list[int]:
    """Mark undelivered messages delivered, inside the caller's write; returns those this call
    marked (a message someone else delivered first is not returned)"""
    db.require_write(conn)
    marked = []
    for mid in message_ids:
        cur = conn.execute("UPDATE messages SET delivered_at = ?, via = ? WHERE id = ?"
                           " AND delivered_at IS NULL", (now, via, mid))
        if cur.rowcount == 1:
            marked.append(mid)
    return marked


def inbox(conn: sqlite3.Connection, caller: Caller, now: float) -> dict[str, Any]:
    """`cluster inbox` from a session, inside its write: undelivered messages (now delivered,
    `via='inbox'`) and the most recent delivered ones"""
    session = conn.execute("SELECT * FROM sessions WHERE session_id = ?",
                           (caller.session_id,)).fetchone()
    new = pending_for(conn, session)
    marked = set(mark_delivered(conn, [m["id"] for m in new], "inbox", now))
    recent = conn.execute(
        "SELECT * FROM messages WHERE order_id = ? AND delivered_at IS NOT NULL"
        " AND (to_session_id = ? OR (to_session_id IS NULL AND ? = 'lead'))"
        " ORDER BY id DESC LIMIT ?",
        (session["order_id"], session["session_id"], session["role"], RECENT + len(marked))
    ).fetchall()

    def view(m: sqlite3.Row) -> dict[str, Any]:
        return {"id": m["id"], "from": m["sender"], "body": m["body"], "at": m["created_at"]}

    return {"ok": True, "contract": CONTRACT,
            "new": [view(m) for m in new if m["id"] in marked],
            "recent": [view(m) for m in reversed(recent) if m["id"] not in marked][-RECENT:]}


def read_one(conn: sqlite3.Connection, caller: Caller, message_id: int,
             now: float) -> dict[str, Any]:
    """`cluster inbox --id <id>`, inside the caller's write: one of the caller's own messages
    whole; reading it is its delivery (`via='inbox'`). Anyone else's: `unknown_message`"""
    session = conn.execute("SELECT * FROM sessions WHERE session_id = ?",
                           (caller.session_id,)).fetchone()
    m = conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()
    if (m is None or session is None or m["order_id"] != session["order_id"]
            or not (m["to_session_id"] == session["session_id"]
                    or (m["to_session_id"] is None and session["role"] == "lead"))):
        raise VerbError("unknown_message", message_id=message_id)
    marked = bool(mark_delivered(conn, [message_id], "inbox", now))
    return {"ok": True, "contract": CONTRACT, "id": m["id"], "from": m["sender"],
            "body": m["body"], "at": m["created_at"], "delivered": marked}


# -- the CLI


def send_verb(verb: str, argv: list[str], env: Mapping[str, str] | None = None) -> int:
    """`cluster send`: the client's `send <order_id> <text> --command-id <id>`, or from a
    session (by its verb record) `send <task_id|session_id|lead> <text>`"""
    from . import drafts, session_verbs

    environ = os.environ if env is None else env
    as_json = "--json" in argv
    p = session_verbs.Parser(prog="cluster send")
    p.add_argument("--json", action="store_true")
    p.add_argument("--command-id")
    p.add_argument("target")
    session_verbs.text_argument(p, session_verbs.drafted(argv))
    try:
        ns = p.parse_args(argv)
        session_verbs.check_text(ns)
    except session_verbs.ArgsError as exc:
        boundary.emit({"ok": False, "error": "bad_args", "detail": str(exc)}, as_json)
        return boundary.BAD_ARGS

    by_client = False

    def body() -> dict[str, Any]:
        nonlocal by_client
        conn = db.connect()
        try:
            now = db.now()
            caller = session_verbs.authenticate(conn, verb, argv, environ, client_ok=True,
                                                now=now)
            if caller.is_client:
                if ns.draft:
                    raise VerbError("bad_args", detail=session_verbs.NO_CLIENT_DRAFT)
                if not ns.command_id:
                    raise VerbError("bad_args", detail="the client's send needs --command-id")
                by_client = True
                return client_send(conn, ns.target, ns.text, ns.command_id, now)

            def effect(text: str) -> drafts.Effect:
                return "send", {"target": ns.target, "text": text}, \
                    lambda: send(conn, caller, ns.target, text, now)

            if ns.draft:
                return drafts.run(conn, caller, "text", effect, now)
            name, args, fn = effect(ns.text)
            return session_verbs.apply(conn, caller, name, args, fn, now)
        finally:
            conn.close()

    code = boundary.guarded(body, as_json)
    if by_client:  # after the verb, its store connection closed; a failure is never the verb's
        try:
            from .thin_client import leadcost

            leadcost.note("send", [ns.target], None, env=environ)
        except Exception:  # noqa: BLE001, S110 - a sighting never fails a verb
            pass
    return code

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
