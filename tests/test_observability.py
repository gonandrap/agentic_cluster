"""Observability tests: in-flight agy holder phase visibility and CLI local test-run diagnostics."""

from __future__ import annotations

import fcntl
import json
import os
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import rows

from cluster import db, doctor, layout, queue, schema, status
from cluster import queuestate as qs
from cluster.ui import snapshot, store
from cluster.vendors import agy, agy_holder

NOW = 1_800_000_000.0
SECRET = "SECRET-OBS-MARKER"


class _FakeAcp:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.next_id = 10

    def send(self, obj: dict[str, Any]) -> None:
        self.sent.append(obj)

    def request(self, method: str, params: dict[str, Any]) -> int:
        self.next_id += 1
        self.sent.append({"id": self.next_id, "method": method, "params": params})
        return self.next_id


def _make_holder(cluster_home: Path, tmp_path: Path, **limits: Any) -> agy_holder.Holder:
    d = agy.session_dir(cluster_home, "k-obs", "s-obs")
    d.mkdir(parents=True, exist_ok=True)
    transcript = tmp_path / "transcript.jsonl"
    spec = {
        "vendor": "agy",
        "role": "worker",
        "session_id": "s-obs",
        "cluster_id": "k-obs",
        "cluster_home": str(cluster_home),
        "user_home": os.environ.get("HOME", "/tmp"),
        "branch": "work/k-obs/t-1",
        "cwd": str(tmp_path),
        "cluster_bin": "cluster",
        "model": "gemini-3.8-flash",
        "effort": "low",
        "system_prompt": "prompt",
        "dir": str(d),
        "transcript": str(transcript),
        **limits,
    }
    agy._write(d / "launch.json", spec)
    h: Any = agy_holder.Holder(d)
    h.sid = "conv-obs"
    h.acp = _FakeAcp()
    h.hook = lambda event, extra: ""
    h.consistency = lambda: None
    h.consistent = lambda: None
    h.check = lambda t: None
    return h


@contextmanager
def _live_holder_state(cluster_home: Path, cluster_id: str, session_id: str,
                       state: dict[str, Any]) -> Iterator[Path]:
    """Create a holder dir holding a real flock on `lock` and write `state.json`."""
    d = agy.session_dir(cluster_home, cluster_id, session_id)
    d.mkdir(parents=True, exist_ok=True)
    agy._write(d / "state.json", state)
    fd = os.open(d / "lock", os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        yield d
    finally:
        os.close(fd)


def _insert_order(conn: sqlite3.Connection, order_id: str, cluster_id: str, *,
                  vendor: str = "agy", state: str = "running",
                  created_at: float = NOW - 4 * 3600,
                  released_at: float | None = None,
                  test_cmd: str = "pytest -q") -> None:
    with db.write(conn):
        conn.execute(
            "INSERT INTO orders (order_id, cluster_id, args_hash, project, repo, kind, title,"
            " brief, ci_timeout_min, default_branch, state, vendor, test_cmd, created_at,"
            " released_at, updated_at)"
            " VALUES (?, ?, 'h', 'p', 'o/r', 'work', ?, 'brief', 45, 'main', ?, ?, ?, ?, ?, ?)",
            (order_id, cluster_id, f"title {order_id}", state, vendor, test_cmd,
             created_at, released_at if released_at is not None else created_at, created_at),
        )


def _insert_session(conn: sqlite3.Connection, session_id: str, order_id: str, role: str,
                    state: str, *, vendor: str = "agy", task_id: str | None = None,
                    created_at: float = NOW - 4 * 3600,
                    last_hook_at: float | None = None,
                    last_turn_at: float | None = None,
                    stalled_at: float | None = None) -> None:
    with db.write(conn):
        conn.execute(
            "INSERT INTO sessions (session_id, name, order_id, task_id, role, state, vendor,"
            " cwd, settings_path, transcript_path, created_at, last_hook_at, last_turn_at,"
            " stalled_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, '/tmp/wt', '/tmp/s.json', '/tmp/t.jsonl', ?, ?, ?, ?)",
            (session_id, f"{order_id}-{role}-{session_id}", order_id, task_id, role, state,
             vendor, created_at, last_hook_at, last_turn_at, stalled_at),
        )


# -- 1. Holder phase transitions & throttling


def test_holder_phase_transitions_and_chunk_throttling(cluster_home: Path, tmp_path: Path):
    h = _make_holder(cluster_home, tmp_path, turn_silence_s=600)
    writes: list[dict[str, Any]] = []
    real_save = h.save

    def counting_save(**fields: Any) -> None:
        writes.append(dict(fields))
        real_save(**fields)

    h.save = counting_save  # type: ignore[method-assign]

    # prompt starts turn -> waiting_model
    h.prompt("implement feature")
    st = agy._read(h.d / "state.json")
    assert st["status"] == "busy"
    assert st["phase"] == "waiting_model"
    assert st["active_tool"] is None
    assert st["active_tool_since"] is None
    assert isinstance(st["last_progress_at"], float)
    assert st["silent_recoveries"] == 0
    writes_after_prompt = len(writes)

    # streaming text chunks within PROGRESS_FLUSH_S cause zero disk writes
    for _ in range(25):
        h.on_update({"sessionUpdate": "agent_message_chunk",
                     "content": {"type": "text", "text": "hello "}})
    assert len(writes) == writes_after_prompt

    # once PROGRESS_FLUSH_S elapses, a single throttled last_progress_at write happens
    prev_prog = st["last_progress_at"]
    h._progress_written_mono -= agy_holder.PROGRESS_FLUSH_S + 1.0
    h.on_update({"sessionUpdate": "agent_message_chunk",
                 "content": {"type": "text", "text": "more"}})
    assert len(writes) == writes_after_prompt + 1
    assert agy._read(h.d / "state.json")["last_progress_at"] >= prev_prog

    # tool_call starts -> running_tool with bare tool name ONLY (no args/paths/secrets)
    h.on_update({
        "sessionUpdate": "tool_call",
        "toolCallId": "tc-1",
        "name": "run_command",
        "status": "in_progress",
        "rawInput": {"CommandLine": f"cat /etc/passwd {SECRET}"},
    })
    st = agy._read(h.d / "state.json")
    assert st["phase"] == "running_tool"
    assert st["active_tool"] == "run_command"
    assert isinstance(st["active_tool_since"], float)
    assert SECRET not in json.dumps(st)
    assert "/etc/passwd" not in json.dumps(st)

    # tool_call_update completes -> back to waiting_model
    h.on_update({
        "sessionUpdate": "tool_call_update",
        "toolCallId": "tc-1",
        "name": "run_command",
        "status": "completed",
        "rawOutput": {"output": f"secret output {SECRET}"},
    })
    st = agy._read(h.d / "state.json")
    assert st["phase"] == "waiting_model"
    assert st["active_tool"] is None
    assert st["active_tool_since"] is None
    assert SECRET not in json.dumps(st)

    # silent turn cancel -> cancelling
    h.heard = time.monotonic() - 601
    h.watch()
    st = agy._read(h.d / "state.json")
    assert st["phase"] == "cancelling"
    assert st["active_tool"] is None
    assert st["active_tool_since"] is None

    # usage_update while cancelling does not alter phase or recoveries
    h.on_update({"sessionUpdate": "usage_update"})
    assert agy._read(h.d / "state.json")["phase"] == "cancelling"

    # cancelled turn recovers -> continued turn in waiting_model with silent_recoveries=1
    pid = next(iter(h.pending))
    h.on_prompt_done({"id": pid, "result": {"stopReason": "cancelled",
                                            "usage": {"inputTokens": 10}}})
    st = agy._read(h.d / "state.json")
    assert st["status"] == "busy"
    assert st["phase"] == "waiting_model"
    assert st["silent_recoveries"] == 1

    # real progress resets silent_recoveries immediately even within throttle window
    h.on_update({"sessionUpdate": "agent_thought_chunk",
                 "content": {"type": "text", "text": "thinking"}})
    st = agy._read(h.d / "state.json")
    assert st["silent_recoveries"] == 0

    # normal turn end -> idle
    pid2 = next(iter(h.pending))
    h.on_prompt_done({"id": pid2, "result": {"stopReason": "end_turn",
                                             "usage": {"inputTokens": 5}}})
    st = agy._read(h.d / "state.json")
    assert st["status"] == "idle"
    assert st["phase"] == "idle"
    assert st["active_tool"] is None
    assert st["active_tool_since"] is None
    assert st["silent_recoveries"] == 0


def test_session_activity_requires_live_lock_and_sanitizes_tool_names(cluster_home: Path):
    # no lock held -> None even if state.json exists
    d = agy.session_dir(cluster_home, "k-1", "s-1")
    d.mkdir(parents=True, exist_ok=True)
    agy._write(d / "state.json", {
        "phase": "running_tool",
        "active_tool": "run_command",
        "active_tool_since": NOW - 60,
        "last_progress_at": NOW - 30,
        "silent_recoveries": 0,
    })
    assert agy.session_activity(cluster_home, "k-1", "s-1") is None

    # with live lock, unsafe tool names (paths, spaces, args) are stripped to None
    with _live_holder_state(cluster_home, "k-1", "s-2", {
        "phase": "running_tool",
        "active_tool": "/usr/bin/cat /etc/passwd",
        "active_tool_since": NOW - 60,
        "last_progress_at": NOW - 30,
        "silent_recoveries": 2,
        "secret_extra": SECRET,
    }):
        act = agy.session_activity(cluster_home, "k-1", "s-2")
        assert act == {
            "phase": "running_tool",
            "active_tool": None,
            "active_tool_since": None,
            "last_progress_at": NOW - 30,
            "silent_recoveries": 2,
        }
        assert SECRET not in json.dumps(act)

    # unknown phase -> None
    assert agy.sanitize_activity({"phase": "bogus"}) is None


# -- 2. status & doctor stall diagnostics with live phase


def test_status_and_doctor_surface_live_session_phase(conn: sqlite3.Connection,
                                                      cluster_home: Path):
    _insert_order(conn, "o-stall", "k-stall", vendor="agy", state="running",
                  created_at=NOW - 4 * 3600)
    _insert_session(conn, "s-e32d44e8", "o-stall", "worker", "working", vendor="agy",
                    created_at=NOW - 4 * 3600, last_hook_at=NOW - 179 * 60)
    _insert_session(conn, "s-ended", "o-stall", "worker", "ended", vendor="agy",
                    created_at=NOW - 4 * 3600, last_hook_at=NOW - 179 * 60)
    _insert_session(conn, "s-claude", "o-stall", "lead", "working", vendor="claude",
                    created_at=NOW - 4 * 3600, last_hook_at=NOW - 179 * 60)

    # running_tool: run_command 12m
    with _live_holder_state(cluster_home, "k-stall", "s-e32d44e8", {
        "phase": "running_tool",
        "active_tool": "run_command",
        "active_tool_since": NOW - 12 * 60,
        "last_progress_at": NOW - 12 * 60,
        "silent_recoveries": 0,
    }):
        st = status.status(conn, order_id="o-stall")
        sessions_by_id = {
            s["session_id"]: s
            for s in st["projects"]["p"]["clusters"][0]["sessions"]
        }
        assert sessions_by_id["s-e32d44e8"]["activity"] == {
            "phase": "running_tool",
            "active_tool": "run_command",
            "active_tool_since": NOW - 12 * 60,
            "last_progress_at": NOW - 12 * 60,
            "silent_recoveries": 0,
        }
        assert "activity" not in sessions_by_id["s-ended"]
        assert "activity" not in sessions_by_id["s-claude"]

        doc = doctor.doctor(now=NOW, vendors=False)
        assert len(doc["stalls"]) == 1
        detail = doc["stalls"][0]["detail"]
        assert "s-e32d44e8 (working 179m, phase running_tool: run_command 12m)" in detail
        assert any("s-e32d44e8 (working 179m, phase running_tool: run_command 12m)" in p
                   for p in doc["problems"])
        rendered = doctor.render(doc)
        assert "s-e32d44e8 (working 179m, phase running_tool: run_command 12m)" in rendered

    # waiting_model, silent 8m, recoveries 1
    with _live_holder_state(cluster_home, "k-stall", "s-e32d44e8", {
        "phase": "waiting_model",
        "active_tool": None,
        "active_tool_since": None,
        "last_progress_at": NOW - 8 * 60,
        "silent_recoveries": 1,
    }):
        doc = doctor.doctor(now=NOW, vendors=False)
        detail = doc["stalls"][0]["detail"]
        assert "phase waiting_model, silent 8m, recoveries 1" in detail
        assert any("phase waiting_model, silent 8m, recoveries 1" in p for p in doc["problems"])


# -- 3. Local test_cmd run observability (CLI only, never UI)


def _ctx(conn: sqlite3.Connection, cluster_home: Path, order_id: str, cluster_id: str,
         now: float) -> qs.Ctx:
    return qs.Ctx(
        conn=conn,
        order_id=order_id,
        cluster_id=cluster_id,
        project="p",
        repo="o/r",
        default_branch="main",
        branch=f"cluster/{cluster_id}",
        clone=cluster_home / "clone",
        sessions=None,  # type: ignore[arg-type]
        home=cluster_home,
        now=now,
        owner="test-owner",
        result=qs.TickResult(order_id=order_id),
    )


def test_local_tests_active_timeout_red_and_green_clearing(conn: sqlite3.Connection,
                                                           cluster_home: Path):
    _insert_order(conn, "o-lt", "k-00001111", vendor="agy", state="running")
    queue.set_local_tests(conn, "o-lt", True)
    tdir = layout.cluster_dir("k-00001111", cluster_home) / "tests"
    tdir.mkdir(parents=True, exist_ok=True)
    log = tdir / "pr-99-abcdef123456.log"
    exit_file = tdir / "pr-99-abcdef123456.exit"
    lines = [f"line {i:02d}: pytest progress" for i in range(1, 31)]
    log.write_text("\n".join(lines) + "\n")

    # 1) Active local test run
    started = NOW - 120.0
    deadline = NOW + 600.0
    qs.store(conn, qs.key("o-lt", "tests"), {
        "pr": 99,
        "sha": "abcdef1234567890",
        "pid": os.getpid(),
        "log": str(log),
        "exit_file": str(exit_file),
        "started": started,
        "deadline": deadline,
    })

    # `status --order` exposes bounded ~15-line tail, never log file path
    st_order = status.status(conn, order_id="o-lt")
    run = st_order["projects"]["p"]["clusters"][0]["local_test_run"]
    assert run["pr"] == 99
    assert run["sha"] == "abcdef1234567890"
    assert run["state"] == "running"
    assert run["started_at"] == started
    assert run["deadline"] == deadline
    assert run["elapsed_s"] >= 0
    tail_lines = run["tail"].splitlines()
    assert len(tail_lines) == 15
    assert tail_lines[0] == "line 16: pytest progress"
    assert tail_lines[-1] == "line 30: pytest progress"
    assert str(log) not in json.dumps(run)
    assert "log" not in run and "exit_file" not in run and "pid" not in run

    # `status` without `--order` and UI snapshot NEVER include local_test_run or log tail
    st_all = status.status(conn)
    assert "local_test_run" not in st_all["projects"]["p"]["clusters"][0]
    ro = store.open_readonly(cluster_home / "cluster.db")
    assert ro is not None
    try:
        snap = snapshot.snapshot(ro, NOW, cluster_home)
    finally:
        ro.close()
    snap_text = json.dumps(snap)
    assert "local_test_run" not in snap_text
    assert "line 30: pytest progress" not in snap_text
    assert str(log) not in snap_text

    # doctor shows active local test run (not a problem while running within deadline)
    doc = doctor.doctor(now=NOW, vendors=False)
    assert doc["local_tests"] and doc["local_tests"][0]["pr"] == 99
    assert doc["local_tests"][0]["state"] == "running"
    assert "line 30: pytest progress" in doctor.render(doc)

    # 2) Timeout via poll_tests -> active `tests` cleared, `last_test_run` preserved
    # Use a non-existent pid so kill_tests does not signal our own test process
    qs.store(conn, qs.key("o-lt", "tests"), {
        "pr": 99,
        "sha": "abcdef1234567890",
        "pid": 999_999_999,
        "log": str(log),
        "exit_file": str(exit_file),
        "started": started,
        "deadline": NOW - 5.0,
    })
    ctx = _ctx(conn, cluster_home, "o-lt", "k-00001111", NOW)
    polled = qs.poll_tests(ctx, 99, "abcdef1234567890")
    assert polled is not None and polled[0] == "timeout"
    assert qs.get(conn, qs.key("o-lt", "tests")) is None
    saved = qs.get(conn, qs.key("o-lt", "last_test_run"))
    assert saved is not None and saved["state"] == "timeout" and saved["pr"] == 99
    assert "line 30: pytest progress" in saved["tail"]

    # Mark PR #99 paused on ci_timeout -> both `status --order` and `doctor` surface it
    qs.store(conn, qs.key("o-lt", "ci_timeout/99"),
             {"sha": "abcdef1234567890", "sig": "[]", "checked": NOW})
    st_after = status.status(conn, order_id="o-lt")
    run_after = st_after["projects"]["p"]["clusters"][0]["local_test_run"]
    assert run_after["pr"] == 99 and run_after["state"] == "timeout"
    assert "line 30: pytest progress" in run_after["tail"]

    doc_to = doctor.doctor(now=NOW, vendors=False)
    assert doc_to["local_tests"] and doc_to["local_tests"][0]["state"] == "timeout"
    assert any("PR #99 local tests timeout" in p for p in doc_to["problems"])
    assert "line 30: pytest progress" in doctor.render(doc_to)

    # 3) A DIFFERENT PR (#101) passing green preserves PR #99's last_test_run
    log101 = tdir / "pr-101-111111111111.log"
    exit101 = tdir / "pr-101-111111111111.exit"
    log101.write_text("all green\n")
    exit101.write_text("0\n")
    qs.store(conn, qs.key("o-lt", "tests"), {
        "pr": 101, "sha": "111111111111", "pid": 999_999_999,
        "log": str(log101), "exit_file": str(exit101),
        "started": NOW - 10, "deadline": NOW + 300,
    })
    assert qs.poll_tests(ctx, 101, "111111111111") == ("green", "all green")
    assert qs.get(conn, qs.key("o-lt", "last_test_run"))["pr"] == 99

    # 4) Red run via poll_tests records state="red" and bounded tail
    log100 = tdir / "pr-100-222222222222.log"
    exit100 = tdir / "pr-100-222222222222.exit"
    log100.write_text("FAILED tests/test_foo.py::test_bar - AssertionError\n")
    exit100.write_text("1\n")
    qs.store(conn, qs.key("o-lt", "tests"), {
        "pr": 100, "sha": "222222222222", "pid": 999_999_999,
        "log": str(log100), "exit_file": str(exit100),
        "started": NOW - 30, "deadline": NOW + 300,
    })
    assert qs.poll_tests(ctx, 100, "222222222222")[0] == "red"  # type: ignore[index]
    st_red = status.status(conn, order_id="o-lt")
    run_red = st_red["projects"]["p"]["clusters"][0]["local_test_run"]
    assert run_red["pr"] == 100 and run_red["state"] == "red"
    assert "AssertionError" in run_red["tail"]

    # 5) Same PR (#100) going green clears last_test_run
    exit100.write_text("0\n")
    qs.store(conn, qs.key("o-lt", "tests"), {
        "pr": 100, "sha": "222222222222", "pid": 999_999_999,
        "log": str(log100), "exit_file": str(exit100),
        "started": NOW - 5, "deadline": NOW + 300,
    })
    assert qs.poll_tests(ctx, 100, "222222222222")[0] == "green"  # type: ignore[index]
    assert qs.get(conn, qs.key("o-lt", "last_test_run")) is None

    # 6) Disabling local_tests hides local_test_run even when ci_timeout meta exists
    queue.set_local_tests(conn, "o-lt", False)
    assert qs.local_test_run(conn, "o-lt", NOW, cluster_home=cluster_home) is None


def test_local_test_run_fallback_reads_legacy_ci_timeout_log(conn: sqlite3.Connection,
                                                             cluster_home: Path):
    """If a PR was already paused on `ci_timeout` before `last_test_run` existed, recover tail."""
    _insert_order(conn, "o-leg", "k-00002222", vendor="agy", state="running")
    queue.set_local_tests(conn, "o-leg", True)
    tdir = layout.cluster_dir("k-00002222", cluster_home) / "tests"
    tdir.mkdir(parents=True, exist_ok=True)
    (tdir / "pr-77-deadbeef1234.log").write_text("34% collected\nhanging test\n")
    qs.store(conn, qs.key("o-leg", "ci_timeout/77"),
             {"sha": "deadbeef12345678", "sig": "[]", "checked": NOW})

    run = qs.local_test_run(conn, "o-leg", NOW, cluster_home=cluster_home)
    assert run is not None
    assert run["pr"] == 77 and run["state"] == "timeout"
    assert "hanging test" in run["tail"]


# -- 4. UI snapshot privacy & page rendering


def test_ui_snapshot_exposes_safe_activity_and_never_leaks_logs_or_secrets(
        conn: sqlite3.Connection, cluster_home: Path):
    _insert_order(conn, "o-ui", "k-00003333", vendor="agy", state="running",
                  test_cmd=f"pytest {SECRET}")
    _insert_session(conn, "s-ui", "o-ui", "worker", "working", vendor="agy",
                    stalled_at=NOW - 100)
    queue.set_local_tests(conn, "o-ui", True)
    tdir = layout.cluster_dir("k-00003333", cluster_home) / "tests"
    tdir.mkdir(parents=True, exist_ok=True)
    log = tdir / "pr-55-1234567890ab.log"
    log.write_text(f"secret test failure {SECRET}\n")
    qs.store(conn, qs.key("o-ui", "last_test_run"), {
        "pr": 55, "sha": "1234567890ab", "state": "timeout",
        "started_at": NOW - 600, "elapsed_s": 600.0, "deadline": NOW - 10,
        "tail": f"secret test failure {SECRET}",
    })

    with _live_holder_state(cluster_home, "k-00003333", "s-ui", {
        "phase": "running_tool",
        "active_tool": "read_file",
        "active_tool_since": NOW - 45,
        "last_progress_at": NOW - 10,
        "silent_recoveries": 1,
        "cwd": f"/tmp/{SECRET}",
        "transcript": f"/tmp/{SECRET}.jsonl",
    }):
        ro = store.open_readonly(cluster_home / "cluster.db")
        assert ro is not None
        try:
            snap = snapshot.snapshot(ro, NOW, cluster_home)
        finally:
            ro.close()

    c = snap["projects"]["p"]["clusters"][0]
    assert "local_test_run" not in c
    s = c["sessions"][0]
    assert s["activity"] == {
        "phase": "running_tool",
        "active_tool": "read_file",
        "active_tool_since": NOW - 45,
        "last_progress_at": NOW - 10,
        "silent_recoveries": 1,
    }
    assert snap["needs_you"][0]["kind"] == "stalled"
    assert snap["needs_you"][0]["activity"] == s["activity"]

    text = json.dumps(snap)
    assert SECRET not in text
    assert str(log) not in text
    for forbidden in ("settings_path", "cwd", "transcript", "brief", "review_notes",
                      "answer", "test_cmd", "env", "local_test_run"):
        assert f'"{forbidden}"' not in text, forbidden


def test_ui_page_renders_live_activity_badges(conn: sqlite3.Connection, cluster_home: Path):
    import test_ui_page_metrics as page_tests

    _insert_order(conn, "o-pg", "k-pg", vendor="agy", state="running")
    _insert_session(conn, "s-tool", "o-pg", "worker", "working", vendor="agy")
    _insert_session(conn, "s-wait", "o-pg", "lead", "working", vendor="agy")
    with (
        _live_holder_state(cluster_home, "k-pg", "s-tool", {
            "phase": "running_tool",
            "active_tool": "run_command",
            "active_tool_since": NOW - 180,
            "last_progress_at": NOW - 10,
            "silent_recoveries": 0,
        }),
        _live_holder_state(cluster_home, "k-pg", "s-wait", {
            "phase": "waiting_model",
            "active_tool": None,
            "active_tool_since": None,
            "last_progress_at": NOW - 480,
            "silent_recoveries": 2,
        }),
    ):
        ro = store.open_readonly(cluster_home / "cluster.db")
        assert ro is not None
        try:
            snap = snapshot.snapshot(ro, NOW, cluster_home)
        finally:
            ro.close()

    out = page_tests._render_snapshot(snap)
    assert out["conn"] == ""
    tbl = out["tables"][0]
    assert len(tbl["headers"]) == 10
    by_sid = {
        {cell["label"]: cell for cell in row}["session"]["text"]:
        {cell["label"]: cell for cell in row}
        for row in tbl["rows"]
    }
    assert "tool: run_command" in by_sid["s-tool"]["state"]["text"]
    assert "waiting_model (r2)" in by_sid["s-wait"]["state"]["text"]


def test_schema_version_unchanged():
    assert schema.SCHEMA_VERSION == 4
    assert rows  # ensure fixture helper import remains valid
