"""The merge queue, the default-branch sync and the PR to the default branch (design 3.10)

`tick(conn, order_id, sessions=...)` is one step of one order's queue, for the supervisor's
2-second loop. It is safe to call repeatedly and concurrently: a lease in `meta` (single flight
per order) lets one caller act, the others return `busy`. Every external action is preceded
by a committed intent and followed by verification against GitHub and git; every tick starts by
re-reading both, so a crash at any point is finished by the next tick and never doubled.

Internal PRs (task branch -> `cluster/<id>`) merge without the client:

- **Take**: the first ready PR (`graph.next_ready`: `in_queue`, every edge target
  integrated), one at a time per cluster; blocked PRs are skipped, not waited on.
- **Belongs**: base exactly `cluster/<id>` (never the default branch), head the task's own
  branch, the PR recorded for that task only; else `needs_repair` `bad_pr`, never merged.
- **Sync**: only the PR being taken is brought up to the integration head (`gh pr
  update-branch`); the others go stale and are synced when taken. Conflict: `sync_conflict`
  with the file list.
- **CI** on the exact head SHA: every `ci_check` green in that head's rollup and `test_cmd`
  green in `wt/_verify`; a check not reported is not green; past `ci_timeout`: `ci_timeout`.
- **Review**: a fresh reviewer per take, its verdict read from `prs.review_state`; kept across
  a sync the queue made itself, reset when the author's head changes. Fail: `review_fail`.
- **Merge**: re-read; base and head must still be what was verified; `gh pr merge
  --match-head-commit`; a `main_sync` task by fast-forward push.
- **After**: task `integrated`, remote task branch deleted, worker ended, lead told, lead
  checkout refreshed.
- **Repair**: the worker if alive (mailbox), else an integrator on the PR's own head branch;
  the queue moves on.

Merge method per order (`set_merge_method`): `auto` (default) asks GitHub what the repository
allows (`gh repo view`): squash if allowed (one commit per task, design 3.10), else a merge
commit, else `local`: the supervisor merges in `wt/_sync` (`--no-ff`) and pushes the
integration branch by fast-forward through its pre-push hook; GitHub then marks the PR merged.

The PR to the default branch (`finishing`): every task terminal and the graph's predecessors
merged; the default branch merged in (`mainsync`); the PR created once (or adopted, its title
and body updated) from the lead's summary; its CI on the exact head: green -> `ready_for_main`,
red or timeout -> `running` with the lead told. In `ready_for_main` the queue watches it: the
user's merge -> `merged` (and every other open cluster of the project syncs), closed ->
`cancelled`, the default branch moved -> `finishing` (re-sync, re-verify). The cluster never
merges it, never pushes to or edits the default branch, never edits a PR's base (`ghcmd`).
"""

import json
import sqlite3
import uuid
from typing import Any

from . import clones, db, events, ghcmd, gitcmd, graph, layout, machines, mainsync, prepush
from . import queuestate as qs
from .errors import StateChanged, VerbError
from .orders import order_row
from .queuestate import Ctx, Sessions, TickResult

METHODS = ("auto", "squash", "merge", "local")
QUEUE_STATES = ("running", "finishing")
UPDATE_GRACE_S = 120.0
HEAD_MOVED = "Head branch was modified"

__all__ = ["METHODS", "Sessions", "TickResult", "merge_method", "set_merge_method", "tick"]


def set_merge_method(conn: sqlite3.Connection, order_id: str, method: str) -> None:
    """How this order's internal PRs merge: `auto`, `squash`, `merge` or `local`"""
    if method not in METHODS:
        raise VerbError("bad_args", detail=f"merge method must be one of {', '.join(METHODS)}")
    order_row(conn, order_id)
    qs.store(conn, qs.key(order_id, "merge_method"), method)


def merge_method(conn: sqlite3.Connection, order_id: str) -> str:
    return qs.get(conn, qs.key(order_id, "merge_method")) or "auto"


def tick(conn: sqlite3.Connection, order_id: str, *, sessions: Sessions,
         home: Any = None, now: float | None = None, owner: str | None = None) -> TickResult:
    """One step of the order's queue, sync and PR to the default branch"""
    ts = db.now() if now is None else now
    owner = owner or uuid.uuid4().hex
    result = TickResult(order_id)
    if not qs.claim(conn, order_id, owner, ts):
        result.busy = True
        return result
    try:
        order = order_row(conn, order_id)
        result.state = order["state"]
        if order["state"] not in (*QUEUE_STATES, "ready_for_main"):
            return result
        clone = layout.clone_dir(order["cluster_id"], home)
        if not (clone / ".git").is_dir():
            result.waiting[order_id] = "no clone yet"
            return result
        prepush.ensure_guard(clone, home)
        ctx = Ctx(conn=conn, order_id=order_id, cluster_id=order["cluster_id"],
                  project=order["project"], repo=order["repo"],
                  default_branch=order["default_branch"],
                  branch=layout.cluster_branch(order["cluster_id"], order["default_branch"]),
                  clone=clone, sessions=sessions, home=home, now=ts, result=result)
        qs.fetch(ctx)
        _tidy(ctx)
        if order["state"] == "running":
            mainsync.sync_main(ctx, force=False)
        if order["state"] in QUEUE_STATES:
            _queue_step(ctx)
        state = ctx.order()["state"]
        if state == "finishing":
            _finish_step(ctx)
        elif state == "ready_for_main":
            _ready_step(ctx)
        result.state = ctx.order()["state"]
        return result
    finally:
        qs.release(conn, order_id, owner)


# -- the internal queue -----------------------------------------------------------------------


def _task(ctx: Ctx, task_id: str) -> sqlite3.Row | None:
    return ctx.conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()


def _task_branch(ctx: Ctx, task: sqlite3.Row) -> str:
    return task["branch"] or layout.task_branch(ctx.cluster_id, task["task_id"],
                                                ctx.default_branch)


def _pr_row(ctx: Ctx, number: int) -> sqlite3.Row | None:
    return ctx.conn.execute("SELECT * FROM prs WHERE order_id = ? AND number = ?",
                            (ctx.order_id, number)).fetchone()


def _ensure_pr_row(ctx: Ctx, number: int, task_id: str | None, view: dict[str, Any],
                   queued_at: float | None) -> sqlite3.Row:
    with db.write(ctx.conn):
        if _pr_row(ctx, number) is None:
            ctx.conn.execute(
                "INSERT INTO prs (order_id, number, task_id, base, head_sha, state, url,"
                " review_state, queued_at, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, 'open', ?, 'none', ?, ?, ?)",
                (ctx.order_id, number, task_id, view.get("baseRefName"), view.get("headRefOid"),
                 view.get("url"), queued_at, ctx.now, ctx.now))
        row = _pr_row(ctx, number)
        if row is not None and view.get("state") == "OPEN" and row["state"] == "closed":
            machines.move_pr(ctx.conn, ctx.order_id, number, "closed", "open", now=ctx.now)
    found = _pr_row(ctx, number)
    assert found is not None
    return found


def _set_pr(ctx: Ctx, number: int, **cols: Any) -> None:
    sets = ", ".join(f"{c} = ?" for c in cols)
    with db.write(ctx.conn):
        ctx.conn.execute(f"UPDATE prs SET {sets}, updated_at = ? WHERE order_id = ? AND"
                         " number = ?", (*cols.values(), ctx.now, ctx.order_id, number))


def _save_current(ctx: Ctx, cur: dict[str, Any] | None) -> None:
    qs.store(ctx.conn, qs.key(ctx.order_id, "current"), cur)


def _queue_step(ctx: Ctx) -> None:
    conn = ctx.conn
    cur = qs.get(conn, qs.key(ctx.order_id, "current"))
    if cur:
        task = _task(ctx, cur["task_id"])
        if task is None or task["state"] != "in_queue" or task["pr"] != cur["pr"]:
            cur = None
        elif graph.task_blockers(conn, task["task_id"]) and not cur.get("intent"):
            ctx.did(f"{task['task_id']} blocked again: skipped")
            cur = None
        if cur is None:
            _save_current(ctx, None)
    for tid, why in graph.wait_reasons(conn, ctx.project).items():
        t = _task(ctx, tid)
        if t is not None and t["order_id"] == ctx.order_id and t["state"] == "in_queue":
            ctx.wait(tid, why)
    if not cur:
        tid = graph.next_ready(conn, ctx.order_id)
        if tid is None:
            return
        task = _task(ctx, tid)
        assert task is not None
        if task["pr"] is None:
            _repair(ctx, task, None, "bad_pr", "delivered without a PR number")
            return
        cur = {"task_id": tid, "pr": task["pr"], "heads": [], "intent": None}
        _save_current(ctx, cur)
        ctx.did(f"take {tid} PR #{task['pr']}")
    task = _task(ctx, cur["task_id"])
    assert task is not None
    _take(ctx, task, cur)


def _belongs(ctx: Ctx, task: sqlite3.Row, view: dict[str, Any], row: sqlite3.Row | None
             ) -> list[str]:
    problems = []
    base, head = view.get("baseRefName"), view.get("headRefName")
    if base == ctx.default_branch:
        problems.append(f"its base is the default branch {ctx.default_branch}: never merged")
    elif base != ctx.branch:
        problems.append(f"its base is {base!r}, not {ctx.branch}")
    if head != _task_branch(ctx, task):
        problems.append(f"its head is {head!r}, not the task's branch {_task_branch(ctx, task)}")
    if row is not None and row["task_id"] not in (None, task["task_id"]):
        problems.append(f"it is recorded for task {row['task_id']}")
    other = ctx.conn.execute("SELECT task_id FROM tasks WHERE order_id = ? AND pr = ? AND"
                             " task_id != ? AND state != 'cancelled'",
                             (ctx.order_id, task["pr"], task["task_id"])).fetchone()
    if other is not None:
        problems.append(f"task {other['task_id']} delivered the same PR")
    return problems


def _take(ctx: Ctx, task: sqlite3.Row, cur: dict[str, Any]) -> None:
    tid, number = task["task_id"], int(cur["pr"])
    view = ghcmd.view(ctx.repo, number)
    row = _pr_row(ctx, number)
    if view.get("state") == "MERGED":
        _merged_on_github(ctx, task, cur, view)
        return
    intent = cur.get("intent") or {}
    if intent.get("action") == "merge" and intent.get("method") in ("local", "fast_forward"):
        if qs.contains(ctx, intent["sha"], qs.cluster_ref(ctx)):
            _land(ctx, task, cur, intent["sha"], intent["method"], intent.get("merge_sha"))
            return
    problems = _belongs(ctx, task, view, row)
    if view.get("state") == "CLOSED":
        problems.append("it was closed")
    if problems:
        _repair(ctx, task, number, "bad_pr", f"PR #{number} refused: " + "; ".join(problems))
        return
    row = _ensure_pr_row(ctx, number, tid, view, task["delivered_at"])
    head = view["headRefOid"]
    base_sha = qs.rev(ctx, qs.cluster_ref(ctx))
    assert base_sha is not None
    # whose head is this: ours (taken, or our sync) or an author's push mid-take
    heads = cur.setdefault("heads", [])
    if head not in heads:
        ours = (not heads or (intent.get("action") == "update_branch"
                              and qs.contains(ctx, intent["base"], head)))
        if heads and not ours:
            _set_pr(ctx, number, review_state="none", reviewer_session_id=None,
                    verified_sha=None)
            ctx.did(f"PR #{number}: head changed by its author, review reset")
        heads.append(head)
        if intent.get("action") == "update_branch":
            cur["intent"] = None
        _save_current(ctx, cur)
        row = _pr_row(ctx, number)
        assert row is not None
    # 1. sync onto the integration head
    if not qs.contains(ctx, base_sha, head):
        if not _sync(ctx, task, cur, number, base_sha):
            return
        view = ghcmd.view(ctx.repo, number)
        head = view["headRefOid"]
        if not qs.contains(ctx, base_sha, head):
            ctx.wait(tid, "update-branch in progress")
            return
        cur["heads"].append(head)
        cur["intent"] = None
        _save_current(ctx, cur)
        ctx.did(f"PR #{number} synced to {qs.short(base_sha)}")
    # 2. CI on this exact head
    if not _ci(ctx, task, number, view, row):
        return
    # 3. the review verdict
    if not _review(ctx, task, number, head):
        return
    # 4. merge
    _merge(ctx, task, cur, number, head)


def _sync(ctx: Ctx, task: sqlite3.Row, cur: dict[str, Any], number: int, base_sha: str) -> bool:
    """`gh pr update-branch`; False if this tick should stop here"""
    intent = cur.get("intent") or {}
    if (intent.get("action") == "update_branch" and intent.get("base") == base_sha
            and ctx.now - float(intent.get("at", 0)) < UPDATE_GRACE_S):
        ctx.wait(task["task_id"], "update-branch in progress")
        return False
    head_ref = f"refs/remotes/origin/{_task_branch(ctx, task)}"
    cur["intent"] = {"action": "update_branch", "base": base_sha, "at": ctx.now}
    _save_current(ctx, cur)
    qs.checkpoint("queue.update_branch")
    try:
        ghcmd.run(["pr", "update-branch", str(number)], repo=ctx.repo)
    except ghcmd.GhError as exc:
        files = _conflicts(ctx, base_sha, head_ref)
        if files:
            listed = "\n".join(f"- {f}" for f in files)
            _repair(ctx, task, number, "sync_conflict",
                    f"PR #{number} conflicts with {ctx.branch} at {qs.short(base_sha)} in:\n"
                    f"{listed}\nMerge origin/{ctx.branch} into your branch, resolve, run the "
                    f"tests, push, then `cluster delivered --pr {number}`.")
            return False
        cur["intent"] = None
        _save_current(ctx, cur)
        ctx.wait(task["task_id"], f"update-branch failed: {exc.stderr.strip()[:200]}")
        return False
    qs.checkpoint("queue.update_branch.done")
    qs.fetch(ctx)
    return True


def _conflicts(ctx: Ctx, base_sha: str, head_ref: str) -> list[str]:
    qs.fetch(ctx)
    p = gitcmd.run("merge-tree", "--write-tree", "--name-only", "--no-messages", base_sha,
                   head_ref, cwd=ctx.clone, check=False)
    if p.returncode != 1:
        return []
    return sorted({line for line in p.stdout.splitlines()[1:] if line.strip()})


def _ci_state(ctx: Ctx, number: int, view: dict[str, Any], row: sqlite3.Row,
              ) -> tuple[str, str]:
    """(`green` | `red` | `timeout` | `pending`, detail) of the checks and the test command on
    `view`'s head, recording `verified_sha`, `ci_state`, `test_state` and `ci_deadline`"""
    order = ctx.order()
    head = view["headRefOid"]
    names = json.loads(order["ci_checks"] or "[]")
    test_cmd = order["test_cmd"]
    if row["verified_sha"] != head:
        _set_pr(ctx, number, verified_sha=head, head_sha=head, ci_state="pending",
                test_state="pending" if test_cmd else None,
                ci_deadline=ctx.now + 60.0 * int(order["ci_timeout_min"]))
        row = _pr_row(ctx, number) or row
    status, failing, waiting = ghcmd.required_checks(view.get("statusCheckRollup"), names)
    detail = ""
    if status == "red":
        detail = f"checks failed on {qs.short(head)}: {', '.join(failing)}"
    test_state = row["test_state"]
    if test_cmd and test_state == "pending" and status != "red":
        remaining = float(row["ci_deadline"] or ctx.now) - ctx.now
        qs.claim(ctx.conn, ctx.order_id, _owner(ctx), ctx.now,
                 lease=max(remaining, 0) + qs.CLAIM_LEASE_S)
        test_state, tail = qs.run_tests(ctx, head, test_cmd, max(remaining, 1.0))
        _set_pr(ctx, number, test_state=test_state)
        if test_state != "green":
            detail = f"test command {test_state} on {qs.short(head)}:\n{tail}"
            return ("red" if test_state == "red" else "timeout"), detail
    if status == "red":
        _set_pr(ctx, number, ci_state="red")
        return "red", detail
    if test_state == "red":
        return "red", f"test command red on {qs.short(head)}"
    if status == "pending":
        if ctx.now > float(row["ci_deadline"] or ctx.now):
            _set_pr(ctx, number, ci_state="timeout")
            return "timeout", (f"no green result within {order['ci_timeout_min']} min on "
                               f"{qs.short(head)} for: {', '.join(waiting)}")
        return "pending", f"CI on {qs.short(head)}: waiting for {', '.join(waiting)}"
    _set_pr(ctx, number, ci_state="green")
    return "green", ""


def _owner(ctx: Ctx) -> str:
    held = qs.get(ctx.conn, qs.key(ctx.order_id, "claim")) or {}
    return str(held.get("owner", ""))


def _ci(ctx: Ctx, task: sqlite3.Row, number: int, view: dict[str, Any], row: sqlite3.Row
        ) -> bool:
    state, detail = _ci_state(ctx, number, view, row)
    if state == "pending":
        ctx.wait(task["task_id"], detail)
        return False
    if state in ("red", "timeout"):
        cause = "ci_red" if state == "red" else "ci_timeout"
        _repair(ctx, task, number, cause,
                f"PR #{number}: {detail}\nFix it on your branch, push, then `cluster delivered "
                f"--pr {number}`.")
        return False
    return True


def _review_brief(ctx: Ctx, number: int, head: str) -> str:
    test_cmd = ctx.order()["test_cmd"]
    return (f"Review PR #{number} into {ctx.branch} at {head}."
            + (f" Tests: `{test_cmd}`." if test_cmd else ""))


def _review(ctx: Ctx, task: sqlite3.Row, number: int, head: str) -> bool:
    row = _pr_row(ctx, number)
    assert row is not None
    state = row["review_state"] or "none"
    if state == "assigned" and not qs.session_live(ctx.conn, row["reviewer_session_id"]):
        state = "none"  # the reviewer ended without a verdict, or its spawn never happened
    if state == "none":
        _set_pr(ctx, number, review_state="assigned", reviewer_session_id=None,
                review_notes=None)
        sid = ctx.sessions.spawn_reviewer(ctx.conn, ctx.order_id, number, head,
                                          _review_brief(ctx, number, head))
        if sid:
            _set_pr(ctx, number, reviewer_session_id=sid)
            ctx.did(f"PR #{number}: reviewer {sid}")
        ctx.wait(task["task_id"], "waiting for the review verdict")
        return False
    if state == "assigned":
        ctx.wait(task["task_id"], "waiting for the review verdict")
        return False
    if state == "fail":
        _repair(ctx, task, number, "review_fail",
                f"PR #{number} failed review:\n{row['review_notes'] or '(no notes)'}\nFix it on "
                f"your branch, push, then `cluster delivered --pr {number}`.")
        return False
    return state == "pass"


def _resolve_method(ctx: Ctx, task: sqlite3.Row) -> str:
    if task["kind"] == "main_sync":
        return "fast_forward"
    method = merge_method(ctx.conn, ctx.order_id)
    if method != "auto":
        return method
    allowed = ghcmd.merge_methods(ctx.repo)
    return "squash" if allowed["squash"] else "merge" if allowed["merge"] else "local"


def _merge(ctx: Ctx, task: sqlite3.Row, cur: dict[str, Any], number: int, verified: str
           ) -> None:
    tid = task["task_id"]
    view = ghcmd.view(ctx.repo, number)
    if view.get("state") == "MERGED":
        _merged_on_github(ctx, task, cur, view)
        return
    problems = _belongs(ctx, task, view, _pr_row(ctx, number))
    if problems:
        _repair(ctx, task, number, "bad_pr", f"PR #{number} refused: " + "; ".join(problems))
        return
    if view.get("headRefOid") != verified:
        ctx.wait(tid, "head moved after CI: re-verifying")
        ctx.did(f"PR #{number}: head moved, merge withheld")
        return
    base_sha = qs.rev(ctx, qs.cluster_ref(ctx))
    assert base_sha is not None
    if not qs.contains(ctx, base_sha, verified):
        ctx.wait(tid, "integration branch moved: re-syncing")
        return
    method = _resolve_method(ctx, task)
    cur["intent"] = {"action": "merge", "method": method, "sha": verified, "base": base_sha,
                     "at": ctx.now}
    _save_current(ctx, cur)
    qs.checkpoint("queue.merge")
    merge_sha: str | None = None
    if method in ("squash", "merge"):
        try:
            ghcmd.merge_pr(ctx.repo, number, method=method, match_head=verified,
                           base=ctx.branch, default_branch=ctx.default_branch)
        except ghcmd.GhError as exc:
            cur["intent"] = None
            _save_current(ctx, cur)
            if HEAD_MOVED.lower() in exc.stderr.lower():
                ctx.wait(tid, "head moved at merge time: re-verifying")
                ctx.did(f"PR #{number}: match-head refused the merge")
            else:
                ctx.wait(tid, f"merge refused: {exc.stderr.strip()[:200]}")
            return
    elif method == "local":
        wt = qs.aux_worktree(ctx, "_sync", base_sha)
        gitcmd.run("merge", "--no-ff", "--no-edit", "-m",
                   f"Merge pull request #{number} from {_task_branch(ctx, task)}", verified,
                   cwd=wt, config=qs.IDENT)
        merge_sha = gitcmd.out("rev-parse", "HEAD", cwd=wt)
        cur["intent"]["merge_sha"] = merge_sha
        _save_current(ctx, cur)
        prepush.supervisor_push(wt, "-q", "origin", f"{merge_sha}:refs/heads/{ctx.branch}",
                                home=ctx.home)
    elif method == "fast_forward":
        prepush.supervisor_push(ctx.clone, "-q", "origin", f"{verified}:refs/heads/{ctx.branch}",
                                home=ctx.home)
        merge_sha = verified
    else:
        raise VerbError("bad_args", detail=f"merge method {method!r}")
    qs.checkpoint("queue.merged")
    qs.fetch(ctx)
    after = ghcmd.view(ctx.repo, number)  # a pushed head marks the PR merged on GitHub too
    if method in ("squash", "merge"):
        if after.get("state") != "MERGED":
            ctx.wait(tid, "merged but GitHub does not say so yet")
            return
        _merged_on_github(ctx, task, cur, after)
        return
    if not qs.contains(ctx, verified, qs.cluster_ref(ctx)):
        ctx.wait(tid, "pushed but the integration branch does not contain it yet")
        return
    _land(ctx, task, cur, verified, method, merge_sha)


def _merged_on_github(ctx: Ctx, task: sqlite3.Row, cur: dict[str, Any],
                      view: dict[str, Any]) -> None:
    """GitHub says merged (our merge, perhaps before a crash): verify it reached the
    integration branch, then record it"""
    qs.fetch(ctx)
    tip = qs.cluster_ref(ctx)
    oid = (view.get("mergeCommit") or {}).get("oid")
    head = view.get("headRefOid") or ""
    intent = cur.get("intent") or {}
    method = intent.get("method") or ("fast_forward" if task["kind"] == "main_sync" else
                                      "local" if head and qs.contains(ctx, head, tip) else
                                      "squash")
    merge_sha = intent.get("merge_sha") or oid
    if not merge_sha or not qs.contains(ctx, merge_sha, tip):
        ctx.wait(task["task_id"], "merged on GitHub; waiting to see it on the integration branch")
        return
    _land(ctx, task, cur, head, method, merge_sha)


def _land(ctx: Ctx, task: sqlite3.Row, cur: dict[str, Any], head: str, method: str,
          merge_sha: str | None) -> None:
    tid, number = task["task_id"], int(cur["pr"])
    merge_sha = merge_sha or head
    with db.write(ctx.conn):
        row = _pr_row(ctx, number)
        if row is not None and row["state"] == "open":
            machines.move_pr(ctx.conn, ctx.order_id, number, "open", "merged",
                             sets={"merge_sha": merge_sha}, now=ctx.now)
        elif row is None:
            ctx.conn.execute(
                "INSERT INTO prs (order_id, number, task_id, base, head_sha, state, merge_sha,"
                " created_at, updated_at) VALUES (?, ?, ?, ?, ?, 'merged', ?, ?, ?)",
                (ctx.order_id, number, tid, ctx.branch, head, merge_sha, ctx.now, ctx.now))
        machines.move_task(ctx.conn, tid, "in_queue", "integrated", reason="merged",
                           now=ctx.now)
        events.append_for_order(ctx.conn, "integrated", ctx.order_id, ts=ctx.now, task_id=tid,
                                pr=number, merge_sha=merge_sha, method=method)
        qs.tell(ctx.conn, ctx.order_id,
                f"task {tid} integrated: PR #{number} merged into {ctx.branch} at "
                f"{qs.short(merge_sha)} ({method}).", ctx.now)
        qs.put(ctx.conn, qs.key(ctx.order_id, "current"), None)
    ctx.did(f"integrated {tid} PR #{number} ({method})")
    qs.checkpoint("queue.recorded")
    _tidy(ctx)
    if task["kind"] == "main_sync":
        mainsync.record_synced(ctx)
    clones.refresh_lead_checkout(ctx.clone, ctx.cluster_id, ctx.home)


# -- repair -----------------------------------------------------------------------------------


def _repair(ctx: Ctx, task: sqlite3.Row, number: int | None, cause: str, brief: str) -> None:
    """In queue -> `repair`: the worker if alive (mailbox), else an integrator; the queue moves
    on to the next ready PR"""
    tid = task["task_id"]
    live = qs.live_session(ctx.conn, tid)
    with db.write(ctx.conn):
        try:
            machines.move_task(ctx.conn, tid, "in_queue", "repair", reason=cause, now=ctx.now)
        except StateChanged:
            qs.put(ctx.conn, qs.key(ctx.order_id, "current"), None)
            return
        if number is not None and _pr_row(ctx, number) is not None:
            ctx.conn.execute(
                "UPDATE prs SET verified_sha = NULL, ci_state = NULL, test_state = NULL,"
                " ci_deadline = NULL, review_state = 'none', reviewer_session_id = NULL,"
                " updated_at = ? WHERE order_id = ? AND number = ?",
                (ctx.now, ctx.order_id, number))
        qs.put(ctx.conn, qs.key(ctx.order_id, "current"), None)
        qs.put(ctx.conn, qs.key(tid, "repair"), {"cause": cause, "pr": number, "brief": brief})
        lead_note = f"task {tid} PR #{number} needs repair ({cause})"
        if cause == "bad_pr":
            lead_note += f": {brief}"
        if live is not None:
            qs.tell(ctx.conn, ctx.order_id, brief, ctx.now, to=live["session_id"])
            events.append_for_order(ctx.conn, "needs_repair", ctx.order_id, ts=ctx.now,
                                    task_id=tid, pr=number, cause=cause,
                                    repairer_session_id=live["session_id"])
            lead_note += f"; its worker {live['session_id']} has it."
        else:
            lead_note += "; its worker is gone, an integrator takes it."
        qs.tell(ctx.conn, ctx.order_id, lead_note, ctx.now)
    ctx.did(f"repair {tid} ({cause})")
    if live is None:
        _spawn_repairer(ctx, tid)


def _spawn_repairer(ctx: Ctx, task_id: str) -> None:
    task = _task(ctx, task_id)
    if task is None:
        return
    saved = qs.get(ctx.conn, qs.key(task_id, "repair")) or {}
    cause = saved.get("cause") or task["reason"] or "ci_red"
    brief = saved.get("brief") or f"Repair PR #{task['pr']} ({cause})."
    sid = ctx.sessions.spawn_integrator(ctx.conn, ctx.order_id, task_id, _task_branch(ctx, task),
                                        brief)
    if sid is None:
        ctx.wait(task_id, "waiting for a repairer to be spawned")
        return
    with db.write(ctx.conn):
        events.append_for_order(ctx.conn, "needs_repair", ctx.order_id, ts=ctx.now,
                                task_id=task_id, pr=saved.get("pr", task["pr"]), cause=cause,
                                repairer_session_id=sid)
    ctx.did(f"integrator {sid} repairs {task_id}")


def _tidy(ctx: Ctx) -> None:
    """Finish what a crash may have left: remote branches of integrated tasks, their live
    sessions, repairs without a repairer, main syncs without an integrator"""
    conn = ctx.conn
    tasks = conn.execute("SELECT * FROM tasks WHERE order_id = ?", (ctx.order_id,)).fetchall()
    integrated = [t for t in tasks if t["state"] == "integrated"]
    if integrated:
        listed = gitcmd.out("ls-remote", "--heads", "origin", f"refs/heads/work/{ctx.cluster_id}/*",
                            cwd=ctx.clone)
        remote = {line.split("\t", 1)[1].removeprefix("refs/heads/")
                  for line in listed.splitlines() if "\t" in line}
        for t in integrated:
            branch = _task_branch(ctx, t)
            if branch in remote:
                qs.checkpoint("queue.delete_branch")
                prepush.supervisor_push(ctx.clone, "-q", "origin", "--delete",
                                        f"refs/heads/{branch}", home=ctx.home)
                ctx.did(f"deleted {branch}")
            if qs.live_session(conn, t["task_id"]) is not None:
                ctx.sessions.end_task(conn, ctx.order_id, t["task_id"])
    for t in tasks:
        if t["state"] == "repair" and qs.live_session(conn, t["task_id"]) is None:
            _spawn_repairer(ctx, t["task_id"])
        elif (t["state"] == "pending" and t["kind"] == "main_sync"
              and qs.live_session(conn, t["task_id"]) is None):
            mainsync.spawn_main_sync(ctx, t["task_id"])


# -- the PR to the default branch --------------------------------------------------------------


def _summary(ctx: Ctx) -> str:
    """The lead's `complete --summary` (step 10 records it as a `complete` command)"""
    row = ctx.conn.execute(
        "SELECT args FROM commands WHERE order_id = ? AND verb = 'complete' AND state ="
        " 'applied' ORDER BY created_at DESC, rowid DESC LIMIT 1", (ctx.order_id,)).fetchone()
    if row is not None:
        try:
            text = json.loads(row["args"]).get("summary")
        except (ValueError, AttributeError):
            text = None
        if text:
            return str(text)
    return ctx.order()["brief"]


def _main_pr_text(ctx: Ctx) -> tuple[str, str]:
    order = ctx.order()
    body = (f"{_summary(ctx)}\n\n---\nOpened by the cluster for order {ctx.order_id} "
            f"({ctx.branch}). The cluster never merges this PR: you do.")
    return order["title"], body


def _main_pr(ctx: Ctx) -> int | None:
    """The PR from the integration branch to the default branch: recorded, adopted or created"""
    order = ctx.order()
    if order["main_pr"] is not None:
        return int(order["main_pr"])
    found = ghcmd.list_prs(ctx.repo, head=ctx.branch, base=ctx.default_branch)
    if not found:
        title, body = _main_pr_text(ctx)
        qs.store(ctx.conn, qs.key(ctx.order_id, "main_pr_intent"),
                 {"action": "create", "at": ctx.now})
        qs.checkpoint("final.create")
        ghcmd.run(["pr", "create", "--base", ctx.default_branch, "--head", ctx.branch,
                   "--title", title, "--body", body], repo=ctx.repo)
        qs.checkpoint("final.created")
        found = ghcmd.list_prs(ctx.repo, head=ctx.branch, base=ctx.default_branch)
        if not found:
            ctx.wait(ctx.order_id, "PR to the default branch created; not listed yet")
            return None
        ctx.did(f"opened PR #{found[0]['number']} to {ctx.default_branch}")
    number = int(found[0]["number"])
    with db.write(ctx.conn):
        ctx.conn.execute("UPDATE orders SET main_pr = ?, updated_at = ? WHERE order_id = ?",
                         (number, ctx.now, ctx.order_id))
        qs.put(ctx.conn, qs.key(ctx.order_id, "main_pr_intent"), None)
    return number


def _finish_step(ctx: Ctx) -> None:
    conn = ctx.conn
    open_tasks = [r["task_id"] for r in conn.execute(
        "SELECT task_id FROM tasks WHERE order_id = ? AND state NOT IN (?, ?, ?)",
        (ctx.order_id, *qs.TERMINAL_TASK))]
    if open_tasks:
        ctx.wait(ctx.order_id, f"tasks not terminal: {', '.join(open_tasks)}")
        return
    if not graph.order_ready_for_main(conn, ctx.order_id):
        why = graph.wait_reasons(conn, ctx.project).get(ctx.order_id, "predecessors")
        ctx.wait(ctx.order_id, why)
        return
    if ctx.order()["main_pr"] is not None and _main_pr_settled(ctx):
        return
    if mainsync.sync_main(ctx, force=True) not in ("current", "synced"):
        return
    number = _main_pr(ctx)
    if number is None:
        return
    view = ghcmd.view(ctx.repo, number)
    if _main_pr_settled(ctx, view):
        return
    title, body = _main_pr_text(ctx)
    if view.get("title") != title or (view.get("body") or "").strip() != body.strip():
        ghcmd.run(["pr", "edit", str(number), "--title", title, "--body", body], repo=ctx.repo)
        ctx.did(f"PR #{number}: title and body updated")
    row = _ensure_pr_row(ctx, number, None, view, None)
    cluster_sha = qs.rev(ctx, qs.cluster_ref(ctx))
    if view.get("headRefOid") != cluster_sha:
        ctx.wait(ctx.order_id, "the PR to the default branch has not caught up with the branch")
        return
    state, detail = _ci_state(ctx, number, view, row)
    if state == "pending":
        ctx.wait(ctx.order_id, detail)
        return
    if state in ("red", "timeout"):
        cause = "ci_red" if state == "red" else "ci_timeout"
        with db.write(conn):
            machines.move_order(conn, ctx.order_id, "finishing", "running", reason=cause,
                                now=ctx.now)
            conn.execute("UPDATE prs SET verified_sha = NULL, ci_state = NULL, test_state = NULL,"
                         " ci_deadline = NULL WHERE order_id = ? AND number = ?",
                         (ctx.order_id, number))
            qs.tell(conn, ctx.order_id,
                    f"PR #{number} to {ctx.default_branch} is not green ({cause}): {detail}\n"
                    "Fix it with tasks, then `cluster complete` again.", ctx.now)
        ctx.did(f"PR #{number} to {ctx.default_branch}: {cause}, back to running")
        return
    with db.write(conn):
        machines.move_order(conn, ctx.order_id, "finishing", "ready_for_main", reason="green",
                            sets={"main_pr_head": view["headRefOid"]}, now=ctx.now)
        events.append_for_order(conn, "ready_for_main", ctx.order_id, ts=ctx.now, pr=number,
                                url=view.get("url"), head_sha=view["headRefOid"])
        qs.tell(conn, ctx.order_id,
                f"PR #{number} to {ctx.default_branch} is green and waits for the user's merge.",
                ctx.now)
    ctx.did(f"ready_for_main PR #{number}")


def _main_pr_settled(ctx: Ctx, view: dict[str, Any] | None = None) -> bool:
    """The user merged or closed the PR to the default branch: record it; True if so"""
    order = ctx.order()
    number = int(order["main_pr"])
    view = view or ghcmd.view(ctx.repo, number, "number,state,url,mergeCommit,headRefOid")
    state = view.get("state")
    if state not in ("MERGED", "CLOSED"):
        return False
    to = "merged" if state == "MERGED" else "cancelled"
    merge_sha = (view.get("mergeCommit") or {}).get("oid")
    with db.write(ctx.conn):
        row = _pr_row(ctx, number)
        if row is not None and row["state"] == "open":
            machines.move_pr(ctx.conn, ctx.order_id, number, "open",
                             "merged" if to == "merged" else "closed",
                             sets={"merge_sha": merge_sha} if merge_sha else None, now=ctx.now)
        machines.move_order(ctx.conn, ctx.order_id, order["state"], to,
                            reason="user_merged" if to == "merged" else "closed", now=ctx.now)
        if to == "merged":
            events.append_for_order(ctx.conn, "merged", ctx.order_id, ts=ctx.now, pr=number,
                                    merge_sha=merge_sha)
    if to == "merged":
        mainsync.request_project_sync(ctx.conn, ctx.project, except_order=ctx.order_id,
                                      why=f"{ctx.order_id} merged", now=ctx.now)
    ctx.did(f"PR #{number} to {ctx.default_branch} {state.lower()}: order {to}")
    return True


def _ready_step(ctx: Ctx) -> None:
    if _main_pr_settled(ctx):
        return
    main_sha = qs.rev(ctx, qs.default_ref(ctx))
    cluster_sha = qs.rev(ctx, qs.cluster_ref(ctx))
    if main_sha and cluster_sha and not qs.contains(ctx, main_sha, cluster_sha):
        with db.write(ctx.conn):
            machines.move_order(ctx.conn, ctx.order_id, "ready_for_main", "finishing",
                                reason="resync", now=ctx.now)
        ctx.did(f"{ctx.default_branch} moved: re-sync and re-verify")
