"""Process bodies for the concurrency tests: each opens its own connection, waits for a shared
start time, races, and returns what happened (never raises, so a crash shows as a value)"""

import time
import traceback
from pathlib import Path
from typing import Any

from cluster import db, machines, orders
from cluster.client_commands import record
from cluster.errors import VerbError


def _at(start: float) -> None:
    time.sleep(max(0.0, start - time.time()))


def _guarded(fn) -> Any:
    try:
        return fn()
    except VerbError as exc:
        return exc.payload()
    except Exception:  # noqa: BLE001 - the test asserts there were none
        return {"crash": traceback.format_exc()}


def release(home: str, i: int, start: float) -> Any:
    conn = db.connect(Path(home) / "cluster.db")
    _at(start)
    return _guarded(lambda: orders.release(conn, "o-1", f"c-{i}"))


def claim(home: str, i: int, start: float) -> Any:
    conn = db.connect(Path(home) / "cluster.db")
    _at(start)

    def go() -> Any:
        with db.write(conn):
            machines.move_question(conn, "q-1", "open", "claimed", owner="s-lead",
                                   sets={"claimed_by": f"s-{i}", "claimed_at": time.time(),
                                         "deadline": time.time() + 300},
                                   fields={"owner": "s-lead"})
        return {"ok": True, "claimed_by": f"s-{i}"}

    return _guarded(go)


def answer_or_escalate(home: str, i: int, start: float) -> Any:
    conn = db.connect(Path(home) / "cluster.db")
    _at(start)

    def go() -> Any:
        with db.write(conn):
            if i % 2:
                machines.move_question(conn, "q-1", "open", "answered", owner="s-lead",
                                       sets={"answer": f"a{i}", "answered_by": "s-lead"},
                                       fields={"by": "s-lead"})
                return {"ok": True, "did": "answer"}
            machines.move_question(conn, "q-1", "open", "open", owner="s-lead",
                                   cause="timeout",
                                   sets={"owner": "client", "level": 3, "deadline": None})
            return {"ok": True, "did": "escalate"}

    return _guarded(go)


def escalate(home: str, i: int, start: float) -> Any:
    """Half the processes are the deadline tick, half an explicit `escalate`"""
    conn = db.connect(Path(home) / "cluster.db")
    _at(start)

    def go() -> Any:
        with db.write(conn):
            machines.move_question(conn, "q-1", "open", "open", owner="s-lead",
                                   cause="timeout" if i % 2 else "explicit",
                                   sets={"owner": "client", "level": 3, "deadline": None})
        return {"ok": True}

    return _guarded(go)


def push_same(home: str, i: int, start: float) -> Any:
    conn = db.connect(Path(home) / "cluster.db")
    args = orders.normalise(order_id="o-same", project="p", repo="a/b", default_branch="main",
                            title="t", brief="b", ci_checks=["ci"])
    _at(start)
    return _guarded(lambda: orders.push(conn, args))


def cancel_same(home: str, i: int, start: float) -> Any:
    conn = db.connect(Path(home) / "cluster.db")
    _at(start)
    return _guarded(lambda: record(conn, "cancel", "c-same", {"order_id": "o-1"}))


def hammer(home: str, i: int, start: float, n: int) -> list[Any]:
    """Push n orders and release each; every outcome returned"""
    conn = db.connect(Path(home) / "cluster.db")
    _at(start)
    out = []
    for k in range(n):
        oid = f"o-{i}-{k}"
        args = orders.normalise(order_id=oid, project=f"p{i % 3}", repo="a/b",
                                default_branch="main", title="t", brief="b", test_cmd="true")
        out.append(_guarded(lambda a=args: orders.push(conn, a)))
        out.append(_guarded(lambda o=oid: orders.release(conn, o, f"r-{o}")))
    return out


def follow(home: str, start: float, until_total: int, budget_s: float) -> Any:
    """Follow the event log by cursor while writers append; the ids seen, in order"""
    from cluster import events

    conn = db.connect(Path(home) / "cluster.db")
    _at(start)
    seen: list[int] = []
    cursor, deadline = 0, time.time() + budget_s
    try:
        while len(seen) < until_total and time.time() < deadline:
            page = events.read_after(conn, cursor, limit=50)
            seen += [e["id"] for e in page["events"]]
            cursor = page["next_after"]
    except Exception:  # noqa: BLE001
        return {"crash": traceback.format_exc()}
    return seen
