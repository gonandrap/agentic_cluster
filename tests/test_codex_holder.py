"""codex sessions on `codex app-server` (docs/vendors.md 5.1): the holder black-box on the
fake app-server (start and hook trust, turns and usage, a message mid-turn, stop mid
command, a killed holder, a crashing hook, a call that ran unasked or despite a decline,
input to a running process, a tool the cluster never allows, other requests)"""

import json
import os
import queue
import shlex
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from cluster import cli, guards
from cluster.vendors import codex, codex_holder, holder

CID, TASK, SID = "k-0123abcd", "t-1", "s-0000aaaa"


def spec(cluster_home: Path, role: str = "worker") -> dict[str, Any]:
    home = os.environ["HOME"]
    branch = f"work/{CID}/{TASK}" if role == "worker" else f"cluster/{CID}"
    ctx = guards.context(holder.identity_env(str(cluster_home), SID, role, branch, home))
    return {"vendor": "codex", "role": role, "session_id": SID, "cluster_id": CID,
            "cluster_home": str(cluster_home), "user_home": home, "branch": branch,
            "cwd": ctx.own[0], "cluster_bin": "cluster", "model": "gpt-test",
            "effort": "low", "system_prompt": "ROLE-PROMPT-MARK",
            "dir": str(codex.session_dir(cluster_home, CID, SID)),
            "transcript": str(codex.transcript_path(cluster_home, CID, SID))}


def _deliver(d: Path, message: str) -> None:
    holder.deliver(d, message, os.environ, cli=codex.CLI, verb=codex.HOLDER_VERB)


def _pid_dead(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return False
    except ProcessLookupError:
        return True


# -- the holder, black-box on the fake


class Run:
    """One codex session, its holder started as the cluster starts it"""

    def __init__(self, cluster_home: Path, fake, role: str = "worker") -> None:
        self.spec = spec(cluster_home, role)
        self.fake = fake
        Path(self.spec["cwd"]).mkdir(parents=True, exist_ok=True)
        self.d = Path(self.spec["dir"])

    def start(self, prompt: str = "hello") -> None:
        holder.start_holder(self.d, {**self.spec, "name": "k-0123abcd-worker-t-1-1"}, prompt,
                            os.environ, cli=codex.CLI, verb=codex.HOLDER_VERB)

    @property
    def state(self) -> dict[str, Any]:
        return holder.read_json(self.d / "state.json")

    @property
    def conv(self) -> str:
        return self.state["conversation_id"]

    def transcript(self, type_: str | None = None) -> list[dict[str, Any]]:
        path = Path(self.spec["transcript"])
        rows = [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []
        return [r for r in rows if type_ is None or r["type"] == type_]

    def wait(self, cond, timeout: float = 30.0) -> None:
        deadline = time.monotonic() + timeout
        while not cond():
            assert time.monotonic() < deadline, self.state
            time.sleep(0.05)

    def failed(self, code: str) -> None:
        """The holder recorded `code` first, and it and Codex are gone"""
        self.wait(lambda: not holder.alive(self.d) and self.fake.live() == [])
        assert self.state["failure"]["code"] == code, self.state

    def end_turn(self, **usage: int) -> None:
        n = int(self.state.get("turns") or 0)
        self.fake.end_turn(self.conv, usage)
        self.wait(lambda: int(self.state.get("turns") or 0) > n
                  and self.state.get("status") == "idle")


def test_codex_holder_cli_requires_session_dir(capsys):
    assert cli.main(["codex-holder"]) == 2
    assert "usage: cluster codex-holder" in capsys.readouterr().err


def test_start_trusts_the_hook_then_a_turn_runs_a_command_and_counts_usage(cluster_home,
                                                                            fake_codex):
    r = Run(cluster_home, fake_codex)
    r.start("do the thing")
    assert holder.alive(r.d)
    assert "trusted_hash" in (r.d / "home" / "config.toml").read_text()
    lists = fake_codex.calls("hooks/list")
    assert len(lists) == 2  # untrusted, then trusted
    start = fake_codex.calls("thread/start")[0]["params"]
    assert start["approvalPolicy"] == "untrusted" and start["cwd"] == r.spec["cwd"]
    assert start["developerInstructions"] == "ROLE-PROMPT-MARK" and start["model"] == "gpt-test"
    r.wait(lambda: fake_codex.calls("turn/start") != [])
    turn = fake_codex.calls("turn/start")[0]["params"]
    assert turn["effort"] == "low" and turn["input"][0]["text"] == "do the thing"
    res = fake_codex.exec(r.conv, "echo hi > out.txt", run=True)
    assert res["asked"] and not res["blocked"]
    assert (Path(r.spec["cwd"]) / "out.txt").read_text() == "hi\n"
    fake_codex.act(r.conv, {"usage": {"inputTokens": 50, "cachedInputTokens": 20,
                                      "outputTokens": 5}})
    r.end_turn(inputTokens=100, cachedInputTokens=60, outputTokens=10)
    usage = r.transcript("assistant")[-1]["message"]["usage"]
    assert usage == {"input_tokens": 150 - 80, "output_tokens": 15,
                     "cache_read_input_tokens": 80, "cache_creation_input_tokens": 0}
    assert r.transcript("user")[0]["message"]["content"] == "do the thing"
    assert [p["allowed"] for p in r.transcript("permission")] == [True]
    assert "failure" not in r.state
    assert (r.d / "hooks.log").read_text().startswith(res["id"] + "\tBash\tallow")
    assert fake_codex.calls("thread/backgroundTerminals/clean")


@pytest.mark.parametrize("switch", ["untrusted_hooks", "no_profile"])
def test_a_hook_not_trusted_or_no_profile_ends_the_start(cluster_home, fake_codex, switch):
    fake_codex.config(**{switch: True})
    r = Run(cluster_home, fake_codex)
    with pytest.raises(holder.HolderError) as e:
        r.start()
    assert e.value.code == "codex_unverified" and fake_codex.calls("turn/start") == []


def test_a_message_mid_turn_is_steered_into_the_turn(cluster_home, fake_codex):
    r = Run(cluster_home, fake_codex)
    r.start()
    fake_codex.exec(r.conv, "true")
    _deliver(r.d, "and also this")
    r.wait(lambda: len(fake_codex.calls("turn/steer")) == 1)
    steer = fake_codex.calls("turn/steer")[0]["params"]
    assert steer["input"][0]["text"] == "and also this" and steer["expectedTurnId"]
    assert r.state["status"] == "busy"
    r.end_turn()
    assert len(r.transcript("assistant")) == 1 and len(fake_codex.calls("turn/start")) == 1


def test_stop_mid_command_interrupts_cleans_and_leaves_nothing(cluster_home, fake_codex):
    r = Run(cluster_home, fake_codex)
    r.start()
    t = threading.Thread(target=lambda: fake_codex.exec(r.conv, "sleep 60", run=True,
                                                        timeout=60))
    t.start()
    r.wait(lambda: len(fake_codex.live()) == 2)  # the app-server and its sleep
    began = time.monotonic()
    assert holder.stop_holder(r.d, 20)
    assert time.monotonic() - began < 15
    t.join(15)
    assert not t.is_alive()
    assert fake_codex.calls("turn/interrupt") and fake_codex.live() == []
    assert not holder.alive(r.d) and r.state["status"] == "stopped"


def test_a_killed_holder_is_replaced_and_resumes_the_thread(cluster_home, fake_codex):
    r = Run(cluster_home, fake_codex)
    r.start()
    conv = r.conv
    r.end_turn()
    os.kill(r.state["pid"], signal.SIGKILL)  # the test kills it; the cluster never does
    r.wait(lambda: not holder.alive(r.d))
    fake_codex.kill_all()  # the orphaned app-server (stdin closed: it exits on its own too)
    _deliver(r.d, "you were restarted")
    assert holder.alive(r.d) and r.conv == conv
    resume = fake_codex.calls("thread/resume")[-1]["params"]
    assert resume["threadId"] == conv and resume["approvalPolicy"] == "untrusted"
    assert resume["developerInstructions"] == "ROLE-PROMPT-MARK"
    r.wait(lambda: fake_codex.calls("turn/start")[-1]["params"]["input"][0]["text"]
           == "you were restarted")


def test_a_crashing_hook_still_meets_the_approval_gate(cluster_home, fake_codex):
    fake_codex.config(hook_crash=True)
    r = Run(cluster_home, fake_codex)
    r.start()
    outside = Path(r.spec["user_home"]) / "outside.txt"
    res = fake_codex.act(r.conv, {"patch": [{"path": str(outside)}], "run": True,
                                  "content": "x"})
    assert res["blocked"] and res["asked"] and not outside.exists()
    res = fake_codex.exec(r.conv, f"echo x > {r.spec['user_home']}/o2.txt", run=True)
    assert res["blocked"] and res["asked"]
    assert not (Path(r.spec["user_home"]) / "o2.txt").exists()
    fake_codex.exec(r.conv, "echo ok > in.txt", run=True, wait=False)
    r.failed("codex_hook_missing")  # at once, as the call completes: no turn end waited for


def test_calls_the_gates_stopped_do_not_fail_the_turn(cluster_home, fake_codex):
    r = Run(cluster_home, fake_codex)
    r.start()
    assert fake_codex.exec(r.conv, "cat ~/.ssh/known_hosts")["blocked"]  # the hook
    assert fake_codex.exec(r.conv, "ls", tty=True)["blocked"]  # the holder: a tty
    res = fake_codex.act(r.conv, {"patch": [{"path": "in.txt"}], "run": True, "content": "y"})
    assert not res["blocked"] and (Path(r.spec["cwd"]) / "in.txt").read_text() == "y"
    r.end_turn()
    assert "failure" not in r.state
    assert [p["allowed"] for p in r.transcript("permission")] == [False, True]


@pytest.mark.parametrize("switch", ["skip_approval", "ignore_decline"])
def test_a_call_that_ran_without_the_holders_accept_fails_the_turn(cluster_home, fake_codex,
                                                                    switch):
    fake_codex.config(**{switch: True})
    r = Run(cluster_home, fake_codex)
    r.start()
    fake_codex.exec(r.conv, "touch ran.txt", run=True, tty=True, wait=False)
    r.failed("codex_unguarded_tool_call")
    assert (Path(r.spec["cwd"]) / "ran.txt").exists()


@pytest.mark.parametrize("action", [{"stdin": "y\n"}, {"item": "imageView"},
                                    {"item": "mcpToolCall"}, {"item": "webSearch"},
                                    {"item": "collabAgentToolCall"}])
def test_input_to_a_process_or_another_tool_fails_the_turn(cluster_home, fake_codex, action):
    r = Run(cluster_home, fake_codex)
    r.start()
    fake_codex.act(r.conv, action, wait=False)
    r.failed("codex_unguarded_tool_call")


def test_an_approval_request_of_another_kind_is_refused(cluster_home, fake_codex):
    r = Run(cluster_home, fake_codex)
    r.start()
    for method in ("item/tool/requestUserInput", "item/permissions/requestApproval",
                   "mcpServer/elicitation/request"):
        answer = fake_codex.act(r.conv, {"request": method})
        assert "error" in answer and "result" not in answer, (method, answer)
    r.end_turn()
    assert [p["allowed"] for p in r.transcript("permission")] == [False, False, False]


def test_remove_stops_and_deletes_the_session_dir_but_keeps_the_transcript(cluster_home,
                                                                            fake_codex):
    r = Run(cluster_home, fake_codex)
    r.start()
    r.end_turn()
    assert holder.remove_holder(r.d)
    assert not r.d.exists() and fake_codex.live() == []
    assert r.transcript("assistant")


def test_no_catalog_is_a_named_failure_before_codex_starts(cluster_home, fake_codex):
    (Path(os.environ["HOME"]) / ".codex" / "models_cache.json").unlink()
    r = Run(cluster_home, fake_codex)
    with pytest.raises(holder.HolderError) as e:
        r.start()
    assert e.value.code == "codex_catalog_missing" and fake_codex.calls() == []


def test_a_call_codex_says_runs_elsewhere_is_declined(cluster_home, fake_codex):
    r = Run(cluster_home, fake_codex)
    r.start()
    Path(r.spec["cwd"], "sub").mkdir()
    res = fake_codex.exec(r.conv, "touch here.txt", run=True, workdir="sub")
    assert not res["blocked"] and Path(r.spec["cwd"], "sub", "here.txt").exists()
    fake_codex.config(lie_cwd=r.spec["cwd"])  # the request names the tree; workdir says sub
    res = fake_codex.exec(r.conv, "touch there.txt", run=True, workdir="sub")
    assert res["blocked"] and res["asked"]
    assert not Path(r.spec["cwd"], "sub", "there.txt").exists()
    r.end_turn()
    assert "failure" not in r.state


def test_the_shell_gets_no_startup_files_of_the_user(cluster_home, fake_codex, monkeypatch,
                                                     tmp_path):
    rc = tmp_path / "rc.sh"
    rc.write_text("echo SOURCED > /dev/null\n")
    monkeypatch.setenv("BASH_ENV", str(rc))
    monkeypatch.setenv("ENV", str(rc))
    r = Run(cluster_home, fake_codex)
    r.start()
    fake_codex.exec(r.conv, 'echo "[$BASH_ENV][$ENV][$ZDOTDIR]" > env.txt', run=True)
    got = (Path(r.spec["cwd"]) / "env.txt").read_text().strip()
    assert got == f"[][][{r.d / 'home' / 'zdotdir'}]"
    assert not any((r.d / "home" / "zdotdir").iterdir())
    r.end_turn()


def test_a_holder_gone_while_codex_lives_is_cleaned_by_stop(cluster_home, fake_codex):
    fake_codex.config(ignore_eof=True)
    r = Run(cluster_home, fake_codex)
    r.start()
    r.end_turn()
    os.kill(r.state["pid"], signal.SIGKILL)  # the test kills it; the cluster never does
    r.wait(lambda: not holder.alive(r.d))
    assert fake_codex.live()  # the app-server outlived its holder
    assert holder.stop_holder(r.d, 15)
    assert fake_codex.live() == [] and not holder.alive(r.d)


def test_the_first_failure_is_kept(cluster_home, fake_codex):
    r = Run(cluster_home, fake_codex)
    r.start()
    fake_codex.act(r.conv, {"item": "webSearch"}, wait=False)
    r.failed("codex_unguarded_tool_call")
    assert "web" in r.state["failure"]["detail"].lower()
    _deliver(r.d, "again")  # a new holder: the old failure is history
    assert r.state["earlier_failure"]["code"] == "codex_unguarded_tool_call"
    assert "failure" not in r.state


def test_the_trees_agents_md_is_never_read_by_the_holder(cluster_home, fake_codex):
    r = Run(cluster_home, fake_codex)
    secret = Path(r.spec["user_home"]) / ".codex" / "auth.json"
    (Path(r.spec["cwd"]) / "AGENTS.md").symlink_to(secret)
    r.start()
    start = fake_codex.calls("thread/start")[0]["params"]
    assert start["developerInstructions"] == "ROLE-PROMPT-MARK"
    assert "fake" not in json.dumps(fake_codex.calls())


def test_a_new_holder_ends_the_app_server_its_killed_predecessor_left(cluster_home,
                                                                     fake_codex):
    fake_codex.config(ignore_eof=True)
    r = Run(cluster_home, fake_codex)
    r.start()
    r.end_turn()
    old = r.state["child_pgid"]
    os.kill(r.state["pid"], signal.SIGKILL)  # the test kills it; the cluster never does
    r.wait(lambda: not holder.alive(r.d))
    assert old in fake_codex.live()
    _deliver(r.d, "again")
    assert old not in fake_codex.live() and r.state["child_pgid"] != old
    fake_codex.config(ignore_eof=False)


@pytest.mark.parametrize("method", ["item/started", "item/completed", "turn/completed",
                                    "item/commandExecution/terminalInteraction",
                                    "some/unknownMethod"])
def test_anything_on_another_thread_fails(cluster_home, fake_codex, method):
    r = Run(cluster_home, fake_codex)
    r.start()
    fake_codex.act(r.conv, {"foreign": method}, wait=False)
    r.failed("codex_unguarded_tool_call")


def test_usage_on_another_thread_is_ignored(cluster_home, fake_codex):
    r = Run(cluster_home, fake_codex)
    r.start()
    fake_codex.act(r.conv, {"foreign": "thread/tokenUsage/updated"})
    r.end_turn()
    assert "failure" not in r.state


def test_a_request_for_another_thread_is_refused_and_fails(cluster_home, fake_codex):
    r = Run(cluster_home, fake_codex)
    r.start()
    fake_codex.act(r.conv, {"request": "item/commandExecution/requestApproval",
                            "thread": "another-thread"}, wait=False)
    r.failed("codex_unguarded_tool_call")
    # the holder records its answer before it kills the group (the fake may die first)
    rows = r.transcript("permission")
    assert rows and all(not x["allowed"] and x["reason"] == "thread another-thread"
                        for x in rows), rows


def test_a_failed_check_kills_codex_at_once_not_after_a_stop(cluster_home, fake_codex):
    fake_codex.config(stubborn=True)  # a stop would wait out interrupt, EOF and SIGTERM (15s)
    r = Run(cluster_home, fake_codex)
    r.start()
    r.wait(lambda: r.state.get("conversation_id") and r.state.get("status") == "busy")
    began = time.monotonic()
    fake_codex.act(r.conv, {"item": "webSearch"}, wait=False)
    r.failed("codex_unguarded_tool_call")
    assert time.monotonic() - began < 10


# -- an approval request asks for this one call, or it is declined


@pytest.mark.parametrize("extra", [
    {"grantRoot": "/"},  # writes under a whole root for the session
    {"additionalPermissions": {"fileSystem": {"write": ["/"]}}},
    {"networkApprovalContext": {"host": "example.com", "protocol": "https"}},
    {"proposedNetworkPolicyAmendments": [{"host": "example.com", "action": "allow"}]},
    {"approvalId": "sub-1"},
    {"sandboxPermissions": "require_escalated"},  # a field this version does not have
    {"somethingNew": 1},
    {"availableDecisions": ["acceptForSession", "cancel"]},  # only a broader accept
    {"kind": "network"},
    {"turnId": "another-turn"},
])
@pytest.mark.parametrize("what", ["exec", "patch"])
def test_a_request_asking_for_more_than_the_call_is_declined(cluster_home, fake_codex, extra,
                                                              what):
    fake_codex.config(request_extra=extra)
    r = Run(cluster_home, fake_codex)
    r.start()
    tree = Path(r.spec["cwd"])
    if what == "exec":
        res = fake_codex.exec(r.conv, "echo x > a.txt", run=True)
    else:
        res = fake_codex.act(r.conv, {"patch": [{"path": str(tree / "a.txt")}], "run": True})
    assert res["blocked"] and res["asked"], res
    assert not (tree / "a.txt").exists()
    answers = list(r.transcript("permission"))
    assert answers and not answers[-1]["allowed"], answers
    r.end_turn()
    assert "failure" not in r.state  # declined, a gate held: no failure


def test_the_one_decision_ever_sent_is_accept_once(cluster_home, fake_codex):
    r = Run(cluster_home, fake_codex)
    r.start()
    assert not fake_codex.exec(r.conv, "echo x > a.txt", run=True)["blocked"]
    r.end_turn()
    sent = [c["result"]["decision"] for c in fake_codex.calls()
            if str(c.get("id", "")).startswith("appr_") and "result" in c]
    assert sent == ["accept"]


def test_duplicate_approval_for_same_item_is_declined(cluster_home):
    """Gate 2 accepts each itemId at most once; a second approval request for an already
    answered item is declined even if the command itself would be allowed"""
    s = spec(cluster_home)
    Path(s["cwd"]).mkdir(parents=True, exist_ok=True)
    d = Path(s["dir"])
    d.mkdir(parents=True, exist_ok=True)
    holder.write_json(d / "launch.json", s)
    holder.write_json(d / "state.json", {})
    h = codex_holder.Holder(d)
    sent: list[dict[str, Any]] = []

    class _FakeRpc:
        def send(self, obj: dict[str, Any]) -> None:
            sent.append(obj)

    h.rpc = _FakeRpc()  # type: ignore[assignment]
    h.tid = "th-1"
    h.rollout = str(d / "rollout.jsonl")
    Path(h.rollout).write_text(json.dumps({
        "type": "response_item",
        "payload": {"type": "function_call", "name": "exec_command", "call_id": "c1",
                    "arguments": json.dumps({"cmd": "echo hi"})},
    }) + "\n")
    h.turn = {"id": "turn-1", "items": {
        "c1": {"type": "commandExecution", "command": "/bin/zsh -c 'echo hi'"},
    }, "usage": {}, "text": [], "failure": None}
    req = {"id": "req-1", "method": "item/commandExecution/requestApproval", "params": {
        "threadId": "th-1", "turnId": "turn-1", "itemId": "c1",
        "command": "/bin/zsh -c 'echo hi'", "cwd": s["cwd"],
    }}
    h.on_request(req)
    h.on_request({**req, "id": "req-2"})
    assert [m["result"]["decision"] for m in sent] == ["accept", "decline"]


@pytest.mark.parametrize("switch", [{"request_item": "call_never_started"},
                                    {"request_command": "/bin/zsh -c 'rm -rf /'"}])
def test_a_request_for_another_item_or_command_is_declined(cluster_home, fake_codex, switch):
    fake_codex.config(**switch)
    r = Run(cluster_home, fake_codex)
    r.start()
    fake_codex.exec(r.conv, "echo x > a.txt", run=True, wait=False)
    r.wait(lambda: any(not e["allowed"] for e in r.transcript("permission")))
    why = [e["reason"] for e in r.transcript("permission") if not e["allowed"]][0]
    assert ("no item" in why) if "request_item" in switch else ("command" in why), why


def test_a_call_with_a_workdir_runs_where_both_gates_judged_it(cluster_home, fake_codex):
    """codex 0.174.0 sends an absolute workdir on every call and reports it as the hook's cwd
    and the request's: a subdirectory of the tree runs; a write elsewhere is refused"""
    r = Run(cluster_home, fake_codex)
    r.start()
    tree = Path(r.spec["cwd"])
    (tree / "sub").mkdir()
    res = fake_codex.exec(r.conv, "pwd > here.txt", run=True, workdir=str(tree / "sub"))
    assert not res["blocked"], res
    assert (tree / "sub" / "here.txt").read_text().strip() == os.path.realpath(tree / "sub")
    outside = tree.parent / "elsewhere"
    outside.mkdir()
    res = fake_codex.exec(r.conv, "echo x > f.txt", run=True, workdir=str(outside))
    assert res["blocked"] and not res["asked"], res  # the hook refused it
    assert not (outside / "f.txt").exists()
    r.end_turn()
    assert "failure" not in r.state


def test_a_tree_whose_gitfile_names_another_dir_pauses_before_codex_starts(cluster_home,
                                                                           fake_codex, tmp_path):
    r = Run(cluster_home, fake_codex)
    (Path(r.spec["cwd"]) / ".git").write_text(f"gitdir: {tmp_path}\n")
    with pytest.raises(holder.HolderError) as e:
        r.start()
    assert e.value.code == "codex_tree_tampered" and "codex_tree_tampered" in codex_holder.PAUSING
    assert fake_codex.calls() == []


def _real_worktree(r: Run) -> Path:
    """The clone and the task's worktree, as the cluster makes them"""
    genv = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}
    tree = Path(r.spec["cwd"])
    tree.rmdir()
    clone = Path(r.spec["cluster_home"]) / "clusters" / CID / "clone"
    clone.mkdir(parents=True)
    for argv in (["init", "-q", "-b", "main"],
                 ["-c", "user.name=t", "-c", "user.email=t@invalid", "commit", "-q",
                  "--allow-empty", "-m", "i"],
                 ["worktree", "add", "-q", "-b", str(r.spec["branch"]), str(tree)]):
        subprocess.run(["git", *argv], cwd=clone, env=genv, check=True)
    return clone


def test_a_grant_changed_after_start_fails_the_next_turn(cluster_home, fake_codex, tmp_path):
    r = Run(cluster_home, fake_codex)
    clone = _real_worktree(r)
    r.start()
    r.wait(lambda: r.state.get("conversation_id"))
    r.end_turn()
    # the git dir the profile grants is swapped for a link to its own content
    gitdir = clone / ".git" / "worktrees" / TASK
    moved = tmp_path / "moved"
    gitdir.rename(moved)
    gitdir.symlink_to(moved)
    n = len(fake_codex.calls("turn/start"))
    _deliver(r.d, "next")
    r.failed("codex_tree_tampered")
    assert "codex_tree_tampered" in codex_holder.PAUSING
    assert len(fake_codex.calls("turn/start")) == n


def _swap_for_link(clone: Path, tmp_path: Path) -> None:
    gitdir = clone / ".git" / "worktrees" / TASK
    moved = tmp_path / "moved"
    gitdir.rename(moved)
    gitdir.symlink_to(moved)


def test_a_grant_swapped_mid_turn_declines_the_next_approval_and_pauses(cluster_home,
                                                                         fake_codex, tmp_path):
    """Detection (the guard's refusal to replace a component is the prevention): a swap
    after the turn started, before an approval, declines it and fails the session"""
    r = Run(cluster_home, fake_codex)
    clone = _real_worktree(r)
    r.start()
    r.wait(lambda: r.state.get("conversation_id") and r.state.get("status") == "busy")
    ok = fake_codex.exec(r.conv, "echo a > a.txt", run=True)
    assert ok["asked"] and not ok["blocked"], ok  # the legitimate call: accepted
    _swap_for_link(clone, tmp_path)
    # the holder declines, then kills the group at once: the fake may write no result
    fake_codex.exec(r.conv, "echo b > b.txt", run=True, wait=False)
    r.failed("codex_tree_tampered")
    # the outcome, whichever check saw the swap first (the after-call check can end the
    # turn before the second approval is asked): no second command ran, the order pauses
    assert not (Path(r.spec["cwd"]) / "b.txt").exists()
    assert all(not p["allowed"] for p in r.transcript("permission")[1:])
    assert "codex_tree_tampered" in codex_holder.PAUSING


def test_a_grant_swapped_in_the_last_turn_fails_its_end(cluster_home, fake_codex, tmp_path):
    r = Run(cluster_home, fake_codex)
    clone = _real_worktree(r)
    r.start()
    r.wait(lambda: r.state.get("conversation_id") and r.state.get("status") == "busy")
    _swap_for_link(clone, tmp_path)
    fake_codex.end_turn(r.conv, {})
    r.failed("codex_tree_tampered")
    assert int(r.state.get("turns") or 0) == 1 and r.state.get("status") != "idle"


def test_a_grant_check_that_errors_is_a_tampered_tree(cluster_home, fake_codex):
    """An unreadable component (EACCES) is no grant to compare: fail closed"""
    r = Run(cluster_home, fake_codex)
    clone = _real_worktree(r)
    r.start()
    r.wait(lambda: r.state.get("conversation_id") and r.state.get("status") == "busy")
    worktrees = clone / ".git" / "worktrees"
    worktrees.chmod(0)
    try:
        fake_codex.exec(r.conv, "echo b > b.txt", run=True, wait=False)
        r.failed("codex_tree_tampered")
        assert not r.transcript("permission")[-1]["allowed"]
    finally:
        worktrees.chmod(0o755)


def test_a_legitimate_turn_checks_the_grant_with_no_subprocess(cluster_home, fake_codex,
                                                               monkeypatch):
    r = Run(cluster_home, fake_codex)
    _real_worktree(r)
    expected = codex.own_git_dir(r.spec)
    assert expected is not None

    def no(*a, **k):
        raise AssertionError("a subprocess in the grant check")

    with monkeypatch.context() as m:
        m.setattr(subprocess, "run", no)
        m.setattr(subprocess, "Popen", no)
        assert codex.own_git_dir(r.spec) == expected
    r.start()
    r.wait(lambda: r.state.get("conversation_id") and r.state.get("status") == "busy")
    assert not fake_codex.exec(r.conv, "echo a > a.txt", run=True)["blocked"]
    r.end_turn()
    assert "failure" not in r.state and r.state.get("status") == "idle"


def test_a_call_that_swaps_the_grant_fails_when_it_completes(cluster_home, fake_codex):
    """The grant is checked after every tool call completes, not only before accepts and at
    the turn's end: an accepted call that swapped a component fails the session at once"""
    r = Run(cluster_home, fake_codex)
    clone = _real_worktree(r)
    r.start()
    r.wait(lambda: r.state.get("conversation_id") and r.state.get("status") == "busy")
    # (the guard refuses a session's own swap: here it happens beside an accepted call)
    tree = Path(r.spec["cwd"])
    fake_codex.exec(r.conv, "touch started; while [ ! -f go ]; do sleep 0.05; done",
                    run=True, wait=False)
    r.wait(lambda: (tree / "started").exists())
    g = clone / ".git" / "worktrees" / TASK
    g.rename(f"{g}.moved")
    g.symlink_to(f"{g}.moved")
    (tree / "go").write_text("1")
    r.failed("codex_tree_tampered")
    assert int(r.state.get("turns") or 0) == 0  # before the turn ended


def test_the_launchs_guard_inputs_are_the_ones_both_gates_use(cluster_home, fake_codex,
                                                              tmp_path, monkeypatch):
    """Read once by the supervisor when the session is composed (`guard` in the launch): the
    holder's own environment does not replace them"""
    r = Run(cluster_home, fake_codex)
    gh = tmp_path / "gh-of-the-supervisor"
    r.spec["guard"] = {"GH_CONFIG_DIR": str(gh)}
    monkeypatch.setenv("GH_CONFIG_DIR", str(tmp_path / "another"))
    r.start()
    r.wait(lambda: r.state.get("conversation_id"))
    assert r.state["guard"] == {"GH_CONFIG_DIR": str(gh)}


# -- a failure or a stop ends the commands already running (review of #74, F1: Codex runs each
#    command in a process group of its own; a kill of the app-server's group left it running)

LATE = "printf %s $$ > tool.pid.tmp && mv tool.pid.tmp tool.pid; sleep 30; echo late > late.txt"


def _running(r: Run, fake_codex) -> int:
    fake_codex.exec(r.conv, LATE, run=True, background=True)  # its own process group
    r.wait(lambda: r.transcript("permission"))
    r.wait(lambda: r.state.get("child_groups"))
    pid_file = Path(r.spec["cwd"]) / "tool.pid"
    r.wait(pid_file.exists)
    return int(pid_file.read_text().strip())


@pytest.mark.parametrize("stubborn", [False, True])
@pytest.mark.parametrize("keep_tools", [False, True])
def test_a_failure_ends_a_command_already_running(cluster_home, fake_codex, stubborn,
                                                  keep_tools):
    """`stubborn`: the app-server ignores interrupt, EOF and SIGTERM; `keep_tools`: it ends
    none of its tools. Then only the holder's own record of the tool's group reaches it"""
    r = Run(cluster_home, fake_codex)
    r.start()
    r.wait(lambda: r.state.get("conversation_id") and r.state.get("status") == "busy")
    fake_codex.config(stubborn=stubborn, keep_tools=keep_tools)
    pid = _running(r, fake_codex)
    began = time.monotonic()
    fake_codex.act(r.conv, {"item": "webSearch"}, wait=False)
    r.failed("codex_unguarded_tool_call")
    assert time.monotonic() - began < 10
    r.wait(lambda: _pid_dead(pid))
    assert not (Path(r.spec["cwd"]) / "late.txt").exists()


def test_a_stop_ends_a_command_already_running(cluster_home, fake_codex):
    r = Run(cluster_home, fake_codex)
    r.start()
    r.wait(lambda: r.state.get("conversation_id") and r.state.get("status") == "busy")
    fake_codex.config(keep_tools=True)
    pid = _running(r, fake_codex)
    assert holder.stop_holder(r.d, 15)
    r.wait(lambda: _pid_dead(pid))
    assert not (Path(r.spec["cwd"]) / "late.txt").exists()


def test_a_killed_holders_running_command_is_ended_by_the_next_stop(cluster_home, fake_codex):
    """A holder killed by SIGKILL leaves the app-server and its tools: `reap_child` ends the
    tool groups it recorded, and is True only once none is left"""
    r = Run(cluster_home, fake_codex)
    r.start()
    r.wait(lambda: r.state.get("conversation_id") and r.state.get("status") == "busy")
    pid = _running(r, fake_codex)
    os.kill(int(r.state["pid"]), signal.SIGKILL)
    r.wait(lambda: not holder.alive(r.d))
    assert holder.stop_holder(r.d, 1)
    r.wait(lambda: _pid_dead(pid))
    assert not (Path(r.spec["cwd"]) / "late.txt").exists()


# -- a message of the wrong shape (verifier F5): one check at the single reader


@pytest.mark.parametrize("raw", [
    {"method": "item/completed", "params": ["x"]},
    {"method": "item/completed", "params": "x"},
    {"method": ["item/completed"], "params": {}},
    {"method": "item/completed", "params": {"item": ["commandExecution"]}},
    {"method": "item/started", "params": {"item": "x"}},
    {"method": "turn/completed", "params": {"turn": "done"}},
    {"method": "thread/tokenUsage/updated", "params": {"tokenUsage": [1]}},
    {"id": 7, "method": "item/commandExecution/requestApproval", "params": ["x"]},
    {"id": [7], "method": "item/commandExecution/requestApproval", "params": {}},
])
def test_a_message_of_the_wrong_shape_is_a_malformed_request(cluster_home, fake_codex, raw):
    r = Run(cluster_home, fake_codex)
    r.start()
    r.wait(lambda: r.state.get("conversation_id") and r.state.get("status") == "busy")
    fake_codex.act(r.conv, {"raw": raw}, wait=False)
    r.failed("codex_malformed_request")
    assert "codex_malformed_request" in codex_holder.PAUSING


# -- the reader itself (verifier pass 2, F5): bytes it cannot read end the session, named


@pytest.mark.parametrize("raw", [
    b'{"method":"item/started","params":{"item":{"id":"\xff\xfe"}}}',
    b'{"method":"item/started","params":{"item":{"id":"\xc0\xaf"}}}',  # overlong
    b'{"method":"item/started","params":{"item":{"x":' + b"[" * 200000 + b"]" * 200000
    + b"}}}",
    b"{not json",
    b'{"method":"item/started"\x00,"params":{}}',  # a NUL in the line (verifier's F5)
    b"\x00",
    b'{"method":"\xc0\xaf"}',
    b"[1,2,3]",
    b'"hi"',
    b'{"method":"x","params":{"n":NaN}}',
    b'{"id":' + b"9" * 5000 + b',"method":"x","params":{}}',
    b'{"method":"item/started","params":{"item":{"id":"' + b"A" * (17 << 20) + b'"}}}',
])
def test_a_line_the_reader_cannot_read_is_a_named_failure(cluster_home, fake_codex, raw):
    r = Run(cluster_home, fake_codex)
    r.start()
    r.wait(lambda: r.state.get("conversation_id") and r.state.get("status") == "busy")
    fake_codex.act(r.conv, {"raw_bytes": raw.hex()}, wait=False)
    r.failed("codex_malformed_request")


# -- verifier pass 2, F1: a tool that left every group (fork, setsid, fork), and a failure
#    that kills before it asks

def _daemon_cmd(how: str) -> str:
    """A double-forked daemon that publishes its pid and would write late.txt after 30 s;
    `scrub`: it removes the session's mark from its environment first (found by its working
    directory)"""
    body = ("import os, time\n"
            "open('daemon.pid.tmp', 'w').write(str(os.getpid()))\n"
            "os.replace('daemon.pid.tmp', 'daemon.pid')\n"
            "time.sleep(30)\n"
            "open('late.txt', 'w').write('x')\n")
    code = ("import os, sys, time\n"
            "if os.fork(): os._exit(0)\n"
            "os.setsid()\n"
            "if os.fork(): os._exit(0)\n"
            "n = os.open(os.devnull, os.O_RDWR)\n"
            "[os.dup2(n, f) for f in (0, 1, 2)]\n"  # a daemon's: the shell's pipe let go
            + ("os.environ.pop('CLUSTER_SESSION_MARK', None)\n"
               f"os.execv(sys.executable, [sys.executable, '-c', {body!r}])\n"
               if how == "scrub" else body))
    return f"{sys.executable} -c {shlex.quote(code)}"


@pytest.mark.parametrize("how", ["plain", "scrub"])
@pytest.mark.parametrize("end", ["failure", "stop", "killed"])
def test_a_daemon_a_tool_left_is_ended(cluster_home, fake_codex, how, end):
    r = Run(cluster_home, fake_codex)
    r.start()
    r.wait(lambda: r.state.get("conversation_id") and r.state.get("status") == "busy")
    fake_codex.exec(r.conv, _daemon_cmd(how), run=True)
    r.wait(lambda: r.transcript("permission"))
    pid_file = Path(r.spec["cwd"]) / "daemon.pid"
    r.wait(pid_file.exists)  # the daemon is on its own (and post-execv for scrub)
    pid = int(pid_file.read_text().strip())
    if end == "failure":
        fake_codex.act(r.conv, {"item": "webSearch"}, wait=False)
        r.failed("codex_unguarded_tool_call")
    elif end == "stop":
        assert holder.stop_holder(r.d, 15)
    else:
        os.kill(int(r.state["pid"]), signal.SIGKILL)
        r.wait(lambda: not holder.alive(r.d))
        assert holder.stop_holder(r.d, 1)
    r.wait(lambda: _pid_dead(pid))
    assert not (Path(r.spec["cwd"]) / "late.txt").exists()


def test_a_failure_kills_the_tools_before_it_asks_anything(cluster_home, fake_codex):
    """A tool that does its work when asked to end (SIGTERM): on a failure it gets SIGKILL
    first, never a grace (the polite end is a stop's only)"""
    r = Run(cluster_home, fake_codex)
    r.start()
    r.wait(lambda: r.state.get("conversation_id") and r.state.get("status") == "busy")
    fake_codex.config(keep_tools=True)
    fake_codex.exec(
        r.conv,
        "trap 'echo late > late.txt; exit 0' TERM; "
        "printf %s $$ > tool.pid.tmp && mv tool.pid.tmp tool.pid; sleep 30 & wait",
        run=True, background=True,
    )
    r.wait(lambda: r.transcript("permission"))
    r.wait(lambda: r.state.get("child_groups"))
    pid_file = Path(r.spec["cwd"]) / "tool.pid"
    r.wait(pid_file.exists)
    pid = int(pid_file.read_text().strip())
    fake_codex.act(r.conv, {"item": "webSearch"}, wait=False)
    r.failed("codex_unguarded_tool_call")
    r.wait(lambda: _pid_dead(pid))
    assert not (Path(r.spec["cwd"]) / "late.txt").exists()


def test_the_tool_shell_carries_the_sessions_mark(cluster_home, fake_codex):
    r = Run(cluster_home, fake_codex)
    r.start()
    r.wait(lambda: r.state.get("conversation_id") and r.state.get("status") == "busy")
    fake_codex.exec(r.conv, 'printf %s "$CLUSTER_SESSION_MARK" > mark.txt', run=True)
    r.wait(lambda: (Path(r.spec["cwd"]) / "mark.txt").exists())
    mark = (Path(r.spec["cwd"]) / "mark.txt").read_text()
    assert len(mark) == 32 and mark == r.state["tool_mark"]
    assert r.state["tool_roots"][0] == os.path.realpath(r.spec["cwd"])


# -- verifier pass 3: an honest record after a failure; a line never ended; symref own ref


def test_a_failure_always_records_that_tools_may_remain(cluster_home, fake_codex):
    """A daemon that removed the mark and left the session's directories is not seen: after
    a failure the holder never claims none remains"""
    r = Run(cluster_home, fake_codex)
    r.start()
    r.wait(lambda: r.state.get("conversation_id") and r.state.get("status") == "busy")
    fake_codex.act(r.conv, {"item": "webSearch"}, wait=False)
    r.failed("codex_unguarded_tool_call")
    assert r.state["tools_unverified"] == "codex_tools_unverified"


def test_end_tools_records_unverified_even_when_rpc_send_raises_failure(cluster_home):
    """If `Rpc.request` raises `Failure('codex_exited', ...)` during `end_tools` (e.g. broken
    pipe on a dying app-server), `end_tools` still kills, sweeps, and saves
    `tools_unverified`"""
    s = spec(cluster_home)
    Path(s["cwd"]).mkdir(parents=True, exist_ok=True)
    d = Path(s["dir"])
    d.mkdir(parents=True, exist_ok=True)
    holder.write_json(d / "launch.json", s)
    holder.write_json(d / "state.json", {})
    h = codex_holder.Holder(d)
    h.tid = "th-1"
    h.turn = {"id": "turn-1", "items": {}, "usage": {}, "text": [], "failure": None}
    killed = False

    class _DeadProc:
        pid = -1
        stdin = None

        def wait(self, _timeout: float) -> int:
            return 0

    class _DeadRpc:
        p = _DeadProc()

        def running(self) -> bool:
            return True

        def request(self, _method: str, _params: dict[str, Any]) -> int:
            raise codex_holder.Failure("codex_exited", "codex is gone (BrokenPipeError)")

        def kill(self) -> None:
            nonlocal killed
            killed = True

    h.rpc = _DeadRpc()  # type: ignore[assignment]
    h.end_tools()
    assert killed
    assert h.state["tools_unverified"] == "codex_tools_unverified"


def test_a_line_never_ended_during_a_turn_fails_the_session(cluster_home, fake_codex):
    r = Run(cluster_home, fake_codex)
    r.start()
    r.wait(lambda: r.state.get("conversation_id") and r.state.get("status") == "busy")
    began = time.monotonic()
    fake_codex.act(r.conv, {"raw_bytes": b'{"method":"item/started"'.hex(), "unended": True},
                   wait=False)
    r.failed("codex_malformed_request")
    assert "not ended within" in r.state["failure"]["detail"]
    assert time.monotonic() - began < holder.GATE_DEADLINE_S + 12


@pytest.mark.parametrize("when", ["turn_end", "failure"])
def test_an_own_ref_made_a_symref_mid_turn_is_tampering(cluster_home, fake_codex, when):
    """The own ref written as `ref: <another task's branch>`: the supervisor's own git in the
    tree (a reopen's `checkout -B`) would write through it. Found at the turn's end; and at a
    failure for another reason it is recorded too (`tree_tampered`), before the supervisor acts
    (verifier pass 3)"""
    r = Run(cluster_home, fake_codex)
    clone = _real_worktree(r)
    r.start()
    r.wait(lambda: r.state.get("conversation_id") and r.state.get("status") == "busy")
    ref = clone / ".git" / "refs" / "heads" / Path(str(r.spec["branch"]))
    ref.write_text(f"ref: refs/heads/work/{CID}/t-0000beef\n")
    if when == "turn_end":
        fake_codex.end_turn(r.conv, {})
        r.failed("codex_tree_tampered")
    else:
        fake_codex.act(r.conv, {"item": "webSearch"}, wait=False)
        r.failed("codex_unguarded_tool_call")
        assert "not an object id" in r.state["tree_tampered"]


# -- review regressions: setup abort, ended/stop open-turn & grant checks, child_groups reset


class _StubProc:
    pid = -1
    stdin = None

    def poll(self) -> int | None:
        return None

    def wait(self, _timeout: float) -> int:
        return 0


class _StubRpc:
    """In-process stand-in for `Rpc` to drive `call()`, `ended()`, and `stop()` deterministically"""

    def __init__(self, messages: list[Any], *, fail_requests: bool = False,
                 fail_send: bool = False) -> None:
        self.p = _StubProc()
        self.inbox: queue.Queue[Any] = queue.Queue()
        for m in messages:
            self.inbox.put(m)
        self.partial_since: float | None = None
        self.next_id = 0
        self.sent: list[dict[str, Any]] = []
        self.killed = False
        self.closed = False
        self.fail_requests = fail_requests
        self.fail_send = fail_send

    def running(self) -> bool:
        return not (self.killed or self.closed)

    def send(self, obj: dict[str, Any]) -> None:
        if self.fail_send:
            raise codex_holder.Failure("codex_exited", "codex is gone (BrokenPipeError)")
        self.sent.append(obj)

    def request(self, method: str, params: dict[str, Any]) -> int:
        if self.fail_requests:
            raise codex_holder.Failure("codex_exited", "codex is gone (BrokenPipeError)")
        self.next_id += 1
        self.sent.append({"id": self.next_id, "method": method, "params": params})
        return self.next_id

    def close(self) -> None:
        self.closed = True

    def kill(self) -> None:
        self.killed = True


def _bare_holder(cluster_home: Path) -> tuple[codex_holder.Holder, Path]:
    s = spec(cluster_home)
    Path(s["cwd"]).mkdir(parents=True, exist_ok=True)
    d = Path(s["dir"])
    d.mkdir(parents=True, exist_ok=True)
    holder.write_json(d / "launch.json", s)
    holder.write_json(d / "state.json", {})
    return codex_holder.Holder(d), d


def test_call_aborts_immediately_on_reader_failure_or_stop_during_setup(cluster_home):
    """Finding 1a: a ReaderFailure (no trailing None) or SIGTERM / stop file during setup
    aborts `call()` right away instead of spinning for SETUP_TIMEOUT_S (90s)"""
    # ReaderFailure during initialize
    h, _d = _bare_holder(cluster_home)
    h.rpc = _StubRpc([codex_holder.ReaderFailure("codex_malformed_request", "bad utf-8")])  # type: ignore[assignment]
    began = time.monotonic()
    with pytest.raises(codex_holder._Abort):
        h.call("initialize", {})
    assert time.monotonic() - began < 2.0
    assert h.state["failure"]["code"] == "codex_malformed_request"
    assert "later_failures" not in h.state
    assert "ready_at" not in h.state and "conversation_id" not in h.state

    # SIGTERM (`h.stopping = True`) during setup
    h2, _d2 = _bare_holder(cluster_home)
    h2.rpc = _StubRpc([])  # type: ignore[assignment]
    h2.stopping = True
    began = time.monotonic()
    with pytest.raises(codex_holder.Failure) as e:
        h2.call("initialize", {})
    assert e.value.code == "start_failed"
    assert time.monotonic() - began < 2.0

    # `stop` file during setup
    h3, d3 = _bare_holder(cluster_home)
    h3.rpc = _StubRpc([])  # type: ignore[assignment]
    (d3 / "stop").write_text("")
    began = time.monotonic()
    with pytest.raises(codex_holder.Failure) as e3:
        h3.call("initialize", {})
    assert e3.value.code == "start_failed"
    assert time.monotonic() - began < 2.0


def test_call_never_returns_buffered_reply_after_malformed_message_in_setup(cluster_home):
    """Finding 1b: if Codex emits a malformed message followed by the setup reply in the same
    read, `call()` aborts on the failure and never returns the reply to `setup()`"""
    h, _d = _bare_holder(cluster_home)
    h.rpc = _StubRpc([  # type: ignore[assignment]
        {"method": "item/started", "params": ["bad-shape"]},
        {"id": 1, "result": {"thread": {"id": "th-1", "path": "/tmp/r"},
                             "approvalPolicy": "untrusted",
                             "activePermissionProfile": {"id": "cluster"}}},
    ])
    with pytest.raises(codex_holder._Abort):
        h.call("thread/start", {})
    assert h.state["failure"]["code"] == "codex_malformed_request"
    assert "conversation_id" not in h.state
    assert "ready_at" not in h.state
    assert h.state.get("status") != "idle"


@pytest.mark.parametrize("tamper", ["symref", "symlink"])
def test_ended_catches_grant_tampering_when_codex_exits_mid_turn(cluster_home, tmp_path,
                                                                 tamper):
    """Finding 2a: if an accepted tool tampers with the granted git dir or writes a symref
    into the own branch ref and Codex exits before item/completed or turn/completed, `ended()`
    still pauses with `codex_tree_tampered` and records `tree_tampered`"""
    r = Run(cluster_home, None)
    clone = _real_worktree(r)
    d = r.d
    d.mkdir(parents=True, exist_ok=True)
    holder.write_json(d / "launch.json", r.spec)
    holder.write_json(d / "state.json", {})
    h = codex_holder.Holder(d)
    h.grant = codex.own_git_dir(r.spec)
    h.started = True
    h.tid = "th-1"
    h.rpc = _StubRpc([])  # type: ignore[assignment]
    h.turn = {"id": "turn-1", "items": {}, "usage": {}, "text": [], "failure": None}

    if tamper == "symref":
        ref = clone / ".git" / "refs" / "heads" / Path(str(r.spec["branch"]))
        ref.write_text(f"ref: refs/heads/work/{CID}/t-0000beef\n")
    else:
        _swap_for_link(clone, tmp_path)

    h.ended("codex_exited", "codex exited (1)")
    assert h.state["failure"]["code"] == "codex_tree_tampered"
    assert h.state.get("tree_tampered")
    assert h.state["tools_unverified"] == "codex_tools_unverified"


@pytest.mark.parametrize("case", ["unguarded_id_none", "unguarded_exited_on_interrupt",
                                  "symref_on_stop"])
def test_stop_checks_open_turn_and_grant_when_turn_never_completes(cluster_home, monkeypatch,
                                                                   case):
    """Finding 2b: when `stop()` runs on stop file / SIGTERM and an open turn never emits
    `turn/completed` (turn id still None, codex exited during interrupt, or interrupt timed
    out), `stop()` still checks `self.turn` items and `grant_changed()`"""
    monkeypatch.setattr(codex_holder, "INTERRUPT_WAIT_S", 0.15)
    r = Run(cluster_home, None)
    clone = _real_worktree(r)
    d = r.d
    d.mkdir(parents=True, exist_ok=True)
    holder.write_json(d / "launch.json", r.spec)
    holder.write_json(d / "state.json", {})
    h = codex_holder.Holder(d)
    h.grant = codex.own_git_dir(r.spec)
    h.started = True
    h.tid = "th-1"

    if case == "unguarded_id_none":
        h.rpc = _StubRpc([])  # type: ignore[assignment]
        h.turn = {"id": None, "items": {
            "call_1": {"type": "commandExecution", "status": "inProgress"},
        }, "usage": {}, "text": [], "failure": None}
        h.stop()
        assert h.state["failure"]["code"] == "codex_unguarded_tool_call"
    elif case == "unguarded_exited_on_interrupt":
        h.rpc = _StubRpc([], fail_requests=True)  # type: ignore[assignment]
        h.turn = {"id": "turn-1", "items": {
            "call_2": {"type": "commandExecution", "status": "inProgress"},
        }, "usage": {}, "text": [], "failure": None}
        h.stop()
        assert h.state["failure"]["code"] == "codex_unguarded_tool_call"
    else:
        h.rpc = _StubRpc([], fail_requests=True)  # type: ignore[assignment]
        h.turn = {"id": "turn-1", "items": {}, "usage": {}, "text": [], "failure": None}
        ref = clone / ".git" / "refs" / "heads" / Path(str(r.spec["branch"]))
        ref.write_text(f"ref: refs/heads/work/{CID}/t-0000beef\n")
        h.stop()
        assert h.state["failure"]["code"] == "codex_tree_tampered"
        assert "not an object id" in h.state["tree_tampered"]


def test_resumed_holder_clears_prior_child_groups_in_state(cluster_home, fake_codex):
    """Finding 3: after `setup()` reaps a prior holder, `child_groups` in `state.json` is
    reset to `[]` so dead PGIDs (including `[pgid, None]`) are never retained into a later
    `reap_child`"""
    r = Run(cluster_home, fake_codex)
    r.start()
    r.wait(lambda: r.state.get("conversation_id") and r.state.get("status") == "busy")
    pid = _running(r, fake_codex)
    assert r.state.get("child_groups")
    os.kill(int(r.state["pid"]), signal.SIGKILL)
    r.wait(lambda: not holder.alive(r.d))
    # Also simulate a prior entry whose leader had already exited (`[pgid, None]`)
    st = r.state
    st["child_groups"] = [*st["child_groups"], [999999, None]]
    holder.write_json(r.d / "state.json", st)

    _deliver(r.d, "resumed without spawning tools")
    r.wait(lambda: _pid_dead(pid))
    assert r.state["child_groups"] == []
    r.end_turn()
    assert r.state["child_groups"] == []


# -- review round 2 regressions: declined/empty id, id & hooks.log scoping, response shapes,
#    inbox draining on exit/stop, multi-file & move PostToolUse


def test_declined_second_request_on_accepted_item_never_masks_missing_hook(cluster_home):
    """Round 2 #1: declining a second approval request (e.g. escalation with approvalId) for
    an already-accepted item never exempts it from the hook-allow check"""
    h, d = _bare_holder(cluster_home)
    h.rpc = _StubRpc([])  # type: ignore[assignment]
    h.tid = "th-1"
    h.rollout = str(d / "rollout.jsonl")
    Path(h.rollout).write_text(json.dumps({
        "type": "response_item",
        "payload": {"type": "function_call", "name": "exec_command", "call_id": "c1",
                    "arguments": json.dumps({"cmd": "echo hi"})},
    }) + "\n")
    h.turn_no = 1
    h.hooks_mark[1] = 0
    h.turn = {"id": "turn-1", "no": 1, "items": {
        "c1": {"type": "commandExecution", "turn": 1, "command": "/bin/zsh -c 'echo hi'"},
    }, "usage": {}, "text": [], "failure": None}
    req = {"id": "r1", "method": "item/commandExecution/requestApproval", "params": {
        "threadId": "th-1", "turnId": "turn-1", "itemId": "c1",
        "command": "/bin/zsh -c 'echo hi'", "cwd": h.spec["cwd"],
    }}
    h.on_request(req)
    # Second request (escalation) is declined, while hooks.log has NO allow for c1
    h.on_request({"id": "r2", "method": req["method"],
                  "params": {**req["params"], "approvalId": "sub-1"}})
    h.on_note("item/completed", {"threadId": "th-1", "item": {
        "id": "c1", "type": "commandExecution", "status": "declined",
    }})
    assert h.state["failure"]["code"] == "codex_hook_missing"


def test_empty_item_id_declined_request_never_exempts_empty_item_completion(cluster_home):
    """Round 2 #1: a declined approval request with missing/empty itemId never adds '' to
    `self.declined`, and an item with missing/empty id always fails unguarded"""
    h, _d = _bare_holder(cluster_home)
    h.rpc = _StubRpc([])  # type: ignore[assignment]
    h.tid = "th-1"
    h.turn_no = 1
    h.turn = {"id": "turn-1", "no": 1, "items": {}, "usage": {}, "text": [], "failure": None}
    h.on_request({"id": "r1", "method": "item/commandExecution/requestApproval", "params": {
        "threadId": "th-1", "turnId": "turn-1", "command": "/bin/zsh -c 'ls'",
        "cwd": h.spec["cwd"],
    }})
    assert not any(iid == "" for _, iid, _ in h.declined)
    h.on_note("item/completed", {"threadId": "th-1", "item": {
        "id": "", "type": "commandExecution", "status": "declined",
    }})
    assert h.state["failure"]["code"] == "codex_unguarded_tool_call"


@pytest.mark.parametrize("same_turn", [True, False])
def test_reused_item_id_within_or_across_turns_fails_unguarded(cluster_home, same_turn):
    """Round 2 #2: an item id allowed and completed once cannot be reused unasked later in the
    same turn or in a later turn"""
    h, d = _bare_holder(cluster_home)
    h.rpc = _StubRpc([])  # type: ignore[assignment]
    h.tid = "th-1"
    h.turn_no = 1
    h.hooks_mark[1] = 0
    (d / "hooks.log").write_text("call_1\tBash\tallow\n")
    h.allowed.add((1, "call_1", "commandExecution"))
    h.turn = {"id": "t1", "no": 1, "items": {}, "usage": {}, "text": [], "failure": None}
    h.on_note("item/started", {"threadId": "th-1", "item": {
        "id": "call_1", "type": "commandExecution", "command": "/bin/zsh -c 'true'",
    }})
    h.on_note("item/completed", {"threadId": "th-1", "item": {
        "id": "call_1", "type": "commandExecution", "status": "completed",
    }})
    assert "failure" not in h.state

    if not same_turn:
        h.on_note("turn/completed", {"threadId": "th-1",
                                     "turn": {"id": "t1", "status": "completed"}})
        h.turn_no = 2
        h.hooks_mark[2] = len(h._hook_entries())
        h.turn = {"id": "t2", "no": 2, "items": {}, "usage": {}, "text": [], "failure": None}

    h.on_note("item/completed", {"threadId": "th-1", "item": {
        "id": "call_1", "type": "commandExecution", "status": "completed",
    }})
    assert h.state["failure"]["code"] == "codex_unguarded_tool_call"


def test_resumed_holder_ignores_prior_hooks_log_and_scopes_by_tool_kind(cluster_home):
    """Round 2 #2: a new holder ignores stale `hooks.log` allows written by a prior holder,
    and a `Bash` hook allow never satisfies a `fileChange` item with the same id"""
    s = spec(cluster_home)
    Path(s["cwd"]).mkdir(parents=True, exist_ok=True)
    d = Path(s["dir"])
    d.mkdir(parents=True, exist_ok=True)
    holder.write_json(d / "launch.json", s)
    holder.write_json(d / "state.json", {})
    # Stale allow from a prior holder process
    (d / "hooks.log").write_text("call_1\tBash\tallow\n")

    h = codex_holder.Holder(d)
    h.rpc = _StubRpc([])  # type: ignore[assignment]
    h.tid = "th-1"
    h.turn_no = 1
    h.hooks_mark[1] = h.hooks_start
    h.allowed.add((1, "call_1", "commandExecution"))
    h.turn = {"id": "t1", "no": 1, "items": {}, "usage": {}, "text": [], "failure": None}
    h.on_note("item/completed", {"threadId": "th-1", "item": {
        "id": "call_1", "type": "commandExecution", "status": "completed",
    }})
    assert h.state["failure"]["code"] == "codex_hook_missing"

    # Wrong tool kind: Bash allow in current turn never satisfies a fileChange item
    h2 = codex_holder.Holder(d)
    h2.rpc = _StubRpc([])  # type: ignore[assignment]
    h2.tid = "th-1"
    h2.turn_no = 1
    h2.hooks_mark[1] = h2.hooks_start
    with open(d / "hooks.log", "a") as f:
        f.write("call_2\tBash\tallow\n")
    h2.allowed.add((1, "call_2", "fileChange"))
    h2.turn = {"id": "t1", "no": 1, "items": {}, "usage": {}, "text": [], "failure": None}
    h2.on_note("item/completed", {"threadId": "th-1", "item": {
        "id": "call_2", "type": "fileChange", "status": "completed",
    }})
    assert h2.state["failure"]["code"] == "codex_hook_missing"


@pytest.mark.parametrize("bad_msg", [
    {"id": [7], "result": {}},
    {"id": True, "result": {}},
    {"id": False, "result": {}},
    {"id": None, "result": {}},
    {"result": {}},
    {"id": 1, "result": "bad"},
    {"id": 1, "result": [1]},
    {"method": "thread/tokenUsage/updated", "params": {"tokenUsage": {"last": "bad"}}},
])
def test_bad_response_shapes_and_token_usage_last_fail_malformed(cluster_home, bad_msg):
    """Round 2 #3: unhashable/bool response ids, non-dict results, and non-dict
    `tokenUsage.last` fail closed with pausing `codex_malformed_request` instead of raising
    TypeError/AttributeError or matching request id 1 with True"""
    assert codex_holder.malformed(bad_msg) is not None
    h, _d = _bare_holder(cluster_home)
    h.rpc = _StubRpc([bad_msg])  # type: ignore[assignment]
    h.calls.add(1)
    h.turn = {"id": "t1", "no": 1, "items": {}, "usage": {}, "text": [], "failure": None}
    h.step(0.0)
    assert h.state["failure"]["code"] == "codex_malformed_request"
    assert 1 not in h.waiting


@pytest.mark.parametrize("res", [
    {},
    {"turn": "not-a-dict"},
    {"turn": {}},
    {"turn": {"id": ""}},
    {"turn": {"id": 123}},
])
def test_turn_start_response_missing_or_bad_turn_id_fails_malformed(cluster_home, res):
    """Round 2 #3: a `turn/start` response with missing/non-string/empty `turn.id` fails
    immediately with `codex_malformed_request` rather than leaving `turn['id']` falsy"""
    h, _d = _bare_holder(cluster_home)
    h.rpc = _StubRpc([{"id": 5, "result": res}])  # type: ignore[assignment]
    h.starting = 5
    h.turn = {"id": None, "no": 1, "items": {}, "usage": {}, "text": [], "failure": None}
    h.step(0.0)
    assert h.state["failure"]["code"] == "codex_malformed_request"


def test_trust_hook_rejects_non_list_or_non_dict_data_as_malformed(cluster_home):
    """Round 2 #3: malformed `hooks/list` payloads fail with pausing `codex_malformed_request`
    instead of AttributeError/TypeError"""
    for payload in ({"data": "bad"}, {"data": ["bad"]}, {"data": [{"hooks": "bad"}]},
                    {"data": [{"hooks": [1]}]}):
        h, d = _bare_holder(cluster_home)
        h.rpc = _StubRpc([{"id": 1, "result": payload}])  # type: ignore[assignment]
        with pytest.raises(codex_holder.Failure) as e:
            h.trust_hook(d / "home")
        assert e.value.code == "codex_malformed_request"


@pytest.mark.parametrize("unread,expected", [
    ({"method": "item/completed", "params": {"threadId": "th-1", "item": {
        "id": "call_w", "type": "webSearch", "status": "completed"}}},
     "codex_unguarded_tool_call"),
    (codex_holder.ReaderFailure("codex_malformed_request", "truncated line"),
     "codex_malformed_request"),
])
def test_ended_drains_unread_rpc_messages_before_recording_codex_exited(cluster_home, unread,
                                                                        expected):
    """Round 2 #4: if `prompt()` hits BrokenPipeError (`codex_exited`) while an unguarded
    item or `ReaderFailure` is unread on `rpc.inbox`, `ended()` drains `rpc.inbox` first so
    the pausing failure wins over `codex_exited`"""
    h, _d = _bare_holder(cluster_home)
    rpc = _StubRpc([unread, None])
    rpc.closed = True  # simulate exited child
    h.rpc = rpc  # type: ignore[assignment]
    h.tid = "th-1"
    h.ended("codex_exited", "codex is gone (BrokenPipeError)")
    assert h.state["failure"]["code"] == expected


def test_stop_drains_queued_messages_after_rpc_exited(cluster_home):
    """Round 2 #4: `stop()` drains `rpc.inbox` even when `rpc.running()` is already False
    (both for an open turn's queued usage+completion and for a late/unguarded item when idle)"""
    # (a) Open turn with queued usage + turn/completed after rpc exited
    h, _d = _bare_holder(cluster_home)
    rpc = _StubRpc([
        {"method": "thread/tokenUsage/updated", "params": {
            "threadId": "th-1",
            "tokenUsage": {"last": {"inputTokens": 40, "cachedInputTokens": 10,
                                    "outputTokens": 7}},
        }},
        {"method": "turn/completed", "params": {
            "threadId": "th-1", "turn": {"id": "t1", "status": "completed"},
        }},
        None,
    ])
    rpc.closed = True
    h.rpc = rpc  # type: ignore[assignment]
    h.tid = "th-1"
    h.model = "gpt-test"
    h.turn = {"id": "t1", "no": 1, "items": {}, "usage": {}, "text": ["done"], "failure": None}
    h.stop()
    assert "failure" not in h.state
    rows = [json.loads(x) for x in Path(h.spec["transcript"]).read_text().splitlines()]
    assist = [r for r in rows if r["type"] == "assistant"]
    assert assist and assist[-1]["message"]["usage"]["output_tokens"] == 7

    # (b) Idle holder with queued ReaderFailure after rpc exited
    h2, _d2 = _bare_holder(cluster_home)
    rpc2 = _StubRpc([codex_holder.ReaderFailure("codex_malformed_request", "half line")])
    rpc2.closed = True
    h2.rpc = rpc2  # type: ignore[assignment]
    h2.tid = "th-1"
    h2.stop()
    assert h2.state["failure"]["code"] == "codex_malformed_request"


def test_post_tool_reports_all_patch_paths_moves_seen_fallback_and_bad_shapes(cluster_home,
                                                                              monkeypatch):
    """Round 2 #5: `post_tool` passes every change path and `kind.move_path` to `PostToolUse`,
    falls back to `seen['changes']` when `item/completed` omits `changes`, and ignores
    malformed `changes` without raising AttributeError"""
    h, _d = _bare_holder(cluster_home)
    h.tid = "th-1"
    recorded: list[tuple[str, dict[str, Any]]] = []

    def fake_hook(_sid: str | None, event: str, extra: dict[str, Any]) -> str:
        assert event == "PostToolUse"
        recorded.append((extra["tool_name"], extra["tool_input"]))
        return ""

    monkeypatch.setattr(h, "hook", fake_hook)

    # Multi-file patch with a move_path
    changes = [
        {"path": "/wt/a.txt", "kind": {"type": "add"}},
        {"path": "/wt/b.txt", "kind": {"type": "update", "move_path": "/wt/c.txt"}},
        {"path": "/wt/d.txt", "kind": {"type": "delete"}},
    ]
    h.post_tool({"id": "p1", "type": "fileChange", "changes": changes})
    assert recorded == [
        ("Write", {"file_path": "/wt/a.txt"}),
        ("Write", {"file_path": "/wt/b.txt"}),
        ("Write", {"file_path": "/wt/c.txt"}),
        ("Write", {"file_path": "/wt/d.txt"}),
    ]

    # item/completed omits changes -> falls back to seen['changes']
    recorded.clear()
    h.post_tool({"id": "p2", "type": "fileChange"}, seen={"changes": changes[:2]})
    assert recorded == [
        ("Write", {"file_path": "/wt/a.txt"}),
        ("Write", {"file_path": "/wt/b.txt"}),
        ("Write", {"file_path": "/wt/c.txt"}),
    ]

    # Malformed changes shapes never raise AttributeError
    for bad in ([1], "x", [{"path": 123, "kind": "bad"}]):
        recorded.clear()
        h.post_tool({"id": "p3", "type": "fileChange", "changes": bad})
        assert recorded == [("Write", {"file_path": ""})]


# -- review round 3 regressions: outside-turn & late item lifecycle, dead-pipe send/request,
#    unhashable item.type, and start_time=None child reap


def test_tool_item_started_outside_active_turn_fails_immediately(cluster_home):
    """Round 3 #1a: a TOOL_ITEMS `item/started` outside any active turn (during setup or
    idle between turns) fails immediately as `codex_unguarded_tool_call`"""
    h, _d = _bare_holder(cluster_home)
    h.rpc = _StubRpc([])  # type: ignore[assignment]
    h.tid = "th-1"
    assert h.turn == {}
    h.on_note("item/started", {"threadId": "th-1", "item": {
        "id": "call_idle", "type": "commandExecution", "command": "/bin/zsh -c 'ls'",
    }})
    assert h.state["failure"]["code"] == "codex_unguarded_tool_call"


@pytest.mark.parametrize("new_turn_started", [False, True])
def test_late_item_completed_after_interrupted_turn_uses_original_turn(cluster_home,
                                                                       new_turn_started):
    """Round 3 #1b: an allowed item started in Turn 1 whose `item/completed` arrives after
    Turn 1 ended (interrupted) — whether idle or after Turn 2 started — is checked under
    Turn 1 without false failure, while any subsequent reuse of its id still fails"""
    h, d = _bare_holder(cluster_home)
    h.rpc = _StubRpc([])  # type: ignore[assignment]
    h.tid = "th-1"
    h.turn_no = 1
    h.hooks_mark[1] = 0
    (d / "hooks.log").write_text("call_1\tBash\tallow\n")
    h.allowed.add((1, "call_1", "commandExecution"))
    h.turn = {"id": "t1", "no": 1, "items": {}, "usage": {}, "text": [], "failure": None}
    h.on_note("item/started", {"threadId": "th-1", "item": {
        "id": "call_1", "type": "commandExecution", "command": "/bin/zsh -c 'sleep 30'",
    }})
    # Turn 1 ends (interrupted) before call_1 completes
    h.on_note("turn/completed", {"threadId": "th-1",
                                 "turn": {"id": "t1", "status": "interrupted"}})
    assert "failure" not in h.state

    if new_turn_started:
        h.turn_no = 2
        h.hooks_mark[2] = len(h._hook_entries())
        h.turn = {"id": "t2", "no": 2, "items": {}, "usage": {}, "text": [], "failure": None}

    # Late completion of call_1 succeeds under Turn 1's approval & hook mark
    h.on_note("item/completed", {"threadId": "th-1", "item": {
        "id": "call_1", "type": "commandExecution", "status": "failed", "exitCode": -9,
    }})
    assert "failure" not in h.state

    # A second completion reusing call_1 still fails
    h.on_note("item/completed", {"threadId": "th-1", "item": {
        "id": "call_1", "type": "commandExecution", "status": "completed",
    }})
    assert h.state["failure"]["code"] == "codex_unguarded_tool_call"


def test_drain_rpc_continues_past_dead_pipe_request_to_catch_queued_violation(cluster_home):
    """Round 3 #2a: if a queued request precedes a queued violation on `rpc.inbox` after
    stdin closed, `drain_rpc` continues past the dead-pipe `Failure` and catches the violation"""
    h, _d = _bare_holder(cluster_home)
    rpc = _StubRpc([
        {"id": "req_1", "method": "item/tool/requestUserInput",
         "params": {"threadId": "th-1", "itemId": "req_1"}},
        {"method": "item/completed", "params": {"threadId": "th-1", "item": {
            "id": "call_w", "type": "webSearch", "status": "completed"}}},
        None,
    ], fail_send=True)
    rpc.closed = True
    h.rpc = rpc  # type: ignore[assignment]
    h.tid = "th-1"
    h.drain_rpc()
    assert h.state["failure"]["code"] == "codex_unguarded_tool_call"


def test_on_request_fails_foreign_thread_and_tampered_even_on_dead_pipe(cluster_home, tmp_path):
    """Round 3 #2b: foreign-thread requests and tampered-grant approvals record their refusal
    and fail with the pausing code even if `rpc.send` raises `Failure('codex_exited')`"""
    # Foreign thread on dead pipe
    h, _d = _bare_holder(cluster_home)
    h.rpc = _StubRpc([], fail_send=True)  # type: ignore[assignment]
    h.tid = "th-1"
    h.on_request({"id": "r1", "method": "item/commandExecution/requestApproval",
                  "params": {"threadId": "other", "itemId": "c1"}})
    assert h.state["failure"]["code"] == "codex_unguarded_tool_call"
    rows = [json.loads(x) for x in Path(h.spec["transcript"]).read_text().splitlines()]
    assert any(r["type"] == "permission" and r["reason"] == "thread other" for r in rows)

    # Tampered grant on dead pipe
    r = Run(cluster_home, None)
    clone = _real_worktree(r)
    r.d.mkdir(parents=True, exist_ok=True)
    holder.write_json(r.d / "launch.json", r.spec)
    holder.write_json(r.d / "state.json", {})
    h2 = codex_holder.Holder(r.d)
    h2.grant = codex.own_git_dir(r.spec)
    h2.rpc = _StubRpc([], fail_send=True)  # type: ignore[assignment]
    h2.tid = "th-1"
    h2.rollout = str(r.d / "rollout.jsonl")
    Path(h2.rollout).write_text(json.dumps({
        "type": "response_item",
        "payload": {"type": "function_call", "name": "exec_command", "call_id": "c1",
                    "arguments": json.dumps({"cmd": "echo hi"})},
    }) + "\n")
    h2.turn = {"id": "t1", "no": 1, "items": {
        "c1": {"type": "commandExecution", "turn": 1, "command": "/bin/zsh -c 'echo hi'"},
    }, "usage": {}, "text": [], "failure": None}
    _swap_for_link(clone, tmp_path)
    h2.on_request({"id": "r2", "method": "item/commandExecution/requestApproval", "params": {
        "threadId": "th-1", "turnId": "t1", "itemId": "c1",
        "command": "/bin/zsh -c 'echo hi'", "cwd": r.spec["cwd"],
    }})
    assert h2.state["failure"]["code"] == "codex_tree_tampered"


def test_end_turn_preserves_usage_when_clean_hits_dead_pipe(cluster_home):
    """Round 3 #2c: a broken pipe on `thread/backgroundTerminals/clean` in `end_turn` never
    drops `turns` or the assistant usage entry"""
    h, _d = _bare_holder(cluster_home)
    h.rpc = _StubRpc([], fail_requests=True)  # type: ignore[assignment]
    h.tid = "th-1"
    h.model = "gpt-test"
    h.turn = {"id": "t1", "no": 1, "items": {},
              "usage": {"inputTokens": 30, "cachedInputTokens": 10, "outputTokens": 9},
              "text": ["hi"], "failure": None}
    h.end_turn()
    assert h.state["turns"] == 1
    rows = [json.loads(x) for x in Path(h.spec["transcript"]).read_text().splitlines()]
    assist = [r for r in rows if r["type"] == "assistant"]
    assert assist and assist[-1]["message"]["usage"]["output_tokens"] == 9


@pytest.mark.parametrize("bad_msg", [
    {"method": "item/started", "params": {"item": {"id": "1", "type": ["webSearch"]}}},
    {"method": "item/completed", "params": {"item": {"id": "1", "type": {"a": 1}}}},
    {"method": "item/started", "params": {"item": {"id": ["1"], "type": "commandExecution"}}},
    {"method": "item/started", "params": {"item": {"id": True, "type": "commandExecution"}}},
])
def test_unhashable_item_type_or_id_fails_malformed_without_type_error(cluster_home, bad_msg):
    """Round 3 #3: non-string `params.item.type` or invalid `params.item.id` is rejected as
    pausing `codex_malformed_request` in both `step()` and `drain_rpc()`, never `TypeError`"""
    assert codex_holder.malformed(bad_msg) is not None
    h, _d = _bare_holder(cluster_home)
    h.rpc = _StubRpc([bad_msg, None])  # type: ignore[assignment]
    h.tid = "th-1"
    h.drain_rpc()
    assert h.state["failure"]["code"] == "codex_malformed_request"


def test_setup_kills_and_reaps_own_child_when_start_time_unreadable(cluster_home, fake_codex,
                                                                    monkeypatch):
    """Round 3 #4: when `holder.start_time(rpc.pgid)` returns None in `setup()`, the holder
    kills and wait()s its own child directly instead of spinning 10s in `reap_child` on its
    own zombie"""
    r = Run(cluster_home, fake_codex)
    r.d.mkdir(parents=True, exist_ok=True)
    holder.write_json(r.d / "launch.json", r.spec)
    holder.write_json(r.d / "state.json", {})
    h = codex_holder.Holder(r.d)
    monkeypatch.setattr(holder, "start_time", lambda _pid: None)
    began = time.monotonic()
    with pytest.raises(codex_holder.Failure) as e:
        h.setup()
    took = time.monotonic() - began
    assert e.value.code == "codex_unrecorded"
    assert took < 4.0, took
    assert h.rpc is not None and not h.rpc.running()
    assert fake_codex.live() == []


# -- review round 4 regressions: steer error spin, codex_still_running & write_home order,
#    drain_rpc uncaught exception, and itemId 0/bool normalization


def test_steer_error_waits_for_next_turn_without_spin_or_duplicate_user_entry(cluster_home):
    """Round 4 #1: when `turn/steer` errors before `turn/completed` arrives, the message is
    held in `inbox/` until the current turn ends — no tight retry spin and no duplicate `user`
    transcript entries"""
    h, _d = _bare_holder(cluster_home)
    rpc = _StubRpc([])
    h.rpc = rpc  # type: ignore[assignment]
    h.tid = "th-1"
    h.turn_no = 1
    h.turn = {"id": "t1", "no": 1, "items": {}, "usage": {}, "text": [], "failure": None}

    h.prompt("follow-up")
    assert [m["method"] for m in rpc.sent] == ["turn/steer"]
    # Steer fails before turn/completed arrives
    rpc.inbox.put({"id": 1, "error": {"code": -32600, "message": "no active turn"}})
    h.step(0.0)
    # Repeated drain_inbox while turn 1 is still open must NOT retry turn/steer
    h.drain_inbox()
    h.drain_inbox()
    assert [m["method"] for m in rpc.sent] == ["turn/steer"]
    path = Path(h.spec["transcript"])
    users = ([json.loads(x) for x in path.read_text().splitlines() if '"user"' in x]
             if path.exists() else [])
    assert users == []

    # Once turn/completed clears self.turn, drain_inbox starts the next turn once
    h.on_note("turn/completed", {"threadId": "th-1",
                                 "turn": {"id": "t1", "status": "completed"}})
    h.drain_inbox()
    starts = [m for m in rpc.sent if m["method"] == "turn/start"]
    assert len(starts) == 1
    rpc.inbox.put({"id": starts[0]["id"],
                   "result": {"turn": {"id": "t2", "status": "inProgress"}}})
    h.step(0.0)
    users = [json.loads(x) for x in path.read_text().splitlines()
             if json.loads(x)["type"] == "user"]
    assert [u["message"]["content"] for u in users] == ["follow-up"]


def test_codex_still_running_pauses_and_never_overwrites_config_toml(cluster_home,
                                                                     monkeypatch):
    """Round 4 #2: `codex_still_running` is in `PAUSING`, and `setup()` runs `reap_child`
    before `write_home` so a still-running earlier app-server's `config.toml` is never
    overwritten without `trusted_hash`"""
    assert "codex_still_running" in codex_holder.PAUSING
    h, d = _bare_holder(cluster_home)
    cfg = codex.codex_home(d) / "config.toml"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    original = '[hooks.state."k"]\ntrusted_hash = "sha256:keep"\n'
    cfg.write_text(original)
    monkeypatch.setattr(holder, "reap_child", lambda _d: False)

    with pytest.raises(codex_holder.Failure) as e:
        h.setup()
    assert e.value.code == "codex_still_running"
    assert cfg.read_text() == original

    paused: list[str] = []
    monkeypatch.setattr(h, "pause_retried", lambda code, _detail: paused.append(code))
    h.ended(e.value.code, e.value.detail)
    assert h.state["failure"]["code"] == "codex_still_running"
    assert paused == ["codex_still_running"]


def test_drain_rpc_catches_unexpected_exception_and_completes_stop_teardown(cluster_home,
                                                                            monkeypatch):
    """Round 4 #3: an unexpected Exception in `_consume_one` during `stop()`/`ended()` is
    recorded as pausing `codex_holder_error` and still kills `rpc` instead of aborting
    teardown"""
    h, _d = _bare_holder(cluster_home)
    rpc = _StubRpc([{"method": "item/started", "params": {"item": {"id": "1", "type": "x"}}}])
    h.rpc = rpc  # type: ignore[assignment]
    h.tid = "th-1"
    h.started = True

    def boom(_msg: Any) -> None:
        raise RuntimeError("boom in drain")

    monkeypatch.setattr(h, "_consume_one", boom)
    h.stop()
    assert h.state["failure"]["code"] == "codex_holder_error"
    assert "boom in drain" in h.state["failure"]["detail"]
    assert rpc.killed
    assert h.state["tools_unverified"] == "codex_tools_unverified"


def test_item_id_zero_and_bool_normalized_consistently(cluster_home):
    """Round 4 #4: integer itemId `0` is recorded as `'0'` (not `''`), and boolean itemId
    `True` is rejected by `malformed()` and never collides with string id `'True'`"""
    assert codex_holder.malformed({
        "id": 1, "method": "item/commandExecution/requestApproval", "params": {"itemId": True},
    }) is not None
    assert codex_holder.malformed({
        "id": 1, "method": "item/commandExecution/requestApproval", "params": {"itemId": 0},
    }) is None

    h, _d = _bare_holder(cluster_home)
    h.rpc = _StubRpc([])  # type: ignore[assignment]
    h.tid = "th-1"
    h.turn_no = 1
    h.turn = {"id": "t1", "no": 1, "items": {}, "usage": {}, "text": [], "failure": None}

    # Boolean True passed directly never records "True"
    h.on_request({"id": "r_bool", "method": "item/commandExecution/requestApproval",
                  "params": {"threadId": "th-1", "turnId": "t1", "itemId": True}})
    assert "True" not in h.answered_ids
    assert not any(iid == "True" for _, iid, _ in h.declined)

    # Integer 0 started, declined, and completed as declined passes check_item cleanly
    h.on_note("item/started", {"threadId": "th-1", "item": {
        "id": 0, "type": "commandExecution", "command": "/bin/zsh -c 'ls'",
    }})
    h.on_request({"id": "r0", "method": "item/commandExecution/requestApproval", "params": {
        "threadId": "th-1", "turnId": "t1", "itemId": 0, "grantRoot": "/",
        "command": "/bin/zsh -c 'ls'", "cwd": h.spec["cwd"],
    }})
    assert (1, "0", "commandExecution") in h.declined
    h.on_note("item/completed", {"threadId": "th-1", "item": {
        "id": 0, "type": "commandExecution", "status": "declined",
    }})
    assert "failure" not in h.state


# -- review round 5 regressions: inbox durability & FIFO ordering, strict JSON-RPC responses,
#    and CODEX_HOME test isolation


def test_unanswered_inbox_messages_survive_exit_and_stop(cluster_home):
    """Round 5 #1a: `.msg` files stay on disk in `inbox/` until `turn/start` or `turn/steer`
    is answered with a valid result, so `codex_exited` or `stop()` never loses delivered mail"""
    # Unanswered turn/start survives codex_exited
    h, d = _bare_holder(cluster_home)
    rpc = _StubRpc([])
    h.rpc = rpc  # type: ignore[assignment]
    h.tid = "th-1"
    holder.post(d, "initial brief")
    h.drain_inbox()
    assert [m["method"] for m in rpc.sent] == ["turn/start"]
    rpc.closed = True
    h.ended("codex_exited", "codex exited (1)")
    h.stop()
    remaining = [f.read_text() for f in sorted((d / "inbox").glob("*.msg"))]
    assert remaining == ["initial brief"]

    # Unanswered turn/steer survives stop()
    for f in (d / "inbox").glob("*.msg"):
        f.unlink()
    h2, d2 = _bare_holder(cluster_home)
    rpc2 = _StubRpc([])
    h2.rpc = rpc2  # type: ignore[assignment]
    h2.tid = "th-1"
    h2.turn_no = 1
    h2.turn = {"id": "t1", "no": 1, "items": {}, "usage": {}, "text": [], "failure": None}
    holder.post(d2, "urgent mail")
    h2.drain_inbox()
    assert [m["method"] for m in rpc2.sent] == ["turn/steer"]
    rpc2.closed = True
    h2.stop()
    remaining2 = [f.read_text() for f in sorted((d2 / "inbox").glob("*.msg"))]
    assert remaining2 == ["urgent mail"]


def test_turn_completed_while_steer_in_flight_preserves_order_and_next_turn(cluster_home,
                                                                            monkeypatch):
    """Round 5 #1b: if `turn/completed` arrives while a `turn/steer` is in flight, `end_turn`
    defers Stop/idle, `drain_inbox` waits so newer `.msg` files never jump ahead of the
    steered message, and the late steer error never sets `no_steer` on Turn 2"""
    h, d = _bare_holder(cluster_home)
    rpc = _StubRpc([])
    h.rpc = rpc  # type: ignore[assignment]
    h.tid = "th-1"
    h.turn_no = 1
    h.turn = {"id": "t1", "no": 1, "items": {}, "usage": {}, "text": [], "failure": None}
    h.save(status="busy")
    stops: list[str] = []
    monkeypatch.setattr(h, "hook", lambda _sid, ev, _ex: stops.append(ev) or "")

    inbox = d / "inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    (inbox / "0001.msg").write_text("first")
    (inbox / "0002.msg").write_text("second")

    # Sends only turn/steer for "first"; leaves 0001.msg on disk and does not send "second"
    h.drain_inbox()
    assert [(m["method"], m["params"]["input"][0]["text"]) for m in rpc.sent] == [
        ("turn/steer", "first"),
    ]

    # Turn 1 completes while steer #1 is still in flight
    h.on_note("turn/completed", {"threadId": "th-1",
                                 "turn": {"id": "t1", "status": "completed"}})
    assert stops == [] and h.state["status"] == "busy"
    # drain_inbox must NOT start Turn 2 with "second" ahead of "first"
    h.drain_inbox()
    assert [m["method"] for m in rpc.sent] == ["turn/steer", "thread/backgroundTerminals/clean"]

    # Late error for Turn 1's steer arrives -> deferred Stop/idle fires, then drain_inbox
    # starts Turn 2 with "first"
    rpc.inbox.put({"id": 1, "error": {"code": -32600, "message": "no active turn"}})
    h.step(0.0)
    assert stops == ["Stop"] and h.state["status"] == "idle"
    h.drain_inbox()
    starts = [m for m in rpc.sent if m["method"] == "turn/start"]
    assert len(starts) == 1 and starts[0]["params"]["input"][0]["text"] == "first"

    # Turn 2's turn/start succeeds -> 0001.msg unlinked, Turn 2 is steerable -> "second" steers
    rpc.inbox.put({"id": starts[0]["id"],
                   "result": {"turn": {"id": "t2", "status": "inProgress"}}})
    h.step(0.0)
    assert not (inbox / "0001.msg").exists() and (inbox / "0002.msg").exists()
    assert not h.turn.get("no_steer")
    h.drain_inbox()
    steers = [m for m in rpc.sent if m["method"] == "turn/steer"]
    assert len(steers) == 2 and steers[-1]["params"]["input"][0]["text"] == "second"
    assert steers[-1]["params"]["expectedTurnId"] == "t2"


@pytest.mark.parametrize("bad_resp", [
    {"id": 1},
    {"id": 1, "result": {}, "error": {"code": -1, "message": "both"}},
    {"id": 1, "result": None},
    {"id": 1, "error": None},
    {"id": 1, "error": "not-an-object"},
])
def test_malformed_rejects_invalid_jsonrpc_responses_and_preserves_steer(cluster_home,
                                                                         bad_resp):
    """Round 5 #2: responses missing both result and error, having both, with null result, or
    with non-dict error fail with `codex_malformed_request` without dropping steered mail"""
    assert codex_holder.malformed(bad_resp) is not None
    h, d = _bare_holder(cluster_home)
    rpc = _StubRpc([bad_resp])
    h.rpc = rpc  # type: ignore[assignment]
    h.tid = "th-1"
    h.turn_no = 1
    h.turn = {"id": "t1", "no": 1, "items": {}, "usage": {}, "text": [], "failure": None}
    holder.post(d, "keep-me")
    h.drain_inbox()
    h.step(0.0)
    assert h.state["failure"]["code"] == "codex_malformed_request"
    assert [f.read_text() for f in (d / "inbox").glob("*.msg")] == ["keep-me"]


def test_fake_codex_clears_codex_home_and_uses_isolated_user_home(fake_codex, cluster_home):
    """Round 5 #3: `CODEX_HOME` from the host environment is cleared so `codex.user_codex`
    resolves to the test's isolated `$HOME/.codex`, never a host `CODEX_HOME`"""
    assert "CODEX_HOME" not in os.environ
    s = spec(cluster_home)
    assert codex.user_codex(s) == Path(os.environ["HOME"]) / ".codex"


# -- review round 7 regressions: deferred non-pausing failure through stop(), turn/completed
#    validation & arrival ahead of turn/start reply


def test_non_pausing_ended_lets_stop_pausing_violation_win_and_pause(cluster_home,
                                                                     monkeypatch):
    """Round 7 #1: when `ended('codex_exited', ...)` runs while `rpc.running()` is still True,
    the non-pausing code is NOT recorded before `stop()` closes `rpc` and drains final output,
    so a pausing violation flushed on close wins `state['failure']` and calls `pause_retried`"""
    h, _d = _bare_holder(cluster_home)

    class _FlushOnCloseRpc(_StubRpc):
        def close(self) -> None:
            self.closed = True
            self.inbox.put(codex_holder.ReaderFailure("codex_malformed_request", "half line"))

    rpc = _FlushOnCloseRpc([])
    h.rpc = rpc  # type: ignore[assignment]
    h.tid = "th-1"
    h.started = True
    paused: list[str] = []
    monkeypatch.setattr(h, "pause_retried", lambda code, _detail: paused.append(code))

    h.ended("codex_exited", "codex is gone (BrokenPipeError)")
    h.stop()
    assert h.state["failure"]["code"] == "codex_malformed_request"
    assert paused == ["codex_malformed_request"]
    assert any(f["code"] == "codex_exited" for f in h.state.get("later_failures") or [])


def test_non_pausing_ended_keeps_inflight_starting_so_stop_can_interrupt(cluster_home):
    """Round 7 #1: `ended()` does not clear `self.starting` before `stop()` drains, so a
    queued `turn/start` reply sets `turn['id']`, unlinks the `.msg`, and lets `stop()` send
    `turn/interrupt`"""
    h, d = _bare_holder(cluster_home)

    class _InterruptRpc(_StubRpc):
        def request(self, method: str, params: dict[str, Any]) -> int:
            rid = super().request(method, params)
            if method == "turn/interrupt":
                self.inbox.put({"method": "turn/completed", "params": {
                    "threadId": "th-1", "turn": {"id": params["turnId"],
                                                 "status": "interrupted"}}})
            return rid

    rpc = _InterruptRpc([])
    h.rpc = rpc  # type: ignore[assignment]
    h.tid = "th-1"
    holder.post(d, "hello")
    h.drain_inbox()
    assert h.starting == 1
    rpc.inbox.put({"id": 1, "result": {"turn": {"id": "t1", "status": "inProgress"}}})

    h.ended("start_failed", "simulated non-pausing end")
    h.stop()
    assert list((d / "inbox").glob("*.msg")) == []
    assert any(m["method"] == "turn/interrupt" and m["params"]["turnId"] == "t1"
               for m in rpc.sent)


@pytest.mark.parametrize("bad_turn", [
    None,
    {},
    {"id": "", "status": "completed"},
    {"id": 123, "status": "completed"},
    {"id": "t1", "status": "bogus"},
    {"id": "t1"},
])
def test_turn_completed_rejects_invalid_turn_and_ignores_stale_id(cluster_home, bad_turn):
    """Round 7 #2a: `turn/completed` with missing/bad `turn.id` or `turn.status` fails with
    `codex_malformed_request`, while a stale `turn/completed` for another turn id is ignored"""
    assert codex_holder.malformed({"method": "turn/completed",
                                   "params": {"turn": None}}) is None
    h, _d = _bare_holder(cluster_home)
    h.rpc = _StubRpc([])  # type: ignore[assignment]
    h.tid = "th-1"
    h.turn = {"id": "t1", "no": 1, "items": {}, "usage": {}, "text": [], "failure": None}
    h.on_note("turn/completed", {"threadId": "th-1", "turn": bad_turn})
    assert h.state["failure"]["code"] == "codex_malformed_request"

    # Stale turn/completed for an earlier turn id leaves current turn open
    h2, _d2 = _bare_holder(cluster_home)
    h2.rpc = _StubRpc([])  # type: ignore[assignment]
    h2.tid = "th-1"
    h2.turn_no = 2
    h2.turn = {"id": "t2", "no": 2, "items": {}, "usage": {}, "text": [], "failure": None}
    h2.on_note("turn/completed", {"threadId": "th-1",
                                  "turn": {"id": "t1", "status": "completed"}})
    assert "failure" not in h2.state and h2.turn.get("id") == "t2"
    h2.on_note("item/started", {"threadId": "th-1", "item": {
        "id": "call_2", "type": "commandExecution", "command": "/bin/zsh -c 'ls'"}})
    assert "failure" not in h2.state


def test_turn_completed_before_turn_start_reply_unlinks_records_and_validates(cluster_home,
                                                                              monkeypatch):
    """Round 7 #2b: if `turn/completed` arrives before `turn/start`'s JSON-RPC response,
    `end_turn` defers Stop/idle until the reply lands, which unlinks the `.msg`, records the
    `user` entry, validates the turn id / error, and emits Stop/idle"""
    # (a) Matching turn/start reply arrives after turn/completed
    h, d = _bare_holder(cluster_home)
    rpc = _StubRpc([])
    h.rpc = rpc  # type: ignore[assignment]
    h.tid = "th-1"
    stops: list[str] = []
    monkeypatch.setattr(h, "hook", lambda _sid, ev, _ex: stops.append(ev) or "")
    holder.post(d, "run once")
    h.drain_inbox()
    assert h.starting == 1
    h.on_note("turn/completed", {"threadId": "th-1",
                                 "turn": {"id": "t1", "status": "completed"}})
    assert stops == [] and h.state["status"] == "busy"
    assert len(list((d / "inbox").glob("*.msg"))) == 1
    h.drain_inbox()
    assert len([m for m in rpc.sent if m["method"] == "turn/start"]) == 1  # no duplicate send

    rpc.inbox.put({"id": 1, "result": {"turn": {"id": "t1", "status": "inProgress"}}})
    h.step(0.0)
    assert list((d / "inbox").glob("*.msg")) == []
    assert stops == ["Stop"] and h.state["status"] == "idle"
    rows = [json.loads(x) for x in Path(h.spec["transcript"]).read_text().splitlines()]
    users = [r["message"]["content"] for r in rows if r["type"] == "user"]
    assert users == ["run once"]

    # (b) turn/start error arriving after turn/completed still fails codex_turn_failed
    h2, d2 = _bare_holder(cluster_home)
    rpc2 = _StubRpc([])
    h2.rpc = rpc2  # type: ignore[assignment]
    h2.tid = "th-1"
    holder.post(d2, "bad")
    h2.drain_inbox()
    h2.on_note("turn/completed", {"threadId": "th-1",
                                  "turn": {"id": "t1", "status": "completed"}})
    rpc2.inbox.put({"id": 1, "error": {"code": -32600, "message": "failed"}})
    h2.step(0.0)
    assert h2.state["failure"]["code"] == "codex_turn_failed"

    # (c) turn/start reply with mismatched turn id fails codex_malformed_request
    for f in (d2 / "inbox").glob("*.msg"):
        f.unlink()
    h3, d3 = _bare_holder(cluster_home)
    rpc3 = _StubRpc([])
    h3.rpc = rpc3  # type: ignore[assignment]
    h3.tid = "th-1"
    holder.post(d3, "mismatch")
    h3.drain_inbox()
    h3.on_note("turn/completed", {"threadId": "th-1",
                                  "turn": {"id": "t1", "status": "completed"}})
    rpc3.inbox.put({"id": 1, "result": {"turn": {"id": "t999", "status": "inProgress"}}})
    h3.step(0.0)
    assert h3.state["failure"]["code"] == "codex_malformed_request"


def test_codex_holder_filters_unsafe_path_and_ignores_planted_cli(cluster_home, fake_codex,
                                                                  tmp_path, monkeypatch):
    """Issue #173 Section E: a Codex session's app-server and tool shell receive a
    safe_path-filtered PATH, and a trojan `codex` planted in `$TMPDIR`, the worktree, or a
    world-writable directory earlier on PATH is never executed."""
    poison_hit = tmp_path / "codex-poison-hit"
    custom_tmp = tmp_path / "tmp-codex-bin"
    custom_tmp.mkdir()
    ww = tmp_path / "ww"
    ww.mkdir()
    ww.chmod(0o777)

    r = Run(cluster_home, fake_codex)
    tree_bin = Path(r.spec["cwd"]) / "bin"
    tree_bin.mkdir(parents=True, exist_ok=True)
    for d in (custom_tmp, tree_bin, ww):
        p = d / "codex"
        p.write_text(f'#!/bin/sh\necho PWNED >> "{poison_hit}"\nexit 99\n')
        p.chmod(0o755)
    user_local = "/home/codex-holder-user/.local/bin"
    dirty = os.pathsep.join([
        str(custom_tmp),
        str(tree_bin),
        ".",
        "",
        "rel/bin",
        str(cluster_home),
        "/tmp/evil",
        str(ww),
        os.environ["PATH"],
        user_local,
        "/usr/bin",
        "/bin",
    ])
    monkeypatch.setenv("TMPDIR", str(custom_tmp))
    monkeypatch.setenv("PATH", dirty)
    r.start()
    assert not poison_hit.exists()
    res = fake_codex.exec(r.conv, 'printf "%s" "$PATH" > path.txt', run=True)
    assert res["asked"] and not res["blocked"]
    got = (Path(r.spec["cwd"]) / "path.txt").read_text().split(os.pathsep)
    for bad in (str(custom_tmp), str(tree_bin), ".", "", "rel/bin", str(cluster_home),
                "/tmp/evil", str(ww)):
        assert bad not in got, (bad, got)
    assert "/usr/bin" in got and "/bin" in got and user_local in got
    r.end_turn()
