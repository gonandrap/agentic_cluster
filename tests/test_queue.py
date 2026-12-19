"""The merge queue on a local bare remote and the fake `gh` (design 3.10, step 12)"""

import sqlite3
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

import pytest
from gitfix import git
from queue_fix import (
    BRANCH,
    CID,
    DEFAULT,
    OID,
    REPO,
    USER_DESK,
    World,
    complete,
    contains,
    default_branch_violations,
    parents,
    pr_number,
    qs,
    world,
)

from cluster import db, graph, machines, mainsync, questions, queue

W = f"work/{CID}"


@pytest.fixture(autouse=True)
def _default_branch_untouched(fake_gh):
    """After every test here: nothing the cluster ran merged, closed, re-based or wrote via the
    API against the default branch (from the fake gh's call log)"""
    yield
    assert default_branch_violations(fake_gh) == []


@pytest.fixture
def w(conn, tmp_path, fake_gh) -> World:
    return world(conn, tmp_path, fake_gh)


def merges(w: World) -> list[list[str]]:
    return w.gh.merge_calls()


def num(argv: list[str]) -> str:
    """The PR number of a `pr <verb>` call, wherever `--repo` sits"""
    rest = argv[2:]
    if "--repo" in rest:
        i = rest.index("--repo")
        rest = rest[:i] + rest[i + 2:]
    return next(a for a in rest if a.isdigit())


# -- the happy path and ordering ----------------------------------------------------------------


def test_two_independent_prs_merge_in_delivery_order(w):
    one = w.work("t-00000001", {"one.txt": "1\n"})
    two = w.work("t-00000002", {"two.txt": "2\n"})
    r = w.tick()
    assert r.waiting["t-00000001"].startswith("CI on")  # no check reported: not green
    w.drive(w.integrated("t-00000001", "t-00000002"))
    integrated = w.events("integrated")
    assert [(e["task_id"], e["pr"], e["method"]) for e in integrated] == [
        ("t-00000001", one, "squash"), ("t-00000002", two, "squash")]
    tip = w.head(BRANCH)
    assert tip == integrated[-1]["merge_sha"]
    files = subprocess.run(["git", "--git-dir", str(w.bare), "ls-tree", "--name-only", tip],
                           capture_output=True, text=True).stdout.split()
    assert {"one.txt", "two.txt"} <= set(files)
    # every merge matched the verified head; the second PR was brought up to date first
    assert all("--match-head-commit" in m for m in merges(w)) and len(merges(w)) == 2
    assert any(c["argv"][:2] == ["pr", "update-branch"] and num(c["argv"]) == str(two)
               for c in w.gh.calls())
    # remote task branches gone, workers kept resting for a reopen, lead told, prs mirrored
    assert w.head(f"{W}/t-00000001") is None and w.head(f"{W}/t-00000002") is None
    assert {r["state"] for r in w.conn.execute(
        "SELECT state FROM sessions WHERE role = 'worker'")} == {"idle"}
    assert sum("integrated" in m for m in w.messages()) == 2
    assert w.pr_row(one)["state"] == "merged" and w.pr_row(two)["merge_sha"] == tip
    # repeated ticks change nothing
    before = len(w.gh.calls())
    w.tick()
    assert len(merges(w)) == 2 and len(w.events("integrated")) == 2
    assert not any(c["argv"][:2] == ["pr", "merge"] for c in w.gh.calls()[before:])


def test_first_ready_skips_a_blocked_head(w):
    w.add_task("t-00000000")  # still running: not integrated
    blocked = w.work("t-00000001", {"one.txt": "1\n"})
    w.work("t-00000002", {"two.txt": "2\n"})
    with db.write(w.conn):
        graph.add_edge(w.conn, kind="declared", from_type="task", from_id="t-00000001",
                       to_type="task", to_id="t-00000000")
    w.drive(w.integrated("t-00000002"))
    assert w.task("t-00000001")["state"] == "in_queue"
    assert "to integrate" in w.results[-1].waiting["t-00000001"]
    assert all(num(m) != str(blocked) for m in merges(w))


def test_same_file_second_is_synced_retested_and_merged_after(w):
    base = "".join(f"line {i}\n" for i in range(20))
    w.commit(DEFAULT, {"shared.txt": base})
    w.commit(BRANCH, {"shared.txt": base})
    one = w.work("t-00000001", {"shared.txt": base.replace("line 1\n", "line one\n")})
    two = w.work("t-00000002", {"shared.txt": base.replace("line 18\n", "line eighteen\n")})
    old_head = w.green(two)
    w.drive(w.integrated("t-00000001"))
    assert w.task("t-00000002")["state"] == "in_queue"
    w.tick()  # taken: synced onto the new integration head; the old green does not count
    new_head = w.pr(two)["headRefOid"]
    assert new_head != old_head
    w.tick()
    assert w.pr_row(two)["verified_sha"] == new_head and w.pr_row(two)["ci_state"] == "pending"
    w.drive(w.integrated("t-00000002"))
    text = subprocess.run(["git", "--git-dir", str(w.bare), "show", f"{BRANCH}:shared.txt"],
                          capture_output=True, text=True).stdout
    assert "line one" in text and "line eighteen" in text
    assert [num(m) for m in merges(w)] == [str(one), str(two)]
    assert "--match-head-commit" in merges(w)[1] and new_head in merges(w)[1]


def test_sync_conflict_goes_to_repair_with_the_file_list(w):
    w.commit(BRANCH, {"shared.txt": "base\n"})
    w.work("t-00000001", {"shared.txt": "left\n"})
    two = w.work("t-00000002", {"shared.txt": "right\n"})
    w.drive(w.integrated("t-00000001"))
    w.drive(lambda: w.task("t-00000002")["state"] == "repair")
    assert w.task("t-00000002")["reason"] == "sync_conflict"
    [needs] = w.events("needs_repair")
    assert needs == {"task_id": "t-00000002", "pr": two, "cause": "sync_conflict",
                     "repairer_session_id": "s-w00000002"}
    assert "shared.txt" in w.messages("s-w00000002")[-1]
    assert len(merges(w)) == 1


def test_semantic_conflict_red_after_sync_goes_to_repair_and_the_queue_moves_on(
        conn, tmp_path, fake_gh):
    check = f"{sys.executable} -c 'import caller'"
    w = world(conn, tmp_path, fake_gh, ci_checks=[], test_cmd=check,
              files={"api.py": "def old():\n    return 1\n", "caller.py": "import api\n"})
    w.work("t-00000001", {"api.py": "def new():\n    return 1\n"})
    two = w.work("t-00000002", {"caller.py": "from api import old\n"})
    w.work("t-00000003", {"other.txt": "x\n"})
    w.drive(w.integrated("t-00000001", "t-00000003"), green=False)
    assert w.task("t-00000002")["state"] == "repair"
    assert w.task("t-00000002")["reason"] == "ci_red"
    assert "test command red" in w.messages("s-w00000002")[-1]
    assert all(num(m) != str(two) for m in merges(w))


def test_ci_timeout_pauses_the_pr_tells_the_lead_once_and_retries_on_new_activity(
        conn, tmp_path, fake_gh):
    w = world(conn, tmp_path, fake_gh, ci_timeout_min=1)
    one = w.work("t-00000001", {"one.txt": "1\n"})
    w.tick()
    assert w.task("t-00000001")["state"] == "in_queue"
    w.tick(advance=90)
    assert w.task("t-00000001")["state"] == "in_queue"  # paused, not sent to repair
    assert w.messages("s-w00000001") == []
    told = [m for m in w.messages() if "CI timed out" in m]
    assert len(told) == 1 and "no green result within 1 min" in told[0]
    # the queue moves on meanwhile
    two = w.work("t-00000002", {"two.txt": "2\n"})
    for _ in range(25):  # only t2's heads turn green: t1's CI shows no activity
        if w.task("t-00000002")["state"] == "integrated":
            break
        w.green(two)
        w.approve(two)
        w.tick()
    assert w.task("t-00000002")["state"] == "integrated"
    for _ in range(3):
        w.tick(advance=120)
    assert len([m for m in w.messages() if "CI timed out" in m]) == 1
    assert w.task("t-00000001")["state"] == "in_queue"
    assert "waiting for new CI activity" in w.results[-1].waiting["t-00000001"]
    # new CI activity: unpaused, verified with a fresh deadline, merged
    w.green(one)
    w.tick(advance=queue.PAUSE_RECHECK_S + 1)  # a paused PR is re-read once a minute
    assert "unpaused" in " ".join(w.results[-1].actions)
    w.drive(w.integrated("t-00000001"))


def _client_questions(w: World) -> list[sqlite3.Row]:
    return w.conn.execute("SELECT * FROM questions WHERE order_id = ? AND owner = 'client'"
                          " ORDER BY created_at, rowid", (OID,)).fetchall()


def _answer(w: World, qid: str, text: str) -> None:
    with db.write(w.conn):
        assert questions.apply_answer(w.conn, qid, text, "client", w.now)["ok"]


def _two_checks(conn, tmp_path, fake_gh) -> World:
    return world(conn, tmp_path, fake_gh, ci_checks=["ci", "docs"])


def _asked(w: World, number: int) -> sqlite3.Row:
    """`docs` never starts on PR `number` while `ci` passes: the client is asked; the question"""
    w.gh.set_checks(w.pr(number)["headRefOid"], {"ci": "SUCCESS"})
    w.tick()
    w.tick(advance=60 * queue.DEFAULT_CI_ABSENT_MIN + 1)
    return _client_questions(w)[-1]


def test_a_required_check_that_never_starts_is_reported_once_and_skip_check_drops_it_there(
        conn, tmp_path, fake_gh):
    w = _two_checks(conn, tmp_path, fake_gh)
    one = w.work("t-00000001", {"one.txt": "1\n"})
    head = w.pr(one)["headRefOid"]
    w.gh.set_checks(head, {"ci": "SUCCESS"})
    w.tick()
    w.tick(advance=60)  # no run at all yet, but within ci_absent_minutes: plain pending
    assert w.events("ci_not_reported") == [] and _client_questions(w) == []
    w.tick(advance=60 * queue.DEFAULT_CI_ABSENT_MIN)
    [ev] = w.events("ci_not_reported")
    assert (ev["pr"], ev["check"], ev["task_id"], ev["head_sha"]) == (
        one, "docs", "t-00000001", head)
    [q] = _client_questions(w)
    assert q["question_id"] == ev["question_id"] and "skip-check" in q["text"]
    assert "never started" in w.results[-1].waiting["t-00000001"]
    told = [m for m in w.messages() if "never started" in m]
    assert len(told) == 1
    for _ in range(3):  # once per PR, head and check
        w.tick(advance=60)
    assert len(w.events("ci_not_reported")) == 1 and len(_client_questions(w)) == 1
    assert len([m for m in w.messages() if "never started" in m]) == 1
    _answer(w, q["question_id"], "  Skip-Check \n")  # trimmed, any case
    w.tick()
    [skip] = queue.skipped_checks(w.conn, OID)
    assert (skip["pr"], skip["sha"], skip["check"], skip["by"]) == (one, head, "docs", "client")
    [ev] = w.events("ci_check_skipped")
    assert ev == {"pr": one, "head_sha": head, "check": "docs", "by": "client"}
    assert any("is not required on PR" in m for m in w.messages())
    w.drive(w.integrated("t-00000001"))  # merged on `ci` alone, `docs` never ran
    # the final PR's body says what was skipped
    complete(w)
    w.tick()
    body = w.pr(w.order()["main_pr"])["body"]
    assert f"check docs was skipped by the owner on PR {one}" in body


def test_skip_check_is_refused_when_it_would_drop_the_last_required_check(w):
    one = w.work("t-00000001", {"one.txt": "1\n"})
    w.tick()
    w.tick(advance=60 * queue.DEFAULT_CI_ABSENT_MIN + 1)
    [q] = _client_questions(w)
    _answer(w, q["question_id"], "skip-check")
    w.tick()
    assert queue.skipped_checks(w.conn, OID) == [] and w.events("ci_check_skipped") == []
    again = _client_questions(w)
    assert len(again) == 2 and again[1]["state"] == "open"
    assert "refused" in again[1]["text"] and "only required check" in again[1]["text"]
    assert any("was refused" in m for m in w.messages())
    w.tick(advance=60)
    assert w.task("t-00000001")["state"] == "in_queue"
    assert "never started" in w.results[-1].waiting["t-00000001"]
    assert all(num(m) != str(one) for m in merges(w))


def test_skip_check_is_refused_while_no_other_required_check_passed(conn, tmp_path, fake_gh):
    w = _two_checks(conn, tmp_path, fake_gh)
    one = w.work("t-00000001", {"one.txt": "1\n"})
    w.tick()
    w.tick(advance=60 * queue.DEFAULT_CI_ABSENT_MIN + 1)  # no check at all: both asked
    [q] = [q for q in _client_questions(w) if "'docs'" in q["text"]]
    w.gh.set_checks(w.pr(one)["headRefOid"], {"ci": "IN_PROGRESS"})  # `ci` runs, not passed
    _answer(w, q["question_id"], "skip-check")
    w.tick()
    assert queue.skipped_checks(w.conn, OID) == []
    assert "has passed on that head yet" in _client_questions(w)[-1]["text"]


def test_only_the_exact_answer_skips_and_the_reply_names_the_two_understood(
        conn, tmp_path, fake_gh):
    from cluster import client_commands

    w = _two_checks(conn, tmp_path, fake_gh)
    w.work("t-00000001", {"one.txt": "1\n"})
    q = _asked(w, int(w.task("t-00000001")["pr"]))
    out = client_commands.answer(w.conn, q["question_id"], "skip? no, wait for it", "c-ans1",
                                 now=w.now)
    assert "`wait` and `skip-check`" in out["note"]
    w.tick()
    assert queue.skipped_checks(w.conn, OID) == [] and w.events("ci_check_skipped") == []
    told = [m for m in w.messages() if "not understood" in m]
    assert len(told) == 1 and "`wait` and `skip-check`" in told[0]


def test_skip_check_after_an_interim_wait_is_handled_as_a_first_answer(conn, tmp_path,
                                                                       fake_gh):
    """Review of PR 30: `wait`, then a `skip-check` follow-up was only mailed to the lead, who
    cannot skip a check, so the queue waited the full CI timeout"""
    from cluster import client_commands

    w = _two_checks(conn, tmp_path, fake_gh)
    one = w.work("t-00000001", {"one.txt": "1\n"})
    q = _asked(w, one)
    head = w.pr(one)["headRefOid"]
    assert client_commands.answer(w.conn, q["question_id"], "wait", "c-w", now=w.now)["ok"]
    w.tick()
    assert queue.skipped_checks(w.conn, OID) == []
    out = client_commands.answer(w.conn, q["question_id"], "skip-check", "c-s", now=w.now)
    assert out["ok"] and out["follow_up"] and "skip-check" in out["ci"]
    assert "message_id" not in out  # not mail: the queue acts on it
    w.tick()
    [skip] = queue.skipped_checks(w.conn, OID)
    assert (skip["pr"], skip["sha"], skip["check"]) == (one, head, "docs")
    assert len(w.events("ci_check_skipped")) == 1
    w.drive(w.integrated("t-00000001"))


def test_skip_check_after_wait_keeps_the_narrow_rules(w):
    from cluster import client_commands

    w.work("t-00000001", {"one.txt": "1\n"})
    w.tick()
    w.tick(advance=60 * queue.DEFAULT_CI_ABSENT_MIN + 1)
    [q] = _client_questions(w)
    client_commands.answer(w.conn, q["question_id"], "wait", "c-w", now=w.now)
    w.tick()
    out = client_commands.answer(w.conn, q["question_id"], "skip-check", "c-s", now=w.now)
    assert out["ok"] and "ci" in out
    w.tick()
    assert queue.skipped_checks(w.conn, OID) == [] and w.events("ci_check_skipped") == []
    again = _client_questions(w)
    assert len(again) == 2 and "only required check" in again[1]["text"]
    assert w.task("t-00000001")["state"] == "in_queue"


def test_a_skip_on_one_pr_does_not_cover_another_prs_red_check(conn, tmp_path, fake_gh):
    w = _two_checks(conn, tmp_path, fake_gh)
    one = w.work("t-00000001", {"one.txt": "1\n"})
    q = _asked(w, one)
    _answer(w, q["question_id"], "skip-check")
    w.drive(w.integrated("t-00000001"))
    two = w.work("t-00000002", {"two.txt": "2\n"})
    for _ in range(4):  # synced onto the new integration head, then red there
        w.gh.set_checks(w.pr(two)["headRefOid"], {"ci": "FAILURE"})
        w.tick()
    assert (w.task("t-00000002")["state"], w.task("t-00000002")["reason"]) == (
        "repair", "ci_red")
    assert all(num(m) != str(two) for m in merges(w))


def test_a_run_that_appears_after_a_skip_and_fails_blocks_the_pr(conn, tmp_path, fake_gh):
    w = _two_checks(conn, tmp_path, fake_gh)
    one = w.work("t-00000001", {"one.txt": "1\n"})
    head = w.pr(one)["headRefOid"]
    q = _asked(w, one)
    _answer(w, q["question_id"], "skip-check")
    w.tick()
    assert w.pr_row(one)["review_state"] == "assigned"  # green on `ci` alone: in review
    w.gh.set_checks(head, {"ci": "SUCCESS", "docs": "FAILURE"})
    # while the review is pending, the same head's checks are read once per interval
    w.tick(advance=queue.REVIEW_POLL_S)
    assert (w.task("t-00000001")["state"], w.task("t-00000001")["reason"]) == (
        "repair", "ci_red")
    assert "docs" in w.messages("s-w00000001")[-1]


def test_a_new_head_after_a_skip_is_asked_again(conn, tmp_path, fake_gh):
    w = _two_checks(conn, tmp_path, fake_gh)
    one = w.work("t-00000001", {"one.txt": "1\n"})
    q = _asked(w, one)
    _answer(w, q["question_id"], "skip-check")
    w.tick()
    new = w.commit(f"{W}/t-00000001", {"one.txt": "1b\n"})
    w.gh.set_checks(new, {"ci": "SUCCESS"})
    w.tick()
    w.tick(advance=60 * queue.DEFAULT_CI_ABSENT_MIN + 1)
    asked = w.events("ci_not_reported")
    assert [e["head_sha"] for e in asked][-1] == new and len(asked) == 2
    assert w.task("t-00000001")["state"] == "in_queue"
    assert all(num(m) != str(one) for m in merges(w))


def test_a_head_commit_that_disables_ci_is_red_and_never_asked(w):
    branch = w.add_task("t-00000001")
    w.commit(branch, {"one.txt": "1\n"}, start=BRANCH, message="t1\n\n[skip ci]")
    one = w.open_pr(branch, title="t1")
    w.deliver("t-00000001", one)
    w.tick()
    assert (w.task("t-00000001")["state"], w.task("t-00000001")["reason"]) == (
        "repair", "ci_red")
    assert "disables CI ([skip ci])" in w.messages("s-w00000001")[-1]
    assert "without the marker" in w.messages("s-w00000001")[-1]
    w.tick(advance=60 * queue.DEFAULT_CI_ABSENT_MIN + 1)
    assert w.events("ci_not_reported") == [] and _client_questions(w) == []


def test_an_absent_check_while_others_run_is_ci_running_not_never_started(
        conn, tmp_path, fake_gh):
    """The client was asked "never started ... after 5 min" four times while `ci` (an aggregate
    job that appears only once the shards finish) had been running 45 min: a required check not
    reported while other checks of the head are queued or in progress is CI running"""
    w = world(conn, tmp_path, fake_gh, ci_checks=["ci"], ci_timeout_min=60)
    one = w.work("t-00000001", {"one.txt": "1\n"})
    head = w.pr(one)["headRefOid"]
    w.gh.set_checks(head, {"lint": "SUCCESS", "test (1)": "IN_PROGRESS",
                           "test (2)": "QUEUED"})
    w.tick()
    for _ in range(4):
        w.tick(advance=60 * 6)
    assert w.events("ci_not_reported") == [] and _client_questions(w) == []
    assert not any("never started" in m for m in w.messages())
    why = w.results[-1].waiting["t-00000001"]
    assert why.startswith(f"CI running on {qs.short(head)} for 24 min")
    assert "still running: test (1), test (2)" in why and "not reported yet: ci" in why
    assert "never started" not in why
    # the shards finish, `ci` appears and passes: merged, never asked
    w.gh.set_checks(head, {"lint": "SUCCESS", "test (1)": "SUCCESS", "test (2)": "SUCCESS",
                           "ci": "SUCCESS"})
    w.drive(w.integrated("t-00000001"))
    assert w.events("ci_not_reported") == [] and _client_questions(w) == []


def test_no_check_at_all_is_still_reported_once_with_the_real_elapsed_time(w):
    one = w.work("t-00000001", {"one.txt": "1\n"})
    w.tick()
    w.tick(advance=60 * 4)
    assert w.events("ci_not_reported") == []
    w.tick(advance=60 * 3)  # 7 min with no check of any kind
    [ev] = w.events("ci_not_reported")
    assert (ev["pr"], ev["check"]) == (one, "ci")
    [q] = _client_questions(w)
    assert "no check of any kind has reported on it in 7 min" in q["text"]
    assert "path filters or workflow triggers?" in q["text"].lower()
    for _ in range(3):
        w.tick(advance=60)
    assert len(w.events("ci_not_reported")) == 1 and len(_client_questions(w)) == 1


def test_an_absent_check_after_every_other_finished_is_reported_and_wait_keeps_the_timeout(
        conn, tmp_path, fake_gh):
    w = world(conn, tmp_path, fake_gh, ci_checks=["ci", "docs"], ci_timeout_min=20)
    one = w.work("t-00000001", {"one.txt": "1\n"})
    head = w.pr(one)["headRefOid"]
    w.gh.set_checks(head, {"ci": "IN_PROGRESS"})
    w.tick()
    w.tick(advance=60 * 6)  # `ci` still runs: `docs` is not yet "never started"
    assert w.events("ci_not_reported") == []
    w.gh.set_checks(head, {"ci": "SUCCESS"})  # every other check finished
    w.tick()
    w.tick(advance=60 * 3)
    assert w.events("ci_not_reported") == []  # measured from when the others finished
    w.tick(advance=60 * 2 + 1)
    [ev] = w.events("ci_not_reported")
    assert ev["check"] == "docs"
    [q] = _client_questions(w)
    assert "every other check on it finished (ci) 5 min ago and it never appeared" in q["text"]
    _answer(w, q["question_id"], "wait")
    w.tick()
    assert queue.skipped_checks(w.conn, OID) == []
    assert any("wait: the queue keeps waiting" in m for m in w.messages())
    w.tick(advance=60 * 10)  # past ci_timeout: paused as before
    [told] = [m for m in w.messages() if "CI timed out" in m]
    assert "no green result within 20 min" in told and "docs never reported" in told
    assert len(w.events("ci_not_reported")) == 1


def test_a_run_past_ci_timeout_still_times_out_with_its_real_running_time(
        conn, tmp_path, fake_gh):
    w = world(conn, tmp_path, fake_gh, ci_checks=["ci"], ci_timeout_min=20)
    one = w.work("t-00000001", {"one.txt": "1\n"})
    w.gh.set_checks(w.pr(one)["headRefOid"], {"test (1)": "IN_PROGRESS"})
    w.tick()
    w.tick(advance=60 * 10)
    assert "CI running" in w.results[-1].waiting["t-00000001"]
    w.tick(advance=60 * 11)
    assert w.task("t-00000001")["state"] == "in_queue"  # paused, not sent to repair
    [told] = [m for m in w.messages() if "CI timed out" in m]
    assert "no green result within 20 min" in told
    assert "CI has been running for 21 min, still running: test (1)" in told
    assert w.events("ci_not_reported") == [] and _client_questions(w) == []


def test_red_check_and_failed_review_go_to_repair(w):
    one = w.work("t-00000001", {"one.txt": "1\n"})
    w.gh.set_checks(w.pr(one)["headRefOid"], {"ci": "FAILURE"})
    w.tick()
    assert w.task("t-00000001")["reason"] == "ci_red"
    w.deliver("t-00000001", one)  # repaired (nothing changed) and delivered again
    w.green(one)
    w.tick()
    assert w.pr_row(one)["review_state"] == "assigned"
    w.approve(one, "fail")
    w.tick()
    assert w.task("t-00000001")["reason"] == "review_fail"
    assert "fail: notes" in w.messages("s-w00000001")[-1]
    assert merges(w) == []


def test_a_gone_worker_is_replaced_by_an_integrator_on_the_prs_own_branch(w):
    one = w.work("t-00000001", {"one.txt": "1\n"}, worker=False)
    w.gh.set_checks(w.pr(one)["headRefOid"], {"ci": "FAILURE"})
    w.tick()
    [call] = [c for c in w.sessions.calls if c[0] == "integrator"]
    assert call[1:3] == ("t-00000001", f"{W}/t-00000001")
    [needs] = w.events("needs_repair")
    assert needs["cause"] == "ci_red" and needs["repairer_session_id"].startswith("s-")
    w.tick()  # the integrator is alive: not spawned twice
    assert len([c for c in w.sessions.calls if c[0] == "integrator"]) == 1


# -- what blocks a merge ------------------------------------------------------------------------


def test_head_moved_after_ci_is_refused_by_match_head_and_reverified(w, monkeypatch):
    one = w.work("t-00000001", {"one.txt": "1\n"})
    pushed = {}

    def author_pushes(name):
        if name == "queue.merge" and not pushed:
            pushed["sha"] = w.commit(f"{W}/t-00000001", {"late.txt": "late\n"})

    monkeypatch.setattr(qs, "HOOK", author_pushes)
    w.drive(lambda: bool(pushed))
    w.tick()
    assert w.task("t-00000001")["state"] == "in_queue"
    refused = merges(w)[0]
    assert refused[refused.index("--match-head-commit") + 1] != pushed["sha"]
    assert w.pr(one)["state"] == "OPEN"
    w.drive(w.integrated("t-00000001"))
    last = merges(w)[-1]
    assert last[last.index("--match-head-commit") + 1] == pushed["sha"]
    assert len(w.sessions.reviewers(one)) == 2  # the author's new head gets a fresh review


def test_base_change_blocks_the_merge(w, monkeypatch):
    one = w.work("t-00000001", {"one.txt": "1\n"})

    def edit_base(name):
        if name == "queue.merge":
            pytest.fail("merge attempted after the base changed")

    w.drive(lambda: w.pr_row(one) is not None and w.pr_row(one)["review_state"] == "assigned",
            approve=False)
    desk = w.tmp / USER_DESK  # someone else re-bases it, not the cluster
    desk.mkdir()
    subprocess.run(["gh", "pr", "edit", str(one), "--repo", REPO, "--base", DEFAULT],
                   check=True, capture_output=True, cwd=desk)
    w.approve(one)
    monkeypatch.setattr(qs, "HOOK", edit_base)
    w.tick()
    assert w.task("t-00000001")["state"] == "repair"
    assert w.task("t-00000001")["reason"] == "bad_pr"
    assert merges(w) == []


def test_a_pr_against_the_default_branch_is_refused_and_flagged(w):
    w.work("t-00000001", {"one.txt": "1\n"}, base=DEFAULT)
    w.drive(lambda: w.task("t-00000001")["state"] == "repair")
    assert w.task("t-00000001")["reason"] == "bad_pr"
    [needs] = w.events("needs_repair")
    assert needs["cause"] == "bad_pr"
    assert any("default branch" in m for m in w.messages())
    assert merges(w) == []
    assert w.head(DEFAULT) == w.head(BRANCH)  # nothing reached either branch


def test_a_pr_from_another_branch_is_refused(w):
    w.add_task("t-00000001")
    w.commit(f"{W}/t-00000009", {"x.txt": "x\n"}, start=BRANCH)
    number = w.open_pr(f"{W}/t-00000009")
    w.deliver("t-00000001", number)
    w.tick()
    assert w.task("t-00000001")["reason"] == "bad_pr"
    assert "not the task's branch" in w.messages("s-w00000001")[-1]


# -- merge methods ------------------------------------------------------------------------------


def test_squash_only_repository_squashes(w):
    w.gh.set_merge_methods(REPO, squash=True, merge=False, rebase=False)
    w.work("t-00000001", {"one.txt": "1\n"})
    w.drive(w.integrated("t-00000001"))
    assert "--squash" in merges(w)[0] and "--merge" not in merges(w)[0]
    assert len(parents(w.bare, BRANCH)) == 1


def test_merge_commit_only_repository_uses_merge_commits(w):
    w.gh.set_merge_methods(REPO, squash=False, merge=True, rebase=False)
    w.work("t-00000001", {"one.txt": "1\n"})
    w.drive(w.integrated("t-00000001"))
    assert "--merge" in merges(w)[0]
    assert w.events("integrated")[0]["method"] == "merge"
    assert len(parents(w.bare, BRANCH)) == 2


@pytest.mark.parametrize("how", ["configured", "nothing_allowed"])
def test_local_merge_pushed_by_the_supervisor(w, how):
    if how == "configured":
        queue.set_merge_method(w.conn, OID, "local")
    else:
        w.gh.set_merge_methods(REPO, squash=False, merge=False, rebase=False)
    one = w.work("t-00000001", {"one.txt": "1\n"})
    head = w.pr(one)["headRefOid"]
    w.drive(w.integrated("t-00000001"))
    assert merges(w) == []
    [ev] = w.events("integrated")
    assert ev["method"] == "local" and ev["merge_sha"] == w.head(BRANCH)
    assert parents(w.bare, BRANCH)[1] == head
    assert w.pr(one)["state"] == "MERGED"  # GitHub marks it merged once its head is in


def test_merge_method_is_validated(w):
    with pytest.raises(Exception, match="bad_args"):
        queue.set_merge_method(w.conn, OID, "rebase")
    assert queue.merge_method(w.conn, OID) == "auto"


# -- crash safety and concurrency ---------------------------------------------------------------


class Crash(Exception):
    pass


POINTS = ["queue.update_branch", "queue.update_branch.done", "queue.merge", "queue.merged",
          "queue.recorded", "queue.delete_branch"]


@pytest.mark.parametrize("method", ["squash", "local"])
@pytest.mark.parametrize("point", POINTS)
def test_a_crash_at_any_external_action_is_finished_by_the_next_tick(w, monkeypatch, point,
                                                                      method):
    queue.set_merge_method(w.conn, OID, method)
    one = w.work("t-00000001", {"one.txt": "1\n"})
    two = w.work("t-00000002", {"two.txt": "2\n"})
    fired = []

    def crash(name):
        # crash at the second PR's step where there is one (it is the one synced)
        if name == point and not fired and (w.task("t-00000001")["state"] == "integrated"
                                            or point not in POINTS[:2]):
            fired.append(name)
            raise Crash(name)

    monkeypatch.setattr(qs, "HOOK", crash)
    for _ in range(30):
        if w.integrated("t-00000001", "t-00000002")():
            break
        for p in w.gh.prs(REPO):
            if p["state"] == "OPEN" and p["headRefOid"]:
                w.gh.set_checks(p["headRefOid"], {"ci": "SUCCESS"})
        for n in (one, two):
            if w.pr_row(n) is not None:
                w.approve(n)
        try:
            w.tick(advance=60)  # past an unfinished update-branch's grace
        except Crash:
            pass
    assert fired == [point]
    assert w.integrated("t-00000001", "t-00000002")()
    assert len(w.events("integrated")) == 2
    assert [p["state"] for p in w.gh.prs(REPO)] == ["MERGED", "MERGED"]
    succeeded = [m for m in merges(w)]
    assert len(succeeded) == (2 if method == "squash" else 0)
    assert w.head(f"{W}/t-00000001") is None and w.head(f"{W}/t-00000002") is None
    # one commit per PR on the integration branch, nothing doubled
    count = subprocess.run(["git", "--git-dir", str(w.bare), "rev-list", "--count",
                            "--first-parent", BRANCH], capture_output=True,
                           text=True).stdout.strip()
    assert int(count) == 3


def test_two_ticks_at_once_merge_once(w, cluster_home):
    w.work("t-00000001", {"one.txt": "1\n"})
    w.drive(lambda: w.pr_row(1) is not None and w.pr_row(1)["review_state"] == "pass")
    w.green(1)
    barrier = threading.Barrier(2)
    out, errors = [], []

    def one_tick():
        c = db.connect()
        try:
            barrier.wait()
            out.append(queue.tick(c, OID, sessions=w.sessions, now=w.now + 5))
        except Exception as exc:  # pragma: no cover - reported below
            errors.append(exc)
        finally:
            c.close()

    threads = [threading.Thread(target=one_tick) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    w.tick(advance=10)
    assert len(merges(w)) == 1 and len(w.events("integrated")) == 1


def test_a_lease_held_by_a_dead_owner_expires(w):
    assert qs.claim(w.conn, OID, "dead", now=w.now)
    assert queue.tick(w.conn, OID, sessions=w.sessions, now=w.now + 1).busy
    assert not queue.tick(w.conn, OID, sessions=w.sessions,
                          now=w.now + qs.CLAIM_LEASE_S + 1).busy


# -- the default branch into the integration branch ---------------------------------------------


def test_start_records_the_synced_default_branch(w):
    w.tick()
    assert w.order()["synced_main_sha"] == w.head(DEFAULT)
    assert w.events("synced") == [{"main_sha": w.head(DEFAULT), "cluster_sha": w.head(BRANCH)}]
    w.tick()
    assert len(w.events("synced")) == 1


def test_pinned_base_sha_is_not_auto_synced_on_first_running_tick(w):
    """Decision E3: an order cut at pinned `base_sha` stays on `base_sha` while `running`
    even if `origin/<default>` moved ahead before its first tick; `finishing` still syncs"""
    pinned = w.head(BRANCH)
    assert pinned is not None
    with db.write(w.conn):
        w.conn.execute("UPDATE orders SET base_sha = ? WHERE order_id = ?", (pinned, OID))
    moved = w.commit(DEFAULT, {"moved.txt": "later on default\n"})
    assert moved != pinned
    assert w.order()["synced_main_sha"] is None

    w.tick()
    assert w.head(BRANCH) == pinned
    assert w.order()["synced_main_sha"] is None
    assert not (w.clone / "moved.txt").exists()

    # In `finishing`, `sync_main(force=True)` merges the moved default branch for mergeability
    w.work("t-00000001", {"work.txt": "arm work\n"})
    w.drive(w.integrated("t-00000001"))
    complete(w)
    w.tick()
    assert contains(w.bare, moved, w.head(BRANCH))
    assert w.order()["synced_main_sha"] == moved


def test_default_branch_sync_by_merge_commit(w):
    w.tick()
    w.commit(BRANCH, {"mine.txt": "x\n"})
    moved = w.commit(DEFAULT, {"theirs.txt": "y\n"})
    w.tick()
    assert w.order()["synced_main_sha"] != moved  # running: not synced unasked
    mainsync.request_sync(w.conn, OID, "client sync")
    w.tick()
    tip = w.head(BRANCH)
    assert parents(w.bare, BRANCH)[1] == moved and contains(w.bare, moved, tip)
    assert w.order()["synced_main_sha"] == moved
    assert w.events("synced")[-1] == {"main_sha": moved, "cluster_sha": tip}
    assert w.head(DEFAULT) == moved  # the default branch is never written


def test_default_branch_conflict_lands_through_a_main_sync_task_by_fast_forward(w):
    w.tick()
    w.commit(BRANCH, {"README.md": "cluster side\n"})
    main_sha = w.commit(DEFAULT, {"README.md": "default side\n"})
    mainsync.request_sync(w.conn, OID, "client sync")
    w.tick()
    [task] = w.conn.execute("SELECT * FROM tasks WHERE kind = 'main_sync'").fetchall()
    tid = task["task_id"]
    assert task["state"] == "running"
    [call] = [c for c in w.sessions.calls if c[0] == "integrator"]
    assert "README.md" in call[3]
    assert w.events("needs_repair")[-1]["cause"] == "main_conflict"
    # the integrator merges the default branch on its own branch and delivers
    with tempfile.TemporaryDirectory() as tmp:
        git("clone", "-q", "-b", BRANCH, str(w.bare), tmp)
        git("checkout", "-q", "-b", task["branch"], cwd=tmp)
        git("merge", "-q", f"origin/{DEFAULT}", cwd=tmp, check=False)
        (Path(tmp) / "README.md").write_text("both sides\n")
        git("commit", "-qam", "merge default", cwd=tmp)
        git("push", "-q", "origin", f"HEAD:refs/heads/{task['branch']}", cwd=tmp)
        resolved = git("rev-parse", "HEAD", cwd=tmp).stdout.strip()
    number = w.open_pr(task["branch"])
    w.deliver(tid, number)
    w.drive(w.integrated(tid))
    assert w.head(BRANCH) == resolved
    assert w.events("integrated")[-1]["method"] == "fast_forward"
    assert merges(w) == []  # a fast-forward push, never a GitHub merge
    assert contains(w.bare, main_sha, resolved)
    assert w.order()["synced_main_sha"] == main_sha
    clean = subprocess.run(["git", "--git-dir", str(w.bare), "merge-tree", "--write-tree",
                            DEFAULT, BRANCH], capture_output=True, text=True)
    assert clean.returncode == 0  # the cluster branch now merges cleanly into the default


# -- the PR to the default branch ---------------------------------------------------------------


def _finished_cluster(w: World) -> None:
    w.work("t-00000001", {"one.txt": "1\n"})
    w.drive(w.integrated("t-00000001"))
    complete(w)


def test_the_final_pr_body_lists_the_client_feedback_handled(w):
    w.work("t-00000001", {"one.txt": "1\n"})
    w.drive(w.integrated("t-00000001"))
    complete(w)
    with db.write(w.conn):
        w.conn.execute("UPDATE commands SET args = ? WHERE command_id = 'c-done'",
                       ('{"summary": "s", "feedback_handled": "empty cart: covered by t-2"}',))
    w.tick()
    body = w.pr(w.order()["main_pr"])["body"]
    assert "**Client feedback handled:**\nempty cart: covered by t-2" in body


#: A lead's Markdown summary: a heading a project's CI greps for on its own line, blank lines,
#: a list, a fenced block, `$` and backticks (no apostrophe: the lead single-quotes it)
SUMMARY_MD = ("Delivered the report.\n\n## How to validate in production\n\nRun:\n\n"
              "```bash\necho \"$HOME\" | wc -c\n```\n\n- reads `cluster status`\n"
              "- costs $5\n\n  indented line\nlast line")


def _lead_complete(w: World, typed: str, call: str) -> dict:
    """The lead's Bash call as the shell splits it, through the verb's parser, effect and
    idempotent apply (as `cluster complete` runs it)"""
    import shlex

    from cluster import session_verbs
    from cluster.identity import Caller

    caller = Caller(role="lead", session_id="s-lead", order_id=OID, tool_use_id=call)
    ns = session_verbs._parser("complete").parse_args(shlex.split(typed)[2:])
    name, args, fn = session_verbs._effect(w.conn, caller, "complete", ns, w.now)
    return session_verbs.apply(w.conn, caller, name, args, fn, w.now)


def _last_body_sent(w: World, verb: str) -> str:
    """The body the last `gh pr <verb>` call sent: its `--body-file`, read before any rewrite"""
    [*_, argv] = [c["argv"] for c in w.gh.calls() if c["argv"][:2] == ["pr", verb]]
    [path] = [a.split("=", 1)[1] for a in argv if a.startswith("--body-file=")]
    return Path(path).read_bytes().decode("utf-8")


def test_a_multi_line_summary_reaches_the_final_pr_body_byte_for_byte_on_create_and_update(w):
    """Regression: a flattened body lost a required `## ...` heading. Two real rounds: the
    lead's typed `complete`, the PR created; client review feedback, `running`, the lead's
    second `complete`, the PR edited. Each body sent equals the summary plus its sections"""
    from cluster import client_commands, commands_apply, mailbox

    with db.write(w.conn):
        w.conn.execute("INSERT INTO sessions (session_id, name, order_id, role, state,"
                       " created_at) VALUES ('s-lead', 'lead', ?, 'lead', 'working', 1)", (OID,))
    w.work("t-00000001", {"one.txt": "1\n"})
    w.drive(w.integrated("t-00000001"))
    assert _lead_complete(w, f"cluster complete --summary '{SUMMARY_MD}'", "tu-1")["ok"]
    w.tick()
    footer = (f"\n\n---\nOpened by the cluster for order {OID} ({BRANCH}). The cluster never "
              "merges this PR: you do.")
    number = w.order()["main_pr"]
    assert _last_body_sent(w, "create") == SUMMARY_MD + footer
    assert w.pr(number)["body"] == SUMMARY_MD + footer
    # round two: review feedback sends the order back to the lead
    client_commands.feedback(w.conn, OID, "review", "say more", "c-fb", now=w.now)
    commands_apply.apply_pending(w.conn, w.now)
    assert w.order()["state"] == "running"
    with db.write(w.conn):
        lead = w.conn.execute("SELECT * FROM sessions WHERE session_id = 's-lead'").fetchone()
        mailbox.mark_delivered(w.conn, [m["id"] for m in mailbox.pending_for(w.conn, lead)],
                               "test", w.now)
    w.now += 1
    second = SUMMARY_MD.replace("Delivered the report.", "Round two:\n\n1. fixed\n2. retested")
    typed = f"cluster complete --summary '{second}' --feedback-handled 'more: said'"
    assert _lead_complete(w, typed, "tu-2")["state"] == "finishing"
    w.tick()
    expected = second + "\n\n**Client feedback handled:**\nmore: said" + footer
    assert _last_body_sent(w, "edit") == expected
    assert w.pr(number)["body"] == expected


def _main_merges(w: World) -> list[list[str]]:
    """Every merge attempted on a PR whose base is the default branch"""
    main_numbers = {str(p["number"]) for p in w.gh.prs(REPO) if p["baseRefName"] == DEFAULT}
    return [m for m in merges(w) if num(m) in main_numbers]


def test_final_pr_created_once_resynced_never_merged(w):
    _finished_cluster(w)
    w.tick()
    main = w.order()["main_pr"]
    assert main is not None and w.order()["state"] == "finishing"
    pr = w.pr(main)
    assert pr["baseRefName"] == DEFAULT and pr["headRefName"] == BRANCH
    assert pr["title"] == "The order" and "Summary of the work" in pr["body"]
    w.drive(lambda: w.order()["state"] == "ready_for_main", approve=False)
    [ready] = w.events("ready_for_main")
    assert ready["pr"] == main and ready["head_sha"] == w.head(BRANCH)
    # the default branch moves: re-sync, re-verify, same PR
    moved = w.commit(DEFAULT, {"other.txt": "o\n"})
    w.tick()
    assert w.order()["state"] == "finishing"
    w.tick()
    assert contains(w.bare, moved, w.head(BRANCH))
    w.drive(lambda: w.order()["state"] == "ready_for_main", approve=False)
    assert len(w.events("ready_for_main")) == 2
    creates = [c for c in w.gh.calls() if c["argv"][:2] == ["pr", "create"]
               and f"--base={DEFAULT}" in c["argv"]]
    assert len(creates) == 1
    for _ in range(3):
        w.tick()
    assert w.order()["state"] == "ready_for_main"
    assert _main_merges(w) == []
    assert w.head(DEFAULT) == moved


@pytest.mark.parametrize("how", ["--merge", "--squash"])
def test_the_users_merge_ends_the_order_and_siblings_sync(w, conn, how):
    from rows import order as row_order
    row_order(conn, "o-2", state="running", project="p")
    _finished_cluster(w)
    w.drive(lambda: w.order()["state"] == "ready_for_main", approve=False)
    main = w.order()["main_pr"]
    desk = w.tmp / USER_DESK
    desk.mkdir()
    subprocess.run(["gh", "pr", "merge", str(main), "--repo", REPO, how], check=True,
                   capture_output=True, cwd=desk)  # the user, not the cluster
    w.tick()
    assert w.order()["state"] == "merged"
    [merged] = w.events("merged")
    assert merged["pr"] == main
    assert qs.get(conn, qs.key("o-2", "sync")) is not None
    assert len(_main_merges(w)) == 1  # the user's own call above, nothing from the cluster
    assert all("--repo" in m for m in merges(w))


def test_red_ci_on_the_final_pr_goes_back_to_the_lead(w):
    _finished_cluster(w)
    w.tick()
    main = w.order()["main_pr"]
    w.gh.set_checks(w.pr(main)["headRefOid"], {"ci": "FAILURE"})
    w.tick()
    assert w.order()["state"] == "running" and w.order()["reason"] == "ci_red"
    assert "not green" in w.messages()[-1]


def test_a_red_final_pr_gone_green_while_running_wakes_the_lead_once(w):
    """A repair task's worker re-ran the failed job and it went green, with no change: the
    lead is told (once per head) to cancel what needs no change and complete; nothing moves"""
    _finished_cluster(w)
    w.tick()
    main = w.order()["main_pr"]
    head = w.pr(main)["headRefOid"]
    w.gh.set_checks(head, {"ci": "FAILURE"})
    w.tick()
    w.add_task("t-00000009")  # the lead's repair task, its worker running
    told = len(w.messages())
    w.tick(advance=61)
    assert len(w.messages()) == told  # still red: nothing to say
    w.gh.set_checks(head, {"ci": "PENDING"})
    w.tick(advance=61)
    assert len(w.messages()) == told
    w.gh.set_checks(head, {"ci": "SUCCESS"})
    w.tick(advance=61)
    msgs = w.messages()
    assert len(msgs) == told + 1
    assert f"PR #{main} to {DEFAULT} is green now" in msgs[-1]
    assert "t-00000009" in msgs[-1] and "cluster task cancel" in msgs[-1]
    assert "cluster complete" in msgs[-1]
    views = _final_views(w, main)
    for _ in range(3):
        w.tick(advance=61)
    assert len(w.messages()) == told + 1
    assert _final_views(w, main) == views  # told on this head: GitHub is not asked again
    assert w.order()["state"] == "running" and w.order()["reason"] == "ci_red"
    assert w.task("t-00000009")["state"] == "running"


def _final_views(w, number):
    return len([c for c in w.gh.calls() if c["argv"][:2] == ["pr", "view"]
                and pr_number(c["argv"]) == number])


def _red_final_pr(w):
    _finished_cluster(w)
    w.tick()
    main = w.order()["main_pr"]
    head = w.pr(main)["headRefOid"]
    w.gh.set_checks(head, {"ci": "FAILURE"})
    w.tick()
    assert w.order()["state"] == "running" and w.order()["reason"] == "ci_red"
    assert w.conn.execute("SELECT 1 FROM meta WHERE key = ?",
                          (queue.red_watch_key(OID),)).fetchone()
    return main, head


def _watch(w):
    return qs.get(w.conn, queue.red_watch_key(OID))


@pytest.mark.parametrize("reason", ["client_pause", "usage_limit", "guard_unavailable"])
def test_the_red_watch_survives_a_pause_and_its_resume(w, reason):
    from cluster import commands_apply as capply

    main, head = _red_final_pr(w)
    with db.write(w.conn):
        capply.pause_order(w.conn, w.order(), reason, w.now)
    assert w.order()["state"] == "paused"
    with db.write(w.conn):
        capply.resume_order(w.conn, w.order(), "client_resume", w.now)
    assert w.order()["state"] == "running" and w.order()["reason"] != "ci_red"
    told = len(w.messages())
    w.gh.set_checks(head, {"ci": "SUCCESS"})
    for _ in range(3):
        w.tick(advance=61)
    assert len(w.messages()) == told + 1
    assert f"PR #{main} to {DEFAULT} is green now" in w.messages()[-1]


def test_a_red_final_pr_is_read_once_per_interval_not_per_tick(w):
    main, _head = _red_final_pr(w)
    w.tick()
    before = _final_views(w, main)
    for _ in range(30):  # 30 ticks of 1 s
        w.tick()
    assert _final_views(w, main) - before <= 1


def test_the_red_watch_ends_with_complete_and_with_cancel(w):
    _red_final_pr(w)
    with db.write(w.conn):  # the lead's `complete` again
        machines.move_order(w.conn, OID, "running", "finishing", reason="complete")
    assert _watch(w) is None
    with db.write(w.conn):  # back to red, then cancelled
        machines.move_order(w.conn, OID, "finishing", "running", reason="ci_red")
        qs.put(w.conn, queue.red_watch_key(OID), {"pr": w.order()["main_pr"], "since": w.now})
        machines.move_order(w.conn, OID, "running", "cancelled", reason="cancelled")
    assert _watch(w) is None


def _complete_now(w):
    with db.write(w.conn):  # the lead's `complete`, from its own process, outside the lease
        machines.move_order(w.conn, OID, "running", "finishing", reason="complete")


@pytest.mark.parametrize("legacy", [False, True])
def test_a_complete_between_the_watch_read_and_its_write_is_not_undone(w, monkeypatch, legacy):
    """`_red_watch` read the order (running) and the watch; the lead's `complete` lands before
    its write (`polled_at`, or the record a pre-upgrade ci_red order gets): no key comes back"""
    main, _head = _red_final_pr(w)
    if legacy:
        with db.write(w.conn):  # a pre-upgrade ci_red order: no watch record
            qs.put(w.conn, queue.red_watch_key(OID), None)
    real, fired = queue._store_watch, []

    def store(ctx, k, watch, *, create):  # the reads are done; the write is next
        fired.append(create)
        _complete_now(w)
        return real(ctx, k, watch, create=create)

    monkeypatch.setattr(queue, "_store_watch", store)
    views = _final_views(w, main)
    w.tick(advance=61)
    monkeypatch.setattr(queue, "_store_watch", real)
    assert fired == [legacy]
    assert w.order()["state"] == "finishing"
    assert _watch(w) is None  # not recreated on the finishing order
    assert _final_views(w, main) == views  # and GitHub was not asked for the dead watch


def test_a_feedback_round_never_inherits_a_red_watch(w):
    """A watch left behind (any way) is gone when `ready_for_main` goes back to `running`, so
    the new round's lead is not told to complete again by a stale record"""
    _finished_cluster(w)
    w.drive(lambda: w.order()["state"] == "ready_for_main", approve=False)
    main = w.order()["main_pr"]
    with db.write(w.conn):
        qs.put(w.conn, queue.red_watch_key(OID), {"pr": main, "since": w.now})
        machines.move_order(w.conn, OID, "ready_for_main", "running", reason="feedback")
    assert _watch(w) is None
    told = len(w.messages())
    for _ in range(3):
        w.tick(advance=61)
    assert not [m for m in w.messages()[told:] if "is green now" in m]


def test_a_merge_ends_the_red_watch(w):
    _red_final_pr(w)
    with db.write(w.conn):
        machines.move_order(w.conn, OID, "running", "finishing", reason="complete")
        machines.move_order(w.conn, OID, "finishing", "merged", reason="user_merged")
    assert _watch(w) is None


@pytest.mark.parametrize("point", ["final.create", "final.created", "main_sync.push",
                                   "main_sync.pushed"])
def test_a_crash_around_the_final_pr_and_the_sync(w, monkeypatch, point):
    _finished_cluster(w)
    w.commit(DEFAULT, {"other.txt": "o\n"})
    fired = []

    def crash(name):
        if name == point and not fired:
            fired.append(name)
            raise Crash(name)

    monkeypatch.setattr(qs, "HOOK", crash)
    for _ in range(10):
        if w.order()["state"] == "ready_for_main":
            break
        for p in w.gh.prs(REPO):
            if p["state"] == "OPEN" and p["headRefOid"]:
                w.gh.set_checks(p["headRefOid"], {"ci": "SUCCESS"})
        try:
            w.tick()
        except Crash:
            pass
    assert fired == [point] and w.order()["state"] == "ready_for_main"
    assert len([p for p in w.gh.prs(REPO) if p["baseRefName"] == DEFAULT]) == 1
    assert len(parents(w.bare, BRANCH)) == 2 and len(w.events("ready_for_main")) == 1


# -- local_tests set at push (issue 128, part 3)


def _local_push(order_id: str, **kw):
    from cluster import orders

    return orders.normalise(order_id=order_id, project="p", repo=REPO, default_branch=DEFAULT,
                            title=f"title {order_id}", brief="do it", **kw)


def test_push_with_local_tests_enables_the_queue_switch_in_the_insert_write(conn, monkeypatch):
    from cluster import events, orders
    from cluster.errors import VerbError

    out = orders.push(conn, _local_push("o-on", test_cmd="make test", local_tests=True))
    assert out["ok"] and queue.local_tests(conn, "o-on") is True
    queue.set_local_tests(conn, "o-on", False)  # the same switch: the queue's setter clears it
    assert queue.local_tests(conn, "o-on") is False
    orders.push(conn, _local_push("o-off", test_cmd="make test"))
    assert queue.local_tests(conn, "o-off") is False
    assert conn.execute("SELECT 1 FROM meta WHERE key = 'queue/o-off/local_tests'"
                        ).fetchone() is None
    real = events.append

    def failing(c, kind, **kw):
        if kind == "accepted":
            raise RuntimeError("crash after the switch, before the write commits")
        return real(c, kind, **kw)

    with monkeypatch.context() as m, pytest.raises(RuntimeError):
        m.setattr(events, "append", failing)
        orders.push(conn, _local_push("o-crash", test_cmd="make test", local_tests=True))
    assert conn.execute("SELECT 1 FROM orders WHERE order_id = 'o-crash'").fetchone() is None
    assert qs.get(conn, qs.key("o-crash", "local_tests")) is None  # rolled back with the order
    with pytest.raises(VerbError) as refused:
        orders.push(conn, _local_push("o-bad", ci_checks=["ci"], local_tests=True))
    assert refused.value.payload()["error"] == "bad_args"
    assert refused.value.payload()["detail"] == "--local-tests requires --test-cmd"
    assert qs.get(conn, qs.key("o-bad", "local_tests")) is None


# -- finishing with zero commits ahead of the default branch (issue 187) -----------------------


@pytest.mark.parametrize("main_advanced", [False, True])
def test_finishing_with_no_commits_ahead_ends_cancelled_no_change(w, main_advanced):
    branch_before = w.head(BRANCH)
    assert branch_before is not None
    if main_advanced:
        w.commit(DEFAULT, {"upstream.txt": "moved ahead\n"})
    qs.store(w.conn, qs.key(OID, "resync_at"), w.now - 10)
    qs.store(w.conn, qs.key(OID, "main_pr_intent"), {"action": "create", "at": w.now - 10})
    complete(w)

    r = w.tick()
    assert (w.order()["state"], w.order()["reason"]) == ("cancelled", "no_change")
    assert w.order()["main_pr"] is None
    assert r.state == "cancelled" and r.error is None
    assert any("no_change" in a for a in r.actions)
    assert w.head(BRANCH) == branch_before  # never synthesized an empty --no-ff merge commit
    creates = [c for c in w.gh.calls() if c["argv"][:2] == ["pr", "create"]]
    assert creates == []
    assert w.events("queue_error") == []
    [ev] = [e for e in w.events("cluster_state") if e.get("to") == "cancelled"]
    assert (ev["from"], ev["to"], ev["reason"]) == ("finishing", "cancelled", "no_change")
    assert qs.get(w.conn, qs.key(OID, "main_pr_intent")) is None
    assert qs.get(w.conn, qs.key(OID, "resync_at")) is None
    assert any("no_change" in m and "no PR was opened" in m for m in w.messages())

    # terminal and loop-free: later ticks do nothing
    calls_before = len(w.gh.calls())
    r2 = w.tick()
    assert r2.state == "cancelled" and r2.error is None and r2.actions == []
    assert len(w.gh.calls()) == calls_before


def test_finishing_cancels_no_change_when_sync_main_fetches_absorbed_commits(w, monkeypatch):
    w.work("t-00000001", {"one.txt": "1\n"})
    w.drive(w.integrated("t-00000001"))
    tip = w.head(BRANCH)
    assert tip is not None
    complete(w)

    real_sync = mainsync.sync_main

    def sync_after_default_absorbs(ctx, *, force):
        # Default branch fast-forwards to include the cluster branch between initial fetch and
        # sync_main's fetch.
        git("--git-dir", str(w.bare), "update-ref", f"refs/heads/{DEFAULT}", tip)
        return real_sync(ctx, force=force)

    monkeypatch.setattr(mainsync, "sync_main", sync_after_default_absorbs)
    r = w.tick()
    assert (w.order()["state"], w.order()["reason"]) == ("cancelled", "no_change")
    assert w.order()["main_pr"] is None
    assert r.error is None
    assert w.events("queue_error") == []
    creates = [c for c in w.gh.calls() if c["argv"][:2] == ["pr", "create"]
               and f"--base={DEFAULT}" in c["argv"]]
    assert creates == []


def test_finishing_treats_gh_no_commits_between_as_permanent_no_change(w, monkeypatch):
    from cluster import ghcmd

    w.work("t-00000001", {"one.txt": "1\n"})
    w.drive(w.integrated("t-00000001"))
    qs.store(w.conn, qs.key(OID, "resync_at"), w.now - 10)
    complete(w)

    real_run = ghcmd.run
    create_calls = 0

    def fail_no_commits(argv, *, repo, ok_codes=(0,), _internal=False):
        nonlocal create_calls
        if list(argv[:2]) == ["pr", "create"]:
            create_calls += 1
            raise ghcmd.GhError(
                argv, 1, "",
                f"pull request create failed: GraphQL: No commits between {DEFAULT} and {BRANCH}",
            )
        return real_run(argv, repo=repo, ok_codes=ok_codes, _internal=_internal)

    monkeypatch.setattr(ghcmd, "run", fail_no_commits)
    r = w.tick()
    assert create_calls == 1
    assert (w.order()["state"], w.order()["reason"]) == ("cancelled", "no_change")
    assert w.order()["main_pr"] is None
    assert r.state == "cancelled" and r.error is None
    assert qs.get(w.conn, qs.key(OID, "main_pr_intent")) is None
    assert qs.get(w.conn, qs.key(OID, "resync_at")) is None
    assert w.events("queue_error") == []
    assert any("no_change" in m and "no PR was opened" in m for m in w.messages())

    # terminal: does not retry gh pr create
    r2 = w.tick()
    assert create_calls == 1 and r2.state == "cancelled" and r2.error is None


def test_finishing_keeps_retrying_transient_gh_error_from_pr_create(w, monkeypatch):
    from cluster import ghcmd

    w.work("t-00000001", {"one.txt": "1\n"})
    w.drive(w.integrated("t-00000001"))
    complete(w)

    real_run = ghcmd.run
    attempts = 0

    def fail_once(argv, *, repo, ok_codes=(0,), _internal=False):
        nonlocal attempts
        if list(argv[:2]) == ["pr", "create"]:
            attempts += 1
            if attempts == 1:
                raise ghcmd.GhError(argv, 1, "", "HTTP 502: Bad Gateway")
        return real_run(argv, repo=repo, ok_codes=ok_codes, _internal=_internal)

    monkeypatch.setattr(ghcmd, "run", fail_once)
    r1 = w.tick()
    assert attempts == 1
    assert w.order()["state"] == "finishing" and w.order()["main_pr"] is None
    assert r1.error and "Bad Gateway" in r1.error
    assert len(w.events("queue_error")) == 1

    r2 = w.tick()
    assert attempts == 2
    assert r2.error is None and w.order()["main_pr"] is not None


def test_finishing_does_not_auto_cancel_when_main_pr_already_exists(w):
    w.work("t-00000001", {"one.txt": "1\n"})
    w.drive(w.integrated("t-00000001"))
    complete(w)
    w.drive(lambda: w.order()["state"] == "ready_for_main", approve=False)
    main_pr = int(w.order()["main_pr"])

    # User merges the PR while the order is back in finishing; _final_view / _main_pr_settled
    # settles it as merged (not no_change) even though the branch now has 0 commits ahead.
    with db.write(w.conn):
        machines.move_order(w.conn, OID, "ready_for_main", "finishing", reason="resync",
                            now=w.now)
    desk = w.tmp / USER_DESK
    desk.mkdir()
    subprocess.run(["gh", "pr", "merge", str(main_pr), "--repo", REPO, "--merge"],
                   check=True, capture_output=True, cwd=desk)
    w.tick()
    assert (w.order()["state"], w.order()["reason"]) == ("merged", "user_merged")
