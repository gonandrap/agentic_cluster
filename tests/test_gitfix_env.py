"""Regression tests: `gitfix` and `fake_gh` work when `queuestate.test_env()` blocks pushes."""

import os
import subprocess
from pathlib import Path

from fakes import fake_gh as fg
from gitfix import clean_git_env, commit_to, git, make_remote, sha

from cluster import queuestate

TEST_ENV_GIT_CONFIG = {
    "GIT_CONFIG_COUNT": "4",
    "GIT_CONFIG_KEY_0": "credential.helper",
    "GIT_CONFIG_VALUE_0": "",
    "GIT_CONFIG_KEY_1": "remote.origin.pushurl",
    "GIT_CONFIG_VALUE_1": queuestate.NO_PUSH_URL,
    "GIT_CONFIG_KEY_2": "core.askPass",
    "GIT_CONFIG_VALUE_2": "",
    "GIT_CONFIG_KEY_3": "core.sshCommand",
    "GIT_CONFIG_VALUE_3": "false",
    "GIT_CONFIG_PARAMETERS": f"'remote.origin.pushurl={queuestate.NO_PUSH_URL}'",
}


def test_clean_git_env_scrubs_injected_git_config_vars() -> None:
    src = {
        "PATH": "/usr/bin",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        **TEST_ENV_GIT_CONFIG,
    }
    cleaned = clean_git_env(src)
    assert cleaned["PATH"] == "/usr/bin"
    assert cleaned["GIT_CONFIG_GLOBAL"] == os.devnull
    assert cleaned["GIT_CONFIG_NOSYSTEM"] == "1"
    for key in TEST_ENV_GIT_CONFIG:
        assert key not in cleaned


def test_gitfix_helpers_succeed_under_queuestate_test_env(tmp_path: Path, monkeypatch) -> None:
    for k, v in TEST_ENV_GIT_CONFIG.items():
        monkeypatch.setenv(k, v)

    bare = make_remote(tmp_path / "remote.git", default="trunk")
    initial = sha(bare, "refs/heads/trunk")
    assert initial is not None

    next_sha = commit_to(bare, "trunk", "hello.txt", "world\n")
    assert next_sha != initial
    assert sha(bare, "refs/heads/trunk") == next_sha

    # Direct `gitfix.git("push", ...)` also succeeds under the same env
    clone = tmp_path / "clone"
    git("clone", "-q", "-b", "trunk", str(bare), str(clone))
    (clone / "direct.txt").write_text("ok\n")
    git("add", "-A", cwd=clone)
    git("commit", "-q", "-m", "direct", cwd=clone)
    git("push", "-q", "origin", "HEAD:refs/heads/feature", cwd=clone)
    assert sha(bare, "refs/heads/feature") == git("rev-parse", "HEAD", cwd=clone).stdout.strip()

    # Meanwhile, an unscrubbed `git push` in the same env is still blocked by NO_PUSH_URL
    blocked = subprocess.run(
        ["git", "push", "-q", "origin", "HEAD:refs/heads/should-fail"],
        cwd=clone, capture_output=True, text=True,
    )
    assert blocked.returncode != 0
    assert "cluster-test-command-may-not-push" in blocked.stderr
    assert sha(bare, "refs/heads/should-fail") is None


def test_queuestate_test_env_still_blocks_raw_git_push(tmp_path: Path, conn) -> None:
    bare = make_remote(tmp_path / "remote.git", default="trunk")
    clone = tmp_path / "clone"
    git("clone", "-q", "-b", "trunk", str(bare), str(clone))

    ctx = queuestate.Ctx(
        conn=conn, order_id="o-1", cluster_id="k-0000000a", project="p", repo="acme/app",
        default_branch="trunk", branch="cluster/k-0000000a", clone=clone,
        sessions=None,  # type: ignore[arg-type]
        home=tmp_path / "home", now=1.0, owner="test", result=queuestate.TickResult("o-1"),
    )
    scratch = tmp_path / "scratch-home"
    scratch.mkdir()
    env = queuestate.test_env(ctx, scratch)
    pairs = {env[f"GIT_CONFIG_KEY_{i}"]: env[f"GIT_CONFIG_VALUE_{i}"]
             for i in range(int(env["GIT_CONFIG_COUNT"]))}
    assert pairs["remote.origin.pushurl"] == queuestate.NO_PUSH_URL

    blocked = subprocess.run(
        ["git", "push", "-q", "origin", "HEAD:refs/heads/blocked"],
        cwd=clone, env=env, capture_output=True, text=True,
    )
    assert blocked.returncode != 0
    assert "cluster-test-command-may-not-push" in blocked.stderr
    assert sha(bare, "refs/heads/blocked") is None


def test_fake_gh_init_remote_and_merge_succeed_under_test_env(
        tmp_path: Path, monkeypatch, fake_gh) -> None:
    for k, v in TEST_ENV_GIT_CONFIG.items():
        monkeypatch.setenv(k, v)

    bare = fg.init_remote(tmp_path / "gh-remote.git")
    fake_gh.add_repo("acme/app", bare)

    clone = tmp_path / "clone"
    git("clone", "-q", "-b", "main", str(bare), str(clone))
    git("push", "-q", "origin", "HEAD:refs/heads/cluster/k-1", cwd=clone)
    git("checkout", "-q", "-b", "work/k-1/t-1", cwd=clone)
    (clone / "feat.txt").write_text("hi\n")
    git("add", "-A", cwd=clone)
    git("commit", "-q", "-m", "feat", cwd=clone)
    git("push", "-q", "origin", "HEAD:refs/heads/work/k-1/t-1", cwd=clone)

    subprocess.run(
        ["gh", "pr", "create", "--repo", "acme/app", "--base", "cluster/k-1",
         "--head", "work/k-1/t-1", "--title", "feat", "--body", "b"],
        check=True, capture_output=True,
    )
    subprocess.run(
        ["gh", "pr", "merge", "1", "--repo", "acme/app", "--squash"],
        check=True, capture_output=True,
    )
    assert sha(bare, "refs/heads/cluster/k-1") != sha(bare, "refs/heads/main")
