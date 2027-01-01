# cluster hook protocol 1
"""Idempotency keys (design 2): `--command-id` for mutating verbs, `--order-id` for push

The key is stored with `args_hash`, the sha256 of the canonical JSON of the arguments (a brief
file's content, not its path). Same key, same hash: the stored outcome with `duplicate: true`.
Same key, different hash: refused (`command_id_reused`, `order_id_reused`). A command id names
one attempt: its outcome is stored whether it succeeded or was refused, so a retry replays the
refusal and appends no event.
"""

import hashlib
import json
import sqlite3
from collections.abc import Callable
from typing import Any

from . import CONTRACT, db
from .errors import Busy, VerbError


def canonical(args: Any) -> str:
    return json.dumps(args, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def args_hash(args: Any) -> str:
    return hashlib.sha256(canonical(args).encode()).hexdigest()


def command_hash(verb: str, args: dict[str, Any]) -> str:
    """A command's hash covers its verb, so one id reused for another verb is refused"""
    return args_hash({"verb": verb, "args": args})


def command_view(row: sqlite3.Row) -> dict[str, Any]:
    """What an accepted mode-A command's caller sees, first time and on every duplicate"""
    view: dict[str, Any] = {"command_id": row["command_id"], "verb": row["verb"],
                            "order_id": row["order_id"], "mode": row["mode"],
                            "state": row["state"]}
    if row["state"] != "pending" and row["result"] is not None:
        view["result"] = json.loads(row["result"])
    if row["error"] is not None:
        view["error_detail"] = row["error"]
    return view


def refusal_from(stored: dict[str, Any], **extra: Any) -> VerbError:
    fields = {k: v for k, v in stored.items() if k not in ("ok", "error")}
    return VerbError(stored["error"], **fields, **extra)


def _replay(row: sqlite3.Row) -> dict[str, Any]:
    """The stored outcome of an earlier attempt under this id; a refusal is raised again"""
    stored = json.loads(row["result"]) if row["result"] is not None else None
    if isinstance(stored, dict) and stored.get("ok") is False:  # a synchronous refusal
        raise refusal_from(stored, duplicate=True)
    if row["mode"] == "S" and stored is not None:
        return {**stored, "duplicate": True}
    return {"ok": True, "contract": CONTRACT, **command_view(row), "duplicate": True}


def record_command(conn: sqlite3.Connection, *, command_id: str, verb: str, mode: str,
                   args: dict[str, Any], digest: str, order_id: str | None,
                   issuer: str = "client", state: str | None = None,
                   result: dict[str, Any] | None = None, error: str | None = None,
                   now: float | None = None) -> sqlite3.Row:
    """Insert the command row: an accepted S verb `applied`, an accepted A verb `pending`,
    a refused one `failed` with the refusal as its result"""
    db.require_write(conn)
    ts = db.now() if now is None else now
    state = state or ("applied" if mode == "S" else "pending")
    conn.execute(
        "INSERT INTO commands (command_id, verb, issuer, order_id, mode, args, args_hash, state,"
        " result, error, created_at, applied_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (command_id, verb, issuer, order_id, mode, canonical(args), digest, state,
         None if result is None else canonical(result), error, ts,
         None if state == "pending" else ts))
    return conn.execute("SELECT * FROM commands WHERE command_id = ?", (command_id,)).fetchone()


def run(conn: sqlite3.Connection, *, command_id: str, verb: str, mode: str,
        args: dict[str, Any], order_id: str | None, apply: Callable[[], dict[str, Any]],
        issuer: str = "client", now: float | None = None) -> dict[str, Any]:
    """Run one keyed command whose arguments are known before its write (`run_prepared`)"""
    return run_prepared(conn, command_id=command_id, mode=mode, order_id=order_id,
                        prepare=lambda _row: (verb, args, apply), issuer=issuer, now=now)


def run_prepared(conn: sqlite3.Connection, *, command_id: str, mode: str, order_id: str | None,
                 prepare: Callable[[sqlite3.Row | None],
                                   tuple[str, dict[str, Any], Callable[[], dict[str, Any]]]],
                 issuer: str = "client", now: float | None = None) -> dict[str, Any]:
    """Run one keyed command in one write transaction.

    `prepare` gives the verb, its arguments and `apply` inside that write, from the row an
    earlier attempt under this id stored (None: the first attempt), so arguments may be read
    from the store (a session's draft). A `VerbError` it raises stores nothing.

    `apply` validates (mode A) or validates and applies (mode S). It returns the outcome, or
    raises `VerbError`, whose writes are rolled back. An outcome with `ok: false` keeps the
    events `apply` appended (a refusal that is itself an event, such as `answer_refused`).
    Either way the outcome is stored under the key and a refusal is raised to the caller.
    """
    ts = db.now() if now is None else now
    with db.write(conn):
        row = conn.execute("SELECT * FROM commands WHERE command_id = ?",
                           (command_id,)).fetchone()
        verb, args, apply = prepare(row)
        digest = command_hash(verb, args)
        if row is not None:
            if row["args_hash"] != digest:
                raise VerbError("command_id_reused", command_id=command_id)
            return _replay(row)
        conn.execute("SAVEPOINT verb")
        try:
            outcome = apply()
        except Busy:
            raise  # transient: never stored as this command's outcome; the retry runs afresh
        except VerbError as exc:
            conn.execute("ROLLBACK TO verb")
            outcome = exc.payload()
        conn.execute("RELEASE verb")
        if outcome.get("ok") is False:
            record_command(conn, command_id=command_id, verb=verb, mode=mode, args=args,
                           digest=digest, order_id=order_id, issuer=issuer, state="failed",
                           result=outcome, error=outcome["error"], now=ts)
        elif mode == "S":
            record_command(conn, command_id=command_id, verb=verb, mode=mode, args=args,
                           digest=digest, order_id=order_id, issuer=issuer, result=outcome,
                           now=ts)
        else:
            row = record_command(conn, command_id=command_id, verb=verb, mode=mode, args=args,
                                 digest=digest, order_id=order_id, issuer=issuer, now=ts)
            outcome = {"ok": True, "contract": CONTRACT, **command_view(row)}
    if outcome.get("ok") is False:
        raise refusal_from(outcome)
    return outcome

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
