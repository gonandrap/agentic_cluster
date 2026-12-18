# cluster hook protocol 1
"""Ids and the branch names built from them (design 3.1)

`k-`, `t-`, `q-`, `e-`, `s-` + 8 hex. No branch name may contain the project's default branch
name: a host deny rule on pushes to the default branch matches by substring. The generator
redraws any id whose branch would contain it.
"""

import secrets
from collections.abc import Callable

#: v0 cuts every cluster from `main` and opens its PR to `main` (design 1, 3.10)
DEFAULT_BRANCH = "main"
PREFIXES = {
    "cluster": "k-",
    "task": "t-",
    "question": "q-",
    "edge": "e-",
    "session": "s-",
    "experiment": "exp-",
    "judgement": "j-",
}
MAX_DRAWS = 1000

Draw = Callable[[], str]


def _hex8() -> str:
    return secrets.token_hex(4)


def new_id(kind: str, draw: Draw = _hex8) -> str:
    return PREFIXES[kind] + draw()


def cluster_branch(cluster_id: str) -> str:
    return f"cluster/{cluster_id}"


def task_branch(cluster_id: str, task_id: str) -> str:
    return f"work/{cluster_id}/{task_id}"


def _redraw(kind: str, branch: Callable[[str], str], fixed: str, default_branch: str,
            draw: Draw, taken: Callable[[str], bool]) -> str:
    if not default_branch:
        raise ValueError("default branch name is empty")
    if default_branch in fixed:
        raise ValueError(f"every {kind} branch would contain {default_branch!r}")
    for _ in range(MAX_DRAWS):
        candidate = new_id(kind, draw)
        if default_branch not in branch(candidate) and not taken(candidate):
            return candidate
    raise RuntimeError(f"no {kind} id free of {default_branch!r} in {MAX_DRAWS} draws")


def new_cluster_id(default_branch: str = DEFAULT_BRANCH, draw: Draw = _hex8,
                   taken: Callable[[str], bool] = lambda _id: False) -> str:
    """A cluster id whose branch `cluster/<id>` does not contain the default branch name"""
    return _redraw("cluster", cluster_branch, "cluster/k-", default_branch, draw, taken)


def new_task_id(cluster_id: str, default_branch: str = DEFAULT_BRANCH, draw: Draw = _hex8,
                taken: Callable[[str], bool] = lambda _id: False) -> str:
    """A task id whose branch `work/<cluster_id>/<id>` does not contain the default branch name"""
    return _redraw("task", lambda tid: task_branch(cluster_id, tid),
                   f"work/{cluster_id}/t-", default_branch, draw, taken)

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
