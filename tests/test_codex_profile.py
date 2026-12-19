"""Codex session `CODEX_HOME`, OS permission profile, own-ref / git-dir grants, `session_tmp`
(`TMPDIR`), and environment construction (piece 5 of the Codex vendor split)."""

import json
import os
import re
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest

from cluster import guards, harness
from cluster.vendors import codex, holder

CID, TASK, SID = "k-0123abcd", "t-1", "s-0000aaaa"


def spec(cluster_home: Path | str, role: str = "worker", user_home: str | None = None) -> dict:
    home = user_home or os.environ["HOME"]
    branch = f"work/{CID}/{TASK}" if role in guards.PUSHERS else f"cluster/{CID}"
    ctx = guards.context(holder.identity_env(str(cluster_home), SID, role, branch, home))
    return {"vendor": "codex", "role": role, "session_id": SID, "cluster_id": CID,
            "cluster_home": str(cluster_home), "user_home": home, "branch": branch,
            "cwd": ctx.own[0], "cluster_bin": "cluster", "model": "gpt-test",
            "effort": "low", "system_prompt": "ROLE-PROMPT-MARK",
            "dir": str(codex.session_dir(cluster_home, CID, SID)),
            "transcript": str(codex.transcript_path(cluster_home, CID, SID))}


def _worktree(cluster_home: Path, s: dict) -> Path:
    """The clone and the task's worktree, as the cluster makes them"""
    genv = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}
    clone = Path(cluster_home) / "clusters" / CID / "clone"
    clone.mkdir(parents=True)
    for argv in (["init", "-q", "-b", "main"],
                 ["-c", "user.name=t", "-c", "user.email=t@invalid", "commit", "-q",
                  "--allow-empty", "-m", "i"],
                 ["worktree", "add", "-q", "-b", f"work/{CID}/{TASK}", s["cwd"]]):
        subprocess.run(["git", *argv], cwd=clone, env=genv, check=True)
    return clone


def _grant(s: dict, tmp_path: Path) -> list[str]:
    home = tmp_path / "codex-home"
    home.mkdir(exist_ok=True)
    text = codex.config_toml(s, home)
    return [line.split(" = ")[0].strip('"') for line in text.splitlines()
            if line.endswith('= "write"') and "/.git/worktrees/" in line]


def _modes(s: dict, tmp_path: Path) -> dict[str, str]:
    home = tmp_path / "codex-home"
    home.mkdir(exist_ok=True)
    text = codex.config_toml(s, home)
    parsed = tomllib.loads(text)
    fs = parsed["permissions"][codex.PROFILE]["filesystem"]
    assert all(isinstance(k, str) and isinstance(v, str) for k, v in fs.items())
    return fs


def _store(cluster_home: Path) -> list[str]:
    real = os.path.realpath(cluster_home)
    return [f"{real}/cluster.db{x}" for x in codex.STORE_FILES]


def _write_catalog(codex_dir: Path, models: list[dict] | None = None) -> None:
    codex_dir.mkdir(parents=True, exist_ok=True)
    items = models if models is not None else [{"slug": "gpt-test", "tool_mode": "code"}]
    (codex_dir / codex.MODELS_CACHE).write_text(json.dumps({"models": items}))


# -- the session's CODEX_HOME


def test_the_codex_home_links_the_login_and_runs_every_model_direct(cluster_home):
    s = spec(cluster_home)
    user = Path(s["user_home"]) / ".codex"
    _write_catalog(user)
    (user / "auth.json").write_text("{}")
    home = Path(s["dir"]) / "home"
    codex.write_home(home, s, '{"hooks": {}}')
    assert (home / "auth.json").is_symlink()
    assert os.readlink(home / "auth.json") == str(user / "auth.json")
    assert (home / "hooks.json").read_text() == '{"hooks": {}}'
    assert codex.zdotdir(home).is_dir()
    catalog = json.loads((home / "model_catalog.json").read_text())
    assert [m["tool_mode"] for m in catalog["models"]] == ["direct"]
    config = (home / "config.toml").read_text()
    parsed = tomllib.loads(config)
    assert parsed["default_permissions"] == codex.PROFILE
    for line in ('trust_level = "untrusted"', 'web_search = "disabled"', "view_image = false",
                 "allow_login_shell = false", "shell_snapshot = false",
                 f'set = {{ ZDOTDIR = "{home}/zdotdir" }}', '"BASH_ENV", "ENV"',
                 f'"{user}" = "deny"', f'"{codex.codex_root(cluster_home)}" = "deny"',
                 'default_permissions = "cluster"', "check_for_update_on_startup = false"):
        assert line in config
    assert json.loads((user / "models_cache.json").read_text())["models"][0]["tool_mode"] \
        == "code"  # the user's own catalog is untouched
    (user / "models_cache.json").unlink()
    with pytest.raises(holder.HolderError) as e:
        codex.write_home(home, s, "{}")
    assert e.value.code == "codex_catalog_missing"


def test_a_user_codex_home_elsewhere_is_the_one_linked_copied_and_denied(cluster_home, tmp_path):
    """The supervisor's CODEX_HOME (verifier F8): the session's login links to it, its
    catalog is the one copied, and the profile denies it as it denies `~/.codex`"""
    mine = tmp_path / "my-codex"
    _write_catalog(mine, [{"slug": "elsewhere"}])
    s = {**spec(cluster_home), "guard": {"CODEX_HOME": str(mine)}}
    home = tmp_path / "session-home"
    codex.write_home(home, s, "{}")
    assert os.readlink(home / codex.LOGIN_FILE) == str(mine / codex.LOGIN_FILE)
    catalog = json.loads((home / codex.CATALOG_FILE).read_text())
    assert [m["slug"] for m in catalog["models"]] == ["elsewhere"]
    text = codex.config_toml(s, home)
    assert f'"{mine}" = "deny"' in text
    assert f'"{os.environ["HOME"]}/.codex" = "deny"' in text
    # no CODEX_HOME: ~/.codex, as before
    assert codex.user_codex(spec(cluster_home)) == Path(os.environ["HOME"]) / ".codex"


def test_write_home_relinks_auth_when_codex_home_changes(cluster_home, tmp_path):
    """Re-running `write_home` on resume after `CODEX_HOME` or `user_home` changes updates
    `home/auth.json` even when the existing symlink is dangling"""
    first = tmp_path / "codex-one"
    second = tmp_path / "codex-two"
    _write_catalog(first, [{"slug": "m1"}])
    _write_catalog(second, [{"slug": "m2"}])
    home = tmp_path / "session-home"
    s1 = {**spec(cluster_home), "guard": {"CODEX_HOME": str(first)}}
    codex.write_home(home, s1, "{}")
    # dangling symlink (first/auth.json was never created)
    assert (home / codex.LOGIN_FILE).is_symlink()
    assert os.readlink(home / codex.LOGIN_FILE) == str(first / codex.LOGIN_FILE)
    s2 = {**spec(cluster_home), "guard": {"CODEX_HOME": str(second)}}
    codex.write_home(home, s2, "{}")
    assert os.readlink(home / codex.LOGIN_FILE) == str(second / codex.LOGIN_FILE)


def test_toml_encoding_handles_non_bmp_unicode_and_del(cluster_home, tmp_path):
    """TOML 1.0 forbids UTF-16 surrogate pairs (`json.dumps` for U+10000..U+10FFFF) and
    unescaped U+007F (DEL); paths and hook keys holding them must round-trip cleanly"""
    weird_codex = tmp_path / "codex-\U0001f680-\x7f"
    s = {**spec(cluster_home), "guard": {"CODEX_HOME": str(weird_codex)}}
    home = tmp_path / "home-\U0001f680"
    home.mkdir()
    text = codex.config_toml(s, home)
    parsed = tomllib.loads(text)
    assert parsed["model_catalog_json"] == str(home / codex.CATALOG_FILE)
    fs = parsed["permissions"][codex.PROFILE]["filesystem"]
    assert fs[str(weird_codex)] == "deny"
    key = "PreToolUse:\U0001f680:\x7f"
    digest = "hash-\U0001f680-\x7f"
    trust = tomllib.loads(codex.trust_toml([{"key": key, "currentHash": digest}]))
    assert trust == {"hooks": {"state": {key: {"trusted_hash": digest}}}}


def test_trust_toml_emits_trusted_hashes_and_skips_incomplete_entries():
    text = codex.trust_toml([
        {"key": "PreToolUse:0", "currentHash": "abc123"},
        {"key": "missing-hash"},
        {"currentHash": "missing-key"},
        {"key": 123, "currentHash": "non-str-key"},
    ])
    parsed = tomllib.loads(text)
    assert parsed == {"hooks": {"state": {"PreToolUse:0": {"trusted_hash": "abc123"}}}}
    assert codex.trust_toml([]) == ""


# -- own_git_dir: layout-verified worktree git dir grants


def test_a_workers_grant_is_the_git_dir_the_cluster_made_for_its_worktree(cluster_home, tmp_path):
    s = spec(cluster_home)
    clone = _worktree(cluster_home, s)
    expected = os.path.realpath(clone / ".git" / "worktrees" / TASK)
    assert _grant(s, tmp_path) == [expected]
    # an integrator pushes too and receives the same own git-dir grant
    assert codex.own_git_dir({**s, "role": "integrator"}) == expected
    # a session that does not commit has no grant, and its tree is not read
    lead = spec(cluster_home, "lead")
    assert _grant(lead, tmp_path) == []


@pytest.mark.parametrize("target", ["ssh", "other_clone", "other_task", "relative"])
def test_a_gitfile_pointing_elsewhere_is_a_tampered_tree(cluster_home, tmp_path, target):
    s = spec(cluster_home)
    clone = _worktree(cluster_home, s)
    elsewhere = {
        "ssh": tmp_path / "dot-ssh",
        "other_clone": Path(cluster_home) / "clusters" / "k-0badbad0" / "clone" / ".git",
        "other_task": clone / ".git" / "worktrees" / "t-2",
        "relative": Path("../../clone/.git/worktrees") / TASK,
    }[target]
    if elsewhere.is_absolute():
        elsewhere.mkdir(parents=True, exist_ok=True)
    (Path(s["cwd"]) / ".git").write_text(f"gitdir: {elsewhere}\n")
    with pytest.raises(holder.HolderError) as e:
        _grant(s, tmp_path)
    assert e.value.code == "codex_tree_tampered", e.value.detail


def test_a_gitfile_that_is_a_link_or_a_directory_is_a_tampered_tree(cluster_home, tmp_path):
    s = spec(cluster_home)
    clone = _worktree(cluster_home, s)
    gitfile = Path(s["cwd"]) / ".git"
    real = tmp_path / "gitfile"
    real.write_text(gitfile.read_text())
    gitfile.unlink()
    gitfile.symlink_to(real)  # the same text, through a link
    with pytest.raises(holder.HolderError):
        _grant(s, tmp_path)
    gitfile.unlink()
    gitfile.mkdir()  # a repository of its own, its config planting a program
    marker = tmp_path / "fsmonitor-ran"
    (gitfile / "config").write_text(f"[core]\n\tfsmonitor = touch {marker}\n")
    (gitfile / "HEAD").write_text("ref: refs/heads/main\n")
    with pytest.raises(holder.HolderError):
        _grant(s, tmp_path)
    assert not marker.exists()  # the holder runs no git in the tree
    assert clone.exists()


def test_a_gitfile_or_back_pointer_with_nul_or_oversized_is_tampered(cluster_home):
    s = spec(cluster_home)
    clone = _worktree(cluster_home, s)
    gitfile = Path(s["cwd"]) / ".git"
    original = gitfile.read_text()
    gitfile.write_bytes(original.rstrip("\n").encode() + b"\x00\n")
    with pytest.raises(holder.HolderError) as e:
        codex.own_git_dir(s)
    assert e.value.code == "codex_tree_tampered"
    gitfile.write_text("gitdir: /" + "a" * (codex.GITFILE_MAX + 10) + "\n")
    with pytest.raises(holder.HolderError) as e:
        codex.own_git_dir(s)
    assert e.value.code == "codex_tree_tampered"
    gitfile.write_text(original)
    back = clone / ".git" / "worktrees" / TASK / "gitdir"
    back.write_bytes(back.read_bytes().rstrip(b"\n") + b"\x00\n")
    with pytest.raises(holder.HolderError) as e:
        codex.own_git_dir(s)
    assert e.value.code == "codex_tree_tampered"


def test_a_worker_tree_with_no_git_dir_has_no_grant(cluster_home, tmp_path):
    s = spec(cluster_home)
    Path(s["cwd"]).mkdir(parents=True)
    assert _grant(s, tmp_path) == []


@pytest.mark.parametrize("component", ["clusters", "cluster", "clone", "dotgit", "worktrees",
                                       "gitdir", "wt", "tree"])
def test_a_link_anywhere_on_the_granted_path_is_a_tampered_tree(cluster_home, tmp_path, component):
    """Each component from the cluster home down is a real directory: one moved away and
    replaced by a link to it (the same content) is refused, never followed"""
    s = spec(cluster_home)
    clone = _worktree(cluster_home, s)
    path = {"clusters": Path(cluster_home) / "clusters", "cluster": clone.parent,
            "clone": clone, "dotgit": clone / ".git", "worktrees": clone / ".git" / "worktrees",
            "gitdir": clone / ".git" / "worktrees" / TASK, "wt": clone.parent / "wt",
            "tree": Path(s["cwd"])}[component]
    moved = tmp_path / "moved"
    path.rename(moved)
    path.symlink_to(moved)
    with pytest.raises(holder.HolderError) as e:
        _grant(s, tmp_path)
    assert e.value.code == "codex_tree_tampered"


@pytest.mark.parametrize("cmd", [
    "rm {wt}/.git", "echo 'gitdir: /x' > {wt}/.git", "ln -sf /x {wt}/.git", "mv .git g",
    "rm -rf .git", "ln -s /x {cl}/.git/worktrees/t-1/foo", "rm -rf {cl}/.git/worktrees",
    "echo x > {cl}/.git/worktrees/t-1/gitdir", "mv {cl}/.git {cl}/g",
    "ln -s /x {ch}/clusters/k-0123abcd/wt", "rm -rf {ch}/clusters"])
def test_the_guard_refuses_a_worker_replacing_any_component_of_the_grant(cluster_home, cmd):
    """The grant is checked when the profile is built and before every turn; between, the
    guard (both gates) keeps a worker from swapping a component for a link"""
    s = spec(cluster_home)
    ch = str(cluster_home)
    cl = f"{ch}/clusters/{CID}/clone"
    ctx = guards.context(holder.identity_env(ch, SID, "worker", s["branch"], s["user_home"]))
    d = guards.decide("Bash", {"command": cmd.format(wt=s["cwd"], cl=cl, ch=ch)}, ctx)
    assert d.refusal is not None, cmd


@pytest.mark.parametrize("other", ["t-12", "t-10", "t-1x"])
def test_another_tasks_git_dir_is_never_granted(cluster_home, other):
    s = spec(cluster_home)
    clone = _worktree(cluster_home, s)
    git = clone / ".git" / "worktrees"
    o = git / other
    o.mkdir()
    (o / "gitdir").write_text(f"{cluster_home}/clusters/{CID}/wt/{other}/.git\n")
    (Path(s["cwd"]) / ".git").write_text(f"gitdir: {o}\n")
    with pytest.raises(holder.HolderError) as e:
        codex.own_git_dir(s)
    assert e.value.code == "codex_tree_tampered"


def test_a_suffixed_git_dir_of_this_tree_is_granted(cluster_home):
    """git's own suffix on a reused name (`t-12` for task t-1): granted when its back-pointer
    names this tree"""
    s = spec(cluster_home)
    clone = _worktree(cluster_home, s)
    g = clone / ".git" / "worktrees"
    (g / TASK).rename(g / f"{TASK}2")
    (Path(s["cwd"]) / ".git").write_text(f"gitdir: {g / (TASK + '2')}\n")
    assert codex.own_git_dir(s) == os.path.realpath(g / f"{TASK}2")


def test_a_suffixed_git_dir_that_is_another_tasks_name_is_refused(cluster_home):
    """`worktrees/t-12` whose back-pointer names t-1's tree, while task t-12's worktree
    exists: the name is t-12's (verifier pass 2, F3 edge). The cluster records no git dir
    name: a suffix is taken only when no task has it as its own name"""
    s = spec(cluster_home)
    clone = _worktree(cluster_home, s)
    g = clone / ".git" / "worktrees"
    (g / TASK).rename(g / f"{TASK}2")
    (Path(s["cwd"]) / ".git").write_text(f"gitdir: {g / (TASK + '2')}\n")
    assert codex.own_git_dir(s)  # no task t-12: git's own suffix
    (Path(cluster_home) / "clusters" / CID / "wt" / f"{TASK}2").mkdir()
    with pytest.raises(holder.HolderError) as e:
        codex.own_git_dir(s)
    assert e.value.code == "codex_tree_tampered"


@pytest.mark.parametrize("bad", ["link", "missing", "other", "relative"])
def test_a_git_dir_whose_back_pointer_is_not_this_trees_is_refused(cluster_home, tmp_path,
                                                                    monkeypatch, bad):
    s = spec(cluster_home)
    clone = _worktree(cluster_home, s)
    back = clone / ".git" / "worktrees" / TASK / "gitdir"
    if bad == "link":
        real = tmp_path / "gitdir"
        real.write_text(back.read_text())
        back.unlink()
        back.symlink_to(real)
    elif bad == "missing":
        back.unlink()
    elif bad == "relative":
        back.write_text(".git\n")
        monkeypatch.chdir(s["cwd"])  # even from the tree, a relative back-pointer is refused
    else:
        back.write_text(f"{tmp_path}/elsewhere/.git\n")
    with pytest.raises(holder.HolderError) as e:
        codex.own_git_dir(s)
    assert e.value.code == "codex_tree_tampered"


@pytest.mark.parametrize("which", ["cwd", "gitfile", "back_pointer"])
def test_a_symlink_outside_cluster_home_to_the_real_tree_or_gitdir_is_tampered(
        cluster_home, tmp_path, which):
    """`own_git_dir` requires written paths (`cwd`, gitfile target, back-pointer) to match a
    `<cluster_home_spelling>` layout path, never a symlink outside `cluster_home` pointing to
    the same real directory (which could later be retargeted to a rogue gitdir)"""
    s = spec(cluster_home)
    clone = _worktree(cluster_home, s)
    fake = tmp_path / "outside-fake"
    fake.mkdir()
    real_gitdir = clone / ".git" / "worktrees" / TASK
    if which == "cwd":
        alias = fake / TASK
        alias.symlink_to(s["cwd"])
        s = {**s, "cwd": str(alias)}
    elif which == "gitfile":
        alias = fake / TASK
        alias.symlink_to(real_gitdir)
        (Path(s["cwd"]) / ".git").write_text(f"gitdir: {alias}\n")
    else:
        alias = fake / "wt-link"
        alias.symlink_to(s["cwd"])
        (real_gitdir / "gitdir").write_text(f"{alias}/.git\n")
    with pytest.raises(holder.HolderError) as e:
        codex.own_git_dir(s)
    assert e.value.code == "codex_tree_tampered"


def test_own_git_dir_accepts_worktree_under_symlinked_cluster_home(tmp_path):
    """When `CLUSTER_HOME` itself lies under a symlinked root (e.g. macOS `/tmp` ->
    `/private/tmp`), `own_git_dir` accepts paths written with either spelling of
    `cluster_home`"""
    root = Path(os.path.realpath(tmp_path))
    real_dir = root / "real"
    real_dir.mkdir()
    lnk = root / "lnk"
    lnk.symlink_to(real_dir)
    ch_lit = lnk / "ch"
    s = spec(ch_lit)
    clone = _worktree(ch_lit, s)
    expected = os.path.realpath(clone / ".git" / "worktrees" / TASK)
    assert codex.own_git_dir(s) == expected
    # gitfile and back-pointer written with the literal symlinked cluster_home spelling too
    (Path(s["cwd"]) / ".git").write_text(
        f"gitdir: {ch_lit}/clusters/{CID}/clone/.git/worktrees/{TASK}\n")
    (clone / ".git" / "worktrees" / TASK / "gitdir").write_text(
        f"{ch_lit}/clusters/{CID}/wt/{TASK}/.git\n")
    assert codex.own_git_dir(s) == expected


# -- real_dirs_below


def test_real_dirs_below_rejects_bad_components_files_and_links(tmp_path):
    root = os.path.realpath(tmp_path)
    (Path(root) / "a" / "b").mkdir(parents=True)
    (Path(root) / "file").write_text("x")
    (Path(root) / "lnk").symlink_to(Path(root) / "a")
    assert codex.real_dirs_below(root, ["a", "b"]) == f"{root}/a/b"
    for bad in ([""], ["."], [".."], ["a", ".."], ["a/b"], ["a\x00b"], ["file"], ["lnk"],
                ["lnk", "b"], ["missing"]):
        assert codex.real_dirs_below(root, bad) is None, bad


# -- the profile writes only the session's own places


def test_a_workers_profile_writes_its_tree_its_git_and_the_store_only(cluster_home, tmp_path):
    s = spec(cluster_home)
    clone = _worktree(cluster_home, s)
    subprocess.run(["git", "-C", str(clone), "update-ref", "refs/remotes/origin/main", "HEAD"],
                   check=True, env={**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null"})
    git = os.path.realpath(clone / ".git")
    modes = _modes(s, tmp_path)
    writes = sorted(p for p, m in modes.items() if m == "write")
    assert modes[str(cluster_home)] == "read"
    assert writes == sorted([
        *_store(cluster_home), f"{git}/worktrees/{TASK}", f"{git}/objects",
        # its own branch's ref and reflog as files, never the cluster's `work/<cid>` dir
        *(f"{git}/{base}/work/{CID}/{TASK}{x}" for base in ("refs/heads", "logs/refs/heads")
          for x in ("", ".lock")),
        f"{git}/refs/remotes/origin", f"{git}/logs/refs/remotes/origin", f"{git}/FETCH_HEAD"])
    # inside the granted git dir, what git reads configuration or the common dir from: read
    for name in codex.GIT_DIR_READ:
        assert modes[f"{git}/worktrees/{TASK}/{name}"] == "read", name


@pytest.mark.parametrize("role", ["lead", "reviewer"])
def test_a_session_that_does_not_push_writes_the_store_only(cluster_home, tmp_path, role):
    s = spec(cluster_home, role)
    _worktree(cluster_home, spec(cluster_home))
    modes = _modes(s, tmp_path)
    assert modes[str(cluster_home)] == "read"
    assert sorted(p for p, m in modes.items() if m == "write") == sorted(_store(cluster_home))


@pytest.mark.parametrize("part", ["objects", f"refs/heads/work/{CID}", "refs/remotes/origin"])
def test_a_link_in_the_clones_git_gets_no_write(cluster_home, tmp_path, part):
    """Each write entry in the clone's git dir is a real directory, every component walked with
    `lstat`; a link gets no entry (less, never more: the session's git then fails)"""
    s = spec(cluster_home)
    clone = _worktree(cluster_home, s)
    subprocess.run(["git", "-C", str(clone), "update-ref", "refs/remotes/origin/main", "HEAD"],
                   check=True, env={**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null"})
    path = clone / ".git" / part
    moved = tmp_path / "moved"
    path.rename(moved)
    path.symlink_to(moved)
    modes = _modes(s, tmp_path)
    git = os.path.realpath(clone / ".git")
    assert f"{git}/{part}" not in modes and not any(
        p.startswith(str(moved)) for p in modes), modes


def test_a_store_file_that_is_a_link_gets_no_write(cluster_home, tmp_path):
    s = spec(cluster_home, "lead")
    real = Path(os.path.realpath(cluster_home))
    (tmp_path / "elsewhere").write_text("")
    real.mkdir(parents=True, exist_ok=True)
    (real / "cluster.db").symlink_to(tmp_path / "elsewhere")
    modes = _modes(s, tmp_path)
    assert f"{real}/cluster.db" not in modes
    assert f"{real}/cluster.db-wal" in modes  # not there yet: sqlite creates it


# -- own_branch and own-ref grants


def test_a_reopened_tasks_profile_writes_its_own_branch_ref_only(cluster_home, tmp_path):
    s = {**spec(cluster_home), "branch": f"work/{CID}/{TASK}-r2"}
    clone = _worktree(cluster_home, spec(cluster_home))
    subprocess.run(["git", "checkout", "-q", "-b", f"work/{CID}/{TASK}-r2"], cwd=s["cwd"],
                   check=True, env={**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null"})
    git = os.path.realpath(clone / ".git")
    writes = [p for p, m in _modes(s, tmp_path).items() if m == "write"]
    assert f"{git}/refs/heads/work/{CID}/{TASK}-r2" in writes
    assert f"{git}/refs/heads/work/{CID}/{TASK}" not in writes
    assert not any(p.endswith(f"/refs/heads/work/{CID}") for p in writes)


@pytest.mark.parametrize("branch", [
    f"work/{CID}/t-0000beef",            # another task's
    f"work/{CID}/{TASK}-r2",             # its reopen name, while its tree is on the first
    f"work/{CID}/{TASK}-r0",             # reopen numbers start at 1
    f"work/{CID}/{TASK}-r01",            # leading zero
    f"work/k-0000dead/{TASK}",           # another cluster's
    f"work/{CID}/{TASK}/x",              # extra segments
    f"work/{CID}/..", f"work/{CID}/{TASK}/..", f"work/{CID}/../{TASK}",
    f"work/{CID}/{TASK}-rx", f"cluster/{CID}", f"work/{CID}/", ""])
def test_a_branch_the_tree_does_not_confirm_is_tampering(cluster_home, tmp_path, branch):
    s = {**spec(cluster_home), "branch": branch}
    _worktree(cluster_home, spec(cluster_home))
    with pytest.raises(holder.HolderError) as e:
        codex.config_toml(s, tmp_path)
    assert e.value.code == "codex_tree_tampered"


def test_a_worktree_on_another_branch_than_the_row_is_tampering(cluster_home, tmp_path):
    """The row says the task's branch; the tree's HEAD names another task's"""
    s = spec(cluster_home)
    _worktree(cluster_home, s)
    subprocess.run(["git", "checkout", "-q", "-b", f"work/{CID}/t-0000beef"], cwd=s["cwd"],
                   check=True, env={**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null"})
    with pytest.raises(holder.HolderError) as e:
        codex.config_toml(s, tmp_path)
    assert e.value.code == "codex_tree_tampered"


def test_a_linked_ref_directory_gets_no_ref_grant(cluster_home, tmp_path):
    s = spec(cluster_home)
    clone = _worktree(cluster_home, s)
    d = clone / ".git" / "refs" / "heads" / "work" / CID
    moved = tmp_path / "moved-refs"
    d.rename(moved)
    d.symlink_to(moved)
    writes = [p for p, m in _modes(s, tmp_path).items() if m == "write"]
    assert not any("/.git/refs/heads/" in p for p in writes), writes  # its reflog may stay
    assert not any(p.startswith(str(moved)) for p in writes)


@pytest.mark.parametrize("content", [f"ref: refs/heads/work/{CID}/t-0000beef\n", "x\n",
                                     "0" * 39 + "\n", "A" * 40 + "\n", ""])
def test_an_own_ref_that_is_not_an_object_id_is_tampering(cluster_home, tmp_path, content):
    """Verifier pass 3: the own ref file written as a symref to another task's branch (or
    anything but an object id) would move that branch on the next commit"""
    s = spec(cluster_home)
    clone = _worktree(cluster_home, s)
    (clone / ".git" / "refs" / "heads" / "work" / CID / TASK).write_text(content)
    with pytest.raises(holder.HolderError) as e:
        codex.config_toml(s, tmp_path)
    assert e.value.code == "codex_tree_tampered"


def test_an_own_ref_that_is_a_link_is_tampering(cluster_home, tmp_path):
    s = spec(cluster_home)
    clone = _worktree(cluster_home, s)
    ref = clone / ".git" / "refs" / "heads" / "work" / CID / TASK
    target = tmp_path / "real-ref"
    target.write_text(ref.read_text())
    ref.unlink()
    ref.symlink_to(target)
    with pytest.raises(holder.HolderError) as e:
        codex.config_toml(s, tmp_path)
    assert e.value.code == "codex_tree_tampered"


@pytest.mark.parametrize("sha256", [False, True])
def test_an_own_ref_that_is_an_object_id_is_granted(cluster_home, tmp_path, sha256):
    s = spec(cluster_home)
    clone = _worktree(cluster_home, s)
    ref = clone / ".git" / "refs" / "heads" / "work" / CID / TASK
    if sha256:
        ref.write_text("a" * 64 + "\n")
    else:
        assert re.fullmatch(r"[0-9a-f]{40}\n", ref.read_text())
    assert os.path.realpath(ref) in [p for p, m in _modes(s, tmp_path).items() if m == "write"]


def test_write_home_recreates_pruned_packed_ref_parent_dirs(cluster_home, tmp_path):
    """`git pack-refs --all` / `git gc --auto` packs loose refs into `packed-refs` and prunes
    empty `refs/heads/work/<cid>` and `refs/heads/work` dirs; `write_home` recreates the
    missing real parent dirs so `profile_writes` still grants the branch ref and `.lock`
    files writable for `git commit` inside the sandbox"""
    s = spec(cluster_home)
    clone = _worktree(cluster_home, s)
    subprocess.run(["git", "-C", str(clone), "pack-refs", "--all"], check=True,
                   env={**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null"})
    ref_parent = clone / ".git" / "refs" / "heads" / "work"
    log_parent = clone / ".git" / "logs" / "refs" / "heads" / "work"
    shutil.rmtree(log_parent, ignore_errors=True)
    assert not ref_parent.exists()
    assert not log_parent.exists()

    _write_catalog(Path(os.environ["HOME"]) / ".codex", [{"slug": "m"}])
    home = tmp_path / "session-home"
    codex.write_home(home, s, "{}")

    assert (ref_parent / CID).is_dir() and not (ref_parent / CID).is_symlink()
    assert (log_parent / CID).is_dir() and not (log_parent / CID).is_symlink()
    git = os.path.realpath(clone / ".git")
    modes = tomllib.loads((home / "config.toml").read_text())["permissions"][codex.PROFILE][
        "filesystem"]
    writes = [p for p, m in modes.items() if m == "write"]
    for base in codex.OWN_REF_BASES:
        for suffix in ("", ".lock"):
            assert f"{git}/{base}/work/{CID}/{TASK}{suffix}" in writes


def test_write_home_never_creates_ref_dirs_through_a_symlink(cluster_home, tmp_path):
    s = spec(cluster_home)
    clone = _worktree(cluster_home, s)
    subprocess.run(["git", "-C", str(clone), "pack-refs", "--all"], check=True,
                   env={**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null"})
    away = tmp_path / "away-refs"
    away.mkdir()
    (clone / ".git" / "refs" / "heads" / "work").symlink_to(away)

    _write_catalog(Path(os.environ["HOME"]) / ".codex", [{"slug": "m"}])
    home = tmp_path / "session-home"
    codex.write_home(home, s, "{}")

    assert not (away / CID).exists()
    modes = tomllib.loads((home / "config.toml").read_text())["permissions"][codex.PROFILE][
        "filesystem"]
    writes = [p for p, m in modes.items() if m == "write"]
    assert not any("/.git/refs/heads/" in p for p in writes), writes
    assert not any(p.startswith(str(away)) for p in writes)


# -- session_tmp (TMPDIR) and #71 interaction


def test_the_sessions_temp_dir_is_its_own(cluster_home, tmp_path):
    """Its TMPDIR, writable in its profile, made by `write_home` under the cluster's layout
    (pass 2: the temp dirs were shared)"""
    s = spec(cluster_home)
    _worktree(cluster_home, s)
    home = tmp_path / "session-home"
    _write_catalog(Path(os.environ["HOME"]) / ".codex", [{"slug": "m"}])
    codex.write_home(home, s, "{}")
    tmp = codex.session_tmp(s)
    real = os.path.realpath(cluster_home)
    assert tmp is not None
    assert tmp == f"{real}/clusters/{CID}/tmp/{SID}" and os.path.isdir(tmp)
    assert _modes(s, tmp_path)[tmp] == "write"
    assert codex.app_server_env(os.environ, s)["TMPDIR"] == tmp
    # a link on its path: no temp dir, no entry
    other = {**s, "session_id": "s-0000bbbb"}
    (tmp_path / "away").mkdir()
    (Path(real) / "clusters" / CID / "tmp" / "s-0000bbbb").symlink_to(tmp_path / "away")
    assert codex.session_tmp(other, create=True) is None


@pytest.mark.parametrize("role", ["lead", "reviewer"])
def test_a_non_pushing_session_gets_its_session_tmp_after_write_home(cluster_home, tmp_path, role):
    """#71 / `session_tmp` fix: after `write_home`, non-pushing roles (`lead`, `reviewer`)
    also get their own `session_tmp` (`TMPDIR`) writable alongside the store files, and no
    git dir writes"""
    s = spec(cluster_home, role)
    _worktree(cluster_home, spec(cluster_home))
    _write_catalog(Path(os.environ["HOME"]) / ".codex", [{"slug": "m"}])
    home = tmp_path / f"session-home-{role}"
    codex.write_home(home, s, "{}")
    tmp = codex.session_tmp(s)
    real = os.path.realpath(cluster_home)
    assert tmp is not None
    assert tmp == f"{real}/clusters/{CID}/tmp/{SID}" and os.path.isdir(tmp)
    modes = tomllib.loads((home / "config.toml").read_text())["permissions"][codex.PROFILE][
        "filesystem"]
    writes = sorted(p for p, m in modes.items() if m == "write")
    assert writes == sorted([*_store(cluster_home), tmp])
    assert not any("/.git" in p for p in writes)
    assert codex.app_server_env(os.environ, s)["TMPDIR"] == tmp


def test_session_tmp_refuses_bad_ids_and_a_linked_tmp_parent(cluster_home, tmp_path):
    real = Path(os.path.realpath(cluster_home))
    (real / "clusters" / CID).mkdir(parents=True)
    for bad_sid in ("", ".", "..", "../escape", "a/b", "s\x00x"):
        s = {**spec(cluster_home), "session_id": bad_sid}
        assert codex.session_tmp(s, create=True) is None
    assert not (real / "clusters" / CID / "escape").exists()
    # a symlinked `clusters/<cid>/tmp` must never be followed to create `<sid>` outside it
    away = tmp_path / "away"
    away.mkdir()
    (real / "clusters" / CID / "tmp").symlink_to(away)
    assert codex.session_tmp(spec(cluster_home), create=True) is None
    assert not (away / SID).exists()


# -- #71: symlinked-root resolution in config_toml


@pytest.mark.parametrize("leaves_exist", [True, False])
def test_symlinked_roots_emit_both_literal_and_real_spellings(tmp_path, leaves_exist):
    """#71: when `cluster_home`, `user_home`, or `CODEX_HOME` lies under a symlinked root
    (e.g. macOS `/tmp` -> `/private/tmp`, writable under `:workspace`), `config_toml` emits
    both the literal spelling and the resolved real spelling for `cluster_home = "read"` and
    all `deny` entries (`~/.codex`, `user_codex(spec)`, `codex_root`), whether or not the
    leaves exist yet"""
    root = Path(os.path.realpath(tmp_path))
    real_dir = root / "real"
    real_dir.mkdir()
    lnk = root / "lnk"
    lnk.symlink_to(real_dir)

    ch_lit, ch_real = f"{lnk}/ch", f"{real_dir}/ch"
    uh_lit, uh_real = f"{lnk}/uh", f"{real_dir}/uh"
    uc_lit, uc_real = f"{lnk}/my-codex", f"{real_dir}/my-codex"
    if leaves_exist:
        for p in (ch_real, f"{ch_real}/{codex.STATE_DIR}", f"{uh_real}/.codex", uc_real):
            Path(p).mkdir(parents=True, exist_ok=True)

    s = {**spec(ch_lit, role="lead", user_home=uh_lit), "guard": {"CODEX_HOME": uc_lit}}
    home = root / "session-home"
    home.mkdir()
    text = codex.config_toml(s, home)
    fs = tomllib.loads(text)["permissions"][codex.PROFILE]["filesystem"]

    assert fs[ch_lit] == "read"
    assert fs[ch_real] == "read"
    for p in (f"{uh_lit}/.codex", f"{uh_real}/.codex",
              uc_lit, uc_real,
              f"{ch_lit}/{codex.STATE_DIR}", f"{ch_real}/{codex.STATE_DIR}"):
        assert fs[p] == "deny", (p, fs)


# -- shell_environment_policy, shell_vars, app_server_env, guard_env


def test_the_tool_shells_environment_is_pinned(cluster_home, tmp_path):
    """Codex's `shell_environment_policy` decides what the tool shell inherits: pinned, so
    it cannot differ from the guard's facts (`harness.VENDOR_FACTS["codex"].shell_scrub`)"""
    config = codex.config_toml(spec(cluster_home), tmp_path)
    sec = config.split("[shell_environment_policy]\n", 1)[1].split("\n\n", 1)[0]
    assert 'inherit = "all"' in sec and "ignore_default_excludes = false" in sec
    for name in codex.FACTS.shell_scrub:
        assert f'"{name}"' in sec.split("exclude = ", 1)[1].split("\n", 1)[0]
    assert codex.FACTS.shell_scrub == ("CODEX_HOME",)


def test_shell_vars_and_app_server_env_scrub_and_pin_the_environment(cluster_home, tmp_path):
    s = {**spec(cluster_home), "guard": {
        "CLAUDE_CONFIG_DIR": "/opt/claude-cfg",
        "GH_CONFIG_DIR": "/opt/gh-cfg",
        "CODEX_HOME": "/opt/user-codex",
    }}
    sv = codex.shell_vars(s["guard"], s["dir"])
    assert sv == {
        "CLAUDE_CONFIG_DIR": "/opt/claude-cfg",
        "GH_CONFIG_DIR": "/opt/gh-cfg",
        "ZDOTDIR": str(codex.zdotdir(codex.codex_home(Path(s["dir"])))),
    }
    assert "CODEX_HOME" not in sv
    assert "ZDOTDIR" not in codex.shell_vars(s["guard"], None)

    base = {
        "PATH": "/usr/bin",
        "BASH_ENV": "/tmp/evil.sh",
        "ENV": "/tmp/evil-sh.sh",
        "CLUSTER_EXTRA": "drop-me",
        "XDG_CONFIG_HOME": "/inherited/xdg",
        "CODEX_HOME": "/inherited/codex",
        "TMPDIR": "/var/folders/ab/cd/T",
    }
    env = codex.app_server_env(base, s)
    assert "BASH_ENV" not in env and "ENV" not in env and "CLUSTER_EXTRA" not in env
    assert "XDG_CONFIG_HOME" not in env  # scrubbed because not in spec["guard"]
    assert env["CLAUDE_CONFIG_DIR"] == "/opt/claude-cfg"
    assert env["GH_CONFIG_DIR"] == "/opt/gh-cfg"
    assert env["ZDOTDIR"] == str(codex.zdotdir(codex.codex_home(Path(s["dir"]))))
    assert env["CODEX_HOME"] == str(codex.codex_home(Path(s["dir"])))
    assert env["CLUSTER_HOME"] == str(cluster_home)
    assert env["CLUSTER_SESSION"] == SID
    assert env["CLUSTER_ROLE"] == "worker"
    assert env["CLUSTER_BRANCH"] == s["branch"]
    assert "TMPDIR" not in env  # host TMPDIR popped when session_tmp is None


def test_the_guard_env_names_the_session_codex(cluster_home):
    """`CLUSTER_VENDOR` picks the session's own shell facts (`harness.VENDOR_FACTS`); every
    vendor's guarded places are the union whatever it names"""
    s = spec(cluster_home)
    assert holder.spec_env(s)["CLUSTER_VENDOR"] == "codex"
    genv = codex.guard_env(s["cluster_home"], s["session_id"], s["role"], s["branch"],
                           s["user_home"], s.get("guard") or {}, s["dir"])
    assert genv["CLUSTER_VENDOR"] == "codex"
    assert genv["ZDOTDIR"] == str(codex.zdotdir(codex.codex_home(Path(s["dir"]))))


def test_the_sessions_own_codex_home_is_refused(cluster_home):
    s = spec(cluster_home)
    home = codex.codex_home(Path(s["dir"]))
    ctx = guards.context(codex.guard_env(s["cluster_home"], s["session_id"], s["role"],
                                         s["branch"], s["user_home"], s.get("guard") or {},
                                         s["dir"]))
    for tool, tool_input in (("Read", {"file_path": f"{home}/auth.json"}),
                             ("Bash", {"command": f"cat {home}/config.toml"}),
                             ("Bash", {"command": "cat $ZDOTDIR/.zshenv"})):
        d = guards.decide(tool, tool_input, ctx)
        assert d.refusal is not None and d.refusal.rule == "vendor_dir", (tool_input, d)


def test_a_user_codex_home_is_guarded_for_every_session(cluster_home, tmp_path):
    user = tmp_path / "my-codex"
    env = {**holder.identity_env(str(cluster_home), SID, "worker", f"work/{CID}/{TASK}",
                                 os.environ["HOME"]), "CODEX_HOME": str(user)}
    assert "--codex-home" in harness.GUARD_FLAGS
    for vendor in ("claude", "agy", "codex"):
        ctx = guards.context({**env, "CLUSTER_VENDOR": vendor})
        r = guards.decide("Read", {"file_path": f"{user}/auth.json"}, ctx).refusal
        assert r is not None and r.rule == "credentials", (vendor, r)
        r = guards.decide("Read", {"file_path": f"{user}/sessions/x.jsonl"}, ctx).refusal
        assert r is not None and r.rule == "vendor_dir", (vendor, r)


def test_write_home_refreshes_and_caches_catalog_on_client_version_mismatch(
        cluster_home, fake_codex):
    """When another Codex binary (e.g. a managed 0.177.4 daemon) overwrites
    ~/.codex/models_cache.json with a different client_version than the installed CLI (0.174.0),
    write_home refreshes via `codex app-server` `model/list` into a cluster-owned per-version
    cache without touching ~/.codex, reuses that cache on subsequent starts, and invalidates it
    when auth.json changes"""
    s = spec(cluster_home)
    user = Path(s["user_home"]) / ".codex"
    user.mkdir(parents=True, exist_ok=True)
    (user / codex.LOGIN_FILE).write_text('{"account": "one"}')
    daemon_cache = {"client_version": "0.177.4",
                    "models": [{"slug": "gpt-daemon-only", "tool_mode": "code_mode_only"}]}
    (user / codex.MODELS_CACHE).write_text(json.dumps(daemon_cache))
    fake_codex.config(version="0.174.0", model_list=[
        {"slug": "gpt-cli-ok", "priority": 1, "tool_mode": "code_mode_only"}])

    home = Path(s["dir"]) / "home"
    codex.write_home(home, s, "{}", version="0.174.0", env=os.environ)

    # Session catalog comes from the 0.174.0 fetch with tool_mode=direct; user cache untouched
    cat = json.loads((home / codex.CATALOG_FILE).read_text())
    assert [(m["slug"], m["tool_mode"]) for m in cat["models"]] == [("gpt-cli-ok", "direct")]
    assert json.loads((user / codex.MODELS_CACHE).read_text()) == daemon_cache
    cfile = codex.catalog_file(codex.codex_root(cluster_home), "0.174.0")
    assert cfile.is_file()
    assert len(fake_codex.calls("model/list")) == 1

    # Second write_home hits the cluster-owned cache directly (no second model/list call)
    codex.write_home(home, s, "{}", version="0.174.0", env=os.environ)
    assert len(fake_codex.calls("model/list")) == 1

    # Switching credentials invalidates auth_fingerprint and triggers a fresh fetch
    (user / codex.LOGIN_FILE).write_text('{"account": "two"}')
    fake_codex.config(version="0.174.0", model_list=[
        {"slug": "gpt-account-two", "priority": 1, "tool_mode": "code_mode_only"}])
    codex.write_home(home, s, "{}", version="0.174.0", env=os.environ)
    assert len(fake_codex.calls("model/list")) == 2
    cat2 = json.loads((home / codex.CATALOG_FILE).read_text())
    assert [m["slug"] for m in cat2["models"]] == ["gpt-account-two"]


def test_write_home_catalog_mismatch_uses_stale_fallback_or_fails_closed(
        cluster_home, fake_codex):
    """When user models_cache.json has a mismatched client_version and refresh fails:
    - no cluster cache: fail closed with codex_catalog_missing naming both versions;
    - expired cluster cache with matching auth: fall back to it instead of failing offline;
    - fetched catalog with wrong client_version: rejected as codex_catalog_missing"""
    s = spec(cluster_home)
    user = Path(s["user_home"]) / ".codex"
    user.mkdir(parents=True, exist_ok=True)
    (user / codex.LOGIN_FILE).write_text('{"account": "one"}')
    (user / codex.MODELS_CACHE).write_text(json.dumps({
        "client_version": "0.177.4", "models": [{"slug": "gpt-daemon-only"}]}))
    fake_codex.config(version="0.174.0", model_list="fail")
    home = Path(s["dir"]) / "home"

    with pytest.raises(holder.HolderError) as e:
        codex.write_home(home, s, "{}", version="0.174.0", env=os.environ)
    assert e.value.code == "codex_catalog_missing"
    assert "0.177.4" in e.value.detail and "0.174.0" in e.value.detail

    # Wrong client_version returned by fetch_catalog is also rejected
    fake_codex.config(version="0.174.0", model_list=[{"slug": "gpt-wrong"}],
                      model_list_version="0.177.4")
    with pytest.raises(holder.HolderError) as e2:
        codex.write_home(home, s, "{}", version="0.174.0", env=os.environ)
    assert e2.value.code == "codex_catalog_missing"

    # Expired cluster cache with matching auth serves as offline fallback when refresh fails
    cfile = codex.catalog_file(codex.codex_root(cluster_home), "0.174.0")
    holder.write_json(cfile, {
        "client_version": "0.174.0",
        "auth_hash": codex.auth_fingerprint(user, os.environ),
        "cached_at": 1.0,
        "models": [{"slug": "gpt-stale-ok", "tool_mode": "code"}],
    })
    fake_codex.config(version="0.174.0", model_list="fail")
    codex.write_home(home, s, "{}", version="0.174.0", env=os.environ)
    cat = json.loads((home / codex.CATALOG_FILE).read_text())
    assert [(m["slug"], m["tool_mode"]) for m in cat["models"]] == [("gpt-stale-ok", "direct")]


def test_write_home_uses_user_cache_when_client_version_matches(cluster_home, monkeypatch):
    s = spec(cluster_home)
    user = Path(s["user_home"]) / ".codex"
    user.mkdir(parents=True, exist_ok=True)
    (user / codex.MODELS_CACHE).write_text(json.dumps({
        "client_version": "0.174.0", "models": [{"slug": "gpt-match", "tool_mode": "code"}]}))
    monkeypatch.setattr(codex, "fetch_catalog",
                        lambda *a, **kw: pytest.fail("fetch_catalog must not run on match"))
    home = Path(s["dir"]) / "home"
    codex.write_home(home, s, "{}", version="0.174.0", env=os.environ)
    cat = json.loads((home / codex.CATALOG_FILE).read_text())
    assert [(m["slug"], m["tool_mode"]) for m in cat["models"]] == [("gpt-match", "direct")]


def test_codex_app_server_env_filters_unsafe_path_entries(cluster_home, tmp_path):
    """Issue #173 Section E: Codex app-server and tool shells get a safe_path-filtered PATH."""
    s = spec(cluster_home)
    tree = Path(s["cwd"])
    (tree / "bin").mkdir(parents=True, exist_ok=True)
    other = cluster_home / "clusters" / CID / "wt" / "t-other" / "bin"
    other.mkdir(parents=True)
    ww = tmp_path / "ww"
    ww.mkdir()
    ww.chmod(0o777)
    custom_tmp = tmp_path / "codex-tmp"
    (custom_tmp / "bin").mkdir(parents=True)
    user_local = "/home/codex-test-user/.local/bin"
    brew = ["/opt/homebrew/bin"] if os.path.isdir("/opt/homebrew/bin") else []
    kept = ["/usr/bin", *brew, user_local, "/bin"]
    dropped = [
        f"{tree}/bin",
        ".",
        "",
        "rel/bin",
        str(other),
        str(cluster_home),
        "/tmp/evil",
        "/private/tmp/evil",
        str(custom_tmp / "bin"),
        str(ww),
    ]
    base = {
        "PATH": os.pathsep.join([kept[0], *dropped, *kept[1:]]),
        "TMPDIR": str(custom_tmp),
    }
    env = codex.app_server_env(base, s)
    assert env["PATH"].split(os.pathsep) == kept


def test_codex_fetch_catalog_filters_unsafe_path_and_resolves_tmp_cli(cluster_home, fake_codex,
                                                                      tmp_path):
    """`fetch_catalog` filters `rpc_env["PATH"]` via `safe_path` and still runs a `codex`
    binary placed in `tmp_path` without leaking `tmp_path` onto `rpc_env["PATH"]`."""
    import shutil
    import sys

    real_fake = shutil.which("codex")
    assert real_fake is not None
    tmpbin = tmp_path / "tmp-fetch-bin"
    tmpbin.mkdir()
    seen_path = tmp_path / "fetch-path.txt"
    wrapper = tmpbin / "codex"
    wrapper.write_text(
        f'#!/bin/sh\nprintf "%s\\n" "$PATH" > "{seen_path}"\nexec "{real_fake}" "$@"\n'
    )
    wrapper.chmod(0o755)
    ww = tmp_path / "ww"
    ww.mkdir()
    ww.chmod(0o777)

    s = spec(cluster_home)
    user = Path(s["user_home"]) / ".codex"
    user.mkdir(parents=True, exist_ok=True)
    (user / codex.LOGIN_FILE).write_text('{"account": "one"}')
    fake_codex.config(version="0.174.0", model_list=[{"slug": "gpt-cat", "tool_mode": "code"}])
    dirty = os.pathsep.join([
        str(tmpbin),
        ".",
        "rel/bin",
        str(cluster_home),
        "/tmp/evil",
        str(ww),
        str(Path(sys.executable).parent),
        "/usr/bin",
        "/bin",
    ])
    models = codex.fetch_catalog(
        user, "0.174.0", {**os.environ, "PATH": dirty, "TMPDIR": str(tmpbin)},
        cluster_home=cluster_home,
    )
    assert [m["slug"] for m in models] == ["gpt-cat"]
    got = seen_path.read_text().strip().split(os.pathsep)
    for bad in (str(tmpbin), ".", "rel/bin", str(cluster_home), "/tmp/evil", str(ww)):
        assert bad not in got, (bad, got)
    assert "/usr/bin" in got and "/bin" in got
