# cluster hook protocol 1
"""The lead's verbs (design 2.2): tasks, edges, completion

Each runs inside the verb's write transaction (session_verbs.apply), with the caller already
authenticated as the order's lead. A new task is `pending`; the supervisor spawns its worker
once `graph.task_spawnable` says its declared dependencies are integrated, using the model and
effort overrides `task_overrides` returns. `complete` moves the order `running -> finishing`
only when every task is terminal; its summary is the command's own record
(`completion_summary`), so it is legal again once feedback sends the order back to `running`.
It is refused while client review feedback is still on its way to the lead (a pending
`feedback` command, or the client's mail not yet delivered): that feedback belongs to this round.
It is refused (`bad_args`, nothing applied) when the summary looks flattened (`summary_problem`):
it becomes the PR body byte for byte, and a heading a project's CI requires must keep its line.
"""

import json
import re
import sqlite3
from typing import Any

from . import (
    CONTRACT,
    client_commands,
    events,
    gitcmd,
    graph,
    ids,
    integrity,
    layout,
    machines,
    mailbox,
    questions,
    vendors,
)
from .errors import VerbError
from .identity import Caller
from .orders import order_row

MAX_TITLE = 200
MAX_BRIEF = 64 * 1024
TERMINAL_TASK = ("integrated", "failed", "cancelled")


def _running_order(conn: sqlite3.Connection, caller: Caller) -> sqlite3.Row:
    assert caller.order_id
    order = order_row(conn, caller.order_id)
    if order["state"] != "running":
        raise VerbError("invalid_state", order_id=caller.order_id, state=order["state"])
    return order


def _own_task(conn: sqlite3.Connection, caller: Caller, task_id: str) -> sqlite3.Row:
    t = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
    if t is None or t["order_id"] != caller.order_id:
        raise VerbError("unknown_task", task_id=task_id)
    return t


def task_new(conn: sqlite3.Connection, caller: Caller, *, title: str, brief: str,
             depends_on: list[str], model: str | None, effort: str | None,
             now: float) -> dict[str, Any]:
    title, brief = title.strip(), brief.strip()
    if not title or len(title) > MAX_TITLE:
        raise VerbError("bad_args", detail=f"a title is 1..{MAX_TITLE} characters")
    if not brief or len(brief.encode()) > MAX_BRIEF:
        raise VerbError("bad_args", detail="a brief is 1 byte to 64 KiB")
    order = _running_order(conn, caller)
    why = vendors.effort_refusal(vendors.of(order), effort)
    if why:
        raise VerbError("bad_args", detail=why)

    def taken(tid: str) -> bool:
        return conn.execute("SELECT 1 FROM tasks WHERE task_id = ?", (tid,)).fetchone() is not None

    task_id = ids.new_task_id(order["cluster_id"], order["default_branch"], taken=taken)
    branch = ids.task_branch(order["cluster_id"], task_id)
    seal = integrity.task_seal(task_id, order["order_id"], branch)
    conn.execute("INSERT INTO tasks (task_id, order_id, kind, title, brief, state, branch,"
                 " created_at, updated_at, seal) VALUES (?, ?, 'work', ?, ?, 'pending', ?, ?, ?,"
                 " ?)",
                 (task_id, order["order_id"], title, brief, branch, now, now, seal))
    events.append_for_order(conn, "task_state", order["order_id"], ts=now, task_id=task_id,
                            reason="created", pr=None, **{"from": None, "to": "pending"})
    edge_ids = graph.add_declared_task_deps(conn, task_id, depends_on, now=now)
    return {"ok": True, "contract": CONTRACT, "task_id": task_id, "state": "pending",
            "branch": branch, "edges": edge_ids}


def task_overrides(conn: sqlite3.Connection, task_id: str) -> dict[str, str]:
    """The model and effort the lead asked for at `task new` (for the supervisor's spawn)"""
    rows = conn.execute("SELECT args, result FROM commands WHERE verb = 'task new' AND"
                        " state = 'applied'").fetchall()
    for row in rows:
        result = json.loads(row["result"] or "{}")
        if result.get("task_id") == task_id:
            args = json.loads(row["args"])
            return {k: args[k] for k in ("model", "effort") if args.get(k)}
    return {}


def task_cancel(conn: sqlite3.Connection, caller: Caller, task_id: str,
                now: float) -> dict[str, Any]:
    """Task `cancelled`; its open questions are withdrawn; the supervisor stops its session.

    A delivered task's PR is never taken by the merge queue after this commit: the queue takes
    only `in_queue` tasks (`graph.merge_order`) and drops a current take whose task left
    `in_queue`. The PR itself is not touched here: `prs.state` mirrors GitHub and only the
    supervisor writes it. The intent to close it is this commit's `task_state` event (`to`
    `cancelled`, reason `lead_cancel`, `pr`), which the supervisor acts on"""
    from . import reopen

    t = _own_task(conn, caller, task_id)
    if t["state"] not in TERMINAL_TASK and reopen.live(conn, task_id):
        # a reopened task: the reopen is cancelled, never the merged work (design 3.11)
        return reopen.cancel(conn, task_id, now)
    if t["state"] in TERMINAL_TASK:
        raise VerbError("invalid_state", task_id=task_id, state=t["state"])
    machines.move_task(conn, task_id, t["state"], "cancelled", reason="lead_cancel", now=now)
    withdrawn = questions.withdraw_for_task(conn, task_id, "task_ended", now)
    out: dict[str, Any] = {"ok": True, "contract": CONTRACT, "task_id": task_id,
                           "state": "cancelled", "withdrawn": withdrawn}
    if t["pr"] is not None:
        out["pr"] = t["pr"]
        out["pr_next"] = "never merged; the supervisor closes it"
    return out


def task_send(conn: sqlite3.Connection, caller: Caller, task_id: str, text: str,
              now: float) -> dict[str, Any]:
    _own_task(conn, caller, task_id)
    return mailbox.send(conn, caller, task_id, text, now)


def task_reopen(conn: sqlite3.Connection, caller: Caller, task_id: str, text: str,
                now: float) -> dict[str, Any]:
    """A merged task back to its own worker (design 3.11): `integrated -> running`, the
    request recorded; the supervisor refreshes the worker's branch, mails and resumes it.
    `worker_gone` when that worker cannot be resumed: a new task is the alternative"""
    from . import reopen

    order = _running_order(conn, caller)
    t = _own_task(conn, caller, task_id)
    return reopen.request(conn, order, t, text, now)


def edge_add(conn: sqlite3.Connection, caller: Caller, from_task: str, to_task: str,
             now: float) -> dict[str, Any]:
    """A declared edge `from_task` waits for `to_task`, both of the caller's order; a cycle is
    refused (`cycle`)"""
    _running_order(conn, caller)
    for tid in (from_task, to_task):
        t = _own_task(conn, caller, tid)
        if t["state"] in ("failed", "cancelled"):
            raise VerbError("bad_args", detail=f"{tid} is {t['state']}")
    edge_id = graph.add_edge(conn, kind="declared", from_type="task", from_id=from_task,
                             to_type="task", to_id=to_task, now=now)
    return {"ok": True, "contract": CONTRACT, "edge_id": edge_id}


def edge_drop(conn: sqlite3.Connection, caller: Caller, edge_id: str, reason: str,
              now: float) -> dict[str, Any]:
    if not reason.strip():
        raise VerbError("bad_args", detail="edge drop needs --reason")
    assert caller.order_id
    return graph.drop_edge(conn, edge_id, order_id=caller.order_id, now=now)


def complete(conn: sqlite3.Connection, caller: Caller, summary: str, now: float,
             feedback_handled: str | None = None) -> dict[str, Any]:
    summary = summary.strip()
    handled = (feedback_handled or "").strip()
    if not summary:
        raise VerbError("bad_args", detail="complete needs --summary")
    problem = summary_problem(summary)
    if problem:
        raise VerbError("bad_args", detail=problem)
    assert caller.order_id
    order = order_row(conn, caller.order_id)
    projected = client_commands.projected_state(conn, caller.order_id, order["state"])
    if order["state"] in ("finishing", "ready_for_main") and projected == order["state"]:
        raise VerbError("invalid_state", order_id=caller.order_id, state=order["state"],
                        projected=projected, already=order["state"],
                        **_already_detail(conn, order))
    if order["state"] != "running" or projected != "running":
        raise VerbError("invalid_state", order_id=caller.order_id, state=order["state"],
                        projected=projected)
    marks = ",".join("?" * len(TERMINAL_TASK))
    live = [r["task_id"] for r in conn.execute(
        f"SELECT task_id FROM tasks WHERE order_id = ? AND state NOT IN ({marks})"
        f" ORDER BY created_at", (caller.order_id, *TERMINAL_TASK))]
    if live:
        raise VerbError("invalid_state", order_id=caller.order_id, live_tasks=live,
                        detail="every task must be integrated, failed or cancelled")
    if _client_feedback_unread(conn, caller):
        raise VerbError("invalid_state", order_id=caller.order_id,
                        detail="client review feedback is arriving for this round: read it,"
                        " fold it into tasks, then complete")
    feedback = feedback_this_round(conn, caller)
    if feedback and not handled:
        raise VerbError("bad_args", order_id=caller.order_id, feedback_ids=feedback,
                        detail="client feedback reached you this round (message ids "
                        f"{', '.join(map(str, feedback))}): complete again with "
                        "--feedback-handled '<one line per feedback: what was done>'")
    if order["main_pr"] is None and _zero_commits_ahead_locally(order):
        branch = layout.cluster_branch(order["cluster_id"], order["default_branch"])
        raise VerbError(
            "invalid_state", order_id=caller.order_id, branch=branch,
            default_branch=order["default_branch"],
            detail=f"integration branch {branch} has no commits ahead of "
                   f"{order['default_branch']}: nothing to open a PR for. Ask the client "
                   "to cancel the order if no change is needed, or add tasks with "
                   "`cluster task new` if work is needed.")
    row = machines.move_order(conn, caller.order_id, "running", "finishing", reason="complete",
                              fields={"feedback_ids": feedback, "feedback_handled": handled}
                              if feedback else None, now=now)
    out: dict[str, Any] = {"ok": True, "contract": CONTRACT, "order_id": caller.order_id,
                           "state": "finishing"}
    waiting = graph.order_wait(conn, row, now)
    if waiting is not None:  # additive: the PR to main waits on other orders first
        out["waiting"] = waiting
        out["next"] = (f"completed; the PR to the default branch waits on other orders first:"
                       f" {_on(waiting)}. {waiting['detail']}. Nothing to do: the cluster"
                       " opens it once that merges")
    return out


def _zero_commits_ahead_locally(order: sqlite3.Row) -> bool:
    """Cheap local-only check: True when the cluster clone and both remote-tracking refs
    (`refs/remotes/origin/<default>` and `refs/remotes/origin/cluster/<id>`) exist on disk and
    show zero commits on the integration branch ahead of the default branch. Never fetches or
    calls the network; returns False whenever the clone or either ref is absent or unreadable."""
    cluster_id, default_branch = order["cluster_id"], order["default_branch"]
    if not cluster_id or not default_branch:
        return False
    try:
        clone = layout.clone_dir(cluster_id)
        branch = layout.cluster_branch(cluster_id, default_branch)
    except VerbError:
        return False
    if not (clone / ".git").exists():
        return False
    default_ref = f"refs/remotes/origin/{default_branch}"
    cluster_ref = f"refs/remotes/origin/{branch}"
    try:
        d = gitcmd.run("rev-parse", "-q", "--verify", f"{default_ref}^{{commit}}",
                       cwd=clone, check=False, timeout=5.0)
        c = gitcmd.run("rev-parse", "-q", "--verify", f"{cluster_ref}^{{commit}}",
                       cwd=clone, check=False, timeout=5.0)
        if d.returncode != 0 or c.returncode != 0:
            return False
        default_sha, cluster_sha = d.stdout.strip(), c.stdout.strip()
        if not default_sha or not cluster_sha:
            return False
        p = gitcmd.run("merge-base", "--is-ancestor", cluster_sha, default_sha,
                       cwd=clone, check=False, timeout=5.0)
    except (gitcmd.GitError, OSError):
        return False
    return p.returncode == 0


def _on(waiting: dict[str, Any]) -> str:
    return ", ".join(
        f"order {o['order_id']} ({o['title']}, {o['state']}"
        + (f", PR #{o['main_pr']}" if o["main_pr"] is not None else ", no PR to main yet")
        + ")" for o in waiting["on"])


def _already_detail(conn: sqlite3.Connection, order: sqlite3.Row) -> dict[str, Any]:
    """A repeated `complete` on an order past it: already done, and what it waits for now"""
    if order["state"] == "ready_for_main":
        return {"detail": f"already completed: the PR #{order['main_pr']} to the default branch "
                          "is green and waits for the user's merge; nothing to do"}
    waiting = graph.order_wait(conn, order)
    detail = ("already completed: the order is finishing (the cluster syncs, opens and "
              "verifies the PR to the default branch); this complete was not applied and "
              "nothing more is needed. New feedback, if any, wakes you")
    if waiting is None:
        return {"detail": detail}
    return {"detail": f"{detail}. It waits on other orders first: {_on(waiting)}. "
                      f"{waiting['detail']}", "waiting": waiting}


#: A summary this long on one line was flattened, not written as one paragraph on purpose
FLAT_SUMMARY_MAX = 300
#: Container prefixes before a line's content: blockquote markers and list-item markers
_PREFIX = re.compile(r"^(?:[ \t]*(?:>|[-*+](?=[ \t])|\d{1,9}[.)](?=[ \t])))*[ \t]*")
#: A fence opener (after any prefix or indentation); a backtick one has no backtick after it
_FENCE = re.compile(r"(`{3,}|~{3,})(.*)$")
#: A code span: a backtick run closed by a run of the same length (an unclosed one is literal)
_CODE_SPAN = re.compile(r"(?<!`)(`+)(?!`).*?(?<!`)\1(?!`)")
#: The flattened shape only: `##`..`######` and a space or tab, after whitespace that follows
#: other text on the line. A single `#` (`C# x`, `issue # 12`, `make # c`) is never refused
_MID_HEADING = re.compile(r"(?<=\S)[ \t]+(#{2,6})[ \t]")


def summary_problem(summary: str) -> str | None:
    """Why a `complete --summary` would make a flattened PR body, as the message for the lead,
    or None. Narrow on purpose: a `##`..`######` heading marker after text on its line
    (outside fences, code spans, table rows and indented code), or a long single line"""
    fence: str | None = None
    for line in summary.split("\n"):
        prefix = _PREFIX.match(line)
        assert prefix is not None  # every part of it is optional
        body = line[prefix.end():]
        opener = _FENCE.match(body)
        if fence is not None:
            run, rest = (opener.group(1), opener.group(2)) if opener else ("", "x")
            if run[:1] == fence[0] and len(run) >= len(fence) and not rest.strip():
                fence = None
            continue
        if opener and not (opener.group(1)[0] == "`" and "`" in opener.group(2)):
            fence = opener.group(1)
            continue
        if line.startswith(("    ", "\t")) and not prefix.group().strip():
            continue  # indented code
        if body.startswith("|"):
            continue  # a table row
        text = _CODE_SPAN.sub(" ", body)
        heading = _MID_HEADING.search(text)
        if heading:
            return ("a Markdown heading is not on its own line "
                    f"({text[heading.start(1):][:40]!r}): the summary is the PR body, so pass "
                    "it as one single-quoted argument spanning several lines, each heading on "
                    "its own line, then complete again")
    if len(summary) > FLAT_SUMMARY_MAX and "\n" not in summary:
        return (f"the summary is one line of {len(summary)} characters: it is the PR body, so "
                "break it into lines (paragraphs, lists) inside the single quotes, then "
                "complete again")
    return None


def feedback_this_round(conn: sqlite3.Connection, caller: Caller) -> list[int]:
    """Ids of the client's messages delivered to the lead since the last accepted `complete`
    (the round's start): `complete` must then say what was done about each"""
    last = conn.execute("SELECT created_at FROM commands WHERE verb = 'complete' AND"
                        " order_id = ? AND state = 'applied' ORDER BY created_at DESC, rowid"
                        " DESC LIMIT 1", (caller.order_id,)).fetchone()
    since = float(last["created_at"]) if last else 0.0
    return [r["id"] for r in conn.execute(
        "SELECT id FROM messages WHERE order_id = ? AND sender = 'client' AND delivered_at IS"
        " NOT NULL AND delivered_at > ? AND (to_session_id IS NULL OR to_session_id = ?)"
        " ORDER BY id", (caller.order_id, since, caller.session_id))]


def completion_feedback(conn: sqlite3.Connection, order_id: str) -> list[str]:
    """Every accepted `complete --feedback-handled`, oldest first (for the PR to `main`)"""
    out = []
    for row in conn.execute("SELECT args FROM commands WHERE verb = 'complete' AND"
                            " order_id = ? AND state = 'applied' ORDER BY created_at, rowid",
                            (order_id,)):
        text = json.loads(row["args"]).get("feedback_handled")
        if text:
            out.append(str(text))
    return out


def _client_feedback_unread(conn: sqlite3.Connection, caller: Caller) -> bool:
    """A pending client `feedback` command for the order, or the client's mail to its lead
    not yet delivered"""
    if conn.execute("SELECT 1 FROM commands WHERE order_id = ? AND verb = 'feedback' AND"
                    " state = 'pending' LIMIT 1", (caller.order_id,)).fetchone():
        return True
    return conn.execute(
        "SELECT 1 FROM messages WHERE order_id = ? AND sender = 'client' AND delivered_at IS"
        " NULL AND (to_session_id IS NULL OR to_session_id = ?) LIMIT 1",
        (caller.order_id, caller.session_id)).fetchone() is not None


def completion_summary(conn: sqlite3.Connection, order_id: str) -> str | None:
    """The lead's latest accepted `complete --summary` (for the PR to `main`)"""
    row = conn.execute("SELECT args FROM commands WHERE verb = 'complete' AND order_id = ?"
                       " AND state = 'applied' ORDER BY created_at DESC, rowid DESC LIMIT 1",
                       (order_id,)).fetchone()
    return json.loads(row["args"]).get("summary") if row else None

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
