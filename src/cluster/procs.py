# cluster hook protocol 1
"""Which long-running cluster processes run, and from which install

`cluster supervisor run`, `cluster client run` and `cluster ui` each write
`$CLUSTER_HOME/run/<kind>-<pid>.json` as they start (`{kind, pid, version, commit,
started_at}`, the version and commit of the code that process imported) and remove it as they
exit. `cluster doctor` lists the records whose process is alive (`listed`) and reports each
one whose version or commit differs from the installed package: after `uv tool install
--force` a process that was not restarted keeps running the old code.

A record whose process is gone (killed, crashed) is left behind and ignored; the next start of
the same kind removes the dead records of its kind. A process is identified exactly: its pid
and its start time (`/proc/<pid>/stat`, field 22, recorded as `start_ticks`), so a pid the
kernel gave to another program since is not taken for it. Without `/proc` only the pid is
checked.

Store-free on purpose: the thin client imports it (`build`, `layout`, `home` only).
"""

import contextlib
import json
import os
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from . import build, layout

KINDS = ("supervisor", "client", "ui")
DIR = "run"


def run_dir(home: Path | None = None) -> Path:
    return layout.home_dir(home) / DIR


def installed() -> tuple[str, str | None]:
    """(version, commit) of the installed package, as `cluster doctor` reports it"""
    return build.installed()


def start_ticks(pid: int) -> int | None:
    """The process's start time in clock ticks since boot (`/proc/<pid>/stat` field 22), or
    None when there is no such process or no `/proc`"""
    try:
        raw = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    try:  # the command name (field 2) may hold spaces and parentheses: split after its end
        return int(raw[raw.rindex(")") + 2:].split()[19])
    except (ValueError, IndexError):
        return None


def alive(pid: int, started: int | None = None) -> bool:
    """The recorded process still runs: `pid` exists and, where `/proc` tells, it started at
    `started` (a reused pid did not)"""
    if Path("/proc/self/stat").exists():
        now = start_ticks(pid)
        return now is not None and (started is None or now == started)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _write(path: Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}")
    tmp.write_text(json.dumps(record, sort_keys=True) + "\n")
    os.replace(tmp, path)


def record(kind: str, home: Path | None = None, *, pid: int | None = None,
           version: tuple[str, str | None] | None = None) -> Path:
    """Write this process's record; dead records of the same kind are removed first"""
    if kind not in KINDS:
        raise ValueError(f"unknown process kind {kind!r}")
    root = run_dir(home)
    for old in listed(home, live_only=False):
        if old["kind"] == kind and not old["alive"]:
            Path(old["path"]).unlink(missing_ok=True)
    me = os.getpid() if pid is None else pid
    ver, commit = installed() if version is None else version
    path = root / f"{kind}-{me}.json"
    _write(path, {"kind": kind, "pid": me, "version": ver, "commit": commit,
                  "started_at": time.time(), "start_ticks": start_ticks(me)})
    return path


def forget(path: Path) -> None:
    with contextlib.suppress(OSError):
        path.unlink(missing_ok=True)


@contextlib.contextmanager
def running(kind: str, home: Path | None = None) -> Iterator[Path | None]:
    """The record of this process while the body runs; a record that cannot be written
    never stops the process (yields None)"""
    try:
        path: Path | None = record(kind, home)
    except OSError:
        path = None
    try:
        yield path
    finally:
        if path is not None:
            forget(path)


def listed(home: Path | None = None, *, live_only: bool = True) -> list[dict[str, Any]]:
    """Every readable record, with `alive` and `path`; only live ones unless `live_only` is
    False. Unreadable files are skipped: this is a report, never a crash"""
    root = run_dir(home)
    out: list[dict[str, Any]] = []
    try:
        files = sorted(root.glob("*.json"))
    except OSError:
        return out
    for f in files:
        try:
            rec = json.loads(f.read_text())
            pid = int(rec["pid"])
            kind = str(rec["kind"])
            ticks = rec.get("start_ticks")
            ticks = None if ticks is None else int(ticks)
        except (OSError, ValueError, KeyError, TypeError):
            continue
        is_alive = alive(pid, ticks)
        if live_only and not is_alive:
            continue
        out.append({"kind": kind, "pid": pid, "version": rec.get("version"),
                    "commit": rec.get("commit"), "started_at": rec.get("started_at"),
                    "alive": is_alive, "path": str(f)})
    return out


def stale(proc: dict[str, Any], version: str, commit: str | None) -> bool:
    """`proc` runs other code than the installed `version`/`commit`"""
    if commit is not None or proc.get("commit") is not None:
        return proc.get("commit") != commit
    return proc.get("version") != version


def short(commit: str | None, version: str | None) -> str:
    return commit[:12] if commit else str(version)

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
