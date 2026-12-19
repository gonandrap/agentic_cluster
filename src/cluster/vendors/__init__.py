# cluster hook protocol 1
"""Session CLIs ("vendors", docs/vendors.md): the interface the core calls a session's CLI
through, and the registry it picks one from by `orders.vendor` / `sessions.vendor`

Today's Claude shapes stay the internal formats: the roster row (`roster.Row`), the hook
payload and its exit protocol, the transcript. The interface holds only what the core calls
and the Claude adapter does now; a later vendor adds the members it needs.

**Registry.** `KNOWN` is every name the design knows; `REGISTERED` the ones this install can
run. A known name without an adapter is refused like an unknown one
(`unknown_vendor`), with a detail that says it is not available yet. Teardown paths use
`for_teardown`, which never raises: a row whose vendor this install cannot run still ends.
"""

import os
import re
import shutil
import subprocess
from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .. import harness, roster
from ..errors import VerbError

if TYPE_CHECKING:  # the store is never opened by importing this package
    import sqlite3

#: The vendor of an order or session that names none, and of every row from before schema 2
DEFAULT = "claude"
#: Every vendor name the design knows (docs/vendors.md), in the order they are listed
KNOWN = ("claude", "codex", "agy")
#: The guard inputs (`harness.GUARD_FLAGS`): one source for every vendor's session identity
guard_inputs = harness.guard_inputs


#: `version_status`'s results, kept per process: `(vendor, realpath(cli), st_mtime_ns,
#: st_size)` -> the version read. An unchanged binary is not run again on every tick or spawn;
#: an upgrade (another file, size or time) is a new key. Only a version read is kept: a timeout
#: (transient) or a failure is asked again next time
_VERSION_CACHE: dict[tuple[str, str, int, int], str] = {}


def clear_version_cache() -> None:
    """Forget every kept `--version` result (tests: a fake's version changes, its file not)"""
    _VERSION_CACHE.clear()


def _binary_key(vendor: str, cli: str,
                env: Mapping[str, str]) -> tuple[str, str, int, int] | None:
    """The cache key of the `cli` `env`'s PATH resolves to; None when there is none"""
    found = shutil.which(cli, path=env.get("PATH", os.defpath))
    if found is None:
        return None
    try:
        real = os.path.realpath(found)
        st = os.stat(real)
    except OSError:
        return None
    return vendor, real, st.st_mtime_ns, st.st_size


def read_version(vendor: str, cli: str, env: Mapping[str, str], *, run_env: Mapping[str, str],
                 timeout: float, pattern: re.Pattern[str],
                 group: int = 0) -> tuple[str | None, str | None, bool]:
    """`cli --version` as `(version, diagnostic, transient)`: the version (`pattern`'s
    `group` in stdout, exit 0) and no diagnostic; or None and why, `transient` when it timed
    out (`timeout` seconds: a slow cold start, retried; never kept)"""
    key = _binary_key(vendor, cli, env)
    if key is not None and key in _VERSION_CACHE:
        return _VERSION_CACHE[key], None, False
    try:
        p = subprocess.run([cli, "--version"], capture_output=True, text=True,
                           env=dict(run_env), timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, f"{cli} --version timed out after {timeout:g}s", True
    except OSError as e:
        return None, f"{cli} --version could not run: {e}", False
    m = pattern.search(p.stdout)
    if p.returncode != 0 or not m:
        return None, f"{cli} --version printed no version", False
    version = m.group(group)
    if key is not None:
        _VERSION_CACHE[key] = version
    return version, None, False


class UnknownVendor(VerbError):
    """A name this install cannot run (`unknown_vendor`)"""

    def __init__(self, name: str | None) -> None:
        super().__init__("unknown_vendor", vendor=name, detail=refusal(name))


def refusal(name: str | None) -> str:
    """Why `name` is refused: a known name not available yet, or an unknown one"""
    if name in KNOWN:
        return f"vendor {name!r} is not available yet; available: {', '.join(names())}"
    return f"vendor must be one of {', '.join(names())}"


class Vendor(ABC):
    """One session CLI behind the core. Every method that runs the CLI takes the caller's
    environment, already scrubbed (`harness.scrub_env`)"""

    #: Registry name, as `--vendor` and `orders.vendor` spell it
    name: str = ""
    #: The executable
    cli: str = ""
    #: The `effort` values the CLI takes
    efforts: tuple[str, ...] = ()
    #: Whether a session can leave `cluster wait` running in the background and end its turn
    #: (Claude). Without it (agy) the supervisor wakes an idle lead with waiting items at once
    #: instead of after `lead_unread_s`
    background_wait: bool = True
    #: Whether a live, idle session takes a resume's message as it runs (agy's holder: an
    #: inbox). False (Claude): a resume first stops the session's process
    live_resume: bool = False
    #: Whether the CLI reports usage per model call (Claude, default). False (agy, codex): one
    #: sum per prompt/turn in the transcript, so per-call start context and wake call counts
    #: are unavailable
    reports_per_call_usage: bool = True
    #: Whether the vendor reports explicit cache-creation tokens (`cache_write`, optional 5m/1h
    #: split) distinct from plain uncached input (True for Claude; False for implicit-cache
    #: vendors like agy or codex)
    explicit_cache_write: bool = False
    #: Whether this vendor supports per-node subclusters (internal subagents inside a session)
    supports_subcluster: bool = False
    #: How subagent token/cost usage is reported (`separate_jsonl`, `folded_in_parent`, or
    #: `thread_stream`)
    subagent_cost_mode: str = "separate_jsonl"

    def reporting_capabilities(self) -> dict[str, bool]:
        """The UI/reporting capabilities of this vendor (plain JSON-serializable flags)"""
        return {"per_call_usage": self.reports_per_call_usage,
                "explicit_cache_write": self.explicit_cache_write}

    def normalize_usage(self, raw_usage: Mapping[str, Any] | None, *,
                        start_context: int | None = None,
                        start_context_target: int | None = None,
                        last_wake_calls: int | None = None,
                        last_wake_reads: int | None = None,
                        resumes: int = 0,
                        respawns: int = 0) -> dict[str, Any]:
        """Normalize raw session usage and wake/context fields into a vendor-agnostic display
        view for the UI (raw billing token buckets stay untouched in storage)"""
        return _normalize_usage(
            raw_usage,
            per_call=self.reports_per_call_usage,
            explicit_cache_write=self.explicit_cache_write,
            start_context=start_context,
            start_context_target=start_context_target,
            last_wake_calls=last_wake_calls,
            last_wake_reads=last_wake_reads,
            resumes=resumes,
            respawns=respawns,
        )
    @property
    def facts(self) -> harness.VendorFacts:
        """What the guard keeps every session from for this CLI (`harness.VENDOR_FACTS`: the
        one declaration, data on the guard's path)"""
        return harness.VENDOR_FACTS[self.name]

    def doctor(self, env: Mapping[str, str]) -> dict[str, Any]:
        """More of this vendor's `cluster doctor` line (agy: the self-test's verdict)"""
        return {}

    def verification(self, env: Mapping[str, str], start: bool = False,
                     *, subcluster: bool = False) -> tuple[str, str | None]:
        """Whether this vendor's sessions may start: `passed`, `pending` (a check runs or is
        due; with `start`, started in the background) or `failed` (and why). Runs nothing in
        the caller (agy: its self-test's kept verdict)"""
        return "passed", None

    def role_model(self, bundle_model: str) -> str:
        """The model a session of this vendor runs when neither the task nor the order names
        one: the bundle's role model (Claude names), or the vendor's own default"""
        return bundle_model

    @abstractmethod
    def check_model(self, model: str) -> bool:
        """Whether `model` is a name this CLI could be given (a pattern, not a lookup)"""

    @abstractmethod
    def available(self, env: Mapping[str, str]) -> bool:
        """The CLI is on `env`'s PATH"""

    @abstractmethod
    def version(self, env: Mapping[str, str]) -> str | None:
        """The CLI's version line (`cluster doctor`); None when it cannot be read"""

    def version_status(self, env: Mapping[str, str]) -> tuple[str | None, str | None, bool]:
        """`(version, diagnostic, transient)`: `version` and why it is None; `transient` when
        it may read on a retry (`--version` timed out), not a missing or broken CLI"""
        version = self.version(env)
        return version, (None if version else f"{self.cli} --version printed no version"), False

    @abstractmethod
    def compose(self, bundle: harness.Bundle, role: str,
                ctx: harness.SessionContext) -> harness.Composed:
        """The session's files, launch arguments and environment"""

    # -- trust: `trust_store` is where the CLI keeps its trusted directories, resolved by
    # the adapter (None: the CLI's own default; Claude's is `~/.claude.json`)

    @abstractmethod
    def trust(self, conn: "sqlite3.Connection", order_id: str, dirs: Sequence[Path | str], *,
              trust_store: Path | None = None, home: Path | None = None) -> list[str]:
        """Mark the directories trusted for the order in the CLI's trust store"""

    @abstractmethod
    def untrust(self, conn: "sqlite3.Connection", order_id: str,
                dirs: Sequence[Path | str] | None = None, *, trust_store: Path | None = None,
                home: Path | None = None) -> list[str]:
        """Remove the order's trust entries (all, or those for `dirs`)"""

    @abstractmethod
    def ensure_trusted(self, conn: "sqlite3.Connection", order_id: str, *,
                       trust_store: Path | None = None, home: Path | None = None) -> list[str]:
        """Re-add trust entries a concurrent writer dropped, right before a spawn"""

    # -- the session's process

    @abstractmethod
    def start(self, name: str, composed: harness.Composed, prompt: str, *, cwd: str,
              env: Mapping[str, str]) -> str:
        """Start the session named `name`; returns its short id. Raises a
        `sessions.StartFailed` (`classify`'s code) when it did not start"""

    @abstractmethod
    def resume(self, session_id: str, message: str, *, cwd: str, env: Mapping[str, str],
               name: str | None = None, full: harness.Composed | None = None
               ) -> tuple[str | None, str]:
        """Deliver `message` to the session `session_id` (the CLI's id). Bare by default; with
        `full` (and `name`), with the start's whole launch set, for a session the roster no
        longer has. Returns the short id printed (None: none) and the CLI's stderr. Raises
        `sessions.StartFailed` when the CLI refused"""

    @abstractmethod
    def settings_carried(self, short_id: str, settings_path: str,
                         env: Mapping[str, str]) -> bool:
        """Whether a bare resume of the session runs with the cluster's settings file again"""

    @abstractmethod
    def stop(self, short_id: str, env: Mapping[str, str], wait: float) -> bool:
        """End the process listed under `short_id`; True once it is gone"""

    @abstractmethod
    def remove(self, short_id: str, env: Mapping[str, str]) -> bool:
        """Forget the session listed under `short_id`; True once the roster no longer lists it"""

    def pending_pauses(self, env: Mapping[str, str]
                       ) -> list[tuple[str, str, str, str, str]]:
        """(short id, cluster session id, reason, detail, failure id) per ended session whose
        process
        recorded a failure that pauses its order and could not pause it (the store was busy;
        it was killed between the two): the supervisor pauses the order (`stage_pauses`).
        Claude: none, its hook pauses in the store directly"""
        return []

    def pause_taken(self, short_id: str, env: Mapping[str, str]) -> None:
        """The supervisor paused the order for `short_id`'s pending pause"""
        return None

    @abstractmethod
    def roster(self, env: Mapping[str, str]) -> list[roster.Row]:
        """Every session the CLI knows, as roster rows (`roster.RosterError` on failure)"""

    @abstractmethod
    def classify(self, text: str, returncode: int | None = None) -> Exception:
        """The start-failure error for the CLI's output `text`"""


def _claude() -> Vendor:
    from .claude import VENDOR

    return VENDOR


def _agy() -> Vendor:
    from .agy import VENDOR

    return VENDOR


def _codex() -> Vendor:
    from .codex_vendor import VENDOR

    return VENDOR


#: The adapters this install has, by name (loaded on first use)
REGISTERED = {"claude": _claude, "agy": _agy, "codex": _codex}


def names() -> tuple[str, ...]:
    """The vendors this install can run, in `KNOWN` order"""
    return tuple(n for n in KNOWN if n in REGISTERED)


def enabled(name: str | None) -> bool:
    return (name or DEFAULT) in REGISTERED


def get(name: str | None) -> Vendor:
    """The adapter for `name` (None or empty: `DEFAULT`); `UnknownVendor` otherwise"""
    found = REGISTERED.get(name or DEFAULT)
    if found is None:
        raise UnknownVendor(name)
    return found()


#: The vendors whose transcript records usage once per turn, never per model call (agy's ACP
#: and codex's holder: one sum per turn). Their sessions have no first call's reads
#: (`start_context`), no calls per wake and no price: shown `n/a`, never a turn's sum passed
#: off as one call's. Plain data, so a store read without the adapter (the UI, a report) knows
#: it
PER_TURN_USAGE = frozenset({"agy", "codex"})


def per_call_usage(name: str | None) -> bool:
    """Whether `name`'s CLI reports usage per model call (Claude); False for `PER_TURN_USAGE`"""
    return (name or DEFAULT) not in PER_TURN_USAGE


#: How each known vendor reports subagent token/cost usage (Decision S11). Plain data, so
#: read-only store readers (`subagents`, `ordercost`, `report`, `telemetry`) know without
#: loading an adapter:
#: - `"separate_jsonl"` (Claude, default): CLI writes `<stem>/subagents/*.jsonl`.
#: - `"folded_in_parent"` (`agy`): child token usage is already aggregated into the parent's
#:   `session/prompt` transcript, so `subagents.Counter` skips scanning `<stem>/subagents/*.jsonl`.
#: - `"thread_stream"` (Codex Phase 3): adapter writes per-child-thread JSONL records into
#:   `<stem>/subagents/<thread_id>.jsonl` in Claude's canonical shape so `subagents.Counter`
#:   scans them like `"separate_jsonl"`.
SUBAGENT_COST_MODES: dict[str, str] = {
    "claude": "separate_jsonl",
    "agy": "folded_in_parent",
    "codex": "thread_stream",
}


def subagent_cost_mode(name: str | None) -> str:
    """How `name`'s subagent usage is reported (`separate_jsonl`, `folded_in_parent`, or
    `thread_stream`; defaults to `separate_jsonl` for None/empty/unknown)"""
    return SUBAGENT_COST_MODES.get(name or DEFAULT, "separate_jsonl")


_USAGE_PRESENT_KEYS = ("input", "output", "cache_read", "cache_write", "api_calls", "context_now")


def _nonneg_int(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def _opt_int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _normalize_usage(raw_usage: Mapping[str, Any] | None, *,
                     per_call: bool,
                     explicit_cache_write: bool,
                     start_context: int | None = None,
                     start_context_target: int | None = None,
                     last_wake_calls: int | None = None,
                     last_wake_reads: int | None = None,
                     resumes: int = 0,
                     respawns: int = 0) -> dict[str, Any]:
    """Build the vendor-agnostic UI `metrics` object from raw session usage and metadata"""
    u = raw_usage if isinstance(raw_usage, Mapping) else None
    has_usage = u is not None and any(u.get(k) is not None for k in _USAGE_PRESENT_KEYS)
    if has_usage:
        assert u is not None
        raw_input = _nonneg_int(u.get("input"))
        raw_cache_write = _nonneg_int(u.get("cache_write"))
        raw_cache_read = _nonneg_int(u.get("cache_read"))
        raw_output = _nonneg_int(u.get("output"))
        uncached_input: int | None = raw_input + raw_cache_write
        cached_input: int | None = raw_cache_read
        total_input = uncached_input + cached_input
        cache_hit_rate: float | None = (
            None if total_input == 0 else round(cached_input / total_input, 4)
        )
        output: int | None = raw_output
        context_now = _opt_int(u.get("context_now"))
        api_calls = _opt_int(u.get("api_calls"))
        breakdown: dict[str, int | None] | None = (
            {"input": raw_input, "cache_write": raw_cache_write,
             "cache_write_5m": _opt_int(u.get("cache_write_5m")),
             "cache_write_1h": _opt_int(u.get("cache_write_1h"))}
            if explicit_cache_write or raw_cache_write > 0 else None
        )
    else:
        uncached_input = cached_input = output = context_now = api_calls = None
        cache_hit_rate = None
        breakdown = None

    ctx_start = _opt_int(start_context) if per_call else None
    ctx_target = _opt_int(start_context_target)
    ctx_current = context_now if per_call else None
    over_target = bool(
        per_call and ctx_start is not None and ctx_target is not None and ctx_start > ctx_target
    )
    context: dict[str, Any] = {
        "available": per_call,
        "start": ctx_start,
        "target": ctx_target,
        "current": ctx_current,
        "over_target": over_target,
    }
    if per_call:
        wake: dict[str, Any] = {
            "mode": "per_call",
            "calls": _opt_int(last_wake_calls),
            "reads": _opt_int(last_wake_reads),
            "total_calls": api_calls,
            "turns": None,
            "last_turn_tokens": None,
        }
    else:
        wake = {
            "mode": "per_turn",
            "calls": None,
            "reads": None,
            "total_calls": None,
            "turns": api_calls,
            "last_turn_tokens": context_now,
        }
    return {
        "usage_scope": "session",
        "has_usage": has_usage,
        "uncached_input": uncached_input,
        "cached_input": cached_input,
        "cache_hit_rate": cache_hit_rate,
        "output": output,
        "context_now": context_now,
        "cache_write_breakdown": breakdown,
        "resumes": resumes if isinstance(resumes, int) and not isinstance(resumes, bool) else 0,
        "respawns": (respawns if isinstance(respawns, int) and not isinstance(respawns, bool)
                     else 0),
        "context": context,
        "wake": wake,
    }


def _adapter_or_none(name: str | None) -> Vendor | None:
    found = REGISTERED.get(name or DEFAULT)
    return None if found is None else found()


def reporting_capabilities(name: str | None) -> dict[str, bool]:
    """The UI/reporting capabilities for `name` (defaults to `DEFAULT`; an unregistered or
    unknown vendor falls back to sensible defaults without raising)"""
    v = _adapter_or_none(name)
    if v is not None:
        return v.reporting_capabilities()
    return {"per_call_usage": per_call_usage(name), "explicit_cache_write": False}


def normalize_usage(name: str | None, raw_usage: Mapping[str, Any] | None, *,
                    start_context: int | None = None,
                    start_context_target: int | None = None,
                    last_wake_calls: int | None = None,
                    last_wake_reads: int | None = None,
                    resumes: int = 0,
                    respawns: int = 0) -> dict[str, Any]:
    """Normalize a session's raw usage through `name`'s vendor adapter, or sensible defaults
    when `name` is not registered on this install (e.g. a future vendor)"""
    v = _adapter_or_none(name)
    if v is not None:
        return v.normalize_usage(
            raw_usage,
            start_context=start_context,
            start_context_target=start_context_target,
            last_wake_calls=last_wake_calls,
            last_wake_reads=last_wake_reads,
            resumes=resumes,
            respawns=respawns,
        )
    caps = reporting_capabilities(name)
    return _normalize_usage(
        raw_usage,
        per_call=caps["per_call_usage"],
        explicit_cache_write=caps["explicit_cache_write"],
        start_context=start_context,
        start_context_target=start_context_target,
        last_wake_calls=last_wake_calls,
        last_wake_reads=last_wake_reads,
        resumes=resumes,
        respawns=respawns,
    )


#: The CLI each known vendor runs (doctor looks for it on PATH, registered or not)
CLI = {"claude": "claude", "codex": "codex", "agy": "agy"}


def effort_refusal(vendor: Vendor, effort: str | None) -> str | None:
    """Why `effort` is not one `vendor` takes (the one message for push, `task new` and a
    session's start), or None when it is (or none is given)"""
    if effort is None or effort in vendor.efforts:
        return None
    return f"{vendor.name} takes effort {', '.join(vendor.efforts)}"


def of(row: Any) -> Vendor:
    """The adapter for a store row with a `vendor` column (an order or a session)"""
    return get(row["vendor"])


def for_teardown(row: Any) -> Vendor | None:
    """The adapter that can undo what a row's vendor did (stop, remove, untrust); None when
    this install has none: the caller skips that step and reports it, never raises"""
    found = REGISTERED.get(row["vendor"] or DEFAULT)
    return None if found is None else found()

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
