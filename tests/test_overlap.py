"""Overlap as code (design 3.9): ignore lists, path normalisation, pairing and direction, and a
real git worktree's touched paths (committed, uncommitted, untracked, renames)"""

import json
import shutil
import subprocess
from pathlib import Path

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


def test_normalise(tmp_path):
    wt = tmp_path / "wt" / "t-1"
    assert overlap.normalise(f"{wt}/src/a.py", wt) == "src/a.py"
    assert overlap.normalise("./src/a.py") == "src/a.py"
    assert overlap.normalise("/elsewhere/a.py", wt) == "/elsewhere/a.py"
    assert overlap.normalise("  ") is None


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


def test_integrated_pairs_only_across_orders():
    done = _c("t-a", "o-1", 1, 1, integrated=True)
    same = _c("t-b", "o-1", 2, 1)
    other = _c("t-c", "o-2", 3, 2)
    found = overlap.pairs([done, same, other], {t: {"f"} for t in ("t-a", "t-b", "t-c")})
    assert {(o.dependent, o.target) for o in found} == {("t-c", "t-a"), ("t-c", "t-b")}


def test_no_shared_path_no_pair():
    assert overlap.pairs([_c("t-a", "o-1", 1, 1), _c("t-b", "o-1", 2, 1)],
                         {"t-a": {"api.py"}, "t-b": {"caller.py"}}) == []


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


def test_worktree_paths_unknown_base_raises(tmp_path):
    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "x").write_text("x")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "x")
    with pytest.raises(overlap.GitError):
        overlap.worktree_paths(repo, "no-such-branch")
