# cluster hook protocol 1
"""File overlap: which live tasks touch the same paths (design 3.9), as code, never a model

A task's touched paths are the `touched_paths` rows the hook records, plus what its worktree
shows at each Stop: the committed diff against the merge base with the integration branch and
every uncommitted change (staged, unstaged, untracked; both sides of a rename). Paths matching
the order's bundle `ignore_paths` (default: lockfiles, `*.log`, `CHANGELOG*`) never overlap.

Paths are normalised when recorded and again when compared: repo-relative POSIX, resolved
against the worktree root's real path (a symlinked cluster home hides nothing), `..`
collapsed; a path outside the worktree is not a repo file and is skipped. A task past
`max_paths()` paths gets one `EVERYTHING` row instead and overlaps every live task.

Overlap finds textual collisions only. An API change in one task whose callers live in files
another task edits shares no path and gives no edge: the merge queue catches it by syncing
onto the current head and requiring green CI (3.10).
"""

import os
import posixpath
import re
import sqlite3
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
#: The marker row of a task that touched more than `max_paths()` paths. No repo-relative path
#: starts with "/", so it cannot collide with a real one
EVERYTHING = "/*"
DEFAULT_MAX_PATHS = 500
#: The supervisor's environment may raise or lower the cap
MAX_PATHS_ENV = "CLUSTER_GRAPH_MAX_PATHS"


def max_paths() -> int:
    """Paths kept per task before it is treated as touching everything (default 500)"""
    try:
        value = int(os.environ.get(MAX_PATHS_ENV, DEFAULT_MAX_PATHS))
    except ValueError:
        return DEFAULT_MAX_PATHS
    return value if value > 0 else DEFAULT_MAX_PATHS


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


def normalise(path: str) -> str | None:
    """A repo-relative path as git prints it, cleaned: `./` and `..` collapsed. None for an
    empty path or one that climbs out of the repository"""
    p = path.strip()
    if not p or p == EVERYTHING:
        return p or None
    p = posixpath.normpath(p)
    if p in (".", "") or p == ".." or p.startswith("../") or p.startswith("/"):
        return None
    return p


def normalise_for_record(worktree: Path | str, path: str) -> str | None:
    """The one normalisation for the hook and the graph: `path` (absolute, or relative to the
    worktree) as a repo-relative POSIX path, resolved against the worktree's real path with
    the directories' symlinks followed (the file's own name is kept) and `..` collapsed. None
    for an empty path or one outside the worktree."""
    p = path.strip()
    if not p:
        return None
    if p == EVERYTHING:
        return p
    root = os.path.realpath(str(worktree))
    full = p if os.path.isabs(p) else os.path.join(str(worktree), p)
    full = os.path.normpath(full)
    resolved = os.path.join(os.path.realpath(os.path.dirname(full)), os.path.basename(full))
    rel = os.path.relpath(resolved, root)
    if rel == os.curdir or rel == os.pardir or rel.startswith(os.pardir + os.sep):
        return None
    return PurePosixPath(*Path(rel).parts).as_posix()


# -- a worktree's paths ---------------------------------------------------------------------


class GitError(RuntimeError):
    """A git command failed in the worktree"""


class BaseMissing(GitError):
    """`worktree_paths`' base ref does not resolve to a commit in the worktree (not fetched,
    deleted, or misspelt). The caller (the Stop handler) catches it, logs it and records
    nothing for this Stop; the hook's own rows still count."""

    def __init__(self, base: str, worktree: Path) -> None:
        super().__init__(f"base {base!r} is not a commit in {worktree}")
        self.base, self.worktree = base, worktree


def trusted_git(*untrusted: str) -> str | None:
    """The `git` the supervisor (and `cluster doctor`) runs: as the hook's
    (`guards.trusted_program`), only from an absolute PATH directory outside `untrusted`, the
    cluster home and the temporary roots, so no session can plant it; None when there is
    none"""
    from . import guards

    ctx = guards.Context(role="supervisor", session="", branch="",
                         cluster_home=str(home.cluster_home()), home=os.path.expanduser("~"),
                         cwd=os.getcwd(), cluster_id="", task_id=None, own=(),
                         transcripts=(), write_area=(*guards.TMP_ROOTS, *untrusted))
    return guards.trusted_program("git", os.environ.get("PATH") or os.defpath, ctx)


def _trusted_git(worktree: Path) -> str:
    """`trusted_git`, never from inside `worktree`; a `GitError` when there is none"""
    git = trusted_git(str(worktree))
    if git is None:
        raise GitError("no git on PATH outside the places a session writes")
    return git


def _git(worktree: Path, *args: str) -> str:
    """git in a session's worktree, as the user and outside any sandbox: no program the
    repository configures runs (`harness.run_inert_git`; raises `harness.UnsafeGit`)"""
    proc = harness.run_inert_git(str(worktree), {**os.environ,
                                                 "GIT_CONFIG_GLOBAL": os.devnull}, args,
                                 git=_trusted_git(worktree))
    if proc.returncode != 0:
        raise GitError(f"git {args[0]}: {proc.stderr.decode('utf-8', 'replace').strip()}")
    return proc.stdout.decode("utf-8", "surrogateescape")


#: A `--name-status` status: one letter, with a score for a rename or a copy
_STATUS = re.compile(r"[ADMTUXB]|[RC][0-9]{1,3}")


def _name_status(out: str) -> set[str]:
    """`git diff --name-status -z`: a status token, then one path (two for R and C).
    Anything else is a `GitError`: output this cannot read is no answer"""
    tokens = out.split("\0")
    if tokens and tokens[-1] == "":
        tokens.pop()
    paths: set[str] = set()
    i = 0
    while i < len(tokens):
        status = tokens[i]
        if not _STATUS.fullmatch(status):
            raise GitError(f"git diff: unreadable status {status[:20]!r}")
        width = 2 if status[:1] in ("R", "C") else 1
        names = tokens[i + 1:i + 1 + width]
        if len(names) != width or not all(names):
            raise GitError("git diff: a status without its paths")
        paths.update(names)
        i += 1 + width
    return paths


def _porcelain(out: str) -> set[str]:
    """`git status --porcelain=v1 -z`: `XY path`, then the original path for a rename/copy.
    Anything else is a `GitError`: output this cannot read is no answer"""
    tokens = out.split("\0")
    if tokens and tokens[-1] == "":
        tokens.pop()
    paths: set[str] = set()
    i = 0
    while i < len(tokens):
        entry = tokens[i]
        if len(entry) < 4 or entry[2] != " ":
            raise GitError(f"git status: unreadable entry {entry[:20]!r}")
        paths.add(entry[3:])
        i += 1
        if "R" in entry[:2] or "C" in entry[:2]:
            if i >= len(tokens) or not tokens[i]:
                raise GitError("git status: a rename without its source")
            paths.add(tokens[i])
            i += 1
    return paths


def worktree_paths(worktree: Path | str, base: str) -> set[str]:
    """Every path a task's worktree changes against `base` (its integration branch, e.g.
    `origin/cluster/<id>`): the diff from the merge base to the working tree (committed and
    uncommitted tracked changes, renames as both paths) plus `git status` (untracked too).

    Raises `BaseMissing` when `base` is not a commit there, `GitError` on any other git
    failure."""
    wt = Path(worktree)
    try:
        _git(wt, "rev-parse", "--verify", "--quiet", f"{base}^{{commit}}")
    except GitError as exc:
        raise BaseMissing(base, wt) from exc
    merge_base = _git(wt, "merge-base", base, "HEAD").strip()
    paths = _name_status(_git(wt, "diff", "--no-ext-diff", "--no-textconv",
                              "--ignore-submodules=all", "--name-status", "-z", "-M",
                              merge_base))
    paths |= _porcelain(_git(wt, "status", "--porcelain=v1", "-z", "--untracked-files=all",
                             "--ignore-submodules=all"))
    return {n for p in paths if (n := normalise(p)) is not None and n != EVERYTHING}


def record_paths(conn: sqlite3.Connection, task_id: str, paths: Iterable[str],
                 session_id: str | None = None, *, worktree: Path | str | None = None,
                 cap: int | None = None) -> int:
    """Add paths to a task's `touched_paths` inside the caller's write; returns how many rows
    were new. Each path goes through `normalise_for_record` against `worktree` (default: the
    task's own, `worktree_root`). Past `cap` (default `max_paths()`) the task gets the one
    `EVERYTHING` row and nothing more. Rows only grow: a reverted file stays touched (a false
    edge costs an ordering, a missed one a conflict)."""
    db.require_write(conn)
    limit = max_paths() if cap is None else cap
    if worktree is None:
        row = conn.execute("SELECT o.cluster_id FROM tasks t JOIN orders o"
                           " ON o.order_id = t.order_id WHERE t.task_id = ?",
                           (task_id,)).fetchone()
        if row is None:
            raise ValueError(f"unknown task {task_id}")
        worktree = worktree_root(row["cluster_id"], task_id)
    clean = {n for p in paths if (n := normalise_for_record(worktree, p)) is not None}
    have = {r[0] for r in conn.execute("SELECT path FROM touched_paths WHERE task_id = ?",
                                       (task_id,))}
    if EVERYTHING in have:
        return 0
    new = sorted(clean - have)
    if EVERYTHING in new or len(have) + len(new) > limit:
        new = [EVERYTHING]
    for path in new:
        conn.execute("INSERT OR IGNORE INTO touched_paths (task_id, path, session_id)"
                     " VALUES (?, ?, ?)", (task_id, path, session_id))
    return len(new)


def refresh_from_worktree(conn: sqlite3.Connection, task_id: str, worktree: Path | str,
                          base: str, session_id: str | None = None) -> int:
    """At a Stop: read the worktree (outside any transaction), then record its paths.
    Raises `BaseMissing` / `GitError` as `worktree_paths` does, before writing anything.
    A read git could not keep inert or that did not finish (`harness.UnsafeGit`) records the
    task as touching everything (never as nothing), and pauses its order with the failure's
    code when that is one of `harness.UNSAFE_GIT_PAUSES`. A git that failed or printed what
    this cannot read (`GitError`, `BaseMissing` too: a session can delete the base ref) also
    records everything, then the error is raised for the caller to log"""
    try:
        paths = worktree_paths(worktree, base)
    except GitError:
        with db.write(conn):
            record_paths(conn, task_id, [EVERYTHING], session_id, worktree=worktree)
        raise
    except harness.UnsafeGit as e:
        from . import commands_apply

        with db.write(conn):
            n = record_paths(conn, task_id, [EVERYTHING], session_id, worktree=worktree)
            row = conn.execute("SELECT order_id FROM tasks WHERE task_id = ?",
                               (task_id,)).fetchone()
            order = commands_apply.order_row(conn, row[0]) if row is not None else None
            if order is not None and e.code in harness.UNSAFE_GIT_PAUSES:
                commands_apply.pause_order(conn, order, e.code, db.now(),
                                           {"task_id": task_id, "detail": e.detail})
            return n
    with db.write(conn):
        return record_paths(conn, task_id, paths, session_id, worktree=worktree)


# -- pairs ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Candidate:
    """A task that may overlap. `rank` orders tasks within an order, `order_rank` orders
    across orders (both: created_at, then insertion order). `delivered`: its PR is in the
    queue or merged (`in_queue`, `repair`, `integrated`); `order_delivered`: its cluster is
    at the PR to main (`finishing`, `ready_for_main`)."""

    task_id: str
    order_id: str
    rank: tuple[float, int]
    order_rank: tuple[float, int]
    integrated: bool = False
    delivered: bool = False
    order_delivered: bool = False
    experiment_id: str | None = None


@dataclass(frozen=True)
class Overlap:
    """`dependent` must wait for `target`; `paths` are the shared ones, sorted (`EVERYTHING`
    among them when a side touched more than the cap)"""

    dependent: str
    target: str
    paths: tuple[str, ...]

    @property
    def everything(self) -> bool:
        return EVERYTHING in self.paths


def _goes_first_key(c: Candidate, across: bool) -> tuple[int, tuple[float, int]]:
    if across:
        return (0 if c.order_delivered else 1, c.order_rank)
    return (0 if c.delivered else 1, c.rank)


def direction(a: Candidate, b: Candidate) -> tuple[Candidate, Candidate]:
    """(dependent, target). Later-created depends on earlier (within an order the tasks are
    compared; across orders the orders are, as the edge blocks the later cluster's PR to
    main), except that what is already delivered goes first: a later task whose PR is in the
    queue or integrated while the earlier one is not (across orders: a later cluster already
    at its PR to main while the earlier one is not) makes the earlier one the dependent."""
    across = a.order_id != b.order_id
    return (a, b) if _goes_first_key(a, across) > _goes_first_key(b, across) else (b, a)


def pairs(candidates: Sequence[Candidate], paths: Mapping[str, Iterable[str]]) -> list[Overlap]:
    """Every pair of candidates sharing a path, directed. Within one order only tasks not yet
    integrated pair (an integrated one is already in the base the other merges onto); across
    orders an integrated task still pairs while its order has not merged to main. A task
    whose paths hold `EVERYTHING` pairs with every other candidate.
    Cost: one pass over the paths plus the pairs that actually share one."""
    by_id = {c.task_id: c for c in candidates}

    def eligible(x: str, y: str) -> bool:
        a, b = by_id[x], by_id[y]
        if a.order_id == b.order_id:
            return not (a.integrated or b.integrated)
        if a.experiment_id is not None and a.experiment_id == b.experiment_id:
            return False
        return True

    holders: dict[str, list[str]] = {}
    everything: list[str] = []
    for task_id in by_id:
        mine = set(paths.get(task_id, ()))
        if EVERYTHING in mine:
            everything.append(task_id)
        for path in mine - {EVERYTHING}:
            holders.setdefault(path, []).append(task_id)
    shared: dict[tuple[str, str], set[str]] = {}
    for path, tasks in holders.items():
        if len(tasks) < 2:
            continue
        tasks.sort()
        for i, x in enumerate(tasks):
            for y in tasks[i + 1:]:
                if eligible(x, y):
                    shared.setdefault((x, y), set()).add(path)
    for x in everything:
        for y in by_id:
            if y != x and eligible(x, y):
                shared.setdefault((min(x, y), max(x, y)), set()).add(EVERYTHING)
    out = []
    for (x, y), common in shared.items():
        dep, tgt = direction(by_id[x], by_id[y])
        out.append(Overlap(dep.task_id, tgt.task_id, tuple(sorted(common))))
    out.sort(key=lambda o: (o.dependent, o.target))
    return out

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
