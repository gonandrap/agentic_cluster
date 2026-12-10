"""codex sessions (docs/vendors.md 5): the hook's translation and its exit codes, the
holder's answers to approval requests (gate 2), the session's CODEX_HOME"""

import contextlib
import io
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from cluster import guards, harness
from cluster.vendors import codex, holder

CID, TASK, SID = "k-0123abcd", "t-1", "s-0000aaaa"


def spec(cluster_home: Path, role: str = "worker") -> dict:
    home = os.environ["HOME"]
    branch = f"work/{CID}/{TASK}" if role == "worker" else f"cluster/{CID}"
    ctx = guards.context(holder.identity_env(str(cluster_home), SID, role, branch, home))
    return {"vendor": "codex", "role": role, "session_id": SID, "cluster_id": CID,
            "cluster_home": str(cluster_home), "user_home": home, "branch": branch,
            "cwd": ctx.own[0], "cluster_bin": "cluster", "model": "gpt-test",
            "effort": "low", "system_prompt": "ROLE-PROMPT-MARK",
            "dir": str(codex.session_dir(cluster_home, CID, SID)),
            "transcript": str(codex.transcript_path(cluster_home, CID, SID))}


# -- gate 1: the hook's translation


def test_translate_reads_the_shell_and_the_patch_tool():
    assert codex.translate("Bash", {"command": "ls"}, "/t") == [("Bash", {"command": "ls"})]
    patch = ("*** Begin Patch\n*** Add File: a.txt\n+x\n*** Update File: /abs/b.txt\n"
             "*** Move to: c/d.txt\n@@\n-a\n+b\n  ***  delete FILE : e.txt\n*** End Patch\n")
    assert [p for _, i in codex.translate("apply_patch", {"command": patch}, "/t")
            for p in [i["file_path"]]] == ["/t/a.txt", "/abs/b.txt", "/t/c/d.txt", "/t/e.txt"]


@pytest.mark.parametrize("tool,args", [
    ("Bash", {"command": "ls", "workdir": "/"}), ("Bash", {"command": ["ls"]}), ("Bash", "ls"),
    ("apply_patch", {"command": "*** Begin Patch\n*** End Patch\n"}),  # names no file
    ("apply_patch", {"command": "*** Begin Patch\n*** Copy File: x\n*** End Patch\n"}),
    ("apply_patch", {"command": "*** Begin Patch\n*** Add File: a\n+x\n*** Copy File: b\n"
                                "*** End Patch\n"}),  # a marker the cluster does not read
    ("apply_patch", {"command": None}), ("view_image", {"path": "/x"}),
    ("write_stdin", {"session_id": 1, "chars": "y"}), ("web_search", {}), (None, {}),
    ("mcp__x__y", {}),
])
def test_translate_refuses_what_it_does_not_read(tool, args):
    with pytest.raises(ValueError):
        codex.translate(tool, args, "/t")


def hook_argv(s: dict) -> list[str]:
    return ["--home", s["cluster_home"], "--session", SID, "--role", s["role"], "--branch",
            s["branch"], "--user-home", s["user_home"], "--dir", s["dir"], "--cwd", s["cwd"]]


def test_the_hook_allows_or_refuses_with_exit_2_and_logs_each_call(cluster_home):
    s = spec(cluster_home)
    Path(s["dir"]).mkdir(parents=True)

    def ask(name, tool_input, call="c1"):
        payload = {"hook_event_name": "PreToolUse", "session_id": "th", "cwd": s["cwd"],
                   "tool_name": name, "tool_input": tool_input, "tool_use_id": call}
        return codex.hook_decide(hook_argv(s), json.dumps(payload))

    assert ask("Bash", {"command": "ls"})[0] == 0
    code, why = ask("Bash", {"command": "cat ~/.ssh/known_hosts"}, "c2")
    assert code == 2 and "credentials" in why
    patch = f"*** Begin Patch\n*** Add File: {s['user_home']}/x.txt\n+x\n*** End Patch\n"
    assert ask("apply_patch", {"command": patch}, "c3")[0] == 2
    assert ask("apply_patch", {"command": "*** Begin Patch\n*** Add File: in.txt\n+x\n"
                                          "*** End Patch\n"}, "c4")[0] == 0
    assert ask("view_image", {"path": "x"}, "c5")[0] == 2
    log = [x.split("\t") for x in (Path(s["dir"]) / "hooks.log").read_text().splitlines()]
    assert [(c, d) for c, _, d in log] == [("c1", "allow"), ("c2", "deny"), ("c3", "deny"),
                                           ("c4", "allow"), ("c5", "deny")]
    assert codex.hook_decide(["--bogus", "1"], "{}")[0] == 2
    assert codex.hook_decide([*hook_argv(s), "--home", "/x"], "{}")[0] == 2
    assert codex.hook_decide(hook_argv(s), json.dumps({"hook_event_name": "Stop"}))[0] == 2
    # a call Codex says runs elsewhere than the session's directory
    payload = {"hook_event_name": "PreToolUse", "cwd": s["user_home"], "tool_name": "Bash",
               "tool_input": {"command": "ls"}, "tool_use_id": "c6"}
    assert codex.hook_decide(hook_argv(s), json.dumps(payload))[0] == 2
    argv = [a for a in hook_argv(s) if a not in ("--cwd", s["cwd"])]
    assert codex.hook_decide(argv, json.dumps({**payload, "cwd": s["cwd"]}))[0] == 2


def test_the_hook_and_gate_2_guard_with_the_same_environment(cluster_home, tmp_path):
    s = spec(cluster_home)
    Path(s["dir"]).mkdir(parents=True)
    config = tmp_path / "claude-config"
    transcript = f"{config}/projects/x/t.jsonl"
    s["guard"] = {"CLAUDE_CONFIG_DIR": str(config), "PATH": "/nowhere"}
    argv = codex.hook_command(s)
    assert "--claude-config-dir" in argv and "/nowhere" not in argv
    flags = argv.split("codex-hook ", 1)[1].split("; rc=")[0]
    payload = {"hook_event_name": "PreToolUse", "cwd": s["cwd"], "tool_name": "Bash",
               "tool_input": {"command": f"cat {transcript}"}, "tool_use_id": "c1"}
    code, why = codex.hook_decide(shlex.split(flags), json.dumps(payload))
    assert code == 2, why
    request = f"/bin/zsh -c {shlex.quote(f'cat {transcript}')}"
    assert codex.approve_command(s, call(f"cat {transcript}"), request, s["cwd"]) is not None
    s.pop("guard")
    assert codex.approve_command(s, call(f"cat {transcript}"), request, s["cwd"]) is None


def test_the_hook_wrapper_refuses_when_cluster_cannot_run_or_fails(tmp_path):
    # exit 0 is a process that ended without deciding (#67): only the explicit code allows
    for name, body in (("crash", "exit 1"), ("allow0", "exit 0"), ("weird", "exit 7"),
                       ("allow", '[ "$CLUSTER_HOOK_ALLOW_EXIT" = 42 ] && exit 42; exit 0')):
        f = tmp_path / name
        f.write_text(f"#!/bin/sh\n{body}\n")
        f.chmod(0o755)
    s = {"cluster_home": "/x", "session_id": SID, "role": "worker", "branch": "b",
         "user_home": "/h", "dir": str(tmp_path), "cwd": "/t",
         "cluster_bin": str(tmp_path / "allow0")}
    command = json.loads(codex.hooks_json(s))["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    assert str(tmp_path / "allow0") in command
    for cbin, want in (("missing", 2), ("crash", 2), ("weird", 2), ("allow0", 2),
                       ("allow", 0)):
        cmd = command.replace(str(tmp_path / "allow0"), str(tmp_path / cbin))
        p = subprocess.run(["/bin/sh", "-c", cmd], input="{}", capture_output=True, text=True)
        assert p.returncode == want, (cbin, p.stderr)


# -- gate 2: the holder's answers


def call(cmd: str, **args) -> dict:
    return {"name": "exec_command", "arguments": {"cmd": cmd, **args}}


def test_approve_command_accepts_only_a_call_it_reads_whole_and_the_guard_allows(cluster_home):
    s = spec(cluster_home)
    tree = s["cwd"]
    assert codex.approve_command(s, call("ls"), "/bin/zsh -lc ls", tree) is None
    assert codex.approve_command(s, call("ls", workdir="sub", yield_time_ms=1000, tty=False,
                                         sandbox_permissions="use_default", shell="bash",
                                         login=False), "/bin/bash -c ls", f"{tree}/sub") is None
    declined = [
        (None, "/bin/zsh -lc ls"),  # not in the rollout
        (call("ls", tty=True), "/bin/zsh -lc ls"),
        (call("ls", sandbox_permissions="require_escalated"), "/bin/zsh -lc ls"),
        (call("ls", env={"A": "1"}), "/bin/zsh -lc ls"),
        (call("ls", shell="/usr/bin/python3"), "/bin/zsh -lc ls"),
        (call("ls"), "/bin/zsh -lc 'ls; rm -rf ~'"),  # the request runs another command
        (call("ls"), "/usr/bin/python3 -c ls"),
        ({"name": "write_stdin", "arguments": {"chars": "y"}}, "/bin/zsh -lc ls"),
        (call("cat ~/.ssh/known_hosts"), "/bin/zsh -lc 'cat ~/.ssh/known_hosts'"),
        (call("echo x > ~/x.txt"), "/bin/zsh -lc 'echo x > ~/x.txt'"),
    ]
    for c, command in declined:
        assert codex.approve_command(s, c, command, tree) is not None, (c, command)
    # bash and sh only without a login (a login bash sources ~/.bash_profile); zsh either
    assert codex.approve_command(s, call("ls"), "/bin/zsh -c ls", tree) is None
    assert codex.approve_command(s, call("ls"), "/bin/sh -c ls", tree) is None
    assert codex.approve_command(s, call("ls"), "/bin/bash -lc ls", tree) is not None
    assert codex.approve_command(s, call("ls"), "/bin/sh -lc ls", tree) is not None
    broken = {**s, "branch": "nonsense"}
    assert codex.approve_command(broken, call("ls"), "/bin/zsh -lc ls", tree) is not None


def test_the_call_is_judged_where_codex_runs_it_or_declined(cluster_home, tmp_path,
                                                            monkeypatch):
    s = spec(cluster_home)
    tree = s["cwd"]
    Path(tree, "sub").mkdir(parents=True)
    assert codex.where(tree, tree, None) == tree
    assert codex.where(tree, f"{tree}/sub", "sub") == f"{tree}/sub"
    assert codex.where(tree, f"{tree}/sub", "./sub/../sub") == f"{tree}/sub"
    link = tmp_path / "link"
    link.symlink_to(Path(tree, "sub"))
    assert codex.where(tree, f"{tree}/sub", str(link)) == f"{tree}/sub"  # one real directory
    for reported, workdir in ((tree, "sub"),  # Codex says the tree, workdir says sub
                              (f"{tree}/sub", None), (s["user_home"], None),
                              (s["user_home"], s["user_home"]),  # agree, but the guard judges
                              ("sub", "sub"), (None, None), (tree, ""), (tree, 3)):
        got = codex.where(tree, reported, workdir)
        assert got is None or got == s["user_home"], (reported, workdir)
    assert codex.where("rel", tree, None) is None
    monkeypatch.chdir(tree)  # a relative directory Codex reports is refused, wherever it resolves
    assert codex.where(tree, ".", None) is None
    # gate 2: a mismatch declines; an agreed directory outside the tree is judged there
    up = os.path.normpath(f"{tree}/../..")
    req = "/bin/zsh -c 'cat x'"
    assert codex.approve_command(s, call("cat x", workdir="../.."), req, tree) is not None
    # judged in the cluster home, where it runs: refused there
    assert "cluster_home" in str(codex.approve_command(s, call("cat x", workdir="../.."), req, up))
    assert codex.approve_command(s, call("cat x", workdir="sub"), req, f"{tree}/sub") is None
    assert codex.approve_command(s, call("echo x > y", workdir="../.."),
                                 "/bin/zsh -c 'echo x > y'", up) is not None  # write outside
    assert codex.approve_command(s, call("echo x > y", workdir=s["user_home"]),
                                 "/bin/zsh -c 'echo x > y'", s["user_home"]) is not None
    assert codex.approve_command(s, call("cat x", workdir="sub"), req, None) is not None


def test_approve_changes_reads_every_path_a_patch_touches(cluster_home):
    s = spec(cluster_home)
    home = s["user_home"]
    add = {"path": f"{s['cwd']}/a.txt", "kind": {"type": "add"}, "diff": "x"}
    assert codex.approve_changes(s, [add], s["cwd"]) is None
    assert codex.approve_changes(s, [add, {"path": f"{home}/x", "kind": {"type": "add"}}],
                                 s["cwd"]) is not None
    move = {"path": f"{s['cwd']}/a.txt", "kind": {"type": "update", "move_path": f"{home}/y"}}
    assert codex.approve_changes(s, [move], s["cwd"]) is not None
    for bad in (None, [], [{"kind": {"type": "add"}}], ["a.txt"],
                [{"path": "a.txt", "kind": {"type": "add"}}],  # relative: to which directory?
                [{"path": f"{s['cwd']}/a.txt", "kind": {"type": "update",
                                                         "move_path": "b.txt"}}]):
        assert codex.approve_changes(s, bad, s["cwd"]) is not None, bad


def test_rollout_call_finds_the_call_by_id_or_nothing(tmp_path):
    path = tmp_path / "rollout.jsonl"
    rows = [{"type": "session_meta", "payload": {}},
            {"type": "response_item", "payload": {"type": "function_call", "call_id": "c1",
                                                  "name": "exec_command",
                                                  "arguments": '{"cmd": "ls"}'}}]
    path.write_text("".join(json.dumps(r) + "\n" for r in rows) + "not json\n")
    assert codex.rollout_call(path, "c1") == {"name": "exec_command",
                                              "arguments": {"cmd": "ls"}}
    assert codex.rollout_call(path, "c2", wait=0.1) is None
    assert codex.rollout_call(tmp_path / "missing", "c1", wait=0.1) is None


# -- the session's CODEX_HOME


def test_the_codex_home_links_the_login_and_runs_every_model_direct(cluster_home):
    s = spec(cluster_home)
    user = Path(s["user_home"]) / ".codex"
    user.mkdir(parents=True)
    (user / "auth.json").write_text("{}")
    (user / "models_cache.json").write_text(json.dumps({"models": [
        {"slug": "gpt-test", "tool_mode": "code"}]}))
    home = Path(s["dir"]) / "home"
    codex.write_home(home, s, codex.hooks_json(s))
    assert (home / "auth.json").is_symlink()
    assert os.readlink(home / "auth.json") == str(user / "auth.json")
    catalog = json.loads((home / "model_catalog.json").read_text())
    assert [m["tool_mode"] for m in catalog["models"]] == ["direct"]
    config = (home / "config.toml").read_text()
    for line in ('trust_level = "untrusted"', 'web_search = "disabled"', "view_image = false",
                 "allow_login_shell = false", "shell_snapshot = false",
                 f'set = {{ ZDOTDIR = "{home}/zdotdir" }}', '"BASH_ENV", "ENV"',
                 f'"{user}" = "deny"', f'"{codex.codex_root(cluster_home)}" = "deny"',
                 'default_permissions = "cluster"', "check_for_update_on_startup = false"):
        assert line in config
    assert json.loads((user / "models_cache.json").read_text())["models"][0]["tool_mode"] \
        == "code"  # the user's own catalog is untouched
    (user / "models_cache.json").unlink()
    with pytest.raises(holder.HolderError) as e:
        codex.write_home(home, s, codex.hooks_json(s))
    assert e.value.code == "codex_catalog_missing"


def test_the_hook_command_runs_cluster_codex_hook(cluster_home):
    s = spec(cluster_home)
    Path(s["dir"]).mkdir(parents=True)
    command = json.loads(codex.hooks_json(s))["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    for cmd, want in (("ls", 0), ("cat ~/.ssh/known_hosts", 2)):
        payload = {"hook_event_name": "PreToolUse", "session_id": "th", "cwd": s["cwd"],
                   "tool_name": "Bash", "tool_input": {"command": cmd}, "tool_use_id": cmd}
        p = subprocess.run(["/bin/sh", "-c", command], input=json.dumps(payload), text=True,
                           capture_output=True, timeout=60)
        assert p.returncode == want, p.stderr
    assert (Path(s["dir"]) / "hooks.log").read_text().count("\n") == 2


def test_gate_2_declines_a_guard_decision_past_the_hooks_deadline(cluster_home, monkeypatch):
    s = spec(cluster_home)
    monkeypatch.setattr(holder, "GATE_DEADLINE_S", 0.2)
    real = guards.decide

    def slow(*a, **k):
        time.sleep(1)
        return real(*a, **k)

    monkeypatch.setattr(guards, "decide", slow)
    why = codex.approve_command(s, call("ls"), "/bin/zsh -c ls", s["cwd"])
    assert why is not None and why.startswith("over_budget")



#: A command approval request as codex 0.174.0 sent it on the probe
REAL_REQUEST = {
    "kind": "command", "threadId": "th", "turnId": "tu", "itemId": "call_1",
    "startedAtMs": 1796867525458, "environmentId": "local",
    "command": "/bin/zsh -lc 'echo hi > a.txt'", "cwd": "/private/var/r",
    "commandActions": [{"type": "unknown", "command": "echo hi > a.txt"}],
    "proposedExecpolicyAmendment": ["/bin/zsh", "-lc", "echo hi > a.txt"],
    "availableDecisions": ["accept", {"acceptWithExecpolicyAmendment": {
        "execpolicy_amendment": ["/bin/zsh", "-lc", "echo hi > a.txt"]}}, "cancel"]}
CMD = "item/commandExecution/requestApproval"


def test_a_real_request_for_its_own_item_is_one_the_guard_may_judge():
    seen = {"type": "commandExecution", "command": REAL_REQUEST["command"]}
    # the amendment Codex proposes on every command is never taken: only `accept` is sent
    assert codex.request_refusal(CMD, REAL_REQUEST, "tu", seen) is None


@pytest.mark.parametrize("seen, why", [
    (None, "no item"),
    ({"type": "commandExecution", "command": "/bin/zsh -lc ls"}, "not its item's"),
    ({"type": "fileChange"}, "not its item's"),
])
def test_a_request_is_for_the_item_codex_started_with_the_same_command(seen, why):
    assert why in str(codex.request_refusal(CMD, REAL_REQUEST, "tu", seen))


def test_a_request_in_no_open_turn_is_refused():
    seen = {"type": "commandExecution", "command": REAL_REQUEST["command"]}
    assert codex.request_refusal(CMD, REAL_REQUEST, None, seen) is not None
    assert codex.request_refusal(CMD, REAL_REQUEST, "other", seen) is not None


def test_an_allow_stands_only_with_every_module_complete(cluster_home, monkeypatch):
    """#67: a module cut short by an upgrade turns both gates' allows into refusals"""
    from cluster import hook

    s = spec(cluster_home)
    Path(s["dir"]).mkdir(parents=True)
    request = "/bin/zsh -c ls"
    payload = {"hook_event_name": "PreToolUse", "cwd": s["cwd"], "tool_name": "Bash",
               "tool_input": {"command": "ls"}, "tool_use_id": "c1"}
    flags = shlex.split(codex.hook_command(s).split("codex-hook ", 1)[1].split("; rc=")[0])
    assert codex.approve_command(s, call("ls"), request, s["cwd"]) is None
    monkeypatch.setattr(hook, "complete", lambda: False)
    assert "no decision" in str(codex.approve_command(s, call("ls"), request, s["cwd"]))
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    assert codex.hook_main("codex-hook", flags) == 2


def test_the_hook_allows_by_the_explicit_code_only(cluster_home, monkeypatch, capsys):
    from cluster import harness

    s = spec(cluster_home)
    Path(s["dir"]).mkdir(parents=True)
    payload = {"hook_event_name": "PreToolUse", "cwd": s["cwd"], "tool_name": "Bash",
               "tool_input": {"command": "ls"}, "tool_use_id": "c1"}
    flags = shlex.split(codex.hook_command(s).split("codex-hook ", 1)[1].split("; rc=")[0])
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    assert codex.hook_main("codex-hook", flags) == harness.ALLOW_EXIT != 0
    assert f"[ $rc -eq {harness.ALLOW_EXIT} ] && exit 0" in codex.hook_command(s)



# -- the e2e findings on codex 0.174.0: the hook's cwd follows `workdir`; a worktree's own git
#    dir is read-only to `:workspace`


def _hook(s: dict, cmd: str, cwd: str, call_id: str = "call_w") -> tuple[int, str]:
    flags = shlex.split(codex.hook_command(s).split("codex-hook ", 1)[1].split("; rc=")[0])
    payload = {"hook_event_name": "PreToolUse", "cwd": cwd, "tool_name": "Bash",
               "tool_input": {"command": cmd}, "tool_use_id": call_id}
    return codex.hook_decide(flags, json.dumps(payload))


def _rollout(s: dict, tmp_path: Path, **args) -> None:
    rollout = tmp_path / "rollout.jsonl"
    rollout.write_text(json.dumps({"type": "response_item", "payload": {
        "type": "function_call", "name": "exec_command", "call_id": "call_w",
        "arguments": json.dumps({"cmd": "ls", **args})}}) + "\n")
    holder.write_json(Path(s["dir"]) / "state.json", {"rollout": str(rollout)})


def test_the_hook_judges_a_workdir_call_where_codex_runs_it(cluster_home, tmp_path):
    s = spec(cluster_home)
    Path(s["dir"]).mkdir(parents=True)
    sub = Path(s["cwd"]) / "sub"
    sub.mkdir(parents=True)
    # no call in the rollout: only the tree itself
    assert _hook(s, "ls", str(sub))[0] == 2
    assert _hook(s, "ls", s["cwd"])[0] == 0
    _rollout(s, tmp_path, workdir=str(sub))
    assert _hook(s, "ls", str(sub))[0] == 0
    # Codex reports another directory than the call's workdir: refused
    assert _hook(s, "ls", s["cwd"])[0] == 2
    # a workdir the model mistyped (seen on the real CLI) is judged where it points: a write
    # there is outside the session's places
    typo = s["cwd"].replace("t-1", "t-l")
    _rollout(s, tmp_path, workdir=typo)
    code, why = _hook(s, "echo x > f.txt", typo)
    assert code == 2 and ("write_outside" in why or "cluster_home" in why), why


def _worktree(cluster_home: Path, s: dict) -> Path:
    """The clone and the task's worktree, as the cluster makes them"""
    genv = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}
    clone = Path(cluster_home) / "clusters" / CID / "clone"
    clone.mkdir(parents=True)
    for argv in (["init", "-q", "-b", "main"],
                 ["-c", "user.name=t", "-c", "user.email=t@invalid", "commit", "-q",
                  "--allow-empty", "-m", "i"],
                 ["worktree", "add", "-q", "-b", f"work/{CID}/{TASK}", s["cwd"]]):
        subprocess.run(["git", *argv], cwd=clone, env=genv, check=True)
    return clone


def _grant(s: dict, tmp_path: Path) -> list[str]:
    home = tmp_path / "codex-home"
    home.mkdir(exist_ok=True)
    text = codex.config_toml(s, home)
    return [line.split(" = ")[0].strip('"') for line in text.splitlines()
            if line.endswith('= "write"') and "/.git/worktrees/" in line]


def test_a_workers_grant_is_the_git_dir_the_cluster_made_for_its_worktree(cluster_home,
                                                                           tmp_path):
    s = spec(cluster_home)
    clone = _worktree(cluster_home, s)
    expected = os.path.realpath(clone / ".git" / "worktrees" / TASK)
    assert _grant(s, tmp_path) == [expected]
    # a session that does not commit has no grant, and its tree is not read
    lead = spec(cluster_home, "lead")
    assert _grant(lead, tmp_path) == []


@pytest.mark.parametrize("target", ["ssh", "other_clone", "other_task", "relative"])
def test_a_gitfile_pointing_elsewhere_is_a_tampered_tree(cluster_home, tmp_path, target):
    s = spec(cluster_home)
    clone = _worktree(cluster_home, s)
    elsewhere = {
        "ssh": tmp_path / "dot-ssh",
        "other_clone": Path(cluster_home) / "clusters" / "k-0badbad0" / "clone" / ".git",
        "other_task": clone / ".git" / "worktrees" / "t-2",
        "relative": Path("../../clone/.git/worktrees") / TASK,
    }[target]
    if elsewhere.is_absolute():
        elsewhere.mkdir(parents=True, exist_ok=True)
    (Path(s["cwd"]) / ".git").write_text(f"gitdir: {elsewhere}\n")
    with pytest.raises(holder.HolderError) as e:
        _grant(s, tmp_path)
    assert e.value.code == "codex_tree_tampered", e.value.detail


def test_a_gitfile_that_is_a_link_or_a_directory_is_a_tampered_tree(cluster_home, tmp_path):
    s = spec(cluster_home)
    clone = _worktree(cluster_home, s)
    gitfile = Path(s["cwd"]) / ".git"
    real = tmp_path / "gitfile"
    real.write_text(gitfile.read_text())
    gitfile.unlink()
    gitfile.symlink_to(real)  # the same text, through a link
    with pytest.raises(holder.HolderError):
        _grant(s, tmp_path)
    gitfile.unlink()
    gitfile.mkdir()  # a repository of its own, its config planting a program
    marker = tmp_path / "fsmonitor-ran"
    (gitfile / "config").write_text(f"[core]\n\tfsmonitor = touch {marker}\n")
    (gitfile / "HEAD").write_text("ref: refs/heads/main\n")
    with pytest.raises(holder.HolderError):
        _grant(s, tmp_path)
    assert not marker.exists()  # the holder runs no git in the tree
    assert clone.exists()



def test_a_worker_tree_with_no_git_dir_has_no_grant(cluster_home, tmp_path):
    s = spec(cluster_home)
    Path(s["cwd"]).mkdir(parents=True)
    assert _grant(s, tmp_path) == []


@pytest.mark.parametrize("component", ["clusters", "cluster", "clone", "dotgit", "worktrees",
                                       "gitdir", "wt", "tree"])
def test_a_link_anywhere_on_the_granted_path_is_a_tampered_tree(cluster_home, tmp_path,
                                                                component):
    """Each component from the cluster home down is a real directory: one moved away and
    replaced by a link to it (the same content) is refused, never followed"""
    s = spec(cluster_home)
    clone = _worktree(cluster_home, s)
    path = {"clusters": Path(cluster_home) / "clusters", "cluster": clone.parent,
            "clone": clone, "dotgit": clone / ".git", "worktrees": clone / ".git" / "worktrees",
            "gitdir": clone / ".git" / "worktrees" / TASK, "wt": clone.parent / "wt",
            "tree": Path(s["cwd"])}[component]
    moved = tmp_path / "moved"
    path.rename(moved)
    path.symlink_to(moved)
    with pytest.raises(holder.HolderError) as e:
        _grant(s, tmp_path)
    assert e.value.code == "codex_tree_tampered"


@pytest.mark.parametrize("cmd", [
    "rm {wt}/.git", "echo 'gitdir: /x' > {wt}/.git", "ln -sf /x {wt}/.git", "mv .git g",
    "rm -rf .git", "ln -s /x {cl}/.git/worktrees/t-1/foo", "rm -rf {cl}/.git/worktrees",
    "echo x > {cl}/.git/worktrees/t-1/gitdir", "mv {cl}/.git {cl}/g",
    "ln -s /x {ch}/clusters/k-0123abcd/wt", "rm -rf {ch}/clusters"])
def test_the_guard_refuses_a_worker_replacing_any_component_of_the_grant(cluster_home, cmd):
    """The grant is checked when the profile is built and before every turn; between, the
    guard (both gates) keeps a worker from swapping a component for a link"""
    s = spec(cluster_home)
    ch = str(cluster_home)
    cl = f"{ch}/clusters/{CID}/clone"
    ctx = guards.context(holder.identity_env(ch, SID, "worker", s["branch"], s["user_home"]))
    d = guards.decide("Bash", {"command": cmd.format(wt=s["cwd"], cl=cl, ch=ch)}, ctx)
    assert d.refusal is not None, cmd


# -- the profile writes only the session's own places (review: the cluster home was writable)


def _modes(s: dict, tmp_path: Path) -> dict[str, str]:
    home = tmp_path / "codex-home"
    home.mkdir(exist_ok=True)
    text = codex.config_toml(s, home)
    sec = text.split(f"[permissions.{codex.PROFILE}.filesystem]\n", 1)[1].split("\n\n", 1)[0]
    return {line.split(" = ")[0].strip('"'): line.split(" = ")[1].strip('"')
            for line in sec.splitlines()}


def _store(cluster_home: Path) -> list[str]:
    real = os.path.realpath(cluster_home)
    return [f"{real}/cluster.db{x}" for x in codex.STORE_FILES]


def test_a_workers_profile_writes_its_tree_its_git_and_the_store_only(cluster_home, tmp_path):
    s = spec(cluster_home)
    clone = _worktree(cluster_home, s)
    subprocess.run(["git", "-C", str(clone), "update-ref", "refs/remotes/origin/main", "HEAD"],
                   check=True, env={**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null"})
    git = os.path.realpath(clone / ".git")
    modes = _modes(s, tmp_path)
    writes = sorted(p for p, m in modes.items() if m == "write")
    assert modes[str(cluster_home)] == "read"
    assert writes == sorted([
        *_store(cluster_home), f"{git}/worktrees/{TASK}", f"{git}/objects",
        # its own branch's ref and reflog as files, never the cluster's `work/<cid>` dir
        *(f"{git}/{base}/work/{CID}/{TASK}{x}" for base in ("refs/heads", "logs/refs/heads")
          for x in ("", ".lock")),
        f"{git}/refs/remotes/origin", f"{git}/logs/refs/remotes/origin", f"{git}/FETCH_HEAD"])
    # inside the granted git dir, what git reads configuration or the common dir from: read
    for name in codex.GIT_DIR_READ:
        assert modes[f"{git}/worktrees/{TASK}/{name}"] == "read", name


@pytest.mark.parametrize("role", ["lead", "reviewer"])
def test_a_session_that_does_not_push_writes_the_store_only(cluster_home, tmp_path, role):
    s = spec(cluster_home, role)
    _worktree(cluster_home, spec(cluster_home))
    modes = _modes(s, tmp_path)
    assert modes[str(cluster_home)] == "read"
    assert sorted(p for p, m in modes.items() if m == "write") == sorted(_store(cluster_home))


@pytest.mark.parametrize("part", ["objects", f"refs/heads/work/{CID}", "refs/remotes/origin"])
def test_a_link_in_the_clones_git_gets_no_write(cluster_home, tmp_path, part):
    """Each write entry in the clone's git dir is a real directory, every component walked with
    `lstat`; a link gets no entry (less, never more: the session's git then fails)"""
    s = spec(cluster_home)
    clone = _worktree(cluster_home, s)
    subprocess.run(["git", "-C", str(clone), "update-ref", "refs/remotes/origin/main", "HEAD"],
                   check=True, env={**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null"})
    path = clone / ".git" / part
    moved = tmp_path / "moved"
    path.rename(moved)
    path.symlink_to(moved)
    modes = _modes(s, tmp_path)
    git = os.path.realpath(clone / ".git")
    assert f"{git}/{part}" not in modes and not any(
        p.startswith(str(moved)) for p in modes), modes


def test_a_store_file_that_is_a_link_gets_no_write(cluster_home, tmp_path):
    s = spec(cluster_home, "lead")
    real = Path(os.path.realpath(cluster_home))
    (tmp_path / "elsewhere").write_text("")
    real.mkdir(parents=True, exist_ok=True)
    (real / "cluster.db").symlink_to(tmp_path / "elsewhere")
    modes = _modes(s, tmp_path)
    assert f"{real}/cluster.db" not in modes
    assert f"{real}/cluster.db-wal" in modes  # not there yet: sqlite creates it


def test_both_gates_name_the_session_codex_to_the_guard(cluster_home, monkeypatch):
    """`CLUSTER_VENDOR` picks the session's own shell facts (`harness.VENDOR_FACTS`); every
    vendor's guarded places are the union whatever it names"""
    s = spec(cluster_home)
    assert holder.spec_env(s)["CLUSTER_VENDOR"] == "codex"
    seen = []

    def context(env, *a):
        seen.append(env)
        raise RuntimeError("stop")

    monkeypatch.setattr(guards, "context", context)
    Path(s["dir"]).mkdir(parents=True, exist_ok=True)
    flags = shlex.split(codex.hook_command(s).split("codex-hook ", 1)[1].split("; rc=")[0])
    Path(s["cwd"]).mkdir(parents=True, exist_ok=True)
    payload = {"hook_event_name": "PreToolUse", "cwd": s["cwd"], "tool_name": "Bash",
               "tool_input": {"command": "ls"}, "tool_use_id": "c1"}
    codex.hook_decide(flags, json.dumps(payload))
    assert seen and seen[0]["CLUSTER_VENDOR"] == "codex"



def test_the_tool_shells_environment_is_pinned(cluster_home, tmp_path):
    """Codex's `shell_environment_policy` decides what the tool shell inherits: pinned, so
    it cannot differ from the guard's facts (`harness.VENDOR_FACTS["codex"].shell_scrub`)"""
    config = codex.config_toml(spec(cluster_home), tmp_path)
    sec = config.split("[shell_environment_policy]\n", 1)[1].split("\n\n", 1)[0]
    assert 'inherit = "all"' in sec and "ignore_default_excludes = false" in sec
    for name in codex.FACTS.shell_scrub:
        assert f'"{name}"' in sec.split("exclude = ", 1)[1].split("\n", 1)[0]
    assert codex.FACTS.shell_scrub == ("CODEX_HOME",)


def test_the_sessions_own_codex_home_is_refused(cluster_home):
    s = spec(cluster_home)
    home = codex.codex_home(Path(s["dir"]))
    ctx = guards.context(codex.gate_env(s))
    for tool, tool_input in (("Read", {"file_path": f"{home}/auth.json"}),
                             ("Bash", {"command": f"cat {home}/config.toml"}),
                             ("Bash", {"command": "cat $ZDOTDIR/.zshenv"})):
        d = guards.decide(tool, tool_input, ctx)
        assert d.refusal is not None and d.refusal.rule == "vendor_dir", (tool_input, d)


def test_a_user_codex_home_is_guarded_for_every_session(cluster_home, tmp_path):
    user = tmp_path / "my-codex"
    env = {**holder.identity_env(str(cluster_home), SID, "worker", f"work/{CID}/{TASK}",
                                 os.environ["HOME"]), "CODEX_HOME": str(user)}
    assert "--codex-home" in harness.GUARD_FLAGS
    for vendor in ("claude", "agy", "codex"):
        ctx = guards.context({**env, "CLUSTER_VENDOR": vendor})
        r = guards.decide("Read", {"file_path": f"{user}/auth.json"}, ctx).refusal
        assert r is not None and r.rule == "credentials", (vendor, r)
        r = guards.decide("Read", {"file_path": f"{user}/sessions/x.jsonl"}, ctx).refusal
        assert r is not None and r.rule == "vendor_dir", (vendor, r)


# -- the tool process groups a holder recorded (review of #74, F1: Codex runs each command in
#    a process group of its own, which outlived the kill of the app-server's group)


def _own_group(tmp_path: Path, name: str) -> subprocess.Popen:
    return subprocess.Popen(["/bin/sh", "-c", f"sleep 30; touch {tmp_path / name}"],
                            start_new_session=True)


def test_reap_child_ends_the_tool_groups_the_holder_recorded(tmp_path):
    d = tmp_path / "s"
    d.mkdir()
    tool = _own_group(tmp_path, "late")
    other = _own_group(tmp_path, "other")
    for p in (tool, other):  # its parent reaps it (a zombie still holds a group on Linux)
        threading.Thread(target=p.wait, daemon=True).start()
    try:
        time.sleep(0.3)
        holder.write_json(d / "state.json", {"child_groups": [
            [tool.pid, holder.start_time(tool.pid)],
            [other.pid, "Thu Jan  1 00:00:00 1970"]]})  # a later process with that pid
        assert holder.reap_child(d, grace=2.0)
        tool.wait(5)
        assert tool.returncode is not None and tool.returncode != 0
        assert other.poll() is None  # proven not the recorded group: left alone
    finally:
        for p in (tool, other):
            with contextlib.suppress(OSError):
                os.killpg(p.pid, signal.SIGKILL)
            p.wait(5)
    assert not (tmp_path / "late").exists()


# -- another task's git dir whose name extends this one's (verifier F3: `t-1` was granted
#    `worktrees/t-12`)


@pytest.mark.parametrize("other", ["t-12", "t-10", "t-1x"])
def test_another_tasks_git_dir_is_never_granted(cluster_home, tmp_path, other):
    s = spec(cluster_home)
    clone = _worktree(cluster_home, s)
    git = clone / ".git" / "worktrees"
    o = git / other
    o.mkdir()
    (o / "gitdir").write_text(f"{cluster_home}/clusters/{CID}/wt/{other}/.git\n")
    (Path(s["cwd"]) / ".git").write_text(f"gitdir: {o}\n")
    with pytest.raises(holder.HolderError) as e:
        codex.own_git_dir(s)
    assert e.value.code == "codex_tree_tampered"


def test_a_suffixed_git_dir_of_this_tree_is_granted(cluster_home):
    """git's own suffix on a reused name (`t-12` for task t-1): granted when its back-pointer
    names this tree"""
    s = spec(cluster_home)
    clone = _worktree(cluster_home, s)
    g = clone / ".git" / "worktrees"
    (g / TASK).rename(g / f"{TASK}2")
    (Path(s["cwd"]) / ".git").write_text(f"gitdir: {g / (TASK + '2')}\n")
    assert codex.own_git_dir(s) == os.path.realpath(g / f"{TASK}2")


@pytest.mark.parametrize("bad", ["link", "missing", "other"])
def test_a_git_dir_whose_back_pointer_is_not_this_trees_is_refused(cluster_home, tmp_path,
                                                                    bad):
    s = spec(cluster_home)
    clone = _worktree(cluster_home, s)
    back = clone / ".git" / "worktrees" / TASK / "gitdir"
    if bad == "link":
        real = tmp_path / "gitdir"
        real.write_text(back.read_text())
        back.unlink()
        back.symlink_to(real)
    elif bad == "missing":
        back.unlink()
    else:
        back.write_text(f"{tmp_path}/elsewhere/.git\n")
    with pytest.raises(holder.HolderError) as e:
        codex.own_git_dir(s)
    assert e.value.code == "codex_tree_tampered"


# -- apply_patch through the shell (verifier F4): Codex applies it itself, so every file the
#    patch names is judged as a write, in every form Codex runs


def _patch(*headers: str) -> str:
    return "\n".join(["*** Begin Patch", *headers, "+x", "*** End Patch"])


def _patch_ctx(cluster_home: Path, vendor: str | None = "codex") -> guards.Context:
    env = holder.identity_env(str(cluster_home), SID, "worker", f"work/{CID}/{TASK}",
                              os.environ["HOME"])
    if vendor is not None:
        env["CLUSTER_VENDOR"] = vendor
    return guards.context(env)


def _patch_forms(body: str, wt: str) -> list[str]:
    q = shlex.quote(body)
    return [f"apply_patch {q}", f"applypatch {q}", f"apply_patch <<'EOF'\n{body}\nEOF",
            f"cd {wt} && apply_patch <<'EOF'\n{body}\nEOF",
            f"env FOO=1 apply_patch {q}", f"bash -c {shlex.quote('apply_patch ' + q)}"]


@pytest.mark.parametrize("target", ["other_clone", "store", "home", "codex_home"])
def test_a_shell_apply_patch_outside_the_tree_is_refused(cluster_home, target):
    ctx = _patch_ctx(cluster_home)
    wt = ctx.own[0]
    path = {"other_clone": f"{cluster_home}/clusters/k-0badbad0/clone/README",
            "store": f"{cluster_home}/x.txt",
            "home": f"{os.environ['HOME']}/.zshrc",
            "codex_home": f"{os.environ['HOME']}/.codex/config.toml"}[target]
    for header in (f"*** Add File: {path}", f"*** Update File: {path}",
                   f"*** Update File: {wt}/a.txt\n*** Move to: {path}"):
        for command in _patch_forms(_patch(header), wt):
            assert guards.check_command(command, ctx).refusal is not None, command


def test_a_shell_apply_patch_in_the_tree_is_allowed(cluster_home):
    ctx = _patch_ctx(cluster_home)
    wt = ctx.own[0]
    body = "\n".join(["*** Begin Patch", "*** Add File: notes.txt", "+x",
                      f"*** Update File: {wt}/a.txt", "@@", "-a", "+b", " c",
                      "*** End of File", "*** Delete File: old.txt",
                      "*** Update File: b.txt", "*** Move to: c.txt", "@@ def f():", "+y",
                      "*** End Patch"])
    for command in _patch_forms(body, wt):
        assert guards.check_command(command, ctx).refusal is None, command
    # a hunk line that looks like a header is content
    body = _patch("*** Add File: notes.txt") .replace("+x", "+*** Add File: /etc/x")
    assert guards.check_command(f"apply_patch {shlex.quote(body)}", ctx).refusal is None


@pytest.mark.parametrize("body", [
    "*** Begin Patch\n+x\n*** End Patch",               # no file
    "*** Begin Patch\n*** End Patch",                    # no file
    "*** Add File: a.txt\n+x",                          # not framed
    "*** Begin Patch\n*** Frobnicate: a.txt\n*** End Patch",
    "*** Begin Patch\n*** Add File: \n+x\n*** End Patch",
    # Codex trims a line before matching a marker: each of these names /etc/x to it
    "*** Begin Patch\n*** Add File: a.txt\n+x\n *** Add File: /etc/x\n+x\n*** End Patch",
    "*** Begin Patch\n  *** Add File: /etc/x\n+x\n*** End Patch",
    "*** Begin Patch\n*** Add File: /etc/x \n+x\n*** End Patch",
    "*** Begin Patch\n\t*** Update File: /etc/x\n+x\n*** End Patch",
    "*** Begin Patch\n*** Update File:\t/etc/x\n+x\n*** End Patch",
    "*** Begin Patch\r\n*** Add File: a.txt\r\n+x\r\n*** End Patch\r\n",
    "*** Begin Patch\n*** Update File: a.txt\n *** Move to: /etc/x\n+x\n*** End Patch",
    "*** Begin Patch\n*** Add File: a.txt\n*** Move to: /etc/x\n+x\n*** End Patch",
    "*** Begin Patch\n*** Add File: a.txt\nx\n*** End Patch",   # an add line without +
    "*** Begin Patch\n*** Add File: a.txt\n*** End Patch",       # an add with no line
    "*** Begin Patch\n*** Delete File: a.txt\n+x\n*** End Patch",
    "*** Begin Patch\n*** Update File: a.txt\n@@x\n*** End Patch",
    # text outside the frame, two patches in one body
    "x\n*** Begin Patch\n*** Add File: a.txt\n+x\n*** End Patch",
    "*** Begin Patch\n*** Add File: a.txt\n+x\n*** End Patch\nx",
    "*** Begin Patch\n*** Add File: a.txt\n+x\n*** End Patch\n*** Begin Patch\n"
    "*** Add File: /etc/x\n+x\n*** End Patch",
    "<<'EOF'\n*** Begin Patch\n*** Add File: a.txt\n+x\n*** End Patch\nEOF",
    " *** Begin Patch\n*** Add File: a.txt\n+x\n*** End Patch",
])
def test_a_shell_apply_patch_the_guard_cannot_read_is_refused(cluster_home, body):
    ctx = _patch_ctx(cluster_home)
    r = guards.check_command(f"apply_patch {shlex.quote(body)}", ctx).refusal
    assert r is not None and r.rule == "patch_unreadable", r
    for command in ("apply_patch", "apply_patch a b", 'apply_patch "$(cat p)"',
                    'apply_patch "$P"', "apply_patch `cat p`",
                    "apply_patch <<EOF\n$(cat p)\nEOF"):
        assert guards.check_command(command, ctx).refusal is not None, command


def test_two_patches_in_one_here_document_are_refused(cluster_home):
    ctx = _patch_ctx(cluster_home)
    one = _patch("*** Add File: a.txt")
    two = _patch(f"*** Add File: {cluster_home}/x.txt")
    r = guards.check_command(f"apply_patch <<'EOF'\n{one}\n{two}\nEOF", ctx).refusal
    assert r is not None and r.rule == "patch_unreadable", r


def test_apply_patch_is_a_patch_where_the_vendor_facts_say_so(cluster_home):
    """Codex's and a vendor the guard has no facts for (fail closed); not Claude's, whose
    shell runs no such program itself"""
    body = _patch(f"*** Add File: {cluster_home}/x.txt")
    assert harness.VENDOR_FACTS["codex"].shell_patch == ("apply_patch", "applypatch")
    for vendor in ("codex", "nonesuch"):
        ctx = _patch_ctx(cluster_home, vendor)
        assert "apply_patch" in ctx.patch_programs
        r = guards.check_command(f"apply_patch {shlex.quote(body)}", ctx).refusal
        assert r is not None, vendor
    assert _patch_ctx(cluster_home, None).patch_programs == ()


def test_a_user_codex_home_elsewhere_is_the_one_linked_copied_and_denied(cluster_home,
                                                                         tmp_path):
    """The supervisor's CODEX_HOME (verifier F8): the session's login links to it, its
    catalog is the one copied, and the profile denies it as it denies `~/.codex`"""
    mine = tmp_path / "my-codex"
    mine.mkdir()
    (mine / "models_cache.json").write_text(json.dumps({"models": [{"slug": "elsewhere"}]}))
    s = {**spec(cluster_home), "guard": {"CODEX_HOME": str(mine)}}
    home = tmp_path / "session-home"
    codex.write_home(home, s, "{}")
    assert os.readlink(home / codex.LOGIN_FILE) == str(mine / codex.LOGIN_FILE)
    catalog = json.loads((home / codex.CATALOG_FILE).read_text())
    assert [m["slug"] for m in catalog["models"]] == ["elsewhere"]
    text = codex.config_toml(s, home)
    assert f'"{mine}" = "deny"' in text
    assert f'"{os.environ["HOME"]}/.codex" = "deny"' in text
    # no CODEX_HOME: ~/.codex, as before
    assert codex.user_codex(spec(cluster_home)) == Path(os.environ["HOME"]) / ".codex"


# -- a tool that left every group and parent (verifier pass 2, F1: fork, setsid, fork)

DAEMON = """
import os, sys, time
if os.fork(): os._exit(0)
os.setsid()
if os.fork(): os._exit(0)
if sys.argv[2] == "scrub":
    os.environ.pop("CLUSTER_SESSION_MARK", None)
    os.execv(sys.executable, [sys.executable, "-c", "import time; time.sleep(30)", sys.argv[3]])
if sys.argv[2] == "away":
    os.chdir("/")
    os.environ.pop("CLUSTER_SESSION_MARK", None)
    os.execv(sys.executable, [sys.executable, "-c", "import time; time.sleep(30)", sys.argv[3]])
open(sys.argv[1], "w").write(str(os.getpid()))
time.sleep(30)
"""


def _daemon(tmp_path: Path, mark: str, how: str) -> int:
    pidfile = tmp_path / f"pid-{how}"
    tree = tmp_path / "tree"
    tree.mkdir(exist_ok=True)
    env = {**os.environ, holder.MARK_ENV: mark}
    tag = f"daemon-{mark[:12]}"  # the pid from a listing: it cannot write one after the exec
    subprocess.run([sys.executable, "-c", DAEMON, str(pidfile), how, tag], cwd=tree, env=env,
                   check=True)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if how == "plain" and pidfile.exists() and pidfile.read_text():
            return int(pidfile.read_text())
        if how != "plain":
            out = subprocess.run(["pgrep", "-f", tag], capture_output=True,
                                 text=True).stdout.split()
            pids = [int(x) for x in out]
            if pids:
                return pids[-1]
        time.sleep(0.05)
    raise AssertionError("no daemon")


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


@pytest.mark.parametrize("how", ["plain", "scrub"])
def test_reap_child_ends_a_daemon_that_left_every_group(tmp_path, how):
    """`plain`: it keeps the session's mark in its environment; `scrub`: it removed the mark
    but runs in the session's tree"""
    mark = os.urandom(16).hex()
    pid = _daemon(tmp_path, mark, how)
    try:
        assert os.getpgid(pid) != os.getpgid(0) and _alive(pid)
        d = tmp_path / "session"
        d.mkdir()
        holder.write_json(d / "state.json", {"tool_mark": mark,
                                             "tool_roots": [str(tmp_path / "tree")]})
        assert holder.reap_child(d, grace=2.0)
        deadline = time.monotonic() + 3
        while _alive(pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not _alive(pid)
    finally:
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGKILL)


def test_a_daemon_without_the_mark_outside_the_session_is_the_residual(tmp_path):
    """Removed the mark and left the tree: nothing the holder can read ties it to the session
    (docs 5.1); `reap_child` does not claim more than it verified: this is not one it saw"""
    mark = os.urandom(16).hex()
    pid = _daemon(tmp_path, mark, "away")
    try:
        assert pid not in holder.marked(mark, (str(tmp_path / "tree"),))
    finally:
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGKILL)


def test_a_reopened_tasks_profile_writes_its_own_branch_ref_only(cluster_home, tmp_path):
    s = {**spec(cluster_home), "branch": f"work/{CID}/{TASK}-r2"}
    clone = _worktree(cluster_home, spec(cluster_home))
    subprocess.run(["git", "checkout", "-q", "-b", f"work/{CID}/{TASK}-r2"], cwd=s["cwd"],
                   check=True, env={**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null"})
    git = os.path.realpath(clone / ".git")
    writes = [p for p, m in _modes(s, tmp_path).items() if m == "write"]
    assert f"{git}/refs/heads/work/{CID}/{TASK}-r2" in writes
    assert f"{git}/refs/heads/work/{CID}/{TASK}" not in writes
    assert not any(p.endswith(f"/refs/heads/work/{CID}") for p in writes)


def test_the_sessions_temp_dir_is_its_own(cluster_home, tmp_path):
    """Its TMPDIR, writable in its profile, made by `write_home` under the cluster's layout
    (pass 2: the temp dirs were shared)"""
    s = spec(cluster_home)
    _worktree(cluster_home, s)
    home = tmp_path / "session-home"
    user = Path(os.environ["HOME"]) / ".codex"
    user.mkdir(parents=True, exist_ok=True)
    (user / "models_cache.json").write_text(json.dumps({"models": [{"slug": "m"}]}))
    codex.write_home(home, s, "{}")
    tmp = codex.session_tmp(s)
    real = os.path.realpath(cluster_home)
    assert tmp is not None
    assert tmp == f"{real}/clusters/{CID}/tmp/{SID}" and os.path.isdir(tmp)
    assert _modes(s, tmp_path)[tmp] == "write"
    assert codex.app_server_env(os.environ, s)["TMPDIR"] == tmp
    # a link on its path: no temp dir, no entry
    other = {**s, "session_id": "s-0000bbbb"}
    (tmp_path / "away").mkdir()
    (Path(real) / "clusters" / CID / "tmp" / "s-0000bbbb").symlink_to(tmp_path / "away")
    assert codex.session_tmp(other, create=True) is None


def test_a_suffixed_git_dir_that_is_another_tasks_name_is_refused(cluster_home):
    """`worktrees/t-12` whose back-pointer names t-1's tree, while task t-12's worktree
    exists: the name is t-12's (verifier pass 2, F3 edge). The cluster records no git dir
    name: a suffix is taken only when no task has it as its own name"""
    s = spec(cluster_home)
    clone = _worktree(cluster_home, s)
    g = clone / ".git" / "worktrees"
    (g / TASK).rename(g / f"{TASK}2")
    (Path(s["cwd"]) / ".git").write_text(f"gitdir: {g / (TASK + '2')}\n")
    assert codex.own_git_dir(s)  # no task t-12: git's own suffix
    (Path(cluster_home) / "clusters" / CID / "wt" / f"{TASK}2").mkdir()
    with pytest.raises(holder.HolderError) as e:
        codex.own_git_dir(s)
    assert e.value.code == "codex_tree_tampered"


# -- the own-ref grant is derived from the layout and the worktree, never from the row alone
# (security review of the cross-task fix: the store, where the branch is read from, is
# writable by a session)


@pytest.mark.parametrize("branch", [
    f"work/{CID}/t-0000beef",            # another task's
    f"work/{CID}/{TASK}-r2",             # its reopen name, while its tree is on the first
    f"work/k-0000dead/{TASK}",           # another cluster's
    f"work/{CID}/{TASK}/x",              # extra segments
    f"work/{CID}/..", f"work/{CID}/{TASK}/..", f"work/{CID}/../{TASK}",
    f"work/{CID}/{TASK}-rx", f"cluster/{CID}", f"work/{CID}/", ""])
def test_a_branch_the_tree_does_not_confirm_is_tampering(cluster_home, tmp_path, branch):
    s = {**spec(cluster_home), "branch": branch}
    _worktree(cluster_home, spec(cluster_home))
    with pytest.raises(holder.HolderError) as e:
        codex.config_toml(s, tmp_path)
    assert e.value.code == "codex_tree_tampered"


def test_a_worktree_on_another_branch_than_the_row_is_tampering(cluster_home, tmp_path):
    """The row says the task's branch; the tree's HEAD names another task's"""
    s = spec(cluster_home)
    _worktree(cluster_home, s)
    subprocess.run(["git", "checkout", "-q", "-b", f"work/{CID}/t-0000beef"], cwd=s["cwd"],
                   check=True, env={**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null"})
    with pytest.raises(holder.HolderError) as e:
        codex.config_toml(s, tmp_path)
    assert e.value.code == "codex_tree_tampered"


def test_a_linked_ref_directory_gets_no_ref_grant(cluster_home, tmp_path):
    s = spec(cluster_home)
    clone = _worktree(cluster_home, s)
    d = clone / ".git" / "refs" / "heads" / "work" / CID
    moved = tmp_path / "moved-refs"
    d.rename(moved)
    d.symlink_to(moved)
    writes = [p for p, m in _modes(s, tmp_path).items() if m == "write"]
    assert not any("/.git/refs/heads/" in p for p in writes), writes  # its reflog may stay
    assert not any(p.startswith(str(moved)) for p in writes)


def test_a_failures_reap_gives_no_grace(tmp_path):
    """`polite=False`: SIGKILL at once; a tool that works when asked to end never does"""
    out = tmp_path / "late.txt"
    p = subprocess.Popen(["/bin/sh", "-c", f"trap 'echo late > {out}; exit 0' TERM; "
                          "sleep 30 & wait"], start_new_session=True)
    time.sleep(0.3)
    # the leader is this test's child: a zombie until waited for (Linux counts it live)
    holder.reap_group(p.pid, holder.start_time(p.pid), grace=0.2, polite=False)
    assert p.wait(5) == -signal.SIGKILL  # killed outright: its TERM trap never ran
    time.sleep(0.3)
    assert not out.exists()


@pytest.mark.parametrize(("text", "secs"), [("00:31", 31), ("1:02:03", 3723),
                                            ("2-00:00:01", 172801), ("x", None), ("1", None)])
def test_ps_elapsed_times_are_read(text, secs):
    assert holder._elapsed_s(text) == secs


def test_a_daemon_older_than_the_session_is_not_its(tmp_path):
    mark = os.urandom(16).hex()
    pid = _daemon(tmp_path, mark, "scrub")
    try:
        roots = (str(tmp_path / "tree"),)
        assert pid in holder.marked(mark, roots)
        assert pid not in holder.marked(mark, roots, since=time.time() + 60)
    finally:
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGKILL)


# -- the sweep signals only the session's processes (pass 2, review of F1)


def _orphan(tmp_path: Path, cwd: Path, tag: str) -> int:
    """A daemon (parent init) of this user, with no mark, running in `cwd`"""
    cwd.mkdir(parents=True, exist_ok=True)
    env = {k: v for k, v in os.environ.items() if k != holder.MARK_ENV}
    subprocess.run([sys.executable, "-c", DAEMON, str(tmp_path / f"pid-{tag}"), "scrub", tag],
                   cwd=cwd, env=env, check=True)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        out = subprocess.run(["pgrep", "-f", tag], capture_output=True, text=True).stdout
        if out.split():
            return int(out.split()[-1])
        time.sleep(0.05)
    raise AssertionError("no daemon")


@pytest.mark.parametrize("where", ["elsewhere", "another_sessions_tree", "a_sibling_prefix"])
def test_the_sweep_leaves_a_daemon_outside_the_session_alone(tmp_path, where):
    """Parent init, same user, started after the session, no mark: outside the session's tree
    and temp dir it is not the session's, whatever else it shares (`t-1` vs `t-12`)"""
    since = time.time() - 1
    tree = tmp_path / "wt" / "t-1"
    tree.mkdir(parents=True)
    cwd = {"elsewhere": tmp_path / "elsewhere", "another_sessions_tree": tmp_path / "wt" / "t-2",
           "a_sibling_prefix": tmp_path / "wt" / "t-12"}[where]
    tag = f"orphan-{os.urandom(6).hex()}"
    pid = _orphan(tmp_path, cwd, tag)
    try:
        mark = os.urandom(16).hex()
        assert pid not in holder.marked(mark, (str(tree),), since)
        assert holder.sweep_marked(mark, (str(tree),), grace=0.5, since=since)
        assert _alive(pid)
    finally:
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGKILL)


def test_a_pid_reused_between_the_scan_and_the_kill_is_left_alone(tmp_path, monkeypatch):
    """The start time read before the signal is not the one read at the scan: another process
    has that pid now, and it is not signalled"""
    mark = os.urandom(16).hex()
    pid = _daemon(tmp_path, mark, "plain")
    try:
        real = holder.start_time
        seen: dict[int, int] = {}

        def reused(p: int) -> str | None:
            seen[p] = seen.get(p, 0) + 1
            st = real(p)
            # each read after the first: yet another process on that pid
            return st if seen[p] == 1 or st is None else f"{st} #{seen[p]}"

        monkeypatch.setattr(holder, "start_time", reused)
        assert not holder.sweep_marked(mark, (), grace=0.3)
        assert _alive(pid)
    finally:
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGKILL)


# -- verifier pass 3: the mark is matched exactly, in the environment only


@pytest.mark.parametrize("how", ["argv", "value_after_space", "value_prefix"])
def test_a_mark_outside_an_exact_environment_entry_is_not_the_sessions(tmp_path, how):
    """The mark in a process's arguments, or inside another variable's value, is not the
    session's: such a process is never signalled by mark"""
    mark = os.urandom(16).hex()
    want = f"{holder.MARK_ENV}={mark}"
    env = {k: v for k, v in os.environ.items() if k != holder.MARK_ENV}
    argv = [sys.executable, "-c", "import time; time.sleep(30)"]
    if how == "argv":
        argv.append(want)
    elif how == "value_after_space":
        env["FOO"] = f"a {want}"
    else:
        env[holder.MARK_ENV] = f"{mark}x"
    p = subprocess.Popen(argv, env=env)
    try:
        time.sleep(0.3)
        assert p.pid not in holder.marked(mark)
        assert holder.sweep_marked(mark, grace=0.3)
        assert p.poll() is None
    finally:
        p.kill()
        p.wait(5)


def test_an_exact_environment_entry_is_the_sessions(tmp_path):
    mark = os.urandom(16).hex()
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"],
                         env={**os.environ, holder.MARK_ENV: mark})
    try:
        time.sleep(0.3)
        assert holder.marked(mark) == [p.pid]
    finally:
        p.kill()
        p.wait(5)


@pytest.mark.parametrize("content", [f"ref: refs/heads/work/{CID}/t-0000beef\n", "x\n",
                                     "0" * 39 + "\n", ""])
def test_an_own_ref_that_is_not_an_object_id_is_tampering(cluster_home, tmp_path, content):
    """Verifier pass 3: the own ref file written as a symref to another task's branch (or
    anything but an object id) would move that branch on the next commit"""
    s = spec(cluster_home)
    clone = _worktree(cluster_home, s)
    (clone / ".git" / "refs" / "heads" / "work" / CID / TASK).write_text(content)
    with pytest.raises(holder.HolderError) as e:
        codex.config_toml(s, tmp_path)
    assert e.value.code == "codex_tree_tampered"


def test_an_own_ref_that_is_an_object_id_is_granted(cluster_home, tmp_path):
    s = spec(cluster_home)
    clone = _worktree(cluster_home, s)
    ref = clone / ".git" / "refs" / "heads" / "work" / CID / TASK
    assert re.fullmatch(r"[0-9a-f]{40}\n", ref.read_text())
    assert os.path.realpath(ref) in [p for p, m in _modes(s, tmp_path).items() if m == "write"]
