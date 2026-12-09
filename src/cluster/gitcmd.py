"""Running `git` for the supervisor: a clean environment, errors as `GitError`

A git killed by a signal (or, with a `timeout`, after it) raises `GitError` even with
`check=False`: its exit code is not git's answer, so no caller may read it as one
(`interrupt.unknown`); the step fails and is retried on the next tick.
"""

import os
import subprocess
from collections.abc import Sequence
from pathlib import Path

from . import harness, interrupt

#: Variables that would point git at another repository or inject config
_SCRUB = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
          "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_COMMON_DIR", "GIT_CONFIG",
          "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT", "GIT_CONFIG_GLOBAL", "GIT_NAMESPACE",
          "GIT_CEILING_DIRECTORIES")


class GitError(RuntimeError):
    def __init__(self, args: Sequence[str], code: int, stderr: str) -> None:
        super().__init__(f"git {' '.join(args)} exited {code}: {stderr.strip()[:500]}")
        self.git_args, self.code, self.stderr = list(args), code, stderr

    @property
    def interrupted(self) -> bool:
        """git did not finish (a signal, a time limit): nothing is known, retry"""
        return interrupt.unknown(self.code)


def env() -> dict[str, str]:
    """The supervisor's environment less `harness.SCRUB_ENV` and git's repository pointers"""
    out = {k: v for k, v in harness.scrub_env(os.environ).items() if k not in _SCRUB}
    out["GIT_TERMINAL_PROMPT"] = "0"
    return out


#: `hardened`'s deadline
HARDENED_TIMEOUT_S = 10


def hardened(git_dir: Path | str, *args: str, timeout: float = HARDENED_TIMEOUT_S
             ) -> subprocess.CompletedProcess[bytes]:
    """`git --git-dir=<git_dir> <args>`, the repository given, never discovered from a tree
    (a `.git` pointer a session can write), and no work tree (`--bare`). No program the repository's
    configuration names may run: no fsmonitor, no hooks, no replace objects, no lazy fetch, no
    transport, ssh or askpass; no global or system configuration; a minimal environment and
    no stdin. The repository's own config is still read (G10: the clone's `.git/config` stays
    writable to a session). `GIT_NO_LAZY_FETCH` needs git 2.44+; an older git ignores it and
    `protocol.allow=never` still refuses every transport"""
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.devnull, "LC_ALL": "C",
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
           "GIT_TERMINAL_PROMPT": "0", "GIT_NO_REPLACE_OBJECTS": "1", "GIT_PAGER": "cat",
           "GIT_NO_LAZY_FETCH": "1", "GIT_PROTOCOL_FROM_USER": "0"}
    config = ("core.fsmonitor=false", f"core.hooksPath={os.devnull}",
              "core.untrackedCache=false", "protocol.allow=never", "core.sshCommand=",
              "core.askPass=")
    argv = ["git", "--no-optional-locks", "--no-pager"]
    for item in config:
        argv += ["-c", item]
    return subprocess.run([*argv, "--bare", f"--git-dir={git_dir}", *args], cwd=str(git_dir),
                          capture_output=True, timeout=timeout, env=env,
                          stdin=subprocess.DEVNULL)


def run(*args: str, cwd: Path | str | None = None, check: bool = True,
        config: Sequence[str] = (), timeout: float | None = None
        ) -> subprocess.CompletedProcess[str]:
    """`git [-c k=v]... <args>` in `cwd`; raises `GitError` on a non-zero exit when `check`,
    and always when git was killed by a signal or after `timeout` (code 124)"""
    argv = ["git"]
    for item in config:
        argv += ["-c", item]
    argv += list(args)
    try:
        p = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, env=env(),
                           timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise GitError(argv[1:], interrupt.TIMED_OUT,
                       f"timed out after {int(timeout or 0)} s") from exc
    if p.returncode != 0 and (check or interrupt.signalled(p.returncode)):
        raise GitError(argv[1:], p.returncode, p.stderr)
    return p


def out(*args: str, cwd: Path | str | None = None, config: Sequence[str] = ()) -> str:
    return run(*args, cwd=cwd, config=config).stdout.strip()
