"""The supervisor's stages on the fakes (step 9): crash safety, client commands, lost workers
and leads, usage limits, guard tampering, questions, the lock, the loop, slow orders"""

import json
import os
import plistlib
import signal
import subprocess
import sys
import time

import pytest
from supfix import ORDER, make

from cluster import (
    adapter,
    commands_apply,
    db,
    gitcmd,
    layout,
    machines,
    queue,
    refusals,
    sessions,
    waitverb,
)
from cluster import supervisor as sv
from cluster.adapter import Runtime
from cluster.cli import main


@pytest.fixture
def w(conn, cli, fake_claude, fake_gh, tmp_path):
    return make(conn, cli, fake_claude, fake_gh, tmp_path)


def running(w, oid=ORDER):
    w.push(oid)
    w.tick()
    assert w.order(oid)["state"] == "running", w.events("cluster_state", oid)
    return w.lead(oid)["session_id"]


def with_task(w, oid=ORDER, brief="Write a.txt"):
    lead = running(w, oid)
    code, t = w.as_(lead, "task", "new", "--title", "First", "--brief", brief)
    assert code == 0, t
    w.end_turn(lead)
    w.tick()
    tid = t["task_id"]
    assert w.task(tid)["state"] == "running"
    return lead, tid


def vanish(w, sid):
    """The session's process and roster entry go, as a removed or never-restarted one"""
    short = w.session(sid)["short_id"]
    w.claude.tool(short, "Read", {"file_path": "x"})  # mid-turn: reconcile must act on it
    w.claude.configure(removed_resume="fork")  # guard 1's resume then starts a copy: lost
    subprocess.run(["claude", "rm", short], capture_output=True, check=True)


def live(w, oid=ORDER):
    return w.conn.execute("SELECT * FROM sessions WHERE order_id = ? AND state IN"
                          " ('spawning', 'working', 'idle', 'parked')", (oid,)).fetchall()


def prompt_of(w, sid):
    return w.claude.transcript(w.session(sid)["short_id"])[0]["message"]["content"]


def test_the_leads_first_message_says_report_a_check_that_never_comes_and_complete(w):
    text = prompt_of(w, running(w))
    assert "never waited on forever" in text and "cluster complete --summary" in text
    assert "Additional client feedback can arrive as mail during a round" in text
    assert text.index("cluster complete") < text.index("Build the thing")  # before the brief


# -- crash safety


@pytest.mark.parametrize("stage", sv.STAGES)
def test_a_crash_inside_any_stage_leaves_the_others_and_the_next_tick_finishes(
        w, monkeypatch, stage):
    lead = running(w)
    code, t = w.as_(lead, "task", "new", "--title", "First", "--brief", "Write a.txt")
    assert code == 0
    w.end_turn(lead)
    hit = []

    def boom(name):
        if name == stage and not hit:
            hit.append(name)
            raise RuntimeError(f"crash in {name}")

    monkeypatch.setattr(sv, "_checkpoint", boom)
    r = w.tick(errors_ok=True)
    assert list(r.errors) == [stage] and hit == [stage]
    assert set(r.stages) == set(sv.STAGES) - {stage}
    w.tick()
    w.tick()
    assert w.task(t["task_id"])["state"] == "running"
    assert len(w.sessions_of("worker", t["task_id"])) == 1
    assert len(w.sessions_of("lead")) == 1


@pytest.mark.parametrize("point", ["starting:cloned", "starting:lead", "tasks:moved",
                                   "worker:spawn"])
def test_killed_mid_tick_and_restarted_no_duplicate_session(w, monkeypatch, point, fake_claude):
    """The process dies (not an exception a stage catches) at each point; a new supervisor
    finishes the work with one lead and one worker"""
    w.push()

    def die(name):
        if name == point:
            raise KeyboardInterrupt(name)

    if point.startswith("starting"):
        monkeypatch.setattr(sv, "_checkpoint", die)
        with pytest.raises(KeyboardInterrupt):
            w.tick()
        monkeypatch.setattr(sv, "_checkpoint", lambda _n: None)
        w.sup = sv.Supervisor(w.sup.config)
        w.tick()
        assert w.order()["state"] == "running"
        assert len(w.sessions_of("lead")) == 1
        assert len([r for r in fake_claude.rows() if "lead" in r["name"]]) == 1
        return
    w.tick()
    lead = w.lead()["session_id"]
    code, t = w.as_(lead, "task", "new", "--title", "First", "--brief", "Write a.txt")
    assert code == 0
    monkeypatch.setattr(sv, "_checkpoint", die)
    with pytest.raises(KeyboardInterrupt):
        w.tick()
    monkeypatch.setattr(sv, "_checkpoint", lambda _n: None)
    w.sup = sv.Supervisor(w.sup.config)
    w.tick()
    w.tick()
    tid = t["task_id"]
    assert w.task(tid)["state"] == "running"
    assert len(w.sessions_of("worker", tid)) == 1
    assert len([r for r in fake_claude.rows() if tid in r["name"]]) == 1


# -- client commands


def test_pause_stops_sessions_and_resume_restarts_them_and_shifts_deadlines(w):
    lead, tid = with_task(w)
    worker = w.worker(tid)["session_id"]
    with db.write(w.conn):
        w.conn.execute("INSERT INTO questions (question_id, order_id, asker_session_id, owner,"
                       " level, text, state, deadline, created_at) VALUES ('q-1', ?, ?, ?, 1,"
                       " 'why?', 'open', ?, 1)", (ORDER, worker, lead, w.now + 300))
    w.client("pause", ORDER)
    w.tick()
    assert w.order()["state"] == "paused" and w.order()["paused_at"] is not None
    assert all(s["stopped_at"] is not None for s in live(w))
    assert all("pid" not in w.claude.row(s["short_id"]) for s in live(w))
    deadline = w.conn.execute("SELECT deadline FROM questions").fetchone()[0]
    w.client("resume", ORDER)
    w.tick(advance=100)
    assert w.order()["state"] == "running" and w.order()["paused_at"] is None
    shifted = w.conn.execute("SELECT deadline FROM questions").fetchone()[0]
    assert shifted >= deadline + 100
    # the worker was mid-turn when paused: it continues
    assert w.session(worker)["stopped_at"] is None
    assert "pid" in w.claude.row(w.session(worker)["short_id"])
    assert sv.UNPAUSED in json.dumps(w.claude.transcript(w.session(worker)["short_id"]))


@pytest.mark.parametrize("state", ["starting", "running", "paused", "finishing",
                                   "ready_for_main"])
def test_cancel_at_each_state_cancels_and_cleans(w, state):
    if state == "starting":
        w.push()
        assert w.order()["state"] == "starting"
    else:
        with_task(w)
        if state != "running":
            with db.write(w.conn):
                if state == "paused":
                    machines.move_order(w.conn, ORDER, "running", "paused", sets={
                        "paused_at": w.now})
                else:
                    machines.move_order(w.conn, ORDER, "running", "finishing")
                    w.conn.execute("UPDATE tasks SET state = 'cancelled'")
                    if state == "ready_for_main":
                        machines.move_order(w.conn, ORDER, "finishing", "ready_for_main")
    w.client("cancel", ORDER)
    w.tick()
    w.tick()
    o = w.order()
    assert o["state"] == "cancelled" and o["cleaned_at"] is not None
    assert live(w) == []
    assert not layout.cluster_dir(o["cluster_id"]).exists()
    assert w.claude.rows() == []


def test_a_command_no_longer_valid_when_applied_fails_with_command_failed(w):
    running(w)
    w.client("pause", ORDER)
    with db.write(w.conn):  # the order moved between record and apply
        machines.move_order(w.conn, ORDER, "running", "cancelled")
    w.tick()
    cmd = w.conn.execute("SELECT * FROM commands WHERE verb = 'pause'").fetchone()
    assert cmd["state"] == "failed" and cmd["error"] == "invalid_state"
    assert w.events("command_failed")[-1]["verb"] == "pause"


def test_feedback_review_sends_the_order_back_to_its_lead(w):
    lead = running(w)
    w.end_turn(lead)
    with db.write(w.conn):
        machines.move_order(w.conn, ORDER, "running", "finishing", sets={"main_pr": 99})
    w.client("feedback", ORDER, "--kind", "review", "--text", "Rename the flag.")
    w.sup.config.threaded_queue = False
    w.sup.tick(w.conn, w.now + 1)
    assert w.order()["state"] == "running"
    body = w.conn.execute("SELECT body, delivered_at FROM messages WHERE sender = 'client'"
                          ).fetchone()
    assert "Rename the flag." in body["body"]
    assert "Rename the flag." in json.dumps(w.claude.transcript(w.session(lead)["short_id"]))


def test_review_feedback_during_a_round_is_mailed_to_the_lead_and_keeps_the_state(w):
    lead = running(w)
    w.end_turn(lead)
    with db.write(w.conn):
        w.conn.execute("UPDATE orders SET main_pr = 99 WHERE order_id = ?", (ORDER,))
    for _ in range(2):  # the same command id twice: one command, one mail
        code, out = w.cli("feedback", ORDER, "--kind", "review", "--text", "Add a test for 0.",
                          "--command-id", "c-more")
        assert code == 0, out
    w.sup.config.threaded_queue = False
    w.sup.tick(w.conn, w.now + 1)
    assert w.order()["state"] == "running"
    assert [e for e in w.events("cluster_state") if e.get("reason") == "feedback_review"] == []
    cmd = w.conn.execute("SELECT state, result FROM commands WHERE command_id = 'c-more'"
                         ).fetchone()
    assert cmd["state"] == "applied"
    assert json.loads(cmd["result"]) == {"order_id": ORDER, "state": "running",
                                         "delivered": "mail"}
    mail = w.conn.execute("SELECT body, delivered_at FROM messages WHERE sender = 'client'"
                          ).fetchall()
    assert len(mail) == 1 and mail[0]["delivered_at"] is not None
    assert mail[0]["body"].startswith("Additional review feedback from the client:")
    assert "Add a test for 0." in json.dumps(w.claude.transcript(w.session(lead)["short_id"]))
    [ev] = w.events("client_feedback")
    assert (ev["kind"], ev["state"], ev["command_id"], ev["text"]) == (
        "review", "running", "c-more", "Add a test for 0.")


def test_review_feedback_while_paused_waits_for_the_resume(w):
    lead = running(w)
    w.end_turn(lead)
    w.client("pause", ORDER)
    w.tick()
    assert w.order()["state"] == "paused"
    w.client("feedback", ORDER, "--kind", "review", "--text", "Also cover the empty list.")
    w.tick()
    assert w.order()["state"] == "paused"
    msg = w.conn.execute("SELECT delivered_at FROM messages WHERE sender = 'client'").fetchone()
    assert msg["delivered_at"] is None  # recorded, not delivered while paused
    assert w.events("client_feedback")[-1]["state"] == "paused"
    w.client("resume", ORDER)
    w.tick()
    w.tick()
    assert w.order()["state"] == "running"
    msg = w.conn.execute("SELECT delivered_at FROM messages WHERE sender = 'client'").fetchone()
    assert msg["delivered_at"] is not None
    assert "Also cover the empty list." in json.dumps(
        w.claude.transcript(w.session(lead)["short_id"]))


def test_second_review_feedback_behind_a_pending_first_joins_the_new_round(w):
    lead = running(w)
    w.end_turn(lead)
    with db.write(w.conn):
        machines.move_order(w.conn, ORDER, "running", "finishing", sets={"main_pr": 99})
    w.client("feedback", ORDER, "--kind", "review", "--text", "Rename the flag.")
    w.client("feedback", ORDER, "--kind", "review", "--text", "And the env var.")  # projected
    w.sup.config.threaded_queue = False
    w.sup.tick(w.conn, w.now + 1)
    assert w.order()["state"] == "running"
    assert [r["state"] for r in w.conn.execute(
        "SELECT state FROM commands WHERE verb = 'feedback' ORDER BY rowid")] == [
        "applied", "applied"]
    assert [e["state"] for e in w.events("client_feedback")] == ["finishing", "running"]
    text = json.dumps(w.claude.transcript(w.session(lead)["short_id"]))
    assert "Rename the flag." in text and "And the env var." in text


def test_feedback_merged_is_believed_only_when_github_says_so(w):
    running(w)
    p = subprocess.run(["gh", "pr", "create", "--repo", "acme/app", "--base", "trunk",
                        "--head", f"cluster/{w.order()['cluster_id']}", "--title", "t",
                        "--body", "b"], capture_output=True, text=True)
    number = int(p.stdout.strip().rsplit("/", 1)[-1])
    with db.write(w.conn):
        machines.move_order(w.conn, ORDER, "running", "finishing", sets={"main_pr": number})
    w.client("feedback", ORDER, "--kind", "merged")
    out = commands_apply.apply_pending(w.conn, w.now)
    assert out[0]["state"] == "failed" and out[0]["error"] == "not_merged"
    assert w.order()["state"] == "finishing"


def test_purge_deletes_what_a_failed_cluster_kept(w):
    lead, tid = with_task(w)
    with db.write(w.conn):
        machines.move_order(w.conn, ORDER, "running", "failed", reason="test")
    w.tick()
    clone = layout.clone_dir(w.order()["cluster_id"])
    assert clone.is_dir() and live(w) == []  # failed: kept, sessions stopped
    code, out = w.cli("purge", ORDER, "--command-id", "c-purge")
    assert code == 0, out
    w.tick()
    assert not clone.exists() and w.order()["cleaned_at"] is not None
    cmd = w.conn.execute("SELECT state FROM commands WHERE command_id = 'c-purge'").fetchone()
    assert cmd["state"] == "applied"


def test_purge_is_refused_unless_failed(w):
    running(w)
    code, out = w.cli("purge", ORDER, "--command-id", "c-purge")
    assert code == 1 and out["error"] == "invalid_state"


# -- lost sessions


def test_a_lost_worker_is_respawned_with_what_was_done_then_the_task_fails(w):
    w.sup.config.worker_respawns = 2
    lead, tid = with_task(w)
    first = w.worker(tid)
    wt = first["cwd"]
    (layout.task_worktree(w.order()["cluster_id"], tid) / "a.txt").write_text("a\n")
    gitcmd.run("add", "-A", cwd=wt)
    gitcmd.run("-c", "user.name=t", "-c", "user.email=t", "commit", "-q", "-m", "half of it",
               cwd=wt)
    gitcmd.run("push", "-q", "origin", f"HEAD:refs/heads/{w.task(tid)['branch']}", cwd=wt)
    seen = [first["session_id"]]
    for n in (1, 2):
        vanish(w, seen[-1])
        w.tick()
        w.tick()
        new = w.worker(tid)
        assert new["session_id"] not in seen
        text = prompt_of(w, new["session_id"])
        assert "was lost" in text and f"restart {n}" in text and "half of it" in text
        assert "Write a.txt" in text
        seen.append(new["session_id"])
    vanish(w, seen[-1])
    w.tick()
    w.tick()
    assert w.task(tid)["state"] == "failed" and w.task(tid)["reason"] == "worker_lost"
    assert len(w.sessions_of("worker", tid)) == 3
    msgs = [r["body"] for r in w.conn.execute("SELECT body FROM messages")]
    assert any(f"Task {tid} failed" in m for m in msgs)


def test_a_lost_lead_is_replaced_from_the_records_and_the_cluster_finishes(w):
    lead, tid = with_task(w)
    worker = w.worker(tid)["session_id"]
    code, q = w.as_(worker, "ask", "Which colour?")
    assert code == 0, q
    w.end_turn(worker)
    assert w.conn.execute("SELECT owner FROM questions").fetchone()[0] == lead
    vanish(w, lead)
    w.tick()
    w.tick()
    new = w.lead()["session_id"]
    assert new != lead
    assert w.order()["lead_respawns"] == 1
    text = prompt_of(w, new)
    assert "You replace this order's lead" in text and tid in text
    assert q["question_id"] in text and "Which colour?" in text
    assert "Build the thing in two steps." in text
    assert w.conn.execute("SELECT owner FROM questions").fetchone()[0] == new
    assert w.session(worker)["parent_session_id"] == new
    # the new lead answers and carries on to the end
    code, out = w.as_(new, "answer", q["question_id"], "Blue.")
    assert code == 0, out
    w.end_turn(new)
    w.tick()
    assert "Blue." in json.dumps(w.claude.transcript(w.session(worker)["short_id"]))
    assert w.task(tid)["state"] == "running"
    pr = w.work(tid, {"a.txt": "blue\n"})
    w.until(lambda: w.review_pending() != [] or w.task(tid)["state"] == "integrated")
    w.until(lambda: w.task(tid)["state"] == "integrated")
    code, out = w.as_(new, "complete", "--summary", "Done after a handover.")
    assert code == 0, out
    w.until(lambda: w.order()["state"] == "ready_for_main")
    assert pr


def test_a_lead_lost_past_the_cap_fails_the_order(w):
    w.sup.config.lead_replacements = 2
    lead = running(w)
    for _ in range(2):
        vanish(w, lead)
        w.tick()
        w.tick()
        new = w.lead()["session_id"]
        assert new != lead
        lead = new
    vanish(w, lead)
    w.tick()
    w.tick()
    o = w.order()
    assert o["state"] == "failed" and o["reason"] == "lead_lost" and o["lead_respawns"] == 2


def test_a_crash_between_a_replacement_lead_and_the_transfer_is_finished(w, monkeypatch):
    lead, tid = with_task(w)
    worker = w.worker(tid)["session_id"]
    vanish(w, lead)

    def die(name):
        if name == "lost:transfer":
            raise KeyboardInterrupt(name)

    monkeypatch.setattr(sv, "_checkpoint", die)
    with pytest.raises(KeyboardInterrupt):
        w.tick()
    monkeypatch.setattr(sv, "_checkpoint", lambda _n: None)
    w.sup = sv.Supervisor(w.sup.config)
    w.tick()
    new = w.lead()["session_id"]
    assert w.session(worker)["parent_session_id"] == new
    assert w.order()["lead_respawns"] == 1


# -- usage limits


def test_a_usage_limit_pauses_the_order_without_burning_a_respawn_and_resumes(w):
    lead = running(w)
    w.claude.configure(start_error="Claude usage limit reached|" + str(int(w.now) + 3600))
    code, t = w.as_(lead, "task", "new", "--title", "First", "--brief", "Write a.txt")
    assert code == 0
    w.end_turn(lead)
    w.tick()
    o = w.order()
    assert o["state"] == "paused" and o["reason"] == "usage_limit"
    held = w.meta(adapter.limit_key(ORDER))
    assert held["code"] == "usage_limit" and held["until"] >= w.now + 3600
    w.tick(advance=600)
    assert w.order()["state"] == "paused"  # before the reset nothing starts
    w.claude.configure(start_error=None)
    w.now = held["until"]
    w.tick()
    w.tick()
    assert w.order()["state"] == "running"
    tid = t["task_id"]
    assert w.worker(tid)["state"] in ("spawning", "working")
    assert (w.meta(f"supervisor/{tid}/respawns") or {"count": 0})["count"] == 0
    assert w.meta(adapter.limit_key(ORDER)) is None


def test_a_usage_limit_hit_mid_turn_pauses_the_order_until_its_reset(w, tmp_path):
    """Second real run: the limit hit a running reviewer, not a start. The order is paused with
    reason usage_limit until the reset the transcript gives, with no stall nudges."""
    lead = running(w)
    reset = int(w.now) + 3600
    line = "You've hit your 5-hour limit · resets 7:10pm (America/Los_Angeles)"
    path = tmp_path / "lead.jsonl"
    path.write_text(json.dumps({
        "type": "assistant", "apiError": "usage_limit_reached", "error": "rate_limit",
        "apiErrorParams": {"rate_limit_info": {"resetsAt": reset}, "plan_limit_line": line},
        "message": {"role": "assistant", "model": "<synthetic>",
                    "content": [{"type": "text", "text": line}]}}) + "\n")
    with db.write(w.conn):
        w.conn.execute("UPDATE sessions SET transcript_path = ? WHERE session_id = ?",
                       (str(path), lead))
    w.claude.set_state(w.session(lead)["short_id"], "blocked")
    w.tick()
    o = w.order()
    assert o["state"] == "paused" and o["reason"] == "usage_limit"
    held = w.meta(adapter.limit_key(ORDER))
    assert held["until"] == pytest.approx(reset + adapter.RESET_MARGIN_S)
    for _ in range(3):
        w.tick(advance=90)
    assert w.order()["state"] == "paused"
    assert w.events("stalled") == []


def test_a_usage_limit_at_starting_waits_with_backoff(w):
    w.claude.configure(start_error="Claude usage limit reached.")
    w.push()
    w.tick()
    o = w.order()
    assert o["state"] == "starting"
    held = w.meta(adapter.limit_key(ORDER))
    assert held["until"] == pytest.approx(w.now + adapter.BACKOFF_FIRST_S)
    w.claude.configure(start_error=None)
    w.tick()
    assert w.order()["state"] == "starting"
    w.now = held["until"] + 1
    w.tick()
    assert w.order()["state"] == "running"


def test_reset_times_are_read_from_the_cli_text():
    now = time.mktime((2026, 12, 4, 10, 0, 0, 0, 0, -1))
    at = adapter.reset_time("Usage limit reached. Your limit resets 3pm", now)
    assert at == pytest.approx(now + 5 * 3600 + adapter.RESET_MARGIN_S)
    at = adapter.reset_time("limit resets at 9:30am", now)
    assert at == pytest.approx(now + 23.5 * 3600 + adapter.RESET_MARGIN_S)
    assert adapter.reset_time("Claude usage limit reached|1900000000", now) == (
        1900000000 + adapter.RESET_MARGIN_S)
    assert adapter.reset_time("no time here", now) is None


# -- the guard


def test_a_second_guard_tamper_pauses_the_order(w):
    running(w)
    clone = layout.clone_dir(w.order()["cluster_id"])
    gitcmd.run("config", "core.hooksPath", "/tmp/elsewhere", cwd=clone)
    w.tick()
    assert w.order()["state"] == "running"
    assert [e["rule"] for e in w.events("guard_refused")] == ["guard_repaired"]
    gitcmd.run("config", "core.hooksPath", "/tmp/elsewhere", cwd=clone)
    w.tick()
    o = w.order()
    assert o["state"] == "paused" and o["reason"] == "guard_tampered"


# -- questions


def test_a_question_escalates_to_the_client_and_the_answer_reaches_the_parked_worker(w):
    lead, tid = with_task(w)
    worker = w.worker(tid)["session_id"]
    code, q = w.as_(worker, "ask", "Which colour?")
    assert code == 0, q
    w.end_turn(worker)
    assert w.session(worker)["state"] == "parked" and w.task(tid)["state"] == "asking"
    w.tick(advance=400)  # the lead did not answer in time
    row = w.conn.execute("SELECT owner, state FROM questions").fetchone()
    assert row["owner"] == "client" and row["state"] == "open"
    assert w.events("escalated")[-1]["to_owner"] == "client"
    w.client("answer", q["question_id"], "Blue.")
    w.tick()
    assert w.task(tid)["state"] == "running"
    assert w.session(worker)["state"] == "working"
    last = w.claude.transcript(w.session(worker)["short_id"])[-1]["message"]["content"]
    assert "Blue." in last and q["question_id"] in last
    assert w.conn.execute("SELECT answer_delivered_at FROM questions").fetchone()[0]


def test_a_client_answer_to_a_question_the_lead_escalated_reaches_both(w):
    """Live report: the lead escalated a worker's question, the client answered, the worker
    acted, but the lead never heard and the worker's PR claimed the lead's approval. Now the
    worker is told the client decided it, and the lead is woken with the same answer"""
    lead, tid = with_task(w)
    worker = w.worker(tid)["session_id"]
    code, q = w.as_(worker, "ask", "Which colour?")
    assert code == 0, q
    w.end_turn(worker)
    code, out = w.as_(lead, "escalate", q["question_id"])
    assert code == 0 and out["owner"] == "client", out
    w.end_turn(lead)
    w.client("answer", q["question_id"], "Blue.")
    w.tick()
    assert w.task(tid)["state"] == "running"  # the worker did not wait on the lead
    last = w.claude.transcript(w.session(worker)["short_id"])[-1]["message"]["content"]
    assert f"Answer to your question {q['question_id']} from the client (not your lead)" in (
        json.dumps(last))
    w.tick()
    lead_seen = json.dumps(w.claude.transcript(w.session(lead)["short_id"]))
    assert f"The client answered question {q['question_id']}" in lead_seen
    assert "Blue." in lead_seen
    [a] = w.cli("status", "--order", ORDER)[1]["projects"]["p"]["clusters"][0]["answers"]
    assert (a["asker_session_id"], a["escalated_by"], a["answered_by"]) == (
        worker, [lead], "client")
    assert a["asker_delivered_at"] and a["lead_notice"]["delivered_at"]


def test_a_usage_limited_order_holds_the_lead_notice_then_delivers_it_once(w):
    """The client answers while the order is paused by a usage limit: nothing is resumed until
    the reset; then the worker gets its answer and the lead its notice, each exactly once, and
    the answer's own records never wake the lead again (no LEAD_ITEMS turn for nothing)"""
    ca = commands_apply
    lead, tid = with_task(w)
    worker = w.worker(tid)["session_id"]
    code, q = w.as_(worker, "ask", "Which colour?")
    assert code == 0, q
    w.end_turn(worker)
    code, out = w.as_(lead, "escalate", q["question_id"])
    assert code == 0, out
    w.end_turn(lead)
    w.tick()
    until = w.now + 3600
    with db.write(w.conn):
        assert ca.pause_order(w.conn, w.order(), "usage_limit", w.now) is not None
    ca.qs.store(w.conn, adapter.limit_key(ORDER), {"code": "usage_limit", "at": w.now,
                                                   "until": until})
    w.client("answer", q["question_id"], "Blue.")
    notice = "The client answered question " + q["question_id"]

    def seen(sid, text):
        return sum(text in json.dumps(e) for e in
                   w.claude.transcript(w.session(sid)["short_id"]))

    for _ in range(3):
        w.tick(advance=600)
    assert adapter.limited(w.conn, ORDER, w.now)
    assert seen(lead, notice) == 0 and seen(worker, "Blue.") == 0
    [m] = w.conn.execute("SELECT delivered_at FROM messages WHERE sender = 'supervisor' AND"
                         " body LIKE 'The client answered%'").fetchall()
    assert m["delivered_at"] is None
    w.now = until + 1
    for _ in range(3):
        w.tick()
    assert not adapter.limited(w.conn, ORDER, w.now)
    assert w.order()["state"] == "running"
    assert seen(worker, "Blue.") == 1 and seen(lead, notice) == 1
    w.end_turn(lead)
    # the lead's `wait` prints the order's own lines (its pause and resume), none for the answer
    lines = waitverb.collect(w.conn, lead, w.now).lines
    assert lines[-1] == "order resumed (usage_limit_reset)"
    assert not any("Blue." in x or "answered" in x for x in lines)
    for _ in range(3):  # past `lead_unread_s`: nothing left for the lead
        w.tick(advance=w.sup.config.lead_unread_s + 60)
    assert seen(lead, notice) == 1
    assert seen(lead, sv.LEAD_ITEMS) == 0


# -- stalls, heartbeat, agents


def test_a_stalled_session_gets_an_event_a_nudge_then_reaches_the_client(w):
    lead, tid = with_task(w)
    worker = w.worker(tid)["session_id"]
    w.claude.tool(w.session(worker)["short_id"], "Read", {"file_path": "a.txt"})
    assert w.session(worker)["state"] == "working"
    w.tick(advance=w.sup.config.stall_s + 60)
    ev = [e for e in w.events("stalled") if e["session_id"] == worker]
    assert len(ev) == 1 and not ev[0].get("surfaced") and ev[0]["minutes"] >= 30
    nudges = w.conn.execute("SELECT body FROM messages WHERE to_session_id = ?",
                            (worker,)).fetchall()
    assert len(nudges) == 1
    w.tick(advance=60)
    assert len([e for e in w.events("stalled") if e["session_id"] == worker]) == 1
    w.tick(advance=w.sup.config.stall_surface_s)
    ev = [e for e in w.events("stalled") if e["session_id"] == worker]
    assert [bool(e.get("surfaced")) for e in ev] == [False, True]


def test_each_reconcile_writes_the_heartbeat_status_reads(w):
    running(w)
    w.tick()
    code, out = w.cli("status")
    assert code == 0 and out["as_of"] == pytest.approx(w.now)


# -- setup failures


def test_tracked_settings_fail_the_order_and_leave_nothing_on_the_remote(w, tmp_path):
    from gitfix import commit_to
    commit_to(w.bare, "trunk", ".claude/settings.json", '{"disableAllHooks": true}')
    w.push()
    w.tick()
    o = w.order()
    assert o["state"] == "failed" and o["reason"] == "bad_tracked_settings"
    refs = subprocess.run(["git", "--git-dir", str(w.bare), "for-each-ref",
                           "--format=%(refname)"], capture_output=True, text=True).stdout
    assert refs.split() == ["refs/heads/trunk"]
    assert w.sessions_of("lead") == []


def test_bad_base_sha_fails_the_order_and_leaves_nothing_on_the_remote(w):
    w.push()
    with db.write(w.conn):
        w.conn.execute("UPDATE orders SET base_sha = ? WHERE order_id = ?", ("0" * 40, ORDER))
    w.tick()
    o = w.order()
    assert o["state"] == "failed" and o["reason"] == "bad_base_sha"
    refs = subprocess.run(["git", "--git-dir", str(w.bare), "for-each-ref",
                           "--format=%(refname)"], capture_output=True, text=True).stdout
    assert refs.split() == ["refs/heads/trunk"]
    assert w.sessions_of("lead") == []


# -- the lock, the loop


def test_a_second_supervisor_is_refused_by_the_lock(conn, cli):
    held = sv.acquire_lock()
    try:
        with pytest.raises(sv.LockHeld):
            sv.Loop(sv.Config(threaded_queue=False)).run(once=True)
        code, out = cli("supervisor", "run", "--once")
        assert code == 1 and out["error"] == "supervisor_running"
    finally:
        held.close()
    lock = sv.acquire_lock()
    lock.close()


def test_run_once_ticks_and_prints_the_result(conn, cli, fake_claude):
    code, out = cli("supervisor", "run", "--once")
    assert code == 0 and out["ticks"] == 1 and set(out["stages"]) == set(sv.STAGES)
    code, out = cli("supervisor", "tick")
    assert code == 0 and out["ticks"] == 1


def test_the_unit_names_this_home(capsys, cluster_home, monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    assert main(["supervisor", "unit"]) == 0
    text = capsys.readouterr().out
    assert f'Environment="CLUSTER_HOME={cluster_home}"' in text
    assert "supervisor run" in text and "[Install]" in text

    monkeypatch.setattr(sys, "platform", "darwin")
    assert main(["supervisor", "unit"]) == 0
    plist = plistlib.loads(capsys.readouterr().out.encode("utf-8"))
    assert plist["EnvironmentVariables"]["CLUSTER_HOME"] == str(layout.home_dir(cluster_home))
    assert plist["ProgramArguments"][1:] == ["supervisor", "run"]
    assert plist["ProcessType"] == "Interactive"
    assert plist["AbandonProcessGroup"] is True

    assert main(["supervisor", "unit", "--format", "systemd"]) == 0
    assert f'Environment="CLUSTER_HOME={cluster_home}"' in capsys.readouterr().out


def test_sigterm_stops_the_loop_cleanly(cluster_home, tmp_path):
    env = {**os.environ, "CLUSTER_HOME": str(cluster_home)}
    p = subprocess.Popen([sys.executable, "-m", "cluster", "supervisor", "run", "--interval",
                          "0.2", "--json"], env=env, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, text=True)
    lock = sv.lock_path()
    for _ in range(100):
        if lock.exists() and lock.read_text().strip() == str(p.pid):
            break
        time.sleep(0.1)
    # the self-test runs before the first tick: under load that takes a while, so wait for
    # the first tick's heartbeat rather than a fixed sleep
    for _ in range(300):
        c = db.connect()
        try:
            if c.execute("SELECT 1 FROM meta WHERE key = 'as_of'").fetchone():
                break
        finally:
            c.close()
        time.sleep(0.1)
    p.send_signal(signal.SIGTERM)
    out, err = p.communicate(timeout=30)
    assert p.returncode == 0, err
    result = json.loads(out.strip().splitlines()[-1])
    assert result["ok"] is True and result["ticks"] >= 1
    sv.acquire_lock().close()  # released


# -- slow orders


def test_a_slow_test_command_does_not_starve_another_order(conn, cli, fake_claude, fake_gh,
                                                           tmp_path):
    w = make(conn, cli, fake_claude, fake_gh, tmp_path, threaded_queue=True)
    w.push("o-slow", "--test-cmd", "sleep 4")
    queue.set_local_tests(conn, "o-slow", True)
    w.tick()
    lead = w.lead("o-slow")["session_id"]
    code, t = w.as_(lead, "task", "new", "--title", "Slow", "--brief", "Write s.txt")
    assert code == 0
    w.end_turn(lead)
    w.tick()
    tid = t["task_id"]
    w.work(tid, {"s.txt": "s\n"})
    # tick until the slow order's queue thread is inside its test command
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        w.green_all()
        w.review_pending()
        w.tick()
        row = conn.execute("SELECT test_state FROM prs WHERE order_id = 'o-slow'").fetchone()
        thread = w.sup.threads.get("o-slow")
        if row and thread is not None and thread.is_alive() and w.meta(
                "queue/o-slow/claim"):
            break
        time.sleep(0.05)
    # meanwhile another order is pushed, started and given a worker, ticks staying short
    w.push("o-fast")
    t0 = time.monotonic()
    w.tick()
    lead2 = w.lead("o-fast")["session_id"]
    code, t2 = w.as_(lead2, "task", "new", "--title", "Fast", "--brief", "Write f.txt")
    assert code == 0
    w.tick()
    elapsed = time.monotonic() - t0
    assert w.task(t2["task_id"])["state"] == "running"
    assert w.sup.threads["o-slow"].is_alive(), "the slow test finished first: no overlap"
    assert elapsed < 4, elapsed
    w.sup.join(30)


def test_the_runtime_passes_a_tasks_model_and_effort_to_spawn(monkeypatch):
    seen = {}

    def spawn(conn, order_id, role, task_id=None, *, prompt=None, parent_session_id=None,
              cluster_bin="cluster", env=None, config=None, home=None, now=None, model=None,
              effort=None):
        seen.update(prompt=prompt, model=model, effort=effort)
        return {"session_id": "s"}

    monkeypatch.setattr(sessions, "spawn", spawn)
    Runtime().spawn(None, "o", "worker", "t", prompt="p", overrides={"model": "m"})  # type: ignore[arg-type]
    assert seen == {"prompt": "p", "model": "m", "effort": None}


# -- start refusals: transient ones retried, the ones no resume clears final (issue #163)


def _refusing(monkeypatch, code, times):
    """`sessions.spawn` raises a start failure named `code` for the first `times` lead starts,
    as a vendor's holder reports one; each call is listed"""
    real, calls = sessions.spawn, []

    def spawn(conn, order_id, role, *a, **kw):
        calls.append(role)
        if role == "lead" and len([c for c in calls if c == "lead"]) <= times:
            e = sessions.StartFailed(f"refused: {code}")
            e.code = e.error = code
            raise e
        return real(conn, order_id, role, *a, **kw)

    monkeypatch.setattr(sessions, "spawn", spawn)
    return calls


def test_a_transient_lead_start_failure_is_retried_as_before(w, monkeypatch):
    calls = _refusing(monkeypatch, "start_failed", 1)
    w.push()
    r = w.tick()
    assert r.stages["starting"][ORDER] == {"lead_start_failed": "start_failed", "attempt": 1}
    assert w.order()["state"] == "starting" and refusals.get(w.conn, ORDER) is None
    w.tick()
    assert w.order()["state"] == "running" and calls == ["lead", "lead"]
    assert "refused" not in w.cli("status", "--order", ORDER, "--json")[1]["projects"]["p"][
        "clusters"][0]


def test_a_lead_replacement_refused_for_good_pauses_the_order_as_final(w, monkeypatch):
    """Mid-run (a lost lead replaced), the order cannot fail from `paused`: it stays paused,
    for good and final; a resume is refused with the rule and spawns nothing"""
    lead = running(w)
    calls = _refusing(monkeypatch, "vendor_files_in_tree", 99)
    vanish(w, lead)
    w.tick()
    w.tick()
    o = w.order()
    assert o["state"] == "paused" and o["reason"] == "vendor_files_in_tree"
    assert calls == ["lead"]  # one refused start, and no other
    [c] = w.cli("status", "--order", ORDER, "--json")[1]["projects"]["p"]["clusters"]
    assert c["refused"]["rule"] == "vendor_files_in_tree" and c["refused"]["final"] is True
    assert c["pause"]["lifted_by"] == "none" and "final" in c["pause"]["detail"]
    code, out = w.cli("resume", ORDER, "--command-id", "c-resume", "--json")
    assert code != 0 and out["error"] == refusals.REASON and out["final"] is True, out
    assert out["rule"] == "vendor_files_in_tree"
    for _ in range(3):
        w.tick()
    assert calls == ["lead"] and w.order()["state"] == "paused"
    w.client("cancel", ORDER)  # what the client can do with it
    w.tick()
    assert w.order()["state"] == "cancelled"


def test_a_long_refusal_detail_is_cut_with_a_visible_ellipsis():
    """The vendor message can pass the record's bound: the cut shows, it does not read as text"""
    assert refusals.clip(None) == ""
    exact = "x" * refusals.DETAIL_MAX
    assert refusals.clip(exact) == exact
    cut = refusals.clip("a" * 290 + " (remove it, then resume)")
    assert len(cut) <= refusals.DETAIL_MAX and cut.endswith("…")
    assert cut.startswith("a" * 290)
