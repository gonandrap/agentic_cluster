"""Every transition table, exhaustively: each legal move passes, every other pair is refused"""

import itertools
import json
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
        "finishing": {"ready_for_main", "running", "merged", "cancelled", "failed"},
        "ready_for_main": {"merged", "finishing", "running", "cancelled"},
        "merged": set(), "cancelled": set(), "failed": set(),
    },
    "task": {
        "pending": {"running", "failed", "cancelled"},
        "running": {"asking", "in_queue", "integrated", "failed", "cancelled"},
        "asking": {"running", "repair", "failed", "cancelled"},
        "in_queue": {"repair", "integrated", "failed", "cancelled"},
        "repair": {"in_queue", "asking", "failed", "cancelled"},
        "integrated": {"running"}, "failed": set(), "cancelled": set(),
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
    "pr": {"open": {"merged", "closed"}, "closed": {"open"}, "merged": set()},
    "experiment": {
        "held": {"running", "cancelled"},
        "running": {"judging", "decided", "cancelled"},
        "judging": {"running", "decided", "cancelled"},
        "decided": set(), "cancelled": set(),
    },
    "judgement": {
        "pending": {"running", "failed"},
        "running": {"completed", "failed"},
        "completed": set(), "failed": set(),
    },
}

Insert = Callable[[sqlite3.Connection, str, str, str], None]
Move = Callable[[sqlite3.Connection, str, str, str], object]


def _ask(conn: sqlite3.Connection, key: str, frm: str, to: str) -> object:
    if to == "open":  # escalation: guarded on the owner, which it changes
        return machines.move_question(conn, key, frm, to, owner="client", cause="explicit",
                                      sets={"owner": "s-up", "level": 3})
    return machines.move_question(conn, key, frm, to, owner="client")


def _event_for(m: Machine, to: str) -> str | None:
    if m is machines.QUESTION:
        return {"claimed": "claimed", "answered": "answered", "open": "escalated",
                "withdrawn": "question_withdrawn"}[to]
    if m is machines.COMMAND:
        return "command_failed" if to == "failed" else None
    if m is machines.JUDGEMENT:
        return None
    return {"cluster": "cluster_state", "task": "task_state", "session": "session",
            "edge": "edge_dropped", "pr": "pr_state", "experiment": "experiment_state"}[m.name]


HARNESS: dict[str, tuple[Insert, Move]] = {
    "cluster": (lambda c, k, s, t: rows.order(c, k, s),
                lambda c, k, f, t: machines.move_order(c, k, f, t, reason="test")),
    # a task in `asking` remembers where it came from; leaving goes back exactly there
    "task": (lambda c, k, s, t: rows.task(c, k, s, asked_from=t if s == "asking" else None),
             lambda c, k, f, t: machines.move_task(c, k, f, t, reason="test")),
    "question": (lambda c, k, s, t: rows.question(c, k, s),
                 _ask),
    "session": (lambda c, k, s, t: rows.session(c, k, s),
                lambda c, k, f, t: machines.move_session(c, k, f, t)),
    "command": (lambda c, k, s, t: rows.command(c, k, s),
                lambda c, k, f, t: machines.move_command(c, k, f, t, error="x")),
    "edge": (lambda c, k, s, t: rows.edge(c, k, s),
             lambda c, k, f, t: machines.move_edge(c, k, f, t, reason="target_dead")),
    "pr": (lambda c, k, s, t: rows.pr(c, 7, s),
           lambda c, k, f, t: machines.move_pr(c, "o-1", 7, f, t)),
    "experiment": (lambda c, k, s, t: rows.experiment(c, k, s),
                   lambda c, k, f, t: machines.move_experiment(c, k, f, t, reason="test")),
    "judgement": (lambda c, k, s, t: rows.judgement(c, k, s),
                  lambda c, k, f, t: machines.move_judgement(c, k, f, t)),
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
    insert(conn, key, frm, to)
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
        state = conn.execute(f"SELECT state FROM {m.table}").fetchone()[0]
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
    with pytest.raises(StateChanged), db.write(conn):  # not its owner
        machines.move_question(conn, "q-1", "open", "claimed", owner="s-other")
    with pytest.raises(StateChanged), db.write(conn):  # not past its deadline yet
        machines.move_question(conn, "q-1", "open", "open", owner="s-lead", cause="timeout",
                               sets={"owner": "client", "level": 3}, now=50.0)
    with db.write(conn):
        machines.move_question(conn, "q-1", "open", "open", owner="s-lead", cause="timeout",
                               sets={"owner": "client", "level": 3, "deadline": None},
                               now=150.0)
    row = conn.execute("SELECT owner, state FROM questions").fetchone()
    assert (row["owner"], row["state"]) == ("client", "open")
    e = conn.execute("SELECT payload FROM events WHERE type = 'escalated'").fetchone()[0]
    assert json.loads(e) == {"question_id": "q-1", "from_owner": "s-lead", "to_owner": "client",
                             "level": 3, "cause": "timeout"}


def test_two_escalations_from_the_same_owner_one_wins(conn):
    """The reviewer's reproduction: a deadline tick and an explicit escalate of one question"""
    rows.order(conn, "o-1", "running")
    rows.question(conn, "q-1", "open", owner="s-lead", deadline=100.0, level=2)
    with db.write(conn):
        machines.move_question(conn, "q-1", "open", "open", owner="s-lead", cause="explicit",
                               sets={"owner": "client", "level": 3}, now=200.0)
    with pytest.raises(StateChanged), db.write(conn):
        machines.move_question(conn, "q-1", "open", "open", owner="s-lead", cause="timeout",
                               sets={"owner": "client", "level": 3}, now=200.0)
    assert conn.execute("SELECT COUNT(*) FROM events WHERE type = 'escalated'"
                        ).fetchone()[0] == 1
    assert conn.execute("SELECT level FROM questions").fetchone()[0] == 3


@pytest.mark.parametrize("sets", [{}, {"owner": "s-lead"}])
def test_self_transition_must_change_the_guarded_owner(conn, sets):
    rows.order(conn, "o-1", "running")
    rows.question(conn, "q-1", "open", owner="s-lead")
    with pytest.raises(IllegalTransition), db.write(conn):
        machines.move_question(conn, "q-1", "open", "open", owner="s-lead", cause="explicit",
                               sets=sets)
    with pytest.raises(ValueError), db.write(conn):  # an escalation needs its cause
        machines.move_question(conn, "q-1", "open", "open", owner="s-lead",
                               sets={"owner": "client"})


def test_asking_returns_where_it_came_from(conn):
    rows.order(conn, "o-1", "running")
    rows.task(conn, "t-1", "repair")
    with db.write(conn):
        machines.move_task(conn, "t-1", "repair", "asking")
    assert conn.execute("SELECT asked_from FROM tasks").fetchone()[0] == "repair"
    with pytest.raises(StateChanged), db.write(conn):
        machines.move_task(conn, "t-1", "asking", "running")
    with db.write(conn):
        machines.move_task(conn, "t-1", "asking", "repair")
    assert tuple(conn.execute("SELECT state, asked_from FROM tasks").fetchone()) == (
        "repair", None)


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


def test_experiment_state_event_and_judgement_cas(conn):
    rows.experiment(conn, "exp-12345678", "held", project="proj")
    with db.write(conn):
        row = machines.move_experiment(conn, "exp-12345678", "held", "running",
                                       reason="release", sets={"released_at": 42.0}, now=42.0)
    assert row["state"] == "running" and row["released_at"] == 42.0 and row["updated_at"] == 42.0
    e = conn.execute("SELECT * FROM events WHERE type = 'experiment_state'").fetchone()
    assert (e["project"], e["ts"]) == ("proj", 42.0)
    assert json.loads(e["payload"]) == {
        "exp_id": "exp-12345678", "from": "held", "to": "running", "reason": "release",
    }

    rows.judgement(conn, "j-12345678", "pending", exp_id="exp-12345678")
    with db.write(conn):
        jrow = machines.move_judgement(conn, "j-12345678", "pending", "running",
                                       sets={"session_id": "s-judge"})
    assert jrow["state"] == "running" and jrow["session_id"] == "s-judge"
    with pytest.raises(StateChanged) as err, db.write(conn):
        machines.move_judgement(conn, "j-12345678", "pending", "failed")
    assert err.value.state == "running"
