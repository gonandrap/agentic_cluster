# cluster hook protocol 1
"""Per-home Linux cgroup v2 resource limits configured via `$CLUSTER_HOME/resources.toml`.

Places cluster workloads in a single per-home systemd user slice (`cluster-<hash>.slice`)
with aggregate resource limits (`MemoryMax`, `MemoryHigh`, `MemorySwapMax`, `CPUQuota`,
`TasksMax`). On macOS (and other non-Linux platforms without cgroup v2), limits enforce
nothing and report status `"configured, unenforced"`.

Store-free on purpose: imports only the standard library and `cluster.layout`.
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

from . import layout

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
        if plat.startswith("linux") and prev is not None and prev.get("enforced") is True:
            systemctl = which("systemctl")
            if systemctl:
                raw_slice = prev.get("slice")
                prev_slice = (
                    raw_slice
                    if isinstance(raw_slice, str) and raw_slice
                    else slice_name(resolved_home)
                )
                run(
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
    systemctl, _, prereq_err = _check_linux_prereqs(
        limits, which=which, cgroup_root=cgroup_root, proc_cgroup=proc_cgroup, uid=uid
    )
    if prereq_err is not None or systemctl is None:
        reason = prereq_err or "systemctl not found on PATH"
        _write_state(
            marker,
            {
                "enforced": False,
                "config_hash": cfg_hash,
                "slice": target_slice,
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
    if (
        not force
        and prev is not None
        and prev.get("enforced") is True
        and prev.get("config_hash") == cfg_hash
        and prev.get("slice") == target_slice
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
                "config_hash": cfg_hash,
                "slice": target_slice,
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
            "config_hash": cfg_hash,
            "slice": target_slice,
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


def workload_scope_prefix(
    home: Path | str | None = None,
    *,
    kind: str = "workload",
    platform: str | None = None,
    which: Callable[[str], str | None] = shutil.which,
    runner: RunCallable | None = None,
    cgroup_root: Path = Path("/sys/fs/cgroup"),
    proc_cgroup: Path = Path("/proc/self/cgroup"),
    uid: int | None = None,
) -> list[str]:
    """Return the `systemd-run --user --scope --slice=<slice> ... --` prefix when
    resource limits are enforced on Linux, or `[]` otherwise."""
    result = apply(
        home,
        platform=platform,
        which=which,
        runner=runner,
        cgroup_root=cgroup_root,
        proc_cgroup=proc_cgroup,
        uid=uid,
    )
    if not result["enforced"]:
        return []
    systemd_run = which("systemd-run")
    slice_unit = result["slice"]
    if not systemd_run or not slice_unit:
        return []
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


def note_unenforced(home: Path | str | None, reason: str) -> None:
    """Best-effort atomic update of `state_path` setting `enforced=False` and `reason`.

    Preserves current `config_hash` and `slice` when readable. Never raises.
    """
    try:
        resolved = _home_dir(home)
        marker = resolved / "run" / STATE_FILE
        prev = _read_state(marker) or {}
        payload: dict[str, Any] = dict(prev)
        payload["enforced"] = False
        payload["reason"] = str(reason)[:500]
        payload["ts"] = time.time()
        if "slice" not in payload or not payload["slice"]:
            payload["slice"] = slice_name(resolved)
        if "config_hash" not in payload:
            try:
                limits = load(resolved)
                if limits.configured:
                    payload["config_hash"] = limits.config_hash()
                    payload.setdefault("limits", limits.as_dict())
            except ResourceConfigError:
                pass
        _write_state(marker, payload)
    except Exception:  # noqa: BLE001 - best-effort marker, never raises
        pass


def inspect(
    home: Path | str | None = None,
    *,
    platform: str | None = None,
    which: Callable[[str], str | None] = shutil.which,
    cgroup_root: Path = Path("/sys/fs/cgroup"),
    proc_cgroup: Path = Path("/proc/self/cgroup"),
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

    state = _read_state(marker)
    if (
        state is None
        or state.get("config_hash") != limits.config_hash()
        or (state.get("slice") is not None and state.get("slice") != target_slice)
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
