"""The supervisor's half of the mode-A client verbs (design 2 "Modes", 2.1, 2.4), and `purge`

A mode-A verb was validated against the order's projected state when it was recorded
(`client_commands`); the supervisor applies the `pending` rows oldest first, each in one write
transaction: the state move it asks for (through `machines.move_order`) and the command's own
move to `applied`, or, when the order's state no longer allows it, `failed` with the reason
(`command_failed`). A refusal is rolled back to a savepoint, so a half-applied command never
commits. Side effects outside the store (stopping sessions, deleting branches) are not done
here: the later stages act on the state the command left (`paused`, `cancelled`, a purge
request in `meta`).

| Verb | From | To / effect |
|---|---|---|
| `cancel` | any state the cluster table allows | `cancelled` (cleanup follows) |
| `pause` | `running` | `paused`, `paused_at` set (sessions stopped by the pause stage) |
| `resume` | `paused` | `running`; open question deadlines shift by the paused time |
| `feedback review` | `finishing`, `ready_for_main` | `running`, the text to the lead |
| `feedback merged` | `finishing`, `ready_for_main` | `merged`, only if GitHub says the PR merged |
| `feedback closed` | `finishing`, `ready_for_main` | `cancelled` |
| `sync` | `running`, `paused`, `finishing`, `ready_for_main` | a default-branch sync requested |
| `purge` | `failed` | the cleanup stage deletes what the failed cluster kept |
"""

import argparse
import json
import sqlite3
from typing import Any, NoReturn

from . import CONTRACT, boundary, db, events, ghcmd, idempotency, machines, mainsync, questions
from . import queuestate as qs
from .errors import VerbError
from .orders import order_row

CLUSTER = machines.CLUSTER
#: Where a purge request waits for the cleanup stage
PURGE_KEY = "supervisor/{order_id}/purge"
#: The sender of a client's message to a lead (`messages.sender`)
CLIENT = "client"
#: Commands applied per tick at most (the rest wait for the next)
BATCH = 100


def purge_key(order_id: str) -> str:
    return PURGE_KEY.format(order_id=order_id)


def pending(conn: sqlite3.Connection, limit: int = BATCH) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM commands WHERE state = 'pending'"
                        " ORDER BY created_at, rowid LIMIT ?", (limit,)).fetchall()


def apply_pending(conn: sqlite3.Connection, now: float, limit: int = BATCH
                  ) -> list[dict[str, Any]]:
    """Apply up to `limit` pending commands, oldest first; one outcome per command. One that
    cannot be decided now (GitHub unreachable) stays pending and the others still apply"""
    out = []
    for row in pending(conn, limit):
        try:
            out.append(apply_one(conn, row["command_id"], now))
        except (ghcmd.GhError, OSError) as exc:
            out.append({"command_id": row["command_id"], "state": "pending",
                        "retry": f"{type(exc).__name__}: {str(exc)[:200]}"})
    return out


def _main_pr_view(conn: sqlite3.Connection, cmd: sqlite3.Row) -> dict[str, Any] | None:
    """`feedback merged` is believed only when GitHub says so: read before the write"""
    args = json.loads(cmd["args"])
    if cmd["verb"] != "feedback" or args.get("kind") != "merged" or not cmd["order_id"]:
        return None
    order = conn.execute("SELECT repo, main_pr FROM orders WHERE order_id = ?",
                         (cmd["order_id"],)).fetchone()
    if order is None or order["main_pr"] is None:
        return None
    return ghcmd.view(order["repo"], int(order["main_pr"]),
                      "number,state,url,mergeCommit,headRefOid")


def apply_one(conn: sqlite3.Connection, command_id: str, now: float) -> dict[str, Any]:
    """Apply one pending command; a transient failure (GitHub unreachable) leaves it pending"""
    cmd = conn.execute("SELECT * FROM commands WHERE command_id = ?", (command_id,)).fetchone()
    if cmd is None or cmd["state"] != "pending":
        return {"command_id": command_id, "state": cmd["state"] if cmd else None}
    view = _main_pr_view(conn, cmd)
    with db.write(conn):
        cmd = conn.execute("SELECT * FROM commands WHERE command_id = ?",
                           (command_id,)).fetchone()
        if cmd["state"] != "pending":
            return {"command_id": command_id, "state": cmd["state"]}
        conn.execute("SAVEPOINT command")
        try:
            result = _apply(conn, cmd, json.loads(cmd["args"]), view, now)
        except VerbError as exc:
            conn.execute("ROLLBACK TO command")
            conn.execute("RELEASE command")
            machines.move_command(conn, command_id, "pending", "failed", error=exc.error,
                                  result=exc.payload(), now=now)
            return {"command_id": command_id, "verb": cmd["verb"], "state": "failed",
                    "error": exc.error}
        conn.execute("RELEASE command")
        machines.move_command(conn, command_id, "pending", "applied", result=result, now=now)
    return {"command_id": command_id, "verb": cmd["verb"], "state": "applied", **result}


def _refuse(order: sqlite3.Row, verb: str, **extra: Any) -> NoReturn:
    raise VerbError("invalid_state", order_id=order["order_id"], state=order["state"],
                    verb=verb, **extra)


def _move(conn: sqlite3.Connection, order: sqlite3.Row, to: str, reason: str, now: float,
          verb: str, sets: dict[str, Any] | None = None) -> sqlite3.Row:
    if not CLUSTER.legal(order["state"], to):
        _refuse(order, verb)
    return machines.move_order(conn, order["order_id"], order["state"], to, reason=reason,
                               sets=sets, now=now)


def resume_order(conn: sqlite3.Connection, order: sqlite3.Row, reason: str,
                 now: float) -> sqlite3.Row:
    """`paused -> running` inside the caller's write; open deadlines shift by the paused
    time (3.8)"""
    paused_for = max(0.0, now - float(order["paused_at"] or now))
    row = machines.move_order(conn, order["order_id"], "paused", "running", reason=reason,
                              sets={"paused_at": None}, now=now)
    questions.shift_deadlines(conn, order["order_id"], paused_for)
    return row


def pause_order(conn: sqlite3.Connection, order: sqlite3.Row, reason: str,
                now: float) -> sqlite3.Row | None:
    """Pause a live order inside the caller's write, from wherever it can get there:
    `running` directly; `finishing` and `ready_for_main` through `running` (the cluster table
    has no other path). None if the order cannot be paused (`starting`, terminal, paused)"""
    state = order["state"]
    if state in ("finishing", "ready_for_main"):
        machines.move_order(conn, order["order_id"], state, "running", reason=reason, now=now)
        state = "running"
    if state != "running":
        return None
    return machines.move_order(conn, order["order_id"], "running", "paused", reason=reason,
                               sets={"paused_at": now}, now=now)


def _apply(conn: sqlite3.Connection, cmd: sqlite3.Row, args: dict[str, Any],
           view: dict[str, Any] | None, now: float) -> dict[str, Any]:
    verb = cmd["verb"]
    if verb == "sync" and args.get("project"):
        rows = conn.execute(
            f"SELECT order_id FROM orders WHERE project = ? AND state IN"
            f" ({','.join('?' * len(mainsync.SYNCABLE))})",
            (args["project"], *mainsync.SYNCABLE)).fetchall()
        for r in rows:
            qs.put(conn, qs.key(r["order_id"], "sync"), {"why": "client sync", "at": now})
        return {"project": args["project"], "orders": [r["order_id"] for r in rows]}
    order = order_row(conn, args.get("order_id") or cmd["order_id"])
    oid = order["order_id"]
    if verb == "cancel":
        _move(conn, order, "cancelled", "client_cancel", now, verb)
        return {"order_id": oid, "state": "cancelled"}
    if verb == "pause":
        if order["state"] != "running":
            _refuse(order, verb)
        _move(conn, order, "paused", "client_pause", now, verb, sets={"paused_at": now})
        return {"order_id": oid, "state": "paused"}
    if verb == "resume":
        if order["state"] != "paused":
            _refuse(order, verb)
        resume_order(conn, order, "client_resume", now)
        return {"order_id": oid, "state": "running"}
    if verb == "sync":
        if order["state"] not in mainsync.SYNCABLE:
            _refuse(order, verb)
        qs.put(conn, qs.key(oid, "sync"), {"why": "client sync", "at": now})
        return {"order_id": oid, "sync": "requested"}
    if verb == "purge":
        if order["state"] != "failed":
            _refuse(order, verb)
        qs.put(conn, purge_key(oid), {"at": now, "command_id": cmd["command_id"]})
        return {"order_id": oid, "purge": "requested"}
    if verb == "feedback":
        return _feedback(conn, order, args, view, now)
    raise VerbError("unknown_verb", verb=verb)


def _feedback(conn: sqlite3.Connection, order: sqlite3.Row, args: dict[str, Any],
              view: dict[str, Any] | None, now: float) -> dict[str, Any]:
    oid, kind = order["order_id"], args.get("kind")
    if order["state"] not in ("finishing", "ready_for_main") or order["main_pr"] is None:
        _refuse(order, "feedback", kind=kind)
    number = int(order["main_pr"])
    if kind == "review":
        _move(conn, order, "running", "feedback_review", now, "feedback")
        conn.execute("INSERT INTO messages (order_id, to_session_id, sender, body, created_at)"
                     " VALUES (?, NULL, ?, ?, ?)",
                     (oid, CLIENT, f"Review of PR #{number} to {order['default_branch']} "
                      f"asks for changes:\n{args.get('text') or ''}\nAddress it with tasks, "
                      "then `cluster complete` again.", now))
        return {"order_id": oid, "state": "running"}
    if kind == "closed":
        _move(conn, order, "cancelled", "feedback_closed", now, "feedback")
        return {"order_id": oid, "state": "cancelled"}
    if kind != "merged":
        raise VerbError("bad_args", detail=f"feedback kind {kind!r}")
    if view is None or view.get("state") != "MERGED":
        raise VerbError("not_merged", order_id=oid, pr=number,
                        github_state=(view or {}).get("state"))
    merge_sha = (view.get("mergeCommit") or {}).get("oid")
    pr = conn.execute("SELECT state FROM prs WHERE order_id = ? AND number = ?",
                      (oid, number)).fetchone()
    if pr is not None and pr["state"] == "open":
        machines.move_pr(conn, oid, number, "open", "merged",
                         sets={"merge_sha": merge_sha} if merge_sha else None, now=now)
    _move(conn, order, "merged", "user_merged", now, "feedback")
    events.append_for_order(conn, "merged", oid, ts=now, pr=number, merge_sha=merge_sha)
    rows = conn.execute(
        f"SELECT order_id FROM orders WHERE project = ? AND order_id != ? AND state IN"
        f" ({','.join('?' * len(mainsync.SYNCABLE))})",
        (order["project"], oid, *mainsync.SYNCABLE)).fetchall()
    for r in rows:
        qs.put(conn, qs.key(r["order_id"], "sync"), {"why": f"{oid} merged", "at": now})
    return {"order_id": oid, "state": "merged", "merge_sha": merge_sha}


# -- the `purge` verb (2.1, mode A)


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise VerbError("bad_args", detail=message)


def record_purge(conn: sqlite3.Connection, order_id: str, command_id: str,
                 now: float | None = None) -> dict[str, Any]:
    """Validate (the order is `failed`) and record a pending `purge`"""

    def validate() -> dict[str, Any]:
        order = order_row(conn, order_id)
        if order["state"] != "failed":
            raise VerbError("invalid_state", order_id=order_id, state=order["state"],
                            accepts=["failed"])
        return {}

    return idempotency.run(conn, command_id=command_id, verb="purge", mode="A",
                           args={"order_id": order_id}, order_id=order_id, apply=validate,
                           now=now)


def purge_verb(verb: str, argv: list[str]) -> int:
    """`cluster purge <order_id> --command-id <id>`: delete what a failed cluster kept"""
    as_json = "--json" in argv
    p = _Parser(prog="cluster purge", description="delete what a failed cluster kept")
    p.add_argument("--json", action="store_true")
    p.add_argument("--command-id", required=True)
    p.add_argument("order_id")

    def body() -> dict[str, Any]:
        ns = p.parse_args(argv)
        conn = db.connect()
        try:
            return {"contract": CONTRACT, **record_purge(conn, ns.order_id, ns.command_id)}
        finally:
            conn.close()

    return boundary.guarded(body, as_json)
