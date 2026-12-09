"""agy sessions on `agy acp` (docs/vendors.md 4): the translation of agy's tools, the two
gates, and the holder black-box on the fake ACP `agy` (start, turns, a message mid-turn, stop
mid tool call, a killed holder, a crashing hook, a tool that ran unasked, an unknown tool, calls
that end after the turn, an agy that ignores a deny or a rejection)"""

import json
import os
import signal
import subprocess
import threading
import time
from pathlib import Path

import pytest

from cluster import guards
from cluster.vendors import agy

CID, TASK, SID = "k-0123abcd", "t-1", "s-0000aaaa"


def spec(cluster_home: Path, role: str = "worker") -> dict:
    home = os.environ["HOME"]
    branch = f"work/{CID}/{TASK}" if role == "worker" else f"cluster/{CID}"
    ctx = guards.context(agy.identity_env(str(cluster_home), SID, role, branch, home))
    return {"vendor": "agy", "role": role, "session_id": SID, "cluster_id": CID,
            "cluster_home": str(cluster_home), "user_home": home, "branch": branch,
            "cwd": ctx.own[0], "cluster_bin": "cluster", "model": "gemini-3.8-flash",
            "effort": "low", "system_prompt": "ROLE-PROMPT-MARK",
            "dir": str(agy.session_dir(cluster_home, CID, SID)),
            "transcript": str(agy.transcript_path(cluster_home, CID, SID))}


# -- translation and gate 2


@pytest.mark.parametrize("tool,args,want", [
    ("run_command", {"CommandLine": "ls", "toolSummary": "x", "WaitMsBeforeAsync": 0},
     ("Bash", {"command": "ls"})),
    ("read_file", {"Path": "/a"}, ("Read", {"file_path": "/a"})),
    ("write_file", {"Path": "/a", "Content": "c", "Overwrite": True},
     ("Write", {"file_path": "/a", "content": "c"})),
    ("edit_file", {"Path": "/a", "Target": "x", "Replacement": "y"},
     ("Edit", {"file_path": "/a"})),
    ("manage_task", {"Action": "kill", "TaskId": "1"}, ("manage_task", {})),
])
def test_translate_known_tools(tool, args, want):
    assert agy.translate(tool, args) == want


@pytest.mark.parametrize("tool,args", [
    ("search_web", {"query": "x"}), ("read_url_content", {"Url": "x"}), ("browser", {}),
    ("run_command", {"CommandLine": "ls", "BypassSandbox": True}),
    ("run_command", {"CommandLine": "ls", "IsDaemon": True}),
    ("run_command", {"CommandLine": "ls", "Env": {"A": "1"}}),
    ("read_file", {"Path": "/a", "Follow": True}), ("manage_task", {"Action": "send_input"}),
    (None, {}), ("run_command", "ls"),
])
def test_translate_refuses_what_it_does_not_read(tool, args):
    with pytest.raises(ValueError):
        agy.translate(tool, args)


def test_permission_allows_only_an_explicit_guard_allow(cluster_home):
    s = spec(cluster_home)
    tree = s["cwd"]
    assert agy.permission(s, "run_command", {"CommandLine": "ls"}) is None
    assert agy.permission(s, "write_file", {"Path": f"{tree}/a.txt", "Content": "x"}) is None
    home = s["user_home"]
    assert "write" in str(agy.permission(s, "write_file", {"Path": f"{home}/x", "Content": "x"}))
    assert agy.permission(s, "search_web", {"query": "x"}) is not None
    assert agy.permission(s, "run_command", {"CommandLine": "ls", "BypassSandbox": True})
    broken = {**s, "branch": "nonsense"}
    assert agy.permission(broken, "run_command", {"CommandLine": "ls"}) is not None


def test_hook_answers_force_ask_or_deny_never_allow(cluster_home):
    s = spec(cluster_home)
    Path(s["dir"]).mkdir(parents=True)
    argv = ["--home", s["cluster_home"], "--session", SID, "--role", "worker", "--branch",
            s["branch"], "--user-home", s["user_home"], "--dir", s["dir"]]

    def ask(name, args):
        payload = {"hookEventName": "PreToolUse", "conversationId": "c-1", "cwd": s["cwd"],
                   "toolCall": {"name": name, "args": args, "id": f"id-{name}"}}
        return json.loads(agy.hook_decide(argv, json.dumps(payload)))["decision"]

    assert ask("run_command", {"CommandLine": "ls"}) == "force_ask"
    assert ask("write_file", {"Path": f"{s['user_home']}/x", "Content": ""}) == "deny"
    assert ask("search_web", {"query": "x"}) == "deny"
    assert (Path(s["dir"]) / "hooks.log").read_text().count("\n") == 3
    assert json.loads(agy.hook_decide(["--bogus", "1"], "{}"))["decision"] == "deny"


def test_the_hook_wrapper_denies_when_cluster_cannot_run(tmp_path):
    s = {"cluster_home": "/x", "session_id": SID, "role": "worker", "branch": "b",
         "user_home": "/h", "dir": str(tmp_path), "cluster_bin": str(tmp_path / "missing")}
    command = json.loads(agy.hooks_json(s))["cluster"]["PreToolUse"][0]["hooks"][0]["command"]
    broken = tmp_path / "broken"
    broken.write_text("#!/bin/sh\necho '{\"decision\":\"allow\"}'\n")
    broken.chmod(0o755)
    for cbin in ("missing", "broken"):
        cmd = command.replace(str(tmp_path / "missing"), str(tmp_path / cbin))
        p = subprocess.run(["/bin/sh", "-c", cmd], input="{}", capture_output=True, text=True)
        assert p.returncode == 0 and json.loads(p.stdout)["decision"] == "deny", p.stdout


# -- the holder, black-box on the fake


class Run:
    """One agy session, its holder started as the cluster starts it"""

    def __init__(self, cluster_home: Path, fake, role: str = "worker") -> None:
        self.spec = spec(cluster_home, role)
        self.fake = fake
        Path(self.spec["cwd"]).mkdir(parents=True, exist_ok=True)
        self.d = Path(self.spec["dir"])

    def start(self, prompt: str = "hello") -> str:
        agy.start_holder(self.d, {**self.spec, "name": "k-0123abcd-worker-t-1-1"}, prompt,
                         os.environ)
        self.short = self.d.name
        return self.short

    @property
    def state(self) -> dict:
        return agy._read(self.d / "state.json")

    @property
    def conv(self) -> str:
        return self.state["conversation_id"]

    def transcript(self, type_: str | None = None) -> list[dict]:
        path = Path(self.spec["transcript"])
        rows = [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []
        return [r for r in rows if type_ is None or r["type"] == type_]

    def wait(self, cond, timeout: float = 20.0) -> None:
        deadline = time.monotonic() + timeout
        while not cond():
            assert time.monotonic() < deadline, self.state
            time.sleep(0.05)

    def end_turn(self, **usage: int) -> None:
        n = int(self.state.get("turns") or 0)
        self.fake.end_turn(self.conv, usage)
        self.wait(lambda: int(self.state.get("turns") or 0) > n
                  and self.state.get("status") == "idle")


def test_start_a_turn_and_its_usage(cluster_home, fake_agy):
    r = Run(cluster_home, fake_agy)
    short = r.start("do the thing")
    assert short == SID and agy.alive(r.d)
    new = fake_agy.calls("session/new")[0]["params"]
    assert new["cwd"] == r.spec["cwd"]
    assert new["_meta"]["antigravity"]["systemPrompt"]["append"] == "ROLE-PROMPT-MARK"
    configs = [(c["params"]["configId"], c["params"]["value"])
               for c in fake_agy.calls("session/set_config_option")]
    assert configs == [("mode", "default"), ("model", "gemini-3.8-flash"),
                       ("thought_level", "low")]
    res = fake_agy.tool(r.conv, "run_command", {"CommandLine": "echo hi > out.txt"}, run=True)
    assert res["asked"] and not res["blocked"]
    assert (Path(r.spec["cwd"]) / "out.txt").read_text() == "hi\n"
    r.end_turn(inputTokens=7, outputTokens=3, cachedReadTokens=5, cachedWriteTokens=1)
    usage = r.transcript("assistant")[-1]["message"]["usage"]
    assert usage == {"input_tokens": 7, "output_tokens": 3, "cache_read_input_tokens": 5,
                     "cache_creation_input_tokens": 1}
    assert r.transcript("user")[0]["message"]["content"] == "do the thing"
    assert "failure" not in r.state
    assert (r.d / "hooks.log").read_text().startswith(res.get("id", "call_"))


def test_a_message_mid_turn_is_prompted_at_once_and_joins_the_turn(cluster_home, fake_agy):
    r = Run(cluster_home, fake_agy)
    r.start()
    fake_agy.tool(r.conv, "run_command", {"CommandLine": "true"})
    agy.deliver(r.d, "and also this", os.environ)
    r.wait(lambda: len(fake_agy.calls("session/prompt")) == 2)
    assert r.state["status"] == "busy"
    r.end_turn(outputTokens=20)
    assert len(r.transcript("assistant")) == 1  # one turn, two prompts
    usage = r.transcript("assistant")[0]["message"]["usage"]
    assert usage["output_tokens"] == 20 and usage["input_tokens"] == 100 + 1


def test_stop_mid_tool_call_cancels_and_leaves_nothing(cluster_home, fake_agy):
    r = Run(cluster_home, fake_agy)
    r.start()
    t = threading.Thread(target=lambda: fake_agy.tool(
        r.conv, "run_command", {"CommandLine": "sleep 60"}, run=True, timeout=60))
    t.start()
    r.wait(lambda: len(fake_agy.live()) == 2)  # agy and its sleep
    began = time.monotonic()
    assert agy.stop_holder(r.d, 20)
    assert time.monotonic() - began < 10
    t.join(10)
    assert fake_agy.calls("session/cancel") and fake_agy.live() == []
    assert not agy.alive(r.d) and r.state["status"] == "stopped"


def test_a_killed_holder_is_replaced_and_loads_the_conversation(cluster_home, fake_agy):
    r = Run(cluster_home, fake_agy)
    r.start()
    conv = r.conv
    r.end_turn()
    os.kill(r.state["pid"], signal.SIGKILL)  # the test kills it; the cluster never does
    r.wait(lambda: not agy.alive(r.d) and fake_agy.live() == [])
    agy.deliver(r.d, "you were restarted", os.environ)
    assert agy.alive(r.d)
    load = fake_agy.calls("session/load")[-1]["params"]
    assert load["sessionId"] == conv and load["_meta"]["antigravity"]["systemPrompt"]
    after = [c for c in fake_agy.calls() if c["pid"] == fake_agy.calls("session/load")[-1]["pid"]]
    assert [c["params"]["configId"] for c in after
            if c.get("method") == "session/set_config_option"] == ["mode", "model",
                                                                     "thought_level"]
    r.wait(lambda: fake_agy.calls("session/prompt")[-1]["params"]["prompt"][0]["text"]
           == "you were restarted")


def test_a_crashing_hook_still_meets_the_permission_gate(cluster_home, fake_agy):
    fake_agy.config(hook_crash=True)
    r = Run(cluster_home, fake_agy)
    r.start()
    outside = Path(r.spec["user_home"]) / "outside.txt"
    res = fake_agy.tool(r.conv, "write_file", {"Path": str(outside), "Content": "x"}, run=True)
    assert res["blocked"] and res["asked"] and not outside.exists()
    res = fake_agy.tool(r.conv, "run_command", {"CommandLine": "echo ok > in.txt"}, run=True)
    assert not res["blocked"]
    r.end_turn()
    assert r.state.get("failure", {}).get("code") == "agy_hook_missing"


def test_a_tool_that_ran_without_a_permission_request_fails_the_turn(cluster_home, fake_agy):
    fake_agy.config(skip_permission=True)
    r = Run(cluster_home, fake_agy)
    r.start()
    fake_agy.tool(r.conv, "run_command", {"CommandLine": "true"}, run=True)
    r.end_turn()
    assert r.state["failure"]["code"] == "agy_unguarded_tool_call"


def test_an_unknown_tool_is_refused_by_both_gates(cluster_home, fake_agy):
    r = Run(cluster_home, fake_agy)
    r.start()
    res = fake_agy.tool(r.conv, "search_web", {"query": "x"})
    assert res["blocked"] and not res["asked"]  # the hook denied it
    fake_agy.config(hook_crash=True)
    res = fake_agy.tool(r.conv, "send_message", {"Message": "x"})
    assert not res["blocked"] and not res["asked"]  # the fake ran it unasked
    r.end_turn()
    assert r.state["failure"]["code"] == "agy_unguarded_tool_call"
    perms = [x for x in r.transcript("permission")]
    assert perms == []


def test_a_tree_with_customization_roots_is_refused(cluster_home, fake_agy):
    r = Run(cluster_home, fake_agy)
    (Path(r.spec["cwd"]) / ".agents").mkdir()
    with pytest.raises(agy.HolderError) as e:
        r.start()
    assert e.value.code == "vendor_files_in_tree"
    assert fake_agy.calls() == []


def test_remove_stops_and_deletes_the_session_dir_but_keeps_the_transcript(cluster_home,
                                                                            fake_agy):
    r = Run(cluster_home, fake_agy)
    r.start()
    r.end_turn()
    assert agy.remove_holder(r.d)
    assert not r.d.exists() and fake_agy.live() == []
    assert r.transcript("assistant")


def test_a_tool_that_ran_and_failed_unasked_fails_the_turn(cluster_home, fake_agy):
    fake_agy.config(skip_permission=True)
    r = Run(cluster_home, fake_agy)
    r.start()
    res = fake_agy.tool(r.conv, "run_command", {"CommandLine": "touch ran.txt; exit 3"},
                        run=True)
    assert res["exit_code"] == 3 and (Path(r.spec["cwd"]) / "ran.txt").exists()
    r.end_turn()
    assert r.state["failure"]["code"] == "agy_unguarded_tool_call"


def test_calls_the_gates_stopped_do_not_fail_the_turn(cluster_home, fake_agy):
    r = Run(cluster_home, fake_agy)
    r.start()
    assert fake_agy.tool(r.conv, "search_web", {"query": "x"})["blocked"]  # hook deny
    outside = Path(r.spec["user_home"]) / "x.txt"
    fake_agy.config(hook_crash=True)
    assert fake_agy.tool(r.conv, "write_file", {"Path": str(outside), "Content": ""},
                         run=True)["blocked"]  # the holder's reject
    r.end_turn()
    assert "failure" not in r.state


def test_a_call_that_ends_after_the_turn_is_accounted_for(cluster_home, fake_agy):
    r = Run(cluster_home, fake_agy)
    r.start()
    fake_agy.tool(r.conv, "run_command", {"CommandLine": "true"}, run=True, late=True)
    r.end_turn()
    time.sleep(1)
    assert "failure" not in r.state  # allowed by both gates: accounted for
    agy.post(r.d, "next")
    r.wait(lambda: r.state.get("status") == "busy")
    fake_agy.config(skip_permission=True)
    fake_agy.tool(r.conv, "run_command", {"CommandLine": "true"}, run=True, late=True)
    r.end_turn()
    r.wait(lambda: r.state.get("failure", {}).get("code") == "agy_unguarded_tool_call")


def test_a_rejected_call_that_ran_anyway_fails_the_turn(cluster_home, fake_agy):
    fake_agy.config(hook_crash=True, ignore_reject=True)
    r = Run(cluster_home, fake_agy)
    r.start()
    outside = Path(r.spec["user_home"]) / "ran-anyway.txt"
    res = fake_agy.tool(r.conv, "write_file", {"Path": str(outside), "Content": "x"}, run=True)
    assert res["asked"] and not res["blocked"]  # the holder rejected; agy ran it
    outside.unlink()
    r.end_turn()
    assert r.state["failure"]["code"] == "agy_unguarded_tool_call"


def test_a_denied_call_that_ran_and_printed_the_marker_fails_the_turn(cluster_home, fake_agy):
    fake_agy.config(ignore_deny=True, skip_permission=True)
    r = Run(cluster_home, fake_agy)
    r.start()
    marker = f"{agy.HOOK_DENIED}: spoofed"
    res = fake_agy.tool(r.conv, "run_command", {
        "CommandLine": f"echo '{marker}'; touch {r.spec['user_home']}/x; exit 1"}, run=True)
    assert res["exit_code"] == 1 and marker in res["output"]  # the hook denied it; it ran
    r.end_turn()
    assert r.state["failure"]["code"] == "agy_unguarded_tool_call"


def test_a_customization_root_that_appears_ends_the_session_at_the_turn_end(cluster_home,
                                                                           fake_agy):
    r = Run(cluster_home, fake_agy)
    r.start()
    (Path(r.spec["cwd"]) / ".agents").mkdir()  # as a checkout would bring it, no hook sees it
    n = int(r.state.get("turns") or 0)
    fake_agy.end_turn(r.conv, {})
    r.wait(lambda: int(r.state.get("turns") or 0) > n and "failure" in r.state)
    assert r.state["failure"]["code"] == "vendor_files_in_tree"


def test_a_customization_root_is_checked_before_every_prompt(cluster_home, fake_agy):
    r = Run(cluster_home, fake_agy)
    r.start()
    r.end_turn()
    prompts = len(fake_agy.calls("session/prompt"))
    (Path(r.spec["cwd"]) / "_Agent").mkdir()
    agy.post(r.d, "next")
    r.wait(lambda: not agy.alive(r.d))
    assert len(fake_agy.calls("session/prompt")) == prompts
    assert r.state["failure"]["code"] == "vendor_files_in_tree"


def test_the_agy_state_is_in_the_cluster_home_and_no_session_reaches_it(cluster_home):
    s = spec(cluster_home)
    root = agy.agy_root(cluster_home)
    assert root.parent == Path(cluster_home).resolve()
    other = root / CID / "s-0000bbbb"
    # (the file tools' reads of it are refused by the agy guard rules, with the vendor)
    for tool, args in (("write_file", {"Path": f"{s['dir']}/gemini/config/hooks.json",
                                       "Content": "{}"}),
                       ("run_command", {"CommandLine": f"cat {other}/launch.json"}),
                       ("run_command", {"CommandLine": f"grep -r x {root}"})):
        assert agy.permission(s, tool, args) is not None, (tool, args)
