"""Overlap as code (design 3.9): ignore lists, path normalisation, pairing and direction, and a
real git worktree's touched paths (committed, uncommitted, untracked, renames)"""

import json
import os
import shutil
import subprocess
from pathlib import Path

import gitfix
import graph_rows as g
import pytest

from cluster import harness, overlap
from cluster.overlap import Candidate


def test_default_ignore_list_matches_the_default_bundle():
    assert list(overlap.DEFAULT_IGNORE) == harness.load_default().manifest["ignore_paths"]
    assert overlap.ignore_for(None) == overlap.DEFAULT_IGNORE


@pytest.mark.parametrize("path", [
    "uv.lock", "sub/dir/poetry.lock", "web/package-lock.json", "yarn.lock", "go.sum",
    "build.log", "logs/x/run.log", "CHANGELOG.md", "docs/CHANGELOG", "CHANGELOG-2.txt",
])
def test_hot_files_are_ignored(path):
    assert overlap.ignored(path, overlap.DEFAULT_IGNORE)


@pytest.mark.parametrize("path", ["src/app.py", "lockfile.py", "changelog_tool.py", "README.md"])
def test_ordinary_files_are_not_ignored(path):
    assert not overlap.ignored(path, overlap.DEFAULT_IGNORE)


def test_ignore_list_comes_from_the_orders_bundle(cluster_home, tmp_path):
    src = tmp_path / "bundle"
    shutil.copytree(harness.DEFAULT_BUNDLE_DIR, src)
    manifest = json.loads((src / "manifest.json").read_text())
    manifest.update(name="custom", version="2", ignore_paths=["generated/*"])
    (src / "manifest.json").write_text(json.dumps(manifest))
    harness.add(src, cluster_home)
    assert overlap.ignore_for("custom@2") == ("generated/*",)
    assert overlap.ignore_for("missing@9") == overlap.DEFAULT_IGNORE


def test_normalise_git_paths():
    assert overlap.normalise("./src/../src/a.py") == "src/a.py"
    assert overlap.normalise("../outside.py") is None
    assert overlap.normalise("  ") is None


def test_normalise_for_record(tmp_path):
    wt = tmp_path / "wt" / "t-1"
    (wt / "src").mkdir(parents=True)
    assert overlap.normalise_for_record(wt, f"{wt}/src/a.py") == "src/a.py"
    assert overlap.normalise_for_record(wt, "src/./b/../a.py") == "src/a.py"
    assert overlap.normalise_for_record(wt, f"{wt}/src/../../t-2/x.py") is None
    assert overlap.normalise_for_record(wt, "/elsewhere/a.py") is None
    assert overlap.normalise_for_record(wt, "") is None


def test_normalise_for_record_sees_through_a_symlinked_home(tmp_path):
    real = tmp_path / "real"
    (real / "wt" / "t-1" / "src").mkdir(parents=True)
    link = tmp_path / "link"
    link.symlink_to(real)
    for root in (real / "wt" / "t-1", link / "wt" / "t-1"):
        for path in (f"{real}/wt/t-1/src/a.py", f"{link}/wt/t-1/src/a.py", "src/a.py"):
            assert overlap.normalise_for_record(root, path) == "src/a.py", (root, path)


def test_cap_records_one_everything_row(conn, monkeypatch):
    g.order(conn, "o-1")
    g.task(conn, "t-1", "o-1")
    monkeypatch.setenv(overlap.MAX_PATHS_ENV, "3")
    assert overlap.max_paths() == 3
    g.touch(conn, "t-1", "a", "b")
    g.touch(conn, "t-1", "c", "d")
    rows = {r[0] for r in conn.execute("SELECT path FROM touched_paths WHERE task_id = 't-1'")}
    assert overlap.EVERYTHING in rows
    g.touch(conn, "t-1", "e")
    assert g.count(conn, "SELECT COUNT(*) FROM touched_paths WHERE path = 'e'") == 0
    monkeypatch.setenv(overlap.MAX_PATHS_ENV, "nonsense")
    assert overlap.max_paths() == overlap.DEFAULT_MAX_PATHS


def _c(tid, oid, rank, order_rank, integrated=False):
    return Candidate(tid, oid, (1.0, rank), (1.0, order_rank), integrated)


def test_pairs_direction_within_an_order_is_by_task_creation():
    a, b = _c("t-a", "o-1", 1, 1), _c("t-b", "o-1", 2, 1)
    [ov] = overlap.pairs([b, a], {"t-a": {"x.py", "y.py"}, "t-b": {"y.py", "x.py", "z.py"}})
    assert (ov.dependent, ov.target, ov.paths) == ("t-b", "t-a", ("x.py", "y.py"))


def test_pairs_direction_across_orders_is_by_order_creation():
    # the task in the later order was created first; the later ORDER still waits
    early_task_late_order = _c("t-a", "o-2", 1, 2)
    late_task_early_order = _c("t-b", "o-1", 2, 1)
    [ov] = overlap.pairs([early_task_late_order, late_task_early_order],
                         {"t-a": {"f"}, "t-b": {"f"}})
    assert (ov.dependent, ov.target) == ("t-a", "t-b")


def test_the_earlier_delivered_goes_first_within_an_order():
    early = _c("t-a", "o-1", 1, 1)  # still running
    late_queued = Candidate("t-b", "o-1", (1.0, 2), (1.0, 1), delivered=True)
    [ov] = overlap.pairs([early, late_queued], {"t-a": {"f"}, "t-b": {"f"}})
    assert (ov.dependent, ov.target) == ("t-a", "t-b")
    both = Candidate("t-a", "o-1", (1.0, 1), (1.0, 1), delivered=True)
    [ov] = overlap.pairs([both, late_queued], {"t-a": {"f"}, "t-b": {"f"}})
    assert (ov.dependent, ov.target) == ("t-b", "t-a")  # both delivered: creation order


def test_the_earlier_delivered_goes_first_across_orders():
    early = _c("t-a", "o-1", 1, 1)
    late_finishing = Candidate("t-b", "o-2", (1.0, 2), (1.0, 2), order_delivered=True)
    [ov] = overlap.pairs([early, late_finishing], {"t-a": {"f"}, "t-b": {"f"}})
    assert (ov.dependent, ov.target) == ("t-a", "t-b")


def test_everything_pairs_with_every_candidate():
    big = _c("t-a", "o-1", 1, 1)
    found = overlap.pairs([big, _c("t-b", "o-1", 2, 1), _c("t-c", "o-2", 3, 2)],
                          {"t-a": {overlap.EVERYTHING}, "t-b": {"x"}, "t-c": set()})
    assert {(o.dependent, o.target) for o in found} == {("t-b", "t-a"), ("t-c", "t-a")}
    assert all(o.everything for o in found)


def test_integrated_pairs_only_across_orders():
    done = _c("t-a", "o-1", 1, 1, integrated=True)
    same = _c("t-b", "o-1", 2, 1)
    other = _c("t-c", "o-2", 3, 2)
    found = overlap.pairs([done, same, other], {t: {"f"} for t in ("t-a", "t-b", "t-c")})
    assert {(o.dependent, o.target) for o in found} == {("t-c", "t-a"), ("t-c", "t-b")}


def test_no_shared_path_no_pair():
    assert overlap.pairs([_c("t-a", "o-1", 1, 1), _c("t-b", "o-1", 2, 1)],
                         {"t-a": {"api.py"}, "t-b": {"caller.py"}}) == []


def test_same_experiment_arms_never_pair_including_everything():
    arm_a1 = Candidate("t-a1", "exp1--a", (1.0, 1), (1.0, 1), experiment_id="exp-1")
    arm_a2 = Candidate("t-a2", "exp1--a", (1.0, 2), (1.0, 1), experiment_id="exp-1")
    arm_b = Candidate("t-b1", "exp1--b", (1.0, 3), (1.0, 2), experiment_id="exp-1")
    arm_c = Candidate("t-c1", "exp1--c", (1.0, 4), (1.0, 3), experiment_id="exp-1")
    other_exp = Candidate("t-d1", "exp2--a", (1.0, 5), (1.0, 4), experiment_id="exp-2")
    plain = Candidate("t-p1", "o-plain", (1.0, 6), (1.0, 5), experiment_id=None)

    # Identical files across 3 arms of exp-1: zero cross-arm pairs; intra-arm + unrelated kept
    found = overlap.pairs(
        [arm_a1, arm_a2, arm_b, arm_c, other_exp, plain],
        {t: {"shared.py"} for t in ("t-a1", "t-a2", "t-b1", "t-c1", "t-d1", "t-p1")},
    )
    pair_set = {(o.dependent, o.target) for o in found}
    assert ("t-a2", "t-a1") in pair_set  # intra-arm preserved
    # No cross-arm pairs inside exp-1
    exp1_arms = {"t-a1": "a", "t-a2": "a", "t-b1": "b", "t-c1": "c"}
    for dep, tgt in pair_set:
        if dep in exp1_arms and tgt in exp1_arms:
            assert exp1_arms[dep] == exp1_arms[tgt]
    # Unrelated orders (other experiment and non-experiment) still pair with exp-1 arms
    assert ("t-d1", "t-a1") in pair_set and ("t-d1", "t-b1") in pair_set
    assert ("t-p1", "t-c1") in pair_set and ("t-p1", "t-d1") in pair_set

    # EVERYTHING sentinel on arm A still never pairs with sibling arms B or C
    ev_found = overlap.pairs(
        [arm_a1, arm_a2, arm_b, arm_c, plain],
        {"t-a1": {overlap.EVERYTHING}, "t-a2": set(), "t-b1": set(), "t-c1": set(), "t-p1": set()},
    )
    assert {(o.dependent, o.target) for o in ev_found} == {("t-a2", "t-a1"), ("t-p1", "t-a1")}


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@t",
                           "-c", "commit.gpgsign=false", *args],
                          check=True, capture_output=True, text=True).stdout


def test_worktree_paths_committed_uncommitted_untracked_and_renames(tmp_path, conn):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "base")
    for name in ("a.py", "b.py", "d.py", "keep.py"):
        (repo / name).write_text(f"{name}\n" * 20)
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "base")
    _git(repo, "checkout", "-qb", "work")
    (repo / "a.py").write_text("changed\n")
    _git(repo, "mv", "b.py", "c.py")
    _git(repo, "commit", "-qam", "work")
    _git(repo, "checkout", "-q", "base")
    (repo / "g.py").write_text("on the base after the fork\n")
    _git(repo, "add", "g.py")
    _git(repo, "commit", "-qm", "base moves on")
    _git(repo, "checkout", "-q", "work")
    (repo / "d.py").write_text("uncommitted\n")
    (repo / "e.py").write_text("staged\n")
    _git(repo, "add", "e.py")
    (repo / "sub").mkdir()
    (repo / "sub" / "f.py").write_text("untracked\n")
    assert overlap.worktree_paths(repo, "base") == {
        "a.py", "b.py", "c.py", "d.py", "e.py", "sub/f.py"}

    g.order(conn, "o-1")
    g.task(conn, "t-1", "o-1")
    assert overlap.refresh_from_worktree(conn, "t-1", repo, "base", session_id="s-1") == 6
    assert overlap.refresh_from_worktree(conn, "t-1", repo, "base") == 0  # idempotent


@pytest.mark.parametrize("where", ["tree", "info"])
def test_worktree_paths_runs_no_filter_the_repository_defines(tmp_path, where):
    """The supervisor reads a session's worktree as the user, outside any sandbox: a filter
    the repository's configuration defines never runs (review of #74, F2)"""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "base")
    (repo / "a.py").write_text("a\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "base")
    _git(repo, "checkout", "-qb", "work")
    marker = tmp_path / "ran"
    prog = tmp_path / "filter.sh"
    prog.write_text(f"#!/bin/sh\necho $0 >> {marker}\ncat\n")
    prog.chmod(0o755)
    _git(repo, "config", "filter.evil.clean", str(prog))
    _git(repo, "config", "filter.evil.process", str(prog))
    if where == "tree":
        (repo / ".gitattributes").write_text("* filter=evil\n")
    else:
        (repo / ".git" / "info").mkdir(exist_ok=True)
        (repo / ".git" / "info" / "attributes").write_text("* filter=evil\n")
    (repo / "a.py").write_text("b\n")
    (repo / "a.py").write_text("a\n")
    (repo / "u.py").write_text("u\n")
    paths = overlap.worktree_paths(repo, "base")
    assert not marker.exists(), marker.read_text()
    assert "u.py" in paths


@pytest.mark.parametrize("trap", gitfix.LAZY_FETCH_TRAPS)
def test_worktree_paths_fetches_nothing_for_a_promisor(tmp_path, trap):
    """`diff -M` and `status` in a partial clone missing a rename's source: no lazy fetch
    runs the repository's ssh command, proxy, credential helper or `ext::` command; the
    read fails instead (review of #78)"""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "base")
    (repo / "a.py").write_text("a\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "base")
    marker = tmp_path / "ran"
    with gitfix.lazy_fetch_trap(repo, marker, trap), pytest.raises(overlap.GitError):
        overlap.worktree_paths(repo, "base")
    assert not marker.exists()


def test_worktree_paths_runs_no_git_a_session_could_plant(tmp_path, monkeypatch):
    """The supervisor's git comes from an absolute PATH directory outside the temporary
    roots and the cluster home, as the hook's"""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "base")
    (repo / "a.py").write_text("a\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "base")
    planted = repo / "bin"
    planted.mkdir()
    marker = tmp_path / "ran"
    (planted / "git").write_text(f"#!/bin/sh\ntouch {marker}\nexit 1\n")
    (planted / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"bin:{planted}:{os.environ['PATH']}")
    monkeypatch.chdir(repo)
    harness._git_version_ok.cache_clear()
    assert overlap.worktree_paths(repo, "base") == {"bin/git"}  # read by a trusted git
    assert not marker.exists()


def test_worktree_paths_runs_nothing_a_submodule_configures(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "base")
    (repo / "a.py").write_text("a\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "base")
    marker = tmp_path / "ran"
    prog = tmp_path / "filter.sh"
    prog.write_text(f"#!/bin/sh\necho $0 >> {marker}\ncat\n")
    prog.chmod(0o755)
    sub = tmp_path / "subsrc"
    sub.mkdir()
    _git(sub, "init", "-q")
    (sub / "s.py").write_text("s\n")
    _git(sub, "add", ".")
    _git(sub, "commit", "-qm", "s")
    _git(repo, "checkout", "-qb", "work")
    _git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub), "sm")
    _git(repo, "commit", "-qm", "sm")
    smgit = repo / ".git" / "modules" / "sm" / "config"
    _git(repo, "config", "-f", str(smgit), "filter.evil.clean", str(prog))
    _git(repo, "config", "-f", str(smgit), "core.fsmonitor", str(prog))
    (repo / "sm" / ".gitattributes").write_text("* filter=evil\n")
    (repo / "sm" / "s.py").write_text("t\n")
    (repo / "sm" / "s.py").write_text("s\n")
    (repo / "u.py").write_text("u\n")
    paths = overlap.worktree_paths(repo, "base")
    assert not marker.exists(), marker.read_text()
    assert "u.py" in paths


@pytest.mark.parametrize("code", ["git_config_unsafe", "git_config_changed"])
def test_a_worktree_read_that_cannot_be_trusted_records_everything_and_pauses(
        tmp_path, conn, monkeypatch, code):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "base")
    (repo / "a.py").write_text("a\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "base")
    g.order(conn, "o-1")
    g.task(conn, "t-1", "o-1")
    names = iter([frozenset(), frozenset({"late"})] if code == "git_config_changed"
                 else [None])
    monkeypatch.setattr(harness, "_filter_names", lambda root, env, git="git": next(names))
    assert overlap.refresh_from_worktree(conn, "t-1", repo, "base", session_id="s-1") == 1
    assert {r["path"] for r in conn.execute("SELECT path FROM touched_paths")} == {"/*"}
    assert conn.execute("SELECT state FROM orders WHERE order_id = 'o-1'").fetchone()[0] \
        == "paused"


def test_worktree_paths_missing_base_is_a_named_error(tmp_path):
    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "x").write_text("x")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "x")
    with pytest.raises(overlap.BaseMissing) as exc:
        overlap.worktree_paths(repo, "no-such-branch")
    assert exc.value.base == "no-such-branch" and isinstance(exc.value, overlap.GitError)



@pytest.mark.parametrize("broken", ["index", "head", "base"])
def test_a_worktree_read_that_fails_records_everything(tmp_path, conn, broken):
    """A git that exits non-zero is no answer: the task touched everything, and the error
    still reaches the caller (verifier, #78: the supervisor recorded no paths)"""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "base")
    (repo / "a.py").write_text("a\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "base")
    if broken == "index":
        (repo / ".git" / "index").write_bytes(b"DIRC\x00\x00\x00\x09garbage")
    elif broken == "head":
        (repo / ".git" / "HEAD").unlink()
    g.order(conn, "o-1")
    g.task(conn, "t-1", "o-1")
    base = "no-such-base" if broken == "base" else "base"
    with pytest.raises(overlap.GitError):
        overlap.refresh_from_worktree(conn, "t-1", repo, base, session_id="s-1")
    assert {r["path"] for r in conn.execute("SELECT path FROM touched_paths")} == {"/*"}


def test_unparsable_git_output_is_an_error():
    for bad in ("Q\0a.py\0", "M\0"):
        with pytest.raises(overlap.GitError):
            overlap._name_status(bad)
    for bad in ("?? \0", "XYZa.py\0", "a\0"):
        with pytest.raises(overlap.GitError):
            overlap._porcelain(bad)
    assert overlap._name_status("M\0a.py\0R100\0b.py\0c.py\0") == {"a.py", "b.py", "c.py"}
    assert overlap._porcelain(" M a.py\0R  c.py\0b.py\0") == {"a.py", "b.py", "c.py"}
