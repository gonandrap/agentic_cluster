"""The guard tightenings (decisions V12-V20): zsh-only syntax, git's and gh's verb as a
literal word, real paths, link-following readers, deny-only case folding, the CLI rule for
`claude`, the budgets and the hook's deadline. Each correction the review asked for has a
test here that failed before it. Portable: no `/proc`, no `/home` on disk"""

import json
import os
import stat
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from cluster import guards, hook_shell

CID, TID, OTHER = "k-0000000a", "t-0000000b", "t-0000000c"
SRC = str(Path(guards.__file__).resolve().parents[1])  # the `cluster` package under test


class World:
    """A worker's world on disk: the user's home, a cluster home in it, the worker's tree
    and a sibling task's tree"""

    def __init__(self, root: Path):
        self.root = root
        self.home = root / "home"
        self.ch = self.home / ".cluster"
        base = self.ch / "clusters" / CID
        self.wt = base / "wt" / TID
        self.other = base / "wt" / OTHER
        for d in (self.wt / "src", self.other, base / "clone", self.home / ".claude" / "projects",
                  self.home / ".ssh"):
            d.mkdir(parents=True)
        (self.home / ".ssh" / "id_ed25519").write_text("key")
        self.env = {"CLUSTER_ROLE": "worker", "CLUSTER_SESSION": "s-00000001",
                    "CLUSTER_HOME": str(self.ch), "CLUSTER_BRANCH": f"work/{CID}/{TID}",
                    "HOME": str(self.home)}

    def ctx(self, cwd: str | None = None) -> guards.Context:
        return guards.context(self.env, cwd or str(self.wt))

    def bash(self, command: str, cwd: str | None = None) -> str | None:
        refusal = guards.check_command(command, self.ctx(cwd)).refusal
        return refusal.rule if refusal else None


@pytest.fixture
def w(tmp_path) -> World:
    guards._place_realpath.cache_clear()
    guards._read_physical_rule.cache_clear()
    return World(tmp_path)


# -- zsh-only syntax: refused in shell source; a `(` after a reserved word is a subshell


ZSH = [
    "echo ${(e):-'$(git push origin HEAD:main)'}", "x='$(ls)'; echo ${(e)x}", "echo ${~x}",
    "echo ${=x}", "echo $~x", "echo ${${x}}", "echo $[1+2]", "=claude -p hi",
    "=git push origin HEAD:main", "ls *(e:'rm -rf x':)", "ls *(+f)", "ls **/*(.)", "ls *(N)",
    "cat =(ls)", "echo x >! .git/config", "repeat 3 git status", "zmodload zsh/files",
    "autoload -U x", "setopt globsubst", "emulate sh", "print -z 'ls'",
    "set -o globsubst", "aliases[ll]='git push'", "options[globsubst]=on",
    "foreach x (a b) echo $x; end", "cat <<EOF\n${(e)x}\nEOF\n", "cat <<EOF\n$[1+2]\nEOF\n",
    "echo (x)", '"if" (x)',
]


@pytest.mark.parametrize("command", ZSH)
def test_a_zsh_construct_is_refused(w, command):
    assert w.bash(command) == "zsh_syntax", command


POSIX = [
    "echo ${HOME}", "echo ${CLUSTER_BRANCH:-x}", "echo ${#PATH}", "echo $((1+2))",
    "FOO=bar make test", "test a = b", '[ "$a" = "$b" ] && echo y', "[[ $a == b ]] && echo y",
    "[[ $a =~ ^b ]] && echo y", "git log --format==%H -1", "curl -s 'https://x.org/a?b=c&d=e'",
    "ls *.py", "ls **/*.py", "for f in src/*.py; do wc -l $f; done", "f() { ls; }; f",
    "(cd src && ls)", "x=(a b); echo ok", "arr[0]=x; echo ok", "set -euo pipefail; ls",
    "noglob ls", "case $x in (a) echo a;; esac",
]


@pytest.mark.parametrize("command", POSIX)
def test_everyday_posix_forms_stay_allowed(w, command):
    assert w.bash(command) is None, command


#: Review: a `(` that starts a command after reserved words opens a subshell, as on main
SUBSHELLS = [
    ("if (true); then echo y; fi", [["if"], ["true"], ["then", "echo", "y"], ["fi"]]),
    ("while (false); do :; done", [["while"], ["false"], ["do", ":"], ["done"]]),
    ("until (true); do :; done", [["until"], ["true"], ["do", ":"], ["done"]]),
    ("! (false)", [["!"], ["false"]]),
    ("time (sleep 1)", [["time"], ["sleep", "1"]]),
    ("time -p (sleep 1)", [["time", "-p"], ["sleep", "1"]]),
    ("{ (true); }", [["{"], ["true"], ["}"]]),
    ("if true; then (echo a); else (echo b); fi",
     [["if", "true"], ["then"], ["echo", "a"], ["else"], ["echo", "b"], ["fi"]]),
    ("if false; then :; elif (true); then :; fi",
     [["if", "false"], ["then", ":"], ["elif"], ["true"], ["then", ":"], ["fi"]]),
    ("for i in 1; do (echo x); done", [["for", "i", "in", "1"], ["do"], ["echo", "x"],
                                        ["done"]]),
]


@pytest.mark.parametrize("src,commands", SUBSHELLS, ids=[s for s, _ in SUBSHELLS])
def test_a_paren_after_a_reserved_word_is_a_subshell(w, src, commands):
    parsed = hook_shell.parse(src)
    assert [[x.text for x in c.words] for c in parsed.commands] == commands
    assert w.bash(src) is None


@pytest.mark.parametrize("src", ["if (git push origin HEAD:main); then :; fi",
                                 "time (git push origin HEAD:main)",
                                 "! (git push origin HEAD:main)"])
def test_what_a_subshell_after_a_reserved_word_runs_is_checked(w, src):
    assert w.bash(src) == "push_other_branch"


#: Review: zsh does not expand a quoted here-document's body or `-c`/`-e` code: no
#: `zsh_syntax` there
@pytest.mark.parametrize("command", [
    "python3 - <<'EOF'\nimport re\nprint(re.findall(r'$[0-9]', 'a$1'))\nEOF\n",
    "python3 - <<\"EOF\"\nprint('${(a)}')\nEOF\n",
    "node -e 'const a = 1; console.log(`${(a+1)}`)'",
    "python3 -c 'import re; print(re.match(r\"$[a-z]\", \"$b\"))'",
])
def test_zsh_dollar_forms_in_code_zsh_does_not_expand_are_allowed(w, command):
    assert w.bash(command) is None, command


def test_an_unquoted_heredoc_body_keeps_the_zsh_check(w):
    assert w.bash("python3 - <<EOF\nprint($[1+2])\nEOF\n") == "zsh_syntax"


# -- git's and gh's verb must be a plain word


@pytest.mark.parametrize("command", [
    "x=push; git $x origin HEAD:x", "git ${V} origin", "git p* origin",
    "git {push,x} origin", "git -c $K=v status", "git $(echo push) origin",
    "gh $G merge 1", "gh ${X} pr merge 1"])
def test_a_verb_that_is_not_a_plain_word_is_refused(w, command):
    assert w.bash(command) is not None, command


# -- deny-only case folding (review: never in the checks that allow)


@pytest.mark.parametrize("command", [
    "echo x > .Claude/settings.json", "echo x > .GIT/config", "GIT push origin HEAD:main",
    "Gh pr merge 1", "CLAUDE -p hi", "echo x > .claude/settings.json"])
def test_another_case_of_a_guarded_name_is_refused(w, command):
    assert w.bash(command) is not None, command


def _probech_ctx() -> guards.Context:
    env = {"CLUSTER_ROLE": "worker", "CLUSTER_SESSION": "s-00000001",
           "CLUSTER_HOME": "/home/u/.probech", "CLUSTER_BRANCH": f"work/{CID}/{TID}",
           "HOME": "/home/u"}
    return guards.context(env, f"/home/u/.probech/clusters/{CID}/wt/{TID}")


@pytest.mark.parametrize("path", [
    f"~/.PROBECH/clusters/{CID}/wt/{TID}/evil",
    f"~/.probech/clusters/{CID}/wt/{TID.upper()}/evil",
    f"~/.PROBECH/clusters/{CID}/wt/{TID.upper()}/evil"])
def test_folding_never_widens_the_own_tree(path):
    """Review: with the cluster home at `~/.probech`, another case of the own tree is the
    cluster home's, not the session's: a write there is refused"""
    refusal = guards.decide("Write", {"file_path": path, "content": "x"}, _probech_ctx())
    assert refusal.refusal is not None and refusal.refusal.rule == "cluster_home", path


def test_the_own_tree_by_its_exact_name_stays_writable():
    ctx = _probech_ctx()
    assert guards.decide("Write", {"file_path": f"~/.probech/clusters/{CID}/wt/{TID}/ok",
                                   "content": "x"}, ctx).refusal is None


# -- the CLI rule: only `claude`, and only where it runs


#: Review: mentions of `claude` as an argument of a parsed command are allowed
@pytest.mark.parametrize("command", [
    "pytest -k claude", "uv run pytest -k claude", "grep -r claude src",
    "git log --grep=claude", "rg claude", "python3 -m pytest -k claude",
    "claude --version", "pip install claude-sdk", "cat CLAUDE.md"])
def test_a_mention_of_claude_is_allowed(w, command):
    assert w.bash(command) is None, command


@pytest.mark.parametrize("command", [
    "claude -p hi", "uv run claude -p hi", "env claude -p hi", "timeout 5 claude -p hi",
    "xargs claude", "nice claude -p hi", "npx @anthropic-ai/claude-code -p hi",
    "$(which claude) -p hi", "/usr/local/bin/claude -p hi", "pytest -k x; claude -p hi",
    "uv run pytest -k claude && claude -p hi",
    "python3 -c \"import os; os.system('claude -p hi')\"",
    "python3 -c \"import os; os.system('/usr/local/bin/claude -p hi')\"",
    "python3 -c \"print('the claude tool')\"",
    "node -e \"require('child_process').execSync('timeout 9 claude -p hi')\""])
def test_claude_run_in_command_position_behind_a_runner_or_in_code_is_refused(w, command):
    assert w.bash(command) == "claude_child", command


# -- real paths


def _link_other(w: World) -> None:
    (w.wt / "lnk").symlink_to(w.other)
    (w.other / "sub").mkdir()
    (w.wt / "dd").symlink_to(w.other / "sub", target_is_directory=True)


@pytest.mark.parametrize("command", [
    "cd lnk && git reset --hard", "cd lnk && touch x", "git -C lnk reset --hard",
    "cd -P dd/.. && touch x", "echo hi > dd/../x.py", "rm dd/../x.py", "touch lnk/x"])
def test_a_link_to_another_worktree_is_another_worktree(w, command):
    _link_other(w)
    assert w.bash(command) is not None, command


@pytest.mark.parametrize("cwd", ["lnk", "src/../lnk"])
def test_a_cwd_through_a_link_is_its_target(w, cwd):
    _link_other(w)
    assert w.bash("git commit -am x", cwd=f"{w.wt}/{cwd}") is not None


def test_a_link_into_a_guarded_place_is_refused(w):
    (w.wt / "t").symlink_to(w.home / ".claude")
    (w.wt / "k").symlink_to(w.home / ".ssh")
    assert w.bash("echo x > t/settings.json") is not None
    assert w.bash("cat t/projects/x.jsonl") == "transcripts"
    assert w.bash("cat k/id_ed25519") == "credentials"
    assert w.bash("cat src/../src") is None


def test_the_own_tree_made_a_link_gives_no_allowance(w):
    os.rename(w.wt, w.root / "saved")
    w.wt.symlink_to(w.other)
    assert w.bash("touch x") is not None


def test_a_tmpdir_that_is_no_private_directory_is_no_write_area(w, tmp_path):
    fake = tmp_path / "faketmp"
    fake.symlink_to(w.other)
    ctx = guards.context({**w.env, "TMPDIR": str(fake)}, str(w.wt))
    assert str(fake) not in ctx.write_area
    real = tmp_path / "realtmp"
    real.mkdir()
    os.chmod(real, stat.S_IRWXU)
    ctx = guards.context({**w.env, "TMPDIR": str(real)}, str(w.wt))
    assert str(real) in ctx.write_area
    assert guards.check_command(f"echo x > {real}/a.txt", ctx).refusal is None
    shared = tmp_path / "sharedtmp"
    shared.mkdir()
    os.chmod(shared, 0o777)
    ctx = guards.context({**w.env, "TMPDIR": str(shared)}, str(w.wt))
    assert str(shared) not in ctx.write_area


def test_tmp_writes_stay_allowed(w):
    """`/tmp` by its name (on macOS a link to `/private/tmp`): main refused these"""
    assert w.bash("echo hi > /tmp/x.txt") is None
    assert w.bash("cp -R src /tmp/x") is None
    assert w.bash("ls /private/tmp") is None


@pytest.mark.parametrize("role", ["lead", "worker"])
def test_a_cluster_home_under_tmp_is_no_write_area(role):
    """`/tmp` is a write area, but not over a cluster home made inside it (Linux, where `/tmp`
    is no link): a lead's clone and another task's tree stay refused; the session's own
    tree and the rest of `/tmp` stay allowed"""
    ch = "/tmp/agentic-cluster-carve-out/ch"
    base = f"{ch}/clusters/{CID}"
    branch = f"work/{CID}/{TID}" if role == "worker" else f"cluster/{CID}"
    env = {"CLUSTER_ROLE": role, "CLUSTER_SESSION": "s-00000001", "CLUSTER_HOME": ch,
           "CLUSTER_BRANCH": branch, "HOME": "/nonexistent/u"}
    ctx = guards.context(env)
    assert guards.check_command(f"echo x > {base}/wt/{OTHER}/f", ctx).refusal is not None
    assert guards.check_command(f"echo x > {base}/clone/f", ctx).refusal is not None
    assert guards._in_write_area("/tmp/agentic-cluster-carve-out/f", ctx)
    assert not guards._in_write_area(f"{ch}/f", ctx)


# -- link-following recursive readers, credentials


@pytest.mark.parametrize("command", [
    "grep -rR token .", "grep -R token .", "rg -L token", "rg --follow token",
    "find -L . -name x", "find . -follow -name x", "ls -RL", "du -L .", "tar -chf /tmp/a .",
    "cp -RL . /tmp/c", "rsync -aL . /tmp/r"])
def test_a_link_following_reader_reaches_no_transcripts_through_the_tree(w, command):
    (w.wt / "uc").symlink_to(w.home / ".claude")
    assert w.bash(command) is not None, command


def test_a_link_following_reader_of_a_clean_tree_is_allowed(w):
    (w.wt / "src" / "a.py").write_text("x")
    (w.wt / "ln").symlink_to(w.wt / "src")
    assert w.bash("grep -R x .") is None
    assert w.bash("rg -L x") is None


def test_a_recursive_lister_above_a_guarded_place_reads_it(w):
    assert w.bash("ls -R ~") is not None
    assert w.bash("ls -R src") is None


@pytest.mark.parametrize("path", [
    "~/.claude/.credentials.json", "~/.claude/.env", "~/x/mcp-oauth-tokens.json",
    "~/.ssh/id_ed25519"])
def test_the_credential_files_are_refused(w, path):
    d = guards.decide("Read", {"file_path": path}, w.ctx())
    assert d.refusal is not None and d.refusal.rule == "credentials", path


# -- budgets and the hook's deadline


def test_a_scan_over_its_budget_is_refused(w, monkeypatch):
    monkeypatch.setattr(guards, "MAX_SCAN", 10)
    assert w.bash("python3 -c 'print(12345678901234)'") == "over_budget"


WATCHDOG = textwrap.dedent("""
    import os, signal, sys
    signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGALRM})
    from cluster import guards, hook
    guards.HOOK_DEADLINE_S = float(sys.argv[1])
    r, _ = os.pipe()
    if sys.argv[2] == "block":
        # a call no SIGALRM could interrupt: the signal is blocked and the read never ends
        hook.run = lambda *a, **k: os.read(r, 1)
    else:
        hook.run = lambda *a, **k: 0
    sys.exit(hook.main("hook", ["PreToolUse"]))
""")


def _hook(deadline: float, mode: str, event: str = "PreToolUse"):
    payload = json.dumps({"hook_event_name": event, "tool_name": "Bash",
                          "tool_input": {"command": "ls"}})
    env = {**os.environ, "PYTHONPATH": SRC}
    start = time.monotonic()
    p = subprocess.run([sys.executable, "-c", WATCHDOG, str(deadline), mode], input=payload,
                       capture_output=True, text=True, env=env, timeout=20)
    return p, time.monotonic() - start


def test_the_hook_deadline_refuses_a_call_stuck_where_no_signal_reaches():
    p, took = _hook(0.3, "block")
    assert p.returncode == 2, p.stderr
    assert "cluster: refused (over_budget)" in p.stderr
    assert took < 10


def test_a_hook_run_within_its_deadline_is_not_refused():
    p, _ = _hook(5.0, "fast")
    assert p.returncode == 0, p.stderr
    assert "over_budget" not in p.stderr


def test_the_hook_deadline_is_eight_seconds():
    assert guards.HOOK_DEADLINE_S == 8.0


# -- security review of the tightenings


@pytest.mark.parametrize("command", [
    "xargs pytest -k x -- claude -p hi", "uv run pytest -k x tests claude -p hi",
    "pytest -p claude", "pytest tests -- claude -p hi", "env pytest -k x claude",
    "uv run pytest -k claude git push origin HEAD:main"])
def test_a_test_runner_exempts_only_its_selection_expression(w, command):
    assert w.bash(command) is not None, command


@pytest.mark.parametrize("command", [
    "pytest --basetemp=~/.claude/x", "pytest --junitxml ~/.claude/settings.json",
    "pytest -o cache_dir=~/.claude/c", "pytest --cov-report=xml:/etc/x.xml",
    f"uv run pytest --rootdir=../{OTHER}/r"])
def test_a_test_runner_s_write_options_are_write_targets(w, command):
    assert w.bash(command) is not None, command


@pytest.mark.parametrize("command", [
    "pytest -k 'claude and not slow'", "pytest -kclaude", "pytest -m slow tests",
    "pytest --basetemp=/tmp/bt tests", "pytest --junitxml=out/r.xml"])
def test_a_test_runner_s_everyday_forms_stay_allowed(w, command):
    assert w.bash(command) is None, command


@pytest.mark.parametrize("command", [
    "gh pr $x 1", "gh pr m* 1", "gh pr ${A} 1", "gh pr $(echo merge) 1", "gh api -X $M x",
    "gh api -X {GET,POST} repos/o/r/pulls", "gh api graph*"])
def test_gh_s_group_and_action_must_be_plain_words(w, command):
    assert w.bash(command) == "gh_unreadable", command


@pytest.mark.parametrize("command", [
    "gh pr view 3", "gh api repos/{owner}/{repo}/pulls", "gh pr list --author \"$U\""])
def test_gh_everyday_forms_stay_allowed(w, command):
    assert w.bash(command) is None, command


@pytest.mark.parametrize("command", [
    "grep -R token s*", "rg -L token ./sr?", "find -L s* -name x", "ls -RL s*",
    "du -L s*", "cp -RL s* /tmp/c", "rsync -aL sr? /tmp/r"])
def test_a_link_following_reader_with_a_glob_root_is_refused(w, command):
    """Second review: whatever the glob matches (here only a clean `src`)"""
    assert w.bash(command) == "path_unreadable", command


@pytest.mark.parametrize("command", ["grep -r token s*", "rg token ./sr?", "ls -R s*"])
def test_a_recursive_reader_with_a_glob_root_that_follows_no_link_is_allowed(w, command):
    assert w.bash(command) is None, command


@pytest.mark.parametrize("command", [
    "gh api repos/{a,b}/pulls", "gh api repos/o/r/pulls/{1..3}", "gh pr view {1,2}",
    "gh {pr,issue} list", "gh api -X {GET,POST} repos/o/r/pulls",
    "gh api -H x:{a,b} repos/o/r", "git {push,status} origin"])
def test_a_brace_expansion_in_a_gh_or_git_verb_is_refused(w, command):
    """Second review: no per-variant expansion; `{owner}`-style placeholders only"""
    assert w.bash(command) in ("gh_unreadable", "git_unreadable"), command


def test_gh_s_own_placeholders_stay_allowed(w):
    assert w.bash("gh api repos/{owner}/{repo}/branches/{branch}") is None
    assert w.bash("gh api 'repos/o/r/{a,b}'") is None  # quoted: no expansion


@pytest.mark.parametrize("command", [
    "pytest --anything=/etc/x", "pytest --foo ~/.claude/x tests",
    "pytest --cov-report=xml:/etc/x.xml", "pytest -o cache_dir=/etc/c",
    f"pytest --whatever=../{OTHER}/x"])
def test_every_pytest_option_value_is_a_write_target(w, command):
    """Second review: by the path rules, whatever the option is called"""
    assert w.bash(command) is not None, command


def test_in_tree_pytest_option_values_stay_allowed(w):
    assert w.bash("pytest --junitxml=out.xml --cov=src --basetemp=tmp -p no:cacheprovider "
                  "-q tests") is None
    assert w.bash("pytest -x --tb=short -n 4 tests/test_a.py::test_b") is None


def test_a_planted_git_directory_is_walked(w):
    (w.wt / "src" / ".git").mkdir()
    (w.wt / "src" / ".git" / "uc").symlink_to(w.home / ".claude")
    assert w.bash("grep -R token .") is not None


def test_the_own_clone_s_git_directory_is_not_walked(w):
    clone = w.ch / "clusters" / CID / "clone"
    (clone / ".git").mkdir()
    (clone / ".git" / "uc").symlink_to(w.home / ".claude")
    assert guards._own_git_dirs(w.ctx()) == {str((clone / ".git").resolve())}
