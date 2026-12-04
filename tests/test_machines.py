"""Every transition table, exhaustively: each legal move passes, every other pair is refused"""

import itertools
import sqlite3
from collections.abc import Callable

import pytest
import rows

from cluster import db, machines
from cluster.errors import IllegalTransition, StateChanged
from cluster.machines import Machine

#: Design 2.4, transcribed independently of the code so a drift in either shows up
SPEC = {
    "cluster": {
        "held": {"starting", "cancelled"},
        "starting": {"running", "failed", "cancelled"},
        "running": {"paused", "finishing", "cancelled", "failed"},
        "paused": {"running", "cancelled"},
        "finishing": {"ready_for_main", "running", "cancelled", "failed"},
        "ready_for_main": {"merged", "finishing", "running", "cancelled"},
        "merged": set(), "cancelled": set(), "failed": set(),
    },
    "task": {
        "pending": {"running", "failed", "cancelled"},
        "running": {"asking", "in_queue", "failed", "cancelled"},
        "asking": {"running", "failed", "cancelled"},
        "in_queue": {"repair", "integrated", "failed", "cancelled"},
        "repair": {"in_queue", "failed", "cancelled"},
        "integrated": set(), "failed": set(), "cancelled": set(),
    },
    "question": {
        "open": {"claimed", "answered", "open", "withdrawn"},
        "claimed": {"answered", "open", "withdrawn"},
        "answered": set(), "withdrawn": set(),
    },
    "session": {
        "spawning": {"working", "idle", "parked", "ended", "lost"},
        "working": {"idle", "parked", "ended", "lost"},
        "idle": {"working", "ended", "lost"},
        "parked": {"working", "ended", "lost"},
        "ended": set(), "lost": set(),
    },
    "command": {"pending": {"applied", "failed"}, "applied": set(), "failed": set()},
    "edge": {"active": {"dropped"}, "dropped": set()},
}

Insert = Callable[[sqlite3.Connection, str, str], None]
Move = Callable[[sqlite3.Connection, str, str, str], object]


def _event_for(m: Machine, to: str) -> str | None:
    if m is machines.QUESTION:
        return {"claimed": "claimed", "answered": "answered", "open": "escalated",
                "withdrawn": "question_withdrawn"}[to]
    if m is machines.COMMAND:
        return "command_failed" if to == "failed" else None
    return {"cluster": "cluster_state", "task": "task_state", "session": "session",
            "edge": "edge_dropped"}[m.name]


HARNESS: dict[str, tuple[Insert, Move]] = {
    "cluster": (lambda c, k, s: rows.order(c, k, s),
                lambda c, k, f, t: machines.move_order(c, k, f, t, reason="test")),
    "task": (lambda c, k, s: rows.task(c, k, s),
             lambda c, k, f, t: machines.move_task(c, k, f, t, reason="test")),
    "question": (lambda c, k, s: rows.question(c, k, s),
                 lambda c, k, f, t: machines.move_question(c, k, f, t)),
    "session": (lambda c, k, s: rows.session(c, k, s),
                lambda c, k, f, t: machines.move_session(c, k, f, t)),
    "command": (lambda c, k, s: rows.command(c, k, s),
                lambda c, k, f, t: machines.move_command(c, k, f, t, error="x")),
    "edge": (lambda c, k, s: rows.edge(c, k, s),
             lambda c, k, f, t: machines.move_edge(c, k, f, t, reason="target_dead")),
}
CASES = [(m, frm, to) for m in machines.MACHINES
         for frm, to in itertools.product(sorted(m.states), repeat=2)]


def _count(conn: sqlite3.Connection, type_: str | None) -> int:
    if type_ is None:
        return conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    return conn.execute("SELECT COUNT(*) FROM events WHERE type = ?", (type_,)).fetchone()[0]


@pytest.mark.parametrize("m", machines.MACHINES, ids=lambda m: m.name)
def test_machine_matches_spec(m):
    assert {s: set(n) for s, n in m.moves.items()} == SPEC[m.name]


@pytest.mark.parametrize(("m", "frm", "to"), CASES,
                         ids=[f"{m.name}:{f}->{t}" for m, f, t in CASES])
def test_transition(conn, m, frm, to):
    if m.name != "cluster":
        rows.order(conn, "o-1", "running")
    insert, move = HARNESS[m.name]
    key = "x-1"
    insert(conn, key, frm)
    before = _count(conn, None)
    if m.legal(frm, to):
        with db.write(conn):
            row = move(conn, key, frm, to)
        assert row["state"] == to  # type: ignore[index]
        expected = _event_for(m, to)
        assert _count(conn, None) == before + (1 if expected else 0)
        if expected:
            last = conn.execute("SELECT type FROM events ORDER BY id DESC LIMIT 1").fetchone()
            assert last["type"] == expected
    else:
        with pytest.raises(IllegalTransition), db.write(conn):
            move(conn, key, frm, to)
        state = conn.execute(f"SELECT state FROM {m.table} WHERE {m.key} = ?",
                             (key,)).fetchone()[0]
        assert state == frm
        assert _count(conn, None) == before


def test_compare_and_set_reports_current_state(conn):
    rows.order(conn, "o-1", "running")
    with pytest.raises(StateChanged) as err, db.write(conn):
        machines.move_order(conn, "o-1", "held", "starting")
    assert err.value.state == "running"
    assert err.value.payload() == {"ok": False, "error": "state_changed", "state": "running"}
    with pytest.raises(StateChanged) as missing, db.write(conn):
        machines.move_order(conn, "nope", "held", "starting")
    assert missing.value.state is None


def test_guards_are_part_of_the_compare_and_set(conn):
    rows.order(conn, "o-1", "running")
    rows.question(conn, "q-1", "open", owner="s-lead", deadline=100.0)
    with pytest.raises(StateChanged), db.write(conn):
        machines.move_question(conn, "q-1", "open", "claimed",
                               guards=(("owner", "=", "s-other"),))
    with pytest.raises(StateChanged), db.write(conn):  # not past its deadline yet
        machines.move_question(conn, "q-1", "open", "open", guards=(("deadline", "<", 50.0),))
    with db.write(conn):
        machines.move_question(conn, "q-1", "open", "open", guards=(("deadline", "<", 150.0),),
                               sets={"owner": "client", "level": 3, "deadline": None},
                               fields={"from_owner": "s-lead", "to_owner": "client",
                                       "level": 3, "cause": "timeout"})
    row = conn.execute("SELECT owner, state FROM questions").fetchone()
    assert (row["owner"], row["state"]) == ("client", "open")


def test_bad_guard_is_refused(conn):
    rows.order(conn, "o-1", "running")
    with pytest.raises(ValueError), db.write(conn):
        machines.move_order(conn, "o-1", "running", "paused", guards=(("x; DROP", "=", 1),))
    with pytest.raises(ValueError), db.write(conn):
        machines.move_order(conn, "o-1", "running", "paused", guards=(("state", "LIKE", 1),))


def test_transition_outside_a_write_is_refused(conn):
    rows.order(conn, "o-1", "held")
    with pytest.raises(RuntimeError):
        machines.move_order(conn, "o-1", "held", "starting")


def test_state_and_event_roll_back_together(conn):
    rows.order(conn, "o-1", "held")
    with pytest.raises(RuntimeError), db.write(conn):
        machines.move_order(conn, "o-1", "held", "starting")
        raise RuntimeError("after the move")
    assert conn.execute("SELECT state FROM orders").fetchone()[0] == "held"
    assert _count(conn, None) == 0


def test_cluster_state_event_envelope(conn):
    rows.order(conn, "o-1", "held", project="proj", cluster_id="k-12345678")
    with db.write(conn):
        machines.move_order(conn, "o-1", "held", "starting", reason="release", now=42.0)
    e = conn.execute("SELECT * FROM events").fetchone()
    assert (e["type"], e["project"], e["order_id"], e["cluster_id"], e["ts"]) == (
        "cluster_state", "proj", "o-1", "k-12345678", 42.0)
    assert '"from": "held"' in e["payload"] and '"to": "starting"' in e["payload"]
