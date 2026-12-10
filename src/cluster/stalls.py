# cluster hook protocol 1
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
with `minutes`, unpaused. An order waiting only on `order` and `ci` is not stalled (another
order's merge, a running CI) unless such a wait is impossible or past its bound (`_held_wrongly`:
CI pending past the order's `ci_timeout_min`; a dependency failed, cancelled or itself stalled),
then named in `held_by`. The order's own lead idle beside such a wait is part of it, not another
wait (`_waits_with`). An order in `ready_for_main` waits on its owner's merge, never a stall:
`owner_waits` lists those with their age. `cluster doctor` (`stalls`, one problem line each),
`cluster inbox` (`stalls`) and `cluster status` (a stalled cluster's `stalled`) read this;
nothing is written.
"""

import json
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


#: Kinds of wait that are someone else's progress: an order waiting only on these is not
#: stalled while each is possible and within its bound (`_held_wrongly`)
OTHERS = ("order", "ci")
#: Dependency order states that can never merge: a wait on one is impossible
DEAD_ORDER = ("failed", "cancelled")


def _waits_with(w: dict[str, Any]) -> bool:
    """A wait that is only the consequence of an `order` or `ci` wait: the order's own lead
    idle. (`waiting_on` lists workers and integrators only for `running`/`repair` tasks, which
    should be working whatever the order waits on, so they are never excused)"""
    return w["kind"] == "idle_session" and w.get("role") == "lead"


def owner_waits(conn: sqlite3.Connection, now: float) -> list[dict[str, Any]]:
    """Orders in `ready_for_main`: their PR to the default branch waits on the owner's merge,
    which is not a stall. `{order_id, project, title, main_pr, url, since, minutes}`, `since`
    when the order entered the state (its latest `cluster_state` event to it; its `updated_at`
    when none), `minutes` unpaused; the oldest first. Opens no transaction"""
    out = []
    for o in conn.execute("SELECT * FROM orders WHERE state = 'ready_for_main' ORDER BY"
                          " created_at, rowid").fetchall():
        since = float(o["updated_at"])
        for r in conn.execute("SELECT ts, payload FROM events WHERE order_id = ? AND type ="
                              " 'cluster_state' ORDER BY id DESC", (o["order_id"],)):
            try:
                to = json.loads(r["payload"]).get("to")
            except (TypeError, ValueError, AttributeError):
                continue
            if to == "ready_for_main":
                since = float(r["ts"])
                break
        url = None
        if o["main_pr"] is not None:
            got = conn.execute("SELECT url FROM prs WHERE order_id = ? AND number = ?",
                               (o["order_id"], o["main_pr"])).fetchone()
            url = got["url"] if got is not None else None
        out.append({"order_id": o["order_id"], "project": o["project"], "title": o["title"],
                    "main_pr": o["main_pr"], "url": url, "since": since,
                    "minutes": _minutes(conn, o["order_id"], since, now)})
    return sorted(out, key=lambda x: x["since"])


def _held_wrongly(conn: sqlite3.Connection, order: sqlite3.Row, waits: list[dict[str, Any]],
                  now: float, after_s: float, seen: set[str]) -> list[str] | None:
    """For an order whose every wait is of a kind in `OTHERS`: None when each is legitimate
    (the order is not stalled, it waits); else why not, one line each. A `ci` wait is over its
    bound once its CI has been pending (unpaused) longer than the order's `ci_timeout_min`; an
    `order` wait is impossible when an order it waits on is failed or cancelled, and stuck when
    that order is itself stalled (`order_stall`). Alongside them, the order's own lead idle
    (`_waits_with`) is not a further wait: a lead has nothing to do until another order merges
    or a CI ends. Any other wait (a worker or integrator of a `running`/`repair` task idle, a
    review, a question) is not judged here: the caller reports the stall as before"""
    if not any(w["kind"] in OTHERS for w in waits):
        return [""]
    if any(w["kind"] not in OTHERS and not _waits_with(w) for w in waits):
        return [""]
    waits = [w for w in waits if w["kind"] in OTHERS]
    why: list[str] = []
    for w in waits:
        if w["kind"] == "ci":
            limit = int(order["ci_timeout_min"] or 0)
            if w.get("minutes") is not None and limit and w["minutes"] > limit:
                why.append(f"CI of PR #{w['pr']} pending {w['minutes']} min, past the order's "
                           f"CI timeout of {limit} min")
            continue
        for on in w.get("on") or []:
            dep = on.get("order_id")
            if not dep:
                continue
            if on.get("state") in DEAD_ORDER:
                why.append(f"it waits on order {dep}, which is {on['state']}")
                continue
            if dep in seen:
                continue
            row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (dep,)).fetchone()
            if row is None:
                why.append(f"it waits on order {dep}, which is gone")
                continue
            stall = order_stall(conn, row, now, after_s, _seen=seen)
            if stall is not None:
                why.append(f"it waits on order {dep}, which is itself stalled "
                           f"({stall['minutes']} min)")
    return why or None


def order_stall(conn: sqlite3.Connection, order: sqlite3.Row, now: float,
                after_s: float, *, _seen: set[str] | None = None) -> dict[str, Any] | None:
    """The order's stall `{order_id, project, title, state, since, minutes, waiting_on,
    detail}`, or None (moving, paused, held in place, not in `STATES`, or waiting only on
    other orders' merges and running CI that are possible and within bounds: `_held_wrongly`;
    then `held_by` (additive) names what made such a wait a stall)"""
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
    seen = {*(_seen or set()), oid}
    held = _held_wrongly(conn, order, waits, now, after_s, seen)
    if held is None:
        return None  # it waits on other orders' merges or running CI: progress elsewhere
    held = [h for h in held if h]
    detail = (f"order {oid} ({order['project']}) has made no progress for {int(quiet // 60)}"
              f" min (paused time excluded); waiting on: "
              + ("; ".join(describe(w) for w in waits) if waits else "nothing recorded")
              + ("" if not held else "; " + "; ".join(held)))
    out = {"order_id": oid, "project": order["project"], "title": order["title"],
           "state": order["state"], "since": since, "minutes": int(quiet // 60),
           "waiting_on": waits, "detail": detail}
    if held:
        out["held_by"] = held
    return out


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

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
