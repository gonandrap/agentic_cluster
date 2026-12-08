"""The supervisor driving a `--vendor codex` order on the fake `codex` (and the fake `gh`, real
git): the hook self-test covers Codex, the lead starts behind a session host, an event for the
idle lead wakes it by resume at the next tick rather than after `lead_unread_s` (no background
wait, docs/vendors.md 3.5), and mail for it goes by resume"""

import sys
import time
from typing import Any

import pytest
from gitfix import make_remote

from cluster import adapter, db, events, home, host, sessions, supervisor
from cluster.adapter import Runtime
from cluster.supervisor import LEAD_ITEMS, Config, Supervisor

REPO = "acme/app"


@pytest.fixture
def world(conn, cli, fake_codex, fake_gh, tmp_path):
    bin_ = tmp_path / "bin" / "cluster"
    bin_.parent.mkdir()
    bin_.write_text(f"#!/bin/sh\nexec {sys.executable} -m cluster \"$@\"\n")
    bin_.chmod(0o755)
    bare = make_remote(tmp_path / "remote.git", "trunk")
    fake_gh.add_repo(REPO, bare)
    sup = Supervisor(Config(threaded_queue=False, source=lambda _o: str(bare),
                            rt=Runtime(cluster_bin=str(bin_))))
    code, out = cli("push", "--order-id", "o-1", "--project", "p", "--repo", REPO,
                    "--default-branch", "trunk", "--title", "T", "--brief", "Build it.",
                    "--ci-check", "ci", "--vendor", "codex")
    assert code == 0, out
    code, out = cli("release", "o-1", "--command-id", "c-1")
    assert code == 0, out
    return sup, str(bin_)


def _tick_until(conn, sup, cond, rounds=40):
    results = []
    for _ in range(rounds):
        if cond():
            return
        r = sup.tick(conn, time.time())
        assert not r.errors, r.errors
        results.append(r)
        time.sleep(0.2)
    raise AssertionError([r.as_dict() for r in results[-3:]])


def _lead(conn):
    return conn.execute("SELECT * FROM sessions WHERE role = 'lead'").fetchone()


def _idle_lead(conn) -> bool:
    s = _lead(conn)
    return s is not None and s["claude_session_id"] is not None and s["state"] == "idle"


def test_a_codex_order_runs_its_lead_behind_a_host_and_wakes_it_at_once(conn, world,
                                                                        fake_codex):
    sup, cluster_bin = world
    _tick_until(conn, sup, lambda: _idle_lead(conn))
    assert supervisor._SELFTESTS[cluster_bin]  # noqa: SLF001 - passed: sessions started
    selftest = adapter.hook_selftest(cluster_bin)
    assert (selftest["allow"], selftest["push_default"]) == (0, 2)
    codex_test = selftest["vendors"]["codex"]
    assert (codex_test["allow"], codex_test["push_default"]) == (0, 2)
    assert "hook --vendor codex" in codex_test["command"]
    lead = _lead(conn)
    assert lead["vendor"] == "codex" and lead["short_id"] == lead["session_id"]
    calls = fake_codex.calls()
    assert "o-1" in calls[0]["prompt"] and calls[0]["resume"] is None
    d = host.host_dir(home.cluster_home(), _cid(conn), lead["session_id"])
    assert host.read_json(d / "state.json")["vendor_session_id"] == lead["claude_session_id"]
    # an event for the idle lead (one `cluster wait` prints for it): resumed with LEAD_ITEMS
    # at the next ticks, not after 600 s
    seen = len(calls)
    with db.write(conn):
        events.append_for_order(conn, "task_state", "o-1", task_id="t-00000001",
                                reason="worker_lost", pr=None,
                                **dict[str, Any]({"from": "running", "to": "failed"}))
    _tick_until(conn, sup, lambda: len(fake_codex.calls()) > seen, rounds=5)
    wake = fake_codex.calls()[seen]
    assert (wake["resume"], wake["prompt"]) == (lead["claude_session_id"], LEAD_ITEMS)
    # mail for it: by resume once its turn has ended
    _tick_until(conn, sup, lambda: _idle_lead(conn))
    seen = len(fake_codex.calls())
    with db.write(conn):
        conn.execute("INSERT INTO messages (order_id, to_session_id, sender, body, created_at)"
                     " VALUES ('o-1', NULL, 'client', 'prioritise the API', 1)")
    _tick_until(conn, sup, lambda: len(fake_codex.calls()) > seen, rounds=5)
    assert "prioritise the API" in fake_codex.calls()[seen]["prompt"]
    [row] = [r for r in sessions.read_roster(conn) if r.short_id == lead["session_id"]]
    assert row.alive and row.session_id == lead["claude_session_id"]


def _cid(conn) -> str:
    return conn.execute("SELECT cluster_id FROM orders WHERE order_id = 'o-1'").fetchone()[0]
