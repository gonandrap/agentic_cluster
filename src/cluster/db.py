"""Connections and the write discipline (design 2): WAL, busy_timeout 5000 ms, BEGIN IMMEDIATE"""

import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from . import home, schema

BUSY_TIMEOUT_MS = 5000


def now() -> float:
    return time.time()


def connect(path: Path | None = None) -> sqlite3.Connection:
    """Open the store (creating and migrating it), autocommit off only inside `write`"""
    path = path or home.db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=BUSY_TIMEOUT_MS / 1000, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
    if conn.execute("PRAGMA journal_mode").fetchone()[0].lower() != "wal":
        conn.execute("PRAGMA journal_mode = WAL")
    schema.migrate(conn)
    return conn


#: Connections inside `write` (a read snapshot is a transaction too, but not a write)
_writing: set[int] = set()


@contextmanager
def write(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """One write transaction: BEGIN IMMEDIATE, commit on success, roll back on any exception"""
    conn.execute("BEGIN IMMEDIATE")
    _writing.add(id(conn))
    try:
        yield conn
    except BaseException:
        conn.rollback()
        raise
    else:
        conn.commit()
    finally:
        _writing.discard(id(conn))


@contextmanager
def read(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """One read snapshot: every query inside sees the same committed state (WAL)"""
    conn.execute("BEGIN")
    try:
        yield conn
    finally:
        conn.rollback()


def require_write(conn: sqlite3.Connection) -> None:
    """State changes and events happen only inside `write`"""
    if id(conn) not in _writing or not conn.in_transaction:
        raise RuntimeError("a state change or event must be written inside db.write()")
