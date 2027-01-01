# cluster hook protocol 1
"""`cluster inbox` (design 2.1, build step 13): what waits on the client, read from the store

Client-owned open questions; orders `ready_for_main` (oldest pushed first, the order to merge
in); `failed` orders not yet purged; stalled sessions of live orders (and, with `reason:
reopen_idle`, a reopen whose worker went idle with no new commit, and `reason: worker_idle`, a
running task's worker idle with nothing delivered, asked or mailed: `reopen.idle_stalls`;
`reason: review_stuck`, a review past its re-drives, and `reason: turn_error`, a session past
its error re-drives: `redrive.stalls`; a working session's row carries `minutes`, silent that
long in unpaused time); and,
when `client.toml` names no `learn_cmd` (unset or empty), the most recent learnings. Every
row carries its `project`. Additive: `held` (each held order and why it waits, `whyheld`),
`paused` (orders a pause holds, with who lifts it), `waiting` (orders held at `finishing` by
another order for `wait_minutes` or longer, `graph.long_waits`: the blocking order, its PR
to the default branch and what clears it), `stalls` (live orders with no progress for
`stall_minutes` of unpaused time and what each waits on, `stalls.stalls`), `denied_calls`
(session verbs the harness permission check refused, not applied since, `denials`) and
`client_loop` (the thin client's last tick);
`loop_down` says so in words when that tick is too old. `--project` / `--order` narrow every
list to one project or one order. One read snapshot; never settings, env, prompts or
transcript text.
"""

import json
import sqlite3
import tomllib
from typing import Any

from . import (
    CONTRACT,
    boundary,
    db,
    denials,
    graph,
    home,
    orderwait,
    redrive,
    reopen,
    stalls,
    whyheld,
)
from .client_verbs import ArgsError, Parser
from .errors import VerbError
from .status import LIVE

LEARNINGS_SHOWN = 20


def _learn_cmd_set() -> bool:
    try:
        raw = tomllib.loads((home.cluster_home() / "client.toml").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return False
    return bool(raw.get("learn_cmd"))


def _scope(project: str | None, order_id: str | None, alias: str = "o") -> tuple[str, list[Any]]:
    """An SQL condition (` AND ...`) narrowing to a project and/or an order"""
    sql, args = "", []
    if project is not None:
        sql += f" AND {alias}.project = ?"
        args.append(project)
    if order_id is not None:
        sql += f" AND {alias}.order_id = ?"
        args.append(order_id)
    return sql, args


def wait_threshold_s(loop: dict[str, Any]) -> float:
    """Seconds an order may wait at `finishing` on another order before it is listed:
    `wait_minutes` of the settings the client loop runs with (`whyheld.client_config`)"""
    from .thin_client.config import DEFAULT_WAIT_MINUTES

    minutes = (loop.get("config") or {}).get("wait_minutes")
    return float(minutes if isinstance(minutes, int | float) else DEFAULT_WAIT_MINUTES) * 60


def _ready(conn: sqlite3.Connection, project: str | None = None,
           order_id: str | None = None) -> list[dict[str, Any]]:
    out = []
    where, args = _scope(project, order_id)
    for o in conn.execute("SELECT * FROM orders o WHERE state = 'ready_for_main'" + where
                          + " ORDER BY created_at, rowid", args):
        pr = None
        if o["main_pr"] is not None:
            pr = conn.execute("SELECT url, head_sha FROM prs WHERE order_id = ? AND number = ?",
                              (o["order_id"], o["main_pr"])).fetchone()
        out.append({"order_id": o["order_id"], "project": o["project"], "title": o["title"],
                    "pr": o["main_pr"], "url": pr["url"] if pr else None,
                    "head_sha": pr["head_sha"] if pr else o["main_pr_head"]})
    return out


def _held(conn: sqlite3.Connection, project: str | None, order_id: str | None,
          loop: dict[str, Any]) -> list[dict[str, Any]]:
    """Each held order, oldest first per project, and why it still waits"""
    where, args = _scope(project, order_id)
    rows = conn.execute("SELECT * FROM orders o WHERE state = 'held'" + where
                        + " ORDER BY project, created_at, rowid", args).fetchall()
    why: dict[str, dict[str, dict[str, Any]]] = {}
    out = []
    for o in rows:
        p = o["project"]
        if p not in why:
            why[p] = whyheld.project_held(conn, p, loop)
        out.append({"order_id": o["order_id"], "project": p, "title": o["title"],
                    **why[p].get(o["order_id"], {}),
                    **({"pause": paused} if (paused := whyheld.pause(conn, o)) else {})})
    return out


def _paused(conn: sqlite3.Connection, project: str | None,
            order_id: str | None) -> list[dict[str, Any]]:
    """Live orders a pause holds (`paused`, or held in place), with who lifts it"""
    from .commands_apply import HOLDABLE

    where, args = _scope(project, order_id)
    states = sorted({"paused", *HOLDABLE} - {"held"})  # a held order is under `held`
    marks = ", ".join("?" for _ in states)
    out = []
    for o in conn.execute(f"SELECT * FROM orders o WHERE state IN ({marks})" + where
                          + " ORDER BY updated_at, rowid", (*states, *args)):
        paused = whyheld.pause(conn, o)
        if paused is not None:
            out.append({"order_id": o["order_id"], "project": o["project"],
                        "title": o["title"], "state": o["state"], **paused})
    return out


def _denied(conn: sqlite3.Connection, project: str | None,
            order_id: str | None) -> list[dict[str, Any]]:
    """Session verbs of live orders the harness permission check refused, not applied since"""
    where, args = _scope(project, order_id)
    rows = conn.execute("SELECT * FROM orders o WHERE order_id IN"
                        " (SELECT order_id FROM events WHERE type = ?)" + where
                        + " ORDER BY created_at, rowid", (denials.EVENT, *args)).fetchall()
    return [{"order_id": o["order_id"], "project": o["project"], "title": o["title"], **d}
            for o in rows for d in denials.view(conn, o)]


def inbox(conn: sqlite3.Connection, with_learnings: bool | None = None,
          project: str | None = None, order_id: str | None = None) -> dict[str, Any]:
    show_learnings = (not _learn_cmd_set()) if with_learnings is None else with_learnings
    loop = whyheld.client_loop()
    with db.read(conn):
        if order_id is not None:
            row = conn.execute("SELECT project FROM orders WHERE order_id = ?",
                               (order_id,)).fetchone()
            if row is None:
                raise VerbError("unknown_order", order_id=order_id)
            if project is not None and project != row["project"]:
                raise VerbError("bad_args", detail="order is not in that project")
        where, args = _scope(project, order_id)
        questions = [{"question_id": q["question_id"], "order_id": q["order_id"],
                      "project": q["project"], "level": q["level"], "text": q["text"],
                      "created_at": q["created_at"]}
                     for q in conn.execute(
                         "SELECT q.*, o.project FROM questions q LEFT JOIN orders o"
                         " USING (order_id) WHERE q.owner = 'client' AND q.state = 'open'"
                         + where + " ORDER BY q.created_at, q.rowid", args)]
        failed = [{"order_id": o["order_id"], "project": o["project"], "title": o["title"],
                   "reason": o["reason"]}
                  for o in conn.execute("SELECT * FROM orders o WHERE state = 'failed' AND"
                                        " cleaned_at IS NULL" + where
                                        + " ORDER BY updated_at, rowid", args)]
        marks = ", ".join("?" for _ in LIVE)
        now = db.now()
        stalled = [{"session_id": s["session_id"], "order_id": s["order_id"],
                    "project": s["project"], "role": s["role"], "task_id": s["task_id"],
                    "stalled_at": s["stalled_at"],
                    # silent this long, paused time excluded
                    "minutes": int(orderwait.unpaused(
                        conn, s["order_id"], float(s["last_hook_at"] or s["created_at"]),
                        now) // 60)}
                   for s in conn.execute(
                       "SELECT s.*, o.project FROM sessions s JOIN orders o USING (order_id)"
                       " WHERE s.stalled_at IS NOT NULL AND s.state = 'working'"
                       f" AND o.state IN ({marks})" + where + " ORDER BY s.stalled_at",
                       (*LIVE, *args))]
        # additive: a reopen whose worker went idle with nothing committed (`reason`)
        stalled += reopen.idle_stalls(conn, project=project, order_id=order_id)
        # additive: a review past its re-drives, a session past its error re-drives
        stalled += redrive.stalls(conn, project=project, order_id=order_id)
        stalled.sort(key=lambda s: (s["stalled_at"] or 0.0, s["session_id"] or "",
                                    s.get("task_id") or ""))
        learnings: list[dict[str, Any]] = []
        if show_learnings:
            rows = conn.execute("SELECT * FROM events o WHERE type = 'learning'" + where
                                + " ORDER BY id DESC LIMIT ?",
                                (*args, LEARNINGS_SHOWN)).fetchall()
            for r in reversed(rows):
                payload = json.loads(r["payload"])
                learnings.append({"event_id": r["id"], "project": r["project"],
                                  "order_id": r["order_id"], "text": payload.get("text")})
        out = {"ok": True, "contract": CONTRACT, "questions": questions,
               "ready_for_main": _ready(conn, project, order_id), "failed": failed,
               "stalled": stalled, "learnings": learnings,
               "held": _held(conn, project, order_id, loop),
               "paused": _paused(conn, project, order_id),
               "waiting": graph.long_waits(conn, wait_threshold_s(loop), project=project,
                                           order_id=order_id),
               "stalls": stalls.stalls(conn, stalls.threshold_s(loop), project=project,
                                       order_id=order_id, now=now),
               "denied_calls": _denied(conn, project, order_id),
               "client_loop": loop}
        if loop["down"]:
            out["loop_down"] = loop["detail"]
        return out


def inbox_verb(verb: str, argv: list[str]) -> int:
    p = Parser(prog="cluster inbox", description="what waits on the client: questions, ready"
               " and failed orders, stalls, held orders and why, pauses, the client loop")
    p.add_argument("--json", action="store_true", help="print one JSON object on one line")
    p.add_argument("--project", help="only this project's rows")
    p.add_argument("--order", help="only this order's rows")
    as_json = "--json" in argv
    try:
        ns = p.parse_args(argv)
    except ArgsError as exc:
        boundary.emit({"ok": False, "error": "bad_args", "detail": str(exc)}, as_json)
        return boundary.BAD_ARGS
    except SystemExit as exc:
        return int(exc.code or 0)

    def body() -> dict[str, Any]:
        conn = db.connect()
        try:
            return inbox(conn, project=ns.project, order_id=ns.order)
        finally:
            conn.close()

    return boundary.guarded(body, ns.json)

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
