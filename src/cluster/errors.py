# cluster hook protocol 1
"""Errors a verb returns as `{ok: false, error, ...}` (design 2)"""

from typing import Any


class VerbError(Exception):
    """A refusal the caller sees: `error` is the contract's error code, `fields` ride along"""

    def __init__(self, error: str, **fields: Any) -> None:
        super().__init__(error)
        self.error = error
        self.fields = fields

    def payload(self) -> dict[str, Any]:
        return {"ok": False, "error": self.error, **self.fields}


class StateChanged(VerbError):
    """A compare-and-set matched no row: someone else moved it first (design 2)"""

    def __init__(self, state: str | None) -> None:
        super().__init__("state_changed", state=state)
        self.state = state


class Busy(VerbError):
    """The store stayed locked past the caller's `busy_deadline` (design 2; exit code 3)"""

    def __init__(self, waited_s: float, detail: str) -> None:
        super().__init__("busy", waited_s=round(waited_s, 3), detail=detail)


class IllegalTransition(ValueError):
    """A move the state machine's table does not list; a bug in the caller, never a race"""

    def __init__(self, machine: str, frm: str, to: str) -> None:
        super().__init__(f"{machine}: {frm} -> {to} is not a legal transition")
        self.machine, self.frm, self.to = machine, frm, to

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
