# cluster hook protocol 1
"""A session's draft: long verb text received in several short commands (design 2.2)

Claude Code's own permission check can refuse a long Bash command, so a session sends a long
text as `cluster draft '<part>'` commands and then runs the verb with `--draft`.

No table of its own: the draft is read from `commands`. Each applied `draft` command of the
session is one part (its keyed row, so a retried tool call adds nothing), in row order, after
the session's last command whose stored result carries `EMPTIED`. `draft --clear` and every
applied verb that took its text from the draft carry it, so the draft empties in the very
transaction that applies the verb, and a refused verb leaves it whole. The verb's own row
stores the resolved text, exactly as the inline form does.
"""

import json
import sqlite3
from collections.abc import Callable
from typing import Any

from . import CONTRACT, idempotency
from .errors import VerbError
from .identity import Caller

#: The whole draft, joining newlines included, in UTF-8 bytes
MAX_DRAFT = 64 * 1024
#: The key of a stored result that empties its session's draft
EMPTIED = "draft_emptied"

#: A verb's stored name, stored arguments and effect, as `idempotency` runs them
Effect = tuple[str, dict[str, Any], Callable[[], dict[str, Any]]]


def parts(conn: sqlite3.Connection, caller: Caller) -> list[str]:
    """The parts of the caller's own draft, oldest first"""
    rows = conn.execute(
        "SELECT json_extract(args, '$.text') AS text FROM commands"
        " WHERE order_id IS :o AND issuer = :s AND verb = 'draft' AND state = 'applied'"
        " AND json_type(args, '$.text') = 'text' AND rowid > COALESCE("
        "  (SELECT MAX(rowid) FROM commands WHERE order_id IS :o AND issuer = :s"
        "   AND state = 'applied' AND json_extract(result, :e) = 1), 0)"
        " ORDER BY rowid",
        {"o": caller.order_id, "s": caller.session_id, "e": f"$.{EMPTIED}"})
    return [r["text"] for r in rows]


def _view(found: list[str]) -> dict[str, Any]:
    return {"ok": True, "contract": CONTRACT, "parts": len(found),
            "characters": len("\n".join(found))}


def show(conn: sqlite3.Connection, caller: Caller) -> dict[str, Any]:
    found = parts(conn, caller)
    return {**_view(found), "text": "\n".join(found)}


def append(conn: sqlite3.Connection, caller: Caller, text: str) -> dict[str, Any]:
    """The effect of `draft <text>`: its own command row, which the caller stores, is the
    part"""
    if not text:
        raise VerbError("bad_args", detail="the part is empty")
    found = [*parts(conn, caller), text]
    size = len("\n".join(found).encode())
    if size > MAX_DRAFT:
        raise VerbError("bad_args", detail=f"the draft would be {size} bytes, at most"
                        f" {MAX_DRAFT}: this part was not added; use the draft with --draft or"
                        " empty it with `cluster draft --clear`")
    return _view(found)


def clear() -> dict[str, Any]:
    """The effect of `draft --clear`: its row's result carries `EMPTIED`"""
    return {**_view([]), EMPTIED: True}


def run(conn: sqlite3.Connection, caller: Caller, field: str,
        effect: Callable[[str], Effect], now: float) -> dict[str, Any]:
    """Run a verb whose text (its stored argument `field`) is the caller's draft, read inside
    the verb's own write. A retried call takes the text its first attempt stored: the draft
    may be empty by then"""
    assert caller.tool_use_id and caller.session_id

    def prepare(row: sqlite3.Row | None) -> Effect:
        if row is not None:
            stored = json.loads(row["args"]).get(field)
            return effect(stored if isinstance(stored, str) else "")
        text = "\n".join(parts(conn, caller))
        if not text.strip():
            raise VerbError("bad_args", detail="the draft is empty: send the text first with"
                            " `cluster draft '<part>'`")
        name, args, fn = effect(text)

        def emptying() -> dict[str, Any]:
            outcome = fn()
            return outcome if outcome.get("ok") is False else {**outcome, EMPTIED: True}

        return name, args, emptying

    return idempotency.run_prepared(conn, command_id=caller.tool_use_id, mode="S",
                                    order_id=caller.order_id, prepare=prepare,
                                    issuer=caller.session_id, now=now)

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
