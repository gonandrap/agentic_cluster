"""Regression tests for `agy_tool_call_reused` races around `turn_recovery` `session/cancel`
and async/late tool call notifications, verifying race immunity and fail-closed reuse checks."""

import json
import os
import queue
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from cluster import guards
from cluster.vendors import agy, agy_holder

CID, TASK, SID = "k-0123abcd", "t-1", "s-76172fa2"


class _FakeAcp:
    """In-process ACP stand-in capturing holder traffic."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.inbox: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self.n = 0

    def send(self, obj: dict[str, Any]) -> None:
        self.sent.append(obj)

    def request(self, method: str, params: dict[str, Any]) -> int:
        self.n += 1
        self.sent.append({"id": self.n, "method": method, "params": params})
        return self.n


def _spec(cluster_home: Path) -> dict[str, Any]:
    user_home = os.environ["HOME"]
    branch = f"work/{CID}/{TASK}"
    ctx = guards.context(agy.identity_env(str(cluster_home), SID, "worker", branch, user_home))
    return {
        "vendor": "agy",
        "role": "worker",
        "session_id": SID,
        "cluster_id": CID,
        "cluster_home": str(cluster_home),
        "user_home": user_home,
        "branch": branch,
        "cwd": ctx.own[0],
        "cluster_bin": "cluster",
        "model": "gemini-3.8-flash",
        "effort": "low",
        "system_prompt": "ROLE-PROMPT-MARK",
        "dir": str(agy.session_dir(cluster_home, CID, SID)),
        "transcript": str(agy.transcript_path(cluster_home, CID, SID)),
        "turn_silence_s": 600.0,
        "turn_tool_silence_s": 3600.0,
    }


def _make_holder(cluster_home: Path, tmp_path: Path) -> tuple[Any, list[tuple[str, str]]]:
    """In-process Holder with real `check()`, real `hooks.log`, and captured failures."""
    d = tmp_path / "s"
    d.mkdir(parents=True, exist_ok=True)
    s = _spec(cluster_home)
    (Path(s["cwd"]) / ".git").mkdir(parents=True, exist_ok=True)
    agy._write(d / "launch.json", s)
    h: Any = agy_holder.Holder(d)
    h.sid = "conv-1"
    h.acp = _FakeAcp()
    h.hooks = []
    h.hook = lambda event, extra: h.hooks.append(event) or ""
    h.consistency = lambda: None
    h.consistent = lambda: None
    h.post_tool = lambda u: None
    failed: list[tuple[str, str]] = []
    h.fail = lambda code, detail: failed.append((code, detail))
    h.turn_no = 1
    h.turn = {"tools": {}, "text": [], "usage": {}, "failure": None, "no": 1}
    h.hooks_mark[1] = 0
    h.pending = {99}
    h.heard = time.monotonic()
    return h, failed


def _allow_in_flight(h: Any, tid: str, name: str = "run_command",
                     *, with_hook: bool = True) -> None:
    """Start an allowed tool call in the current turn (left `in_progress`)."""
    if with_hook:
        with open(h.d / "hooks.log", "a") as f:
            f.write(f"{tid}\t{name}\tforce_ask\n")
    h.on_update({"sessionUpdate": "tool_call", "toolCallId": tid, "name": name,
                 "rawInput": {"CommandLine": "sleep 60"}, "status": "in_progress"})
    h.allowed.add((h.turn_no, tid, name))


def _trigger_cancel(h: Any, quiet_s: float = 3700.0) -> None:
    h.heard = time.monotonic() - quiet_s
    h.watch()
    assert h.cancel_at is not None


def _finish_prompt(h: Any, reason: str = "cancelled") -> None:
    pid = next(iter(h.pending))
    h.on_prompt_done({"id": pid, "result": {"stopReason": reason, "usage": {"inputTokens": 1}}})


def _perm_request(tid: str, name: str = "run_command", req_id: str = "perm-1") -> dict[str, Any]:
    return {
        "id": req_id,
        "method": "session/request_permission",
        "params": {
            "toolCall": {"toolCallId": tid, "name": name, "rawInput": {"CommandLine": "true"}},
            "options": [{"optionId": "allow", "kind": "allow_once"},
                        {"optionId": "deny", "kind": "reject_once"}],
        },
    }


# -- in-process cancel-race regressions


@pytest.mark.parametrize("status", ["completed", "failed", "cancelled"])
@pytest.mark.parametrize("omit_name", [False, True])
def test_late_update_in_continuation_turn_does_not_fail_reused(
        cluster_home, tmp_path, status, omit_name):
    """An in-flight `run_command` cancelled by `turn_recovery` followed by a late
    `tool_call_update` (`completed`/`failed`/`cancelled`, with or without `name`) after the
    continuation turn starts is checked against its own turn and never raises
    `agy_tool_call_reused`."""
    h, failed = _make_holder(cluster_home, tmp_path)
    tid = "call_656437097344965259"
    _allow_in_flight(h, tid)
    _trigger_cancel(h)
    _finish_prompt(h, "cancelled")
    assert h.turn_no == 2 and h.turn

    update: dict[str, Any] = {
        "sessionUpdate": "tool_call_update",
        "toolCallId": tid,
        "status": status,
        "rawOutput": {"output": "", "exit_code": 0 if status == "completed" else -9},
    }
    if not omit_name:
        update["name"] = "run_command"
    h.on_update(update)

    assert failed == []
    assert tid not in h.turn["tools"]
    _finish_prompt(h, "end_turn")
    assert failed == []


@pytest.mark.parametrize("first_status,first_raw,second_status,second_raw", [
    ("cancelled", "cancelled", "failed", {"output": "", "exit_code": -9}),
    ("failed", "aborted by cancel", "failed", {"output": "", "exit_code": -9}),
    ("failed", {"output": "", "exit_code": -9}, "cancelled", "cancelled"),
    ("failed", {"output": "", "exit_code": -9}, "failed", {"output": "", "exit_code": -9}),
])
def test_cancel_update_before_end_turn_plus_late_teardown_in_continuation_turn(
        cluster_home, tmp_path, first_status, first_raw, second_status, second_raw):
    """If agy emits an abort/failure `tool_call_update` right after `session/cancel` (before
    `end_turn`) and a follow-up teardown/exit `tool_call_update` after the continuation turn
    starts, neither triggers `agy_tool_call_reused`."""
    h, failed = _make_holder(cluster_home, tmp_path)
    tid = "call_656437097344965259"
    _allow_in_flight(h, tid)
    _trigger_cancel(h)

    # First update arrives while turn 1 is still cancelling (before prompt response)
    h.on_update({"sessionUpdate": "tool_call_update", "toolCallId": tid,
                 "name": "run_command", "status": first_status, "rawOutput": first_raw})
    assert failed == []

    # Turn 1 finishes `cancelled` and immediately prompts continuation (turn 2)
    _finish_prompt(h, "cancelled")
    assert h.turn_no == 2 and h.turn

    # Second update arrives 50ms later during turn 2
    h.on_update({"sessionUpdate": "tool_call_update", "toolCallId": tid,
                 "name": "run_command", "status": second_status, "rawOutput": second_raw})
    assert failed == []
    assert tid not in h.turn["tools"]
    _finish_prompt(h, "end_turn")
    assert failed == []


def test_two_cancel_teardown_updates_both_after_end_turn_proceed_cleanly(cluster_home, tmp_path):
    """If agy answers `cancelled` first and then emits a `cancelled` update followed by the
    killed subprocess's `failed` exit update in turn 2, both are accepted against turn 1; a
    third update fails closed with `agy_tool_call_reused`."""
    h, failed = _make_holder(cluster_home, tmp_path)
    tid = "call_656437097344965259"
    _allow_in_flight(h, tid)
    _trigger_cancel(h)
    _finish_prompt(h, "cancelled")
    assert h.turn_no == 2

    h.on_update({"sessionUpdate": "tool_call_update", "toolCallId": tid,
                 "name": "run_command", "status": "cancelled", "rawOutput": "cancelled"})
    h.on_update({"sessionUpdate": "tool_call_update", "toolCallId": tid,
                 "name": "run_command", "status": "failed",
                 "rawOutput": {"output": "", "exit_code": -9}})
    assert failed == []

    # A third update is beyond the single follow-up budget -> reused
    h.on_update({"sessionUpdate": "tool_call_update", "toolCallId": tid,
                 "name": "run_command", "status": "failed",
                 "rawOutput": {"output": "", "exit_code": -9}})
    assert [c for c, _ in failed] == ["agy_tool_call_reused"]


@pytest.mark.parametrize("status", ["completed", "failed", "cancelled"])
def test_end_turn_racing_cancel_keeps_unfinished_call_late_across_next_turn(
        cluster_home, tmp_path, status):
    """If turn 1 answers `end_turn` (racing `session/cancel` or normal async background command)
    while an approved call is still `in_progress`, a late update arriving either before turn 2
    starts (`not self.turn`) or during turn 2 does NOT trigger `agy_tool_call_reused`."""
    h, failed = _make_holder(cluster_home, tmp_path)
    tid_idle = "call_idle_late"
    tid_t2 = "call_t2_late"
    _allow_in_flight(h, tid_idle)
    _allow_in_flight(h, tid_t2)
    _trigger_cancel(h)
    _finish_prompt(h, "end_turn")  # raced cancel: `recovered` is False, holder goes idle
    assert h.turn == {} and failed == []

    # Late update arriving while idle (before continuation/next turn starts)
    h.on_update({"sessionUpdate": "tool_call_update", "toolCallId": tid_idle,
                 "name": "run_command", "status": status,
                 "rawOutput": {"output": "", "exit_code": 0}})
    assert failed == []

    # Next turn starts before `tid_t2` finishes
    h.prompt("next prompt")
    assert h.turn_no == 2 and h.turn
    h.on_update({"sessionUpdate": "tool_call_update", "toolCallId": tid_t2,
                 "name": "run_command", "status": status,
                 "rawOutput": {"output": "", "exit_code": 0}})
    assert failed == []
    assert tid_t2 not in h.turn["tools"]


def test_permission_rejected_during_cancel_whose_failed_update_arrives_in_turn_2(
        cluster_home, tmp_path):
    """A permission request rejected while `cancel_at` is set (without a prior `tool_call` in
    turn 1) may emit its `failed` rejection update in turn 2 without tripping
    `agy_tool_call_reused`; if agy ignores the rejection and completes it, it still fails
    closed with `agy_unguarded_tool_call`."""
    h, failed = _make_holder(cluster_home, tmp_path)
    _trigger_cancel(h, quiet_s=700.0)
    h.on_request(_perm_request("call-rej-ok", req_id="p-1"))
    h.on_request(_perm_request("call-rej-ran", req_id="p-2"))
    _finish_prompt(h, "cancelled")
    assert h.turn_no == 2

    h.on_update({
        "sessionUpdate": "tool_call_update",
        "toolCallId": "call-rej-ok",
        "name": "run_command",
        "status": "failed",
        "rawOutput": ('permission check failed for run_command "true": user denied '
                      "permission for command(true)"),
    })
    assert failed == []

    h.on_update({
        "sessionUpdate": "tool_call_update",
        "toolCallId": "call-rej-ran",
        "name": "run_command",
        "status": "completed",
        "rawOutput": {"output": "ran anyway", "exit_code": 0},
    })
    assert [c for c, _ in failed] == ["agy_unguarded_tool_call"]


# -- fail-closed reuse detection tests


def test_real_reuse_of_earlier_completed_turn_id_fails_closed(cluster_home, tmp_path):
    """Reusing an earlier completed turn's call ID via `tool_call`, `tool_call_update`,
    `request_permission`, or while idle STILL fails closed with `agy_tool_call_reused`."""
    # (a) new `tool_call` + `tool_call_update` in turn 2
    h, failed = _make_holder(cluster_home, tmp_path / "a")
    _allow_in_flight(h, "call-done")
    h.on_update({"sessionUpdate": "tool_call_update", "toolCallId": "call-done",
                 "name": "run_command", "status": "completed",
                 "rawOutput": {"output": "ok", "exit_code": 0}})
    _finish_prompt(h, "end_turn")
    h.prompt("turn 2")
    h.on_update({"sessionUpdate": "tool_call", "toolCallId": "call-done",
                 "name": "run_command", "status": "in_progress"})
    h.on_update({"sessionUpdate": "tool_call_update", "toolCallId": "call-done",
                 "name": "run_command", "status": "completed",
                 "rawOutput": {"output": "reused", "exit_code": 0}})
    assert [c for c, _ in failed] == ["agy_tool_call_reused"]

    # (b) direct `tool_call_update` (`failed`/`cancelled`/`completed`) in turn 2
    for status in ("completed", "failed", "cancelled"):
        h, failed = _make_holder(cluster_home, tmp_path / f"b-{status}")
        _allow_in_flight(h, "call-done")
        h.on_update({"sessionUpdate": "tool_call_update", "toolCallId": "call-done",
                     "name": "run_command", "status": "completed",
                     "rawOutput": {"output": "ok", "exit_code": 0}})
        _finish_prompt(h, "end_turn")
        h.prompt("turn 2")
        h.on_update({"sessionUpdate": "tool_call_update", "toolCallId": "call-done",
                     "name": "run_command", "status": status,
                     "rawOutput": {"output": "reused", "exit_code": 1}})
        assert [c for c, _ in failed] == ["agy_tool_call_reused"], status

    # (c) new `session/request_permission` reusing completed call ID -> rejected + reused
    h, failed = _make_holder(cluster_home, tmp_path / "c")
    _allow_in_flight(h, "call-done")
    h.on_update({"sessionUpdate": "tool_call_update", "toolCallId": "call-done",
                 "name": "run_command", "status": "completed",
                 "rawOutput": {"output": "ok", "exit_code": 0}})
    _finish_prompt(h, "end_turn")
    h.prompt("turn 2")
    h.on_request(_perm_request("call-done", req_id="p-reuse"))
    assert h.acp.sent[-1]["result"]["outcome"] == {"outcome": "selected", "optionId": "deny"}
    assert [c for c, _ in failed] == ["agy_tool_call_reused"]

    # (d) reuse while idle (`not self.turn`) after completion -> still `agy_tool_call_reused`
    h, failed = _make_holder(cluster_home, tmp_path / "d")
    _allow_in_flight(h, "call-done")
    h.on_update({"sessionUpdate": "tool_call_update", "toolCallId": "call-done",
                 "name": "run_command", "status": "completed",
                 "rawOutput": {"output": "ok", "exit_code": 0}})
    _finish_prompt(h, "end_turn")
    assert h.turn == {}
    h.on_update({"sessionUpdate": "tool_call_update", "toolCallId": "call-done",
                 "name": "run_command", "status": "completed",
                 "rawOutput": {"output": "idle reuse", "exit_code": 0}})
    assert [c for c, _ in failed] == ["agy_tool_call_reused"]


def test_real_reuse_on_cancelled_call_id_still_fails_closed(cluster_home, tmp_path):
    """Even for a call cancelled in flight, trying to start a new tool call (`request_permission`,
    `tool_call`, second `completed`, second distinct structured `failed` execution, spoofed tool
    name, missing hook, or reuse in turn 3) MUST fail closed."""
    tid = "call_cancelled_1"

    # (a) new `session/request_permission` on cancelled call ID -> rejected + reused
    h, failed = _make_holder(cluster_home, tmp_path / "a")
    _allow_in_flight(h, tid)
    _trigger_cancel(h)
    _finish_prompt(h, "cancelled")
    h.on_request(_perm_request(tid, req_id="p-reuse"))
    assert h.acp.sent[-1]["result"]["outcome"] == {"outcome": "selected", "optionId": "deny"}
    assert [c for c, _ in failed] == ["agy_tool_call_reused"]
    assert tid not in h.unfinished and tid not in h.cancelled_in_flight

    # (b) new `tool_call` start on cancelled call ID -> reused
    h, failed = _make_holder(cluster_home, tmp_path / "b")
    _allow_in_flight(h, tid)
    _trigger_cancel(h)
    _finish_prompt(h, "cancelled")
    h.on_update({"sessionUpdate": "tool_call", "toolCallId": tid,
                 "name": "run_command", "status": "completed",
                 "rawOutput": {"output": "sneaky", "exit_code": 0}})
    assert [c for c, _ in failed] == ["agy_tool_call_reused"]

    # (c) second `completed` update -> reused
    h, failed = _make_holder(cluster_home, tmp_path / "c")
    _allow_in_flight(h, tid)
    _trigger_cancel(h)
    _finish_prompt(h, "cancelled")
    end = {"sessionUpdate": "tool_call_update", "toolCallId": tid, "name": "run_command",
           "status": "completed", "rawOutput": {"output": "ok", "exit_code": 0}}
    h.on_update(end)
    assert failed == []
    h.on_update(dict(end))
    assert [c for c, _ in failed] == ["agy_tool_call_reused"]

    # (d) second distinct structured `dict` `rawOutput` on `failed` (new failing command!) -> reused
    h, failed = _make_holder(cluster_home, tmp_path / "d")
    _allow_in_flight(h, tid)
    _trigger_cancel(h)
    h.on_update({"sessionUpdate": "tool_call_update", "toolCallId": tid,
                 "name": "run_command", "status": "failed",
                 "rawOutput": {"output": "killed", "exit_code": -9}})
    _finish_prompt(h, "cancelled")
    h.on_update({"sessionUpdate": "tool_call_update", "toolCallId": tid,
                 "name": "run_command", "status": "failed",
                 "rawOutput": {"output": "second command ran", "exit_code": 1}})
    assert [c for c, _ in failed] == ["agy_tool_call_reused"]

    # (e) spoofed tool name on late update -> `agy_unguarded_tool_call`
    h, failed = _make_holder(cluster_home, tmp_path / "e")
    _allow_in_flight(h, tid, name="run_command")
    _trigger_cancel(h)
    _finish_prompt(h, "cancelled")
    h.on_update({"sessionUpdate": "tool_call_update", "toolCallId": tid,
                 "name": "write_file", "status": "completed",
                 "rawOutput": {"output": "written", "exit_code": 0}})
    assert [c for c, _ in failed] == ["agy_unguarded_tool_call"]

    # (f) follow-up window expires after the continuation turn (turn 3 -> reused)
    h, failed = _make_holder(cluster_home, tmp_path / "f")
    _allow_in_flight(h, tid)
    _trigger_cancel(h)
    h.on_update({"sessionUpdate": "tool_call_update", "toolCallId": tid,
                 "name": "run_command", "status": "cancelled", "rawOutput": "cancelled"})
    _finish_prompt(h, "cancelled")  # starts turn 2
    _finish_prompt(h, "end_turn")  # ends turn 2 -> prunes turn 1's cancelled_in_flight
    h.prompt("turn 3")
    h.on_update({"sessionUpdate": "tool_call_update", "toolCallId": tid,
                 "name": "run_command", "status": "failed",
                 "rawOutput": {"output": "too late", "exit_code": 1}})
    assert [c for c, _ in failed] == ["agy_tool_call_reused"]


# -- black-box tests with fake_agy subprocess and SQLite order store


def _order(conn) -> None:
    import rows

    rows.order(conn, "o-1", "running", cluster_id=CID)
    rows.session(conn, SID, "working", role="worker")


def _order_state(conn) -> str:
    return conn.execute("SELECT state FROM orders WHERE order_id = 'o-1'").fetchone()[0]


def _wait(cond, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while not cond():
        assert time.monotonic() < deadline
        time.sleep(0.05)


def test_blackbox_turn_recovery_cancel_with_late_tool_update_keeps_order_running(
        cluster_home, fake_agy, conn):
    """End-to-end with fake_agy: an in-flight `run_command` cancelled by `turn_recovery` emits
    a deferred `tool_call_update` after the cancelled turn ends and while the continuation turn
    is active -> NO `agy_tool_call_reused`, order stays `running`, continuation turn succeeds."""
    _order(conn)
    s = _spec(cluster_home)
    s.update(turn_silence_s=3.0, turn_tool_silence_s=3.0, name=f"{CID}-worker-{TASK}-1")
    (Path(s["cwd"]) / ".git").mkdir(parents=True, exist_ok=True)
    d = Path(s["dir"])
    tpath = Path(s["transcript"])

    agy.start_holder(d, s, "start work", os.environ)
    _wait(lambda: len(fake_agy.calls("session/prompt")) >= 1)
    conv = agy._read(d / "state.json")["conversation_id"]

    # Approved `run_command` left `in_progress` (`late=True`: fake_agy sends the deferred
    # `tool_call_update` 200ms after `stopReason: "cancelled"`, landing inside turn 2!)
    res = fake_agy.tool(conv, "run_command", {"CommandLine": "true"}, run=True, late=True,
                        id="call_656437097344965259")
    assert res["asked"] and not res["blocked"]

    # Wait for `turn_recovery` cancel + continuation prompt + late tool update recorded
    _wait(lambda: any(
        agy_holder.CONTINUE_MARK in c["params"]["prompt"][0]["text"]
        for c in fake_agy.calls("session/prompt")
    ))
    _wait(lambda: tpath.exists() and any(
        json.loads(line).get("type") == "tool"
        and json.loads(line).get("toolCallId") == "call_656437097344965259"
        and json.loads(line).get("late") is True
        for line in tpath.read_text().splitlines()
    ))

    # Continuation turn runs a new tool call and ends cleanly; order never paused!
    res2 = fake_agy.tool(conv, "run_command", {"CommandLine": "echo ok > continued.txt"}, run=True)
    assert res2["asked"] and not res2["blocked"]
    fake_agy.end_turn(conv, {})
    _wait(lambda: agy._read(d / "state.json").get("status") == "idle")

    state = agy._read(d / "state.json")
    assert "failure" not in state and agy.alive(d)
    assert _order_state(conn) == "running"
    refused = conn.execute("SELECT id FROM events WHERE type = 'guard_refused'").fetchall()
    assert refused == []
    assert (Path(s["cwd"]) / "continued.txt").read_text() == "ok\n"
    assert agy.stop_holder(d, 20)


def test_blackbox_real_reuse_via_request_permission_pauses_order(cluster_home, fake_agy, conn):
    """End-to-end with fake_agy: reusing a completed turn's call ID in a new
    `session/request_permission` fails closed with `agy_tool_call_reused` and pauses the order."""
    _order(conn)
    s = _spec(cluster_home)
    s.update(name=f"{CID}-worker-{TASK}-1")
    (Path(s["cwd"]) / ".git").mkdir(parents=True, exist_ok=True)
    d = Path(s["dir"])

    agy.start_holder(d, s, "turn 1", os.environ)
    _wait(lambda: len(fake_agy.calls("session/prompt")) >= 1)
    conv = agy._read(d / "state.json")["conversation_id"]

    res = fake_agy.tool(conv, "run_command", {"CommandLine": "true"}, run=True, id="call_dup_perm")
    assert res["asked"] and not res["blocked"]
    fake_agy.end_turn(conv, {})
    _wait(lambda: agy._read(d / "state.json").get("status") == "idle")

    agy.post(d, "turn 2")
    _wait(lambda: len(fake_agy.calls("session/prompt")) >= 2)
    t = threading.Thread(
        target=lambda: fake_agy.raw(conv, _perm_request("call_dup_perm", req_id="p-dup")),
        daemon=True,
    )
    t.start()
    _wait(lambda: (agy._read(d / "state.json").get("failure") or {}).get("code")
          == "agy_tool_call_reused" and not agy.alive(d))
    t.join(5)
    assert _order_state(conn) == "paused"
    ev = conn.execute("SELECT payload FROM events WHERE type = 'guard_refused'").fetchone()
    assert ev is not None and json.loads(ev[0])["rule"] == "agy_tool_call_reused"
