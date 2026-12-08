"""Where a cluster's git trees live under `$CLUSTER_HOME`, and the names checked on the way in
(design 3.1)

    $CLUSTER_HOME/
      hooks/session/pre-push      the clone's pinned `core.hooksPath`
      hooks/supervisor/pre-push   `-c core.hooksPath=` on the supervisor's own pushes
      clusters/<cluster_id>/
        default-branch            the project's default branch name, one line (this step's
                                  addition: the supervisor hook and cleanup read it)
        clone/                    lead cwd; HEAD detached at origin/cluster/<id>
        wt/<task_id>/             worker worktree on branch work/<cluster_id>/<task_id>

`clusters/` must not sit inside another git checkout, or every clone would be a nested repo of
somebody's working tree.
"""

import re
import subprocess
from pathlib import Path

from . import home as home_mod
from . import ids
from .errors import VerbError

CLUSTER_ID = re.compile(r"^k-[0-9a-f]{8}$")
TASK_ID = re.compile(r"^t-[0-9a-f]{8}$")
#: Characters `git check-ref-format` allows but a one-line file or a hook's compare does not
_BRANCH_FORBIDDEN = re.compile(r"[\s\x00-\x1f\x7f'\"\\$`]")


def home_dir(home: Path | None = None) -> Path:
    return Path(home or home_mod.cluster_home()).expanduser().resolve()


def clusters_dir(home: Path | None = None) -> Path:
    return home_dir(home) / "clusters"


def cluster_dir(cluster_id: str, home: Path | None = None) -> Path:
    return clusters_dir(home) / check_cluster_id(cluster_id)


def hosts_root(home: Path | str) -> Path:
    """The session hosts' tree: `<cluster home>.hosts`, a sibling of the cluster home (same
    parent), so no sandbox writable root (the cluster home, a tree inside it) contains it.
    The one place this path is made (decision D61)"""
    return Path(str(Path(home)) + ".hosts")


def hosts_cluster_dir(home: Path | str, cluster_id: str) -> Path:
    """One cluster's session host directories"""
    return hosts_root(home) / "clusters" / cluster_id


def clone_dir(cluster_id: str, home: Path | None = None) -> Path:
    return cluster_dir(cluster_id, home) / "clone"


def worktrees_dir(cluster_id: str, home: Path | None = None) -> Path:
    return cluster_dir(cluster_id, home) / "wt"


def task_worktree(cluster_id: str, task_id: str, home: Path | None = None) -> Path:
    return worktrees_dir(cluster_id, home) / check_task_id(task_id)


def default_branch_file(cluster_id: str, home: Path | None = None) -> Path:
    return cluster_dir(cluster_id, home) / "default-branch"


def hooks_dir(kind: str, home: Path | None = None) -> Path:
    if kind not in ("session", "supervisor"):
        raise ValueError(f"unknown hooks kind {kind!r}")
    return home_dir(home) / "hooks" / kind


def check_cluster_id(cluster_id: str) -> str:
    if not CLUSTER_ID.match(cluster_id or ""):
        raise VerbError("bad_args", detail=f"not a cluster id: {cluster_id!r}")
    return cluster_id


def check_task_id(task_id: str) -> str:
    if not TASK_ID.match(task_id or ""):
        raise VerbError("bad_args", detail=f"not a task id: {task_id!r}")
    return task_id


def check_default_branch(name: str) -> str:
    """A branch name git accepts, on one line, safe to compare in a hook"""
    if not name or name.startswith("-") or _BRANCH_FORBIDDEN.search(name):
        raise VerbError("bad_args", detail=f"bad default branch name: {name!r}")
    p = subprocess.run(["git", "check-ref-format", "--branch", name], capture_output=True,
                       text=True)
    if p.returncode != 0 or p.stdout.strip() != name:
        raise VerbError("bad_args", detail=f"bad default branch name: {name!r}")
    return name


def cluster_branch(cluster_id: str, default_branch: str) -> str:
    """`cluster/<id>`, refused if it contains the default branch name (design 3.1)"""
    return _clean(ids.cluster_branch(check_cluster_id(cluster_id)), default_branch)


def task_branch(cluster_id: str, task_id: str, default_branch: str) -> str:
    """`work/<cluster_id>/<task_id>`, refused if it contains the default branch name"""
    return _clean(ids.task_branch(check_cluster_id(cluster_id), check_task_id(task_id)),
                  default_branch)


def reopen_branch(cluster_id: str, task_id: str, n: int, default_branch: str) -> str:
    """`work/<cluster_id>/<task_id>-r<n>`: the task's branch for its n-th reopen (design 3.11),
    a new name each time so its push is never a force push over the merged branch"""
    if n < 1:
        raise ValueError(f"reopen number {n}")
    return _clean(f"{ids.task_branch(check_cluster_id(cluster_id), check_task_id(task_id))}"
                  f"-r{int(n)}", default_branch)


def branch_task_id(segment: str) -> str:
    """The task id in the last segment of a task branch: `t-…` or a reopen's `t-…-r<n>`"""
    return re.sub(r"-r[0-9]+$", "", segment)


def _clean(branch: str, default_branch: str) -> str:
    if check_default_branch(default_branch) in branch:
        raise VerbError("bad_args", detail=f"branch {branch!r} contains the default branch "
                        f"name {default_branch!r}")
    return branch


def inside_checkout(path: Path) -> Path | None:
    """The nearest ancestor of `path` (itself included) holding a `.git`, if any"""
    for d in (path, *path.parents):
        if (d / ".git").exists():
            return d
    return None


def ensure_clusters_dir(home: Path | None = None) -> Path:
    """Create `clusters/`, refusing a cluster home that sits inside a git checkout"""
    root = clusters_dir(home)
    owner = inside_checkout(root.parent)
    if owner is not None:
        raise VerbError("bad_home", detail=f"{root} is inside the git checkout {owner}")
    root.mkdir(parents=True, exist_ok=True)
    return root
