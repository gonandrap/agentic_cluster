# cluster hook protocol 1
"""The client's own configuration: `$CLUSTER_HOME/client.toml` (design 4)

The cap lives here, never in the cluster. Every key is optional; the table of keys, types and
defaults is in docs/client.md. `learn_cmd` unset files learnings to `client/learnings.md`;
`learn_cmd = ""` files nothing (then `cluster inbox` lists them).

Templates are split like a shell line (`shlex`) and each placeholder is substituted inside its
argument, so a learning's text is one argument and is never parsed by a shell.
"""

import shlex
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .. import home

FILE = "client.toml"
JUDGES = ("user",)
DEFAULT_CAP = 3
DEFAULT_WAIT_MINUTES = 15.0
DEFAULT_STALL_MINUTES = 30.0


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Config:
    cap: int = DEFAULT_CAP
    notify_cmd: str | None = None
    learn_cmd: str | None = None
    tick_seconds: float = 2.0
    poll_seconds: float = 60.0
    remind_minutes: float = 30.0
    #: An order waiting at `finishing` on another order this long is surfaced (inbox, notice)
    wait_minutes: float = DEFAULT_WAIT_MINUTES
    #: An order (not paused) with no progress this long, in unpaused time, is a stall
    #: (`cluster doctor`'s `stalls`, the inboxes' `stalls`, `status`'s `stalled`)
    stall_minutes: float = DEFAULT_STALL_MINUTES
    judge: str = "user"
    gh: str = "gh"
    cluster_cmd: str | None = None
    max_ready: int = 3
    review_marker: str = "/cluster"
    review_login: str | None = None
    backoff_max_seconds: float = 300.0
    #: Read the client-side project lead's transcripts into usage per order (`leadcost`)
    lead_cost: bool = True
    #: A lead turn with no new line this long is counted although no next prompt closed it
    lead_settle_minutes: float = 10.0
    #: {project: path}: a session whose cwd is inside it is that project's lead
    lead_checkouts: Mapping[str, str] = field(default_factory=dict)
    #: Final orders and idle transcripts keep only their totals after this many days
    lead_keep_days: float = 30.0

    @property
    def files_learnings(self) -> bool:
        """False only when `learn_cmd = ""`: learnings stay in `cluster inbox`"""
        return self.learn_cmd != ""


def path(base: Path | None = None) -> Path:
    return (base or home.cluster_home()) / FILE


def _number(raw: dict[str, Any], key: str, default: float) -> float:
    value = raw.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int | float) or value <= 0:
        raise ConfigError(f"{key} must be a positive number")
    return float(value)


def _template(raw: dict[str, Any], key: str) -> str | None:
    value = raw.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ConfigError(f"{key} must be a string")
    try:
        shlex.split(value)
    except ValueError as exc:
        raise ConfigError(f"{key}: {exc}") from exc
    return value


def parse(raw: dict[str, Any]) -> Config:
    unknown = set(raw) - set(Config.__dataclass_fields__)
    if unknown:
        raise ConfigError(f"unknown keys: {', '.join(sorted(unknown))}")
    cap = raw.get("cap", DEFAULT_CAP)
    if isinstance(cap, bool) or not isinstance(cap, int) or cap < 1:
        raise ConfigError("cap must be an integer >= 1")
    judge = raw.get("judge", "user")
    if judge not in JUDGES:
        raise ConfigError(f"judge must be one of {', '.join(JUDGES)} (an answering model is v1)")
    gh = raw.get("gh", "gh")
    if not isinstance(gh, str) or not gh:
        raise ConfigError("gh must be a non-empty string")
    max_ready = raw.get("max_ready", 3)
    if isinstance(max_ready, bool) or not isinstance(max_ready, int) or max_ready < 0:
        raise ConfigError("max_ready must be an integer >= 0 (0 disables the hold)")
    marker = raw.get("review_marker", "/cluster")
    if not isinstance(marker, str) or not marker.strip():
        raise ConfigError("review_marker must be a non-empty string")
    login = raw.get("review_login")
    if login is not None and (not isinstance(login, str) or not login.strip()):
        raise ConfigError("review_login must be a non-empty string")
    lead_cost = raw.get("lead_cost", True)
    if not isinstance(lead_cost, bool):
        raise ConfigError("lead_cost must be true or false")
    checkouts = raw.get("lead_checkouts", {})
    if not isinstance(checkouts, dict) or not all(
            isinstance(k, str) and k and isinstance(v, str) and v.strip()
            for k, v in checkouts.items()):
        raise ConfigError("lead_checkouts must be a table of project = \"<path>\"")
    return Config(cap=cap, max_ready=max_ready, lead_cost=lead_cost,
                  lead_settle_minutes=_number(raw, "lead_settle_minutes", 10.0),
                  lead_checkouts={k: v.strip() for k, v in checkouts.items()},
                  lead_keep_days=_number(raw, "lead_keep_days", 30.0),
                  review_marker=marker.strip(),
                  review_login=login,
                  backoff_max_seconds=_number(raw, "backoff_max_seconds", 300.0),
                  notify_cmd=_template(raw, "notify_cmd"),
                  learn_cmd=_template(raw, "learn_cmd"),
                  tick_seconds=_number(raw, "tick_seconds", 2.0),
                  poll_seconds=_number(raw, "poll_seconds", 60.0),
                  remind_minutes=_number(raw, "remind_minutes", 30.0),
                  wait_minutes=_number(raw, "wait_minutes", DEFAULT_WAIT_MINUTES),
                  stall_minutes=_number(raw, "stall_minutes", DEFAULT_STALL_MINUTES),
                  judge=judge, gh=gh, cluster_cmd=_template(raw, "cluster_cmd"))


def load(base: Path | None = None) -> Config:
    """The configuration, defaults where the file or a key is missing"""
    p = path(base)
    if not p.exists():
        return Config()
    try:
        raw = tomllib.loads(p.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"{p}: {exc}") from exc
    return parse(raw)


def render(template: str, values: dict[str, str]) -> list[str]:
    """A template's argv with each `{name}` replaced inside its own argument"""
    out = []
    for arg in shlex.split(template):
        for name, value in values.items():
            arg = arg.replace("{" + name + "}", value)
        out.append(arg)
    return out

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
