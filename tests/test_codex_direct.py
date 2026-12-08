"""Codex's direct tool mode (decision D70, R5): the composed model catalog, the bundle option,
a missing catalog as an environment failure, the hook's rollout cross-check of a shell call,
and the same end to end through the composed hook command with the fake `codex`. Portable: no
`/proc`, no `/home`"""

import json
import os
import subprocess
import time
import tomllib
from pathlib import Path

import pytest
from test_codex import CID, TID, _bundle_copy, code_mode, ctx, file_of
from test_host import cluster_bin, idle_after, made  # noqa: F401 - fixtures

from cluster import adapter, harness, host, layout, sessions
from cluster.vendors import HookContext, codex

V = codex.VENDOR
FAKE = Path(__file__).parent / "fakes" / "codex"
CACHE = {"fetched_at": "2026-12-08T14:36:51Z", "etag": 'W/"x"', "client_version": "0.174.0",
         "identity": "abc", "models": [
             {"slug": "m1", "tool_mode": "code_mode_only", "shell_type": "unified_exec",
              "supported_reasoning_levels": [{"effort": "low"}], "priority": 1},
             {"slug": "m2", "tool_mode": "code_mode_only", "model_messages": {"x": [1, 2]}}]}


def _user_home(tmp_path: Path, cache=CACHE) -> str:
    home = tmp_path / "user-codex"
    home.mkdir(exist_ok=True)
    if cache is not None:
        (home / "models_cache.json").write_text(
            cache if isinstance(cache, str) else json.dumps(cache))
    return str(home)


# -- composition


def test_the_catalog_is_the_users_with_every_model_direct(tmp_path):
    out = V.compose(harness.load_default(), "worker",
                    ctx("worker", vendor_home=_user_home(tmp_path)))
    catalog = json.loads(file_of(out, "model_catalog.json"))  # type: ignore[arg-type]
    assert {k: v for k, v in catalog.items() if k != "models"} == {
        k: v for k, v in CACHE.items() if k != "models"}
    assert catalog["models"] == [{**m, "tool_mode": "direct"} for m in CACHE["models"]]
    config = tomllib.loads(file_of(out, "config.toml"))  # type: ignore[arg-type]
    path = config["model_catalog_json"]
    assert path == f"{out.host_dir}/codex-home/model_catalog.json" and path in out.files  # type: ignore[attr-defined]
    argv = V.turn_argv(out.settings, None)
    assert f"model_catalog_json={codex.toml_string(path)}" in argv
    assert argv.index(f"model_catalog_json={codex.toml_string(path)}") < argv.index(
        V.child_markers(Path(out.host_dir))[0])  # type: ignore[attr-defined]


def test_code_mode_writes_no_catalog_and_no_hook_flags(tmp_path):
    out = V.compose(code_mode(tmp_path), "worker", ctx("worker"))
    assert not any(p.endswith("model_catalog.json") for p in out.files)  # type: ignore[attr-defined]
    assert "model_catalog_json" not in tomllib.loads(file_of(out, "config.toml"))  # type: ignore[arg-type]
    assert "--tool-mode" not in file_of(out, "hooks.json")  # type: ignore[arg-type]
    assert out.settings["tool_mode"] == "code" and out.settings["model_catalog"] is None
    assert not any("model_catalog_json" in a for a in V.turn_argv(out.settings, None))


def test_code_mode_needs_no_catalog(tmp_path):
    out = V.compose(code_mode(tmp_path), "worker",
                    ctx("worker", vendor_home=_user_home(tmp_path, None)))
    assert out.settings["tool_mode"] == "code"


@pytest.mark.parametrize(("cache", "why"), [
    (None, "No such file"), ("{not json", "is not JSON"), ([1, 2], "names no model"),
    ({"models": []}, "names no model"), ({"models": ["m1"]}, "names no model"),
    ({"etag": "x"}, "names no model")])
def test_a_missing_or_bad_catalog_fails_the_compose(tmp_path, cache, why):
    with pytest.raises(sessions.CatalogMissing) as e:
        V.compose(harness.load_default(), "worker",
                  ctx("worker", vendor_home=_user_home(tmp_path, cache)))
    assert e.value.code == "codex_catalog_missing"
    assert why in e.value.detail and "run `codex` once" in e.value.detail


def test_the_tool_mode_option_is_validated(tmp_path):
    assert harness.VENDOR_OPTIONS["codex"]["tool_mode"] == codex.TOOL_MODES
    with pytest.raises(harness.BundleError, match="vendors.codex.tool_mode: must be one of"):
        harness.load(_bundle_copy(tmp_path, lambda m: m["vendors"]["codex"].update(
            tool_mode="js")))


def test_a_missing_catalog_is_an_environment_failure():
    assert "codex_catalog_missing" in adapter.ENV_FAILURES
    assert "codex_catalog_missing" in host.PAUSES
    text = ("Error: failed to parse model_catalog_json path `/x/model_catalog.json` as JSON: "
            "key must be a string at line 1 column 2")
    e = V.classify(text, 1)
    assert isinstance(e, sessions.CatalogMissing) and e.code == "codex_catalog_missing"


def test_a_start_without_a_catalog_loses_the_row_and_pauses_the_order(conn, made, tmp_path,  # noqa: F811
                                                                     monkeypatch):
    monkeypatch.setenv("CODEX_HOME", _user_home(tmp_path, None))
    with pytest.raises(sessions.CatalogMissing) as e:
        sessions.spawn(conn, "o-1", "lead", prompt="go")
    row = conn.execute("SELECT * FROM sessions").fetchone()
    assert row["state"] == "lost" and e.value.fields["session_id"] == row["session_id"]
    reason = json.loads(conn.execute(
        "SELECT payload FROM events WHERE type = 'session' ORDER BY id DESC").fetchone()[0])
    assert reason["reason"] == "codex_catalog_missing"
    assert not list(layout.hosts_root(layout.home_dir()).glob("clusters/*/*/state.json"))
    held = adapter.note_start_failure(conn, "o-1", e.value.code, e.value.detail, time.time())
    assert held is not None and held["code"] == "codex_catalog_missing"
    assert conn.execute("SELECT state FROM orders").fetchone()[0] == "paused"


# -- the rollout cross-check


class World:
    """One worker session's cluster home, Codex home, rollout and tree"""

    def __init__(self, tmp_path: Path) -> None:
        self.ch = tmp_path / "ch"
        self.sid = "s-00000002"
        self.codex_home = layout.hosts_root(self.ch) / "clusters" / CID / self.sid / "codex-home"
        self.rollout = self.codex_home / "sessions" / "2026" / "12" / "08" / "rollout-x.jsonl"
        self.rollout.parent.mkdir(parents=True)
        self.rollout.write_text('{"type":"session_meta","payload":{}}\n')
        self.tree = self.ch / "clusters" / CID / "wt" / TID
        (self.tree / "sub").mkdir(parents=True)
        self.options = {"--tool-mode": "direct", "--codex-home": str(self.codex_home),
                        "--codex-cwd": str(self.tree)}
        self.env = {"CLUSTER_HOME": str(self.ch), "CLUSTER_SESSION": self.sid}

    def record(self, call_id: str, args, name: str = "exec_command", kind: str = "function_call",
               item: str = "response_item") -> None:
        line = {"timestamp": "t", "ordinal": 1, "type": item, "payload": {
            "type": kind, "status": "completed", "id": "fc_1", "name": name,
            "arguments": args if isinstance(args, str) else json.dumps(args),
            "call_id": call_id}, "metadata": {}}
        with open(self.rollout, "a") as f:
            f.write(json.dumps(line) + "\n")
            f.write('{"type":"token_usage_record","payload":{}}\n')

    def payload(self, command: str = "ls", call_id: str = "call_1", cwd: Path | None = None,
                transcript: Path | None = None, tool: str = "Bash") -> str:
        return json.dumps({
            "session_id": "th", "turn_id": "tu", "hook_event_name": "PreToolUse",
            "transcript_path": str(transcript or self.rollout), "cwd": str(cwd or self.tree),
            "model": "m", "permission_mode": "bypassPermissions", "tool_name": tool,
            "tool_input": {"command": command}, "tool_use_id": call_id})

    def check(self, raw: str, options=None) -> list[str] | None:
        return V.hook_payloads(raw, None, HookContext(options or self.options, self.env))


@pytest.fixture
def w(tmp_path) -> World:
    return World(tmp_path)


def _refused(w: World, raw: str, why: str, options=None) -> None:
    with pytest.raises(ValueError, match="direct tool mode") as e:
        w.check(raw, options)
    assert why in str(e.value) and str(e.value).endswith("refused")


def test_a_call_the_rollout_backs_is_translated(w):
    w.record("call_1", {"cmd": "ls", "yield_time_ms": 1000, "max_output_tokens": 500,
                        "login": False, "tty": False, "sandbox_permissions": "use_default",
                        "justification": "j", "prefix_rule": ["ls"], "shell": "/bin/zsh"})
    [out] = w.check(w.payload())  # type: ignore[misc]
    assert json.loads(out)["tool_input"] == {"command": "ls"}


def test_no_entry_for_the_call_is_refused(w):
    w.record("call_other", {"cmd": "ls"})
    _refused(w, w.payload(call_id="call_1"), "no pending call call_1")


@pytest.mark.parametrize("tty", [True, 1, "yes", [1]])
def test_a_tty_call_is_refused(w, tty):
    w.record("call_1", {"cmd": "cat > f", "tty": tty})
    _refused(w, w.payload("cat > f"), "tty")


def test_a_command_other_than_the_models_is_refused(w):
    w.record("call_1", {"cmd": "ls"})
    _refused(w, w.payload("ls; git push origin HEAD:main"), "differs")


@pytest.mark.parametrize(("shell", "ok"), [("/bin/zsh", True), ("bash", True),
                                           ("/tmp/evil/bash", False), ("python3", False),
                                           (7, False)])
def test_the_shell_argument_must_be_a_system_shell(w, shell, ok):
    w.record("call_1", {"cmd": "ls", "shell": shell})
    if ok:
        assert w.check(w.payload())
    else:
        _refused(w, w.payload(), "shell" if isinstance(shell, str) else "'shell'")


@pytest.mark.parametrize(("args", "why"), [
    ({"cmd": "ls", "sandbox_permissions": "require_escalated"}, "more than the default"),
    ({"cmd": "ls", "with_escalated_permissions": True}, "does not read"),
    ({"cmd": "ls", "env": {"A": "1"}}, "does not read"),
    ({"cmd": "ls", "login": "yes"}, "'login'"), ({"cmd": "ls", "yield_time_ms": True},
                                                 "'yield_time_ms'"),
    ({"cmd": "ls", "prefix_rule": "ls"}, "'prefix_rule'"), ({"cmd": ["ls"]}, "'cmd'"),
    ({"workdir": "."}, "no command"), ("{not json", "cannot be read"), ("[1]", "cannot be read"),
])
def test_arguments_the_cluster_cannot_read_are_refused(w, args, why):
    w.record("call_1", args)
    _refused(w, w.payload(), why)


def test_the_workdir_must_be_the_calls_cwd(w):
    w.record("call_1", {"cmd": "ls", "workdir": "sub"})
    _refused(w, w.payload(), "workdir (sub) is not its cwd")
    assert w.check(w.payload(cwd=w.tree / "sub"))
    w.record("call_2", {"cmd": "ls", "workdir": str(w.tree / "sub")})
    assert w.check(w.payload(call_id="call_2", cwd=w.tree / "sub"))
    w.record("call_3", {"cmd": "ls"})
    _refused(w, w.payload(call_id="call_3", cwd=w.tree / "sub"), "workdir (.) is not its cwd")
    no_tree = {k: v for k, v in w.options.items() if k != "--codex-cwd"}
    _refused(w, w.payload(call_id="call_3"), "tree", no_tree)


def test_a_transcript_outside_the_sessions_codex_home_is_refused(w, tmp_path):
    w.record("call_1", {"cmd": "ls"})
    copy = tmp_path / "copy.jsonl"
    copy.write_text(w.rollout.read_text())
    _refused(w, w.payload(transcript=copy), "not in this session's Codex home")
    # another session's home, and a link inside this one pointing out
    other = w.codex_home.parent.parent / "s-00000009" / "codex-home" / "sessions" / "r.jsonl"
    other.parent.mkdir(parents=True)
    other.write_text(w.rollout.read_text())
    _refused(w, w.payload(transcript=other), "not in this session's Codex home")
    link = w.rollout.parent / "link.jsonl"
    link.symlink_to(copy)
    _refused(w, w.payload(transcript=link), "not in this session's Codex home")
    _refused(w, w.payload(transcript=w.codex_home / "sessions" / ".." / ".." / "x.jsonl"),
             "not in this session's Codex home")
    # the hook command naming another session's home
    _refused(w, w.payload(), "not this session's Codex home",
             {**w.options, "--codex-home": str(other.parent.parent)})
    _refused(w, w.payload(), "no Codex home", {"--tool-mode": "direct"})


def test_a_huge_rollout_is_read_from_its_end_within_the_budget(w):
    w.record("call_early", {"cmd": "ls"})
    filler = json.dumps({"type": "response_item", "payload": {
        "type": "reasoning", "encrypted_content": "x" * 4000}}) + "\n"
    with open(w.rollout, "a") as f:
        f.write(filler * (codex.ROLLOUT_MAX_BYTES // len(filler) + 50))
    w.record("call_late", {"cmd": "ls"})
    started = time.monotonic()
    assert w.check(w.payload(call_id="call_late"))
    _refused(w, w.payload(call_id="call_early"), "no pending call")
    assert time.monotonic() - started < codex.ROLLOUT_DEADLINE_S * 2 + 1


def test_malformed_lines_are_skipped(w):
    with open(w.rollout, "a") as f:
        f.write("not json at all call_1\n\x00\xff garbage\n{\"call_id\": \"call_1\"\n[1,2]\n")
    w.record("call_1", {"cmd": "ls"})
    with open(w.rollout, "a") as f:
        f.write('{"type": "response_item", "payload": {"call_id": "call_1"')  # cut short
    assert w.check(w.payload())


@pytest.mark.parametrize(("name", "kind", "item", "why"), [
    ("apply_patch", "function_call", "response_item", "not a shell command"),
    ("exec", "function_call", "response_item", "not a shell command"),
    ("exec_command", "custom_tool_call", "response_item", "not a shell command"),
    ("exec_command", "function_call", "event_msg", "no pending call"),
    ("exec_command", "function_call_output", "response_item", "no pending call")])
def test_an_entry_for_the_call_that_is_not_a_shell_call_is_refused(w, name, kind, item, why):
    w.record("call_1", {"cmd": "ls"}, name=name, kind=kind, item=item)
    _refused(w, w.payload(), why)


def test_the_latest_entry_for_a_call_decides(w):
    w.record("call_1", {"cmd": "ls"})
    w.record("call_1", {"cmd": "ls", "tty": True})
    _refused(w, w.payload(), "tty")


def test_a_code_mode_id_or_a_bad_id_is_refused_in_direct_mode(w):
    w.record("call_1", {"cmd": "ls"})
    _refused(w, w.payload(call_id="exec-1234"), "no pending call")
    _refused(w, w.payload(call_id="a b"), "tool_use_id")
    _refused(w, w.payload(call_id=""), "tool_use_id")


def test_only_shell_calls_are_cross_checked_and_only_in_direct_mode(w):
    raw = w.payload()  # nothing in the rollout
    assert V.hook_payloads(raw, None, HookContext({}, w.env))  # code mode: no check
    assert V.hook_payloads(raw, None, None)
    patch = json.dumps({**json.loads(raw), "tool_name": "apply_patch", "tool_input": {
        "command": "*** Begin Patch\n*** Add File: a.txt\n+x\n*** End Patch"}})
    assert w.check(patch)
    with pytest.raises(ValueError, match="no tool mode"):
        w.check(raw, {"--tool-mode": "js"})
    with pytest.raises(ValueError, match="write_stdin is refused"):
        w.check(json.dumps({**json.loads(raw), "tool_name": "write_stdin",
                            "tool_input": {"session_id": 1, "chars": "x"}}))


def test_post_tool_use_is_never_cross_checked(w):
    raw = json.dumps({**json.loads(w.payload()), "hook_event_name": "PostToolUse",
                      "tool_response": "x"})
    assert w.check(raw)


# -- end to end: the composed hook command, the fake codex in direct mode


def test_a_tty_call_is_refused_and_write_stdin_has_nothing_to_feed(conn, made, fake_codex,  # noqa: F811
                                                                  cluster_bin):  # noqa: F811
    fake_codex.queue(tools=[
        {"tool_name": "exec_command", "tool_input": {"cmd": "cat > tty.txt", "tty": True}},
        {"tool_name": "write_stdin", "tool_input": {"session_id": 1000, "chars": "fed\n"}},
        {"tool_name": "exec_command", "tool_input": {"cmd": "git status --short",
                                                     "yield_time_ms": 1000}},
        {"tool_name": "exec_command", "tool_input": {"cmd": "git status --short"},
         "rollout_args": {"cmd": "git status"}},
    ])
    row = sessions.spawn(conn, "o-1", "lead", prompt="go", cluster_bin=cluster_bin)
    idle_after(conn, row, 1)
    [call] = fake_codex.calls()
    assert call["tool_mode"] == "direct"
    assert call["config"]["model_catalog_json"].endswith("/codex-home/model_catalog.json")
    runs = fake_codex.hook_runs()
    assert [(r["event"], r["tool"], r["code"]) for r in runs] == [
        ("PreToolUse", "Bash", 2), ("PreToolUse", "Bash", 0), ("PostToolUse", "Bash", 0),
        ("PreToolUse", "Bash", 2)]
    assert "tty: true" in runs[0]["stderr"] and "differs" in runs[3]["stderr"]
    # the model is told why; the tty process never started, so nothing was fed
    assert any("tty" in c["text"] for c in fake_codex.context())
    assert fake_codex.stdin_writes() == [{"session_id": 1000, "fed": False}]
    assert not (made.path / "tty.txt").exists()


# -- the fake follows the real CLI


def _fake_turn(tmp_path: Path, config: str, turn: dict) -> subprocess.CompletedProcess:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    (home / "config.toml").write_text(config)
    state = tmp_path / "state"
    (state / "queue" / "_any").mkdir(parents=True, exist_ok=True)
    (state / "queue" / "_any" / "1.json").write_text(json.dumps(turn))
    env = {**os.environ, "CODEX_HOME": str(home), "FAKE_CODEX_STATE": str(state)}
    return subprocess.run([str(FAKE), "exec", "-C", str(tmp_path), "--json", "-"], input="go",
                          capture_output=True, text=True, env=env, timeout=60)


@pytest.mark.parametrize(("catalog", "error"), [
    (None, "No such file or directory"), ("{bad", "failed to parse model_catalog_json"),
    ('{"models": []}', "must contain at least one model")])
def test_the_fake_refuses_a_bad_catalog_as_the_real_cli(tmp_path, catalog, error):
    path = tmp_path / "catalog.json"
    if catalog is not None:
        path.write_text(catalog)
    p = _fake_turn(tmp_path, f"model_catalog_json = {codex.toml_string(str(path))}\n", {})
    assert p.returncode == 1 and error in p.stderr and "thread.started" not in p.stdout


def test_in_code_mode_write_stdin_feeds_a_tty_process_no_hook_sees(tmp_path):
    """The residual direct mode closes (vendors.md 4): with no catalog the fake runs as the
    models' own code mode, a `tty` process gets its input by `write_stdin`, unhooked"""
    p = _fake_turn(tmp_path, "", {"tools": [
        {"tool_name": "exec_command", "tool_input": {"cmd": "cat > fed.txt", "tty": True}},
        {"tool_name": "write_stdin", "tool_input": {"session_id": 1000, "chars": "unseen\n"}}]})
    assert p.returncode == 0, p.stderr
    assert (tmp_path / "fed.txt").read_text() == "unseen\n"
