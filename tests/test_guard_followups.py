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
    "cat ~-/.ssh/id_ed25519", "a=(~/.ssh/id_ed25519); cat $a",
    "x=${HOME%/}; cat $x/.ssh/id_ed25519", "declare -a a=(~/.ssh/id_ed25519); cat ${a[0]}",
    "a=(~/.ssh/id_ed25519); cat ${a[@]}", "cat ${!x}", "cp ${HOME%/}/.ssh/id_ed25519 /tmp/k",
    "env cat ${HOME%/}/.ssh/id_ed25519", "cat < ${HOME%/}/.ssh/id_ed25519",
    "echo x > ${HOME%/}/.ssh/authorized_keys", "ls ${d%/}", "cd ~-",
    "dd if=${HOME%/}/.ssh/id_ed25519", "export X=${HOME%/}; cat $X/.ssh/id_ed25519",
    "declare X=${HOME:-}; cat $X/.ssh/id_ed25519", "local -a a=(~/.ssh/id_ed25519); cat $a"])
def test_an_expansion_that_can_reach_any_place_unseen_is_refused(w, command):
    assert w.bash(command) == "path_unreadable", command


@pytest.mark.parametrize("command", [
    "echo ${x:-default}", 'echo "${PATH//:/ }"', "printf '%s\\n' \"${arr[@]}\"",
    "x=${y:-1}; echo $x", 'for f in "${files[@]}"; do echo "$f"; done', "echo ${#PATH}",
    "cat ${HOME}/src/x", "cat $HOME/src/x", "test -n \"${x:-}\"", "ls ~+",
    "declare -a arr=(a b)", "export X=${Y:-1}"])
def test_a_printer_or_a_readable_expansion_stays_allowed(w, command):
    assert w.bash(command) is None, command


def test_the_working_directory_tilde_is_read_as_pwd(w):
    """`~+` is `$PWD`: read where it leads, as `$PWD` is"""
    assert w.bash(f"cat ~+/{'../' * 40}{str(w.home).lstrip('/')}/.ssh/id_ed25519") == (
        "credentials")
