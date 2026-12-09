"""The taken PR while its review is pending, and the review re-drive's guards, on the fakes

GitHub reads (`queue._take_due`): while a review of the taken PR is pending, `gh pr view` of it
is made when the take begins, when the review moves (a verdict, a reviewer replaced, the
re-drives reset), when the fetched task or integration branch moves, on a client command or
answer, and otherwise once per `REVIEW_POLL_S` (`REVIEW_POLL_ESCALATED_S` once escalated);
each read is counted in `ghreads` under state `take`. The verdict itself comes from the store,
so it is acted on by the next tick. Re-drives (`redrive.check`): an order still limited
consumes none; a start refused consumes none; a usage-limit turn with no reset time waits the
normal idle rule, then the reviewer (with no Claude id) is replaced, never woken.
"""

import json
from itertools import pairwise

import pytest
from queue_fix import OID, World, pr_number, qs, world

from cluster import adapter, db, ghreads, machines, queue, redrive

TID = "t-00000001"


@pytest.fixture
def w(conn, tmp_path, fake_gh) -> World:
    return world(conn, tmp_path, fake_gh)


def _views(w: World, number: int) -> int:
    return len([c for c in w.gh.calls() if c["argv"][:2] == ["pr", "view"]
                and pr_number(c["argv"]) == number])


def _in_review(w: World) -> int:
    """The task's PR delivered, CI green, a reviewer assigned (`FakeSessions`: `working`)"""
    number = w.work(TID, {"one.txt": "1\n"})
    w.drive(lambda: w.pr_row(number) is not None
            and w.pr_row(number)["review_state"] == "assigned", approve=False)
    return number


def _steady(w: World, number: int, seconds: float, step: float = 2.0) -> list[float]:
    """Tick every `step` s for `seconds` (the supervisor's 2 s loop); the times of the views"""
    times: list[float] = []
    end = w.now + seconds
    while w.now < end:
        before = _views(w, number)
        w.tick(advance=step)
        times += [w.now] * (_views(w, number) - before)
    return times


def _take_reads(w: World) -> dict[str, int]:
    raw = w.conn.execute("SELECT value FROM meta WHERE key = ?", (ghreads.KEY,)).fetchone()
    out: dict[str, int] = {}
    for b in ghreads.summary(raw[0] if raw else None, w.now)["by"]:
        if b["state"] == queue.TAKE_STATE:
            out[b["trigger"]] = b["reads"]
    return out


def _reviewer(w: World, number: int) -> str:
    sid = w.pr_row(number)["reviewer_session_id"]
    assert sid
    return sid


def _redrives(w: World) -> list[dict]:
    return w.events("review_redrive")


# -- A: GitHub reads while the review is pending -----------------------------------------------


def test_a_pending_review_reads_the_taken_pr_once_per_30_s_not_every_tick(w):
    """Live: `gh pr view` of the taken PR once per 2 s tick for as long as the review waited,
    uncounted. Ten minutes now take about 20 reads, each counted under `take`"""
    number = _in_review(w)
    times = _steady(w, number, 600)
    assert 18 <= len(times) <= 22, times  # 300 at the old once-per-tick
    assert all(b - a >= queue.REVIEW_POLL_S for a, b in pairwise(times)), times
    reads = _take_reads(w)
    assert reads.get("interval", 0) >= 18, reads
    assert w.pr_row(number)["review_state"] == "assigned"


def test_an_escalated_review_reads_every_5_minutes_and_at_once_on_a_client_command(w):
    number = _in_review(w)
    head = w.pr_row(number)["head_sha"]
    _steady(w, number, 10)
    with db.write(w.conn):  # past its re-drives: escalated, nothing changes until a human acts
        qs.put(w.conn, redrive.key(OID, number),
               {"sha": head, "n": 3, "at": w.now, "since": w.now, "escalated_at": w.now})
    times = _steady(w, number, 1200)
    assert times and times[0] - w.now + 1200 <= 4, times  # the change itself: one read
    later = times[1:]
    assert 3 <= len(later) <= 5, times
    assert all(b - a >= queue.REVIEW_POLL_ESCALATED_S for a, b in pairwise(later)), times
    # the client's resume (a command for the order) reads at once
    before = _views(w, number)
    with db.write(w.conn):
        w.conn.execute(
            "INSERT INTO commands (command_id, verb, issuer, order_id, mode, args, args_hash,"
            " state, created_at, applied_at) VALUES ('c-r', 'resume', 'client', ?, 'A', '{}',"
            " 'h', 'applied', ?, ?)", (OID, w.now + 1, w.now + 1))
    w.tick(advance=2)
    assert _views(w, number) == before + 1
    assert _take_reads(w).get("signal") == 1


def test_a_verdict_is_acted_on_by_the_next_tick(w):
    """The verdict comes from the session through the store, not from GitHub"""
    number = _in_review(w)
    _steady(w, number, 60)  # settled: the last read is fresh
    w.approve(number)
    w.tick(advance=2)
    assert w.task(TID)["state"] == "integrated"
    assert _take_reads(w).get("verdict") == 1


def test_a_new_push_to_the_pr_is_noticed_on_the_next_tick(w):
    number = _in_review(w)
    old = _reviewer(w, number)
    _steady(w, number, 60)
    new = w.commit(f"work/{w.order()['cluster_id']}/{TID}", {"one.txt": "1b\n"})
    w.gh.set_checks(new, {"ci": "SUCCESS"})
    before = _views(w, number)
    w.tick(advance=2)
    assert _views(w, number) > before
    assert _take_reads(w).get("head-moved") == 1
    # the new head is not the reviewed one: a fresh review for it
    assert w.pr_row(number)["head_sha"] == new
    assert w.pr_row(number)["reviewer_session_id"] != old


# -- C: an order still limited consumes no re-drive; nor does a refused start ------------------


def _end(w: World, sid: str) -> None:
    with db.write(w.conn):
        machines.move_session(w.conn, sid, "working", "ended")


def test_an_ended_reviewer_on_a_limited_order_is_not_replaced_until_the_limit_passes(w):
    number = _in_review(w)
    old = _reviewer(w, number)
    until = w.now + 600
    with db.write(w.conn):
        qs.put(w.conn, adapter.limit_key(OID), {"code": "usage_limit", "at": w.now,
                                                "until": until, "attempts": 1})
    _end(w, old)
    for _ in range(5):
        w.tick(advance=60)
    assert _redrives(w) == [] and w.sessions.reviewers(number) == [w.pr_row(number)["head_sha"]]
    assert _reviewer(w, number) == old
    w.now = until + 1
    w.tick()
    [r] = _redrives(w)
    assert (r["action"], r["session_id"], r["redrives"]) == ("respawned", old, 1)
    assert _reviewer(w, number) != old


def test_a_refused_start_consumes_no_re_drive(w):
    number = _in_review(w)
    old = _reviewer(w, number)
    _end(w, old)
    w.sessions.spawn = False  # the start is refused (None)
    for _ in range(3):
        w.tick(advance=2)
    assert _redrives(w) == []
    assert w.pr_row(number)["reviewer_session_id"] is None
    assert int(redrive.record(w.conn, OID, number).get("n") or 0) == 0
    w.sessions.spawn = True
    w.tick(advance=2)
    [r] = _redrives(w)  # counted once, when the replacement started
    assert (r["action"], r["session_id"], r["redrives"]) == ("respawned", old, 1)
    assert _reviewer(w, number) != old


# -- E: no reset time, no Claude id ------------------------------------------------------------


def test_a_reviewer_with_no_id_and_no_reset_time_is_replaced_after_the_idle_rule(w, tmp_path):
    """Its turn ended on the usage limit with no parseable reset, it has no Claude id (so the
    error stage never pauses the order for it), and the order is not limited: it used to wait
    forever. It is replaced (never woken) once the normal idle threshold passed"""
    number = _in_review(w)
    old = _reviewer(w, number)
    transcript = tmp_path / "reviewer.jsonl"
    transcript.write_text(json.dumps({
        "type": "assistant", "isApiErrorMessage": True, "apiError": "usage_limit_reached",
        "apiErrorParams": {"rate_limit_info": {"status": "rejected"},
                           "plan_limit_line": "You've hit your 5-hour limit"},
        "message": {"id": "msg_x", "model": "<synthetic>",
                    "content": [{"type": "text", "text": "limit"}]}}) + "\n")
    with db.write(w.conn):
        machines.move_session(w.conn, old, "working", "idle")
        w.conn.execute("UPDATE sessions SET last_turn_at = ?, transcript_path = ?,"
                       " claude_session_id = NULL WHERE session_id = ?",
                       (w.now, str(transcript), old))
    w.tick(advance=redrive.REVIEWER_IDLE_S - 60)
    assert _redrives(w) == []
    w.tick(advance=120)
    [r] = _redrives(w)
    assert (r["action"], r["reason"], r["session_id"]) == ("respawned", "usage_limit", old)
    assert _reviewer(w, number) != old
    assert w.messages(old) == []  # replaced, never woken by mail
