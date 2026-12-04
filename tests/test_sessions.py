"""Sessions on the fake CLI (design 3.2, 3.4; step 8): spawn, resume, stop, reconcile, the
agent check, start failures, mail, the cleanup seam"""

import json
import os
import subprocess
import time

import pytest
from gitfix import new_cluster

from cluster import db, events, harness, machines, roster, sessions, trust, worktrees
from cluster.errors import VerbError

CID = "k-0000000a"
TASK = "t-0000000b"


@pytest.fixture
def made(conn, tmp_path, fake_claude):
    """An order with its clone, trusted where the fake `claude` looks"""
    _, clone = new_cluster(conn, tmp_path, config=trust.config_path())
    return clone


@pytest.fixture
def task(conn, made):
    with db.write(conn):
        conn.execute("INSERT INTO tasks (task_id, order_id, kind, title, brief, state, branch,"
                     " created_at, updated_at) VALUES (?, 'o-1', 'work', 'Fix it',"
                     " 'Fix the thing.', 'running', ?, 1, 1)",
                     (TASK, f"work/{CID}/{TASK}"))
    return worktrees.add_task_worktree(conn, "o-1", TASK, config=trust.config_path())


def crash_cli_start(conn, monkeypatch, attr="_claude"):
    """The supervisor dies at `attr` during a lead spawn"""
    with monkeypatch.context() as m:
        m.setattr(sessions, attr, lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt()))
        with pytest.raises(KeyboardInterrupt):
            sessions.spawn(conn, "o-1", "lead")


def claude(cmd: str, cwd=None) -> None:
    subprocess.run(["sh", "-c", f"claude {cmd}"], cwd=cwd, capture_output=True, check=False)


def bg_calls(fake):
    return [c["argv"] for c in fake.calls() if "--bg" in c["argv"]]


def starts(fake):
    return [a for a in bg_calls(fake) if "--resume" not in a]


def resumes(fake):
    return [a for a in bg_calls(fake) if "--resume" in a]


def assert_bare(fake):
    """No resume ever carries a flag: `--bg --resume <id> -- <message>` only (step 6)"""
    for argv in resumes(fake):
        assert argv[:3] == ["--bg", "--resume", argv[2]] and argv[3] == "--", argv


def to_state(conn, sid, to):
    with db.write(conn):
        row = sessions.session_row(conn, sid)
        machines.move_session(conn, sid, row["state"], to)


def session_events(conn, sid):
    rows = conn.execute("SELECT payload FROM events WHERE type = 'session' ORDER BY id")
    return [p for p in (json.loads(r["payload"]) for r in rows) if p["session_id"] == sid]


# -- spawn


def test_spawn_starts_the_lead_with_the_composed_flags_and_records_it(conn, made, fake_claude,
                                                                      monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_SIMPLE", "1")  # on the scrub list
    row = sessions.spawn(conn, "o-1", "lead", prompt="Lead this order.")
    assert row["name"] == f"{CID}-lead-lead-1" and row["state"] == "spawning"
    assert row["role"] == "lead" and row["task_id"] is None
    assert row["cwd"] == str(made.path)
    assert (row["bundle"], row["model"], row["effort"]) == ("default@1", "opus", "high")
    live = fake_claude.row(row["short_id"])
    assert live["sessionId"] == row["claude_session_id"] and live["name"] == row["name"]
    [argv] = starts(fake_claude)
    flags = argv[3:argv.index("--")]
    assert argv[:3] == ["--bg", "-n", row["name"]] and argv[-1] == "Lead this order."
    assert flags[flags.index("--settings") + 1] == row["settings_path"]
    assert flags[flags.index("--agent") + 1] == "cluster-lead"
    assert "--setting-sources" in flags and "--no-chrome" in flags
    settings = json.loads(open(row["settings_path"]).read())
    assert settings["env"]["CLUSTER_SESSION"] == row["session_id"]
    assert "CLAUDE_CODE_SIMPLE" not in live["_env"]
    assert fake_claude.hook_payload(row["short_id"])["agent_type"] == "cluster-lead"
    assert [e["state"] for e in session_events(conn, row["session_id"])] == ["spawning"]


def test_spawn_is_idempotent(conn, made, fake_claude):
    one = sessions.spawn(conn, "o-1", "lead")
    two = sessions.spawn(conn, "o-1", "lead")
    assert one["session_id"] == two["session_id"] and len(starts(fake_claude)) == 1


def test_a_worker_starts_in_its_worktree_on_its_branch(conn, made, task, fake_claude):
    lead = sessions.spawn(conn, "o-1", "lead")
    row = sessions.spawn(conn, "o-1", "worker", TASK, parent_session_id=lead["session_id"])
    assert row["name"] == f"{CID}-worker-{TASK}-1" and row["cwd"] == str(task)
    assert row["parent_session_id"] == lead["session_id"]
    env = json.loads(open(row["settings_path"]).read())["env"]
    assert env["CLUSTER_BRANCH"] == f"work/{CID}/{TASK}" and env["CLUSTER_ROLE"] == "worker"
    assert "Fix the thing." in fake_claude.transcript(row["short_id"])[0]["message"]["content"]


def test_roles_and_tasks_must_match(conn, made, fake_claude):
    with pytest.raises(VerbError):
        sessions.spawn(conn, "o-1", "lead", TASK)
    with pytest.raises(VerbError):
        sessions.spawn(conn, "o-1", "worker")
    with pytest.raises(VerbError) as e:
        with db.write(conn):
            conn.execute("INSERT INTO tasks (task_id, order_id, kind, title, brief, state,"
                         " created_at, updated_at) VALUES (?, 'o-1', 'work', 't', 'b',"
                         " 'running', 1, 1)", ("t-0000000c",))
        sessions.spawn(conn, "o-1", "worker", "t-0000000c")  # no worktree yet
    assert e.value.error == "no_worktree"


def test_crash_between_start_and_record_adopts_by_name_on_retry(conn, made, fake_claude,
                                                                monkeypatch):
    crash_cli_start(conn, monkeypatch, "_record_ids")  # dies after the CLI started it
    row = conn.execute("SELECT * FROM sessions").fetchone()
    assert row["state"] == "spawning" and row["claude_session_id"] is None
    again = sessions.spawn(conn, "o-1", "lead")
    assert again["session_id"] == row["session_id"]
    assert len(starts(fake_claude)) == 1 and len(fake_claude.rows()) == 1
    assert again["claude_session_id"] == fake_claude.rows()[0]["sessionId"]


def test_crash_between_record_and_start_starts_once_on_retry(conn, made, fake_claude,
                                                             monkeypatch):
    crash_cli_start(conn, monkeypatch)
    assert fake_claude.rows() == []
    row = sessions.spawn(conn, "o-1", "lead")
    assert len(starts(fake_claude)) == 1 and row["short_id"] == fake_claude.rows()[0]["id"]


def test_reconcile_adopts_an_unrecorded_start_by_name(conn, made, fake_claude, monkeypatch):
    crash_cli_start(conn, monkeypatch, "_record_ids")
    sid = conn.execute("SELECT session_id FROM sessions").fetchone()[0]
    d = sessions.reconcile_one(conn, sid, roster.read())
    assert d.action == "adopted"
    assert sessions.session_row(conn, sid)["claude_session_id"] == fake_claude.rows()[0][
        "sessionId"]


def test_a_duplicate_name_is_refused_and_lost(conn, made, fake_claude, monkeypatch):
    crash_cli_start(conn, monkeypatch)
    name = f"{CID}-lead-lead-1"
    for _ in range(2):  # two sessions under the name (a forked copy shares it)
        claude(f"--bg -n {name} -- x", cwd=made.path)
    assert len(roster.by_name(roster.read(), name)) == 2
    with pytest.raises(sessions.DuplicateName):
        sessions.spawn(conn, "o-1", "lead")
    assert conn.execute("SELECT state FROM sessions").fetchone()[0] == "lost"


def test_spawning_without_a_roster_entry_is_respawned_once_then_lost(conn, made, fake_claude,
                                                                     monkeypatch):
    crash_cli_start(conn, monkeypatch)
    row = conn.execute("SELECT * FROM sessions").fetchone()
    sid, t0 = row["session_id"], row["created_at"]
    assert sessions.reconcile_one(conn, sid, [], now=t0 + 10).action == "wait"
    d = sessions.reconcile_one(conn, sid, [], now=t0 + 61)
    assert d.action == "respawned" and len(starts(fake_claude)) == 1
    with db.write(conn):  # as if that start never registered either
        conn.execute("UPDATE sessions SET claude_session_id = NULL, short_id = NULL")
    fake_claude.kill_all()
    for r in fake_claude.rows():
        claude(f"rm {r['id']}")
    d = sessions.reconcile_one(conn, sid, [], now=t0 + 200)
    assert (d.action, d.reason) == ("lost", "spawn_timeout")


# -- start failures: each a named error and the session event's reason


@pytest.mark.parametrize("text,error", [
    ("Claude usage limit reached. Your limit resets 5pm (UTC)", sessions.UsageLimit),
    ("Failed to authenticate. API Error: 401", sessions.AuthFailed),
    ("Please run /login", sessions.AuthFailed),
    ("something else broke", sessions.StartFailed),
])
def test_start_failures_map_to_named_errors(conn, made, fake_claude, text, error):
    fake_claude.configure(start_error=text)
    with pytest.raises(error) as e:
        sessions.spawn(conn, "o-1", "lead")
    assert type(e.value) is error
    row = conn.execute("SELECT * FROM sessions").fetchone()
    assert row["state"] == "lost"
    assert session_events(conn, row["session_id"])[-1]["reason"] == error.code


def test_untrusted_workspace_is_its_own_error(conn, made, fake_claude):
    trust.untrust(conn, "o-1")
    with pytest.raises(sessions.WorkspaceNotTrusted) as e:
        sessions.spawn(conn, "o-1", "lead")
    assert e.value.error == "workspace_not_trusted"


def test_cli_missing_is_its_own_error(conn, made, fake_claude):
    env = {**os.environ, "PATH": "/nonexistent"}
    with pytest.raises(sessions.CliMissing) as e:
        sessions.spawn(conn, "o-1", "lead", env=env)
    assert e.value.error == "cli_missing"
    sid = conn.execute("SELECT session_id FROM sessions").fetchone()[0]
    assert session_events(conn, sid)[-1] | {"state": "lost", "reason": "cli_missing"} == \
        session_events(conn, sid)[-1]


def test_guard_and_trust_are_ensured_right_before_spawning(conn, made, fake_claude):
    from cluster import gitcmd
    gitcmd.run("config", "core.hooksPath", "/tmp/elsewhere", cwd=made.path)
    trust.untrust(conn, "o-1")
    trust.trust_dirs(conn, "o-1", [made.path])
    from cluster.trust import _unset, _update, config_path  # a concurrent writer drops it
    _update(config_path(), _unset([str(made.path.resolve())]), lambda d: True, None)
    sessions.spawn(conn, "o-1", "lead")
    assert trust.is_trusted(made.path)
    refused = [json.loads(r[0]) for r in conn.execute(
        "SELECT payload FROM events WHERE type = 'guard_refused'")]
    assert refused and refused[0]["rule"] == "guard_repaired"
    assert "core.hooksPath" in refused[0]["tampered"]


# -- the agent check


def test_the_role_is_checked_from_the_first_hook_payload(conn, made, fake_claude):
    row = sessions.spawn(conn, "o-1", "lead")
    payload = fake_claude.hook_payload(row["short_id"])
    assert sessions.check_agent(conn, row["session_id"], payload.get("agent_type"))
    assert sessions.session_row(conn, row["session_id"])["state"] == "spawning"


def test_a_missing_agent_definition_is_detected_and_the_session_stopped(conn, made,
                                                                        fake_claude):
    row = sessions.spawn(conn, "o-1", "lead")
    # step 6: with no definition found the payload has no `agent_type`
    assert not sessions.check_agent(conn, row["session_id"], None)
    after = sessions.session_row(conn, row["session_id"])
    assert after["state"] == "lost" and after["stopped_at"] is not None
    assert "pid" not in fake_claude.row(row["short_id"])
    last = session_events(conn, row["session_id"])[-1]
    assert (last["reason"], last["agent_type"], last["expected"]) == (
        "agent_missing", None, "cluster-lead")


def test_another_agent_type_is_refused_too(conn, made, fake_claude):
    row = sessions.spawn(conn, "o-1", "lead")
    assert not sessions.check_agent(conn, row["session_id"], "general-purpose")


# -- resume


@pytest.fixture
def idle_lead(conn, made, fake_claude):
    row = sessions.spawn(conn, "o-1", "lead")
    to_state(conn, row["session_id"], "idle")
    return sessions.session_row(conn, row["session_id"])


def test_resume_of_a_live_idle_session_stops_it_then_resumes_bare(conn, idle_lead,
                                                                  fake_claude):
    sid, short = idle_lead["session_id"], idle_lead["short_id"]
    assert "pid" in fake_claude.row(short)
    row = sessions.resume(conn, sid, "Two tasks integrated.")
    assert row["state"] == "working" and row["stopped_at"] is None
    assert resumes(fake_claude) == [["--bg", "--resume", idle_lead["claude_session_id"], "--",
                                     "Two tasks integrated."]]
    calls = [c["argv"][0] for c in fake_claude.calls()]
    assert calls.index("stop") < max(i for i, c in enumerate(fake_claude.calls())
                                     if "--resume" in c["argv"])
    assert len(fake_claude.rows()) == 1 and "pid" in fake_claude.row(short)
    assert fake_claude.transcript(short)[-1]["message"]["content"] == "Two tasks integrated."


def test_a_session_we_stopped_is_resumed_without_another_stop(conn, idle_lead, fake_claude):
    sessions.stop(conn, idle_lead["session_id"])
    stops = sum(c["argv"][0] == "stop" for c in fake_claude.calls())
    sessions.resume(conn, idle_lead["session_id"], "go on")
    assert sum(c["argv"][0] == "stop" for c in fake_claude.calls()) == stops
    assert_bare(fake_claude)


def test_resume_refused_when_saved_options_lack_our_settings(conn, idle_lead, fake_claude):
    path = fake_claude.job_state_path(idle_lead["short_id"])
    data = json.loads(path.read_text())
    i = data["respawnFlags"].index("--settings")
    del data["respawnFlags"][i:i + 2]
    path.write_text(json.dumps(data))
    with pytest.raises(sessions.ResumeRefused):
        sessions.resume(conn, idle_lead["session_id"], "x")
    assert sessions.session_row(conn, idle_lead["session_id"])["state"] == "lost"
    assert resumes(fake_claude) == []
    assert session_events(conn, idle_lead["session_id"])[-1]["reason"] == \
        "settings_not_carried"


def test_resume_refused_when_not_in_the_roster(conn, idle_lead, fake_claude):
    claude(f"rm {idle_lead['short_id']}")
    with pytest.raises(sessions.ResumeRefused):
        sessions.resume(conn, idle_lead["session_id"], "x")
    assert resumes(fake_claude) == []  # never with flags, never at all
    assert sessions.session_row(conn, idle_lead["session_id"])["state"] == "lost"


def test_a_fork_is_detected_removed_and_lost(conn, idle_lead, fake_claude):
    fake_claude.set_resume("fork")
    with pytest.raises(sessions.ResumeForked) as e:
        sessions.resume(conn, idle_lead["session_id"], "x")
    copy = e.value.fields["copy"]
    assert copy != idle_lead["short_id"]
    assert [r["id"] for r in fake_claude.rows()] == [idle_lead["short_id"]]
    assert sessions.session_row(conn, idle_lead["session_id"])["state"] == "lost"
    assert_bare(fake_claude)


def test_send_delivers_pending_mail_by_resume(conn, idle_lead, fake_claude):
    with db.write(conn):
        conn.execute("INSERT INTO messages (order_id, to_session_id, sender, body, created_at)"
                     " VALUES ('o-1', NULL, 'client', 'Please hurry.', 1)")
    assert sessions.send(conn, idle_lead["session_id"]) == [1]
    msg = conn.execute("SELECT delivered_at, via FROM messages").fetchone()
    assert msg["delivered_at"] is not None and msg["via"] == "resume"
    assert "Please hurry." in fake_claude.transcript(idle_lead["short_id"])[-1]["message"][
        "content"]
    assert sessions.send(conn, idle_lead["session_id"]) == []  # working now, nothing pending
    assert_bare(fake_claude)


# -- reconcile


def test_a_live_pid_is_kept(conn, idle_lead, fake_claude):
    d = sessions.reconcile_one(conn, idle_lead["session_id"], roster.read())
    assert d.action == "keep" and resumes(fake_claude) == []


def test_the_cli_restart_window_is_waited_out(conn, made, fake_claude):
    fake_claude.configure(crash_restart_s=0.3)
    row = sessions.spawn(conn, "o-1", "lead")
    sid = row["session_id"]
    to_state(conn, sid, "working")
    fake_claude.crash(row["short_id"])
    seen: dict[str, float] = {}
    rows = roster.read()
    entry = roster.by_id(rows, row["claude_session_id"])
    assert entry is not None and entry.pid is None
    d = sessions.reconcile_one(conn, sid, rows, pidless_since=seen, now=1000.0)
    assert (d.action, d.reason) == ("wait", "restart_window") and seen == {sid: 1000.0}
    assert sessions.reconcile_one(conn, sid, rows, pidless_since=seen,
                                  now=1029.0).action == "wait"
    time.sleep(0.4)  # the CLI restarts it, same id
    d = sessions.reconcile_one(conn, sid, roster.read(), pidless_since=seen, now=1031.0)
    assert d.action == "keep" and seen == {}
    assert resumes(fake_claude) == [] and not any(
        c["argv"][0] == "stop" for c in fake_claude.calls())
    assert len(fake_claude.rows()) == 1


def test_after_the_window_a_guarded_bare_resume(conn, made, fake_claude):
    fake_claude.configure(crash_restart_s=None)  # the CLI's restart never comes
    row = sessions.spawn(conn, "o-1", "lead")
    sid = row["session_id"]
    to_state(conn, sid, "working")
    fake_claude.crash(row["short_id"])
    seen: dict[str, float] = {}
    assert sessions.reconcile_one(conn, sid, roster.read(), pidless_since=seen,
                                  now=1000.0).action == "wait"
    d = sessions.reconcile_one(conn, sid, roster.read(), pidless_since=seen, now=1030.0,
                               restart_window=30.0)
    assert (d.action, d.state) == ("resumed", "working")
    assert resumes(fake_claude) == [["--bg", "--resume", row["claude_session_id"], "--",
                                     sessions.INTERRUPTED]]
    assert [r["id"] for r in fake_claude.rows()] == [row["short_id"]]  # no fork
    assert "pid" in fake_claude.row(row["short_id"])


def test_the_restart_window_is_configurable(conn, made, fake_claude):
    fake_claude.configure(crash_restart_s=None)
    row = sessions.spawn(conn, "o-1", "lead")
    to_state(conn, row["session_id"], "working")
    fake_claude.crash(row["short_id"])
    seen = {row["session_id"]: 1000.0}
    d = sessions.reconcile_one(conn, row["session_id"], roster.read(), pidless_since=seen,
                               now=1005.0, restart_window=5.0)
    assert d.action == "resumed"


def test_a_row_without_pid_stopped_by_us_or_idle_is_kept(conn, idle_lead, fake_claude):
    sessions.stop(conn, idle_lead["session_id"])
    rows = roster.read()
    entry = roster.by_id(rows, idle_lead["claude_session_id"])
    assert entry is not None and entry.pid is None and "pid" not in entry.raw
    d = sessions.reconcile_one(conn, idle_lead["session_id"], rows, now=1e12)
    assert d.action == "keep" and resumes(fake_claude) == []


def test_a_recorded_session_gone_from_the_roster_is_lost(conn, idle_lead, fake_claude):
    d = sessions.reconcile_one(conn, idle_lead["session_id"], [])
    assert (d.action, d.reason) == ("lost", "not_in_roster")


def test_forked_copies_are_reported_not_killed(conn, idle_lead, fake_claude):
    sessions.stop(conn, idle_lead["session_id"])
    # someone resumed with flags: a copy
    claude(f"--bg --resume {idle_lead['claude_session_id']} --model haiku -- x",
           cwd=idle_lead["cwd"])
    d = sessions.reconcile_one(conn, idle_lead["session_id"], roster.read())
    assert d.action == "keep" and len(d.copies) == 1
    assert len(fake_claude.rows()) == 2


def test_terminal_sessions_are_left_alone(conn, idle_lead, fake_claude):
    sessions.stop(conn, idle_lead["session_id"], end=True)
    assert sessions.reconcile_one(conn, idle_lead["session_id"], []).action == "none"


# -- stop and the cleanup seam


def test_stop_end_remove(conn, idle_lead, fake_claude):
    row = sessions.stop(conn, idle_lead["session_id"], end=True, remove=True)
    assert row["state"] == "ended" and row["stopped_at"] is not None
    assert fake_claude.rows() == []


def test_stop_sessions_removes_every_session_and_copy_once(conn, made, task, fake_claude):
    lead = sessions.spawn(conn, "o-1", "lead")
    worker = sessions.spawn(conn, "o-1", "worker", TASK)
    sessions.stop(conn, worker["session_id"])
    # a copy under the worker's name
    claude(f"--bg --resume {worker['claude_session_id']} --model haiku -- x",
           cwd=worker["cwd"])
    assert len(fake_claude.rows()) == 3
    seam = sessions.stop_sessions_for(conn)
    assert sorted(seam("o-1")) == sorted([lead["session_id"], worker["session_id"]])
    assert fake_claude.rows() == []
    assert {r[0] for r in conn.execute("SELECT state FROM sessions")} == {"ended"}
    assert seam("o-1") == []


# -- usage into the session's columns


def test_record_usage_fills_the_columns_for_the_ui(conn, idle_lead, fake_claude):
    short, sid = idle_lead["short_id"], idle_lead["session_id"]
    fake_claude.usage(short, input=2, cache_write=6640, text="a")
    fake_claude.usage(short, input=1, cache_read=6640, cache_write=320, output=50,
                      content=[{"type": "text", "text": "b"}, {"type": "text", "text": "c"}])
    path = fake_claude.row(short)["_transcript"]
    with db.write(conn):
        conn.execute("UPDATE sessions SET transcript_path = ? WHERE session_id = ?",
                     (path, sid))
    u = sessions.record_usage(conn, sid)
    assert u is not None and u.api_calls == 2
    row = sessions.session_row(conn, sid)
    assert row["start_context"] == 6642
    assert (row["last_wake_calls"], row["last_wake_reads"]) == (2, 6642)
    usage = json.loads(row["usage"])
    assert usage["api_calls"] == 2 and usage["start_context_target"] == 18000
    assert usage["cache_read"] == 6640 and usage["context_now"] == 1 + 6640 + 320 + 50
    assert sessions.record_usage(conn, sid) is None  # nothing new
    sessions.resume(conn, sid, "wake")
    fake_claude.usage(short, input=4, cache_read=6965, cache_write=420)
    sessions.record_usage(conn, sid)
    row = sessions.session_row(conn, sid)
    assert row["start_context"] == 6642
    assert (row["last_wake_calls"], row["last_wake_reads"]) == (1, 7389)
    assert json.loads(row["usage"])["api_calls"] == 3
    last = session_events(conn, sid)[-1]
    assert last["first_call_reads"] == 7389 and last["start_context"] == 6642


def test_start_context_targets_by_role():
    bundle = harness.load_default()
    assert [sessions.start_context_target(bundle, r) for r in harness.ROLES] == [
        18000, 20000, None, 20000]


def test_names_follow_the_spec():
    assert sessions.session_name(CID, "worker", TASK, 2) == f"{CID}-worker-{TASK}-2"
    assert sessions.session_name(CID, "lead", None, 1) == f"{CID}-lead-lead-1"
    assert roster.NAME.match(sessions.session_name(CID, "lead", None, 1))


def test_event_types_used_exist():
    assert {"session", "guard_refused"} <= events.TYPES
