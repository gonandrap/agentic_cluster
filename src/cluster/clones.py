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

Tracked project settings (`.claude/settings.json`, and `.claude/settings.local.json` if tracked)
are read from `origin/<default>` before the integration branch is pushed, and from each tree at
checkout. Keys that break the guards (`harness.guard_breaking_keys`: `disableAllHooks`,
`apiKeyHelper` and the other command-running helpers, MCP auto-enable keys, env names that
reroute the hook or git) refuse the order or tree (`bad_tracked_settings`), nothing pushed.
Tracked `hooks`, `permissions` and other keys are allowed and returned as `tracked_settings`
(files, keys, hook events) for the caller to report.

`ensure_guard` (prepush) re-pins `core.hooksPath` at setup and on every lead refresh.

Role definitions: by default the order's bundle (`orders.bundle`, else the packaged default) is
loaded and the order's vendor writes the files its CLI reads (`Vendor.prepare_tree`; Claude:
`.claude/agents/cluster-<role>.md`) into the clone, listed in the clone's `info/exclude`
(`Vendor.tree_excludes`) so no commit carries them. `install_roles` replaces that. Trust goes to
the vendor's trust store (`Vendor.trust`).
"""

import json
import os
import shutil
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import gitcmd, harness, layout, prepush, vendors
from .errors import VerbError
from .orders import order_row

#: Writes the bundle's role definitions into a tree
InstallRoles = Callable[[Path], Any]

#: Untracked files the cluster writes into the clone for Claude, kept out of every commit
EXCLUDES = vendors.get(vendors.DEFAULT).tree_excludes()


#: Tracked settings files a tree may carry (project scope; `local` when committed)
SETTINGS_FILES = (".claude/settings.json", ".claude/settings.local.json")


@dataclass(frozen=True)
class TrackedSettings:
    """What a tree's tracked settings hold, when nothing in them breaks the guards"""

    files: list[str] = field(default_factory=list)
    keys: list[str] = field(default_factory=list)
    hook_events: list[str] = field(default_factory=list)

    def note(self) -> dict[str, Any]:
        return {"files": self.files, "keys": self.keys, "hook_events": self.hook_events}


@dataclass(frozen=True)
class Clone:
    order_id: str
    cluster_id: str
    default_branch: str
    path: Path
    branch: str
    head: str
    tracked_settings: TrackedSettings = field(default_factory=TrackedSettings)
    tampered: list[str] = field(default_factory=list)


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


def _configure(clone: Path, home: Path | None,
               excludes: tuple[str, ...] = EXCLUDES) -> None:
    """First pin of `core.hooksPath` (a fresh clone has none); a changed pin is left for
    `ensure_guard` to repair and report. `excludes`: the vendor's untracked files"""
    if gitcmd.run("config", "--local", "--get-all", "core.hooksPath", cwd=clone,
                  check=False).returncode == 1:
        gitcmd.run("config", "--local", "core.hooksPath", str(layout.hooks_dir("session", home)),
                   cwd=clone)
    exclude = clone / ".git" / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    lines = exclude.read_text().splitlines() if exclude.exists() else []
    missing = [e for e in excludes if e not in lines]
    if missing:
        exclude.write_text("\n".join([*lines, *missing]) + "\n")


def _remote_has(clone: Path, ref: str) -> bool:
    return bool(gitcmd.out("ls-remote", "origin", ref, cwd=clone))


def _ensure_cluster_branch(clone: Path, branch: str, default_branch: str,
                           home: Path | None) -> None:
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


def tracked_settings(tree: Path, rev: str = "HEAD",
                     refused: tuple[str, ...] = ()) -> TrackedSettings:
    """The tracked settings at `rev` in `tree`; `bad_tracked_settings` if any key breaks the
    guards (design 3.6), or if `rev` tracks any of `refused` (the order's vendor's
    `tracked_refused`). Read from git, so it works before anything is checked out."""
    listed = gitcmd.out("ls-tree", "--name-only", rev, "--", *SETTINGS_FILES, cwd=tree)
    out = TrackedSettings()
    problems: list[str] = []
    if refused:
        carried = gitcmd.out("ls-tree", "-r", "--name-only", rev, "--", *refused, cwd=tree)
        problems += [f"{name}: the CLI's own project configuration may not be tracked"
                     for name in sorted(set(carried.splitlines()))]
    for name in sorted(set(listed.splitlines())):
        text = gitcmd.out("show", f"{rev}:{name}", cwd=tree)
        try:
            data = json.loads(text) if text.strip() else {}
        except ValueError:
            problems.append(f"{name}: not JSON")
            continue
        problems += harness.guard_breaking_keys(data, name)
        if isinstance(data, dict):
            out.files.append(name)
            out.keys.extend(k for k in sorted(data) if k not in out.keys)
            hooks = data.get("hooks")
            if isinstance(hooks, dict):
                out.hook_events.extend(e for e in sorted(hooks) if e not in out.hook_events)
    if problems:
        raise VerbError("bad_tracked_settings", path=str(tree), rev=rev, problems=problems)
    return out


def order_roles(bundle_ref: str | None, home: Path | None = None,
                vendor: str | None = None) -> InstallRoles:
    """The order's bundle (or the packaged default), installed by the vendor's `prepare_tree`
    (Claude: step 4's `install_agents`)"""
    bundle = harness.load(harness.bundle_dir(layout.home_dir(home),
                                             bundle_ref or harness.DEFAULT_REF))
    v = vendors.get(vendor)
    return lambda tree: v.prepare_tree(tree, bundle)


def refresh_lead_checkout(clone: Path, cluster_id: str, home: Path | None = None,
                          refused: tuple[str, ...] = ()) -> tuple[str, prepush.Guard]:
    """Re-assert the guard, fetch, check the new tree's tracked settings, then detach the
    clone's HEAD at `origin/cluster/<id>` (design 3.3: refreshed after each `integrated`).
    Returns that SHA and what `ensure_guard` repaired. The lead edits nothing, so this forces."""
    guard = prepush.ensure_guard(clone, home)
    gitcmd.run("fetch", "-q", "--prune", "origin", cwd=clone)
    ref = f"refs/remotes/origin/cluster/{layout.check_cluster_id(cluster_id)}"
    sha = gitcmd.out("rev-parse", "--verify", f"{ref}^{{commit}}", cwd=clone)
    tracked_settings(clone, sha, refused)
    gitcmd.run("checkout", "-q", "--force", "--detach", sha, cwd=clone)
    from . import host  # the hosts' rule-file baselines follow the new tree (D86)

    host.rebaseline_rules(layout.home_dir(home), cluster_id, clone)
    return sha, guard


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
    v = vendors.of(order)
    if install_roles is None:
        install_roles = order_roles(order["bundle"], home, v.name)
    branch = layout.cluster_branch(cluster_id, default_branch)
    layout.ensure_clusters_dir(home)
    prepush.ensure_hooks(home)
    _write_default_branch(cluster_id, default_branch, home)
    clone = layout.clone_dir(cluster_id, home)
    _clone(source, clone)
    _configure(clone, home, v.tree_excludes())
    gitcmd.run("fetch", "-q", "--prune", "origin", cwd=clone)
    _check_remote_default(clone, default_branch)
    refused = v.tracked_refused
    # before anything is pushed
    tracked_settings(clone, f"refs/remotes/origin/{default_branch}", refused)
    _ensure_cluster_branch(clone, branch, default_branch, home)
    head, guard = refresh_lead_checkout(clone, cluster_id, home, refused)
    found = tracked_settings(clone, head, refused)
    # `git clone` made a local default branch; the clone keeps none, so no `push --all` or
    # stray checkout carries it
    if gitcmd.run("rev-parse", "-q", "--verify", f"refs/heads/{default_branch}", cwd=clone,
                  check=False).returncode == 0:
        gitcmd.run("branch", "-q", "-D", default_branch, cwd=clone)
    install_roles(clone)
    v.trust(conn, order_id, [clone], config=config, home=home)
    return Clone(order_id, cluster_id, default_branch, clone, branch, head, found,
                 guard.tampered)
