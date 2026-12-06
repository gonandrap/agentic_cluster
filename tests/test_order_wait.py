"""An order held at `finishing` by another order says so (status, report, doctor, inboxes,
the client's notice), from one source (`graph._waits`, as `wait_reasons`); the hold itself is
unchanged: when edges are drawn and satisfied is the graph's, as before"""

import io
import json

import graph_rows as g
import pytest

from cluster import db, graph, inbox, orderwait, report, status
from cluster.thin_client import config
from cluster.thin_client import inbox as client_inbox
from cluster.thin_client.client import Client
from cluster.thin_client.judge import AskUser
from cluster.thin_client.notify import DefaultNotifier
from cluster.thin_client.state import StateFile
from cluster.thin_client.transport import GhCli, InProcessTransport

T0 = 10_000.0


def _held(conn, *, pr: int | None = 12) -> str:
    """o-1 (running, its PR to main #12 when `pr`) and o-2 whose task shares f.py with o-1's:
    the graph draws the observed edge t-2 -> t-1; o-2's task integrates and o-2 completes at
    T0, so o-2 is held at `finishing` on o-1. Returns the edge id"""
    g.order(conn, "o-1", created_at=1.0)
    g.order(conn, "o-2", created_at=2.0)
    g.task(conn, "t-1", "o-1", created_at=1.0)
    g.task(conn, "t-2", "o-2", created_at=2.0)
    g.touch(conn, "t-1", "f.py")
    g.touch(conn, "t-2", "f.py")
    graph.tick(conn, now=T0 - 100)
    [e] = conn.execute("SELECT * FROM edges").fetchall()
    assert (e["kind"], e["from_id"], e["to_id"]) == ("observed", "t-2", "t-1")
    g.deliver(conn, "t-2", at=T0 - 50)
    g.move_task(conn, "t-2", "in_queue", "integrated")
    with db.write(conn):
        from cluster import machines

        machines.move_order(conn, "o-2", "running", "finishing", reason="complete", now=T0)
        if pr is not None:
            conn.execute("UPDATE orders SET main_pr = ? WHERE order_id = 'o-1'", (pr,))
            conn.execute("INSERT INTO prs (order_id, number, base, head_sha, state, url,"
                         " created_at, updated_at) VALUES ('o-1', ?, 'main', 'h', 'open',"
                         " 'https://example.invalid/pull/12', 1, 1)", (pr,))
    return str(e["edge_id"])


def _order(conn, oid):
    return conn.execute("SELECT * FROM orders WHERE order_id = ?", (oid,)).fetchone()


def test_status_shows_the_wait_and_each_edge_says_whether_it_blocks(conn):
    eid = _held(conn)
    for out in (status.status(conn), status.status(conn, order_id="o-2")):
        p = out["projects"]["p"]
        clusters = {c["order_id"]: c for c in p["clusters"]}
        w = clusters["o-2"]["waiting"]
        assert w["reason"] == "orders" and w["since"] == T0
        assert w["on"] == [{"order_id": "o-1", "title": "order o-1", "state": "running",
                            "main_pr": 12, "url": "https://example.invalid/pull/12"}]
        [edge] = w["edges"]
        assert (edge["edge_id"], edge["kind"], edge["from"], edge["to"], edge["to_order"],
                edge["paths"]) == (eid, "observed", "t-2", "t-1", "o-1", ["f.py"])
        # one source: the line `wait_reasons` gives, then what clears it
        assert w["detail"].startswith(graph.wait_reasons(conn, "p")["o-2"])
        assert "o-1's PR #12 merges" in w["detail"]
        [shown] = p["edges"]
        assert shown["blocking"] is True and shown["level"] == "order"
    assert "waiting" not in {c["order_id"]: c for c in status.status(conn)["projects"]["p"][
        "clusters"]}["o-1"]


def test_no_wait_while_running_or_once_the_target_merged(conn):
    _held(conn, pr=None)
    w = graph.order_wait(conn, _order(conn, "o-2"), T0 + 60)
    assert w is not None and w["on"][0]["main_pr"] is None
    assert "opens its PR to the default branch" in w["detail"]
    assert graph.order_wait(conn, _order(conn, "o-1"), T0) is None  # running: not held
    g.move_order(conn, "o-1", "running", "finishing", "merged")
    assert graph.order_wait(conn, _order(conn, "o-2"), T0 + 120) is None
    assert status.status(conn)["projects"]["p"]["edges"][0]["blocking"] is False
    assert graph.order_blockers(conn, "o-2") == []


def test_the_queue_records_one_wait_and_its_end(conn):
    """`note` once per wait (the queue's step calls it every tick), `end` with the move out of
    `finishing`; report sums ended waits apart from review time"""
    eid = _held(conn)
    since = orderwait.started_at(conn, "o-2", [T0 - 100], T0 + 5)
    assert since == T0  # entered `finishing` after the edge was drawn
    assert orderwait.note(conn, "o-2", [eid], ["o-1"], since, T0 + 5)
    assert not orderwait.note(conn, "o-2", [eid], ["o-1"], since, T0 + 50)  # no new write
    started = [json.loads(r[0]) for r in conn.execute(
        "SELECT payload FROM events WHERE type = 'order_wait'")]
    assert [e["phase"] for e in started] == ["started"] and started[0]["since"] == T0
    r = report.report(conn, "o-2")
    assert r["waiting"]["since"] == T0 and r["order_waits"] == []
    assert r["waited_on_orders_s"] == r["waiting"]["waited_s"] > 0
    assert "waited on other orders" in report.render(r)
    assert "waiting now" in report.render(r) and eid in report.render(r)

    g.move_order(conn, "o-1", "running", "finishing", "merged")
    assert orderwait.finish(conn, "o-2", T0 + 900, "ready for main")
    assert orderwait.current(conn, "o-2") is None
    [ended] = orderwait.history(conn, "o-2")
    assert ended == {"since": T0, "until": T0 + 900, "waited_s": 900.0, "paused_s": 0.0,
                     "edges": [eid], "on": ["o-1"], "reason": "ready for main"}
    r = report.report(conn, "o-2")
    assert r["waiting"] is None and r["waited_on_orders_s"] == 900.0
    assert r["totals"].get("waited_on_orders_s") is None  # not folded into the review totals


def test_leaving_finishing_ends_the_wait(conn):
    eid = _held(conn)
    orderwait.note(conn, "o-2", [eid], ["o-1"], T0, T0 + 1)
    with db.write(conn):
        from cluster import machines

        machines.move_order(conn, "o-2", "finishing", "running", reason="ci_red", now=T0 + 60)
    [ended] = orderwait.history(conn, "o-2")
    assert ended["waited_s"] == 60.0 and ended["reason"] == "left finishing for running"
    assert orderwait.current(conn, "o-2") is None


def _walk(conn, oid, path, at):
    from cluster import machines

    with db.write(conn):
        for frm, to in zip(path, path[1:], strict=False):
            machines.move_order(conn, oid, frm, to, reason="test", now=at)


def test_paused_time_is_not_waiting_and_a_merge_in_a_pause_ends_the_wait_then(conn):
    """o-2 waits from T0; held in place at T0+100; o-1 merges at T0+300 during the pause; the
    pause lifts at T0+1000. The wait is 100 s (the pause is not waiting, and it ended at the
    merge, not at the first tick after resume); the report counts it before the queue records
    its end, and once it is recorded, the same"""
    from cluster import commands_apply

    eid = _held(conn)
    orderwait.note(conn, "o-2", [eid], ["o-1"], T0, T0 + 1)
    with db.write(conn):
        commands_apply.pause_order(conn, _order(conn, "o-2"), "client_pause", T0 + 100)
    w = graph.order_wait(conn, _order(conn, "o-2"), T0 + 250)
    assert w is not None and (w["waited_s"], w["paused_s"]) == (100.0, 150.0)
    _walk(conn, "o-1", ["running", "finishing", "ready_for_main", "merged"], T0 + 300)
    with db.write(conn):
        commands_apply.resume_order(conn, _order(conn, "o-2"), "resume", T0 + 1000)
    # cleared, not yet recorded: `waiting` is null and the total still holds the wait
    r = report.report(conn, "o-2")
    assert r["waiting"] is None
    [pending] = r["order_waits"]
    assert (pending["until"], pending["waited_s"], pending["paused_s"]) == (T0 + 300, 100.0,
                                                                             200.0)
    assert r["waited_on_orders_s"] == 100.0
    assert orderwait.finish(conn, "o-2", T0 + 1001, "ready for main")
    [ended] = orderwait.history(conn, "o-2")
    assert (ended["until"], ended["waited_s"], ended["paused_s"]) == (T0 + 300, 100.0, 200.0)
    assert report.report(conn, "o-2")["waited_on_orders_s"] == 100.0


def test_waiting_and_the_total_agree_while_a_wait_is_open(conn):
    eid = _held(conn)
    orderwait.note(conn, "o-2", [eid], ["o-1"], T0, T0 + 1)
    r = report.report(conn, "o-2")
    assert r["waiting"] is not None and r["order_waits"] == []
    assert r["waited_on_orders_s"] == r["waiting"]["waited_s"]


def test_long_waits_past_the_threshold_only(conn):
    _held(conn)
    assert graph.long_waits(conn, 15 * 60, now=T0 + 14 * 60) == []
    [w] = graph.long_waits(conn, 15 * 60, now=T0 + 35 * 60)
    assert (w["order_id"], w["project"], w["minutes"]) == ("o-2", "p", 35)
    assert w["detail"].startswith("order o-2 has waited 35 min at finishing on o-1 (running,"
                                  " PR #12)")
    assert "clears when o-1's PR #12 merges" in w["detail"]
    assert graph.long_waits(conn, 60, project="q", now=T0 + 3600) == []
    assert graph.long_waits(conn, 60, order_id="o-1", now=T0 + 3600) == []


def test_cluster_inbox_and_doctor_name_the_blocking_order_and_its_pr(cli, conn, cluster_home):
    _held(conn)  # T0 is long ago: past any threshold
    code, out = cli("inbox", "--project", "p")
    assert code == 0, out
    [w] = out["waiting"]
    assert w["order_id"] == "o-2" and w["on"][0]["main_pr"] == 12
    assert "PR #12" in w["detail"] and "merges" in w["detail"]
    assert cli("inbox", "--project", "q")[1]["waiting"] == []
    assert cli("inbox", "--order", "o-1")[1]["waiting"] == []
    assert cli("inbox", "--order", "o-2")[1]["waiting"][0]["order_id"] == "o-2"
    code, doc = cli("doctor")
    assert code == 0, doc
    assert [x["order_id"] for x in doc["order_waits"]] == ["o-2"]
    assert any("o-2 has waited" in p and "PR #12" in p for p in doc["problems"])


def test_the_threshold_is_the_clients_wait_minutes(conn, cluster_home):
    _held(conn)
    cluster_home.mkdir(parents=True, exist_ok=True)
    (cluster_home / "client.toml").write_text("wait_minutes = 1000000000\n")
    assert inbox.inbox(conn, project="p")["waiting"] == []
    (cluster_home / "client.toml").write_text("wait_minutes = 1\n")
    assert [w["order_id"] for w in inbox.inbox(conn, project="p")["waiting"]] == ["o-2"]
    with pytest.raises(config.ConfigError):
        config.parse({"wait_minutes": 0})


class _Clock:
    def __init__(self, t: float):
        self.t = t

    def __call__(self) -> float:
        return self.t


def test_the_client_notices_a_long_wait_once_and_lists_it(conn, cluster_home):
    _held(conn)
    clock = _Clock(T0 + 10 * 60)
    out = io.StringIO()
    cfg = config.parse({"poll_seconds": 30})
    state = StateFile(cluster_home / "client")
    client = Client(cfg, InProcessTransport(), GhCli(), DefaultNotifier(None, out=out),
                    AskUser(), state, clock=clock, log=io.StringIO())
    client.tick()
    assert not [x for x in out.getvalue().splitlines() if "[waiting" in x]  # 10 min: not yet
    assert client_inbox(state, cfg, project="p")["waiting"] == []
    clock.t = T0 + 20 * 60
    for _ in range(3):
        client.tick()
        clock.t += 60
    lines = [x for x in out.getvalue().splitlines() if "[waiting o-2]" in x]
    assert len(lines) == 1, out.getvalue()  # once per wait, not per tick
    assert "PR #12" in lines[0] and "merges" in lines[0]
    [w] = client_inbox(state, cfg, project="p")["waiting"]
    assert w["order_id"] == "o-2" and w["on"][0]["order_id"] == "o-1"
    assert client_inbox(state, cfg, project="q")["waiting"] == []
    assert client_inbox(state, cfg, order_id="o-1")["waiting"] == []


def test_the_client_words_a_reopen_stall_as_one(cluster_home):
    out = io.StringIO()
    state = StateFile(cluster_home / "client")
    cfg = config.parse({})
    client = Client(cfg, InProcessTransport(), GhCli(), DefaultNotifier(None, out=out),
                    AskUser(), state, clock=_Clock(T0), log=io.StringIO())
    with state.transaction() as data:
        client.handle(data, {"id": 7, "type": "stalled", "order_id": "o-1", "project": "p",
                             "session_id": "s-w", "minutes": 16, "reason": "reopen_idle",
                             "task_id": "t-1", "role": "worker"})
        data["orders"]["o-1"]["state"] = "running"
    client.flush_outbox()
    [line] = out.getvalue().splitlines()
    assert line.startswith("[stalled o-1]") and "reopen of task t-1" in line
    assert "no new commits" in line
    [row] = client_inbox(state, cfg)["stalled"]
    assert row["reason"] == "reopen_idle" and row["task_id"] == "t-1"


# -- end to end on the fakes: the queue's hold, the lead's `complete` -----------------------


@pytest.fixture
def w(conn, cli, fake_claude, fake_gh, tmp_path):
    from supfix import make

    return make(conn, cli, fake_claude, fake_gh, tmp_path)


def test_complete_says_it_will_wait_and_the_queue_records_the_wait(w):
    """The incident: an observed edge to another order's task holds the PR to main. The lead's
    `complete` says so; a repeated one says it is already finishing; the queue records the wait
    once and its end; nothing about the hold itself changes"""
    from cluster import machines

    w.push()
    w.tick()
    lead = w.lead()["session_id"]
    code, t1 = w.as_(lead, "task", "new", "--title", "First", "--brief", "Write a.txt")
    assert code == 0, t1
    t1 = t1["task_id"]
    w.end_turn(lead)
    w.tick()
    w.work(t1, {"a.txt": "a\n"})
    w.until(lambda: w.review_pending() != [] or w.task(t1)["state"] == "integrated")
    w.until(lambda: w.task(t1)["state"] == "integrated")
    # another order of the project, not merged, whose task changed a.txt too
    g.order(w.conn, "o-2", state="held", created_at=0.5)
    g.task(w.conn, "t-x", "o-2", created_at=0.5)
    with db.write(w.conn):
        eid = graph.add_edge(w.conn, kind="observed", from_type="task", from_id=t1,
                             to_type="task", to_id="t-x", paths=["a.txt"])

    code, out = w.as_(lead, "complete", "--summary", "Wrote a.txt.")
    assert code == 0, out
    assert out["state"] == "finishing" and out["waiting"]["on"][0]["order_id"] == "o-2"
    assert "o-2" in out["next"] and "no PR to main yet" in out["next"]
    with db.write(w.conn):
        w.conn.execute("UPDATE orders SET main_pr = 7 WHERE order_id = 'o-2'")
    code, again = w.as_(lead, "complete", "--summary", "Wrote a.txt.", "--feedback-handled",
                        "nothing")
    assert code != 0 and again["error"] == "invalid_state"
    assert again["already"] == "finishing" and "already completed" in again["detail"]
    assert "o-2" in again["detail"] and "PR #7" in again["detail"]
    w.end_turn(lead)

    for _ in range(3):
        w.tick()
    o = w.order()
    assert o["state"] == "finishing" and o["main_pr"] is None  # held as before
    assert w.meta(orderwait.key("o-1"))["edges"] == [eid]
    assert [e["phase"] for e in w.events("order_wait")] == ["started"]
    code, st = w.cli("status", "--order", "o-1")
    assert code == 0, st
    [c] = st["projects"]["p"]["clusters"]
    assert c["waiting"]["on"][0] == {"order_id": "o-2", "title": "order o-2", "state": "held",
                                     "main_pr": 7, "url": None}
    assert c["waiting"]["edges"][0]["paths"] == ["a.txt"]
    assert {e["edge_id"]: e["blocking"] for e in st["projects"]["p"]["edges"]}[eid] is True

    with db.write(w.conn):  # the hold goes as it always did: here the lead's override
        machines.move_edge(w.conn, eid, "active", "dropped", reason="lead_override")
    w.until(lambda: w.order()["state"] == "ready_for_main")
    ended = [e for e in w.events("order_wait") if e["phase"] == "ended"]
    assert len(ended) == 1 and ended[0]["reason"] == "ready for main"
    assert w.meta(orderwait.key("o-1")) is None
    code, rep = w.cli("report", "--order", "o-1")
    assert code == 0, rep
    assert rep["waited_on_orders_s"] == ended[0]["waited_s"] and rep["waiting"] is None
