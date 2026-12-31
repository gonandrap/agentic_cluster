"""Workers outlive their merge and a lead reopens a merged task with its own worker (design
3.11), end to end on the fakes with real git: the resting worker is not live work (never
stalled, nudged or woken by mail, never holding up `complete`); `task reopen` refreshes its
branch by code, mails what moved and resumes the same session; its new PR goes through the
queue and a failed review repairs with it; a worker that is gone fails the reopen loudly"""

from pathlib import Path

import pytest
from gitfix import git
from supfix import make

from cluster import db, integrity, layout, machines, reopen, sessions


@pytest.fixture
def w(conn, cli, fake_claude, fake_gh, tmp_path):
    return make(conn, cli, fake_claude, fake_gh, tmp_path)


def _two_merged(w):
    """Order running, t1 (a.txt) merged, then t2 (b.txt) merged after it: t1's worker rests"""
    w.push()
    w.tick()
    lead = w.lead()["session_id"]
    code, t1 = w.as_(lead, "task", "new", "--title", "First", "--brief", "Write a.txt")
    assert code == 0, t1
    code, t2 = w.as_(lead, "task", "new", "--title", "Second", "--brief", "Write b.txt",
                     "--depends-on", t1["task_id"])
    assert code == 0, t2
    t1, t2 = t1["task_id"], t2["task_id"]
    w.end_turn(lead)
    w.tick()
    worker1 = w.worker(t1)["session_id"]
    w.work(t1, {"a.txt": "a\n"})
    w.until(lambda: w.review_pending() != [] or w.task(t1)["state"] == "integrated")
    w.until(lambda: w.task(t1)["state"] == "integrated")
    w.until(lambda: w.sessions_of("worker", t2) != [])
    w.work(t2, {"b.txt": "b\n"})
    w.until(lambda: w.review_pending() != [] or w.task(t2)["state"] == "integrated")
    w.until(lambda: w.task(t2)["state"] == "integrated")
    w.tick()
    return lead, t1, t2, worker1


def _transcript(w, sid):
    return w.claude.transcript(w.session(sid)["short_id"])


def _user_texts(w, sid):
    out = []
    for line in _transcript(w, sid):
        if line.get("type") == "user":
            c = line["message"]["content"]
            out.append(c if isinstance(c, str) else str(c))
    return out


def test_a_merged_worker_rests_unstalled_unnudged_and_does_not_block_complete(w):
    lead, t1, _t2, worker1 = _two_merged(w)
    o = w.order()
    s = w.session(worker1)
    assert s["state"] == "idle" and s["stopped_at"] is not None and s["claude_session_id"]
    assert layout.task_worktree(o["cluster_id"], t1).is_dir()
    assert reopen.resting(w.conn, s)
    before = len(_transcript(w, worker1))

    # mail a lead's `send` would have queued is refused: a reopen is the way back
    code, out = w.as_(lead, "send", t1, "one more thing")
    assert code != 0 and out["error"] == "message_refused" and "task reopen" in out["detail"]

    # long quiet: never flagged stalled, never nudged, never resumed
    for _ in range(4):
        w.tick(advance=sessions.STALL_S + 60)
    s = w.session(worker1)
    assert s["state"] == "idle" and s["stalled_at"] is None
    assert not [e for e in w.events("stalled") if e.get("session_id") == worker1]
    assert len(_transcript(w, worker1)) == before

    # and it does not hold up `complete` or the PR to the default branch
    code, out = w.as_(lead, "complete", "--summary", "done")
    assert code == 0, out
    w.end_turn(lead)
    w.until(lambda: w.order()["state"] == "ready_for_main")
    assert w.session(worker1)["state"] == "idle"


def test_reopen_refreshes_the_branch_then_resumes_the_same_worker_with_what_moved(w):
    lead, t1, t2, worker1 = _two_merged(w)
    o = w.order()
    rows = w.conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
    wt = layout.task_worktree(o["cluster_id"], t1)
    assert not (wt / "b.txt").exists()  # the worktree is where t1 left it
    (wt / "a.txt").write_text("stray edit\n")  # an uncommitted leftover

    code, out = w.as_(lead, "task", "reopen", t1, "--text", "Rename a.txt to c.txt")
    assert code == 0, out
    assert out["session_id"] == worker1 and out["reopens"] == 1 and out["state"] == "running"
    w.end_turn(lead)
    t = w.task(t1)
    assert t["state"] == "running" and t["pr"] is None
    assert w.events("reopen")[-1]["phase"] == "requested"

    w.tick()
    # the refresh ran by code before the resume: the worktree is on the integration head
    integ = git("rev-parse", f"refs/remotes/origin/cluster/{o['cluster_id']}",
                cwd=layout.clone_dir(o["cluster_id"])).stdout.strip()
    assert git("rev-parse", "HEAD", cwd=wt).stdout.strip() == integ
    assert (wt / "b.txt").read_text() == "b\n" and (wt / "a.txt").read_text() == "a\n"
    # the same session resumed: no new session row, the fuse untouched
    assert w.worker(t1)["session_id"] == worker1
    assert w.conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == rows
    mail = _user_texts(w, worker1)[-1]
    assert "Rename a.txt to c.txt" in mail and "- b.txt" in mail
    assert "code has moved" in mail and "NEW PR" in mail and "a.txt" in mail
    resumed = w.events("reopen")[-1]
    assert resumed["phase"] == "resumed" and resumed["session_id"] == worker1
    assert resumed["files_changed"] == 1 and resumed["reopens"] == 1

    # its new PR goes through CI, review and the queue; a failed review repairs with it
    git("mv", "a.txt", "c.txt", cwd=wt)
    pr = w.work(t1, {})
    first = next(e for e in w.events("reopen") if e["phase"] == "requested")["from_pr"]
    assert pr != first
    delivered = w.events("reopen")[-1]
    assert delivered["phase"] == "delivered" and delivered["pr"] == pr
    w.until(lambda: w.conn.execute("SELECT review_state FROM prs WHERE number = ?",
                                   (pr,)).fetchone()["review_state"] == "assigned")
    assert w.review_pending("--fail") == [pr]
    w.until(lambda: w.task(t1)["state"] == "repair")
    w.until(lambda: w.worker(t1)["state"] == "working")
    assert w.worker(t1)["session_id"] == worker1
    code, out = w.as_(worker1, "delivered", "--pr", str(pr))
    assert code == 0, out
    w.end_turn(worker1)
    w.until(lambda: w.review_pending() != [] or w.task(t1)["state"] == "integrated")
    w.until(lambda: w.task(t1)["state"] == "integrated")
    assert w.task(t1)["pr"] == pr and w.worker(t1)["session_id"] == worker1
    assert w.conn.execute("SELECT COUNT(*) FROM sessions WHERE role = 'worker'"
                          " AND task_id = ?", (t1,)).fetchone()[0] == 1
    assert w.task(t2)["state"] == "integrated"


def test_reopen_with_the_worker_gone_fails_and_names_a_new_task(w):
    lead, t1, _t2, worker1 = _two_merged(w)
    with db.write(w.conn):
        machines.move_session(w.conn, worker1, "idle", "lost")
    code, out = w.as_(lead, "task", "reopen", t1, "--text", "again")
    assert code != 0 and out["error"] == "worker_gone", out
    assert "cluster task new" in out["detail"]
    assert w.task(t1)["state"] == "integrated" and not w.events("reopen")


def test_reopen_of_an_abandoned_worker_fails_too(w):
    lead, t1, _t2, worker1 = _two_merged(w)
    with db.write(w.conn):
        w.conn.execute("UPDATE sessions SET respawns = ? WHERE session_id = ?",
                       (sessions.ABANDONED, worker1))
    code, out = w.as_(lead, "task", "reopen", t1, "--text", "again")
    assert code != 0 and out["error"] == "worker_gone", out


def test_a_worker_lost_before_its_reopen_is_delivered_is_not_replaced(w):
    lead, t1, _t2, worker1 = _two_merged(w)
    code, out = w.as_(lead, "task", "reopen", t1, "--text", "again")
    assert code == 0, out
    w.end_turn(lead)
    with db.write(w.conn):
        machines.move_session(w.conn, worker1, "idle", "lost")
    w.tick()
    assert w.task(t1)["state"] == "integrated"
    assert len(w.sessions_of("worker", t1)) == 1  # no fresh session in its place
    failed = w.events("reopen")[-1]
    assert failed["phase"] == "failed" and failed["task_id"] == t1
    told = w.conn.execute("SELECT body FROM messages WHERE to_session_id IS NULL"
                          " ORDER BY id DESC LIMIT 1").fetchone()["body"]
    assert f"Reopen of task {t1} failed" in told and "cluster task new" in told


def test_a_resume_that_forks_gives_the_reopen_up(w):
    lead, t1, _t2, _worker1 = _two_merged(w)
    code, out = w.as_(lead, "task", "reopen", t1, "--text", "again")
    assert code == 0, out
    w.end_turn(lead)
    w.claude.set_resume("fork")
    w.tick(errors_ok=True)
    assert w.task(t1)["state"] == "integrated"
    assert w.events("reopen")[-1]["phase"] == "failed"
    assert (reopen.record(w.conn, t1) or {}).get("state") == "failed"


def test_only_an_integrated_work_task_is_reopened(w):
    w.push()
    w.tick()
    lead = w.lead()["session_id"]
    code, t1 = w.as_(lead, "task", "new", "--title", "First", "--brief", "Write a.txt")
    assert code == 0, t1
    code, out = w.as_(lead, "task", "reopen", t1["task_id"], "--text", "x")
    assert code != 0 and out["error"] == "invalid_state", out


def test_reopen_reads_its_text_from_a_file(w, tmp_path: Path):
    lead, t1, _t2, worker1 = _two_merged(w)
    f = tmp_path / "fb.txt"
    f.write_text("From a file\n")
    code, out = w.as_(lead, "task", "reopen", t1, "--text-file", str(f))
    assert code == 0, out
    assert (reopen.record(w.conn, t1) or {}).get("text") == "From a file"


def test_reopen_takes_its_text_from_the_leads_draft(w):
    lead, t1, _t2, _worker1 = _two_merged(w)
    for part in ("From", "a draft"):
        assert w.as_(lead, "draft", part)[0] == 0
    code, out = w.as_(lead, "task", "reopen", t1, "--draft")
    assert code == 0, out
    assert (reopen.record(w.conn, t1) or {}).get("text") == "From\na draft"
    assert w.as_(lead, "draft", "--show")[1]["parts"] == 0


# -- review fixes ------------------------------------------------------------------------------


def _reopen(w, lead, t1, text="again"):
    code, out = w.as_(lead, "task", "reopen", t1, "--text", text)
    assert code == 0, out
    w.end_turn(lead)
    return out


def _lead_mail(w):
    return [r["body"] for r in w.conn.execute(
        "SELECT body FROM messages WHERE to_session_id IS NULL ORDER BY id")]


def test_a_worker_lost_after_its_reopen_resumed_it_is_not_respawned(w):
    """Item 1: lost mid-reopen, the worker is not replaced by a fresh one that would see only
    its first brief; the reopen fails `worker_gone`, the task is `integrated` on its merged PR,
    and the lead gets its request back"""
    lead, t1, _t2, worker1 = _two_merged(w)
    merged_pr, branch = w.task(t1)["pr"], w.task(t1)["branch"]
    _reopen(w, lead, t1, "Rename a.txt to c.txt")
    w.tick()
    assert w.events("reopen")[-1]["phase"] == "resumed"
    with db.write(w.conn):
        machines.move_session(w.conn, worker1, "working", "lost")
    for _ in range(3):
        w.tick(errors_ok=True)
    t = w.task(t1)
    assert t["state"] == "integrated" and t["pr"] == merged_pr and t["branch"] == branch
    assert len(w.sessions_of("worker", t1)) == 1  # no respawn
    failed = w.events("reopen")[-1]
    assert failed["phase"] == "failed" and failed["error"] == "worker_gone"
    told = _lead_mail(w)[-1]
    assert "worker_gone" in told and "cluster task new" in told
    assert "Rename a.txt to c.txt" in told


def test_cancelling_a_reopen_cancels_the_reopen_not_the_merged_task(w):
    """Item 2: `task cancel` on a reopened task: the task is `integrated` on its merged PR,
    the worker stopped again, and nothing tells the lead otherwise"""
    lead, t1, _t2, worker1 = _two_merged(w)
    merged_pr, branch = w.task(t1)["pr"], w.task(t1)["branch"]
    _reopen(w, lead, t1)
    w.tick()
    assert w.session(worker1)["stopped_at"] is None  # resumed, mid-turn
    code, out = w.as_(lead, "task", "cancel", t1)
    assert code == 0, out
    assert out["state"] == "integrated" and out["reopen"] == "cancelled"
    t = w.task(t1)
    assert t["state"] == "integrated" and t["pr"] == merged_pr and t["branch"] == branch
    assert w.events("reopen")[-1]["phase"] == "cancelled"
    w.tick()
    s = w.session(worker1)
    assert s["state"] not in ("ended", "lost") and s["stopped_at"] is not None
    assert not [m for m in _lead_mail(w) if "Reopen of task" in m]
    assert _reopen(w, lead, t1)["reopens"] == 2  # and it can be reopened again


def test_a_given_up_reopen_withdraws_its_mail_and_lead_mail_waits_for_the_resume(
        w, monkeypatch):
    """Item 3: the mail of a reopen that never reached its worker is withdrawn, so the next
    reopen does not deliver it; a lead's mail is refused until the worker has the request"""
    from cluster.errors import VerbError

    lead, t1, _t2, worker1 = _two_merged(w)
    _reopen(w, lead, t1, "FIRST REQUEST")
    code, out = w.as_(lead, "task", "send", t1, "early note")
    assert code != 0 and out["error"] == "message_refused" and "resumed" in out["detail"]

    def busy(*_a, **_k):
        raise VerbError("session_busy")

    with monkeypatch.context() as m:
        m.setattr(sessions, "send", busy)
        w.tick()
    assert (reopen.record(w.conn, t1) or {}).get("state") == "mailed"
    code, out = w.as_(lead, "task", "cancel", t1)
    assert code == 0, out
    vias = [r["via"] for r in w.conn.execute(
        "SELECT via FROM messages WHERE to_session_id = ?", (worker1,))]
    assert "withdrawn" in vias
    _reopen(w, lead, t1, "SECOND REQUEST")
    w.tick()
    mail = _user_texts(w, worker1)[-1]
    assert "SECOND REQUEST" in mail and "FIRST REQUEST" not in mail
    code, out = w.as_(lead, "task", "send", t1, "a later note")
    assert code == 0, out


def test_a_reopen_pushes_a_new_branch_never_over_the_merged_one(w):
    """Item 4: the old remote branch still there (kept, or a failed delete): the reopen works
    on `<branch>-r<n>`, the guard lets the worker push that name only, plainly"""
    from cluster import worktrees

    lead, t1, _t2, worker1 = _two_merged(w)
    o = w.order()
    old = w.task(t1)["branch"]
    merged_head = w.conn.execute("SELECT head_sha FROM prs WHERE number = ?",
                                 (w.task(t1)["pr"],)).fetchone()["head_sha"]
    git("--git-dir", str(w.bare), "update-ref", f"refs/heads/{old}", merged_head)
    out = _reopen(w, lead, t1)
    new = f"{old}-r1"
    assert out["branch"] == new and w.task(t1)["branch"] == new
    w.tick()
    wt = layout.task_worktree(o["cluster_id"], t1)
    assert git("rev-parse", "--abbrev-ref", "HEAD", cwd=wt).stdout.strip() == new
    short = w.session(worker1)["short_id"]
    assert not w.claude.bash(short, f"git push origin HEAD:{new}").blocked
    assert w.claude.bash(short, f"git push origin HEAD:{old}").blocked
    pr = w.work(t1, {"c.txt": "c\n"})  # a plain push: no force
    remote_old = git("--git-dir", str(w.bare), "rev-parse", f"refs/heads/{old}").stdout
    assert remote_old.strip() == merged_head
    w.until(lambda: w.review_pending() != [] or w.task(t1)["state"] == "integrated")
    w.until(lambda: w.task(t1)["state"] == "integrated")
    assert w.task(t1)["pr"] == pr and (reopen.record(w.conn, t1) or {})["state"] == "done"
    # the worktree's removal takes the reopen branches with it
    worktrees.remove_task_worktree(w.conn, o["order_id"], t1)
    left = git("for-each-ref", "--format=%(refname:short)", f"refs/heads/{old}*",
               cwd=layout.clone_dir(o["cluster_id"])).stdout.split()
    assert left == []


def test_reopen_records_go_with_the_order_and_ended_orders_are_not_scanned(w):
    """Item 5"""
    lead, t1, _t2, _worker1 = _two_merged(w)
    _reopen(w, lead, t1)
    assert reopen.tasks_of_active(w.conn, ("running", "finishing")) == [t1]
    w.client("cancel", "o-1")
    w.until(lambda: w.order()["state"] == "cancelled", green=False)
    assert reopen.tasks_of_active(w.conn, ("running", "finishing")) == []
    w.until(lambda: w.order()["cleaned_at"] is not None, green=False)
    assert w.meta(reopen.key(t1)) is None


def test_a_refresh_waits_for_the_queue_lease_without_spending_a_try(w):
    """Item 6: the merge queue holds the clone: the refresh waits, no attempt counted"""
    from cluster import queuestate as qs

    lead, t1, _t2, _worker1 = _two_merged(w)
    _reopen(w, lead, t1)
    assert qs.claim(w.conn, "o-1", "someone-else", w.now + 10, lease=3600)
    w.sup.stage_reopen(w.conn, w.now + 11)
    rec = reopen.record(w.conn, t1) or {}
    assert rec["state"] == "requested" and rec["attempts"] == 0
    qs.release(w.conn, "o-1", "someone-else")
    w.tick()
    assert (reopen.record(w.conn, t1) or {})["state"] == "resumed"


def test_untracked_leftovers_are_removed_and_named(w):
    """Item 7: an untracked file the merged PR never had would land in the new PR by `git add
    -A`: it is removed, and the mail names it"""
    lead, t1, _t2, worker1 = _two_merged(w)
    wt = layout.task_worktree(w.order()["cluster_id"], t1)
    (wt / "scratch.log").write_text("x\n")
    _reopen(w, lead, t1)
    w.tick()
    assert not (wt / "scratch.log").exists()
    mail = _user_texts(w, worker1)[-1]
    assert "Untracked files" in mail and "scratch.log" in mail


def test_a_kept_worker_is_counted_once_and_report_shows_both_prs(w):
    """Item 8, with the telemetry: a worker stopped at its merge, resumed by a reopen and by a
    repair, and ended at cleanup counts each API call once; every resume is in `resumes` and
    `resume_cache_writes`; the report lists both PRs under the task with their own reviews"""
    import subprocess

    from supfix import REPO

    from cluster import report

    lead, t1, _t2, worker1 = _two_merged(w)
    first = w.task(t1)["pr"]
    _reopen(w, lead, t1)
    w.tick()
    pr = w.work(t1, {"c.txt": "c\n"})
    w.until(lambda: w.conn.execute("SELECT review_state FROM prs WHERE number = ?",
                                   (pr,)).fetchone()["review_state"] == "assigned")
    assert w.review_pending("--fail") == [pr]
    w.until(lambda: w.worker(t1)["state"] == "working")
    code, out = w.as_(worker1, "delivered", "--pr", str(pr))
    assert code == 0, out
    w.end_turn(worker1)
    w.until(lambda: w.review_pending() != [] or w.task(t1)["state"] == "integrated")
    w.until(lambda: w.task(t1)["state"] == "integrated")
    code, out = w.as_(lead, "complete", "--summary", "done")
    assert code == 0, out
    w.end_turn(lead)
    w.until(lambda: w.order()["state"] == "ready_for_main")
    p = subprocess.run(["gh", "pr", "merge", str(w.order()["main_pr"]), "--repo", REPO,
                        "--merge"], capture_output=True, text=True)
    assert p.returncode == 0, p.stderr
    w.until(lambda: w.order()["cleaned_at"] is not None, green=False)

    import json

    calls: dict[str, int] = {}
    path = Path(w.session(worker1)["transcript_path"])  # the roster row is gone with cleanup
    for line in map(json.loads, path.read_text().splitlines()):
        if line.get("type") == "assistant":
            calls[line["message"]["id"]] = line["message"]["usage"]["output_tokens"]
    r = report.report(w.conn, "o-1")
    s = next(x for x in r["sessions"] if x["session_id"] == worker1)
    assert s["usage"]["api_calls"] == len(calls)
    assert s["usage"]["output"] == sum(calls.values())
    assert s["resumes"] == 2  # the reopen, then the repair
    assert s["resume_cache_writes"] is not None and len(s["resume_cache_writes"]) == 2
    mine = {x["number"]: x for x in r["prs"] if x["task_id"] == t1}
    assert set(mine) == {first, pr}
    assert mine[first]["review_rounds"] == 1 and mine[pr]["review_rounds"] == 2
    assert [v["verdict"] for v in mine[pr]["reviews"]] == ["fail", "pass"]


# -- re-review fixes ---------------------------------------------------------------------------


def _delivered_then_lost_then_failed(w, lead, t1, worker1, *, reopened=True):
    """The worker delivers (a reopen's new PR, or the task's first), is lost, and the review
    fails: the queue must hand the repair to an integrator"""
    if reopened:
        _reopen(w, lead, t1, "Rename a.txt to c.txt")
        w.tick()
    pr = w.work(t1, {"c.txt": "c\n"})
    with db.write(w.conn):
        machines.move_session(w.conn, worker1, w.session(worker1)["state"], "lost")
    w.until(lambda: w.conn.execute("SELECT review_state FROM prs WHERE number = ?",
                                   (pr,)).fetchone()["review_state"] == "assigned")
    assert w.review_pending("--fail") == [pr]
    return pr


def test_an_integrator_repairs_a_reopened_task_on_its_reopen_branch_with_its_request(w):
    """Re-review 1a: the integrator works in the worktree on `<branch>-r<n>`, and its prompt
    carries the lead's request and that the code moved, not only the repair cause"""
    lead, t1, _t2, worker1 = _two_merged(w)
    _delivered_then_lost_then_failed(w, lead, t1, worker1)
    w.until(lambda: w.sessions_of("integrator", t1) != [])
    [integ] = w.sessions_of("integrator", t1)
    assert w.task(t1)["state"] == "repair" and integ["state"] != "lost"
    wt = layout.task_worktree(w.order()["cluster_id"], t1)
    assert integ["cwd"] == str(wt)
    assert git("rev-parse", "--abbrev-ref", "HEAD", cwd=wt).stdout.strip() == \
        w.task(t1)["branch"]
    prompt = w.claude.transcript(integ["short_id"])[0]["message"]["content"]
    assert "Rename a.txt to c.txt" in prompt and "code has moved" in prompt
    assert w.task(t1)["branch"] in prompt


@pytest.mark.parametrize("reopened", [True, False])
def test_a_repairer_that_cannot_start_never_stops_the_queue(w, monkeypatch, reopened):
    """Re-review 1b: one task's refusal (here its worktree) is a `queue_error` for that task
    and a repair given up where the lead sees it; every tick still runs clean"""
    from cluster import worktrees
    from cluster.errors import VerbError

    if reopened:
        lead, t1, t2, worker1 = _two_merged(w)
    else:
        w.push()
        w.tick()
        lead = w.lead()["session_id"]
        code, t = w.as_(lead, "task", "new", "--title", "One", "--brief", "Write a.txt")
        assert code == 0, t
        t1 = t["task_id"]
        w.end_turn(lead)
        w.tick()
        worker1 = w.worker(t1)["session_id"]
    merged_pr = w.task(t1)["pr"]

    def refuse(*_a, **_k):
        raise VerbError("worktree_mismatch", detail="refused for the test")

    monkeypatch.setattr(worktrees, "add_task_worktree", refuse)
    _delivered_then_lost_then_failed(w, lead, t1, worker1, reopened=reopened)
    for _ in range(4):
        w.tick()  # asserts no tick error
    errs = [e for e in w.events("queue_error") if e.get("task_id") == t1]
    assert errs and errs[-1]["error"] == "worktree_mismatch"
    told = _lead_mail(w)
    if reopened:
        assert w.task(t1)["state"] == "integrated" and w.task(t1)["pr"] == merged_pr
        assert w.events("reopen")[-1]["phase"] == "failed"
        assert any("Reopen of task" in m and "no repairer" in m for m in told)
    else:
        assert w.task(t1)["state"] == "failed" and w.task(t1)["reason"] == "repair_unstartable"
        assert any(f"Task {t1} failed" in m for m in told)


def test_a_cancelled_reopens_work_is_never_carried_into_the_next(w):
    """Re-review 2: reopen 1 commits and pushes, then is cancelled: its branch goes (remote and
    local), and reopen 2's branch starts at the integration head without that commit"""
    lead, t1, _t2, worker1 = _two_merged(w)
    o = w.order()
    wt = layout.task_worktree(o["cluster_id"], t1)
    clone = layout.clone_dir(o["cluster_id"])
    _reopen(w, lead, t1, "first try")
    w.tick()
    r1 = w.task(t1)["branch"]
    (wt / "junk.txt").write_text("unwanted\n")
    git("add", "-A", cwd=wt)
    git("commit", "-q", "-m", "reopen 1 work", cwd=wt)
    git("push", "-q", "origin", f"HEAD:refs/heads/{r1}", cwd=wt)
    code, out = w.as_(lead, "task", "cancel", t1)
    assert code == 0, out
    w.tick()
    w.tick()
    remote = git("--git-dir", str(w.bare), "for-each-ref", "--format=%(refname)").stdout
    assert f"refs/heads/{r1}" not in remote.split()
    assert git("rev-parse", "-q", "--verify", f"refs/heads/{r1}", cwd=clone,
               check=False).returncode != 0
    assert (reopen.record(w.conn, t1) or {}).get("dropped") == r1
    _reopen(w, lead, t1, "second try")
    w.tick()
    integ = git("rev-parse", f"refs/remotes/origin/cluster/{o['cluster_id']}",
                cwd=clone).stdout.strip()
    assert git("rev-parse", "HEAD", cwd=wt).stdout.strip() == integ
    assert not (wt / "junk.txt").exists()
    mail = _user_texts(w, worker1)[-1]
    assert "second try" in mail and "NOT on the new branch" in mail


def test_a_merged_tasks_refusal_says_read_the_pr_for_information(w):
    lead, t1, _t2, _worker1 = _two_merged(w)
    code, out = w.as_(lead, "send", t1, "what did you change?")
    assert code != 0 and out["error"] == "message_refused"
    pr = w.task(t1)["pr"]
    assert out["pr"] == pr and f"merged PR #{pr} and its diff yourself" in out["detail"]
    assert "only for a change to the code" in out["detail"]


def _idle_reopen(w):
    """t1 reopened only to ask: its worker answers and ends its turn with no commit"""
    lead, t1, _t2, worker1 = _two_merged(w)
    _reopen(w, lead, t1, "What did you change in a.txt?")
    w.tick()
    assert w.events("reopen")[-1]["phase"] == "resumed"
    w.end_turn(worker1)
    w.tick()
    assert w.session(worker1)["state"] in ("idle", "parked")
    return lead, t1, worker1


def test_a_reopen_whose_worker_idles_with_no_commits_tells_the_lead_once(w):
    lead, t1, worker1 = _idle_reopen(w)
    w.tick(advance=reopen.IDLE_S - 300)  # not yet (the margin: the test clock runs ahead)
    assert not [e for e in w.events("stalled") if e.get("reason") == reopen.IDLE_REASON]
    for _ in range(3):
        w.tick(advance=120)
    stalls = [e for e in w.events("stalled") if e.get("reason") == reopen.IDLE_REASON]
    assert len(stalls) == 1  # once per reopen, not per tick
    s = stalls[0]
    assert (s["session_id"], s["task_id"], s["role"]) == (worker1, t1, "worker")
    assert s["minutes"] >= 15 and s["reopens"] == 1
    told = [m for m in _lead_mail(w) if f"Reopen of task {t1} is stalled" in m]
    assert len(told) == 1
    assert f"cluster task cancel {t1}" in told[0] and f"cluster task send {t1}" in told[0]
    assert "no new commits" in told[0] and "merged PR #" in told[0]
    # nothing moved: the task still runs its reopen, the worker is not nudged or stopped
    assert w.task(t1)["state"] == "running"
    assert (reopen.record(w.conn, t1) or {}).get("state") == "resumed"
    assert w.session(worker1)["stalled_at"] is None
    # surfaced where stalls are: `cluster inbox`'s `stalled`
    code, box = w.cli("inbox", "--project", "p")
    assert code == 0, box
    [row] = [x for x in box["stalled"] if x.get("reason") == reopen.IDLE_REASON]
    assert row["task_id"] == t1 and row["session_id"] == worker1
    assert w.cli("inbox", "--order", "o-1")[1]["stalled"] == box["stalled"]
    # cancelled: no longer listed
    code, out = w.as_(lead, "task", "cancel", t1)
    assert code == 0, out
    assert not [x for x in w.cli("inbox")[1]["stalled"] if x.get("reason") == "reopen_idle"]


def _idle_stalls(w):
    return [e for e in w.events("stalled") if e.get("reason") == reopen.IDLE_REASON]


def test_a_pause_is_not_idle_time_and_a_resume_starts_the_count_again(w):
    """The review's repro: worker idle 1 min, order paused 16 min, resumed: nothing on that
    tick (nor while paused); the count starts at the resume, unpaused time only"""
    _lead, _t1, worker1 = _idle_reopen(w)
    w.tick(advance=60)
    w.client("pause", "o-1")
    w.tick()
    assert w.order()["state"] == "paused"
    for _ in range(4):
        w.tick(advance=reopen.IDLE_S / 4 + 60)
    assert _idle_stalls(w) == []
    w.client("resume", "o-1")
    w.tick()
    assert w.order()["state"] == "running"
    w.tick()
    assert _idle_stalls(w) == []  # never on the ticks right after a resume
    if w.session(worker1)["state"] == "working":  # woken by `RESUMED`: its turn ends
        w.end_turn(worker1)
        w.tick()
    w.tick(advance=reopen.IDLE_S - 300)
    assert _idle_stalls(w) == []
    w.tick(advance=600)
    [s] = _idle_stalls(w)
    assert 15 <= s["minutes"] <= 21  # since the resume; the paused 16+ min are not in it


def test_a_reopen_in_an_order_held_in_place_is_never_flagged(w):
    from cluster import queuestate as qs

    _lead, _t1, _worker1 = _idle_reopen(w)
    with db.write(w.conn):
        qs.put(w.conn, machines.HOLD_KEY.format(order_id="o-1"),
               {"from": "running", "reason": "client_pause", "at": w.now})
    for _ in range(3):
        w.tick(advance=reopen.IDLE_S)
    assert _idle_stalls(w) == []


def test_a_noticed_reopen_leaves_the_inbox_once_its_branch_has_a_commit(w):
    _lead, t1, _worker1 = _idle_reopen(w)
    w.tick(advance=reopen.IDLE_S + 60)
    assert len(_idle_stalls(w)) == 1
    assert [x["task_id"] for x in w.cli("inbox")[1]["stalled"]] == [t1]
    wt = layout.task_worktree(w.order()["cluster_id"], t1)
    (wt / "c.txt").write_text("c\n")
    git("add", "-A", cwd=wt)
    git("commit", "-q", "-m", "the change", cwd=wt)
    w.tick()
    assert w.cli("inbox")[1]["stalled"] == []
    assert (reopen.record(w.conn, t1) or {}).get("idle_cleared_at") is not None
    w.tick(advance=reopen.IDLE_S + 60)
    assert len(_idle_stalls(w)) == 1  # never told again


def test_a_reopen_with_new_commits_is_not_idle(w):
    lead, t1, worker1 = _idle_reopen(w)
    wt = layout.task_worktree(w.order()["cluster_id"], t1)
    (wt / "c.txt").write_text("c\n")
    git("add", "-A", cwd=wt)
    git("commit", "-q", "-m", "the change", cwd=wt)
    for _ in range(3):
        w.tick(advance=reopen.IDLE_S)
    assert not [e for e in w.events("stalled") if e.get("reason") == reopen.IDLE_REASON]
    assert not [m for m in _lead_mail(w) if "is stalled" in m]


def test_the_reopen_idle_threshold_is_configurable(conn, cli, fake_claude, fake_gh, tmp_path):
    w = make(conn, cli, fake_claude, fake_gh, tmp_path, reopen_idle_s=60.0)
    _lead, t1, _worker1 = _idle_reopen(w)
    w.tick(advance=90)
    assert [e["task_id"] for e in w.events("stalled")
            if e.get("reason") == reopen.IDLE_REASON] == [t1]


def test_reopen_refuses_symbolic_ref_hijack_and_leaves_other_branch_intact(w):
    """Issue #173 Section D: a git symbolic ref `refs/heads/<t1>-r1 -> refs/heads/<t2>` must
    be refused loudly by `reopen.refresh` / `reopen.deliver` without moving `<t2>`."""
    lead, t1, t2, _worker1 = _two_merged(w)
    o = w.order()
    cid = o["cluster_id"]
    clone = layout.clone_dir(cid)
    t2_branch = f"work/{cid}/{t2}"
    t2_before = git("rev-parse", f"refs/heads/{t2_branch}", cwd=clone).stdout.strip()
    # Add an extra commit on t2's local branch so any overwrite by `checkout -B` is observable
    wt2 = layout.task_worktree(cid, t2)
    (wt2 / "extra.txt").write_text("keep\n")
    git("add", "-A", cwd=wt2)
    git("commit", "-q", "-m", "t2 extra", cwd=wt2)
    t2_tip = git("rev-parse", f"refs/heads/{t2_branch}", cwd=clone).stdout.strip()
    assert t2_tip != t2_before

    code, out = w.as_(lead, "task", "reopen", t1, "--text", "Change a.txt")
    assert code == 0, out
    w.end_turn(lead)
    reopen_b = w.task(t1)["branch"]
    assert reopen_b == f"work/{cid}/{t1}-r1"

    # Attacker turns refs/heads/<reopen_b> into a symbolic ref pointing to t2's branch
    git("symbolic-ref", f"refs/heads/{reopen_b}", f"refs/heads/{t2_branch}", cwd=clone)

    with pytest.raises(integrity.StoreIntegrityError) as exc:
        reopen.deliver(w.conn, t1, now=w.now + 10)
    assert exc.value.rule == "reopen_ref_hijack"
    assert git("rev-parse", f"refs/heads/{t2_branch}", cwd=clone).stdout.strip() == t2_tip
    assert any(e.get("rule") == "reopen_ref_hijack" for e in w.events("guard_refused"))


def test_reopen_refuses_filesystem_symlink_hijack_and_leaves_other_branch_intact(w):
    """Issue #173 Section D: a filesystem symlink at `.git/refs/heads/<t1>-r1` pointing to
    another task's ref file must be refused loudly without moving the target branch."""
    lead, t1, t2, _worker1 = _two_merged(w)
    o = w.order()
    cid = o["cluster_id"]
    clone = layout.clone_dir(cid)
    t2_branch = f"work/{cid}/{t2}"
    wt2 = layout.task_worktree(cid, t2)
    (wt2 / "extra.txt").write_text("keep\n")
    git("add", "-A", cwd=wt2)
    git("commit", "-q", "-m", "t2 extra", cwd=wt2)
    t2_tip = git("rev-parse", f"refs/heads/{t2_branch}", cwd=clone).stdout.strip()

    code, out = w.as_(lead, "task", "reopen", t1, "--text", "Change a.txt")
    assert code == 0, out
    w.end_turn(lead)
    reopen_b = w.task(t1)["branch"]

    # Attacker places a filesystem symlink at .git/refs/heads/<reopen_b> -> t2's ref file
    target_ref = clone / ".git" / "refs" / "heads" / t2_branch
    assert target_ref.is_file()
    hijack_ref = clone / ".git" / "refs" / "heads" / reopen_b
    hijack_ref.parent.mkdir(parents=True, exist_ok=True)
    hijack_ref.unlink(missing_ok=True)
    hijack_ref.symlink_to(target_ref)

    with pytest.raises(integrity.StoreIntegrityError) as exc:
        reopen.deliver(w.conn, t1, now=w.now + 10)
    assert exc.value.rule == "reopen_ref_hijack"
    assert git("rev-parse", f"refs/heads/{t2_branch}", cwd=clone).stdout.strip() == t2_tip
    assert any(e.get("rule") == "reopen_ref_hijack" for e in w.events("guard_refused"))


@pytest.mark.parametrize("target_kind", ["other_task", "integration", "main"])
def test_reopen_refuses_tampered_task_branch_in_store(w, target_kind):
    """Issue #173 Section D: editing `tasks.branch` via raw SQL before `reopen.deliver` /
    `reopen.refresh` is refused loudly."""
    lead, t1, t2, _worker1 = _two_merged(w)
    o = w.order()
    cid = o["cluster_id"]

    code, out = w.as_(lead, "task", "reopen", t1, "--text", "Change a.txt")
    assert code == 0, out
    w.end_turn(lead)

    bad_branch = {
        "other_task": f"work/{cid}/{t2}",
        "integration": f"cluster/{cid}",
        "main": o["default_branch"],
    }[target_kind]
    with db.write(w.conn):
        w.conn.execute("UPDATE tasks SET branch = ? WHERE task_id = ?", (bad_branch, t1))

    with pytest.raises(integrity.StoreIntegrityError) as exc:
        reopen.deliver(w.conn, t1, now=w.now + 10)
    assert exc.value.rule == "task_seal_invalid"
    assert any(e.get("rule") == "task_seal_invalid" for e in w.events("guard_refused"))
