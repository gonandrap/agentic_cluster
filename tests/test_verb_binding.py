"""Verb calls of different sessions never collide (design 3.7): a call is bound to the session
whose directory it runs in, refusals leave no record behind, and a session's own retries work"""

import random

import pytest
import rows
import verbworld as w

from cluster import db, identity
from cluster.errors import VerbError

CID2 = "k-0000000b"
ORDER2 = "o-2"
LEAD2, WORKER2, WORKER3 = "s-000lead2", "s-0worker2", "s-0worker3"
T3, T4 = "t-00000003", "t-00000004"


@pytest.fixture(autouse=True)
def no_session_env(monkeypatch):
    for name in ("CLUSTER_SESSION", "CLUSTER_ROLE", "CLUSTER_BRANCH"):
        monkeypatch.delenv(name, raising=False)


def place(conn, sid, path):
    path.mkdir(parents=True, exist_ok=True)
    with db.write(conn):
        conn.execute("UPDATE sessions SET cwd = ? WHERE session_id = ?", (str(path), sid))
    return path


@pytest.fixture
def dirs(conn, tmp_path):
    """Two projects' orders, each a lead in its clone and workers in their worktrees"""
    w.world(conn)
    rows.order(conn, ORDER2, state="running", project="q", cluster_id=CID2)
    w.add_task(conn, T3, order_id=ORDER2, cluster_id=CID2)
    w.add_task(conn, T4, order_id=ORDER2, cluster_id=CID2)
    w.add_session(conn, LEAD2, "lead", order_id=ORDER2)
    w.add_session(conn, WORKER2, "worker", order_id=ORDER2, task_id=T3, parent=LEAD2)
    w.add_session(conn, WORKER3, "worker", order_id=ORDER2, task_id=T4, parent=LEAD2)
    base1, base2 = tmp_path / "clusters" / w.CID, tmp_path / "clusters" / CID2
    return {
        w.LEAD: place(conn, w.LEAD, base1 / "clone"),
        w.REVIEWER: place(conn, w.REVIEWER, base1 / "clone"),
        w.WORKER: place(conn, w.WORKER, base1 / "wt" / w.T1),
        w.INTEGRATOR: place(conn, w.INTEGRATOR, base1 / "wt" / w.T2),
        LEAD2: place(conn, LEAD2, base2 / "clone"),
        WORKER2: place(conn, WORKER2, base2 / "wt" / T3),
        WORKER3: place(conn, WORKER3, base2 / "wt" / T4),
    }


def open_records(conn):
    return conn.execute("SELECT COUNT(*) FROM verb_calls WHERE consumed_at IS NULL"
                        ).fetchone()[0]


WAITERS = [w.LEAD, w.WORKER, w.INTEGRATOR, LEAD2, WORKER2, WORKER3]


@pytest.mark.parametrize("seed", range(5))
def test_every_session_firing_the_same_wait_in_one_tick_gets_its_own_record(conn, dirs, seed):
    """Six sessions across two projects run a bare `cluster wait` at the same instant; their
    verbs run in any order, each from its own directory (a subdirectory too)"""
    now = db.now()
    uses = {sid: w.record(conn, sid, "wait", at=now, json_flag=False) for sid in WAITERS}
    order = WAITERS[:]
    random.Random(seed).shuffle(order)
    for sid in order:
        here = dirs[sid] / "src" if sid == WORKER2 else dirs[sid]
        here.mkdir(exist_ok=True)
        caller = identity.authenticate(conn, "wait", [], {}, now=now, cwd=str(here))
        assert (caller.session_id, caller.tool_use_id) == (sid, uses[sid])
    assert open_records(conn) == 0
    assert w.events_of(conn, "guard_refused") == []


def test_interleaved_record_a_record_b_verb_b_verb_a(conn, dirs, cli, monkeypatch):
    w.record(conn, w.LEAD, "learning", "same")
    w.record(conn, LEAD2, "learning", "same")
    monkeypatch.chdir(dirs[LEAD2])
    assert cli("learning", "same")[0] == 0
    monkeypatch.chdir(dirs[w.LEAD])
    assert cli("learning", "same")[0] == 0
    assert [e["session_id"] for e in w.events_of(conn, "learning")] == [LEAD2, w.LEAD]
    assert open_records(conn) == 0


def test_a_sessions_own_quick_retries_all_work(conn, dirs, cli, monkeypatch):
    """The same session ran the same command three times before any verb ran: no collision"""
    for _ in range(3):
        w.record(conn, w.WORKER, "learning", "again")
    for where in (dirs[w.WORKER], "/"):  # in its worktree, and outside every session's
        monkeypatch.chdir(where)
        assert cli("learning", "again")[0] == 0
    monkeypatch.chdir(dirs[w.WORKER])
    assert cli("learning", "again")[0] == 0
    assert len(w.events_of(conn, "learning")) == 3


def test_a_lead_outside_its_clone_still_authenticates(conn, dirs, cli, monkeypatch, tmp_path):
    w.record(conn, w.LEAD, "learning", "from tmp")
    monkeypatch.chdir(tmp_path)
    assert cli("learning", "from tmp")[0] == 0
    assert w.events_of(conn, "learning")[0]["session_id"] == w.LEAD


def test_a_refused_collision_leaves_nothing_and_the_next_call_works(conn, dirs, cli,
                                                                    monkeypatch, tmp_path):
    """Two sessions outside their directories run the same command: one refusal, which
    consumes both candidates; the retry right after authenticates"""
    w.record(conn, w.LEAD, "learning", "x")
    w.record(conn, LEAD2, "learning", "x")
    monkeypatch.chdir(tmp_path)
    assert cli("learning", "x")[1]["error"] == "ambiguous_verb_record"
    assert open_records(conn) == 0
    assert cli("learning", "x")[1]["error"] == "no_verb_record"  # the other's verb: retry
    w.record(conn, LEAD2, "learning", "x")
    assert cli("learning", "x")[0] == 0
    assert w.events_of(conn, "learning")[0]["session_id"] == LEAD2


@pytest.mark.parametrize("args", [("wait", "--timeout", "soon"), ("wait", "--help"),
                                  ("task", "frobnicate")])
def test_bad_args_and_help_consume_their_record(conn, dirs, cli, monkeypatch, capsys, args):
    monkeypatch.chdir(dirs[w.LEAD])
    w.record(conn, w.LEAD, *args, json_flag=False)
    w.record(conn, LEAD2, *args, json_flag=False)  # another session's identical call
    from cluster.cli import main

    try:
        code = main(list(args))
    except SystemExit as exc:  # argparse's help
        code = exc.code
    capsys.readouterr()
    assert code in (0, 1, 2)
    # this session's record is gone; the other session's is untouched
    left = conn.execute("SELECT session_id FROM verb_calls WHERE consumed_at IS NULL"
                        ).fetchall()
    assert [r["session_id"] for r in left] == [LEAD2]


def test_a_running_wait_does_not_block_the_sessions_other_verbs(conn, dirs, cli, monkeypatch):
    """A background `cluster wait` holds no record: the same session's `inbox` and a second
    `wait` authenticate as that session (the second is then refused by the wait itself)"""
    monkeypatch.chdir(dirs[w.LEAD])
    with db.write(conn):
        conn.execute("UPDATE sessions SET waiting_since = ? WHERE session_id = ?",
                     (db.now(), w.LEAD))
    w.record(conn, w.LEAD, "inbox")
    assert cli("inbox")[0] == 0
    w.record(conn, w.LEAD, "wait", "--timeout", "1")
    code, out = cli("wait", "--timeout", "1")
    assert (code, out["error"], out["session_id"]) == (1, "already_waiting", w.LEAD)
    assert open_records(conn) == 0


def test_a_replayed_record_serves_no_other_session(conn, dirs, cli, monkeypatch):
    use = w.record(conn, w.LEAD, "learning", "once")
    monkeypatch.chdir(dirs[w.LEAD])
    assert cli("learning", "once")[0] == 0
    with db.write(conn):  # the same tool call recorded again later: still consumed
        conn.execute("UPDATE verb_calls SET created_at = ? WHERE tool_use_id = ?",
                     (db.now(), use))
    for sid in (w.WORKER, LEAD2):
        monkeypatch.chdir(dirs[sid])
        assert cli("learning", "once")[1]["error"] == "no_verb_record"
    assert len(w.events_of(conn, "learning")) == 1


def test_a_worker_copying_the_leads_command_cannot_act_as_the_lead(conn, dirs, cli,
                                                                   monkeypatch):
    """The lead's `task cancel` is recorded; the worker runs the same text from its worktree
    (the guard records nothing for it: a worker may not call it). It gets no record, the
    lead's record is untouched, and the lead's own verb then works"""
    w.record(conn, w.LEAD, "task", "cancel", w.T2)
    monkeypatch.chdir(dirs[w.WORKER])
    assert cli("task", "cancel", w.T2)[1]["error"] == "no_verb_record"
    assert w.state(conn, "tasks", "task_id", w.T2) == "running"
    assert open_records(conn) == 1
    # with a record of its own for the same text, it is itself: role refused
    w.record(conn, w.WORKER, "task", "cancel", w.T2)
    code, out = cli("task", "cancel", w.T2)
    assert (code, out["error"], out["role"]) == (1, "role_refused", "worker")
    monkeypatch.chdir(dirs[w.LEAD])
    assert cli("task", "cancel", w.T2)[0] == 0
    assert w.state(conn, "tasks", "task_id", w.T2) == "cancelled"


def test_a_lead_and_its_reviewer_share_the_clone_and_stay_apart(conn, dirs):
    now = db.now()
    w.record(conn, w.LEAD, "learning", "same", at=now)
    w.record(conn, w.REVIEWER, "learning", "same", at=now)
    with pytest.raises(VerbError) as exc:
        identity.authenticate(conn, "learning", ["same", "--json"], {}, now=now,
                              cwd=str(dirs[w.LEAD]))
    assert exc.value.error == "ambiguous_verb_record"
    assert open_records(conn) == 0
    # one of them alone in the clone: its own
    w.record(conn, w.REVIEWER, "learning", "same", at=now)
    caller = identity.authenticate(conn, "learning", ["same", "--json"], {}, now=now,
                                   cwd=str(dirs[w.LEAD]))
    assert caller.session_id == w.REVIEWER


def test_an_ended_sessions_directory_owns_nothing(conn, dirs):
    """A replaced lead's clone is the new lead's: the ended one is no owner"""
    from cluster import machines

    with db.write(conn):
        machines.move_session(conn, w.LEAD, "working", "ended")
    assert identity.owners(conn, str(dirs[w.LEAD])) == {w.REVIEWER}
    assert identity.owners(conn, "/") == set()
    assert identity.owners(conn, None) == set()
