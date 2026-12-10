# cluster hook protocol 1
"""What the supervisor tells a session when it starts one, all built from the store and git
(design 2.4 "Lost lead", 3.2 "Reconcile and restart", 3.4)

- `lead_prompt`: the lead's start prompt from the order's brief.
- `worker_brief`: a worker's first message: its task's brief, its branch and the cluster branch
  its PR goes into (the worker definition expects the first message to name them).
- `respawn_brief`: a worker started again after its session was lost: the brief plus what was
  already done, from the store (task state, PR) and the branch's commits.
- `handover_prompt` and `transfer`: a replacement lead. The prompt carries the order's brief,
  every task and its state, the questions it now owns, recent events and the answers and
  messages its predecessor never read; `transfer` moves the old lead's open questions, its
  workers' parent link and its undelivered mail to the new lead.

Prompts are bounded: a lead lives as long as the order and re-reads its first prompt at every
wake (design 3.5), so the handover lists at most `MAX_LINES` lines per section.
"""

import json
import sqlite3
from pathlib import Path
from typing import Any

from . import db, gitcmd, layout, questions

MAX_LINES = 20
LINE_MAX = 200
#: Events a replacement lead is shown, most recent last
RECENT_EVENTS = 15
#: Commits of a lost worker's branch quoted in its respawn brief
MAX_COMMITS = 20
OPEN_QUESTION = ("open", "claimed")
LIVE_SESSION = ("spawning", "working", "idle", "parked")


def _clip(text: Any, n: int = LINE_MAX) -> str:
    one = " ".join(str(text).split())
    return one if len(one) <= n else one[: n - 3] + "..."


def _cluster_branch(order: sqlite3.Row) -> str:
    return layout.cluster_branch(order["cluster_id"], order["default_branch"])


#: Rules the real runs showed a lead needs from its first message
LEAD_RULES = ("A task whose PR cannot get a required check (`ci_not_reported`, a CI timeout) "
              "is reported to the user with `cluster ask`, never waited on forever. Once every "
              "task is merged, finish with the summary as the PR body, across lines inside the "
              "quotes, each heading this order requires on its own line:\n"
              "cluster complete --summary '<what it delivered>\n\n## <heading>\n<text>'\n"
              "Additional client feedback can arrive as mail during a round: fold it into the "
              "open tasks or a new task before you complete, then say what was done about "
              "each with `cluster complete --feedback-handled '<one line each>'`.")


def lead_prompt(order: sqlite3.Row) -> str:
    """The lead's first message: the order's id, title and brief, and `LEAD_RULES`"""
    return (f"Order {order['order_id']}: {order['title']}\n"
            f"Cluster {order['cluster_id']}; integration branch {_cluster_branch(order)}; "
            f"records: `cluster status --order {order['order_id']}`.\n{LEAD_RULES}\n\n"
            f"{order['brief']}")


def worker_brief(order: sqlite3.Row, task: sqlite3.Row) -> str:
    """A worker's first message: its brief, its own branch and the PR's base"""
    branch = task["branch"] or layout.task_branch(order["cluster_id"], task["task_id"],
                                                  order["default_branch"])
    return (f"Task {task['task_id']}: {task['title']}\n"
            f"Your branch: {branch}. Open your PR into {_cluster_branch(order)} "
            f"(`--base {_cluster_branch(order)}`), then `cluster delivered --pr <n>`.\n\n"
            f"{task['brief']}")


def branch_commits(order: sqlite3.Row, task: sqlite3.Row, home: Path | None) -> list[str]:
    """The task branch's own commits on the remote (one line each), newest first; empty when
    the branch was never pushed or the clone is gone"""
    clone = layout.clone_dir(order["cluster_id"], home)
    branch = task["branch"]
    if not branch or not (clone / ".git").is_dir():
        return []
    gitcmd.run("fetch", "-q", "origin", cwd=clone, check=False)
    p = gitcmd.run("log", "--oneline", f"-{MAX_COMMITS}",
                   f"refs/remotes/origin/{_cluster_branch(order)}..refs/remotes/origin/{branch}",
                   cwd=clone, check=False)
    return [_clip(line) for line in p.stdout.splitlines() if line.strip()] if (
        p.returncode == 0) else []


def respawn_brief(conn: sqlite3.Connection, order: sqlite3.Row, task: sqlite3.Row,
                  home: Path | None, *, attempt: int) -> str:
    """The brief of a worker started again after its predecessor was lost"""
    commits = branch_commits(order, task, home)
    done = [f"- task state: {task['state']}" + (f", PR #{task['pr']}" if task["pr"] else "")]
    if commits:
        done.append("- commits already on your branch (newest first):")
        done += [f"  {c}" for c in commits]
    else:
        done.append("- no commits of this task are on the remote yet")
    asked = conn.execute(
        "SELECT q.question_id, q.text, q.state, q.answer FROM questions q JOIN sessions s"
        " ON s.session_id = q.asker_session_id WHERE s.task_id = ? ORDER BY q.created_at",
        (task["task_id"],)).fetchall()
    for q in asked[-MAX_LINES:]:
        done.append(f"- earlier question {q['question_id']} ({q['state']}): {_clip(q['text'])}"
                    + (f" -> answer: {_clip(q['answer'])}" if q["answer"] else ""))
    return (f"{worker_brief(order, task)}\n\n---\nThe previous session on this task was lost "
            f"(restart {attempt}). Your worktree is the one it used: check `git status` and "
            f"`git log` before changing anything, and carry on from there.\nWhat was done:\n"
            + "\n".join(done))


def _event_line(row: sqlite3.Row) -> str | None:
    p = json.loads(row["payload"])
    kind = row["type"]
    if kind == "task_state":
        return f"task {p.get('task_id')}: {p.get('from')} -> {p.get('to')} ({p.get('reason')})"
    if kind in ("integrated", "needs_repair", "ready_for_main", "merged", "synced"):
        keys = ("task_id", "pr", "cause", "method", "merge_sha", "main_sha")
        return f"{kind}: " + ", ".join(f"{k} {p[k]}" for k in keys if p.get(k) is not None)
    if kind in ("question", "escalated", "answered", "question_withdrawn"):
        return f"{kind} {p.get('question_id')}" + (
            f": {_clip(p.get('text'), 120)}" if p.get("text") else "")
    if kind == "cluster_state":
        return f"order: {p.get('from')} -> {p.get('to')} ({p.get('reason')})"
    return None


def handover_prompt(conn: sqlite3.Connection, order: sqlite3.Row, old_lead: str | None,
                    replacement: int) -> str:
    """A replacement lead's first message, from records only"""
    oid = order["order_id"]
    lines = [lead_prompt(order), "", "---",
             f"You replace this order's lead (replacement {replacement}): its session "
             f"{old_lead or '(none)'} was lost. Nothing of its conversation survives; this is "
             f"what the records say. Order state: {order['state']}."]
    tasks = conn.execute("SELECT task_id, kind, title, state, reason, pr FROM tasks WHERE"
                         " order_id = ? ORDER BY created_at, rowid", (oid,)).fetchall()
    lines.append(f"Tasks ({len(tasks)}):" if tasks else "Tasks: none yet.")
    for t in tasks[:MAX_LINES]:
        lines.append(f"- {t['task_id']} [{t['state']}{', ' + t['reason'] if t['reason'] else ''}]"
                     f"{' PR #' + str(t['pr']) if t['pr'] else ''}"
                     f"{' (' + t['kind'] + ')' if t['kind'] != 'work' else ''}: "
                     f"{_clip(t['title'], 120)}")
    if len(tasks) > MAX_LINES:
        lines.append(f"- ... {len(tasks) - MAX_LINES} more: `cluster status --order {oid}`")
    owned = conn.execute(
        "SELECT question_id, asker_session_id, text FROM questions WHERE order_id = ? AND"
        " state IN ('open', 'claimed') AND owner = ? ORDER BY created_at", (oid, old_lead)
    ).fetchall() if old_lead else []
    if owned:
        lines.append("Questions now yours (claim, then answer or escalate):")
        lines += [f"- {q['question_id']} from {q['asker_session_id']}: {_clip(q['text'])}"
                  for q in owned[:MAX_LINES]]
    mine = conn.execute(
        "SELECT question_id, state, text, answer FROM questions WHERE order_id = ? AND"
        " asker_session_id = ? AND (state IN ('open', 'claimed') OR (state = 'answered' AND"
        " answer_delivered_at IS NULL)) ORDER BY created_at", (oid, old_lead)
    ).fetchall() if old_lead else []
    waiting = [q for q in mine if q["state"] in ("open", "claimed")]
    answered = [q for q in mine if q["state"] == "answered"]
    if waiting:
        lines.append("Questions your predecessor asked, still open: now asked by you, their "
                     "answers come to you (`cluster wait`):")
        lines += [f"- {q['question_id']} [{q['state']}]: {_clip(q['text'])}"
                  for q in waiting[:MAX_LINES]]
    if answered:
        lines.append("Questions your predecessor asked, answered after it was lost:")
        lines += [f"- {q['question_id']}: {_clip(q['text'])} -> answer: {_clip(q['answer'])}"
                  for q in answered[:MAX_LINES]]
    unread = conn.execute(
        "SELECT id, sender, body FROM messages WHERE order_id = ? AND delivered_at IS NULL"
        " AND (to_session_id IS NULL OR to_session_id = ?) ORDER BY id",
        (oid, old_lead)).fetchall()
    if unread:
        lines.append(f"Unread messages: {len(unread)}; `cluster wait` shows them.")
    recent = conn.execute("SELECT type, payload FROM events WHERE order_id = ? ORDER BY id DESC"
                          " LIMIT 200", (oid,)).fetchall()
    shown = [line for line in (_event_line(r) for r in recent) if line][:RECENT_EVENTS]
    if shown:
        lines.append("Recent events (oldest first):")
        lines += [f"- {_clip(s)}" for s in reversed(shown)]
    lines.append("Carry on from here: start `cluster wait` in the background, handle what it "
                 "prints; complete the order when every task is terminal.")
    return "\n".join(lines)


def transfer(conn: sqlite3.Connection, order_id: str, old_lead: str, new_lead: str,
             now: float) -> dict[str, Any]:
    """Inside the caller's write: the old lead's open questions (as owner, and the ones it
    asked, as asker: never withdrawn), its workers' parent link and its undelivered mail go to
    the new lead; answers to the old lead's own questions are marked delivered (the handover
    prompt carried them)"""
    db.require_write(conn)
    moved = questions.reassign_owner(conn, old_lead, new_lead, now)
    asked = [r["question_id"] for r in conn.execute(
        "SELECT question_id FROM questions WHERE order_id = ? AND asker_session_id = ? AND"
        " state IN ('open', 'claimed') ORDER BY created_at", (order_id, old_lead)).fetchall()]
    conn.execute("UPDATE questions SET asker_session_id = ? WHERE order_id = ? AND"
                 " asker_session_id = ? AND state IN ('open', 'claimed')",
                 (new_lead, order_id, old_lead))
    marks = ",".join("?" * len(LIVE_SESSION))
    parents = conn.execute(f"UPDATE sessions SET parent_session_id = ? WHERE order_id = ? AND"
                           f" parent_session_id = ? AND state IN ({marks})",
                           (new_lead, order_id, old_lead, *LIVE_SESSION)).rowcount
    mail = conn.execute("UPDATE messages SET to_session_id = ? WHERE order_id = ? AND"
                        " to_session_id = ? AND delivered_at IS NULL",
                        (new_lead, order_id, old_lead)).rowcount
    answered = [r["question_id"] for r in conn.execute(
        "SELECT question_id FROM questions WHERE asker_session_id = ? AND state = 'answered'"
        " AND answer_delivered_at IS NULL", (old_lead,)).fetchall()]
    for qid in answered:
        questions.deliver_answer(conn, qid, now, via="handover")
    return {"questions": moved, "asked": asked, "parents": parents, "messages": mail,
            "answers": answered}

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
