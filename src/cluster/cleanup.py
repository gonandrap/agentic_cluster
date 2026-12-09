"""Cleanup of a finished cluster (design 2.4, "Cleanup")

`merged` and `cancelled`: stop and remove sessions, close open PRs based on the integration
branch (through `ghcmd`; the PR to the default branch is the user's), delete task and cluster
branches (remote and local), worktrees, the clone and trust entries; emit `cleaned`. `failed`
keeps branches and clone until `purge`, which then removes the same things.

Each part checks what is still there, so a re-run after a crash finishes the job; `cleaned`
lists what this run removed, `orders.cleaned_at` is set with it, and a re-run emits it again
only if it removed something.
Order: sessions, PRs, remote branches (these need the clone), worktrees, local branches, trust,
then the cluster directory, renamed aside before it is deleted so a half-deleted clone is never
mistaken for a whole one.

Sessions belong to step 8: `stop_sessions(order_id)` is its seam and returns the session ids it
stopped and removed.
"""

import os
import shutil
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import db, events, ghcmd, gitcmd, layout, machines, prepush, vendors
from .errors import VerbError
from .orders import order_row

StopSessions = Callable[[str], list[str]]

FULL = frozenset({"merged", "cancelled"})


GhError = ghcmd.GhError


def _close_prs(repo: str, cluster_id: str, default_branch: str,
               main_pr: int | None = None) -> list[int]:
    """Close every open PR based on the integration branch, through `ghcmd.close_pr` (which
    re-reads each PR's base and refuses the PR to the default branch). The PR to the default
    branch is the user's: never closed here"""
    branch = f"cluster/{cluster_id}"
    listed = ghcmd.json_call(["pr", "list", "--base", branch, "--state", "open", "--limit",
                              "1000", "--json", "number,baseRefName,headRefName"],
                             repo=repo) or []
    mine = sorted(int(p["number"]) for p in listed if p.get("baseRefName") == branch)
    for number in mine:
        ghcmd.close_pr(repo, number, base=branch, default_branch=default_branch,
                       protected=[main_pr])
    return mine


def _remote_branches(clone: Path, cluster_id: str) -> list[str]:
    out = gitcmd.out("ls-remote", "--heads", "origin", f"refs/heads/cluster/{cluster_id}",
                     f"refs/heads/work/{cluster_id}/*", cwd=clone)
    return sorted(line.split("\t", 1)[1] for line in out.splitlines() if "\t" in line)


def _local_branches(clone: Path, cluster_id: str) -> list[str]:
    out = gitcmd.out("for-each-ref", "--format=%(refname)", f"refs/heads/work/{cluster_id}/",
                     f"refs/heads/cluster/{cluster_id}", cwd=clone)
    return sorted(out.splitlines())


def _worktrees(clone: Path, cluster_id: str, home: Path | None) -> list[str]:
    root = layout.worktrees_dir(cluster_id, home)
    removed = []
    listing = gitcmd.out("worktree", "list", "--porcelain", cwd=clone)
    for line in listing.splitlines():
        if not line.startswith("worktree "):
            continue
        path = Path(line[len("worktree "):]).resolve()
        if path.parent == root:
            gitcmd.run("worktree", "remove", "--force", str(path), cwd=clone)
            removed.append(path.name)
    gitcmd.run("worktree", "prune", cwd=clone)
    return removed


#: What cleanup keeps of a hosted session's directory (D37): the canonical transcript, which
#: the store's `transcript_path` names and usage is counted from
KEPT = ("transcript.jsonl",)


def _empty_hosts(cluster_id: str, home: Path | None) -> None:
    """Each session host directory of the cluster loses everything but its transcript (D37,
    D89): the inbox, state, raw stream, CLI home (a Codex rollout, its login link) and logs
    go, `transcript.jsonl` stays with the `removed` marker the roster skips; a directory left
    with nothing is removed"""
    hosts = layout.hosts_cluster_dir(layout.home_dir(home), layout.check_cluster_id(cluster_id))
    if not hosts.is_dir() or hosts.is_symlink():
        return
    for d in sorted(hosts.iterdir()):
        if d.is_symlink() or not d.is_dir():
            d.unlink(missing_ok=True)
            continue
        for child in d.iterdir():
            if child.name in KEPT and child.is_file() and not child.is_symlink():
                continue
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child, ignore_errors=True)
            else:
                child.unlink(missing_ok=True)
        if any(d.iterdir()):
            from .vendors.hosted import REMOVED

            (d / REMOVED).write_text("")
        else:
            d.rmdir()


def _remove_dir(cluster_id: str, home: Path | None) -> bool:
    _empty_hosts(cluster_id, home)
    target = layout.cluster_dir(cluster_id, home)
    trash = target.with_name(f".trash-{cluster_id}")
    if target.exists():
        if trash.exists():
            shutil.rmtree(trash)
        os.replace(target, trash)
    if trash.exists():
        shutil.rmtree(trash)
        return True
    return False


def cleanup(conn: sqlite3.Connection, order_id: str, *, purge: bool = False,
            stop_sessions: StopSessions | None = None, config: Path | None = None,
            home: Path | None = None) -> dict[str, Any]:
    """Remove what the finished cluster left; `purge` for a `failed` one. Returns `removed`."""
    order = order_row(conn, order_id)
    state, cluster_id = order["state"], order["cluster_id"]
    if state == "failed" and not purge:
        return {"ok": True, "order_id": order_id, "kept": True, "removed": {}}
    if state not in FULL and state != "failed":
        raise VerbError("state_changed", state=state)
    layout.check_cluster_id(cluster_id)
    clone = layout.clone_dir(cluster_id, home)
    has_clone = (clone / ".git").is_dir()
    removed: dict[str, Any] = {"sessions": [], "prs": [], "branches": [], "worktrees": [],
                               "trust": [], "clone": False}
    if stop_sessions is not None:
        removed["sessions"] = stop_sessions(order_id)
    if has_clone:  # no clone: never set up, or a previous run got past every remote step
        removed["prs"] = _close_prs(order["repo"], cluster_id, order["default_branch"],
                                    order["main_pr"])
        remote = _remote_branches(clone, cluster_id)
        if remote:
            prepush.supervisor_push(clone, "-q", "origin", "--delete", *remote, home=home)
        removed["branches"] += [f"origin:{r.removeprefix('refs/heads/')}" for r in remote]
        removed["worktrees"] = _worktrees(clone, cluster_id, home)
        gitcmd.run("checkout", "-q", "--detach", cwd=clone, check=False)
        local = _local_branches(clone, cluster_id)
        for ref in local:
            gitcmd.run("branch", "-q", "-D", ref.removeprefix("refs/heads/"), cwd=clone)
        removed["branches"] += [r.removeprefix("refs/heads/") for r in local]
    notes: list[str] = []
    v = vendors.for_teardown(order)
    if v is None:  # nothing of a vendor this install lacks could have been trusted here
        notes.append(f"trust: vendor {order['vendor']!r} has no adapter here; skipped")
    else:
        removed["trust"] = v.untrust(conn, order_id, config=config, home=home)
    removed["clone"] = _remove_dir(cluster_id, home)
    anything = any(removed.values())
    with db.write(conn):
        seen = conn.execute("SELECT cleaned_at FROM orders WHERE order_id = ?",
                            (order_id,)).fetchone()["cleaned_at"]
        from . import reopen

        reopen.forget_order(conn, order_id)  # its reopen records (design 3.11)
        # a pause hold an order ended before it was cleared at its end
        conn.execute("DELETE FROM meta WHERE key IN (?, ?)",
                     (machines.HOLD_KEY.format(order_id=order_id),
                      machines.RED_WATCH_KEY.format(order_id=order_id)))
        if anything or seen is None:
            ts = db.now()
            conn.execute("UPDATE orders SET cleaned_at = ? WHERE order_id = ?", (ts, order_id))
            extra = {"notes": notes} if notes else {}
            events.append_for_order(conn, "cleaned", order_id, ts=ts, removed=removed, **extra)
    out: dict[str, Any] = {"ok": True, "order_id": order_id, "removed": removed}
    if notes:
        out["notes"] = notes
    return out
