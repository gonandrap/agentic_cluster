"""Running `git` for the supervisor: a clean environment, errors as `GitError`"""

import os
import subprocess
from collections.abc import Sequence
from pathlib import Path

from . import harness

#: Variables that would point git at another repository or inject config
_SCRUB = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
          "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_COMMON_DIR", "GIT_CONFIG",
          "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT", "GIT_CONFIG_GLOBAL", "GIT_NAMESPACE",
          "GIT_CEILING_DIRECTORIES")


class GitError(RuntimeError):
    def __init__(self, args: Sequence[str], code: int, stderr: str) -> None:
        super().__init__(f"git {' '.join(args)} exited {code}: {stderr.strip()[:500]}")
        self.git_args, self.code, self.stderr = list(args), code, stderr


def env() -> dict[str, str]:
    """The supervisor's environment less `harness.SCRUB_ENV` and git's repository pointers"""
    out = {k: v for k, v in harness.scrub_env(os.environ).items() if k not in _SCRUB}
    out["GIT_TERMINAL_PROMPT"] = "0"
    return out


def run(*args: str, cwd: Path | str | None = None, check: bool = True,
        config: Sequence[str] = ()) -> subprocess.CompletedProcess[str]:
    """`git [-c k=v]... <args>` in `cwd`; raises `GitError` on a non-zero exit when `check`"""
    argv = ["git"]
    for item in config:
        argv += ["-c", item]
    argv += list(args)
    p = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, env=env())
    if check and p.returncode != 0:
        raise GitError(argv[1:], p.returncode, p.stderr)
    return p


def out(*args: str, cwd: Path | str | None = None, config: Sequence[str] = ()) -> str:
    return run(*args, cwd=cwd, config=config).stdout.strip()
