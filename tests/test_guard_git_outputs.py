"""Guard git write-target options (issue #173 Section B): `--output`, `format-patch -o` /
`--output-directory`, and `archive -o` judged through the same write-target path rules as a
redirection, across claude, agy, and codex"""

from pathlib import Path

import pytest
from test_guard_tightenings import CID, TID, World

from cluster import guards

VENDORS = ["claude", "agy", "codex"]


@pytest.fixture
def w(tmp_path: Path) -> World:
    guards._place_realpath.cache_clear()
    guards._read_physical_rule.cache_clear()
    world = World(tmp_path)
    (world.wt / ".git" / "hooks").mkdir(parents=True)
    return world


def _set_role(w: World, role: str) -> str:
    w.env["CLUSTER_ROLE"] = role
    if role in ("worker", "integrator"):
        w.env["CLUSTER_BRANCH"] = f"work/{CID}/{TID}"
        return str(w.wt)
    w.env["CLUSTER_BRANCH"] = f"cluster/{CID}"
    return str(w.ch / "clusters" / CID / "clone")


# -- Section B: git output options targeting .git/hooks and other guarded paths

HOOK_WRITE_COMMANDS = [
    "git log --output=.git/hooks/pre-commit -1",
    "git log --output .git/hooks/pre-commit -1",
    "git show --output=.git/hooks/pre-commit HEAD",
    "git show --output .git/hooks/pre-commit HEAD",
    "git diff --output=.git/hooks/pre-commit HEAD~1",
    "git diff --output .git/hooks/pre-commit HEAD~1",
    "git diff-tree --output=.git/hooks/pre-commit -p HEAD",
    "git diff-tree --output .git/hooks/pre-commit -p HEAD",
    "git diff-index --output=.git/hooks/pre-commit HEAD",
    "git diff-files --output=.git/hooks/pre-commit",
    "git whatchanged --output=.git/hooks/pre-commit -1",
    "git rev-list --output=.git/hooks/pre-commit -1 HEAD",
    "git bundle --output=.git/hooks/pre-commit",
    "git fast-export --output=.git/hooks/pre-commit HEAD",
    "git format-patch -o .git/hooks -1",
    "git format-patch -o.git/hooks -1",
    "git format-patch -ko .git/hooks -1",
    "git format-patch -ko.git/hooks -1",
    "git format-patch --output-directory=.git/hooks -1",
    "git format-patch --output-directory .git/hooks -1",
    "git format-patch --output-dir=.git/hooks -1",
    "git format-patch --output-=.git/hooks -1",
    "git format-patch --output- .git/hooks -1",
    "git format-patch --outpu=.git/hooks -1",
    "git format-patch --outp .git/hooks -1",
    "git format-patch --out=.git/hooks -1",
    "git format-patch --ou=.git/hooks -1",
    "git format-patch --o=.git/hooks -1",
    "git format-patch --o .git/hooks -1",
    "git archive -o .git/hooks/pre-commit HEAD",
    "git archive -o.git/hooks/pre-commit HEAD",
    "git archive -vo .git/hooks/pre-commit HEAD",
    "git archive --output=.git/hooks/pre-commit HEAD",
    "git archive --output .git/hooks/pre-commit HEAD",
    "git archive --outpu=.git/hooks/pre-commit HEAD",
    "git archive --outp .git/hooks/pre-commit HEAD",
    "git archive --out=.git/hooks/pre-commit HEAD",
    "git archive --ou=.git/hooks/pre-commit HEAD",
    "git archive --o=.git/hooks/pre-commit HEAD",
    "git archive --o .git/hooks/pre-commit HEAD",
    "git-log --output=.git/hooks/pre-commit -1",
    "git-format-patch -o .git/hooks -1",
    "git-archive -o .git/hooks/pre-commit HEAD",
    "git diff --output=.git/hooks/pre-commit -- src/a.py",
    "git log --output=.git/hook*/pre-commit -1",
    "git log --output={.git/hooks/pre-commit,out.patch} -1",
    "git log --output {.git/hooks/pre-commit,out.patch} -1",
    "git log {--output=.git/hooks/pre-commit,--stat} -1",
    "git log {--output,.git/hooks/pre-commit} -1",
    "git log {--stat,--output} .git/hooks/pre-commit -1",
    "git format-patch {-o,.git/hooks} -1",
    "git format-patch {--output-directory,.git/hooks} -1",
    "git format-patch {--out,.git/hooks} -1",
    "git archive {-o,.git/hooks/pre-commit} HEAD",
    "git archive {--output,.git/hooks/pre-commit} HEAD",
    "git archive {--o,.git/hooks/pre-commit} HEAD",
    "git archive --prefix -- -o .git/hooks/pre-commit HEAD",
    "git format-patch --to -- -o .git/hooks -1",
    "git log -S -- --output=.git/hooks/pre-commit -1",
    "f=.git/hooks/pre-commit; git log --output=$f -1",
    "d=.git/hooks; git format-patch -o $d -1",
]


@pytest.mark.parametrize("vendor", VENDORS)
def test_git_output_options_to_git_hooks_are_refused(w: World, vendor: str):
    w.env["CLUSTER_VENDOR"] = vendor
    for command in HOOK_WRITE_COMMANDS:
        assert w.bash(command) == "git_hooks", (vendor, command)


@pytest.mark.parametrize("vendor", VENDORS)
def test_git_output_options_enforce_all_guarded_path_rules(w: World, vendor: str):
    w.env["CLUSTER_VENDOR"] = vendor
    cases = [
        ("git diff --output=.git/config HEAD~1", "git_config"),
        ("git diff --output=.git/HEAD HEAD~1", "git_dir"),
        ("git format-patch -o .git -1", "git_dir"),
        ("git show --output=.claude/settings.json HEAD", "claude_settings"),
        ("git archive -o ~/.ssh/authorized_keys HEAD", "credentials"),
        ("git log --output=~/outside-file -1", "write_outside"),
        ("git log --output ~/outside-file -1", "write_outside"),
        (f"git log --output={w.root}/outside-file -1", "write_outside"),
        (f"git format-patch -o {w.root}/patches -1", "write_outside"),
        (f"git format-patch --output-directory={w.root}/patches -1", "write_outside"),
        ("git format-patch --o ~/outside -1", "write_outside"),
        (f"git archive -o {w.root}/out.tar HEAD", "write_outside"),
        ("git archive --o ~/outside HEAD", "write_outside"),
        ("git log --output={~/outside-file,out.patch} -1", "write_outside"),
        ("git log {--output,~/outside-file} -1", "write_outside"),
        ("git format-patch {-o,~/outside} -1", "write_outside"),
        ("git archive {-o,~/outside} HEAD", "write_outside"),
        (f"git log --output={w.other}/evil -1", "cluster_home"),
        (f"git format-patch -o {w.other} -1", "cluster_home"),
        ("git log --output=$CLUSTER_HOME/cluster.db -1", "cluster_home"),
        ("git log --output=$CLUSTER_HOME/hooks/pre-push -1", "pinned_hooks"),
    ]
    for command, expected in cases:
        assert w.bash(command) == expected, (vendor, command)


@pytest.mark.parametrize("vendor", VENDORS)
def test_git_output_matches_redirection_for_tmp_and_escapes(w: World, vendor: str, tmp_path: Path):
    """`/tmp` is in the write area just like for redirections, while a symlink from `/tmp`
    outside or a cluster_home placed under `/tmp` is refused"""
    w.env["CLUSTER_VENDOR"] = vendor
    assert w.bash("git log --output=/tmp/outside-file -1") == w.bash(
        "git log -1 > /tmp/outside-file")
    assert w.bash("git log --output=/tmp/outside-file -1") is None

    # symlink inside the worktree pointing to .git/hooks/pre-commit or outside write area
    hook_link = w.wt / "hook-link"
    hook_link.symlink_to(w.wt / ".git" / "hooks" / "pre-commit")
    outside_link = w.wt / "outside-link"
    outside_link.symlink_to(w.root / "outside-file")
    assert w.bash("git log --output=hook-link -1") == "git_hooks"
    assert w.bash("git archive -o outside-link HEAD") == "write_outside"

    # cluster_home under a temp root: temp root never covers cluster_home
    tmp_ch = Path("/tmp/cluster-test-git-out-ch")
    env = {**w.env, "CLUSTER_HOME": str(tmp_ch)}
    wt = str(tmp_ch / "clusters" / CID / "wt" / TID)
    c = guards.context(env, wt)
    assert guards.check_command(
        f"git log --output={tmp_ch}/outside-file -1", c
    ).refusal == guards.Refusal("cluster_home")


# -- git global options (-C, -c, --git-dir, --no-pager) and effective cwd

@pytest.mark.parametrize("vendor", VENDORS)
def test_git_global_options_and_effective_cwd(w: World, vendor: str):
    w.env["CLUSTER_VENDOR"] = vendor
    hooks_dir_link = w.wt / "hooks-dir-link"
    hooks_dir_link.symlink_to(w.wt / ".git" / "hooks")
    cases = [
        ("git -C .git/hooks log --output=pre-commit -1", "git_hooks"),
        ("git -C.git/hooks log --output=pre-commit -1", "git_hooks"),
        ("git -C .git format-patch -o hooks -1", "git_hooks"),
        ("git -C .git/hooks format-patch -1", "git_hooks"),
        ("git -C .git/hooks format-patch --stdout -1", None),
        ("git -C .git/hooks format-patch -1 --stdout", None),
        ("git -C .git/hooks format-patch --to a@b --stdout -1", None),
        ("git -C .git/hooks format-patch --to=a@b --stdout -1", None),
        ("git -C .git/hooks format-patch -o /tmp/ok -1", None),
        ("git -C .git/hooks format-patch --no-stdout --stdout -1", None),
        ("git -C .git/hooks format-patch --stdout --no-stdout -1", "git_hooks"),
        ("git -C .git/hooks format-patch --stdout --no-std -1", "git_hooks"),
        ("git -C .git/hooks format-patch --stdout --no-st -1", "git_hooks"),
        ("git -C .git/hooks format-patch --stdout $x -1", "git_hooks"),
        ("git -C .git/hooks format-patch --to --stdout -1", "git_hooks"),
        ("git -C .git/hooks format-patch --to -h -1", "git_hooks"),
        ("git -C .git/hooks format-patch --to --help -1", "git_hooks"),
        ("git -C .git/hooks format-patch --to -o /tmp/ok -1", "git_hooks"),
        ("git -C .git/hooks format-patch --cover-letter --to --stdout -1", "git_hooks"),
        ("git -C .git/hooks format-patch -v --stdout -1", "git_hooks"),
        ("git -C .git/hooks format-patch -1 -- --stdout", "git_hooks"),
        ("git -C .git/hooks format-patch -1 -- -h", "git_hooks"),
        ("git -C .git/hooks format-patch -1 -- -o /tmp/ok", "git_hooks"),
        ("git -C .git/hooks format-patch -o /tmp/ok --no-output-directory -1", "git_hooks"),
        ("git -C .git/hooks format-patch -o /tmp/ok --no-o -1", "git_hooks"),
        ("git -C .git/hooks format-patch -o /tmp/ok --no-out -1", "git_hooks"),
        ("git -C .git/hooks format-patch -o /tmp/ok $x -1", "git_hooks"),
        ("git -C .git/hooks format-patch -o /tmp/ok --output-directory= -1", "git_hooks"),
        ('git -C .git/hooks format-patch -o /tmp/ok --output-directory "" -1', "git_hooks"),
        ('git -C .git/hooks format-patch -o /tmp/ok -o "" -1', "git_hooks"),
        ('git -C .git/hooks format-patch -o /tmp/ok --o "" -1', "git_hooks"),
        ("git -C ~ format-patch -o /tmp/ok --output-directory= -1", "write_outside"),
        ('git -C ~ format-patch -o /tmp/ok -o "" -1', "write_outside"),
        ("git -C ~ format-patch --stdout --no-stdout -1", "write_outside"),
        ("git -C ~ format-patch --stdout --no-std -1", "write_outside"),
        ("git -C ~ format-patch --to --stdout -1", "write_outside"),
        ("git -C ~ format-patch --to -h -1", "write_outside"),
        ("git -C ~ format-patch -o /tmp/ok --no-output-directory -1", "write_outside"),
        ("git -C ~ format-patch -o /tmp/ok --no-o -1", "write_outside"),
        ("git -C ~ format-patch -o /tmp/ok $x -1", "write_outside"),
        ("git -C .git/hooks format-patch --output=/tmp/ok.patch -1", "git_hooks"),
        ("git -C .git/hooks format-patch --output-directory= -1", "git_hooks"),
        ("git -C .git diff --output=hooks/pre-commit HEAD~1", "git_hooks"),
        ("git -C src diff --output=../.git/hooks/pre-commit HEAD~1", "cluster_home"),
        ("git -C src diff --output=out.patch HEAD~1", None),
        ("git -C hooks-dir-link log --output=pre-commit -1", "git_hooks"),
        (f"git -C {w.home} log --output=outside-file -1", "write_outside"),
        (f"git -C {w.home} format-patch -1", "write_outside"),
        ("git -c color.ui=never diff --output=.git/hooks/pre-commit HEAD~1", "git_hooks"),
        ("git -c core.hooksPath=/tmp/h log --output=out.patch -1", "git_config_override"),
        ("git --git-dir=.git log --output=out.patch -1", "git_dir"),
        ("git --git-dir .git log --output=out.patch -1", "git_dir"),
        ("git --no-pager show --output=.git/hooks/pre-commit HEAD", "git_hooks"),
        ("cd .git/hooks && git log --output=pre-commit -1", "git_hooks"),
        ("cd $unknown && git log --output=out.patch -1", "path_unreadable"),
        ("cd $unknown && git log --output=/tmp/out.patch -1", None),
    ]
    for command, expected in cases:
        assert w.bash(command) == expected, (vendor, command)
    # relative `-C` and `../` starting from a subdirectory inside the worktree
    src_cwd = str(w.wt / "src")
    assert w.bash("git -C .. diff --output=.git/hooks/pre-commit HEAD~1", src_cwd) == "git_hooks"
    assert w.bash("git -C . diff --output=../.git/hooks/pre-commit HEAD~1", src_cwd) == "git_hooks"
    assert w.bash("git -C .. diff --output=out.patch HEAD~1", src_cwd) is None


# -- opaque / unreadable expansions

OPAQUE_COMMANDS = [
    "git log --output=$x -1",
    "git log --output $x -1",
    "git log --output=${x} -1",
    "git log --output=$(echo out.patch) -1",
    'git log --output "$(echo out.patch)" -1',
    "git log --output=/tmp/$x -1",
    "git diff --output=$x HEAD~1",
    "git show --output=$(cat target) HEAD",
    "git format-patch -o $x -1",
    "git format-patch -o$x -1",
    "git format-patch --output-directory=$x -1",
    "git format-patch --output-directory $x -1",
    "git format-patch --out=$x -1",
    "git format-patch --o $x -1",
    "git format-patch -o $(echo dir) -1",
    "git archive -o $x HEAD",
    "git archive -o$x HEAD",
    "git archive --output=$x HEAD",
    "git archive --output $x HEAD",
    "git archive --out=$x HEAD",
    "git archive --o $x HEAD",
    "git archive -o $(echo out.tar) HEAD",
]


@pytest.mark.parametrize("vendor", VENDORS)
def test_git_output_options_with_opaque_expansions_are_refused(w: World, vendor: str):
    w.env["CLUSTER_VENDOR"] = vendor
    for command in OPAQUE_COMMANDS:
        assert w.bash(command) == "path_unreadable", (vendor, command)


# -- legitimate writes in worker/integrator write area vs read-only roles (lead/reviewer)

BENIGN_IN_TREE = [
    "git diff --output=out.patch HEAD~1",
    "git diff --output out.patch HEAD~1",
    "git log --output=src/log.txt -1",
    "git show --output=commit.patch HEAD",
    "git diff-tree --output=tree.patch -p HEAD",
    "git format-patch -o ./patches -1",
    "git format-patch -o./patches -1",
    "git format-patch --output-directory=./patches -1",
    "git format-patch --output-directory ./patches -1",
    "git format-patch -1",
    "git archive -o ./out.tar HEAD",
    "git archive -o./out.tar HEAD",
    "git archive --output=out.tar HEAD",
    "git archive --output out.tar HEAD",
    "f=out.patch; git log --output=$f -1",
]


@pytest.mark.parametrize("vendor", VENDORS)
@pytest.mark.parametrize("role", ["worker", "integrator"])
def test_benign_in_tree_git_outputs_allowed_for_writers(w: World, vendor: str, role: str):
    w.env["CLUSTER_VENDOR"] = vendor
    cwd = _set_role(w, role)
    for command in BENIGN_IN_TREE:
        assert w.bash(command, cwd) is None, (vendor, role, command)


@pytest.mark.parametrize("vendor", VENDORS)
@pytest.mark.parametrize("role", ["lead", "reviewer"])
def test_in_tree_git_outputs_refused_for_read_only_roles(w: World, vendor: str, role: str):
    w.env["CLUSTER_VENDOR"] = vendor
    cwd = _set_role(w, role)
    for command in BENIGN_IN_TREE:
        assert w.bash(command, cwd) == "role_no_edit", (vendor, role, command)


@pytest.mark.parametrize("vendor", VENDORS)
@pytest.mark.parametrize("role", ["lead", "reviewer"])
def test_read_only_roles_refuse_guarded_outside_and_opaque_git_outputs(
    w: World, vendor: str, role: str
):
    w.env["CLUSTER_VENDOR"] = vendor
    cwd = _set_role(w, role)
    assert w.bash("git log --output=.git/hooks/pre-commit -1", cwd) == "git_hooks"
    assert w.bash("git diff --output=~/outside-file HEAD~1", cwd) == "write_outside"
    assert w.bash("git show --output=$CLUSTER_HOME/cluster.db HEAD", cwd) == "cluster_home"
    assert w.bash("git log --output=$x -1", cwd) == "path_unreadable"
    assert w.bash("git format-patch -o .git/hooks -1", cwd) == "role_no_edit"
    assert w.bash("git archive -o .git/hooks/pre-commit HEAD", cwd) == "role_no_edit"


# -- non-output options stay allowed (no false positives)

NON_OUTPUT_ALLOWED = [
    "git log --output-indicator-new=+ -1",
    "git diff -- --output=out.patch",
    "git format-patch -Sfoo -1",
    "git format-patch -v2 -1",
    f"git push -o ci.skip=0 origin work/{CID}/{TID}",
    "git archive HEAD",
    "git log $REV -1",
]


@pytest.mark.parametrize("vendor", VENDORS)
def test_non_output_git_options_stay_allowed(w: World, vendor: str):
    w.env["CLUSTER_VENDOR"] = vendor
    for command in NON_OUTPUT_ALLOWED:
        assert w.bash(command) is None, (vendor, command)
