"""The supervisor and a vendor with no background wait, on the fake `codex`: an idle lead is
woken only for an item that concerns it and that it did not cause, at most every
`lead_wake_floor_s`, and after `lead_wake_tries` wakes that left its cursor still only with the
standard delay (F6); a hosted session whose Stop was lost is ended by reconcile (F14); a
vendor whose hook self-test fails pauses only its own orders (F16, D39 amended)"""

import json
import sys
import time
from typing import Any

import pytest
from gitfix import make_remote

from cluster import adapter, db, events, host, machines, vendors
from cluster import supervisor as sv
from cluster.adapter import Runtime
from cluster.supervisor import LEAD_ITEMS, Config, Supervisor

REPO = "acme/app"


def _bin(tmp_path):
    bin_ = tmp_path / "bin" / "cluster"
    bin_.parent.mkdir()
    bin_.write_text(f"#!/bin/sh\nexec {sys.executable} -m cluster \"$@\"\n")
    bin_.chmod(0o755)
    return str(bin_)


def _push(cli, oid, *extra):
    code, out = cli("push", "--order-id", oid, "--project", "p", "--repo", REPO,
                    "--default-branch", "trunk", "--title", "T", "--brief", "Build it.",
                    "--ci-check", "ci", *extra)
    assert code == 0, out
    code, out = cli("release", oid, "--command-id", f"c-{oid}")
    assert code == 0, out


@pytest.fixture
def bare(tmp_path, fake_gh):
    remote = make_remote(tmp_path / "remote.git", "trunk")
    fake_gh.add_repo(REPO, remote)
    return str(remote)


def _sup(bare, cluster_bin, **cfg):
    return Supervisor(Config(threaded_queue=False, source=lambda _o: bare,
                             rt=Runtime(cluster_bin=cluster_bin), **cfg))


@pytest.fixture
def world(conn, cli, fake_codex, bare, tmp_path):
    cluster_bin = _bin(tmp_path)
    _push(cli, "o-1", "--vendor", "codex")
    return cluster_bin


def _tick(conn, sup, now=None):
    r = sup.tick(conn, time.time() if now is None else now)
    assert not r.errors, r.errors
    return r


def _tick_until(conn, sup, cond, rounds=40):
    for _ in range(rounds):
        if cond():
            return
        _tick(conn, sup)
        time.sleep(0.2)
    raise AssertionError("condition not reached")


def _lead(conn):
    return conn.execute("SELECT * FROM sessions WHERE role = 'lead'").fetchone()


def _idle_lead(conn) -> bool:
    s = _lead(conn)
    return s is not None and s["claude_session_id"] is not None and s["state"] == "idle"


def _settle(conn, sup, ticks):
    """`ticks` ticks, each after the lead's turn (if any) ended"""
    for _ in range(ticks):
        _tick_until(conn, sup, lambda: _idle_lead(conn))
        _tick(conn, sup)
        time.sleep(0.05)
    _tick_until(conn, sup, lambda: _idle_lead(conn))


def _move(frm: str, to: str) -> dict[str, Any]:
    return {"from": frm, "to": to}


def _task_failed(conn):
    with db.write(conn):
        events.append_for_order(conn, "task_state", "o-1", task_id="t-00000009",
                                reason="worker_lost", pr=None,
                                **_move("running", "failed"))


def _wakes(fake_codex, since):
    return [c for c in fake_codex.calls()[since:] if c["prompt"] == LEAD_ITEMS]


# -- F6: the wake rule of a lead with no background wait


def test_an_idle_lead_with_nothing_for_it_is_never_woken(conn, world, bare, fake_codex):
    sup = _sup(bare, world, lead_wake_floor_s=0.0)
    _tick_until(conn, sup, lambda: _idle_lead(conn))
    n0 = len(fake_codex.calls())
    for _ in range(25):  # its own working -> idle `session` events lie past its cursor
        _tick(conn, sup)
        time.sleep(0.05)
    assert fake_codex.calls()[n0:] == []


def test_one_event_wakes_a_reading_lead_exactly_once(conn, world, bare, fake_codex):
    sup = _sup(bare, world, lead_wake_floor_s=0.0)
    _tick_until(conn, sup, lambda: _idle_lead(conn))
    lead = _lead(conn)
    fake_codex.queue(lead["session_id"], tools=[{"tool_name": "Bash", "tool_input": {
        "command": f"{world} wait --timeout 1"}}])
    n0 = len(fake_codex.calls())
    _task_failed(conn)
    _settle(conn, sup, 15)
    assert len(_wakes(fake_codex, n0)) == 1
    assert len(fake_codex.calls()) == n0 + 1
    assert _lead(conn)["events_after"] > lead["events_after"]  # it read: the cursor moved


def test_a_lead_that_never_reads_is_woken_a_bounded_number_of_times(conn, world, bare,
                                                                    fake_codex):
    sup = _sup(bare, world, lead_wake_floor_s=0.0, lead_wake_tries=3, lead_unread_s=600.0)
    _tick_until(conn, sup, lambda: _idle_lead(conn))
    n0 = len(fake_codex.calls())
    _task_failed(conn)
    _settle(conn, sup, 20)
    assert len(_wakes(fake_codex, n0)) == 3
    # the standard delay (design 3.4) still brings it one more
    _tick(conn, sup, now=time.time() + 601)
    _tick_until(conn, sup, lambda: _idle_lead(conn))
    assert len(_wakes(fake_codex, n0)) == 4
    _settle(conn, sup, 5)
    assert len(_wakes(fake_codex, n0)) == 4


def test_wakes_of_one_lead_keep_the_floor_apart(conn, world, bare, fake_codex):
    assert Config().lead_wake_floor_s == 20.0
    sup = _sup(bare, world, lead_wake_floor_s=300.0)  # wall turns here take seconds
    _tick_until(conn, sup, lambda: _idle_lead(conn))
    n0 = len(fake_codex.calls())
    _task_failed(conn)
    _settle(conn, sup, 10)
    assert len(_wakes(fake_codex, n0)) == 1
    _tick(conn, sup, now=time.time() + 301)
    _tick_until(conn, sup, lambda: _idle_lead(conn))
    assert len(_wakes(fake_codex, n0)) == 2


def test_events_the_lead_caused_itself_do_not_wake_it(conn, world, bare, fake_codex):
    sup = _sup(bare, world, lead_wake_floor_s=0.0)
    _tick_until(conn, sup, lambda: _idle_lead(conn))
    sid = _lead(conn)["session_id"]
    n0 = len(fake_codex.calls())
    with db.write(conn):
        events.append_for_order(conn, "task_state", "o-1", task_id="t-00000009",
                                reason="lead_cancel", pr=None,
                                **_move("pending", "cancelled"))
        events.append_for_order(conn, "escalated", "o-1", question_id="q-1", from_owner=sid,
                                to_owner="client", level=2, cause="explicit")
        events.append_for_order(conn, "stalled", "o-1", task_id="t-00000009")
    _settle(conn, sup, 8)
    assert fake_codex.calls()[n0:] == []


# -- F14: a hosted session's lost turn end


def test_reconcile_ends_a_hosted_turn_whose_stop_was_lost(conn, world, bare, fake_codex):
    sup = _sup(bare, world, lead_wake_floor_s=0.0)
    _tick_until(conn, sup, lambda: _idle_lead(conn))
    lead = _lead(conn)
    sid = lead["session_id"]
    with db.write(conn):  # the host went idle; its in-process Stop met a locked store
        machines.move_session(conn, sid, "idle", "working")
        conn.execute("INSERT INTO messages (order_id, to_session_id, sender, body, created_at)"
                     " VALUES ('o-1', NULL, 'client', 'prioritise the API', 1)")
    n0 = len(fake_codex.calls())
    r = _tick(conn, sup)  # seen once: a turn that just started looks the same
    assert sid not in r.stages["reconcile"]
    assert _lead(conn)["state"] == "working"
    r = _tick(conn, sup)  # seen again, the same host turn: its Stop path runs now
    assert r.stages["reconcile"][sid] == {"action": "turn_ended", "reason": "missed_stop"}
    row = _lead(conn)
    # the turn ended; the mail stage of the same tick may already have resumed it with the
    # message (a fast machine: the tick stayed within its time budget)
    assert row["last_turn_at"] > lead["last_turn_at"]
    assert row["state"] == "idle" or sid in r.stages["mail"], (row["state"], r.stages["mail"])
    _tick_until(conn, sup, lambda: len(fake_codex.calls()) > n0, rounds=5)
    assert "prioritise the API" in fake_codex.calls()[n0]["prompt"]


def test_reconcile_leaves_a_hosted_turn_with_a_message_waiting(conn, world, bare, fake_codex,
                                                              monkeypatch):
    sup = _sup(bare, world)
    _tick_until(conn, sup, lambda: _idle_lead(conn))
    sid = _lead(conn)["session_id"]
    with db.write(conn):
        machines.move_session(conn, sid, "idle", "working")
    # a message posted, not yet taken by the host: never a lost turn end
    monkeypatch.setattr(host, "pending", lambda d: [d / "inbox" / "m"])
    for _ in range(3):
        r = _tick(conn, sup)
        assert sid not in r.stages["reconcile"]
    assert _lead(conn)["state"] == "working"


# -- F16: the hook self-test gates per vendor


def _failing_codex_selftest(monkeypatch) -> dict[str, bool]:
    """Codex's self-test fails (its hook lets the push through) while `broken["on"]`"""
    codex = vendors.get("codex")
    real = codex.selftest
    broken = {"on": True}

    def selftest(*args, **kwargs):
        command, cases = real(*args, **kwargs)
        return ("cat >/dev/null; exit 0" if broken["on"] else command), cases

    monkeypatch.setattr(codex, "selftest", selftest)
    return broken


def test_a_vendor_failing_its_selftest_is_named_and_claude_keeps_its_shape(monkeypatch):
    exe = adapter.resolve_cluster_bin(None)
    _failing_codex_selftest(monkeypatch)
    out = adapter.hook_selftest(exe)
    assert (out["allow"], out["push_default"]) == (0, 2)
    assert out["command"].startswith(exe + " hook --home /")
    assert out["failed"]["codex"]["case"] == "push_default"
    assert out["failed"]["codex"]["exit"] == 0 and out["failed"]["codex"]["expected"] == 2


def test_a_failing_vendor_pauses_only_its_own_orders(conn, cli, fake_claude, fake_codex, bare,
                                                     tmp_path, monkeypatch):
    cluster_bin = _bin(tmp_path)
    sv._SELFTESTS.pop(cluster_bin, None)  # noqa: SLF001
    broken = _failing_codex_selftest(monkeypatch)
    _push(cli, "o-1", "--vendor", "codex")
    _push(cli, "o-2")
    sup = _sup(bare, cluster_bin)
    r = _tick(conn, sup)
    assert r.stages["selftest"]["failed"] == {"codex": "push_default"}
    states = dict(conn.execute("SELECT order_id, state FROM orders").fetchall())
    assert states["o-2"] == "running"
    assert conn.execute("SELECT COUNT(*) FROM sessions WHERE order_id = 'o-1'").fetchone()[0] == 0
    [ev] = [json.loads(e["payload"]) for e in conn.execute(
        "SELECT payload FROM events WHERE type = 'guard_unavailable'")]
    assert ev["vendor"] == "codex" and ev["case"] == "push_default"
    held = [json.loads(e["payload"]) for e in conn.execute(
        "SELECT payload FROM events WHERE type = 'cluster_state' AND order_id = 'o-1'")]
    assert held[-1]["reason"] == "guard_unavailable" and held[-1]["vendor"] == "codex"
    _tick(conn, sup)  # still failing: no second event, still nothing started
    assert len(conn.execute("SELECT id FROM events WHERE type = 'guard_unavailable'"
                            ).fetchall()) == 1
    broken["on"] = False  # codex's hook works again: its order's pause is lifted
    r = _tick(conn, sup)
    assert r.stages["selftest"] == {"passed": True, "resumed": ["o-1"]}
    _tick_until(conn, sup, lambda: _idle_lead_of(conn, "o-1"))


def _idle_lead_of(conn, oid) -> bool:
    s = conn.execute("SELECT * FROM sessions WHERE role = 'lead' AND order_id = ?",
                     (oid,)).fetchone()
    return s is not None and s["claude_session_id"] is not None and s["state"] == "idle"
