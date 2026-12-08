"""The Claude Code background roster, `claude agents --json --all`, read once and normalised
(design 3.2, 3.4; step 6, `docs/probes/2026-12-04-step6-real-cli.md`)

Facts the reading is built on (CLI 2.1.337):
- A row whose session has no process has NO `pid` key (never `pid: null`) and no `status`.
  Liveness is decided from the `pid` key and that the pid is alive, never from `state`.
- `state` (`working`, `blocked`, `done`, `stopped`, `failed`) and `detail` are written by an
  LLM classifier: shown, never decided on.
- Names are not unique: a resume with flags starts a copy that takes the original's `-n` name.

Unknown fields are kept in `raw` and otherwise ignored.

**The row contract** every vendor's roster keeps (`Vendor.roster`; hosted vendors build rows
from their host directories, `vendors.hosted.host_row`):
- `short_id`: the id the cluster stops, removes and resumes by (Claude's short id; a hosted
  session's cluster session id). `session_id`: the CLI's own conversation id, recorded as
  `claude_session_id`; a hosted row is listed only once that id is known.
- `pid` only while the process is alive (a host: it also leads its own process group, so a
  reused pid is not taken for it); `status` (`busy`/`idle`) only with a pid.
- `state` is informational, except `blocked`: a hosted row says it while its turn's usage
  limit has not reset, as Claude's classifier does for a session waiting on one.
- `name` starts with `NAME_PREFIX` (the cluster's session name), `cwd` is the session's tree,
  `kind` is `background`.
"""

import json
import os
import re
import subprocess
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

#: The one filter for the cluster's sessions: every name the cluster gives,
#: `<cluster_id>-<role>-<task_id or lead>-<n>` (design 3.1), starts this way
NAME_PREFIX = re.compile(r"^k-[0-9a-f]{8}-")
#: Seconds `claude agents` may take
LIST_TIMEOUT_S = 60


class RosterError(RuntimeError):
    """`claude agents --json --all` failed or printed something that is not a JSON list"""


@dataclass(frozen=True)
class Row:
    """One roster row, normalised"""

    short_id: str
    session_id: str
    name: str
    cwd: str
    #: The process id, only when the row has a `pid` key and that process is alive
    pid: int | None
    #: The CLI's `busy`/`idle`, present only with a process
    status: str
    #: The classifier's state: informational only
    state: str
    kind: str
    raw: Mapping[str, Any] = field(default_factory=dict, compare=False)

    @property
    def alive(self) -> bool:
        return self.pid is not None


def pid_alive(pid: Any) -> bool:
    """A live, non-zombie process"""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists, owned by someone else
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return True  # no procfs: kill(0) is the verdict
    return stat.rsplit(")", 1)[-1].split()[0] != "Z"


def normalise(item: Mapping[str, Any]) -> Row | None:
    """A roster item as a `Row`; None for an item without a session id"""
    sid = item.get("sessionId")
    if not isinstance(sid, str) or not sid:
        return None
    short = item.get("id")
    pid = item.get("pid") if "pid" in item else None
    return Row(short_id=short if isinstance(short, str) and short else sid[:8],
               session_id=sid,
               name=str(item.get("name") or ""),
               cwd=str(item.get("cwd") or ""),
               pid=pid if pid_alive(pid) else None,
               status=str(item.get("status") or ""),
               state=str(item.get("state") or ""),
               kind=str(item.get("kind") or "background"),
               raw=dict(item))


def parse(text: str) -> list[Row]:
    try:
        data = json.loads(text or "[]")
    except ValueError as e:
        raise RosterError(f"`claude agents --json` printed no JSON: {text[:200]!r}") from e
    if not isinstance(data, list):
        raise RosterError("`claude agents --json` did not print a list")
    rows = [normalise(i) for i in data if isinstance(i, dict)]
    return [r for r in rows if r is not None]


def list_all(env: Mapping[str, str] | None = None, timeout: float = LIST_TIMEOUT_S) -> list[Row]:
    """Every row of `claude agents --json --all`"""
    try:
        p = subprocess.run(["claude", "agents", "--json", "--all"], capture_output=True,
                           text=True, timeout=timeout,
                           env=dict(env) if env is not None else None)
    except FileNotFoundError as e:
        raise RosterError("claude is not on PATH") from e
    except subprocess.TimeoutExpired as e:
        raise RosterError(f"`claude agents` took over {timeout} s") from e
    if p.returncode != 0:
        raise RosterError(f"`claude agents` exited {p.returncode}: {p.stderr.strip()[:300]}")
    return parse(p.stdout)


def select(rows: Iterable[Row], ids: Iterable[str] = (), *,
           names: re.Pattern[str] = NAME_PREFIX) -> list[Row]:
    """The background rows that are the cluster's: a name the cluster gives, or a session id
    in `ids` (the store's recorded ids). Any vendor's rows (`vendors.Vendor.roster`)"""
    wanted = set(ids)
    return [r for r in rows if r.kind == "background"
            and (r.session_id in wanted or names.match(r.name))]


def read(ids: Iterable[str] = (), *, names: re.Pattern[str] = NAME_PREFIX,
         env: Mapping[str, str] | None = None) -> list[Row]:
    """One `claude` roster call, `select`ed"""
    return select(list_all(env), ids, names=names)


def by_id(rows: Sequence[Row], session_id: str) -> Row | None:
    return next((r for r in rows if r.session_id == session_id), None)


def by_short(rows: Sequence[Row], short_id: str) -> Row | None:
    return next((r for r in rows if r.short_id == short_id), None)


def by_name(rows: Sequence[Row], name: str) -> list[Row]:
    """Every row with this name: more than one is a duplicate (a forked copy)"""
    return [r for r in rows if r.name == name]
