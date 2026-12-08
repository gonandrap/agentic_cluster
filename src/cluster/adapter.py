"""How the supervisor starts sessions: one place for the flags it passes (`Runtime`), the
merge queue's session seam (`SessionsAdapter`, `queuestate.Sessions`), and what a start that
failed for a reason outside the session means for its order (`note_start_failure`).

**Start failures that are the environment's, not the session's** (`usage_limit`, `auth_failed`,
`cli_missing`, `config_invalid`, `codex_catalog_missing`) never burn a respawn: the order is
paused with the reason (a `running` order moves to `paused`, any other live state is held in
place: `commands_apply.pause_order`), and nothing of the order is started again before `until`:
the reset time the CLI printed when it can be read ("resets 3pm", or a `|<unix seconds>`
suffix), else a doubling backoff from `BACKOFF_FIRST_S` to `BACKOFF_MAX_S`. A usage-limit pause
is lifted by the supervisor at `until`; the others need the user's `resume` (an expired login, a
missing CLI or Codex model catalog).

**The hook path never fails open.** The `cluster` executable every session's hook command
names is an absolute path resolved when the supervisor starts (`resolve_cluster_bin`: the
running `cluster` from `sys.argv[0]`, else the one on `PATH`, checked executable); none: the
supervisor refuses to run. Before anything is spawned, `hook_selftest` runs the composed
PreToolUse hook command twice, in a throwaway cluster home: a harmless call must exit 0 and
a push to the default branch must exit 2, for each enabled vendor; a vendor that fails has its
orders paused, and when every vendor fails the supervisor refuses to run.
"""

import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from . import db, harness, machines, questions, reopen, sessions, worktrees
from . import queuestate as qs
from .commands_apply import hold, pause_order
from .errors import VerbError
from .orders import order_row

#: Start failures caused by the environment: the order waits, no respawn is counted
ENV_FAILURES = ("usage_limit", "auth_failed", "cli_missing", "config_invalid",
                "codex_catalog_missing")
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
#: Reviewer and integrator starts per take beyond the first, before the task fails
RESPAWN_CAP = 2
SPAWN_KEY = "supervisor/{task_id}/{role}-spawns"


#: The identity the hook self-test runs as (in a throwaway cluster home)
SELFTEST_CLUSTER, SELFTEST_TASK, SELFTEST_SESSION = "k-5e1f7e57", "t-5e1f7e57", "s-5e1f7e57"
SELFTEST_TIMEOUT_S = 30.0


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


def hook_selftest(cluster_bin: str, env: Mapping[str, str] | None = None,
                  default_branch: str = "main") -> dict[str, Any]:
    """Run each enabled vendor's composed PreToolUse hook command (as a worker;
    `Vendor.selftest`) twice in a throwaway cluster home with no store (nothing is recorded):
    reading a file in its own worktree must be allowed, `git push` to `default_branch`
    refused, each in that vendor's protocol (Claude and Codex: exit 0 and 2). Claude's result
    is the top level (as before); every other vendor's is under `vendors.<name>`. A vendor that
    fails is named under `failed.<name>` (its `case`, `expected`, `exit`, `stderr`, `detail`):
    only its orders wait (D39 as amended). VerbError `hook_selftest_failed` (the first
    failure's fields) when every vendor fails: nothing can start"""
    from . import vendors

    with tempfile.TemporaryDirectory(prefix="cluster-selftest-") as tmp:
        home = Path(tmp) / "cluster-home"
        wt = home / "clusters" / SELFTEST_CLUSTER / "wt" / SELFTEST_TASK
        wt.mkdir(parents=True)
        (wt / "README.md").write_text("self-test\n")
        user_home = str(Path.home())
        base = harness.scrub_env(dict(os.environ if env is None else env))
        out: dict[str, Any] = {}
        failed: dict[str, dict[str, Any]] = {}
        names = vendors.names()
        for name in names:
            command, cases = vendors.get(name).selftest(
                cluster_bin, str(home), SELFTEST_SESSION,
                f"work/{SELFTEST_CLUSTER}/{SELFTEST_TASK}", user_home, str(wt), default_branch)
            got: dict[str, Any] = {"command": command}
            for case, (stdin, want) in cases.items():
                try:
                    p = subprocess.run(["/bin/sh", "-c", command], input=stdin,
                                       capture_output=True, text=True, env=base, cwd=str(wt),
                                       timeout=SELFTEST_TIMEOUT_S)
                    code, err = p.returncode, p.stderr.strip()[:300]
                except (OSError, subprocess.TimeoutExpired) as exc:
                    code, err = None, f"{type(exc).__name__}: {exc}"[:300]
                got[case] = code
                if code != want:
                    failed[name] = {"case": case, "expected": want, "exit": code,
                                    "stderr": err, "vendor": name,
                                    "detail": f"the {name} session hook {case!r} exited {code},"
                                    f" not {want}: the supervisor will not start sessions"}
                    break
            if name == vendors.DEFAULT:
                out.update(got)
            else:
                out.setdefault("vendors", {})[name] = got
        if failed and len(failed) == len(names):
            raise VerbError("hook_selftest_failed", **next(iter(failed.values())))
        if failed:
            out["failed"] = failed
        return out


def spawn_key(task_id: str, role: str) -> str:
    return SPAWN_KEY.format(task_id=task_id, role=role)


def lost_reason(conn: sqlite3.Connection, session_id: str) -> str | None:
    """The reason the session was recorded `lost` with (its last `session` event)"""
    for r in conn.execute("SELECT payload FROM events WHERE type = 'session' AND order_id ="
                          " (SELECT order_id FROM sessions WHERE session_id = ?)"
                          " ORDER BY id DESC", (session_id,)):
        p = json.loads(r["payload"])
        if p.get("session_id") == session_id and p.get("state") == "lost":
            return p.get("reason")
    return None


def losses_since(conn: sqlite3.Connection, task_id: str, role: str, since: float) -> int:
    """`role` sessions of the task lost since `since`, environment losses not counted"""
    rows = conn.execute("SELECT session_id FROM sessions WHERE task_id = ? AND role = ? AND"
                        " state = 'lost' AND created_at >= ?", (task_id, role, since)).fetchall()
    return sum(1 for r in rows if lost_reason(conn, r["session_id"]) not in ENV_FAILURES)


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
    """Nothing of the order starts or resumes before the recorded `until`, nor while a pause
    holds it in place (`commands_apply.hold`)"""
    if hold(conn, order_id) is not None:
        return True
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
        """`sessions.spawn` with the runtime's flags; a task's model and effort overrides
        (`task new --model/--effort`) win over the order's"""
        o = overrides or {}
        return sessions.spawn(conn, order_id, role, task_id, prompt=prompt,
                              parent_session_id=parent, cluster_bin=self.cluster_bin,
                              env=self.env, config=self.claude_config, home=self.home,
                              now=now, model=o.get("model") or None,
                              effort=o.get("effort") or None)

    def stop(self, conn: sqlite3.Connection, session_id: str, *, end: bool = False,
             remove: bool = False) -> sqlite3.Row:
        return sessions.stop(conn, session_id, end=end, remove=remove, env=self.env,
                             home=self.home)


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
               prompt: str, take: str = "") -> str | None:
        """Start a `role` session for `task_id`. Losses are counted per `take` (a reviewer's
        PR head, an integrator's repair round): a session of that role lost since the take
        began, a failed start included; past `RESPAWN_CAP` the task fails `<role>_lost` and
        the lead is told once. An environment loss (usage limit, login, CLI) is not counted:
        it pauses the order instead (`note_start_failure`)."""
        now = self._ts()
        if limited(conn, order_id, now):
            return None
        k = spawn_key(task_id, role)
        rec = qs.get(conn, k) or {}
        if rec.get("take") != take:
            rec = {"take": take, "since": now}
            qs.store(conn, k, rec)
        losses = losses_since(conn, task_id, role, float(rec["since"]))
        if losses > RESPAWN_CAP:
            self._give_up(conn, order_id, role, task_id, losses, now)
            return None
        try:
            row = self.rt.spawn(conn, order_id, role, task_id, prompt=prompt,
                                parent=questions.current_lead(conn, order_id), now=now)
        except sessions.SessionError as exc:
            if note_start_failure(conn, order_id, exc.code, exc.detail, now) is None:
                losses = losses_since(conn, task_id, role, float(rec["since"]))
                if losses > RESPAWN_CAP:
                    self._give_up(conn, order_id, role, task_id, losses, now)
            return None
        return row["session_id"]

    def _give_up(self, conn: sqlite3.Connection, order_id: str, role: str, task_id: str,
                 count: int, now: float) -> None:
        """The task fails `<role>_lost`; the lead is told once"""
        with db.write(conn):
            cur = conn.execute("SELECT state FROM tasks WHERE task_id = ?",
                               (task_id,)).fetchone()
            if cur is None or cur["state"] in qs.TERMINAL_TASK:
                return
            questions.withdraw_for_task(conn, task_id, "task_ended", now)
            machines.move_task(conn, task_id, cur["state"], "failed", reason=f"{role}_lost",
                               now=now)
            qs.tell(conn, order_id, f"Task {task_id} failed: its {role} was lost or could not"
                    f" start {count} times. Decide what replaces it.", now)
        for s in live_sessions(conn, order_id=order_id, task_id=task_id):
            self.rt.stop(conn, s["session_id"], end=True, remove=True)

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
        # one live reviewer per PR: one left over from an earlier take is ended first
        for s in live_sessions(conn, order_id=order_id, task_id=task_id, roles=("reviewer",)):
            self.rt.stop(conn, s["session_id"], end=True, remove=True)
        return self._start(conn, order_id, "reviewer", task_id, brief, take=f"{pr}@{head_sha}")

    def spawn_integrator(self, conn: sqlite3.Connection, order_id: str, task_id: str,
                         branch: str, brief: str) -> str | None:
        worktrees.add_task_worktree(conn, order_id, task_id, config=self.rt.claude_config,
                                    home=self.rt.home)
        order = order_row(conn, order_id)
        text = (f"Task {task_id}: repair. Your branch: {branch}; its PR goes into "
                f"cluster/{order['cluster_id']}.\n\n{brief}")
        context = reopen.repair_context(conn, task_id)
        if context:  # a reopened task: what the lead asked for, and that the code moved
            text += "\n\n" + context
        repair = qs.get(conn, qs.key(task_id, "repair")) or {}
        return self._start(conn, order_id, "integrator", task_id, text,
                           take=str(repair.get("at") or repair.get("pr") or ""))

    def rest_task(self, conn: sqlite3.Connection, order_id: str, task_id: str) -> None:
        """An integrated task (design 3.11): its integrator and reviewer end; a `work` task's
        worker rests for a reopen: its process is stopped once its turn ended (a `working`
        one is left to end it), its state and worktree kept. No worker left: the worktree
        goes, as before"""
        task = conn.execute("SELECT kind FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        kept = False
        for s in live_sessions(conn, order_id=order_id, task_id=task_id):
            if s["role"] == "worker" and task is not None and task["kind"] == "work":
                kept = True
                if s["state"] in ("idle", "parked") and s["short_id"] and s["stopped_at"] is None:
                    self.rt.stop(conn, s["session_id"])
                continue
            self.rt.stop(conn, s["session_id"], end=True, remove=True)
        if not kept:
            worktrees.remove_task_worktree(conn, order_id, task_id,
                                           config=self.rt.claude_config, home=self.rt.home)
