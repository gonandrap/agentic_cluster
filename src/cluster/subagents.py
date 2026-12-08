"""A cluster session's subagents, counted into its order (design 2.5 "Order cost")

A cluster session (lead, worker, reviewer, integrator) may start Claude Code subagents; each
writes its own transcript under `<the session's transcript without .jsonl>/subagents/*.jsonl`,
which the session's own count (`sessions.record_usage`) never reads. `read` counts them at the
same moments (every count of the session: a turn's end, a stop, the session's end), with the
reader the thin client uses for the project lead's subagents (`thin_client.leadcost`: `advance`,
`parse_call`, `message_key`), so there is one way of reading and de-duplicating, not two:

- **incrementally**: each file from its stored cursor (offset, inode, a digest of the bytes just
  before the offset); a file replaced, shortened (truncated) or rewritten in place is read again
  from its start, its calls already counted skipped by id;
- **once**: a call counts by the digest of its `message.id`, across every subagent file of every
  session of the order (a resumed or forked session whose files copy earlier messages, or one
  file reachable from two sessions or two transcript paths, counts each call once). The
  session's own transcript is never read here;
- **bounded**: at most `FILE_BUDGET` bytes of a file and `READ_BUDGET` per count, the rest the
  next time; a line longer than `leadcost.MAX_LINE` is skipped (`skipped_lines`), never held
  whole; at most `MAX_SEEN` counted ids per session (past it a call is not counted:
  `uncounted`, an under-count, never a double count);
- **never failing**: a file that cannot be opened is `missing`; any other error is kept as
  `error` and the session's own count goes on.

What is kept:
- `usage.subagents` in the session's `usage` JSON (additive): `{by_model, files, missing,
  skipped_lines, uncounted, error}`: counts per model (`transcript.MODEL_KEYS`, `api_calls`
  included) of every subagent call counted, how many subagent files were found, how many of
  them could not be read (`missing`), lines skipped, calls past the id bound, the last error
  (null when none). A session counted before this existed has no `subagents` key: its
  subagents were never counted (a gap, `subagents_not_counted`), never zero.
- meta `supervisor/<session_id>/subagents` (additive): the reader's bookkeeping, `{files: {path:
  cursor plus {agent, first_at, last_at, by_model}}, seen}` (`seen`: the counted ids' digests,
  16 hex characters each, concatenated). `first_at` / `last_at` (the file's first and last call
  times) place a subagent's cost in the order's timeline (`ordercost`).
"""

import copy
import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import transcript

KEY = "supervisor/{session_id}/subagents"
#: Bytes read per file and per count; the rest next time
FILE_BUDGET = 16 * 1024 * 1024
READ_BUDGET = 64 * 1024 * 1024
#: Counted ids remembered per session; past it a new call is not counted (`uncounted`)
MAX_SEEN = 100_000
_HEX = 16


def key(session_id: str) -> str:
    return KEY.format(session_id=session_id)


def directory(transcript_path: str) -> Path:
    """Where a session's subagent transcripts are: next to its own, under its stem"""
    return Path(transcript_path).with_suffix("") / "subagents"


def load(conn: sqlite3.Connection, session_id: str) -> dict[str, Any]:
    """The reader's bookkeeping for a session ({} when none). Opens no transaction"""
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key(session_id),)).fetchone()
    if row is None or not row[0]:
        return {}
    try:
        value = json.loads(row[0])
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def save(conn: sqlite3.Connection, session_id: str, state: dict[str, Any]) -> None:
    """Inside the caller's write"""
    conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                 (key(session_id), json.dumps(state, sort_keys=True)))


def _digests(raw: Any) -> set[str]:
    if not isinstance(raw, str):
        return set()
    return {raw[i:i + _HEX] for i in range(0, len(raw) - len(raw) % _HEX, _HEX)}


def order_seen(conn: sqlite3.Connection, order_id: str, but: str) -> set[str]:
    """The subagent calls already counted by the order's other sessions"""
    out: set[str] = set()
    for (value,) in conn.execute(
            "SELECT m.value FROM meta m JOIN sessions s ON m.key = 'supervisor/' ||"
            " s.session_id || '/subagents' WHERE s.order_id = ? AND s.session_id != ?",
            (order_id, but)):
        try:
            out |= _digests((json.loads(value) or {}).get("seen"))
        except (ValueError, AttributeError):
            continue
    return out


def _add(into: dict[str, dict[str, int]], model: str, counts: dict[str, int]) -> None:
    acc = into.setdefault(model, dict.fromkeys(transcript.MODEL_KEYS, 0))
    for k in transcript.MODEL_KEYS:
        acc[k] = int(acc.get(k) or 0) + (1 if k == "api_calls" else int(counts.get(k) or 0))


def summary(state: dict[str, Any], error: str | None = None) -> dict[str, Any]:
    """`usage.subagents` from the reader's bookkeeping"""
    files = state.get("files") or {}
    models: dict[str, dict[str, int]] = {}
    for cur in files.values():
        transcript.add_by_model(models, cur.get("by_model") or {})
    return {"by_model": models, "files": len(files),
            # never read: a file read before and gone since (a cleanup) lost nothing
            "missing": sum(1 for c in files.values()
                           if c.get("missing") and not int(c.get("offset") or 0)),
            "skipped_lines": sum(int(c.get("skipped_lines") or 0) for c in files.values()),
            "uncounted": sum(int(c.get("uncounted") or 0) for c in files.values()),
            "error": error}


@dataclass
class Read:
    #: The new `usage.subagents`
    summary: dict[str, Any]
    #: The new bookkeeping to save, or None (an error: nothing read is kept)
    state: dict[str, Any] | None


def read(conn: sqlite3.Connection, row: sqlite3.Row,
         stored: dict[str, Any] | None) -> Read | None:
    """Count the session's subagent files past their cursors; None when nothing changed.
    Never raises: an error is kept in the summary (`error`), nothing it read is counted"""
    try:
        return _read(conn, row, stored)
    except Exception as exc:  # noqa: BLE001 - a subagent file never fails the session's count
        base = dict(stored) if isinstance(stored, dict) else summary({})
        base["error"] = f"{type(exc).__name__}: {exc}"[:200]
        return None if base == stored else Read(base, None)


def _read(conn: sqlite3.Connection, row: sqlite3.Row,
          stored: dict[str, Any] | None) -> Read | None:
    from .thin_client import leadcost  # lazily: the client package imports the cluster's verbs

    sid = row["session_id"]
    before = load(conn, sid)
    state = copy.deepcopy(before)
    files: dict[str, dict[str, Any]] = state.setdefault("files", {})
    seen_raw = str(state.get("seen") or "")
    mine = _digests(seen_raw)
    others = order_seen(conn, row["order_id"], sid)
    listed: set[str] = set()
    error = None
    if row["transcript_path"]:
        try:
            listed = {str(p) for p in directory(row["transcript_path"]).glob("*.jsonl")}
        except OSError as exc:
            error = f"subagents directory: {exc.strerror}"[:200]
    new: list[str] = []
    budget = READ_BUDGET
    for name in sorted(set(files) | listed):
        if budget <= 0:
            break
        cur = files.setdefault(name, {"offset": 0,
                                      "agent": Path(name).stem.removeprefix("agent-")})
        got = leadcost.advance(Path(name), cur, min(FILE_BUDGET, budget))
        if got is None:
            continue
        lines, _capped, _mtime, used, _replaced = got
        budget -= used
        for _start, line in lines:
            obj = leadcost.parse_line(line)
            if obj is None or obj.get("type") != "assistant":
                continue
            c = leadcost.parse_call(obj)
            if c is None:
                continue
            mid, model, counts = c
            k = format(leadcost.message_key(mid), f"0{_HEX}x")
            if k in mine or k in others:
                continue
            if len(mine) >= MAX_SEEN:
                cur["uncounted"] = int(cur.get("uncounted") or 0) + 1
                continue
            mine.add(k)
            new.append(k)
            _add(cur.setdefault("by_model", {}), model, counts)
            ts = leadcost.timestamp(obj)
            if ts is not None:
                cur["first_at"] = min(float(cur.get("first_at") or ts), ts)
                cur["last_at"] = max(float(cur.get("last_at") or ts), ts)
    state["seen"] = seen_raw + "".join(new)
    out = summary(state, error)
    if state == before and out == stored:
        return None
    return Read(out, state)
