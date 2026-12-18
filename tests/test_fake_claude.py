"""The fake `claude` reproduces what the cluster's spawn and resume guards rely on"""

import ctypes
import errno
import json
import os
import re
import subprocess
import sys
import time

import pytest
from fakes import fake_claude as fake_claude_mod
from fakes.fake_claude import _alive, _darwin_alive

AGENTS = json.dumps({"cluster-worker": {"description": "w", "prompt": "You work."}})


def claude(*args, cwd, check=True, env=None):
    p = subprocess.run(["claude", *args], cwd=cwd, capture_output=True, text=True,
                       env={**os.environ, **(env or {})})
    if check:
        assert p.returncode == 0, p.stderr
    return p


def short_of(out: str) -> str:
    m = re.search(r"backgrounded · ([0-9a-f]{8})", out)
    assert m, out
    return m.group(1)


def value(flags, name):
    """A flag's value wherever it sits: the real CLI reorders saved flags"""
    return next((b for a, b in zip(flags, flags[1:], strict=False) if a == name), None)


def roster(cwd, *extra):
    return json.loads(claude("agents", "--json", "--all", *extra, cwd=cwd).stdout)


@pytest.fixture
def settings(tmp_path):
    """A per-session settings file whose hooks log payloads and refuse `git push`"""
    log = tmp_path / "hooks.log"
    guard = tmp_path / "guard.sh"
    guard.write_text(f"""#!/bin/sh
payload=$(cat)
printf '%s %s %s\\n' "$CLUSTER_ROLE" "${{FROM_SPAWN:-none}}" "$payload" >> {log}
case "$payload" in *'git push'*) echo 'push refused' >&2; exit 2;; esac
exit 0
""")
    guard.chmod(0o755)
    hook = [{"hooks": [{"type": "command", "command": str(guard)}]}]
    path = tmp_path / "session.json"
    path.write_text(json.dumps({"env": {"CLUSTER_ROLE": "worker"}, "hooks": {
        "PreToolUse": hook, "PostToolUse": hook, "Stop": hook, "StopFailure": hook}}))
    return path, log


def logged(log):
    """(role, FROM_SPAWN, payload) per hook run"""
    out = []
    for line in log.read_text().splitlines():
        role, env, payload = line.split(" ", 2)
        out.append((role, env, json.loads(payload)))
    return out


@pytest.fixture
def work(tmp_path, fake_claude):
    """A trusted git directory to run sessions in"""
    d = tmp_path / "clone"
    d.mkdir()
    subprocess.run(["git", "init", "-q", str(d)], check=True)
    fake_claude.trust(d)
    return d


def spawn(cwd, settings_path, name="k-1-worker-t-1", *extra, env=None):
    out = claude("--bg", "-n", name, "--agents", AGENTS, "--agent", "cluster-worker",
                 "--setting-sources", "project", "--settings", str(settings_path),
                 "--permission-mode", "auto", "--model", "haiku", "--autocompact", "120000",
                 "--no-chrome", *extra, "--", "do the task", cwd=cwd, env=env).stdout
    return short_of(out)


def test_version(tmp_path, fake_claude):
    assert "2.1.337" in claude("--version", cwd=tmp_path).stdout


def test_spawn_lists_a_busy_session_with_saved_options(work, settings, fake_claude):
    short = spawn(work, settings[0])
    row = roster(work)[0]
    assert row["id"] == short and row["sessionId"].startswith(short)
    assert (row["name"], row["status"], row["state"]) == ("k-1-worker-t-1", "busy", "working")
    assert row["kind"] == "background" and row["cwd"] == str(work)
    assert isinstance(row["pid"], int)
    assert not any(k.startswith("_") for k in row)
    flags = fake_claude.respawn_flags(short)
    assert value(flags, "--settings") == str(settings[0])
    assert flags[-2:] == ["--model", "haiku"]  # reordered, as the real CLI saves them
    assert fake_claude.transcript(short)[0]["message"]["content"] == "do the task"


def test_untrusted_git_directory_is_refused_until_trusted(tmp_path, fake_claude):
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    p = claude("--bg", "-n", "x", "--", "hi", cwd=repo, check=False)
    assert p.returncode == 1 and "Workspace not trusted" in p.stderr
    plain = tmp_path / "plain"
    plain.mkdir()
    claude("--bg", "-n", "y", "--", "hi", cwd=plain)  # not git: starts (probe A)
    fake_claude.trust(repo)
    claude("--bg", "-n", "x", "--", "hi", cwd=repo)


@pytest.mark.parametrize("args", [["--bogus"], ["--permission-mode", "default"],
                                  ["--setting-sources", "user,remote"],
                                  ["--settings", "/nonexistent.json"],
                                  ["--autocompact", "99999"]])
def test_bad_flags_are_refused(work, fake_claude, args):
    p = claude("--bg", "-n", "x", *args, "--", "hi", cwd=work, check=False)
    assert p.returncode == 1 and p.stderr


def test_agent_defined_by_the_project_is_accepted_under_project_source(work, fake_claude):
    (work / ".claude" / "agents").mkdir(parents=True)
    (work / ".claude" / "agents" / "cluster-lead.md").write_text("---\nname: cluster-lead\n---\n")
    x = short_of(claude("--bg", "-n", "x", "--setting-sources", "project", "--agent",
                        "cluster-lead", "--", "hi", cwd=work).stdout)
    assert fake_claude.hook_payload(x)["agent_type"] == "cluster-lead"
    # step 6: a definition found nowhere starts anyway, silently, with no `agent_type`
    y = short_of(claude("--bg", "-n", "y", "--setting-sources", "user", "--agent",
                        "cluster-lead", "--", "hi", cwd=work).stdout)
    assert "agent_type" not in fake_claude.hook_payload(y)


def test_inline_agents_set_agent_type(work, settings, fake_claude):
    short = spawn(work, settings[0])
    assert fake_claude.hook_payload(short)["agent_type"] == "cluster-worker"


def test_start_error_switch(work, fake_claude):
    fake_claude.configure(start_error="Claude usage limit reached. Your limit resets 5pm")
    p = claude("--bg", "-n", "x", "--", "hi", cwd=work, check=False)
    assert p.returncode == 1 and "usage limit" in p.stderr
    assert fake_claude.rows() == []


def test_crashed_session_is_restarted_by_the_cli_same_id(work, settings, fake_claude):
    # the fake restarts on the first roster read past `crash_restart_s`: a window long enough
    # that the read right after the crash cannot reach it (a `claude agents` process may
    # take longer than a short one to start on a loaded runner), then none at all
    fake_claude.configure(crash_restart_s=600)
    short = spawn(work, settings[0])
    fake_claude.crash(short)
    assert "pid" not in roster(work)[0]
    fake_claude.configure(crash_restart_s=0)
    row = roster(work)[0]
    assert row["id"] == short and isinstance(row["pid"], int) and row["state"] == "working"
    assert "automatically restarted" in json.dumps(fake_claude.transcript(short)[-1])


def test_stop_cancels_the_cli_restart(work, settings, fake_claude):
    # the restart is held off until the stop is in, then made due: the next roster read would
    # restart the session unless the stop cancelled it. No sleep: on a loaded runner a short
    # window could pass before `claude stop` reads the roster, and the test would prove nothing
    fake_claude.configure(crash_restart_s=600)
    short = spawn(work, settings[0])
    fake_claude.crash(short)
    claude("stop", short, cwd=work)
    fake_claude.configure(crash_restart_s=0)
    row = roster(work)[0]
    assert "pid" not in row and row["state"] == "stopped"


# Roster states, as the real `agents --json --all` shows them


def test_stop_of_a_working_session_reads_stopped_without_pid_or_status(work, settings,
                                                                       fake_claude):
    short = spawn(work, settings[0])
    pid = fake_claude.row(short)["pid"]
    claude("stop", short, cwd=work)
    row = roster(work)[0]
    assert row["state"] == "stopped" and "pid" not in row and "status" not in row
    assert not _alive(pid)
    assert json.loads(claude("agents", "--json", cwd=work).stdout) == []


def test_stop_of_a_finished_session_stays_done(work, settings, fake_claude):
    short = spawn(work, settings[0])
    fake_claude.end_turn(short)
    assert fake_claude.row(short)["status"] == "idle"
    claude("stop", short, cwd=work)
    row = roster(work)[0]
    assert row["state"] == "done" and "pid" not in row and "status" not in row  # probe


def test_blocked_failed_and_interactive_rows(work, settings, fake_claude):
    a, b = spawn(work, settings[0], "a"), spawn(work, settings[0], "b")
    fake_claude.set_state(a, "blocked", status="idle")
    fake_claude.set_state(b, "failed")
    term = fake_claude.add_interactive(work, "terminal")
    rows = {r["id"]: r for r in roster(work)}
    assert (rows[a]["state"], rows[a]["status"]) == ("blocked", "idle")
    assert rows[b]["state"] == "failed"
    assert rows[term]["kind"] == "interactive"


def test_agents_cwd_matches_by_path_component(tmp_path, fake_claude):
    for name in ("clone", "clone2", "clone/wt"):
        (tmp_path / name).mkdir(parents=True)
        claude("--bg", "-n", name, "--", "hi", cwd=tmp_path / name)
    names = {r["name"] for r in roster(tmp_path, "--cwd", str(tmp_path / "clone"))}
    assert names == {"clone", "clone/wt"}


def resume(cwd, target, *flags, check=True):
    return claude("--bg", "--resume", target, *flags, "--", "continue", cwd=cwd, check=check)


# The four resume behaviours (design 3.4, step 2)


def test_bare_resume_of_a_stopped_session_keeps_its_id_and_options(work, settings,
                                                                   fake_claude):
    short = spawn(work, settings[0])
    sid = fake_claude.row(short)["sessionId"]
    claude("stop", short, cwd=work)
    p = resume(work, sid)
    assert short_of(p.stdout) == short and "woke session" in p.stderr
    assert fake_claude.row(short)["state"] == "working"
    assert "--settings" in fake_claude.respawn_flags(short)
    assert len(fake_claude.rows()) == 1


def test_resume_of_a_live_session_forks(work, settings, fake_claude):
    short = spawn(work, settings[0])
    p = resume(work, fake_claude.row(short)["sessionId"])
    assert short_of(p.stdout) != short and "copy" in p.stderr
    assert len(fake_claude.rows()) == 2


def test_resume_with_flags_forks_even_when_stopped(work, settings, fake_claude):
    short = spawn(work, settings[0])
    claude("stop", short, cwd=work)
    p = resume(work, fake_claude.row(short)["sessionId"], "--model", "haiku")
    assert short_of(p.stdout) != short


def test_crashed_session_forks_until_stopped(work, settings, fake_claude):
    short = spawn(work, settings[0])
    sid = fake_claude.row(short)["sessionId"]
    fake_claude.crash(short)
    row = fake_claude.row(short)
    assert "pid" not in row and row["state"] == "working"
    assert short_of(resume(work, sid).stdout) != short
    claude("stop", short, cwd=work)
    assert fake_claude.row(short)["state"] == "stopped"
    assert short_of(resume(work, sid).stdout) == short


def test_removed_session_resumes_with_the_flags_given_under_its_id(work, settings,
                                                                   fake_claude):
    short = spawn(work, settings[0])
    sid = fake_claude.row(short)["sessionId"]
    claude("stop", short, cwd=work)
    claude("rm", short, cwd=work)
    assert fake_claude.rows() == []
    assert not fake_claude.job_state_path(short).exists()
    p = resume(work, sid, "--settings", str(settings[0]))
    assert short_of(p.stdout) == short
    assert value(fake_claude.respawn_flags(short), "--settings") == str(settings[0])
    assert "continue" in json.dumps(fake_claude.transcript(short))


def test_removed_session_resumed_bare_loses_its_settings(work, settings, fake_claude):
    short = spawn(work, settings[0])
    sid = fake_claude.row(short)["sessionId"]
    claude("rm", short, cwd=work)
    resume(work, sid)
    assert "--settings" not in fake_claude.respawn_flags(short)


def test_unknown_conversation_is_refused(work, fake_claude):
    p = resume(work, "00000000-0000-0000-0000-000000000000", check=False)
    assert p.returncode == 1 and "No conversation found" in p.stderr


def test_forced_fork_switch(work, settings, fake_claude):
    short = spawn(work, settings[0])
    claude("stop", short, cwd=work)
    fake_claude.set_resume("fork")
    assert short_of(resume(work, fake_claude.row(short)["sessionId"]).stdout) != short


# Scripted turns


def test_tool_calls_run_hooks_in_the_session_env(work, settings, fake_claude):
    path, log = settings
    short = spawn(work, path, env={"FROM_SPAWN": "yes"})
    assert "FROM_SPAWN" not in os.environ
    ok = fake_claude.bash(short, "ls", stdout="a.txt\n")
    assert not ok.blocked and [h.event for h in ok.hooks] == ["PreToolUse", "PostToolUse"]
    refused = fake_claude.bash(short, "git push origin main")
    assert refused.blocked and refused.reason == "push refused"
    assert [h.event for h in refused.hooks] == ["PreToolUse"]
    runs = logged(log)
    assert all((role, env) == ("worker", "yes") for role, env, _ in runs)
    pre, post = runs[0][2], runs[1][2]
    assert pre["hook_event_name"] == "PreToolUse" and pre["tool_name"] == "Bash"
    assert pre["tool_input"] == {"command": "ls"}
    assert pre["session_id"] == fake_claude.row(short)["sessionId"]
    assert pre["permission_mode"] == "auto" and pre["cwd"] == str(work)
    assert os.path.exists(pre["transcript_path"])
    assert post["tool_response"]["stdout"] == "a.txt\n"
    assert set(post["tool_response"]) >= {"stdout", "stderr", "interrupted"}
    results = [r for r in fake_claude.transcript(short) if r["type"] == "user"
               and isinstance(r["message"]["content"], list)]
    assert [r["message"]["content"][0]["is_error"] for r in results] == [False, True]


def test_project_settings_hooks_follow_setting_sources(work, tmp_path, fake_claude):
    (work / ".claude").mkdir()
    (work / ".claude" / "settings.json").write_text(json.dumps({"hooks": {"PreToolUse": [
        {"hooks": [{"type": "command", "command": "exit 2"}]}]}}))
    empty = tmp_path / "empty.json"
    empty.write_text("{}")
    with_project = short_of(claude("--bg", "-n", "p", "--setting-sources", "project",
                                   "--settings", str(empty), "--", "hi", cwd=work).stdout)
    without = short_of(claude("--bg", "-n", "u", "--setting-sources", "user",
                              "--settings", str(empty), "--", "hi", cwd=work).stdout)
    assert fake_claude.bash(with_project, "ls").blocked
    assert not fake_claude.bash(without, "ls").blocked


def test_matcher_filters_tools(work, tmp_path, fake_claude):
    path = tmp_path / "s.json"
    path.write_text(json.dumps({"hooks": {"PreToolUse": [
        {"matcher": "Edit|Write", "hooks": [{"type": "command", "command": "exit 2"}]}]}}))
    short = spawn(work, path)
    assert not fake_claude.bash(short, "ls").blocked
    assert fake_claude.tool(short, "Write", {"file_path": "x", "content": ""}).blocked


def test_usage_repeats_per_content_block_and_dedups_by_message_id(work, settings,
                                                                  fake_claude):
    short = spawn(work, settings[0])
    fake_claude.usage(short, input=6, output=184, cache_read=122528, cache_write=1614,
                      content=[{"type": "thinking", "thinking": "t"},
                               {"type": "text", "text": "x"},
                               {"type": "tool_use", "id": "toolu_1", "name": "Bash",
                                "input": {"command": "ls"}}])
    fake_claude.usage(short, input=2, output=78, cache_read=61565, cache_write=1012)
    lines = [r["message"] for r in fake_claude.transcript(short) if r["type"] == "assistant"]
    assert len(lines) == 4 and all(len(m["content"]) == 1 for m in lines)
    once = {m["id"]: m["usage"] for m in lines}
    assert sum(u["cache_read_input_tokens"] for u in once.values()) == 122528 + 61565
    naive = sum(m["usage"]["cache_read_input_tokens"] for m in lines)
    assert naive == 3 * 122528 + 61565  # what a per-line sum would wrongly report


def test_end_of_turn(work, settings, fake_claude):
    short = spawn(work, settings[0])
    assert [r.event for r in fake_claude.end_turn(short)] == ["Stop"]
    row = fake_claude.row(short)
    assert (row["status"], row["state"]) == ("idle", "done")


def test_stop_hook_exiting_2_keeps_the_turn_going(work, tmp_path, fake_claude):
    gate = tmp_path / "gate"
    path = tmp_path / "s.json"
    path.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command":
        f"cat >> {tmp_path / 'stop.log'}; echo >> {tmp_path / 'stop.log'}; "
        f"test -e {gate} || {{ echo 'not yet' >&2; exit 2; }}"}]}]}}))
    short = spawn(work, path)
    fake_claude.end_turn(short)
    assert fake_claude.row(short)["state"] == "working"
    assert "not yet" in json.dumps(fake_claude.transcript(short)[-1])
    gate.touch()
    fake_claude.end_turn(short)
    assert fake_claude.row(short)["state"] == "done"
    payloads = [json.loads(x) for x in (tmp_path / "stop.log").read_text().split("\n") if x]
    assert [p["stop_hook_active"] for p in payloads] == [False, True]


def test_background_command_keeps_busy_then_wakes(work, settings, fake_claude):
    short = spawn(work, settings[0])
    fake_claude.bash(short, "echo WOKE", background=True)
    fake_claude.end_turn(short)
    row = fake_claude.row(short)
    assert (row["status"], row["state"]) == ("busy", "working")  # probe B
    assert fake_claude.finish_background(short) == "WOKE\n"
    assert "<task-notification>" in json.dumps(fake_claude.transcript(short)[-1])
    fake_claude.end_turn(short)
    assert fake_claude.row(short)["status"] == "idle"


def test_failed_turn(work, settings, fake_claude):
    short = spawn(work, settings[0])
    assert [r.event for r in fake_claude.fail_turn(short, status=529)] == ["StopFailure"]
    last = fake_claude.transcript(short)[-1]
    assert last["isApiErrorMessage"] and last["apiErrorStatus"] == 529
    assert last["message"]["model"] == "<synthetic>"
    assert fake_claude.row(short)["state"] == "failed"


def test_alive_distinguishes_live_zombie_dead_and_bad_pids():
    for bad in (None, "1", True, False, 0, -1, 1 << 40):
        assert not _alive(bad)
    sleeper = subprocess.Popen(["sleep", "30"])
    try:
        assert _alive(sleeper.pid)
    finally:
        sleeper.kill()
        sleeper.wait(timeout=5)
    assert not _alive(sleeper.pid)

    zombie = subprocess.Popen(["true"])
    try:
        deadline = time.monotonic() + 5
        while _alive(zombie.pid) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not _alive(zombie.pid)
        os.kill(zombie.pid, 0)  # still an unreaped zombie; _alive did not reap it
    finally:
        assert zombie.wait(timeout=5) == 0
    with pytest.raises(ProcessLookupError):
        os.kill(zombie.pid, 0)
    assert not _alive(zombie.pid)


def test_alive_proc_stat_and_eperm_edges(tmp_path, monkeypatch):
    proc = tmp_path / "proc"
    (proc / "self").mkdir(parents=True)
    (proc / "self" / "stat").write_text("1 (init) S 0 1 1\n")
    me = os.getpid()
    stat = proc / str(me) / "stat"
    stat.parent.mkdir()
    stat.write_text(f"{me} (my (odd) Z name) S 1 1 1\n")
    assert _alive(me, proc=proc)
    stat.write_text(f"{me} (my (odd) S name) Z 1 1 1\n")
    assert not _alive(me, proc=proc)
    stat.unlink()
    assert not _alive(me, proc=proc)  # vanished between kill(0) and stat read

    def eperm(_pid: int, _sig: int) -> None:
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(os, "kill", eperm)
    assert _alive(424242, proc=proc)  # hidepid=2: no /proc/<pid>, EPERM proves existence
    pdir = proc / "424242"
    pdir.mkdir()
    (pdir / "stat").write_text("424242 (other) Z 1 1 1\n")
    assert not _alive(424242, proc=proc)  # readable foreign zombie is still dead
    (pdir / "stat").write_text("424242 (other) S 1 1 1\n")
    assert _alive(424242, proc=proc)


def test_fake_agy_live_ignores_zombies(fake_agy):
    zombie = subprocess.Popen(["true"])
    try:
        (fake_agy.state / "pids" / str(zombie.pid)).write_text("")
        deadline = time.monotonic() + 5
        while _alive(zombie.pid) and time.monotonic() < deadline:
            time.sleep(0.01)
        os.kill(zombie.pid, 0)  # zombie still in process table
        assert fake_agy.live() == []
    finally:
        zombie.wait(timeout=5)


def test_darwin_alive_sysctl_fallbacks(monkeypatch):
    rc, err, out_size = -1, errno.ESRCH, 0

    def fake_sysctl(_mib, _nlen, _buf, sizep, _newp, _newlen) -> int:
        ctypes.set_errno(err)
        sizep._obj.value = out_size
        return rc

    monkeypatch.setattr(fake_claude_mod, "_darwin_sysctl", lambda: fake_sysctl)
    monkeypatch.setattr(sys, "platform", "darwin")
    me = os.getpid()
    assert not _darwin_alive(me) and not _alive(me)  # ESRCH: vanished between kill(0) and sysctl
    for code in (errno.EPERM, errno.ENOMEM):
        err = code
        assert _darwin_alive(me) and _alive(me)  # own PID stays live when sysctl fails non-ESRCH
    rc = 0
    assert not _darwin_alive(me) and not _alive(me)  # size == 0: no kinfo_proc returned
    out_size = 16
    assert _darwin_alive(me) and _alive(me)  # truncated/unexpected struct: trust kill(0)
