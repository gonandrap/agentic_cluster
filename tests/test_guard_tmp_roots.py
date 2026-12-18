"""The write guard's temp roots (design 3.7, 6) on a host whose temp directories are symlinks

On macOS `/tmp` is a link to `/private/tmp` and `/var` to `/private/var`, and the per-user
temp directory (`$TMPDIR`) is `/var/folders/<x>/<y>/T`. A write named by a root's real
spelling (`/private/tmp/x`) is the root: the guard judges it where it really is, in the
rules' names, and only "outside the write area" defers to that; every guarded place stays
refused in both spellings. `$TMPDIR` is a root when it is the user's own private directory.

The layout tests build a fake tree under `tmp_path` (`tmp -> private/tmp`,
`var -> private/var`) and run on every host; `test_darwin_*` use the real paths and run only
on macOS.
"""

import os
import sys
import tempfile
from pathlib import Path

import pytest

from cluster import guards

CID, TID = "k-0000000a", "t-0000000b"


@pytest.fixture
def layout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """A fake root: `tmp -> private/tmp`, `var -> private/var` with a per-user
    `var/folders/ab/cd/T`, and a `home` outside every temp root"""
    root = Path(os.path.realpath(tmp_path))
    (root / "private" / "tmp").mkdir(parents=True)
    (root / "private" / "var" / "tmp").mkdir(parents=True)
    user_t = root / "private" / "var" / "folders" / "ab" / "cd" / "T"
    user_t.mkdir(parents=True)
    user_t.chmod(0o700)
    (root / "tmp").symlink_to("private/tmp")
    (root / "var").symlink_to("private/var")
    (root / "home" / ".claude").mkdir(parents=True)
    paths = {"root": str(root), "tmp": f"{root}/tmp", "var_tmp": f"{root}/var/tmp",
             "user_t": f"{root}/var/folders/ab/cd/T", "folders": f"{root}/private/var/folders",
             "home": f"{root}/home", "ch": f"{root}/home/.cluster"}
    monkeypatch.setattr(guards, "TMP_ROOTS", (paths["tmp"], paths["var_tmp"]))
    return paths


def _ctx(paths: dict[str, str], role: str = "worker", ch: str | None = None, **extra: str
         ) -> guards.Context:
    branch = f"work/{CID}/{TID}" if role in ("worker", "integrator") else f"cluster/{CID}"
    ch = ch or paths["ch"]
    env = {"CLUSTER_ROLE": role, "CLUSTER_SESSION": "s-00000001", "CLUSTER_HOME": ch,
           "CLUSTER_BRANCH": branch, "HOME": paths["home"], "TMPDIR": paths["user_t"],
           **extra}
    base = f"{ch}/clusters/{CID}"
    return guards.context(env, f"{base}/wt/{TID}" if role in ("worker", "integrator")
                          else f"{base}/clone")


def _write(path: str, c: guards.Context) -> str | None:
    refusal = guards.decide("Write", {"file_path": path, "content": "x"}, c).refusal
    return refusal.rule if refusal else None


def _refused_as(rule: str | None, expected: str) -> bool:
    """Refused by `expected`, or as outside the write area: a real spelling (or a case variant)
    of a guarded place under a temp root that also holds another guarded place is not read
    back in the rules' names (`_real_roots` never renames into a guarded place's surround),
    so it is judged as written, outside every place the session may write"""
    return rule in (expected, "write_outside")


def _bash(command: str, c: guards.Context) -> str | None:
    refusal = guards.check_command(command, c).refusal
    return refusal.rule if refusal else None


# -- the symlinked roots: the literal path and the real path both land in the write area

TEMP_WRITES = ["{tmp}/scratch.txt", "{root}/private/tmp/scratch.txt", "{var_tmp}/x",
               "{root}/private/var/tmp/x", "{user_t}/x", "{root}/private/var/folders/ab/cd/T/x",
               "{tmp}/new/dir/file"]


@pytest.mark.parametrize("role", ["worker", "integrator", "lead", "reviewer"])
@pytest.mark.parametrize("template", TEMP_WRITES)
def test_a_write_in_a_symlinked_temp_root_is_allowed(layout, template, role):
    c = _ctx(layout, role)
    path = template.format(**layout)
    if role in ("worker", "integrator"):  # the lead and the reviewer edit nothing with tools
        assert _write(path, c) is None
    assert _bash(f"echo x > {path}", c) is None
    assert _bash(f"touch {path}", c) is None
    assert _bash(f"cp {layout['tmp']}/a {path}", c) is None


def test_existing_temp_files_and_dirs_resolve_into_the_roots(layout):
    c = _ctx(layout)
    Path(layout["tmp"], "old.txt").write_text("x")
    Path(layout["user_t"], "d").mkdir()
    for path in (f"{layout['tmp']}/old.txt", f"{layout['user_t']}/d/f"):
        assert _write(path, c) is None
        assert _bash(f"echo x >> {path}", c) is None
        assert _bash(f"mkdir -p {path}.d && tee {path}.d/log < /dev/null", c) is None


@pytest.mark.parametrize("template", ["{root}/tmpfoo/x", "{root}/private/x", "{root}/var/x",
                                      "{root}/var/folders/ab/cd/x", "{home}/x",
                                      "{tmp}/../home/x", "{user_t}/../C/x"])
def test_a_write_beside_a_temp_root_is_still_outside(layout, template):
    c = _ctx(layout)
    path = template.format(**layout)
    assert _write(path, c) == "write_outside"
    assert _bash(f"echo x > {path}", c) == "write_outside"


# -- a symlink planted inside a temp root does not let a write escape it


@pytest.mark.parametrize("root_key", ["tmp", "user_t"])
def test_a_link_inside_a_temp_root_is_judged_by_its_target(layout, root_key):
    c = _ctx(layout)
    base = layout[root_key]
    Path(base, "h").symlink_to(layout["home"])
    Path(base, "s").symlink_to(f"{layout['home']}/.claude/settings.json")
    assert _write(f"{base}/h/.bashrc", c) == "write_outside"
    assert _bash(f"echo x > {base}/h/.bashrc", c) == "write_outside"
    assert _write(f"{base}/s", c) == "claude_settings"
    assert _bash(f"echo '{{}}' > {base}/s", c) == "claude_settings"


# -- the mirror: a link outside the write area that points into a temp root is the link, not
#    its target, for a write that acts on the name (replace, remove, rewrite in place)


def test_a_link_outside_the_write_area_into_a_temp_root_stays_outside(layout):
    c = _ctx(layout)
    home, tmp = layout["home"], layout["tmp"]
    Path(tmp, "t").write_text("x")
    Path(tmp, "d").mkdir()
    Path(home, ".bashrc").symlink_to(f"{tmp}/t")
    Path(home, "proj").symlink_to(f"{tmp}/d")
    rc, proj = f"{home}/.bashrc", f"{home}/proj"
    assert _write(rc, c) == "write_outside"
    edit = guards.decide("Edit", {"file_path": rc, "old_string": "a", "new_string": "b"}, c)
    assert edit.refusal and edit.refusal.rule == "write_outside"
    for command in (f"mv {tmp}/a {rc}", f"ln -sf {tmp}/a {rc}", f"rm {rc}", f"unlink {rc}",
                    f"sed -i '' s/a/b/ {rc}", f"cp -f {tmp}/a {rc}", f"install {tmp}/a {rc}",
                    f"rsync {tmp}/a {rc}", f"echo x > {rc}",
                    f"rm {proj}", f"ln -sfn {tmp}/a {proj}", f"mv -T {tmp}/a {proj}"):
        assert _bash(command, c) == "write_outside", command
    # through the dir link, a write lands in the temp root: as on main, not refused
    assert _write(f"{proj}/f", c) is None
    assert _bash(f"echo x > {proj}/f", c) is None
    # the file tools take `..` lexically: `proj/../.zshrc` is the home's `.zshrc`, not a file
    # beside the link's target (where the kernel would put a shell write)
    for rel in ("../.zshrc", "../.config/x"):
        assert _write(f"{proj}/{rel}", c) == "write_outside", rel
        edit = guards.decide("Edit", {"file_path": f"{proj}/{rel}", "old_string": "a",
                                      "new_string": "b"}, c)
        assert edit.refusal and edit.refusal.rule == "write_outside", rel


@pytest.mark.parametrize("via", ["tmp", "wt"])
def test_a_link_out_of_the_write_area_and_back_into_a_temp_root_stays_outside(layout, via):
    """The mirror of the test above (review of #71): `<area>/o -> home` and
    `home/.bashrc -> <tmp>/t`. Lexically `<area>/o/.bashrc` is in the write area, and with
    every link resolved it is the temp root's `t`; with only its parent resolved it is the
    home's `.bashrc`, which `mv`, `ln -sf` and `rm` replace or remove: refused"""
    c = _ctx(layout)
    home, tmp = layout["home"], layout["tmp"]
    area = tmp if via == "tmp" else c.cwd
    Path(area).mkdir(parents=True, exist_ok=True)
    Path(tmp, "t").write_text("x")
    Path(home, ".bashrc").symlink_to(f"{tmp}/t")
    Path(area, "o").symlink_to(home)
    rc = f"{area}/o/.bashrc"
    assert _write(rc, c) == "write_outside"
    edit = guards.decide("Edit", {"file_path": rc, "old_string": "a", "new_string": "b"}, c)
    assert edit.refusal and edit.refusal.rule == "write_outside"
    for command in (f"mv {tmp}/a {rc}", f"ln -sf {tmp}/a {rc}", f"rm {rc}", f"unlink {rc}",
                    f"sed -i '' s/a/b/ {rc}", f"cp -f {tmp}/a {rc}", f"echo x > {rc}",
                    f"mv {tmp}/a {area}/[o]/.bashrc", f"rm {area}/[o]/.bashrc",
                    f"echo evil > {area}/[o]/.bashrc", f"echo evil > {area}/[o]/.new_zshrc",
                    f"mv {tmp}/a {area}/[o]/",
                    f"cp -f {tmp}/a {area}/**/.bashrc",
                    f"echo evil > {area}/**/.new_zshrc",
                    f"cp -f {tmp}/a {area}/**",
                    f"echo evil > {area}/o/${{X:-.zshrc}}",
                    f"echo evil > {area}/o${{X:-/.zshrc}}",
                    f"mv {tmp}/a {area}/[o]/${{X:-.bashrc}}",
                    f"echo evil > {area}/[o]${{X:-/.zshrc}}"):
        assert _bash(command, c) == "write_outside", command
    # `..` before a glob or OPAQUE after a link (`<tmp>/lnk -> home/sub`)
    Path(home, "sub").mkdir(exist_ok=True)
    Path(area, "lnk").symlink_to(f"{home}/sub")
    assert _bash(f"echo evil > {area}/lnk/../[.]bashrc", c) == "write_outside"
    assert _bash(f"echo evil > {area}/lnk/../[.]new_zshrc", c) == "write_outside"
    assert _bash(f"echo evil > {area}/lnk/../${{X:-.zshrc}}", c) == "write_outside"
    assert _bash(f"echo evil > {area}/${{X:-lnk}}/../.zshrc", c) is not None
    # main allows this read; #73 refuses a `${NAME<op>...}` form in any argument (V19)
    assert _bash(f"cat {area}/${{X:-lnk}}/../foo", c) == "path_unreadable"
    # normal opaque writes inside the write area stay allowed even with `<area>/o -> home`
    assert _bash("echo x > $f", c) is None
    assert _bash(f"echo x > {area}/$f", c) is None
    assert _bash(f"echo x > {area}/prefix_$f", c) is None
    # a guarded dir not matched by component name anywhere (`~/.config/git -> <wt>/gdir`),
    # with `ignore -> <tmp>/t`, directly exercises `_real_rule(parent)` + `ctx.guarded_real`
    # (`parent` is `<wt>/gdir/ignore`, which `path_rule` alone would allow)
    Path(c.cwd, "gdir").mkdir(parents=True, exist_ok=True)
    Path(c.cwd, "gdir", "ignore").symlink_to(f"{tmp}/t")
    Path(home, ".config").mkdir(exist_ok=True)
    Path(home, ".config", "git").symlink_to(f"{c.cwd}/gdir")
    guards._place_realpath.cache_clear()
    c2 = _ctx(layout)
    assert _write(f"{area}/o/.config/git/ignore", c2) == "git_global_config"
    assert _bash(f"mv {tmp}/a {area}/o/.config/git/ignore", c2) == "git_global_config"
    assert _bash(f"mv {tmp}/a {area}/[o]/.config/git/ignore", c2) == "git_global_config"
    # the write area's own files stay writable
    assert _bash(f"echo x > {area}/ok", c2) is None


def test_a_tool_write_with_dotdot_after_a_link_is_refused_if_either_reading_refuses(layout):
    """`<tmp>/lnk/../x` with `lnk -> home/sub`: lexically the temp root's `x`, physically the
    home's `x` (a tool resolving `..` after the link writes there): refused"""
    c = _ctx(layout)
    Path(layout["home"], "sub").mkdir()
    Path(layout["tmp"], "lnk").symlink_to(f"{layout['home']}/sub")
    assert _write(f"{layout['tmp']}/lnk/../x", c) == "write_outside"
    assert _write(f"{layout['tmp']}/lnk/x", c) == "write_outside"
    assert _write(f"{layout['tmp']}/x", c) is None


def test_a_link_from_the_real_root_back_out_is_refused(layout):
    c = _ctx(layout)
    Path(layout["root"], "private", "tmp", "up").symlink_to("..")
    assert _write(f"{layout['tmp']}/up/x", c) == "write_outside"
    assert _write(f"{layout['root']}/private/tmp/up/x", c) == "write_outside"


# -- the per-user temp dir: $TMPDIR, only when it is the user's own private directory


def test_tmp_and_temp_never_widen_the_write_area(layout):
    for key in ("TMP", "TEMP"):
        c = _ctx(layout, **{key: f"{layout['root']}/elsewhere"})
        assert _write(f"{layout['root']}/elsewhere/x", c) == "write_outside"


def test_a_tmpdir_at_or_above_the_home_is_not_a_root(layout):
    for t in (layout["home"], layout["root"]):
        c = _ctx(layout, TMPDIR=t)
        assert _write(f"{layout['home']}/.bashrc", c) == "write_outside"
        assert _bash(f"echo x > {layout['home']}/.bashrc", c) == "write_outside"


def test_without_tmpdir_only_the_fixed_roots_count(layout):
    c = _ctx(layout, TMPDIR="")
    assert _write(f"{layout['tmp']}/x", c) is None
    assert _write(f"{layout['root']}/private/tmp/x", c) is None
    assert _write(f"{layout['user_t']}/x", c) == "write_outside"
    assert _write(f"{layout['root']}/private/var/folders/ab/cd/T/x", c) == "write_outside"


def test_a_shared_tmpdir_is_not_a_root(layout):
    Path(layout["user_t"]).chmod(0o777)
    try:
        c = _ctx(layout)
        assert _write(f"{layout['user_t']}/x", c) == "write_outside"
        assert _write(f"{layout['root']}/private/var/folders/ab/cd/T/x", c) == "write_outside"
    finally:
        Path(layout["user_t"]).chmod(0o700)


def test_a_tmpdir_that_is_a_link_is_not_a_root(layout):
    Path(layout["root"], "elsewhere").mkdir(mode=0o700)
    Path(layout["root"], "lnk").symlink_to("elsewhere")
    c = _ctx(layout, TMPDIR=f"{layout['root']}/lnk")
    assert _write(f"{layout['root']}/lnk/x", c) == "write_outside"
    assert _write(f"{layout['root']}/elsewhere/x", c) == "write_outside"


# -- every protected directory is known by both spellings: a write through the real path of a
#    cluster home, config dir or transcripts dir given through a link is still refused


def _protected(layout: dict[str, str]) -> tuple[dict[str, str], guards.Context]:
    """A cluster home (`ch`) and a Claude config dir (`cfg`) under the symlinked `tmp`, given
    through the link; `given` and `real` are the two spellings of `tmp`"""
    given, real = layout["tmp"], f"{layout['root']}/private/tmp"
    for d in ("ch/hooks/session", f"ch/clusters/{CID}/wt/{TID}",
              f"ch/clusters/{CID}/wt/t-0000000c", "cfg/projects/p"):
        Path(real, d).mkdir(parents=True)
    Path(real, "ch", "cluster.db").write_text("")
    Path(real, "cfg", "settings.json").write_text("{}")
    names = {"given": given, "real": real}
    return names, _ctx(layout, ch=f"{given}/ch", CLAUDE_CONFIG_DIR=f"{given}/cfg")


PROTECTED = [("ch/hooks/session/pre-push", "pinned_hooks"), ("ch/cluster.db", "cluster_home"),
             (f"ch/clusters/{CID}/wt/t-0000000c/a.py", "cluster_home"),
             ("cfg/projects/p/s.jsonl", "transcripts"), ("cfg/settings.json", "claude_config")]


@pytest.mark.parametrize("spelling", ["given", "real"])
@pytest.mark.parametrize("rel, expected", PROTECTED)
def test_a_protected_dir_under_a_temp_root_is_refused_in_both_spellings(layout, spelling, rel,
                                                                       expected):
    names, c = _protected(layout)
    path = f"{names[spelling]}/{rel}"
    assert _refused_as(_write(path, c), expected)
    edit = guards.decide("Edit", {"file_path": path, "old_string": "a", "new_string": "b"}, c)
    assert edit.refusal and _refused_as(edit.refusal.rule, expected)
    assert _refused_as(_bash(f"echo x > {path}", c), expected)
    assert _refused_as(_bash(f"cp /dev/null {path}", c), expected)


@pytest.mark.parametrize("spelling", ["given", "real"])
def test_the_transcripts_dir_is_unreadable_in_both_spellings(layout, spelling):
    names, c = _protected(layout)
    path = f"{names[spelling]}/cfg/projects/p/s.jsonl"
    read = guards.decide("Read", {"file_path": path}, c)
    assert read.refusal and read.refusal.rule == "transcripts"
    assert _bash(f"cat {path}", c) == "transcripts"
    assert _bash(f"grep -r token {names[spelling]}/cfg", c) == "transcripts"


def test_a_link_to_the_transcripts_is_unreadable(layout):
    names, c = _protected(layout)
    Path(layout["tmp"], "t").symlink_to(f"{names['real']}/cfg/projects")
    assert _bash(f"cat {layout['tmp']}/t/p/s.jsonl", c) == "transcripts"
    assert _bash(f"grep -r token {layout['tmp']}/t", c) == "transcripts"


@pytest.mark.parametrize("spelling", ["given", "real"])
def test_the_own_worktree_is_writable_in_both_spellings(layout, spelling):
    names, c = _protected(layout)
    path = f"{names[spelling]}/ch/clusters/{CID}/wt/{TID}/src/a.py"
    assert _write(path, c) is None
    assert _bash(f"echo x > {path}", c) is None


def test_a_worktree_under_a_linked_parent_is_writable(layout):
    """A home reached through a link (macOS `/home`, a symlinked data disk)"""
    Path(layout["root"], "data", "u", ".cluster", "clusters", CID, "wt", TID).mkdir(
        parents=True)
    Path(layout["root"], "linkhome").symlink_to("data/u")
    c = _ctx(layout, ch=f"{layout['root']}/linkhome/.cluster")
    for top in (f"{layout['root']}/linkhome", f"{layout['root']}/data/u"):
        path = f"{top}/.cluster/clusters/{CID}/wt/{TID}/a.py"
        assert _write(path, c) is None, path
        assert _bash(f"echo x > {path}", c) is None, path
        assert _write(f"{top}/.cluster/cluster.db", c) == "cluster_home"


def test_a_worktree_replaced_by_a_link_does_not_widen_the_area(layout):
    names, c = _protected(layout)
    wt = Path(names["real"], "ch", "clusters", CID, "wt", TID)
    wt.rmdir()
    wt.symlink_to(layout["home"])
    c = _ctx(layout, ch=f"{names['given']}/ch")
    assert _write(f"{names['given']}/ch/clusters/{CID}/wt/{TID}/.bashrc", c) == "write_outside"
    assert _write(f"{layout['home']}/.bashrc", c) == "write_outside"


# -- the real paths, on macOS only

darwin = pytest.mark.skipif(sys.platform != "darwin", reason="macOS temp layout")


def _real_ctx() -> guards.Context:
    env = {"CLUSTER_ROLE": "worker", "CLUSTER_SESSION": "s-00000001",
           "CLUSTER_HOME": "/Users/u/.cluster", "CLUSTER_BRANCH": f"work/{CID}/{TID}",
           "HOME": "/Users/u", "TMPDIR": tempfile.gettempdir()}
    return guards.context(env, f"/Users/u/.cluster/clusters/{CID}/wt/{TID}")


@darwin
def test_darwin_ordinary_temp_writes_are_allowed():
    c = _real_ctx()
    user_t = tempfile.gettempdir().rstrip("/")
    assert user_t.startswith("/var/folders/")
    with tempfile.NamedTemporaryFile(dir="/tmp") as existing:
        paths = ["/tmp/x.txt", "/private/tmp/x.txt", "/var/tmp/x.txt", "/private/var/tmp/x",
                 f"{user_t}/x.txt", f"{os.path.realpath(user_t)}/x.txt",
                 f"{tempfile.gettempdir()}/x.txt", existing.name]
        for path in paths:
            assert _write(path, c) is None, path
            assert _bash(f"echo x > {path}", c) is None, path
            assert _bash(f"touch {path}", c) is None, path
    assert _write("/private/etc/x", c) == "write_outside"
    assert _write("/var/folders/x", c) == "write_outside"


@darwin
def test_darwin_a_link_in_tmp_to_outside_is_refused():
    c = _real_ctx()
    with tempfile.TemporaryDirectory(dir="/tmp") as d:
        os.symlink("/Users", f"{d}/out")
        assert _write(f"{d}/out/u/.bashrc", c) == "write_outside"
        assert _bash(f"echo x > {d}/out/u/.bashrc", c) == "write_outside"


@darwin
@pytest.mark.parametrize("where", ["/tmp", None])
def test_darwin_a_cluster_home_in_a_temp_dir_is_refused_in_both_spellings(where):
    with tempfile.TemporaryDirectory(dir=where) as d:
        given = os.path.abspath(d)
        real = os.path.realpath(d)
        assert given != real
        env = {"CLUSTER_ROLE": "worker", "CLUSTER_SESSION": "s-00000001",
               "CLUSTER_HOME": f"{given}/ch", "CLUSTER_BRANCH": f"work/{CID}/{TID}",
               "HOME": "/Users/u", "CLAUDE_CONFIG_DIR": f"{given}/cfg"}
        c = guards.context(env, f"{given}/ch/clusters/{CID}/wt/{TID}")
        for top in (given, real):
            assert _write(f"{top}/ch/hooks/session/pre-push", c) == "pinned_hooks"
            assert _bash(f"echo x > {top}/ch/cluster.db", c) == "cluster_home"
            assert _refused_as(_write(f"{top}/cfg/projects/p/s.jsonl", c), "transcripts")
            assert guards.decide("Read", {"file_path": f"{top}/cfg/projects/p/s.jsonl"},
                                 c).refusal
            assert _write(f"{top}/ch/clusters/{CID}/wt/{TID}/a.py", c) is None


# -- case and Unicode normalization: macOS volumes ignore both by default, so every refusal
#    compares a folded key; an allow never does (a case-sensitive volume stays exact)


@pytest.fixture
def folding(layout, monkeypatch):
    """The layout with a protected cluster home and config dir under the symlinked `tmp`"""
    names, c = _protected(layout)
    return names, c


def _variants(top: str) -> list[str]:
    """`top/ch` in other cases"""
    return [f"{top}/CH", f"{top}/Ch"]


FOLDED = [("hooks/session/pre-push", "pinned_hooks"), ("cluster.db", "cluster_home"),
          (f"clusters/{CID}/wt/t-0000000c/f", "cluster_home"),
          (f"clusters/{CID}/WT/{TID}/f", "cluster_home")]


@pytest.mark.parametrize("spelling", ["given", "real"])
@pytest.mark.parametrize("rel, expected", FOLDED)
def test_a_case_variant_of_the_cluster_home_is_refused(folding, spelling, rel, expected):
    names, c = folding
    for top in _variants(names[spelling]):
        path = f"{top}/{rel}"
        assert _refused_as(_write(path, c), expected), path
        edit = guards.decide("Edit", {"file_path": path, "old_string": "a", "new_string": "b"},
                             c)
        assert edit.refusal and _refused_as(edit.refusal.rule, expected), path
        assert _refused_as(_bash(f"echo x > {path}", c), expected), path
        assert _refused_as(_bash(f"cp /etc/hosts {path}", c), expected), path


@pytest.mark.parametrize("spelling", ["given", "real"])
def test_a_case_variant_of_the_config_dir_is_refused(folding, spelling):
    names, c = folding
    top = f"{names[spelling]}/CFG"
    assert _refused_as(_write(f"{top}/settings.json", c), "claude_config")
    assert _refused_as(_bash(f"echo x > {top}/settings.json", c), "claude_config")
    assert _refused_as(_write(f"{top}/Projects/p/x.jsonl", c), "transcripts")
    read = guards.decide("Read", {"file_path": f"{top}/PROJECTS/p/x.jsonl"}, c)
    assert read.refusal and read.refusal.rule == "transcripts"
    assert _bash(f"cat {top}/projects/p/x.jsonl", c) == "transcripts"
    assert _bash(f"grep -r token {top}", c) == "transcripts"


def test_link_and_hardlink_sources_in_another_case_are_refused(folding, layout):
    names, c = folding
    hooks = f"{names['given']}/CH/hooks"
    assert _bash(f"ln {hooks}/session/pre-push {layout['tmp']}/hl", c) == "pinned_hooks"
    assert _bash(f"ln -s {hooks} {layout['tmp']}/l", c) == "pinned_hooks"
    Path(layout["tmp"], "l").symlink_to(hooks)  # made by some other means
    assert _refused_as(_write(f"{layout['tmp']}/l/session/pre-push", c), "pinned_hooks")


def test_guarded_names_in_another_case_are_refused_in_the_own_worktree(folding):
    names, c = folding
    wt = f"{names['given']}/ch/clusters/{CID}/wt/{TID}"
    for rel, expected in ((".CLAUDE/settings.json", "claude_settings"),
                          (".Git/config", "git_config"), (".GIT/hooks/pre-push", "git_hooks"),
                          (".MCP.json", "claude_config"), (".Claude/Agents/Cluster-x.md",
                                                           "claude_config")):
        assert _write(f"{wt}/{rel}", c) == expected, rel
        assert _bash(f"echo x > {wt}/{rel}", c) == expected, rel
    assert _write(f"{wt}/src/a.py", c) is None
    assert _bash(f"echo x > {wt}/src/a.py", c) is None


def test_an_nfd_spelling_of_a_protected_dir_is_refused(layout):
    nfc = f"{layout['tmp']}/José"
    nfd = f"{layout['tmp']}/José"
    c = _ctx(layout, ch=f"{nfc}/.cluster")
    for top in (nfd, nfd.upper()):
        assert _write(f"{top}/.cluster/cluster.db", c) == "cluster_home"
        assert _bash(f"echo x > {top}/.cluster/hooks/x", c) == "pinned_hooks"
    c = _ctx(layout, ch=f"{nfd}/.cluster")
    assert _write(f"{nfc}/.cluster/cluster.db", c) == "cluster_home"


def test_a_case_variant_in_unparsed_text_is_refused(folding):
    names, c = folding
    assert guards.mention_rule(f"open('{names['given']}/CH/x')", c) == "cluster_home"
    assert guards.mention_rule("open('.CLAUDE/Settings.json', 'w')", c) == "claude_settings"


def test_folding_never_allows_what_the_exact_spelling_refuses(folding):
    """On a case-sensitive volume `wt/T1` is not the own `wt/t1`, and `/TMP` is not `/tmp`:
    folding may only refuse more"""
    names, c = folding
    other = f"{names['given']}/ch/clusters/{CID}/wt/{TID.upper()}/a.py"
    assert _write(other, c) == "cluster_home"
    assert _bash(f"echo x > {other}", c) == "cluster_home"
    tmp_upper = names["given"].upper()
    assert _write(f"{tmp_upper}/x", c) == "write_outside"


@darwin
def test_darwin_case_variants_of_a_real_cluster_home_are_refused():
    with tempfile.TemporaryDirectory(dir="/tmp") as d:
        ch = f"{os.path.abspath(d)}/chprobe"
        os.makedirs(f"{ch}/hooks/session")
        os.makedirs(f"{ch}/clusters/{CID}/wt/{TID}")
        env = {"CLUSTER_ROLE": "worker", "CLUSTER_SESSION": "s-00000001",
               "CLUSTER_HOME": ch, "CLUSTER_BRANCH": f"work/{CID}/{TID}",
               "HOME": "/Users/u", "CLUSTER_CONFIG_DIR": f"{d}/cfg"}
        c = guards.context(env, f"{ch}/clusters/{CID}/wt/{TID}")
        for top in (f"{d}/CHPROBE", f"{os.path.realpath(d)}/Chprobe"):
            # on the default (case-insensitive) volume this is the same directory; on a
            # case-sensitive one it is another, and the refusal costs nothing
            assert _refused_as(_write(f"{top}/hooks/session/pre-push", c), "pinned_hooks")
            assert _refused_as(_bash(f"echo x > {top}/cluster.db", c), "cluster_home")
        assert _refused_as(_write(f"{d}/CFG/settings.json", c), "claude_config")
        assert _write(f"{ch}/clusters/{CID}/wt/{TID}/a.py", c) is None
