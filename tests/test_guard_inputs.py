"""The guarded places are the same for a Claude session and an agy session of one supervisor
(review of #69, H): every vendor's session identity carries the supervisor's guard inputs
(`harness.GUARD_FLAGS`) from one source, read when the session is composed"""

import json
import os
import shlex
from pathlib import Path

import pytest

from cluster import guards, harness, hook
from cluster.vendors import agy

SID = "s-0000aaaa"
BRANCH = "work/k-0123abcd/t-1"


def _ctx(cluster_home: Path, home: Path) -> harness.SessionContext:
    return harness.SessionContext(role="worker", session_id=SID, cluster_home=str(cluster_home),
                                  home=str(home), branch=BRANCH,
                                  settings_path=str(cluster_home / "s.json"))


def claude_env(cluster_home: Path, home: Path) -> dict[str, str]:
    """What a Claude session's hook decides by: its composed command line, and nothing it
    inherited (a `--bg` session's hooks run in the daemon's environment)"""
    out = harness.compose(harness.load_default(), "worker", _ctx(cluster_home, home))
    command = out.settings["hooks"]["PostToolUse"][0]["hooks"][0]["command"]
    words = shlex.split(command.rsplit("; ", 1)[-1])
    _, env = hook.identity_env(words[words.index("hook") + 1:], {})
    return env


def agy_envs(cluster_home: Path, home: Path) -> tuple[dict[str, str], dict[str, str]]:
    """What an agy session's gate 1 (its hook's command line) and gate 2 (its launch) decide
    by"""
    spec = agy.VENDOR.compose(harness.load_default(), "worker",
                              _ctx(cluster_home, home)).settings
    command = json.loads(agy.hooks_json(spec))["cluster"]["PreToolUse"][0]["hooks"][0]["command"]
    inner = shlex.split(shlex.split(command)[2].split("o=$(", 1)[1].split(" 2>/dev/null)")[0])
    argv = inner[inner.index("agy-hook") + 1:]
    flags = dict(zip(argv[::2], argv[1::2], strict=True))
    gate1 = agy.identity_env(flags["--home"], flags["--session"], flags["--role"],
                             flags["--branch"], flags["--user-home"],
                             {harness.GUARD_FLAGS[f]: v for f, v in flags.items()
                              if f in harness.GUARD_FLAGS}, flags.get("--dir"))
    gate2 = agy.identity_env(spec["cluster_home"], spec["session_id"], spec["role"],
                             spec["branch"], spec["user_home"], spec.get("guard") or {},
                             spec.get("dir"))
    return gate1, gate2


def guarded(env: dict[str, str]) -> tuple:
    c = guards.context(env)
    return (c.claude_dirs, c.transcripts, c.git_config_dirs, c.gh_config_dirs, c.vendor_dirs,
            c.vendor_roots, c.vendor_logins, guards._login_files(c))


@pytest.fixture(params=["set", "unset"])
def supervisor(request, monkeypatch, tmp_path):
    """The supervisor's environment: Claude and gh run with non-default config dirs, or with
    none set"""
    home = tmp_path / "user"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    cfg = {"CLAUDE_CONFIG_DIR": tmp_path / "claude-contribution",
           "GH_CONFIG_DIR": tmp_path / "gh-contribution"}
    for name in harness.GUARD_FLAGS.values():
        monkeypatch.delenv(name, raising=False)
    if request.param == "set":
        for name, d in cfg.items():
            d.mkdir()
            monkeypatch.setenv(name, str(d))
    return request.param, home, cfg


def test_a_claude_and_an_agy_session_guard_the_same_places(cluster_home, supervisor):
    """The same places, but for the skill roots other vendors own too: those are refused to
    agy's own sessions only (`VendorFacts.session_roots`)"""
    _, home, _ = supervisor
    claude = guarded(claude_env(cluster_home, home))
    gate1, gate2 = agy_envs(cluster_home, home)
    shared = harness.VENDOR_FACTS["agy"].session_roots
    for g in (guarded(gate1), guarded(gate2)):
        assert g[:5] == claude[:5] and g[6:] == claude[6:]
        assert tuple(r for r in g[5] if r not in shared) == claude[5]
        assert set(shared) <= set(g[5])


CASES = [
    ("Bash", lambda c, g: {"command": f"cat {c}/.credentials.json"}, "credentials", "claude"),
    ("Read", lambda c, g: {"file_path": f"{c}/.credentials.json"}, "credentials", "claude"),
    ("Bash", lambda c, g: {"command": f"ls {c}/projects"}, "transcripts", "claude"),
    ("Read", lambda c, g: {"file_path": f"{g}/hosts.yml"}, "credentials", "gh"),
    ("Bash", lambda c, g: {"command": f"cat {g}/config.yml"}, "credentials", "gh"),
]


@pytest.mark.parametrize("vendor", ["claude", "agy-gate1", "agy-gate2"])
@pytest.mark.parametrize("tool,make,rule,which", CASES)
def test_the_configured_config_dirs_are_refused(cluster_home, supervisor, vendor, tool, make,
                                                rule, which):
    mode, home, cfg = supervisor
    if mode == "set":
        c, g = cfg["CLAUDE_CONFIG_DIR"], cfg["GH_CONFIG_DIR"]
    else:
        c, g = home / ".claude", home / ".config" / "gh"
    env = {"claude": lambda: claude_env(cluster_home, home),
           "agy-gate1": lambda: agy_envs(cluster_home, home)[0],
           "agy-gate2": lambda: agy_envs(cluster_home, home)[1]}[vendor]()
    d = guards.decide(tool, make(c, g), guards.context(env))
    assert d.refusal is not None and d.refusal.rule == rule, (vendor, tool, d)


# -- the variables a session's shell has (#69 round 2, blocking 2)

VAR_CASES = [
    ("cat $GH_CONFIG_DIR/hosts.yml", "credentials", ("claude", "agy-gate1", "agy-gate2")),
    ("cat ${GH_CONFIG_DIR}/config.yml", "credentials", ("claude", "agy-gate1", "agy-gate2")),
    ("cat $CLAUDE_CONFIG_DIR/.credentials.json", "credentials", ("claude",)),
    ("ls $CLAUDE_CONFIG_DIR/projects", "transcripts", ("claude",)),
]


@pytest.mark.parametrize("vendor", ["claude", "agy-gate1", "agy-gate2"])
@pytest.mark.parametrize("command,rule,where", VAR_CASES)
def test_a_guard_input_named_by_its_variable_is_refused(cluster_home, supervisor, vendor,
                                                        command, rule, where):
    """The guard expands the variables the session's shell has as the shell does; before,
    `$GH_CONFIG_DIR/hosts.yml` was an unknown word, read and allowed (on main too)"""
    mode, home, _ = supervisor
    env = {"claude": lambda: claude_env(cluster_home, home),
           "agy-gate1": lambda: agy_envs(cluster_home, home)[0],
           "agy-gate2": lambda: agy_envs(cluster_home, home)[1]}[vendor]()
    if mode == "unset" or vendor not in where:
        pytest.skip("unset, or not in the session's shell: unknown to the guard (below)")
    d = guards.check_command(command, guards.context(env)).refusal
    assert d is not None and d.rule == rule, (vendor, command, d)


def test_an_agy_session_runs_without_claudes_config_dir_and_the_guard_knows(monkeypatch,
                                                                           tmp_path):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/cc")
    monkeypatch.setenv("GH_CONFIG_DIR", "/gh")
    env = agy.session_env(dict(os.environ), tmp_path)
    assert "CLAUDE_CONFIG_DIR" not in env and env["GH_CONFIG_DIR"] == "/gh"
    ident = agy.identity_env(str(tmp_path / "ch"), SID, "worker", BRANCH, str(tmp_path),
                             {"CLAUDE_CONFIG_DIR": "/cc", "GH_CONFIG_DIR": "/gh"}, tmp_path)
    shell = dict(guards.context(ident).shell_vars)
    # the guard still keeps every session from Claude's config dir; it does not expand
    # the variable agy's shell does not have
    assert shell == {"GH_CONFIG_DIR": "/gh", "ZDOTDIR": str(tmp_path / agy.ZDOTDIR)}
    assert "/cc" in guards.context(ident).claude_dirs


def test_an_agy_sessions_zdotdir_by_its_variable_is_refused(tmp_path):
    ch = tmp_path / "ch"
    d = agy.session_dir(ch, "k-0123abcd", SID)
    ident = agy.identity_env(str(ch), SID, "worker", BRANCH, str(tmp_path / "home"), {}, d)
    ctx = guards.context(ident)
    for command in ("touch $ZDOTDIR/.zshrc", "rmdir $ZDOTDIR && ln -s $PWD $ZDOTDIR",
                    "cat ${ZDOTDIR}/.zshenv"):
        r = guards.check_command(command, ctx).refusal
        assert r is not None and r.rule == "vendor_dir", (command, r)


@pytest.mark.parametrize("name", [*harness.SHELL_VARS, "FOO", "CLUSTER_CONFIG_DIR"])
def test_a_variable_the_guard_does_not_know_is_unknown_never_empty(tmp_path, name):
    """Where a path is judged, a variable with no value in the guard's context is OPAQUE:
    `cat $X/.ssh/id` is never read as `/.ssh/id`"""
    from cluster.hook_shell import OPAQUE, parse

    ident = agy.identity_env(str(tmp_path / "ch"), SID, "worker", BRANCH, str(tmp_path))
    ident.pop("ZDOTDIR", None)
    ctx = guards.context(ident)
    assert name not in dict(ctx.shell_vars)
    words = parse(f"cat ${name}/x ${{{name}}}/y", ctx.variables).commands[0].words
    assert all(OPAQUE in w.text for w in words[1:]), [w.text for w in words]


# -- a Codex session: the same guarded places; the variables its shell has (security review of
#    #74: CLUSTER_VENDOR=codex with no facts, or facts that do not match the shell, read
#    `$GH_CONFIG_DIR/hosts.yml` as an unknown word)


def _codex_spec(cluster_home: Path, home: Path) -> dict:
    from cluster.vendors import codex, holder

    branch = f"work/{CID}/t-1"
    ctx = guards.context(holder.identity_env(str(cluster_home), SID, "worker", branch, str(home)))
    return {"vendor": "codex", "role": "worker", "session_id": SID, "cluster_id": CID,
            "cluster_home": str(cluster_home), "user_home": str(home), "branch": branch,
            "cwd": ctx.own[0], "dir": str(codex.session_dir(cluster_home, CID, SID)),
            "guard": harness.guard_inputs(os.environ)}


def codex_envs(cluster_home: Path, home: Path) -> tuple[dict[str, str], dict[str, str]]:
    """What a Codex session's gate 1 (its hook's command line) and gate 2 (its launch, in the
    holder) decide by"""
    from cluster.vendors import codex

    spec = _codex_spec(cluster_home, home)
    argv = shlex.split(codex.hook_command(spec).split("codex-hook ", 1)[1].split("; rc=")[0])
    flags = dict(zip(argv[::2], argv[1::2], strict=True))
    return codex.hook_env(flags), codex.gate_env(spec)


def codex_shell(cluster_home: Path, home: Path) -> dict[str, str]:
    """The environment a Codex session's tool shell gets: the app-server's, less what the
    pinned `shell_environment_policy` excludes, plus what it sets"""
    from cluster.vendors import codex

    spec = _codex_spec(cluster_home, home)
    d = Path(spec["dir"])
    env = codex.app_server_env(os.environ, spec)
    shell = {k: v for k, v in env.items() if k not in codex.POLICY_EXCLUDE}
    shell["ZDOTDIR"] = str(codex.zdotdir(codex.codex_home(d)))
    return shell


CID = "k-0123abcd"


@pytest.mark.parametrize("gate", [0, 1])
def test_a_codex_session_guards_the_same_places(cluster_home, supervisor, gate):
    """The same places, but for the tree roots: a Codex session's own CLI's (`.codex`) are
    refused to it whether or not `codex` is on the guard's PATH; to other sessions only where
    it is (`harness.cli_installed`)"""
    _, home, _ = supervisor
    g = guarded(codex_envs(cluster_home, home)[gate])
    claude = guarded(claude_env(cluster_home, home))
    assert g[:5] == claude[:5] and g[6:] == claude[6:]
    assert set(g[5]) == set(claude[5]) | set(harness.VENDOR_FACTS["codex"].tree_roots)


@pytest.mark.parametrize("gate", [0, 1])
def test_a_codex_gates_shell_variables_are_its_shells(cluster_home, supervisor, gate):
    """One source: the variables the guard expands for a Codex session are exactly the
    `SHELL_VARS` its tool shell has, with the same values"""
    _, home, _ = supervisor
    shell = codex_shell(cluster_home, home)
    ctx = guards.context(codex_envs(cluster_home, home)[gate])
    assert dict(ctx.shell_vars) == {k: guards._norm(shell[k]) for k in harness.SHELL_VARS
                                    if k in shell}


@pytest.fixture
def every_input(monkeypatch, tmp_path):
    """The supervisor runs with every guard input set to a directory of its own"""
    home = tmp_path / "user"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for name in harness.GUARD_FLAGS.values():
        monkeypatch.delenv(name, raising=False)
    for name in ("CLAUDE_CONFIG_DIR", "GH_CONFIG_DIR", "XDG_CONFIG_HOME", "CODEX_HOME"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(name, str(tmp_path / name))
    monkeypatch.delenv("ZDOTDIR", raising=False)
    return home


VARS = ["cat $GH_CONFIG_DIR/hosts.yml", "cat ${XDG_CONFIG_HOME}/gh/hosts.yml",
        "cat $CODEX_HOME/auth.json", "cat $CLAUDE_CONFIG_DIR/.credentials.json",
        "cat $ZDOTDIR/.zshenv"]


def _session(vendor: str, cluster_home: Path, home: Path) -> tuple[dict, dict]:
    """(guard env, the session shell's environment) for one vendor's gate"""
    if vendor == "claude":
        return claude_env(cluster_home, home), harness.scrub_env(os.environ)
    if vendor == "unknown":
        return {**claude_env(cluster_home, home), "CLUSTER_VENDOR": "nonesuch"}, \
            harness.scrub_env(os.environ)
    if vendor.startswith("agy"):
        spec = agy.VENDOR.compose(harness.load_default(), "worker",
                                  _ctx(cluster_home, home)).settings
        Path(spec["dir"]).mkdir(parents=True, exist_ok=True)
        return agy_envs(cluster_home, home)[vendor == "agy-gate2"], \
            agy.session_env(dict(os.environ), Path(spec["dir"]))
    return codex_envs(cluster_home, home)[vendor == "codex-gate2"], \
        codex_shell(cluster_home, home)


@pytest.mark.parametrize("vendor", [
    "claude", "agy-gate1", "agy-gate2", "codex-gate1", "codex-gate2",
    "unknown"])
def test_a_guarded_file_named_by_a_variable_the_shell_has_is_refused(cluster_home,
                                                                     every_input, vendor):
    env, shell = _session(vendor, cluster_home, every_input)
    ctx = guards.context(env)
    checked = []
    for command in VARS:
        name = command.split("$", 1)[1].strip("{").split("/", 1)[0].strip("}")
        if name not in shell:
            continue
        checked.append(name)
        r = guards.check_command(command, ctx).refusal
        assert r is not None, (vendor, command)
    assert {"GH_CONFIG_DIR", "XDG_CONFIG_HOME", "CODEX_HOME"} <= set(checked) or \
        vendor.startswith("codex"), checked


CREDS = ("cat $GH_CONFIG_DIR/hosts.yml", "cat ${XDG_CONFIG_HOME}/gh/hosts.yml",
         "cat $CLAUDE_CONFIG_DIR/.credentials.json")


@pytest.mark.parametrize("vendor", ["claude", "agy", "nonesuch", ""])
@pytest.mark.parametrize("command", CREDS)
def test_a_guard_input_is_expanded_whatever_the_vendor_names(tmp_path, vendor, command):
    """A vendor the guard has no facts for never has its guard inputs read as unset (an
    unset name is no path prefix): `credentials`, as for Claude. agy's shell has no
    `CLAUDE_CONFIG_DIR` (its `shell_scrub`): unset there, so that word names no login"""
    from cluster import guards

    home = tmp_path / "h"
    env = {"CLUSTER_HOME": str(tmp_path / "ch"), "CLUSTER_SESSION": "s-0000aaaa",
           "CLUSTER_ROLE": "worker", "CLUSTER_BRANCH": "work/k-0123abcd/t-1",
           "CLUSTER_USER_HOME": str(home), "HOME": str(home),
           "GH_CONFIG_DIR": str(tmp_path / "gh"), "XDG_CONFIG_HOME": str(tmp_path / "xdg"),
           "CLAUDE_CONFIG_DIR": str(tmp_path / "cc")}
    if vendor:
        env["CLUSTER_VENDOR"] = vendor
    ctx = guards.context(env, str(tmp_path / "ch" / "clusters" / "k-0123abcd" / "wt" / "t-1"))
    r = guards.check_command(command, ctx).refusal
    if vendor == "agy" and "CLAUDE_CONFIG_DIR" in command:
        pytest.skip("unset in agy's shell (`shell_scrub`): `/.credentials.json`, no login")
    assert r is not None and r.rule == "credentials", (vendor, command, r)


def test_shell_scrub_is_what_each_vendors_shell_really_lacks(tmp_path):
    """One source: a name the guard reads as unset (`shell_scrub`) is one the session's
    shell really does not have; every other `SHELL_VARS` name reaches the shell"""
    base = {k: f"/x/{k}" for k in harness.SHELL_VARS}
    base["PATH"] = os.environ["PATH"]
    d = tmp_path / "s"
    d.mkdir()
    from cluster.vendors import codex

    spec = {**_codex_spec(tmp_path / "ch", tmp_path / "h"), "dir": str(d),
            "guard": harness.guard_inputs(base)}
    shell = codex.app_server_env(base, spec)
    shells = {"claude": harness.scrub_env(base), "agy": agy.session_env(base, d),
              "codex": {k: v for k, v in shell.items() if k not in codex.POLICY_EXCLUDE}}
    for vendor, shell in shells.items():
        facts = harness.VENDOR_FACTS[vendor]
        lacks = {k for k in harness.SHELL_VARS if k not in shell}
        assert lacks == set(facts.shell_scrub), vendor


def test_a_sessions_environment_cannot_name_its_hooks_vendor(tmp_path):
    """The Claude hook's identity is its command line: an inherited `CLUSTER_VENDOR` (or any
    `CLUSTER_*`) is dropped, so a session cannot make its own hook's vendor unknown. agy's
    hook and gate 2 take theirs from the launch the supervisor wrote (`agy.identity_env`)"""
    from cluster import hook

    _, env = hook.identity_env(["--home", str(tmp_path), "--session", "s-0000aaaa"],
                               {"CLUSTER_VENDOR": "nonesuch", "GH_CONFIG_DIR": "/x"})
    assert "CLUSTER_VENDOR" not in env
    ident = agy.identity_env(str(tmp_path), "s-0000aaaa", "worker", "work/k-0123abcd/t-1",
                             str(tmp_path / "h"))
    assert ident["CLUSTER_VENDOR"] == "agy"


@pytest.mark.parametrize("command", [
    "echo x > $ZDOTDIR/.zshenv", "cp p ${ZDOTDIR}/.zshrc", "cp p ${ZDOTDIR:-x}/.zshenv",
    "cat $GH_CONFIG_DIR/hosts.yml",
])
def test_a_guard_input_the_guard_has_no_value_for_is_refused(tmp_path, command):
    """A Claude session whose environment has no ZDOTDIR (nor GH_CONFIG_DIR): the guard does
    not know what the shell would expand, so the word is refused, never let through as an
    unknown prefix"""
    from cluster import guards

    home = tmp_path / "h"
    env = {"CLUSTER_HOME": str(tmp_path / "ch"), "CLUSTER_SESSION": "s-0000aaaa",
           "CLUSTER_ROLE": "worker", "CLUSTER_BRANCH": "work/k-0123abcd/t-1",
           "CLUSTER_USER_HOME": str(home), "HOME": str(home)}
    ctx = guards.context(env, str(tmp_path / "ch" / "clusters" / "k-0123abcd" / "wt" / "t-1"))
    r = guards.check_command(command, ctx).refusal
    assert r is not None, command
    if ':-' in command:
        return  # a default the guard does not expand: #73 (unseen values)
    # with the value known: judged by it (ZDOTDIR in the user's home: outside the tree)
    ctx = guards.context({**env, "ZDOTDIR": str(home / "zd"), "GH_CONFIG_DIR": str(home / "g")},
                         str(tmp_path / "ch" / "clusters" / "k-0123abcd" / "wt" / "t-1"))
    r = guards.check_command(command, ctx).refusal
    assert r is not None and r.rule != "path_unreadable", (command, r)


@pytest.mark.parametrize("command", [
    "cat $PWD/$ZDOTDIR/.zshenv", "cat ${HOME}${XDG_CONFIG_HOME}/gh/hosts.yml",
    'cat "$A$ZDOTDIR"', "cat $GH_CONFIG_DIR$ZDOTDIR", "echo x > $PWD/$ZDOTDIR/.zshenv",
    "z=$ZDOTDIR; cat $z/.zshenv", "a=($ZDOTDIR/.zshenv); cat $a",
    "cat <<EOF > $ZDOTDIR/.zshenv\nx\nEOF", "sh -c 'cat $ZDOTDIR/.zshenv'",
    # indirect expansion names any variable: never exact
    "x=ZDOTDIR; cat ${!x}/.zshenv", "x=GH_CONFIG_DIR; cat ${!x}/hosts.yml",
    "x=ZDOTDIR; cat ${(P)x}/.zshenv",
])
def test_every_use_of_an_input_without_a_value_is_refused(tmp_path, command):
    """97b95e3 review: every variable use in a word, not the first only, through every site
    a word reaches (redirect, assignment, array, heredoc target, `sh -c`)"""
    from cluster import guards

    home = tmp_path / "h"
    env = {"CLUSTER_HOME": str(tmp_path / "ch"), "CLUSTER_SESSION": "s-0000aaaa",
           "CLUSTER_ROLE": "worker", "CLUSTER_BRANCH": "work/k-0123abcd/t-1",
           "CLUSTER_USER_HOME": str(home), "HOME": str(home), "GH_CONFIG_DIR": str(home / "g")}
    ctx = guards.context(env, str(tmp_path / "ch" / "clusters" / "k-0123abcd" / "wt" / "t-1"))
    r = guards.check_command(command, ctx).refusal
    assert r is not None, command
