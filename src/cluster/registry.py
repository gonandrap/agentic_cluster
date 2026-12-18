# cluster hook protocol 1
"""Per-user registry of cluster homes and their long-running services (issue #147)

When multiple cluster homes share one installed `cluster` binary (for example, an owner home and
a Jarvis relay home under macOS launchd or Linux systemd), each long-running service
(`supervisor`, `client`, `ui`) registers itself on startup in a single per-user file:

    $CLUSTER_REGISTRY                              if set, else
    $XDG_CONFIG_HOME/cluster/homes.json            if XDG_CONFIG_HOME is an absolute path, else
    ~/.config/cluster/homes.json

Updates are atomic read-modify-write under an exclusive `flock` on a sibling `.lock` file so
concurrent services never clobber one another, and OSError is swallowed on registration so a
broken config directory never stops a service from starting.

Store-free on purpose: the thin client and UI import it without touching SQLite.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import plistlib
import re
import shlex
import sys
import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import layout, units
from .errors import VerbError
from .exe import resolve_cluster_bin

REGISTRY_ENV = "CLUSTER_REGISTRY"
SCHEMA_VERSION = 1
KINDS = ("supervisor", "client", "ui")
MANAGERS = ("systemd", "launchd", "none")

#: Reverse-DNS top-level segments used to recognize labels like `com.jarvis.cluster-node-supervisor`
_RDNS_TLDS = frozenset({"com", "org", "net", "io", "dev", "ai", "app", "co", "local", "me", "edu"})
#: Generic names that identify cluster itself rather than a wrapper
_CLUSTER_NAMES = frozenset({"cluster", "agentic-cluster", "agentic_cluster"})
#: Interpreters and shells skipped when inferring a wrapper name from a command line
_INTERPRETERS = frozenset({
    "env", "sh", "bash", "zsh", "dash", "ksh", "fish", "exec", "nohup", "caffeinate",
    "python", "python3", "uv", "node", "ruby", "perl", "nice", "ionice",
})
_PYTHON_BIN = re.compile(r"^python(\d+(\.\d+)*)?$")
_UNIT_TOKEN_SPLIT = re.compile(r"[-_@.]+")


@dataclass(frozen=True)
class DetectedService:
    """Service-manager metadata detected for a running cluster service process."""

    kind: str
    manager: str  # "systemd" | "launchd" | "none"
    name: str | None = None
    plist: str | None = None
    installer: str = "cluster"
    owned: bool = True


def _user_home(env: Mapping[str, str]) -> Path:
    raw = env.get("HOME")
    return Path(raw).expanduser() if raw else Path.home()


def _resolve_registry_path(path: Path | str | None = None, *,
                           env: Mapping[str, str] | None = None) -> Path:
    """Path to the per-user homes registry JSON file."""
    if path is not None:
        return Path(path).expanduser()
    environ = os.environ if env is None else env
    override = environ.get(REGISTRY_ENV)
    if override:
        return Path(override).expanduser()
    xdg = environ.get("XDG_CONFIG_HOME")
    if xdg:
        xdg_path = Path(xdg).expanduser()
        if xdg_path.is_absolute():
            return xdg_path / "cluster" / "homes.json"
    return _user_home(environ) / ".config" / "cluster" / "homes.json"


def registry_path(path: Path | str | None = None, *,
                  env: Mapping[str, str] | None = None) -> Path:
    """Path to the per-user homes registry JSON file."""
    return _resolve_registry_path(path, env=env)


def _lock_path(path: Path) -> Path:
    return path.with_name(f"{path.name}.lock")


@contextlib.contextmanager
def _locked(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = _lock_path(path)
    with open(lock, "a") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _extract_homes(raw: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(raw, dict):
        return {}
    if isinstance(raw.get("homes"), dict):
        source = raw["homes"]
    elif "version" in raw and "homes" in raw:
        return {}
    else:
        # Also accept a bare `{home_path: entry}` mapping if written directly.
        source = raw
    out: dict[str, dict[str, Any]] = {}
    for key, value in source.items():
        if isinstance(key, str) and isinstance(value, dict):
            out[key] = value
    return out


def _read_homes_unlocked(path: Path) -> dict[str, dict[str, Any]]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    if not text.strip():
        return {}
    try:
        parsed = json.loads(text)
    except ValueError:
        return {}
    return _extract_homes(parsed)


def _write_homes_unlocked(path: Path, homes: dict[str, dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({"version": SCHEMA_VERSION, "homes": homes},
                         indent=2, sort_keys=True) + "\n"
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise


def load_registry(registry_path: Path | str | None = None, *,
                  env: Mapping[str, str] | None = None) -> dict[str, dict[str, Any]]:
    """Load the per-user registry keyed by resolved cluster home path.

    Returns `{}` when the file is missing, unreadable, or corrupt.
    """
    return _read_homes_unlocked(_resolve_registry_path(registry_path, env=env))


def _tokenize_cmd(cmd: str | Sequence[str] | None) -> list[str]:
    if cmd is None:
        return []
    if isinstance(cmd, str):
        text = cmd.strip()
        if not text:
            return []
        try:
            return shlex.split(text)
        except ValueError:
            return text.split()
    return [str(a) for a in cmd if str(a)]


def _clean_program_name(token: str) -> str:
    base = os.path.basename(token.rstrip("/"))
    for ext in (".py", ".sh", ".zsh", ".bash"):
        if base.endswith(ext) and len(base) > len(ext):
            base = base[:-len(ext)]
    return base.lower()


def _is_interpreter(name: str) -> bool:
    return name in _INTERPRETERS or bool(_PYTHON_BIN.match(name))


def _command_program(cmd: str | Sequence[str] | None) -> str | None:
    """Return the main non-interpreter program invoked by `cmd` (e.g. `'cluster'` or `'jarvis'`)."""
    tokens = _tokenize_cmd(cmd)
    if not tokens:
        return None
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--":
            i += 1
            continue
        if tok.startswith("-"):
            if tok in ("-c", "-lc") and i + 1 < len(tokens):
                # Shell wrapper: inspect the inner command string.
                inner = _command_program(tokens[i + 1])
                if inner:
                    return inner
                i += 2
                continue
            if tok == "-m" and i + 1 < len(tokens):
                mod = tokens[i + 1].split(".", 1)[0].lower()
                if mod:
                    return mod
            i += 1
            continue
        if "=" in tok and not tok.startswith("/") and i == 0:
            i += 1
            continue
        name = _clean_program_name(tok)
        if not name:
            i += 1
            continue
        if name == "env":
            i += 1
            while i < len(tokens) and (
                tokens[i].startswith("-") or ("=" in tokens[i] and not tokens[i].startswith("/"))
            ):
                i += 1
            continue
        if name in ("sh", "bash", "zsh", "dash", "ksh", "fish"):
            i += 1
            continue
        if _PYTHON_BIN.match(name):
            i += 1
            while i < len(tokens) and tokens[i].startswith("-"):
                if tokens[i] == "-m" and i + 1 < len(tokens):
                    return tokens[i + 1].split(".", 1)[0].lower()
                if tokens[i] in ("-c", "-W", "-X") and i + 1 < len(tokens):
                    i += 2
                    continue
                i += 1
            if i < len(tokens):
                return _clean_program_name(tokens[i])
            return None
        if name == "uv":
            i += 1
            while i < len(tokens) and (
                tokens[i].startswith("-") or tokens[i] in ("run", "tool")
            ):
                i += 1
            continue
        if _is_interpreter(name):
            i += 1
            continue
        return name
    return None


def _label_vendor(label: str) -> str | None:
    """Extract vendor/installer stem from a launchd label or systemd unit name."""
    low = label.lower()
    dots = [p for p in low.split(".") if p]
    if len(dots) >= 2 and dots[0] in _RDNS_TLDS:
        return dots[1]
    parts = [p for p in _UNIT_TOKEN_SPLIT.split(low) if p]
    return parts[0] if parts else None


def _is_cluster_label(label: str) -> bool:
    """True when a launchd label belongs to cluster itself rather than an external wrapper."""
    low = label.lower()
    if low in units.KINDS or low.startswith(("cluster-", "cluster.", "agentic-cluster")):
        return True
    dots = [p for p in low.split(".") if p]
    if len(dots) >= 2 and dots[0] in _RDNS_TLDS and dots[1] in _CLUSTER_NAMES:
        return True
    return False


def _infer_wrapper_installer(name: str | None, *,
                             program_args: Sequence[str] | None = None,
                             parent_cmd: str | Sequence[str] | None = None) -> str:
    """Infer a wrapper installer name from program args, unit/label name, or parent command."""
    prog = _command_program(program_args)
    if prog and prog not in _CLUSTER_NAMES:
        return prog
    if name:
        vendor = _label_vendor(name)
        if vendor and vendor not in _CLUSTER_NAMES:
            return vendor
    parent_prog = _command_program(parent_cmd)
    if parent_prog and parent_prog not in _CLUSTER_NAMES:
        return parent_prog
    return "unknown"


def _read_parent_cmdline() -> list[str] | None:
    """Best-effort Linux `/proc/<ppid>/cmdline` read without spawning any subprocess."""
    try:
        raw = Path(f"/proc/{os.getppid()}/cmdline").read_bytes()
    except OSError:
        return None
    parts = [a.decode(errors="replace") for a in raw.rstrip(b"\0").split(b"\0") if a]
    return parts or None


def launch_agents_root(launch_agents_dir: Path | str | None = None, *,
                       env: Mapping[str, str] | None = None) -> Path:
    if launch_agents_dir is not None:
        return Path(launch_agents_dir).expanduser()
    environ = os.environ if env is None else env
    return _user_home(environ) / "Library" / "LaunchAgents"


def _plist_path_str(path: Path) -> str:
    """Canonical path preserving a symlinked plist filename while resolving parent symlinks."""
    try:
        return str(path.parent.resolve() / path.name)
    except OSError:
        return str(path)


def _read_plist(path: Path) -> dict[str, Any] | None:
    try:
        with open(path, "rb") as fh:
            data = plistlib.load(fh)
    except (OSError, plistlib.InvalidFileException, ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def find_launchd_plist(
    label: str,
    launch_agents_dir: Path | str | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> tuple[str | None, dict[str, Any] | None]:
    """Locate the LaunchAgent plist matching `Label == label` under `launch_agents_dir`.

    Returns `(plist_path, parsed_plist)` or `(None, None)`.
    """
    if not label:
        return None, None
    agents_dir = launch_agents_root(launch_agents_dir, env=env)
    direct = agents_dir / f"{label}.plist"
    if direct.is_file():
        data = _read_plist(direct)
        if data is not None and data.get("Label") == label:
            return _plist_path_str(direct), data
    try:
        candidates = sorted(agents_dir.glob("*.plist"))
    except OSError:
        return None, None
    for candidate in candidates:
        if candidate == direct:
            continue
        data = _read_plist(candidate)
        if data is not None and data.get("Label") == label:
            return _plist_path_str(candidate), data
    return None, None


def _plist_program_args(plist_data: Mapping[str, Any] | None) -> list[str]:
    if not plist_data:
        return []
    args = plist_data.get("ProgramArguments")
    if isinstance(args, list) and args:
        return [str(a) for a in args]
    prog = plist_data.get("Program")
    if isinstance(prog, str) and prog:
        return [prog]
    return []


def _xpc_launchd_label(env: Mapping[str, str]) -> str | None:
    label = (env.get("XPC_SERVICE_NAME") or "").strip()
    if not label or label == "0" or label.startswith("application."):
        return None
    return label


def detect_service(
    kind: str,
    env: Mapping[str, str] | None = None,
    cgroup_text: str | None = None,
    launch_agents_dir: Path | str | None = None,
    parent_cmd: str | Sequence[str] | None = None,
) -> DetectedService:
    """Detect whether this process runs under systemd, launchd, or neither.

    - Linux / systemd: reads `/proc/self/cgroup` (or `cgroup_text`) via `units.own_systemd_unit`.
      Standard cluster units (`cluster-supervisor`, `cluster-client`, `cluster-ui`) are
      `owned=True, installer="cluster"`; any other `.service` unit is `owned=False` with
      `installer` inferred from the unit name or `parent_cmd`.
    - macOS / launchd: reads `XPC_SERVICE_NAME` (ignoring unset, `"0"`, and `"application."`
      GUI app prefixes) and scans `Library/LaunchAgents/*.plist` (or `launch_agents_dir`) for
      matching `Label`. Wrapper labels (such as `com.jarvis.*`) or wrapper `ProgramArguments`
      yield `owned=False` and the inferred wrapper installer.
    """
    environ = os.environ if env is None else env

    # 1. Explicit cgroup_text always tests systemd first.
    unit: str | None = None
    if cgroup_text is not None:
        unit = units.own_systemd_unit(cgroup_text)

    # 2. Launchd via XPC_SERVICE_NAME (works on both macOS and Linux test hosts).
    label = _xpc_launchd_label(environ) if unit is None else None
    if unit is None and label is not None:
        plist_path, plist_data = find_launchd_plist(
            label, launch_agents_dir=launch_agents_dir, env=environ)
        prog_args = _plist_program_args(plist_data)
        prog = _command_program(prog_args)
        wrapper_prog = prog if (prog and prog not in _CLUSTER_NAMES) else None
        if wrapper_prog is not None:
            return DetectedService(
                kind=kind, manager="launchd", name=label, plist=plist_path,
                installer=wrapper_prog, owned=False)
        if not _is_cluster_label(label):
            installer = _infer_wrapper_installer(
                label, program_args=prog_args, parent_cmd=parent_cmd)
            return DetectedService(
                kind=kind, manager="launchd", name=label, plist=plist_path,
                installer=installer, owned=False)
        parent_prog = _command_program(parent_cmd)
        if parent_prog and parent_prog not in _CLUSTER_NAMES:
            return DetectedService(
                kind=kind, manager="launchd", name=label, plist=plist_path,
                installer=parent_prog, owned=False)
        return DetectedService(
            kind=kind, manager="launchd", name=label, plist=plist_path,
            installer="cluster", owned=True)

    # 3. Live Linux cgroup fallback when no explicit cgroup_text was supplied.
    if unit is None and cgroup_text is None and sys.platform.startswith("linux"):
        unit = units.own_systemd_unit()

    if unit is not None:
        if unit in units.KINDS:
            return DetectedService(
                kind=kind, manager="systemd", name=unit, plist=None,
                installer="cluster", owned=True)
        effective_parent = parent_cmd if parent_cmd is not None else (
            _read_parent_cmdline() if cgroup_text is None else None)
        installer = _infer_wrapper_installer(unit, parent_cmd=effective_parent)
        return DetectedService(
            kind=kind, manager="systemd", name=unit, plist=None,
            installer=installer, owned=False)

    # 4. Unmanaged process (started manually or by an unknown wrapper outside systemd/launchd).
    parent_prog = _command_program(parent_cmd)
    if parent_prog and parent_prog not in _CLUSTER_NAMES:
        return DetectedService(
            kind=kind, manager="none", name=None, plist=None,
            installer=parent_prog, owned=False)
    return DetectedService(
        kind=kind, manager="none", name=None, plist=None,
        installer="cluster", owned=True)


def _resolve_binary(binary: str | None) -> str | None:
    if binary:
        return os.path.abspath(os.path.expanduser(binary))
    try:
        return resolve_cluster_bin(None)
    except VerbError:
        a0 = sys.argv[0] if sys.argv else ""
        if a0 and os.path.basename(a0) == "cluster":
            cand = os.path.abspath(a0)
            if os.path.isfile(cand):
                return cand
        return None


def _pick_home_manager(services: Mapping[str, Mapping[str, Any]],
                       fallback: DetectedService) -> tuple[str, str]:
    """Choose home-level `(manager, installer)`: prefer a managed supervisor, then any managed
    service, so a hand-run `cluster ui` never clobbers a launchd/systemd home entry."""
    sup = services.get("supervisor")
    if isinstance(sup, Mapping) and sup.get("manager") in ("systemd", "launchd"):
        return str(sup["manager"]), str(sup.get("installer") or "cluster")
    for k in KINDS:
        svc = services.get(k)
        if isinstance(svc, Mapping) and svc.get("manager") in ("systemd", "launchd"):
            return str(svc["manager"]), str(svc.get("installer") or "cluster")
    return fallback.manager, fallback.installer


def register_service(
    kind: str,
    home: Path | str | None = None,
    *,
    binary: str | None = None,
    registry_path: Path | str | None = None,
    pid: int | None = None,
    env: Mapping[str, str] | None = None,
    cgroup_text: str | None = None,
    launch_agents_dir: Path | str | None = None,
    parent_cmd: str | Sequence[str] | None = None,
    detected: DetectedService | None = None,
    now: float | None = None,
) -> dict[str, Any] | None:
    """Register `kind` (`supervisor`, `client`, `ui`) for `home` in the per-user registry.

    Never raises on `OSError` so service startup is unaffected if the config directory is
    unwritable. Returns the updated home entry, or `None` if writing failed.
    """
    if kind not in KINDS:
        raise ValueError(f"unknown service kind {kind!r}")
    reg_file = _resolve_registry_path(registry_path, env=env)
    home_str = str(layout.home_dir(Path(home) if home is not None else None))
    bin_path = _resolve_binary(binary)
    det = detected if detected is not None else detect_service(
        kind, env=env, cgroup_text=cgroup_text,
        launch_agents_dir=launch_agents_dir, parent_cmd=parent_cmd)
    ts = time.time() if now is None else now
    proc_pid = os.getpid() if pid is None else pid
    svc_entry: dict[str, Any] = {
        "name": det.name,
        "manager": det.manager,
        "plist": det.plist,
        "installer": det.installer,
        "owned": det.owned,
        "binary": bin_path,
        "pid": proc_pid,
        "updated_at": ts,
    }
    try:
        with _locked(reg_file):
            homes = _read_homes_unlocked(reg_file)
            existing = homes.get(home_str)
            services: dict[str, Any] = {}
            if isinstance(existing, dict) and isinstance(existing.get("services"), dict):
                services = dict(existing["services"])
            services[kind] = svc_entry
            mgr, inst = _pick_home_manager(services, det)
            prev_bin = existing.get("binary") if isinstance(existing, dict) else None
            entry: dict[str, Any] = {
                "home": home_str,
                "binary": bin_path or prev_bin,
                "manager": mgr,
                "installer": inst,
                "services": services,
                "updated_at": ts,
            }
            homes[home_str] = entry
            _write_homes_unlocked(reg_file, homes)
            return entry
    except OSError:
        return None


def unregister_home(
    home: Path | str,
    *,
    registry_path: Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> bool:
    """Remove `home` from the per-user registry. Returns True if an entry was removed."""
    reg_file = _resolve_registry_path(registry_path, env=env)
    home_str = str(layout.home_dir(Path(home)))
    raw_str = str(Path(home).expanduser())
    try:
        with _locked(reg_file):
            homes = _read_homes_unlocked(reg_file)
            removed = homes.pop(home_str, None) is not None
            if not removed and raw_str != home_str:
                removed = homes.pop(raw_str, None) is not None
            if removed:
                _write_homes_unlocked(reg_file, homes)
            return removed
    except OSError:
        return False


def prune_registry(
    *,
    registry_path: Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> list[str]:
    """Drop registry entries whose home directory no longer exists on disk."""
    reg_file = _resolve_registry_path(registry_path, env=env)
    try:
        with _locked(reg_file):
            homes = _read_homes_unlocked(reg_file)
            gone = [key for key in sorted(homes) if not Path(key).exists()]
            if gone:
                for key in gone:
                    homes.pop(key, None)
                _write_homes_unlocked(reg_file, homes)
            return gone
    except OSError:
        return []


#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
