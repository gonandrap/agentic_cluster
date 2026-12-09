"""A review the queue would wait on forever is re-driven by code (design 3.10 "Review
re-drive"), end to end on the fakes: a reviewer spawned just as the usage limit hit (its first
call refused, the turn over with 0 calls), a reviewer that ended its turn with plain text, a
client pause and resume; the bound and the escalation; never while paused; never a reviewer
that is working; a verdict landing meanwhile is kept and counted once; a store already stuck
recovers by itself; `cluster doctor`, `inbox` and `status` name the stall"""

import json

import pytest
from queue_fix import pr_number
from supfix import ORDER, SupWorld, make

from cluster import commands_apply as ca
from cluster import db, doctor, queue, redrive, sessions, stalls, telemetry
from cluster.supervisor import Supervisor

LIVE = ("spawning", "working", "idle", "parked")


@pytest.fixture
def w(conn, cli, fake_claude, fake_gh, tmp_path):
    return make(conn, cli, fake_claude, fake_gh, tmp_path)


def _setup(w: SupWorld) -> tuple[str, str]:
    w.push(ORDER)
    w.tick()
    lead = w.lead()["session_id"]
    code, t = w.as_(lead, "task", "new", "--title", "First", "--brief", "Write a.txt")
    assert code == 0, t
    w.end_turn(lead)
    w.tick()
    return lead, t["task_id"]


def _pr(w: SupWorld, number: int):
    return w.conn.execute("SELECT * FROM prs WHERE order_id = ? AND number = ?",
                          (ORDER, number)).fetchone()


def _reviewer(w: SupWorld, tid: str):
    live = [r for r in w.sessions_of("reviewer", tid) if r["state"] in LIVE]
    assert len(live) <= 1, [dict(r) for r in live]  # never two live reviewers of one PR
    return live[0] if live else None


def _assigned(w: SupWorld, tid: str) -> tuple[int, str]:
    """The task's PR delivered, CI green, a reviewer assigned and started"""
    number = w.work(tid, {"a.txt": "a\n"})
    w.until(lambda: bool((_reviewer(w, tid) or {"short_id": None})["short_id"]))
    rev = _reviewer(w, tid)
    assert rev is not None
    sid = rev["session_id"]
    assert _pr(w, number)["reviewer_session_id"] == sid
    return number, sid


def _redrives(w: SupWorld) -> list[dict]:
    return w.events("review_redrive")


def _tel(w: SupWorld) -> dict:
    with db.read(w.conn):
        return telemetry.order_telemetry(w.conn, w.order())


def _verdict(w: SupWorld, sid: str, number: int, verdict: str = "--pass") -> None:
    code, out = w.as_(sid, "review", str(number), verdict, "--notes", "ok")
    assert code == 0, out
    w.end_turn(sid)


def _told(w: SupWorld, text: str) -> list[str]:
    return [r["body"] for r in w.conn.execute(
        "SELECT body FROM messages WHERE order_id = ? AND to_session_id IS NULL ORDER BY id",
        (ORDER,)) if text in r["body"]]


def _integrated(w: SupWorld, tid: str) -> bool:
    return w.task(tid)["state"] == "integrated"


# -- the live sequence


def test_a_reviewer_whose_first_call_hit_the_usage_limit_is_replaced_after_the_reset(w):
    """Seen live: two reviewers spawned as the usage limit hit; each first call refused, the
    turn over with 0 calls, the row idle and stopped; the order paused (`usage_limit`) and
    resumed (`usage_limit_reset`); the review stayed `assigned` to the idle reviewer forever"""
    lead, tid = _setup(w)
    number, old = _assigned(w, tid)
    reset = int(w.now) + 3600
    w.claude.limit_turn(w.session(old)["short_id"], resets_at=reset)
    assert w.session(old)["state"] == "idle"
    w.tick()
    o = w.order()
    assert ca.is_paused(w.conn, o) and ca.pause_reason(w.conn, o) == "usage_limit"
    assert redrive.api_calls(w.session(old)) == 0
    # nothing is re-driven before the reset, however long it takes
    for _ in range(4):
        w.tick(advance=600)
    assert _redrives(w) == [] and _pr(w, number)["reviewer_session_id"] == old
    # the reset passes: the order resumes, and the review is re-driven on that same tick
    w.now = reset + 120
    w.tick()
    assert w.order()["state"] == "running"
    [r] = _redrives(w)
    assert (r["pr"], r["session_id"], r["action"], r["reason"], r["redrives"]) == (
        number, old, "respawned", "resumed", 1)
    new = _reviewer(w, tid)
    assert new is not None and new["session_id"] != old
    assert w.session(old)["state"] == "ended"  # 0 calls: no context worth keeping
    assert _pr(w, number)["reviewer_session_id"] == new["session_id"]
    _verdict(w, new["session_id"], number)
    w.until(lambda: _integrated(w, tid))
    p = _tel(w)["prs"][number]
    assert (p["review_rounds"], len(p["reviews"]), p["redrives"]) == (1, 1, 1)
    assert p["reviews"][0]["reviewer_session_id"] == new["session_id"]
    assert _tel(w)["totals"]["redrives"] == 1
    # the replacement was not a loss: the respawn cap is untouched
    assert w.task(tid)["reason"] != "reviewer_lost"


def test_a_lead_whose_turn_hit_the_usage_limit_pauses_the_order_and_is_woken_after(w):
    """Any role: a first turn that ends on the usage limit pauses the order until the reset;
    the resume wakes the lead"""
    w.push(ORDER)
    w.tick()
    lead = w.lead()["session_id"]
    reset = int(w.now) + 1800
    w.claude.limit_turn(w.session(lead)["short_id"], resets_at=reset)
    w.tick()
    o = w.order()
    assert ca.is_paused(w.conn, o) and ca.pause_reason(w.conn, o) == "usage_limit"
    w.now = reset + 120
    w.tick()
    assert w.order()["state"] == "running"
    resumed = [r["body"] for r in w.conn.execute(
        "SELECT body FROM messages WHERE order_id = ? AND (to_session_id IS NULL OR"
        " to_session_id = ?)", (ORDER, lead))]
    assert any("RESUMED" in b or "resumed" in b.lower() for b in resumed), resumed
    w.until(lambda: w.session(lead)["state"] == "working", green=False)
    # the limit turn, now before the resume, never pauses the order again
    for _ in range(3):
        w.tick()
    assert w.order()["state"] == "running"


def test_a_worker_whose_turn_ended_on_an_api_error_is_mailed_to_continue_bounded(conn, cli,
                                                                                 fake_claude,
                                                                                 fake_gh,
                                                                                 tmp_path):
    w = make(conn, cli, fake_claude, fake_gh, tmp_path, review_redrives=2)
    lead, tid = _setup(w)
    worker = w.worker(tid)["session_id"]
    for n in (1, 2):
        w.claude.fail_turn(w.session(worker)["short_id"], status=529)
        w.tick()
        w.tick(advance=redrive.ERROR_REDRIVE_S + 5)
        rec = w.meta(redrive.session_key(worker))
        assert (rec["n"], rec["told"]) == (n, None)
        w.until(lambda: w.session(worker)["state"] == "working", green=False)
    w.claude.fail_turn(w.session(worker)["short_id"], status=529)
    w.tick()
    w.tick(advance=redrive.ERROR_REDRIVE_S + 5)
    w.tick()
    assert w.meta(redrive.session_key(worker))["told"] is not None
    [s] = [e for e in w.events("stalled") if e.get("reason") == redrive.TURN_ERROR]
    assert (s["session_id"], s["role"], s["redrives"]) == (worker, "worker", 2)
    assert len(_told(w, "API error")) == 1
    continues = [r for r in w.conn.execute("SELECT body FROM messages WHERE to_session_id = ?",
                                           (worker,)) if "API error" in r["body"]]
    assert len(continues) == 2  # bounded: not a third
    code, box = w.cli("inbox", "--project", "p")
    assert [s["reason"] for s in box["stalled"] if s["session_id"] == worker] == [
        redrive.TURN_ERROR]


# -- plain idle, client pause and resume, the bound


def _idle_with_work(w: SupWorld, sid: str) -> None:
    """The reviewer read something, then ended its turn with plain text and no verdict"""
    short = w.session(sid)["short_id"]
    w.claude.tool(short, "Read", {"file_path": "a.txt"})
    w.end_turn(sid)


def test_a_reviewer_idle_with_no_verdict_is_woken_and_its_verdict_counts_once(conn, cli,
                                                                              fake_claude,
                                                                              fake_gh,
                                                                              tmp_path):
    w = make(conn, cli, fake_claude, fake_gh, tmp_path, reviewer_idle_s=300)
    lead, tid = _setup(w)
    number, rev = _assigned(w, tid)
    _idle_with_work(w, rev)
    w.tick()
    assert redrive.api_calls(w.session(rev)) > 0
    w.tick(advance=200)
    assert _redrives(w) == []  # not yet
    w.tick(advance=200)
    [r] = _redrives(w)
    assert (r["action"], r["reason"], r["session_id"]) == ("woken", "idle", rev)
    [mail] = [m["body"] for m in w.conn.execute("SELECT body FROM messages WHERE"
                                                 " to_session_id = ?", (rev,))]
    assert f"cluster review {number}" in mail
    w.until(lambda: w.session(rev)["state"] == "working", green=False)
    assert _redrives(w) == [r]  # a working reviewer is left alone
    _verdict(w, rev, number)
    w.until(lambda: _integrated(w, tid))
    p = _tel(w)["prs"][number]
    assert (p["review_rounds"], len(p["reviews"]), p["redrives"]) == (1, 1, 1)


def test_the_re_drives_are_bounded_then_escalated_once(conn, cli, fake_claude, fake_gh,
                                                       tmp_path):
    w = make(conn, cli, fake_claude, fake_gh, tmp_path, reviewer_idle_s=300,
             review_redrives=2)
    lead, tid = _setup(w)
    number, rev = _assigned(w, tid)
    _idle_with_work(w, rev)
    for n in (1, 2):
        w.until(lambda n=n: len(_redrives(w)) == n, rounds=10, advance=200)
        w.until(lambda: w.session(rev)["state"] == "working", green=False)
        w.end_turn(rev)  # plain text again, no verdict
        w.tick()
    for _ in range(6):
        w.tick(advance=200)
    assert len(_redrives(w)) == 2  # never a third
    [s] = [e for e in w.events("stalled") if e.get("reason") == redrive.REVIEW_STUCK]
    assert (s["pr"], s["session_id"], s["redrives"], s["role"]) == (number, rev, 2,
                                                                    "reviewer")
    assert len(_told(w, f"PR #{number}")) >= 1
    assert len(_told(w, "re-drives")) == 1  # the lead is told once
    assert _pr(w, number)["review_state"] == "assigned"
    code, box = w.cli("inbox", "--project", "p")
    [row] = [x for x in box["stalled"] if x.get("reason") == redrive.REVIEW_STUCK]
    assert (row["pr"], row["session_id"], row["redrives"]) == (number, rev, 2)
    # the client's pause and resume try the review again, at once
    w.client("pause", ORDER)
    w.tick()
    w.client("resume", ORDER)
    w.tick()
    assert len(_redrives(w)) == 3 and _redrives(w)[-1]["reason"] == "resumed"
    code, box = w.cli("inbox", "--project", "p")
    assert [x for x in box["stalled"] if x.get("reason") == redrive.REVIEW_STUCK] == []
    assert _tel(w)["prs"][number]["redrives"] == 3


def test_a_client_pause_and_resume_re_drives_an_idle_reviewer(w):
    lead, tid = _setup(w)
    number, rev = _assigned(w, tid)
    _idle_with_work(w, rev)
    w.tick()
    w.client("pause", ORDER)
    w.tick()
    w.client("resume", ORDER)
    w.tick()
    [r] = _redrives(w)  # promptly, long before `reviewer_idle_s`
    assert (r["action"], r["reason"]) == ("woken", "resumed")
    w.until(lambda: w.session(rev)["state"] == "working", green=False)
    _verdict(w, rev, number)
    w.until(lambda: _integrated(w, tid))


def test_never_while_the_order_is_paused(conn, cli, fake_claude, fake_gh, tmp_path):
    w = make(conn, cli, fake_claude, fake_gh, tmp_path, reviewer_idle_s=300)
    lead, tid = _setup(w)
    number, rev = _assigned(w, tid)
    _idle_with_work(w, rev)
    w.tick()
    w.client("pause", ORDER)
    for _ in range(8):
        w.tick(advance=600)
    assert _redrives(w) == []
    assert _pr(w, number)["reviewer_session_id"] == rev
    # nor while a usage limit is in force (a hold in place on another state, or `paused`)
    assert [e for e in w.events("stalled") if e.get("reason") == redrive.REVIEW_STUCK] == []


def test_a_working_reviewer_is_never_disturbed(conn, cli, fake_claude, fake_gh, tmp_path):
    w = make(conn, cli, fake_claude, fake_gh, tmp_path, reviewer_idle_s=300)
    lead, tid = _setup(w)
    number, rev = _assigned(w, tid)
    short = w.session(rev)["short_id"]
    for _ in range(6):  # 1200 s working: past `reviewer_idle_s`, short of a stall (30 min)
        w.claude.tool(short, "Read", {"file_path": "a.txt"})
        w.tick(advance=200)
    assert w.session(rev)["state"] == "working"
    assert _redrives(w) == []
    assert w.conn.execute("SELECT COUNT(*) FROM messages WHERE to_session_id = ?",
                          (rev,)).fetchone()[0] == 0
    _verdict(w, rev, number)
    w.until(lambda: _integrated(w, tid))
    assert _tel(w)["prs"][number]["redrives"] == 0


def test_a_verdict_landing_during_a_re_drive_is_kept(w, monkeypatch):
    """The verdict is written between the queue's read and its write: the re-drive is
    dropped, the verdict stands, counted once"""
    lead, tid = _setup(w)
    number, old = _assigned(w, tid)
    w.claude.limit_turn(w.session(old)["short_id"], resets_at=int(w.now) + 300)
    w.tick()
    assert w.order()["state"] == "paused"
    real = redrive.check
    landed = []

    def racing(conn, order, pr, head, now, **kw):
        d = real(conn, order, pr, head, now, **kw)
        if d.action in ("fresh", "wake") and not landed:
            # the reviewer gives its verdict just now (a resume reached it first)
            with db.write(w.conn):
                w.conn.execute("UPDATE prs SET review_state = 'pass', review_notes = 'ok'"
                               " WHERE order_id = ? AND number = ?", (ORDER, number))
            landed.append(d)
        return d

    monkeypatch.setattr(redrive, "check", racing)
    w.client("resume", ORDER)
    w.now += 900  # past the reset
    w.until(lambda: _integrated(w, tid))
    assert landed and _redrives(w) == []
    assert w.session(old)["state"] in ("ended", "idle")
    assert [r for r in w.sessions_of("reviewer", tid)] == [w.session(old)]  # none spawned
    assert _tel(w)["prs"][number]["redrives"] == 0


# -- upgrade: a store already stuck this way recovers on its first ticks


def test_an_order_already_stuck_recovers_on_the_first_ticks_after_an_upgrade(w):
    lead, tid = _setup(w)
    number, old = _assigned(w, tid)
    # the store as the old code left it: the reviewer's first call refused, the order paused
    # for the usage limit and resumed after the reset, the review still `assigned` to it
    w.claude.limit_turn(w.session(old)["short_id"], resets_at=int(w.now) - 10)
    t0 = w.now
    with db.write(w.conn):
        w.conn.execute("UPDATE sessions SET state = 'idle', last_turn_at = ?, stopped_at = ?"
                       " WHERE session_id = ?", (t0, t0, old))
        ca.pause_order(w.conn, w.order(), "usage_limit", t0 + 1)
        ca.resume_order(w.conn, w.order(), "usage_limit_reset", t0 + 600)
    w.now = t0 + 600 + 20 * 3600  # stuck for 20 hours (the fuse stops at 24)
    assert w.order()["state"] == "running"
    assert _pr(w, number)["review_state"] == "assigned"
    # a new supervisor process (the upgrade): no memory of what the old one saw
    w.sup = Supervisor(w.sup.config)
    w.tick()
    w.tick()
    [r] = _redrives(w)
    assert (r["action"], r["reason"]) == ("respawned", "resumed")
    new = _reviewer(w, tid)
    assert new is not None and new["session_id"] != old
    _verdict(w, new["session_id"], number)
    w.until(lambda: _integrated(w, tid))


# -- stalls: doctor, inbox, status; paused time excluded


def test_doctor_inbox_and_status_report_a_stall_with_what_it_waits_on(conn, cli, fake_claude,
                                                                      fake_gh, tmp_path,
                                                                      monkeypatch):
    w = make(conn, cli, fake_claude, fake_gh, tmp_path, reviewer_idle_s=10 ** 9)
    lead, tid = _setup(w)
    number, rev = _assigned(w, tid)
    _idle_with_work(w, rev)
    w.end_turn(lead)
    w.tick()
    quiet_from = w.now
    # a long pause is nobody's silence
    w.client("pause", ORDER)
    w.tick()
    w.tick(advance=5 * 3600)
    w.client("resume", ORDER)
    w.tick()
    assert stalls.stalls(w.conn, 30 * 60, now=w.now) == []
    with db.write(w.conn):  # the test's clock is ahead of the hooks' wall clock
        w.conn.execute("UPDATE sessions SET last_hook_at = ? WHERE order_id = ? AND"
                       " last_hook_at > ?", (quiet_from, ORDER, quiet_from))
    w.now += 31 * 60
    [s] = stalls.stalls(w.conn, 30 * 60, now=w.now)
    assert s["order_id"] == ORDER and 30 <= s["minutes"] < 5 * 60  # paused time excluded
    kinds = {x["kind"]: x for x in s["waiting_on"]}
    assert kinds["review"]["pr"] == number and kinds["review"]["session_id"] == rev
    assert kinds["review"]["session_state"] == "idle" and kinds["review"]["minutes"] < 5 * 60
    assert f"review of PR #{number} assigned to {rev}" in s["detail"]
    d = doctor.doctor(now=w.now)
    assert [x["order_id"] for x in d["stalls"]] == [ORDER]
    assert any(p.startswith("stalled: ") and rev in p for p in d["problems"])
    monkeypatch.setattr(db, "now", lambda: w.now)  # the verbs read the clock: the test's
    code, st = w.cli("status", "--order", ORDER)
    assert code == 0
    [c] = st["projects"]["p"]["clusters"]
    assert c["stalled"]["minutes"] >= 30
    code, box = w.cli("inbox", "--project", "p")
    assert [x["order_id"] for x in box["stalls"]] == [ORDER]


def test_doctor_reports_no_stall_for_a_paused_order(w):
    lead, tid = _setup(w)
    w.client("pause", ORDER)
    w.tick()
    w.now += 10 * 3600
    assert stalls.stalls(w.conn, 30 * 60, now=w.now) == []
    assert doctor.doctor(now=w.now)["stalls"] == []


def test_stalled_minutes_exclude_paused_time(w):
    """A working session silent across a long pause is not reported as silent that long"""
    lead, tid = _setup(w)
    worker = w.worker(tid)["session_id"]
    w.claude.tool(w.session(worker)["short_id"], "Read", {"file_path": "x"})
    w.tick()
    since = float(w.session(worker)["last_hook_at"])
    with db.write(w.conn):
        ca.pause_order(w.conn, w.order(), "client_pause", since + 60)
        ca.resume_order(w.conn, w.order(), "client_resume", since + 60 + 40 * 3600)
    with db.write(w.conn):
        w.conn.execute("UPDATE sessions SET state = 'working' WHERE session_id = ?",
                       (worker,))
    now = since + 40 * 3600 + 35 * 60
    from cluster import roster

    d = sessions.reconcile_one(w.conn, worker, roster.read(), pidless_since={},
                               blocked_since={}, now=now)
    assert d.reason == "stalled"
    [e] = [e for e in w.events("stalled") if e["session_id"] == worker]
    assert 34 <= e["minutes"] < 60  # 35 minutes unpaused, not 40 hours
    # not stalled at all when the silence is mostly paused time
    with db.write(w.conn):
        w.conn.execute("UPDATE sessions SET stalled_at = NULL WHERE session_id = ?", (worker,))
    d = sessions.reconcile_one(w.conn, worker, roster.read(), pidless_since={},
                               blocked_since={}, now=since + 40 * 3600 + 10 * 60)
    assert d.reason != "stalled"


def test_the_stall_threshold_is_the_clients_stall_minutes(cluster_home):
    assert stalls.threshold_s({}) == 30 * 60
    assert stalls.threshold_s({"config": {"stall_minutes": 5}}) == 300
    assert stalls.threshold_s({"config": {"stall_minutes": True}}) == 30 * 60
    from cluster.thin_client import config

    assert config.parse({"stall_minutes": 45}).stall_minutes == 45
    with pytest.raises(config.ConfigError):
        config.parse({"stall_minutes": 0})


def test_turn_error_reads_the_last_assistant_entry(tmp_path):
    path = tmp_path / "t.jsonl"

    def write(*entries):
        path.write_text("".join(json.dumps(e) + "\n" for e in entries))

    reply = {"type": "assistant", "message": {"role": "assistant",
                                              "content": [{"type": "text", "text": "hi"}]}}
    err = {"type": "assistant", "isApiErrorMessage": True,
           "message": {"content": [{"type": "text", "text": "API Error: 529"}]}}
    limit = {"type": "assistant", "apiError": "usage_limit_reached",
             "apiErrorParams": {"rate_limit_info": {"resetsAt": 1796440200}},
             "message": {"content": [{"type": "text", "text": "limit"}]}}
    write(reply)
    assert sessions.turn_error(str(path)) is None
    write(reply, err)
    assert sessions.turn_error(str(path)) == ("api_error", "API Error: 529")
    write(err, reply)
    assert sessions.turn_error(str(path)) is None
    write(reply, limit)
    kind, text = sessions.turn_error(str(path)) or ("", "")
    assert kind == "usage_limit" and text.endswith("|1796440200")
    assert redrive.limit_passed(text, 1796440201) and not redrive.limit_passed(text, 1)
    assert sessions.turn_error(None) is None
    assert sessions.turn_error(str(tmp_path / "missing")) is None


def test_the_queue_tick_takes_the_re_drive_settings():
    import inspect

    params = inspect.signature(queue.tick).parameters
    assert params["reviewer_idle_s"].default == redrive.REVIEWER_IDLE_S
    assert params["review_redrives"].default == redrive.REDRIVES == 3


# -- the queue's other PRs while one waits on its review


def _views_of(fake_gh, number: int) -> int:
    return len([c for c in fake_gh.calls() if c["argv"][:2] == ["pr", "view"]
                and pr_number(c["argv"]) == number])


def test_queued_prs_ci_is_polled_while_the_taken_pr_waits_on_review(conn, cli, fake_claude,
                                                                    fake_gh, tmp_path):
    w = make(conn, cli, fake_claude, fake_gh, tmp_path, reviewer_idle_s=10 ** 9)
    w.push(ORDER)
    w.tick()
    lead = w.lead()["session_id"]
    tids = []
    for title in ("First", "Second"):
        code, t = w.as_(lead, "task", "new", "--title", title, "--brief", f"Write {title}")
        assert code == 0, t
        tids.append(t["task_id"])
    w.end_turn(lead)
    w.tick()
    first, rev = _assigned(w, tids[0])
    second = w.work(tids[1], {"b.txt": "b\n"})
    w.tick()
    head = _pr(w, second)["head_sha"]
    assert head and _pr(w, second)["ci_state"] in (None, "pending")
    fake_gh.set_checks(head, {"ci": "SUCCESS"})
    w.tick(advance=queue.OTHER_CI_POLL_S + 1)
    row = _pr(w, second)
    assert row["ci_state"] == "green"
    assert row["verified_sha"] is None and row["ci_deadline"] is None  # only the take sets them
    assert w.meta(f"queue/{ORDER}/current")["pr"] == first  # the merge order is unchanged
    reads = _views_of(fake_gh, second)
    w.tick()  # within the poll interval: not read again
    assert _views_of(fake_gh, second) == reads
    _verdict(w, rev, first)
    w.until(lambda: _integrated(w, tids[0]))


# -- a reviewer that is waiting legitimately is not woken (bounded)


def test_an_idle_reviewer_the_roster_reports_busy_is_not_woken_until_the_ceiling(
        conn, cli, fake_claude, fake_gh, tmp_path):
    """Its turn ended but its process is busy (the CLI is still working for it): never woken
    while so, until `BUSY_CEILING_S` of its idle clock, so a hung process cannot hide"""
    w = make(conn, cli, fake_claude, fake_gh, tmp_path, reviewer_idle_s=300)
    lead, tid = _setup(w)
    number, rev = _assigned(w, tid)
    _idle_with_work(w, rev)
    w.claude.set_state(w.session(rev)["short_id"], "working", status="busy")
    w.tick()
    idle_from = w.now
    for _ in range(6):  # 30 minutes: far past `reviewer_idle_s`
        w.tick(advance=300)
    assert _redrives(w) == []
    assert w.session(rev)["state"] == "idle"
    w.until(lambda: len(_redrives(w)) == 1, rounds=10, green=False, advance=600)
    [r] = _redrives(w)
    assert (r["action"], r["reason"], r["session_id"]) == ("woken", "idle", rev)
    assert w.now - idle_from >= redrive.BUSY_CEILING_S


def test_an_idle_reviewer_waiting_on_a_background_task_is_not_woken(conn, cli, fake_claude,
                                                                    fake_gh, tmp_path):
    """Its turn ended with a background command running: the CLI wakes it when the command
    ends (a task notification), so the re-drive waits for that; after it, the normal rule"""
    w = make(conn, cli, fake_claude, fake_gh, tmp_path, reviewer_idle_s=300)
    lead, tid = _setup(w)
    number, rev = _assigned(w, tid)
    short = w.session(rev)["short_id"]
    w.claude.tool(short, "Read", {"file_path": "a.txt"})
    call = w.claude.bash(short, "true", background=True)
    assert not call.blocked, call.reason
    w.end_turn(rev)
    # the roster no longer says busy: only the transcript tells it waits
    w.claude.set_state(short, "done", status="idle")
    w.tick()
    assert w.session(rev)["state"] == "idle"
    for _ in range(6):
        w.tick(advance=300)
    assert _redrives(w) == []
    w.claude.finish_background(short)  # the task notification: the wake turn
    w.end_turn(rev)
    w.claude.set_state(short, "done", status="idle")
    w.until(lambda: len(_redrives(w)) == 1, rounds=10, green=False, advance=200)
    [r] = _redrives(w)
    assert (r["action"], r["reason"]) == ("woken", "idle")
