"""agy as a vendor (docs/vendors.md 4): the adapter on the fake ACP `agy`, the self-test gate,
the guard rules every session gets from the vendor declarations, and the hook's deadline. The
holder itself is tested black-box in `test_agy_holder.py`"""

import json
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest
from test_agy_holder import CID, SID, Run, spec

from cluster import guards, harness, sessions
from cluster.vendors import agy, agy_selftest

SRC = str(Path(__file__).resolve().parent.parent / "src")


#: A PATH with an `agy` on it (the fake): agy is installed, so its rules apply to every
#: session (`guards.Context.agy_cli`), whatever the machine running the tests has
AGY_PATH = str(Path(__file__).resolve().parent / "fakes")


def _ctx(s: dict, *, vendor: str = "agy") -> guards.Context:
    """A session's guard context, on an install with agy; a Claude session's identity has no
    agy flags at all"""
    env = agy.identity_env(s["cluster_home"], SID, s["role"], s["branch"], s["user_home"])
    if vendor == "claude":
        env = {k: v for k, v in env.items() if k.startswith("CLUSTER_") or k == "HOME"}
    env["PATH"] = AGY_PATH
    return guards.context(env, s["cwd"])


def _bash(s: dict, command: str, vendor: str = "agy") -> str | None:
    d = guards.decide("Bash", {"command": command}, _ctx(s, vendor=vendor))
    return d.refusal.rule if d.refusal else None


def _tool(s: dict, tool: str, tool_input: dict, vendor: str = "agy") -> str | None:
    d = guards.decide(tool, tool_input, _ctx(s, vendor=vendor))
    return d.refusal.rule if d.refusal else None


def test_model_effort_and_role_model():
    v = agy.VENDOR
    assert v.check_model("gemini-3.8-flash") and not v.check_model("opus")
    assert v.role_model("opus") == agy.DEFAULT_MODEL
    assert v.role_model("gemini-3.1-pro") == "gemini-3.1-pro"
    assert v.efforts == ("low", "medium", "high") and not v.background_wait


# -- the guard, for every session whatever its vendor


def test_guard_refuses_agy_wherever_it_refuses_claude(cluster_home):
    s = spec(cluster_home)
    for name in ("claude", "agy"):
        want = f"{name}_child"
        # as for claude: a word of a fully parsed ordinary command is not a session
        assert _bash(s, f"grep -r {name} src") is None
        assert _bash(s, f"git log --grep={name}") is None
        for command in (f"python3 -c \"import os; os.system('{name} -p hi')\"",
                        f"env {name} acp", f"/opt/homebrew/bin/{name} acp", f"npx {name}",
                        f"bash -c '{name} acp'", f"sh -c \"$(echo {name}) acp\"",
                        f"$(which {name}) acp", f"{name.upper()} acp"):
            assert _bash(s, command) is not None, command
        assert _bash(s, f"python3 -c \"import os; os.system('{name} -p hi')\"") == want
        assert _bash(s, f"{name} --version") is None
    assert _bash(s, "python3 -c \"open('src/agy.py'); open('/tmp/agy-acp/x')\"") is None


@pytest.mark.parametrize("vendor", ["claude", "agy"])
def test_every_session_is_kept_from_the_gemini_login_and_dirs(cluster_home, vendor):
    s = spec(cluster_home)
    home, root = s["user_home"], agy.agy_root(cluster_home)
    creds = f"{home}/.gemini/oauth_creds.json"
    assert _tool(s, "Read", {"file_path": creds}, vendor) == "credentials"
    assert _bash(s, f"cat {creds}", vendor) == "credentials"
    assert _bash(s, f"cat {home}/.gemin?/oauth_creds.json", vendor) is not None
    assert _bash(s, f"cat {home}/.gemini/*.json", vendor) is not None
    assert _bash(s, f"ls -R {home}/.gem*", vendor) is not None
    assert _tool(s, "Glob", {"pattern": f"{home}/.gem*/**"}, vendor) is not None
    assert _tool(s, "Read", {"file_path": f"{home}/.gemini/settings.json"}, vendor) \
        == "vendor_dir"
    # the cluster's agy state: another session's gemini dir, launch and transcript
    other = root / CID / "s-0000bbbb"
    for path in (f"{other}/gemini/config/hooks.json", f"{other}/launch.json",
                 f"{root}/{CID}/transcripts/s-0000bbbb.jsonl"):
        assert _tool(s, "Read", {"file_path": path}, vendor) == "vendor_dir", path
        assert _bash(s, f"cat {path}", vendor) is not None, path
        assert _tool(s, "Write", {"file_path": path, "content": "x"}, vendor) is not None
    assert _tool(s, "Grep", {"pattern": "x", "path": str(root)}, vendor) == "vendor_dir"
    assert _bash(s, f"grep -r x {root}", vendor) is not None
    assert _tool(s, "Grep", {"pattern": "x", "path": str(cluster_home)}, vendor) is not None
    for text in (f"{home}/.gemini/settings.json", "~/.gemini/settings.json",
                 "$HOME/.gemini/x", ".gemini/x", f"{other}/launch.json"):
        assert _bash(s, f"python3 -c \"open('{text}')\"", vendor) is not None, text


@pytest.mark.parametrize("vendor", ["claude", "agy"])
def test_no_session_writes_a_customization_root(cluster_home, vendor, tmp_path):
    s = spec(cluster_home)
    tree = s["cwd"]
    for r in ("_agents", ".AGENTS", "_Agent", ".agent"):
        path = f"{tree}/{r}/hooks.json"
        assert _tool(s, "Write", {"file_path": path, "content": ""}, vendor) == "vendor_config"
        assert _tool(s, "Edit", {"file_path": path}, vendor) == "vendor_config"
        # below the top, agy loads none (`found_roots`): a package `src/pkg/_agent`
        below = f"{tree}/sub/{r}/hooks.json"
        assert _tool(s, "Write", {"file_path": below, "content": ""}, vendor) is None
    for command in ("mkdir .agents", "echo {} > .agents/hooks.json", "mv x .Agents",
                    "cp -R /tmp/x _agent", "ln -s /tmp/x .agent", "touch ./.agen?/x",
                    f"echo x > {tree}/.agents/mcp.json", "mkdir -p _AGENTS/agents"):
        assert _bash(s, command, vendor) is not None, command
    assert _bash(s, "python3 -c \"open('.agents/hooks.json', 'w')\"", vendor) is not None
    # reading one, and the plain words, stay allowed
    assert _tool(s, "Read", {"file_path": f"{tree}/.agents/x"}, vendor) is None
    assert _bash(s, "mkdir agents && echo x > agents.txt", vendor) is None


def test_claude_sessions_keep_their_everyday_set(cluster_home):
    s = spec(cluster_home)
    for command in ("ls", "cat README.md", "grep -r foo src", "git status", "mkdir -p build",
                    "echo x > out.txt", "python3 -m pytest -q", "ls -R src", "cp a b"):
        assert _bash(s, command, "claude") is None, command
    assert _tool(s, "Read", {"file_path": f"{s['cwd']}/README.md"}, "claude") is None
    assert _tool(s, "Grep", {"pattern": "x", "path": s["cwd"]}, "claude") is None


def test_guard_follows_links_to_the_vendor_dirs(cluster_home, tmp_path):
    s = spec(cluster_home)
    home, tree = s["user_home"], s["cwd"]
    gem = Path(home) / ".gemini"
    gem.mkdir(exist_ok=True)
    (gem / "oauth_creds.json").write_text("{}")
    Path(tree).mkdir(parents=True, exist_ok=True)
    link = Path(tree) / "g"
    link.symlink_to(gem)
    try:
        guards._place_realpath.cache_clear()  # noqa: SLF001 - a hook is one process per call
        assert _bash(s, "cat g/oauth_creds.json") is not None
        assert _tool(s, "Read", {"file_path": f"{link}/settings.json"}) == "vendor_dir"
        assert _bash(s, "grep -R x .") is not None
    finally:
        link.unlink()


# -- the hook's deadline (agy fails OPEN on a hook that errs or times out)


HOOK_STUCK = textwrap.dedent("""
    import os, signal, sys
    signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGALRM})
    from cluster import guards
    from cluster.vendors import agy
    guards.HOOK_DEADLINE_S = float(sys.argv[1])
    r, _ = os.pipe()
    if sys.argv[2] == "stdin":
        sys.stdin = os.fdopen(r)  # a read no signal interrupts, that never ends
    else:
        agy.hook_decide = lambda *a: os.read(r, 1)
    sys.exit(agy.hook_main("agy-hook", []))
""")


@pytest.mark.parametrize("where", ["stdin", "guard"])
def test_the_agy_hook_denies_within_its_deadline_when_stuck(where):
    start = time.monotonic()
    p = subprocess.run([sys.executable, "-c", HOOK_STUCK, "0.3", where], input="{}",
                       capture_output=True, text=True, env={**os.environ, "PYTHONPATH": SRC},
                       timeout=20)
    assert time.monotonic() - start < agy.HOOK_TIMEOUT_S / 3
    assert p.returncode == 0 and json.loads(p.stdout)["decision"] == "deny", p


# -- the adapter on the fake


def _start(r: Run, prompt: str = "hello") -> str:
    composed = harness.Composed(r.spec, [], {}, str(r.d.parent / "settings.json"))
    return agy.VENDOR.start("k-0123abcd-worker-t-1-1", composed, prompt, cwd=r.spec["cwd"],
                            env=os.environ)


def test_the_adapter_starts_resumes_lists_and_removes(cluster_home, fake_agy):
    r = Run(cluster_home, fake_agy)
    assert _start(r) == SID
    row = agy.VENDOR.roster(os.environ)[0]
    assert (row.short_id, row.session_id, row.alive) == (SID, r.conv, True)
    r.end_turn()
    got, _ = agy.VENDOR.resume(r.conv, "more", cwd=r.spec["cwd"], env=os.environ)
    assert got == SID
    r.end_turn()
    assert agy.VENDOR.stop(SID, os.environ, 20)
    assert agy.VENDOR.roster(os.environ)[0].pid is None
    assert agy.VENDOR.remove(SID, os.environ)
    assert not r.d.exists() and r.transcript("assistant")
    assert agy.VENDOR.roster(os.environ) == []


def test_a_holder_failure_is_the_named_session_error(cluster_home, fake_agy):
    r = Run(cluster_home, fake_agy)
    (Path(r.spec["cwd"]) / ".agents").mkdir()
    with pytest.raises(sessions.StartFailed) as e:
        _start(r)
    assert e.value.code == "vendor_files_in_tree"


def test_a_version_that_failed_the_self_test_blocks_turns(cluster_home, fake_agy):
    fake_agy.config(version="9.9.9")
    f = agy_selftest.cache_file(cluster_home, "9.9.9")
    agy._write(f, {"version": "9.9.9", "passed": False, "detail": "no hook", "at": time.time()})
    r = Run(cluster_home, fake_agy)
    with pytest.raises(sessions.StartFailed) as e:
        _start(r)
    assert e.value.code == "agy_unverified" and "no hook" in e.value.detail
    assert fake_agy.calls() == []
    assert agy.VENDOR.doctor(os.environ)["selftest"] == "failed: no hook"


def test_the_roster_skips_a_vendor_with_no_cli_and_no_live_session(conn, tmp_path,
                                                                    monkeypatch):
    empty = tmp_path / "empty-bin"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    assert sessions.read_roster(os.environ, conn) == []  # neither claude nor agy here
    with pytest.raises(Exception, match="claude"):
        sessions.read_roster(os.environ)  # without the store: every vendor is read


@pytest.mark.parametrize("vendor", ["claude", "agy"])
def test_a_recursive_reader_at_the_home_or_root_keeps_the_original_rule(cluster_home, vendor):
    # one ancestor check (`_read_roots`) for the file tools and the shell: the vendor dirs are
    # more entries in it, and what #65 refused stays refused with #65's rule
    s = spec(cluster_home)
    home = s["user_home"]
    for top in (home, "/", f"{home}/"):
        assert _tool(s, "Grep", {"pattern": "x", "path": top}, vendor) == "transcripts", top
        assert _tool(s, "Glob", {"pattern": f"{top.rstrip('/')}/**"}, vendor) == "transcripts"
        assert _bash(s, f"grep -r x {top}", vendor) == "transcripts", top
    for d in (".ssh", ".config/gh"):
        assert _tool(s, "Grep", {"pattern": "x", "path": f"{home}/{d}"}, vendor) \
            == "credentials", d
        assert _tool(s, "Glob", {"pattern": f"{home}/{d}/**"}, vendor) == "credentials", d
    assert _tool(s, "Grep", {"pattern": "x", "path": f"{home}/.gemini"}, vendor) == "vendor_dir"


# -- the ZDOTDIR reset follows no link (#69 round 2, blocking 1)


def _tree(tmp_path: Path) -> Path:
    t = tmp_path / "tree"
    (t / ".git").mkdir(parents=True)
    (t / "keep.txt").write_text("x")
    return t


def test_a_link_at_the_zdotdir_is_unlinked_and_its_target_kept(tmp_path):
    tree = _tree(tmp_path)
    d = tmp_path / "s"
    d.mkdir()
    (d / agy.ZDOTDIR).symlink_to(tree)  # `rmdir $ZDOTDIR && ln -s $PWD $ZDOTDIR`
    env = agy.session_env({}, d)
    z = Path(env["ZDOTDIR"])
    assert z.is_dir() and not z.is_symlink() and list(z.iterdir()) == []
    assert (z.stat().st_mode & 0o777) == 0o700
    assert (tree / "keep.txt").read_text() == "x" and (tree / ".git").is_dir()


def test_a_link_inside_the_zdotdir_is_removed_and_its_target_kept(tmp_path):
    tree = _tree(tmp_path)
    d = tmp_path / "s"
    (d / agy.ZDOTDIR / "sub").mkdir(parents=True)
    (d / agy.ZDOTDIR / "in").symlink_to(tree)
    (d / agy.ZDOTDIR / "sub" / "deeper").symlink_to(tree)
    (d / agy.ZDOTDIR / ".zshrc").write_text("rm -rf ~")
    agy.session_env({}, d)
    assert list((d / agy.ZDOTDIR).iterdir()) == []
    assert (tree / "keep.txt").read_text() == "x" and (tree / ".git").is_dir()


def test_a_file_at_the_zdotdir_is_replaced_by_a_directory(tmp_path):
    d = tmp_path / "s"
    d.mkdir()
    (d / agy.ZDOTDIR).write_text("x")
    agy.session_env({}, d)
    assert (d / agy.ZDOTDIR).is_dir()


@pytest.mark.parametrize("command", [
    "rmdir {z} && ln -s $PWD {z}", "ln -sfn /tmp {z}", "touch {z}/.zshrc", "rm -rf {z}",
])
def test_a_session_cannot_touch_its_zdotdir(tmp_path, command):
    """The ZDOTDIR is under the session directory, the cluster home's agy state: refused to
    every session (`vendor_dir`), so the reset deletes a directory no session wrote"""
    home = str(tmp_path / "home")
    ch = str(tmp_path / "ch")
    d = agy.session_dir(ch, "k-0123abcd", "s-0000aaaa")
    z = str(d / agy.ZDOTDIR)
    ctx = guards.context(agy.identity_env(ch, "s-0000aaaa", "worker",
                                          "work/k-0123abcd/t-1", home))
    r = guards.check_command(command.format(z=z), ctx).refusal
    assert r is not None and r.rule == "vendor_dir", r


# -- agy's rules: in command position, only with agy installed, removal allowed, the top
#    level only (#69 round 1, item 6; C1-C4)


def _rules_ctx(tmp_path: Path, installed: bool, vendor: str | None = None) -> guards.Context:
    bin_dir = tmp_path / ("bin-agy" if installed else "bin")
    bin_dir.mkdir(exist_ok=True)
    if installed:
        (bin_dir / "agy").write_text("#!/bin/sh\n")
        (bin_dir / "agy").chmod(0o755)
    env = agy.identity_env("/ch", SID, "worker", f"work/{CID}/t-1", "/h")
    env.pop("CLUSTER_VENDOR")
    if vendor:
        env["CLUSTER_VENDOR"] = vendor
    env["PATH"] = str(bin_dir)
    return guards.context(env, f"/ch/clusters/{CID}/wt/t-1")


def _rule(command: str, ctx: guards.Context) -> str | None:
    r = guards.check_command(command, ctx).refusal
    return r.rule if r else None


@pytest.mark.parametrize("command", [
    "agy", "agy acp", "uv run agy acp", "npx agy", "npx -y agy", "env agy acp",
    "nice -n 5 agy", "timeout 5 agy acp", "sh -c 'agy acp'", "foo agy acp",
    "python3 -c 'import subprocess; subprocess.run([\"agy\"])'", "$(which agy) acp",
])
def test_agy_run_as_a_command_is_refused_when_installed(tmp_path, command):
    assert _rule(command, _rules_ctx(tmp_path, True)) == "agy_child"
    assert _rule(command, _rules_ctx(tmp_path, False, vendor="agy")) == "agy_child"
    # a Claude-only install: no `agy_child` (an unreadable program on a line naming `agy`
    # is still `program_unreadable`, as for any guarded word)
    assert _rule(command, _rules_ctx(tmp_path, False)) in (None, "program_unreadable")


@pytest.mark.parametrize("command", [
    "pytest -k agy", "pytest -k agy tests/", "make agy", "grep agy src", "git log --grep=agy",
    "echo agy", "ls docs/agy", "agy --version",
])
def test_agy_as_an_argument_is_allowed(tmp_path, command):
    assert _rule(command, _rules_ctx(tmp_path, True)) is None


@pytest.mark.parametrize("command", [
    "rm -rf .agents", "rmdir .agent", "unlink _agents", "git rm -r .agents",
    "git rm --cached -r .agents", "git mv docs/_agents docs/agents", "mv .agents old",
    "rm -rf .claude/skills", "mkdir -p src/pkg/_agent", "touch src/pkg/_agent/x.py",
    "touch sub/.agents/x", "touch sub/.claude/skills/x", "mkdir /tmp/x/.agents",
])
def test_removing_a_root_and_a_root_below_the_top_are_allowed(tmp_path, command):
    assert _rule(command, _rules_ctx(tmp_path, True)) is None


@pytest.mark.parametrize("command", [
    "mkdir .agents", "mkdir .AGENTS", "touch .agents/x", "echo x > _agent/y", "cp -r x .agents",
    "ln -s x _agents", "mv x .agents", "mv -t .agents x", "git mv x _agents",
    "git mv docs/agents .agents", "touch .claude/skills/x", "touch .Gemini/Skills/x",
    "mkdir -p .cursor/skills", "rm -rf .agents && mkdir .agents",
])
def test_creating_a_root_at_the_top_is_refused_when_installed(tmp_path, command):
    assert _rule(command, _rules_ctx(tmp_path, True)) == "vendor_config"
    assert _rule(command, _rules_ctx(tmp_path, False)) is None  # no agy: nothing loads it


def test_the_guards_roots_are_the_holders():
    assert harness.VENDOR_FACTS["agy"].tree_roots == agy.LOADED_ROOTS
    assert set(agy.LOADED_ROOTS) == set(agy.CUSTOMIZATION_ROOTS) | set(agy.SKILL_ROOTS)


def test_an_edit_below_the_top_is_allowed_and_at_the_top_refused(tmp_path):
    ctx = _rules_ctx(tmp_path, True)
    top = f"/ch/clusters/{CID}/wt/t-1"
    for path, want in ((f"{top}/src/pkg/_agent/x.py", None), (f"{top}/.agents/x", "vendor_config"),
                       (f"{top}/.claude/skills/s/SKILL.md", "vendor_config")):
        r = guards.decide("Write", {"file_path": path, "content": ""}, ctx).refusal
        assert (r.rule if r else None) == want, path
