"""A cluster on a local bare remote with the fake `gh`, for the merge-queue tests"""

import json
import sqlite3
import subprocess
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fakes.fake_gh import FakeGh
from gitfix import git, make_remote, order, sha

from cluster import clones, db, events, ids, machines, queue
from cluster import queuestate as qs

REPO = "acme/app"
DEFAULT = "trunk"
CID = "k-0000000a"
OID = "o-1"
BRANCH = f"cluster/{CID}"
CI = ["ci"]
#: The read intervals the merge-queue tests run with unless a test sets its own
FAST_POLLS = {"finish_poll_s": 1.0}


class FakeSessions:
    """Session management as steps 8 and 9 will provide it: rows only, no `claude`"""

    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []
        self.spawn = True

    def _session(self, conn: sqlite3.Connection, order_id: str, role: str,
                 task_id: str | None) -> str:
        sid = ids.new_id("session")
        with db.write(conn):
            conn.execute("INSERT INTO sessions (session_id, name, order_id, task_id, role,"
                         " state, created_at) VALUES (?, ?, ?, ?, ?, 'working', 1)",
                         (sid, f"{role}-{sid}", order_id, task_id, role))
        return sid

    def spawn_reviewer(self, conn, order_id, pr, head_sha, brief):
        self.calls.append(("reviewer", pr, head_sha, brief))
        return self._session(conn, order_id, "reviewer", None) if self.spawn else None

    def spawn_integrator(self, conn, order_id, task_id, branch, brief):
        self.calls.append(("integrator", task_id, branch, brief))
        return self._session(conn, order_id, "integrator", task_id) if self.spawn else None

    def rest_task(self, conn, order_id, task_id):
        """As `SessionsAdapter.rest_task` on rows: a `work` task's worker rests (kept, stopped
        when idle), every other session of the task ends"""
        self.calls.append(("rest", task_id))
        kind = conn.execute("SELECT kind FROM tasks WHERE task_id = ?",
                            (task_id,)).fetchone()["kind"]
        with db.write(conn):
            for s in conn.execute("SELECT session_id, state, role FROM sessions WHERE"
                                  " task_id = ? AND state IN ('spawning', 'working', 'idle',"
                                  " 'parked')", (task_id,)).fetchall():
                if s["role"] == "worker" and kind == "work":
                    if s["state"] in ("idle", "parked"):
                        conn.execute("UPDATE sessions SET stopped_at = COALESCE(stopped_at, 1)"
                                     " WHERE session_id = ?", (s["session_id"],))
                    continue
                machines.move_session(conn, s["session_id"], s["state"], "ended")

    def reviewers(self, pr: int) -> list[str]:
        return [c[2] for c in self.calls if c[0] == "reviewer" and c[1] == pr]

    def reviewer_briefs(self, pr: int) -> list[str]:
        return [c[3] for c in self.calls if c[0] == "reviewer" and c[1] == pr]


@dataclass
class World:
    conn: sqlite3.Connection
    bare: Path
    clone: Path
    gh: FakeGh
    sessions: FakeSessions
    tmp: Path
    now: float = 1000.0
    results: list[queue.TickResult] = field(default_factory=list)
    #: `queue.tick`'s read intervals of the final PR this world runs with: CI pending in
    #: `finishing` is re-read at the next 1 s tick, as these tests were written for; the
    #: cadence itself is tested with the real defaults (`test_final_pr_reads`, `polls = {}`)
    polls: dict[str, Any] = field(default_factory=lambda: dict(FAST_POLLS))

    def tick(self, advance: float = 1.0, wait_tests: bool = True) -> queue.TickResult:
        self.now += advance
        r = queue.tick(self.conn, OID, sessions=self.sessions, now=self.now, **self.polls)
        self.results.append(r)
        if wait_tests:
            self.wait_tests()
        return r

    def wait_tests(self, timeout: float = 60.0) -> None:
        """Let a detached test command the tick started finish (real time, not `now`)"""
        run = qs.get(self.conn, qs.key(OID, "tests"))
        if not run:
            return
        exit_file = Path(run["exit_file"])
        end = time.monotonic() + timeout
        while time.monotonic() < end and not (exit_file.exists()
                                              and exit_file.read_text().strip()):
            time.sleep(0.05)

    def task(self, tid: str) -> sqlite3.Row:
        return self.conn.execute("SELECT * FROM tasks WHERE task_id = ?", (tid,)).fetchone()

    def pr_row(self, number: int) -> sqlite3.Row:
        return self.conn.execute("SELECT * FROM prs WHERE order_id = ? AND number = ?",
                                 (OID, number)).fetchone()

    def order(self) -> sqlite3.Row:
        return self.conn.execute("SELECT * FROM orders WHERE order_id = ?", (OID,)).fetchone()

    def head(self, branch: str) -> str | None:
        return sha(self.bare, f"refs/heads/{branch}")

    def pr(self, number: int) -> dict[str, Any]:
        return next(p for p in self.gh.prs(REPO) if p["number"] == number)

    def green(self, number: int) -> str:
        head = self.pr(number)["headRefOid"]
        self.gh.set_checks(head, {"ci": "SUCCESS"})
        return head

    def approve(self, number: int, verdict: str = "pass") -> None:
        """What step 10's `cluster review` writes"""
        with db.write(self.conn):
            self.conn.execute("UPDATE prs SET review_state = ?, review_notes = ? WHERE"
                              " order_id = ? AND number = ? AND review_state = 'assigned'",
                              (verdict, f"{verdict}: notes", OID, number))

    def events(self, type_: str) -> list[dict[str, Any]]:
        return [json.loads(r["payload"]) for r in self.conn.execute(
            "SELECT payload FROM events WHERE order_id = ? AND type = ? ORDER BY id",
            (OID, type_))]

    def messages(self, to: str | None = None) -> list[str]:
        if to is None:
            rows = self.conn.execute("SELECT body FROM messages WHERE order_id = ? AND"
                                     " to_session_id IS NULL ORDER BY id", (OID,))
        else:
            rows = self.conn.execute("SELECT body FROM messages WHERE to_session_id = ?"
                                     " ORDER BY id", (to,))
        return [r["body"] for r in rows]

    def drive(self, until: Callable[[], bool], rounds: int = 25, green: bool = True,
              approve: bool = True, advance: float = 1.0) -> None:
        """Tick (`advance` seconds each), turning every open PR's head green and every
        assigned review into a pass"""
        for _ in range(rounds):
            if until():
                return
            if green:
                for p in self.gh.prs(REPO):
                    if p["state"] == "OPEN" and p["headRefOid"]:
                        self.gh.set_checks(p["headRefOid"], {"ci": "SUCCESS"})
            if approve:
                for (n,) in self.conn.execute("SELECT number FROM prs WHERE order_id = ? AND"
                                              " review_state = 'assigned'", (OID,)).fetchall():
                    self.approve(n)
            self.tick(advance=advance)
        assert until(), self.results[-3:]

    def integrated(self, *tids: str) -> Callable[[], bool]:
        return lambda: all(self.task(t)["state"] == "integrated" for t in tids)

    def commit(self, branch: str, files: dict[str, str], start: str | None = None,
               message: str = "change") -> str:
        """Commit `files` on `branch` (created from `start` if new) and push it"""
        with tempfile.TemporaryDirectory() as tmp:
            git("clone", "-q", str(self.bare), tmp)
            if start is not None:
                git("checkout", "-q", "-b", branch, f"origin/{start}", cwd=tmp)
            else:
                git("checkout", "-q", branch, cwd=tmp)
            for name, text in files.items():
                (Path(tmp) / name).parent.mkdir(parents=True, exist_ok=True)
                (Path(tmp) / name).write_text(text)
            git("add", "-A", cwd=tmp)
            git("commit", "-q", "-m", message, cwd=tmp)
            git("push", "-q", "origin", f"HEAD:refs/heads/{branch}", cwd=tmp)
            return git("rev-parse", "HEAD", cwd=tmp).stdout.strip()

    def add_task(self, tid: str, *, kind: str = "work", state: str = "running",
                 worker: bool = True) -> str:
        branch = f"work/{CID}/{tid}"
        with db.write(self.conn):
            self.conn.execute(
                "INSERT INTO tasks (task_id, order_id, kind, title, brief, state, branch,"
                " created_at, updated_at) VALUES (?, ?, ?, ?, 'b', ?, ?, ?, ?)",
                (tid, OID, kind, f"task {tid}", state, branch, self.now, self.now))
            if worker:
                self.conn.execute(
                    "INSERT INTO sessions (session_id, name, order_id, task_id, role, state,"
                    " created_at) VALUES (?, ?, ?, ?, 'worker', 'idle', 1)",
                    (f"s-w{tid[2:]}", f"worker-{tid}", OID, tid))
        return branch

    def open_pr(self, head: str, base: str = BRANCH, title: str = "pr") -> int:
        p = subprocess.run(["gh", "pr", "create", "--repo", REPO, "--base", base, "--head", head,
                            "--title", title, "--body", "b"], capture_output=True, text=True)
        assert p.returncode == 0, p.stderr
        return int(p.stdout.strip().rsplit("/", 1)[-1])

    def deliver(self, tid: str, number: int) -> None:
        """What step 10's `cluster delivered --pr <n>` does"""
        self.now += 1
        with db.write(self.conn):
            state = self.task(tid)["state"]
            machines.move_task(self.conn, tid, state, "in_queue",
                               sets={"pr": number, "delivered_at": self.now}, now=self.now)

    def work(self, tid: str, files: dict[str, str], base: str = BRANCH,
             worker: bool = True) -> int:
        """A task whose worker committed `files`, opened its PR and delivered it"""
        branch = self.add_task(tid, worker=worker)
        self.commit(branch, files, start=BRANCH, message=f"{tid}")
        number = self.open_pr(branch, base=base, title=tid)
        self.deliver(tid, number)
        return number


def world(conn: sqlite3.Connection, tmp_path: Path, fake_gh: FakeGh, *,
          ci_checks: list[str] | None = None, test_cmd: str | None = None,
          ci_timeout_min: int = 45, files: dict[str, str] | None = None) -> World:
    bare = make_remote(tmp_path / "remote.git", DEFAULT)
    if files:
        with tempfile.TemporaryDirectory() as tmp:
            git("clone", "-q", "-b", DEFAULT, str(bare), tmp)
            for name, text in files.items():
                (Path(tmp) / name).write_text(text)
            git("add", "-A", cwd=tmp)
            git("commit", "-q", "-m", "fixture files", cwd=tmp)
            git("push", "-q", "origin", f"HEAD:refs/heads/{DEFAULT}", cwd=tmp)
    order(conn, OID, CID, state="starting", repo=REPO, default=DEFAULT)
    with db.write(conn):
        conn.execute("UPDATE orders SET ci_checks = ?, test_cmd = ?, ci_timeout_min = ?,"
                     " title = 'The order', brief = 'Do the thing' WHERE order_id = ?",
                     (json.dumps(CI if ci_checks is None else ci_checks), test_cmd,
                      ci_timeout_min, OID))
    made = clones.setup_clone(conn, OID, str(bare), config=tmp_path / "claude.json",
                              install_roles=lambda _t: None)
    with db.write(conn):
        machines.move_order(conn, OID, "starting", "running")
    fake_gh.add_repo(REPO, bare)
    if test_cmd:
        queue.set_local_tests(conn, OID, True)
    return World(conn, bare, made.path, fake_gh, FakeSessions(), tmp_path)


#: The working directory of `gh` calls a test makes as the user (merging the final PR)
USER_DESK = "user-desk"
_VALUED = {"--repo", "-R", "--match-head-commit", "--subject", "-t", "--body", "-b", "--comment",
           "-c", "--title", "--base", "-B", "--head", "-H", "--body-file", "-F", "--json",
           "--state"}


def pr_number(argv: list[str]) -> int | None:
    """The PR a `pr <verb>` call names"""
    rest, i = argv[2:], 0
    while i < len(rest):
        a = rest[i]
        if a in _VALUED:
            i += 2
        elif a.startswith("-"):
            i += 1
        else:
            return int(a) if a.isdigit() else None
    return None


def default_branch_violations(gh: FakeGh) -> list[str]:
    """Every `gh` call (other than the user's own) that merged, closed, re-based or wrote
    through the API against the default branch, from the fake's call log"""
    bases: dict[tuple[str, int], str] = {}
    with gh.state.data() as data:
        for repo, prs in data["prs"].items():
            for p in prs:
                bases[(repo, p["number"])] = p["baseRefName"]
    bad = []
    for call in gh.calls():
        argv, cwd = call["argv"], call.get("cwd", "")
        if Path(cwd).name == USER_DESK:
            continue
        if argv[:1] == ["api"]:
            rest = argv[1:]
            if any(a in ("-X", "--method") or a.startswith(("--method=", "-X", "-f", "-F",
                                                              "--field", "--raw-field",
                                                              "--input")) for a in rest):
                bad.append(f"api write: {argv}")
            continue
        if argv[:2] == ["pr", "edit"] and any(a in ("--base", "-B") or a.startswith("--base=")
                                              for a in argv):
            bad.append(f"base edit: {argv}")
        if argv[:2] in (["pr", "merge"], ["pr", "close"]):
            repo = argv[argv.index("--repo") + 1] if "--repo" in argv else REPO
            number = pr_number(argv)
            if number is not None and bases.get((repo, number)) == DEFAULT:
                bad.append(f"{argv[1]} of a PR into {DEFAULT}: {argv}")
    return bad


def complete(w: World, summary: str = "Summary of the work") -> None:
    """What step 10's `cluster complete` leaves: an applied command and `finishing`"""
    with db.write(w.conn):
        w.conn.execute(
            "INSERT INTO commands (command_id, verb, issuer, order_id, mode, args, args_hash,"
            " state, created_at, applied_at) VALUES ('c-done', 'complete', 's-lead', ?, 'A', ?,"
            " 'h', 'applied', 1, 1)", (OID, json.dumps({"summary": summary})))
        machines.move_order(w.conn, OID, "running", "finishing", reason="complete")


def parents(bare: Path, ref: str) -> list[str]:
    return git("--git-dir", str(bare), "rev-list", "--parents", "-n", "1", ref).stdout.split()[1:]


def contains(bare: Path, ancestor: str, tip: str) -> bool:
    return git("--git-dir", str(bare), "merge-base", "--is-ancestor", ancestor, tip,
               check=False).returncode == 0


__all__ = ["BRANCH", "CID", "DEFAULT", "OID", "REPO", "USER_DESK", "FakeSessions", "World",
           "complete", "contains", "default_branch_violations",
           "events", "parents", "pr_number", "qs", "world"]
