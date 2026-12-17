# cluster hook protocol 1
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
- Every other key, known or not, is kept as read. A file that stays unparsable or not a JSON
  object is refused, never replaced.

The write is a whole-file replace: a temp file in the same directory (the original's mode),
fsync, rename. Cluster processes serialise on `$CLUSTER_HOME/trust.lock`. Claude Code does not
take that lock, so the update loop (bounded, with backoff) retries when the file reads as
half-written or unparsable, re-reads the file's bytes immediately before the rename and starts
over if they differ from what was parsed, and reads the result back after the rename. This
narrows the race; it does not close it: a writer that saves between that last read and the
rename loses its write, and a writer that read an old copy and saves it after ours drops our
entry. So `ensure_trusted` re-checks and re-adds the order's entries; the supervisor calls it
right before each spawn.

Each directory is recorded in the `trust` table (path, order_id) before the config is written,
and its row is deleted only after the key is gone, so a crash leaves a row cleanup will act on,
never an entry nothing remembers. Only directories under `$CLUSTER_HOME/clusters/` are accepted.
"""

import contextlib
import fcntl
import json
import os
import random
import sqlite3
import tempfile
import time
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import Any

from . import db, layout
from .errors import VerbError

KEY = "hasTrustDialogAccepted"
#: How long the update loop keeps retrying (time, not a count: under load a fixed count of
#: fast retries could all lose to two busy writers)
DEADLINE_S = 5.0
BACKOFF_S = 0.002
MAX_BACKOFF_S = 0.02


class TrustError(RuntimeError):
    pass


def config_path() -> Path:
    """Where Claude Code keeps the user's config, as it resolves it"""
    base = os.environ.get("CLAUDE_CONFIG_DIR")
    return (Path(base).expanduser() if base else Path.home()) / ".claude.json"


def _real(path: Path | str) -> str:
    return os.path.realpath(path)


def _under_clusters(path: str, home: Path | None) -> str:
    roots = (_real(layout.clusters_dir(home)), _real(layout.home_dir(home) / "experiments"))
    for root in roots:
        if os.path.commonpath([root, path]) == root and path != root:
            return path
    raise VerbError("bad_args", detail=f"not a cluster directory: {path}")


@contextlib.contextmanager
def _lock(home: Path | None) -> Iterator[None]:
    path = layout.home_dir(home) / "trust.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


class _Unreadable(Exception):
    pass


def _bytes(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _parse(raw: bytes | None, path: Path) -> dict[str, Any]:
    if raw is None or not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise _Unreadable(f"{path} is not valid JSON") from exc
    if not isinstance(data, dict):
        raise _Unreadable(f"{path} is not a JSON object")
    return data


def _read(path: Path) -> dict[str, Any]:
    """The config as an object; TrustError if it is not one"""
    try:
        return _parse(_bytes(path), path)
    except _Unreadable as exc:
        raise TrustError(f"{exc}; left untouched") from exc


def _replace(path: Path, data: dict[str, Any], expected: bytes | None) -> bool:
    """Write `data` over `path` unless its bytes differ from `expected` right before the
    rename; False on such a race"""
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
        if _bytes(path) != expected:
            Path(tmp).unlink()
            return False
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return True


Mutation = Callable[[dict[str, Any]], bool]
Check = Callable[[dict[str, Any]], bool]


def _backoff(attempt: int) -> None:
    """A small jittered sleep (growing to `MAX_BACKOFF_S`), so two retrying writers do not
    keep landing in each other's window"""
    time.sleep(random.uniform(0.0, min(BACKOFF_S * 2 ** min(attempt, 16), MAX_BACKOFF_S)))


def _update(path: Path, mutate: Mutation, done: Check, home: Path | None) -> bool:
    """Read-modify-write `path` under the cluster's lock, retried (bounded, with backoff) while
    others write it or it reads half-written. `mutate` edits the data in place and says whether
    anything changed; `done` checks the file read back. Returns whether the file was written."""
    path = Path(_real(path))
    last = "kept changing"
    with _lock(home):
        deadline = time.monotonic() + DEADLINE_S
        attempt = -1
        while attempt < 0 or time.monotonic() < deadline:
            attempt += 1
            raw = _bytes(path)
            try:
                if raw is not None and not raw.strip():
                    # An existing file with no content is a writer between truncate and write
                    # (an in-place writer), not an empty config: writing `{}`-plus-ours over it
                    # would drop every key that writer is about to put back
                    raise _Unreadable(f"{path} is empty")
                data = _parse(raw, path)
            except _Unreadable as exc:
                last = str(exc)
                _backoff(attempt)
                continue
            if not mutate(data):
                return False
            last = "changed before the rename"
            if _replace(path, data, raw):
                last = "lost the write to a concurrent writer"
                try:
                    if done(_parse(_bytes(path), path)):
                        return True
                except _Unreadable:
                    pass
            _backoff(attempt)
    raise TrustError(f"{path}: {last} over {attempt + 1} attempts in {DEADLINE_S:g} s; left"
                     " untouched, trust not written")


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


def ensure_trusted(conn: sqlite3.Connection, order_id: str,
                   dirs: Sequence[Path | str] | None = None, *, config: Path | None = None,
                   home: Path | None = None) -> list[str]:
    """Re-check the order's recorded trust entries (all, or those for `dirs`) and re-add any a
    concurrent writer dropped; returns the paths re-added. The supervisor calls it right
    before each spawn."""
    rows = [r["path"] for r in conn.execute(
        "SELECT path FROM trust WHERE order_id = ? ORDER BY path", (order_id,))]
    if dirs is not None:
        wanted = {_real(d) for d in dirs}
        rows = [p for p in rows if p in wanted]
    if not rows:
        return []
    added: list[str] = []

    def mutate(data: dict[str, Any]) -> bool:
        projects = data.get("projects")
        added[:] = [p for p in rows if not (
            isinstance(projects, dict) and isinstance(projects.get(p), dict)
            and projects[p].get(KEY) is True)]
        return _set(added)(data) if added else False

    _update(config or config_path(), mutate, lambda data: all(
        isinstance(data.get("projects", {}).get(p), dict)
        and data["projects"][p].get(KEY) is True for p in rows), home)
    return added

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
