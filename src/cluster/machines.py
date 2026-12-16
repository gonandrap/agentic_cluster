# cluster hook protocol 1
"""The state machines (design 2.4) and the one transition function each

Every state change is a compare-and-set `UPDATE ... SET state=:to WHERE key=:id AND
state=:from` plus any owner or deadline guards, inside the caller's BEGIN IMMEDIATE
transaction, with its event appended in that same transaction. A move the table does not list
raises `IllegalTransition`; a compare-and-set that matches no row raises `StateChanged` with the
current state. A move that keeps the state (question escalation, `open -> open`) is a
compare-and-set only through its owner, so it must be guarded on the current owner and change
it. Nothing else in the package writes a `state` column.
"""

import json
import re
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from . import db, events, orderwait
from .errors import IllegalTransition, StateChanged


@dataclass(frozen=True)
class Machine:
    name: str
    table: str
    key: tuple[str, ...]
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
CLUSTER = Machine("cluster", "orders", ("order_id",), _table(
    held=("starting", "cancelled"),
    starting=("running", "failed", "cancelled"),
    running=("paused", "finishing", "cancelled", "failed"),
    paused=("running", "cancelled"),
    finishing=("ready_for_main", "running", "merged", "cancelled", "failed"),
    ready_for_main=("merged", "finishing", "running", "cancelled"),
    merged=(), cancelled=(), failed=(),
), stamps_updated_at=True)

#: Task, design 2.4. `asking` returns to the state it was entered from (`asked_from`).
#: `integrated -> running` is the lead's `task reopen` (its own worker, resumed); `running ->
#: integrated` only takes a reopen back when that worker could not be resumed (`reopen.fail`)
TASK = Machine("task", "tasks", ("task_id",), _table(
    pending=("running", "failed", "cancelled"),
    running=("asking", "in_queue", "integrated", "failed", "cancelled"),
    asking=("running", "repair", "failed", "cancelled"),
    in_queue=("repair", "integrated", "failed", "cancelled"),
    repair=("in_queue", "asking", "failed", "cancelled"),
    integrated=("running",), failed=(), cancelled=(),
), stamps_updated_at=True)

#: Question, design 2.4: `open -> open` is escalation to the owner's parent
QUESTION = Machine("question", "questions", ("question_id",), _table(
    open=("claimed", "answered", "open", "withdrawn"),
    claimed=("answered", "open", "withdrawn"),
    answered=(), withdrawn=(),
))

#: Session, design 2.4
SESSION = Machine("session", "sessions", ("session_id",), _table(
    spawning=("working", "idle", "parked", "ended", "lost"),
    working=("idle", "parked", "ended", "lost"),
    idle=("working", "ended", "lost"),
    parked=("working", "ended", "lost"),
    ended=(), lost=(),
))

#: Command, design 3.1: the supervisor applies `pending` rows
COMMAND = Machine("command", "commands", ("command_id",), _table(
    pending=("applied", "failed"),
    applied=(), failed=(),
))

#: Edge: dropped when its target dies or the lead overrides it (design 3.9)
EDGE = Machine("edge", "edges", ("edge_id",), _table(
    active=("dropped",),
    dropped=(),
))

#: Internal PR, a mirror of GitHub written only by the supervisor's polling (design 3.10)
PR = Machine("pr", "prs", ("order_id", "number"), _table(
    open=("merged", "closed"),
    closed=("open",),
    merged=(),
), stamps_updated_at=True)

#: N-arm experiment lifecycle (docs/decisions/experiments.md, Decision E5)
EXPERIMENT = Machine("experiment", "experiments", ("exp_id",), _table(
    held=("running", "cancelled"),
    running=("judging", "decided", "cancelled"),
    judging=("running", "decided", "cancelled"),
    decided=(), cancelled=(),
), stamps_updated_at=True)

#: Blind final-PR judgement run (docs/decisions/experiments.md, Decision E5)
JUDGEMENT = Machine("judgement", "experiment_judgements", ("judgement_id",), _table(
    pending=("running", "failed"),
    running=("completed", "failed"),
    completed=(), failed=(),
))

MACHINES = (CLUSTER, TASK, QUESTION, SESSION, COMMAND, EDGE, PR, EXPERIMENT, JUDGEMENT)

#: `meta` key of a pause that holds an order in place (`commands_apply.hold`); removed when
#: the order ends (`move_order` to a terminal state) and at its cleanup
HOLD_KEY = "supervisor/{order_id}/hold"
#: `meta` key of an order sent back to `running` by its red PR to the default branch: the
#: queue watches that PR until it is green (`queue._red_watch`). Set with the `finishing ->
#: running` (`ci_red`) move; it survives a pause and its resume (whatever their reason) and
#: goes when the order leaves `running` for anything but `paused`, or ends
RED_WATCH_KEY = "queue/{order_id}/ci_red_watch"
#: The final PR's read throttle (`queue._final_due`); deleted when the order ends
FINAL_READ_KEY = "queue/{order_id}/final_read"

_IDENT = re.compile(r"^[a-z_]+$")
_OPS = frozenset({"=", "!=", "<", "<=", ">", ">=", "IS", "IS NOT"})

#: An extra compare-and-set condition: (column, operator, value)
Guard = tuple[str, str, Any]
Key = str | tuple[Any, ...]


def _ident(name: str) -> str:
    if not _IDENT.match(name):
        raise ValueError(f"bad column name {name!r}")
    return name


def _owner_guard(guards: Sequence[Guard]) -> Any:
    for column, op, value in guards:
        if column == "owner" and op == "=":
            return value
    return None


def _cas(conn: sqlite3.Connection, m: Machine, key: Key, frm: str, to: str,
         guards: Sequence[Guard], sets: Mapping[str, Any], now: float) -> sqlite3.Row:
    """The compare-and-set every transition goes through; returns the row after the move"""
    m.check(frm, to)
    if frm == to:
        owner = _owner_guard(guards)
        if owner is None or sets.get("owner") in (None, owner):
            raise IllegalTransition(m.name, frm, to)
    db.require_write(conn)
    keyvals = key if isinstance(key, tuple) else (key,)
    if len(keyvals) != len(m.key):
        raise ValueError(f"{m.name} is keyed by {m.key}")
    assignments: dict[str, Any] = {**sets, "state": to}
    if m.stamps_updated_at:
        assignments.setdefault("updated_at", now)
    by_key = " AND ".join(f"{k} = ?" for k in m.key)
    where = [by_key, "state = ?"]
    params: list[Any] = [*assignments.values(), *keyvals, frm]
    for column, op, value in guards:
        if op not in _OPS:
            raise ValueError(f"bad guard operator {op!r}")
        where.append(f"{_ident(column)} {op} ?")
        params.append(value)
    set_sql = ", ".join(f"{_ident(c)} = ?" for c in assignments)
    cur = conn.execute(f"UPDATE {m.table} SET {set_sql} WHERE {' AND '.join(where)}", params)
    if cur.rowcount != 1:
        row = conn.execute(f"SELECT state FROM {m.table} WHERE {by_key}", keyvals).fetchone()
        raise StateChanged(row["state"] if row else None)
    return conn.execute(f"SELECT * FROM {m.table} WHERE {by_key}", keyvals).fetchone()


def move_order(conn: sqlite3.Connection, order_id: str, frm: str, to: str, *,
               reason: str | None = None, guards: Sequence[Guard] = (),
               sets: Mapping[str, Any] | None = None, fields: Mapping[str, Any] | None = None,
               now: float | None = None) -> sqlite3.Row:
    """The cluster machine's transition; emits `cluster_state` (plus the caller's `fields`)"""
    ts = db.now() if now is None else now
    row = _cas(conn, CLUSTER, order_id, frm, to, guards, {"reason": reason, **(sets or {})}, ts)
    if to in CLUSTER.terminal:  # an ended order holds nothing: its pause hold goes with it,
        # and so does its final PR's read throttle
        conn.execute("DELETE FROM meta WHERE key IN (?, ?)",
                     (HOLD_KEY.format(order_id=order_id),
                      FINAL_READ_KEY.format(order_id=order_id)))
    if (frm in ("running", "paused")) != (to in ("running", "paused")) or (
            to in CLUSTER.terminal):
        # completed (`finishing`), cancelled, failed: the red PR watch ends with `running`;
        # and none survives into a new `running` round (`ready_for_main -> running` on
        # feedback): only the ci_red move writes one, after this
        conn.execute("DELETE FROM meta WHERE key = ?",
                     (RED_WATCH_KEY.format(order_id=order_id),))
    if frm == "finishing":  # a wait on other orders ends with the state it was held in
        orderwait.end(conn, order_id, ts, f"left finishing for {to}")
    events.append(conn, "cluster_state", project=row["project"], order_id=order_id,
                  cluster_id=row["cluster_id"], ts=ts,
                  **{**(fields or {}), "from": frm, "to": to, "reason": reason})
    return row


def move_task(conn: sqlite3.Connection, task_id: str, frm: str, to: str, *,
              reason: str | None = None, guards: Sequence[Guard] = (),
              sets: Mapping[str, Any] | None = None, now: float | None = None) -> sqlite3.Row:
    """The task machine's transition; emits `task_state`. Entering `asking` records where
    from; leaving it is guarded to go back exactly there (`running` or `repair`)"""
    ts = db.now() if now is None else now
    extra: dict[str, Any] = {"reason": reason, **(sets or {})}
    all_guards = list(guards)
    if to == "asking":
        extra["asked_from"] = frm
    elif frm == "asking" and to in ("running", "repair"):
        all_guards.append(("asked_from", "=", to))
        extra["asked_from"] = None
    row = _cas(conn, TASK, task_id, frm, to, all_guards, extra, ts)
    events.append_for_order(conn, "task_state", row["order_id"], ts=ts, task_id=task_id,
                            reason=reason, pr=row["pr"], **{"from": frm, "to": to})
    return row


_QUESTION_EVENT = {"claimed": "claimed", "answered": "answered", "open": "escalated",
                   "withdrawn": "question_withdrawn"}
ESCALATION_CAUSES = ("timeout", "explicit", "owner_lost")


def move_question(conn: sqlite3.Connection, question_id: str, frm: str, to: str, *,
                  owner: str, cause: str | None = None, guards: Sequence[Guard] = (),
                  sets: Mapping[str, Any] | None = None,
                  fields: Mapping[str, Any] | None = None,
                  now: float | None = None) -> sqlite3.Row:
    """The question machine's transition, always guarded on the current `owner`.

    Emits `claimed`, `answered`, `escalated` or `question_withdrawn` with `question_id` plus
    the caller's `fields` (design 2.3). An escalation (`to == "open"`) needs a `cause`, must
    set a new owner, and with `timeout` is also guarded on the deadline having passed `now`.
    """
    ts = db.now() if now is None else now
    all_guards: list[Guard] = [("owner", "=", owner), *guards]
    payload = dict(fields or {})
    if to == "open":
        if cause not in ESCALATION_CAUSES:
            raise ValueError(f"an escalation needs a cause in {ESCALATION_CAUSES}")
        if cause == "timeout":
            all_guards += [("deadline", "IS NOT", None), ("deadline", "<=", ts)]
        payload.setdefault("from_owner", owner)
        payload["cause"] = cause
    row = _cas(conn, QUESTION, question_id, frm, to, all_guards, sets or {}, ts)
    if to == "open":
        payload.setdefault("to_owner", row["owner"])
        payload.setdefault("level", row["level"])
    events.append_for_order(conn, _QUESTION_EVENT[to], row["order_id"], ts=ts,
                            question_id=question_id, **payload)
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
        model=row["model"], transcript_path=row["transcript_path"], **(fields or {}))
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


def move_pr(conn: sqlite3.Connection, order_id: str, number: int, frm: str, to: str, *,
            sets: Mapping[str, Any] | None = None, now: float | None = None) -> sqlite3.Row:
    """The internal PR machine's transition (GitHub mirror, supervisor only); emits
    `pr_state`"""
    ts = db.now() if now is None else now
    row = _cas(conn, PR, (order_id, number), frm, to, (), sets or {}, ts)
    events.append_for_order(conn, "pr_state", order_id, ts=ts, task_id=row["task_id"],
                            pr=number, **{"from": frm, "to": to})
    return row


def move_experiment(conn: sqlite3.Connection, exp_id: str, frm: str, to: str, *,
                    reason: str | None = None, guards: Sequence[Guard] = (),
                    sets: Mapping[str, Any] | None = None,
                    fields: Mapping[str, Any] | None = None,
                    now: float | None = None) -> sqlite3.Row:
    """The experiment machine's transition; emits `experiment_state`"""
    ts = db.now() if now is None else now
    row = _cas(conn, EXPERIMENT, exp_id, frm, to, guards, sets or {}, ts)
    events.append(conn, "experiment_state", project=row["project"], ts=ts,
                  **{**(fields or {}), "exp_id": exp_id, "from": frm, "to": to, "reason": reason})
    return row


def move_judgement(conn: sqlite3.Connection, judgement_id: str, frm: str, to: str, *,
                   guards: Sequence[Guard] = (), sets: Mapping[str, Any] | None = None,
                   now: float | None = None) -> sqlite3.Row:
    """The judgement machine's transition (callers emit `experiment_judged` on completion)"""
    ts = db.now() if now is None else now
    return _cas(conn, JUDGEMENT, judgement_id, frm, to, guards, sets or {}, ts)

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
