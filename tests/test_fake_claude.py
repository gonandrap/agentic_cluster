"""The fake `claude` reproduces what the cluster's spawn and resume guards rely on"""

import json
import os
import re
import subprocess

import pytest


def claude(*args, cwd, check=True):
    p = subprocess.run(["claude", *args], cwd=cwd, capture_output=True, text=True)
    if check:
        assert p.returncode == 0, p.stderr
    return p


def short_of(out: str) -> str:
    m = re.search(r"backgrounded · ([0-9a-f]{8})", out)
    assert m, out
    return m.group(1)


@pytest.fixture
def settings(tmp_path):
    """A per-session settings file whose hooks log payloads and refuse `git push`"""
    log = tmp_path / "hooks.log"
    guard = tmp_path / "guard.sh"
    guard.write_text(f"""#!/bin/sh
payload=$(cat)
printf '%s %s\\n' "$CLUSTER_ROLE" "$payload" >> {log}
case "$payload" in *'git push'*) echo 'push refused' >&2; exit 2;; esac
exit 0
""")
    guard.chmod(0o755)
    hook = [{"hooks": [{"type": "command", "command": str(guard)}]}]
    path = tmp_path / "session.json"
    path.write_text(json.dumps({"env": {"CLUSTER_ROLE": "worker"}, "hooks": {
        "PreToolUse": hook, "PostToolUse": hook, "Stop": hook, "StopFailure": hook}}))
    return path, log


@pytest.fixture
def work(tmp_path, fake_claude):
    """A trusted git directory to run sessions in"""
    d = tmp_path / "clone"
    d.mkdir()
    subprocess.run(["git", "init", "-q", str(d)], check=True)
    fake_claude.trust(d)
    return d


def spawn(cwd, settings_path, name="k-1-worker-t-1"):
    out = claude("--bg", "-n", name, "--agent", "cluster-worker", "--setting-sources",
                 "project", "--settings", str(settings_path), "--permission-mode", "auto",
                 "--model", "haiku", "--autocompact", "120000", "--no-chrome", "--",
                 "do the task", cwd=cwd).stdout
    return short_of(out)


def test_version(tmp_path, fake_claude):
    assert "2.1.337" in claude("--version", cwd=tmp_path).stdout


def test_spawn_lists_a_busy_session_with_saved_options(work, settings, fake_claude):
    short = spawn(work, settings[0])
    row = json.loads(claude("agents", "--json", "--all", cwd=work).stdout)[0]
    assert row["id"] == short and row["sessionId"].startswith(short)
    assert (row["name"], row["status"], row["state"]) == ("k-1-worker-t-1", "busy", "working")
    assert row["kind"] == "background" and row["cwd"] == str(work)
    assert isinstance(row["pid"], int)
    assert not any(k.startswith("_") for k in row)
    flags = fake_claude.respawn_flags(short)
    assert flags[flags.index("--settings") + 1] == str(settings[0])
    assert fake_claude.transcript(short)[0]["message"]["content"] == "do the task"


def test_untrusted_git_directory_is_refused_until_trusted(tmp_path, fake_claude, settings):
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
                                  ["--settings", "/nonexistent.json"]])
def test_bad_flags_are_refused(work, fake_claude, args):
    p = claude("--bg", "-n", "x", *args, "--", "hi", cwd=work, check=False)
    assert p.returncode == 1 and p.stderr


def test_stop_leaves_done_and_no_pid(work, settings, fake_claude):
    short = spawn(work, settings[0])
    pid = fake_claude.row(short)["pid"]
    claude("stop", short, cwd=work)
    row = json.loads(claude("agents", "--json", "--all", cwd=work).stdout)[0]
    assert (row["state"], row["pid"]) == ("done", None) and "status" not in row
    assert not os.path.exists(f"/proc/{pid}")
    assert json.loads(claude("agents", "--json", cwd=work).stdout) == []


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
    assert (row["pid"], row["state"]) == (None, "working")
    assert short_of(resume(work, sid).stdout) != short
    claude("stop", short, cwd=work)
    assert short_of(resume(work, sid).stdout) == short


def test_removed_session_resumes_with_the_flags_given_under_its_id(work, settings,
                                                                   fake_claude):
    short = spawn(work, settings[0])
    sid = fake_claude.row(short)["sessionId"]
    claude("stop", short, cwd=work)
    claude("rm", short, cwd=work)
    assert fake_claude.rows() == [] and fake_claude.respawn_flags is not None
    p = resume(work, sid, "--settings", str(settings[0]))
    assert short_of(p.stdout) == short
    assert fake_claude.respawn_flags(short) == ["--settings", str(settings[0])]
    assert "continue" in json.dumps(fake_claude.transcript(short))


def test_removed_session_resumed_bare_loses_its_settings(work, settings, fake_claude):
    short = spawn(work, settings[0])
    sid = fake_claude.row(short)["sessionId"]
    claude("rm", short, cwd=work)
    resume(work, sid)
    assert fake_claude.respawn_flags(short) == []


def test_unknown_conversation_is_refused(work, fake_claude):
    p = resume(work, "00000000-0000-0000-0000-000000000000", check=False)
    assert p.returncode == 1 and "No conversation found" in p.stderr


def test_forced_fork_switch(work, settings, fake_claude):
    short = spawn(work, settings[0])
    claude("stop", short, cwd=work)
    fake_claude.set_resume("fork")
    assert short_of(resume(work, fake_claude.row(short)["sessionId"]).stdout) != short


# Scripted turns


def test_tool_calls_run_hooks_with_the_settings_env(work, settings, fake_claude):
    path, log = settings
    short = spawn(work, path)
    ok = fake_claude.bash(short, "ls")
    assert not ok.blocked and [h.event for h in ok.hooks] == ["PreToolUse", "PostToolUse"]
    refused = fake_claude.bash(short, "git push origin main")
    assert refused.blocked and refused.reason == "push refused"
    assert [h.event for h in refused.hooks] == ["PreToolUse"]
    lines = log.read_text().splitlines()
    assert all(line.startswith("worker ") for line in lines)
    payload = json.loads(lines[0].split(" ", 1)[1])
    assert payload["hook_event_name"] == "PreToolUse" and payload["tool_name"] == "Bash"
    assert payload["tool_input"] == {"command": "ls"}
    assert payload["session_id"] == fake_claude.row(short)["sessionId"]
    assert payload["permission_mode"] == "auto" and payload["cwd"] == str(work)
    assert os.path.exists(payload["transcript_path"])
    results = [r for r in fake_claude.transcript(short) if r["type"] == "user"
               and isinstance(r["message"]["content"], list)]
    assert [r["message"]["content"][0]["is_error"] for r in results] == [False, True]


def test_matcher_filters_tools(work, tmp_path, fake_claude):
    path = tmp_path / "s.json"
    path.write_text(json.dumps({"hooks": {"PreToolUse": [
        {"matcher": "Edit|Write", "hooks": [{"type": "command", "command": "exit 2"}]}]}}))
    short = spawn(work, path)
    assert not fake_claude.bash(short, "ls").blocked
    assert fake_claude.tool(short, "Write", {"file_path": "x", "content": ""}).blocked


def test_usage_and_end_of_turn(work, settings, fake_claude):
    short = spawn(work, settings[0])
    fake_claude.usage(short, input=6, output=184, cache_read=122528, cache_write=1614)
    runs = fake_claude.end_turn(short)
    assert [r.event for r in runs] == ["Stop"]
    usage = [r["message"]["usage"] for r in fake_claude.transcript(short)
             if r["type"] == "assistant"][0]
    assert usage == {"input_tokens": 6, "output_tokens": 184,
                     "cache_read_input_tokens": 122528, "cache_creation_input_tokens": 1614}
    row = fake_claude.row(short)
    assert (row["status"], row["state"]) == ("idle", "done")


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


def test_failed_turn_runs_stop_failure(work, settings, fake_claude):
    short = spawn(work, settings[0])
    assert [r.event for r in fake_claude.fail_turn(short)] == ["StopFailure"]
