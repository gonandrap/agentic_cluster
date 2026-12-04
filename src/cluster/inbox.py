"""`cluster inbox` (design 2.1, build step 13): what waits on the client, read from the store

Client-owned open questions; orders `ready_for_main` (oldest pushed first, the order to merge
in); `failed` orders not yet purged; stalled sessions of live orders; and, when `client.toml`
names no `learn_cmd` (unset or empty), the most recent learnings. One read snapshot; never
settings, env, prompts or transcript text.
"""

import json
import sqlite3
import tomllib
from typing import Any

from . import CONTRACT, boundary, db, home
from .client_verbs import ArgsError, Parser
from .status import LIVE

LEARNINGS_SHOWN = 20


def _learn_cmd_set() -> bool:
    try:
        raw = tomllib.loads((home.cluster_home() / "client.toml").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return False
    return bool(raw.get("learn_cmd"))


def _ready(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    out = []
    for o in conn.execute("SELECT * FROM orders WHERE state = 'ready_for_main'"
                          " ORDER BY created_at, rowid"):
        pr = None
        if o["main_pr"] is not None:
            pr = conn.execute("SELECT url, head_sha FROM prs WHERE order_id = ? AND number = ?",
                              (o["order_id"], o["main_pr"])).fetchone()
        out.append({"order_id": o["order_id"], "project": o["project"], "title": o["title"],
                    "pr": o["main_pr"], "url": pr["url"] if pr else None,
                    "head_sha": pr["head_sha"] if pr else o["main_pr_head"]})
    return out


def inbox(conn: sqlite3.Connection, with_learnings: bool | None = None) -> dict[str, Any]:
    show_learnings = (not _learn_cmd_set()) if with_learnings is None else with_learnings
    with db.read(conn):
        questions = [{"question_id": q["question_id"], "order_id": q["order_id"],
                      "project": q["project"], "level": q["level"], "text": q["text"],
                      "created_at": q["created_at"]}
                     for q in conn.execute(
                         "SELECT q.*, o.project FROM questions q LEFT JOIN orders o"
                         " USING (order_id) WHERE q.owner = 'client' AND q.state = 'open'"
                         " ORDER BY q.created_at, q.rowid")]
        failed = [{"order_id": o["order_id"], "project": o["project"], "title": o["title"],
                   "reason": o["reason"]}
                  for o in conn.execute("SELECT * FROM orders WHERE state = 'failed' AND"
                                        " cleaned_at IS NULL ORDER BY updated_at, rowid")]
        marks = ", ".join("?" for _ in LIVE)
        stalled = [{"session_id": s["session_id"], "order_id": s["order_id"],
                    "role": s["role"], "task_id": s["task_id"], "stalled_at": s["stalled_at"]}
                   for s in conn.execute(
                       "SELECT s.* FROM sessions s JOIN orders o USING (order_id)"
                       " WHERE s.stalled_at IS NOT NULL AND s.state = 'working'"
                       f" AND o.state IN ({marks}) ORDER BY s.stalled_at", LIVE)]
        learnings: list[dict[str, Any]] = []
        if show_learnings:
            rows = conn.execute("SELECT * FROM events WHERE type = 'learning'"
                                " ORDER BY id DESC LIMIT ?", (LEARNINGS_SHOWN,)).fetchall()
            for r in reversed(rows):
                payload = json.loads(r["payload"])
                learnings.append({"event_id": r["id"], "project": r["project"],
                                  "order_id": r["order_id"], "text": payload.get("text")})
        return {"ok": True, "contract": CONTRACT, "questions": questions,
                "ready_for_main": _ready(conn), "failed": failed, "stalled": stalled,
                "learnings": learnings}


def inbox_verb(verb: str, argv: list[str]) -> int:
    p = Parser(prog="cluster inbox", description="what waits on the client")
    p.add_argument("--json", action="store_true", help="print one JSON object on one line")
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
            return inbox(conn)
        finally:
            conn.close()

    return boundary.guarded(body, ns.json)
