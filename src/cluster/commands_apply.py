# cluster hook protocol 1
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
| `pause` | any live state | `running`: `paused`; the others: held in place (below) (3) |
| `resume` | `paused`, or held | `running`, or the hold lifted; deadlines shift (3.8); woken (2) |
| `feedback review` | `finishing`, `ready_for_main` | `running`, the text to the lead (1) |
| `feedback review` | `running`, `paused` | state kept; the text to the lead as guidance (4) |
| `feedback merged` | `finishing`, `ready_for_main` | `merged`, only if GitHub says the PR merged |
| `feedback closed` | `finishing`, `ready_for_main` | `cancelled` |
| `sync` | `running`, `paused`, `finishing`, `ready_for_main` | a default-branch sync requested |
| `purge` | `failed` | the cleanup stage deletes what the failed cluster kept |

(1) Not while a pause holds the order in place: it would run with the hold still on, so it is
refused (`order_paused`, at record time and again when applied): `resume` first.
(2) Every resume (the client's, and the supervisor's after a usage limit or the guard coming
back) mails `RESUMED` to the lead and to idle workers of running or repair tasks, so the mail
stage wakes them.
(3) On an order already paused for a reason the supervisor lifts by itself (`usage_limit`,
`guard_unavailable`, `agy_verifying`) it is accepted and the pause becomes `client_pause`: no
automatic resume lifts it and nothing is woken; only `resume` does.
(4) A round is already in progress: the text is mailed to the lead ("additional review feedback
from the client"), which the mail stage wakes with it (an order `paused` keeps it until
resumed, since the mail stage serves only running orders); `client_feedback` records it.

A live state with no edge to `paused` (`held`, `starting`, `finishing`, `ready_for_main`) is
paused by holding it in place: `meta` `supervisor/<id>/hold` keeps the reason and since when,
the state is kept, so `resume` (and a user's merge meanwhile) continues the order's flow. The
supervisor stops its sessions and starts or resumes nothing of it while held. Usage-limit,
login and guard-tamper pauses take the same path. `resume` after the safety fuse tripped
(reason `ceiling`) also raises each fuse limit by its step.
"""

import argparse
import json
import sqlite3
from typing import Any, NoReturn

from . import (
    CONTRACT,
    boundary,
    db,
    events,
    ghcmd,
    ghreads,
    idempotency,
    machines,
    mailbox,
    mainsync,
    questions,
    refusals,
)
from . import queuestate as qs
from .client_commands import MID_ROUND_STATES, final_refusal, held_refusal
from .errors import VerbError
from .orders import order_row

CLUSTER = machines.CLUSTER
#: Where a purge request waits for the cleanup stage
PURGE_KEY = "supervisor/{order_id}/purge"
#: A pause held in place (a live state with no edge to `paused`): {from, reason, at}; removed
#: when the order ends (`machines.move_order`) and at its cleanup
HOLD_KEY = machines.HOLD_KEY
#: Live states a pause holds in place instead of moving to `paused`
HOLDABLE = ("held", "starting", "finishing", "ready_for_main")
#: Seconds the order spent held in place by pauses so far (the fuse's wall time excludes them)
HELD_S_KEY = "supervisor/{order_id}/held_s"
#: The safety fuse's current limits: {sessions, hours, step_sessions, step_hours, tripped}
FUSE_KEY = "supervisor/{order_id}/fuse"
#: The sender of a client's message to a lead (`messages.sender`)
CLIENT = "client"
#: Commands applied per tick at most (the rest wait for the next)
BATCH = 100


def fuse_key(order_id: str) -> str:
    return FUSE_KEY.format(order_id=order_id)


def raise_fuse(conn: sqlite3.Connection, order_id: str) -> dict[str, Any] | None:
    """`resume` after the safety fuse tripped: each limit rises by its step again"""
    fuse = qs.get(conn, fuse_key(order_id))
    if not fuse or not fuse.get("tripped"):
        return None
    fuse = {**fuse, "tripped": False,
            "sessions": int(fuse["sessions"]) + int(fuse["step_sessions"]),
            "hours": float(fuse["hours"]) + float(fuse["step_hours"])}
    qs.put(conn, fuse_key(order_id), fuse)
    return {"max_sessions": fuse["sessions"], "max_hours": fuse["hours"]}


#: Order states whose wall time the fuse counts
WORKING = ("starting", "running", "finishing")


def working_hours(conn: sqlite3.Connection, order_id: str, now: float) -> float:
    """Wall hours the order spent in `WORKING` states, from its `cluster_state` events, less
    the time it was held in place by a pause"""
    total, state, since = 0.0, None, 0.0
    for r in conn.execute("SELECT ts, payload FROM events WHERE order_id = ? AND type ="
                          " 'cluster_state' ORDER BY id", (order_id,)):
        p = json.loads(r["payload"])
        if "held" in p:
            continue
        if state in WORKING:
            total += float(r["ts"]) - since
        state, since = p.get("to"), float(r["ts"])
    if state in WORKING:
        total += now - since
    h = hold(conn, order_id)
    held = held_seconds(conn, order_id) + (
        now - float(h["at"]) if h and state in WORKING else 0.0)
    return max(0.0, total - held) / 3600.0


def fuse_over(conn: sqlite3.Connection, order_id: str, now: float) -> dict[str, Any] | None:
    """The one fuse check, for the `fuse` stage and for `sessions.spawn` (which refuses a new
    session while it holds, so no stage overshoots the limit): the numbers when the order's
    fuse is tripped or past either limit, else None (also with no fuse recorded yet)"""
    fuse = qs.get(conn, fuse_key(order_id))
    if fuse is None:
        return None
    n = conn.execute("SELECT COUNT(*) FROM sessions WHERE order_id = ?",
                     (order_id,)).fetchone()[0]
    hours = working_hours(conn, order_id, now)
    if not (fuse.get("tripped") or (fuse["sessions"] and n >= fuse["sessions"])
            or (fuse["hours"] and hours >= fuse["hours"])):
        return None
    return {"sessions": n, "max_sessions": fuse["sessions"], "hours": round(hours, 2),
            "max_hours": fuse["hours"]}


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


def _main_pr_view(conn: sqlite3.Connection, cmd: sqlite3.Row,
                  now: float) -> dict[str, Any] | None:
    """`feedback merged` is believed only when GitHub says so: read before the write (counted
    in `ghreads` as the `feedback` trigger)"""
    args = json.loads(cmd["args"])
    if cmd["verb"] != "feedback" or args.get("kind") != "merged" or not cmd["order_id"]:
        return None
    order = conn.execute("SELECT repo, main_pr, state FROM orders WHERE order_id = ?",
                         (cmd["order_id"],)).fetchone()
    if order is None or order["main_pr"] is None:
        return None
    try:
        view = ghcmd.view(order["repo"], int(order["main_pr"]),
                          "number,state,url,mergeCommit,headRefOid")
    except ghcmd.GhError:
        ghreads.note(conn, order["state"], "feedback", False, now)
        raise
    ghreads.note(conn, order["state"], "feedback", True, now)
    return view


def apply_one(conn: sqlite3.Connection, command_id: str, now: float) -> dict[str, Any]:
    """Apply one pending command; a transient failure (GitHub unreachable) leaves it pending"""
    cmd = conn.execute("SELECT * FROM commands WHERE command_id = ?", (command_id,)).fetchone()
    if cmd is None or cmd["state"] != "pending":
        return {"command_id": command_id, "state": cmd["state"] if cmd else None}
    view = _main_pr_view(conn, cmd, now)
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


def hold_key(order_id: str) -> str:
    return HOLD_KEY.format(order_id=order_id)


def hold(conn: sqlite3.Connection, order_id: str) -> dict[str, Any] | None:
    """The pause of an order held in place (a live state with no edge to `paused`), or None"""
    return qs.get(conn, hold_key(order_id))


def is_paused(conn: sqlite3.Connection, order: sqlite3.Row) -> bool:
    return order["state"] == "paused" or hold(conn, order["order_id"]) is not None


def pause_reason(conn: sqlite3.Connection, order: sqlite3.Row) -> str | None:
    if order["state"] == "paused":
        return order["reason"]
    h = hold(conn, order["order_id"])
    return h.get("reason") if h else None


#: The mail that wakes a resumed order's lead and its idle workers with work in progress
RESUMED = "Order resumed; check `cluster status` and continue."
#: Task states whose idle worker had work in progress when the order paused
WORKING_TASK = ("running", "repair")


def _wake(conn: sqlite3.Connection, order_id: str, now: float) -> None:
    """Mail `RESUMED` to the lead and to every idle worker of a running or repair task: the
    supervisor's mail stage resumes an idle session that has mail, so nobody stays stopped
    until some other event wakes it. Sessions stopped mid-turn are resumed by the unpause
    stage; parked ones wait for their answer."""
    qs.tell(conn, order_id, RESUMED, now)
    marks = ",".join("?" * len(WORKING_TASK))
    for s in conn.execute(
            f"SELECT s.session_id FROM sessions s JOIN tasks t ON t.task_id = s.task_id"
            f" WHERE s.order_id = ? AND s.role != 'lead' AND s.state = 'idle'"
            f" AND t.state IN ({marks})", (order_id, *WORKING_TASK)).fetchall():
        qs.tell(conn, order_id, RESUMED, now, to=s["session_id"])


def resume_order(conn: sqlite3.Connection, order: sqlite3.Row, reason: str,
                 now: float) -> sqlite3.Row:
    """Undo a pause inside the caller's write: `paused -> running`, or a hold lifted with the
    order still where it was paused from; open deadlines shift by the paused time (3.8). The
    lead and idle workers with work in progress are woken (`_wake`)"""
    oid = order["order_id"]
    _wake(conn, oid, now)
    qs.put(conn, verification_key(oid), None)
    h = hold(conn, oid)
    if h is not None:
        qs.put(conn, hold_key(oid), None)
        paused_for = max(0.0, now - float(h.get("at") or now))
        if order["state"] in ("starting", "running", "finishing"):
            _add_held(conn, oid, paused_for)
        events.append_for_order(conn, "cluster_state", oid, ts=now, held=False,
                                **{"from": order["state"], "to": order["state"],
                                   "reason": reason})
        questions.shift_deadlines(conn, oid, paused_for)
        return order_row(conn, oid)
    paused_for = max(0.0, now - float(order["paused_at"] or now))
    row = machines.move_order(conn, oid, "paused", "running", reason=reason,
                              sets={"paused_at": None}, now=now)
    questions.shift_deadlines(conn, oid, paused_for)
    return row


def _add_held(conn: sqlite3.Connection, order_id: str, seconds: float) -> None:
    k = HELD_S_KEY.format(order_id=order_id)
    qs.put(conn, k, float(qs.get(conn, k) or 0.0) + seconds)


def held_seconds(conn: sqlite3.Connection, order_id: str) -> float:
    """Time the order was held in place by finished pauses, for the wall-time fuse"""
    return float(qs.get(conn, HELD_S_KEY.format(order_id=order_id)) or 0.0)


def pause_order(conn: sqlite3.Connection, order: sqlite3.Row, reason: str, now: float,
                fields: dict[str, Any] | None = None) -> sqlite3.Row | None:
    """Pause a live order inside the caller's write. `running` moves to `paused`; the live
    states with no edge to `paused` (`held`, `starting`, `finishing`, `ready_for_main`) are
    held in place: `meta` `supervisor/<id>/hold` records the reason and since when, the order
    keeps its state (so `resume`, and a user's merge meanwhile, continue its flow) and the
    supervisor starts and resumes nothing of it until `resume` lifts the hold. Both emit
    `cluster_state` with `reason` (and the caller's `fields`); a hold has `held: true` and
    `from` = `to`. None if the order is already paused or terminal."""
    state, oid = order["state"], order["order_id"]
    if hold(conn, oid) is not None:
        return None
    if state == "running":
        return machines.move_order(conn, oid, "running", "paused", reason=reason,
                                   sets={"paused_at": now}, fields=fields, now=now)
    if state not in HOLDABLE:
        return None
    qs.put(conn, hold_key(oid), {"from": state, "reason": reason, "at": now})
    events.append_for_order(conn, "cluster_state", oid, ts=now, held=True,
                            **{**(fields or {}), "from": state, "to": state, "reason": reason})
    return order_row(conn, oid)


#: Pauses the supervisor lifts by itself (a usage limit's reset, the hook self-test passing,
#: the agy self-test passing)
AUTO_RESUMED = ("usage_limit", "guard_unavailable", "agy_verifying")
VERIFICATION_KEY = "supervisor/{order_id}/verification"
#: Substrings unique to `agy_selftest.check`'s `pending` reasons (no verdict yet, an
#: inconclusive run, a retry due): a holder pause whose `guard_refused` carries one was waiting
#: on a verdict, not reporting a broken gate
_PENDING_REASONS = (
    " has no self-test verdict yet",
    " has no subcluster self-test verdict yet",
    ": the self-test was inconclusive (",
    ": the subcluster self-test was inconclusive (",
    ": the self-test failed (",
    ": the subcluster self-test failed (",
    ": the self-test gave up after inconclusive runs (",
    ": the subcluster self-test gave up after inconclusive runs (",
    " --version timed out after ",  # a slow cold start: asked again, never a failed verdict
)


def verification_key(order_id: str) -> str:
    return VERIFICATION_KEY.format(order_id=order_id)


def was_pending_unverified(conn: sqlite3.Connection, order_id: str) -> bool:
    """Whether `order_id`'s current `agy_unverified` / `agy_subcluster_unverified` pause came
    from a `pending` check"""
    row = conn.execute(
        "SELECT json_extract(payload, '$.detail') FROM events WHERE order_id = ? AND"
        " type = 'guard_refused' AND json_extract(payload, '$.rule')"
        " IN ('agy_unverified', 'agy_subcluster_unverified')"
        " AND id > COALESCE((SELECT MAX(id) FROM events WHERE order_id = ? AND type ="
        " 'cluster_state'), 0) ORDER BY id DESC LIMIT 1",
        (order_id, order_id)).fetchone()
    detail = str(row[0] or "") if row else ""
    return any(s in detail for s in _PENDING_REASONS)


def auto_resumed(conn: sqlite3.Connection, order: sqlite3.Row) -> bool:
    """Whether the supervisor lifts `order`'s current pause by itself: one of `AUTO_RESUMED`,
    or a holder's pending `agy_unverified` / `agy_subcluster_unverified` pause that
    `stage_verification` has not yet turned into `agy_verifying`"""
    reason = pause_reason(conn, order)
    if reason in AUTO_RESUMED:
        return True
    if reason not in ("agy_unverified", "agy_subcluster_unverified"):
        return False
    oid = order["order_id"]
    h = hold(conn, oid)
    since = h.get("at") if h is not None else order["paused_at"]
    if since is not None and qs.get(conn, verification_key(oid)) == since:
        return False
    return was_pending_unverified(conn, oid)


def set_pause_reason(conn: sqlite3.Connection, order: sqlite3.Row, reason: str,
                     now: float) -> None:
    """Inside the caller's write: a paused (or held) order's pause takes `reason`, keeping
    since when it is paused; one `cluster_state` event says so"""
    oid = order["order_id"]
    h = hold(conn, oid)
    if h is not None:
        qs.put(conn, hold_key(oid), {**h, "reason": reason})
    else:
        conn.execute("UPDATE orders SET reason = ?, updated_at = ? WHERE order_id = ? AND"
                     " state = 'paused'", (reason, now, oid))
    events.append_for_order(conn, "cluster_state", oid, ts=now, held=h is not None,
                            **{"from": order["state"], "to": order["state"], "reason": reason})


def pause_for_good(conn: sqlite3.Connection, order: sqlite3.Row, reason: str,
                   now: float) -> bool:
    """Inside the caller's write: pause the order with `reason`, which only the client's
    `resume` lifts. An order already paused for a reason the supervisor lifts by itself
    (`auto_resumed`) takes `reason` instead (one `cluster_state` event says so). False when
    nothing changed (already paused for good, or terminal)"""
    if not is_paused(conn, order):
        return pause_order(conn, order, reason, now) is not None
    if not auto_resumed(conn, order):
        return False
    set_pause_reason(conn, order, reason, now)
    return True


def _refusal_detail(conn: sqlite3.Connection, order_id: str, rule: str) -> str:
    """The vendor's message of the order's last `guard_refused` event for `rule`"""
    row = conn.execute("SELECT json_extract(payload, '$.detail') FROM events WHERE"
                       " order_id = ? AND type = 'guard_refused' AND"
                       " json_extract(payload, '$.rule') = ? ORDER BY id DESC LIMIT 1",
                       (order_id, rule)).fetchone()
    return str(row[0] or "") if row else ""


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
        if is_paused(conn, order):
            # over a pause the supervisor lifts by itself (usage limit, guard outage): it
            # becomes the client's own, which only `resume` lifts and nothing wakes
            pause_for_good(conn, order, "client_pause", now)
            return {"order_id": oid, "state": order["state"], "paused": True}
        if pause_order(conn, order, "client_pause", now) is None:
            _refuse(order, verb)
        row = order_row(conn, oid)
        return {"order_id": oid, "state": row["state"], "paused": True,
                "held": row["state"] != "paused"}
    if verb == "resume":
        final_refusal(conn, oid, order["state"])
        if order["state"] == "starting" and refusals.permanent(pause_reason(conn, order)):
            # held at its start by a refusal no resume clears (recorded before such a
            # refusal failed the order): it fails now, and nothing starts again
            rule = str(pause_reason(conn, order))
            refusals.record_in(conn, oid, rule, _refusal_detail(conn, oid, rule), now)
            rec = refusals.get(conn, oid) or {}
            return {"order_id": oid, "state": "failed", "reason": refusals.REASON,
                    "rule": rule, "detail": rec.get("detail"), "hint": rec.get("hint"),
                    "final": True}
        if not is_paused(conn, order):
            _refuse(order, verb)
        raised = raise_fuse(conn, oid)
        from . import redrive

        redrive.reset_on_resume(conn, oid)  # the client's resume: stuck reviews tried again
        row = resume_order(conn, order, "client_resume", now)
        return {"order_id": oid, "state": row["state"], **({"fuse": raised} if raised else {})}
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
        return _feedback(conn, order, args, view, now, cmd["command_id"])
    raise VerbError("unknown_verb", verb=verb)


#: The lead's mail for review feedback that arrives while a round is in progress
ADDITIONAL_REVIEW = ("Additional review feedback from the client:\n{text}\nFold it into the open"
                     " tasks (`cluster task send`) or a new task, then `cluster complete`"
                     " with `--feedback-handled`.")
#: Characters of the feedback text an event carries (the whole text is in the lead's mail)
EVENT_TEXT = 500


def _mail_client(conn: sqlite3.Connection, order_id: str, body: str, now: float) -> None:
    """The client's message to the order's current lead, the same delivery as `cluster send`"""
    mailbox.client_to_lead(conn, order_id, body, now)


def _feedback_event(conn: sqlite3.Connection, order: sqlite3.Row, command_id: str, text: str,
                    now: float) -> None:
    events.append_for_order(conn, "client_feedback", order["order_id"], ts=now, kind="review",
                            command_id=command_id, state=order["state"],
                            text=text[:EVENT_TEXT], chars=len(text))


def _feedback(conn: sqlite3.Connection, order: sqlite3.Row, args: dict[str, Any],
              view: dict[str, Any] | None, now: float, cmd_id: str) -> dict[str, Any]:
    oid, kind = order["order_id"], args.get("kind")
    text = args.get("text") or ""
    if kind == "review" and order["state"] in MID_ROUND_STATES:
        _mail_client(conn, oid, ADDITIONAL_REVIEW.format(text=text), now)
        _feedback_event(conn, order, cmd_id, text, now)
        return {"order_id": oid, "state": order["state"], "delivered": "mail"}
    if order["state"] not in ("finishing", "ready_for_main") or order["main_pr"] is None:
        _refuse(order, "feedback", kind=kind)
    number = int(order["main_pr"])
    if kind == "review" and hold(conn, oid) is not None:
        raise held_refusal(oid, order["state"])
    if kind == "review":
        _move(conn, order, "running", "feedback_review", now, "feedback")
        _mail_client(conn, oid, f"Review of PR #{number} to {order['default_branch']} "
                     f"asks for changes:\n{text}\nAddress it with tasks, "
                     "then `cluster complete` again with `--feedback-handled`.", now)
        _feedback_event(conn, order, cmd_id, text, now)
        return {"order_id": oid, "state": "running"}
    if kind == "closed":
        _move(conn, order, "cancelled", "feedback_closed", now, "feedback")
        return {"order_id": oid, "state": "cancelled"}
    if kind != "merged":
        raise VerbError("bad_args", detail=f"feedback kind {kind!r}")
    if view is None or view.get("state") != "MERGED":
        raise VerbError("not_merged", order_id=oid, pr=number,
                        github_state=(view or {}).get("state"))
    if not ghcmd.same_repo(order["repo"], view):
        raise VerbError("not_merged", order_id=oid, pr=number, github_state="MERGED",
                        detail=f"its head is not a branch of {order['repo']}")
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

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
