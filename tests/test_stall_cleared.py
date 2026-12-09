"""The `stall_cleared` event (additive): the end of each `blocked` / `stalled` flag episode
(`sessions._watch`), written however the episode ends, recorded in a map no decision reads
(`reconcile_one`'s `episodes`, the supervisor's `episodes`), and ignored by every consumer that
does not know it (the thin client, the UI, `cluster events`)"""

import io
import json
import time
from typing import Any

import pytest
from supfix import ORDER, make
from test_order_wait import T0, _Clock
from test_sessions import _stale, idle_lead, made, to_state  # noqa: F401 (fixtures)
from test_supervisor import with_task
from test_ui import NOW, snap

from cluster import db, events, roster, sessions
from cluster import supervisor as sv
from cluster.thin_client import config
from cluster.thin_client.client import Client
from cluster.thin_client.judge import AskUser
from cluster.thin_client.notify import DefaultNotifier
from cluster.thin_client.state import StateFile
from cluster.thin_client.transport import GhCli, InProcessTransport


def _evs(conn, type_: str, sid: str | None = None) -> list[dict[str, Any]]:
    out = []
    for r in conn.execute("SELECT ts, payload FROM events WHERE type = ? ORDER BY id",
                          (type_,)):
        p = json.loads(r["payload"])
        if sid is None or p.get("session_id") == sid:
            out.append({"ts": float(r["ts"]), **p})
    return out


def _rec(conn, sid, *, blocked, episodes, now=None):
    kw = {} if now is None else {"now": now}
    if episodes is not None:
        kw["episodes"] = episodes
    return sessions.reconcile_one(conn, sid, roster.read(), pidless_since={},
                                  blocked_since=blocked, **kw)


def _blocked_until_flagged(conn, idle_lead, fake_claude, blocked, episodes):  # noqa: F811
    sid = idle_lead["session_id"]
    to_state(conn, sid, "working")
    _stale(conn, sid, 0)
    fake_claude.set_state(idle_lead["short_id"], "blocked")
    _rec(conn, sid, blocked=blocked, episodes=episodes, now=1000.0)
    d = _rec(conn, sid, blocked=blocked, episodes=episodes, now=1061.0)
    assert (d.action, d.reason) == ("blocked", "blocked")
    return sid


# -- 1. one clear per episode, whatever ends it; decisions unchanged -----------------------------


@pytest.mark.parametrize("with_episodes", [False, True])
def test_the_roster_unblocking_ends_the_episode_and_no_decision_changes(
        conn, idle_lead, fake_claude, with_episodes):  # noqa: F811
    """The same sequence with and without the episodes map: the same decisions and the same
    `blocked_since` at every step; only the map's run writes the `stall_cleared`"""
    blocked: dict[str, float] = {}
    episodes: dict[str, float] | None = {} if with_episodes else None
    sid = idle_lead["session_id"]
    to_state(conn, sid, "working")
    _stale(conn, sid, 0)
    short = idle_lead["short_id"]
    seen = []
    for now, state in [(1000.0, "blocked"), (1061.0, "blocked"), (1127.0, "blocked"),
                       (1150.0, "working"), (1200.0, "blocked"), (1260.0, "working"),
                       (1600.0, "working"), (1700.0, "working")]:
        fake_claude.set_state(short, state)
        d = _rec(conn, sid, blocked=blocked, episodes=episodes, now=now)
        seen.append((d.action, d.reason, sorted(blocked.items())))
    assert [(a, r) for a, r, _ in seen] == [
        ("keep", None), ("blocked", "blocked"), ("blocked", "blocked"), ("keep", None),
        ("blocked", "blocked"), ("keep", None), ("keep", None), ("keep", None)]
    assert seen[-1][2] == [] and len(_evs(conn, "stalled", sid)) == 1
    cleared = _evs(conn, "stall_cleared", sid)
    if not with_episodes:
        assert cleared == []
        return
    [c] = cleared
    flag = _evs(conn, "stalled", sid)[0]["ts"]
    assert (c["reason"], c["why"], c["since"], c["end_estimated"]) == (
        "blocked", "unblocked", flag, False)
    assert (c["last_seen"], c["until"]) == (1200.0, 1260.0)  # last seen true / first false
    assert c["ts"] == 1600.0  # written once the quiet period proved it over


def test_a_stalled_episode_ends_at_the_hook_activity(conn, idle_lead, fake_claude):  # noqa: F811
    sid, eps = idle_lead["session_id"], {}
    to_state(conn, sid, "working")
    _stale(conn, sid, 31)
    d = _rec(conn, sid, blocked={}, episodes=eps)
    assert (d.action, d.reason) == ("stalled", "stalled")
    [flag] = _evs(conn, "stalled", sid)
    _stale(conn, sid, 0)
    hook = sessions.session_row(conn, sid)["last_hook_at"]
    assert _rec(conn, sid, blocked={}, episodes=eps).action == "keep"
    [c] = _evs(conn, "stall_cleared", sid)
    assert (c["reason"], c["why"], c["since"], c["until"]) == ("stalled", "activity",
                                                                flag["ts"], float(hook))
    assert eps == {f"{sid}#proc": pytest.approx(c["ts"], abs=5)}


def _flagged_in_the_past(conn, idle_lead, fake_claude, blocked, episodes):  # noqa: F811
    """Blocked and flagged with real times (the session's recorded end is real time):
    flagged at B + 61, last seen blocked at B + 127, B 1000 s ago"""
    b = time.time() - 1000
    sid = idle_lead["session_id"]
    to_state(conn, sid, "working")
    _stale(conn, sid, 0)
    fake_claude.set_state(idle_lead["short_id"], "blocked")
    for t in (b, b + 61, b + 127):
        _rec(conn, sid, blocked=blocked, episodes=episodes, now=t)
    return sid, b


def _end_event(conn, sid: str) -> float:
    row = sessions.session_row(conn, sid)
    end = sessions.session_end(conn, row)
    assert end is not None
    return end


def test_the_session_ending_ends_its_episode_at_its_end_not_the_tick(
        conn, idle_lead, fake_claude):  # noqa: F811
    blocked, eps = {}, {}
    sid, b = _flagged_in_the_past(conn, idle_lead, fake_claude, blocked, eps)
    sessions.stop(conn, sid, end=True)
    end = _end_event(conn, sid)
    tick = time.time() + 300  # a tick up to 300 s later
    assert _rec(conn, sid, blocked=blocked, episodes=eps, now=tick).action == "none"
    [c] = _evs(conn, "stall_cleared", sid)
    assert (c["why"], c["until"], c["last_seen"]) == ("session_gone", end, b + 127)
    assert c["until"] < tick and not c["end_estimated"]
    assert blocked == {} and eps == {}  # every key of the gone session dropped


def test_a_session_no_longer_live_ends_its_episode_at_its_stop(conn, idle_lead, fake_claude):  # noqa: F811
    blocked, eps = {}, {}
    sid, _ = _flagged_in_the_past(conn, idle_lead, fake_claude, blocked, eps)
    sessions.stop(conn, sid)  # stopped (a pause, a wake's stop): no longer live
    stopped = float(sessions.session_row(conn, sid)["stopped_at"])
    _rec(conn, sid, blocked=blocked, episodes=eps, now=time.time() + 300)
    [c] = _evs(conn, "stall_cleared", sid)
    assert (c["why"], c["until"]) == ("not_live", stopped)


@pytest.mark.parametrize("paused", [False, True])
def test_a_replaced_session_or_a_paused_order_ends_the_episode_when_last_seen(
        conn, idle_lead, fake_claude, paused):  # noqa: F811
    """Replaced (re-driven fresh) or its order ended: no longer listed; paused: listed but
    its order paused, held or limited. Its end: last seen blocked (no recorded end here),
    never the tick"""
    blocked, eps = {}, {}
    sid, b = _flagged_in_the_past(conn, idle_lead, fake_claude, blocked, eps)
    sessions.end_gone_episodes(conn, eps, set(), b + 400, paused={sid} if paused else set())
    [c] = _evs(conn, "stall_cleared", sid)
    assert (c["why"], c["until"]) == ("order_paused" if paused else "session_gone", b + 127)
    sessions.end_gone_episodes(conn, eps, set(), b + 500)
    assert len(_evs(conn, "stall_cleared", sid)) == 1  # once


def test_the_episodes_map_does_not_grow_across_many_sessions(conn, idle_lead, fake_claude):  # noqa: F811
    eps: dict[str, float] = {}
    for n in range(200):  # sessions seen once each, then gone (rows deleted or ended)
        eps[f"s-gone-{n}#proc"] = 1.0
    sessions.end_gone_episodes(conn, eps, set(), 2000.0)
    assert list(eps) == ["#boot"]
    sid = idle_lead["session_id"]
    _rec(conn, sid, blocked={}, episodes=eps)
    assert f"{sid}#proc" in eps
    sessions.stop(conn, sid, end=True)
    _rec(conn, sid, blocked={}, episodes=eps)  # the session's last pass
    assert list(eps) == ["#boot"]


# -- 2. a supervisor restart mid-episode ---------------------------------------------------------


def test_a_restart_mid_episode_carries_it_on_while_the_roster_still_says_blocked(
        conn, idle_lead, fake_claude):  # noqa: F811
    blocked = {}
    sid = _blocked_until_flagged(conn, idle_lead, fake_claude, blocked, {})
    flag = _evs(conn, "stalled", sid)[0]["ts"]
    fresh: dict[str, float] = {}  # the restarted process: both maps empty
    blocked2: dict[str, float] = {}
    _rec(conn, sid, blocked=blocked2, episodes=fresh, now=2000.0)
    assert _evs(conn, "stall_cleared", sid) == []  # still blocked: carried on
    # PR 59's restart may emit one more `stalled`: the carried episode ends where it begins
    _rec(conn, sid, blocked=blocked2, episodes=fresh, now=2061.0)
    fake_claude.set_state(idle_lead["short_id"], "working")
    _rec(conn, sid, blocked=blocked2, episodes=fresh, now=2100.0)
    _rec(conn, sid, blocked=blocked2, episodes=fresh, now=2100.0 + sessions.BLOCKED_QUIET_S)
    flags = [e["ts"] for e in _evs(conn, "stalled", sid)]
    cl = _evs(conn, "stall_cleared", sid)
    assert [c["since"] for c in cl] == flags and flags[0] == flag
    assert all(not c["end_estimated"] for c in cl)
    assert cl[-1]["until"] == 2100.0


def test_a_restart_after_the_episode_ended_clears_it_with_an_estimated_end(
        conn, idle_lead, fake_claude):  # noqa: F811
    sid = _blocked_until_flagged(conn, idle_lead, fake_claude, {}, {})
    fake_claude.set_state(idle_lead["short_id"], "working")
    _rec(conn, sid, blocked={}, episodes={}, now=3000.0)  # a restarted process, unblocked
    [c] = _evs(conn, "stall_cleared", sid)
    assert (c["why"], c["end_estimated"], c["since"]) == ("restart", True, 1061.0)
    assert 1061.0 <= c["until"] <= 3000.0
    _rec(conn, sid, blocked={}, episodes={}, now=3100.0)  # another restart: still one
    assert len(_evs(conn, "stall_cleared", sid)) == 1


def test_a_restart_estimates_a_silent_episodes_end_at_its_first_activity(
        conn, idle_lead, fake_claude):  # noqa: F811
    """Flag at F, the session acting from F + 10, its last hook at F + 6000, the restart at
    F + 9000: about 10 s, not 5990 s"""
    sid = idle_lead["session_id"]
    to_state(conn, sid, "working")
    _stale(conn, sid, 31)
    d = _rec(conn, sid, blocked={}, episodes={})
    assert (d.action, d.reason) == ("stalled", "stalled")
    f0 = _evs(conn, "stalled", sid)[0]["ts"]
    with db.write(conn):
        events.append_for_order(conn, "session", "o-1", ts=f0 + 10, session_id=sid,
                                role="lead", task_id=None, state="working",
                                usage={"api_calls": 1})
        conn.execute("UPDATE sessions SET last_hook_at = ? WHERE session_id = ?",
                     (f0 + 6000, sid))
    _rec(conn, sid, blocked={}, episodes={}, now=f0 + 9000)  # the restarted process
    [c] = _evs(conn, "stall_cleared", sid)
    assert (c["reason"], c["end_estimated"], c["until"]) == ("stalled", True, f0 + 10)


def test_a_session_that_ended_while_the_supervisor_was_down_is_cleared_at_its_end(
        conn, idle_lead, fake_claude):  # noqa: F811
    blocked, eps = {}, {}
    sid, b = _flagged_in_the_past(conn, idle_lead, fake_claude, blocked, eps)
    fake_claude.set_state(idle_lead["short_id"], "working")  # episode 1 ends: a clear
    _rec(conn, sid, blocked=blocked, episodes=eps, now=b + 200)
    _rec(conn, sid, blocked=blocked, episodes=eps, now=b + 200 + sessions.BLOCKED_QUIET_S)
    fake_claude.set_state(idle_lead["short_id"], "blocked")  # episode 2, then the crash
    for t in (b + 600, b + 661, b + 700):
        _rec(conn, sid, blocked=blocked, episodes=eps, now=t)
    assert len(_evs(conn, "stalled", sid)) == 2 and len(_evs(conn, "stall_cleared", sid)) == 1
    sessions.stop(conn, sid, end=True)  # while the supervisor is down
    end = _end_event(conn, sid)
    fresh: dict[str, float] = {}
    sessions.end_gone_episodes(conn, fresh, set(), time.time() + 60)  # the new process
    c = _evs(conn, "stall_cleared", sid)[-1]
    assert (c["since"], c["until"], c["end_estimated"], c["why"]) == (
        b + 661, end, True, "session_gone")
    sessions.end_gone_episodes(conn, fresh, set(), time.time() + 120)
    assert len(_evs(conn, "stall_cleared", sid)) == 2  # once


# -- 3. on the supervisor ------------------------------------------------------------------------


@pytest.fixture
def w(conn, cli, fake_claude, fake_gh, tmp_path):
    return make(conn, cli, fake_claude, fake_gh, tmp_path)


def test_the_supervisor_ends_a_workers_episode_when_its_order_pauses(w):
    _, tid = with_task(w)
    worker = w.worker(tid)
    w.claude.set_state(worker["short_id"], "blocked")
    w.tick()
    w.tick(advance=sessions.BLOCKED_WINDOW_S + 1)
    [flag] = [e for e in w.events("stalled") if e.get("session_id") == worker["session_id"]]
    assert flag["reason"] == "blocked"
    # PR 59's map holds only its own keys; the episode is in the separate one
    assert not any(k.endswith(("#flag", "#seen", "#stall", "#proc"))
                   for k in w.sup.blocked_since)
    assert w.sup.episodes[worker["session_id"] + "#flag"] == flag_ts(w, worker)
    w.client("pause", ORDER)
    w.tick()
    w.tick()
    [c] = [e for e in w.events("stall_cleared") if e["session_id"] == worker["session_id"]]
    assert c["why"] in ("order_paused", "not_live") and c["reason"] == "blocked"


def flag_ts(w, worker) -> float:
    return _evs(w.conn, "stalled", worker["session_id"])[0]["ts"]


def test_a_restarted_supervisor_keeps_one_clear_per_episode(w):
    _, tid = with_task(w)
    worker = w.worker(tid)
    w.claude.set_state(worker["short_id"], "blocked")
    w.tick()
    w.tick(advance=sessions.BLOCKED_WINDOW_S + 1)
    w.sup = sv.Supervisor(w.sup.config)  # restart mid-episode
    w.claude.set_state(worker["short_id"], "working")
    for _ in range(3):
        w.tick(advance=sessions.BLOCKED_QUIET_S / 2 + 1)
    sid = worker["session_id"]
    flags = [e for e in _evs(w.conn, "stalled", sid)
             if e["reason"] == "blocked" and not e.get("surfaced")]
    cl = _evs(w.conn, "stall_cleared", sid)
    assert flags and len(cl) == len(flags)
    assert sorted(c["since"] for c in cl) == sorted(f["ts"] for f in flags)


# -- 4. consumers ignore it ----------------------------------------------------------------------


def _cleared_event(conn, ts: float) -> None:
    with db.write(conn):
        events.append_for_order(conn, "stall_cleared", "o-1", ts=ts, session_id="s-w",
                                role="worker", task_id="t-1", reason="blocked", since=ts - 60,
                                last_seen=ts - 10, until=ts, why="unblocked",
                                end_estimated=False)


def test_the_thin_client_ignores_a_stall_cleared_event(cluster_home):
    out = io.StringIO()
    state = StateFile(cluster_home / "client")
    client = Client(config.parse({}), InProcessTransport(), GhCli(),
                    DefaultNotifier(None, out=out), AskUser(), state, clock=_Clock(T0),
                    log=io.StringIO())
    with state.transaction() as data:
        before = json.dumps(data, sort_keys=True)
        client.handle(data, {"id": 9, "type": "stall_cleared", "order_id": "o-1",
                             "project": "p", "session_id": "s-w", "role": "worker",
                             "task_id": "t-1", "reason": "blocked", "since": T0 - 60,
                             "last_seen": T0 - 10, "until": T0, "why": "unblocked",
                             "end_estimated": False})
        assert json.dumps(data, sort_keys=True) == before
    client.flush_outbox()
    assert out.getvalue() == ""


def test_the_ui_and_cluster_events_list_it_as_any_other_event(conn, cli, cluster_home):
    _cleared_event(conn, NOW - 5)
    [e] = [x for x in snap(cluster_home)["events"] if x["type"] == "stall_cleared"]
    assert e["fields"]["why"] == "unblocked"
    code, out = cli("events", "--after", "0", "--limit", "1000")
    assert code == 0 and [x["type"] for x in out["events"]][-1] == "stall_cleared"
