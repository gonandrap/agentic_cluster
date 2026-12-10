"""The pre-push hooks with real `git push` against a local bare remote (design 3.7)

The default branch here is `trunk`, so nothing passes by assuming `main`.
"""

import pytest
from gitfix import commit_to, git, new_cluster, sha

from cluster import layout, prepush, worktrees

TASK = "t-0000000b"
CID = "k-0000000a"


@pytest.fixture
def env(conn, tmp_path):
    bare, made = new_cluster(conn, tmp_path)
    wt = worktrees.add_task_worktree(conn, "o-1", TASK, config=tmp_path / "claude.json")
    (wt / "work.txt").write_text("work\n")
    git("add", "-A", cwd=wt)
    git("commit", "-q", "-m", "work", cwd=wt)
    return bare, made, wt


def push(cwd, *args, config=()):
    argv = []
    for c in config:
        argv += ["-c", c]
    return git(*argv, "push", "origin", *args, cwd=cwd, check=False)


def head_of(wt) -> str:
    return git("rev-parse", "HEAD", cwd=wt).stdout.strip()


def ahead(made, wt) -> None:
    """A local default branch ahead of the remote's, so `--all` has it to push"""
    git("branch", "-f", "trunk", head_of(wt), cwd=made.path)


def refused(p) -> bool:
    return p.returncode != 0 and "cluster pre-push: refused" in p.stderr


def test_a_session_pushes_its_own_task_branch(env):
    bare, _, wt = env
    p = push(wt, f"HEAD:refs/heads/work/{CID}/{TASK}")
    assert p.returncode == 0, p.stderr
    assert sha(bare, f"refs/heads/work/{CID}/{TASK}") == git("rev-parse", "HEAD",
                                                            cwd=wt).stdout.strip()


@pytest.mark.parametrize("spec", [
    ["HEAD:trunk"], ["HEAD:refs/heads/trunk"], ["+HEAD:trunk"], ["+HEAD:refs/heads/trunk"],
    [":trunk"], ["--delete", "trunk"], ["--force", "HEAD:trunk"],
    ["HEAD:refs/heads/cluster/" + CID], ["HEAD:refs/heads/work/k-0000000f/" + TASK],
    ["HEAD:refs/tags/v1"], ["HEAD:refs/heads/work/" + CID],
    ["HEAD:refs/heads/work/" + CID + "/" + TASK, "HEAD:trunk"],
])
def test_a_session_push_to_anything_else_is_refused(env, spec):
    bare, _, wt = env
    before = {r: sha(bare, r) for r in ("refs/heads/trunk", f"refs/heads/cluster/{CID}")}
    p = push(wt, *spec)
    assert refused(p), p.stderr
    assert {r: sha(bare, r) for r in before} == before
    assert sha(bare, "refs/tags/v1") is None


@pytest.mark.parametrize("name", ["t-0000000c", "t-0000000c-r1", TASK + "x", TASK + "-r",
                                  TASK + "-rx"])
def test_a_task_worktree_pushes_no_other_task_s_branch(env, name):
    """The hook takes the task from the worktree's own git dir (real path), so a push from
    one task's worktree onto a sibling task's branch is refused"""
    bare, _, wt = env
    p = push(wt, f"HEAD:refs/heads/work/{CID}/{name}")
    assert refused(p), p.stderr
    assert sha(bare, f"refs/heads/work/{CID}/{name}") is None


def test_a_task_worktree_whose_admin_dir_got_a_number_pushes_its_own_branch(conn, tmp_path):
    """Review of #65: git names a worktree's admin dir after the path's last part, with a
    number when a stale dir of that name is left (here a locked one, which `worktree prune`
    keeps): the hook takes the task from the worktree's real path, not from that name"""
    bare, made = new_cluster(conn, tmp_path)
    stale = made.path / ".git" / "worktrees" / TASK
    stale.mkdir(parents=True)
    (stale / "gitdir").write_text(str(tmp_path / "gone" / ".git") + "\n")
    (stale / "locked").write_text("stale\n")
    wt = worktrees.add_task_worktree(conn, "o-1", TASK, config=tmp_path / "claude.json")
    assert (made.path / ".git" / "worktrees" / f"{TASK}1").is_dir()
    (wt / "work.txt").write_text("work\n")
    git("add", "-A", cwd=wt)
    git("commit", "-q", "-m", "work", cwd=wt)
    p = push(wt, f"HEAD:refs/heads/work/{CID}/{TASK}")
    assert p.returncode == 0, p.stderr
    assert refused(push(wt, f"HEAD:refs/heads/work/{CID}/{TASK}1"))
    assert refused(push(wt, f"HEAD:refs/heads/work/{CID}/t-0000000c"))


def test_a_task_worktree_pushes_its_reopened_branch(env):
    bare, _, wt = env
    p = push(wt, f"HEAD:refs/heads/work/{CID}/{TASK}-r2")
    assert p.returncode == 0, p.stderr


@pytest.mark.parametrize("flag", ["--all", "--mirror"])
def test_all_and_mirror_from_a_session_are_refused(env, flag):
    bare, made, wt = env
    ahead(made, wt)
    before = sha(bare, "refs/heads/trunk")
    assert refused(push(wt, flag))
    assert sha(bare, "refs/heads/trunk") == before


def test_no_verify_skips_the_hook(env):
    """Git runs no pre-push hook under `--no-verify`: refusing that flag is PreToolUse's job
    (design 3.7), not this hook's. This test records the limit."""
    bare, _, wt = env
    p = push(wt, "--no-verify", f"HEAD:refs/heads/scratch-{TASK}")
    assert p.returncode == 0
    assert sha(bare, f"refs/heads/scratch-{TASK}") is not None


@pytest.mark.parametrize("value", ["", "/nonexistent"])
def test_overriding_hooks_path_skips_the_hook(env, value):
    """`git -c core.hooksPath=<elsewhere> push` runs no cluster hook: refusing `git -c` on
    `core.hookspath` is PreToolUse's job (design 3.7). This test records the limit."""
    bare, _, wt = env
    p = push(wt, f"HEAD:refs/heads/scratch-{TASK}", config=[f"core.hooksPath={value}"])
    assert p.returncode == 0, p.stderr
    assert sha(bare, f"refs/heads/scratch-{TASK}") is not None


@pytest.mark.parametrize("spec", [
    ["HEAD:trunk"], ["HEAD:refs/heads/trunk"], ["+HEAD:trunk"], [":trunk"],
    ["--delete", "refs/heads/trunk"], ["--force", "HEAD:refs/heads/trunk"],
    ["HEAD:refs/heads/cluster/" + CID, "HEAD:trunk"],
])
def test_the_supervisor_never_pushes_the_default_branch(env, spec):
    bare, made, wt = env
    git("checkout", "-q", "--detach", head_of(wt), cwd=made.path)
    before = {r: sha(bare, r) for r in ("refs/heads/trunk", f"refs/heads/cluster/{CID}")}
    p = git("-c", prepush.supervisor_config()[0], "push", "origin", *spec, cwd=made.path,
            check=False)
    assert refused(p), p.stderr
    assert {r: sha(bare, r) for r in before} == before


@pytest.mark.parametrize("flag", ["--all", "--mirror"])
def test_the_supervisor_all_and_mirror_touching_the_default_are_refused(env, flag):
    bare, made, wt = env
    ahead(made, wt)
    before = sha(bare, "refs/heads/trunk")
    p = git("-c", prepush.supervisor_config()[0], "push", "origin", flag, cwd=made.path,
            check=False)
    assert refused(p)
    assert sha(bare, "refs/heads/trunk") == before


def test_the_supervisor_pushes_the_integration_branch_and_tags_are_unaffected(env):
    bare, made, wt = env
    new = commit_to(bare, f"cluster/{CID}", "integrated.txt", "x\n")
    git("fetch", "-q", "origin", cwd=made.path)
    head = git("rev-parse", "HEAD", cwd=wt).stdout.strip()
    git("push", "-q", "origin", f"HEAD:refs/heads/work/{CID}/{TASK}", cwd=wt)
    prepush.supervisor_push(made.path, "-q", "origin",
                            f"refs/remotes/origin/cluster/{CID}:refs/heads/cluster/{CID}")
    assert sha(bare, f"refs/heads/cluster/{CID}") == new
    # an exact compare: a tag named like the default, and a longer branch name, pass
    prepush.supervisor_push(made.path, "-q", "origin", f"{head}:refs/tags/trunk",
                            f"{head}:refs/heads/trunk2")
    assert sha(bare, "refs/tags/trunk") == head and sha(bare, "refs/heads/trunk2") == head
    prepush.supervisor_push(made.path, "-q", "origin", "--delete", f"work/{CID}/{TASK}")
    assert sha(bare, f"refs/heads/work/{CID}/{TASK}") is None


def test_the_supervisor_hook_fails_closed_without_the_default_branch_file(env):
    bare, made, _ = env
    layout.default_branch_file(CID).unlink()
    p = git("-c", prepush.supervisor_config()[0], "push", "origin",
            f"refs/remotes/origin/cluster/{CID}:refs/heads/elsewhere", cwd=made.path,
            check=False)
    assert refused(p) and "no default branch" in p.stderr
    assert sha(bare, "refs/heads/elsewhere") is None


def test_both_hooks_refuse_a_repository_outside_the_cluster_home(env, tmp_path):
    bare, _, _ = env
    other = tmp_path / "other"
    git("clone", "-q", str(bare), str(other))
    for kind in ("session", "supervisor"):
        hooks = layout.hooks_dir(kind)
        p = git("-c", f"core.hooksPath={hooks}", "push", "origin",
                f"HEAD:refs/heads/work/{CID}/{TASK}", cwd=other, check=False)
        assert refused(p) and "not a cluster clone" in p.stderr, (kind, p.stderr)
    assert sha(bare, f"refs/heads/work/{CID}/{TASK}") is None


def test_the_clone_pins_hooks_path_and_ensure_guard_restores_broken_hooks(env):
    _, made, wt = env
    session = layout.hooks_dir("session")
    assert git("config", "core.hooksPath", cwd=wt).stdout.strip() == str(session)
    assert prepush.ensure_guard(made.path) == prepush.Guard([])
    hook = session / "pre-push"
    hook.chmod(0o644)  # git skips a non-executable hook silently: fail-open
    assert prepush.ensure_guard(made.path).tampered == ["hook session/pre-push"]
    assert hook.stat().st_mode & 0o777 == 0o755
    hook.write_text("#!/bin/sh\nexit 0\n")
    (session / "planted").write_text("#!/bin/sh\n")
    (layout.hooks_dir("supervisor") / "pre-push").unlink()
    assert sorted(prepush.ensure_guard(made.path).tampered) == [
        "hook session/planted", "hook session/pre-push", "hook supervisor/pre-push"]
    assert "work/" in hook.read_text() and not (session / "planted").exists()
    assert prepush.ensure_guard(made.path) == prepush.Guard([])


@pytest.mark.parametrize("value", ["", "/tmp/elsewhere", ".husky"])
def test_reviewer_repro_a_project_script_repoints_hooks_path_and_ensure_guard_repairs_it(
        env, value):
    """A project script (a package manager's prepare step) runs `git config core.hooksPath
    <dir>` inside a worktree: it changes the whole clone, and a push to the default branch then
    passes. `ensure_guard`, run before every spawn, resume and reconcile tick, puts it back."""
    bare, made, wt = env
    trunk = sha(bare, "refs/heads/trunk")
    assert trunk is not None
    git("config", "core.hooksPath", value, cwd=wt)
    assert push(wt, "HEAD:trunk").returncode == 0  # the reproduction: the guard is gone
    assert sha(bare, "refs/heads/trunk") != trunk
    git("--git-dir", str(bare), "update-ref", "refs/heads/trunk", trunk)

    assert prepush.ensure_guard(made.path).tampered == ["core.hooksPath"]
    assert refused(push(wt, "HEAD:trunk"))
    assert sha(bare, "refs/heads/trunk") == trunk


def test_ensure_guard_repairs_a_second_hooks_path_value(env):
    _, made, wt = env
    git("config", "--add", "core.hooksPath", "/tmp/elsewhere", cwd=made.path)
    assert prepush.ensure_guard(made.path).tampered == ["core.hooksPath"]
    assert git("config", "--get-all", "core.hooksPath", cwd=wt).stdout.splitlines() == [
        str(layout.hooks_dir("session"))]


@pytest.mark.parametrize("key,value", [
    ("include.path", "/tmp/x.cfg"), ("includeIf.gitdir:/.path", "/tmp/x.cfg"),
    ("extensions.worktreeConfig", "true"),
])
def test_ensure_guard_refuses_config_that_reroutes_git_config(env, key, value):
    _, made, _ = env
    git("config", key, value, cwd=made.path)
    with pytest.raises(prepush.GuardError) as e:
        prepush.ensure_guard(made.path)
    assert e.value.error == "guard_unsafe" and e.value.problems


def test_ensure_guard_refuses_a_worktree_config_setting_hooks_path(env):
    _, made, wt = env
    common = made.path / ".git" / "worktrees" / TASK / "config.worktree"
    git("config", "--file", str(common), "core.hooksPath", "/tmp/elsewhere")
    with pytest.raises(prepush.GuardError) as e:
        prepush.ensure_guard(made.path)
    assert "config.worktree sets core.hooksPath" in e.value.problems[0]


def _project_hook(made, name, body):
    hook = made.path / ".git" / "hooks" / name
    hook.write_text("#!/bin/sh\n" + body)
    hook.chmod(0o755)
    return hook


def test_the_projects_own_hooks_in_dot_git_hooks_still_run(env, tmp_path):
    bare, made, wt = env
    log = tmp_path / "hooks.log"
    _project_hook(made, "pre-commit", f"echo pre-commit >> {log}\n")
    _project_hook(made, "pre-push", f"cat >> {log}; echo pre-push \"$1\" >> {log}\n")
    (wt / "more.txt").write_text("more\n")
    git("add", "-A", cwd=wt)
    git("commit", "-q", "-m", "more", cwd=wt)
    assert push(wt, f"HEAD:refs/heads/work/{CID}/{TASK}").returncode == 0
    lines = log.read_text().splitlines()
    assert lines[0] == "pre-commit"
    assert lines[1].split()[2] == f"refs/heads/work/{CID}/{TASK}"  # stdin passed through
    assert lines[2] == "pre-push origin"
    # the cluster's check runs first: a refused push never reaches the project's hook
    log.write_text("")
    assert refused(push(wt, "HEAD:trunk"))
    assert log.read_text() == ""


def test_a_failing_project_pre_push_refuses_the_push(env):
    bare, made, wt = env
    _project_hook(made, "pre-push", "echo project says no >&2; exit 1\n")
    p = push(wt, f"HEAD:refs/heads/work/{CID}/{TASK}")
    assert p.returncode != 0 and "project says no" in p.stderr
    assert sha(bare, f"refs/heads/work/{CID}/{TASK}") is None
