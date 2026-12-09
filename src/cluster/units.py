"""The systemd user units of the long-running cluster processes (README "Services")

`cluster supervisor unit`, `cluster client unit` and `cluster ui unit` print one each; the
cluster never writes them into `~/.config/systemd/user/` nor runs `systemctl` itself (except
`cluster upgrade`, which the operator runs, through its injectable runner).

Each unit carries the absolute `cluster` (as the supervisor resolves it), `CLUSTER_HOME` and
the `PATH` captured when it is printed (where `claude`, `git` and `gh` are found), nothing else
of the environment, so nothing secret.

Stopping: `KillMode=mixed` sends SIGTERM to the main process only. The supervisor and the
client loop then finish the step in flight (each child `git`, `gh` or `cluster` call runs to
its end, unsignalled), start nothing new and exit 0. Whatever is left in the unit's control
group when the main process has exited, or when `TimeoutStopSec` runs out, gets SIGKILL: the
timeout is above each loop's own bound (the supervisor's `Config.stop_grace_s` for its queue
threads, after the stage in flight; the client's step in flight), so it is a backstop, not the
way a stop ends. With the default `KillMode=control-group` every `git` and `gh` child got
SIGTERM at once, and died mid-step.
"""

import os
import re
import secrets
import shutil
from pathlib import Path

from . import layout
from .exe import resolve_cluster_bin

#: Unit names `cluster upgrade` and the docs use
SUPERVISOR = "cluster-supervisor"
CLIENT = "cluster-client"
UI = "cluster-ui"

_COMMON = """\
[Service]
Type=simple
Environment="CLUSTER_HOME={home}"
Environment="PATH={path}"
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


#: The first stderr line of a `systemd-run` that never ran the command (as Jarvis OS
#: `systemd_units`): the command is then run once without a scope
_SCOPE_FAILED = re.compile(
    r"^(Failed to (connect to (user scope )?bus|create bus connection|start transient scope unit"
    r"|find executable|wait until scope unit|request name)|systemd-run: )", re.MULTILINE)
CGROUP_FILE = "/proc/self/cgroup"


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


def scope_prefix() -> list[str]:
    """`systemd-run --user --scope ... --` when this process runs inside a cluster unit and
    `systemd-run` exists, else []. A `claude --bg` call that finds no Claude Code daemon
    starts one as its own descendant, in the caller's cgroup: in a cluster unit, the unit's
    next stop (`KillMode=mixed`: SIGKILL to what is left once the main process exits) kills
    the daemon and every session it hosts. In a scope of its own the daemon outlives any
    restart of the unit (design 3.2 "Upgrading while sessions work")"""
    if own_unit() is None:
        return []
    exe = shutil.which("systemd-run")
    if exe is None:
        return []
    return [exe, "--user", "--scope", "--collect", "--quiet",
            f"--unit=cluster-claude-{secrets.token_hex(4)}", "--"]


def scope_failed(returncode: int, stderr: str) -> bool:
    """Did `systemd-run` fail before running the command? (then it never ran)"""
    return returncode != 0 and bool(_SCOPE_FAILED.search(stderr or ""))


def unit_text(name: str, home: Path | None = None, exe: str | None = None,
              path: str | None = None) -> str:
    """The user unit `name` (`SUPERVISOR`, `CLIENT` or `UI`) for this cluster home"""
    description, command, kill_mode = KINDS[name]
    resolved = layout.home_dir(home)
    search = os.environ.get("PATH", "") if path is None else path
    head = (f"[Unit]\nDescription={description} ({resolved})\n"
            "After=network-online.target\n")
    if name == CLIENT:
        head += f"After={SUPERVISOR}.service\n"
    return head + "\n" + _COMMON.format(
        home=resolved, path=search, exe=exe or resolve_cluster_bin(None), command=command,
        kill_mode=kill_mode, timeout=TIMEOUT_STOP_S[name])
