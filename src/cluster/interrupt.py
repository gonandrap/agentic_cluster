# cluster hook protocol 1
"""A child that did not finish, and this process's own stop request

A `git` or `gh` killed by a signal (the service manager stopping the unit, an OOM kill, a
terminal's Ctrl-C) or by the caller's time limit said nothing about the repository or the PR:
its exit code is never a verdict. `unknown(code)` says so; callers raise instead of reading
such a code (`gitcmd.GitError.interrupted`, `ghcmd.GhError.interrupted`), so the step is
retried on the next tick with the usual error accounting.

`request_stop` is what a long-running loop's SIGTERM/SIGINT handler sets (the supervisor's
`Loop`): the current tick finishes its in-flight step, starts nothing new, and a step that
was interrupted while stopping is not reported as a failure (`stopping`).
"""

import threading

#: Python reports a child killed by signal N as -N; a shell between us and the child reports
#: 128+N. Only SIGINT, SIGKILL and SIGTERM count from a shell: 129 is git's usage error and
#: 141 (SIGPIPE) is a reader closing a pipe early, both ordinary exits.
SHELL_SIGNALLED = (130, 137, 143)
#: The exit code the wrappers record for a child they killed after its time limit
TIMED_OUT = 124

_stop = threading.Event()


def signalled(code: int | None) -> bool:
    """`code` is a child's exit by a signal, not its own"""
    return code is not None and (code < 0 or code in SHELL_SIGNALLED)


def unknown(code: int | None) -> bool:
    """The child did not finish: killed by a signal or after its time limit"""
    return signalled(code) or code == TIMED_OUT


def request_stop() -> None:
    _stop.set()


def stopping() -> bool:
    return _stop.is_set()


def reset() -> None:
    """A new loop in this process (tests run several): no stop requested"""
    _stop.clear()

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
