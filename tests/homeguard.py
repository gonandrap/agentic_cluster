"""A second guard behind the redirected HOME: an audit hook on the test process

`conftest.never_the_real_home` points HOME and `$CLUSTER_HOME` at each test's tmp directory, so
code that resolves the home cannot reach `~/.cluster`. A path hard-coded to the real one would
still get there. The audit hook sees every file the test process opens for writing (and the
other writing calls below): one under the real cluster home is recorded, which fails the test,
and refused before it happens, since a real supervisor may be writing there meanwhile.
Subprocesses (the fakes, a spawned `cluster`) are not covered: they have their own HOME.
"""

import os
import sys
from pathlib import Path
from typing import Any

#: The user's real home and cluster home, read once at import (before any test redirects HOME):
#: only compared against, never opened
REAL_HOME = Path(os.path.expanduser("~")).resolve()
REAL_CLUSTER_HOME = REAL_HOME / ".cluster"
_PREFIX = str(REAL_CLUSTER_HOME)
#: Writes the test process attempted under the real cluster home
REAL_HOME_WRITES: list[str] = []
_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC
_WRITE_EVENTS = frozenset({"os.mkdir", "os.remove", "os.rename", "os.rmdir", "os.symlink",
                           "os.link", "os.truncate", "os.chmod", "shutil.rmtree",
                           "shutil.copyfile", "shutil.move", "sqlite3.connect"})


def under_real_cluster_home(path: object) -> bool:
    if not isinstance(path, (str, bytes, os.PathLike)):
        return False
    text = os.fsdecode(path)
    if not text.startswith("/"):
        text = os.path.join(os.getcwd(), text)
    text = os.path.normpath(text)
    return text == _PREFIX or text.startswith(_PREFIX + os.sep)


def audit(event: str, args: tuple[Any, ...]) -> None:
    """Record and refuse a write under the real cluster home"""
    if event == "open":
        path, mode, flags = (*args, None, None, None)[:3]
        writing = (isinstance(mode, str) and any(c in mode for c in "wax+")) or (
            isinstance(flags, int) and bool(flags & _WRITE_FLAGS))
    elif event in _WRITE_EVENTS:
        path, writing = (args[0] if args else None), True
    else:
        return
    if writing and under_real_cluster_home(path):
        REAL_HOME_WRITES.append(f"{event} {path!r}")
        raise PermissionError(f"tests never write the real cluster home: {event} {path!r}")


_installed = False


def install() -> None:
    """Once per process (an audit hook cannot be removed)"""
    global _installed
    if not _installed:
        sys.addaudithook(audit)
        _installed = True


def installed() -> bool:
    return _installed
