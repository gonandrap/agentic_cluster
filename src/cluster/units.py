# cluster hook protocol 1
"""The systemd user units and macOS LaunchAgent plists of the long-running cluster processes
(README "Running the supervisor")

`cluster supervisor unit`, `cluster client unit` and `cluster ui unit` print one each
(`--format systemd|launchd`, defaulting to `launchd` on macOS and `systemd` otherwise;
`--launchd` is a backwards-compatible alias for `--format launchd`); the cluster never writes
them into `~/.config/systemd/user/` or `~/Library/LaunchAgents/` nor runs `systemctl` or
`launchctl` itself (except `cluster upgrade`, which the operator runs, through its injectable
runner).

Each unit carries the absolute `cluster` (as the supervisor resolves it), `CLUSTER_HOME`,
the `PATH` captured when it is printed (where `claude`, `git` and `gh` are found), and — when
set and non-empty in the caller's environment — the non-secret identity variables in
`IDENTITY_ENV` (`GH_CONFIG_DIR`, `CLAUDE_CONFIG_DIR`, `GH_HOST`). Nothing else of the
environment is written, so secrets such as `GH_TOKEN` or `GITHUB_TOKEN` never land in a unit
file.

Stopping: `KillMode=mixed` sends SIGTERM to the main process only. The supervisor and the
client loop then finish the step in flight (each child `git`, `gh` or `cluster` call runs to
its end, unsignalled), start nothing new and exit 0. Whatever is left in the unit's control
group when the main process has exited, or when `TimeoutStopSec` runs out, gets SIGKILL: the
timeout is above each loop's own bound (the supervisor's `Config.stop_grace_s` for its queue
threads, after the stage in flight; the client's step in flight), so it is a backstop, not the
way a stop ends. With the default `KillMode=control-group` every `git` and `gh` child got
SIGTERM at once, and died mid-step.
"""

import hashlib
import os
import plistlib
import re
import secrets
import shutil
import sys
from collections.abc import Mapping
from pathlib import Path

from . import layout
from .exe import resolve_cluster_bin

#: Unit names `cluster upgrade` and the docs use
SUPERVISOR = "cluster-supervisor"
CLIENT = "cluster-client"
UI = "cluster-ui"

#: Supported unit output formats for `cluster {supervisor,client,ui} unit --format`
UNIT_FORMATS: tuple[str, ...] = ("systemd", "launchd")

#: Identity environment variables carried into service units when set and non-empty
#: (non-secret paths and host only; never secrets such as `GH_TOKEN` or `GITHUB_TOKEN`)
IDENTITY_ENV: tuple[str, ...] = ("GH_CONFIG_DIR", "CLAUDE_CONFIG_DIR", "GH_HOST")

_COMMON = """\
[Service]
Type=simple
{env_lines}
ExecStart={exe} {command}
Restart=on-failure
RestartSec=5
KillMode={kill_mode}
KillSignal=SIGTERM
TimeoutStopSec={timeout}

[Install]
WantedBy=default.target
"""

#: Seconds systemd waits for the main process after SIGTERM before SIGKILL of the group:
#: the supervisor's stage in flight (`Config.order_budget_s` per order) plus its queue
#: threads' `stop_grace_s`; the client's call in flight (60 s transport timeout)
TIMEOUT_STOP_S = {SUPERVISOR: 180, CLIENT: 90, UI: 15}

KINDS = {
    SUPERVISOR: ("cluster supervisor", "supervisor run", "mixed"),
    CLIENT: ("cluster client loop", "client run", "mixed"),
    UI: ("cluster status page", "ui", "mixed"),
}

_SHORT_NAMES = {SUPERVISOR: "supervisor", CLIENT: "client", UI: "ui"}


#: The first stderr line of a `systemd-run` that never ran the command (as Jarvis OS
#: `systemd_units`): the command is then run once without a scope
_SCOPE_FAILED = re.compile(
    r"^(Failed to (connect to (user scope )?bus|create bus connection|start transient scope unit"
    r"|find executable|wait until scope unit|request name)|systemd-run: )", re.MULTILINE)
CGROUP_FILE = "/proc/self/cgroup"
_USER_MANAGER_SERVICE = re.compile(r"^user@\d+\.service$")


def own_unit(text: str | None = None) -> str | None:
    """The cluster unit (`SUPERVISOR`, `CLIENT`, `UI`) this process runs in, from its cgroup
    (`/proc/self/cgroup`, or `text`); None outside them"""
    if text is None:
        try:
            with open(CGROUP_FILE) as f:
                text = f.read()
        except OSError:
            return None
    lines = [ln for ln in text.splitlines() if ln]
    parts = lines[-1].rsplit(":", 1)[-1].split("/") if lines else []
    return next((u for u in KINDS if f"{u}.service" in parts), None)


def own_systemd_unit(text: str | None = None) -> str | None:
    """The systemd `.service` unit stem (without `.service`) this process runs in, from its
    cgroup (`/proc/self/cgroup`, or `text`); None outside a service unit (such as a `.scope`
    or bare `user@<uid>.service`)"""
    if text is None:
        try:
            with open(CGROUP_FILE) as f:
                text = f.read()
        except OSError:
            return None
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return None
    line = next((ln for ln in lines if ln.startswith("0::")), None)
    if line is None:
        line = next((ln for ln in lines if ":name=systemd:" in ln), lines[-1])
    parts = line.rsplit(":", 1)[-1].split("/")
    for part in reversed(parts):
        if not part:
            continue
        if part.endswith(".scope"):
            return None
        if part.endswith(".service"):
            if _USER_MANAGER_SERVICE.match(part):
                return None
            return part.removesuffix(".service")
    return None


def scope_prefix() -> tuple[list[str], str | None]:
    """(`systemd-run --user --scope ... --`, None) when this process runs inside a cluster
    unit and `systemd-run` exists; ([], None) outside the units; ([], the unit) inside one
    with no `systemd-run` (the caller must say so: `note_unscoped`). A `claude --bg` call
    that finds no Claude Code daemon starts one as its own descendant, in the caller's
    cgroup: in a cluster unit, the unit's next stop (`KillMode=mixed`: SIGKILL to what is left
    once the main process exits) kills the daemon and every session it hosts. In a scope of
    its own the daemon outlives any restart of the unit (design 3.2 "Upgrading while
    sessions work")"""
    unit = own_unit()
    if unit is None:
        return [], None
    exe = shutil.which("systemd-run")
    if exe is None:
        return [], unit
    return [exe, "--user", "--scope", "--collect", "--quiet",
            f"--unit=cluster-claude-{secrets.token_hex(4)}", "--"], None


def scope_failed(returncode: int, stderr: str) -> bool:
    """Did `systemd-run` fail before running the command? (then it never ran)"""
    return returncode != 0 and bool(_SCOPE_FAILED.search(stderr or ""))


#: `$CLUSTER_HOME/run/claude-unscoped.json`: the last `claude --bg` that ran inside a cluster
#: unit without a scope of its own; removed by the next one that got its scope
UNSCOPED_FILE = "claude-unscoped.json"


def _unscoped_path(home: Path | None = None) -> Path:
    return layout.home_dir(home) / "run" / UNSCOPED_FILE


def note_unscoped(unit: str, reason: str, home: Path | None = None) -> None:
    """Never raising: the record `cluster doctor` reports (the caller adds the
    `claude_unscoped` event: this module stays store-free). A daemon this call starts lives
    in `unit` and dies with its next stop"""
    import json
    import time

    path = _unscoped_path(home)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}")
        tmp.write_text(json.dumps({"ts": time.time(), "unit": unit, "reason": reason[:300]}))
        os.replace(tmp, path)
    except OSError:
        pass


def note_scoped(home: Path | None = None) -> None:
    """A `--bg` call got its scope: an earlier unscoped record no longer describes the
    calls this unit makes"""
    try:
        _unscoped_path(home).unlink(missing_ok=True)
    except OSError:
        pass


def unscoped_record(home: Path | None = None) -> dict[str, object] | None:
    import json

    try:
        found = json.loads(_unscoped_path(home).read_text())
    except (OSError, ValueError):
        return None
    return found if isinstance(found, dict) else None


#: Where `claude_in_units` reads the process table (tests point it at a fake one)
PROC_ROOT = Path("/proc")
_DAEMON_ARGS = ("daemon", "bg-pty-host", "bg-spare", "--bg-pty-host", "--bg-spare")


def _is_claude(arg0: str) -> bool:
    """`claude ...` (the daemon, its pty hosts and spares) or a session, whose argv[0] is
    the versioned binary (`.../claude/versions/<version>`)"""
    return os.path.basename(arg0) == "claude" or "/claude/versions/" in arg0


def describe_unreadable(pids: list[int]) -> str:
    if pids == [0]:
        return "the process table could not be read: a claude process may run inside a unit"
    return (f"{len(pids)} process(es) of this user could not be read (pid"
            f" {', '.join(map(str, pids[:5]))}): any may be a claude process inside a unit")


def describe_in_unit(p: dict[str, object]) -> str:
    return (f"claude {p['role']} pid {p['pid']} runs inside {p['unit']}.service: its next stop"
            " (an upgrade, a restart) kills it"
            + (" and every session it hosts" if p["role"] == "daemon" else ""))


def claude_in_units(names: tuple[str, ...] = tuple(KINDS)) -> list[dict[str, object]]:
    """Every `claude` process (the Claude Code daemon, its pty hosts, sessions) whose cgroup
    is one of the cluster units `names`: `{pid, unit, role}` (`daemon` or `session`). Each
    dies when that unit stops, and with the daemon every session it hosts"""
    return scan_claude(names)[0]


def _pids() -> list[Path]:
    """The process directories of `PROC_ROOT`; OSError when the table cannot be listed"""
    return sorted((p for p in PROC_ROOT.iterdir() if p.name.isdigit()),
                  key=lambda p: int(p.name))


def scan_claude(names: tuple[str, ...] = tuple(KINDS)
                ) -> tuple[list[dict[str, object]], list[int]]:
    """(`claude_in_units`, the pids of this user's processes whose command line or cgroup
    could not be read: any of them could be a `claude` inside a unit). A process gone since
    the listing is neither. A process table that cannot be listed is one unreadable entry,
    pid 0. On macOS (no Linux `/proc`), when `PROC_ROOT` is the default `/proc` and absent,
    there are no systemd cgroups to walk and `([], [])` is returned"""
    found: list[dict[str, object]] = []
    unreadable: list[int] = []
    if sys.platform == "darwin" and PROC_ROOT == Path("/proc") and not PROC_ROOT.exists():
        return found, unreadable
    try:
        pids = _pids()
    except OSError:
        return found, [0]
    uid = os.getuid()
    for proc in pids:
        try:
            argv = [a.decode(errors="replace")
                    for a in (proc / "cmdline").read_bytes().rstrip(b"\0").split(b"\0")]
            if not argv or not _is_claude(argv[0]):
                continue
            unit = own_systemd_unit((proc / "cgroup").read_text())
        except (FileNotFoundError, ProcessLookupError):
            continue  # gone since the listing
        except OSError:
            try:
                if proc.stat().st_uid == uid:
                    unreadable.append(int(proc.name))
            except OSError:
                pass  # gone, or another user's: never ours to stop
            continue
        if unit is None or unit not in names:
            continue
        role = "daemon" if any(a in _DAEMON_ARGS for a in argv[1:3]) else "session"
        found.append({"pid": int(proc.name), "unit": unit, "role": role})
    return found, unreadable


def pids_under(path: Path) -> list[int]:
    """Live processes running from `path`: its executable, its working directory or an
    argument under it (a Python entry point is an argument of its interpreter)"""
    prefix = str(path).rstrip("/") + "/"
    hits = []
    try:
        pids = _pids()
    except OSError:
        return hits
    for proc in pids:
        try:
            seen = [os.readlink(proc / "exe"), os.readlink(proc / "cwd")]
        except OSError:
            seen = []
        try:
            seen += [a.decode(errors="replace")
                     for a in (proc / "cmdline").read_bytes().split(b"\0")]
        except OSError:
            pass
        if any(s == prefix.rstrip("/") or s.startswith(prefix) for s in seen):
            hits.append(int(proc.name))
    return hits


def identity_env(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """The non-empty `IDENTITY_ENV` variables from `env` (default `os.environ`), in allowlist
    order. Never returns secrets (`GH_TOKEN`, `GITHUB_TOKEN`, ...) or unlisted variables"""
    source = os.environ if env is None else env
    return {k: v for k in IDENTITY_ENV if (v := source.get(k))}


def unit_env(home: Path | None = None, path: str | None = None,
             env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Environment variables a service unit carries: `CLUSTER_HOME`, `PATH`, and any
    non-empty variable in `IDENTITY_ENV` (`GH_CONFIG_DIR`, `CLAUDE_CONFIG_DIR`, `GH_HOST`)"""
    source = os.environ if env is None else env
    resolved = layout.home_dir(home)
    search = source.get("PATH", "") if path is None else path
    return {"CLUSTER_HOME": str(resolved), "PATH": search, **identity_env(source)}


def _validate_port(name: str, port: int | None) -> None:
    if port is None:
        return
    if name != UI:
        raise ValueError(f"port is only supported for {UI}, not {name}")
    if isinstance(port, bool) or not 0 <= port <= 65535:
        raise ValueError(f"invalid port: {port!r}")


def default_unit_format() -> str:
    """Default unit output format for this platform: `launchd` on macOS, `systemd` otherwise"""
    return "launchd" if sys.platform == "darwin" else "systemd"


def resolve_unit_format(fmt: str | None = None, *, launchd: bool = False) -> str:
    """Resolve `--format {systemd,launchd}` combined with the legacy `--launchd` flag.

    Raises `ValueError` for an unknown format or conflicting `--launchd` + `--format systemd`."""
    if fmt is not None:
        if fmt not in UNIT_FORMATS:
            raise ValueError(f"unsupported unit format {fmt!r}: expected one of"
                             f" {', '.join(UNIT_FORMATS)}")
        if launchd and fmt != "launchd":
            raise ValueError("--launchd cannot be combined with --format systemd")
        return fmt
    if launchd:
        return "launchd"
    return default_unit_format()


def launchd_label(name: str, home: Path | None = None) -> str:
    """Deterministic LaunchAgent label for unit `name` and this cluster home:
    `com.cluster.<home-hash>.{supervisor,client,ui}`"""
    short = _SHORT_NAMES[name]
    resolved = layout.home_dir(home)
    digest = hashlib.sha256(str(resolved).encode("utf-8")).hexdigest()[:8]
    return f"com.cluster.{digest}.{short}"


def unit_text(name: str, home: Path | None = None, exe: str | None = None,
              path: str | None = None, env: Mapping[str, str] | None = None,
              port: int | None = None) -> str:
    """The systemd user unit `name` (`SUPERVISOR`, `CLIENT` or `UI`) for this cluster home"""
    description, command, kill_mode = KINDS[name]
    _validate_port(name, port)
    if port is not None:
        command = f"{command} --port {port}"
    resolved = layout.home_dir(home)
    env_vars = unit_env(resolved, path, env)
    env_lines = "\n".join(f'Environment="{k}={v}"' for k, v in env_vars.items())
    head = (f"[Unit]\nDescription={description} ({resolved})\n"
            "After=network-online.target\n")
    if name == CLIENT:
        head += f"After={SUPERVISOR}.service\n"
    return head + "\n" + _COMMON.format(
        env_lines=env_lines, exe=exe or resolve_cluster_bin(None), command=command,
        kill_mode=kill_mode, timeout=TIMEOUT_STOP_S[name])


def launchd_plist(name: str, home: Path | None = None, exe: str | None = None,
                  path: str | None = None, env: Mapping[str, str] | None = None,
                  port: int | None = None) -> str:
    """The macOS LaunchAgent XML plist for unit `name` (`SUPERVISOR`, `CLIENT` or `UI`) and
    this cluster home (rendering only: creates no directories or files, calls no `launchctl`)"""
    _, command, _ = KINDS[name]
    _validate_port(name, port)
    resolved = layout.home_dir(home)
    program_args = [exe or resolve_cluster_bin(None), *command.split()]
    if port is not None:
        program_args += ["--port", str(port)]
    short = _SHORT_NAMES[name]
    logs_dir = resolved / "logs"
    keep_alive: bool | dict[str, bool] = {"SuccessfulExit": False} if name == UI else True
    payload: dict[str, object] = {
        "Label": launchd_label(name, resolved),
        "ProgramArguments": program_args,
        "EnvironmentVariables": unit_env(resolved, path, env),
        "ProcessType": "Interactive",
        "AbandonProcessGroup": True,
        "RunAtLoad": True,
        "KeepAlive": keep_alive,
        "ThrottleInterval": 5,
        "ExitTimeOut": TIMEOUT_STOP_S[name],
        "StandardOutPath": str(logs_dir / f"{short}.out.log"),
        "StandardErrorPath": str(logs_dir / f"{short}.err.log"),
    }
    return plistlib.dumps(payload).decode("utf-8")

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
