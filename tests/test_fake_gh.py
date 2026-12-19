"""The fake `gh` models the pull-request calls the merge queue makes"""

import json
import subprocess

import pytest
from fakes.fake_gh import EXIT_PENDING, init_remote
from gitfix import clean_git_env

REPO = "owner/project"


def gh(*args, cwd=None, check=True):
    p = subprocess.run(["gh", *args, "--repo", REPO] if args[0] == "pr" else ["gh", *args],
                       cwd=cwd, capture_output=True, text=True)
    if check:
        assert p.returncode == 0, p.stderr
    return p


def git(*args, cwd):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t", *args], cwd=cwd,
                          env=clean_git_env(), capture_output=True, text=True,
                          check=True).stdout.strip()


@pytest.fixture
def remote(tmp_path, fake_gh):
    bare = init_remote(tmp_path / "remote.git", {"a.txt": "one\n"})
    fake_gh.add_repo(REPO, bare)
    clone = tmp_path / "clone"
    git("clone", "-q", str(bare), str(clone), cwd=tmp_path)
    git("push", "-q", "origin", "HEAD:cluster/k-1", cwd=clone)
    return bare, clone


def branch(clone, name, path, text, base="origin/cluster/k-1"):
    git("checkout", "-q", "-B", name, base, cwd=clone)
    (clone / path).write_text(text)
    git("add", path, cwd=clone)
    git("commit", "-qm", name, cwd=clone)
    git("push", "-q", "origin", f"HEAD:{name}", cwd=clone)
    return git("rev-parse", "HEAD", cwd=clone)


def create(head, base="cluster/k-1"):
    out = gh("pr", "create", "--base", base, "--head", head, "--title", head, "--body", "b")
    return out.stdout.strip().rsplit("/", 1)[-1]


def view(n, fields):
    return json.loads(gh("pr", "view", n, "--json", fields).stdout)


def test_create_and_view(remote, fake_gh):
    sha = branch(remote[1], "work/k-1/t-1", "b.txt", "two\n")
    n = create("work/k-1/t-1")
    pr = view(n, "number,state,baseRefName,headRefName,headRefOid,mergeable,url")
    assert pr["state"] == "OPEN" and pr["headRefOid"] == sha
    assert pr["baseRefName"] == "cluster/k-1" and pr["mergeable"] == "MERGEABLE"
    dup = gh("pr", "create", "--base", "cluster/k-1", "--head", "work/k-1/t-1", "--title",
             "x", "--body", "y", check=False)
    assert dup.returncode == 1 and "already exists" in dup.stderr


def test_checks_by_head_sha(remote, fake_gh):
    sha = branch(remote[1], "work/k-1/t-1", "b.txt", "two\n")
    n = create("work/k-1/t-1")
    assert gh("pr", "checks", n, check=False).returncode == 1  # none reported
    fake_gh.set_checks(sha, {"ci": "PENDING"})
    p = gh("pr", "checks", n, "--json", "name,state,bucket", check=False)
    assert p.returncode == EXIT_PENDING
    assert json.loads(p.stdout) == [{"name": "ci", "state": "PENDING", "bucket": "pending"}]
    fake_gh.set_checks(sha, {"ci": "FAILURE"})
    assert gh("pr", "checks", n, "--json", "bucket", check=False).returncode == 1
    fake_gh.set_checks(sha, {"ci": "SUCCESS"})
    assert json.loads(gh("pr", "checks", n, "--json", "bucket").stdout) == [{"bucket": "pass"}]


def test_squash_merge_matches_the_head(remote, fake_gh):
    bare, clone = remote
    sha = branch(clone, "work/k-1/t-1", "b.txt", "two\n")
    n = create("work/k-1/t-1")
    stale = gh("pr", "merge", n, "--squash", "--match-head-commit", "0" * 40, check=False)
    assert stale.returncode == 1 and "Head branch was modified" in stale.stderr
    gh("pr", "merge", n, "--squash", "--match-head-commit", sha)
    pr = view(n, "state,mergeCommit")
    assert pr["state"] == "MERGED"
    git("fetch", "-q", cwd=clone)
    assert git("rev-parse", "origin/cluster/k-1", cwd=clone) == pr["mergeCommit"]["oid"]
    assert git("show", "origin/cluster/k-1:b.txt", cwd=clone) == "two"
    assert git("rev-list", "--count", "origin/cluster/k-1", cwd=clone) == "2"  # squashed


def test_conflict_blocks_merge_and_update_branch(remote, fake_gh):
    _, clone = remote
    first = branch(clone, "work/k-1/t-1", "a.txt", "left\n")
    branch(clone, "work/k-1/t-2", "a.txt", "right\n")
    n1, n2 = create("work/k-1/t-1"), create("work/k-1/t-2")
    gh("pr", "merge", n1, "--squash", "--match-head-commit", first)
    assert view(n2, "mergeable")["mergeable"] == "CONFLICTING"
    up = gh("pr", "update-branch", n2, check=False)
    assert up.returncode == 1 and "conflict" in up.stderr
    p = gh("pr", "merge", n2, "--squash", check=False)
    assert p.returncode == 1 and "not mergeable" in p.stderr


def test_update_branch_moves_the_head(remote, fake_gh):
    _, clone = remote
    first = branch(clone, "work/k-1/t-1", "b.txt", "b\n")
    branch(clone, "work/k-1/t-2", "c.txt", "c\n")
    n1, n2 = create("work/k-1/t-1"), create("work/k-1/t-2")
    before = view(n2, "headRefOid")["headRefOid"]
    gh("pr", "merge", n1, "--squash", "--match-head-commit", first)
    gh("pr", "update-branch", n2)
    assert view(n2, "headRefOid")["headRefOid"] != before


def test_edit_base(remote, fake_gh):
    branch(remote[1], "work/k-1/t-1", "b.txt", "two\n")
    n = create("work/k-1/t-1")
    gh("pr", "edit", n, "--base", "main")
    assert view(n, "baseRefName") == {"baseRefName": "main"}
    assert gh("pr", "edit", n, "--base", "nope", check=False).returncode == 1


def test_body_file_is_kept_byte_for_byte(remote, fake_gh, tmp_path):
    """Like real gh: no newline translation, no stripping; `-` reads stdin; an edit without a
    body keeps it"""
    branch(remote[1], "work/k-1/t-1", "b.txt", "two\n")
    text = "# T\r\n\r\n## How to validate\n\n```sh\necho `x` $Y\n```\n  \n"
    f = tmp_path / "body.md"
    f.write_bytes(text.encode())
    out = gh("pr", "create", "--base", "cluster/k-1", "--head", "work/k-1/t-1", "--title", "t",
             f"--body-file={f}")
    n = out.stdout.strip().rsplit("/", 1)[-1]
    assert view(n, "body") == {"body": text}
    subprocess.run(["gh", "pr", "edit", n, "--body-file", "-", "--repo", REPO],
                   input="two\n\nlines\n", text=True, check=True, capture_output=True)
    assert view(n, "body") == {"body": "two\n\nlines\n"}
    gh("pr", "edit", n, "--title", "t2")
    assert view(n, "body") == {"body": "two\n\nlines\n"}


@pytest.mark.parametrize("status", [200, 403, 404])
def test_api_ruleset_read(fake_gh, status):
    path = f"repos/{REPO}/rulesets"
    if status != 404:
        fake_gh.set_api(path, status, [{"id": 1, "name": "main"}] if status == 200 else
                        {"message": "Upgrade to GitHub Pro"})
    p = gh("api", path, check=False)
    assert p.returncode == (0 if status == 200 else 1)
    if status == 200:
        assert json.loads(p.stdout)[0]["name"] == "main"
    else:
        assert f"(HTTP {status})" in p.stderr


def test_calls_are_recorded(fake_gh):
    gh("api", "repos/x/y/rulesets", check=False)
    assert fake_gh.calls()[-1]["argv"] == ["api", "repos/x/y/rulesets"]


def test_merge_commit_path(remote, fake_gh):
    _, clone = remote
    branch(clone, "work/k-1/t-1", "b.txt", "two\n")
    n = create("work/k-1/t-1")
    assert gh("pr", "merge", n, "--rebase", check=False).returncode == 1
    gh("pr", "merge", n, "--merge")
    git("fetch", "-q", cwd=clone)
    parents = git("rev-list", "--parents", "-n", "1", "origin/cluster/k-1", cwd=clone).split()
    assert len(parents) == 3  # a merge commit: itself and two parents


def test_required_checks_block_the_merge(remote, fake_gh):
    sha = branch(remote[1], "work/k-1/t-1", "b.txt", "two\n")
    n = create("work/k-1/t-1")
    fake_gh.set_rules(REPO, required_checks=["ci"])
    fake_gh.set_checks(sha, {"ci": "PENDING", "lint": "SUCCESS"})
    assert view(n, "mergeStateStatus") == {"mergeStateStatus": "BLOCKED"}
    p = gh("pr", "merge", n, "--squash", "--match-head-commit", sha, check=False)
    assert p.returncode == 1 and "policy prohibits" in p.stderr and "ci" in p.stderr
    required = gh("pr", "checks", n, "--required", "--json", "name", check=False)
    assert json.loads(required.stdout) == [{"name": "ci"}]
    fake_gh.set_checks(sha, {"ci": "SUCCESS"})
    assert view(n, "mergeStateStatus") == {"mergeStateStatus": "CLEAN"}
    gh("pr", "merge", n, "--squash", "--match-head-commit", sha)


def test_strict_rule_needs_the_head_up_to_date(remote, fake_gh):
    _, clone = remote
    first = branch(clone, "work/k-1/t-1", "b.txt", "b\n")
    second = branch(clone, "work/k-1/t-2", "c.txt", "c\n")
    n1, n2 = create("work/k-1/t-1"), create("work/k-1/t-2")
    fake_gh.set_rules(REPO, strict=True)
    gh("pr", "merge", n1, "--squash", "--match-head-commit", first)
    assert view(n2, "mergeStateStatus") == {"mergeStateStatus": "BEHIND"}
    p = gh("pr", "merge", n2, "--squash", "--match-head-commit", second, check=False)
    assert p.returncode == 1 and "up to date" in p.stderr
    gh("pr", "update-branch", n2)
    head = view(n2, "headRefOid")["headRefOid"]
    gh("pr", "merge", n2, "--squash", "--match-head-commit", head)


def test_mergeable_unknown_for_a_while(remote, fake_gh):
    branch(remote[1], "work/k-1/t-1", "b.txt", "two\n")
    n = create("work/k-1/t-1")
    fake_gh.mergeable_unknown(REPO, int(n), reads=2)
    states = [view(n, "mergeable")["mergeable"] for _ in range(3)]
    assert states == ["UNKNOWN", "UNKNOWN", "MERGEABLE"]


def test_view_fields(remote, fake_gh):
    bare, clone = remote
    sha = branch(clone, "work/k-1/t-1", "b.txt", "two\n")
    n = create("work/k-1/t-1")
    fake_gh.set_checks(sha, {"ci": "FAILURE"})
    pr = view(n, "baseRefOid,statusCheckRollup,mergeStateStatus")
    assert pr["baseRefOid"] == git("rev-parse", "origin/cluster/k-1", cwd=clone)
    assert pr["statusCheckRollup"][0]["conclusion"] == "FAILURE"
    assert pr["mergeStateStatus"] == "UNSTABLE"


@pytest.mark.parametrize("command", [["view"], ["checks"]])
def test_unknown_json_field_is_a_clean_error(remote, fake_gh, command):
    sha = branch(remote[1], "work/k-1/t-1", "b.txt", "two\n")
    fake_gh.set_checks(sha, {"ci": "SUCCESS"})
    n = create("work/k-1/t-1")
    p = gh("pr", *command, n, "--json", "nonsense", check=False)
    assert p.returncode == 1 and "Unknown JSON field" in p.stderr
    assert "Traceback" not in p.stderr


def test_list_by_head_and_close(remote, fake_gh):
    _, clone = remote
    branch(clone, "work/k-1/t-1", "b.txt", "b\n")
    branch(clone, "work/k-1/t-2", "c.txt", "c\n")
    n1 = create("work/k-1/t-1")
    create("work/k-1/t-2")
    listed = json.loads(gh("pr", "list", "--head", "work/k-1/t-1", "--json",
                           "number,state").stdout)
    assert listed == [{"number": int(n1), "state": "OPEN"}]
    gh("pr", "close", n1)
    assert json.loads(gh("pr", "list", "--head", "work/k-1/t-1", "--json", "number").stdout) == []
    closed = gh("pr", "list", "--head", "work/k-1/t-1", "--state", "closed", "--json", "state")
    assert json.loads(closed.stdout) == [{"state": "CLOSED"}]


def test_repo_view_reports_and_merge_enforces_allowed_methods(remote, fake_gh):
    sha = branch(remote[1], "work/k-1/t-1", "b.txt", "two\n")
    n = create("work/k-1/t-1")
    allowed = "squashMergeAllowed,mergeCommitAllowed,rebaseMergeAllowed"
    refused = gh("repo", "view", "--repo", REPO, "--json", allowed, check=False)
    assert refused.returncode == 1 and "unknown flag: --repo" in refused.stderr  # as real gh
    assert json.loads(gh("repo", "view", REPO, "--json", allowed).stdout) == {
        "squashMergeAllowed": True, "mergeCommitAllowed": True, "rebaseMergeAllowed": True}
    fake_gh.set_merge_methods(REPO, squash=True, merge=False, rebase=False)
    assert json.loads(gh("repo", "view", REPO, "--json", allowed).stdout) == {
        "squashMergeAllowed": True, "mergeCommitAllowed": False, "rebaseMergeAllowed": False}
    p = gh("pr", "merge", n, "--merge", "--match-head-commit", sha, check=False)
    assert p.returncode == 1 and "merge commits are not allowed" in p.stderr
    gh("pr", "merge", n, "--squash", "--match-head-commit", sha)
    assert [c[:2] for c in fake_gh.merge_calls()] == [["pr", "merge"], ["pr", "merge"]]


def test_a_head_pushed_into_its_base_marks_the_pr_merged(remote, fake_gh):
    _, clone = remote
    sha = branch(clone, "work/k-1/t-1", "b.txt", "two\n")
    n = create("work/k-1/t-1")
    assert view(n, "state") == {"state": "OPEN"}
    git("push", "-q", "origin", f"{sha}:refs/heads/cluster/k-1", cwd=clone)  # fast-forward
    git("push", "-q", "origin", "--delete", "work/k-1/t-1", cwd=clone)
    pr = view(n, "state,mergeCommit,headRefOid")
    assert pr == {"state": "MERGED", "mergeCommit": {"oid": sha}, "headRefOid": sha}


def test_a_pr_created_without_commits_is_not_marked_merged(remote, fake_gh):
    _, clone = remote
    git("push", "-q", "origin", "HEAD:refs/heads/work/k-1/t-1", cwd=clone)
    n = create("work/k-1/t-1")
    assert view(n, "state") == {"state": "OPEN"}
