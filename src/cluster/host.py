"""`cluster host run <dir>`: the session host of a CLI with no daemon of its own (docs/vendors.md
3.2, decision D9). Internal: started by the hosted adapter (`vendors.hosted`), never by a user.

One host per session, detached (its own session and process group, re-parented to init so it
outlives the supervisor that started it and leaves no zombie behind). Its directory,
`$CLUSTER_HOME/clusters/<cid>/hosts/<session_id>/`, holds:

- `spec.json`   what the adapter composed: vendor, role, identity, cwd (no secrets)
- `state.json`  pid, `status` (`idle` | `busy` | `exited`), the vendor session id, name, cwd,
                `started_at`, the last turn's `failure`; replaced atomically, written only here
                (the adapter seeds the vendor session id before a host that resumes it starts)
- `inbox/`      one file per message, taken in name order (names starting `.` are partial)
- `transcript.jsonl`  the canonical transcript (`transcript.usage`, `sessions.turn_usage_limit`)
- `stream.jsonl`      the CLI's raw event stream, for debugging
- `host.log`, `turn.err`  the host's own log and the last turn's stderr
- `host.lock`   held for the host's life: a second host for the directory exits at once

The loop: take the next message (deleted as it is taken: an interrupted turn is continued by
reconcile's "You were interrupted", never replayed); run one CLI turn (the adapter's argv,
the prompt on stdin); read its JSON event stream through the adapter (`Hosted.parse_event`);
record the vendor session id from the first event that names it; append the user's prompt and
one assistant entry per turn carrying the turn's usage to the transcript; at the turn's end run
the canonical `Stop` (or `StopFailure`) hook path (`hook.run`, the same store effects as a
Claude session's hook); go idle; wait for the inbox.

A failed turn is classified by the adapter (`Vendor.classify`). An environment failure
(`usage_limit`, `auth_failed`, `cli_missing`) pauses the order through the one path every
start failure takes (`adapter.note_start_failure`); a usage limit also writes the transcript
entry `sessions.turn_usage_limit` reads and, with the bundle's `auto_continue`, the host sends
itself "continue" once the printed reset has passed (as Claude's `autoContinueAtUsageLimit`).

SIGTERM (or SIGINT): the turn's process is told to stop (SIGTERM, SIGKILL after
`CHILD_GRACE_S`) and the host exits with `status: exited` and no pid. A SIGKILL leaves the pid
in `state.json`, which is why liveness is always read from the pid (`roster.pid_alive`), never
from `status`.
"""

import fcntl
import json
import os
import signal
import subprocess
import sys
import threading
import time
import uuid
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
ENV_FAILURES = ("usage_limit", "auth_failed", "cli_missing")


def host_dir(home: Path, cluster_id: str, session_id: str) -> Path:
    return Path(home) / "clusters" / cluster_id / "hosts" / session_id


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
    """A live host: the process exists, is not a zombie, and leads its own process group (a
    recycled pid almost never does)"""
    from .roster import pid_alive

    if not pid_alive(pid):
        return False
    try:
        return os.getpgid(pid) == pid
    except OSError:
        return False


def live_pid(directory: Path) -> int | None:
    pid = read_json(directory / "state.json").get("pid")
    return pid if alive(pid) else None


def _now_iso() -> str:
    t = time.time()
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t)) + f".{int(t % 1 * 1000):03d}Z"


class Host:
    """One session's loop (see the module docstring)"""

    def __init__(self, directory: Path) -> None:
        self.dir = directory
        self.stopping = False
        self.child: subprocess.Popen[bytes] | None = None
        self.log: IO[str] = open(directory / "host.log", "a", buffering=1)  # noqa: SIM115

    # -- state

    def spec(self) -> dict[str, Any]:
        return read_json(self.dir / "spec.json")

    def state(self) -> dict[str, Any]:
        return read_json(self.dir / "state.json")

    def update(self, **fields: Any) -> dict[str, Any]:
        state = {**self.state(), **fields}
        write_json(self.dir / "state.json", state)
        return state

    def note(self, text: str) -> None:
        self.log.write(f"{_now_iso()} {text}\n")

    def adapter(self, spec: dict[str, Any]) -> Any:
        from . import vendors

        found = vendors.registered(str(spec.get("vendor") or ""))
        if found is None or not hasattr(found, "parse_event"):
            raise RuntimeError(f"no hosted adapter for vendor {spec.get('vendor')!r}")
        return found

    # -- the loop

    def run(self) -> int:
        lock = open(self.dir / "host.lock", "a")  # noqa: SIM115 - held for the host's life
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.note("another host holds this directory: exiting")
            return 0
        signal.signal(signal.SIGTERM, self._on_signal)
        signal.signal(signal.SIGINT, self._on_signal)
        spec = self.spec()
        self.update(pid=os.getpid(), status="idle", name=spec.get("name"), cwd=spec.get("cwd"),
                    started_at=time.time(), vendor=spec.get("vendor"))
        self.note(f"host {os.getpid()} up")
        try:
            while not self.stopping:
                msgs = pending(self.dir)
                if not msgs:
                    self._maybe_continue()
                    time.sleep(POLL_S)
                    continue
                path = msgs[0]
                try:
                    text = path.read_text()
                finally:
                    path.unlink(missing_ok=True)
                self.turn(text)
        except Exception as e:  # noqa: BLE001 - logged; the state below says the host is gone
            self.note(f"host failed: {type(e).__name__}: {e}")
            raise
        finally:
            self._stop_child()
            self.update(pid=None, status="exited", exited_at=time.time())
            self.note("host exited")
        return 0

    def _on_signal(self, signum: int, _frame: Any) -> None:
        self.stopping = True
        child = self.child
        if child is not None and child.poll() is None:
            try:
                child.send_signal(signal.SIGTERM)
            except OSError:
                pass

    def _stop_child(self) -> None:
        child = self.child
        if child is None or child.poll() is not None:
            return
        try:
            child.send_signal(signal.SIGTERM)
            child.wait(CHILD_GRACE_S)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()
        except OSError:
            pass

    def _maybe_continue(self) -> None:
        """A usage-limit turn with `auto_continue`: once its reset has passed, continue"""
        failure = self.state().get("failure") or {}
        retry_at = failure.get("retry_at")
        if isinstance(retry_at, int | float) and time.time() >= retry_at:
            self.update(failure={**failure, "retry_at": None})
            post(self.dir, CONTINUE)

    # -- one turn

    def turn(self, text: str) -> None:
        spec = self.spec()
        adapter = self.adapter(spec)
        state = self.update(status="busy", failure=None, turn_started_at=time.time(),
                            turns=int(self.state().get("turns") or 0) + 1)
        vsid = state.get("vendor_session_id")
        transcript = self.dir / "transcript.jsonl"
        self._append(transcript, {"type": "user", "timestamp": _now_iso(),
                                  "message": {"role": "user", "content": text}})
        argv = adapter.turn_argv(spec, vsid)
        env = adapter.turn_env(spec, os.environ)
        self.note(f"turn {state['turns']}: {argv[:3]} resume={bool(vsid)}")
        usage: dict[str, int] | None = None
        said, failure, ended = "", "", False
        rc: int | None = None
        with open(self.dir / "turn.err", "wb") as err, \
                open(self.dir / "stream.jsonl", "ab") as stream:
            try:
                self.child = subprocess.Popen(argv, cwd=spec.get("cwd") or None, env=env,
                                              stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                              stderr=err)
            except OSError as e:
                failure, rc = f"{argv[0]}: {e.strerror or e}", 127
            else:
                self._feed(self.child, text)
                assert self.child.stdout is not None
                for line in self.child.stdout:
                    stream.write(line)
                    stream.flush()
                    for ev in self._parse(adapter, line):
                        kind, value = ev.kind, ev.value
                        if kind == "session" and value and not vsid:
                            vsid = value
                            self.update(vendor_session_id=vsid)
                        elif kind == "usage" and isinstance(value, dict):
                            usage = value
                        elif kind == "text" and isinstance(value, str):
                            said = value
                        elif kind == "end":
                            ended = True
                        elif kind == "failure" and isinstance(value, str):
                            failure = value
                rc = self.child.wait()
        self.child = None
        if self.stopping:
            self.note("stopped mid-turn")
            return
        if usage is not None:
            self._append(transcript, {"type": "assistant", "timestamp": _now_iso(),
                                      "message": {"id": f"turn_{uuid.uuid4().hex}",
                                                  "role": "assistant",
                                                  "model": spec.get("model") or adapter.name,
                                                  "content": [{"type": "text", "text": said}],
                                                  "usage": usage}})
        if ended and not failure and rc == 0:
            self._stop_hook("Stop", spec, vsid)
            self.update(status="idle", turn_ended_at=time.time())
            return
        tail = (self.dir / "turn.err").read_bytes()[-STDERR_TAIL:].decode("utf-8", "replace")
        detail = (failure or tail.strip() or f"{adapter.cli} exited {rc}").strip()
        error = adapter.classify(detail, rc)
        code = getattr(error, "code", "start_failed")
        record: dict[str, Any] = {"code": code, "detail": str(getattr(error, "detail", detail))
                                  [:500], "rc": rc, "at": time.time()}
        if code == "usage_limit":
            resets = adapter.reset_at(record["detail"], time.time())
            record["resets_at"] = resets
            if resets is not None and spec.get("auto_continue"):
                record["retry_at"] = resets + RETRY_MARGIN_S
            self._append(transcript, self._limit_entry(record["detail"], resets))
        self.note(f"turn failed: {code}: {record['detail'][:200]}")
        self._stop_hook("StopFailure", spec, vsid)
        if code in ENV_FAILURES:
            self._pause_order(spec, code, record["detail"])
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
        """The canonical turn end: `cluster hook`'s Stop / StopFailure path, in process"""
        import io

        from . import hook

        payload = {"hook_event_name": event, "session_id": vsid,
                   "transcript_path": str(self.dir / "transcript.jsonl"),
                   "cwd": spec.get("cwd"), "agent_type": f"cluster-{spec.get('role')}"}
        out, err = io.StringIO(), io.StringIO()
        try:
            hook.run([event], json.dumps(payload), self.identity(spec), out, err,
                     check_agent=hook._check_agent)  # noqa: SLF001 - the hook's own check
        except Exception as e:  # noqa: BLE001 - logged; reconcile still sees the host idle
            self.note(f"{event}: {type(e).__name__}: {e}")
        if err.getvalue().strip():
            self.note(f"{event}: {err.getvalue().strip()[:500]}")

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
    """`cluster host run <dir> [--foreground]`"""
    args = [a for a in argv if a != "--json"]
    foreground = "--foreground" in args
    args = [a for a in args if a != "--foreground"]
    if len(args) != 2 or args[0] != "run" or not os.path.isabs(args[1]):
        print("usage: cluster host run <absolute host dir> [--foreground]", file=sys.stderr)
        return 2
    directory = Path(args[1])
    if not (directory / "spec.json").is_file():
        print(f"cluster host: no spec.json in {directory}", file=sys.stderr)
        return 2
    if not foreground:
        daemonize(directory / "host.log")
    else:
        try:
            os.setsid()
        except OSError:
            pass  # already a group leader
    return Host(directory).run()
