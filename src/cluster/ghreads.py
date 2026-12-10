# cluster hook protocol 1
"""How often the supervisor read the PR to the default branch from GitHub, by reason

Every read of an order's final PR (`gh pr view`) made by the merge queue in `finishing`,
`ready_for_main` and the red watch (`running`), and by the `feedback merged` command, is counted
here in one `meta` key, `supervisor/gh_reads`: per-minute buckets of `{"<state>/<trigger>":
[reads, failed]}`, the buckets older than `WINDOW_S` dropped at each write. No schema change.
`cluster doctor --json` reports the last hour (`summary`) as `gh_reads`, so the cadence can be
measured on a live cluster without sampling processes.

Triggers: `entered` (the order entered the state, or no read was made in it yet), `restart`
(the first read of a supervisor process for an order that was already waiting), `clock`
(the wall clock went back past the last read), `default-branch-moved` (the fetched default
branch SHA changed since the last read), `burst` (a follow-up read after a move whose read
still found the PR open: GitHub may report a merge late), `head-moved` (the integration
branch head the cluster pushed changed), `signal` (a client command for the order arrived:
`feedback`, `sync`), `interval` (the state's read interval elapsed), `not-pending`
(`finishing` waiting on something other than pending CI or a CI timeout pause: read every
tick, as before), `feedback` (the `feedback merged` command's own check). A
`default-branch-moved` or `burst` trigger the order's burst budget did not allow is counted
as `skipped` under its trigger, never as a read.

Additive: the internal queue's reads. State `take` (the taken PR, `queue._take_due`):
`entered`, `restart`, `clock`, `verdict` (the review left `assigned`), `review-changed`,
`head-moved` (the fetched task or integration branch moved), `signal` (a client command or an
answer), `interval`, `not-pending` (no review pending: every tick), `intent`, `synced` (the read
after an `update-branch`). State `queued` (the other queued PRs' CI while the taken one waits on
its review) and `ci_timeout` (a paused PR's re-check): `interval`.
"""

import json
import sqlite3
from typing import Any

from . import db

KEY = "supervisor/gh_reads"
#: The window the summary covers, in seconds
WINDOW_S = 3600.0
_BUCKET_S = 60


def note(conn: sqlite3.Connection, state: str, trigger: str, ok: bool, now: float, *,
         skipped: bool = False) -> None:
    """Count one read (in a write of its own), or with `skipped` one read not made: its
    trigger fired but the order's burst budget was spent (`queue.BURST_BUDGET`)"""
    with db.write(conn):
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (KEY,)).fetchone()
        try:
            buckets = json.loads(row[0])["buckets"] if row else {}
            if not isinstance(buckets, dict):
                buckets = {}
        except (TypeError, ValueError, KeyError):
            buckets = {}
        oldest = now - WINDOW_S - _BUCKET_S
        buckets = {m: b for m, b in buckets.items() if _minute(m) is not None
                   and float(m) >= oldest}
        minute = str(int(now // _BUCKET_S * _BUCKET_S))
        cell = buckets.setdefault(minute, {}).setdefault(f"{state}/{trigger}", [0, 0, 0])
        cell.extend([0] * (3 - len(cell)))
        if skipped:
            cell[2] += 1
        else:
            cell[0] += 1
            if not ok:
                cell[1] += 1
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                     (KEY, json.dumps({"buckets": buckets}, sort_keys=True)))


def _minute(m: Any) -> float | None:
    try:
        return float(m)
    except (TypeError, ValueError):
        return None


def summary(raw: str | None, now: float) -> dict[str, Any]:
    """`{window_s, total, failed, skipped, by: [{state, trigger, reads, failed, skipped}]}` for
    the reads of the last `WINDOW_S` seconds, from the key's raw value (None: no read
    recorded); `skipped` (additive) counts reads a spent burst budget did not make"""
    totals: dict[tuple[str, str], list[int]] = {}
    try:
        buckets = json.loads(raw)["buckets"] if raw else {}
    except (TypeError, ValueError, KeyError):
        buckets = {}
    for m, cells in (buckets or {}).items():
        start = _minute(m)
        if start is None or start + _BUCKET_S <= now - WINDOW_S or not isinstance(cells, dict):
            continue
        for k, v in cells.items():
            state, _, trigger = str(k).partition("/")
            t = totals.setdefault((state, trigger), [0, 0, 0])
            t[0] += int(v[0])
            t[1] += int(v[1])
            t[2] += int(v[2]) if len(v) > 2 else 0
    by = [{"state": s, "trigger": t, "reads": v[0], "failed": v[1], "skipped": v[2]}
          for (s, t), v in sorted(totals.items())]
    return {"window_s": WINDOW_S, "total": sum(b["reads"] for b in by),
            "failed": sum(b["failed"] for b in by),
            "skipped": sum(b["skipped"] for b in by), "by": by}

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
