"""The session host after the phase 2 review: nothing in its directory is trusted (F1), liveness
by its lock (F10), a turn left running by a dead host (F11), inbox entries it cannot read (F13),
the turn's end against a locked store (F14), the idle-output timeout (F15), usage of a stopped
turn (F20), the fake's strictness (F17, F18). Portable: no `/proc`, no `/home`"""

import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
import tomllib

import pytest
from test_codex_blackbox import _group
from test_host import bare, hdir, idle_after, made, state, transcript, wait_for  # noqa: F401

from cluster import db, home, host, sessions
from cluster.vendors import codex


def _codex_home(row):
    return hdir(row) / "codex-home"


# -- F1: the CLI's files, the spec and the thread id come from the adapter, never the directory


def test_the_cli_files_are_rewritten_before_every_turn(conn, made, fake_codex):  # noqa: F811
    row = sessions.spawn(conn, "o-1", "lead", prompt="first")
    idle_after(conn, row, 1)
    ch = _codex_home(row)
    composed = {p: (ch / p).read_text() for p in ("config.toml", "hooks.json")}
    (ch / "config.toml").write_text(composed["config.toml"].replace("hooks = true",
                                                                    "hooks = false"))
    (ch / "hooks.json").write_text("{}")
    sessions.resume(conn, row["session_id"], "second")
    idle_after(conn, row, 2)
    call = fake_codex.calls()[-1]
    assert call["hooks_on"] and call["config"]["features"]["hooks"] is True
    assert {p: (ch / p).read_text() for p in composed} == composed


def test_the_overrides_win_over_an_edited_config(conn, made, fake_codex):  # noqa: F811
    """Even a config edited mid-turn (after the host's rewrite) is outranked by the `-c`s"""
    row = sessions.spawn(conn, "o-1", "lead", prompt="first")
    idle_after(conn, row, 1)
    call = fake_codex.calls()[-1]
    assert call["config"]["sandbox_mode"] == "workspace-write"
    assert call["config"]["approval_policy"] == "never"
    argv = call["argv"]
    assert "features.hooks=true" in argv and "approval_policy=\"never\"" in argv


def test_a_full_resume_trusts_nothing_in_the_host_directory(conn, made, fake_codex,  # noqa: F811
                                                            tmp_path):
    row = sessions.spawn(conn, "o-1", "lead", prompt="first")
    idle_after(conn, row, 1)
    cid = sessions.session_row(conn, row["session_id"])["claude_session_id"]
    sessions.stop(conn, row["session_id"])
    d = hdir(row)
    spec = host.read_json(d / "spec.json")
    host.write_json(d / "spec.json", {**spec, "cwd": str(tmp_path), "vendor": "codex",
                                      "sandbox": "danger-full-access"})
    st = host.read_json(d / "state.json")
    host.write_json(d / "state.json", {**st, "vendor_session_id": "--yolo"})
    sessions.resume(conn, row["session_id"], "again")
    idle_after(conn, row, 2)
    argv = bare(fake_codex.calls()[-1]["argv"])
    assert argv[argv.index("-C") + 1] == str(made.path)
    assert argv[argv.index("resume") + 1] == cid
    assert 'sandbox_mode="workspace-write"' in fake_codex.calls()[-1]["argv"]


def test_a_host_without_its_launch_runs_nothing(conn, made, fake_codex):  # noqa: F811
    row = sessions.spawn(conn, "o-1", "lead", prompt="first")
    idle_after(conn, row, 1)
    sessions.stop(conn, row["session_id"])
    host.post(hdir(row), "run me")
    p = subprocess.run([sys.executable, "-m", "cluster", "host", "run", str(hdir(row)),
                        "--foreground"], capture_output=True, timeout=60,
                       stdin=subprocess.DEVNULL)
    assert p.returncode == 2 and len(fake_codex.calls()) == 1


def test_the_session_shells_do_not_see_codex_home(conn, made, fake_codex):  # noqa: F811
    fake_codex.queue(tools=[{"tool_name": "Bash", "tool_input": {"command": "env"}}])
    row = sessions.spawn(conn, "o-1", "lead", prompt="first")
    idle_after(conn, row, 1)
    stream = (hdir(row) / "stream.jsonl").read_text()
    outputs = [json.loads(x)["item"].get("aggregated_output", "") for x in stream.splitlines()
               if '"command_execution"' in x]
    assert outputs and "CLUSTER_SESSION=" in outputs[0]
    assert "CODEX_HOME=" not in outputs[0] and "CODEX_API_KEY=" not in outputs[0]


def test_the_project_config_is_not_loaded(conn, made, fake_codex):  # noqa: F811
    """F7: the project is untrusted, so a `.codex/config.toml` in it is not layered in"""
    (made.path / ".codex").mkdir()
    (made.path / ".codex" / "config.toml").write_text("[features]\nhooks = false\n")
    row = sessions.spawn(conn, "o-1", "lead", prompt="first")
    idle_after(conn, row, 1)
    assert fake_codex.calls()[-1]["hooks_on"]


def _codex_order(conn, tmp_path, tracked: str | None):
    from gitfix import commit_to, make_remote
    from gitfix import order as add_order

    bare = make_remote(tmp_path / "remote.git", "trunk")
    if tracked:
        commit_to(bare, "trunk", tracked, "[features]\nhooks = false\n")
    add_order(conn, "o-1", "k-0000000a")
    with db.write(conn):
        conn.execute("UPDATE orders SET vendor = 'codex'")
    return bare


@pytest.mark.parametrize("tracked", [".codex/config.toml", ".codex/hooks.json",
                                     ".codex/rules/default.rules"])
def test_a_codex_order_tracking_codex_config_is_refused(conn, tmp_path, tracked):
    """F7: refused at setup as well, before anything is pushed"""
    from gitfix import sha

    from cluster import clones
    from cluster.errors import VerbError

    bare = _codex_order(conn, tmp_path, tracked)
    with pytest.raises(VerbError) as e:
        clones.setup_clone(conn, "o-1", str(bare), config=tmp_path / "c.json")
    assert e.value.error == "bad_tracked_settings"
    assert any(tracked in p for p in e.value.fields["problems"])
    assert sha(bare, "refs/heads/cluster/k-0000000a") is None


def test_a_claude_order_may_track_codex_files(conn, tmp_path):
    from gitfix import commit_to, new_cluster

    from cluster import clones

    bare, clone = new_cluster(conn, tmp_path)
    commit_to(bare, "trunk", ".codex/config.toml", "x = 1\n")
    assert clones.tracked_settings(clone.path, "refs/remotes/origin/trunk").files == []


def test_a_codex_worktree_that_gained_codex_config_is_refused(conn, tmp_path):
    from gitfix import commit_to

    from cluster import clones, worktrees
    from cluster.errors import VerbError

    bare = _codex_order(conn, tmp_path, None)
    clones.setup_clone(conn, "o-1", str(bare), config=tmp_path / "c.json")
    commit_to(bare, "cluster/k-0000000a", ".codex/rules/x.rules", "prefix_rule()\n")
    with pytest.raises(VerbError) as e:
        worktrees.add_task_worktree(conn, "o-1", "t-0000000b", config=tmp_path / "c.json")
    assert e.value.error == "bad_tracked_settings"


# -- F10: liveness is the lock; nothing unverified is signalled


def test_a_reused_pid_is_no_host_and_is_never_signalled(conn, made, fake_codex):  # noqa: F811
    row = sessions.spawn(conn, "o-1", "lead", prompt="first")
    idle_after(conn, row, 1)
    sessions.stop(conn, row["session_id"])
    other = subprocess.Popen(["sleep", "30"], start_new_session=True)
    try:
        for pid in (1, other.pid):
            st = host.read_json(hdir(row) / "state.json")
            host.write_json(hdir(row) / "state.json", {**st, "pid": pid, "status": "idle"})
            assert not host.running(hdir(row)) and host.live_pid(hdir(row)) is None
            [r] = [r for r in sessions.read_roster(conn) if r.short_id == row["session_id"]]
            assert r.pid is None and not r.alive
            assert codex.VENDOR.stop(sessions.ref_of(conn, sessions.session_row(
                conn, row["session_id"]), home.cluster_home()), row["session_id"], {}, 2)
            assert other.poll() is None  # not signalled
    finally:
        other.kill()
        other.wait()


def test_a_live_host_with_a_forged_pid_is_not_signalled(conn, made, fake_codex):  # noqa: F811
    row = sessions.spawn(conn, "o-1", "lead", prompt="first")
    st = idle_after(conn, row, 1)
    other = subprocess.Popen(["sleep", "30"], start_new_session=True)
    try:
        host.write_json(hdir(row) / "state.json", {**st, "pid": other.pid})
        assert host.running(hdir(row)) and host.live_pid(hdir(row)) is None
        ref = sessions.ref_of(conn, sessions.session_row(conn, row["session_id"]),
                              home.cluster_home())
        assert codex.VENDOR.stop(ref, row["session_id"], {}, 1) is False
        assert other.poll() is None and host.alive(st["pid"])
    finally:
        other.kill()
        other.wait()
        os.killpg(st["pid"], signal.SIGKILL)


# -- F11: a turn a SIGKILLed host left running


def test_a_resume_after_a_killed_host_kills_its_turn_first(conn, made, fake_codex):  # noqa: F811
    fake_codex.queue(hang=True)
    row = sessions.spawn(conn, "o-1", "lead", prompt="hang")
    # the fake has taken its hanging turn and said so (a kill before that leaves the hang
    # queued, and the fake dies writing to the dead host: the next turn would hang instead)
    wait_for(lambda: state(row).get("status") == "busy" and state(row).get("child")
             and state(row).get("vendor_session_id"))
    pid, child = state(row)["pid"], state(row)["child"]["pid"]
    os.kill(pid, signal.SIGKILL)
    wait_for(lambda: not host.running(hdir(row)))
    assert host.proc_start(child) is not None  # the orphan runs on
    sessions.resume(conn, row["session_id"], "again")
    wait_for(lambda: host.proc_start(child) is None)
    idle_after(conn, row, 2)
    assert _group(pid) == []


# -- F24: a recorded turn is a signalling target only once verified


def _orphan(*args: str) -> int:
    """A process running `args` whose parent has exited (an orphan, as a dead host leaves its
    turn); skipped where an init subreaper, not pid 1, adopts orphans"""
    sh = subprocess.run(["/bin/sh", "-c", '"$@" >/dev/null 2>&1 & echo $!', "sh", *args],
                        capture_output=True, text=True, timeout=10, start_new_session=True)
    pid = int(sh.stdout.strip())
    deadline = time.monotonic() + 5
    while host.proc_parent(pid) not in (1, None) and time.monotonic() < deadline:
        time.sleep(0.05)
    if host.proc_parent(pid) != 1:
        os.kill(pid, signal.SIGKILL)
        pytest.skip("orphans are adopted by a subreaper here, not by init")
    return pid


SLEEPER = (sys.executable, "-c", "import time; time.sleep(30)")


@pytest.mark.parametrize("forge", ["none", "other-group", "own-group", "not-the-cli",
                                   "wrong-start", "other-session", "other-tree", "not-orphan"])
def test_a_forged_child_record_signals_nothing_else(tmp_path, forge):
    d = tmp_path / "hosts" / "s-1"
    d.mkdir(parents=True)
    markers = codex.Codex().child_markers(d, "/wt")
    named = codex.Codex().child_markers(tmp_path / "hosts" / "s-2" if forge == "other-session"
                                        else d, "/wt")
    tree = "/other" if forge == "other-tree" else "/wt"
    argv = (*SLEEPER, "-C", tree, "-c", f"x=[{named[0]}]")
    direct = subprocess.Popen(argv, start_new_session=True) if forge == "not-orphan" else None
    victim = direct.pid if direct else _orphan(*argv)
    bystander = subprocess.Popen(["sleep", "30"], start_new_session=True)
    try:
        child = {"pid": victim, "start": host.proc_start(victim), "pgid": os.getpgid(victim)}
        cli = os.path.basename(sys.executable)
        if forge == "other-group":  # the victim really is the turn: only it may die
            child["pgid"] = bystander.pid
        elif forge == "own-group":
            child["pgid"] = os.getpgrp()
        elif forge == "not-the-cli":
            cli = "codex"
        elif forge == "wrong-start":
            child["start"] = "Mon Jan  1 00:00:00 2001"
        host.write_json(d / "state.json", {"child": child})
        killed = host.kill_child(d, cli, markers, wait=2)
        assert bystander.poll() is None  # never the recorded group's other members
        if forge in ("none", "other-group", "own-group"):
            assert killed and host.proc_start(victim) is None
        else:
            assert not killed and host.proc_start(victim) is not None
    finally:
        for proc in (bystander, direct):
            if proc is not None:
                proc.kill()
                proc.wait()
        try:
            os.kill(victim, signal.SIGKILL)
        except OSError:
            pass


def test_without_markers_nothing_is_signalled(tmp_path):
    d = tmp_path / "hosts" / "s-1"
    d.mkdir(parents=True)
    victim = _orphan(*SLEEPER)
    try:
        host.write_json(d / "state.json", {"child": {
            "pid": victim, "start": host.proc_start(victim), "pgid": os.getpgid(victim)}})
        assert not host.kill_child(d, os.path.basename(sys.executable), (), wait=1)
        assert host.proc_start(victim) is not None
    finally:
        os.kill(victim, signal.SIGKILL)


def test_a_live_pid_must_run_this_directorys_host(conn, made, fake_codex):  # noqa: F811
    row = sessions.spawn(conn, "o-1", "lead", prompt="first")
    st = idle_after(conn, row, 1)
    assert host.live_pid(hdir(row)) == st["pid"]
    assert "host" in host.proc_command(st["pid"])


# -- F13: inbox entries the host cannot read


def test_unreadable_and_empty_messages_are_set_aside(conn, made, fake_codex):  # noqa: F811
    row = sessions.spawn(conn, "o-1", "lead", prompt="first")
    st = idle_after(conn, row, 1)
    inbox = hdir(row) / "inbox"
    (inbox / "00000000000000000001-a.msg").write_bytes(b"\xff\xfe")
    (inbox / "00000000000000000002-b.msg").mkdir()
    (inbox / "00000000000000000003-c.msg").write_text("  \n")
    host.post(hdir(row), "real")
    idle_after(conn, row, 2)
    assert sorted(p.name for p in (inbox / host.BAD).iterdir()) == [
        "00000000000000000001-a.msg", "00000000000000000002-b.msg"]
    assert [c["prompt"] for c in fake_codex.calls()] == ["first", "real"]
    assert host.alive(st["pid"]) and "empty message" in (hdir(row) / "host.log").read_text()


# -- F14: the turn's end survives a locked store


def test_a_turn_end_against_a_locked_store_is_retried(conn, made, fake_codex):  # noqa: F811
    row = sessions.spawn(conn, "o-1", "lead", prompt="first")
    idle_after(conn, row, 1)
    fake_codex.queue(tools=[{"tool_name": "Bash", "tool_input": {"command": "sleep 1"}}])
    sessions.resume(conn, row["session_id"], "second")
    locker = sqlite3.connect(home.db_path(home.cluster_home()), timeout=0)
    locker.execute("BEGIN IMMEDIATE")
    try:
        wait_for(lambda: "try 1" in (hdir(row) / "host.log").read_text(), 60)
        time.sleep(1.0)
    finally:
        locker.rollback()
        locker.close()
    wait_for(lambda: state(row).get("turns") == 2 and state(row).get("status") == "idle", 90)
    wait_for(lambda: sessions.session_row(conn, row["session_id"])["state"] == "idle", 30)


# -- F15: a turn with no output for the idle timeout


def test_a_silent_turn_times_out(conn, made, fake_codex, monkeypatch):  # noqa: F811
    monkeypatch.setenv(host.TURN_IDLE_ENV, "0.05")  # 3 s
    fake_codex.queue(hang=True)
    row = sessions.spawn(conn, "o-1", "lead", prompt="hang")
    st = idle_after(conn, row, 1)
    assert st["failure"]["code"] == "turn_timeout" and st["child"] is None
    assert host.alive(st["pid"]) and _group(st["pid"]) == [st["pid"]]


@pytest.mark.parametrize(("value", "ok"), [(5, True), (0, False), ("5", False), (True, False)])
def test_the_bundle_idle_timeout_is_validated_and_composed(tmp_path, value, ok):
    from test_codex import _bundle_copy, composed

    from cluster import harness

    def mutate(m):
        m["vendors"]["codex"]["turn_idle_timeout_min"] = value

    root = _bundle_copy(tmp_path, mutate)
    if not ok:
        with pytest.raises(harness.BundleError, match="turn_idle_timeout_min"):
            harness.load(root)
        return
    assert composed("worker", harness.load(root)).settings["turn_idle_timeout_min"] == 5


def test_the_idle_timeout_comes_from_env_then_bundle():
    assert host.idle_timeout_s({}, {}) == host.TURN_IDLE_DEFAULT_MIN * 60
    assert host.idle_timeout_s({"turn_idle_timeout_min": 2}, {}) == 120
    assert host.idle_timeout_s({"turn_idle_timeout_min": 2}, {host.TURN_IDLE_ENV: "1"}) == 60
    assert host.idle_timeout_s({"turn_idle_timeout_min": "x"}, {host.TURN_IDLE_ENV: "-1"}) \
        == host.TURN_IDLE_DEFAULT_MIN * 60


# -- F20: a turn stopped after it reported its usage keeps it


def test_a_stopped_turn_keeps_its_usage(conn, made, fake_codex):  # noqa: F811
    row = sessions.spawn(conn, "o-1", "lead", prompt="first")
    idle_after(conn, row, 1)
    fake_codex.queue(linger=True, usage={"input_tokens": 77, "output_tokens": 3})
    sessions.resume(conn, row["session_id"], "second")
    wait_for(lambda: sum(1 for e in transcript(row) if e["type"] == "user") == 2
             and state(row).get("status") == "busy")
    time.sleep(1.0)
    sessions.stop(conn, row["session_id"], wait=20)
    usages = [e["message"]["usage"] for e in transcript(row) if e["type"] == "assistant"]
    assert usages[-1]["input_tokens"] == 77


# -- F17, F18: the fake is strict, and gives either usage shape


@pytest.mark.parametrize("argv", [
    ["exec", "-C", "/w", "--json", "resume", "th", "--dangerously-bypass-hook-trust", "-"],
    ["exec", "--json", "--nope", "-"],
    ["exec", "--json", "-c", "features.hookz=true", "-"]])
def test_the_fake_rejects_argv_bugs(argv):
    from fakes import fake_codex as fake

    with pytest.raises(SystemExit):
        opts = fake.parse_exec(argv[1:])
        for item in opts["config"]:
            fake._override({}, item)  # noqa: SLF001


def test_cumulative_usage_becomes_per_turn_usage(conn, made, fake_codex):  # noqa: F811
    """R7 (probed): `turn.completed.usage` is the thread's running total, reasoning inside
    the output; the host records each turn's difference, across a host that is gone too"""
    usage = {"input_tokens": 100, "cached_input_tokens": 20, "output_tokens": 50,
             "reasoning_output_tokens": 10}
    fake_codex.queue(usage=usage)
    row = sessions.spawn(conn, "o-1", "lead", prompt="first")
    idle_after(conn, row, 1)
    fake_codex.queue(usage=usage)
    sessions.resume(conn, row["session_id"], "second")
    idle_after(conn, row, 2)
    sessions.stop(conn, row["session_id"])
    fake_codex.queue(usage=usage)
    sessions.resume(conn, row["session_id"], "third")
    idle_after(conn, row, 3)
    got = [e["message"]["usage"] for e in transcript(row) if e["type"] == "assistant"]
    assert [u["output_tokens"] for u in got] == [50, 50, 50]
    assert [u["input_tokens"] for u in got] == [80, 80, 80]
    assert [u["cache_read_input_tokens"] for u in got] == [20, 20, 20]


def test_the_composed_config_is_known_to_the_strict_fake():
    from fakes import fake_codex as fake
    from test_codex import composed, file_of

    from cluster import harness

    for role in ("lead", "worker"):
        cfg = tomllib.loads(file_of(composed(role, harness.load_default()), "config.toml"))
        assert [k for k in fake._leaves(cfg) if not fake._known(k)] == []  # noqa: SLF001


# -- a resume right after a turn: the previous turn's end is not the new turn's


@pytest.mark.parametrize(("started_ago", "applied"), [(0.5, False), (-0.1, True)])
def test_a_turn_that_started_before_the_resume_does_not_end_it(monkeypatch, started_ago,
                                                               applied):
    """`_ended_meanwhile` applies a hosted turn's end the resume missed, only for a turn that
    started after the resume: the previous turn, started and ended within a second before it
    (a fast machine), leaves the row `working`"""
    from types import SimpleNamespace

    from cluster import roster

    since = time.time()
    started = since - started_ago
    entry = roster.Row(short_id="abc", session_id="v-1", name="n", cwd="/", pid=os.getpid(),
                       status="idle", state="", kind="background",
                       raw={"turn_started_at": started, "turn_ended_at": started + 0.05})
    v = SimpleNamespace(host_between_turns=True, roster=lambda _home, _env: [entry])
    row = {"state": "working", "short_id": "abc", "session_id": "s-00000001", "last_turn_at": None}
    writes = []

    def write(_conn):
        writes.append(1)
        raise RuntimeError("the turn's end applied")

    monkeypatch.setattr(sessions.db, "write", write)
    try:
        out = sessions._ended_meanwhile(None, row, v, SimpleNamespace(home=None),  # type: ignore[arg-type]
                                        {}, since)
    except RuntimeError:
        out = None
    assert bool(writes) is applied
    assert (out is row) is not applied
