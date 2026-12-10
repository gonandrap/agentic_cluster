# cluster hook protocol 1
"""Notices to the user, through a pluggable notifier: stdout plus an optional `notify_cmd`

Each channel of a notice is delivered at most once: the outbox records which channels are done,
so a failing command is retried on the next tick without printing the line again.
"""

import subprocess
import sys
from collections.abc import Callable
from typing import Any, Protocol, TextIO

from . import config

CmdRunner = Callable[[list[str], str], int]


def run_cmd(argv: list[str], stdin: str) -> int:
    try:
        return subprocess.run(argv, input=stdin, text=True, capture_output=True,
                              timeout=60).returncode
    except (OSError, subprocess.TimeoutExpired):
        return 127


class Notifier(Protocol):
    def channels(self) -> list[str]:
        ...

    def send(self, channel: str, notice: dict[str, Any]) -> bool:
        """Deliver on one channel; False to retry later"""
        ...


class DefaultNotifier:
    """`print` always; `notify_cmd` (an argv template) when configured"""

    def __init__(self, notify_cmd: str | None, out: TextIO | None = None,
                 runner: CmdRunner = run_cmd):
        self.cmd, self.out, self.runner = notify_cmd, out, runner

    def channels(self) -> list[str]:
        return ["print", "cmd"] if self.cmd else ["print"]

    def send(self, channel: str, notice: dict[str, Any]) -> bool:
        line = notice["line"]
        if channel == "print":
            print(line, file=self.out or sys.stdout, flush=True)
            return True
        assert self.cmd is not None
        argv = config.render(self.cmd, {"line": line, "kind": notice["kind"],
                                        "order_id": notice.get("order_id") or "",
                                        "project": notice.get("project") or ""})
        return self.runner(argv, line + "\n") == 0

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
