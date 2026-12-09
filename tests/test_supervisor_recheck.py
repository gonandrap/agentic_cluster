"""The supervisor re-check (after PR 17): the hook fails closed mid-life and the self-test runs
again, `stop-all` sticks with the loop running, a lost lead keeps its questions through a
delayed replacement, `feedback review` on a held order, the fuse checked at spawn, and the
reviewer cap across supervisor restarts"""

import os
from dataclasses import replace
from pathlib import Path

import pytest
from supfix import ORDER, make

from cluster import adapter, db, machines, roster
from cluster import commands_apply as ca
from cluster import supervisor as sv
from cluster.adapter import Runtime

LIVE = ("spawning", "working", "idle", "parked")


@pytest.fixture
def w(conn, cli, fake_claude, fake_gh, tmp_path):
    return make(conn, cli, fake_claude, fake_gh, tmp_path)


def _setup(w, *extra):
    w.push(ORDER, *extra)
    w.tick()
    lead = w.lead()["session_id"]
    code, t = w.as_(lead, "task", "new", "--title", "First", "--brief", "Write a.txt")
    assert code == 0, t
    w.end_turn(lead)
    w.tick()
    return lead, t["task_id"]


def _lose(w, sid):
    with db.write(w.conn):
        machines.move_session(w.conn, sid, w.session(sid)["state"], "lost",
                              fields={"reason": "gone"})


def _question(w, qid):
    return w.conn.execute("SELECT * FROM questions WHERE question_id = ?", (qid,)).fetchone()


# -- 1. the hook fails closed mid-life; the self-test runs again


def _wrapper(path: Path) -> str:
    """A `cluster` at a path the test can remove: execs the real one"""
    real = adapter.resolve_cluster_bin(None)
    path.write_text(f"#!/bin/sh\nexec '{real}' \"$@\"\n")
    path.chmod(0o755)
    return str(path)


def test_a_hook_binary_removed_mid_life_blocks_tools_pauses_orders_then_resumes(w, tmp_path):
    exe = _wrapper(tmp_path / "bin-cluster")
    w.sup = sv.Supervisor(replace(w.sup.config, rt=Runtime(cluster_bin=exe),
                                  selftest_every_s=300.0))
    lead, tid = _setup(w)
    worker = w.worker(tid)
    assert not w.claude.bash(worker["short_id"], "true").blocked
    os.unlink(exe)  # a reinstall, a venv rebuild
    # the session's own PreToolUse hook now fails closed: exit 2, not 127
    call = w.claude.bash(worker["short_id"], "git push origin HEAD:refs/heads/trunk")
    assert call.blocked and "could not run or decide (exit 127)" in call.reason
    w.tick()  # the self-test is not due yet
    assert w.order()["state"] == "running"
    r = w.tick(advance=301)
    assert r.stages["selftest"]["paused"] == [ORDER]
    assert (w.order()["state"], w.order()["reason"]) == ("paused", "guard_unavailable")
    [ev] = w.events("guard_unavailable")
    assert ev["cluster_bin"] == exe and ev["exit"] == 2
    w.tick()  # still failing: re-run every tick, stays paused, no second event
    assert w.order()["state"] == "paused" and len(w.events("guard_unavailable")) == 1
    assert all(s["stopped_at"] for s in w.sessions_of("worker", tid) if s["state"] in LIVE)
    _wrapper(tmp_path / "bin-cluster")  # back
    r = w.tick()
    assert r.stages["selftest"] == {"passed": True, "resumed": [ORDER]}
    assert w.order()["state"] == "running"
    assert _resumed_mail(w)  # the automatic resume wakes the lead too
    w.tick()
    assert all(s["stopped_at"] is None for s in w.sessions_of("worker", tid)
               if s["state"] in LIVE)


def _resumed_mail(w):
    return w.conn.execute("SELECT * FROM messages WHERE order_id = ? AND body = ? ORDER BY id",
                          (ORDER, ca.RESUMED)).fetchall()


def test_resume_wakes_the_idle_lead_and_idle_workers_with_work_in_progress(w):
    """Seen on the first real run: after `cluster resume` the lead stayed stopped until some
    other event woke it"""
    lead, tid = _setup(w)
    worker = w.worker(tid)["session_id"]
    w.end_turn(worker)
    w.tick()
    assert (w.session(lead)["state"], w.session(worker)["state"]) == ("idle", "idle")
    w.client("pause", ORDER)
    w.tick()
    assert _resumed_mail(w) == []
    w.client("resume", ORDER)
    w.tick()
    w.tick()
    mail = _resumed_mail(w)
    assert {m["to_session_id"] for m in mail} == {None, worker}
    assert all(m["delivered_at"] and m["via"] == "resume" for m in mail), [dict(m) for m in mail]


def test_a_guard_unavailable_pause_does_not_lift_another_pause(w, tmp_path):
    exe = _wrapper(tmp_path / "bin-cluster")
    w.sup = sv.Supervisor(replace(w.sup.config, rt=Runtime(cluster_bin=exe)))
    _setup(w)
    w.client("pause", ORDER)
    w.tick()
    os.unlink(exe)
    w.tick(advance=400)
    assert w.order()["reason"] == "client_pause" and not w.events("guard_unavailable")
    _wrapper(tmp_path / "bin-cluster")
    w.tick()
    assert (w.order()["state"], w.order()["reason"]) == ("paused", "client_pause")


# -- 2. stop-all sticks


def _all_stopped(w):
    rows = [s for s in w.conn.execute("SELECT * FROM sessions WHERE order_id = ?", (ORDER,))
            if s["state"] in LIVE]
    shorts = {s["short_id"] for s in rows}
    alive = [r for r in roster.list_all() if r.short_id in shorts and r.alive]
    return rows and all(s["stopped_at"] for s in rows) and not alive


@pytest.mark.parametrize("scope", ["order", "all"])
def test_stop_all_with_the_loop_running_stays_stopped_until_resume(w, cli, scope):
    lead, tid = _setup(w)
    worker = w.worker(tid)["session_id"]
    code, out = cli("supervisor", "stop-all", *(["--order", ORDER] if scope == "order" else []))
    assert code == 0, out
    assert out["paused"] == [ORDER] and set(out["stopped"]) == {lead, worker}
    for _ in range(5):
        w.tick(errors_ok=True)
        assert _all_stopped(w)
        assert (w.order()["state"], w.order()["reason"]) == ("paused", "client_stop")
    assert w.session(worker)["stopped_at"] is not None
    w.client("resume", ORDER)
    w.tick()
    assert w.order()["state"] == "running"
    assert w.session(worker)["stopped_at"] is None  # resumed by the loop


def test_stop_all_holds_an_order_with_no_edge_to_paused(w, cli):
    lead, tid = _setup(w)
    with db.write(w.conn):
        machines.move_order(w.conn, ORDER, "running", "finishing", reason="test", now=w.now)
    code, out = cli("supervisor", "stop-all")
    assert code == 0, out
    for _ in range(5):
        w.tick(errors_ok=True)
        assert _all_stopped(w)
    assert w.order()["state"] == "finishing"
    assert (ca.hold(w.conn, ORDER) or {}).get("reason") == "client_stop"


def test_stop_all_takes_over_a_pause_the_supervisor_would_lift(w, cli):
    _setup(w)
    adapter.note_start_failure(w.conn, ORDER, "usage_limit", f"resets |{int(w.now + 600)}",
                               w.now)
    code, out = cli("supervisor", "stop-all", "--order", ORDER)
    assert code == 0 and out["paused"] == [ORDER], out
    w.tick(advance=2000)  # past the limit's reset: a usage-limit pause would lift here
    assert (w.order()["state"], w.order()["reason"]) == ("paused", "client_stop")
    assert _all_stopped(w)


# -- 3. a lost lead keeps its questions through a delayed replacement


@pytest.mark.parametrize("how", ["usage_limit", "client_pause"])
def test_a_lost_leads_question_survives_a_delayed_replacement(w, how):
    lead, tid = _setup(w)
    code, q = w.as_(lead, "ask", "Which licence?")
    assert code == 0, q
    w.end_turn(lead)
    if how == "usage_limit":
        adapter.note_start_failure(w.conn, ORDER, "usage_limit",
                                   f"resets |{int(w.now + 7200)}", w.now)
    else:
        w.client("pause", ORDER)
        w.tick()
    _lose(w, lead)
    for _ in range(3):
        w.tick(errors_ok=True)
    row = _question(w, q["question_id"])
    assert (row["state"], row["asker_session_id"]) == ("open", lead), dict(row)
    # the delay ends: the replacement takes the question over
    if how == "usage_limit":
        w.tick(advance=7300)
    else:
        w.client("resume", ORDER)
        w.tick()
    w.tick()
    new = w.lead()["session_id"]
    assert new != lead
    row = _question(w, q["question_id"])
    assert (row["state"], row["asker_session_id"]) == ("open", new)


def test_a_lost_leads_question_goes_when_the_lead_is_given_up(w):
    lead, tid = _setup(w)
    code, q = w.as_(lead, "ask", "Which licence?")
    assert code == 0, q
    w.end_turn(lead)
    with db.write(w.conn):  # the replacements are used up
        w.conn.execute("UPDATE orders SET lead_respawns = ? WHERE order_id = ?",
                       (w.sup.config.lead_replacements, ORDER))
    _lose(w, lead)
    w.tick(errors_ok=True)
    w.tick(errors_ok=True)
    assert (w.order()["state"], w.order()["reason"]) == ("failed", "lead_lost")
    assert _question(w, q["question_id"])["state"] == "withdrawn"
    [ev] = [e for e in w.events("question_withdrawn") if e["question_id"] == q["question_id"]]
    assert ev["reason"] == "lead_lost"


# -- 4. feedback review on a held order


def _finishing_held(w):
    _setup(w)
    with db.write(w.conn):
        machines.move_order(w.conn, ORDER, "running", "finishing", sets={"main_pr": 99})
    w.client("pause", ORDER)
    w.tick()
    assert ca.hold(w.conn, ORDER) is not None


def test_feedback_review_on_a_held_order_is_refused_naming_resume(w, cli):
    _finishing_held(w)
    code, out = cli("feedback", ORDER, "--kind", "review", "--text", "Rename it.",
                    "--command-id", "c-fb")
    assert code != 0 and out["error"] == "order_paused", out
    assert f"cluster resume {ORDER}" in out["detail"]
    assert w.order()["state"] == "finishing"
    # resumed, the same feedback goes through
    w.client("resume", ORDER)
    w.tick()
    w.client("feedback", ORDER, "--kind", "review", "--text", "Rename it.")
    w.tick()
    assert w.order()["state"] == "running" and ca.hold(w.conn, ORDER) is None


def test_feedback_review_recorded_before_a_hold_fails_when_applied(w):
    _setup(w)
    with db.write(w.conn):
        machines.move_order(w.conn, ORDER, "running", "finishing", sets={"main_pr": 99})
    w.client("feedback", ORDER, "--kind", "review", "--text", "Rename it.")
    with db.write(w.conn):  # a hold lands before the loop applies it (a usage limit, say)
        ca.pause_order(w.conn, w.order(), "usage_limit", w.now)
    w.tick()
    cmd = w.conn.execute("SELECT state, error FROM commands WHERE verb = 'feedback'").fetchone()
    assert (cmd["state"], cmd["error"]) == ("failed", "order_paused")
    assert w.order()["state"] == "finishing" and ca.hold(w.conn, ORDER) is not None


# -- 5. the fuse is checked at spawn


def test_the_fuse_is_exact_within_one_tick(conn, cli, fake_claude, fake_gh, tmp_path):
    w = make(conn, cli, fake_claude, fake_gh, tmp_path, max_sessions_per_order=2)
    w.push(ORDER)
    w.tick()
    lead = w.lead()["session_id"]
    for name in ("a", "b", "c"):
        code, t = w.as_(lead, "task", "new", "--title", f"Task {name}",
                        "--brief", f"Write {name}.txt")
        assert code == 0, t
    w.end_turn(lead)
    w.tick()  # the fuse stage saw one session; the tasks stage may start only one more
    n = w.conn.execute("SELECT COUNT(*) FROM sessions WHERE order_id = ?", (ORDER,)).fetchone()[0]
    assert n == 2
    w.tick()
    assert (w.order()["state"], w.order()["reason"]) == ("paused", "ceiling")
    assert w.conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 2


# -- the reviewer cap holds across supervisor restarts (re-check probe 1)


def test_the_reviewer_cap_holds_across_supervisor_restarts(w):
    lead, tid = _setup(w)
    w.work(tid, {"a.txt": "a\n"})
    for i in range(25):
        w.green_all()
        if i % 3 == 0:
            w.sup = sv.Supervisor(sv.Config(threaded_queue=False, source=w.sup.config.source,
                                            rt=Runtime()))
        w.tick(errors_ok=True)
        for r in w.sessions_of("reviewer", tid):
            if r["state"] in LIVE:
                _lose(w, r["session_id"])
    rows = w.sessions_of("reviewer", tid)
    assert len(rows) == 1 + adapter.RESPAWN_CAP, [dict(r) for r in rows]
    assert not [r for r in rows if r["state"] in LIVE]
    assert (w.task(tid)["state"], w.task(tid)["reason"]) == ("failed", "reviewer_lost")
    told = w.conn.execute("SELECT COUNT(*) FROM messages WHERE body LIKE '%reviewer was lost%'"
                          " OR body LIKE '%its reviewer was lost or could not start%'"
                          ).fetchone()[0]
    assert told == 1
