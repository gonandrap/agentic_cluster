# cluster hook protocol 1
"""`cluster wait [--timeout N]`: the command a session leaves running in the background so
that its end wakes the session (design 3.4; **fact, probes B and step 6:** a finished
background command starts a wake turn with nobody attached)

It blocks in one process until something is there for its session, then prints a compact
digest and exits 0. Things for a session:

- an **answer** to a question it asked;
- a **message** addressed to it;
- **events** after its cursor (`sessions.events_after`) that concern it: for a lead, a question
  it now owns (asked, escalated to it), its question moving up, a late answer refused on its
  question, a withdrawal, a task failing, cancelled or delivered, `integrated`,
  `needs_repair`, its order changing state (feedback sends it back to `running`); for a worker
  or integrator, its own task's repair, integration or end.

**Whole or preview.** An answer or message that fits its line unchanged (one line, at most
`LINE_MAX` characters) is printed whole and marked delivered (`via='wait'`). A longer one gets a
preview line naming its id and the read verb (`cluster question show <qid>`, `cluster inbox
--id <id>`), and is NOT marked: the session reads it whole with that verb, which is the
delivery. Until then it stays pending and every wait shows its preview again (the id makes the
repeat recognisable). An answer always reaches its asker complete.

**Bounded.** At most `DIGEST_MAX` characters (about 300 tokens: a lead's measured start context
is about 6.6K, and every wake re-reads what it printed). What does not fit stays for the next
wait; the last line says so. Event lines carry ids to fetch detail with `cluster status`.

**Exactly once, print before commit.** Selecting, marking and advancing the cursor happen in
one BEGIN IMMEDIATE transaction, and the digest is printed and flushed before that transaction
commits: a crash before the commit rolls everything back and the next wait prints it again
(at-least-once, recognisable by id); a print never goes out without its marks being attempted.
Two waits of one session cannot run at once: the second is refused (`already_waiting`) while the
first's `waiting_since` heartbeat is fresh (`STALE_WAIT_S`).

**Cheap.** Every `POLL_S` it reads SQLite's `data_version` (a counter in shared memory, no
query); only when another connection has committed since does it look for items (three indexed
queries). The only write while nothing comes is the heartbeat every `FULL_CHECK_S`. A store
that disappears or is replaced (restart) is reopened; a locked store is retried.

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
from .errors import Busy, VerbError

POLL_S = 2.0
#: Look for items at least this often even when `data_version` did not move; heartbeat too
FULL_CHECK_S = 30.0
#: A `waiting_since` older than this belongs to a wait that died
STALE_WAIT_S = 3 * FULL_CHECK_S
LINE_MAX = 200
PREVIEW = 80
DIGEST_MAX = 1200
SCAN_LIMIT = 500

Emit = Callable[["Digest"], None]


def _clip(text: str, n: int = LINE_MAX) -> str:
    one = " ".join(str(text).split())
    return one if len(one) <= n else one[: n - 3] + "..."


def _whole(line: str) -> bool:
    """True when the line prints unchanged: one line, within the limit"""
    return "\n" not in line and "\r" not in line and len(line) <= LINE_MAX


@dataclass
class Digest:
    lines: list[str] = field(default_factory=list)
    items: list[dict[str, Any]] = field(default_factory=list)
    more: bool = False
    size: int = 0

    def fits(self, line: str) -> bool:
        return self.size + len(line) + 1 <= DIGEST_MAX - 40  # room for the "more" line

    def add(self, kind: str, ref: Any, line: str, whole: bool = True) -> bool:
        line = _clip(line)
        if not self.fits(line):
            self.more = True
            return False
        self.lines.append(line)
        self.items.append({"kind": kind, "ref": ref, "line": line, "whole": whole})
        self.size += len(line) + 1
        return True

    def text(self) -> str:
        out = list(self.lines)
        if self.more:
            out.append("more waiting: start cluster wait again")
        return "\n".join(out)


def _question(conn: sqlite3.Connection, qid: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM questions WHERE question_id = ?", (qid,)).fetchone()


def _asker(conn: sqlite3.Connection, sid: str) -> str:
    row = conn.execute("SELECT task_id, role FROM sessions WHERE session_id = ?",
                       (sid,)).fetchone()
    if row is None:
        return sid
    return row["task_id"] or row["role"]


def _preview(text: str) -> str:
    return _clip(text, PREVIEW)


def event_line(conn: sqlite3.Connection, s: sqlite3.Row, ev: dict[str, Any]) -> str | None:
    """The digest line for one event, or None when it does not concern session `s`. Text that
    may be long (a question, a refused answer) is a preview: `cluster question show` reads it"""
    me, kind = s["session_id"], ev["type"]
    lead = s["role"] == "lead"
    task = ev.get("task_id")
    mine = lead or (task is not None and task == s["task_id"])
    if kind == "question" and ev.get("owner") == me:
        return (f"question {ev['question_id']} from {_asker(conn, ev['asker_session_id'])}"
                f" (claim/answer/escalate; whole: cluster question show {ev['question_id']}): "
                f"{_preview(ev.get('text', ''))}")
    if kind == "escalated":
        q = _question(conn, ev["question_id"])
        text = q["text"] if q else ""
        if ev.get("to_owner") == me:
            return (f"question {ev['question_id']} reached you ({ev.get('cause')}; whole: "
                    f"cluster question show {ev['question_id']}): {_preview(text)}")
        if ev.get("from_owner") == me:
            return (f"question {ev['question_id']} moved up from you to {ev.get('to_owner')}"
                    f" ({ev.get('cause')})")
        return None
    if kind == "answer_refused" and ev.get("current_owner") == me:
        return (f"late answer to {ev['question_id']} by {ev.get('by')} refused, it is yours: "
                f"{_preview(ev.get('text', ''))}")
    if kind == "question_withdrawn":
        q = _question(conn, ev["question_id"])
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
    return s is not None and _pending(conn, s)


def _pending(conn: sqlite3.Connection, s: sqlite3.Row) -> bool:
    session_id = s["session_id"]
    if mailbox.pending_for(conn, s):
        return True
    if conn.execute("SELECT 1 FROM questions WHERE asker_session_id = ? AND state = 'answered'"
                    " AND answer_delivered_at IS NULL LIMIT 1", (session_id,)).fetchone():
        return True
    return _events_pending(conn, s)


def _events_pending(conn: sqlite3.Connection, s: sqlite3.Row) -> bool:
    """An event past the cursor that this session's digest prints a line for. Events that print
    nothing for it (an `answered`, the asker's `answer_delivered`, the un-park's `session` and
    `task_state`, ...) are no item: they would wake an idle lead (the supervisor's LEAD_ITEMS
    resume) for an empty digest. A full scan window counts as an item, so `collect` moves the
    cursor past it"""
    found = conn.execute("SELECT type, payload FROM events WHERE order_id = ? AND id > ?"
                         " ORDER BY id LIMIT ?",
                         (s["order_id"], floor_cursor(conn, s), SCAN_LIMIT)).fetchall()
    if len(found) >= SCAN_LIMIT:
        return True
    return any(event_line(conn, s, {"type": r["type"], **json.loads(r["payload"])}) is not None
               for r in found)


def collect(conn: sqlite3.Connection, session_id: str, now: float,
            emit: Emit | None = None) -> Digest:
    """In one write: the digest for this session, marking exactly what it holds whole. With
    `emit`, the digest is handed to it (printed and flushed) before the commit; if it raises,
    nothing is marked. A plain read first: with nothing to mark (no answer, mail or event
    past the cursor, `floor_cursor` for a fresh one) no write lock is taken, so many idle
    waiters polling never starve a real writer (SQLite does not queue writers)"""
    d = Digest()
    s = conn.execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
    if s is None or not _pending(conn, s):
        return d
    with db.write(conn):
        s = conn.execute("SELECT * FROM sessions WHERE session_id = ?",
                         (session_id,)).fetchone()
        if s is None:
            return d
        for q in conn.execute("SELECT * FROM questions WHERE asker_session_id = ? AND"
                              " state = 'answered' AND answer_delivered_at IS NULL"
                              " ORDER BY answered_at", (session_id,)).fetchall():
            qid, by = q["question_id"], questions.answered_by_phrase(conn, q)
            line = f"answer to {qid} from {by}: {q['answer']}"
            if _whole(line):
                if not d.add("answer", qid, line):
                    break
                questions.deliver_answer(conn, qid, now, via="wait")
            elif not d.add("answer", qid, f"answer to {qid} from {by} ({len(q['answer'])} chars;"
                           f" read it whole: cluster question show {qid}):"
                           f" {_preview(q['answer'])}", whole=False):
                break
        shown: list[int] = []
        if not d.more:
            for m in mailbox.pending_for(conn, s):
                line = f"message {m['id']} from {m['sender']}: {m['body']}"
                if _whole(line):
                    if not d.add("message", m["id"], line):
                        break
                    shown.append(m["id"])
                elif not d.add("message", m["id"], f"message {m['id']} from {m['sender']}"
                               f" ({len(m['body'])} chars; read it whole: cluster inbox --id"
                               f" {m['id']}): {_preview(m['body'])}", whole=False):
                    break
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
        if d.lines and emit is not None:
            emit(d)  # printed and flushed before the commit
    return d


def claim_wait(conn: sqlite3.Connection, session_id: str, now: float) -> float:
    """Mark this session as waiting; `already_waiting` while another wait's heartbeat is
    fresh. Returns the stamp to heartbeat and release with"""
    with db.write(conn):
        cur = conn.execute("UPDATE sessions SET waiting_since = ? WHERE session_id = ? AND"
                           " (waiting_since IS NULL OR waiting_since < ?)",
                           (now, session_id, now - STALE_WAIT_S))
        if cur.rowcount != 1:
            row = conn.execute("SELECT waiting_since FROM sessions WHERE session_id = ?",
                               (session_id,)).fetchone()
            raise VerbError("already_waiting", session_id=session_id,
                            waiting_since=row["waiting_since"] if row else None,
                            detail="a cluster wait of this session is already running")
    return now


def _heartbeat(conn: sqlite3.Connection, session_id: str, mine: float, now: float) -> float:
    with db.write(conn):
        cur = conn.execute("UPDATE sessions SET waiting_since = ? WHERE session_id = ? AND"
                           " waiting_since = ?", (now, session_id, mine))
    return now if cur.rowcount == 1 else mine


def _release(conn: sqlite3.Connection, session_id: str, mine: float) -> None:
    with db.write(conn):
        conn.execute("UPDATE sessions SET waiting_since = NULL WHERE session_id = ? AND"
                     " waiting_since = ?", (session_id, mine))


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
         path: Path | None = None, emit: Emit | None = None) -> dict[str, Any]:
    """Block until there is a digest for `session_id` (or `timeout` seconds pass). `emit`
    prints the digest before its marks commit"""
    path = path or home.db_path()
    start = clock()
    conn: sqlite3.Connection | None = db.connect(path)
    ident = _identity(path)
    version: int | None = None
    last_full = start
    mine = claim_wait(conn, session_id, wall())
    try:
        while True:
            try:
                if conn is None or _identity(path) != ident:
                    if conn is not None:
                        conn.close()
                    conn, version = db.connect(path), None
                    ident = _identity(path)
                now_v = conn.execute("PRAGMA data_version").fetchone()[0]
                full = clock() - last_full >= FULL_CHECK_S
                if full:
                    mine = _heartbeat(conn, session_id, mine, wall())
                if now_v != version or full:
                    version, last_full = now_v, clock()
                    row = conn.execute("SELECT state FROM sessions WHERE session_id = ?",
                                       (session_id,)).fetchone()
                    if row is None or row["state"] in ("ended", "lost"):
                        return {"ok": False, "error": "invalid_state", "contract": CONTRACT,
                                "state": row["state"] if row else None}
                    if has_items(conn, session_id):
                        d = collect(conn, session_id, wall(), emit)
                        if d.lines:
                            return {"ok": True, "contract": CONTRACT, "items": d.items,
                                    "more": d.more, "digest": d.text(),
                                    "emitted": emit is not None}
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
        try:
            if conn is None:
                conn = db.connect(path)
            _release(conn, session_id, mine)
        except (sqlite3.Error, VerbError):
            pass
        if conn is not None:
            conn.close()

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
