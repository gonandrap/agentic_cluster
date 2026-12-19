# cluster hook protocol 1
"""`cluster upgrade [--to <sha|branch>] [--wait-quiet MIN] [--allow-kill-sessions]
[--allow-schema-change] [--dry-run] [--json]`

Installs another commit of the cluster over a running one, upgrading every cluster home on the
machine that runs from the installed `cluster` binary across both systemd (Linux) and launchd
(macOS), including wrapper-owned services (e.g. `com.jarvis.cluster-node-supervisor`). Run it
from a shell (never from a session: it stops every supervisor). One at a time across all
discovered homes (`flock` on each `$CLUSTER_HOME/upgrade.lock`, acquired in sorted path order to
prevent deadlocks; a dead holder's `flock` is dropped by the kernel).

It does not wait for a quiet moment by default: Claude sessions work on through the outage, and
vendor holders (`agy-holder`, `codex-holder`) are stopped gracefully before the binary switch so
the restarted supervisors resume their sessions as interrupted without spending respawns. Steps:

1. Discover every cluster home running from `cluster_bin` (`services.discover_homes`: per-user
   registry, live process scan, and primary home). Acquire every home's `upgrade.lock`.
2. Preflight every home before stopping a single service: reject any unupgradeable home (missing
   service manager/label, missing or unreadable LaunchAgent plist, failing `cluster doctor`,
   locked home, or `claude` processes inside a systemd unit unless `--allow-kill-sessions`).
   Record `cluster doctor --json --no-vendors`, every order's state/pause, and initial `stalls`.
3. Resolve `--to` (default `main`) to a commit (`git ls-remote`, unless it is a SHA). Stage the
   target commit once into `$CLUSTER_HOME/versions/<commit>` while everything still runs, and
   check `target_schema()` against every home's store schema: if any home would raise its schema
   (or cannot be read) without `--wait-quiet` or `--allow-schema-change`, refuse before stopping
   anything.
4. Optional `--wait-quiet MIN`: wait until every home has no busy sessions (re-checking after
   stopping).
5. Stop every home's client loop and supervisor via `SystemdManager` or `LaunchdManager` (wrapper
   services use their own unit/label and existing plist; unit/plist files are never modified).
   Then gracefully stop every live vendor holder (`agy-holder`, `codex-holder`) across every home
   via `holders.stop_home_holders`.
6. Record `schema_before` and take a SQLite `backup_store` copy of every home's store.
7. Make the staged build live (one atomic symlink rename when `cluster_bin` is a symlink, else
   `uv tool install --force` with `upgrade.swap` present in every home) and verify the new commit.
8. While supervisors are still stopped, inspect installed vendor CLIs (`agy`, `codex`) on the new
   install for every home; whenever a passing self-test verdict for `(cli_version, guard_hash)`
   is missing, run the new install's self-test (`python -I -m cluster.vendors.agy_selftest`, plus
   `--subcluster` if subcluster verdicts exist, and `python -I -m cluster.vendors.codex_selftest`)
   with `CLUSTER_HOME` set to that home. Any failed or inconclusive self-test rolls back the
   entire upgrade across all homes.
9. Start every home's supervisor, client loop, and service-managed UI. Verify every home:
   supervisor ticked on the new commit within `settle_s`, schema matches `schema_expected`, no
   missing indexes, started services active on the new commit, no managed process or holder on an
   old commit (hand-started UIs are reported in notes), no `schema_too_new`, and no order newly
   `failed`, paused, held, or stalled.
10. On any failure or signal from step 7 on (or failed start/verify/selftest): stop services and
    holders started on the new code across all homes, switch the binary back, restore backups for
    every home whose schema moved (when permitted, else refuse cleanly with per-home manual
    commands), and restart every home's services on the old commit.

Every command runs through a `Runner` (`SystemRunner` here; tests pass a fake), so nothing in
the suite ever runs `systemctl`, `launchctl`, `uv`, or `git ls-remote` for real. Everything this
module needs is imported before the install replaces the package's files under the running
process.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import traceback
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any, NoReturn, Protocol

from . import (
    CONTRACT,
    boundary,
    harness,
    holders,
    home,
    layout,
    procs,
    schema,
    services,
    units,
)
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
SELFTEST_TIMEOUT_S = 600.0
CALL_TIMEOUT_S = 120.0
HOLDER_STOP_WAIT_S = 15.0
LOCK_NAME = "upgrade.lock"
#: Present while `uv tool install` replaces the package: the session hooks wait (bounded)
SWAP_NAME = harness.SWAP_MARKER
SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
_SHA = re.compile(r"^[0-9a-f]{7,40}$")
_FULL_SHA = re.compile(r"^[0-9a-f]{40}$")
_RUNNING = ("active", "activating", "deactivating", "reloading")
_KIND_UNIT = {"supervisor": "supervisor_unit", "client": "client_unit", "ui": "ui_unit"}


StopHoldersFn = Callable[[Path, float], dict[str, Any]]
ListHoldersFn = Callable[[Path], list[dict[str, Any]]]


def ls_remote_commit(out: str) -> str | None:
    """The commit of the first ref `git ls-remote` lists (a branch before a tag). An annotated
    tag's own line names the tag object, which no install records as its commit: its peeled
    line (`refs/tags/X^{}`) names the commit"""
    refs = [(ref, sha) for sha, _, ref in (line.partition("\t") for line in out.splitlines())
            if _SHA.match(sha)]
    peeled = {ref.removesuffix("^{}"): sha for ref, sha in refs if ref.endswith("^{}")}
    for ref, sha in refs:
        if not ref.endswith("^{}"):
            return peeled.get(ref, sha)
    return None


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

    def run(self, argv: Sequence[str], timeout: float | None = None,
            env: Mapping[str, str] | None = None) -> tuple[int, str, str]:
        try:
            p = subprocess.run(
                list(argv), capture_output=True, text=True, timeout=timeout,
                env=dict(env) if env is not None else None,
            )
        except subprocess.TimeoutExpired:
            return 124, "", f"timed out after {int(timeout or 0)} s"
        except OSError as exc:
            return 127, "", str(exc)
        return p.returncode, p.stdout, p.stderr

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)

    def now(self) -> float:
        return time.time()


_SYSTEM_RUNNER_TYPE = SystemRunner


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
    #: Seconds to wait for graceful vendor holder shutdown before SIGTERM/SIGKILL
    holder_wait_s: float = HOLDER_STOP_WAIT_S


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
        holder_pid = f.read().strip()
        f.close()
        raise Locked(path, holder_pid) from exc
    f.seek(0)
    f.truncate()
    f.write(f"{os.getpid()}\n")
    f.flush()
    return f


def acquire_locks(roots: Sequence[Path]) -> list[IO[str]]:
    """Acquire `upgrade.lock` across every home in sorted path order to avoid deadlocks.
    If any lock fails, every already-acquired lock is released before re-raising `Locked`."""
    unique: dict[str, Path] = {}
    for r in roots:
        norm = layout.home_dir(r)
        unique[str(norm)] = norm
    locks: list[IO[str]] = []
    try:
        for key in sorted(unique):
            locks.append(acquire_lock(unique[key]))
    except BaseException:
        for lk in reversed(locks):
            lk.close()
        raise
    return locks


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


def _stall_ids(doc: Mapping[str, Any]) -> set[str]:
    out: set[str] = set()
    for item in doc.get("stalls") or []:
        if isinstance(item, Mapping):
            oid = item.get("order_id")
            if isinstance(oid, str) and oid:
                out.add(oid)
    return out


def _has_subcluster_verdicts(root: Path) -> bool:
    d = root / "agy" / "selftest"
    try:
        return d.is_dir() and any(d.glob("*-subcluster.json"))
    except OSError:
        return False


def _parse_last_json(text: str) -> dict[str, Any] | None:
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return None
    try:
        parsed = json.loads(lines[-1])
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


# -- per-home state


@dataclass
class HomeState:
    """State tracked for one cluster home participating in an upgrade."""

    home: Path
    primary: bool
    registered: bool
    manager_name: str  # "systemd" | "launchd" | "none"
    installer: str = "cluster"
    specs: dict[str, services.ServiceSpec] = field(default_factory=dict)
    live_procs: list[services.LiveProcess] = field(default_factory=list)
    blockers: list[str] = field(default_factory=list)
    before_doctor: dict[str, Any] = field(default_factory=dict)
    before_orders: dict[str, dict[str, Any]] = field(default_factory=dict)
    before_stalls: set[str] = field(default_factory=set)
    before_holders: list[dict[str, Any]] = field(default_factory=list)
    has_stale_holders: bool = False
    was_active: dict[str, bool] = field(default_factory=dict)
    stopping: list[services.ServiceSpec] = field(default_factory=list)
    starting: list[services.ServiceSpec] = field(default_factory=list)
    kickstart_only: list[services.ServiceSpec] = field(default_factory=list)
    ui_spec: services.ServiceSpec | None = None
    restart_ui: bool = False
    #: Service names sent stop/SIGTERM and not started again yet: owed a start
    owed: list[str] = field(default_factory=list)
    #: Service names this upgrade started/restarted on the new code
    started: list[str] = field(default_factory=list)
    working_at_stop: list[dict[str, Any]] = field(default_factory=list)
    holders_stopped: list[dict[str, Any]] = field(default_factory=list)
    down_since: dict[str, float] = field(default_factory=dict)
    outage: dict[str, float] = field(default_factory=dict)
    outage_s: float | None = None
    schema_before: int | None = None
    backup: Path | None = None
    restored: Path | None = None
    selftests: list[dict[str, Any]] = field(default_factory=list)
    hand_uis: list[dict[str, Any]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    after_orders: dict[str, dict[str, Any]] = field(default_factory=dict)
    changed_orders: list[dict[str, Any]] = field(default_factory=list)
    verified: bool = False

    def spec_by_name(self, name: str) -> services.ServiceSpec | None:
        for s in self.specs.values():
            if s.name == name:
                return s
        return None

    def summary(self) -> dict[str, Any]:
        return {
            "home": str(self.home),
            "primary": self.primary,
            "registered": self.registered,
            "manager": self.manager_name,
            "installer": self.installer,
            "services": {
                kind: {
                    "name": spec.name,
                    "manager": spec.manager,
                    "plist": spec.plist,
                    "owned": spec.owned,
                    "installer": spec.installer,
                    "active_before": self.was_active.get(spec.name, False),
                }
                for kind, spec in self.specs.items()
            },
            "backup": str(self.backup) if self.backup is not None else None,
            "restored": str(self.restored) if self.restored is not None else None,
            "working_at_stop": list(self.working_at_stop),
            "holders_stopped": list(self.holders_stopped),
            "selftests": list(self.selftests),
            "hand_uis": list(self.hand_uis),
            "outage": dict(self.outage),
            "outage_s": self.outage_s,
            "verified": self.verified,
            "before": {
                "problems": list(self.before_doctor.get("problems") or []),
                "orders": dict(self.before_orders),
                "stalls": sorted(self.before_stalls),
            },
            "after": (
                {"orders": dict(self.after_orders), "changed": list(self.changed_orders)}
                if self.verified else None
            ),
            "notes": list(self.notes),
        }


def _default_stop_holders(root: Path, wait: float) -> dict[str, Any]:
    return holders.stop_home_holders(root, wait=wait)


def _default_list_holders(root: Path) -> list[dict[str, Any]]:
    return holders.list_live_holders(root)


def _build_home_states(
    discovered: Sequence[services.DiscoveredHome],
    opts: Options,
    runner: Runner,
) -> list[HomeState]:
    states: list[HomeState] = []
    for d in discovered:
        specs = dict(d.services)
        mgr_name = d.manager
        # Backwards-compatible default for single/primary systemd homes (and fake-host tests):
        # if no service metadata was registered or discovered in /proc, fall back to the
        # standard systemd unit names unless running via SystemRunner on macOS.
        if (d.primary and mgr_name == "none" and not specs
                and not (sys.platform == "darwin" and isinstance(runner, _SYSTEM_RUNNER_TYPE))):
            mgr_name = "systemd"
            specs = {
                "supervisor": services.ServiceSpec("supervisor", opts.supervisor_unit, "systemd"),
                "client": services.ServiceSpec("client", opts.client_unit, "systemd"),
                "ui": services.ServiceSpec("ui", opts.ui_unit, "systemd"),
            }
        states.append(HomeState(
            home=d.home,
            primary=d.primary,
            registered=d.registered,
            manager_name=mgr_name,
            installer=d.installer,
            specs=specs,
            live_procs=list(d.processes),
            blockers=list(d.blockers),
        ))
    return states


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
    homes: list[HomeState] = field(default_factory=list)
    uid: int | None = None
    launch_agents_dir: Path | str | None = None
    stop_holders_fn: StopHoldersFn = _default_stop_holders
    list_holders_fn: ListHoldersFn = _default_list_holders
    steps: list[dict[str, Any]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    #: `none`, `in_flight` (uv running or cut short), `done` (uv exited 0), `verified`
    install: str = "none"
    #: The primary store's schema version before the new code started, and its backup copy
    schema_before: int | None = None
    backup: Path | None = None
    #: The first unit's stop time; the upgrade's outage ends at the verified supervisor tick
    first_down: float | None = None
    outage_s: float | None = None
    #: The staged build (`$CLUSTER_HOME/versions/<commit>`) and its entry point
    staged_dir: Path | None = None
    staged_entry: Path | None = None
    #: What `cluster_bin` (a symlink) pointed at before the flip: the rollback is one rename
    flipped_from: str | None = None
    #: This user's processes the cgroup check could not read
    unreadable: list[int] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not self.homes:
            self.homes = [HomeState(
                home=self.root,
                primary=True,
                registered=False,
                manager_name="systemd",
                specs={
                    "supervisor": services.ServiceSpec(
                        "supervisor", self.opts.supervisor_unit, "systemd"),
                    "client": services.ServiceSpec(
                        "client", self.opts.client_unit, "systemd"),
                    "ui": services.ServiceSpec(
                        "ui", self.opts.ui_unit, "systemd"),
                },
            )]
        self._systemd = services.SystemdManager(self.runner, poll_s=UNIT_POLL_S)
        self._launchd = services.LaunchdManager(
            self.runner, uid=self.uid, launch_agents_dir=self.launch_agents_dir,
            poll_s=UNIT_POLL_S,
        )

    @property
    def primary(self) -> HomeState:
        for h in self.homes:
            if h.primary:
                return h
        return self.homes[0]

    @property
    def multi(self) -> bool:
        return len(self.homes) > 1

    def _mgr(self, manager: str) -> services.SystemdManager | services.LaunchdManager:
        if manager == "systemd":
            return self._systemd
        if manager == "launchd":
            return self._launchd
        raise Failed("preflight", f"unsupported service manager {manager!r}")

    def step(self, name: str, **fields: Any) -> None:
        self.steps.append({"step": name, **fields})

    def call(self, argv: Sequence[str], timeout: float = CALL_TIMEOUT_S
             ) -> tuple[int, str, str]:
        return self.runner.run(list(argv), timeout=timeout)

    def call_in_home(self, home_path: Path, argv: Sequence[str],
                     timeout: float = CALL_TIMEOUT_S, *,
                     force_env: bool = False) -> tuple[int, str, str]:
        if isinstance(self.runner, _SYSTEM_RUNNER_TYPE):
            env = dict(os.environ)
            env["CLUSTER_HOME"] = str(home_path)
            return self.runner.run(list(argv), timeout=timeout, env=env)
        if not force_env and not self.multi and home_path == self.primary.home:
            return self.runner.run(list(argv), timeout=timeout)
        return self.runner.run(["env", f"CLUSTER_HOME={home_path}", *argv], timeout=timeout)

    # -- reads

    def doctor_for(self, h: HomeState, *, with_vendors: bool = False) -> dict[str, Any]:
        # `--no-vendors`: a poll forks no vendor CLI; an installed commit from before the
        # flag refuses it (`bad_args`, exit 2) and is asked again without it
        base = [self.cluster_bin, "doctor", "--json"]
        if not with_vendors:
            code, out, err = self.call_in_home(h.home, [*base, "--no-vendors"])
            if code == 2 and "bad_args" in out:
                code, out, err = self.call_in_home(h.home, base)
        else:
            code, out, err = self.call_in_home(h.home, base)
        found = _parse_last_json(out)
        if not isinstance(found, dict) or not found.get("ok"):
            raise Failed("doctor", f"{h.home}: `cluster doctor` exited {code}:"
                         f" {(err or out)[:300]}")
        return found

    def doctor(self) -> dict[str, Any]:
        return self.doctor_for(self.primary, with_vendors=False)

    def resolve(self, url: str) -> str:
        if _SHA.match(self.opts.to):
            return self.opts.to
        code, out, err = self.call(["git", "ls-remote", url, f"refs/heads/{self.opts.to}",
                                    f"refs/tags/{self.opts.to}",
                                    f"refs/tags/{self.opts.to}^{{}}"])
        if code != 0:
            raise Failed("resolve", f"git ls-remote exited {code}: {err.strip()[:300]}")
        sha = ls_remote_commit(out)
        if sha is None:
            raise Failed("resolve", f"{self.opts.to!r} is not a branch or tag of {url}")
        return sha

    # -- stopping and starting services

    def _stop_service(self, h: HomeState, spec: services.ServiceSpec) -> None:
        """Stop `spec` gracefully via its manager. From the stop signal on, `spec` is owed a
        start (`h.owed`)."""
        if spec.name not in h.owed:
            h.owed.append(spec.name)  # before the signal: it cannot be taken back
        now = self.runner.now()
        h.down_since.setdefault(spec.name, now)
        if self.first_down is None:
            self.first_down = h.down_since[spec.name]
        mgr = self._mgr(spec.manager)
        try:
            if isinstance(mgr, services.SystemdManager):
                escalated = mgr.stop(
                    spec, timeout_s=self.opts.stop_timeout_s,
                    escalate_timeout_s=ESCALATE_TIMEOUT_S,
                    after_escalate_s=AFTER_ESCALATE_S,
                )
                if escalated:
                    extra = {"home": str(h.home)} if self.multi else {}
                    self.step("stop_escalated", unit=spec.name,
                              after_s=self.opts.stop_timeout_s, **extra)
            else:
                mgr.stop(spec, timeout_s=self.opts.stop_timeout_s)
        except services.ServiceError as exc:
            raise Failed("stop", exc.detail) from exc
        extra = {"home": str(h.home)} if self.multi else {}
        self.step("stopped", unit=spec.name, **extra)

    def _start_service(self, h: HomeState, spec: services.ServiceSpec) -> None:
        mgr = self._mgr(spec.manager)
        try:
            mgr.start(spec)
        except services.ServiceError as exc:
            raise Failed("start", exc.detail) from exc
        if spec.name in h.owed:
            h.owed.remove(spec.name)
        if spec.name in h.down_since:
            h.outage[spec.name] = round(self.runner.now() - h.down_since.pop(spec.name), 3)
        extra = {"home": str(h.home)} if self.multi else {}
        self.step("started", unit=spec.name, **extra)

    def _restart_service(self, h: HomeState, spec: services.ServiceSpec) -> None:
        mgr = self._mgr(spec.manager)
        try:
            mgr.restart(spec)
        except services.ServiceError as exc:
            raise Failed("start", exc.detail) from exc
        if spec.name in h.owed:
            h.owed.remove(spec.name)
        if spec.name in h.down_since:
            h.outage[spec.name] = round(self.runner.now() - h.down_since.pop(spec.name), 3)
        extra = {"home": str(h.home)} if self.multi else {}
        self.step("restarted", unit=spec.name, **extra)

    def bring_back_all(self) -> list[dict[str, str]]:
        """Start every service the upgrade stopped across all homes, in start order, waiting
        (and escalating) for an old process still exiting first. Never raises."""
        down: list[dict[str, str]] = []
        for h in self.homes:
            for spec in [s for s in h.starting if s.name in h.owed]:
                mgr = self._mgr(spec.manager)
                try:
                    if isinstance(mgr, services.SystemdManager):
                        if mgr.is_active(spec):
                            if not mgr.wait_inactive(spec, self.opts.stop_timeout_s):
                                self.call(["systemctl", "--user", "stop", spec.name],
                                          timeout=ESCALATE_TIMEOUT_S)
                                if not mgr.wait_inactive(spec, AFTER_ESCALATE_S):
                                    raise Failed(
                                        "start", f"{spec.name}: its old process will not exit")
                    else:
                        if mgr.is_loaded(spec):
                            if not mgr.wait_unloaded(spec, self.opts.stop_timeout_s):
                                self.call(["launchctl", "bootout", mgr.target(spec)])
                                if not mgr.wait_unloaded(spec, AFTER_ESCALATE_S):
                                    raise Failed(
                                        "start", f"{spec.name}: its old process will not exit")
                    self._start_service(h, spec)
                except Failed as exc:
                    entry: dict[str, str] = {
                        "unit": spec.name,
                        "why": exc.detail,
                        "command": mgr.start_command(spec),
                    }
                    if self.multi:
                        entry["home"] = str(h.home)
                    down.append(entry)
        return down

    # -- staging, schema, cgroups, switching, cleanup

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
        code, out, _err = self.call([str(py), "-I", "-c", "from cluster import schema;"
                                     " print(schema.SCHEMA_VERSION)"])
        try:
            return int(out.strip().splitlines()[-1]) if code == 0 else None
        except (ValueError, IndexError):
            return None

    def check_schema_all(self) -> None:
        """Refuse, before anything stops, a commit that raises ANY home's store schema version
        (or whose schema / any home's store schema cannot be read), unless `--wait-quiet` or
        `--allow-schema-change`."""
        if self.staged_dir is None:
            return
        to_v = self.target_schema()
        unknown: list[str] = []
        raises: list[tuple[HomeState, int]] = []
        if to_v is None:
            unknown.append("the staged build did not report its schema version")
        for h in self.homes:
            prefix = f"{h.home}: " if self.multi else ""
            if home.db_path(h.home).is_file():
                now_v: int | None = None
                read_err = False
                try:
                    now_v = store_version(h.home)
                except sqlite3.Error as exc:
                    read_err = True
                    unknown.append(f"{prefix}the store's schema version could not be read ({exc})")
                if now_v is None and not read_err:
                    unknown.append(f"{prefix}the store records no schema version")
                elif now_v is not None and to_v is not None and to_v > now_v:
                    raises.append((h, now_v))
        if not unknown and not raises:
            return
        first_store = raises[0][1] if raises else None
        self.step("schema_change", store=first_store, target=to_v, unknown=unknown)
        if self.opts.wait_quiet_min is None and not self.opts.allow_schema_change:
            parts: list[str] = list(unknown)
            for h, was_v in raises:
                prefix = f"{h.home}: " if self.multi else ""
                parts.append(f"{prefix}the target commit raises the store schema from {was_v}"
                             f" to {to_v}")
            why = ("; ".join(parts) + ": it may raise the store schema" if unknown and not raises
                   else "; ".join(parts))
            raise Failed("schema", f"{why}: hooks of sessions working through the outage would"
                         " migrate it, and a failed upgrade could not roll back. Run it with"
                         " --wait-quiet MINUTES (no session acting) or --allow-schema-change")

    def check_cgroups(self, names: Sequence[str]) -> list[dict[str, Any]]:
        """The `claude` processes inside a systemd unit about to stop: refused unless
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
        """Make the staged build live: flip `cluster_bin` with one atomic rename when it is a
        symlink, otherwise `uv tool install --force` with `upgrade.swap` present in every home."""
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
        with ExitStack() as stack:
            for h in self.homes:
                stack.enter_context(swap_marker(h.home))
            code, _, err = self.call(["uv", "tool", "install", "--force", spec],
                                     timeout=INSTALL_TIMEOUT_S)
        if code != 0:
            raise Failed("install", f"uv tool install exited {code}: {err.strip()[-300:]}")
        self.install = "done"
        self.step("installed", spec=spec)

    def check_commit(self, sha: str) -> dict[str, Any]:
        found = self.doctor_for(self.primary, with_vendors=False)
        have = found.get("commit") or ""
        if not (have and have.startswith(sha)):
            raise Failed("version", f"installed commit is {have or 'unknown'}, not {sha}")
        self.step("version", commit=have, version=found.get("version"))
        return found

    def _new_python(self) -> str:
        """Python interpreter of the newly installed cluster package."""
        try:
            cand = Path(os.path.realpath(self.cluster_bin)).parent / "python"
            if cand.is_file():
                return str(cand)
        except OSError:
            pass
        if self.staged_dir is not None:
            return str(self.staged_dir / "tools" / TOOL_NAME / "bin" / "python")
        return str(Path(self.cluster_bin).parent / "python")

    def _run_one_selftest(self, h: HomeState, vendor: str, *,
                          subcluster: bool = False) -> None:
        py = self._new_python()
        if vendor == "agy":
            argv = [py, "-I", "-m", "cluster.vendors.agy_selftest",
                    *(["--subcluster"] if subcluster else [])]
        else:
            argv = [py, "-I", "-m", "cluster.vendors.codex_selftest"]
        rc, out, err = self.call_in_home(
            h.home, argv, timeout=SELFTEST_TIMEOUT_S, force_env=True)
        payload = _parse_last_json(out)
        label = f"{vendor} subcluster" if subcluster else vendor
        if vendor == "agy":
            # `agy_selftest` exits 0 even on failure/pending: require `status == "passed"`!
            status = payload.get("status") if isinstance(payload, dict) else None
            detail = (payload.get("detail") if isinstance(payload, dict) else None) or (
                err.strip() or out.strip())[:300]
            passed = rc == 0 and status == "passed"
            rec: dict[str, Any] = {
                "vendor": vendor, "subcluster": subcluster, "passed": passed,
                "status": status, "version": payload.get("version") if payload else None,
                "detail": detail,
            }
            h.selftests.append(rec)
            self.step("selftest", home=str(h.home), vendor=vendor,
                      **({"subcluster": True} if subcluster else {}),
                      status=status or f"exit:{rc}")
            if not passed:
                raise Failed("selftest", f"{h.home}: {label} self-test did not pass"
                             f" (exit {rc}, status={status!r}): {detail}")
            return
        passed = rc == 0 and isinstance(payload, dict) and payload.get("passed") is True
        detail = (payload.get("detail") if isinstance(payload, dict) else None) or (
            err.strip() or out.strip())[:300]
        rec = {
            "vendor": vendor, "passed": passed,
            "version": payload.get("version") if payload else None,
            "detail": detail,
        }
        h.selftests.append(rec)
        self.step("selftest", home=str(h.home), vendor=vendor, passed=passed)
        if not passed:
            raise Failed("selftest", f"{h.home}: {label} self-test failed"
                         f" (exit {rc}): {detail}")

    def run_vendor_selftests(self) -> None:
        """Before supervisors start (so no vendor order can resume yet), ensure every home has
        a passing self-test verdict for the new install for each installed vendor CLI (`agy`,
        `codex`). Any failed or inconclusive self-test fails the upgrade and triggers rollback."""
        for h in self.homes:
            doc = self.doctor_for(h, with_vendors=True)
            vendors_list = doc.get("vendors")
            if not isinstance(vendors_list, list):
                continue
            for v in vendors_list:
                if not isinstance(v, Mapping):
                    continue
                name = v.get("name")
                if name not in ("agy", "codex"):
                    continue
                if not (v.get("available") and v.get("found") and v.get("version")):
                    continue
                if name == "agy":
                    if v.get("selftest") != "passed":
                        self._run_one_selftest(h, "agy", subcluster=False)
                    sub_verdict = v.get("selftest_subcluster")
                    need_sub = (
                        sub_verdict != "passed"
                        and (_has_subcluster_verdicts(h.home)
                             or sub_verdict not in (None, "not run"))
                    )
                    if need_sub:
                        self._run_one_selftest(h, "agy", subcluster=True)
                elif name == "codex":
                    if v.get("selftest") != "passed":
                        self._run_one_selftest(h, "codex")

    # -- the flow

    def _all_busy(self) -> list[dict[str, Any]]:
        now = self.runner.now()
        out: list[dict[str, Any]] = []
        for h in self.homes:
            out.extend(busy_sessions(h.home, now))
        return out

    def wait_quiet_all(self, deadline: float) -> None:
        assert self.opts.wait_quiet_min is not None
        while True:
            busy = self._all_busy()
            if not busy:
                self.step("quiet")
                return
            if self.runner.now() >= deadline:
                raise Failed("quiet", f"{len(busy)} session(s) still acting after"
                             f" {self.opts.wait_quiet_min:g} min: "
                             + ", ".join(f"{b['role']} {b['session_id']}" for b in busy[:5]))
            self.runner.sleep(self.opts.poll_s)

    def _preflight_homes(self, report: dict[str, Any]) -> tuple[str, str, bool]:
        """Preflight EVERY home before stopping anything. Returns `(url, sha, restart_only)`."""
        blockers = [b for h in self.homes for b in h.blockers]
        if blockers:
            raise Failed("preflight", "; ".join(blockers))

        total_orders = 0
        for h in self.homes:
            h.before_doctor = self.doctor_for(h, with_vendors=False)
            h.before_orders = order_states(h.home)
            h.before_stalls = _stall_ids(h.before_doctor)
            total_orders += len(h.before_orders)
        report["before"] = {
            "problems": self.primary.before_doctor.get("problems", []),
            "orders": self.primary.before_orders,
        }
        self.step("recorded", orders=total_orders)

        url = self.opts.repo or self.url
        if url is None:
            raise Failed("source", "the installed package records no repository: pass --repo")
        sha = self.resolve(url)
        report["to"] = sha
        if self.commit is None:
            raise Failed("source", "the installed package records no commit (not a `uv tool"
                         " install git+...`): there would be nothing to roll back to")

        restart_only = self.commit.startswith(sha)
        for h in self.homes:
            for kind in ("client", "supervisor", "ui"):
                spec = h.specs.get(kind)
                if spec is None:
                    continue
                mgr = self._mgr(spec.manager)
                is_up = mgr.is_active(spec)
                h.was_active[spec.name] = is_up
                if isinstance(mgr, services.LaunchdManager) and is_up:
                    plist = mgr.resolve_plist(spec)
                    if plist is None:
                        raise Failed(
                            "preflight",
                            f"{h.home}: launchd {spec.kind} ({spec.name}) has no readable"
                            " LaunchAgent plist",
                        )
                    if plist != spec.plist:
                        h.specs[kind] = services.ServiceSpec(
                            kind=spec.kind, name=spec.name, manager=spec.manager,
                            plist=plist, owned=spec.owned, installer=spec.installer,
                        )
            h.ui_spec = h.specs.get("ui")
            h.stopping = [
                h.specs[k] for k in ("client", "supervisor")
                if k in h.specs and h.was_active.get(h.specs[k].name)
            ]
            h.restart_ui = bool(h.ui_spec is not None and h.was_active.get(h.ui_spec.name))
            h.before_holders = self.list_holders_fn(h.home)

        report["units"] = dict(self.primary.was_active)

        if restart_only:
            any_work = False
            restarting_names: list[str] = []
            for h in self.homes:
                doc_procs = h.before_doctor.get("processes") or []
                stale_kinds = {p.get("kind") for p in doc_procs if p.get("stale")}
                h.stopping = [s for s in h.stopping if s.kind in stale_kinds]
                h.restart_ui = bool(
                    h.restart_ui and h.ui_spec is not None and "ui" in stale_kinds)
                ui_active = bool(h.ui_spec is not None and h.was_active.get(h.ui_spec.name))
                for p in doc_procs:
                    if p.get("stale") and p.get("kind") == "ui" and not ui_active:
                        note = (f"a `cluster ui` run by hand (pid {p.get('pid')}) runs"
                                " an older commit: restart it")
                        h.hand_uis.append({"pid": p.get("pid"), "commit": p.get("commit")})
                        h.notes.append(note)
                        self.notes.append(note)
                h.has_stale_holders = any(
                    p.get("stale") and p.get("kind") in holders.HOLDER_KINDS
                    for p in doc_procs
                ) or any(
                    procs.stale(lh, self.version, self.commit) for lh in h.before_holders
                )
                if h.stopping or h.restart_ui or h.has_stale_holders:
                    any_work = True
                    restarting_names.extend(s.name for s in h.stopping)
                    if h.restart_ui and h.ui_spec is not None:
                        restarting_names.append(h.ui_spec.name)
                    if h.has_stale_holders:
                        restarting_names.append(f"{h.home}:holders")
            if not any_work:
                self.notes.append(f"{sha} is installed already: nothing to do")
                return url, sha, restart_only
            self.notes.append(f"{sha} is installed already; restarting what runs an older"
                              f" commit: {', '.join(restarting_names)}")

        for h in self.homes:
            sup_spec = h.specs.get("supervisor")
            if sup_spec is not None and not h.was_active.get(sup_spec.name):
                note = f"{sup_spec.name} is not active: not stopped or started"
                h.notes.append(note)
                self.notes.append(note)
            h.starting = list(reversed(h.stopping))

        systemd_targets = [
            spec.name
            for h in self.homes
            for spec in (*h.stopping, *([h.ui_spec] if h.restart_ui and h.ui_spec else []))
            if spec.manager == "systemd"
        ]
        report["claude_in_units"] = (
            self.check_cgroups(systemd_targets) if systemd_targets else []
        )
        return url, sha, restart_only

    def _build_dry_run(self, url: str, sha: str, restart_only: bool,
                       report: dict[str, Any]) -> dict[str, Any]:
        # information only: the upgrade does not wait for them (`--wait-quiet` does)
        report["busy"] = self._all_busy()
        plan: list[str] = []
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
        for h in self.homes:
            for spec in h.stopping:
                mgr = self._mgr(spec.manager)
                if restart_only and spec.manager == "launchd" and not h.has_stale_holders:
                    continue
                plan.append(mgr.stop_command(spec))
        for h in self.homes:
            if h.before_holders and (not restart_only or h.has_stale_holders):
                plan.append(f"stop {len(h.before_holders)} vendor holder(s) in {h.home}")
        if not restart_only and _link_target(self.cluster_bin) is not None:
            plan.append(f"ln -sfn {where}/tools/{TOOL_NAME}/bin/cluster {self.cluster_bin}"
                        "  (one rename)")
        elif not restart_only:
            plan.append(f"uv tool install --force git+{url}@{sha}")
        for h in self.homes:
            for spec in h.starting:
                mgr = self._mgr(spec.manager)
                if restart_only and spec.manager == "launchd" and not h.has_stale_holders:
                    plan.append(mgr.restart_command(spec))
                else:
                    plan.append(mgr.start_command(spec))
            if h.restart_ui and h.ui_spec is not None:
                plan.append(self._mgr(h.ui_spec.manager).restart_command(h.ui_spec))
        report["plan"] = plan
        report["homes"] = {str(h.home): h.summary() for h in self.homes}
        report["ok"] = True
        return report

    def run(self) -> dict[str, Any]:
        report: dict[str, Any] = {"ok": False, "contract": CONTRACT, "backup": None,
                                  "dry_run": self.opts.dry_run, "from": self.commit,
                                  "to": None, "steps": self.steps, "notes": self.notes,
                                  "rolled_back": False, "down": [], "homes": {}}
        url, sha, restart_only = self._preflight_homes(report)
        if restart_only and not any(
                h.stopping or h.restart_ui or h.has_stale_holders for h in self.homes):
            report["homes"] = {str(h.home): h.summary() for h in self.homes}
            report["ok"] = True
            return report
        if self.opts.dry_run:
            return self._build_dry_run(url, sha, restart_only, report)

        with _signals_raise():
            try:
                self._window(url, sha, restart_only, report)
            except Interrupted as exc:
                report["interrupted"] = str(exc)
                report["failed"] = {"step": "interrupted", "detail": f"{exc} received"}
                self._recover(report, url, rollback=self.install in ("in_flight", "done"))
                self.drop_stage()
                report["homes"] = {str(h.home): h.summary() for h in self.homes}
                return report
            except Failed as exc:
                report["failed"] = {"step": exc.step, "detail": exc.detail}
                rollback = self.install in ("in_flight", "done") or (
                    self.install == "verified" and exc.step in ("start", "verify", "selftest"))
                self._recover(report, url, rollback=rollback)
                self.drop_stage()
                report["homes"] = {str(h.home): h.summary() for h in self.homes}
                return report
            except Exception as exc:  # noqa: BLE001 - whatever it is, the units come back
                traceback.print_exc()
                report["failed"] = {"step": "internal",
                                    "detail": f"{type(exc).__name__}: {str(exc)[:300]}"}
                self._recover(report, url, rollback=self.install in ("in_flight", "done"))
                self.drop_stage()
                report["homes"] = {str(h.home): h.summary() for h in self.homes}
                return report
            finally:
                sup_spec = self.primary.specs.get("supervisor")
                sup_name = sup_spec.name if sup_spec is not None else self.opts.supervisor_unit
                report["outage_s"] = (
                    self.outage_s if self.outage_s is not None
                    else self.primary.outage.get(sup_name)
                )
                merged_outage: dict[str, float] = {}
                for h in self.homes:
                    merged_outage.update(h.outage)
                report["outage"] = merged_outage
        report["after"] = {
            "orders": self.primary.after_orders,
            "changed": self.primary.changed_orders,
        }
        report["homes"] = {str(h.home): h.summary() for h in self.homes}
        report["ok"] = True
        return report

    def _window(self, url: str, sha: str, restart_only: bool, report: dict[str, Any]) -> None:
        """From the stage to the verified start across every home; raises on any failure
        (the caller recovers: a failed stage has stopped nothing)."""
        if not restart_only:
            sha = self.stage(url, sha)
            report["to"] = sha
            self.check_schema_all()
        quiet = self.opts.wait_quiet_min
        deadline = self.runner.now() + (quiet or 0.0) * 60.0
        while True:
            if quiet is not None:
                self.wait_quiet_all(deadline)
            now = self.runner.now()
            all_working: list[dict[str, Any]] = []
            stopping_names: list[str] = []
            for h in self.homes:
                h.working_at_stop = busy_sessions(h.home, now)
                all_working.extend(h.working_at_stop)
                h.kickstart_only = []
                for spec in h.stopping:
                    if (restart_only and quiet is None and spec.manager == "launchd"
                            and not h.has_stale_holders):
                        h.kickstart_only.append(spec)
                    else:
                        stopping_names.append(spec.name)
            report["working_at_stop"] = all_working
            if stopping_names or not restart_only:
                self.step("stopping", units=stopping_names,
                          working=[w["session_id"] for w in all_working])
            for h in self.homes:
                for spec in h.stopping:
                    if spec not in h.kickstart_only:
                        self._stop_service(h, spec)
            if quiet is None:
                break  # sessions work on through the outage: nothing to re-check
            busy = self._all_busy()
            if not busy:
                break
            self.step("busy_after_stop", sessions=[b["session_id"] for b in busy])
            down = self.bring_back_all()
            if down:
                raise Failed("start", "; ".join(f"{d['unit']}: {d['why']}" for d in down))
            if self.runner.now() >= deadline:
                raise Failed("quiet", "sessions became active while the loops were stopped,"
                             " and the wait ran out")
            self.runner.sleep(self.opts.poll_s)

        # Supervisors are stopped across all homes: gracefully stop every live vendor holder
        for h in self.homes:
            if restart_only and not h.has_stale_holders:
                continue
            res = self.stop_holders_fn(h.home, self.opts.holder_wait_s)
            stopped_list = list(res.get("stopped") or [])
            remaining_list = list(res.get("remaining") or [])
            if stopped_list:
                h.holders_stopped = stopped_list
                self.step("holders_stopped", home=str(h.home), count=len(stopped_list),
                          pids=[x.get("pid") for x in stopped_list])
            if remaining_list:
                detail = "; ".join(
                    f"{x.get('kind')} pid {x.get('pid')} ({x.get('reason', 'still running')})"
                    for x in remaining_list
                )
                raise Failed("holders", f"{h.home}: {len(remaining_list)} vendor holder(s)"
                             f" failed to stop: {detail}")

        if not restart_only:
            # Before the binary switch: back up every home's store while it is at schema_before
            backup_name = f"store-before-upgrade-{(self.commit or 'unknown')[:12]}.db"
            for h in self.homes:
                h.schema_before = store_version(h.home)
                h.backup = backup_store(h.home, backup_name)
                if h.backup is not None:
                    extra = {"home": str(h.home)} if self.multi else {}
                    self.step("backed_up", path=str(h.backup), schema=h.schema_before, **extra)
            self.schema_before = self.primary.schema_before
            self.backup = self.primary.backup

            self.install_commit(url, sha)
            self.check_commit(sha)
            self.note_protocol(report)
            # While supervisors are STILL STOPPED, run missing vendor self-tests on the new build
            self.run_vendor_selftests()
            self.install = "verified"

        started_at = self.runner.now()
        for h in self.homes:
            for spec in h.starting:
                if spec in h.kickstart_only:
                    self._restart_service(h, spec)
                else:
                    self._start_service(h, spec)
                h.started.append(spec.name)
            if h.restart_ui and h.ui_spec is not None:
                self._restart_service(h, h.ui_spec)
                h.started.append(h.ui_spec.name)

        self.verify_all(started_at)

    def verify_all(self, started_at: float) -> None:
        """Verify EVERY home after starting services."""
        deadline = self.runner.now() + self.opts.settle_s
        docs: dict[str, dict[str, Any]] = {}
        ticks: dict[str, float | None] = {}

        # Wait for every started supervisor across all homes to tick within `settle_s`
        pending = list(self.homes)
        while pending:
            still_waiting: list[HomeState] = []
            for h in pending:
                found = self.doctor_for(h, with_vendors=False)
                docs[str(h.home)] = found
                tick = (found.get("supervisor") or {}).get("last_tick")
                ticks[str(h.home)] = float(tick) if tick is not None else None
                sup_spec = h.specs.get("supervisor")
                sup_started = sup_spec is not None and sup_spec.name in h.started
                if not sup_started or (tick is not None and float(tick) >= started_at):
                    continue
                still_waiting.append(h)
            if not still_waiting:
                break
            if self.runner.now() >= deadline:
                names = ", ".join(str(h.home) for h in still_waiting)
                prefix = f"{names}: " if self.multi else ""
                raise Failed("verify", f"{prefix}the supervisor did not tick within"
                             f" {int(self.opts.settle_s)} s of its start")
            self.runner.sleep(self.opts.poll_s)
            pending = still_waiting

        outages: list[float] = []
        for h in self.homes:
            found = docs[str(h.home)]
            tick = ticks[str(h.home)]
            prefix = f"{h.home}: " if self.multi else ""

            if (found.get("db_exists", True)
                    and found.get("schema_version") != found.get("schema_expected")):
                raise Failed("verify", f"{prefix}store schema {found.get('schema_version')},"
                             f" the new code runs {found.get('schema_expected')}")
            missing = (found.get("indexes") or {}).get("missing")
            if missing:
                raise Failed("verify", f"{prefix}missing indexes: {', '.join(missing)}")
            if found.get("schema_too_new"):
                raise Failed("verify", f"{prefix}schema_too_new detected after upgrade")

            mine: dict[int, str] = {}
            for spec in (*h.starting, *([h.ui_spec] if h.restart_ui and h.ui_spec else [])):
                if spec.name not in h.started:
                    continue
                mgr = self._mgr(spec.manager)
                if not mgr.is_active(spec):
                    raise Failed("verify", f"{prefix}{spec.name} is not active after its start")
                pid = mgr.main_pid(spec)
                if pid is not None:
                    mine[pid] = spec.name

            target_commit = found.get("commit")
            target_ver = str(found.get("version") or self.version)
            seen_proc_pids: set[int] = set()
            for p in found.get("processes") or []:
                if p.get("pid") is not None:
                    seen_proc_pids.add(int(p["pid"]))
                if not p.get("stale"):
                    continue
                pid = p.get("pid")
                kind = p.get("kind")
                if pid in mine:
                    raise Failed("verify", f"{prefix}{mine[pid]} (pid {pid}) still runs"
                                 f" {p.get('commit') or p.get('version')}")
                if kind in ("supervisor", "client", *holders.HOLDER_KINDS):
                    raise Failed("verify", f"{prefix}stale {kind} (pid {pid}) still runs"
                                 f" {p.get('commit') or p.get('version')}")
                note = (f"a `cluster {kind}` (pid {pid}), not started by this upgrade,"
                        " runs an older commit: restart it")
                if kind == "ui":
                    h.hand_uis.append({"pid": pid, "commit": p.get("commit"),
                                       "version": p.get("version")})
                h.notes.append(note)
                self.notes.append(note)

            # Direct holder check catches any live holder not surfaced by a mocked doctor
            for lh in self.list_holders_fn(h.home):
                lpid = lh.get("pid")
                if lpid is not None and int(lpid) in seen_proc_pids:
                    continue
                if procs.stale(lh, target_ver, target_commit):
                    raise Failed("verify", f"{prefix}stale {lh.get('kind')} (pid {lpid}) still"
                                 f" runs {lh.get('commit') or lh.get('version')}")

            after = order_states(h.home)
            changed, worse = compare(h.before_orders, after)
            if worse:
                raise Failed("verify", f"{prefix}orders newly failed or paused since the upgrade"
                             " began: " + ", ".join(
                                 f"{w['order_id']} ({w['after']['state']},"
                                 f" {w['after']['paused']})" for w in worse))

            after_stalls = [
                s for s in (found.get("stalls") or [])
                if isinstance(s, Mapping) and isinstance(s.get("order_id"), str)
                and s["order_id"] not in h.before_stalls
            ]
            if after_stalls:
                raise Failed("verify", f"{prefix}orders newly stalled since the upgrade began: "
                             + ", ".join(
                                 f"{s['order_id']} ({s.get('detail', 'stalled')})"
                                 for s in after_stalls))

            h.after_orders = after
            h.changed_orders = changed
            h.verified = True
            if tick is not None and self.first_down is not None:
                h.outage_s = round(float(tick) - self.first_down, 3)
                outages.append(h.outage_s)

        if outages:
            self.outage_s = max(outages)
        primary_tick = ticks.get(str(self.primary.home))
        self.step("verified", supervisor_tick=primary_tick)
        if self.flipped_from is not None or self.staged_dir is not None:
            self.cleanup()

    def _refuse_rollback(self, report: dict[str, Any], url: str,
                         moved: Sequence[tuple[HomeState, int, int]]) -> None:
        """At least one store moved to a schema the previous code refuses without permission
        to restore: no rollback. The new code stays installed; its services stay running."""
        if len(moved) == 1 and not self.multi:
            h0, was, now = moved[0]
            detail = (f"the store moved from schema {was} to {now} under the new code, and the"
                      f" previous commit refuses it (schema_too_new): rollback refused, the new"
                      f" code stays installed and running")
        else:
            desc = ", ".join(f"{h.home} ({was}->{now})" for h, was, now in moved)
            detail = (f"store schema moved under the new code ({desc}), and the previous commit"
                      " refuses it (schema_too_new): rollback refused, the new code stays"
                      " installed and running")
        report["rolled_back"] = False
        report["rollback"] = {
            "ok": False, "to": self.commit, "refused": "schema_moved",
            "detail": detail,
            "backup": str(self.backup) if self.backup else None,
            "moved": [{"home": str(h.home), "was": was, "now": now,
                       "backup": str(h.backup) if h.backup else None}
                      for h, was, now in moved],
        }
        self.notes.append(f"ROLLBACK REFUSED: {detail}")
        for h, _was, _now in moved:
            if h.backup is None:
                continue
            db_file = home.db_path(h.home)
            stop_cmds: list[str] = []
            start_cmds: list[str] = []
            if h.starting:
                if all(s.manager == "systemd" for s in h.starting):
                    names = [s.name for s in h.starting]
                    stop_cmds.append(f"systemctl --user stop {' '.join(reversed(names))}")
                    start_cmds.append(f"systemctl --user start {' '.join(names)}")
                else:
                    for s in reversed(h.starting):
                        stop_cmds.append(self._mgr(s.manager).stop_command(s))
                    for s in h.starting:
                        start_cmds.append(self._mgr(s.manager).start_command(s))
            steps = [*stop_cmds, f"cp {h.backup} {db_file}",
                     f"uv tool install --force git+{url}@{self.commit}", *start_cmds]
            prefix = f"[{h.home}] " if self.multi else ""
            note = (f"{prefix}to go back by hand (what the new code did since its start is"
                    " not in the copy: check its sessions and PRs first): "
                    + " && ".join(s for s in steps if s))
            h.notes.append(note)
            self.notes.append(note)

    def _recover(self, report: dict[str, Any], url: str, *, rollback: bool) -> None:
        """Every way out of the stopped window: a working commit installed (the previous one
        when the new one is not known good), any migrated stores restored when permitted, then
        every service the upgrade stopped started again. Signals are ignored meanwhile; never
        raises."""
        with _signals_ignored():
            out: dict[str, Any] = {"ok": True, "to": self.commit} if rollback else {}
            broken = False
            moved: list[tuple[HomeState, int, int]] = []
            if rollback:
                for h in self.homes:
                    try:
                        now_v = store_version(h.home)
                    except sqlite3.Error:
                        now_v = None
                    if (h.schema_before is not None and now_v is not None
                            and now_v > h.schema_before):
                        moved.append((h, h.schema_before, now_v))

            restore_homes: list[HomeState] = []
            if rollback and moved:
                permitted = self.opts.allow_schema_change or self.opts.wait_quiet_min is not None
                if permitted and all(h.backup is not None for h, _, _ in moved):
                    restore_homes = [h for h, _, _ in moved]
                else:
                    self._refuse_rollback(report, url, moved)
                    rollback = False

            if rollback:
                try:
                    any_started = False
                    for h in self.homes:
                        for spec in [s for s in reversed(h.starting) if s.name in h.started]:
                            any_started = True
                            if self._mgr(spec.manager).is_active(spec):
                                try:
                                    self._stop_service(h, spec)
                                except Failed as exc:  # still exiting: `bring_back_all` waits
                                    self.notes.append(f"rollback: {exc.detail}")
                    if any_started:
                        for h in self.homes:
                            self.stop_holders_fn(h.home, self.opts.holder_wait_s)
                    if self.commit is None:
                        raise Failed("rollback", "no previous commit recorded")
                    if self.flipped_from is not None:
                        try:  # one rename back: no network, nothing to build
                            self.flip(self.flipped_from)
                        except OSError as exc:
                            raise Failed("install", f"switching back: {exc}") from exc
                    else:
                        self.install_commit(url, self.commit)
                    # After the previous code is live: restore migrated stores so no hook on
                    # the new code can re-migrate them.
                    restored_map: dict[str, str] = {}
                    for h in restore_homes:
                        assert h.backup is not None
                        try:
                            restore_store(h.home, h.backup)
                        except sqlite3.Error as exc:
                            raise Failed("rollback", f"restoring {h.backup}: {exc}") from exc
                        h.restored = h.backup
                        restored_map[str(h.home)] = str(h.backup)
                        extra = {"home": str(h.home)} if self.multi else {}
                        self.step("restored", path=str(h.backup), schema=h.schema_before, **extra)
                        note = (f"the store was restored from {h.backup} (schema"
                                f" {h.schema_before}): what the new code wrote since its start"
                                " is not in it")
                        h.notes.append(note)
                        self.notes.append(note)
                    self.check_commit(self.commit)
                    self.note_protocol(report)
                    if restored_map:
                        if self.primary.restored is not None:
                            out["restored"] = str(self.primary.restored)
                        if self.multi:
                            out["restored_homes"] = restored_map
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
                spec_str = f"git+{url}@{self.commit}"
                again = (f"ln -sfn {self.flipped_from} {self.cluster_bin}"
                         if self.flipped_from is not None
                         else f"uv tool install --force {spec_str}")
                down: list[dict[str, str]] = []
                for h in self.homes:
                    for s in h.starting:
                        if s.name in h.owed:
                            start_cmd = self._mgr(s.manager).start_command(s)
                            entry: dict[str, str] = {
                                "unit": s.name,
                                "why": "no working install: not started on it",
                                "command": f"{again} && {start_cmd}",
                            }
                            if self.multi:
                                entry["home"] = str(h.home)
                            down.append(entry)
            else:
                down = self.bring_back_all()
                if rollback:
                    for h in self.homes:
                        if h.restart_ui and h.ui_spec is not None and h.ui_spec.name in h.started:
                            try:
                                self._restart_service(h, h.ui_spec)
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
                " and restart its services at once across every home (sessions work on); rolled"
                " back on a failure")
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


def upgrade(
    opts: Options,
    runner: Runner | None = None,
    *,
    cluster_bin: str | None = None,
    root: Path | None = None,
    version: tuple[str, str | None] | None = None,
    url: str | None = None,
    registry_path: Path | str | None = None,
    proc_root: Path | str | None = None,
    ps_runner: services.Runner | services.RunCallable | None = None,
    launch_agents_dir: Path | str | None = None,
    uid: int | None = None,
    stop_holders: StopHoldersFn | None = None,
    list_holders: ListHoldersFn | None = None,
) -> dict[str, Any]:
    ver, commit = installed() if version is None else version
    base = root or home.cluster_home()
    rnr = runner or SystemRunner()
    bin_path = cluster_bin or resolve_cluster_bin(None)

    eff_proc_root = proc_root
    eff_ps_runner = ps_runner
    if eff_proc_root is None and eff_ps_runner is None:
        if (isinstance(rnr, _SYSTEM_RUNNER_TYPE) and not sys.platform.startswith("linux")
                and units.PROC_ROOT == Path("/proc")):
            eff_ps_runner = rnr
        else:
            eff_proc_root = units.PROC_ROOT

    discovered = services.discover_homes(
        bin_path, base,
        registry_path=registry_path,
        proc_root=eff_proc_root,
        ps_runner=eff_ps_runner,
        launch_agents_dir=launch_agents_dir,
    )
    skipped_notes: list[str] = []
    active_discovered: list[services.DiscoveredHome] = []
    for d in discovered:
        if not d.primary and not d.home.exists() and not d.processes and not d.blockers:
            skipped_notes.append(f"skipped missing registered home {d.home}")
            continue
        active_discovered.append(d)

    home_states = _build_home_states(active_discovered, opts, rnr)
    locks: list[IO[str]] = []
    if not opts.dry_run:
        locks = acquire_locks([h.home for h in home_states])  # Locked: `upgrade_running`
    try:
        u = Upgrade(
            opts=opts,
            runner=rnr,
            cluster_bin=bin_path,
            root=base,
            version=ver,
            commit=commit,
            url=source_url() if url is None else url,
            homes=home_states,
            uid=uid,
            launch_agents_dir=launch_agents_dir,
            stop_holders_fn=stop_holders or _default_stop_holders,
            list_holders_fn=list_holders or _default_list_holders,
            notes=list(skipped_notes),
        )
        try:
            report = u.run()
        except Failed as exc:  # before anything was stopped
            u.drop_stage()
            return {"ok": False, "error": "upgrade_failed", "contract": CONTRACT,
                    "failed": {"step": exc.step, "detail": exc.detail}, "steps": u.steps,
                    "notes": u.notes, "rolled_back": False, "down": [],
                    "homes": {str(h.home): h.summary() for h in u.homes}}
        report["backup"] = str(u.backup) if u.backup is not None else None
        if not report["ok"]:
            report["error"] = "upgrade_failed"
        return report
    finally:
        for lk in reversed(locks):
            lk.close()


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
    homes_map = r.get("homes") or {}
    if isinstance(homes_map, Mapping) and (
        len(homes_map) > 1
        or any(
            h.get("holders_stopped") or h.get("selftests") or h.get("hand_uis")
            for h in homes_map.values() if isinstance(h, Mapping)
        )
    ):
        for hpath, hinfo in homes_map.items():
            if not isinstance(hinfo, Mapping):
                continue
            mgr = hinfo.get("manager") or "none"
            inst = hinfo.get("installer") or "cluster"
            status = "verified" if hinfo.get("verified") else "not verified"
            parts = [f"manager={mgr}", f"installer={inst}", status]
            if hinfo.get("holders_stopped"):
                parts.append(f"holders_stopped={len(hinfo['holders_stopped'])}")
            if hinfo.get("selftests"):
                st_str = ",".join(
                    f"{st.get('vendor')}{'-sub' if st.get('subcluster') else ''}:"
                    f"{'pass' if st.get('passed') else 'fail'}"
                    for st in hinfo["selftests"]
                )
                parts.append(f"selftests={st_str}")
            if hinfo.get("hand_uis"):
                pids = ",".join(str(u.get("pid")) for u in hinfo["hand_uis"])
                parts.append(f"hand_ui_pids={pids}")
            if hinfo.get("backup"):
                parts.append(f"backup={hinfo['backup']}")
            lines.append(f"  home {hpath}: {', '.join(parts)}")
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
