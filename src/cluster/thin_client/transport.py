"""How the client reaches the cluster and GitHub: public verbs and `gh`, nothing else

The client stands in for a future external client, so it never opens `cluster.db`: every read
and write is a `cluster <verb> --json` call and its one printed object (design 2).
"""

import contextlib
import io
import json
import shlex
import subprocess
import sys
from typing import Any, Protocol


class Transport(Protocol):
    def call(self, *argv: str) -> tuple[int, dict[str, Any]]:
        """Run `cluster <argv> --json`; (exit code, the printed object)"""
        ...


def _parse(code: int, out: str) -> tuple[int, dict[str, Any]]:
    lines = [line for line in out.strip().splitlines() if line.strip()]
    try:
        obj = json.loads(lines[-1]) if lines else None
    except ValueError:
        obj = None
    if not isinstance(obj, dict):
        return 4, {"ok": False, "error": "internal", "detail": "no JSON object printed",
                   "exit": code}
    return code, obj


class SubprocessTransport:
    """The cluster CLI as a child process (the default; what an external client does)"""

    def __init__(self, cmd: str | None = None, timeout: float = 60.0):
        self.prefix = shlex.split(cmd) if cmd else [sys.executable, "-m", "cluster"]
        self.timeout = timeout

    def call(self, *argv: str) -> tuple[int, dict[str, Any]]:
        try:
            p = subprocess.run([*self.prefix, *argv, "--json"], capture_output=True,
                               text=True, timeout=self.timeout)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return 4, {"ok": False, "error": "internal", "detail": str(exc)}
        return _parse(p.returncode, p.stdout)


class InProcessTransport:
    """The same verbs through `cluster.cli.main` in this process, output captured"""

    def call(self, *argv: str) -> tuple[int, dict[str, Any]]:
        from ..cli import main

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = main([*argv, "--json"])
        return _parse(code, buf.getvalue())


class Gh(Protocol):
    def run(self, *argv: str) -> tuple[int, str, str]:
        ...


class GhCli:
    """`gh` as a child process. The client only ever reads PRs: `pr view`"""

    def __init__(self, exe: str = "gh", timeout: float = 60.0):
        self.exe, self.timeout = exe, timeout

    def run(self, *argv: str) -> tuple[int, str, str]:
        if argv[:2] == ("pr", "merge"):
            raise RuntimeError("the client never merges: the user clicks merge")
        try:
            p = subprocess.run([self.exe, *argv], capture_output=True, text=True,
                               timeout=self.timeout)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return 127, "", str(exc)
        return p.returncode, p.stdout, p.stderr
