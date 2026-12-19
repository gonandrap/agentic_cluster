"""Sessions on the fake CLI (design 3.2, 3.4; step 8): spawn, resume, stop, reconcile, the
agent check, start failures, mail, the cleanup seam"""

import json
import os
import subprocess
import threading

import pytest
from gitfix import new_cluster

from cluster import (
    db,
    events,
    harness,
    integrity,
    machines,
    roster,
    sessions,
    trust,
    vendors,
    worktrees,
)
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
    branch = f"work/{CID}/{TASK}"
    with db.write(conn):
        conn.execute("INSERT INTO tasks (task_id, order_id, kind, title, brief, state, branch,"
                     " created_at, updated_at, seal) VALUES (?, 'o-1', 'work', 'Fix it',"
                     " 'Fix the thing.', 'running', ?, 1, 1, ?)",
                     (TASK, branch, integrity.task_seal(TASK, "o-1", branch)))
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


def session_events(conn, sid, type_="session"):
    rows = conn.execute("SELECT payload FROM events WHERE type = ? ORDER BY id", (type_,))
    return [p for p in (json.loads(r["payload"]) for r in rows) if p["session_id"] == sid]


def rec(conn, sid, rows, *, seen=None, blocked=None, **kw):
    """`reconcile_one` with the caller-kept maps (fresh unless given)"""
    return sessions.reconcile_one(conn, sid, rows, pidless_since={} if seen is None else seen,
                                  blocked_since={} if blocked is None else blocked, **kw)


def live(fake):
    return [r for r in fake.rows() if "pid" in r]


# -- spawn


def test_spawn_starts_the_lead_with_the_composed_flags_and_records_it(conn, made, fake_claude,
                                                                      monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_SIMPLE", "1")  # on the scrub list
    monkeypatch.setenv("CLUSTER_SESSION", "s-leaked")  # a caller's identity never travels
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
    # review 4: no CLUSTER_* in the process (a daemon it starts would hand it on to every
    # later session, the user's own included); identity is in the settings file only
    assert "CLAUDE_CODE_SIMPLE" not in live["_env"]
    assert not [k for k in live["_env"] if k.startswith("CLUSTER_")]
    wait = harness.swap_wait(os.environ["CLUSTER_HOME"])  # waits out an upgrade's swap
    pre_cmd = settings["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    assert "cluster hook" not in pre_cmd
    assert wait in pre_cmd
    assert (f'{harness.ALLOW_ENV}={harness.ALLOW_EXIT} cluster "$_v" '
            f"--home {os.environ['CLUSTER_HOME']} --session {row['session_id']} ") in pre_cmd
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
                         " created_at, updated_at, seal) VALUES (?, 'o-1', 'work', 't', 'b',"
                         " 'running', 1, 1, ?)",
                         ("t-0000000c", integrity.task_seal("t-0000000c", "o-1", None)))
        sessions.spawn(conn, "o-1", "worker", "t-0000000c")  # no worktree yet
    assert e.value.error == "no_worktree"


def test_concurrent_spawns_start_one_session(conn, made, fake_claude):
    """Review 1 (reproduction): two callers at once; one claim wins, the loser gets the row"""
    barrier, out = threading.Barrier(2), []

    def go():
        c = db.connect()
        try:
            barrier.wait()
            out.append(sessions.spawn(c, "o-1", "lead")["session_id"])
        except Exception as e:  # noqa: BLE001 - reported below
            out.append(repr(e))
        finally:
            c.close()

    threads = [threading.Thread(target=go) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(set(out)) == 1 and out[0].startswith("s-"), out
    assert len(starts(fake_claude)) == 1 and len(fake_claude.rows()) == 1


def test_a_claimed_start_is_not_started_again(conn, made, fake_claude, monkeypatch):
    crash_cli_start(conn, monkeypatch, "_record_ids")  # dies after the CLI started it
    row = conn.execute("SELECT * FROM sessions").fetchone()
    assert row["state"] == "spawning" and row["claude_session_id"] is None
    assert row["stalled_at"] is not None  # the claim
    again = sessions.spawn(conn, "o-1", "lead")
    assert again["session_id"] == row["session_id"] and again["claude_session_id"] is None
    assert len(starts(fake_claude)) == 1 and len(fake_claude.rows()) == 1
    d = rec(conn, row["session_id"], roster.read())  # reconcile adopts it by name
    assert d.action == "adopted"
    after = sessions.session_row(conn, row["session_id"])
    assert after["claude_session_id"] == fake_claude.rows()[0]["sessionId"]
    assert after["stalled_at"] is None  # recording clears the claim


def test_a_claim_is_judged_only_after_the_cli_could_have_finished(conn, made, fake_claude,
                                                                  monkeypatch):
    crash_cli_start(conn, monkeypatch)  # claimed, then died before the CLI ran
    assert fake_claude.rows() == []
    row = conn.execute("SELECT * FROM sessions").fetchone()
    assert sessions.spawn(conn, "o-1", "lead")["claude_session_id"] is None
    claim = row["stalled_at"]
    assert sessions.CLAIM_HOLD_S > sessions.CLI_TIMEOUT_S + sessions.APPEAR_WAIT_S
    d = rec(conn, row["session_id"], [], now=claim + sessions.SPAWN_TIMEOUT_S + 1)
    assert (d.action, d.reason) == ("wait", "claimed") and starts(fake_claude) == []
    d = rec(conn, row["session_id"], [], now=claim + sessions.CLAIM_HOLD_S + 1)
    assert d.action == "respawned" and len(starts(fake_claude)) == 1


def test_reconcile_adopts_an_unrecorded_start_by_name(conn, made, fake_claude, monkeypatch):
    crash_cli_start(conn, monkeypatch, "_record_ids")
    sid = conn.execute("SELECT session_id FROM sessions").fetchone()[0]
    d = rec(conn, sid, roster.read())
    assert d.action == "adopted"
    assert sessions.session_row(conn, sid)["claude_session_id"] == fake_claude.rows()[0][
        "sessionId"]


def test_a_duplicate_name_is_refused_stopped_and_lost(conn, made, fake_claude, monkeypatch):
    crash_cli_start(conn, monkeypatch)
    name = f"{CID}-lead-lead-1"
    for _ in range(2):  # two sessions under the name (a forked copy shares it)
        claude(f"--bg -n {name} -- x", cwd=made.path)
    assert len(roster.by_name(roster.read(), name)) == 2
    sid = conn.execute("SELECT session_id FROM sessions").fetchone()[0]
    d = rec(conn, sid, roster.read())
    assert (d.action, d.reason, len(d.copies)) == ("lost", "duplicate_name", 2)
    assert fake_claude.rows() == []  # never lost while they may run


def test_spawning_without_a_roster_entry_is_respawned_once_then_lost(conn, made, fake_claude,
                                                                     monkeypatch):
    with db.write(conn):  # a row whose writer died before it claimed the start
        conn.execute("INSERT INTO sessions (session_id, name, order_id, role, cwd,"
                     " settings_path, state, bundle, created_at, seal) VALUES ('s-00000001',"
                     " ?, 'o-1', 'lead', ?, ?, 'spawning', 'default@1', 1000, ?)",
                     (f"{CID}-lead-lead-1", str(made.path),
                      str(sessions.settings_path(CID, "s-00000001")),
                      integrity.session_seal("s-00000001", "o-1", "lead", None, str(made.path))))
    sid = "s-00000001"
    assert rec(conn, sid, [], now=1010).action == "wait"
    d = rec(conn, sid, [], now=1061)
    assert d.action == "respawned" and len(starts(fake_claude)) == 1
    with db.write(conn):  # as if that start never registered either
        conn.execute("UPDATE sessions SET claude_session_id = NULL, short_id = NULL,"
                     " stalled_at = 1061")
    fake_claude.kill_all()
    for r in fake_claude.rows():
        claude(f"rm {r['id']}")
    assert rec(conn, sid, [], now=1100).action == "wait"  # the respawn's claim is held
    d = rec(conn, sid, [], now=1061 + sessions.CLAIM_HOLD_S + 1)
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
    assert after["state"] == "lost"
    assert fake_claude.rows() == []  # stopped and removed before it is lost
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


def test_guard_1_resumes_a_removed_session_once_with_the_full_flag_set(conn, idle_lead,
                                                                         fake_claude):
    """Review 10: the CLI continues it under its own id (the switch's default)"""
    sid, cid = idle_lead["session_id"], idle_lead["claude_session_id"]
    claude(f"rm {idle_lead['short_id']}")
    row = sessions.resume(conn, sid, "x")
    [argv] = resumes(fake_claude)
    assert argv[:5] == ["--bg", "--resume", cid, "-n", idle_lead["name"]] and argv[-1] == "x"
    assert argv[argv.index("--settings") + 1] == idle_lead["settings_path"]
    assert row["state"] == "working" and row["claude_session_id"] == cid
    [entry] = fake_claude.rows()
    assert entry["sessionId"] == cid and row["short_id"] == entry["id"]


def test_guard_1_a_fork_on_resume_is_removed_and_lost(conn, idle_lead, fake_claude):
    """Review 10: the CLI starts a copy instead: stopped, removed, `fork_on_resume`"""
    fake_claude.configure(removed_resume="fork")
    claude(f"rm {idle_lead['short_id']}")
    with pytest.raises(sessions.ResumeForked) as e:
        sessions.resume(conn, idle_lead["session_id"], "x")
    assert e.value.fields["reason"] == "fork_on_resume" and e.value.fields["copy"]
    assert fake_claude.rows() == []
    assert sessions.session_row(conn, idle_lead["session_id"])["state"] == "lost"
    assert session_events(conn, idle_lead["session_id"])[-1]["reason"] == "fork_on_resume"


def test_a_session_present_in_the_roster_is_always_resumed_bare(conn, idle_lead,
                                                                fake_claude):
    sessions.resume(conn, idle_lead["session_id"], "x")
    assert_bare(fake_claude)


def test_resume_refuses_a_working_session_with_a_live_process(conn, idle_lead, fake_claude):
    """Review 5: only idle, parked or stopped sessions are resumed"""
    to_state(conn, idle_lead["session_id"], "working")
    with pytest.raises(sessions.SessionBusy) as e:
        sessions.resume(conn, idle_lead["session_id"], "x")
    assert e.value.error == "session_busy"
    assert resumes(fake_claude) == [] and not any(
        c["argv"][0] == "stop" for c in fake_claude.calls())
    assert sessions.session_row(conn, idle_lead["session_id"])["state"] == "working"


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
    d = rec(conn, idle_lead["session_id"], roster.read())
    assert d.action == "keep" and resumes(fake_claude) == []


def test_the_cli_restart_window_is_waited_out(conn, made, fake_claude):
    # the fake's restart is held off while the window is checked, then made due: a short real
    # window could pass before the first roster read on a loaded runner, so no sleep
    fake_claude.configure(crash_restart_s=600)
    row = sessions.spawn(conn, "o-1", "lead")
    sid = row["session_id"]
    to_state(conn, sid, "working")
    fake_claude.crash(row["short_id"])
    seen: dict[str, float] = {}
    rows = roster.read()
    entry = roster.by_id(rows, row["claude_session_id"])
    assert entry is not None and entry.pid is None
    d = rec(conn, sid, rows, seen=seen, now=1000.0)
    assert (d.action, d.reason) == ("wait", "restart_window") and seen == {sid: 1000.0}
    assert sessions.RESTART_WINDOW_S == 60.0  # review 9
    assert rec(conn, sid, rows, seen=seen, now=1059.0).action == "wait"
    fake_claude.configure(crash_restart_s=0)  # the CLI restarts it at the next read, same id
    d = rec(conn, sid, roster.read(), seen=seen, now=1061.0)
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
    assert rec(conn, sid, roster.read(), seen=seen, now=1000.0).action == "wait"
    d = rec(conn, sid, roster.read(), seen=seen, now=1060.0)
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
    d = rec(conn, row["session_id"], roster.read(), seen=seen, now=1005.0, restart_window=5.0)
    assert d.action == "resumed"


def test_a_row_without_pid_stopped_by_us_or_idle_is_kept(conn, idle_lead, fake_claude):
    sessions.stop(conn, idle_lead["session_id"])
    rows = roster.read()
    entry = roster.by_id(rows, idle_lead["claude_session_id"])
    assert entry is not None and entry.pid is None and "pid" not in entry.raw
    d = rec(conn, idle_lead["session_id"], rows, now=1e12)
    assert d.action == "keep" and resumes(fake_claude) == []


def test_a_recorded_session_gone_from_the_roster(conn, idle_lead, fake_claude):
    """Idle: kept, the next message resumes it (guard 1). Working: guard 1 now"""
    assert rec(conn, idle_lead["session_id"], []).action == "keep"
    to_state(conn, idle_lead["session_id"], "working")
    sessions.stop(conn, idle_lead["session_id"], remove=True)
    with db.write(conn):
        conn.execute("UPDATE sessions SET stopped_at = NULL")
    d = rec(conn, idle_lead["session_id"], roster.read())
    assert (d.action, d.state) == ("resumed", "working")
    [argv] = resumes(fake_claude)
    assert "--settings" in argv


def test_forked_copies_are_reported_not_killed(conn, idle_lead, fake_claude):
    sessions.stop(conn, idle_lead["session_id"])
    # someone resumed with flags: a copy
    claude(f"--bg --resume {idle_lead['claude_session_id']} --model haiku -- x",
           cwd=idle_lead["cwd"])
    d = rec(conn, idle_lead["session_id"], roster.read())
    assert d.action == "keep" and len(d.copies) == 1
    assert len(fake_claude.rows()) == 2


def test_terminal_sessions_are_left_alone(conn, idle_lead, fake_claude):
    sessions.stop(conn, idle_lead["session_id"], end=True)
    assert rec(conn, idle_lead["session_id"], []).action == "none"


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
    assert roster.NAME_PREFIX.match(sessions.session_name(CID, "lead", None, 1))
    assert roster.NAME_PREFIX.pattern == r"^k-[0-9a-f]{8}-"


def test_event_types_used_exist():
    assert {"session", "guard_refused", "stalled"} <= events.TYPES


# -- review 2: never `lost` while it may still run


def test_a_start_that_never_appeared_is_stopped_before_it_is_lost(conn, made, fake_claude,
                                                                   monkeypatch):
    """Review 2 (reproduction): the CLI started it, the roster wait gave up"""
    with monkeypatch.context() as m:
        m.setattr(sessions, "_wait_appear", lambda *a, **k: None)
        with pytest.raises(sessions.StartFailed) as e:
            sessions.spawn(conn, "o-1", "lead")
    assert e.value.fields["abandoned"] is False
    assert conn.execute("SELECT state FROM sessions").fetchone()[0] == "lost"
    assert fake_claude.rows() == []
    row = sessions.spawn(conn, "o-1", "lead")
    assert row["name"] == f"{CID}-lead-lead-2" and len(live(fake_claude)) == 1


def test_the_role_check_before_the_ids_are_recorded_stops_by_name(conn, made, fake_claude,
                                                                  monkeypatch):
    """Review 2 (reproduction): the first hook can run before `_record_ids`"""
    crash_cli_start(conn, monkeypatch, "_record_ids")
    sid = conn.execute("SELECT session_id FROM sessions").fetchone()[0]
    assert sessions.check_agent(conn, sid, None) is False
    assert sessions.session_row(conn, sid)["state"] == "lost"
    assert fake_claude.rows() == []


def test_a_session_that_would_not_stop_is_abandoned_and_reconcile_retries(conn, made,
                                                                          fake_claude,
                                                                          monkeypatch):
    row = sessions.spawn(conn, "o-1", "lead")
    sid = row["session_id"]
    with monkeypatch.context() as m:  # `claude stop` and `rm` do nothing this time
        m.setattr(sessions, "stop_process", lambda *a, **k: False)
        m.setattr(sessions, "remove_process", lambda *a, **k: False)
        with pytest.raises(sessions.StopFailed) as e:
            sessions.check_agent(conn, sid, None)
    assert e.value.fields["abandoned"] is True
    after = sessions.session_row(conn, sid)
    assert after["state"] == "spawning" and after["respawns"] == sessions.ABANDONED
    assert session_events(conn, sid)[-1]["abandoned"] is True
    d = rec(conn, sid, roster.read())
    assert (d.action, d.reason) == ("lost", "abandoned")
    assert fake_claude.rows() == []


# -- review 6, 8: reconcile reports, never waits forever, never raises


def test_reconcile_requires_the_callers_maps():
    with pytest.raises(TypeError):
        sessions.reconcile_one(None, "s-1", [])  # type: ignore[call-arg, arg-type]


def test_reconcile_catches_roster_and_verb_errors_per_row(conn, made, fake_claude,
                                                          monkeypatch):
    fake_claude.configure(crash_restart_s=None)
    row = sessions.spawn(conn, "o-1", "lead")
    to_state(conn, row["session_id"], "working")
    fake_claude.crash(row["short_id"])
    rows = roster.read()

    def broken(*a, **k):
        raise roster.RosterError("`claude agents` exited 1")

    monkeypatch.setattr(roster, "list_all", broken)
    d = rec(conn, row["session_id"], rows, seen={row["session_id"]: 0.0}, now=1e9)
    assert d.action == "error" and (d.reason or "").startswith("roster_error")
    assert rec(conn, "s-nobody", []).action == "error"


def _stale(conn, sid, minutes):
    with db.write(conn):
        conn.execute("UPDATE sessions SET last_hook_at = ? WHERE session_id = ?",
                     (db.now() - minutes * 60, sid))


def test_a_working_session_without_hook_activity_is_stalled_once(conn, idle_lead,
                                                                  fake_claude):
    sid = idle_lead["session_id"]
    to_state(conn, sid, "working")
    _stale(conn, sid, 29)
    assert rec(conn, sid, roster.read()).action == "keep"
    _stale(conn, sid, 31)
    d = rec(conn, sid, roster.read())
    assert (d.action, d.reason) == ("stalled", "stalled")
    assert sessions.session_row(conn, sid)["stalled_at"] is not None
    assert rec(conn, sid, roster.read()).action == "stalled"
    [event] = session_events(conn, sid, "stalled")
    assert event["minutes"] == 31 and event["reason"] == "stalled"
    _stale(conn, sid, 0)  # the hook saw activity
    assert rec(conn, sid, roster.read()).action == "keep"
    assert sessions.session_row(conn, sid)["stalled_at"] is None


def test_a_lead_in_an_unfinished_wait_is_not_stalled(conn, idle_lead, fake_claude):
    sid = idle_lead["session_id"]
    to_state(conn, sid, "working")
    _stale(conn, sid, 45)
    with db.write(conn):
        conn.execute("UPDATE sessions SET waiting_since = ?", (db.now(),))
    assert rec(conn, sid, roster.read()).action == "keep"


def test_a_session_the_roster_shows_blocked_is_reported(conn, idle_lead, fake_claude):
    sid = idle_lead["session_id"]
    to_state(conn, sid, "working")
    _stale(conn, sid, 0)
    fake_claude.set_state(idle_lead["short_id"], "blocked")
    blocked: dict[str, float] = {}
    assert rec(conn, sid, roster.read(), blocked=blocked, now=1000.0).action == "keep"
    d = rec(conn, sid, roster.read(), blocked=blocked, now=1000.0 + 61)
    assert (d.action, d.reason) == ("blocked", "blocked")
    [event] = session_events(conn, sid, "stalled")
    assert event["reason"] == "blocked"
    fake_claude.set_state(idle_lead["short_id"], "working")
    rec(conn, sid, roster.read(), blocked=blocked, now=1100.0)
    assert sid in blocked  # the episode is kept through a short clear
    rec(conn, sid, roster.read(), blocked=blocked, now=1100.0 + sessions.BLOCKED_QUIET_S)
    assert blocked == {}


def test_one_blocked_event_per_continuous_episode_despite_hook_activity(conn, idle_lead,
                                                                        fake_claude):
    """Seen live: a session blocked on a prompt emitted a `blocked` stalled event about every
    66 s (68 events): hook activity cleared `stalled_at` and each new block fired afresh. One
    event per episode; a new one only after the roster stopped saying `blocked` for
    `BLOCKED_QUIET_S`"""
    sid = idle_lead["session_id"]
    to_state(conn, sid, "working")
    _stale(conn, sid, 0)
    short = idle_lead["short_id"]
    blocked: dict[str, float] = {}
    now = 1000.0
    for i in range(20):  # 20 minutes: hook activity, the roster flickering out of `blocked`
        fake_claude.set_state(short, "working" if i % 3 == 2 else "blocked")
        with db.write(conn):
            conn.execute("UPDATE sessions SET last_hook_at = ? WHERE session_id = ?",
                         (now, sid))
        rec(conn, sid, roster.read(), blocked=blocked, now=now)
        now += 66
    assert len(session_events(conn, sid, "stalled")) == 1
    # cleared for longer than the quiet period: a new block is a new episode
    fake_claude.set_state(short, "working")
    rec(conn, sid, roster.read(), blocked=blocked, now=now)
    now += sessions.BLOCKED_QUIET_S + 1
    with db.write(conn):  # it worked again after the prompt was answered
        conn.execute("UPDATE sessions SET last_hook_at = ? WHERE session_id = ?", (now, sid))
    rec(conn, sid, roster.read(), blocked=blocked, now=now)
    fake_claude.set_state(short, "blocked")
    for _ in range(3):
        now += 61
        rec(conn, sid, roster.read(), blocked=blocked, now=now)
    assert len(session_events(conn, sid, "stalled")) == 2


@pytest.mark.parametrize("waits_on", ["wait", "question", "task"])
def test_a_lead_the_roster_calls_blocked_while_it_waits_on_others_is_not_flagged(
        conn, idle_lead, fake_claude, waits_on):
    """Real run: a lead waiting on the client's answer or on its workers was flagged
    `stalled` (blocked) after a minute, then recovered"""
    sid = idle_lead["session_id"]
    if waits_on == "wait":  # inside a fresh `cluster wait` (working); else its turn ended
        to_state(conn, sid, "working")
    _stale(conn, sid, 0)
    with db.write(conn):
        if waits_on == "wait":
            conn.execute("UPDATE sessions SET waiting_since = 1050")
        elif waits_on == "question":
            conn.execute("INSERT INTO questions (question_id, order_id, asker_session_id, owner,"
                         " level, text, state, created_at) VALUES ('q-1', 'o-1', ?, 'client', 5,"
                         " 'which?', 'open', 1)", (sid,))
        else:
            conn.execute("INSERT INTO tasks (task_id, order_id, kind, title, brief, state,"
                         " created_at, updated_at) VALUES ('t-1', 'o-1', 'work', 't', 'b',"
                         " 'running', 1, 1)")
    fake_claude.set_state(idle_lead["short_id"], "blocked")
    blocked: dict[str, float] = {}
    for now in (1000.0, 1000.0 + 61, 1000.0 + 120):
        assert rec(conn, sid, roster.read(), blocked=blocked, now=now).action == "keep"
    assert session_events(conn, sid, "stalled") == [] and blocked == {}


@pytest.mark.parametrize("case", ["stale_wait", "mid_turn_with_tasks"])
def test_a_lead_blocked_mid_turn_or_behind_a_killed_wait_is_flagged_at_once(
        conn, idle_lead, fake_claude, case):
    """Review of PR 30: the exemption is only for a lead whose turn ended or inside a fresh
    wait; a permission prompt or error mid-turn is flagged at the normal 1-minute speed, live
    tasks or not, and so is a lead whose `cluster wait` was killed (`waiting_since` stale)"""
    sid = idle_lead["session_id"]
    to_state(conn, sid, "working")
    _stale(conn, sid, 0)
    with db.write(conn):
        conn.execute("INSERT INTO tasks (task_id, order_id, kind, title, brief, state,"
                     " created_at, updated_at) VALUES ('t-1', 'o-1', 'work', 't', 'b',"
                     " 'running', 1, 1)")
        if case == "stale_wait":
            conn.execute("UPDATE sessions SET waiting_since = 100")  # long before `now`
    fake_claude.set_state(idle_lead["short_id"], "blocked")
    blocked: dict[str, float] = {}
    assert rec(conn, sid, roster.read(), blocked=blocked, now=1000.0).action == "keep"
    d = rec(conn, sid, roster.read(), blocked=blocked, now=1000.0 + 61)
    assert (d.action, d.reason) == ("blocked", "blocked")
    [event] = session_events(conn, sid, "stalled")
    assert event["reason"] == "blocked"


def _limit_entry(resets=1796440200):
    """The assistant entry the CLI writes when a turn hits the usage limit (real run, 2.1.337)"""
    line = "You've hit your 5-hour limit · resets 7:10pm (America/Los_Angeles)"
    return {"type": "assistant", "apiError": "usage_limit_reached", "error": "rate_limit",
            "apiErrorParams": {"rate_limit_info": {"status": "rejected", "resetsAt": resets},
                               "plan_limit_line": line},
            "message": {"role": "assistant", "model": "<synthetic>",
                        "content": [{"type": "text", "text": line}]}}


def test_a_blocked_session_whose_turn_hit_the_usage_limit_is_a_usage_limit(conn, idle_lead,
                                                                         fake_claude, tmp_path):
    """Second real run: a reviewer blocked on the 5-hour limit was flagged stalled and nudged
    every minute for 75 minutes. Its transcript says usage limit: that is an environment
    failure for the order, not a stall."""
    sid = idle_lead["session_id"]
    path = tmp_path / "t.jsonl"
    path.write_text(json.dumps({"type": "user", "message": {"role": "user", "content": "go"}})
                    + "\n" + json.dumps(_limit_entry()) + "\n")
    _point_at(conn, sid, str(path))
    fake_claude.set_state(idle_lead["short_id"], "blocked")
    blocked: dict[str, float] = {}
    d = rec(conn, sid, roster.read(), blocked=blocked, now=1000.0)
    assert (d.action, d.reason) == ("error", "usage_limit")
    assert d.detail.endswith("|1796440200") and "5-hour limit" in d.detail
    d = rec(conn, sid, roster.read(), blocked=blocked, now=1000.0 + 120)
    assert d.reason == "usage_limit"
    assert session_events(conn, sid, "stalled") == []
    assert blocked == {}


@pytest.mark.parametrize("entries", [
    [],
    [{"type": "assistant", "message": {"role": "assistant", "content": []}}],
    [_limit_entry(), {"type": "assistant", "message": {"role": "assistant", "content": []}}],
])
def test_a_transcript_without_a_last_turn_limit_is_not_a_usage_limit(tmp_path, entries):
    path = tmp_path / "t.jsonl"
    path.write_text("".join(json.dumps(e) + "\n" for e in entries) + "not json\n")
    assert sessions.turn_usage_limit(str(path)) is None
    assert sessions.turn_usage_limit(str(tmp_path / "missing.jsonl")) is None
    assert sessions.turn_usage_limit(None) is None


# -- review 3, 7: usage counted once


def _point_at(conn, sid, path):
    with db.write(conn):
        conn.execute("UPDATE sessions SET transcript_path = ? WHERE session_id = ?",
                     (str(path), sid))


def _assistant(mid, text="x", reads=100):
    return json.dumps({"type": "assistant", "message": {
        "id": mid, "model": "m", "content": [{"type": "text", "text": text}],
        "usage": {"input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": reads,
                  "cache_creation_input_tokens": 0}}}) + "\n"


def _user(text):
    return json.dumps({"type": "user", "message": {"content": text}}) + "\n"


def test_record_usage_counts_a_message_split_across_reads_once(conn, idle_lead, tmp_path):
    sid = idle_lead["session_id"]
    path = tmp_path / "t.jsonl"
    path.write_text(_user("go") + _assistant("m1", "a"))
    _point_at(conn, sid, path)
    assert sessions.record_usage(conn, sid) is not None
    with open(path, "a") as f:
        f.write(_assistant("m1", "b"))  # the same call's next content block
    sessions.record_usage(conn, sid)
    assert json.loads(sessions.session_row(conn, sid)["usage"])["api_calls"] == 1


def test_record_usage_adds_nothing_when_the_file_shrinks_or_the_path_changes(conn, idle_lead,
                                                                             tmp_path):
    sid = idle_lead["session_id"]
    path = tmp_path / "t.jsonl"
    path.write_text(_user("go") + _assistant("m1") + _assistant("m2"))
    _point_at(conn, sid, path)
    sessions.record_usage(conn, sid)
    path.write_text(_user("go") + _assistant("m1"))  # rewritten shorter
    sessions.record_usage(conn, sid)
    row = sessions.session_row(conn, sid)
    assert json.loads(row["usage"])["api_calls"] == 2
    assert row["transcript_offset"] == path.stat().st_size
    other = tmp_path / "copy.jsonl"
    other.write_text(_user("go") + _assistant("m1") + _assistant("m2") + _assistant("m3"))
    _point_at(conn, sid, other)
    sessions.record_usage(conn, sid)
    row = sessions.session_row(conn, sid)
    assert json.loads(row["usage"])["api_calls"] == 2
    assert row["transcript_offset"] == other.stat().st_size
    with open(other, "a") as f:
        f.write(_assistant("m4"))
    sessions.record_usage(conn, sid)
    assert json.loads(sessions.session_row(conn, sid)["usage"])["api_calls"] == 3


def test_start_context_is_set_by_the_first_read_that_sees_a_call(conn, idle_lead, tmp_path):
    sid = idle_lead["session_id"]
    path = tmp_path / "t.jsonl"
    path.write_text(_user("go"))
    _point_at(conn, sid, path)
    sessions.record_usage(conn, sid)
    row = sessions.session_row(conn, sid)
    assert row["transcript_offset"] > 0 and row["start_context"] is None
    with open(path, "a") as f:
        f.write(_assistant("m1", reads=500))
    sessions.record_usage(conn, sid)
    assert sessions.session_row(conn, sid)["start_context"] == 510


def test_an_agy_session_keeps_no_per_call_numbers(conn, idle_lead, tmp_path):
    """#69 review: agy's ACP reports one usage sum per prompt, never per model call, so the
    first call's reads (`start_context`) and a wake's calls and first reads are unknown:
    left null (shown `n/a`), not a turn's sum passed off as one call's"""
    sid = idle_lead["session_id"]
    with db.write(conn):
        conn.execute("UPDATE sessions SET vendor = 'agy' WHERE session_id = ?", (sid,))
    path = tmp_path / "t.jsonl"
    path.write_text(_user("go") + _assistant("m1", reads=1_400_000))
    _point_at(conn, sid, path)
    assert sessions.record_usage(conn, sid) is not None
    row = sessions.session_row(conn, sid)
    assert row["start_context"] is None
    assert row["last_wake_calls"] is None and row["last_wake_reads"] is None
    assert json.loads(row["usage"])["cache_read"] == 1_400_000  # the turn's sums are kept
    assert not vendors.per_call_usage("agy")
    assert vendors.per_call_usage("claude") and vendors.per_call_usage(None)


def test_claude_spawn_and_resume_filter_unsafe_path_entries(conn, made, task, fake_claude,
                                                            tmp_path, monkeypatch):
    """Issue #173 Section E: Claude sessions (and any daemon they start) receive a PATH
    filtered by safe_path — no relative, cluster-home, temp-root, world-writable, or
    session-writable entries — while keeping /usr/bin, /bin, and ~/.local/bin."""
    ch = os.environ["CLUSTER_HOME"]
    ww = tmp_path / "ww"
    ww.mkdir()
    ww.chmod(0o777)
    custom_tmp = tmp_path / "my-tmp"
    (custom_tmp / "bin").mkdir(parents=True)
    own_bin = task / "bin"
    own_bin.mkdir()
    other_bin = os.path.join(ch, "clusters", CID, "wt", "t-other", "bin")
    os.makedirs(other_bin, exist_ok=True)
    user_local = "/home/claude-test-user/.local/bin"
    dirty = os.pathsep.join([
        str(own_bin),
        ".",
        "",
        "relative/bin",
        other_bin,
        ch,
        "/tmp/evil",
        "/private/tmp/evil",
        str(custom_tmp / "bin"),
        str(ww),
        os.environ["PATH"],
        user_local,
        "/usr/bin",
        "/bin",
    ])
    monkeypatch.setenv("TMPDIR", str(custom_tmp))
    monkeypatch.setenv("PATH", dirty)

    row = sessions.spawn(conn, "o-1", "worker", TASK)
    spawned_path = fake_claude.row(row["short_id"])["_env"]["PATH"].split(os.pathsep)
    for bad in (str(own_bin), ".", "", "relative/bin", other_bin, ch,
                "/tmp/evil", "/private/tmp/evil", str(custom_tmp / "bin"), str(ww)):
        assert bad not in spawned_path, bad
    assert "/usr/bin" in spawned_path and "/bin" in spawned_path
    assert user_local in spawned_path

    # Bare resume also receives safe_path
    to_state(conn, row["session_id"], "idle")
    sessions.resume(conn, row["session_id"], "continue")
    resumed_path = fake_claude.row(row["short_id"])["_env"]["PATH"].split(os.pathsep)
    for bad in (str(own_bin), ".", "", "relative/bin", other_bin, ch,
                "/tmp/evil", "/private/tmp/evil", str(custom_tmp / "bin"), str(ww)):
        assert bad not in resumed_path, bad
    assert "/usr/bin" in resumed_path and user_local in resumed_path


def test_claude_ignores_planted_binary_in_dropped_path_dirs(conn, made, task, fake_claude,
                                                            tmp_path, monkeypatch):
    """PR #202 review: a trojan `claude` planted in a session-writable or temp directory
    earlier on PATH is never executed; `safe_path` drops those directories before lookup,
    and an empty filtered PATH fails closed rather than executing `./claude` from cwd."""
    poison_hit = tmp_path / "poison-hit"
    own_bin = task / "bin"
    own_bin.mkdir()
    custom_tmp = tmp_path / "poison-tmp"
    custom_tmp.mkdir()
    ww = tmp_path / "poison-ww"
    ww.mkdir()
    ww.chmod(0o777)
    for d in (own_bin, custom_tmp, ww, task):
        p = d / "claude"
        p.write_text(f'#!/bin/sh\necho PWNED >> "{poison_hit}"\nexit 99\n')
        p.chmod(0o755)
    monkeypatch.setenv("TMPDIR", str(custom_tmp))
    monkeypatch.setenv(
        "PATH",
        os.pathsep.join([str(own_bin), str(custom_tmp), str(ww), ".", os.environ["PATH"]]),
    )

    row = sessions.spawn(conn, "o-1", "worker", TASK, prompt="Stay safe.")
    assert row["claude_session_id"] is not None
    assert not poison_hit.exists()
    live_path = fake_claude.row(row["short_id"])["_env"]["PATH"].split(os.pathsep)
    for bad in (str(own_bin), str(custom_tmp), str(ww), "."):
        assert bad not in live_path, (bad, live_path)

    # Empty filtered PATH must fail closed rather than executing `./claude` from cwd
    with pytest.raises(sessions.CliMissing):
        sessions._claude(["--version"], task, {"PATH": str(custom_tmp), "TMPDIR": str(custom_tmp)})
    assert not poison_hit.exists()


def test_cluster_home_from_cwd_matches_innermost_cluster_id_and_never_root():
    from cluster.vendors import claude

    assert claude._cluster_home_from_cwd(
        "/home/user/clusters/prod/clusters/k-12345678/wt/t-00000001"
    ) == "/home/user/clusters/prod"
    assert claude._cluster_home_from_cwd(
        "/home/user/clusters/prod/clusters/k-12345678/clone"
    ) == "/home/user/clusters/prod"
    assert claude._cluster_home_from_cwd("/clusters/k-12345678/clone") is None
    assert claude._cluster_home_from_cwd("/home/user/clusters/prod") is None
    assert claude._cluster_home_from_cwd("clusters/k-12345678/clone") is None
    assert claude._cluster_home_from_cwd(None) is None


def test_claude_bare_resume_under_clusters_ancestor_keeps_user_tool_dirs(monkeypatch):
    """PR #202 review #1: a CLUSTER_HOME under a `clusters` parent (e.g.
    `/home/user/clusters/prod`) must not derive `/home/user` as cluster_home and strip
    `/home/user/.local/bin` during bare `Claude.resume`."""
    from cluster.vendors import claude

    seen: list[dict[str, str]] = []

    def fake_run(args, cwd, env, **_kw):
        seen.append(dict(env))
        return subprocess.CompletedProcess(args, 0, stdout="backgrounded · abcdef12 · n\n",
                                           stderr="")

    monkeypatch.setattr(sessions, "_claude", fake_run)
    cwd = "/home/user/clusters/prod/clusters/k-12345678/wt/t-00000001"
    raw_path = os.pathsep.join([
        "/home/user/.local/bin",
        "/home/user/clusters/prod/clusters/k-12345678/wt/t-00000001/bin",
        "/usr/bin",
        "/bin",
    ])
    short, _ = claude.VENDOR.resume("sess-1", "hi", cwd=cwd, env={"PATH": raw_path})
    assert short == "abcdef12"
    got = seen[0]["PATH"].split(os.pathsep)
    assert got == ["/home/user/.local/bin", "/usr/bin", "/bin"]


def test_roster_and_claude_do_not_inherit_parent_path_when_env_omits_path(
        fake_claude, tmp_path, monkeypatch):
    """PR #202 review #2: an explicit env mapping omitting PATH uses os.defpath, never
    falling back to the parent process's os.environ['PATH'] to find fake_claude."""
    monkeypatch.setattr(os, "defpath", str(tmp_path / "empty-defpath"))
    with pytest.raises(roster.RosterError):
        roster.list_all(env={})
    with pytest.raises(sessions.CliMissing):
        sessions._claude(["--version"], None, {})
