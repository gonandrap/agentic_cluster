# cluster hook protocol 1
"""HMAC sealing and layout cross-checks for security-critical store rows (issue #173, Section D)

Every `sessions` row is sealed over `(session_id, order_id, role, task_id, cwd)` and every
`tasks` row over `(task_id, order_id, branch)` with a 32-byte supervisor secret stored at
`$CLUSTER_HOME/run/seal.key` (mode 0600, created lazily and atomically on first seal).

Before the supervisor composes, starts, resumes, recomposes or reopens a session/task, it:
1. verifies the HMAC seal (strictly fail-closed: missing, malformed or mismatched seals are
   refused loudly with `StoreIntegrityError` and a `guard_refused` event);
2. cross-checks `sessions.cwd` against `layout` (never trusting an edited `cwd`) and validates
   `tasks.branch` against `work/<cluster_id>/<task_id>` or `work/<cluster_id>/<task_id>-r<n>`;
3. before `reopen` moves `refs/heads/<branch>`, checks that the ref is neither a git symbolic
   ref nor a filesystem symlink (including any parent directory under `refs/heads/`).
"""

import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import subprocess
from pathlib import Path
from typing import Any

from . import db, events, layout
from .errors import VerbError

KEY_DIR = "run"
KEY_NAME = "seal.key"
KEY_BYTES = 32
SEAL_PREFIX = "v1:"
_REOPEN_SUFFIX = re.compile(r"^-r([1-9][0-9]*)$")


class StoreIntegrityError(VerbError):
    """A security-critical store row or git ref failed integrity verification."""

    def __init__(self, rule: str, detail: str, **fields: Any) -> None:
        super().__init__("store_integrity", rule=rule, detail=detail[:500], **fields)
        self.rule = rule
        self.detail = detail


def key_path(home: Path | None = None) -> Path:
    """`$CLUSTER_HOME/run/seal.key`."""
    return layout.home_dir(home) / KEY_DIR / KEY_NAME


def _read_key(path: Path) -> bytes | None:
    """Read the 32-byte seal key without following symlinks; None if absent."""
    if path.is_symlink():
        raise StoreIntegrityError("seal_key_symlink", f"seal key {path} is a symlink")
    if path.parent.is_symlink():
        raise StoreIntegrityError("seal_key_symlink", f"seal key dir {path.parent} is a symlink")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise StoreIntegrityError("seal_key_unreadable",
                                  f"cannot open seal key {path}: {exc}") from exc
    try:
        data = os.read(fd, KEY_BYTES + 1)
    finally:
        os.close(fd)
    if len(data) != KEY_BYTES:
        raise StoreIntegrityError("seal_key_invalid",
                                  f"seal key {path} must be {KEY_BYTES} bytes, got {len(data)}")
    return data


def ensure_key(home: Path | None = None) -> bytes:
    """Return the cluster home's 32-byte seal key, creating it lazily at mode 0600 if absent."""
    path = key_path(home)
    existing = _read_key(path)
    if existing is not None:
        return existing
    if path.parent.is_symlink():
        raise StoreIntegrityError("seal_key_symlink", f"seal key dir {path.parent} is a symlink")
    path.parent.mkdir(parents=True, exist_ok=True)
    secret = secrets.token_bytes(KEY_BYTES)
    tmp = path.parent / f".{KEY_NAME}.{os.getpid()}.{secrets.token_hex(8)}"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(tmp, flags, 0o600)
    try:
        os.chmod(tmp, 0o600)
        os.write(fd, secret)
        os.fsync(fd)
    finally:
        os.close(fd)
    try:
        os.link(tmp, path)
    except FileExistsError:
        pass  # another writer won the race; read its key below
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    key = _read_key(path)
    if key is None:
        raise StoreIntegrityError("seal_key_missing", f"seal key {path} vanished after creation")
    return key


def _compute(key: bytes, fields: list[str | None]) -> str:
    payload = json.dumps(fields, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    digest = hmac.new(key, payload, hashlib.sha256).hexdigest()
    return f"{SEAL_PREFIX}{digest}"


def session_seal(session_id: str, order_id: str, role: str, task_id: str | None,
                 cwd: str | None, *, home: Path | None = None) -> str:
    """Compute the HMAC seal for a `sessions` row."""
    key = ensure_key(home)
    return _compute(key, ["session", session_id, order_id, role, task_id, cwd])


def task_seal(task_id: str, order_id: str, branch: str | None, *,
              home: Path | None = None) -> str:
    """Compute the HMAC seal for a `tasks` row."""
    key = ensure_key(home)
    return _compute(key, ["task", task_id, order_id, branch])


def record_refusal(conn: sqlite3.Connection | None, rule: str, *,
                   order_id: str | None = None, session_id: str | None = None,
                   **fields: Any) -> None:
    """Best-effort `guard_refused` event for an integrity failure."""
    if conn is None:
        return
    payload: dict[str, Any] = {"session_id": session_id, "tool": None, "rule": rule, **fields}
    try:
        if not conn.in_transaction:
            with db.write(conn):
                if order_id:
                    events.append_for_order(conn, "guard_refused", order_id, **payload)
                else:
                    events.append(conn, "guard_refused", **payload)
        else:
            if order_id:
                events.append_for_order(conn, "guard_refused", order_id, **payload)
            else:
                events.append(conn, "guard_refused", **payload)
    except (sqlite3.Error, RuntimeError):
        pass


def _refuse(conn: sqlite3.Connection | None, rule: str, detail: str, *,
            order_id: str | None = None, session_id: str | None = None,
            **fields: Any) -> StoreIntegrityError:
    record_refusal(conn, rule, order_id=order_id, session_id=session_id,
                   detail=detail[:300], **fields)
    extra = {k: v for k, v in fields.items() if v is not None}
    if order_id is not None:
        extra["order_id"] = order_id
    if session_id is not None:
        extra["session_id"] = session_id
    return StoreIntegrityError(rule, detail, **extra)


def _row_seal(row: sqlite3.Row) -> str | None:
    if "seal" not in row.keys():
        return None
    val = row["seal"]
    return val if isinstance(val, str) and val else None


def verify_session(conn: sqlite3.Connection | None, row: sqlite3.Row, *,
                   home: Path | None = None) -> None:
    """Verify the HMAC seal on a `sessions` row; refuse loudly if missing or invalid."""
    sid = str(row["session_id"])
    oid = str(row["order_id"])
    actual = _row_seal(row)
    if not actual:
        raise _refuse(conn, "session_seal_missing",
                      f"session {sid} has no integrity seal",
                      order_id=oid, session_id=sid)
    path = key_path(home)
    try:
        key = _read_key(path)
    except StoreIntegrityError as exc:
        record_refusal(conn, exc.rule, order_id=oid, session_id=sid, detail=exc.detail[:300])
        raise
    if key is None:
        raise _refuse(conn, "seal_key_missing",
                      f"seal key {path} is missing while verifying session {sid}",
                      order_id=oid, session_id=sid)
    expected = _compute(key, ["session", sid, oid, row["role"], row["task_id"], row["cwd"]])
    if not hmac.compare_digest(expected, actual):
        raise _refuse(conn, "session_seal_invalid",
                      f"session {sid} failed HMAC seal verification (row may be tampered)",
                      order_id=oid, session_id=sid, role=row["role"], task_id=row["task_id"])


def verify_task(conn: sqlite3.Connection | None, row: sqlite3.Row, *,
                home: Path | None = None, session_id: str | None = None) -> None:
    """Verify the HMAC seal on a `tasks` row; refuse loudly if missing or invalid."""
    tid = str(row["task_id"])
    oid = str(row["order_id"])
    actual = _row_seal(row)
    if not actual:
        raise _refuse(conn, "task_seal_missing",
                      f"task {tid} has no integrity seal",
                      order_id=oid, session_id=session_id, task_id=tid)
    path = key_path(home)
    try:
        key = _read_key(path)
    except StoreIntegrityError as exc:
        record_refusal(conn, exc.rule, order_id=oid, session_id=session_id,
                       task_id=tid, detail=exc.detail[:300])
        raise
    if key is None:
        raise _refuse(conn, "seal_key_missing",
                      f"seal key {path} is missing while verifying task {tid}",
                      order_id=oid, session_id=session_id, task_id=tid)
    expected = _compute(key, ["task", tid, oid, row["branch"]])
    if not hmac.compare_digest(expected, actual):
        raise _refuse(conn, "task_seal_invalid",
                      f"task {tid} failed HMAC seal verification (row may be tampered)",
                      order_id=oid, session_id=session_id, task_id=tid, branch=row["branch"])


def validate_task_branch(branch: str | None, cluster_id: str, task_id: str,
                         default_branch: str, *, conn: sqlite3.Connection | None = None,
                         order_id: str | None = None, session_id: str | None = None,
                         allow_none: bool = True) -> str:
    """Validate `branch` matches `work/<cid>/<tid>` or `work/<cid>/<tid>-r<positive-int>`.

    When `branch is None` and `allow_none` is True, returns the base task branch. Otherwise
    any mismatch (including `main`, `cluster/<id>`, another task's branch, `-r0`, or empty
    string) records `guard_refused` and raises `StoreIntegrityError`."""
    try:
        base = layout.task_branch(cluster_id, task_id, default_branch)
    except VerbError as exc:
        detail = exc.fields.get("detail", exc.error)
        raise _refuse(conn, "task_branch_mismatch",
                      f"cannot derive expected branch for task {task_id}: {detail}",
                      order_id=order_id, session_id=session_id, task_id=task_id,
                      branch=branch) from exc
    if branch is None:
        if allow_none:
            return base
        raise _refuse(conn, "task_branch_mismatch",
                      f"task {task_id} branch is missing (expected {base})",
                      order_id=order_id, session_id=session_id, task_id=task_id,
                      expected=base)
    if branch == base:
        return branch
    if branch.startswith(base):
        m = _REOPEN_SUFFIX.match(branch[len(base):])
        if m is not None:
            try:
                expected_reopen = layout.reopen_branch(
                    cluster_id, task_id, int(m.group(1)), default_branch)
            except (VerbError, ValueError) as exc:
                raise _refuse(conn, "task_branch_mismatch",
                              f"invalid reopen branch {branch!r} for task {task_id}: {exc}",
                              order_id=order_id, session_id=session_id, task_id=task_id,
                              branch=branch, expected=base) from exc
            if branch == expected_reopen:
                return branch
    raise _refuse(conn, "task_branch_mismatch",
                  f"task {task_id} branch {branch!r} does not match expected {base!r}"
                  f" (or {base}-r<n>)",
                  order_id=order_id, session_id=session_id, task_id=task_id,
                  branch=branch, expected=base)


def validate_session_cwd(cwd: str | None, expected_cwd: Path, *,
                         conn: sqlite3.Connection | None = None,
                         order_id: str | None = None, session_id: str | None = None) -> Path:
    """Refuse if `sessions.cwd` is missing, a symlink, or does not match `expected_cwd`."""
    expected = expected_cwd.resolve()
    if not cwd:
        raise _refuse(conn, "session_cwd_mismatch",
                      f"session {session_id} has empty cwd (expected {expected})",
                      order_id=order_id, session_id=session_id, expected=str(expected))
    actual_path = Path(cwd)
    if actual_path.is_symlink() or str(actual_path) != str(expected):
        raise _refuse(conn, "session_cwd_mismatch",
                      f"session {session_id} cwd {cwd!r} does not match expected {str(expected)!r}",
                      order_id=order_id, session_id=session_id, cwd=cwd, expected=str(expected))
    return expected


def check_branch_ref_safe(git_dir_cwd: Path, branch: str, *,
                          conn: sqlite3.Connection | None = None,
                          order_id: str | None = None, task_id: str | None = None) -> None:
    """Verify `refs/heads/<branch>` is NOT a git symbolic ref and NOT a filesystem symlink
    (including any parent directory under `<common-git-dir>/refs/heads/`)."""
    full_ref = f"refs/heads/{branch}"
    sym = subprocess.run(["git", "symbolic-ref", "-q", full_ref],
                         cwd=git_dir_cwd, capture_output=True, text=True, check=False)
    if sym.returncode == 0:
        target = sym.stdout.strip()
        raise _refuse(conn, "reopen_ref_hijack",
                      f"{full_ref} is a symbolic ref pointing to {target!r}",
                      order_id=order_id, task_id=task_id, branch=branch, target=target)
    common_p = subprocess.run(["git", "rev-parse", "--git-common-dir"],
                              cwd=git_dir_cwd, capture_output=True, text=True, check=False)
    if common_p.returncode != 0 or not common_p.stdout.strip():
        raise _refuse(conn, "reopen_ref_hijack",
                      f"cannot resolve git common dir in {git_dir_cwd}",
                      order_id=order_id, task_id=task_id, branch=branch)
    raw_common = Path(common_p.stdout.strip())
    common_dir = raw_common if raw_common.is_absolute() else (git_dir_cwd / raw_common)
    if (git_dir_cwd / ".git").is_symlink() or common_dir.is_symlink():
        raise _refuse(conn, "reopen_ref_hijack",
                      f"git directory for {git_dir_cwd} is a symlink",
                      order_id=order_id, task_id=task_id, branch=branch)
    cur = common_dir
    for part in ("refs", "heads", *branch.split("/")):
        cur = cur / part
        if cur.is_symlink():
            raise _refuse(conn, "reopen_ref_hijack",
                          f"ref path {cur} for {full_ref} is a filesystem symlink",
                          order_id=order_id, task_id=task_id, branch=branch, path=str(cur))
    if cur.exists():
        if not cur.is_file():
            raise _refuse(conn, "reopen_ref_hijack",
                          f"ref path {cur} for {full_ref} is not a regular file",
                          order_id=order_id, task_id=task_id, branch=branch, path=str(cur))
        try:
            text = cur.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            raise _refuse(conn, "reopen_ref_hijack",
                          f"cannot read ref file {cur}: {exc}",
                          order_id=order_id, task_id=task_id, branch=branch,
                          path=str(cur)) from exc
        if text.lstrip().startswith("ref:"):
            raise _refuse(conn, "reopen_ref_hijack",
                          f"ref file {cur} for {full_ref} contains a symbolic ref",
                          order_id=order_id, task_id=task_id, branch=branch, path=str(cur))


def backfill_seals(conn: sqlite3.Connection, *, home: Path | None = None) -> tuple[int, int]:
    """Inside an active migration transaction, seal every unsealed `sessions` and `tasks` row.

    Does not create `seal.key` if there are no rows to backfill."""
    sessions_rows = conn.execute(
        "SELECT session_id, order_id, role, task_id, cwd FROM sessions WHERE seal IS NULL"
    ).fetchall()
    tasks_rows = conn.execute(
        "SELECT task_id, order_id, branch FROM tasks WHERE seal IS NULL"
    ).fetchall()
    if not sessions_rows and not tasks_rows:
        return 0, 0
    key = ensure_key(home)
    for r in sessions_rows:
        tag = _compute(key, ["session", r[0], r[1], r[2], r[3], r[4]])
        conn.execute("UPDATE sessions SET seal = ? WHERE session_id = ?", (tag, r[0]))
    for r in tasks_rows:
        tag = _compute(key, ["task", r[0], r[1], r[2]])
        conn.execute("UPDATE tasks SET seal = ? WHERE task_id = ?", (tag, r[0]))
    return len(sessions_rows), len(tasks_rows)

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
