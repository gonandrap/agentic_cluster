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
   running` (reason `reopened`, `pr` cleared so the new PR is the task's), the request is
   recorded in `meta` (`queue/<task_id>/reopen`) and a `reopen` event (`phase: requested`) is
   appended. No session is started, so the order's session fuse is not touched.
2. The supervisor (`deliver`, its `reopen` stage), before the worker sees anything: fetches,
   and refreshes the worktree **by code** onto the current integration head (`git checkout
   -B <branch> origin/cluster/<id>` when the branch holds nothing unmerged, else a merge of the
   integration head into it; tracked edits left in the tree are discarded and named). It then
   mails the worker the request, prefixed with what moved: the files changed on the
   integration branch since its PR merged, and the rule to re-read before trusting memory, and
   resumes the same session id (`sessions.send`, a guarded resume). `phase: resumed`.
3. The worker opens a new PR (the old one is merged) and calls `cluster delivered`; the PR goes
   through CI, review and the queue like any other, and a failed review repairs with the same
   worker. Its `delivered` appends `phase: delivered` with the new PR number.

A worker that cannot be resumed (lost before or during the resume, abandoned, or past
`ATTEMPTS` failed tries) is never silently replaced: `fail` takes the task back to
`integrated` (its old PR restored), tells the lead to create a new task instead, and appends
`phase: failed`. Once the worker has the request, a loss follows the ordinary lost-worker rules
(respawn with what was done, up to the respawn cap).
"""

import sqlite3
from pathlib import Path
from typing import Any

from . import CONTRACT, db, events, layout, machines, sessions, worktrees
from . import queuestate as qs
from .errors import VerbError

#: Characters the lead's reopen text may hold (it travels as the resume's argument)
MAX_TEXT = 32 * 1024
#: Files of the integration branch's change list quoted to the worker
MAX_FILES = 100
#: Failed resumes (or refreshes) before the reopen is given up and the lead told
ATTEMPTS = 3
#: Reopen phases on the `reopen` event
PHASES = ("requested", "resumed", "delivered", "failed")
#: Record states in which the worker has not been handed the request yet
AWAITING = ("requested", "mailed")
NEW_TASK_HINT = ("create a new task with `cluster task new` and brief it with what changed "
                 "and where")


def key(task_id: str) -> str:
    return qs.key(task_id, "reopen")


def record(conn: sqlite3.Connection, task_id: str) -> dict[str, Any] | None:
    rec = qs.get(conn, key(task_id))
    return dict(rec) if rec else None


def awaiting(conn: sqlite3.Connection, task_id: str) -> bool:
    """A reopen was asked for and its worker has not been resumed with it yet"""
    rec = record(conn, task_id)
    return bool(rec) and rec.get("state") in AWAITING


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


# -- the lead's verb ---------------------------------------------------------------------------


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
    prior = record(conn, tid) or {}
    n = int(prior.get("n") or 0) + 1
    old = task["pr"]
    pr = conn.execute("SELECT merge_sha, head_sha FROM prs WHERE order_id = ? AND number = ?",
                      (order["order_id"], old)).fetchone() if old is not None else None
    machines.move_task(conn, tid, "integrated", "running", reason="reopened",
                       sets={"pr": None, "delivered_at": None}, now=now)
    qs.put(conn, key(tid), {
        "n": n, "state": "requested", "session_id": w["session_id"], "text": text,
        "from_pr": old, "merge_sha": pr["merge_sha"] if pr else None,
        "head_sha": pr["head_sha"] if pr else None, "at": now, "attempts": 0})
    events.append_for_order(conn, "reopen", order["order_id"], ts=now, phase="requested",
                            task_id=tid, session_id=w["session_id"], reopens=n, from_pr=old,
                            chars=len(text))
    return {"ok": True, "contract": CONTRACT, "task_id": tid, "state": "running",
            "session_id": w["session_id"], "reopens": n, "from_pr": old,
            "next": "the supervisor refreshes its branch onto the integration branch, mails it "
                    "your text with the files changed since its PR merged, and resumes it; its "
                    "new PR comes back through the queue"}


# -- the supervisor's side ---------------------------------------------------------------------


def fail(conn: sqlite3.Connection, task_id: str, why: str, now: float) -> dict[str, Any]:
    """Outside any write (it takes its own): the reopen is given up. The task goes back to
    `integrated` (its old PR restored), the lead is told to create a new task, `phase: failed`"""
    with db.write(conn):
        rec = record(conn, task_id)
        t = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        if rec is None or rec.get("state") not in AWAITING or t is None:
            return {"skipped": True}
        if t["state"] == "running":
            machines.move_task(conn, task_id, "running", "integrated", reason="reopen_failed",
                               sets={"pr": rec.get("from_pr")}, now=now)
        qs.put(conn, key(task_id), {**rec, "state": "failed", "why": why, "failed_at": now})
        events.append_for_order(conn, "reopen", t["order_id"], ts=now, phase="failed",
                                task_id=task_id, session_id=rec.get("session_id"),
                                reopens=rec.get("n"), from_pr=rec.get("from_pr"), reason=why)
        qs.tell(conn, t["order_id"],
                f"Reopen of task {task_id} failed: {why}. The task is `integrated` again (PR "
                f"#{rec.get('from_pr')}); nothing was started in its place. To act on the "
                f"feedback, {NEW_TASK_HINT}.", now)
    return {"failed": why}


def _short(sha: str | None) -> str:
    return (sha or "")[:10]


def refresh(conn: sqlite3.Connection, order: sqlite3.Row, task: sqlite3.Row,
            rec: dict[str, Any], *, home: Path | None = None,
            config: Path | None = None) -> dict[str, Any]:
    """Bring the task's worktree onto the current integration head, by code: fetch; with
    nothing unmerged on the branch, `checkout -B <branch> origin/cluster/<id>`; else merge the
    integration head in (a conflict: aborted, and the branch reset there, the old tip named).
    Returns {head, files (changed on the integration branch since the PR merged, or None),
    discarded (tracked edits dropped), kept_tip (unmerged commits not carried over)}"""
    cid, tid = order["cluster_id"], task["task_id"]
    clone = layout.clone_dir(cid, home)
    integ_branch = layout.cluster_branch(cid, order["default_branch"])
    branch = task["branch"] or layout.task_branch(cid, tid, order["default_branch"])
    qs.git("fetch", "-q", "--prune", "origin", cwd=clone, timeout=qs.GIT_REMOTE_TIMEOUT_S)
    integ = f"refs/remotes/origin/{integ_branch}"
    wt = layout.task_worktree(cid, tid, home)
    if not wt.is_dir():
        worktrees.add_task_worktree(conn, order["order_id"], tid, config=config, home=home)
    tip = qs.git("rev-parse", "-q", "--verify", f"refs/heads/{branch}", cwd=wt,
                 check=False).stdout.strip() or None
    discarded = [line[3:] for line in qs.git("status", "--porcelain", "--untracked-files=no",
                                            cwd=wt).stdout.splitlines() if line.strip()]

    def under(sha: str | None, ref: str | None) -> bool:
        return bool(sha and ref) and qs.git("merge-base", "--is-ancestor", str(sha), str(ref),
                                            cwd=wt, check=False).returncode == 0

    landed = tip is None or under(tip, integ) or under(tip, rec.get("head_sha"))
    kept_tip = None
    if landed:
        qs.git("checkout", "-q", "--force", "--no-track", "-B", branch, integ, cwd=wt)
    else:
        qs.git("checkout", "-q", "--force", branch, cwd=wt)
        merged = qs.git("merge", "-q", "--no-edit", integ, cwd=wt, check=False,
                        config=qs.IDENT)
        if merged.returncode != 0:
            qs.git("merge", "--abort", cwd=wt, check=False)
            qs.git("checkout", "-q", "--force", "--no-track", "-B", branch, integ, cwd=wt)
            kept_tip = tip
    head = qs.out("rev-parse", "HEAD", cwd=wt)
    since = rec.get("merge_sha") or rec.get("head_sha")
    files: list[str] | None = None
    if since:
        p = qs.git("diff", "--name-only", str(since), integ, cwd=clone, check=False)
        if p.returncode == 0:
            files = [f for f in p.stdout.splitlines() if f.strip()]
    return {"head": head, "files": files, "discarded": discarded, "kept_tip": kept_tip,
            "branch": branch, "integration": integ_branch}


def compose(task: sqlite3.Row, rec: dict[str, Any], done: dict[str, Any]) -> str:
    """The mail that reopens the task: what moved, the rule to re-read, then the request"""
    integ, branch, files = done["integration"], done["branch"], done["files"]
    old = rec.get("from_pr")
    lines = [f"Task {task['task_id']} is reopened (reopen {rec.get('n')}): your PR #{old} merged "
             f"into {integ}, and the lead sends you back to it with the request below.", "",
             f"The code has moved since you last looked. The supervisor refreshed your branch "
             f"{branch} onto the current head of {integ} ({_short(done['head'])}): it holds "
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
    if done["kept_tip"]:
        lines.append(f"Your branch had commits past what merged (tip {_short(done['kept_tip'])}) "
                     f"that conflict with {integ}; they are not on your branch now (`git show "
                     f"{_short(done['kept_tip'])}` if you need them).")
    lines += ["", f"Then do what the lead asks on your branch, run the affected tests, push it "
              f"(`git push origin HEAD:{branch}`), open a NEW PR into {integ} (PR #{old} is "
              f"merged and takes nothing more) and `cluster delivered --pr <its number>`.", "",
              "The lead's request:", str(rec.get("text") or "")]
    return "\n".join(lines)


def deliver(conn: sqlite3.Connection, task_id: str, *, now: float, cluster_bin: str = "cluster",
            env: Any = None, config: Path | None = None,
            home: Path | None = None) -> dict[str, Any] | None:
    """Hand one asked-for reopen to its worker: refresh, mail, resume (the supervisor's `reopen`
    stage). An environment failure (`sessions.UsageLimit`, ...) is raised for the caller to
    record for the order; any other failed try counts, and `ATTEMPTS` of them give it up"""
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
                    now)
    if task["state"] != "running":
        return fail(conn, task_id, f"the task left `running` ({task['state']}) before its "
                    "worker was resumed", now)
    if rec["state"] == "requested":
        try:
            done = refresh(conn, order, task, rec, home=home, config=config)
        except Exception as exc:  # git or a worktree refusal: counted, retried, then given up
            return _count(conn, task_id, rec, f"refresh failed: {str(exc)[:200]}", now)
        body = compose(task, rec, done)
        with db.write(conn):
            qs.tell(conn, order["order_id"], body, now, to=sid)
            rec = {**rec, "state": "mailed", "head": done["head"],
                   "files_changed": None if done["files"] is None else len(done["files"])}
            qs.put(conn, key(task_id), rec)
    try:
        sessions.send(conn, sid, cluster_bin=cluster_bin, env=env, config=config, home=home,
                      states=sessions.REOPEN_STATES)
    except (sessions.ResumeRefused, sessions.ResumeForked) as exc:
        return fail(conn, task_id, f"its worker session {sid} could not be resumed ({exc.error})",
                    now)
    except (sessions.UsageLimit, sessions.AuthFailed, sessions.CliMissing):
        raise
    except VerbError as exc:  # busy, a stop that failed, a CLI error: try again
        return _count(conn, task_id, rec, f"resume failed: {exc.error}", now)
    with db.write(conn):
        rec = {**rec, "state": "resumed", "resumed_at": now}
        qs.put(conn, key(task_id), rec)
        events.append_for_order(conn, "reopen", order["order_id"], ts=now, phase="resumed",
                                task_id=task_id, session_id=sid, reopens=rec.get("n"),
                                from_pr=rec.get("from_pr"), head_sha=rec.get("head"),
                                files_changed=rec.get("files_changed"))
    return {"resumed": sid, "reopens": rec.get("n")}


def _count(conn: sqlite3.Connection, task_id: str, rec: dict[str, Any], why: str,
           now: float) -> dict[str, Any]:
    attempts = int(rec.get("attempts") or 0) + 1
    if attempts >= ATTEMPTS:
        return fail(conn, task_id, f"{why} ({attempts} tries)", now)
    with db.write(conn):
        cur = record(conn, task_id) or rec
        qs.put(conn, key(task_id), {**cur, "attempts": attempts, "last_error": why})
    return {"retry": attempts, "error": why}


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
