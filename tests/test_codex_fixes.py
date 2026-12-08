"""Fixes after the phase 2 review and black-box test (F1-F21 of the review round): the Codex hook
translation, the session host's trust boundary and process handling, the fake's strictness.
Portable: no `/proc`, no `/home`"""

import json

import pytest
from test_codex_blackbox import PUSH, P, _pre, hook  # noqa: F401 - `hook` is a fixture

from cluster.vendors import REFUSAL_TOOL, codex

ONE = P("*** Add File: a.txt\n+x")


def _refused_by_patch_rule(calls):
    return calls[-1] == (REFUSAL_TOOL, {"rule": codex.APPLY_PATCH_RULE,
                                        "detail": codex.APPLY_PATCH_HOW})


# -- F2: a shell call is a patch only in the two plain forms; every other apply_patch refuses


@pytest.mark.parametrize("command", [
    f"cd /outside && apply_patch <<'EOF'\n{ONE}\nEOF",
    f"cd .codex && apply_patch <<'EOF'\n{ONE}\nEOF",
    f"(cd /x; apply_patch <<'EOF'\n{ONE}\nEOF\n)",
    f"pushd /x; apply_patch <<'EOF'\n{ONE}\nEOF",
    'apply_patch "$(cat x.patch)"', "apply_patch < x.patch", "cat x.patch | apply_patch",
    'p=$(cat x.patch); apply_patch "$p"', "xargs -0 apply_patch < x.patch",
    "applypatch < x.patch", "env apply_patch x", "/tmp/bin/apply_patch x",
    "Apply_Patch < x.patch", f"echo '{ONE}' > x.patch",
    "echo '  *** begin PATCH' > x.patch",
])
def test_every_other_shell_form_of_apply_patch_is_refused(command):
    for tool, data in (("shell", {"command": ["bash", "-lc", command]}),
                       ("exec_command", {"cmd": command}), ("Bash", {"command": command})):
        assert _refused_by_patch_rule(codex.translate(tool, data, pre=True)), (tool, command)


@pytest.mark.parametrize(("tool", "data", "paths"), [
    ("shell", {"command": ["apply_patch", ONE]}, ["a.txt"]),
    ("shell", {"command": ["applypatch", ONE], "workdir": "/w"}, ["/w/a.txt"]),
    ("shell", {"command": ["bash", "-lc", f"apply_patch <<'EOF'\n{ONE}\nEOF\n"]}, ["a.txt"]),
    ("exec_command", {"cmd": f"applypatch <<'EOF'\n{ONE}\nEOF"}, ["a.txt"]),
])
def test_the_two_plain_forms_are_patches(tool, data, paths):
    calls = codex.translate(tool, data, pre=True)
    assert [c[1]["file_path"] for c in calls] == paths
    assert all(c[0] in ("Write", "Edit") for c in calls)


def test_a_refused_shell_patch_tells_the_model_how(hook):  # noqa: F811
    p = _pre(hook, "shell", {"command": ["bash", "-lc", "cat x.patch | apply_patch"]})
    assert p.returncode == 2
    assert b"apply_patch_shell" in p.stderr and b"plainly" in p.stderr


def test_a_push_before_a_shell_patch_is_still_named(hook):  # noqa: F811
    p = _pre(hook, "shell", {"command": ["bash", "-lc", f"{PUSH}; cat x | apply_patch"]})
    assert p.returncode == 2 and b"push_other_branch" in p.stderr


# -- F3: patch markers read as Codex reads them


@pytest.mark.parametrize("header", ["  *** Add File: /o/x", "\t*** Update File: /o/x",
                                    "*** add file: /o/x", "***Add File:/o/x",
                                    "*** DELETE FILE:   /o/x  ", "   *** Move to: /o/x\r"])
def test_patch_headers_are_matched_trimmed_and_in_any_case(header):
    found = codex.patch_paths({"input": P(f"*** Update File: a\n@@\n-a\n+b\n{header}")})
    assert found is not None and found[-1][1] == "/o/x"


@pytest.mark.parametrize("line", ["*** Add Fiel: /o/x", "*** Remove File: x", "***",
                                  "  *** Rename to: x", "*** Add File:"])
def test_an_unknown_patch_marker_refuses_the_patch(line):
    with pytest.raises(ValueError, match="cannot read"):
        codex.translate("apply_patch", {"input": P(f"*** Add File: a\n+x\n{line}")}, pre=True)


def test_known_markers_and_content_lines_pass():
    text = P("*** Update File: a\n@@\n-x\n+*** not a marker\n*** End of File")
    assert codex.patch_paths(text) == [("update file", "a")]


def test_a_plain_string_patch_input_is_read():
    assert codex.translate("apply_patch", ONE, pre=True) == [("Write", {"file_path": "a.txt"})]


@pytest.mark.parametrize("tool", ["Edit", "Write"])
def test_an_edit_carrying_patch_headers_is_checked_by_both(hook, tool):  # noqa: F811
    p = _pre(hook, tool, {"file_path": "ok.txt", "content": P("*** Add File: {out}/x\n+x")})
    assert p.returncode == 2 and b"write_outside" in p.stderr


# -- F4: the key Codex runs is the key checked; no unread key carries text


@pytest.mark.parametrize(("tool", "data"), [
    ("exec_command", {"command": "ls", "cmd": PUSH}),
    ("exec_command", {"cmd": "ls", "command": "ls -la"}),
    ("shell", {"command": ["ls"], "cmd": "ls"}),
    ("unified_exec", {"cmd": "ls", "env": {"GIT_SSH_COMMAND": "x"}}),
    ("exec_command", {"cmd": "ls", "argv": ["git", "push"]}),
    ("exec_command", {"cmd": "ls", "shell": "/usr/bin/python3"}),
    ("exec_command", {"cmd": "ls", "workdir": ["/x"]}),
    ("exec_command", {"cmd": "ls", "sandbox_permissions": "require_escalated"}),
])
def test_conflicting_or_unread_shell_keys_refuse(tool, data):
    with pytest.raises(ValueError, match="differ|does not read"):
        codex.translate(tool, data, pre=True)


@pytest.mark.parametrize(("tool", "data", "command"), [
    ("exec_command", {"cmd": PUSH}, PUSH),
    ("exec_command", {"command": "ls", "cmd": "ls"}, "ls"),
    ("unified_exec", {"cmd": "ls", "yield_time_ms": 10, "max_output_tokens": 5,
                      "shell": "/bin/zsh", "login": True, "tty": False,
                      "justification": "why"}, "ls"),
    ("shell", {"command": ["ls"], "timeout_ms": 5, "with_escalated_permissions": False}, "ls"),
])
def test_known_harmless_shell_keys_pass(tool, data, command):
    assert codex.translate(tool, data, pre=True) == [("Bash", {"command": command})]


def test_the_shell_key_lists_are_assumptions():
    assert codex.SHELL_TOOLS["exec_command"][0] == "cmd"
    assert codex.SHELL_TOOLS["shell"][0] == "command"
    assert "env" not in codex.SHELL_HARMLESS_KEYS


# -- F5: a payload with no event takes the hook command's; neither: refused


@pytest.mark.parametrize("tool_input", [{"cmd": "ls"}, {"cmd": PUSH}])
def test_no_event_anywhere_is_refused(hook, tool_input):  # noqa: F811
    from test_codex import _codex_payload

    pre, _post, wt, _out = hook
    payload = _codex_payload(wt, "exec_command", tool_input)
    del payload["hook_event_name"]
    import subprocess

    command = pre.replace(" PreToolUse", "", 1)
    assert " PreToolUse" not in command.split("||")[0]
    p = subprocess.run(["/bin/sh", "-c", command], input=json.dumps(payload).encode(),
                       capture_output=True, cwd=str(wt), timeout=120)
    assert p.returncode == 2, p.stderr


def test_the_post_tool_use_command_gives_its_event(hook):  # noqa: F811
    from test_codex import _codex_payload
    from test_codex_blackbox import _run

    _pre_cmd, post, wt, _out = hook
    payload = {**_codex_payload(wt, "exec_command", {"cmd": "ls"}), "tool_response": {}}
    del payload["hook_event_name"]
    assert _run(post, json.dumps(payload).encode(), wt).returncode == 0


def test_the_refusal_tool_name_is_one():
    from cluster import hook as hook_mod

    assert hook_mod.REFUSAL_TOOL == REFUSAL_TOOL


# -- F22: a patch is split and trimmed exactly as Codex does it; anything else refuses


@pytest.mark.parametrize("brk", ["\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85", " ",
                                 " ", "\r"])
def test_a_patch_with_another_line_break_is_refused(brk):
    text = P(f"*** Add File: a.txt\n+x{brk}*** Add File: /o/x\n+y")
    with pytest.raises(ValueError, match="line break"):
        codex.translate("apply_patch", {"input": text}, pre=True)


@pytest.mark.parametrize("path", ["a\x00b", "a\x01", "x\x7f", "y\x9b"])
def test_a_header_with_a_control_character_is_refused(path):
    with pytest.raises(ValueError, match="control character"):
        codex.translate("apply_patch", {"input": P(f"*** Add File: {path}\n+x")}, pre=True)


@pytest.mark.parametrize("ws", [" ", "　", " ", " ", " \t"])
def test_headers_are_trimmed_with_rusts_whitespace(ws):
    found = codex.patch_paths(P(f"*** Add File: a\n+x\n{ws}*** Add File: /o/x{ws}\n+y"))
    assert found is not None and found[-1] == ("add file", "/o/x")


def test_crlf_patches_still_read():
    text = P("*** Add File: a.txt\n+x\n*** Update File: b\n@@\n-a\n+b").replace("\n", "\r\n")
    assert codex.patch_paths(text + "\r") == [("add file", "a.txt"), ("update file", "b")]


def test_a_patch_over_the_path_budget_is_refused():
    """F26 (the adapter's part): hook-time work is bounded; past the budget, refused"""
    body = "\n".join(f"*** Add File: f{i}\n+x" for i in range(codex.MAX_PATCH_PATHS + 1))
    with pytest.raises(ValueError, match="more than"):
        codex.translate("apply_patch", {"input": P(body)}, pre=True)


# -- F23: the program a shell call runs under is a system shell, never a written one


@pytest.mark.parametrize("shell", ["./bash", "bin/sh", "/tmp/bash", "/u/wt/bin/sh",
                                   "/usr/local/bin/bash", "../zsh", "python3", "/bin/sh "])
def test_a_shell_key_that_is_no_system_shell_refuses(shell):
    with pytest.raises(ValueError, match="does not read"):
        codex.translate("exec_command", {"cmd": "ls", "shell": shell}, pre=True)


@pytest.mark.parametrize("shell", sorted(codex.SHELL_PATHS | codex.SHELL_NAMES))
def test_system_shells_pass(shell):
    assert codex.translate("exec_command", {"cmd": "ls", "shell": shell}, pre=True) == [
        ("Bash", {"command": "ls"})]


@pytest.mark.parametrize("argv0", ["./bash", "/tmp/x/sh", "wt/zsh"])
def test_an_argv_shell_that_is_no_system_shell_refuses(argv0):
    with pytest.raises(ValueError, match="not a system one"):
        codex.translate("shell", {"command": [argv0, "-lc", "ls"]}, pre=True)
