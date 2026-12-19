# cluster hook protocol 1
"""Workers outlive their merge; the lead reopens a merged task with its own worker (design 3.11)

A worker whose PR merged into the integration branch is not ended any more: its task is
`integrated`, and the worker **rests**. Its process is stopped (`claude stop`, the row's state
kept, `stopped_at` set), its worktree and local branch stay, and nothing wakes it: it is not
live work, never flagged stalled or nudged, never resumed by mail or after a pause, and it does
not hold up `complete` or the PR to the default branch (both look at tasks, and `integrated` is
settled). The order's end stops and removes it as every other session (cleanup).

`cluster task reopen <task_id> --text|--text-file` (the lead's, `request`) sends that same
worker back to its task when the client's feedback concerns code it wrote:

1. The verb, in its own write: the task must be the caller's, a `work` task, `integrated`, and
   its last worker session must be resumable (not `ended` or `lost`, not abandoned, started).
   Else `worker_gone`, naming the alternative: a new task. Then the task goes `integrated ->
   running` (reason `reopened`) on a NEW branch `work/<cluster>/<task>-r<n>` (`pr` cleared: the
   new PR becomes the task's), the request is recorded in `meta` (`queue/<task_id>/reopen`) and
   a `reopen` event (`phase: requested`) is appended. No session is started, so the order's
   session fuse is not touched. A lead's mail to the task is refused until the worker has the
   request, so nothing reaches it before the notice that the code moved.
2. The supervisor (`deliver`, its `reopen` stage), before the worker sees anything and under the
   order's queue lease (the clone's git is the queue's too): fetches, and builds the new branch
   in the worktree **by code**: from the current integration head when the old branch holds
   nothing unmerged, else the old tip with the integration head merged in. Tracked edits and
   untracked files left in the tree are removed and named (they belong to work that merged, and
   `git add -A` would carry them into the new PR). It rewrites the worker's settings file for the
   new branch, mails it what moved (the files changed on the integration branch since its PR
   merged, the rule to re-read before trusting memory) with the request, and resumes the same
   session id (`sessions.send`, a guarded resume). `phase: resumed`.
3. The worker pushes the new branch (a plain push: the name is new), opens a new PR and calls
   `cluster delivered`; the PR goes through CI, review and the queue like any other, and a failed
   review repairs with the same worker. `phase: delivered` with the new PR number; its merge
   settles the reopen (`done`).

Never a silent fresh session. A worker lost or abandoned before its reopen's PR is delivered,
a resume refused or forked, or `ATTEMPTS` failed tries give the reopen up (`fail`, `phase:
failed`, error `worker_gone` when the worker is gone): the task goes back to `integrated` on its
merged PR and branch, the mail still queued for the worker is withdrawn, and the lead is told,
with its original request, to create a new task instead. `cluster task cancel` on a reopened
task cancels the reopen the same way (`phase: cancelled`), never the merged work. A new PR the
reopen already delivered is closed by the queue.
"""

import sqlite3
from pathlib import Path
from typing import Any

from . import (
    CONTRACT,
    db,
    events,
    integrity,
    layout,
    machines,
    orderwait,
    questions,
    sessions,
    worktrees,
)
from . import queuestate as qs
from .errors import VerbError

#: Characters the lead's reopen text may hold (it travels as the resume's argument)
MAX_TEXT = 32 * 1024
#: Files of the integration branch's change list quoted to the worker
MAX_FILES = 100
#: Failed resumes (or refreshes) before the reopen is given up and the lead told
ATTEMPTS = 3
#: The queue lease a refresh holds while it works in the clone
LEASE_S = 300.0
#: Reopen phases on the `reopen` event
PHASES = ("requested", "resumed", "delivered", "failed", "cancelled")
#: Record states in which the worker has not been handed the request yet
AWAITING = ("requested", "mailed")
#: Record states of a reopen under way (its new PR not merged yet)
LIVE = ("requested", "mailed", "resumed", "delivered")
NEW_TASK_HINT = ("create a new task with `cluster task new` and brief it with what changed "
                 "and where")
#: Characters of the original request quoted back to the lead when a reopen is given up
QUOTE = 4000


def key(task_id: str) -> str:
    return qs.key(task_id, "reopen")


def record(conn: sqlite3.Connection, task_id: str) -> dict[str, Any] | None:
    rec = qs.get(conn, key(task_id))
    return dict(rec) if rec else None


def awaiting(conn: sqlite3.Connection, task_id: str) -> bool:
    """A reopen was asked for and its worker has not been resumed with it yet"""
    rec = record(conn, task_id)
    return bool(rec) and rec.get("state") in AWAITING


def live(conn: sqlite3.Connection, task_id: str) -> bool:
    """A reopen is under way: asked for, and its new PR not merged yet"""
    rec = record(conn, task_id)
    return bool(rec) and rec.get("state") in LIVE


def before_delivery(conn: sqlite3.Connection, task_id: str) -> bool:
    """A reopen under way whose new PR is not delivered yet: its worker's loss gives it up"""
    rec = record(conn, task_id)
    return bool(rec) and rec.get("state") in (*AWAITING, "resumed")


def resting(conn: sqlite3.Connection, session: sqlite3.Row) -> bool:
    """A worker kept for a reopen: its task is `integrated`, or its reopen is not handed to it
    yet (until then only `deliver` may wake it, after the refresh)"""
    if session["role"] != "worker" or not session["task_id"]:
        return False
    t = conn.execute("SELECT state FROM tasks WHERE task_id = ?",
                     (session["task_id"],)).fetchone()
    if t is None:
        return False
    return t["state"] == "integrated" or awaiting(conn, session["task_id"])


def worker_of(conn: sqlite3.Connection, task_id: str) -> sqlite3.Row | None:
    """The task's latest worker session, whatever its state"""
    return conn.execute("SELECT * FROM sessions WHERE task_id = ? AND role = 'worker'"
                        " ORDER BY created_at DESC, rowid DESC LIMIT 1", (task_id,)).fetchone()


def resumable(row: sqlite3.Row | None) -> bool:
    return (row is not None and row["state"] not in sessions.TERMINAL
            and row["respawns"] != sessions.ABANDONED and bool(row["claude_session_id"]))


def needs_rest(conn: sqlite3.Connection, task: sqlite3.Row) -> bool:
    """An integrated task has a session to end (anything but a `work` task's worker), or a
    worker whose turn ended and whose process still runs"""
    for s in conn.execute("SELECT * FROM sessions WHERE task_id = ? AND role IN ('worker',"
                          " 'integrator') AND state IN ('spawning', 'working', 'idle', 'parked')",
                          (task["task_id"],)).fetchall():
        if s["role"] != "worker" or task["kind"] != "work":
            return True
        if s["state"] in ("idle", "parked") and s["short_id"] and s["stopped_at"] is None:
            return True
    return False


def tasks_of_active(conn: sqlite3.Connection, states: tuple[str, ...]) -> list[str]:
    """Task ids of orders in `states` that have a reopen record (the supervisor's scan: ended
    orders are never looked at again)"""
    marks = ",".join("?" * len(states))
    rows = conn.execute(
        f"SELECT t.task_id FROM tasks t JOIN orders o ON o.order_id = t.order_id WHERE"
        f" o.state IN ({marks}) AND t.kind = 'work' AND EXISTS (SELECT 1 FROM meta m WHERE"
        f" m.key = 'queue/' || t.task_id || '/reopen') ORDER BY t.created_at, t.rowid",
        states).fetchall()
    return [r["task_id"] for r in rows]


def forget_order(conn: sqlite3.Connection, order_id: str) -> int:
    """Inside the caller's write, at the order's cleanup: its tasks' reopen records go (and
    their idle notices, `task_idle_stall`); the count is of reopen records"""
    db.require_write(conn)
    cur = conn.execute("DELETE FROM meta WHERE key IN (SELECT 'queue/' || task_id || '/reopen'"
                       " FROM tasks WHERE order_id = ?)", (order_id,))
    conn.execute("DELETE FROM meta WHERE key IN (SELECT 'queue/' || task_id || '/idle'"
                 " FROM tasks WHERE order_id = ?)", (order_id,))
    return cur.rowcount


def prs_to_close(conn: sqlite3.Connection, order_id: str) -> list[tuple[str, int]]:
    """(task id, PR) of reopens given up or cancelled after their new PR was delivered: the
    queue closes each once (`_close_cancelled`)"""
    out = []
    for r in conn.execute("SELECT task_id FROM tasks WHERE order_id = ? AND kind = 'work'",
                          (order_id,)).fetchall():
        rec = record(conn, r["task_id"])
        if rec and rec.get("state") in ("failed", "cancelled") and rec.get("close_pr"):
            out.append((r["task_id"], int(rec["close_pr"])))
    return out


# -- the lead's verbs --------------------------------------------------------------------------


def request(conn: sqlite3.Connection, order: sqlite3.Row, task: sqlite3.Row, text: str,
            now: float) -> dict[str, Any]:
    """`cluster task reopen`, inside the verb's write, the caller already the order's lead and
    the order `running` (`lead_verbs.task_reopen`)"""
    tid = task["task_id"]
    text = text.strip()
    if not text or len(text) > MAX_TEXT:
        raise VerbError("bad_args", detail=f"the reopen text is 1..{MAX_TEXT} characters")
    if task["kind"] != "work" or task["state"] != "integrated":
        raise VerbError("invalid_state", task_id=tid, state=task["state"],
                        detail="only a merged (`integrated`) work task is reopened; a running "
                        "one is corrected with `cluster task send`")
    w = worker_of(conn, tid)
    if not resumable(w):
        raise VerbError(
            "worker_gone", task_id=tid, session_id=w["session_id"] if w else None,
            state=(w["state"] if w else None),
            detail=(f"task {tid} has no worker that can be resumed ("
                    + (f"its worker {w['session_id']} is "
                       + ("abandoned" if w["respawns"] == sessions.ABANDONED else w["state"])
                       if w else "it never had one")
                    + f"): {NEW_TASK_HINT}"))
    assert w is not None
    integrity.verify_task(conn, task, session_id=w["session_id"])
    integrity.validate_task_branch(
        task["branch"], order["cluster_id"], tid, order["default_branch"],
        conn=conn, order_id=order["order_id"], session_id=w["session_id"])
    integrity.verify_session(conn, w)
    prior = record(conn, tid) or {}
    n = int(prior.get("n") or 0) + 1
    try:
        branch = layout.reopen_branch(order["cluster_id"], tid, n, order["default_branch"])
    except ValueError as exc:
        raise VerbError("invalid_state", task_id=tid, detail=f"no reopen branch: {exc}") from None
    old = task["pr"]
    pr = conn.execute("SELECT merge_sha, head_sha FROM prs WHERE order_id = ? AND number = ?",
                      (order["order_id"], old)).fetchone() if old is not None else None
    new_seal = integrity.task_seal(tid, order["order_id"], branch)
    machines.move_task(conn, tid, "integrated", "running", reason="reopened",
                       sets={"pr": None, "delivered_at": None, "branch": branch, "seal": new_seal},
                       now=now)
    qs.put(conn, key(tid), {
        "n": n, "state": "requested", "session_id": w["session_id"], "text": text,
        "from_pr": old, "from_branch": task["branch"], "from_delivered_at": task["delivered_at"],
        "branch": branch, "merge_sha": pr["merge_sha"] if pr else None,
        "head_sha": pr["head_sha"] if pr else None, "at": now, "attempts": 0})
    events.append_for_order(conn, "reopen", order["order_id"], ts=now, phase="requested",
                            task_id=tid, session_id=w["session_id"], reopens=n, from_pr=old,
                            branch=branch, chars=len(text))
    return {"ok": True, "contract": CONTRACT, "task_id": tid, "state": "running",
            "session_id": w["session_id"], "reopens": n, "from_pr": old, "branch": branch,
            "next": "the supervisor refreshes its worktree onto the integration branch, mails it "
                    "your text with the files changed since its PR merged, and resumes it; its "
                    "new PR comes back through the queue"}


def cancel(conn: sqlite3.Connection, task_id: str, now: float) -> dict[str, Any]:
    """`cluster task cancel` on a reopened task, inside the verb's write: the reopen is
    cancelled, never the merged work. The task is `integrated` again on its merged PR"""
    rec = record(conn, task_id)
    assert rec is not None and rec.get("state") in LIVE
    _revert(conn, task_id, rec, "cancelled", "cancelled by the lead", now)
    return {"ok": True, "contract": CONTRACT, "task_id": task_id, "state": "integrated",
            "pr": rec.get("from_pr"), "reopen": "cancelled",
            "next": "the reopen is cancelled; the merged work and its PR stay as they were"
                    + (f"; its new PR #{rec['pr']} is closed" if rec.get("pr") else "")}


# -- giving a reopen up ------------------------------------------------------------------------


def _revert(conn: sqlite3.Connection, task_id: str, rec: dict[str, Any], phase: str, why: str,
            now: float, error: str | None = None) -> None:
    """Inside the caller's write: the task back to `integrated` on its merged PR and branch,
    the worker's undelivered mail withdrawn, a new PR marked for closing, the worker's process
    marked for stopping, `phase` recorded and appended"""
    db.require_write(conn)
    t = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
    from_branch = rec.get("from_branch")
    if from_branch is not None:
        o = conn.execute("SELECT cluster_id, default_branch FROM orders WHERE order_id = ?",
                         (t["order_id"],)).fetchone()
        if o is not None:
            from_branch = integrity.validate_task_branch(
                from_branch, o["cluster_id"], task_id, o["default_branch"],
                conn=conn, order_id=t["order_id"])
    restore = {"pr": rec.get("from_pr"), "branch": from_branch,
               "delivered_at": rec.get("from_delivered_at"),
               "seal": integrity.task_seal(task_id, t["order_id"], from_branch)}
    state = t["state"]
    if state == "asking":
        questions.withdraw_for_task(conn, task_id, "task_ended", now)
        back = t["asked_from"] or "running"
        machines.move_task(conn, task_id, "asking", back, reason=f"reopen_{phase}", now=now)
        state = back
    if state == "repair":
        machines.move_task(conn, task_id, "repair", "in_queue", reason=f"reopen_{phase}",
                           now=now)
        state = "in_queue"
    if state in ("running", "in_queue"):
        machines.move_task(conn, task_id, state, "integrated", reason=f"reopen_{phase}",
                           sets=restore, now=now)
    sid = rec.get("session_id")
    withdrawn = [m["id"] for m in conn.execute(
        "SELECT id FROM messages WHERE to_session_id = ? AND delivered_at IS NULL",
        (sid,)).fetchall()]
    conn.executemany("UPDATE messages SET delivered_at = ?, via = 'withdrawn' WHERE id = ?"
                     " AND delivered_at IS NULL", [(now, m) for m in withdrawn])
    w = conn.execute("SELECT * FROM sessions WHERE session_id = ?", (sid,)).fetchone()
    stop = bool(w is not None and w["state"] in ("spawning", "working", "idle", "parked")
                and w["short_id"] and w["stopped_at"] is None)
    drop = rec.get("branch") if rec.get("branch") != rec.get("from_branch") else None
    qs.put(conn, key(task_id), {**rec, "state": phase, "why": why, "ended_at": now,
                                "close_pr": rec.get("pr"), "stop": stop, "drop": drop,
                                "withdrawn": len(withdrawn)})
    fields: dict[str, Any] = {"reason": why}
    if error:
        fields["error"] = error
    if rec.get("pr"):
        fields["pr"] = rec["pr"]
    events.append_for_order(conn, "reopen", t["order_id"], ts=now, phase=phase,
                            task_id=task_id, session_id=sid, reopens=rec.get("n"),
                            from_pr=rec.get("from_pr"), **fields)


def fail(conn: sqlite3.Connection, task_id: str, why: str, now: float, *,
         gone: bool = False) -> dict[str, Any]:
    """Outside any write (it takes its own): the reopen is given up (`phase: failed`; error
    `worker_gone` when its worker is gone). The task is `integrated` again on its merged PR, and
    the lead is told, with its request, to create a new task"""
    with db.write(conn):
        rec = record(conn, task_id)
        t = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        if rec is None or rec.get("state") not in LIVE or t is None:
            return {"skipped": True}
        error = "worker_gone" if gone else None
        _revert(conn, task_id, rec, "failed", why, now, error=error)
        text = str(rec.get("text") or "")
        quoted = text if len(text) <= QUOTE else text[:QUOTE] + " [...]"
        closing = (f" Its new PR #{rec['pr']} is closed." if rec.get("pr") else "")
        qs.tell(conn, t["order_id"],
                f"Reopen of task {task_id} failed{' (worker_gone)' if gone else ''}: {why}. "
                f"The task is `integrated` again on its merged PR #{rec.get('from_pr')}; nothing "
                f"was started in its place.{closing} To act on the feedback, {NEW_TASK_HINT}. "
                f"Your reopen request was:\n\n{quoted}", now)
    return {"failed": why, **({"error": error} if error else {})}


def merged(conn: sqlite3.Connection, task_id: str, pr: int, now: float) -> None:
    """Inside the queue's write: the reopen's new PR merged, the reopen is settled"""
    rec = record(conn, task_id)
    if rec is not None and rec.get("state") in LIVE:
        qs.put(conn, key(task_id), {**rec, "state": "done", "merged_pr": pr, "ended_at": now})


# -- the supervisor's side ---------------------------------------------------------------------


def _short(sha: str | None) -> str:
    return (sha or "")[:10]


def refresh(conn: sqlite3.Connection, order: sqlite3.Row, task: sqlite3.Row,
            rec: dict[str, Any], *, home: Path | None = None,
            config: Path | None = None) -> dict[str, Any]:
    """Build the reopen's branch in the task's worktree, by code: fetch; with nothing unmerged
    on the old branch, the new branch at the integration head; else at the old tip with the
    integration head merged in (a conflict: aborted, the new branch at the integration head,
    the old tip named). Tracked edits and untracked files are removed first (ignored ones are
    left: build caches). Returns {head, files (changed on the integration branch since the PR
    merged, or None), discarded, removed (untracked), kept_tip, branch, integration}"""
    cid, tid = order["cluster_id"], task["task_id"]
    integrity.verify_task(conn, task, home=home)
    branch = integrity.validate_task_branch(
        task["branch"], cid, tid, order["default_branch"],
        conn=conn, order_id=order["order_id"], allow_none=False)
    clone = layout.clone_dir(cid, home)
    integ_branch = layout.cluster_branch(cid, order["default_branch"])
    integrity.check_branch_ref_safe(clone, branch, conn=conn,
                                    order_id=order["order_id"], task_id=tid)
    qs.git("fetch", "-q", "--prune", "origin", cwd=clone, timeout=qs.GIT_REMOTE_TIMEOUT_S)
    integ = f"refs/remotes/origin/{integ_branch}"
    wt = layout.task_worktree(cid, tid, home)
    if not wt.is_dir():
        worktrees.add_task_worktree(conn, order["order_id"], tid, config=config, home=home)
    tip = qs.git("rev-parse", "-q", "--verify", "HEAD", cwd=wt, check=False).stdout.strip() or None
    discarded = [line[3:] for line in qs.git("status", "--porcelain", "--untracked-files=no",
                                            cwd=wt).stdout.splitlines() if line.strip()]
    qs.git("reset", "-q", "--hard", cwd=wt)
    removed = [line.removeprefix("Removing ").strip()
               for line in qs.git("clean", "-fd", cwd=wt).stdout.splitlines()
               if line.startswith("Removing ")]

    def under(sha: str | None, ref: str | None) -> bool:
        return bool(sha and ref) and qs.git("merge-base", "--is-ancestor", str(sha), str(ref),
                                            cwd=wt, check=False).returncode == 0

    # the new branch starts at the integration head, always: nothing unmerged is carried
    # forward (not the old branch's extra commits, not a cancelled or failed reopen's work);
    # what is left behind is named to the worker
    landed = tip is None or under(tip, integ) or under(tip, rec.get("head_sha"))
    kept_tip = None if landed else tip
    integrity.check_branch_ref_safe(wt, branch, conn=conn,
                                    order_id=order["order_id"], task_id=tid)
    qs.git("checkout", "-q", "--force", "--no-track", "-B", branch, integ, cwd=wt)
    base = layout.task_branch(cid, tid, order["default_branch"])
    for old in qs.git("for-each-ref", "--format=%(refname:short)", f"refs/heads/{base}-r*",
                      cwd=clone).stdout.split():
        if old != branch:  # an earlier reopen's branch, given up or merged
            qs.git("branch", "-q", "-D", old, cwd=clone, check=False)
    stale = [line.split("\t", 1)[1] for line in qs.git(
        "ls-remote", "--heads", "origin", f"refs/heads/{base}-r*", cwd=clone,
        timeout=qs.GIT_REMOTE_TIMEOUT_S).stdout.splitlines() if "\t" in line]
    stale = [ref for ref in stale if ref != f"refs/heads/{branch}"]
    if stale:  # a given-up reopen's branch its own drop did not reach
        from . import prepush

        prepush.supervisor_push(clone, "-q", "origin", "--delete", *stale, home=home)
    head = qs.out("rev-parse", "HEAD", cwd=wt)
    since = rec.get("merge_sha") or rec.get("head_sha")
    files: list[str] | None = None
    if since:
        p = qs.git("diff", "--name-only", str(since), integ, cwd=clone, check=False)
        if p.returncode == 0:
            files = [f for f in p.stdout.splitlines() if f.strip()]
    return {"head": head, "files": files, "discarded": discarded, "removed": removed,
            "kept_tip": kept_tip, "branch": branch, "integration": integ_branch}


def compose(task: sqlite3.Row, rec: dict[str, Any], done: dict[str, Any]) -> str:
    """The mail that reopens the task: what moved, the rule to re-read, then the request"""
    integ, branch, files = done["integration"], done["branch"], done["files"]
    old = rec.get("from_pr")
    lines = [f"Task {task['task_id']} is reopened (reopen {rec.get('n')}): your PR #{old} merged "
             f"into {integ}, and the lead sends you back to it with the request below.", "",
             f"The code has moved since you last looked. Your worktree is now on a NEW branch, "
             f"{branch}, at the current head of {integ} ({_short(done['head'])}): it holds "
             "your merged work and everything merged after it."]
    if files is None:
        lines.append(f"The files changed on {integ} since your PR merged could not be listed: "
                     f"run `git log --stat` to see what moved.")
    elif not files:
        lines.append(f"No file changed on {integ} since your PR merged.")
    else:
        lines.append(f"Files changed on {integ} since your PR merged ({len(files)}):")
        lines += [f"- {f}" for f in files[:MAX_FILES]]
        if len(files) > MAX_FILES:
            lines.append(f"- ... and {len(files) - MAX_FILES} more (`git diff --stat "
                         f"{_short(rec.get('merge_sha'))} HEAD`)")
    lines.append("Re-read every file you touch from disk now; do not trust what you remember "
                 "of it.")
    if done["discarded"]:
        lines.append("Uncommitted edits left in your worktree were discarded: "
                     + ", ".join(done["discarded"][:20]) + ".")
    if done.get("removed"):
        lines.append("Untracked files left in your worktree were removed (they were never in "
                     "your merged PR): " + ", ".join(done["removed"][:20]) + ".")
    if done["kept_tip"]:
        lines.append(f"Your worktree held commits that never merged (tip "
                     f"{_short(done['kept_tip'])}: past your merged PR, or an earlier reopen that "
                     f"was given up); they are NOT on the new branch and are not part of this "
                     f"request (`git show {_short(done['kept_tip'])}` only if the lead's request "
                     f"asks for them).")
    lines += ["", f"Then do what the lead asks, run the affected tests, push the new branch "
              f"(`git push origin HEAD:{branch}`), open a NEW PR from {branch} into {integ} "
              f"(PR #{old} is merged and takes nothing more) and `cluster delivered --pr <its "
              f"number>`.", "", "The lead's request:", str(rec.get("text") or "")]
    return "\n".join(lines)


def deliver(conn: sqlite3.Connection, task_id: str, *, now: float, cluster_bin: str = "cluster",
            env: Any = None, config: Path | None = None,
            home: Path | None = None) -> dict[str, Any] | None:
    """Hand one asked-for reopen to its worker: refresh, mail, resume (the supervisor's `reopen`
    stage). An environment failure (`sessions.UsageLimit`, ...) is raised for the caller to
    record for the order; any other failed try counts, and `ATTEMPTS` of them give it up. The
    queue holding the order's lease is not a try: the refresh waits for the next tick"""
    rec = record(conn, task_id)
    if rec is None or rec.get("state") not in AWAITING:
        return None
    task = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
    order = conn.execute("SELECT * FROM orders WHERE order_id = ?",
                         (task["order_id"],)).fetchone()
    sid = str(rec["session_id"])
    w = conn.execute("SELECT * FROM sessions WHERE session_id = ?", (sid,)).fetchone()
    if not resumable(w):
        state = "gone" if w is None else (
            "abandoned" if w["respawns"] == sessions.ABANDONED else w["state"])
        return fail(conn, task_id, f"its worker session {sid} is {state} and cannot be resumed",
                    now, gone=True)
    if task["state"] != "running":
        return fail(conn, task_id, f"the task left `running` ({task['state']}) before its "
                    "worker was resumed", now)
    assert w is not None
    integrity.verify_task(conn, task, home=home, session_id=sid)
    integrity.validate_task_branch(
        task["branch"], order["cluster_id"], task_id, order["default_branch"],
        conn=conn, order_id=order["order_id"], session_id=sid, allow_none=False)
    integrity.verify_session(conn, w, home=home)
    if rec["state"] == "requested":
        owner = f"reopen/{task_id}"
        if not qs.claim(conn, order["order_id"], owner, now, lease=LEASE_S):
            return {"waiting": "the merge queue holds the clone"}
        try:
            done = refresh(conn, order, task, rec, home=home, config=config)
        except integrity.StoreIntegrityError:
            raise
        except Exception as exc:  # git or a worktree refusal: counted, retried, then given up
            return _count(conn, task_id, rec, f"refresh failed: {str(exc)[:200]}", now)
        finally:
            qs.release(conn, order["order_id"], owner)
        body = compose(task, rec, done)
        with db.write(conn):
            qs.tell(conn, order["order_id"], body, now, to=sid)
            rec = {**rec, "state": "mailed", "head": done["head"],
                   "files_changed": None if done["files"] is None else len(done["files"])}
            qs.put(conn, key(task_id), rec)
    try:
        sessions.recompose(conn, sid, cluster_bin=cluster_bin, env=env, home=home)  # the new branch
        sessions.send(conn, sid, cluster_bin=cluster_bin, env=env, config=config, home=home,
                      states=sessions.REOPEN_STATES)
    except integrity.StoreIntegrityError:
        raise
    except (sessions.ResumeRefused, sessions.ResumeForked) as exc:
        return fail(conn, task_id, f"its worker session {sid} could not be resumed ({exc.error})",
                    now, gone=True)
    except (sessions.UsageLimit, sessions.AuthFailed, sessions.CliMissing):
        raise
    except (VerbError, OSError) as exc:  # busy, a stop that failed, a CLI error: try again
        if getattr(exc, "error", None) in PRE_SESSION_PAUSES:
            raise  # the holder's check paused the order: no reopen attempt spent
        return _count(conn, task_id, rec, f"resume failed: {getattr(exc, 'error', exc)}", now)
    with db.write(conn):
        rec = {**rec, "state": "resumed", "resumed_at": now}
        qs.put(conn, key(task_id), rec)
        events.append_for_order(conn, "reopen", order["order_id"], ts=now, phase="resumed",
                                task_id=task_id, session_id=sid, reopens=rec.get("n"),
                                from_pr=rec.get("from_pr"), branch=rec.get("branch"),
                                head_sha=rec.get("head"), files_changed=rec.get("files_changed"))
    return {"resumed": sid, "reopens": rec.get("n")}


#: Pre-session vendor gate pauses that halt a start or resume before any turn runs: never burn
#: a role's respawn (`adapter.UNCOUNTED_LOSSES`) or a reopen attempt (`deliver`)
PRE_SESSION_PAUSES = ("agy_unverified", "agy_subcluster_unverified", "codex_unverified",
                      "codex_catalog_missing", "codex_still_running", "codex_tree_tampered")
#: The reason on the `stalled` event of a reopen whose worker went idle with nothing new
IDLE_REASON = "reopen_idle"
#: Seconds a resumed reopen's worker may sit idle with no new commit before the lead is told
IDLE_S = 15 * 60.0


def idle_stall(conn: sqlite3.Connection, task_id: str, *, now: float, after_s: float = IDLE_S,
               home: Path | None = None) -> dict[str, Any] | None:
    """A reopen handed to its worker (`resumed`) whose worker ended its turn (`idle` or
    `parked`) at least `after_s` of unpaused time ago, counted from the latest of its turn's
    end, the reopen's resume and the order's last resume from a pause, while the reopen branch
    has no new commit (the worktree's HEAD is still the refreshed head): told to the lead once
    per reopen (cancel it, or send the worker the change wanted; for information, read the
    merged PR) with one `stalled` event (`reason: reopen_idle`). Never while the order is
    paused or held in place, nor while mail waits for the worker. Marks the record
    `idle_noticed_at`; nothing else moves. Once noticed, a new commit on the reopen branch
    marks it `idle_cleared_at` (no longer listed by `idle_stalls`). None when there is nothing
    to tell"""
    rec = record(conn, task_id)
    if rec is None or rec.get("state") != "resumed" or rec.get("idle_cleared_at") is not None:
        return None
    if rec.get("idle_noticed_at") is not None:
        _idle_cleared(conn, task_id, rec, now, home)
        return None
    sid = str(rec.get("session_id"))
    w = conn.execute("SELECT * FROM sessions WHERE session_id = ?", (sid,)).fetchone()
    if w is None or w["state"] not in ("idle", "parked") or w["last_turn_at"] is None:
        return None
    task = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
    if task is None or task["state"] != "running" or not rec.get("head"):
        return None
    order = conn.execute("SELECT * FROM orders WHERE order_id = ?",
                         (task["order_id"],)).fetchone()
    # idle since the latest of: its turn's end, the reopen's resume, the order's last resume
    idle_s = _idle_s(conn, order, sid, [float(w["last_turn_at"]),
                                        float(rec.get("resumed_at") or 0.0)], now)
    if idle_s is None or idle_s < after_s:
        return None
    if _tip(order["cluster_id"], task_id, home) != rec["head"]:
        return None  # commits on the reopen branch (or no worktree to tell): not idle
    minutes = int(idle_s // 60)
    with db.write(conn):
        cur = record(conn, task_id)
        if cur is None or cur.get("state") != "resumed" or cur.get("idle_noticed_at") is not None:
            return None
        qs.put(conn, key(task_id), {**cur, "idle_noticed_at": now})
        qs.tell(conn, order["order_id"],
                f"Reopen of task {task_id} is stalled: its worker {sid} has been idle for "
                f"{minutes} min and the reopen branch {rec.get('branch')} has no new commits. A "
                f"reopen is for a change to the code: send the worker the change you want "
                f"(`cluster task send {task_id} '<the change>'`) or cancel the reopen (`cluster "
                f"task cancel {task_id}`: the merged work stays). For information, read its "
                f"merged PR #{rec.get('from_pr')} and its diff yourself.", now)
        events.append_for_order(conn, "stalled", order["order_id"], ts=now, session_id=sid,
                                minutes=minutes, reason=IDLE_REASON, role="worker",
                                task_id=task_id, reopens=rec.get("n"),
                                branch=rec.get("branch"), from_pr=rec.get("from_pr"))
    return {"reopen_idle": sid, "minutes": minutes}


def _idle_s(conn: sqlite3.Connection, order: sqlite3.Row | None, sid: str,
            marks: list[float], now: float) -> float | None:
    """Unpaused seconds session `sid` has sat idle since the latest of `marks` and the order's
    last resume from a pause; None when nobody is expected to work (the order paused or held
    in place) or mail is on its way to the session (a resume's `RESUMED`, the lead's word).
    The one idle clock of `idle_stall` and `task_idle_stall`"""
    if order is None or order["state"] == "paused" or qs.get(
            conn, machines.HOLD_KEY.format(order_id=order["order_id"])) is not None:
        return None
    if conn.execute("SELECT 1 FROM messages WHERE order_id = ? AND to_session_id = ? AND"
                    " delivered_at IS NULL LIMIT 1", (order["order_id"], sid)).fetchone():
        return None
    since = max([*marks, orderwait.last_unpaused(conn, order["order_id"], now) or 0.0])
    return orderwait.unpaused(conn, order["order_id"], since, now)


#: The reason on the `stalled` event of a running task whose worker went idle with nothing
#: delivered, asked or waiting
WORKER_IDLE_REASON = "worker_idle"


def idle_key(task_id: str) -> str:
    return qs.key(task_id, "idle")


def _waits_on_answer(conn: sqlite3.Connection, sid: str) -> bool:
    """The session asked a question that is open, claimed, or answered but not delivered"""
    return conn.execute(
        "SELECT 1 FROM questions WHERE asker_session_id = ? AND (state IN ('open', 'claimed')"
        " OR (state = 'answered' AND answer_delivered_at IS NULL)) LIMIT 1",
        (sid,)).fetchone() is not None


def running_tasks(conn: sqlite3.Connection, states: tuple[str, ...]) -> list[str]:
    """Task ids `running` in orders in `states`, with no reopen under way (`idle_stall` covers
    those)"""
    marks = ",".join("?" * len(states))
    rows = conn.execute(
        f"SELECT t.task_id FROM tasks t JOIN orders o ON o.order_id = t.order_id WHERE"
        f" o.state IN ({marks}) AND t.state = 'running' ORDER BY t.created_at, t.rowid",
        states).fetchall()
    return [r["task_id"] for r in rows if not live(conn, r["task_id"])]


def _task_session(conn: sqlite3.Connection, task_id: str) -> sqlite3.Row | None:
    """The session that owns the task's turn, only when it is `idle`: its newest live worker,
    else (no live worker) its newest live integrator. None when any live session of the task
    is spawning, working or parked: a lingering idle integrator is never reported while the
    worker is busy, nor the other way round"""
    live_rows = conn.execute(
        "SELECT * FROM sessions WHERE task_id = ? AND role IN ('worker', 'integrator') AND"
        " state IN ('spawning', 'working', 'idle', 'parked') ORDER BY created_at DESC,"
        " rowid DESC", (task_id,)).fetchall()
    if any(s["state"] != "idle" for s in live_rows):
        return None
    owner = next((s for s in live_rows if s["role"] == "worker"), None) or next(
        iter(live_rows), None)
    return owner


def task_idle_stall(conn: sqlite3.Connection, task_id: str, *, now: float,
                    after_s: float = IDLE_S) -> dict[str, Any] | None:
    """A `running` task (no reopen under way) whose worker or integrator ended its turn
    (`idle`) at least `after_s` of unpaused time ago, counted from the latest of that turn's
    end and the order's last resume, with nothing delivered (the task would have left
    `running`), no question waiting on an answer and no mail on its way: told to the lead
    once per idle turn (send it what to do, or cancel a task that turned out to need no
    change) with one `stalled` event (`reason: worker_idle`). Never while the order is paused
    or held in place. Recorded in `meta` (`queue/<task_id>/idle`: the session and the turn
    end it was noticed on); a new turn ends the stall. Nothing moves. None when there is
    nothing to tell"""
    s = _task_session(conn, task_id)
    if s is None or s["state"] != "idle" or s["last_turn_at"] is None:
        return None  # working, parked on a question, or never ended a turn
    sid, turn = str(s["session_id"]), float(s["last_turn_at"])
    seen = qs.get(conn, idle_key(task_id))
    if seen and seen.get("session_id") == sid and seen.get("turn") == turn:
        return None  # this idle turn was told already
    task = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
    if task is None or task["state"] != "running" or live(conn, task_id):
        return None
    if _waits_on_answer(conn, sid):
        return None
    order = conn.execute("SELECT * FROM orders WHERE order_id = ?",
                         (task["order_id"],)).fetchone()
    if order is None or order["state"] not in ("running", "finishing"):
        return None
    idle_s = _idle_s(conn, order, sid, [turn], now)
    if idle_s is None or idle_s < after_s:
        return None
    minutes = int(idle_s // 60)
    role = s["role"]
    with db.write(conn):
        cur = conn.execute("SELECT state, last_turn_at FROM sessions WHERE session_id = ?",
                           (sid,)).fetchone()
        if cur is None or cur["state"] != "idle" or cur["last_turn_at"] != s["last_turn_at"]:
            return None
        qs.put(conn, idle_key(task_id), {"session_id": sid, "turn": turn, "noticed_at": now,
                                          "minutes": minutes, "role": role})
        qs.tell(conn, order["order_id"],
                f"Task {task_id} is stalled: its {role} {sid} ended its turn {minutes} min ago "
                f"with the task still running: no PR delivered, no question, no mail waiting. "
                f"Ask it what it found (`cluster task send {task_id} '<what to do; report with "
                f"cluster send lead>'`), or, if the task turned out to need no change, cancel "
                f"it (`cluster task cancel {task_id}`).", now)
        events.append_for_order(conn, "stalled", order["order_id"], ts=now, session_id=sid,
                                minutes=minutes, reason=WORKER_IDLE_REASON, role=role,
                                task_id=task_id)
    return {"worker_idle": sid, "minutes": minutes}


def _tip(cluster_id: str, task_id: str, home: Path | None) -> str | None:
    """The task worktree's HEAD, or None (no worktree, git failed)"""
    wt = layout.task_worktree(cluster_id, task_id, home)
    try:
        return qs.git("rev-parse", "-q", "--verify", "HEAD", cwd=wt,
                      check=False).stdout.strip() if wt.is_dir() else None
    except (OSError, RuntimeError, ValueError):
        return None


def _idle_cleared(conn: sqlite3.Connection, task_id: str, rec: dict[str, Any], now: float,
                  home: Path | None) -> None:
    """A reopen noticed idle got a new commit on its branch: `idle_cleared_at`, so the inbox
    stops listing it (the notice is not sent again)"""
    task = conn.execute("SELECT o.cluster_id FROM tasks t JOIN orders o USING (order_id)"
                        " WHERE t.task_id = ?", (task_id,)).fetchone()
    if task is None:
        return
    tip = _tip(task["cluster_id"], task_id, home)
    if tip is None or tip == rec.get("head"):
        return
    with db.write(conn):
        cur = record(conn, task_id)
        if cur is not None and cur.get("idle_noticed_at") is not None:
            qs.put(conn, key(task_id), {**cur, "idle_cleared_at": now})


def idle_stalls(conn: sqlite3.Connection, *, project: str | None = None,
                order_id: str | None = None, states: tuple[str, ...] = ("running", "finishing"),
                ) -> list[dict[str, Any]]:
    """Reopens noticed idle (`idle_stall`) and still `resumed`, for the inbox's `stalled`:
    `{session_id, order_id, project, role, task_id, stalled_at, reason, reopens, branch,
    from_pr}`; then running tasks whose worker was noticed idle (`task_idle_stall`) and has
    taken no turn since: `{session_id, order_id, project, role, task_id, stalled_at, reason:
    worker_idle, minutes}`. Opens no transaction"""
    marks = ", ".join("?" for _ in states)
    sql = (f"SELECT t.task_id, t.order_id, o.project FROM tasks t JOIN orders o ON"
           f" o.order_id = t.order_id WHERE o.state IN ({marks}) AND t.state = 'running'"
           f" AND t.kind = 'work' AND EXISTS (SELECT 1 FROM meta m WHERE"
           f" m.key = 'queue/' || t.task_id || '/reopen')")
    args: list[Any] = [*states]
    if project is not None:
        sql += " AND o.project = ?"
        args.append(project)
    if order_id is not None:
        sql += " AND o.order_id = ?"
        args.append(order_id)
    out = []
    for r in conn.execute(sql + " ORDER BY t.created_at, t.rowid", args).fetchall():
        rec = record(conn, r["task_id"])
        if (not rec or rec.get("state") != "resumed" or rec.get("idle_noticed_at") is None
                or rec.get("idle_cleared_at") is not None):
            continue  # a new commit since the notice: no longer idle
        out.append({"session_id": rec.get("session_id"), "order_id": r["order_id"],
                    "project": r["project"], "role": "worker", "task_id": r["task_id"],
                    "stalled_at": rec["idle_noticed_at"], "reason": IDLE_REASON,
                    "reopens": rec.get("n"), "branch": rec.get("branch"),
                    "from_pr": rec.get("from_pr")})
    # running tasks whose worker was noticed idle (`task_idle_stall`) and has not taken a turn
    sql = (f"SELECT t.task_id, t.order_id, o.project FROM tasks t JOIN orders o ON"
           f" o.order_id = t.order_id WHERE o.state IN ({marks}) AND t.state = 'running'"
           f" AND EXISTS (SELECT 1 FROM meta m WHERE m.key = 'queue/' || t.task_id || '/idle')")
    args = [*states]
    if project is not None:
        sql += " AND o.project = ?"
        args.append(project)
    if order_id is not None:
        sql += " AND o.order_id = ?"
        args.append(order_id)
    for r in conn.execute(sql + " ORDER BY t.created_at, t.rowid", args).fetchall():
        seen = qs.get(conn, idle_key(r["task_id"]))
        if not seen or live(conn, r["task_id"]):
            continue
        s = conn.execute("SELECT state, last_turn_at FROM sessions WHERE session_id = ?",
                         (seen.get("session_id"),)).fetchone()
        if s is None or s["state"] != "idle" or s["last_turn_at"] != seen.get("turn"):
            continue  # it took a turn since the notice: no longer idle
        out.append({"session_id": seen.get("session_id"), "order_id": r["order_id"],
                    "project": r["project"], "role": seen.get("role") or "worker",
                    "task_id": r["task_id"], "stalled_at": seen.get("noticed_at"),
                    "reason": WORKER_IDLE_REASON, "minutes": seen.get("minutes")})
    return out


def _count(conn: sqlite3.Connection, task_id: str, rec: dict[str, Any], why: str,
           now: float) -> dict[str, Any]:
    attempts = int(rec.get("attempts") or 0) + 1
    if attempts >= ATTEMPTS:
        return fail(conn, task_id, f"{why} ({attempts} tries)", now)
    with db.write(conn):
        cur = record(conn, task_id) or rec
        qs.put(conn, key(task_id), {**cur, "attempts": attempts, "last_error": why})
    return {"retry": attempts, "error": why}


def stop_pending(conn: sqlite3.Connection, task_id: str) -> str | None:
    """The worker session a given-up or cancelled reopen left running (its process to stop)"""
    rec = record(conn, task_id)
    if rec is None or rec.get("state") not in ("failed", "cancelled") or not rec.get("stop"):
        return None
    return str(rec.get("session_id"))


def repair_context(conn: sqlite3.Connection, task_id: str) -> str | None:
    """For an integrator repairing a reopened task's new PR (its worker gone): the lead's
    request and what moved, so the repair keeps to what the reopen was for"""
    rec = record(conn, task_id)
    if rec is None or rec.get("state") not in LIVE:
        return None
    text = str(rec.get("text") or "")
    quoted = text if len(text) <= QUOTE else text[:QUOTE] + " [...]"
    return (f"This task was reopened (reopen {rec.get('n')}): its first PR #{rec.get('from_pr')} "
            f"merged earlier, and the PR you repair is the reopen's new one, on {rec.get('branch')}"
            f", which was built from the integration branch's head at "
            f"{_short(rec.get('head'))}. The code has moved since that first PR: re-read every "
            f"file you touch from disk. Keep the repair to the reopen's purpose; the lead's "
            f"request was:\n\n{quoted}")


def drop_pending(conn: sqlite3.Connection, task_id: str) -> str | None:
    """The branch of a given-up or cancelled reopen still to delete (local and remote)"""
    rec = record(conn, task_id)
    if rec is None or rec.get("state") not in ("failed", "cancelled") or rec.get("stop"):
        return None  # the worker's process is stopped first: it may still be pushing
    return str(rec["drop"]) if rec.get("drop") else None


def drop_branch(conn: sqlite3.Connection, task_id: str, *, now: float,
                home: Path | None = None) -> dict[str, Any] | None:
    """Delete a given-up or cancelled reopen's branch, remote and local, so nothing of it is
    ever carried forward; under the order's queue lease. None: the queue holds the clone"""
    from . import prepush

    branch = drop_pending(conn, task_id)
    if branch is None:
        return {}
    task = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
    order = conn.execute("SELECT * FROM orders WHERE order_id = ?",
                         (task["order_id"],)).fetchone()
    cid = order["cluster_id"]
    branch = integrity.validate_task_branch(
        branch, cid, task_id, order["default_branch"],
        conn=conn, order_id=order["order_id"], allow_none=False)
    clone = layout.clone_dir(cid, home)
    integrity.check_branch_ref_safe(clone, branch, conn=conn,
                                    order_id=order["order_id"], task_id=task_id)
    owner = f"reopen/{task_id}"
    if not qs.claim(conn, order["order_id"], owner, now, lease=LEASE_S):
        return None
    try:
        listed = qs.git("ls-remote", "--heads", "origin", f"refs/heads/{branch}", cwd=clone,
                        timeout=qs.GIT_REMOTE_TIMEOUT_S).stdout
        if listed.strip():
            prepush.supervisor_push(clone, "-q", "origin", "--delete", f"refs/heads/{branch}",
                                    home=home)
        wt = layout.task_worktree(cid, task_id, home)
        if wt.is_dir():
            on = qs.git("symbolic-ref", "-q", "--short", "HEAD", cwd=wt, check=False)
            if on.stdout.strip() == branch:
                qs.git("checkout", "-q", "--force", "--detach", cwd=wt)
        qs.git("branch", "-q", "-D", branch, cwd=clone, check=False)
    finally:
        qs.release(conn, order["order_id"], owner)
    with db.write(conn):
        rec = record(conn, task_id) or {}
        qs.put(conn, key(task_id), {**rec, "drop": None, "dropped": branch})
    return {"dropped": branch}


def stopped(conn: sqlite3.Connection, task_id: str) -> None:
    with db.write(conn):
        rec = record(conn, task_id)
        if rec is not None:
            qs.put(conn, key(task_id), {**rec, "stop": False})


def delivered(conn: sqlite3.Connection, task_id: str, session_id: str | None, pr: int,
              now: float) -> None:
    """Inside `cluster delivered`'s write: the reopened task's new PR (`phase: delivered`),
    once per reopen"""
    rec = record(conn, task_id)
    if rec is None or rec.get("state") != "resumed":
        return
    qs.put(conn, key(task_id), {**rec, "state": "delivered", "pr": pr, "delivered_at": now})
    order = conn.execute("SELECT order_id FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
    events.append_for_order(conn, "reopen", order["order_id"], ts=now, phase="delivered",
                            task_id=task_id, session_id=rec.get("session_id"),
                            by_session_id=session_id, reopens=rec.get("n"),
                            from_pr=rec.get("from_pr"), pr=pr)

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
