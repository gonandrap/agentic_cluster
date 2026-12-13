"""The complete per-order cost: cluster sessions' subagents counted (`subagents`), the client
lead's subagents as their own line, coverage and gaps, time context, `report --orders` and its
reconciliation (`ordercost`). Hand-written fixtures only (`costfix`)"""

import json
import os
import random
import time
from pathlib import Path
from typing import Any

import costfix as f
import pytest
import rows

from cluster import db, leadview, ordercost, prices, sessions, subagents
from cluster.cli import main
from cluster.errors import VerbError
from cluster.thin_client import leadcost

OPUS, SONNET = "claude-opus-5-5", "claude-sonnet-5-5"


def _models(*calls: tuple[str, dict[str, int]]) -> dict[str, dict[str, int]]:
    """Counts per model of hand-written calls, as the readers keep them"""
    out: dict[str, dict[str, int]] = {}
    for model, c in calls:
        acc = out.setdefault(model, {"input": 0, "output": 0, "cache_read": 0,
                                     "cache_write": 0, "cache_write_5m": 0,
                                     "cache_write_1h": 0, "cache_write_unsplit": 0,
                                     "api_calls": 0})
        for k, v in c.items():
            acc[k] += v
        acc["api_calls"] += 1
    return out


def _c(inp: int = 10, out: int = 5, read: int = 1000, w5: int = 100) -> dict[str, int]:
    return {"input": inp, "output": out, "cache_read": read, "cache_write": w5,
            "cache_write_5m": w5}


def _usd(*calls: tuple[str, dict[str, int]]) -> float:
    v = prices.estimate(_models(*calls), prices.load())
    assert v is not None
    return v


def _report(cli: Any, oid: str = "o-1") -> dict[str, Any]:
    code, out = cli("report", "--order", oid)
    assert code == 0, out
    return out


def _usage(conn, sid: str) -> dict[str, Any]:
    return json.loads(sessions.session_row(conn, sid)["usage"])


def _drain(conn, counter: subagents.Counter | None = None, **budget: Any) -> list[dict[str, Any]]:
    """Run the subagents stage until nothing is left (each tick's result)"""
    counter = counter or subagents.Counter()
    out = []
    for _ in range(500):
        r = counter.tick(conn, time.time(), **budget)
        out.append(r)
        if not r["left"]:
            return out
    raise AssertionError("the subagents stage never finished")


def _sub(conn, sid: str, oid: str = "o-1") -> dict[str, Any] | None:
    return subagents.session_view(subagents.load(conn, oid), sessions.session_row(conn, sid))


def _calls(view: dict[str, Any] | None, model: str = OPUS) -> int:
    assert view is not None
    return int(view["by_model"].get(model, {}).get("api_calls", 0))


def _turn(conn, sid: str) -> None:
    """The session's turn ended (its count's mark moves)"""
    with db.write(conn):
        conn.execute("UPDATE sessions SET last_turn_at = coalesce(last_turn_at, 0) + 1 WHERE"
                     " session_id = ?", (sid,))


@pytest.fixture
def two_roles(conn, tmp_path):
    """A running order: a lead with one subagent (two calls), a worker with one (one call)"""
    f.order(conn, "o-1", state="running")
    lead = f.transcript(tmp_path, "lead", f.prompt("lead", 1) + f.call("l1", 2))
    f.subagent(lead, "a1", f.prompt("check", 3) + f.call("sa1", 4) + f.call("sa1", 4)
               + f.call("sa2", 5, inp=20))
    work = f.transcript(tmp_path, "work", f.prompt("build", 6) + f.call("w1", 7, model=SONNET))
    f.subagent(work, "b1", f.prompt("look", 8) + f.call("sb1", 9, model=SONNET, out=50))
    f.session(conn, "s-lead", "lead", 1, lead, state="working")
    f.session(conn, "s-w", "worker", 6, work, task="t-1", state="working")
    for sid in ("s-lead", "s-w"):
        assert sessions.record_usage(conn, sid) is not None
    _drain(conn)
    return SimpleWorld(conn, lead, work)


class SimpleWorld:
    def __init__(self, conn, lead: Path, work: Path):
        self.conn, self.lead, self.work = conn, lead, work


# -- 1. a cluster session's subagents -----------------------------------------------------------


def test_subagents_are_counted_under_their_session_role_apart_and_in_the_totals(two_roles, cli):
    r = _report(cli)
    t = r["totals"]
    # the existing fields keep their meaning: the sessions' own transcripts only
    assert t["usage"]["lead"]["api_calls"] == 1 and t["usage"]["worker"]["api_calls"] == 1
    assert t["usage_total"]["api_calls"] == 2
    assert t["subagent_usage"]["lead"]["api_calls"] == 2
    assert t["subagent_usage"]["worker"]["output"] == 50
    assert t["usage_total_with_subagents"]["api_calls"] == 5
    lead_own = _usd((OPUS, _c()))
    lead_sub = _usd((OPUS, _c()), (OPUS, _c(inp=20)))
    work_own, work_sub = _usd((SONNET, _c())), _usd((SONNET, _c(out=50)))
    assert t["estimated_usd"] == {"lead": lead_own, "worker": work_own}
    assert t["estimated_usd_subagents"] == {"lead": lead_sub, "worker": work_sub}
    assert t["estimated_usd_total_with_subagents"] == pytest.approx(
        lead_own + lead_sub + work_own + work_sub)
    lead = next(s for s in r["sessions"] if s["session_id"] == "s-lead")
    assert lead["subagents"]["usage"]["api_calls"] == 2 and lead["subagents"]["files"] == 1
    assert lead["subagents"]["pending"] is False
    c = r["cost"]
    assert c["roles"]["lead"]["subagents"]["usage"]["api_calls"] == 2
    assert c["roles"]["lead"]["own"]["usage"]["api_calls"] == 1
    assert c["roles"]["lead"]["usage"]["api_calls"] == 3
    assert c["usd_by_role"]["lead"] == {"usd": pytest.approx(lead_own + lead_sub),
                                        "subagents": lead_sub, "sessions": 1}
    assert c["usd_by_role"]["workers"]["subagents"] == work_sub
    assert c["usd_by_role"]["integrator"] == {"usd": 0.0, "subagents": 0.0, "sessions": 0}
    assert c["usd_total"] == pytest.approx(lead_own + lead_sub + work_own + work_sub)
    # every call is priced, but the client lead was never measured: dollars may be hidden
    assert c["usd_complete"] is False and "client_not_measured" in c["known_gaps"]
    assert c["tokens_by_class"]["api_calls"] == 5
    assert c["models"][OPUS]["api_calls"] == 3 and c["models"][SONNET]["api_calls"] == 2
    assert c["estimated"] is False  # no client lead part: everything measured
    assert c["coverage"]["calls_read"] == 5 and c["coverage"]["calls_priced"] == 5
    statuses = {(x["kind"], x.get("session_id")): x["status"]
                for x in c["coverage"]["contributors"]}
    assert statuses[("subagents", "s-lead")] == "measured"


def test_reading_again_counts_nothing_twice_and_only_what_was_appended(two_roles):
    conn = two_roles.conn
    before = subagents.load(conn, "o-1")
    r = subagents.Counter().tick(conn, time.time())  # a restart: nothing new anywhere
    assert (r["calls"], r["bytes"]) == (0, 0) and subagents.load(conn, "o-1") == before
    sub = two_roles.lead.with_suffix("") / "subagents" / "agent-a1.jsonl"
    with sub.open("a") as fh:
        fh.write(f.call("sa2", 5, inp=20) + f.call("sa3", 6, inp=1))  # sa2 again: once
    with two_roles.lead.open("a") as fh:
        fh.write(f.prompt("more", 30) + f.call("l2", 31))
    assert sessions.record_usage(conn, "s-lead") is not None
    _drain(conn)
    assert _usage(conn, "s-lead")["api_calls"] == 2  # the session's own count, unchanged
    view = _sub(conn, "s-lead")
    assert view is not None and _calls(view) == 3
    assert view["by_model"][OPUS]["input"] == 10 + 20 + 1


def test_a_subagent_file_reachable_twice_or_copied_by_a_resume_counts_once(conn, tmp_path, cli):
    f.order(conn, "o-1", state="running")
    first = f.transcript(tmp_path, "first", f.prompt("go", 1) + f.call("m1", 2))
    body = f.prompt("check", 3) + f.call("s1", 4) + f.call("s2", 5)
    f.subagent(first, "x1", body)
    f.session(conn, "s-a", "worker", 1, first, task="t-1", state="working")
    sessions.record_usage(conn, "s-a")
    _drain(conn)
    # the same session resumed into a new transcript whose subagents copy the earlier file
    resumed = f.transcript(tmp_path, "resumed", f.prompt("go", 1) + f.call("m1", 2))
    f.subagent(resumed, "x1", body + f.call("s3", 6))
    with db.write(conn):
        conn.execute("UPDATE sessions SET transcript_path = ? WHERE session_id = 's-a'",
                     (str(resumed),))
    sessions.record_usage(conn, "s-a")
    # a second session of the order (a fork) reaching copies again, and a third reaching the
    # very same files as the first (the same transcript path)
    fork = f.transcript(tmp_path, "fork", f.prompt("go", 1))
    f.subagent(fork, "x1", body + f.call("s3", 6))
    f.session(conn, "s-b", "worker", 7, fork, task="t-2", state="working")
    f.session(conn, "s-c", "worker", 8, resumed, task="t-2", state="working")
    _drain(conn)
    r = _report(cli)
    assert r["totals"]["subagent_usage"]["worker"]["api_calls"] == 3  # s1, s2, s3 once each
    b = next(s for s in r["sessions"] if s["session_id"] == "s-b")
    assert b["subagents"]["usage"]["api_calls"] == 0
    c = next(s for s in r["sessions"] if s["session_id"] == "s-c")
    assert c["subagents"]["files"] == 0  # the path is counted under the session that found it
    assert r["cost"]["roles"]["workers"]["subagents"]["usage"]["api_calls"] == 3


def test_a_missing_truncated_or_huge_subagent_file_never_fails_the_count(conn, tmp_path, cli,
                                                                        monkeypatch):
    f.order(conn, "o-1", state="running")
    main_t = f.transcript(tmp_path, "w", f.prompt("go", 1) + f.call("m1", 2))
    gone = main_t.with_suffix("") / "subagents" / "agent-gone.jsonl"
    gone.parent.mkdir(parents=True)
    os.symlink(tmp_path / "nowhere.jsonl", gone)  # listed, never readable
    cut = f.subagent(main_t, "cut", f.prompt("a", 3) + f.call("c1", 4) + f.call("c2", 5))
    # a line longer than a whole tick's budget: skipped, never held, the rest read
    f.subagent(main_t, "huge", f.prompt("a", 3) + json.dumps({"type": "user", "pad": "x" * 5000})
               + "\n" + f.call("h1", 6))
    f.session(conn, "s-w", "worker", 1, main_t, task="t-1", state="working")
    assert sessions.record_usage(conn, "s-w") is not None
    ticks = _drain(conn, tick_bytes=3000)
    assert all(t["bytes"] <= 3000 for t in ticks)
    assert _usage(conn, "s-w")["api_calls"] == 1  # the session's own count went on
    view = _sub(conn, "s-w")
    assert view is not None
    assert (view["missing"], view["skipped_lines"]) == (1, 1)
    assert _calls(view) == 3  # c1, c2, h1
    # truncated (shorter than what was read): read again from its start, c1 not counted again
    cut.write_text(f.prompt("a", 3) + f.call("c1", 4))
    _turn(conn, "s-w")
    _drain(conn, tick_bytes=3000)
    assert _calls(_sub(conn, "s-w")) == 3
    with cut.open("a") as fh:
        fh.write(f.call("c9", 9))
    _turn(conn, "s-w")
    _drain(conn, tick_bytes=3000)
    assert _calls(_sub(conn, "s-w")) == 4
    # a read that raises is kept as an error; the stage goes on with the other orders
    f.order(conn, "o-2", state="running")
    other = f.transcript(tmp_path, "o2", f.prompt("go", 1))
    f.subagent(other, "z", f.call("z1", 2))
    f.session(conn, "s-z", "worker", 1, other, order_id="o-2", task="t-9", state="working")
    real = subagents._chunk

    def boom(path, cur, budget, cap):
        if "agent-cut" in str(path):
            raise RuntimeError("boom")
        return real(path, cur, budget, cap)

    monkeypatch.setattr(subagents, "_chunk", boom)
    _turn(conn, "s-w")
    r = subagents.Counter().tick(conn, time.time())
    assert r["errors"] == 1
    assert _calls(_sub(conn, "s-z", "o-2")) == 1
    view = _sub(conn, "s-w")
    assert view is not None and "boom" in view["error"]
    c = _report(cli)["cost"]
    assert {"subagents_unreadable", "skipped_lines"} <= set(c["known_gaps"])
    [contrib] = [x for x in c["coverage"]["contributors"] if x["kind"] == "subagents"]
    assert contrib["status"] == "partial"
    monkeypatch.setattr(subagents, "_chunk", real)
    _drain(conn)
    view = _sub(conn, "s-w")
    assert view is not None and view["error"] is None  # cleared by the next good read


def test_an_ended_session_is_read_to_its_end_over_ticks_and_pending_is_a_gap(conn, tmp_path,
                                                                             cli):
    f.order(conn, "o-1", state="running")
    main_t = f.transcript(tmp_path, "w", f.prompt("go", 1) + f.call("m1", 2))
    f.subagent(main_t, "big", "".join(f.call(f"b{i}", 3 + i) for i in range(20)))
    f.session(conn, "s-w", "worker", 1, main_t, task="t-1")  # ended: counted for the last time
    sessions.record_usage(conn, "s-w")
    counter = subagents.Counter()
    counter.tick(conn, time.time(), tick_bytes=1500)
    view = _sub(conn, "s-w")
    assert view is not None and 0 < _calls(view) < 20
    assert view["pending"] is True and view["pending_files"] == 1 and view["pending_bytes"] > 0
    c = _report(cli)["cost"]
    assert "subagents_pending" in c["known_gaps"] and c["usd_complete"] is False
    [contrib] = [x for x in c["coverage"]["contributors"] if x["kind"] == "subagents"]
    assert contrib["status"] == "partial" and contrib["pending_bytes"] > 0
    # no turn ends any more: the stage alone keeps it scheduled until nothing is left
    ticks = _drain(conn, counter, tick_bytes=1500)
    assert len(ticks) > 2 and all(t["bytes"] <= 1500 for t in ticks)
    view = _sub(conn, "s-w")
    assert view is not None and _calls(view) == 20 and view["pending"] is False
    assert "subagents_pending" not in _report(cli)["cost"]["known_gaps"]


def test_a_file_past_the_cap_is_a_permanent_gap_never_silent(conn, tmp_path, cli):
    f.order(conn, "o-1", state="merged")
    main_t = f.transcript(tmp_path, "w", f.prompt("go", 1) + f.call("m1", 2))
    big = f.subagent(main_t, "big", "".join(f.call(f"b{i}", 3 + i) for i in range(10)))
    f.session(conn, "s-w", "worker", 1, main_t, task="t-1")
    with db.write(conn):  # the order began counting before it merged
        conn.execute("INSERT INTO meta (key, value) VALUES ('subagents/o-1', ?)",
                     (json.dumps({"v": 0, "sessions": {}, "files": {}}),))
    sessions.record_usage(conn, "s-w")
    _drain(conn, file_cap=1000)
    view = _sub(conn, "s-w")
    offset = subagents.load(conn, "o-1")["files"][str(big)]["offset"]
    assert view is not None and view["capped_files"] == 1
    assert view["capped_bytes"] == big.stat().st_size - offset > big.stat().st_size - 1000
    assert view["pending"] is False and 0 < _calls(view) < 10
    c = _report(cli)["cost"]
    assert "subagents_capped" in c["known_gaps"] and c["usd_complete"] is False
    [contrib] = [x for x in c["coverage"]["contributors"] if x["kind"] == "subagents"]
    assert contrib["status"] == "partial" and contrib["capped_bytes"] > 0
    # merged and nothing left to read: the ids are pruned, the totals and the gap stay
    state = subagents.load(conn, "o-1")
    assert state["done"] is True
    assert not conn.execute("SELECT count(*) FROM meta WHERE key LIKE 'subagents/o-1/seen/%'"
                            ).fetchone()[0]
    assert subagents.Counter().tick(conn, time.time(), file_cap=10**9)["orders"] == 0
    assert _sub(conn, "s-w") == view


def test_an_order_ended_before_subagent_counting_is_never_read(conn, tmp_path, cli):
    f.order(conn, "o-1", state="merged")
    main_t = f.transcript(tmp_path, "w", f.prompt("go", 1) + f.call("m1", 2))
    f.subagent(main_t, "a", f.call("s1", 3))
    f.session(conn, "s-w", "worker", 1, main_t, task="t-1")
    sessions.record_usage(conn, "s-w")
    assert subagents.Counter().tick(conn, time.time())["orders"] == 0  # no backfill
    c = _report(cli)["cost"]
    assert "subagents_not_counted" in c["known_gaps"] and c["usd_complete"] is False


def test_a_restart_with_many_sessions_spreads_over_ticks_within_the_budget(conn, tmp_path):
    """After a restart every session of every live order needs a read: one budget per tick for
    all of them, orders served in turn, live ones first, until nothing is left"""
    for o in range(4):
        oid = f"o-{o}"
        f.order(conn, oid, state="merged" if o == 3 else "running", pushed=float(o))
        if o == 3:  # an order that merged while its subagents were being counted
            with db.write(conn):
                conn.execute("INSERT INTO meta (key, value) VALUES (?, ?)",
                             (f"subagents/{oid}", json.dumps({"v": 0})))
        for k in range(5):
            sid = f"s-{o}-{k}"
            t = f.transcript(tmp_path, sid, f.prompt("go", 1) + f.call(f"{sid}-m", 2))
            f.subagent(t, "a", "".join(f.call(f"{sid}-{i}", 3 + i) for i in range(6)))
            f.session(conn, sid, "worker", float(k), t, order_id=oid, task=f"t-{k}")
            sessions.record_usage(conn, sid)
    counter = subagents.Counter()
    budget = 4000
    served: list[list[str]] = []
    real = counter._order

    def spy(conn_, oid, *a, **kw):
        served[-1].append(oid)
        return real(conn_, oid, *a, **kw)

    counter._order = spy  # type: ignore[method-assign]
    ticks = []
    for _ in range(200):
        served.append([])
        r = counter.tick(conn, time.time(), tick_bytes=budget)
        ticks.append(r)
        if not r["left"]:
            break
    assert len(ticks) > 4 and all(r["bytes"] <= budget for r in ticks)
    assert not ticks[-1]["left"]
    # live orders first, in turn; the merged one from the reserve of every tick, never starved
    firsts = list(dict.fromkeys(oid for s in served for oid in s))
    assert firsts[0] == "o-0" and set(firsts) == {"o-0", "o-1", "o-2", "o-3"}
    assert served[0] == ["o-0", "o-3"]
    assert [s for s in served[1:3]] == [["o-1", "o-3"], ["o-2", "o-3"]]
    for o in range(4):
        for k in range(5):
            assert _calls(_sub(conn, f"s-{o}-{k}", f"o-{o}")) == 6
    assert subagents.load(conn, "o-3")["done"] is True  # merged: pruned once complete


def test_the_supervisor_stage_uses_its_config_budget(conn, tmp_path):
    from types import SimpleNamespace

    from cluster import supervisor as sv

    assert sv.STAGES.index("subagents") == sv.STAGES.index("turns") + 1
    f.order(conn, "o-1", state="running")
    t = f.transcript(tmp_path, "w", f.prompt("go", 1))
    f.subagent(t, "a", "".join(f.call(f"c{i}", 3 + i) for i in range(10)))
    f.session(conn, "s-w", "worker", 1, t, task="t-1")
    me = SimpleNamespace(config=sv.Config(subagent_tick_bytes=2000),
                         subagents=subagents.Counter())
    r = sv.Supervisor.stage_subagents(me, conn, time.time())  # type: ignore[arg-type]
    assert 0 < r["bytes"] <= 2000 and r["left"] == 1


def test_two_counters_never_both_count_a_call(conn, tmp_path, monkeypatch):
    """The ids are checked and the counts written under one compare-and-set on the order's
    state: a counter whose read raced another's write drops its read and reads again"""
    f.order(conn, "o-1", state="running")
    t = f.transcript(tmp_path, "w", f.prompt("go", 1))
    f.subagent(t, "a", f.call("c1", 2) + f.call("c2", 3))
    f.subagent(t, "b", f.call("c2", 3) + f.call("c3", 4))  # a copy of c2
    f.session(conn, "s-w", "worker", 1, t, task="t-1")
    a, b = subagents.Counter(), subagents.Counter()
    real = subagents._chunk
    raced: list[dict[str, Any]] = []
    started: list[bool] = []

    def racing(path, cur, budget, cap):
        if not started:
            started.append(True)
            raced.append(b.tick(conn, time.time()))  # b counts everything meanwhile
        return real(path, cur, budget, cap)

    monkeypatch.setattr(subagents, "_chunk", racing)
    r = a.tick(conn, time.time())
    assert raced[0]["calls"] == 3 and r["lost"] == 1 and r["calls"] == 0
    monkeypatch.setattr(subagents, "_chunk", real)
    _drain(conn, a)
    assert _calls(_sub(conn, "s-w")) == 3


def _begun(conn, oid: str = "o-1") -> None:
    """The order's subagents were being counted before it ended"""
    with db.write(conn):
        conn.execute("INSERT INTO meta (key, value) VALUES (?, ?)",
                     (f"subagents/{oid}", json.dumps({"v": 0})))


def test_a_file_deleted_partway_through_reading_is_a_lost_gap(conn, tmp_path, cli):
    f.order(conn, "o-1", state="running")
    t = f.transcript(tmp_path, "w", f.prompt("go", 1) + f.call("m1", 2))
    f.subagent(t, "big", "".join(f.call(f"b{i}", 3 + i) for i in range(20)))
    f.subagent(t, "done", f.call("d1", 3))
    f.session(conn, "s-w", "worker", 1, t, task="t-1")
    sessions.record_usage(conn, "s-w")
    counter = subagents.Counter()
    counter.tick(conn, time.time(), tick_bytes=1500)
    assert 0 < _calls(_sub(conn, "s-w")) < 21
    d = t.with_suffix("") / "subagents"
    for p in d.iterdir():
        p.unlink()
    d.rmdir()
    _drain(conn, counter)
    view = _sub(conn, "s-w")
    assert view is not None and view["lost_files"] == 1 and view["lost_bytes"] > 0
    assert view["pending"] is False  # nothing left to read: the rest is gone, and named
    c = _report(cli)["cost"]
    assert "subagents_lost" in c["known_gaps"] and c["usd_complete"] is False
    [contrib] = [x for x in c["coverage"]["contributors"] if x["kind"] == "subagents"]
    assert contrib["status"] == "partial" and contrib["lost_files"] == 1


def _bigs(prefix: str, n: int) -> str:
    return "".join(f.call(f"{prefix}{i}", 3 + i) for i in range(n))


def _gone(p: Path, counter: subagents.Counter, conn) -> None:
    p.unlink()
    counter.tick(conn, time.time(), tick_bytes=1500)  # seen gone


@pytest.mark.parametrize("change", ["deleted", "truncated", "replaced_shorter",
                                    "replaced_longer", "back_whole", "back_shorter"])
def test_bytes_never_read_are_recorded_lost_at_every_reset_and_never_cleared(
        conn, tmp_path, cli, change):
    """One rule for every way a file stops being readable where it was read: the bytes known at
    its last sight and never read are recorded lost, and recorded loss never decreases; a file
    that comes back is read again, nothing counted twice"""
    f.order(conn, "o-1", state="running")
    t = f.transcript(tmp_path, "w", f.prompt("go", 1) + f.call("m1", 2))
    big = f.subagent(t, "big", _bigs("b", 20))
    f.session(conn, "s-w", "worker", 1, t, task="t-1")
    sessions.record_usage(conn, "s-w")
    counter = subagents.Counter()
    counter.tick(conn, time.time(), tick_bytes=1500)
    first = _calls(_sub(conn, "s-w"))
    offset = subagents.load(conn, "o-1")["files"][str(big)]["offset"]
    unread = big.stat().st_size - offset
    assert 0 < first < 20 and unread > 0
    expect = first
    if change == "deleted":
        big.unlink()
    elif change == "truncated":  # the same file, shorter than what was read
        with big.open("r+b") as fh:
            fh.truncate(offset // 2)
    elif change == "replaced_shorter":
        big.unlink()
        big.write_text(_bigs("b", 1))
    elif change == "replaced_longer":
        big.unlink()
        big.write_text(_bigs("r", 30))
        expect = first + 30
    elif change == "back_whole":  # gone, then back with every call: read again, once each
        _gone(big, counter, conn)
        big.write_text(_bigs("b", 20))
        expect = 20
    else:  # gone, then back shorter under the same name
        _gone(big, counter, conn)
        big.write_text(_bigs("b", 2))
    if change.startswith("back"):
        _turn(conn, "s-w")  # the session's next count reads its files again
    _drain(conn, counter)
    view = _sub(conn, "s-w")
    assert view is not None and _calls(view) == expect
    assert view["lost_files"] == 1 and view["lost_bytes"] == unread
    assert view["pending"] is False
    c = _report(cli)["cost"]
    assert "subagents_lost" in c["known_gaps"] and c["usd_complete"] is False
    [contrib] = [x for x in c["coverage"]["contributors"] if x["kind"] == "subagents"]
    assert contrib["status"] == "partial" and contrib["lost_bytes"] == unread
    # nothing later clears it: another turn, another read, the file there or not
    _turn(conn, "s-w")
    _drain(conn, counter)
    again = _sub(conn, "s-w")
    assert again is not None and (again["lost_files"], again["lost_bytes"]) == (1, unread)


def test_a_file_gone_after_it_was_read_to_its_end_lost_nothing(conn, tmp_path, cli):
    f.order(conn, "o-1", state="running")
    t = f.transcript(tmp_path, "w", f.prompt("go", 1) + f.call("m1", 2))
    sub = f.subagent(t, "a", f.call("s1", 3) + f.call("s2", 4))
    f.session(conn, "s-w", "worker", 1, t, task="t-1")
    sessions.record_usage(conn, "s-w")
    _drain(conn)
    sub.unlink()
    _turn(conn, "s-w")
    _drain(conn)
    view = _sub(conn, "s-w")
    assert view is not None and view["lost_files"] == 0 and _calls(view) == 2
    assert not {"subagents_lost", "subagents_unreadable"} & set(_report(cli)["cost"]["known_gaps"])


@pytest.mark.parametrize("seed", range(12))
def test_no_call_vanishes_unrecorded_whatever_happens_to_a_file(conn, tmp_path, seed):
    """The reader's invariant as a property: over any sequence of grow / shrink / delete /
    replace / return steps on one file, read at arbitrary points with a small budget, the
    calls counted plus the calls in recorded-lost bytes cover every call ever written, and
    recorded loss never decreases"""
    rng = random.Random(seed)
    width = len(f.call("c00000", 3))  # every call line the same size
    f.order(conn, "o-1", state="running")
    t = f.transcript(tmp_path, "w", f.prompt("go", 1))
    path = f.subagent(t, "x", "")
    f.session(conn, "s-w", "worker", 1, t, task="t-1")
    sessions.record_usage(conn, "s-w")
    counter = subagents.Counter()
    ids: list[str] = []  # what the file held when it was last deleted
    held: list[str] | None = ids  # what it holds now (None: gone)
    written: set[str] = set()
    fresh = iter(f"c{n:05d}" for n in range(100_000))

    def put(new: list[str]) -> None:
        nonlocal held
        held = new
        written.update(new)
        path.write_text("".join(f.call(i, 3) for i in new))

    lost = 0
    for _ in range(14):
        step = rng.choice(["grow", "grow", "shrink", "delete", "replace", "return"])
        if step == "grow" and held is not None:
            add = [next(fresh) for _ in range(rng.randint(1, 8))]
            with path.open("a") as fh:
                fh.write("".join(f.call(i, 3) for i in add))
            held = held + add
            written.update(add)
        elif step == "shrink" and held:
            keep = rng.randint(0, len(held) - 1)
            with path.open("r+b") as fh:
                fh.truncate(keep * width)
            held = held[:keep]
        elif step == "delete" and held is not None:
            path.unlink()
            ids, held = held, None
        elif step == "replace":
            if held is not None:
                path.unlink()
            put([next(fresh) for _ in range(rng.randint(0, 12))])
        elif step == "return" and held is None:  # back under its name, some of it or more
            put(ids[:rng.randint(0, len(ids))] + [next(fresh) for _ in range(rng.randint(0, 3))])
        _turn(conn, "s-w")
        for _ in range(rng.randint(1, 3)):  # each step seen (a call never seen is unknowable)
            counter.tick(conn, time.time(), tick_bytes=1500)
            now = int(_sub(conn, "s-w")["lost_bytes"])  # type: ignore[index]
            assert now >= lost, (seed, step)
            lost = now
    _turn(conn, "s-w")
    _drain(conn, counter)
    view = _sub(conn, "s-w")
    assert view is not None and int(view["lost_bytes"]) >= lost
    assert _calls(view) + view["lost_bytes"] / width >= len(written), (seed, view)


def test_a_failed_order_is_pruned_and_never_looked_at_again(conn, tmp_path):
    f.order(conn, "o-1", state="failed")
    t = f.transcript(tmp_path, "w", f.prompt("go", 1))
    f.subagent(t, "a", f.call("s1", 3))
    f.session(conn, "s-w", "worker", 1, t, task="t-1")
    _begun(conn)
    _drain(conn)
    assert subagents.load(conn, "o-1")["done"] is True
    assert _calls(_sub(conn, "s-w")) == 1
    statements: list[str] = []
    conn.set_trace_callback(statements.append)
    try:
        r = subagents.Counter().tick(conn, time.time())
    finally:
        conn.set_trace_callback(None)
    assert r["orders"] == 0
    assert not [s for s in statements if "FROM sessions" in s]


def test_the_id_rows_are_found_by_a_key_range_never_a_scan(conn):
    for sql, args in ((subagents.SEEN_SQL, ("a", "b")), (subagents.PRUNE_SQL, ("a", "b"))):
        plan = " ".join(str(r[-1]) for r in conn.execute(f"EXPLAIN QUERY PLAN {sql}", args))
        assert "SEARCH meta" in plan and "key>" in plan and "SCAN" not in plan, plan
    assert subagents._seen_range("o-1") == ("subagents/o-1/seen/", "subagents/o-1/seen0")


def test_a_directory_is_listed_again_only_when_it_changed(conn, tmp_path, monkeypatch):
    f.order(conn, "o-1", state="running")
    t = f.transcript(tmp_path, "w", f.prompt("go", 1))
    f.subagent(t, "a", f.call("s1", 3))
    f.session(conn, "s-w", "worker", 1, t, task="t-1")
    listed: list[str] = []
    real = os.scandir

    def counting(path):
        listed.append(str(path))
        return real(path)

    monkeypatch.setattr(subagents.os, "scandir", counting)
    counter = subagents.Counter()
    _drain(conn, counter)
    _turn(conn, "s-w")
    _drain(conn, counter)
    assert len(listed) == 1  # unchanged: the cached listing
    os.utime(t.with_suffix("") / "subagents", ns=(1, 1))  # a change (as a new file makes)
    f.subagent(t, "b", f.call("s2", 4))
    _turn(conn, "s-w")
    _drain(conn, counter)
    assert len(listed) == 2 and _calls(_sub(conn, "s-w")) == 2


def test_ended_orders_get_a_share_of_every_tick_behind_live_ones(conn, tmp_path):
    f.order(conn, "o-live", state="running")
    live = f.transcript(tmp_path, "live", f.prompt("go", 1))
    f.subagent(live, "a", "".join(f.call(f"l{i}", 3 + i) for i in range(200)))
    f.session(conn, "s-l", "worker", 1, live, order_id="o-live", task="t-1")
    f.order(conn, "o-end", state="merged", pushed=5.0)
    _begun(conn, "o-end")
    ended = f.transcript(tmp_path, "end", f.prompt("go", 1))
    f.subagent(ended, "a", f.call("e1", 3) + f.call("e2", 4))
    f.session(conn, "s-e", "worker", 1, ended, order_id="o-end", task="t-2")
    r = subagents.Counter().tick(conn, time.time(), tick_bytes=4000)
    assert r["bytes"] <= 4000
    assert _calls(_sub(conn, "s-e", "o-end")) >= 1  # served in the first tick, from the reserve
    assert 0 < _calls(_sub(conn, "s-l", "o-live")) < 200


# -- 2. pricing gaps --------------------------------------------------------------------------


def test_an_unpriced_model_gives_the_priced_part_and_a_gap_never_a_silent_partial(conn,
                                                                                  tmp_path, cli):
    f.order(conn, "o-1", state="merged")
    ok = f.transcript(tmp_path, "ok", f.prompt("go", 1) + f.call("m1", 2))
    odd = f.transcript(tmp_path, "odd", f.prompt("go", 1) + f.call("m2", 2,
                                                                     model="claude-unknown-9"))
    f.session(conn, "s-ok", "worker", 1, ok, task="t-1")
    f.session(conn, "s-odd", "reviewer", 1, odd, task="t-1")
    for sid in ("s-ok", "s-odd"):
        sessions.record_usage(conn, sid)
    c = _report(cli)["cost"]
    assert c["usd_total"] == _usd((OPUS, _c()))
    assert c["usd_complete"] is False and "model_unpriced" in c["known_gaps"]
    assert c["usd_by_role"]["reviewers"]["usd"] is None
    assert (c["coverage"]["calls_read"], c["coverage"]["calls_priced"]) == (2, 1)
    assert c["coverage"]["calls_priced_ratio"] == 0.5
    assert c["models"]["claude-unknown-9"]["estimated_usd"] is None


def test_nothing_priced_is_null_never_zero(conn, tmp_path, cli):
    f.order(conn, "o-1", state="merged")
    odd = f.transcript(tmp_path, "odd", f.prompt("go", 1) + f.call("m2", 2,
                                                                     model="claude-unknown-9"))
    f.session(conn, "s-odd", "worker", 1, odd, task="t-1")
    sessions.record_usage(conn, "s-odd")
    c = _report(cli)["cost"]
    assert c["usd_total"] is None and c["usd_complete"] is False
    rows.order(conn, "o-2", state="held")
    c2 = _report(cli, "o-2")["cost"]
    assert c2["usd_total"] is None and "no_usage_measured" in c2["known_gaps"]


def test_a_pre_feature_session_keeps_its_tokens_and_names_the_gap(conn, tmp_path, cli):
    f.order(conn, "o-1", state="merged")
    f.session(conn, "s-old", "worker", 1, None, task="t-1")
    with db.write(conn):  # counted before `by_model` and subagent counting existed
        conn.execute("UPDATE sessions SET usage = ? WHERE session_id = 's-old'",
                     (json.dumps({"input": 7, "output": 3, "cache_read": 0,
                                  "cache_write": 0, "api_calls": 2}),))
    c = _report(cli)["cost"]
    assert {"pre_feature_session", "subagents_not_counted"} <= set(c["known_gaps"])
    assert c["tokens_by_class"]["input"] == 7 and c["tokens_by_class"]["api_calls"] == 2
    assert c["usd_total"] is None and c["coverage"]["calls_read"] == 2
    [s] = [x for x in c["coverage"]["contributors"] if x["kind"] == "session"]
    assert s["status"] == "partial"


# -- 3. the client lead -----------------------------------------------------------------------


def _client_state(home: Path, lead_usage: dict[str, Any]) -> None:
    d = home / "client"
    d.mkdir(parents=True, exist_ok=True)
    (d / "state.json").write_text(json.dumps({"lead_usage": lead_usage}))


def _bucket(*calls: tuple[str, dict[str, int]], units: int = leadcost.API_UNIT
            ) -> dict[str, Any]:
    out = _models(*calls)
    for c in out.values():
        c["api_units"] = c.pop("api_calls") * units
    return out


def test_client_lead_not_measured_or_not_sighted(conn, tmp_path, cli, cluster_home):
    f.golden(conn, tmp_path)
    c = _report(cli)["cost"]
    assert "client_not_measured" in c["known_gaps"]
    assert c["usd_by_role"]["client_lead"]["usd"] is None
    _client_state(cluster_home, {"read_at": f.T0, "orders": {}, "transcripts": {}})
    c = _report(cli)["cost"]
    assert "lead_not_sighted" in c["known_gaps"] and "client_not_measured" not in c["known_gaps"]
    [lead] = [x for x in c["coverage"]["contributors"] if x["kind"] == "client_lead"]
    assert lead["status"] == "missing" and lead["estimated"] is True


def test_mixed_measured_and_estimated_parts_with_the_lead_subagents_apart(conn, tmp_path, cli,
                                                                         cluster_home, capsys):
    f.golden(conn, tmp_path)
    att = _bucket((OPUS, _c(inp=1000)), (OPUS, _c(inp=50)))
    sub = _bucket((OPUS, _c(inp=50)))
    _client_state(cluster_home, {
        "read_at": f.T0, "transcripts": {},
        "orders": {"o-1": {"project": "p", "by_model": att, "subagent_by_model": sub,
                           "sessions": ["lead-1"]}},
        "unattributed": {"p": {"by_model": _bucket((OPUS, _c(inp=9))),
                               "subagent_by_model": _bucket((OPUS, _c(inp=9)))}}})
    r = _report(cli)
    c = r["cost"]
    assert c["estimated"] is True
    # lead turns naming no order are a project figure, never a gap on the order
    assert "lead_turns_unattributed_in_project" not in c["known_gaps"]
    assert r["client_lead_project"]["unattributed"]["api_calls"] == 1
    assert r["client_lead_project"]["scope"] == "all_time"
    lead_usd = _usd((OPUS, _c(inp=1000)), (OPUS, _c(inp=50)))
    assert c["usd_by_role"]["client_lead"]["usd"] == lead_usd
    assert c["usd_by_role"]["client_lead"]["subagents"] == _usd((OPUS, _c(inp=50)))
    assert c["usd_total"] == pytest.approx(0.0261 + lead_usd)
    assert r["client_lead"]["subagents"]["usage"]["api_calls"] == 1
    assert r["client_lead"]["subagents"]["estimated_usd"] == _usd((OPUS, _c(inp=50)))
    proj = r["client_lead_project"]["subagents"]
    assert proj["unattributed"]["api_calls"] == 1 and proj["attributed"]["api_calls"] == 1
    statuses = {x["kind"]: x["status"] for x in c["coverage"]["contributors"]}
    assert statuses["client_lead"] == "measured" and statuses["session"] in (
        "measured", "missing")
    capsys.readouterr()
    assert main(["report", "--order", "o-1"]) == 0
    text = capsys.readouterr().out
    assert "Cost (list prices as of 2026-11-03" in text and "client_lead" in text


# -- 4. time context and the cluster lead while waiting ---------------------------------------


def test_time_fields_and_the_lead_waiting_versus_working_split(conn, tmp_path, cli):
    f.order(conn, "o-1", state="merged", main_pr=20)
    for t, a, b, reason in ((10, "held", "starting", "release"),
                            (12, "starting", "running", "started"),
                            (100, "running", "paused", "usage_limit"),
                            (160, "paused", "running", "usage_limit_reset"),
                            (200, "running", "paused", "client_pause"),
                            (230, "paused", "running", "resume"),
                            (300, "running", "finishing", "complete"),
                            (400, "finishing", "ready_for_main", "ci_green"),
                            (600, "ready_for_main", "merged", "merged")):
        f.ev(conn, "cluster_state", t, **{"from": a, "to": b, "reason": reason})
    lead = f.transcript(tmp_path, "lead", f.prompt("lead", 20) + f.call("l1", 20)
                        + f.call("l2", 21))
    f.subagent(lead, "p1", f.prompt("x", 120) + f.call("p1", 120) + f.call("p2", 130))
    f.session(conn, "s-lead", "lead", 15, lead)
    sessions.record_usage(conn, "s-lead")
    with lead.open("a") as fh:
        fh.write(f.prompt("ready", 405) + f.call("l3", 405) + f.call("l4", 410))
    sessions.record_usage(conn, "s-lead")
    with db.write(conn):  # counted while the order ran
        conn.execute("INSERT INTO meta (key, value) VALUES ('subagents/o-1', ?)",
                     (json.dumps({"v": 0}),))
    _drain(conn)
    c = _report(cli)["cost"]
    assert (c["pushed_at"], c["released_at"], c["merged_at"], c["ended_at"]) == (
        f.T0, f.T0 + 10, f.T0 + 600, f.T0 + 600)
    assert c["first_session_at"] == f.T0 + 15
    assert (c["wall_s"], c["held_before_release_s"], c["paused_usage_limit_s"],
            c["paused_other_s"], c["ready_for_main_s"], c["waiting_on_orders_s"],
            c["working_s"]) == (600, 10, 60, 30, 200, 0, 300)
    ls = c["lead_spend"]
    assert ls["estimated"] is True
    assert ls["waiting"]["api_calls"] == 4  # l3, l4 at ready_for_main; p1, p2 while paused
    assert ls["working"]["api_calls"] == 2
    assert ls["unplaced"]["api_calls"] == 0
    assert ls["waiting"]["usd"] + ls["working"]["usd"] == pytest.approx(
        c["usd_by_role"]["lead"]["usd"])


def test_overlapping_idle_spans_are_subtracted_once_from_working(conn, cli):
    """A pause before the release, and a wait on another order while paused: working time is
    the wall time outside their union, never less"""
    f.order(conn, "o-1", state="merged")  # pushed at 0, released at 10
    for t, a, b, reason, held in ((2, "held", "held", "client_pause", True),
                                  (8, "held", "held", "resume", False),
                                  (10, "held", "starting", "release", None),
                                  (12, "starting", "running", "started", None),
                                  (100, "running", "paused", "client_pause", None),
                                  (150, "paused", "running", "resume", None),
                                  (300, "running", "merged", "merged", None)):
        extra = {} if held is None else {"held": held}
        f.ev(conn, "cluster_state", t, **{"from": a, "to": b, "reason": reason, **extra})
    c = _report(cli)["cost"]
    assert (c["wall_s"], c["held_before_release_s"], c["paused_other_s"]) == (300, 10, 56)
    # idle: [0, 10) and [100, 150): the pause at 2..8 is inside the hold, counted once
    assert c["working_s"] == 300 - 10 - 50


def test_usd_complete_only_when_no_gap_can_hide_dollars(conn, tmp_path, cli, cluster_home,
                                                        capsys):
    f.order(conn, "o-1", state="merged")
    t = f.transcript(tmp_path, "w", f.prompt("go", 1) + f.call("m1", 2))
    f.subagent(t, "a", f.call("s1", 3))
    f.session(conn, "s-w", "worker", 1, t, task="t-1")
    with db.write(conn):
        conn.execute("INSERT INTO meta (key, value) VALUES ('subagents/o-1', ?)",
                     (json.dumps({"v": 0}),))
    sessions.record_usage(conn, "s-w")
    _drain(conn)
    c = _report(cli)["cost"]
    assert c["known_gaps"] == ["client_not_measured"] and c["usd_complete"] is False
    capsys.readouterr()
    assert main(["report", "--orders", "--since", f.iso(0)]) == 0
    [row] = [ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("o-1 ")]
    assert "*" in row  # marked incomplete
    _client_state(cluster_home, {
        "read_at": f.T0, "transcripts": {},
        "orders": {"o-1": {"project": "p", "by_model": _bucket((OPUS, _c())),
                           "sessions": ["lead-1"]}}})
    c = _report(cli)["cost"]
    assert c["known_gaps"] == [] and c["usd_complete"] is True


def _measured_order(conn, tmp_path, oid: str = "o-1", *, state: str = "merged",
                    count_subagents: bool = True) -> None:
    """An order whose one worker session and its subagents are counted and priced"""
    f.order(conn, oid, state=state)
    t = f.transcript(tmp_path, f"w-{oid}", f.prompt("go", 1) + f.call(f"{oid}-m1", 2))
    f.subagent(t, "a", f.call(f"{oid}-s1", 3))
    f.session(conn, f"s-{oid}", "worker", 1, t, order_id=oid, task="t-1")
    if count_subagents:
        with db.write(conn):
            conn.execute("INSERT INTO meta (key, value) VALUES (?, ?)",
                         (f"subagents/{oid}", json.dumps({"v": 0})))
    sessions.record_usage(conn, f"s-{oid}")
    _drain(conn)


#: The project lead's turns naming no order: 2 calls, all time
UNATTRIBUTED = {"p": {"by_model": _bucket((OPUS, _c(inp=7)), (OPUS, _c(inp=9)))}}


def test_lead_turns_naming_no_order_are_a_project_figure_not_an_order_gap(
        conn, tmp_path, cli, cluster_home, capsys):
    """Full coverage in a project whose lead also talks about no order: the order is complete
    and carries no gap for it; the project block reports that usage once, with its period"""
    _measured_order(conn, tmp_path)
    _client_state(cluster_home, {
        "read_at": f.T0, "transcripts": {},
        "orders": {"o-1": {"project": "p", "by_model": _bucket((OPUS, _c())),
                           "sessions": ["lead-1"]}},
        "unattributed": UNATTRIBUTED})
    c = _report(cli)["cost"]
    assert c["known_gaps"] == [] and c["usd_complete"] is True
    assert c["coverage"]["calls_priced_ratio"] == 1
    assert c["estimated"] is True  # the client lead's share is still apportioned
    [lead] = [x for x in c["coverage"]["contributors"] if x["kind"] == "client_lead"]
    assert lead["status"] == "measured" and lead["estimated"] is True
    code, out = cli("report", "--orders", "--since", f.iso(0))
    assert code == 0, out
    [o] = out["orders"]
    assert o["usd_complete"] is True and o["known_gaps"] == []
    pt = out["reconciliation"]["projects"]["projects"]["p"]
    un = pt["lead_not_tied_to_an_order"]
    assert un["period"] == "all_time" and un["read_at"] == f.T0
    assert un["usage"]["api_calls"] == 2 and un["usage"]["input"] == 16
    assert {"input", "cache_read", "cache_write", "output", "api_calls"} <= set(un["usage"])
    assert un["usd"] == pytest.approx(_usd((OPUS, _c(inp=7)), (OPUS, _c(inp=9))))
    assert un["estimated_usd"] == un["usd"]
    capsys.readouterr()
    assert main(["report", "--orders", "--since", f.iso(0)]) == 0
    text = capsys.readouterr().out
    [row] = [ln for ln in text.splitlines() if ln.startswith("o-1 ")]
    assert "*" not in row
    [line] = [ln for ln in text.splitlines() if "lead usage not tied to an order" in ln]
    assert line.lstrip().startswith("p:") and "2 calls" in line and "all time" in line


def test_a_real_gap_still_makes_the_order_incomplete(conn, tmp_path, cli, cluster_home):
    _measured_order(conn, tmp_path, count_subagents=False)  # its subagents were never read
    _client_state(cluster_home, {
        "read_at": f.T0, "transcripts": {},
        "orders": {"o-1": {"project": "p", "by_model": _bucket((OPUS, _c())),
                           "sessions": ["lead-1"]}},
        "unattributed": UNATTRIBUTED})
    c = _report(cli)["cost"]
    assert c["known_gaps"] == ["subagents_not_counted"] and c["usd_complete"] is False


def test_an_order_whose_lead_was_never_sighted_stays_incomplete(conn, tmp_path, cli,
                                                                cluster_home):
    _measured_order(conn, tmp_path)
    _client_state(cluster_home, {"read_at": f.T0, "transcripts": {}, "orders": {},
                                 "unattributed": UNATTRIBUTED})
    c = _report(cli)["cost"]
    assert c["known_gaps"] == ["lead_not_sighted"] and c["usd_complete"] is False


def test_an_open_order_is_incomplete_until_it_ends(conn, tmp_path, cli, cluster_home):
    """An order not yet ended with nothing else missing: its figure still grows, so it is
    incomplete (`order_still_running`); the same order once merged is complete"""
    _measured_order(conn, tmp_path, state="running")
    _client_state(cluster_home, {
        "read_at": f.T0, "transcripts": {},
        "orders": {"o-1": {"project": "p", "by_model": _bucket((OPUS, _c())),
                           "sessions": ["lead-1"]}},
        "unattributed": UNATTRIBUTED})
    c = _report(cli)["cost"]
    assert c["known_gaps"] == ["order_still_running"]
    assert c["usd_complete"] is False
    with db.write(conn):
        conn.execute("UPDATE orders SET state = 'merged' WHERE order_id = 'o-1'")
    c = _report(cli)["cost"]
    assert c["known_gaps"] == [] and c["usd_complete"] is True


MYSTERY = "mystery-model-9"  # a model the price table does not list


@pytest.mark.parametrize("calls,shown,partial", [
    (((MYSTERY, _c(inp=7)),), "- (unpriced)", False),
    (((MYSTERY, _c(inp=7)), (OPUS, _c(inp=9))), "(partial)", True)])
def test_unpriced_lead_usage_is_null_or_partial_never_zero(conn, tmp_path, cli, cluster_home,
                                                            capsys, calls, shown, partial):
    _measured_order(conn, tmp_path)
    _client_state(cluster_home, {
        "read_at": f.T0, "transcripts": {},
        "orders": {"o-1": {"project": "p", "by_model": _bucket((OPUS, _c())),
                           "sessions": ["lead-1"]}},
        "unattributed": {"p": {"by_model": _bucket(*calls)}}})
    code, out = cli("report", "--orders", "--since", f.iso(0))
    assert code == 0, out
    b = out["reconciliation"]["projects"]["projects"]["p"]
    nt = b["lead_not_tied_to_an_order"]
    if partial:
        assert nt["usd"] == pytest.approx(_usd((OPUS, _c(inp=9)))) and nt["usd_partial"]
        assert nt["calls_priced"] == 1
    else:
        assert nt["usd"] is None and nt["usd_partial"] is False and nt["calls_priced"] == 0
    assert nt["estimated_usd"] is None and nt["unpriced_models"] == [MYSTERY]
    for side in ("sum_of_parts", "reconciled_total"):
        assert b[side]["usd_partial"] is True  # the orders are priced, this part is not
    assert b["balanced"] is True and b["difference_usd"] == pytest.approx(0, abs=1e-3)
    capsys.readouterr()
    assert main(["report", "--orders", "--since", f.iso(0)]) == 0
    text = capsys.readouterr().out
    [line] = [ln for ln in text.splitlines() if "lead usage not tied to an order" in ln]
    assert line.endswith(shown) and ("$0.00" not in line or partial)
    [ident] = [ln for ln in text.splitlines() if ln.startswith("p: orders")]
    assert "(partial)" in ident and "NOT BALANCED" not in ident


def test_a_part_with_nothing_priced_balances_only_against_null():
    orders = ordercost._part({"api_calls": 2, "input": 4}, None, 0)
    assert orders["usd"] is None and orders["usd_partial"] is False
    empty = {k: ordercost._part(None, 0.0, 0) for k in leadview.LEFTOVERS}
    same = ordercost._balance(orders, empty, ordercost._part({"api_calls": 2, "input": 4},
                                                             None, 0))
    assert same["balanced"] is True and same["difference_usd"] is None
    priced = ordercost._balance(orders, empty, ordercost._part({"api_calls": 2, "input": 4},
                                                               0.5, 2))
    assert priced["balanced"] is False and priced["difference_usd"] is None


def _lost_state(home: Path, *, transcript: dict[str, Any] | None = None,
                uncounted: dict[str, Any] | None = None, last: float | None = None) -> None:
    """A client state where o-1's lead counted calls, with what the client lost"""
    rec: dict[str, Any] = {"project": "p", "by_model": _bucket((OPUS, _c())),
                           "sessions": ["lead-1"]}
    if last is not None:
        rec["last"] = last
    _client_state(home, {
        "read_at": f.T0 + 5000, "orders": {"o-1": rec},
        "transcripts": {} if transcript is None else {"/lead-1.jsonl": {
            "session_id": "lead-1", "leads": ["p"], "projects": ["p"], **transcript}},
        **({} if uncounted is None else {"uncounted": {"p": uncounted}})})


def _ended_order(conn, tmp_path) -> None:
    """o-1 pushed at T0 + 1000, merged at T0 + 2000"""
    _measured_order(conn, tmp_path)
    with db.write(conn):
        conn.execute("UPDATE orders SET created_at = ?, released_at = ? WHERE order_id = 'o-1'",
                     (f.T0 + 1000, f.T0 + 1010))
    f.ev(conn, "cluster_state", 2000, **{"from": "running", "to": "merged", "reason": "merged"})


#: o-1 lives from T0 + 1000 to T0 + 2000 (`_ended_order`); with the default tail (600 s) and
#: the clock-skew margin (300 s) a lost period concerns it when it overlaps T0 + 700..2900
GONE = {"missing": True, "gone_at": f.T0 + 3000}


def _lp(a: float | None, b: float) -> dict[str, Any]:
    return {**GONE, "lost_periods": [{"from": None if a is None else f.T0 + a,
                                      "until": f.T0 + b}]}


@pytest.mark.parametrize("transcript,gap", [
    (GONE, False),  # gone after being seen read to its end and quiet: nothing lost
    (_lp(1400, 1500), True),  # data possibly lost while the order lived
    (_lp(100, 600), False),  # before it was pushed
    (_lp(100, 800), True),  # ... but within the clock-skew margin of its push
    (_lp(2100, 2120), True),  # 2 minutes after its merge: lead turns may still name it
    (_lp(4000, 4500), False),  # long after its end
    (_lp(None, 3000), True),  # an unknown start, gone after its push: could name it
    (_lp(None, 600), False),  # ... gone before its push
    ({"missing": True}, True)])  # marked missing by an older client: up to its read
def test_a_gone_transcript_is_a_gap_only_of_the_orders_its_lost_data_could_name(
        conn, tmp_path, cli, cluster_home, transcript, gap):
    _ended_order(conn, tmp_path)
    _lost_state(cluster_home, transcript=transcript)
    c = _report(cli)["cost"]
    assert ("lead_transcript_missing" in c["known_gaps"]) is gap
    assert c["usd_complete"] is (not gap)


def test_the_lead_naming_an_order_after_it_ended_extends_its_life(conn, tmp_path, cli,
                                                                  cluster_home):
    _ended_order(conn, tmp_path)
    _lost_state(cluster_home, transcript=_lp(4000, 4500))
    assert "lead_transcript_missing" not in _report(cli)["cost"]["known_gaps"]
    _lost_state(cluster_home, transcript=_lp(4000, 4500), last=f.T0 + 3500)
    assert "lead_transcript_missing" in _report(cli)["cost"]["known_gaps"]


def _lead_sub(orders: list[str] | None, a: float | None, b: float,
              **more: Any) -> dict[str, Any]:
    return {"subagents": {"agent-x.jsonl": {
        "orders": orders, "offset": 10, "missing": True, "gone_at": f.T0 + b,
        "lost_periods": [{"from": None if a is None else f.T0 + a, "until": f.T0 + b,
                          "orders": orders}], **more}}}


@pytest.mark.parametrize("transcript,gap", [
    (_lead_sub(["o-1"], None, 9000), True),  # its spawning turn named the order
    (_lead_sub(["o-2"], None, 9000), False),  # ... another order
    (_lead_sub([], None, 9000), False),  # ... none: no order's
    (_lead_sub(None, 1500, 1600), True),  # spawning turn not known: by time
    (_lead_sub(None, 4000, 4500), False)])
def test_a_lost_lead_subagent_file_is_a_gap_of_the_orders_it_could_concern(
        conn, tmp_path, cli, cluster_home, transcript, gap):
    _ended_order(conn, tmp_path)
    _lost_state(cluster_home, transcript=transcript)
    c = _report(cli)["cost"]
    assert ("lead_subagents_lost" in c["known_gaps"]) is gap
    assert c["usd_complete"] is (not gap)


@pytest.mark.parametrize("transcript,gap", [
    ({"skipped_lines": 2, "skipped_spans": [[f.T0 + 100, f.T0 + 600, 2]]}, False),
    ({"skipped_lines": 2, "skipped_spans": [[f.T0 + 100, f.T0 + 600, 1],
                                            [f.T0 + 1500, f.T0 + 1600, 1]]}, True),
    ({"skipped_lines": 1, "skipped_spans": [[f.T0 + 100, f.T0 + 800, 1]]}, True),  # skew
    ({"skipped_lines": 1, "skipped_spans": [[None, f.T0 + 600, 1]]}, False),
    ({"skipped_lines": 1}, True),  # skipped before their times were kept: up to the read
    ({"subagents": {"agent-x.jsonl": {"orders": ["o-1"], "skipped_lines": 1}}}, True),
    ({"subagents": {"agent-x.jsonl": {"orders": ["o-2"], "skipped_lines": 1}}}, False)])
def test_skipped_lead_lines_are_a_gap_only_of_the_orders_they_could_concern(
        conn, tmp_path, cli, cluster_home, transcript, gap):
    _ended_order(conn, tmp_path)
    _lost_state(cluster_home, transcript=transcript)
    c = _report(cli)["cost"]
    assert ("skipped_lines" in c["known_gaps"]) is gap and c["usd_complete"] is (not gap)


@pytest.mark.parametrize("uncounted,gap", [
    ({"named": ["o-2"]}, False),  # calls of turns naming another order
    ({"named": []}, False),  # of turns naming none: no order's
    ({"named": ["o-1"]}, True),
    ({}, True),  # counted before `named` was kept, the last one after its push
    ({"last": f.T0 + 600}, False),  # ... the last one before its push
    ({"last": f.T0 + 900}, True),  # ... within the clock-skew margin of it
    ({"named": [], "named_unknown_until": f.T0 + 1200}, True)])
def test_uncounted_lead_calls_are_a_gap_only_of_the_orders_they_could_name(
        conn, tmp_path, cli, cluster_home, uncounted, gap):
    _ended_order(conn, tmp_path)
    _lost_state(cluster_home, uncounted={"by_model": _bucket((OPUS, _c())),
                                         "last": f.T0 + 4000, **uncounted})
    c = _report(cli)["cost"]
    assert ("lead_calls_uncounted" in c["known_gaps"]) is gap
    assert c["usd_complete"] is (not gap)


@pytest.mark.parametrize("end", ["cancelled", "failed"])
def test_a_cancelled_or_failed_order_with_everything_counted_is_complete(
        conn, tmp_path, cli, cluster_home, end):
    """Its cost is final: nothing more will be spent on it"""
    _measured_order(conn, tmp_path, state=end)
    _lost_state(cluster_home)
    c = _report(cli)["cost"]
    assert c["known_gaps"] == [] and c["usd_complete"] is True


def test_moving_lead_usage_off_the_orders_loses_nothing(three, cli, cluster_home, capsys):
    """Per project and overall: the listed orders' totals + the lead usage tied to no order +
    the other project-level leftovers = the reconciled total, rebuilt from the store and the
    client's buckets"""
    half = leadcost.API_UNIT // 2
    _client_state(cluster_home, {
        "read_at": f.T0, "transcripts": {},
        "orders": {
            "o-a": {"project": "p", "by_model": _bucket((OPUS, _c(inp=20)), units=half),
                    "sessions": ["lead-1"]},
            "o-b": {"project": "p", "by_model": _bucket((OPUS, _c(inp=20)), units=half),
                    "sessions": ["lead-1"]},
            "o-old": {"project": "p", "by_model": _bucket((OPUS, _c(inp=4))),
                      "sessions": ["lead-1"]}},  # pushed before the window: not listed
        "other": {"o-a": {"project": "p", "by_model": _bucket((SONNET, _c(inp=3))),
                          "sessions": ["x-1"]}},
        "unattributed": UNATTRIBUTED,
        "ignored": {"p": {"by_model": _bucket((OPUS, _c(inp=5)))}},
        "uncounted": {"q": {"by_model": _bucket((OPUS, _c(inp=6)))}}})
    code, out = cli("report", "--orders", "--since", f.iso(0))
    assert code == 0, out
    rp = out["reconciliation"]["projects"]
    assert rp["period"] == {"orders": "pushed in the window", "client_lead": "all_time"}
    for key, oids in (("p", ("o-a", "o-b")), ("q", ("o-c",)), ("overall", None)):
        b = rp["overall"] if key == "overall" else rp["projects"][key]
        mine = [o for o in out["orders"] if oids is None or o["order_id"] in oids]
        assert b["orders"]["usd"] == pytest.approx(sum(o["usd_total"] for o in mine))
        left = b["leftovers"]
        parts = ("lead_not_tied_to_an_order", "lead_on_unlisted_orders", "other_sessions",
                 "ignored", "uncounted")
        assert set(left) == set(parts)
        assert left["lead_not_tied_to_an_order"] == b["lead_not_tied_to_an_order"]
        total = b["reconciled_total"]
        assert b["orders"]["usd"] + sum(left[k]["usd"] for k in parts) == pytest.approx(
            total["usd"], abs=1e-3)
        for k in ("input", "cache_read", "cache_write", "output"):
            assert b["orders"]["usage"][k] + sum(left[x]["usage"][k] for x in parts) == (
                total["usage"][k]), (key, k)
        assert b["balanced"] is True
    p = rp["projects"]["p"]
    assert p["leftovers"]["lead_on_unlisted_orders"]["usage"]["input"] == 4
    assert p["leftovers"]["other_sessions"]["usage"]["input"] == 3
    assert p["leftovers"]["ignored"]["usage"]["input"] == 5
    assert rp["projects"]["q"]["leftovers"]["uncounted"]["usage"]["input"] == 6
    # the reconciled total is the store's cluster calls plus every client call of the project
    assert p["reconciled_total"]["usage"]["input"] == (
        2 * (10 + 10 + 3) + 2 * 20 + 4 + 3 + 16 + 5)
    capsys.readouterr()
    assert main(["report", "--orders", "--since", f.iso(0)]) == 0
    text = capsys.readouterr().out
    [line] = [ln for ln in text.splitlines() if ln.startswith("overall: orders")]
    assert "lead not tied to an order" in line and "= " in line and "NOT BALANCED" not in line


def test_a_pause_taken_over_by_the_client_splits_by_reason(conn):
    evs = [(0.0, {"from": "running", "to": "paused", "reason": "usage_limit"}),
           (50.0, {"from": "paused", "to": "paused", "reason": "client_pause", "held": False}),
           (80.0, {"from": "paused", "to": "running", "reason": "resume"}),
           (100.0, {"from": "finishing", "to": "finishing", "reason": "x", "held": True}),
           (130.0, {"from": "finishing", "to": "finishing", "reason": "x", "held": False})]
    assert ordercost.pause_spans(evs, 200.0) == [(0.0, 50.0, "usage_limit"),
                                                 (50.0, 80.0, "client_pause"),
                                                 (100.0, 130.0, "x")]


def test_lead_calls_without_a_timeline_are_unplaced(conn, cli):
    f.order(conn, "o-1", state="merged")
    f.session(conn, "s-lead", "lead", 1, None)
    with db.write(conn):
        conn.execute("UPDATE sessions SET usage = ? WHERE session_id = 's-lead'",
                     (json.dumps({"input": 1, "output": 1, "cache_read": 0, "cache_write": 0,
                                  "api_calls": 3, "by_model": _models(
                                      (OPUS, _c()), (OPUS, _c()), (OPUS, _c()))}),))
    ls = _report(cli)["cost"]["lead_spend"]
    assert ls["unplaced"]["api_calls"] == 3 and ls["waiting"]["api_calls"] == 0


# -- 5. the listing ---------------------------------------------------------------------------


@pytest.fixture
def three(conn, tmp_path):
    for i, (oid, project) in enumerate((("o-a", "p"), ("o-b", "p"), ("o-c", "q"))):
        f.order(conn, oid, state="running", project=project, pushed=3600.0 * i)
        path = f.transcript(tmp_path, oid, f.prompt("go", 1) + f.call(f"{oid}-m", 2))
        f.subagent(path, "s", f.call(f"{oid}-s", 3))
        f.subagent(path, "t", f.call(f"{oid}-s", 3) + f.call(f"{oid}-u", 4, inp=3))  # -s again
        f.session(conn, f"s-{oid}", "worker", 3600.0 * i + 1, path, order_id=oid, task="t")
        sessions.record_usage(conn, f"s-{oid}")
    _drain(conn)
    with db.write(conn):
        conn.execute("UPDATE orders SET state = 'merged'")
    _drain(conn)
    return conn


def _recount(root: Path) -> dict[str, int]:
    """An independent recount of the fixture's transcripts: every distinct assistant
    `message.id` with usage, once per order, read straight from the files"""
    out = {"api_calls": 0, "input": 0}
    for top in sorted((root / "sessions").glob("*.jsonl")):
        ids: set[str] = set()
        for path in [top, *sorted(top.with_suffix("").glob("subagents/*.jsonl"))]:
            for line in path.read_text().splitlines():
                obj = json.loads(line)
                msg = obj.get("message") or {}
                if obj.get("type") != "assistant" or msg.get("id") in ids:
                    continue
                ids.add(msg["id"])
                out["api_calls"] += 1
                out["input"] += msg["usage"]["input_tokens"]
    return out


def test_the_date_range_includes_since_and_excludes_until(three, cli):
    code, out = cli("report", "--orders", "--since", f.iso(0), "--until", f.iso(7200))
    assert code == 0, out
    assert [o["order_id"] for o in out["orders"]] == ["o-a", "o-b"]
    code, out = cli("report", "--orders", "--since", f.iso(3600))
    assert [o["order_id"] for o in out["orders"]] == ["o-b", "o-c"]
    code, out = cli("report", "--orders", "--since", f.iso(0), "--project", "q")
    assert [o["order_id"] for o in out["orders"]] == ["o-c"]
    code, out = cli("report", "--orders", "--since", "2026-12-01")  # a date: UTC midnight
    assert len(out["orders"]) == 3 and out["since"] == f.T0 - 10 * 3600
    o = out["orders"][0]
    for k in ("order_id", "project", "state", "pushed_at", "merged_at", "usd_total",
              "usd_by_role", "tokens_by_class", "models", "estimated", "coverage",
              "known_gaps", "wall_s", "paused_usage_limit_s", "paused_other_s",
              "waiting_on_orders_s", "ready_for_main_s", "prices_as_of"):
        assert k in o, k
    assert set(o["usd_by_role"]) >= {"lead", "workers", "reviewers", "integrator",
                                     "client_lead"}
    assert all("subagents" in v for v in o["usd_by_role"].values())


@pytest.mark.parametrize("args", [
    ("--orders",), ("--orders", "--since", "yesterday"),
    ("--orders", "--since", f.iso(100), "--until", f.iso(0)),
    ("--order", "o-a", "--since", "7d"), ("--order", "o-a", "--orders", "--since", "7d")])
def test_bad_listing_arguments_are_refused(three, cli, args):
    code, out = cli("report", *args)
    assert (code, out["error"]) == (2, "bad_args")


def test_a_duration_counts_back_from_now():
    assert ordercost.parse_time("2h", 10_000.0) == 10_000.0 - 7200
    assert ordercost.parse_time("3d", 10**6) == 10**6 - 3 * 86400
    with pytest.raises(VerbError):
        ordercost.parse_time("3y", 0.0)


def test_the_cluster_reconciliation_is_exact(three, tmp_path, cli, capsys):
    code, out = cli("report", "--orders", "--since", f.iso(0))
    rc = out["reconciliation"]["cluster"]
    assert rc["kind"] == "sum_of_parts" and rc["overall"]["balanced"] is True
    # the store against an independent recount of the transcripts (-m, -s once, -u per order)
    recount = _recount(tmp_path)
    store = rc["overall"]["store"]
    assert recount == {"api_calls": 9, "input": 3 * (10 + 10 + 3)}
    assert (store["api_calls"], store["input"]) == (recount["api_calls"], recount["input"])
    assert rc["projects"]["p"]["store"]["api_calls"] == 6 and rc["projects"]["q"]["balanced"]
    assert sum(o["tokens_by_class"]["api_calls"] for o in out["orders"]) == 9
    assert out["reconciliation"]["client_lead"] is None
    capsys.readouterr()
    assert main(["report", "--orders", "--since", f.iso(0)]) == 0
    text = capsys.readouterr().out
    assert "o-a" in text
    assert "cluster sessions: 9 calls in the store, 9 over the orders (sum of parts)" in text
    assert "client lead: not measured" in text


def test_the_client_lead_reconciliation_is_exact(three, tmp_path, cli, cluster_home,
                                                 monkeypatch):
    """Every client-lead call read lands in one bucket; their sum equals the independent count
    of calls read, exactly, also on a state from before that count (it starts from the sum)"""
    claude = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude))
    lead = claude / "projects" / "-work-proj" / "lead-1111-2222.jsonl"
    lead.parent.mkdir(parents=True)
    lead.write_text(f.prompt("chat", 0) + f.call("z1", 1) + f.prompt("work on o-a", 5)
                    + f.call("z2", 6) + f.call("z3", 7) + f.prompt("o-a and o-b", 10)
                    + f.call("z4", 11, inp=7) + f.prompt("bye", 20))
    sub = lead.with_suffix("") / "subagents" / "agent-rv1.jsonl"
    sub.parent.mkdir(parents=True)
    sub.write_text(f.call("y1", 8))
    other = claude / "projects" / "-elsewhere" / "other-3333-4444.jsonl"
    other.parent.mkdir(parents=True)
    other.write_text(f.prompt("look at o-b", 0) + f.call("x1", 1) + f.prompt("chat", 3)
                     + f.call("x2", 4) + f.call("z1", 1))
    data: dict[str, Any] = {"orders": {o: {"project": "p", "cluster_id": f"k-{o}", "pr": None}
                                       for o in ("o-a", "o-b")}}
    spool = tmp_path / "spool.jsonl.1.fold"
    spool.write_text("".join(json.dumps(x) + "\n" for x in (
        {"ts": f.T0, "verb": "status", "orders": ["o-a"], "project": "p",
         "session_id": "lead-1111-2222", "transcript": str(lead), "name": "cluster-lead-p",
         "cwd": "/work/proj"},
        {"ts": f.T0, "verb": "status", "orders": ["o-b"], "project": "p",
         "session_id": "other-3333-4444", "transcript": str(other), "name": None,
         "cwd": "/elsewhere"})))
    leadcost.fold(data, [spool])
    later = time.time() + 3600
    assert leadcost.read(data, later, settle_s=0, seen=leadcost.Seen())
    (cluster_home / "client").mkdir(parents=True, exist_ok=True)
    state = cluster_home / "client" / "state.json"
    state.write_text(json.dumps(data))
    code, out = cli("report", "--orders", "--since", f.iso(0), "--project", "p")
    lr = out["reconciliation"]["client_lead"]
    o = lr["overall"]
    assert o["balanced"] is True and lr["scope"] == "all_time"
    # x1, x2, z1 (the other session's copy of it counts once), z2, z3, z4, y1
    assert o["read"]["api_calls"] == o["sum"]["api_calls"] == 7
    parts = ("attributed_to_orders", "unattributed", "other_sessions", "ignored", "uncounted")
    assert sum(o[k]["input"] for k in parts) == o["read"]["input"] == o["sum"]["input"]
    assert (o["other_sessions"]["api_calls"], o["ignored"]["api_calls"]) == (1, 2)
    p = lr["projects"]["p"]
    assert p["attributed_to_listed_orders"]["api_calls"] == p["attributed_to_orders"][
        "api_calls"]
    # the turn naming two orders is split: each gets half a call, the sums stay exact
    a = next(x for x in out["orders"] if x["order_id"] == "o-a")
    b = next(x for x in out["orders"] if x["order_id"] == "o-b")
    assert a["client_lead"]["usage"]["api_calls"] == 3.5  # z2, z3, y1 (its subagent), z4 / 2
    assert a["client_lead"]["subagents"]["usage"]["api_calls"] == 1
    assert b["client_lead"]["usage"]["api_calls"] == 0.5
    # a state from before the independent count: it starts from the buckets' sum
    del data["lead_usage"]["read"]
    assert leadcost.read(data, later + 1, settle_s=0, seen=leadcost.Seen())
    again = leadview.reconcile(data, prices.load(), ["p"], [])
    assert again is not None and again["overall"]["balanced"] is True
    # and a bucket that lost a call is caught
    data["lead_usage"]["ignored"]["p"]["by_model"][f.MODEL]["input"] += 1
    off = leadview.reconcile(data, prices.load(), ["p"], [])
    assert off is not None and off["overall"]["balanced"] is False


# -- 6. the existing report, unchanged for an order with no subagents --------------------------


@pytest.mark.parametrize("with_subagents", [False, True])
def test_the_existing_report_fields_are_unchanged_golden(conn, tmp_path, cli, with_subagents):
    """Every field main printed for the order, with its value, captured from main's code; with
    subagent transcripts too (main never read them): counting them adds fields, changes none"""
    f.golden(conn, tmp_path, with_subagents=with_subagents)
    if with_subagents:
        with db.write(conn):  # the order was being counted before it merged
            conn.execute("INSERT INTO meta (key, value) VALUES ('subagents/o-1', ?)",
                         (json.dumps({"v": 0}),))
        _drain(conn)
    name = "report-with-subagents.json" if with_subagents else "report-no-subagents.json"
    golden = json.loads((Path(__file__).parent / "golden" / name).read_text())
    now = f.stable(_report(cli))
    if with_subagents:  # they were counted, in the new fields only
        assert now["totals"]["subagent_usage"]["lead"]["api_calls"] == 2
        assert now["totals"]["subagent_usage"]["worker"]["output"] == 70
        assert now["cost"]["roles"]["workers"]["subagents"]["usage"]["api_calls"] == 1

    def same(old: Any, new: Any, where: str) -> None:
        if isinstance(old, dict):
            assert isinstance(new, dict), where
            for k, v in old.items():  # every field main printed, with its value; new ones ok
                assert k in new, f"{where}.{k}"
                same(v, new[k], f"{where}.{k}")
        elif isinstance(old, list):
            assert isinstance(new, list) and len(old) == len(new), where
            for i, (a, b) in enumerate(zip(old, new, strict=True)):
                same(a, b, f"{where}[{i}]")
        else:
            assert old == new, where

    same(golden, now, "report")
    added_top = set(now) - set(golden)
    assert added_top == {"cost", "vendor", "role_subclusters", "validation_contract"}
    assert "subagents_folded" not in now and "subagents_folded" not in now["cost"]


def test_agy_order_cost_folds_subagents_without_double_counting_or_false_gaps(
        conn, tmp_path, cli, cluster_home):
    """Decision S11: agy (`folded_in_parent`) reports `subagents_folded: true`, skips Claude
    `<stem>/subagents/*.jsonl` even if files exist there, records no false missing-subagent
    gaps, and reconciles cleanly in `report --orders`"""
    f.order(conn, "o-agy", state="merged", vendor="agy")
    t = f.transcript(tmp_path, "agy-w", f.prompt("go", 1) + f.call("a1", 2, inp=100, out=40))
    # Even if a Claude-layout subagent file exists on disk, agy never scans or double-counts it
    f.subagent(t, "stray", f.call("as1", 3, inp=500, out=200))
    f.session(conn, "s-w", "worker", 1, t, order_id="o-agy", task="t-1", vendor="agy")
    assert sessions.record_usage(conn, "s-w") is not None
    assert subagents.Counter().tick(conn, time.time())["calls"] == 0
    _client_state(cluster_home, {
        "read_at": f.T0, "transcripts": {},
        "orders": {"o-agy": {"project": "p", "by_model": _bucket((OPUS, _c())),
                             "sessions": ["lead-1"]}}})

    r = _report(cli, "o-agy")
    assert r["subagents_folded"] is True
    c = r["cost"]
    assert c["subagents_folded"] is True
    assert c["known_gaps"] == []
    assert c["usd_complete"] is True
    # Parent transcript tokens counted once; stray Claude subagent file ignored
    assert c["roles"]["workers"]["own"]["usage"]["input"] == 100
    assert c["roles"]["workers"]["subagents"]["usage"]["api_calls"] == 0
    assert c["roles"]["workers"]["usage"]["input"] == 100
    [sub_contrib] = [x for x in c["coverage"]["contributors"] if x["kind"] == "subagents"]
    assert sub_contrib["status"] == "measured"
    assert sub_contrib["subagents_folded"] is True
    assert sub_contrib["gaps"] == []

    code, listing = cli("report", "--orders", "--since", f.iso(0))
    assert code == 0, listing
    [o] = listing["orders"]
    assert o["subagents_folded"] is True and o["known_gaps"] == []
    assert listing["reconciliation"]["cluster"]["overall"]["balanced"] is True
    assert listing["reconciliation"]["projects"]["overall"]["balanced"] is True
