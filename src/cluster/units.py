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
from pathlib import Path

from . import layout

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


def unit_text(name: str, home: Path | None = None, exe: str | None = None,
              path: str | None = None) -> str:
    """The user unit `name` (`SUPERVISOR`, `CLIENT` or `UI`) for this cluster home"""
    from .adapter import resolve_cluster_bin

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
