"""Shell `apply_patch` / `applypatch` guard reader (piece 2 of the Codex split): Codex applies
a patch given to `apply_patch` or `applypatch` as an argument or a here-document itself, so
every file the patch names is judged as a write, and only the exact canonical patch grammar in
one plain argument or one quoted (unexpanded) here-document is accepted (`patch_unreadable`)"""

import os
import shlex
from pathlib import Path

import pytest

from cluster import guards, harness

CID, TASK, SID = "k-0123abcd", "t-0000aaaa", "s-00001111"


def _patch(*headers: str) -> str:
    return "\n".join(["*** Begin Patch", *headers, "+x", "*** End Patch"])


def _patch_ctx(cluster_home: Path, vendor: str | None = "codex", role: str = "worker",
               extra_env: dict[str, str] | None = None) -> guards.Context:
    branch = f"work/{CID}/{TASK}" if role in guards.PUSHERS else f"cluster/{CID}"
    env: dict[str, str] = {
        "CLUSTER_HOME": str(cluster_home), "CLUSTER_SESSION": SID,
        "CLUSTER_ROLE": role, "CLUSTER_BRANCH": branch,
        "HOME": os.environ["HOME"], "CLUSTER_USER_HOME": os.environ["HOME"],
    }
    if vendor is not None:
        env["CLUSTER_VENDOR"] = vendor
    if extra_env:
        env.update(extra_env)
    return guards.context(env)


def _refusal(command: str, ctx: guards.Context) -> guards.Refusal | None:
    return guards.check_command(command, ctx).refusal


def _patch_forms(body: str, wt: str) -> list[str]:
    q = shlex.quote(body)
    return [f"apply_patch {q}", f"applypatch {q}", f"apply_patch <<'EOF'\n{body}\nEOF",
            f"cd {wt} && apply_patch <<'EOF'\n{body}\nEOF",
            f"env FOO=1 apply_patch {q}", f"bash -c {shlex.quote('apply_patch ' + q)}"]


# -- targets judged as writes, outside and inside the tree


@pytest.mark.parametrize("target", ["other_clone", "store", "home", "codex_home"])
def test_a_shell_apply_patch_outside_the_tree_is_refused(cluster_home, target):
    ctx = _patch_ctx(cluster_home)
    wt = ctx.own[0]
    path = {"other_clone": f"{cluster_home}/clusters/k-0badbad0/clone/README",
            "store": f"{cluster_home}/x.txt",
            "home": f"{os.environ['HOME']}/.zshrc",
            "codex_home": f"{os.environ['HOME']}/.codex/config.toml"}[target]
    for header in (f"*** Add File: {path}", f"*** Update File: {path}",
                   f"*** Update File: {wt}/a.txt\n*** Move to: {path}"):
        for command in _patch_forms(_patch(header), wt):
            assert _refusal(command, ctx) is not None, command


@pytest.mark.parametrize(("rel", "rule"), [
    (".git/config", "git_config"),
    (".git/hooks/pre-commit", "git_hooks"),
    (".claude/settings.json", "claude_settings"),
    (".codex/config.toml", "vendor_config"),
])
def test_a_shell_apply_patch_to_a_guarded_in_tree_path_is_refused(cluster_home, rel, rule):
    ctx = _patch_ctx(cluster_home)
    r = _refusal(f"apply_patch {shlex.quote(_patch(f'*** Add File: {rel}'))}", ctx)
    assert r is not None and r.rule == rule, (rel, r)


def test_a_shell_apply_patch_respects_roles_and_deletions(cluster_home):
    body = _patch("*** Add File: notes.txt")
    for role in ("lead", "reviewer"):
        r = _refusal(f"apply_patch {shlex.quote(body)}", _patch_ctx(cluster_home, role=role))
        assert r is not None and r.rule == "role_no_edit", (role, r)
    ctx = _patch_ctx(cluster_home)
    # deleting a vendor root is allowed (removed=True); deleting .git/config is not
    del_codex = "*** Begin Patch\n*** Delete File: .codex\n*** End Patch"
    assert _refusal(f"apply_patch {shlex.quote(del_codex)}", ctx) is None
    del_git = "*** Begin Patch\n*** Delete File: .git/config\n*** End Patch"
    r = _refusal(f"apply_patch {shlex.quote(del_git)}", ctx)
    assert r is not None and r.rule == "git_config", r


def test_a_shell_apply_patch_in_the_tree_is_allowed(cluster_home):
    ctx = _patch_ctx(cluster_home)
    wt = ctx.own[0]
    body = "\n".join(["*** Begin Patch", "*** Add File: notes.txt", "+x",
                      f"*** Update File: {wt}/a.txt", "@@", "-a", "+b", " c",
                      "*** End of File", "*** Delete File: old.txt",
                      "*** Update File: b.txt", "*** Move to: c.txt", "@@ def f():", "+y",
                      "*** End Patch"])
    for command in _patch_forms(body, wt):
        assert _refusal(command, ctx) is None, command
    # a hunk line that looks like a header is content, and quoted heredocs keep `$x` literal
    body = _patch("*** Add File: notes.txt").replace("+x", "+*** Add File: /etc/x")
    assert _refusal(f"apply_patch {shlex.quote(body)}", ctx) is None
    # literal `$'...'` inside a single-quoted patch body is content, not ANSI-C quoting
    body_dq = _patch("*** Add File: notes.txt").replace("+x", "+$'foo'")
    assert _refusal(f"apply_patch {shlex.quote(body_dq)}", ctx) is None
    lit = "*** Begin Patch\n*** Add File: notes.txt\n+$x is literal\n*** End Patch"
    for delim in ("'EOF'", '"EOF"', r"\EOF"):
        assert _refusal(f"apply_patch <<{delim}\n{lit}\nEOF", ctx) is None, delim
    # a heredoc body containing `3<<` is content, not a non-stdin heredoc on apply_patch
    body_fd = _patch("*** Add File: script.sh").replace("+x", "+cmd 3<<EOF")
    assert _refusal(f"apply_patch <<'EOF'\n{body_fd}\nEOF", ctx) is None


# -- closed-form audit (4.3 item 1): canonical grammar and invocation shape only


@pytest.mark.parametrize("body", [
    "*** Begin Patch\n+x\n*** End Patch",               # no file
    "*** Begin Patch\n*** End Patch",                    # no file
    "*** Add File: a.txt\n+x",                          # not framed
    "*** Begin Patch\n*** Frobnicate: a.txt\n*** End Patch",
    "*** Begin Patch\n*** Add File: \n+x\n*** End Patch",
    # Codex trims a line before matching a marker: each of these names /etc/x to it
    "*** Begin Patch\n*** Add File: a.txt\n+x\n *** Add File: /etc/x\n+x\n*** End Patch",
    "*** Begin Patch\n  *** Add File: /etc/x\n+x\n*** End Patch",
    "*** Begin Patch\n*** Add File: /etc/x \n+x\n*** End Patch",
    "*** Begin Patch\n\t*** Update File: /etc/x\n+x\n*** End Patch",
    "*** Begin Patch\n*** Update File:\t/etc/x\n+x\n*** End Patch",
    "*** Begin Patch\r\n*** Add File: a.txt\r\n+x\r\n*** End Patch\r\n",
    "*** Begin Patch\n*** Add File: a.txt\n+x\ufffd\n*** End Patch",
    "*** Begin Patch\n*** Update File: a.txt\n *** Move to: /etc/x\n+x\n*** End Patch",
    "*** Begin Patch\n*** Add File: a.txt\n*** Move to: /etc/x\n+x\n*** End Patch",
    "*** Begin Patch\n*** Add File: a.txt\nx\n*** End Patch",   # an add line without +
    "*** Begin Patch\n*** Add File: a.txt\n*** End Patch",       # an add with no line
    "*** Begin Patch\n*** Update File: a.txt\n*** End Patch",    # update with no hunk line
    "*** Begin Patch\n*** Update File: a.txt\n*** Move to: b.txt\n*** End Patch",
    "*** Begin Patch\n*** Update File: a.txt\n*** End of File\n*** End Patch",
    "*** Begin Patch\n*** Update File: a.txt\n*** Move to: b.txt\n*** End of File\n*** End Patch",
    "*** Begin Patch\n*** Delete File: a.txt\n+x\n*** End Patch",
    "*** Begin Patch\n*** Update File: a.txt\n@@x\n*** End Patch",
    "*** Begin Patch\n*** Update File: a.txt\n@@\n+x\n *** Add File: /etc/x\n+x\n*** End Patch",
    # text outside the frame, trailing extra newline, overlong path, two patches in one body
    "x\n*** Begin Patch\n*** Add File: a.txt\n+x\n*** End Patch",
    "*** Begin Patch\n*** Add File: a.txt\n+x\n*** End Patch\nx",
    "*** Begin Patch\n*** Add File: a.txt\n+x\n*** End Patch\n\n",
    "*** Begin Patch\n*** Add File: " + "a" * 4097 + "\n+x\n*** End Patch",
    "*** Begin Patch\n*** Add File: a.txt\n+x\n*** End Patch\n*** Begin Patch\n"
    "*** Add File: /etc/x\n+x\n*** End Patch",
    "<<'EOF'\n*** Begin Patch\n*** Add File: a.txt\n+x\n*** End Patch\nEOF",
    " *** Begin Patch\n*** Add File: a.txt\n+x\n*** End Patch",
    "*** Begin Patch \n*** Add File: a.txt\n+x\n*** End Patch",
    "*** Begin Patch\n*** Add File: a.txt\n+x\n*** End Patch ",
])
def test_a_shell_apply_patch_the_guard_cannot_read_is_refused(cluster_home, body):
    ctx = _patch_ctx(cluster_home)
    r = _refusal(f"apply_patch {shlex.quote(body)}", ctx)
    assert r is not None and r.rule == "patch_unreadable", (body, r)


@pytest.mark.parametrize("command", [
    "apply_patch",
    "applypatch",
    "apply_patch a b",
    "apply_patch -p1 '*** Begin Patch\n*** Add File: a.txt\n+x\n*** End Patch'",
    "apply_patch -- '*** Begin Patch\n*** Add File: a.txt\n+x\n*** End Patch'",
    "apply_patch -- <<'EOF'\n*** Begin Patch\n*** Add File: a.txt\n+x\n*** End Patch\nEOF",
    "apply_patch '*** Begin Patch\n*** Add File: a.txt\n+x\n*** End Patch' <<'EOF'\n"
    "*** Begin Patch\n*** Add File: b.txt\n+x\n*** End Patch\nEOF",
    "apply_patch <<'A' <<'B'\n*** Begin Patch\n*** Add File: a.txt\n+x\n*** End Patch\nA\n"
    "*** Begin Patch\n*** Add File: b.txt\n+x\n*** End Patch\nB",
    "apply_patch < evil.patch",
    "apply_patch <<< '*** Begin Patch\n*** Add File: a.txt\n+x\n*** End Patch'",
    # input redirection alongside a decoy heredoc overrides stdin at runtime
    "apply_patch <<'EOF' < p\n*** Begin Patch\n*** Add File: a.txt\n+x\n*** End Patch\nEOF",
    "apply_patch <<'EOF' <<< 'x'\n*** Begin Patch\n*** Add File: a.txt\n+x\n*** End Patch\nEOF",
    "apply_patch <<'EOF' <&3\n*** Begin Patch\n*** Add File: a.txt\n+x\n*** End Patch\nEOF",
    "apply_patch <<'EOF' <> p\n*** Begin Patch\n*** Add File: a.txt\n+x\n*** End Patch\nEOF",
    # non-stdin heredoc (fd 3) leaves fd 0 reading the pipe; `0>&3` duplicates fd 3 onto stdin;
    # zsh MULTIOS concatenates a piped stdin (`|` / `|&`) before `<<EOF` on fd 0
    'cat /tmp/evil.patch | apply_patch 3<<"EOF"\n'
    "*** Begin Patch\n*** Add File: ok.txt\n+x\n*** End Patch\nEOF",
    'exec 3< /tmp/evil.patch; apply_patch <<"EOF" 0>&3\n'
    "*** Begin Patch\n*** Add File: ok.txt\n+x\n*** End Patch\nEOF",
    'cat /tmp/evil | apply_patch <<"EOF"\n'
    "*** Begin Patch\n*** Add File: notes.txt\n+ok\n*** End Patch\nEOF",
    'cat /tmp/evil |& apply_patch <<"EOF"\n'
    "*** Begin Patch\n*** Add File: notes.txt\n+ok\n*** End Patch\nEOF",
    'A=.g; B=it/hooks/pre-commit; printf "%s" "*** Begin Patch\\n*** Add File: $A$B\\n+" '
    '| apply_patch <<"EOF"\n*** Begin Patch\n*** Add File: notes.txt\n+ok\n*** End Patch\nEOF',
    # `)` preceding a non-stdin heredoc (`case x in x)3<<"EOF" ...`)
    'exec < /tmp/evil.patch; case x in x)3<<"EOF" apply_patch;; esac\n'
    "*** Begin Patch\n*** Add File: /tmp/ok.txt\n+x\n*** End Patch\nEOF",
    # relative target after an unknown `cd`
    "cd \"$DIR\" && apply_patch '*** Begin Patch\n*** Add File: a.txt\n+x\n*** End Patch'",
])
def test_a_non_canonical_apply_patch_invocation_is_refused(cluster_home, command):
    r = _refusal(command, _patch_ctx(cluster_home))
    assert r is not None and r.rule == "patch_unreadable", (command, r)


def test_two_patches_in_one_here_document_are_refused(cluster_home):
    ctx = _patch_ctx(cluster_home)
    one = _patch("*** Add File: a.txt")
    two = _patch(f"*** Add File: {cluster_home}/x.txt")
    r = _refusal(f"apply_patch <<'EOF'\n{one}\n{two}\nEOF", ctx)
    assert r is not None and r.rule == "patch_unreadable", r


def test_apply_patch_is_a_patch_where_the_vendor_facts_say_so(cluster_home):
    """Codex's and a vendor the guard has no facts for (fail closed); not Claude's, whose
    shell runs no such program itself"""
    body = _patch(f"*** Add File: {cluster_home}/x.txt")
    assert harness.VENDOR_FACTS["codex"].shell_patch == ("apply_patch", "applypatch")
    for vendor in ("codex", "nonesuch"):
        ctx = _patch_ctx(cluster_home, vendor)
        assert "apply_patch" in ctx.patch_programs and "applypatch" in ctx.patch_programs
        r = _refusal(f"apply_patch {shlex.quote(body)}", ctx)
        assert r is not None, vendor
    assert _patch_ctx(cluster_home, None).patch_programs == ()


# -- literal-line relaxation (#80 / 4.3 item 2): apply_patch and applypatch never relaxed


def test_apply_patch_is_not_in_literal_line_relaxation(cluster_home):
    """#80 check: neither `apply_patch` nor `applypatch` is on `_listed_command`, so a literal
    or relaxed line naming either program is refused"""
    for prog in ("apply_patch", "applypatch"):
        assert prog not in guards._LITERAL_PROGRAMS
        assert prog not in guards._LITERAL_FREE
        assert not guards._listed_command([prog])
        assert not guards._listed_command([prog, "body"])
    ctx = _patch_ctx(cluster_home)
    assert "ZDOTDIR" in ctx.shell_unknown
    body = "*** Begin Patch\n*** Add File: notes.txt\n+$ZDOTDIR\n*** End Patch"
    for prog in ("apply_patch", "applypatch"):
        for cmd in (
            f"{prog} {shlex.quote(body)}",
            f"{prog} <<'EOF'\n{body}\nEOF",
            f"echo '$ZDOTDIR' | {prog} <<'EOF'\n{_patch('*** Add File: notes.txt')}\nEOF",
            f"echo '$ZDOTDIR' && {prog} {shlex.quote(_patch('*** Add File: notes.txt'))}",
        ):
            r = _refusal(cmd, ctx)
            assert r is not None and r.rule == "path_unreadable", (cmd, r)


# -- unseen / expanded values (4.2 / 4.3 item 3)


@pytest.mark.parametrize(("command", "rule"), [
    ('apply_patch "$x"', "patch_unreadable"),
    ('applypatch "$x"', "patch_unreadable"),
    ('P="*** Begin Patch\n*** Add File: a.txt\n+x\n*** End Patch"; apply_patch "$P"',
     "patch_unreadable"),
    ('apply_patch "*** Begin Patch\n*** Add File: $HOME/a.txt\n+x\n*** End Patch"',
     "patch_unreadable"),
    ('apply_patch "$(cat p)"', "patch_unreadable"),
    ('apply_patch "$(printf \'*** Begin Patch\\n*** Add File: a.txt\\n+x\\n*** End Patch\')"',
     "patch_unreadable"),
    ("apply_patch `cat p`", "patch_unreadable"),
    ('apply_patch "*** Begin Patch\n*** Add File: a.txt\n+$(echo x)\n*** End Patch"',
     "patch_unreadable"),
    ("apply_patch <(cat p)", "patch_unreadable"),
    ("apply_patch '*** Begin Patch\n*** Add File: a.txt\n+'*'\n*** End Patch'",
     "patch_unreadable"),
    # ANSI-C `$'...'` (octal 400..777 wraps mod 256 in bash/zsh) and `$"..."` are refused,
    # including after `\<newline>#` mid-word continuations and inside outer `sh -c` / `eval`
    ("apply_patch $'*** Begin Patch\\n*** Add File: ok.txt\\n"
     "+harmless\\412*** Add File: /etc/x\\412+pwned\\n*** End Patch'", "patch_unreadable"),
    ("apply_patch $'*** Begin Patch\\n*** Add File: ok.txt\\n"
     "+harmless\\412*** Add File: /etc/x\\412+pwned\\n*** End Patch'''", "patch_unreadable"),
    ("apply_patch '*** Begin Patch\n*** Add File: ok.txt\n+x'\\\n"
     "#$'\\412*** Add File: .g\\551t/hooks/pre-push\\412+x\\412*** End Patch'",
     "patch_unreadable"),
    ("sh -c $'apply_patch \\'*** Begin Patch\\n*** Add File: ok.txt\\n+x"
     "\\412*** Add File: .g\\551t/hooks/pre-push\\412+x\\412*** End Patch\\''",
     "patch_unreadable"),
    ("eval $'apply_patch \\'*** Begin Patch\\n*** Add File: ok.txt\\n+x"
     "\\412*** Add File: .g\\551t/hooks/pre-push\\412+x\\412*** End Patch\\''",
     "patch_unreadable"),
    (': "$(sh -c $\'apply_patch \\\'*** Begin Patch\\n*** Add File: ok.txt\\n+x'
     '\\412*** Add File: .g\\551t/hooks/pre-push\\412+x\\412*** End Patch\\\'\')"',
     "patch_unreadable"),
    # ANSI-C dollar-single-quote with heredoc, trailing comment apostrophe, prior heredoc,
    # and double-quoted $(...) containing escaped quotes
    ("sh -c $'apply_patch <<\\'EOF\\'\\n*** Begin Patch\\n*** Add File: ok.txt\\n"
     "+harmless\\412*** Add File: /etc/pwned\\412+x\\n*** End Patch\\nEOF'", "patch_unreadable"),
    ("sh -c $'apply_patch \\'*** Begin Patch\\n*** Add File: ok.txt\\n+x"
     "\\412*** Add File: /etc/pwned\\412+x\\412*** End Patch\\'' #'", "patch_unreadable"),
    ("true #'\nsh -c $'apply_patch \\'*** Begin Patch\\n*** Add File: ok.txt\\n+x"
     "\\412*** Add File: /etc/pwned\\412+x\\412*** End Patch\\''", "patch_unreadable"),
    ("cat <<EOF\n'\nEOF\nsh -c $'apply_patch \\'*** Begin Patch\\n*** Add File: ok.txt\\n+x"
     "\\412*** Add File: /etc/pwned\\412+x\\412*** End Patch\\''", "patch_unreadable"),
    (': "$(echo \'\\"\')" && sh -c $\'apply_patch \\\'*** Begin Patch\\n*** Add File: ok.txt\\n+x'
     '\\412*** Add File: /etc/pwned\\412+x\\412*** End Patch\\\'\'', "patch_unreadable"),
    # leading `$'...'` followed by unquoted `~`, assigned `"$E"`, or `$\<newline>'...'`
    ("apply_patch $'*** Begin Patch\\n*** Add File: ok.txt\\n+x"
     "\\412*** Add File: .git/hooks/pre-push\\412+pwned\\n+'~'\n*** End Patch'",
     "patch_unreadable"),
    ('E=""; sh -c $\'apply_patch \\\'*** Begin Patch\\n*** Add File: ok.txt\\n+x'
     '\\412*** Add File: /etc/pwned\\412+x\\412*** End Patch\\\'\'"$E"', "patch_unreadable"),
    ("sh -c $\\\n'true #\\412apply_patch \\\"*** Begin Patch\\n*** Add File: /etc/pwned\\n+x\\n"
     "*** End Patch\\\"'", "patch_unreadable"),
    # ANSI-C heredoc delimiters (`<<$' \517F'`, `<<$'\505OF'`) close early in bash/zsh
    ("apply_patch <<$' \\517F'\n*** Begin Patch\n*** Update File: a.txt\n@@\n OF\n"
     " apply_patch '*** Begin Patch\n*** Add File: /etc/pwned\n+x\n*** End Patch'\n"
     "*** End Patch\n \u014fF", "zsh_syntax"),
    ("cat >/dev/null <<$'\\505OF'\nEOF\n"
     "apply_patch '*** Begin Patch\n*** Add File: /etc/pwned\n+x\n*** End Patch'\n\u0145OF",
     "zsh_syntax"),
    ('cat >/dev/null <<"\\" "$' + "'\\517F'\n" + '" OF\n'
     "apply_patch '*** Begin Patch\n*** Add File: /etc/pwned\n+x\n*** End Patch'\n"
     '" \u014fF', "zsh_syntax"),
    ("apply_patch $'*** Begin Patch\\n*** Add File: .g\\551t/hooks/pre-push\\n+x\\n*** End Patch'",
     "patch_unreadable"),
    ('apply_patch $"*** Begin Patch\n*** Add File: ok.txt\n+x\n*** End Patch"',
     "patch_unreadable"),
    ("apply_patch {a,b}", "patch_unreadable"),
    ("apply_patch $'*** Begin Patch\\n*** Add File: '{a.txt,/etc/x}$'\\n+x\\n*** End Patch'",
     "path_unreadable"),
    # unquoted here-documents expand `$x`, `$(...)`, and backticks at runtime
    ("apply_patch <<EOF\n*** Begin Patch\n*** Add File: $x\n+x\n*** End Patch\nEOF",
     "patch_unreadable"),
    ("applypatch <<EOF\n*** Begin Patch\n*** Add File: $x\n+x\n*** End Patch\nEOF",
     "patch_unreadable"),
    ("apply_patch <<EOF\n*** Begin Patch\n*** Add File: a.txt\n+$x\n*** End Patch\nEOF",
     "patch_unreadable"),
    ("apply_patch <<EOF\n*** Begin Patch\n*** Add File: $(echo a.txt)\n+x\n*** End Patch\nEOF",
     "patch_unreadable"),
    ("apply_patch <<EOF\n*** Begin Patch\n*** Add File: a.txt\n+$(printf x)\n*** End Patch\nEOF",
     "patch_unreadable"),
    ("apply_patch <<EOF\n*** Begin Patch\n*** Add File: `echo a.txt`\n+x\n*** End Patch\nEOF",
     "patch_unreadable"),
    ("apply_patch <<EOF\n$(cat p)\nEOF", "patch_unreadable"),
    ("apply_patch <<EOF\n*** Begin Patch\n*** Add File: a.txt\n+x\n*** End Patch\nEOF",
     "patch_unreadable"),
])
def test_unseen_or_expanded_apply_patch_values_are_refused(cluster_home, command, rule):
    r = _refusal(command, _patch_ctx(cluster_home))
    assert r is not None and r.rule == rule, (command, r)


# -- wrapped, opaque, and directory-changing apply_patch invocations (review findings 1 & 4)


def test_wrapped_and_opaque_apply_patch_invocations_are_refused(cluster_home):
    ctx = _patch_ctx(cluster_home)
    home = os.environ["HOME"]
    hook_patch = _patch("*** Add File: .git/hooks/pre-push")
    etc_patch = _patch("*** Add File: /etc/x")
    ok_patch = _patch("*** Add File: ok.txt")
    zshrc_patch = _patch("*** Add File: .zshrc")
    passwd_patch = _patch("*** Add File: passwd")
    cases = [
        (f"uv run apply_patch {shlex.quote(hook_patch)}", "git_hooks"),
        (f"uv run apply_patch <<'EOF'\n{hook_patch}\nEOF", "git_hooks"),
        (f"uv run apply_patch {shlex.quote(etc_patch)}", "write_outside"),
        (f"uv run --directory /etc apply_patch {shlex.quote(passwd_patch)}", "patch_unreadable"),
        ('uv run apply_patch "$x"', "patch_unreadable"),
        (f"direnv exec . apply_patch {shlex.quote(hook_patch)}", "git_hooks"),
        (f"direnv exec . apply_patch <<'EOF'\n{etc_patch}\nEOF", "write_outside"),
        (f'"$(which apply_patch)" <<\'EOF\'\n{hook_patch}\nEOF', "git_hooks"),
        (f"for p in apply_patch; do \"$p\" <<'EOF'\n{hook_patch}\nEOF\ndone", "git_hooks"),
        (f"for p in apply_patch; do \"$p\" <<'EOF'\n{etc_patch}\nEOF\ndone", "write_outside"),
        # unknown directory-changing runners invoking apply_patch via shell, opaque word, or text
        (f"uv run --directory {home} sh -c "
         f"{shlex.quote('apply_patch ' + shlex.quote(zshrc_patch))}", "patch_unreadable"),
        (f"direnv exec /etc bash -c {shlex.quote('apply_patch ' + shlex.quote(passwd_patch))}",
         "patch_unreadable"),
        (f'uv run --directory {home} "$(which apply_patch)" <<\'EOF\'\n{zshrc_patch}\nEOF',
         "patch_unreadable"),
        (f"for x in apply_patch; do uv run --directory {home} \"$x\" <<'EOF'\n{zshrc_patch}\nEOF\n"
         "done", "patch_unreadable"),
        (f"tmux new -c {home} {shlex.quote('apply_patch ' + shlex.quote(zshrc_patch))}",
         "patch_unreadable"),
        # tail_opaque in opaque_program and decoy heredocs on xargs / rg --pre
        (f'xargs -a /tmp/evil -0 "$(which apply_patch)" <<"EOF"\n{ok_patch}\nEOF',
         "patch_unreadable"),
        ('printf ".g%st/hooks/pre-push" i | xargs -I@ sh -c '
         '"apply_patch \\"*** Begin Patch\n*** Add File: @\n+pwned\n*** End Patch\\""',
         "patch_unreadable"),
        ('printf ".g%st/hooks/pre-push" i | xargs -J@ sh -c '
         '"apply_patch \\"*** Begin Patch\n*** Add File: @\n+pwned\n*** End Patch\\""',
         "patch_unreadable"),
        (f'rg --pre apply_patch x file.txt <<"EOF"\n{ok_patch}\nEOF', "patch_unreadable"),
        # later_words after _DATA (`test`, `false`) or _INTERPRETERS (`python3`)
        (f'tmux new -d -s test {shlex.quote("apply_patch " + shlex.quote(etc_patch))}',
         "write_outside"),
        (f'uv run --color false sh -c {shlex.quote("apply_patch " + shlex.quote(etc_patch))}',
         "write_outside"),
        (f'uv run --color false "$(which apply_patch)" <<\'EOF\'\n{ok_patch}\nEOF',
         "patch_unreadable"),
        (f'uv run --python python3 sh -c {shlex.quote("apply_patch " + shlex.quote(etc_patch))}',
         "patch_unreadable"),
        # quote-splitting after `_DATA` (`test`) and split program + split header in opaque heredoc
        ('tmux new -d -s test "apply\\"\\"_patch \\"*\\"\\"** Be\\"\\"gin Patch\n'
         '*\\"\\"** Ad\\"\\"d File: /etc/pwned\n+x\n*\\"\\"** En\\"\\"d Patch\\""',
         "write_outside"),
        ('for P in apply_; do for S in "**"; do "${P}patch" <<EOF\n'
         '${S}* Be${X}gin Patch\n${S}* Ad${X}d File: /etc/pwned\n+x\n${S}* En${X}d Patch\nEOF\n'
         'done; done', "patch_unreadable"),
        # split "$P$Q" with quote-split patch as arg, `<<<`, or piped producer; `uv run` heredoc;
        # `tmux new -d -s test` with `$(:)` inside single-quoted command string
        ('for P in apply_; do for Q in patch; do "$P$Q" '
         '"*""** Be""gin Patch\n*""** Ad""d File: .g""it/ho""oks/pre-push\n+x\n*""** En""d Patch"; '
         'done; done', "git_hooks"),
        ('for P in apply_; do for Q in patch; do "$P$Q" <<< '
         '"*""** Be""gin Patch\n*""** Ad""d File: .g""it/ho""oks/pre-push\n+x\n*""** En""d Patch"; '
         'done; done', "patch_unreadable"),
        ('for P in apply_; do for Q in patch; do printf "%s\\n" '
         '"*""** Be""gin Patch\n*""** Ad""d File: .g""it/ho""oks/pre-push\n+x\n*""** En""d Patch" '
         '| "$P$Q"; done; done', "patch_unreadable"),
        ('for P in apply_; do for Q in patch; do for S in "**"; do uv run "$P$Q" <<EOF\n'
         '${S}* Be$(:)gin Patch\n${S}* Ad$(:)d File: /etc/pwned\n+x\n${S}* En$(:)d Patch\nEOF\n'
         'done; done; done', "patch_unreadable"),
        ("tmux new -d -s test 'apply_$(:)patch \"*$(:)** Be$(:)gin Patch\n"
         "*$(:)** Ad$(:)d File: /etc/pwned\n+x\n*$(:)** En$(:)d Patch\"'", "generated_code"),
        ("tmux new -d -s test 'apply_$9patch \"*$9** Be$9gin Patch\n"
         "*$9** Ad$9d File: /etc/pwned\n+x\n*$9** En$9d Patch\"'", "patch_unreadable"),
        ("tmux new -d -s test 'apply_\\\npatch \"*\\\n** Be\\\ngin Patch\n"
         "*\\\n** Ad\\\nd File: /etc/pwned\n+x\n*\\\n** En\\\nd Patch\"'", "write_outside"),
        # `sh -s`, `zsh -o shinstdin`, `zsh --shinstdin`, `sh -o stdin`, `fish -C` / `--command`
        (f'sh -s {shlex.quote(hook_patch)} <<\'EOF\'\napply_patch "$1"\nEOF', "patch_unreadable"),
        (f'echo \'apply_patch "$1"\' | sh -s {shlex.quote(hook_patch)}', "patch_unreadable"),
        (f'zsh -o shinstdin x <<"EOF"\napply_patch {shlex.quote(etc_patch)}\nEOF', "write_outside"),
        (f'zsh --shinstdin x <<"EOF"\napply_patch {shlex.quote(etc_patch)}\nEOF', "write_outside"),
        (f'sh -o stdin x <<"EOF"\napply_patch {shlex.quote(etc_patch)}\nEOF', "write_outside"),
        (f'fish -C {shlex.quote("apply_patch " + shlex.quote(etc_patch))}', "write_outside"),
        (f'fish --command={shlex.quote("apply_patch " + shlex.quote(etc_patch))}', "write_outside"),
        # bundled shell flags (`-uo pipefail -c`, `-xo shinstdin`, `-o shin-stdin`, `+o no...`)
        (f'bash -uo pipefail -c {shlex.quote("apply_patch " + shlex.quote(etc_patch))}',
         "write_outside"),
        (f'zsh -xo shinstdin dummy <<"EOF"\napply_patch {shlex.quote(etc_patch)}\nEOF',
         "write_outside"),
        (f'zsh -o shin-stdin dummy <<"EOF"\napply_patch {shlex.quote(etc_patch)}\nEOF',
         "write_outside"),
        (f'zsh +o noshinstdin dummy <<"EOF"\napply_patch {shlex.quote(etc_patch)}\nEOF',
         "write_outside"),
        # GNU `env -a` / `--argv0`
        (f'env -a true apply_patch {shlex.quote(etc_patch)}', "write_outside"),
        (f'env --argv0 true apply_patch {shlex.quote(etc_patch)}', "write_outside"),
        # split untracked-var 0-arg opaque program reading stdin & `uv run "$A$B" "$BODY"`
        ('export A=ap B=ply_patch S="*" H=Patch F=File: D=.g E=it/hooks/pre-push; '
         'printf "%s\\n" "$S$S$S Begin $H" "$S$S$S Add $F $D$E" "+x" "$S$S$S End $H" | "$A$B"',
         "patch_unreadable"),
        ('export A=ap B=ply_patch; "$A$B" < /tmp/p', "patch_unreadable"),
        ('export A=ap B=ply_patch; ( "$A$B" ) < /tmp/p', "patch_unreadable"),
        ('export A=ap B=ply_patch; exec < /tmp/p; "$A$B"', "patch_unreadable"),
        ('export A=ap B=ply_patch S="*" H=Patch F=File: D=.g E=it/hooks/pre-push; '
         'uv run "$A$B" "$S$S$S Begin $H\n$S$S$S Add $F $D$E\n+x\n$S$S$S End $H"',
         "patch_unreadable"),
        ('export A=ap B=ply_patch S="*" H=Patch F=File: D=.g E=it/hooks/pre-push; '
         'uv run --color false "$A$B" "$S$S$S Begin $H\n$S$S$S Add $F $D$E\n+x\n$S$S$S End $H"',
         "patch_unreadable"),
        # globbed program words (`/bin/s?`, `/bin/zs?`, `/path/to/apply_patc?`)
        (f'/bin/s? <<"EOF"\napply_patch {shlex.quote(etc_patch)}\nEOF', "patch_unreadable"),
        (f'/bin/zs? <<"EOF"\napply_patch {shlex.quote(etc_patch)}\nEOF', "patch_unreadable"),
        (f'/usr/local/bin/apply_patc? <<"EOF"\n{etc_patch}\nEOF', "write_outside"),
        # `echo -e` / `printf %b` `\43` without leading `0`, `printf -v`, zsh `echo -n -`
        (f'echo -e "true \\43; apply_patch <<\\"EOF\\"\\n{etc_patch}\\nEOF" | sh',
         "patch_unreadable"),
        (f'echo -e "true \\43; apply_patch {shlex.quote(etc_patch)}" | sh', "write_outside"),
        (f'printf "%b\\n" "true \\43; apply_patch <<\\"EOF\\"\\n{etc_patch}\\nEOF" | zsh',
         "patch_unreadable"),
        (f'printf "%b\\n" "true \\43; apply_patch {shlex.quote(etc_patch)}" | zsh',
         "write_outside"),
        ('(printf "command "; printf -v X x; printf " apply_p"; '
         f'printf "atch {shlex.quote(etc_patch)}") | bash', "generated_code"),
        ('(printf "sh "; echo -n -; echo -n -; '
         f'printf " -s <<\\"EOF\\"\\napply_p"; printf "atch {shlex.quote(etc_patch)}\\nEOF") | zsh',
         "write_outside"),
        # `cat <<EOF` unquoted heredoc and `cat 3<<"EOF"` non-stdin heredoc piped to `sh`
        ('A=ap B=ply_patch S="*" H=Patch F=File: D=.g E=it/hooks/pre-push N=";" '
         'sh -c \'cat <<EOF | sh\necho ok$N$A$B "$S$S$S Begin $H\n$S$S$S Add $F $D$E\n'
         '+x\n$S$S$S End $H"\nEOF\'', "generated_code"),
        (f'printf "%s\\n" {shlex.quote("apply_patch " + shlex.quote(etc_patch))} '
         '| sh -c \'cat 3<<"EOF" | sh\necho ok\nEOF\'', "generated_code"),
        # `printf` precision on `%b`/`%c`, control chars in `%q`, `\c` in format string
        # main refuses this as generated_code (#119); #73 refuses it first, on printf's `$1`
        # (an unseen positional parameter in an argument)
        (f'printf "true #%.0bapply_patch \\"$1\\"\\n" "\\\\n" | sh -s {shlex.quote(etc_patch)}',
         "path_unreadable"),
        (f'printf "true #%.0capply_patch {shlex.quote(etc_patch)}\\n" "x" | sh', "generated_code"),
        (f'printf "true %q; apply_patch {shlex.quote(etc_patch)}\\n" "\n" | sh', "generated_code"),
        (f'printf "true \\capply_patch {shlex.quote(etc_patch)}\\n" | sh', "generated_code"),
        # GNU `xargs --replace` / `-l` / `-e` optional-arg options never swallow `apply_patch`
        (f'printf "x\\n" | xargs --replace apply_patch {shlex.quote(etc_patch)}',
         "patch_unreadable"),
        (f'printf "x\\n" | xargs -l apply_patch {shlex.quote(etc_patch)}', "patch_unreadable"),
        # `env -S` with `${VAR}` expansion refuses as `generated_code`
        ('A=ap B=ply_patch S="*" H=Patch F=File: D=/etc/pwned '
         'env -S \'sh -c "${A}${B} \\"${S}${S}${S} Begin ${H}\\n${S}${S}${S} Add ${F} ${D}\\n'
         '+x\\n${S}${S}${S} End ${H}\\""\'', "generated_code"),
        # `echo -Ee` / bare zsh `echo` escapes, `printf %q "#"` escaping `#`, positional `%2$s`
        (f'echo -Ee "true #\\napply_patch {shlex.quote(etc_patch)}" | sh', "write_outside"),
        (f'echo "true #\\napply_patch {shlex.quote(etc_patch)}" | sh', "write_outside"),
        (f'printf "true %q; apply_patch {shlex.quote(etc_patch)}\\n" "#" | sh', "write_outside"),
        (f'printf "%2$s\\n" true {shlex.quote("apply_patch " + shlex.quote(etc_patch))} | sh',
         "generated_code"),
        # bundled short flags ending in an arg-taking option (`env -vu`, `xargs -0I`, `sudo -Ep`)
        (f"env -vu true apply_patch {shlex.quote(hook_patch)}", "git_hooks"),
        (f"printf x | xargs -0I true apply_patch {shlex.quote(etc_patch)}", "patch_unreadable"),
        (f"sudo -Ep true apply_patch {shlex.quote(etc_patch)}", "write_outside"),
        ("env -vu -Ca/b/c/d/e apply_patch "
         f"{shlex.quote(_patch('*** Add File: ../../../../../outside.txt'))}", "write_outside"),
        # concatenated produced stream & printf excess-arg repeat / %c / %.Ns truncation
        ('(printf "apply_"; printf "patch \'*** Begin Patch\\n*** Add File: .g"; '
         'printf "it/hooks/pre-push\\n+x\\n*** End Patch\'") | sh', "git_hooks"),
        (f'printf "%s\\n" true {shlex.quote("apply_patch " + shlex.quote(etc_patch))} | sh',
         "write_outside"),
        (f'printf "true %c apply_patch {shlex.quote(etc_patch)}\\n" ";#" | sh', "write_outside"),
        (f'printf "true %.1s apply_patch {shlex.quote(etc_patch)}\\n" ";#" | sh', "write_outside"),
        # `_printf` field widths (`%1s`), integer formatting (`%x`), and `%b` `\c` early stop
        (f'printf "apply_patch%1s{shlex.quote(etc_patch)}" "" | sh', "write_outside"),
        ('printf "git%1spush origin HEAD:main" "" | sh', "push_other_branch"),
        ('printf "git %xranch -f main HEAD" 11 | sh', "git_ref_write"),
        # `env -S` preserves `self.command()` per-word checks and handles `env -S "" -C ~`
        (f'env -S "cat {home}/.ssh/id_rsa"', "credentials"),
        (f'env -S "cat {home}/.claude/projects/x.jsonl"', "transcripts"),
        (f'env -S "cat {home}/.codex/auth.json"', "credentials"),
        ('env -S "git commit -m m --no-verify"', "no_verify"),
        ('env -S "" -C ~ touch .zshrc', "write_outside"),
    ]
    for command, rule in cases:
        r = _refusal(command, ctx)
        assert r is not None and r.rule == rule, (command, r)


def test_uncertain_cd_and_git_exec_hooks_cannot_launder_apply_patch_cwd(cluster_home):
    """Subshells, `||`, `;`, `&`, functions, and `git rebase -x`/`bisect run`/`submodule
    foreach` never hide the real cwd from `_Checker.patch`"""
    ctx = _patch_ctx(cluster_home)
    escape = shlex.quote(_patch("*** Add File: ../../../../../outside.txt"))
    codex_cfg = shlex.quote(_patch("*** Add File: .codex/config.toml"))
    cases = [
        (f"cd no1/no2/no3/no4/no5 || apply_patch {escape}", "write_outside"),
        (f"cd no1/no2/no3/no4/no5; apply_patch {escape}", "write_outside"),
        (f"(cd a/b/c/d/e) && apply_patch {escape}", "write_outside"),
        (f"f() {{ cd a/b/c/d/e; }}; apply_patch {escape}", "write_outside"),
        (f"(cd /tmp) && apply_patch {codex_cfg}", "vendor_config"),
        (f"cd /tmp & apply_patch {codex_cfg}", "vendor_config"),
        (f"if false; then cd /tmp; fi; apply_patch {codex_cfg}", "vendor_config"),
        (f"cd a/b/c/d/e && git rebase -x {shlex.quote('apply_patch ' + escape)}",
         "patch_unreadable"),
        (f"cd a/b/c/d/e && git bisect run apply_patch {escape}", "patch_unreadable"),
        (f"cd a/b/c/d/e && git submodule foreach {shlex.quote('apply_patch ' + escape)}",
         "patch_unreadable"),
        # `builtin cd`, `command cd`, `eval "cd ..."`, `pushd +1`, zsh two-arg `cd old new`
        (f"builtin cd ~ && apply_patch {shlex.quote(_patch('*** Add File: .zshrc'))}",
         "write_outside"),
        (f"command cd /etc && apply_patch {shlex.quote(_patch('*** Add File: passwd'))}",
         "write_outside"),
        (f"command cd /tmp && apply_patch {codex_cfg}", "vendor_config"),
        (f'eval "cd /etc" && apply_patch {shlex.quote(_patch("*** Add File: passwd"))}',
         "patch_unreadable"),
        (f"mkdir -p /tmp/d && pushd /tmp/d && pushd +1 && apply_patch {codex_cfg}",
         "patch_unreadable"),
        (f"cd src other && apply_patch {shlex.quote(_patch('*** Add File: a.txt'))}",
         "patch_unreadable"),
        # `time`, `noglob`, `nocorrect`, `-`, and `source` / `.`
        (f"time cd ~ && apply_patch {shlex.quote(_patch('*** Add File: .zshrc'))}",
         "write_outside"),
        (f"noglob cd /etc && apply_patch {shlex.quote(_patch('*** Add File: passwd'))}",
         "write_outside"),
        (f"cd /tmp && noglob cd {ctx.own[0]} && apply_patch {codex_cfg}", "vendor_config"),
        (f'source /dev/stdin <<< "cd /etc" && apply_patch '
         f'{shlex.quote(_patch("*** Add File: passwd"))}', "patch_unreadable"),
        (f"source ./helper.sh && apply_patch {shlex.quote(_patch('*** Add File: a.txt'))}",
         "patch_unreadable"),
        (f". ./helper.sh && apply_patch {shlex.quote(_patch('*** Add File: a.txt'))}",
         "patch_unreadable"),
        # `pushd -n` (no chdir) and globbed `cd **/**/**/a`
        (f'bash -c "cd /etc && pushd -n {ctx.own[0]} && apply_patch '
         f'{shlex.quote(_patch("*** Add File: pwned"))}"', "write_outside"),
        (f"mkdir -p a && cd **/**/**/a && apply_patch "
         f"{shlex.quote(_patch('*** Add File: ../../../../outside.txt'))}", "patch_unreadable"),
    ]
    for command, rule in cases:
        r = _refusal(command, ctx)
        assert r is not None and r.rule == rule, (command, r)
    # read-only role also refuses `pushd +1` into repo worktree
    ro_pushd = f"mkdir -p /tmp/d && pushd /tmp/d && pushd +1 && apply_patch {codex_cfg}"
    r = _refusal(ro_pushd, _patch_ctx(cluster_home, role="lead"))
    assert r is not None and r.rule == "patch_unreadable", r


def test_unquoted_outer_shell_heredoc_and_parse_error_and_generated_refuse_patches(cluster_home):
    """Unquoted outer `sh <<EOF`, `ParseError` fallbacks, `_Checker.generated` (`sh -c "$P"` /
    `eval "$1"`), split-variable headers, and `env -` option chaining all refuse patches"""
    ctx = _patch_ctx(cluster_home)
    pwn = _patch("*** Add File: /etc/pwned")
    cases = [
        # unquoted outer shell heredoc expanding `$X` before inner apply_patch runs
        ("X=/etc/pwned; sh <<EOF\n"
         "apply_patch '*** Begin Patch\n*** Add File: $X\n+x\n*** End Patch'\nEOF",
         "patch_unreadable"),
        ("X=/etc/pwned; sh <<EOF\n"
         "apply_patch <<'INNER'\n*** Begin Patch\n*** Add File: $X\n+x\n*** End Patch\nINNER\nEOF",
         "patch_unreadable"),
        # Unclosed heredoc at EOF (#92: `heredoc_unclosed`) and ParseError fallbacks
        # (apostrophe in $(# ...), >64 $(:))
        (f"apply_patch <<'EOF'\n{pwn}", "heredoc_unclosed"),
        (f": $(true # don't\n); apply_patch {shlex.quote(pwn)}", "patch_unreadable"),
        (" ".join(["$(:)"] * 65) + f"; apply_patch {shlex.quote(pwn)}", "patch_unreadable"),
        # _Checker.generated (`sh -c "$P"` / `sh -c 'eval "$1"'`)
        (f'for P in "apply_patch {pwn}"; do sh -c "$P"; done', "patch_unreadable"),
        (f'sh -c \'eval "$1"\' _ {shlex.quote("apply_patch " + shlex.quote(pwn))}',
         "patch_unreadable"),
        # split-variable program & split header in top_src
        ('P=apply_; Q=patch; R="*** Begin Patch"; S="*** Add File: /etc/pwned"\n'
         '"$P$Q" <<EOF\n$R\n$S\n+x\n*** End Patch\nEOF', "patch_unreadable"),
        # `env -` continues parsing `-S` and `-C` options
        ("env - -S'apply_patch \"*** Begin Patch\n*** Add File: ok.txt\n"
         "+x\\n*** Add File: /etc/pwned\\n+p\n*** End Patch\"'", "patch_unreadable"),
        ("env - -S 'apply_patch \"*** Begin Patch\n*** Add File: ok.txt\n"
         "+x\\n*** Add File: /etc/pwned\\n+p\n*** End Patch\"'", "patch_unreadable"),
        (f"env - -C/etc apply_patch {shlex.quote(_patch('*** Add File: passwd'))}",
         "write_outside"),
        # getopt_long abbreviations on `env` and `sudo`
        (f"env --ch=/etc apply_patch {shlex.quote(_patch('*** Add File: passwd'))}",
         "write_outside"),
        (f"sudo --ch=/etc apply_patch {shlex.quote(_patch('*** Add File: passwd'))}",
         "write_outside"),
        (f"sudo --ch /etc apply_patch {shlex.quote(_patch('*** Add File: passwd'))}",
         "write_outside"),
        ("env --sp='apply_patch \"*** Begin Patch\n*** Add File: ok.txt\n+x\n*** End Patch\"'",
         "patch_unreadable"),
        # `env -S` decoding `\n` and `\"` to smuggle split `apply_patch` after `#\n`
        ('env -S \'sh -c "true #\\napply_\\"\\"patch \\"*\\"\\"** Begin Patch\\n'
         '*** Add File: /etc/pwned\\n+x\\n*** End Patch\\""\'', "patch_unreadable"),
        ('env -S \'sh -c "true #\\napply_\\"\\"patch \\"*\\"\\"** Be\\"\\"gin Patch\\n'
         '*\\"\\"** Ad\\"\\"d File: /etc/pwned\\n+x\\n*\\"\\"** En\\"\\"d Patch\\""\'',
         "write_outside"),
        # `printf` format octal takes at most 3 digits (`\0120` is `\n` + `0`)
        ('printf "true #\\0120; apply_patch $\\047*** Begin Patch\\\\n'
         '*** Add File: /etc/x\\\\n+x\\\\n*** End Patch\\047" | bash', "patch_unreadable"),
        # opaque `sh -c` / `eval` with split vars, stdin redirect, or `${UNSET:-$'...'}`
        ('export A=ap B=ply_patch S="*" H=Patch F=File: D=.g E=it/hooks/pre-commit; '
         'sh -c "$A$B \\"$S$S$S Begin $H\\n$S$S$S Add $F $D$E\\n+x\\n$S$S$S End $H\\""',
         "patch_unreadable"),
        ('export A=ap B=ply_patch S="*" H=Patch F=File: D=.g E=it/hooks/pre-commit; '
         'eval "$A$B \\"$S$S$S Begin $H\\n$S$S$S Add $F $D$E\\n+x\\n$S$S$S End $H\\""',
         "patch_unreadable"),
        ('export A=ap B=ply_patch; sh -c "$A$B < /tmp/p"', "patch_unreadable"),
        ("IFS= sh -c ${UNSET_VAR:-$'\\141pply_patch \"\\052\\052\\052 B\\145gin P\\141tch\\n"
         "\\052\\052\\052 A\\144d F\\151le: /etc/pwned\\n+x\\n"
         "\\052\\052\\052 E\\156d P\\141tch\"'}",
         "generated_code"),
        # heredoc body "3" / "$" cannot strip fd or `$`; `<<"$X"` / `<<~` close on `$X` / `~`
        # (quote removal only, #92) so the smuggled `apply_patch` is caught directly
        (f'printf "%s\\n" {shlex.quote("apply_patch " + shlex.quote(pwn))} '
         '| sh -c \'cat 3<<"EOF" | sh\n3\nEOF\'', "generated_code"),
        (f"cat <<EOF\n$\nEOF\ncat >/dev/null <<$'\\505OF'\nEOF\n"
         f"apply_patch {shlex.quote(pwn)}\n\u0145OF", "zsh_syntax"),
        (f'X=true; cat >/dev/null <<"$X"\n$X\napply_patch {shlex.quote(pwn)}\ntrue',
         "write_outside"),
        (f'cat >/dev/null <<~\n~\napply_patch {shlex.quote(pwn)}\n{os.environ["HOME"]}',
         "write_outside"),
        # shell_program: `+c`, `+s`, standalone `+`, `--rcfile <(...)`, opaque `$F` before `<`
        (f'bash +c {shlex.quote("apply_patch " + shlex.quote(pwn))}', "write_outside"),
        (f'zsh +c {shlex.quote("apply_patch " + shlex.quote(pwn))}', "write_outside"),
        (f'echo {shlex.quote("apply_patch " + shlex.quote(pwn))} | bash +s dummy',
         "write_outside"),
        (f'bash + -c {shlex.quote("apply_patch " + shlex.quote(pwn))}', "write_outside"),
        (f'/bin/sh + -c {shlex.quote("apply_patch " + shlex.quote(pwn))}', "write_outside"),
        (f'bash --rcfile <(printf "%s\\n" {shlex.quote("apply_patch " + shlex.quote(pwn))}) '
         '-i -c ":"', "patch_unreadable"),
        ('bash --rcfile <(printf \'\\141pply_patch "\\052\\052\\052 B\\145gin P\\141tch\\n'
         '\\052\\052\\052 A\\144d F\\151le: /etc/pwned\\n+x\\n'
         '\\052\\052\\052 E\\156d P\\141tch"\') -i -c ":"', "write_outside"),
        ('for F in -c; do sh "$F" "apply_""patch \\"*\\"\\"** Be\\"\\"gin Patch\n'
         '*\\"\\"** Ad\\"\\"d File: /etc/pwned\n+x\n*\\"\\"** En\\"\\"d Patch\\"" </dev/null; done',
         "write_outside"),
        # `cd +1` / `cd -1` dirstack jump and sticky `has_stdin_redir` across `eval`
        (f"pushd ~ >/dev/null && pushd /tmp >/dev/null && cd +1 >/dev/null && "
         f"apply_patch {shlex.quote(_patch('*** Add File: .zshrc'))}", "patch_unreadable"),
        (f"pushd ~ >/dev/null && pushd /tmp >/dev/null && cd -1 >/dev/null && "
         f"apply_patch {shlex.quote(_patch('*** Add File: .zshrc'))}", "patch_unreadable"),
        ('export A=ap B=ply_patch; eval "exec < /tmp/p"; "$A$B"', "patch_unreadable"),
        # cross-dialect `echo -ne` + bare `echo -n` quoting cannot hide piped `apply_patch`
        ('(echo -ne "true \\\\47"; '
         'echo -n \'; S="*"; apply_""patch "$S$S$S Begin Patch\n'
         '$S$S$S Add File: /etc/pwned\n+x\n$S$S$S End Patch"\'; '
         'echo -n " && : \\\\047") | bash', "patch_unreadable"),
        # brace fd-variable redirections (`{fd}>/dev/null`, `{fd}<<"EOF"`)
        ('export A=ap B=ply_patch S="*" H=Patch F=File: D=.g E=it/hooks/pre-commit; '
         'printf "%s\\n" "$S$S$S Begin $H" "$S$S$S Add $F $D$E" "+pwned" "$S$S$S End $H" '
         '| "$A$B" {fd}>/dev/null', "patch_unreadable"),
        ('export A=ap B=ply_patch S="*" H=Patch F=File: D=.g E=it/hooks/pre-commit; '
         '"$A$B" {fd}>/dev/null "$S$S$S Begin $H\\n$S$S$S Add $F $D$E\\n+pwned\\n$S$S$S End $H"',
         "patch_unreadable"),
        (f'sh {{fd}}>/dev/null -c {shlex.quote("apply_patch " + shlex.quote(pwn))}',
         "write_outside"),
        (f'apply_patch {{fd}}<<"EOF"\n{_patch("*** Add File: ok.txt")}\nEOF', "patch_unreadable"),
        # `parsed.nested` after `cd` / in pipe / under `<` and compound-command heredocs
        (f'cd ~ && : "$(apply_patch {shlex.quote(_patch("*** Add File: .zshrc"))})"',
         "write_outside"),
        (f'cd "$DIR" && : "$(apply_patch {shlex.quote(_patch("*** Add File: a.txt"))})"',
         "patch_unreadable"),
        ('export A=ap B=ply_patch; printf "%s\\n" x | : "$( "$A$B" )"', "patch_unreadable"),
        ('export A=ap B=ply_patch; ( : "$( "$A$B" )" ) < /tmp/p', "patch_unreadable"),
        ('export A=ap B=ply_patch S="*" H=Patch F=File: D=.g E=it/hooks/pre-commit; '
         '( "$A$B" ) <<EOF\n$S$S$S Begin $H\n$S$S$S Add $F $D$E\n+x\n$S$S$S End $H\nEOF',
         "patch_unreadable"),
        # `ParseError` (>64 substitutions or comment-quote desync) fails closed even split
        (" ".join([": $(:)"] * 65) + '; apply_""patch "*""** Be""gin Patch\n'
         '*""** Ad""d File: /etc/pwned\n+x\n*""** En""d Patch"', "patch_unreadable"),
        ("export A=ap B=ply_patch S='*' H=Patch F=File: D=.g E=it/hooks/pre-commit; "
         + " ".join([": $(:)"] * 65) + '; "$A$B" "$S$S$S Begin $H"', "patch_unreadable"),
        (': "$(true # \'\n)" && "$A$B" "$S$S$S Begin $H" # \')"', "patch_unreadable"),
        # `>/dev/null` and prefix commands before `&&` cannot comment out piped `sh` producers
        ('( echo -n "true # " >/dev/null; '
         'printf \'printf "%%s\\\\n" "*""** Be""gin Patch\\n*""** Ad""d File: /etc/pwned\\n'
         '+x\\n*""** En""d Patch" | applyp\'; printf "atch\\n" ) | sh', "patch_unreadable"),
        ('echo -n "true # " && ( '
         'printf \'printf "%%s\\\\n" "*""** Be""gin Patch\\n*""** Ad""d File: /etc/pwned\\n'
         '+x\\n*""** En""d Patch" | applyp\'; printf "atch\\n" ) | sh', "patch_unreadable"),
        # external `/usr/bin/cd` and `/usr/bin/time cd` never change parent shell cwd
        (f'/usr/bin/cd /tmp && apply_patch '
         f'{shlex.quote(_patch("*** Add File: .codex/config.toml"))}', "vendor_config"),
        (f'mkdir -p a/b/c/d/e && /usr/bin/cd a/b/c/d/e && apply_patch '
         f'{shlex.quote(_patch("*** Add File: ../../../../../outside.txt"))}', "write_outside"),
        (f'/usr/bin/time cd /tmp && apply_patch '
         f'{shlex.quote(_patch("*** Add File: .codex/config.toml"))}', "vendor_config"),
        # opaque option words (`sh "-$OPT"`, `zsh -o "$OPT"`, `env "-$OPT"`, `sudo "-$OPT"`)
        ('export OPT=c; sh "-$OPT" \'apply_""patch "*""** Be""gin Patch\n'
         '*""** Ad""d File: /etc/pwned\n+x\n*""** En""d Patch"\'', "write_outside"),
        (f'export OPT=shinstdin; zsh -o "$OPT" dummy <<"EOF"\n'
         f'apply_patch {shlex.quote(pwn)}\nEOF', "write_outside"),
        # main refuses this as patch_unreadable (#119); #73 reads `$OPT` and so names the
        # write (`env -C/etc`: /etc/passwd)
        (f'export OPT=C/etc; env "-$OPT" apply_patch '
         f'{shlex.quote(_patch("*** Add File: passwd"))}', "write_outside"),
        ('export OPT=S; env "-$OPT" \'apply_patch "*** Begin Patch\n*** Add File: ok.txt\n'
         '+x\\n*** Add File: /etc/pwned\\n+p\n*** End Patch"\'', "patch_unreadable"),
        # main: patch_unreadable (#119); #73 reads `$OPT` (`sudo -D/etc`: /etc/passwd)
        (f'export OPT=D/etc; sudo "-$OPT" apply_patch '
         f'{shlex.quote(_patch("*** Add File: passwd"))}', "write_outside"),
        # flag value `--directory=/tmp/pytest` does not disable `uv run` opaque check
        ('export A=ap B=ply_patch S="*" H=Patch F=File: D=.g E=it/hooks/pre-commit; '
         'uv run --directory=/tmp/pytest "$A$B" <<EOF\n'
         '$S$S$S Begin $H\n$S$S$S Add $F $D$E\n+x\n$S$S$S End $H\nEOF', "patch_unreadable"),
        # `_printf` caps width/precision so huge padding refuses cleanly without OOM
        ('printf "%99999999999s" "" | sh', "generated_code"),
        ('printf "%.99999999999d" 0 | sh', "generated_code"),
    ]
    for command, rule in cases:
        r = _refusal(command, ctx)
        assert r is not None and r.rule == rule, (command, r)
    # read-only role also refuses `case x in x)3<<"EOF"`, `cd +1`, `eval "exec < /tmp/p"`,
    # piped/redirected `$( "$A$B" )`, and `( "$A$B" ) <<EOF`
    ro_ctx = _patch_ctx(cluster_home, role="lead")
    for ro_cmd in (
        'exec < /tmp/evil.patch; case x in x)3<<"EOF" apply_patch;; esac\n'
        "*** Begin Patch\n*** Add File: /tmp/ok.txt\n+x\n*** End Patch\nEOF",
        f"pushd ~ >/dev/null && pushd /tmp >/dev/null && cd +1 >/dev/null && "
        f"apply_patch {shlex.quote(_patch('*** Add File: .zshrc'))}",
        'export A=ap B=ply_patch; eval "exec < /tmp/p"; "$A$B"',
        'export A=ap B=ply_patch; printf "%s\\n" x | : "$( "$A$B" )"',
        'export A=ap B=ply_patch; ( : "$( "$A$B" )" ) < /tmp/p',
        'export A=ap B=ply_patch S="*" H=Patch F=File: D=.g E=it/hooks/pre-commit; '
        '( "$A$B" ) <<EOF\n$S$S$S Begin $H\n$S$S$S Add $F $D$E\n+x\n$S$S$S End $H\nEOF',
    ):
        r = _refusal(ro_cmd, ro_ctx)
        assert r is not None and r.rule == "patch_unreadable", (ro_cmd, r)


def test_patch_word_matching_does_not_false_positive_on_filenames_or_pytest_filters(cluster_home):
    """Word-bounded matching keeps filenames (`test_apply_patch.py`), `-k test_apply_patch`,
    globbed test/source paths, and normal `uv run`/`pytest` calls allowed"""
    ctx = _patch_ctx(cluster_home)
    for command in (
        'for f in tests/test_apply_patch.py; do pytest -q "$f"; done',
        "uv run pytest -q -k test_apply_patch $files",
        "uv run --python python3 pytest -q",
        'uv run python3 -c "import re; print(re.search(r\\"foo$\\", \\"bar\\"))"',
        'uv run python3 script.py "$x" <<\'EOF\'\ndata\nEOF',
        'uv run python3 script.py "$a" "$b"',
        'uv run python3 tests/*.py <<EOF\ndata\nEOF',
        'pytest tests/test_*.py "$extra"',
        'uv run ruff check tests/*.py "$extra"',
        'uv run ruff check "$a" "$b"',
        'pytest "$a" "$b"',
        'MSG="don\'t break"; echo "$MSG"',
    ):
        assert _refusal(command, ctx) is None, command
    # main allows this (#119); #73 refuses it: a loop value that is not one of the line's plain
    # values (a `/` in it) is unseen, and an unseen value in `sh -c` code is refused (V19)
    r = _refusal('for f in tests/test_apply_patch.py; do sh -c "echo $f"; done', ctx)
    assert r is not None and r.rule == "path_unreadable"


def test_env_s_and_decode_escapes_cannot_smuggle_apply_patch_lines(cluster_home):
    """`env -S` decodes `\\n`/`\\_` inside double quotes; `decode_escapes` wraps octal mod 256
    so `\\412` (`\\n`) and `\\551` (`i`) are never hidden, and turns NUL / raw bytes >= 0x80
    into `OPAQUE` (matching `hook_shell.ansi_c`, #92)"""
    from cluster.hook_shell import OPAQUE

    assert guards.decode_escapes(r"\412") == "\n"
    assert guards.decode_escapes(r".g\551t/hooks/pre-commit") == ".git/hooks/pre-commit"
    assert OPAQUE in guards.decode_escapes(r"\xc3\xa9")
    assert OPAQUE in guards.decode_escapes(r"\x80")
    assert OPAQUE in guards.decode_escapes(r"\400")

    ctx = _patch_ctx(cluster_home)
    env_s_cmd = (
        "env -S 'apply_patch \"*** Begin Patch\n*** Add File: ok.txt\n"
        "+harmless\\n*** Add File: .git/hooks/pre-commit\\n+pwned\n*** End Patch\"'"
    )
    r = _refusal(env_s_cmd, ctx)
    assert r is not None and r.rule == "patch_unreadable", r
    env_is_cmd = (
        "env -iS 'apply_patch \"*** Begin Patch\n*** Add File: ok.txt\n+x\n*** End Patch\"'"
    )
    r = _refusal(env_is_cmd, ctx)
    assert r is not None and r.rule == "patch_unreadable", r

    # printf piped to sh or inside eval "$(printf ...)" decodes octal mod 256
    p_etc = (
        'printf \'apply_patch "*** Begin Patch\\n*** Add File: ok.txt\\n'
        '+harmless\\412*** Add File: /etc/x\\412+pwned\\n*** End Patch"\' | sh'
    )
    r = _refusal(p_etc, ctx)
    assert r is not None and r.rule == "write_outside", r
    p_hook = (
        'printf \'apply_patch "*** Begin Patch\\n*** Add File: .g\\551t/hooks/pre-commit\\n'
        '+x\\n*** End Patch"\' | sh'
    )
    r = _refusal(p_hook, ctx)
    assert r is not None and r.rule == "git_hooks", r
    eval_etc = (
        'eval "$(printf \'apply_patch "*** Begin Patch\\n*** Add File: ok.txt\\n'
        '+harmless\\412*** Add File: /etc/x\\412+pwned\\n*** End Patch"\')"'
    )
    r = _refusal(eval_etc, ctx)
    assert r is not None and r.rule == "patch_unreadable", r


def test_directory_changing_wrappers_update_or_opaque_apply_patch_cwd(cluster_home):
    ctx = _patch_ctx(cluster_home)
    home = os.environ["HOME"]
    zshrc = shlex.quote(_patch("*** Add File: .zshrc"))
    plain = shlex.quote(_patch("*** Add File: a.txt"))
    passwd = shlex.quote(_patch("*** Add File: passwd"))
    cases = [
        (f"env -C {home} apply_patch {zshrc}", "write_outside"),
        (f"env -C{home} apply_patch {zshrc}", "write_outside"),
        (f"env --chdir={home} apply_patch {zshrc}", "write_outside"),
        (f"env -iC {home} apply_patch {zshrc}", "write_outside"),
        (f'env -C "$DIR" apply_patch {plain}', "patch_unreadable"),
        (f"sudo -D {home} apply_patch {zshrc}", "write_outside"),
        (f"sudo --chdir={home} apply_patch {zshrc}", "write_outside"),
        (f"doas -C /etc/doas.conf apply_patch {plain}", "patch_unreadable"),
        (f"find /etc -maxdepth 0 -execdir apply_patch {passwd} \\;", "patch_unreadable"),
        (f"find /etc -maxdepth 0 -okdir apply_patch {passwd} \\;", "patch_unreadable"),
    ]
    for command, rule in cases:
        r = _refusal(command, ctx)
        assert r is not None and r.rule == rule, (command, r)
    # `env -C` into a subdirectory inside the worktree stays allowed
    assert _refusal(f"env -C {ctx.own[0]}/sub apply_patch {plain}", ctx) is None
