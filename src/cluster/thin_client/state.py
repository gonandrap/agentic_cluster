"""The client's own state: `$CLUSTER_HOME/client/state.json`, written atomically

One JSON object, read and rewritten under an exclusive `flock` on `client/state.lock`, then
replaced by temp file and rename, so `client run` and `client answer` never lose each other's
writes and a crash leaves the old or the new file, never half of one.

    cursor     the last event id fully handled (its reactions are in this same file)
    orders     {order_id: {project, title, seq, state, repo, pr, url, head_sha, ready_seen_at,
                last_poll, reviews_relayed, feedback}}
    questions  {qid: {order_id, project, text, state, asked_at, notified_at, answer, by,
                answered_at, delivered_at, error}}
               state: awaiting | answered (recorded, not yet delivered) | delivered | refused
               | closed (answered elsewhere or withdrawn)
    outbox     [{key, kind, line, order_id, project, done: [channel, ...]}]  notices to send
    learnings  [{key, project, order_id, text}]  learnings to file
    done       [key, ...]  notices and learnings already enqueued: never enqueued twice
"""

import contextlib
import fcntl
import json
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

VERSION = 1


def empty() -> dict[str, Any]:
    return {"version": VERSION, "cursor": 0, "orders": {}, "questions": {}, "outbox": [],
            "learnings": [], "done": []}


class StateFile:
    def __init__(self, directory: Path):
        self.dir = directory
        self.path = directory / "state.json"
        self.lock_path = directory / "state.lock"

    def read(self) -> dict[str, Any]:
        """A snapshot, without the lock (for display only)"""
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return empty()
        base = empty()
        base.update(data)
        return base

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
            data = self.read()
            yield data
            self._write(data)


def enqueue_notice(data: dict[str, Any], key: str, kind: str, line: str,
                   order_id: str | None = None, project: str | None = None) -> bool:
    """Queue one notice unless its key was ever queued; True if queued"""
    if key in data["done"]:
        return False
    data["done"].append(key)
    data["outbox"].append({"key": key, "kind": kind, "line": line, "order_id": order_id,
                           "project": project, "done": []})
    return True


def enqueue_learning(data: dict[str, Any], key: str, project: str | None,
                     order_id: str | None, text: str) -> bool:
    if key in data["done"]:
        return False
    data["done"].append(key)
    data["learnings"].append({"key": key, "project": project, "order_id": order_id,
                              "text": text})
    return True
