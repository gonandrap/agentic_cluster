"""`ghcmd`: the one wrapper for every `gh` call the queue makes"""

import subprocess

import pytest
from fakes.fake_gh import init_remote
from gitfix import clean_git_env

from cluster import ghcmd

REPO = "owner/project"


@pytest.mark.parametrize("argv", [
    ["pr", "merge", "1", "--squash"],
    ["pr", "close", "1"],
    ["pr", "edit", "1", "--base", "main"],
    ["pr", "edit", "1", "-B", "main"],
    ["pr", "edit", "1", "--base=main"],
    ["api", "repos/o/p/pulls/1/merge", "-X", "PUT"],
    ["api", "repos/o/p/pulls/1/merge", "--method=PUT"],
    ["api", "repos/o/p/git/refs", "-f", "sha=x"],
    ["api", "repos/o/p/git/refs", "--input", "f.json"],
    ["api", "graphql"],
    ["pr", "view", "1", "--repo", "other/repo"],
    ["repo", "edit", "--enable-squash-merge"],
    ["pr", "review", "1", "--approve"],
])
def test_refusals_happen_before_anything_runs(argv, monkeypatch):
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("gh ran"))
    with pytest.raises(ghcmd.Refused):
        ghcmd.run(argv, repo=REPO)


def test_a_bad_repository_is_refused():
    with pytest.raises(ghcmd.Refused):
        ghcmd.run(["pr", "view", "1"], repo="not a repo")


@pytest.mark.parametrize("kw", [
    {"base": "main", "default_branch": "main"},
    {"base": "", "default_branch": "main"},
    {"base": "cluster/k-1", "default_branch": "main", "match_head": "abc"},
    {"base": "cluster/k-1", "default_branch": "main", "method": "rebase"},
])
def test_merge_pr_refuses_the_default_branch_and_unpinned_heads(kw, monkeypatch):
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("gh ran"))
    args = {"method": "squash", "match_head": "a" * 40, **kw}
    with pytest.raises(ghcmd.Refused):
        ghcmd.merge_pr(REPO, 1, **args)


def test_merge_pr_reads_the_base_on_github_first(tmp_path, fake_gh):
    bare = init_remote(tmp_path / "r.git")
    fake_gh.add_repo(REPO, bare)
    with __import__("tempfile").TemporaryDirectory() as tmp:
        for args in (["clone", "-q", str(bare), tmp],
                     ["-C", tmp, "checkout", "-q", "-b", "work/x"],
                     ["-C", tmp, "commit", "-q", "--allow-empty", "-m", "x"],
                     ["-C", tmp, "push", "-q", "origin", "HEAD:work/x"],
                     ["-C", tmp, "push", "-q", "origin", "HEAD~1:refs/heads/cluster/k-1"]):
            subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t", *args],
                           env=clean_git_env(), check=True, capture_output=True)
    ghcmd.run(["pr", "create", "--base", "main", "--head", "work/x", "--title", "t", "--body",
               "b"], repo=REPO)
    with pytest.raises(ghcmd.Refused, match="based on 'main'"):
        ghcmd.merge_pr(REPO, 1, method="squash", match_head="a" * 40, base="cluster/k-1",
                       default_branch="main")
    assert fake_gh.merge_calls() == []
    assert [c["argv"][:3] for c in fake_gh.calls()][-1] == ["pr", "view", "--repo"]


def test_transient_failures_are_retried_with_backoff(monkeypatch):
    answers = [subprocess.CompletedProcess([], 1, "", "API rate limit exceeded"),
               subprocess.CompletedProcess([], 1, "", "HTTP 502: bad gateway"),
               subprocess.CompletedProcess([], 0, '{"number": 3}', "")]
    seen, slept = [], []
    monkeypatch.setattr(subprocess, "run", lambda argv, **k: (seen.append(argv),
                                                               answers.pop(0))[1])
    monkeypatch.setattr(ghcmd, "SLEEP", slept.append)
    assert ghcmd.view(REPO, 3, "number") == {"number": 3}
    assert slept == [2.0, 4.0]
    assert seen[0] == ["gh", "pr", "view", "--repo", REPO, "3", "--json",
                       "number,isCrossRepository,headRepositoryOwner"]


def test_a_merge_is_never_retried_blindly(monkeypatch):
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda argv, **k: (
        calls.append(argv), subprocess.CompletedProcess(argv, 1, "", "HTTP 502"))[1])
    monkeypatch.setattr(ghcmd, "SLEEP", lambda _s: None)
    with pytest.raises(ghcmd.GhError):
        ghcmd.run(["pr", "merge", "1", "--squash", "--match-head-commit", "a" * 40], repo=REPO,
                  _internal=True)
    assert len(calls) == 1


def test_the_environment_names_no_repository(monkeypatch):
    monkeypatch.setenv("GH_REPO", "evil/repo")
    assert "GH_REPO" not in ghcmd.env()


def test_required_checks_missing_is_not_green():
    run = {"__typename": "CheckRun", "name": "ci", "status": "COMPLETED",
           "conclusion": "SUCCESS"}
    assert ghcmd.required_checks([run], ["ci"]) == ("green", [], [])
    assert ghcmd.required_checks([run], ["ci", "lint"]) == ("pending", [], ["lint"])
    assert ghcmd.required_checks([], ["ci"]) == ("pending", [], ["ci"])
    failed = {**run, "conclusion": "FAILURE"}
    assert ghcmd.required_checks([failed], ["ci"]) == ("red", ["ci"], [])
    running = {**run, "status": "IN_PROGRESS", "conclusion": ""}
    assert ghcmd.required_checks([running], ["ci"])[0] == "pending"
    status = {"__typename": "StatusContext", "context": "ci", "state": "SUCCESS"}
    assert ghcmd.required_checks([status], ["ci"])[0] == "green"
    # as GitHub counts a required check: skipped and neutral pass
    skipped = {**run, "conclusion": "SKIPPED"}
    assert ghcmd.required_checks([skipped], ["ci"]) == ("green", [], [])
    neutral = {**run, "conclusion": "NEUTRAL"}
    assert ghcmd.required_checks([neutral], ["ci"]) == ("green", [], [])


def test_check_times_reads_the_earliest_start_and_latest_end():
    rollup = [
        {"name": "lint", "startedAt": "2026-12-17T10:00:00Z",
         "completedAt": "2026-12-17T10:02:00Z"},
        {"name": "test (1)", "startedAt": "2026-12-17T10:00:30Z",
         "completedAt": "0001-01-01T00:00:00Z"},  # still running: GitHub's zero time
        {"context": "docs", "startedAt": "", "state": "PENDING"},
        {"name": "odd", "startedAt": "not a time"},
    ]
    start, end = ghcmd.check_times(rollup)
    assert start == 1797501600.0 and end == 1797501720.0
    assert ghcmd.check_times([]) == (None, None) and ghcmd.check_times(None) == (None, None)


def test_a_call_killed_at_its_time_limit_is_not_retried(monkeypatch):
    calls = []

    def hang(argv, **kw):
        calls.append(kw["timeout"])
        raise subprocess.TimeoutExpired(argv, kw["timeout"])

    monkeypatch.setattr(subprocess, "run", hang)
    monkeypatch.setattr(ghcmd, "SLEEP", lambda _s: pytest.fail("slept"))
    with pytest.raises(ghcmd.GhError, match="killed after its time limit") as err:
        ghcmd.view(REPO, 1, "number")
    assert calls == [ghcmd.TIMEOUT_S] and err.value.code == 124
    assert not any(t in str(err.value).lower() for t in ("timed out", "timeout"))


def test_retries_stop_at_the_calls_budget_below_the_lease(monkeypatch):
    from cluster import queuestate
    assert ghcmd.TIMEOUT_S <= ghcmd.TOTAL_S < queuestate.CLAIM_LEASE_S
    clock = [0.0]
    limits = []

    def slow(argv, **kw):  # GitHub says "timed out" each time, after a long wait
        limits.append(kw["timeout"])
        clock[0] += kw["timeout"]
        return subprocess.CompletedProcess(argv, 1, "", "HTTP 504: request timed out")

    monkeypatch.setattr(subprocess, "run", slow)
    monkeypatch.setattr(ghcmd, "CLOCK", lambda: clock[0])
    monkeypatch.setattr(ghcmd, "SLEEP", lambda s: clock.__setitem__(0, clock[0] + s))
    with pytest.raises(ghcmd.GhError):
        ghcmd.view(REPO, 1, "number")
    assert clock[0] <= ghcmd.TOTAL_S
    assert all(0 < t <= ghcmd.TIMEOUT_S for t in limits)


@pytest.mark.parametrize("kw", [
    {"base": "main", "default_branch": "main"},
    {"base": "cluster/k-1", "default_branch": "main", "protected": [1]},
])
def test_close_pr_refuses_the_default_branch_and_the_final_pr(kw, monkeypatch):
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("gh ran"))
    with pytest.raises(ghcmd.Refused):
        ghcmd.close_pr(REPO, 1, **kw)


def test_close_pr_reads_the_base_on_github_first(monkeypatch):
    seen = []

    def answer(argv, **kw):
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, '{"baseRefName": "main", "state": "OPEN"}',
                                           "")

    monkeypatch.setattr(subprocess, "run", answer)
    with pytest.raises(ghcmd.Refused, match="based on 'main'"):
        ghcmd.close_pr(REPO, 4, base="cluster/k-1", default_branch="main")
    assert [a[1:3] for a in seen] == [["pr", "view"]]
