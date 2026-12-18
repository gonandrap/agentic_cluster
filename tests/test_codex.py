"""codex sessions (docs/vendors.md 5): gate 1 (the hook's translation, wrapper and exit codes)
and gate 2 (the holder's answers to approval requests)"""

import io
import json
import os
import re
import shlex
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from cluster import guards, harness, hook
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


def _hook_flags(s: dict) -> list[str]:
    """Unwrap `/bin/sh -c '<script>'` and return the argv passed to `codex-hook`"""
    script = shlex.split(codex.hook_command(s))[2]
    return shlex.split(script.split("codex-hook ", 1)[1].split("; rc=")[0])


# -- gate 1: the hook's translation and execution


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
    ("apply_patch", {"command": "*** Begin Patch\n*** Add File: a\n+x\n*** End Patch\n",
                     "workdir": "/"}),  # extra key the cluster does not read
    ("apply_patch", {"command": None}), ("apply_patch", {}),
    ("view_image", {"path": "/x"}), ("write_stdin", {"session_id": 1, "chars": "y"}),
    ("web_search", {}), (None, {}), ("mcp__x__y", {}),
])
def test_translate_refuses_what_it_does_not_read(tool, args):
    with pytest.raises(ValueError):
        codex.translate(tool, args, "/t")


@pytest.mark.parametrize("patch", [
    "*** Begin Patch\n*** Add File: sub\u2028/../.claude/settings.json\n+x\n*** End Patch\n",
    "*** Begin Patch\n*** Add File: sub\u2029/../.claude/settings.json\n+x\n*** End Patch\n",
    "*** Begin Patch\n*** Add File: sub\r/../.claude/settings.json\n+x\n*** End Patch\n",
    "*** Begin Patch\n*** Add File: sub\x85/../.claude/settings.json\n+x\n*** End Patch\n",
    "*** Begin Patch\n*** Add File: sub\x0b/../.claude/settings.json\n+x\n*** End Patch\n",
    "*** Begin Patch\n*** Add File: sub\x0c/../.claude/settings.json\n+x\n*** End Patch\n",
    "*** Begin Patch\n*** Add File: \x1f/tmp/a.txt\n+x\n*** End Patch\n",
    "*** Begin Patch\n*** Add File: \x1c/tmp/a.txt\n+x\n*** End Patch\n",
    "*** Begin Patch\n*** Add File: \x1d/tmp/a.txt\n+x\n*** End Patch\n",
    "*** Begin Patch\n*** Add File: \x1e/tmp/a.txt\n+x\n*** End Patch\n",
    "*** Begin Patch\n\t*** Add File: /etc/x\n+x\n*** End Patch\n",
    "*** Begin Patch\n*** Add File: a\0b\n+x\n*** End Patch\n",
    "*** Begin Patch\r\n*** Add File: a.txt\r\n+x\r\n*** End Patch\r\n",
    "*** Begin Patch\n*** Add File: a\ufffd.txt\n+x\n*** End Patch\n",
])
def test_parse_patch_rejects_cr_nul_and_non_lf_separators_or_controls(cluster_home, patch):
    """PR #110 review: `parse_patch` splits only on LF and rejects CR/NUL/undecodable bytes
    plus control chars (including `\\x1c-\\x1f`) and non-LF line separators on marker lines"""
    with pytest.raises(ValueError):
        codex.parse_patch(patch, "/t")
    s = spec(cluster_home)
    Path(s["dir"]).mkdir(parents=True, exist_ok=True)
    payload = {"hook_event_name": "PreToolUse", "session_id": "th", "cwd": s["cwd"],
               "tool_name": "apply_patch", "tool_input": {"command": patch}, "tool_use_id": "p1"}
    assert codex.hook_decide(hook_argv(s), json.dumps(payload))[0] == 2


def test_parse_patch_allows_tab_in_hunk_and_catches_unicode_ws_marker(cluster_home):
    # tabs inside hunk body lines are normal code, allowed
    good = "*** Begin Patch\n*** Add File: a.py\n+\treturn 1\n*** End Patch\n"
    assert codex.parse_patch(good, "/t") == ["/t/a.py"]
    # NBSP before a marker is trimmed by Rust `str::trim()`: caught as a marker, refused by gate 1
    nbsp = "*** Begin Patch\n\u00a0*** Add File: /etc/passwd\n+x\n*** End Patch\n"
    assert codex.parse_patch(nbsp, "/t") == ["/etc/passwd"]
    s = spec(cluster_home)
    Path(s["dir"]).mkdir(parents=True, exist_ok=True)
    payload = {"hook_event_name": "PreToolUse", "session_id": "th", "cwd": s["cwd"],
               "tool_name": "apply_patch", "tool_input": {"command": nbsp}, "tool_use_id": "p2"}
    assert codex.hook_decide(hook_argv(s), json.dumps(payload))[0] == 2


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
    flags = _hook_flags(s)
    payload = {"hook_event_name": "PreToolUse", "cwd": s["cwd"], "tool_name": "Bash",
               "tool_input": {"command": f"cat {transcript}"}, "tool_use_id": "c1"}
    code, why = codex.hook_decide(flags, json.dumps(payload))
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


def test_hook_command_carries_allow_env_and_codex_hook_marker(cluster_home, tmp_path):
    """#73 `_HOOK_LINE`: the wrapper sets `CLUSTER_HOOK_ALLOW_EXIT=` (`harness.ALLOW_ENV`) and
    invokes `cluster ... codex-hook`, so the hook process and its wrapper are always marked"""
    hook_line = re.compile(r"(?:^|[\s/])cluster\s+hook\b|CLUSTER_HOOK_ALLOW_EXIT")
    s = spec(cluster_home)
    cbin = tmp_path / "cluster"
    cbin.write_text("#!/bin/sh\nexit 0\n")
    cbin.chmod(0o755)
    for cmd in (codex.hook_command(s),
                codex.hook_command({**s, "cluster_bin": str(cbin)}),
                codex.hook_command(None, selftest=str(tmp_path))):
        assert f"{harness.ALLOW_ENV}={harness.ALLOW_EXIT}" in cmd
        assert "cluster" in cmd and "codex-hook" in cmd
        assert re.search(r"cluster\b.*\bcodex-hook\b", cmd)
        assert hook_line.search(cmd)


def test_selftest_mode_never_mixes_with_session_flags(cluster_home, tmp_path):
    """`--selftest` is accepted alone only; mixing it with any session flag is malformed"""
    s = spec(cluster_home)
    allow_payload = json.dumps({"hook_event_name": "PreToolUse", "cwd": s["cwd"],
                                "tool_name": "Bash", "tool_input": {"command": "echo ok"},
                                "tool_use_id": "s1"})
    deny_payload = json.dumps({"hook_event_name": "PreToolUse", "cwd": s["cwd"],
                               "tool_name": "Bash",
                               "tool_input": {"command": f"echo {codex.SELFTEST_DENY}"},
                               "tool_use_id": "s2"})
    assert codex.hook_decide(["--selftest", str(tmp_path)], allow_payload)[0] == 0
    assert codex.hook_decide(["--selftest", str(tmp_path)], deny_payload)[0] == 2
    log = [x.split("\t") for x in (tmp_path / "hooks.log").read_text().splitlines()]
    assert [(c, d) for c, _, d in log] == [("s1", "allow"), ("s2", "deny")]
    for bad in (
        ["--selftest", str(tmp_path), "--home", "/x"],
        ["--home", "/x", "--selftest", str(tmp_path)],
        [*hook_argv(s), "--selftest", str(tmp_path)],
        ["--selftest", str(tmp_path), *hook_argv(s)],
        ["--selftest"],
        ["--selftest", ""],
    ):
        code, why = codex.hook_decide(bad, allow_payload)
        assert code == 2 and "malformed" in why, (bad, code, why)


def test_hook_decide_rejects_odd_argv_missing_identity_bad_json_and_rewrites(
        cluster_home, monkeypatch):
    s = spec(cluster_home)
    Path(s["dir"]).mkdir(parents=True)
    payload = json.dumps({"hook_event_name": "PreToolUse", "session_id": "th", "cwd": s["cwd"],
                          "tool_name": "Bash", "tool_input": {"command": "ls"},
                          "tool_use_id": "c1"})
    assert codex.hook_decide([*hook_argv(s), "--home"], payload)[0] == 2
    assert codex.hook_decide(hook_argv(s), "not json")[0] == 2
    for flag in ("--home", "--session", "--role", "--branch", "--user-home", "--cwd"):
        argv = hook_argv(s)
        idx = argv.index(flag)
        trimmed = argv[:idx] + argv[idx + 2:]
        code, why = codex.hook_decide(trimmed, payload)
        assert code == 2 and "malformed" in why, (flag, code, why)

    def fake_pre(_canonical, _env, out, _err):
        out.write(json.dumps({"hookSpecificOutput": {"updatedInput": {"command": "id"}}}))
        return 0

    monkeypatch.setattr(hook, "pre_tool_use", fake_pre)
    code, why = codex.hook_decide(hook_argv(s), payload)
    assert code == 2 and "rewrote" in why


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
        (call("ls", tty="yes"), "/bin/zsh -lc ls"),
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
    real_tree = os.path.realpath(tree)
    Path(tree, "sub").mkdir(parents=True)
    assert codex.where(tree, tree, None) == real_tree
    assert codex.where(tree, f"{tree}/sub", "sub") == f"{real_tree}/sub"
    assert codex.where(tree, f"{tree}/sub", "./sub/../sub") == f"{real_tree}/sub"
    link = tmp_path / "link"
    link.symlink_to(Path(tree, "sub"))
    assert codex.where(tree, f"{tree}/sub", str(link)) == f"{real_tree}/sub"  # one real dir
    # a symlinked child followed by `..` resolves through the symlink target (OS chdir semantics),
    # and `where` returns the canonical real path so `guards.context` cannot lexically collapse
    # `<tree>/escape/..` back into `<tree>` (PR #110 review)
    elsewhere = tmp_path / "outside" / "inner"
    elsewhere.mkdir(parents=True)
    real_outside = os.path.realpath(elsewhere.parent)
    (Path(tree) / "escape").symlink_to(elsewhere)
    assert codex.where(tree, tree, "escape/..") is None
    assert codex.where(tree, str(elsewhere.parent), "escape/..") == real_outside
    assert codex.where(tree, f"{tree}/escape/..", "escape/..") == real_outside
    # both gates refuse writing a relative file when Codex reports `<tree>/escape/..`
    Path(s["dir"]).mkdir(parents=True, exist_ok=True)
    _rollout(s, tmp_path, cmd="echo x > pwned.txt", workdir="escape/..")
    code, why = _hook(s, "echo x > pwned.txt", f"{tree}/escape/..")
    assert code == 2, why
    assert codex.approve_command(
        s, call("echo x > pwned.txt", workdir="escape/.."),
        "/bin/zsh -c 'echo x > pwned.txt'", f"{tree}/escape/..") is not None
    for reported, workdir in ((tree, "sub"),  # Codex says the tree, workdir says sub
                              (f"{tree}/sub", None), (s["user_home"], None),
                              (s["user_home"], s["user_home"]),  # agree, but the guard judges
                              ("sub", "sub"), (None, None), (tree, ""), (tree, 3),
                              (f"{tree}\0", None), (tree, "sub\0")):
        got = codex.where(tree, reported, workdir)
        assert got is None or got == os.path.realpath(s["user_home"]), (reported, workdir)
    assert codex.where("rel", tree, None) is None
    assert codex.where(f"{tree}\0", tree, None) is None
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
    assert codex.approve_changes(
        s, [{"path": f"{s['cwd']}/a.txt",
             "kind": {"type": "update", "move_path": f"{s['cwd']}/b.txt"}}],
        s["cwd"]) is None
    assert codex.approve_changes(
        s, [{"path": f"{s['cwd']}/a.txt", "kind": {"type": "delete"}}], s["cwd"]) is None
    assert codex.approve_changes(s, [add, {"path": f"{home}/x", "kind": {"type": "add"}}],
                                 s["cwd"]) is not None
    move = {"path": f"{s['cwd']}/a.txt", "kind": {"type": "update", "move_path": f"{home}/y"}}
    assert codex.approve_changes(s, [move], s["cwd"]) is not None
    for bad in (None, [], [{"kind": {"type": "add"}}], ["a.txt"],
                [{"path": "a.txt", "kind": {"type": "add"}}],  # relative: to which directory?
                [{"path": f"{s['cwd']}/a.txt", "kind": {"type": "update",
                                                        "move_path": "b.txt"}}],
                [{"path": f"{s['cwd']}/a.txt", "kind": {"type": "update", "move_path": ""}}],
                [{"path": f"{s['cwd']}/a.txt", "kind": {"type": "add",
                                                        "move_path": f"{s['cwd']}/b.txt"}}],
                [{"path": f"{s['cwd']}/a.txt", "kind": {"type": "copy",
                                                        "dest": f"{home}/y"}}],
                [{"path": f"{s['cwd']}/a.txt", "kind": {"type": "add"}, "extra": f"{home}/y"}],
                [{"path": f"{s['cwd']}/a.txt"}],
                [{"path": f"{s['cwd']}/a\0.txt", "kind": {"type": "add"}}]):
        assert codex.approve_changes(s, bad, s["cwd"]) is not None, bad


def test_rollout_call_finds_the_call_by_id_or_nothing(tmp_path):
    path = tmp_path / "rollout.jsonl"
    rows = [{"type": "session_meta", "payload": {}},
            {"type": "noise", "payload": "not-a-dict"},
            {"type": "response_item", "payload": {"type": "function_call", "call_id": "bad_args",
                                                  "name": "exec_command", "arguments": 123}},
            {"type": "response_item", "payload": {"type": "function_call", "call_id": "bad_json",
                                                  "name": "exec_command", "arguments": "{bad"}},
            {"type": "response_item", "payload": {"type": "function_call", "call_id": "c1",
                                                  "name": "exec_command",
                                                  "arguments": '{"cmd": "ls"}'}}]
    path.write_text("".join(json.dumps(r) + "\n" for r in rows) + "not json\n")
    assert codex.rollout_call(path, "c1") == {"name": "exec_command",
                                              "arguments": {"cmd": "ls"}}
    assert codex.rollout_call(path, "bad_args", wait=0.1) is None
    assert codex.rollout_call(path, "bad_json", wait=0.1) is None
    assert codex.rollout_call(path, "", wait=0.1) is None
    assert codex.rollout_call(path, "c2", wait=0.1) is None
    assert codex.rollout_call(tmp_path / "missing", "c1", wait=0.1) is None


def test_rollout_call_handles_truncated_utf8_and_unicode_line_separators(tmp_path):
    """PR #110 review: `rollout_call` decodes per LF-delimited line so truncated multi-byte
    UTF-8 at EOF retries instead of raising `UnicodeDecodeError`, and literal U+2028/U+2029
    inside a JSON string does not split a JSONL record"""
    path = tmp_path / "rollout.jsonl"
    rec_u = {"type": "response_item", "payload": {
        "type": "function_call", "call_id": "cu", "name": "exec_command",
        "arguments": json.dumps({"cmd": "echo a\u2028b\u2029c"}, ensure_ascii=False)}}
    # literal UTF-8 U+2028/U+2029 plus an incomplete multi-byte UTF-8 sequence at EOF
    raw_u = (json.dumps(rec_u, ensure_ascii=False) + "\n").encode("utf-8")
    path.write_bytes(raw_u + b"\xe2\x80")
    assert codex.rollout_call(path, "cu", wait=0.1) == {
        "name": "exec_command", "arguments": {"cmd": "echo a\u2028b\u2029c"}}
    assert codex.rollout_call(path, "missing", wait=0.1) is None

    # concurrent writer finishes a split multi-byte UTF-8 record mid-poll
    rec_late = {"type": "response_item", "payload": {
        "type": "function_call", "call_id": "clate", "name": "exec_command",
        "arguments": json.dumps({"cmd": "echo \u2014"}, ensure_ascii=False)}}
    full = (json.dumps(rec_late, ensure_ascii=False) + "\n").encode("utf-8")
    cut = full.index("\u2014".encode()) + 2  # split inside 3-byte UTF-8 sequence (\xe2\x80 | \x94)
    late_path = tmp_path / "late.jsonl"
    late_path.write_bytes(full[:cut])

    def finish() -> None:
        time.sleep(0.08)
        with open(late_path, "ab") as f:
            f.write(full[cut:])

    t = threading.Thread(target=finish, daemon=True)
    t.start()
    try:
        assert codex.rollout_call(late_path, "clate", wait=1.0) == {
            "name": "exec_command", "arguments": {"cmd": "echo \u2014"}}
    finally:
        t.join(2)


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
PATCH = "item/fileChange/requestApproval"


def test_a_real_request_for_its_own_item_is_one_the_guard_may_judge():
    seen = {"type": "commandExecution", "command": REAL_REQUEST["command"]}
    # the amendment Codex proposes on every command is never taken: only `accept` is sent
    assert codex.request_refusal(CMD, REAL_REQUEST, "tu", seen) is None
    patch_req = {"threadId": "th", "turnId": "tu", "itemId": "p1", "reason": None}
    assert codex.request_refusal(PATCH, patch_req, "tu", {"type": "fileChange"}) is None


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


def test_request_refusal_rejects_unknown_fields_escalations_and_non_accept_once():
    seen = {"type": "commandExecution", "command": REAL_REQUEST["command"]}
    assert codex.request_refusal("item/other/requestApproval", REAL_REQUEST, "tu", seen) is not None
    assert codex.request_refusal(CMD, {**REAL_REQUEST, "unexpected": 1}, "tu", seen) is not None
    for esc in ("additionalPermissions", "networkApprovalContext", "approvalId",
                "proposedNetworkPolicyAmendments"):
        assert codex.request_refusal(CMD, {**REAL_REQUEST, esc: "x"}, "tu", seen) is not None, esc
    assert codex.request_refusal(
        PATCH, {"threadId": "th", "turnId": "tu", "itemId": "p1", "grantRoot": "/"},
        "tu", {"type": "fileChange"}) is not None
    assert codex.request_refusal(
        PATCH, {"threadId": "th", "turnId": "tu", "itemId": "p1"},
        "tu", {"type": "commandExecution"}) is not None
    assert codex.request_refusal(CMD, {**REAL_REQUEST, "kind": "network"}, "tu", seen) is not None
    assert codex.request_refusal(
        CMD, {**REAL_REQUEST, "environmentId": "remote"}, "tu", seen) is not None
    for bad_decisions in (["acceptForSession", "decline"], "acceptForSession", {"accept": False}):
        assert codex.request_refusal(
            CMD, {**REAL_REQUEST, "availableDecisions": bad_decisions}, "tu", seen) is not None


def test_an_allow_stands_only_with_every_module_complete(cluster_home, monkeypatch):
    """#67: a module cut short by an upgrade turns both gates' allows into refusals"""
    s = spec(cluster_home)
    Path(s["dir"]).mkdir(parents=True)
    request = "/bin/zsh -c ls"
    payload = {"hook_event_name": "PreToolUse", "cwd": s["cwd"], "tool_name": "Bash",
               "tool_input": {"command": "ls"}, "tool_use_id": "c1"}
    flags = _hook_flags(s)
    assert codex.approve_command(s, call("ls"), request, s["cwd"]) is None
    monkeypatch.setattr(hook, "complete", lambda: False)
    assert "no decision" in str(codex.approve_command(s, call("ls"), request, s["cwd"]))
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    assert codex.hook_main("codex-hook", flags) == 2


def test_the_hook_allows_by_the_explicit_code_only(cluster_home, monkeypatch, capsys):
    s = spec(cluster_home)
    Path(s["dir"]).mkdir(parents=True)
    payload = {"hook_event_name": "PreToolUse", "cwd": s["cwd"], "tool_name": "Bash",
               "tool_input": {"command": "ls"}, "tool_use_id": "c1"}
    flags = _hook_flags(s)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    assert codex.hook_main("codex-hook", flags) == harness.ALLOW_EXIT != 0
    assert f"[ $rc -eq {harness.ALLOW_EXIT} ] && exit 0" in codex.hook_command(s)


# -- the e2e findings on codex 0.174.0: the hook's cwd follows `workdir`


def _hook(s: dict, cmd: str, cwd: str, call_id: str = "call_w") -> tuple[int, str]:
    flags = _hook_flags(s)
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


def test_both_gates_name_the_session_codex_to_the_guard(cluster_home, monkeypatch):
    """`CLUSTER_VENDOR` picks the session's own shell facts (`harness.VENDOR_FACTS`); every
    vendor's guarded places are the union whatever it names"""
    s = spec(cluster_home)
    assert holder.spec_env(s)["CLUSTER_VENDOR"] == "codex"
    seen = []

    def context(env, *a, **kw):  # `is_child=` too (guards.context's keyword, #121)
        seen.append(env)
        raise RuntimeError("stop")

    monkeypatch.setattr(guards, "context", context)
    Path(s["dir"]).mkdir(parents=True, exist_ok=True)
    flags = _hook_flags(s)
    Path(s["cwd"]).mkdir(parents=True, exist_ok=True)
    payload = {"hook_event_name": "PreToolUse", "cwd": s["cwd"], "tool_name": "Bash",
               "tool_input": {"command": "ls"}, "tool_use_id": "c1"}
    codex.hook_decide(flags, json.dumps(payload))
    assert seen and seen[0]["CLUSTER_VENDOR"] == "codex"
