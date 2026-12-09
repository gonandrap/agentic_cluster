"""`cluster host run <dir> --stdin`: the session host of a CLI with no daemon of its own
(docs/vendors.md 3.2, decision D9). Internal: started by the hosted adapter (`vendors.hosted`),
never by a user.

One host per session, detached (its own session and process group, re-parented to init so it
outlives the supervisor that started it and leaves no zombie behind). Its directory,
`$CLUSTER_HOME.hosts/clusters/<cid>/<session_id>/` (outside every sandbox writable root,
D61), holds:

- `spec.json`   what the adapter composed: vendor, role, identity, cwd (no secrets); for show:
                the host never reads it
- `state.json`  pid (and its start time), `status` (`idle` | `busy` | `exited`), the vendor
                session id, name, cwd, `started_at`, the last turn's `failure`, the running
                turn's `child` (pid, start time, group); replaced atomically, written only here
- `inbox/`      one file per message, taken in name order (names starting `.` are partial);
                an entry that cannot be read as text is moved to `inbox/bad/`
- `transcript.jsonl`  the canonical transcript (`transcript.usage`, `sessions.turn_usage_limit`)
- `stream.jsonl`      the CLI's raw event stream, for debugging
- `host.log`, `turn.err`  the host's own log and the last turn's stderr
- `host.lock`   held for the host's life: a second host for the directory exits, and a host is
                live exactly while its lock is held (`running`)

The directory lies outside the Codex sandbox's writable roots (D61), but an agy session has no
sandbox (D75), so nothing in it is trusted for anything that decides security: the spec, the
CLI's own files (`config.toml`, `hooks.json`) and the vendor session id come on stdin from the
adapter (`--stdin`, the "launch"), are kept in memory, and the CLI's files are rewritten from
memory (atomically) before every turn.

The loop: take the next message (deleted as it is taken: an interrupted turn is continued by
reconcile's "You were interrupted", never replayed; an empty one is skipped); run one CLI turn
(the adapter's argv, the prompt on stdin); read its JSON event stream through the adapter
(`Hosted.parse_event`); record the vendor session id from the first event that names it;
append the user's prompt and one assistant entry per turn carrying the turn's usage to the
transcript (a turn stopped mid-way keeps what it reported); at the turn's end run the canonical
`Stop` (or `StopFailure`) store effects (`hook.stop_event`, retried with backoff while the store
is locked); go idle; wait for the inbox.

A failed turn is classified by the adapter (`Vendor.classify`). The failures in `PAUSES` (a
login, the CLI, the configuration, Codex's model catalog) pause the order through the one path
every start failure takes (`adapter.note_start_failure`); a usage limit writes the transcript
entry `sessions.turn_usage_limit` reads, which is how reconcile pauses the order (once: the host
does not pause it too) and, with the bundle's `auto_continue`, the host sends itself "continue"
once the printed reset has passed (as Claude's `autoContinueAtUsageLimit`). A turn with no
output for the idle timeout (`CLUSTER_TURN_IDLE_TIMEOUT_MIN` in the host's environment, else the
bundle's `vendors.<name>.turn_idle_timeout_min`, else 30 minutes) is killed and fails as
`turn_timeout`.

SIGTERM (or SIGINT): the turn's process is told to stop (SIGTERM; after `CHILD_GRACE_S`,
SIGKILL to it and every other process of the host's group) and the host exits with `status:
exited` and no pid. A SIGKILL leaves the turn's process running: its pid and start time are in
`state.json`, and a new host, `stop` and `remove` kill it while it is still that process.
"""

import errno
import fcntl
import hashlib
import json
import os
import re
import signal
import stat
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Iterable
from pathlib import Path
from typing import IO, Any

#: How often an idle host looks at its inbox
POLL_S = 0.2
#: How long a stopped turn's process gets between SIGTERM and SIGKILL
CHILD_GRACE_S = 5.0
#: The tail of a failed turn's stderr kept for classifying it
STDERR_TAIL = 4000
#: A usage-limit retry waits this long past the printed reset
RETRY_MARGIN_S = 60.0
CONTINUE = "The usage limit has reset; continue."
#: Failures the host pauses the order for (a usage limit: reconcile does, from the transcript)
#: The session changed the files the host wrote for its CLI outside the host directory
#: (agy's `.agents/hooks.json`): the order pauses (D76)
FILES_CHANGED = "vendor_files_changed"
PAUSES = ("auth_failed", "cli_missing", "config_invalid", "codex_catalog_missing",
          FILES_CHANGED)
LOCK = "host.lock"
#: The thread's running usage totals after its last completed turn (a CLI reporting totals per
#: thread, not per turn: `Hosted.turn_usage` takes the difference)
TOTALS = "usage-totals.json"
#: A starting host retries its lock this long (a liveness probe holds it for an instant)
LOCK_WAIT_S = 2.0
#: The turn's idle-output timeout: environment name, default
TURN_IDLE_ENV = "CLUSTER_TURN_IDLE_TIMEOUT_MIN"
TURN_IDLE_DEFAULT_MIN = 30.0
#: How often the turn's watchdog looks (idle output, a stop past its grace)
WATCH_S = 0.2
#: How often the running host snapshots its turn's process tree (in memory only, D71): the
#: CLI's descendants by parent pid, with start times, so the host can kill them even once
#: the CLI is gone and they are orphans that carry no marker
TREE_EVERY_S = 1.0
#: Snapshots of the tree are repeated until two agree, at most this many
TREE_TRIES = 5
#: Pauses between tries of the turn's end against a locked store (about a minute in all)
STOP_RETRY_S = (0.2, 0.5, 1.0, 2.0, 4.0, 8.0, 15.0, 30.0)
#: `inbox/bad/`: entries that could not be read
BAD = "bad"
#: The rule files' trusted hashes, kept across turns (D88)
RULES = "rules.json"
#: The rule files as a `vendor_files_changed` pause found them (`accept_rules`, D88)
RULES_PENDING = "rules-pending.json"


def host_dir(home: Path, cluster_id: str, session_id: str) -> Path:
    """`<cluster home>.hosts/clusters/<cid>/<session_id>` (`layout.hosts_root`)"""
    from . import layout

    return layout.hosts_cluster_dir(home, cluster_id) / session_id


def read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_json(path: Path, data: dict[str, Any]) -> None:
    """Replace `path` atomically"""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, sort_keys=True))
    os.replace(tmp, path)


def write_text(path: Path, text: str) -> None:
    """Replace `path` atomically (a link at `path` is replaced, never followed)"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.replace(tmp, path)


_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def _walk_hook(_fd: int, _comp: str) -> None:
    """Tests replace it to act between the walk's steps (a race made deterministic)"""


def open_dir(base: str, rel: str, *, create: bool) -> int:
    """A descriptor on `base`/`rel`, each step opened relative to the last without following
    a link (`O_NOFOLLOW`; `base` is the tree, which a session cannot replace); a missing step
    is made when `create`. OSError (ELOOP, ENOTDIR, ENOENT...): the way was tampered with"""
    fd = os.open(base, _DIR_FLAGS)
    try:
        for comp in rel.split("/"):
            if comp in ("", "."):
                continue
            if comp == "..":
                raise OSError(errno.EINVAL, f"not a plain path: {rel}")
            _walk_hook(fd, comp)
            try:
                nxt = os.open(comp, _DIR_FLAGS, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                os.mkdir(comp, 0o700, dir_fd=fd)
                nxt = os.open(comp, _DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = nxt
        return fd
    except BaseException:
        os.close(fd)
        raise


def write_beneath(base: str, rel: str, text: str) -> None:
    """Replace `base`/`rel` atomically, no link followed on the way or at the name (D76)"""
    folder, name = os.path.split(rel)
    fd = open_dir(base, folder, create=True)
    try:
        tmp = f".{name}.{os.getpid()}.tmp"
        try:
            os.unlink(tmp, dir_fd=fd)
        except FileNotFoundError:
            pass
        out = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600,
                      dir_fd=fd)
        with os.fdopen(out, "w") as f:
            f.write(text)
        os.replace(tmp, name, src_dir_fd=fd, dst_dir_fd=fd)
    finally:
        os.close(fd)


def read_beneath(base: str, rel: str, limit: int) -> bytes:
    """At most `limit` bytes of `base`/`rel`, no link followed on the way or at the name, and
    only from a regular file (a FIFO or a device would block the host: opened non-blocking,
    then refused); OSError otherwise"""
    folder, name = os.path.split(rel)
    fd = open_dir(base, folder, create=False)
    try:
        f = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    finally:
        os.close(fd)
    with os.fdopen(f, "rb") as fh:
        if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
            raise OSError(errno.EINVAL, f"not a regular file: {rel}")
        return fh.read(limit)


#: At most this many entries listed under one watched root (more: the listing says so)
LIST_LIMIT = 2000
#: Bytes of a rule file hashed (more: the hash covers this much plus one)
RULE_LIMIT = 4 * 1024 * 1024


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


#: A rule file's hash when it is a link or anything but a regular file
UNREADABLE = "unreadable"


def rule_dirs(base: str, cwd: str) -> list[str]:
    """The directories from `cwd` up to `base`, relative to `base` ("" is `base`)"""
    rel = os.path.relpath(os.path.realpath(cwd), base)
    dirs = [""] if rel == "." or rel.startswith("..") else [rel]
    while dirs[-1]:
        dirs.append(os.path.dirname(dirs[-1]))
    return dirs


def rule_hashes(base: str, cwd: str, names: Iterable[str]) -> dict[str, str | None]:
    """Each rule file `names` in every directory from `cwd` up to `base` (relative to `base`):
    its hash, None when absent, `UNREADABLE` for a link or anything but a regular file. Read by
    descriptors from `base` down, no link followed"""
    found: dict[str, str | None] = {}
    for d in rule_dirs(base, cwd):
        for n in names:
            p = f"{d}/{n}" if d else n
            try:
                data = read_beneath(base, p, RULE_LIMIT + 1)
            except FileNotFoundError:
                found[p] = None
                continue
            except OSError:
                found[p] = UNREADABLE
                continue
            found[p] = hashlib.sha256(data).hexdigest()
    return found


def list_beneath(base: str, rel: str, limit: int = LIST_LIMIT) -> list[str]:
    """Every entry under `base`/`rel`, as paths relative to `base` (a directory with a
    trailing `/`), walked by descriptors and never through a link: a link, or a root that is
    a link or not a directory, is listed as itself and not entered. [] when `rel` is absent"""
    try:
        fd = open_dir(base, rel, create=False)
    except FileNotFoundError:
        return []
    except OSError:
        return [rel]
    out: list[str] = []

    def walk(fd: int, prefix: str) -> None:
        with os.scandir(fd) as it:
            entries = list(it)
        for e in sorted(entries, key=lambda x: x.name):
            if len(out) >= limit:
                out.append(f"{prefix}/... (more than {limit} entries)")
                return
            path = f"{prefix}/{e.name}"
            if e.is_dir(follow_symlinks=False):
                out.append(path + "/")
                try:
                    sub = os.open(e.name, _DIR_FLAGS, dir_fd=fd)
                except OSError:
                    continue
                try:
                    walk(sub, path)
                finally:
                    os.close(sub)
            else:
                out.append(path)

    try:
        walk(fd, rel)
    finally:
        os.close(fd)
    return out


def post(directory: Path, text: str) -> Path:
    """Drop one message into a host's inbox (written aside, then renamed into place)"""
    inbox = directory / "inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    name = f"{time.time_ns():020d}-{uuid.uuid4().hex[:8]}.msg"
    tmp = inbox / f".{name}"
    tmp.write_text(text)
    os.replace(tmp, inbox / name)
    return inbox / name


def pending(directory: Path) -> list[Path]:
    try:
        return sorted(p for p in (directory / "inbox").iterdir()
                      if not p.name.startswith(".") and p.suffix == ".msg")
    except OSError:
        return []


def alive(pid: Any) -> bool:
    """The process exists, is not a zombie, and leads its own process group. For show and for
    tests: whether a directory's host is live is `running`"""
    from .roster import pid_alive

    if not pid_alive(pid):
        return False
    try:
        return os.getpgid(pid) == pid
    except OSError:
        return False


def running(directory: Path) -> bool:
    """A host holds the directory's lock (a non-blocking probe of it: obtainable means none)"""
    try:
        fd = os.open(directory / LOCK, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except OSError:
        return True
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


#: `ps` runs in the C locale: `lstart` is then English, so it parses (`lstart_epoch`) and
#: every recorded start time compares with a fresh one
PS_ENV = {**{k: v for k, v in os.environ.items() if k in ("PATH",)}, "LC_ALL": "C"}


def lstart_epoch(start: Any) -> float | None:
    """A `ps -o lstart=` time (C locale, blanks squeezed) as epoch seconds; None if not one"""
    if not isinstance(start, str):
        return None
    try:
        return time.mktime(time.strptime(start, "%a %b %d %H:%M:%S %Y"))
    except (ValueError, OverflowError):
        return None


_DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def _boot_time() -> int | None:
    """Linux: the boot time `/proc/stat` records (`btime`, fixed while the system runs)"""
    global _BTIME
    if _BTIME is None:
        try:
            for line in Path("/proc/stat").read_text().splitlines():
                if line.startswith("btime "):
                    _BTIME = int(line.split()[1])
                    break
        except (OSError, ValueError, IndexError):
            return None
    return _BTIME


_BTIME: int | None = None


def _proc_lstart(pid: int) -> str | None:
    """Linux: a process's start time from `/proc` (the boot time plus its start ticks), in
    `ps -o lstart=`'s form. Not `ps`: procps takes the boot time as the clock minus the
    uptime on each call, so its `lstart` of one process can differ by a second from one call
    to the next, and a recorded start then no longer matches a fresh one"""
    from .procs import start_ticks

    ticks, boot = start_ticks(pid), _boot_time()
    if ticks is None or boot is None:
        return None
    t = time.localtime(boot + ticks // os.sysconf("SC_CLK_TCK"))
    return (f"{_DAYS[t.tm_wday]} {_MONTHS[t.tm_mon - 1]} {t.tm_mday} "
            f"{t.tm_hour:02d}:{t.tm_min:02d}:{t.tm_sec:02d} {t.tm_year}")


def _procfs() -> bool:
    return sys.platform.startswith("linux") and Path("/proc/self/stat").exists()


def proc_start(pid: Any) -> str | None:
    """A process's start time as `ps -o lstart=` prints it (C locale, blanks squeezed); None
    when there is no such process. From `/proc` on Linux (`_proc_lstart`), else from `ps`"""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 1:
        return None
    if _procfs():
        return _proc_lstart(pid)
    try:
        p = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True,
                           text=True, timeout=10, env=PS_ENV)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return " ".join(p.stdout.split()) or None if p.returncode == 0 else None


def same_process(pid: Any, start: Any) -> bool:
    """`pid` is still the process that started at `start` (a recorded start time)"""
    return isinstance(start, str) and bool(start) and proc_start(pid) == start


def proc_line(pid: int) -> str:
    """A process's whole command line as `ps -ww -o command=` prints it ("": none)"""
    try:
        p = subprocess.run(["ps", "-ww", "-o", "command=", "-p", str(pid)], capture_output=True,
                           text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return p.stdout.strip() if p.returncode == 0 else ""


def proc_command(pid: int) -> list[str]:
    """A process's command line split on blanks"""
    return proc_line(pid).split()


def proc_parent(pid: int) -> int | None:
    """A process's parent pid (`ps -o ppid=`, portable); None when there is no such process"""
    try:
        p = subprocess.run(["ps", "-o", "ppid=", "-p", str(pid)], capture_output=True,
                           text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    out = p.stdout.strip()
    return int(out) if p.returncode == 0 and out.isdigit() else None


def proc_starts(pids: list[int]) -> dict[int, str]:
    """Start times of several processes at once (`ps -o pid=,lstart=`); the dead are absent"""
    pids = [p for p in pids if isinstance(p, int) and p > 1]
    if not pids:
        return {}
    if _procfs():
        found = {p: _proc_lstart(p) for p in pids}
        return {p: s for p, s in found.items() if s is not None}
    try:
        out = subprocess.run(["ps", "-o", "pid=,lstart=", "-p", ",".join(map(str, pids))],
                             capture_output=True, text=True, timeout=10, env=PS_ENV).stdout
    except (OSError, subprocess.TimeoutExpired):
        return {}
    found = {}
    for line in out.splitlines():
        parts = line.split(None, 1)
        if len(parts) == 2 and parts[0].isdigit():
            found[int(parts[0])] = " ".join(parts[1].split())
    return found


def descendants(pid: int) -> list[int]:
    """Every live descendant of `pid` by parent pid (`ps -A -o pid=,ppid=`, portable)"""
    try:
        out = subprocess.run(["ps", "-A", "-o", "pid=,ppid="], capture_output=True, text=True,
                             timeout=10).stdout
    except (OSError, subprocess.TimeoutExpired):
        return []
    children: dict[int, list[int]] = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            children.setdefault(int(parts[1]), []).append(int(parts[0]))
    found, todo = [], [pid]
    while todo:
        for c in children.get(todo.pop(), []):
            if c not in found and c != pid:
                found.append(c)
                todo.append(c)
    return found


def tree_snapshot(pid: int) -> dict[int, str]:
    """`pid`'s descendants with their start times, repeated until two looks agree (a process
    forking meanwhile is caught by the next look)"""
    last: dict[int, str] | None = None
    for _ in range(TREE_TRIES):
        now = proc_starts(descendants(pid))
        if now == last:
            break
        last = now
    return last or {}


def protected() -> set[int]:
    """Processes a recorded tree never names for a kill: this process, its group, and its
    ancestors (the supervisor or the caller that runs it)"""
    found = {os.getpid(), os.getpgrp()}
    pid: int | None = os.getpid()
    for _ in range(64):
        pid = proc_parent(pid) if pid is not None else None
        if pid is None or pid <= 1 or pid in found:
            break
        found.add(pid)
    return found


def kill_tree(tree: dict[int, str], *, cli_pid: int | None, cli_alive: bool,
              turn_start: Any, spared: tuple[int, ...] = ()) -> list[int]:
    """SIGKILL, pid by pid (never a group), each process of a recorded snapshot that passes
    every check (F30): it is still the same process (pid and start time); it started no
    earlier than the turn (`turn_start`, the CLI's recorded start); it is not this process,
    its group, an ancestor, or one in `spared`; and either it is a live descendant of the
    verified, live CLI (`cli_alive`), or the CLI is dead and it is a true orphan (its parent
    is init, or a recorded process that is one). The pids killed"""
    floor = lstart_epoch(turn_start)
    if floor is None:
        return []
    me = protected() | set(spared)
    live = proc_starts([p for p in tree if p not in me])
    cands: set[int] = set()
    for pid, start in tree.items():
        began = lstart_epoch(start)
        if pid not in me and live.get(pid) == start and began is not None and began >= floor:
            cands.add(pid)
    if cli_alive:
        allowed = cands & set(descendants(cli_pid)) if cli_pid is not None else set()
    else:
        parents = {p: proc_parent(p) for p in cands}

        def orphan(p: int, seen: frozenset[int] = frozenset()) -> bool:
            up = parents.get(p)
            return up == 1 or (up in cands and up not in seen
                               and orphan(up, seen | {p}))  # type: ignore[arg-type]

        allowed = {p for p in cands if orphan(p)}
    killed = []
    for pid in sorted(allowed):
        try:
            os.kill(pid, signal.SIGKILL)
            killed.append(pid)
        except OSError:
            pass
    return killed


def group_leaders(tree: dict[int, str]) -> dict[int, str]:
    """The processes of a snapshot that lead their own process group (a tool command the CLI
    ran in its own session), with their start: `kill_groups` takes the whole group, members a
    snapshot never saw included (one orphaned at once, `(sleep N &)`)"""
    out = {}
    for pid, start in tree.items():
        try:
            if os.getpgid(pid) == pid:
                out[pid] = start
        except OSError:
            continue
    return out


def kill_groups(groups: dict[int, str], *, turn_start: Any,
                spared: tuple[int, ...] = ()) -> list[int]:
    """SIGKILL each recorded group a turn's process led (B5): never this process's group, an
    ancestor's, or one in `spared`; only one whose leader started no earlier than the turn, and
    whose leader is still that process or gone (a pid is not reused while its group has
    members, so a gone leader's live group is still the same group; a pid reused since is a
    live process of another start, and is skipped). A member that left the group (`setsid`)
    is not reached (docs/vendors.md section 4). The groups signalled"""
    floor = lstart_epoch(turn_start)
    if floor is None:
        return []
    me = protected() | set(spared)
    out = []
    for g, start in sorted(groups.items()):
        began = lstart_epoch(start)
        if g <= 1 or g in me or began is None or began < floor:
            continue
        now = proc_start(g)
        if now is not None and now != start:
            continue
        try:
            os.killpg(g, signal.SIGKILL)
            out.append(g)
        except OSError:
            pass
    return out


def found_changes(cluster: list[str], unexpected: list[str], rules: list[str]) -> str:
    """What a `vendor_files_changed` pause found, each path said for what it is (N3): "changed
    cluster file <path>" (one the host composed), "unexpected file <path>" (in a root the CLI
    loads from), "changed rule file <path>" (GEMINI.md / AGENTS.md); "" when nothing"""
    parts = ([f"changed cluster file {p}" for p in cluster]
             + [f"unexpected file {p}" for p in unexpected]
             + [f"changed rule file {p}" for p in rules])
    return "; ".join(parts)


def remove_composed(directory: Path) -> list[str]:
    """A hosted session removed (its host stopped or dead): the files its host composed in the
    tree (`spec.json` `file_hashes`) are deleted, by descriptors from the tree down (no link
    followed), BEFORE its spec goes, so no other host of the tree ever sees one of them with no
    spec accounting for it (D91). Kept: a file another live host of the tree also composed
    (the shared `hooks.json`), and one whose content is no longer what this host composed
    (tampering: the tree's other hosts report it). The paths deleted"""
    spec = read_json(directory / "spec.json")
    hashes, tree_files = spec.get("file_hashes"), spec.get("tree_files")
    if not isinstance(hashes, dict) or not isinstance(tree_files, str):
        return []
    base = os.path.dirname(os.path.normpath(tree_files))
    shared: set[str] = set()
    try:
        siblings = sorted(directory.parent.iterdir())
    except OSError:
        siblings = []
    for d in siblings:
        if d == directory or d.is_symlink() or not d.is_dir() or (d / "removed").exists():
            continue
        theirs = read_json(d / "spec.json").get("file_hashes")
        if isinstance(theirs, dict):
            shared.update(os.path.normpath(p) for p in theirs if isinstance(p, str))
    out = []
    for name, digest in sorted(hashes.items()):
        if not isinstance(name, str) or not isinstance(digest, str):
            continue
        path = os.path.normpath(name)
        if path in shared or not path.startswith(base + "/"):
            continue
        rel = os.path.relpath(path, base)
        try:
            if hashlib.sha256(read_beneath(base, rel, RULE_LIMIT + 1)).hexdigest() != digest:
                continue
            folder, leaf = os.path.split(rel)
            fd = open_dir(base, folder, create=False)
            try:
                os.unlink(leaf, dir_fd=fd)
            finally:
                os.close(fd)
        except OSError:
            continue
        out.append(path)
    return out


def accept_rules(home: Path | str, cluster_id: str, session_ids: Iterable[str]
                 ) -> dict[str, list[str]]:
    """The client's resume of an order paused for `vendor_files_changed` (D88): each named
    session whose host recorded a pause on its rule files (`rules-pending.json`: the hashes it
    found, the paths it named) takes those hashes as its baseline, only when the files still
    hash the same now. A session that recorded nothing is left alone. Returns, per session
    whose files changed since the pause, the paths that differ now (its record then names the
    new state, for the next resume); {} when everything was accepted"""
    from . import layout

    root = layout.hosts_cluster_dir(home, cluster_id)
    moved: dict[str, list[str]] = {}
    for sid in session_ids:
        d = root / sid
        if d.is_symlink() or not d.is_dir() or not (d / RULES_PENDING).is_file():
            continue
        spec, pending = read_json(d / "spec.json"), read_json(d / RULES_PENDING)
        names, tree_files = spec.get("rule_files"), spec.get("tree_files")
        seen = pending.get("rules")
        if not names or not isinstance(tree_files, str) or not isinstance(seen, dict):
            continue
        base = os.path.dirname(os.path.normpath(tree_files))
        now = rule_hashes(base, str(spec.get("cwd") or base),
                          [n for n in names if isinstance(n, str)])
        differ = sorted(p for p in set(seen) | set(now) if seen.get(p) != now.get(p))
        if differ:
            write_json(d / RULES_PENDING, {"rules": now, "changed": differ})
            moved[sid] = differ
            continue
        write_json(d / RULES, seen)
        (d / RULES_PENDING).unlink(missing_ok=True)
    return moved


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 1 \
        else None


def live_pid(directory: Path) -> int | None:
    """The live host's pid, one that may be signalled: its lock is held, and the pid
    `state.json` names (which a session could write) is a group leader that started when
    recorded and runs `host run <this directory>`"""
    if not running(directory):
        return None
    state = read_json(directory / "state.json")
    pid = _int(state.get("pid"))
    if pid is None or pid == os.getpid() or pid == os.getpgrp():
        return None
    if not alive(pid) or not same_process(pid, state.get("pid_start")):
        return None
    words = proc_command(pid)
    if "host" not in words or "run" not in words or str(directory) not in words:
        return None
    return pid


def group_members(pgid: int) -> list[int]:
    """Every process of the group (`ps -A -o pid=,pgid=`, portable)"""
    try:
        out = subprocess.run(["ps", "-A", "-o", "pid=,pgid="], capture_output=True, text=True,
                             timeout=10).stdout
    except (OSError, subprocess.TimeoutExpired):
        return []
    found = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit() \
                and int(parts[1]) == pgid:
            found.append(int(parts[0]))
    return found


def kill_child(directory: Path, cli: str, markers: tuple[str, ...],
               spared: tuple[int, ...] = (), note: Any = None, wait: float = 5.0,
               holding_lock: bool = False) -> bool:
    """Kill the turn a dead host left running, as recorded in `state.json` (in the hosts
    tree, outside the session's sandbox; still nothing in it is taken on trust).

    Only a recorded CLI that passes every check is signalled, else nothing at all (logged):
    a pid > 1 that started when recorded; runs the vendor's `cli` (first two words); its
    whole command line carries every one of `markers`, the caller's own knowledge of this
    session (`Hosted.child_markers`: its host directory, its tree), so another session's
    CLI or the user's own is never named; its parent is init (an orphan) or this
    directory's verified live host. Then the processes that are its descendants now, by
    parent pid (a snapshot taken here, never a record: D71), under `kill_tree`'s checks;
    then its whole live group when it leads it and that group is neither ours nor one in
    `spared` (the supervisor's), else the pid alone; a recorded group id is never signalled.
    A CLI that is gone leaves its tool commands running: they are orphans no record may
    name (D71), and are logged. True when anything was killed.
    Only called with no host running for the directory"""
    say = note or (lambda _text: None)
    if not holding_lock and running(directory):
        return False
    child = read_json(directory / "state.json").get("child")
    if not isinstance(child, dict):
        return False
    pid, start = _int(child.get("pid")), child.get("start")
    if not _cli_verified(directory, cli, markers, pid, start, say):
        if pid is not None and not same_process(pid, start):
            say(f"the recorded turn {pid} is gone: what it left running, if anything, is "
                "left running (no record names a process to kill)")
        return False
    assert pid is not None
    killed = kill_tree(tree_snapshot(pid), cli_pid=pid, cli_alive=True, turn_start=start,
                       spared=spared)
    if killed:
        say(f"killed what the recorded turn left running: {killed}")
    try:
        group = os.getpgid(pid)
    except OSError:
        return bool(killed)
    # the verified CLI leads its own session: its live group, never a recorded one
    whole = group == pid and group not in (os.getpgrp(), *spared)
    if not whole:
        say(f"recorded turn {pid} does not lead its own group: the pid alone")
    try:
        if whole:
            os.killpg(pid, signal.SIGKILL)
        else:
            os.kill(pid, signal.SIGKILL)
    except OSError:
        pass
    deadline = time.monotonic() + wait
    while proc_start(pid) is not None and time.monotonic() < deadline:
        time.sleep(0.05)
    return True


def _cli_verified(directory: Path, cli: str, markers: tuple[str, ...], pid: int | None,
                  start: Any, say: Any) -> bool:
    """The recorded CLI pid may be signalled (`kill_child`'s checks)"""
    if pid is None or pid == os.getpid() or not same_process(pid, start):
        return False
    line = proc_line(pid)
    if not any(os.path.basename(w) == cli for w in line.split()[:2]):
        say(f"recorded turn {pid} does not run {cli}: not signalled")
        return False
    if not markers or not all(m in line for m in markers):
        say(f"recorded turn {pid} is not this session's {cli}: not signalled")
        return False
    parent = proc_parent(pid)
    if parent != 1 and (parent is None or parent != live_pid(directory)):
        say(f"recorded turn {pid} is the child of {parent}, not of init or this host: "
            "not signalled")
        return False
    return True


def _now_iso() -> str:
    t = time.time()
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t)) + f".{int(t % 1 * 1000):03d}Z"


def idle_timeout_s(spec: dict[str, Any], env: dict[str, str] | os._Environ[str]) -> float:
    """The turn's idle-output timeout: the environment's, else the bundle's, else the default"""
    for value in (env.get(TURN_IDLE_ENV), spec.get("turn_idle_timeout_min")):
        try:
            minutes = float(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
        if minutes > 0:
            return minutes * 60.0
    return TURN_IDLE_DEFAULT_MIN * 60.0


class Host:
    """One session's loop (see the module docstring). `launch`: what the adapter sent on
    stdin, `{"spec", "files", "vendor_session_id"}`"""

    def __init__(self, directory: Path, launch: dict[str, Any] | None = None) -> None:
        self.dir = directory
        launch = launch or {}
        spec, files = launch.get("spec"), launch.get("files")
        self._spec: dict[str, Any] = dict(spec) if isinstance(spec, dict) else {}
        self.files: dict[str, str] = {str(k): v for k, v in (files or {}).items()
                                      if isinstance(v, str)} if isinstance(files, dict) else {}
        vsid = launch.get("vendor_session_id")
        self.vsid: str | None = vsid if isinstance(vsid, str) and vsid else None
        self.caller_pgid = launch.get("caller_pgid")  # never signalled: the supervisor's
        self.stopping = False
        self.stop_at: float | None = None
        self.child: subprocess.Popen[bytes] | None = None
        self.last_output = time.monotonic()
        self.timed_out = False
        self.idle_s = idle_timeout_s(self._spec, os.environ)
        self.st: dict[str, Any] = {}
        self.st_lock = threading.Lock()
        self.tree: dict[int, str] = {}  # the running turn's descendants (`tree_snapshot`)
        #: the process groups its descendants lead, with the leader's start (`kill_groups`)
        self.groups: dict[int, str] = {}
        self.child_start: str | None = None  # the running turn's CLI start (`proc_start`)
        self.interrupted = False
        self.lock_ino: int | None = None
        self.unreadable: set[str] = set()
        self.log: IO[str] = open(directory / "host.log", "a", buffering=1)  # noqa: SIM115

    # -- state: kept here, written out; never read back

    def spec(self) -> dict[str, Any]:
        return self._spec

    def state(self) -> dict[str, Any]:
        return dict(self.st)

    def update(self, **fields: Any) -> dict[str, Any]:
        with self.st_lock:  # the watchdog thread records the turn's tree
            self.st.update(fields)
            write_json(self.dir / "state.json", self.st)
            return dict(self.st)

    def note(self, text: str) -> None:
        self.log.write(f"{_now_iso()} {text}\n")

    def adapter(self, spec: dict[str, Any]) -> Any:
        from . import vendors

        found = vendors.registered(str(spec.get("vendor") or ""))
        if found is None or not hasattr(found, "parse_event"):
            raise RuntimeError(f"no hosted adapter for vendor {spec.get('vendor')!r}")
        return found

    def _adapter_roots(self) -> list[str]:
        """The adapter's `file_roots` as composed (real paths taken when the session was
        composed, never resolved again: D76)"""
        extra = self.adapter(self._spec).file_roots(self._spec) if self._spec else ()
        return [os.path.normpath(str(r)) for r in extra]

    def _beneath(self, name: str) -> tuple[str, str] | None:
        """(base, relative path) of a composed file declared under an adapter root, by its
        composed path: the base is the root's parent (the tree), the path starts at the root"""
        path = os.path.normpath(name)
        for root in self._adapter_roots():
            if path.startswith(root + "/"):
                base = os.path.dirname(root)
                return base, os.path.relpath(path, base)
        return None

    def write_files(self) -> None:
        """The CLI's own files, from memory. One declared under an adapter root is written by
        descriptors from the tree down, never following a link (`write_beneath`); any other
        only inside this directory. OSError: a link or a non-directory on the way"""
        own = os.path.realpath(self.dir)
        for name, text in self.files.items():
            target = Path(os.path.normpath(name))
            if not target.is_absolute():
                raise RuntimeError(f"a composed file that is not absolute: {name}")
            where = self._beneath(name)
            if where is not None:
                write_beneath(*where, text)
                continue
            if not (os.path.realpath(target.parent) + "/").startswith(own + "/"):
                raise RuntimeError(f"a composed file outside the host directory: {name}")
            write_text(target, text)

    def files_changed(self) -> list[str]:
        """The composed files under the adapter's roots that are no longer what the host
        wrote: changed, removed, replaced by a link, or reached through one"""
        changed = []
        for name, text in self.files.items():
            where = self._beneath(name)
            if where is None:
                continue
            want = text.encode()
            try:
                same = read_beneath(*where, len(want) + 1) == want
            except OSError:
                same = False
            if not same:
                changed.append(name)
        return changed

    def _watched(self) -> tuple[Any, str, tuple[str, ...]] | None:
        if not self._spec:
            return None
        adapter = self.adapter(self._spec)
        watched = adapter.watched_roots(self._spec)
        return (adapter, os.path.normpath(watched[0]), watched[1]) if watched else None

    def _expected(self, base: str) -> tuple[set[str], dict[str, str]]:
        """(directories, {file: hash}) that may be under the watched roots: this host's
        composed files (and the directories leading to them), then the files a sibling host of
        the same tree composed, by the hash its spec records (`file_hashes`, written by the
        supervisor); a sibling's file of the same path as one of ours is ours"""
        dirs: set[str] = set()
        files: dict[str, str] = {}
        own: set[str] = set()

        def add(rel: str, digest: str | None) -> None:
            parts = rel.split("/")
            dirs.update("/".join(parts[:i]) + "/" for i in range(1, len(parts)))
            if digest is not None and rel not in own:
                files.setdefault(rel, digest)

        for name in self.files:
            where = self._beneath(name)
            if where is not None and os.path.normpath(where[0]) == base:
                own.add(where[1])
                add(where[1], None)
        try:
            siblings = sorted(self.dir.parent.iterdir())
        except OSError:
            siblings = []
        for d in siblings:
            if d == self.dir or d.is_symlink() or not d.is_dir():
                continue
            hashes = read_json(d / "spec.json").get("file_hashes")
            if not isinstance(hashes, dict):
                continue
            for name, digest in hashes.items():
                if not isinstance(name, str) or not isinstance(digest, str):
                    continue
                path = os.path.normpath(name)
                if path.startswith(base + "/"):
                    add(os.path.relpath(path, base), digest)
        return dirs, files

    def unexpected_entries(self) -> list[str]:
        """Entries under the adapter's watched roots (agy: the four roots it loads
        customization from) other than this host's composed files and the directories leading
        to them, and a sibling host's file with the content its spec records: each is
        tampering (D81). Walked by descriptors, no link followed; a link or a non-directory
        root is itself listed"""
        watched = self._watched()
        if watched is None:
            return []
        _adapter, base, roots = watched
        dirs, theirs = self._expected(base)
        ours = {w[1] for w in map(self._beneath, self.files) if w is not None}
        out = []
        for root in roots:
            for p in list_beneath(base, root):
                if p.endswith("/"):
                    if p in dirs:
                        continue
                elif p in ours:
                    continue  # its content: `files_changed`
                elif p in theirs:
                    try:
                        if hashlib.sha256(read_beneath(base, p, RULE_LIMIT + 1)
                                          ).hexdigest() == theirs[p]:
                            continue
                    except OSError:
                        pass
                else:
                    parent, _, name = p.rpartition("/")
                    inflight = re.fullmatch(r"\.(.+)\.[0-9]+\.tmp", name)
                    if inflight and f"{parent}/{inflight[1]}" in ours | set(theirs):
                        continue  # a host of the tree writing its file (`write_beneath`)
                out.append(p)
        return out

    # -- the rule files: a baseline kept in this directory across turns (D88)

    def _rule_now(self) -> dict[str, str | None]:
        watched = self._watched()
        if watched is None:
            return {}
        adapter, base, _roots = watched
        return rule_hashes(base, str(self._spec.get("cwd") or base),
                           adapter.rule_files(self._spec))

    def _rule_base(self) -> dict[str, str | None]:
        """The trusted baseline: `rules.json` here, else the one the supervisor took when it
        composed the session (`rule_baseline`), else what is there now (kept from then on)"""
        path = self.dir / RULES
        if path.exists():
            data = read_json(path)
        else:
            data = self._spec.get("rule_baseline")
            if not isinstance(data, dict):
                data = self._rule_now()
            write_json(path, data)
        return {k: v for k, v in data.items() if isinstance(k, str)}

    def rules_changed(self) -> list[str]:
        """Before and after a turn: the rule files that differ from the baseline (changed by
        the turn, between turns by a process a turn left, or by another session of the tree):
        each is tampering, whoever made it (the supervisor's own update of the tree too). The
        baseline moves only by `accept_rules`, at the client's resume of the paused order;
        none for a session whose adapter names no rule files (a worker in its own task
        worktree: D88)"""
        if self._watched() is None:
            return []
        base, now = self._rule_base(), self._rule_now()
        changed = sorted(p for p in set(base) | set(now) if base.get(p) != now.get(p))
        if changed:  # what the pause names, as it was then: the resume accepts only that
            write_json(self.dir / RULES_PENDING, {"rules": now, "changed": changed})
        return changed

    # -- the loop

    def _lock(self) -> IO[str] | None:
        lock = open(self.dir / LOCK, "a")  # noqa: SIM115 - held for the host's life
        deadline = time.monotonic() + LOCK_WAIT_S
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return lock
            except OSError:
                if time.monotonic() >= deadline:
                    lock.close()
                    return None
                time.sleep(0.05)

    def _last_total(self, vsid: str | None) -> dict[str, int] | None:
        """The running totals the thread's previous turn reported (`TOTALS`), if they are this
        thread's"""
        saved = read_json(self.dir / TOTALS)
        totals = saved.get("totals")
        if not vsid or saved.get("thread") != vsid or not isinstance(totals, dict):
            return None
        return {str(k): v for k, v in totals.items()
                if isinstance(v, int) and not isinstance(v, bool) and v >= 0}

    def _lock_lost(self) -> bool:
        """The lock file was replaced: another host could take the new one, so this one goes"""
        try:
            return os.stat(self.dir / LOCK, follow_symlinks=False).st_ino != self.lock_ino
        except OSError:
            return True

    def run(self) -> int:
        lock = self._lock()
        if lock is None:
            self.note("another host holds this directory: exiting")
            return 0
        if not self._spec or not self.files:
            self.note("no launch on stdin (spec and files): exiting")
            return 2
        self.lock_ino = os.fstat(lock.fileno()).st_ino
        signal.signal(signal.SIGTERM, self._on_signal)
        signal.signal(signal.SIGINT, self._on_signal)
        spec = self._spec
        spared = tuple(p for p in (_int(self.caller_pgid),) if p is not None)
        adapter = self.adapter(spec)
        markers = adapter.child_markers(self.dir, spec.get("cwd"))
        if kill_child(self.dir, adapter.cli, markers, spared, self.note, holding_lock=True):
            self.note("killed the turn a previous host left running")
        prior = read_json(self.dir / "state.json").get("turns")
        turns = prior if isinstance(prior, int) and not isinstance(prior, bool) else 0
        self.update(pid=os.getpid(), pid_start=proc_start(os.getpid()), status="idle",
                    name=spec.get("name"), cwd=spec.get("cwd"), started_at=time.time(),
                    vendor=spec.get("vendor"), vendor_session_id=self.vsid, turns=turns,
                    failure=None, child=None)
        self.note(f"host {os.getpid()} up")
        try:
            while not self.stopping:
                if self._lock_lost():
                    self.note("the lock file was replaced: exiting")
                    break
                text = self._next()
                if text is None:
                    self._maybe_continue()
                    time.sleep(POLL_S)
                    continue
                self.turn(text)
        except Exception as e:  # noqa: BLE001 - logged; the state below says the host is gone
            self.note(f"host failed: {type(e).__name__}: {e}")
            raise
        finally:
            self._stop_child()
            self.update(pid=None, pid_start=None, status="exited", exited_at=time.time())
            self.note("host exited")
        return 0

    def _next(self) -> str | None:
        """The next readable, non-empty message; an entry that cannot be read as text goes to
        `inbox/bad/` (or is skipped while it cannot be moved)"""
        for path in pending(self.dir):
            if path.name in self.unreadable:
                continue
            try:
                if path.is_symlink() or not path.is_file():
                    raise OSError("not a regular file")
                text = path.read_bytes().decode("utf-8")
            except (OSError, UnicodeDecodeError) as e:
                self._quarantine(path, f"{type(e).__name__}: {e}")
                continue
            path.unlink(missing_ok=True)
            if not text.strip():
                self.note(f"empty message {path.name} skipped")
                continue
            return text
        return None

    def _quarantine(self, path: Path, why: str) -> None:
        bad = self.dir / "inbox" / BAD
        try:
            bad.mkdir(exist_ok=True)
            os.replace(path, bad / path.name)
            self.note(f"unreadable message {path.name} moved to inbox/{BAD}: {why[:200]}")
        except OSError as e:
            self.unreadable.add(path.name)
            self.note(f"unreadable message {path.name} skipped ({why[:200]}); not moved: {e}")

    def _on_signal(self, signum: int, _frame: Any) -> None:
        """A stop: the watchdog interrupts the turn (`_interrupt`) and kills it past the
        grace; nothing slow runs in the handler"""
        self.stopping = True
        if self.stop_at is None:
            self.stop_at = time.monotonic()

    def _record_tree(self, child: subprocess.Popen[bytes]) -> None:
        """Snapshot the turn's descendants, in memory only: a record on disk could be forged,
        and only this host, from its own memory, kills by a snapshot (D71)"""
        found = tree_snapshot(child.pid)
        # a process seen before stays while it is that process, a descendant now or not: a
        # look while the CLI exits finds no children (reparented), and must not erase them
        older = [p for p in self.tree if p not in found]
        now = proc_starts(older)
        live = {p: t for p, t in self.tree.items() if p in older and now.get(p) == t}
        self.tree = {**live, **found}
        self.groups.update(group_leaders(found))

    def _interrupt(self, child: subprocess.Popen[bytes]) -> None:
        """Snapshot the tree, then the adapter's stop signal to the CLI (Codex: SIGINT, so it
        kills its tool command itself and records the turn)"""
        self._record_tree(child)
        self.interrupted = True
        self.note(f"stopping the turn: {len(self.tree)} process(es) of its tree seen")
        try:
            child.send_signal(self.adapter(self._spec).stop_signal)
        except OSError:
            pass

    def _kill_turn(self) -> None:
        """SIGKILL every process of the turn's tree that `kill_tree` allows (this host's
        in-memory snapshot and one taken now, never the copy on disk), the CLI's own group,
        then the CLI"""
        child = self.child
        alive = child is not None and child.poll() is None
        if alive:
            assert child is not None
            found = tree_snapshot(child.pid)
            self.tree = {**self.tree, **found}
            self.groups.update(group_leaders(found))
        killed = kill_tree(self.tree, cli_pid=child.pid if child else None, cli_alive=alive,
                           turn_start=self.child_start)
        groups = kill_groups(self.groups, turn_start=self.child_start)
        if groups:
            self.note(f"killed the turn's process groups {groups}")
        if killed:
            self.note(f"killed the turn's processes {killed}")
        elif self.tree and not groups:  # the group kill took them (N7)
            self.note(f"nothing of the turn's tree killed (cli alive: {alive}, started "
                      f"{self.child_start!r}): {sorted(self.tree.items())[:20]}")
        if child is not None:
            try:
                os.killpg(child.pid, signal.SIGKILL)  # the CLI leads its own group
            except OSError:
                pass
            try:
                child.kill()
            except OSError:
                pass

    def _watch(self, child: subprocess.Popen[bytes], done: threading.Event) -> None:
        """While the turn runs: a stop past its grace, or no output for the idle timeout,
        kills it"""
        snapped = 0.0
        while not done.wait(WATCH_S):
            if child.poll() is not None:
                return
            now = time.monotonic()
            if self.stop_at is not None and not self.interrupted:
                self._interrupt(child)
            if self.stop_at is not None and now - self.stop_at >= CHILD_GRACE_S:
                self.note("the turn outlived its stop signal: killed")
                self._kill_turn()
                return
            if now - snapped >= TREE_EVERY_S:
                snapped = now
                self._record_tree(child)
            if now - self.last_output >= self.idle_s:
                self.timed_out = True
                self.note(f"no output for {self.idle_s:.0f} s: the turn is killed")
                self._kill_turn()
                return

    def _stop_child(self) -> None:
        child = self.child
        if child is None:
            return
        if child.poll() is None:
            if not self.interrupted:
                self._interrupt(child)
            try:
                child.wait(CHILD_GRACE_S)
            except subprocess.TimeoutExpired:
                pass
        self._kill_turn()  # what the CLI left behind, the CLI if it outlived the grace
        try:
            child.wait(CHILD_GRACE_S)
        except subprocess.TimeoutExpired:
            pass

    def _maybe_continue(self) -> None:
        """A usage-limit turn with `auto_continue`: once its reset has passed, continue"""
        failure = self.st.get("failure") or {}
        retry_at = failure.get("retry_at")
        if isinstance(retry_at, int | float) and time.time() >= retry_at:
            self.update(failure={**failure, "retry_at": None})
            post(self.dir, CONTINUE)

    # -- one turn

    def turn(self, text: str) -> None:
        spec = self._spec
        adapter = self.adapter(spec)
        try:
            self.files = adapter.turn_files(spec, self.files)
        except (OSError, ValueError) as e:
            self.note(f"the CLI's files were not refreshed: {e}")
        # before the turn nothing is removed silently: an unexpected file where the CLI
        # loads its customization pauses the order, named (D81)
        found = found_changes([], self.unexpected_entries(), self.rules_changed())
        if found:
            self.update(status="busy", failure=None, turn_started_at=time.time())
            self._failed(spec, self.st.get("vendor_session_id"), FILES_CHANGED,
                         f"before the turn: {found}", None)
            return
        try:
            self.write_files()  # whatever the session did to them since the last turn
        except (OSError, RuntimeError) as e:
            if not adapter.file_roots(spec):
                raise
            self.update(status="busy", failure=None, turn_started_at=time.time())
            self._failed(spec, self.st.get("vendor_session_id"), FILES_CHANGED,
                         f"the session's {adapter.name} files could not be written: {e}", None)
            return
        state = self.update(status="busy", failure=None, turn_started_at=time.time(),
                            turns=int(self.st.get("turns") or 0) + 1)
        vsid = state.get("vendor_session_id")
        transcript = self.dir / "transcript.jsonl"
        self._append(transcript, {"type": "user", "timestamp": _now_iso(),
                                  "message": {"role": "user", "content": text}})
        env = adapter.turn_env(spec, os.environ)
        usage: dict[str, int] | None = None
        total: dict[str, int] | None = None
        steps: dict[str, int] = {}  # the turn's model steps' usage, as far as it got (N4)
        said, failure, ended = "", "", False
        rc: int | None = None
        self.timed_out = False
        try:
            argv = adapter.turn_argv(spec, vsid)
            stdin = adapter.stdin_text(text)
        except ValueError as e:
            argv, stdin, failure, rc = [adapter.cli], "", f"no turn: {e}", None
        self.note(f"turn {state['turns']}: {argv[:3]} resume={bool(vsid)}")
        with open(self.dir / "turn.err", "wb") as err, \
                open(self.dir / "stream.jsonl", "ab") as stream:
            try:
                if failure:
                    raise RuntimeError(failure)
                # its own group: a stop of the host's group never reaches the CLI directly
                # (a SIGTERM would orphan its tool command); the host interrupts it
                self.child = subprocess.Popen(argv, cwd=spec.get("cwd") or None, env=env,
                                              stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                              stderr=err, start_new_session=True)
                self.tree, self.groups, self.interrupted = {}, {}, False
            except OSError as e:
                failure, rc = f"{argv[0]}: {e.strerror or e}", 127
            except RuntimeError:
                pass
            else:
                child = self.child
                self.child_start = proc_start(child.pid)
                self.update(child={"pid": child.pid, "start": self.child_start,
                                   "pgid": os.getpgid(child.pid)})
                self.last_output = time.monotonic()
                done = threading.Event()
                watch = threading.Thread(target=self._watch, args=(child, done), daemon=True)
                watch.start()
                self._feed(child, stdin)
                assert child.stdout is not None
                for line in child.stdout:
                    self.last_output = time.monotonic()
                    stream.write(line)
                    stream.flush()
                    for ev in self._parse(adapter, line):
                        kind, value = ev.kind, ev.value
                        if kind == "session" and value and not vsid:
                            vsid = value
                            self.update(vendor_session_id=vsid)
                        elif kind == "usage" and isinstance(value, dict):
                            usage = value
                        elif kind == "usage_total" and isinstance(value, dict):
                            total = value
                        elif kind == "usage_step" and isinstance(value, dict):
                            for k, n in value.items():
                                steps[k] = steps.get(k, 0) + n
                        elif kind == "text" and isinstance(value, str):
                            said = value
                        elif kind == "end":
                            ended = True
                        elif kind == "failure" and isinstance(value, str):
                            failure = value
                rc = child.wait()
                done.set()
                watch.join(1.0)
                if self.interrupted or adapter.file_roots(spec):
                    # what the CLI left running: a stopped agy orphans its tool command (its own
                    # session), and anything left behind could change the session's files
                    # between turns (D76); `kill_tree`'s checks
                    self._kill_turn()
        self.child = None
        self.update(child=None)
        if total is None and usage is None and vsid:
            # stopped (or crashed) before the CLI said the turn's total: what it had counted so
            # far, so a hold's stop mid-turn does not lose the turn's calls (N4, D93)
            last = self._last_total(vsid)
            partial = ({k: (last or {}).get(k, 0) + n for k, n in steps.items()} if steps
                       else adapter.stopped_total(spec, vsid))
            if partial is not None and (last is None or any(
                    partial.get(k, 0) > last.get(k, 0) for k in partial)):
                total = partial
        if total is not None:
            usage = adapter.turn_usage(total, self._last_total(vsid))
            write_json(self.dir / TOTALS, {"thread": vsid, "totals": total})
        if usage is not None:  # what the turn reported, even when it was stopped mid-way
            self._append(transcript, {"type": "assistant", "timestamp": _now_iso(),
                                      "message": {"id": f"turn_{uuid.uuid4().hex}",
                                                  "role": "assistant",
                                                  "model": spec.get("model") or adapter.name,
                                                  "content": [{"type": "text", "text": said}],
                                                  "usage": usage}})
        found = found_changes(self.files_changed(), self.unexpected_entries(),
                              self.rules_changed())
        if found:  # whatever else the turn did: what loads into the CLI changed
            self.note(f"{FILES_CHANGED}: {found}")
            self._failed(spec, vsid, FILES_CHANGED, f"after the turn: {found}", rc)
            return
        if self.stopping:
            self.note("stopped mid-turn")
            return
        if ended and not failure and rc == 0 and not self.timed_out:
            self._stop_hook("Stop", spec, vsid)
            self.update(status="idle", turn_ended_at=time.time())
            return
        tail = (self.dir / "turn.err").read_bytes()[-STDERR_TAIL:].decode("utf-8", "replace")
        if self.timed_out:
            code, detail = "turn_timeout", f"no output for {self.idle_s:.0f} s: killed"
        else:
            detail = (failure or tail.strip() or f"{adapter.cli} exited {rc}").strip()
            error = adapter.classify(detail, rc)
            code = getattr(error, "code", "start_failed")
            detail = str(getattr(error, "detail", detail))
        record: dict[str, Any] = {"code": code, "detail": detail[:500], "rc": rc,
                                  "at": time.time()}
        if code == "usage_limit":
            resets = adapter.reset_at(record["detail"], time.time())
            record["resets_at"] = resets
            if resets is not None and spec.get("auto_continue"):
                record["retry_at"] = resets + RETRY_MARGIN_S
            self._append(transcript, self._limit_entry(record["detail"], resets))
        self.note(f"turn failed: {code}: {record['detail'][:200]}")
        self._stop_hook("StopFailure", spec, vsid)
        if code in PAUSES:
            self._pause_order(spec, code, record["detail"])
        self.update(status="idle", failure=record, turn_ended_at=time.time())

    def _failed(self, spec: dict[str, Any], vsid: Any, code: str, detail: str,
                rc: int | None) -> None:
        """A turn that failed for a reason the host found itself (not the CLI's)"""
        record = {"code": code, "detail": detail[:500], "rc": rc, "at": time.time()}
        self.note(f"turn failed: {code}: {detail[:200]}")
        self._stop_hook("StopFailure", spec, vsid)
        if code in PAUSES:
            self._pause_order(spec, code, detail)
        self.update(status="idle", failure=record, turn_ended_at=time.time())

    def _feed(self, child: subprocess.Popen[bytes], text: str) -> None:
        """The prompt on stdin, from a thread: a CLI that writes before it reads all its
        input must not deadlock against us"""
        def write() -> None:
            try:
                assert child.stdin is not None
                child.stdin.write(text.encode())
                child.stdin.close()
            except OSError:
                pass

        threading.Thread(target=write, daemon=True).start()

    def _parse(self, adapter: Any, line: bytes) -> list[Any]:
        try:
            obj = json.loads(line)
        except ValueError:
            return []
        if not isinstance(obj, dict):
            return []
        try:
            return list(adapter.parse_event(obj))
        except Exception as e:  # noqa: BLE001 - one odd event never ends the turn
            self.note(f"unparsed event: {type(e).__name__}: {e}")
            return []

    @staticmethod
    def _append(path: Path, entry: dict[str, Any]) -> None:
        with open(path, "a") as f:
            f.write(json.dumps(entry) + "\n")

    @staticmethod
    def _limit_entry(text: str, resets: float | None) -> dict[str, Any]:
        """The entry `sessions.turn_usage_limit` reads: the CLI's usage-limit error"""
        params: dict[str, Any] = {"plan_limit_line": text}
        if resets is not None:
            params["rate_limit_info"] = {"resetsAt": int(resets)}
        return {"type": "assistant", "isApiErrorMessage": True, "timestamp": _now_iso(),
                "apiError": "usage_limit_reached", "apiErrorParams": params,
                "message": {"id": f"limit_{uuid.uuid4().hex}", "model": "<synthetic>",
                            "role": "assistant", "content": [{"type": "text", "text": text}]}}

    def identity(self, spec: dict[str, Any]) -> dict[str, str]:
        """The hook environment of this session, as its composed hook command gives it"""
        env = {"CLUSTER_HOME": str(spec.get("cluster_home") or ""),
               "CLUSTER_SESSION": str(spec.get("session_id") or ""),
               "CLUSTER_ROLE": str(spec.get("role") or ""),
               "CLUSTER_BRANCH": str(spec.get("branch") or ""),
               "PATH": os.environ.get("PATH", "/usr/bin:/bin")}
        if spec.get("user_home"):
            env["CLUSTER_USER_HOME"] = str(spec["user_home"])
            env["HOME"] = str(spec["user_home"])
        return env

    def _stop_hook(self, event: str, spec: dict[str, Any], vsid: str | None) -> None:
        """The canonical turn end: what `cluster hook` does on Stop / StopFailure, in process.
        The store may be locked (the hook's own wait is short): retried with backoff, since
        a lost turn end leaves the row `working` and its mail undelivered"""
        from . import guards, hook

        payload = {"hook_event_name": event, "session_id": vsid,
                   "transcript_path": str(self.dir / "transcript.jsonl"),
                   "cwd": spec.get("cwd"), "agent_type": f"cluster-{spec.get('role')}"}
        env = self.identity(spec)
        first = None
        for n, pause in enumerate((0.0, *STOP_RETRY_S)):
            if n and self.stopping:
                break
            time.sleep(pause)
            try:
                first = hook.stop_event(payload, env)
                break
            except (guards.IdentityError, hook.StoreAbsent) as e:
                self.note(f"{event}: {type(e).__name__}: {e}")
                return
            except Exception as e:  # noqa: BLE001 - a locked store: try again
                self.note(f"{event} (try {n + 1}): {type(e).__name__}: {e}")
        else:
            self.note(f"{event}: not recorded after {len(STOP_RETRY_S) + 1} tries")
            return
        if first is None:
            return
        try:  # the session's first turn end: does it run as its role? (as the hook does)
            conn = hook._connect(first.cluster_home, hook.HOOK_BUSY_MS)  # noqa: SLF001
            try:
                hook._check_agent(conn, first.session, payload["agent_type"],  # noqa: SLF001
                                  home=Path(first.cluster_home))
            finally:
                conn.close()
        except Exception as e:  # noqa: BLE001 - logged, as the hook does
            self.note(f"{event}: role check: {type(e).__name__}: {e}")

    def _pause_order(self, spec: dict[str, Any], code: str, detail: str) -> None:
        """The order waits, as for a start that failed for the same reason"""
        from . import adapter, db, home

        try:
            path = home.db_path(Path(str(spec.get("cluster_home"))))
            if not path.is_file():
                return
            conn = db.connect(path, busy_deadline=5.0)
            try:
                row = conn.execute("SELECT order_id, claude_session_id FROM sessions WHERE"
                                   " session_id = ?", (spec.get("session_id"),)).fetchone()
                # a start not yet recorded: its caller pauses the order from the error the
                # adapter's `start` raises, once
                if row is not None and row["claude_session_id"]:
                    adapter.note_start_failure(conn, row["order_id"], code, detail, time.time())
            finally:
                conn.close()
        except Exception as e:  # noqa: BLE001 - logged; the supervisor sees the failure too
            self.note(f"pause for {code} not recorded: {type(e).__name__}: {e}")


def daemonize(log: Path) -> None:
    """Detach: the parent returns at once (the adapter waits for it, so no zombie is left);
    the grandchild leads a new session, re-parented to init"""
    if os.fork() > 0:
        os._exit(0)
    os.setsid()
    if os.fork() > 0:
        os._exit(0)
    os.setpgid(0, 0)  # the host leads its own group: one killpg reaches it and its turn
    fd = os.open(os.devnull, os.O_RDONLY)
    os.dup2(fd, 0)
    out = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    os.dup2(out, 1)
    os.dup2(out, 2)


def main(_verb: str, argv: list[str]) -> int:
    """`cluster host run <dir> [--stdin] [--foreground]`: `--stdin` reads the launch (JSON:
    spec, files, vendor session id) before detaching; without it the host has nothing it
    trusts and exits (after the lock check: a second host for a live directory exits 0)"""
    args = [a for a in argv if a != "--json"]
    foreground = "--foreground" in args
    from_stdin = "--stdin" in args
    args = [a for a in args if a not in ("--foreground", "--stdin")]
    if len(args) != 2 or args[0] != "run" or not os.path.isabs(args[1]):
        print("usage: cluster host run <absolute host dir> [--stdin] [--foreground]",
              file=sys.stderr)
        return 2
    directory = Path(args[1])
    if not directory.is_dir():
        print(f"cluster host: no directory {directory}", file=sys.stderr)
        return 2
    launch: dict[str, Any] = {}
    if from_stdin:
        try:
            data = json.loads(sys.stdin.read())
        except ValueError as e:
            print(f"cluster host: unreadable launch on stdin: {e}", file=sys.stderr)
            return 2
        launch = data if isinstance(data, dict) else {}
    if not foreground:
        daemonize(directory / "host.log")
    else:
        try:
            os.setsid()
        except OSError:
            pass  # already a group leader
    return Host(directory, launch).run()
