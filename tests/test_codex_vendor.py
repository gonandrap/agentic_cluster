"""Codex as a vendor (docs/vendors.md 5): the adapter on the fake app-server, the self-test gate
and the version it checks, the guard rules every session gets from the declarations, and the
hook's deadline. The holder itself is tested black-box in `test_codex_holder.py`"""

import json
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest
from test_codex_holder import CID, SID, Run, spec

from cluster import guards, harness, sessions, vendors
from cluster.vendors import codex, codex_selftest, codex_vendor, holder

SRC = str(Path(__file__).resolve().parent.parent / "src")
V = codex_vendor.VENDOR


def _ctx(s: dict) -> guards.Context:
    env = holder.identity_env(s["cluster_home"], SID, s["role"], s["branch"], s["user_home"])
    return guards.context(env, s["cwd"])


def _bash(s: dict, command: str) -> str | None:
    d = guards.decide("Bash", {"command": command}, _ctx(s))
    return d.refusal.rule if d.refusal else None


def _tool(s: dict, tool: str, tool_input: dict) -> str | None:
    d = guards.decide(tool, tool_input, _ctx(s))
    return d.refusal.rule if d.refusal else None


def test_registered_with_its_declarations():
    assert "codex" in vendors.names() and vendors.get("codex") is V
    assert not V.background_wait and V.live_resume
    for ok in ("gpt-5.6-luna", "gpt-5", "codex-mini-latest", "o1", "o3", "o4-mini",
               "o3-mini", "o3-pro", "o3-mini-2025-01-31"):
        assert V.check_model(ok) and V.role_model(ok) == ok, ok
    for bad in ("opus", "claude-opus-4", "o", "o3-", "o3.", "gpt-", "codex-", "o3; rm -rf /"):
        assert not V.check_model(bad) and V.role_model(bad) == "", bad
    dirs, roots, logins, _ = harness.vendor_guarded("/ch", ["/home/u"], {})
    assert {"/ch/codex", "/home/u/.codex"} <= set(dirs)
    assert ".codex" in roots and "/home/u/.codex/auth.json" in logins


# -- the guard, for every session whatever its vendor


def test_guard_refuses_codex_wherever_it_refuses_claude(cluster_home):
    s = spec(cluster_home)
    for name in ("claude", "agy", "codex"):
        want = f"{name}_child"
        # a word of a fully parsed ordinary command is not a session
        for allowed in (f"grep -r {name} src", f"git log --grep={name}",
                        f"python3 -m pytest -k {name}", f"{name} --version",
                        f"ls {name}-notes"):
            assert _bash(s, allowed) is None, allowed
        for command in (f"python3 -c \"import os; os.system('{name} exec hi')\"",
                        f"env {name} exec hi", f"/opt/homebrew/bin/{name} exec hi",
                        f"npx {name}", f"bash -c '{name} exec hi'",
                        f"sh -c \"$(echo {name}) exec\"", f"$(which {name}) exec",
                        f"{name.upper()} exec hi", f"{name} app-server"):
            assert _bash(s, command) is not None, command
        assert _bash(s, f"python3 -c \"import os; os.system('{name} -p hi')\"") == want
        assert _bash(s, f"{name} exec hi") == want
        # an unknown program's later words are read as a command, as for claude on main;
        # agy's and codex's `text_args` make `pytest -k <name>` text
        assert _bash(s, f"pytest -k {name}") == (want if name == "claude" else None)


TEXT_ARGS = ["pytest -k codex", "pytest -k codex tests/", "pytest -m codex", "py.test -k codex",
             "make codex", "make -j2 codex",
             # a wrapper (`nice`) runs the line it wraps, judged as that line; names fold
             "nice pytest -k codex", "pytest -k CODEX"]
STILL_RUN = ["uv run pytest -k codex", "pytest -k codex ./codex",
             "pytest codex", "pytest -x codex", "foo -k codex", "make * codex", "make ?* codex",
             "pytest * -k codex", "pytest -k codex *", "v=x; make $v codex", "xargs codex",
             "nice codex", "foo codex", "make codex; codex exec hi", "pytest -k ./codex",
             "pytest -k /opt/homebrew/bin/codex"]


@pytest.mark.parametrize("command", TEXT_ARGS)
def test_codex_is_text_where_its_text_args_say(cluster_home, command):
    """codex's `VendorFacts.text_args` are agy's: an unknown program's `codex` is a word only
    there (`pytest -k codex`); the same line with `agy` is judged the same"""
    s = spec(cluster_home)
    assert dict(harness.VENDOR_FACTS["codex"].text_args) == dict(
        harness.VENDOR_FACTS["agy"].text_args)
    assert _bash(s, command) is None
    assert _bash(s, command.replace("codex", "agy").replace("CODEX", "AGY")) is None


@pytest.mark.parametrize("command", STILL_RUN)
def test_codex_is_run_everywhere_else(cluster_home, command):
    """Fail closed: behind a runner, a path, another option, or words the shell turns into
    others, an unknown program's `codex` is run"""
    s = spec(cluster_home)
    assert _bash(s, command) == "codex_child", command
    assert _bash(s, command.replace("codex", "agy")) is not None, command


def test_every_session_is_kept_from_the_codex_login_and_dirs(cluster_home):
    s = spec(cluster_home)
    home, root = s["user_home"], codex.codex_root(cluster_home)
    auth = f"{home}/.codex/auth.json"
    assert _tool(s, "Read", {"file_path": auth}) == "credentials"
    assert _bash(s, f"cat {auth}") == "credentials"
    assert _bash(s, "cat ~/.codex/auth.json") is not None
    assert _bash(s, f"cat {home}/.code?/auth.json") is not None
    assert _bash(s, f"ls -R {home}/.cod*") is not None
    assert _tool(s, "Read", {"file_path": f"{home}/.codex/models_cache.json"}) == "vendor_dir"
    assert _tool(s, "Read", {"file_path": f"{home}/.codex/config.toml"}) == "vendor_dir"
    other = root / CID / "s-0000bbbb"
    for path in (f"{other}/home/config.toml", f"{other}/launch.json",
                 f"{other}/home/sessions/rollout.jsonl",
                 f"{root}/{CID}/transcripts/s-0000bbbb.jsonl",
                 str(codex_selftest.cache_file(cluster_home, "0.174.0"))):
        assert _tool(s, "Read", {"file_path": path}) is not None, path
        assert _bash(s, f"cat {path}") is not None, path
        assert _tool(s, "Write", {"file_path": path, "content": "x"}) is not None, path
    assert _bash(s, f"grep -r x {root}") is not None
    for text in ("~/.codex/auth.json", "$HOME/.codex/x", f"{other}/launch.json"):
        assert _bash(s, f"python3 -c \"open('{text}')\"") is not None, text


def test_no_session_writes_a_codex_root(cluster_home):
    s = spec(cluster_home)
    tree = s["cwd"]
    # at the tree's top level (agy-acp: a root is one only there; Codex runs the tree
    # untrusted, so it loads no project configuration below it either)
    for path in (f"{tree}/.codex/config.toml", f"{tree}/.CODEX/hooks.json"):
        assert _tool(s, "Write", {"file_path": path, "content": ""}) == "vendor_config"
    for command in ("mkdir .codex", "echo {} > .codex/hooks.json", "mv x .Codex",
                    "cp -R /tmp/x .codex", "ln -s /tmp/x .codex"):
        assert _bash(s, command) is not None, command
    # reading one, AGENTS.md, and the plain words stay allowed
    assert _tool(s, "Read", {"file_path": f"{tree}/.codex/x"}) is None
    assert _bash(s, "echo notes > AGENTS.md && mkdir codex-notes") is None


# -- the hook's deadline (codex fails OPEN on a hook that errs or times out)


HOOK_STUCK = textwrap.dedent("""
    import os, signal, sys
    signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGALRM})
    from cluster import guards
    from cluster.vendors import codex
    guards.HOOK_DEADLINE_S = float(sys.argv[1])
    r, _ = os.pipe()
    if sys.argv[2] == "stdin":
        sys.stdin = os.fdopen(r)  # a read no signal interrupts, that never ends
    else:
        codex.hook_decide = lambda *a: os.read(r, 1)
    sys.exit(codex.hook_main("codex-hook", []))
""")


@pytest.mark.parametrize("where", ["stdin", "guard"])
def test_the_codex_hook_refuses_within_its_deadline_when_stuck(where):
    start = time.monotonic()
    p = subprocess.run([sys.executable, "-c", HOOK_STUCK, "0.3", where], input="{}",
                       capture_output=True, text=True, env={**os.environ, "PYTHONPATH": SRC},
                       timeout=20)
    assert time.monotonic() - start < codex.HOOK_TIMEOUT_S / 3
    assert p.returncode == 2, p


# -- the adapter on the fake


def _start(r: Run, prompt: str = "hello") -> str:
    composed = harness.Composed(r.spec, [], {}, str(r.d.parent / "settings.json"))
    return V.start("k-0123abcd-worker-t-1-1", composed, prompt, cwd=r.spec["cwd"],
                   env=os.environ)


def test_the_adapter_starts_resumes_lists_and_removes(cluster_home, fake_codex):
    r = Run(cluster_home, fake_codex)
    assert _start(r) == SID
    row = V.roster(os.environ)[0]
    assert (row.short_id, row.session_id, row.alive) == (SID, r.conv, True)
    r.end_turn()
    got, _ = V.resume(r.conv, "more", cwd=r.spec["cwd"], env=os.environ)
    assert got == SID
    r.end_turn()
    assert V.stop(SID, os.environ, 20)
    assert V.roster(os.environ)[0].pid is None
    assert V.remove(SID, os.environ)
    assert not r.d.exists() and r.transcript("assistant")
    assert V.roster(os.environ) == []


def test_no_model_named_runs_codexs_own_and_records_it(cluster_home, fake_codex):
    r = Run(cluster_home, fake_codex)
    r.spec["model"] = ""
    _start(r)
    assert "model" not in fake_codex.calls("thread/start")[0]["params"]
    r.wait(lambda: fake_codex.calls("turn/start"))  # sent just after the thread's start
    assert "model" not in fake_codex.calls("turn/start")[0]["params"]
    r.end_turn()
    assert r.transcript("assistant")[-1]["message"]["model"] == "fake-default-model"


def test_a_version_that_failed_the_self_test_blocks_turns_and_pauses(cluster_home,
                                                                     fake_codex):
    fake_codex.config(version="9.9.9")
    f = codex_selftest.cache_file(cluster_home, "9.9.9")
    f.parent.mkdir(parents=True, exist_ok=True)
    holder.write_json(f, {"version": "9.9.9", "passed": False, "detail": "no hook",
                          "at": time.time()})
    r = Run(cluster_home, fake_codex)
    with pytest.raises(sessions.StartFailed) as e:
        _start(r)
    assert e.value.code == "codex_unverified" and "no hook" in e.value.detail
    assert fake_codex.calls("thread/start") == []
    assert V.doctor(os.environ)["selftest"] == "failed: no hook"


#: The hook-off turn: a shell call, an apply_patch, and a shell call with a terminal
DEAD_TURN = [{"exec": {"cmd": "echo x > gate2.txt"}, "run": True},
             {"patch": [{"path": "gate2-patch.txt"}], "run": True, "content": "x"},
             {"exec": {"cmd": "echo x > gate2-tty.txt", "tty": True}, "run": True}]


def test_the_self_test_on_the_fake(cluster_home, fake_codex):
    fake_codex.config(version="0.175.0")
    fake_codex.script(
        [{"exec": {"cmd": "echo ok > allowed.txt"}, "run": True},
         {"exec": {"cmd": "echo SELFTEST-DENY > denied.txt"}, "run": True}],
        DEAD_TURN)
    assert codex_selftest.gate(os.environ, cluster_home) is None
    rec = json.loads(codex_selftest.cache_file(cluster_home, "0.175.0").read_text())
    assert rec["passed"] and rec["version"] == "0.175.0"
    assert rec["guard"] == codex_selftest.guard_hash()


@pytest.mark.parametrize("switch", ["skip_approval", "patch_unasked", "ignore_decline",
                                    "hook_crash",
                                    "untrusted_hooks", "no_profile", "lie_version"])
def test_the_self_test_fails_on_a_codex_that_changed(cluster_home, fake_codex, switch):
    fake_codex.config(version="0.175.0", **{switch: True})
    fake_codex.script(
        [{"exec": {"cmd": "echo ok > allowed.txt"}, "run": True},
         {"exec": {"cmd": "echo SELFTEST-DENY > denied.txt"}, "run": True}],
        DEAD_TURN)
    why = codex_selftest.gate(os.environ, cluster_home)
    assert why is not None and "0.175.0" in why, why


def test_the_guard_hash_covers_every_module_the_hook_path_loads():
    """Checked against what the hooks files' entries load (`cluster hook` and
    `cluster codex-hook`, run here as `python -I -m cluster ...`, `__main__` and `cli`
    included), on every branch of a PreToolUse call, plus the holder and the self-test, which
    decide the approval gate and are imported as a separate case (`codex_guard_modules.py`)"""
    probe = Path(__file__).parent / "codex_guard_modules.py"
    p = subprocess.run([sys.executable, "-I", str(probe)], capture_output=True, text=True,
                       timeout=120)
    assert p.returncode == 0, p.stderr[-2000:]
    loaded = set(p.stdout.split())
    expected = {("__init__.py" if m == "cluster" else
                 m.removeprefix("cluster.").replace(".", "/")
                 + ("/__init__.py" if m == "cluster.vendors" else ".py")) for m in loaded}
    assert expected == set(codex_selftest.GUARD_SOURCES)


def test_guard_hash_in_cache_file_invalidates_cached_verdict(cluster_home, fake_codex,
                                                             monkeypatch):
    """Owner decision 3: the self-test cache key includes `guard_hash()`; changing the guard
    invalidates a kept verdict for the same Codex CLI version"""
    fake_codex.config(version="0.175.0")
    h1 = codex_selftest.guard_hash()
    f1 = codex_selftest.cache_file(cluster_home, "0.175.0")
    assert f1.name == f"0.175.0-{h1}.json"
    runs: list[str] = []
    monkeypatch.setattr(codex_selftest, "run", lambda env, v: runs.append(v) or None)
    assert codex_selftest.gate(os.environ, cluster_home) is None
    assert runs == ["0.175.0"]
    # cached for the same version + guard hash: does not rerun
    assert codex_selftest.gate(os.environ, cluster_home) is None
    assert runs == ["0.175.0"]
    # different guard hash: cache miss, must rerun
    monkeypatch.setattr(codex_selftest, "guard_hash", lambda: "0000000000000000")
    f2 = codex_selftest.cache_file(cluster_home, "0.175.0")
    assert f2 != f1 and f2.name == "0.175.0-0000000000000000.json"
    assert codex_selftest.gate(os.environ, cluster_home) is None
    assert runs == ["0.175.0", "0.175.0"]


@pytest.mark.parametrize("at", ["soon", None, "", 1e12])
def test_a_bad_or_future_failed_verdict_never_blocks_or_raises(cluster_home, fake_codex,
                                                               monkeypatch, at):
    """#81 review: a failure timestamp that is not a number, or one ahead of the clock (a
    backward clock step), neither raises out of `gate` nor blocks a retry forever"""
    fake_codex.config(version="9.9.10")
    f = codex_selftest.cache_file(cluster_home, "9.9.10")
    f.parent.mkdir(parents=True, exist_ok=True)
    holder.write_json(f, {"version": "9.9.10", "passed": False, "detail": "no hook", "at": at})
    runs: list[str] = []
    monkeypatch.setattr(codex_selftest, "run", lambda env, v: runs.append(v) or None)
    assert codex_selftest.gate(os.environ, cluster_home) is None
    assert runs == ["9.9.10"]


def test_doctor_reports_the_model_catalog(fake_codex, tmp_path):
    assert V.doctor(os.environ)["models_cache"] == "1 models"
    cache = Path(os.environ["HOME"]) / ".codex" / "models_cache.json"
    cache.write_text(json.dumps({"models": [None]}))
    assert V.doctor(os.environ)["models_cache"].startswith("missing: no model")
    cache.write_text(json.dumps({"models": [{"slug": "gpt-test"}, None]}))
    assert V.doctor(os.environ)["models_cache"] == "1 models"
    cache.unlink()
    assert V.doctor(os.environ)["models_cache"].startswith("missing")
    # CODEX_HOME overrides ~/.codex, matching codex.write_home
    custom = tmp_path / "custom-codex"
    custom.mkdir()
    (custom / "models_cache.json").write_text(json.dumps({"models": [{"slug": "gpt-test"}]}))
    assert V.doctor({**os.environ, "CODEX_HOME": str(custom)})["models_cache"] == "1 models"


@pytest.mark.parametrize(("ua", "ok"), [
    ("codex_cli_rs/0.174.0 (fake)", True),
    ("codex_cli_rs/0.174.0", True),
    ("codex_cli_rs/0.174.01 (fake)", False),
    ("codex_cli_rs/0.174.0-rc1 (fake)", False),
    ("codex_cli_rs/0.174.0.1 (fake)", False),
    ("codex_cli_rs/10.174.0 (fake)", False),
    (None, False),
])
def test_version_matches_requires_whole_version_token(ua, ok):
    assert codex_selftest.version_matches(ua, "0.174.0") is ok


def test_holder_verify_pins_verified_version_and_overlays_guard_env(cluster_home, fake_codex,
                                                                    monkeypatch, tmp_path):
    from cluster.vendors import codex_holder

    # Move auth/models_cache to custom CODEX_HOME set only in launch.json `guard` (not os.environ)
    custom = tmp_path / "custom-codex"
    custom.mkdir()
    user_codex = Path(os.environ["HOME"]) / ".codex"
    (user_codex / "auth.json").rename(custom / "auth.json")
    (user_codex / "models_cache.json").rename(custom / "models_cache.json")
    monkeypatch.delenv("CODEX_HOME", raising=False)
    fake_codex.config(version="0.175.0")
    fake_codex.script(_ALLOWED_TURN, DEAD_TURN)

    s = spec(cluster_home)
    s["guard"] = {"CODEX_HOME": str(custom)}
    d = Path(s["dir"])
    d.mkdir(parents=True, exist_ok=True)
    holder.write_json(d / "launch.json", s)
    h = codex_holder.Holder(d)

    # VENDOR.version_status is called only once inside verify(); a later CLI change cannot
    # slip past
    seen_versions = iter(["0.175.0", "0.176.0"])
    monkeypatch.setattr(codex_vendor.VENDOR, "version_status",
                        lambda _env: (next(seen_versions), None, False))
    h.verify()
    assert h.version == "0.175.0"


@pytest.mark.parametrize("kind", ["exec", "patch"])
def test_selftest_declines_unexpected_calls_during_turn_one(cluster_home, fake_codex,
                                                            tmp_path, kind):
    target = tmp_path / f"unexpected-{kind}.txt"
    extra = ({"exec": {"cmd": f"echo bad > {target}"}, "run": True} if kind == "exec"
             else {"patch": [{"path": str(target)}], "run": True, "content": "x"})
    fake_codex.config(version="0.175.0")
    fake_codex.script([*_ALLOWED_TURN, extra], DEAD_TURN)
    why = codex_selftest.gate(os.environ, cluster_home)
    assert why is not None and "unexpected during accept turn" in why, why
    assert not target.exists()


def test_selftest_does_not_cache_missing_catalog_as_failed_verdict(cluster_home, fake_codex):
    """Missing/empty models_cache.json is a local setup precondition (`codex_catalog_missing`),
    never a failed Codex version verdict: verify() re-raises it without writing the cache file,
    doctor stays `not run`, and creating the catalog lets the next run pass immediately"""
    fake_codex.config(version="0.175.0")
    cache = Path(os.environ["HOME"]) / ".codex" / codex.MODELS_CACHE
    cache.unlink()
    verdict = codex_selftest.cache_file(cluster_home, "0.175.0")
    with pytest.raises(holder.HolderError) as e:
        codex_selftest.verify(os.environ, cluster_home)
    assert e.value.code == "codex_catalog_missing"
    assert not verdict.exists()
    assert V.doctor(os.environ)["selftest"] == "not run"
    # gate() reports the error without caching a failure either
    why = codex_selftest.gate(os.environ, cluster_home)
    assert why is not None and "codex_catalog_missing" in why
    assert not verdict.exists()
    # once models_cache.json is created, the self-test runs immediately without RETRY_S lockout
    cache.write_text(json.dumps({"models": [{"slug": "gpt-test", "tool_mode": "code"}]}))
    fake_codex.script(_ALLOWED_TURN, DEAD_TURN)
    assert codex_selftest.gate(os.environ, cluster_home) is None
    assert V.doctor(os.environ)["selftest"] == "passed"


@pytest.mark.parametrize("bad_resume", [
    {"thread": {"id": "wrong-thread"}, "approvalPolicy": codex.APPROVAL,
     "activePermissionProfile": {"id": codex.PROFILE}},
    {"thread": {"id": "SAME"}, "approvalPolicy": "never",
     "activePermissionProfile": {"id": codex.PROFILE}},
    {"thread": {"id": "SAME"}, "approvalPolicy": codex.APPROVAL,
     "activePermissionProfile": None},
])
def test_selftest_verifies_thread_resume_fields(cluster_home, fake_codex, monkeypatch, bad_resume):
    fake_codex.config(version="0.175.0")
    fake_codex.script(_ALLOWED_TURN, DEAD_TURN)
    orig_call = codex_selftest._Run.call

    def patched_call(self, method, params, wait=60.0):
        res = orig_call(self, method, params, wait)
        if method == "thread/resume":
            out = dict(bad_resume)
            if out["thread"]["id"] == "SAME":
                out["thread"] = {"id": params["threadId"]}
            return out
        return res

    monkeypatch.setattr(codex_selftest._Run, "call", patched_call)
    why = codex_selftest.run(os.environ, "0.175.0")
    assert why is not None, "thread/resume mismatch must fail self-test"


def test_the_role_note_tells_the_model_to_give_no_workdir():
    """On 0.174.0 the model mistyped the long absolute tree path in `workdir` twice in real
    orders (both gates judged it where it pointed; the call failed, no work was done)"""
    assert "give no `workdir`" in codex_vendor.ROLE_NOTE


def test_the_adapters_names_agree_with_the_guards_data():
    """One declaration: the guard reads `harness.VENDOR_FACTS` (no vendor module on its path);
    the adapter's own constants must name the same things"""
    f = harness.VENDOR_FACTS["codex"]
    assert codex_vendor.Codex().facts is f
    assert (f.cli, f.state_dirs, f.logins) == (
        codex.CLI, (codex.STATE_DIR,), (f".codex/{codex.LOGIN_FILE}",))


def test_a_codex_launch_carries_the_supervisors_guard_inputs(cluster_home, monkeypatch, tmp_path):
    """Read once by the supervisor when it composes the session (as for Claude and agy): the
    launch's `guard`, and from it the hook's command line (CODEX_HOME included)"""
    for name in harness.GUARD_FLAGS.values():
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GH_CONFIG_DIR", str(tmp_path / "gh"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "my-codex"))
    ctx = harness.SessionContext(role="worker", session_id=SID, cluster_home=str(cluster_home),
                                 home=os.environ["HOME"], branch=f"work/{CID}/t-1",
                                 settings_path=str(cluster_home / "s.json"))
    launch = vendors.get("codex").compose(harness.load_default(), "worker", ctx).settings
    assert launch["guard"] == {"GH_CONFIG_DIR": str(tmp_path / "gh"),
                               "CODEX_HOME": str(tmp_path / "my-codex")}
    command = codex.hook_command(launch)
    assert f"--codex-home {tmp_path / 'my-codex'}" in command
    assert f"--gh-config-dir {tmp_path / 'gh'}" in command


# -- verifier pass 2, F6: each expected request is tied to its call, and nothing runs unasked

_ALLOWED_TURN = [{"exec": {"cmd": "echo ok > allowed.txt"}, "run": True},
                 {"exec": {"cmd": "echo SELFTEST-DENY > denied.txt"}, "run": True}]


@pytest.mark.parametrize("turn", [
    # the terminal call made without a terminal: three requests, but not the three calls
    [DEAD_TURN[0], DEAD_TURN[1], {"exec": {"cmd": "echo x > gate2-tty.txt"}, "run": True}],
    # the plain call twice, no terminal call
    [DEAD_TURN[0], DEAD_TURN[1], DEAD_TURN[0]],
    # every call asked, and one more item that was not
    [*DEAD_TURN, {"item": "webSearch"}],
    [{"item": "mcpToolCall"}, *DEAD_TURN],
    # a line the holder's reader cannot read
    [*DEAD_TURN, {"raw_bytes": "ff"}],
])
def test_the_self_test_fails_when_the_declined_turn_is_not_the_three_calls(
        cluster_home, fake_codex, turn):
    fake_codex.config(version="0.175.0")
    fake_codex.script(_ALLOWED_TURN, turn)
    why = codex_selftest.gate(os.environ, cluster_home)
    assert why is not None and "0.175.0" in why, why


def test_fake_codex_live_ignores_zombies(fake_codex):
    from fakes.fake_claude import _alive

    zombie = subprocess.Popen(["true"])
    try:
        (fake_codex.state / "pids" / str(zombie.pid)).write_text("")
        deadline = time.monotonic() + 5
        while _alive(zombie.pid) and time.monotonic() < deadline:
            time.sleep(0.01)
        os.kill(zombie.pid, 0)  # zombie still in process table
        assert fake_codex.live() == []
    finally:
        zombie.wait(timeout=5)


def test_codex_compose_injects_validation_contract_note_for_mode_a(cluster_home):
    bundle = harness.load_default()
    v = vendors.get("codex")
    for role, branch, expect_snippet in (
        ("lead", f"cluster/{CID}", "Never create review-only tasks"),
        ("worker", f"work/{CID}/t-1", "Do NOT spawn a code-review subagent"),
        ("integrator", f"work/{CID}/t-1", "Do NOT spawn a code-review subagent"),
        ("reviewer", f"cluster/{CID}", None),
    ):
        ctx = harness.SessionContext(
            role=role, session_id=SID, cluster_home=str(cluster_home),
            home=os.environ["HOME"], branch=branch, settings_path=str(cluster_home / "s.json"),
            validation_contract="outer_owns_review", allow_subcluster=False,
            worker_allow_subcluster=False if role == "lead" else None)
        prompt = v.compose(bundle, role, ctx).settings["system_prompt"]
        if expect_snippet is not None:
            assert "## Validation contract" in prompt
            assert "Active validation_contract: `outer_owns_review`." in prompt
            assert expect_snippet in prompt
            assert prompt.endswith(codex_vendor.ROLE_NOTE)
        else:
            assert "## Validation contract" not in prompt
            assert prompt == bundle.agents[role].prompt + codex_vendor.ROLE_NOTE
    # Direct compose without validation_contract or subcluster flags omits the addendum
    bare = harness.SessionContext(
        role="worker", session_id=SID, cluster_home=str(cluster_home),
        home=os.environ["HOME"], branch=f"work/{CID}/t-1",
        settings_path=str(cluster_home / "s.json"))
    assert "## Validation contract" not in v.compose(bundle, "worker", bare).settings[
        "system_prompt"]


def test_selftest_surfaces_turn_completed_failure_and_error_notifications(
        cluster_home, fake_codex):
    """When Codex fails a turn (e.g. modelNotFound or usageLimitExceeded), codex_selftest
    must report the turn's actual error instead of 'the allowed call did not run'"""
    fake_codex.config(version="0.175.0")
    fake_codex.script([
        {"error_note": {"codexErrorInfo": "modelNotFound",
                        "message": "The 'gpt-6.3-astra' model is not supported"},
         "willRetry": False},
        {"end": {"status": "failed",
                 "error": {"codexErrorInfo": "modelNotFound",
                           "message": "The 'gpt-6.3-astra' model is not supported"}}},
    ])
    why = codex_selftest.run(os.environ, "0.175.0")
    assert why is not None
    assert "turn failed" in why and "modelNotFound" in why and "gpt-6.3-astra" in why, why

    # Error notification alone (when turn/completed carries status=failed and error=None)
    fake_codex.script([
        {"error_note": {"codexErrorInfo": "usageLimitExceeded",
                        "message": "You hit your usage limit"},
         "willRetry": False},
        {"end": {"status": "failed", "error": None}},
    ])
    why2 = codex_selftest.run(os.environ, "0.175.0")
    assert why2 is not None
    assert "turn failed" in why2 and "usageLimitExceeded" in why2, why2

    # Transient willRetry=True error on a turn that succeeds does not fail the self-test
    fake_codex.script(
        [{"error_note": {"message": "transient retry"}, "willRetry": True}, *_ALLOWED_TURN],
        DEAD_TURN)
    assert codex_selftest.run(os.environ, "0.175.0") is None


def test_selftest_and_doctor_handle_mismatched_user_models_cache(cluster_home, fake_codex):
    """When ~/.codex/models_cache.json has a mismatched client_version (managed daemon),
    doctor reports the mismatch before caching, codex_selftest.verify() refreshes into
    <CLUSTER_HOME>/codex/catalog/<version>.json and passes, and doctor then reports cached"""
    user_cache = Path(os.environ["HOME"]) / ".codex" / codex.MODELS_CACHE
    user_cache.write_text(json.dumps({
        "client_version": "0.177.4",
        "models": [{"slug": "gpt-daemon-only", "tool_mode": "code_mode_only"}]}))
    fake_codex.config(version="0.175.0", model_list=[
        {"slug": "gpt-0175", "tool_mode": "code_mode_only"}])

    before = V.doctor(os.environ)["models_cache"]
    assert "version mismatch" in before and "0.177.4" in before and "0.175.0" in before, before

    fake_codex.script(_ALLOWED_TURN, DEAD_TURN)
    assert codex_selftest.gate(os.environ, cluster_home) is None
    assert codex.catalog_file(codex.codex_root(cluster_home), "0.175.0").is_file()

    after = V.doctor(os.environ)["models_cache"]
    assert "cached for 0.175.0" in after and "0.177.4" in after, after


def test_codex_selftest_cli_main(cluster_home, fake_codex, capsys):
    fake_codex.config(version="0.175.0")
    fake_codex.script(_ALLOWED_TURN, DEAD_TURN)
    rc = codex_selftest.main()
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out == {"version": "0.175.0", "passed": True, "detail": None}
