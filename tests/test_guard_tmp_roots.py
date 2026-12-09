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


def _ctx(paths: dict[str, str], role: str = "worker", **extra: str) -> guards.Context:
    branch = f"work/{CID}/{TID}" if role in ("worker", "integrator") else f"cluster/{CID}"
    env = {"CLUSTER_ROLE": role, "CLUSTER_SESSION": "s-00000001", "CLUSTER_HOME": paths["ch"],
           "CLUSTER_BRANCH": branch, "HOME": paths["home"], **extra}
    base = f"{paths['ch']}/clusters/{CID}"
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
