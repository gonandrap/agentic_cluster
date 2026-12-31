# cluster hook protocol 1
"""The supervisor: the cluster's loop (design 3.2; build step 9)

`cluster supervisor run` is one foreground process per cluster home (`flock` on
`$CLUSTER_HOME/supervisor.lock`), meant for a systemd user unit (`cluster supervisor unit`
prints one). Every `interval` seconds it runs `Supervisor.tick`: small stages, each idempotent
and crash-safe (it re-reads the store and acts only through compare-and-set moves, so a crash at
any point is finished by the next tick and never doubled), each isolated (an exception is
recorded in the tick's result and the other stages still run), and each bounded per order
(`Config.order_budget_s`; orders are taken in a rotating order, so a slow one never starves
the rest). Long external work, the merge queue's `test_cmd` and CI waits, runs in one worker
thread per order with its own store connection, under the queue's own lease.

Stages, in tick order (what each calls outside the store in brackets):

- `commands`: apply pending client commands (`gh pr view` for `feedback merged`).
- `limits`: lift a usage-limit pause once its reset time passed.
- `fuse`: an order past its session or wall-hour total pauses (`ceiling`).
- `hold`: stop the live sessions of `paused`, held and `ready_for_main` orders (`claude stop`).
- `starting`: clone, integration branch, guard, trust, the lead, then `running` (`git`,
  `claude --bg`).
- `guards`: `ensure_guard` on every clone; a second repair pauses the order (`git config`).
- `reconcile`: one roster read, `reconcile_one` per session, then `as_of` (`claude agents`).
- `lost`: a lost worker respawned with what was done, up to a cap; a lost lead replaced with
  a handover from the records (`git log`, `claude --bg`).
- `questions`: `questions.tick`.
- `answers`: an idle or parked asker's answer by resume (unless a fresh `cluster wait` will
  deliver it), then delivered (`claude --resume`).
- `reopen`: a lead's reopen of a merged task: its resting worker's branch refreshed onto the
  integration head, the request mailed with what moved, the same session resumed (`git`,
  `claude --resume`); a worker that cannot be resumed gives the reopen up (`reopen`). A
  resumed reopen whose worker sits idle `reopen_idle_s` with no new commit: the lead is told
  once, and one `stalled` event (`reason: reopen_idle`) (`git rev-parse`). A running task
  whose worker sits idle `worker_idle_s` with nothing delivered, no question waiting and no
  mail on its way: the lead is told once per idle turn, one `stalled` (`reason:
  worker_idle`).
- `mail`: an idle session's mail by resume; an idle lead's unread items (`claude --resume`).
  A resting worker (its PR merged) is not woken by mail: only a reopen wakes it.
- `unpause`: sessions a pause stopped mid-turn resumed (`claude --resume`), resting ones not.
- `turns`: at each turn end, `record_usage` and `refresh_from_worktree` (`git diff`); a
  session that ended or was lost is counted once more (`record_usage`), turn end or not.
- `subagents`: the sessions' subagent transcripts, counted within one byte and time budget per
  tick for every order together (`subagents.Counter`; `subagent_tick_bytes`,
  `subagent_tick_s`, `subagent_file_cap`), resumed across ticks until nothing is left.
- `redrive`: a turn that ended on the usage limit pauses its order (`usage_limit`) until the
  reset; a lead's, worker's or integrator's turn that ended on another API error is mailed to
  continue, `review_redrives` times at most (`redrive.session_errors`).
- `stalled`: what reconcile flagged stalled or blocked gets one nudge, later a
  second event for the client.
- `graph`: `graph.tick`.
- `tasks`: ready tasks get a worktree and a worker; sessions of ended tasks and reviewers with
  a verdict are stopped (`git worktree`, `claude`).
- `queue`: `queue.tick` per `running`, `finishing` and `ready_for_main` order, one thread each
  (`git`, `gh` through `ghcmd`, `claude`). The PR to the default branch is read from GitHub
  only when due (`queue._final_due`; `ready_poll_s`, `ready_poll_slow_s`,
  `ready_slow_after_s`, `finish_poll_s`), each read counted for `cluster doctor`'s `gh_reads`.
- `cleanup`: `merged` and `cancelled` orders, purged `failed` ones (`git push --delete`,
  `gh pr close`, `claude rm`).

The supervisor never merges into or pushes to the default branch: internal merges go through
`ghcmd`, which refuses anything else, and its pushes go through the supervisor pre-push hook.

**Stopping the supervisor does not stop the sessions.** They run under the Claude daemon and
keep working (and spending) with the loop down; `pause` and `cancel` are applied by the loop,
so with the loop down they wait. `cluster supervisor stop-all [--order <id>]` stops every live
session (all orders, or one) with the loop up or down: it first pauses each affected order
(reason `client_stop`, written directly in the store; only `cluster resume` lifts it), then
stops the sessions and marks their rows stopped; it prints what it paused, stopped and could
not stop, and exits non-zero if any remain. The loop resumes and starts nothing of a paused
order, so the sessions stay stopped.

Before anything is spawned the supervisor resolves the absolute path of `cluster` (the hook
command every session runs names it) and runs the hook self-test (`adapter.hook_selftest`);
either failing, it refuses to run. The `selftest` stage runs it again every
`Config.selftest_every_s` (every tick while it fails): a failure pauses every live order with
reason `guard_unavailable` (and a `guard_unavailable` event), a pass lifts those pauses.
The `verification` stage does the same for a vendor's own check (agy's self-test) of an order
whose session start found no verdict yet (`agy_verifying`, `stage_verification`).
The safety fuse (`fuse` stage, `Config.max_sessions_per_order` and `Config.max_hours`) pauses
an order with reason `ceiling` past either total; the spawn path itself refuses a new session
past it (`adapter.fuse_blocks`), so no later stage of the same tick overshoots.
"""

import argparse
import fcntl
import json
import os
import signal
import sqlite3
import sys
import threading
import time
import traceback
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import IO, Any, NoReturn

from . import (
    CONTRACT,
    boundary,
    cleanup,
    clones,
    db,
    denials,
    events,
    gitcmd,
    graph,
    handover,
    interrupt,
    layout,
    machines,
    orderwait,
    overlap,
    prepush,
    procs,
    questions,
    queue,
    redrive,
    refusals,
    registry,
    reopen,
    resources,
    roster,
    sessions,
    subagents,
    units,
    vendors,
    waitverb,
    worktrees,
)
from . import commands_apply as capply
from . import queuestate as qs
from .adapter import (
    ENV_FAILURES,
    UNCOUNTED_LOSSES,
    Runtime,
    SessionsAdapter,
    clear_limit,
    hook_selftest,
    limit,
    limited,
    live_sessions,
    lost_reason,
    note_start_failure,
    resolve_cluster_bin,
)
from .errors import Busy, VerbError
from .lead_verbs import task_overrides
from .orders import order_row, order_uses_subcluster

STAGES = ("commands", "limits", "selftest", "verification", "fuse", "hold", "starting",
          "guards", "pauses", "reconcile",
          "lost", "questions", "answers", "reopen", "mail", "unpause", "turns", "subagents",
          "redrive",
          "stalled", "graph", "tasks", "queue", "cleanup")
LOCK_NAME = "supervisor.lock"
#: Order states whose sessions work
ACTIVE = ("running", "finishing")
#: Order states the merge queue looks at
QUEUED = ("running", "finishing", "ready_for_main")
#: Order states with a clone the guard watches
WITH_CLONE = ("running", "paused", "finishing", "ready_for_main")
#: Order states whose live sessions are stopped (not ended)
HELD = ("paused", "ready_for_main")
TERMINAL_TASK = ("integrated", "failed", "cancelled")
NON_TERMINAL_ORDER = ("held", "starting", "running", "paused", "finishing", "ready_for_main")
WORKER_ROLES = ("worker",)
#: The pause (and event) of a failed periodic hook self-test; lifted when it passes again
GUARD_UNAVAILABLE = "guard_unavailable"
#: A vendor's session start found no verdict of its check (agy's self-test: a guard change, an
#: agy update) and paused the order for good (`agy_unverified`); while that verdict is to come
#: the pause is this one, which the supervisor lifts on a pass (`stage_verification`)
UNVERIFIED, SUBCLUSTER_UNVERIFIED, VERIFYING = (
    "agy_unverified", "agy_subcluster_unverified", "agy_verifying",
)
#: The pause `supervisor stop-all` records: only the client's `resume` lifts it
CLIENT_STOP = "client_stop"
#: VerbError codes of `setup_clone` that no retry fixes: the order fails with the code
SETUP_FATAL = ("bad_tracked_settings", "default_branch_mismatch", "clone_mismatch",
               "no_default_branch", "bad_base_sha", "bad_args")
UNPAUSED = "The cluster was paused and is running again; continue where you were."
NUDGE = ("The supervisor has seen no activity from you for {minutes} minutes. If you are "
         "stuck, ask (`cluster ask`); if you are done, deliver or end your turn.")
LEAD_ITEMS = "Items are waiting for you: run `cluster wait` and handle what it prints."


#: Hook self-tests passed in this process, by `cluster` path
_SELFTESTS: dict[str, dict[str, Any]] = {}


def _checkpoint(name: str) -> None:
    """A named point inside a stage; tests replace this to crash there"""


def default_source(order: sqlite3.Row) -> str:
    """Where an order's repository is cloned from: `$CLUSTER_REPO_SOURCE` with `{repo}`
    (`owner/name`) filled in, else GitHub over HTTPS"""
    template = os.environ.get("CLUSTER_REPO_SOURCE") or "https://github.com/{repo}.git"
    return template.format(repo=order["repo"])


@dataclass
class Config:
    interval: float = 2.0
    restart_window: float = sessions.RESTART_WINDOW_S
    spawn_timeout: float = sessions.SPAWN_TIMEOUT_S
    #: Wall seconds one order may take in one tick before the rest of its work waits
    order_budget_s: float = 20.0
    #: Respawns of a task's lost worker before the task fails
    worker_respawns: int = 2
    #: Replacements of a lost lead before the order fails (`lead_lost`, design 2.4)
    lead_replacements: int = 2
    stall_s: float = sessions.STALL_S
    stall_surface_s: float = 1800.0
    #: A resumed reopen whose worker sits idle this long with no new commit: the lead is told
    reopen_idle_s: float = reopen.IDLE_S
    #: A running task's worker idle this long with nothing delivered, asked or mailed: the
    #: lead is told once per idle turn (`reopen.task_idle_stall`)
    worker_idle_s: float = reopen.IDLE_S
    #: Seconds between two reads of a red final PR's checks while its order is back in
    #: `running` (`queue._red_watch`)
    red_watch_s: float = queue.RED_WATCH_S
    #: Seconds between two reads of the PR to the default branch while its order waits in
    #: `ready_for_main` with nothing changing: `ready_poll_s` during its first
    #: `ready_slow_after_s` in that state, `ready_poll_slow_s` after; and while its CI is
    #: pending in `finishing`, `finish_poll_s`. A move of the default branch (a merge), a
    #: push of the integration branch, entering the state, a restart and a client command
    #: still read at once (`queue._final_due`). Each must be a positive number (`bad_args`)
    ready_poll_s: float = queue.READY_POLL_S
    ready_poll_slow_s: float = queue.READY_POLL_SLOW_S
    ready_slow_after_s: float = queue.READY_SLOW_AFTER_S
    finish_poll_s: float = queue.FINISH_POLL_S
    #: An assigned reviewer idle this long with no verdict is re-driven (woken, or replaced
    #: when it made no API call), and `review_redrives` re-drives per PR head before the
    #: review is escalated to the lead and the client (`redrive`); the same bound caps the
    #: re-drives of a session's turns that ended on an API error
    reviewer_idle_s: float = redrive.REVIEWER_IDLE_S
    review_redrives: int = redrive.REDRIVES
    #: The subagents stage's budget per tick, for every order together: bytes read, seconds
    #: spent; what is left resumes at the next ticks. A subagent file is read no further than
    #: `subagent_file_cap` bytes (a gap of its order's cost, never silent)
    subagent_tick_bytes: int = subagents.TICK_BYTES
    subagent_tick_s: float = subagents.TICK_S
    subagent_file_cap: int = subagents.FILE_CAP
    blocked_s: float = sessions.BLOCKED_WINDOW_S
    lead_unread_s: float = 600.0
    #: A lead with no background `cluster wait` (agy) is woken for waiting items after this,
    #: doubled after each wake that left the same items unread, up to `lead_unread_s`
    lead_wake_floor_s: float = 30.0
    #: Transient setup failures (git) before a `starting` order fails
    setup_retries: int = 3
    #: The safety fuse (a runaway brake on totals, not a cap on parallel agents): sessions
    #: ever started for an order, and its wall hours in `starting`/`running`/`finishing`.
    #: Past either the order pauses (`ceiling`); `resume` raises it by the same amount; 0: off
    max_sessions_per_order: int = 60
    max_hours: float = 24.0
    #: Seconds between the hook self-test's re-runs while it passes (it re-runs every tick
    #: while it fails); a failure pauses every live order (`guard_unavailable`)
    selftest_every_s: float = 300.0
    #: Consecutive ticks whose guard could not look (`GuardUnknown`) before the order is
    #: reported: one `guard_unknown` event and a `cluster doctor` problem line
    guard_unknown_after: int = prepush.UNKNOWN_REPORT_AFTER
    #: Run each order's merge queue in its own thread (tests run it inline)
    threaded_queue: bool = True
    queue_join_s: float = 10.0
    #: On SIGTERM/SIGINT: seconds the queue threads in flight get to finish their step after
    #: the tick in flight ends (each step is crash-safe, so one cut later is redone)
    stop_grace_s: float = 20.0
    source: Callable[[sqlite3.Row], str] = default_source
    rt: Runtime = field(default_factory=Runtime)

    def __post_init__(self) -> None:
        for name in POLL_KEYS:  # 0 or a non-number would read GitHub every tick: refused
            queue.check_poll(name, getattr(self, name))


#: The `Config` keys of the final PR's read cadence (`queue._final_due`)
POLL_KEYS = ("ready_poll_s", "ready_poll_slow_s", "ready_slow_after_s", "finish_poll_s")


@dataclass
class TickResult:
    now: float
    stages: dict[str, Any] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)
    #: Stages not run because the process is stopping (`interrupt.stopping`)
    skipped: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        out = {"now": self.now, "stages": self.stages, "errors": self.errors}
        if self.skipped:
            out["skipped"] = self.skipped  # additive: only on a tick cut short by a stop
        return out


def _key(owner: str, what: str) -> str:
    return f"supervisor/{owner}/{what}"


#: Order states whose wall time the fuse counts
WORKING = capply.WORKING
working_hours = capply.working_hours


def _orders(conn: sqlite3.Connection, states: tuple[str, ...]) -> list[sqlite3.Row]:
    return conn.execute(f"SELECT * FROM orders WHERE state IN ({','.join('?' * len(states))})"
                        " ORDER BY created_at, rowid", states).fetchall()


class Supervisor:
    """One supervisor's memory between ticks (restart windows, turn ends seen, queue threads);
    everything durable is in the store"""

    def __init__(self, config: Config | None = None) -> None:
        self.config = config or Config()
        rt = self.config.rt
        # the hook command every session runs names this file: absolute, executable, or no run
        self.rt = replace(rt, cluster_bin=resolve_cluster_bin(
            rt.cluster_bin, path=(rt.env or os.environ).get("PATH")))
        self.pidless_since: dict[str, float] = {}
        self.blocked_since: dict[str, float] = {}
        #: flag episodes recorded for their `stall_cleared` event (`sessions.reconcile_one`);
        #: no decision reads it
        self.episodes: dict[str, float] = {}
        #: session id -> (last turn end, ended): what `stage_turns` last counted
        self.turns: dict[str, tuple[float | None, bool]] = {}
        #: the subagents stage's memory (each order's counted ids, who was served last)
        self.subagents = subagents.Counter()
        #: session id -> the turn end whose transcript `stage_redrive` already read
        self.error_turns: dict[str, float] = {}
        self.threads: dict[str, threading.Thread] = {}
        self.queue_results: dict[str, Any] = {}
        self.ticks = 0
        self._spent: dict[str, float] = {}
        self._roster: list[roster.Row] | None = None
        #: When the hook self-test last ran in this supervisor, and whether it passed
        self._selftest_at: float | None = None
        self._guard_ok = True

    # -- the tick

    def _apply_resources(self) -> None:
        """Apply per-home resource limits (`$CLUSTER_HOME/resources.toml`); cached on config
        hash when unchanged, and never raises so a resource issue cannot crash the loop."""
        try:
            resources.apply(self.rt.home)
        except Exception as exc:  # noqa: BLE001 - a resource issue never crashes the supervisor
            print(f"cluster supervisor: resources: {type(exc).__name__}: {str(exc)[:300]}",
                  file=sys.stderr)

    def tick(self, conn: sqlite3.Connection, now: float | None = None) -> TickResult:
        ts = db.now() if now is None else now
        #: the tick runs on the wall clock (no caller's fixed time): the inline queue stamps
        #: a merge when it lands, not at the tick's start
        self._live_clock = now is None
        result = TickResult(ts)
        self._spent = {}
        self._roster = None
        if not interrupt.stopping():
            self._apply_resources()
        for name in STAGES:
            if interrupt.stopping():
                # stopping: the stage in flight finished, nothing new starts
                result.skipped.append(name)
                continue
            try:
                _checkpoint(name)
                result.stages[name] = getattr(self, f"stage_{name}")(conn, ts)
            except Exception as exc:  # one stage's failure never stops the others
                if conn.in_transaction:
                    conn.rollback()
                result.errors[name] = f"{type(exc).__name__}: {str(exc)[:300]}"
                print(f"cluster supervisor: stage {name}: {result.errors[name]}\n"
                      f"{traceback.format_exc(limit=4)}", file=sys.stderr)
        self.ticks += 1
        return result

    def _rotated(self, rows: list[sqlite3.Row]) -> list[sqlite3.Row]:
        if not rows:
            return rows
        k = self.ticks % len(rows)
        return rows[k:] + rows[:k]

    def _over(self, order_id: str) -> bool:
        return self._spent.get(order_id, 0.0) >= self.config.order_budget_s

    @contextmanager
    def _timed(self, order_id: str) -> Iterator[None]:
        t0 = time.monotonic()
        try:
            yield
        finally:
            self._spent[order_id] = self._spent.get(order_id, 0.0) + time.monotonic() - t0

    def _per_order(self, rows: list[sqlite3.Row], fn: Callable[[sqlite3.Row], Any]
                   ) -> dict[str, Any]:
        """`fn` per order, rotated, each isolated and timed; an order over its budget waits"""
        out: dict[str, Any] = {}
        for o in self._rotated(rows):
            oid = o["order_id"]
            if self._over(oid) or interrupt.stopping():
                out[oid] = "deferred"
                continue
            try:
                with self._timed(oid):
                    r = fn(o)
            except Exception as exc:
                r = {"error": f"{type(exc).__name__}: {str(exc)[:300]}"}
            if r:
                out[oid] = r
        return out

    # -- commands, limits, hold

    def stage_commands(self, conn: sqlite3.Connection, now: float) -> list[dict[str, Any]]:
        return capply.apply_pending(conn, now)

    def stage_limits(self, conn: sqlite3.Connection, now: float) -> dict[str, Any]:
        """A usage-limit pause ends at its reset time; a passed limit of an order that no
        longer waits on it is forgotten"""
        out: dict[str, Any] = {}
        for k in conn.execute("SELECT key FROM meta WHERE key LIKE 'supervisor/%/limit'"
                              ).fetchall():
            oid = k["key"].split("/")[1]
            held = limit(conn, oid)
            o = conn.execute("SELECT * FROM orders WHERE order_id = ?", (oid,)).fetchone()
            if held is None or o is None or float(held.get("until") or 0) > now:
                continue
            if capply.is_paused(conn, o):
                if capply.pause_reason(conn, o) != "usage_limit":
                    continue  # a pause for another reason (login, CLI): the user resumes it
                with db.write(conn):
                    capply.resume_order(conn, order_row(conn, oid), "usage_limit_reset", now)
                out[oid] = "resumed"
            clear_limit(conn, oid)
        return out

    def stage_fuse(self, conn: sqlite3.Connection, now: float) -> dict[str, Any]:
        """The safety fuse: an order past `max_sessions_per_order` sessions ever started, or
        past `max_hours` of wall time in a working state, pauses with reason `ceiling` (its
        `cluster_state` event carries the numbers). Never lifted by the supervisor: the
        client's `resume` continues and raises each limit by its step again"""
        out: dict[str, Any] = {}
        for o in _orders(conn, ("starting", "running", "finishing", "ready_for_main")):
            oid = o["order_id"]
            if capply.hold(conn, oid) is not None:
                continue
            with db.write(conn):
                k = capply.fuse_key(oid)
                fuse = qs.get(conn, k)
                if fuse is None:
                    fuse = {"sessions": self.config.max_sessions_per_order,
                            "hours": self.config.max_hours,
                            "step_sessions": self.config.max_sessions_per_order,
                            "step_hours": self.config.max_hours, "tripped": False}
                    qs.put(conn, k, fuse)
                numbers = capply.fuse_over(conn, oid, now)
                if numbers is None:
                    continue
                if capply.pause_order(conn, order_row(conn, oid), "ceiling", now,
                                      fields=numbers) is not None:
                    qs.put(conn, k, {**fuse, "tripped": True})
                    out[oid] = numbers
        return out

    def stage_hold(self, conn: sqlite3.Connection, now: float) -> dict[str, Any]:
        def hold(o: sqlite3.Row) -> list[str]:
            stopped = []
            for s in live_sessions(conn, order_id=o["order_id"]):
                if s["short_id"] and s["stopped_at"] is None:
                    self.rt.stop(conn, s["session_id"])
                    stopped.append(s["session_id"])
            return stopped
        held = [o for o in _orders(conn, NON_TERMINAL_ORDER)
                if o["state"] in HELD or capply.hold(conn, o["order_id"]) is not None]
        return self._per_order(held, hold)

    # -- the hook self-test, again and again

    def stage_selftest(self, conn: sqlite3.Connection, now: float) -> dict[str, Any] | None:
        """The hook self-test again every `selftest_every_s` (every tick while it fails): the
        `cluster` binary the hook command names can vanish mid-life (a reinstall, a venv
        rebuild). A failure pauses every live order with reason `guard_unavailable` (one
        `guard_unavailable` event each); a pass lifts exactly those pauses again"""
        if self._selftest_at is None and self._guard_ok and _SELFTESTS.get(self.rt.cluster_bin):
            self._selftest_at = now  # passed at this process's start (`Loop.run`)
        due = (self._selftest_at is None or not self._guard_ok
               or now - self._selftest_at >= self.config.selftest_every_s)
        if not due:
            return None
        self._selftest_at = now
        try:
            hook_selftest(self.rt.cluster_bin, self.rt.env)
        except VerbError as exc:
            self._guard_ok = False
            _SELFTESTS.pop(self.rt.cluster_bin, None)
            return {"failed": exc.fields.get("case"),
                    "paused": self._guard_pause(conn, now, exc.fields)}
        self._guard_ok = True
        _SELFTESTS.setdefault(self.rt.cluster_bin, {"passed": now})
        resumed = []
        for o in _orders(conn, NON_TERMINAL_ORDER):
            if capply.pause_reason(conn, o) == GUARD_UNAVAILABLE:
                with db.write(conn):
                    capply.resume_order(conn, order_row(conn, o["order_id"]),
                                        "guard_available", now)
                resumed.append(o["order_id"])
        return {"passed": True, "resumed": resumed} if resumed else None

    def _guard_pause(self, conn: sqlite3.Connection, now: float,
                     failure: dict[str, Any]) -> list[str]:
        """Every live order not already paused pauses (`guard_unavailable`), with an event"""
        paused = []
        for o in _orders(conn, NON_TERMINAL_ORDER):
            with db.write(conn):
                row = order_row(conn, o["order_id"])
                if capply.is_paused(conn, row):
                    continue
                if capply.pause_order(conn, row, GUARD_UNAVAILABLE, now) is None:
                    continue
                events.append_for_order(conn, GUARD_UNAVAILABLE, o["order_id"], ts=now,
                                        cluster_bin=self.rt.cluster_bin,
                                        case=failure.get("case"), exit=failure.get("exit"),
                                        stderr=failure.get("stderr"))
            paused.append(o["order_id"])
        return paused

    # -- a vendor's own check (agy: its self-test) for an order that waits on it

    def _verify_order(self, v: vendors.Vendor, o: sqlite3.Row, env: Mapping[str, str], *,
                      start: bool) -> tuple[str, str | None, str]:
        """Run base verification and, when `o` resolves any role to `allow_subcluster = True`,
        subcluster verification too. Returns `(status, why, fail_rule)`."""
        status, why = v.verification(env, start=start)
        if status != "passed":
            return status, why, f"{v.name}_unverified"
        if order_uses_subcluster(o, self.rt.home):
            sub_status, sub_why = v.verification(env, start=start, subcluster=True)
            if sub_status != "passed":
                return sub_status, sub_why, f"{v.name}_subcluster_unverified"
        return "passed", None, f"{v.name}_unverified"

    def stage_verification(self, conn: sqlite3.Connection, now: float) -> dict[str, Any]:
        """A session start that finds no verdict of its vendor's check (agy's self-test: a
        guard change, an agy update, of a running order) pauses the order for good
        (`agy_unverified` / `agy_subcluster_unverified`), and only `_start` starts the check,
        for `starting` orders. So each such pause is looked at once (its `since`): when the
        verdict is still to come (`pending`), the pause becomes `agy_verifying`. That one waits
        for the check, started here in the background (`verification(start=True)`: one at a
        time, never twice, a retry only when due): a pass lifts it (`agy_verified`), a failure
        pauses the order for good (`agy_unverified` / `agy_subcluster_unverified`, one
        `guard_refused` event naming why). A pause for a failure known when it was made is left
        to `cluster resume`; nothing starts while either lasts"""
        env = os.environ if self.rt.env is None else self.rt.env
        out: dict[str, Any] = {}
        for o in _orders(conn, NON_TERMINAL_ORDER):
            oid, reason = o["order_id"], capply.pause_reason(conn, o)
            v = vendors.for_teardown(o)
            if v is None or reason not in (UNVERIFIED, SUBCLUSTER_UNVERIFIED, VERIFYING):
                continue
            seen = capply.verification_key(oid)
            if reason in (UNVERIFIED, SUBCLUSTER_UNVERIFIED):
                h = capply.hold(conn, oid)
                since = h.get("at") if h is not None else o["paused_at"]
                if since is not None and qs.get(conn, seen) == since:
                    continue  # looked at already: the client's `resume` lifts it
                if not capply.was_pending_unverified(conn, oid):
                    with db.write(conn):
                        qs.put(conn, seen, since)
                    continue
                status, why, rule = self._verify_order(v, o, env, start=self._guard_ok)
                with db.write(conn):
                    qs.put(conn, seen, since)
                    capply.set_pause_reason(conn, order_row(conn, oid), VERIFYING, now)
            else:
                status, why, rule = self._verify_order(v, o, env, start=self._guard_ok)
            if status == "pending":
                out[oid] = "waiting_verification"
            elif status != "passed":
                out[oid] = self._unverified(conn, oid, rule, why or status, now)
            elif self._guard_ok:  # a failing hook self-test keeps every order paused
                with db.write(conn):
                    capply.resume_order(conn, order_row(conn, oid), "agy_verified", now)
                out[oid] = "resumed"
        return out

    # -- starting

    def ensure_selftest(self) -> dict[str, Any]:
        """The hook self-test (`adapter.hook_selftest`), once per `cluster` path per process;
        raises `hook_selftest_failed`: nothing is started"""
        done = _SELFTESTS.get(self.rt.cluster_bin)
        if done is None:
            done = hook_selftest(self.rt.cluster_bin, self.rt.env)
            _SELFTESTS[self.rt.cluster_bin] = done
        return done

    def stage_starting(self, conn: sqlite3.Connection, now: float) -> dict[str, Any]:
        rows = _orders(conn, ("starting",))
        if rows and not self._guard_ok:
            return {}  # the periodic self-test failed: those orders are paused meanwhile
        if rows:
            self.ensure_selftest()  # a failure leaves every order `starting`
        return self._per_order(rows, lambda o: self._start(conn, o, now))

    def _start(self, conn: sqlite3.Connection, o: sqlite3.Row, now: float) -> Any:
        oid = o["order_id"]
        if limited(conn, oid, now):
            return "waiting_limit"
        v = vendors.for_teardown(o)
        if v is not None:
            # the vendor's own check (agy: its self-test), never run inside a session's start:
            # started in the background, the order waits; a failure pauses it
            status, why, rule = self._verify_order(
                v, o, os.environ if self.rt.env is None else self.rt.env, start=True)
            if status == "pending":
                return "waiting_verification"
            if status != "passed":
                return self._unverified(conn, oid, rule, why or status, now)
        attempts_key = _key(oid, "setup")
        try:
            clones.setup_clone(conn, oid, self.config.source(o), config=self.rt.claude_config,
                               home=self.rt.home)
        except VerbError as exc:
            if exc.error in SETUP_FATAL:
                with db.write(conn):
                    machines.move_order(conn, oid, "starting", "failed", reason=exc.error,
                                        now=now)
                return {"failed": exc.error}
            raise
        except gitcmd.GitError as exc:
            if exc.interrupted and interrupt.stopping():
                return {"interrupted": str(exc)[:300]}  # stopping: no attempt spent
            with db.write(conn):
                n = int(qs.get(conn, attempts_key) or 0) + 1
                qs.put(conn, attempts_key, n)
                if n >= self.config.setup_retries:
                    machines.move_order(conn, oid, "starting", "failed", reason="setup_failed",
                                        now=now)
                    qs.put(conn, attempts_key, None)
                    return {"failed": "setup_failed", "detail": str(exc)[:300]}
            return {"retry": n, "detail": str(exc)[:300]}
        _checkpoint("starting:cloned")
        lead = questions.current_lead(conn, oid)
        if lead is None:
            try:
                row = self.rt.spawn(conn, oid, "lead", prompt=handover.lead_prompt(o), now=now)
            except sessions.FuseTripped:
                return {"fuse": "tripped"}  # no start burned: the fuse stage pauses the order
            except sessions.SessionError as exc:
                if refusals.permanent(exc.code):
                    return self._refused(conn, oid, exc, now)  # no resume clears it: final
                if (exc.code in (UNVERIFIED, SUBCLUSTER_UNVERIFIED)
                        or capply.is_paused(conn, order_row(conn, oid))):
                    # the holder's own check failed and paused the order: no start is spent
                    return {"paused": exc.code}
                if self.stage_pauses(conn, now) and capply.is_paused(conn, order_row(conn, oid)):
                    return {"paused": exc.code}
                held = note_start_failure(conn, oid, exc.code, exc.detail, now)
                if held is not None:
                    return {"limit": held["code"], "until": held["until"]}
                return self._lead_start_failed(conn, oid, exc.code, now)
            lead = row["session_id"]
        _checkpoint("starting:lead")
        with db.write(conn):
            if order_row(conn, oid)["state"] == "starting":
                machines.move_order(conn, oid, "starting", "running", reason="lead_started",
                                    now=now)
            qs.put(conn, attempts_key, None)
        return {"running": lead}

    def _unverified(self, conn: sqlite3.Connection, oid: str, rule: str, detail: str,
                    now: float) -> dict[str, Any]:
        """The order pauses for good (`rule`), with one `guard_refused` event naming why, as a
        holder's own pause does; `cluster resume` starts it again (a new verdict is checked)"""
        with db.write(conn):
            if capply.pause_for_good(conn, order_row(conn, oid), rule, now):
                h = capply.hold(conn, oid)
                since = h.get("at") if h is not None else order_row(conn, oid)["paused_at"]
                qs.put(conn, capply.verification_key(oid), since)
                events.append_for_order(conn, "guard_refused", oid, ts=now, failure_id=None,
                                        session_id=None, rule=rule, tool=None,
                                        detail=detail[:300])
        return {"paused": rule, "detail": detail[:200]}

    def _refused(self, conn: sqlite3.Connection, oid: str, exc: sessions.SessionError,
                 now: float) -> dict[str, Any]:
        """A lead start refused for a reason no resume clears (`refusals.PERMANENT`): this
        one lost lead is the last. A `starting` order fails (`start_refused`), any other stays
        paused for good with a final reason; nothing spawns again for it"""
        out = refusals.record(conn, oid, exc.code, exc.detail, now)
        return out or {"refused": exc.code}

    def _lead_start_failed(self, conn: sqlite3.Connection, oid: str, code: str,
                           now: float) -> dict[str, Any]:
        with db.write(conn):
            n = int(qs.get(conn, _key(oid, "lead_start")) or 0) + 1
            qs.put(conn, _key(oid, "lead_start"), n)
            if n > self.config.lead_replacements:
                machines.move_order(conn, oid, "starting", "failed", reason="lead_lost",
                                    now=now)
                return {"failed": "lead_lost", "code": code}
        return {"lead_start_failed": code, "attempt": n}

    # -- guards

    def stage_guards(self, conn: sqlite3.Connection, now: float) -> dict[str, Any]:
        def guard(o: sqlite3.Row) -> Any:
            clone = layout.clone_dir(o["cluster_id"], self.rt.home)
            if not (clone / ".git").is_dir():
                return None
            try:
                g = prepush.ensure_guard(clone, self.rt.home)
            except prepush.GuardUnknown as exc:
                # git did not finish (a signal, its time limit): nothing was found, nothing
                # held; the guard runs again next tick, and the queue runs it before any step
                return self._guard_unknown(conn, o["order_id"], str(exc), now)
            except prepush.GuardError as exc:
                self._pause(conn, o["order_id"], "guard_unsafe", now)
                return {"paused": "guard_unsafe", "detail": str(exc)[:200]}
            if qs.get(conn, _key(o["order_id"], "guard_unknown")) is not None:
                qs.store(conn, _key(o["order_id"], "guard_unknown"), None)  # it looked again
            if g.tampered:
                with db.write(conn):
                    events.append_for_order(conn, "guard_refused", o["order_id"], ts=now,
                                            session_id=None, tool=None, rule="guard_repaired",
                                            tampered=g.tampered)
            return self._tamper_check(conn, o["order_id"], now)
        return self._per_order(_orders(conn, WITH_CLONE), guard)

    def _guard_unknown(self, conn: sqlite3.Connection, oid: str, detail: str,
                       now: float) -> dict[str, Any]:
        """Count a tick whose guard could not look; at `guard_unknown_after` in a row, one
        `guard_unknown` event (meta `supervisor/<id>/guard_unknown` keeps the streak, which
        `cluster doctor` reports). Never a hold, never a pass"""
        k = _key(oid, "guard_unknown")
        with db.write(conn):
            rec = qs.get(conn, k) or {"count": 0, "since": now}
            rec["count"] = int(rec["count"]) + 1
            rec["at"], rec["detail"] = now, detail[:200]
            if rec["count"] >= self.config.guard_unknown_after and not rec.get("reported"):
                rec["reported"] = True
                events.append_for_order(conn, "guard_unknown", oid, ts=now,
                                        count=rec["count"], since=rec["since"],
                                        detail=rec["detail"])
            qs.put(conn, k, rec)
        return {"guard": "unknown", "count": rec["count"], "detail": detail[:200]}

    def _tamper_check(self, conn: sqlite3.Connection, oid: str, now: float) -> Any:
        """Two repairs since the order last went `running` (or a hold was lifted) pause it
        (`guard_tampered`)"""
        since = conn.execute("SELECT COALESCE(MAX(id), 0) FROM events WHERE order_id = ? AND"
                             " type = 'cluster_state' AND (json_extract(payload, '$.to') ="
                             " 'running' OR json_extract(payload, '$.held') = 0)",
                             (oid,)).fetchone()[0]
        n = conn.execute("SELECT COUNT(*) FROM events WHERE order_id = ? AND id > ? AND"
                         " type = 'guard_refused' AND json_extract(payload, '$.rule') ="
                         " 'guard_repaired'", (oid, since)).fetchone()[0]
        if n >= 2 and self._pause(conn, oid, "guard_tampered", now):
            return {"paused": "guard_tampered", "repairs": n}
        return {"repairs": n} if n else None

    def stage_pauses(self, conn: sqlite3.Connection, now: float) -> dict[str, Any]:
        """A pause a session's own process recorded and could not make (agy's holder: the
        store was busy past its retries, or it was killed between the record and the pause):
        made here, for good, with the same `guard_refused` event, before `lost` could replace
        the session. Read before the session's directory can be removed"""
        env = os.environ if self.rt.env is None else self.rt.env
        out: dict[str, Any] = {}
        for name in vendors.names():
            v = vendors.get(name)
            for short_id, session_id, reason, detail, fid in v.pending_pauses(env):
                row = conn.execute("SELECT s.session_id, s.order_id, o.state FROM sessions s"
                                   " JOIN orders o ON o.order_id = s.order_id WHERE"
                                   " s.session_id = ?", (session_id,)).fetchone()
                # the holder's pause committed before it was killed (no `pause_done`): its
                # event names the failure, and the pause is not made again
                done = row is not None and conn.execute(
                    "SELECT 1 FROM events WHERE order_id = ? AND type = 'guard_refused' AND"
                    " json_extract(payload, '$.failure_id') = ? LIMIT 1",
                    (row["order_id"], fid)).fetchone() is not None
                if row is not None and row["state"] in NON_TERMINAL_ORDER and not done:
                    with db.write(conn):
                        # one event per pause made: a pause the holder made before it was
                        # killed (no `pause_done` yet) changes nothing here, and adds nothing
                        paused = capply.pause_for_good(conn, order_row(conn, row["order_id"]),
                                                       reason, now)
                        if paused:
                            events.append_for_order(conn, "guard_refused", row["order_id"],
                                                    ts=now, failure_id=fid,
                                                    session_id=row["session_id"],
                                                    rule=reason, tool=None, detail=detail[:300])
                    if paused:
                        out[row["order_id"]] = {"paused": reason, "session": row["session_id"]}
                v.pause_taken(short_id, env)
        return out

    def _pause(self, conn: sqlite3.Connection, oid: str, reason: str, now: float) -> bool:
        with db.write(conn):
            return capply.pause_order(conn, order_row(conn, oid), reason, now) is not None

    # -- reconcile, agents

    def _read_roster(self, conn: sqlite3.Connection) -> list[roster.Row]:
        if self._roster is None:
            self._roster = sessions.read_roster(self.rt.env, conn)
        return self._roster

    def stage_reconcile(self, conn: sqlite3.Connection, now: float) -> dict[str, Any]:
        rows = self._read_roster(conn)
        out: dict[str, Any] = {}
        marks = ",".join("?" * len(handover.LIVE_SESSION))
        omarks = ",".join("?" * len(NON_TERMINAL_ORDER))
        listed = conn.execute(f"SELECT s.session_id, s.order_id, s.claude_session_id,"
                              f" o.state AS order_state FROM"
                              f" sessions s JOIN orders o ON o.order_id = s.order_id WHERE"
                              f" s.state IN ({marks}) AND o.state IN ({omarks})"
                              f" ORDER BY s.created_at",
                              (*handover.LIVE_SESSION, *NON_TERMINAL_ORDER)).fetchall()
        # flag episodes of sessions no longer listed (ended, their order ended) or whose order
        # is paused / held / limited end now: one `stall_cleared` each, for the report;
        # nothing below reads it
        paused = {s["session_id"] for s in listed
                  if s["order_state"] == "paused" or limited(conn, s["order_id"], now)}
        sessions.end_gone_episodes(conn, self.episodes,
                                   {s["session_id"] for s in listed} - paused, now,
                                   paused=paused)
        for s in listed:
            sid, oid = s["session_id"], s["order_id"]
            if limited(conn, oid, now) or self._over(oid):
                continue
            if s["order_state"] == "paused" and not s["claude_session_id"]:
                continue  # a start never recorded is not started again while paused
            try:
                with self._timed(oid):
                    d = sessions.reconcile_one(
                        conn, sid, rows, pidless_since=self.pidless_since,
                        blocked_since=self.blocked_since, now=now,
                        restart_window=self.config.restart_window,
                        spawn_timeout=self.config.spawn_timeout,
                        stall_after=self.config.stall_s,
                        blocked_window=self.config.blocked_s,
                        cluster_bin=self.rt.cluster_bin, env=self.rt.env,
                        config=self.rt.claude_config, home=self.rt.home,
                        episodes=self.episodes)
            except sessions.SessionError as exc:
                self._env_failure(conn, oid, exc, now)
                out[sid] = {"error": exc.code}
                continue
            if d.action in ("error", "lost") and d.reason in ENV_FAILURES:
                note_start_failure(conn, oid, d.reason, d.detail, now)
            if d.action not in ("keep", "none", "wait"):
                out[sid] = {"action": d.action, "reason": d.reason, "copies": d.copies}
        with db.write(conn):
            qs.put(conn, "as_of", now)
        return out

    def _env_failure(self, conn: sqlite3.Connection, oid: str, exc: sessions.SessionError,
                     now: float) -> bool:
        return note_start_failure(conn, oid, exc.code, exc.detail, now) is not None

    # -- lost sessions

    def stage_lost(self, conn: sqlite3.Connection, now: float) -> dict[str, Any]:
        def lost(o: sqlite3.Row) -> Any:
            if limited(conn, o["order_id"], now):
                return None
            r: dict[str, Any] = {}
            lead = self._lead(conn, o, now)
            if lead:
                r["lead"] = lead
            if order_row(conn, o["order_id"])["state"] == "running":
                workers = self._workers(conn, o, now)
                if workers:
                    r["workers"] = workers
            return r or None
        return self._per_order(_orders(conn, ACTIVE), lost)

    def _lead(self, conn: sqlite3.Connection, o: sqlite3.Row, now: float) -> Any:
        oid = o["order_id"]
        current = questions.current_lead(conn, oid)
        mark = qs.get(conn, _key(oid, "handover")) or {}
        if current is not None:
            if mark.get("old") and not mark.get("done") and current != mark["old"]:
                # a crash between the replacement's start and the transfer: finish it
                with db.write(conn):
                    moved = handover.transfer(conn, oid, mark["old"], current, now)
                    qs.put(conn, _key(oid, "handover"), {**mark, "done": True})
                return {"transferred": mark["old"], "to": current, **moved}
            return None
        last = conn.execute("SELECT * FROM sessions WHERE order_id = ? AND role = 'lead'"
                            " ORDER BY created_at DESC, rowid DESC LIMIT 1", (oid,)).fetchone()
        old = last["session_id"] if last else None
        reason = lost_reason(conn, old) if old else None
        counted = last is not None and last["state"] == "lost" and reason not in UNCOUNTED_LOSSES
        with db.write(conn):
            o = order_row(conn, oid)
            mark = qs.get(conn, _key(oid, "handover")) or {}
            if old and mark.get("old") != old:
                if counted and o["lead_respawns"] >= self.config.lead_replacements:
                    machines.move_order(conn, oid, o["state"], "failed", reason="lead_lost",
                                        now=now)
                    return {"failed": "lead_lost", "replacements": o["lead_respawns"]}
                if counted:
                    conn.execute("UPDATE orders SET lead_respawns = lead_respawns + 1 WHERE"
                                 " order_id = ? AND lead_respawns = ?",
                                 (oid, o["lead_respawns"]))
                qs.put(conn, _key(oid, "handover"), {"old": old, "at": now, "done": False})
                o = order_row(conn, oid)
        if last is not None and not self._gone(last):
            return {"waiting": "the lost lead is still running", "old": old}
        started = conn.execute("SELECT 1 FROM sessions WHERE order_id = ? AND role = 'lead'"
                               " AND claude_session_id IS NOT NULL LIMIT 1", (oid,)).fetchone()
        prompt = (handover.handover_prompt(conn, o, old, o["lead_respawns"]) if started
                  else handover.lead_prompt(o))
        _checkpoint("lost:lead")
        try:
            new = self.rt.spawn(conn, oid, "lead", prompt=prompt, now=now)
        except sessions.SessionError as exc:
            if refusals.permanent(exc.code):
                return self._refused(conn, oid, exc, now)  # no resume clears it: final
            if self._env_failure(conn, oid, exc, now):
                return {"limit": exc.code}
            return {"lead_start_failed": exc.code}
        moved: dict[str, Any] = {}
        _checkpoint("lost:transfer")
        if old:
            with db.write(conn):
                moved = handover.transfer(conn, oid, old, new["session_id"], now)
                mark = qs.get(conn, _key(oid, "handover")) or {}
                qs.put(conn, _key(oid, "handover"), {**mark, "old": old, "done": True})
        return {"replaced": old, "by": new["session_id"], "replacement": o["lead_respawns"],
                **moved}

    def _gone(self, row: sqlite3.Row) -> bool:
        """Stop and remove whatever the CLI still runs for a lost session row (its short id,
        its exact name, its Claude session id): a lead marked lost without a stop
        (`settings_not_carried`) may still run. True once the roster lists none of it alive; a
        vendor this install has no adapter for runs nothing here: True"""
        v = vendors.for_teardown(row)
        if v is None:
            return True
        env = os.environ if self.rt.env is None else self.rt.env

        def mine(entries: list[roster.Row]) -> list[roster.Row]:
            return [e for e in entries if e.short_id == row["short_id"] or e.name == row["name"]
                    or (row["claude_session_id"] and e.session_id == row["claude_session_id"])]

        for e in mine(v.roster(env)):
            if v.stop(e.short_id, env, sessions.STOP_WAIT_S):
                v.remove(e.short_id, env)
        return not any(e.alive for e in mine(v.roster(env)))

    def _respawns(self, conn: sqlite3.Connection, task_id: str) -> dict[str, Any]:
        return qs.get(conn, _key(task_id, "respawns")) or {"count": 0, "handled": []}

    def _workers(self, conn: sqlite3.Connection, o: sqlite3.Row, now: float) -> dict[str, Any]:
        """Running work tasks with no live worker: started (none ever), respawned with what
        was done (a lost one, up to `worker_respawns`), or failed (`worker_lost`)"""
        oid = o["order_id"]
        out: dict[str, Any] = {}
        for t in conn.execute("SELECT * FROM tasks WHERE order_id = ? AND kind = 'work' AND"
                              " state IN ('running', 'asking') ORDER BY created_at, rowid",
                              (oid,)).fetchall():
            tid = t["task_id"]
            if self._over(oid):
                break
            if qs.live_session(conn, tid, WORKER_ROLES + ("integrator",)) is not None:
                continue
            last = conn.execute("SELECT * FROM sessions WHERE task_id = ? AND role = 'worker'"
                                " ORDER BY created_at DESC, rowid DESC LIMIT 1",
                                (tid,)).fetchone()
            if last is None:
                out[tid] = self._spawn_worker(conn, o, t, now, fresh=True)
                continue
            if last["state"] == "ended":
                continue  # ended on purpose (the task is in someone else's hands)
            if reopen.before_delivery(conn, tid):
                # a reopen's worker lost before its new PR was delivered: never a fresh session
                # in its place (it would see only the first brief and redo merged work); the
                # task is `integrated` again and the lead told, with its request, to create a
                # new task
                out[tid] = reopen.fail(conn, tid, f"its worker session {last['session_id']} "
                                       f"was lost ({lost_reason(conn, last['session_id'])})",
                                       now, gone=True)
                continue
            reason = lost_reason(conn, last["session_id"])
            with db.write(conn):
                rec = self._respawns(conn, tid)
                if last["session_id"] not in rec["handled"]:
                    rec["handled"] = [*rec["handled"], last["session_id"]][-20:]
                    if reason not in UNCOUNTED_LOSSES:
                        rec["count"] = int(rec["count"]) + 1
                    qs.put(conn, _key(tid, "respawns"), rec)
                if rec["count"] > self.config.worker_respawns:
                    cur = conn.execute("SELECT state FROM tasks WHERE task_id = ?",
                                       (tid,)).fetchone()["state"]
                    if cur not in TERMINAL_TASK:
                        questions.withdraw_for_task(conn, tid, "task_ended", now)
                        machines.move_task(conn, tid, cur, "failed", reason="worker_lost",
                                           now=now)
                        qs.tell(conn, oid, f"Task {tid} failed: its worker was lost "
                                f"{rec['count']} times ({reason}). Decide what replaces it.",
                                now)
                    out[tid] = {"failed": "worker_lost", "losses": rec["count"]}
                    continue
                if t["state"] == "asking":
                    # the asker is gone: its question goes, the new worker gets the record
                    questions.withdraw_for_task(conn, tid, "asker_ended", now)
                    machines.move_task(conn, tid, "asking", t["asked_from"] or "running",
                                       reason="worker_lost", now=now)
            # an environment loss (usage limit, login) was recorded for the order when it
            # happened, and this stage waits out its `until`: now it is just started again
            t = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (tid,)).fetchone()
            if t["state"] != "running":
                continue  # back to `repair`: the queue's integrator takes it
            started = conn.execute(
                "SELECT 1 FROM sessions WHERE task_id = ? AND role = 'worker' AND"
                " claude_session_id IS NOT NULL LIMIT 1", (tid,)).fetchone() is not None
            out[tid] = self._spawn_worker(conn, o, t, now, fresh=not started, attempt=rec["count"])
        return out

    def _spawn_worker(self, conn: sqlite3.Connection, o: sqlite3.Row, t: sqlite3.Row,
                      now: float, *, fresh: bool, attempt: int = 0) -> dict[str, Any]:
        oid, tid = o["order_id"], t["task_id"]
        worktrees.add_task_worktree(conn, oid, tid, config=self.rt.claude_config,
                                    home=self.rt.home)
        prompt = (handover.worker_brief(o, t) if fresh else
                  handover.respawn_brief(conn, o, t, self.rt.home, attempt=attempt))
        _checkpoint("worker:spawn")
        try:
            row = self.rt.spawn(conn, oid, "worker", tid, prompt=prompt,
                                parent=questions.current_lead(conn, oid),
                                overrides=task_overrides(conn, tid), now=now)
        except sessions.SessionError as exc:
            if self._env_failure(conn, oid, exc, now):
                return {"limit": exc.code}
            return {"start_failed": exc.code}
        return {"spawned": row["session_id"], "respawn": None if fresh else attempt}

    # -- questions, answers, mail, unpause

    def stage_questions(self, conn: sqlite3.Connection, now: float) -> dict[str, Any]:
        return questions.tick(conn, now)

    def stage_answers(self, conn: sqlite3.Connection, now: float) -> dict[str, Any]:
        """Any idle or parked asker (lead included) gets its answer by resume, then the answer
        is marked delivered, unless a fresh `cluster wait` heartbeat is active (which delivers
        it via `waitverb.collect`)"""
        out: dict[str, Any] = {}
        for q in questions.undelivered_answers(conn):
            s = sessions.session_row(conn, q["asker_session_id"])
            o = order_row(conn, q["order_id"])
            waiting = (s["waiting_since"] is not None
                       and now - float(s["waiting_since"]) < waitverb.STALE_WAIT_S)
            if (waiting or s["state"] not in ("idle", "parked") or not s["claude_session_id"]
                    or o["state"] not in ACTIVE or self._over(o["order_id"])
                    or limited(conn, o["order_id"], now)):
                continue  # a working asker gets it once its turn ends; a live wait delivers it
            with self._timed(o["order_id"]):
                # who decided, named plainly: a client answer never reads as the lead's
                text = (f"Answer to your question {q['question_id']} from "
                        f"{questions.answered_by_phrase(conn, q)}:\n{q['answer']}")
                try:
                    sessions.resume(conn, s["session_id"], text, cluster_bin=self.rt.cluster_bin,
                                    env=self.rt.env,
                                    config=self.rt.claude_config, home=self.rt.home, now=now)
                except sessions.SessionError as exc:
                    self._env_failure(conn, o["order_id"], exc, now)
                    out[q["question_id"]] = {"error": exc.code}
                    continue
                _checkpoint("answers:resumed")
                with db.write(conn):
                    questions.deliver_answer(conn, q["question_id"], now, via="resume")
                out[q["question_id"]] = s["session_id"]
        return out

    def stage_reopen(self, conn: sqlite3.Connection, now: float) -> dict[str, Any]:
        """A lead's `task reopen`: the task's resting worker gets its branch refreshed onto
        the integration head, then the request with what moved, by resume of the same session
        (`reopen.deliver`); one that cannot be resumed gives the reopen up, the lead told"""
        out: dict[str, Any] = {}
        for tid in reopen.tasks_of_active(conn, ACTIVE):
            sid = reopen.stop_pending(conn, tid)
            if sid is not None:  # a reopen given up or cancelled with its worker mid-turn
                row = conn.execute("SELECT * FROM sessions WHERE session_id = ?",
                                   (sid,)).fetchone()
                if row is not None and row["state"] not in sessions.TERMINAL:
                    try:
                        self.rt.stop(conn, sid)
                    except VerbError as exc:
                        out[tid] = {"stop_error": exc.error}
                        continue
                reopen.stopped(conn, tid)
                out[tid] = {"stopped": sid}
                continue
            if reopen.drop_pending(conn, tid) is not None:  # its branch never carried forward
                try:
                    out[tid] = reopen.drop_branch(conn, tid, now=now, home=self.rt.home) or {
                        "waiting": "the merge queue holds the clone"}
                except (gitcmd.GitError, OSError) as exc:
                    out[tid] = {"drop_error": str(exc)[:200]}
                continue
            if not reopen.awaiting(conn, tid):
                # handed to its worker, which went idle with nothing committed: the lead is
                # told once (cancel it or send the change) and the client sees a `stalled`
                idle = reopen.idle_stall(conn, tid, now=now, after_s=self.config.reopen_idle_s,
                                         home=self.rt.home)
                if idle:
                    out[tid] = idle
                continue
            t = conn.execute("SELECT order_id FROM tasks WHERE task_id = ?", (tid,)).fetchone()
            if t is None:
                continue
            o = order_row(conn, t["order_id"])
            oid = o["order_id"]
            if o["state"] not in ACTIVE or limited(conn, oid, now) or self._over(oid):
                continue
            try:
                with self._timed(oid):
                    r = reopen.deliver(conn, tid, now=now, cluster_bin=self.rt.cluster_bin,
                                       env=self.rt.env, config=self.rt.claude_config,
                                       home=self.rt.home)
            except sessions.SessionError as exc:
                self._env_failure(conn, oid, exc, now)
                r = {"error": exc.code}
            if r:
                out[tid] = r
        for tid in reopen.running_tasks(conn, ACTIVE):
            # a running task's worker idle with nothing delivered, asked or mailed: the lead
            # is told once per idle turn, and the client sees a `stalled`
            idle = reopen.task_idle_stall(conn, tid, now=now, after_s=self.config.worker_idle_s)
            if idle:
                out[tid] = idle
        return out

    def stage_mail(self, conn: sqlite3.Connection, now: float) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for o in self._rotated(_orders(conn, ACTIVE)):
            oid = o["order_id"]
            if limited(conn, oid, now) or self._over(oid):
                continue
            for s in live_sessions(conn, order_id=oid):
                if s["state"] not in ("idle", "parked") or not s["claude_session_id"]:
                    continue
                if reopen.resting(conn, s):
                    continue  # its mail waits for a reopen, which refreshes it first
                try:
                    with self._timed(oid):
                        got = sessions.send(conn, s["session_id"], cluster_bin=self.rt.cluster_bin,
                                            env=self.rt.env,
                                            config=self.rt.claude_config, home=self.rt.home,
                                            now=now)
                        if (not got and s["role"] == "lead" and s["state"] == "idle"
                                and s["waiting_since"] is None
                                and now - float(s["events_after_at"] or s["last_turn_at"]
                                                or s["created_at"]) >= self._unread_s(conn, o, s)
                                and waitverb.has_items(conn, s["session_id"])):
                            sessions.resume(conn, s["session_id"], LEAD_ITEMS,
                                            cluster_bin=self.rt.cluster_bin, env=self.rt.env,
                                            config=self.rt.claude_config, home=self.rt.home,
                                            now=now)
                            self._woken(conn, o, s)
                            got = ["items"]
                except sessions.SessionError as exc:
                    self._env_failure(conn, oid, exc, now)
                    out[s["session_id"]] = {"error": exc.code}
                    continue
                if got:
                    out[s["session_id"]] = got
        return out

    def _unread_s(self, conn: sqlite3.Connection, order: sqlite3.Row,
                  s: sqlite3.Row) -> float:
        """How long an idle lead's waiting items wait before the supervisor wakes it. A vendor
        without a background `cluster wait` (agy) is woken after `lead_wake_floor_s`, doubled
        for each wake in a row that left the same items unread (its digest cursor did not
        move), up to `lead_unread_s` (docs/vendors.md)"""
        v = vendors.for_teardown(order)
        if v is None or v.background_wait:
            return self.config.lead_unread_s
        n = self._empty_wakes(conn, order, s)
        return min(self.config.lead_unread_s, self.config.lead_wake_floor_s * 2 ** min(n, 16))

    def _empty_wakes(self, conn: sqlite3.Connection, order: sqlite3.Row,
                     s: sqlite3.Row) -> int:
        """Wakes in a row of this lead at its current digest cursor"""
        m = qs.get(conn, _key(order["order_id"], "lead_wakes")) or {}
        same = m.get("session") == s["session_id"] and m.get("cursor") == \
            waitverb.floor_cursor(conn, s)
        return int(m.get("n") or 0) if same else 0

    def _woken(self, conn: sqlite3.Connection, order: sqlite3.Row, s: sqlite3.Row) -> None:
        v = vendors.for_teardown(order)
        if v is None or v.background_wait:
            return
        n = self._empty_wakes(conn, order, s) + 1
        with db.write(conn):
            qs.put(conn, _key(order["order_id"], "lead_wakes"),
                   {"session": s["session_id"], "cursor": waitverb.floor_cursor(conn, s),
                    "n": n})

    def stage_unpause(self, conn: sqlite3.Connection, now: float) -> dict[str, Any]:
        """Sessions a pause stopped mid-turn continue once their order runs again"""
        out: dict[str, Any] = {}
        for o in _orders(conn, ACTIVE):
            oid = o["order_id"]
            if limited(conn, oid, now) or self._over(oid):
                continue
            for s in live_sessions(conn, order_id=oid):
                if s["state"] not in ("spawning", "working") or s["stopped_at"] is None or not s[
                        "claude_session_id"] or reopen.resting(conn, s):
                    continue
                try:
                    with self._timed(oid):
                        sessions.resume(conn, s["session_id"], UNPAUSED,
                                        cluster_bin=self.rt.cluster_bin, env=self.rt.env,
                                        config=self.rt.claude_config, home=self.rt.home, now=now)
                except sessions.SessionError as exc:
                    self._env_failure(conn, oid, exc, now)
                    out[s["session_id"]] = {"error": exc.code}
                    continue
                out[s["session_id"]] = "resumed"
        return out

    # -- turns, stalls

    def stage_turns(self, conn: sqlite3.Connection, now: float) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for s in conn.execute("SELECT s.*, o.cluster_id, o.default_branch FROM sessions s JOIN"
                              " orders o ON o.order_id = s.order_id WHERE (s.last_turn_at IS NOT"
                              " NULL OR s.state IN ('ended', 'lost')) AND o.state NOT IN"
                              " ('merged', 'cancelled')").fetchall():
            sid = s["session_id"]
            mark = (s["last_turn_at"], s["state"] in ("ended", "lost"))
            seen = self.turns.get(sid)
            if seen == mark:
                continue
            turn_ended = s["last_turn_at"] is not None and (seen is None
                                                            or seen[0] != s["last_turn_at"])
            done: dict[str, Any] = {}
            try:
                u = sessions.record_usage(conn, sid, home=self.rt.home)
                done["usage"] = u is not None
                # the Stop hook's check again: the transcript may have lagged behind it, and a
                # session that ended mid-turn had no Stop
                denied = denials.check(conn, sid, tail_bytes=denials.SUPERVISOR_TAIL_BYTES,
                                       now=now)
                if denied:
                    done["denied"] = denied
            except Busy:  # the mark stays unset: the next tick counts it again
                out[sid] = {"usage_busy": True}
                continue
            except (OSError, ValueError) as exc:
                done["usage_error"] = str(exc)[:200]
            self.turns[sid] = mark  # set only once the count ran
            if turn_ended and s["task_id"] and s["role"] in ("worker", "integrator"):
                wt = layout.task_worktree(s["cluster_id"], s["task_id"], self.rt.home)
                if wt.is_dir():
                    base = f"origin/{layout.cluster_branch(s['cluster_id'], s['default_branch'])}"
                    try:
                        done["paths"] = overlap.refresh_from_worktree(conn, s["task_id"], wt,
                                                                      base, sid)
                    except (gitcmd.GitError, overlap.BaseMissing) as exc:
                        done["paths_error"] = str(exc)[:200]
            out[sid] = done
        return out

    def stage_subagents(self, conn: sqlite3.Connection, now: float) -> dict[str, Any]:
        """Count the subagent transcripts of the orders' cluster sessions within one budget
        per tick (`subagents.Counter`): a session is read again after each count of it, and
        for as long as bytes are left in its files, whatever its turns do"""
        return self.subagents.tick(conn, now, tick_bytes=self.config.subagent_tick_bytes,
                                   tick_s=self.config.subagent_tick_s,
                                   file_cap=self.config.subagent_file_cap)

    def stage_redrive(self, conn: sqlite3.Connection, now: float) -> dict[str, Any]:
        """A session whose turn ended on the usage limit pauses its order until the reset; a
        lead, worker or integrator whose turn ended on another API error is mailed to continue,
        bounded (`redrive.session_errors`). A reviewer's other errors: the queue's review step"""
        return redrive.session_errors(conn, now, bound=self.config.review_redrives,
                                      checked=self.error_turns)

    def stage_stalled(self, conn: sqlite3.Connection, now: float) -> dict[str, Any]:
        """Reconcile flags a stalled or blocked session (`stalled_at`, one `stalled` event);
        the supervisor sends it one nudge, and `stall_surface_s` later, still flagged, a
        second `stalled` event (`surfaced: true`) for the client"""
        out: dict[str, Any] = {}
        for s in live_sessions(conn):
            sid = s["session_id"]
            if s["stalled_at"] is None or not s["claude_session_id"]:
                continue  # (on a row with no Claude id `stalled_at` is a start claim)
            o = conn.execute("SELECT state FROM orders WHERE order_id = ?",
                             (s["order_id"],)).fetchone()
            if o["state"] not in ACTIVE or reopen.resting(conn, s):
                continue  # a resting worker (its PR merged) is not live work: never nudged
            with db.write(conn):
                mark = qs.get(conn, _key(sid, "stall")) or {}
                if mark.get("at") != s["stalled_at"]:
                    mark = {"at": s["stalled_at"]}
                if not mark.get("nudged"):
                    minutes = max(1, int(orderwait.unpaused(
                        conn, s["order_id"], sessions.last_activity(conn, s), now)
                                         // 60))
                    qs.tell(conn, s["order_id"], NUDGE.format(minutes=minutes), now, to=sid)
                    mark["nudged"] = now
                    out[sid] = "nudged"
                elif (not mark.get("surfaced") and orderwait.unpaused(
                        conn, s["order_id"], float(s["stalled_at"]), now)
                      >= self.config.stall_surface_s):
                    first = next((json.loads(r["payload"]) for r in conn.execute(
                        "SELECT payload FROM events WHERE type = 'stalled' AND order_id = ?"
                        " ORDER BY id DESC", (s["order_id"],))
                        if json.loads(r["payload"]).get("session_id") == sid), {})
                    quiet = orderwait.unpaused(conn, s["order_id"], float(s["stalled_at"]), now)
                    events.append_for_order(
                        conn, "stalled", s["order_id"], ts=now, session_id=sid,
                        minutes=int(quiet // 60) + int(first.get("minutes") or 0),
                        reason=first.get("reason") or "stalled", role=s["role"],
                        task_id=s["task_id"], surfaced=True)
                    mark["surfaced"] = now
                    out[sid] = "surfaced"
                qs.put(conn, _key(sid, "stall"), mark)
        return out

    # -- graph, tasks

    def stage_graph(self, conn: sqlite3.Connection, now: float) -> dict[str, Any]:
        return graph.tick(conn, now=now).as_dict()

    def stage_tasks(self, conn: sqlite3.Connection, now: float) -> dict[str, Any]:
        def tasks(o: sqlite3.Row) -> Any:
            oid = o["order_id"]
            r: dict[str, Any] = {}
            ended = self._end_finished(conn, oid)
            if ended:
                r["ended"] = ended
            if o["state"] != "running" or limited(conn, oid, now):
                return r or None
            for t in conn.execute("SELECT * FROM tasks WHERE order_id = ? AND kind = 'work' AND"
                                  " state = 'pending' ORDER BY created_at, rowid",
                                  (oid,)).fetchall():
                if self._over(oid) or not graph.task_spawnable(conn, t["task_id"]):
                    continue
                with db.write(conn):
                    machines.move_task(conn, t["task_id"], "pending", "running",
                                       reason="spawned", now=now)
                _checkpoint("tasks:moved")
                t = conn.execute("SELECT * FROM tasks WHERE task_id = ?",
                                 (t["task_id"],)).fetchone()
                r[t["task_id"]] = self._spawn_worker(conn, o, t, now, fresh=True)
            return r or None
        return self._per_order(_orders(conn, ("running", "finishing", "paused",
                                              "ready_for_main")), tasks)

    def _end_finished(self, conn: sqlite3.Connection, oid: str) -> list[str]:
        """Sessions with nothing left to do: those of failed or cancelled tasks, and
        reviewers whose verdict is in"""
        ended = []
        for s in live_sessions(conn, order_id=oid):
            if s["task_id"] is None:
                continue
            t = conn.execute("SELECT state FROM tasks WHERE task_id = ?",
                             (s["task_id"],)).fetchone()
            done = t is not None and t["state"] in ("failed", "cancelled")
            if s["role"] == "reviewer" and not done:
                pr = conn.execute("SELECT state, review_state FROM prs WHERE order_id = ? AND"
                                  " reviewer_session_id = ?", (oid, s["session_id"])).fetchone()
                done = pr is not None and (pr["state"] != "open"
                                           or pr["review_state"] in ("pass", "fail"))
            if done:
                self.rt.stop(conn, s["session_id"], end=True, remove=True)
                ended.append(s["session_id"])
        return ended

    # -- the merge queue

    def stage_queue(self, conn: sqlite3.Connection, now: float) -> dict[str, Any]:
        out: dict[str, Any] = {}
        failed: Exception | None = None
        for o in self._rotated(_orders(conn, QUEUED)):
            oid = o["order_id"]
            if capply.hold(conn, oid) is not None:
                continue  # paused in place: the queue waits for `resume`
            if interrupt.stopping():
                out[oid] = "deferred"
                continue
            if self.config.threaded_queue:
                t = self.threads.get(oid)
                if t is not None and t.is_alive():
                    out[oid] = "running"
                    continue
                if oid in self.queue_results:
                    out[oid] = self.queue_results.pop(oid)
                t = threading.Thread(target=self._queue_thread, args=(oid, self._busy()),
                                     name=f"queue-{oid}", daemon=True)
                self.threads[oid] = t
                t.start()
                out.setdefault(oid, "started")
            else:
                if self._over(oid):
                    out[oid] = "deferred"
                    continue
                try:
                    with self._timed(oid):
                        r = queue.tick(conn, oid, sessions=SessionsAdapter(self.rt, now),
                                       home=self.rt.home, now=now, owner="supervisor",
                                       live_clock=getattr(self, "_live_clock", False),
                                       red_watch_s=self.config.red_watch_s,
                                       reviewer_idle_s=self.config.reviewer_idle_s,
                                       review_redrives=self.config.review_redrives,
                                       ready_poll_s=self.config.ready_poll_s,
                                       ready_poll_slow_s=self.config.ready_poll_slow_s,
                                       ready_slow_after_s=self.config.ready_slow_after_s,
                                       finish_poll_s=self.config.finish_poll_s,
                                       busy_sessions=self._busy())
                except Exception as exc:  # this order's: the others still tick
                    if conn.in_transaction:
                        conn.rollback()
                    out[oid] = {"error": f"{type(exc).__name__}: {str(exc)[:300]}"}
                    failed = failed or exc
                    continue
                out[oid] = {"state": r.state, "busy": r.busy, "actions": r.actions,
                            "waiting": r.waiting}
        if failed is not None:
            raise failed  # every order ticked; the stage still reports the failure
        return out

    def _busy(self) -> frozenset[str]:
        """The Claude session ids this tick's roster read (if any) reports `busy` with a live
        process: an idle reviewer among them is not re-driven (`redrive.check`)"""
        return frozenset(r.session_id for r in self._roster or ()
                         if r.alive and r.status == "busy")

    def _queue_thread(self, oid: str, busy: frozenset[str] = frozenset()) -> None:
        conn = db.connect()
        try:
            r = queue.tick(conn, oid, sessions=SessionsAdapter(self.rt), home=self.rt.home,
                           owner="supervisor", busy_sessions=busy,
                           red_watch_s=self.config.red_watch_s,
                           reviewer_idle_s=self.config.reviewer_idle_s,
                           review_redrives=self.config.review_redrives,
                           ready_poll_s=self.config.ready_poll_s,
                           ready_poll_slow_s=self.config.ready_poll_slow_s,
                           ready_slow_after_s=self.config.ready_slow_after_s,
                           finish_poll_s=self.config.finish_poll_s)
            self.queue_results[oid] = {"state": r.state, "busy": r.busy, "actions": r.actions,
                                       "waiting": r.waiting}
        except Exception as exc:
            self.queue_results[oid] = {"error": f"{type(exc).__name__}: {str(exc)[:300]}"}
            print(f"cluster supervisor: queue {oid}: {exc}", file=sys.stderr)
        finally:
            conn.close()

    def join(self, timeout: float) -> None:
        deadline = time.monotonic() + timeout
        for t in list(self.threads.values()):
            t.join(max(0.0, deadline - time.monotonic()))

    # -- cleanup

    def stage_cleanup(self, conn: sqlite3.Connection, now: float) -> dict[str, Any]:
        out: dict[str, Any] = {}
        rows = conn.execute("SELECT * FROM orders WHERE (state IN ('merged', 'cancelled') AND"
                            " cleaned_at IS NULL) OR state = 'failed' ORDER BY updated_at"
                            ).fetchall()
        for o in rows:
            oid = o["order_id"]
            t = self.threads.get(oid)
            if t is not None and t.is_alive():
                continue  # its queue tick is still running: next tick
            try:
                if o["state"] == "failed":
                    purge = qs.get(conn, capply.purge_key(oid))
                    if purge is None:
                        if live_sessions(conn, order_id=oid):
                            out[oid] = {"stopped": sessions.stop_sessions(
                                conn, oid, env=self.rt.env, home=self.rt.home)}
                        continue
                r = cleanup.cleanup(conn, oid, purge=o["state"] == "failed",
                                    stop_sessions=sessions.stop_sessions_for(
                                        conn, env=self.rt.env, home=self.rt.home),
                                    config=self.rt.claude_config, home=self.rt.home)
                for k in ("purge", "limit", "handover", "setup", "lead_start",
                          "guard_unknown", "verification"):
                    if k == "purge" or qs.get(conn, _key(oid, k)) is not None:
                        qs.store(conn, _key(oid, k), None)
                out[oid] = r.get("removed")
            except Exception as exc:
                out[oid] = {"error": f"{type(exc).__name__}: {str(exc)[:300]}"}
        return out


# -- the loop


class LockHeld(VerbError):
    def __init__(self, path: Path) -> None:
        super().__init__("supervisor_running", lock=str(path))


def lock_path(home: Path | None = None) -> Path:
    return layout.home_dir(home) / LOCK_NAME


def acquire_lock(home: Path | None = None) -> IO[str]:
    """The one-supervisor-per-home lock, held while the returned file stays open"""
    path = lock_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    f = open(path, "a+")  # noqa: SIM115 - held for the process's life
    try:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        f.close()
        raise LockHeld(path) from exc
    f.seek(0)
    f.truncate()
    f.write(f"{os.getpid()}\n")
    f.flush()
    return f


class Loop:
    """`cluster supervisor run`: tick every `interval` until SIGTERM/SIGINT or `max_ticks`.

    A stop (SIGTERM, SIGINT) is graceful: the stage in flight finishes its step in flight
    (its `git`, `gh` and `claude` children run to their end), the rest of the tick and every
    later order are skipped (`interrupt.stopping`), the queue threads in flight get
    `stop_grace_s` to finish their step and the process exits 0. A child that was killed
    anyway (a stop under the default `KillMode=control-group`) is not reported as a failure
    (`queue_error`) while stopping. The unit `cluster supervisor unit` prints sets
    `KillMode=mixed`, so systemd signals this process only"""

    def __init__(self, config: Config | None = None) -> None:
        self.sup = Supervisor(config)
        self.stop = threading.Event()
        self.ticks = 0

    def request_stop(self, *_args: Any) -> None:
        self.stop.set()
        interrupt.request_stop()

    def run(self, *, once: bool = False, max_ticks: int | None = None) -> TickResult | None:
        """Hold the lock, tick until stopped; the last tick's result. A stop request ends the
        tick in flight after its stage in flight, then the queue threads get `queue_join_s`
        (`stop_grace_s` on a stop) to finish"""
        interrupt.reset()
        lock = acquire_lock(self.sup.rt.home)
        installed: list[tuple[int, Any]] = []
        if threading.current_thread() is threading.main_thread():
            for sig in (signal.SIGTERM, signal.SIGINT):
                installed.append((sig, signal.signal(sig, self.request_stop)))
        conn = None
        last = None
        try:
            if not once:
                given_bin = (self.sup.rt.cluster_bin
                             if os.path.isabs(self.sup.rt.cluster_bin) else None)
                registry.register_service("supervisor", self.sup.rt.home, binary=given_bin)
            self.sup.ensure_selftest()
            self.sup._apply_resources()
            conn = db.connect()
            with procs.running("supervisor", self.sup.rt.home):
                while not self.stop.is_set():
                    t0 = time.monotonic()
                    last = self.sup.tick(conn)
                    self.ticks += 1
                    if once or (max_ticks is not None and self.ticks >= max_ticks):
                        break
                    self.stop.wait(max(0.0,
                                       self.sup.config.interval - (time.monotonic() - t0)))
                self.sup.join(self.sup.config.stop_grace_s if self.stop.is_set()
                              else self.sup.config.queue_join_s)
            return last
        finally:
            if conn is not None:
                conn.close()
            for sig, prev in installed:
                signal.signal(sig, prev)
            lock.close()


def tick(conn: sqlite3.Connection, now: float | None = None, *,
         config: Config | None = None) -> TickResult:
    """One tick with a fresh supervisor (inline queue): what `supervisor tick` runs"""
    cfg = config or Config(threaded_queue=False)
    return Supervisor(cfg).tick(conn, now)


def unit_text(home: Path | None = None, exe: str | None = None,
              path: str | None = None, env: Mapping[str, str] | None = None,
              *, launchd: bool = False) -> str:
    """The systemd user unit (`units.unit_text`) or macOS LaunchAgent plist
    (`units.launchd_plist`): the absolute `cluster` (as the supervisor resolves it),
    `CLUSTER_HOME`, the `PATH` captured now (where `claude`, `git` and `gh` are found), and
    any non-empty variable on `units.IDENTITY_ENV` (`GH_CONFIG_DIR`, `CLAUDE_CONFIG_DIR`,
    `GH_HOST`); nothing secret. `KillMode=mixed` (systemd) / `ExitTimeOut` (launchd): a stop
    signals this process only, which finishes its step in flight and exits 0"""
    if launchd:
        return units.launchd_plist(units.SUPERVISOR, home, exe, path, env=env)
    return units.unit_text(units.SUPERVISOR, home, exe, path, env=env)


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise VerbError("bad_args", detail=message)


def _config_from(interval: float, env: Mapping[str, str]) -> Config:
    rt = Runtime(cluster_bin=resolve_cluster_bin(None, path=env.get("PATH")))
    return Config(interval=interval, rt=rt)


def stop_all(conn: sqlite3.Connection, order_id: str | None = None,
             env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Stop every live session (of one order, or all), with or without the loop. First each
    affected order (that one, or every live order) is paused with reason `client_stop`, in
    one write: the loop then resumes and starts nothing of it, and only the client's `resume`
    lifts it (an order paused for a reason the supervisor lifts by itself takes `client_stop`
    instead). Then each row's recorded process is stopped, or for a row with none yet,
    whatever the CLI runs under its name, and the row is marked stopped (`stopped_at`).
    Returns `paused`, `stopped` and `remaining` (with why)"""
    now = db.now()
    paused: list[str] = []
    targets = ([order_row(conn, order_id)] if order_id is not None  # unknown_order
               else _orders(conn, NON_TERMINAL_ORDER))
    for o in targets:
        with db.write(conn):
            row = order_row(conn, o["order_id"])
            if row["state"] in NON_TERMINAL_ORDER and capply.pause_for_good(
                    conn, row, CLIENT_STOP, now):
                paused.append(row["order_id"])
    rows = live_sessions(conn, order_id=order_id)
    stopped: list[str] = []
    remaining: list[dict[str, Any]] = []
    base = os.environ if env is None else env
    listed: dict[str, list[roster.Row]] = {}  # per vendor, read once

    def listing(v: vendors.Vendor) -> list[roster.Row]:
        if v.name not in listed:
            listed[v.name] = v.roster(base)
        return listed[v.name]

    for row in rows:
        sid = row["session_id"]
        v = vendors.for_teardown(row)  # none: nothing of that vendor runs here
        try:
            if row["short_id"]:
                sessions.stop(conn, sid, env=env)
            else:
                for entry in roster.by_name(listing(v) if v else [], row["name"]):
                    assert v is not None
                    if not v.stop(entry.short_id, base, sessions.STOP_WAIT_S):
                        raise sessions.StopFailed(f"session {entry.short_id} would not stop",
                                                  session_id=sid)
                with db.write(conn):
                    conn.execute("UPDATE sessions SET stopped_at = ? WHERE session_id = ? AND"
                                 " stopped_at IS NULL", (db.now(), sid))
            stopped.append(sid)
        except Exception as exc:  # noqa: BLE001 - reported per session, the rest still stop
            remaining.append({"session_id": sid, "order_id": row["order_id"],
                              "error": f"{type(exc).__name__}: {str(exc)[:200]}"})
    listed.clear()  # read again, after the stops
    for row in rows:
        v = vendors.for_teardown(row)
        if v is not None and row["session_id"] in stopped and any(
                e.alive for e in roster.by_name(listing(v), row["name"])):
            stopped.remove(row["session_id"])
            remaining.append({"session_id": row["session_id"], "order_id": row["order_id"],
                              "error": "still running"})
    return {"paused": paused, "stopped": stopped, "remaining": remaining}


def main(verb: str, argv: list[str]) -> int:
    """`cluster supervisor run [--once] [--interval S]`, `supervisor tick`,
    `supervisor unit [--format {systemd,launchd}] [--launchd] [--json]`,
    `supervisor stop-all [--order <id>]`"""
    as_json = "--json" in argv
    rest = [a for a in argv if a != "--json"]
    p = _Parser(prog="cluster supervisor", description="the cluster's loop")
    sub = p.add_subparsers(dest="action", required=True)
    run = sub.add_parser("run", help="run the loop in the foreground")
    run.add_argument("--once", action="store_true", help="one tick, then exit")
    run.add_argument("--interval", type=float, default=Config.interval)
    sub.add_parser("tick", help="one tick, its result printed")
    u = sub.add_parser("unit", help="print a service unit (systemd or macOS LaunchAgent plist)"
                       " for this cluster home")
    u.add_argument("--format", choices=units.UNIT_FORMATS, default=None,
                   help="unit format: systemd or launchd (default: launchd on macOS, systemd"
                        " otherwise)")
    u.add_argument("--launchd", action="store_true",
                   help="alias for --format launchd")
    sa = sub.add_parser("stop-all", help="stop every live session now, without the loop")
    sa.add_argument("--order", default=None, help="only this order's sessions")

    if rest[:1] == ["unit"] and not as_json:
        try:
            ns = p.parse_args(rest)
            fmt = units.resolve_unit_format(ns.format, launchd=ns.launchd)
        except VerbError as exc:
            boundary.emit(exc.payload(), as_json)
            return boundary.BAD_ARGS
        except ValueError as exc:
            boundary.emit(VerbError("bad_args", detail=str(exc)).payload(), as_json)
            return boundary.BAD_ARGS
        except SystemExit as exc:  # --help
            return int(exc.code or 0)
        print(unit_text(launchd=(fmt == "launchd")), end="")
        return 0

    def body() -> dict[str, Any]:
        ns = p.parse_args(rest)
        if ns.action == "unit":
            try:
                fmt = units.resolve_unit_format(ns.format, launchd=ns.launchd)
            except ValueError as exc:
                raise VerbError("bad_args", detail=str(exc)) from exc
            return {"ok": True, "contract": CONTRACT,
                    "unit": unit_text(launchd=(fmt == "launchd"))}
        if ns.action == "stop-all":
            conn = db.connect()
            try:
                done = stop_all(conn, ns.order)
            finally:
                conn.close()
            if done["remaining"]:
                raise VerbError("sessions_remain", **done)
            return {"ok": True, "contract": CONTRACT, **done}
        loop = Loop(_config_from(getattr(ns, "interval", Config.interval), os.environ))
        once = ns.action == "tick" or ns.once
        last = loop.run(once=once)
        out: dict[str, Any] = {"ok": True, "contract": CONTRACT, "ticks": loop.ticks}
        if once and last is not None:
            out.update(last.as_dict())
        return out

    return boundary.guarded(body, as_json)

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
