"""Guard gaps found by the review of #69 and its verifier (decisions V18, V19): a brace that
makes a `~` word, a redirection's brace word, and expansions that reach `$HOME` unseen"""

import pytest
from test_guard_tightenings import World

from cluster import guards


@pytest.fixture
def w(tmp_path) -> World:
    guards._place_realpath.cache_clear()
    guards._read_physical_rule.cache_clear()
    w = World(tmp_path)
    ssh = w.home / ".ssh"
    ssh.mkdir(exist_ok=True)
    (ssh / "id_ed25519").write_text("k")
    (ssh / "authorized_keys").write_text("k")
    return w


# -- 1. `~` at the start of a word a brace makes (both shells read it after the brace step)


@pytest.mark.parametrize("command", [
    "cat {~,/}/.ssh/id_ed25519", "cat {~/.ssh,x}/id_ed25519",
    "cat {~,x}/.claude/.credentials.json", "cat {/,~}/.ssh/id_ed25519",
    "cp {~,/}/.ssh/id_ed25519 /tmp/k", "grep -h . {~,/x}/.ssh/id_ed25519",
    "cat {~/.ssh/id_ed25519,x}", "cat x {~,/}/.ssh/id_ed25519"])
def test_a_tilde_word_a_brace_makes_is_read_as_the_home(w, command):
    assert w.bash(command) == "credentials", command


# -- 2. every target of a redirection (zsh multios writes them all)


@pytest.mark.parametrize("op", [">", ">>", ">|", "&>", "2>", "<>", "&>>", "1>"])
def test_every_word_a_redirection_brace_makes_is_judged(w, op):
    assert w.bash(f"echo x {op} {{~/.ssh/authorized_keys,x}}") == "credentials", op
    assert w.bash(f"echo x {op} {{~/.claude/settings.json,x}}") is not None, op


@pytest.mark.parametrize("command", [
    "echo x > a > ~/.ssh/authorized_keys", "echo x > ~/.ssh/authorized_keys > a",
    "echo x >> a 2> ~/.claude/settings.json", "echo x > {a,b}"])
def test_several_redirection_targets_are_each_judged(w, command):
    assert w.bash(command) is not None, command


# -- 3. expansions that reach `$HOME` unseen


@pytest.mark.parametrize("command", [
    "cat ${HOME%/}/.ssh/id_ed25519", "cat ${HOME:+$HOME}/.ssh/id_ed25519",
    'cat "${HOME:-x}/.claude/.credentials.json"',
    "cat ~-/.ssh/id_ed25519", "a=(~); cat $a/.ssh/id_ed25519",
    "x=${HOME%/}; cat $x/.ssh/id_ed25519", "declare -a a=(~); cat ${a[0]}/.ssh/id_ed25519",
    "a=(~); cat ${a[@]}/.ssh/id_ed25519", "cat ${!x}", "cp ${HOME%/}/.ssh/id_ed25519 /tmp/k",
    "env cat ${HOME%/}/.ssh/id_ed25519", "cat < ${HOME%/}/.ssh/id_ed25519",
    "echo x > ${HOME%/}/.ssh/authorized_keys", "ls ${d%/}", "cd ~-",
    "dd if=${HOME%/}/.ssh/id_ed25519", "export X=${HOME%/}; cat $X/.ssh/id_ed25519",
    "declare X=${HOME:-}; cat $X/.ssh/id_ed25519", "local -a a=(~); cat $a/.ssh/id_ed25519"])
def test_an_expansion_that_can_reach_any_place_unseen_is_refused(w, command):
    assert w.bash(command) == "path_unreadable", command


@pytest.mark.parametrize("command", [
    "echo ${x:-default}", 'echo "${PATH//:/ }"', "printf '%s\\n' \"${arr[@]}\"",
    "x=${y:-1}; echo $x", 'for f in "${files[@]}"; do echo "$f"; done', "echo ${#PATH}",
    "cat ${HOME}/src/x", "cat $HOME/src/x", "test -n \"${x:-}\"",
    "declare -a arr=(a b)", "export X=${Y:-1}"])
def test_a_printer_or_a_readable_expansion_stays_allowed(w, command):
    assert w.bash(command) is None, command


@pytest.mark.parametrize("command", [
    f"cat ~+/{'../' * 40}home/.ssh/id_ed25519", "cd ~/.ssh && cat ~+/id_ed25519",
    "ls ~+", "cd ~+ && ls", "cat ~-/x"])
def test_the_directory_tildes_are_always_unseen(w, command):
    """`~+` and `~-` follow every `cd`, `pushd` and `popd` on the line: never resolved"""
    assert w.bash(command) in ("path_unreadable", "credentials"), command


# -- a directory change the guard cannot read: what the rest of the line reads is as unseen
# as `cat $x` (allowed as a read, refused as a write on a line naming a guarded place), and a
# readable one is followed


@pytest.mark.parametrize("command", [
    "cd $x && cat .ssh/id_ed25519", "cd $x; cat $PWD/.ssh/id_ed25519",
    "pushd $x && cat .ssh/id_ed25519", "cd - && cat .ssh/id_ed25519"])
def test_reads_after_an_unreadable_directory_change_are_as_unseen_as_cat_x(w, command):
    assert w.bash(command) == w.bash("cat $x")


@pytest.mark.parametrize("command", [
    "cd $x && echo k > .ssh/authorized_keys", "cd $x && cp k .ssh/authorized_keys"])
def test_writes_after_an_unreadable_directory_change_are_refused(w, command):
    assert w.bash(command) == "path_unreadable", command


@pytest.mark.parametrize("command", [
    "cd ~/.ssh && cat $PWD/id_ed25519", "cd ~ && pushd .ssh && popd && cat .ssh/id_ed25519",
    "cd ~/.ssh && cd - && cat $OLDPWD/id_ed25519"])
def test_a_readable_directory_change_is_followed(w, command):
    assert w.bash(command) == "credentials", command


# -- a value laundered through a variable: a name the line sets to a value the guard cannot
# see is unseen everywhere on the line


@pytest.mark.parametrize("command", [
    "printf -v x '%s' ${HOME%/}/.ssh/id_ed25519; cat $x",
    "printf -rv x '%s' ${HOME%/}/.ssh/id_ed25519; cat $x",
    "print -v x ${HOME%/}/.ssh/id_ed25519; cat $x",
    "read x <<< ${HOME%/}/.ssh/id_ed25519; cat $x",
    "read x < <(echo ${HOME%/}/.ssh/id_ed25519); cat $x",
    "x=$(echo ~-/.ssh/id_ed25519); cat $x", "x=$(echo ~); cat $x/.ssh/id_ed25519",
    "mapfile -t a < <(echo ${HOME%/}/.ssh/id_ed25519); cat $a", "getopts x: o; cat $o",
    ": ${x:=${HOME%/}/.ssh/id_ed25519}; cat $x", ": ${x=${HOME%/}/.ssh/id_ed25519}; cat $x",
    "echo ${x:=${HOME%/}} >/dev/null; cat $x/.ssh/id_ed25519",
    "[[ -n y ]] && x=$(echo ~); cat $x/.ssh/id_ed25519",
    "for x in $(echo ~); do cat $x/.ssh/id_ed25519; done",
    "typeset -g x=${HOME%/}; cat $x/.ssh/id_ed25519",
    "for i in 1 2; do cat $x/.ssh/id_ed25519; x=$(echo ~); done",
    "eval x=~; cat $x/.ssh/id_ed25519", "while read -r f; do cat \"$f\"; done < list",
    "printf $o x ${HOME%/}"])
def test_a_value_laundered_through_a_variable_is_unseen(w, command):
    assert w.bash(command) == "path_unreadable", command


@pytest.mark.parametrize("command", [
    'echo "${HOME%/}"', "printf '%s\\n' \"$x\"", '[ -n "${x:-}" ]', ': "${FOO:?missing}"',
    'for f in src/*.py; do cat "$f"; done', 'for f in a b; do cat "$f"; done',
    "x=1; x=2; cat $x", "f=README.md; cat $f"])
def test_a_readable_assignment_or_a_printer_stays_allowed(w, command):
    assert w.bash(command) is None, command


def test_a_glob_with_an_empty_range_is_judged_not_a_crash(w):
    """`[6-1]` once raised out of the guard (a refusal for any line holding one)"""
    assert w.bash("ls src/[6-1]x") is None
    assert w.bash(f"cat {w.home}/.ssh/[z-a]*") is not None


@pytest.mark.parametrize("command", [
    'files=(a.py b.py); pytest "${files[@]}"', 'args=(--flag x); cmd "${args[@]}"',
    'for f in "${files[@]}"; do cat "$f"; done', 'a=(src/*.py); wc -l "${a[@]}"'])
def test_an_array_value_is_unseen_at_its_use(w, command):
    """The cost of following no array: its value, used as an argument, is unseen"""
    assert w.bash(command) == "path_unreadable", command
