# cluster hook protocol 1
"""Task worktrees (design 3.3, "Worktree base")

Per task, after a fetch: `git -C clone worktree add -b work/<id>/<task_id> wt/<task_id>
origin/cluster/<id>`. The worker starts there without `claude --worktree`, which would branch
from `origin/<default-branch>` and miss integrated work. Worktrees are the clone's siblings and
share its config, so the pinned `core.hooksPath` holds in them too. A task whose branch is already
on the remote (a repair after its worktree was removed: design 3.10, "spawned in a worktree on the
PR's own head branch") gets the worktree on that branch at the remote's head instead. Each call
first runs `prepush.ensure_guard` on the clone, and refuses a worktree whose tracked settings
break the guards (`clones.tracked_settings`). In an order whose vendor hides other vendors'
roots (agy), the worktree is a sparse checkout without them, as the clone is (`sparse`).

The lead has no worktree of its own: its cwd is the clone, HEAD detached at
`origin/cluster/<id>` (`clones.refresh_lead_checkout`).
"""

import shutil
import sqlite3
from pathlib import Path

from . import clones, gitcmd, harness, layout, machines, prepush, sparse, vendors
from .errors import VerbError
from .orders import order_row


def _registered(clone: Path) -> dict[str, str | None]:
    """Worktree path (real) -> its branch ref, from `git worktree list --porcelain`"""
    out: dict[str, str | None] = {}
    path: str | None = None
    for line in gitcmd.out("worktree", "list", "--porcelain", cwd=clone).splitlines():
        if line.startswith("worktree "):
            path = str(Path(line[len("worktree "):]).resolve())
            out[path] = None
        elif line.startswith("branch ") and path is not None:
            out[path] = line[len("branch "):]
    return out


def _has_branch(clone: Path, branch: str) -> bool:
    return gitcmd.run("rev-parse", "-q", "--verify", f"refs/heads/{branch}", cwd=clone,
                      check=False).returncode == 0


def _context(conn: sqlite3.Connection, order_id: str,
             home: Path | None) -> tuple[str, str, Path]:
    order = order_row(conn, order_id)
    if order["state"] in machines.CLUSTER.terminal:
        raise VerbError("state_changed", state=order["state"])
    cluster_id = order["cluster_id"]
    clone = layout.clone_dir(cluster_id, home)
    if not (clone / ".git").is_dir():
        raise VerbError("no_clone", order_id=order_id)
    return cluster_id, clones.recorded_default_branch(cluster_id, home), clone


def add_task_worktree(conn: sqlite3.Connection, order_id: str, task_id: str, *,
                      config: Path | None = None, home: Path | None = None) -> Path:
    """Create (or find) the task's worktree on `work/<id>/<task_id>` from
    `origin/cluster/<id>`, trust it, and return its path. Idempotent."""
    cluster_id, default_branch, clone = _context(conn, order_id, home)
    branch = layout.task_branch(cluster_id, task_id, default_branch)
    row = conn.execute("SELECT branch FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
    recorded = row["branch"] if row is not None else None
    if recorded and recorded != branch and recorded.startswith(f"{branch}-r") and (
            layout.branch_task_id(recorded.rsplit("/", 1)[-1]) == task_id):
        branch = recorded  # a reopened task's own `-r<n>` branch (design 3.11)
    path = layout.task_worktree(cluster_id, task_id, home)
    prepush.ensure_guard(clone, home)
    gitcmd.run("worktree", "prune", cwd=clone)
    registered = _registered(clone)
    key = str(path.resolve())
    if key in registered:
        if registered[key] != f"refs/heads/{branch}":
            raise VerbError("worktree_mismatch", path=key, branch=registered[key])
    else:
        if path.exists():  # left by a crash before git registered it
            shutil.rmtree(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        if _has_branch(clone, branch):
            gitcmd.run("worktree", "add", "-q", str(path), branch, cwd=clone)
        else:
            gitcmd.run("fetch", "-q", "--prune", "origin", cwd=clone)
            pushed = f"refs/remotes/origin/{branch}"
            base = pushed if gitcmd.run("rev-parse", "-q", "--verify", pushed, cwd=clone,
                                        check=False).returncode == 0 else (
                f"refs/remotes/origin/cluster/{cluster_id}")
            gitcmd.run("worktree", "add", "-q", "--no-track", "-b", branch, str(path), base,
                       cwd=clone)
    order = order_row(conn, order_id)
    # the order's vendor's sessions run here: the roots it does not load stay off disk
    sparse.apply(path, harness.hidden_roots(order["vendor"]))
    clones.tracked_settings(path)
    vendors.of(order).trust(conn, order_id, [path], trust_store=config, home=home)
    return path


def remove_task_worktree(conn: sqlite3.Connection, order_id: str, task_id: str, *,
                         config: Path | None = None, home: Path | None = None) -> bool:
    """Remove the task's worktree, its local branch and its trust entry; True if anything
    was there. The remote branch is the merge queue's or cleanup's."""
    order = order_row(conn, order_id)
    cluster_id = order["cluster_id"]
    clone = layout.clone_dir(cluster_id, home)
    path = layout.task_worktree(cluster_id, task_id, home)
    v = vendors.for_teardown(order)  # none: nothing of that vendor was trusted here
    removed = bool(v.untrust(conn, order_id, [path], trust_store=config, home=home)) if v else False
    if (clone / ".git").is_dir():
        if str(path.resolve()) in _registered(clone):
            gitcmd.run("worktree", "remove", "--force", str(path), cwd=clone)
            removed = True
        branch = f"work/{cluster_id}/{task_id}"
        # and its reopen branches `<branch>-r<n>` (design 3.11)
        reopened = gitcmd.run("for-each-ref", "--format=%(refname:short)",
                              f"refs/heads/{branch}-r*", cwd=clone, check=False).stdout.split()
        for b in [branch, *reopened]:
            if _has_branch(clone, b):
                gitcmd.run("branch", "-q", "-D", b, cwd=clone)
                removed = True
        gitcmd.run("worktree", "prune", cwd=clone)
    if path.exists():
        shutil.rmtree(path)
        removed = True
    return removed

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
