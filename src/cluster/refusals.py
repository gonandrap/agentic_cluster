# cluster hook protocol 1
"""Start refusals a resume cannot clear (issue #163, item 4)

A vendor can refuse to start a session for a reason the order's own repository carries: agy
refuses a tree that tracks a customization root it would load (`vendor_files_in_tree`). Each
clone and each start of the order finds the same content again, so a resume never clears it.
Before this module, each resume cloned again and lost another lead.

`PERMANENT` lists those refusals. Every other start failure is transient and keeps its own
handling: environment holds, gate pauses, and lead replacements up to `lead_replacements`.

The first lead start refused with one of them ends the order's attempts (`record_in`):

- an order still `starting` (no lead ever ran, no work to keep) moves to `failed` with reason
  `start_refused`. Its `cluster_state` event carries `rule`, `detail` (the vendor's message),
  `final: true` and `hint`;
- an order in any other state (a lead replaced mid-run) stays paused for good with the rule.
  Its pause is final: `cluster resume` is refused (`start_refused`), and only `cancel` ends it.

Either way the record (meta `supervisor/<id>/refused`: `rule`, `detail`, `at`, `hint`) is what
`cluster status` (`refused` on the cluster object) and a refused `cluster resume` report, and
nothing spawns another session for it.
"""

import sqlite3
from typing import Any

from . import db, machines
from . import queuestate as qs
from .orders import order_row

#: The start refusals no resume can clear: the vendor refuses what the repository tracks
PERMANENT = frozenset({"vendor_files_in_tree"})
#: The failed order's reason and the refused resume's error
REASON = "start_refused"
KEY = "supervisor/{order_id}/refused"
HINT = ("a resume cannot clear this refusal: every start of this order meets it again."
        " Change the repository, or push the order again with another vendor")


#: The longest detail kept; a longer one is cut and ends in an ellipsis, so the cut shows
DETAIL_MAX = 300


def clip(detail: str | None) -> str:
    """`detail` within DETAIL_MAX characters; a cut one ends in "…", never mid-word unmarked"""
    text = detail or ""
    return text if len(text) <= DETAIL_MAX else text[:DETAIL_MAX - 1].rstrip() + "…"


def permanent(code: str | None) -> bool:
    return code in PERMANENT


def key(order_id: str) -> str:
    return KEY.format(order_id=order_id)


def get(conn: sqlite3.Connection, order_id: str) -> dict[str, Any] | None:
    """The order's final start refusal, or None"""
    rec = qs.get(conn, key(order_id))
    return rec if isinstance(rec, dict) else None


def record_in(conn: sqlite3.Connection, order_id: str, rule: str, detail: str,
              now: float) -> dict[str, Any] | None:
    """Inside the caller's write: make `rule` the order's final start refusal. A `starting`
    order fails (`start_refused`); any other live order stays paused for good with `rule`
    (paused here when the vendor's own process could not). None for an ended order"""
    from . import commands_apply as capply

    o = order_row(conn, order_id)
    if o["state"] in machines.CLUSTER.terminal:
        return None
    rec = {"rule": rule, "detail": clip(detail), "at": now, "hint": HINT}
    qs.put(conn, key(order_id), rec)
    if o["state"] == "starting":
        machines.move_order(conn, order_id, "starting", "failed", reason=REASON, now=now,
                            fields={"rule": rule, "detail": rec["detail"], "final": True,
                                    "hint": HINT})
        return {"failed": REASON, "rule": rule}
    capply.pause_for_good(conn, o, rule, now)
    return {"paused": rule, "final": True}


def record(conn: sqlite3.Connection, order_id: str, rule: str, detail: str,
           now: float) -> dict[str, Any] | None:
    """`record_in` in a write of its own"""
    with db.write(conn):
        return record_in(conn, order_id, rule, detail, now)


def view(conn: sqlite3.Connection, order: sqlite3.Row) -> dict[str, Any] | None:
    """What status shows: the record with `final: true`, or None"""
    rec = get(conn, order["order_id"])
    return None if rec is None else {**rec, "final": True}


#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
