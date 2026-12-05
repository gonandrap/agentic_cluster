"""The supervisor end to end on the fakes with real git (step 9): an order pushed, its lead,
two tasks (the second depending on the first), their workers in order, PRs, reviews, the merge
queue, the lead's `complete`, the PR to the default branch, the user's merge, cleanup"""

import subprocess

import pytest
from supfix import DEFAULT, REPO, make

from cluster import layout


@pytest.fixture
def w(conn, cli, fake_claude, fake_gh, tmp_path):
    return make(conn, cli, fake_claude, fake_gh, tmp_path)


def test_an_order_goes_from_push_to_merged_and_everything_is_cleaned(w):
    trunk0 = w.trunk()
    w.push()
    w.tick()
    o = w.order()
    assert o["state"] == "running", w.events("cluster_state")
    lead = w.lead()["session_id"]
    first_prompt = w.claude.transcript(w.session(lead)["short_id"])[0]["message"]["content"]
    assert "Build the thing in two steps." in first_prompt and o["order_id"] in first_prompt

    code, t1 = w.as_(lead, "task", "new", "--title", "First", "--brief", "Write a.txt")
    assert code == 0, t1
    code, t2 = w.as_(lead, "task", "new", "--title", "Second", "--brief", "Write b.txt",
                     "--depends-on", t1["task_id"])
    assert code == 0, t2
    t1, t2 = t1["task_id"], t2["task_id"]
    w.end_turn(lead)

    w.tick()
    assert w.task(t1)["state"] == "running" and w.task(t2)["state"] == "pending"
    worker1 = w.worker(t1)
    assert worker1["parent_session_id"] == lead
    assert worker1["cwd"] == str(layout.task_worktree(o["cluster_id"], t1))
    brief = w.claude.transcript(worker1["short_id"])[0]["message"]["content"]
    assert "Write a.txt" in brief and f"cluster/{o['cluster_id']}" in brief
    assert w.sessions_of("worker", t2) == []

    pr1 = w.work(t1, {"a.txt": "a\n"})
    w.until(lambda: w.review_pending() != [] or w.task(t1)["state"] == "integrated")
    w.until(lambda: w.task(t1)["state"] == "integrated")
    w.tick()
    rested = w.session(worker1["session_id"])  # kept for a reopen: stopped, worktree kept
    assert rested["state"] == "idle" and rested["stopped_at"] is not None
    assert layout.task_worktree(o["cluster_id"], t1).is_dir()

    w.until(lambda: w.sessions_of("worker", t2) != [])
    pr2 = w.work(t2, {"b.txt": "b\n"})
    w.until(lambda: w.review_pending() != [] or w.task(t2)["state"] == "integrated")
    w.until(lambda: w.task(t2)["state"] == "integrated")
    assert pr1 != pr2

    code, out = w.as_(lead, "complete", "--summary", "Both files written.")
    assert code == 0, out
    w.end_turn(lead)
    w.until(lambda: w.order()["state"] == "ready_for_main")
    main_pr = w.order()["main_pr"]
    assert main_pr is not None
    assert w.trunk() == trunk0  # nothing of the cluster reached the default branch
    w.tick()
    assert all(s["stopped_at"] is not None for s in w.conn.execute(
        "SELECT * FROM sessions WHERE order_id = 'o-1' AND state IN ('working', 'idle',"
        " 'parked') AND short_id IS NOT NULL"))

    # the user merges the PR to the default branch
    p = subprocess.run(["gh", "pr", "merge", str(main_pr), "--repo", REPO, "--merge"],
                       capture_output=True, text=True)
    assert p.returncode == 0, p.stderr
    w.until(lambda: w.order()["state"] == "merged", green=False)
    w.until(lambda: w.order()["cleaned_at"] is not None, green=False)
    assert w.trunk() != trunk0
    cleaned = w.events("cleaned")[-1]["removed"]
    assert cleaned["clone"] is True
    assert not layout.cluster_dir(w.order()["cluster_id"]).exists()
    assert all(s["state"] in ("ended", "lost") for s in w.conn.execute(
        "SELECT state FROM sessions WHERE order_id = 'o-1'"))
    remote = subprocess.run(["git", "--git-dir", str(w.bare), "for-each-ref",
                             "--format=%(refname)"], capture_output=True, text=True).stdout
    assert remote.split() == [f"refs/heads/{DEFAULT}"]

    # nothing the supervisor did merged into or pushed to the default branch: the trunk
    # moved once, by the user's merge; every other merge was an internal PR's, head-matched
    bases = {p["number"]: p["baseRefName"] for p in w.gh.prs(REPO)}
    merges = [(next(int(a) for a in m[2:] if a.isdigit()), m) for m in w.gh.merge_calls()]
    user = [m for n, m in merges if n == main_pr]
    assert len(user) == 1 and "--match-head-commit" not in user[0]
    internal = [(n, m) for n, m in merges if n != main_pr]
    assert {n for n, _ in internal} == {pr1, pr2}
    for n, m in internal:
        assert "--match-head-commit" in m and bases[n].startswith("cluster/"), m
