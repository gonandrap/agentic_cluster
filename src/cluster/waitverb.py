"""`cluster wait [--timeout N]`: the command a session leaves running in the background so
that its end wakes the session (design 3.4; **fact, probes B and step 6:** a finished
background command starts a wake turn with nobody attached)

It blocks in one process until something is there for its session, then prints a compact
digest and exits 0. Things for a session:

- an **answer** to a question it asked (delivered here: the asker un-parks);
- a **message** addressed to it (marked delivered, `via='wait'`);
- **events** after its cursor (`sessions.events_after`) that concern it: for a lead, a question
  it now owns (asked, escalated to it), its question moving up, a late answer refused on its
  question, a withdrawal, a task failing, cancelled or delivered, `integrated`,
  `needs_repair`, its order changing state (feedback sends it back to `running`); for a worker
  or integrator, its own task's repair, integration or end.

**Cheap.** Every `POLL_S` it reads SQLite's `data_version` (a counter in shared memory, no
query); only when another connection has committed since does it look for items (three indexed
queries). No write happens while nothing is there. A store that disappears or is replaced
(restart) is reopened; a locked store is retried.

**Bounded.** One line per item, each at most `LINE_MAX` characters, the whole digest at most
`DIGEST_MAX` characters (about 300 tokens: a lead's measured start context is about 6.6K, and
every wake re-reads what it printed). What does not fit stays for the next wait; the last line
says so. Lines carry ids (`q-...`, `t-...`, message ids) to fetch detail with `cluster status`.

**Exactly once.** Selecting, printing and marking happen in one BEGIN IMMEDIATE transaction:
the cursor advances only past events it printed (or skipped as not this session's), messages and
answers are marked only when printed. Two concurrent waits of one session serialise on the
write lock; the second sees what is left.

Timeout: exit 1 with `{ok: false, error: "timed_out"}`, distinct from a digest (exit 0).
"""

import json
import os
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import CONTRACT, db, home, mailbox, questions
from .errors import Busy

POLL_S = 2.0
#: Look for items at least this often even when `data_version` did not move
FULL_CHECK_S = 30.0
LINE_MAX = 200
DIGEST_MAX = 1200
SCAN_LIMIT = 500
TERMINAL_TASK = ("integrated", "failed", "cancelled")


def _clip(text: str, n: int = LINE_MAX) -> str:
    one = " ".join(str(text).split())
    return one if len(one) <= n else one[: n - 3] + "..."


@dataclass
class Digest:
    lines: list[str] = field(default_factory=list)
    items: list[dict[str, Any]] = field(default_factory=list)
    more: bool = False
    size: int = 0

    def fits(self, line: str) -> bool:
        return self.size + len(line) + 1 <= DIGEST_MAX - 40  # room for the "more" line

    def add(self, kind: str, ref: Any, line: str) -> bool:
        line = _clip(line)
        if not self.fits(line):
            self.more = True
            return False
        self.lines.append(line)
        self.items.append({"kind": kind, "ref": ref, "line": line})
        self.size += len(line) + 1
        return True

    def text(self) -> str:
        out = list(self.lines)
        if self.more:
            out.append("more waiting: start cluster wait again")
        return "\n".join(out)


def _question_text(conn: sqlite3.Connection, qid: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM questions WHERE question_id = ?", (qid,)).fetchone()


def _asker(conn: sqlite3.Connection, sid: str) -> str:
    row = conn.execute("SELECT task_id, role FROM sessions WHERE session_id = ?",
                       (sid,)).fetchone()
    if row is None:
        return sid
    return row["task_id"] or row["role"]


def event_line(conn: sqlite3.Connection, s: sqlite3.Row, ev: dict[str, Any]) -> str | None:
    """The digest line for one event, or None when it does not concern session `s`"""
    me, kind = s["session_id"], ev["type"]
    lead = s["role"] == "lead"
    task = ev.get("task_id")
    mine = lead or (task is not None and task == s["task_id"])
    if kind == "question" and ev.get("owner") == me:
        return (f"question {ev['question_id']} from {_asker(conn, ev['asker_session_id'])}: "
                f"{ev.get('text', '')} (claim/answer/escalate it)")
    if kind == "escalated":
        q = _question_text(conn, ev["question_id"])
        text = q["text"] if q else ""
        if ev.get("to_owner") == me:
            return f"question {ev['question_id']} reached you ({ev.get('cause')}): {text}"
        if ev.get("from_owner") == me:
            return (f"question {ev['question_id']} moved up from you to {ev.get('to_owner')}"
                    f" ({ev.get('cause')})")
        return None
    if kind == "answer_refused" and ev.get("current_owner") == me:
        return (f"late answer to {ev['question_id']} by {ev.get('by')} refused, it is yours: "
                f"{ev.get('text', '')}")
    if kind == "question_withdrawn":
        q = _question_text(conn, ev["question_id"])
        if q is not None and q["owner"] == me:
            return f"question {ev['question_id']} withdrawn ({ev.get('reason')})"
        return None
    if kind == "task_state" and mine:
        to = ev.get("to")
        if to in ("failed", "cancelled"):
            return f"task {task} {to} ({ev.get('reason')})"
        if lead and to == "in_queue":
            return f"task {task} delivered PR {ev.get('pr')}"
        return None
    if kind == "integrated" and mine:
        return f"task {task} integrated PR {ev.get('pr')}"
    if kind == "needs_repair" and mine:
        return f"task {task} PR {ev.get('pr')} needs repair: {ev.get('cause')}"
    if kind == "cluster_state" and lead and ev.get("to") in ("running", "paused", "cancelled",
                                                             "failed"):
        if ev.get("to") == "running" and ev.get("from") == "paused":
            return f"order resumed ({ev.get('reason')})"
        return f"order {ev.get('from')} -> {ev.get('to')} ({ev.get('reason')})"
    return None


def floor_cursor(conn: sqlite3.Connection, s: sqlite3.Row) -> int:
    """A session's cursor; a fresh one (0) starts at its own creation, not the order's past"""
    if s["events_after"]:
        return int(s["events_after"])
    row = conn.execute("SELECT MAX(id) FROM events WHERE order_id = ? AND ts < ?",
                       (s["order_id"], s["created_at"])).fetchone()
    return int(row[0] or 0)


def has_items(conn: sqlite3.Connection, session_id: str) -> bool:
    """A cheap read: anything that might be for this session (no write)"""
    s = conn.execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
    if s is None:
        return False
    if mailbox.pending_for(conn, s):
        return True
    if conn.execute("SELECT 1 FROM questions WHERE asker_session_id = ? AND state = 'answered'"
                    " AND answer_delivered_at IS NULL LIMIT 1", (session_id,)).fetchone():
        return True
    return conn.execute("SELECT 1 FROM events WHERE order_id = ? AND id > ? LIMIT 1",
                        (s["order_id"], floor_cursor(conn, s))).fetchone() is not None


def collect(conn: sqlite3.Connection, session_id: str, now: float) -> Digest:
    """In one write: the digest for this session, marking exactly what it holds"""
    d = Digest()
    with db.write(conn):
        s = conn.execute("SELECT * FROM sessions WHERE session_id = ?",
                         (session_id,)).fetchone()
        if s is None:
            return d
        for q in conn.execute("SELECT * FROM questions WHERE asker_session_id = ? AND"
                              " state = 'answered' AND answer_delivered_at IS NULL"
                              " ORDER BY answered_at", (session_id,)).fetchall():
            line = f"answer to {q['question_id']} from {q['answered_by']}: {q['answer']}"
            if not d.add("answer", q["question_id"], line):
                break
            questions.deliver_answer(conn, q["question_id"], now)
        shown: list[int] = []
        if not d.more:
            for m in mailbox.pending_for(conn, s):
                if not d.add("message", m["id"], f"message {m['id']} from {m['sender']}: "
                                                 f"{m['body']}"):
                    break
                shown.append(m["id"])
        if mailbox.mark_delivered(conn, shown, "wait", now) != shown:
            raise RuntimeError("a message was delivered twice")
        cursor = start = floor_cursor(conn, s)
        if not d.more:
            for row in conn.execute(
                    "SELECT * FROM events WHERE order_id = ? AND id > ? ORDER BY id LIMIT ?",
                    (s["order_id"], cursor, SCAN_LIMIT)).fetchall():
                ev = {"type": row["type"], **json.loads(row["payload"])}
                line = event_line(conn, s, ev)
                if line is not None and not d.add(ev["type"], row["id"], line):
                    break
                cursor = row["id"]
        if cursor != start or not s["events_after"]:
            cur = conn.execute("UPDATE sessions SET events_after = ?, events_after_at = ?"
                               " WHERE session_id = ? AND events_after = ?",
                               (cursor, now, session_id, s["events_after"]))
            if cur.rowcount != 1:
                raise RuntimeError("the wait cursor moved under its own write")
    return d


def _set_waiting(conn: sqlite3.Connection, session_id: str, value: float | None) -> None:
    with db.write(conn):
        conn.execute("UPDATE sessions SET waiting_since = ? WHERE session_id = ?",
                     (value, session_id))


def _identity(path: Path) -> tuple[int, int] | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return st.st_dev, st.st_ino


def wait(session_id: str, timeout: float | None = None, *, poll: float = POLL_S,
         clock: Callable[[], float] = time.monotonic,
         sleep: Callable[[float], None] = time.sleep,
         wall: Callable[[], float] = db.now,
         path: Path | None = None) -> dict[str, Any]:
    """Block until there is a digest for `session_id` (or `timeout` seconds pass)"""
    path = path or home.db_path()
    start = clock()
    conn: sqlite3.Connection | None = None
    ident: tuple[int, int] | None = None
    version: int | None = None
    last_full = start
    waiting_set = False
    try:
        while True:
            try:
                if conn is None or _identity(path) != ident:
                    if conn is not None:
                        conn.close()
                    conn, version = db.connect(path), None
                    ident = _identity(path)
                    if not waiting_set:
                        _set_waiting(conn, session_id, wall())
                        waiting_set = True
                now_v = conn.execute("PRAGMA data_version").fetchone()[0]
                if now_v != version or clock() - last_full >= FULL_CHECK_S:
                    version, last_full = now_v, clock()
                    row = conn.execute("SELECT state FROM sessions WHERE session_id = ?",
                                       (session_id,)).fetchone()
                    if row is None or row["state"] in ("ended", "lost"):
                        return {"ok": False, "error": "invalid_state", "contract": CONTRACT,
                                "state": row["state"] if row else None}
                    if has_items(conn, session_id):
                        d = collect(conn, session_id, wall())
                        if d.lines:
                            return {"ok": True, "contract": CONTRACT, "items": d.items,
                                    "more": d.more, "digest": d.text()}
                        version = None  # look again next tick: the scan may have stopped short
            except Busy:
                pass  # locked past the deadline: look again next tick
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc) and "busy" not in str(exc):
                    if conn is not None:
                        conn.close()
                    conn = None
            except sqlite3.DatabaseError:
                if conn is not None:
                    conn.close()
                conn = None
            if timeout is not None and clock() - start >= timeout:
                return {"ok": False, "error": "timed_out", "contract": CONTRACT,
                        "timeout": timeout}
            sleep(poll)
    finally:
        if conn is not None:
            try:
                if waiting_set:
                    _set_waiting(conn, session_id, None)
            except sqlite3.Error:
                pass
            conn.close()
