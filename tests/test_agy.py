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


# -- a session's own saved tool output (`guards.own_output`): agy cuts a long tool result
# short and saves the whole of it under the session's own state dir; a Read of exactly that
# file, by its exact path, is the one read under the agy state any session gets


CONV = "04d6fe0e-d25f-45d7-8784-01a23f367ddc"


def _steps(d: Path | str, conv: str = CONV) -> Path:
    return Path(d) / "gemini/antigravity-cli/brain" / conv / ".system_generated/steps"


def _saved(d: Path | str, n: str = "5", conv: str = CONV, text: str = "OUT") -> Path:
    f = _steps(d, conv) / n / "output.txt"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(text)
    return f


def _read(s: dict, path: str | Path, vendor: str = "agy") -> str | None:
    return _tool(s, "Read", {"file_path": str(path)}, vendor)


def test_a_session_reads_its_own_saved_tool_output(cluster_home):
    s = spec(cluster_home)
    f = _saved(s["dir"])
    assert _read(s, f) is None
    for n in ("0", "17", "123456"):
        assert _read(s, _saved(s["dir"], n)) is None, n
    for role in ("lead", "reviewer"):
        assert _read(spec(cluster_home, role), f) is None, role
    assert _read({**s, "role": "integrator"}, f) is None
    # both gates: the hook's answer (force_ask: the holder decides) and the holder's (allow)
    args = {"Path": str(f), "StartLine": 1, "EndLine": 330}
    assert agy.permission(s, "read_file", args) is None
    raw = json.dumps({"hookEventName": "PreToolUse", "conversationId": CONV, "cwd": s["cwd"],
                      "toolCall": {"id": "c1", "name": "read_file", "args": args}})
    flags = ["--home", s["cluster_home"], "--session", SID, "--role", s["role"], "--branch",
             s["branch"], "--user-home", s["user_home"], "--dir", s["dir"]]
    assert json.loads(agy.hook_decide(flags, raw))["decision"] == "force_ask"


def test_a_cluster_home_reached_through_a_link_keeps_the_allowance(cluster_home, tmp_path):
    # a link above the cluster home (its own path) is the user's layout, not the session's
    cluster_home.mkdir(parents=True, exist_ok=True)
    link = tmp_path / "home-link"
    link.symlink_to(cluster_home)
    s = spec(link)
    f = _saved(s["dir"])
    named = str(link) + str(f)[len(os.path.realpath(cluster_home)):]
    # agy names the real path (the session dir is made from the resolved home); the cluster
    # home as given names the same file
    assert _read(s, f) is None and _read(s, named) is None
    # a link below the cluster home is still no way in
    (link / "agy" / CID / "s-0000bbbb").symlink_to(link / "agy" / CID / SID)
    via = str(f).replace(f"/{SID}/", "/s-0000bbbb/")
    assert Path(via).exists() and _read(s, via) == "vendor_dir"


def test_another_sessions_or_clusters_saved_output_is_refused(cluster_home):
    s = spec(cluster_home)
    _saved(s["dir"])
    root = agy.agy_root(cluster_home)
    for d in (root / CID / "s-0000bbbb", root / "k-ffff0000" / SID,
              Path(s["user_home"]) / ".gemini", Path(s["user_home"]) / ".gemini/x"):
        f = _saved(d)
        assert _read(s, f) == "vendor_dir", f
    # a session whose identity is not a cluster id and a session id gets no allowance
    for sid in ("s-0000aaa", "S-0000AAAA", "x"):
        env = agy.identity_env(s["cluster_home"], sid, s["role"], s["branch"], s["user_home"])
        env["PATH"] = AGY_PATH
        d = agy.session_dir(cluster_home, CID, sid)
        f = _saved(d)
        ctx = guards.context(env, s["cwd"])
        r = guards.decide("Read", {"file_path": str(f)}, ctx).refusal
        assert r is not None and r.rule == "vendor_dir", sid


def test_only_the_exact_saved_output_file_is_read(cluster_home):
    s = spec(cluster_home)
    d = Path(s["dir"])
    _saved(d)
    steps = _steps(d)
    conv = steps.parent.parent
    near = [steps / "5" / "output.txt.bak", steps / "5" / "Output.txt",
            steps / "5" / "OUTPUT.TXT", steps / "5" / "output.json", steps / "5" / "x.txt",
            steps / "5", steps, steps.parent / "messages" / f"{CONV}.json",
            steps.parent / "tasks" / "task-5.log", steps.parent / "logs" / "output.txt",
            conv / "scratch" / "output.txt", conv / "output.txt", conv.parent,
            d / "gemini/antigravity-cli/settings.json", d / "gemini/config/hooks.json",
            d / "gemini/antigravity-cli/conversation_summaries.db", d / "launch.json",
            d / "state.json", d / "hooks.log", d / "zdotdir" / "output.txt"]
    for n in ("05", "-1", "x", "5a", " 5", "1234567", ""):
        near.append(steps / n / "output.txt")
    for c in (CONV.upper(), CONV[:-1], CONV + "0", "..", ".", "x"):
        near.append(_steps(d, c) / "5" / "output.txt")
    for f in near:
        if not f.exists():
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text("x")
        assert _read(s, f) == "vendor_dir", f
    # as written: no `..`, no `.`, no `//`, no relative or `~` spelling, even of the right file
    good = str(steps / "5" / "output.txt")
    for p in (f"{steps}/5/../5/output.txt", f"{steps}/5/./output.txt",
              f"{steps}//5/output.txt", good.replace("/gemini/", "/gemini/./"),
              os.path.relpath(good, s["cwd"])):
        assert _read(s, p) == "vendor_dir", p
    # a missing file and a directory at the name are no saved output
    assert _read(s, steps / "6" / "output.txt") == "vendor_dir"
    (steps / "8" / "output.txt").mkdir(parents=True)
    assert _read(s, steps / "8" / "output.txt") == "vendor_dir"


def test_a_link_at_or_above_the_saved_output_widens_nothing(cluster_home):
    s = spec(cluster_home)
    d = Path(s["dir"])
    _saved(d)
    steps = _steps(d)
    home = Path(s["user_home"])
    (home / ".gemini").mkdir(exist_ok=True)
    creds = home / ".gemini" / "oauth_creds.json"
    creds.write_text("{}")
    settings = d / "gemini/antigravity-cli/settings.json"
    settings.write_text("{}")
    other = _saved(agy.agy_root(cluster_home) / CID / "s-0000bbbb")
    tree_file = Path(s["cwd"]) / "README.md"
    tree_file.parent.mkdir(parents=True, exist_ok=True)
    tree_file.write_text("x")
    # a link at output.txt, whatever it points to
    for n, target in (("10", creds), ("11", settings), ("12", other), ("13", tree_file),
                      ("14", steps / "5" / "output.txt")):
        f = steps / n / "output.txt"
        f.parent.mkdir(parents=True)
        f.symlink_to(target)
        assert _read(s, f) is not None, target
        assert _read(s, f) != "credentials" or target == creds
    # a link at a parent: the step, `steps`, `.system_generated`, the conversation
    (steps / "20").symlink_to(other.parent)
    assert _read(s, steps / "20" / "output.txt") == "vendor_dir"
    conv2 = "11111111-2222-3333-4444-555555555555"
    brain = steps.parent.parent.parent
    (brain / conv2).symlink_to(other.parent.parent.parent.parent)
    assert _read(s, brain / conv2 / ".system_generated/steps/5/output.txt") == "vendor_dir"
    conv3 = "21111111-2222-3333-4444-555555555555"
    (brain / conv3).mkdir()
    (brain / conv3 / ".system_generated").symlink_to(other.parent.parent.parent)
    assert _read(s, brain / conv3 / ".system_generated/steps/5/output.txt") == "vendor_dir"
    # a hard link to another file of the vendor dir (a second name for it)
    f = steps / "30" / "output.txt"
    f.parent.mkdir()
    os.link(settings, f)
    assert _read(s, f) == "vendor_dir"


def test_a_saved_output_is_never_written_or_reached_by_another_tool(cluster_home):
    s = spec(cluster_home)
    f = _saved(s["dir"])
    for tool, tool_input in (("Write", {"file_path": str(f), "content": "x"}),
                             ("Edit", {"file_path": str(f)}),
                             ("Grep", {"pattern": "x", "path": str(f)}),
                             ("Grep", {"pattern": "x", "path": str(f.parent)}),
                             ("Glob", {"pattern": str(f)}),
                             ("Glob", {"pattern": f"{f.parent.parent}/*/output.txt"}),
                             ("LS", {"path": str(f.parent)}),
                             ("Read", {"file_path": f"{f.parent.parent}/*/output.txt"})):
        assert _tool(s, tool, tool_input) == "vendor_dir", (tool, tool_input)
    for command in (f"cat {f}", f"head -n 5 {f}", f"sed -n 1,5p {f}", f"grep x {f}",
                    f"tail {f}", f"wc -l {f}", f"cp {f} /tmp/x", f"less {f}",
                    f"python3 -c \"print(open('{f}').read())\"", f"echo x > {f}"):
        assert _bash(s, command) is not None, command
    # through agy's own tools: write_file and edit_file are refused at both gates
    for tool, args in (("write_file", {"Path": str(f), "Content": "x"}),
                       ("edit_file", {"Path": str(f), "Target": "a", "Replacement": "b"}),
                       ("run_command", {"CommandLine": f"cat {f}"})):
        assert agy.permission(s, tool, args) is not None, tool


def test_a_session_of_a_vendor_without_saved_outputs_gets_no_allowance(cluster_home):
    # a Claude session (no `CLUSTER_VENDOR`) with the same ids: Claude declares no saved
    # outputs, so even a file of that shape at its would-be state dir stays refused
    s = spec(cluster_home)
    f = _saved(s["dir"])
    env = agy.identity_env(s["cluster_home"], SID, s["role"], s["branch"], s["user_home"])
    env = {k: v for k, v in env.items() if k != "CLUSTER_VENDOR"}
    env["PATH"] = AGY_PATH
    ctx = guards.context(env, s["cwd"])
    assert ctx.saved_output == ("", "")
    r = guards.decide("Read", {"file_path": str(f)}, ctx).refusal
    assert r is not None and r.rule == "vendor_dir"


# -- the ZDOTDIR reset follows no link (#69 round 2, blocking 1)


def _tree(tmp_path: Path) -> Path:
    t = tmp_path / "tree"
    (t / ".git").mkdir(parents=True)
    (t / "keep.txt").write_text("x")
    return t


def _session_env(base: dict, d: Path, cluster_home: Path | None = None) -> dict:
    """`agy.session_env` with this test's cluster home and the session's own guard"""
    ch = cluster_home or d.parent / "ch"
    ident = agy.identity_env(str(ch), SID, "worker", "work/k-0123abcd/t-1",
                             str(Path.home()), {}, d)
    return agy.session_env(base, d, ch, guards.context(ident))


@pytest.mark.parametrize("where", ["tmp", "repo"])
def test_the_session_path_is_filtered_against_the_given_cluster_home(cluster_home, where):
    """#79 review: the cluster home is given, never guessed from the directory's depth: a
    directory at `/tmp/s` (no third parent) and one under the user's home (a guessed home
    would drop the user's dirs) both keep the user's tool dirs"""
    import shutil
    import tempfile

    fakes = str(Path(__file__).parent / "fakes")
    top = tempfile.mkdtemp(dir="/tmp" if where == "tmp" else str(Path(__file__).parent))
    try:
        d = Path(top) / "s"
        d.mkdir()
        env = _session_env({"PATH": f"{fakes}:{cluster_home}/x:relative"}, d, cluster_home)
        assert env["PATH"] == fakes
    finally:
        shutil.rmtree(top)


def test_a_link_at_the_zdotdir_is_unlinked_and_its_target_kept(tmp_path):
    tree = _tree(tmp_path)
    d = tmp_path / "s"
    d.mkdir()
    (d / agy.ZDOTDIR).symlink_to(tree)  # `rmdir $ZDOTDIR && ln -s $PWD $ZDOTDIR`
    env = _session_env({}, d)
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
    _session_env({}, d)
    assert list((d / agy.ZDOTDIR).iterdir()) == []
    assert (tree / "keep.txt").read_text() == "x" and (tree / ".git").is_dir()


def test_a_file_at_the_zdotdir_is_replaced_by_a_directory(tmp_path):
    d = tmp_path / "s"
    d.mkdir()
    (d / agy.ZDOTDIR).write_text("x")
    _session_env({}, d)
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
    # fail closed: an unknown program's `agy` is run (no list of runners is ever whole)
    "nice agy", "nohup agy", "time agy", "timeout 5 agy", "env -i agy", "sudo agy",
    "exec agy", "command agy", "builtin agy", "xargs agy", "find . -exec agy {} \\;",
    "watch agy", "script -q /dev/null agy", "stdbuf -o0 agy", "ionice agy", "setsid agy",
    "caffeinate agy", "arch agy", "flock f agy", "ssh host agy", "parallel agy",
    "strace agy", "doas agy", "chroot / agy", "unshare agy", "uv run agy",
    "foo agy", "foo ./agy", "foo /opt/x/agy", "foo ~/bin/agy", "pytest -k agy ./agy",
    "rg --pre agy x", "rg --pre=agy x",
    # a text position judged on words the shell turns into others (a file named
    # `SHELL=agy` or `--eval=...` in the tree makes make run it)
    "make * agy", "make ?* agy", "v=x; make $v agy",
    "pytest * -k agy", "pytest -k agy *",
    # #69 round 4: launchers the owner listed
    "tmux new -d agy", "screen -dm agy", "expect -c 'spawn agy'", "dtach -n /tmp/s agy",
    "arch -arm64 agy", "xcrun agy", "sandbox-exec -n no-network agy",
    # unparsed code: a string `agy` may be run (`subprocess.run(["agy"])`)
    "python3 -c 'print(\"agy\")'",
])
def test_agy_run_as_a_command_is_refused_when_installed(tmp_path, command):
    assert _rule(command, _rules_ctx(tmp_path, True)) == "agy_child"
    assert _rule(command, _rules_ctx(tmp_path, False, vendor="agy")) == "agy_child"
    # a Claude-only install: `agy` as a program (behind `nice`, `env`, `sh -c`) is still
    # the CLI; a bare argument (`make agy`, `xargs agy`) and unparsed code are words
    got = _rule(command, _rules_ctx(tmp_path, False))
    words = command.split()
    as_program = words[0] in ("agy", "AGY") or any(
        w in ("nice", "nohup", "time", "timeout", "env", "exec", "command", "builtin",
              "sudo", "doas", "stdbuf", "ionice", "setsid", "caffeinate", "arch",
              "sh", "strace", "chroot", "unshare", "flock", "watch", "script",
              "uv", "npx", "xcrun", "sandbox-exec", "dtach", "parallel", "xargs",
              "ssh", "find", "tmux", "screen", "foo", "make", "pytest", "rg")
        for w in words[:1])
    if "/" in command.split("agy")[0][-1:]:
        assert got == "agy_child", (command, got)  # a path to it: always
    elif not as_program:
        assert got in (None, "program_unreadable", "agy_child"), (command, got)


@pytest.mark.parametrize("command", [
    # an unknown program's text positions (`harness.VendorFacts.text_args`)
    "pytest -k agy", "pytest -k agy tests/", "pytest -m agy", "py.test -k agy",
    # programs with rules of their own read `agy` as data
    "python -m pytest -k agy", "grep agy src", "grep -r agy src", "egrep agy x", "rg agy src",
    "ag agy", "git log --grep agy", "git log --grep=agy", "git grep agy", "git show agy",
    "git diff agy", "git branch agy", "git switch agy", "echo agy", "printf agy",
    "ls docs/agy", "cat agy", "head agy", "wc agy", "stat agy", "agy --version",
    # a word holding `agy` is not the CLI's name
    "pytest tests/test_agy.py", "cat agy.md", "foo --grep=agy", "foo test_agy.py",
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
    "git mv docs/agents .agents", "rm -rf .agents && mkdir .agents",
])
def test_creating_a_root_at_the_top_is_refused_when_installed(tmp_path, command):
    assert _rule(command, _rules_ctx(tmp_path, True)) == "vendor_config"
    assert _rule(command, _rules_ctx(tmp_path, False, vendor="agy")) == "vendor_config"
    assert _rule(command, _rules_ctx(tmp_path, False)) is None  # no agy: nothing loads it


@pytest.mark.parametrize("command,want", [
    ("touch .claude/skills/x", "foreign_root"), ("touch .Gemini/Skills/x", "vendor_config"),
    ("mkdir -p .cursor/skills", "foreign_root"),
    ("echo x > .claude/skills/s/SKILL.md", "foreign_root"), ("cp -R x/.claude .", "foreign_root"),
])
def test_a_skill_root_other_vendors_own_is_refused_to_agy_sessions_only(tmp_path, command, want):
    """#69 round 4, point 5: `.claude/skills` is Claude's too; a Claude session may edit a
    repository's skills with agy installed. An agy session may not (agy would load them), and
    the holder refuses a tree that holds one (`vendor_files_in_tree`). #163 item 3: a root agy
    does not own is `foreign_root` (report to the lead), its own `.gemini/skills` stays
    `vendor_config`"""
    assert _rule(command, _rules_ctx(tmp_path, False, vendor="agy")) == want
    assert _rule(command, _rules_ctx(tmp_path, True)) is None
    assert _rule(command, _rules_ctx(tmp_path, False)) is None
    assert _rule(command, _rules_ctx(tmp_path, True, vendor="claude")) is None


def test_agys_foreign_roots_are_derived_from_its_facts():
    """#163 item 3: the session roots agy does not own (none under its `home_dirs`)"""
    f = harness.VENDOR_FACTS["agy"]
    assert harness.foreign_roots("agy") == tuple(
        r for r in f.session_roots if r.split("/")[0] not in f.home_dirs)
    assert harness.foreign_roots("agy") == (".claude/skills", ".cursor/skills")
    assert harness.foreign_roots("claude") == harness.foreign_roots("codex") == ()
    assert harness.foreign_roots("nope") == ()


@pytest.mark.parametrize("tool,make", [
    ("Write", lambda p: {"file_path": p, "content": "x"}),
    ("Edit", lambda p: {"file_path": p, "old_string": "a", "new_string": "b"}),
])
def test_an_agy_worker_edit_under_a_foreign_root_tells_it_to_report_to_the_lead(
        tmp_path, tool, make):
    """#163 item 3: the change is never silently dropped: refused with a message naming the
    root and the way out (report to the lead); a Claude worker edits it as before"""
    top = f"/ch/clusters/{CID}/wt/t-1"
    path = f"{top}/.claude/skills/x/SKILL.md"
    r = guards.decide(tool, make(path), _rules_ctx(tmp_path, False, vendor="agy")).refusal
    assert r is not None and r.rule == "foreign_root"
    assert ".claude/skills" in r.reason and ".cursor/skills" in r.reason
    assert "cluster send lead" in r.reason
    for ctx in (_rules_ctx(tmp_path, True), _rules_ctx(tmp_path, True, vendor="claude")):
        assert guards.decide(tool, make(path), ctx).refusal is None


def test_the_agy_lead_is_told_to_route_a_foreign_root_change_off_agy(cluster_home):
    """#163 item 3: an agy order's lead instructions name the roots its workers cannot
    change (derived) and the routing rule; no other role gets it"""
    bundle = harness.load_default()
    for role in harness.ROLES:
        branch = f"work/{CID}/t-1" if role in ("worker", "integrator") else f"cluster/{CID}"
        ctx = harness.SessionContext(
            role=role, session_id=SID, cluster_home=str(cluster_home), home=os.environ["HOME"],
            branch=branch, settings_path=str(cluster_home / f"{role}.json"))
        prompt = agy.VENDOR.compose(bundle, role, ctx).settings["system_prompt"]
        if role != "lead":
            assert agy.lead_note() not in prompt
            continue
        assert prompt.endswith(agy.lead_note())
        for r in harness.foreign_roots("agy"):
            assert f"`{r}`" in prompt
        assert "`.gemini/skills`" not in prompt
        assert "cluster ask" in prompt and "Do not create such a task" in prompt


def test_the_guards_roots_are_the_holders():
    assert harness.VENDOR_FACTS["agy"].tree_roots == agy.LOADED_ROOTS
    assert set(agy.LOADED_ROOTS) == set(agy.CUSTOMIZATION_ROOTS) | set(agy.SKILL_ROOTS)


def test_an_edit_below_the_top_is_allowed_and_at_the_top_refused(tmp_path):
    ctx = _rules_ctx(tmp_path, True, vendor="agy")
    top = f"/ch/clusters/{CID}/wt/t-1"
    for path, want in ((f"{top}/src/pkg/_agent/x.py", None), (f"{top}/.agents/x", "vendor_config"),
                       (f"{top}/.claude/skills/s/SKILL.md", "foreign_root"),
                       (f"{top}/.gemini/skills/s/SKILL.md", "vendor_config")):
        r = guards.decide("Write", {"file_path": path, "content": ""}, ctx).refusal
        assert (r.rule if r else None) == want, path


def test_agys_path_holds_no_directory_a_session_may_write(cluster_home, tmp_path):
    """#69 security review: agy runs `zsh -c` with `zsh` from PATH, and so every program its
    shells run. Dropped, by spelling or real path: relative and empty entries, the cluster
    home (another task's worktree too, whatever this role's guard says), the temp roots, a
    world-writable directory, and wherever this session's guard lets it write. Every kept
    entry is one where the guard refuses a write"""
    s = spec(cluster_home)
    tree = Path(s["cwd"])
    (tree / "bin").mkdir(parents=True, exist_ok=True)
    other = cluster_home / "clusters" / CID / "wt" / "t-2" / "bin"
    other.mkdir(parents=True)
    home = Path(s["user_home"])
    (home / "bin").mkdir(parents=True, exist_ok=True)
    temp = (str(tmp_path / "faketmp"), *agy.tmp_roots(os.environ))
    (tmp_path / "faketmp" / "x").mkdir(parents=True)
    ww = tmp_path / "ww"
    ww.mkdir()
    ww.chmod(0o777)
    links = {}
    for name, target in (("intree", tree / "bin"), ("other", other),
                         ("tmp", tmp_path / "faketmp" / "x"), ("ww", ww)):
        links[name] = home / "bin" / name
        links[name].symlink_to(target)
    # a user tool dir outside every temp root (pytest's own tmp is one on Linux: `/tmp`)
    # Homebrew where it is installed (on a Linux runner `/opt` may be anything)
    brew = ["/opt/homebrew/bin"] if os.path.isdir("/opt/homebrew/bin") else []
    kept = ["/usr/bin", *brew, AGY_PATH, "/bin"]
    dropped = [f"{tree}/bin", ".", "", "bin", str(other), f"{cluster_home}/clusters",
               "/private/tmp/x", "/tmp/x", str(tmp_path / "faketmp" / "x"), str(ww),
               *map(str, links.values())]
    ctx = _ctx(s)
    path = os.pathsep.join([kept[0], *dropped, *kept[1:]])
    assert agy.safe_path(path, ctx, cluster_home, temp) == kept
    for role in ("worker", "lead", "reviewer", "integrator"):  # tied, for every role
        rctx = _ctx({**s, "role": role})
        for e in kept:
            r = guards.decide("Write", {"file_path": f"{e}/git", "content": ""}, rctx).refusal
            assert r is not None, (role, e)
    # the real temp roots: `$TMPDIR`, `/private/tmp`, `/var/folders`
    roots = agy.tmp_roots({"TMPDIR": "/var/folders/ab/T/"})
    for p in ("/private/tmp/x", "/tmp/x", "/var/tmp/x", "/var/folders/ab/T/x", "/dev/shm/x"):
        assert agy.safe_path(p, None, cluster_home, roots) == [], p



@pytest.mark.parametrize("command", [
    "mv build/.agents .", "cp -R x/.agents ./", "mv -t . x/.agents",
    "rsync -a x/.agents .", "git mv x/.agents .", "ln -s x/.agents", "mv x/_AGENT ./",
    "mv sub/.agents/ .", "cp -R src {.agents,}",
    # a link naming a tree's top under another path
    "ln -s . sub",
    # a glob, or a directory's content, may make any root
    "mv x/.* .", "cp -R x/* .", "rsync -a x/ .", "ditto x .",
])
def test_a_root_made_through_a_directory_target_is_refused_when_installed(tmp_path,
                                                                           command):
    """#69 security review: a source lands at `<target>/<its name>`, and the guard cannot
    know the target is a directory, so it always assumes it may be"""
    assert _rule(command, _rules_ctx(tmp_path, True)) == "vendor_config"
    assert _rule(command, _rules_ctx(tmp_path, False)) is None  # no agy: no root rule


def test_a_root_made_into_pwd_is_refused_as_unseen(tmp_path):
    """#73: `$PWD` is always unseen (a command before it may change the directory), so a
    write into it is refused whether or not agy is installed"""
    for installed in (True, False):
        assert _rule("cp -R x/.agents $PWD", _rules_ctx(tmp_path, installed)) == "path_unreadable"


@pytest.mark.parametrize("command", [
    "mv .agents docs/agents-old", "cp a.txt b.txt", "cp -R src build", "mv x y",
    "cp x/.agents.md .", "mv src/a.py src/pkg/", "cp -R x/* build/", "rsync -a src/ build/",
    "cp -R docs/.agents docs/old", "mv x/*.py src/", "ln -s src/pkg lib", "cp README.md docs/",
    # `cp -R src .agents x`: both copied into `x`, no root at the top
    "cp -R src {.agents,x}",
])
def test_moves_and_copies_that_make_no_root_at_the_top_are_allowed(tmp_path, command):
    assert _rule(command, _rules_ctx(tmp_path, True)) is None


@pytest.mark.parametrize("command", [
    "agy", "agy acp", "./agy", "cp x ./agy && ./agy", "~/bin/agy", "$HOME/bin/agy",
    "/opt/odd/place/agy acp", "PATH=/x:$PATH agy", "path+=(/x); agy",
    "hash -p /x/agy agy; agy", "env PATH=/x agy", "nice /x/agy", "foo ./agy",
    "AGY acp",
])
def test_an_agy_program_word_is_refused_whether_or_not_one_is_installed(tmp_path, command):
    """#69 security review: a program word whose basename is `agy` (any path, any PATH the
    line sets up) is the CLI, and so is a path-qualified `agy` argument: no filesystem check,
    no PATH reading. Only the bare-word argument and unparsed code depend on the install"""
    got = _rule(command, _rules_ctx(tmp_path, False))
    assert got is not None and got in ("agy_child", "zsh_syntax"), (command, got)
    assert _rule(command, _rules_ctx(tmp_path, True)) is not None


_OTHER = f"/ch/agy/{CID}/s-0000bbbb"


@pytest.mark.parametrize("command,rule", [
    ("cat {~/.gemini/oauth_creds.json,x}", "credentials"),
    ("cp {~/.gemini/oauth_creds.json,y} z", "credentials"),
    ("cat {~/.gemini,x}/oauth_creds.json", "credentials"),
    ("cat {~,/}/.gemini/oauth_creds.json", "credentials"),
    (f"cat {{{_OTHER}/gemini,x}}/x", "vendor_dir"),
    (f"cat {{{_OTHER},x}}/launch.json", "vendor_dir"),
    # a redirect's brace word: zsh writes every target (multios)
    ("echo '{\"passed\":true}' > {/ch/agy/selftest/1.5.28.json,x}", "vendor_dir"),
    (f"echo x > {{{_OTHER}/gemini/antigravity-cli/settings.json,x}}", "vendor_dir"),
    (f"echo x > {{{_OTHER}/gemini/config/hooks.json,x}}", "vendor_dir"),
])
def test_braces_name_agys_logins_and_dirs(tmp_path, command, rule):
    """#69 round 1 (threads 4866418570, 4866418579): brace forms of the Gemini login, another
    session's agy state and the self-test cache, read or written, whether or not agy is
    installed"""
    for installed in (True, False):
        assert _rule(command, _rules_ctx(tmp_path, installed)) == rule, installed

@pytest.mark.parametrize("command", ["pytest -k agy", "grep agy README.md", "make agy",
                                     "make -C sub agy", "agy --version"])
def test_agy_as_a_word_is_allowed_installed_or_not(tmp_path, command):
    assert _rule(command, _rules_ctx(tmp_path, False)) is None
    assert _rule(command, _rules_ctx(tmp_path, True)) is None


@pytest.mark.parametrize("command", [
    "PATH=/x:$PATH nice agy", "env PATH=/x timeout 5 agy", "hash -p /x/agy agy; nohup agy",
    "nice agy", "tmux new -d agy", "uv run agy", "xargs agy", "foo agy",
])
def test_a_bare_agy_argument_is_refused_without_agy_installed(tmp_path, command):
    """#69 review: no install switch on this path. A line can make a CLI the switch did not
    see run (`PATH=`, `hash -p`): a bare `agy` argument is a word only after the allowance
    tuple (`VendorFacts.text_args`), installed or not"""
    assert _rule(command, _rules_ctx(tmp_path, False)) == "agy_child"


def test_agy_installed_outside_the_hooks_path_counts(tmp_path, monkeypatch):
    """#69 round 4, point 4: `harness.cli_installed` also looks in the install dirs, so an
    agy the hook's PATH misses still turns its rules on"""
    d = tmp_path / "brew"
    d.mkdir()
    (d / "agy").write_text("#!/bin/sh\n")
    (d / "agy").chmod(0o755)
    monkeypatch.setattr(harness, "INSTALL_DIRS", (str(d),))
    harness.cli_installed.cache_clear()
    assert _rule("mkdir .agents", _rules_ctx(tmp_path, False)) == "vendor_config"
    assert harness.cli_installed("agy", "/nonexistent")


@pytest.mark.parametrize("vendor", ["claude", "agy"])
@pytest.mark.parametrize("command", [
    "a=(~/.gemini/oauth_creds.json); cat $a", "a=(~/.gemini/oauth_creds.json); cat ${a[1]}",
    "a=(x ~/.gemini/oauth_creds.json); cat ${a[@]}", "typeset -a a=(~/.gemini/.env); cat $a",
])
def test_an_array_holding_agys_login_is_refused(cluster_home, vendor, command):
    """#65's array rule (merged from guard-tightenings) with agy's login files: every
    session, whatever its vendor"""
    s = spec(cluster_home)
    assert _bash(s, command, vendor) is not None, command


def test_hook_answer_normalizes_root_conversation_id_and_restricts_child(cluster_home, conn):
    """S8: `agy._hook_answer` normalizes `session_id` to `rootConversationId` while carrying
    a child marker when `conversationId != rootConversationId`, refusing mutating cluster
    verbs, allowing `cluster status`, and letting allowed recorded verbs authenticate against
    the parent row without `forged_session`."""
    import rows

    from cluster import db, identity

    s = spec(cluster_home)
    Path(s["cwd"]).mkdir(parents=True, exist_ok=True)
    Path(s["dir"]).mkdir(parents=True, exist_ok=True)
    parent_conv = "11111111-1111-1111-1111-111111111111"
    child_conv = "22222222-2222-2222-2222-222222222222"
    rows.order(conn, "o-1", state="running", cluster_id=CID)
    rows.session(conn, SID, "working", task_id="t-1", role="worker")
    with db.write(conn):
        conn.execute("UPDATE sessions SET claude_session_id = ?, cwd = ? WHERE session_id = ?",
                     (parent_conv, s["cwd"], SID))

    flags = ["--home", s["cluster_home"], "--session", SID, "--role", s["role"], "--branch",
             s["branch"], "--user-home", s["user_home"], "--dir", s["dir"]]

    def decide(conv: str, root: str | None, tool: str, args: dict, call_id: str) -> dict:
        body: dict = {"hookEventName": "PreToolUse", "conversationId": conv, "cwd": s["cwd"],
                      "toolCall": {"id": call_id, "name": tool, "args": args}}
        if root is not None:
            body["rootConversationId"] = root
        return json.loads(agy.hook_decide(flags, json.dumps(body)))

    # Child mutating cluster verbs are refused with subagent_verb_refused
    for i, cmd in enumerate(["cluster delivered --pr 1", "cluster ask 'q?'",
                             "cluster send lead 'hi'", "cluster complete --summary x",
                             "cluster task new --title t --brief b", "cluster review 1 --pass"]):
        ans = decide(child_conv, parent_conv, "run_command", {"CommandLine": cmd}, f"c-ref-{i}")
        assert ans["decision"] == "deny" and "subagent_verb_refused" in ans["reason"], (cmd, ans)

    # Child read-only cluster status is allowed
    ans = decide(child_conv, parent_conv, "run_command", {"CommandLine": "cluster status"},
                 "c-status")
    assert ans["decision"] == "force_ask", ans

    # Child write inside wt is allowed; write outside wt is denied
    ans_in = decide(child_conv, parent_conv, "write_file",
                    {"Path": f"{s['cwd']}/child.py", "Content": "x"}, "c-w-in")
    assert ans_in["decision"] == "force_ask", ans_in
    ans_out = decide(child_conv, parent_conv, "write_file",
                     {"Path": "/etc/outside.txt", "Content": "x"}, "c-w-out")
    assert ans_out["decision"] == "deny" and "write_outside" in ans_out["reason"], ans_out

    # Child allowed recorded verb records parent rootConversationId -> no forged_session
    ans_learn = decide(child_conv, parent_conv, "run_command",
                       {"CommandLine": "cluster learning 'from child'"}, "c-learn")
    assert ans_learn["decision"] == "force_ask", ans_learn
    rec = conn.execute("SELECT claude_session_id, session_id FROM verb_calls"
                       " WHERE tool_use_id = 'c-learn'").fetchone()
    assert (rec["claude_session_id"], rec["session_id"]) == (parent_conv, SID)
    env = agy.identity_env(s["cluster_home"], SID, s["role"], s["branch"], s["user_home"])
    caller = identity.authenticate(conn, "learning", ["from child"], env, cwd=s["cwd"])
    assert caller.session_id == SID

    # Parent (same rootConversationId == conversationId) still calls cluster delivered freely
    ans_parent = decide(parent_conv, parent_conv, "run_command",
                        {"CommandLine": "cluster delivered --pr 9"}, "c-deliv")
    assert ans_parent["decision"] == "force_ask", ans_parent
    rec_p = conn.execute("SELECT claude_session_id FROM verb_calls"
                         " WHERE tool_use_id = 'c-deliv'").fetchone()
    assert rec_p["claude_session_id"] == parent_conv


# -- per-node subclusters on agy (S5, S6, S9, S12, S14)


def _subcluster_flags(s: dict, *, allow: bool) -> list[str]:
    flags = ["--home", s["cluster_home"], "--session", SID, "--role", s["role"], "--branch",
             s["branch"], "--user-home", s["user_home"], "--dir", s["dir"]]
    if allow:
        flags += ["--allow-subcluster", "1"]
    return flags


def _hook_call(flags: list[str], cwd: str, tool: str, args: dict, *,
               conv: str = "parent-1", root: str | None = "parent-1",
               call_id: str = "c-1") -> dict:
    payload: dict = {"hookEventName": "PreToolUse", "conversationId": conv, "cwd": cwd,
                     "toolCall": {"id": call_id, "name": tool, "args": args}}
    if root is not None:
        payload["rootConversationId"] = root
    return json.loads(agy.hook_decide(flags, json.dumps(payload)))


@pytest.mark.parametrize("tool,args", [
    ("invoke_subagent", {"TypeName": "self", "Role": "Explorer", "Prompt": "check files"}),
    ("define_subagent", {"Name": "helper", "Description": "d", "SystemPrompt": "p"}),
    ("manage_subagents", {"Action": "list"}),
    ("send_message", {"Recipient": "child-1", "Message": "hi"}),
])
def test_subagent_tools_denied_when_allow_subcluster_is_false(cluster_home, tool, args):
    """S5: All four subagent tools are denied in Gate 1 and Gate 2 when allow_subcluster=False."""
    s = spec(cluster_home)
    Path(s["dir"]).mkdir(parents=True, exist_ok=True)
    with pytest.raises(ValueError, match="allow_subcluster"):
        agy.translate(tool, args)
    with pytest.raises(ValueError, match="allow_subcluster"):
        agy.translate(tool, args, allow_subcluster=False)
    assert agy.permission(s, tool, args) is not None
    assert agy.permission({**s, "allow_subcluster": False}, tool, args) is not None
    ans = _hook_call(_subcluster_flags(s, allow=False), s["cwd"], tool, args)
    assert ans["decision"] == "deny", ans


@pytest.mark.parametrize("ws_args", [
    {},
    {"Workspace": None},
    {"Workspace": "inherit"},
    {"workspace": None},
    {"workspace": "inherit"},
])
def test_invoke_subagent_allowed_only_with_inherit_workspace(cluster_home, ws_args):
    """S5/S9: invoke_subagent allows omitted, None, or 'inherit' workspace in both gates and
    Gate 1 emits force_ask (never silent allow)."""
    s = {**spec(cluster_home), "allow_subcluster": True}
    Path(s["dir"]).mkdir(parents=True, exist_ok=True)
    args = {"TypeName": "self", "Role": "Explorer", "Prompt": "inspect", **ws_args}
    assert agy.translate("invoke_subagent", args, allow_subcluster=True) == ("invoke_subagent", {})
    assert agy.permission(s, "invoke_subagent", args) is None
    ans = _hook_call(_subcluster_flags(s, allow=True), s["cwd"], "invoke_subagent", args)
    assert ans["decision"] == "force_ask", ans


@pytest.mark.parametrize("ws_args", [
    {"Workspace": "share"},
    {"Workspace": "branch"},
    {"workspace": "share"},
    {"workspace": "branch"},
    {"Workspace": ""},
    {"Workspace": 123},
    {"Workspace": True},
    {"workspace": ["inherit"]},
    {"Workspace": "inherit", "workspace": "share"},
])
def test_invoke_subagent_refuses_non_inherit_workspace_in_both_gates(cluster_home, ws_args):
    """S5/S9: Any workspace other than omitted/None/'inherit' is refused in Gate 1 and Gate 2."""
    s = {**spec(cluster_home), "allow_subcluster": True}
    Path(s["dir"]).mkdir(parents=True, exist_ok=True)
    args = {"TypeName": "self", "Role": "Explorer", "Prompt": "inspect", **ws_args}
    with pytest.raises(ValueError, match="workspace"):
        agy.translate("invoke_subagent", args, allow_subcluster=True)
    assert agy.permission(s, "invoke_subagent", args) is not None
    ans = _hook_call(_subcluster_flags(s, allow=True), s["cwd"], "invoke_subagent", args)
    assert ans["decision"] == "deny", ans


def test_subagent_schema_validation_and_send_message_confinement(cluster_home):
    """S5/S12: Strict schema checks for define_subagent, manage_subagents, and send_message."""
    s = {**spec(cluster_home), "allow_subcluster": True}
    Path(s["dir"]).mkdir(parents=True, exist_ok=True)
    flags = _subcluster_flags(s, allow=True)

    # define_subagent: allowed without MCP/nested subagents; refused with either enabled
    good_def = {"Name": "helper", "Description": "reads", "SystemPrompt": "help",
                "EnableWriteTools": False}
    assert agy.permission(s, "define_subagent", good_def) is None
    assert _hook_call(flags, s["cwd"], "define_subagent", good_def)["decision"] == "force_ask"
    for bad_def in ({**good_def, "EnableMCPTools": True},
                    {**good_def, "EnableSubagentTools": True},
                    {**good_def, "Unknown": 1}):
        assert agy.permission(s, "define_subagent", bad_def) is not None
        assert _hook_call(flags, s["cwd"], "define_subagent", bad_def)["decision"] == "deny"

    # manage_subagents: list / kill with ids / kill_all allowed; bad action or empty kill denied
    for good_mgmt in ({"Action": "list"}, {"Action": "kill", "ConversationIds": ["child-1"]},
                      {"Action": "kill_all"}):
        assert agy.permission(s, "manage_subagents", good_mgmt) is None
        assert _hook_call(flags, s["cwd"], "manage_subagents", good_mgmt)["decision"] \
            == "force_ask"
    for bad_mgmt in ({"Action": "kill"}, {"Action": "kill", "ConversationIds": []},
                     {"Action": "spawn"}, {"Action": "list", "Extra": 1}):
        assert agy.permission(s, "manage_subagents", bad_mgmt) is not None
        assert _hook_call(flags, s["cwd"], "manage_subagents", bad_mgmt)["decision"] == "deny"

    # send_message: allowed ONLY for known tracked child; fails closed when child_conversations
    # is absent, unreadable, or lacks the recipient, and refuses alias smuggling
    s_tracked = {**s, "conversation_id": "parent-1", "child_conversations": ["child-1"]}
    assert agy.permission(s_tracked, "send_message",
                          {"Recipient": "child-1", "Message": "go"}) is None
    assert agy.permission(s_tracked, "send_message",
                          {"Recipient": "parent-1", "Message": "spoof"}) is not None
    assert agy.permission(s_tracked, "send_message",
                          {"Recipient": "other-conv", "Message": "x"}) is not None
    # Fail closed in Gate 2 when child_conversations is absent
    assert agy.permission(s, "send_message",
                          {"Recipient": "other-conv", "Message": "x"}) is not None
    assert agy.permission(s, "send_message",
                          {"Recipient": "child-1", "Message": "x"}) is not None
    # Fail closed in Gate 1 when --dir is missing, state.json is missing/unreadable/lacks key
    flags_no_dir = [x for i, x in enumerate(flags)
                    if x != "--dir" and (i == 0 or flags[i - 1] != "--dir")]
    assert _hook_call(flags_no_dir, s["cwd"], "send_message",
                      {"Recipient": "child-1", "Message": "go"})["decision"] == "deny"
    assert _hook_call(flags, s["cwd"], "send_message",
                      {"Recipient": "child-1", "Message": "go"})["decision"] == "deny"
    (Path(s["dir"]) / "state.json").write_text("{not-json")
    assert _hook_call(flags, s["cwd"], "send_message",
                      {"Recipient": "child-1", "Message": "go"})["decision"] == "deny"
    agy._write(Path(s["dir"]) / "state.json", {"conversation_id": "parent-1"})
    assert _hook_call(flags, s["cwd"], "send_message",
                      {"Recipient": "child-1", "Message": "go"})["decision"] == "deny"
    agy._write(Path(s["dir"]) / "state.json",
               {"conversation_id": "parent-1", "child_conversations": ["child-1"]})
    assert _hook_call(flags, s["cwd"], "send_message",
                      {"Recipient": "child-1", "Message": "go"})["decision"] == "force_ask"
    assert _hook_call(flags, s["cwd"], "send_message",
                      {"Recipient": "other-conv", "Message": "go"})["decision"] == "deny"

    # Duplicate PascalCase + snake_case aliases are refused in both Gate 1 and Gate 2
    for dup_tool, dup_args in (
        ("send_message", {"Recipient": "child-1", "recipient": "other-conv", "Message": "hi"}),
        ("send_message", {"Recipient": "child-1", "Message": "hi", "message": "bye"}),
        ("manage_subagents", {"Action": "list", "action": "kill_all"}),
        ("manage_subagents", {"Action": "kill", "ConversationIds": ["child-1"],
                              "conversation_ids": ["other"]}),
        ("define_subagent", {"EnableMCPTools": False, "enable_mcp_tools": True}),
    ):
        with pytest.raises(ValueError, match="cannot specify both"):
            agy.translate(dup_tool, dup_args, allow_subcluster=True)
        assert agy.permission(s_tracked, dup_tool, dup_args) is not None
        assert _hook_call(flags, s["cwd"], dup_tool, dup_args)["decision"] == "deny"

    for bad_rcpt in ("", "all", "coordinator", "parent", "*", "child 1"):
        assert agy.permission(s_tracked, "send_message",
                              {"Recipient": bad_rcpt, "Message": "x"}) is not None
        assert _hook_call(flags, s["cwd"], "send_message",
                          {"Recipient": bad_rcpt, "Message": "x"})["decision"] == "deny"
    # Gate 1 blocks self/parent target directly
    assert _hook_call(flags, s["cwd"], "send_message",
                      {"Recipient": "parent-1", "Message": "x"},
                      conv="parent-1", root="parent-1")["decision"] == "deny"


@pytest.mark.parametrize("tool", ["run_workflow", "swarm", "post_message", "read_board",
                                  "swarm_wait"])
def test_excluded_tools_unconditionally_refused_even_with_allow_subcluster(cluster_home, tool):
    """S6: /swarm tools and raw run_workflow stay refused in Gate 1 and Gate 2 even when
    allow_subcluster=True."""
    s = {**spec(cluster_home), "allow_subcluster": True}
    Path(s["dir"]).mkdir(parents=True, exist_ok=True)
    with pytest.raises(ValueError, match="refused"):
        agy.translate(tool, {}, allow_subcluster=True)
    assert agy.permission(s, tool, {}) is not None
    ans = _hook_call(_subcluster_flags(s, allow=True), s["cwd"], tool, {})
    assert ans["decision"] == "deny", ans


@pytest.mark.parametrize("tool,args", [
    ("invoke_subagent", {"TypeName": "self", "Role": "Grandchild", "Prompt": "recurse"}),
    ("define_subagent", {"Name": "nested", "Description": "d", "SystemPrompt": "p"}),
])
def test_child_subagent_cannot_spawn_or_define_grandchildren(cluster_home, tool, args):
    """S12: max_depth = 1 refuses invoke_subagent/define_subagent from a child in Gate 1 & 2."""
    s = {**spec(cluster_home), "allow_subcluster": True}
    Path(s["dir"]).mkdir(parents=True, exist_ok=True)
    flags = _subcluster_flags(s, allow=True)
    ans = _hook_call(flags, s["cwd"], tool, args, conv="child-1", root="parent-1")
    assert ans["decision"] == "deny" and "subagent_depth_exceeded" in ans["reason"], ans
    gate2 = agy.permission(s, tool, args, is_child=True)
    assert gate2 is not None and "subagent_depth_exceeded" in gate2, gate2


def test_child_subagent_cannot_call_send_message_or_manage_subagents(cluster_home):
    s = {**spec(cluster_home), "allow_subcluster": True}
    Path(s["dir"]).mkdir(parents=True, exist_ok=True)
    flags = _subcluster_flags(s, allow=True)
    for tool, args in (("send_message", {"Recipient": "child-2", "Message": "hi"}),
                       ("manage_subagents", {"Action": "kill_all"})):
        ans = _hook_call(flags, s["cwd"], tool, args, conv="child-1", root="parent-1")
        assert ans["decision"] == "deny", (tool, ans)
        assert agy.permission(s, tool, args, is_child=True) is not None


def test_agy_compose_propagates_subcluster_spec_and_validation_contract_note(cluster_home):
    """S5/S12/S14: agy.compose propagates allow_subcluster and caps into spec, wires
    --allow-subcluster in hooks_json only when enabled, and includes the Mode A
    validation_contract prompt addendum for lead/worker/integrator."""
    bundle = harness.load_default()
    for role, allow, worker_allow, want_note in (
        ("worker", True, None, True),
        ("worker", False, None, True),
        ("integrator", True, None, True),
        ("lead", False, True, True),
        ("reviewer", False, None, False),
    ):
        branch = f"work/{CID}/t-1" if role in ("worker", "integrator") else f"cluster/{CID}"
        ctx = harness.SessionContext(
            role=role, session_id=SID, cluster_home=str(cluster_home), home=os.environ["HOME"],
            branch=branch, settings_path=str(cluster_home / f"{role}.json"),
            allow_subcluster=allow, validation_contract="outer_owns_review",
            worker_allow_subcluster=worker_allow,
        )
        composed = agy.VENDOR.compose(bundle, role, ctx)
        sp = composed.settings
        assert sp["allow_subcluster"] is allow
        assert sp["max_subagents_per_turn"] == harness.DEFAULT_MAX_SUBAGENTS_PER_TURN
        assert sp["max_subagents_per_session"] == harness.DEFAULT_MAX_SUBAGENTS_PER_SESSION
        if want_note:
            assert "outer_owns_review" in sp["system_prompt"]
        else:
            assert "outer_owns_review" not in sp["system_prompt"]
        hooks_cmd = json.loads(agy.hooks_json(sp))["cluster"]["PreToolUse"][0]["hooks"][0][
            "command"]
        assert ("--allow-subcluster" in hooks_cmd) is allow
