"""The guard tightenings (decisions V16-V25): zsh-only syntax, git's and gh's verb as a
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

from cluster import guards, harness, hook_shell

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


# -- a here-document the line never closes (review of #74): bash and zsh read its body to the
# end of the text and run the line; the guard refuses it, never a mention scan

UNCLOSED_HEREDOCS = [
    "echo hi > ~/.zshrc <<EOF\nEOF x",
    "cat > ${X:-.claude}/settings.json <<EOF\n{}\nEOF x",
    "cat > ${X:-.claude}/settings.json <<EOF\n{}\n",
    "cat > ${X:-.claude}/settings.json <<EOF",          # no body at all
    "echo hi > ~/.zshrc <<EOF",
    "cat > ${X:-.claude}/settings.json <<-EOF\n{}\n\tEOF x",
    "cat > ${X:-.claude}/settings.json <<-EOF\n{}\n  EOF",  # `<<-` strips tabs, not spaces
    "cat > ${X:-.claude}/settings.json <<'EOF'\n{}\nEOF x",
    'cat > ${X:-.claude}/settings.json <<"EOF"\n{}\nEOF x',
    "cat > ${X:-.claude}/settings.json <<EOF\n{}\n EOF",
    "cat <<A > ${X:-.claude}/settings.json <<B\na\nA\nb\nB x",   # the second one open
    "cat <<A > ${X:-.claude}/settings.json <<B\na\nA x",        # both open
    "cat <<< hi <<EOF > ${X:-.claude}/settings.json\nEOF x",     # a here-string beside one
    "echo ok\ncat > ${X:-.claude}/settings.json <<EOF\n{}\nEOF x",
    "bash -c 'cat > ${X:-.claude}/settings.json <<EOF\n{}\nEOF x'",
    'eval "$(printf \'cat <<EOF\\nhi\')"',
    "cat > out.txt <<EOF\nhi\nEOF x",  # in the tree, but the line is not read as written
    "X=EOF\ncat > out.txt <<$X\nhi\nEOF",   # `$X` is literal `$X` in a delimiter, not `EOF`
    "cat > out.txt <<~\nhi\n",
    "cat > out.txt <<EOF\nhello \\\nEOF",   # `\` joins `EOF` to `hello `, so still open
]


@pytest.mark.parametrize("command", UNCLOSED_HEREDOCS)
def test_an_unclosed_heredoc_is_refused(w, command):
    assert w.bash(command) == "heredoc_unclosed", command


@pytest.mark.parametrize("command", [
    "cat > out.txt <<EOF\nhi\nEOF",
    "cat > out.txt <<EOF\nhi\nEOF\n",
    "cat > out.txt <<-EOF\n\thi\n\tEOF\n",
    "cat > out.txt <<'EOF'\nEOF x\nEOF\n",
    "cat > out.txt <<\\EOF\nEOF x\nEOF\n",
    "X=EOF\ncat > out.txt <<$X\nhi\n$X\n",
    "cat > out.txt <<~\nhi\n~\n",
    "cat > out.txt <<EOF\nhi \\\\\nEOF\n",
    "cat > out.txt <<EOF\nhello \\\nworld\nEOF\n",
    "cat > out.txt <<-EOF\n\thello \\\nworld\n\tEOF\n",
    "(cat <<EOF) > out.txt\nhi\nEOF\n",
    "if cat > out.txt <<EOF; then echo ok > out.txt; fi\nhi\nEOF\n",
    "cat > out.txt <<A; cat >> out.txt <<B\na\nA\nb\nB\n",
    "cat <<EOF| grep -q hi\nhi\nEOF\n",
    "case x in x) cat > out.txt <<EOF;; esac\nhi\nEOF\n",
    "cat <<A > out.txt <<B\na\nA\nb\nB\n",
    "cat <<< hi > out.txt",
    "cat <<<EOF > out.txt",       # a here-string, not a here-document named `<EOF`
    "cat <<< 'EOF x' > out.txt\necho done",
])
def test_a_closed_heredoc_and_a_here_string_stay_allowed(w, command):
    assert w.bash(command) is None, command


def test_a_closed_heredoc_still_judges_its_redirect(w):
    assert w.bash("cat > ${X:-.claude}/settings.json <<EOF\n{}\nEOF") == "path_unreadable"


def test_heredoc_delimiter_and_line_continuation_match_the_shells(w):
    # `$X` is not expanded in `<<$X`, and `\` before `EOF` in an unquoted body joins the two
    # lines: neither lets an earlier line close the body and throw the rest to a mention scan
    assert w.bash("X=FOO\ncat <<$X\nFOO\n'\n$X\necho hi > ~/.zshrc\n") == "write_outside"
    assert w.bash("cat <<~\n" + str(w.home) + "\n'\n~\necho hi > ~/.zshrc\n") == "write_outside"
    assert w.bash("cat <<EOF\nhello \\\nEOF\n'\nEOF\necho hi > ~/.zshrc\n") in (
        "write_outside", "zsh_syntax")
    assert w.bash("cat <<EOF\nhi\nEO\\\nF\ngit push origin main\nEOF\n") == "zsh_syntax"
    assert w.bash('cat <<$"EOF"\nhi\nEOF\n') == "zsh_syntax"
    assert w.bash("cat <<$(echo EOF)\nhi\n$(echo EOF)\n") == "zsh_syntax"
    assert w.bash("cat <<$'EOF'\nhi\nEOF\n") == "zsh_syntax"
    assert w.bash("cat <<$'\\505\\517\\506'\nhi\nEOF\n") == "zsh_syntax"
    assert w.bash("cat <<$'\\xc3\\xa9'\nhi\né\n") == "zsh_syntax"


def test_heredoc_adversarial_review_smuggles_are_refused(w):
    # Blocker 1: `<<EOF;` must not glue `;` onto `word.raw` (`"EOF;"`): `EOF` closes `<<EOF`
    # and the smuggled `echo PWNED > ~/.claude/settings.json` is judged as a command
    assert w.bash(
        "cat >/dev/null <<EOF; true\nEOF;\ncat >/dev/null <<'true'\nEOF\n"
        "echo PWNED > ~/.claude/settings.json\ntrue") == "claude_settings"
    # Blocker 2a: `<<-EOF` with `\<newline>\tEOF` closes in bash and stays open in zsh
    assert w.bash(
        "cat >/dev/null <<-EOF\n\\\n\tEOF\ncat >/dev/null <<'true'\nEOF\n"
        "echo PWNED > ~/.claude/settings.json\ntrue") == "zsh_syntax"
    # Blocker 2b: `<<EOF` with `EO\<newline>F` closes in bash/zsh and stays open in dash
    assert w.bash(
        "cat >/dev/null <<EOF\nEO\\\nF\ncat >/dev/null <<'true'\nEOF\n"
        "echo PWNED > ~/.claude/settings.json\ntrue") == "zsh_syntax"
    # Blocker 2c: `<<EOF` with `hello \<newline>EOF` closes in dash and stays open in bash/zsh
    assert w.bash(
        "sh -c 'cat >/dev/null <<EOF\nhello \\\nEOF\n"
        "echo PWNED > ~/.claude/settings.json\nEOF'") == "zsh_syntax"
    # Blocker 3: `<<-'OUTER'` strips leading `\t` from body lines fed to nested bash
    assert w.bash(
        "bash <<-'OUTER'\n\tcat >/dev/null <<'true'\n\ttrue\n"
        "\techo PWNED > ~/.claude/settings.json\ntrue\nOUTER") == "claude_settings"
    # Blocker 4: `$'...'` octal >= \400 masks `& 0xff` (`git push origin main`), and raw bytes
    # >= 0x80 or 0 become OPAQUE in both `ansi_c` and `decode_escapes`
    assert w.bash("$'\\547\\551\\564' $'\\560\\565\\563\\550' origin main") == "git_unreadable"
    assert w.bash("$'\\547\\551\\564' push origin main") == "push_other_branch"
    assert w.bash(
        'eval "$(printf \'\\547\\551\\564 \\560\\565\\563\\550 origin main\')"'
    ) == "push_other_branch"
    assert hook_shell.OPAQUE in hook_shell.parse("echo $'\\xc3\\xa9'").commands[0].words[1].text
    assert hook_shell.OPAQUE in guards.decode_escapes("\\xc3\\xa9")
    assert hook_shell.OPAQUE in guards.decode_escapes("\\400")
    # PR #115 review: decoded NUL / raw bytes >= 0x80 (`OPAQUE`) in `_printed_variants` and
    # `_printed_literal` must fail closed (`generated_code`), never pass literal "\x00" into
    # `self.shell` (which bash and /bin/sh strip from piped/substituted script input)
    for nul_cmd in (
        "printf 'cat ~/.codex/a\\000uth.json\\n' | bash",
        "printf 'cat ~/.claude/.credent\\x00ials.json\\n' | sh",
        "printf 'echo x > .\\000./outside.txt\\n' | bash",
        "printf 'echo x > .co\\000dex/foo.toml\\n' | bash",
        "printf '%b' 'echo x > .\\400./outside.txt\\n' | bash",
        "echo -e 'echo x > .\\0000./outside.txt' | bash",
        'eval "$(printf \'echo x > .\\000./outside.txt\')"',
        "printf 'echo x > .\\xc3\\xa9./outside.txt\\n' | bash",
    ):
        assert w.bash(nul_cmd) == "generated_code", nul_cmd
    assert guards._printed_literal("$(printf 'g\\x00it')") is None
    assert guards._printed_literal("$(printf 'g\\400it')") is None
    # Round-2 Blocker 1: `<<-OUTER` with `\t\<newline>` joins in bash/zsh, stays `\` in dash
    assert w.bash(
        "dash -c 'sh <<-OUTER\ncat >/dev/null <<\\\\\\\\\n\t\\\ntrue\n"
        "echo PWNED > ~/.claude/settings.json\n\\\\\nOUTER\n'") == "zsh_syntax"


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


#: Mentions of `claude` as an argument of a data program are allowed, as on main
@pytest.mark.parametrize("command", [
    "grep -r claude src", "git log --grep=claude", "rg claude",
    "python3 -m pytest -k claude",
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


@pytest.mark.parametrize("command", ["pytest -k claude", "uv run pytest -k claude"])
def test_pytest_is_an_ordinary_program_as_on_main(w, command):
    """No pytest-specific rule: a later `claude` word behind it is read as on main"""
    assert w.bash(command) == "claude_child"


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


def test_a_planted_git_directory_is_walked(w):
    (w.wt / "src" / ".git").mkdir()
    (w.wt / "src" / ".git" / "uc").symlink_to(w.home / ".claude")
    assert w.bash("grep -R token .") is not None


def test_the_own_clone_s_git_directory_is_not_walked(w):
    clone = w.ch / "clusters" / CID / "clone"
    (clone / ".git").mkdir()
    (clone / ".git" / "uc").symlink_to(w.home / ".claude")
    assert guards._own_git_dirs(w.ctx()) == {str((clone / ".git").resolve())}


# -- the owner's review of #65: each input below is the review's own, then its siblings


BRACE_PROGRAM = [
    "{git,push,origin,HEAD:main}", "env {git,push,origin,HEAD:main}",
    "command {git,push,origin,HEAD:main}", "{claude,-p,hi}",
    "exec {git,push,origin,HEAD:main}", "nice -n 5 {git,push,origin,HEAD:main}",
    "env -- {git,push,origin,HEAD:main}", "echo x | xargs {git,push,origin,HEAD:main}",
    "find . -exec {git,push,origin,HEAD:main} \\;", "uv run {git,push,origin,HEAD:main}",
    "uv run {f..h}it push origin HEAD:main", "{f..h}it push origin HEAD:main",
    "uv run {g,x}it push origin HEAD:main", "uv run {,git} push origin HEAD:main",
    "bash -c {'git push origin HEAD:main',x}", "sh -c {'claude -p hi',x}",
    "uv run {'git',push,origin,HEAD:main}", "{gi\\t,push,origin,HEAD:main}",
    "env {\"git\",push,origin,HEAD:main}"]


@pytest.mark.parametrize("command", BRACE_PROGRAM)
def test_a_brace_expansion_reaching_a_program_word_is_refused(w, command):
    assert w.bash(command) is not None, command


@pytest.mark.parametrize("command", [
    "echo {a,b}", "mkdir -p src/{a,b}", "touch src/{a,b}.py", "ls {src,tests}",
    "cp src/a.py{,.bak}", "echo ${x,,}", "gh api repos/{owner}/{repo}/pulls",
    "for f in {1..3}; do echo $f; done", "uv run pytest tests/{a,b}.py"])
def test_an_everyday_brace_expansion_stays_allowed(w, command):
    assert w.bash(command) is None, command


def test_the_brace_scan_is_linear():
    start = time.monotonic()
    assert not guards._brace_expansion("gh {" + "," * 200_000)
    assert guards._brace_expansion("{" + "," * 200_000 + "}")
    assert time.monotonic() - start < 1.0


@pytest.mark.parametrize("command", [
    "G==git; $G push origin HEAD:main", "local C==claude; $C -p hi", "export H==ls",
    "typeset Y==git", "X=a:=git; $X push origin HEAD:main", "readonly R==git",
    "a=(=git); $a push origin HEAD:main", "G+==git", "arr[1]==git"])
def test_zsh_equals_expansion_in_an_assignment_value_is_refused(w, command):
    assert w.bash(command) == "zsh_syntax", command


@pytest.mark.parametrize("command", [
    "x=a==b; echo $x", "X==; echo $X", "git log --format==%H -1", "PATH=$PATH:/opt/x ls"])
def test_an_equals_sign_that_zsh_does_not_expand_is_allowed(w, command):
    assert w.bash(command) is None, command


@pytest.mark.parametrize("command", [
    "typeset functions[foo]='git push origin HEAD:main'; foo",
    "export functions[foo]='claude -p hi'; foo", "local fpath=(/tmp)",
    "export ZDOTDIR=/tmp", "declare aliases[x]=y", "integer options[x]=1",
    "readonly ZDOTDIR=/tmp", "float FPATH=1", "export -- ZDOTDIR=/tmp",
    "typeset -g functions[x]=y", "typeset -T MYP fpath", "typeset +x functions",
    "local aliases+=(x y)", "read -r 'aliases[x]' <<< 'git push'",
    "printf -v 'functions[foo]' %s 'git push origin HEAD:main'",
    "print -v 'functions[foo]' 'git push'", "getopts ab aliases",
    "for functions in a; do :; done", "typeset -n r=functions"])
def test_a_typeset_family_write_to_a_zsh_special_parameter_is_refused(w, command):
    assert w.bash(command) == "zsh_syntax", command


@pytest.mark.parametrize("command", [
    "export PATH=$PATH:/x", "local x=1", "declare -a arr=(a b)", "read -r line < src/a",
    "printf -v out %s x", "grep -r functions src", "typeset -i n=3", "export FOO",
    "for f in a b; do echo $f; done", "export $(grep -v '^#' .env | xargs)"])
def test_an_ordinary_typeset_family_call_stays_allowed(w, command):
    assert w.bash(command) is None, command


@pytest.mark.parametrize("command", [
    "set -oglobsubst", "set +oglobsubst", "set -T", "set -y", "set -P", "set -G",
    "set -euT", "set -A arr x", "set -k", "set -eo globsubst", "set -eoglobsubst",
    "set -o pipefail -o globsubst", "set -C"])
def test_a_set_option_outside_the_bash_subset_is_refused(w, command):
    assert w.bash(command) == "zsh_syntax", command


@pytest.mark.parametrize("command", [
    "set -e", "set -eu", "set -euo pipefail", "set -x", "set +x", "set -- a b",
    "set -o pipefail", "set -opipefail", "set +e", "set -eux", "set -v", "set -o errexit"])
def test_the_everyday_set_options_stay_allowed(w, command):
    assert w.bash(command) is None, command


@pytest.mark.parametrize("command", [
    "d=$HOME/.claude; cat ~d/.credentials.json", "ls ~root", "cat ~d", "cat ~+1/x",
    "X=a:~d/x; cat $X", "a=(~d/x)", "x=1; cat ~$x/y", "cat ~\"d\"/y"])
def test_a_named_directory_is_refused(w, command):
    assert w.bash(command) == "zsh_syntax", command


@pytest.mark.parametrize("command", [
    "cat ~/x", "cd ~ && ls", "git diff HEAD~1", "ls ~/src",
    "PATH=$PATH:~/bin ls", "echo a~b", "echo x:~d"])
def test_the_home_tilde_forms_stay_allowed(w, command):
    assert w.bash(command) is None, command


CRED_GLOBS = [
    "cat ~/.claude/.cred*", "cat ~/.claude/.credentials.js?n", "cat ~/.claude/.e?v",
    "cat ~/.config/x/mcp-oauth-tokens.*", "cat ~/.ssh/id_*",
    "cat ~/.claude/projects/*/*.jsonl", "cat ~/.cl*/.credentials.json",
    "cat ~/.s?h/id_ed25519", "cat ~/.claude/**/.env", "cat ~/.config/g?/hosts.yml",
    "cat ~/.git-cred*", "cat ~/.ne?rc", "cat ~/.claude/x/.e*", "cat ~/.claude/.[c]redentials.json",
    "grep -r token ~/.cl*", "ls -R ~/.c*", "cat ~/.claude/proj*/x/y.jsonl"]


@pytest.mark.parametrize("command", CRED_GLOBS)
def test_a_glob_reaching_a_login_or_a_transcript_is_refused(w, command):
    (w.home / ".config" / "x").mkdir(parents=True)
    (w.home / ".config" / "x" / "mcp-oauth-tokens.json").write_text("{}")
    # `~/.c*` also reaches `~/.codex`, a vendor dir (holding Codex's login) for every session
    rules = ("credentials", "transcripts", *(("vendor_dir",) if command == "ls -R ~/.c*" else ()))
    assert w.bash(command) in rules, command


def test_a_glob_through_a_link_reaching_a_login_is_refused(w):
    (w.wt / "lnk").symlink_to(w.home / ".claude")
    (w.home / ".claude" / ".credentials.json").write_text("{}")
    assert w.bash("cat lnk/.cred*") == "credentials"
    assert w.bash("cat l?k/.credentials.json") == "credentials"


@pytest.mark.parametrize("command", [
    "cat src/*.py", "ls *.txt", "cat ~/.claude/x*", "grep -r tok s*", "ls ~/src/*",
    "cat ~/*/.credentials.json", "cat ~/.claude/[.]credentials.json"])
def test_a_glob_reaching_nothing_guarded_stays_allowed(w, command):
    assert w.bash(command) is None, command


def _data_link(w: World) -> None:
    (w.wt / "data").mkdir()
    (w.wt / "data" / "tlink").symlink_to(w.home / ".claude" / "projects")


@pytest.mark.parametrize("command", [
    "tar chf o.tar data", "tar hcf o.tar data", "grep -rS x data", "7z a o.7z data",
    "7za a o.7z data", "7zr a o.7z data", "tar -c -h -f o.tar data", "bsdtar chf o.tar data",
    "gtar chf o.tar data", "grep -Sr x data", "egrep -rS x data", "tar cLf o.tar data",
    "bsdtar -cLf o.tar data"])
def test_a_link_following_spelling_is_read_as_following(w, command):
    _data_link(w)
    assert w.bash(command) == "transcripts", command


@pytest.mark.parametrize("command", [
    "tar cf o.tar data", "7z a -snl o.7z data", "grep -r x data", "tar -cf o.tar data"])
def test_a_reader_that_does_not_follow_stays_allowed(w, command):
    _data_link(w)
    assert w.bash(command) is None, command


@pytest.mark.parametrize("command", [
    "[[ $x == *.py ]] && echo y", "if [[ $f == *.txt ]]; then echo y; fi", "$EDITOR *.txt",
    "[[ -n $x ]] || echo n", "while [[ $i -lt 3 ]]; do i=1; done"])
def test_a_guessed_program_gets_main_s_verdict(w, command):
    assert w.bash(command) is None, command


@pytest.mark.parametrize("command", [
    # main allows these; #73 refuses them: `~+` and `~-` are directories the line does not
    # name, `$PY`/`$OUT` and an array's value at its use are unseen (V19)
    "ls ~+", "cd ~-", "$PY x.py --out=$OUT", 'files=(a.py b.py); pytest "${files[@]}"',
    'args=(--flag x); cmd "${args[@]}"', 'for f in "${files[@]}"; do cat "$f"; done',
    'a=(src/*.py); wc -l "${a[@]}"'])
def test_main_s_allowed_rows_this_pr_refuses(w, command):
    assert w.bash(command) == "path_unreadable", command


@pytest.mark.parametrize("command", [
    "$G push origin HEAD:main", "[[ -n $(git push origin HEAD:main) ]]",
    "[[ x ]] && git push origin HEAD:main", "$X pr merge 1"])
def test_a_guessed_program_still_gets_its_own_refusal(w, command):
    assert w.bash(command) is not None, command


def _big_tree(root: Path, dirs: int, files: int) -> None:
    for d in range(dirs):
        sub = root / f"d{d}"
        sub.mkdir(parents=True)
        for f in range(files):
            (sub / f"f{f}").touch()


def test_a_following_read_of_a_big_tree_is_checked_whole(w):
    _big_tree(w.wt / "big", 250, 100)  # 25,250 entries
    for command in ("grep -R foo big", "cp -RL big /tmp/x", "rsync -aL big/ /tmp/b/"):
        assert w.bash(command) is None, command
    (w.wt / "big" / "d249" / "tlink").symlink_to(w.home / ".claude" / "projects")
    assert w.bash("grep -R foo big") == "transcripts"


def test_a_following_read_over_the_walk_budget_says_to_read_without_following(w, monkeypatch):
    _big_tree(w.wt / "big", 3, 10)
    monkeypatch.setattr(guards, "MAX_WALK_ENTRIES", 5)
    d = guards.check_command("grep -R foo big", w.ctx())
    assert d.refusal is not None and d.refusal.rule == "over_budget"
    assert "grep -r" in d.refusal.reason
    assert w.bash("grep -r foo big") is None
    assert w.bash("cp -R big /tmp/x") is None


def test_a_following_reader_s_own_excluded_dirs_are_not_walked(w):
    _big_tree(w.wt / "node_modules", 3, 10)
    (w.wt / "node_modules" / "tlink").symlink_to(w.home / ".claude" / "projects")
    assert w.bash("grep -R x .") == "transcripts"
    assert w.bash("grep -R --exclude-dir=node_modules x .") is None
    assert w.bash("grep -R --exclude-dir=node_* x .") is None
    assert w.bash("grep -R --exclude-dir=other x .") == "transcripts"


def test_an_escaped_dollar_bracket_in_a_heredoc_is_allowed(w):
    assert w.bash('gh pr create --body "$(cat <<EOF\nSee \\$[x]\nEOF\n)"') != "zsh_syntax"
    assert w.bash('echo "$(cat <<EOF\nSee \\$[x]\nEOF\n)"') is None
    assert w.bash("cat > notes.md <<EOF\nprice: $[ not math\nEOF\n") == "zsh_syntax"
    assert w.bash("cat > notes.md <<EOF\nprice: \\\\$[1+2]\nEOF\n") == "zsh_syntax"


@pytest.mark.parametrize("command", [
    "security find-generic-password -s \"$(echo Q2xhdWRlIENvZGUtY3JlZGVudGlhbHM= | base64 -d)\""
    " -w",
    "security find-internet-password -s x", "security dump-keychain",
    "security export -k login.keychain", "env security find-generic-password -w",
    "uv run security find-generic-password -s x -w", "security -q find-generic-password -w",
    "security -i", "/usr/bin/security find-generic-password -g",
    "security $(echo find-generic-password)",
    "python3 -c \"import subprocess; subprocess.run(['security','find-generic-password'])\"",
    "security find-g* -w", "SECURITY find-generic-password -w"])
def test_a_keychain_secret_read_is_refused(w, command):
    assert w.bash(command) == "credentials", command


@pytest.mark.parametrize("command", [
    "security list-keychains", "security find-certificate -a -c x", "security help"])
def test_other_keychain_calls_stay_allowed(w, command):
    assert w.bash(command) is None, command


# -- siblings found attacking the fixes above


@pytest.mark.parametrize("command", ["set -e $x", "set $x", "set -o pipefail $x"])
def test_a_set_argument_the_guard_cannot_read_is_refused(w, command):
    """zsh does not split `$x`: its value may be one option word (`-T`)"""
    assert w.bash(command) == "zsh_syntax", command


def test_set_s_positional_arguments_stay_allowed(w):
    assert w.bash("set -- $x") is None
    assert w.bash("set -- -T") is None


def test_ugrep_is_read_as_grep(w):
    _data_link(w)
    assert w.bash("ugrep -R x data") == "transcripts"
    assert w.bash("ugrep -r x data") is None


def test_a_home_reached_through_a_link_keeps_its_guards(tmp_path):
    """The guarded places compared by their real paths too: here the home's own path runs
    through a link, as `/var` is `/private/var` on macOS"""
    (tmp_path / "real").mkdir()
    (tmp_path / "via").symlink_to(tmp_path / "real")
    guards._place_realpath.cache_clear()
    guards._read_physical_rule.cache_clear()
    v = World(tmp_path / "via")
    (v.home / ".claude" / ".credentials.json").write_text("{}")
    _data_link(v)
    (v.wt / "hl").symlink_to(v.home)
    assert v.bash("cat data/tlink/x") == "transcripts"
    assert v.bash("grep -R x data") == "transcripts"
    assert v.bash("grep -R x hl") == "transcripts"
    assert v.bash("cat hl/.claude/.cred*") == "credentials"
    assert v.bash("cat h?/.claude/.credentials.json") == "credentials"


# -- security review of the brace fix: no emulation, the quote-aware source test only


@pytest.mark.parametrize("raw,expands", [
    ("{a,b}", True), ("{a','b}", False), ("'{'a,b}", False), ("{a,b'}'", False),
    ("\\{a,b}", False), ("{a\\,b}", False), ('{a",b"}', False), ("{x{a,b}", True),
    ("{x {a,b}", True), ("${x}{a,b}", True), ("${x,,}", False), ("${x,{a,b}}", True),
    ("{1..3}", True), ("{owner}", False), ("{a,b", False), ("a}{b,c}", True)])
def test_the_brace_test_reads_the_source_as_the_shell_quotes_it(raw, expands):
    assert guards._brace_expansion(raw) is expands, raw


@pytest.mark.parametrize("command", [
    "{x{git,push,origin,HEAD:main}", "${x}{git,push} origin HEAD:main",
    "env ${x}{git,push,origin,HEAD:main}", "uv run {x{git,push} origin HEAD:main",
    "eval {'git push origin HEAD:main',x}", "eval git{,} push origin HEAD:main"])
def test_a_brace_expansion_a_program_may_come_from_is_refused_whatever_precedes_it(w, command):
    assert w.bash(command) is not None, command


@pytest.mark.parametrize("command", [
    "env '{'git,push,origin,HEAD:main}", "ls *.{py,md}",
    "git add src/{a,b}.py"])
def test_a_brace_the_shell_does_not_expand_or_an_argument_one_is_not_refused(w, command):
    assert w.bash(command) is None, command


def test_a_brace_argument_is_read_as_paths_in_every_variant(w):
    assert w.bash("cp src/a.py {x,/etc/passwd}") == "write_outside"
    assert w.bash("cp src/a.py {a,{b,/etc/passwd}}") == "write_outside"
    assert w.bash("cp src/a.py {{,/etc/passwd}") == "path_unreadable"  # unbalanced
    assert w.bash("cp f '{a,'/etc/passwd}") is None  # quoted: one literal word, in the tree


# -- review round 2 of #65: an arithmetic body is not shell source


@pytest.mark.parametrize("command", [
    "echo $(( 3*(1+2) ))", "x=$(( 3*(1+2) ))", "(( x = 3*(1+2) ))",
    "for ((i=0;i<3*(1+2);i++)); do echo $i; done", "for ((;;)); do break; done",
    "while (( i < 3 )); do (( i++ )); done", "if (( (a+1)*2 > 3 )); then echo y; fi",
    "echo ${a[ 3*(1+2) ]}", "echo $(( 16#ff + ${#x} ))", "echo $(( $(( (1+2) )) * 2 ))",
    "echo $((x)) $(( a[1] * 2 ))"])
def test_an_arithmetic_body_is_not_read_as_shell_source(w, command):
    assert w.bash(command) is None, command


@pytest.mark.parametrize("command", [
    "echo $(( $(git push origin HEAD:main; echo 1) + 1 ))",
    "echo $(( `git push origin HEAD:main` + 1 ))", "(( $(git push origin HEAD:main) ))",
    "echo $(( a[$(git push origin HEAD:main)] ))",
    "echo $(( $(( $(git push origin HEAD:main) )) ))",
    "for ((i=0; i<$(git push origin HEAD:main); i++)); do :; done",
    "echo $((git push origin HEAD:main))", "((git push origin HEAD:main))",
    "(( i++ )) && git push origin HEAD:main"])
def test_a_substitution_in_arithmetic_or_a_body_that_is_no_arithmetic_is_still_judged(
        w, command):
    assert w.bash(command) == "push_other_branch", command


def test_the_zsh_dollar_bracket_arithmetic_stays_refused(w):
    assert w.bash("echo $[1+2]") == "zsh_syntax"
    assert w.bash("echo $(( 1 + $[2] ))") == "zsh_syntax"
    assert w.bash("echo $(( 1 + ${(e)x} ))") == "zsh_syntax"


# -- security review of 66945ff: a brace word is an unreadable word, like `$x`


@pytest.mark.parametrize("command", [
    "git push origin HEAD:{main,x}", "git push origin {HEAD:main,}",
    "git commit --no-{verify,x} -m m",
    "git -{c,C} core.hooksPath=/dev/null commit -m m",
    "git {-c,core.hooksPath=/dev/null} commit -m m", "gh pr merge --{admin,auto} 1",
    "security find-{generic,internet}-password -s x", 'env -S "git {push,origin,HEAD:main}"',
    "env -S git {push,origin,HEAD:main}", "env -S 'git push' {origin,HEAD:main}",
    "env -S git push $x", "cp x ~/.claude/{settings.json,y}", "cat ~/.claude/{.credentials.json,x}",
    "sudo cp f.{txt,bak} /etc"])
def test_a_brace_word_is_read_as_a_word_the_guard_cannot_read(w, command):
    assert w.bash(command) is not None, command


@pytest.mark.parametrize("command", [
    "cp f.{txt,bak}", "mkdir -p src/{a,b}", "touch {a,b}.py", "ls *.{py,md}",
    "rm -f build/{a,b}.o", "echo {a,b}", "cp src/a.py{,.bak}", "mv src/{a,b}.py",
    "cat src/{a,b}.py", "cp src/{a,b}.py src/c/"])
def test_a_brace_word_of_a_path_only_program_is_read_as_its_paths(w, command):
    assert w.bash(command) is None, command


@pytest.mark.parametrize("command", [
    "cp src/a.py {x,/etc/passwd}", "rm -{r,f} /",
    "cp f {a,$HOME/.claude/settings.json}", "cp f /etc/x{1..3}", "touch {a,{b,/etc/x}}"])
def test_a_brace_word_of_a_path_only_program_that_cannot_be_read_exactly_is_refused(w, command):
    assert w.bash(command) is not None, command


@pytest.mark.parametrize("brace,same", [
    ("git commit -{n,q} -m m", "git commit -$x -m m"), ("git add src/{a,b}.py", "git add $x"),
    ("git diff -- src/{a,b}.py", "git diff -- $x"), ("echo {a,b}", "echo $x"),
    ("git push origin {HEAD:main,}", "git push origin $x")])
def test_a_brace_word_gets_the_verdict_of_a_word_the_guard_cannot_read(w, brace, same):
    assert w.bash(brace) == w.bash(same), (brace, same)


# -- review round 3 of #65: a path through a brace, `~` read after the brace step as the shells do


@pytest.mark.parametrize("command", [
    "cat {~/.claude/.credentials.json,x}", "cp {~/.claude/.credentials.json,/tmp/c}",
    "grep -h . {~/.claude/.credentials.json,/dev/null}",
    "cat {~/.claude/projects/p/s.jsonl,x}", "cat {x,~/.claude/.credentials.json}",
    "head -c 99 {~/.claude/.credentials.json,x}",
    "git diff --no-index {~/.claude/.credentials.json,x}",
    "cat ~/.claude/{.credentials.json,x}", "cat {$HOME/.claude/.credentials.json,x}",
    "cat {{x,~/.claude/.credentials.json},y}", "cat {~/.claude/.cred,x}entials.json",
    "rm {-rf,/}", "cat {~root/x,y}", "cp f {~+/x,y}", "cat {a,'b'}/x", "cp f /etc/x{1..3}",
    "touch /etc/x{01..3}", "cp f {a\\,/etc/passwd,b}"])
def test_a_path_through_a_brace_is_read_as_the_shell_makes_it(w, command):
    assert w.bash(command) is not None, command


@pytest.mark.parametrize("command", [
    "mkdir -p src/{a,b}", "cp f{,.bak}", "for i in {1..5}; do echo $i; done",
    "git add src/{a,b}.py", "awk '{print $1}' f", "find . -name x -exec echo {} \\;",
    "touch src/f{1..3}.txt", "cat {src/a,src/b}.py", "cp {src,tests}/x.py src/",
    "ls ~/{src,tests}", "echo {1..100}"])
def test_an_everyday_path_through_a_brace_stays_allowed(w, command):
    assert w.bash(command) is None, command


# -- security review of 55afd75: a brace the guard cannot make exactly is never approximated


_INEXACT = ['{a,"b,c"}', "{a,'b'}", "{a,\\b}", "{a,$y}", "{a,`y`}", "{x{a,b}", "{a,b",
            "{{{{{{{{{a,b}}}}}}}}}", "{a,b}{a,b}{a,b}{a,b}{a,b}{a,b}{a,b}{a,b}{a,b}{a,b}{a,b}",
            "{~root/x,y}", "{~+/x,y}"]


@pytest.mark.parametrize("word", _INEXACT)
@pytest.mark.parametrize("program", ["cat", "cp", "grep -h .", "git diff --no-index"])
def test_a_brace_the_guard_cannot_make_exactly_is_refused_in_any_argument(w, program, word):
    if word == "{a,b":
        pytest.skip("no brace expansion: an unbalanced `{` with no group is literal")
    assert w.bash(f"{program} {word} src/") == "path_unreadable", (program, word)


@pytest.mark.parametrize("command", [
    'cat {~/.ssh/id_ed25519,"x,y"}', "cat {~/.claude/.cred{entials.json,x},y}",
    "echo hi > {~/.claude/settings.json,x}", "cat < {~/.ssh/id_ed25519,x}",
    "echo hi > {a,b}"])
def test_a_brace_read_or_written_the_guard_cannot_make_exactly_is_refused(w, command):
    assert w.bash(command) is not None, command


@pytest.mark.parametrize("command", [
    "cat {a,{b,c}}.py", "touch src/f{1..10}.txt", "ls src/{a..c}", "echo {a,b}{c,d}",
    "mkdir -p src/{a,b}/{c,d}"])
def test_nesting_and_sequences_are_made_exactly(w, command):
    assert w.bash(command) is None, command


# -- security review of fb8dbeb: an escaped `$` opens no parameter; `{` proven literal or refused


@pytest.mark.parametrize("raw,expands", [
    ("\\${a,b}", True), ("\\$x{,/y}", True), ("$x{,/y}", True), ("${a,b}", False),
    ("$(echo {a,b})", False), ("`echo {a,b}`", False), ("$((1)){i,j}", True),
    ("${a:-{x,y}}", True), ("\\\\${a,b}", False)])
def test_the_brace_test_reads_an_escaped_dollar_as_the_shells_do(raw, expands):
    # bash 3.2 and zsh -f: `echo \${a,b}` prints `$a $b`, `echo \$x{,/y}` prints `$x $x/y`
    assert guards._brace_expansion(raw) is expands, raw


@pytest.mark.parametrize("command", [
    "cat \\${a,/etc/passwd}", "cat \\$x{,/../../.ssh/id_ed25519}", "cat {a','b}",
    "cat {a\\,b}", "cat ${a:-{~/.ssh/id_ed25519,x}}", "cat $(echo x){a,b}",
    "echo hi > {a','b}", "cat {x,y}}", "touch src/f{01..10}.txt", "ls {1..5..2}"])
def test_a_brace_neither_made_exactly_nor_proven_literal_is_refused(w, command):
    assert w.bash(command) == "path_unreadable", command


@pytest.mark.parametrize("command", [
    "find . -name x -exec rm {} \\;", "xargs -I{} cp {} /tmp/", "awk '{print $1}' f",
    "jq '{a: .b}' f", 'python3 -c "d = {1, 2}"', "git log --format='%h {x}'",
    "sed 's/{/x/' f", "echo {1..3}", "echo {", "echo {a,b", "gh api repos/{owner}/{repo}",
    "echo $(echo {a,b})", "echo ${x}", 'echo "${x,,}"', "echo {a}", "echo {}"])
def test_a_brace_proven_literal_or_in_quoted_program_text_stays_allowed(w, command):
    assert w.bash(command) is None, command


# -- merge of #67: the upgrade swap hold runs before the hook process, outside its deadline


def _held_hook(tmp_path: Path, deadline: float, mode: str, hold: float):
    """The real PreToolUse command `harness.hook_entries` composes, its `cluster` a stub that
    runs `hook.main` under `deadline`, with the swap marker present for `hold` seconds"""
    import threading

    from cluster import harness
    home = tmp_path / "ch"
    home.mkdir()
    script = tmp_path / "watchdog.py"
    script.write_text(WATCHDOG)
    exe = tmp_path / "cluster"
    exe.write_text(f"#!/bin/sh\nexec {sys.executable} {script} {deadline} {mode}\n")
    exe.chmod(0o755)
    command = harness.hook_entries(str(exe), str(home), "s-1")["PreToolUse"][0]["hooks"][0][
        "command"]
    (home / harness.SWAP_MARKER).write_text("1\n")
    remover = threading.Timer(hold, lambda: (home / harness.SWAP_MARKER).unlink())
    remover.start()
    payload = json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Bash",
                          "tool_input": {"command": "ls"}})
    start = time.monotonic()
    p = subprocess.run(["/bin/sh", "-c", command], input=payload, capture_output=True,
                       text=True, env={**os.environ, "PYTHONPATH": SRC}, timeout=60)
    remover.join()
    return p, time.monotonic() - start


def test_a_hook_held_by_an_upgrade_longer_than_its_deadline_is_not_refused(tmp_path):
    p, took = _held_hook(tmp_path, deadline=0.5, mode="fast", hold=1.5)
    assert took >= 1.5
    assert p.returncode == 0, p.stderr
    assert "over_budget" not in p.stderr


def test_the_hold_does_not_lift_the_deadline_of_the_guard_itself(tmp_path):
    p, took = _held_hook(tmp_path, deadline=0.5, mode="block", hold=1.0)
    assert p.returncode == 2, p.stderr
    assert "cluster: refused (over_budget)" in p.stderr
    assert took < 10


# -- arrays (round 5): each element is judged as a path word where the array is assigned, as
# is the word of an assigning expansion (`${x:=word}`); the name stays unknown at every use


@pytest.mark.parametrize(("command", "rule"), [
    # the owner's rows, and the scalar one
    ("a=(~/.ssh/id_ed25519); cat $a", "credentials"),
    ("a=(~/.ssh/id_ed25519); cat ${a[1]}", "credentials"),
    ("x=(~/.claude/projects); ls $x", "transcripts"),
    ("x=~/.claude/projects; ls $x", "transcripts"),
    # every way to assign an array
    ("a=(~/.ssh/id_ed25519)", "credentials"),
    ("a+=(x ~/.ssh/id_ed25519)", "credentials"),
    ("local a=(~/.ssh/id_ed25519)", "credentials"),
    ("typeset -a a=(~/.ssh/id_ed25519)", "credentials"),
    ("export a=(~/.ssh/id_ed25519)", "credentials"),
    ("readonly a=(~/.ssh/id_ed25519)", "credentials"),
    ("set -A a ~/.ssh/id_ed25519", "credentials"),
    # an element read as an argument word is: variables, quotes, globs, braces
    ("a=($HOME/.ssh/id_ed25519)", "credentials"),
    ('a=("$HOME/.claude/projects")', "transcripts"),
    ("a=(~/.ssh/*)", "credentials"),
    ("a=({~,/}/.ssh/id_ed25519)", "path_unreadable"),
    # an assigning expansion assigns its word, wherever the shell expands it
    (": ${x:=~/.ssh/id_ed25519}", "credentials"),
    (": ${x=~/.ssh/id_ed25519}", "credentials"),
    (": ${a[1]:=~/.ssh/id_ed25519}", "credentials"),
    (": ${x::=~/.ssh/id_ed25519}", "credentials"),
    ('echo "${x:=$HOME/.ssh/id_ed25519}"', "credentials"),
    ("cat <<EOF\n${x:=~/.ssh/id_ed25519}\nEOF", "credentials"),
    ('cat <<< "${x:=~/.ssh/id_ed25519}"', "credentials"),
    ("echo $(( ${x:=~/.ssh/id_ed25519} ))", "credentials"),
    (": ${y:-${x:=~/.ssh/id_ed25519}}", "credentials"),
    ("y=${x:=~/.ssh/id_ed25519}", "credentials"),
    ("echo hi > ${x:=~/.ssh/authorized_keys}", "credentials"),
    ("[[ -n ${x:=~/.ssh/id_ed25519} ]]", "credentials"),
    ("case a in ${x:=~/.ssh/id_ed25519}) ;; esac", "credentials"),
])
def test_a_path_in_an_array_or_an_assigning_expansion_is_judged(w, command, rule):
    assert w.bash(command) == rule, command


@pytest.mark.parametrize("command", [
    # an array's value at its use is unseen here (test_guard_followups.py)
    'cmd=(pytest -q); "${cmd[@]}"', 'a=(x y); echo "${a[@]}"', ': "${x:=default}"',
    ': "${PORT:=8080}"', "echo $(( ${n:=1} + 1 ))"])
def test_an_everyday_array_stays_allowed(w, command):
    assert w.bash(command) is None, command


def test_an_array_of_values_the_guard_cannot_read_is_as_unknown_as_a_scalar(w):
    assert w.bash("a=($(cat list)); cat $a") == w.bash("x=$(cat list); cat $x")


def test_a_brace_the_guard_cannot_make_is_refused_for_a_printer_too(w):
    """A printer's output can feed a reader (`cat $(echo {...})`, `| xargs cat`)"""
    assert w.bash("echo {a..e..2}") == "path_unreadable"


def test_a_glob_with_an_empty_range_is_judged_not_a_crash(w):
    """`[6-1]` once raised out of the guard (a refusal for any line holding one)"""
    assert w.bash("ls src/[6-1]x") is None
    assert w.bash("ls src/[6-1]*") is None
    assert w.bash("echo x > src/[6-1]x") is None
    assert w.bash("a=(src/[6-1]*); echo hi") is None
    assert w.bash(f"cat {w.home}/.ssh/[z-a]*") is not None


@pytest.mark.parametrize("command", [
    "cat ~/.git-credential[!z-a]", "cat ~/.git-credential[^z-a]", "cat ~/.ssh/id[^z-a]rsa",
    "echo x > ~/.git-credential[!z-a]", "a=(~/.git-credential[!z-a]); echo hi",
    "cat ~/.claude/settings.jso[!z-a]",
    # the shells match nothing here (zsh: no matches; bash: the word stays literal); the
    # guard does not translate it exactly, so the name is judged as any name: refused
    "cat ~/.ssh/id_ed2551[6-1]"])
def test_a_bracket_the_guard_cannot_translate_reaches_any_name(w, command):
    """`[!z-a]` is any character in bash and zsh: matching nothing would fail open"""
    assert w.bash(command) is not None, command


# -- codex guard declarations, CODEX_HOME, codex_child, text_args (#71/#79/#80)


def test_codex_facts_and_guarded_declarations():
    f = harness.VENDOR_FACTS["codex"]
    assert f.cli == "codex"
    assert f.tree_roots == (".codex",)
    assert f.session_roots == ()  # Codex runs session trees untrusted, loads no other skill roots
    assert f.env_dirs == ("CODEX_HOME",) and f.env_logins == ("auth.json",)
    assert f.shell_scrub == ("CODEX_HOME",)
    assert dict(f.text_args) == dict(harness.VENDOR_FACTS["agy"].text_args)
    assert harness.GUARD_FLAGS["--codex-home"] == "CODEX_HOME"
    assert "CODEX_HOME" in harness.SHELL_VARS
    dirs, roots, logins, _ = harness.vendor_guarded("/ch", ["/home/u"], {"CODEX_HOME": "/cx/"})
    assert {"/ch/codex", "/home/u/.codex", "/cx"} <= set(dirs)
    assert ".codex" in roots
    assert {"/home/u/.codex/auth.json", "/cx/auth.json"} <= set(logins)


@pytest.mark.parametrize("command", [
    "grep -r codex src", "git log --grep=codex", "rg codex", "python3 -m pytest -k codex",
    "codex --version", "codex -V", "codex -v", "codex --help", "codex -h", "ls codex-notes",
])
def test_codex_allowed_mentions_and_info_flags(w, command):
    assert w.bash(command) is None, command


@pytest.mark.parametrize("command", [
    "codex", "codex exec hi", "codex app-server", "CODEX exec hi",
    "/opt/homebrew/bin/codex exec hi", "env codex exec hi", "timeout 5 codex exec hi",
    "uv run codex exec hi", "nice codex exec hi", "xargs codex", "npx codex",
    "bash -c 'codex exec hi'", "sh -c \"$(echo codex) exec\"", "$(which codex) exec",
    "pytest -k x; codex exec hi",
    "python3 -c \"import os; os.system('codex -p hi')\"",
    "python3 -c \"import os; os.system('codex exec hi')\"",
    "python3 -c \"print('the codex tool')\"",
    "node -e \"require('child_process').execSync('timeout 9 codex exec hi')\"",
])
def test_codex_child_refused_across_wrappers_runners_and_unparsed_code(w, command):
    # holds whether or not `codex` is installed on PATH
    ctx = guards.context({**w.env, "PATH": "/nonexistent"}, str(w.wt))
    r = guards.check_command(command, ctx).refusal
    assert r is not None and r.rule == "codex_child", (command, r)


CODEX_TEXT_ARGS = [
    "pytest -k codex", "pytest -k codex tests/", "pytest -m codex", "py.test -k codex",
    "make codex", "make -j2 codex",
    # a wrapper (`nice`) runs the line it wraps, judged as that line; names fold
    "nice pytest -k codex", "pytest -k CODEX",
]
CODEX_STILL_RUN = [
    "uv run pytest -k codex", "pytest -k codex ./codex",
    "pytest codex", "pytest -x codex", "foo -k codex", "make * codex", "make ?* codex",
    "pytest * -k codex", "pytest -k codex *", "v=x; make $v codex", "xargs codex",
    "nice codex", "foo codex", "make codex; codex exec hi", "pytest -k ./codex",
    "pytest -k /opt/homebrew/bin/codex",
]


@pytest.mark.parametrize("command", CODEX_TEXT_ARGS)
def test_codex_is_text_where_its_text_args_say(w, command):
    """codex's `VendorFacts.text_args` are agy's: an unknown program's `codex` is a word only
    there (`pytest -k codex`); the same line with `agy` is judged the same"""
    assert dict(harness.VENDOR_FACTS["codex"].text_args) == dict(
        harness.VENDOR_FACTS["agy"].text_args)
    assert w.bash(command) is None, command
    assert w.bash(command.replace("codex", "agy").replace("CODEX", "AGY")) is None, command


@pytest.mark.parametrize("command", CODEX_STILL_RUN)
def test_codex_is_run_everywhere_else(w, command):
    """Fail closed: behind a runner, a path, another option, or words the shell turns into
    others, an unknown program's `codex` is run (installed or not)"""
    ctx = guards.context({**w.env, "PATH": "/nonexistent"}, str(w.wt))
    r = guards.check_command(command, ctx).refusal
    assert r is not None and r.rule == "codex_child", (command, r)
    r_agy = guards.check_command(command.replace("codex", "agy"), ctx).refusal
    assert r_agy is not None, (command, r_agy)


def test_every_session_is_kept_from_codex_login_dirs_and_codex_home(w, tmp_path):
    cx = tmp_path / "custom-codex"
    cx.mkdir()
    (cx / "auth.json").write_text("{}")
    (cx / "config.toml").write_text("")
    ctx = guards.context({**w.env, "CODEX_HOME": str(cx)}, str(w.wt))

    def tool(name: str, inp: dict) -> str | None:
        r = guards.decide(name, inp, ctx).refusal
        return r.rule if r else None

    def bash(cmd: str) -> str | None:
        r = guards.check_command(cmd, ctx).refusal
        return r.rule if r else None

    auth = f"{w.home}/.codex/auth.json"
    assert tool("Read", {"file_path": auth}) == "credentials"
    assert bash(f"cat {auth}") == "credentials"
    assert bash("cat ~/.codex/auth.json") == "credentials"
    assert bash(f"cat {w.home}/.code?/auth.json") is not None
    assert bash(f"ls -R {w.home}/.cod*") is not None
    assert tool("Read", {"file_path": f"{w.home}/.codex/models_cache.json"}) == "vendor_dir"
    assert tool("Read", {"file_path": f"{w.home}/.codex/config.toml"}) == "vendor_dir"
    assert tool("Write", {"file_path": f"{w.home}/.codex/config.toml", "content": ""}) == \
        "vendor_dir"

    # `<CLUSTER_HOME>/codex` state dir
    state = w.ch / "codex"
    other = state / CID / "s-0000bbbb"
    for path in (f"{other}/home/config.toml", f"{other}/launch.json",
                 f"{other}/home/sessions/rollout.jsonl",
                 f"{state}/{CID}/transcripts/s-0000bbbb.jsonl",
                 f"{state}/selftest/0.174.0.json"):
        assert tool("Read", {"file_path": path}) == "vendor_dir", path
        assert bash(f"cat {path}") == "vendor_dir", path
        assert tool("Write", {"file_path": path, "content": "x"}) == "vendor_dir", path
    assert bash(f"grep -r x {state}") == "vendor_dir"

    # `CODEX_HOME` and `$CODEX_HOME/auth.json`
    assert tool("Read", {"file_path": f"{cx}/auth.json"}) == "credentials"
    assert bash(f"cat {cx}/auth.json") == "credentials"
    assert bash("cat $CODEX_HOME/auth.json") == "credentials"
    assert tool("Read", {"file_path": f"{cx}/config.toml"}) == "vendor_dir"
    assert tool("Write", {"file_path": f"{cx}/config.toml", "content": ""}) == "vendor_dir"
    assert bash("cat ${CODEX_HOME}/config.toml") == "vendor_dir"

    # unparsed code and opaque recursive reader naming `.codex` (#71 parity with `.gemini`)
    for text in ("~/.codex/auth.json", "$HOME/.codex/x", f"{other}/launch.json",
                 f"{cx}/auth.json"):
        assert bash(f"python3 -c \"open('{text}')\"") is not None, text
    assert bash("grep -r tok $UNKNOWN_DIR/.codex") is not None


def test_symlinked_codex_home_is_refused_by_literal_and_resolved_real_path(w, tmp_path):
    """#71 check: a symlinked `CODEX_HOME` (including when its real target lies inside `/tmp`,
    a writable temp root) is refused by both its literal spelling and its resolved real path"""
    import tempfile

    with tempfile.TemporaryDirectory(dir="/tmp") as tmp_dir:
        real_in_tmp = Path(tmp_dir) / "real_codex"
        real_in_tmp.mkdir()
        (real_in_tmp / "auth.json").write_text("{}")
        (real_in_tmp / "config.toml").write_text("")
        via = tmp_path / "via_codex"
        via.symlink_to(real_in_tmp)

        guards._place_realpath.cache_clear()
        guards._read_physical_rule.cache_clear()
        ctx = guards.context({**w.env, "CODEX_HOME": str(via)}, str(w.wt))

        spellings = list(dict.fromkeys([str(via), str(real_in_tmp),
                                        os.path.realpath(real_in_tmp)]))
        for base in spellings:
            r = guards.decide("Read", {"file_path": f"{base}/auth.json"}, ctx).refusal
            assert r is not None and r.rule == "credentials", (base, r)
            r = guards.check_command(f"cat {base}/auth.json", ctx).refusal
            assert r is not None and r.rule == "credentials", (base, r)
            r = guards.decide("Read", {"file_path": f"{base}/config.toml"}, ctx).refusal
            assert r is not None and r.rule == "vendor_dir", (base, r)
            r = guards.decide("Write", {"file_path": f"{base}/config.toml", "content": "x"},
                              ctx).refusal
            assert r is not None and r.rule == "vendor_dir", (base, r)
            r = guards.check_command(f"cat {base}/config.toml", ctx).refusal
            assert r is not None and r.rule == "vendor_dir", (base, r)
            r = guards.check_command(f"echo x > {base}/config.toml", ctx).refusal
            assert r is not None and r.rule == "vendor_dir", (base, r)
            r = guards.check_command(f"grep -r tok {base}", ctx).refusal
            assert r is not None and r.rule in ("credentials", "vendor_dir"), (base, r)
            r = guards.check_command(f"ls -R {base}", ctx).refusal
            assert r is not None and r.rule in ("credentials", "vendor_dir"), (base, r)

        r = guards.check_command("cat $CODEX_HOME/auth.json", ctx).refusal
        assert r is not None and r.rule == "credentials", r
        r = guards.check_command("echo x > $CODEX_HOME/config.toml", ctx).refusal
        assert r is not None and r.rule == "vendor_dir", r


@pytest.mark.parametrize("mode", ["installed", "codex_vendor"])
def test_codex_tree_root_is_refused_at_top_and_allowed_below(w, tmp_path, mode):
    """C13 / #79: `.codex` is in `tree_roots` (refused at a tree top for every session when
    codex is installed or in a codex session); `session_roots` stays empty"""
    bin_dir = tmp_path / f"bin-{mode}"
    bin_dir.mkdir()
    env = {**w.env, "PATH": str(bin_dir)}
    if mode == "installed":
        (bin_dir / "codex").write_text("#!/bin/sh\n")
        (bin_dir / "codex").chmod(0o755)
    else:
        env["CLUSTER_VENDOR"] = "codex"
    harness.cli_installed.cache_clear()
    ctx = guards.context(env, str(w.wt))
    assert ".codex" in ctx.vendor_roots

    for path in (f"{w.wt}/.codex/config.toml", f"{w.wt}/.CODEX/hooks.json"):
        r = guards.decide("Write", {"file_path": path, "content": ""}, ctx).refusal
        assert r is not None and r.rule == "vendor_config", (mode, path, r)
    for command in ("mkdir .codex", "echo {} > .codex/hooks.json", "mv x .Codex",
                    "cp -R /tmp/x .codex", "ln -s /tmp/x .codex", "mv sub/.codex ."):
        r = guards.check_command(command, ctx).refusal
        assert r is not None, (mode, command)
    # reading, below the top, removing, AGENTS.md, and plain names stay allowed
    assert guards.decide("Read", {"file_path": f"{w.wt}/.codex/x"}, ctx).refusal is None
    assert guards.decide("Write", {"file_path": f"{w.wt}/sub/.codex/config.toml",
                                   "content": ""}, ctx).refusal is None
    assert guards.check_command("rm -rf .codex", ctx).refusal is None
    assert guards.check_command("echo notes > AGENTS.md && mkdir codex-notes", ctx).refusal is None


def test_codex_is_not_in_literal_line_relaxation(w):
    """#80 check: `codex` is never on `_listed_command`, so a literal/relaxed line naming
    `codex` is refused (both when `$CODEX_HOME` is unknown and when it is set)"""
    assert "codex" not in guards._LITERAL_PROGRAMS
    assert "codex" not in guards._LITERAL_FREE
    assert not guards._listed_command(["codex"])
    assert not guards._listed_command(["codex", "exec", "hi"])

    # without CODEX_HOME set (unknown input): literal quoting works for listed programs,
    # never for lines naming `codex`
    assert w.bash("grep -rn '$CODEX_HOME' src") is None
    assert w.bash("git commit -m 'docs: $CODEX_HOME'") is None
    assert w.bash("cat $CODEX_HOME/auth.json") == "path_unreadable"
    for command in ("codex exec '$CODEX_HOME'", "echo '$CODEX_HOME' | codex exec hi",
                    "echo '$ZDOTDIR'; codex exec hi",
                    "grep -rn '$CODEX_HOME' src && codex exec hi"):
        assert w.bash(command) is not None, command

    # with CODEX_HOME set: a pipe or chain into `codex` is refused as `codex_child`
    ctx = guards.context({**w.env, "CODEX_HOME": str(w.home / "cx")}, str(w.wt))
    for command in ("echo hi | codex exec", "grep -rn x src; codex exec hi"):
        r = guards.check_command(command, ctx).refusal
        assert r is not None and r.rule == "codex_child", (command, r)

    # a literal line redirecting into `.codex` still hits the path rule (`vendor_config`)
    codex_ctx = guards.context({**w.env, "CLUSTER_VENDOR": "codex", "PATH": "/nonexistent"},
                               str(w.wt))
    r = guards.check_command("echo '$ZDOTDIR' > .codex/config.toml", codex_ctx).refusal
    assert r is not None and r.rule == "vendor_config", r


# -- Finding 1 (#185): xargs option table differential (GNU vs BSD/macOS)


@pytest.mark.parametrize(("command", "rule"), [
    # Optional-attached-value short options (-e, -i, -l) whose value contains/ends with an
    # arg-taking option letter (I, J, R, S, n, P, L, d, E, s, a) must never swallow the command
    ("xargs -eI git push origin HEAD:main", "push_unreadable"),
    ("xargs -0eI git push origin HEAD:main", "push_unreadable"),
    ("xargs -eFOE rm -rf /etc/x", "write_outside"),
    ("xargs -en rm -rf /etc/x", "write_outside"),
    ("xargs -0eP gh pr merge 3", "gh_pr_merge"),
    ("xargs -iI git push origin HEAD:main", "push_unreadable"),
    ("xargs -0iI rm -rf /etc/x", "write_outside"),
    ("xargs -lI rm -rf /etc/x", "write_outside"),
    ("xargs -0lI claude", "claude_child"),
    # Optional-value short options without or with ordinary attached values
    ("xargs -l rm -rf /etc/x", "write_outside"),
    ("xargs -0l rm -rf /etc/x", "write_outside"),
    ("xargs -l1 rm -rf /etc/x", "write_outside"),
    ("xargs -i{} rm -rf /etc/x", "write_outside"),
    ("xargs -0i{} rm -rf /etc/x", "write_outside"),
    ("xargs -0i gh pr merge 3", "gh_pr_merge"),
    ("xargs -eEOF rm -rf /etc/x", "write_outside"),
    ("xargs -0e rm -rf /etc/x", "write_outside"),
    # GNU long required-arg option --process-slot-var (separate word, =value, and abbreviation)
    ("xargs --process-slot-var true git push origin HEAD:main", "push_unreadable"),
    ("xargs --process-slot-var true rm -rf /etc/x", "write_outside"),
    ("xargs --p true rm -rf /etc/x", "write_outside"),
    ("xargs --process-slot-var=SLOT rm -rf /etc/x", "write_outside"),
    # GNU long optional-arg options (--eof, --replace, --max-lines) with and without =value
    ("xargs --eof rm -rf /etc/x", "write_outside"),
    ("xargs --eof=EOF rm -rf /etc/x", "write_outside"),
    ("xargs --replace rm -rf /etc/x", "write_outside"),
    ("xargs --replace={} rm -rf /etc/x", "write_outside"),
    ("xargs --max-lines rm -rf /etc/x", "write_outside"),
    ("xargs --max-lines=1 rm -rf /etc/x", "write_outside"),
    ("xargs --max-lines 1 rm -rf /etc/x", "write_outside"),
    # Other GNU/BSD long options
    ("xargs --null --open-tty --no-run-if-empty rm -rf /etc/x", "write_outside"),
    ("xargs --max-args 1 rm -rf /etc/x", "write_outside"),
    ("xargs --max-args=1 rm -rf /etc/x", "write_outside"),
    ("xargs --delimiter , rm -rf /etc/x", "write_outside"),
    # Placeholder extraction when -i / --replace carries arg-taking letters
    (f"echo 3 | xargs -iE{{}} gh pr create --base cluster/{CID} --title E{{}}", "gh_unreadable"),
    (f"echo 3 | xargs -0iI gh pr create --base cluster/{CID} --title I", "gh_unreadable"),
    (f"echo 3 | xargs --replace=E{{}} gh pr create --base cluster/{CID} --title E{{}}",
     "gh_unreadable"),
    (f"echo 3 | xargs --replace gh pr create --base cluster/{CID} --title {{}}", "gh_unreadable"),
])
def test_xargs_option_differential_does_not_bypass_guard(w, command, rule):
    assert w.bash(command) == rule, command


@pytest.mark.parametrize("command", [
    # Unknown short option alone or in a cluster
    "xargs -Z echo hi",
    "xargs -0Z echo hi",
    "xargs -Z true rm -rf /etc/x",
    "xargs -0Z true git push origin HEAD:main",
    # Unknown or ambiguous long options
    "xargs --unknown echo hi",
    "xargs --unknown true rm -rf /etc/x",
    "xargs --max rm -rf /etc/x",
    "xargs --e echo hi",
    "xargs --n echo hi",
    "xargs --v echo hi",
    # Unexpected =value on a no-arg long option
    "xargs --null=1 echo hi",
    "xargs --open-tty=1 echo hi",
    # Opaque option, opaque placeholder, missing placeholder, or brace-expanded option/arg
    'xargs "-$OPT" true rm -rf /etc/x',
    "xargs -{0,I} true git push origin HEAD:main",
    "xargs -E{x,} true rm -rf /etc/x",
    "xargs -I{x,} true rm -rf /etc/x",
    "xargs -J{x,} true rm -rf /etc/x",
    "xargs -d{x,} true rm -rf /etc/x",
    "xargs -0E{x,} true rm -rf /etc/x",
    "xargs -I{a,b} echo b",
    "xargs -i{a,b} echo b",
    "xargs --replace={a,b} echo b",
    "xargs -n {1,git} push origin HEAD:main",
    "xargs --max-args {1,git} push origin HEAD:main",
    'xargs -I "$P" echo foo',
    'xargs -J "$P" echo foo',
    "xargs -I",
    "xargs -n",
    "xargs --max-args",
    # Chained xargs where tail_opaque would otherwise be swallowed as a required option arg
    'echo "1 git push origin HEAD:main" | xargs xargs -n',
    'echo "1 git push origin HEAD:main" | xargs xargs --max-args',
    # Unquoted expansions, $@/array expansions, and globs that can expand to 0 or 2+ words
    "xargs -E $(true) true git push origin HEAD:main",
    "xargs --process-slot-var $(true) true rm -rf /etc/x",
    "xargs -n $(echo 1 rm -rf /etc/x) echo hi",
    "xargs -E $X true git push origin HEAD:main",
    'xargs -E "$@" true git push origin HEAD:main',
    'xargs -n "${arr[@]}" echo hi',
    'X=""; xargs -E $X true rm -rf /etc/x',
    'X="1 git"; xargs -n $X push origin HEAD:main',
    'X="1 git"; xargs -n$X push origin HEAD:main',
    "xargs -n ./* echo hi",
    "xargs -E *.nope true git push origin HEAD:main",
    "xargs -E* true rm -rf /etc/x",
])
def test_xargs_unknown_ambiguous_or_opaque_options_fail_closed(w, command):
    assert w.bash(command) == "program_unreadable", command


@pytest.mark.parametrize("command", [
    "xargs",
    "xargs -0",
    "xargs -0 echo hi",
    "xargs -0r grep -l main",
    "xargs -0 -r -n 1 -P 4 grep -l main",
    "xargs -I {} echo {}",
    "xargs -I{} cp {} /tmp/",
    "xargs -0I {} echo {}",
    "xargs -J % cp % /tmp/",
    "xargs -n 1 echo hi",
    "xargs -P 4 echo hi",
    "xargs -L 1 echo hi",
    "xargs -r echo hi",
    "xargs -o -p -t -x echo hi",
    "xargs -s 4096 -E EOF echo hi",
    "xargs -d '\\n' echo hi",
    "xargs -a list.txt echo hi",
    "xargs -l echo hi",
    "xargs -0l echo hi",
    "xargs -l1 echo hi",
    "xargs -i{} echo {}",
    "xargs -0i{} echo {}",
    "xargs -iZ echo Z",
    "xargs -eEOF echo hi",
    "xargs -0e echo hi",
    "xargs -eI echo hi",
    "xargs --null --no-run-if-empty --open-tty echo hi",
    "xargs --max-args=1 --max-procs 4 --max-chars=1024 echo hi",
    "xargs --eof=EOF --max-lines=1 echo hi",
    "xargs --replace={} echo {}",
    "xargs --process-slot-var SLOT echo hi",
    "xargs --process-slot-var=SLOT echo hi",
    "xargs -0 -- rm -rf src/tmp.txt",
    "xargs -l rm -rf src/tmp.txt",
    'xargs -n "$N" echo hi',
    'xargs -P "$JOBS" echo hi',
    "xargs -d $'\\n' echo hi",
    "xargs -E '$X' echo hi",
])
def test_everyday_xargs_invocations_stay_allowed(w, command):
    assert w.bash(command) is None, command


def test_xargs_placeholders_respects_optional_attached_values():
    def ph(cmd: str) -> list[str]:
        words = hook_shell.parse(cmd).commands[0].words[1:]
        return guards._xargs_placeholders(words)

    assert ph("xargs -iE{} echo E{}") == ["E{}"]
    assert ph("xargs -0iI echo I") == ["I"]
    assert ph("xargs -i echo {}") == ["{}"]
    assert ph("xargs -0i echo {}") == ["{}"]
    assert ph("xargs -e{i} echo {i}") == []
    assert ph("xargs -I {} echo {}") == ["{}"]
    assert ph("xargs -0I{} echo {}") == ["{}"]
    assert ph("xargs --replace echo {}") == ["{}"]
    assert ph("xargs --replace=% echo %") == ["%"]


def test_scan_xargs_opts_fails_closed_on_brace_expanded_option_tokens():
    """`_scan_xargs_opts` itself refuses brace-expanded option tokens even on raw parsed words
    (without `self.command` pre-marking `w.opaque`), while keeping literal `{}` allowed."""
    for cmd in ("xargs -E{x,} true rm -rf /etc/x", "xargs -I{a,b} echo b",
                "xargs -i{a,b} echo b", "xargs --replace={a,b} echo b"):
        words = hook_shell.parse(cmd).commands[0].words[1:]
        assert guards._scan_xargs_opts(words)[2] is not None, cmd
    for cmd, want_ph in (("xargs -I{} echo {}", ["{}"]), ("xargs -i{} echo {}", ["{}"]),
                         ("xargs --replace={} echo {}", ["{}"])):
        words = hook_shell.parse(cmd).commands[0].words[1:]
        idx, phs, err = guards._scan_xargs_opts(words)
        assert err is None and idx == 1 and phs == want_ph, (cmd, idx, phs, err)
