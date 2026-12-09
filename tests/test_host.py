"""The session host (`cluster host run`, docs/vendors.md 3.2) driving the fake `codex`: a start,
a second turn by inbox, a resume after the host is gone, SIGTERM mid-turn, a crashed turn, a
usage limit pausing the order, a login failure at start; the hosted roster rows"""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from gitfix import make_remote
from gitfix import order as add_order

from cluster import adapter, clones, db, host, roster, sessions
from cluster.vendors import codex, hosted

CID = "k-0000000a"
LIMIT = "You’ve hit your usage limit. Try again at 3:05 PM."


@pytest.fixture
def made(conn, tmp_path, fake_codex):
    """A running `codex` order with its clone"""
    bare = make_remote(tmp_path / "remote.git", "trunk")
    add_order(conn, "o-1", CID)
    with db.write(conn):
        conn.execute("UPDATE orders SET vendor = 'codex'")
    made = clones.setup_clone(conn, "o-1", str(bare), config=tmp_path / "claude.json")
    with db.write(conn):
        conn.execute("UPDATE orders SET state = 'running'")
    return made


def hdir(row) -> Path:
    return Path(json.loads(Path(row["settings_path"]).read_text())["host_dir"])


def state(row) -> dict:
    return host.read_json(hdir(row) / "state.json")


def wait_for(cond, timeout=30.0):
    deadline = time.monotonic() + timeout
    while not cond():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.05)


def idle_after(conn, row, turns: int) -> dict:
    """The host's state once `turns` turns have ended and the store says idle"""
    wait_for(lambda: state(row).get("turns", 0) >= turns
             and state(row).get("status") == "idle")
    wait_for(lambda: sessions.session_row(conn, row["session_id"])["state"] == "idle")
    return state(row)


def bare(argv: list[str]) -> list[str]:
    """A turn's argv without its `-c` overrides (tests/test_codex.py checks those)"""
    out, i = [], 0
    while i < len(argv):
        if argv[i] == "-c":
            i += 2
            continue
        out.append(argv[i])
        i += 1
    return out


def transcript(row) -> list[dict]:
    path = hdir(row) / "transcript.jsonl"
    return [json.loads(x) for x in path.read_text().splitlines()]


def test_a_start_runs_the_first_turn_and_records_the_thread(conn, made, fake_codex):
    fake_codex.queue(usage={"input_tokens": 1000, "cached_input_tokens": 400,
                            "cache_write_input_tokens": 5, "output_tokens": 30,
                            "reasoning_output_tokens": 20}, text="planned")
    row = sessions.spawn(conn, "o-1", "lead", prompt="Lead this order.")
    assert row["claude_session_id"] and row["short_id"] == row["session_id"]
    assert (row["vendor"], row["model"], row["effort"]) == ("codex", None, None)
    st = idle_after(conn, row, 1)
    assert st["vendor_session_id"] == row["claude_session_id"] and host.alive(st["pid"])
    [call] = fake_codex.calls()
    assert bare(call["argv"]) == ["exec", "-C", str(made.path), "--skip-git-repo-check", "--json",
                            "--dangerously-bypass-hook-trust", "--strict-config", "-"]
    assert call["prompt"] == "Lead this order." and call["codex_home"].endswith("codex-home")
    lines = transcript(row)
    assert lines[0]["type"] == "user" and lines[0]["message"]["content"] == "Lead this order."
    assert lines[1]["message"]["usage"] == {"input_tokens": 600, "cache_read_input_tokens": 400,
                                            "cache_creation_input_tokens": 5,
                                            "output_tokens": 30}  # reasoning is inside
    s = sessions.session_row(conn, row["session_id"])
    assert s["last_turn_at"] is not None and s["transcript_path"] == str(
        hdir(row) / "transcript.jsonl")
    u = sessions.record_usage(conn, row["session_id"])
    assert u is not None and u.totals()["input"] == 600 and u.api_calls == 1
    rows = sessions.read_roster(conn)
    [r] = [r for r in rows if r.short_id == row["session_id"]]
    assert (r.session_id, r.status, r.alive, r.kind) == (
        row["claude_session_id"], "idle", True, "background")


def test_a_second_turn_goes_by_the_inbox_and_resumes_the_thread(conn, made, fake_codex):
    row = sessions.spawn(conn, "o-1", "lead", prompt="first")
    first = idle_after(conn, row, 1)
    sessions.resume(conn, row["session_id"], "second")
    second = idle_after(conn, row, 2)
    assert second["pid"] == first["pid"]  # the same host: a bare resume stops nothing
    calls = fake_codex.calls()
    assert [c["prompt"] for c in calls] == ["first", "second"]
    assert bare(calls[1]["argv"])[7:9] == ["resume", row["claude_session_id"]]
    assert calls[1]["argv"][:4] == ["exec", "-C", str(made.path), "--skip-git-repo-check"]
    kinds = [(e["type"], e["message"].get("content") if e["type"] == "user" else None)
             for e in transcript(row)]
    assert kinds == [("user", "first"), ("assistant", None), ("user", "second"),
                     ("assistant", None)]


def test_a_resume_after_the_host_is_gone_spawns_one_that_resumes_the_thread(conn, made,
                                                                           fake_codex):
    row = sessions.spawn(conn, "o-1", "lead", prompt="first")
    first = idle_after(conn, row, 1)
    sessions.stop(conn, row["session_id"])
    assert not host.alive(first["pid"])
    assert state(row)["status"] == "exited" and state(row)["pid"] is None
    [r] = [r for r in sessions.read_roster(conn) if r.short_id == row["session_id"]]
    assert not r.alive
    sessions.resume(conn, row["session_id"], "again")
    again = idle_after(conn, row, 2)
    assert again["pid"] != first["pid"] and host.alive(again["pid"])
    assert again["vendor_session_id"] == row["claude_session_id"]
    assert bare(fake_codex.calls()[-1]["argv"])[7:9] == ["resume", row["claude_session_id"]]


def test_sigterm_mid_turn_stops_the_turn_and_the_host(conn, made, fake_codex):
    fake_codex.queue(hang=True)
    row = sessions.spawn(conn, "o-1", "lead", prompt="hang")
    wait_for(lambda: state(row).get("status") == "busy")
    pid = state(row)["pid"]
    assert sessions.stop(conn, row["session_id"], wait=20)["stopped_at"] is not None
    assert not host.alive(pid)
    st = state(row)
    assert (st["status"], st["pid"]) == ("exited", None)
    # nothing ran the turn's end: the store still says working
    assert sessions.session_row(conn, row["session_id"])["state"] == "working" or \
        sessions.session_row(conn, row["session_id"])["state"] == "spawning"


def test_a_turn_stopped_mid_way_keeps_the_usage_its_rollout_counted(conn, made, fake_codex):
    """N4: Codex says a turn's usage only at `turn.completed`; a stop mid-turn (a hold at
    `ready_for_main`) reads the last `token_count` of the thread's rollout instead, so the turn
    is counted; the row ends as a stopped Claude session's (`working`, `stopped_at` set)"""
    row = sessions.spawn(conn, "o-1", "lead", prompt="first")
    idle_after(conn, row, 1)
    fake_codex.queue(hang=True, usage={"input_tokens": 500, "cached_input_tokens": 50,
                                       "output_tokens": 9})
    sessions.resume(conn, row["session_id"], "hang")
    wait_for(lambda: state(row).get("status") == "busy" and state(row).get("child"))
    wait_for(lambda: any("token_count" in p.read_text() for p in
                         (hdir(row) / "codex-home").rglob("rollout-*.jsonl")))
    after = sessions.stop(conn, row["session_id"], wait=20)
    assert after["stopped_at"] is not None and after["state"] == "working"
    turns = [e for e in transcript(row) if e.get("type") == "assistant"]
    assert len(turns) == 2
    assert turns[1]["message"]["usage"] == {"input_tokens": 450, "cache_read_input_tokens": 50,
                                            "cache_creation_input_tokens": 0,
                                            "output_tokens": 9}
    usage = json.loads(sessions.session_row(conn, row["session_id"])["usage"])
    assert usage["api_calls"] == 2


def test_a_turn_that_crashes_ends_as_a_failure_and_the_host_stays(conn, made, fake_codex):
    fake_codex.queue(crash=True)
    row = sessions.spawn(conn, "o-1", "lead", prompt="crash")
    st = idle_after(conn, row, 1)
    assert st["failure"]["code"] == "start_failed" and host.alive(st["pid"])
    assert sessions.session_row(conn, row["session_id"])["last_turn_at"] is not None
    assert adapter.limit(conn, "o-1") is None  # the order is not paused for a crash


def test_a_usage_limit_mid_session_pauses_the_order(conn, made, fake_codex):
    """The host writes the limit entry; reconcile pauses the order from it, once (F19: the
    host no longer pauses it as well, so `attempts` counts the failure once)"""
    row = sessions.spawn(conn, "o-1", "lead", prompt="first")
    idle_after(conn, row, 1)
    fake_codex.queue(fail=LIMIT)
    sessions.resume(conn, row["session_id"], "second")
    st = idle_after(conn, row, 2)
    assert st["failure"]["code"] == "usage_limit" and st["failure"]["resets_at"]
    assert adapter.limit(conn, "o-1") is None  # not by the host
    [r] = [r for r in sessions.read_roster(conn) if r.short_id == row["session_id"]]
    d = sessions.reconcile_one(conn, row["session_id"], [r], pidless_since={},
                               blocked_since={})
    assert (d.action, d.reason) == ("error", "usage_limit")
    adapter.note_start_failure(conn, "o-1", d.reason or "", d.detail or "", time.time())
    held = adapter.limit(conn, "o-1")
    assert held is not None and held["attempts"] == 1
    assert held is not None and held["code"] == "usage_limit"
    assert abs(held["until"] - (st["failure"]["resets_at"] + adapter.RESET_MARGIN_S)) < 2
    order = conn.execute("SELECT state, reason FROM orders WHERE order_id = 'o-1'").fetchone()
    assert tuple(order) == ("paused", "usage_limit")
    hit = sessions.turn_usage_limit(str(hdir(row) / "transcript.jsonl"))
    assert hit is not None and "usage limit" in hit and "|" in hit
    [r] = [r for r in sessions.read_roster(conn) if r.short_id == row["session_id"]]
    assert r.state == "blocked"  # until the reset: reconcile's usage-limit path agrees
    d = sessions.reconcile_one(conn, row["session_id"], [r], pidless_since={},
                               blocked_since={})
    assert (d.action, d.reason) == ("error", "usage_limit")


def test_a_login_failure_at_start_is_auth_failed_and_leaves_nothing_running(conn, made,
                                                                          fake_codex):
    fake_codex.queue(stderr_fail="Not logged in. Run `codex login` or set CODEX_API_KEY.")
    with pytest.raises(sessions.AuthFailed):
        sessions.spawn(conn, "o-1", "lead", prompt="go")
    [row] = conn.execute("SELECT * FROM sessions").fetchall()
    assert row["state"] == "lost"
    assert host.live_pid(hdir(row)) is None
    assert adapter.limit(conn, "o-1") is None  # the caller (SessionsAdapter) pauses, once


def test_a_second_host_for_the_same_directory_exits(conn, made, fake_codex):
    row = sessions.spawn(conn, "o-1", "lead", prompt="first")
    first = idle_after(conn, row, 1)
    v = codex.VENDOR
    composed = hosted.HostedComposed(host.read_json(hdir(row) / "spec.json"), [], {}, "",
                                     files={"x": "y"})
    v._spawn(hdir(row), dict(os.environ), str(made.path), composed, None)  # noqa: SLF001
    time.sleep(host.LOCK_WAIT_S + 0.5)
    assert state(row)["pid"] == first["pid"] and host.alive(first["pid"])


# -- roster rows from host directories


def _host(root: Path, sid: str, **state_fields) -> Path:
    d = host.host_dir(root, CID, sid)
    d.mkdir(parents=True)
    host.write_json(d / "spec.json", {"vendor": "codex"})
    host.write_json(d / "state.json", {"vendor": "codex", "name": f"{CID}-lead-lead-1",
                                       "cwd": "/x", **state_fields})
    return d


def test_roster_rows_from_host_directories(tmp_path):
    _host(tmp_path, "s-1", vendor_session_id="th-1", pid=os.getpid(), status="busy")
    _host(tmp_path, "s-2", vendor_session_id=None, pid=None)  # no thread yet: not listed
    _host(tmp_path, "s-3", vendor_session_id="th-3", pid=999999999, status="busy")
    gone = _host(tmp_path, "s-4", vendor_session_id="th-4")
    (gone / hosted.REMOVED).write_text("")
    _host(tmp_path, "s-5", vendor_session_id="th-5", vendor="agy")
    rows = codex.VENDOR.roster(tmp_path, {})
    by = {r.short_id: r for r in rows}
    assert set(by) == {"s-1", "s-3"}
    # our own pid does not lead its own group here, so it reads as not a host
    assert by["s-3"].pid is None and by["s-3"].status == "" and by["s-3"].state == ""
    assert by["s-1"].session_id == "th-1" and by["s-1"].kind == "background"
    assert roster.select(rows) == rows  # cluster names


def _held(d: Path):
    """Hold a host directory's lock, as a live host does"""
    import fcntl

    lock = open(d / host.LOCK, "a")  # noqa: SIM115
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return lock


def test_a_usage_limit_row_is_blocked_only_until_its_reset(tmp_path):
    """A stand-in host per directory: a group leader whose command is `host run <dir>`"""
    procs, locks = [], []
    try:
        future = {"code": "usage_limit", "resets_at": time.time() + 600}
        past = {"code": "usage_limit", "resets_at": time.time() - 1}
        for sid, vsid, failure in (("s-1", "a", future), ("s-2", "b", past)):
            d = host.host_dir(tmp_path, CID, sid)
            p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", "host",
                                  "run", str(d)], start_new_session=True)
            procs.append(p)
            wait_for(lambda p=p: host.proc_start(p.pid) is not None)
            locks.append(_held(_host(tmp_path, sid, vendor_session_id=vsid, pid=p.pid,
                                     pid_start=host.proc_start(p.pid), status="idle",
                                     failure=failure)))
        by = {r.short_id: r for r in codex.VENDOR.roster(tmp_path, {})}
        assert by["s-1"].state == "blocked" and by["s-2"].state == ""
        assert by["s-1"].alive and by["s-1"].status == "idle"
    finally:
        for lock in locks:
            lock.close()
        for p in procs:
            p.kill()
            p.wait()


# -- tool calls through the composed hooks; mail to a working session


@pytest.fixture
def cluster_bin(tmp_path) -> str:
    """A `cluster` executable that is this checkout's (the hook command names it)"""
    path = tmp_path / "bin" / "cluster"
    path.parent.mkdir()
    path.write_text(f"#!/bin/sh\nexec {sys.executable} -m cluster \"$@\"\n")
    path.chmod(0o755)
    return str(path)


def test_a_refused_tool_call_never_runs_and_an_allowed_one_does(conn, made, fake_codex,
                                                              cluster_bin, tmp_path):
    outside = tmp_path / "outside" / "x.py"
    fake_codex.queue(tools=[
        {"tool_name": "shell",
         "tool_input": {"command": ["bash", "-lc", "git push origin HEAD:refs/heads/trunk"]}},
        {"tool_name": "apply_patch",
         "tool_input": {"input": f"*** Begin Patch\n*** Add File: {outside}\n+x\n"
                                 "*** End Patch"},
         "files": {str(outside): "x"}},
        {"tool_name": "web_search", "tool_input": {"q": "x"}},
        {"tool_name": "Bash", "tool_input": {"command": "git status --short"}},
    ])
    row = sessions.spawn(conn, "o-1", "lead", prompt="go", cluster_bin=cluster_bin)
    idle_after(conn, row, 1)
    runs = fake_codex.hook_runs()
    pre = [(r["tool"], r["code"]) for r in runs if r["event"] == "PreToolUse"]
    # the real CLI sends every shell call as `Bash {command}` (R1)
    assert pre == [("Bash", 2), ("apply_patch", 2), ("web_search", 2), ("Bash", 0)]
    refused = [r["stderr"] for r in runs if r["code"] == 2]
    assert "refused (push_role)" in refused[0]
    assert "refused (role_no_edit)" in refused[1] and "refused (vendor)" in refused[2]
    assert not outside.exists()
    assert [r["tool"] for r in runs if r["event"] == "PostToolUse"] == ["Bash"]
    rules = [json.loads(r["payload"])["rule"] for r in conn.execute(
        "SELECT payload FROM events WHERE type = 'guard_refused' ORDER BY id")]
    assert rules[:2] == ["push_role", "role_no_edit"]


def test_mail_to_a_working_session_goes_mid_turn(conn, made, fake_codex, cluster_bin):
    """R9 (probed): PostToolUse `additionalContext` reaches the Codex model, so mail to a
    working session goes with the next tool call's PostToolUse, as for Claude (reverses D34)"""
    fake_codex.queue(tools=[{"tool_name": "Bash", "tool_input": {"command": "sleep 2"}}])
    row = sessions.spawn(conn, "o-1", "lead", prompt="go", cluster_bin=cluster_bin)
    wait_for(lambda: state(row).get("status") == "busy")
    with db.write(conn):
        conn.execute("INSERT INTO messages (order_id, to_session_id, sender, body, created_at)"
                     " VALUES ('o-1', ?, 'client', 'use the v2 API', 1)", (row["session_id"],))
    idle_after(conn, row, 1)
    runs = fake_codex.hook_runs()
    assert [r["event"] for r in runs] == ["PreToolUse", "PostToolUse"]
    assert any("use the v2 API" in c["text"] for c in fake_codex.context())
    assert conn.execute("SELECT delivered_at FROM messages").fetchone()[0] is not None


def test_a_tool_calls_hook_never_replaces_the_canonical_transcript(conn, made, fake_codex):
    """D-b, D90: the first hook's payload names the Codex rollout; the store keeps the host's
    canonical transcript, recorded at composition, and the turn's usage is counted from it"""
    fake_codex.queue(tools=[{"tool_name": "Bash", "tool_input": {"command": "true"}}],
                     usage={"input_tokens": 1000, "cached_input_tokens": 0,
                            "cache_write_input_tokens": 0, "output_tokens": 30,
                            "reasoning_output_tokens": 0})
    row = sessions.spawn(conn, "o-1", "lead", prompt="go")
    idle_after(conn, row, 1)
    s = sessions.session_row(conn, row["session_id"])
    assert s["transcript_path"] == str(hdir(row) / "transcript.jsonl")
    sessions.record_usage(conn, row["session_id"])
    usage = json.loads(sessions.session_row(conn, row["session_id"])["usage"])
    assert usage["api_calls"] == 1 and usage["input"] == 1000


def test_a_hosted_session_has_its_transcript_before_any_hook(conn, made, fake_codex):
    """D-c, D90: a session stopped right after its start (a reviewer after its verdict, whose
    hooks named no transcript) is still counted from its host's transcript"""
    fake_codex.queue(hang=True)
    row = sessions.spawn(conn, "o-1", "lead", prompt="go")
    assert sessions.session_row(conn, row["session_id"])["transcript_path"] == str(
        hdir(row) / "transcript.jsonl")
    sessions.stop(conn, row["session_id"], wait=20)
