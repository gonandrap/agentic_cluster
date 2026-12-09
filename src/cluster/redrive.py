# cluster hook protocol 1
"""Re-driving sessions that will not act by themselves (design 3.10 "Review re-drive", 3.2)

A session whose turn ended with nothing done waits for a message that nobody sends: a reviewer
spawned just as the account's usage limit hit (its first call refused, the turn over with 0
calls, the row `idle`) kept its PR `assigned` forever, and a resume never woke it (the resume
wakes the lead and the idle workers of `running` and `repair` tasks; a reviewer's task is
`in_queue`). This module decides, by code, when such a session is re-driven, and how.

**Reviews** (`check`, called by the merge queue's review step for an `assigned` PR, which runs
only while the order is `running` or `finishing` and not held in place). The assigned reviewer:

- `spawning` or `working`: acting; never disturbed (one a pause stopped mid-turn is resumed by
  the supervisor's `unpause` stage).
- `parked`: it asked a question; it waits on the answer, not on a re-drive.
- any other, while the order is limited (`adapter.limited`: a hold, or a usage limit before its
  reset): not re-driven (a start would be refused, and a re-drive spent for nothing).
- `idle` (its turn ended, no verdict for this head): re-driven when no mail is on its way to
  it, on the one idle clock of `reopen._idle_s` (unpaused time since the latest of its turn's
  end, the last re-drive and the order's last resume):
  - at once when it has been idle since before the order's last resume (a pause lifted, by the
    usage limit's reset, the guard coming back or the client's `resume`: what was in flight is
    re-driven, the first time promptly);
  - `ERROR_REDRIVE_S` after a turn that ended on an API error (`sessions.turn_error`); a turn
    that ended on the usage limit after the last resume is the limit itself: the queue waits for
    the pause it brings (the `redrive` stage), never re-drives into it, until its reset passes;
    one with no reset time (none, or unparseable) counts as passed, the order not being
    limited, and is re-driven on the plain idle rule below;
  - `reviewer_idle_s` (supervisor `Config`, default 15 minutes) after a turn that ended with
    plain text and no `review` verb (the idle worker's class, 3.11);
  - never while the roster reports its process `busy` or its transcript has a background tool
    call no task notification answered yet (`_still_busy`), until `BUSY_CEILING_S` of its idle
    clock: then it is re-driven anyway.
- `ended` or `lost` without a verdict: re-driven at once (a fresh reviewer).

How: a reviewer that made no API call has no context worth keeping, and one that cannot be
resumed (no Claude id, ended, lost) has none to offer: it is ended and a **fresh** reviewer
spawned for the same head (`respawned`). One that worked and stopped mid-review keeps what it
read: it is **woken** with its assignment by mail, which the `mail` stage delivers by guarded
resume (`woken`); a resume refused or forked leaves it `lost`, and the next check spawns a
fresh one. A fresh reviewer is owed (`owe`) when the old one is detached and counted (`pay`)
only once a new one started: a refused start consumes no re-drive.

Bounded per PR head: `queue/<order_id>/redrive/<pr>` (`meta`) keeps `{sha, n, at, since,
session_id, why, escalated_at}`; a new head starts again at 0. Past `review_redrives`
(supervisor `Config`, default 3) the review is not re-driven again: it is escalated once
(`escalate`: the lead told, one `stalled` event `reason: review_stuck`, listed under `stalled`
in `cluster inbox`), and waits. The client's `resume` of the order starts the count again
(`reset_on_resume`). Each re-drive appends one `review_redrive` event; it is not a review
round (`cluster report`'s `redrives` counts them apart from `review_rounds`).

**Every role** (`session_errors`, the supervisor's `redrive` stage): a session (reviewers
included) whose turn ended on the usage limit after the order's last resume pauses the order
(`adapter.note_start_failure`, reason `usage_limit`, until the reset the transcript gives), as
a refused start does; its resume then wakes it (`commands_apply._wake`; a reviewer: the
queue's `check`). A lead, worker or integrator whose turn ended on any other API error (an
unavailable API) is mailed `CONTINUE` once per such turn, `ERROR_REDRIVE_S` after it, at most
`review_redrives` times per session (`meta` `supervisor/<session_id>/redrive`: `{turn, n, at,
error, told}`); past that the lead is told once (not for a lead's own turns), and one `stalled`
event `reason: turn_error` reaches the client.
"""

import json
import re
import sqlite3
from collections.abc import Collection
from dataclasses import dataclass
from typing import Any

from . import db, events, orderwait, reopen, sessions, transcript
from . import queuestate as qs

#: Re-drives of an assigned review per PR head, and of one session's error turns, by default
REDRIVES = 3
#: Seconds after a turn that ended on an API error before it is re-driven
ERROR_REDRIVE_S = 60.0
#: Seconds a reviewer may sit idle with no verdict before it is re-driven, by default
REVIEWER_IDLE_S = reopen.IDLE_S
#: Seconds of its idle clock an idle reviewer the roster reports `busy`, or one waiting on a
#: background task, is left alone; past it, it is re-driven as any idle reviewer (`_still_busy`)
BUSY_CEILING_S = 3600.0
#: The `stalled` reason of a review past its re-drives, and of a session's error turns
REVIEW_STUCK, TURN_ERROR = "review_stuck", "turn_error"
#: The mail that re-drives a session whose turn ended on an API error
CONTINUE = ("Your last turn ended on an API error ({error}) before you could act. Continue "
            "where you were.")
_RESET_UNIX = re.compile(r"\|(\d{10})\b")


def key(order_id: str, number: int) -> str:
    return qs.key(order_id, f"redrive/{number}")


def record(conn: sqlite3.Connection, order_id: str, number: int,
           head: str | None = None) -> dict[str, Any]:
    """The PR's re-drive record, `{}` when none or (with `head`) for another head"""
    rec = qs.get(conn, key(order_id, number)) or {}
    if head is not None and rec.get("sha") != head:
        return {}
    return dict(rec)


def api_calls(row: sqlite3.Row) -> int:
    """API calls counted for the session so far (0 when none was ever counted)"""
    try:
        return int((json.loads(row["usage"]) if row["usage"] else {}).get("api_calls") or 0)
    except (TypeError, ValueError):
        return 0


def reset_at(text: str) -> float | None:
    """The reset a usage-limit text gives (`|<unix seconds>`), None when it gives none"""
    m = _RESET_UNIX.search(text or "")
    return None if m is None else float(m.group(1))


def limit_passed(text: str, now: float) -> bool:
    """A usage-limit text whose reset (`|<unix seconds>`) is already past"""
    at = reset_at(text)
    return at is not None and at <= now


def _still_busy(s: sqlite3.Row, busy: Collection[str], idle: float) -> str | None:
    """Why an idle reviewer is not woken although its idle clock ran out: the roster reports
    its process `busy`, or its transcript has a background tool call no task notification has
    answered (the CLI wakes it when that call ends: probe B). None when neither holds, or once
    it has been so for `BUSY_CEILING_S` of its idle clock: a hung process is re-driven anyway"""
    if idle >= BUSY_CEILING_S:
        return None
    if s["claude_session_id"] and s["claude_session_id"] in busy:
        return "is busy"
    if transcript.background_pending(s["transcript_path"]):
        return "waits on a background task"
    return None


def _limited(conn: sqlite3.Connection, order_id: str, now: float) -> bool:
    from .adapter import limited

    return limited(conn, order_id, now)


@dataclass(frozen=True)
class Decision:
    """What `check` decided for an assigned review: `act` (the reviewer is acting, or waits
    on an answer: `why` says which), `wait` (not yet: `why`), `wake` (mail it its assignment),
    `fresh` (end it, spawn a new reviewer), `escalate` (past the bound, not told yet) or
    `escalated` (told: wait)"""

    action: str
    why: str = ""
    detail: str = ""
    session_id: str | None = None
    redrives: int = 0


def check(conn: sqlite3.Connection, order: sqlite3.Row, pr: sqlite3.Row, head: str,
          now: float, *, idle_after: float = REVIEWER_IDLE_S,
          bound: int = REDRIVES, busy: Collection[str] = ()) -> Decision:
    """Whether the reviewer assigned to `pr` (at `head`) will act by itself, and if not, how it
    is re-driven (module docstring). `busy`: the Claude session ids the roster reports `busy`
    this tick. Reads only"""
    oid, sid = order["order_id"], pr["reviewer_session_id"]
    s = conn.execute("SELECT * FROM sessions WHERE session_id = ?", (sid,)).fetchone()
    rec = record(conn, oid, int(pr["number"]), head)
    n = int(rec.get("n") or 0)
    if s is not None and s["state"] in ("spawning", "working"):
        return Decision("act", "waiting for the review verdict", session_id=sid, redrives=n)
    if s is not None and s["state"] == "parked":
        return Decision("act", f"waiting for the review verdict (reviewer {sid} asked a "
                        "question)", session_id=sid, redrives=n)
    if _limited(conn, oid, now):
        # nothing starts or resumes now: a re-drive would be refused and still be counted
        return Decision("wait", "waiting for the review verdict (the order is limited)",
                        session_id=sid, redrives=n)
    if s is None:
        why, detail, fresh = "lost", "its session row is gone", True
    elif s["state"] in sessions.TERMINAL:
        why, detail, fresh = s["state"], f"it {s['state']} without a verdict", True
    else:  # idle: its turn ended with no verdict for this head
        turn = float(s["last_turn_at"] or s["created_at"])
        last_resume = orderwait.last_unpaused(conn, oid, now)
        resumed = (last_resume is not None and turn < last_resume
                   and float(rec.get("at") or 0.0) < last_resume)
        err = sessions.turn_error(s["transcript_path"])
        limit_unknown = (err is not None and err[0] == sessions.TURN_USAGE_LIMIT
                         and reset_at(err[1]) is None)
        if (err is not None and err[0] == sessions.TURN_USAGE_LIMIT and not resumed
                and not limit_unknown and not limit_passed(err[1], now)):
            return Decision("wait", f"reviewer {sid} hit the usage limit: the order pauses "
                            "until its reset", session_id=sid, redrives=n)
        idle = reopen._idle_s(conn, order, sid, [turn, float(rec.get("at") or 0.0)], now)
        if idle is None:
            return Decision("wait", "waiting for the review verdict (mail on its way to the "
                            "reviewer)", session_id=sid, redrives=n)
        if resumed:
            why, after = "resumed", 0.0
            detail = "idle since before the order's last resume"
        elif err is not None and limit_unknown:
            # no reset time to wait for, and the order is not limited: the normal idle rule
            why, after = err[0], idle_after
            detail = (f"its turn ended on {err[1][:120]} with no reset time; idle "
                      f"{int(idle // 60)} min")
        elif err is not None:
            why, after, detail = err[0], ERROR_REDRIVE_S, f"its turn ended on {err[1][:120]}"
        else:
            why, after = "idle", idle_after
            detail = f"idle {int(idle // 60)} min with no verdict"
        if idle < after:
            return Decision("wait", "waiting for the review verdict", session_id=sid,
                            redrives=n)
        waiting = _still_busy(s, busy, idle)
        if waiting is not None:
            return Decision("wait", f"waiting for the review verdict (reviewer {sid} "
                            f"{waiting})", session_id=sid, redrives=n)
        fresh = api_calls(s) == 0 or not s["claude_session_id"]
    if n >= bound:
        return Decision("escalated" if rec.get("escalated_at") else "escalate", why, detail,
                        sid, n)
    return Decision("fresh" if fresh else "wake", why, detail, sid, n)


def bump(conn: sqlite3.Connection, order_id: str, pr: sqlite3.Row, head: str, d: Decision,
         action: str, now: float) -> int:
    """Inside the caller's write: one more re-drive of `pr` at `head` (the record and one
    `review_redrive` event); the new count"""
    db.require_write(conn)
    number = int(pr["number"])
    rec = record(conn, order_id, number, head)
    n = int(rec.get("n") or 0) + 1
    qs.put(conn, key(order_id, number),
           {**rec, "sha": head, "n": n, "at": now, "since": rec.get("since") or now,
            "session_id": d.session_id, "why": d.why, "escalated_at": None,
            "total": int(rec.get("total") or 0) + 1})
    events.append_for_order(conn, "review_redrive", order_id, ts=now, task_id=pr["task_id"],
                            pr=number, head_sha=head, session_id=d.session_id, action=action,
                            reason=d.why, detail=d.detail, redrives=n)
    return n


def owe(conn: sqlite3.Connection, order_id: str, pr: sqlite3.Row, head: str,
        d: Decision) -> None:
    """Inside the caller's write: a fresh reviewer is owed for `pr` at `head` (the old one
    detached); `pay` counts it once one started, so a refused start consumes no re-drive"""
    db.require_write(conn)
    number = int(pr["number"])
    rec = record(conn, order_id, number, head)
    qs.put(conn, key(order_id, number),
           {**rec, "sha": head, "owed": {"session_id": d.session_id, "why": d.why,
                                         "detail": d.detail}})


def pay(conn: sqlite3.Connection, order_id: str, pr: sqlite3.Row, head: str,
        now: float) -> tuple[str | None, str, int] | None:
    """Inside the caller's write, a reviewer having started: the owed replacement (`owe`)
    counted (`bump`, action `respawned`); (the replaced session id, why, the new count), None
    when none was owed"""
    rec = record(conn, order_id, int(pr["number"]), head)
    owed = rec.get("owed")
    if not isinstance(owed, dict):
        return None
    d = Decision("fresh", str(owed.get("why") or ""), str(owed.get("detail") or ""),
                 owed.get("session_id"))
    n = bump(conn, order_id, pr, head, d, "respawned", now)
    qs.put(conn, key(order_id, int(pr["number"])),
           {**record(conn, order_id, int(pr["number"]), head), "owed": None})
    return d.session_id, d.why, n


def wake_text(number: int, head: str, d: Decision) -> str:
    return (f"Your review of PR #{number} at {head} has no verdict yet ({d.detail}). Finish "
            f"it now: re-read what you need, then give your verdict with `cluster review "
            f"{number} --pass` or `--fail`, with `--notes`, and end your turn.")


def escalate(conn: sqlite3.Connection, order_id: str, pr: sqlite3.Row, head: str,
             d: Decision, now: float) -> bool:
    """Once per PR head past the bound: the record marked, the lead told, one `stalled` event
    (`reason: review_stuck`). False when it was told already (or the review moved on)"""
    number = int(pr["number"])
    with db.write(conn):
        rec = record(conn, order_id, number, head)
        cur = conn.execute("SELECT review_state, reviewer_session_id FROM prs WHERE"
                           " order_id = ? AND number = ?", (order_id, number)).fetchone()
        if (rec.get("escalated_at") or cur is None or cur["review_state"] != "assigned"
                or cur["reviewer_session_id"] != pr["reviewer_session_id"]):
            return False
        since = float(rec.get("since") or now)
        minutes = int(orderwait.unpaused(conn, order_id, since, now) // 60)
        qs.put(conn, key(order_id, number), {**rec, "sha": head, "escalated_at": now,
                                              "minutes": minutes})
        qs.tell(conn, order_id,
                f"PR #{number} (task {pr['task_id']}) has had no review verdict at "
                f"{qs.short(head)} after {d.redrives} re-drives (reviewer {d.session_id}: "
                f"{d.detail}). The queue holds it and the client was told. Cancel the task if "
                f"it is not needed; a new push gets a fresh review; the client's `cluster "
                f"resume` after a `cluster pause` tries the review again.", now)
        events.append_for_order(conn, "stalled", order_id, ts=now, session_id=d.session_id,
                                minutes=minutes, reason=REVIEW_STUCK, role="reviewer",
                                task_id=pr["task_id"], pr=number, head_sha=head,
                                redrives=d.redrives, why=d.why)
    return True


def forget(conn: sqlite3.Connection, order_id: str, number: int) -> None:
    """Inside the caller's write: the PR's record goes (its review reset, repaired, merged)"""
    qs.put(conn, key(order_id, number), None)


def reset_on_resume(conn: sqlite3.Connection, order_id: str) -> list[int]:
    """Inside the client's `resume`: every review of the order starts its re-drive count again
    (the record's `total` stays), and so does every session's count of error turns; the PRs
    whose count was reset"""
    db.require_write(conn)
    prefix = qs.key(order_id, "redrive/")
    out = []
    for (k,) in conn.execute("SELECT key FROM meta WHERE substr(key, 1, ?) = ?",
                             (len(prefix), prefix)).fetchall():
        rec = qs.get(conn, k) or {}
        if rec.get("n"):
            qs.put(conn, k, {**rec, "n": 0, "escalated_at": None})
            out.append(int(k.rsplit("/", 1)[-1]))
    for (sid,) in conn.execute("SELECT session_id FROM sessions WHERE order_id = ?",
                               (order_id,)).fetchall():
        if qs.get(conn, session_key(sid)) is not None:
            qs.put(conn, session_key(sid), None)
    return out


def stalls(conn: sqlite3.Connection, *, project: str | None = None,
           order_id: str | None = None, states: tuple[str, ...] = ("running", "finishing"),
           ) -> list[dict[str, Any]]:
    """Reviews escalated (`escalate`) and still assigned at that head, for the inbox's
    `stalled`: `{session_id, order_id, project, role: reviewer, task_id, pr, head_sha,
    stalled_at, reason: review_stuck, redrives, minutes}`; then sessions told past their error
    re-drives (`reason: turn_error`) still idle on that turn. Opens no transaction"""
    marks = ", ".join("?" for _ in states)
    where, args = "", [*states]
    if project is not None:
        where += " AND o.project = ?"
        args.append(project)
    if order_id is not None:
        where += " AND o.order_id = ?"
        args.append(order_id)
    out = []
    for p in conn.execute(
            f"SELECT p.*, o.project FROM prs p JOIN orders o ON o.order_id = p.order_id WHERE"
            f" o.state IN ({marks}) AND p.state = 'open' AND p.review_state = 'assigned'"
            f"{where} ORDER BY p.number", args).fetchall():
        rec = record(conn, p["order_id"], p["number"])
        given = (qs.get(conn, qs.key(p["order_id"], f"review/{p['number']}")) or {}).get("sha")
        if not rec.get("escalated_at") or rec.get("sha") != given:
            continue
        out.append({"session_id": p["reviewer_session_id"], "order_id": p["order_id"],
                    "project": p["project"], "role": "reviewer", "task_id": p["task_id"],
                    "pr": p["number"], "head_sha": rec.get("sha"),
                    "stalled_at": rec["escalated_at"], "reason": REVIEW_STUCK,
                    "redrives": rec.get("n"), "minutes": rec.get("minutes")})
    for s in conn.execute(
            f"SELECT s.*, o.project FROM sessions s JOIN orders o ON o.order_id = s.order_id"
            f" WHERE o.state IN ({marks}) AND s.state = 'idle'{where} AND EXISTS (SELECT 1"
            f" FROM meta m WHERE m.key = 'supervisor/' || s.session_id || '/redrive')"
            f" ORDER BY s.created_at", args).fetchall():
        rec = qs.get(conn, session_key(s["session_id"])) or {}
        if not rec.get("told") or rec.get("turn") != s["last_turn_at"]:
            continue
        out.append({"session_id": s["session_id"], "order_id": s["order_id"],
                    "project": s["project"], "role": s["role"], "task_id": s["task_id"],
                    "stalled_at": rec["told"], "reason": TURN_ERROR,
                    "redrives": rec.get("n"), "error": rec.get("error")})
    return out


# -- other roles: a turn that ended on an error


def session_key(session_id: str) -> str:
    return f"supervisor/{session_id}/redrive"


def turn_limit(conn: sqlite3.Connection, s: sqlite3.Row, now: float) -> str | None:
    """The usage-limit text when the session's last turn ended on the usage limit after the
    order's last resume (a limit hit now, not one a resume already waited out), its reset not
    past; else None"""
    if s["last_turn_at"] is None:
        return None
    err = sessions.turn_error(s["transcript_path"])
    if err is None or err[0] != sessions.TURN_USAGE_LIMIT or limit_passed(err[1], now):
        return None
    last_resume = orderwait.last_unpaused(conn, s["order_id"], now)
    if last_resume is not None and float(s["last_turn_at"]) < last_resume:
        return None
    return err[1]


def session_errors(conn: sqlite3.Connection, now: float, *, bound: int = REDRIVES,
                   states: tuple[str, ...] = ("running", "finishing"),
                   checked: dict[str, Any] | None = None) -> dict[str, Any]:
    """The `redrive` stage: idle leads, workers and integrators of orders in `states` whose
    last turn ended on an error (module docstring). `checked` (the caller's memory between
    ticks, session id -> the turn end it read) keeps a transcript from being read twice for
    one turn. Returns what it did per session"""
    from .adapter import note_start_failure

    seen = checked if checked is not None else {}
    marks = ", ".join("?" for _ in states)
    out: dict[str, Any] = {}
    for s in conn.execute(
            f"SELECT s.* FROM sessions s JOIN orders o ON o.order_id = s.order_id WHERE"
            f" o.state IN ({marks}) AND s.state = 'idle' AND s.role IN ('lead', 'worker',"
            f" 'integrator', 'reviewer') AND s.last_turn_at IS NOT NULL"
            f" AND s.claude_session_id IS NOT NULL"
            f" ORDER BY s.created_at", states).fetchall():
        sid, oid, turn = s["session_id"], s["order_id"], float(s["last_turn_at"])
        if seen.get(sid) == turn or reopen.resting(conn, s):
            continue
        order = conn.execute("SELECT * FROM orders WHERE order_id = ?", (oid,)).fetchone()
        if _limited(conn, oid, now) or order["state"] == "paused":
            continue  # nothing is decided while the order waits; read again after
        err = sessions.turn_error(s["transcript_path"])
        if err is None:
            seen[sid] = turn
            continue
        if err[0] == sessions.TURN_USAGE_LIMIT:
            seen[sid] = turn
            text = turn_limit(conn, s, now)
            if text is not None:
                held = note_start_failure(conn, oid, "usage_limit", text, now)
                out[sid] = {"limit": "usage_limit", "until": held and held["until"]}
            continue
        if s["role"] == "reviewer":
            seen[sid] = turn
            continue  # any other error: the queue's review step re-drives it (`check`)
        if s["task_id"]:
            t = conn.execute("SELECT state FROM tasks WHERE task_id = ?",
                             (s["task_id"],)).fetchone()
            if t is None or t["state"] not in ("running", "repair"):
                seen[sid] = turn
                continue  # delivered or ended: nothing is expected of it
        rec = qs.get(conn, session_key(sid)) or {}
        if rec.get("turn") == turn:
            seen[sid] = turn
            continue  # this error turn was handled
        idle = reopen._idle_s(conn, order, sid, [turn], now)
        if idle is None or idle < ERROR_REDRIVE_S:
            continue  # mail on its way, or not yet: read again next tick
        seen[sid] = turn
        out[sid] = _error_redrive(conn, s, rec, err[1], bound, now)
    return out


def _error_redrive(conn: sqlite3.Connection, s: sqlite3.Row, rec: dict[str, Any], error: str,
                   bound: int, now: float) -> dict[str, Any]:
    sid, oid, turn = s["session_id"], s["order_id"], float(s["last_turn_at"])
    n = int(rec.get("n") or 0)
    with db.write(conn):
        cur = conn.execute("SELECT state, last_turn_at FROM sessions WHERE session_id = ?",
                           (sid,)).fetchone()
        if cur is None or cur["state"] != "idle" or cur["last_turn_at"] != s["last_turn_at"]:
            return {"moved": True}
        if n >= bound:
            qs.put(conn, session_key(sid), {**rec, "turn": turn, "n": n, "told": now,
                                            "error": error})
            who = f"task {s['task_id']}'s {s['role']} {sid}" if s["task_id"] else f"lead {sid}"
            if s["role"] != "lead":
                qs.tell(conn, oid, f"The {who[0].lower()}{who[1:]} ended {n + 1} turns on an "
                        f"API error ({error}) and is not re-driven again. Send it what to do "
                        f"(`cluster task send {s['task_id']} '...'`) or cancel the task.", now)
            events.append_for_order(conn, "stalled", oid, ts=now, session_id=sid, minutes=0,
                                    reason=TURN_ERROR, role=s["role"], task_id=s["task_id"],
                                    redrives=n, error=error)
            return {"told": n}
        qs.put(conn, session_key(sid), {**rec, "turn": turn, "n": n + 1, "at": now,
                                        "error": error, "told": None})
        qs.tell(conn, oid, CONTINUE.format(error=error), now, to=sid)
    return {"mailed": n + 1}

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
