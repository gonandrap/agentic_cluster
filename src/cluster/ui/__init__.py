"""`cluster ui` (design 5, build step 14): a local, read-only page over the `status` data

`GET /api/status` is the JSON (a superset of `cluster status --json`, one snapshot); `GET /`
is a self-contained page that renders only that JSON. See `server` and `snapshot`.
"""

from .server import main

__all__ = ["main"]
