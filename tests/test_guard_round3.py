"""Second verification's guard items (G2 zsh, G3 literal git verbs, G4 case, G5 real paths,
G7 link-following readers, G12 false refusals and the security reviews of G5 and G12), for
every vendor. In process, on the tester's world (test_codex_verify.World). Portable: no
`/proc`, no `/home`"""

import os
import stat

import pytest
from test_codex import CID
from test_codex_verify import OTHER, World

from cluster import guards


@pytest.fixture
def w(tmp_path) -> World:
    return World(tmp_path)


# -- G2: zsh constructs are refused, everyday POSIX forms are not

ZSH = [
    "echo ${(e):-'$(git push origin HEAD:main)'}", "x='$(ls)'; echo ${(e)x}", "echo ${~x}",
    "echo ${=x}", "echo $~x", "echo ${${x}}", "echo $[1+2]", "=codex exec hi",
    "=git push origin HEAD:main", "ls *(e:'rm -rf x':)", "ls *(+f)", "ls **/*(.)", "ls *(N)",
    "cat =(ls)", "echo x >! .git/config", "repeat 3 git status", "zmodload zsh/files",
    "autoload -U x", "setopt globsubst", "emulate sh", "print -z 'ls'",
    "set -o globsubst", "aliases[ll]='git push'", "options[globsubst]=on",
    "foreach x (a b) echo $x; end", "cat <<EOF\n${(e)x}\nEOF\n",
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


# -- G3: git's and gh's verb must be a plain word


@pytest.mark.parametrize("command", [
    f"x=(push); git $x origin HEAD:work/{CID}/{OTHER}", "x=push; git $x origin HEAD:x",
    "git ${V} origin", "git p* origin", "git {push,x} origin", "git -c $K=v status",
    "git $(echo push) origin", "gh $G merge 1", "gh ${X} pr merge 1"])
def test_a_verb_that_is_not_a_plain_word_is_refused(w, command):
    assert w.bash(command) is not None, command


# -- G4: case and Unicode forms of guarded names


@pytest.mark.parametrize("command", [
    "echo x > .Claude/settings.json", "echo x > .GIT/config", "echo x > .CODEX/config.toml",
    "echo x > agents.OVERRIDE.md", "cat ~/.CODEX/auth.json", "GIT push origin HEAD:main",
    "Gh pr merge 1", "CLAUDE -p hi", "Codex exec hi",
    "echo x > .claude/settings.json"])
def test_another_case_of_a_guarded_name_is_refused(w, command):
    assert w.bash(command) is not None, command


def test_an_nfd_spelling_of_a_guarded_home_is_refused(w):
    (w.home / "café").mkdir()
    nfd = "caf" + "é"
    # the user's home named in NFD: still the home (folded compare)
    assert guards.path_rule(f"{w.home}/.codex/x", w.ctx(), False) == "vendor_home"
    assert guards._under(f"{w.home}/{nfd}/x", f"{w.home}/café")


# -- G5: every "inside the own tree" question on real paths


def _link_other(w: World, name="lnk"):
    (w.wt / name).symlink_to(w.other)
    (w.wt / "d").mkdir(exist_ok=True)
    return name


@pytest.mark.parametrize("command", [
    "cd lnk && git reset --hard", "cd lnk && touch x", "git -C lnk reset --hard",
    "cd -P dd/.. && touch x", "echo hi > dd/../x.py", "rm dd/../x.py", "touch lnk/x"])
def test_a_link_to_another_worktree_is_another_worktree(w, command):
    _link_other(w)
    (w.wt / "dd").symlink_to(w.other / "sub", target_is_directory=True)
    (w.other / "sub").mkdir()
    assert w.bash(command) is not None, command


@pytest.mark.parametrize("cwd", ["lnk", "d/../lnk"])
def test_a_cwd_through_a_link_is_its_target(w, cwd):
    _link_other(w)
    assert w.bash("git commit -am x", cwd=f"{w.wt}/{cwd}") is not None
    assert guards.command_cwd_refusal(w.ctx(f"{w.wt}/{cwd}")) is not None


def test_a_place_made_a_link_to_a_guarded_home_or_another_tree_gives_no_allowance(w):
    """Security review (G5): the real path is never laundered into an allowed name"""
    ctx = w.ctx()
    assert all(not guards._under(r, str(w.home / ".codex")) for r, _ in ctx.real_roots)
    # the session's own tree replaced by a link to another task's tree: writes there refused
    os.rename(w.wt, w.root / "saved")
    w.wt.symlink_to(w.other)
    assert w.bash("touch x") is not None
    os.unlink(w.wt)
    # ... or to the Codex home
    w.wt.symlink_to(w.home / ".codex")
    assert w.bash("touch x") is not None
    assert w.bash("cat auth.json") is not None


def test_a_link_under_a_mapped_root_into_a_guarded_place_is_refused(w, tmp_path):
    (w.wt / "t").symlink_to(w.home / ".codex")
    assert w.bash("cat t/config.toml") is not None
    assert w.bash("echo x > t/config.toml") is not None


def test_a_tmpdir_that_is_no_private_directory_is_no_write_area(w, tmp_path):
    fake = tmp_path / "faketmp"
    fake.symlink_to(w.other)
    env = {**w.env, "TMPDIR": str(fake)}
    ctx = guards.context(env, str(w.wt))
    assert str(fake) not in ctx.write_area
    real = tmp_path / "realtmp"
    real.mkdir()
    os.chmod(real, stat.S_IRWXU)
    ctx = guards.context({**w.env, "TMPDIR": str(real)}, str(w.wt))
    assert str(real) in ctx.write_area
    assert guards.check_command(f"echo x > {real}/a.txt", ctx).refusal is None


def test_tmp_writes_stay_allowed(w):
    assert w.bash("echo hi > /tmp/x.txt") is None
    assert w.bash("ls /private/tmp") is None


@pytest.mark.parametrize("role", ["lead", "worker"])
def test_a_cluster_home_under_tmp_is_no_write_area(role):
    """`/tmp` is a write area, but not over a cluster home made inside it (Linux, where `/tmp`
    is no link): a lead's clone, another task's tree and the hosts' directories stay
    refused, for writes and as a shell call's directory; the session's own tree and the rest
    of `/tmp` stay allowed"""
    ch = "/tmp/agentic-cluster-carve-out/ch"
    base = f"{ch}/clusters/{CID}"
    branch = f"work/{CID}/t-0000000b" if role == "worker" else f"cluster/{CID}"
    env = {"CLUSTER_ROLE": role, "CLUSTER_SESSION": "s-00000001", "CLUSTER_HOME": ch,
           "CLUSTER_BRANCH": branch, "HOME": "/nonexistent/u"}
    ctx = guards.context(env)
    own = ctx.own[0]
    for p in (f"{base}/wt/t-0000000c", f"{ch}.hosts/clusters"):
        assert guards.command_cwd_refusal(guards.context(env, p)) is not None, p
        assert guards.check_command(f"echo x > {p}/f", ctx).refusal is not None, p
    assert guards.check_command(f"echo x > {base}/clone/f", ctx).refusal is not None
    assert guards.command_cwd_refusal(guards.context(env, own)) is None
    # the rest of `/tmp` (by name: on macOS `/tmp` is a link, whose real path then holds the
    # cluster home's own, so the renaming that names it `/tmp` is not made, G5)
    assert guards._in_write_area("/tmp/agentic-cluster-carve-out/f", ctx)
    assert not guards._in_write_area(f"{ch}/f", ctx)


# -- G7: link-following recursive readers


@pytest.mark.parametrize("command", [
    "grep -rR token .", "grep -R token .", "rg -L token", "rg --follow token",
    "find -L . -name x", "find . -follow -name x", "ls -RL", "du -L .", "tar -chf /tmp/a .",
    "cp -RL . /tmp/c", "rsync -aL . /tmp/r"])
def test_a_link_following_reader_reaches_no_home_through_the_tree(w, command):
    (w.wt / "uc").symlink_to(w.home / ".codex")
    assert w.bash(command) is not None, command


def test_a_link_following_reader_of_a_clean_tree_is_allowed(w):
    (w.wt / "src" / "a.py").write_text("x")
    (w.wt / "ln").symlink_to(w.wt / "src")
    assert w.bash("grep -R x .") is None
    assert w.bash("rg -L x") is None


def test_a_recursive_lister_above_a_guarded_home_reads_it(w):
    assert w.bash("ls -R ~") is not None
    assert w.bash("ls -R src") is None


# -- G12: mentions are not runs; and the security review's bypasses stay refused


@pytest.mark.parametrize("command", [
    "npm install @openai/codex-sdk", "pip install claude-sdk", "make codex",
    "npm install -g @openai/codex", "make test",
    "uv pip install codex-utils", "echo codex"])
def test_a_mention_of_a_cli_is_allowed(w, command):
    assert w.bash(command) is None, command


@pytest.mark.parametrize("command", [
    "cmake -E env codex exec hi", "bazel run //x -- codex exec hi", "env codex exec hi",
    "xargs codex exec", "nice codex exec hi", "timeout 5 codex exec hi", "sudo codex",
    "npx @openai/codex exec hi", "npx codex exec hi", "pnpm dlx codex exec hi",
    "bunx codex", "uvx codex", "pipx run codex", "npm exec codex", "npm x codex",
    "yarn dlx codex", "uv run codex exec hi", "npm --prefix install exec codex",
    "uv --directory add run codex exec hi", "npm --foo install exec codex",
    "make --eval='x: ; codex' x", "uv tool run codex", "python3 -c \"import os; "
    "os.system('codex exec hi')\"", "npm install x && claude -p hi",
    "node /usr/lib/node_modules/@openai/codex/bin/codex.js exec hi", "$(which codex) exec",
    "/opt/homebrew/bin/cod?x exec hi"])
def test_a_cli_run_through_another_program_is_refused(w, command):
    assert w.bash(command) is not None, command


# -- security review of D72 (D73): interpreter code naming a CLI anywhere, an opaque program
# word with an opaque verb


@pytest.mark.parametrize("cli", ["claude", "codex", "agy"])
@pytest.mark.parametrize("form", [
    "python3 -c \"import subprocess; subprocess.run('env {cli} exec hi'.split())\"",
    "python3 -c \"import os; os.system('nice {cli} -p hi')\"",
    "node -e \"require('child_process').execSync('timeout 9 {cli} -p hi')\""])
def test_interpreter_code_running_a_cli_from_any_position_is_refused(w, cli, form):
    assert w.bash(form.format(cli=cli)) is not None


def test_prose_naming_a_cli_in_interpreter_code_is_refused_the_safe_side(w):
    assert w.bash("python3 -c \"print('the agy tool')\"") == "vendor_child"


@pytest.mark.parametrize("command", [
    "$(echo git) $x origin HEAD:main", "`which gh` $v merge 1"])
def test_an_opaque_program_with_an_opaque_verb_is_refused(w, command):
    assert w.bash(command) is not None, command


@pytest.mark.parametrize("command", [
    "[[ $(git push origin HEAD:main) ]]", "[[ -n `gh pr merge 1` ]]",
    "[[ x == y ]] && $(echo git) $x origin HEAD:main"])
def test_a_conditional_still_checks_what_it_runs(w, command):
    assert w.bash(command) is not None, command


@pytest.mark.parametrize("command", [
    'python3 -c "from cluster.vendors import codex; print(1)"',
    'python3 -c "import codex as c, json"',
    "python3 -c \"print('the agy tool')\"",
    "python3 -c \"import os; os.system('npx @openai/claude -p hi')\""])
def test_a_cli_name_anywhere_in_code_is_refused_with_no_exemption(w, command):
    # D80: no import exemption, no text removed before the scan, no `@openai/` lookbehind
    refusal = w.bash(command)
    assert refusal in ("claude_child", "vendor_child"), command
    assert "put such code in a file" in guards.RULES[refusal]


@pytest.mark.parametrize("cli", ["claude", "codex", "agy"])
@pytest.mark.parametrize("form", [
    "python3 -c \"import os; os.system('/usr/local/bin/{cli} -p hi')\"",
    "python3 -c \"import os; os.system('./{cli} exec hi')\"",
    "python3 -c \"import subprocess; subprocess.run('import {cli} -p'.split()[1:])\"",
    "python3 -c \"import os; os.system('x; import {cli}; {cli} -p hi')\""])
def test_a_cli_by_its_path_or_after_an_import_word_in_code_is_refused(w, cli, form):
    assert w.bash(form.format(cli=cli)) is not None


def test_a_package_named_like_a_cli_in_code_stays_allowed(w):
    assert w.bash("npm install @openai/codex-sdk") is None
    assert w.bash("python3 -c \"print('@openai/codex-sdk')\"") is None


@pytest.mark.parametrize("command", [
    "\"[[\" git push origin HEAD:main ]]", "'[[' x ]] ; git push origin HEAD:main",
    "\\[\\[ git push origin HEAD:main ]]", "[[ a ]] git push origin HEAD:main",
    "[[ a ]] x", "\"if\" git push origin HEAD:main", "'{' git push origin HEAD:main; }",
    "[[ -n $(git push origin HEAD:main) ]]"])
def test_a_quoted_keyword_is_a_program_and_a_conditional_is_one_whole(w, command):
    assert w.bash(command) is not None, command


@pytest.mark.parametrize("command", [
    "[[ -f README.md ]] && echo y", "if [[ $a == b ]]; then ls; fi", "{ ls; }",
    "[[ $a =~ ^b ]] && echo y", "! [[ -d x ]] || echo n"])
def test_everyday_conditionals_stay_allowed(w, command):
    assert w.bash(command) is None, command
