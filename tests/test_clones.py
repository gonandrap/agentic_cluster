"""The cluster's clone, integration branch and task worktrees (design 3.1, 3.3)"""

import json
import subprocess

import pytest
from gitfix import commit_to, git, make_remote, new_cluster, order, sha

from cluster import clones, gitcmd, layout, prepush, trust, worktrees
from cluster.errors import VerbError

CID = "k-0000000a"


def test_setup_makes_the_layout_the_spec_names(conn, tmp_path, cluster_home):
    cfg = tmp_path / "claude.json"
    bare, made = new_cluster(conn, tmp_path, config=cfg)
    root = cluster_home.resolve() / "clusters" / CID
    assert made.path == root / "clone" and made.branch == f"cluster/{CID}"
    assert (root / "default-branch").read_text() == "trunk\n"
    assert (cluster_home / "hooks" / "session" / "pre-push").stat().st_mode & 0o111
    assert (cluster_home / "hooks" / "supervisor" / "pre-push").stat().st_mode & 0o111
    # the integration branch is the default branch's head, pushed
    assert sha(bare, f"refs/heads/cluster/{CID}") == sha(bare, "refs/heads/trunk") == made.head
    # HEAD detached there; no local default branch; hooks pinned outside the worktrees
    assert git("symbolic-ref", "-q", "HEAD", cwd=made.path, check=False).returncode != 0
    assert git("rev-parse", "HEAD", cwd=made.path).stdout.strip() == made.head
    assert git("for-each-ref", "refs/heads", cwd=made.path).stdout == ""
    assert git("config", "core.hooksPath", cwd=made.path).stdout.strip() == str(
        layout.hooks_dir("session"))
    assert (made.path / "README.md").exists()
    assert trust.is_trusted(made.path, config=cfg)
    assert [tuple(r) for r in conn.execute("SELECT path, order_id FROM trust")] == [
        (str(made.path), "o-1")]


@pytest.mark.parametrize("default", ["main", "develop", "trunk"])
def test_the_default_branch_is_the_callers(conn, tmp_path, default):
    bare, made = new_cluster(conn, tmp_path, default=default)
    assert sha(bare, f"refs/heads/cluster/{CID}") == sha(bare, f"refs/heads/{default}")
    assert clones.recorded_default_branch(CID) == default


def test_a_repository_whose_default_differs_from_the_orders_is_refused(conn, tmp_path):
    bare = make_remote(tmp_path / "r.git", "trunk")
    git("--git-dir", str(bare), "branch", "develop", "trunk")
    order(conn, default="develop")
    with pytest.raises(VerbError) as e:
        clones.setup_clone(conn, "o-1", str(bare), config=tmp_path / "c.json",
                           install_roles=lambda _t: None)
    assert e.value.error == "default_branch_mismatch"
    assert e.value.fields == {"recorded": "develop", "actual": "trunk"}
    assert sha(bare, f"refs/heads/cluster/{CID}") is None


@pytest.mark.parametrize("bad", ["", "-x", "a b", "a..b", "x\nmain", "k-0000000a"])
def test_bad_default_branch_names_are_refused(conn, tmp_path, bad):
    make_remote(tmp_path / "r.git", "trunk")
    order(conn, default=bad)
    with pytest.raises(VerbError):
        clones.setup_clone(conn, "o-1", str(tmp_path / "r.git"), config=tmp_path / "c.json")
    assert not layout.cluster_dir(CID).exists()


def test_setup_needs_a_starting_order(conn, tmp_path):
    make_remote(tmp_path / "r.git")
    order(conn, state="held")
    with pytest.raises(VerbError) as e:
        clones.setup_clone(conn, "o-1", str(tmp_path / "r.git"))
    assert e.value.error == "state_changed"


def test_a_cluster_home_inside_a_checkout_is_refused(conn, tmp_path, monkeypatch):
    outer = tmp_path / "checkout"
    git("init", "-q", str(outer))
    monkeypatch.setenv("CLUSTER_HOME", str(outer / "nested-home"))
    make_remote(tmp_path / "r.git")
    order(conn)
    with pytest.raises(VerbError) as e:
        clones.setup_clone(conn, "o-1", str(tmp_path / "r.git"))
    assert e.value.error == "bad_home"


def test_rerunning_a_finished_setup_changes_nothing(conn, tmp_path):
    cfg = tmp_path / "claude.json"
    bare, made = new_cluster(conn, tmp_path, config=cfg)
    events = conn.execute("SELECT count(*) FROM events").fetchone()[0]
    again = clones.setup_clone(conn, "o-1", str(bare), config=cfg)
    assert again == made
    assert conn.execute("SELECT count(*) FROM events").fetchone()[0] == events
    assert git("worktree", "list", cwd=made.path).stdout.count("\n") == 1


def test_an_existing_cluster_branch_is_never_moved(conn, tmp_path):
    bare, made = new_cluster(conn, tmp_path)
    integrated = commit_to(bare, f"cluster/{CID}", "a.txt", "a\n")
    commit_to(bare, "trunk", "b.txt", "b\n")
    again = clones.setup_clone(conn, "o-1", str(bare), config=tmp_path / "c.json")
    assert sha(bare, f"refs/heads/cluster/{CID}") == integrated == again.head


def test_a_different_source_for_the_same_clone_is_refused(conn, tmp_path):
    new_cluster(conn, tmp_path)
    other = make_remote(tmp_path / "other.git")
    with pytest.raises(VerbError) as e:
        clones.setup_clone(conn, "o-1", str(other))
    assert e.value.error == "clone_mismatch"


class Crash(Exception):
    pass


def _crash_once(monkeypatch, module, name, after=False):
    real = getattr(module, name)
    state = {"done": False}

    def wrapper(*a, **k):
        if state["done"]:
            return real(*a, **k)
        state["done"] = True
        if after:
            real(*a, **k)
        raise Crash(name)

    monkeypatch.setattr(module, name, wrapper)


CRASH_POINTS = [
    (clones, "_write_default_branch", True),
    (clones, "_clone", False),
    (clones, "_clone", True),
    (clones, "_configure", True),
    (prepush, "supervisor_push", True),
    (clones, "refresh_lead_checkout", True),
    (trust, "_update", False),
    (trust, "_update", True),
]


@pytest.mark.parametrize("module,name,after", CRASH_POINTS)
def test_a_crash_at_any_point_is_finished_by_a_rerun(conn, tmp_path, monkeypatch, module,
                                                     name, after):
    cfg = tmp_path / "claude.json"
    bare = make_remote(tmp_path / "r.git")
    order(conn)
    with monkeypatch.context() as m:
        _crash_once(m, module, name, after)
        with pytest.raises(Crash):
            clones.setup_clone(conn, "o-1", str(bare), config=cfg)
    made = clones.setup_clone(conn, "o-1", str(bare), config=cfg)
    assert sha(bare, f"refs/heads/cluster/{CID}") == sha(bare, "refs/heads/trunk") == made.head
    assert git("ls-remote", "--heads", str(bare), cwd=tmp_path).stdout.count("\n") == 2
    assert trust.is_trusted(made.path, config=cfg)
    assert conn.execute("SELECT count(*) FROM trust").fetchone()[0] == 1
    assert not (made.path.parent / "clone.partial").exists()
    assert sorted(p.name for p in made.path.parent.iterdir()) == ["clone", "default-branch"]


def test_a_half_written_partial_clone_is_replaced(conn, tmp_path):
    bare = make_remote(tmp_path / "r.git")
    order(conn)
    partial = layout.cluster_dir(CID) / "clone.partial"
    partial.mkdir(parents=True)
    (partial / "junk").write_text("x")
    made = clones.setup_clone(conn, "o-1", str(bare), config=tmp_path / "c.json")
    assert not partial.exists() and (made.path / ".git").is_dir()


def test_the_role_definitions_seam_installs_into_the_clone_untracked(conn, tmp_path):
    seen = []

    def install(tree):
        seen.append(tree)
        d = tree / ".claude" / "agents"
        d.mkdir(parents=True, exist_ok=True)
        (d / "cluster-lead.md").write_text("---\nname: cluster-lead\n---\n")

    _, made = new_cluster(conn, tmp_path, install_roles=install)
    assert seen == [made.path]
    assert git("status", "--porcelain", cwd=made.path).stdout == ""


def test_by_default_the_orders_bundle_roles_are_installed_with_step_fours_function(
        conn, tmp_path):
    _, made = new_cluster(conn, tmp_path)
    agents = made.path / ".claude" / "agents"
    assert sorted(p.name for p in agents.iterdir()) == [
        "cluster-integrator.md", "cluster-lead.md", "cluster-reviewer.md", "cluster-worker.md"]
    assert "name: cluster-lead" in (agents / "cluster-lead.md").read_text()
    assert git("status", "--porcelain", cwd=made.path).stdout == ""


# -- worktrees


def test_a_task_worktree_branches_from_the_cluster_branch(conn, tmp_path):
    cfg = tmp_path / "claude.json"
    bare, made = new_cluster(conn, tmp_path, config=cfg)
    wt = worktrees.add_task_worktree(conn, "o-1", "t-0000000b", config=cfg)
    assert wt == layout.cluster_dir(CID) / "wt" / "t-0000000b"
    assert git("symbolic-ref", "HEAD", cwd=wt).stdout.strip() == (
        f"refs/heads/work/{CID}/t-0000000b")
    assert git("rev-parse", "HEAD", cwd=wt).stdout.strip() == made.head
    assert trust.is_trusted(wt, config=cfg)
    assert worktrees.add_task_worktree(conn, "o-1", "t-0000000b", config=cfg) == wt


def test_acceptance_task_twos_worktree_contains_task_ones_integrated_commit(
        conn, tmp_path, fake_gh):
    """Design 7, step 5: on a bare remote, task 2's worktree has task 1's integrated work"""
    cfg = tmp_path / "claude.json"
    bare, made = new_cluster(conn, tmp_path, config=cfg)
    fake_gh.add_repo("acme/app", bare)
    one = worktrees.add_task_worktree(conn, "o-1", "t-00000001", config=cfg)
    (one / "feature.txt").write_text("task one\n")
    git("add", "-A", cwd=one)
    git("commit", "-q", "-m", "task one", cwd=one)
    git("push", "-q", "origin", f"HEAD:refs/heads/work/{CID}/t-00000001", cwd=one)
    subprocess.run(["gh", "pr", "create", "--repo", "acme/app", "--base", f"cluster/{CID}",
                    "--head", f"work/{CID}/t-00000001", "--title", "one", "--body", "b"],
                   check=True, capture_output=True)
    subprocess.run(["gh", "pr", "merge", "1", "--repo", "acme/app", "--squash"], check=True,
                   capture_output=True)
    integrated = sha(bare, f"refs/heads/cluster/{CID}")
    assert integrated != made.head

    two = worktrees.add_task_worktree(conn, "o-1", "t-00000002", config=cfg)
    assert (two / "feature.txt").read_text() == "task one\n"
    assert git("rev-parse", "HEAD", cwd=two).stdout.strip() == integrated
    assert sha(bare, "refs/heads/trunk") == made.head  # the default branch never moved
    assert clones.refresh_lead_checkout(made.path, CID) == (integrated, prepush.Guard([]))
    assert (made.path / "feature.txt").exists()


@pytest.mark.parametrize("task_id", ["t-1", "x-00000001", "t-0000000G", "../t-00000001"])
def test_bad_task_ids_are_refused(conn, tmp_path, task_id):
    new_cluster(conn, tmp_path)
    with pytest.raises(VerbError):
        worktrees.add_task_worktree(conn, "o-1", task_id)


def test_a_branch_containing_the_default_branch_name_is_refused(conn, tmp_path):
    bare = make_remote(tmp_path / "r.git", "beef")
    order(conn, cluster_id="k-0000000a", default="beef")
    clones.setup_clone(conn, "o-1", str(bare), config=tmp_path / "c.json")
    with pytest.raises(VerbError) as e:
        worktrees.add_task_worktree(conn, "o-1", "t-00beef00")
    assert "contains the default branch" in e.value.fields["detail"]
    with pytest.raises(VerbError):
        layout.cluster_branch("k-beef0000", "beef")


def test_a_worktree_crash_leaves_nothing_a_rerun_cannot_finish(conn, tmp_path, monkeypatch):
    cfg = tmp_path / "claude.json"
    _, made = new_cluster(conn, tmp_path, config=cfg)
    branch = f"work/{CID}/t-0000000b"
    path = layout.task_worktree(CID, "t-0000000b")
    # crash after git made the branch and worktree, before trust
    with monkeypatch.context() as m:
        _crash_once(m, trust, "trust_dirs")
        with pytest.raises(Crash):
            worktrees.add_task_worktree(conn, "o-1", "t-0000000b", config=cfg)
    assert worktrees.add_task_worktree(conn, "o-1", "t-0000000b", config=cfg) == path
    assert trust.is_trusted(path, config=cfg)
    # the branch survives but the worktree directory is gone (deleted mid-crash)
    import shutil
    shutil.rmtree(path)
    assert worktrees.add_task_worktree(conn, "o-1", "t-0000000b", config=cfg) == path
    # a directory git never registered is replaced
    worktrees.remove_task_worktree(conn, "o-1", "t-0000000b", config=cfg)
    path.mkdir(parents=True)
    (path / "junk").write_text("x")
    assert worktrees.add_task_worktree(conn, "o-1", "t-0000000b", config=cfg) == path
    assert not (path / "junk").exists()
    assert git("symbolic-ref", "HEAD", cwd=path).stdout.strip() == f"refs/heads/{branch}"


def test_removing_a_task_worktree(conn, tmp_path):
    cfg = tmp_path / "claude.json"
    _, made = new_cluster(conn, tmp_path, config=cfg)
    wt = worktrees.add_task_worktree(conn, "o-1", "t-0000000b", config=cfg)
    (wt / "dirty.txt").write_text("uncommitted\n")
    assert worktrees.remove_task_worktree(conn, "o-1", "t-0000000b", config=cfg)
    assert not wt.exists() and not trust.is_trusted(wt, config=cfg)
    assert gitcmd.out("for-each-ref", "refs/heads", cwd=made.path) == ""
    assert not worktrees.remove_task_worktree(conn, "o-1", "t-0000000b", config=cfg)
    assert json.loads(cfg.read_text())["projects"] == {
        str(made.path): {"hasTrustDialogAccepted": True}}


@pytest.mark.parametrize("name,settings", [
    (".claude/settings.json", {"disableAllHooks": True}),
    (".claude/settings.json", {"apiKeyHelper": "x"}),
    (".claude/settings.json", {"statusLine": {"type": "command", "command": "x"}}),
    (".claude/settings.json", {"enableAllProjectMcpServers": True}),
    (".claude/settings.json", {"permissions": {"defaultMode": "bypassPermissions"}}),
    (".claude/settings.json", {"env": {"GIT_DIR": "/tmp/x"}}),
    (".claude/settings.json", {"env": {"PATH": "/tmp"}}),
    (".claude/settings.local.json", {"disableAllHooks": True}),
    (".claude/settings.json", "not json"),
])
def test_guard_breaking_tracked_settings_refuse_the_order_with_nothing_pushed(
        conn, tmp_path, name, settings):
    bare = make_remote(tmp_path / "r.git")
    commit_to(bare, "trunk", name, settings if isinstance(settings, str)
              else json.dumps(settings))
    order(conn)
    with pytest.raises(VerbError) as e:
        clones.setup_clone(conn, "o-1", str(bare), config=tmp_path / "c.json")
    assert e.value.error == "bad_tracked_settings" and e.value.fields["problems"]
    assert sha(bare, f"refs/heads/cluster/{CID}") is None
    assert not trust.is_trusted(layout.clone_dir(CID), config=tmp_path / "c.json")


def test_a_project_tracking_hooks_and_ordinary_keys_sets_up_with_a_note(conn, tmp_path):
    bare = make_remote(tmp_path / "r.git")
    commit_to(bare, "trunk", ".claude/settings.json", json.dumps({
        "hooks": {"PostToolUse": [], "PreToolUse": []},
        "permissions": {"allow": ["Bash(ls)"], "defaultMode": "acceptEdits"},
        "env": {"FOO": "1"}, "model": "x"}))
    order(conn)
    made = clones.setup_clone(conn, "o-1", str(bare), config=tmp_path / "c.json")
    assert made.tracked_settings.note() == {
        "files": [".claude/settings.json"], "keys": ["env", "hooks", "model", "permissions"],
        "hook_events": ["PostToolUse", "PreToolUse"]}
    assert sha(bare, f"refs/heads/cluster/{CID}") == made.head


def test_no_tracked_settings_gives_an_empty_note(conn, tmp_path):
    _, made = new_cluster(conn, tmp_path)
    assert made.tracked_settings.note() == {"files": [], "keys": [], "hook_events": []}
    assert made.tampered == []


def test_a_worktree_on_a_tree_that_gained_refused_settings_is_refused(conn, tmp_path):
    bare, made = new_cluster(conn, tmp_path)
    commit_to(bare, f"cluster/{CID}", ".claude/settings.json", '{"disableAllHooks": true}')
    with pytest.raises(VerbError) as e:
        worktrees.add_task_worktree(conn, "o-1", "t-0000000b", config=tmp_path / "c.json")
    assert e.value.error == "bad_tracked_settings"
    assert not trust.is_trusted(layout.task_worktree(CID, "t-0000000b"),
                                config=tmp_path / "c.json")


def test_a_repair_worktree_starts_on_the_prs_own_head_branch(conn, tmp_path):
    """Design 3.10: a fresh integrator works on the PR's head branch, not a new one"""
    cfg = tmp_path / "claude.json"
    bare, made = new_cluster(conn, tmp_path, config=cfg)
    wt = worktrees.add_task_worktree(conn, "o-1", "t-0000000b", config=cfg)
    (wt / "w.txt").write_text("w\n")
    git("add", "-A", cwd=wt)
    git("commit", "-q", "-m", "w", cwd=wt)
    git("push", "-q", "origin", f"HEAD:refs/heads/work/{CID}/t-0000000b", cwd=wt)
    pushed = sha(bare, f"refs/heads/work/{CID}/t-0000000b")
    worktrees.remove_task_worktree(conn, "o-1", "t-0000000b", config=cfg)
    commit_to(bare, f"cluster/{CID}", "later.txt", "later\n")
    again = worktrees.add_task_worktree(conn, "o-1", "t-0000000b", config=cfg)
    assert git("rev-parse", "HEAD", cwd=again).stdout.strip() == pushed
    assert (again / "w.txt").exists() and not (again / "later.txt").exists()


# -- pinned base_sha (E3)


def test_setup_clone_with_base_sha_cuts_at_pinned_commit_after_default_advances(conn, tmp_path):
    from cluster import db

    bare = make_remote(tmp_path / "r.git", "trunk")
    pinned = sha(bare, "refs/heads/trunk")
    assert pinned is not None
    moved = commit_to(bare, "trunk", "later.txt", "after pin\n")
    assert moved != pinned
    order(conn, default="trunk")
    with db.write(conn):
        conn.execute("UPDATE orders SET base_sha = ? WHERE order_id = 'o-1'", (pinned,))
    made = clones.setup_clone(conn, "o-1", str(bare), config=tmp_path / "c.json",
                              install_roles=lambda _t: None)
    assert sha(bare, f"refs/heads/cluster/{CID}") == pinned == made.head
    assert sha(bare, "refs/heads/trunk") == moved
    assert not (made.path / "later.txt").exists()
    # Rerun is idempotent and never moves the existing cluster branch
    again = clones.setup_clone(conn, "o-1", str(bare), config=tmp_path / "c.json",
                               install_roles=lambda _t: None)
    assert again.head == pinned


def test_setup_clone_fetches_unadvertised_base_sha_and_checks_its_tracked_settings(conn, tmp_path):
    from cluster import db

    bare = make_remote(tmp_path / "r.git", "trunk")
    git("--git-dir", str(bare), "config", "uploadpack.allowAnySHA1InWant", "true")
    # Create a commit reachable only via a custom ref not fetched by default clone
    git("--git-dir", str(bare), "update-ref", "refs/heads/temp-pin", "refs/heads/trunk")
    pinned = commit_to(bare, "temp-pin", "pinned.txt", "from custom ref\n")
    git("--git-dir", str(bare), "update-ref", "refs/pinned/base", pinned)
    git("--git-dir", str(bare), "branch", "-D", "temp-pin")
    # Even if trunk later gains guard-breaking settings, base_sha itself is clean
    commit_to(bare, "trunk", ".claude/settings.json", '{"disableAllHooks": true}')
    order(conn, default="trunk")
    with db.write(conn):
        conn.execute("UPDATE orders SET base_sha = ? WHERE order_id = 'o-1'", (pinned,))
    made = clones.setup_clone(conn, "o-1", str(bare), config=tmp_path / "c.json",
                              install_roles=lambda _t: None)
    assert sha(bare, f"refs/heads/cluster/{CID}") == pinned == made.head
    assert (made.path / "pinned.txt").read_text() == "from custom ref\n"


def test_setup_clone_refuses_bad_tracked_settings_on_base_sha(conn, tmp_path):
    from cluster import db

    bare = make_remote(tmp_path / "r.git", "trunk")
    bad_base = commit_to(bare, "trunk", ".claude/settings.json", '{"disableAllHooks": true}')
    commit_to(bare, "trunk", ".claude/settings.json", '{}')
    order(conn, default="trunk")
    with db.write(conn):
        conn.execute("UPDATE orders SET base_sha = ? WHERE order_id = 'o-1'", (bad_base,))
    with pytest.raises(VerbError) as exc:
        clones.setup_clone(conn, "o-1", str(bare), config=tmp_path / "c.json",
                           install_roles=lambda _t: None)
    assert exc.value.error == "bad_tracked_settings"
    assert sha(bare, f"refs/heads/cluster/{CID}") is None


@pytest.mark.parametrize("bad_sha", [
    "not-a-sha",
    "-flag",
    "deadbeef",
    "A" * 40,
    "0" * 40,
])
def test_setup_clone_rejects_invalid_or_missing_base_sha(conn, tmp_path, bad_sha):
    from cluster import db

    bare = make_remote(tmp_path / "r.git", "trunk")
    order(conn, default="trunk")
    with db.write(conn):
        conn.execute("UPDATE orders SET base_sha = ? WHERE order_id = 'o-1'", (bad_sha,))
    with pytest.raises(VerbError) as exc:
        clones.setup_clone(conn, "o-1", str(bare), config=tmp_path / "c.json",
                           install_roles=lambda _t: None)
    assert exc.value.error == "bad_args"
    assert sha(bare, f"refs/heads/cluster/{CID}") is None
    assert not trust.is_trusted(layout.clone_dir(CID), config=tmp_path / "c.json")
