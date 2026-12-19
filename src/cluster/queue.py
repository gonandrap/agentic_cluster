# cluster hook protocol 1
"""The merge queue, the default-branch sync and the PR to the default branch (design 3.10)

`tick(conn, order_id, sessions=...)` is one step of one order's queue, for the supervisor's
2-second loop. It is safe to call repeatedly and concurrently: a lease in `meta` (single flight
per order) lets one caller act, the others return `busy`. Every external action is preceded
by a committed intent and followed by verification against GitHub and git; every tick starts by
re-reading both, so a crash at any point is finished by the next tick and never doubled. A
failed `gh` or `git` call is recorded (`queue_error`, the lead told once), never raised.

Internal PRs (task branch -> `cluster/<id>`) merge without the client:

- **Take**: the first ready PR (`graph.merge_order`: `in_queue`, every edge target
  integrated), one at a time per cluster; blocked PRs are skipped, not waited on, and so are
  PRs paused on `ci_timeout` until their CI shows new activity.
- **Belongs**, checked before anything else, a merged PR included: base exactly
  `cluster/<id>` (never the default branch), head the task's own branch, the PR recorded for
  that task only; else `needs_repair` `bad_pr`, never merged or recorded as landed.
- **Sync**: only the PR being taken is brought up to the integration head (`gh pr
  update-branch`); the others go stale and are synced when taken. Conflict: `sync_conflict`
  with the file list.
- **CI** on the exact head SHA: every `ci_check` green (or skipped/neutral) in that head's
  status rollup, and, only if the order opted in, `test_cmd` green in `wt/_verify` (detached,
  credentials stripped, polled by later ticks). A check not reported is not green. Past
  `ci_timeout`: the PR is paused (`ci_timeout`, the lead told once, the text saying how long
  the run really went and what still ran), not sent to repair. A required check not reported
  while any other check of the head is queued or in progress is CI running, not missing (an
  aggregate `needs:` job appears only once its jobs finish): the wait names the jobs still
  running and how long the run has gone. A required check with no run at all
  `ci_absent_minutes` after the head was first seen with no check of any kind, or after every
  other check of the head finished, is told apart: `ci_not_reported`, the elapsed time in its
  text, the lead told once, the client asked once per PR, head and check. Only the exact
  answer `skip-check` skips (anything else is `wait`), and only that check on that PR at that
  head while it has no run: a run that appears is honoured (red blocks), a new head is asked
  again, and a skip that would leave no required check green on the head is refused. A head
  whose commit message carries a CI-skip marker (`[skip ci]` ...) is red at once, never a
  question.
- **Review**: a fresh reviewer per take, its verdict read from `prs.review_state` and bound to
  the head it was given (`queue/<id>/review/<pr>`). A later head keeps the verdict only if it
  is that head plus the queue's own syncs: merge commits whose first parent is the reviewed
  line, whose second parent is on the integration branch, and whose tree is what a clean merge
  of the two makes. Anything else, or the PR leaving `current`, resets the review.
- **Merge**: re-read; base and head must still be what was verified; `gh pr merge
  --match-head-commit`; a `main_sync` task by fast-forward push.
- **After**: task `integrated`, its integrator ended and its worker left resting (stopped,
  resumable, its worktree kept) for a lead's reopen until the order ends (`reopen`), lead
  told, lead checkout refreshed; the remote task branch deleted only when its tip is on the
  integration branch or is the head of that task's merged PR.
- **Repair**: the worker if alive (mailbox), else an integrator on the PR's own head branch;
  the queue moves on.
- **Cancelled tasks**: their PRs are never taken, and are closed (`ghcmd.close_pr`).

Merge method per order (`set_merge_method`): `auto` (default) asks GitHub what the repository
allows (`gh repo view`): squash if allowed (one commit per task, design 3.10), else a merge
commit, else `local`: the supervisor merges in `wt/_sync` (`--no-ff`) and pushes the
integration branch by fast-forward through its pre-push hook; GitHub then marks the PR merged.

The PR to the default branch (`finishing`): every task terminal and the graph's predecessors
merged; the default branch merged in (`mainsync`); the PR created once (or adopted, its title
and body updated) from the lead's summary; its CI on the exact head: green -> `ready_for_main`,
red -> `running` with the lead told, timeout -> waits, the lead told once. Back in `running`
(`ci_red`) its required checks are still read, once per `red_watch_s`: all green on the PR's
head, which is the integration head, the lead is told once per head to cancel the tasks that
need no change and complete again; nothing moves by code. In `ready_for_main` the queue
watches it: the user's merge -> `merged` (and every other open cluster of the project syncs),
closed -> `cancelled`, the default branch moved -> `finishing` (re-sync, re-verify) at most
once per `resync_interval` unless the PR now conflicts. GitHub is asked about the PR only when
`_final_due` says so (the default branch moved, then a burst at 5, 15, 30 and 60 s while the
PR still reads open; the state was entered; a restart; a client command; or the interval: 60 s
for the first hour in `ready_for_main`, 300 s after, 30 s while CI is pending or timed out in
`finishing`); every read is counted in `ghreads`. The cluster never merges
it, never pushes to or edits the default branch, never edits a PR's base, never closes it
(`ghcmd`).
"""

import json
import math
import sqlite3
import uuid
from typing import Any

from . import (
    db,
    events,
    ghcmd,
    ghreads,
    gitcmd,
    graph,
    interrupt,
    layout,
    machines,
    mainsync,
    orderwait,
    prepush,
    questions,
    redrive,
    reopen,
)
from . import queuestate as qs
from .errors import StateChanged, VerbError
from .orders import base_sha_of, experiment_id_of, order_row
from .queuestate import Ctx, Sessions, TickResult

METHODS = ("auto", "squash", "merge", "local")
QUEUE_STATES = ("running", "finishing")
UPDATE_GRACE_S = 120.0
HEAD_MOVED = "Head branch was modified"
RESYNC_INTERVAL_S = 600.0
#: Seconds between two reads of a red final PR's checks while its order is back in `running`
RED_WATCH_S = 60.0
#: How often a PR paused on `ci_timeout` is re-read for new CI activity
PAUSE_RECHECK_S = 60.0
#: Seconds between two reads of the PR to the default branch while the order waits in
#: `ready_for_main` with nothing changing: `READY_POLL_S` during its first `READY_SLOW_AFTER_S`
#: in that state, `READY_POLL_SLOW_S` after (`_final_due`)
READY_POLL_S, READY_POLL_SLOW_S, READY_SLOW_AFTER_S = 60.0, 300.0, 3600.0
#: Seconds between two reads of the PR to the default branch while its CI is pending in
#: `finishing`
FINISH_POLL_S = 30.0
#: This process's run: a throttle record written by another supervisor process (before a
#: restart) is never trusted to mean "nothing changed"
RUN = uuid.uuid4().hex
#: The fields `ready_for_main` reads: enough to see a merge or a close
SETTLE_FIELDS = "number,state,url,mergeCommit,headRefOid"
#: In `ready_for_main`, a read whose PR was still open after a default-branch move is followed
#: by a burst at these seconds after the move (GitHub may report a merge late); a new move
#: restarts it. Reads asked for by moves and bursts are at least `MOVE_GAP_S` apart and at most
#: `BURST_BUDGET` per order in any rolling `BURST_WINDOW_S`; with the budget spent a move or a
#: burst step reads nothing (counted as `skipped` in `ghreads`) and the order falls back to
#: the interval. Worst case per order IN `ready_for_main`: BURST_BUDGET (60) + the interval's
#: (60 in the first hour, 12 after) = 120 reads an hour, however often the default branch
#: moves, plus one read per client `feedback` or `sync` command (outside the cap). The cap
#: does not apply in `finishing`: there a move reads with no budget check and the re-sync push
#: adds a `head-moved` read, so reads are the 30 s cadence plus one or two per move, uncapped
MOVE_GAP_S = 5.0
BURST_S = (5.0, 15.0, 30.0, 60.0)
BURST_BUDGET = 60
BURST_WINDOW_S = 3600.0
#: A failed read's back-off: the exponent's cap (the wait is capped at the state's interval
#: anyway), the stored failure count's cap, and how long a read fails in a row before one
#: `final_read_failing` event and a `cluster doctor` problem line name the order
BACKOFF_EXP_MAX = 30
FAILS_CAP = 1_000_000
READ_FAIL_REPORT_S = 3600.0
#: GitHub's limits on a pull request's title and body, in characters
TITLE_MAX, BODY_MAX = 256, 65536
#: How many queue-made sync merges a reviewed head may carry
MAX_SYNC_CHAIN = 50
#: Minutes a required check may have no run at all on a head before it is reported
DEFAULT_CI_ABSENT_MIN = 5.0

__all__ = ["METHODS", "Sessions", "TickResult", "ci_absent_minutes", "merge_method",
           "set_ci_absent_minutes", "set_local_tests", "set_merge_method", "set_resync_interval",
           "skipped_checks", "tick"]


def set_merge_method(conn: sqlite3.Connection, order_id: str, method: str) -> None:
    """How this order's internal PRs merge: `auto`, `squash`, `merge` or `local`"""
    if method not in METHODS:
        raise VerbError("bad_args", detail=f"merge method must be one of {', '.join(METHODS)}")
    order_row(conn, order_id)
    qs.store(conn, qs.key(order_id, "merge_method"), method)


def merge_method(conn: sqlite3.Connection, order_id: str) -> str:
    return qs.get(conn, qs.key(order_id, "merge_method")) or "auto"


def set_local_tests(conn: sqlite3.Connection, order_id: str, enabled: bool) -> None:
    """Opt the order in (or out) of running its `test_cmd` on the supervisor's machine. Off by
    default: the project's hosted CI (`ci_checks`) is the preferred signal, and the local run is
    credential stripping, not a sandbox (design 3.10)."""
    order_row(conn, order_id)
    qs.store(conn, qs.key(order_id, "local_tests"), True if enabled else None)


def local_tests(conn: sqlite3.Connection, order_id: str) -> bool:
    return bool(qs.get(conn, qs.key(order_id, "local_tests")))


def set_resync_interval(conn: sqlite3.Connection, order_id: str, seconds: float) -> None:
    """The least time between two re-syncs of a `ready_for_main` order whose default branch
    moved (a conflicting PR re-syncs at once)"""
    if seconds < 0:
        raise VerbError("bad_args", detail="the re-sync interval cannot be negative")
    order_row(conn, order_id)
    qs.store(conn, qs.key(order_id, "resync_interval"), float(seconds))


def set_ci_absent_minutes(conn: sqlite3.Connection, order_id: str, minutes: float) -> None:
    """How long a required check may have no run at all on a PR's head before the queue reports
    it (`ci_not_reported`) instead of waiting out `ci_timeout` silently"""
    if minutes <= 0:
        raise VerbError("bad_args", detail="ci_absent_minutes must be positive")
    order_row(conn, order_id)
    qs.store(conn, qs.key(order_id, "ci_absent_minutes"), float(minutes))


def ci_absent_minutes(conn: sqlite3.Connection, order_id: str) -> float:
    value = qs.get(conn, qs.key(order_id, "ci_absent_minutes"))
    return DEFAULT_CI_ABSENT_MIN if value is None else float(value)


#: The two answers a `ci_not_reported` question understands
CI_ANSWERS = ("wait", "skip-check")


def skipped_checks(conn: sqlite3.Connection, order_id: str) -> list[dict[str, Any]]:
    """The client's `skip-check` answers in this order: {pr, sha, check, by, at} each, a skip
    of that one check on that one PR at that one head"""
    return list(qs.get(conn, qs.key(order_id, "skip_checks")) or [])


def _skipped_on(conn: sqlite3.Connection, order_id: str, number: int, head: str) -> set[str]:
    return {str(s["check"]) for s in skipped_checks(conn, order_id)
            if int(s["pr"]) == number and s["sha"] == head}


def ci_answer_note(conn: sqlite3.Connection, question_id: str, text: str) -> str | None:
    """For the client's answer to a `ci_not_reported` question that is neither `wait` nor
    `skip-check`: the note saying it counts as `wait` and which two answers are understood"""
    if text.strip().lower() in CI_ANSWERS:
        return None
    row = conn.execute("SELECT order_id FROM questions WHERE question_id = ?",
                       (question_id,)).fetchone()
    if row is None or row["order_id"] is None:
        return None
    if _absent_record(conn, row["order_id"], question_id) is None:
        return None
    return ("not understood, taken as `wait`: the two answers understood are `wait` and "
            "`skip-check` (exactly)")


def ci_follow_up(conn: sqlite3.Connection, question_id: str, text: str,
                 now: float) -> str | None:
    """Inside the caller's write: the client's later answer to a `ci_not_reported` question
    it already answered (`wait`, then `skip-check`) becomes that question's answer and the
    queue handles it again exactly as a first answer (`_ci_answers`: the narrow skip rules,
    its event, a refusal asked again). None when the question is not one of these"""
    row = conn.execute("SELECT order_id FROM questions WHERE question_id = ?",
                       (question_id,)).fetchone()
    if row is None:
        return None
    prefix = qs.key(row["order_id"], "ci_absent/")
    for (k,) in conn.execute("SELECT key FROM meta WHERE substr(key, 1, ?) = ?",
                             (len(prefix), prefix)).fetchall():
        rec = qs.get(conn, k)
        if not rec or rec.get("question_id") != question_id:
            continue
        before = rec.get("answer")
        conn.execute("UPDATE questions SET answer = ?, answered_at = ? WHERE question_id = ?",
                     (text, now, question_id))
        qs.put(conn, k, {key: v for key, v in rec.items() if key != "answer"}
               | {"handled": False})
        said = text.strip().lower()
        what = ("`skip-check` goes to the queue now: it skips that check on that PR at that "
                "head only if another required check passed there (else it is refused and "
                "you are asked again)" if said == "skip-check" else
                "`wait`: the queue keeps waiting" if said == "wait" else
                "not understood, taken as `wait`: the two answers understood are `wait` and "
                "`skip-check` (exactly)")
        return (f"replaces the earlier answer ({before or 'not yet handled'}) for check "
                f"{rec['check']!r} on PR #{rec['pr']}: {what}")
    return None


def _absent_record(conn: sqlite3.Connection, order_id: str, question_id: str
                   ) -> dict[str, Any] | None:
    prefix = qs.key(order_id, "ci_absent/")
    for (k,) in conn.execute("SELECT key FROM meta WHERE substr(key, 1, ?) = ?",
                             (len(prefix), prefix)).fetchall():
        rec = qs.get(conn, k)
        if rec and rec.get("question_id") == question_id:
            return dict(rec)
    return None


def _ci_skip_marker(ctx: Ctx, sha: str) -> str | None:
    """The CI-skip marker in `sha`'s commit message, if any (GitHub then runs no workflow)"""
    p = qs.git("log", "-1", "--format=%B", sha, cwd=ctx.clone, check=False)
    if p.returncode != 0:
        return None
    found = ghcmd.CI_SKIP.search(p.stdout)
    return found.group(0) if found else None


def check_poll(name: str, value: Any) -> float:
    """A read interval in seconds: a finite number above 0, else `bad_args`. Never clamped to
    0, so no setting turns a throttled read into one per tick"""
    if (isinstance(value, bool) or not isinstance(value, int | float)
            or not math.isfinite(value) or value <= 0):
        raise VerbError("bad_args", detail=f"{name} must be a positive number of seconds, "
                        f"not {value!r}")
    return float(value)


def tick(conn: sqlite3.Connection, order_id: str, *, sessions: Sessions,
         home: Any = None, now: float | None = None, owner: str | None = None,
         live_clock: bool | None = None, red_watch_s: float = RED_WATCH_S,
         reviewer_idle_s: float = redrive.REVIEWER_IDLE_S,
         review_redrives: int = redrive.REDRIVES, ready_poll_s: float = READY_POLL_S,
         ready_poll_slow_s: float = READY_POLL_SLOW_S,
         ready_slow_after_s: float = READY_SLOW_AFTER_S,
         finish_poll_s: float = FINISH_POLL_S,
         busy_sessions: frozenset[str] = frozenset()) -> TickResult:
    """One step of the order's queue, sync and PR to the default branch. `live_clock`: `now`
    is the wall clock's (default: when no `now` is given), so a merge is stamped when it
    lands; False keeps a caller's fixed time. `red_watch_s`: the least time between two reads
    of a red final PR's checks while the order is back in `running` (`_red_watch`).
    `reviewer_idle_s`, `review_redrives`: when an assigned reviewer that will not act is
    re-driven, and how often per PR head (`redrive`). `ready_poll_s`, `ready_poll_slow_s`,
    `ready_slow_after_s`, `finish_poll_s`: the read intervals of the PR to the default branch
    (`_final_due`), each positive (`check_poll`). `busy_sessions`: the Claude session ids the
    roster reports `busy` (an idle reviewer among them is not re-driven)"""
    polls = {n: check_poll(n, v) for n, v in (
        ("ready_poll_s", ready_poll_s), ("ready_poll_slow_s", ready_poll_slow_s),
        ("ready_slow_after_s", ready_slow_after_s), ("finish_poll_s", finish_poll_s))}
    live = now is None if live_clock is None else live_clock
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
        interval = qs.get(conn, qs.key(order_id, "resync_interval"))
        ctx = Ctx(conn=conn, order_id=order_id, cluster_id=order["cluster_id"],
                  project=order["project"], repo=order["repo"],
                  default_branch=order["default_branch"],
                  branch=layout.cluster_branch(order["cluster_id"], order["default_branch"]),
                  clone=clone, sessions=sessions, home=home, now=ts, owner=owner,
                  result=result, live_clock=live,
                  resync_interval_s=RESYNC_INTERVAL_S if interval is None else float(interval),
                  red_watch_s=red_watch_s, reviewer_idle_s=reviewer_idle_s,
                  review_redrives=review_redrives, busy_sessions=frozenset(busy_sessions),
                  **polls)
        try:
            _run(ctx)
            qs.clear_error(ctx)
        except qs.LeaseLost:
            result.busy = True
        except (ghcmd.GhError, gitcmd.GitError) as exc:
            result.error = str(exc)
            if exc.interrupted and interrupt.stopping():
                # killed while the supervisor stops: not a failure, the next run retries it
                result.error = f"interrupted: {exc}"
            else:
                qs.record_error(ctx, "gh" if isinstance(exc, ghcmd.GhError) else "git",
                                str(exc))
        except VerbError as exc:  # a backstop: a refusal is recorded and told, never raised
            if isinstance(exc, (db.Busy, StateChanged)):
                raise  # a race: the caller's retry handles it, as before
            result.error = f"{exc.error}: {exc.fields}"
            qs.record_error(ctx, "verb", result.error)
        result.state = ctx.order()["state"]
        return result
    finally:
        qs.release(conn, order_id, owner)


def _run(ctx: Ctx) -> None:
    """The order's queue steps in order; while the process stops (`interrupt.stopping`) the
    step in flight finishes and no later one starts (each is crash-safe: the next run picks
    up where this one stopped)"""
    state = ctx.order()["state"]
    prepush.ensure_guard(ctx.clone, ctx.home)
    qs.fetch(ctx)
    _tidy(ctx)
    _close_cancelled(ctx)
    _ci_answers(ctx)
    if interrupt.stopping():
        return
    if state == "running":
        mainsync.sync_main(ctx, force=False)
    if interrupt.stopping():
        return
    if state in QUEUE_STATES:
        _queue_step(ctx)
    if interrupt.stopping():
        return
    state = ctx.order()["state"]
    if state == "running":
        _red_watch(ctx)
    elif state == "finishing":
        _finish_step(ctx)
    elif state == "ready_for_main":
        _ready_step(ctx)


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


def _reset_review(ctx: Ctx, number: int) -> None:
    """Forget the review of `number`: the next take assigns a fresh reviewer"""
    with db.write(ctx.conn):
        ctx.conn.execute("UPDATE prs SET review_state = 'none', reviewer_session_id = NULL,"
                         " updated_at = ? WHERE order_id = ? AND number = ? AND state = 'open'"
                         " AND review_state IS NOT NULL AND review_state != 'none'",
                         (ctx.now, ctx.order_id, number))
        qs.put(ctx.conn, qs.key(ctx.order_id, f"review/{number}"), None)
        redrive.forget(ctx.conn, ctx.order_id, number)


def _drop_current(ctx: Ctx, cur: dict[str, Any]) -> None:
    """The taken PR leaves `current`: its review is reset and its test run stopped"""
    number = int(cur["pr"])
    _reset_review(ctx, number)
    run = qs.get(ctx.conn, qs.key(ctx.order_id, "tests"))
    if run and run.get("pr") == number:
        qs.kill_tests(ctx)
    _save_current(ctx, None)


def _queue_step(ctx: Ctx) -> None:
    conn = ctx.conn
    cur = qs.get(conn, qs.key(ctx.order_id, "current"))
    if cur:
        task = _task(ctx, cur["task_id"])
        if task is None or task["state"] != "in_queue" or task["pr"] != cur["pr"]:
            _drop_current(ctx, cur)
            cur = None
        elif graph.task_blockers(conn, task["task_id"]) and not cur.get("intent"):
            ctx.did(f"{task['task_id']} blocked again: skipped")
            _drop_current(ctx, cur)
            cur = None
    for tid, why in graph.wait_reasons(conn, ctx.project).items():
        t = _task(ctx, tid)
        if t is not None and t["order_id"] == ctx.order_id and t["state"] == "in_queue":
            ctx.wait(tid, why)
    if not cur:
        task = _pick(ctx)
        if task is None:
            return
        cur = {"task_id": task["task_id"], "pr": task["pr"], "intent": None}
        _save_current(ctx, cur)
        ctx.did(f"take {task['task_id']} PR #{task['pr']}")
    task = _task(ctx, cur["task_id"])
    assert task is not None
    qs.renew(ctx)
    _take(ctx, task, cur)


def _pick(ctx: Ctx) -> sqlite3.Row | None:
    """The first ready task whose PR is not paused on `ci_timeout`"""
    for tid in graph.merge_order(ctx.conn, ctx.order_id):
        task = _task(ctx, tid)
        assert task is not None
        if task["pr"] is None:
            _repair(ctx, task, None, "bad_pr", "delivered without a PR number")
            return None
        if _paused(ctx, task):
            continue
        return task
    return None


# -- CI timeout pause ---------------------------------------------------------------------------


def _rollup_sig(view: dict[str, Any]) -> str:
    items = sorted((str(i.get("name") or i.get("context") or ""), str(i.get("status") or ""),
                    str(i.get("conclusion") or i.get("state") or ""))
                   for i in view.get("statusCheckRollup") or [])
    return json.dumps(items)


def _pause_ci(ctx: Ctx, task: sqlite3.Row, cur: dict[str, Any], view: dict[str, Any],
              detail: str) -> None:
    number = int(cur["pr"])
    qs.store(ctx.conn, qs.key(ctx.order_id, f"ci_timeout/{number}"),
             {"sha": view.get("headRefOid"), "sig": _rollup_sig(view), "checked": ctx.now})
    _drop_current(ctx, cur)
    qs.tell_once(ctx, f"ci_timeout/{number}",
                 f"task {task['task_id']} PR #{number}: CI timed out ({detail}). The PR is "
                 "paused, not sent to repair; it is retried when its CI shows new activity "
                 "(a new check result or a new push).")
    ctx.did(f"PR #{number} paused: ci_timeout")


def _paused(ctx: Ctx, task: sqlite3.Row) -> bool:
    """True while `task`'s PR is paused on `ci_timeout` with no new CI activity"""
    number = int(task["pr"])
    k = qs.key(ctx.order_id, f"ci_timeout/{number}")
    pause = qs.get(ctx.conn, k)
    if not pause:
        return False
    why = f"CI timed out on {qs.short(pause.get('sha'))}; waiting for new CI activity"
    if ctx.now - float(pause.get("checked", 0)) < PAUSE_RECHECK_S:
        ctx.wait(task["task_id"], why)
        return True
    try:
        view = ghcmd.view(ctx.repo, number)
    except Exception:
        ghreads.note(ctx.conn, "ci_timeout", "interval", False, ctx.now)
        raise
    ghreads.note(ctx.conn, "ci_timeout", "interval", True, ctx.now)
    if view.get("headRefOid") == pause.get("sha") and _rollup_sig(view) == pause.get("sig"):
        qs.store(ctx.conn, k, {**pause, "checked": ctx.now})
        ctx.wait(task["task_id"], why)
        return True
    with db.write(ctx.conn):
        qs.put(ctx.conn, k, None)
        qs.put(ctx.conn, qs.key(ctx.order_id, f"told/ci_timeout/{number}"), None)
        ctx.conn.execute("UPDATE prs SET verified_sha = NULL, ci_state = NULL, test_state = NULL,"
                         " ci_deadline = NULL, updated_at = ? WHERE order_id = ? AND number = ?",
                         (ctx.now, ctx.order_id, number))
    ctx.did(f"PR #{number}: new CI activity, unpaused")
    return False


# -- one take -----------------------------------------------------------------------------------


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
    if not ghcmd.same_repo(ctx.repo, view):
        problems.append(f"its head is not a branch of {ctx.repo}")
    if row is not None and row["task_id"] not in (None, task["task_id"]):
        problems.append(f"it is recorded for task {row['task_id']}")
    other = ctx.conn.execute("SELECT task_id FROM tasks WHERE order_id = ? AND pr = ? AND"
                             " task_id != ? AND state != 'cancelled'",
                             (ctx.order_id, task["pr"], task["task_id"])).fetchone()
    if other is not None:
        problems.append(f"task {other['task_id']} delivered the same PR")
    return problems


def _refuse(ctx: Ctx, task: sqlite3.Row, number: int, problems: list[str]) -> None:
    _repair(ctx, task, number, "bad_pr", f"PR #{number} refused: " + "; ".join(problems))


def _queue_synced(ctx: Ctx, reviewed: str, head: str) -> bool:
    """`head` is `reviewed` plus only the queue's own syncs: each step back a merge commit whose
    second parent is on the integration branch and whose tree is a clean merge of its parents"""
    sha = head
    try:
        for _ in range(MAX_SYNC_CHAIN):
            if sha == reviewed:
                return True
            ps = qs.parents(ctx, sha)
            if len(ps) != 2 or not qs.contains(ctx, ps[1], qs.cluster_ref(ctx)):
                return False
            if qs.clean_merge_tree(ctx, ps[0], ps[1]) != qs.tree(ctx, sha):
                return False
            sha = ps[0]
    except gitcmd.GitError as exc:
        if exc.interrupted:
            raise  # git did not answer: nothing is decided about the review
        return False
    return False


def _check_review_head(ctx: Ctx, number: int, head: str) -> None:
    """Reset a verdict (or an assignment) that was not given for `head`'s content"""
    row = _pr_row(ctx, number)
    if row is None or (row["review_state"] or "none") == "none":
        return
    reviewed = (qs.get(ctx.conn, qs.key(ctx.order_id, f"review/{number}")) or {}).get("sha")
    if reviewed and _queue_synced(ctx, reviewed, head):
        return
    _reset_review(ctx, number)
    ctx.did(f"PR #{number}: head {qs.short(head)} is not the reviewed "
            f"{qs.short(reviewed) or '(unknown)'} plus the queue's own sync: review reset")


def _take(ctx: Ctx, task: sqlite3.Row, cur: dict[str, Any]) -> None:
    tid, number = task["task_id"], int(cur["pr"])
    trigger = _take_due(ctx, task, cur, number)
    if trigger is None:  # the review is pending and nothing it depends on changed
        _review_wait(ctx, task, number)
        return
    view = _take_view(ctx, number, trigger)
    problems = _belongs(ctx, task, view, _pr_row(ctx, number))
    if problems:  # before anything else: a merged PR of another branch is not this task's
        _refuse(ctx, task, number, problems)
        return
    if view.get("state") == "MERGED":
        _merged_on_github(ctx, task, cur, view)
        return
    intent = cur.get("intent") or {}
    if intent.get("action") == "merge" and intent.get("method") in ("local", "fast_forward"):
        if qs.contains(ctx, intent["sha"], qs.cluster_ref(ctx)):
            _land(ctx, task, cur, intent["sha"], intent["method"], intent.get("merge_sha"))
            return
    if view.get("state") == "CLOSED":
        _refuse(ctx, task, number, ["it was closed"])
        return
    row = _ensure_pr_row(ctx, number, tid, view, task["delivered_at"])
    head = view["headRefOid"]
    _check_review_head(ctx, number, head)
    if intent.get("action") == "update_branch" and qs.contains(ctx, intent["base"], head):
        cur["intent"] = None
        _save_current(ctx, cur)
    base_sha = qs.rev(ctx, qs.cluster_ref(ctx))
    assert base_sha is not None
    # 1. sync onto the integration head
    if not qs.contains(ctx, base_sha, head):
        if not _sync(ctx, task, cur, number, base_sha):
            return
        view = _take_view(ctx, number, "synced")
        head = view["headRefOid"]
        if not qs.contains(ctx, base_sha, head):
            ctx.wait(tid, "update-branch in progress")
            return
        _check_review_head(ctx, number, head)
        cur["intent"] = None
        _save_current(ctx, cur)
        ctx.did(f"PR #{number} synced to {qs.short(base_sha)}")
        row = _pr_row(ctx, number) or row
    # 2. CI on this exact head
    if not _ci(ctx, task, cur, view, row):
        return
    # 3. the review verdict
    if not _review(ctx, task, number, head):
        if (_pr_row(ctx, number) or {"review_state": None})["review_state"] == "assigned":
            _note_review_read(ctx, task, number, head, base_sha)
            _poll_others(ctx, number)  # held up in review: the queued PRs' CI stays current
        return
    # 4. merge
    _merge(ctx, task, cur, number, head)


# -- reads of the taken PR while its review is pending -------------------------------------------

#: Seconds between two reads of the taken PR while its review is pending with nothing changing:
#: `REVIEW_POLL_S` while the review is assigned, `REVIEW_POLL_ESCALATED_S` once it is escalated
#: (nothing changes until a human acts; their command reads at once: `_review_signalled`)
REVIEW_POLL_S, REVIEW_POLL_ESCALATED_S = 30.0, 300.0
#: The `ghreads` state of a read of the taken PR
TAKE_STATE = "take"


def _review_key(ctx: Ctx) -> str:
    return qs.key(ctx.order_id, "review_read")


def _review_sig(ctx: Ctx, number: int, head: str | None) -> list[Any] | None:
    """What a change of means the review moved: its state, its reviewer, its re-drive count
    and whether it is escalated (None when the PR has no row)"""
    row = _pr_row(ctx, number)
    if row is None:
        return None
    rec = redrive.record(ctx.conn, ctx.order_id, number, head) if head else {}
    return [row["review_state"], row["reviewer_session_id"], int(rec.get("n") or 0),
            bool(rec.get("escalated_at"))]


def _task_head(ctx: Ctx, task: sqlite3.Row) -> str | None:
    """The task branch's head as this tick's fetch left it: a push to the PR shows here"""
    return qs.rev(ctx, f"refs/remotes/origin/{_task_branch(ctx, task)}")


def _review_signalled(ctx: Ctx, since: float) -> bool:
    """A client command for the order (`feedback`, `sync`, `resume`) or an answer to one of
    its questions after `since`: the review may have moved, read at once"""
    if ctx.conn.execute(
            "SELECT 1 FROM commands WHERE order_id = ? AND verb IN ('feedback', 'sync',"
            " 'resume') AND COALESCE(applied_at, created_at) > ? LIMIT 1",
            (ctx.order_id, since)).fetchone() is not None:
        return True
    return ctx.conn.execute("SELECT 1 FROM questions WHERE order_id = ? AND answered_at > ?"
                            " LIMIT 1", (ctx.order_id, since)).fetchone() is not None


def _take_due(ctx: Ctx, task: sqlite3.Row, cur: dict[str, Any], number: int) -> str | None:
    """Why the taken PR is read now (the `ghreads` trigger), or None: its review is pending
    and nothing changed since the last read. Read every tick, as before, while no review is
    pending (`not-pending`) or an intent is under way (`intent`); while one is pending, read
    when the take began (`entered`), after a restart (`restart`), when the clock went back
    (`clock`), on a verdict (`verdict`: the review left `assigned`), when the review otherwise
    moved (`review-changed`: a reviewer replaced or the re-drives reset by others), when the
    fetched task branch or integration branch moved (`head-moved`: a push to the PR, or a sync
    owed), on a client command or answer (`signal`), and once the interval elapsed (`interval`:
    `REVIEW_POLL_S`, `REVIEW_POLL_ESCALATED_S` once escalated)"""
    rec = qs.get(ctx.conn, _review_key(ctx)) or {}
    row = _pr_row(ctx, number)
    pending = row is not None and row["review_state"] == "assigned"
    if not rec or rec.get("pr") != number or rec.get("task_id") != task["task_id"]:
        return "entered" if pending else "not-pending"
    if cur.get("intent"):
        return "intent"
    if not pending:
        return "verdict"
    if rec.get("run") != RUN:
        return "restart"
    since_read = _ago(ctx, rec.get("at"))
    if since_read is None:
        return "clock"
    if _review_sig(ctx, number, rec.get("head")) != rec.get("review"):
        return "review-changed"
    if (_task_head(ctx, task) != rec.get("task_head")
            or qs.rev(ctx, qs.cluster_ref(ctx)) != rec.get("base")):
        return "head-moved"
    if _review_signalled(ctx, float(rec["at"])):
        return "signal"
    sig = rec.get("review") or []
    escalated = len(sig) > 3 and bool(sig[3])
    if since_read >= (REVIEW_POLL_ESCALATED_S if escalated else REVIEW_POLL_S):
        return "interval"
    return None


def _take_view(ctx: Ctx, number: int, trigger: str) -> dict[str, Any]:
    """`gh pr view` of the taken PR, counted (`ghreads`, state `take`); a failure is raised"""
    try:
        view = ghcmd.view(ctx.repo, number)
    except Exception:
        ghreads.note(ctx.conn, TAKE_STATE, trigger, False, ctx.now)
        raise
    ghreads.note(ctx.conn, TAKE_STATE, trigger, True, ctx.now)
    if qs.get(ctx.conn, _review_key(ctx)) is not None:
        qs.store(ctx.conn, _review_key(ctx), None)  # rewritten if the review still waits
    return view


def _note_review_read(ctx: Ctx, task: sqlite3.Row, number: int, head: str,
                      base_sha: str) -> None:
    """The take read the PR and stopped at its pending review: what it saw, so later ticks
    read again only when `_take_due` says so"""
    qs.store(ctx.conn, _review_key(ctx), {
        "run": RUN, "pr": number, "task_id": task["task_id"], "at": ctx.now, "head": head,
        "task_head": _task_head(ctx, task), "base": base_sha,
        "review": _review_sig(ctx, number, head)})


def _review_wait(ctx: Ctx, task: sqlite3.Row, number: int) -> None:
    """A tick that does not read the PR: the review step on the head last read (the verdict
    and the re-drives come from the store and the sessions, not from GitHub), the queued PRs'
    CI as before. A re-drive this step makes is not a change to read for; a verdict that
    landed is acted on by the next tick, which reads the PR first"""
    rec = qs.get(ctx.conn, _review_key(ctx)) or {}
    head = str(rec["head"])
    if _review(ctx, task, number, head):
        return  # the verdict just landed: the next tick reads the PR (`verdict`) and merges
    if (_pr_row(ctx, number) or {"review_state": None})["review_state"] == "assigned":
        qs.store(ctx.conn, _review_key(ctx),
                 {**rec, "review": _review_sig(ctx, number, head)})
        _poll_others(ctx, number)


#: Seconds between two reads of a queued PR's checks while the taken PR waits on its review,
#: and the most PRs read in one tick
OTHER_CI_POLL_S, OTHER_CI_MAX = 60.0, 5


def _poll_others(ctx: Ctx, taken: int) -> None:
    """While the taken PR waits on its review, the other queued PRs of the order have their
    required checks read (at most `OTHER_CI_MAX` a tick, each once per `OTHER_CI_POLL_S`) and
    only their display `ci_state` set, for the head recorded: never `verified_sha` or
    `ci_deadline`, which only the take writes, so the merge order and every merge rule are
    unchanged (no decision reads `ci_state`). A failed read is skipped"""
    required = json.loads(ctx.order()["ci_checks"] or "[]")
    if not required:
        return
    rows = ctx.conn.execute(
        "SELECT p.number, p.ci_state, p.head_sha FROM prs p JOIN tasks t ON t.task_id ="
        " p.task_id WHERE p.order_id = ? AND p.state = 'open' AND p.number != ? AND"
        " t.state = 'in_queue' AND t.pr = p.number ORDER BY p.number",
        (ctx.order_id, taken)).fetchall()
    polled = 0
    for r in rows:
        if polled >= OTHER_CI_MAX:
            return
        k = qs.key(ctx.order_id, f"ci_poll/{r['number']}")
        if ctx.now - float(qs.get(ctx.conn, k) or 0.0) < OTHER_CI_POLL_S:
            continue
        polled += 1
        try:
            view = ghcmd.view(ctx.repo, int(r["number"]))
        except ghcmd.GhError:
            ghreads.note(ctx.conn, "queued", "interval", False, ctx.now)
            continue
        ghreads.note(ctx.conn, "queued", "interval", True, ctx.now)
        state, _failing, _waiting = ghcmd.required_checks(view.get("statusCheckRollup"),
                                                           required)
        with db.write(ctx.conn):
            qs.put(ctx.conn, k, ctx.now)
            if state != r["ci_state"] and view.get("headRefOid") == r["head_sha"]:
                # the checks of the head recorded; a moved head waits for its take
                ctx.conn.execute(
                    "UPDATE prs SET ci_state = ?, updated_at = ? WHERE order_id = ? AND"
                    " number = ? AND state = 'open' AND head_sha = ?",
                    (state, ctx.now, ctx.order_id, r["number"], r["head_sha"]))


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
        if exc.interrupted:
            raise  # no answer from gh: the intent stays, the next tick looks again
        files = _conflicts(ctx, base_sha, head_ref)
        if files:
            listed = "\n".join(f"- {f}" for f in files)
            _repair(ctx, task, number, "sync_conflict",
                    f"PR #{number} conflicts with {ctx.branch} at {qs.short(base_sha)} in:\n"
                    f"{listed}\nMerge origin/{ctx.branch} into your branch, resolve, run the "
                    f"affected tests, push, then `cluster delivered --pr {number}`.")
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
    p = qs.git("merge-tree", "--write-tree", "--name-only", "--no-messages", base_sha, head_ref,
               cwd=ctx.clone, check=False)
    if p.returncode != 1:
        return []
    return sorted({line for line in p.stdout.splitlines()[1:] if line.strip()})


def _ci_state(ctx: Ctx, number: int, view: dict[str, Any], row: sqlite3.Row,
              ) -> tuple[str, str]:
    """(`green` | `red` | `timeout` | `pending`, detail) of the checks and, if opted in, the
    test command on `view`'s head, recording `verified_sha`, `ci_state`, `test_state` and
    `ci_deadline`. The test command runs detached; later ticks poll it."""
    order = ctx.order()
    head = view["headRefOid"]
    required = json.loads(order["ci_checks"] or "[]")
    test_cmd = order["test_cmd"] if local_tests(ctx.conn, ctx.order_id) else None
    if not required and not test_cmd:
        detail = (f"no CI signal for {ctx.order_id}: no `ci_checks`, and its `test_cmd` is "
                  "not enabled to run locally (`queue.set_local_tests`)")
        qs.tell_once(ctx, "no_ci", detail)
        return "pending", detail
    if row["verified_sha"] != head:
        _set_pr(ctx, number, verified_sha=head, head_sha=head, ci_state="pending",
                test_state="pending" if test_cmd else None,
                ci_deadline=ctx.now + 60.0 * int(order["ci_timeout_min"]))
        qs.store(ctx.conn, _ci_run_key(ctx, number), None)  # a new head or deadline: a new run
        row = _pr_row(ctx, number) or row
    states = ghcmd.check_states(view.get("statusCheckRollup"))
    # a skip covers only "no run exists": a run that appears is honoured, red included
    skipped = {n for n in _skipped_on(ctx.conn, ctx.order_id, number, head) if n not in states}
    names = [n for n in required if n not in skipped] or list(required)  # never drop them all
    absent_now = [n for n in names if n not in states]
    marker = _ci_skip_marker(ctx, head) if absent_now else None
    if marker:
        _set_pr(ctx, number, ci_state="red")
        return "red", (f"head commit {qs.short(head)} disables CI ({marker}): "
                       f"{', '.join(absent_now)} will never run on it. Push a commit without the "
                       "marker.")
    status, failing, waiting = ghcmd.required_checks(view.get("statusCheckRollup"), names)
    if status == "red":
        _set_pr(ctx, number, ci_state="red")
        run = qs.get(ctx.conn, qs.key(ctx.order_id, "tests"))
        if run and run.get("pr") == number:
            qs.kill_tests(ctx)
        return "red", f"checks failed on {qs.short(head)}: {', '.join(failing)}"
    if test_cmd and row["test_state"] == "pending":
        polled = qs.poll_tests(ctx, number, head)
        if polled is None:
            qs.start_tests(ctx, number, head, test_cmd, float(row["ci_deadline"] or ctx.now))
            ctx.did(f"PR #{number}: test command started on {qs.short(head)}")
            return "pending", f"test command running on {qs.short(head)}"
        test_state, tail = polled
        if test_state == "pending":
            return "pending", f"test command running on {qs.short(head)}"
        _set_pr(ctx, number, test_state=test_state)
        if test_state != "green":
            return ("red" if test_state == "red" else "timeout"), (
                f"test command {test_state} on {qs.short(head)}:\n{tail}")
    if status == "pending":
        # the head was first seen when its deadline was set (a resume shifts both alike)
        seen = float(row["ci_deadline"] or ctx.now) - 60.0 * int(order["ci_timeout_min"])
        run = _ci_run(ctx, number, head, view, states, seen)
        absent = [n for n in waiting if n not in states]
        running = sorted(n for n, s in states.items() if s == "pending")
        if ctx.now > float(row["ci_deadline"] or ctx.now):
            _set_pr(ctx, number, ci_state="timeout")
            return "timeout", (f"no green result within {order['ci_timeout_min']} min on "
                               f"{qs.short(head)} for: {', '.join(waiting)}; "
                               + _ci_progress(ctx, run, seen, states, running, absent))
        if running:
            # a required check that is not reported while others of the head are queued or
            # in progress has not "never started": an aggregate job (`needs:`) appears only
            # once the jobs it waits on finish
            later = f"; not reported yet: {', '.join(absent)}" if absent else ""
            return "pending", (f"CI running on {qs.short(head)} for "
                               f"{_mins(ctx.now - run['start'])} min: still running: "
                               f"{', '.join(running)}{later}")
        minutes = ci_absent_minutes(ctx.conn, ctx.order_id)
        # no check at all since the head was seen, or every other check finished and the
        # required one still never appeared: measured from when that became true
        since = seen if not states else max(seen, float(run["idle"]))
        if absent and ctx.now - since >= 60.0 * minutes:
            why = (f"no check of any kind has reported on it in {_mins(ctx.now - seen)} min"
                   if not states else
                   f"every other check on it finished ({', '.join(sorted(states))}) "
                   f"{_mins(ctx.now - float(run['idle']))} min ago and it never appeared")
            _ci_not_reported(ctx, number, head, absent, why)
            return "pending", (f"CI on {qs.short(head)}: required check never started: "
                               f"{', '.join(absent)}: {why} (the client was asked)")
        return "pending", f"CI on {qs.short(head)}: waiting for {', '.join(waiting)}"
    _set_pr(ctx, number, ci_state="green")
    return "green", ""


def _ci_not_reported(ctx: Ctx, number: int, head: str, absent: list[str], why: str) -> None:
    """Once per PR, head and check: `ci_not_reported`, the lead told, the client asked. `why`
    says what was seen on the head and for how long"""
    conn = ctx.conn
    task = conn.execute("SELECT task_id FROM tasks WHERE order_id = ? AND pr = ?",
                        (ctx.order_id, number)).fetchone()
    task_id = task["task_id"] if task else None
    timeout = ctx.order()["ci_timeout_min"]
    for name in absent:
        k = qs.key(ctx.order_id, f"ci_absent/{number}/{head}/{name}")
        with db.write(conn):
            if qs.get(conn, k):
                continue
            text = (f"Required check {name!r} never started on PR #{number} (head "
                    f"{qs.short(head)}): {why}. Path filters or workflow triggers? "
                    f"Answer `wait` to keep waiting for it (up to the {timeout}-min CI timeout),"
                    f" or `skip-check` to merge PR #{number} at this head without it (refused "
                    "unless another required check passed on it; a run that appears still "
                    "counts, and a new head is asked again). Any other answer counts as `wait`.")
            qid = questions.ask_client(conn, ctx.order_id, text, ctx.now)
            qs.put(conn, k, {"question_id": qid, "pr": number, "check": name, "sha": head,
                             "handled": False})
            events.append_for_order(conn, "ci_not_reported", ctx.order_id, ts=ctx.now,
                                    pr=number, check=name, head_sha=head, question_id=qid,
                                    task_id=task_id)
            qs.tell(conn, ctx.order_id,
                    f"PR #{number}{f' (task {task_id})' if task_id else ''}: required check "
                    f"{name!r} never started on {qs.short(head)}: {why}. The client was "
                    f"asked ({qid}: wait or skip-check); do not wait on it silently.",
                    ctx.now)
        ctx.did(f"PR #{number}: ci_not_reported {name}")


def _mins(seconds: float) -> str:
    return f"{max(0.0, seconds) / 60.0:.0f}"


def _ci_run_key(ctx: Ctx, number: int) -> str:
    return qs.key(ctx.order_id, f"ci_run/{number}")


def _ci_run(ctx: Ctx, number: int, head: str, view: dict[str, Any], states: dict[str, str],
            seen: float) -> dict[str, Any]:
    """The CI run on `head` as the queue saw it: {sha, start, idle}. `start`: when its first
    check appeared (GitHub's earliest `startedAt` if earlier and readable, else the first tick
    that saw a check; `seen` while none did). `idle`: since when no check of the head is
    queued or in progress while some are reported (GitHub's latest `completedAt` if readable),
    None while any runs. Written only when one of them changes"""
    k = _ci_run_key(ctx, number)
    stored = qs.get(ctx.conn, k)
    rec = (stored if stored and stored.get("sha") == head
           else {"sha": head, "start": None, "idle": None})
    began, ended = ghcmd.check_times(view.get("statusCheckRollup"))
    began = began if began is not None and seen - 86400.0 <= began <= ctx.now else None
    ended = ended if ended is not None and seen - 86400.0 <= ended <= ctx.now else None
    new = dict(rec)
    if states and new["start"] is None:
        new["start"] = ctx.now if began is None else min(ctx.now, began)
    elif states and began is not None and began < float(new["start"]):
        new["start"] = began
    running = any(s == "pending" for s in states.values())
    if not states or running:
        new["idle"] = None
    elif new["idle"] is None:
        new["idle"] = ctx.now if ended is None else min(ctx.now, ended)
    if new != stored:
        qs.store(ctx.conn, k, new)
    return new | {"start": seen if new["start"] is None else float(new["start"])}


def _ci_progress(ctx: Ctx, run: dict[str, Any], seen: float, states: dict[str, str],
                 running: list[str], absent: list[str]) -> str:
    """What the head's CI really did, for the timeout text"""
    if running:
        return (f"CI has been running for {_mins(ctx.now - run['start'])} min, still running: "
                f"{', '.join(running)}")
    if not states:
        return f"no check of any kind reported on it in {_mins(ctx.now - seen)} min"
    idle = float(run["idle"] if run["idle"] is not None else ctx.now)
    gone = (f"; {', '.join(absent)} never reported in the {_mins(ctx.now - idle)} min since"
            if absent else "")
    return (f"every reported check finished, {_mins(idle - run['start'])} min after the run "
            f"began{gone}")


def _ci_answers(ctx: Ctx) -> None:
    """Act on the client's answers to `ci_not_reported` questions. Exactly `skip-check` (trimmed,
    any case) skips that check on that PR at that head (`ci_check_skipped`) and unpauses the PR
    if it is paused on that head's timeout; it is refused, the client asked again, when no
    other required check passed on that head. Anything else is `wait`"""
    conn = ctx.conn
    prefix = qs.key(ctx.order_id, "ci_absent/")
    for (k,) in conn.execute("SELECT key FROM meta WHERE substr(key, 1, ?) = ?",
                             (len(prefix), prefix)).fetchall():
        rec = qs.get(conn, k)
        if not rec or rec.get("handled"):
            continue
        q = conn.execute("SELECT state, answer, answered_by FROM questions WHERE"
                         " question_id = ?", (rec["question_id"],)).fetchone()
        if q is None or q["state"] in questions.OPEN:
            continue
        raw = (q["answer"] or "") if q["state"] == "answered" else ""
        answer = raw.strip().lower()
        number, name, sha = int(rec["pr"]), str(rec["check"]), str(rec.get("sha") or "")
        by = q["answered_by"] or "client"
        refused = moved = None
        if answer == "skip-check":
            view = ghcmd.view(ctx.repo, number)
            if view.get("headRefOid") != sha:
                moved = view.get("headRefOid")
            else:
                refused = _skip_refusal(ctx, number, sha, name, view)
        skip = answer == "skip-check" and refused is None and moved is None
        with db.write(conn):
            if moved is not None:
                qs.put(conn, k, {**rec, "handled": True, "answer": "stale"})
                qs.tell(conn, ctx.order_id,
                        f"The client's skip-check for {name!r} on PR #{number} was for head "
                        f"{qs.short(sha)}, but the PR moved to {qs.short(moved)}: nothing is "
                        "skipped; the new head is asked about again if that check never "
                        "starts there.", ctx.now)
            elif refused is not None:
                qid = questions.ask_client(
                    conn, ctx.order_id,
                    f"`skip-check` for {name!r} on PR #{number} (head {qs.short(sha)}) refused: "
                    f"{refused} Skipping it would leave the PR with no required check green, so "
                    "the queue keeps waiting. Answer `wait`, or `skip-check` again once another "
                    "required check passed; or cancel the task, or fix the workflow so the check "
                    "runs.", ctx.now)
                qs.put(conn, k, {**rec, "question_id": qid, "handled": False,
                                 "refused": rec["question_id"]})
                qs.tell(conn, ctx.order_id,
                        f"The client's skip-check for {name!r} on PR #{number} was refused "
                        f"({refused}); the queue keeps waiting and asked again ({qid}).", ctx.now)
            else:
                qs.put(conn, k, {**rec, "handled": True,
                                 "answer": "skip-check" if skip else "wait"})
                if skip:
                    _record_skip(ctx, number, sha, name, by)
                if q["state"] == "answered":
                    qs.tell(conn, ctx.order_id,
                            f"The client answered about check {name!r} on PR #{number}: "
                            + _answer_said(answer, raw, name, number, sha), ctx.now)
        ctx.did(f"check {name}: " + ("skip-check stale" if moved is not None else
                                     "skip-check refused" if refused is not None else
                                     f"skipped on PR #{number}" if skip else "wait"))


def _answer_said(answer: str, raw: str, name: str, number: int, sha: str) -> str:
    if answer == "skip-check":
        return (f"skip-check: {name!r} is not required on PR #{number} at head {qs.short(sha)} "
                "while it has no run there (a run that appears still counts; a new head is "
                "asked again).")
    if answer == "wait":
        return "wait: the queue keeps waiting for it."
    return (f"{raw.strip()[:80]!r} is not understood, so it counts as wait: the two answers "
            "understood are `wait` and `skip-check`.")


def _record_skip(ctx: Ctx, number: int, sha: str, name: str, by: str) -> None:
    """Inside the caller's write: the skip, its event, and a timeout pause on that head lifted"""
    conn = ctx.conn
    skips = skipped_checks(conn, ctx.order_id)
    if not any((int(s["pr"]), s["sha"], s["check"]) == (number, sha, name) for s in skips):
        qs.put(conn, qs.key(ctx.order_id, "skip_checks"),
               [*skips, {"pr": number, "sha": sha, "check": name, "by": by, "at": ctx.now}])
    events.append_for_order(conn, "ci_check_skipped", ctx.order_id, ts=ctx.now, pr=number,
                            head_sha=sha, check=name, by=by)
    pause = qs.get(conn, qs.key(ctx.order_id, f"ci_timeout/{number}"))
    if pause and pause.get("sha") == sha:
        qs.put(conn, qs.key(ctx.order_id, f"ci_timeout/{number}"), None)
        qs.put(conn, qs.key(ctx.order_id, f"told/ci_timeout/{number}"), None)


def _skip_refusal(ctx: Ctx, number: int, sha: str, name: str, view: dict[str, Any]
                  ) -> str | None:
    """Why skipping `name` on PR `number` at `sha` (`view`'s head) is refused, or None: another
    required check, not itself skipped there, must have reported success on that very head"""
    required = json.loads(ctx.order()["ci_checks"] or "[]")
    skipped = _skipped_on(ctx.conn, ctx.order_id, number, sha)
    others = [n for n in required if n != name and n not in skipped]
    if not others:
        return f"{name!r} is the only required check left."
    states = ghcmd.check_states(view.get("statusCheckRollup"))
    if any(states.get(n) == "pass" for n in others):
        return None
    return f"no other required check ({', '.join(others)}) has passed on that head yet."


def _ci(ctx: Ctx, task: sqlite3.Row, cur: dict[str, Any], view: dict[str, Any],
        row: sqlite3.Row) -> bool:
    number = int(cur["pr"])
    state, detail = _ci_state(ctx, number, view, row)
    if state == "pending":
        ctx.wait(task["task_id"], detail)
        return False
    if state == "timeout":
        _pause_ci(ctx, task, cur, view, detail)
        return False
    if state == "red":
        _repair(ctx, task, number, "ci_red",
                f"PR #{number}: {detail}\nFix it on your branch, push, then `cluster delivered "
                f"--pr {number}`.")
        return False
    return True


def _head_verified(ctx: Ctx, number: int, head: str) -> bool:
    """True when hosted `ci_checks` and/or local `test_cmd` already passed on `head`."""
    row = _pr_row(ctx, number)
    if row is None or row["verified_sha"] != head:
        return False
    if row["ci_state"] in ("red", "timeout") or row["test_state"] in ("red", "timeout"):
        return False
    required = json.loads(ctx.order()["ci_checks"] or "[]")
    hosted_ok = bool(required) and row["ci_state"] == "green"
    local_ok = row["test_state"] == "green"
    return hosted_ok or local_ok


def _review_brief(ctx: Ctx, number: int, head: str, *, verified: bool | None = None) -> str:
    if verified is None:
        verified = _head_verified(ctx, number, head)
    base = f"Review PR #{number} into {ctx.branch} at {head}."
    if verified:
        return (f"{base}\nCI/tests already passed on {head}; inspect diff and code only, "
                "do not re-run the test suite.")
    test_cmd = ctx.order()["test_cmd"]
    return base + (f" Tests: `{test_cmd}`." if test_cmd else "")


def _review(ctx: Ctx, task: sqlite3.Row, number: int, head: str) -> bool:
    row = _pr_row(ctx, number)
    assert row is not None
    state = row["review_state"] or "none"
    if state == "assigned" and row["reviewer_session_id"] is not None:
        # a reviewer that will not act is re-driven by code, bounded per head (`redrive`)
        d = redrive.check(ctx.conn, ctx.order(), row, head, ctx.now,
                          idle_after=ctx.reviewer_idle_s, bound=ctx.review_redrives,
                          busy=ctx.busy_sessions)
        if d.action in ("act", "wait", "escalated"):
            ctx.wait(task["task_id"], d.why if d.action != "escalated" else
                     f"review stuck after {d.redrives} re-drives: the lead and client told")
            return False
        if d.action == "escalate":
            if redrive.escalate(ctx.conn, ctx.order_id, row, head, d, ctx.now):
                ctx.did(f"PR #{number}: review stuck after {d.redrives} re-drives (escalated)")
            ctx.wait(task["task_id"], f"review stuck after {d.redrives} re-drives")
            return False
        if d.action == "wake":
            with db.write(ctx.conn):
                if not _still_assigned(ctx, number, d.session_id):
                    return False  # a verdict landed meanwhile: the next take reads it
                n = redrive.bump(ctx.conn, ctx.order_id, row, head, d, "woken", ctx.now)
                qs.tell(ctx.conn, ctx.order_id, redrive.wake_text(number, head, d), ctx.now,
                        to=d.session_id)
            ctx.did(f"PR #{number}: reviewer {d.session_id} woken ({d.why}, re-drive {n})")
            ctx.wait(task["task_id"], "waiting for the review verdict")
            return False
        # fresh: the reviewer is detached (only if no verdict landed) and the replacement owed
        # recorded, then a new one spawned; the re-drive is counted once one started (a start
        # refused now is retried by the next take, and counted when it starts)
        with db.write(ctx.conn):
            if not _still_assigned(ctx, number, d.session_id):
                return False
            redrive.owe(ctx.conn, ctx.order_id, row, head, d)
            ctx.conn.execute("UPDATE prs SET reviewer_session_id = NULL, updated_at = ? WHERE"
                             " order_id = ? AND number = ? AND review_state = 'assigned' AND"
                             " reviewer_session_id = ?",
                             (ctx.now, ctx.order_id, number, d.session_id))
        done = _assign(ctx, task, number, head, from_state="assigned")
        _count_owed(ctx, row, number, head)
        return done
    if state == "assigned" or state == "none":
        done = _assign(ctx, task, number, head, from_state=state,
                       prior=row["reviewer_session_id"])
        if state == "assigned":
            _count_owed(ctx, row, number, head)
        return done
    if state == "fail":
        _repair(ctx, task, number, "review_fail",
                f"PR #{number} failed review:\n{row['review_notes'] or '(no notes)'}\nFix it on "
                f"your branch, push, then `cluster delivered --pr {number}`.")
        return False
    return state == "pass"


def _count_owed(ctx: Ctx, row: sqlite3.Row, number: int, head: str) -> None:
    """A replacement owed at `head` (`redrive.owe`) is counted once a reviewer started for it"""
    with db.write(ctx.conn):
        cur = _pr_row(ctx, number)
        if cur is None or cur["review_state"] != "assigned" or not cur["reviewer_session_id"]:
            return
        got = redrive.pay(ctx.conn, ctx.order_id, row, head, ctx.now)
    if got is not None:
        sid, why, n = got
        ctx.did(f"PR #{number}: reviewer {sid} replaced ({why}, re-drive {n})")


def _still_assigned(ctx: Ctx, number: int, sid: str | None) -> bool:
    """Inside a write: the PR still waits on that reviewer (no verdict landed since the read)"""
    cur = ctx.conn.execute("SELECT review_state, reviewer_session_id FROM prs WHERE"
                           " order_id = ? AND number = ?", (ctx.order_id, number)).fetchone()
    return (cur is not None and cur["review_state"] == "assigned"
            and cur["reviewer_session_id"] == sid)


def _assign(ctx: Ctx, task: sqlite3.Row, number: int, head: str, *, from_state: str,
            prior: str | None = None) -> bool:
    """A reviewer spawned for `number` at `head`. The PR moves to `assigned` only from the
    state read (`from_state`, and for `assigned` the reviewer read, `prior`): a verdict that
    landed between the read and this write is never clobbered"""
    with db.write(ctx.conn):
        cur = ctx.conn.execute(
            "UPDATE prs SET review_state = 'assigned', reviewer_session_id = NULL,"
            " review_notes = NULL, updated_at = ? WHERE order_id = ? AND number = ? AND"
            " COALESCE(review_state, 'none') = ? AND reviewer_session_id IS ?",
            (ctx.now, ctx.order_id, number, from_state, prior))
        if cur.rowcount == 0:
            return False  # a verdict (or another take) moved it: the next take reads it
        qs.put(ctx.conn, qs.key(ctx.order_id, f"review/{number}"), {"sha": head})
    sid = ctx.sessions.spawn_reviewer(ctx.conn, ctx.order_id, number, head,
                                      _review_brief(ctx, number, head))
    if sid:
        _set_pr(ctx, number, reviewer_session_id=sid)
        ctx.did(f"PR #{number}: reviewer {sid}")
    ctx.wait(task["task_id"], "waiting for the review verdict")
    return False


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
    qs.renew(ctx)
    view = ghcmd.view(ctx.repo, number)
    problems = _belongs(ctx, task, view, _pr_row(ctx, number))
    if problems:
        _refuse(ctx, task, number, problems)
        return
    if view.get("state") == "MERGED":
        _merged_on_github(ctx, task, cur, view)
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
            if exc.interrupted:
                raise  # the merge may have landed: the intent stays, as after a crash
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
        qs.git("merge", "--no-ff", "--no-edit", "-m",
               f"Merge pull request #{number} from {_task_branch(ctx, task)}", verified, cwd=wt,
               config=qs.IDENT)
        merge_sha = qs.out("rev-parse", "HEAD", cwd=wt)
        cur["intent"]["merge_sha"] = merge_sha
        _save_current(ctx, cur)
        qs.push(ctx, wt, "-q", "origin", f"{merge_sha}:refs/heads/{ctx.branch}")
    elif method == "fast_forward":
        qs.push(ctx, ctx.clone, "-q", "origin", f"{verified}:refs/heads/{ctx.branch}")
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
    """GitHub says this task's own PR merged (our merge, perhaps before a crash; `_belongs`
    already held): verify it reached the integration branch, then record it"""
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
        at = ctx.stamp()  # the merge happened after the tick began: never stamp it before
        row = _pr_row(ctx, number)
        if row is not None and row["state"] == "open":
            machines.move_pr(ctx.conn, ctx.order_id, number, "open", "merged",
                             sets={"merge_sha": merge_sha, "head_sha": head}, now=at)
        elif row is None:
            ctx.conn.execute(
                "INSERT INTO prs (order_id, number, task_id, base, head_sha, state, merge_sha,"
                " created_at, updated_at) VALUES (?, ?, ?, ?, ?, 'merged', ?, ?, ?)",
                (ctx.order_id, number, tid, ctx.branch, head, merge_sha, at, at))
        machines.move_task(ctx.conn, tid, "in_queue", "integrated", reason="merged", now=at)
        reopen.merged(ctx.conn, tid, number, at)
        events.append_for_order(ctx.conn, "integrated", ctx.order_id, ts=at, task_id=tid,
                                pr=number, merge_sha=merge_sha, method=method)
        qs.tell(ctx.conn, ctx.order_id,
                f"task {tid} integrated: PR #{number} merged into {ctx.branch} at "
                f"{qs.short(merge_sha)} ({method}).", at)
        qs.put(ctx.conn, qs.key(ctx.order_id, "current"), None)
        qs.put(ctx.conn, qs.key(ctx.order_id, f"review/{number}"), None)
        redrive.forget(ctx.conn, ctx.order_id, number)
        qs.put(ctx.conn, qs.key(ctx.order_id, f"ci_timeout/{number}"), None)
    ctx.did(f"integrated {tid} PR #{number} ({method})")
    qs.checkpoint("queue.recorded")
    _tidy(ctx)
    if task["kind"] == "main_sync":
        mainsync.record_synced(ctx)
    qs.refresh_lead(ctx)


# -- repair -----------------------------------------------------------------------------------


def _repair(ctx: Ctx, task: sqlite3.Row, number: int | None, cause: str, brief: str) -> None:
    """In queue -> `repair`: the worker if alive (mailbox), else an integrator; the queue moves
    on to the next ready PR"""
    tid = task["task_id"]
    live = qs.live_session(ctx.conn, tid)
    run = qs.get(ctx.conn, qs.key(ctx.order_id, "tests"))
    if number is not None and run and run.get("pr") == number:
        qs.kill_tests(ctx)
    with db.write(ctx.conn):
        try:
            machines.move_task(ctx.conn, tid, "in_queue", "repair", reason=cause, now=ctx.now)
        except StateChanged:
            qs.put(ctx.conn, qs.key(ctx.order_id, "current"), None)
            return
        pr_row = _pr_row(ctx, number) if number is not None else None
        if pr_row is not None and pr_row["task_id"] in (None, tid):
            # never touch the review of a PR another task owns
            ctx.conn.execute(
                "UPDATE prs SET verified_sha = NULL, ci_state = NULL, test_state = NULL,"
                " ci_deadline = NULL, review_state = 'none', reviewer_session_id = NULL,"
                " updated_at = ? WHERE order_id = ? AND number = ? AND state = 'open'",
                (ctx.now, ctx.order_id, number))
            qs.put(ctx.conn, qs.key(ctx.order_id, f"review/{number}"), None)
            redrive.forget(ctx.conn, ctx.order_id, int(pr_row["number"]))
        qs.put(ctx.conn, qs.key(ctx.order_id, "current"), None)
        qs.put(ctx.conn, qs.key(tid, "repair"), {"cause": cause, "pr": number, "brief": brief,
                                                 "at": ctx.now})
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
    try:
        sid = ctx.sessions.spawn_integrator(ctx.conn, ctx.order_id, task_id,
                                            _task_branch(ctx, task), brief)
    except VerbError as exc:
        _repairer_unstartable(ctx, task, exc)
        return
    if sid is None:
        ctx.wait(task_id, "waiting for a repairer to be spawned")
        return
    with db.write(ctx.conn):
        events.append_for_order(ctx.conn, "needs_repair", ctx.order_id, ts=ctx.now,
                                task_id=task_id, pr=saved.get("pr", task["pr"]), cause=cause,
                                repairer_session_id=sid)
    ctx.did(f"integrator {sid} repairs {task_id}")


def _repairer_unstartable(ctx: Ctx, task: sqlite3.Row, exc: VerbError) -> None:
    """A repairer that cannot be started for one task (its worktree refused, ...) never stops
    the order's queue: a `queue_error` event for that task, and its repair given up where the
    lead sees it. A reopened task's reopen fails (the task is `integrated` again on its merged
    PR, design 3.11); any other task fails (`repair_unstartable`)"""
    tid = task["task_id"]
    detail = str(exc.fields.get("detail") or exc.fields)[:300]
    why = f"no repairer could be started ({exc.error}: {detail[:200]})"
    with db.write(ctx.conn):
        events.append_for_order(ctx.conn, "queue_error", ctx.order_id, ts=ctx.now,
                                stage="repairer", task_id=tid, pr=task["pr"], error=exc.error,
                                detail=detail)
    if reopen.live(ctx.conn, tid):
        reopen.fail(ctx.conn, tid, why, ctx.now)
    else:
        with db.write(ctx.conn):
            cur = _task(ctx, tid)
            if cur is not None and cur["state"] == "repair":
                questions.withdraw_for_task(ctx.conn, tid, "task_ended", ctx.now)
                machines.move_task(ctx.conn, tid, "repair", "failed",
                                   reason="repair_unstartable", now=ctx.now)
                qs.tell(ctx.conn, ctx.order_id, f"Task {tid} failed: {why}. Decide what "
                        "replaces it.", ctx.now)
    ctx.did(f"repair of {tid} given up: {exc.error}")


def _branch_landed(ctx: Ctx, task: sqlite3.Row, tip: str) -> bool:
    """The remote task branch at `tip` holds nothing unmerged: `tip` is on the integration
    branch, or it is the exact head of that task's PR recorded merged into it (a squash)"""
    try:
        if qs.contains(ctx, tip, qs.cluster_ref(ctx)):
            return True
    except gitcmd.GitError:
        pass
    row = ctx.conn.execute(
        "SELECT 1 FROM prs WHERE order_id = ? AND task_id = ? AND state = 'merged' AND base = ?"
        " AND head_sha = ?", (ctx.order_id, task["task_id"], ctx.branch, tip)).fetchone()
    return row is not None


def _tidy(ctx: Ctx) -> None:
    """Finish what a crash may have left: remote branches of integrated tasks, their live
    sessions, repairs without a repairer, main syncs without an integrator"""
    conn = ctx.conn
    tasks = conn.execute("SELECT * FROM tasks WHERE order_id = ?", (ctx.order_id,)).fetchall()
    integrated = [t for t in tasks if t["state"] == "integrated"]
    if integrated:
        listed = qs.git("ls-remote", "--heads", "origin", f"refs/heads/work/{ctx.cluster_id}/*",
                        cwd=ctx.clone, timeout=qs.GIT_REMOTE_TIMEOUT_S).stdout
        remote = {line.split("\t", 1)[1].removeprefix("refs/heads/"): line.split("\t", 1)[0]
                  for line in listed.splitlines() if "\t" in line}
        for t in integrated:
            branch = _task_branch(ctx, t)
            tip = remote.get(branch)
            if tip is not None:
                if _branch_landed(ctx, t, tip):
                    qs.checkpoint("queue.delete_branch")
                    qs.push(ctx, ctx.clone, "-q", "origin", "--delete", f"refs/heads/{branch}")
                    ctx.did(f"deleted {branch}")
                else:
                    qs.tell_once(ctx, f"kept/{t['task_id']}",
                                 f"task {t['task_id']} is integrated but its branch {branch} "
                                 f"has commits past what merged ({qs.short(tip)}): kept.")
            if reopen.needs_rest(conn, t):
                ctx.sessions.rest_task(conn, ctx.order_id, t["task_id"])
    for t in tasks:
        if t["state"] == "repair" and qs.live_session(conn, t["task_id"]) is None:
            _spawn_repairer(ctx, t["task_id"])
        elif (t["state"] == "pending" and t["kind"] == "main_sync"
              and qs.live_session(conn, t["task_id"]) is None):
            mainsync.spawn_main_sync(ctx, t["task_id"])


def _close_cancelled(ctx: Ctx) -> None:
    """A cancelled task's PR is never taken; close it on GitHub once (`ghcmd.close_pr`: only a
    PR based on the integration branch, never the PR to the default branch)"""
    rows = ctx.conn.execute("SELECT * FROM tasks WHERE order_id = ? AND state = 'cancelled' AND"
                            " pr IS NOT NULL", (ctx.order_id,)).fetchall()
    # and the new PR of a reopen given up or cancelled after it was delivered (its task is
    # `integrated` again on its merged PR)
    todo = [(t["task_id"], int(t["pr"])) for t in rows] + reopen.prs_to_close(ctx.conn,
                                                                            ctx.order_id)
    for tid, number in todo:
        task = {"task_id": tid}
        done = qs.key(ctx.order_id, f"closed/{number}")
        if qs.get(ctx.conn, done):
            continue
        view = ghcmd.view(ctx.repo, number, "number,state,baseRefName,headRefName,headRefOid")
        if view.get("state") == "OPEN":
            if view.get("baseRefName") != ctx.branch:
                qs.tell_once(ctx, f"closed/{number}",
                             f"cancelled task {task['task_id']}: PR #{number} is not based on "
                             f"{ctx.branch}; the cluster leaves it open.")
                qs.store(ctx.conn, done, True)
                continue
            ghcmd.close_pr(ctx.repo, number, base=ctx.branch, default_branch=ctx.default_branch,
                           protected=[ctx.order()["main_pr"]])
            ctx.did(f"closed PR #{number} of cancelled task {task['task_id']}")
        with db.write(ctx.conn):
            row = _pr_row(ctx, number)
            if row is not None and row["state"] == "open" and view.get("state") != "MERGED":
                machines.move_pr(ctx.conn, ctx.order_id, number, "open", "closed", now=ctx.now)
            qs.put(ctx.conn, done, True)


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


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone() is not None


def _experiment_header(ctx: Ctx, order: sqlite3.Row) -> str:
    """Metadata banner prepended to an experiment arm's draft final PR body"""
    exp_id = experiment_id_of(order)
    if exp_id is None:
        return ""
    arm_name = (ctx.order_id.removeprefix(f"{exp_id}--")
                if ctx.order_id.startswith(f"{exp_id}--") else "-")
    harness_label = order["bundle"] or "default"
    if _has_table(ctx.conn, "experiment_arms"):
        arm = ctx.conn.execute(
            "SELECT arm_name, harness_spec_json FROM experiment_arms WHERE order_id = ?",
            (ctx.order_id,),
        ).fetchone()
        if arm is not None:
            if arm["arm_name"]:
                arm_name = str(arm["arm_name"])
            if arm["harness_spec_json"]:
                try:
                    spec = json.loads(arm["harness_spec_json"])
                except ValueError:
                    spec = None
                if isinstance(spec, dict) and spec.get("label"):
                    harness_label = str(spec["label"])
    short_sha = qs.short(base_sha_of(order)) or "-"
    return (f"Experiment: {exp_id} | Arm: {arm_name} | Harness: {harness_label} |"
            f" Base SHA: {short_sha}\n\n")


def _cache_experiment_diff_stat(ctx: Ctx, head_sha: str | None = None) -> None:
    """Cache `{files_changed, insertions, deletions, head_sha}` on `experiment_arms` when the
    clone and arm row exist (best-effort; never blocks final PR open/update)"""
    order = ctx.order()
    if experiment_id_of(order) is None or not _has_table(ctx.conn, "experiment_arms"):
        return
    arm = ctx.conn.execute(
        "SELECT diff_stat_json FROM experiment_arms WHERE order_id = ?",
        (ctx.order_id,),
    ).fetchone()
    if arm is None or not (ctx.clone / ".git").exists():
        return
    head = head_sha or qs.rev(ctx, qs.cluster_ref(ctx))
    if not head:
        return
    base: str | None = None
    for candidate in (order["synced_main_sha"], base_sha_of(order),
                      f"refs/remotes/origin/{ctx.default_branch}"):
        if candidate and gitcmd.run(
            "rev-parse", "-q", "--verify", f"{candidate}^{{commit}}",
            cwd=ctx.clone, check=False,
        ).returncode == 0:
            base = str(candidate)
            break
    if base is None:
        return
    try:
        out = gitcmd.out("diff", "--numstat", f"{base}...{head}", cwd=ctx.clone)
    except gitcmd.GitError:
        return
    files_changed = insertions = deletions = 0
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        files_changed += 1
        if parts[0].isdigit():
            insertions += int(parts[0])
        if parts[1].isdigit():
            deletions += int(parts[1])
    payload = json.dumps({
        "files_changed": files_changed,
        "insertions": insertions,
        "deletions": deletions,
        "head_sha": head,
    }, sort_keys=True)
    if arm["diff_stat_json"] == payload:
        return
    with db.write(ctx.conn):
        ctx.conn.execute(
            "UPDATE experiment_arms SET diff_stat_json = ? WHERE order_id = ?",
            (payload, ctx.order_id),
        )


def _main_pr_text(ctx: Ctx) -> tuple[str, str]:
    """Title (one line) and body, within GitHub's limits"""
    order = ctx.order()
    footer = (f"\n\n---\nOpened by the cluster for order {ctx.order_id} ({ctx.branch}). The "
              "cluster never merges this PR: you do.")
    title = " ".join(str(order["title"]).split()) or ctx.order_id
    skips = skipped_checks(ctx.conn, ctx.order_id)
    if skips:
        footer = ("\n\n**Checks skipped:**\n" + "\n".join(
            f"- check {s['check']} was skipped by the owner on PR {s['pr']} (head "
            f"{qs.short(s['sha'])}): it never started there" for s in skips)) + footer
    from .lead_verbs import completion_feedback

    handled = completion_feedback(ctx.conn, ctx.order_id)
    if handled:
        footer = ("\n\n**Client feedback handled:**\n" + "\n".join(
            _clip(h, 2000) for h in handled)) + footer
    header = _experiment_header(ctx, order)
    body = header + _clip(_summary(ctx), max(0, BODY_MAX - len(header) - len(footer))) + footer
    return _clip(title, TITLE_MAX), body


def _body_file(ctx: Ctx, body: str) -> str:
    path = layout.cluster_dir(ctx.cluster_id, ctx.home) / "main-pr-body.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body.encode("utf-8"))  # byte for byte: no locale, no newline translation
    return str(path)


def _no_commits_ahead(ctx: Ctx) -> bool:
    """True when both remote refs exist and the integration branch has zero commits ahead of
    the default branch (it is equal to or an ancestor of `origin/<default>`)"""
    main_sha = qs.rev(ctx, qs.default_ref(ctx))
    cluster_sha = qs.rev(ctx, qs.cluster_ref(ctx))
    if not main_sha or not cluster_sha:
        return False
    return qs.contains(ctx, cluster_sha, main_sha)


def _is_no_commits_error(exc: ghcmd.GhError) -> bool:
    """True when `gh pr create` failed because GitHub reports no commits between base and head"""
    if exc.interrupted:
        return False
    return "no commits between" in f"{exc.stderr}\n{exc.stdout}\n{exc}".lower()


def _cancel_no_change(ctx: Ctx) -> None:
    """End a `finishing` order whose integration branch has no commits ahead of the default
    branch: terminal (`cancelled`, reason `no_change`), no PR opened"""
    with db.write(ctx.conn):
        machines.move_order(ctx.conn, ctx.order_id, "finishing", "cancelled",
                            reason="no_change", now=ctx.now)
        qs.put(ctx.conn, qs.key(ctx.order_id, "main_pr_intent"), None)
        qs.put(ctx.conn, qs.key(ctx.order_id, "resync_at"), None)
        qs.tell(ctx.conn, ctx.order_id,
                f"order {ctx.order_id} ended as cancelled (no_change): {ctx.branch} has no "
                f"commits ahead of {ctx.default_branch}, so no PR was opened.", ctx.now)
    ctx.did(f"no commits ahead of {ctx.default_branch}: cancelled (no_change)")


def _main_pr(ctx: Ctx) -> int | None:
    """The PR from the integration branch to the default branch: recorded, adopted or created"""
    order = ctx.order()
    if order["main_pr"] is not None:
        return int(order["main_pr"])
    found = ghcmd.list_prs(ctx.repo, head=ctx.branch, base=ctx.default_branch)
    if not found:
        if _no_commits_ahead(ctx):
            _cancel_no_change(ctx)
            return None
        title, body = _main_pr_text(ctx)
        qs.store(ctx.conn, qs.key(ctx.order_id, "main_pr_intent"),
                 {"action": "create", "at": ctx.now})
        qs.checkpoint("final.create")
        create_args = ["pr", "create", f"--base={ctx.default_branch}", f"--head={ctx.branch}",
                       f"--title={title}", f"--body-file={_body_file(ctx, body)}"]
        if experiment_id_of(order) is not None:
            create_args.append("--draft")
        try:
            ghcmd.run(create_args, repo=ctx.repo)
        except ghcmd.GhError as exc:
            if _is_no_commits_error(exc):
                _cancel_no_change(ctx)
                return None
            raise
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
    _cache_experiment_diff_stat(ctx)
    return number


def _finish_step(ctx: Ctx) -> None:
    _finish(ctx)
    order = ctx.order()
    if order["state"] == "finishing" and order["reason"] == "resync":
        prior = ctx.result.waiting.get(ctx.order_id)
        ctx.wait(ctx.order_id, f"re-syncing with {ctx.default_branch}"
                 + (f": {prior}" if prior else ""))


def _finish(ctx: Ctx) -> None:
    conn = ctx.conn
    open_tasks = [r["task_id"] for r in conn.execute(
        "SELECT task_id FROM tasks WHERE order_id = ? AND state NOT IN (?, ?, ?)",
        (ctx.order_id, *qs.TERMINAL_TASK))]
    if open_tasks:
        ctx.wait(ctx.order_id, f"tasks not terminal: {', '.join(open_tasks)}")
        return
    held = graph.order_blocking_edges(conn, ctx.order_id)
    if held:
        why = graph.wait_reasons(conn, ctx.project).get(ctx.order_id, "predecessors")
        # recorded only: when it began and on whom (status, report, inbox); nothing moves
        orderwait.note(conn, ctx.order_id, [e.edge_id for e in held],
                       [e.to_order or e.to_id for e in held],
                       orderwait.started_at(conn, ctx.order_id,
                                            [e.created_at for e in held], ctx.now), ctx.now)
        ctx.wait(ctx.order_id, why)
        return
    orderwait.finish(conn, ctx.order_id, ctx.now, "ready for main")
    known = ctx.order()["main_pr"]
    # one read of the PR per tick at most, and while its CI is pending one per
    # `finish_poll_s` (`_final_due`); the read before the sync is reused after it
    view = None if known is None else _final_view(ctx, "finishing", int(known))
    if known is not None and ctx.order()["main_pr"] is None:
        return  # not the cluster's PR (`_drop_foreign_main_pr`): its own is opened next tick
    if view is not None and _main_pr_settled(ctx, view):
        return
    if view is None and _read_owed(ctx):
        return  # nothing acts on what a failed read may have missed (as before the throttle)
    if known is None and _no_commits_ahead(ctx):
        _cancel_no_change(ctx)
        return
    if mainsync.sync_main(ctx, force=True) not in ("current", "synced"):
        return
    number = _main_pr(ctx)
    if number is None:
        return
    if view is None:
        view = _final_view(ctx, "finishing", number, first=known is None)
        if view is None:  # CI pending and no read due: the last read's wait stands
            rec = qs.get(conn, _final_key(ctx)) or {}
            ctx.wait(ctx.order_id, rec.get("detail") or "CI pending on the PR to "
                     f"{ctx.default_branch}")
            return
        if _main_pr_settled(ctx, view):
            return
    title, body = _main_pr_text(ctx)
    if view.get("title") != title or (view.get("body") or "").strip() != body.strip():
        ghcmd.run(["pr", "edit", str(number), f"--title={title}",
                   f"--body-file={_body_file(ctx, body)}"], repo=ctx.repo)
        ctx.did(f"PR #{number}: title and body updated")
    row = _ensure_pr_row(ctx, number, None, view, None)
    cluster_sha = qs.rev(ctx, qs.cluster_ref(ctx))
    _cache_experiment_diff_stat(ctx, cluster_sha)
    if view.get("headRefOid") != cluster_sha:
        ctx.wait(ctx.order_id, "the PR to the default branch has not caught up with the branch")
        return
    pause = qs.get(conn, qs.key(ctx.order_id, f"ci_timeout/{number}"))
    if pause:
        if (view.get("headRefOid") == pause.get("sha")
                and _rollup_sig(view) == pause.get("sig")):
            why = (f"CI timed out on {qs.short(pause.get('sha'))}; waiting for new CI "
                   "activity")
            _final_pending(ctx, why)  # re-read per `finish_poll_s`, as pending CI is
            ctx.wait(ctx.order_id, why)
            return
        with db.write(conn):
            qs.put(conn, qs.key(ctx.order_id, f"ci_timeout/{number}"), None)
            qs.put(conn, qs.key(ctx.order_id, f"told/ci_timeout/{number}"), None)
            conn.execute("UPDATE prs SET verified_sha = NULL WHERE order_id = ? AND number = ?",
                         (ctx.order_id, number))
        row = _pr_row(ctx, number) or row
    state, detail = _ci_state(ctx, number, view, row)
    if state == "pending":
        _final_pending(ctx, detail)
        ctx.wait(ctx.order_id, detail)
        return
    if state == "timeout":
        qs.store(conn, qs.key(ctx.order_id, f"ci_timeout/{number}"),
                 {"sha": view.get("headRefOid"), "sig": _rollup_sig(view), "checked": ctx.now})
        qs.tell_once(ctx, f"ci_timeout/{number}",
                     f"PR #{number} to {ctx.default_branch}: CI timed out ({detail}). It waits "
                     "for new CI activity; nothing was sent back to work.")
        _final_pending(ctx, detail)
        ctx.wait(ctx.order_id, detail)
        return
    if state == "red":
        with db.write(conn):
            machines.move_order(conn, ctx.order_id, "finishing", "running", reason="ci_red",
                                now=ctx.now)
            # watched until green (`_red_watch`), through any pause and resume
            qs.put(conn, red_watch_key(ctx.order_id), {"pr": number, "since": ctx.now})
            conn.execute("UPDATE prs SET verified_sha = NULL, ci_state = NULL, test_state = NULL,"
                         " ci_deadline = NULL WHERE order_id = ? AND number = ?",
                         (ctx.order_id, number))
            qs.tell(conn, ctx.order_id,
                    f"PR #{number} to {ctx.default_branch} is not green (ci_red): {detail}\n"
                    "Fix it with tasks, then `cluster complete` again.", ctx.now)
        ctx.did(f"PR #{number} to {ctx.default_branch}: ci_red, back to running")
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


def red_watch_key(order_id: str) -> str:
    return machines.RED_WATCH_KEY.format(order_id=order_id)


def _store_watch(ctx: Ctx, k: str, watch: dict[str, Any], *, create: bool) -> bool:
    """Write the red watch in one write that re-reads what it depends on: only while the order
    is still `running` (with reason `ci_red` when `create`) or `paused`, and, for an update,
    while the key still exists. The lead's `complete` runs outside the queue lease and deletes
    the key with its move; a write landing after it must not bring the key back"""
    with db.write(ctx.conn):
        row = ctx.conn.execute("SELECT state, reason FROM orders WHERE order_id = ?",
                               (ctx.order_id,)).fetchone()
        if row is None or row["state"] not in ("running", "paused"):
            return False
        exists = ctx.conn.execute("SELECT 1 FROM meta WHERE key = ?", (k,)).fetchone()
        if create and (exists or row["reason"] != "ci_red"):
            return False
        if not create and not exists:
            return False
        qs.put(ctx.conn, k, watch)
    return True


def _red_watch(ctx: Ctx) -> None:
    """An order sent back to `running` by its red final PR: the watch record
    (`machines.RED_WATCH_KEY`, set with that move, kept through pauses and resumes whatever
    their reason, gone once the order leaves `running` otherwise) keeps that PR's required
    checks read, at most once per `red_watch_s` (one `gh pr view`), and not at all while the
    integration branch's local head is the one already told green. Once every check is green
    on the PR's head, and that head is the integration branch's (nothing merged since that the
    PR has not caught up with), the lead is told once per head: complete again, cancelling
    first any task that turned out to need no change (a re-run job went green). Nothing moves
    by code: `running -> finishing` is the lead's `complete`, which re-verifies. An order
    already `running` with reason `ci_red` and no record (from before the record existed)
    gets one"""
    conn, k = ctx.conn, red_watch_key(ctx.order_id)
    order = ctx.order()
    watch = qs.get(conn, k)
    if watch is None and order["reason"] == "ci_red" and order["main_pr"] is not None:
        watch = {"pr": int(order["main_pr"]), "since": ctx.now}
        if not _store_watch(ctx, k, watch, create=True):
            return
    if not watch or order["main_pr"] is None:
        return
    number = int(order["main_pr"])
    required = json.loads(order["ci_checks"] or "[]")
    if not required:
        return
    local = qs.rev(ctx, qs.cluster_ref(ctx))
    if not local or watch.get("told") == local:
        return  # told green on this very head: nothing new to ask GitHub
    polled = watch.get("polled_at")
    if polled is not None and ctx.now < float(polled) + ctx.red_watch_s:
        return
    watch = {**watch, "polled_at": ctx.now}
    if not _store_watch(ctx, k, watch, create=False):
        return  # completed or ended since it was read: the watch is gone, stays gone
    view = _counted_view(ctx, "running", "interval", number, ghcmd.PR_FIELDS)
    head = view.get("headRefOid")
    if (view.get("state") != "OPEN" or not head or head != local
            or not ghcmd.same_repo(ctx.repo, view)):
        return
    rollup = view.get("statusCheckRollup")
    states = ghcmd.check_states(rollup)
    skipped = {n for n in _skipped_on(ctx.conn, ctx.order_id, number, head) if n not in states}
    names = [n for n in required if n not in skipped] or list(required)
    if ghcmd.required_checks(rollup, names)[0] != "green":
        return
    open_tasks = [r["task_id"] for r in ctx.conn.execute(
        "SELECT task_id FROM tasks WHERE order_id = ? AND state NOT IN (?, ?, ?)"
        " ORDER BY created_at, rowid", (ctx.order_id, *qs.TERMINAL_TASK))]
    if open_tasks:
        todo = (f"Tasks still open: {', '.join(open_tasks)}. Cancel each one that needs no "
                "change (`cluster task cancel <task_id>`: a re-run job that went green "
                "needs none) and let the others deliver, then run `cluster complete` again.")
    else:
        todo = "Every task is done: run `cluster complete` again."
    body = (f"PR #{number} to {ctx.default_branch} is green now on {qs.short(head)}: every "
            f"required check passed. {todo}")
    with db.write(conn):
        cur = qs.get(conn, k)
        if not cur or cur.get("told") == head:
            return
        qs.put(conn, k, {**cur, "told": head})
        qs.tell(conn, ctx.order_id, body, ctx.now)
    ctx.did(f"PR #{number} to {ctx.default_branch}: green again on {qs.short(head)}, lead told")


# -- reads of the PR to the default branch --------------------------------------------------------


def _final_key(ctx: Ctx) -> str:
    return machines.FINAL_READ_KEY.format(order_id=ctx.order_id)


def _entered_at(ctx: Ctx, state: str) -> float | None:
    """When the order last entered `state` from a different state (its latest `cluster_state`
    event that changed the state; one whose `to` equals its `from`, as a hold or a resume in
    place may write, does not restart the clock), None if unknown"""
    for row in ctx.conn.execute("SELECT ts, payload FROM events WHERE order_id = ? AND"
                                " type = 'cluster_state' ORDER BY id DESC LIMIT 200",
                                (ctx.order_id,)):
        try:
            p = json.loads(row["payload"])
            frm, to = p.get("from"), p.get("to")
        except (TypeError, ValueError, AttributeError):
            return None
        if frm == to:
            continue
        return float(row["ts"]) if to == state else None
    return None


def _signalled(ctx: Ctx, since: float) -> bool:
    """A client command that may mean the PR changed (`feedback` of any kind, `sync`) was
    recorded or applied for the order after `since`"""
    return ctx.conn.execute(
        "SELECT 1 FROM commands WHERE order_id = ? AND verb IN ('feedback', 'sync') AND"
        " COALESCE(applied_at, created_at) > ? LIMIT 1", (ctx.order_id, since)).fetchone() \
        is not None


def _interval(ctx: Ctx, state: str, rec: dict[str, Any]) -> float:
    if state == "finishing":
        return ctx.finish_poll_s
    since = rec.get("since")
    if since is not None and ctx.now - float(since) >= ctx.ready_slow_after_s:
        return ctx.ready_poll_slow_s
    return ctx.ready_poll_s


def _backoff(fails: int, cap: float) -> float:
    """The wait before retry `fails` (1: the next tick): `ghcmd.BACKOFF_S` doubled per failure,
    the exponent capped so it stays finite for any count, never more than `cap`"""
    return min(cap, ghcmd.BACKOFF_S * 2.0 ** min(max(fails, 1) - 1, BACKOFF_EXP_MAX))


def _ago(ctx: Ctx, ts: Any) -> float | None:
    """Seconds since the stored wall-clock time `ts`; None when unknown or in the future (the
    clock went back): callers then read rather than wait"""
    if ts is None:
        return None
    age = ctx.now - float(ts)
    return None if age < 0 else age


def _move_gap_ok(ctx: Ctx, rec: dict[str, Any]) -> bool:
    """No read for a default-branch move or a burst in the last `MOVE_GAP_S`"""
    age = _ago(ctx, rec.get("moved_at"))
    return age is None or age >= MOVE_GAP_S


def _burst_reads(ctx: Ctx, rec: dict[str, Any]) -> list[float]:
    """The times of the order's move and burst reads in the last `BURST_WINDOW_S` (a time in
    the future, the clock gone back, is dropped)"""
    out = []
    for t in rec.get("burst_reads") or []:
        age = _ago(ctx, t)
        if age is not None and age < BURST_WINDOW_S:
            out.append(float(t))
    return out


def _budget_left(ctx: Ctx, rec: dict[str, Any]) -> bool:
    return len(_burst_reads(ctx, rec)) < BURST_BUDGET


def _skip(ctx: Ctx, state: str, trigger: str, change: dict[str, Any]) -> None:
    """A move or burst read the spent budget does not make: counted (`ghreads` `skipped`),
    once per move (`skipped_main`) or per burst, recorded in the read record"""
    k = _final_key(ctx)
    qs.store(ctx.conn, k, {**(qs.get(ctx.conn, k) or {}), **change})
    ghreads.note(ctx.conn, state, trigger, True, ctx.now, skipped=True)


def _final_due(ctx: Ctx, state: str, number: int, *, main: str | None,
               head: str | None) -> str | None:
    """Why the PR to the default branch is read now (the trigger), or None: not now.

    A failed read is retried once its back-off passed (`_final_view`). Otherwise it is read
    when the order entered `state` from another state since the last read (or none was made
    in it), when this supervisor process has not read it yet (a restart never assumes nothing
    changed), when the wall clock went back past the last read, when the fetched default
    branch moved since the last read (a merge always moves it; in `ready_for_main` at most one
    such read per `MOVE_GAP_S`, then a burst at `BURST_S` after it, which a new move
    restarts; both within `BURST_BUDGET` per `BURST_WINDOW_S`, `_skip` beyond it), in
    `finishing` when the integration branch head moved (the cluster pushed),
    when a client command arrived for the order (`_signalled`), in `finishing` whenever the
    last read found neither pending CI nor a `ci_timeout` pause (every tick, as before), and
    once the state's interval elapsed"""
    rec = qs.get(ctx.conn, _final_key(ctx)) or {}
    fails = int(rec.get("fails") or 0)
    if fails:
        wait = float(rec.get("retry_at") or 0.0) - ctx.now
        # a retry further off than any back-off can be: the clock went back, retry now
        if 0 < wait <= _interval(ctx, state, rec):
            return None
    if (rec.get("state") != state or rec.get("pr") != number
            or rec.get("entered") != _entered_at(ctx, state) or rec.get("at") is None):
        return "entered"
    if rec.get("run") != RUN:
        return "restart"
    since_read = _ago(ctx, rec["at"])
    if since_read is None:
        return "clock"
    moved = main is not None and rec.get("main") != main
    if moved and state != "ready_for_main":
        return "default-branch-moved"
    if moved and _budget_left(ctx, rec):
        if not _move_gap_ok(ctx, rec):
            return None  # read once the gap passed; `_ready_step` holds the re-sync till then
        return "default-branch-moved"
    if moved and rec.get("skipped_main") != main:  # spent: the interval reads it
        _skip(ctx, state, "default-branch-moved", {"skipped_main": main, "burst": None})
    if state == "finishing" and head != rec.get("head"):
        return "head-moved"
    if _signalled(ctx, float(rec["at"])):
        return "signal"
    if state == "finishing" and not rec.get("pending"):
        return "not-pending"
    burst = rec.get("burst") or {}
    n = int(burst.get("n") or 0)
    if state == "ready_for_main" and burst and n < len(BURST_S) and _move_gap_ok(ctx, rec):
        age = _ago(ctx, burst.get("at"))
        if age is None or age >= BURST_S[n]:
            if _budget_left(ctx, rec):
                return "burst"
            _skip(ctx, state, "burst", {"burst": None})  # the rest of the burst too
    if since_read >= _interval(ctx, state, rec):
        return "interval"
    return None


def _counted_view(ctx: Ctx, state: str, trigger: str, number: int,
                  fields: str) -> dict[str, Any]:
    """`gh pr view`, counted (`ghreads`) as a read or a failed one; a failure is raised"""
    try:
        view = ghcmd.view(ctx.repo, number, fields)
    except Exception:
        ghreads.note(ctx.conn, state, trigger, False, ctx.now)
        raise
    ghreads.note(ctx.conn, state, trigger, True, ctx.now)
    return view


def _read_failed(ctx: Ctx, state: str, number: int, error: str) -> None:
    """Record a failed read: the count (capped), the retry's time (`_backoff`), since when it
    fails; once it has failed for `READ_FAIL_REPORT_S` in a row, one `final_read_failing`
    event (and `cluster doctor`'s problem line until a read answers). What the last answered
    read saw is kept, so the trigger that asked for this read fires again"""
    k = _final_key(ctx)
    rec = qs.get(ctx.conn, k) or {}
    fails = min(int(rec.get("fails") or 0) + 1, FAILS_CAP)
    since = rec.get("failing_since")
    if since is None or _ago(ctx, since) is None:
        since = ctx.now
    rec = {**rec, "fails": fails, "failing_since": since, "error": error[:300],
           "retry_at": ctx.now + _backoff(fails, _interval(ctx, state, rec))}
    report = not rec.get("reported") and ctx.now - float(since) >= READ_FAIL_REPORT_S
    with db.write(ctx.conn):
        if report:
            rec["reported"] = True
            events.append_for_order(ctx.conn, "final_read_failing", ctx.order_id, ts=ctx.now,
                                    pr=number, state=state, since=since, fails=fails,
                                    error=error[:300])
        qs.put(ctx.conn, k, rec)


def _final_view(ctx: Ctx, state: str, number: int, *, fields: str = ghcmd.PR_FIELDS,
                first: bool = False) -> dict[str, Any] | None:
    """The PR read now if `_final_due` (or `first`: a PR just created or adopted) says so,
    else None. The record is written only by a read that answered; a failed one (any
    exception, not only `gh`'s) is recorded by `_read_failed` and goes up to `tick`'s
    handling as a `GhError` (`queue_error`, the lead told once), never past it"""
    main = qs.rev(ctx, qs.default_ref(ctx))
    head = qs.rev(ctx, qs.cluster_ref(ctx))
    trigger = _final_due(ctx, state, number, main=main, head=head) or (
        "entered" if first else None)
    if trigger is None:
        return None
    k = _final_key(ctx)
    try:
        view = _counted_view(ctx, state, trigger, number, fields)
    except Exception as exc:
        _read_failed(ctx, state, number, str(exc))
        if isinstance(exc, ghcmd.GhError):
            raise
        raise ghcmd.GhError(["pr", "view", str(number)], 1, "",
                            f"reading the PR failed: {type(exc).__name__}: {exc}") from exc
    if not ghcmd.same_repo(ctx.repo, view):
        _drop_foreign_main_pr(ctx, state, number)
        return None
    rec = qs.get(ctx.conn, k) or {}
    entered = _entered_at(ctx, state)
    same = (rec.get("state") == state and rec.get("pr") == number
            and rec.get("entered") == entered and rec.get("since") is not None)
    since = rec["since"] if same else (ctx.now if entered is None else entered)
    if _ago(ctx, since) is None:
        since = ctx.now  # the clock went back past the state's start: count from now
    burst, moved_at = (rec.get("burst") if same else None), (rec.get("moved_at") if same else None)
    spent = _burst_reads(ctx, rec)
    if trigger in ("default-branch-moved", "burst") and state == "ready_for_main":
        spent.append(ctx.now)
    if trigger == "default-branch-moved" and state == "ready_for_main":
        burst, moved_at = {"at": ctx.now, "n": 0}, ctx.now  # a new move restarts the burst
    elif trigger == "burst" and burst:
        age = _ago(ctx, burst.get("at"))
        n = len(BURST_S) if age is None else sum(1 for b in BURST_S if age >= b)
        burst, moved_at = {**burst, "n": max(n, int(burst.get("n") or 0) + 1)}, ctx.now
    qs.store(ctx.conn, k, {
        "run": RUN, "state": state, "pr": number, "entered": entered, "since": since,
        "at": ctx.now, "main": main, "head": head, "pending": False, "detail": None,
        "burst": burst, "moved_at": moved_at, "burst_reads": spent})
    return view


def _read_owed(ctx: Ctx) -> bool:
    """The last read failed and its retry waits out its back-off: the order waits too (as it
    did when every tick's failed read stopped the step), told why"""
    rec = qs.get(ctx.conn, _final_key(ctx)) or {}
    if not int(rec.get("fails") or 0):
        return False
    due = float(rec.get("retry_at") or ctx.now)
    ctx.wait(ctx.order_id, f"reading the PR to {ctx.default_branch} failed "
             f"{rec['fails']} time(s); retrying in {max(0, int(due - ctx.now))} s")
    return True


def _move_unread(ctx: Ctx, main: str | None) -> bool:
    """The default branch moved since the last answered read, which waits out `MOVE_GAP_S`:
    nothing acts on the move until the PR is read (it may be the user's merge)"""
    rec = qs.get(ctx.conn, _final_key(ctx)) or {}
    if not rec or main is None or rec.get("main") == main:
        return False
    ctx.wait(ctx.order_id, f"{ctx.default_branch} moved; reading the PR to it within "
             f"{int(MOVE_GAP_S)} s")
    return True


def _final_pending(ctx: Ctx, detail: str) -> None:
    """The read found CI pending (or a `ci_timeout` pause): `finishing` reads again only per
    `finish_poll_s`, a head move or a signal; the wait shown meanwhile is this one"""
    k = _final_key(ctx)
    rec = qs.get(ctx.conn, k)
    if rec and rec.get("state") == "finishing":
        qs.store(ctx.conn, k, {**rec, "pending": True, "detail": detail})


def _drop_foreign_main_pr(ctx: Ctx, state: str, number: int) -> None:
    """The recorded PR to the default branch has its head outside the repository (a fork's
    same-named branch, adopted before `ghcmd.list_prs` left those out): forget it, never act
    on its state, and from `ready_for_main` go back to `finishing`, which opens the cluster's
    own PR"""
    with db.write(ctx.conn):
        order = ctx.order()
        if order["main_pr"] is None or int(order["main_pr"]) != number:
            return
        ctx.conn.execute("UPDATE orders SET main_pr = NULL, updated_at = ? WHERE order_id = ?",
                         (ctx.now, ctx.order_id))
        qs.put(ctx.conn, _final_key(ctx), None)
        if state == "ready_for_main" and order["state"] == "ready_for_main":
            machines.move_order(ctx.conn, ctx.order_id, "ready_for_main", "finishing",
                                reason="foreign_pr", now=ctx.now)
    ctx.did(f"PR #{number}: its head is not a branch of {ctx.repo}; not the cluster's PR")


def _main_pr_settled(ctx: Ctx, view: dict[str, Any] | None = None) -> bool:
    """The user merged or closed the PR to the default branch: record it; True if so. A PR
    whose head is not a branch of the repository settles nothing"""
    order = ctx.order()
    number = int(order["main_pr"])
    view = view or ghcmd.view(ctx.repo, number, "number,state,url,mergeCommit,headRefOid")
    if not ghcmd.same_repo(ctx.repo, view):
        return False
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
        qs.put(ctx.conn, qs.key(ctx.order_id, "resync_at"), None)
    if to == "merged":
        mainsync.request_project_sync(ctx.conn, ctx.project, except_order=ctx.order_id,
                                      why=f"{ctx.order_id} merged", now=ctx.now)
    ctx.did(f"PR #{number} to {ctx.default_branch} {state.lower()}: order {to}")
    return True


def _ready_step(ctx: Ctx) -> None:
    """The PR is read from GitHub only when `_final_due` says so (the default branch moved,
    the order just entered the state or a supervisor restarted, a client command arrived, or
    the interval elapsed); the default branch's own watch (fetch, merge-tree) runs every tick"""
    view = _final_view(ctx, "ready_for_main", int(ctx.order()["main_pr"]),
                       fields=SETTLE_FIELDS)
    if ctx.order()["state"] != "ready_for_main":
        return  # not the cluster's PR (`_drop_foreign_main_pr`): back to `finishing`
    if view is not None and _main_pr_settled(ctx, view):
        return
    if view is None and _read_owed(ctx):
        return  # a moved default branch may be the user's merge: never re-synced unread
    if view is None and _move_unread(ctx, qs.rev(ctx, qs.default_ref(ctx))):
        return
    main_sha = qs.rev(ctx, qs.default_ref(ctx))
    cluster_sha = qs.rev(ctx, qs.cluster_ref(ctx))
    if not (main_sha and cluster_sha) or qs.contains(ctx, main_sha, cluster_sha):
        return
    last = qs.get(ctx.conn, qs.key(ctx.order_id, "resync_at"))
    conflicting = qs.clean_merge_tree(ctx, cluster_sha, main_sha) is None
    due_at = float(last or 0) + ctx.resync_interval_s
    if last is not None and ctx.now < due_at and not conflicting:
        ctx.wait(ctx.order_id, f"{ctx.default_branch} moved; re-syncing with "
                 f"{ctx.default_branch} in {int(due_at - ctx.now)} s")
        return
    with db.write(ctx.conn):
        machines.move_order(ctx.conn, ctx.order_id, "ready_for_main", "finishing",
                            reason="resync", now=ctx.now)
        qs.put(ctx.conn, qs.key(ctx.order_id, "resync_at"), ctx.now)
    ctx.wait(ctx.order_id, f"re-syncing with {ctx.default_branch}")
    ctx.did(f"{ctx.default_branch} moved: re-sync and re-verify"
            + (" (the PR conflicts)" if conflicting else ""))

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
