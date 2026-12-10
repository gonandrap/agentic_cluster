# cluster hook protocol 1
"""Where the cluster keeps its state: `$CLUSTER_HOME`, default `~/.cluster` (design 2, 3.1)"""

import os
from pathlib import Path

ENV = "CLUSTER_HOME"
DB_NAME = "cluster.db"


def cluster_home() -> Path:
    """The cluster home: `$CLUSTER_HOME` when set (tests set it), else `~/.cluster`"""
    value = os.environ.get(ENV)
    return Path(value).expanduser() if value else Path.home() / ".cluster"


def db_path(home: Path | None = None) -> Path:
    return (home or cluster_home()) / DB_NAME

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
