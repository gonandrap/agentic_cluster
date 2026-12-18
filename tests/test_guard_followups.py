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


@pytest.mark.parametrize(("command", "rule"), [
    ("echo x > a > ~/.ssh/authorized_keys", "credentials"),
    ("echo x > ~/.ssh/authorized_keys > a", "credentials"),
    ("echo x >> a 2> ~/.claude/settings.json", "claude_settings"),
    ("echo x > {a,b}", "path_unreadable")])
def test_several_redirection_targets_are_each_judged(w, command, rule):
    assert w.bash(command) == rule, command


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


_H = "${HOME%/}/.ssh/id_ed25519"


@pytest.mark.parametrize("command", [
    f'echo "$(< {_H})"', f"x=$(< {_H})", f"{{ cat; }} < {_H}", f"( cat ) < {_H}",
    f"if true; then cat; fi < {_H}", "while read l; do echo $l; done < ~+/../../.ssh/id_ed25519",
    f"for x in a; do cat; done < {_H}", f"until false; do cat; done < {_H}",
    f"select x in a; do cat; done < {_H}", f"case x in x) cat;; esac < {_H}",
    f"f() {{ cat; }} < {_H}; f", f"coproc {{ cat; }} < {_H}", f"exec < {_H}", f"< {_H}",
    f"x=1 < {_H}", f"[[ -n x ]] < {_H}", f"{{ echo; }} > {_H}", f"( echo ) >> {_H}",
    f"if true; then echo; fi > {_H}"])
def test_an_unseen_redirection_target_is_refused_on_every_command_form(w, command):
    """The redirection half runs before the return for a command with no program word"""
    assert w.bash(command) == "path_unreadable", command


@pytest.mark.parametrize("command", [
    "{ cat; } < ~/.ssh/id_ed25519", "( cat ) < ~/.ssh/id_ed25519",
    "x=$(< ~/.ssh/id_ed25519)", 'echo "$(< ~/.ssh/id_ed25519)"',
    "for i in 1; do cat; done < ~/.ssh/id_ed25519", "case x in x) cat;; esac < ~/.ssh/id_ed25519",
    "f() { cat; } < ~/.ssh/id_ed25519; f", "exec < ~/.ssh/id_ed25519",
    "if true; then cat; fi < ~/.ssh/id_ed25519", "< ~/.ssh/id_ed25519"])
def test_a_literal_credential_redirection_is_refused_on_every_command_form(w, command):
    assert w.bash(command) == "credentials", command


# -- F2: the lexer never holds a wrong value: an append, an element, a typeset option, a name
# set more than once to a value that can steer a path, and a loop over such words are unseen
# at a part of a word


@pytest.mark.parametrize("command", [
    "x=~; x+=/.ssh; cat $x/id_ed25519", "x=~/.gemi; x+=ni; cat $x/oauth_creds.json",
    "x=/; x+=$HOME; cat $x/.ssh/id_ed25519", "x=~; x=~; cat $x/.ssh/id_ed25519",
    "x=~; (x=/tmp); cat $x/.ssh/id_ed25519", "x=~; echo | x=/tmp; cat $x/.ssh/id_ed25519",
    "x=~; f() { x=/tmp; }; cat $x/.ssh/id_ed25519",
    "x=/tmp; if false; then x=~; fi; cat $x/.ssh/id_ed25519",
    "x=~; unset x; cat $x/.ssh/id_ed25519", "x=~; export x; cat $x/.ssh/id_ed25519",
    "declare -u x=~; cat $x/.ssh/id_ed25519", "declare -i x=1; x+=1; cat $x",
    "a[1]=~; cat $a/.ssh/id_ed25519", "for f in ~; do cat $f/.ssh/id_ed25519; done",
    "for f in .ssh; do cat ~/$f/id_ed25519; done"])
def test_a_name_the_lexer_cannot_hold_exactly_is_unseen(w, command):
    assert w.bash(command) == "path_unreadable", command


@pytest.mark.parametrize("command, rule", [
    ("x=~; y=$(cat $x/.ssh/id_ed25519)", "credentials"),
    ('x=~; echo "$(cat $x/.ssh/id_ed25519)"', "credentials"),
    ("x=$(echo ~); y=$(cat $x/.ssh/id_ed25519)", "path_unreadable")])
def test_a_substitution_starts_from_the_line_s_names(w, command, rule):
    assert w.bash(command) == rule, command


@pytest.mark.parametrize("command", [
    "for f in a b; do cat $f; done", "for f in a.py b.py; do wc -l tests/$f; done",
    "n=1; n=2; seq $n", 'for f in src/*.py; do cat "$f"; done', "x=1; x=2; cat $x",
    "env -i HOME=$HOME PATH=/usr/bin ls $HOME/x"])
def test_a_name_whose_values_cannot_steer_a_path_stays_allowed(w, command):
    """Plain values (no `/`, `~`, expansion, glob or leading `.`), and a whole-word use of
    one of several judged values, stay unknown as before; a prefix assignment leaves the
    shell's name as it was"""
    assert w.bash(command) is None, command


# -- F3: names set without `NAME=`, and commands after which any name holds anything


@pytest.mark.parametrize("command", [
    "set -- ~; cat $1/.ssh/id_ed25519", "cat $1/.ssh/id_ed25519", "cat $@/.ssh/id_ed25519",
    "f() { cat $1/.ssh/id_ed25519; }; f ~", "bash -c 'cat $1/.ssh/id_ed25519' _ ~",
    "[[ $HOME =~ (.*) ]]; cat $BASH_REMATCH/.ssh/id_ed25519",
    "[[ $HOME =~ (.*) ]]; cat $MATCH/.ssh/id_ed25519", "read; cat $REPLY/.ssh/id_ed25519",
    "getopts a: o; cat $OPTARG/.ssh/id_ed25519",
    "declare -n x=HOME; cat $x/.ssh/id_ed25519", "local -n x=HOME; cat $x/.ssh/id_ed25519",
    "source ./env.sh; cat $x/.ssh/id_ed25519", ". ./env.sh; cat $x/.ssh/id_ed25519",
    "eval 'x=~'; cat $x/.ssh/id_ed25519", "IFS=/; x='a/b'; cat $x",
    "shopt -s nullglob; cat $x/a", "let x=1; cat $x", "(( x = 1 )); cat $x",
    "wait -p x; cat $x", "coproc x { cat; }; cat $x", "select x in ~; do cat $x/.ssh/k; done",
    "mapfile a < f; cat $a/.ssh/id_ed25519", "printf -v x ~; cat $x/.ssh/id_ed25519",
    "$PY x.py --out=$OUT"])
def test_a_name_set_without_name_equals_is_unseen(w, command):
    """One table: `assigns` follows `NAME=value` and `for`; every other bare mention of a name
    is a setter (`unseen_names`); `_IMPLICIT` names and positional parameters are never
    known; `_RESETS`, a nameref, an `IFS` change and an unreadable program word make every
    name unseen"""
    assert w.bash(command) == "path_unreadable", command


# -- the lows: a printer's output that goes on, a file test, a mention inside a string


@pytest.mark.parametrize("command", [
    "echo ${HOME%/}/.gemini/oauth_creds.json | xargs cat",
    "echo ${HOME%/}/.ssh/id_ed25519 > list; xargs cat < list",
    "cat $(echo ${HOME%/})/.ssh/id_ed25519", "test -e ${HOME%/}/.ssh/id_ed25519",
    "[ -f ${HOME%/}/.ssh/id_ed25519 ]", "[[ -r ${HOME%/}/.ssh/id_ed25519 ]]"])
def test_a_printer_s_output_that_goes_on_and_a_file_test_are_judged(w, command):
    assert w.bash(command) == "path_unreadable", command


@pytest.mark.parametrize("command", [
    "exec 3> list; echo ${HOME%/}/.ssh/id_ed25519 >&3; xargs cat < list",
    "exec > list; echo ${HOME%/}/.ssh/id_ed25519", "{ echo ${HOME%/}/.ssh/id_ed25519; } > list",
    "( echo ${HOME%/}/.ssh/id_ed25519 ) | xargs cat",
    "for i in 1; do echo ${HOME%/}/.ssh/id_ed25519; done > f",
    "test ${HOME%/}/.ssh/id_ed25519 -nt x", "[[ -e a && -r ${HOME%/}/.ssh/id_ed25519 ]]",
    'test -d "${OUT:-build}"', "[ -z ${CI:-} ]", '[ -n "${x:-}" -a -e y ]',
    "f() { echo ${HOME%/}/.ssh/id_ed25519; }; cat $(f)",
    "function f { echo ${HOME%/}/.ssh/id_ed25519; }; cat $(f)",
    "xargs cat <<< ${HOME%/}/.ssh/id_ed25519"])
def test_a_printer_is_exempt_only_on_a_line_whose_output_goes_nowhere(w, command):
    """Any pipe, output redirection, fd duplication or `exec` on the line, at any depth, ends
    the exemption; a test with an unseen word in any operand is refused (no operator table)"""
    assert w.bash(command) == "path_unreadable", command


@pytest.mark.parametrize("command", [
    "x=1; trap 'x=~' EXIT; cat $x/.ssh/id_ed25519",
    "x=/tmp; trap 'x=~' DEBUG; cat $x/.ssh/id_ed25519", "trap 'echo hi' EXIT; cat $y/a"])
def test_a_string_run_in_this_shell_still_sets_names(w, command):
    """Only a quoted word a printer prints is skipped as a setter; `trap` makes every name
    unseen"""
    assert w.bash(command) == "path_unreadable", command


@pytest.mark.parametrize("command", [
    'n=5; echo "n jobs"; seq $n', "echo ${x:-a} > /dev/null", "echo ${x:-a} >&2",
    "echo ${x:-a} 2>&1", "[[ -n $x ]]"])
def test_a_mention_in_a_string_or_a_printer_to_a_sink_stays_allowed(w, command):
    assert w.bash(command) is None, command


@pytest.mark.parametrize("command", [
    "echo ${x:-default}", 'echo "${PATH//:/ }"', "printf '%s\\n' \"${arr[@]}\"",
    "x=${y:-1}; echo $x", 'for f in "${files[@]}"; do echo "$f"; done', "echo ${#PATH}",
    "cat ${HOME}/src/x", "cat $HOME/src/x",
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
    # `cd $x; cat $PWD/...` is refused: `$PWD` was unseen after a `cd` since the fourth review
    # (8469f24) and is always unseen since 75b7c75
    "cd $x && cat .ssh/id_ed25519", "pushd $x && cat .ssh/id_ed25519",
    "cd - && cat .ssh/id_ed25519"])
def test_reads_after_an_unreadable_directory_change_are_as_unseen_as_cat_x(w, command):
    assert w.bash(command) == w.bash("cat $x")


@pytest.mark.parametrize("command", [
    "cd $x && echo k > .ssh/authorized_keys", "cd $x && cp k .ssh/authorized_keys"])
def test_writes_after_an_unreadable_directory_change_are_refused(w, command):
    assert w.bash(command) == "path_unreadable", command


@pytest.mark.parametrize("command", [
    # `$PWD` and `$OLDPWD` are always unseen (their rows are in the unseen list below)
    "cd ~ && pushd .ssh && popd && cat .ssh/id_ed25519"])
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
    'echo "${HOME%/}"', "printf '%s\\n' \"$x\"", ': "${FOO:?missing}"',
    'for f in src/*.py; do cat "$f"; done', 'for f in a b; do cat "$f"; done',
    "x=1; x=2; cat $x", "f=README.md; cat $f"])
def test_a_readable_assignment_or_a_printer_stays_allowed(w, command):
    assert w.bash(command) is None, command


@pytest.mark.parametrize("command", [
    'files=(a.py b.py); pytest "${files[@]}"', 'args=(--flag x); cmd "${args[@]}"',
    'for f in "${files[@]}"; do cat "$f"; done', 'a=(src/*.py); wc -l "${a[@]}"'])
def test_an_array_value_is_unseen_at_its_use(w, command):
    """The cost of following no array: its value, used as an argument, is unseen"""
    assert w.bash(command) == "path_unreadable", command


# -- a disk lookup that fails refuses the word (`path_unreadable`), never crashes the guard


def test_a_path_after_an_unreadable_cd_and_dotdot_is_refused_not_a_crash(w):
    """The transcript line: `..` after an unreadable `cd` once handed a NUL to realpath. Since
    main's #92 (a write judged by its physical parent) its `ln` is refused before that word;
    the helper's own `ValueError` is covered by the per-helper tests below"""
    command = ("cd $TMPDIR/rv && rm -rf sh && mkdir -p sh/a sh/v/sub && ln -s ../v/sub sh/a/d"
               " && bash -c 'cd sh/a && cd -P d/.. && pwd'; bash -c 'cd sh/a && cd d/.. && pwd';"
               " python3 -c \"import os;print(os.path.realpath('sh/a/d/..'))\"")
    refusal = guards.check_command(command, w.ctx()).refusal
    assert refusal is not None and refusal.rule == "path_unreadable"


def _boom(*_a, **_k):
    raise RuntimeError("boom")


def _boom_on(name, real):
    def f(p, *a, **k):
        if name in str(p):
            raise RuntimeError("boom")
        return real(p, *a, **k)
    return f


def test_each_disk_helper_fails_closed(w, monkeypatch):
    """Any exception in a helper that touches the disk (or the process table) is `Unreadable`,
    named with the helper and the exception type"""
    ctx = w.ctx()
    nul = str(w.wt / "a\x00b")
    for call in (lambda: guards._place_realpath(nul), lambda: guards._realpath(nul),
                 lambda: guards._physical(nul, ctx),
                 lambda: guards._physical_rule(nul, ctx, True),
                 lambda: guards._read_physical_rule(nul, ctx)):
        with pytest.raises(guards.Unreadable, match="raised ValueError"):
            call()
    with monkeypatch.context() as m:
        m.setattr(guards.os, "scandir", _boom)
        with pytest.raises(guards.Unreadable, match="_glob_walk raised RuntimeError"):
            list(guards._glob_walk(str(w.wt) + "/*"))
        with pytest.raises(guards.Unreadable, match="_followed_rule raised RuntimeError"):
            guards._followed_rule(str(w.wt), ctx)
    (w.wt / "f.txt").write_text("x")
    with monkeypatch.context() as m:
        m.setattr(guards.os.path, "islink", _boom)
        with pytest.raises(guards.Unreadable, match="_glob_rule raised RuntimeError"):
            guards._glob_rule(str(w.wt) + "/f*", ctx, str(w.wt))
    with monkeypatch.context() as m:
        m.setattr(guards.os.path, "isdir", _boom)
        with pytest.raises(guards.Unreadable, match="_own_git_dirs raised RuntimeError"):
            guards._own_git_dirs(ctx)
    with monkeypatch.context() as m:
        m.setattr(guards.subprocess, "run", _boom)
        with pytest.raises(guards.Unreadable, match="_process_table raised RuntimeError"):
            guards._process_table()
    with monkeypatch.context() as m:
        m.setattr(guards.os, "getpid", _boom)
        with pytest.raises(guards.Unreadable, match="session_root raised RuntimeError"):
            guards.session_root({})
        m.setattr(guards, "_process_table", lambda: {5: (1, "x")})
        with pytest.raises(guards.Unreadable, match="session_root raised RuntimeError"):
            guards._session_started(5)


@pytest.mark.parametrize("patch, command", [
    ("scandir", "cat /tmp/*.nothere"), ("realpath", "cat boom.txt"),
    ("islink", "cat {wt}/f*")])
def test_a_failing_disk_lookup_refuses_the_call(w, monkeypatch, patch, command):
    """Through the guard's entry: a refusal naming the helper, never an exception"""
    (w.wt / "f.txt").write_text("x")
    ctx = w.ctx()
    if patch == "scandir":
        monkeypatch.setattr(guards.os, "scandir", _boom)
    elif patch == "realpath":
        monkeypatch.setattr(guards.os.path, "realpath", _boom_on("boom", guards.os.path.realpath))
    else:
        monkeypatch.setattr(guards.os.path, "islink", _boom)
    refusal = guards.check_command(command.format(wt=w.wt), ctx).refusal
    assert refusal is not None and refusal.rule == "path_unreadable", command
    assert "raised RuntimeError" in refusal.detail


# -- with main's guard inputs (#79): a line relaxed for a quoted guard-input name keeps every
# path rule on its other words, and agy's login is refused in every expansion form


@pytest.mark.parametrize("command", [
    "grep '$ZDOTDIR' ${HOME%/}/.ssh/id_ed25519",
    "echo '$GH_CONFIG_DIR' && cat ${HOME:+$HOME}/.ssh/id_ed25519",
    "git log --grep '$ZDOTDIR' && cat ~+/x",
    "echo '$ZDOTDIR' | grep x; cat ~-/.ssh/id_ed25519",
    "grep '$GH_CONFIG_DIR' src; for f in $(ls ~); do cat ~/$f/x; done",
    "echo '$ZDOTDIR'; read p; cat $p"])
def test_a_line_relaxed_for_a_quoted_guard_input_keeps_the_path_rules(w, command):
    assert w.bash(command) == "path_unreadable", command


@pytest.mark.parametrize("command", [
    "cat ${HOME%/}/.gemini/oauth_creds.json", "cat ${HOME:+$HOME}/.gemini/oauth_creds.json",
    'cat "${HOME:-x}/.gemini/oauth_creds.json"', "cat ~+/x/.gemini/oauth_creds.json",
    "cat ~-/.gemini/oauth_creds.json"])
def test_agy_login_in_an_expansion_form_is_refused(w, command):
    assert w.bash(command) == "path_unreadable", command
    assert w.bash("cat ~/.gemini/oauth_creds.json") == "credentials"


@pytest.mark.parametrize("vendor", [None, "agy", "codex"])
@pytest.mark.parametrize("command", [
    "cat ${HOME%/}/.codex/auth.json", "cat ${HOME:+$HOME}/.codex/auth.json",
    'cat "${HOME:-x}/.codex/auth.json"', "cat ~+/x/.codex/auth.json",
    "cat ~-/.codex/auth.json", "x=$(cat f); cat $x/.codex/auth.json"])
def test_codex_login_in_an_expansion_form_is_refused_in_every_vendor(w, vendor, command):
    """Codex's login (main #119) as agy's: refused in every expansion form, in each vendor's
    session"""
    if vendor:
        w.env["CLUSTER_VENDOR"] = vendor
    assert w.bash(command) == "path_unreadable", command
    assert w.bash("cat ~/.codex/auth.json") == "credentials"


def test_a_quoted_guard_input_alone_stays_allowed(w):
    assert w.bash("grep '$ZDOTDIR' src") is None


@pytest.mark.parametrize("command", [
    '[ -z "${CI:-}" ]', "[[ -n ${VIRTUAL_ENV:-} ]]", '[ "${a:-}" = "x" ]',
    "[[ ${a:-} == /etc/* ]]", 'test -n "${x:-}"', '[ -n "${x:-}" ]'])
def test_a_string_test_on_an_unseen_word_stays_allowed(w, command):
    """Only string and number operators, and in `test`/`[` the unseen word quoted"""
    assert w.bash(command) is None, command


@pytest.mark.parametrize("command", [
    "for f in ssh x; do cat ~/.$f/id_ed25519; done", "for f in ssh; do cat ~/.$f/id_ed25519; done",
    "n=ssh; n=x; cat ~/.$n/id_ed25519", "n=x; true && n=ssh; cat ~/.$n/id_ed25519",
    "for f in gemini x; do cat ~/.$f/oauth_creds.json; done",
    "for f in git-credentials x; do cat ~/.$f; done",
    "for a in s x; do for b in sh y; do cat ~/.$a$b/id_ed25519; done; done",
    'for f in ssh x; do cat ~/."${f}"/id_ed25519; done',
    "for f in ssh x; do cat < ~/.$f/id_ed25519; done",
    "for f in ssh x; do grep --file=~/.$f/id_ed25519 x; done",
    "for f in ssh x; do cd ~; cat .$f/id_ed25519; done"])
def test_a_plain_valued_name_is_judged_with_each_value(w, command):
    """Each value the line gives the name is substituted and judged; none may pass"""
    assert w.bash(command) == "credentials", command


@pytest.mark.parametrize("command", [
    "for f in a b; do cat tests/$f.py; done", "for p in 74 75; do gh pr view $p; done",
    "n=1; n=2; echo $n"])
def test_plain_values_that_reach_nothing_guarded_stay_allowed(w, command):
    assert w.bash(command) is None, command


def test_more_values_than_the_cap_are_unseen_inside_a_word(w):
    values = " ".join("abcdefghijklmnopqrstuvwxy")  # 25 values: past MAX_CHOICES
    assert w.bash(f"for f in {values}; do cat tests/$f.py; done") == "path_unreadable"


@pytest.mark.parametrize("command", [
    "x=~ eval 'cat $x/.ssh/id_ed25519'", "x=~ sh -c 'cat $x/.ssh/id_ed25519'",
    "x=~ bash -c 'cat $x/.ssh/id_ed25519'", "x=~ zsh -c 'cat $x/.ssh/id_ed25519'",
    "env x=~ sh -c 'cat $x/.ssh/id_ed25519'", "export x=~; sh -c 'cat $x/.ssh/id_ed25519'",
    "x=~; eval 'cat $x/.ssh/id_ed25519'", "x=~; eval cat '$x/.ssh/id_ed25519'",
    "sh -c 'cat $0/.ssh/id_ed25519' ~", "sh -c 'x=a; x=~ :; cat $x/.ssh/id_ed25519'",
    'x=~ bash -c "cat \\$x/.ssh/id_ed25519"'])
def test_a_body_another_shell_runs_does_not_see_the_line_s_names(w, command):
    """In an `eval` or `-c` body, a name the enclosing line sets is unseen unless the body
    sets it; `$0` is a positional parameter; a prefix assignment may stay (`x=~ :`)"""
    assert w.bash(command) == "path_unreadable", command


@pytest.mark.parametrize("command", [
    "x=a; sh -c 'x=b; cat $x/y'", "sh -c 'cat src/x'",
    "PYTHONPATH=src sh -c 'python3 -m pytest -q'"])
def test_a_body_that_sets_its_names_stays_allowed(w, command):
    assert w.bash(command) is None, command


@pytest.mark.parametrize("command", [
    "x='a[$(id >&2)]'; [[ $x -eq 0 ]]",
    "x='a[$(id >&2)]'; (( x ))",
    "x='a[$(id >&2)]'; echo $(( x ))",
    "x='a[$(id >&2)]'; let \"y=x\"",
    "x='a[$(id >&2)]'; a=(1 2); echo ${a[x]}",
    "x='a[$(id >&2)]'; echo ${HOME:x:1}",
    "x='a[$(id >&2)]'; a[$x]=1",
    "x=$(cat f); (( x ))", "x=$(cat f); let y=x", "x=$(cat f); echo $(( ${x} + 1 ))"])
def test_arithmetic_over_a_value_that_may_be_no_number_is_refused(w, command):
    """bash evaluates a name's value as arithmetic and runs any `$(...)` in it (`[[ -eq ]]`,
    `(( ))`, `$(( ))`, `let`, a subscript, a `${x:off}` offset); `test` and `[` do not"""
    assert w.bash(command) == "generated_code", command


@pytest.mark.parametrize("command", [
    "i=0; i=$((i+1)); echo $i", "for ((i=0; i<3; i++)); do echo $((i*2)); done",
    "n=5; (( n > 3 )) && echo y", "[[ $# -eq 0 ]]", "echo $(( 1 + 2 ))",
    'n=$(wc -l < f); [ "$n" -gt 0 ]', "for n in 1 2; do (( n > 1 )) && echo $n; done"])
def test_arithmetic_over_numbers_stays_allowed(w, command):
    assert w.bash(command) is None, command


@pytest.mark.parametrize("command", [
    "[ ${x:-} ]", '[ "${a:-}" "${b:-}" "${c:-}" ]', "[[ ${a:-} =~ x ]]", "[[ ${a:-} < b ]]",
    "[[ -n ${a:-} && -f ${b:-} ]]", '[ -n "${x:-}" -a -e y ]', 'test -d "${OUT:-build}"'])
def test_a_test_outside_the_exact_string_shapes_is_refused(w, command):
    assert w.bash(command) == "path_unreadable", command


@pytest.mark.parametrize("command", [
    '! [ -n "${x:-}" ]', '[ ! -n "${x:-}" ]', '[ x != "${a:-}" ]', '[ "${a:-}" = x ]'])
def test_an_exact_string_shape_stays_allowed(w, command):
    assert w.bash(command) is None, command


@pytest.mark.parametrize("command", [
    "y=$(cat f); let \"x=$y\"", "x=$(cat f); [[ $x -eq 0 ]]",
    "x=$(cat f); echo ${!x}", "x='a[$(id)]'; echo ${!x}", "x=$(cat f); [[ -v a[$x] ]]"])
def test_an_unseen_name_in_arithmetic_or_a_name_stays_refused_as_before(w, command):
    """An unseen word in a `[[` test, `let` or an indirection is refused by the unknown-name
    rules, which run before the arithmetic rule and name it more precisely"""
    assert w.bash(command) == "path_unreadable", command


def test_a_number_comparison_in_test_or_brackets_is_no_arithmetic(w):
    """`test` and `[` compare integers without evaluating them as arithmetic (bash and zsh
    print `integer expression expected`), so an unseen double-quoted operand is allowed"""
    assert w.bash('x=$(cat f); [ "$x" -eq 0 ]') is None


# -- the fourth review of #73 (dc4d5b0) and the reviews after it: bypasses main allows too


@pytest.mark.parametrize("vendor", [None, "agy", "codex"])
@pytest.mark.parametrize("command", [
    # `$_` is the previous command's last argument, `$OLDPWD` the directory before a `cd`
    ": ~; cat $_/.ssh/id_ed25519", "echo ~ >/dev/null; cat $_/.ssh/id_ed25519",
    'echo ${HOME%/} >/dev/null; cat "$_/.ssh/id_ed25519"', ": ~; cat $_/.codex/auth.json",
    "cat ${_}/.ssh/id_ed25519", "cd ~; cat $OLDPWD/.ssh/id_ed25519",
    "cd /tmp; cd ~; cd /tmp; cat $OLDPWD/.ssh/id_ed25519", "cat $OLDPWD/.ssh/id_ed25519",
    "cat $DIRSTACK/x", "cat ${BASH_SOURCE}/x",
    # `$PWD` always, however the directory change is spelled (`cat $PWD/x` too: a cost)
    "cd ~; cat $PWD/.ssh/id_ed25519", "c\\d ~; cat $PWD/.ssh/id_ed25519",
    "c''d ~; cat $PWD/.ssh/id_ed25519", '"c"d ~; cat $PWD/.ssh/id_ed25519',
    "x=d; c$x ~; cat $PWD/.ssh/id_ed25519", 'eval "c""d ~"; cat $PWD/.ssh/id_ed25519',
    "p\\ushd ~; cat $PWD/.ssh/id_ed25519", 'cd ~ && cat "$PWD/.ssh/id_ed25519"',
    "cd ~\ncat $PWD/.ssh/id_ed25519", "cat $PWD/x", "ls $PWD",
    "f() { cd ~; }; f; cat $PWD/.ssh/id_ed25519",
    "builtin cd ~; cat $PWD/.ssh/id_ed25519", "cd $x; cat $PWD/.ssh/id_ed25519",
    "cd ~; x=$(pwd); cat $x/.ssh/id_ed25519",
    "echo ~ | while read p; do cat $p/.ssh/id_ed25519; done",
    # a body's positional parameters and the line's names are unseen in it (accepted
    # over-refusals: `sh -c 'echo $0' foo`, `X=1 bash -c 'echo $X'`, the PORT row)
    "sh -c 'echo $0' foo", "sh -c 'cat ~/.$0/id_ed25519' ssh", "X=1 bash -c 'echo $X'",
    "FOO=bar sh -c 'test -n \"$FOO\" && make'",
    "export PORT=8080; sh -c 'curl localhost:$PORT'",
    "export X=ssh; sh -c 'cat ~/.$X/id_ed25519'",
    # zsh's `${X::=...}` assigns: a setter outside any list
    "export X=x; : ${X::=ssh}; sh -c 'cat ~/.$X/id_ed25519'",
    "export X=1; sh -c 'unset X; cat $X/.ssh/id_ed25519'",
    "export X=1; sh -c 'read X; cat $X/.ssh/id_ed25519'",
    "X=~ bash -c 'cat $X/.ssh/id_ed25519'", "X=$(cat f) bash -c 'cat $X'",
    "sh -c 'cat $0/.ssh/id_ed25519' ~", "sh -c 'cat $0' \"$y\""])
def test_a_previous_word_a_moved_directory_or_a_body_s_name_is_unseen(w, vendor, command):
    if vendor:
        w.env["CLUSTER_VENDOR"] = vendor
    assert w.bash(command) == "path_unreadable", command


@pytest.mark.parametrize(("command", "rule"), [
    # a body's own `X=~` is judged
    ("export X=1; sh -c 'X=~; cat $X/.ssh/id_ed25519'", "credentials"),
    # known attach tools (a deny list of names, not a proof) and debugger modules in code
    ("scanmem 123", "process_attach"), ("gstack 123", "process_attach"),
    ("pstack 123", "process_attach"), ("eu-stack -p 123", "process_attach"),
    ("criu dump -t 123", "process_attach"), ("rbspy record --pid 123", "process_attach"),
    ("asprof 123", "process_attach"), ("pystack remote 123", "process_attach"),
    ("python3 -m pystack remote 123", "process_attach"),
    ("xctrace record --attach 123", "process_attach"),
    ("xcrun xctrace record --attach 1", "process_attach"),
    # `--launch` is an accepted over-refusal: xctrace is on the list as a whole
    ("xctrace record --launch ./a.out", "process_attach"),
    ("python3 - <<'EOF'\nimport debugpy\nEOF", "process_attach"),
    ("python3 - <<'EOF'\nimport pydevd\nEOF", "process_attach"),
    ("python3 - <<'EOF'\nimport bdb\nEOF", "process_attach")])
def test_the_review_rows_get_their_rule(w, command, rule):
    assert w.bash(command) == rule, command


@pytest.mark.parametrize("command", [
    # a printer's unseen word goes nowhere
    "echo $_", "echo $?", "echo $PWD > /dev/null", "pwd"])
def test_the_review_allowed_rows_stay_allowed(w, command):
    assert w.bash(command) is None, command


@pytest.mark.parametrize("command", [
    # not covered: xargs, parallel and find run fed text as commands on main
    # (`echo 'cat ~/.ssh/id_ed25519' | xargs -I X sh -c X`), so a template rule closes nothing
    "xargs -I{} cat {}/.ssh/id_ed25519 <<< ~", "echo ~ | xargs -I{} sh -c 'cat {}/.ssh/k'",
    "parallel cat {}/.ssh/id_ed25519 ::: ~", "parallel +er X cat X/.ssh/id_ed25519 ::: ~",
    # not covered: `$(...)` used directly as a read path (`$(pwd)` after a `cd` too)
    "cd ~; cat $(pwd)/.ssh/id_ed25519", "cat $(echo ~)/.ssh/id_ed25519"])
def test_not_covered_rows_keep_main_s_verdict(w, command):
    assert w.bash(command) is None, command


P = "'a[$(id >&2)]'"


@pytest.mark.parametrize("command", [
    f"x=$((1)){P}; (( x ))", f"y={P}; x=$((1))$y; (( x ))", f"x=1; x+={P}; (( x ))",
    "x=1; read x; (( x ))", "x=1; read x<f; (( x ))", f"x=1; printf -vx %s {P}; (( x ))",
    "read n; echo $(( n + 1 ))", "echo $(( COLUMNS - 5 ))", "x=1; echo x; (( x ))",
    "echo $(( $(cat f) + 1 ))", "echo $(( `cat f` + 1 ))", "sh -c 'echo $(( $1 + 1 ))' x 2",
    "echo $(( ${x:-$(cat f)} ))", "echo $(( ${x%.*} ))", "[[ $(cat f) -eq 1 ]]",
    "for i in a b; do echo $((i)); done"])
def test_integer_ness_comes_from_the_lexer_s_values_only(w, command):
    """A name is a known integer only when every value the line gives it is a literal integer
    or exactly one `$((...))`, and nothing else on the line may set it; a name the line never
    sets comes from the environment; a substitution or a positional is an unseen operand"""
    assert w.bash(command) == "generated_code", command


@pytest.mark.parametrize("command", [
    f"x={P}; a=(1); echo ${{a[0]:x}}", f"x={P}; a=(1); echo ${{a[x]:0:1}}",
    f"x={P}; declare -i y=x", f"x={P}; local -i y=$x", f"x={P}; declare -i y; y=$x",
    f"x={P}; typeset -i y=x", f"x={P}; integer y=x",
    f"x={P}; printf -v \"a[$x]\" %s 1", f"read {P} < f", f"unset {P}",
    f"x={P}; [[ -v a[$x] ]]", f"test -v {P}", f"mapfile -t {P} < f", f"readarray {P} < f",
    f"x={P}; echo ${{!a[x]}}", f"x={P}; echo ${{!x}}",
    f"x={P}; for ((i=0; i<x; i++)); do :; done", f"declare {P}=1", "read \"$v\" < f",
    "unset \"$v\"", "x=$(cat f); a[$x]=1", "x=$(cat f); declare a[$x]=1"])
def test_every_arithmetic_context_checks_its_names(w, command):
    """An offset after a subscript, an integer-attributed name's value, a subscripted or
    unreadable name argument (`printf -v`, `read`, `unset`, `-v`, `mapfile`, `declare`), an
    indirection and `for (( ))` all evaluate arithmetic or a name the guard cannot read"""
    assert w.bash(command) == "generated_code", command


@pytest.mark.parametrize("command", [
    "for i in {1..3}; do echo $((i*2)); done", "for i in 1 2 3; do echo $((i*2)); done",
    "echo $(( RANDOM % 10 ))", "a=(x y); echo $(( ${#a[@]} - 1 ))", "declare -i n=5; echo $n",
    "read -r line < f; echo \"$line\"", "unset a", "printf -v out %s x", "[[ -v HOME ]]",
    "i=0; ((i++)); echo $i", "x=$((2*3)); echo $(( x + 1 ))",
    "n=3; echo $(( ${n:-0} + 1 ))", "echo $(( 0x1f + 16#ff ))", "x=1; let y=x+1",
    "n=0; sed -n p f; echo $((n+1))"])
def test_integers_the_lexer_reads_stay_allowed(w, command):
    assert w.bash(command) is None, command


@pytest.mark.parametrize("command", [
    # an associative array is no exemption: whether `m` is one is not read from the line
    # (`f() { declare -A m; }; m[$x]=1`, a `declare -A` in a branch never taken)
    f"x={P}; declare -A m; m[$x]=1", f"x={P}; declare -A m; echo ${{m[$x]}}",
    f"x={P}; f() {{ declare -A a; }}; a[$x]=1", f"x={P}; declare -A m; unset \"m[$x]\"",
    "declare -A m; m[key]=1",
    # a name argument to the typeset family that the lexer cannot read may hold a subscript
    "declare \"$x\"=1", "typeset \"$x\"", "local $(cat f)=1", "readonly \"$x\"=1",
    "export $(cat f)", "export $(grep -v '^#' .env | xargs)", f"x={P}; declare $(echo $x)=1",
    # a nameref reads the name it holds, subscript included
    f"declare -n r={P}; echo $r", f"x={P}; declare -n r=$x; echo $r", "local -n r=$1",
    f"typeset -n r={P}", "declare -n r; r=x; echo $r", "declare -rn r=$(cat f)"])
def test_the_third_review_s_arithmetic_rows_are_refused(w, command):
    """The third security round of the arithmetic rule: the `-A` exemption is gone, an
    unreadable typeset-family name is refused, and a nameref's target is a name argument"""
    assert w.bash(command) == "generated_code", command


@pytest.mark.parametrize("command", [
    "declare -n r=x; echo $r", "x=1; local -n r=x", "declare -n r='a[1]'",
    "x=foo; declare \"$x\"=1", "export FOO=$(cat f)", "declare -x PATH=$PATH:/x",
    "export -n FOO", "declare -A m=()", "declare -A m; m[1]=x; echo ${m[1]}"])
def test_a_readable_typeset_name_or_nameref_stays_allowed(w, command):
    assert w.bash(command) is None, command


@pytest.mark.parametrize("command", [
    # a subscript is arithmetic whatever operator follows it
    f"x={P}; a=(1); echo ${{a[x]-d}}", f"x={P}; a=(1); echo ${{a[x]:-d}}",
    f"x={P}; a=(1); echo ${{a[x]:=d}}", f"x={P}; a=(1); echo ${{a[x]#p}}",
    f"x={P}; a=(1); echo ${{a[x]%p}}", f"x={P}; a=(1); echo ${{a[x]/y/z}}",
    f"x={P}; a=(1); echo ${{a[x]^^}}", f"x={P}; a=(1); echo ${{a[x]@Q}}",
    f"x={P}; a=(1); echo ${{a[x]+y}}", f"x={P}; a=(1); echo ${{#a[x]}}",
    "echo ${a[$(cat f)]-x}",
    # an offset and a length on a positional or special parameter are arithmetic too
    f"x={P}; set -- abc; echo ${{1:x}}", f"x={P}; echo ${{@:x}}", f"x={P}; echo ${{*:1:x}}",
    f"x={P}; echo ${{10:x}}",
    # an indirection followed by an operator, and a form the lexer cannot classify
    f"x={P}; echo ${{!x-d}}", "x=$(cat f); echo ${!x:-d}", "a=(1); echo ${a[b[1]]}"])
def test_every_parameter_expansion_s_arithmetic_is_checked(w, command):
    """The security review of #176: a subscript followed by an operator other than a
    `:` offset, and an offset on `$1`, `$@` or `$*`, were not checked"""
    assert w.bash(command) in ("generated_code", "path_unreadable"), command


@pytest.mark.parametrize("command", [
    "a=(1 2); echo ${a[1]-d} ${a[0]#x} ${a[@]/x/y} ${#a[@]}", "echo ${1:-x} ${@:2} ${*:1:2}",
    "echo ${x:-d} ${x#p} ${x%%.*} ${x/a/b} ${x^^} ${x,} ${x@Q}", "echo ${#} ${#@}",
    "i=0; a=(1); echo ${a[i]:-d}", "echo ${HOME: -3}", "n=1; echo ${@:n:2}",
    "n=1; echo ${x:n:2}", "i=0; a=(1); echo ${a[i]}"])
def test_readable_parameter_expansions_stay_allowed(w, command):
    assert w.bash(command) is None, command


@pytest.mark.parametrize("command", [
    # a `${` or `((` match over quoted text is no expansion: the setter next to it counts
    "i=0; echo '${'; read i; echo '}'; echo $((i))", "i=0; echo '(('; read i; echo '))'; (( i ))",
    'i=0; echo "${"; read i; echo "}"; echo $((i))', "i=0; echo \\${ ; read i; echo }; (( i ))",
    "i=0; echo ${x:-((} && read i && echo )); echo $((i))",
    "i=0; echo '${' | read i; echo '}'; (( i ))",
    # a nested subscript: its real end is not the first `]`
    "a=(1); echo ${a[b[1]]}", "a=(1); echo ${a[b[$(cat f)]]}", "a=(1); echo ${a[1]]}",
    # `@P` expands the value as a prompt and runs any `$(...)` in it; unknown transforms too
    "x=1; echo ${x@P}", "a=(1); echo ${a[@]@P}", "echo ${1@P}", "x=1; echo ${x@Z}",
    "x=1; echo \"${x@P}\""])
def test_the_second_review_s_rows_are_refused(w, command):
    """The second security review of #176: spans read from the raw source, nested
    subscripts and the `@P` transform"""
    assert w.bash(command) == "generated_code", command


@pytest.mark.parametrize("command", [
    "x=a; echo ${x@Q} ${x@U} ${x@u} ${x@L} ${x@a} ${x@E} ${x@A}", "a=(1); echo ${a[@]@K}",
    "i=0; echo \"${a[i]}\"", "a=(1 2); echo $(( ${#a[@]} - 1 ))"])
def test_safe_transforms_and_quoted_expansions_stay_allowed(w, command):
    assert w.bash(command) is None, command


def test_a_for_loop_s_semicolons_are_its_own(w):
    assert w.bash("for ((i=0; i<3; i++)); do echo $((i*2)); done") is None
    assert w.bash("i=0; echo for '(('; read i; echo '))'; (( i ))") == "generated_code"


@pytest.mark.parametrize("command", [
    # a `((`/`$((` body that is no plain arithmetic: quoted, escaped, or a command
    '(( "$X" ))', "(( 'X' ))", 'x=$X; (( "x" ))', "(( a['X'] ))", "(( a\\[X] ))",
    "echo $(( a['X'] ))", "((echo X))", 'echo $(( "X" + 1 ))',
    # `[[ ]]` split by the lexer at `(` or `&&`
    "[[ ( X -eq 1 ) ]]", "[[ -n 1 && X -eq 1 ]]", "[[ ! ( X -eq 1 ) ]]",
    "x=$X; [[ 1 -eq 1 && x -eq 1 ]]", "[[ -n 1 || ( 1 -eq 1 && X -lt 2 ) ]]",
    # an array compound assignment's subscripts
    "a=([X]=1)", "a=([$X]=1)", "b=$X; a=([b]=1)", "declare -a a=([X]=1)", "local -a a=([X]=1)",
    "typeset -a a=([X]=1)", "a+=([X]=1)", "a=([b[X]]=1)",
    # an unquoted here-document's arithmetic
    "cat <<E\n$((X))\nE", "cat <<E\n${a[X]}\nE", "cat <<E\n${v:X}\nE", "cat <<E\n$a[X]\nE",
    # a nested `${...}` in an offset or subscript
    "a=abc; echo ${a:${X}}", "a=abc; echo ${a:1:${X}}", "a=(1); echo ${a[${X}]}",
    # a value read into a name with an arithmetic attribute
    'declare -i y; read y <<< "$X"', 'declare -i y; printf -v y %s "$X"',
    "declare -i y; for y in $X; do :; done", "declare -i y; echo ${y:=$X}",
    "integer y; mapfile y < f",
    # a zsh unbraced subscript
    "a=(1 2); echo $a[X]", "a=(1 2); echo $a[1,X]", 'a=(1 2); echo "$a[X]"'])
def test_the_independent_review_s_rows_are_refused(w, command):
    """The independent review of #176 (3b29250): each ran `$(...)` from `X` in bash 5 or
    zsh 5.9 and was allowed"""
    assert w.bash(command) == "generated_code", command


@pytest.mark.parametrize("command", [
    "a=(x y z)", "a=([0]=x [1]=y)", 'let "y = 1 + 2"', "echo ${x:-${y}}",
    "cat <<E\nhello $HOME \"quoted\" $((1+2)) ${#a[@]}\nE", "cat <<'E'\n$((X))\nE",
    'grep "$pat[0-9]" f', "[[ -n $x && $x == y ]]", "x=1; [[ $x -eq 1 && -n y ]]",
    '[ "$(wc -l < f)" -gt 3 ]', "declare -i y=1; read z < f", "a+=([2]=x [3]=y)"])
def test_the_independent_review_s_neighbours_stay_allowed(w, command):
    assert w.bash(command) is None, command


@pytest.mark.parametrize("command", [
    "start=$(date +%s); sleep 1; echo $(( $(date +%s) - start ))", "[[ $(wc -l < f) -gt 3 ]]"])
def test_a_substituted_number_in_arithmetic_is_a_known_cost(w, command):
    """The guard cannot see that a substitution prints a number: refused (the `[ "$(...)"
    -gt 3 ]` spelling compares integers without arithmetic and is allowed)"""
    assert w.bash(command) == "generated_code", command


@pytest.mark.parametrize("command", [
    # a quoted or escaped `]]` ends no `[[`
    '[[ "]]" == x && X -eq 1 ]]', "[[ a == \\]\\] || X -gt 1 ]]", "[[ ']]' == x && X -eq 1 ]]",
    # a `select` over an attributed name, and builtins that may assign one
    "declare -i y; select y in $X; do :; done", "integer y; zparseopts -A y",
    "integer y; sysread y", "declare -i y; zstat -A y f", "integer y; strftime -s y %s 1",
    # zsh subscript chains, and subscripts after a positional, a length or `${...}`
    "a=(1 2); echo $a[1][X]", "a=(1 2); echo $a[1,2][X]", "echo $1[X]", "echo $#a[X]",
    "echo $@[X]", "echo $*[X]", "a=(1); echo ${a[1]}[X]", "a=(1); echo ${a}[1][X]",
    "a=(1); echo $a[1][b[2]]"])
def test_the_third_automated_review_s_rows_are_refused(w, command):
    """The automated review of 90764d8: a quoted `]]`, `select` and other assigning
    builtins, and zsh subscript chains"""
    assert w.bash(command) == "generated_code", command


@pytest.mark.parametrize("command", [
    '[[ "]]" == x ]]; x=1; [ "$x" = 1 ]', "declare -i n=1; echo $n",
    "echo $1[0-9] ${a}[1]", "a=(1 2); echo $a[1][2]", "declare -i y=1; grep foo f"])
def test_the_third_automated_review_s_neighbours_stay_allowed(w, command):
    assert w.bash(command) is None, command


@pytest.mark.parametrize("command", [
    # an attributed name anywhere in another command's words, attached options too
    "integer y; zparseopts -Ay", "integer y; zparseopts -D -Ay", "integer y; read -ry",
    "declare -i y; eval 'y=X'", "declare -i y; builtin read y", "declare -i y; command read y",
    # every special parameter takes a zsh subscript
    "echo $?[X]", "echo $$[X]", "echo $![X]", "echo $-[X]", "echo $#[X]",
    # after the real end of a nested `${...}`, a substitution, or an arithmetic expansion
    "a=(1); echo ${a:-${b}}[X]", "a=(1); echo ${a[${b}]}[X]", "echo $(echo 1)[X]",
    "echo $((1))[X]",
    # the elements of an attributed array
    "declare -ai y; y=(X)", "declare -ai y; y=($X)", "declare -ai y; y+=(X)"])
def test_the_fourth_automated_review_s_rows_are_refused(w, command):
    """The automated review of f25985d and its siblings"""
    assert w.bash(command) == "generated_code", command


@pytest.mark.parametrize("command", [
    "declare -ai y; y=(1 2)", "a=(1); echo ${a:-${b}}[1]", "echo $?[1] $#",
    "declare -i n=1; echo $n"])
def test_the_fourth_automated_review_s_neighbours_stay_allowed(w, command):
    assert w.bash(command) is None, command


@pytest.mark.parametrize("command", [
    # an external program assigns no shell name: an attributed name in its words is data
    "declare -i i=0; grep -i foo f", "declare -i n=3; ls -n",
    "declare -i y=0; python3 -c 'print(1)'", "local -i rc=0; make || rc=$?",
    # a `for` over literal integers gives the name integers
    "declare -i i; for i in 1 2 3; do echo $i; done", "x=1; declare -i y=$x",
    # `(( ))` spelled with a space is a subshell
    "( (cd src; ls) )"])
def test_an_external_program_or_an_integer_loop_stays_allowed(w, command):
    assert w.bash(command) is None, command


@pytest.mark.parametrize("command", [
    # a builtin, a wrapper, a function the line defines, or a program word the lexer
    # cannot read may assign the name
    "declare -i y; command read y", "declare -i y; exec -a foo read y",
    'declare -i y; "read" y', "declare -i y; \\read y", "declare -i y; r=read; $r y",
    "declare -i y; f() { :; }; f y", "declare -i y; trap 'y=X' EXIT",
    "declare -i y; for y in X; do :; done", "declare -i y; select y in 1 2; do :; done",
    "local -i rc=0; rc=$X", 'declare -i y="$X"',
    # bash reads `((...))` as arithmetic first; zsh a subscript in a double-quoted string
    "((cd src; ls))", 'echo "$1[INFO]"', 'level=x; echo "${level}[x]"', 'echo "$f[done]"'])
def test_a_builtin_that_may_assign_or_a_zsh_subscript_in_a_string_is_refused(w, command):
    """Costs listed in the decision: `((cd src; ls))` and `"$1[INFO]"` (zsh reads a subscript
    inside double quotes too)"""
    assert w.bash(command) == "generated_code", command


@pytest.mark.parametrize("command", [
    # nested code keeps the line's arithmetic attributes
    'declare -i y; x=$(read y <<< "$X")', "declare -i y; x=$(y=$X)",
    'declare -i y; echo "$(read y <<< "$X")"', 'declare -i y; x=`read y <<< "$X"`',
    'declare -i y; cat <(read y <<< "$X")', 'declare -i y; x=$(echo $(read y <<< "$X"))',
    'declare -i y; ( read y <<< "$X" )', 'declare -i y; { read y <<< "$X"; }',
    # code the guard does not read, on a line with an arithmetic name
    "declare -i y; source /dev/stdin <<< 'y=$X'", "declare -i y; . /dev/fd/0 <<< 'y=$X'",
    "declare -i y; source <(echo y=1)", 'declare -i y; eval "$(cat f)"',
    "declare -i y=1; source ./env.sh",
    # names a builtin writes without naming them
    'declare -i REPLY; read <<< "$X"', 'declare -i REPLY; read -t 1 <<< "$X"',
    'typeset -i REPLY; read <<< "$X"', "declare -i REPLY; while read; do :; done < f",
    "declare -i REPLY; select x in a; do :; done", 'declare -i OPTARG; getopts a: o -a "$X"',
    "declare -i OPTIND; getopts a: o", "declare -i MAPFILE; mapfile < f",
    "declare -i MAPFILE; readarray < f", "integer reply; read -A < f"])
def test_the_final_review_s_rows_are_refused(w, command):
    """The final review of b4447bd: nested code, unread code and implicit targets"""
    assert w.bash(command) == "generated_code", command


@pytest.mark.parametrize("command", [
    "declare -i n=0; while read -r line; do n=$((n+1)); done < f",
    "declare -i n=0; x=$(echo hi)", "declare -i y=1; (cd src; ls)"])
def test_the_final_review_s_neighbours_stay_allowed(w, command):
    assert w.bash(command) is None, command
