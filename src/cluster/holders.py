# cluster hook protocol 1
"""Discovery and graceful shutdown of live vendor holder processes (`agy-holder`, `codex-holder`).

Combines two sources so both current and legacy holders (started by older commits before holder
`procs` records existed) are found:

1. `$CLUSTER_HOME/run/{agy,codex}-holder-<pid>.json` (`procs.listed`), AND
2. Live session directories under `<home>/{agy,codex}/<cluster_id>/<session_id>` (or
   `<home>/{agy,codex}/sessions/<id>`) whose `lock` file is held (`agy.alive` / `holder.alive`).

`stop_home_holders` stops every live holder of a home using each vendor's own graceful stop
semantics (`agy.stop_holder` / `holder.stop_holder`), falling back to `SIGTERM` then `SIGKILL`
only when a holder refuses to exit (never signalling pid <= 1 or this process).
"""

import contextlib
import os
import re
import signal
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from . import layout, procs
from .vendors import agy, codex, holder

HOLDER_KINDS = ("agy-holder", "codex-holder")
_KIND_TO_VENDOR = {"agy-holder": "agy", "codex-holder": "codex"}
_VENDOR_TO_KIND = {"agy": "agy-holder", "codex": "codex-holder"}
_SKIP_PARENT_DIRS = frozenset({"selftest", "catalog"})
_SKIP_SESSION_DIRS = frozenset({"transcripts"})
#: Bounded tail read of `holder.log` when scanning for recent SchemaTooNew errors
HOLDER_LOG_TAIL_BYTES = 16384
_SCHEMA_TOO_NEW_RE = re.compile(r"SchemaTooNew|schema_too_new", re.IGNORECASE)


def _safe_int(val: Any) -> int | None:
    if isinstance(val, int) and not isinstance(val, bool):
        return val
    return None


def _safe_pid(pid: Any) -> bool:
    return isinstance(pid, int) and not isinstance(pid, bool) and pid > 1 and pid != os.getpid()


def _pid_alive(pid: int) -> bool:
    """True when `pid` is alive and not a zombie; honors `procs.alive` monkeypatches."""
    return procs.alive(pid)


def _safe_float(val: Any) -> float | None:
    if isinstance(val, int | float) and not isinstance(val, bool):
        return float(val)
    return None


def _scan_holder_log_schema_too_new(d: Path, *, since: float | None = None) -> str | None:
    """Return the most recent `SchemaTooNew` / `schema_too_new` line from the bounded tail of
    `d / 'holder.log'`, or None. When `since` is given and the log's mtime predates `since`,
    any line in it came from an earlier holder process and None is returned. Never raises."""
    log = d / "holder.log"
    try:
        st = log.stat()
        if since is not None and st.st_mtime < since:
            return None
        size = st.st_size
        with open(log, "rb") as fh:
            if size > HOLDER_LOG_TAIL_BYTES:
                fh.seek(size - HOLDER_LOG_TAIL_BYTES)
            raw = fh.read(HOLDER_LOG_TAIL_BYTES)
    except OSError:
        return None
    text = raw.decode("utf-8", "replace")
    for line in reversed(text.splitlines()):
        if _SCHEMA_TOO_NEW_RE.search(line):
            return line.strip()[:240]
    return None


def _iter_live_session_dirs(root: Path) -> Iterator[tuple[str, Path]]:
    """Yield `(vendor, session_dir)` for every live session directory under `root`."""
    specs: tuple[tuple[str, Callable[[Path], Path], Callable[[Path], bool]], ...] = (
        ("agy", agy.agy_root, agy.alive),
        ("codex", codex.codex_root, holder.alive),
    )
    for vendor, root_fn, alive_fn in specs:
        vroot = root_fn(root)
        try:
            parents = sorted(vroot.iterdir()) if vroot.is_dir() else []
        except OSError:
            continue
        for parent in parents:
            try:
                if (parent.is_symlink() or not parent.is_dir()
                        or parent.name in _SKIP_PARENT_DIRS):
                    continue
                children = sorted(parent.iterdir())
            except OSError:
                continue
            for d in children:
                try:
                    if (d.is_symlink() or not d.is_dir()
                            or d.name in _SKIP_SESSION_DIRS):
                        continue
                    if alive_fn(d):
                        yield vendor, d
                except OSError:
                    continue


def list_live_holders(home: Path | str | None = None) -> list[dict[str, Any]]:
    """Discover every live vendor holder for `home` by combining `procs.listed(home)` and
    live session directories under `<home>/{agy,codex}/...`, deduplicated by
    `(vendor, session_dir)` or `pid`."""
    root = layout.home_dir(Path(home) if isinstance(home, str) else home)

    # 1. Scan live session directories (catches legacy holders without proc records too)
    dir_entries: dict[tuple[str, str], dict[str, Any]] = {}
    dir_by_pid: dict[tuple[str, int], tuple[str, str]] = {}
    for vendor, d in _iter_live_session_dirs(root):
        state = holder.read_json(d / "state.json")
        raw_pid = state.get("pid") if state.get("pid") is not None else state.get("holder_pid")
        pid = _safe_int(raw_pid)
        real_dir = os.path.realpath(str(d))
        key = (vendor, real_dir)
        started_at = _safe_float(state.get("ready_at"))
        entry = {
            "kind": _VENDOR_TO_KIND[vendor],
            "vendor": vendor,
            "pid": pid,
            "version": state.get("version"),
            "commit": state.get("commit"),
            "started_at": started_at,
            "schema_version": _safe_int(state.get("schema_version")),
            "session_dir": str(d),
            "status": state.get("status"),
            "has_proc_record": False,
            "proc_path": None,
            "schema_too_new": _scan_holder_log_schema_too_new(d, since=started_at),
        }
        dir_entries[key] = entry
        if pid is not None:
            dir_by_pid[(vendor, pid)] = key

    # 2. Merge live holder records from procs.listed(root)
    consumed_dirs: set[tuple[str, str]] = set()
    seen_pids: set[tuple[str, int]] = set()
    out: list[dict[str, Any]] = []

    for p in procs.listed(root):
        kind = p.get("kind")
        if kind not in _KIND_TO_VENDOR:
            continue
        vendor = _KIND_TO_VENDOR[kind]
        pid = _safe_int(p.get("pid"))
        sdir = p.get("session_dir") if isinstance(p.get("session_dir"), str) else None
        real_sdir = os.path.realpath(sdir) if sdir else None

        matched_key: tuple[str, str] | None = None
        if real_sdir is not None and (vendor, real_sdir) in dir_entries:
            matched_key = (vendor, real_sdir)
        elif pid is not None and (vendor, pid) in dir_by_pid:
            matched_key = dir_by_pid[(vendor, pid)]

        if matched_key is not None:
            consumed_dirs.add(matched_key)
            de = dir_entries[matched_key]
            merged_started = (_safe_float(p.get("started_at"))
                              if p.get("started_at") is not None else de["started_at"])
            merged: dict[str, Any] = {
                "kind": kind,
                "vendor": vendor,
                "pid": pid if pid is not None else de["pid"],
                "version": p.get("version") if p.get("version") is not None else de["version"],
                "commit": p.get("commit") if p.get("commit") is not None else de["commit"],
                "started_at": merged_started,
                "schema_version": (_safe_int(p.get("schema_version"))
                                   if p.get("schema_version") is not None
                                   else de["schema_version"]),
                "session_dir": de["session_dir"],
                "status": de["status"],
                "has_proc_record": True,
                "proc_path": p.get("path"),
                "schema_too_new": _scan_holder_log_schema_too_new(
                    Path(de["session_dir"]), since=merged_started),
            }
        else:
            d_path = Path(sdir) if sdir else None
            state = holder.read_json(d_path / "state.json") if d_path and d_path.is_dir() else {}
            merged_started = _safe_float(p.get("started_at"))
            merged = {
                "kind": kind,
                "vendor": vendor,
                "pid": pid,
                "version": (p.get("version") if p.get("version") is not None
                            else state.get("version")),
                "commit": (p.get("commit") if p.get("commit") is not None
                           else state.get("commit")),
                "started_at": merged_started,
                "schema_version": _safe_int(p.get("schema_version")),
                "session_dir": sdir,
                "status": state.get("status"),
                "has_proc_record": True,
                "proc_path": p.get("path"),
                "schema_too_new": (
                    _scan_holder_log_schema_too_new(d_path, since=merged_started)
                    if d_path and d_path.is_dir() else None),
            }
        if merged["pid"] is not None:
            seen_pids.add((vendor, merged["pid"]))
        out.append(merged)

    # 3. Append unconsumed live session directories (legacy holders without proc records)
    for key, de in dir_entries.items():
        if key in consumed_dirs:
            continue
        pid = de["pid"]
        if pid is not None and (de["vendor"], pid) in seen_pids:
            continue
        if pid is not None:
            seen_pids.add((de["vendor"], pid))
        out.append(de)

    out.sort(key=lambda x: (str(x["kind"]), str(x.get("session_dir") or ""),
                            int(x["pid"]) if x.get("pid") is not None else 0))
    return out


def _wait_until_gone(d: Path | None, alive_fn: Callable[[Path], bool],
                     pid: int | None, timeout: float) -> bool:
    deadline = time.monotonic() + max(timeout, 0.0)
    while True:
        dir_live = d is not None and d.is_dir() and alive_fn(d)
        pid_live = _safe_pid(pid) and _pid_alive(int(pid))  # type: ignore[arg-type]
        if not dir_live and not pid_live:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


def stop_home_holders(home: Path | str | None = None, *, wait: float = 15.0) -> dict[str, Any]:
    """Gracefully stop every live holder of `home`, returning `{"stopped": ..., "remaining": ...}`.

    For session-dir holders, invokes `agy.stop_holder(d, wait)` / `holder.stop_holder(d, wait)`
    first; if the process is still alive (or has no live session dir), escalates with `SIGTERM`,
    waits briefly, then `SIGKILL` (never signalling pid <= 1 or `os.getpid()`), and reaps child
    process groups.
    """
    root = layout.home_dir(Path(home) if isinstance(home, str) else home)
    live = list_live_holders(root)
    stopped: list[dict[str, Any]] = []
    remaining: list[dict[str, Any]] = []
    sig_wait = min(max(wait * 0.25, 0.5), 3.0) if wait > 0 else 0.2

    for h in live:
        vendor = str(h["vendor"])
        pid = _safe_int(h.get("pid"))
        sdir = h.get("session_dir")
        d = Path(sdir) if isinstance(sdir, str) and sdir else None
        stop_fn = agy.stop_holder if vendor == "agy" else holder.stop_holder
        alive_fn = agy.alive if vendor == "agy" else holder.alive
        reap_fn = agy.reap_agy if vendor == "agy" else holder.reap_child

        method = "graceful"
        reaped = True

        if d is not None and d.is_dir():
            reaped = bool(stop_fn(d, wait))
            if not alive_fn(d) and _safe_pid(pid):
                # Allow interpreter exit right after lock release before escalating
                _wait_until_gone(d, alive_fn, pid, sig_wait)

        dir_live = d is not None and d.is_dir() and alive_fn(d)
        pid_live = _safe_pid(pid) and _pid_alive(int(pid))  # type: ignore[arg-type]

        if (dir_live or pid_live) and _safe_pid(pid):
            assert pid is not None
            method = "sigterm"
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGTERM)
            if not _wait_until_gone(d, alive_fn, pid, sig_wait):
                method = "sigkill"
                with contextlib.suppress(OSError):
                    os.kill(pid, signal.SIGKILL)
                _wait_until_gone(d, alive_fn, pid, min(sig_wait, 2.0))

        still_dir = d is not None and d.is_dir() and alive_fn(d)
        still_pid = _safe_pid(pid) and _pid_alive(int(pid))  # type: ignore[arg-type]
        unsafe_only = (d is None or not d.is_dir()) and pid is not None and not _safe_pid(pid)

        if d is not None and d.is_dir() and not still_dir and not reaped:
            reaped = bool(reap_fn(d))

        if not still_dir and not still_pid and not unsafe_only and h.get("proc_path"):
            procs.forget(Path(h["proc_path"]))

        detail: dict[str, Any] = {
            "kind": h["kind"],
            "vendor": vendor,
            "pid": pid,
            "session_dir": sdir,
            "version": h.get("version"),
            "commit": h.get("commit"),
            "method": method,
            "reaped": reaped,
        }
        if still_dir or still_pid or unsafe_only or not reaped:
            reasons: list[str] = []
            if unsafe_only:
                reasons.append("refused to signal unsafe pid")
            if still_pid:
                reasons.append("process still alive")
            if still_dir:
                reasons.append("session lock still held")
            if not reaped:
                reasons.append("child process group not reaped")
            detail["reason"] = "; ".join(reasons)
            remaining.append(detail)
        else:
            stopped.append(detail)

    return {"stopped": stopped, "remaining": remaining}


#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
