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
    inner = shlex.split(shlex.split(command)[2].split("&& exec ", 1)[1].split(' <"$f"', 1)[0])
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
    ident0 = agy.identity_env(str(tmp_path / "ch"), SID, "worker", BRANCH, str(tmp_path),
                              {}, tmp_path)
    env = agy.session_env(dict(os.environ), tmp_path, tmp_path / "ch", guards.context(ident0))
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
    if vendor == "codex":
        scrub = set(harness.VENDOR_FACTS["codex"].shell_scrub)
        return {**claude_env(cluster_home, home), "CLUSTER_VENDOR": "codex"}, \
            {k: v for k, v in harness.scrub_env(os.environ).items() if k not in scrub}
    spec = agy.VENDOR.compose(harness.load_default(), "worker",
                              _ctx(cluster_home, home)).settings
    Path(spec["dir"]).mkdir(parents=True, exist_ok=True)
    env = agy_envs(cluster_home, home)[vendor == "agy-gate2"]
    return env, agy.session_env(dict(os.environ), Path(spec["dir"]), cluster_home,
                                guards.context(env))


@pytest.mark.parametrize("vendor", ["claude", "agy-gate1", "agy-gate2", "codex", "unknown"])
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
        vendor == "codex", checked


CREDS = ("cat $GH_CONFIG_DIR/hosts.yml", "cat ${XDG_CONFIG_HOME}/gh/hosts.yml",
         "cat $CLAUDE_CONFIG_DIR/.credentials.json", "cat $CODEX_HOME/auth.json")


@pytest.mark.parametrize("vendor", ["claude", "agy", "codex", "nonesuch", ""])
@pytest.mark.parametrize("command", CREDS)
def test_a_guard_input_is_expanded_whatever_the_vendor_names(tmp_path, vendor, command):
    """A vendor the guard has no facts for never has its guard inputs read as unset (an
    unset name is no path prefix): `credentials`, as for Claude. agy's shell has no
    `CLAUDE_CONFIG_DIR` and codex's has no `CODEX_HOME` (each's `shell_scrub`): unset there,
    so that word names no login"""
    from cluster import guards

    home = tmp_path / "h"
    env = {"CLUSTER_HOME": str(tmp_path / "ch"), "CLUSTER_SESSION": "s-0000aaaa",
           "CLUSTER_ROLE": "worker", "CLUSTER_BRANCH": "work/k-0123abcd/t-1",
           "CLUSTER_USER_HOME": str(home), "HOME": str(home),
           "GH_CONFIG_DIR": str(tmp_path / "gh"), "XDG_CONFIG_HOME": str(tmp_path / "xdg"),
           "CLAUDE_CONFIG_DIR": str(tmp_path / "cc"), "CODEX_HOME": str(tmp_path / "cx")}
    if vendor:
        env["CLUSTER_VENDOR"] = vendor
    ctx = guards.context(env, str(tmp_path / "ch" / "clusters" / "k-0123abcd" / "wt" / "t-1"))
    r = guards.check_command(command, ctx).refusal
    if (vendor == "agy" and "CLAUDE_CONFIG_DIR" in command) or (
            vendor == "codex" and "CODEX_HOME" in command):
        pytest.skip("unset in the vendor's shell (`shell_scrub`): names no login")
    assert r is not None and r.rule == "credentials", (vendor, command, r)


def test_shell_scrub_is_what_each_vendors_shell_really_lacks(tmp_path):
    """One source: a name the guard reads as unset (`shell_scrub`) is one the session's
    shell really does not have; every other `SHELL_VARS` name reaches the shell"""
    base = {k: f"/x/{k}" for k in harness.SHELL_VARS}
    base["PATH"] = os.environ["PATH"]
    d = tmp_path / "s"
    d.mkdir()
    ident = agy.identity_env(str(tmp_path / "ch"), SID, "worker", BRANCH, str(tmp_path),
                             {}, d)
    shells = {"claude": harness.scrub_env(base),
              "agy": agy.session_env(base, d, tmp_path / "ch", guards.context(ident))}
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
    "cat $GH_CONFIG_DIR/hosts.yml", "cat $CODEX_HOME/auth.json",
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
    ctx = guards.context({**env, "ZDOTDIR": str(home / "zd"), "GH_CONFIG_DIR": str(home / "g"),
                          "CODEX_HOME": str(home / "cx")},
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


def _bare_ctx(tmp_path: Path) -> guards.Context:
    """A Claude session whose environment has none of the guard inputs: each is unknown"""
    home = tmp_path / "h"
    env = {"CLUSTER_HOME": str(tmp_path / "ch"), "CLUSTER_SESSION": "s-0000aaaa",
           "CLUSTER_ROLE": "worker", "CLUSTER_BRANCH": "work/k-0123abcd/t-1",
           "CLUSTER_USER_HOME": str(home), "HOME": str(home)}
    return guards.context(env, str(tmp_path / "ch" / "clusters" / "k-0123abcd" / "wt" / "t-1"))


@pytest.mark.parametrize("command", [
    # the owner's rows (#79 review)
    "git commit -m 'docs: $GH_CONFIG_DIR/hosts.yml is a login'",
    "git commit -m 'docs: $CODEX_HOME/auth.json is a login'",
    "grep -rn '$CODEX_HOME' src",
    "grep -rn '$XDG_CONFIG_HOME' src", "echo '${ZDOTDIR}'", "git log -S'$ZDOTDIR'",
    'echo "\\$ZDOTDIR"', "grep -n 'x${!y}' f",
    "echo \\$ZDOTDIR", "echo $'$ZDOTDIR'", "rg -n '$ZDOTDIR' docs", "ls '$ZDOTDIR'",
    "cd src && grep -rn '$GH_CONFIG_DIR' . | head -5",
    "cat <<'EOF' > notes.txt\n$ZDOTDIR/.zshenv ${!x}\nEOF",
    "cat <<\"EOF\" > notes.txt\n$GH_CONFIG_DIR\nEOF",
    "cat <<EOF > notes.txt\n\\$ZDOTDIR is literal here\nEOF",
    # #80 review nits: `wc` under the same option check, git's stuck `-m<message>`
    "grep -rn '$ZDOTDIR' src | wc -l", "git commit -m'$ZDOTDIR'",
    "git commit -am'docs: $GH_CONFIG_DIR'",
    # every command of the line on the list with listed options; cd, head, tail free
    "grep -n '$ZDOTDIR' f | cat -n | tail -n 3", "echo '$ZDOTDIR' | git log --oneline -3",
    "cd src; ls -la; grep -rn '$ZDOTDIR' . | head -c 100",
    # #80 review, second half: options that run nothing, back under the per-command check
    "grep -rn -A3 '$ZDOTDIR' src", "grep -rn -C 2 '$ZDOTDIR' src",
    "grep -rn --include='*.py' '$ZDOTDIR' src", "grep -rn --exclude-dir=.git '$ZDOTDIR' .",
    "rg -n -t py '$ZDOTDIR'", "rg -n -g '*.py' '$ZDOTDIR'", "rg --hidden '$ZDOTDIR'",
    "rg -n -B 2 '$ZDOTDIR' docs", "git log --oneline -S'$ZDOTDIR' -- src",
    "git log --format=%h -S'$ZDOTDIR'", "git log --pretty=oneline -S'$ZDOTDIR'",
    "grep -rn '$ZDOTDIR' src | cut -c1-80", "grep -rn '$ZDOTDIR' src | cut -d: -f1",
    "echo '$ZDOTDIR' >&2", "echo '$ZDOTDIR' 2>&1", "echo '$ZDOTDIR' 1>&2",
    # a backtick or `$(` in single quotes or a quoted here-document runs nothing
    "git commit -m 'docs: `$GH_CONFIG_DIR` holds the login'",
    "grep -n '`$ZDOTDIR`' README.md", "echo 'a $(b) <(c) >(d) `e` $ZDOTDIR'",
    "cat <<'EOF' > notes.txt\n`$ZDOTDIR` and $(x)\nEOF",
])
def test_a_guard_input_named_in_text_that_does_not_expand_is_allowed(tmp_path, command):
    """#79 review: for a program on the fail-closed list of programs that never run their
    arguments (`_LITERAL_PROGRAMS`), reached as the program word of a line made only of
    such programs, only the parts of a word that expand are judged: single-quoted and
    `$'...'` text, an escaped `$` and a quoted here-document's body name no value"""
    r = guards.check_command(command, _bare_ctx(tmp_path)).refusal
    assert r is None, (command, r)


@pytest.mark.parametrize("command", [
    # expanding parts of mixed words, and an unquoted here-document's body
    "cat 'a'$ZDOTDIR'b'", "cat \"$ZDOTDIR\"'lit'", "cat x\"${GH_CONFIG_DIR}\"",
    "cat <<EOF\n$ZDOTDIR/.zshenv\nEOF", "cat <<EOF > f\n${!x}\nEOF",
    # code run again: every word as written, quotes included
    "eval 'cat $ZDOTDIR/.zshenv'", "sh -c 'cat $GH_CONFIG_DIR/hosts.yml'",
    "bash -lc 'cat $GH_CONFIG_DIR/hosts.yml'", "zsh -c 'cat ${ZDOTDIR}/.zshenv'",
    "sh -c 'x=ZDOTDIR; cat ${!x}/.zshenv'", "eval \"cat \\$ZDOTDIR/.zshenv\"",
    "python3 -c 'print(open(\"$GH_CONFIG_DIR/hosts.yml\").read())'",
    "python3 -c 'print(\"$GH_CONFIG_DIR\")'",
    "awk 'BEGIN{system(\"cat $ZDOTDIR/.zshenv\")}'", "sed 's/$ZDOTDIR/x/' f",
    "trap 'cat $ZDOTDIR/.zshenv' EXIT", "watch 'cat $ZDOTDIR/.zshenv'",
    "script -c 'cat $ZDOTDIR/.zshenv' /dev/null", "flock f sh -c 'cat $ZDOTDIR/.zshenv'",
    "su -c 'cat $ZDOTDIR/.zshenv'", "ssh host 'cat $GH_CONFIG_DIR/hosts.yml'",
    "xargs sh -c 'cat $ZDOTDIR/.zshenv'", "find . -exec sh -c 'cat $ZDOTDIR/.zshenv' \\;",
    "env sh -c 'cat $ZDOTDIR/.zshenv'", "timeout 5 sh -c 'cat $ZDOTDIR/.zshenv'",
    "frobnicate 'cat $ZDOTDIR/.zshenv'",
    # a listed program behind a wrapper or runner, or with a flag that runs a program
    "env echo '$ZDOTDIR'", "nice grep '$ZDOTDIR' f", "command echo '$ZDOTDIR'",
    "rg --pre 'cat $ZDOTDIR/.zshenv' x", "git -c core.pager='cat $ZDOTDIR/.zshenv' log",
    # a here-document or a pipe read by a shell or an interpreter
    "bash <<'EOF'\ncat $ZDOTDIR/.zshenv\nEOF", "python3 <<'EOF'\nprint('$GH_CONFIG_DIR')\nEOF",
    "echo '$ZDOTDIR' | sh", "echo 'cat $GH_CONFIG_DIR/hosts.yml' | bash",
    # a value that holds the name, run again
    "x='$ZDOTDIR'; eval \"cat $x\"",
    # a listed program on a line that runs code another way (484b93b review, 1)
    "echo '$ZDOTDIR' > >(sh)", "cat <(sh -c 'cat $ZDOTDIR/.zshenv')",
    "grep '$ZDOTDIR' f > >(bash)", "echo 'cat $ZDOTDIR/x' 1>&2 2> >(sh)",
    "grep x <(echo '$ZDOTDIR')", "echo '$ZDOTDIR' $(true)", "echo '$ZDOTDIR' `true`",
    "echo '$ZDOTDIR' > $OUT", "grep '$ZDOTDIR' f | sort",
    "GIT_PAGER='sh -c x' git log -S'$ZDOTDIR'", "PAGER='sh -c x' git log -S'$ZDOTDIR'",
    # an option of a listed program that runs a program or reads a file (review, 2)
    "grep '$ZDOTDIR' f | sort --compress-program=sh", "grep --filter=sh '$ZDOTDIR' f",
    "grep --pager '$ZDOTDIR' f", "rg --hostname-bin=sh '$ZDOTDIR'",
    "rg --pre-glob '*' '$ZDOTDIR'", "rg --pre=sh '$ZDOTDIR'", "rg -z '$ZDOTDIR'",
    "git log --ext -S'$ZDOTDIR'", "git log --textc -S'$ZDOTDIR'",
    "git commit --template '$ZDOTDIR'", "git commit -e -m '$ZDOTDIR'",
    "git commit -F '$ZDOTDIR'",
    # a word the shell turns into another before the program reads it: a glob or a brace
    # can become an option (a file named `--pre=sh` in the tree), a variable any word
    "rg '$ZDOTDIR' *", "grep '$ZDOTDIR' ?re*", "grep '$ZDOTDIR' [-]*",
    "rg '$ZDOTDIR' {--pre=sh,x}", "v=--pre=sh; rg '$ZDOTDIR' $v",
    "v=--pre=sh; rg '$ZDOTDIR' \"$v\"", "v=--pre=sh; rg '$ZDOTDIR' ${v}",
    "echo '$ZDOTDIR' > f*", "grep -e '$ZDOTDIR' -e *",
    # the cost: a glob operand is a glob, whatever it matches
    "grep -rn '$ZDOTDIR' src/*.py",
    # every other command on the line passes the same program and option allowlist (#80
    # review): the text reaches a program through a pipe or a file a redirect wrote
    "echo 'cat $ZDOTDIR/.zshenv' | git rebase -x sh HEAD~1",
    "echo 'cat $ZDOTDIR/.zshenv' | git rebase --exec=sh HEAD~1",
    "echo 'cat $ZDOTDIR/.zshenv' | git submodule foreach sh",
    "echo 'cat $ZDOTDIR/.zshenv' | git difftool -y --extcmd=sh",
    "echo 'cat $ZDOTDIR/.zshenv' > f; git rebase -x 'sh f' HEAD~1",
    "echo 'cat $ZDOTDIR/.zshenv' > f; grep --filter='*:sh' . f",
    "echo 'cat $ZDOTDIR/.zshenv' > f; grep --pager=sh x f",
    "echo 'cat $ZDOTDIR/.zshenv' | git -C x rebase -x sh HEAD~1",
    "echo 'cat $ZDOTDIR/.zshenv' | git --exec-path=/tmp log",
    "echo 'cat $ZDOTDIR/.zshenv' > f; git bisect run sh f",
    "echo 'cat $ZDOTDIR/.zshenv' > f; git filter-branch --tree-filter 'sh f'",
    "echo '$ZDOTDIR' | git for-each-ref --shell",  # prints only, but not on the list
    "echo '$ZDOTDIR' | git commit -F -", "echo '$ZDOTDIR' | git log --output=f",
    "git log --output=f -S'$ZDOTDIR'",
    "echo '$ZDOTDIR' | git", "echo '$ZDOTDIR' | git commit --edit -m x",
    "echo '$ZDOTDIR' | grep -f - f", "echo '$ZDOTDIR' | rg --pre=sh x",
    # wc's --files0-from reads the names of the files to read from a file: never judged
    "grep -rln '$ZDOTDIR' src | wc --files0-from=-",
    "grep -rln '$ZDOTDIR' src | wc -l --files0-from=-",
    # the options brought back (#80 review, second half): values plain, no %G, no file target
    "git log --format=%G? -S'$ZDOTDIR'", "git log --pretty=format:%GS -S'$ZDOTDIR'",
    "grep --include=*.py -rn '$ZDOTDIR' src", "grep -A $n '$ZDOTDIR' f",
    "rg -g $g '$ZDOTDIR'", "echo '$ZDOTDIR' >&f", "echo '$ZDOTDIR' >& $X",
    "echo '$ZDOTDIR' | uniq - out.txt", "grep '$ZDOTDIR' f | uniq",
    "grep --include '*.py' '$ZDOTDIR' src", "git commit -F- <<'EOF'\n$ZDOTDIR\nEOF",
    # what expands, even in double quotes, still counts (only quoted text is relaxed)
    "echo \"`true`\" '$ZDOTDIR'", "echo \"$(true)\" '$ZDOTDIR'",
    "git commit -m \"docs: `$GH_CONFIG_DIR`\"",
    # codex is never on the literal-line allowlist (#80)
    "codex exec '$CODEX_HOME'", "echo '$CODEX_HOME' | codex exec hi",
    "sh -c 'cat $CODEX_HOME/auth.json'",
])
def test_a_guard_input_in_text_that_expands_or_is_run_again_is_refused(tmp_path, command):
    """The fail-closed side: everywhere else the word as written (quotes included) and every
    here-document body are judged, as before the relaxation"""
    r = guards.check_command(command, _bare_ctx(tmp_path)).refusal
    assert r is not None and r.rule == "path_unreadable", (command, r)


@pytest.mark.parametrize(("command", "rule"), [
    ("echo '$ZDOTDIR' > .git/hooks/pre-commit; git commit -m x", "git_hooks"),
    ("echo '$ZDOTDIR' >> .git/config; git log --oneline", "git_config"),
])
def test_a_literal_line_s_redirection_is_judged_by_the_path_rules(tmp_path, command, rule):
    """#80 review: a file a literal line's redirection writes, then read by a later command
    of the line (a hook git commit runs, the config git reads), is a write the path rules
    refuse; the relaxation judges only guard inputs named in text"""
    r = guards.check_command(command, _bare_ctx(tmp_path)).refusal
    assert r is not None and r.rule == rule, (command, r)


# -- `${XDG_CONFIG_HOME:-$HOME/.config}` when `XDG_CONFIG_HOME` is unset (decision V19)

XDG_EXPANDING_REFUSED = [
    'echo "${XDG_CONFIG_HOME:-$HOME/.config}"',
    "echo ${XDG_CONFIG_HOME:-$HOME/.config}",
    'ls "${XDG_CONFIG_HOME:-$HOME/.config}"',
    'cat "${XDG_CONFIG_HOME:-$HOME/.config}/gh/hosts.yml"',
    'cat "${XDG_CONFIG_HOME:-/tmp/ok}/gh/hosts.yml"',
    'cat "${XDG_CONFIG_HOME:-/tmp/ok}/git/credentials"',
    'echo x > "${XDG_CONFIG_HOME:-/tmp/ok}/git/config"',
    'export XDG_CONFIG_HOME=~/.config; echo x > "${XDG_CONFIG_HOME:-/tmp/ok}/git/config"',
    'for XDG_CONFIG_HOME in ~/.config; do cat "${XDG_CONFIG_HOME:-/tmp/ok}/gh/hosts.yml"; done',
    'source env.sh && echo x > "${XDG_CONFIG_HOME:-/tmp/ok}/git/config"',
    "cat <<EOF > notes.txt\n${XDG_CONFIG_HOME:-$HOME/.config}\nEOF",
]


def _vendor_bare_ctx(cluster_home: Path, home: Path, vendor: str) -> guards.Context:
    wt = str(cluster_home / "clusters" / "k-0123abcd" / "wt" / "t-1")
    if vendor == "claude":
        env = claude_env(cluster_home, home)
    elif vendor == "agy-gate1":
        env = agy_envs(cluster_home, home)[0]
    elif vendor == "agy-gate2":
        env = agy_envs(cluster_home, home)[1]
    else:
        env = {**claude_env(cluster_home, home), "CLUSTER_VENDOR": vendor}
    return guards.context(env, wt)


@pytest.mark.parametrize("vendor", ["claude", "agy-gate1", "agy-gate2", "codex"])
@pytest.mark.parametrize("command", XDG_EXPANDING_REFUSED)
def test_xdg_config_home_default_expansion_is_refused_when_unset(cluster_home, monkeypatch,
                                                                 tmp_path, vendor, command):
    """Decision V19: when `XDG_CONFIG_HOME` is unset in the supervisor's environment, every
    expanding use of `${XDG_CONFIG_HOME:-...}` (`echo "..."` included) is refused across every
    vendor (`path_unreadable`, `$XDG_CONFIG_HOME: a value the guard does not have`)"""
    home = tmp_path / "user"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for name in harness.GUARD_FLAGS.values():
        monkeypatch.delenv(name, raising=False)
    ctx = _vendor_bare_ctx(cluster_home, home, vendor)
    assert "XDG_CONFIG_HOME" in ctx.shell_unknown
    assert "XDG_CONFIG_HOME" not in dict(ctx.shell_vars)
    r = guards.check_command(command, ctx).refusal
    assert r is not None and r.rule == "path_unreadable", (vendor, command, r)
    assert r.detail == "$XDG_CONFIG_HOME: a value the guard does not have", (vendor, command, r)


@pytest.mark.parametrize("vendor", ["claude", "agy-gate1", "agy-gate2", "codex"])
@pytest.mark.parametrize("command", [
    "echo '${XDG_CONFIG_HOME:-$HOME/.config}'",
    'echo "\\${XDG_CONFIG_HOME:-\\$HOME/.config}"',
    "grep -rn '${XDG_CONFIG_HOME:-$HOME/.config}' src",
    "rg -n '${XDG_CONFIG_HOME:-$HOME/.config}' docs",
    "git commit -m 'docs: ${XDG_CONFIG_HOME:-$HOME/.config}'",
    "cat <<'EOF' > notes.txt\n${XDG_CONFIG_HOME:-$HOME/.config}\nEOF",
    "ls ~/.config",
    'ls "$HOME/.config"',
])
def test_xdg_config_home_literal_mentions_and_direct_default_paths_are_allowed(
        cluster_home, monkeypatch, tmp_path, vendor, command):
    """Decision V19: non-expanding mentions on an audited literal line and direct `~/.config`
    or `$HOME/.config` reads stay allowed when `XDG_CONFIG_HOME` is unset"""
    home = tmp_path / "user"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for name in harness.GUARD_FLAGS.values():
        monkeypatch.delenv(name, raising=False)
    ctx = _vendor_bare_ctx(cluster_home, home, vendor)
    r = guards.check_command(command, ctx).refusal
    assert r is None, (vendor, command, r)
    # direct guarded paths under ~/.config / $HOME/.config keep their own rules
    for guarded_cmd, expected in (
        ("cat ~/.config/gh/hosts.yml", "credentials"),
        ('cat "$HOME/.config/git/credentials"', "credentials"),
        ("echo x > ~/.config/git/config", "git_global_config"),
        ('echo x > "$HOME/.config/git/config"', "git_global_config"),
    ):
        gr = guards.check_command(guarded_cmd, ctx).refusal
        assert gr is not None and gr.rule == expected, (vendor, guarded_cmd, gr)


def test_assuming_unset_xdg_config_home_would_bypass_git_and_gh_guards(tmp_path):
    """Why Option 1 (assuming `XDG_CONFIG_HOME` is unset when `Context.shell_vars` lacks it, or
    scrubbing it) is unsound (decision V19):
    1. No vendor scrubs `XDG_CONFIG_HOME` (`git` and `gh` need it for global config and login).
    2. A tool shell can hold a live `XDG_CONFIG_HOME=/custom/xdg` while the guard has none
       (e.g. an agy holder started on bare resume inherits `os.environ`'s `XDG_CONFIG_HOME`
       through `agy.session_env` while `launch.json`'s `guard` stays `{}`; Claude's `zsh` reads
       `~/.zshenv` and a running `--bg` daemon keeps its starter's environment; or the line
       itself sets `XDG_CONFIG_HOME`).
    3. Resolving `${XDG_CONFIG_HOME:-/tmp/ok}/...` to its `:-` fallback would judge `/tmp/ok/
       git/config` and `/tmp/ok/gh/hosts.yml` as allowed, while the shell writes or reads the
       custom XDG directory"""
    for vendor, facts in harness.VENDOR_FACTS.items():
        assert "XDG_CONFIG_HOME" not in facts.shell_scrub, vendor
    home = tmp_path / "user"
    ch = tmp_path / "ch"
    d = agy.session_dir(ch, "k-0123abcd", SID)
    d.mkdir(parents=True)
    # composed without XDG_CONFIG_HOME (`guard={}`), then resumed when caller has XDG_CONFIG_HOME
    ident = agy.identity_env(str(ch), SID, "worker", BRANCH, str(home), {}, d)
    ctx = guards.context(ident, str(ch / "clusters" / "k-0123abcd" / "wt" / "t-1"))
    custom_xdg = str(tmp_path / "custom-xdg")
    shell_env = agy.session_env({"XDG_CONFIG_HOME": custom_xdg, "PATH": os.environ["PATH"]},
                                d, ch, ctx)
    assert "XDG_CONFIG_HOME" in ctx.shell_unknown
    assert shell_env["XDG_CONFIG_HOME"] == custom_xdg
    assert f"{custom_xdg}/git" not in ctx.git_config_dirs
    assert f"{custom_xdg}/gh" not in ctx.gh_config_dirs
    # What the guard would decide if it wrongly resolved `${XDG_CONFIG_HOME:-/tmp/ok}` to `/tmp/ok`
    assert guards.check_command('echo x > "/tmp/ok/git/config"', ctx).refusal is None
    assert guards.check_command('cat "/tmp/ok/gh/hosts.yml"', ctx).refusal is None
    # Actual behavior: refused with `path_unreadable` before the shell can hit `custom_xdg`
    for cmd in ('echo x > "${XDG_CONFIG_HOME:-/tmp/ok}/git/config"',
                'cat "${XDG_CONFIG_HOME:-/tmp/ok}/gh/hosts.yml"'):
        r = guards.check_command(cmd, ctx).refusal
        assert r is not None and r.rule == "path_unreadable", (cmd, r)
