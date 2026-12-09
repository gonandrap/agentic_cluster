"""`cluster agy-holder <dir>`: the one process that holds an agy session (docs/vendors.md 4.2)

It exists only because agy has no daemon and ACP is stdio. It holds the session directory's
lock for its whole life (the session's liveness), runs ONE `agy acp --gemini-dir <dir>/gemini`
in the session's tree and speaks ACP to it:

- start: the hook and the permission rules into the gemini dir; refuse a tree with agy's
  customization roots (`vendor_files_in_tree`); the version must have passed the self-test
  (`agy_unverified`); `initialize` must advertise `loadSession`;
  `session/new` with the role prompt (`_meta.antigravity.systemPrompt.append`), or
  `session/load` of the stored conversation; mode, model and thought level set again after
  every load;
- each inbox message becomes a `session/prompt`, sent at once even mid-turn (agy injects it);
- every `session/request_permission` is answered by the guard in-process (`agy.permission`):
  allowed only on an explicit allow, everything else rejected (gate 2);
- the update stream goes to the canonical transcript; each completed tool call runs the
  canonical PostToolUse in-process (hook activity, touched paths, mail: delivered mail is
  prompted, which agy injects into the running turn);
- the last `session/prompt` response ends the turn: its per-turn usage into the transcript,
  then the per-turn check (every tool call that ran had the holder's allow and a hook entry,
  else the order pauses, `agy_unguarded_tool_call` / `agy_hook_missing`), then the canonical
  Stop. A prompt answered with an error ends the turn as failed (`agy_turn_failed`: the
  order pauses);
- stop (the `stop` file or SIGTERM): `session/cancel`, a short wait, close agy's stdin,
  SIGTERM to agy, and only last SIGKILL to agy's process group.

It does not restart agy: when agy exits, the holder exits; the supervisor starts a new one,
which loads the conversation. It never reads `ps`, never signals a process it did not start.
"""

import fcntl
import json
import os
import queue
import signal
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


class Failure(Exception):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}")
        self.code, self.detail = code, detail


class Acp:
    """A JSON-RPC client of one `agy acp` child: one JSON object per line each way"""

    def __init__(self, argv: list[str], cwd: str, env: Mapping[str, str], stderr: IO[Any]):
        self.p = subprocess.Popen(argv, cwd=cwd, env=dict(env), stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=stderr, text=True, bufsize=1,
                                  start_new_session=True)
        self.inbox: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self.next_id = 0
        self.lock = threading.Lock()
        threading.Thread(target=self._read, daemon=True).start()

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
        assert self.p.stdin is not None
        with self.lock:
            self.p.stdin.write(json.dumps({"jsonrpc": "2.0", **obj}) + "\n")
            self.p.stdin.flush()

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
        self.acp: Acp | None = None
        self.sid: str | None = None
        self.pending: set[int] = set()  # session/prompt requests not answered yet
        self.waiting: dict[int, Any] = {}  # setup requests' responses
        self.turn: dict[str, Any] = {}
        self.stopping = False
        self.loading = False  # inside session/load: its updates are the replay
        # every permission request the holder answered, by tool call id, for the session's life
        self.allowed: set[Any] = set()
        self.rejected: set[Any] = set()

    # -- state and transcript

    def save(self, **fields: Any) -> None:
        self.state.update(fields)
        agy._write(self.d / "state.json", self.state)

    def record(self, entry: dict[str, Any]) -> None:
        path = Path(self.spec["transcript"])
        path.parent.mkdir(parents=True, exist_ok=True)
        entry = {**entry, "timestamp": datetime.now(UTC).isoformat()}
        with open(path, "a") as f:
            f.write(json.dumps(entry) + "\n")

    def env(self) -> dict[str, str]:
        s = self.spec
        return agy.identity_env(s["cluster_home"], s["session_id"], s["role"], s["branch"],
                                s["user_home"])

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
                events.append_for_order(conn, "guard_refused", row["order_id"],
                                        session_id=self.spec["session_id"], rule=reason,
                                        tool=None, detail=detail[:300])
                capply.pause_order(conn, order_row(conn, row["order_id"]), reason, db.now(),
                                   {"detail": detail[:300]})
        finally:
            conn.close()

    # -- setup

    def call(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        """A setup request, answered while everything else is handled"""
        assert self.acp is not None
        i = self.acp.request(method, params)
        deadline = time.monotonic() + SETUP_TIMEOUT_S
        while i not in self.waiting:
            if time.monotonic() >= deadline:
                raise Failure("start_failed", f"{method}: no answer from agy")
            self.step(0.2)
        msg = self.waiting.pop(i)
        if "error" in msg:
            raise Failure(_error_code(msg["error"]), f"{method}: {json.dumps(msg['error'])}")
        return msg.get("result") or {}

    def roots_check(self) -> None:
        """agy's customization roots must not be in the tree: at start, before every prompt
        and at the end of every turn (a tracked one can arrive by checkout or merge, which no
        hook sees). One is `vendor_files_in_tree`: the holder ends and the order pauses. A
        repository that tracks one is refused, with no allowance"""
        roots = {r.casefold() for r in agy.CUSTOMIZATION_ROOTS}
        try:
            names = os.listdir(self.spec["cwd"])
        except OSError as e:
            raise Failure("start_failed", f"the tree cannot be listed: {e}") from None
        found = sorted(n for n in names if n.casefold() in roots)  # folded: as macOS finds it
        if found:
            raise Failure("vendor_files_in_tree", f"agy would load {found} from the tree; "
                          "a repository that tracks one cannot run on agy")

    def setup(self) -> None:
        s = self.spec
        tree = Path(s["cwd"])
        self.roots_check()
        g = agy.gemini_dir(self.d)
        (g / "config").mkdir(parents=True, exist_ok=True)
        (g / "antigravity-cli").mkdir(parents=True, exist_ok=True)
        (g / "config" / "hooks.json").write_text(agy.hooks_json(s))
        (g / "antigravity-cli" / "settings.json").write_text(json.dumps(agy.SETTINGS))
        env = {k: v for k, v in os.environ.items() if not k.startswith("CLUSTER_")}
        env.update(agy.NO_UPDATE)
        # the identity the `cluster` verbs a session runs see (only a mismatch is refused)
        env.update({k: v for k, v in self.env().items() if k in (
            "CLUSTER_HOME", "CLUSTER_SESSION", "CLUSTER_ROLE", "CLUSTER_BRANCH")})
        from . import agy_selftest

        verdict = agy_selftest.gate(env, Path(s["cluster_home"]))
        if verdict is not None:
            raise Failure("agy_unverified", verdict)
        self.acp = Acp([agy.CLI, "acp", "--gemini-dir", str(g)], str(tree), env,
                       open(self.d / "agy.stderr", "ab"))
        self.save(pid=os.getpid(), agy_pgid=self.acp.p.pid, status="starting")
        init = self.call("initialize", {"protocolVersion": 1, "clientCapabilities": {
            "fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False},
            "clientInfo": {"name": "cluster", "version": "1"}})
        if not (init.get("agentCapabilities") or {}).get("loadSession"):
            raise Failure("agy_unverified", "initialize does not advertise loadSession")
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
        self.save(conversation_id=self.sid, status="idle", ready_at=time.time())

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
            if not self.stopping:
                self.drain_inbox()
            self.step(POLL_S)

    def drain_inbox(self) -> None:
        inbox = self.d / "inbox"
        for f in sorted(inbox.glob("*.msg")) if inbox.is_dir() else []:
            text = f.read_text()
            self.prompt(text)
            f.unlink(missing_ok=True)

    def prompt(self, text: str) -> None:
        assert self.acp is not None
        self.roots_check()
        if not self.pending:
            self.turn = {"tools": {}, "text": [], "usage": {}, "failure": None}
            self.save(status="busy")
        self.record({"type": "user", "message": {"role": "user", "content": text}})
        self.pending.add(self.acp.request("session/prompt", {
            "sessionId": self.sid, "prompt": [{"type": "text", "text": text}]}))

    def on_request(self, msg: dict[str, Any]) -> None:
        assert self.acp is not None
        if msg["method"] != "session/request_permission":
            self.acp.send({"id": msg["id"], "error": {"code": -32601,
                                                       "message": "not supported"}})
            return
        params = msg.get("params") or {}
        call = params.get("toolCall") or {}
        tid = call.get("toolCallId")
        args = call.get("rawInput") if call.get("rawInput") is not None else call.get("args")
        why = ("stopping" if self.stopping
               else agy.permission(self.spec, call.get("name"), args))
        options = {o.get("kind"): o.get("optionId") for o in params.get("options") or []
                   if isinstance(o, dict)}
        want = "allow_once" if why is None else "reject_once"
        (self.allowed if why is None and options.get(want) else self.rejected).add(tid)
        outcome = ({"outcome": "selected", "optionId": options[want]} if options.get(want)
                   else {"outcome": "cancelled"})
        self.acp.send({"id": msg["id"], "result": {"outcome": outcome}})
        self.record({"type": "permission", "toolCallId": tid, "tool": call.get("name"),
                     "allowed": outcome.get("optionId") == options.get("allow_once")
                     and why is None, "reason": why})

    def on_update(self, u: dict[str, Any]) -> None:
        kind = u.get("sessionUpdate")
        if self.loading:
            return  # the load's replay
        if not self.turn:
            if kind in ("tool_call", "tool_call_update"):
                self.late_tool(u)
            return
        if kind == "agent_message_chunk":
            content = u.get("content") or {}
            if isinstance(content, dict) and isinstance(content.get("text"), str):
                self.turn["text"].append(content["text"])
        elif kind in ("tool_call", "tool_call_update"):
            tid = u.get("toolCallId")
            seen = self.turn["tools"].setdefault(tid, {"name": u.get("name"), "status": None})
            if u.get("status"):
                seen["status"] = u["status"]
            if u.get("status") in ("completed", "failed"):
                seen["raw"] = u.get("rawOutput")
                self.record({"type": "tool", "toolCallId": tid, "name": u.get("name"),
                             "input": u.get("rawInput"), "status": u.get("status"),
                             "output": u.get("rawOutput")})
            if u.get("status") == "completed":
                self.post_tool(u)

    def late_tool(self, u: dict[str, Any]) -> None:
        """A tool call update with no turn running (a call that went async ends after the
        turn): recorded, and held to the same check; unaccounted, it pauses the order"""
        tid = u.get("toolCallId")
        status = u.get("status")
        self.record({"type": "tool", "toolCallId": tid, "name": u.get("name"),
                     "input": u.get("rawInput"), "status": status, "late": True,
                     "output": u.get("rawOutput")})
        if status == "completed":
            self.post_tool(u)
        failure = self.check({"tools": {tid: {"name": u.get("name"), "status": status,
                                              "raw": u.get("rawOutput")}}})
        if failure is not None and not self.stopping:
            self.save(failure={"code": failure[0], "detail": failure[1], "at": time.time()})
            self.pause(*failure)

    def post_tool(self, u: dict[str, Any]) -> None:
        """The canonical PostToolUse; mail it delivered is prompted (agy injects it)"""
        try:
            tool, tool_input = agy.translate(u.get("name"), u.get("rawInput"))
        except ValueError:
            tool, tool_input = str(u.get("name")), {}
        out = self.hook("PostToolUse", {"tool_name": tool, "tool_input": tool_input,
                                        "tool_use_id": u.get("toolCallId"),
                                        "tool_response": u.get("rawOutput")})
        for line in out.splitlines():
            try:
                context = json.loads(line)["hookSpecificOutput"]["additionalContext"]
            except (ValueError, KeyError, TypeError):
                continue
            if isinstance(context, str) and context:
                self.prompt(context)

    def on_prompt_done(self, msg: dict[str, Any]) -> None:
        self.pending.discard(msg.get("id"))
        if "error" in msg:
            self.turn["failure"] = ("agy_turn_failed", json.dumps(msg["error"])[:300])
        usage = (msg.get("result") or {}).get("usage") or {}
        for k, v in usage.items():
            if isinstance(v, int) and not isinstance(v, bool):
                self.turn["usage"][k] = self.turn["usage"].get(k, 0) + v
        if not self.pending:
            self.end_turn()

    def end_turn(self) -> None:
        t, s = self.turn, self.spec
        u = t["usage"]
        n = int(self.state.get("turns") or 0) + 1
        self.save(turns=n)
        self.record({"type": "assistant", "message": {
            "id": f"agy-{self.sid}-{n}", "model": s["model"], "role": "assistant",
            "content": [{"type": "text", "text": "".join(t["text"])}],
            "usage": {"input_tokens": u.get("inputTokens", 0),
                      "output_tokens": u.get("outputTokens", 0),
                      "cache_read_input_tokens": u.get("cachedReadTokens", 0),
                      "cache_creation_input_tokens": u.get("cachedWriteTokens", 0)}}})
        failure = t["failure"] or self.check(t)
        try:
            self.roots_check()
        except Failure as e:
            failure = failure or (e.code, e.detail)
        self.turn = {}
        if failure is not None and not self.stopping:
            self.save(failure={"code": failure[0], "detail": failure[1], "at": time.time()})
            self.pause(*failure)
        if not self.stopping:
            self.hook("Stop", {})
        self.save(status="idle")  # after Stop: `idle` here means the store has the turn's end

    def check(self, t: dict[str, Any]) -> tuple[str, str] | None:
        """The per-turn check. Every tool call agy reported (any status) ran, or may have,
        unless a gate stopped it and agy reports it did not run (`failed`, with agy's plain
        string `rawOutput` rather than a command's structured one): the holder rejected its
        permission request (the holder's own record), or the cluster's hook denied it (the
        hook's own record in `hooks.log`, and agy's hook-denied text as the whole
        `rawOutput`). A rejected or denied call that reports having run fails the check.
        Every other call must have had the holder's allow and a hook entry"""
        hooked: dict[str, str] = {}
        try:
            for line in (self.d / "hooks.log").read_text().splitlines():
                parts = line.split("\t")
                hooked[parts[0]] = parts[2] if len(parts) > 2 else ""
        except OSError:
            pass
        for tid, seen in t["tools"].items():
            # agy reports a call that ran with a structured `rawOutput` (`output`,
            # `exit_code`), and a call a gate stopped as `failed` with a plain string
            stopped = (seen["status"] == "failed" and isinstance(seen.get("raw"), str)
                       and tid not in self.allowed)
            if stopped and tid in self.rejected:
                continue  # the holder rejected it, and agy did not run it
            if (stopped and hooked.get(str(tid)) == "deny"
                    and str(seen["raw"]).startswith(agy.HOOK_DENIED + ":")):
                continue  # the cluster's hook denied it, and agy did not run it
            if tid not in self.allowed:
                return ("agy_unguarded_tool_call",
                        f"{seen['name']} {tid} ran without the holder's allow")
            if str(tid) not in hooked:
                return "agy_hook_missing", f"{seen['name']} {tid} ran with no hook entry"
        return None

    # -- stop

    def stop(self) -> None:
        """Cancel the turn, close stdin, SIGTERM agy, and only last SIGKILL its group"""
        self.stopping = True
        acp = self.acp
        if acp is None:
            return
        if self.pending and self.sid:
            acp.send({"method": "session/cancel", "params": {"sessionId": self.sid}})
            deadline = time.monotonic() + CANCEL_WAIT_S
            while self.pending and time.monotonic() < deadline and acp.p.poll() is None:
                try:
                    self.step(0.1)
                except Failure:
                    break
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


def _error_code(error: Any) -> str:
    text = json.dumps(error).lower()
    if "unknown model" in text or "not offered" in text:
        return "config_invalid"
    if "auth" in text or "login" in text:
        return "auth_failed"
    if "quota" in text or "resource_exhausted" in text or "rate limit" in text:
        return "usage_limit"
    return "start_failed"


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
                return 0  # another holder holds the session
            time.sleep(0.05)
    holder = Holder(d)
    signal.signal(signal.SIGTERM, lambda *_: setattr(holder, "stopping", True))
    try:
        holder.run()
    except Failure as e:
        holder.save(failure={"code": e.code, "detail": e.detail, "at": time.time()})
        print(f"agy-holder: {e}", file=sys.stderr)
        if e.code == "vendor_files_in_tree":
            holder.pause(e.code, e.detail)
    except Exception as e:  # noqa: BLE001 - recorded, then the holder ends
        holder.save(failure={"code": "start_failed", "detail": f"{type(e).__name__}: {e}",
                             "at": time.time()})
        raise
    finally:
        holder.stop()
        holder.save(status="stopped")
        (d / "stop").unlink(missing_ok=True)
    return 0
