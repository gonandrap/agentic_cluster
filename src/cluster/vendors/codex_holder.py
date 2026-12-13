# cluster hook protocol 1
"""`cluster codex-holder <dir>`: the one process that holds a Codex session (docs/vendors.md 5.1)

It exists because the approval gate is a request from the app-server to a connected client,
for every turn. It holds the session directory's lock for its whole life (the session's
liveness; never passed to the app-server), runs ONE `codex app-server` (stdio, JSON-RPC lines,
the `Rpc` class: the only part that knows the transport) in the session's tree with
`CODEX_HOME=<dir>/home`, and:

- start: writes the session's CODEX_HOME (`codex.write_home`) with the hook carrying the
  guard inputs (`harness.guard_inputs`, the same ones gate 2 uses); `initialize`;
  `hooks/list`, trusts the cluster's hook (`[hooks.state] trusted_hash`) and lists again: it
  must be listed trusted and enabled with the cluster's command; `thread/start` with the role
  prompt as `developerInstructions` (AGENTS.md is not injected: the role note has the model
  read it through the guarded shell), or `thread/resume` of the stored
  thread: the thread must run with the `untrusted` approval policy and the cluster's
  permission profile. Any of these not so is `codex_unverified`, which pauses the order;
- each inbox message starts a turn (`turn/start`, model and effort), or joins the running one
  (`turn/steer`);
- every `item/commandExecution/requestApproval` and `item/fileChange/requestApproval` is
  answered by the guard in-process under the hook's deadline (`codex.approve_command`, from the
  call's arguments in the rollout and the directory the request names; `codex.approve_changes`,
  from the patch item's paths): `accept` only on an explicit allow, `decline` otherwise
  (gate 2). Any other request from the app-server is refused;
- each command or patch is checked as it completes (it ran with the holder's accept and a
  hook allow, or the holder declined it and Codex reports it `declined`); input written to a
  running process, or an item of any other tool, fails at once;
- each completed command or patch runs the canonical PostToolUse in-process; mail it delivers
  is steered into the turn;
- `turn/completed` ends the turn: background terminals cleaned (nothing runs between turns),
  the turn's usage (the sum of each model call's `last`) into the transcript, the per-turn
  check over every item, then the canonical Stop;
- Codex runs each command in a process group of its own, which a kill of the app-server's
  group does not reach: the holder records every process group below the app-server
  (`track_tools`: `ps`, each group's leader start time, every `TRACK_S` while a turn runs and
  before any kill) in `state.json` as `child_groups`, which `holder.reap_child` ends too;
- every tool inherits the session's mark (`holder.MARK_ENV`, a random value per start,
  `tool_mark`); `holder.sweep_marked` kills every process carrying it, and every daemon
  started since in the session's tree or temp dir (`tool_roots`);
- a failed check, at any point (a turn's end, an item, a late item, the app-server's exit, an
  error): the failure is recorded once (`record_failure`, the first one wins), the tools are
  killed first (`end_tools`: every recorded group SIGKILL, no grace, and the sweep), then
  `turn/interrupt` and background terminals cleaned without waiting for answers, stdin
  closed, at most `END_WAIT_S` for the app-server, its process group killed, the groups and
  the sweep again (`tools_unverified` recorded, always: what the sweep cannot see may
  remain), and the order is paused
  (`pause_retried`; what could not be paused is left as `pause_pending` in `state.json` for
  the supervisor);
- stop (the `stop` file or SIGTERM): `turn/interrupt`, a short wait, background terminals
  cleaned, stdin closed (the app-server exits and ends its tools), SIGTERM, SIGKILL to the
  app-server's process group, then every recorded tool group, then the sweep.

What it cannot reach: a process that left the app-server's tree, removed the mark from its
environment and runs outside the session's directories (on macOS, also a platform binary,
whose environment `ps` does not show). The OS profile still holds for it.

It does not restart the app-server: when it exits, the holder exits; the supervisor starts a
new one, which resumes the thread (after `holder.reap_child` ended what the last one left).
It signals only the groups it recorded, each proven by its leader's start time.
"""

import json
import os
import queue
import secrets
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Mapping
from pathlib import Path
from typing import IO, Any

from .. import harness
from . import codex, holder

POLL_S = 0.1
SETUP_TIMEOUT_S = 90.0
INTERRUPT_WAIT_S = 5.0
EXIT_WAIT_S = 5.0
TERM_WAIT_S = 5.0
#: How often the holder records the tool process groups while a turn runs
TRACK_S = 0.25
#: The most a failure waits for the app-server to end its tools before the kills
END_WAIT_S = 1.0
#: The failures that pause the order (a gate or check failed; Codex did what it must not; the
#: CLI is not as verified). Anything else (the app-server exited, a start that failed) is a
#: session failure: the supervisor treats it as a crashed session
PAUSING = frozenset({"codex_unguarded_tool_call", "codex_hook_missing", "codex_unverified",
                     "codex_turn_failed", "codex_malformed_request", "codex_catalog_missing",
                     "codex_tree_tampered", "codex_holder_error"})

#: The members of a message's `params` the holder reads as objects
OBJECT_PARAMS = ("item", "turn", "tokenUsage")


def malformed(msg: Mapping[str, Any]) -> str | None:
    """THE shape check, at the single reader, before any handler reads the message: why it is
    not one the holder can read, or None. A request's or a notification's `method` a string,
    a request's `id` a string or an integer, `params` absent or an object, and its
    `OBJECT_PARAMS` absent or objects"""
    if "method" not in msg:
        return None  # an answer: matched by its id, read by the request's owner
    if not isinstance(msg["method"], str):
        return f"method is a {type(msg['method']).__name__}"
    if "id" in msg and (isinstance(msg["id"], bool) or not isinstance(msg["id"], (str, int))):
        return f"{msg['method']}: id is a {type(msg['id']).__name__}"
    params = msg.get("params")
    if params is None:
        return None
    if not isinstance(params, dict):
        return f"{msg['method']}: params is a {type(params).__name__}"
    for k in OBJECT_PARAMS:
        if params.get(k) is not None and not isinstance(params[k], dict):
            return f"{msg['method']}: params.{k} is a {type(params[k]).__name__}"
    return None


def uncaught(e: BaseException, *, started: bool) -> tuple[str, str]:
    """The failure an error no handler caught is: before the session runs, a start that
    failed (`start_failed`, the supervisor's to retry); after, `codex_holder_error`, which
    pauses: a message of Codex may have caused it, and a holder that cannot read what Codex
    does guards nothing"""
    return ("codex_holder_error" if started else "start_failed", f"{type(e).__name__}: {e}")


#: Notifications that carry no execution: ignored when they name another thread than the
#: session's. Any other notification naming another thread (an item, input to a process, an
#: unknown method) is a failure: the holder owns the whole app-server, and a thread it did not
#: start is one no gate is known to cover
FOREIGN_HARMLESS = frozenset({"thread/tokenUsage/updated", "account/rateLimits/updated"})


class Failure(Exception):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}")
        self.code, self.detail = code, detail


class _Abort(Exception):
    """Setup stopped because `self.fail()` already recorded a failure and ended the server"""


#: The longest line the reader takes from the app-server, and the deepest nesting it parses
MAX_LINE = 16 << 20
#: What the reader takes from the app-server's output per read
READ_CHUNK = 64 << 10
MAX_DEPTH = 64


class ReaderFailure:
    """The reader's end when it could not read the app-server's output: the session's failure"""

    def __init__(self, code: str, detail: str) -> None:
        self.code, self.detail = code, detail


def _too_deep(line: str, limit: int) -> bool:
    """Nesting deeper than `limit` outside strings, counted without parsing"""
    depth, in_str, esc = 0, False, False
    for ch in line:
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        elif ch == '"':
            in_str = True
        elif ch in "[{":
            depth += 1
            if depth > limit:
                return True
        elif ch in "]}":
            depth -= 1
    return False


def _no_constant(name: str) -> Any:
    raise ValueError(f"{name} is not JSON")


def read_line(raw: bytes) -> dict[str, Any]:
    """One protocol line: UTF-8 (strict), at most `MAX_LINE` bytes and `MAX_DEPTH` deep, one
    JSON object (no NaN or Infinity). ValueError says why it is not one"""
    if len(raw) > MAX_LINE:
        raise ValueError(f"a line over {MAX_LINE} bytes")
    line = raw.decode("utf-8", "strict")  # UnicodeDecodeError is a ValueError
    if _too_deep(line, MAX_DEPTH):
        raise ValueError(f"nested over {MAX_DEPTH} deep")
    msg = json.loads(line, parse_constant=_no_constant)
    if not isinstance(msg, dict):
        raise ValueError(f"a {type(msg).__name__}, not an object")
    return msg


class Rpc:
    """The transport: a JSON-RPC client of one `codex app-server` child over its stdio, one
    JSON object per line each way. Messages arrive on `inbox`; its last item is None (the
    server is gone) or a `ReaderFailure` (a line it could not read: the session fails)"""

    def __init__(self, argv: list[str], cwd: str, env: Mapping[str, str],
                 stderr: IO[Any]) -> None:
        self.p = subprocess.Popen(argv, cwd=cwd, env=dict(env), stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=stderr, bufsize=0,
                                  start_new_session=True)
        self.inbox: queue.Queue[dict[str, Any] | ReaderFailure | None] = queue.Queue()
        #: when the line now being read began, while one is unended (`Holder.step`'s deadline)
        self.partial_since: float | None = None
        self.next_id = 0
        self.lock = threading.Lock()
        threading.Thread(target=self._read, daemon=True).start()

    @property
    def pgid(self) -> int:
        return self.p.pid  # its own session: the group's id is its pid

    def running(self) -> bool:
        return self.p.poll() is None

    def _read(self) -> None:
        """Every line of stdout, read as bytes in chunks (`READ_CHUNK`, split on newlines): a
        line that is not one JSON object (`read_line`), longer than `MAX_LINE`, or left unended
        when the output closes is `codex_malformed_request`, an error of the reader itself
        `codex_holder_error`; the end is always posted"""
        end: ReaderFailure | None = None
        try:
            out = self.p.stdout
            assert out is not None
            fd = out.fileno()
            buf = bytearray()
            scanned = 0  # the bytes of `buf` known to hold no newline
            while end is None:
                nl = buf.find(b"\n", scanned)
                if nl < 0:
                    scanned = len(buf)
                    if len(buf) > MAX_LINE:
                        end = ReaderFailure("codex_malformed_request",
                                            f"a line over {MAX_LINE} bytes")
                        break
                    chunk = os.read(fd, READ_CHUNK)
                    if not chunk:  # EOF
                        if buf:
                            end = ReaderFailure("codex_malformed_request",
                                                "the output ended inside a line")
                        break
                    if not buf:
                        self.partial_since = time.monotonic()
                    buf += chunk
                    continue
                raw = bytes(buf[:nl])
                del buf[:nl + 1]
                scanned = 0
                self.partial_since = time.monotonic() if buf else None
                if len(raw) > MAX_LINE:
                    end = ReaderFailure("codex_malformed_request",
                                        f"a line over {MAX_LINE} bytes")
                    break
                try:
                    msg = read_line(raw)
                except (ValueError, RecursionError) as e:
                    end = ReaderFailure("codex_malformed_request",
                                        f"a line that is not one JSON object: {e}"[:300])
                    break
                self.inbox.put(msg)
        except Exception as e:  # noqa: BLE001 - the reader's own error: the session's end
            end = ReaderFailure("codex_holder_error", f"the reader failed: "
                                f"{type(e).__name__}: {e}"[:300])
        finally:
            self.inbox.put(end)

    def send(self, obj: dict[str, Any]) -> None:
        """One message; codex gone (a closed pipe) is `codex_exited`"""
        assert self.p.stdin is not None
        data = (json.dumps({"jsonrpc": "2.0", **obj}) + "\n").encode()
        view = memoryview(data)
        with self.lock:
            try:
                while view:
                    n = self.p.stdin.write(view)
                    if not n:
                        raise Failure("codex_exited", "codex is gone (short write)")
                    view = view[n:]
                self.p.stdin.flush()
            except (OSError, ValueError) as e:
                raise Failure("codex_exited", f"codex is gone ({type(e).__name__})") from None

    def request(self, method: str, params: dict[str, Any]) -> int:
        self.next_id += 1
        self.send({"id": self.next_id, "method": method, "params": params})
        return self.next_id

    def close(self) -> None:
        """Close stdin; then SIGTERM; only last SIGKILL to the group"""
        try:
            assert self.p.stdin is not None
            self.p.stdin.close()
        except (OSError, ValueError):
            pass
        for sig, wait in ((None, EXIT_WAIT_S), (signal.SIGTERM, TERM_WAIT_S)):
            if sig is not None and self.running():
                self.p.send_signal(sig)
            try:
                self.p.wait(wait)
                break
            except subprocess.TimeoutExpired:
                continue
        self.kill()
        if self.running():
            try:
                self.p.wait(max(TERM_WAIT_S, 5.0))
            except subprocess.TimeoutExpired:
                pass

    def kill(self) -> None:
        try:
            os.killpg(self.pgid, signal.SIGKILL)
        except OSError:
            pass


def process_table() -> dict[int, tuple[int, int, str]]:
    """Every process: pid -> (ppid, pgid, start time as `ps -o lstart` prints it); empty when
    `ps` fails"""
    try:
        p = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,pgid=,lstart="], capture_output=True,
                           text=True, timeout=5, env={"PATH": "/bin:/usr/bin", "LC_ALL": "C"})
    except (OSError, subprocess.SubprocessError):
        return {}
    out = {}
    for line in p.stdout.splitlines():
        parts = line.split(None, 3)
        if len(parts) == 4 and all(x.isdigit() for x in parts[:3]):
            out[int(parts[0])] = (int(parts[1]), int(parts[2]), parts[3].strip())
    return out


def app_server_env(spec: Mapping[str, Any], home: Path) -> dict[str, str]:
    """The app-server's environment (`codex.app_server_env`: one source with the guard's
    facts of its tool shell)"""
    env = codex.app_server_env(os.environ, spec)
    env["CODEX_HOME"] = str(home)
    return env


class Holder(holder.Base):
    pausing = PAUSING
    name = "codex-holder"

    def __init__(self, d: Path) -> None:
        super().__init__(d)
        self.rpc: Rpc | None = None
        self.tid: str | None = None
        self.rollout: str = ""
        self.model = ""
        self.waiting: dict[int, Any] = {}
        self.calls: set[int] = set()  # setup requests whose answers `call` waits for
        self.steering: dict[int, str] = {}  # turn/steer requests not answered yet: their text
        self.turn: dict[str, Any] = {}  # the running turn; {} between turns
        self.starting: int | None = None  # a turn/start not answered yet
        self.grant: str | None = None  # the git dir the profile grants (`codex.own_git_dir`)
        # every approval the holder answered, by item id, for the session's life
        self.allowed: set[str] = set()
        self.declined: set[str] = set()
        # the tool process groups seen below the app-server: pgid -> its leader's start time
        self.tool_groups: dict[int, str | None] = {}
        self.tracked_at = 0.0
        self.started = False  # setup done: an uncaught error is then `codex_holder_error`
        self.mark = ""  # this session's `holder.MARK_ENV` value, once set up
        self.roots: list[str] = []
        self.since: float | None = None
        self._tools_ended = False

    def track_tools(self) -> None:
        """Record every process group below the app-server other than its own (`ps`), with
        its leader's start time, in `state.json` (`child_groups`) when one is new"""
        rpc = self.rpc
        self.tracked_at = time.monotonic()
        if rpc is None or not rpc.running():
            return
        table = process_table()
        if not table:
            return
        children: dict[int, list[int]] = {}
        for pid, (ppid, _, _) in table.items():
            children.setdefault(ppid, []).append(pid)
        below, todo = set(), [rpc.p.pid]
        while todo:
            for c in children.get(todo.pop(), []):
                if c not in below:
                    below.add(c)
                    todo.append(c)
        new = False
        for pid in below:
            pgid = table[pid][1]
            if pgid != rpc.pgid and pgid > 1 and pgid not in self.tool_groups:
                leader = table.get(pgid)
                self.tool_groups[pgid] = leader[2] if leader is not None else None
                new = True
        if new:
            self.save(child_groups=[[g, s] for g, s in sorted(self.tool_groups.items())])

    def end_tools(self) -> None:
        """A failure's end of the tools, the kill first: every recorded tool group and every
        process carrying the session's mark (`sweep`) SIGKILLed at once, no grace; then what
        the app-server is asked to end (no answer waited for), stdin closed, `END_WAIT_S` at
        most; the app-server's group killed, and the tools and the mark once more. Then
        `tools_unverified` is recorded, always: what the sweep cannot see may remain"""
        rpc = self.rpc
        if rpc is None or self._tools_ended:
            return
        self.track_tools()
        self.kill_tool_groups(polite=False)
        self.sweep()
        # whatever failed first: a tree tampered with is on record before the supervisor's
        # own git runs in it (a reopen's `checkout -B` writes through a symref own ref)
        if self.started or self.grant is not None:
            tampered = self.grant_changed()
            if tampered is not None:
                self.save(tree_tampered=tampered[:300])
        try:
            if rpc.running() and self.tid:
                if self.turn.get("id"):
                    rpc.request("turn/interrupt", {"threadId": self.tid,
                                                   "turnId": self.turn["id"]})
                rpc.request("thread/backgroundTerminals/clean", {"threadId": self.tid})
            assert rpc.p.stdin is not None
            rpc.p.stdin.close()
        except (Failure, OSError, ValueError, AssertionError):
            pass
        try:
            rpc.p.wait(END_WAIT_S)
        except subprocess.TimeoutExpired:
            pass
        rpc.kill()
        if rpc.running():
            try:
                rpc.p.wait(max(END_WAIT_S, 5.0))
            except subprocess.TimeoutExpired:
                pass
        self.kill_tool_groups(polite=False)
        self.sweep()
        # after a failure, always: a process that removed the mark and left the session's
        # directories is not seen, so none remaining is never claimed (verifier pass 3)
        self.save(tools_unverified="codex_tools_unverified")
        self._tools_ended = True

    def kill_tool_groups(self, polite: bool = True) -> bool:
        ok = True
        for pgid, started in sorted(self.tool_groups.items()):
            ok = holder.reap_group(pgid, started, grace=0.2, polite=polite) and ok
        return ok

    def sweep(self) -> bool:
        """Every process carrying this session's mark, or a daemon in its tree or temp dir
        (`holder.sweep_marked`), SIGKILLed; True once none is left"""
        return holder.sweep_marked(self.mark, tuple(self.roots), grace=1.0, since=self.since)

    def kill_child(self) -> None:
        self.end_tools()

    # -- setup

    def _check_setup_stop(self, where: str) -> None:
        if not (self.stopping or (self.d / "stop").exists()):
            return
        if self.state.get("failure"):
            raise _Abort
        raise Failure("start_failed", f"{where}: holder stopping")

    def call(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        """A setup request, answered while everything else is handled"""
        assert self.rpc is not None
        i = self.rpc.request(method, params)
        self.calls.add(i)
        try:
            deadline = time.monotonic() + SETUP_TIMEOUT_S
            while i not in self.waiting:
                self._check_setup_stop(method)
                if time.monotonic() >= deadline:
                    raise Failure("start_failed", f"{method}: no answer from codex")
                self.step(0.2)
            self._check_setup_stop(method)
            msg = self.waiting.pop(i)
        finally:
            self.calls.discard(i)
        if "error" in msg:
            raise Failure(_error_code(msg["error"]), f"{method}: {json.dumps(msg['error'])}")
        return msg.get("result") or {}

    def trust_hook(self, home: Path) -> None:
        """Trust the cluster's PreToolUse hook by the hash Codex reports, then require Codex to
        list it trusted and enabled (an untrusted hook is skipped without a word)"""
        cwd = str(self.spec["cwd"])
        source = os.path.realpath(home / "hooks.json")
        command = codex.hook_command(self.spec)

        def ours() -> list[dict[str, Any]]:
            got = self.call("hooks/list", {"cwds": [cwd]})
            rows = [h for e in got.get("data") or [] for h in e.get("hooks") or []]
            return [h for h in rows if os.path.realpath(str(h.get("sourcePath") or "/")) ==
                    source and h.get("eventName") == "preToolUse"
                    and h.get("command") == command]

        found = ours()
        if found and any(h.get("trustStatus") != "trusted" for h in found):
            with open(home / "config.toml", "a") as f:
                f.write(codex.trust_toml(found))
            found = ours()
        if len(found) != 1 or found[0].get("trustStatus") != "trusted" \
                or not found[0].get("enabled"):
            raise Failure("codex_unverified", "the cluster's hook is not listed trusted and "
                          f"enabled: {json.dumps(found)[:300]}")

    def setup(self) -> None:
        s = self.spec
        # the hook's and gate 2's, alike: as the supervisor read them composing the session
        # (`guard` in the launch); a launch without them, the holder's own environment
        s["guard"] = harness.guard_inputs(
            s["guard"] if isinstance(s.get("guard"), dict) else os.environ)
        self.save(guard=s["guard"])
        home = codex.codex_home(self.d)
        try:
            codex.write_home(home, s, codex.hooks_json(s))
            self.grant = codex.own_git_dir(s)  # the profile's: checked again every turn
        except holder.HolderError as e:
            raise Failure(e.code, e.detail) from None
        # the app-server of a holder that died (SIGKILL) may still run, with its background
        # terminals: ended before a second one starts on the same CODEX_HOME
        if not holder.reap_child(self.d):
            raise Failure("codex_still_running", "the app-server of an earlier holder did "
                          "not end")
        # this session's mark (the last one's was swept just above, from `state.json`), in
        # the app-server's environment: every tool inherits it. Saved before it starts
        self.mark = secrets.token_hex(16)
        self.roots = [r for r in (os.path.realpath(str(s["cwd"])), codex.session_tmp(s)) if r]
        self.since = time.time()
        self.save(tool_mark=self.mark, tool_roots=self.roots, tool_since=self.since,
                  tools_unverified=None, child_groups=[])
        env = app_server_env(s, home)
        env[holder.MARK_ENV] = self.mark
        with open(self.d / "codex.stderr", "ab") as stderr:
            self.rpc = Rpc([codex.CLI, "app-server"], str(s["cwd"]), env, stderr)
        # recorded before the app-server gets any request: the next holder or a stop must be
        # able to tell this group, and a group it cannot tell is ended
        started = None
        for _ in range(5):
            started = holder.start_time(self.rpc.pgid)
            if started is not None:
                break
            time.sleep(0.1)
        self.save(pid=os.getpid(), child_pgid=self.rpc.pgid, child_started=started,
                  status="starting")
        if started is None:
            holder.reap_child(self.d)
            raise Failure("codex_unrecorded", "the start time of the app-server just started "
                          "could not be read; it was ended")
        self.call("initialize", {"clientInfo": {"name": "cluster", "title": "cluster",
                                                "version": "1"},
                                 "capabilities": {"experimentalApi": True}})
        self.rpc.send({"method": "initialized", "params": {}})
        self.trust_hook(home)
        # no model named: none is sent, and Codex runs its own default (recorded as it
        # reports it; a model the price table does not know has no dollar estimate)
        params = {"cwd": s["cwd"], "approvalPolicy": codex.APPROVAL,
                  "developerInstructions": s["system_prompt"],
                  **({"model": s["model"]} if s.get("model") else {})}
        conv = self.state.get("conversation_id")
        if conv:
            got = self.call("thread/resume", {**params, "threadId": conv, "excludeTurns": True})
        else:
            got = self.call("thread/start", params)
        thread = got.get("thread") or {}
        self.tid, self.rollout = str(thread.get("id") or ""), str(thread.get("path") or "")
        if not self.tid or (conv and self.tid != conv):
            raise Failure("start_failed", f"codex gave thread {self.tid!r}")
        if got.get("approvalPolicy") != codex.APPROVAL:
            raise Failure("codex_unverified", f"approval policy {got.get('approvalPolicy')!r}")
        profile = got.get("activePermissionProfile") or {}
        if profile.get("id") != codex.PROFILE:
            raise Failure("codex_unverified", f"permission profile {profile!r}")
        self.model = str(s.get("model") or got.get("model") or "unknown")
        self._check_setup_stop("setup")
        # the hook reads a call's workdir from the rollout (`codex.hook_decide`)
        self.save(conversation_id=self.tid, rollout=self.rollout, model=self.model,
                  status="idle",
                  ready_at=time.time())

    # -- the loop

    def step(self, timeout: float) -> None:
        assert self.rpc is not None
        if self.turn and time.monotonic() - self.tracked_at >= TRACK_S:
            self.track_tools()
        began = self.rpc.partial_since
        if self.turn and began is not None \
                and time.monotonic() - began > holder.GATE_DEADLINE_S:
            # a line Codex began and did not end: a message the holder can never read
            self.fail("codex_malformed_request", "a line not ended within "
                      f"{holder.GATE_DEADLINE_S:.0f} s")
            return
        try:
            msg = self.rpc.inbox.get(timeout=timeout)
        except queue.Empty:
            return
        if msg is None:
            raise Failure("codex_exited", f"codex exited ({self.rpc.p.poll()})")
        if isinstance(msg, ReaderFailure):
            self.fail(msg.code, msg.detail)
            return
        why = malformed(msg)
        if why is not None:
            self.record({"type": "permission", "request": str(msg.get("method"))[:100],
                         "allowed": False, "reason": f"malformed: {why}"})
            self.fail("codex_malformed_request", why)
            return
        if "method" in msg and "id" in msg:
            self.on_request(msg)
        elif "method" in msg:
            self.on_note(msg["method"], msg.get("params") or {})
        elif msg.get("id") == self.starting:
            self.starting = None
            if "error" in msg and self.turn:
                self.turn["failure"] = ("codex_turn_failed", json.dumps(msg["error"])[:300])
                self.end_turn()
            elif self.turn:
                self.turn["id"] = ((msg.get("result") or {}).get("turn") or {}).get("id")
        elif msg.get("id") in self.steering:
            text = self.steering.pop(msg["id"])
            if "error" in msg:  # the turn ended first: the message starts the next one
                holder.post(self.d, text)
        elif msg.get("id") in self.calls:
            self.waiting[msg["id"]] = msg

    def run(self) -> None:
        try:
            self.setup()
        except _Abort:
            return
        self.started = True
        while not self.stopping:
            if (self.d / "stop").exists():
                return
            self.drain_inbox()
            self.step(POLL_S)

    def drain_inbox(self) -> None:
        inbox = self.d / "inbox"
        for f in sorted(inbox.glob("*.msg")) if inbox.is_dir() else []:
            if self.stopping or (self.turn and not self.turn.get("id")):
                return  # the turn's id is not known yet: steer once it is
            self.prompt(f.read_text())
            f.unlink(missing_ok=True)

    def grant_changed(self) -> str | None:
        """Why the git dir the profile grants is no longer the one the cluster made, every
        component a real directory (`codex.own_git_dir`, an `lstat` walk: no subprocess),
        or None. The grant lives as long as the app-server, so this runs before any input,
        before every accept, and before a turn ends. A check that errors is a change (fail
        closed). Detection only: the OS grant is fixed when the profile is built, so a
        command already approved can still write through a link swapped in between two
        checks; the guard refusing a replaced component is the prevention"""
        try:
            now = codex.own_git_dir(self.spec)
            if now is not None:
                codex.own_branch(self.spec, now)  # its HEAD, and its ref an object id
        except holder.HolderError as e:
            return e.detail
        except Exception as e:  # noqa: BLE001 - any error is a mismatch
            return f"the grant check failed: {e!r}"
        if now != self.grant:
            return f"the granted git dir was {self.grant}, it is now {now}"
        return None

    def check_grant(self) -> None:
        why = self.grant_changed()
        if why is not None:
            raise Failure("codex_tree_tampered", why)

    def prompt(self, text: str) -> None:
        assert self.rpc is not None
        self.check_grant()
        self.record({"type": "user", "message": {"role": "user", "content": text}})
        inp = [{"type": "text", "text": text, "text_elements": []}]
        if self.turn:
            self.steering[self.rpc.request("turn/steer", {
                "threadId": self.tid, "input": inp, "expectedTurnId": self.turn["id"]})] = text
            return
        self.turn = {"id": None, "items": {}, "usage": {}, "text": [], "failure": None}
        self.save(status="busy")
        self.starting = self.rpc.request("turn/start", {
            "threadId": self.tid, "input": inp, "effort": self.spec["effort"],
            **({"model": self.spec["model"]} if self.spec.get("model") else {})})

    # -- the app-server's requests: gate 2

    def on_request(self, msg: dict[str, Any]) -> None:
        assert self.rpc is not None
        method, p = msg["method"], msg.get("params") or {}
        item = str(p.get("itemId") or "")
        if p.get("threadId") not in (None, self.tid):
            self.rpc.send({"id": msg["id"], "error": {"code": -32601,
                                                      "message": "another thread: refused"}})
            self.record({"type": "permission", "request": method, "allowed": False,
                         "reason": f"thread {p.get('threadId')}"})
            self.fail("codex_unguarded_tool_call",
                      f"{method} for thread {p.get('threadId')}, not the session's")
            return
        if method in codex.REQUEST_KEYS:
            seen = self.turn["items"].get(item) if self.turn else None
            why = "stopping" if self.stopping else codex.request_refusal(
                method, p, (self.turn or {}).get("id"), seen)
            if why is not None:
                pass
            elif method == "item/commandExecution/requestApproval":
                why = codex.approve_command(
                    self.spec, codex.rollout_call(self.rollout, item), p.get("command"),
                    p.get("cwd"))
            else:
                why = codex.approve_changes(self.spec, (seen or {}).get("changes"),
                                            str(self.spec["cwd"]))
        else:
            self.rpc.send({"id": msg["id"], "error": {"code": -32601,
                                                      "message": f"{method} is refused"}})
            self.record({"type": "permission", "request": method, "allowed": False})
            return
        if not item or item in self.allowed or item in self.declined:
            why = why or f"an approval request for item {item!r} answered before"
        # every accept passes here: the grant is checked last, right before it
        tampered = self.grant_changed() if why is None else None
        why = why or tampered
        (self.allowed if why is None else self.declined).add(item)
        self.rpc.send({"id": msg["id"], "result": {"decision": codex.ACCEPT if why is None
                                                   else "decline"}})
        self.record({"type": "permission", "toolCallId": item, "request": method,
                     "allowed": why is None, "reason": why})
        if tampered is not None:
            self.fail("codex_tree_tampered", tampered)

    # -- notifications

    def on_note(self, method: str, p: dict[str, Any]) -> None:
        if p.get("threadId") not in (None, self.tid):
            if method not in FOREIGN_HARMLESS:
                self.fail("codex_unguarded_tool_call",
                          f"{method} on thread {p.get('threadId')}, not the session's")
            return
        if method == "turn/completed":
            if self.turn:
                t = p.get("turn") or {}
                if t.get("status") == "failed":
                    self.turn["failure"] = ("codex_turn_failed",
                                            json.dumps(t.get("error"))[:300])
                self.end_turn()
            return
        if method == "item/commandExecution/terminalInteraction":
            self.fail("codex_unguarded_tool_call",
                      f"input written to a running process ({p.get('itemId')})")
            return
        if method not in ("item/started", "item/completed"):
            if method == "thread/tokenUsage/updated" and self.turn:
                last = (p.get("tokenUsage") or {}).get("last") or {}
                for k, v in last.items():
                    if isinstance(v, int) and not isinstance(v, bool):
                        self.turn["usage"][k] = self.turn["usage"].get(k, 0) + max(v, 0)
            return
        it = p.get("item") or {}
        iid, kind = str(it.get("id") or ""), it.get("type")
        if kind in codex.TALK_ITEMS:
            if self.turn and method == "item/completed" and kind == "agentMessage" \
                    and isinstance(it.get("text"), str):
                self.turn["text"].append(it["text"])
            return
        if kind not in codex.TOOL_ITEMS:
            self.fail("codex_unguarded_tool_call", f"a {kind} item {iid}")
            return
        seen = {"type": kind}
        if self.turn:
            seen = self.turn["items"].setdefault(iid, seen)
        seen.update({k: it[k] for k in ("status", "changes", "command") if k in it})
        if method != "item/completed":
            return
        self.record({"type": "tool", "toolCallId": iid, "name": kind,
                     "input": it.get("command") or it.get("changes"),
                     "status": it.get("status"), "exitCode": it.get("exitCode"),
                     "late": not self.turn})
        failure = self.check_item(iid, seen)
        if failure is None:
            # every call that completed may have swapped a granted component: checked now,
            # not only before the next accept or at the turn's end
            tampered = self.grant_changed()
            failure = None if tampered is None else ("codex_tree_tampered", tampered)
        if failure is not None:
            self.fail(*failure)
        elif it.get("status") == "completed" and self.turn:
            self.post_tool(it)

    def post_tool(self, it: dict[str, Any]) -> None:
        """The canonical PostToolUse; mail it delivered is steered into the turn"""
        if it.get("type") == "commandExecution":
            tool, tool_input = "Bash", {"command": str(it.get("command") or "")}
        else:
            tool, tool_input = "Write", {"file_path": str(((it.get("changes") or [{}])[0]
                                                           or {}).get("path") or "")}
        out = self.hook(self.tid, "PostToolUse", {
            "tool_name": tool, "tool_input": tool_input, "tool_use_id": it.get("id"),
            "tool_response": {"exit_code": it.get("exitCode"),
                              "output": it.get("aggregatedOutput")}})
        for context in holder.mail_of(out):
            holder.post(self.d, context)

    def end_turn(self) -> None:
        assert self.rpc is not None
        t = self.turn
        u = t["usage"]
        if self.rpc.running():
            self.rpc.request("thread/backgroundTerminals/clean", {"threadId": self.tid})
        n = int(self.state.get("turns") or 0) + 1
        self.save(turns=n)
        cached = u.get("cachedInputTokens", 0)
        self.record({"type": "assistant", "message": {
            "id": f"codex-{self.tid}-{n}", "model": self.model, "role": "assistant",
            "content": [{"type": "text", "text": "\n".join(t["text"])}],
            "usage": {"input_tokens": max(u.get("inputTokens", 0) - cached, 0),
                      "output_tokens": u.get("outputTokens", 0),
                      "cache_read_input_tokens": cached,
                      "cache_creation_input_tokens": u.get("cacheWriteInputTokens", 0)}}})
        failure = t["failure"] or self.check(t)
        if failure is None:
            tampered = self.grant_changed()  # a swap in the last turn is no clean end
            failure = None if tampered is None else ("codex_tree_tampered", tampered)
        self.turn = {}
        if failure is not None:
            self.fail(*failure)
            return
        if not self.stopping:
            self.hook(self.tid, "Stop", {})
        self.save(status="idle")  # after Stop: `idle` means the store has the turn's end

    def check_item(self, iid: str, seen: Mapping[str, Any]) -> tuple[str, str] | None:
        """One command or patch Codex reported: it ran, or may have, unless the holder declined
        it and Codex reports it `declined` (the only exemption: positive evidence a gate
        stopped it; a call the hook refused has no item at all). Else it must have had the
        holder's accept and a hook allow"""
        kind = seen.get("type")
        if seen.get("status") == "declined" and iid in self.declined:
            return None
        if iid not in self.allowed:
            return "codex_unguarded_tool_call", f"{kind} {iid} ran without the holder's accept"
        if holder.hook_log(self.d).get(iid) != "allow":
            return "codex_hook_missing", f"{kind} {iid} ran with no hook allow"
        return None

    def check(self, t: Mapping[str, Any]) -> tuple[str, str] | None:
        """The per-turn check: every item of the turn (`check_item`)"""
        for iid, seen in t["items"].items():
            failure = self.check_item(iid, seen)
            if failure is not None:
                return failure
        return None

    def _check_turn_and_grant(self) -> tuple[str, str] | None:
        """Check an unfinished turn's reported items and whether the granted git dir or own
        branch ref was tampered with (once setup established the grant)"""
        if self.turn:
            failure = self.turn.get("failure") or self.check(self.turn)
            if failure is not None:
                return failure
        if self.started or self.grant is not None:
            tampered = self.grant_changed()
            if tampered is not None:
                return "codex_tree_tampered", tampered
        return None

    def ended(self, code: str, detail: str) -> None:
        """The holder ends on a failure (the app-server exited, a setup that failed, an
        error): an unfinished turn and the grant are checked first, and their verdict comes
        before this failure"""
        failure = self._check_turn_and_grant()
        if failure is not None:
            self.fail(*failure)
        if code in PAUSING:
            self.fail(code, detail)
        else:
            self.record_failure(code, detail)

    # -- stop

    def stop(self) -> None:
        """Interrupt the turn, clean its terminals, then close the app-server"""
        self.stopping = True
        rpc = self.rpc
        if rpc is None or self._tools_ended:
            return
        try:
            if self.turn and rpc.running():
                sent_interrupt = False
                if self.turn.get("id"):
                    rpc.request("turn/interrupt", {"threadId": self.tid,
                                                   "turnId": self.turn["id"]})
                    sent_interrupt = True
                deadline = time.monotonic() + INTERRUPT_WAIT_S
                while (self.turn and not self._tools_ended
                       and time.monotonic() < deadline and rpc.running()):
                    self.step(0.1)
                    if not sent_interrupt and self.turn and self.turn.get("id") and rpc.running():
                        rpc.request("turn/interrupt", {"threadId": self.tid,
                                                       "turnId": self.turn["id"]})
                        sent_interrupt = True
            if self.tid and rpc.running() and not self._tools_ended:
                rpc.request("thread/backgroundTerminals/clean", {"threadId": self.tid})
                time.sleep(0.2)
        except (Failure, OSError, ValueError):
            pass  # the app-server is gone: checked below before teardown finishes
        if not self._tools_ended:
            failure = self._check_turn_and_grant()
            if failure is not None:
                self.fail(*failure)
                return
        if self._tools_ended:
            return
        self.track_tools()
        rpc.close()
        ok = self.kill_tool_groups()
        if not (self.sweep() and ok):
            self.save(tools_unverified="codex_tools_unverified")
        # a tool may have tampered with the grant during polite shutdown before exit
        if self.started or self.grant is not None:
            tampered = self.grant_changed()
            if tampered is not None:
                self.fail("codex_tree_tampered", tampered)


def _error_code(error: Any) -> str:
    text = json.dumps(error).lower()
    if "modelnotfound" in text or "unknown model" in text or "badrequest" in text:
        return "config_invalid"
    if "unauthorized" in text or "login" in text:
        return "auth_failed"
    if "usagelimitexceeded" in text or "ratelimitexceeded" in text or "usage limit" in text:
        return "usage_limit"
    return "start_failed"


def main(_verb: str, argv: list[str]) -> int:
    """`cluster codex-holder <dir>`"""
    if len(argv) != 1:
        print("usage: cluster codex-holder <session dir>", file=sys.stderr)
        return 2
    d = Path(argv[0])
    if holder.take_lock(d) is None:
        return 0  # another holder holds the session
    h = Holder(d)
    signal.signal(signal.SIGTERM, lambda *_: setattr(h, "stopping", True))
    try:
        h.run()
    except Failure as e:
        print(f"codex-holder: {e}", file=sys.stderr)
        h.ended(e.code, e.detail)
    except Exception as e:  # noqa: BLE001 - recorded, then the holder ends
        h.ended(*uncaught(e, started=h.started))
        raise
    finally:
        try:
            h.stop()
        finally:
            h.save(status="stopped")
            (d / "stop").unlink(missing_ok=True)
    return 0


#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the hooks then allow nothing (`hook.complete`)
END_OF_MODULE = True
