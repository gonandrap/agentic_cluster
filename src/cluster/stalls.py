"""Stalled orders: live orders with no progress for a while, and what each waits on

An order is **stalled** when it is `running` or `finishing`, not paused (nor held in place by a
pause), and nothing has moved for `stall_minutes` (the client's setting, default 30) of
**unpaused** time (`orderwait.unpaused`: time an order spent paused is nobody's silence).
Progress is the latest of: the order's release, its last event of a kind that records work
(`PROGRESS`: a task or PR moving, a verdict, a question asked or answered, a sync, a merge, a
reopen, a learning, the client's feedback) and the last hook of any of its sessions (a tool
call, a turn's end). Re-drives, stalls, queue errors, waits and pauses are not progress.

Each stall names what it waits on (`waiting_on`, oldest first): `review` (a PR's review
assigned to a reviewer session, its state and since when it is idle, and the re-drives so
far), `idle_session` (a lead, worker or integrator whose turn ended, idle since when), `question`
(open or claimed, its owner, since when), `ci` (an open PR whose CI is pending, since its last
update), `order` (held at `finishing` by another order: `graph.order_wait`). Every `since` comes
with `minutes`, unpaused. `cluster doctor` (`stalls`, one problem line each), `cluster inbox`
(`stalls`) and `cluster status` (a stalled cluster's `stalled`) read this; nothing is written.
"""

import sqlite3
from typing import Any

from . import graph, machines, orderwait
from . import queuestate as qs

#: The order's events that record work done (any other is bookkeeping, not progress)
PROGRESS = ("task_state", "pr_opened", "pr_state", "integrated", "needs_repair", "synced",
            "ready_for_main", "merged", "reviewed", "question", "claimed", "answered",
            "reopen", "learning", "client_feedback", "ci_check_skipped", "edge")
#: Order states a stall is looked for in
STATES = ("running", "finishing")


def threshold_s(loop: dict[str, Any]) -> float:
    """Seconds without progress before an order is a stall: `stall_minutes` of the settings
    the client loop runs with (`whyheld.client_config`)"""
    from .thin_client.config import DEFAULT_STALL_MINUTES

    minutes = (loop.get("config") or {}).get("stall_minutes")
    if isinstance(minutes, int | float) and not isinstance(minutes, bool) and minutes > 0:
        return float(minutes) * 60
    return DEFAULT_STALL_MINUTES * 60


def last_progress(conn: sqlite3.Connection, order: sqlite3.Row) -> float:
    """When the order last moved (module docstring)"""
    oid = order["order_id"]
    marks = ", ".join("?" for _ in PROGRESS)
    ev = conn.execute(f"SELECT ts FROM events WHERE order_id = ? AND type IN ({marks})"
                      " ORDER BY id DESC LIMIT 1", (oid, *PROGRESS)).fetchone()
    hook = conn.execute("SELECT MAX(last_hook_at) FROM sessions WHERE order_id = ?",
                        (oid,)).fetchone()[0]
    marks_ = [float(order["released_at"] or order["created_at"])]
    if ev is not None:
        marks_.append(float(ev["ts"]))
    if hook is not None:
        marks_.append(float(hook))
    return max(marks_)


def _minutes(conn: sqlite3.Connection, oid: str, since: float | None, now: float) -> int | None:
    return None if since is None else int(orderwait.unpaused(conn, oid, float(since), now) // 60)


def waiting_on(conn: sqlite3.Connection, order: sqlite3.Row, now: float) -> list[dict[str, Any]]:
    """What the order waits on (module docstring)"""
    from . import redrive, reopen

    oid = order["order_id"]
    out: list[dict[str, Any]] = []
    for p in conn.execute("SELECT * FROM prs WHERE order_id = ? AND state = 'open' AND"
                          " review_state = 'assigned' ORDER BY number", (oid,)).fetchall():
        s = conn.execute("SELECT * FROM sessions WHERE session_id = ?",
                         (p["reviewer_session_id"],)).fetchone()
        since = None if s is None else (s["last_turn_at"] or s["created_at"])
        given = (qs.get(conn, qs.key(oid, f"review/{p['number']}")) or {}).get("sha")
        rec = redrive.record(conn, oid, p["number"], given) if given else {}
        out.append({"kind": "review", "pr": p["number"], "task_id": p["task_id"],
                    "session_id": p["reviewer_session_id"],
                    "session_state": None if s is None else s["state"], "since": since,
                    "minutes": _minutes(conn, oid, since, now),
                    "redrives": int(rec.get("n") or 0),
                    "escalated": bool(rec.get("escalated_at"))})
    for s in conn.execute("SELECT * FROM sessions WHERE order_id = ? AND state = 'idle' AND"
                          " role IN ('lead', 'worker', 'integrator') ORDER BY created_at",
                          (oid,)).fetchall():
        if reopen.resting(conn, s):
            continue
        if s["task_id"]:
            t = conn.execute("SELECT state FROM tasks WHERE task_id = ?",
                             (s["task_id"],)).fetchone()
            if t is None or t["state"] not in ("running", "repair"):
                continue  # delivered, or ended: nothing is expected of it
        since = s["last_turn_at"] or s["created_at"]
        out.append({"kind": "idle_session", "session_id": s["session_id"], "role": s["role"],
                    "task_id": s["task_id"], "since": since,
                    "minutes": _minutes(conn, oid, since, now)})
    for q in conn.execute("SELECT * FROM questions WHERE order_id = ? AND state IN ('open',"
                          " 'claimed') ORDER BY created_at", (oid,)).fetchall():
        out.append({"kind": "question", "question_id": q["question_id"], "owner": q["owner"],
                    "asker_session_id": q["asker_session_id"], "since": q["created_at"],
                    "minutes": _minutes(conn, oid, q["created_at"], now)})
    for p in conn.execute("SELECT * FROM prs WHERE order_id = ? AND state = 'open' AND"
                          " ci_state = 'pending' ORDER BY number", (oid,)).fetchall():
        out.append({"kind": "ci", "pr": p["number"], "task_id": p["task_id"],
                    "since": p["updated_at"], "minutes": _minutes(conn, oid, p["updated_at"],
                                                                  now)})
    wait = graph.order_wait(conn, order)
    if wait is not None:
        out.append({"kind": "order", "on": wait.get("on"), "since": wait.get("since"),
                    "minutes": _minutes(conn, oid, wait.get("since"), now),
                    "detail": wait.get("detail")})
    out.sort(key=lambda w: (w["since"] is None, w["since"] or 0.0))
    return out


def describe(w: dict[str, Any]) -> str:
    """One `waiting_on` entry in words"""
    m = "" if w.get("minutes") is None else f" for {w['minutes']} min"
    if w["kind"] == "review":
        r = (f", {w['redrives']} re-drives" if w["redrives"] else "") + (
            ", escalated" if w["escalated"] else "")
        return (f"review of PR #{w['pr']} assigned to {w['session_id']}"
                f" ({w['session_state'] or 'gone'}{m}{r})")
    if w["kind"] == "idle_session":
        who = f"task {w['task_id']}'s {w['role']}" if w["task_id"] else "the lead"
        return f"{who} {w['session_id']} idle{m}"
    if w["kind"] == "question":
        return f"question {w['question_id']} ({w['owner']}) unanswered{m}"
    if w["kind"] == "ci":
        return f"CI of PR #{w['pr']} pending{m}"
    return str(w.get("detail") or f"another order{m}")


def order_stall(conn: sqlite3.Connection, order: sqlite3.Row, now: float,
                after_s: float) -> dict[str, Any] | None:
    """The order's stall `{order_id, project, title, state, since, minutes, waiting_on,
    detail}`, or None (moving, paused, held in place, or not in `STATES`)"""
    if order["state"] not in STATES:
        return None
    oid = order["order_id"]
    if qs.get(conn, machines.HOLD_KEY.format(order_id=oid)) is not None:
        return None
    since = last_progress(conn, order)
    quiet = orderwait.unpaused(conn, oid, since, now)
    if quiet < after_s:
        return None
    waits = waiting_on(conn, order, now)
    detail = (f"order {oid} ({order['project']}) has made no progress for {int(quiet // 60)}"
              f" min (paused time excluded); waiting on: "
              + ("; ".join(describe(w) for w in waits) if waits else "nothing recorded"))
    return {"order_id": oid, "project": order["project"], "title": order["title"],
            "state": order["state"], "since": since, "minutes": int(quiet // 60),
            "waiting_on": waits, "detail": detail}


def stalls(conn: sqlite3.Connection, after_s: float, *, project: str | None = None,
           order_id: str | None = None, now: float) -> list[dict[str, Any]]:
    """Every stalled order (`order_stall`), the longest stalled first. Opens no transaction"""
    sql, args = "SELECT * FROM orders WHERE state IN (?, ?)", [*STATES]
    if project is not None:
        sql += " AND project = ?"
        args.append(project)
    if order_id is not None:
        sql += " AND order_id = ?"
        args.append(order_id)
    out = []
    for o in conn.execute(sql + " ORDER BY created_at, rowid", args).fetchall():
        s = order_stall(conn, o, now, after_s)
        if s is not None:
            out.append(s)
    out.sort(key=lambda s: -s["minutes"])
    return out
