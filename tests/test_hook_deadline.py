"""F27: one hard wall-clock deadline for a pre-tool `cluster hook`, from outside every blocking
call. A decision that blocks (a lookup on a hung mount) is refused within the deadline, in the
vendor's reply shape; the cooperative budgets stay the first line. Portable: no `/proc`"""

import json
import subprocess
import sys
import time

import pytest

from cluster import guards

#: Runs `cluster hook` in a child process with every real-path lookup blocking for a minute,
#: the hard deadline short and the cooperative one out of reach; a `denyjson` vendor answers
#: in JSON with exit 0, as a deny-by-JSON CLI (agy) does
CHILD = r'''
import json, sys, time
from cluster import guards, hook, vendors
from cluster.vendors import claude

class DenyJson(claude.Claude):
    name = "denyjson"
    canonical_hooks = False

    def hook_reply(self, reply):
        if reply.code == 2:
            return vendors.HookReply(0, json.dumps({"decision": "deny",
                                                    "reason": reply.err.strip()}), "")
        return reply

vendors._CACHE["denyjson"] = DenyJson()
guards.HOOK_DEADLINE_S = float(sys.argv[1])
guards.CHECK_DEADLINE_S = 3600.0
def blocked(p):
    time.sleep(60)
    return p
guards._realpath = blocked
guards._read_realpath = blocked
sys.exit(hook.main("hook", sys.argv[2:]))
'''


def _payload(tmp_path, tool_name, tool_input):
    wt = tmp_path / "ch" / "clusters" / "k-0000000a" / "wt" / "t-0000000a"  # its own tree
    return {"hook_event_name": "PreToolUse", "session_id": "s", "cwd": str(wt),
            "tool_name": tool_name, "tool_input": tool_input, "tool_use_id": "t1"}


def _run(tmp_path, vendor, payload, deadline=0.5):
    argv = [sys.executable, "-c", CHILD, str(deadline), "--vendor", vendor, "--home",
            str(tmp_path / "ch"), "--session", "s-00000001", "--role", "worker", "--branch",
            "work/k-0000000a/t-0000000a", "--user-home", str(tmp_path), "PreToolUse"]
    start = time.monotonic()
    p = subprocess.run(argv, input=json.dumps(payload), capture_output=True, text=True,
                       timeout=30)
    return p, time.monotonic() - start


@pytest.mark.parametrize("vendor", ["claude", "codex"])
def test_a_blocking_decision_is_refused_within_the_deadline(tmp_path, vendor):
    p, took = _run(tmp_path, vendor, _payload(tmp_path, "Bash", {"command": "cat a.txt"}))
    assert took < 10, took
    assert p.returncode == 2 and "over_budget" in p.stderr, p.stderr


def test_a_deny_by_json_vendor_gets_its_own_refusal(tmp_path):
    p, took = _run(tmp_path, "denyjson", _payload(tmp_path, "Bash", {"command": "cat a.txt"}))
    assert took < 10, took
    assert p.returncode == 0
    reply = json.loads(p.stdout)
    assert reply["decision"] == "deny" and "over_budget" in reply["reason"]


def test_a_post_tool_call_arms_no_deadline(tmp_path):
    payload = {**_payload(tmp_path, "Bash", {"command": "ls"}),
               "hook_event_name": "PostToolUse", "tool_response": {}}
    argv = [sys.executable, "-c", CHILD.replace("time.sleep(60)", "time.sleep(1.5)"), "0.3",
            "--home", str(tmp_path / "ch"), "--session", "s-00000001", "--role", "worker",
            "PostToolUse"]
    p = subprocess.run(argv, input=json.dumps(payload), capture_output=True, text=True,
                       timeout=30)
    assert "over_budget" not in p.stderr


def test_the_hard_deadline_is_one_budget_above_the_cooperative_one():
    assert 0 < guards.CHECK_DEADLINE_S < guards.HOOK_DEADLINE_S <= 10


@pytest.mark.skipif(sys.platform == "darwin", reason="Linux: /home is a plain directory")
def test_home_is_listed_on_linux():
    assert not any(r == "/home" or "/home".startswith(r + "/")
                   for r in guards.automount_roots())


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS automount points")
def test_macos_automount_roots_match_by_prefix(tmp_path):
    roots = guards.automount_roots()
    assert "/net" in roots
    assert "/System/Volumes/Data/home" in roots
    assert "/Volumes" not in roots


def test_a_glob_in_the_sessions_own_tree_under_an_automount_root_is_listed(tmp_path,
                                                                         monkeypatch):
    """The automount refusal spares the session's own tree (it is mounted: the session runs
    there); another directory under the root stays refused"""
    root = tmp_path / "auto"
    ch = root / "u" / ".cluster"
    wt = ch / "clusters" / "k-0000000a" / "wt" / "t-0000000b"
    wt.mkdir(parents=True)
    (wt / "a.py").write_text("x")
    (root / "other").mkdir()
    monkeypatch.setattr(guards, "AUTOMOUNT_ROOTS", (str(root),))
    env = {"CLUSTER_ROLE": "worker", "CLUSTER_SESSION": "s-00000001", "CLUSTER_HOME": str(ch),
           "CLUSTER_BRANCH": "work/k-0000000a/t-0000000b", "HOME": str(root / "u")}
    c = guards.context(env, str(wt))
    assert guards.check_command("ls *", c).refusal is None
    assert guards.check_command("cat *.py", c).refusal is None
    refusal = guards.check_command(f"ls {root}/other/*", c).refusal
    assert refusal is not None and refusal.rule == "over_budget"
