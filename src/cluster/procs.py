# cluster hook protocol 1
"""Which long-running cluster processes run, and from which install

`cluster supervisor run`, `cluster client run`, `cluster ui`, `cluster agy-holder` and
`cluster codex-holder` each write `$CLUSTER_HOME/run/<kind>-<pid>.json` as they start
(`{kind, pid, version, commit, started_at}`, plus optional `session_dir`, `schema_version`,
`binary`; the version and commit of the code that process imported) and remove it as they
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
import ctypes
import functools
import json
import os
import struct
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from . import build, layout

_CTL_KERN = 1
_KERN_PROC = 14
_KERN_PROC_PID = 1
_DARWIN_SZOMB = 5
_DARWIN_KINFO_MIN = 44
_DARWIN_BUF_SIZE = 1024

KINDS = ("supervisor", "client", "ui", "agy-holder", "codex-holder")
DIR = "run"
SCHEMA_TOO_NEW_FILE = "schema-too-new.json"
_EXTRA_FIELDS = ("session_dir", "schema_version", "binary")


def run_dir(home: Path | str | None = None) -> Path:
    h = Path(home) if isinstance(home, str) else home
    return layout.home_dir(h) / DIR


def installed() -> tuple[str, str | None]:
    """(version, commit) of the installed package, as `cluster doctor` reports it"""
    return build.installed()


def _proc_state_and_ticks(pid: int) -> tuple[str | None, int | None]:
    """`(state, start_ticks)` from `/proc/<pid>/stat`, or `(None, None)` when unavailable"""
    try:
        raw = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None, None
    try:  # the command name (field 2) may hold spaces and parentheses: split after its end
        fields = raw[raw.rindex(")") + 2:].split()
        return fields[0], int(fields[19])
    except (ValueError, IndexError):
        return None, None


def start_ticks(pid: int) -> int | None:
    """The process's start time in clock ticks since boot (`/proc/<pid>/stat` field 22), or
    None when there is no such process or no `/proc`"""
    return _proc_state_and_ticks(pid)[1]


@functools.cache
def _darwin_sysctl() -> Any:
    libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
    fn = libc.sysctl
    fn.argtypes = [ctypes.POINTER(ctypes.c_int), ctypes.c_uint, ctypes.c_void_p,
                   ctypes.POINTER(ctypes.c_size_t), ctypes.c_void_p, ctypes.c_size_t]
    fn.restype = ctypes.c_int
    return fn


def _darwin_is_zombie(pid: int) -> bool:
    """True when `pid` on 64-bit Darwin is a zombie (`SZOMB` in `kinfo_proc.p_stat`)"""
    if sys.platform != "darwin" or ctypes.sizeof(ctypes.c_void_p) != 8:
        return False
    try:
        mib = (ctypes.c_int * 4)(_CTL_KERN, _KERN_PROC, _KERN_PROC_PID, pid)
        buf = ctypes.create_string_buffer(_DARWIN_BUF_SIZE)
        size = ctypes.c_size_t(_DARWIN_BUF_SIZE)
        if _darwin_sysctl()(mib, 4, buf, ctypes.byref(size), None, 0) != 0:
            return False
        if size.value < _DARWIN_KINFO_MIN or struct.unpack_from("@i", buf.raw, 40)[0] != pid:
            return False
        return buf.raw[36] == _DARWIN_SZOMB
    except OSError:
        return False


def alive(pid: int, started: int | None = None) -> bool:
    """The recorded process still runs: `pid` exists and, where `/proc` or Darwin sysctl
    tells, it is not a zombie and started at `started` (a reused pid did not)"""
    if Path("/proc/self/stat").exists():
        state, now = _proc_state_and_ticks(pid)
        return (now is not None and state not in ("Z", "X")
                and (started is None or now == started))
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return not _darwin_is_zombie(pid)
    except OSError:
        return False
    return not _darwin_is_zombie(pid)


def _write(path: Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}")
    try:
        tmp.write_text(json.dumps(record, sort_keys=True) + "\n")
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise


def record(kind: str, home: Path | str | None = None, *, pid: int | None = None,
           version: tuple[str, str | None] | None = None,
           session_dir: str | Path | None = None,
           schema_version: int | None = None,
           binary: str | None = None) -> Path:
    """Write this process's record; dead records of the same kind are removed first while
    live records of the same kind (e.g. concurrent holders) are preserved"""
    if kind not in KINDS:
        raise ValueError(f"unknown process kind {kind!r}")
    root = run_dir(home)
    for old in listed(home, live_only=False):
        if old["kind"] == kind and not old["alive"]:
            with contextlib.suppress(OSError):
                Path(old["path"]).unlink(missing_ok=True)
    me = os.getpid() if pid is None else pid
    ver, commit = installed() if version is None else version
    path = root / f"{kind}-{me}.json"
    rec: dict[str, Any] = {
        "kind": kind, "pid": me, "version": ver, "commit": commit,
        "started_at": time.time(), "start_ticks": start_ticks(me),
    }
    if session_dir is not None:
        rec["session_dir"] = str(session_dir)
    if schema_version is not None:
        rec["schema_version"] = int(schema_version)
    if binary is not None:
        rec["binary"] = str(binary)
    _write(path, rec)
    return path


def forget(path: Path) -> None:
    with contextlib.suppress(OSError):
        path.unlink(missing_ok=True)


@contextlib.contextmanager
def running(kind: str, home: Path | str | None = None, *,
            session_dir: str | Path | None = None,
            schema_version: int | None = None,
            binary: str | None = None) -> Iterator[Path | None]:
    """The record of this process while the body runs; a record that cannot be written
    never stops the process (yields None)"""
    try:
        path: Path | None = record(kind, home, session_dir=session_dir,
                                   schema_version=schema_version, binary=binary)
    except OSError:
        path = None
    try:
        yield path
    finally:
        if path is not None:
            forget(path)


def listed(home: Path | str | None = None, *, live_only: bool = True) -> list[dict[str, Any]]:
    """Every readable record, with `alive` and `path`; only live ones unless `live_only` is
    False. Unreadable files and non-process marker files are skipped: this is a report,
    never a crash"""
    root = run_dir(home)
    out: list[dict[str, Any]] = []
    try:
        files = sorted(root.glob("*.json"))
    except OSError:
        return out
    for f in files:
        if f.name == SCHEMA_TOO_NEW_FILE or f.name.startswith("."):
            continue
        try:
            rec = json.loads(f.read_text())
            if not isinstance(rec, dict):
                continue
            if "store_schema" in rec and "started_at" not in rec:
                continue
            pid = int(rec["pid"])
            kind = str(rec["kind"])
            ticks = rec.get("start_ticks")
            ticks = None if ticks is None else int(ticks)
        except (OSError, ValueError, KeyError, TypeError):
            continue
        is_alive = alive(pid, ticks)
        if live_only and not is_alive:
            continue
        entry: dict[str, Any] = {
            "kind": kind, "pid": pid, "version": rec.get("version"),
            "commit": rec.get("commit"), "started_at": rec.get("started_at"),
            "alive": is_alive, "path": str(f),
        }
        for key in _EXTRA_FIELDS:
            if key in rec:
                entry[key] = rec[key]
        out.append(entry)
    return out


def _infer_kind(root: Path, pid: int) -> str | None:
    """Best-effort lookup of the running process's recorded kind in `root`"""
    for k in KINDS:
        if (root / f"{k}-{pid}.json").is_file():
            return k
    return None


def record_schema_too_new(home: Path | str | None, *, store_schema: int, code_schema: int,
                          pid: int | None = None, kind: str | None = None,
                          detail: str = "") -> Path | None:
    """Atomically write/update `$CLUSTER_HOME/run/schema-too-new.json`, incrementing `count`
    and preserving `first_ts`. Never raises."""
    try:
        root = run_dir(home)
        path = root / SCHEMA_TOO_NEW_FILE
        now = time.time()
        me = os.getpid() if pid is None else pid
        resolved_kind = kind if kind is not None else _infer_kind(root, me)
        prev = schema_too_new_record(home) or {}
        raw_count = prev.get("count")
        count = (int(raw_count) if isinstance(raw_count, int) and not isinstance(raw_count, bool)
                 and raw_count >= 0 else 0) + 1
        raw_first = prev.get("first_ts")
        first_ts = (float(raw_first) if isinstance(raw_first, int | float)
                    and not isinstance(raw_first, bool) else now)
        rec: dict[str, Any] = {
            "count": count,
            "first_ts": first_ts,
            "last_ts": now,
            "store_schema": int(store_schema),
            "code_schema": int(code_schema),
            "pid": int(me),
            "kind": resolved_kind,
            "detail": str(detail)[:300],
        }
        _write(path, rec)
        return path
    except Exception:  # noqa: BLE001 - best-effort marker, never raises
        return None


def schema_too_new_record(home: Path | str | None = None) -> dict[str, Any] | None:
    """Read `$CLUSTER_HOME/run/schema-too-new.json` safely; None when absent or unreadable"""
    try:
        data = json.loads((run_dir(home) / SCHEMA_TOO_NEW_FILE).read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def clear_schema_too_new(home: Path | str | None = None) -> None:
    """Remove `$CLUSTER_HOME/run/schema-too-new.json` safely; never raises"""
    with contextlib.suppress(OSError):
        (run_dir(home) / SCHEMA_TOO_NEW_FILE).unlink(missing_ok=True)


def stale(proc: dict[str, Any], version: str, commit: str | None) -> bool:
    """`proc` runs other code than the installed `version`/`commit`"""
    if commit is not None or proc.get("commit") is not None:
        return proc.get("commit") != commit
    return proc.get("version") != version


def short(commit: str | None, version: str | None) -> str:
    if commit:
        return commit[:12]
    return str(version) if version is not None else "unknown"

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
