"""Idempotency keys (design 2): `--command-id` for mutating verbs, `--order-id` for push

The key is stored with `args_hash`, the sha256 of the canonical JSON of the arguments (a brief
file's content, not its path). Same key, same hash: the stored result with `duplicate: true`.
Same key, different hash: refused (`command_id_reused`, `order_id_reused`).
"""

import hashlib
import json
import sqlite3
from typing import Any

from . import db
from .errors import VerbError


def canonical(args: Any) -> str:
    return json.dumps(args, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def args_hash(args: Any) -> str:
    return hashlib.sha256(canonical(args).encode()).hexdigest()


def command_hash(verb: str, args: dict[str, Any]) -> str:
    """A command's hash covers its verb, so one id reused for another verb is refused"""
    return args_hash({"verb": verb, "args": args})


def command_view(row: sqlite3.Row) -> dict[str, Any]:
    """What a command's caller sees, first time and on every duplicate"""
    view: dict[str, Any] = {"command_id": row["command_id"], "verb": row["verb"],
                            "order_id": row["order_id"], "mode": row["mode"],
                            "state": row["state"]}
    if row["result"] is not None:
        view["result"] = json.loads(row["result"])
    if row["error"] is not None:
        view["error_detail"] = row["error"]
    return view


def replay_command(conn: sqlite3.Connection, command_id: str,
                   digest: str) -> dict[str, Any] | None:
    """The stored outcome of a command already recorded under this id, or None if it is new"""
    db.require_write(conn)
    row = conn.execute("SELECT * FROM commands WHERE command_id = ?", (command_id,)).fetchone()
    if row is None:
        return None
    if row["args_hash"] != digest:
        raise VerbError("command_id_reused", command_id=command_id)
    if row["mode"] == "S" and row["result"] is not None:
        return {**json.loads(row["result"]), "duplicate": True}
    return {"ok": True, **command_view(row), "duplicate": True}


def record_command(conn: sqlite3.Connection, *, command_id: str, verb: str, mode: str,
                   args: dict[str, Any], digest: str, order_id: str | None,
                   issuer: str = "client", result: dict[str, Any] | None = None,
                   now: float | None = None) -> sqlite3.Row:
    """Insert the command row: an S verb as `applied` with its result, an A verb `pending`"""
    db.require_write(conn)
    ts = db.now() if now is None else now
    state = "applied" if mode == "S" else "pending"
    conn.execute(
        "INSERT INTO commands (command_id, verb, issuer, order_id, mode, args, args_hash, state,"
        " result, created_at, applied_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (command_id, verb, issuer, order_id, mode, canonical(args), digest, state,
         None if result is None else canonical(result), ts, ts if mode == "S" else None))
    return conn.execute("SELECT * FROM commands WHERE command_id = ?", (command_id,)).fetchone()
