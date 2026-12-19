"""A cluster driven end to end by the supervisor on the fakes: real git on a local bare
remote, the fake `claude` running the real hooks, the fake `gh`. Sessions act through
`as_`: the fake session runs the `cluster` command as a Bash tool call (the hook records it)
and the test runs the verb in process, as the real command would."""

import json
import os
import shlex
import shutil
import sqlite3
import subprocess
import sys
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fakes.fake_claude import FakeClaude
from fakes.fake_gh import FakeGh
from gitfix import git, make_remote, sha

from cluster import db, sessions
from cluster.adapter import Runtime
from cluster.supervisor import Config, Supervisor, TickResult

REPO = "acme/app"
DEFAULT = "trunk"
ORDER = "o-1"
CI = "ci"
FAKES = Path(__file__).resolve().parent / "fakes"


def hermetic_path() -> str:
    """An explicit PATH independent of host user/tool directories: the test fakes (`agy`,
    `claude`, `codex`, `gh`), this Python's bin directory (for `#!/usr/bin/env python3` and
    this worktree's `cluster`), `/usr/bin:/bin`, plus only the directory of `git` or `zsh` if
    absent from `/usr/bin:/bin`."""
    dirs: list[str] = [str(FAKES), str(Path(sys.executable).parent)]
    for tool in ("git", "zsh"):
        if not any(os.path.isfile(f"{d}/{tool}") and os.access(f"{d}/{tool}", os.X_OK)
                   for d in ("/usr/bin", "/bin")):
            found = shutil.which(tool)
            if found:
                dirs.append(os.path.dirname(found))
    dirs.extend(("/usr/bin", "/bin"))
    return os.pathsep.join(dict.fromkeys(d for d in dirs if d and os.path.isdir(d)))


def cluster_bin_for_test(tmp_path: Path) -> str:
    """The absolute `cluster` executable beside this test Python, or a wrapper invoking
    `sys.executable -I -m cluster` when no console script is installed there."""
    cand = Path(sys.executable).parent / "cluster"
    if cand.is_file() and os.access(cand, os.X_OK):
        return str(cand)
    exe = tmp_path / "cluster"
    exe.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} -I -m cluster \"$@\"\n")
    exe.chmod(0o755)
    return str(exe)


@dataclass
class SupWorld:
    conn: sqlite3.Connection
    cli: Callable[..., tuple[int, dict[str, Any]]]
    claude: FakeClaude
    gh: FakeGh
    bare: Path
    tmp: Path
    sup: Supervisor
    now: float = field(default_factory=time.time)
    results: list[TickResult] = field(default_factory=list)

    # -- time and ticks

    def tick(self, advance: float = 1.0, *, errors_ok: bool = False) -> TickResult:
        self.now = max(self.now + advance, time.time())
        r = self.sup.tick(self.conn, self.now)
        self.results.append(r)
        if not errors_ok:
            assert not r.errors, r.errors
        return r

    def until(self, cond: Callable[[], bool], rounds: int = 30, green: bool = True,
              **kw: Any) -> None:
        for _ in range(rounds):
            if cond():
                return
            if green:
                self.green_all()
            self.tick(**kw)
        assert cond(), [r.as_dict() for r in self.results[-3:]]

    # -- records

    def order(self, oid: str = ORDER) -> sqlite3.Row:
        return self.conn.execute("SELECT * FROM orders WHERE order_id = ?", (oid,)).fetchone()

    def task(self, tid: str) -> sqlite3.Row:
        return self.conn.execute("SELECT * FROM tasks WHERE task_id = ?", (tid,)).fetchone()

    def session(self, sid: str) -> sqlite3.Row:
        return sessions.session_row(self.conn, sid)

    def sessions_of(self, role: str, task_id: str | None = None, oid: str = ORDER
                    ) -> list[sqlite3.Row]:
        q = "SELECT * FROM sessions WHERE role = ?"
        args: list[Any] = [role]
        if task_id is not None:
            q += " AND task_id = ?"
            args.append(task_id)
        else:
            q += " AND order_id = ?"
            args.append(oid)
        return self.conn.execute(q + " ORDER BY created_at, rowid", args).fetchall()

    def lead(self, oid: str = ORDER) -> sqlite3.Row:
        rows = [s for s in self.sessions_of("lead", oid=oid)
                if s["state"] in ("spawning", "working", "idle", "parked")]
        assert len(rows) == 1, [dict(r) for r in self.sessions_of("lead", oid=oid)]
        return rows[0]

    def worker(self, tid: str) -> sqlite3.Row:
        rows = [s for s in self.sessions_of("worker", tid)
                if s["state"] in ("spawning", "working", "idle", "parked")]
        assert len(rows) == 1, [dict(r) for r in self.sessions_of("worker", tid)]
        return rows[0]

    def events(self, type_: str, oid: str | None = ORDER) -> list[dict[str, Any]]:
        q = "SELECT payload FROM events WHERE type = ?"
        args: list[Any] = [type_]
        if oid is not None:
            q += " AND order_id = ?"
            args.append(oid)
        return [json.loads(r["payload"]) for r in self.conn.execute(q + " ORDER BY id", args)]

    def meta(self, key: str) -> Any:
        row = self.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return None if row is None else json.loads(row["value"])

    # -- what sessions and the user do

    def as_(self, sid: str, *args: str) -> tuple[int, dict[str, Any]]:
        """Session `sid` runs `cluster <args> --json`: the Bash call through the hooks, then
        the verb itself"""
        short = self.session(sid)["short_id"]
        call = self.claude.bash(short, shlex.join(["cluster", *args, "--json"]))
        assert not call.blocked, call.reason
        return self.cli(*args)

    def end_turn(self, sid: str) -> None:
        self.claude.end_turn(self.session(sid)["short_id"])

    def client(self, *args: str) -> dict[str, Any]:
        code, out = self.cli(*args, "--command-id", f"c-{uuid.uuid4().hex[:8]}")
        assert code == 0, out
        return out

    def push(self, oid: str = ORDER, *extra: str, release: bool = True) -> None:
        code, out = self.cli("push", "--order-id", oid, "--project", "p", "--repo", REPO,
                             "--default-branch", DEFAULT, "--title", f"Order {oid}",
                             "--brief", "Build the thing in two steps.", "--ci-check", CI,
                             *extra)
        assert code == 0, out
        if release:
            self.client("release", oid)

    def green_all(self) -> None:
        for p in self.gh.prs(REPO):
            if p["state"] == "OPEN" and p.get("headRefOid"):
                self.gh.set_checks(p["headRefOid"], {CI: "SUCCESS"})

    def work(self, tid: str, files: dict[str, str]) -> int:
        """The task's worker commits `files` in its worktree, pushes its branch, opens its PR
        and delivers it"""
        w = self.worker(tid)
        t = self.task(tid)
        cwd = Path(w["cwd"])
        for name, text in files.items():
            (cwd / name).parent.mkdir(parents=True, exist_ok=True)
            (cwd / name).write_text(text)
        git("add", "-A", cwd=cwd)
        git("commit", "-q", "-m", f"{tid}: work", cwd=cwd)
        git("push", "-q", "origin", f"HEAD:refs/heads/{t['branch']}", cwd=cwd)
        base = f"cluster/{self.order(t['order_id'])['cluster_id']}"
        p = subprocess.run(["gh", "pr", "create", "--repo", REPO, "--base", base, "--head",
                            t["branch"], "--title", tid, "--body", "b"],
                           capture_output=True, text=True)
        assert p.returncode == 0, p.stderr
        number = int(p.stdout.strip().rsplit("/", 1)[-1])
        code, out = self.as_(w["session_id"], "delivered", "--pr", str(number))
        assert code == 0, out
        self.end_turn(w["session_id"])
        return number

    def review_pending(self, verdict: str = "--pass") -> list[int]:
        """Every assigned reviewer gives its verdict"""
        done = []
        for pr in self.conn.execute("SELECT number, reviewer_session_id FROM prs WHERE"
                                    " review_state = 'assigned'").fetchall():
            sid = pr["reviewer_session_id"]
            if not sid or self.session(sid)["state"] not in ("spawning", "working", "idle"):
                continue
            code, out = self.as_(sid, "review", str(pr["number"]), verdict, "--notes", "ok")
            assert code == 0, out
            self.end_turn(sid)
            done.append(pr["number"])
        return done

    def trunk(self) -> str | None:
        return sha(self.bare, f"refs/heads/{DEFAULT}")


def make(conn: sqlite3.Connection, cli: Any, fake_claude: FakeClaude, fake_gh: FakeGh,
         tmp_path: Path, **config: Any) -> SupWorld:
    bare = make_remote(tmp_path / "remote.git", DEFAULT)
    fake_gh.add_repo(REPO, bare)
    config.setdefault("finish_poll_s", 1.0)  # CI pending re-read at the next 1 s tick
    rt = config.pop("rt", None)
    cfg = Config(threaded_queue=config.pop("threaded_queue", False),
                 source=lambda _o: str(bare), rt=Runtime() if rt is None else rt, **config)
    return SupWorld(conn, cli, fake_claude, fake_gh, bare, tmp_path, Supervisor(cfg))


__all__ = ["CI", "DEFAULT", "FAKES", "ORDER", "REPO", "SupWorld", "cluster_bin_for_test",
           "db", "hermetic_path", "make"]
