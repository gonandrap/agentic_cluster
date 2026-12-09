# cluster hook protocol 1
"""Where the `cluster` executable is: store-free (the unit generator and the thin client use it)"""

import os
import shutil
import sys

from .errors import VerbError


def resolve_cluster_bin(given: str | None = None, *, argv0: str | None = None,
                        path: str | None = None) -> str:
    """The absolute path of an executable `cluster`: `given` if absolute, else the running
    one (`argv0` named `cluster`), else the one on `path`. VerbError `cluster_bin_missing`
    when none is an executable file: the supervisor then refuses to run"""
    tried: list[str] = []
    candidates: list[str | None] = []
    if given and os.path.isabs(given):
        candidates.append(given)
    else:
        a0 = sys.argv[0] if argv0 is None else argv0
        if a0 and os.path.basename(a0) == "cluster" and os.sep in a0:
            candidates.append(os.path.abspath(a0))
        candidates.append(shutil.which(given or "cluster",
                                       path=os.environ.get("PATH") if path is None else path))
    for c in candidates:
        if not c:
            continue
        tried.append(c)
        if os.path.isabs(c) and os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    raise VerbError("cluster_bin_missing",
                    detail="no executable `cluster` at an absolute path"
                    + (f" (tried {', '.join(tried)})" if tried else ""))

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
