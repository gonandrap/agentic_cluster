"""Connections and the write discipline (design 2): WAL, busy_timeout 5000 ms, BEGIN IMMEDIATE

SQLite's busy wait does not queue writers: under load one of many can starve past
`busy_timeout`. So taking the lock (BEGIN), committing, opening and migrating retry with jittered
backoff until the connection's `busy_deadline` (seconds; default 30, `$CLUSTER_BUSY_DEADLINE`,
or per connection / per transaction), then raise `errors.Busy`, which the CLI prints as `busy`
with exit code 3. No busy or locked `sqlite3.OperationalError` leaves this module. The
uncontended path runs each statement once, exactly as before; a short deadline (the hook's) also
shortens SQLite's own wait, so it fails closed fast.
"""

import os
import random
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import cast

from . import home, schema
from .errors import Busy

BUSY_TIMEOUT_MS = 5000
DEADLINE_ENV = "CLUSTER_BUSY_DEADLINE"
DEFAULT_BUSY_DEADLINE_S = 30.0
_BACKOFF_FIRST_S, _BACKOFF_MAX_S = 0.005, 0.25
_SQLITE_BUSY, _SQLITE_LOCKED = 5, 6




class StoreConnection(sqlite3.Connection):
    """A store connection; carries its busy deadline in seconds"""

    busy_deadline: float = DEFAULT_BUSY_DEADLINE_S
    busy_timeout_ms: int = BUSY_TIMEOUT_MS

#: Connections inside `write` (a read snapshot is a transaction too, but not a write)
_writing: set[int] = set()


def now() -> float:
    return time.time()


def is_busy(exc: BaseException) -> bool:
    """A busy or locked error from SQLite (primary code 5 or 6, or its message)"""
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    code = getattr(exc, "sqlite_errorcode", None)
    if isinstance(code, int):
        return code & 0xFF in (_SQLITE_BUSY, _SQLITE_LOCKED)
    text = str(exc)
    return "locked" in text or "busy" in text


def default_deadline() -> float:
    try:
        value = float(os.environ.get(DEADLINE_ENV, DEFAULT_BUSY_DEADLINE_S))
    except ValueError:
        return DEFAULT_BUSY_DEADLINE_S
    return value if value > 0 else DEFAULT_BUSY_DEADLINE_S


def retrying[T](step: Callable[[], T], deadline_s: float, what: str) -> T:
    """Run `step`; while SQLite says busy or locked, back off (jittered, doubling) and retry
    until `deadline_s` has passed since the first try, then raise `Busy`"""
    try:
        return step()  # the uncontended path: one call, no clock read
    except sqlite3.OperationalError as exc:
        if not is_busy(exc):
            raise
        last = exc
    start = time.monotonic()
    pause = _BACKOFF_FIRST_S
    while True:
        waited = time.monotonic() - start
        if waited >= deadline_s:
            raise Busy(waited, f"{what}: {last}") from last
        time.sleep(min(random.uniform(0, pause), max(0.0, deadline_s - waited)))
        pause = min(pause * 2, _BACKOFF_MAX_S)
        try:
            return step()
        except sqlite3.OperationalError as exc:
            if not is_busy(exc):
                raise
            last = exc


def connect(path: Path | None = None, busy_deadline: float | None = None) -> StoreConnection:
    """Open the store (creating and migrating it), autocommit off only inside `write`.

    `busy_deadline` (seconds) bounds every wait for the lock on this connection; SQLite's own
    busy wait is never longer than it."""
    deadline = default_deadline() if busy_deadline is None else busy_deadline
    timeout_ms = _timeout_ms(deadline)
    path = path or home.db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = cast(StoreConnection, sqlite3.connect(
        path, timeout=timeout_ms / 1000, isolation_level=None, factory=StoreConnection))
    conn.busy_deadline, conn.busy_timeout_ms = deadline, timeout_ms
    try:
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout = {timeout_ms}")

        def wal() -> None:
            if conn.execute("PRAGMA journal_mode").fetchone()[0].lower() != "wal":
                conn.execute("PRAGMA journal_mode = WAL")

        retrying(wal, deadline, "open")

        def migrate() -> None:
            if conn.in_transaction:  # a commit that hit busy leaves it open
                conn.rollback()
            schema.migrate(conn)

        retrying(migrate, deadline, "migrate")
    except BaseException:
        conn.close()
        raise
    return conn


def _timeout_ms(deadline: float) -> int:
    """SQLite's own busy wait: 5000 ms, never longer than the deadline"""
    return max(1, min(BUSY_TIMEOUT_MS, int(deadline * 1000)))


def _deadline(conn: sqlite3.Connection, override: float | None) -> float:
    if override is not None:
        return override
    found = getattr(conn, "busy_deadline", None)
    return found if isinstance(found, float | int) else default_deadline()


def _acquire(conn: sqlite3.Connection, override: float | None, step: Callable[[], object],
             what: str) -> float:
    """Run `step` (a BEGIN) under the deadline; returns the deadline used. A per-transaction
    deadline shorter than the connection's also shortens SQLite's wait, for that call only."""
    deadline = _deadline(conn, override)
    current = getattr(conn, "busy_timeout_ms", BUSY_TIMEOUT_MS)
    shorter = _timeout_ms(deadline)
    if override is None or shorter >= current:
        retrying(step, deadline, what)
        return deadline
    conn.execute(f"PRAGMA busy_timeout = {shorter}")
    try:
        retrying(step, deadline, what)
    finally:
        conn.execute(f"PRAGMA busy_timeout = {current}")
    return deadline


@contextmanager
def write(conn: sqlite3.Connection,
          busy_deadline: float | None = None) -> Iterator[sqlite3.Connection]:
    """One write transaction: BEGIN IMMEDIATE, commit on success, roll back on any exception.
    Taking the lock and committing retry up to `busy_deadline`, then raise `Busy`."""
    deadline = _acquire(conn, busy_deadline, lambda: conn.execute("BEGIN IMMEDIATE"), "begin")
    _writing.add(id(conn))
    try:
        try:
            yield conn
        except sqlite3.OperationalError as exc:
            conn.rollback()
            if is_busy(exc):  # cannot happen under our write lock; never let it out raw
                raise Busy(0.0, f"write: {exc}") from exc
            raise
        except BaseException:
            conn.rollback()
            raise
        try:
            retrying(conn.commit, deadline, "commit")
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise
    finally:
        _writing.discard(id(conn))


@contextmanager
def read(conn: sqlite3.Connection,
         busy_deadline: float | None = None) -> Iterator[sqlite3.Connection]:
    """One read snapshot: every query inside sees the same committed state (WAL). Opening the
    snapshot retries while busy; a busy error inside the body becomes `Busy`."""
    def begin() -> None:
        conn.execute("BEGIN")
        try:
            conn.execute("SELECT 1 FROM meta LIMIT 1").fetchall()  # the snapshot starts here
        except BaseException:
            conn.rollback()
            raise

    _acquire(conn, busy_deadline, begin, "read")
    try:
        yield conn
    except sqlite3.OperationalError as exc:
        if is_busy(exc):
            raise Busy(0.0, f"read: {exc}") from exc
        raise
    finally:
        conn.rollback()


def require_write(conn: sqlite3.Connection) -> None:
    """State changes and events happen only inside `write`"""
    if id(conn) not in _writing or not conn.in_transaction:
        raise RuntimeError("a state change or event must be written inside db.write()")
