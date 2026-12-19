"""Local bare remotes and orders for the clone, worktree and pre-push tests"""

import os
import sqlite3
import subprocess
import tempfile
from collections.abc import Mapping
from pathlib import Path

import pytest

from cluster import clones, db

ID = ["-c", "user.name=test", "-c", "user.email=test", "-c", "commit.gpgsign=false",
      "-c", "init.defaultBranch=unused-default"]
_GIT_CONFIG_DROP = ("GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS")
_GIT_CONFIG_DROP_PREFIXES = ("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_")


def clean_git_env(base: Mapping[str, str] | None = None) -> dict[str, str]:
    """Caller env less injected `GIT_CONFIG_*` overrides (`queuestate.test_env()` sets
    `remote.origin.pushurl` to block outer-repo pushes; local bare remotes must still push)"""
    src = os.environ if base is None else base
    return {k: v for k, v in src.items()
            if k not in _GIT_CONFIG_DROP and not k.startswith(_GIT_CONFIG_DROP_PREFIXES)}


def scrub_git_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """Drop from this process's env every variable `clean_git_env()` leaves out, for the test"""
    for var in sorted(set(os.environ) - set(clean_git_env())):
        monkeypatch.delenv(var, raising=False)


def git(*args: str, cwd: Path | str | None = None,
        check: bool = True) -> subprocess.CompletedProcess[str]:
    p = subprocess.run(["git", *ID, *args], cwd=cwd, env=clean_git_env(),
                       capture_output=True, text=True)
    if check and p.returncode != 0:
        raise AssertionError(f"git {' '.join(args)}: {p.stderr}")
    return p


def make_remote(path: Path, default: str = "trunk") -> Path:
    """A bare repository whose default branch `default` holds one commit"""
    git("init", "-q", "--bare", "-b", default, str(path))
    with tempfile.TemporaryDirectory() as tmp:
        git("clone", "-q", str(path), tmp)
        (Path(tmp) / "README.md").write_text("fixture\n")
        git("add", "-A", cwd=tmp)
        git("commit", "-q", "-m", "initial", cwd=tmp)
        git("push", "-q", "origin", f"HEAD:refs/heads/{default}", cwd=tmp)
    return path


def commit_to(bare: Path, branch: str, name: str, text: str) -> str:
    """Commit one file on top of `branch` in a scratch clone and push it; the new SHA"""
    with tempfile.TemporaryDirectory() as tmp:
        git("clone", "-q", "-b", branch, str(bare), tmp)
        (Path(tmp) / name).parent.mkdir(parents=True, exist_ok=True)
        (Path(tmp) / name).write_text(text)
        git("add", "-f", "--", name, cwd=tmp)  # -f: past any global excludes file
        git("commit", "-q", "-m", f"add {name}", cwd=tmp)
        git("push", "-q", "origin", f"HEAD:refs/heads/{branch}", cwd=tmp)
        return git("rev-parse", "HEAD", cwd=tmp).stdout.strip()


def sha(bare: Path, ref: str) -> str | None:
    p = git("--git-dir", str(bare), "rev-parse", "-q", "--verify", ref, check=False)
    return p.stdout.strip() or None


def new_cluster(conn: sqlite3.Connection, tmp_path: Path, default: str = "trunk",
                order_id: str = "o-1", cluster_id: str = "k-0000000a",
                config: Path | None = None, **kw) -> tuple[Path, clones.Clone]:
    """A bare remote and an order set up through `clones.setup_clone`"""
    bare = make_remote(tmp_path / f"remote-{order_id}.git", default)
    order(conn, order_id, cluster_id, default=default)
    made = clones.setup_clone(conn, order_id, str(bare),
                              config=config or tmp_path / "claude.json", **kw)
    return bare, made


def order(conn: sqlite3.Connection, order_id: str = "o-1", cluster_id: str = "k-0000000a",
          state: str = "starting", repo: str = "acme/app", default: str = "trunk",
          experiment_id: str | None = None, base_sha: str | None = None) -> None:
    with db.write(conn):
        conn.execute(
            "INSERT INTO orders (order_id, cluster_id, args_hash, project, repo, kind, title,"
            " brief, ci_timeout_min, default_branch, state, experiment_id, base_sha, created_at,"
            " updated_at) VALUES (?, ?, 'h', 'p', ?, 'work', 't', 'b', 45, ?, ?, ?, ?, 1, 1)",
            (order_id, cluster_id, repo, default, state, experiment_id, base_sha))
