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


def _ce(tid, oid, rank, order_rank, *, integrated=False, experiment_id=None):
    return Candidate(tid, oid, (1.0, rank), (1.0, order_rank), integrated,
                     experiment_id=experiment_id)


def test_same_experiment_arms_never_pair_for_2_and_3_arms_or_everything():
    # 2-arm experiment touching identical files
    a = _ce("t-a", "exp1--a", 1, 1, experiment_id="exp-1")
    b = _ce("t-b", "exp1--b", 2, 2, experiment_id="exp-1")
    assert overlap.pairs([a, b], {"t-a": {"src/app.py"}, "t-b": {"src/app.py"}}) == []

    # 3-arm experiment touching identical files and EVERYTHING
    c = _ce("t-c", "exp1--c", 3, 3, experiment_id="exp-1")
    assert overlap.pairs([a, b, c], {
        "t-a": {overlap.EVERYTHING},
        "t-b": {"src/app.py"},
        "t-c": {"src/app.py"},
    }) == []


def test_same_experiment_preserves_intra_arm_and_unrelated_order_overlap():
    a1 = _ce("t-a1", "exp1--a", 1, 1, experiment_id="exp-1")
    a2 = _ce("t-a2", "exp1--a", 2, 1, experiment_id="exp-1")
    b1 = _ce("t-b1", "exp1--b", 3, 2, experiment_id="exp-1")
    plain = _ce("t-plain", "o-plain", 4, 3, experiment_id=None)
    other_exp = _ce("t-other", "exp2--a", 5, 4, experiment_id="exp-2")

    # Shared file: intra-arm pairs; cross-arm in exp-1 excluded; unrelated orders still pair
    found = overlap.pairs(
        [a1, a2, b1, plain, other_exp],
        {t: {"shared.py"} for t in ("t-a1", "t-a2", "t-b1", "t-plain", "t-other")},
    )
    pairs = {(o.dependent, o.target) for o in found}
    assert ("t-a2", "t-a1") in pairs  # intra-arm preserved
    assert ("t-b1", "t-a1") not in pairs and ("t-b1", "t-a2") not in pairs
    assert ("t-plain", "t-a1") in pairs and ("t-plain", "t-b1") in pairs
    assert ("t-other", "t-a1") in pairs and ("t-other", "t-b1") in pairs
    assert ("t-other", "t-plain") in pairs

    # EVERYTHING still pairs intra-arm and with unrelated orders, never with sibling arm
    big = overlap.pairs(
        [a1, a2, b1, plain, other_exp],
        {"t-a1": {overlap.EVERYTHING}, "t-a2": set(), "t-b1": {"x.py"},
         "t-plain": set(), "t-other": set()},
    )
    assert {(o.dependent, o.target) for o in big} == {
        ("t-a2", "t-a1"), ("t-plain", "t-a1"), ("t-other", "t-a1")}
    assert all(o.everything for o in big)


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
