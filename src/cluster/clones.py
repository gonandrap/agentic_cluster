"""The cluster's own clone of a project and its integration branch (design 3.3)

At `starting`, `setup_clone` makes `$CLUSTER_HOME/clusters/<id>/clone`, pushes the default
branch's head to `refs/heads/cluster/<id>` through the supervisor hooks, pins the clone's
`core.hooksPath` to `hooks/session`, detaches HEAD at `origin/cluster/<id>` (the lead's cwd),
installs the bundle's role definitions and trusts the clone. Every step checks what is already
there first, so a re-run after a crash at any point finishes the job or reports why it cannot;
it never makes a second clone or moves an existing cluster branch.

The default branch is the order's recorded `default_branch` (`push --default-branch`), never
assumed to be `main`. The repository's own default (`origin`'s HEAD) must match it, else
`default_branch_mismatch` (design 2.1; the supervisor then fails the cluster). It is also written
to `clusters/<id>/default-branch` before anything is pushed, for the supervisor pre-push hook.

The tree's tracked `.claude/settings.json` goes through `harness.check_tracked_settings` (design
3.6) at each checkout; any problem refuses the tree (`bad_tracked_settings`) before a session
could start there.

Role definitions: by default the order's bundle (`orders.bundle`, else the packaged default) is
loaded and `harness.install_agents` writes `.claude/agents/cluster-<role>.md` into the clone,
listed in the clone's `info/exclude` so no commit carries them. `install_roles` replaces that.
"""

import os
import shutil
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import gitcmd, harness, layout, prepush, trust
from .errors import VerbError
from .orders import order_row

#: Writes the bundle's role definitions into a tree
InstallRoles = Callable[[Path], Any]

#: Untracked files the cluster writes into the clone, kept out of every commit
EXCLUDES = ("/.claude/agents/cluster-*.md",)


@dataclass(frozen=True)
class Clone:
    order_id: str
    cluster_id: str
    default_branch: str
    path: Path
    branch: str
    head: str


def _same_source(a: str, b: str) -> bool:
    if os.path.isdir(a) or os.path.isdir(b):
        return os.path.realpath(a) == os.path.realpath(b)
    return a.rstrip("/").removesuffix(".git") == b.rstrip("/").removesuffix(".git")


def _write_default_branch(cluster_id: str, default_branch: str, home: Path | None) -> None:
    path = layout.default_branch_file(cluster_id, home)
    if path.exists():
        current = path.read_text().strip()
        if current != default_branch:
            raise VerbError("default_branch_mismatch", cluster_id=cluster_id, recorded=current,
                            given=default_branch)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(".default-branch.tmp")
    tmp.write_text(default_branch + "\n")
    os.replace(tmp, path)


def recorded_default_branch(cluster_id: str, home: Path | None = None) -> str:
    path = layout.default_branch_file(cluster_id, home)
    try:
        return layout.check_default_branch(path.read_text().strip())
    except FileNotFoundError as exc:
        raise VerbError("no_clone", cluster_id=cluster_id) from exc


def _clone(source: str, dest: Path) -> None:
    """Clone into `<dest>.partial` and rename, so `dest` exists only once complete"""
    if (dest / ".git").is_dir():
        origin = gitcmd.out("remote", "get-url", "origin", cwd=dest)
        if not _same_source(origin, source):
            raise VerbError("clone_mismatch", path=str(dest), origin=origin)
        return
    if dest.exists():
        raise VerbError("clone_mismatch", path=str(dest), detail="exists and is not a clone")
    partial = dest.with_name(dest.name + ".partial")
    if partial.exists():
        shutil.rmtree(partial)
    gitcmd.run("clone", "-q", "--no-checkout", "--origin", "origin", "--", source, str(partial))
    os.replace(partial, dest)


def _configure(clone: Path, home: Path | None) -> None:
    gitcmd.run("config", "core.hooksPath", str(layout.hooks_dir("session", home)), cwd=clone)
    exclude = clone / ".git" / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    lines = exclude.read_text().splitlines() if exclude.exists() else []
    missing = [e for e in EXCLUDES if e not in lines]
    if missing:
        exclude.write_text("\n".join([*lines, *missing]) + "\n")


def _remote_has(clone: Path, ref: str) -> bool:
    return bool(gitcmd.out("ls-remote", "origin", ref, cwd=clone))


def _ensure_cluster_branch(clone: Path, branch: str, default_branch: str,
                           home: Path | None) -> None:
    gitcmd.run("fetch", "-q", "--prune", "origin", cwd=clone)
    if not _remote_has(clone, f"refs/heads/{branch}"):
        base = f"refs/remotes/origin/{default_branch}"
        if gitcmd.run("rev-parse", "-q", "--verify", f"{base}^{{commit}}", cwd=clone,
                      check=False).returncode != 0:
            raise VerbError("no_default_branch", branch=default_branch)
        prepush.supervisor_push(clone, "-q", "origin", f"{base}:refs/heads/{branch}", home=home)
        gitcmd.run("fetch", "-q", "origin", cwd=clone)


def _check_remote_default(clone: Path, default_branch: str) -> None:
    """The repository's default branch (origin's HEAD) must be the order's"""
    out = gitcmd.out("ls-remote", "--symref", "origin", "HEAD", cwd=clone)
    first = out.splitlines()[0] if out else ""
    actual = first.split("\t")[0].removeprefix("ref: refs/heads/") if first.startswith(
        "ref: ") else None
    if actual != default_branch:
        raise VerbError("default_branch_mismatch", recorded=default_branch, actual=actual)


def check_tree(tree: Path) -> None:
    """Refuse a tree whose tracked `.claude/settings.json` the bundle rules refuse (3.6)"""
    settings = tree / ".claude" / "settings.json"
    tracked = gitcmd.run("ls-files", "--error-unmatch", "--", ".claude/settings.json", cwd=tree,
                         check=False).returncode == 0
    problems = harness.check_tracked_settings(settings) if tracked else []
    if problems:
        raise VerbError("bad_tracked_settings", path=str(tree), problems=problems)


def order_roles(bundle_ref: str | None, home: Path | None = None) -> InstallRoles:
    """The order's bundle (or the packaged default), installed by step 4's `install_agents`"""
    bundle = harness.load(harness.bundle_dir(layout.home_dir(home),
                                             bundle_ref or harness.DEFAULT_REF))
    return lambda tree: harness.install_agents(bundle, tree)


def refresh_lead_checkout(clone: Path, cluster_id: str) -> str:
    """Fetch, then detach the clone's HEAD at `origin/cluster/<id>` (design 3.3: refreshed
    after each `integrated`); returns that SHA. The lead edits nothing, so this forces."""
    gitcmd.run("fetch", "-q", "--prune", "origin", cwd=clone)
    ref = f"refs/remotes/origin/cluster/{layout.check_cluster_id(cluster_id)}"
    sha = gitcmd.out("rev-parse", "--verify", f"{ref}^{{commit}}", cwd=clone)
    gitcmd.run("checkout", "-q", "--force", "--detach", sha, cwd=clone)
    return sha


def setup_clone(conn: sqlite3.Connection, order_id: str, source: str, *,
                install_roles: InstallRoles | None = None, config: Path | None = None,
                home: Path | None = None) -> Clone:
    """Clone, integration branch, guards, role definitions and trust for an order at
    `starting`. `source` is a repository URL or a local path."""
    order = order_row(conn, order_id)
    if order["state"] != "starting":
        raise VerbError("state_changed", state=order["state"])
    if not source or source.startswith("-"):
        raise VerbError("bad_args", detail="bad project source")
    cluster_id, default_branch = order["cluster_id"], order["default_branch"]
    if install_roles is None:
        install_roles = order_roles(order["bundle"], home)
    branch = layout.cluster_branch(cluster_id, default_branch)
    layout.ensure_clusters_dir(home)
    prepush.ensure_hooks(home)
    _write_default_branch(cluster_id, default_branch, home)
    clone = layout.clone_dir(cluster_id, home)
    _clone(source, clone)
    _configure(clone, home)
    _check_remote_default(clone, default_branch)
    _ensure_cluster_branch(clone, branch, default_branch, home)
    head = refresh_lead_checkout(clone, cluster_id)
    check_tree(clone)
    # `git clone` made a local default branch; the clone keeps none, so no `push --all` or
    # stray checkout carries it
    if gitcmd.run("rev-parse", "-q", "--verify", f"refs/heads/{default_branch}", cwd=clone,
                  check=False).returncode == 0:
        gitcmd.run("branch", "-q", "-D", default_branch, cwd=clone)
    install_roles(clone)
    trust.trust_dirs(conn, order_id, [clone], config=config, home=home)
    return Clone(order_id, cluster_id, default_branch, clone, branch, head)
