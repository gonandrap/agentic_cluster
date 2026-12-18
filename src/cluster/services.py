# cluster hook protocol 1
"""Service-manager abstraction (systemd and launchd) and multi-home discovery (issue #147)

Provides a clean interface over `systemctl --user` (Linux) and `launchctl` in `gui/<uid>`
(macOS) driven through an injectable runner, plus live cluster process scanning and multi-home
discovery combining the per-user registry (`registry`) with live processes.

Wrapper-owned services (`owned=False`, such as `com.jarvis.cluster-node-supervisor` or custom
systemd units) are controlled strictly through their own label/unit and existing plist path;
this module never modifies, re-renders, or writes to any LaunchAgent plist or systemd unit.

Store-free on purpose.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from . import layout, registry, units

#: Systemd states considered running/in-flight (matching `upgrade._RUNNING`)
SYSTEMD_RUNNING_STATES = ("active", "activating", "deactivating", "reloading")
UNIT_POLL_S = 1.0
STOP_TIMEOUT_S = 240.0
ESCALATE_TIMEOUT_S = max(units.TIMEOUT_STOP_S.values()) + 120.0
AFTER_ESCALATE_S = 30.0
CALL_TIMEOUT_S = 120.0

#: Long-running cluster process kinds discovered by `scan_live_cluster_processes`
LIVE_KINDS = ("supervisor", "client", "ui", "agy-holder", "codex-holder")
#: Kinds that must have a known service manager to be restarted during an upgrade
MANAGED_REQUIRED_KINDS = ("supervisor", "client")

_LAUNCHD_PID = re.compile(r"^\s*pid\s*=\s*(\d+)\s*$", re.MULTILINE)
_LAUNCHD_STATE = re.compile(r"^\s*state\s*=\s*(.+?)\s*$", re.MULTILINE)
_LAUNCHD_PATH = re.compile(r"^\s*path\s*=\s*(.+?)\s*$", re.MULTILINE)
_PS_LINE = re.compile(r"^\s*(\d+)\s+(\d+)\s+(.+?)\s*$")
_ENV_TOKEN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_ENV_SPLIT = re.compile(r"\s+(?=[A-Za-z_][A-Za-z0-9_]*=)")
_PYTHON_BIN = re.compile(r"^python(\d+(\.\d+)*)?$")


RunCallable = Callable[[Sequence[str], float | None], tuple[int, str, str]]


class Runner(Protocol):
    """Same protocol as `upgrade.Runner`."""

    def run(self, argv: Sequence[str], timeout: float | None = None) -> tuple[int, str, str]:
        ...

    def sleep(self, seconds: float) -> None:
        ...

    def now(self) -> float:
        ...


def system_run(argv: Sequence[str], timeout: float | None = None) -> tuple[int, str, str]:
    """Run `argv` via `subprocess.run`, returning `(rc, stdout, stderr)` without raising."""
    try:
        proc = subprocess.run(list(argv), capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return 124, "", f"timed out after {int(timeout or 0)} s"
    except OSError as exc:
        return 127, "", str(exc)
    return proc.returncode, proc.stdout, proc.stderr


@dataclass(frozen=True)
class ServiceSpec:
    """Descriptor for one managed cluster service (`supervisor`, `client`, or `ui`)."""

    kind: str
    name: str
    manager: str  # "systemd" | "launchd"
    plist: str | None = None
    owned: bool = True
    installer: str = "cluster"


class ServiceError(RuntimeError):
    """Raised when a service-manager action (`stop`, `start`, `restart`) fails."""

    def __init__(self, spec: ServiceSpec, action: str, detail: str) -> None:
        super().__init__(detail)
        self.spec = spec
        self.action = action
        self.detail = detail


class _RunnerAdapter:
    """Normalize either a `Runner` object or a plain `(argv, timeout=None)` callable."""

    def __init__(
        self,
        runner: Runner | RunCallable | None = None,
        *,
        sleep: Callable[[float], None] | None = None,
        now: Callable[[], float] | None = None,
    ) -> None:
        if runner is None:
            self._run: RunCallable = system_run
            self._sleep: Callable[[float], None] = sleep or time.sleep
            self._now: Callable[[], float] = now or time.time
        elif callable(runner):
            fn = runner
            self._run = lambda argv, timeout=None: fn(argv, timeout)
            self._sleep = sleep or time.sleep
            self._now = now or time.time
        else:
            r = runner
            self._run = lambda argv, timeout=None: r.run(argv, timeout=timeout)
            self._sleep = sleep or r.sleep
            self._now = now or r.now

    def run(self, argv: Sequence[str], timeout: float | None = CALL_TIMEOUT_S
            ) -> tuple[int, str, str]:
        return self._run(list(argv), timeout)

    def sleep(self, seconds: float) -> None:
        self._sleep(seconds)

    def now(self) -> float:
        return self._now()


class ServiceManager(Protocol):
    """Common interface implemented by `SystemdManager` and `LaunchdManager`."""

    def is_active(self, spec: ServiceSpec) -> bool:
        ...

    def main_pid(self, spec: ServiceSpec) -> int | None:
        ...

    def stop(self, spec: ServiceSpec, *, timeout_s: float = STOP_TIMEOUT_S) -> bool:
        ...

    def start(self, spec: ServiceSpec) -> None:
        ...

    def restart(self, spec: ServiceSpec) -> None:
        ...

    def stop_command(self, spec: ServiceSpec) -> str:
        ...

    def start_command(self, spec: ServiceSpec) -> str:
        ...

    def restart_command(self, spec: ServiceSpec) -> str:
        ...


class SystemdManager:
    """Linux user-level systemd manager wrapping `systemctl --user`.

    Never writes or modifies unit files.
    """

    def __init__(
        self,
        runner: Runner | RunCallable | None = None,
        *,
        poll_s: float = UNIT_POLL_S,
        sleep: Callable[[float], None] | None = None,
        now: Callable[[], float] | None = None,
    ) -> None:
        self.io = _RunnerAdapter(runner, sleep=sleep, now=now)
        self.poll_s = poll_s

    def is_active(self, spec: ServiceSpec) -> bool:
        _rc, out, _err = self.io.run(["systemctl", "--user", "is-active", spec.name])
        return out.strip() in SYSTEMD_RUNNING_STATES

    def main_pid(self, spec: ServiceSpec) -> int | None:
        rc, out, _err = self.io.run(
            ["systemctl", "--user", "show", "-p", "MainPID", "--value", spec.name])
        if rc != 0:
            return None
        try:
            pid = int(out.strip())
        except ValueError:
            return None
        return pid if pid > 0 else None

    def wait_inactive(self, spec: ServiceSpec, timeout_s: float) -> bool:
        deadline = self.io.now() + timeout_s
        while self.is_active(spec):
            if self.io.now() >= deadline:
                return False
            self.io.sleep(self.poll_s)
        return True

    def stop(
        self,
        spec: ServiceSpec,
        *,
        timeout_s: float = STOP_TIMEOUT_S,
        escalate_timeout_s: float = ESCALATE_TIMEOUT_S,
        after_escalate_s: float = AFTER_ESCALATE_S,
    ) -> bool:
        """Send SIGTERM to the main process, wait, and escalate to `systemctl --user stop`.

        Returns `True` if escalation to `systemctl stop` was needed, else `False`.
        """
        rc, _out, err = self.io.run(
            ["systemctl", "--user", "kill", "--kill-whom=main", "--signal=SIGTERM", spec.name])
        if rc != 0 and self.is_active(spec):
            raise ServiceError(
                spec, "stop",
                f"{spec.name}: systemctl kill exited {rc}: {err.strip()[:200]}")
        if self.wait_inactive(spec, timeout_s):
            return False
        self.io.run(["systemctl", "--user", "stop", spec.name], timeout=escalate_timeout_s)
        if not self.wait_inactive(spec, after_escalate_s):
            raise ServiceError(
                spec, "stop",
                f"{spec.name} still runs after SIGTERM and `systemctl --user stop`")
        return True

    def start(self, spec: ServiceSpec) -> None:
        rc, _out, err = self.io.run(["systemctl", "--user", "start", spec.name])
        if rc != 0 or not self.is_active(spec):
            raise ServiceError(
                spec, "start",
                f"{spec.name}: systemctl start exited {rc}: {err.strip()[:200]}")

    def restart(self, spec: ServiceSpec) -> None:
        rc, _out, err = self.io.run(["systemctl", "--user", "restart", spec.name])
        if rc != 0 or not self.is_active(spec):
            raise ServiceError(
                spec, "restart",
                f"{spec.name}: systemctl restart exited {rc}: {err.strip()[:200]}")

    def stop_command(self, spec: ServiceSpec) -> str:
        return f"systemctl --user kill --kill-whom=main --signal=SIGTERM {spec.name}"

    def start_command(self, spec: ServiceSpec) -> str:
        return f"systemctl --user start {spec.name}"

    def restart_command(self, spec: ServiceSpec) -> str:
        return f"systemctl --user restart {spec.name}"


def _readable_file(path: str | Path | None) -> str | None:
    if not path:
        return None
    p = Path(path)
    if p.is_file() and os.access(p, os.R_OK):
        return str(p)
    return None


class LaunchdManager:
    """macOS user LaunchAgent manager wrapping `launchctl` for domain `gui/<uid>`.

    Wrapper services (`owned=False`, e.g. `com.jarvis.cluster-node-supervisor`) are stopped,
    started, and restarted strictly via their own label and existing plist path. This manager
    never modifies, re-renders, or writes to any plist file.
    """

    def __init__(
        self,
        runner: Runner | RunCallable | None = None,
        *,
        uid: int | None = None,
        launch_agents_dir: Path | str | None = None,
        poll_s: float = UNIT_POLL_S,
        sleep: Callable[[float], None] | None = None,
        now: Callable[[], float] | None = None,
    ) -> None:
        self.io = _RunnerAdapter(runner, sleep=sleep, now=now)
        self.uid = os.getuid() if uid is None else uid
        self.domain = f"gui/{self.uid}"
        self.launch_agents_dir = launch_agents_dir
        self.poll_s = poll_s

    def target(self, spec: ServiceSpec) -> str:
        return f"{self.domain}/{spec.name}"

    def _print(self, spec: ServiceSpec) -> tuple[bool, dict[str, Any]]:
        rc, out, _err = self.io.run(["launchctl", "print", self.target(spec)])
        if rc != 0:
            return False, {}
        pid: int | None = None
        m_pid = _LAUNCHD_PID.search(out)
        if m_pid:
            parsed = int(m_pid.group(1))
            if parsed > 0:
                pid = parsed
        m_state = _LAUNCHD_STATE.search(out)
        state = m_state.group(1).strip().lower() if m_state else ""
        m_path = _LAUNCHD_PATH.search(out)
        raw_path = m_path.group(1).strip() if m_path else ""
        plist_path = raw_path if raw_path.startswith("/") else None
        return True, {"pid": pid, "state": state, "path": plist_path}

    def is_loaded(self, spec: ServiceSpec) -> bool:
        loaded, _info = self._print(spec)
        return loaded

    def is_active(self, spec: ServiceSpec) -> bool:
        loaded, info = self._print(spec)
        if not loaded:
            return False
        return info.get("state") == "running" or info.get("pid") is not None

    def main_pid(self, spec: ServiceSpec) -> int | None:
        loaded, info = self._print(spec)
        return info.get("pid") if loaded else None

    def resolve_plist(self, spec: ServiceSpec,
                      launch_agents_dir: Path | str | None = None) -> str | None:
        """Resolve a readable plist path for `spec`: `spec.plist`, then `launchctl print`
        `path = ...`, then scanning `launch_agents_dir` (`Library/LaunchAgents/*.plist`)."""
        found = _readable_file(spec.plist)
        if found is not None:
            return found
        loaded, info = self._print(spec)
        if loaded:
            found = _readable_file(info.get("path"))
            if found is not None:
                return found
        agents_dir = launch_agents_dir if launch_agents_dir is not None else self.launch_agents_dir
        scanned, _data = registry.find_launchd_plist(spec.name, launch_agents_dir=agents_dir)
        return _readable_file(scanned)

    def wait_unloaded(self, spec: ServiceSpec, timeout_s: float) -> bool:
        deadline = self.io.now() + timeout_s
        while self.is_loaded(spec):
            if self.io.now() >= deadline:
                return False
            self.io.sleep(self.poll_s)
        return True

    def stop(self, spec: ServiceSpec, *, timeout_s: float = STOP_TIMEOUT_S) -> bool:
        """Stop and unload `spec` via `launchctl bootout gui/<uid>/<label>` so `KeepAlive`
        does not respawn it during an upgrade, then wait until unloaded/inactive."""
        rc, _out, err = self.io.run(["launchctl", "bootout", self.target(spec)])
        if rc != 0 and self.is_loaded(spec):
            raise ServiceError(
                spec, "stop",
                f"{spec.name}: launchctl bootout exited {rc}: {err.strip()[:200]}")
        if not self.wait_unloaded(spec, timeout_s):
            raise ServiceError(
                spec, "stop",
                f"{spec.name} still loaded after `launchctl bootout {self.target(spec)}`")
        return False

    def start(self, spec: ServiceSpec, *,
              launch_agents_dir: Path | str | None = None) -> None:
        """Load `spec` via `launchctl bootstrap` (requiring a readable plist), and kickstart it
        if loaded but not yet running."""
        plist = self.resolve_plist(spec, launch_agents_dir=launch_agents_dir)
        if plist is None:
            raise ServiceError(
                spec, "start",
                f"{spec.name}: no readable LaunchAgent plist found; cannot bootstrap")
        if not self.is_loaded(spec):
            rc, _out, err = self.io.run(["launchctl", "bootstrap", self.domain, plist])
            if rc != 0 and not self.is_loaded(spec):
                raise ServiceError(
                    spec, "start",
                    f"{spec.name}: launchctl bootstrap exited {rc}: {err.strip()[:200]}")
        loaded, info = self._print(spec)
        if not loaded:
            raise ServiceError(
                spec, "start",
                f"{spec.name}: service is not loaded after `launchctl bootstrap {plist}`")
        if info.get("state") != "running" and info.get("pid") is None:
            rc, _out, err = self.io.run(["launchctl", "kickstart", self.target(spec)])
            if rc != 0:
                raise ServiceError(
                    spec, "start",
                    f"{spec.name}: launchctl kickstart exited {rc}: {err.strip()[:200]}")
        if not self.is_active(spec):
            raise ServiceError(
                spec, "start",
                f"{spec.name}: service is not active after start")

    def restart(self, spec: ServiceSpec, *,
                launch_agents_dir: Path | str | None = None) -> None:
        """Restart `spec`: `launchctl kickstart -k` when loaded, else `start(spec)`."""
        if self.is_loaded(spec):
            rc, _out, err = self.io.run(["launchctl", "kickstart", "-k", self.target(spec)])
            if rc != 0 or not self.is_active(spec):
                raise ServiceError(
                    spec, "restart",
                    f"{spec.name}: launchctl kickstart -k exited {rc}: {err.strip()[:200]}")
            return
        self.start(spec, launch_agents_dir=launch_agents_dir)

    def stop_command(self, spec: ServiceSpec) -> str:
        return f"launchctl bootout {self.target(spec)}"

    def start_command(self, spec: ServiceSpec, plist: str | None = None) -> str:
        resolved = plist or spec.plist or "<plist>"
        return f"launchctl bootstrap {self.domain} {resolved}"

    def restart_command(self, spec: ServiceSpec) -> str:
        return f"launchctl kickstart -k {self.target(spec)}"


def manager_for(
    name: str,
    runner: Runner | RunCallable | None = None,
    *,
    uid: int | None = None,
    launch_agents_dir: Path | str | None = None,
    poll_s: float = UNIT_POLL_S,
) -> SystemdManager | LaunchdManager:
    """Instantiate the service manager for `"systemd"` or `"launchd"`."""
    if name == "systemd":
        return SystemdManager(runner, poll_s=poll_s)
    if name == "launchd":
        return LaunchdManager(
            runner, uid=uid, launch_agents_dir=launch_agents_dir, poll_s=poll_s)
    raise ValueError(f"unsupported service manager {name!r}")


# -- Live process scanning


@dataclass(frozen=True)
class LiveProcess:
    """A live long-running `cluster` process discovered from `/proc` or `ps`."""

    pid: int
    ppid: int | None
    kind: str  # "supervisor" | "client" | "ui" | "agy-holder" | "codex-holder"
    home: str | None
    binary: str | None
    cmdline: list[str]
    cgroup_unit: str | None = None
    xpc_service: str | None = None


def _resolve_path_str(raw: str | None) -> str | None:
    if not raw:
        return None
    try:
        return str(Path(raw).expanduser().resolve())
    except OSError:
        return os.path.abspath(os.path.expanduser(raw))


def _infer_holder_home(kind: str, sub_argv: Sequence[str]) -> str | None:
    """Infer `$CLUSTER_HOME` from `<CLUSTER_HOME>/{agy,codex}/<cluster_id>/<session_id>`."""
    if kind not in ("agy-holder", "codex-holder") or not sub_argv:
        return None
    vendor = "agy" if kind == "agy-holder" else "codex"
    for arg in sub_argv:
        if arg.startswith("-"):
            continue
        p = Path(arg).expanduser()
        if len(p.parts) >= 4 and p.parents[1].name == vendor:
            return _resolve_path_str(str(p.parents[2]))
        break
    return None


def _infer_home(kind: str, sub_argv: Sequence[str], env: Mapping[str, str]) -> str | None:
    ch = env.get("CLUSTER_HOME")
    if ch:
        return _resolve_path_str(ch)
    holder_home = _infer_holder_home(kind, sub_argv)
    if holder_home:
        return holder_home
    user_home = env.get("HOME")
    if user_home:
        return _resolve_path_str(str(Path(user_home).expanduser() / ".cluster"))
    return None


def _classify_cluster_cmdline(
    argv: Sequence[str],
    *,
    exe: str | None = None,
) -> tuple[str, str | None, list[str]] | None:
    """If `argv` is a live cluster daemon/holder process, return `(kind, binary, sub_argv)`."""
    if not argv:
        return None
    first = argv[0]
    first_base = os.path.basename(first)
    binary: str | None = None
    sub: list[str] = []

    if first_base == "cluster":
        binary = first
        sub = list(argv[1:])
    elif _PYTHON_BIN.match(first_base.lower()):
        i = 1
        while i < len(argv) and argv[i].startswith("-"):
            flag = argv[i]
            if flag == "-m" and i + 1 < len(argv):
                mod = argv[i + 1]
                sibling = Path(first).parent / "cluster"
                default_bin = str(sibling) if sibling.is_file() else (exe or first)
                if mod in ("cluster", "cluster.cli"):
                    binary = default_bin
                    sub = list(argv[i + 2:])
                    break
                if mod == "cluster.ui.server":
                    rest = list(argv[i + 2:])
                    if rest[:1] == ["unit"] or "--help" in rest or "-h" in rest:
                        return None
                    return "ui", default_bin, rest
                return None
            if flag in ("-c", "-W", "-X") and i + 1 < len(argv):
                i += 2
                continue
            i += 1
        else:
            if i < len(argv) and os.path.basename(argv[i]) == "cluster":
                binary = argv[i]
                sub = list(argv[i + 1:])
            else:
                return None
    else:
        return None

    if not sub:
        return None
    verb = sub[0]
    rest = sub[1:]
    if verb == "supervisor":
        if (rest[:1] == ["run"] and "--once" not in rest
                and "--help" not in rest and "-h" not in rest):
            return "supervisor", binary, rest[1:]
        return None
    if verb == "client":
        if (rest[:1] == ["run"] and "--once" not in rest
                and "--help" not in rest and "-h" not in rest):
            return "client", binary, rest[1:]
        return None
    if verb == "ui":
        if rest[:1] == ["unit"] or "--help" in rest or "-h" in rest:
            return None
        return "ui", binary, rest
    if verb in ("agy-holder", "codex-holder"):
        if "--help" in rest or "-h" in rest:
            return None
        return verb, binary, rest
    return None


def _parse_proc_stat_ppid(proc_dir: Path) -> int | None:
    try:
        raw = (proc_dir / "stat").read_text(encoding="utf-8", errors="replace")
        after = raw[raw.rindex(")") + 2:].split()
        return int(after[1])
    except (OSError, ValueError, IndexError):
        return None


def _parse_proc_environ(proc_dir: Path) -> dict[str, str]:
    try:
        raw = (proc_dir / "environ").read_bytes()
    except OSError:
        return {}
    env: dict[str, str] = {}
    for entry in raw.split(b"\0"):
        if not entry:
            continue
        text = entry.decode(errors="replace")
        key, sep, value = text.partition("=")
        if sep and key:
            env[key] = value
    return env


def _scan_proc(proc_root: Path) -> list[LiveProcess]:
    found: list[LiveProcess] = []
    try:
        entries = sorted(
            (p for p in proc_root.iterdir() if p.name.isdigit()),
            key=lambda p: int(p.name))
    except OSError:
        return found
    for proc in entries:
        try:
            raw_cmd = (proc / "cmdline").read_bytes()
        except OSError:
            continue
        argv = [a.decode(errors="replace") for a in raw_cmd.rstrip(b"\0").split(b"\0") if a]
        if not argv:
            continue
        try:
            exe = os.readlink(proc / "exe")
        except OSError:
            exe = None
        classified = _classify_cluster_cmdline(argv, exe=exe)
        if classified is None:
            continue
        kind, binary, sub_argv = classified
        env = _parse_proc_environ(proc)
        try:
            cgroup_unit = units.own_systemd_unit((proc / "cgroup").read_text())
        except OSError:
            cgroup_unit = None
        xpc = env.get("XPC_SERVICE_NAME", "").strip()
        xpc_label = xpc if (xpc and xpc != "0" and not xpc.startswith("application.")) else None
        found.append(LiveProcess(
            pid=int(proc.name),
            ppid=_parse_proc_stat_ppid(proc),
            kind=kind,
            home=_infer_home(kind, sub_argv, env),
            binary=binary,
            cmdline=argv,
            cgroup_unit=cgroup_unit,
            xpc_service=xpc_label,
        ))
    return found


def _split_ps_command_and_env(rest: str) -> tuple[list[str], dict[str, str]]:
    """Split a macOS `ps eww` `command=` field into `(argv, env)`.

    `ps eww` appends `KEY=VALUE` environment entries after the process's argv, separated by
    spaces. Values themselves may contain spaces, so everything from the first `NAME=...`
    token onward is split only at whitespace immediately preceding another `NAME=`.
    """
    # Find the index in `rest` where the appended environment begins.
    env_start: int | None = None
    pos = 0
    seen_token = False
    for match in re.finditer(r"\S+", rest):
        tok = match.group(0)
        if seen_token and _ENV_TOKEN.match(tok):
            env_start = match.start()
            break
        seen_token = True
        pos = match.end()
    _ = pos
    if env_start is None:
        return rest.split(), {}
    cmd_part = rest[:env_start].strip()
    env_part = rest[env_start:].strip()
    env: dict[str, str] = {}
    for pair in _ENV_SPLIT.split(env_part):
        key, sep, val = pair.partition("=")
        if sep and key:
            env[key] = val
    return cmd_part.split(), env


def _scan_ps(ps_runner: Runner | RunCallable | None) -> list[LiveProcess]:
    io = _RunnerAdapter(ps_runner)
    rc, out, _err = io.run(["ps", "eww", "-ax", "-o", "pid=,ppid=,command="])
    if rc != 0:
        return []
    found: list[LiveProcess] = []
    for line in out.splitlines():
        m = _PS_LINE.match(line)
        if not m:
            continue
        pid, ppid, rest = int(m.group(1)), int(m.group(2)), m.group(3)
        argv, env = _split_ps_command_and_env(rest)
        classified = _classify_cluster_cmdline(argv)
        if classified is None:
            continue
        kind, binary, sub_argv = classified
        xpc = env.get("XPC_SERVICE_NAME", "").strip()
        xpc_label = xpc if (xpc and xpc != "0" and not xpc.startswith("application.")) else None
        found.append(LiveProcess(
            pid=pid,
            ppid=ppid,
            kind=kind,
            home=_infer_home(kind, sub_argv, env),
            binary=binary,
            cmdline=argv,
            cgroup_unit=None,
            xpc_service=xpc_label,
        ))
    return found


def scan_live_cluster_processes(
    proc_root: Path | str | None = None,
    ps_runner: Runner | RunCallable | None = None,
) -> list[LiveProcess]:
    """Discover live `cluster` processes (`supervisor`, `client`, `ui`, `agy-holder`,
    `codex-holder`) and their `CLUSTER_HOME`, `pid`, `binary`, `kind`, and `cmdline`.

    Uses `/proc` on Linux (or when `proc_root` is provided) and `ps eww -ax -o pid=,ppid=,command=`
    on macOS (or when `ps_runner` is provided).
    """
    if proc_root is not None:
        return _scan_proc(Path(proc_root))
    if ps_runner is not None:
        return _scan_ps(ps_runner)
    if sys.platform.startswith("linux"):
        return _scan_proc(units.PROC_ROOT)
    return _scan_ps(None)


# -- Multi-home discovery


@dataclass
class DiscoveredHome:
    """One cluster home discovered for an upgrade of `cluster_bin`."""

    home: Path
    primary: bool
    registered: bool
    binary: str | None
    manager: str  # "systemd" | "launchd" | "none"
    installer: str
    services: dict[str, ServiceSpec] = field(default_factory=dict)
    processes: list[LiveProcess] = field(default_factory=list)
    blockers: list[str] = field(default_factory=list)

    @property
    def upgradeable(self) -> bool:
        return not self.blockers


def _binary_variants(path: str | None) -> set[str]:
    if not path:
        return set()
    expanded = os.path.expanduser(path)
    out = {os.path.abspath(expanded)}
    try:
        out.add(os.path.realpath(expanded))
    except OSError:
        pass
    return out


def _binary_matches(candidate: str | None, target_variants: set[str]) -> bool:
    if not candidate or not target_variants:
        return False
    return bool(_binary_variants(candidate) & target_variants)


def _spec_from_registry_entry(
    kind: str,
    svc: Mapping[str, Any],
    launch_agents_dir: Path | str | None,
) -> ServiceSpec | None:
    mgr = svc.get("manager")
    name = svc.get("name")
    if mgr not in ("systemd", "launchd") or not isinstance(name, str) or not name:
        return None
    plist: str | None = svc.get("plist") if isinstance(svc.get("plist"), str) else None
    if mgr == "launchd" and _readable_file(plist) is None:
        found, _data = registry.find_launchd_plist(name, launch_agents_dir=launch_agents_dir)
        if _readable_file(found) is not None:
            plist = found
    return ServiceSpec(
        kind=kind,
        name=name,
        manager=mgr,
        plist=plist,
        owned=bool(svc.get("owned", True)),
        installer=str(svc.get("installer") or "cluster"),
    )


def _spec_from_live_process(
    proc: LiveProcess,
    launch_agents_dir: Path | str | None,
) -> ServiceSpec | None:
    if proc.kind not in registry.KINDS:
        return None
    if proc.cgroup_unit:
        det = registry.detect_service(
            proc.kind, cgroup_text=f"0::/user.slice/{proc.cgroup_unit}.service\n")
        if det.manager == "systemd" and det.name:
            return ServiceSpec(
                kind=proc.kind, name=det.name, manager="systemd",
                plist=None, owned=det.owned, installer=det.installer)
    if proc.xpc_service:
        det = registry.detect_service(
            proc.kind, env={"XPC_SERVICE_NAME": proc.xpc_service},
            launch_agents_dir=launch_agents_dir)
        if det.manager == "launchd" and det.name:
            return ServiceSpec(
                kind=proc.kind, name=det.name, manager="launchd",
                plist=det.plist, owned=det.owned, installer=det.installer)
    return None


def discover_homes(
    cluster_bin: str,
    primary_home: Path | str,
    *,
    registry_path: Path | str | None = None,
    proc_root: Path | str | None = None,
    ps_runner: Runner | RunCallable | None = None,
    launch_agents_dir: Path | str | None = None,
) -> list[DiscoveredHome]:
    """Discover all cluster homes sharing `cluster_bin`, combining the per-user registry,
    live process scan, and `primary_home`.

    - Filters secondary homes to those whose registered `binary`, registered service `binary`,
      or live process `binary` matches `cluster_bin` (by normalized path or resolved realpath).
    - Catches live homes missing from the registry (`registered=False`).
    - Populates `blockers` for any home that cannot be safely upgraded (such as a live launchd
      service with no readable plist path, or a live supervisor/client with no known service
      manager or unit/label) so `cluster upgrade` can refuse before stopping anything.
    """
    target_variants = _binary_variants(cluster_bin)
    primary_path = layout.home_dir(Path(primary_home))
    primary_key = str(primary_path)

    raw_reg = registry.load_registry(registry_path=registry_path)
    reg_by_home: dict[str, dict[str, Any]] = {}
    for key, entry in raw_reg.items():
        norm = _resolve_path_str(entry.get("home") or key) or key
        reg_by_home[norm] = entry

    live_procs = scan_live_cluster_processes(proc_root=proc_root, ps_runner=ps_runner)
    procs_by_home: dict[str, list[LiveProcess]] = {}
    for proc in live_procs:
        if proc.home is not None:
            procs_by_home.setdefault(proc.home, []).append(proc)

    candidate_keys = {primary_key, *reg_by_home.keys(), *procs_by_home.keys()}
    discovered: list[DiscoveredHome] = []

    for home_key in sorted(candidate_keys, key=lambda k: (k != primary_key, k)):
        is_primary = home_key == primary_key
        reg_entry = reg_by_home.get(home_key)
        home_procs = procs_by_home.get(home_key, [])

        # Filter secondary homes to those running from `cluster_bin`.
        if not is_primary:
            reg_bin_match = False
            if reg_entry is not None:
                reg_bin_match = _binary_matches(reg_entry.get("binary"), target_variants)
                if not reg_bin_match and isinstance(reg_entry.get("services"), Mapping):
                    reg_bin_match = any(
                        isinstance(svc, Mapping)
                        and _binary_matches(svc.get("binary"), target_variants)
                        for svc in reg_entry["services"].values()
                    )
            proc_bin_match = any(
                _binary_matches(p.binary, target_variants) for p in home_procs
            )
            if not (reg_bin_match or proc_bin_match):
                continue

        specs: dict[str, ServiceSpec] = {}
        if reg_entry is not None and isinstance(reg_entry.get("services"), Mapping):
            for kind in registry.KINDS:
                svc = reg_entry["services"].get(kind)
                if isinstance(svc, Mapping):
                    spec = _spec_from_registry_entry(kind, svc, launch_agents_dir)
                    if spec is not None:
                        specs[kind] = spec

        for proc in home_procs:
            if proc.kind in registry.KINDS and proc.kind not in specs:
                spec = _spec_from_live_process(proc, launch_agents_dir)
                if spec is not None:
                    specs[proc.kind] = spec

        # Determine home-level manager, installer, and binary.
        if "supervisor" in specs:
            mgr = specs["supervisor"].manager
            installer = specs["supervisor"].installer
        elif specs:
            first_spec = next(iter(specs.values()))
            mgr = first_spec.manager
            installer = first_spec.installer
        elif reg_entry is not None:
            mgr = str(reg_entry.get("manager") or "none")
            installer = str(reg_entry.get("installer") or "cluster")
        else:
            mgr = "none"
            installer = "cluster"

        home_bin: str | None = None
        if reg_entry is not None and isinstance(reg_entry.get("binary"), str):
            home_bin = reg_entry["binary"]
        elif home_procs:
            home_bin = next((p.binary for p in home_procs if p.binary), None)

        # Evaluate upgrade blockers for live services in this home.
        blockers: list[str] = []
        seen_kinds: set[str] = set()
        for proc in home_procs:
            if proc.kind not in registry.KINDS or proc.kind in seen_kinds:
                continue
            seen_kinds.add(proc.kind)
            spec = specs.get(proc.kind)
            if spec is None:
                if proc.kind in MANAGED_REQUIRED_KINDS:
                    blockers.append(
                        f"{home_key}: live {proc.kind} (pid {proc.pid}) has no known service"
                        " manager or unit/label")
            elif spec.manager == "launchd" and _readable_file(spec.plist) is None:
                blockers.append(
                    f"{home_key}: live launchd {proc.kind} ({spec.name}, pid {proc.pid}) has no"
                    " readable LaunchAgent plist")

        discovered.append(DiscoveredHome(
            home=Path(home_key),
            primary=is_primary,
            registered=reg_entry is not None,
            binary=home_bin,
            manager=mgr,
            installer=installer,
            services=specs,
            processes=home_procs,
            blockers=blockers,
        ))

    return discovered


#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
