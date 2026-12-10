# cluster hook protocol 1
"""Session CLIs ("vendors", docs/vendors.md): the interface the core calls a session's CLI
through, and the registry it picks one from by `orders.vendor` / `sessions.vendor`

Today's Claude shapes stay the internal formats: the roster row (`roster.Row`), the hook
payload and its exit protocol, the transcript. The interface holds only what the core calls
and the Claude adapter does now; a later vendor adds the members it needs.

**Registry.** `KNOWN` is every name the design knows; `REGISTERED` the ones this install can
run. A known name without an adapter (`codex`) is refused like an unknown one
(`unknown_vendor`), with a detail that says it is not available yet. Teardown paths use
`for_teardown`, which never raises: a row whose vendor this install cannot run still ends.
"""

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
    @property
    def facts(self) -> harness.VendorFacts:
        """What the guard keeps every session from for this CLI (`harness.VENDOR_FACTS`: the
        one declaration, data on the guard's path)"""
        return harness.VENDOR_FACTS[self.name]

    def doctor(self, env: Mapping[str, str]) -> dict[str, Any]:
        """More of this vendor's `cluster doctor` line (agy: the self-test's verdict)"""
        return {}

    def verification(self, env: Mapping[str, str], start: bool = False
                     ) -> tuple[str, str | None]:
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


#: The vendors whose CLI reports usage once per prompt, never per model call (agy's ACP: one
#: sum per turn). Their sessions have no first call's reads (`start_context`), no calls per
#: wake and no price: shown `n/a`, never a turn's sum passed off as one call's. Plain data, so
#: a store read without the adapter (the UI, a report) knows it
PER_TURN_USAGE = frozenset({"agy"})


def per_call_usage(name: str | None) -> bool:
    """Whether `name`'s CLI reports usage per model call (Claude); False for `PER_TURN_USAGE`"""
    return (name or DEFAULT) not in PER_TURN_USAGE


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
