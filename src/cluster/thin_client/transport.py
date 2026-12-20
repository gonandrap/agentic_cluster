# cluster hook protocol 1
"""How the client reaches the cluster and GitHub: public verbs and `gh`, nothing else

The client stands in for a future external client, so it never opens the store: every read
and write is a `cluster <verb> --json` call and its one printed object (design 2).

Every verb's argv is built by `command`: options as `--name=value` (so a value starting with a
dash stays a value; True is the bare flag `--name`, False and None leave it out), then `--json`,
then `--`, then the positionals (so an answer such as `--json` or `-h` is text, never an option).
A verb with subcommands (`SUBCOMMAND_VERBS`: `exp`) takes its first positional, the subcommand,
right after the verb, before the options: `exp release --command-id=X --json -- <exp_id>`.
"""

import contextlib
import io
import json
import os
import shlex
import subprocess
import sys
from collections.abc import Sequence
from typing import Any, Protocol

from .. import CONTRACT

Options = Sequence[tuple[str, str | int | bool | None]]


class ContractMismatch(Exception):
    """The cluster speaks another contract (or its store is newer than its code): stop"""


#: Verbs whose first positional is a subcommand their handler dispatches on (`cluster exp`)
SUBCOMMAND_VERBS = frozenset({"exp"})


def command(verb: str, positionals: Sequence[str] = (), options: Options = ()) -> list[str]:
    opts = [f"--{name}" if value is True else f"--{name}={value}"
            for name, value in options if value is not None and value is not False]
    head = [verb]
    if verb in SUBCOMMAND_VERBS and positionals:
        head, positionals = [verb, positionals[0]], positionals[1:]
    # argparse refuses a bare trailing `--` when the verb takes no positionals
    return [*head, *opts, "--json", *(["--", *positionals] if positionals else [])]


def check_contract(out: dict[str, Any]) -> None:
    """Raise `ContractMismatch` unless a reply the cluster printed carries our contract"""
    if out.get("error") == "schema_too_new":
        raise ContractMismatch(f"schema_too_new: {out.get('detail')}")
    if not out.get("transport") and out.get("contract") != CONTRACT:
        raise ContractMismatch(f"cluster replied with contract {out.get('contract')!r},"
                               f" this client speaks {CONTRACT}")


class Transport(Protocol):
    def call(self, verb: str, positionals: Sequence[str] = (),
             options: Options = ()) -> tuple[int, dict[str, Any]]:
        """Run `cluster <verb> ... --json -- <positionals>`; (exit code, the printed object).
        A reply the transport made itself (nothing printed) carries `transport: true`"""
        ...


def _parse(code: int, out: str) -> tuple[int, dict[str, Any]]:
    lines = [line for line in out.strip().splitlines() if line.strip()]
    try:
        obj = json.loads(lines[-1]) if lines else None
    except ValueError:
        obj = None
    if not isinstance(obj, dict):
        return 4, {"ok": False, "error": "internal", "detail": "no JSON object printed",
                   "exit": code, "transport": True}
    return code, obj


class SubprocessTransport:
    """The cluster CLI as a child process (the default; what an external client does)"""

    def __init__(self, cmd: str | None = None, timeout: float = 60.0):
        self.prefix = shlex.split(cmd) if cmd else [sys.executable, "-m", "cluster"]
        self.timeout = timeout

    def call(self, verb: str, positionals: Sequence[str] = (),
             options: Options = ()) -> tuple[int, dict[str, Any]]:
        try:
            # the client's own calls are not the project lead's: `leadcost` records none
            p = subprocess.run([*self.prefix, *command(verb, positionals, options)],
                               capture_output=True, text=True, timeout=self.timeout,
                               env={**os.environ, "CLUSTER_CLIENT_LOOP": "1"})
        except (OSError, subprocess.TimeoutExpired) as exc:
            return 4, {"ok": False, "error": "internal", "detail": str(exc), "transport": True}
        return _parse(p.returncode, p.stdout)


class InProcessTransport:
    """The same verbs through `cluster.cli.main` in this process, output captured"""

    def call(self, verb: str, positionals: Sequence[str] = (),
             options: Options = ()) -> tuple[int, dict[str, Any]]:
        from ..cli import main

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = main(command(verb, positionals, options))
        return _parse(code, buf.getvalue())


class Gh(Protocol):
    def run(self, *argv: str) -> tuple[int, str, str]:
        ...


class GhCli:
    """`gh` as a child process. The client only ever reads PRs (`pr view`) and repository
    collaborator permissions (`api`)"""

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

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
