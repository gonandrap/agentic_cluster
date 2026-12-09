"""The shared base of vendors whose CLI has no daemon: each session runs under a session host
(`cluster host run`, `cluster.host`; docs/vendors.md 3.2, decision D9)

What the base does, the same for every hosted CLI:

- `start`: compose the host directory, drop the first message in its inbox, spawn the host,
  and wait until the host has the vendor's session id (its first event) or reports why the
  turn failed. The roster lists a host only once that id is known (roster.py's contract), so
  `start` returning means the row can be adopted at once. A start that fails stops the host
  before raising: nothing is left running under a row about to be `lost`.
- `resume`: a live host takes a message file (the canonical bare resume); with no live host,
  a host is spawned from the session composed again (`full`) that resumes the vendor session
  id from the store (the canonical full resume). A hosted session never forks: the short id is
  the cluster session id, one directory each. Every spawn sends the launch on stdin: nothing
  in the directory is read back (D47).
- `stop`: SIGTERM to the verified live host's process group (`host.live_pid`), SIGKILL after
  `STOP_GRACE_S`, then wait until the pid is gone; then the turn a dead host left running, only
  as this session's orphan (`host.kill_child`, `child_markers`, D71). `remove`: stop, then
  delete the directory but its transcript (usage is counted after a remove), leaving a
  `removed` mark.
- `roster`: one canonical row per host directory under `$CLUSTER_HOME.hosts/clusters/*/`.
- trust: nothing (a hosted CLI's trust is in the session's own composed configuration);
  `settings_carried`: always (each turn is launched with the composed configuration).

A subclass supplies the CLI: the argv of a first and of a resumed turn (`turn_argv`), the
turn's environment (`turn_env`), the files to compose (`compose`), the event stream
(`parse_event`), `classify` and the reset time of a usage limit (`reset_at`), and the hook
translation (`hook_payloads`, `hook_reply`, `not_pre_tool`).
"""

import json
import os
import shutil
import signal
import subprocess
import sys
import time
from abc import abstractmethod
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .. import harness, host, layout, roster
from . import Ref, Vendor

if TYPE_CHECKING:
    import sqlite3

#: How long `start` waits for the host to report the vendor session id or a failure
START_WAIT_S = 60.0
#: How long a resume waits for a newly spawned host to write its pid
SPAWN_WAIT_S = 15.0
#: Between SIGTERM and SIGKILL of a host's group
STOP_GRACE_S = 10.0
VERSION_TIMEOUT_S = 10.0
REMOVED = "removed"


@dataclass(frozen=True)
class Event:
    """One fact from a CLI's event stream, in the host's terms: `session` (the vendor session
    id), `usage` (the turn's canonical usage), `usage_total` (the thread's running totals, made
    per turn by `Hosted.turn_usage`), `usage_step` (one model call's usage, in the totals'
    fields: summed onto the last totals when the turn ends without them), `text` (the
    model's message), `end` (the turn completed), `failure` (the turn failed: the CLI's text)"""

    kind: str
    value: Any = None


#: The empty directory a turn's zsh takes as its `ZDOTDIR` (`Hosted.shell_env`)
ZDOTDIR = "zdotdir"


@dataclass(frozen=True)
class HostedComposed(harness.Composed):
    """What a hosted session's composition writes: the spec (as `settings`, at `settings_path`
    and as the host directory's `spec.json`) and the CLI's own files (`files`: absolute path
    to text)"""

    host_dir: str = ""
    files: dict[str, str] = field(default_factory=dict)

    def write(self) -> Path:
        path = super().write()
        d = Path(self.host_dir)
        d.mkdir(parents=True, exist_ok=True)
        host.write_json(d / "spec.json", self.settings)
        for name, text in self.files.items():
            target = Path(name)
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_name(f".{target.name}.tmp")
            tmp.write_text(text)
            os.replace(tmp, target)
        return path


class Hosted(Vendor):
    """A CLI run one process per turn under a session host"""

    background_wait = False
    mid_turn_mail = False
    canonical_hooks = False
    self_restarts = False
    host_between_turns = True
    #: The signal a stop sends the turn's CLI first (SIGKILL follows the grace)
    stop_signal: int = signal.SIGTERM

    # -- the CLI: supplied by the subclass

    @abstractmethod
    def turn_argv(self, spec: Mapping[str, Any], vendor_session_id: str | None) -> list[str]:
        """The argv of one turn: a first turn (no id yet) or a resume of `vendor_session_id`;
        the prompt goes on stdin"""

    @abstractmethod
    def turn_env(self, spec: Mapping[str, Any], base: Mapping[str, str]) -> dict[str, str]:
        """The environment of one turn's process, from the host's"""

    @abstractmethod
    def parse_event(self, obj: Mapping[str, Any]) -> Iterable[Event]:
        """The host's facts in one JSON event of the CLI's stream"""

    @staticmethod
    def shell_env(spec: Mapping[str, Any]) -> dict[str, str]:
        """`ZDOTDIR` at an empty directory the host owns (`<host dir>/zdotdir`, D87): a zsh the
        CLI starts for a tool command reads no `.zshenv` or `.zshrc` of the user's (which could
        run anything before the command the hook saw). A directory found with anything in it
        is moved aside (`zdotdir.bad-<time>`), never emptied, and a fresh one made"""
        d = Path(str(spec["host_dir"])) / ZDOTDIR
        try:
            if d.is_symlink() or (d.exists() and (not d.is_dir() or any(d.iterdir()))):
                os.replace(d, d.with_name(f"{ZDOTDIR}.bad-{time.time_ns()}"))
            d.mkdir(mode=0o700, exist_ok=True)
        except OSError:
            pass
        return {"ZDOTDIR": str(d)}

    def stdin_text(self, text: str) -> str:
        """What the turn's stdin carries for the message (the message itself; agy: one
        NDJSON line); ValueError: a message it cannot take. Never the argv (ps shows it)"""
        return text

    def file_roots(self, spec: Mapping[str, Any]) -> tuple[str, ...]:
        """Directories outside the host directory the composed files may be written to (agy:
        the tree's `.agents`). The host writes them before every turn and, after it, compares
        them: a file the turn changed is `vendor_files_changed` (D76)"""
        return ()

    def watched_roots(self, spec: Mapping[str, Any]) -> tuple[str, tuple[str, ...]] | None:
        """(the tree, the directories in it the CLI loads its customization from): anything
        there but the composed files of the tree's hosts is tampering, before and after
        every turn (D81). None: nothing watched"""
        return None

    def rule_files(self, spec: Mapping[str, Any]) -> tuple[str, ...]:
        """File names the CLI loads as instructions from any directory between the turn's
        cwd and the tree's root (agy: GEMINI.md, AGENTS.md); checked around every turn"""
        return ()

    def turn_files(self, spec: Mapping[str, Any], files: Mapping[str, str]) -> dict[str, str]:
        """The CLI's files for the next turn, from the launch's (`files`): what the adapter
        re-reads before every turn (Codex: the tree's AGENTS.md chain)"""
        return dict(files)

    def stopped_total(self, spec: Mapping[str, Any], vsid: str) -> dict[str, int] | None:
        """The thread's running totals as the CLI recorded them so far, for a turn that ended
        before its stream said them (stopped mid-turn); None: not known"""
        return None

    def turn_usage(self, total: Mapping[str, int], previous: Mapping[str, int] | None
                   ) -> dict[str, int] | None:
        """One turn's canonical usage from a `usage_total` event (the thread's running totals)
        and the totals the previous turn of the thread reported (None: none known)"""
        return dict(total)

    @abstractmethod
    def reset_at(self, text: str, now: float) -> float | None:
        """When a usage limit the CLI reported in `text` resets (Unix seconds), if it says"""

    def host_env(self, spec: Mapping[str, Any], base: Mapping[str, str]) -> dict[str, str]:
        """The host process's environment: the caller's, already scrubbed of `CLUSTER_*`, plus
        the turn's idle timeout when this process has one (`host.TURN_IDLE_ENV`)"""
        env = dict(base)
        given = base.get(host.TURN_IDLE_ENV) or os.environ.get(host.TURN_IDLE_ENV)
        if given:
            env[host.TURN_IDLE_ENV] = given
        return env

    def prepare_host(self, spec: Mapping[str, Any], env: Mapping[str, str]) -> None:
        """What a turn needs that depends on the caller's environment (a login link)"""

    def child_markers(self, d: Path, cwd: str | None = None) -> tuple[str, ...]:
        """Text the command line of this session's turn process carries, from what the cluster
        knows (its host directory `d`, its tree `cwd` when the caller has it): a recorded turn
        is signalled only when its command line has all of them (`host.kill_child`). Empty
        (the default): never signalled"""
        return ()

    # -- composition helpers

    @staticmethod
    def host_dir_for(ctx: harness.SessionContext) -> Path:
        if not ctx.cluster_id:
            raise ValueError("a hosted session's context needs its cluster id")
        return host.host_dir(Path(ctx.cluster_home), ctx.cluster_id, ctx.session_id)

    def spec_of(self, bundle: harness.Bundle, role: str, ctx: harness.SessionContext,
                **extra: Any) -> dict[str, Any]:
        """The fields every host reads (no secrets: it is written to disk)"""
        return {"vendor": self.name, "role": role, "session_id": ctx.session_id,
                "cluster_id": ctx.cluster_id, "cluster_home": ctx.cluster_home,
                "branch": ctx.branch, "user_home": ctx.home, "cwd": ctx.cwd,
                "name": ctx.name, "cluster_bin": ctx.cluster_bin,
                "host_dir": str(self.host_dir_for(ctx)),
                "auto_continue": bool(bundle.manifest.get("auto_continue")),
                "turn_idle_timeout_min": harness.vendor_options(bundle, self.name).get(
                    "turn_idle_timeout_min"), **extra}

    # -- the executable

    def available(self, env: Mapping[str, str]) -> bool:
        return shutil.which(self.cli, path=env.get("PATH")) is not None

    def version(self, env: Mapping[str, str]) -> str | None:
        try:
            p = subprocess.run([self.cli, "--version"], capture_output=True, text=True,
                               env=dict(env), timeout=VERSION_TIMEOUT_S)
        except (OSError, subprocess.TimeoutExpired):
            return None
        line = p.stdout.strip().splitlines()[:1]
        return line[0] if p.returncode == 0 and line else None

    # -- the tree and trust: nothing for a hosted CLI

    def prepare_tree(self, tree: Path | str, bundle: harness.Bundle,
                     roles: Iterable[str] = harness.ROLES) -> list[Path]:
        return []

    def tree_excludes(self) -> tuple[str, ...]:
        return ()

    def trust(self, conn: "sqlite3.Connection", order_id: str, dirs: Sequence[Path | str], *,
              config: Path | None = None, home: Path | None = None) -> list[str]:
        return []

    def untrust(self, conn: "sqlite3.Connection", order_id: str,
                dirs: Sequence[Path | str] | None = None, *, config: Path | None = None,
                home: Path | None = None) -> list[str]:
        return []

    def ensure_trusted(self, conn: "sqlite3.Connection", order_id: str, *,
                       config: Path | None = None, home: Path | None = None) -> list[str]:
        return []

    # -- the role check: the role prompt is in the composed configuration, it cannot be lost

    def agent_type(self, given: str | None, env: Mapping[str, str]) -> str | None:
        role = env.get("CLUSTER_ROLE")
        return f"cluster-{role}" if role else given

    # -- the session's process

    def _dir(self, ref: Ref, short_id: str | None = None) -> Path | None:
        sid = short_id or ref.session_id
        if not sid:
            return None
        if ref.cluster_id:
            return host.host_dir(ref.home, ref.cluster_id, sid)
        found = sorted(layout.hosts_root(ref.home).glob(f"clusters/*/{sid}"))
        return found[0] if found else None

    def _spawn(self, d: Path, env: Mapping[str, str], cwd: str, composed: harness.Composed,
               vendor_session_id: str | None) -> None:
        """Start a host for `d` with its launch on stdin: the composed spec and files (from
        the caller, never from the directory, which the session can write) and the vendor
        session id to resume (from the store)"""
        spec = dict(composed.settings)
        files = dict(getattr(composed, "files", None) or {})
        if not spec or not files:
            raise self._failed("a hosted session starts only with its composed configuration")
        self.prepare_host(spec, env)
        launch = {"spec": spec, "files": files, "vendor_session_id": vendor_session_id,
                  "caller_pgid": os.getpgrp()}
        p = subprocess.run([*self._host_argv(spec), "host", "run", str(d), "--stdin"],
                           cwd=cwd or None, env=self.host_env(spec, env),
                           input=json.dumps(launch), capture_output=True, text=True,
                           timeout=SPAWN_WAIT_S)
        if p.returncode != 0:  # the parent of the detached host exits at once
            raise self._failed(f"cluster host run exited {p.returncode}: "
                               f"{(p.stderr or p.stdout).strip()[:300]}")

    @staticmethod
    def _host_argv(spec: Mapping[str, Any]) -> list[str]:
        """`cluster` as the hook names it when that is an executable path, else this Python
        running the package"""
        given = str(spec.get("cluster_bin") or "")
        if os.path.isabs(given) and os.access(given, os.X_OK):
            return [given]
        return [sys.executable, "-m", "cluster"]

    def _failed(self, text: str) -> Exception:
        from .. import sessions

        return sessions.StartFailed(text)

    def _wait_started(self, d: Path, spawned_at: float, wait: float) -> dict[str, Any]:
        """The state once the host holds its lock and has written its pid (after
        `spawned_at`)"""
        deadline = time.monotonic() + wait
        while True:
            state = host.read_json(d / "state.json")
            if host.live_pid(d) is not None and float(state.get("started_at") or 0) >= \
                    spawned_at - 1:
                return state
            if time.monotonic() >= deadline:
                raise self._failed(f"the session host did not start: {self._log_tail(d)}")
            time.sleep(0.05)

    @staticmethod
    def _log_tail(d: Path) -> str:
        try:
            return (d / "host.log").read_text()[-300:].strip()
        except OSError:
            return ""

    def start(self, ref: Ref, composed: harness.Composed, prompt: str, *, cwd: str,
              env: Mapping[str, str]) -> str:
        """Spawn the host with the first message; return once it has the vendor session id.
        Its first turn failing (a login, a usage limit) raises `classify`'s error; any failure
        stops the host first"""
        d = self._dir(ref)
        assert d is not None and ref.session_id
        d.mkdir(parents=True, exist_ok=True)
        since = time.time()
        if not host.running(d):
            host.kill_child(d, self.cli, self.child_markers(d, cwd))
            host.post(d, prompt)
            self._spawn(d, env, cwd, composed, None)
            self._wait_started(d, since, SPAWN_WAIT_S)
        deadline = time.monotonic() + START_WAIT_S
        while True:
            state = host.read_json(d / "state.json")
            if state.get("vendor_session_id"):
                return ref.session_id
            failure = state.get("failure")
            if (isinstance(failure, dict) and state.get("status") == "idle"
                    and float(failure.get("at") or 0) >= since - 1):
                self.stop(ref, ref.session_id, env, STOP_GRACE_S)
                raise self.classify(str(failure.get("detail") or ""), failure.get("rc"))
            if not host.running(d):
                raise self._failed(f"the session host exited: {self._log_tail(d)}")
            if time.monotonic() >= deadline:
                self.stop(ref, ref.session_id, env, STOP_GRACE_S)
                raise self._failed(f"no {self.name} session id after {START_WAIT_S:.0f} s")
            time.sleep(0.05)

    def resume(self, ref: Ref, session_id: str, message: str, *, cwd: str,
               env: Mapping[str, str], full: harness.Composed | None = None
               ) -> tuple[str | None, str]:
        """A live host: the message goes to its inbox. None: a host is spawned that resumes
        `session_id` (the store's) with it, from `full` (the session composed again): a host
        never starts from files in its directory. The short id is always the cluster
        session id"""
        d = self._dir(ref)
        assert d is not None and ref.session_id
        d.mkdir(parents=True, exist_ok=True)
        if host.running(d):
            host.post(d, message)
            return ref.session_id, ""
        if full is None:
            raise self._failed("the session host is gone: a full resume composes it again")
        host.kill_child(d, self.cli, self.child_markers(d, cwd))
        host.post(d, message)
        now = time.time()
        self._spawn(d, env, cwd, full, session_id)
        self._wait_started(d, now, SPAWN_WAIT_S)
        return ref.session_id, ""

    def settings_carried(self, ref: Ref, short_id: str, settings_path: str,
                         env: Mapping[str, str]) -> bool:
        return True

    def stop(self, ref: Ref, short_id: str, env: Mapping[str, str], wait: float) -> bool:
        """SIGTERM to the live host's group, SIGKILL after the grace; then the turn a dead
        host left running, while it is still that process. Nothing is signalled that the lock
        and the recorded start times do not say is ours"""
        d = self._dir(ref, short_id)
        if d is None:
            return True
        pid = host.live_pid(d)
        settle = time.monotonic() + 2.0
        while pid is None and host.running(d) and time.monotonic() < settle:
            time.sleep(0.05)  # a host just starting has not written its pid yet
            pid = host.live_pid(d)
        if pid is None:
            if host.running(d):
                return False  # a lock held by a process we cannot name: not signalled
            host.kill_child(d, self.cli, self.child_markers(d))
            return True
        deadline = time.monotonic() + max(wait, 0.0)
        grace = time.monotonic() + min(STOP_GRACE_S, max(wait, 0.0))
        sent_kill = False
        try:
            os.killpg(pid, signal.SIGTERM)
        except OSError:
            pass
        while True:
            if not host.alive(pid):
                host.kill_child(d, self.cli, self.child_markers(d))
                return True
            now = time.monotonic()
            if not sent_kill and now >= grace:
                try:
                    os.killpg(pid, signal.SIGKILL)
                except OSError:
                    pass
                sent_kill = True
            if now >= deadline and sent_kill:
                time.sleep(0.2)
                gone = not host.alive(pid)
                if gone:
                    host.kill_child(d, self.cli, self.child_markers(d))
                return gone
            time.sleep(0.05)

    def remove(self, ref: Ref, short_id: str, env: Mapping[str, str]) -> bool:
        d = self._dir(ref, short_id)
        if d is None or not d.exists():
            return True
        if not self.stop(ref, short_id, env, STOP_GRACE_S):
            return False
        # its files in a shared tree go before its spec, which is what accounts for them (D91)
        host.remove_composed(d)
        for child in d.iterdir():
            if child.name == "transcript.jsonl":
                continue  # usage is counted after a remove (`count_final_usage`)
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child, ignore_errors=True)
            else:
                child.unlink(missing_ok=True)
        (d / REMOVED).write_text("")
        return True

    def roster(self, home: Path, env: Mapping[str, str]) -> list[roster.Row]:
        """One row per host directory of this vendor whose vendor session id is known"""
        rows: list[roster.Row] = []
        for d in sorted(layout.hosts_root(home).glob("clusters/*/*")):
            if (d / REMOVED).exists():
                continue
            row = host_row(d, self.name)
            if row is not None:
                rows.append(row)
        return rows

    def classify(self, text: str, returncode: int | None = None) -> Exception:
        from .. import sessions

        if returncode == 127:
            return sessions.CliMissing(text or f"{self.cli}: command not found")
        return sessions.StartFailed(text or f"{self.cli} exited {returncode}")


def host_row(d: Path, vendor: str) -> roster.Row | None:
    """The canonical row of one host directory (roster.py's contract); None before the vendor
    session id is known, or for another vendor's host"""
    state = host.read_json(d / "state.json")
    vsid = state.get("vendor_session_id")
    if not isinstance(vsid, str) or not vsid:
        return None
    if (state.get("vendor") or host.read_json(d / "spec.json").get("vendor")) != vendor:
        return None
    live = host.live_pid(d)
    found = state.get("failure")
    failure: dict[str, Any] = found if isinstance(found, dict) else {}
    resets = failure.get("resets_at")
    blocked = (failure.get("code") == "usage_limit" and live is not None
               and (not isinstance(resets, int | float) or resets > time.time()))
    raw = {k: v for k, v in state.items() if k != "env"}
    return roster.Row(short_id=d.name, session_id=vsid, name=str(state.get("name") or ""),
                      cwd=str(state.get("cwd") or ""), pid=live,
                      status=str(state.get("status") or "") if live else "",
                      state="blocked" if blocked else "", kind="background",
                      raw=json.loads(json.dumps(raw)))
