"""The merge queue after review of step 12: a verdict bound to a SHA, merged PRs checked before
they count, the local test command detached and credential-stripped, CI timeouts paused,
errors contained, the final PR text, the bounded re-sync and cancelled tasks' PRs"""

import json
import os
import subprocess
import tempfile
import time
from pathlib import Path

import pytest
from gitfix import git
from queue_fix import (
    BRANCH,
    CID,
    DEFAULT,
    OID,
    REPO,
    World,
    complete,
    contains,
    default_branch_violations,
    qs,
    world,
)

from cluster import db, ghcmd, graph, machines, queue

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


def _actions(w: World) -> str:
    return " | ".join(a for r in w.results for a in r.actions)


# -- 1. the verdict is bound to the reviewed head ----------------------------------------------


def test_blocked_again_then_an_unreviewed_commit_gets_a_new_review(w):
    """Reviewer's reproduction 1: pass at sha A, blocked again, the author pushes, unblocked"""
    w.add_task("t-00000000")
    one = w.work("t-00000001", {"one.txt": "1\n"})
    w.drive(lambda: w.pr_row(one) is not None and w.pr_row(one)["review_state"] == "assigned",
            approve=False)
    first = w.pr(one)["headRefOid"]
    w.approve(one)
    assert w.pr_row(one)["review_state"] == "pass"
    with db.write(w.conn):
        graph.add_edge(w.conn, kind="declared", from_type="task", from_id="t-00000001",
                       to_type="task", to_id="t-00000000")
    w.tick()
    assert "blocked again: skipped" in " ".join(w.results[-1].actions)
    assert w.pr_row(one)["review_state"] == "none"  # dropped from current: review reset
    evil = w.commit(f"{W}/t-00000001", {"evil.txt": "unreviewed\n"})
    with db.write(w.conn):
        w.conn.execute("UPDATE tasks SET state='integrated' WHERE task_id='t-00000000'")
    w.drive(w.integrated("t-00000001"))
    assert evil != first
    assert w.sessions.reviewers(one) == [first, evil]
    assert git("--git-dir", str(w.bare), "cat-file", "-e", f"{BRANCH}:evil.txt",
               check=False).returncode == 0


def test_a_new_author_commit_while_the_verdict_stands_resets_it(w):
    one = w.work("t-00000001", {"one.txt": "1\n"})
    w.drive(lambda: (w.pr_row(one) or {"review_state": None})["review_state"] == "assigned",
            approve=False)
    w.approve(one)
    evil = w.commit(f"{W}/t-00000001", {"evil.txt": "x\n"})
    w.drive(w.integrated("t-00000001"))
    assert w.sessions.reviewers(one)[-1] == evil
    assert "review reset" in _actions(w)


def test_the_queues_own_sync_keeps_the_verdict(w):
    one = w.work("t-00000001", {"one.txt": "1\n"})
    w.drive(lambda: (w.pr_row(one) or {"review_state": None})["review_state"] == "assigned",
            approve=False)
    reviewed = w.pr(one)["headRefOid"]
    w.approve(one)
    # the integration branch moves (another task lands by hand): the queue syncs PR one
    w.commit(BRANCH, {"other.txt": "o\n"})
    w.drive(w.integrated("t-00000001"), approve=False)
    assert w.sessions.reviewers(one) == [reviewed]
    assert "review reset" not in _actions(w)


def _author_merge(w: World, branch: str, extra: dict[str, str]) -> str:
    """The author merges the integration branch into theirs and slips `extra` into the merge"""
    with tempfile.TemporaryDirectory() as tmp:
        git("clone", "-q", str(w.bare), tmp)
        git("checkout", "-q", branch, cwd=tmp)
        git("-c", "user.name=a", "-c", "user.email=a", "merge", "-q", "--no-ff", "--no-edit",
            f"origin/{BRANCH}", cwd=tmp)
        for name, text in extra.items():
            (Path(tmp) / name).write_text(text)
        git("add", "-A", cwd=tmp)
        git("-c", "user.name=a", "-c", "user.email=a", "commit", "-q", "--amend", "--no-edit",
            cwd=tmp)
        git("push", "-q", "origin", f"HEAD:refs/heads/{branch}", cwd=tmp)
        return git("rev-parse", "HEAD", cwd=tmp).stdout.strip()


def test_a_merge_commit_that_is_not_a_clean_sync_resets_the_verdict(w):
    one = w.work("t-00000001", {"one.txt": "1\n"})
    w.drive(lambda: (w.pr_row(one) or {"review_state": None})["review_state"] == "assigned",
            approve=False)
    w.approve(one)
    w.commit(BRANCH, {"other.txt": "o\n"})
    dirty = _author_merge(w, f"{W}/t-00000001", {"evil.txt": "inside the merge\n"})
    w.drive(w.integrated("t-00000001"))
    assert w.sessions.reviewers(one)[-1] == dirty
    assert "review reset" in _actions(w)


def test_an_author_push_inside_the_update_branch_window_resets_the_verdict(w, monkeypatch):
    one = w.work("t-00000001", {"one.txt": "1\n"})
    w.drive(lambda: (w.pr_row(one) or {"review_state": None})["review_state"] == "assigned",
            approve=False)
    w.approve(one)
    w.commit(BRANCH, {"other.txt": "o\n"})
    pushed = []

    def author_pushes(name: str) -> None:
        if name == "queue.update_branch.done" and not pushed:
            pushed.append(w.commit(f"{W}/t-00000001", {"late.txt": "late\n"}))

    monkeypatch.setattr(qs, "HOOK", author_pushes)
    w.drive(w.integrated("t-00000001"))
    assert pushed and len(w.sessions.reviewers(one)) == 2
    assert contains(w.bare, pushed[0], w.sessions.reviewers(one)[-1])


# -- 2. a merged PR counts only if it is this task's own ---------------------------------------


def test_a_merged_pr_of_another_task_is_refused_and_its_branch_kept(w):
    """Reviewer's reproduction 2"""
    one = w.work("t-00000001", {"one.txt": "1\n"})
    w.drive(w.integrated("t-00000001"))
    b2 = w.add_task("t-00000002")
    tip = w.commit(b2, {"two.txt": "2\n"}, start=BRANCH)
    w.deliver("t-00000002", one)
    w.tick()
    w.tick()
    assert w.task("t-00000002")["state"] == "repair"
    assert w.task("t-00000002")["reason"] == "bad_pr"
    assert w.head(b2) == tip
    assert w.events("integrated")[-1]["task_id"] == "t-00000001"


def test_an_integrated_tasks_branch_with_new_commits_is_kept(w):
    w.work("t-00000001", {"one.txt": "1\n"})
    w.drive(w.integrated("t-00000001"))
    assert w.head(f"{W}/t-00000001") is None
    late = w.commit(f"{W}/t-00000001", {"late.txt": "after the merge\n"}, start=BRANCH)
    w.tick()
    w.tick()
    assert w.head(f"{W}/t-00000001") == late
    assert len([m for m in w.messages() if "kept" in m]) == 1


def test_a_squash_merged_branch_is_deleted_by_its_recorded_head(w):
    w.gh.set_merge_methods(REPO, squash=True, merge=False, rebase=False)
    w.work("t-00000001", {"one.txt": "1\n"})
    w.drive(w.integrated("t-00000001"))
    assert w.head(f"{W}/t-00000001") is None  # not an ancestor, but the merged PR's own head


# -- 3. and 6. the local test command: opt-in, detached, credential-stripped -------------------


def test_test_cmd_is_opt_in(conn, tmp_path, fake_gh):
    w = world(conn, tmp_path, fake_gh, ci_checks=[], test_cmd="true")
    queue.set_local_tests(conn, OID, False)
    w.work("t-00000001", {"one.txt": "1\n"})
    for _ in range(3):
        w.tick()
    assert w.task("t-00000001")["state"] == "in_queue"
    assert "no CI signal" in w.results[-1].waiting["t-00000001"]
    assert len([m for m in w.messages() if "no CI signal" in m]) == 1
    assert qs.get(conn, qs.key(OID, "tests")) is None


def test_the_test_command_cannot_authenticate(conn, tmp_path, fake_gh, monkeypatch):
    home = tmp_path / "user-home"
    (home / ".config" / "gh").mkdir(parents=True)
    (home / ".config" / "gh" / "hosts.yml").write_text("github.com:\n  oauth_token: x\n")
    (home / ".gitconfig").write_text("[credential]\n\thelper = store\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GH_TOKEN", "secret-gh")
    monkeypatch.setenv("GITHUB_TOKEN", "secret-github")
    monkeypatch.setenv("SSH_AUTH_SOCK", str(tmp_path / "agent.sock"))
    stub = tmp_path / "stub"
    stub.mkdir()
    (stub / "gh").write_text(
        "#!/bin/sh\n"
        'if [ -n "$GH_TOKEN$GITHUB_TOKEN" ] || [ -f "$HOME/.config/gh/hosts.yml" ] || '
        '[ -f "${GH_CONFIG_DIR:-/nonexistent}/hosts.yml" ]; then echo "Logged in"; exit 0; fi\n'
        'echo "You are not logged into any GitHub hosts." >&2; exit 1\n')
    (stub / "gh").chmod(0o755)
    report = tmp_path / "report.txt"
    command = (
        f'exec > {report} 2>&1; '
        'if git push origin HEAD:refs/heads/stolen; then echo PUSHED; fi; '
        f'if PATH={stub}:$PATH gh auth status; then echo AUTHED; fi; '
        'echo "HOME=$HOME"; echo "HELPER=$(git config --get credential.helper)"; '
        'echo "SOCK=$SSH_AUTH_SOCK"; echo "TOKEN=$GH_TOKEN$GITHUB_TOKEN"; '
        'echo "PROMPT=$GIT_TERMINAL_PROMPT"; true')
    w = world(conn, tmp_path, fake_gh, ci_checks=[], test_cmd=command)
    w.work("t-00000001", {"one.txt": "1\n"})
    w.drive(lambda: report.exists() and "PROMPT=" in report.read_text())
    text = report.read_text()
    assert "PUSHED" not in text and "AUTHED" not in text, text
    assert "not logged into" in text
    assert w.head("stolen") is None
    assert f"HOME={home}" not in text and "HOME=" in text
    assert "HELPER=\n" in text and "SOCK=\n" in text and "TOKEN=\n" in text
    assert "PROMPT=0" in text


def test_the_test_command_runs_detached_and_is_killed_at_the_deadline(conn, tmp_path, fake_gh):
    marker = tmp_path / "started"
    w = world(conn, tmp_path, fake_gh, ci_checks=[], ci_timeout_min=1,
              test_cmd=f"touch {marker}; sleep 30")
    w.work("t-00000001", {"one.txt": "1\n"})
    started = time.monotonic()
    w.tick(wait_tests=False)
    assert time.monotonic() - started < 10  # the tick does not wait for the command
    run = qs.get(conn, qs.key(OID, "tests"))
    assert run and run["pid"] and Path(run["log"]).parent.name == "tests"
    assert str(Path(run["log"])).startswith(os.environ["CLUSTER_HOME"])
    w.tick(wait_tests=False)
    assert "test command running" in w.results[-1].waiting["t-00000001"]
    w.tick(advance=120, wait_tests=False)  # past the CI deadline: killed, PR paused
    assert qs.get(conn, qs.key(OID, "tests")) is None
    assert _reaped(int(run["pid"]))
    assert w.task("t-00000001")["state"] == "in_queue"
    assert any("CI timed out" in m for m in w.messages())


def _reaped(pid: int, timeout: float = 10.0) -> bool:
    """The killed child ended (reaped here, or already gone)"""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            done, _ = os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            return True
        if done:
            return True
        time.sleep(0.05)
    return False


# -- 4. skipped checks pass --------------------------------------------------------------------


def test_a_skipped_required_check_counts_as_passing(w):
    one = w.work("t-00000001", {"one.txt": "1\n"})
    for _ in range(25):
        if w.task("t-00000001")["state"] == "integrated":
            break
        w.gh.set_checks(w.pr(one)["headRefOid"], {"ci": "SKIPPED"})
        w.approve(one)
        w.tick()
    assert w.task("t-00000001")["state"] == "integrated"


# -- 5. the lease ------------------------------------------------------------------------------


def test_renew_is_only_ever_as_the_owner(w):
    assert qs.claim(w.conn, OID, "a", 10.0)
    ctx = qs.Ctx(conn=w.conn, order_id=OID, cluster_id=CID, project="p", repo=REPO,
                 default_branch=DEFAULT, branch=BRANCH, clone=w.clone, sessions=w.sessions,
                 home=None, now=20.0, owner="b", result=qs.TickResult(OID))
    with pytest.raises(qs.LeaseLost):
        qs.renew(ctx)
    assert qs.get(w.conn, qs.key(OID, "claim"))["owner"] == "a"


# -- 7. errors inside a tick, and the final PR's text ------------------------------------------


def test_a_gh_error_inside_tick_is_recorded_and_told_once(w, monkeypatch):
    w.work("t-00000001", {"one.txt": "1\n"})

    def broken(*_a, **_k):
        raise ghcmd.GhError(["pr", "view"], 1, "", "HTTP 401: Bad credentials")

    monkeypatch.setattr(ghcmd, "view", broken)
    for _ in range(3):
        r = w.tick()
        assert r.error and "Bad credentials" in r.error
    assert len(w.events("queue_error")) == 1
    assert len([m for m in w.messages() if "Bad credentials" in m]) == 1


@pytest.mark.parametrize("over", [False, True], ids=["whole", "cut"])
def test_a_long_summary_reaches_the_final_pr_body_whole_up_to_githubs_limit(w, over):
    """20,000 characters arrive whole, and so does the longest that fits with the footer; one
    more is cut at the end, `…` in its place, the footer kept"""
    w.work("t-00000001", {"one.txt": "1\n"})
    w.drive(w.integrated("t-00000001"))
    complete(w, summary="## A\n" + "text\n" * 4_000)
    w.tick()
    main = w.order()["main_pr"]
    body = w.pr(main)["body"]
    summary, mark, footer = body.partition("\n\n---\nOpened by the cluster")
    assert summary == "## A\n" + "text\n" * 4_000 and len(summary) > 20_000
    room = queue.BODY_MAX - len(mark + footer)
    text = "s" * (room + over)
    with db.write(w.conn):
        w.conn.execute("UPDATE commands SET args = ? WHERE verb = 'complete'",
                       (json.dumps({"summary": text}),))
    _, sent = queue._main_pr_text(_ctx(w))
    assert len(sent) == queue.BODY_MAX and sent.endswith(mark + footer)
    assert sent[:room] == (text if not over else text[:room - 1] + "…")


def test_the_final_pr_text_goes_by_file_within_githubs_limits(w):
    w.work("t-00000001", {"one.txt": "1\n"})
    w.drive(w.integrated("t-00000001"))
    with db.write(w.conn):
        w.conn.execute("UPDATE orders SET title = ? WHERE order_id = ?",
                       ("--draft " + "t" * 400, OID))
    complete(w, summary="- a leading dash\n" + "s" * 70000)
    w.tick()
    main = w.order()["main_pr"]
    pr = w.pr(main)
    assert pr["title"].startswith("--draft ") and len(pr["title"]) == queue.TITLE_MAX
    assert pr["body"].startswith("- a leading dash") and len(pr["body"]) <= queue.BODY_MAX
    [create] = [c["argv"] for c in w.gh.calls() if c["argv"][:2] == ["pr", "create"]
                and f"--base={DEFAULT}" in c["argv"]]
    assert any(a.startswith("--body-file=") for a in create)
    assert any(a.startswith("--title=--draft") for a in create)
    assert not any(a == "--body" for a in create)


# -- 8. the ready_for_main <-> finishing cycle is bounded --------------------------------------


def test_the_default_branch_moving_re_syncs_at_most_once_per_interval(w):
    queue.set_resync_interval(w.conn, OID, 600)
    w.work("t-00000001", {"one.txt": "1\n"})
    w.drive(w.integrated("t-00000001"))
    complete(w)
    w.drive(lambda: w.order()["state"] == "ready_for_main", approve=False)
    w.commit(DEFAULT, {"a.txt": "a\n"})
    w.tick()
    assert w.order()["state"] == "finishing"
    assert w.results[-1].waiting[OID].startswith(f"re-syncing with {DEFAULT}")
    w.drive(lambda: w.order()["state"] == "ready_for_main", approve=False)
    w.commit(DEFAULT, {"b.txt": "b\n"})
    w.tick()
    assert w.order()["state"] == "ready_for_main"
    assert f"re-syncing with {DEFAULT} in" in w.results[-1].waiting[OID]
    w.tick(advance=600)
    assert w.order()["state"] == "finishing"


def test_a_conflicting_default_branch_re_syncs_at_once(w):
    queue.set_resync_interval(w.conn, OID, 600)
    w.work("t-00000001", {"one.txt": "1\n"})
    w.drive(w.integrated("t-00000001"))
    complete(w)
    w.drive(lambda: w.order()["state"] == "ready_for_main", approve=False)
    w.commit(DEFAULT, {"a.txt": "a\n"})
    w.tick()
    w.drive(lambda: w.order()["state"] == "ready_for_main", approve=False)
    w.commit(DEFAULT, {"one.txt": "conflicts\n"})
    w.tick()
    assert w.order()["state"] == "finishing"


# -- 10. a cancelled task's PR -----------------------------------------------------------------


def test_a_cancelled_tasks_pr_is_never_taken_and_is_closed(w):
    one = w.work("t-00000001", {"one.txt": "1\n"})
    with db.write(w.conn):
        machines.move_task(w.conn, "t-00000001", "in_queue", "cancelled", reason="cancel",
                           now=w.now)
    w.gh.set_checks(w.pr(one)["headRefOid"], {"ci": "SUCCESS"})
    for _ in range(3):
        w.tick()
    assert w.pr(one)["state"] == "CLOSED"
    assert w.gh.merge_calls() == []
    assert w.sessions.reviewers(one) == []
    closes = [c for c in w.gh.calls() if c["argv"][:2] == ["pr", "close"]]
    assert len(closes) == 1


def test_the_final_pr_is_never_closed_by_the_cluster(w):
    w.work("t-00000001", {"one.txt": "1\n"})
    w.drive(w.integrated("t-00000001"))
    complete(w)
    w.tick()
    main = w.order()["main_pr"]
    with pytest.raises(ghcmd.Refused):
        ghcmd.close_pr(REPO, main, base=BRANCH, default_branch=DEFAULT, protected=[main])
    with pytest.raises(ghcmd.Refused):
        ghcmd.close_pr(REPO, main, base=BRANCH, default_branch=DEFAULT)  # based on DEFAULT
    assert w.pr(main)["state"] == "OPEN"
    assert not any(c["argv"][:2] == ["pr", "close"] for c in w.gh.calls())


def test_the_guard_sees_a_merge_into_the_default_branch(w):
    """The autouse guard itself: a merge of a PR into the default branch is caught"""
    w.work("t-00000001", {"one.txt": "1\n"})
    w.drive(w.integrated("t-00000001"))
    complete(w)
    w.tick()
    main = w.order()["main_pr"]
    subprocess.run(["gh", "pr", "merge", str(main), "--repo", REPO, "--merge"],
                   capture_output=True, check=True)
    assert default_branch_violations(w.gh)
    # leave the log clean for the autouse check: this call was the test's, not the cluster's
    log = w.gh.state.dir / "calls.jsonl"
    log.write_text("\n".join(line for line in log.read_text().splitlines()
                             if '"merge"' not in line or f'"{main}"' not in line) + "\n")


# -- 11. reviewer brief omits verified test_cmd (S13) ------------------------------------------


def _ctx(w: World) -> qs.Ctx:
    return qs.Ctx(conn=w.conn, order_id=OID, cluster_id=CID, project="p", repo=REPO,
                  default_branch=DEFAULT, branch=BRANCH, clone=w.clone, sessions=w.sessions,
                  home=None, now=w.now, owner="test", result=qs.TickResult(OID))


def test_review_brief_omits_test_cmd_after_local_test_cmd_passes(conn, tmp_path, fake_gh):
    w = world(conn, tmp_path, fake_gh, ci_checks=[], test_cmd="true # local-suite")
    one = w.work("t-00000001", {"one.txt": "1\n"})
    w.drive(lambda: (w.pr_row(one) or {"review_state": None})["review_state"] == "assigned",
            green=False, approve=False)
    head = w.pr(one)["headRefOid"]
    [brief] = w.sessions.reviewer_briefs(one)
    assert w.pr_row(one)["verified_sha"] == head
    assert w.pr_row(one)["test_state"] == "green"
    assert "Tests:" not in brief
    assert "local-suite" not in brief
    assert (f"CI/tests already passed on {head}; inspect diff and code only, "
            "do not re-run the test suite.") in brief


def test_review_brief_omits_test_cmd_after_hosted_ci_passes(conn, tmp_path, fake_gh):
    w = world(conn, tmp_path, fake_gh, ci_checks=["ci"], test_cmd="uv run pytest")
    queue.set_local_tests(conn, OID, False)
    one = w.work("t-00000001", {"one.txt": "1\n"})
    w.drive(lambda: (w.pr_row(one) or {"review_state": None})["review_state"] == "assigned",
            approve=False)
    head = w.pr(one)["headRefOid"]
    [brief] = w.sessions.reviewer_briefs(one)
    assert w.pr_row(one)["verified_sha"] == head
    assert w.pr_row(one)["ci_state"] == "green"
    assert w.pr_row(one)["test_state"] is None
    assert "Tests:" not in brief
    assert "uv run pytest" not in brief
    assert (f"CI/tests already passed on {head}; inspect diff and code only, "
            "do not re-run the test suite.") in brief


def test_review_brief_omits_test_cmd_when_both_hosted_and_local_ci_pass(conn, tmp_path, fake_gh):
    w = world(conn, tmp_path, fake_gh, ci_checks=["ci"], test_cmd="true # both-signals")
    one = w.work("t-00000001", {"one.txt": "1\n"})
    w.drive(lambda: (w.pr_row(one) or {"review_state": None})["review_state"] == "assigned",
            approve=False)
    head = w.pr(one)["headRefOid"]
    [brief] = w.sessions.reviewer_briefs(one)
    assert w.pr_row(one)["verified_sha"] == head
    assert w.pr_row(one)["ci_state"] == "green"
    assert w.pr_row(one)["test_state"] == "green"
    assert "Tests:" not in brief
    assert "both-signals" not in brief
    assert (f"CI/tests already passed on {head}; inspect diff and code only, "
            "do not re-run the test suite.") in brief


def test_review_brief_includes_test_cmd_when_no_automated_signal_ran(conn, tmp_path, fake_gh):
    w = world(conn, tmp_path, fake_gh, ci_checks=[], test_cmd="uv run pytest")
    queue.set_local_tests(conn, OID, False)
    head = "a" * 40
    ctx = _ctx(w)

    # No PR row yet: neither hosted ci_checks nor local test_cmd verified head.
    brief = queue._review_brief(ctx, 7, head)
    assert brief == f"Review PR #7 into {BRANCH} at {head}. Tests: `uv run pytest`."
    assert "already passed" not in brief

    # Even with a PR row whose ci_state is green, empty ci_checks + no local test_state=green
    # means no automated signal verified head.
    with db.write(conn):
        conn.execute(
            "INSERT INTO prs (order_id, number, base, head_sha, verified_sha, ci_state,"
            " test_state, state, review_state, created_at, updated_at)"
            " VALUES (?, 7, ?, ?, ?, 'green', NULL, 'open', 'none', 1, 1)",
            (OID, BRANCH, head, head))
    assert queue._review_brief(ctx, 7, head) == (
        f"Review PR #7 into {BRANCH} at {head}. Tests: `uv run pytest`.")

    # Local tests enabled, still pending -> not verified.
    queue.set_local_tests(conn, OID, True)
    with db.write(conn):
        conn.execute("UPDATE prs SET test_state = 'pending' WHERE order_id = ? AND number = 7",
                     (OID,))
    assert queue._review_brief(ctx, 7, head) == (
        f"Review PR #7 into {BRANCH} at {head}. Tests: `uv run pytest`.")

    # Verified on an older SHA, not the head being reviewed -> not verified.
    with db.write(conn):
        conn.execute("UPDATE orders SET ci_checks = '[\"ci\"]' WHERE order_id = ?", (OID,))
        conn.execute(
            "UPDATE prs SET verified_sha = ?, ci_state = 'green', test_state = 'green'"
            " WHERE order_id = ? AND number = 7", ("b" * 40, OID))
    assert queue._review_brief(ctx, 7, head) == (
        f"Review PR #7 into {BRANCH} at {head}. Tests: `uv run pytest`.")

    # Explicit signal override works cleanly for direct callers.
    assert (f"CI/tests already passed on {head}; inspect diff and code only, "
            "do not re-run the test suite.") in queue._review_brief(ctx, 7, head, verified=True)
    assert "Tests:" not in queue._review_brief(ctx, 7, head, verified=True)
    assert queue._review_brief(ctx, 7, head, verified=False) == (
        f"Review PR #7 into {BRANCH} at {head}. Tests: `uv run pytest`.")


# -- 10. experiment draft final PRs, metadata header & diff_stat caching (Decision E7)


def test_experiment_final_pr_is_draft_with_header_and_cached_diff_stat(w):
    base_sha = w.head(DEFAULT)
    assert base_sha is not None
    with db.write(w.conn):
        w.conn.execute(
            "UPDATE orders SET experiment_id = ?, base_sha = ? WHERE order_id = ?",
            ("exp-12345678", base_sha, OID))
        w.conn.execute(
            "INSERT INTO experiments (exp_id, project, repo, default_branch, title, brief,"
            " base_sha, state, spec_hash, created_at, updated_at)"
            " VALUES ('exp-12345678', 'p', ?, ?, 'Exp', 'brief', ?, 'running', 'sh', 1, 1)",
            (REPO, DEFAULT, base_sha))
        w.conn.execute(
            "INSERT INTO experiment_arms (exp_id, arm_name, arm_order, order_id, profile_json,"
            " harness_spec_json, created_at) VALUES ('exp-12345678', 'subcluster', 1, ?, '{}',"
            " ?, 1)",
            (OID, json.dumps({"kind": "bundle", "label": "default@1+subcluster"})))
    w.work("t-00000001", {"one.txt": "line1\nline2\n", "two.txt": "x\n"})
    w.drive(w.integrated("t-00000001"))
    complete(w, summary="Implemented feature cleanly")
    w.tick()

    main = w.order()["main_pr"]
    assert main is not None
    pr = w.pr(main)
    assert pr["isDraft"] is True
    expected_header = (
        f"Experiment: exp-12345678 | Arm: subcluster | Harness: default@1+subcluster |"
        f" Base SHA: {base_sha[:12]}"
    )
    assert pr["body"].startswith(expected_header + "\n\nImplemented feature cleanly")
    [create] = [c["argv"] for c in w.gh.calls() if c["argv"][:2] == ["pr", "create"]
                and f"--base={DEFAULT}" in c["argv"]]
    assert "--draft" in create
    assert not any(a == "--label" or a.startswith("--label=") for a in create)

    arm_row = w.conn.execute(
        "SELECT diff_stat_json FROM experiment_arms WHERE order_id = ?", (OID,)
    ).fetchone()
    assert arm_row["diff_stat_json"] is not None
    stat = json.loads(arm_row["diff_stat_json"])
    assert stat == {
        "files_changed": 2,
        "insertions": 3,
        "deletions": 0,
        "head_sha": w.head(BRANCH),
    }


def test_experiment_final_pr_header_falls_back_without_arm_row(w):
    base_sha = w.head(DEFAULT)
    assert base_sha is not None
    with db.write(w.conn):
        w.conn.execute(
            "UPDATE orders SET experiment_id = ?, base_sha = ?, bundle = 'custom@2'"
            " WHERE order_id = ?",
            ("exp-99999999", base_sha, OID))
    w.work("t-00000001", {"one.txt": "1\n"})
    w.drive(w.integrated("t-00000001"))
    complete(w, summary="Fallback check")
    w.tick()
    pr = w.pr(w.order()["main_pr"])
    assert pr["isDraft"] is True
    assert pr["body"].startswith(
        f"Experiment: exp-99999999 | Arm: - | Harness: custom@2 | Base SHA: {base_sha[:12]}\n\n"
    )


def test_non_experiment_final_pr_stays_non_draft_without_banner(w):
    w.work("t-00000001", {"one.txt": "1\n"})
    w.drive(w.integrated("t-00000001"))
    complete(w, summary="Normal order summary")
    w.tick()
    pr = w.pr(w.order()["main_pr"])
    assert pr["isDraft"] is False
    assert pr["body"].startswith("Normal order summary")
    assert "Experiment:" not in pr["body"]
    [create] = [c["argv"] for c in w.gh.calls() if c["argv"][:2] == ["pr", "create"]
                and f"--base={DEFAULT}" in c["argv"]]
    assert "--draft" not in create
