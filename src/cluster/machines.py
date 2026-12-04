"""The state machines (design 2.4) and the one transition function each

Every state change is a compare-and-set `UPDATE ... SET state=:to WHERE key=:id AND
state=:from` plus any owner or deadline guards, inside the caller's BEGIN IMMEDIATE
transaction, with its event appended in that same transaction. A move the table does not list
raises `IllegalTransition`; a compare-and-set that matches no row raises `StateChanged` with the
current state. Nothing else in the package writes a `state` column.
"""

import json
import re
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from . import db, events
from .errors import IllegalTransition, StateChanged


@dataclass(frozen=True)
class Machine:
    name: str
    table: str
    key: str
    moves: Mapping[str, frozenset[str]]
    stamps_updated_at: bool = False

    @property
    def states(self) -> frozenset[str]:
        return frozenset(self.moves)

    @property
    def terminal(self) -> frozenset[str]:
        return frozenset(s for s, nxt in self.moves.items() if not nxt)

    def legal(self, frm: str, to: str) -> bool:
        return to in self.moves.get(frm, frozenset())

    def check(self, frm: str, to: str) -> None:
        if not self.legal(frm, to):
            raise IllegalTransition(self.name, frm, to)


def _table(**moves: Sequence[str]) -> dict[str, frozenset[str]]:
    return {state: frozenset(nxt) for state, nxt in moves.items()}


#: Cluster (one per order; the order's state is the cluster's), design 2.4
CLUSTER = Machine("cluster", "orders", "order_id", _table(
    held=("starting", "cancelled"),
    starting=("running", "failed", "cancelled"),
    running=("paused", "finishing", "cancelled", "failed"),
    paused=("running", "cancelled"),
    finishing=("ready_for_main", "running", "cancelled", "failed"),
    ready_for_main=("merged", "finishing", "running", "cancelled"),
    merged=(), cancelled=(), failed=(),
), stamps_updated_at=True)

#: Task, design 2.4
TASK = Machine("task", "tasks", "task_id", _table(
    pending=("running", "failed", "cancelled"),
    running=("asking", "in_queue", "failed", "cancelled"),
    asking=("running", "failed", "cancelled"),
    in_queue=("repair", "integrated", "failed", "cancelled"),
    repair=("in_queue", "failed", "cancelled"),
    integrated=(), failed=(), cancelled=(),
), stamps_updated_at=True)

#: Question, design 2.4: `open -> open` is escalation to the owner's parent
QUESTION = Machine("question", "questions", "question_id", _table(
    open=("claimed", "answered", "open", "withdrawn"),
    claimed=("answered", "open", "withdrawn"),
    answered=(), withdrawn=(),
))

#: Session, design 2.4 names the states only; the moves are this step's choice
SESSION = Machine("session", "sessions", "session_id", _table(
    spawning=("working", "idle", "parked", "ended", "lost"),
    working=("idle", "parked", "ended", "lost"),
    idle=("working", "ended", "lost"),
    parked=("working", "ended", "lost"),
    ended=(), lost=(),
))

#: Command, design 3.1: the supervisor applies `pending` rows
COMMAND = Machine("command", "commands", "command_id", _table(
    pending=("applied", "failed"),
    applied=(), failed=(),
))

#: Edge: dropped when its target dies or the lead overrides it (design 3.9)
EDGE = Machine("edge", "edges", "edge_id", _table(
    active=("dropped",),
    dropped=(),
))

MACHINES = (CLUSTER, TASK, QUESTION, SESSION, COMMAND, EDGE)

_IDENT = re.compile(r"^[a-z_]+$")
_OPS = frozenset({"=", "!=", "<", "<=", ">", ">=", "IS", "IS NOT"})

#: An extra compare-and-set condition: (column, operator, value)
Guard = tuple[str, str, Any]


def _ident(name: str) -> str:
    if not _IDENT.match(name):
        raise ValueError(f"bad column name {name!r}")
    return name


def _cas(conn: sqlite3.Connection, m: Machine, key: str, frm: str, to: str,
         guards: Sequence[Guard], sets: Mapping[str, Any], now: float) -> sqlite3.Row:
    """The compare-and-set every transition goes through; returns the row after the move"""
    m.check(frm, to)
    db.require_write(conn)
    assignments: dict[str, Any] = {**sets, "state": to}
    if m.stamps_updated_at:
        assignments.setdefault("updated_at", now)
    where = [f"{m.key} = ?", "state = ?"]
    params: list[Any] = [*assignments.values(), key, frm]
    for column, op, value in guards:
        if op not in _OPS:
            raise ValueError(f"bad guard operator {op!r}")
        where.append(f"{_ident(column)} {op} ?")
        params.append(value)
    set_sql = ", ".join(f"{_ident(c)} = ?" for c in assignments)
    cur = conn.execute(f"UPDATE {m.table} SET {set_sql} WHERE {' AND '.join(where)}", params)
    if cur.rowcount != 1:
        row = conn.execute(f"SELECT state FROM {m.table} WHERE {m.key} = ?", (key,)).fetchone()
        raise StateChanged(row["state"] if row else None)
    return conn.execute(f"SELECT * FROM {m.table} WHERE {m.key} = ?", (key,)).fetchone()


def move_order(conn: sqlite3.Connection, order_id: str, frm: str, to: str, *,
               reason: str | None = None, guards: Sequence[Guard] = (),
               sets: Mapping[str, Any] | None = None, now: float | None = None) -> sqlite3.Row:
    """The cluster machine's transition; emits `cluster_state`"""
    ts = db.now() if now is None else now
    row = _cas(conn, CLUSTER, order_id, frm, to, guards, {"reason": reason, **(sets or {})}, ts)
    events.append(conn, "cluster_state", project=row["project"], order_id=order_id,
                  cluster_id=row["cluster_id"], ts=ts, **{"from": frm, "to": to, "reason": reason})
    return row


def move_task(conn: sqlite3.Connection, task_id: str, frm: str, to: str, *,
              reason: str | None = None, guards: Sequence[Guard] = (),
              sets: Mapping[str, Any] | None = None, now: float | None = None) -> sqlite3.Row:
    """The task machine's transition; emits `task_state`"""
    ts = db.now() if now is None else now
    row = _cas(conn, TASK, task_id, frm, to, guards, {"reason": reason, **(sets or {})}, ts)
    events.append_for_order(conn, "task_state", row["order_id"], ts=ts, task_id=task_id,
                            reason=reason, pr=row["pr"], **{"from": frm, "to": to})
    return row


_QUESTION_EVENT = {"claimed": "claimed", "answered": "answered", "open": "escalated",
                   "withdrawn": "question_withdrawn"}


def move_question(conn: sqlite3.Connection, question_id: str, frm: str, to: str, *,
                  guards: Sequence[Guard] = (), sets: Mapping[str, Any] | None = None,
                  fields: Mapping[str, Any] | None = None,
                  now: float | None = None) -> sqlite3.Row:
    """The question machine's transition; emits `claimed`, `answered`, `escalated` or
    `question_withdrawn` with `question_id` plus the caller's `fields` (design 2.3)"""
    ts = db.now() if now is None else now
    row = _cas(conn, QUESTION, question_id, frm, to, guards, sets or {}, ts)
    events.append_for_order(conn, _QUESTION_EVENT[to], row["order_id"], ts=ts,
                            question_id=question_id, **(fields or {}))
    return row


def move_session(conn: sqlite3.Connection, session_id: str, frm: str, to: str, *,
                 guards: Sequence[Guard] = (), sets: Mapping[str, Any] | None = None,
                 fields: Mapping[str, Any] | None = None,
                 now: float | None = None) -> sqlite3.Row:
    """The session machine's transition; emits `session` with the row's identity and state"""
    ts = db.now() if now is None else now
    row = _cas(conn, SESSION, session_id, frm, to, guards, sets or {}, ts)
    events.append_for_order(
        conn, "session", row["order_id"], ts=ts, session_id=session_id, role=row["role"],
        task_id=row["task_id"], parent_session_id=row["parent_session_id"], state=to,
        transcript_path=row["transcript_path"], **(fields or {}))
    return row


def move_command(conn: sqlite3.Connection, command_id: str, frm: str, to: str, *,
                 result: Any = None, error: str | None = None,
                 now: float | None = None) -> sqlite3.Row:
    """The command machine's transition; `failed` emits `command_failed`"""
    ts = db.now() if now is None else now
    sets = {"applied_at": ts, "error": error,
            "result": None if result is None else json.dumps(result, sort_keys=True)}
    row = _cas(conn, COMMAND, command_id, frm, to, (), sets, ts)
    if to == "failed":
        fields = {"command_id": command_id, "verb": row["verb"], "error": error}
        if row["order_id"]:
            events.append_for_order(conn, "command_failed", row["order_id"], ts=ts, **fields)
        else:
            events.append(conn, "command_failed", ts=ts, **fields)
    return row


def move_edge(conn: sqlite3.Connection, edge_id: str, frm: str, to: str, *, reason: str,
              now: float | None = None) -> sqlite3.Row:
    """The edge machine's transition; emits `edge_dropped`"""
    ts = db.now() if now is None else now
    row = _cas(conn, EDGE, edge_id, frm, to, (), {"reason": reason}, ts)
    events.append(conn, "edge_dropped", project=row["project"], ts=ts, edge_id=edge_id,
                  reason=reason)
    return row
