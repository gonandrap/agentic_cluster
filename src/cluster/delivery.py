# cluster hook protocol 1
"""`cluster delivered` (worker, integrator) and `cluster review` (reviewer), design 2.2, 3.10

`delivered --pr <n>` reads the PR through `gh pr view` before any write: it must be open, based
on exactly the order's integration branch `cluster/<cluster_id>` and headed by exactly the
caller's task branch. Anything else (a PR into the default branch, another session's branch, a
closed PR) is refused (`pr_mismatch`). Then, in one write, the task goes `running` or `repair`
to `in_queue` and the `prs` row the merge queue reads is created (`pr_opened`) or refreshed.

`review <n> --pass|--fail --notes [--findings N]` writes `review_state` and `review_notes` on
that PR's row, only from the reviewer the queue assigned (`reviewer_session_id`) and only while
`review_state` is `assigned`, by compare-and-set: one verdict per assignment. The verdict is
recorded with a `reviewed` event: the PR, its review round (1 for its first verdict, then 2,
...: counted from the applied `review` commands of that PR, so verdicts given before this event
existed count too), the verdict, the findings count (null when not given), the reviewer and
when its session started (`started_at`); the event's `ts` is the verdict's time.
"""

import json
import os
import sqlite3
import subprocess
from typing import Any

from . import CONTRACT, events, ghcmd, harness, ids, machines
from .errors import VerbError
from .identity import Caller

PR_FIELDS = "number,state,baseRefName,headRefName,headRefOid,url," + ghcmd.ORIGIN_FIELDS
GH_TIMEOUT_S = 60


def gh_pr_view(repo: str, number: int) -> dict[str, Any]:
    """The PR as `gh pr view --json` reports it; VerbError when gh cannot show it"""
    try:
        p = subprocess.run(["gh", "pr", "view", str(number), "--repo", repo, "--json",
                            PR_FIELDS], capture_output=True, text=True, timeout=GH_TIMEOUT_S,
                           env=harness.scrub_env(os.environ))
    except (OSError, subprocess.SubprocessError) as exc:
        raise VerbError("gh_failed", detail=f"{type(exc).__name__}") from None
    if p.returncode != 0:
        raise VerbError("unknown_pr", pr=number, detail=p.stderr.strip()[:300])
    try:
        view = json.loads(p.stdout)
    except ValueError:
        raise VerbError("gh_failed", detail="gh printed no JSON") from None
    if not isinstance(view, dict):
        raise VerbError("gh_failed", detail="gh printed no object")
    return view


def delivery_target(conn: sqlite3.Connection, caller: Caller) -> dict[str, str]:
    """What the caller's PR must look like: repo, base, head; read before gh runs"""
    if not caller.task_id:
        raise VerbError("invalid_state", detail="this session has no task")
    row = conn.execute(
        "SELECT o.repo, o.cluster_id, t.branch, t.state FROM tasks t JOIN orders o"
        " ON o.order_id = t.order_id WHERE t.task_id = ?", (caller.task_id,)).fetchone()
    if row is None or not row["branch"]:
        raise VerbError("unknown_task", task_id=caller.task_id)
    return {"repo": row["repo"], "base": ids.cluster_branch(row["cluster_id"]),
            "head": row["branch"]}


def check_pr(view: dict[str, Any], number: int, target: dict[str, str]) -> None:
    base, head = view.get("baseRefName"), view.get("headRefName")
    if view.get("number") != number or view.get("state") != "OPEN" or (
            base != target["base"]) or head != target["head"]:
        raise VerbError("pr_mismatch", pr=number, base=base, head=head,
                        state=view.get("state"), expected_base=target["base"],
                        expected_head=target["head"])
    if not ghcmd.same_repo(target["repo"], view):
        raise VerbError("pr_mismatch", pr=number, base=base, head=head,
                        detail=f"its head is not a branch of {target['repo']}")


def delivered(conn: sqlite3.Connection, caller: Caller, number: int, view: dict[str, Any],
              target: dict[str, str], now: float) -> dict[str, Any]:
    """Inside the verb's write, after `check_pr`"""
    assert caller.task_id and caller.order_id
    t = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (caller.task_id,)).fetchone()
    if t["state"] not in ("running", "repair"):
        raise VerbError("invalid_state", task_id=caller.task_id, state=t["state"])
    if t["pr"] is not None and t["pr"] != number:
        raise VerbError("pr_mismatch", pr=number, detail=f"this task delivered PR {t['pr']}")
    pr = conn.execute("SELECT * FROM prs WHERE order_id = ? AND number = ?",
                      (caller.order_id, number)).fetchone()
    head_sha = view.get("headRefOid")
    if pr is None:
        conn.execute(
            "INSERT INTO prs (order_id, number, task_id, base, head_sha, ci_state,"
            " review_state, state, url, queued_at, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, 'pending', 'none', 'open', ?, ?, ?, ?)",
            (caller.order_id, number, caller.task_id, target["base"], head_sha,
             view.get("url"), now, now, now))
        events.append_for_order(conn, "pr_opened", caller.order_id, ts=now,
                                task_id=caller.task_id, pr=number, base=target["base"],
                                head_sha=head_sha)
    else:
        if pr["task_id"] != caller.task_id or pr["state"] != "open":
            raise VerbError("pr_mismatch", pr=number, state=pr["state"],
                            detail="that PR row belongs to another task or is not open")
        conn.execute("UPDATE prs SET head_sha = ?, queued_at = ?, updated_at = ?"
                     " WHERE order_id = ? AND number = ?",
                     (head_sha, now, now, caller.order_id, number))
    machines.move_task(conn, caller.task_id, t["state"], "in_queue", reason="delivered",
                       sets={"pr": number,
                             "delivered_at": t["delivered_at"] or now}, now=now)
    from . import reopen

    reopen.delivered(conn, caller.task_id, caller.session_id, number, now)  # a reopen's new PR
    return {"ok": True, "contract": CONTRACT, "task_id": caller.task_id, "pr": number,
            "state": "in_queue", "next": "end your turn"}


VERDICTS = ("pass", "fail")


def review_round(conn: sqlite3.Connection, order_id: str, number: int) -> int:
    """The review round the next verdict on PR `number` is: one past the applied `review`
    commands on it (inside the verb's write, before its own command row is stored)"""
    done = 0
    for r in conn.execute("SELECT args FROM commands WHERE verb = 'review' AND order_id = ?"
                          " AND state = 'applied'", (order_id,)):
        if json.loads(r["args"]).get("pr") == number:
            done += 1
    return done + 1


def review(conn: sqlite3.Connection, caller: Caller, number: int, verdict: str, notes: str,
           now: float, *, findings: int | None = None) -> dict[str, Any]:
    if verdict not in VERDICTS:
        raise VerbError("bad_args", detail="--pass or --fail")
    if findings is not None and findings < 0:
        raise VerbError("bad_args", detail="--findings is a count, 0 or more")
    notes = notes.strip()
    if not notes:
        raise VerbError("bad_args", detail="a verdict needs --notes")
    pr = conn.execute("SELECT * FROM prs WHERE order_id = ? AND number = ?",
                      (caller.order_id, number)).fetchone()
    if pr is None:
        raise VerbError("unknown_pr", pr=number)
    if pr["reviewer_session_id"] != caller.session_id:
        raise VerbError("role_refused", pr=number,
                        detail="only the reviewer assigned to this PR gives its verdict")
    cur = conn.execute(
        "UPDATE prs SET review_state = ?, review_notes = ?, updated_at = ? WHERE order_id = ?"
        " AND number = ? AND review_state = 'assigned' AND reviewer_session_id = ?",
        (verdict, notes[:8000], now, caller.order_id, number, caller.session_id))
    if cur.rowcount != 1:
        raise VerbError("state_changed", state=pr["review_state"])
    assert caller.order_id
    started = conn.execute("SELECT created_at FROM sessions WHERE session_id = ?",
                           (caller.session_id,)).fetchone()
    round_ = review_round(conn, caller.order_id, number)
    events.append_for_order(conn, "reviewed", caller.order_id, ts=now, task_id=pr["task_id"],
                            pr=number, round=round_, verdict=verdict, findings=findings,
                            reviewer_session_id=caller.session_id,
                            started_at=None if started is None else started["created_at"])
    return {"ok": True, "contract": CONTRACT, "pr": number, "review_state": verdict,
            "round": round_, "next": "end your turn"}

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
