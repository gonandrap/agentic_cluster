# cluster hook protocol 1
"""The client's own state: `$CLUSTER_HOME/client/state.json`, written atomically

One JSON object, read and rewritten under an exclusive `flock` on `client/state.lock`, then
replaced by temp file and rename, so `client run` and `client answer` never lose each other's
writes and a crash leaves the old or the new file, never half of one.

    cursor     the last event id fully handled (its reactions are in this same file)
    orders     {order_id: {project, title, seq, state, repo, pr, url, head_sha, next_poll,
                gh_attempts, reviews_relayed, feedback, reason, stalled}}
    questions  {qid: {order_id, project, text, state, asked_at, notified_at, answer, by,
                answered_at, delivered_at, error, attempts, next_try}}
               state: awaiting | answered (recorded, not yet delivered) | delivered | failed
               (delivery refused for good, `error` says why) | closed (answered elsewhere or
               withdrawn)
    outbox     [{key, kind, line, order_id, project, done: [channel], attempts, next_try}]
    learnings  [{key, project, order_id, text, attempts, next_try, error}]  to file
    done       [key, ...]  notices and learnings already enqueued: never enqueued twice
    rebuilding, suppressed, recovered   corrupt-file recovery (`StateFile`)
    halted     {at, reason}: the loop stopped on a contract mismatch
    holds      {project: reason}: why releases wait beyond the cap (`max_ready`)
    held_why   {order_id: {project, reason, since, detail, ...}}: why each held order waited
               at the last tick (from `status`)
    waiting    {order_id: {project, title, reason, since, waited_s, on, edges, detail}}: orders
               held at `finishing` by another order for `wait_minutes` or longer at the last
               tick (from `status`'s `waiting`)
    last_tick  when the loop last ticked (Unix time); `cluster inbox` reads it too
    config     {cap, max_ready, tick_seconds, wait_minutes, stall_minutes, loaded_at}: the
               settings the running loop loaded (at its start), published each tick;
               `cluster status` follows these
    lead_calls {orders: {order_id: {project, sessions: {session_id: {transcript, name, cwd,
               first, last, calls}}}}, projects: {project: {session_id: {...}}}}: the Claude
               sessions seen calling verbs (`leadcost`)
    lead_usage {orders: {order_id: {project, by_model, subagent_by_model, sessions, last,
               pruned}}, other: {order_id: {...the same}}, unattributed, ignored, uncounted:
               {project: {...}}, transcripts: {path: read position, open turn, held counts},
               seen_bytes (the id store's length these counts cover), resume_at, read_at}: the
               project leads' usage attributed to orders (`leadcost`); only the loop's
               `read_lead_usage` writes it. Counted message ids: `lead_seen.bin` beside it
"""

import contextlib
import copy
import fcntl
import json
import os
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

VERSION = 1


LISTS = ("outbox", "learnings", "done")
MAPS = ("orders", "questions")


def empty() -> dict[str, Any]:
    return {"version": VERSION, "cursor": 0, "orders": {}, "questions": {}, "outbox": [],
            "learnings": [], "done": [], "rebuilding": False, "suppressed": [],
            "recovered": None, "halted": None, "holds": {}, "held_why": {}, "waiting": {},
            "last_tick": None, "config": None, "lead_calls": {}, "lead_usage": {}}


def _valid(data: Any) -> bool:
    return (isinstance(data, dict) and data.get("version") == VERSION
            and isinstance(data.get("cursor"), int)
            and all(isinstance(data.get(k), list) for k in LISTS)
            and all(isinstance(data.get(k), dict) for k in MAPS))


class StateFile:
    """A corrupt `state.json` is moved aside (`state.json.corrupt-<unix time>`) and the state
    rebuilt: the cursor goes back to 0 and every event is replayed with `rebuilding` set, so
    reactions are recorded but notices and learnings are suppressed; once caught up, notices
    for what is still open (questions awaiting an answer, PRs still ready) are sent again."""

    def __init__(self, directory: Path, clock: Callable[[], float] = time.time):
        self.dir = directory
        self.path = directory / "state.json"
        self.lock_path = directory / "state.lock"
        self.clock = clock

    def _load(self) -> dict[str, Any]:
        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            return empty()
        try:
            data = json.loads(raw.decode("utf-8"))
        except ValueError:  # UnicodeDecodeError included
            data = None
        if not _valid(data):
            return self._recover()
        assert isinstance(data, dict)
        base = empty()
        base.update(data)
        return base

    def _recover(self) -> dict[str, Any]:
        now = self.clock()
        moved = self.path.with_name(f"state.json.corrupt-{int(now)}")
        n = 1
        while moved.exists():
            moved = self.path.with_name(f"state.json.corrupt-{int(now)}-{n}")
            n += 1
        self.path.replace(moved)
        data = empty()
        data.update(rebuilding=True, recovered={"at": now, "moved_to": str(moved)})
        self._write(data)  # the rebuild survives a transaction that then fails
        return data

    def read(self) -> dict[str, Any]:
        """A consistent snapshot, taken under the lock (recovering a corrupt file)"""
        with self.transaction() as data:
            return copy.deepcopy(data)

    def peek(self) -> dict[str, Any]:
        """A consistent snapshot, taken under the lock, and nothing written back"""
        self.dir.mkdir(parents=True, exist_ok=True)
        with open(self.lock_path, "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            return self._load()

    def _write(self, data: dict[str, Any]) -> None:
        tmp = self.path.with_name(f".state.{os.getpid()}.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=1, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        tmp.replace(self.path)

    @contextlib.contextmanager
    def transaction(self) -> Iterator[dict[str, Any]]:
        """Lock, load, yield for changes, write back atomically; nothing written on error"""
        self.dir.mkdir(parents=True, exist_ok=True)
        with open(self.lock_path, "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            data = self._load()
            yield data
            self._write(data)


#: A loop whose last tick is older than this looks down (seconds): at least 5 minutes, else
#: 30 ticks (a tick polls `gh` for every ready PR and can take a while)
LOOP_DOWN_MIN_S = 300.0
LOOP_DOWN_TICKS = 30


def loop_down_after(tick_seconds: float) -> float:
    return max(LOOP_DOWN_MIN_S, LOOP_DOWN_TICKS * tick_seconds)


def loop_view(last_tick: float | None, tick_seconds: float,
              now: float | None = None) -> dict[str, Any]:
    """`{last_tick, age_s, loop, down, detail}` of the client loop from its last tick time;
    `loop`: `running`, `down` (the tick is too old) or `never_run` (none recorded: a neutral
    fact on a home where orders are released by hand, so `down` is false)"""
    ts = time.time() if now is None else now
    threshold = loop_down_after(tick_seconds)
    if last_tick is None:
        return {"last_tick": None, "age_s": None, "loop": "never_run", "down": False,
                "detail": "no client loop has run on this home"}
    age = max(0.0, ts - float(last_tick))
    down = age > threshold
    detail = (f"the client loop looks down: last tick {age:.0f} s ago (more than"
              f" {threshold:.0f} s); held orders are not released and PRs not polled"
              if down else f"last tick {age:.0f} s ago")
    return {"last_tick": float(last_tick), "age_s": round(age, 1),
            "loop": "down" if down else "running", "down": down, "detail": detail}


def enqueue_notice(data: dict[str, Any], key: str, kind: str, line: str,
                   order_id: str | None = None, project: str | None = None) -> bool:
    """Queue one notice unless its key was ever queued; True if queued"""
    if key in data["done"]:
        return False
    data["done"].append(key)
    notice = {"key": key, "kind": kind, "line": line, "order_id": order_id,
              "project": project, "done": [], "attempts": 0, "next_try": 0.0}
    data["suppressed" if data.get("rebuilding") else "outbox"].append(notice)
    return True


def enqueue_learning(data: dict[str, Any], key: str, project: str | None,
                     order_id: str | None, text: str) -> bool:
    if key in data["done"]:
        return False
    data["done"].append(key)
    if data.get("rebuilding"):  # filed before the state was lost: never filed twice
        return False
    data["learnings"].append({"key": key, "project": project, "order_id": order_id,
                              "text": text, "attempts": 0, "next_try": 0.0, "error": None})
    return True

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
