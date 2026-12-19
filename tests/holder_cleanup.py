"""Safe force-kill fallback and session-scoped sweep for codex and agy test holders."""

import contextlib
import os
import signal
import subprocess
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from homeguard import REAL_CLUSTER_HOME, REAL_HOME

from cluster import procs
from cluster.vendors import agy, holder

_PRUNE_WALK_DIRS = frozenset({
    ".git", "__pycache__", "node_modules", "fake-proc", "fake-gh", "fake-claude",
    "claude-config", "gh-config", "home", "gemini", "transcripts", "selftest", "catalog",
})


def _pid_args(pid: int) -> str | None:
    """Read `ps -o args=` for `pid` (None if missing or `ps` fails)."""
    try:
        p = subprocess.run(["ps", "-o", "args=", "-p", str(pid)], capture_output=True,
                           text=True, timeout=5, env={"PATH": "/bin:/usr/bin", "LC_ALL": "C"})
    except (OSError, subprocess.SubprocessError):
        return None
    return p.stdout.strip() or None


def verify_holder_pid(pid: Any, d: Path, state: Mapping[str, Any]) -> bool:
    """True only when `pid` is a safe, live process proven to belong to session dir `d`.

    Verifies `pid > 1`, `pid != os.getpid()`, `procs.alive(pid)`, and either:
    - `state['pid_started']` matches `holder.start_time(pid)` (start-time check), OR
    - when `pid_started` is absent, `ps -o args=` names `d` (or its resolved path).
    """
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 1 or pid == os.getpid():
        return False
    if not procs.alive(pid):
        return False
    recorded_started = state.get("pid_started")
    if isinstance(recorded_started, str) and recorded_started:
        current_started = holder.start_time(pid)
        return current_started is not None and current_started == recorded_started
    cmdline = _pid_args(pid)
    if not cmdline:
        return False
    raw = str(d)
    real = os.path.realpath(raw)
    return raw in cmdline or real in cmdline


def force_kill_holder(d: Path, vendor: str, *, term_grace: float = 2.0,
                      kill_grace: float = 2.0) -> bool:
    """Safely force-kill a leftover holder in `d` (SIGTERM then SIGKILL after verifying PID
    identity) and reap its recorded child process groups. Returns True when neither the holder
    nor its recorded children remain."""
    alive_fn = agy.alive if vendor == "agy" else holder.alive
    reap_fn = agy.reap_agy if vendor == "agy" else holder.reap_child
    state = holder.read_json(d / "state.json")
    pid = state.get("pid")

    if verify_holder_pid(pid, d, state):
        assert isinstance(pid, int)
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGTERM)
        deadline = time.monotonic() + max(term_grace, 0.0)
        while (alive_fn(d) or procs.alive(pid)) and time.monotonic() < deadline:
            time.sleep(0.05)
        if (alive_fn(d) or procs.alive(pid)) and verify_holder_pid(pid, d, state):
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGKILL)
            deadline = time.monotonic() + max(kill_grace, 0.0)
            while (alive_fn(d) or procs.alive(pid)) and time.monotonic() < deadline:
                time.sleep(0.05)

    reaped = bool(reap_fn(d))
    return not alive_fn(d) and reaped


def _session_dirs(root: Path) -> list[Path]:
    if not root.is_dir():
        return []
    return [d for d in sorted(root.glob("k-*/s-*")) if d.is_dir() and not d.is_symlink()]


def _write_stop(dirs: Sequence[Path]) -> None:
    for d in dirs:
        if d.is_dir():
            with contextlib.suppress(OSError):
                (d / "stop").write_text("")


def teardown_holders(root: Path, vendor: str, fake: Any, *, grace: float,
                     kill_fake_first: bool) -> None:
    """Fixture teardown for `fake_agy` / `fake_codex`:
    1. Write `stop` and wait up to `grace` for all holders under `root` to exit.
    2. If any holder outlives `grace`, force-kill every leftover holder safely and reap its
       recorded child process groups.
    3. Always call `fake.kill_all()` (including on timeout), and reap any unstopped session
       dirs' recorded child process groups.
    4. Fail the assertion if any holder outlived its grace period.
    """
    alive_fn = agy.alive if vendor == "agy" else holder.alive
    reap_fn = agy.reap_agy if vendor == "agy" else holder.reap_child
    outlived: list[Path] = []
    try:
        dirs = _session_dirs(root)
        _write_stop(dirs)
        if kill_fake_first:
            fake.kill_all()
        deadline = time.monotonic() + max(grace, 0.0)
        while True:
            dirs = _session_dirs(root)
            live = [d for d in dirs if alive_fn(d)]
            if not live:
                break
            if time.monotonic() >= deadline:
                outlived = live
                break
            for d in live:
                if not (d / "stop").exists():
                    with contextlib.suppress(OSError):
                        (d / "stop").write_text("")
            time.sleep(0.05)

        if outlived:
            for d in outlived:
                force_kill_holder(d, vendor)

        for d in _session_dirs(root):
            if d in outlived:
                continue
            state = holder.read_json(d / "state.json")
            if state and state.get("status") != "stopped" and _has_recorded_child(vendor, state):
                with contextlib.suppress(Exception):
                    reap_fn(d)
    finally:
        with contextlib.suppress(Exception):
            fake.kill_all()

    if outlived:
        article = "an" if vendor == "agy" else "a"
        raise AssertionError(f"{article} {vendor} holder outlived its test")


def _is_safe_basetemp(basetemp: Path) -> bool:
    """True only when `basetemp` is an existing directory safely disjoint from REAL_CLUSTER_HOME."""
    try:
        if not basetemp.is_dir() or basetemp.is_symlink():
            return False
        resolved = basetemp.resolve()
    except OSError:
        return False
    if resolved in (Path("/"), REAL_HOME, REAL_CLUSTER_HOME):
        return False
    return not (
        resolved.is_relative_to(REAL_CLUSTER_HOME) or REAL_CLUSTER_HOME.is_relative_to(resolved)
    )


def _has_recorded_child(vendor: str, state: Mapping[str, Any]) -> bool:
    if vendor == "agy":
        return isinstance(state.get("agy_pgid"), int)
    return bool(
        isinstance(state.get("child_pgid"), int)
        or state.get("child_groups")
        or state.get("tool_mark")
        or state.get("tool_roots")
    )


def find_holder_dirs(basetemp: Path) -> list[tuple[str, Path]]:
    """Find `(vendor, session_dir)` pairs (`codex/...` and `agy/...`) under `basetemp`
    without following symlinks."""
    if not _is_safe_basetemp(basetemp):
        return []
    found: list[tuple[str, Path]] = []
    seen: set[tuple[str, str]] = set()
    for root_str, dirnames, _ in os.walk(basetemp, topdown=True, followlinks=False):
        root = Path(root_str)
        dirnames[:] = [
            name for name in dirnames
            if name not in _PRUNE_WALK_DIRS and not (root / name).is_symlink()
        ]
        for vendor in ("codex", "agy"):
            if vendor not in dirnames:
                continue
            vroot = root / vendor
            try:
                clusters = sorted(vroot.iterdir())
            except OSError:
                continue
            for cdir in clusters:
                if (cdir.is_symlink() or not cdir.is_dir()
                        or cdir.name in ("selftest", "catalog", "transcripts")):
                    continue
                try:
                    sessions = sorted(cdir.iterdir())
                except OSError:
                    continue
                for sdir in sessions:
                    if (sdir.is_symlink() or not sdir.is_dir()
                            or sdir.name == "transcripts"):
                        continue
                    if not (sdir.name.startswith("s-")
                            or (sdir / "lock").exists()
                            or (sdir / "state.json").exists()):
                        continue
                    key = (vendor, os.path.realpath(str(sdir)))
                    if key not in seen:
                        seen.add(key)
                        found.append((vendor, sdir))
    return found


def sweep_basetemp(basetemp: Path | None, *, grace: float = 5.0) -> list[tuple[str, Path]]:
    """Idempotent safety-net sweep of `basetemp`: stops or force-kills any live codex/agy
    holders and reaps their child process groups. Never creates `basetemp` and never touches
    anything outside `basetemp` or inside `REAL_CLUSTER_HOME`."""
    if basetemp is None or not _is_safe_basetemp(basetemp):
        return []
    entries = find_holder_dirs(basetemp)
    if not entries:
        return []

    live: list[tuple[str, Path]] = []
    unstopped: list[tuple[str, Path]] = []
    for vendor, d in entries:
        alive_fn = agy.alive if vendor == "agy" else holder.alive
        if alive_fn(d):
            live.append((vendor, d))
        else:
            state = holder.read_json(d / "state.json")
            if state and state.get("status") != "stopped" and _has_recorded_child(vendor, state):
                unstopped.append((vendor, d))

    if live:
        _write_stop([d for _, d in live])
        deadline = time.monotonic() + max(grace, 0.0)
        remaining = list(live)
        while remaining and time.monotonic() < deadline:
            remaining = [
                (v, d) for v, d in remaining
                if (agy.alive if v == "agy" else holder.alive)(d)
            ]
            if remaining:
                time.sleep(0.05)
        for vendor, d in remaining:
            with contextlib.suppress(Exception):
                force_kill_holder(d, vendor)
        rem_set = {d for _, d in remaining}
        for vendor, d in live:
            if d in rem_set:
                continue
            state = holder.read_json(d / "state.json")
            if state.get("status") != "stopped":
                reap_fn = agy.reap_agy if vendor == "agy" else holder.reap_child
                with contextlib.suppress(Exception):
                    reap_fn(d)

    for vendor, d in unstopped:
        reap_fn = agy.reap_agy if vendor == "agy" else holder.reap_child
        with contextlib.suppress(Exception):
            reap_fn(d)

    return [*live, *unstopped]
