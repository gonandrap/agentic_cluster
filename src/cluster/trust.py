"""Workspace trust: the cluster's only write outside `$CLUSTER_HOME` (design 3.3)

**Fact (probes, A):** `claude --bg` refuses an untrusted git directory. Before a session starts
in a clone or worktree, `trust_dirs` marks that directory trusted in the user's Claude config,
as Jarvis OS `bootstrap.trust_dirs` does.

What is written, and nothing else:

- File: `$CLAUDE_CONFIG_DIR/.claude.json` when `CLAUDE_CONFIG_DIR` is set (where Claude Code
  then keeps it), else `~/.claude.json`; a symlink is followed; `config_path` overrides both.
- Key: `projects[<dir>].hasTrustDialogAccepted = true`, `<dir>` the directory's real path.
  `untrust` deletes that one key and, when that leaves the entry empty, the entry; whatever
  else Claude Code wrote under the entry stays.
- Every other key, known or not, is kept as read. A file that is not a JSON object is refused,
  never replaced.

The write is a whole-file replace: a temp file in the same directory (the original's mode),
fsync, rename. Cluster processes serialise on `$CLUSTER_HOME/trust.lock`. Claude Code does not
take that lock, so before the rename the file's identity (inode, size, mtime) is compared with
what was read and the read-modify-write restarts if another writer got there first; after the
rename the change is read back. A writer landing between that check and the rename can still
lose its write or ours: the window is a few microseconds, not zero.

Each directory is recorded in the `trust` table (path, order_id) before the config is written,
and its row is deleted only after the key is gone, so a crash leaves a row cleanup will act on,
never an entry nothing remembers. Only directories under `$CLUSTER_HOME/clusters/` are accepted.
"""

import contextlib
import fcntl
import json
import os
import sqlite3
import tempfile
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import Any

from . import db, layout
from .errors import VerbError

KEY = "hasTrustDialogAccepted"
ATTEMPTS = 20


class TrustError(RuntimeError):
    pass


def config_path() -> Path:
    """Where Claude Code keeps the user's config, as it resolves it"""
    base = os.environ.get("CLAUDE_CONFIG_DIR")
    return (Path(base).expanduser() if base else Path.home()) / ".claude.json"


def _real(path: Path | str) -> str:
    return os.path.realpath(path)


def _under_clusters(path: str, home: Path | None) -> str:
    root = _real(layout.clusters_dir(home))
    if os.path.commonpath([root, path]) != root or path == root:
        raise VerbError("bad_args", detail=f"not a cluster directory: {path}")
    return path


@contextlib.contextmanager
def _lock(home: Path | None) -> Iterator[None]:
    path = layout.home_dir(home) / "trust.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def _identity(path: Path) -> tuple[int, int, int] | None:
    try:
        st = path.stat()
    except FileNotFoundError:
        return None
    return (st.st_ino, st.st_size, st.st_mtime_ns)


def _read(path: Path) -> dict[str, Any]:
    try:
        text = path.read_text()
    except FileNotFoundError:
        return {}
    try:
        data = json.loads(text) if text.strip() else {}
    except ValueError as exc:
        raise TrustError(f"{path} is not valid JSON; left untouched") from exc
    if not isinstance(data, dict):
        raise TrustError(f"{path} is not a JSON object; left untouched")
    return data


def _replace(path: Path, data: dict[str, Any], expected: tuple[int, int, int] | None) -> bool:
    """Write `data` over `path` unless the file changed since `expected`; False on a race"""
    try:
        mode = path.stat().st_mode & 0o777
    except FileNotFoundError:
        mode = 0o600
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.cluster-")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        if _identity(path) != expected:
            Path(tmp).unlink()
            return False
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return True


Mutation = Callable[[dict[str, Any]], bool]
Check = Callable[[dict[str, Any]], bool]


def _update(path: Path, mutate: Mutation, done: Check, home: Path | None) -> bool:
    """Read-modify-write `path` under the cluster's lock, retried while others write it.
    `mutate` edits the data in place and says whether anything changed; `done` checks the
    file read back. Returns whether the file was written."""
    path = Path(_real(path))
    with _lock(home):
        for _ in range(ATTEMPTS):
            before = _identity(path)
            data = _read(path)
            if not mutate(data):
                return False
            if _replace(path, data, before) and done(_read(path)):
                return True
    raise TrustError(f"{path} kept changing under {ATTEMPTS} attempts; trust not written")


def _projects(data: dict[str, Any]) -> dict[str, Any]:
    projects = data.setdefault("projects", {})
    if not isinstance(projects, dict):
        raise TrustError("`projects` in the Claude config is not an object; left untouched")
    return projects


def _set(paths: Sequence[str]) -> Mutation:
    def mutate(data: dict[str, Any]) -> bool:
        projects, changed = _projects(data), False
        for p in paths:
            entry = projects.setdefault(p, {})
            if not isinstance(entry, dict):
                raise TrustError(f"projects[{p!r}] is not an object; left untouched")
            if entry.get(KEY) is not True:
                entry[KEY] = True
                changed = True
        return changed
    return mutate


def _unset(paths: Sequence[str]) -> Mutation:
    def mutate(data: dict[str, Any]) -> bool:
        projects = data.get("projects")
        if not isinstance(projects, dict):
            return False
        changed = False
        for p in paths:
            entry = projects.get(p)
            if isinstance(entry, dict) and KEY in entry:
                del entry[KEY]
                if not entry:
                    del projects[p]
                changed = True
        return changed
    return mutate


def is_trusted(path: Path | str, *, config: Path | None = None) -> bool:
    entry = _read(Path(_real(config or config_path()))).get("projects", {}).get(_real(path))
    return isinstance(entry, dict) and entry.get(KEY) is True


def trust_dirs(conn: sqlite3.Connection, order_id: str, dirs: Sequence[Path | str], *,
               config: Path | None = None, home: Path | None = None) -> list[str]:
    """Mark each directory trusted for `order_id`; returns the real paths. Idempotent."""
    paths = [_under_clusters(_real(d), home) for d in dirs]
    with db.write(conn):
        for p in paths:
            row = conn.execute("SELECT order_id FROM trust WHERE path = ?", (p,)).fetchone()
            if row is not None and row["order_id"] != order_id:
                raise VerbError("trust_conflict", path=p, order_id=row["order_id"])
            conn.execute("INSERT OR IGNORE INTO trust (path, order_id) VALUES (?, ?)",
                         (p, order_id))
    cfg = config or config_path()
    _update(cfg, _set(paths), lambda data: all(
        isinstance(data.get("projects", {}).get(p), dict)
        and data["projects"][p].get(KEY) is True for p in paths), home)
    return paths


def untrust(conn: sqlite3.Connection, order_id: str, dirs: Sequence[Path | str] | None = None,
            *, config: Path | None = None, home: Path | None = None) -> list[str]:
    """Remove the order's trust entries (all of them, or those for `dirs`); returns the paths
    whose rows were removed. Idempotent."""
    rows = [r["path"] for r in conn.execute(
        "SELECT path FROM trust WHERE order_id = ? ORDER BY path", (order_id,))]
    if dirs is not None:
        wanted = {_real(d) for d in dirs}
        rows = [p for p in rows if p in wanted]
    if not rows:
        return []
    cfg = config or config_path()
    _update(cfg, _unset(rows), lambda data: not any(
        KEY in (data.get("projects", {}).get(p) or {}) for p in rows), home)
    with db.write(conn):
        for p in rows:
            conn.execute("DELETE FROM trust WHERE path = ? AND order_id = ?", (p, order_id))
    return rows
