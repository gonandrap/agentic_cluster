"""An order on `--vendor agy` driven by the supervisor on the fake ACP `agy` (real git, the fake
`gh`, the real holders and hooks): push to merged, the lead woken instead of waiting in the
background, and the cleanup removing every agy session directory it owns"""

import contextlib
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from gitfix import commit_to
from supfix import (
    DEFAULT,
    FAKES,
    REPO,
    SupWorld,
    cluster_bin_for_test,
    hermetic_path,
    make,
)

from cluster import adapter, db, events, layout, machines, refusals, transcript
from cluster import commands_apply as capply
from cluster.adapter import Runtime
from cluster.orders import order_row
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
def w(conn, cli, fake_claude, fake_agy, fake_gh, tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", hermetic_path())
    base = make(conn, cli, fake_claude, fake_gh, tmp_path,
                rt=Runtime(cluster_bin=cluster_bin_for_test(tmp_path)))
    world = AgyWorld(**{k: getattr(base, k) for k in SupWorld.__dataclass_fields__})
    world.fake = fake_agy
    return world


def test_agy_supervisor_fixture_is_hermetic_against_host_path(w):
    """Issue #173 Section E: agy supervisor tests do not depend on host PATH."""
    entries = os.environ["PATH"].split(os.pathsep)
    assert entries[0] == str(FAKES)
    assert str(Path(sys.executable).parent) in entries
    assert "/usr/bin" in entries and "/bin" in entries
    for name in ("agy", "claude", "gh"):
        found = shutil.which(name)
        assert found is not None and Path(found).parent == FAKES, (name, found)
    assert os.path.isabs(w.sup.rt.cluster_bin)
    assert Path(w.sup.rt.cluster_bin).parent in (Path(sys.executable).parent, w.tmp)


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


def _intercept_selftest(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Run the real `agy_selftest.launch` (its lock, `launched.json` and `_due`), recording the
    detached self-test `Popen` instead of spawning one"""
    launched: list[list[str]] = []
    real_popen = subprocess.Popen

    def fake_popen(cmd: Any, *args: Any, **kwargs: Any) -> Any:
        if isinstance(cmd, list) and cmd[1:3] == ["-m", "cluster.vendors.agy_selftest"]:
            launched.append(list(cmd))
            return None
        return real_popen(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    return launched


@pytest.mark.parametrize("verdict", ["passed", "failed", "inconclusive_give_up"])
def test_a_running_order_whose_verdict_went_missing_waits_for_the_self_test(
        w, cluster_home, monkeypatch, verdict):
    """A guard change (`cluster upgrade`) or an agy update leaves a running order without a
    kept verdict: its next holder start finds none and pauses it (`agy_unverified`). The
    supervisor starts the self-test in the background once (`agy_selftest.launch`) and the
    order waits (`agy_verifying`): a pass resumes it automatically; a failure or
    `INCONCLUSIVE_RUNS` inconclusive runs in a row pauses it for good (`agy_unverified`),
    naming why, and `cluster resume` retries once due"""
    from cluster.vendors import agy_selftest

    launched = _intercept_selftest(monkeypatch)
    w.sup.config.restart_window = 0
    lead = _running_lead(w)
    kept = agy_selftest.cache_file(cluster_home, agy.VERIFIED_VERSION)
    passed = kept.read_text()
    # another guard hash: the verdict kept under the old one is not this guard's
    kept.unlink()
    _killed(w.dir(lead))  # agy ended: the lead's next start is a new holder
    initialized = len(w.fake.calls("initialize"))
    w.until(lambda: capply.pause_reason(w.conn, w.order()) == "agy_verifying")
    assert w.order()["state"] == "paused" and len(launched) == 1
    [cluster_view] = w.cli("status")[1]["projects"]["p"]["clusters"]
    assert cluster_view["pause"]["reason"] == "agy_verifying"
    assert cluster_view["pause"]["lifted_by"] == "cluster"
    for _ in range(3):
        w.tick()
    # nothing started while the verdict is to come, and no duplicate self-test launched
    assert capply.pause_reason(w.conn, w.order()) == "agy_verifying"
    assert len(launched) == 1 and len(w.fake.calls("initialize")) == initialized
    if verdict == "passed":
        prompts_before = len([c for c in w.fake.calls("session/prompt")
                              if c["params"]["sessionId"] == w.conv(lead)])
        kept.write_text(passed)
        w.until(lambda: w.order()["state"] == "running"
                and len(w.fake.calls("initialize")) > initialized)
        assert w.session(lead)["stopped_at"] is None
        assert any(e.get("reason") == "agy_verified" for e in w.events("cluster_state"))
        for _ in range(2):
            r = w.tick()
            assert r.stages["unpause"] == {}
        prompts_after = [c for c in w.fake.calls("session/prompt")
                         if c["params"]["sessionId"] == w.conv(lead)]
        assert len(prompts_after) == prompts_before + 1
        return
    if verdict == "inconclusive_give_up":
        launched_file = agy_selftest.selftest_dir(cluster_home) / "launched.json"
        launched_file.unlink(missing_ok=True)
        # under `INCONCLUSIVE_RUNS` and before `INCONCLUSIVE_RETRY_S`: keeps waiting, no launch
        agy._write(kept, {"version": agy.VERIFIED_VERSION, "passed": False,
                          "inconclusive": True, "runs": agy_selftest.INCONCLUSIVE_RUNS - 1,
                          "detail": "no quota", "at": time.time()})
        w.tick()
        assert capply.pause_reason(w.conn, w.order()) == "agy_verifying" and len(launched) == 1
        # `INCONCLUSIVE_RUNS` in a row: treated as a failure (`agy_unverified`)
        agy._write(kept, {"version": agy.VERIFIED_VERSION, "passed": False,
                          "inconclusive": True, "runs": agy_selftest.INCONCLUSIVE_RUNS,
                          "detail": "no quota", "at": time.time()})
        w.until(lambda: capply.pause_reason(w.conn, w.order()) == "agy_unverified")
        ev = [e for e in w.events("guard_refused") if e.get("rule") == "agy_unverified"]
        assert ev and "inconclusive 3 times in a row" in ev[-1]["detail"]
        assert "no quota" in ev[-1]["detail"]
        return
    agy._write(kept, {"version": agy.VERIFIED_VERSION, "passed": False,
                      "detail": "no hook", "at": time.time()})
    w.until(lambda: capply.pause_reason(w.conn, w.order()) == "agy_unverified")
    [cluster_view] = w.cli("status")[1]["projects"]["p"]["clusters"]
    assert cluster_view["pause"]["lifted_by"] == "resume"
    ev = [e for e in w.events("guard_refused") if e.get("rule") == "agy_unverified"]
    assert ev and "no hook" in ev[-1]["detail"]
    # even once `RETRY_S` passes, nothing runs or launches while paused for good
    (agy_selftest.selftest_dir(cluster_home) / "launched.json").unlink(missing_ok=True)
    agy._write(kept, {"version": agy.VERIFIED_VERSION, "passed": False, "detail": "no hook",
                      "at": time.time() - agy_selftest.RETRY_S - 1})
    seen, starts = len(launched), len(w.fake.calls("initialize"))
    for _ in range(3):
        w.tick()
    assert w.order()["state"] == "paused"
    assert capply.pause_reason(w.conn, w.order()) == "agy_unverified"
    assert len(launched) == seen and len(w.fake.calls("initialize")) == starts
    # `cluster resume` retries: the next holder start finds the retry due, waits, then runs
    w.client("resume", "o-1")
    w.until(lambda: capply.pause_reason(w.conn, w.order()) == "agy_verifying")
    assert len(launched) == seen + 1
    kept.write_text(passed)
    w.until(lambda: w.order()["state"] == "running"
            and len(w.fake.calls("initialize")) > starts)


def test_missing_verdict_at_worker_spawn_spends_no_respawn_and_resumes_on_fast_verdict(
        w, cluster_home, monkeypatch):
    """A worker spawn that hits a missing verdict burns no `worker_respawns` (even with 0
    allowed), and if the verdict lands before the supervisor's next tick (`_was_pending`), the
    order still resumes and starts the worker fresh"""
    from cluster.vendors import agy_selftest

    _intercept_selftest(monkeypatch)
    w.sup.config.worker_respawns = 0
    lead = _running_lead(w)
    code, t1 = w.as_(lead, "task", "new", "--title", "First", "--brief", "Write a.txt")
    assert code == 0, t1
    tid = t1["task_id"]
    w.end_turn(lead)
    kept = agy_selftest.cache_file(cluster_home, agy.VERIFIED_VERSION)
    passed = kept.read_text()
    kept.unlink()
    w.tick()  # worker spawn meets the missing verdict and pauses `o-1` (`agy_unverified`)
    assert w.order()["state"] == "paused" and w.order()["reason"] == "agy_unverified"
    # another order's background self-test finishes before the next tick looks at `o-1`
    kept.write_text(passed)
    w.until(lambda: w.order()["state"] == "running" and w.sessions_of("worker", tid) != []
            and any(s["state"] in ("spawning", "working")
                    for s in w.sessions_of("worker", tid)))
    assert w.task(tid)["state"] == "running"
    assert (w.meta(f"supervisor/{tid}/respawns") or {"count": 0})["count"] == 0
    worker = w.worker(tid)["session_id"]
    first_prompt = next(c["params"]["prompt"][0]["text"] for c in w.fake.calls("session/prompt")
                        if c["params"]["sessionId"] == w.conv(worker))
    assert "Write a.txt" in first_prompt and "was lost" not in first_prompt


def test_holder_initialize_failure_with_passing_verdict_stays_paused_for_good(
        w, monkeypatch):
    """An `initialize` gate failure (`loadSession` missing) when the cached verdict is `passed`
    was not waiting on a self-test: it stays paused for good (`agy_unverified`)"""
    launched = _intercept_selftest(monkeypatch)
    w.sup.config.restart_window = 0
    lead = _running_lead(w)
    w.fake.config(no_load_session=True)
    _killed(w.dir(lead))
    w.until(lambda: w.order()["state"] == "paused")
    assert capply.pause_reason(w.conn, w.order()) == "agy_unverified"
    for _ in range(3):
        w.tick()
    assert w.order()["state"] == "paused"
    assert capply.pause_reason(w.conn, w.order()) == "agy_unverified"
    assert launched == []


def test_client_pause_over_agy_verifying_stays_paused_when_verdict_arrives(
        w, cluster_home, monkeypatch):
    from cluster.vendors import agy_selftest

    _intercept_selftest(monkeypatch)
    w.sup.config.restart_window = 0
    lead = _running_lead(w)
    kept = agy_selftest.cache_file(cluster_home, agy.VERIFIED_VERSION)
    passed = kept.read_text()
    kept.unlink()
    _killed(w.dir(lead))
    w.until(lambda: capply.pause_reason(w.conn, w.order()) == "agy_verifying")
    w.client("pause", "o-1")
    w.tick()
    assert capply.pause_reason(w.conn, w.order()) == "client_pause"
    kept.write_text(passed)
    for _ in range(3):
        w.tick()
    assert w.order()["state"] == "paused"
    assert capply.pause_reason(w.conn, w.order()) == "client_pause"


@pytest.mark.parametrize("how", ["queued_before_holder_pause", "after_holder_pause",
                                 "stop_all_after_holder_pause"])
def test_client_pause_and_stop_all_beat_uninspected_pending_agy_unverified(
        w, cluster_home, monkeypatch, how):
    """Before `stage_verification` inspects a holder's pending `agy_unverified` pause, a queued
    `cluster pause`, a `cluster pause` recorded right after the holder paused, and `supervisor
    stop-all` all take the pause over (`client_pause` / `client_stop`), so a passing self-test
    never auto-resumes the order"""
    from cluster import sessions
    from cluster.vendors import agy_selftest

    _intercept_selftest(monkeypatch)
    w.sup.config.restart_window = 0
    lead = _running_lead(w)
    kept = agy_selftest.cache_file(cluster_home, agy.VERIFIED_VERSION)
    passed = kept.read_text()
    if how == "queued_before_holder_pause":
        w.client("pause", "o-1")  # recorded while `running`, applied in stage 1 next tick
        kept.unlink()
        _killed(w.dir(lead))
        with pytest.raises(sessions.StartFailed):
            sessions.resume(w.conn, lead, "continue")
        assert w.order()["state"] == "paused" and w.order()["reason"] == "agy_unverified"
        w.tick()
        want = "client_pause"
    else:
        code, t1 = w.as_(lead, "task", "new", "--title", "First", "--brief", "Write a.txt")
        assert code == 0, t1
        w.end_turn(lead)
        kept.unlink()
        w.tick()  # stage 22 (`tasks`) pauses `o-1` with uninspected pending `agy_unverified`
        assert w.order()["state"] == "paused" and w.order()["reason"] == "agy_unverified"
        [cluster_view] = w.cli("status")[1]["projects"]["p"]["clusters"]
        assert cluster_view["pause"]["lifted_by"] == "cluster"
        if how == "after_holder_pause":
            w.client("pause", "o-1")
            w.tick()
            want = "client_pause"
        else:
            code, out = w.cli("supervisor", "stop-all", "--order", "o-1")
            assert code == 0 and out["paused"] == ["o-1"], out
            want = "client_stop"
    assert capply.pause_reason(w.conn, w.order()) == want
    kept.write_text(passed)
    for _ in range(3):
        w.tick()
    assert w.order()["state"] == "paused"
    assert capply.pause_reason(w.conn, w.order()) == want


@pytest.mark.parametrize("second", ["agy_unguarded_tool_call", "non_pending_agy_unverified"])
def test_security_pause_overwrites_uninspected_pending_agy_unverified(
        w, cluster_home, monkeypatch, second):
    """A session hitting a `PAUSING` violation (`agy_unguarded_tool_call`, or a broken-gate
    `agy_unverified` like `initialize` missing `loadSession`) after another session's holder
    paused the order with uninspected pending `agy_unverified` overwrites the pause, records
    `guard_refused`, and stays paused for good"""
    from cluster import sessions
    from cluster.vendors import agy_selftest

    launched = _intercept_selftest(monkeypatch)
    lead = _running_lead(w)
    code, t1 = w.as_(lead, "task", "new", "--title", "First", "--brief", "Write a.txt")
    assert code == 0, t1
    tid = t1["task_id"]
    w.end_turn(lead)
    w.until(lambda: w.sessions_of("worker", tid) != [])
    worker = w.worker(tid)["session_id"]
    kept = agy_selftest.cache_file(cluster_home, agy.VERIFIED_VERSION)
    passed = kept.read_text()
    kept.unlink()
    _killed(w.dir(lead))
    with pytest.raises(sessions.StartFailed):
        sessions.resume(w.conn, lead, "continue")
    assert w.order()["state"] == "paused" and w.order()["reason"] == "agy_unverified"
    if second == "agy_unguarded_tool_call":
        w.fake.config(skip_permission=True)
        w.fake.tool(w.conv(worker), "run_command", {"CommandLine": "true"})
        deadline = time.monotonic() + 20
        while agy.alive(w.dir(worker)):
            assert time.monotonic() < deadline
            time.sleep(0.05)
        w.fake.config(skip_permission=False)
        want = "agy_unguarded_tool_call"
        assert any(e.get("rule") == want for e in w.events("guard_refused"))
        kept.write_text(passed)
    else:
        kept.write_text(passed)
        w.fake.config(no_load_session=True)
        _killed(w.dir(worker))
        with pytest.raises(sessions.StartFailed):
            sessions.resume(w.conn, worker, "continue")
        w.fake.config(no_load_session=False)
        want = "agy_unverified"
        ev = [e for e in w.events("guard_refused") if e.get("rule") == want]
        assert "loadSession" in ev[-1]["detail"]
        kept.unlink()  # even with the verdict missing again, the broken-gate pause holds
    assert capply.pause_reason(w.conn, w.order()) == want
    for _ in range(3):
        w.tick()
    assert w.order()["state"] == "paused"
    assert capply.pause_reason(w.conn, w.order()) == want
    assert launched == []


def test_reopen_refreshes_agy_branch_and_finishing_hold_verifies(
        w, cluster_home, monkeypatch, tmp_path):
    """A reopened `agy` task writes the new `-r1` branch into `launch.json` (stopping any live
    resting holder first), and an order held in place in `finishing` moves `agy_unverified ->
    agy_verifying -> lifted` when a `main_sync` spawn meets a missing verdict"""
    from gitfix import git

    from cluster.vendors import agy_selftest

    launched = _intercept_selftest(monkeypatch)
    lead = _running_lead(w)
    code, t1 = w.as_(lead, "task", "new", "--title", "First", "--brief", "Write a.txt")
    assert code == 0, t1
    tid = t1["task_id"]
    w.end_turn(lead)
    w.until(lambda: w.sessions_of("worker", tid) != [])
    worker = w.worker(tid)["session_id"]
    w.work(tid, {"a.txt": "cluster\n"})
    w.until(lambda: w.review_pending() != [] or w.task(tid)["state"] == "integrated")
    w.until(lambda: w.task(tid)["state"] == "integrated")
    w.until(lambda: w.session(lead)["state"] == "working")

    code, out = w.as_(lead, "task", "reopen", tid, "--text", "Also add b.txt")
    assert code == 0, out
    reopen_branch = out["branch"]
    assert reopen_branch.endswith(f"/{tid}-r1")
    w.end_turn(lead)
    w.until(lambda: w.session(worker)["state"] == "working")
    assert agy._read(w.dir(worker) / "launch.json")["branch"] == reopen_branch
    hooks_text = (agy.gemini_dir(w.dir(worker)) / "config" / "hooks.json").read_text()
    assert reopen_branch in hooks_text

    w.work(tid, {"b.txt": "b\n"})
    w.until(lambda: w.review_pending() != [] or w.task(tid)["state"] == "integrated")
    w.until(lambda: w.task(tid)["state"] == "integrated")
    w.until(lambda: w.session(lead)["state"] == "working")
    code, out = w.as_(lead, "complete", "--summary", "Done.")
    assert code == 0, out
    w.end_turn(lead)
    w.until(lambda: w.order()["state"] == "finishing", green=False)
    # push a conflicting commit on `trunk` while `o-1` is in `finishing` so `mainsync` spawns a
    # `main_sync` integrator while the verdict is missing
    other = tmp_path / "other"
    git("clone", "-q", str(w.bare), str(other))
    (other / "a.txt").write_text("trunk-conflict\n")
    git("add", "a.txt", cwd=other)
    git("commit", "-q", "-m", "conflict on a.txt", cwd=other)
    git("push", "-q", "origin", "HEAD:refs/heads/trunk", cwd=other)
    w.client("sync", "o-1")
    kept = agy_selftest.cache_file(cluster_home, agy.VERIFIED_VERSION)
    passed = kept.read_text()
    kept.unlink()
    w.until(lambda: capply.pause_reason(w.conn, w.order()) == "agy_verifying", green=False)
    assert w.order()["state"] == "finishing"
    assert capply.hold(w.conn, "o-1") is not None
    [cluster_view] = w.cli("status")[1]["projects"]["p"]["clusters"]
    assert cluster_view["pause"]["held_in_place"] is True
    assert cluster_view["pause"]["lifted_by"] == "cluster"
    assert len(launched) == 1
    kept.write_text(passed)
    w.until(lambda: capply.hold(w.conn, "o-1") is None
            and w.sessions_of("integrator") != [], green=False)
    assert w.order()["state"] == "finishing"


def test_failed_subcluster_verdict_pauses_only_subcluster_agy_orders(w, cluster_home):
    """S10 isolation invariant (AC 5): A failed subcluster self-test verdict pauses an
    `allow_subcluster=True` agy order with `agy_subcluster_unverified` before any start, while
    a single-session (`allow_subcluster=False`) agy order still starts and runs unaffected."""
    from cluster.vendors import agy_selftest

    sub_cache = agy_selftest.cache_file(cluster_home, agy.VERIFIED_VERSION, subcluster=True)
    agy._write(sub_cache, {"version": agy.VERIFIED_VERSION, "passed": False,
                           "detail": "invoke_subagent missed gate 2", "at": time.time()})

    w.push("o-sub", "--vendor", "agy", "--role-subcluster", "worker=true")
    w.push("o-single", "--vendor", "agy")

    w.until(lambda: capply.pause_reason(w.conn, w.order("o-sub")) == "agy_subcluster_unverified"
            and w.order("o-single")["state"] == "running"
            and w.sessions_of("lead", oid="o-single") != [])

    assert w.order("o-sub")["state"] == "starting"
    assert w.sessions_of("lead", oid="o-sub") == []
    ev = [e for e in w.events("guard_refused", "o-sub")
          if e.get("rule") == "agy_subcluster_unverified"]
    assert len(ev) == 1 and "invoke_subagent missed gate 2" in ev[0]["detail"]
    assert w.order("o-single")["state"] == "running"
    assert capply.pause_reason(w.conn, w.order("o-single")) is None


def test_subcluster_agy_order_waits_for_background_subcluster_probe_and_starts(
        w, cluster_home, monkeypatch):
    """An `allow_subcluster=True` agy order whose base verdict passed and subcluster verdict is
    missing launches `--subcluster` in the background, waits, and starts once it passes."""
    from cluster.vendors import agy_selftest

    launched = _intercept_selftest(monkeypatch)
    sub_cache = agy_selftest.cache_file(cluster_home, agy.VERIFIED_VERSION, subcluster=True)
    sub_cache.unlink()

    w.push("o-sub", "--vendor", "agy", "--role-subcluster", "worker=true")
    for _ in range(3):
        w.tick()
    assert w.order("o-sub")["state"] == "starting"
    assert w.sessions_of("lead", oid="o-sub") == []
    assert len(launched) == 1 and "--subcluster" in launched[0]

    agy._write(sub_cache, {"version": agy.VERIFIED_VERSION, "passed": True, "at": time.time()})
    w.until(lambda: w.order("o-sub")["state"] == "running"
            and w.sessions_of("lead", oid="o-sub") != [])


# -- a start refusal no resume clears (issue #163, item 4)


def _tracking_an_agy_skill(w: AgyWorld) -> None:
    """The repository tracks one of agy's own roots at its top level, which agy would load:
    the holder refuses every tree of it (`vendor_files_in_tree`). The push check that
    refuses it first (`pushtree`) is skipped here: the suite's repository source cannot be
    fetched. Another vendor's root would not do: agy trees hide those (`sparse`)"""
    commit_to(w.bare, DEFAULT, ".agents/skills/x/SKILL.md", "---\nname: x\n---\n")


def test_a_start_refused_for_good_fails_the_order_after_one_lost_lead(w):
    _tracking_an_agy_skill(w)
    w.push("o-1", "--vendor", "agy")
    w.until(lambda: w.order()["state"] == "failed", green=False)
    o = w.order()
    assert o["reason"] == refusals.REASON
    [lead] = w.sessions_of("lead")  # exactly one lead, lost with the vendor's rule
    assert lead["state"] == "lost"
    assert adapter.lost_reason(w.conn, lead["session_id"]) == "vendor_files_in_tree"
    assert w.fake.calls("initialize") == []  # refused before agy ever ran
    [failed] = [e for e in w.events("cluster_state") if e.get("to") == "failed"]
    assert failed["rule"] == "vendor_files_in_tree" and failed["final"] is True
    assert ".agents" in failed["detail"] and failed["hint"] == refusals.HINT
    # the client sees the rule and the message as final
    code, st = w.cli("status", "--order", "o-1", "--json")
    assert code == 0, st
    [c] = st["projects"]["p"]["clusters"]
    assert c["state"] == "failed" and c["reason"] == refusals.REASON
    assert c["refused"]["rule"] == "vendor_files_in_tree" and c["refused"]["final"] is True
    assert ".agents" in c["refused"]["detail"]
    # a resume spawns nothing: it reports the final reason instead
    code, out = w.cli("resume", "o-1", "--command-id", "c-resume", "--json")
    assert code != 0 and out["error"] == refusals.REASON, out
    assert out["rule"] == "vendor_files_in_tree" and ".agents" in out["detail"]
    assert out["final"] is True
    for _ in range(3):
        w.tick()
    assert len(w.sessions_of("lead")) == 1 and w.order()["state"] == "failed"


def test_an_order_held_by_such_a_refusal_before_the_check_fails_on_resume(w):
    """An order held at `starting` by the refusal from before it failed orders (the loop of
    issue #163): its resume fails it with the final reason and starts nothing"""
    w.push("o-1", "--vendor", "agy")
    with db.write(w.conn):
        o = order_row(w.conn, "o-1")
        if o["state"] == "held":
            o = machines.move_order(w.conn, "o-1", "held", "starting", reason="released")
        capply.pause_order(w.conn, o, "vendor_files_in_tree", w.now)
        events.append_for_order(w.conn, "guard_refused", "o-1", rule="vendor_files_in_tree",
                                detail="agy would load ['/c/.claude/skills']", tool=None,
                                session_id=None, failure_id=None)
    w.tick()
    assert w.order()["state"] == "starting" and w.sessions_of("lead") == []
    w.client("resume", "o-1")
    w.tick()
    o = w.order()
    assert (o["state"], o["reason"]) == ("failed", refusals.REASON)
    rec = refusals.get(w.conn, "o-1")
    assert rec is not None and rec["detail"] == "agy would load ['/c/.claude/skills']"
    for _ in range(2):
        w.tick()
    assert w.sessions_of("lead") == []
