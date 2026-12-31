# cluster hook protocol 1
"""Session verbs the harness permission check refused (design 3.7 "Refused by the harness")

PreToolUse can allow a `cluster` command that Claude Code's own permission check then refuses:
measured on 2.1.358 for a long `cluster complete` whose quoted text has a line starting with a
word a deny rule names. The verb never runs, so the cluster would see nothing.

No hook event reports it. By the hooks reference, `PermissionDenied` runs for the auto mode
classifier and not "when a `deny` rule matches", and `PostToolUseFailure` does not fire for a
permission denial. So the signal is two facts together, and either alone records nothing:

1. the call's `verb_calls` row is still unconsumed (the verb did not run). Not enough: the call
   may still be running, or was killed or interrupted;
2. the session's transcript holds that `tool_use_id`'s result, an error whose text is the
   harness's refusal (`transcript.denied_calls`).

`check` runs when a turn ends (the Stop and StopFailure hooks) and again in the supervisor's
`turns` stage: the CLI writes the transcript asynchronously, so a Stop hook can run before the
result is on disk. It reads the transcript only when the session has open rows, and only its
end. Each refused call gives one `verb_denied` event, without the command's text.

`view` is what `cluster status`, `cluster inbox` and the UI show: the latest refusal of each
verb, until a later call of that verb by one of the order's sessions is applied.
"""

import json
import shlex
import sqlite3
from pathlib import Path
from typing import Any

from . import db, events, machines, transcript
from .roleverbs import VERB_ROLES

EVENT = "verb_denied"
REASON = "harness_permission_denied"
#: The harness whose permission check this is; other vendors' sessions are never looked at
VENDOR = "claude"
#: An open row older than this is given up on (a killed call's row stays open for good)
WINDOW_S = 24 * 3600.0
#: At most this many open rows of a session are looked for per check, the newest first
MAX_CALLS = 20
#: How much of the transcript's end is read: by a hook, and by the supervisor (which also
#: catches a refusal early in a turn that then wrote more than the hook reads)
HOOK_TAIL_BYTES = 1024 * 1024
SUPERVISOR_TAIL_BYTES = 16 * 1024 * 1024

#: Verbs with subcommands, stored in `commands` as `<verb> <sub>`
SUBS = {"task": ("new", "send", "cancel", "reopen"), "edge": ("add", "drop"),
        "question": ("show",)}
#: Verbs that store no `commands` row: one that ran shows as a consumed `verb_calls` row
UNSTORED = ("wait", "inbox", "question show")

CAUSE = ("Claude Code's permission check refused the call before it ran: the text is probably"
         " too long or quotes a command a deny rule names")
NO_RULE = "; changing an allow rule does not help"
PARTS = "with `cluster draft '<part>'`, in parts of at most 8,000 characters, then run"
#: The other verbs that take `--draft` (`session_verbs`): the same way out as for `complete`
DRAFT_VERBS = ("task new", "task send", "task reopen", "send", "ask", "answer", "review")
DRAFT_HINT = f"{CAUSE}. Send the whole text {PARTS} the verb once with --draft{NO_RULE}"
#: Never several `complete` calls: the first one applied ends the lead's work and its summary
#: alone is the PR's text, so the rest would be lost. A draft is one `complete` (`drafts`)
HINTS = {"complete": f"{CAUSE}. The lead should send the whole summary {PARTS}"
                     f" `cluster complete --draft` once, never one complete per part{NO_RULE}",
         **dict.fromkeys(DRAFT_VERBS, DRAFT_HINT)}
#: A verb without `--draft`
HINT = f"{CAUSE}. Send it again shorter or reworded{NO_RULE}"


def verb_of(command: str) -> str | None:
    """The session verb a recorded command calls, named as `commands.verb` names it; None when
    it is not one"""
    try:
        words = shlex.split(command)
    except ValueError:
        return None
    if len(words) < 2 or words[1] not in VERB_ROLES:
        return None
    verb = words[1]
    if verb in SUBS:
        sub = next((w for w in words[2:] if not w.startswith("-")), None)
        return f"{verb} {sub}" if sub in SUBS[verb] else verb
    return verb


def _open(conn: sqlite3.Connection, session_id: str, order_id: str,
          now: float) -> list[sqlite3.Row]:
    """The session's recent calls whose verb has not run and that no event names yet"""
    return conn.execute(
        "SELECT * FROM verb_calls v WHERE consumed_at IS NULL AND created_at >= ?"
        " AND session_id = ? AND NOT EXISTS (SELECT 1 FROM events e WHERE e.type = ?"
        " AND e.order_id = ? AND json_extract(e.payload, '$.tool_use_id') = v.tool_use_id)"
        " ORDER BY created_at DESC LIMIT ?",
        (now - WINDOW_S, session_id, EVENT, order_id, MAX_CALLS)).fetchall()


def check(conn: sqlite3.Connection, session_id: str, path: Path | str | None = None, *,
          tail_bytes: int = HOOK_TAIL_BYTES, now: float | None = None) -> list[str]:
    """Record the session's calls the harness refused, confirmed in its transcript (`path`, else
    the recorded one); returns their verbs. Unconfirmed: nothing, and a later check looks again"""
    ts = db.now() if now is None else now
    s = conn.execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
    if s is None or s["order_id"] is None or s["vendor"] != VENDOR:
        return []
    source = path or s["transcript_path"]
    calls = _open(conn, session_id, s["order_id"], ts) if source else []
    if not calls:
        return []
    denied = transcript.denied_calls(source, {r["tool_use_id"]: r["command"] for r in calls},
                                     tail_bytes=tail_bytes)
    if not denied:
        return []
    out = []
    with db.write(conn):
        # read again under the write lock: the hook and the supervisor may both be here
        for r in reversed(_open(conn, session_id, s["order_id"], ts)):
            verb = verb_of(r["command"]) if r["tool_use_id"] in denied else None
            if verb is None:
                continue
            events.append_for_order(conn, EVENT, s["order_id"], ts=ts, reason=REASON,
                                    session_id=session_id, role=s["role"], verb=verb,
                                    chars=len(r["command"]), tool_use_id=r["tool_use_id"],
                                    called_at=r["created_at"])
            out.append(verb)
    return out


def _applied_since(conn: sqlite3.Connection, order_id: str, verb: str, at: float) -> bool:
    """Whether one of the order's sessions had `verb` applied after the call made at `at`. By
    the call's time, not the event's: a retry can be applied before the refusal is recorded"""
    if verb not in UNSTORED:
        return conn.execute(
            "SELECT 1 FROM commands WHERE order_id = ? AND verb = ? AND issuer != 'client'"
            " AND state = 'applied' AND created_at >= ? LIMIT 1",
            (order_id, verb, at)).fetchone() is not None
    return any(verb_of(r["command"]) == verb for r in conn.execute(
        "SELECT v.command FROM verb_calls v JOIN sessions s USING (session_id)"
        " WHERE s.order_id = ? AND v.consumed_at >= ?", (order_id, at)))


def view(conn: sqlite3.Connection, order: sqlite3.Row) -> list[dict[str, Any]]:
    """The order's refused calls still to act on, oldest first, one per verb (its latest);
    [] for an ended order"""
    if order["state"] in machines.CLUSTER.terminal:
        return []
    latest: dict[str, dict[str, Any]] = {}
    for r in conn.execute("SELECT payload FROM events WHERE type = ? AND order_id = ?"
                          " ORDER BY id", (EVENT, order["order_id"])):
        e = json.loads(r["payload"])
        if e["verb"] not in latest or e["called_at"] >= latest[e["verb"]]["called_at"]:
            latest[e["verb"]] = e
    return [{"reason": e["reason"], "verb": verb, "chars": e["chars"], "at": e["called_at"],
             "session_id": e["session_id"], "role": e["role"], "hint": HINTS.get(verb, HINT)}
            for verb, e in sorted(latest.items(), key=lambda kv: kv[1]["called_at"])
            if not _applied_since(conn, order["order_id"], verb, e["called_at"])]

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
