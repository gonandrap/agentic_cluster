# cluster hook protocol 1
"""`cluster upgrade [--to <sha|branch>] [--wait-quiet MIN] [--allow-kill-sessions]
[--allow-schema-change] [--dry-run] [--json]`

Installs another commit of the cluster over a running one, the hand procedure of the README
made one verb. Run it from a shell (never from a session: it stops the supervisor). One at a
time per cluster home (`flock` on `$CLUSTER_HOME/upgrade.lock`: a second one is refused with
`upgrade_running` and the holder's pid; a lock left by a dead upgrade is free, as the kernel
drops a dead process's `flock`). It does not wait for a quiet moment: sessions are `claude`
processes of the Claude Code daemon, not of the supervisor's or client's unit, and work on
through the outage (design 3.2 "Upgrading while sessions work"). Steps:

1. Record `cluster doctor --json` and every order's state (and pause reason).
2. Resolve `--to` (default `main`) to a commit (`git ls-remote`, unless it is a SHA); the
   repository is the one the installed package came from (`direct_url.json`), or `--repo`.
   A package with no recorded commit (not a `uv tool install git+...`) is refused: there
   would be nothing to roll back to. When that commit is installed already, the services
   whose process doctor reports on an older commit are restarted (steps 4, 6, 7 without
   the stage and the install); none: nothing to do.
   A `claude` process (the Claude Code daemon, a session) inside a unit about to stop
   (`units.claude_in_units`: its `/proc/<pid>/cgroup`) refuses the upgrade
   (`sessions_in_unit`, each named), `--dry-run` included, unless `--allow-kill-sessions`.
3. Stage: `uv tool install --force git+<repo>@<commit>` into a tool directory of its own,
   `$CLUSTER_HOME/versions/<commit>`, with everything still running; a short commit is
   resolved to the full one its `direct_url.json` records. A failed stage stops nothing.
   A commit whose schema version (asked of the staged interpreter) is above the store's is
   refused (`schema`) unless `--wait-quiet` or `--allow-schema-change`.
   Only with `--wait-quiet MIN`: wait at most that long for no session `spawning` or
   `working` (a lead inside a fresh `cluster wait` excepted), and after the stop re-check
   (busy again: start both again and keep waiting). Without it there is no wait.
4. Record the sessions `working` or `spawning` at that moment (`working_at_stop`, also on its
   step), then stop the client loop, then the supervisor, gracefully: SIGTERM to each unit's
   main process only (`systemctl --user kill --kill-whom=main`), whatever `KillMode` the
   installed unit has, then wait for it to exit (`Options.stop_timeout_s`): the supervisor
   finishes the step in flight (a spawn's `claude --bg` and its id record included) first.
   One still running then is stopped by `systemctl --user stop` (systemd's own
   `TimeoutStopSec`, then SIGKILL) and waited for again. **From the SIGTERM on, the upgrade
   owns that unit**: every way out of it (done, failed, interrupted) waits for the unit's
   exit and starts it again; one it cannot start is named in `down` with the exact command,
   and the verb fails.
5. Make the staged build live: when `cluster_bin` is a symlink (as `uv tool install` makes
   it), point it at the staged entry point with one rename (`point`): a process starting
   `cluster` runs the old tree or the new one, each complete. Otherwise, with
   `$CLUSTER_HOME/upgrade.swap` present (each session hook waits, bounded, while it is:
   `harness.swap_wait`), `uv tool install --force git+<repo>@<full commit>` in place (not
   atomic; noted). Then `cluster doctor --json` must report that commit.
6. Start the supervisor, then the client loop; restart `cluster-ui` when it ran as a unit.
   `outage_s`: seconds from the first unit's SIGTERM to the supervisor's first verified tick
   (`outage`: each unit's SIGTERM to its start).
7. Verify: doctor's schema and indexes as this code expects them, the supervisor ticked after
   its start (within `SETTLE_S`), the started units active, none of the processes this
   upgrade started (each unit's `MainPID`) on an old commit (any other process doctor flags,
   such as a `cluster ui` run by hand, is reported, never a failure), and no order newly
   `failed`, paused or held (other state changes, such as a merge landing, are reported).
   Verified: every staged version but the live one and the previous one is removed.
8. On a failure from step 5 on, or an install interrupted or unverified: stop what this
   upgrade started, go back to the previous commit (one rename back to the previous tree
   after a switch: no network; else a reinstall), check it, start the units. A rollback
   install that fails leaves the units stopped (never started on a broken install) and says
   so with the commands to run.

Before step 6 (the install) the store is copied with SQLite's backup API to
`$CLUSTER_HOME/store-before-upgrade-<from commit>.db` (`backup` in the report). The new code
migrates the store on its first open; the previous code refuses a store newer than it
(`schema_too_new`). A commit that raises the schema, or one whose schema (or the store's)
cannot be read, runs only with `--wait-quiet` or `--allow-schema-change`; then, when the
store's schema version (read before the install: from then on any `cluster` verb runs the new
code) went up and the verify fails, the rollback switches back to the previous code and then
restores the copy (`restored` step, `rollback.restored`; what the new code wrote since its
start is lost, and the report says so). Without a copy or without either flag, a rollback is
refused (`rollback.refused = "schema_moved"`, `rolled_back` false): the new code stays
installed and its units running, and the report says so with the commands that go back by
hand (stop the units, restore the copy, reinstall, start).

A failed upgrade removes its staged build (unless it is live, or a process runs from it);
a verified one removes every version but the live and the previous one, keeping (and
naming) any a process still runs from. `hook_protocol` says whether the install left live
speaks the explicit-allow hook protocol; a note says what it means when it does not.
Unreadable processes of this user count as possible `claude` processes in a unit.

SIGINT, SIGTERM and SIGHUP (Ctrl-C, `kill`, a dropped terminal) and any unexpected error
inside the stopped window end the same way: the recovery above runs, with those signals
ignored until it is done, and the report names the signal (`interrupted`).

`--dry-run` runs only the read-only steps (doctor, states, the commit, which units are active,
the sessions working now, as information) and lists the commands it would run. It builds
nothing, so it does not check the target's schema (it says so: `schema_checked` false).

Every command runs through a `Runner` (`SystemRunner` here; tests pass a fake), so nothing in
the suite ever runs `systemctl`, `uv` or `git ls-remote` for real. Everything this module needs
is imported before the install replaces the package's files under the running process.
"""

import argparse
import fcntl
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import threading
import time
import traceback
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any, NoReturn, Protocol

from . import CONTRACT, boundary, harness, home, schema, units
from . import commands_apply as capply
from .build import installed, source_url
from .errors import VerbError
from .exe import resolve_cluster_bin
from .waitverb import STALE_WAIT_S

#: `--wait-quiet` with no minutes given is not a thing: without the flag there is no wait
DEFAULT_WAIT_QUIET_MIN: float | None = None
#: `$CLUSTER_HOME/versions/<commit>`: each commit is built into a uv tool directory of its
#: own before anything stops; the live one and the one before it are kept
VERSIONS_NAME = "versions"
#: The package's name as a uv tool (its directory under a tool directory)
TOOL_NAME = "agentic-cluster"
#: Seconds between two quiet checks, and two looks at a unit while it stops
POLL_S = 15.0
UNIT_POLL_S = 1.0
#: Seconds a unit's main process gets to exit after SIGTERM before `systemctl stop`
STOP_TIMEOUT_S = 240.0
#: The bound on `systemctl --user stop` (above every unit's own `TimeoutStopSec`), and the
#: wait for the exit after it
ESCALATE_TIMEOUT_S = max(units.TIMEOUT_STOP_S.values()) + 120.0
AFTER_ESCALATE_S = 30.0
#: Seconds the supervisor gets to tick after it starts
SETTLE_S = 90.0
INSTALL_TIMEOUT_S = 900.0
CALL_TIMEOUT_S = 120.0
LOCK_NAME = "upgrade.lock"
#: Present while `uv tool install` replaces the package: the session hooks wait (bounded)
SWAP_NAME = harness.SWAP_MARKER
SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
_SHA = re.compile(r"^[0-9a-f]{7,40}$")
_FULL_SHA = re.compile(r"^[0-9a-f]{40}$")
_RUNNING = ("active", "activating", "deactivating", "reloading")
_KIND_UNIT = {"supervisor": "supervisor_unit", "client": "client_unit", "ui": "ui_unit"}


class Runner(Protocol):
    def run(self, argv: Sequence[str], timeout: float | None = None) -> tuple[int, str, str]:
        """Run `argv`; (exit code, stdout, stderr). Never raises for a non-zero exit"""
        ...

    def sleep(self, seconds: float) -> None:
        ...

    def now(self) -> float:
        ...


class SystemRunner:
    """The real commands (`cluster upgrade` from a shell)"""

    def run(self, argv: Sequence[str], timeout: float | None = None) -> tuple[int, str, str]:
        try:
            p = subprocess.run(list(argv), capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            return 124, "", f"timed out after {int(timeout or 0)} s"
        except OSError as exc:
            return 127, "", str(exc)
        return p.returncode, p.stdout, p.stderr

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)

    def now(self) -> float:
        return time.time()


@dataclass
class Options:
    to: str = "main"
    #: None: no wait for a quiet moment (the default); minutes: wait at most that long
    wait_quiet_min: float | None = DEFAULT_WAIT_QUIET_MIN
    dry_run: bool = False
    repo: str | None = None
    supervisor_unit: str = units.SUPERVISOR
    client_unit: str = units.CLIENT
    ui_unit: str = units.UI
    poll_s: float = POLL_S
    stop_timeout_s: float = STOP_TIMEOUT_S
    settle_s: float = SETTLE_S
    #: Stop the units even with `claude` processes inside them (they die with the stop)
    allow_kill_sessions: bool = False
    #: Install a commit that raises the store's schema version without `--wait-quiet`
    allow_schema_change: bool = False


class Failed(Exception):
    def __init__(self, step: str, detail: str) -> None:
        super().__init__(f"{step}: {detail}")
        self.step, self.detail = step, detail


class Interrupted(BaseException):
    """A signal arrived (SIGINT, SIGTERM, SIGHUP): the upgrade stops and recovers"""

    def __init__(self, signum: int) -> None:
        super().__init__(signal.Signals(signum).name)
        self.signum = signum


# -- one upgrade at a time


class Locked(VerbError):
    def __init__(self, path: Path, holder: str) -> None:
        super().__init__("upgrade_running", lock=str(path), pid=holder,
                         detail=f"another `cluster upgrade` (pid {holder or '?'}) holds {path}")


def acquire_lock(root: Path) -> IO[str]:
    """The one-upgrade-per-home lock, held while the returned file stays open. A dead
    holder's `flock` is gone with it, so its leftover file is simply taken over"""
    root.mkdir(parents=True, exist_ok=True)
    path = root / LOCK_NAME
    f = open(path, "a+")  # noqa: SIM115 - held for the upgrade's life
    try:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        f.seek(0)
        holder = f.read().strip()
        f.close()
        raise Locked(path, holder) from exc
    f.seek(0)
    f.truncate()
    f.write(f"{os.getpid()}\n")
    f.flush()
    return f


# -- the store, read-only


def _ro(root: Path) -> sqlite3.Connection | None:
    path = home.db_path(root)
    if not path.is_file():
        return None
    conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    return conn


def busy_sessions(root: Path, now: float) -> list[dict[str, Any]]:
    """Sessions acting now: `spawning` or `working`, not stopped; a lead inside a `cluster
    wait` whose heartbeat is fresh is waiting, not acting (quiet)"""
    conn = _ro(root)
    if conn is None:
        return []
    try:
        rows = conn.execute("SELECT session_id, order_id, role, state, waiting_since FROM"
                            " sessions WHERE state IN ('spawning', 'working') AND stopped_at"
                            " IS NULL ORDER BY created_at").fetchall()
    finally:
        conn.close()
    return [{"session_id": r["session_id"], "order_id": r["order_id"], "role": r["role"],
             "state": r["state"]} for r in rows
            if not (r["role"] == "lead" and r["waiting_since"] is not None
                    and now - float(r["waiting_since"]) < STALE_WAIT_S)]


def store_version(root: Path) -> int | None:
    """The store's schema version (None without a store)"""
    conn = _ro(root)
    if conn is None:
        return None
    try:
        return schema.version(conn)
    finally:
        conn.close()


def backup_store(root: Path, name: str) -> Path | None:
    """A consistent copy of the store (SQLite's backup API) at `root/name`; None without one"""
    path = home.db_path(root)
    if not path.is_file():
        return None
    dest = root / name
    src = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=5.0)
    try:
        out = sqlite3.connect(dest)
        try:
            src.backup(out)
        finally:
            out.close()
    finally:
        src.close()
    return dest


def order_states(root: Path) -> dict[str, dict[str, Any]]:
    """Every order: `{state, paused}` (`paused`: the pause or hold reason, or None)"""
    conn = _ro(root)
    if conn is None:
        return {}
    try:
        return {o["order_id"]: {"state": o["state"],
                                "paused": capply.pause_reason(conn, o)}
                for o in conn.execute("SELECT * FROM orders ORDER BY created_at, rowid")}
    finally:
        conn.close()


def compare(before: dict[str, dict[str, Any]], after: dict[str, dict[str, Any]]
            ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(changed, worse): every order whose state or pause changed; of those, the ones newly
    `failed`, paused or held, which fail the upgrade"""
    changed, worse = [], []
    for oid, was in before.items():
        now = after.get(oid)
        if now is None or now == was:
            continue
        row = {"order_id": oid, "before": was, "after": now}
        changed.append(row)
        if (now["state"] == "failed" and was["state"] != "failed") or (
                now["paused"] and not was["paused"]):
            worse.append(row)
    return changed, worse


# -- the upgrade


@dataclass
class Upgrade:
    opts: Options
    runner: Runner
    cluster_bin: str
    root: Path
    version: str
    commit: str | None
    url: str | None
    steps: list[dict[str, Any]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    #: Units sent SIGTERM and not started again since: the upgrade owes each a start
    owed: list[str] = field(default_factory=list)
    #: Units this upgrade started on the new code (rolled back, they are stopped first)
    started: list[str] = field(default_factory=list)
    #: `none`, `in_flight` (uv running or cut short), `done` (uv exited 0), `verified`
    install: str = "none"
    #: What every way out must leave running, in start order
    starting: list[str] = field(default_factory=list)
    restart_ui: bool = False
    #: Sessions `working` or `spawning` when the first unit was sent SIGTERM
    working_at_stop: list[dict[str, Any]] = field(default_factory=list)
    #: unit -> when it was sent SIGTERM; unit -> seconds it was down (SIGTERM to its start)
    down_since: dict[str, float] = field(default_factory=dict)
    outage: dict[str, float] = field(default_factory=dict)
    #: The store's schema version before the new code started, and the copy made then
    schema_before: int | None = None
    backup: Path | None = None
    #: The first unit's SIGTERM; the upgrade's outage ends at the verified supervisor tick
    first_down: float | None = None
    outage_s: float | None = None
    #: The staged build (`$CLUSTER_HOME/versions/<commit>`) and its entry point
    staged_dir: Path | None = None
    staged_entry: Path | None = None
    #: What `cluster_bin` (a symlink) pointed at before the flip: the rollback is one rename
    flipped_from: str | None = None
    #: This user's processes the cgroup check could not read
    unreadable: list[int] = field(default_factory=list)

    def step(self, name: str, **fields: Any) -> None:
        self.steps.append({"step": name, **fields})

    def call(self, argv: Sequence[str], timeout: float = CALL_TIMEOUT_S
             ) -> tuple[int, str, str]:
        return self.runner.run(list(argv), timeout=timeout)

    # -- reads

    def doctor(self) -> dict[str, Any]:
        # `--no-vendors`: a poll forks no vendor CLI; an installed commit from before the
        # flag refuses it (`bad_args`, exit 2) and is asked again without it
        code, out, err = self.call([self.cluster_bin, "doctor", "--json", "--no-vendors"])
        if code == 2 and "bad_args" in out:
            code, out, err = self.call([self.cluster_bin, "doctor", "--json"])
        try:
            found = json.loads(out.strip().splitlines()[-1]) if out.strip() else None
        except ValueError:
            found = None
        if not isinstance(found, dict) or not found.get("ok"):
            raise Failed("doctor", f"`cluster doctor` exited {code}: {(err or out)[:300]}")
        return found

    def resolve(self, url: str) -> str:
        if _SHA.match(self.opts.to):
            return self.opts.to
        code, out, err = self.call(["git", "ls-remote", url, f"refs/heads/{self.opts.to}",
                                    f"refs/tags/{self.opts.to}"])
        if code != 0:
            raise Failed("resolve", f"git ls-remote exited {code}: {err.strip()[:300]}")
        for line in out.splitlines():
            sha, _, _ref = line.partition("\t")
            if _SHA.match(sha):
                return sha
        raise Failed("resolve", f"{self.opts.to!r} is not a branch or tag of {url}")

    def active(self, unit: str) -> bool:
        _code, out, _ = self.call(["systemctl", "--user", "is-active", unit])
        return out.strip() in _RUNNING

    def main_pid(self, unit: str) -> int | None:
        code, out, _ = self.call(["systemctl", "--user", "show", "-p", "MainPID", "--value",
                                  unit])
        try:
            pid = int(out.strip()) if code == 0 else 0
        except ValueError:
            return None
        return pid or None

    # -- stopping and starting

    def _wait_exit(self, unit: str, seconds: float) -> bool:
        deadline = self.runner.now() + seconds
        while self.active(unit):
            if self.runner.now() >= deadline:
                return False
            self.runner.sleep(UNIT_POLL_S)
        return True

    def stop(self, unit: str) -> None:
        """SIGTERM to the unit's main process only, then wait for its exit; past
        `stop_timeout_s`, `systemctl stop` (systemd's timeout, then SIGKILL) and wait again.
        From the SIGTERM on, the unit is owed a start (`owed`)"""
        if unit not in self.owed:
            self.owed.append(unit)  # before the signal: it cannot be taken back
        self.down_since.setdefault(unit, self.runner.now())
        if self.first_down is None:
            self.first_down = self.down_since[unit]
        code, _, err = self.call(["systemctl", "--user", "kill", "--kill-whom=main",
                                  "--signal=SIGTERM", unit])
        if code != 0 and self.active(unit):
            raise Failed("stop", f"{unit}: systemctl kill exited {code}: {err.strip()[:200]}")
        if not self._wait_exit(unit, self.opts.stop_timeout_s):
            self.step("stop_escalated", unit=unit, after_s=self.opts.stop_timeout_s)
            self.call(["systemctl", "--user", "stop", unit], timeout=ESCALATE_TIMEOUT_S)
            if not self._wait_exit(unit, AFTER_ESCALATE_S):
                raise Failed("stop", f"{unit} still runs after SIGTERM and `systemctl --user"
                             " stop`")
        self.step("stopped", unit=unit)

    def start(self, unit: str, verb: str = "start") -> None:
        code, _, err = self.call(["systemctl", "--user", verb, unit])
        if code != 0 or not self.active(unit):
            raise Failed("start", f"{unit}: systemctl {verb} exited {code}:"
                         f" {err.strip()[:200]}")
        if unit in self.owed:
            self.owed.remove(unit)
        if unit in self.down_since:
            self.outage[unit] = round(self.runner.now() - self.down_since.pop(unit), 3)
        self.step("started" if verb == "start" else "restarted", unit=unit)

    def bring_back(self) -> list[dict[str, str]]:
        """Start every unit the upgrade stopped, in start order, waiting (and escalating) for
        an old process still exiting first. Never raises: the units it could not start, each
        with why and the command to start it"""
        down = []
        for u in [u for u in self.starting if u in self.owed]:
            try:
                if self.active(u):
                    if not self._wait_exit(u, self.opts.stop_timeout_s):
                        self.call(["systemctl", "--user", "stop", u],
                                  timeout=ESCALATE_TIMEOUT_S)
                        if not self._wait_exit(u, AFTER_ESCALATE_S):
                            raise Failed("start", f"{u}: its old process will not exit")
                self.start(u)
            except Failed as exc:
                down.append({"unit": u, "why": exc.detail,
                             "command": f"systemctl --user start {u}"})
        return down

    def stage(self, url: str, sha: str) -> str:
        """Build the commit into `$CLUSTER_HOME/versions/<sha>` (a uv tool directory of its
        own, kept) while everything runs; the full commit it built (a short `--to` resolved
        before anything stops, so nothing fetches in the outage). Raises `Failed("stage")`,
        with nothing stopped yet"""
        spec = f"git+{url}@{sha}"
        where = self.root / VERSIONS_NAME / sha
        live = _link_target(self.cluster_bin)
        if live is not None and Path(live).is_relative_to(where):
            raise Failed("stage", f"{where} is the live install")
        shutil.rmtree(where, ignore_errors=True)
        where.parent.mkdir(parents=True, exist_ok=True)
        t0 = self.runner.now()
        code, _, err = self.call(
            ["env", f"UV_TOOL_DIR={where / 'tools'}", f"UV_TOOL_BIN_DIR={where / 'bin'}",
             "uv", "tool", "install", "--force", spec], timeout=INSTALL_TIMEOUT_S)
        if code != 0:
            shutil.rmtree(where, ignore_errors=True)
            raise Failed("stage", f"uv tool install (staged) exited {code}:"
                         f" {err.strip()[-300:]}")
        full = staged_commit(where / "tools") or (sha if _FULL_SHA.match(sha) else None)
        if full is None or not full.startswith(sha):
            raise Failed("stage", f"the staged build records commit {full or 'none'}, not"
                         f" {sha}")
        self.staged_dir = where
        entry = where / "tools" / TOOL_NAME / "bin" / "cluster"
        self.staged_entry = entry if entry.is_file() else None
        self.step("staged", spec=spec, commit=full, seconds=round(self.runner.now() - t0, 3))
        return full

    def target_schema(self) -> int | None:
        """The store schema version the staged commit runs (its own interpreter); None when
        there is no staged interpreter to ask"""
        if self.staged_dir is None:
            return None
        py = self.staged_dir / "tools" / TOOL_NAME / "bin" / "python"
        code, out, err = self.call([str(py), "-I", "-c", "from cluster import schema;"
                                    " print(schema.SCHEMA_VERSION)"])
        try:
            return int(out.strip().splitlines()[-1]) if code == 0 else None
        except (ValueError, IndexError):
            return None

    def check_schema(self) -> None:
        """Refuse, before anything stops, a commit that raises the store's schema version,
        unless `--wait-quiet` or `--allow-schema-change`: the first `cluster` process on the
        new code migrates the store, a hook of a session that works through the outage among
        them, after which every process still on the old code refuses the store
        (`schema_too_new`) and the previous commit can no longer be rolled back to"""
        if self.staged_dir is None:
            return
        unknown = []
        now_v: int | None = None
        if home.db_path(self.root).is_file():
            try:
                now_v = store_version(self.root)
            except sqlite3.Error as exc:
                unknown.append(f"the store's schema version could not be read ({exc})")
            if now_v is None and not unknown:
                unknown.append("the store records no schema version")
        to_v = self.target_schema()
        if to_v is None:
            unknown.append("the staged build did not report its schema version")
        if not unknown and (now_v is None or to_v is None or to_v <= now_v):
            return
        self.step("schema_change", store=now_v, target=to_v, unknown=unknown)
        if self.opts.wait_quiet_min is None and not self.opts.allow_schema_change:
            why = ("; ".join(unknown) + ": it may raise the store schema" if unknown else
                   f"the target commit raises the store schema from {now_v} to {to_v}")
            raise Failed("schema", f"{why}: hooks of sessions working through the outage would"
                         " migrate it, and a failed upgrade could not roll back. Run it with"
                         " --wait-quiet MINUTES (no session acting) or --allow-schema-change")

    def check_cgroups(self, names: Sequence[str]) -> list[dict[str, Any]]:
        """The `claude` processes inside a unit about to stop: refused unless
        `--allow-kill-sessions`, before anything stops (and in `--dry-run`)"""
        found, unreadable = units.scan_claude(tuple(names))
        self.unreadable = unreadable
        parts = [units.describe_in_unit(p) for p in found]
        if unreadable:
            parts.append(units.describe_unreadable(unreadable))
        if parts and not self.opts.allow_kill_sessions:
            raise Failed("sessions_in_unit", "; ".join(parts)
                         + ". Let their sessions finish and end that process (the next"
                         " `claude --bg` starts the daemon in a scope of its own), or pass"
                         " --allow-kill-sessions to stop the units anyway")
        if parts:
            self.notes.append("--allow-kill-sessions: stopping the units anyway: "
                              + "; ".join(parts))
        return found

    def flip(self, target: str) -> None:
        """Point `cluster_bin` (a symlink) at `target` with one rename: a process starting
        `cluster` runs the old tree or the new one, each complete"""
        point(self.cluster_bin, target)
        self.step("switched", to=target)

    def cleanup(self) -> None:
        """Remove every staged version but the live one and the one before it"""
        keep = [Path(t) for t in (_link_target(self.cluster_bin), self.flipped_from) if t]
        removed, busy = [], {}
        for d in sorted((self.root / VERSIONS_NAME).glob("*")):
            if any(k.is_relative_to(d) for k in keep):
                continue
            pids = units.pids_under(d)
            if pids:  # a process still runs from it (a `cluster ui` run by hand, a verb)
                busy[d.name] = pids
                continue
            shutil.rmtree(d, ignore_errors=True)
            removed.append(d.name)
        if removed:
            self.step("cleaned", versions=removed)
        for name, pids in busy.items():
            self.notes.append(f"kept {self.root / VERSIONS_NAME / name}: pid"
                              f" {', '.join(map(str, pids))} still runs from it")

    def drop_stage(self) -> None:
        """A failed upgrade's staged build goes, unless it is live (a refused rollback) or a
        process runs from it"""
        d = self.staged_dir
        if d is None or not d.exists():
            return
        live = _link_target(self.cluster_bin)
        if live is not None and Path(live).is_relative_to(d):
            return
        pids = units.pids_under(d)
        if pids:
            self.notes.append(f"kept {d}: pid {', '.join(map(str, pids))} still runs from it")
            return
        shutil.rmtree(d, ignore_errors=True)
        self.step("stage_removed", path=str(d))

    def note_protocol(self, report: dict[str, Any]) -> None:
        """Whether the install now live speaks the explicit-allow hook protocol; when it
        does not, say what that means for sessions composed by newer code"""
        found = installed_protocol(self.cluster_bin)
        report["hook_protocol"] = found
        if found is False:
            self.notes.append("the installed commit predates the explicit-allow hook protocol:"
                              " sessions composed by newer code fall back to its exit codes"
                              " (a stderr line on each call; `cluster doctor` counts them)")

    def install_commit(self, url: str, sha: str) -> None:
        """The staged build made live: `cluster_bin` flipped to its entry point (one rename,
        atomic) when it is a symlink; otherwise `uv tool install --force` over the live tool
        directory, which it empties and refills in place (measured with uv 0.11: the entry
        point is gone for about half a second and comes back before every module has), with
        the swap marker present"""
        spec = f"git+{url}@{sha}"
        self.install = "in_flight"
        live = _link_target(self.cluster_bin)
        if live is not None and self.staged_entry is not None:
            self.flipped_from = live
            self.flip(str(self.staged_entry))
            self.install = "done"
            self.step("installed", spec=spec, atomic=True)
            return
        self.notes.append(f"{self.cluster_bin} is not a symlink to a staged build: the install"
                          " replaced the package in place (not atomic; the hooks wait on"
                          " the swap marker and fail closed meanwhile)")
        with swap_marker(self.root):
            code, _, err = self.call(["uv", "tool", "install", "--force", spec],
                                     timeout=INSTALL_TIMEOUT_S)
        if code != 0:
            raise Failed("install", f"uv tool install exited {code}: {err.strip()[-300:]}")
        self.install = "done"
        self.step("installed", spec=spec)

    def check_commit(self, sha: str) -> dict[str, Any]:
        found = self.doctor()
        have = found.get("commit") or ""
        if not (have and have.startswith(sha)):
            raise Failed("version", f"installed commit is {have or 'unknown'}, not {sha}")
        self.step("version", commit=have, version=found.get("version"))
        return found

    # -- the flow

    def wait_quiet(self, deadline: float) -> None:
        assert self.opts.wait_quiet_min is not None
        while True:
            busy = busy_sessions(self.root, self.runner.now())
            if not busy:
                self.step("quiet")
                return
            if self.runner.now() >= deadline:
                raise Failed("quiet", f"{len(busy)} session(s) still acting after"
                             f" {self.opts.wait_quiet_min:g} min: "
                             + ", ".join(f"{b['role']} {b['session_id']}" for b in busy[:5]))
            self.runner.sleep(self.opts.poll_s)

    def run(self) -> dict[str, Any]:
        report: dict[str, Any] = {"ok": False, "contract": CONTRACT, "backup": None,
                                  "dry_run": self.opts.dry_run, "from": self.commit,
                                  "to": None, "steps": self.steps, "notes": self.notes,
                                  "rolled_back": False, "down": []}
        before = self.doctor()
        orders = order_states(self.root)
        report["before"] = {"problems": before.get("problems", []), "orders": orders}
        self.step("recorded", orders=len(orders))
        url = self.opts.repo or self.url
        if url is None:
            raise Failed("source", "the installed package records no repository: pass --repo")
        sha = self.resolve(url)
        report["to"] = sha
        if self.commit is None:
            raise Failed("source", "the installed package records no commit (not a `uv tool"
                         " install git+...`): there would be nothing to roll back to")
        client, sup, ui = (self.opts.client_unit, self.opts.supervisor_unit,
                           self.opts.ui_unit)
        was = {u: self.active(u) for u in (client, sup, ui)}
        report["units"] = was
        stopping = [u for u in (client, sup) if was[u]]
        self.restart_ui = was[ui]
        restart_only = self.commit.startswith(sha)
        if restart_only:
            stale = {p.get("kind") for p in before.get("processes") or [] if p.get("stale")}
            units_of = {getattr(self.opts, _KIND_UNIT[k]) for k in stale if k in _KIND_UNIT}
            stopping = [u for u in stopping if u in units_of]
            self.restart_ui = was[ui] and ui in units_of
            for p in before.get("processes") or []:
                if p.get("stale") and p.get("kind") == "ui" and not was[ui]:
                    self.notes.append(f"a `cluster ui` run by hand (pid {p.get('pid')}) runs"
                                      " an older commit: restart it")
            if not stopping and not self.restart_ui:
                self.notes.append(f"{sha} is installed already: nothing to do")
                report["ok"] = True
                return report
            again = [*stopping, *([ui] if self.restart_ui else [])]
            self.notes.append(f"{sha} is installed already; restarting what runs an older"
                              f" commit: {', '.join(again)}")
        if not was[sup]:
            self.notes.append(f"{sup} is not active: not stopped or started")
        self.starting = list(reversed(stopping))
        report["claude_in_units"] = self.check_cgroups(
            [*stopping, *([ui] if self.restart_ui else [])])
        if self.opts.dry_run:
            # information only: the upgrade does not wait for them (`--wait-quiet` does)
            report["busy"] = busy_sessions(self.root, self.runner.now())
            plan = []
            where = self.root / VERSIONS_NAME / sha
            if not restart_only:
                plan.append(f"UV_TOOL_DIR={where}/tools uv tool install --force"
                            f" git+{url}@{sha}  (staged, nothing stopped yet)")
                # the target's schema version is known only from its staged build
                report["schema_checked"] = False
                self.notes.append("schema check not performed in a dry run (it builds"
                                  " nothing): the real upgrade refuses a target that raises"
                                  " the store schema, or whose schema it cannot read, unless"
                                  " --wait-quiet or --allow-schema-change")
            plan += [f"systemctl --user kill --kill-whom=main --signal=SIGTERM {u}"
                     for u in stopping]
            if not restart_only and _link_target(self.cluster_bin) is not None:
                plan.append(f"ln -sfn {where}/tools/{TOOL_NAME}/bin/cluster {self.cluster_bin}"
                            "  (one rename)")
            elif not restart_only:
                plan.append(f"uv tool install --force git+{url}@{sha}")
            plan += [f"systemctl --user start {u}" for u in self.starting]
            if self.restart_ui:
                plan.append(f"systemctl --user restart {ui}")
            report["plan"] = plan
            report["ok"] = True
            return report
        with _signals_raise():
            try:
                after = self._window(url, sha, orders, stopping, restart_only, report)
            except Interrupted as exc:
                report["interrupted"] = str(exc)
                report["failed"] = {"step": "interrupted", "detail": f"{exc} received"}
                self._recover(report, url, rollback=self.install in ("in_flight", "done"))
                self.drop_stage()
                return report
            except Failed as exc:
                report["failed"] = {"step": exc.step, "detail": exc.detail}
                rollback = self.install in ("in_flight", "done") or (
                    self.install == "verified" and exc.step in ("start", "verify"))
                self._recover(report, url, rollback=rollback)
                self.drop_stage()
                return report
            except Exception as exc:  # noqa: BLE001 - whatever it is, the units come back
                traceback.print_exc()
                report["failed"] = {"step": "internal",
                                    "detail": f"{type(exc).__name__}: {str(exc)[:300]}"}
                self._recover(report, url, rollback=self.install in ("in_flight", "done"))
                self.drop_stage()
                return report
            finally:
                # from the first unit's SIGTERM to the supervisor's first tick on the new code;
                # unverified: to the supervisor's start
                report["outage_s"] = (self.outage_s if self.outage_s is not None
                                      else self.outage.get(sup))
                report["outage"] = dict(self.outage)
        changed, _ = compare(orders, after)
        report["after"] = {"orders": after, "changed": changed}
        report["ok"] = True
        return report

    def _window(self, url: str, sha: str, orders: dict[str, dict[str, Any]],
                stopping: list[str], restart_only: bool, report: dict[str, Any]
                ) -> dict[str, dict[str, Any]]:
        """From the stage to the verified start; raises on any failure (the caller recovers:
        a failed stage has stopped nothing)"""
        if not restart_only:
            sha = self.stage(url, sha)
            report["to"] = sha
            self.check_schema()
        quiet = self.opts.wait_quiet_min
        deadline = self.runner.now() + (quiet or 0.0) * 60.0
        while True:
            if quiet is not None:
                self.wait_quiet(deadline)
            self.working_at_stop = busy_sessions(self.root, self.runner.now())
            report["working_at_stop"] = self.working_at_stop
            self.step("stopping", units=list(stopping),
                      working=[w["session_id"] for w in self.working_at_stop])
            for u in stopping:
                self.stop(u)
            if quiet is None:
                break  # sessions work on through the outage: nothing to re-check
            busy = busy_sessions(self.root, self.runner.now())
            if not busy:
                break
            self.step("busy_after_stop", sessions=[b["session_id"] for b in busy])
            down = self.bring_back()
            if down:
                raise Failed("start", "; ".join(f"{d['unit']}: {d['why']}" for d in down))
            if self.runner.now() >= deadline:
                raise Failed("quiet", "sessions became active while the loops were stopped,"
                             " and the wait ran out")
            self.runner.sleep(self.opts.poll_s)
        if not restart_only:
            # before the install: from it on the new code is on PATH, and any `cluster` verb
            # run then migrates the store; the copy is the store `schema_before` describes
            self.schema_before = store_version(self.root)
            self.backup = backup_store(self.root,
                                       f"store-before-upgrade-{(self.commit or 'unknown')[:12]}.db")
            if self.backup is not None:
                self.step("backed_up", path=str(self.backup), schema=self.schema_before)
            self.install_commit(url, sha)
            self.check_commit(sha)
            self.install = "verified"
            self.note_protocol(report)
        started_at = self.runner.now()
        for u in self.starting:
            self.start(u)
            self.started.append(u)
        if self.restart_ui:
            self.start(self.opts.ui_unit, "restart")
            self.started.append(self.opts.ui_unit)
        return self.verify(started_at, orders)

    def verify(self, started_at: float, before: dict[str, dict[str, Any]]
               ) -> dict[str, dict[str, Any]]:
        deadline = self.runner.now() + self.opts.settle_s
        while True:
            found = self.doctor()
            tick = (found.get("supervisor") or {}).get("last_tick")
            if (self.opts.supervisor_unit not in self.started
                    or (tick is not None and float(tick) >= started_at)):
                break
            if self.runner.now() >= deadline:
                raise Failed("verify", f"the supervisor did not tick within"
                             f" {int(self.opts.settle_s)} s of its start")
            self.runner.sleep(self.opts.poll_s)
        if found.get("schema_version") != found.get("schema_expected"):
            raise Failed("verify", f"store schema {found.get('schema_version')}, the new code"
                         f" runs {found.get('schema_expected')}")
        missing = (found.get("indexes") or {}).get("missing")
        if missing:
            raise Failed("verify", f"missing indexes: {', '.join(missing)}")
        mine: dict[int, str] = {}
        for u in self.started:
            if not self.active(u):
                raise Failed("verify", f"{u} is not active after its start")
            pid = self.main_pid(u)
            if pid is not None:
                mine[pid] = u
        for p in found.get("processes") or []:
            if not p.get("stale"):
                continue
            if p.get("pid") in mine:
                raise Failed("verify", f"{mine[p['pid']]} (pid {p['pid']}) still runs"
                             f" {p.get('commit') or p.get('version')}")
            self.notes.append(f"a `cluster {p.get('kind')}` (pid {p.get('pid')}), not"
                              " started by this upgrade, runs an older commit: restart it")
        after = order_states(self.root)
        _, worse = compare(before, after)
        if worse:
            raise Failed("verify", "orders newly failed or paused since the upgrade began: "
                         + ", ".join(f"{w['order_id']} ({w['after']['state']},"
                                     f" {w['after']['paused']})" for w in worse))
        if tick is not None and self.first_down is not None:
            self.outage_s = round(float(tick) - self.first_down, 3)
        self.step("verified", supervisor_tick=tick)
        if self.flipped_from is not None or self.staged_dir is not None:
            self.cleanup()
        return after

    def _refuse_rollback(self, report: dict[str, Any], url: str, was: int, now: int) -> None:
        """The store moved to a schema the previous code refuses: no rollback. The new code
        stays installed; its units are started again by the caller (`bring_back`)"""
        detail = (f"the store moved from schema {was} to {now} under the new code, and the"
                  f" previous commit refuses it (schema_too_new): rollback refused, the new code"
                  f" stays installed and running")
        report["rolled_back"] = False
        report["rollback"] = {"ok": False, "to": self.commit, "refused": "schema_moved",
                              "detail": detail,
                              "backup": str(self.backup) if self.backup else None}
        units_ = [u for u in self.starting]
        self.notes.append(f"ROLLBACK REFUSED: {detail}")
        if self.backup is not None:
            db_file = home.db_path(self.root)
            steps = [f"systemctl --user stop {' '.join(reversed(units_))}" if units_ else "",
                     f"cp {self.backup} {db_file}",
                     f"uv tool install --force git+{url}@{self.commit}",
                     f"systemctl --user start {' '.join(units_)}" if units_ else ""]
            self.notes.append("to go back by hand (what the new code did since its start is"
                              " not in the copy: check its sessions and PRs first): "
                              + " && ".join(s for s in steps if s))

    def _recover(self, report: dict[str, Any], url: str, *, rollback: bool) -> None:
        """Every way out of the stopped window: a working commit installed (the previous one
        when the new one is not known good), then every unit the upgrade stopped started
        again. Signals are ignored meanwhile; never raises"""
        with _signals_ignored():
            out: dict[str, Any] = {"ok": True, "to": self.commit} if rollback else {}
            broken = False
            try:
                now_v = store_version(self.root) if rollback else None
            except sqlite3.Error:
                now_v = None
            restore = False
            if (rollback and self.schema_before is not None and now_v is not None
                    and now_v > self.schema_before):
                if self.backup is not None and (self.opts.allow_schema_change
                                                or self.opts.wait_quiet_min is not None):
                    restore = True  # asked for: the copy goes back with the previous code
                else:
                    self._refuse_rollback(report, url, self.schema_before, now_v)
                    rollback = False
            if rollback:
                try:
                    for u in [u for u in reversed(self.starting) if u in self.started]:
                        if self.active(u):
                            try:  # the new code stopped gracefully, then owed a start
                                self.stop(u)
                            except Failed as exc:  # still exiting: `bring_back` waits
                                self.notes.append(f"rollback: {exc.detail}")
                    if self.commit is None:
                        raise Failed("rollback", "no previous commit recorded")
                    if self.flipped_from is not None:
                        try:  # one rename back: no network, nothing to build
                            self.flip(self.flipped_from)
                        except OSError as exc:
                            raise Failed("install", f"switching back: {exc}") from exc
                    else:
                        self.install_commit(url, self.commit)
                    # after the previous code is live: a hook still on the new code
                    # would migrate the copy again; meanwhile the old code refuses the
                    # migrated store (schema_too_new), so a PreToolUse fails closed
                    if restore and self.backup is not None:
                        try:
                            restore_store(self.root, self.backup)
                        except sqlite3.Error as exc:
                            raise Failed("rollback", f"restoring {self.backup}: {exc}") from exc
                        self.step("restored", path=str(self.backup), schema=self.schema_before)
                        self.notes.append(f"the store was restored from {self.backup} (schema"
                                          f" {self.schema_before}): what the new code wrote"
                                          " since its start is not in it")
                    self.check_commit(self.commit)
                    self.note_protocol(report)
                    if restore:
                        out["restored"] = str(self.backup)
                except Failed as exc:
                    out = {"ok": False, "to": self.commit,
                           "failed": {"step": exc.step, "detail": exc.detail}}
                    broken = exc.step in ("install", "version", "rollback")
                except Exception as exc:  # noqa: BLE001 - recovery never raises
                    out = {"ok": False, "to": self.commit,
                           "failed": {"step": "internal", "detail": str(exc)[:300]}}
                    broken = True
                report["rolled_back"] = True
                report["rollback"] = out
            if broken:
                spec = f"git+{url}@{self.commit}"
                again = (f"ln -sfn {self.flipped_from} {self.cluster_bin}"
                         if self.flipped_from is not None else f"uv tool install --force {spec}")
                down = [{"unit": u, "why": "no working install: not started on it",
                         "command": f"{again} && systemctl --user start {u}"}
                        for u in self.starting if u in self.owed]
            else:
                down = self.bring_back()
                if self.restart_ui and self.opts.ui_unit in self.started and rollback:
                    try:
                        self.start(self.opts.ui_unit, "restart")
                    except Failed as exc:
                        self.notes.append(str(exc))
            report["down"] = down
            for d in down:
                self.notes.append(f"UNIT DOWN: {d['unit']} ({d['why']}); start it with:"
                                  f" {d['command']}")


@contextmanager
def swap_marker(root: Path) -> Iterator[Path]:
    """`$CLUSTER_HOME/upgrade.swap` while the body runs (the package being replaced): every
    session hook command waits while it is present, a bounded `harness.SWAP_WAIT_S`, and a
    marker older than `harness.SWAP_STALE_MIN` (a SIGKILLed upgrade) is not waited for"""
    path = root / SWAP_NAME
    root.mkdir(parents=True, exist_ok=True)
    path.write_text(f"{os.getpid()}\n")
    try:
        yield path
    finally:
        path.unlink(missing_ok=True)


def _link_target(path: str) -> str | None:
    """Where the symlink `path` points, made absolute; None when it is not a symlink"""
    try:
        target = os.readlink(path)
    except OSError:
        return None
    return os.path.normpath(os.path.join(os.path.dirname(path), target))


def point(link: str, target: str) -> None:
    """Make `link` a symlink to `target` with one `rename(2)`: there is no moment without it"""
    tmp = f"{link}.upgrade-{os.getpid()}"
    try:
        os.unlink(tmp)
    except FileNotFoundError:
        pass
    os.symlink(target, tmp)
    try:
        os.replace(tmp, link)
    except OSError:
        os.unlink(tmp)
        raise


def restore_store(root: Path, backup: Path) -> None:
    """Copy `backup` over the live store with SQLite's backup API (one transaction: readers
    see the old store or the copy)"""
    src = sqlite3.connect(f"{backup.as_uri()}?mode=ro", uri=True, timeout=5.0)
    try:
        dest = sqlite3.connect(home.db_path(root), timeout=30.0)
        try:
            src.backup(dest)
        finally:
            dest.close()
    finally:
        src.close()


def installed_protocol(cluster_bin: str) -> bool | None:
    """Does the package `cluster_bin` runs speak the explicit-allow hook protocol (its
    `hook.py` starts with `harness.PROTOCOL_HEADER`)? None when that package is not found"""
    try:
        env = Path(os.path.realpath(cluster_bin)).parent.parent
    except OSError:
        return None
    for f in env.glob("lib/python*/site-packages/cluster/hook.py"):
        try:
            with open(f) as fh:
                return fh.readline().rstrip("\n") == harness.PROTOCOL_HEADER
        except OSError:
            return None
    return None


def staged_commit(tool_dir: Path) -> str | None:
    """The commit a uv tool directory's build of the package came from (its
    `direct_url.json`), None when not readable"""
    for f in tool_dir.glob(f"{TOOL_NAME}/lib/python*/site-packages/*.dist-info/direct_url.json"):
        try:
            found = (json.loads(f.read_text()).get("vcs_info") or {}).get("commit_id")
        except (OSError, ValueError, AttributeError):
            continue
        if isinstance(found, str) and _FULL_SHA.match(found):
            return found
    return None


@contextmanager
def _signals_raise() -> Iterator[None]:
    """SIGINT, SIGTERM, SIGHUP raise `Interrupted` in the main thread while the body runs"""
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def raise_(signum: int, _frame: object) -> None:
        raise Interrupted(signum)

    previous = {s: signal.signal(s, raise_) for s in SIGNALS}
    try:
        yield
    finally:
        for s, h in previous.items():
            signal.signal(s, h)


@contextmanager
def _signals_ignored() -> Iterator[None]:
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    previous = {s: signal.signal(s, signal.SIG_IGN) for s in SIGNALS}
    try:
        yield
    finally:
        for s, h in previous.items():
            signal.signal(s, h)


# -- the verb


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise VerbError("bad_args", detail=message)


def parser() -> argparse.ArgumentParser:
    p = _Parser(prog="cluster upgrade", description="install another commit of the cluster"
                " and restart its services at once (sessions work on); rolled back on a"
                " failure")
    p.add_argument("--to", default="main", help="a commit SHA, a branch or a tag (main)")
    p.add_argument("--wait-quiet", type=float, default=DEFAULT_WAIT_QUIET_MIN,
                   metavar="MINUTES", help="opt in: first wait at most MINUTES for no session"
                   " acting (default: no wait)")
    p.add_argument("--dry-run", action="store_true", help="read-only: what it would do")
    p.add_argument("--allow-kill-sessions", action="store_true", help="stop the units even"
                   " with claude processes (the daemon, sessions) inside them: they die")
    p.add_argument("--allow-schema-change", action="store_true", help="install a commit that"
                   " raises the store schema without --wait-quiet")
    p.add_argument("--repo", help="the repository URL (default: where it was installed from)")
    p.add_argument("--json", action="store_true", help="one JSON object on one line")
    return p


def upgrade(opts: Options, runner: Runner | None = None, *, cluster_bin: str | None = None,
            root: Path | None = None, version: tuple[str, str | None] | None = None,
            url: str | None = None) -> dict[str, Any]:
    ver, commit = installed() if version is None else version
    base = root or home.cluster_home()
    lock = None if opts.dry_run else acquire_lock(base)  # Locked: `upgrade_running`
    try:
        u = Upgrade(opts=opts, runner=runner or SystemRunner(),
                    cluster_bin=cluster_bin or resolve_cluster_bin(None),
                    root=base, version=ver, commit=commit,
                    url=source_url() if url is None else url)
        try:
            report = u.run()
        except Failed as exc:  # before anything was stopped
            u.drop_stage()
            return {"ok": False, "error": "upgrade_failed", "contract": CONTRACT,
                    "failed": {"step": exc.step, "detail": exc.detail}, "steps": u.steps,
                    "notes": u.notes, "rolled_back": False, "down": []}
        report["backup"] = str(u.backup) if u.backup is not None else None
        if not report["ok"]:
            report["error"] = "upgrade_failed"
        return report
    finally:
        if lock is not None:
            lock.close()


def render(r: dict[str, Any]) -> str:
    lines = [f"upgrade {'(dry run) ' if r.get('dry_run') else ''}"
             f"{(r.get('from') or '?')[:12]} -> {(r.get('to') or '?')[:12]}"]
    for s in r.get("steps", []):
        extra = ", ".join(f"{k}={v}" for k, v in s.items() if k != "step")
        lines.append(f"  {s['step']}" + (f" ({extra})" if extra else ""))
    lines += [f"  would run: {c}" for c in r.get("plan", [])]
    lines += [f"  working now: {b['role']} {b['session_id']} ({b['state']})"
              for b in r.get("busy", [])]
    lines += [f"  working at the stop: {b['role']} {b['session_id']} ({b['state']},"
              f" order {b['order_id']})" for b in r.get("working_at_stop", [])]
    lines += [f"  claude {p['role']} pid {p['pid']} inside {p['unit']}"
              for p in r.get("claude_in_units") or []]
    if r.get("outage_s") is not None:
        lines.append(f"  outage: {r['outage_s']:.1f} s (first stop to the supervisor's tick)")
    for c in (r.get("after") or {}).get("changed", []):
        lines.append(f"  order {c['order_id']}: {c['before']['state']} ->"
                     f" {c['after']['state']}")
    if (r.get("rollback") or {}).get("refused"):
        lines.append(f"  ROLLBACK REFUSED: {r['rollback']['detail']}")
    if r.get("backup"):
        lines.append(f"  store copy: {r['backup']}")
    lines += [f"  note: {n}" for n in r.get("notes", [])]
    return "\n".join(lines)


def main(verb: str, argv: list[str]) -> int:
    as_json = "--json" in argv

    def body() -> dict[str, Any]:
        ns = parser().parse_args(argv)
        if ns.wait_quiet is not None and ns.wait_quiet < 0:
            raise VerbError("bad_args", detail="--wait-quiet must be 0 or more")
        return upgrade(Options(to=ns.to, wait_quiet_min=ns.wait_quiet, dry_run=ns.dry_run,
                               repo=ns.repo, allow_kill_sessions=ns.allow_kill_sessions,
                               allow_schema_change=ns.allow_schema_change))

    return boundary.guarded(body, as_json, render)

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
