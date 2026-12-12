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
    lit = "*** Begin Patch\n*** Add File: notes.txt\n+$x is literal\n*** End Patch"
    for delim in ("'EOF'", '"EOF"', r"\EOF"):
        assert _refusal(f"apply_patch <<{delim}\n{lit}\nEOF", ctx) is None, delim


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
    ("apply_patch $'*** Begin Patch\\n*** Add File: a.txt\\n+'*$'\n*** End Patch'",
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
