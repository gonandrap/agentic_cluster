"""agy sessions (docs/vendors.md 4): the translation of agy's tools, the two gates, and the
holder black-box on the fake ACP `agy` (start, turns, a message mid-turn, stop mid tool call, a
killed holder, a crashing hook, a tool that ran unasked, an unknown tool)"""

import json
import os
import signal
import subprocess
import threading
import time
from pathlib import Path

import pytest

from cluster import guards, harness, sessions
from cluster.vendors import agy, agy_selftest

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
    assert agy.permission(s, "run_command", {"CommandLine": "agy acp"}) is not None
    broken = {**s, "branch": "nonsense"}
    assert agy.permission(broken, "run_command", {"CommandLine": "ls"}) is not None


def _bash(s: dict, command: str) -> str | None:
    d = guards.decide("Bash", {"command": command}, guards.context(
        agy.identity_env(s["cluster_home"], SID, s["role"], s["branch"], s["user_home"]),
        s["cwd"]))
    return d.refusal.rule if d.refusal else None


def test_guard_refuses_agy_wherever_it_refuses_claude(cluster_home):
    s = spec(cluster_home)
    for name in ("claude", "agy"):
        want = f"{name}_child"
        # as for claude: a word of a fully parsed ordinary command is not a session
        assert _bash(s, f"grep -r {name} src") is None
        assert _bash(s, f"git log --grep={name}") is None
        for command in (f"python3 -c \"import os; os.system('{name} -p hi')\"",
                        f"env {name} acp", f"/opt/homebrew/bin/{name} acp", f"npx {name}",
                        f"bash -c '{name} acp'", f"sh -c \"$(echo {name}) acp\""):
            assert _bash(s, command) is not None, command
        assert _bash(s, f"python3 -c \"import os; os.system('{name} -p hi')\"") == want
    # agy by path in code too (claude's mention has no path form)
    assert _bash(s, "python3 -c \"import subprocess; subprocess.run(['/opt/x/bin/agy'])\"") \
        == "agy_child"
    assert _bash(s, "python3 -c \"open('src/agy.py'); open('/tmp/agy-acp/x')\"") is None


def test_guard_refuses_vendor_places_named_in_code(cluster_home):
    s = spec(cluster_home)
    home = s["user_home"]
    root = agy.agy_root(cluster_home)
    for text in (f"{home}/.gemini/settings.json", "~/.gemini/settings.json",
                 f"{root}/{CID}/{SID}/gemini/config/hooks.json", ".agents/hooks.json",
                 "sub/_agent/x", "x\\\\.agent\\\\y"):
        why = _bash(s, f"python3 -c \"open('{text}')\"")
        assert why in ("vendor_dir", "vendor_config", "cluster_home"), (text, why)
    assert _bash(s, "python3 -c \"open('agents.txt')\"") is None


def test_guard_refuses_recursive_reads_above_vendor_dirs(tmp_path):
    s = spec(tmp_path / "deep" / "ch")
    above = str(tmp_path / "deep")  # holds ch.agy, not the user's home
    for tool, inp in (("Grep", {"pattern": "x", "path": above}),
                      ("Glob", {"pattern": f"{above}/*.agy/**"})):
        d = guards.decide(tool, inp, guards.context(agy.identity_env(
            s["cluster_home"], SID, "worker", s["branch"], s["user_home"]), s["cwd"]))
        assert d.refusal is not None and d.refusal.rule == "vendor_dir", (tool, d)
    assert _bash(s, f"grep -r x {above}") == "vendor_dir"
    assert _bash(s, f"find {above} -name x") == "vendor_dir"
    assert _bash(s, f"grep -r x {s['user_home']}/.ssh") == "credentials"


def test_guard_refuses_globs_and_links_that_reach_vendor_dirs(tmp_path):
    s = spec(tmp_path / "deep" / "ch")
    deep, home, tree = tmp_path / "deep", s["user_home"], s["cwd"]
    # a glob reaches what lies under its literal prefix, and names what it matches
    for command in (f"grep -r x {deep}/ch.a*", f"ls -R {deep}/ch.ag?",
                    f"cat {deep}/ch.ag?/k/x", f"cat {deep}/*.agy/k/x"):
        assert _bash(s, command) == "vendor_dir", command
    for command in (f"cat {home}/.gemin?/oauth_creds.json", f"ls -R {home}/.gem*",
                    f"cat {home}/.ss?/id_ed25519"):
        assert _bash(s, command) is not None, command
    # a link above a vendor dir, and a vendor dir that is a link, by their real paths
    (tmp_path / "up").symlink_to(deep)
    (tmp_path / "store" / "r").mkdir(parents=True)
    deep.mkdir(exist_ok=True)
    (deep / "ch.agy").symlink_to(tmp_path / "store" / "r")
    guards._place_realpath.cache_clear()  # noqa: SLF001 - a hook is one process per call
    for target in (tmp_path / "up", tmp_path / "store"):
        assert _bash(s, f"grep -r x {target}") == "vendor_dir", target
        d = guards.decide("Grep", {"pattern": "x", "path": str(target)}, guards.context(
            agy.identity_env(s["cluster_home"], SID, "worker", s["branch"], home), tree))
        assert d.refusal is not None and d.refusal.rule == "vendor_dir", (target, d)
    # a glob in the session's own tree stays allowed
    assert _bash(s, f"grep -r x {tree}/src*") is None
    assert _bash(s, "cat src/*.py") is None


def test_guard_folds_case_for_vendor_roots_and_dirs(cluster_home):
    s = spec(cluster_home)
    tree, home = s["cwd"], s["user_home"]
    for path in (f"{tree}/.AGENTS/hooks.json", f"{tree}/sub/_Agent/x", f"{tree}/.Agent/x"):
        why = agy.permission(s, "write_file", {"Path": path, "Content": ""})
        assert why is not None and why.startswith("vendor_config"), (path, why)
    why = agy.permission(s, "read_file", {"Path": f"{home}/.GEMINI/settings.json"})
    assert why is not None and why.startswith("vendor_dir"), why


def test_guard_refuses_the_vendor_dirs_and_customization_roots(cluster_home):
    s = spec(cluster_home)
    root = agy.agy_root(cluster_home)
    gem = f"{s['user_home']}/.gemini"
    for path in (f"{root}/{CID}/{SID}/gemini/config/hooks.json", f"{gem}/settings.json"):
        assert agy.permission(s, "read_file", {"Path": path}) is not None
        assert agy.permission(s, "run_command", {"CommandLine": f"cat {path}"}) is not None
    tree = s["cwd"]
    for r in agy.CUSTOMIZATION_ROOTS:
        why = agy.permission(s, "write_file", {"Path": f"{tree}/{r}/hooks.json", "Content": ""})
        assert why is not None and "vendor_config" in why
    assert agy.permission(s, "read_file", {"Path": f"{tree}/.agents/x"}) is None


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


def test_model_effort_and_role_model():
    v = agy.VENDOR
    assert v.check_model("gemini-3.8-flash") and not v.check_model("opus")
    assert v.role_model("opus") == agy.DEFAULT_MODEL
    assert v.role_model("gemini-3.1-pro") == "gemini-3.1-pro"
    assert v.efforts == ("low", "medium", "high") and not v.background_wait


# -- the holder, black-box on the fake


class Run:
    """One agy session started through the adapter"""

    def __init__(self, cluster_home: Path, fake, role: str = "worker") -> None:
        self.spec = spec(cluster_home, role)
        self.fake = fake
        Path(self.spec["cwd"]).mkdir(parents=True, exist_ok=True)
        self.d = Path(self.spec["dir"])

    def start(self, prompt: str = "hello") -> str:
        composed = harness.Composed(self.spec, [], {}, str(self.d.parent / "settings.json"))
        self.short = agy.VENDOR.start("k-0123abcd-worker-t-1-1", composed, prompt,
                                      cwd=self.spec["cwd"], env=os.environ)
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
    row = agy.VENDOR.roster(os.environ)[0]
    assert (row.short_id, row.session_id, row.alive) == (SID, r.conv, True)
    assert (r.d / "hooks.log").read_text().startswith(res.get("id", "call_"))


def test_a_message_mid_turn_is_prompted_at_once_and_joins_the_turn(cluster_home, fake_agy):
    r = Run(cluster_home, fake_agy)
    r.start()
    fake_agy.tool(r.conv, "run_command", {"CommandLine": "true"})
    got, _ = agy.VENDOR.resume(r.conv, "and also this", cwd=r.spec["cwd"], env=os.environ)
    assert got == SID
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
    assert agy.VENDOR.stop(SID, os.environ, 20)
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
    assert agy.VENDOR.roster(os.environ)[0].pid is None
    got, _ = agy.VENDOR.resume(conv, "you were restarted", cwd=r.spec["cwd"], env=os.environ)
    assert got == SID and agy.alive(r.d)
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
    with pytest.raises(sessions.StartFailed) as e:
        r.start()
    assert e.value.code == "vendor_files_in_tree"
    assert fake_agy.calls() == []


def test_a_version_that_failed_the_self_test_blocks_turns(cluster_home, fake_agy):
    fake_agy.config(version="9.9.9")
    f = agy_selftest.cache_file(cluster_home, "9.9.9")
    agy._write(f, {"version": "9.9.9", "passed": False, "detail": "no hook", "at": time.time()})
    r = Run(cluster_home, fake_agy)
    with pytest.raises(sessions.StartFailed) as e:
        r.start()
    assert e.value.code == "agy_unverified" and "no hook" in e.value.detail
    assert fake_agy.calls() == []
    assert agy.VENDOR.doctor(os.environ)["selftest"] == "failed: no hook"


def test_remove_stops_and_deletes_the_session_dir_but_keeps_the_transcript(cluster_home,
                                                                            fake_agy):
    r = Run(cluster_home, fake_agy)
    r.start()
    r.end_turn()
    assert agy.VENDOR.remove(SID, os.environ)
    assert not r.d.exists() and fake_agy.live() == []
    assert r.transcript("assistant")
    assert agy.VENDOR.roster(os.environ) == []


def test_the_roster_skips_a_vendor_with_no_cli_and_no_live_session(conn, tmp_path,
                                                                    monkeypatch):
    empty = tmp_path / "empty-bin"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    assert sessions.read_roster(os.environ, conn) == []  # neither claude nor agy here
    with pytest.raises(Exception, match="claude"):
        sessions.read_roster(os.environ)  # without the store: every vendor is read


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
