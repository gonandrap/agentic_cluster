"""How the supervisor starts sessions: one place for the flags it passes (`Runtime`), the
merge queue's session seam (`SessionsAdapter`, `queuestate.Sessions`), and what a start that
failed for a reason outside the session means for its order (`note_start_failure`).

**Start failures that are the environment's, not the session's** (`usage_limit`,
`auth_failed`, `cli_missing`) never burn a respawn: the order is paused with the reason (a
`running` order; `finishing` and `ready_for_main` go through `running`, the only path the
cluster table has), a `starting` order just waits, and nothing of the order is started again
before `until`: the reset time the CLI printed when it can be read ("resets 3pm", or a
`|<unix seconds>` suffix), else a doubling backoff from `BACKOFF_FIRST_S` to `BACKOFF_MAX_S`.
A usage-limit pause is lifted by the supervisor at `until`; the others need the user's
`resume` (an expired login, a missing CLI).
"""

import inspect
import re
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from . import db, questions, sessions, worktrees
from . import queuestate as qs
from .commands_apply import pause_order
from .orders import order_row

#: Start failures caused by the environment: the order waits, no respawn is counted
ENV_FAILURES = ("usage_limit", "auth_failed", "cli_missing")
LIMIT_KEY = "supervisor/{order_id}/limit"
BACKOFF_FIRST_S = 300.0
BACKOFF_MAX_S = 3600.0
#: A failure this long after the previous one starts the backoff again
BACKOFF_RESET_S = 3600.0
#: Margin after a printed reset time
RESET_MARGIN_S = 60.0
_RESETS_AT = re.compile(r"\bresets?\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\b",
                        re.IGNORECASE)
_RESETS_UNIX = re.compile(r"\|(\d{10})\b")
LIVE_SESSION = ("spawning", "working", "idle", "parked")


def limit_key(order_id: str) -> str:
    return LIMIT_KEY.format(order_id=order_id)


def reset_time(text: str, now: float) -> float | None:
    """When the limit the CLI printed resets, as Unix seconds (local time), if it says"""
    m = _RESETS_UNIX.search(text or "")
    if m:
        at = float(m.group(1))
        return at + RESET_MARGIN_S if at > now else None
    m = _RESETS_AT.search(text or "")
    if not m:
        return None
    hour, minute, half = int(m.group(1)), int(m.group(2) or 0), (m.group(3) or "").lower()
    if half:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if half == "pm" else 0)
    if hour > 23 or minute > 59:
        return None
    base = datetime.fromtimestamp(now)
    at = base.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if at.timestamp() <= now:
        at += timedelta(days=1)
    return at.timestamp() + RESET_MARGIN_S


def limit(conn: sqlite3.Connection, order_id: str) -> dict[str, Any] | None:
    return qs.get(conn, limit_key(order_id))


def limited(conn: sqlite3.Connection, order_id: str, now: float) -> bool:
    """Nothing of the order starts before the recorded `until`"""
    held = limit(conn, order_id)
    return bool(held) and float(held.get("until") or 0) > now


def note_start_failure(conn: sqlite3.Connection, order_id: str, code: str, detail: str,
                       now: float) -> dict[str, Any] | None:
    """Record an environment start failure (`code`, the CLI's text in `detail`) for the order
    and pause it; None for any other failure (the caller's respawn rules apply)"""
    if code not in ENV_FAILURES:
        return None
    with db.write(conn):
        prior = qs.get(conn, limit_key(order_id)) or {}
        fresh = not prior or now - float(prior.get("at") or 0) > BACKOFF_RESET_S
        attempts = 1 if fresh else int(prior.get("attempts") or 0) + 1
        until = reset_time(detail, now) if code == "usage_limit" else None
        if until is None:
            until = now + min(BACKOFF_MAX_S, BACKOFF_FIRST_S * 2 ** (attempts - 1))
        held = {"code": code, "at": now, "until": until, "attempts": attempts,
                "detail": (detail or "")[:300]}
        qs.put(conn, limit_key(order_id), held)
        pause_order(conn, order_row(conn, order_id), code, now)
    return held


def clear_limit(conn: sqlite3.Connection, order_id: str) -> None:
    with db.write(conn):
        qs.put(conn, limit_key(order_id), None)


@dataclass(frozen=True)
class Runtime:
    """What every session start needs: where the cluster lives, the Claude config the trust
    entries go to, the environment `claude` runs in, and the `cluster` executable the hook
    command names"""

    home: Path | None = None
    claude_config: Path | None = None
    env: Mapping[str, str] | None = None
    cluster_bin: str = "cluster"

    def spawn(self, conn: sqlite3.Connection, order_id: str, role: str,
              task_id: str | None = None, *, prompt: str, parent: str | None = None,
              overrides: Mapping[str, str] | None = None,
              now: float | None = None) -> sqlite3.Row:
        """`sessions.spawn` with the runtime's flags. Model and effort overrides are passed
        only when `sessions.spawn` takes them (step 8 does not yet: see the PR)"""
        accepted = inspect.signature(sessions.spawn).parameters
        extra = {k: v for k, v in (overrides or {}).items() if k in accepted and v}
        return sessions.spawn(conn, order_id, role, task_id, prompt=prompt,
                              parent_session_id=parent, cluster_bin=self.cluster_bin,
                              env=self.env, config=self.claude_config, home=self.home,
                              now=now, **extra)

    def stop(self, conn: sqlite3.Connection, session_id: str, *, end: bool = False,
             remove: bool = False) -> sqlite3.Row:
        return sessions.stop(conn, session_id, end=end, remove=remove, env=self.env)


def live_sessions(conn: sqlite3.Connection, *, order_id: str | None = None,
                  task_id: str | None = None, roles: tuple[str, ...] | None = None
                  ) -> list[sqlite3.Row]:
    where = [f"state IN ({','.join('?' * len(LIVE_SESSION))})"]
    params: list[Any] = [*LIVE_SESSION]
    if order_id is not None:
        where.append("order_id = ?")
        params.append(order_id)
    if task_id is not None:
        where.append("task_id = ?")
        params.append(task_id)
    if roles:
        where.append(f"role IN ({','.join('?' * len(roles))})")
        params += list(roles)
    return conn.execute(f"SELECT * FROM sessions WHERE {' AND '.join(where)}"
                        " ORDER BY created_at, rowid", params).fetchall()


class SessionsAdapter:
    """The merge queue's seam to sessions (`queuestate.Sessions`). Each call is idempotent
    (`sessions.spawn` records the row first and returns a live one) and returns None when it
    cannot start one now (an environment failure, recorded for the order)."""

    def __init__(self, rt: Runtime, now: float | None = None) -> None:
        self.rt = rt
        self.now = now

    def _ts(self) -> float:
        return db.now() if self.now is None else self.now

    def _start(self, conn: sqlite3.Connection, order_id: str, role: str, task_id: str,
               prompt: str) -> str | None:
        if limited(conn, order_id, self._ts()):
            return None
        try:
            row = self.rt.spawn(conn, order_id, role, task_id, prompt=prompt,
                                parent=questions.current_lead(conn, order_id))
        except sessions.SessionError as exc:
            note_start_failure(conn, order_id, exc.code, exc.detail, self._ts())
            return None
        return row["session_id"]

    def spawn_reviewer(self, conn: sqlite3.Connection, order_id: str, pr: int, head_sha: str,
                       brief: str) -> str | None:
        found = conn.execute("SELECT task_id FROM prs WHERE order_id = ? AND number = ?",
                             (order_id, pr)).fetchone()
        task_id = found["task_id"] if found and found["task_id"] else None
        if task_id is None:
            t = conn.execute("SELECT task_id FROM tasks WHERE order_id = ? AND pr = ?",
                             (order_id, pr)).fetchone()
            task_id = t["task_id"] if t else None
        if task_id is None:
            return None
        # a fresh reviewer per take: one left over from an earlier take is ended first
        for s in live_sessions(conn, order_id=order_id, task_id=task_id, roles=("reviewer",)):
            self.rt.stop(conn, s["session_id"], end=True, remove=True)
        return self._start(conn, order_id, "reviewer", task_id, brief)

    def spawn_integrator(self, conn: sqlite3.Connection, order_id: str, task_id: str,
                         branch: str, brief: str) -> str | None:
        worktrees.add_task_worktree(conn, order_id, task_id, config=self.rt.claude_config,
                                    home=self.rt.home)
        order = order_row(conn, order_id)
        text = (f"Task {task_id}: repair. Your branch: {branch}; its PR goes into "
                f"cluster/{order['cluster_id']}.\n\n{brief}")
        return self._start(conn, order_id, "integrator", task_id, text)

    def end_task(self, conn: sqlite3.Connection, order_id: str, task_id: str) -> None:
        for s in live_sessions(conn, order_id=order_id, task_id=task_id):
            self.rt.stop(conn, s["session_id"], end=True, remove=True)
        worktrees.remove_task_worktree(conn, order_id, task_id, config=self.rt.claude_config,
                                       home=self.rt.home)
