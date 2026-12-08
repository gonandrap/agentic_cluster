"""Which long-running cluster processes run, and from which install

`cluster supervisor run`, `cluster client run` and `cluster ui` each write
`$CLUSTER_HOME/run/<kind>-<pid>.json` as they start (`{kind, pid, version, commit,
started_at}`, the version and commit of the code that process imported) and remove it as they
exit. `cluster doctor` lists the records whose process is alive (`listed`) and reports each
one whose version or commit differs from the installed package: after `uv tool install
--force` a process that was not restarted keeps running the old code.

A record whose process is gone (killed, crashed) is left behind and ignored; the next start of
the same kind removes the dead records of its kind. A pid reused by another program is told
apart by its command line, which must name `cluster`.
"""

import contextlib
import json
import os
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from . import layout

KINDS = ("supervisor", "client", "ui")
DIR = "run"


def run_dir(home: Path | None = None) -> Path:
    return layout.home_dir(home) / DIR


def installed() -> tuple[str, str | None]:
    """(version, commit) of the installed package, as `cluster doctor` reports it"""
    from .doctor import installed as found

    return found()


def alive(pid: int) -> bool:
    """`pid` runs, and (where `/proc` says) its command line names `cluster`"""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    except OSError:
        return False
    cmdline = Path(f"/proc/{pid}/cmdline")
    try:
        return b"cluster" in cmdline.read_bytes()
    except OSError:
        return True  # no /proc: the signal check is all there is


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
                  "started_at": time.time()})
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
        except (OSError, ValueError, KeyError, TypeError):
            continue
        is_alive = alive(pid)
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
