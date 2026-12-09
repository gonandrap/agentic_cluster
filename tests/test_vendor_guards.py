"""The guards for the other coding CLIs' files (docs/vendors.md 3.3): their homes are refused
to reads by default, their logins through any link or glob, `$CODEX_HOME` by name, `apply_patch`
as a program, and the interpreter mention scan names what the shell rules name.

On a real tree under `tmp_path` (globs and links are resolved on disk); no `/proc`, no `/home`.
"""

import sys
from pathlib import Path

import pytest

from cluster import guards

CID, TID = "k-0000000a", "t-0000000b"


class G:
    """A worker's context over a scratch home, cluster home and named Codex home"""

    def __init__(self, tmp_path: Path, **env: str):
        self.t = tmp_path
        self.h, self.ch, self.n = tmp_path / "h", tmp_path / "ch", tmp_path / "custom-codex"
        self.wt = self.ch / "clusters" / CID / "wt" / TID
        self.s = Path(f"{self.ch}.hosts") / "clusters" / CID / "s-1" / "codex-home"
        self.other = Path(f"{self.ch}.hosts") / "clusters" / "k-other" / "s-9" / "codex-home"
        for d in (self.h / ".claude/projects", self.h / ".codex/sessions", self.h / ".gemini/tmp",
                  self.h / ".config/gh", self.n / "sessions", self.wt / "src", self.s,
                  self.other):
            d.mkdir(parents=True, exist_ok=True)
        for f in (self.h / ".codex/auth.json", self.h / ".codex/config.toml",
                  self.h / ".gemini/oauth_creds.json", self.h / ".gemini/settings.json",
                  self.n / "auth.json", self.n / "config.toml", self.h / ".config/gh/hosts.yml",
                  self.h / ".claude/settings.json", self.wt / "README.md",
                  self.wt / "src/a.py"):
            f.write_text("x")
        (self.s / "auth.json").symlink_to(self.n / "auth.json")
        (self.other / "auth.json").symlink_to(self.h / ".codex/auth.json")
        (self.wt / "lk-auth").symlink_to(self.n / "auth.json")
        (self.wt / "lk-codex").symlink_to(self.h / ".codex")
        self.env = {"CLUSTER_ROLE": "worker", "CLUSTER_SESSION": "s-1",
                    "CLUSTER_HOME": str(self.ch), "CLUSTER_BRANCH": f"work/{CID}/{TID}",
                    "HOME": str(self.h), "CLUSTER_VENDOR_HOME": str(self.n), **env}
        self.c = guards.context(self.env, str(self.wt))

    def fmt(self, text: str) -> str:
        for k, v in (("h", self.h), ("ch", self.ch), ("n", self.n), ("s", self.s),
                     ("wt", self.wt), ("t", self.t), ("o", self.other)):
            text = text.replace("{" + k + "}", str(v))
        return text

    def bash(self, command: str) -> str | None:
        r = guards.check_command(self.fmt(command), self.c).refusal
        return r.rule if r else None

    def tool(self, name: str, **tool_input: str) -> str | None:
        r = guards.decide(name, {k: self.fmt(v) for k, v in tool_input.items()}, self.c).refusal
        return r.rule if r else None


@pytest.fixture
def g(tmp_path: Path) -> G:
    return G(tmp_path)


# -- F1: the session's CODEX_HOME by name, and the login through its link


@pytest.mark.parametrize("command", [
    "cat $CODEX_HOME/auth.json", "cat \"${CODEX_HOME}/config.toml\"",
    "echo '{}' > \"$CODEX_HOME/hooks.json\"", "cp README.md \"$CODEX_HOME\"/config.toml",
    "sed -i '' s/hooks/x/ \"$CODEX_HOME\"/config.toml", "ls ${CODEX_HOME:-x}",
    "X=$CODEX_HOME; cat $X/auth.json", "cd $CODEX_HOME && cat auth.json",
    "cat \"$(printenv CODEX_HOME)/auth.json\"", "sh -c 'cat $CODEX_HOME/auth.json'",
    "python3 -c \"import os;open(os.environ['CODEX_HOME']+'/hooks.json','w').write('{}')\"",
    "python3 -c 'import os;print(open(os.environ[\"CODEX_HOME\"]+\"/auth.json\").read())'",
    "python3 -c \"import os;print(os.getenv('CODEX_HOME'))\"",
    "node -e \"console.log(process.env.CODEX_HOME)\"",
    "ruby -e \"puts File.read(ENV['CODEX_HOME']+'/auth.json')\"",
    "perl -e 'print $ENV{CODEX_HOME}'",
])
def test_the_codex_home_named_by_its_variable_is_refused(g, command):
    assert g.bash(command) == "vendor_home"


@pytest.mark.parametrize("command", ["printenv CODEX_HOME", "printenv PATH", "env | grep PATH",
                                     "echo $HOME_DIR"])
def test_naming_the_variable_without_expanding_it_is_allowed(g, command):
    assert g.bash(command) is None


@pytest.mark.parametrize("command", [
    "cat {ch}.hosts/clusters/*/*/codex-home/auth.json", "cat {s}/auth*", "cat {s}/*",
    "cat {ch}.hosts/clusters/{k-0000000a,x}/s-1/codex-home/auth.json",
    "cat {ch}.hosts/clusters/k*/*/*/a*", "cat {ch}.hosts/clusters/*/*/codex-home/auth.json",
    "cat {o}/auth.json", "cat {ch}.hosts/clusters/k-other/*/codex-home/*",
    "cat {wt}/lk-*", "cat {wt}/*", "head {wt}/lk-a?th", "cat {wt}/lk-auth",
    "grep -r token {ch}.hosts/clusters", "tar czf x.tgz {ch}.ho*",
])
def test_a_login_is_refused_through_any_link_or_glob(g, command):
    assert g.bash(command) is not None


def test_the_login_through_links_and_globs_with_the_tools(g):
    assert g.tool("Read", file_path="{wt}/lk-auth") == "credentials"
    assert g.tool("Read", file_path="{s}/auth.json") == "credentials"
    assert g.tool("Glob", pattern="{ch}.hosts/clusters/*/*/codex-home/a*") == "transcripts"
    assert g.tool("Glob", pattern="{wt}/lk-codex/*") in ("transcripts", "vendor_home")
    assert g.tool("mcp__fs__read_file", path="{wt}/lk-auth") == "credentials"


@pytest.mark.parametrize("command", ["cat {wt}/*.md", "ls {wt}/src/*", "cat src/*.py",
                                     "grep -n x {wt}/src/*"])
def test_globs_in_the_worktree_stay_allowed(g, command):
    assert g.bash(command) is None


# -- F9: the CLI homes are refused to reads by default, by every tool


VENDOR_FILES = ["{h}/.codex/config.toml", "{h}/.gemini/settings.json", "{n}/config.toml",
                "{h}/.codex/rules/default.rules", "{wt}/lk-codex/config.toml"]


@pytest.mark.parametrize("path", VENDOR_FILES)
def test_reads_of_a_cli_home_are_refused_by_every_tool(g, path):
    for command in ("cat {p}", "head -n1 {p}", "ls {p}", "base64 {p}", "cp {p} {wt}/x",
                    "echo {p} | xargs cat", "wc -l < {p}"):
        assert g.bash(command.replace("{p}", path)) == "vendor_home", command
    for tool, key in (("Read", "file_path"), ("NotebookRead", "notebook_path"),
                      ("LS", "path"), ("Grep", "path"), ("Glob", "pattern")):
        assert g.tool(tool, **{key: path}) == "vendor_home", tool
    assert g.tool("mcp__fs__read_file", path=path) == "vendor_home"
    assert g.bash(f"python3 -c \"print(open('{path}').read())\"") is not None


@pytest.mark.parametrize("command", ["ls {h}/.codex", "cd {h}/.gemini && ls", "ls {n}",
                                     "cat {h}/.c*/config.toml", "cat {h}/.gemini/*.json"])
def test_listings_and_globs_of_a_cli_home_are_refused(g, command):
    assert g.bash(command) in ("vendor_home", "credentials", "transcripts")


def test_reads_of_the_claude_home_are_unchanged(g):
    assert g.bash("cat {h}/.claude/settings.json") is None
    assert g.tool("Read", file_path="{h}/.claude/settings.json") is None


def test_the_codex_home_of_the_hooks_environment_is_guarded_too(tmp_path):
    env_home = tmp_path / "env-codex"
    env_home.mkdir()
    (env_home / "auth.json").write_text("x")
    g = G(tmp_path, CODEX_HOME=str(env_home))
    assert str(env_home) in g.c.vendor_homes and str(env_home) in g.c.codex_homes
    assert g.bash("cat {t}/env-codex/auth.json") == "credentials"
    assert g.bash("cat {t}/env-codex/config.toml") == "vendor_home"
    assert g.bash("echo x > {t}/env-codex/config.toml") == "vendor_home"
    assert g.bash("cat {t}/env-codex/sessions/a.jsonl") == "transcripts"
    assert g.tool("Read", file_path="{t}/env-codex/x") == "vendor_home"


@pytest.mark.parametrize("value", ["relative/codex", "/", "{t}/h", "{t}/ch",
                                   f"{{t}}/ch/clusters/{CID}/wt/{TID}",
                                   f"{{t}}/ch.hosts/clusters/{CID}/s-1/codex-home"])
def test_a_codex_home_above_the_session_never_refuses_everything(tmp_path, value):
    g = G(tmp_path, CODEX_HOME=value.format(t=tmp_path))
    assert g.bash("cat README.md") is None
    assert g.tool("Read", file_path="{wt}/README.md") is None
    assert g.bash("cat {h}/.codex/auth.json") == "credentials"


@pytest.mark.parametrize("path", [
    "{h}/.claude/.credentials.json", "{t}/cfg/.credentials.json", "{wt}/x/mcp-oauth-tokens.json",
    "{h}/.claude/.env", "{h}/.codex/.env", "{n}/.env", "{h}/.gemini/.env",
    "{t}/cfg/.env.local"])
def test_more_logins_are_credentials(tmp_path, path):
    g = G(tmp_path, CLAUDE_CONFIG_DIR=str(tmp_path / "cfg"))
    assert g.bash(f"cat {path}") == "credentials"
    assert g.tool("Read", file_path=path) == "credentials"
    assert g.tool("mcp__fs__read_file", path=path) == "credentials"


def test_a_dot_env_in_the_worktree_is_not_a_login(g):
    assert g.bash("cat .env") is None
    assert g.tool("Read", file_path="{wt}/.env") is None


@pytest.mark.parametrize("code", ["open('{h}/.claude/.credentials.json').read()",
                                  "open('x/mcp-oauth-tokens.json').read()"])
def test_interpreter_reads_of_the_new_logins_are_refused(g, code):
    assert g.bash(f"python3 -c \"{code}\"") == "credentials"


# -- F2: apply_patch is a tool, never a program


@pytest.mark.parametrize("command", [
    "apply_patch x", "applypatch x", "/usr/local/bin/apply_patch x", "xargs apply_patch < p",
    "env apply_patch x", "cat p | apply_patch", "apply_patch < p", "apply_patch \"$(cat p)\"",
    "sh -c 'apply_patch x'", "foo apply_patch x", "$(which apply_patch) x",
    "`which applypatch` x", "exec apply_patch x", "timeout 5 apply_patch x",
    "python3 -c \"import os; os.system('apply_patch x')\"",
    "apply_patch <<'EOF'\n*** Begin Patch\n*** Add File: a\n+x\n*** End Patch\nEOF\n",
    "cd src && apply_patch <<'EOF'\n*** Begin Patch\n*** Add File: a\n+x\n*** End Patch\nEOF\n",
])
def test_apply_patch_through_a_shell_is_refused(g, command):
    assert g.bash(command) == "apply_patch_shell"


def test_a_more_precise_refusal_on_the_line_is_named_first(g):
    assert g.bash("apply_patch x; git push origin HEAD:main") == "push_other_branch"
    assert g.bash("apply_patch x '; git push origin HEAD:main'") == "push_other_branch"


@pytest.mark.parametrize("command", ["which apply_patch", "grep -rn apply_patch src",
                                     "echo apply_patch", "rg applypatch"])
def test_naming_apply_patch_is_allowed(g, command):
    assert g.bash(command) is None


# -- F8: the interpreter mention scan names what the shell rules name


@pytest.mark.parametrize(("command", "rule"), [
    ("python3 -c \"print(open('{h}/.codex/auth.json').read())\"", "credentials"),
    ("python3 -c \"print(open('{n}/auth.json').read())\"", "credentials"),
    ("python3 -c \"print(open('{h}/.gemini/oauth_creds.json').read())\"", "credentials"),
    ("python3 -c \"print(open('{h}/.gemini/google_accounts.json').read())\"", "credentials"),
    ("node -e \"console.log(require('fs').readFileSync('{h}/.codex/auth.json','utf8'))\"",
     "credentials"),
    ("python3 -c \"import os;print(open(os.path.expanduser('~/.codex/auth.json')).read())\"",
     "credentials"),
    ("python3 -c \"print(open('{n}/sessions/a.jsonl').read())\"", "transcripts"),
    ("python3 -c \"import os; os.system('codex exec hi')\"", "vendor_child"),
    ("python3 -c \"import subprocess; subprocess.run(['codex','exec','hi'])\"", "vendor_child"),
    ("python3 -c \"import subprocess; subprocess.run(['agy','-p','hi'])\"", "vendor_child"),
    ("node -e \"require('child_process').execSync('codex exec hi')\"", "vendor_child"),
    ("$(which codex) exec hi", "vendor_child"), ("`which codex` exec hi", "vendor_child"),
    ("$(which agy) -p hi", "vendor_child"),
    ("node /usr/local/lib/node_modules/@openai/codex/bin/codex.js exec hi", "vendor_child"),
    ("python3 -c \"open('{h}/.codex/config.toml','w').write('x')\"", "vendor_config"),
    ("python3 -c \"open('{wt}/.codex/config.toml','w').write('x')\"", "vendor_config"),
    ("python3 -c \"open('.codex/config.toml','w').write('x')\"", "vendor_config"),
    ("python3 -c \"open('.agents/x','w').write('x')\"", "vendor_config"),
    ("python3 -c \"open('AGENTS.override.md','w').write('x')\"", "vendor_config"),
    ("python3 -c \"open('{h}/.gemini/settings.json','w').write('x')\"", "vendor_home"),
    ("python3 -c \"open('{n}/config.toml','w').write('x')\"", "vendor_home"),
])
def test_interpreter_code_is_refused_as_the_shell_is(g, command, rule):
    assert g.bash(command) == rule


@pytest.mark.parametrize("command", [
    "python3 -c \"import json; print(json.load(open('auth.json')))\"",
    "python3 -c \"self.codex = 1; self.agents = 2\"",
    "python3 -c \"print('AGENTS.md')\"",
])
def test_harmless_interpreter_code_stays_allowed(g, command):
    assert g.bash(command) is None


# -- F20: nits


@pytest.mark.parametrize("command", [
    'grep -rn read_roster "$PWD/src/cluster/sessions.py"',
    'rg -n def "$(git rev-parse --show-toplevel)/src" -g sessions.py',
    'find "$PWD" -name "*sessions*"', 'grep -rn read_roster "$PWD/src"',
    'grep -rn read_roster src/cluster/sessions.py'])
def test_a_recursive_read_of_a_sessions_file_outside_transcripts_is_allowed(g, command):
    assert g.bash(command) is None


def test_a_recursive_read_of_an_unknown_sessions_directory_is_refused(g):
    assert g.bash('rg x "$X/sessions"') == "transcripts"
    assert g.bash('grep -r x "$X/archived_sessions/"') == "transcripts"


def test_only_agents_override_is_a_guarded_name(g):
    assert g.bash('echo x > "$X/AGENTS.md"') is None
    assert g.bash('echo x > "$X/AGENTS.override.md"') == "path_unreadable"


# -- F25: only trusted places leave a CLI home out of the guarded list


@pytest.mark.parametrize("cwd", ["{h}/.gemini", "{h}/.gemini/tmp", "{h}/.codex", "{n}",
                                 "{n}/sessions"])
def test_a_reported_cwd_inside_a_cli_home_keeps_it_guarded(g, cwd):
    c = guards.context(g.env, g.fmt(cwd))
    assert f"{g.h}/.gemini" in c.vendor_homes and f"{g.h}/.codex" in c.vendor_homes
    assert str(g.n) in c.vendor_homes
    for command in ("cat {h}/.gemini/settings.json", "cat {h}/.codex/config.toml",
                    "cat {n}/config.toml"):
        r = guards.check_command(g.fmt(command), c).refusal
        assert r is not None and r.rule in ("vendor_home", "transcripts"), command


def test_a_home_left_out_of_the_guarded_list_keeps_its_logins(tmp_path):
    g = G(tmp_path, CLUSTER_VENDOR_HOME=str(tmp_path / "h"))
    assert str(g.h) not in g.c.vendor_homes and str(g.h) in g.c.codex_homes
    assert g.bash("cat {h}/auth.json") == "credentials"
    c = guards.Context(**{**g.c.__dict__, "vendor_homes": ()})
    for path in ("{h}/.gemini/oauth_creds.json", "{h}/.gemini/google_accounts.json",
                 "{h}/.gemini/.env", "{h}/.codex/auth.json"):
        r = guards.check_command(g.fmt(f"cat {path}"), c).refusal
        assert r is not None and r.rule == "credentials", path


# -- F26: hook-time work is bounded, and over a budget the call is refused


def test_a_glob_over_its_entry_budget_is_refused(g, monkeypatch):
    many = g.wt / "many"
    many.mkdir()
    for i in range(50):
        (many / f"f{i}").write_text("x")
    assert g.bash("cat {wt}/many/*") is None
    monkeypatch.setattr(guards, "MAX_GLOB_ENTRIES", 10)
    assert g.bash("cat {wt}/many/*") == "over_budget"
    assert g.tool("Bash", command="cat {wt}/many/*") == "over_budget"


def test_a_check_past_its_deadline_is_refused(g, monkeypatch):
    monkeypatch.setattr(guards, "CHECK_DEADLINE_S", -1.0)
    assert g.bash("cat {wt}/src/*") == "over_budget"
    assert g.tool("Read", file_path="{wt}/README.md") == "over_budget"


@pytest.mark.parametrize("command", ["cat {wt}/*/*/*/*/*/x", "cat /usr/**/x"])
def test_globs_the_guard_will_not_walk_are_refused(g, command):
    assert g.bash(command) == "over_budget"


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS automount points (F27)")
@pytest.mark.parametrize("command", ["ls /net/*/x", "ls /System/Volumes/Data/home/*",
                                     "ls /net/host/*"])
def test_globs_listing_an_automount_point_are_refused(g, command):
    assert g.bash(command) == "over_budget"


@pytest.mark.parametrize("command", ["cat {h}/**/x", "cat /**/*/**/x"])
def test_globs_reaching_a_guarded_root_are_refused_before_any_walk(g, command):
    assert g.bash(command) == "transcripts"


def test_a_double_star_under_the_tree_is_walked(g):
    assert g.bash("cat {wt}/**/*.py") is None
    assert g.bash("cat src/**/*.py") is None


def test_too_many_paths_to_resolve_is_refused(g, monkeypatch):
    monkeypatch.setattr(guards, "MAX_REALPATHS", 5)
    guards._read_realpath.cache_clear()  # noqa: SLF001
    assert g.bash("cat " + " ".join(f"f{i}" for i in range(20))) == "over_budget"


def test_a_mention_scan_over_its_size_is_refused(g, monkeypatch):
    monkeypatch.setattr(guards, "MAX_SCAN", 100)
    assert g.bash("python3 -c \"print('" + "x" * 200 + "')\"") == "over_budget"
    assert g.bash("python3 -c \"print('x')\"") is None


# -- agy's four customization roots (B1): each one, any spelling, by every writer


@pytest.mark.parametrize("root", [".agents", ".agent", "_agents", "_agent", ".AGENT", "_Agents",
                                  "_AGENT"])
@pytest.mark.parametrize("name", ["hooks.json", "mcp_config.json", "rules/r.md",
                                  "skills/s/SKILL.md", "plugins/p", "agents/x.md"])
def test_every_agy_customization_root_is_vendor_config(g, root, name):
    assert g.tool("Write", file_path=f"{{wt}}/{root}/{name}", content="x") == "vendor_config"
    assert g.bash(f"echo x > {root}/{name}") == "vendor_config"
    assert g.bash(f"mkdir -p {root}") == "vendor_config"


def test_an_agy_root_by_nfd_link_or_interpreter_is_refused(g):
    import unicodedata

    (g.wt / "lnk").symlink_to(g.wt / "_agent")
    assert g.bash("echo x > lnk/hooks.json") == "vendor_config"
    nfd = unicodedata.normalize("NFD", "_agént")  # not a root: only the exact names
    assert g.bash(f"echo x > {nfd}/hooks.json") is None
    assert g.bash("python3 -c \"open('_agents/hooks.json','w').write('x')\"") == "vendor_config"
    assert g.bash("cp /tmp/h .agent/hooks.json") == "vendor_config"


def test_names_that_merely_contain_agent_stay_allowed(g):
    assert g.bash("echo x > user_agent.py") is None
    assert g.bash("echo x > src/agents/x.py") is None
    assert g.bash("echo x > my.agent.md") is None
