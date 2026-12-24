# cluster hook protocol 1
"""Per-home Linux cgroup v2 resource limits configured via `$CLUSTER_HOME/resources.toml`.

Places cluster workloads in a single per-home systemd user slice (`cluster-<hash>.slice`)
with aggregate resource limits (`MemoryMax`, `MemoryHigh`, `MemorySwapMax`, `CPUQuota`,
`TasksMax`). On macOS (and other non-Linux platforms without cgroup v2), limits enforce
nothing and report status `"configured, unenforced"`.

Store-free on purpose: imports only the standard library, `cluster.layout`, and
`cluster.units`.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import tomllib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from . import layout, units

FILE = "resources.toml"
STATE_FILE = "resources-slice.json"
BACKEND_SYSTEMD = "systemd-cgroup-v2"

STATUS_UNCONFIGURED = "unconfigured"
STATUS_ENFORCED = "enforced"
STATUS_UNENFORCED = "configured, unenforced"
STATUS_INVALID = "invalid"

DARWIN_UNENFORCED_REASON = "macOS does not support cgroups; limits are configured, unenforced"
NOT_APPLIED_REASON = "slice limits not yet applied by supervisor"
DEFAULT_TIMEOUT_S = 10.0
DEFAULT_BOOT_ID_PATH = Path("/proc/sys/kernel/random/boot_id")
DEFAULT_SCOPE_PROBE_S = 3.0
_SCOPE_PROBE_INTERVAL_S = 0.02

RunCallable = Callable[[Sequence[str], float | None], tuple[int, str, str]]

_VALID_KEYS = frozenset(
    {"memory_max", "memory_high", "memory_swap_max", "cpu_quota", "tasks_max"}
)
_PERCENT_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)%")
_SIZE_RE = re.compile(r"([0-9]+)(b|k|m|g|t|kib|mib|gib|tib)?", re.IGNORECASE)
_KIND_UNSAFE_RE = re.compile(r"[^a-z0-9-]+")

_UNIT_MULTIPLIERS: dict[str, int] = {
    "": 1,
    "b": 1,
    "k": 1024,
    "kib": 1024,
    "m": 1024**2,
    "mib": 1024**2,
    "g": 1024**3,
    "gib": 1024**3,
    "t": 1024**4,
    "tib": 1024**4,
}
_UNIT_CANONICAL: dict[str, str] = {
    "": "",
    "b": "",
    "k": "K",
    "kib": "K",
    "m": "M",
    "mib": "M",
    "g": "G",
    "gib": "G",
    "t": "T",
    "tib": "T",
}


class ResourceConfigError(ValueError):
    """Raised when `$CLUSTER_HOME/resources.toml` cannot be read, parsed, or validated."""


@dataclass(frozen=True)
class ResourceLimits:
    """Validated per-home resource limits from `$CLUSTER_HOME/resources.toml`."""

    memory_max: str | None = None
    memory_high: str | None = None
    memory_swap_max: str | None = None
    cpu_quota: str | None = None
    tasks_max: int | None = None

    @property
    def configured(self) -> bool:
        """True when at least one resource limit is set."""
        return any(
            v is not None
            for v in (
                self.memory_max,
                self.memory_high,
                self.memory_swap_max,
                self.cpu_quota,
                self.tasks_max,
            )
        )

    def as_dict(self) -> dict[str, str | int]:
        """Non-None limit fields in stable key order."""
        out: dict[str, str | int] = {}
        if self.memory_max is not None:
            out["memory_max"] = self.memory_max
        if self.memory_high is not None:
            out["memory_high"] = self.memory_high
        if self.memory_swap_max is not None:
            out["memory_swap_max"] = self.memory_swap_max
        if self.cpu_quota is not None:
            out["cpu_quota"] = self.cpu_quota
        if self.tasks_max is not None:
            out["tasks_max"] = self.tasks_max
        return out

    def config_hash(self) -> str:
        """Deterministic SHA-256 hex digest of the canonical JSON of `as_dict()`."""
        canonical = json.dumps(self.as_dict(), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def required_controllers(self) -> tuple[str, ...]:
        """Sorted unique cgroup v2 controllers required to enforce these limits."""
        needed: set[str] = set()
        if (
            self.memory_max is not None
            or self.memory_high is not None
            or self.memory_swap_max is not None
        ):
            needed.add("memory")
        if self.cpu_quota is not None:
            needed.add("cpu")
        if self.tasks_max is not None:
            needed.add("pids")
        return tuple(sorted(needed))

    def systemd_properties(self) -> list[str]:
        """`systemctl set-property` key=value arguments for this limit set.

        Includes accounting flags when configured, and emits empty values (e.g.
        `MemoryHigh=`) for unset keys so removed limits are cleared on the live slice.
        """
        props: list[str] = []
        if self.configured:
            props.extend(["MemoryAccounting=yes", "CPUAccounting=yes", "TasksAccounting=yes"])
        props.extend(
            [
                f"MemoryMax={'' if self.memory_max is None else self.memory_max}",
                f"MemoryHigh={'' if self.memory_high is None else self.memory_high}",
                f"MemorySwapMax={'' if self.memory_swap_max is None else self.memory_swap_max}",
                f"CPUQuota={'' if self.cpu_quota is None else self.cpu_quota}",
                f"TasksMax={'' if self.tasks_max is None else self.tasks_max}",
            ]
        )
        return props


def _home_dir(home: Path | str | None = None) -> Path:
    h = Path(home) if isinstance(home, str) else home
    return layout.home_dir(h)


def path(home: Path | str | None = None) -> Path:
    """Path to `$CLUSTER_HOME/resources.toml`."""
    return _home_dir(home) / FILE


def state_path(home: Path | str | None = None) -> Path:
    """Path to `$CLUSTER_HOME/run/resources-slice.json`."""
    return _home_dir(home) / "run" / STATE_FILE


def slice_name(home: Path | str | None = None) -> str:
    """Deterministic per-home systemd user slice name: `cluster-<8-hex>.slice`."""
    resolved = _home_dir(home)
    digest = hashlib.sha256(str(resolved).encode("utf-8")).hexdigest()[:8]
    return f"cluster-{digest}.slice"


def _format_decimal(value: Decimal) -> str:
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def _parse_memory(
    key: str,
    value: Any,
    *,
    allow_zero: bool,
    allow_percent: bool,
) -> tuple[str | None, str | None, int | Decimal | None]:
    """Validate and canonicalize a memory limit.

    Returns `(canonical_str, kind, comparable_value)` where `kind` is `"bytes"`,
    `"percent"`, or `None` when `value` is `None`.
    """
    if value is None:
        return None, None, None
    if isinstance(value, bool):
        raise ResourceConfigError(f"{key} must not be a boolean")
    if isinstance(value, int):
        if allow_zero:
            if value < 0:
                raise ResourceConfigError(f"{key} must be >= 0")
            return ("0", "bytes", 0) if value == 0 else (str(value), "bytes", value)
        if value <= 0:
            raise ResourceConfigError(f"{key} must be > 0")
        return str(value), "bytes", value
    if not isinstance(value, str):
        raise ResourceConfigError(
            f"{key} must be an integer byte count or size string, not {type(value).__name__}"
        )
    if not value or any(ch.isspace() for ch in value):
        raise ResourceConfigError(f"{key} must not be empty or contain whitespace: {value!r}")

    pct_match = _PERCENT_RE.fullmatch(value)
    if pct_match is not None:
        if not allow_percent:
            raise ResourceConfigError(f"{key} does not accept percentage values: {value!r}")
        try:
            pct = Decimal(pct_match.group(1))
        except InvalidOperation as exc:
            raise ResourceConfigError(f"{key} has invalid percentage: {value!r}") from exc
        if pct <= 0 or pct > 100:
            raise ResourceConfigError(f"{key} percentage must be in (0, 100]: {value!r}")
        return f"{_format_decimal(pct)}%", "percent", pct

    size_match = _SIZE_RE.fullmatch(value)
    if size_match is None:
        raise ResourceConfigError(f"{key} has invalid size value: {value!r}")
    amount = int(size_match.group(1))
    suffix = (size_match.group(2) or "").lower()
    if amount == 0:
        if not allow_zero:
            raise ResourceConfigError(f"{key} must be > 0: {value!r}")
        return "0", "bytes", 0
    total_bytes = amount * _UNIT_MULTIPLIERS[suffix]
    canon_suffix = _UNIT_CANONICAL[suffix]
    return f"{amount}{canon_suffix}", "bytes", total_bytes


def _parse_cpu_quota(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ResourceConfigError("cpu_quota must not be a boolean")
    if isinstance(value, int):
        if value <= 0:
            raise ResourceConfigError("cpu_quota must be > 0")
        return f"{value}%"
    if isinstance(value, float):
        if not math.isfinite(value) or value <= 0:
            raise ResourceConfigError("cpu_quota must be a finite number > 0")
        return f"{_format_decimal(Decimal(str(value)))}%"
    if not isinstance(value, str):
        raise ResourceConfigError(
            f"cpu_quota must be a positive number or percentage string, not {type(value).__name__}"
        )
    if not value or any(ch.isspace() for ch in value):
        raise ResourceConfigError(f"cpu_quota must not be empty or contain whitespace: {value!r}")
    match = _PERCENT_RE.fullmatch(value)
    if match is None:
        raise ResourceConfigError(
            f"cpu_quota string must be a positive percentage like '200%': {value!r}"
        )
    try:
        pct = Decimal(match.group(1))
    except InvalidOperation as exc:
        raise ResourceConfigError(f"cpu_quota has invalid percentage: {value!r}") from exc
    if pct <= 0:
        raise ResourceConfigError(f"cpu_quota must be > 0: {value!r}")
    return f"{_format_decimal(pct)}%"


def _parse_tasks_max(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ResourceConfigError("tasks_max must be an integer >= 1")
    return value


def parse(raw: Mapping[str, Any]) -> ResourceLimits:
    """Validate and canonicalize a parsed TOML mapping into `ResourceLimits`."""
    if not isinstance(raw, Mapping):
        raise ResourceConfigError("resources configuration must be a TOML table")
    unknown = set(raw) - _VALID_KEYS
    if unknown:
        raise ResourceConfigError(f"unknown keys in resources config: {', '.join(sorted(unknown))}")

    mem_max, mem_max_kind, mem_max_val = _parse_memory(
        "memory_max", raw.get("memory_max"), allow_zero=False, allow_percent=True
    )
    mem_high, mem_high_kind, mem_high_val = _parse_memory(
        "memory_high", raw.get("memory_high"), allow_zero=False, allow_percent=True
    )
    mem_swap, _, _ = _parse_memory(
        "memory_swap_max", raw.get("memory_swap_max"), allow_zero=True, allow_percent=False
    )
    cpu_quota = _parse_cpu_quota(raw.get("cpu_quota"))
    tasks_max = _parse_tasks_max(raw.get("tasks_max"))

    if (
        mem_high_kind is not None
        and mem_max_kind is not None
        and mem_high_kind == mem_max_kind
        and mem_high_val is not None
        and mem_max_val is not None
        and mem_high_val > mem_max_val
    ):
        raise ResourceConfigError(
            f"memory_high ({mem_high}) must not exceed memory_max ({mem_max})"
        )

    return ResourceLimits(
        memory_max=mem_max,
        memory_high=mem_high,
        memory_swap_max=mem_swap,
        cpu_quota=cpu_quota,
        tasks_max=tasks_max,
    )


def load(home: Path | str | None = None) -> ResourceLimits:
    """Load `$CLUSTER_HOME/resources.toml`; returns empty `ResourceLimits()` if absent."""
    cfg_path = path(home)
    try:
        text = cfg_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ResourceLimits()
    except (OSError, UnicodeDecodeError) as exc:
        raise ResourceConfigError(f"{cfg_path}: {exc}") from exc
    try:
        raw = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ResourceConfigError(f"{cfg_path}: {exc}") from exc
    return parse(raw)


def _parse_proc_cgroup_rel(proc_cgroup: Path) -> str | None:
    """Extract the relative path from the cgroup v2 `0::<rel>` line in `proc_cgroup`."""
    try:
        text = proc_cgroup.read_text(encoding="utf-8")
    except OSError:
        return None
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("0::"):
            return stripped[3:].strip()
    return None


def _safe_cgroup_path(cgroup_root: Path, rel: str) -> Path | None:
    """Join `rel` under `cgroup_root`, rejecting any `..` traversal."""
    parts = [p for p in rel.split("/") if p]
    if any(p == ".." for p in parts):
        return None
    return cgroup_root.joinpath(*parts) if parts else cgroup_root


def delegated_controllers(
    *,
    cgroup_root: Path = Path("/sys/fs/cgroup"),
    proc_cgroup: Path = Path("/proc/self/cgroup"),
    uid: int | None = None,
) -> tuple[bool, frozenset[str], str | None]:
    """Inspect Linux cgroup v2 unified hierarchy and user-manager delegated controllers.

    Returns `(available, controllers, error_reason)`.
    """
    root_controllers = cgroup_root / "cgroup.controllers"
    if not root_controllers.is_file():
        return False, frozenset(), f"cgroup v2 unified hierarchy not available at {cgroup_root}"

    resolved_uid = os.getuid() if uid is None else uid
    user_service_name = f"user@{resolved_uid}.service"
    user_slice_name = f"user-{resolved_uid}.slice"
    fallback_dir = cgroup_root / "user.slice" / user_slice_name / user_service_name

    target_dir: Path | None = None
    parsed_dir: Path | None = None
    rel = _parse_proc_cgroup_rel(proc_cgroup)
    if rel is not None:
        parsed_dir = _safe_cgroup_path(cgroup_root, rel)
        if parsed_dir is not None:
            cur = parsed_dir
            while cur != cgroup_root and cur != cur.parent:
                if cur.name == user_service_name and (cur / "cgroup.controllers").is_file():
                    target_dir = cur
                    break
                cur = cur.parent

    if target_dir is None and (fallback_dir / "cgroup.controllers").is_file():
        target_dir = fallback_dir

    if target_dir is None and parsed_dir is not None and parsed_dir != cgroup_root:
        rel_parts = parsed_dir.relative_to(cgroup_root).parts
        if ("user.slice" in rel_parts or user_slice_name in rel_parts) and (
            parsed_dir / "cgroup.controllers"
        ).is_file():
            target_dir = parsed_dir

    if target_dir is None:
        return (
            False,
            frozenset(),
            f"user cgroup delegation directory not found under {cgroup_root} "
            f"(expected {user_service_name})",
        )

    ctrl_file = target_dir / "cgroup.controllers"
    try:
        tokens = ctrl_file.read_text(encoding="utf-8").split()
    except OSError as exc:
        return False, frozenset(), f"failed to read {ctrl_file}: {exc}"
    return True, frozenset(tokens), None


def _user_service_cgroup_dir(
    *,
    cgroup_root: Path = Path("/sys/fs/cgroup"),
    proc_cgroup: Path = Path("/proc/self/cgroup"),
    uid: int | None = None,
) -> Path | None:
    """Locate the `user@<uid>.service` cgroup directory if present."""
    resolved_uid = os.getuid() if uid is None else uid
    user_service_name = f"user@{resolved_uid}.service"
    rel = _parse_proc_cgroup_rel(proc_cgroup)
    if rel is not None:
        parsed_dir = _safe_cgroup_path(cgroup_root, rel)
        if parsed_dir is not None:
            cur = parsed_dir
            while cur != cgroup_root and cur != cur.parent:
                if cur.name == user_service_name and cur.is_dir():
                    return cur
                cur = cur.parent
    fallback_dir = cgroup_root / "user.slice" / f"user-{resolved_uid}.slice" / user_service_name
    if fallback_dir.is_dir():
        return fallback_dir
    return None


def current_manager_identity(
    *,
    boot_id_path: Path = DEFAULT_BOOT_ID_PATH,
    runtime_dir: Path | str | None = None,
    cgroup_root: Path = Path("/sys/fs/cgroup"),
    proc_cgroup: Path = Path("/proc/self/cgroup"),
    uid: int | None = None,
) -> tuple[str | None, str | None]:
    """Identify the live kernel boot and systemd user-manager instance.

    Returns `(boot_id, manager_id)`. Either element is `None` when unreadable or absent.
    """
    boot_id: str | None = None
    try:
        raw_boot = boot_id_path.read_text(encoding="utf-8").strip()
        if raw_boot:
            boot_id = raw_boot
    except (OSError, UnicodeDecodeError):
        boot_id = None

    resolved_uid = os.getuid() if uid is None else uid
    if runtime_dir is None:
        env_rt = os.environ.get("XDG_RUNTIME_DIR")
        rt_path = Path(env_rt) if env_rt else Path(f"/run/user/{resolved_uid}")
    else:
        rt_path = Path(runtime_dir)

    manager_id: str | None = None
    priv_sock = rt_path / "systemd" / "private"
    try:
        st = priv_sock.stat()
        manager_id = f"sock:{st.st_dev}:{st.st_ino}:{st.st_ctime_ns}"
    except OSError:
        cg_dir = _user_service_cgroup_dir(
            cgroup_root=cgroup_root, proc_cgroup=proc_cgroup, uid=resolved_uid
        )
        if cg_dir is not None:
            try:
                st = cg_dir.stat()
                manager_id = f"cg:{st.st_dev}:{st.st_ino}:{st.st_ctime_ns}"
            except OSError:
                manager_id = None

    return boot_id, manager_id


def _lifetime_mismatch_reason(
    state: Mapping[str, Any],
    live_boot_id: str | None,
    live_manager_id: str | None,
) -> str | None:
    """Return a path-free reason when `state` is not valid for the live user-manager
    lifetime, or `None` when both live IDs are non-empty and match `state`."""
    if not live_boot_id or not live_manager_id:
        return (
            "systemd user-manager lifetime could not be verified; "
            "slice limits not verified as enforced"
        )
    marker_boot = state.get("boot_id")
    marker_mgr = state.get("manager_id")
    if (
        not isinstance(marker_boot, str)
        or not marker_boot
        or not isinstance(marker_mgr, str)
        or not marker_mgr
    ):
        return (
            "slice marker lacks boot or user-manager identity; "
            "slice limits not yet re-applied by supervisor"
        )
    if marker_boot != live_boot_id:
        return (
            "slice marker is from a previous boot; "
            "slice limits not yet re-applied by supervisor"
        )
    if marker_mgr != live_manager_id:
        return (
            "slice marker is from a previous systemd user-manager instance; "
            "slice limits not yet re-applied by supervisor"
        )
    return None


def _matching_scope_error(
    state: Mapping[str, Any] | None,
    *,
    config_hash: str,
    slice_unit: str,
    boot_id: str | None,
    manager_id: str | None,
) -> dict[str, Any] | None:
    """Return the recorded `scope_error` dict if it matches the current `(config_hash,
    slice_unit, boot_id, manager_id)` lifetime, else `None`."""
    if not isinstance(state, Mapping):
        return None
    err = state.get("scope_error")
    if not isinstance(err, dict):
        return None
    reason = err.get("reason")
    if not isinstance(reason, str) or not reason:
        return None
    if err.get("config_hash") != config_hash or err.get("slice") != slice_unit:
        return None
    if boot_id is None or manager_id is None:
        return None
    if err.get("boot_id") != boot_id or err.get("manager_id") != manager_id:
        return None
    return err


def _default_run(argv: Sequence[str], timeout: float | None = None) -> tuple[int, str, str]:
    """Run `argv` via `subprocess.run`, returning `(rc, stdout, stderr)` without raising."""
    try:
        proc = subprocess.run(list(argv), capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return 124, "", f"timed out after {int(timeout or 0)} s"
    except OSError as exc:
        return 127, "", str(exc)
    return proc.returncode, proc.stdout, proc.stderr


def _read_state(marker: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write_state(marker: Path, payload: dict[str, Any]) -> None:
    tmp = marker.with_name(f".{marker.name}.{os.getpid()}.{threading.get_ident()}")
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(payload, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, marker)
    except OSError:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)


def _remove_state(marker: Path) -> None:
    with contextlib.suppress(OSError):
        marker.unlink(missing_ok=True)


def _status_dict(
    *,
    config_path: Path,
    configured: bool,
    status: str,
    enforced: bool,
    backend: str | None,
    slice_unit: str | None,
    limits: dict[str, str | int],
    reason: str | None,
) -> dict[str, Any]:
    return {
        "config_path": str(config_path),
        "configured": configured,
        "status": status,
        "enforced": enforced,
        "backend": backend,
        "slice": slice_unit,
        "limits": limits,
        "reason": reason,
    }


def _check_linux_prereqs(
    limits: ResourceLimits,
    *,
    which: Callable[[str], str | None],
    cgroup_root: Path,
    proc_cgroup: Path,
    uid: int | None,
) -> tuple[str | None, str | None, str | None]:
    """Verify `systemctl`, `systemd-run`, and required cgroup v2 delegated controllers."""
    systemctl = which("systemctl")
    systemd_run = which("systemd-run")
    missing_bins: list[str] = []
    if not systemctl:
        missing_bins.append("systemctl")
    if not systemd_run:
        missing_bins.append("systemd-run")
    if missing_bins:
        return (
            systemctl,
            systemd_run,
            f"required command(s) not found on PATH: {', '.join(missing_bins)}",
        )
    ok, delegated, cg_reason = delegated_controllers(
        cgroup_root=cgroup_root, proc_cgroup=proc_cgroup, uid=uid
    )
    if not ok:
        return systemctl, systemd_run, cg_reason or "cgroup v2 delegation unavailable"
    missing_ctrls = [c for c in limits.required_controllers() if c not in delegated]
    if missing_ctrls:
        return (
            systemctl,
            systemd_run,
            f"cgroup v2 controllers not delegated to user manager: {', '.join(missing_ctrls)}",
        )
    return systemctl, systemd_run, None


def apply(
    home: Path | str | None = None,
    *,
    platform: str | None = None,
    which: Callable[[str], str | None] = shutil.which,
    runner: RunCallable | None = None,
    cgroup_root: Path = Path("/sys/fs/cgroup"),
    proc_cgroup: Path = Path("/proc/self/cgroup"),
    boot_id_path: Path = DEFAULT_BOOT_ID_PATH,
    runtime_dir: Path | str | None = None,
    uid: int | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Apply configured per-home resource limits to the systemd user slice.

    Never raises on invalid configuration or command failure; always returns the
    canonical status dict. On macOS/non-Linux platforms, enforces nothing.
    """
    resolved_home = _home_dir(home)
    cfg_path = resolved_home / FILE
    marker = resolved_home / "run" / STATE_FILE
    plat = sys.platform if platform is None else platform
    run = _default_run if runner is None else runner

    try:
        limits = load(resolved_home)
    except ResourceConfigError as exc:
        return _status_dict(
            config_path=cfg_path,
            configured=False,
            status=STATUS_INVALID,
            enforced=False,
            backend=None,
            slice_unit=None,
            limits={},
            reason=str(exc),
        )

    if not limits.configured:
        prev = _read_state(marker)
        if (
            plat.startswith("linux")
            and prev is not None
            and (
                prev.get("enforced") is True
                or prev.get("pending_clear") is True
                or prev.get("slice_applied") is True
            )
        ):
            live_boot_id, live_manager_id = current_manager_identity(
                boot_id_path=boot_id_path,
                runtime_dir=runtime_dir,
                cgroup_root=cgroup_root,
                proc_cgroup=proc_cgroup,
                uid=uid,
            )
            prev_boot = prev.get("boot_id")
            prev_mgr = prev.get("manager_id")
            different_lifetime = (
                isinstance(prev_boot, str)
                and bool(prev_boot)
                and live_boot_id is not None
                and prev_boot != live_boot_id
            ) or (
                isinstance(prev_mgr, str)
                and bool(prev_mgr)
                and live_manager_id is not None
                and prev_mgr != live_manager_id
            )
            if different_lifetime:
                _remove_state(marker)
            else:
                raw_slice = prev.get("slice")
                prev_slice = (
                    raw_slice
                    if isinstance(raw_slice, str) and raw_slice
                    else slice_name(resolved_home)
                )
                keep_boot = prev_boot if isinstance(prev_boot, str) and prev_boot else live_boot_id
                keep_mgr = prev_mgr if isinstance(prev_mgr, str) and prev_mgr else live_manager_id
                systemctl = which("systemctl")
                if not systemctl:
                    clear_err = "systemctl not found on PATH"
                    _write_state(
                        marker,
                        {
                            "enforced": False,
                            "slice_applied": True,
                            "pending_clear": True,
                            "clear_error": clear_err,
                            "slice": prev_slice,
                            "boot_id": keep_boot,
                            "manager_id": keep_mgr,
                            "ts": time.time(),
                            "reason": clear_err,
                        },
                    )
                else:
                    rc, stdout, stderr = run(
                        [
                            systemctl,
                            "--user",
                            "set-property",
                            "--runtime",
                            prev_slice,
                            *limits.systemd_properties(),
                        ],
                        DEFAULT_TIMEOUT_S,
                    )
                    if rc == 0:
                        _remove_state(marker)
                    else:
                        detail = (stderr or stdout).strip()
                        clear_err = (
                            f"systemctl set-property clear failed (rc={rc}): {detail}"
                            if detail
                            else f"systemctl set-property clear failed (rc={rc})"
                        )
                        _write_state(
                            marker,
                            {
                                "enforced": False,
                                "slice_applied": True,
                                "pending_clear": True,
                                "clear_error": clear_err[:500],
                                "slice": prev_slice,
                                "boot_id": keep_boot,
                                "manager_id": keep_mgr,
                                "ts": time.time(),
                                "reason": clear_err[:500],
                            },
                        )
        else:
            _remove_state(marker)
        return _status_dict(
            config_path=cfg_path,
            configured=False,
            status=STATUS_UNCONFIGURED,
            enforced=False,
            backend=None,
            slice_unit=None,
            limits={},
            reason=None,
        )

    limits_dict = limits.as_dict()
    if plat == "darwin":
        _remove_state(marker)
        return _status_dict(
            config_path=cfg_path,
            configured=True,
            status=STATUS_UNENFORCED,
            enforced=False,
            backend=None,
            slice_unit=None,
            limits=limits_dict,
            reason=DARWIN_UNENFORCED_REASON,
        )

    if not plat.startswith("linux"):
        _remove_state(marker)
        return _status_dict(
            config_path=cfg_path,
            configured=True,
            status=STATUS_UNENFORCED,
            enforced=False,
            backend=None,
            slice_unit=None,
            limits=limits_dict,
            reason=f"platform {plat} does not support Linux cgroup v2; limits are configured, "
            "unenforced",
        )

    target_slice = slice_name(resolved_home)
    cfg_hash = limits.config_hash()
    live_boot_id, live_manager_id = current_manager_identity(
        boot_id_path=boot_id_path,
        runtime_dir=runtime_dir,
        cgroup_root=cgroup_root,
        proc_cgroup=proc_cgroup,
        uid=uid,
    )
    systemctl, _, prereq_err = _check_linux_prereqs(
        limits, which=which, cgroup_root=cgroup_root, proc_cgroup=proc_cgroup, uid=uid
    )
    if prereq_err is not None or systemctl is None:
        reason = prereq_err or "systemctl not found on PATH"
        _write_state(
            marker,
            {
                "enforced": False,
                "slice_applied": False,
                "config_hash": cfg_hash,
                "slice": target_slice,
                "boot_id": live_boot_id,
                "manager_id": live_manager_id,
                "limits": limits_dict,
                "ts": time.time(),
                "reason": reason[:500],
            },
        )
        return _status_dict(
            config_path=cfg_path,
            configured=True,
            status=STATUS_UNENFORCED,
            enforced=False,
            backend=None,
            slice_unit=target_slice,
            limits=limits_dict,
            reason=reason,
        )

    prev = _read_state(marker)
    if not force and prev is not None:
        active_scope_err = _matching_scope_error(
            prev,
            config_hash=cfg_hash,
            slice_unit=target_slice,
            boot_id=live_boot_id,
            manager_id=live_manager_id,
        )
        if active_scope_err is not None:
            return _status_dict(
                config_path=cfg_path,
                configured=True,
                status=STATUS_UNENFORCED,
                enforced=False,
                backend=None,
                slice_unit=target_slice,
                limits=limits_dict,
                reason=str(active_scope_err["reason"]),
            )
        if (
            prev.get("enforced") is True
            and prev.get("config_hash") == cfg_hash
            and prev.get("slice") == target_slice
            and _lifetime_mismatch_reason(prev, live_boot_id, live_manager_id) is None
        ):
            return _status_dict(
                config_path=cfg_path,
                configured=True,
                status=STATUS_ENFORCED,
                enforced=True,
                backend=BACKEND_SYSTEMD,
                slice_unit=target_slice,
                limits=limits_dict,
                reason=None,
            )

    rc, stdout, stderr = run(
        [
            systemctl,
            "--user",
            "set-property",
            "--runtime",
            target_slice,
            *limits.systemd_properties(),
        ],
        DEFAULT_TIMEOUT_S,
    )
    if rc != 0:
        detail = (stderr or stdout).strip()
        reason = (
            f"systemctl set-property failed (rc={rc}): {detail}"
            if detail
            else f"systemctl set-property failed (rc={rc})"
        )
        _write_state(
            marker,
            {
                "enforced": False,
                "slice_applied": False,
                "config_hash": cfg_hash,
                "slice": target_slice,
                "boot_id": live_boot_id,
                "manager_id": live_manager_id,
                "limits": limits_dict,
                "ts": time.time(),
                "reason": reason[:500],
            },
        )
        return _status_dict(
            config_path=cfg_path,
            configured=True,
            status=STATUS_UNENFORCED,
            enforced=False,
            backend=None,
            slice_unit=target_slice,
            limits=limits_dict,
            reason=reason,
        )

    _write_state(
        marker,
        {
            "enforced": True,
            "slice_applied": True,
            "config_hash": cfg_hash,
            "slice": target_slice,
            "boot_id": live_boot_id,
            "manager_id": live_manager_id,
            "limits": limits_dict,
            "ts": time.time(),
            "reason": None,
        },
    )
    return _status_dict(
        config_path=cfg_path,
        configured=True,
        status=STATUS_ENFORCED,
        enforced=True,
        backend=BACKEND_SYSTEMD,
        slice_unit=target_slice,
        limits=limits_dict,
        reason=None,
    )


def _sanitize_kind(kind: str) -> str:
    cleaned = _KIND_UNSAFE_RE.sub("-", kind.lower()).strip("-")
    return cleaned[:32] or "workload"


def _check_scope_prereqs(
    limits: ResourceLimits,
    *,
    which: Callable[[str], str | None],
    cgroup_root: Path,
    proc_cgroup: Path,
    uid: int | None,
) -> str | None:
    """Verify `systemd-run` and required delegated cgroup v2 controllers for scoping a
    workload into an already-applied slice. Returns `systemd-run` path or `None`."""
    systemd_run = which("systemd-run")
    if not systemd_run:
        return None
    ok, delegated, _ = delegated_controllers(
        cgroup_root=cgroup_root, proc_cgroup=proc_cgroup, uid=uid
    )
    if not ok:
        return None
    if any(c not in delegated for c in limits.required_controllers()):
        return None
    return systemd_run


def _build_scope_prefix(systemd_run: str, slice_unit: str, kind: str) -> list[str]:
    safe_kind = _sanitize_kind(kind)
    return [
        systemd_run,
        "--user",
        "--scope",
        f"--slice={slice_unit}",
        "--collect",
        "--quiet",
        f"--unit=cluster-{safe_kind}-{secrets.token_hex(4)}",
        "--",
    ]


def workload_scope_prefix(
    home: Path | str | None = None,
    *,
    kind: str = "workload",
    platform: str | None = None,
    which: Callable[[str], str | None] = shutil.which,
    runner: RunCallable | None = None,
    cgroup_root: Path = Path("/sys/fs/cgroup"),
    proc_cgroup: Path = Path("/proc/self/cgroup"),
    boot_id_path: Path = DEFAULT_BOOT_ID_PATH,
    runtime_dir: Path | str | None = None,
    uid: int | None = None,
) -> list[str]:
    """Return the `systemd-run --user --scope --slice=<slice> ... --` prefix when
    slice limits are applied on Linux, or `[]` otherwise.

    Still returns the scope prefix when:
    - limits are enforced (`result["enforced"] is True`), OR
    - the only reason `apply()` returned unenforced is a recorded `scope_error` while
      the marker confirms `slice_applied` is True for the current `(config_hash, slice,
      boot_id, manager_id)` and Linux scope prerequisites hold (so later spawns retry
      `systemd-run` and clear `scope_error` once a scoped spawn succeeds), OR
    - `resources.toml` is currently invalid (`ResourceConfigError`), while the marker
      confirms a slice was already applied in the current `(boot_id, manager_id)` lifetime
      and Linux scope prerequisites still hold (fail-safe: keep workloads inside the last
      applied cap instead of running uncapped).
    """
    result = apply(
        home,
        platform=platform,
        which=which,
        runner=runner,
        cgroup_root=cgroup_root,
        proc_cgroup=proc_cgroup,
        boot_id_path=boot_id_path,
        runtime_dir=runtime_dir,
        uid=uid,
    )
    if result["enforced"]:
        systemd_run = which("systemd-run")
        slice_unit = result["slice"]
        if not systemd_run or not slice_unit:
            return []
        return _build_scope_prefix(systemd_run, slice_unit, kind)

    plat = sys.platform if platform is None else platform
    if not plat.startswith("linux"):
        return []

    resolved_home = _home_dir(home)
    marker = resolved_home / "run" / STATE_FILE
    state = _read_state(marker)
    if (
        state is None
        or state.get("slice_applied") is not True
        or state.get("pending_clear") is True
    ):
        return []

    live_boot_id, live_manager_id = current_manager_identity(
        boot_id_path=boot_id_path,
        runtime_dir=runtime_dir,
        cgroup_root=cgroup_root,
        proc_cgroup=proc_cgroup,
        uid=uid,
    )
    if _lifetime_mismatch_reason(state, live_boot_id, live_manager_id) is not None:
        return []

    status = result["status"]
    if status == STATUS_UNENFORCED:
        try:
            limits = load(resolved_home)
        except ResourceConfigError:
            return []
        if not limits.configured:
            return []
        target_slice = slice_name(resolved_home)
        cfg_hash = limits.config_hash()
        if state.get("config_hash") != cfg_hash or state.get("slice") != target_slice:
            return []
        active_scope_err = _matching_scope_error(
            state,
            config_hash=cfg_hash,
            slice_unit=target_slice,
            boot_id=live_boot_id,
            manager_id=live_manager_id,
        )
        if active_scope_err is None or result["reason"] != str(active_scope_err["reason"]):
            return []
        systemd_run = _check_scope_prereqs(
            limits,
            which=which,
            cgroup_root=cgroup_root,
            proc_cgroup=proc_cgroup,
            uid=uid,
        )
        if not systemd_run:
            return []
        return _build_scope_prefix(systemd_run, target_slice, kind)

    if status == STATUS_INVALID:
        marker_slice = state.get("slice")
        if not isinstance(marker_slice, str) or not marker_slice:
            return []
        raw_limits = state.get("limits")
        if not isinstance(raw_limits, Mapping):
            return []
        try:
            marker_limits = parse(raw_limits)
        except ResourceConfigError:
            return []
        if not marker_limits.configured:
            return []
        systemd_run = _check_scope_prereqs(
            marker_limits,
            which=which,
            cgroup_root=cgroup_root,
            proc_cgroup=proc_cgroup,
            uid=uid,
        )
        if not systemd_run:
            return []
        return _build_scope_prefix(systemd_run, marker_slice, kind)

    return []


def note_unenforced(
    home: Path | str | None,
    reason: str,
    *,
    boot_id_path: Path = DEFAULT_BOOT_ID_PATH,
    runtime_dir: Path | str | None = None,
    cgroup_root: Path = Path("/sys/fs/cgroup"),
    proc_cgroup: Path = Path("/proc/self/cgroup"),
    uid: int | None = None,
) -> None:
    """Best-effort atomic update of `state_path` recording a `systemd-run` scope failure.

    Stores a `scope_error` object bound to the current `(config_hash, slice, boot_id,
    manager_id)` alongside `enforced=False` and `reason` so subsequent `apply()` ticks do
    not erase it. Never raises.
    """
    try:
        resolved = _home_dir(home)
        marker = resolved / "run" / STATE_FILE
        prev = _read_state(marker) or {}
        now = time.time()
        reason_str = str(reason)[:500]
        live_boot_id, live_manager_id = current_manager_identity(
            boot_id_path=boot_id_path,
            runtime_dir=runtime_dir,
            cgroup_root=cgroup_root,
            proc_cgroup=proc_cgroup,
            uid=uid,
        )
        prev_boot = prev.get("boot_id")
        prev_mgr = prev.get("manager_id")
        boot_id = (
            live_boot_id
            if live_boot_id is not None
            else (prev_boot if isinstance(prev_boot, str) and prev_boot else None)
        )
        manager_id = (
            live_manager_id
            if live_manager_id is not None
            else (prev_mgr if isinstance(prev_mgr, str) and prev_mgr else None)
        )
        raw_slice = prev.get("slice")
        target_slice = (
            raw_slice if isinstance(raw_slice, str) and raw_slice else slice_name(resolved)
        )
        cfg_hash: str | None = (
            prev["config_hash"] if isinstance(prev.get("config_hash"), str) else None
        )
        limits_dict: dict[str, str | int] | None = (
            prev["limits"] if isinstance(prev.get("limits"), dict) else None
        )
        try:
            limits = load(resolved)
            if limits.configured:
                cfg_hash = limits.config_hash()
                limits_dict = limits.as_dict()
        except ResourceConfigError:
            pass

        same_prev = (
            prev.get("boot_id") == boot_id
            and prev.get("manager_id") == manager_id
            and prev.get("slice") == target_slice
            and (cfg_hash is None or prev.get("config_hash") == cfg_hash)
        )
        slice_applied = bool(
            same_prev and (prev.get("slice_applied") is True or prev.get("enforced") is True)
        )

        payload: dict[str, Any] = dict(prev)
        payload["enforced"] = False
        payload["slice_applied"] = slice_applied
        payload["reason"] = reason_str
        payload["ts"] = now
        payload["slice"] = target_slice
        payload["boot_id"] = boot_id
        payload["manager_id"] = manager_id
        if cfg_hash is not None:
            payload["config_hash"] = cfg_hash
        if limits_dict is not None:
            payload["limits"] = limits_dict
        payload["scope_error"] = {
            "reason": reason_str,
            "ts": now,
            "config_hash": cfg_hash,
            "slice": target_slice,
            "boot_id": boot_id,
            "manager_id": manager_id,
        }
        _write_state(marker, payload)
    except Exception:  # noqa: BLE001 - best-effort marker, never raises
        pass


def note_enforced_scope(
    home: Path | str | None,
    *,
    boot_id_path: Path = DEFAULT_BOOT_ID_PATH,
    runtime_dir: Path | str | None = None,
    cgroup_root: Path = Path("/sys/fs/cgroup"),
    proc_cgroup: Path = Path("/proc/self/cgroup"),
    uid: int | None = None,
) -> None:
    """Clear any active `scope_error` for the current `(config_hash, slice, boot_id,
    manager_id)` and restore `enforced=True` if slice properties were applied in this
    lifetime. Never raises."""
    try:
        resolved = _home_dir(home)
        marker = resolved / "run" / STATE_FILE
        prev = _read_state(marker)
        if prev is None or "scope_error" not in prev:
            return
        limits = load(resolved)
        if not limits.configured:
            return
        cfg_hash = limits.config_hash()
        target_slice = slice_name(resolved)
        live_boot_id, live_manager_id = current_manager_identity(
            boot_id_path=boot_id_path,
            runtime_dir=runtime_dir,
            cgroup_root=cgroup_root,
            proc_cgroup=proc_cgroup,
            uid=uid,
        )
        prev_boot = prev.get("boot_id")
        prev_mgr = prev.get("manager_id")
        boot_id = (
            live_boot_id
            if live_boot_id is not None
            else (prev_boot if isinstance(prev_boot, str) and prev_boot else None)
        )
        manager_id = (
            live_manager_id
            if live_manager_id is not None
            else (prev_mgr if isinstance(prev_mgr, str) and prev_mgr else None)
        )
        if (
            _matching_scope_error(
                prev,
                config_hash=cfg_hash,
                slice_unit=target_slice,
                boot_id=boot_id,
                manager_id=manager_id,
            )
            is None
        ):
            return
        payload: dict[str, Any] = dict(prev)
        payload.pop("scope_error", None)
        payload["ts"] = time.time()
        if (
            payload.get("slice_applied") is True
            and payload.get("config_hash") == cfg_hash
            and payload.get("slice") == target_slice
            and boot_id is not None
            and manager_id is not None
            and payload.get("boot_id") == boot_id
            and payload.get("manager_id") == manager_id
        ):
            payload["enforced"] = True
            payload["reason"] = None
        _write_state(marker, payload)
    except Exception:  # noqa: BLE001 - best-effort marker, never raises
        pass


def _read_log_since(log_path: Path, offset: int, max_bytes: int = 16384) -> str:
    """Read newly written bytes from `log_path` starting at `offset` (best-effort)."""
    try:
        with open(log_path, "rb") as f:
            f.seek(max(0, offset))
            raw = f.read(max_bytes)
    except OSError:
        return ""
    return raw.decode("utf-8", errors="replace")


def _argv_matches_systemd_run(tokens: Sequence[str], systemd_run_exe: str) -> bool:
    for tok in tokens[:2]:
        if not tok:
            continue
        if systemd_run_exe and tok == systemd_run_exe:
            return True
        if os.path.basename(tok) == "systemd-run":
            return True
    return False


def _still_in_systemd_run(
    pid: int,
    systemd_run_exe: str,
    slice_name: str,
    *,
    proc_root: Path = Path("/proc"),
) -> bool | None:
    """Check whether `pid` is still executing `systemd-run`.

    Returns `False` once `pid` has entered `slice_name` or exec'd into the target workload,
    `True` while it is still running `systemd-run`, or `None` if undetermined.
    """
    if proc_root.is_dir():
        proc_dir = proc_root / str(pid)
        if not proc_dir.is_dir():
            return None
        if slice_name:
            try:
                cg_text = (proc_dir / "cgroup").read_text(encoding="utf-8", errors="replace")
            except OSError:
                cg_text = ""
            if slice_name in cg_text:
                return False
        try:
            raw_cmd = (proc_dir / "cmdline").read_bytes()
        except OSError:
            return None
        argv = [part.decode("utf-8", errors="replace") for part in raw_cmd.split(b"\x00") if part]
        if not argv:
            return None
        if not _argv_matches_systemd_run(argv[:2], systemd_run_exe):
            return False
        return True

    try:
        res = subprocess.run(
            ["ps", "-o", "args=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=1.0,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if res.returncode != 0:
        return None
    output = res.stdout.strip()
    if not output:
        return None
    tokens = output.split()[:2]
    if not _argv_matches_systemd_run(tokens, systemd_run_exe):
        return False
    return True


def popen_scoped(
    home: Path | str | None,
    *,
    plain_argv: Sequence[str],
    plain_env: Mapping[str, str],
    log_path: Path,
    log_mode: str = "ab",
    scoped_argv: Sequence[str] | None = None,
    scoped_env: Mapping[str, str] | None = None,
    kind: str = "workload",
    prefix: Sequence[str] | None = None,
    probe_s: float | None = None,
    cwd: Path | str | None = None,
    stdin: Any = subprocess.DEVNULL,
    start_new_session: bool = True,
    platform: str | None = None,
    which: Callable[[str], str | None] = shutil.which,
    runner: RunCallable | None = None,
    cgroup_root: Path = Path("/sys/fs/cgroup"),
    proc_cgroup: Path = Path("/proc/self/cgroup"),
    boot_id_path: Path = DEFAULT_BOOT_ID_PATH,
    runtime_dir: Path | str | None = None,
    uid: int | None = None,
) -> subprocess.Popen[Any]:
    """Launch a detached workload via `subprocess.Popen`, wrapping it in `systemd-run` when
    resource limits are enforced.

    When `systemd-run` fails before executing the workload (`FileNotFoundError` or
    `units.scope_failed`), records the failure via `note_unenforced()` and falls back ONCE
    to launching `plain_argv` with `plain_env`. Never double-runs a workload that executed
    and exited non-zero on its own.
    """
    resolved_prefix = (
        list(prefix)
        if prefix is not None
        else workload_scope_prefix(
            home,
            kind=kind,
            platform=platform,
            which=which,
            runner=runner,
            cgroup_root=cgroup_root,
            proc_cgroup=proc_cgroup,
            boot_id_path=boot_id_path,
            runtime_dir=runtime_dir,
            uid=uid,
        )
    )

    def _launch(argv: Sequence[str], env: Mapping[str, str]) -> subprocess.Popen[Any]:
        with open(log_path, log_mode) as log_f:
            return subprocess.Popen(
                list(argv),
                cwd=cwd,
                env=dict(env),
                stdin=stdin,
                stdout=log_f,
                stderr=subprocess.STDOUT,
                start_new_session=start_new_session,
            )

    if not resolved_prefix:
        return _launch(plain_argv, plain_env)

    if log_mode.startswith("w"):
        offset = 0
    else:
        try:
            offset = log_path.stat().st_size
        except OSError:
            offset = 0

    s_argv = list(plain_argv if scoped_argv is None else scoped_argv)
    s_env = plain_env if scoped_env is None else scoped_env
    id_kwargs: dict[str, Any] = {
        "boot_id_path": boot_id_path,
        "runtime_dir": runtime_dir,
        "cgroup_root": cgroup_root,
        "proc_cgroup": proc_cgroup,
        "uid": uid,
    }

    try:
        proc = _launch([*resolved_prefix, *s_argv], s_env)
    except FileNotFoundError:
        note_unenforced(home, "systemd-run went away", **id_kwargs)
        return _launch(plain_argv, plain_env)

    timeout = DEFAULT_SCOPE_PROBE_S if probe_s is None else max(0.0, probe_s)
    systemd_run_exe = resolved_prefix[0]
    prefix_slice = ""
    for arg in resolved_prefix[1:]:
        if arg.startswith("--slice="):
            prefix_slice = arg.removeprefix("--slice=")
            break

    deadline = time.monotonic() + timeout
    rc: int | None = None
    last_still_in: bool | None = None
    while True:
        rc = proc.poll()
        if rc is not None:
            break
        still_in = _still_in_systemd_run(proc.pid, systemd_run_exe, prefix_slice)
        if still_in is not None:
            last_still_in = still_in
        if still_in is False:
            rc = proc.poll()
            if rc is not None:
                break
            note_enforced_scope(home, **id_kwargs)
            return proc
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            rc = proc.poll()
            break
        try:
            rc = proc.wait(timeout=min(_SCOPE_PROBE_INTERVAL_S, remaining))
            break
        except subprocess.TimeoutExpired:
            pass

    if rc is None:
        if last_still_in is True:
            return proc
        note_enforced_scope(home, **id_kwargs)
        return proc

    if rc == 0:
        note_enforced_scope(home, **id_kwargs)
        return proc

    written = _read_log_since(log_path, offset)
    if units.scope_failed(rc, written):
        lines = [ln.strip() for ln in written.splitlines() if ln.strip()]
        first_line = lines[0] if lines else "failed"
        note_unenforced(home, f"systemd-run failed: {first_line}", **id_kwargs)
        return _launch(plain_argv, plain_env)

    note_enforced_scope(home, **id_kwargs)
    return proc


def inspect(
    home: Path | str | None = None,
    *,
    platform: str | None = None,
    which: Callable[[str], str | None] = shutil.which,
    cgroup_root: Path = Path("/sys/fs/cgroup"),
    proc_cgroup: Path = Path("/proc/self/cgroup"),
    boot_id_path: Path = DEFAULT_BOOT_ID_PATH,
    runtime_dir: Path | str | None = None,
    uid: int | None = None,
) -> dict[str, Any]:
    """Strictly read-only inspection of per-home resource limit status.

    Never writes files and never spawns subprocesses. Returns the same canonical
    status dict shape as `apply()`.
    """
    resolved_home = _home_dir(home)
    cfg_path = resolved_home / FILE
    marker = resolved_home / "run" / STATE_FILE
    plat = sys.platform if platform is None else platform

    try:
        limits = load(resolved_home)
    except ResourceConfigError as exc:
        return _status_dict(
            config_path=cfg_path,
            configured=False,
            status=STATUS_INVALID,
            enforced=False,
            backend=None,
            slice_unit=None,
            limits={},
            reason=str(exc),
        )

    if not limits.configured:
        return _status_dict(
            config_path=cfg_path,
            configured=False,
            status=STATUS_UNCONFIGURED,
            enforced=False,
            backend=None,
            slice_unit=None,
            limits={},
            reason=None,
        )

    limits_dict = limits.as_dict()
    if plat == "darwin":
        return _status_dict(
            config_path=cfg_path,
            configured=True,
            status=STATUS_UNENFORCED,
            enforced=False,
            backend=None,
            slice_unit=None,
            limits=limits_dict,
            reason=DARWIN_UNENFORCED_REASON,
        )

    if not plat.startswith("linux"):
        return _status_dict(
            config_path=cfg_path,
            configured=True,
            status=STATUS_UNENFORCED,
            enforced=False,
            backend=None,
            slice_unit=None,
            limits=limits_dict,
            reason=f"platform {plat} does not support Linux cgroup v2; limits are configured, "
            "unenforced",
        )

    target_slice = slice_name(resolved_home)
    _, _, prereq_err = _check_linux_prereqs(
        limits, which=which, cgroup_root=cgroup_root, proc_cgroup=proc_cgroup, uid=uid
    )
    if prereq_err is not None:
        return _status_dict(
            config_path=cfg_path,
            configured=True,
            status=STATUS_UNENFORCED,
            enforced=False,
            backend=None,
            slice_unit=target_slice,
            limits=limits_dict,
            reason=prereq_err,
        )

    cfg_hash = limits.config_hash()
    state = _read_state(marker)
    if (
        state is None
        or state.get("config_hash") != cfg_hash
        or state.get("slice") != target_slice
    ):
        return _status_dict(
            config_path=cfg_path,
            configured=True,
            status=STATUS_UNENFORCED,
            enforced=False,
            backend=None,
            slice_unit=target_slice,
            limits=limits_dict,
            reason=NOT_APPLIED_REASON,
        )

    live_boot_id, live_manager_id = current_manager_identity(
        boot_id_path=boot_id_path,
        runtime_dir=runtime_dir,
        cgroup_root=cgroup_root,
        proc_cgroup=proc_cgroup,
        uid=uid,
    )
    active_scope_err = _matching_scope_error(
        state,
        config_hash=cfg_hash,
        slice_unit=target_slice,
        boot_id=live_boot_id,
        manager_id=live_manager_id,
    )
    if active_scope_err is not None:
        return _status_dict(
            config_path=cfg_path,
            configured=True,
            status=STATUS_UNENFORCED,
            enforced=False,
            backend=None,
            slice_unit=target_slice,
            limits=limits_dict,
            reason=str(active_scope_err["reason"]),
        )

    mismatch = _lifetime_mismatch_reason(state, live_boot_id, live_manager_id)
    if mismatch is not None:
        return _status_dict(
            config_path=cfg_path,
            configured=True,
            status=STATUS_UNENFORCED,
            enforced=False,
            backend=None,
            slice_unit=target_slice,
            limits=limits_dict,
            reason=mismatch,
        )

    enforced = state.get("enforced")
    if enforced is True:
        return _status_dict(
            config_path=cfg_path,
            configured=True,
            status=STATUS_ENFORCED,
            enforced=True,
            backend=BACKEND_SYSTEMD,
            slice_unit=target_slice,
            limits=limits_dict,
            reason=None,
        )
    if enforced is False:
        raw_reason = state.get("reason")
        reason = (
            str(raw_reason)
            if isinstance(raw_reason, str) and raw_reason
            else "slice limits not enforced"
        )
        return _status_dict(
            config_path=cfg_path,
            configured=True,
            status=STATUS_UNENFORCED,
            enforced=False,
            backend=None,
            slice_unit=target_slice,
            limits=limits_dict,
            reason=reason,
        )

    return _status_dict(
        config_path=cfg_path,
        configured=True,
        status=STATUS_UNENFORCED,
        enforced=False,
        backend=None,
        slice_unit=target_slice,
        limits=limits_dict,
        reason=NOT_APPLIED_REASON,
    )


#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
