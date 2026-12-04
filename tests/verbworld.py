"""A running order with a lead, a worker, an integrator and a reviewer, and a way to call a
session verb the way a session does: the hook's `verb_calls` record first, then the command"""

import json
import shlex
import sqlite3
from collections.abc import Callable
from typing import Any

import rows

from cluster import db

CID = "k-0000000a"
ORDER = "o-1"
LEAD, WORKER, INTEGRATOR, REVIEWER = "s-0000lead", "s-00worker", "s-000integ", "s-0000revw"
T1, T2 = "t-00000001", "t-00000002"
BRANCH1 = f"work/{CID}/{T1}"
BRANCH2 = f"work/{CID}/{T2}"


def claude_id(sid: str) -> str:
    return f"claude-{sid}"


def add_session(conn: sqlite3.Connection, sid: str, role: str, *, order_id: str = ORDER,
                task_id: str | None = None, parent: str | None = None, state: str = "working",
                created_at: float = 1.0) -> None:
    with db.write(conn):
        conn.execute(
            "INSERT INTO sessions (session_id, name, claude_session_id, order_id, task_id, role,"
            " parent_session_id, state, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (sid, f"name-{sid}", claude_id(sid), order_id, task_id, role, parent, state,
             created_at))


def add_task(conn: sqlite3.Connection, task_id: str, state: str = "running",
             order_id: str = ORDER, cluster_id: str = CID) -> None:
    with db.write(conn):
        conn.execute(
            "INSERT INTO tasks (task_id, order_id, kind, title, brief, state, branch, created_at,"
            " updated_at) VALUES (?, ?, 'work', 't', 'b', ?, ?, 1, 1)",
            (task_id, order_id, state, f"work/{cluster_id}/{task_id}"))


def world(conn: sqlite3.Connection) -> None:
    rows.order(conn, ORDER, state="running", cluster_id=CID)
    add_task(conn, T1)
    add_task(conn, T2)
    add_session(conn, LEAD, "lead")
    add_session(conn, WORKER, "worker", task_id=T1, parent=LEAD)
    add_session(conn, INTEGRATOR, "integrator", task_id=T2, parent=LEAD)
    add_session(conn, REVIEWER, "reviewer", parent=LEAD)


_uses = iter(range(1, 10**9))


def record(conn: sqlite3.Connection, sid: str, *args: str, claude: str | None = None,
           use_id: str | None = None, at: float | None = None, json_flag: bool = True) -> str:
    """What PreToolUse writes before an allowed `cluster` command runs"""
    use_id = use_id or f"toolu_{next(_uses)}"
    words = ["cluster", *args, *(["--json"] if json_flag else [])]
    with db.write(conn):
        conn.execute("INSERT INTO verb_calls (tool_use_id, claude_session_id, session_id,"
                     " command, created_at) VALUES (?, ?, ?, ?, ?)",
                     (use_id, claude or claude_id(sid), sid, shlex.join(words),
                      db.now() if at is None else at))
    return use_id


def caller(conn: sqlite3.Connection, cli: Callable[..., tuple[int, dict[str, Any]]]):
    """`as_(sid, *args)`: record and run `cluster <args> --json` as session `sid`"""

    def as_(sid: str, *args: str, **kw: Any) -> tuple[int, dict[str, Any]]:
        record(conn, sid, *args, **kw)
        return cli(*args)

    return as_


def events_of(conn: sqlite3.Connection, type_: str) -> list[dict[str, Any]]:
    return [{"id": r["id"], **json.loads(r["payload"])} for r in conn.execute(
        "SELECT id, payload FROM events WHERE type = ? ORDER BY id", (type_,))]


def state(conn: sqlite3.Connection, table: str, key: str, value: str) -> str:
    return conn.execute(f"SELECT state FROM {table} WHERE {key} = ?", (value,)).fetchone()[0]
