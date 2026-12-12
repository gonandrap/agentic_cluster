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
import signal
import subprocess
import threading
import time
from collections.abc import Mapping
from typing import IO, Any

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


END_OF_MODULE = True
