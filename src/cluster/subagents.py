# cluster hook protocol 1
"""The subagents of an order's cluster sessions, counted into the order (design 2.5 "Subagents
of cluster sessions")

A cluster session (lead, worker, reviewer, integrator) may start Claude Code subagents; each
writes its own transcript under `<the session's transcript without .jsonl>/subagents/*.jsonl`,
which the session's own count (`sessions.record_usage`) never reads. The supervisor's
`subagents` stage counts them (`Counter.tick`), apart from every session count, under one budget
per tick:

- **bounded per tick**: at most `tick_bytes` bytes read and `tick_s` seconds spent per tick for
  every order together (the supervisor's `Config`); what is left is resumed at the next ticks
  from each file's cursor. Orders take turns: live orders first, then ended orders with work
  left, each group least recently served first, with `RESERVE` of every tick's bytes and time
  kept for ended orders while any waits (so they always drain); a file stopped before a whole
  line fit is served first at a later tick, with the whole budget, so every line ends up read
  or skipped. A session's directory is listed again only when it changed (its mtime), each
  entry listed charged `ENTRY_COST` bytes;
- **scheduled until done**: a session is read again whenever it was counted since (its turn
  end, its state, its transcript offset or path changed: its `mark`) and for as long as one of
  its files has bytes left (`pending`), whatever its turns do; an ended session is read until
  nothing is left;
- **incrementally**: each file from its cursor (offset, inode, a digest of the bytes just before
  the offset); a file replaced, shortened (truncated) or rewritten in place is read again from
  its start, its calls already counted skipped by id;
- **once**: a call counts by the 8-byte digest of its `message.id` (`leadcost.message_key`),
  across every subagent file of every session of the order: a resumed or forked session whose
  files copy earlier messages, or one path reachable from two sessions (counted under the first
  that found it), counts each call once. At most `MAX_SEEN` ids per order; past it a call is not
  counted (`uncounted`: an under-count, a gap, never a double count);
- **guarded**: the order's ids and cursors are read at one version of the order's state and
  written only if the state is still at that version, in one write transaction
  (compare-and-set): two counters can never both count a call; the loser's read is dropped and
  done again;
- **never silent**: a line longer than `tick_bytes` is skipped (`skipped_lines`), a file past
  `file_cap` bytes is read no further (`capped`, its bytes left reported), a file that cannot
  be opened is `missing`; the bytes of a file known at its last sight and never read are
  recorded `lost` whenever they can no longer be read where they were (the file is gone,
  shorter than at its last sight, or replaced: another inode, other bytes before the cursor,
  or back after it was seen gone),
  a per-file count and byte total that only grows (`_lose`); one gone after it was read to its
  end lost nothing;
  any other error is kept (`error`); each is a gap of the order's cost, and a session with
  bytes still to read is `pending`. None fails the tick.

What is kept (meta, additive):
- `subagents/<order_id>`: `{v, since, done, error, sessions: {session_id: {mark, pending,
  error}}, files: {path: {session, agent, offset, end, size, ino, tail, skipping, need,
  capped, missing, resets, head, lost, lost_bytes, skipped_lines, uncounted, by_model, first_at,
  last_at}}}`. `first_at` /
  `last_at` (the file's first and last call times) place a subagent's cost in the order's
  timeline (`ordercost`).
- `subagents/<order_id>/seen/<v>`: the ids counted by the write that made version `v`, base64 of
  8-byte digests; the counter keeps them in memory and loads only versions it has not seen.
- Once the order has ended (`merged`, `cancelled`, `failed`: none leaves those) and nothing is
  left to read, the ids are deleted and the state keeps its totals and cursors (`done`): a done
  order is not read, nor looked at, again.
"""

import base64
import hashlib
import json
import os
import sqlite3
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import db, transcript, vendors

KEY = "subagents/{order_id}"
#: Defaults of the supervisor's `Config` (`subagent_tick_bytes`, `subagent_tick_s`,
#: `subagent_file_cap`)
TICK_BYTES = 8 * 1024 * 1024
TICK_S = 0.25
FILE_CAP = 256 * 1024 * 1024
#: Counted ids remembered per order; past it a new call is not counted (`uncounted`)
MAX_SEEN = 100_000
#: Ended orders (no order leaves these states): not read unless already begun (no backfill of
#: orders ended before this existed); their ids are pruned once nothing is left to read
ENDED = ("merged", "cancelled", "failed")
#: The share of every tick's bytes and time kept for ended orders while one waits
RESERVE = 0.25
#: Bytes a listed directory entry costs against the tick's budget
ENTRY_COST = 256
_DIGEST = 8
#: Bytes from a file's start whose digest the cursor keeps (`head`): with the inode, the size
#: and the bytes just before the cursor (`tail`), what tells a file replaced
HEAD = 256
#: Subagent cost modes (`vendors.subagent_cost_mode`, Decision S11) whose per-child transcripts
#: live under `<stem>/subagents/*.jsonl`:
#: - `"separate_jsonl"` (Claude, default): CLI writes child JSONL files there directly.
#: - `"thread_stream"` (Codex Phase 3): adapter writes per-child-thread JSONL records there in
#:   Claude's canonical shape so `Counter` scans them unchanged once Phase 3 lands.
#: Modes outside this set (`"folded_in_parent"`, e.g. `agy`) already aggregate child usage into
#: the parent session's transcript, so `Counter` skips filesystem scanning completely.
SCANNED_MODES = frozenset({"separate_jsonl", "thread_stream"})


def cost_mode(row: sqlite3.Row | Mapping[str, Any] | None = None, *,
              vendor: str | None = None) -> str:
    """The subagent cost mode (`vendors.subagent_cost_mode`) for a session row or vendor name.
    `vendor` overrides `row["vendor"]`; omitted or pre-schema-2 rows default to Claude's
    `"separate_jsonl"`"""
    if vendor is not None:
        name: str | None = vendor
    elif row is not None and "vendor" in row.keys():
        val = row["vendor"]
        name = val if isinstance(val, str) else None
    else:
        name = None
    return vendors.subagent_cost_mode(name)


def is_folded(row: sqlite3.Row | Mapping[str, Any] | None = None, *,
              vendor: str | None = None) -> bool:
    """Whether child subagent usage is already folded into the parent session's transcript
    (`"folded_in_parent"`, e.g. `agy`), so `<stem>/subagents/*.jsonl` must not be scanned"""
    return cost_mode(row, vendor=vendor) == "folded_in_parent"


def key(order_id: str) -> str:
    return KEY.format(order_id=order_id)


def _seen_prefix(order_id: str) -> str:
    return key(order_id) + "/seen/"


def _seen_range(order_id: str) -> tuple[str, str]:
    """[lo, hi) of the order's id rows: a key range the meta primary key serves"""
    prefix = _seen_prefix(order_id)
    return prefix, prefix[:-1] + chr(ord("/") + 1)


#: The id rows past one version up to another (a range on the primary key)
SEEN_SQL = "SELECT value FROM meta WHERE key > ? AND key <= ?"
#: Every id row of an order (a range on the primary key)
PRUNE_SQL = "DELETE FROM meta WHERE key >= ? AND key < ?"


def directory(transcript_path: str) -> Path:
    """Where a session's subagent transcripts are: next to its own, under its stem"""
    return Path(transcript_path).with_suffix("") / "subagents"


def _parse(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def load(conn: sqlite3.Connection, order_id: str) -> dict[str, Any]:
    """The order's subagent state ({} when never read). Opens no transaction"""
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key(order_id),)).fetchone()
    return _parse(None if row is None else row[0])


def mark(row: sqlite3.Row) -> list[Any]:
    """What a session's last read is compared with: it is read again when this changed"""
    return [row["last_turn_at"], row["state"], row["transcript_offset"], row["transcript_path"]]


def _add(into: dict[str, dict[str, int]], model: str, counts: dict[str, int]) -> None:
    acc = into.setdefault(model, dict.fromkeys(transcript.MODEL_KEYS, 0))
    for k in transcript.MODEL_KEYS:
        acc[k] = int(acc.get(k) or 0) + (1 if k == "api_calls" else int(counts.get(k) or 0))


def session_view(state: dict[str, Any], row: sqlite3.Row, *,
                 vendor: str | None = None) -> dict[str, Any] | None:
    """One session's subagents as counted: `{by_model, files, missing, skipped_lines, uncounted,
    capped_files, capped_bytes, pending, pending_files, pending_bytes, lost_files, lost_bytes,
    error}`; null when they were never read (`ordercost` tells pending from never counted by
    the order's state). For a `"folded_in_parent"` vendor (`agy`), child usage is already
    aggregated in the parent transcript, so returns an empty complete view with
    `subagents_folded: True` without requiring any directory scan"""
    if is_folded(row, vendor=vendor):
        return {"by_model": {}, "files": 0, "missing": 0, "skipped_lines": 0,
                "uncounted": 0, "capped_files": 0, "capped_bytes": 0,
                "pending": False, "pending_files": 0, "pending_bytes": 0,
                "lost_files": 0, "lost_bytes": 0, "error": None,
                "subagents_folded": True}
    sid = row["session_id"]
    entry = (state.get("sessions") or {}).get(sid)
    if not isinstance(entry, dict):
        return None
    files = [c for c in (state.get("files") or {}).values() if c.get("session") == sid]
    models: dict[str, dict[str, int]] = {}
    for c in files:
        transcript.add_by_model(models, c.get("by_model") or {})
    capped = [c for c in files if c.get("capped")]
    left = [c for c in files if _left(c)]
    lost = [c for c in files if int(c.get("lost") or 0)]
    pending = bool(entry.get("pending") or left) or (
        not state.get("done") and entry.get("mark") != mark(row))
    return {"by_model": models, "files": len(files),
            # never read: a file read before and gone since (a cleanup) lost nothing
            "missing": sum(1 for c in files if c.get("missing") and not int(c.get("offset") or 0)),
            "skipped_lines": sum(int(c.get("skipped_lines") or 0) for c in files),
            "uncounted": sum(int(c.get("uncounted") or 0) for c in files),
            "capped_files": len(capped),
            "capped_bytes": sum(max(0, int(c.get("size") or 0) - int(c.get("offset") or 0))
                                for c in capped),
            "pending": pending, "pending_files": len(left),
            "pending_bytes": sum(int(c.get("size") or 0) - _end(c) for c in left),
            "lost_files": len(lost),
            "lost_bytes": sum(int(c.get("lost_bytes") or 0) for c in lost),
            "error": entry.get("error") or state.get("error")}


def _end(cur: dict[str, Any]) -> int:
    end = cur.get("end")
    return int(end if end is not None else cur.get("offset") or 0)


def _left(cur: dict[str, Any]) -> bool:
    """A file with bytes still to read (not past the cap, not missing)"""
    return (not cur.get("capped") and not cur.get("missing")
            and int(cur.get("size") or 0) > _end(cur))


def _lose(cur: dict[str, Any], size: int | None = None) -> None:
    """Record as lost the bytes of a file known at its last sight and never read, when the
    reader can no longer read them where they were: the file is gone, shorter than at its
    last sight (`size`: what is left; the bytes past it are gone), or another file (another
    inode, other bytes before the cursor). The one rule of every reset path. Recorded loss
    only grows: a file that comes back is read again (its calls already counted skipped by
    id), and what was recorded stays recorded"""
    offset = int(cur.get("offset") or 0)
    keep = offset if size is None else max(size, offset)
    outstanding = max(0, int(cur.get("size") or 0) - keep)
    if outstanding:
        cur["lost_bytes"] = int(cur.get("lost_bytes") or 0) + outstanding
        cur["lost"] = int(cur.get("lost") or 0) + 1
    cur["size"] = keep  # recorded once: what is past `keep` is no longer outstanding


def counting(state: dict[str, Any]) -> bool:
    """The order's subagents are being counted (begun, not done)"""
    return bool(state) and not state.get("done")


# -- reading


@dataclass
class _Budget:
    bytes_left: int
    deadline: float
    full: int
    #: Bytes and time kept back (for ended orders) while a live order reads
    floor: int = 0
    floor_s: float = 0.0

    def avail(self) -> int:
        return self.bytes_left - self.floor

    def spent(self) -> bool:
        return (self.avail() <= 2 * (_tail_len() + HEAD)
                or time.monotonic() >= self.deadline - self.floor_s)


def _tail_len() -> int:
    from .thin_client import leadcost  # lazily: the client package imports the cluster's verbs
    return leadcost.TAIL


def _head(f: Any, offset: int) -> str | None:
    """The digest of the file's first bytes up to `offset` (at most `HEAD`)"""
    if offset <= 0:
        return None
    f.seek(0)
    return hashlib.blake2b(f.read(min(HEAD, offset)), digest_size=8).hexdigest()


def _chunk(path: Path, cur: dict[str, Any], budget: _Budget, cap: int
           ) -> list[bytes] | None:
    """The new complete lines of `path` past `cur`, `cur` moved after them, at most the
    budget's bytes read (the cursor checks included). None: missing"""
    from .thin_client import leadcost

    tail = leadcost.TAIL
    try:
        with open(path, "rb") as f:
            st = os.fstat(f.fileno())
            size = st.st_size
            offset = int(cur.get("offset") or 0)
            used = 0
            # Invariant: every byte of the file ever seen is counted (before the cursor), still
            # outstanding (cursor to its last recorded size) or recorded lost, and recorded loss
            # never decreases. So a file shorter than at its last sight lost the bytes it shed
            # down to the cursor, here; anything it shed below the cursor is a reset (below)
            if size < int(cur.get("size") or 0):
                _lose(cur, size)
            if offset:
                used += min(tail, offset)
                used += min(HEAD, offset)
                # a file back after it was seen gone is read again whole (its inode and its
                # sampled bytes may well match: counted calls are skipped by id)
                replaced = (cur.get("missing") or cur.get("ino") not in (None, st.st_ino)
                            or size < offset
                            or leadcost.tail_digest(f, offset) != cur.get("tail")
                            or ("head" in cur and _head(f, offset) != cur.get("head")))
                if replaced:
                    _lose(cur)
                    offset = 0
                    cur.update(end=0, resets=int(cur.get("resets") or 0) + 1, skipping=False,
                               capped=False)
            cur.update(size=size, ino=st.st_ino, missing=False)
            if offset >= cap:
                cur.update(capped=True, offset=offset)
                budget.bytes_left -= used
                return []
            n = max(0, min(budget.avail() - used - tail - HEAD, size - offset, cap - offset))
            f.seek(offset)
            data = f.read(n)
            used += len(data)
            pos = offset
            lines: list[bytes] = []
            skipping = bool(cur.get("skipping"))
            if skipping:
                nl = data.find(b"\n")
                if nl < 0:
                    pos, data = pos + len(data), b""
                else:
                    pos, data, skipping = pos + nl + 1, data[nl + 1:], False
            last = data.rfind(b"\n")
            if last >= 0:
                lines = data[:last].split(b"\n")
                pos += last + 1
                data = data[last + 1:]
            need = False
            if data and not skipping:
                # the longest line a tick can hold: its budget less the cursor checks
                if len(data) >= budget.full - 4 * tail - 2 * HEAD:
                    # a line longer than a whole tick's budget: skipped to its newline
                    skipping, pos = True, pos + len(data)
                    cur["skipped_lines"] = int(cur.get("skipped_lines") or 0) + 1
                elif not lines and pos + len(data) < min(size, cap):
                    # no whole line fit in what was left of the tick: served first at a later
                    # tick, with the whole budget (every line ends up read or skipped)
                    need = True
            if pos + len(data) >= cap and size > cap:
                cur["capped"] = True
            used += min(tail, pos) + min(HEAD, pos)
            # `end`: the bytes looked at (a line still being written at the file's end is not
            # left to read: it is read once it ends, at the session's next count)
            cur.update(offset=pos, end=pos if skipping else pos + len(data),
                       tail=leadcost.tail_digest(f, pos), head=_head(f, pos),
                       skipping=skipping, need=need)
    except OSError:
        if not cur.get("missing"):
            _lose(cur)
        cur["missing"] = True
        return None
    budget.bytes_left -= used
    return lines


@dataclass
class Counter:
    """The supervisor's subagent counter: its memory between ticks (the ids of each order it
    read, the order it served last); everything durable is in meta"""

    #: order id -> (state version, the ids counted up to it)
    seen: dict[str, tuple[int, set[int]]] = field(default_factory=dict)
    #: order id -> the tick it was last served at
    served: dict[str, int] = field(default_factory=dict)
    #: subagent directory -> ((inode, mtime), its `*.jsonl` files): listed again on a change
    listings: dict[str, tuple[tuple[int, int], set[str]]] = field(default_factory=dict)
    ticks: int = 0

    def tick(self, conn: sqlite3.Connection, now: float, *, tick_bytes: int = TICK_BYTES,
             tick_s: float = TICK_S, file_cap: int = FILE_CAP) -> dict[str, Any]:
        """One budgeted pass: `{bytes, orders, sessions, calls, left, lost}` (`left`: orders
        with work still to do; `lost`: writes that lost their compare-and-set)"""
        self.ticks += 1
        budget = _Budget(tick_bytes, time.monotonic() + tick_s, tick_bytes)
        out = {"bytes": 0, "orders": 0, "sessions": 0, "calls": 0, "left": 0, "lost": 0,
               "pruned": 0, "errors": 0}
        work = self._candidates(conn)
        ended_waiting = any(ostate in ENDED for _, ostate, *_ in work)
        for oid, ostate, raw, rows, todo in work:
            # while an ended order waits, a live one reads no further than the reserve
            hold = ended_waiting and ostate not in ENDED
            budget.floor = int(tick_bytes * RESERVE) if hold else 0
            budget.floor_s = tick_s * RESERVE if hold else 0.0
            if budget.spent():
                out["left"] += 1
                continue
            before = budget.bytes_left
            try:
                r = self._order(conn, oid, ostate, raw, rows, todo, budget, file_cap, now)
            except Exception as exc:  # noqa: BLE001 - one order never stops the others
                out["bytes"] += before - budget.bytes_left
                out["errors"] += 1
                self.served[oid] = self.ticks
                self.seen.pop(oid, None)
                _record_error(conn, oid, raw, f"{type(exc).__name__}: {exc}"[:200], now)
                continue
            out["bytes"] += before - budget.bytes_left
            if r is None:
                out["lost"] += 1
                continue
            self.served[oid] = self.ticks
            out["orders"] += 1
            out["sessions"] += r["sessions"]
            out["calls"] += r["calls"]
            out["pruned"] += r["pruned"]
            out["left"] += r["left"]
        budget.floor, budget.floor_s = 0, 0.0
        return out

    def _candidates(self, conn: sqlite3.Connection
                    ) -> list[tuple[str, str, str | None, list[sqlite3.Row], list[sqlite3.Row]]]:
        """Orders with something to read, in serving order: a file stopped inside a line first,
        then live orders, then ended ones; least recently served first"""
        marks = ",".join("?" * len(ENDED))
        orders = conn.execute(
            "SELECT o.order_id, o.state, o.created_at, m.value FROM orders o LEFT JOIN meta m"
            " ON m.key = 'subagents/' || o.order_id WHERE o.state NOT IN"
            f" ({marks}) OR (m.value IS NOT NULL AND json_extract(m.value, '$.done') IS NULL)",
            ENDED).fetchall()
        out = []
        for o in orders:
            state = _parse(o["value"])
            rows = conn.execute("SELECT * FROM sessions WHERE order_id = ? ORDER BY created_at,"
                                " session_id", (o["order_id"],)).fetchall()
            todo = [r for r in rows if _needs(state, r)]
            if not todo and not (o["state"] in ENDED and state and not state.get("done")):
                continue
            need = any(c.get("need") for c in (state.get("files") or {}).values())
            out.append((not need, o["state"] in ENDED, self.served.get(o["order_id"], 0),
                        o["created_at"], o["order_id"], o["state"], o["value"], rows, todo))
        out.sort(key=lambda t: t[:5])
        return [t[4:] for t in out]

    def _listing(self, d: Path, budget: _Budget) -> set[str]:
        """The `*.jsonl` files of a session's subagent directory, listed again only when the
        directory changed (its mtime and inode); each entry listed costs `ENTRY_COST` bytes of
        the tick's budget. A directory that does not exist (yet) lists nothing"""
        try:
            st = d.stat()
        except FileNotFoundError:
            self.listings.pop(str(d), None)
            return set()
        stamp = (st.st_ino, st.st_mtime_ns)
        cached = self.listings.get(str(d))
        if cached is not None and cached[0] == stamp:
            return cached[1]
        names: set[str] = set()
        n = 0
        with os.scandir(d) as it:
            for e in it:
                n += 1
                if e.name.endswith(".jsonl"):
                    names.add(os.path.join(d, e.name))
        # charged up to what the tick has left: a tick never reports more than its budget
        budget.bytes_left -= min(n * ENTRY_COST, max(0, budget.bytes_left))
        self.listings[str(d)] = (stamp, names)
        return names

    def _ids(self, conn: sqlite3.Connection, oid: str, v: int) -> set[int]:
        """The order's counted ids at version `v`, loading only the versions not in memory"""
        have_v, ids = self.seen.get(oid, (0, set()))
        if have_v > v:
            have_v, ids = 0, set()
        prefix = _seen_prefix(oid)
        ids = set(ids)
        for (value,) in conn.execute(SEEN_SQL, (f"{prefix}{have_v:08d}", f"{prefix}{v:08d}")):
            try:
                raw = base64.b64decode(value or "")
            except ValueError:
                continue
            ids.update(int.from_bytes(raw[i:i + _DIGEST], "big")
                       for i in range(0, len(raw) - len(raw) % _DIGEST, _DIGEST))
        self.seen[oid] = (v, ids)
        return ids

    def _order(self, conn: sqlite3.Connection, oid: str, ostate: str, raw: str | None,
               rows: list[sqlite3.Row], todo: list[sqlite3.Row], budget: _Budget,
               file_cap: int, now: float) -> dict[str, Any] | None:
        from .thin_client import leadcost

        state = _parse(raw) or {"v": 0, "since": now, "sessions": {}, "files": {}}
        v = int(state.get("v") or 0)
        before = json.dumps(state, sort_keys=True)
        state.pop("error", None)  # a read that goes through clears the last one's error
        seen = self._ids(conn, oid, v)
        files: dict[str, dict[str, Any]] = state.setdefault("files", {})
        sess: dict[str, dict[str, Any]] = state.setdefault("sessions", {})
        new: list[int] = []
        calls = 0
        scanned = 0
        for row in todo:
            if budget.spent():
                break
            if cost_mode(row) not in SCANNED_MODES:
                continue
            sid = row["session_id"]
            entry = sess.setdefault(sid, {"mark": None, "pending": True})
            entry.pop("error", None)
            listed: set[str] = set()
            if row["transcript_path"]:
                try:
                    listed = self._listing(directory(row["transcript_path"]), budget)
                except OSError as exc:
                    entry["error"] = f"subagents directory: {exc.strerror}"[:200]
            for name in listed:
                if name not in files:
                    files[name] = {"session": sid, "offset": 0,
                                   "agent": Path(name).stem.removeprefix("agent-")}
            unread = False
            mine = sorted((n for n, c in files.items() if c.get("session") == sid),
                          key=lambda n: (not files[n].get("need"), n))
            for name in mine:
                cur = files[name]
                if cur.get("capped"):
                    continue
                if budget.spent():
                    unread = True  # not looked at this tick: its session stays pending
                    continue
                lines = _chunk(Path(name), cur, budget, file_cap)
                for line in lines or ():
                    obj = leadcost.parse_line(line)
                    if obj is None or obj.get("type") != "assistant":
                        continue
                    c = leadcost.parse_call(obj)
                    if c is None:
                        continue
                    mid, model, counts = c
                    k = leadcost.message_key(mid)
                    if k in seen:
                        continue
                    if len(seen) >= MAX_SEEN:
                        cur["uncounted"] = int(cur.get("uncounted") or 0) + 1
                        continue
                    seen.add(k)
                    new.append(k)
                    calls += 1
                    _add(cur.setdefault("by_model", {}), model, counts)
                    ts = leadcost.timestamp(obj)
                    if ts is not None:
                        cur["first_at"] = min(float(cur.get("first_at") or ts), ts)
                        cur["last_at"] = max(float(cur.get("last_at") or ts), ts)
            left = unread or any(_left(files[n]) for n in mine)
            entry["pending"] = left
            if not left:
                entry["mark"] = mark(row)
            scanned += 1
        left_sessions = sum(1 for r in rows if _needs(state, r))
        prune = ostate in ENDED and not left_sessions
        if prune:
            state["done"] = True
            state["seen_pruned"] = len(seen)
            for cur in files.values():
                for k in ("ino", "tail", "head", "skipping", "need"):
                    cur.pop(k, None)
        state["v"] = v + 1
        try:
            with db.write(conn):
                now_raw = conn.execute("SELECT value FROM meta WHERE key = ?",
                                       (key(oid),)).fetchone()
                if (None if now_raw is None else now_raw[0]) != raw:
                    self.seen.pop(oid, None)  # another writer: this read is dropped
                    return None
                if json.dumps({**state, "v": v}, sort_keys=True) == before:
                    return {"sessions": scanned, "calls": 0, "pruned": 0,
                            "left": int(bool(left_sessions))}
                conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                             (key(oid), json.dumps(state, sort_keys=True)))
                if new:
                    conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                                 (f"{_seen_prefix(oid)}{v + 1:08d}", _pack(new)))
                if prune:
                    conn.execute(PRUNE_SQL, _seen_range(oid))
        except BaseException:
            self.seen.pop(oid, None)
            raise
        if prune:
            self.seen.pop(oid, None)
        else:
            self.seen[oid] = (v + 1, seen)
        return {"sessions": scanned, "calls": calls, "pruned": int(prune),
                "left": int(bool(left_sessions))}


def _record_error(conn: sqlite3.Connection, oid: str, raw: str | None, error: str,
                  now: float) -> None:
    """Keep a read's error on the order's state (a gap of its cost), nothing it read; the order
    is read again at the next ticks"""
    try:
        with db.write(conn):
            row = conn.execute("SELECT value FROM meta WHERE key = ?", (key(oid),)).fetchone()
            if (None if row is None else row[0]) != raw:
                return
            state = _parse(raw) or {"v": 0, "since": now, "sessions": {}, "files": {}}
            state["error"] = error
            state["v"] = int(state.get("v") or 0) + 1
            conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                         (key(oid), json.dumps(state, sort_keys=True)))
    except Exception:  # noqa: BLE001, S110 - the error is the tick's own; nothing to add
        pass


def _pack(ids: Iterable[int]) -> str:
    return base64.b64encode(b"".join(i.to_bytes(_DIGEST, "big") for i in ids)).decode()


def _needs(state: dict[str, Any], row: sqlite3.Row, *, vendor: str | None = None) -> bool:
    """A session has something to read: never read, read before it was last counted, or bytes
    left in one of its files. Folded-in-parent vendors (`agy`) are never scanned"""
    if state.get("done"):
        return False
    if cost_mode(row, vendor=vendor) not in SCANNED_MODES:
        return False
    entry = (state.get("sessions") or {}).get(row["session_id"])
    if not isinstance(entry, dict):
        return True
    return bool(entry.get("pending")) or entry.get("mark") != mark(row)

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
