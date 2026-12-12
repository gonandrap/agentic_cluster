"""Hand-written fixtures for the order cost tests (`test_ordercost.py`): transcript lines, an
order's rows and events at fixed times, and the golden order whose old report fields must not
change. Nothing here reads a real transcript; every path is under the test's tmp directory."""

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import rows

from cluster import db, events, sessions

T0 = datetime(2026, 12, 1, 10, 0, tzinfo=UTC).timestamp()
MODEL = "claude-opus-5-5"


def iso(t: float) -> str:
    return datetime.fromtimestamp(T0 + t, UTC).isoformat().replace("+00:00", "Z")


def prompt(text: str, t: float) -> str:
    return json.dumps({"type": "user", "timestamp": iso(t),
                       "message": {"role": "user", "content": text}}) + "\n"


def call(mid: str, t: float, *, inp: int = 10, out: int = 5, read: int = 1000, w5: int = 100,
         w1: int = 0, model: str = MODEL, split: bool = True) -> str:
    usage: dict[str, Any] = {"input_tokens": inp, "output_tokens": out,
                             "cache_read_input_tokens": read,
                             "cache_creation_input_tokens": w5 + w1}
    if split:
        usage["cache_creation"] = {"ephemeral_5m_input_tokens": w5,
                                   "ephemeral_1h_input_tokens": w1}
    return json.dumps({"type": "assistant", "timestamp": iso(t), "message": {
        "id": mid, "model": model, "role": "assistant",
        "content": [{"type": "text", "text": "x"}], "usage": usage}}) + "\n"


def ev(conn: sqlite3.Connection, type_: str, t: float, order_id: str = "o-1",
       **fields: Any) -> None:
    with db.write(conn):
        events.append_for_order(conn, type_, order_id, ts=T0 + t, **fields)


def order(conn: sqlite3.Connection, order_id: str = "o-1", *, state: str = "merged",
          project: str = "p", pushed: float = 0.0, main_pr: int | None = None,
          vendor: str = "claude") -> None:
    rows.order(conn, order_id, state=state, project=project, main_pr=main_pr)
    with db.write(conn):
        conn.execute("UPDATE orders SET created_at = ?, released_at = ?, vendor = ?"
                     " WHERE order_id = ?", (T0 + pushed, T0 + pushed + 10, vendor, order_id))


def session(conn: sqlite3.Connection, sid: str, role: str, created: float,
            path: Path | None, order_id: str = "o-1", task: str | None = None,
            state: str = "ended", vendor: str = "claude") -> None:
    with db.write(conn):
        conn.execute("INSERT INTO sessions (session_id, name, order_id, task_id, role, state,"
                     " vendor, transcript_path, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                     (sid, f"n-{sid}", order_id, task, role, state, vendor,
                      None if path is None else str(path), T0 + created))


def transcript(tmp: Path, name: str, text: str) -> Path:
    path = tmp / "sessions" / f"{name}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def subagent(main: Path, agent: str, text: str) -> Path:
    path = main.with_suffix("") / "subagents" / f"agent-{agent}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def golden(conn: sqlite3.Connection, tmp: Path, *, with_subagents: bool = False) -> None:
    """A merged order counted the way the store counts it (transcripts read by
    `record_usage`): the report's existing fields for it are frozen in
    `golden/report-no-subagents.json` and, with subagent transcripts next to the lead's and the
    worker's, `golden/report-with-subagents.json` (both captured from main's code, before
    subagent counting existed: main never read those files)"""
    order(conn, "o-1", state="merged", main_pr=20)
    ev(conn, "cluster_state", 10, **{"from": "held", "to": "starting", "reason": "release"})
    ev(conn, "cluster_state", 12, **{"from": "starting", "to": "running", "reason": "started"})
    lead = transcript(tmp, "lead", prompt("lead the order", 11) + call("l1", 12, inp=100)
                      + call("l2", 13, w1=50))
    work = transcript(tmp, "worker", prompt("build it", 20) + call("w1", 21, inp=1000)
                      + call("w2", 22, out=900))
    rev = transcript(tmp, "rev", prompt("review 11", 40) + call("r1", 41, w5=0, w1=0,
                                                                 model="claude-sonnet-5-5"))
    if with_subagents:
        subagent(lead, "g1", prompt("check", 14) + call("gs1", 15, inp=40) + call("gs2", 16))
        subagent(work, "g2", prompt("look", 23) + call("gs3", 24, out=70))
    session(conn, "s-lead", "lead", 11, lead)
    session(conn, "s-w1", "worker", 20, work, task="t-1")
    session(conn, "s-r1", "reviewer", 40, rev, task="t-1")
    session(conn, "s-none", "worker", 45, None, task="t-2")
    with db.write(conn):
        conn.execute("INSERT INTO prs (order_id, number, task_id, base, state, ci_state,"
                     " review_state, created_at, updated_at) VALUES ('o-1', 11, 't-1',"
                     " 'cluster/k-o-1', 'merged', 'green', 'pass', ?, ?)", (T0 + 30, T0 + 30))
        conn.execute("INSERT INTO commands (command_id, verb, issuer, order_id, mode, args,"
                     " args_hash, state, created_at, applied_at) VALUES ('c1', 'review',"
                     " 's-r1', 'o-1', 'S', ?, 'h', 'applied', ?, ?)",
                     (json.dumps({"pr": 11, "verdict": "pass", "findings": 0}), T0 + 50,
                      T0 + 50))
    ev(conn, "integrated", 60, task_id="t-1", pr=11, merge_sha="a", method="squash")
    ev(conn, "cluster_state", 70, **{"from": "running", "to": "finishing", "reason": "complete"})
    ev(conn, "ready_for_main", 80, pr=20, url="u", head_sha="h")
    ev(conn, "cluster_state", 80, **{"from": "finishing", "to": "ready_for_main",
                                     "reason": "ci_green"})
    ev(conn, "merged", 200, pr=20, merge_sha="m")
    ev(conn, "cluster_state", 200, **{"from": "ready_for_main", "to": "merged",
                                      "reason": "merged"})
    # counted last: a count's `session` event is stamped with the clock, and the report's merge
    # times read the latest event up to each merge
    for sid in ("s-lead", "s-w1", "s-r1", "s-none"):
        sessions.record_usage(conn, sid)


#: The report fields that depend on where the test runs, never compared
UNSTABLE = ("prices",)


def stable(report: dict[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in report.items() if k not in UNSTABLE}
    out["prices"] = {k: v for k, v in report["prices"].items() if k != "file"}
    return out
