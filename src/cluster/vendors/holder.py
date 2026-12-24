# cluster hook protocol 1
"""What a holder vendor's pieces share (docs/vendors.md 5.1): the session directory a holder
process owns, its start, message delivery, stop and remove; and, inside a holder, the one
failure path, the in-process hooks, the pause and the transcript. Codex uses it; agy has its
own copies (its holder was reworked in review meanwhile) and can move onto it.

A holder is one process per session, `cluster <vendor>-holder <dir>`, that runs the vendor's
long-lived mode and speaks its protocol. Its session directory `<dir>` holds:

    launch.json   what the holder runs: identity, tree, model, effort, role prompt
    state.json    what the holder reports: pid, the vendor's session id, busy/idle, a failure
                  (the first one wins), `pause_pending` (a pause the store refused)
    lock          held (flock) by the live holder alone: the session's liveness. Never passed
                  to the vendor process (a CLI passes the fds it inherits on to its tools)
    inbox/        messages for the session, one file each (`post`)
    stop          asks the holder to stop
    hooks.log     the tool call ids the PreToolUse hook saw (the holder's per-turn check)

The vendor's session id is `state.json`'s `conversation_id`; the vendor process the holder
started is `child_pgid` (its own process group) and `child_started` (its start time): a holder
killed by SIGKILL leaves it running, and `reap_child` ends it (at a stop, and before a new
holder starts another on the same directory). A vendor that runs each tool in a process group
of its own (Codex) has its holder record those groups as `child_groups` ([pgid, start time]
of each): `reap_child` ends them too. A tool can leave every group and its parent (a double
fork into a new session), so the holder also marks its child's environment with a random
token (`MARK_ENV`, `state.json` `tool_mark`) that every descendant inherits, and `reap_child`
kills every process whose environment carries it, and every daemon whose working directory
is in the session's tree or temp dir (`tool_roots`; `marked`). `reap_child` is True when the
recorded groups are gone and no marked process is left: what was verified. A daemon that
removed the mark from its environment (or, on macOS, a platform binary, whose environment
`ps` does not show) and left the session's directories is not found (the residual, 5.1).
"""

import fcntl
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

START_WAIT_S = 120.0
STOP_GRACE_S = 20.0
#: Gate 2's guard decision has the hook's deadline: past it, declined
GATE_DEADLINE_S = 8.0
#: How long a pause is retried (a busy store) before it is left to the supervisor
PAUSE_RETRY_S = 30.0
#: Test-only env var (`<pid>` or `<pid>:<lstart>`): when set in a holder's environment, a
#: daemon watchdog exits the holder and reaps its child if the test owner exits (or its start
#: time changes) or the session directory disappears. Never set in production.
TEST_OWNER_ENV = "PYTEST_HOLDER_OWNER"
TEST_WATCHDOG_POLL_S = 0.2
TEST_WATCHDOG_GRACE_S = 3.0


class HolderError(Exception):
    """A holder that could not start or take a message: a named failure"""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code, self.detail = code, detail


def identity_env(cluster_home: str, session: str, role: str, branch: str,
                 user_home: str) -> dict[str, str]:
    """What the guard decides by (`guards.context`): the session's identity"""
    return {"CLUSTER_HOME": cluster_home, "CLUSTER_SESSION": session, "CLUSTER_ROLE": role,
            "CLUSTER_BRANCH": branch, "CLUSTER_USER_HOME": user_home, "HOME": user_home}


def spec_env(spec: Mapping[str, Any]) -> dict[str, str]:
    """What the guard decides by for the session a launch spec describes: the guard inputs
    (`harness.guard_inputs` of the supervisor's environment, as every vendor's session gets
    them; in `launch.json` as `guard`), then its identity, and its vendor (`CLUSTER_VENDOR`:
    which of `harness.VENDOR_FACTS` describes the session's own shell)"""
    from .. import harness

    return {**harness.guard_inputs(spec.get("guard") or {}),
            **identity_env(str(spec["cluster_home"]), str(spec["session_id"]),
                           str(spec["role"]), str(spec["branch"]), str(spec["user_home"])),
            "CLUSTER_VENDOR": str(spec["vendor"])}


def incomplete() -> str | None:
    """An allow stands only when every `cluster` module this process loaded ran to its last
    line (`hook.complete`, #67): a module cut short by an upgrade replacing the package could
    otherwise decide without its checks"""
    from .. import hook

    return None if hook.complete() else hook.MID_UPGRADE


def cluster_argv(cluster_bin: str) -> list[str]:
    """`cluster` as the composed `cluster_bin` names it when that is an executable path, else
    this Python running the package (isolated: the tree's files are never imported)"""
    if os.path.isabs(cluster_bin) and os.access(cluster_bin, os.X_OK):
        return [cluster_bin]
    return [sys.executable, "-I", "-m", "cluster"]


def within_deadline(fn: Callable[[], str | None], what: str) -> str | None:
    """`fn()` (a gate's answer: None allows) under `GATE_DEADLINE_S`; past it, a refusal. The
    thread is left to finish on its own; its answer is never used"""
    box: list[str | None] = []
    t = threading.Thread(target=lambda: box.append(fn()), daemon=True)
    t.start()
    t.join(GATE_DEADLINE_S)
    if not box:
        return f"over_budget: {what} did not decide within {GATE_DEADLINE_S:g}s"
    return box[0]


# -- the session directory


def alive(d: Path) -> bool:
    """A holder holds the session's lock"""
    try:
        fd = os.open(d / "lock", os.O_RDONLY)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except OSError:
        return True
    finally:
        os.close(fd)
    return False


def take_lock(d: Path, wait: float = 2.0) -> int | None:
    """The session's lock for this holder's whole life (never inherited: a child is spawned
    without it); None when another holder holds the session"""
    fd = os.open(d / "lock", os.O_RDWR | os.O_CREAT, 0o600)
    deadline = time.monotonic() + wait
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except OSError:
            if time.monotonic() >= deadline:
                os.close(fd)
                return None
            time.sleep(0.05)
    return fd


def post(d: Path, text: str) -> None:
    """A message for the session: one inbox file, written whole (temp file and rename)"""
    inbox = d / "inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    name = f"{time.time_ns():020d}-{os.getpid()}"
    tmp = inbox / f".{name}.tmp"
    tmp.write_text(text)
    os.replace(tmp, inbox / f"{name}.msg")


def failure_id(f: Mapping[str, Any]) -> str:
    """The recorded failure's id (`<holder pid>:<at>`): the `guard_refused` event of its pause
    carries it, so the pause is one event whoever makes it (the holder, the supervisor)"""
    return f"{f.get('holder')}:{f.get('at')}"


_PRIOR_FAILURE_KEYS = ("later_failures", "pause_pending", "pause_done")


def _clear_prior_failure(state: dict[str, Any]) -> None:
    """Archive a prior holder's `failure` as `earlier_failure` and clear its failure/pause
    markers so a new holder starts clean"""
    earlier = state.pop("failure", None)
    if earlier:
        state["earlier_failure"] = earlier
    for k in _PRIOR_FAILURE_KEYS:
        state.pop(k, None)


def start_holder(d: Path, launch: Mapping[str, Any], prompt: str, env: Mapping[str, str], *,
                 cli: str, verb: str) -> None:
    """Write the launch, start the holder, wait for the vendor's session id, then post the
    first prompt"""
    if alive(d):
        raise HolderError("start_failed", f"a holder already runs for {d.name}")
    _write_launch(d, launch, conversation=None)
    _spawn(d, launch, env, cli=cli, verb=verb)
    _wait(d, lambda s: bool(s.get("conversation_id")), verb)
    post(d, prompt)


def deliver(d: Path, message: str, env: Mapping[str, str], *, cli: str, verb: str,
            launch: Mapping[str, Any] | None = None, conversation: str | None = None) -> None:
    """A message for the session (with a new launch, when given). No live holder: one is
    started, which resumes the vendor's session; return once it is ready and the message is
    posted"""
    if launch is not None:
        _write_launch(d, launch, conversation)
    if not alive(d):
        state = read_json(d / "state.json")
        state.pop("ready_at", None)
        _clear_prior_failure(state)
        write_json(d / "state.json", state)
        _spawn(d, read_json(d / "launch.json"), env, cli=cli, verb=verb)
        _wait(d, lambda s: bool(s.get("ready_at")), verb)
    post(d, message)


def stop_holder(d: Path, wait: float) -> bool:
    """Ask the holder to stop (it ends the turn and its own child); True once its lock is free
    and `reap_child` verified what it can see gone: the recorded groups and the processes it
    can tie to the session (`marked`). True never means that nothing of the session remains:
    a process that removed the mark and left the session's directories is not seen (a session
    that ended by a failure records `tools_unverified` for that reason). A holder that died
    (SIGKILL) leaves its child running: that group is ended here"""
    if alive(d):
        (d / "stop").write_text("")
        deadline = time.monotonic() + max(wait, 0.0)
        while alive(d):
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.05)
    return reap_child(d)


def start_time(pid: int) -> str | None:
    """A live process's start time, as `ps` prints it (None: no such process). The one place
    a holder reads `ps`: telling the recorded child from a later process with its pid"""
    try:
        p = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True,
                           text=True, timeout=5, env={"PATH": "/bin:/usr/bin", "LC_ALL": "C"})
    except (OSError, subprocess.SubprocessError):
        return None
    return p.stdout.strip() or None


def _lstart(pid: int) -> tuple[str, str | None]:
    """Read `ps -o lstart=` for `pid`: `('ok', text)`, `('gone', None)`, or `('err', None)`."""
    try:
        p = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True,
                           text=True, timeout=5, env={"PATH": "/bin:/usr/bin", "LC_ALL": "C"})
    except (OSError, subprocess.SubprocessError):
        return "err", None
    out = p.stdout.strip()
    if out:
        return "ok", out
    return "gone", None


def format_test_owner(pid: int | None = None) -> str:
    """Format `TEST_OWNER_ENV` (`<pid>:<lstart>`, or `<pid>` when start time is unavailable)."""
    p = os.getpid() if pid is None else pid
    started = start_time(p)
    return f"{p}:{started}" if started else str(p)


def parse_test_owner(raw: str | None) -> tuple[int, str | None] | None:
    """Parse `TEST_OWNER_ENV` (`<pid>` or `<pid>:<lstart>`); None when unset or invalid."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    pid_str, sep, started = text.partition(":")
    if not pid_str.isdigit():
        return None
    pid = int(pid_str)
    if pid <= 1 or pid == os.getpid():
        return None
    started_s = started.strip() if sep else ""
    return pid, (started_s or None)


def start_test_watchdog(
    d: Path,
    on_trigger: Callable[[], None],
    on_force_kill: Callable[[], None],
    *,
    env: Mapping[str, str] | None = None,
    poll_s: float = TEST_WATCHDOG_POLL_S,
    force_grace_s: float = TEST_WATCHDOG_GRACE_S,
) -> Callable[[], None]:
    """Test-only self-exit watchdog. No-op when `TEST_OWNER_ENV` is unset or invalid.

    When active, runs a daemon thread that monitors whether the recorded test owner PID is
    still live (with matching start time when given) and whether session directory `d` still
    exists. On trigger, invokes `on_trigger()` for graceful shutdown; if the holder does not
    exit within `force_grace_s`, invokes `on_force_kill()` and exits the process immediately.
    Returns a `stop()` callable to cancel the watchdog on normal shutdown.
    """
    parsed = parse_test_owner((os.environ if env is None else env).get(TEST_OWNER_ENV))
    if parsed is None:
        return lambda: None
    owner_pid, owner_started = parsed
    done = threading.Event()
    lstart_every = max(1, int(round(5.0 / max(poll_s, 0.05))))

    def _owner_dead(check_lstart: bool) -> bool:
        from .. import procs

        if not procs.alive(owner_pid):
            return True
        if owner_started is not None and check_lstart:
            status, now_started = _lstart(owner_pid)
            if status == "ok" and now_started != owner_started:
                return True
            if status == "gone" and not procs.alive(owner_pid):
                return True
        return False

    def _watch() -> None:
        ticks = 0
        while not done.is_set():
            if not d.is_dir() or _owner_dead(ticks % lstart_every == 0):
                try:
                    on_trigger()
                except Exception:  # noqa: BLE001 - fall through to force kill if needed
                    pass
                if done.wait(max(force_grace_s, 0.1)):
                    return
                try:
                    on_force_kill()
                except Exception:  # noqa: BLE001 - always exit on watchdog timeout
                    pass
                os._exit(0)
            ticks += 1
            done.wait(poll_s)

    threading.Thread(target=_watch, name="test-owner-watchdog", daemon=True).start()
    return done.set


def _group_live(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return False  # a group of another user: not the child a holder started
    return True


#: The environment variable a holder sets on its child, with a random value per session: every
#: process the child starts inherits it unless it removes it (not `*TOKEN*` or `*KEY*`, which
#: Codex's default `shell_environment_policy` leaves out of a tool's shell)
MARK_ENV = "CLUSTER_SESSION_MARK"


def _elapsed_s(text: str) -> int | None:
    """`ps`'s `etime`, `[[dd-]hh:]mm:ss`, in seconds"""
    days, _, rest = text.strip().rpartition("-")
    parts = rest.split(":")
    if not (1 < len(parts) <= 3 and all(x.isdigit() for x in parts)) or (
            days and not days.isdigit()):
        return None
    secs = 0
    for x in parts:
        secs = secs * 60 + int(x)
    return secs + int(days or 0) * 86400


def _orphan_cwds(since: float | None = None) -> dict[int, str]:
    """pid -> working directory of this user's processes whose parent is init (1): what a
    daemon becomes; with `since` (epoch seconds), only those started after it. `/proc` on
    Linux; `ps` and `lsof` elsewhere (macOS)"""
    me = os.getpid()
    out: dict[int, str] = {}
    proc = Path("/proc")
    if (proc / "self" / "stat").exists():
        boot = None
        try:  # a process's start: boot time plus its `starttime` field (clock ticks)
            boot = next(float(x.split()[1]) for x in (proc / "stat").read_text().splitlines()
                        if x.startswith("btime "))
        except (OSError, StopIteration, ValueError, IndexError):
            pass
        tick = os.sysconf("SC_CLK_TCK")
        for d in proc.iterdir():
            if not d.name.isdigit() or int(d.name) == me:
                continue
            try:
                fields = (d / "stat").read_text().rsplit(")", 1)[1].split()
                ppid, started = int(fields[1]), int(fields[19])
                late = since is None or boot is None or boot + started / tick >= since - 2
                if ppid == 1 and late:
                    out[int(d.name)] = os.readlink(d / "cwd")
            except (OSError, ValueError, IndexError):
                continue
        return out
    env = {"PATH": "/bin:/usr/bin:/usr/sbin", "LC_ALL": "C"}
    try:
        ps = subprocess.run(["ps", "-x", "-o", "pid=,ppid=,etime="], capture_output=True,
                            text=True, timeout=10, env=env)
        age = None if since is None else time.time() - since + 2
        pids = []
        for ln in ps.stdout.splitlines():
            f = ln.split()
            if len(f) != 3 or f[1] != "1" or f[0] == str(me):
                continue
            el = _elapsed_s(f[2])
            if age is None or el is None or el <= age:
                pids.append(f[0])
        if not pids:
            return out
        ls = subprocess.run(["lsof", "-a", "-d", "cwd", "-Fpn", "-p", ",".join(pids)],
                            capture_output=True, text=True, timeout=20, env=env)
    except (OSError, subprocess.SubprocessError):
        return out
    pid = None
    for line in ls.stdout.splitlines():
        if line.startswith("p") and line[1:].isdigit():
            pid = int(line[1:])
        elif line.startswith("n") and pid is not None:
            out[pid] = line[1:]
    return out


def _darwin_environ(pid: int) -> list[bytes] | None:
    """A process's environment entries exactly, as the kernel keeps them (macOS
    `KERN_PROCARGS2`: argc, the executable path, argv, then the environment, NUL-separated);
    None when it cannot be read (another user's process, a platform binary's, gone)"""
    import ctypes
    import ctypes.util

    try:
        libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
        mib = (ctypes.c_int * 3)(1, 49, pid)  # CTL_KERN, KERN_PROCARGS2
        size = ctypes.c_size_t(0)
        if libc.sysctl(mib, 3, None, ctypes.byref(size), None, 0) != 0 or size.value < 4:
            return None
        buf = ctypes.create_string_buffer(size.value)
        if libc.sysctl(mib, 3, buf, ctypes.byref(size), None, 0) != 0:
            return None
    except (OSError, AttributeError, ValueError):
        return None
    data = buf.raw[:size.value]
    argc = int.from_bytes(data[:4], sys.byteorder)
    _path, sep, rest = data[4:].partition(b"\0")
    if not sep:
        return None
    parts = rest.lstrip(b"\0").split(b"\0")
    if len(parts) < argc:
        return None
    return [p for p in parts[argc:] if p]


def marked(mark: str, roots: tuple[str, ...] = (), since: float | None = None) -> list[int]:
    """The session's processes that left every recorded group and parent: every process of
    this user (its uid) with an environment entry exactly `MARK_ENV=<mark>`: never the mark in
    its arguments or inside another variable's value (`/proc/<pid>/environ` on Linux; on
    macOS `ps -E` picks the candidates and the kernel's own copy, `_darwin_environ`, decides:
    one that cannot be read is not taken; macOS hides a platform binary's, `/bin/sleep`),
    and every daemon (parent init) whose working directory is inside one of `roots` (the
    session's tree, its temp dir), started after `since` when given. Never this process"""
    me = os.getpid()
    found: set[int] = set()
    if mark and len(mark) >= 16:
        want = f"{MARK_ENV}={mark}"
        proc = Path("/proc")
        if (proc / "self" / "environ").exists():
            for d in proc.iterdir():
                if not d.name.isdigit() or int(d.name) == me:
                    continue
                try:
                    if d.stat().st_uid != os.getuid():
                        continue
                    env = (d / "environ").read_bytes()
                except OSError:
                    continue
                if want.encode() in env.split(b"\0"):
                    found.add(int(d.name))
        else:
            try:
                p = subprocess.run(["ps", "-A", "-E", "-ww", "-o", "pid=,uid=,command="],
                                   capture_output=True, timeout=10,
                                   env={"PATH": "/bin:/usr/bin", "LC_ALL": "C"})
                for line in p.stdout.decode("utf-8", "replace").splitlines():
                    f = line.split(None, 2)
                    if len(f) < 3 or not f[0].isdigit() or int(f[0]) == me \
                            or f[1] != str(os.getuid()) or want not in f[2]:
                        continue
                    env_ = _darwin_environ(int(f[0]))
                    if env_ is not None and want.encode() in env_:
                        found.add(int(f[0]))
            except (OSError, subprocess.SubprocessError):
                pass
    tops = tuple(os.path.realpath(r) for r in roots if r)
    if tops:
        for pid, cwd in _orphan_cwds(since).items():
            real = os.path.realpath(cwd)
            if any(real == t or real.startswith(t + "/") for t in tops):
                found.add(pid)
    found.discard(me)
    return sorted(found)


def sweep_marked(mark: str, roots: tuple[str, ...] = (), grace: float = 1.0,
                 since: float | None = None) -> bool:
    """SIGKILL every process `marked` finds; True once none is left within `grace`.

    Only the session's: a process is one when it carries the mark, or when its parent is init
    AND it started after the session AND its working directory is inside the session's tree
    or temp dir (`marked`). A pid is signalled only as the process the scans saw: found by two
    scans with its start time read between them, and that start time read again unchanged
    right before the signal (a pid reused in between is another process, left alone). The
    window left is the one between that last read and the signal, as for `reap_group`"""
    deadline = time.monotonic() + grace
    while True:
        first = marked(mark, roots, since)
        if not first:
            return True
        started = {pid: start_time(pid) for pid in first}
        again = set(marked(mark, roots, since))
        for pid, st in started.items():
            if st is None or pid not in again or start_time(pid) != st:
                continue
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        time.sleep(0.05)
        if time.monotonic() >= deadline:
            return not marked(mark, roots, since)


def reap_child(d: Path, grace: float = 5.0) -> bool:
    """End what is left of the child a holder started (`child_pgid`, `child_started`) and of
    the tool process groups it recorded (`child_groups`): each group, SIGTERM then SIGKILL;
    then every process carrying the session's mark (`tool_mark`, `sweep_marked`). True when
    every recorded group is empty or proven not the recorded one (a group whose leader runs
    with another start time is another group) and no marked process is left: what could be
    verified, never more, and never "nothing remains" (`stop_holder`). A live group whose
    leader's start time is not known is taken as the recorded one, and ended"""
    state = read_json(d / "state.json")
    groups = [(state.get("child_pgid"), state.get("child_started"))]
    for g in state.get("child_groups") or []:
        if isinstance(g, list) and len(g) == 2:
            groups.append((g[0], g[1]))
    ok = True
    for pgid, started in groups:
        ok = reap_group(pgid, started, grace) and ok
    mark = state.get("tool_mark")
    roots = tuple(r for r in state.get("tool_roots") or [] if isinstance(r, str))
    since = state.get("tool_since")
    since = float(since) if isinstance(since, (int, float)) else None
    if isinstance(mark, str) or roots:
        ok = sweep_marked(mark if isinstance(mark, str) else "", roots, min(grace, 2.0),
                          since) and ok
    return ok


def reap_group(pgid: Any, started: Any, grace: float = 5.0, polite: bool = True) -> bool:
    """`reap_child` for one group (`pgid`, its leader's recorded start time): SIGTERM, `grace`,
    SIGKILL; `polite=False` (a failure's end): SIGKILL at once, no tool gets a grace"""
    if not isinstance(pgid, int) or isinstance(pgid, bool) or pgid <= 1 \
            or pgid == os.getpgid(0) or not _group_live(pgid):
        return True
    leader = start_time(pgid)
    if isinstance(started, str) and leader is not None and leader != started:
        return True
    for sig in (signal.SIGTERM, signal.SIGKILL) if polite else (signal.SIGKILL,):
        try:
            os.killpg(pgid, sig)
        except OSError:
            pass
        deadline = time.monotonic() + grace
        while _group_live(pgid):
            if time.monotonic() >= deadline:
                break
            time.sleep(0.05)
        else:
            return True
    return not _group_live(pgid)


def remove_holder(d: Path) -> bool:
    """Stop, then delete the session directory (the vendor's state in it included); the
    transcript is kept (usage is counted after a remove)"""
    if not stop_holder(d, STOP_GRACE_S):
        return False
    shutil.rmtree(d, ignore_errors=True)
    return not d.exists()


def _spawn(d: Path, launch: Mapping[str, Any], env: Mapping[str, str], *, cli: str,
           verb: str) -> None:
    """`cluster <verb> <dir>`, detached in its own session; the holder takes its lock or exits
    (another holder runs)"""
    from .. import resources

    if shutil.which(cli, path=env.get("PATH")) is None:
        raise HolderError("cli_missing", f"{cli} is not on PATH")
    (d / "stop").unlink(missing_ok=True)
    ch = launch.get("cluster_home")
    kind = verb.removesuffix("-holder") or "holder"
    plain_argv = [*cluster_argv(str(launch.get("cluster_bin") or "")), verb, str(d)]
    plain_env = dict(env)
    resources.popen_scoped(
        ch if ch else None,
        plain_argv=plain_argv,
        plain_env=plain_env,
        log_path=d / "holder.log",
        log_mode="ab",
        kind=kind,
        prefix=[] if not ch else None,
        cwd=str(d),
        stdin=subprocess.DEVNULL,
        start_new_session=True,
    )


def _wait(d: Path, ready: Callable[[dict[str, Any]], bool], verb: str) -> None:
    """Until `ready(state)`, or the holder's failure; a holder that never comes is stopped.
    Liveness is read once a pass, and every way out that is not `ready` reads the failure
    the holder recorded after it ended: a holder ending between two reads is not taken for
    one that never started"""
    deadline = time.monotonic() + START_WAIT_S
    seen_alive = False
    while True:
        live = alive(d)
        state = read_json(d / "state.json")
        if live and ready(state):
            return
        seen_alive = seen_alive or live
        ended = seen_alive and not live
        if not live:
            _raise_recorded(d, any_age=ended)
        if ended or time.monotonic() >= deadline:
            stop_holder(d, STOP_GRACE_S)
            _raise_recorded(d, any_age=True)
            raise HolderError("start_failed", f"the {verb} did not start: "
                              + _tail(d / "holder.log"))
        time.sleep(0.05)


def _raise_recorded(d: Path, any_age: bool) -> None:
    """The holder's recorded failure, as a `HolderError`; one recorded before this start
    (`_write_launch` clears the last) counts only from a holder seen in this start"""
    failure = read_json(d / "state.json").get("failure")
    if not isinstance(failure, dict) or not failure.get("code"):
        return
    if any_age or float(failure.get("at") or 0) >= time.time() - START_WAIT_S - 5:
        raise HolderError(str(failure["code"]), str(failure.get("detail") or ""))


def _write_launch(d: Path, spec: Mapping[str, Any], conversation: str | None) -> None:
    """The launch; a new holder's earlier failure is kept as `earlier_failure`, never read as
    this start's"""
    d.mkdir(parents=True, exist_ok=True)
    state = read_json(d / "state.json")
    if conversation:
        state["conversation_id"] = conversation
    _clear_prior_failure(state)
    write_json(d / "launch.json", dict(spec))
    write_json(d / "state.json", state)


def read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_json(path: Path, data: Mapping[str, Any]) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True))
    os.replace(tmp, path)


def _tail(path: Path) -> str:
    try:
        return path.read_text()[-300:].strip()
    except OSError:
        return ""


def hook_log(d: str | Path) -> dict[str, str]:
    """`hooks.log`: tool call id -> the hook's decision (the last line for an id)"""
    hooked: dict[str, str] = {}
    try:
        for line in (Path(d) / "hooks.log").read_text().splitlines():
            parts = line.split("\t")
            if len(parts) >= 3:
                hooked[parts[0]] = parts[2]
    except OSError:
        pass
    return hooked


def mail_of(post_tool_output: str) -> list[str]:
    """The mail a PostToolUse delivered (its `additionalContext` lines)"""
    found = []
    for line in post_tool_output.splitlines():
        try:
            context = json.loads(line)["hookSpecificOutput"]["additionalContext"]
        except (ValueError, KeyError, TypeError):
            continue
        if isinstance(context, str) and context:
            found.append(context)
    return found


# -- inside a holder


class Base:
    """A holder's state, transcript and its ONE failure path. A subclass sets `pausing` (the
    failures that pause the order: a gate or a check failed, or the vendor is unverified;
    anything else is a session failure the supervisor treats as a crash) and `kill_child`"""

    pausing: frozenset[str] = frozenset()
    name = "holder"

    def __init__(self, d: Path) -> None:
        self.d = d
        self.spec: dict[str, Any] = read_json(d / "launch.json")
        self.state: dict[str, Any] = read_json(d / "state.json")
        _clear_prior_failure(self.state)
        self.stopping = False

    def save(self, **fields: Any) -> None:
        self.state.update(fields)
        write_json(self.d / "state.json", self.state)

    def record(self, entry: Mapping[str, Any]) -> None:
        """One canonical transcript line"""
        path = Path(self.spec["transcript"])
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a") as f:
            f.write(json.dumps({**entry, "timestamp": datetime.now(UTC).isoformat()}) + "\n")

    def hook(self, session_id: str | None, event: str, extra: Mapping[str, Any]) -> str:
        """The canonical hook `event` in-process (PostToolUse, Stop); its stdout"""
        from .. import hook

        payload = {"hook_event_name": event, "session_id": session_id,
                   "cwd": self.spec["cwd"], "transcript_path": self.spec["transcript"],
                   "agent_type": f"cluster-{self.spec['role']}", **extra}
        out, err = io.StringIO(), io.StringIO()
        hook.run([event], json.dumps(payload), spec_env(self.spec), out, err,
                 check_agent=hook._check_agent)
        if err.getvalue():
            print(f"hook {event}: {err.getvalue().strip()}", file=sys.stderr)
        return out.getvalue()

    def record_failure(self, code: str, detail: str) -> bool:
        """THE place a failure is recorded: `state.json`, atomically; the first one of this
        holder wins, a later one is listed after it and never replaces it. True when this one
        is the recorded one"""
        failure = {"code": code, "detail": detail[:300], "at": time.time(),
                   "holder": os.getpid()}
        if self.state.get("failure"):
            later = list(self.state.get("later_failures") or [])[:9]
            self.save(later_failures=[*later, failure])
            return False
        self.save(failure=failure)
        return True

    def fail(self, code: str, detail: str) -> None:
        """A failed check: recorded, the child's process group killed at once, the order
        paused when the failure is a pausing one"""
        first = self.record_failure(code, detail)
        self.stopping = True
        self.kill_child()
        if first and code in self.pausing:
            self.pause_retried(code, detail)

    def kill_child(self) -> None:
        raise NotImplementedError

    def pause_retried(self, reason: str, detail: str) -> None:
        """`pause`, retried for `PAUSE_RETRY_S`; never changes the recorded failure. Still
        failing: `pause_pending` in `state.json`, which the supervisor acts on; done:
        `pause_done`"""
        deadline = time.monotonic() + PAUSE_RETRY_S
        wait = 0.2
        while True:
            try:
                self.pause(reason, detail)
                self.save(pause_pending=None, pause_done=True)
                return
            except Exception as e:  # noqa: BLE001 - the store may be busy; retried, then left
                if time.monotonic() >= deadline:
                    self.save(pause_pending={"code": reason, "detail": detail[:300],
                                             "error": f"{type(e).__name__}: {e}"[:300]})
                    print(f"{self.name}: pause failed: {e}", file=sys.stderr)
                    return
                time.sleep(wait)
                wait = min(wait * 2, 3.0)

    def pause(self, reason: str, detail: str) -> None:
        """Pause the session's order (`reason`), with one event naming the failure"""
        from .. import commands_apply as capply
        from .. import db, events, home
        from ..orders import order_row

        path = home.db_path(Path(self.spec["cluster_home"]))
        if not path.is_file():
            return  # no store: never created here
        conn = db.connect(path)
        try:
            with db.write(conn):
                row = conn.execute("SELECT order_id FROM sessions WHERE session_id = ?",
                                   (self.spec["session_id"],)).fetchone()
                if row is None:
                    return
                # for good: an order paused for a reason the supervisor lifts by itself
                # (a usage limit) takes this one, so the limit's reset does not resume it.
                # The event only with a pause made (the supervisor's `pauses` stage alike)
                if capply.pause_for_good(conn, order_row(conn, row["order_id"]), reason,
                                         db.now()):
                    events.append_for_order(conn, "guard_refused", row["order_id"],
                                            failure_id=failure_id(
                                                self.state.get("failure") or {}),
                                            session_id=self.spec["session_id"], rule=reason,
                                            tool=None, detail=detail[:300])
        finally:
            conn.close()


#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the hooks then allow nothing (`hook.complete`)
END_OF_MODULE = True
