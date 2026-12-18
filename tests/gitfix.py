"""Local bare remotes and orders for the clone, worktree and pre-push tests"""

import contextlib
import os
import sqlite3
import subprocess
import tempfile
import threading
from collections.abc import Iterator, Mapping
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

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



#: The ways a promisor's lazy fetch reaches a program the repository names
LAZY_FETCH_TRAPS = ("ssh", "ext", "proxy", "credential")


class _Unauthorized(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 - the handler's name
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="x"')
        self.end_headers()

    do_POST = do_GET

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        pass


@contextlib.contextmanager
def lazy_fetch_trap(repo: Path, marker: Path, trap: str) -> Iterator[None]:
    """Commit `a.txt` on `repo`'s current branch, stage a non-exact rename of it, delete the
    committed blob and make the repository a partial clone whose promisor remote runs a
    program touching `marker` (review of #78): a rename detection (`status`, `diff -M`) then
    lazy-fetches the missing blob, unless git is kept from fetching. `credential` serves a
    401 on 127.0.0.1 while the block runs, so git asks the credential helper"""
    (repo / "a.txt").write_text("".join(f"{i}\n" for i in range(1, 51)))
    git("add", "a.txt", cwd=repo)
    git("commit", "-qm", "a", cwd=repo)
    blob = git("rev-parse", "HEAD:a.txt", cwd=repo).stdout.strip()
    git("mv", "a.txt", "b.txt", cwd=repo)
    with open(repo / "b.txt", "a") as f:
        f.write("extra\n")
    git("add", "b.txt", cwd=repo)
    (repo / ".git" / "objects" / blob[:2] / blob[2:]).unlink()
    prog = marker.parent / f"trap-{trap}.sh"
    prog.write_text(f"#!/bin/sh\ntouch {marker}\nexit 1\n")
    prog.chmod(0o755)
    server = None
    if trap == "credential":
        server = HTTPServer(("127.0.0.1", 0), _Unauthorized)
        threading.Thread(target=server.serve_forever, daemon=True).start()
    url = {"ssh": "ssh://example.invalid/y", "ext": f"ext::sh -c touch% {marker}",
           "proxy": "git://example.invalid/y",
           "credential": f"http://127.0.0.1:{server.server_port if server else 0}/y"}[trap]
    extra = {"ssh": [("core.sshCommand", str(prog))],
             "ext": [("protocol.ext.allow", "always")],
             "proxy": [("core.gitProxy", str(prog))],
             "credential": [("credential.helper", f"!{prog}"),
                            ("protocol.http.allow", "always")]}[trap]
    for k, v in [("core.repositoryformatversion", "1"),
                 ("extensions.partialClone", "origin"), ("remote.origin.url", url),
                 ("remote.origin.promisor", "true"), *extra]:
        git("config", k, v, cwd=repo)
    try:
        yield
    finally:
        if server is not None:
            server.shutdown()
            server.server_close()
