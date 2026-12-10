"""The write guard's temp roots (design 3.7, 6) on a host whose temp directories are symlinks

On macOS `/tmp` is a link to `/private/tmp` and `/var` to `/private/var`, and the per-user
temp directory (`$TMPDIR`) is `/var/folders/<x>/<y>/T`. The guard rechecks a write by its real
path, so the roots must be resolved the same way, and the per-user directory is a root only
when it comes from the platform (not from `$TMPDIR`) and has the expected shape and owner.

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
#: The real `_user_temp`, before a fixture replaces it
REAL_USER_TEMP = guards._user_temp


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
    monkeypatch.setattr(guards, "_user_temp", lambda: guards.checked_user_temp(
        paths["user_t"], folders=paths["folders"]), raising=False)
    return paths


def _ctx(paths: dict[str, str], role: str = "worker", ch: str | None = None, **extra: str
         ) -> guards.Context:
    branch = f"work/{CID}/{TID}" if role in ("worker", "integrator") else f"cluster/{CID}"
    ch = ch or paths["ch"]
    env = {"CLUSTER_ROLE": role, "CLUSTER_SESSION": "s-00000001", "CLUSTER_HOME": ch,
           "CLUSTER_BRANCH": branch, "HOME": paths["home"], **extra}
    base = f"{ch}/clusters/{CID}"
    return guards.context(env, f"{base}/wt/{TID}" if role in ("worker", "integrator")
                          else f"{base}/clone")


def _write(path: str, c: guards.Context) -> str | None:
    refusal = guards.decide("Write", {"file_path": path, "content": "x"}, c).refusal
    return refusal.rule if refusal else None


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


def test_a_link_from_the_real_root_back_out_is_refused(layout):
    c = _ctx(layout)
    Path(layout["root"], "private", "tmp", "up").symlink_to("..")
    assert _write(f"{layout['tmp']}/up/x", c) == "write_outside"
    assert _write(f"{layout['root']}/private/tmp/up/x", c) == "write_outside"


# -- the per-user temp dir: only the platform's, only with the right shape and owner


def test_the_per_user_temp_dir_is_accepted_with_its_shape_and_owner(layout):
    assert guards.checked_user_temp(layout["user_t"] + "/", folders=layout["folders"]) == (
        layout["user_t"])


def test_a_per_user_temp_dir_that_is_a_link_elsewhere_is_not_a_root(layout):
    t = Path(layout["user_t"])
    t.rmdir()
    t.symlink_to(layout["home"])
    assert guards.checked_user_temp(layout["user_t"], folders=layout["folders"]) is None


def test_a_per_user_temp_dir_linked_to_another_T_shaped_dir_must_still_be_ours(layout):
    other = Path(layout["folders"], "zz", "yy", "T")
    other.mkdir(parents=True, mode=0o700)
    assert guards.checked_user_temp(str(other), folders=layout["folders"],
                                    uid=os.getuid() + 1) is None


@pytest.mark.parametrize("shape", ["ab/cd", "ab/cd/C", "ab/T", "ab/cd/T/x", "ab/cd/e/T"])
def test_a_per_user_temp_dir_of_another_shape_is_not_a_root(layout, shape):
    p = Path(layout["folders"], shape)
    p.mkdir(parents=True, exist_ok=True, mode=0o700)
    assert guards.checked_user_temp(str(p), folders=layout["folders"]) is None


def test_a_shared_per_user_temp_dir_is_not_a_root(layout):
    Path(layout["user_t"]).chmod(0o777)
    assert guards.checked_user_temp(layout["user_t"], folders=layout["folders"]) is None


def test_a_missing_or_relative_per_user_temp_dir_is_not_a_root(layout):
    assert guards.checked_user_temp(layout["folders"] + "/q/r/T",
                                    folders=layout["folders"]) is None
    assert guards.checked_user_temp("var/folders/ab/cd/T", folders=layout["folders"]) is None
    assert guards.checked_user_temp("", folders=layout["folders"]) is None


def test_the_hook_environment_cannot_widen_the_write_area(layout, tmp_path):
    """$TMPDIR (or TMP / TEMP) pointed at the home is not a root: the guard never reads it"""
    for key in ("TMPDIR", "TMP", "TEMP"):
        c = _ctx(layout, **{key: layout["home"]})
        assert _write(f"{layout['home']}/.bashrc", c) == "write_outside"
        assert _bash(f"echo x > {layout['home']}/.bashrc", c) == "write_outside"


def test_without_a_per_user_temp_dir_only_the_fixed_roots_count(layout, monkeypatch):
    monkeypatch.setattr(guards, "_user_temp", lambda: None)
    c = _ctx(layout)
    assert _write(f"{layout['tmp']}/x", c) is None
    assert _write(f"{layout['user_t']}/x", c) == "write_outside"


def test_temp_roots_holds_each_root_and_its_real_path(layout):
    roots = guards.temp_roots((layout["tmp"], layout["var_tmp"]), layout["user_t"])
    r = layout["root"]
    assert roots == (layout["tmp"], f"{r}/private/tmp", layout["var_tmp"], f"{r}/private/var/tmp",
                     layout["user_t"], f"{r}/private/var/folders/ab/cd/T")


def test_temp_roots_of_unlinked_roots_are_the_roots():
    assert guards.temp_roots(("/no/such/tmp",), None) == ("/no/such/tmp",)


# -- the real _user_temp, run on every host with the platform faked: $TMPDIR never counts


@pytest.fixture
def fake_darwin(layout, monkeypatch):
    """The real `_user_temp` on a faked macOS whose confstr names the layout's `T`"""
    asked: list[int] = []

    def confstr(name: int | str) -> str:
        asked.append(name)  # type: ignore[arg-type]
        return layout["user_t"] + "/"

    monkeypatch.setattr(guards, "_user_temp", REAL_USER_TEMP)
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(os, "confstr", confstr)
    monkeypatch.setattr(guards, "_DARWIN_FOLDERS", layout["folders"])
    REAL_USER_TEMP.cache_clear()
    yield asked
    REAL_USER_TEMP.cache_clear()


HOSTILE = {"TMPDIR": "{home}", "TMP": "{home}", "TEMP": "{home}"}


def test_user_temp_asks_the_platform_and_ignores_the_environment(fake_darwin, layout,
                                                                 monkeypatch):
    for key, value in HOSTILE.items():
        monkeypatch.setenv(key, value.format(**layout))
    assert guards._user_temp() == layout["user_t"]
    assert fake_darwin == [guards._CS_DARWIN_USER_TEMP_DIR]
    c = _ctx(layout, **{k: v.format(**layout) for k, v in HOSTILE.items()})
    assert _write(f"{layout['user_t']}/x", c) is None
    assert _write(f"{layout['home']}/.bashrc", c) == "write_outside"
    assert _bash(f"echo x > {layout['home']}/.bashrc", c) == "write_outside"


def test_user_temp_without_confstr_does_not_fall_back_to_tmpdir(fake_darwin, layout,
                                                               monkeypatch):
    def broken(name: int | str) -> str:
        raise ValueError("unrecognized configuration name")

    monkeypatch.setattr(os, "confstr", broken)
    monkeypatch.setenv("TMPDIR", layout["user_t"])
    assert guards._user_temp() is None
    assert _write(f"{layout['user_t']}/x", _ctx(layout)) == "write_outside"


def test_user_temp_on_another_platform_is_none(fake_darwin, layout, monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    assert guards._user_temp() is None


def test_user_temp_replaced_by_a_link_is_refused(fake_darwin, layout):
    t = Path(layout["user_t"])
    t.rmdir()
    t.symlink_to(layout["home"])
    assert guards._user_temp() is None
    assert _write(f"{layout['user_t']}/.bashrc", _ctx(layout)) == "write_outside"


def test_user_temp_shared_or_not_ours_is_refused(fake_darwin, layout, monkeypatch):
    Path(layout["user_t"]).chmod(0o777)
    assert guards._user_temp() is None
    Path(layout["user_t"]).chmod(0o700)
    REAL_USER_TEMP.cache_clear()
    monkeypatch.setattr(os, "getuid", lambda: 4242424)
    assert guards._user_temp() is None


@pytest.mark.parametrize("shape", ["ab/cd/C", "ab/T", "ab/cd/e/T"])
def test_user_temp_of_another_shape_is_refused(fake_darwin, layout, monkeypatch, shape):
    other = Path(layout["folders"], shape)
    other.mkdir(parents=True, exist_ok=True, mode=0o700)
    monkeypatch.setattr(os, "confstr", lambda name: str(other) + "/")
    assert guards._user_temp() is None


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
    assert _write(path, c) == expected
    edit = guards.decide("Edit", {"file_path": path, "old_string": "a", "new_string": "b"}, c)
    assert edit.refusal and edit.refusal.rule == expected
    assert _bash(f"echo x > {path}", c) == expected
    assert _bash(f"cp /dev/null {path}", c) == expected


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
           "HOME": "/Users/u"}
    return guards.context(env, f"/Users/u/.cluster/clusters/{CID}/wt/{TID}")


@darwin
def test_darwin_user_temp_comes_from_the_platform_not_tmpdir(monkeypatch):
    platform = os.confstr(guards._CS_DARWIN_USER_TEMP_DIR) or ""
    assert platform.startswith("/var/folders/")
    monkeypatch.setenv("TMPDIR", "/Users/u")
    guards._user_temp.cache_clear()
    try:
        assert guards._user_temp() == platform.rstrip("/")
    finally:
        guards._user_temp.cache_clear()


@darwin
def test_darwin_ordinary_temp_writes_are_allowed():
    c = _real_ctx()
    user_t = (os.confstr(guards._CS_DARWIN_USER_TEMP_DIR) or "").rstrip("/")
    assert user_t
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
               "CLUSTER_HOME": given, "CLUSTER_BRANCH": f"work/{CID}/{TID}",
               "HOME": "/Users/u", "CLAUDE_CONFIG_DIR": f"{given}/cfg"}
        c = guards.context(env, f"{given}/clusters/{CID}/wt/{TID}")
        for top in (given, real):
            assert _write(f"{top}/hooks/session/pre-push", c) == "pinned_hooks"
            assert _bash(f"echo x > {top}/cluster.db", c) == "cluster_home"
            assert _write(f"{top}/cfg/projects/p/s.jsonl", c) == "transcripts"
            assert _write(f"{top}/clusters/{CID}/wt/{TID}/a.py", c) is None


# -- case and Unicode normalization: macOS volumes ignore both by default, so every refusal
#    compares a folded key; an allow never does (a case-sensitive volume stays exact)


@pytest.fixture
def folding(layout, monkeypatch):
    """The layout on a faked macOS: `context()` turns folding on"""
    monkeypatch.setattr(sys, "platform", "darwin")
    names, c = _protected(layout)
    assert c.fold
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
        assert _write(path, c) == expected, path
        edit = guards.decide("Edit", {"file_path": path, "old_string": "a", "new_string": "b"},
                             c)
        assert edit.refusal and edit.refusal.rule == expected, path
        assert _bash(f"echo x > {path}", c) == expected, path
        assert _bash(f"cp /etc/hosts {path}", c) == expected, path


@pytest.mark.parametrize("spelling", ["given", "real"])
def test_a_case_variant_of_the_config_dir_is_refused(folding, spelling):
    names, c = folding
    top = f"{names[spelling]}/CFG"
    assert _write(f"{top}/settings.json", c) == "claude_config"
    assert _bash(f"echo x > {top}/settings.json", c) == "claude_config"
    assert _write(f"{top}/Projects/p/x.jsonl", c) == "transcripts"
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
    assert _write(f"{layout['tmp']}/l/session/pre-push", c) == "pinned_hooks"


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


def test_an_nfd_spelling_of_a_protected_dir_is_refused(layout, monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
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


def test_without_folding_case_variants_are_other_paths(layout, monkeypatch):
    """Linux: a case variant is another directory, judged as written"""
    monkeypatch.setattr(sys, "platform", "linux")
    names, c = _protected(layout)
    assert not c.fold
    assert _write(f"{names['given']}/CH/cluster.db", c) is None  # a temp file, not the db
    assert _write(f"{names['given']}/ch/cluster.db", c) == "cluster_home"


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
            assert _write(f"{top}/hooks/session/pre-push", c) == "pinned_hooks"
            assert _bash(f"echo x > {top}/cluster.db", c) == "cluster_home"
        assert _write(f"{d}/CFG/settings.json", c) == "claude_config"
        assert _write(f"{ch}/clusters/{CID}/wt/{TID}/a.py", c) is None


# -- folding is additive: whatever the exact comparison refuses stays refused with it on


def _both(layout, monkeypatch, ch: str) -> tuple[guards.Context, guards.Context]:
    """The same session without folding (Linux) and with it (macOS)"""
    monkeypatch.setattr(sys, "platform", "linux")
    exact = _ctx(layout, ch=ch, CLAUDE_CONFIG_DIR=f"{layout['tmp']}/cfg")
    monkeypatch.setattr(sys, "platform", "darwin")
    folded = _ctx(layout, ch=ch, CLAUDE_CONFIG_DIR=f"{layout['tmp']}/cfg")
    assert folded.fold and not exact.fold
    return exact, folded


def test_a_glob_class_keeps_its_meaning_when_folding(layout, monkeypatch):
    names, _ = _protected(layout)
    exact, folded = _both(layout, monkeypatch, f"{names['given']}/ch")
    for pattern in ("[!A-Z]luster.db", "[^A-Z]luster.db", "[!X]luster.db", "[a-c]luster.db",
                    "[A-c]luster.db", "c[!L]uster.db", "*.db"):
        command = f"cat {names['given']}/ch/{pattern}"
        assert _bash(command, exact) == "cluster_home", pattern
        assert _bash(command, folded) == "cluster_home", pattern
    # folding adds: a class in another case reaches the database too
    assert _bash(f"cat {names['given']}/ch/[C]luster.db", exact) is None
    assert _bash(f"cat {names['given']}/ch/[C]luster.db", folded) == "cluster_home"


def test_an_unreadable_glob_is_refused(layout, monkeypatch):
    exact, folded = _both(layout, monkeypatch, f"{layout['tmp']}/ch")
    for c in (exact, folded):
        assert _bash(f"cat {layout['tmp']}/ch/[z-a]x", c) == "path_unreadable"


def test_a_combining_mark_after_the_home_does_not_hide_it(layout, monkeypatch):
    ch = f"{layout['tmp']}/che"
    exact, folded = _both(layout, monkeypatch, ch)
    for text in (f"open('{ch}́')", f"open('{ch}́/x')", f"x={ch}̧́"):
        assert guards.mention_rule(text, exact) == "cluster_home", ascii(text)
        assert guards.mention_rule(text, folded) == "cluster_home", ascii(text)


def test_folding_refuses_everything_the_exact_comparison_refuses(layout, monkeypatch):
    names, _ = _protected(layout)
    g, r = names["given"], names["real"]
    exact, folded = _both(layout, monkeypatch, f"{g}/ch")
    paths = [f"{top}/{rel}" for top in (g, r) for rel, _ in PROTECTED]
    paths += [f"{g}/ch/hooks/x́", f"{g}/ch́/cluster.db", f"{g}/ché/x",
              f"{g}/ch/clusters/{CID}/wt/{TID}/.claude/settings.json",
              f"{g}/ch/clusters/{CID}/wt/{TID}/.git/hooks/pre-push",
              f"{layout['home']}/.ssh/id", f"{layout['home']}/.bashrc", "/etc/gitconfig"]
    commands = [f"echo x > {p}" for p in paths] + [f"cat {p}" for p in paths] + [
        f"ln {g}/ch/hooks/session/pre-push {g}/hl", f"ln -s {g}/ch/hooks {g}/l",
        f"cp /etc/hosts {g}/ch/cluster.db", f"grep -r x {g}/cfg",
        f"cat {g}/ch/[!A-Z]luster.db", f"cat {g}/cfg/projects/[!A-Z]/s.jsonl",
        f"python3 -c \"open('{g}/ch́/x','w')\""]
    refused = 0
    for p in paths:
        for tool in ("Write", "Read"):
            before = guards.decide(tool, {"file_path": p, "content": "x"}, exact).refusal
            after = guards.decide(tool, {"file_path": p, "content": "x"}, folded).refusal
            if before:
                refused += 1
                assert after, (tool, ascii(p))
    for command in commands:
        if _bash(command, exact):
            refused += 1
            assert _bash(command, folded), ascii(command)
    assert refused > 40
