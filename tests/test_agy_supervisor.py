"""An order on `--vendor agy` driven by the supervisor on the fake ACP `agy` (real git, the fake
`gh`, the real holders and hooks): push to merged, the lead woken instead of waiting in the
background, and the cleanup removing every agy session directory it owns"""

import contextlib
import json
import os
import shlex
import signal
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from supfix import REPO, SupWorld, make

from cluster import commands_apply as capply
from cluster import layout, transcript
from cluster.vendors import agy


@dataclass
class AgyWorld(SupWorld):
    fake: Any = None

    def conv(self, sid: str) -> str:
        return self.session(sid)["claude_session_id"]

    def dir(self, sid: str) -> Path:
        d = agy.find_by_short(self.session(sid)["short_id"])
        assert d is not None
        return d

    def as_(self, sid: str, *args: str) -> tuple[int, dict[str, Any]]:
        """The session runs `cluster <args> --json` as a shell tool call (both gates), then
        the test runs the verb, as the real command would"""
        res = self.fake.tool(self.conv(sid), "run_command",
                             {"CommandLine": shlex.join(["cluster", *args, "--json"])})
        assert not res["blocked"] and res["asked"], res
        return self.cli(*args)

    def end_turn(self, sid: str) -> None:
        """The turn ends, and its end is recorded: the holder's state, and the turn-end hook's
        row (`last_hook_at` moves, `working` to `idle`), so a later write to the row is not
        overwritten by a late hook"""
        d = self.dir(sid)
        n = int(agy._read(d / "state.json").get("turns") or 0)
        hook_at = self.session(sid)["last_hook_at"]
        self.fake.end_turn(self.conv(sid))
        deadline = time.monotonic() + 20
        while not (int(agy._read(d / "state.json").get("turns") or 0) > n
                   and agy._read(d / "state.json").get("status") == "idle"
                   and self.session(sid)["last_hook_at"] != hook_at
                   and self.session(sid)["state"] in ("idle", "parked")):
            assert time.monotonic() < deadline
            time.sleep(0.05)


@pytest.fixture
def w(conn, cli, fake_claude, fake_agy, fake_gh, tmp_path):
    base = make(conn, cli, fake_claude, fake_gh, tmp_path)
    world = AgyWorld(**{k: getattr(base, k) for k in SupWorld.__dataclass_fields__})
    world.fake = fake_agy
    return world


def test_an_agy_order_goes_from_push_to_merged_and_its_sessions_are_cleaned(w, cluster_home):
    w.push("o-1", "--vendor", "agy")
    w.until(lambda: w.order()["state"] == "running" and w.sessions_of("lead") != [])
    lead = w.lead()["session_id"]
    assert w.lead()["vendor"] == "agy"
    first = w.fake.calls("session/prompt")[0]["params"]["prompt"][0]["text"]
    assert "Build the thing in two steps." in first
    meta = w.fake.calls("session/new")[0]["params"]["_meta"]["antigravity"]
    assert "Never run `cluster wait` in a loop" in meta["systemPrompt"]["append"]

    code, t1 = w.as_(lead, "task", "new", "--title", "First", "--brief", "Write a.txt")
    assert code == 0, t1
    t1 = t1["task_id"]
    w.end_turn(lead)
    w.until(lambda: w.sessions_of("worker", t1) != [])
    worker = w.worker(t1)
    assert worker["vendor"] == "agy" and worker["model"] == agy.DEFAULT_MODEL

    w.work(t1, {"a.txt": "a\n"})
    w.until(lambda: w.review_pending() != [] or w.task(t1)["state"] == "integrated")
    w.until(lambda: w.task(t1)["state"] == "integrated")

    # the lead ends its turns, never waits in the background: items wake it at once
    # the row goes `working` when the wake is posted, before the holder's pre-prompt check
    # and its prompt reach agy: the event is agy's second prompt itself
    def prompts() -> list[str]:
        return [c["params"]["prompt"][0]["text"] for c in w.fake.calls("session/prompt")
                if c["params"]["sessionId"] == w.conv(lead)]

    w.until(lambda: w.session(lead)["state"] == "working" and len(prompts()) >= 2)

    code, out = w.as_(lead, "complete", "--summary", "Done.")
    assert code == 0, out
    w.end_turn(lead)
    w.until(lambda: w.order()["state"] == "ready_for_main")
    p = subprocess.run(["gh", "pr", "merge", str(w.order()["main_pr"]), "--repo", REPO,
                        "--merge"], capture_output=True, text=True)
    assert p.returncode == 0, p.stderr
    w.until(lambda: w.order()["state"] == "merged", green=False)
    w.until(lambda: w.order()["cleaned_at"] is not None, green=False)

    cid = w.order()["cluster_id"]
    assert not layout.cluster_dir(cid).exists()
    root = agy.agy_root(cluster_home)
    assert list(root.glob(f"{cid}/s-*")) == []  # every session dir, gemini dir included
    assert w.fake.live() == []
    # the canonical transcripts stay, and count the turns' usage
    kept = list((root / cid / "transcripts").glob("*.jsonl"))
    assert len(kept) >= 3
    lines = [json.loads(x) for x in (root / cid / "transcripts" / f"{lead}.jsonl")
             .read_text().splitlines()]
    assert any(x["type"] == "assistant" for x in lines)
    assert transcript.usage(root / cid / "transcripts" / f"{lead}.jsonl").calls


def test_an_unguarded_tool_call_pauses_the_order(w):
    w.push("o-1", "--vendor", "agy")
    w.until(lambda: w.sessions_of("lead") != [])
    lead = w.lead()["session_id"]
    w.fake.config(skip_permission=True)
    w.fake.tool(w.conv(lead), "run_command", {"CommandLine": "true"})
    deadline = time.monotonic() + 20
    while w.order()["state"] != "paused":
        assert time.monotonic() < deadline, w.order()["state"]
        time.sleep(0.05)
    assert w.order()["reason"] == "agy_unguarded_tool_call"
    assert any(e.get("rule") == "agy_unguarded_tool_call" for e in w.events("guard_refused"))


def _killed(d: Path) -> None:
    """The holder and its agy end with SIGKILL, as a holder killed mid-way would"""
    state = agy._read(d / "state.json")
    for f, pid in ((os.kill, state["pid"]), (os.killpg, state["agy_pgid"])):
        with contextlib.suppress(OSError):
            f(pid, signal.SIGKILL)
    deadline = time.monotonic() + 20
    while agy.alive(d):
        assert time.monotonic() < deadline
        time.sleep(0.05)


def _running_lead(w: AgyWorld) -> str:
    w.push("o-1", "--vendor", "agy")
    w.until(lambda: w.order()["state"] == "running" and w.sessions_of("lead") != [])
    return w.lead()["session_id"]


def test_a_pause_the_holder_recorded_and_did_not_make_is_made_by_the_supervisor(w):
    lead = _running_lead(w)
    d = w.dir(lead)
    _killed(d)
    # killed between the record and the pause: the failure is there, no pause was made
    state = agy._read(d / "state.json")
    state["failure"] = {"code": "agy_unguarded_tool_call", "detail": "run_command: x",
                        "at": time.time(), "holder": state["pid"]}
    agy._write(d / "state.json", state)
    r = w.tick()
    oid = w.order()["order_id"]
    assert r.stages["pauses"] == {oid: {"paused": "agy_unguarded_tool_call", "session": lead}}
    assert w.order()["state"] == "paused" and w.order()["reason"] == "agy_unguarded_tool_call"
    assert any(e.get("rule") == "agy_unguarded_tool_call" and e.get("session_id") == lead
               for e in w.events("guard_refused"))
    assert agy.pending_pause(d) is None  # taken once: a resume is not paused again by it
    assert w.tick().stages["pauses"] == {}


def test_a_pause_left_pending_by_a_busy_store_is_made_by_the_supervisor(w):
    lead = _running_lead(w)
    d = w.dir(lead)
    _killed(d)
    state = agy._read(d / "state.json")
    state["failure"] = {"code": "agy_exited", "detail": "", "at": time.time()}
    state["pause_pending"] = {"code": "agy_hook_missing", "detail": "hook gone",
                              "error": "OperationalError: database is locked"}
    agy._write(d / "state.json", state)
    w.tick()
    assert w.order()["state"] == "paused" and w.order()["reason"] == "agy_hook_missing"


def test_a_holder_that_paused_leaves_nothing_pending(w):
    lead = _running_lead(w)
    w.fake.config(skip_permission=True)
    w.fake.tool(w.conv(lead), "run_command", {"CommandLine": "true"})
    deadline = time.monotonic() + 20
    while agy.alive(w.dir(lead)):
        assert time.monotonic() < deadline
        time.sleep(0.05)
    assert w.order()["state"] == "paused"
    assert agy.pending_pause(w.dir(lead)) is None


def test_an_agy_that_hangs_is_killed_and_the_order_paused(w):
    lead = _running_lead(w)
    w.fake.config(skip_permission=True, hang=True)  # agy ignores SIGTERM and stdin's end
    w.fake.tool(w.conv(lead), "run_command", {"CommandLine": "true"})
    deadline = time.monotonic() + 20
    while w.order()["state"] != "paused" or w.fake.live():
        assert time.monotonic() < deadline, (w.order()["state"], w.fake.live())
        time.sleep(0.05)
    assert w.order()["reason"] == "agy_unguarded_tool_call"


def test_an_agy_lead_that_leaves_its_items_unread_is_woken_less_and_less_often(w):
    """#69 round 1, item 11: no background `cluster wait` on agy, so the supervisor wakes the
    lead for waiting items; a wake that left them unread doubles the wait, from
    `lead_wake_floor_s` up to `lead_unread_s`; reading them starts over"""
    from cluster import db, events, waitverb
    from cluster import supervisor as sv

    floor = sv.Config.lead_wake_floor_s
    lead = _running_lead(w)
    w.end_turn(lead)
    conv = w.conv(lead)

    def wakes() -> int:
        return sum(1 for c in w.fake.calls("session/prompt")
                   if c["params"]["sessionId"] == conv
                   and sv.LEAD_ITEMS in c["params"]["prompt"][0]["text"])

    def woken(n: int) -> bool:
        """The wake reaches the fake through the holder's inbox: wait for it, in real time"""
        deadline = time.monotonic() + 20
        while wakes() < n and time.monotonic() < deadline:
            time.sleep(0.05)
        return wakes() == n

    def turn_ended_now() -> None:
        with db.write(w.conn):
            w.conn.execute("UPDATE sessions SET last_turn_at = ?, events_after_at = NULL"
                           " WHERE session_id = ?", (w.now, lead))

    # the lead has read everything before this item: its cursor is set, not taken from its
    # `created_at`. The test's clock runs ahead of real time, so a fresh cursor (the last event
    # stamped before the session's creation) can pass an item made later (CI shard 1)
    with db.write(w.conn):
        item = events.append_for_order(w.conn, "integrated", w.order()["order_id"],
                                       task_id="t-x", pr=7)
        w.conn.execute("UPDATE sessions SET events_after = ? WHERE session_id = ?",
                       (item - 1, lead))
    turn_ended_now()
    seen = wakes()
    for n in range(3):  # waits of floor, 2 floor, 4 floor
        wait = floor * 2 ** n
        w.tick(advance=wait - 2)
        assert wakes() == seen, n  # not yet
        w.tick(advance=3)
        assert woken(seen + 1), n
        seen += 1
        w.end_turn(lead)  # the lead ends the turn without reading its items
        turn_ended_now()
    # the lead reads them: nothing is waiting, no wake; a new item waits `floor` again
    waitverb.collect(w.conn, lead, w.now)
    w.tick(advance=floor * 10)
    assert wakes() == seen
    with db.write(w.conn):
        events.append_for_order(w.conn, "integrated", w.order()["order_id"], task_id="t-y",
                                pr=8)
    turn_ended_now()
    w.tick(advance=floor + 1)
    assert woken(seen + 1)


@pytest.mark.parametrize("before", ["terminal", "paused_by_client", "replayed",
                                    "replayed_then_resumed"])
def test_a_pending_pause_that_changes_nothing_adds_no_event(w, before):
    """#69 round 3, N2: the `pauses` stage writes `guard_refused` only with a pause it made:
    not for a terminal order, not for one already paused for good, and not again for a pause
    the holder made before it was killed (no `pause_done`): one event per pause"""
    from cluster import commands_apply as capply
    from cluster import db, events
    from cluster.orders import order_row

    lead = _running_lead(w)
    d = w.dir(lead)
    _killed(d)
    oid = w.order()["order_id"]
    code = "agy_unguarded_tool_call"
    state = agy._read(d / "state.json")
    state["failure"] = {"code": code, "detail": "run_command: x", "at": time.time(),
                        "holder": state["pid"]}
    with db.write(w.conn):
        if before == "terminal":
            w.conn.execute("UPDATE orders SET state = 'cancelled' WHERE order_id = ?", (oid,))
        elif before == "paused_by_client":
            capply.pause_order(w.conn, order_row(w.conn, oid), "client", w.now)
        else:  # what the holder did before it was killed: its event names the failure
            assert capply.pause_for_good(w.conn, order_row(w.conn, oid), code, w.now)
            events.append_for_order(w.conn, "guard_refused", oid, session_id=lead, rule=code,
                                    tool=None, detail="run_command: x",
                                    failure_id=agy.failure_id(state["failure"]))
            if before == "replayed_then_resumed":  # the client resumed before the tick
                capply.resume_order(w.conn, order_row(w.conn, oid), "client", w.now)
    agy._write(d / "state.json", state)
    seen = len(w.events("guard_refused"))
    assert w.tick().stages["pauses"] == {}
    assert len(w.events("guard_refused")) == seen
    assert agy.pending_pause(d) is None  # taken: not looked at again
    want = {"terminal": ("cancelled", None), "paused_by_client": ("paused", "client"),
            "replayed": ("paused", code), "replayed_then_resumed": ("running", None)}[before]
    assert w.order()["state"] == want[0]
    if want[1] is not None:
        assert w.order()["reason"] == want[1]


# -- the self-test verdict: read before a start, the test itself never inside one


def test_an_agy_version_that_failed_the_self_test_pauses_the_order_before_any_start(
        w, cluster_home):
    from cluster.vendors import agy_selftest

    w.fake.config(version="9.9.3")
    agy._write(agy_selftest.cache_file(cluster_home, "9.9.3"),
               {"version": "9.9.3", "passed": False, "detail": "no hook", "at": time.time()})
    w.push("o-1", "--vendor", "agy")
    # a `starting` order is held in place (`commands_apply.pause_order`)
    w.until(lambda: capply.pause_reason(w.conn, w.order()) == "agy_unverified")
    assert w.order()["state"] == "starting"
    ev = [e for e in w.events("guard_refused") if e.get("rule") == "agy_unverified"]
    assert len(ev) == 1 and "no hook" in ev[0]["detail"]
    assert w.sessions_of("lead") == [] and w.fake.calls("initialize") == []
    w.tick()
    assert len([e for e in w.events("guard_refused") if e.get("rule") == "agy_unverified"]) == 1


def test_an_agy_order_waits_for_the_self_test_started_in_the_background(w, cluster_home,
                                                                       monkeypatch):
    from cluster.vendors import agy_selftest

    launched: list[Path] = []
    monkeypatch.setattr(agy_selftest, "launch", lambda env, home: launched.append(home) or True)
    w.fake.config(version="9.9.4")  # no verdict yet
    w.push("o-1", "--vendor", "agy")
    for _ in range(3):
        w.tick()
    assert w.order()["state"] == "starting" and launched
    assert w.sessions_of("lead") == [] and w.fake.calls("initialize") == []
    agy._write(agy_selftest.cache_file(cluster_home, "9.9.4"),
               {"version": "9.9.4", "passed": True, "at": time.time()})
    w.until(lambda: w.order()["state"] == "running" and w.sessions_of("lead") != [])
