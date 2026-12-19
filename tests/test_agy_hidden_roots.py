"""A repository that tracks another vendor's skill root (`.claude/skills`) runs on agy: the
clone and each task worktree of an agy order leave the roots agy would load but does not own
out of the working tree (a sparse checkout, `cluster.sparse`), never out of git; a Claude
order on the same repository sees and edits them (docs/vendors.md 4.4, V34)"""

import json
import re
from pathlib import Path

import pytest
from gitfix import commit_to, git, make_remote
from supfix import DEFAULT, cluster_bin_for_test, hermetic_path, make
from test_agy_holder import CID, SID
from test_agy_supervisor import AgyWorld

from cluster import guards, harness, layout, sparse
from cluster.adapter import Runtime
from cluster.vendors import agy

SKILL = ".claude/skills/x/SKILL.md"
CURSOR = ".cursor/skills/y/SKILL.md"


@pytest.fixture
def w(conn, cli, fake_claude, fake_agy, fake_gh, tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", hermetic_path())
    base = make(conn, cli, fake_claude, fake_gh, tmp_path,
                rt=Runtime(cluster_bin=cluster_bin_for_test(tmp_path)))
    world = AgyWorld(**{k: getattr(base, k) for k in base.__dataclass_fields__})
    world.fake = fake_agy
    commit_to(world.bare, DEFAULT, SKILL, "skill\n")
    commit_to(world.bare, DEFAULT, CURSOR, "cursor\n")
    return world


def _remote_file(bare: Path, ref: str, name: str) -> str:
    return git("--git-dir", str(bare), "show", f"{ref}:{name}").stdout


def _no_root_refusal(w: AgyWorld) -> None:
    rows = [dict(r) for r in w.conn.execute("SELECT * FROM events").fetchall()]
    assert "vendor_files_in_tree" not in json.dumps(rows, default=str)
    assert w.conn.execute("SELECT COUNT(*) FROM sessions WHERE state = 'lost'"
                          ).fetchone()[0] == 0


def test_the_hidden_roots_are_every_vendors_session_roots_less_agys_own():
    hidden = harness.hidden_roots("agy")
    assert hidden == (".claude/skills", ".cursor/skills")
    own = [r for r in agy.LOADED_ROOTS if r not in hidden]
    assert own == [".agents", ".agent", "_agents", "_agent", ".gemini/skills"]
    assert harness.hidden_roots("claude") == harness.hidden_roots("codex") == ()
    assert harness.hidden_roots(None) == harness.hidden_roots("unknown") == ()


def test_the_hidden_roots_follow_the_facts_not_a_list(monkeypatch):
    facts = dict(harness.VENDOR_FACTS)
    facts["other"] = harness.VendorFacts(cli="other", home_dirs=(".other",),
                                         tree_roots=(".other/skills",),
                                         session_roots=(".other/skills",))
    monkeypatch.setattr(harness, "VENDOR_FACTS", facts)
    assert harness.hidden_roots("agy") == (".claude/skills", ".cursor/skills",
                                           ".other/skills")
    assert harness.hidden_roots("other") == (".claude/skills", ".gemini/skills",
                                             ".cursor/skills")


def _lead_note_roots() -> tuple[str, ...]:
    line = next(x for x in agy.lead_note().splitlines() if "hide the skill roots" in x)
    return tuple(re.findall(r"`([^`]+)`", line.partition(":")[2]))


def _backstop_ctx(tmp_path: Path) -> guards.Context:
    env = agy.identity_env("/ch", SID, "worker", f"work/{CID}/t-1", "/h")
    env["PATH"] = str(tmp_path)  # no CLI installed: only the session's own vendor counts
    return guards.context(env, f"/ch/clusters/{CID}/wt/t-1")


def test_todays_hidden_backstop_and_lead_note_sets_are_one(tmp_path):
    """#163: one derivation (`harness.hidden_roots`); agy's own roots stay its own"""
    hidden = harness.hidden_roots("agy")
    assert hidden == (".claude/skills", ".cursor/skills")
    assert _backstop_ctx(tmp_path).foreign_roots == hidden
    assert _lead_note_roots() == hidden
    own = harness.VENDOR_FACTS["agy"].own_roots
    assert own == (".agents", ".agent", "_agents", "_agent", ".gemini/skills")
    assert not set(own) & set(hidden)


def test_an_extra_vendors_session_root_is_hidden_refused_and_named_alike(monkeypatch,
                                                                         tmp_path):
    """#163: a vendor declaring `session_roots` changes the sparse-checkout exclusion, the
    agy worker edit backstop and the lead instructions together"""
    facts = dict(harness.VENDOR_FACTS)
    facts["other"] = harness.VendorFacts(cli="other", home_dirs=(".other",),
                                         tree_roots=(".other/skills",),
                                         session_roots=(".other/skills",))
    monkeypatch.setattr(harness, "VENDOR_FACTS", facts)
    hidden = harness.hidden_roots("agy")
    assert hidden == (".claude/skills", ".cursor/skills", ".other/skills")
    ctx = _backstop_ctx(tmp_path)
    assert ctx.foreign_roots == hidden
    assert _lead_note_roots() == hidden
    assert harness.VENDOR_FACTS["agy"].own_roots == (
        ".agents", ".agent", "_agents", "_agent", ".gemini/skills")
    top = f"/ch/clusters/{CID}/wt/t-1"
    for r in hidden:
        refusal = guards.decide("Write", {"file_path": f"{top}/{r}/x/SKILL.md",
                                          "content": "x"}, ctx).refusal
        assert refusal is not None and refusal.rule == "foreign_root"
    # the sparse-checkout exclusion: the new root is out of the working tree
    bare = make_remote(tmp_path / "r.git")
    commit_to(bare, "trunk", ".other/skills/z/SKILL.md", "o\n")
    tree = tmp_path / "tree"
    git("clone", "-q", "--no-checkout", str(bare), str(tree))
    assert sparse.apply(tree, harness.hidden_roots("agy"))
    git("checkout", "-q", "trunk", cwd=tree)
    assert not (tree / ".other" / "skills").exists()


def test_a_sparse_tree_hides_a_root_in_any_case_and_keeps_it_in_commits(tmp_path):
    bare = make_remote(tmp_path / "r.git")
    commit_to(bare, "trunk", ".Claude/SKILLS/x/SKILL.md", "s\n")
    commit_to(bare, "trunk", ".claude/skillsets/keep.md", "k\n")
    tree = tmp_path / "tree"
    git("clone", "-q", "--no-checkout", str(bare), str(tree))
    assert sparse.apply(tree, harness.hidden_roots("agy"))
    git("checkout", "-q", "trunk", cwd=tree)
    assert not (tree / ".Claude" / "SKILLS").exists()
    assert (tree / ".claude" / "skillsets" / "keep.md").exists()  # a prefix is not the root
    (tree / "new.txt").write_text("n\n")
    git("add", "-A", cwd=tree)
    git("commit", "-q", "-a", "-m", "work", cwd=tree)
    assert git("show", "--name-status", "--format=", "HEAD", cwd=tree).stdout.split() == [
        "A", "new.txt"]
    assert git("show", "HEAD:.Claude/SKILLS/x/SKILL.md", cwd=tree).stdout == "s\n"
    # all of it again: `/*` alone, the same tree, local changes kept
    (tree / "new.txt").write_text("changed\n")
    assert sparse.apply(tree, ())
    assert (tree / ".Claude" / "SKILLS" / "x" / "SKILL.md").read_text() == "s\n"
    assert (tree / "new.txt").read_text() == "changed\n"
    # git's own config: nothing `prepush.ensure_guard` refuses
    config = git("config", "--local", "--list", cwd=tree).stdout.lower()
    assert "extensions.worktreeconfig" not in config and "include" not in config


def test_a_tree_of_a_vendor_that_hides_nothing_is_not_touched(tmp_path):
    bare = make_remote(tmp_path / "r.git")
    commit_to(bare, "trunk", SKILL, "s\n")
    tree = tmp_path / "tree"
    git("clone", "-q", str(bare), str(tree))
    assert not sparse.apply(tree, harness.hidden_roots("claude"))
    assert (tree / SKILL).exists()
    assert "sparse" not in git("config", "--local", "--list", cwd=tree).stdout.lower()


def test_an_agy_lead_and_worker_start_on_a_repo_tracking_claude_skills(w):
    w.push("o-1", "--vendor", "agy")
    w.until(lambda: w.order()["state"] == "running" and w.sessions_of("lead") != [])
    lead = w.lead()["session_id"]
    clone = layout.clone_dir(w.order()["cluster_id"])
    assert agy.found_roots(clone) == []
    assert not (clone / ".claude" / "skills").exists()
    assert not (clone / ".cursor" / "skills").exists()
    assert git("show", f"HEAD:{SKILL}", cwd=clone).stdout == "skill\n"  # in git, as it was

    code, t1 = w.as_(lead, "task", "new", "--title", "First", "--brief", "Write a.txt")
    assert code == 0, t1
    t1 = t1["task_id"]
    w.end_turn(lead)
    w.until(lambda: w.sessions_of("worker", t1) != [])
    worker = w.worker(t1)
    assert worker["vendor"] == "agy" and worker["claude_session_id"]  # its holder started
    tree = Path(worker["cwd"])
    assert agy.found_roots(tree) == [] and not (tree / ".claude" / "skills").exists()
    _no_root_refusal(w)

    # the worker's `git add -A` and commit: the PR adds a.txt and nothing else
    pr = w.work(t1, {"a.txt": "a\n"})
    branch = w.task(t1)["branch"]
    base = f"refs/heads/cluster/{w.order()['cluster_id']}"
    changed = git("--git-dir", str(w.bare), "diff", "--name-only", f"{base}...{branch}"
                  ).stdout.split()
    assert changed == ["a.txt"], (pr, changed)
    assert _remote_file(w.bare, branch, SKILL) == "skill\n"
    assert _remote_file(w.bare, branch, CURSOR) == "cursor\n"
    w.until(lambda: w.review_pending() != [] or w.task(t1)["state"] == "integrated")
    w.until(lambda: w.task(t1)["state"] == "integrated")
    assert _remote_file(w.bare, base, SKILL) == "skill\n"
    _no_root_refusal(w)


def test_cluster_sync_keeps_the_roots_hidden_in_an_agy_clone(w):
    w.push("o-1", "--vendor", "agy")
    w.until(lambda: w.order()["state"] == "running" and w.sessions_of("lead") != [])
    clone = layout.clone_dir(w.order()["cluster_id"])
    new = commit_to(w.bare, DEFAULT, SKILL, "skill v2\n")
    w.client("sync", "o-1")
    w.until(lambda: w.order()["synced_main_sha"] == new)
    head = git("rev-parse", "HEAD", cwd=clone).stdout.strip()
    assert head == git("--git-dir", str(w.bare), "rev-parse",
                       f"refs/heads/cluster/{w.order()['cluster_id']}").stdout.strip()
    assert git("show", f"HEAD:{SKILL}", cwd=clone).stdout == "skill v2\n"
    assert not (clone / ".claude" / "skills").exists() and agy.found_roots(clone) == []
    assert "S " + SKILL in git("ls-files", "-t", cwd=clone).stdout.splitlines()
    # the supervisor's own merge tree, where no session runs, has all of it
    merged = layout.worktrees_dir(w.order()["cluster_id"]) / "_sync"
    assert (merged / SKILL).read_text() == "skill v2\n"
    _no_root_refusal(w)


def test_a_claude_order_on_the_same_repo_sees_and_edits_the_skills(conn, cli, fake_claude,
                                                                   fake_gh, tmp_path):
    w = make(conn, cli, fake_claude, fake_gh, tmp_path)
    commit_to(w.bare, DEFAULT, SKILL, "skill\n")
    w.push()
    w.tick()
    assert w.order()["state"] == "running"
    clone = layout.clone_dir(w.order()["cluster_id"])
    assert (clone / SKILL).read_text() == "skill\n"
    lead = w.lead()["session_id"]
    code, t1 = w.as_(lead, "task", "new", "--title", "Skill", "--brief", "Edit the skill")
    assert code == 0, t1
    t1 = t1["task_id"]
    w.end_turn(lead)
    w.until(lambda: w.sessions_of("worker", t1) != [])
    worker = w.worker(t1)
    tree = Path(worker["cwd"])
    target = tree / SKILL
    assert target.read_text() == "skill\n"
    call = w.claude.tool(worker["short_id"], "Edit", {
        "file_path": str(target), "old_string": "skill", "new_string": "skill edited"})
    assert not call.blocked, call.reason
    target.write_text("skill edited\n")
    git("commit", "-q", "-a", "-m", "edit the skill", cwd=tree)
    branch = w.task(t1)["branch"]
    git("push", "-q", "origin", f"HEAD:refs/heads/{branch}", cwd=tree)
    assert _remote_file(w.bare, branch, SKILL) == "skill edited\n"
