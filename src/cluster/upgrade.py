"""`cluster upgrade [--to <sha|branch>] [--wait-quiet MIN] [--dry-run] [--json]`

Installs another commit of the cluster over a running one, the hand procedure of the README
made one verb. Run it from a shell (never from a session: it stops the supervisor). Steps:

1. Record `cluster doctor --json` and every order's state (and pause reason).
2. Resolve `--to` (default `main`) to a commit (`git ls-remote`, unless it is a SHA); the
   repository is the one the installed package came from (`direct_url.json`), or `--repo`.
   Nothing to do when that commit is installed already. A package with no recorded commit
   (not a `uv tool install git+...`) is refused: there would be nothing to roll back to.
3. Wait for a quiet moment, at most `--wait-quiet` minutes (default 25): no session
   `spawning` or `working`, a lead inside a fresh `cluster wait` excepted.
4. Stop the client loop, then the supervisor, gracefully: SIGTERM to each unit's main process
   only (`systemctl --user kill --kill-whom=main`), whatever `KillMode` the installed unit
   has, then wait for it to exit (`STOP_TIMEOUT_S`). Each finishes its step in flight and
   exits 0. Only units active before are stopped, and started again.
5. Quiet again? Else start both again and keep waiting (step 3) while time remains.
6. `uv tool install --force git+<repo>@<commit>`, then `cluster doctor --json` must report
   that commit.
7. Start the supervisor, then the client loop; restart `cluster-ui` when it ran as a unit.
8. Verify: doctor's schema and indexes as this code expects them, the supervisor ticked after
   its start (within `SETTLE_S`), the started units active, no long-running process still on
   the old commit (a `cluster ui` run by hand is reported, not failed), and no order newly
   `failed`, paused or held (other state changes, such as a merge landing, are reported).
9. On a failure from step 6 on: stop what was started, reinstall the previous commit, start
   the units again, and report both the failure and the rollback.

`--dry-run` runs only the read-only steps (doctor, states, the commit, which units are active,
one quiet check) and lists the commands it would run.

Every command runs through a `Runner` (`SystemRunner` here; tests pass a fake), so nothing in
the suite ever runs `systemctl`, `uv` or `git ls-remote` for real. Everything this module needs
is imported before the install replaces the package's files under the running process.
"""

import argparse
import json
import re
import sqlite3
import subprocess
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from importlib import metadata
from pathlib import Path
from typing import Any, NoReturn, Protocol

from . import CONTRACT, boundary, home, units
from . import commands_apply as capply
from .adapter import resolve_cluster_bin
from .doctor import DIST, installed
from .errors import VerbError
from .waitverb import STALE_WAIT_S

DEFAULT_WAIT_QUIET_MIN = 25.0
#: Seconds between two quiet checks, and two looks at a unit while it stops or starts
POLL_S = 15.0
UNIT_POLL_S = 1.0
#: Seconds a unit's main process gets to exit after SIGTERM (above the units' own bounds)
STOP_TIMEOUT_S = 240.0
#: Seconds the supervisor gets to tick after it starts
SETTLE_S = 90.0
INSTALL_TIMEOUT_S = 900.0
CALL_TIMEOUT_S = 120.0
_SHA = re.compile(r"^[0-9a-f]{7,40}$")
_RUNNING = ("active", "activating", "deactivating", "reloading")


class Runner(Protocol):
    def run(self, argv: Sequence[str], timeout: float | None = None) -> tuple[int, str, str]:
        """Run `argv`; (exit code, stdout, stderr). Never raises for a non-zero exit"""
        ...

    def sleep(self, seconds: float) -> None:
        ...

    def now(self) -> float:
        ...


class SystemRunner:
    """The real commands (`cluster upgrade` from a shell)"""

    def run(self, argv: Sequence[str], timeout: float | None = None) -> tuple[int, str, str]:
        try:
            p = subprocess.run(list(argv), capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            return 124, "", f"timed out after {int(timeout or 0)} s"
        except OSError as exc:
            return 127, "", str(exc)
        return p.returncode, p.stdout, p.stderr

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)

    def now(self) -> float:
        return time.time()


@dataclass
class Options:
    to: str = "main"
    wait_quiet_min: float = DEFAULT_WAIT_QUIET_MIN
    dry_run: bool = False
    repo: str | None = None
    supervisor_unit: str = units.SUPERVISOR
    client_unit: str = units.CLIENT
    ui_unit: str = units.UI
    poll_s: float = POLL_S
    stop_timeout_s: float = STOP_TIMEOUT_S
    settle_s: float = SETTLE_S


class Failed(Exception):
    def __init__(self, step: str, detail: str) -> None:
        super().__init__(f"{step}: {detail}")
        self.step, self.detail = step, detail


def source_url() -> str | None:
    """The repository the installed package was installed from (`direct_url.json`)"""
    try:
        raw = metadata.distribution(DIST).read_text("direct_url.json")
        info = json.loads(raw) if raw else {}
    except (metadata.PackageNotFoundError, OSError, ValueError):
        return None
    url = info.get("url") if isinstance(info, dict) else None
    if not isinstance(url, str) or not url:
        return None
    return url[4:] if url.startswith("git+") else url


# -- the store, read-only


def _ro(root: Path) -> sqlite3.Connection | None:
    path = home.db_path(root)
    if not path.is_file():
        return None
    conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    return conn


def busy_sessions(root: Path, now: float) -> list[dict[str, Any]]:
    """Sessions acting now: `spawning` or `working`, not stopped; a lead inside a `cluster
    wait` whose heartbeat is fresh is waiting, not acting (quiet)"""
    conn = _ro(root)
    if conn is None:
        return []
    try:
        rows = conn.execute("SELECT session_id, order_id, role, state, waiting_since FROM"
                            " sessions WHERE state IN ('spawning', 'working') AND stopped_at"
                            " IS NULL ORDER BY created_at").fetchall()
    finally:
        conn.close()
    return [{"session_id": r["session_id"], "order_id": r["order_id"], "role": r["role"],
             "state": r["state"]} for r in rows
            if not (r["role"] == "lead" and r["waiting_since"] is not None
                    and now - float(r["waiting_since"]) < STALE_WAIT_S)]


def order_states(root: Path) -> dict[str, dict[str, Any]]:
    """Every order: `{state, paused}` (`paused`: the pause or hold reason, or None)"""
    conn = _ro(root)
    if conn is None:
        return {}
    try:
        return {o["order_id"]: {"state": o["state"],
                                "paused": capply.pause_reason(conn, o)}
                for o in conn.execute("SELECT * FROM orders ORDER BY created_at, rowid")}
    finally:
        conn.close()


def compare(before: dict[str, dict[str, Any]], after: dict[str, dict[str, Any]]
            ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(changed, worse): every order whose state or pause changed; of those, the ones newly
    `failed`, paused or held, which fail the upgrade"""
    changed, worse = [], []
    for oid, was in before.items():
        now = after.get(oid)
        if now is None or now == was:
            continue
        row = {"order_id": oid, "before": was, "after": now}
        changed.append(row)
        if (now["state"] == "failed" and was["state"] != "failed") or (
                now["paused"] and not was["paused"]):
            worse.append(row)
    return changed, worse


# -- the upgrade


@dataclass
class Upgrade:
    opts: Options
    runner: Runner
    cluster_bin: str
    root: Path
    version: str
    commit: str | None
    url: str | None
    steps: list[dict[str, Any]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def step(self, name: str, **fields: Any) -> None:
        self.steps.append({"step": name, **fields})

    def call(self, argv: Sequence[str], timeout: float = CALL_TIMEOUT_S
             ) -> tuple[int, str, str]:
        return self.runner.run(list(argv), timeout=timeout)

    # -- reads

    def doctor(self) -> dict[str, Any]:
        code, out, err = self.call([self.cluster_bin, "doctor", "--json"])
        try:
            found = json.loads(out.strip().splitlines()[-1]) if out.strip() else None
        except ValueError:
            found = None
        if not isinstance(found, dict) or not found.get("ok"):
            raise Failed("doctor", f"`cluster doctor` exited {code}: {(err or out)[:300]}")
        return found

    def resolve(self, url: str) -> str:
        if _SHA.match(self.opts.to):
            return self.opts.to
        code, out, err = self.call(["git", "ls-remote", url, f"refs/heads/{self.opts.to}",
                                    f"refs/tags/{self.opts.to}"])
        if code != 0:
            raise Failed("resolve", f"git ls-remote exited {code}: {err.strip()[:300]}")
        for line in out.splitlines():
            sha, _, _ref = line.partition("\t")
            if _SHA.match(sha):
                return sha
        raise Failed("resolve", f"{self.opts.to!r} is not a branch or tag of {url}")

    def active(self, unit: str) -> bool:
        code, out, _ = self.call(["systemctl", "--user", "is-active", unit])
        return out.strip() in _RUNNING

    # -- side effects

    def stop(self, unit: str) -> None:
        """SIGTERM to the unit's main process only; wait until it has exited"""
        code, _, err = self.call(["systemctl", "--user", "kill", "--kill-whom=main",
                                  "--signal=SIGTERM", unit])
        if code != 0:
            raise Failed("stop", f"{unit}: systemctl kill exited {code}: {err.strip()[:200]}")
        deadline = self.runner.now() + self.opts.stop_timeout_s
        while self.active(unit):
            if self.runner.now() >= deadline:
                raise Failed("stop", f"{unit} still runs {int(self.opts.stop_timeout_s)} s"
                             " after SIGTERM")
            self.runner.sleep(UNIT_POLL_S)
        self.step("stopped", unit=unit)

    def start(self, unit: str, verb: str = "start") -> None:
        code, _, err = self.call(["systemctl", "--user", verb, unit])
        if code != 0:
            raise Failed("start", f"{unit}: systemctl {verb} exited {code}:"
                         f" {err.strip()[:200]}")
        self.step("started" if verb == "start" else "restarted", unit=unit)

    def install(self, url: str, sha: str) -> None:
        spec = f"git+{url}@{sha}"
        code, _, err = self.call(["uv", "tool", "install", "--force", spec],
                                 timeout=INSTALL_TIMEOUT_S)
        if code != 0:
            raise Failed("install", f"uv tool install exited {code}: {err.strip()[-300:]}")
        self.step("installed", spec=spec)

    def installed_commit(self, sha: str) -> dict[str, Any]:
        found = self.doctor()
        have = found.get("commit") or ""
        if not (have and have.startswith(sha)):
            raise Failed("version", f"installed commit is {have or 'unknown'}, not {sha}")
        self.step("version", commit=have, version=found.get("version"))
        return found

    # -- the flow

    def wait_quiet(self, deadline: float) -> None:
        while True:
            busy = busy_sessions(self.root, self.runner.now())
            if not busy:
                self.step("quiet")
                return
            if self.runner.now() >= deadline:
                raise Failed("quiet", f"{len(busy)} session(s) still acting after"
                             f" {self.opts.wait_quiet_min:g} min: "
                             + ", ".join(f"{b['role']} {b['session_id']}" for b in busy[:5]))
            self.runner.sleep(self.opts.poll_s)

    def run(self) -> dict[str, Any]:
        report: dict[str, Any] = {"ok": False, "contract": CONTRACT,
                                  "dry_run": self.opts.dry_run, "from": self.commit,
                                  "to": None, "steps": self.steps, "notes": self.notes,
                                  "rolled_back": False}
        before = self.doctor()
        orders = order_states(self.root)
        report["before"] = {"problems": before.get("problems", []), "orders": orders}
        self.step("recorded", orders=len(orders))
        url = self.opts.repo or self.url
        if url is None:
            raise Failed("source", "the installed package records no repository: pass --repo")
        sha = self.resolve(url)
        report["to"] = sha
        if self.commit is None:
            raise Failed("source", "the installed package records no commit (not a `uv tool"
                         " install git+...`): there would be nothing to roll back to")
        if self.commit.startswith(sha):
            self.notes.append(f"{sha} is installed already: nothing to do")
            report["ok"] = True
            return report
        names = [self.opts.client_unit, self.opts.supervisor_unit]  # stop order
        was = {u: self.active(u) for u in (*names, self.opts.ui_unit)}
        report["units"] = was
        if not was[self.opts.supervisor_unit]:
            self.notes.append(f"{self.opts.supervisor_unit} is not active: not stopped or"
                              " started")
        if self.opts.dry_run:
            busy = busy_sessions(self.root, self.runner.now())
            report["busy"] = busy
            plan = [f"systemctl --user kill --kill-whom=main --signal=SIGTERM {u}"
                    for u in names if was[u]]
            plan.append(f"uv tool install --force git+{url}@{sha}")
            plan += [f"systemctl --user start {u}" for u in reversed(names) if was[u]]
            if was[self.opts.ui_unit]:
                plan.append(f"systemctl --user restart {self.opts.ui_unit}")
            report["plan"] = plan
            report["ok"] = True
            return report
        stopping = [u for u in names if was[u]]
        starting = list(reversed(stopping))
        deadline = self.runner.now() + self.opts.wait_quiet_min * 60.0
        while True:
            self.wait_quiet(deadline)
            try:
                for u in stopping:
                    self.stop(u)
            except Failed:
                self._start_all(starting, quiet=True)
                raise
            busy = busy_sessions(self.root, self.runner.now())
            if not busy:
                break
            self.step("busy_after_stop", sessions=[b["session_id"] for b in busy])
            self._start_all(starting)
            if self.runner.now() >= deadline:
                raise Failed("quiet", "sessions became active while the loops were stopped,"
                             " and the wait ran out")
            self.runner.sleep(self.opts.poll_s)
        try:
            self.install(url, sha)
            self.installed_commit(sha)
            started_at = self.runner.now()
            self._start_all(starting)
            if was[self.opts.ui_unit]:
                self.start(self.opts.ui_unit, "restart")
            after = self.verify(started_at, starting, was[self.opts.ui_unit], orders)
        except Failed as exc:
            report["failed"] = {"step": exc.step, "detail": exc.detail}
            report["rolled_back"] = True
            report["rollback"] = self.rollback(url, starting, was[self.opts.ui_unit])
            return report
        changed, _ = compare(orders, after)
        report["after"] = {"orders": after, "changed": changed}
        report["ok"] = True
        return report

    def _start_all(self, starting: list[str], quiet: bool = False) -> None:
        for u in starting:
            if self.active(u):
                continue
            try:
                self.start(u)
            except Failed as exc:
                if not quiet:
                    raise
                self.notes.append(str(exc))

    def verify(self, started_at: float, started: list[str], ui_unit: bool,
               before: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
        deadline = self.runner.now() + self.opts.settle_s
        while True:
            found = self.doctor()
            tick = (found.get("supervisor") or {}).get("last_tick")
            ticked = (self.opts.supervisor_unit not in started
                      or (tick is not None and float(tick) >= started_at))
            if ticked:
                break
            if self.runner.now() >= deadline:
                raise Failed("verify", f"the supervisor did not tick within"
                             f" {int(self.opts.settle_s)} s of its start")
            self.runner.sleep(self.opts.poll_s)
        if found.get("schema_version") != found.get("schema_expected"):
            raise Failed("verify", f"store schema {found.get('schema_version')}, the new code"
                         f" runs {found.get('schema_expected')}")
        missing = (found.get("indexes") or {}).get("missing")
        if missing:
            raise Failed("verify", f"missing indexes: {', '.join(missing)}")
        for u in started:
            if not self.active(u):
                raise Failed("verify", f"{u} is not active after its start")
        for p in found.get("processes") or []:
            if not p.get("stale"):
                continue
            if p.get("kind") == "ui" and not ui_unit:
                self.notes.append(f"a `cluster ui` run by hand (pid {p.get('pid')}) runs the"
                                  " old code: restart it")
                continue
            raise Failed("verify", f"{p.get('kind')} (pid {p.get('pid')}) still runs"
                         f" {p.get('commit') or p.get('version')}")
        after = order_states(self.root)
        _, worse = compare(before, after)
        if worse:
            raise Failed("verify", "orders newly failed or paused since the upgrade began: "
                         + ", ".join(f"{w['order_id']} ({w['after']['state']},"
                                     f" {w['after']['paused']})" for w in worse))
        self.step("verified", supervisor_tick=(found.get("supervisor") or {}).get("last_tick"))
        return after

    def rollback(self, url: str, starting: list[str], ui_unit: bool) -> dict[str, Any]:
        """Back to the commit that was installed; never raises"""
        out: dict[str, Any] = {"ok": False, "to": self.commit}
        try:
            for u in reversed(starting):  # client first
                if self.active(u):
                    self.stop(u)
            if self.commit is None:
                raise Failed("rollback", "no previous commit recorded")
            self.install(url, self.commit)
            self.installed_commit(self.commit)
            self._start_all(starting)
            if ui_unit:
                self.start(self.opts.ui_unit, "restart")
            out["ok"] = True
        except Failed as exc:
            out["failed"] = {"step": exc.step, "detail": exc.detail}
            self._start_all(starting, quiet=True)
        return out


# -- the verb


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise VerbError("bad_args", detail=message)


def parser() -> argparse.ArgumentParser:
    p = _Parser(prog="cluster upgrade", description="install another commit of the cluster"
                " at a quiet moment, restarting its services; rolled back on a failure")
    p.add_argument("--to", default="main", help="a commit SHA, a branch or a tag (main)")
    p.add_argument("--wait-quiet", type=float, default=DEFAULT_WAIT_QUIET_MIN,
                   metavar="MINUTES", help="how long to wait for no session acting (25)")
    p.add_argument("--dry-run", action="store_true", help="read-only: what it would do")
    p.add_argument("--repo", help="the repository URL (default: where it was installed from)")
    p.add_argument("--json", action="store_true", help="one JSON object on one line")
    return p


def upgrade(opts: Options, runner: Runner | None = None, *, cluster_bin: str | None = None,
            root: Path | None = None, version: tuple[str, str | None] | None = None,
            url: str | None = None) -> dict[str, Any]:
    ver, commit = installed() if version is None else version
    u = Upgrade(opts=opts, runner=runner or SystemRunner(),
                cluster_bin=cluster_bin or resolve_cluster_bin(None),
                root=root or home.cluster_home(), version=ver, commit=commit,
                url=source_url() if url is None else url)
    try:
        report = u.run()
    except Failed as exc:
        return {"ok": False, "error": "upgrade_failed", "contract": CONTRACT,
                "failed": {"step": exc.step, "detail": exc.detail}, "steps": u.steps,
                "notes": u.notes, "rolled_back": False}
    if not report["ok"]:
        report["error"] = "upgrade_failed"
    return report


def render(r: dict[str, Any]) -> str:
    lines = [f"upgrade {'(dry run) ' if r.get('dry_run') else ''}"
             f"{(r.get('from') or '?')[:12]} -> {(r.get('to') or '?')[:12]}"]
    for s in r.get("steps", []):
        extra = ", ".join(f"{k}={v}" for k, v in s.items() if k != "step")
        lines.append(f"  {s['step']}" + (f" ({extra})" if extra else ""))
    lines += [f"  would run: {c}" for c in r.get("plan", [])]
    lines += [f"  busy: {b['role']} {b['session_id']}" for b in r.get("busy", [])]
    for c in (r.get("after") or {}).get("changed", []):
        lines.append(f"  order {c['order_id']}: {c['before']['state']} ->"
                     f" {c['after']['state']}")
    lines += [f"  note: {n}" for n in r.get("notes", [])]
    return "\n".join(lines)


def main(verb: str, argv: list[str]) -> int:
    as_json = "--json" in argv

    def body() -> dict[str, Any]:
        ns = parser().parse_args(argv)
        if ns.wait_quiet < 0:
            raise VerbError("bad_args", detail="--wait-quiet must be 0 or more")
        return upgrade(Options(to=ns.to, wait_quiet_min=ns.wait_quiet, dry_run=ns.dry_run,
                               repo=ns.repo))

    return boundary.guarded(body, as_json, render)
