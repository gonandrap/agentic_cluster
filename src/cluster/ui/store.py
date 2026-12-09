# cluster hook protocol 1
"""The UI's only door into the store: a read-only connection (design 5)

The UI process never writes: the file is opened with SQLite's `mode=ro` URI and `query_only`
on, and it never migrates. A store that does not exist yet is not created.
"""

import sqlite3
from pathlib import Path

from .. import db, schema


def open_readonly(path: Path) -> sqlite3.Connection | None:
    """A read-only connection to the store at `path`, or None while it does not exist (or was
    never migrated). Raises `schema.SchemaTooNew` for a store newer than this code."""
    path = path.expanduser().resolve()
    if not path.is_file():
        return None
    conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True,
                           timeout=db.BUSY_TIMEOUT_MS / 1000, isolation_level=None,
                           check_same_thread=False)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        conn.execute(f"PRAGMA busy_timeout = {db.BUSY_TIMEOUT_MS}")
        version = schema.version(conn)
        if version > schema.SCHEMA_VERSION:
            raise schema.SchemaTooNew(
                f"store schema {version} is newer than this cluster ({schema.SCHEMA_VERSION})")
    except BaseException:
        conn.close()
        raise
    if version == 0:
        conn.close()
        return None
    return conn

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
