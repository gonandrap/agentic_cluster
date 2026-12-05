"""Workers outlive their merge and a lead reopens a merged task with its own worker (design
3.11), end to end on the fakes with real git: the resting worker is not live work (never
stalled, nudged or woken by mail, never holding up `complete`); `task reopen` refreshes its
branch by code, mails what moved and resumes the same session; its new PR goes through the
queue and a failed review repairs with it; a worker that is gone fails the reopen loudly"""

from pathlib import Path

import pytest
from gitfix import git
from supfix import make

from cluster import db, layout, machines, reopen, sessions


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
