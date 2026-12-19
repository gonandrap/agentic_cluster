# cluster hook protocol 1
"""The default branch into the integration branch (design 3.10, "To main")

When: at start (the branch was cut from the default branch, so this only records
`orders.synced_main_sha`), always in `finishing` (before the PR to the default branch is
verified), and when asked: the client's `sync` verb, or another cluster of the project merging
its PR to the default branch (`request_project_sync`). A `running` order is otherwise left
alone, so its workers' base moves only when it has to.

How: in `wt/_sync`, `git merge --no-ff origin/<default>` on top of `origin/cluster/<id>`: a
real merge commit, the default branch one of its parents, never a squash or a rebase of shared
history. The supervisor pushes it to `cluster/<id>` through its own pre-push hook, without
force, so the push is a fast-forward or nothing. On a conflict nothing is pushed: a `main_sync`
task is created and an integrator spawned on its own branch with the conflicting files; its PR
lands through the queue by fast-forward (`queue`), keeping the default branch a parent.

`synced_main_sha` is always `merge-base(origin/<default>, origin/cluster/<id>)`: the newest
default-branch commit the integration branch contains. A `synced` event is emitted when it
changes.
"""

import sqlite3

from . import db, events, gitcmd, ids, integrity, layout, machines
from . import queuestate as qs
from .orders import base_sha_of
from .queuestate import Ctx

#: Orders whose integration branch may take the default branch in when asked
SYNCABLE = ("running", "paused", "finishing", "ready_for_main")


def request_sync(conn: sqlite3.Connection, order_id: str, why: str,
                 now: float | None = None) -> None:
    """Ask for a default-branch sync at the order's next tick (the `sync` verb applies this)"""
    qs.store(conn, qs.key(order_id, "sync"), {"why": why, "at": db.now() if now is None else now})


def request_project_sync(conn: sqlite3.Connection, project: str, *, except_order: str | None,
                         why: str, now: float | None = None) -> list[str]:
    """Every other open cluster of the project syncs at its next tick; their ids"""
    marks = ", ".join("?" for _ in SYNCABLE)
    rows = conn.execute(f"SELECT order_id FROM orders WHERE project = ? AND state IN ({marks})",
                        (project, *SYNCABLE)).fetchall()
    out = [r["order_id"] for r in rows if r["order_id"] != except_order]
    for oid in out:
        request_sync(conn, oid, why, now)
    return out


def record_synced(ctx: Ctx) -> None:
    """Record what the integration branch now contains of the default branch (after a fetch)"""
    main_sha, cluster_sha = qs.rev(ctx, qs.default_ref(ctx)), qs.rev(ctx, qs.cluster_ref(ctx))
    if not main_sha or not cluster_sha:
        return
    base = qs.out("merge-base", main_sha, cluster_sha, cwd=ctx.clone)
    intent = qs.get(ctx.conn, qs.key(ctx.order_id, "intent"))
    landed = bool(intent and intent.get("action") == "main_merge"
                  and qs.contains(ctx, intent["main_sha"], cluster_sha))
    with db.write(ctx.conn):
        current = ctx.conn.execute("SELECT synced_main_sha FROM orders WHERE order_id = ?",
                                   (ctx.order_id,)).fetchone()["synced_main_sha"]
        if base == main_sha:
            qs.put(ctx.conn, qs.key(ctx.order_id, "sync"), None)
        if landed:
            qs.put(ctx.conn, qs.key(ctx.order_id, "intent"), None)
        if current != base:
            ctx.conn.execute("UPDATE orders SET synced_main_sha = ? WHERE order_id = ?",
                             (base, ctx.order_id))
            events.append_for_order(ctx.conn, "synced", ctx.order_id, ts=ctx.now,
                                    main_sha=base, cluster_sha=cluster_sha)
            ctx.did(f"synced {qs.short(base)}")


def open_main_sync(conn: sqlite3.Connection, order_id: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM tasks WHERE order_id = ? AND kind = 'main_sync' AND"
                        " state NOT IN ('integrated', 'failed', 'cancelled')"
                        " ORDER BY created_at LIMIT 1", (order_id,)).fetchone()


def sync_main(ctx: Ctx, *, force: bool) -> str:
    """Bring the default branch in if due. Returns `current` (nothing to merge), `not_due`,
    `synced` (merged and pushed), `conflict` (a main_sync task now owns it) or `pending_task`
    (one already does)."""
    qs.fetch(ctx)
    main_sha, cluster_sha = qs.rev(ctx, qs.default_ref(ctx)), qs.rev(ctx, qs.cluster_ref(ctx))
    if not main_sha or not cluster_sha:
        ctx.wait(ctx.order_id, "the default or the integration branch is missing on the remote")
        return "not_due"
    if qs.contains(ctx, main_sha, cluster_sha):
        record_synced(ctx)
        return "current"
    if open_main_sync(ctx.conn, ctx.order_id) is not None:
        ctx.wait(ctx.order_id, f"a main_sync task is merging {ctx.default_branch} in")
        return "pending_task"
    order = ctx.order()
    asked = qs.get(ctx.conn, qs.key(ctx.order_id, "sync"))
    initial_sync_due = order["synced_main_sha"] is None and base_sha_of(order) is None
    if not (force or asked or initial_sync_due):
        return "not_due"
    with db.write(ctx.conn):
        qs.put(ctx.conn, qs.key(ctx.order_id, "intent"),
               {"action": "main_merge", "main_sha": main_sha, "cluster_sha": cluster_sha,
                "at": ctx.now})
    wt = qs.aux_worktree(ctx, "_sync", cluster_sha)
    p = qs.git("merge", "--no-ff", "--no-edit", "-m",
               f"Merge {ctx.default_branch} into {ctx.branch}", main_sha, cwd=wt, check=False,
               config=qs.IDENT)
    if p.returncode != 0:
        files = qs.conflicted(wt)
        qs.git("merge", "--abort", cwd=wt, check=False)
        if not files:
            raise gitcmd.GitError(["merge", main_sha], p.returncode, p.stderr)
        with db.write(ctx.conn):
            qs.put(ctx.conn, qs.key(ctx.order_id, "intent"), None)
        _main_conflict(ctx, main_sha, cluster_sha, files)
        return "conflict"
    merge_sha = qs.out("rev-parse", "HEAD", cwd=wt)
    qs.checkpoint("main_sync.push")
    qs.push(ctx, wt, "-q", "origin", f"{merge_sha}:refs/heads/{ctx.branch}")
    qs.checkpoint("main_sync.pushed")
    qs.fetch(ctx)
    if qs.rev(ctx, qs.cluster_ref(ctx)) != merge_sha:
        ctx.wait(ctx.order_id, "the integration branch moved during the default-branch sync")
        return "not_due"
    ctx.did(f"merged {ctx.default_branch} {qs.short(main_sha)} into {ctx.branch}")
    record_synced(ctx)
    qs.refresh_lead(ctx)
    return "synced"


def _brief(ctx: Ctx, main_sha: str, files: list[str]) -> str:
    listed = "\n".join(f"- {f}" for f in files)
    return (f"Main sync for {ctx.branch}: merging {ctx.default_branch} at {main_sha} into it "
            f"conflicts in:\n{listed}\n\nMerge it on your branch, which starts at "
            f"{ctx.branch}: `git fetch origin` then `git merge origin/{ctx.default_branch}` "
            "(a real merge commit; never rebase or squash it), resolve keeping both sides' "
            "intent, run the tests, push your branch, open a PR into "
            f"{ctx.branch} and run `cluster delivered --pr <n>`.")


def _main_conflict(ctx: Ctx, main_sha: str, cluster_sha: str, files: list[str]) -> None:
    conn = ctx.conn
    with db.write(conn):
        tid = ids.new_task_id(ctx.cluster_id, ctx.default_branch, taken=lambda t: conn.execute(
            "SELECT 1 FROM tasks WHERE task_id = ?", (t,)).fetchone() is not None)
        branch = layout.task_branch(ctx.cluster_id, tid, ctx.default_branch)
        brief = _brief(ctx, main_sha, files)
        seal = integrity.task_seal(tid, ctx.order_id, branch, home=ctx.home)
        conn.execute(
            "INSERT INTO tasks (task_id, order_id, kind, title, brief, state, reason, branch,"
            " created_at, updated_at, seal) VALUES (?, ?, 'main_sync', ?, ?, 'pending',"
            " 'main_conflict', ?, ?, ?, ?)",
            (tid, ctx.order_id, f"Merge {ctx.default_branch} into {ctx.branch}", brief, branch,
             ctx.now, ctx.now, seal))
        qs.put(conn, qs.key(tid, "repair"), {"cause": "main_conflict", "pr": None,
                                             "brief": brief})
        qs.tell(conn, ctx.order_id,
                f"main sync: merging {ctx.default_branch} into {ctx.branch} conflicts in "
                f"{', '.join(files[:5])}{' ...' if len(files) > 5 else ''}; main_sync task "
                f"{tid} and an integrator take it.", ctx.now)
    ctx.did(f"main conflict -> task {tid}")
    spawn_main_sync(ctx, tid)


def spawn_main_sync(ctx: Ctx, task_id: str) -> str | None:
    """Spawn the integrator of a `pending` main_sync task; on success it is `running`"""
    task = ctx.conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
    saved = qs.get(ctx.conn, qs.key(task_id, "repair")) or {}
    sid = ctx.sessions.spawn_integrator(ctx.conn, ctx.order_id, task_id, task["branch"],
                                        saved.get("brief") or task["brief"])
    if sid is None:
        ctx.wait(task_id, "waiting for an integrator to be spawned")
        return None
    with db.write(ctx.conn):
        machines.move_task(ctx.conn, task_id, "pending", "running", reason="main_conflict",
                           now=ctx.now)
        events.append_for_order(ctx.conn, "needs_repair", ctx.order_id, ts=ctx.now,
                                task_id=task_id, pr=None, cause="main_conflict",
                                repairer_session_id=sid)
    return sid

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
