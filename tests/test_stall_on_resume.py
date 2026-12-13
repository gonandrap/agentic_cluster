"""Regression tests for false-positive `stalled` events on session resume.

A session that sat `idle` or `parked` for hours (or was stopped across an order pause) and is
resumed back to `working` must start its silence clock from the resume time — not its prior
turn's `last_hook_at` — while still being caught if it genuinely hangs after resume.
"""

import json
import sqlite3
from typing import Any

import pytest
from supfix import ORDER, make
from test_sessions import _stale, idle_lead, made, rec, session_events  # noqa: F401 (fixtures)
from test_supervisor import with_task

from cluster import db, events, roster, sessions, stalls


def _stalled_events(conn: sqlite3.Connection, sid: str) -> list[dict[str, Any]]:
    out = []
    for r in conn.execute("SELECT ts, payload FROM events WHERE type = 'stalled' ORDER BY id"):
        p = json.loads(r["payload"])
        if p.get("session_id") == sid:
            out.append({"ts": float(r["ts"]), **p})
    return out


def _cleared_events(conn: sqlite3.Connection, sid: str) -> list[dict[str, Any]]:
    out = []
    for r in conn.execute("SELECT ts, payload FROM events WHERE type = 'stall_cleared'"
                          " ORDER BY id"):
        p = json.loads(r["payload"])
        if p.get("session_id") == sid:
            out.append({"ts": float(r["ts"]), **p})
    return out


@pytest.fixture
def w(conn, cli, fake_claude, fake_gh, tmp_path):
    return make(conn, cli, fake_claude, fake_gh, tmp_path)


# -- 1. idle for 2+ hours -> resumed to working --------------------------------------------------


def test_idle_session_resumed_is_not_stalled_immediately_but_stalls_if_silent_after_resume(
        conn, idle_lead, fake_claude):  # noqa: F811
    """Production shape: idle 450 min, resumed to working, reconciled 6 ms later -> NOT stalled;
    remains silent past stall_after -> IS stalled with post-resume minutes (not 481)."""
    sid = idle_lead["session_id"]
    t0 = 10_000.0
    with db.write(conn):
        conn.execute("UPDATE sessions SET last_hook_at = ?, last_turn_at = ?, created_at = ?"
                     " WHERE session_id = ?", (t0, t0, t0 - 60, sid))
    resumed_at = t0 + 450 * 60.0  # idle for 7.5 hours

    row = sessions.resume(conn, sid, "Wake up and continue.", now=resumed_at)
    assert row["state"] == "working"
    assert row["last_hook_at"] == t0  # resume does not fabricate hook activity

    episodes: dict[str, float] = {}
    # 6 ms after resume (exact production failure window before first tool hook fires)
    d = rec(conn, sid, roster.read(), now=resumed_at + 0.006, episodes=episodes)
    assert d.action == "keep"
    assert sessions.session_row(conn, sid)["stalled_at"] is None
    assert _stalled_events(conn, sid) == []

    # 29 min silent after resume: still under 30 min threshold
    d = rec(conn, sid, roster.read(), now=resumed_at + 29 * 60, episodes=episodes)
    assert d.action == "keep"
    assert _stalled_events(conn, sid) == []

    # 31 min silent after resume: genuinely stalled, reporting 31 min (not 481)
    d = rec(conn, sid, roster.read(), now=resumed_at + 31 * 60, episodes=episodes)
    assert (d.action, d.reason) == ("stalled", "stalled")
    assert sessions.session_row(conn, sid)["stalled_at"] == resumed_at + 31 * 60
    [ev] = _stalled_events(conn, sid)
    assert ev["reason"] == "stalled" and ev["minutes"] == 31


def _idle_lead(w) -> str:
    """Start the order, run one hook on the lead, and end its turn so it sits cleanly `idle`
    with no unread items."""
    w.push()
    w.until(lambda: w.order()["state"] == "running" and w.sessions_of("lead") != [])
    lead = w.lead()["session_id"]
    w.claude.tool(w.session(lead)["short_id"], "Read", {"file_path": "README.md"})
    w.end_turn(lead)
    w.tick()
    assert w.session(lead)["state"] == "idle"
    return lead


def test_supervisor_mail_resume_after_long_idle_avoids_false_stall_and_catches_real_hang(w):
    """End-to-end supervisor tick: lead idle for 3 hours, resumed via mailbox, immediately
    reconciled next tick -> no stall; hangs for stall_s after resume -> stalled + nudged with
    post-resume minutes."""
    lead = _idle_lead(w)

    # Idle for 3 hours while order runs (advance clock without spurious wakeups)
    w.now += 3 * 3600
    assert w.session(lead)["state"] == "idle"
    assert _stalled_events(w.conn, lead) == []

    # Mail wakes the idle lead -> stage_mail resumes it to `working`
    with db.write(w.conn):
        w.conn.execute("INSERT INTO messages (order_id, to_session_id, sender, body, created_at)"
                       " VALUES (?, ?, 'client', 'Please check status.', ?)",
                       (ORDER, lead, w.now))
    r1 = w.tick(advance=1.0)
    assert lead in r1.stages["mail"]
    assert w.session(lead)["state"] == "working"

    # Immediate next tick (no tool hook yet): must NOT fire a false-positive stall
    w.tick(advance=0.01)
    assert w.session(lead)["stalled_at"] is None
    assert _stalled_events(w.conn, lead) == []

    # Stays silent past stall_s (30 min) after resume -> real stall + nudge with ~31 min
    w.tick(advance=31 * 60)
    assert w.session(lead)["stalled_at"] is not None
    [ev] = _stalled_events(w.conn, lead)
    assert ev["reason"] == "stalled" and 30 <= ev["minutes"] <= 32
    nudges = [r["body"] for r in w.conn.execute(
        "SELECT body FROM messages WHERE to_session_id = ? AND sender = 'supervisor'", (lead,))]
    assert len(nudges) == 1
    assert "31 minutes" in nudges[0] or "30 minutes" in nudges[0]


# -- 2. parked for 2+ hours -> resumed to working ------------------------------------------------


def test_parked_worker_resumed_by_answer_after_hours_is_not_stalled_until_silent_post_resume(w):
    """Worker asks a question, sits parked for 3 hours, gets answered and resumed -> NOT stalled
    on immediate ticks, IS stalled if silent for stall_s after resume."""
    _, tid = with_task(w)
    worker = w.worker(tid)["session_id"]

    # Worker asks a question -> parks, ends its turn
    code, q = w.as_(worker, "ask", "Which format?")
    assert code == 0, q
    qid = q["question_id"]
    w.end_turn(worker)
    w.tick()
    assert w.session(worker)["state"] == "parked"

    # Sits parked for 3 hours (question escalates to client)
    w.tick(advance=3 * 3600)
    assert w.session(worker)["state"] == "parked"
    assert _stalled_events(w.conn, worker) == []

    # Client answers -> stage_answers resumes worker (`parked` -> `working`)
    w.client("answer", qid, "Use JSON.")
    r1 = w.tick(advance=1.0)
    assert qid in r1.stages["answers"]
    assert w.session(worker)["state"] == "working"

    # Immediate next ticks (before any tool hook): NOT stalled
    w.tick(advance=0.01)
    w.tick(advance=10 * 60)
    assert w.session(worker)["stalled_at"] is None
    assert _stalled_events(w.conn, worker) == []

    # Silent for 31 min after resume -> IS stalled with ~31 min (not 211 min)
    w.tick(advance=21 * 60)
    assert w.session(worker)["stalled_at"] is not None
    [ev] = _stalled_events(w.conn, worker)
    assert ev["reason"] == "stalled" and 30 <= ev["minutes"] <= 32


# -- 3. paused order resumed ---------------------------------------------------------------------


def test_paused_order_resumed_unpauses_working_session_without_false_stall(w):
    """Order pauses while worker is working (even with prior stall), stays paused 3 hours,
    resumes -> stage_unpause resumes worker, clears stale stalled_at, no immediate stall;
    hangs for stall_s after unpause -> stalled with post-resume minutes."""
    _, tid = with_task(w)
    worker = w.worker(tid)["session_id"]

    # Worker does a tool call, then goes silent long enough to stall before pause
    w.claude.tool(w.session(worker)["short_id"], "Read", {"file_path": "a.py"})
    w.tick(advance=35 * 60)
    assert w.session(worker)["stalled_at"] is not None
    assert len(_stalled_events(w.conn, worker)) == 1

    # Pause order for 3 hours: stage_hold stops the worker, episode clears
    w.client("pause", ORDER)
    w.tick(advance=1.0)
    assert w.order()["state"] == "paused"
    assert w.session(worker)["stopped_at"] is not None
    w.tick(advance=3 * 3600)

    # Resume order -> stage_unpause resumes worker
    w.client("resume", ORDER)
    r = w.tick(advance=1.0)
    assert r.stages["unpause"].get(worker) == "resumed"
    assert w.session(worker)["stopped_at"] is None
    assert w.session(worker)["stalled_at"] is None

    # Immediate next tick after unpause: must NOT re-stall
    w.tick(advance=0.01)
    assert w.session(worker)["stalled_at"] is None
    assert len(_stalled_events(w.conn, worker)) == 1

    # Silent for 31 min after unpause -> new stall with ~31 min
    w.tick(advance=31 * 60)
    assert w.session(worker)["stalled_at"] is not None
    evs = _stalled_events(w.conn, worker)
    assert len(evs) == 2
    assert evs[-1]["reason"] == "stalled" and 30 <= evs[-1]["minutes"] <= 32


def test_idle_for_hours_then_order_paused_and_resumed_then_session_resumed(w):
    """Session idle 2.5h while running -> order paused 3h -> order resumed -> session resumes
    to working: prior 2.5h unpaused idle time must NOT trigger immediate stall."""
    lead = _idle_lead(w)

    # 2.5h unpaused idle time
    w.now += 150 * 60
    assert w.session(lead)["state"] == "idle"
    assert _stalled_events(w.conn, lead) == []

    # Pause for 3h, then resume order (the `cluster_state` event wakes the idle lead via mail)
    w.client("pause", ORDER)
    w.tick(advance=1.0)
    w.tick(advance=3 * 3600)
    w.client("resume", ORDER)
    r = w.tick(advance=1.0)
    assert lead in r.stages["mail"]
    assert w.session(lead)["state"] == "working"

    # Immediate tick: NOT stalled despite 2.5h prior unpaused idle time
    w.tick(advance=0.01)
    assert w.session(lead)["stalled_at"] is None
    assert _stalled_events(w.conn, lead) == []

    # Silent 31 min after resume -> IS stalled with ~31 min (not 181 min)
    w.tick(advance=31 * 60)
    [ev] = _stalled_events(w.conn, lead)
    assert ev["reason"] == "stalled" and 30 <= ev["minutes"] <= 32


# -- 4. stall clearing, escalation, and invariants unchanged -------------------------------------


def test_stall_clearing_and_escalation_unchanged_after_resume(w):
    """Post-resume real stall: nudges once, surfaces after stall_surface_s with accurate
    minutes, and clears with `stall_cleared` (`why: activity`) when hook activity resumes."""
    lead = _idle_lead(w)

    # Idle 3 hours, then wake via mail
    w.now += 3 * 3600
    with db.write(w.conn):
        w.conn.execute("INSERT INTO messages (order_id, to_session_id, sender, body, created_at)"
                       " VALUES (?, ?, 'client', 'Status?', ?)", (ORDER, lead, w.now))
    r = w.tick(advance=1.0)
    assert lead in r.stages["mail"]
    assert w.session(lead)["state"] == "working"

    # 31 min silent -> flagged stalled and nudged
    w.tick(advance=31 * 60)
    assert w.session(lead)["stalled_at"] is not None
    evs = _stalled_events(w.conn, lead)
    assert len(evs) == 1 and not evs[0].get("surfaced")
    assert 30 <= evs[0]["minutes"] <= 32

    # Another stall_surface_s (30 min) silent -> surfaced for client with ~61 min total
    w.tick(advance=31 * 60)
    evs = _stalled_events(w.conn, lead)
    assert len(evs) == 2 and evs[1].get("surfaced") is True
    assert 60 <= evs[1]["minutes"] <= 64

    # Tool hook fires -> clears stall and emits `stall_cleared`
    hook_ts = w.now + 5.0
    with db.write(w.conn):
        w.conn.execute("UPDATE sessions SET last_hook_at = ? WHERE session_id = ?",
                       (hook_ts, lead))
    w.tick(advance=10.0)
    assert w.session(lead)["stalled_at"] is None
    [cleared] = _cleared_events(w.conn, lead)
    assert (cleared["reason"], cleared["why"], cleared["until"]) == ("stalled", "activity", hook_ts)


def test_resume_preserves_last_hook_at_for_first_hook_and_order_progress(
        conn, idle_lead, fake_claude):  # noqa: F811
    """Resume never fabricates `last_hook_at`:
    1. A never-hooked session keeps `last_hook_at IS NULL` so `check_agent` still fires.
    2. `stalls.last_progress` does not treat supervisor wakes/resumes as order progress."""
    sid = idle_lead["session_id"]
    t0 = 10_000.0
    with db.write(conn):
        conn.execute("UPDATE orders SET created_at = ?, released_at = ? WHERE order_id = 'o-1'",
                     (t0, t0))
        conn.execute("UPDATE sessions SET last_hook_at = NULL, created_at = ?"
                     " WHERE session_id = ?", (t0, sid))

    resumed_at = t0 + 3 * 3600
    sessions.resume(conn, sid, "Continue.", now=resumed_at)
    row = sessions.session_row(conn, sid)
    assert row["last_hook_at"] is None
    assert sessions.last_activity(conn, row) == resumed_at

    # Order progress stays at t0 (not bumped to resumed_at)
    order = conn.execute("SELECT * FROM orders WHERE order_id = 'o-1'").fetchone()
    assert stalls.last_progress(conn, order) == t0


def test_usage_event_does_not_shadow_active_resume_and_idle_ends_wake(
        conn, idle_lead, fake_claude):  # noqa: F811
    """A concurrent `record_usage` session event (`usage` key) after resume must not hide the
    active resume; a real transition back to `idle` must clear it for any subsequent wake."""
    sid = idle_lead["session_id"]
    t0 = 10_000.0
    with db.write(conn):
        conn.execute("UPDATE sessions SET last_hook_at = ?, created_at = ? WHERE session_id = ?",
                     (t0, t0, sid))

    resumed_at = t0 + 3 * 3600
    sessions.resume(conn, sid, "Wake.", now=resumed_at)

    # Simulate a late usage-count event carrying stale state="idle"
    with db.write(conn):
        events.append_for_order(
            conn, "session", "o-1", ts=resumed_at + 1.0, session_id=sid, role="lead",
            task_id=None, state="idle", usage={"input": 100}, api_calls=1)

    row = sessions.session_row(conn, sid)
    assert sessions.last_resumed_at(conn, row) == resumed_at
    assert rec(conn, sid, roster.read(), now=resumed_at + 2.0).action == "keep"

    # A real turn-end transition to `idle` (no `usage` key) closes that wake
    with db.write(conn):
        events.append_for_order(
            conn, "session", "o-1", ts=resumed_at + 10.0, session_id=sid, role="lead",
            task_id=None, state="idle")
    assert sessions.last_resumed_at(conn, row) is None
