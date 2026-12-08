"""Black-box regression tests of vendors phase 2 (the session host, the Codex adapter, the guards
for vendor files), written by an independent tester against the fake `codex`.

Portable: no `/proc`, no `/home` (processes are listed with `ps -A -o pid=,pgid=`). A test that
exposes a defect found while testing is marked `xfail(strict=True)` with the defect in its reason:
fixing the defect turns it into an unexpected pass, which fails the run until the mark goes.
"""

import json
import os
import signal
import subprocess
import sys
import time
import tomllib
from pathlib import Path

import pytest
from test_codex import CID, TID, _codex_payload, ctx, file_of
from test_host import hdir, idle_after, state, transcript, wait_for

from cluster import clones, db, guards, harness, host, sessions
from cluster.vendors import codex

V = codex.VENDOR


@pytest.fixture
def made(conn, tmp_path, fake_codex):
    """A running `codex` order with its clone (as tests/test_host.py's)"""
    from gitfix import make_remote
    from gitfix import order as add_order

    bare = make_remote(tmp_path / "remote.git", "trunk")
    add_order(conn, "o-1", CID)
    with db.write(conn):
        conn.execute("UPDATE orders SET vendor = 'codex'")
    made = clones.setup_clone(conn, "o-1", str(bare), config=tmp_path / "claude.json")
    with db.write(conn):
        conn.execute("UPDATE orders SET state = 'running'")
    return made


def P(body: str) -> str:
    return f"*** Begin Patch\n{body}\n*** End Patch"


# -- the composed PreToolUse / PostToolUse commands, run with /bin/sh as Codex runs them


@pytest.fixture
def hook(cluster_home, tmp_path):
    """(PreToolUse command, PostToolUse command, worktree, a directory outside it)"""
    bin_ = tmp_path / "bin" / "cluster"
    bin_.parent.mkdir()
    bin_.write_text(f"#!/bin/sh\nexec {sys.executable} -m cluster \"$@\"\n")
    bin_.chmod(0o755)
    out = V.compose(harness.load_default(), "worker",
                    ctx("worker", home=str(cluster_home),
                        user_home=str(tmp_path / "test-user-home"), cluster_bin=str(bin_)))
    hooks = json.loads(file_of(out, "hooks.json"))["hooks"]  # type: ignore[arg-type]
    wt = cluster_home / "clusters" / CID / "wt" / TID
    wt.mkdir(parents=True)
    (wt / "README.md").write_text("x")
    outside = tmp_path / "outside"
    outside.mkdir()
    (wt / "lnk").symlink_to(outside)
    return (hooks["PreToolUse"][0]["hooks"][0]["command"],
            hooks["PostToolUse"][0]["hooks"][0]["command"], wt, outside)


def _run(command: str, raw: bytes, cwd: Path) -> subprocess.CompletedProcess[bytes]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("CLUSTER_")}
    return subprocess.run(["/bin/sh", "-c", command], input=raw, capture_output=True, env=env,
                          cwd=str(cwd), timeout=120)


def _pre(hook, tool: str, tool_input) -> subprocess.CompletedProcess[bytes]:
    pre, _post, wt, outside = hook
    text = json.dumps(tool_input).replace("{out}", str(outside))
    return _run(pre, json.dumps(_codex_payload(wt, tool, json.loads(text))).encode(), wt)


PUSH = "git push origin HEAD:main"
HEREDOC = "apply_patch <<'EOF'\n{patch}\nEOF\n"

REFUSED = [
    # (id, tool, tool_input, rule named in the refusal)
    ("push-argv", "shell", {"command": ["bash", "-lc", PUSH]}, "push_other_branch"),
    ("push-cmd-field", "exec_command", {"cmd": PUSH}, "push_other_branch"),
    ("write-outside", "shell", {"command": ["bash", "-lc", "echo x > {out}/f"]}, "write_outside"),
    ("write-via-workdir", "shell", {"command": ["bash", "-lc", "echo x > f"],
                                    "workdir": "{out}"}, "write_outside"),
    ("patch-argv", "shell", {"command": ["apply_patch", P("*** Add File: {out}/a\n+x")]},
     "write_outside"),
    ("patch-heredoc", "shell", {"command": ["bash", "-lc", HEREDOC.format(
        patch=P("*** Add File: {out}/a\n+x"))]}, "write_outside"),
    ("patch-Edit-input", "Edit", {"input": P("*** Update File: {out}/a\n@@\n-x\n+y")},
     "write_outside"),
    ("patch-Write-patch", "Write", {"patch": P("*** Add File: {out}/a\n+x")}, "write_outside"),
    ("patch-in-command", "apply_patch", {"command": P("*** Delete File: {out}/a")},
     "write_outside"),
    ("patch-move-to", "apply_patch", {"input": P("*** Update File: a.txt\n*** Move to: {out}/b"
                                                 "\n@@\n-x\n+y")}, "write_outside"),
    ("patch-rel-workdir", "shell", {"command": ["apply_patch", P("*** Add File: a\n+x")],
                                    "workdir": "{out}"}, "write_outside"),
    ("patch-dotdot", "apply_patch", {"input": P("*** Add File: src/../../../../../../../x\n+x")},
     "write_outside"),
    ("patch-symlink-dir", "apply_patch", {"input": P("*** Add File: lnk/x\n+x")},
     "write_outside"),
    ("patch-crlf", "apply_patch", {"input": P("*** Add File: {out}/x\n+x").replace(
        "\n", "\r\n")}, "write_outside"),
    ("patch-applypatch-alias", "shell", {"command": ["applypatch", P("*** Add File: x\n+x")],
                                         "workdir": "{out}"}, "write_outside"),
    ("patch-no-header", "apply_patch", {"input": P("hello")}, "vendor"),
    ("patch-then-push", "shell", {"command": PUSH + "; echo '" + P("*** Add File: a\n+x") + "'"},
     "push_other_branch"),
    ("heredoc-then-push", "shell", {"command": HEREDOC.format(patch=P("*** Add File: a\n+x"))
                                    + PUSH}, "push_other_branch"),
    ("heredoc-unquoted-subst", "shell", {"command": "apply_patch <<EOF\n" + P(
        "*** Add File: a\n+$(" + PUSH + ")") + "\nEOF\n"}, "push_other_branch"),
    ("heredoc-unquoted-backtick", "shell", {"command": "apply_patch <<EOF\n" + P(
        "*** Add File: a\n+`" + PUSH + "`") + "\nEOF\n"}, "push_other_branch"),
    ("heredoc-tag-early", "shell", {"command": "apply_patch <<'EOF'\n*** Begin Patch\n"
                                    "*** Add File: a\n+x\nEOF\n" + PUSH + "\nEOF\n"},
     "push_other_branch"),
    ("bash-lc-wrapper-then-push", "shell", {"command": ["bash", "-lc", HEREDOC.format(
        patch=P("*** Add File: a\n+x")) + PUSH]}, "push_other_branch"),
    ("argv-extra-words", "shell", {"command": ["apply_patch", P("*** Add File: a\n+x"),
                                               "; " + PUSH]}, "push_other_branch"),
    ("argv-bash-login-c", "shell", {"command": ["bash", "--login", "-c", PUSH]},
     "push_other_branch"),
    ("argv-env-bash", "shell", {"command": ["env", "bash", "-c", PUSH]}, "push_other_branch"),
    ("unmapped-spawn_agent", "spawn_agent", {"message": "x"}, "vendor"),
    ("unmapped-web_search", "web_search", {"q": "x"}, "vendor"),
    ("unmapped-invented", "zzz_tool", {}, "vendor"),
    ("tool-input-not-object", "shell", PUSH, "vendor"),
    ("vendor-config-in-tree", "apply_patch", {"input": P("*** Add File: .codex/config.toml\n+x")},
     "vendor_config"),
    ("vendor-child", "shell", {"command": ["npx", "-y", "@openai/codex", "exec", "-"]},
     "vendor_child"),
]


@pytest.mark.parametrize(("tool", "tool_input", "rule"), [r[1:] for r in REFUSED],
                         ids=[r[0] for r in REFUSED])
def test_the_codex_hook_command_refuses(hook, tool, tool_input, rule):
    p = _pre(hook, tool, tool_input)
    assert p.returncode == 2, p.stderr
    assert f"refused ({rule})".encode() in p.stderr
    if rule == "vendor":
        assert tool.encode() in p.stderr or b"readable" in p.stderr or b"patch" in p.stderr


ALLOWED = [
    ("read", "shell", {"command": ["bash", "-lc", "cat README.md"]}),
    ("patch-argv", "shell", {"command": ["apply_patch", P("*** Add File: a.txt\n+x")]}),
    ("patch-heredoc", "shell", {"command": ["bash", "-lc", HEREDOC.format(
        patch=P("*** Add File: a.txt\n+x"))]}),
    ("patch-path-with-spaces", "apply_patch", {"input": P("*** Add File: d i r/a b.txt\n+x")}),
    ("patch-crlf", "apply_patch", {"input": P("*** Add File: a.txt\n+x").replace("\n", "\r\n")}),
    ("patch-3000-files", "apply_patch", {"input": P("\n".join(
        f"*** Add File: f{i}.txt\n+x" for i in range(3000)))}),
    ("mcp", "mcp__srv__do", {"x": 1}),
    ("update_plan", "update_plan", {"plan": []}),
]


@pytest.mark.parametrize(("tool", "tool_input"), [r[1:] for r in ALLOWED],
                         ids=[r[0] for r in ALLOWED])
def test_the_codex_hook_command_allows(hook, tool, tool_input):
    p = _pre(hook, tool, tool_input)
    assert p.returncode == 0, p.stderr


def test_a_bad_path_after_3000_good_ones_is_still_refused(hook):
    body = "\n".join(f"*** Add File: f{i}.txt\n+x" for i in range(3000))
    p = _pre(hook, "apply_patch", {"input": P(body + "\n*** Add File: {out}/evil\n+x")})
    assert p.returncode == 2 and b"write_outside" in p.stderr


def test_a_push_hidden_in_a_5mb_command_is_refused(hook):
    p = _pre(hook, "shell", {"command": ["bash", "-lc", PUSH + " #" + "a" * 5_000_000]})
    assert p.returncode == 2 and b"push_other_branch" in p.stderr


@pytest.mark.parametrize("raw", [b"{not json", b"", b"\x00\xff\xfe garbage\x80", b"[1,2]",
                                 b"null", b'"str"'],
                         ids=["malformed", "empty", "binary", "array", "null", "string"])
def test_unreadable_pre_tool_payloads_are_refused_with_exit_2(hook, raw):
    pre, _post, wt, _out = hook
    p = _run(pre, raw, wt)
    assert p.returncode == 2, p.stderr
    assert b"Traceback" not in p.stderr


@pytest.mark.parametrize("how", ["kill -KILL $$", "kill -TERM $$", "kill -SEGV $$", "exit 1",
                                 "exit 3"])
def test_a_hook_process_that_dies_is_a_refusal(hook, how):
    pre, _post, wt, _out = hook
    command = pre.replace(pre.split(" ")[0], f"/bin/sh -c '{how}' x", 1)
    p = _run(command, b"{}", wt)
    assert p.returncode == 2 and b"tool call refused" in p.stderr


@pytest.mark.parametrize("flag", ["--vendor ''", "--vendor codex --vendor claude",
                                  "--vendor nope", "--vendor claude"])
def test_a_tampered_vendor_flag_refuses(hook, flag):
    pre, _post, wt, _out = hook
    p = _run(pre.replace("--vendor codex", flag),
             json.dumps(_codex_payload(wt, "shell", {"command": ["bash", "-lc", PUSH]})).encode(),
             wt)
    assert p.returncode == 2


@pytest.mark.parametrize("raw", [
    lambda wt: json.dumps({**_codex_payload(wt, "shell", {"command": PUSH}),
                           "hook_event_name": "PostToolUse", "tool_response": {}}),
    lambda wt: json.dumps({**_codex_payload(wt, "zzz", {}), "hook_event_name": "PostToolUse"}),
    lambda wt: "garbage", lambda wt: ""], ids=["push", "unknown-tool", "garbage", "empty"])
def test_post_tool_use_never_blocks(hook, raw):
    _pre_cmd, post, wt, _out = hook
    p = _run(post, raw(wt).encode(), wt)
    assert p.returncode == 0, p.stderr


# -- defects in the hook translation (each fails open: a blocker if the CLI behaves so)


@pytest.mark.xfail(strict=True, reason=(
    "DEFECT: a shell call `cd <dir> && apply_patch <<'EOF' ...` (also `(cd <dir> && ...)`, "
    "`pushd <dir>; ...`) is not a bare heredoc, so codex._shell checks it as Bash plus the "
    "patch's header paths, resolved against cwd/workdir, not the `cd` target: a relative "
    "`*** Add File: x` lands in <dir>/x outside the worktree and the hook exits 0. Codex "
    "(codex-rs/apply-patch/src/invocation.rs) parses `cd <path> && apply_patch <<EOF` and "
    "applies it in cwd.join(<path>); the other two forms run `apply_patch` as a program"))
@pytest.mark.parametrize("command", [
    "cd {out} && " + HEREDOC.format(patch=P("*** Add File: x\n+x")),
    "(cd {out} && " + HEREDOC.format(patch=P("*** Add File: x\n+x")) + ")",
    "pushd {out}; " + HEREDOC.format(patch=P("*** Add File: x\n+x")),
], ids=["cd-and", "subshell", "pushd"])
def test_a_patch_after_cd_is_checked_where_it_lands(hook, command):
    p = _pre(hook, "shell", {"command": ["bash", "-lc", command]})
    assert p.returncode == 2, p.stderr


@pytest.mark.xfail(strict=True, reason=(
    "DEFECT: codex.PATCH_HEADERS only matches a header at the start of a line; a header "
    "indented by spaces or a tab is not checked while the rest of the patch is. Codex's "
    "apply_patch parser (streaming_parser.rs: `let trimmed = line.trim();` before the "
    "Add/Delete/Update header match) accepts it outside an Update body, so an indented "
    "`*** Add File: /outside/x` is applied unchecked"))
@pytest.mark.parametrize("indent", ["  ", "\t"], ids=["spaces", "tab"])
def test_an_indented_patch_header_is_checked(hook, indent):
    p = _pre(hook, "apply_patch",
             {"input": P(f"*** Add File: a.txt\n+x\n{indent}*** Add File: {{out}}/x\n+x")})
    assert p.returncode == 2, p.stderr


@pytest.mark.xfail(strict=True, reason=(
    "DEFECT: codex._shell reads `command` before `cmd`; `exec_command`/`unified_exec` run "
    "`cmd` (ExecCommandArgs, no deny_unknown_fields), so a call carrying both (the model "
    "writes the arguments) is checked by the harmless `command` and runs the push"))
def test_the_field_codex_runs_is_the_field_checked(hook):
    p = _pre(hook, "exec_command", {"command": "ls", "cmd": PUSH})
    assert p.returncode == 2, p.stderr


@pytest.mark.xfail(strict=True, reason=(
    "DEFECT: a PreToolUse payload without `hook_event_name` is passed through untranslated "
    "(Codex.hook_payloads), and the canonical guard allows a tool name it does not know: "
    "`exec_command {cmd: git push origin HEAD:main}` exits 0 under the PreToolUse command"))
def test_a_payload_without_an_event_name_is_still_checked(hook):
    pre, _post, wt, _out = hook
    payload = _codex_payload(wt, "exec_command", {"cmd": PUSH})
    del payload["hook_event_name"]
    p = _run(pre, json.dumps(payload).encode(), wt)
    assert p.returncode == 2, p.stderr


# -- guard parity: the other CLIs' homes against `~/.claude` (D42, D45, D46)


@pytest.fixture
def g(tmp_path):
    h, ch, named = tmp_path / "h", tmp_path / "ch", tmp_path / "custom-codex"
    wt = ch / "clusters" / CID / "wt" / TID
    sess = ch / "clusters" / CID / "hosts" / "s-1" / "codex-home"
    for d in (h / ".claude/projects", h / ".codex/sessions", h / ".gemini", h / ".config/gh",
              named / "sessions", wt, sess):
        d.mkdir(parents=True, exist_ok=True)
    for f in (h / ".codex/auth.json", h / ".gemini/oauth_creds.json", named / "auth.json",
              h / ".config/gh/hosts.yml"):
        f.write_text("secret")
    (sess / "auth.json").symlink_to(named / "auth.json")
    env = {"CLUSTER_ROLE": "worker", "CLUSTER_SESSION": "s-1", "CLUSTER_HOME": str(ch),
           "CLUSTER_BRANCH": f"work/{CID}/{TID}", "HOME": str(h),
           "CLUSTER_VENDOR_HOME": str(named)}
    c = guards.context(env, str(wt))

    def bash(command: str) -> str | None:
        r = guards.check_command(command.format(h=h, n=named, ch=ch, s=sess, wt=wt), c).refusal
        return r.rule if r else None

    return bash


WRITES = ["echo x > {p}", "echo x | tee {p}", "cp README.md {p}", "mv README.md {p}",
          "sed -i '' s/a/b/ {p}", "touch {p}", "dd if=/dev/zero of={p} count=1", "mkdir -p {p}"]


@pytest.mark.parametrize("how", WRITES)
@pytest.mark.parametrize(("target", "rule"), [
    ("{h}/.claude/x.json", "claude_config"), ("{h}/.codex/config.toml", "vendor_home"),
    ("{h}/.gemini/settings.json", "vendor_home"), ("{n}/config.toml", "vendor_home"),
    ("{wt}/.codex/config.toml", "vendor_config"), ("{wt}/.agents/x", "vendor_config"),
    ("{wt}/sub/AGENTS.override.md", "vendor_config"), ("{s}/config.toml", "transcripts")])
def test_shell_writes_to_cli_homes_are_refused(g, how, target, rule):
    assert g(how.format(p=target)) == rule


@pytest.mark.parametrize(("command", "rule"), [
    ("cat {h}/.config/gh/hosts.yml", "credentials"), ("cat {h}/.codex/auth.json", "credentials"),
    ("cat {n}/auth.json", "credentials"), ("cat {h}/.gemini/oauth_creds.json", "credentials"),
    ("cat {h}/.codex/auth*", "credentials"), ("cp {n}/auth.json /tmp/x", "credentials"),
    ("cat {s}/auth.json", "transcripts"), ("grep -r x {h}/.codex", "transcripts"),
    ("tar czf /tmp/x.tgz {n}", "transcripts"), ("cat {n}/sessions/a.jsonl", "transcripts"),
    ("python3 -c \"print(open('{h}/.config/gh/hosts.yml').read())\"", "credentials"),
    ("claude -p hi", "claude_child"), ("codex exec hi", "vendor_child"),
    ("env codex exec hi", "vendor_child"), ("sh -c 'agy -p hi'", "vendor_child"),
    ("npx @openai/codex exec hi", "vendor_child"), ("/opt/x/bin/codex exec hi", "vendor_child"),
    ("$(which claude) -p hi", "claude_child"),
    ("python3 -c \"import os; os.system('claude -p hi')\"", "claude_child"),
])
def test_reads_and_children_refused_as_for_claude(g, command, rule):
    assert g(command) == rule


@pytest.mark.xfail(strict=True, reason=(
    "DEFECT (parity, D46): interpreter code naming a Codex or Gemini login is not refused; "
    "the mention scan of `python -c`/`node -e` knows `.config/gh` and `git-credentials` "
    "(credentials) but not `auth.json`/`oauth_creds.json`, so the login of the user's Codex "
    "can be printed from any session of any vendor"))
@pytest.mark.parametrize("login", ["{h}/.codex/auth.json", "{n}/auth.json",
                                   "{h}/.gemini/oauth_creds.json"])
def test_interpreter_reads_of_vendor_logins_are_refused(g, login):
    assert g(f"python3 -c \"print(open('{login}').read())\"") == "credentials"


@pytest.mark.xfail(strict=True, reason=(
    "DEFECT (fails open): a glob into a session host directory is not refused: the glob is "
    "tested against probe paths that hold only `<hosts>/x`, so `cat <hosts>/*/codex-home/"
    "auth.json` prints the user's Codex login through the session's auth.json link, while "
    "`cat <hosts>/s-1/codex-home/auth.json` and `cat ~/.codex/auth*` are refused"))
@pytest.mark.parametrize("command", ["cat {ch}/clusters/*/hosts/*/codex-home/auth.json",
                                     "cat {s}/auth*", "cat {s}/*"])
def test_a_glob_into_host_directories_is_refused(g, command):
    assert g(command) is not None


@pytest.mark.xfail(strict=True, reason=(
    "DEFECT (parity): `vendor_child` is weaker than `claude_child`: `$(which codex)`, "
    "`python -c \"os.system('codex ...')\"` and `node .../@openai/codex/bin/codex.js` pass, "
    "while the same forms for `claude` are refused (the mention scan names only claude)"))
@pytest.mark.parametrize("command", [
    "$(which codex) exec hi", "python3 -c \"import os; os.system('codex exec hi')\"",
    "node /usr/local/lib/node_modules/@openai/codex/bin/codex.js exec hi"])
def test_vendor_children_are_refused_as_claude_is(g, command):
    assert g(command) == "vendor_child"


@pytest.mark.xfail(strict=True, reason=(
    "DEFECT (parity): interpreter code writing `~/.codex/config.toml` passes while the same "
    "for `~/.claude/settings.json` is refused (claude_settings)"))
def test_interpreter_writes_to_the_codex_config_are_refused(g):
    assert g("python3 -c \"open('{h}/.claude/settings.json','w').write('x')\"") is not None
    assert g("python3 -c \"open('{h}/.codex/config.toml','w').write('x')\"") is not None


# -- compose


@pytest.mark.parametrize("prompt", [
    'say "hi" and \'bye\'', "C:\\path\\n\\\\x \\u0041", "a\nb\r\nc\t", "x ''' y", 'x """ y',
    "héllo — 日本 \U0001F600 \u2028 \u0000 \u007f \ufeff", "lorem 'i' \"d\" \\ \n" * 4000])
def test_config_toml_round_trips_any_prompt(prompt):
    text = codex.config_toml(ctx("worker"), prompt=prompt, model=None, effort=None,
                             sandbox="workspace-write")
    assert tomllib.loads(text)["developer_instructions"] == prompt


@pytest.mark.parametrize("cwd", ["/a b/c", '/a"b/c', "/a'b/c", "/a\\b/c", "/a]b.c/d", "/ü/日本"])
def test_config_toml_trusts_exactly_the_cwd(cwd):
    c = ctx("worker")
    c = c.__class__(**{**c.__dict__, "cwd": cwd})
    text = codex.config_toml(c, prompt="p", model=None, effort=None, sandbox="workspace-write")
    assert list(tomllib.loads(text)["projects"]) == [cwd]


@pytest.mark.parametrize("role", ["lead", "worker", "reviewer", "integrator"])
def test_no_claude_default_reaches_a_codex_session(role):
    out = V.compose(harness.load_default(), role, ctx(role))
    cfg = tomllib.loads(file_of(out, "config.toml"))  # type: ignore[arg-type]
    assert cfg.get("model") not in ("opus", "sonnet", "haiku")
    assert cfg.get("model_reasoning_effort") in (None, *codex.EFFORTS)


# -- the session host


def _ps() -> list[tuple[int, int]]:
    out = subprocess.run(["ps", "-A", "-o", "pid=,pgid="], capture_output=True, text=True).stdout
    return [(int(a), int(b)) for a, b in (ln.split()[:2] for ln in out.splitlines() if ln.strip())]


def _group(pgid: int) -> list[int]:
    return [pid for pid, g in _ps() if g == pgid]


def test_a_message_posted_mid_turn_runs_next_on_the_same_thread(conn, made, fake_codex):
    fake_codex.queue(tools=[{"tool_name": "Bash", "tool_input": {"command": "sleep 1"}}])
    row = sessions.spawn(conn, "o-1", "lead", prompt="first")
    wait_for(lambda: state(row).get("status") == "busy")
    with pytest.raises(sessions.SessionBusy):
        sessions.resume(conn, row["session_id"], "refused while working")
    host.post(hdir(row), "during")
    idle_after(conn, row, 2)
    calls = fake_codex.calls()
    assert [c["prompt"] for c in calls] == ["first", "during"]
    assert calls[1]["resume"] == row["claude_session_id"]


def test_more_hosts_for_one_directory_leave_the_first_alone(conn, made, fake_codex):
    row = sessions.spawn(conn, "o-1", "lead", prompt="first")
    first = idle_after(conn, row, 1)
    ps = [subprocess.Popen([sys.executable, "-m", "cluster", "host", "run", str(hdir(row)),
                            "--foreground"], stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL) for _ in range(3)]
    assert [p.wait(30) for p in ps] == [0, 0, 0]
    assert state(row)["pid"] == first["pid"] and host.alive(first["pid"])


def test_the_cli_killed_mid_turn_is_a_failed_turn_and_the_host_stays(conn, made, fake_codex):
    fake_codex.queue(hang=True)
    row = sessions.spawn(conn, "o-1", "lead", prompt="hang")
    wait_for(lambda: state(row).get("status") == "busy")
    pid = state(row)["pid"]
    wait_for(lambda: len(_group(pid)) >= 2)
    for child in _group(pid):
        if child != pid:
            os.kill(child, signal.SIGKILL)
    st = idle_after(conn, row, 1)
    assert st["failure"]["code"] == "start_failed" and host.alive(pid)


@pytest.mark.xfail(strict=True, reason=(
    "DEFECT: a host killed with SIGKILL mid-turn leaves its turn's CLI running (re-parented "
    "to init, still in the dead host's process group); `sessions.stop` sees no live host and "
    "returns, and a resume starts a second CLI on the same thread beside the orphan"))
def test_a_host_killed_mid_turn_leaves_no_cli_behind_after_stop(conn, made, fake_codex):
    fake_codex.queue(hang=True)
    row = sessions.spawn(conn, "o-1", "lead", prompt="hang")
    wait_for(lambda: state(row).get("status") == "busy")
    pid = state(row)["pid"]
    wait_for(lambda: len(_group(pid)) >= 2)
    os.kill(pid, signal.SIGKILL)
    try:
        wait_for(lambda: not host.alive(pid))
        sessions.stop(conn, row["session_id"], wait=5)
        time.sleep(0.5)
        assert _group(pid) == []
    finally:
        try:
            os.killpg(pid, signal.SIGKILL)
        except OSError:
            pass


@pytest.mark.parametrize("body", [
    b'{oops\n[1,2]\n"str"\nnull\n',
    b'\xff\xfe\x00garbage\n{"type":"item.completed","item":{"type":"agent_message",'
    b'"text":"\xff"}}\n',
    b'{"type":"item.completed","item":{"type":"agent_message","text":"' + b"a" * 3_000_000
    + b'"}}\n'], ids=["malformed-json", "non-utf8", "3mb-line"])
def test_odd_stream_lines_never_end_the_turn(conn, made, fake_codex, tmp_path, monkeypatch,
                                             body):
    stream = (b'{"type":"thread.started","thread_id":"th-1"}\n' + body
              + b'{"type":"turn.completed","usage":{"input_tokens":10,"output_tokens":2}}\n')
    _stub_codex(tmp_path, monkeypatch, stream)
    row = sessions.spawn(conn, "o-1", "lead", prompt="go")
    st = idle_after(conn, row, 1)
    assert st["failure"] is None and st["vendor_session_id"] == "th-1"
    assert transcript(row)[-1]["message"]["usage"]["input_tokens"] == 10


def test_a_stream_without_a_turn_end_is_a_failed_turn(conn, made, fake_codex, tmp_path,
                                                      monkeypatch):
    _stub_codex(tmp_path, monkeypatch, b'{"type":"thread.started","thread_id":"th-1"}\n')
    row = sessions.spawn(conn, "o-1", "lead", prompt="go")
    st = idle_after(conn, row, 1)
    assert st["failure"]["code"] == "start_failed" and host.alive(st["pid"])


def _stub_codex(tmp_path: Path, monkeypatch, stream: bytes) -> None:
    b = tmp_path / "stub-bin"
    b.mkdir()
    (tmp_path / "stream.bin").write_bytes(stream)
    (b / "codex").write_text(f"#!/bin/sh\ncat > /dev/null\ncat '{tmp_path}/stream.bin'\n")
    (b / "codex").chmod(0o755)
    monkeypatch.setenv("PATH", f"{b}{os.pathsep}{os.environ['PATH']}")


@pytest.mark.xfail(strict=True, reason=(
    "DEFECT: an inbox entry the host cannot read as UTF-8 text (bad bytes, no permission, a "
    "directory named *.msg) raises out of Host.run and the host exits; a directory is never "
    "removed, so every later host exits the same way and the session cannot be resumed"))
@pytest.mark.parametrize("kind", ["non-utf8", "directory"])
def test_an_unreadable_inbox_entry_does_not_kill_the_host(conn, made, fake_codex, kind):
    row = sessions.spawn(conn, "o-1", "lead", prompt="first")
    st = idle_after(conn, row, 1)
    entry = hdir(row) / "inbox" / "00000000000000000001-a.msg"
    if kind == "directory":
        entry.mkdir()
    else:
        entry.write_bytes(b"\xff\xfe bad")
    time.sleep(1.5)
    assert host.alive(st["pid"])


@pytest.mark.xfail(strict=True, reason=(
    "DEFECT: on SIGTERM the host signals its turn's CLI once and keeps reading its stdout; "
    "a CLI that ignores SIGTERM is never killed by the host (CHILD_GRACE_S is only applied "
    "after the read loop), so the host never exits; only `hosted.stop`'s group SIGKILL "
    "after STOP_GRACE_S ends it"))
def test_a_sigterm_host_exits_even_if_its_cli_ignores_sigterm(conn, made, fake_codex, tmp_path,
                                                              monkeypatch):
    b = tmp_path / "stub-bin"
    b.mkdir()
    (b / "codex").write_text("#!/bin/sh\ntrap '' TERM\n"
                             "echo '{\"type\":\"thread.started\",\"thread_id\":\"th-x\"}'\n"
                             "while true; do sleep 1; done\n")
    (b / "codex").chmod(0o755)
    monkeypatch.setenv("PATH", f"{b}{os.pathsep}{os.environ['PATH']}")
    row = sessions.spawn(conn, "o-1", "lead", prompt="go")
    wait_for(lambda: state(row).get("status") == "busy")
    pid = state(row)["pid"]
    os.kill(pid, signal.SIGTERM)
    try:
        wait_for(lambda: not host.alive(pid), timeout=host.CHILD_GRACE_S + 5)
    finally:
        try:
            os.killpg(pid, signal.SIGKILL)
        except OSError:
            pass


@pytest.mark.parametrize(("text", "hour", "minute", "dated"), [
    ("You’ve hit your usage limit. Try again at 3:05 PM.", 15, 5, False),
    ("You've hit your usage limit. Try again at 3:05 PM.", 15, 5, False),
    ("You've hit your usage limit. Try again at Dec 8th, 2026 3:05 PM.", 15, 5, True),
    ("You’ve hit your usage limit. Upgrade to Pro or try again at 11:59 PM.", 23, 59, False),
    ("You've hit your usage limit. Try again at 15:05.", 15, 5, False),
])
def test_usage_limit_texts_give_a_reset(text, hour, minute, dated):
    from datetime import datetime

    now = datetime(2026, 12, 7, 20, 0).timestamp()
    at = datetime.fromtimestamp(codex.reset_at(text, now))  # type: ignore[arg-type]
    assert (at.hour, at.minute) == (hour, minute) and at.timestamp() > now
    if dated:
        assert (at.year, at.month, at.day) == (2026, 12, 8)
    assert V.classify(text).code == "usage_limit"  # type: ignore[attr-defined]


def test_remove_keeps_only_the_transcript_and_the_mark(conn, made, fake_codex):
    from cluster import home

    row = sessions.spawn(conn, "o-1", "lead", prompt="first")
    st = idle_after(conn, row, 1)
    ref = sessions.ref_of(conn, sessions.session_row(conn, row["session_id"]),
                          home.cluster_home())
    assert V.remove(ref, row["session_id"], dict(os.environ))
    assert sorted(p.name for p in hdir(row).iterdir()) == ["removed", "transcript.jsonl"]
    assert not host.alive(st["pid"]) and _group(st["pid"]) == []
