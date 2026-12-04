"""What the merge queue keeps between ticks, and the seams it shares with `mainsync` (design 3.10)

The schema is frozen, so the queue's own bookkeeping lives in `meta` under `queue/<id>/...`
keys, one JSON value each:

    queue/<order_id>/claim         {owner, until}: single flight per order (a lease)
    queue/<order_id>/current       {task_id, pr, heads, intent}: the PR being taken now
    queue/<order_id>/merge_method  "auto" | "squash" | "merge" | "local"
    queue/<order_id>/sync          {why, at}: a default-branch sync was asked for
    queue/<order_id>/intent        {action, ...}: an external action about to happen
    queue/<task_id>/repair         {cause, pr, brief}: what a repairer is told (re-spawn)

An intent is written (committed) before every external action and cleared only after the
action has been verified against GitHub or git; each tick first re-reads GitHub and git, so a
crash anywhere is finished by the next tick, never done twice.

`Sessions` is the seam to session management (steps 8 and 9): the queue never runs `claude`.
"""

import json
import shutil
import sqlite3
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from . import db, gitcmd, layout

CLAIM_LEASE_S = 900.0
SENDER = "supervisor"
#: Identity of the merge commits the supervisor makes itself
IDENT = ("user.name=cluster supervisor", "user.email=cluster", "commit.gpgsign=false")
LIVE_SESSION = ("spawning", "working", "idle", "parked")
TERMINAL_TASK = ("integrated", "failed", "cancelled")


class Sessions(Protocol):
    """What the queue needs from session management; each call is idempotent (step 8 records a
    spawn by name first and adopts it), made outside any write transaction"""

    def spawn_reviewer(self, conn: sqlite3.Connection, order_id: str, pr: int, head_sha: str,
                       brief: str) -> str | None:
        """A fresh reviewer for `pr` at `head_sha`; its session id, or None if not now"""
        ...

    def spawn_integrator(self, conn: sqlite3.Connection, order_id: str, task_id: str,
                         branch: str, brief: str) -> str | None:
        """An integrator in a worktree on `branch` (`worktrees.add_task_worktree`), the one
        branch it may push; its session id, or None if not now"""
        ...

    def end_task(self, conn: sqlite3.Connection, order_id: str, task_id: str) -> None:
        """Stop and remove the sessions of an integrated task"""
        ...


#: Called at each named point around an external action; tests replace it to crash there
def _no_hook(_name: str) -> None:
    return None


HOOK: Callable[[str], None] = _no_hook


def checkpoint(name: str) -> None:
    HOOK(name)


@dataclass
class TickResult:
    """What one tick did: `actions` in order, `waiting` reasons by task or order id"""

    order_id: str
    state: str | None = None
    busy: bool = False
    actions: list[str] = field(default_factory=list)
    waiting: dict[str, str] = field(default_factory=dict)


@dataclass
class Ctx:
    conn: sqlite3.Connection
    order_id: str
    cluster_id: str
    project: str
    repo: str
    default_branch: str
    branch: str
    clone: Path
    sessions: Sessions
    home: Path | None
    now: float
    result: TickResult

    def order(self) -> sqlite3.Row:
        return self.conn.execute("SELECT * FROM orders WHERE order_id = ?",
                                 (self.order_id,)).fetchone()

    def did(self, action: str) -> None:
        self.result.actions.append(action)

    def wait(self, key: str, why: str) -> None:
        self.result.waiting[key] = why


# -- meta keys ----------------------------------------------------------------------------------


def key(owner_id: str, what: str) -> str:
    return f"queue/{owner_id}/{what}"


def get(conn: sqlite3.Connection, k: str) -> Any:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (k,)).fetchone()
    return json.loads(row["value"]) if row and row["value"] is not None else None


def put(conn: sqlite3.Connection, k: str, value: Any) -> None:
    """Inside the caller's write; None deletes the key"""
    db.require_write(conn)
    if value is None:
        conn.execute("DELETE FROM meta WHERE key = ?", (k,))
    else:
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                     (k, json.dumps(value, sort_keys=True)))


def store(conn: sqlite3.Connection, k: str, value: Any) -> None:
    """`put` in a write of its own"""
    with db.write(conn):
        put(conn, k, value)


def claim(conn: sqlite3.Connection, order_id: str, owner: str, now: float,
          lease: float = CLAIM_LEASE_S) -> bool:
    """Take the order's queue lease; False while another owner holds an unexpired one"""
    with db.write(conn):
        held = get(conn, key(order_id, "claim"))
        if held and held.get("owner") != owner and float(held.get("until", 0)) > now:
            return False
        put(conn, key(order_id, "claim"), {"owner": owner, "until": now + lease})
    return True


def release(conn: sqlite3.Connection, order_id: str, owner: str) -> None:
    with db.write(conn):
        held = get(conn, key(order_id, "claim"))
        if held and held.get("owner") == owner:
            put(conn, key(order_id, "claim"), None)


def tell(conn: sqlite3.Connection, order_id: str, body: str, now: float,
         to: str | None = None) -> None:
    """A mailbox message (inside the caller's write); `to` None: the order's current lead"""
    db.require_write(conn)
    conn.execute("INSERT INTO messages (order_id, to_session_id, sender, body, created_at)"
                 " VALUES (?, ?, ?, ?, ?)", (order_id, to, SENDER, body, now))


def live_session(conn: sqlite3.Connection, task_id: str,
                 roles: tuple[str, ...] = ("worker", "integrator")) -> sqlite3.Row | None:
    marks = ", ".join("?" for _ in roles)
    states = ", ".join("?" for _ in LIVE_SESSION)
    return conn.execute(
        f"SELECT * FROM sessions WHERE task_id = ? AND role IN ({marks}) AND state IN"
        f" ({states}) ORDER BY created_at DESC, rowid DESC LIMIT 1",
        (task_id, *roles, *LIVE_SESSION)).fetchone()


def session_live(conn: sqlite3.Connection, session_id: str | None) -> bool:
    if not session_id:
        return False
    row = conn.execute("SELECT state FROM sessions WHERE session_id = ?",
                       (session_id,)).fetchone()
    return row is not None and row["state"] in LIVE_SESSION


# -- git in the clone ---------------------------------------------------------------------------


def fetch(ctx: Ctx) -> None:
    gitcmd.run("fetch", "-q", "--prune", "origin", cwd=ctx.clone)


def rev(ctx: Ctx, ref: str) -> str | None:
    p = gitcmd.run("rev-parse", "-q", "--verify", f"{ref}^{{commit}}", cwd=ctx.clone,
                   check=False)
    if p.returncode != 0:
        return None
    return p.stdout.strip() or None


def contains(ctx: Ctx, ancestor: str, tip: str) -> bool:
    """`ancestor` is reachable from `tip` (or equal to it)"""
    return gitcmd.run("merge-base", "--is-ancestor", ancestor, tip, cwd=ctx.clone,
                      check=False).returncode == 0


def cluster_ref(ctx: Ctx) -> str:
    return f"refs/remotes/origin/{ctx.branch}"


def default_ref(ctx: Ctx) -> str:
    return f"refs/remotes/origin/{ctx.default_branch}"


def aux_worktree(ctx: Ctx, name: str, sha: str) -> Path:
    """`wt/_sync` or `wt/_verify`, detached and clean at `sha` (whatever a crash left)"""
    if name not in ("_sync", "_verify"):
        raise ValueError(name)
    path = layout.worktrees_dir(ctx.cluster_id, ctx.home) / name
    listed = gitcmd.out("worktree", "list", "--porcelain", cwd=ctx.clone)
    registered = {str(Path(line[9:]).resolve()) for line in listed.splitlines()
                  if line.startswith("worktree ")}
    if str(path.resolve()) not in registered:
        if path.exists():
            shutil.rmtree(path)
        gitcmd.run("worktree", "prune", cwd=ctx.clone)
        path.parent.mkdir(parents=True, exist_ok=True)
        gitcmd.run("worktree", "add", "-q", "--force", "--detach", str(path), sha, cwd=ctx.clone)
    else:
        gitcmd.run("reset", "-q", "--hard", cwd=path)  # also ends a merge a crash left
        gitcmd.run("checkout", "-q", "--force", "--detach", sha, cwd=path)
    gitcmd.run("clean", "-q", "-ffdx", cwd=path)
    return path


def conflicted(cwd: Path) -> list[str]:
    out = gitcmd.out("diff", "--name-only", "--diff-filter=U", cwd=cwd)
    return sorted({line for line in out.splitlines() if line})


def run_tests(ctx: Ctx, sha: str, command: str, timeout_s: float) -> tuple[str, str]:
    """The order's `test_cmd` in `wt/_verify` at `sha`: (`green` | `red` | `timeout`, the
    output's last lines)"""
    wt = aux_worktree(ctx, "_verify", sha)
    env = gitcmd.env()
    env.pop("GIT_TERMINAL_PROMPT", None)
    try:
        p = subprocess.run(["sh", "-c", command], cwd=wt, capture_output=True, text=True,
                           env={**env, "CI": "1", "PWD": str(wt)}, timeout=max(1.0, timeout_s))
    except subprocess.TimeoutExpired:
        return "timeout", f"test command still running after {int(timeout_s)} s"
    tail = "\n".join((p.stdout + p.stderr).strip().splitlines()[-15:])
    return ("green" if p.returncode == 0 else "red"), tail


def short(sha: str | None) -> str:
    return (sha or "")[:12]
