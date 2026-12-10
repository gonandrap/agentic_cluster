# cluster hook protocol 1
"""`cluster ui` (design 5, build step 14): a local, read-only page over the `status` data

`GET /api/status` is the JSON (a superset of `cluster status --json`, one snapshot); `GET /`
is a self-contained page that renders only that JSON. See `server` and `snapshot`.
"""

from .server import main

__all__ = ["main"]

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
