# cluster hook protocol 1
"""`cluster agy-holder <dir>`: the one process that holds an agy session (docs/vendors.md 4.1)

It exists only because agy has no daemon and ACP is stdio. It holds the session directory's
lock for its whole life (the session's liveness), runs ONE `agy acp --gemini-dir <dir>/gemini`
in the session's tree and speaks ACP to it:

- start: the hook and the permission rules into the gemini dir (their hashes kept); refuse
  a tree where agy would load a customization root (`vendor_files_in_tree`, `agy.found_roots`);
  the version must have a passing self-test verdict, read only, never run here
  (`agy_unverified`, which pauses the order); `initialize` must advertise `loadSession` and
  report the version that verdict is for;
  `session/new` with the role prompt (`_meta.antigravity.systemPrompt.append`), or
  `session/load` of the stored conversation; mode, model and thought level set again after
  every load;
- each inbox message becomes a `session/prompt`, sent at once even mid-turn (agy injects it);
  before each one the roots and the two config files are checked again;
- every `session/request_permission` is answered by the guard in-process (`agy.permission`,
  under the hook's deadline): allowed only on an explicit allow, everything else rejected
  (gate 2). An allow holds for that turn, that call id and that tool only;
- each tool call is checked as its result arrives: one that ran without the holder's allow and
  a hook entry ends agy at once. A call of a tool of no permission kind (`manage_task`,
  `update_steps`: agy 1.6.0 asks neither gate for them) is judged then by the check the hook
  would have run (`judge_unasked`): passed, it is allowed after the fact (`post_allow` in
  `hooks.log`); refused or unreadable, it ends agy like any other;
- the update stream goes to the canonical transcript; each completed tool call runs the
  canonical PostToolUse in-process (hook activity, touched paths, mail: delivered mail is
  prompted, which agy injects into the running turn);
- the last `session/prompt` response ends the turn: its per-turn usage into the transcript,
  then the per-turn check (every tool call that ran had the holder's allow and a hook entry),
  the roots and the config files, then the canonical Stop. A prompt answered with an error
  ends the turn as failed (`agy_turn_failed`);
- a failed check, at any point (a turn's end, a late call, a stop, agy's exit, an error):
  the failure is recorded once (`record_failure`, the first one wins), agy's process group is
  killed at once, and the order is paused (`pause`, retried; what could not be paused is left
  as `pause_pending` in `state.json` for the supervisor);
- a silent turn (a prompt pending, no progress from agy for `turn_silence_s`, or
  `turn_tool_silence_s` with a tool call not ended): `session/cancel`, which keeps the
  conversation, then, on agy's `cancelled`, one prompt to continue; the limit doubles for
  each recovery of the same silence (`watch`). agy that does not answer the cancel is ended
  (`agy_unresponsive`, a session failure);
- stop (the `stop` file or SIGTERM): `session/cancel`, a short wait, close agy's stdin,
  SIGTERM to agy, and only last SIGKILL to agy's process group. A turn cut short there (a
  failure, a pause, a stop agy did not answer) still gets its assistant entry: the usage agy
  reported before it ended (`cut_turn`).

It does not restart agy: when agy exits, the holder exits; the supervisor starts a new one,
which loads the conversation. It signals no process outside agy's process group. The lock is
the holder's alone (agy passes inherited fds on to its tools); before it starts agy, the
holder ends what is left of the previous holder's agy (`agy.reap_agy`), so one gemini dir
never has two agy.
"""

import contextlib
import fcntl
import hashlib
import json
import os
import queue
import signal
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any

from . import agy

#: How often the main loop looks at the inbox and the stop file
POLL_S = 0.1
#: How long a setup request may take (initialize, new, load, set_config_option)
SETUP_TIMEOUT_S = 90.0
#: Stop: after `session/cancel`, after closing stdin, after SIGTERM
CANCEL_WAIT_S = 5.0
EXIT_WAIT_S = 5.0
TERM_WAIT_S = 5.0
#: A cut turn: how long the answers agy sent before it ended are read
DRAIN_WAIT_S = 2.0
#: Gate 2's guard decision has the hook's deadline: past it the call is rejected
GATE_DEADLINE_S = 8.0
#: How long a pause is retried (a busy store) before it is left to the supervisor
PAUSE_RETRY_S = 30.0
PAUSING = agy.PAUSING
#: A silent turn (docs/vendors.md 4.1): a prompt pending, no tool call of the turn
#: unfinished (`TURN_TOOL_SILENCE_S` covers unfinished calls), and no progress from agy
#: (`PROGRESS`, a permission request) for this long. agy's model request has no deadline of
#: its own: a network drop left one waiting for hours (it ended only when agy's own read
#: gave up). `launch.json`'s `turn_silence_s` overrides it
TURN_SILENCE_S = 600.0
#: The same with a tool call of the turn not ended: agy moves a shell call to the background
#: after its `WaitMsBeforeAsync` (10 s or less) and the model then waits on it with nothing
#: to say, so a long build or test run is silence that is work; past this, it is a hang
#: too. `turn_tool_silence_s` overrides it
TURN_TOOL_SILENCE_S = 3600.0
#: Each recovery of the same silence doubles the limit, up to this: a network still down is
#: not cancelled every few minutes. agy's progress (text, a tool call) resets it
TURN_SILENCE_CAP_S = 3600.0
#: How long agy has to answer the recovery's `session/cancel` (agy 1.5.28 answers at once,
#: even with its model request hung); past it agy is ended. `turn_cancel_wait_s` overrides it
TURN_CANCEL_WAIT_S = 30.0
#: The prompt after a recovery (agy keeps the conversation through a cancel)
CONTINUE_MARK = "Continue where you left off."
CONTINUE = ("The cluster cancelled your turn: agy had made no progress for {quiet} (a model"
            " request a network drop interrupted waits with no deadline). Your conversation"
            " is intact; a command you left running may have been stopped. " + CONTINUE_MARK)
#: How long a recovery's event may wait for a busy store before it is dropped (the hook's
#: own budget); the cancel has gone out before it
RECORD_BUSY_S = 2.0
#: Updates that are agy's progress in a turn, the only ones that restart the silence's clock
#: (`usage_update`, `session_info_update` and a prompt's answer are not: agy sends them with
#: its model request hung, or at once for mail it queues)
PROGRESS = frozenset({"agent_message_chunk", "agent_thought_chunk", "tool_call",
                      "tool_call_update", "plan"})
#: Tool-call statuses that end a call (`cancelled` included for cancelled/aborted calls)
TERMINAL = frozenset({"completed", "failed", "cancelled"})
#: Minimum interval between progress-only `last_progress_at` writes to `state.json`
#: (state transitions write at once)
PROGRESS_FLUSH_S = 5.0


class Failure(Exception):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}")
        self.code, self.detail = code, detail


class Acp:
    """A JSON-RPC client of one `agy acp` child: one JSON object per line each way. agy runs
    in its own process group and gets no fd but its stdio (it passes what it inherits on to
    its tools' processes, docs/vendors.md 4.4)"""

    def __init__(self, argv: list[str], cwd: str, env: Mapping[str, str], stderr: IO[Any]):
        self.p = subprocess.Popen(argv, cwd=cwd, env=dict(env), stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=stderr, text=True, bufsize=1,
                                  start_new_session=True)
        self.inbox: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self.next_id = 0
        self.lock = threading.Lock()
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self) -> None:
        assert self.p.stdout is not None
        for line in self.p.stdout:
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if isinstance(msg, dict):
                self.inbox.put(msg)
        self.inbox.put(None)  # EOF

    def send(self, obj: dict[str, Any]) -> None:
        """One message; agy gone (a closed pipe) is `agy_exited`"""
        assert self.p.stdin is not None
        with self.lock:
            try:
                self.p.stdin.write(json.dumps({"jsonrpc": "2.0", **obj}) + "\n")
                self.p.stdin.flush()
            except (OSError, ValueError) as e:
                raise Failure("agy_exited", f"agy is gone ({type(e).__name__})") from None

    def request(self, method: str, params: dict[str, Any]) -> int:
        self.next_id += 1
        self.send({"id": self.next_id, "method": method, "params": params})
        return self.next_id

    def close_stdin(self) -> None:
        try:
            assert self.p.stdin is not None
            self.p.stdin.close()
        except (OSError, ValueError):
            pass


class Holder:
    def __init__(self, d: Path) -> None:
        self.d = d
        self.spec = agy._read(d / "launch.json")
        self.state = agy._read(d / "state.json")
        earlier = self.state.pop("failure", None)  # a previous holder's: kept, never reused
        if earlier:
            self.state["earlier_failure"] = earlier
        self.acp: Acp | None = None
        self.sid: str | None = None
        self.pending: set[int] = set()  # session/prompt requests not answered yet
        self.waiting: dict[int, Any] = {}  # setup requests' responses
        self.turn: dict[str, Any] = {}
        self.turn_no = 0
        self.stopping = False
        self._owner_gone = False
        self.loading = False  # inside session/load: its updates are the replay
        # every tool call id seen, with the turn it was first seen in; and the permission
        # requests answered: (turn, id, tool name)
        self.first_seen: dict[str, int] = {}
        self.allowed: set[tuple[int, str, str]] = set()
        self.rejected: set[tuple[int, str, str]] = set()
        self.hooks_mark: dict[int, int] = {}  # hooks.log lines before each turn
        self.config_hash: dict[str, str] = {}
        self.verified: str | None = None  # the agy version the self-test verdict is for
        # the silent-turn watch: when agy last made progress, the recoveries of this silence,
        # and the recovery's cancel not answered yet
        self.heard = time.monotonic()
        self.silences = 0
        self.cancel_at: float | None = None
        self.cancel_quiet = 0.0
        self.cancel_limit = 0.0
        self._progress_written_mono = 0.0
        # calls still running when their turn ended (a cancelled turn, an async background
        # command, or a permission request whose ending update arrives after the turn): each
        # one's later `tool_call_update`s (never a new start) are late, until its ending one
        self.unfinished: set[str] = set()
        # bounded per-node subagent tracking (S5, S12): per-turn resets at turn end;
        # per-session and known child conversations persist in state.json across restarts
        self.subagents_turn = 0
        raw_sess = self.state.get("subagents_session")
        self.subagents_session = (
            raw_sess if isinstance(raw_sess, int) and not isinstance(raw_sess, bool)
            and raw_sess >= 0 else 0
        )
        raw_children = self.state.get("child_conversations")
        self.child_conversations: set[str] = (
            {x for x in raw_children if isinstance(x, str) and x}
            if isinstance(raw_children, list) else set()
        )
        # calls that have already reported a terminal status (`TERMINAL`)
        self.finished: set[str] = set()
        # calls still unfinished when a recovery sent `session/cancel`: maps call id to
        # `{"turn": int, "has_dict": bool, "raw": Any}` so a duplicate cancel/abort +
        # subprocess-exit `failed`/`cancelled` update across the cancel/continue boundary is
        # handled as late without ever allowing a second `completed` or distinct command output
        self.cancelled_in_flight: dict[str, dict[str, Any]] = {}
        # first-seen tool name per call id (a late `tool_call_update` may omit `name`)
        self.call_names: dict[str, str] = {}
        # every distinct `rawInput` agy reported per call id: a call of a tool of no
        # permission kind that ran unasked is judged on each (`judge_after`)
        self.call_inputs: dict[str, list[Any]] = {}
        # the calls allowed after the fact (`judge_after`): (turn, id, tool name)
        self.post_allowed: set[tuple[int, str, str]] = set()

    # -- state and transcript

    def save(self, **fields: Any) -> None:
        self.state.update(fields)
        agy._write(self.d / "state.json", self.state)

    def _active_tool(self) -> tuple[bool, str | None, float | None]:
        """(any_unfinished, safe_tool_name, started_at) across unfinished calls of this turn"""
        tools = self.turn.get("tools") if isinstance(self.turn, dict) else None
        if not isinstance(tools, dict):
            return False, None, None
        unfinished = [t for t in tools.values()
                      if isinstance(t, dict) and t.get("status") not in TERMINAL]
        if not unfinished:
            return False, None, None
        latest = max(unfinished, key=lambda t: float(t.get("started_at") or 0.0))
        name = agy.safe_tool_name(latest.get("name"))
        raw_since = latest.get("started_at")
        since = (float(raw_since)
                 if name is not None and isinstance(raw_since, int | float)
                 and not isinstance(raw_since, bool) else None)
        return True, name, since

    def _sync_phase(self, *, progress: bool = False, phase: str | None = None,
                    force: bool = False) -> None:
        """Persist non-secret live turn-phase metadata into `state.json` on transitions, or
        throttled (`PROGRESS_FLUSH_S`) for progress-only updates"""
        if phase is None:
            if self.cancel_at is not None:
                phase = "cancelling"
            elif not self.pending or not self.turn:
                phase = "idle"
            else:
                running, _, _ = self._active_tool()
                phase = "running_tool" if running else "waiting_model"
        if phase == "running_tool":
            _, active_tool, active_tool_since = self._active_tool()
        else:
            active_tool, active_tool_since = None, None
        core: dict[str, Any] = {
            "phase": phase,
            "active_tool": active_tool,
            "active_tool_since": active_tool_since,
            "silent_recoveries": 0 if phase == "idle" else self.silences,
        }
        changed = any(self.state.get(k) != v for k, v in core.items())
        now_mono = time.monotonic()
        if changed or force:
            if progress or self.state.get("last_progress_at") is None:
                core["last_progress_at"] = time.time()
                self._progress_written_mono = now_mono
            self.save(**core)
        elif progress and now_mono - self._progress_written_mono >= PROGRESS_FLUSH_S:
            self._progress_written_mono = now_mono
            self.save(last_progress_at=time.time())

    def record(self, entry: dict[str, Any]) -> None:
        path = Path(self.spec["transcript"])
        path.parent.mkdir(parents=True, exist_ok=True)
        entry = {**entry, "timestamp": datetime.now(UTC).isoformat()}
        with open(path, "a") as f:
            f.write(json.dumps(entry) + "\n")

    def env(self) -> dict[str, str]:
        s = self.spec
        return agy.identity_env(s["cluster_home"], s["session_id"], s["role"], s["branch"],
                                s["user_home"], s.get("guard") or {}, s.get("dir"))

    def hook(self, event: str, extra: dict[str, Any]) -> str:
        """The canonical hook `event` in-process (PostToolUse, Stop); its stdout"""
        import io

        from .. import hook

        payload = {"hook_event_name": event, "session_id": self.sid, "cwd": self.spec["cwd"],
                   "transcript_path": self.spec["transcript"],
                   "agent_type": f"cluster-{self.spec['role']}", **extra}
        out, err = io.StringIO(), io.StringIO()
        hook.run([event], json.dumps(payload), self.env(), out, err,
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
        """A failed check: recorded, agy's process group killed at once, the order paused"""
        first = self.record_failure(code, detail)
        self.stopping = True
        self.kill_agy()
        if first and code in PAUSING:
            self.pause_retried(code, detail)

    def kill_agy(self) -> None:
        if self.acp is not None:
            try:
                os.killpg(self.acp.p.pid, signal.SIGKILL)
            except OSError:
                pass

    def pause_retried(self, reason: str, detail: str) -> None:
        """`pause`, retried for `PAUSE_RETRY_S`; never changes the recorded failure. Still
        failing: `pause_pending` in `state.json`, which the supervisor acts on
        (`agy.pending_pause`); done: `pause_done`"""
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
                    print(f"agy-holder: pause failed: {e}", file=sys.stderr)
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
                                            failure_id=agy.failure_id(
                                                self.state.get("failure") or {}),
                                            session_id=self.spec["session_id"], rule=reason,
                                            tool=None, detail=detail[:300])
        finally:
            conn.close()

    # -- setup

    def call(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        """A setup request, answered while everything else is handled"""
        assert self.acp is not None
        i = self.acp.request(method, params)
        deadline = time.monotonic() + SETUP_TIMEOUT_S
        while i not in self.waiting:
            if self.stopping or (self.d / "stop").exists():
                raise Failure("start_failed", f"{method}: holder stopping")
            if time.monotonic() >= deadline:
                raise Failure("start_failed", f"{method}: no answer from agy")
            self.step(0.2)
        msg = self.waiting.pop(i)
        if "error" in msg:
            raise Failure(_error_code(msg["error"]), f"{method}: {json.dumps(msg['error'])}")
        return msg.get("result") or {}

    def roots_check(self) -> None:
        """No customization root where agy would load one (`agy.found_roots`: the tree's
        top level, and its parents up to the repository root): at start, before every prompt
        and at the end of every turn (a tracked one can arrive by checkout or merge, which no
        hook sees). One is `vendor_files_in_tree`: agy ends and the order pauses. A repository
        that tracks one is refused, with no allowance"""
        try:
            found = agy.found_roots(self.spec["cwd"])
        except OSError as e:
            raise Failure("start_failed", f"the tree cannot be listed: {e}") from None
        if found:
            raise Failure("vendor_files_in_tree", f"agy would load {found}; a repository "
                          "that tracks one cannot run on agy (remove it, then resume)")

    def config_files(self) -> dict[str, Path]:
        g = agy.gemini_dir(self.d)
        return {"hooks": g / "config" / "hooks.json",
                "settings": g / "antigravity-cli" / "settings.json"}

    def config_check(self) -> None:
        """The hook and the permission rules are what the holder wrote (agy reloads them),
        and agy's shells' `ZDOTDIR` is still an empty directory: a startup file planted
        there would run before every later command, unguarded"""
        for name, path in self.config_files().items():
            try:
                got = hashlib.sha256(path.read_bytes()).hexdigest()
            except OSError:
                got = "missing"
            if got != self.config_hash.get(name):
                raise Failure("agy_config_changed", f"{path} is not what the holder wrote")
        z = self.d / agy.ZDOTDIR
        try:
            real = stat.S_ISDIR(os.lstat(z).st_mode)  # a link is never followed
            empty = real and not os.listdir(z)
        except OSError:
            real = empty = False
        if not empty:
            raise Failure("agy_config_changed", f"{z} is no longer an empty directory")

    def consistency(self) -> None:
        """The holder's own checks, before every prompt, after every tool call's result and
        at every turn's end: no customization root agy would load, and its configuration as
        written. They see what no guard can judge from a command line (an archive extracted,
        a checkout, a link made to the tree's top)"""
        self.roots_check()
        self.config_check()

    def setup(self) -> None:
        from .. import build

        ver, commit = build.installed()
        self.state["version"] = ver
        self.state["commit"] = commit
        s = self.spec
        tree = Path(s["cwd"])
        self.roots_check()
        g = agy.gemini_dir(self.d)
        (g / "config").mkdir(parents=True, exist_ok=True)
        (g / "antigravity-cli").mkdir(parents=True, exist_ok=True)
        (self.d / agy.WRAPPER_DENIED).mkdir(exist_ok=True)  # the hook's wrapper writes there
        files = self.config_files()
        for name, text in (("hooks", agy.hooks_json(s)), ("settings", json.dumps(agy.SETTINGS))):
            files[name].write_text(text)
            self.config_hash[name] = hashlib.sha256(text.encode()).hexdigest()
        from .. import guards

        # PATH keeps no entry the session may write (the guard's own write area)
        env = agy.session_env(os.environ, self.d, s["cluster_home"],
                              guards.context(self.env(), s["cwd"]))
        # the identity the `cluster` verbs a session runs see (only a mismatch is refused)
        env.update({k: v for k, v in self.env().items() if k in (
            "CLUSTER_HOME", "CLUSTER_SESSION", "CLUSTER_ROLE", "CLUSTER_BRANCH")})
        from . import agy_selftest

        # the kept verdict only: the self-test runs outside a start (the supervisor's)
        check_env = {**env, "PATH": os.environ.get("PATH", os.defpath)}
        status, why, self.verified = agy_selftest.check(check_env, Path(s["cluster_home"]))
        if status != "passed":
            raise Failure("agy_unverified", why or status)
        if s.get("allow_subcluster") is True:
            sub_status, sub_why, _ = agy_selftest.check(
                check_env, Path(s["cluster_home"]), subcluster=True)
            if sub_status != "passed":
                raise Failure("agy_subcluster_unverified", sub_why or sub_status)
        # the agy of a holder that died (SIGKILL) may still run, with its async commands:
        # ended before a second agy starts on the same gemini dir
        if not agy.reap_agy(self.d):
            raise Failure("agy_still_running", "the agy of an earlier holder did not end")
        if self.stopping or (self.d / "stop").exists():
            raise Failure("start_failed", "setup: holder stopping")
        cli_exe = agy.harness.resolve_cli(
            agy.CLI, os.environ.get("PATH", os.defpath), env["PATH"])
        self.acp = Acp([cli_exe, "acp", "--gemini-dir", str(g), agy.NO_DEFAULTS], str(tree),
                       env, open(self.d / "agy.stderr", "ab"))
        # recorded (one atomic write) before agy gets any request: the next holder or a stop
        # must be able to tell this agy's group, and a group it cannot tell is ended
        started = None
        for _ in range(5):
            started = agy.start_time(self.acp.p.pid)
            if started is not None:
                break
            time.sleep(0.1)
        self.save(pid=os.getpid(),
                  pid_started=self.state.get("pid_started") or agy.start_time(os.getpid()),
                  version=ver, commit=commit, agy_pgid=self.acp.p.pid,
                  agy_started=started, status="starting")
        if started is None:
            # the holder's own child: killed and waited for (a group of the holder's own
            # zombie never empties for `reap_agy`)
            self.kill_agy()
            with contextlib.suppress(subprocess.TimeoutExpired):
                self.acp.p.wait(5)
            raise Failure("agy_unrecorded", "the start time of the agy just started could not "
                          "be read; it was ended")
        init = self.call("initialize", {"protocolVersion": 1, "clientCapabilities": {
            "fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False},
            "clientInfo": {"name": "cluster", "version": "1"}})
        if not (init.get("agentCapabilities") or {}).get("loadSession"):
            raise Failure("agy_unverified", "initialize does not advertise loadSession")
        got = (init.get("agentInfo") or {}).get("version")
        if got != self.verified:
            raise Failure("agy_unverified", f"agy reports version {got!r}; the self-test "
                          f"verdict is for {self.verified}")
        meta = {"antigravity": {"systemPrompt": {"append": s["system_prompt"]}}}
        conv = self.state.get("conversation_id")
        if conv:
            self.loading = True
            try:
                self.call("session/load", {"sessionId": conv, "cwd": s["cwd"],
                                           "mcpServers": [], "_meta": meta})
            finally:
                self.loading = False
            self.sid = conv
        else:
            got = self.call("session/new", {"cwd": s["cwd"], "mcpServers": [], "_meta": meta})
            self.sid = str(got.get("sessionId") or "")
            if not self.sid:
                raise Failure("start_failed", "session/new gave no session id")
        for key, value in (("mode", "default"), ("model", s["model"]),
                           ("thought_level", s["effort"])):
            self.call("session/set_config_option", {"sessionId": self.sid, "configId": key,
                                                    "value": value})
        extra_state: dict[str, Any] = {}
        if s.get("allow_subcluster") is True:
            extra_state["subagents_session"] = self.subagents_session
            extra_state["subagents_turn"] = 0
            extra_state["child_conversations"] = sorted(self.child_conversations)
        now_wall = time.time()
        self._progress_written_mono = time.monotonic()
        self.save(conversation_id=self.sid, status="idle", ready_at=now_wall,
                  phase="idle", active_tool=None, active_tool_since=None,
                  last_progress_at=now_wall, silent_recoveries=0, **extra_state)

    # -- the loop

    def step(self, timeout: float) -> None:
        assert self.acp is not None
        try:
            msg = self.acp.inbox.get(timeout=timeout)
        except queue.Empty:
            return
        if msg is None:
            raise Failure("agy_exited", f"agy exited ({self.acp.p.poll()})")
        if "method" in msg and "id" in msg:
            self.on_request(msg)
        elif "method" in msg:
            if msg["method"] == "session/update":
                self.on_update((msg.get("params") or {}).get("update") or {})
        elif msg.get("id") in self.pending:
            self.on_prompt_done(msg)
        elif isinstance(msg.get("id"), int):
            self.waiting[msg["id"]] = msg

    def run(self) -> None:
        self.setup()
        while True:
            if self.stopping or (self.d / "stop").exists():
                return
            # the inbox waits while a recovery's cancel is unanswered: a prompt sent then
            # would outlive the cancelled turn and hold it open
            if not self.stopping and self.cancel_at is None:
                self.drain_inbox()
            self.step(POLL_S)
            self.watch()

    def drain_inbox(self) -> None:
        """Each `*.msg`, a regular file read without following a link, is taken (renamed)
        before it is prompted: a crash never prompts it twice"""
        inbox = self.d / "inbox"
        for f in sorted(inbox.glob("*.msg")) if inbox.is_dir() else []:
            taken = f.with_suffix(".taken")
            try:
                os.rename(f, taken)
                fd = os.open(taken, os.O_RDONLY | os.O_NOFOLLOW)
            except OSError:
                _discard(taken)
                continue
            try:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    continue
                with os.fdopen(fd, closefd=False) as fh:
                    text = fh.read()
            except (OSError, ValueError):
                continue
            finally:
                os.close(fd)
                _discard(taken)
            self.prompt(text)

    def prompt(self, text: str) -> None:
        assert self.acp is not None
        self.consistency()
        if not self.pending:
            self.heard = time.monotonic()  # a turn's silence counts from its first prompt
            self.turn_no += 1
            self.subagents_turn = 0
            self.turn = {"tools": {}, "text": [], "usage": {}, "failure": None,
                         "no": self.turn_no}
            self.sweep_hook_calls()
            self.hooks_mark[self.turn_no] = len(self.hook_entries())
            extra = ({"subagents_turn": 0} if self.spec.get("allow_subcluster") is True else {})
            now_wall = time.time()
            self._progress_written_mono = time.monotonic()
            self.save(status="busy", phase="waiting_model", active_tool=None,
                      active_tool_since=None, last_progress_at=now_wall,
                      silent_recoveries=self.silences, **extra)
        self.record({"type": "user", "message": {"role": "user", "content": text}})
        self.pending.add(self.acp.request("session/prompt", {
            "sessionId": self.sid, "prompt": [{"type": "text", "text": text}]}))

    # -- a silent turn

    def limit(self, key: str, default: float) -> float:
        """A positive number of seconds from `launch.json`, else the default"""
        v = self.spec.get(key)
        if isinstance(v, int | float) and not isinstance(v, bool) and v > 0:
            return float(v)
        return default

    def silence_limit(self) -> float:
        base = self.limit("turn_silence_s", TURN_SILENCE_S)
        return min(base * 2 ** self.silences, max(base, TURN_SILENCE_CAP_S))

    def watch(self) -> None:
        """A silent turn is cancelled through ACP (`session/cancel`, agy's own way to end a
        turn; it keeps the conversation); its end prompts the session to continue
        (`end_turn`). With a tool call of the turn not ended yet the limit is
        `turn_tool_silence_s`: a call agy runs in the background is work the model waits on.
        The cancel goes out before anything is recorded. agy that does not answer it within
        `turn_cancel_wait_s` is ended: `agy_unresponsive`, a session failure the supervisor
        resumes (a new holder loads the conversation)"""
        if not self.pending or self.stopping or self.acp is None or not self.turn:
            return
        now = time.monotonic()
        if self.cancel_at is not None:
            waited = now - self.cancel_at
            if (waited >= self.limit("turn_cancel_wait_s", TURN_CANCEL_WAIT_S)
                    and self.acp.inbox.empty()):
                self.recovered("restart", now - self.heard, self.cancel_limit)
                raise Failure("agy_unresponsive", f"agy did not answer session/cancel within "
                              f"{waited:.0f}s of a silent turn")
            return
        quiet, limit = now - self.heard, self.silence_limit()
        if any(t.get("status") not in TERMINAL
               for t in self.turn["tools"].values()):
            limit = max(limit, self.limit("turn_tool_silence_s", TURN_TOOL_SILENCE_S))
        if quiet < limit:
            return
        in_flight = ({k for k, c in self.turn["tools"].items()
                      if c.get("status") not in TERMINAL} | self.unfinished)
        self.acp.send({"method": "session/cancel", "params": {"sessionId": self.sid}})
        for k in in_flight:
            self.cancelled_in_flight[k] = {"turn": self.turn_no, "has_dict": False, "raw": None}
        self.recovered("cancel", quiet, limit)
        self.cancel_at, self.cancel_quiet, self.cancel_limit = time.monotonic(), quiet, limit
        self._sync_phase(progress=True)

    def recovered(self, action: str, quiet: float, limit: float) -> None:
        """A recovery of a silent turn: the transcript, stderr, and one `turn_recovery` event
        (best effort: a busy store never holds the recovery up)"""
        entry = {"action": action, "quiet_s": round(quiet, 1), "limit_s": limit,
                 "attempt": self.silences + 1, "turn": self.turn_no}
        self.record({"type": "recovery", **entry})
        print(f"agy-holder: silent turn: {json.dumps(entry)}", file=sys.stderr)
        try:
            from .. import db, events, home

            path = home.db_path(Path(self.spec["cluster_home"]))
            if not path.is_file():
                return
            conn = db.connect(path, busy_deadline=RECORD_BUSY_S)
            try:
                with db.write(conn):
                    row = conn.execute("SELECT order_id, role, task_id FROM sessions WHERE"
                                       " session_id = ?", (self.spec["session_id"],)).fetchone()
                    if row is not None:
                        events.append_for_order(conn, "turn_recovery", row["order_id"],
                                                session_id=self.spec["session_id"],
                                                role=row["role"], task_id=row["task_id"],
                                                **entry)
            finally:
                conn.close()
        except Exception as e:  # noqa: BLE001 - the record is best effort, the recovery not
            print(f"agy-holder: turn_recovery event not written: {e}", file=sys.stderr)

    def _subagent_cap(self, key: str, default: int) -> int:
        """A positive integer cap from `launch.json`, else the default."""
        v = self.spec.get(key)
        if isinstance(v, int) and not isinstance(v, bool) and v > 0:
            return v
        return default

    def _note_child_from_update(self, u: Mapping[str, Any]) -> None:
        """Record a spawned child conversation id from a completed tool call (for `send_message`
        target confinement in Gate 1 and Gate 2)."""
        if self.spec.get("allow_subcluster") is not True:
            return
        added = False
        if u.get("name") == "invoke_subagent":
            cid = _extract_child_conv(u.get("rawOutput"))
            if cid and cid != self.sid and cid not in self.child_conversations:
                self.child_conversations.add(cid)
                added = True
        tid = u.get("toolCallId")
        if isinstance(tid, str):
            cid = _child_conv(tid, self.sid)
            if cid and cid not in self.child_conversations:
                self.child_conversations.add(cid)
                added = True
        if added:
            self.save(child_conversations=sorted(self.child_conversations))

    def on_request(self, msg: dict[str, Any]) -> None:
        assert self.acp is not None
        if msg.get("method") != "session/request_permission":
            self.acp.send({"id": msg.get("id"), "error": {"code": -32601,
                                                           "message": "not supported"}})
            return
        params = msg.get("params")
        call = params.get("toolCall") if isinstance(params, dict) else None
        tid = call.get("toolCallId") if isinstance(call, dict) else None
        name = call.get("name") if isinstance(call, dict) else None
        raw_options = params.get("options") if isinstance(params, dict) else None
        if not (isinstance(call, dict) and isinstance(tid, str) and tid
                and isinstance(name, str) and name and isinstance(raw_options, list)):
            outcome: dict[str, Any] = {"outcome": "cancelled"}
            self.acp.send({"id": msg.get("id"), "result": {"outcome": outcome}})
            # the record is the answer sent (one source): an option selected would be an allow
            self.record({"type": "permission", "toolCallId": None, "tool": None,
                         "allowed": outcome.get("outcome") == "selected", "outcome": outcome,
                         "reason": "malformed"})
            self.fail("agy_malformed_request", "a permission request without a tool call id, "
                      f"a tool name or options: {json.dumps(msg)[:200]}")
            return
        args = call.get("rawInput") if call.get("rawInput") is not None else call.get("args")
        self.call_names.setdefault(tid, name)
        turn = self.turn_no if self.turn else -1
        seen = self.first_seen.setdefault(tid, turn)
        child_conv = _child_conv(tid, self.sid)
        is_child = child_conv is not None
        reused_id = seen != turn
        if reused_id:
            self.unfinished.discard(tid)
            self.cancelled_in_flight.pop(tid, None)
        elif self.turn:
            self.turn.setdefault("requested", set()).add(tid)
        if self.turn and not reused_id and self.cancel_at is None:
            self.heard = time.monotonic()  # agy's progress
            self._sync_phase(progress=True)
        if self.stopping:
            why: str | None = "stopping"
        elif reused_id or not self.turn:
            why = "a tool call id seen in an earlier turn, or no turn running"
        elif self.cancel_at is not None:
            # agy may cancel the call before it runs: an allow would have no hook entry
            why = "the turn is being cancelled (silent turn)"
        else:
            why = _gate(self.spec, name, args, is_child=is_child,
                        child_conversations=self.child_conversations,
                        conversation_id=self.sid)
            if why is None and name == "invoke_subagent" and not is_child:
                max_turn = self._subagent_cap(
                    "max_subagents_per_turn", agy.harness.DEFAULT_MAX_SUBAGENTS_PER_TURN)
                max_session = self._subagent_cap(
                    "max_subagents_per_session", agy.harness.DEFAULT_MAX_SUBAGENTS_PER_SESSION)
                if self.subagents_session >= max_session:
                    why = (f"subagent_cap_exceeded: max_subagents_per_session ({max_session}) "
                           "reached")
                elif self.subagents_turn >= max_turn:
                    why = (f"subagent_cap_exceeded: max_subagents_per_turn ({max_turn}) "
                           "reached")
        # the configuration and the ZDOTDIR before any allow: a startup file planted by a
        # call that ran without a request (a background plant, a hook-allowed read) would
        # otherwise run in this call's shell before the check after its result
        changed = self.consistent() if why is None else None
        if changed is not None:
            why = f"{changed[0]}: {changed[1]}"
        options = {o.get("kind"): o.get("optionId") for o in raw_options
                   if isinstance(o, dict)}
        want = "allow_once" if why is None else "reject_once"
        did_allow = why is None and bool(options.get(want))
        (self.allowed if did_allow else self.rejected).add((turn, tid, name))
        if did_allow and name == "invoke_subagent" and not is_child:
            self.subagents_turn += 1
            self.subagents_session += 1
            self.save(subagents_session=self.subagents_session,
                      subagents_turn=self.subagents_turn)
        outcome = ({"outcome": "selected", "optionId": options[want]} if options.get(want)
                   else {"outcome": "cancelled"})
        self.acp.send({"id": msg.get("id"), "result": {"outcome": outcome}})
        self.record({"type": "permission", "toolCallId": tid, "tool": name,
                     "allowed": outcome.get("optionId") == options.get("allow_once")
                     and why is None, "reason": why})
        if changed is not None:
            self.fail(*changed)
        elif reused_id:
            self.fail("agy_tool_call_reused",
                      f"{name} {tid}: a tool call id agy used in an earlier turn")

    def _is_cancel_followup(self, tid: str, kind: Any, status: Any, raw: Any) -> bool:
        """True for a single follow-up `failed`/`cancelled` `tool_call_update` of a call that
        was still running when `watch()` sent `session/cancel` (e.g. an abort update followed
        by the killed subprocess's exit update across the cancel/continue boundary). Never
        accepts `completed`, a second distinct structured `dict` output, or turns past the
        immediate continuation turn"""
        if kind != "tool_call_update" or status not in ("failed", "cancelled"):
            return False
        entry = self.cancelled_in_flight.get(tid)
        if entry is None:
            return False
        cturn = int(entry["turn"])
        if self.turn:
            if self.turn_no != cturn + 1:
                return False
        elif self.turn_no != cturn:
            return False
        return not (entry["has_dict"] and isinstance(raw, dict) and raw != entry["raw"])

    def on_update(self, u: dict[str, Any]) -> None:
        kind = u.get("sessionUpdate")
        if self.loading:
            return  # the load's replay
        tid = u.get("toolCallId")
        status = u.get("status")
        if kind in ("tool_call", "tool_call_update") and isinstance(tid, str) and tid:
            if isinstance(u.get("name"), str) and u.get("name"):
                self.call_names.setdefault(tid, u["name"])
            if u.get("rawInput") is not None:
                inputs = self.call_inputs.setdefault(tid, [])
                if u["rawInput"] not in inputs:
                    inputs.append(u["rawInput"])
        late_unfinished = kind == "tool_call_update" and tid in self.unfinished
        late_cancel = (not late_unfinished and isinstance(tid, str)
                       and self._is_cancel_followup(tid, kind, status, u.get("rawOutput")))
        late = late_unfinished or late_cancel
        if kind == "tool_call" and isinstance(tid, str):
            # a new start of its id: anything from here is reused
            self.unfinished.discard(tid)
            self.cancelled_in_flight.pop(tid, None)
        elif late_unfinished and isinstance(tid, str) and status in TERMINAL:
            # its ending (once): anything after is reused, except one cancel teardown follow-up
            self.unfinished.discard(tid)
            self.finished.add(tid)
            if status == "completed":
                self.cancelled_in_flight.pop(tid, None)
            elif tid in self.cancelled_in_flight and isinstance(u.get("rawOutput"), dict):
                self.cancelled_in_flight[tid]["has_dict"] = True
                self.cancelled_in_flight[tid]["raw"] = u.get("rawOutput")
        elif late_cancel and isinstance(tid, str):
            self.cancelled_in_flight.pop(tid, None)
            self.finished.add(tid)
        if not self.turn or late:
            # (a call still running when its turn ended finishes during a later turn or idle:
            # late, checked against its own turn. A new start of its id, an update after its
            # end, or any other id of an earlier turn, is a reused id)
            if kind in ("tool_call", "tool_call_update"):
                if not late and isinstance(tid, str) and tid and (
                        (kind == "tool_call" and tid in self.first_seen)
                        or tid in self.finished):
                    name = u.get("name") or self.call_names.get(tid)
                    self.record({"type": "tool", "toolCallId": tid, "name": name,
                                 "input": u.get("rawInput"), "status": status, "late": True,
                                 "output": u.get("rawOutput")})
                    self.fail("agy_tool_call_reused",
                              f"{name} {tid}: a tool call id agy used in an earlier turn")
                else:
                    self.late_tool(u)
            return
        if kind in PROGRESS and self.cancel_at is None:
            self.silences = 0
            self.heard = time.monotonic()
        if kind == "agent_message_chunk":
            content = u.get("content") or {}
            if isinstance(content, dict) and isinstance(content.get("text"), str):
                self.turn["text"].append(content["text"])
            if self.cancel_at is None:
                self._sync_phase(progress=True)
        elif kind in ("agent_thought_chunk", "plan"):
            if self.cancel_at is None:
                self._sync_phase(progress=True)
        elif kind in ("tool_call", "tool_call_update"):
            tid = u.get("toolCallId")
            key = tid if isinstance(tid, str) and tid else f"<no id {len(self.turn['tools'])}>"
            first = self.first_seen.setdefault(key, self.turn_no)
            seen = self.turn["tools"].setdefault(key, {"name": u.get("name"), "status": None,
                                                       "turn": self.turn_no})
            if not seen.get("name"):
                seen["name"] = u.get("name") or self.call_names.get(key)
            if first != self.turn_no:
                seen["reused"] = True
            if status:
                seen["status"] = status
            if seen.get("status") not in TERMINAL:
                seen.setdefault("started_at", time.time())
            if status in TERMINAL:
                if first == self.turn_no:
                    self.finished.add(key)
                    if key in self.cancelled_in_flight:
                        if status == "completed":
                            self.cancelled_in_flight.pop(key, None)
                        elif isinstance(u.get("rawOutput"), dict):
                            self.cancelled_in_flight[key]["has_dict"] = True
                            self.cancelled_in_flight[key]["raw"] = u.get("rawOutput")
                else:
                    self.cancelled_in_flight.pop(key, None)
                seen["raw"] = u.get("rawOutput")
                self.record({"type": "tool", "toolCallId": tid, "name": seen.get("name"),
                             "input": u.get("rawInput"), "status": status,
                             "output": u.get("rawOutput")})
                # checked as it arrives: one that ran unguarded ends agy now, not at the end
                failure = self.check({"tools": {key: seen}}) or self.consistent()
                if failure is not None:
                    self.turn["failure"] = self.turn["failure"] or failure
                    self.fail(*failure)
                    return
            if self.cancel_at is None:
                self._sync_phase(progress=True)
            if status == "completed":
                effective = ({**u, "name": seen.get("name")}
                             if not u.get("name") and seen.get("name") else u)
                self._note_child_from_update(effective)
                self.post_tool(u)

    def late_tool(self, u: dict[str, Any]) -> None:
        """A tool call update with no turn running (a call that went async ends after the
        turn): recorded, and held to the same check, against the turn it began in;
        unaccounted, it ends agy and pauses the order (stopping or not)"""
        tid = u.get("toolCallId")
        status = u.get("status")
        key = tid if isinstance(tid, str) and tid else "<no id>"
        name = u.get("name") or self.call_names.get(key)
        if status in TERMINAL and isinstance(tid, str) and tid:
            self.finished.add(tid)
        self.record({"type": "tool", "toolCallId": tid, "name": name,
                     "input": u.get("rawInput"), "status": status, "late": True,
                     "output": u.get("rawOutput")})
        turn = self.first_seen.get(key, -1)
        failure = self.check({"tools": {key: {"name": name, "status": status,
                                              "raw": u.get("rawOutput"), "turn": turn,
                                              "reused": False}}})
        if failure is None and status in TERMINAL:
            failure = self.consistent()
        if failure is not None:
            self.fail(*failure)
            return
        if status == "completed":
            effective = {**u, "name": name} if not u.get("name") and name else u
            self._note_child_from_update(effective)
            self.post_tool(effective)

    def post_tool(self, u: dict[str, Any]) -> None:
        """The canonical PostToolUse; mail it delivered is prompted (agy injects it), or kept
        in the inbox while a cancel or a stop is underway"""
        try:
            tool, tool_input = agy.translate(
                u.get("name"), u.get("rawInput"),
                allow_subcluster=self.spec.get("allow_subcluster") is True)
        except ValueError:
            tool, tool_input = str(u.get("name")), {}
        extra: dict[str, Any] = {
            "tool_name": tool, "tool_input": tool_input,
            "tool_use_id": u.get("toolCallId"), "tool_response": u.get("rawOutput"),
        }
        tid = u.get("toolCallId")
        child_conv = _child_conv(tid, self.sid) if isinstance(tid, str) else None
        if child_conv is not None:
            extra["child_conversation_id"] = child_conv
        out = self.hook("PostToolUse", extra)
        for line in out.splitlines():
            try:
                context = json.loads(line)["hookSpecificOutput"]["additionalContext"]
            except (ValueError, KeyError, TypeError):
                continue
            if isinstance(context, str) and context:
                if self.stopping or self.cancel_at is not None:
                    agy.post(self.d, context)
                else:
                    self.prompt(context)

    def on_prompt_done(self, msg: dict[str, Any]) -> None:
        self.pending.discard(msg.get("id"))
        if "error" in msg:
            self.turn["failure"] = ("agy_turn_failed", json.dumps(msg["error"])[:300])
        if (msg.get("result") or {}).get("stopReason") == "cancelled":
            self.turn["cancelled"] = True
        self.add_usage(msg)
        if not self.pending:
            self.end_turn()

    def add_usage(self, msg: dict[str, Any]) -> None:
        """A prompt's answer: its own usage, added to the turn's (agy's are not cumulative)"""
        usage = (msg.get("result") or {}).get("usage") or {}
        for k, v in usage.items():
            if isinstance(v, int) and not isinstance(v, bool):
                self.turn["usage"][k] = self.turn["usage"].get(k, 0) + v

    def usage_entry(self, t: dict[str, Any]) -> None:
        """The turn's one assistant entry, in Claude's transcript shape; its id is the
        session's turn count, kept across holders, so no entry is counted twice"""
        u = t["usage"]
        n = int(self.state.get("turns") or 0) + 1
        self.save(turns=n)
        self.record({"type": "assistant", "message": {
            "id": f"agy-{self.sid}-{n}", "model": self.spec["model"], "role": "assistant",
            "content": [{"type": "text", "text": "".join(t["text"])}],
            "usage": {"input_tokens": u.get("inputTokens", 0),
                      "output_tokens": u.get("outputTokens", 0),
                      "cache_read_input_tokens": u.get("cachedReadTokens", 0),
                      "cache_creation_input_tokens": u.get("cachedWriteTokens", 0)}}})

    def end_turn(self) -> None:
        """The turn's usage, its check (recorded and paused whether stopping or not), then
        the Stop hook (skipped when stopping or failed)"""
        t = self.turn
        self.usage_entry(t)
        self.turn = {}  # its entry is written: whatever happens next, it is never cut again
        failure = t["failure"] or self.check(t)
        if failure is None:
            failure = self.consistent()
        if failure is not None:
            self.fail(*failure)
        # a turn the holder cancelled for its silence (agy says `cancelled`; one that ended
        # as the cancel went out is a turn end like any) goes on: no Stop and no `idle` (the
        # session keeps working, in the store and here), and one prompt to continue
        recovered = self.cancel_at is not None and bool(t.get("cancelled"))
        quiet = self.cancel_quiet
        self.cancel_at = None
        self.cancel_quiet = self.cancel_limit = 0.0
        done = {k for k, c in t["tools"].items() if c.get("status") in TERMINAL}
        self.finished |= done
        if not self.stopping:
            self.unfinished |= {k for k in t["tools"] if k not in done}
            self.unfinished |= {k for k in (t.get("requested") or ()) if k not in done}
        self.cancelled_in_flight = {k: v for k, v in self.cancelled_in_flight.items()
                                    if int(v["turn"]) >= self.turn_no}
        self.subagents_turn = 0
        if not self.stopping and not recovered:
            self.hook("Stop", {})
        if not recovered or self.stopping:
            self.silences = 0
            now_wall = time.time()
            self._progress_written_mono = time.monotonic()
            extra = ({"subagents_turn": 0} if self.spec.get("allow_subcluster") is True else {})
            # after Stop: the store has the turn's end
            self.save(status="idle", phase="idle", active_tool=None, active_tool_since=None,
                      last_progress_at=now_wall, silent_recoveries=0, **extra)
        if recovered and not self.stopping:
            self.silences += 1
            self.prompt(CONTINUE.format(quiet=_duration(quiet)))

    def consistent(self) -> tuple[str, str] | None:
        """`consistency` as a failure, or None"""
        try:
            self.consistency()
        except Failure as e:
            return (e.code, e.detail)
        return None

    def check(self, t: dict[str, Any]) -> tuple[str, str] | None:
        """The per-turn check. Every tool call agy reported (any status) ran, or may have,
        unless a gate stopped it and agy reports it did not run (`failed`, with agy's plain
        string `rawOutput` rather than a command's structured one): the holder rejected its
        permission request (the holder's own record), or the cluster's hook denied it (the
        hook's own record in `hooks.log`, and agy's hook-denied text as the whole
        `rawOutput`). A rejected or denied call that reports having run fails the check.
        Every other call must have had the holder's allow and a hook entry"""
        entries = self.hook_entries()
        for tid, seen in t["tools"].items():
            name, turn, raw = seen.get("name"), seen.get("turn", self.turn_no), seen.get("raw")
            if seen.get("reused"):
                return ("agy_tool_call_reused",
                        f"{name} {tid}: a tool call id agy used in an earlier turn")
            # the hook's entries of this call's turn, for this call (a sub-agent's call id is
            # `<conversation>:<id>` over ACP and `<id>` in the hook payload) and this tool
            mark = self.hooks_mark.get(turn, 0)
            mine = [e[2] for e in entries[mark:]
                    if e[0] in (tid, _plain_id(tid)) and e[1] == name]
            key = (turn, tid, name)
            # exempt only on positive evidence that a gate stopped it: agy reports a call that
            # ran with a structured `rawOutput` (`output`, `exit_code`); one a gate stopped is
            # `failed` with agy's own text for that gate. A call agy failed by itself, with no
            # output or any other text, is no evidence that it did not run
            if seen["status"] == "failed" and key not in self.allowed:
                if (key in self.rejected and isinstance(raw, str)
                        and raw.startswith(agy.PERMISSION_FAILED)
                        and agy.PERMISSION_DENIED in raw):
                    continue  # the holder rejected it, and agy did not run it
                if ("deny" in mine and isinstance(raw, str)
                        and raw.startswith(agy.HOOK_DENIED + ":")):
                    continue  # the cluster's hook denied it, and agy did not run it
            if key not in self.allowed:
                why = self.judge_after(tid, name, key, mine)
                if why is None:
                    continue  # a tool of no permission kind, allowed after the fact
                return ("agy_unguarded_tool_call",
                        f"{name} {tid} ran without the holder's allow"
                        + (f" ({why})" if name in agy.UNASKED_TOOLS else ""))
            # a deny is evidence only that a failed call did not run (above): a call that ran
            # needs the hook's force_ask
            if "force_ask" not in mine:
                return "agy_hook_missing", (f"{name} {tid} ran with no hook entry" if not mine
                                            else f"{name} {tid} ran though the hook denied it")
        return None

    def judge_after(self, tid: Any, name: Any, key: tuple[int, str, str],
                    mine: list[str]) -> str | None:
        """A call that ran with no allow of the holder's: None when it is a tool of no
        permission kind (`agy.UNASKED_TOOLS`: agy 1.6.0 asks neither the hook nor the holder
        for `manage_task`) that passes, on every input agy reported for it, the very check the
        hook and gate 2 run (`judge_unasked`). Then it is allowed after the fact: one
        `post_allow` line in `hooks.log` and one transcript entry, once. A call a gate stopped
        and that ran anyway (the holder rejected it, the hook denied it), one with no usable
        id, or one the check refuses or cannot read, is not: the reason"""
        if name not in agy.UNASKED_TOOLS:
            return "not a tool of no permission kind"
        if key in self.rejected:
            return "the holder rejected it"
        if "deny" in mine:
            return "the hook denied it"
        if not isinstance(tid, str) or not tid or set(tid) & set("\t\r\n"):
            return "no usable call id"
        for args in self.call_inputs.get(tid) or [None]:
            why = judge_unasked(self.spec, name, args, tid=tid, conversation_id=self.sid,
                                child_conversations=self.child_conversations)
            if why is not None:
                return why
        if key not in self.post_allowed:
            self.post_allowed.add(key)
            with open(self.d / "hooks.log", "a") as log:
                log.write(f"{tid}\t{name}\tpost_allow\n")
            self.record({"type": "post_allow", "toolCallId": tid, "tool": name,
                         "turn": key[0]})
        return None

    def hook_entries(self) -> list[tuple[str, str, str]]:
        """`hooks.log`: (call id, tool, decision) per line, in order; the wrapper's kept denies
        taken into it first (`take_wrapper_denies`)"""
        self.take_wrapper_denies()
        out: list[tuple[str, str, str]] = []
        try:
            for line in (self.d / "hooks.log").read_text().splitlines():
                parts = line.split("\t")
                if len(parts) >= 3:
                    out.append((parts[0], parts[1], parts[2]))
        except OSError:
            pass
        return out

    def take_wrapper_denies(self) -> None:
        """Each payload the hook's wrapper kept for a call it denied by itself
        (`agy.WRAPPER_DENIED`: its deadline passed, `cluster agy-hook` gave no decision)
        becomes that call's `deny` line in `hooks.log`, then is removed: the same evidence as
        the hook's own deny, read by the same check, in the turn it is taken in. A payload with
        no usable call id or tool name is removed and is no evidence"""
        kept = self.d / agy.WRAPPER_DENIED
        try:
            real_dir = stat.S_ISDIR(os.lstat(kept).st_mode)  # a link is not followed
        except OSError:
            real_dir = False
        for f in sorted(kept.iterdir()) if real_dir else []:
            line = _denied_line(f)
            if line is not None:
                with open(self.d / "hooks.log", "a") as log:
                    log.write(line)
            _discard(f)

    def sweep_hook_calls(self) -> None:
        """At a turn's start the files of the hook's earlier wrappers (`hookcall.<pid>`,
        `hookcall.<pid>.o`) are removed. One may still run (agy killed it at 30 s, or its call
        was cancelled): its call was settled by the previous turn's check, and it then denies
        a call that is over"""
        for f in self.d.glob("hookcall.*"):
            _discard(f)

    def ended(self, code: str, detail: str) -> None:
        """The holder ends on a failure (agy exited, a setup that failed, an error): a turn
        that was running is checked over what agy reported so far, and its verdict comes
        first; then this failure"""
        if self.turn:
            failure = self.turn.get("failure") or self.check(self.turn)
            if failure is not None:
                self.fail(*failure)
        if code in PAUSING:
            self.fail(code, detail)
        else:
            self.record_failure(code, detail)

    # -- stop

    def stop(self) -> None:
        """Cancel the turn, close stdin, SIGTERM agy, and only last SIGKILL its group"""
        self.stopping = True
        acp = self.acp
        if acp is None:
            return
        if self._owner_gone:
            acp.close_stdin()
            with contextlib.suppress(OSError):
                os.killpg(acp.p.pid, signal.SIGKILL)
            with contextlib.suppress(subprocess.TimeoutExpired):
                acp.p.wait(2.0)
            return
        if self.pending and self.sid and acp.p.poll() is None:
            try:
                acp.send({"method": "session/cancel", "params": {"sessionId": self.sid}})
                if self.d.is_dir():
                    with contextlib.suppress(OSError):
                        self._sync_phase(phase="cancelling", progress=True)
                deadline = time.monotonic() + CANCEL_WAIT_S
                while self.pending and time.monotonic() < deadline and acp.p.poll() is None:
                    self.step(0.1)
            except Failure:
                pass  # agy is gone: what it reported is checked by `main`
        acp.close_stdin()
        for sig, wait in ((None, EXIT_WAIT_S), (signal.SIGTERM, TERM_WAIT_S)):
            if sig is not None and acp.p.poll() is None:
                acp.p.send_signal(sig)
            try:
                acp.p.wait(wait)
                break
            except subprocess.TimeoutExpired:
                continue
        try:
            os.killpg(acp.p.pid, signal.SIGKILL)  # whatever of agy's group is left
        except OSError:
            pass
        if self.d.is_dir():
            try:
                self.cut_turn()
            except Exception as e:  # noqa: BLE001 - its usage is lost; the stop still finishes
                print(f"agy-holder: the cut turn's usage was not written: {e}", file=sys.stderr)

    def cut_turn(self) -> None:
        """A turn that ended without its last answer (a failure, a pause, a stop agy did not
        answer), agy gone: the answers it sent before it ended are read (to its output's end),
        then the usage it reported so far is the turn's assistant entry. None reported, no
        entry: a count is never made up"""
        acp, t = self.acp, self.turn
        if acp is None or not t:
            return
        deadline = time.monotonic() + DRAIN_WAIT_S
        while time.monotonic() < deadline:
            try:
                msg = acp.inbox.get(timeout=POLL_S)
            except queue.Empty:
                if acp.reader.is_alive():
                    continue
                break  # its output's end was read before
            if msg is None:
                break
            if "method" not in msg and msg.get("id") in self.pending:
                self.pending.discard(msg.get("id"))
                self.add_usage(msg)
        self.turn = {}
        if t["usage"]:
            self.usage_entry(t)


def _plain_id(tid: str) -> str:
    """A sub-agent's call id over ACP is `<conversation>:<id>`; its hook payload has `<id>`"""
    return tid.rsplit(":", 1)[-1]


def _child_conv(tid: str, parent_sid: str | None) -> str | None:
    """The child conversation id prefix from an ACP toolCallId `<child_conv>:<id>`, or None."""
    if ":" not in tid:
        return None
    prefix, rest = tid.split(":", 1)
    if not prefix or not rest or prefix == parent_sid:
        return None
    return prefix


def _extract_child_conv(raw: Any) -> str | None:
    """Extract a spawned child conversationId from an `invoke_subagent` `rawOutput`."""
    if isinstance(raw, dict):
        for key in ("conversationId", "conversation_id"):
            val = raw.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        out = raw.get("output")
        if isinstance(out, str) and out.lstrip().startswith("{"):
            try:
                parsed = json.loads(out)
            except ValueError:
                parsed = None
            if isinstance(parsed, dict):
                return _extract_child_conv(parsed)
    return None


def _duration(seconds: float) -> str:
    """`12 min`, or `40 s` under a minute"""
    return f"{int(seconds // 60)} min" if seconds >= 60 else f"{int(seconds)} s"


#: A kept payload larger than this is no evidence (the call is flagged): the hook payload
#: carries a write's whole content
DENIED_MAX_BYTES = 4 << 20


def _denied_line(f: Path) -> str | None:
    """`hooks.log`'s line for a payload the wrapper kept: opened without following a link and
    without blocking (a FIFO), a regular file only, at most `DENIED_MAX_BYTES`; its `toolCall`
    id and name plain strings with no tab or line break"""
    try:
        fd = os.open(f, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        with os.fdopen(fd, "rb", closefd=False) as fh:
            raw = fh.read(DENIED_MAX_BYTES + 1)
        if len(raw) > DENIED_MAX_BYTES:
            return None
        payload = json.loads(raw)
    except (OSError, ValueError):
        return None
    finally:
        os.close(fd)
    call = payload.get("toolCall") if isinstance(payload, dict) else None
    tid = call.get("id") if isinstance(call, dict) else None
    name = call.get("name") if isinstance(call, dict) else None
    if not all(isinstance(x, str) and x and not set(x) & set("\t\r\n") for x in (tid, name)):
        return None
    return f"{tid}\t{name}\tdeny\n"


def _discard(path: Path) -> None:
    try:
        if path.is_dir() and not path.is_symlink():
            path.rmdir()
        else:
            path.unlink(missing_ok=True)
    except OSError:
        pass


def _gate(spec: Mapping[str, Any], name: Any, args: Any, *, is_child: bool = False,
          child_conversations: set[str] | None = None,
          conversation_id: str | None = None) -> str | None:
    """`agy.permission` under the hook's deadline (`GATE_DEADLINE_S`): past it, rejected. The
    decision thread is left to finish on its own; its answer is never used"""
    box: list[str | None] = []
    kwargs: dict[str, Any] = {"conversation_id": conversation_id}
    if is_child:
        kwargs["is_child"] = True
    if spec.get("allow_subcluster") is True:
        kwargs["child_conversations"] = child_conversations
    t = threading.Thread(
        target=lambda: box.append(agy.permission(spec, name, args, **kwargs)),
        daemon=True)
    t.start()
    t.join(GATE_DEADLINE_S)
    if not box:
        return f"over_budget: the guard did not decide within {GATE_DEADLINE_S:g}s"
    return box[0]


def judge_unasked(spec: Mapping[str, Any], name: Any, args: Any, *, tid: str,
                  conversation_id: str | None,
                  child_conversations: set[str] | None = None) -> str | None:
    """The check the hook and gate 2 would have run on a call of a tool of no permission kind
    (`agy.UNASKED_TOOLS`) agy ran without asking: gate 2's own path (`_gate`: `agy.translate`,
    `agy.task_refusal`, the guard), as the call's own conversation. None allows; else why
    not. The holder's after-the-fact judge (`Holder.judge_after`) and the self-test's
    background probe both use it"""
    if name not in agy.UNASKED_TOOLS:
        return f"{name!r} is not a tool of no permission kind"
    return _gate(spec, name, args, is_child=_child_conv(tid, conversation_id) is not None,
                 child_conversations=child_conversations, conversation_id=conversation_id)


def _error_code(error: Any) -> str:
    text = json.dumps(error).lower()
    if "unknown model" in text or "not offered" in text:
        return "config_invalid"
    if "auth" in text or "login" in text:
        return "auth_failed"
    if "quota" in text or "resource_exhausted" in text or "rate limit" in text:
        return "usage_limit"
    return "start_failed"


def _cluster_home(d: Path, spec: Mapping[str, Any]) -> Path | None:
    raw = spec.get("cluster_home") or os.environ.get("CLUSTER_HOME")
    if isinstance(raw, str) and raw:
        return Path(raw)
    resolved = d.resolve()
    return resolved.parents[2] if len(resolved.parents) >= 3 else None


def main(_verb: str, argv: list[str]) -> int:
    """`cluster agy-holder <dir>`"""
    if len(argv) != 1:
        print("usage: cluster agy-holder <session dir>", file=sys.stderr)
        return 2
    d = Path(argv[0])
    fd = os.open(d / "lock", os.O_RDWR | os.O_CREAT, 0o600)
    deadline = time.monotonic() + 2.0
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except OSError:
            if time.monotonic() >= deadline:
                os.close(fd)
                return 0  # another holder holds the session
            time.sleep(0.05)
    holder = Holder(d)
    holder.save(pid=os.getpid(), pid_started=agy.start_time(os.getpid()))
    signal.signal(signal.SIGTERM, lambda *_: setattr(holder, "stopping", True))
    from .. import procs, schema
    from . import holder as holder_mod

    def _on_owner_gone() -> None:
        holder._owner_gone = True
        holder.stopping = True

    def _force_kill() -> None:
        with contextlib.suppress(OSError):
            holder.kill_agy()
        if holder.acp is None and d.is_dir():
            state = agy._read(d / "state.json")
            pgid = state.get("agy_pgid")
            if isinstance(pgid, int) and not isinstance(pgid, bool) and pgid > 1:
                with contextlib.suppress(Exception):
                    holder_mod.reap_group(pgid, state.get("agy_started"), grace=0.2, polite=False)

    stop_watchdog = holder_mod.start_test_watchdog(d, _on_owner_gone, _force_kill)

    cluster_home = _cluster_home(d, holder.spec)
    try:
        with procs.running("agy-holder", cluster_home, session_dir=str(d),
                           schema_version=schema.SCHEMA_VERSION):
            try:
                holder.run()
            except Failure as e:
                print(f"agy-holder: {e}", file=sys.stderr)
                if d.is_dir():
                    holder.ended(e.code, e.detail)
            except Exception as e:  # noqa: BLE001 - recorded, then the holder ends
                if d.is_dir():
                    holder.ended("start_failed", f"{type(e).__name__}: {e}")
                raise
            finally:
                try:
                    holder.stop()
                finally:
                    if d.is_dir():
                        with contextlib.suppress(OSError):
                            holder.save(status="stopped", phase="idle", active_tool=None,
                                        active_tool_since=None, silent_recoveries=0)
                        (d / "stop").unlink(missing_ok=True)
    finally:
        stop_watchdog()
        with contextlib.suppress(OSError):
            os.close(fd)
    return 0

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
