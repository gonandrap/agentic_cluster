"""Session CLIs ("vendors", docs/vendors.md): the interface every adapter implements, and the
registry the core picks one from by `orders.vendor` / `sessions.vendor`

Today's Claude shapes are the canonical internal formats (decision D8): the roster row
(`roster.Row`), the hook payload and its exit protocol (0 allow, 2 refuse), the transcript JSONL.
An adapter translates at the edge; nothing behind it branches on the vendor's name.

**Registry.** A name in `KNOWN` is *registered* once its module `cluster.vendors.<name>` exists
and defines `VENDOR`, and *enabled* when that adapter says so (`Vendor.enabled`). Only an enabled
vendor is accepted at push (`unknown_vendor` otherwise) or run. A later phase enables `codex` or
`agy` by adding its module; nothing here changes. Modules are imported on first use, so the hook
pays only for the one it runs.
"""

import importlib
import json
from abc import ABC, abstractmethod
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .. import harness, roster
from ..errors import VerbError

if TYPE_CHECKING:  # the hook's allow path imports this package, never sqlite3
    import sqlite3

#: The vendor of an order or session that names none, and of every row from before schema 2
DEFAULT = "claude"
#: Every vendor name the design knows (docs/vendors.md 1), in the order they are listed
KNOWN = ("claude", "codex", "agy")
#: A canonical tool name an adapter emits to refuse a call after the others were checked:
#: its input is `{"rule", "detail"}` (`hook.REFUSAL_TOOL`, the same text)
REFUSAL_TOOL = "cluster:refusal"
#: A canonical payload key an adapter sets when the payload's `cwd` is the directory the
#: command runs in (Codex): a shell command run outside the session's own places is refused
CWD_IS_THE_COMMANDS = "cluster:cwd_is_the_commands"


class UnknownVendor(VerbError):
    """A name that is not a registered, enabled vendor (`unknown_vendor`)"""

    def __init__(self, name: str | None) -> None:
        super().__init__("unknown_vendor", vendor=name,
                         detail=f"vendor must be one of {', '.join(names())}")


@dataclass(frozen=True)
class Ref:
    """Which session a process method acts on. `home` is the cluster home (absolute): the
    caller's environment has no `CLUSTER_*`, so an adapter cannot take it from there.
    `session_id` is the cluster's session id, `cluster_id` its order's cluster, `name` the
    session's unique name. Claude needs none of it (its daemon knows its sessions); a hosted
    vendor finds the session's host directory by it"""

    home: Path
    session_id: str | None = None
    cluster_id: str | None = None
    name: str | None = None


@dataclass(frozen=True)
class HookReply:
    """What `cluster hook` hands back to the CLI: exit code, stdout, stderr"""

    code: int
    out: str = ""
    err: str = ""


@dataclass(frozen=True)
class HookContext:
    """What a hook call knows beyond its stdin, all from the hook command the cluster
    composed: the vendor's own flags (`Vendor.hook_flags`, flag to value) and the environment
    the hook decides by (`hook.identity_env`: the session's `CLUSTER_*` identity)"""

    options: Mapping[str, str] = field(default_factory=dict)
    env: Mapping[str, str] = field(default_factory=dict)


class Vendor(ABC):
    """One session CLI behind the core (docs/vendors.md 3.1). Class attributes describe it;
    methods do the CLI-specific work. Every method that runs the CLI takes the caller's
    environment, already scrubbed (`harness.scrub_env`)"""

    #: Registry name, as `--vendor` and `orders.vendor` spell it
    name: str = ""
    #: The executable
    cli: str = ""
    #: Accepted at push and run; a registered but disabled adapter is refused like an unknown one
    enabled: bool = True
    #: The CLI version the adapter's ASSUMPTIONS block was last verified on (`cluster doctor`
    #: warns on another); None: not tracked
    verified_version: str | None = None
    #: The `effort` values the CLI takes (decision D6)
    efforts: tuple[str, ...] = ()
    #: A background shell command ending wakes the session (the lead's `cluster wait`, 3.5)
    background_wait: bool = True
    #: PostToolUse output reaches the model mid-turn (the mailbox, 3.4)
    mid_turn_mail: bool = True
    #: Programs a session may not run, as it may not run the CLI itself (guards, phase 4)
    child_programs: tuple[str, ...] = ()
    #: `cluster hook` reads and writes this CLI's hook protocol as is: the hook writes its
    #: reply straight to the real streams (`hook_reply` still sees the exit code)
    canonical_hooks: bool = True
    #: The CLI restarts a killed session by itself (Claude, step 6): reconcile waits its
    #: `restart_window` before resuming one it finds without a process
    self_restarts: bool = True
    #: A live process between turns is an idle host waiting for a message, not a running
    #: turn: a resume of an idle session hands it the message without stopping it first
    host_between_turns: bool = False
    #: Tracked paths (a file, or a directory and all under it) a tree may not carry: the CLI's
    #: own project configuration, which could switch the guards off. Such an order or tree is
    #: refused at clone and worktree setup (`bad_tracked_settings`)
    tracked_refused: tuple[str, ...] = ()
    #: Flags with a value this CLI's hook command carries for the adapter (`HookContext`):
    #: `cluster hook` takes them off the command line before anything else reads it
    hook_flags: tuple[str, ...] = ()

    # -- what an order may ask for

    @abstractmethod
    def check_model(self, model: str) -> bool:
        """Whether `model` is a name this CLI could be given (a pattern, not a lookup)"""

    # -- the executable

    @abstractmethod
    def available(self, env: Mapping[str, str]) -> bool:
        """The CLI is on `env`'s PATH"""

    @abstractmethod
    def version(self, env: Mapping[str, str]) -> str | None:
        """The CLI's version line; None when it cannot be read"""

    # -- composition and the working tree

    @abstractmethod
    def compose(self, bundle: harness.Bundle, role: str,
                ctx: harness.SessionContext) -> harness.Composed:
        """The session's files, launch arguments and environment"""

    @abstractmethod
    def prepare_tree(self, tree: Path | str, bundle: harness.Bundle,
                     roles: Iterable[str] = harness.ROLES) -> list[Path]:
        """Write the files the CLI reads from a working tree (role definitions)"""

    @abstractmethod
    def tree_excludes(self) -> tuple[str, ...]:
        """`.git/info/exclude` lines that keep `prepare_tree`'s files out of every commit"""

    def user_dir(self, env: Mapping[str, str], home: str) -> str | None:
        """The user's own configuration home of this CLI, resolved (symlinks too): named on
        the hook command so the guards protect it wherever it is. None: only the fixed
        paths under the home (`guarded_paths`)"""
        return None

    @abstractmethod
    def guarded_paths(self, home: str) -> tuple[str, ...]:
        """The CLI's config and transcript paths under the user's `home`, which sessions may
        not touch (guards, phase 4)"""

    # -- trust

    @abstractmethod
    def trust(self, conn: "sqlite3.Connection", order_id: str, dirs: Sequence[Path | str], *,
              config: Path | None = None, home: Path | None = None) -> list[str]:
        """Mark the directories trusted for the order in the CLI's trust store"""

    @abstractmethod
    def untrust(self, conn: "sqlite3.Connection", order_id: str,
                dirs: Sequence[Path | str] | None = None, *, config: Path | None = None,
                home: Path | None = None) -> list[str]:
        """Remove the order's trust entries (all, or those for `dirs`)"""

    @abstractmethod
    def ensure_trusted(self, conn: "sqlite3.Connection", order_id: str, *,
                       config: Path | None = None, home: Path | None = None) -> list[str]:
        """Re-add trust entries a concurrent writer dropped, right before a spawn"""

    # -- the session's process

    @abstractmethod
    def start(self, ref: Ref, composed: harness.Composed, prompt: str, *, cwd: str,
              env: Mapping[str, str]) -> str:
        """Start the session `ref` (named `ref.name`); returns its short id. Raises a
        `sessions.StartFailed` (`classify`'s code) when it did not start. The caller finds
        the session in `roster` by that short id"""

    @abstractmethod
    def resume(self, ref: Ref, session_id: str, message: str, *, cwd: str,
               env: Mapping[str, str], full: harness.Composed | None = None
               ) -> tuple[str | None, str]:
        """Deliver `message` to the session (`session_id`, the vendor's id). Bare by default;
        `full` (the composed launch set): with the start's whole launch set, for a session the
        roster no longer has. Returns the short id printed (None: none) and the CLI's
        diagnostics (stderr), which a refused copy quotes. Raises `sessions.StartFailed`
        when the CLI refused"""

    @abstractmethod
    def settings_carried(self, ref: Ref, short_id: str, settings_path: str,
                         env: Mapping[str, str]) -> bool:
        """Whether a bare resume of the session runs with the cluster's settings file again
        (resume guard 2)"""

    @abstractmethod
    def stop(self, ref: Ref, short_id: str, env: Mapping[str, str], wait: float) -> bool:
        """End the process listed under `short_id`; True once it is gone"""

    @abstractmethod
    def remove(self, ref: Ref, short_id: str, env: Mapping[str, str]) -> bool:
        """Forget the session listed under `short_id`; True once the roster no longer
        lists it"""

    @abstractmethod
    def roster(self, home: Path, env: Mapping[str, str]) -> list[roster.Row]:
        """Every session the CLI knows (for the cluster home `home`), as canonical rows
        (`roster.RosterError` on failure)"""

    @abstractmethod
    def classify(self, text: str, returncode: int | None = None) -> Exception:
        """The start-failure error for the CLI's output `text`: `cli_missing`,
        `workspace_not_trusted`, `usage_limit`, `auth_failed` or `start_failed`"""

    # -- hooks: identity for a CLI whose protocol is the canonical one

    def hook_payload(self, raw: str) -> str | None:
        """The vendor's hook stdin as the canonical payload text; None refuses (fail closed)"""
        return raw

    def hook_reply(self, reply: HookReply) -> HookReply:
        """The canonical reply as the vendor's exit code and output"""
        return reply

    def not_pre_tool(self, raw: str, arg_event: str | None) -> bool:
        """For a failure before the hook's own logic: True only when this vendor's raw payload
        and the hook command's event argument (`arg_event`) positively name an event that
        cannot gate a tool call; the default, False, refuses (fail closed)"""
        return False

    def hook_payloads(self, raw: str, event: str | None = None,
                      context: HookContext | None = None) -> list[str] | None:
        """The canonical payloads of one hook call: one for a CLI whose calls map one to one,
        several when one call stands for several canonical ones (a patch over many files:
        each is decided, and one refusal refuses the call). `event`: the hook command's own
        event argument, for a payload that names none; `context`: what the hook command says
        (its vendor flags, the session's identity). None refuses (fail closed)"""
        found = self.hook_payload(raw)
        return None if found is None else [found]

    def agent_type(self, given: str | None, env: Mapping[str, str]) -> str | None:
        """The role definition the session runs as, for the role check (`sessions.
        check_agent`): the first payload's `agent_type` (Claude); a vendor whose role prompt
        is in the composed configuration answers from the hook's identity"""
        return given

    # -- what the bundle gives a role on this vendor

    def role_defaults(self, bundle: harness.Bundle, role: str) -> tuple[str | None, str | None]:
        """The bundle's model and effort for `role` on this CLI (None: the CLI's own)"""
        spec = bundle.roles[role]
        return spec["model"], spec["effort"]

    # -- the supervisor's hook self-test

    def selftest(self, cluster_bin: str, cluster_home: str, session: str, branch: str,
                 user_home: str, tree: str, default_branch: str
                 ) -> tuple[str, dict[str, tuple[str, int]]]:
        """The composed PreToolUse command of a worker, and per case the stdin this CLI would
        send and the exit code that means allowed (0) or refused: a read in the worktree is
        allowed, a push to the default branch refused"""
        entries = harness.hook_entries(cluster_bin, cluster_home, session, role="worker",
                                       branch=branch, user_home=user_home,
                                       config_dir=f"{user_home.rstrip('/')}/.claude")
        command = entries["PreToolUse"][0]["hooks"][0]["command"]
        base = {"hook_event_name": "PreToolUse", "session_id": "selftest", "cwd": tree}
        cases = {
            "allow": ({**base, "tool_name": "Read",
                       "tool_input": {"file_path": f"{tree}/README.md"}}, 0),
            "push_default": ({**base, "tool_name": "Bash", "tool_input": {
                "command": f"git push origin HEAD:refs/heads/{default_branch}"}}, 2),
        }
        return command, {k: (json.dumps(p), code) for k, (p, code) in cases.items()}


def _load(name: str) -> Vendor | None:
    if name not in KNOWN:
        return None
    try:
        module = importlib.import_module(f"{__name__}.{name}")
    except ModuleNotFoundError as e:
        if e.name != f"{__name__}.{name}":
            raise
        return None
    found: Any = getattr(module, "VENDOR", None)
    return found if isinstance(found, Vendor) else None


_CACHE: dict[str, Vendor | None] = {}


def registered(name: str) -> Vendor | None:
    """The adapter for `name`, enabled or not; None when there is none"""
    if name not in _CACHE:
        _CACHE[name] = _load(name)
    return _CACHE[name]


def enabled(name: str | None) -> bool:
    found = registered(name or DEFAULT)
    return found is not None and found.enabled


def names() -> tuple[str, ...]:
    """The enabled vendors, in `KNOWN` order"""
    return tuple(n for n in KNOWN if enabled(n))


def get(name: str | None) -> Vendor:
    """The enabled adapter for `name` (None or empty: `DEFAULT`); `UnknownVendor` otherwise"""
    found = registered(name or DEFAULT)
    if found is None or not found.enabled:
        raise UnknownVendor(name)
    return found


def of(row: Any) -> Vendor:
    """The adapter for a store row with a `vendor` column (an order or a session)"""
    return get(row["vendor"])


def for_teardown(row: Any) -> Vendor | None:
    """The adapter that can undo what a row's vendor did (stop, remove, untrust), enabled or
    not; None when this install has none: the caller skips that step and reports it"""
    return registered(row["vendor"] or DEFAULT)


def check_effort(v: Vendor, effort: str | None) -> None:
    """`bad_args` unless `effort` is None or one `v` takes"""
    if effort is not None and effort not in v.efforts:
        raise VerbError("bad_args", detail=f"effort must be one of {', '.join(v.efforts)}")
