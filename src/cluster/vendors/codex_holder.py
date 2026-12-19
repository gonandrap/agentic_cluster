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

import contextlib
import json
import os
import queue
import secrets
import shutil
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
                     "codex_tree_tampered", "codex_holder_error", "codex_still_running"})
#: `codex --version` timed out at the start (`verify`): transient, so not `PAUSING`
VERSION_TIMEOUT = "codex_version_timeout"

#: The members of a message's `params` the holder reads as objects
OBJECT_PARAMS = ("item", "turn", "tokenUsage")


def malformed(msg: Mapping[str, Any]) -> str | None:
    """THE shape check, at the single reader, before any handler reads the message: why it is
    not one the holder can read, or None. A response's `id` is a string or an integer (never a
    bool) and its `result` absent or an object; a request's or a notification's `method` a
    string, a request's `id` a string or an integer, `params` absent or an object, its
    `OBJECT_PARAMS` absent or objects, and `params.tokenUsage.last` absent or an object"""
    if "method" not in msg:
        if "id" not in msg or isinstance(msg["id"], bool) \
                or not isinstance(msg["id"], (str, int)):
            return f"response: id is a {type(msg.get('id')).__name__}"
        has_result, has_error = "result" in msg, "error" in msg
        if has_result == has_error:
            return "response: must have exactly one of result or error"
        if has_result and not isinstance(msg["result"], dict):
            return f"response: result is a {type(msg['result']).__name__}"
        if has_error and not isinstance(msg["error"], dict):
            return f"response: error is a {type(msg['error']).__name__}"
        return None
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
    tu = params.get("tokenUsage")
    if isinstance(tu, dict) and tu.get("last") is not None and not isinstance(tu["last"], dict):
        return f"{msg['method']}: params.tokenUsage.last is a {type(tu['last']).__name__}"
    if params.get("itemId") is not None and (isinstance(params["itemId"], bool)
                                            or not isinstance(params["itemId"], (str, int))):
        return f"{msg['method']}: params.itemId is a {type(params['itemId']).__name__}"
    item = params.get("item")
    if isinstance(item, dict):
        if item.get("type") is not None and not isinstance(item["type"], str):
            return f"{msg['method']}: params.item.type is a {type(item['type']).__name__}"
        if item.get("id") is not None and (isinstance(item["id"], bool)
                                           or not isinstance(item["id"], (str, int))):
            return f"{msg['method']}: params.item.id is a {type(item['id']).__name__}"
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
#: Valid terminal statuses of a `turn/completed` notification
TURN_STATUSES = frozenset({"completed", "interrupted", "failed"})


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


#: Item type -> PreToolUse tool name logged in `hooks.log` (`codex.py`)
_ITEM_HOOK_TOOL = {"commandExecution": codex.SHELL_TOOL, "fileChange": codex.PATCH_TOOL}


def _item_id(raw: Any) -> str:
    """Normalize a protocol item id (`str` or non-bool `int`, including `0`) to its string
    key; anything else becomes `""`"""
    if isinstance(raw, bool):
        return ""
    if isinstance(raw, (str, int)):
        return str(raw)
    return ""


def _change_paths(changes: Any) -> list[str]:
    """Every path a `fileChange` item touched (`path` and any `kind.move_path`), deduplicated
    in order; malformed entries are ignored rather than raising"""
    if not isinstance(changes, list):
        return []
    out: list[str] = []
    for c in changes:
        if not isinstance(c, dict):
            continue
        p = c.get("path")
        if isinstance(p, str) and p and p not in out:
            out.append(p)
        kind = c.get("kind")
        mp = kind.get("move_path") if isinstance(kind, dict) else None
        if isinstance(mp, str) and mp and mp not in out:
            out.append(mp)
    return out


class Holder(holder.Base):
    pausing = PAUSING
    name = "codex-holder"

    def __init__(self, d: Path) -> None:
        super().__init__(d)
        self.rpc: Rpc | None = None
        self.tid: str | None = None
        self.rollout: str = ""
        self.model = ""
        self.version = "?"
        self.waiting: dict[int, Any] = {}
        self.calls: set[int] = set()  # setup requests whose answers `call` waits for
        # turn/steer requests not answered yet: id -> (text, target_turn_no, inbox file)
        self.steering: dict[int, tuple[str, int, Path | None]] = {}
        self.turn: dict[str, Any] = {}  # the running turn; {} between turns
        self.turn_no = 0
        self.starting: int | None = None  # a turn/start not answered yet
        self._starting_text = ""
        self._starting_file: Path | None = None
        self._completed_starting_tid: str | None = None
        self._deferred_idle = False
        self._pending_failure: tuple[str, str] | None = None
        self._stopped = False
        self._owner_gone = False
        self.grant: str | None = None  # the git dir the profile grants (`codex.own_git_dir`)
        # every approval answered by `(turn_no, item_id, item_kind)`, plus item ids answered
        # or completed in this holder (never reused across calls or turns)
        self.allowed: set[tuple[int, str, str]] = set()
        self.declined: set[tuple[int, str, str]] = set()
        self.answered_ids: set[str] = set()
        self.completed_ids: set[str] = set()
        # items started in an ended/interrupted turn whose late `item/completed` has not
        # arrived yet: keeps their original turn number and kind until completion
        self.pending_items: dict[str, dict[str, Any]] = {}
        # `hooks.log` entry offset at holder start and per turn: prior holders' and prior
        # turns' entries never satisfy a later call
        self.hooks_start = len(self._hook_entries())
        self.hooks_mark: dict[int, int] = {}
        # the tool process groups seen below the app-server: pgid -> its leader's start time
        self.tool_groups: dict[int, str | None] = {}
        self.tracked_at = 0.0
        self.started = False  # setup done: an uncaught error is then `codex_holder_error`
        self.mark = ""  # this session's `holder.MARK_ENV` value, once set up
        self.roots: list[str] = []
        self.since: float | None = None
        self._tools_ended = False
        self._rpc_eof = False

    def _hook_entries(self) -> list[tuple[str, str, str]]:
        """`hooks.log` lines as `(call_id, tool_name, decision)` in order"""
        out: list[tuple[str, str, str]] = []
        try:
            for line in (self.d / "hooks.log").read_text().splitlines():
                parts = line.split("\t")
                if len(parts) >= 3:
                    out.append((parts[0], parts[1], parts[2]))
        except OSError:
            pass
        return out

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
        if new and self.d.is_dir():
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
        res = msg.get("result")
        if not isinstance(res, dict):
            raise Failure("codex_malformed_request",
                          f"{method}: result is a {type(res).__name__}")
        return res

    def trust_hook(self, home: Path) -> None:
        """Trust the cluster's PreToolUse hook by the hash Codex reports, then require Codex to
        list it trusted and enabled (an untrusted hook is skipped without a word)"""
        cwd = str(self.spec["cwd"])
        source = os.path.realpath(home / "hooks.json")
        command = codex.hook_command(self.spec)

        def ours() -> list[dict[str, Any]]:
            got = self.call("hooks/list", {"cwds": [cwd]})
            data = got.get("data")
            if data is None:
                data = []
            if not isinstance(data, list):
                raise Failure("codex_malformed_request",
                              f"hooks/list: data is a {type(data).__name__}")
            rows: list[dict[str, Any]] = []
            for e in data:
                if not isinstance(e, dict):
                    raise Failure("codex_malformed_request",
                                  f"hooks/list: data entry is a {type(e).__name__}")
                hooks = e.get("hooks")
                if hooks is None:
                    continue
                if not isinstance(hooks, list) or any(not isinstance(h, dict) for h in hooks):
                    raise Failure("codex_malformed_request",
                                  "hooks/list: hooks is not a list of objects")
                rows.extend(hooks)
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

    def verify(self) -> None:
        """The installed Codex must have passed the self-test (`codex_selftest.verify`, which
        runs it the first time a version is seen); else `codex_unverified`, which pauses"""
        from .. import guards
        from . import codex_selftest

        env = dict(os.environ)
        user_home = self.spec.get("user_home")
        if isinstance(user_home, str) and user_home:
            env["HOME"] = user_home
        guard = self.spec.get("guard")
        if isinstance(guard, Mapping):
            for name in harness.GUARD_FLAGS.values():
                env.pop(name, None)
            env.update(harness.guard_inputs(guard))
        ctx = guards.context(codex.gate_env(self.spec), self.spec.get("cwd"))
        env["PATH"] = os.pathsep.join(harness.safe_path(
            env.get("PATH", os.defpath), ctx, self.spec["cluster_home"],
            harness.tmp_roots(os.environ)))
        if not env["PATH"] or shutil.which(codex.CLI, path=env["PATH"]) is None:
            raise Failure("cli_missing", f"{codex.CLI} is not on safe PATH")
        try:
            version, why = codex_selftest.verify(env, Path(self.spec["cluster_home"]))
        except holder.HolderError as e:
            raise Failure(e.code, e.detail) from None
        if codex_selftest.timed_out(why):
            # a slow cold start, not a broken CLI: a session failure (not `PAUSING`), which
            # the supervisor retries within its start / respawn limits
            raise Failure(VERSION_TIMEOUT, why or "codex --version timed out")
        if why is not None or not version:
            raise Failure("codex_unverified", why or "codex --version printed no version")
        self.version = version

    def setup(self) -> None:
        from .. import build

        ver, commit = build.installed()
        s = self.spec
        # the hook's and gate 2's, alike: as the supervisor read them composing the session
        # (`guard` in the launch); a launch without them, the holder's own environment
        s["guard"] = harness.guard_inputs(
            s["guard"] if isinstance(s.get("guard"), dict) else os.environ)
        self.save(guard=s["guard"], version=ver, commit=commit)
        # the app-server of a holder that died (SIGKILL) may still run, with its background
        # terminals: ended before verifying, rewriting CODEX_HOME or starting a second one
        if not holder.reap_child(self.d):
            raise Failure("codex_still_running", "the app-server of an earlier holder did "
                          "not end")
        self.verify()
        home = codex.codex_home(self.d)
        try:
            codex.write_home(home, s, codex.hooks_json(s),
                             version=self.version, env=os.environ)
            self.grant = codex.own_git_dir(s)  # the profile's: checked again every turn
        except holder.HolderError as e:
            raise Failure(e.code, e.detail) from None
        # this session's mark (the last one's was swept just above, from `state.json`), in
        # the app-server's environment: every tool inherits it. Saved before it starts
        self.mark = secrets.token_hex(16)
        self.roots = [r for r in (os.path.realpath(str(s["cwd"])), codex.session_tmp(s)) if r]
        self.since = time.time()
        self.save(tool_mark=self.mark, tool_roots=self.roots, tool_since=self.since,
                  tools_unverified=None, child_groups=[])
        self.hooks_start = len(self._hook_entries())
        env = app_server_env(s, home)
        env[holder.MARK_ENV] = self.mark
        if not env["PATH"] or shutil.which(codex.CLI, path=env["PATH"]) is None:
            raise Failure("cli_missing", f"{codex.CLI} is not on safe PATH")
        self._check_setup_stop("setup")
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
        self.save(pid=os.getpid(),
                  pid_started=self.state.get("pid_started") or holder.start_time(os.getpid()),
                  version=ver, commit=commit, child_pgid=self.rpc.pgid,
                  child_started=started, status="starting")
        if started is None:
            # the holder's own child: killed and waited for (a group of the holder's own
            # zombie never empties for `reap_child`)
            self.rpc.kill()
            with contextlib.suppress(subprocess.TimeoutExpired):
                self.rpc.p.wait(5)
            raise Failure("codex_unrecorded", "the start time of the app-server just started "
                          "could not be read; it was ended")
        from . import codex_selftest

        init = self.call("initialize", {"clientInfo": {"name": "cluster", "title": "cluster",
                                                       "version": "1"},
                                        "capabilities": {"experimentalApi": True}})
        if not codex_selftest.version_matches(init.get("userAgent"), self.version):
            raise Failure("codex_unverified", f"the app-server reports {init.get('userAgent')!r}"
                          f", not the version that passed the self-test ({self.version})")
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
        thread = got.get("thread")
        if not isinstance(thread, dict):
            raise Failure("codex_malformed_request",
                          f"thread response: thread is a {type(thread).__name__}")
        raw_tid, raw_rollout = thread.get("id"), thread.get("path")
        self.tid = raw_tid if isinstance(raw_tid, str) else ""
        self.rollout = raw_rollout if isinstance(raw_rollout, str) else ""
        if not self.tid or (conv and self.tid != conv):
            raise Failure("codex_malformed_request", f"codex gave thread {raw_tid!r}")
        if got.get("approvalPolicy") != codex.APPROVAL:
            raise Failure("codex_unverified", f"approval policy {got.get('approvalPolicy')!r}")
        profile = got.get("activePermissionProfile")
        if not isinstance(profile, dict) or profile.get("id") != codex.PROFILE:
            raise Failure("codex_unverified", f"permission profile {profile!r}")
        self.model = str(s.get("model") or got.get("model") or "unknown")
        self._check_setup_stop("setup")
        # the hook reads a call's workdir from the rollout (`codex.hook_decide`)
        self.save(conversation_id=self.tid, rollout=self.rollout, model=self.model,
                  status="idle",
                  ready_at=time.time())

    # -- the loop

    def _consume_one(self, msg: dict[str, Any] | ReaderFailure) -> None:
        """Handle one non-EOF item from `self.rpc.inbox`"""
        if isinstance(msg, ReaderFailure):
            self._rpc_eof = True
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
        else:
            mid = msg.get("id")
            if isinstance(mid, int) and not isinstance(mid, bool):
                if mid == self.starting:
                    self.starting = None
                    start_text, start_file = self._starting_text, self._starting_file
                    completed_tid = self._completed_starting_tid
                    self._starting_text, self._starting_file = "", None
                    self._completed_starting_tid = None
                    if "error" in msg:
                        detail = json.dumps(msg["error"])[:300]
                        if self.turn:
                            self.turn["failure"] = ("codex_turn_failed", detail)
                            self.end_turn()
                        else:
                            self.fail("codex_turn_failed", detail)
                    else:
                        res = msg.get("result")
                        turn = res.get("turn") if isinstance(res, dict) else None
                        tid = turn.get("id") if isinstance(turn, dict) else None
                        if not isinstance(tid, str) or not tid:
                            self.fail("codex_malformed_request",
                                      f"turn/start gave no turn id: {json.dumps(res)[:200]}")
                            return
                        if completed_tid is not None and tid != completed_tid:
                            self.fail("codex_malformed_request",
                                      f"turn/start gave turn {tid!r}, not {completed_tid!r}")
                            return
                        if start_file is not None:
                            start_file.unlink(missing_ok=True)
                        if start_text:
                            self.record({"type": "user",
                                         "message": {"role": "user", "content": start_text}})
                        if self.turn:
                            self.turn["id"] = tid
                        elif self._deferred_idle and not self.steering:
                            self._deferred_idle = False
                            if not self.stopping:
                                self.hook(self.tid, "Stop", {})
                            self.save(status="idle")
                elif mid in self.steering:
                    text, target_turn, msg_file = self.steering.pop(mid)
                    if "error" in msg:  # turn ended first or refused steer: wait for next turn
                        if self.turn and self.turn.get("no") == target_turn:
                            self.turn["no_steer"] = True
                        if msg_file is None:
                            holder.post(self.d, text)
                    else:
                        if msg_file is not None:
                            msg_file.unlink(missing_ok=True)
                        self.record({"type": "user",
                                     "message": {"role": "user", "content": text}})
                    if (self._deferred_idle and not self.steering
                            and self.starting is None and not self.turn):
                        self._deferred_idle = False
                        if not self.stopping:
                            self.hook(self.tid, "Stop", {})
                        self.save(status="idle")
                elif mid in self.calls:
                    self.waiting[mid] = msg

    def drain_rpc(self, *, wait_eof: float = 0.0) -> None:
        """Process every unread message or `ReaderFailure` on `self.rpc.inbox` without raising
        `codex_exited`; when `wait_eof > 0` and the child has exited, wait up to `wait_eof`
        for the reader thread to finish posting buffered output and its end"""
        rpc = self.rpc
        if rpc is None:
            return
        deadline = time.monotonic() + wait_eof
        while not self._tools_ended:
            try:
                msg = rpc.inbox.get_nowait()
            except queue.Empty:
                if (self._rpc_eof or wait_eof <= 0 or rpc.running()
                        or time.monotonic() >= deadline):
                    return
                left = min(0.02, max(deadline - time.monotonic(), 0.0))
                try:
                    msg = rpc.inbox.get(timeout=left)
                except queue.Empty:
                    continue
            if msg is None:
                self._rpc_eof = True
                return
            try:
                self._consume_one(msg)
            except Failure:
                continue  # e.g. a reply to a dead child: keep draining queued violations
            except Exception as e:  # noqa: BLE001 - never abort ended()/stop() teardown
                code, detail = uncaught(e, started=self.started)
                if code in PAUSING:
                    self.fail(code, detail)
                elif self._pending_failure is None:
                    self._pending_failure = (code, detail)
                return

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
            msg = (self.rpc.inbox.get_nowait() if timeout <= 0
                   else self.rpc.inbox.get(timeout=timeout))
        except queue.Empty:
            return
        if msg is None:
            self._rpc_eof = True
            raise Failure("codex_exited", f"codex exited ({self.rpc.p.poll()})")
        self._consume_one(msg)

    def run(self) -> None:
        try:
            self.setup()
        except _Abort:
            return
        self.started = True
        assert self.rpc is not None
        while not self.stopping:
            if (self.d / "stop").exists():
                return
            while not self.stopping and not self.rpc.inbox.empty():
                self.step(0.0)
            if self.stopping:
                return
            self.drain_inbox()
            if self.stopping:
                return
            self.step(POLL_S)

    def drain_inbox(self) -> None:
        inbox = self.d / "inbox"
        for f in sorted(inbox.glob("*.msg")) if inbox.is_dir() else []:
            if (self.stopping
                    or self.starting is not None
                    or self.steering
                    or (self.turn and (not self.turn.get("id")
                                       or self.turn.get("no_steer")))):
                return  # one in-flight start/steer at a time: preserves order & durability
            self.prompt(f.read_text(), msg_file=f)
            return  # wait for Codex's answer before unlinking or sending the next message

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

    def prompt(self, text: str, *, msg_file: Path | None = None) -> None:
        assert self.rpc is not None
        self.check_grant()
        inp = [{"type": "text", "text": text, "text_elements": []}]
        if self.turn:
            target_turn = int(self.turn.get("no", self.turn_no))
            req_id = self.rpc.request("turn/steer", {
                "threadId": self.tid, "input": inp, "expectedTurnId": self.turn["id"]})
            self.steering[req_id] = (text, target_turn, msg_file)
            return
        self._deferred_idle = False
        self.turn_no += 1
        self.hooks_mark[self.turn_no] = len(self._hook_entries())
        self.turn = {"id": None, "no": self.turn_no, "items": {}, "usage": {}, "text": [],
                     "failure": None}
        self.save(status="busy")
        self._starting_text = text
        self._starting_file = msg_file
        self.starting = self.rpc.request("turn/start", {
            "threadId": self.tid, "input": inp, "effort": self.spec["effort"],
            **({"model": self.spec["model"]} if self.spec.get("model") else {})})

    # -- the app-server's requests: gate 2

    def on_request(self, msg: dict[str, Any]) -> None:
        assert self.rpc is not None
        method, p = msg["method"], msg.get("params") or {}
        item = _item_id(p.get("itemId"))
        if p.get("threadId") not in (None, self.tid):
            self.record({"type": "permission", "request": method, "allowed": False,
                         "reason": f"thread {p.get('threadId')}"})
            with contextlib.suppress(Failure):
                self.rpc.send({"id": msg["id"], "error": {"code": -32601,
                                                          "message": "another thread: refused"}})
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
            self.record({"type": "permission", "request": method, "allowed": False})
            self.rpc.send({"id": msg["id"], "error": {"code": -32601,
                                                      "message": f"{method} is refused"}})
            return
        item_kind = ("commandExecution" if method == "item/commandExecution/requestApproval"
                     else "fileChange")
        turn_no = int(self.turn.get("no", self.turn_no)) if self.turn else self.turn_no
        key = (turn_no, item, item_kind)
        if (not item or item in self.answered_ids or item in self.completed_ids
                or item in self.pending_items):
            why = why or f"an approval request for item {item!r} answered before"
        # every accept passes here: the grant is checked last, right before it
        tampered = self.grant_changed() if why is None else None
        why = why or tampered
        if item:
            self.answered_ids.add(item)
            if why is None:
                self.allowed.add(key)
            elif key not in self.allowed:
                self.declined.add(key)
        self.record({"type": "permission", "toolCallId": item, "request": method,
                     "allowed": why is None, "reason": why})
        if tampered is not None:
            with contextlib.suppress(Failure):
                self.rpc.send({"id": msg["id"], "result": {"decision": "decline"}})
            self.fail("codex_tree_tampered", tampered)
            return
        self.rpc.send({"id": msg["id"], "result": {"decision": codex.ACCEPT if why is None
                                                   else "decline"}})

    # -- notifications

    def on_note(self, method: str, p: dict[str, Any]) -> None:
        if p.get("threadId") not in (None, self.tid):
            if method not in FOREIGN_HARMLESS:
                self.fail("codex_unguarded_tool_call",
                          f"{method} on thread {p.get('threadId')}, not the session's")
            return
        if method == "turn/completed":
            t = p.get("turn")
            if not isinstance(t, dict):
                self.fail("codex_malformed_request", "turn/completed without a turn object")
                return
            tid, status = t.get("id"), t.get("status")
            if not isinstance(tid, str) or not tid or status not in TURN_STATUSES:
                self.fail("codex_malformed_request",
                          f"turn/completed with invalid turn id={tid!r} status={status!r}")
                return
            if not self.turn:
                return
            cur_id = self.turn.get("id")
            if cur_id is not None and tid != cur_id:
                return  # stale turn/completed for another turn: keep current turn open
            if status == "failed":
                self.turn["failure"] = ("codex_turn_failed",
                                        json.dumps(t.get("error"))[:300])
            if self.starting is not None and cur_id is None:
                self._completed_starting_tid = tid
            self.end_turn()
            return
        if method == "item/commandExecution/terminalInteraction":
            self.fail("codex_unguarded_tool_call",
                      f"input written to a running process ({p.get('itemId')})")
            return
        if method not in ("item/started", "item/completed"):
            if method == "thread/tokenUsage/updated" and self.turn:
                tu = p.get("tokenUsage")
                last = tu.get("last") if isinstance(tu, dict) else None
                if last is not None and not isinstance(last, dict):
                    self.fail("codex_malformed_request",
                              f"tokenUsage.last is a {type(last).__name__}")
                    return
                for k, v in (last or {}).items():
                    if isinstance(v, int) and not isinstance(v, bool):
                        self.turn["usage"][k] = self.turn["usage"].get(k, 0) + max(v, 0)
            return
        it = p.get("item") or {}
        kind = it.get("type")
        if not isinstance(kind, str):
            self.fail("codex_malformed_request", f"item.type is a {type(kind).__name__}")
            return
        iid = _item_id(it.get("id"))
        if kind in codex.TALK_ITEMS:
            if self.turn and method == "item/completed" and kind == "agentMessage" \
                    and isinstance(it.get("text"), str):
                self.turn["text"].append(it["text"])
            return
        if kind not in codex.TOOL_ITEMS:
            self.fail("codex_unguarded_tool_call", f"a {kind} item {iid}")
            return
        if not iid:
            self.fail("codex_unguarded_tool_call", f"a {kind} item with no id")
            return
        if iid in self.completed_ids:
            self.fail("codex_unguarded_tool_call",
                      f"{kind} {iid} reused an earlier item id")
            return
        if method == "item/started":
            if not self.turn:
                self.fail("codex_unguarded_tool_call",
                          f"{kind} {iid} started outside an active turn")
                return
            if iid in self.pending_items or iid in self.turn["items"]:
                self.fail("codex_unguarded_tool_call",
                          f"{kind} {iid} reused an existing item id")
                return
            turn_no = int(self.turn.get("no", self.turn_no))
            seen: dict[str, Any] = {"type": kind, "turn": turn_no}
            seen.update({k: it[k] for k in ("status", "changes", "command")
                         if it.get(k) is not None})
            self.turn["items"][iid] = seen
            return
        # method == "item/completed"
        late = False
        if iid in self.pending_items:
            seen = self.pending_items.pop(iid)
            if seen.get("type") != kind:
                self.fail("codex_unguarded_tool_call",
                          f"{kind} {iid} changed type from {seen.get('type')}")
                return
            late = True
        elif self.turn:
            existing = self.turn["items"].get(iid)
            if existing is not None and existing.get("type") != kind:
                self.fail("codex_unguarded_tool_call",
                          f"{kind} {iid} changed type from {existing.get('type')}")
                return
            turn_no = int(self.turn.get("no", self.turn_no))
            seen = self.turn["items"].setdefault(iid, {"type": kind, "turn": turn_no})
        else:
            seen = {"type": kind, "turn": self.turn_no}
            late = True
        seen.update({k: it[k] for k in ("status", "changes", "command")
                     if it.get(k) is not None})
        self.record({"type": "tool", "toolCallId": iid, "name": kind,
                     "input": it.get("command") or it.get("changes"),
                     "status": it.get("status"), "exitCode": it.get("exitCode"),
                     "late": late})
        failure = self.check_item(iid, seen)
        self.completed_ids.add(iid)
        if failure is None:
            # every call that completed may have swapped a granted component: checked now,
            # not only before the next accept or at the turn's end
            tampered = self.grant_changed()
            failure = None if tampered is None else ("codex_tree_tampered", tampered)
        if failure is not None:
            self.fail(*failure)
        elif it.get("status") == "completed" and self.turn and not late:
            self.post_tool(it, seen)

    def post_tool(self, it: dict[str, Any], seen: Mapping[str, Any] | None = None) -> None:
        """The canonical PostToolUse; mail it delivered is steered into the turn"""
        if it.get("type") == "commandExecution":
            calls: list[tuple[str, dict[str, Any]]] = [
                ("Bash", {"command": str(it.get("command") or (seen or {}).get("command") or "")}),
            ]
        else:
            raw_changes = it.get("changes")
            if not isinstance(raw_changes, list):
                raw_changes = (seen or {}).get("changes")
            paths = _change_paths(raw_changes)
            calls = [("Write", {"file_path": p}) for p in (paths or [""])]
        for tool, tool_input in calls:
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
            with contextlib.suppress(Failure):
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
        for iid, seen in t["items"].items():
            if iid not in self.completed_ids:
                self.pending_items[iid] = seen
        self.turn = {}
        if failure is not None:
            self.fail(*failure)
            return
        if self.steering or self.starting is not None:
            # a steer or this turn's own turn/start reply is still in flight: keep `busy`
            # and wait for its answer before emitting Stop/idle or starting the next turn
            self._deferred_idle = True
            return
        if not self.stopping:
            self.hook(self.tid, "Stop", {})
        self.save(status="idle")  # after Stop: `idle` means the store has the turn's end

    def check_item(self, iid: str, seen: Mapping[str, Any]) -> tuple[str, str] | None:
        """One command or patch Codex reported: it ran, or may have, unless the holder never
        accepted it, declined it, and Codex reports it `declined` (the only exemption:
        positive evidence a gate stopped it; a call the hook refused has no item at all). Else
        it must have had the holder's accept for this turn and item kind, and a hook allow
        recorded in this turn for this tool"""
        kind = str(seen.get("type") or "")
        if not iid:
            return "codex_unguarded_tool_call", f"{kind} with no item id"
        turn_no = int(seen.get("turn", self.turn_no))
        key = (turn_no, iid, kind)
        if seen.get("status") == "declined" and key not in self.allowed and key in self.declined:
            return None
        if key not in self.allowed:
            return "codex_unguarded_tool_call", f"{kind} {iid} ran without the holder's accept"
        mark = self.hooks_mark.get(turn_no, self.hooks_start)
        hook_tool = _ITEM_HOOK_TOOL.get(kind)
        mine = [e[2] for e in self._hook_entries()[mark:]
                if e[0] == iid and e[1] == hook_tool]
        if not mine or mine[-1] != "allow":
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

    def _repost_unanswered(self) -> None:
        """Any unanswered `prompt(text)` without an inbox file on disk is re-posted before
        exit; messages from `drain_inbox()` already stay on disk until Codex answers"""
        if self._starting_file is None and self._starting_text:
            holder.post(self.d, self._starting_text)
        self.starting, self._starting_text, self._starting_file = None, "", None
        self._completed_starting_tid = None
        for text, _turn_no, msg_file in self.steering.values():
            if msg_file is None and text:
                holder.post(self.d, text)
        self.steering.clear()

    def _flush_pending_failure(self) -> None:
        if self._pending_failure is not None:
            code, detail = self._pending_failure
            self._pending_failure = None
            self.record_failure(code, detail)

    def ended(self, code: str, detail: str) -> None:
        """The holder ends on a failure (the app-server exited, a setup that failed, an
        error): pausing failures kill tools immediately; non-pausing failures run full `stop()`
        teardown (draining output, closing rpc, reaping tools, checking turn/grant) BEFORE
        recording the non-pausing code so any pausing violation found during teardown wins"""
        if code in PAUSING:
            self.drain_rpc(
                wait_eof=0.5 if self.rpc is not None and not self.rpc.running() else 0.0)
            if not self._tools_ended:
                failure = self._check_turn_and_grant()
                if failure is not None:
                    self.fail(*failure)
            self.fail(code, detail)
            self.drain_rpc(wait_eof=0.5)
            self._repost_unanswered()
            self._stopped = True
            return
        if self._pending_failure is None:
            self._pending_failure = (code, detail)
        self.stop()
        self._flush_pending_failure()

    # -- stop

    def stop(self) -> None:
        """Interrupt the turn, clean its terminals, then close the app-server"""
        self.stopping = True
        if self._stopped:
            return
        try:
            rpc = self.rpc
            if rpc is None or self._tools_ended:
                return
            if self._owner_gone:
                with contextlib.suppress(OSError, ValueError, AssertionError):
                    assert rpc.p.stdin is not None
                    rpc.p.stdin.close()
                rpc.kill()
                with contextlib.suppress(subprocess.TimeoutExpired):
                    rpc.p.wait(2.0)
                self.kill_tool_groups(polite=False)
                return
            try:
                self.drain_rpc()
                if self.turn and not self._tools_ended:
                    sent_interrupt = False
                    if self.turn.get("id") and rpc.running():
                        rpc.request("turn/interrupt", {"threadId": self.tid,
                                                       "turnId": self.turn["id"]})
                        sent_interrupt = True
                    deadline = time.monotonic() + INTERRUPT_WAIT_S
                    while self.turn and not self._tools_ended and time.monotonic() < deadline:
                        if not rpc.running() and rpc.inbox.empty():
                            self.drain_rpc(wait_eof=0.5)
                            break
                        self.step(0.1)
                        if (not sent_interrupt and self.turn and self.turn.get("id")
                                and rpc.running()):
                            rpc.request("turn/interrupt", {"threadId": self.tid,
                                                           "turnId": self.turn["id"]})
                            sent_interrupt = True
                if self.tid and rpc.running() and not self._tools_ended:
                    rpc.request("thread/backgroundTerminals/clean", {"threadId": self.tid})
                    time.sleep(0.2)
            except (Failure, OSError, ValueError):
                pass  # the app-server is gone: drained & checked below before teardown finishes
            except Exception as e:  # noqa: BLE001 - record error, never skip closing rpc & tools
                code, detail = uncaught(e, started=self.started)
                if code in PAUSING:
                    self.fail(code, detail)
                elif self._pending_failure is None:
                    self._pending_failure = (code, detail)
            self.drain_rpc(wait_eof=0.5 if not rpc.running() else 0.0)
            if not self._tools_ended:
                failure = self._check_turn_and_grant()
                if failure is not None:
                    self.fail(*failure)
                    return
            if self._tools_ended:
                return
            self.track_tools()
            rpc.close()
            self.drain_rpc(wait_eof=0.5)
            if self._tools_ended:
                return
            ok = self.kill_tool_groups()
            if not (self.sweep() and ok) and self.d.is_dir():
                self.save(tools_unverified="codex_tools_unverified")
            # a tool or late output may have tampered with the grant during polite shutdown
            if self.d.is_dir():
                failure = self._check_turn_and_grant()
                if failure is not None:
                    self.fail(*failure)
        finally:
            self._stopped = True
            if self.d.is_dir():
                self._repost_unanswered()
                self._flush_pending_failure()


def _error_code(error: Any) -> str:
    text = json.dumps(error).lower()
    if "modelnotfound" in text or "unknown model" in text or "badrequest" in text:
        return "config_invalid"
    if "unauthorized" in text or "login" in text:
        return "auth_failed"
    if "usagelimitexceeded" in text or "ratelimitexceeded" in text or "usage limit" in text:
        return "usage_limit"
    return "start_failed"


def _cluster_home(d: Path, spec: Mapping[str, Any]) -> Path | None:
    raw = spec.get("cluster_home") or os.environ.get("CLUSTER_HOME")
    if isinstance(raw, str) and raw:
        return Path(raw)
    resolved = d.resolve()
    return resolved.parents[2] if len(resolved.parents) >= 3 else None


def main(_verb: str, argv: list[str]) -> int:
    """`cluster codex-holder <dir>`"""
    if len(argv) != 1:
        print("usage: cluster codex-holder <session dir>", file=sys.stderr)
        return 2
    d = Path(argv[0])
    fd = holder.take_lock(d)
    if fd is None:
        return 0  # another holder holds the session
    h = Holder(d)
    h.save(pid=os.getpid(), pid_started=holder.start_time(os.getpid()))
    signal.signal(signal.SIGTERM, lambda *_: setattr(h, "stopping", True))

    def _on_owner_gone() -> None:
        h._owner_gone = True
        h.stopping = True

    def _force_kill() -> None:
        rpc = h.rpc
        if rpc is not None:
            with contextlib.suppress(OSError):
                rpc.kill()
        with contextlib.suppress(Exception):
            h.kill_tool_groups(polite=False)
        if rpc is None and d.is_dir():
            state = holder.read_json(d / "state.json")
            pgid = state.get("child_pgid")
            if isinstance(pgid, int) and not isinstance(pgid, bool) and pgid > 1:
                with contextlib.suppress(Exception):
                    holder.reap_group(pgid, state.get("child_started"), grace=0.2, polite=False)

    stop_watchdog = holder.start_test_watchdog(d, _on_owner_gone, _force_kill)
    from .. import procs, schema

    cluster_home = _cluster_home(d, h.spec)
    try:
        with procs.running("codex-holder", cluster_home, session_dir=str(d),
                           schema_version=schema.SCHEMA_VERSION):
            try:
                h.run()
            except Failure as e:
                print(f"codex-holder: {e}", file=sys.stderr)
                if d.is_dir():
                    h.ended(e.code, e.detail)
            except Exception as e:  # noqa: BLE001 - recorded, then the holder ends
                if d.is_dir():
                    h.ended(*uncaught(e, started=h.started))
                raise
            finally:
                try:
                    h.stop()
                finally:
                    if d.is_dir():
                        with contextlib.suppress(OSError):
                            h.save(status="stopped")
                        (d / "stop").unlink(missing_ok=True)
    finally:
        stop_watchdog()
        with contextlib.suppress(OSError):
            os.close(fd)
    return 0


#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the hooks then allow nothing (`hook.complete`)
END_OF_MODULE = True
