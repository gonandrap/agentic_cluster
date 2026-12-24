# cluster hook protocol 1
"""What the merge queue keeps between ticks, and the seams it shares with `mainsync` (design 3.10)

The schema is frozen, so the queue's own bookkeeping lives in `meta` under `queue/<id>/...`
keys, one JSON value each:

    queue/<order_id>/claim           {owner, until}: single flight per order (a lease)
    queue/<order_id>/current         {task_id, pr, intent}: the PR being taken now
    queue/<order_id>/merge_method    "auto" | "squash" | "merge" | "local"
    queue/<order_id>/local_tests     true: run the order's `test_cmd` here (opt-in)
    queue/<order_id>/tests           {pr, sha, pid, log, exit_file, deadline}: the running one
    queue/<order_id>/last_test_run   {pr, sha, state, started_at, elapsed_s, deadline, tail}:
                                     last failed/timed-out local test run (bounded tail)
    queue/<order_id>/sync            {why, at}: a default-branch sync was asked for
    queue/<order_id>/intent          {action, ...}: a default-branch merge about to be pushed
    queue/<order_id>/review/<pr>     {sha}: the head the assigned reviewer was given
    queue/<order_id>/ci_timeout/<pr> {sha, sig, checked}: a PR paused on `ci_timeout`
    queue/<order_id>/told/<topic>    the last text told to the lead on that topic (once each)
    queue/<order_id>/resync_at       when `ready_for_main` last went back to re-sync
    queue/<order_id>/resync_interval seconds between two such re-syncs (default 600)
    queue/<order_id>/closed/<pr>     a cancelled task's PR seen closed (or merged)
    queue/<task_id>/repair           {cause, pr, brief}: what a repairer is told (re-spawn)
    queue/<order_id>/redrive/<pr>    {sha, n, at, since, session_id, why, escalated_at,
                                     minutes, total}: re-drives of the assigned review at that
                                     head (`redrive`)
    queue/<order_id>/ci_poll/<pr>    when a queued PR's checks were last read while the taken
                                     PR waited on its review (display `ci_state` only)
    queue/<order_id>/review_read     {run, pr, task_id, at, head, task_head, base, review}: the
                                     taken PR's last read while its review is pending
                                     (`queue._take_due`)
    queue/<order_id>/final_read      {run, state, entered, since, at, main, head, pending,
                                     detail, fails, retry_at}: the last read of the PR to the
                                     default branch in `finishing` / `ready_for_main`, what it
                                     saw, and a failed read's retry (`queue._final_due`)

An intent is committed before every external action and cleared once the action is verified
against GitHub or git; each tick first re-reads both, so a crash anywhere is finished by the
next tick, never done twice. Every git call has a timeout; the lease outlasts any one call.

`Sessions` is the seam to session management (steps 8 and 9): the queue never runs `claude`.
"""

import json
import os
import shutil
import signal
import sqlite3
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from . import clones, db, events, gitcmd, harness, layout, prepush, resources, sparse

CLAIM_LEASE_S = 900.0
#: Timeouts of one git call: local work, and talking to the remote
GIT_TIMEOUT_S = 60.0
GIT_REMOTE_TIMEOUT_S = 180.0
SENDER = "supervisor"
#: Identity of the merge commits the supervisor makes itself
IDENT = ("user.name=cluster supervisor", "user.email=cluster", "commit.gpgsign=false")
LIVE_SESSION = ("spawning", "working", "idle", "parked")
TERMINAL_TASK = ("integrated", "failed", "cancelled")
#: Push URL of the verify worktree's `origin` while the test command runs: never reachable
NO_PUSH_URL = "cluster-test-command-may-not-push://disabled"
#: Environment names the test command never sees (credentials and agent sockets)
TEST_ENV_DROP_PREFIXES = ("GH_", "GITHUB_", "GIT_", "SSH_", "GPG_", "CLUSTER_", "CLAUDE_",
                          "ANTHROPIC_")
TEST_ENV_DROP = ("DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR", "XDG_CONFIG_HOME",
                 "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME", "NETRC", "AWS_PROFILE",
                 "KRB5CCNAME")


class LeaseLost(RuntimeError):
    """Another tick holds this order's lease now; stop without acting"""


class Sessions(Protocol):
    """What the queue needs from session management; each call is idempotent (step 8 records a
    spawn by name first and adopts it), made outside any write transaction"""

    def spawn_reviewer(self, conn: sqlite3.Connection, order_id: str, pr: int, head_sha: str,
                       brief: str) -> str | None:
        """A fresh reviewer for `pr` at `head_sha`; its session id, or None if not now"""
        ...

    def spawn_integrator(self, conn: sqlite3.Connection, order_id: str, task_id: str,
                         branch: str, brief: str) -> str | None:
        """An integrator in a worktree on `branch` (`worktrees.add_task_worktree`), the one
        branch it may push; its session id, or None if not now"""
        ...

    def rest_task(self, conn: sqlite3.Connection, order_id: str, task_id: str) -> None:
        """An integrated task: end its integrator and reviewer sessions; a `work` task's worker
        rests (its process stopped once its turn ended, state and worktree kept) so the lead
        can reopen the task with it (`reopen`); with no worker left, the worktree goes"""
        ...


def _no_hook(_name: str) -> None:
    return None


#: Called at each named point around an external action; tests replace it to crash there
HOOK: Callable[[str], None] = _no_hook


def checkpoint(name: str) -> None:
    HOOK(name)


@dataclass
class TickResult:
    """What one tick did: `actions` in order, `waiting` reasons by task or order id"""

    order_id: str
    state: str | None = None
    busy: bool = False
    actions: list[str] = field(default_factory=list)
    waiting: dict[str, str] = field(default_factory=dict)
    error: str | None = None


@dataclass
class Ctx:
    conn: sqlite3.Connection
    order_id: str
    cluster_id: str
    project: str
    repo: str
    default_branch: str
    branch: str
    clone: Path
    sessions: Sessions
    home: Path | None
    now: float
    owner: str
    result: TickResult
    resync_interval_s: float = 600.0
    #: Seconds between two reads of a red final PR's checks while the order is `running`
    red_watch_s: float = 60.0
    #: Seconds an assigned reviewer may sit idle with no verdict before it is re-driven, and
    #: how many re-drives one PR head gets before it is escalated (`redrive`)
    reviewer_idle_s: float = 900.0
    review_redrives: int = 3
    #: The Claude session ids the roster reported `busy` on the supervisor's tick: an idle
    #: reviewer among them is not re-driven (`redrive.check`)
    busy_sessions: frozenset[str] = frozenset()
    #: Seconds between two reads of the PR to the default branch while the order waits in
    #: `ready_for_main` (`ready_poll_s` during its first `ready_slow_after_s` there,
    #: `ready_poll_slow_s` after), and while its CI is pending in `finishing` (`queue`)
    ready_poll_s: float = 60.0
    ready_poll_slow_s: float = 300.0
    ready_slow_after_s: float = 3600.0
    finish_poll_s: float = 30.0
    #: `now` is the tick's start: True when it came from the wall clock (not a caller's fixed
    #: time), so `stamp()` reads the clock again
    live_clock: bool = False

    def stamp(self) -> float:
        """The time to record a step that happened now, late in a tick (a merge lands seconds
        after the tick began): the wall clock, never before `now`; `now` under a fixed time"""
        return max(self.now, db.now()) if self.live_clock else self.now

    def order(self) -> sqlite3.Row:
        return self.conn.execute("SELECT * FROM orders WHERE order_id = ?",
                                 (self.order_id,)).fetchone()

    def did(self, action: str) -> None:
        self.result.actions.append(action)

    def wait(self, key: str, why: str) -> None:
        self.result.waiting[key] = why


# -- meta keys ----------------------------------------------------------------------------------


def key(owner_id: str, what: str) -> str:
    return f"queue/{owner_id}/{what}"


def get(conn: sqlite3.Connection, k: str) -> Any:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (k,)).fetchone()
    return json.loads(row["value"]) if row and row["value"] is not None else None


def put(conn: sqlite3.Connection, k: str, value: Any) -> None:
    """Inside the caller's write; None deletes the key"""
    db.require_write(conn)
    if value is None:
        conn.execute("DELETE FROM meta WHERE key = ?", (k,))
    else:
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                     (k, json.dumps(value, sort_keys=True)))


def store(conn: sqlite3.Connection, k: str, value: Any) -> None:
    """`put` in a write of its own"""
    with db.write(conn):
        put(conn, k, value)


def claim(conn: sqlite3.Connection, order_id: str, owner: str, now: float,
          lease: float = CLAIM_LEASE_S) -> bool:
    """Take or renew the order's queue lease; False while another owner holds an unexpired
    one. Renewal is only ever as the same owner."""
    with db.write(conn):
        held = get(conn, key(order_id, "claim"))
        if held and held.get("owner") != owner and float(held.get("until", 0)) > now:
            return False
        put(conn, key(order_id, "claim"), {"owner": owner, "until": now + lease})
    return True


def renew(ctx: Ctx) -> None:
    """Extend this tick's lease before a long step; `LeaseLost` if it is somebody else's"""
    with db.write(ctx.conn):
        held = get(ctx.conn, key(ctx.order_id, "claim"))
        if not held or held.get("owner") != ctx.owner:
            raise LeaseLost(ctx.order_id)
        put(ctx.conn, key(ctx.order_id, "claim"),
            {"owner": ctx.owner, "until": max(float(held.get("until", 0)),
                                              ctx.now + CLAIM_LEASE_S)})


def release(conn: sqlite3.Connection, order_id: str, owner: str) -> None:
    with db.write(conn):
        held = get(conn, key(order_id, "claim"))
        if held and held.get("owner") == owner:
            put(conn, key(order_id, "claim"), None)


def tell(conn: sqlite3.Connection, order_id: str, body: str, now: float,
         to: str | None = None) -> None:
    """A mailbox message (inside the caller's write); `to` None: the order's current lead"""
    db.require_write(conn)
    conn.execute("INSERT INTO messages (order_id, to_session_id, sender, body, created_at)"
                 " VALUES (?, ?, ?, ?, ?)", (order_id, to, SENDER, body, now))


def tell_once(ctx: Ctx, topic: str, body: str) -> bool:
    """Tell the lead `body` unless it was the last thing said on `topic`; True if told"""
    with db.write(ctx.conn):
        k = key(ctx.order_id, f"told/{topic}")
        if get(ctx.conn, k) == body:
            return False
        put(ctx.conn, k, body)
        tell(ctx.conn, ctx.order_id, body, ctx.now)
    return True


def forget_told(ctx: Ctx, topic: str) -> None:
    store(ctx.conn, key(ctx.order_id, f"told/{topic}"), None)


def record_error(ctx: Ctx, stage: str, error: str) -> None:
    """A failed external call inside a tick: one `queue_error` event and one message to the
    lead per distinct error, never an exception out of `tick`"""
    text = error.strip()[:500]
    with db.write(ctx.conn):
        k = key(ctx.order_id, "told/error")
        if get(ctx.conn, k) == text:
            return
        put(ctx.conn, k, text)
        events.append_for_order(ctx.conn, "queue_error", ctx.order_id, ts=ctx.now, stage=stage,
                                error=text)
        tell(ctx.conn, ctx.order_id, f"merge queue {stage} failed (retrying): {text}", ctx.now)


def clear_error(ctx: Ctx) -> None:
    if get(ctx.conn, key(ctx.order_id, "told/error")) is not None:
        store(ctx.conn, key(ctx.order_id, "told/error"), None)


def live_session(conn: sqlite3.Connection, task_id: str,
                 roles: tuple[str, ...] = ("worker", "integrator")) -> sqlite3.Row | None:
    marks = ", ".join("?" for _ in roles)
    states = ", ".join("?" for _ in LIVE_SESSION)
    return conn.execute(
        f"SELECT * FROM sessions WHERE task_id = ? AND role IN ({marks}) AND state IN"
        f" ({states}) ORDER BY created_at DESC, rowid DESC LIMIT 1",
        (task_id, *roles, *LIVE_SESSION)).fetchone()


def session_live(conn: sqlite3.Connection, session_id: str | None) -> bool:
    if not session_id:
        return False
    row = conn.execute("SELECT state FROM sessions WHERE session_id = ?",
                       (session_id,)).fetchone()
    return row is not None and row["state"] in LIVE_SESSION


# -- git, every call bounded --------------------------------------------------------------------


def git(*args: str, cwd: Path, check: bool = True, config: Sequence[str] = (),
        timeout: float = GIT_TIMEOUT_S) -> subprocess.CompletedProcess[str]:
    """`gitcmd.run` with a timeout: a hung git raises `GitError` (code 124), never blocks;
    a git killed by a signal raises too, `check` or not (its exit code is no answer)"""
    return gitcmd.run(*args, cwd=cwd, check=check, config=config, timeout=timeout)


def out(*args: str, cwd: Path, config: Sequence[str] = ()) -> str:
    return git(*args, cwd=cwd, config=config).stdout.strip()


def fetch(ctx: Ctx) -> None:
    git("fetch", "-q", "--prune", "origin", cwd=ctx.clone, timeout=GIT_REMOTE_TIMEOUT_S)


def push(ctx: Ctx, cwd: Path, *args: str) -> None:
    """The supervisor's push (its own pre-push hook: never the default branch), bounded"""
    prepush.ensure_hooks(ctx.home)
    git("push", *args, cwd=cwd, config=prepush.supervisor_config(ctx.home),
        timeout=GIT_REMOTE_TIMEOUT_S)


def rev(ctx: Ctx, ref: str) -> str | None:
    p = git("rev-parse", "-q", "--verify", f"{ref}^{{commit}}", cwd=ctx.clone, check=False)
    if p.returncode != 0:
        return None
    return p.stdout.strip() or None


def contains(ctx: Ctx, ancestor: str, tip: str) -> bool:
    """`ancestor` is reachable from `tip` (or equal to it)"""
    return git("merge-base", "--is-ancestor", ancestor, tip, cwd=ctx.clone,
               check=False).returncode == 0


def parents(ctx: Ctx, sha: str) -> list[str]:
    return out("rev-list", "--parents", "-n", "1", sha, cwd=ctx.clone).split()[1:]


def tree(ctx: Ctx, sha: str) -> str:
    return out("rev-parse", f"{sha}^{{tree}}", cwd=ctx.clone)


def clean_merge_tree(ctx: Ctx, a: str, b: str) -> str | None:
    """The tree a clean merge of `a` and `b` makes, or None on a conflict"""
    p = git("merge-tree", "--write-tree", "--no-messages", a, b, cwd=ctx.clone, check=False)
    return p.stdout.split()[0] if p.returncode == 0 and p.stdout.strip() else None


def cluster_ref(ctx: Ctx) -> str:
    return f"refs/remotes/origin/{ctx.branch}"


def default_ref(ctx: Ctx) -> str:
    return f"refs/remotes/origin/{ctx.default_branch}"


def refresh_lead(ctx: Ctx) -> None:
    """`clones.refresh_lead_checkout` with bounded git: guard, detach the lead's clone at the
    fetched integration head (the lead edits nothing)"""
    prepush.ensure_guard(ctx.clone, ctx.home)
    sha = rev(ctx, cluster_ref(ctx))
    if sha is None:
        return
    clones.tracked_settings(ctx.clone, sha)
    # the lead's tree keeps leaving out the roots its vendor does not load (`sparse`)
    sparse.apply(ctx.clone, harness.hidden_roots(ctx.order()["vendor"]))
    git("checkout", "-q", "--force", "--detach", sha, cwd=ctx.clone)


def aux_worktree(ctx: Ctx, name: str, sha: str) -> Path:
    """`wt/_sync` or `wt/_verify`, detached and clean at `sha` (whatever a crash left)"""
    if name not in ("_sync", "_verify"):
        raise ValueError(name)
    path = layout.worktrees_dir(ctx.cluster_id, ctx.home) / name
    listed = out("worktree", "list", "--porcelain", cwd=ctx.clone)
    registered = {str(Path(line[9:]).resolve()) for line in listed.splitlines()
                  if line.startswith("worktree ")}
    if str(path.resolve()) not in registered:
        if path.exists():
            shutil.rmtree(path)
        git("worktree", "prune", cwd=ctx.clone)
        path.parent.mkdir(parents=True, exist_ok=True)
        git("worktree", "add", "-q", "--force", "--detach", str(path), sha, cwd=ctx.clone)
    else:
        git("reset", "-q", "--hard", cwd=path)  # also ends a merge a crash left
        git("checkout", "-q", "--force", "--detach", sha, cwd=path)
    # no session runs here: all of the tree, even where the clone hides roots (`sparse`)
    sparse.apply(path, ())
    git("clean", "-q", "-ffdx", cwd=path)
    return path


def conflicted(cwd: Path) -> list[str]:
    text = out("diff", "--name-only", "--diff-filter=U", cwd=cwd)
    return sorted({line for line in text.splitlines() if line})


# -- the local test command: detached, credential-stripped -------------------------------------


def tests_dir(ctx: Ctx) -> Path:
    return layout.cluster_dir(ctx.cluster_id, ctx.home) / "tests"


def test_env(ctx: Ctx, scratch_home: Path) -> dict[str, str]:
    """The test command's environment: the supervisor's, less every credential and agent
    socket, with a scratch HOME (no user git or gh config), no credential helper, no system git
    config, and `origin`'s push URL pointing nowhere. Credential stripping, not a sandbox: the
    network stays on, and the code can still read any file the user can."""
    base = {k: v for k, v in gitcmd.env().items()
            if k not in TEST_ENV_DROP and not k.startswith(TEST_ENV_DROP_PREFIXES)}
    config = {"credential.helper": "", "remote.origin.pushurl": NO_PUSH_URL,
              "core.askPass": "", "core.sshCommand": "false"}
    env = {**base, "HOME": str(scratch_home), "XDG_CONFIG_HOME": str(scratch_home / ".config"),
           "GH_CONFIG_DIR": str(scratch_home / ".config" / "gh"), "GIT_TERMINAL_PROMPT": "0",
           "GIT_ASKPASS": shutil.which("false") or "/bin/false", "SSH_ASKPASS": "",
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "CI": "1",
           "GIT_CONFIG_COUNT": str(len(config))}
    for i, (k, v) in enumerate(config.items()):
        env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"] = k, v
    return env


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:  # a zombie child of this process is not alive
        done, _ = os.waitpid(pid, os.WNOHANG)
        return done == 0
    except ChildProcessError:
        return True


def kill_tests(ctx: Ctx) -> None:
    """Stop the order's running test command, if any, and forget it"""
    run = get(ctx.conn, key(ctx.order_id, "tests"))
    if run and run.get("pid") and _alive(int(run["pid"])):
        try:
            os.killpg(int(run["pid"]), signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    store(ctx.conn, key(ctx.order_id, "tests"), None)


def start_tests(ctx: Ctx, pr: int, sha: str, command: str, deadline: float) -> None:
    """Start `command` detached in `wt/_verify` at `sha` (one per order), recorded in meta"""
    kill_tests(ctx)
    wt = aux_worktree(ctx, "_verify", sha)
    root = tests_dir(ctx)
    scratch = root / "home"
    if scratch.exists():
        shutil.rmtree(scratch)
    (scratch / ".config" / "gh").mkdir(parents=True)
    log, exit_file = root / f"pr-{pr}-{sha[:12]}.log", root / f"pr-{pr}-{sha[:12]}.exit"
    exit_file.unlink(missing_ok=True)
    plain_env = {**test_env(ctx, scratch), "PWD": str(wt)}
    plain_argv = [
        "sh",
        "-c",
        'sh -c "$1"; echo $? > "$2"',
        "cluster-test",
        command,
        str(exit_file),
    ]
    scoped_env = dict(plain_env)
    for var in ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS"):
        if var in os.environ:
            scoped_env[var] = os.environ[var]
    scoped_argv = [
        "sh",
        "-c",
        'unset DBUS_SESSION_BUS_ADDRESS XDG_RUNTIME_DIR; sh -c "$1"; echo $? > "$2"',
        "cluster-test",
        command,
        str(exit_file),
    ]
    proc = resources.popen_scoped(
        ctx.home,
        plain_argv=plain_argv,
        plain_env=plain_env,
        scoped_argv=scoped_argv,
        scoped_env=scoped_env,
        log_path=log,
        log_mode="wb",
        kind="test",
        cwd=wt,
        stdin=subprocess.DEVNULL,
        start_new_session=True,
    )
    store(ctx.conn, key(ctx.order_id, "tests"),
          {"pr": pr, "sha": sha, "pid": proc.pid, "log": str(log), "exit_file": str(exit_file),
           "deadline": deadline, "started": ctx.now})


#: Bounded tail read for local test logs (CLI `status`/`doctor` only, never UI)
TEST_TAIL_LINES = 15
TEST_TAIL_MAX_CHARS = 4000
TEST_TAIL_READ_BYTES = 65536


def _read_tail(log: Path, lines: int = TEST_TAIL_LINES,
               max_chars: int = TEST_TAIL_MAX_CHARS) -> str:
    """Last `lines` lines of `log` (bounded read and char cap); empty string if unreadable"""
    try:
        with open(log, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - TEST_TAIL_READ_BYTES))
            raw = f.read()
    except OSError:
        return ""
    text = raw.decode("utf-8", errors="replace").strip()
    out = "\n".join(text.splitlines()[-lines:])
    return out[-max_chars:] if len(out) > max_chars else out


def _record_last_test_run(ctx: Ctx, run: dict[str, Any], state: str, tail_text: str) -> None:
    """Persist a bounded summary of a red or timed-out local test run in `meta`"""
    started = float(run.get("started") or ctx.now)
    deadline = float(run.get("deadline") or ctx.now)
    store(ctx.conn, key(ctx.order_id, "last_test_run"), {
        "pr": int(run["pr"]),
        "sha": str(run.get("sha") or ""),
        "state": state,
        "started_at": started,
        "elapsed_s": round(max(0.0, ctx.now - started), 1),
        "deadline": deadline,
        "tail": tail_text[-TEST_TAIL_MAX_CHARS:],
    })


def poll_tests(ctx: Ctx, pr: int, sha: str) -> tuple[str, str] | None:
    """The recorded run for (`pr`, `sha`): (`green` | `red` | `timeout` | `pending`, the log's
    last lines), or None if no run for that head is recorded"""
    run = get(ctx.conn, key(ctx.order_id, "tests"))
    if not run or run.get("pr") != pr or run.get("sha") != sha:
        return None
    exit_file, log = Path(run["exit_file"]), Path(run["log"])

    if exit_file.exists():
        code = exit_file.read_text().strip()
        if code:
            tail_text = _read_tail(log)
            state = "green" if code == "0" else "red"
            store(ctx.conn, key(ctx.order_id, "tests"), None)
            if state == "red":
                _record_last_test_run(ctx, run, "red", tail_text)
            else:
                last = get(ctx.conn, key(ctx.order_id, "last_test_run"))
                if isinstance(last, dict) and last.get("pr") == pr:
                    store(ctx.conn, key(ctx.order_id, "last_test_run"), None)
            return state, tail_text
    if ctx.now > float(run["deadline"]):
        kill_tests(ctx)
        tail_text = _read_tail(log)
        _record_last_test_run(ctx, run, "timeout", tail_text)
        return "timeout", f"test command still running at the CI deadline\n{tail_text}"
    if not _alive(int(run["pid"])) and not exit_file.exists():
        store(ctx.conn, key(ctx.order_id, "tests"), None)
        tail_text = _read_tail(log)
        _record_last_test_run(ctx, run, "red",
                              tail_text or "the test runner ended without an exit status")
        return "red", f"the test runner ended without an exit status\n{tail_text}"
    return "pending", ""


def ci_timeout_prs(conn: sqlite3.Connection, order_id: str) -> list[dict[str, Any]]:
    """PRs paused on `ci_timeout` for `order_id`: `[{pr, sha, checked}]`, newest checked first"""
    prefix = key(order_id, "ci_timeout/")
    rows = conn.execute("SELECT key, value FROM meta WHERE substr(key, 1, ?) = ?",
                        (len(prefix), prefix)).fetchall()
    out: list[dict[str, Any]] = []
    for k, raw in rows:
        tail_key = k[len(prefix):]
        try:
            pr = int(tail_key)
            rec = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if isinstance(rec, dict):
            out.append({"pr": pr, "sha": str(rec.get("sha") or ""),
                        "checked": float(rec.get("checked") or 0.0)})
    out.sort(key=lambda r: (-r["checked"], r["pr"]))
    return out


def local_test_run(conn: sqlite3.Connection, order_id: str, now: float | None = None, *,
                   cluster_home: Path | None = None) -> dict[str, Any] | None:
    """Read-only summary of the active or most recent failed/timed-out local test run for
    `order_id` (only when `local_tests` is enabled): `{pr, sha, state, started_at, elapsed_s,
    deadline, tail}`. Never exposes log file paths; CLI `status`/`doctor` only"""
    if not get(conn, key(order_id, "local_tests")):
        return None
    ts = db.now() if now is None else now
    run = get(conn, key(order_id, "tests"))
    if isinstance(run, dict) and run.get("pr") is not None:
        started = float(run.get("started") or ts)
        deadline = float(run.get("deadline") or ts)
        state = "running"
        exit_raw = run.get("exit_file")
        if isinstance(exit_raw, str) and exit_raw:
            try:
                code = Path(exit_raw).read_text().strip()
            except OSError:
                code = ""
            if code:
                state = "green" if code == "0" else "red"
        if state == "running" and ts > deadline:
            state = "timeout"
        log_raw = run.get("log")
        tail_text = _read_tail(Path(log_raw)) if isinstance(log_raw, str) and log_raw else ""
        return {
            "pr": int(run["pr"]),
            "sha": str(run.get("sha") or ""),
            "state": state,
            "started_at": started,
            "elapsed_s": round(max(0.0, ts - started), 1),
            "deadline": deadline,
            "tail": tail_text,
        }
    last = get(conn, key(order_id, "last_test_run"))
    if isinstance(last, dict) and last.get("pr") is not None and last.get("state") in (
            "red", "timeout"):
        return {
            "pr": int(last["pr"]),
            "sha": str(last.get("sha") or ""),
            "state": str(last["state"]),
            "started_at": (float(last["started_at"])
                           if last.get("started_at") is not None else None),
            "elapsed_s": (float(last["elapsed_s"])
                          if last.get("elapsed_s") is not None else None),
            "deadline": (float(last["deadline"])
                         if last.get("deadline") is not None else None),
            "tail": str(last.get("tail") or "")[-TEST_TAIL_MAX_CHARS:],
        }
    # fallback for PRs already paused on `ci_timeout` before `last_test_run` existed
    paused = ci_timeout_prs(conn, order_id)
    if not paused:
        return None
    row = conn.execute("SELECT cluster_id FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if row is None:
        return None
    item = paused[0]
    sha = item["sha"]
    if not sha:
        return None
    try:
        log = layout.cluster_dir(row["cluster_id"], cluster_home) / "tests" / (
            f"pr-{item['pr']}-{sha[:12]}.log")
    except Exception:  # noqa: BLE001 - malformed cluster_id never crashes status/doctor
        return None
    if not log.is_file():
        return None
    return {
        "pr": item["pr"],
        "sha": sha,
        "state": "timeout",
        "started_at": None,
        "elapsed_s": None,
        "deadline": None,
        "tail": _read_tail(log),
    }


def short(sha: str | None) -> str:
    return (sha or "")[:12]

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
