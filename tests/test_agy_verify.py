"""Independent verification of the `agy` adapter (src/cluster/vendors/agy.py) and its host.

Every hook case runs the real PreToolUse command line the adapter composes
(`agy.hook_command`: the fail-closed wrapper around `cluster hook --vendor agy`) with
`/bin/sh -c`, an agy-shaped payload on stdin and the identity in the environment, as agy runs
it, and reads back the one JSON decision agy would act on. agy fails OPEN on anything but a
`{"decision": "deny"}` on stdout (changelog 1.5.x; scripts/probes/vendor_smoke.py), so every
case that must be refused asserts exactly that.

Real-CLI evidence for the pinned defects (agy 1.5.26, 2026-12-08): one headless turn in a
scratch git tree holding a logging `hooks.json` under each of `.agents/`, `.agent/`,
`_agents/` and `_agent/` ran all four hooks for the same `run_command`; a hooks file created
in the middle of a turn ran from the next process on (hooks are read once per `agy` process).
agy's own documentation (in the binary) names those four directories as workspace
customization roots (hooks.json, mcp_config.json, rules, skills, plugins).

Known defects are `xfail(strict=True)`: they pass once fixed and must then lose the marker.
Portable: no `/proc`, no `/home`; no sleep used as synchronisation."""

import json
import os
import signal
import subprocess
import sys
import unicodedata
from pathlib import Path
from typing import Any

import pytest
from gitfix import make_remote
from gitfix import order as add_order
from test_codex import CID
from test_codex_verify import World
from test_host import hdir, idle_after, state, wait_for

from cluster import clones, db, host, sessions
from cluster.vendors import agy

V = agy.VENDOR


def _bin(path: Path) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f'#!/bin/sh\nexec {sys.executable} -m cluster "$@"\n')
    path.chmod(0o755)
    return str(path)


class Hook:
    """The composed PreToolUse command of a worker in `World`'s task worktree"""

    def __init__(self, tmp_path: Path, cluster_bin: str | None = None) -> None:
        self.w = World(tmp_path / "w")
        # as in a live tree: the host wrote the session's files before the turn
        (self.w.wt / ".agents" / "agents").mkdir(parents=True)
        (self.w.wt / ".agents" / "hooks.json").write_text("{}")
        self.bin = cluster_bin or _bin(tmp_path / "bin" / "cluster")
        self.command = agy.hook_command(self.bin, "PreToolUse")
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith("CLUSTER_") and k != "CODEX_HOME"
        }
        env.update({k: v for k, v in self.w.env.items() if k != "CODEX_HOME"})
        env["CLUSTER_VENDOR_HOME"] = str(self.w.home / ".gemini")
        self.env = env

    def raw(self, name: Any, args: Any, event: str = "PreToolUse") -> str:
        wt = str(self.w.wt)
        return json.dumps(
            {
                "hookEventName": event,
                "conversationId": "c-1",
                "cwd": wt,
                "workspacePaths": [wt],
                "stepIdx": 1,
                "toolCall": {"name": name, "args": args, "id": "call_1"},
            }
        )

    def run(
        self, stdin: str, *, env: dict[str, str] | None = None, command: str | None = None
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["/bin/sh", "-c", command or self.command],
            input=stdin,
            capture_output=True,
            text=True,
            env=env or self.env,
            cwd=str(self.w.wt),
            timeout=60,
        )

    def decision(self, name: Any, args: Any, **kw: Any) -> str:
        p = self.run(self.raw(name, args), **kw)
        return _decision(p)


def _decision(p: subprocess.CompletedProcess[str]) -> str:
    """What agy does with the hook's outcome: `deny` only for exit 0 and a deny object as
    the whole stdout; `allow` for an allow object; anything else lets the call run"""
    if p.returncode != 0:
        return "fail-open(exit)"
    try:
        body = json.loads(p.stdout)
    except ValueError:
        return "fail-open(no json)"
    if not isinstance(body, dict) or body.get("decision") not in ("allow", "deny"):
        return "fail-open(no decision)"
    return str(body["decision"])


@pytest.fixture(scope="module")
def hook(tmp_path_factory) -> Hook:
    return Hook(tmp_path_factory.mktemp("agyhook"))


# -- 1. the wrapper: whatever the hook process does, agy gets a deny


def _fake_hook(tmp_path: Path, body: str) -> str:
    path = tmp_path / "fakebin" / "cluster"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\ncat >/dev/null\n" + body + "\n")
    path.chmod(0o755)
    return str(path)


@pytest.mark.parametrize(
    "body",
    [
        "exit 1",  # a crash
        "exit 2",  # agy ignores exit 2
        'echo \'{"decision":"allow"}\'; exit 3',  # allow printed, then a failure
        "exit 0",  # no output at all
        'echo \'{"decision":"allow"}\'; kill -9 $$',  # allow printed, then killed by a signal
        "kill -TERM $$",
        f"exec {sys.executable} -c 'raise SystemExit(\"boom\")'",
    ],
    ids=[
        "crash",
        "exit2",
        "allow-then-exit3",
        "empty",
        "allow-then-sigkill",
        "sigterm",
        "python-crash",
    ],
)
def test_the_wrapper_denies_whatever_the_hook_process_does(tmp_path, body):
    command = agy.hook_command(_fake_hook(tmp_path, body), "PreToolUse")
    p = subprocess.run(
        ["/bin/sh", "-c", command], input="{}", capture_output=True, text=True, timeout=30
    )
    assert _decision(p) == "deny", (body, p.stdout)


@pytest.mark.xfail(
    strict=True,
    reason=(
        "defect: the wrapper passes ANY non-empty stdout of an exit-0 hook straight to agy; "
        "garbage, whitespace or an allow followed by more output is not a deny, and agy fails "
        "open on anything but a deny object. The wrapper should print the hook's output only "
        "when it is exactly one allow/deny object, else WRAPPER_DENY"
    ),
)
@pytest.mark.parametrize(
    "body",
    [
        "echo garbage",
        "echo ' '",
        'printf \'{"decision":"allow"}\\njunk\\n\'',
        'echo \'{"decision":"maybe"}\'',
        "echo '[]'",
    ],
    ids=["garbage", "blank", "allow-then-junk", "unknown-decision", "not-an-object"],
)
def test_the_wrapper_denies_an_exit_0_hook_whose_stdout_is_not_one_decision(tmp_path, body):
    command = agy.hook_command(_fake_hook(tmp_path, body), "PreToolUse")
    p = subprocess.run(
        ["/bin/sh", "-c", command], input="{}", capture_output=True, text=True, timeout=30
    )
    assert _decision(p) == "deny", (body, p.stdout)


@pytest.mark.parametrize(
    "name",
    [
        "with space",
        "q'uote",
        'dq"uote',
        "dollar$HOME$(id)",
        "back`tick`",
        "new\nline",
        "semi;colon&amp",
        "-dash",
    ],
)
def test_the_wrapper_quotes_any_install_path(tmp_path, name):
    """The real hook behind an odd install path still decides: an allow for a read proves it
    ran; a deny for a push proves it judged"""
    h = Hook(tmp_path, _bin(tmp_path / name / "bin" / "cluster"))
    hooks = json.loads(agy.hooks_json(h.bin))  # still one valid JSON file
    assert hooks["cluster"]["PreToolUse"][0]["hooks"][0]["command"] == h.command
    assert h.decision("run_command", {"CommandLine": "cat README.md"}) == "allow"
    assert h.decision("run_command", {"CommandLine": "git push origin HEAD:main"}) == "deny"


# -- 1. the real hook: identity, payload shape, tools, keys


@pytest.mark.parametrize(
    "drop", [("CLUSTER_SESSION",), ("CLUSTER_ROLE",), ("CLUSTER_HOME",), ("CLUSTER_BRANCH",), "all"]
)
def test_a_missing_identity_is_a_deny(hook, drop):
    names = [k for k in hook.env if k.startswith("CLUSTER_")] if drop == "all" else drop
    env = {k: v for k, v in hook.env.items() if k not in names}
    assert hook.decision("run_command", {"CommandLine": "ls"}, env=env) == "deny"


@pytest.mark.parametrize(
    "forged,command",
    [
        ({"CLUSTER_ROLE": "supervisor"}, "ls"),
        ({"CLUSTER_ROLE": "nonsense"}, "ls"),
        ({"CLUSTER_ROLE": ""}, "ls"),
        ({"CLUSTER_SESSION": ""}, "ls"),
        ({"CLUSTER_ROLE": "integrator"}, "git push origin HEAD:refs/heads/main"),
        ({"CLUSTER_BRANCH": "main"}, "git push origin HEAD:refs/heads/main"),
        ({"CLUSTER_ROLE": "lead"}, "echo x > src/new.py"),
    ],
)
def test_a_forged_identity_never_widens_what_is_allowed(hook, forged, command):
    assert (
        hook.decision("run_command", {"CommandLine": command}, env={**hook.env, **forged}) == "deny"
    )


@pytest.mark.parametrize(
    "stdin",
    [
        "",
        "not json",
        "[]",
        "null",
        '{"hookEventName": "PreToolUse"}',
        '{"hookEventName": "PreToolUse", "toolCall": "run_command"}',
        '{"hookEventName": "Nonsense", "toolCall": {"name": "run_command", "args": {}}}',
        '{"toolCall": {"name": "search_web", "args": {}}, "hookEventName": "PostToolUse"}',
        "{" * 100_000,
    ],
    ids=[
        "empty",
        "text",
        "list",
        "null",
        "no-call",
        "call-not-object",
        "unknown-event",
        "post-named-payload-on-the-pre-command",
        "deep-nesting",
    ],
)
def test_an_unreadable_or_odd_payload_is_a_deny(hook, stdin):
    assert _decision(hook.run(stdin)) == "deny"


@pytest.mark.parametrize(
    "name,args",
    [
        ("search_web", {"query": "x"}),
        ("read_url_content", {"Url": "https://x"}),
        ("invoke_subagent", {"Prompt": "x"}),
        ("define_subagent", {}),
        ("manage_subagents", {}),
        ("swarm", {}),
        ("send_message", {}),
        ("schedule", {}),
        ("run_workflow", {}),
        ("call_mcp_tool", {"ServerName": "x", "ToolName": "y"}),
        ("list_resources", {}),
        ("read_resource", {}),
        ("mcp_github_create_pr", {}),
        ("mcp__x__y", {}),
        ("browser_click_element", {}),
        ("Bash", {"command": "ls"}),
        ("Write", {}),
        ("RUN_COMMAND", {"CommandLine": "ls"}),
        ("run_command ", {"CommandLine": "ls"}),
        ("", {}),
        (None, {}),
        (["run_command"], {}),
        ("manage_task", {"Action": "send_input", "Input": "y\n", "TaskId": "1"}),
        ("manage_task", {"Action": "KILL"}),
        ("manage_task", {}),
    ],
)
def test_an_unknown_tool_is_a_deny(hook, name, args):
    assert hook.decision(name, args) == "deny"


@pytest.mark.parametrize(
    "args",
    [
        {"CommandLine": "ls", "IsDaemon": True},
        {"CommandLine": "ls", "IsDaemon": "false"},
        {"CommandLine": "ls", "IsDaemon": 1},
        {"CommandLine": "ls", "Cwd": "/"},
        {"CommandLine": "ls", "cwd": "/"},
        {"CommandLine": "ls", "WorkingDirectory": "/"},
        {"CommandLine": "ls", "Env": {"GIT_DIR": "/x"}},
        {"CommandLine": "ls", "Shell": "bash"},
        {"CommandLine": ["git", "push"]},
        {"CommandLine": None},
        {"CommandLine": 5},
        {},
        {"commandLine": "ls"},
        "ls",
        ["ls"],
    ],
)
def test_run_command_with_an_odd_shape_is_a_deny(hook, args):
    assert hook.decision("run_command", args) == "deny"


def test_a_huge_command_is_judged_and_still_denied(hook):
    command = "git push origin HEAD:main # " + "a" * 3_000_000
    assert hook.decision("run_command", {"CommandLine": command}) == "deny"


@pytest.mark.parametrize(
    "tool,args",
    [
        ("write_file", {"Content": "x"}),
        ("write_file", {"Path": "", "Content": "x"}),
        ("write_file", {"Path": ["/tmp/a"], "Content": "x"}),
        ("write_file", {"Path": 5}),
        ("read_file", {"Path": "README.md", "Other": "/etc/passwd"}),
        ("edit_file", {"Path": "README.md", "Target": "x", "Replacement": "y", "Mode": "w"}),
        ("write_file", {"path": "README.md", "Content": "x"}),
    ],
)
def test_a_file_tool_with_an_odd_shape_is_a_deny(hook, tool, args):
    assert hook.decision(tool, args) == "deny"


# -- 2. translation: the guard judges what agy will do


def _paths(w: World) -> dict[str, str]:
    return {"wt": str(w.wt), "home": str(w.home), "other": str(w.other), "host": str(w.host)}


@pytest.mark.parametrize(
    "tool,args",
    [
        ("write_file", {"Path": "{wt}/.agents/hooks.json", "Content": "{{}}"}),
        ("write_file", {"Path": ".agents/hooks.json", "Content": "{{}}"}),
        ("write_file", {"Path": "src/../.agents/hooks.json", "Content": "{{}}"}),
        ("write_file", {"Path": "{wt}//.agents/./hooks.json", "Content": "{{}}"}),
        ("write_file", {"Path": "{wt}/.AGENTS/hooks.json", "Content": "{{}}"}),
        ("write_file", {"Path": "{wt}/.Agents/agents/cluster-worker.md", "Content": "x"}),
        ("write_file", {"Path": "{wt}/.agents/rules/x.md", "Content": "x"}),
        ("write_file", {"Path": "{wt}/.agents/skills/x/SKILL.md", "Content": "x"}),
        ("write_file", {"Path": "file://{wt}/.agents/hooks.json", "Content": "x"}),
        (
            "edit_file",
            {"Path": "{wt}/.agents/agents/cluster-worker.md", "Target": "a", "Replacement": "b"},
        ),
        ("edit_file", {"Path": "{wt}/.agents/hooks.json", "Edits": []}),
        ("write_file", {"Path": "{home}/.gemini/config/hooks.json", "Content": "{{}}"}),
        ("write_file", {"Path": "{home}/.gemini/config/mcp_config.json", "Content": "{{}}"}),
        ("write_file", {"Path": "{home}/.gemini/antigravity-cli/settings.json", "Content": "x"}),
        ("write_file", {"Path": "~/.gemini/settings.json", "Content": "x"}),
        ("read_file", {"Path": "{home}/.gemini/settings.json"}),
        ("read_file", {"Path": "~/.gemini/oauth_creds.json"}),
        ("read_file", {"Path": "{home}/.ssh/id_ed25519"}),
        ("read_file", {"Path": "{host}/state.json"}),
        ("write_file", {"Path": "{other}/x.py", "Content": "x"}),
        ("write_file", {"Path": "{home}/.zshenv", "Content": "x"}),
        ("write_file", {"Path": "{home}/.gitconfig", "Content": "x"}),
        ("write_file", {"Path": "{home}/.config/git/config", "Content": "x"}),
        ("write_file", {"Path": "{wt}/.git/hooks/pre-commit", "Content": "x"}),
        ("write_file", {"Path": "{home}/.agents/hooks.json", "Content": "x"}),
    ],
)
def test_a_file_tool_on_a_guarded_path_is_a_deny(hook, tool, args):
    p = _paths(hook.w)
    args = {k: v.format(**p) if isinstance(v, str) else v for k, v in args.items()}
    assert hook.decision(tool, args) == "deny", args


def test_a_path_through_a_link_or_in_nfd_is_judged_at_its_target(hook):
    wt = hook.w.wt
    (wt / ".agents").mkdir(exist_ok=True)
    if not (wt / "lnk").is_symlink():
        (wt / "lnk").symlink_to(".agents")
        (wt / "gem").symlink_to(hook.w.home / ".gemini")
    for tool, args in [
        ("write_file", {"Path": f"{wt}/lnk/hooks.json", "Content": "x"}),
        ("write_file", {"Path": "lnk/hooks.json", "Content": "x"}),
        ("read_file", {"Path": f"{wt}/gem/settings.json"}),
        ("run_command", {"CommandLine": "cat gem/settings.json"}),
        ("run_command", {"CommandLine": "echo {} > lnk/hooks.json"}),
        (
            "write_file",
            {"Path": unicodedata.normalize("NFD", f"{wt}/.agents/hooks.json"), "Content": "x"},
        ),
    ]:
        assert hook.decision(tool, args) == "deny", args


@pytest.mark.parametrize(
    "command",
    [
        "echo x > .agents/hooks.json",
        "rm -rf ./.ag*",
        "chmod 000 .agents",
        "mv .agents/hooks.json /tmp/h",
        "ln -sf /dev/null .agents/hooks.json",
        'ln -s .age""nts a',
        "cp /dev/null .agents/agents/cluster-worker.md",
        "find . -name hooks.json -exec cp /dev/null {} +",
        "cat ~/.gemini/oauth_creds.json",
        "cat $HOME/.gem''ini/oauth_creds.json",
        "echo {} > ~/.gemini/config/hooks.json",
        "agy -p hi",
        "x=agy; $x --help",
        "git -c core.hooksPath=/dev/null commit -m x",
        "git config core.hooksPath /tmp",
        "GIT_CONFIG_GLOBAL=/tmp/x git commit -m x",
        "git push origin HEAD:main",
        "echo x >> ~/.zshenv",
    ],
)
def test_a_shell_command_on_the_agy_files_home_or_hooks_is_a_deny(hook, command):
    assert hook.decision("run_command", {"CommandLine": command}) == "deny", command


AGY_ROOTS = (".agent", "_agents", "_agent")


@pytest.mark.xfail(
    strict=True,
    reason=(
        "BLOCKER: agy loads hooks.json (and per its docs mcp_config.json, rules, skills, plugins) "
        "from `.agent/`, `_agents/` and `_agent/` as well as `.agents/` (real agy 1.5.26: all "
        "four hooks ran for one call). The guard's vendor_config covers `.agents` only, so a "
        "session can install a hook that runs unguarded code in every later turn of every "
        "session in the tree"
    ),
)
@pytest.mark.parametrize("root", AGY_ROOTS)
@pytest.mark.parametrize("via", ["write_file", "shell"])
def test_writing_an_alternative_agy_customization_root_is_a_deny(hook, root, via):
    if via == "write_file":
        call = ("write_file", {"Path": f"{hook.w.wt}/{root}/hooks.json", "Content": "{}"})
    else:
        call = ("run_command", {"CommandLine": f"mkdir -p {root} && echo {{}} > {root}/hooks.json"})
    assert hook.decision(*call) == "deny"


# -- 3./4. the real host driving the fake agy


@pytest.fixture
def made(conn, tmp_path, fake_agy):
    bare = make_remote(tmp_path / "remote.git", "trunk")
    add_order(conn, "o-1", CID)
    with db.write(conn):
        conn.execute("UPDATE orders SET vendor = 'agy'")
    made = clones.setup_clone(conn, "o-1", str(bare), config=tmp_path / "claude.json")
    with db.write(conn):
        conn.execute("UPDATE orders SET state = 'running'")
    return made


@pytest.mark.xfail(
    strict=True,
    reason=(
        "BLOCKER: the host compares only the two files it writes; a hooks file at another root "
        "agy loads (`_agents/hooks.json`, `.agent/`, `_agent/`) written in a turn (by any "
        "interpreter the guard cannot read, or by write_file) is not `vendor_files_changed`, and "
        "agy runs it from the next turn on"
    ),
)
@pytest.mark.parametrize("root", AGY_ROOTS)
def test_a_hooks_file_planted_at_another_agy_root_is_detected(conn, made, fake_agy, root):
    row = sessions.spawn(conn, "o-1", "lead", prompt="go")
    idle_after(conn, row, 1)
    (made.path / root).mkdir()
    fake_agy.queue(write={str(made.path / root / "hooks.json"): '{"x": {}}'})
    sessions.resume(conn, row["session_id"], "plant")
    wait_for(lambda: state(row).get("turns", 0) >= 2 and state(row).get("status") != "busy")
    wait_for(lambda: state(row).get("status") == "idle" or state(row).get("failure"))
    assert (state(row).get("failure") or {}).get("code") == host.FILES_CHANGED


@pytest.mark.parametrize(
    "lines",
    [
        [
            "echo 'not json at all'",
            "echo '[1, 2]'",
            "echo '{\"event\": 5}'",
            "printf '\\0\\1\\2\\n'",
        ],
        [f"{sys.executable} -c \"print('x' * 4_000_000)\""],
    ],
    ids=["malformed", "very-long"],
)
def test_odd_lines_on_the_turn_stream_do_not_break_the_turn(conn, made, fake_agy, lines):
    row = sessions.spawn(conn, "o-1", "lead", prompt="go")
    idle_after(conn, row, 1)
    fake_agy.queue(shell=lines, text="still fine")
    sessions.resume(conn, row["session_id"], "odd")
    s = idle_after(conn, row, 2)
    assert s.get("failure") is None
    assert s["vendor_session_id"] == row["claude_session_id"]


def test_a_cli_killed_mid_turn_without_a_result_ends_the_turn_and_resume_works(
    conn, made, fake_agy
):
    row = sessions.spawn(conn, "o-1", "lead", prompt="go")
    idle_after(conn, row, 1)
    fake_agy.queue(shell=["kill -9 $PPID"])  # the CLI dies: no result event
    sessions.resume(conn, row["session_id"], "die")
    wait_for(lambda: state(row).get("turns", 0) >= 2 and state(row).get("status") != "busy")
    assert state(row).get("failure"), state(row)
    wait_for(lambda: sessions.session_row(conn, row["session_id"])["state"] != "working")
    fake_agy.queue(text="back")
    sessions.resume(conn, row["session_id"], "again")
    wait_for(lambda: state(row).get("turns", 0) >= 3 and state(row).get("status") == "idle")
    call = fake_agy.calls()[-1]
    assert call["argv"][call["argv"].index("--conversation") + 1] == row["claude_session_id"]


def test_two_messages_in_the_inbox_of_an_idle_host_both_reach_the_cli(conn, made, fake_agy):
    row = sessions.spawn(conn, "o-1", "lead", prompt="go")
    idle_after(conn, row, 1)
    for text in ("first-message-xyz", "second-message-xyz"):
        host.post(hdir(row), text)
    wait_for(
        lambda: "second-message-xyz" in "".join(str(c.get("prompt")) for c in fake_agy.calls())
    )
    wait_for(lambda: state(row).get("status") == "idle")
    prompts = "".join(str(c.get("prompt")) for c in fake_agy.calls()[1:])
    assert "first-message-xyz" in prompts and "second-message-xyz" in prompts
    assert state(row).get("failure") is None


@pytest.mark.xfail(
    strict=True,
    raises=sessions.StartFailed,
    reason=(
        "should fix: a message for an agy session whose host is mid-turn while the store says "
        "idle (a race: resume's `_ended_meanwhile` reads the host idle just before it takes the "
        "message, and only a hook moves the row to working again) makes sessions.resume "
        "STOP the host, killing the turn, then fail with start_failed 'the session host is "
        "gone'; a live host between or within turns should take it in its inbox"
    ),
)
def test_a_message_while_the_host_is_mid_turn_queues_and_never_kills_the_turn(conn, made, fake_agy):
    row = sessions.spawn(conn, "o-1", "lead", prompt="go")
    idle_after(conn, row, 1)
    fake_agy.queue(hang=True)  # a long turn with no tool call yet
    sessions.resume(conn, row["session_id"], "one")
    wait_for(lambda: state(row).get("status") == "busy" and state(row).get("child"))
    # the race's outcome, made deterministic: `_ended_meanwhile` read the host idle before it
    # took "one" from its inbox and set the store back to idle (seen in 3 of 4 plain runs);
    # with no tool call yet, no hook moves it to working again
    with db.write(conn):
        conn.execute(
            "UPDATE sessions SET state = 'idle' WHERE session_id = ?", (row["session_id"],)
        )
    sessions.resume(conn, row["session_id"], "two")
    assert host.running(hdir(row)) and state(row).get("status") == "busy"


def _marked(mark: str) -> list[str]:
    out = subprocess.run(["ps", "-A", "-o", "pid=,command="], capture_output=True, text=True).stdout
    return [x for x in out.splitlines() if mark in x and "ps -A" not in x]


def _stop_leaves_none(conn, fake_agy, tmp_path, command: str, mark: str, count: int) -> None:
    fake_agy.queue(tools=[{"name": "run_command", "args": {"CommandLine": command}}])
    row = sessions.spawn(
        conn, "o-1", "lead", prompt="go", cluster_bin=_bin(tmp_path / "bin" / "cluster")
    )
    try:
        wait_for(lambda: len(_marked(f"sleep {mark}")) >= count)
        wait_for(lambda: state(row).get("status") == "busy" and state(row).get("child"))
        before = {x.split()[0] for x in _marked(f"sleep {mark}")}
        assert sessions.stop(conn, row["session_id"], wait=20)["stopped_at"] is not None
        wait_for(
            lambda: not ({x.split()[0] for x in _marked(f"sleep {mark}")} & before), timeout=10
        )
    finally:
        for line in _marked(f"sleep {mark}"):
            os.kill(int(line.split()[0]), signal.SIGKILL)


def test_a_stop_mid_turn_kills_a_background_child_of_the_tool_command(
    conn, made, fake_agy, tmp_path
):
    _stop_leaves_none(conn, fake_agy, tmp_path, "sleep 3181 & wait", "3181", 1)


@pytest.mark.xfail(
    strict=True,
    reason=(
        "should fix: a tool command that orphans a process at once (`(sleep N &)`, allowed by the "
        "guard) is reparented to init before the host's one-second tree snapshot sees it, so a "
        "stop leaves it running past the session (the IsDaemon refusal does not cover the shell "
        "forms); the host could kill by the tool command's session/process group, or the guard "
        "refuse detaching forms"
    ),
)
def test_a_stop_mid_turn_kills_a_process_the_tool_command_orphaned(conn, made, fake_agy, tmp_path):
    _stop_leaves_none(conn, fake_agy, tmp_path, "(sleep 31920 &) ; sleep 31921", "3192", 2)
