"""File overlap: which live tasks touch the same paths (design 3.9), as code, never a model

A task's touched paths are the `touched_paths` rows the hook records, plus what its worktree
shows at each Stop: the committed diff against the merge base with the integration branch and
every uncommitted change (staged, unstaged, untracked; both sides of a rename). Paths matching
the order's bundle `ignore_paths` (default: lockfiles, `*.log`, `CHANGELOG*`) never overlap.

Overlap finds textual collisions only. An API change in one task whose callers live in files
another task edits shares no path and gives no edge: the merge queue catches it by syncing
onto the current head and requiring green CI (3.10).
"""

import sqlite3
import subprocess
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from fnmatch import fnmatchcase
from functools import lru_cache
from pathlib import Path, PurePosixPath

from . import db, harness, home

#: The spec's defaults (3.9) when an order's bundle cannot be read: lockfiles, logs, changelogs
DEFAULT_IGNORE: tuple[str, ...] = (
    "*.lock", "package-lock.json", "pnpm-lock.yaml", "yarn.lock", "go.sum", "*.log",
    "CHANGELOG*",
)


def ignored(path: str, globs: Iterable[str]) -> bool:
    """True if `path` (repo-relative) or its file name matches any glob"""
    name = PurePosixPath(path).name
    return any(fnmatchcase(path, g) or fnmatchcase(name, g) for g in globs)


@lru_cache(maxsize=64)
def _bundle_ignore(cluster_home: str, ref: str) -> tuple[str, ...]:
    try:
        bundle = harness.load(harness.bundle_dir(cluster_home, ref))
    except (harness.BundleError, OSError):
        return DEFAULT_IGNORE
    globs = bundle.manifest.get("ignore_paths")
    return tuple(globs) if isinstance(globs, list) else DEFAULT_IGNORE


def ignore_for(bundle_ref: str | None) -> tuple[str, ...]:
    """The ignore list of an order's bundle (None: the default bundle); bundles are versioned
    and immutable, so the answer is cached"""
    return _bundle_ignore(str(home.cluster_home()), bundle_ref or harness.DEFAULT_REF)


def worktree_root(cluster_id: str, task_id: str) -> Path:
    """Where a task's worktree lives (design 3.1)"""
    return home.cluster_home() / "clusters" / cluster_id / "wt" / task_id


def normalise(path: str, worktree: Path | None = None) -> str | None:
    """A repo-relative POSIX path; an absolute path under `worktree` is made relative, one
    outside it is kept as written (it can only match itself). None for an empty path."""
    p = path.strip()
    if not p:
        return None
    if worktree is not None and p.startswith("/"):
        try:
            p = PurePosixPath(p).relative_to(PurePosixPath(str(worktree))).as_posix()
        except ValueError:
            return p
    while p.startswith("./"):
        p = p[2:]
    return p or None


# -- a worktree's paths ---------------------------------------------------------------------


class GitError(RuntimeError):
    pass


def _git(worktree: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(worktree), *args], capture_output=True, text=True,
                          check=False)
    if proc.returncode != 0:
        raise GitError(f"git {args[0]}: {proc.stderr.strip()}")
    return proc.stdout


def _name_status(out: str) -> set[str]:
    """`git diff --name-status -z`: a status token, then one path (two for R and C)"""
    tokens = out.split("\0")
    paths: set[str] = set()
    i = 0
    while i < len(tokens) and tokens[i]:
        status = tokens[i]
        width = 2 if status[:1] in ("R", "C") else 1
        paths.update(t for t in tokens[i + 1:i + 1 + width] if t)
        i += 1 + width
    return paths


def _porcelain(out: str) -> set[str]:
    """`git status --porcelain=v1 -z`: `XY path`, then the original path for a rename/copy"""
    tokens = out.split("\0")
    paths: set[str] = set()
    i = 0
    while i < len(tokens) and tokens[i]:
        entry = tokens[i]
        paths.add(entry[3:])
        i += 1
        if "R" in entry[:2] or "C" in entry[:2]:
            if i < len(tokens) and tokens[i]:
                paths.add(tokens[i])
            i += 1
    return paths


def worktree_paths(worktree: Path | str, base: str) -> set[str]:
    """Every path a task's worktree changes against `base` (its integration branch, e.g.
    `origin/cluster/<id>`): the diff from the merge base to the working tree (committed and
    uncommitted tracked changes, renames as both paths) plus `git status` (untracked too)"""
    wt = Path(worktree)
    merge_base = _git(wt, "merge-base", base, "HEAD").strip()
    paths = _name_status(_git(wt, "diff", "--name-status", "-z", "-M", merge_base))
    paths |= _porcelain(_git(wt, "status", "--porcelain=v1", "-z", "--untracked-files=all"))
    return {n for p in paths if (n := normalise(p)) is not None}


def record_paths(conn: sqlite3.Connection, task_id: str, paths: Iterable[str],
                 session_id: str | None = None) -> int:
    """Add paths to a task's `touched_paths` inside the caller's write; returns how many were
    new. Rows only grow: a reverted file stays touched (a false edge costs an ordering, a
    missed one a conflict)."""
    db.require_write(conn)
    added = 0
    for path in sorted({n for p in paths if (n := normalise(p)) is not None}):
        cur = conn.execute("INSERT OR IGNORE INTO touched_paths (task_id, path, session_id)"
                           " VALUES (?, ?, ?)", (task_id, path, session_id))
        added += cur.rowcount
    return added


def refresh_from_worktree(conn: sqlite3.Connection, task_id: str, worktree: Path | str, base: str,
                          session_id: str | None = None) -> int:
    """At a Stop: read the worktree (outside any transaction), then record its paths"""
    paths = worktree_paths(worktree, base)
    with db.write(conn):
        return record_paths(conn, task_id, paths, session_id)


# -- pairs ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Candidate:
    """A task that may overlap: `rank` orders tasks within an order, `order_rank` orders
    across orders (both: created_at, then insertion order)"""

    task_id: str
    order_id: str
    rank: tuple[float, int]
    order_rank: tuple[float, int]
    integrated: bool = False


@dataclass(frozen=True)
class Overlap:
    """`dependent` must wait for `target`; `paths` are the shared ones, sorted"""

    dependent: str
    target: str
    paths: tuple[str, ...]


def direction(a: Candidate, b: Candidate) -> tuple[Candidate, Candidate]:
    """(dependent, target): later-created depends on earlier; within an order the tasks are
    compared, across orders the orders are (the edge blocks the later cluster's PR to main)"""
    if a.order_id == b.order_id:
        return (a, b) if a.rank > b.rank else (b, a)
    return (a, b) if a.order_rank > b.order_rank else (b, a)


def pairs(candidates: Sequence[Candidate],
          paths: Mapping[str, Iterable[str]]) -> list[Overlap]:
    """Every pair of candidates sharing a path, directed. Within one order only tasks not yet
    integrated pair (an integrated one is already in the base the other merges onto); across
    orders an integrated task still pairs while its order has not merged to main.
    Cost: one pass over the paths plus the pairs that actually share one."""
    by_id = {c.task_id: c for c in candidates}
    holders: dict[str, list[str]] = {}
    for task_id in by_id:
        for path in set(paths.get(task_id, ())):
            holders.setdefault(path, []).append(task_id)
    shared: dict[tuple[str, str], set[str]] = {}
    for path, tasks in holders.items():
        if len(tasks) < 2:
            continue
        tasks.sort()
        for i, x in enumerate(tasks):
            for y in tasks[i + 1:]:
                a, b = by_id[x], by_id[y]
                if a.order_id == b.order_id and (a.integrated or b.integrated):
                    continue
                shared.setdefault((x, y), set()).add(path)
    out = []
    for (x, y), common in shared.items():
        dep, tgt = direction(by_id[x], by_id[y])
        out.append(Overlap(dep.task_id, tgt.task_id, tuple(sorted(common))))
    out.sort(key=lambda o: (o.dependent, o.target))
    return out
