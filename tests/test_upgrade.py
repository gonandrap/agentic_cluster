"""`cluster upgrade` on a fake host (every `systemctl`, `uv`, `git ls-remote` and `cluster
doctor` call goes to `FakeHost`; nothing real runs), and doctor's long-running processes"""

import json
import os
import signal
import sqlite3
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import pytest
import rows

from cluster import commands_apply as ca
from cluster import db, doctor, harness, procs, schema, units, upgrade
from cluster.cli import main

OLD = "a" * 40
NEW = "b" * 40
URL = "https://example.invalid/acme/cluster"
SUP, CLI, UI = units.SUPERVISOR, units.CLIENT, units.UI


KIND = {SUP: "supervisor", CLI: "client", UI: "ui"}


class FakeHost:
    """systemd user units, `uv tool install` and the installed `cluster doctor`, in memory.

    A unit's main process exits on SIGTERM unless `linger[unit]` says how many seconds it
    takes (`inf`: never); `systemctl stop` ends it unless the unit is in `unstoppable`. As in
    systemd, `start` on a unit whose process is still exiting does nothing, and a process
    that exits 0 later is not restarted. `on[event]` hooks run at `kill <unit>`,
    `start <unit>`, `install <sha>`, `doctor` (each may raise, as a signal would)."""

    def __init__(self, active: dict[str, bool] | None = None, commit: str = OLD) -> None:
        self.t = 1_000_000.0
        self.units = dict(active if active is not None else {SUP: True, CLI: True, UI: False})
        self.commit = commit
        self.calls: list[list[str]] = []
        self.tick_at: float | None = self.t - 5
        self.fail_install: set[str] = set()
        self.fail_start: set[str] = set()
        self.no_tick = False
        self.stale_ui = False
        self.on: dict[str, Callable[[], None]] = {}
        self.linger: dict[str, float] = {}
        self.exits_at: dict[str, float] = {}
        self.unstoppable: set[str] = set()
        self.no_flag: set[str] = set()  # commits whose doctor refuses `--no-vendors`
        self.keeps_old: set[str] = set()
        self.pid = {u: 100 + i for i, u in enumerate((SUP, CLI, UI))}
        self.runs = {u: commit for u in self.units}  # the commit each unit's process runs
        #: the staged build (`env UV_TOOL_DIR=... uv tool install`): seconds it takes, the
        #: commits whose stage fails, and the commits staged so far
        self.stage_s = 0.0
        self.fail_stage: set[str] = set()
        self.staged: list[str] = []
        #: whether `upgrade.swap` was present during each live install, by commit
        self.marker_seen: dict[str, bool] = {}
        self.home: Path | None = None
        #: the schema version the staged build's interpreter reports
        self.target_schema: int | None = schema.SCHEMA_VERSION
        #: a stage writes a uv tool directory on disk (an entry point, `direct_url.json`),
        #: each entry point a script printing its commit: `cluster_bin` can be flipped to it
        self.real_stage = False

    def sleep(self, seconds: float) -> None:
        self.t += seconds

    def now(self) -> float:
        return self.t

    def hook(self, event: str) -> None:
        if event in self.on:
            self.on[event]()

    def up(self, unit: str) -> bool:
        if unit in self.exits_at and self.t >= self.exits_at[unit]:
            del self.exits_at[unit]
            self.units[unit] = False  # exited 0: Restart=on-failure leaves it down
        return self.units.get(unit, False)

    def run(self, argv: Sequence[str], timeout: float | None = None) -> tuple[int, str, str]:
        argv = list(argv)
        self.calls.append(argv)
        if argv[0] == "systemctl":
            assert argv[1] == "--user"
            verb, unit = argv[2], argv[-1]
            if verb == "is-active":
                up = self.up(unit)
                return (0 if up else 3), ("active\n" if up else "inactive\n"), ""
            if verb == "show":
                assert argv[3:6] == ["-p", "MainPID", "--value"]
                return 0, f"{self.pid[unit] if self.up(unit) else 0}\n", ""
            if verb == "kill":
                assert "--kill-whom=main" in argv and "--signal=SIGTERM" in argv
                if unit in self.linger:
                    self.exits_at.setdefault(unit, self.t + self.linger[unit])
                else:
                    self.units[unit] = False
                self.hook(f"kill {unit}")
                return 0, "", ""
            if verb == "stop":
                if unit not in self.unstoppable:
                    self.units[unit] = False
                    self.exits_at.pop(unit, None)
                return 0, "", ""
            if verb in ("start", "restart"):
                self.hook(f"start {unit}")
                if unit in self.fail_start:
                    return 1, "", f"Job for {unit} failed"
                if verb == "start" and self.up(unit):
                    return 0, "", ""  # already active: systemd does nothing
                self.exits_at.pop(unit, None)
                self.units[unit] = True
                self.pid[unit] += 10
                if unit not in self.keeps_old:
                    self.runs[unit] = self.commit
                if unit == SUP and not self.no_tick:
                    self.tick_at = self.t + 1
                return 0, "", ""
            raise AssertionError(argv)
        if argv[0] == "env":
            assert argv[1].startswith("UV_TOOL_DIR=") and argv[2].startswith("UV_TOOL_BIN_DIR=")
            assert argv[3:7] == ["uv", "tool", "install", "--force"]
            assert "/versions/" in argv[1]
            sha = argv[7].rsplit("@", 1)[1]
            self.t += self.stage_s  # the download and the build
            self.hook(f"stage {sha}")
            if sha in self.fail_stage:
                return 1, "", "network unreachable"
            self.staged.append(sha)
            if self.real_stage:
                fake_tool_dir(Path(argv[1].split("=", 1)[1]), Path(argv[2].split("=", 1)[1]),
                              FULL.get(sha, sha))
            return 0, "", ""
        if argv[0].endswith("/bin/python"):
            assert "/versions/" in argv[0] and "schema.SCHEMA_VERSION" in argv[-1]
            if self.target_schema is None:
                return 1, "", "ModuleNotFoundError: No module named 'cluster'"
            return 0, f"{self.target_schema}\n", ""
        if argv[0] == "uv":
            assert argv[:4] == ["uv", "tool", "install", "--force"]
            spec = argv[4]
            assert spec.startswith(f"git+{URL}@")
            sha = spec.rsplit("@", 1)[1]
            if self.home is not None:
                self.marker_seen[sha] = (self.home / "upgrade.swap").exists()
            self.hook(f"install {sha}")
            if sha in self.fail_install:
                return 1, "", "resolution failed"
            self.commit = sha
            return 0, "", ""
        if argv[0] == "git":
            assert argv[1:3] == ["ls-remote", URL]
            return 0, f"{NEW}\trefs/heads/main\n", ""
        if argv[1:3] == ["doctor", "--json"]:
            if argv[3:] not in ([], ["--no-vendors"]):
                raise AssertionError(argv)
            if argv[3:] and self.commit in self.no_flag:  # a commit from before the flag
                return 2, json.dumps({"ok": False, "error": "bad_args"}) + "\n", ""
            self.hook("doctor")
            procs_ = [{"kind": KIND[u], "pid": self.pid[u], "commit": self.runs[u],
                       "version": "0.1.0", "started_at": 1, "stale": self.runs[u] != self.commit}
                      for u in (SUP, CLI, UI) if self.up(u)]
            if self.stale_ui:
                procs_.append({"kind": "ui", "pid": 77, "commit": OLD, "version": "0.1.0",
                               "started_at": 1, "stale": self.commit != OLD})
            return 0, json.dumps({
                "ok": True, "contract": 1, "version": "0.1.0", "commit": self.commit,
                "schema_version": schema.SCHEMA_VERSION,
                "schema_expected": schema.SCHEMA_VERSION,
                "indexes": {"expected": [], "missing": []},
                "supervisor": {"last_tick": self.tick_at, "age_s": 1}, "processes": procs_,
                "problems": []}) + "\n", ""
        raise AssertionError(f"unexpected command {argv}")

    def ran(self, *prefix: str) -> list[list[str]]:
        return [c for c in self.calls if c[:len(prefix)] == list(prefix)]

    def side_effects(self) -> list[list[str]]:
        return [c for c in self.calls if c[0] == "uv" or (
            c[0] == "systemctl" and c[2] in ("kill", "start", "restart", "stop"))]

    def all_up(self) -> bool:
        return self.up(SUP) and self.up(CLI)


#: short commit -> the full one a stage records (`direct_url.json`)
FULL = {NEW[:9]: NEW}


#: commits staged as packages from before the explicit-allow hook protocol
PRE_PROTOCOL: set[str] = set()


def fake_tool_dir(tools: Path, bin_dir: Path, commit: str) -> None:
    """What `uv tool install` writes: the package's env with its entry point and
    `direct_url.json`, and the entry point's symlink in the bin directory; the package's
    `hook.py` starts with the protocol header unless the commit is in `PRE_PROTOCOL`"""
    env = tools / upgrade.TOOL_NAME
    site = env / "lib" / "python3.12" / "site-packages"
    info = site / "agentic_cluster-0.1.0.dist-info"
    info.mkdir(parents=True)
    (site / "cluster").mkdir()
    (site / "cluster" / "hook.py").write_text(
        ("" if commit in PRE_PROTOCOL else harness.PROTOCOL_HEADER + "\n") + '"""hook"""\n')
    (info / "direct_url.json").write_text(json.dumps(
        {"url": URL, "vcs_info": {"vcs": "git", "commit_id": commit}}))
    entry = env / "bin" / "cluster"
    entry.parent.mkdir(parents=True)
    entry.write_text(f"#!/bin/sh\necho {commit}\n")
    entry.chmod(0o755)
    bin_dir.mkdir(parents=True, exist_ok=True)
    (bin_dir / "cluster").symlink_to(entry)


def once(fn: Callable[[], None]) -> Callable[[], None]:
    done: list[int] = []

    def hook() -> None:
        if not done:
            done.append(1)
            fn()

    return hook


def interrupt(signum: int = signal.SIGTERM) -> Callable[[], None]:
    def hook() -> None:
        raise upgrade.Interrupted(signum)

    return once(hook)


def run(host: FakeHost, cluster_home: Path, **opts: Any) -> dict[str, Any]:
    host.home = cluster_home
    return upgrade.upgrade(upgrade.Options(poll_s=10, **opts), host,
                           cluster_bin="/opt/bin/cluster", root=cluster_home,
                           version=("0.1.0", host.commit), url=URL)


@pytest.fixture
def store(conn):
    rows.order(conn, "o-1", "running")
    rows.order(conn, "o-2", "ready_for_main", main_pr=4)
    return conn


def _busy(conn, sid: str, role: str = "worker", state: str = "working") -> None:
    rows.session(conn, sid, state, role=role)


def _calm(conn, sid: str) -> None:
    with db.write(conn):
        conn.execute("UPDATE sessions SET state = 'idle' WHERE session_id = ?", (sid,))


# -- the happy path


def test_upgrade_stops_client_then_supervisor_installs_and_starts_them_back(store,
                                                                         cluster_home):
    host = FakeHost()
    r = run(host, cluster_home)
    assert r["ok"], r
    assert (r["from"], r["to"], r["rolled_back"]) == (OLD, NEW, False)
    assert host.commit == NEW
    assert host.side_effects() == [
        ["systemctl", "--user", "kill", "--kill-whom=main", "--signal=SIGTERM", CLI],
        ["systemctl", "--user", "kill", "--kill-whom=main", "--signal=SIGTERM", SUP],
        ["uv", "tool", "install", "--force", f"git+{URL}@{NEW}"],
        ["systemctl", "--user", "start", SUP],
        ["systemctl", "--user", "start", CLI]]
    assert host.units == {SUP: True, CLI: True, UI: False}
    assert r["before"]["orders"] == {"o-1": {"state": "running", "paused": None},
                                     "o-2": {"state": "ready_for_main", "paused": None}}
    assert r["after"]["changed"] == []
    assert [s["step"] for s in r["steps"]] == [
        "recorded", "staged", "stopping", "stopped", "stopped", "backed_up", "installed",
        "version", "started", "started", "verified"]
    assert r["backup"] == str(cluster_home / f"store-before-upgrade-{OLD[:12]}.db")
    assert host.staged == [NEW] and host.marker_seen == {NEW: True}
    assert not (cluster_home / "upgrade.swap").exists()
    assert list((cluster_home / "versions").iterdir()) == []
    assert r["working_at_stop"] == [] and r["outage_s"] is not None


def test_a_ui_unit_is_restarted_and_a_hand_run_ui_on_old_code_is_reported(store,
                                                                         cluster_home):
    host = FakeHost({SUP: True, CLI: True, UI: True})
    r = run(host, cluster_home)
    assert r["ok"] and ["systemctl", "--user", "restart", UI] in host.calls
    host = FakeHost({SUP: True, CLI: True, UI: False})
    host.stale_ui = True
    r = run(host, cluster_home)
    assert r["ok"] and any("cluster ui" in n and "pid 77" in n for n in r["notes"])
    assert not host.ran("systemctl", "--user", "restart")


def test_dry_run_changes_nothing_and_lists_the_commands(store, cluster_home):
    _busy(store, "s-w")
    host = FakeHost()
    r = run(host, cluster_home, dry_run=True)
    assert r["ok"] and r["dry_run"] and host.side_effects() == []
    assert r["plan"][0].startswith(f"UV_TOOL_DIR={cluster_home}/versions/{NEW}/tools uv")
    assert r["plan"][1:] == [
        f"systemctl --user kill --kill-whom=main --signal=SIGTERM {CLI}",
        f"systemctl --user kill --kill-whom=main --signal=SIGTERM {SUP}",
        f"uv tool install --force git+{URL}@{NEW}",
        f"systemctl --user start {SUP}", f"systemctl --user start {CLI}"]
    assert [b["session_id"] for b in r["busy"]] == ["s-w"]


def test_an_installed_target_is_nothing_to_do(store, cluster_home):
    host = FakeHost(commit=NEW)
    r = run(host, cluster_home, to=NEW[:10])
    assert r["ok"] and host.side_effects() == [] and "nothing to do" in r["notes"][0]


def test_a_package_with_no_recorded_commit_is_refused(store, cluster_home):
    host = FakeHost()
    r = upgrade.upgrade(upgrade.Options(), host, cluster_bin="/opt/bin/cluster",
                        root=cluster_home, version=("0.1.0", None), url=URL)
    assert not r["ok"] and r["error"] == "upgrade_failed"
    assert r["failed"]["step"] == "source" and host.side_effects() == []


# -- quiet


def test_it_waits_for_quiet_and_a_lead_in_cluster_wait_counts_as_quiet(store, cluster_home):
    _busy(store, "s-lead", role="lead")
    with db.write(store):
        store.execute("UPDATE sessions SET waiting_since = ? WHERE session_id = 's-lead'",
                      (db.now(),))
    _busy(store, "s-w")
    host = FakeHost()
    real_sleep = host.sleep
    slept = []

    def sleep(s):
        slept.append(s)
        if len(slept) == 3:
            _calm(store, "s-w")  # the worker's turn ends
        real_sleep(s)

    host.sleep = sleep  # type: ignore[method-assign]
    host.t = db.now()
    r = run(host, cluster_home, wait_quiet_min=25)
    assert r["ok"], r
    assert len(slept) >= 3 and host.commit == NEW
    assert [s["step"] for s in r["steps"]][:4] == ["recorded", "staged", "quiet", "stopping"]
    assert r["working_at_stop"] == []  # the lead in `cluster wait` is not acting


def test_no_quiet_moment_in_time_touches_nothing(store, cluster_home):
    _busy(store, "s-w")
    host = FakeHost()
    r = run(host, cluster_home, wait_quiet_min=1)
    assert not r["ok"] and r["failed"]["step"] == "quiet" and "s-w" in r["failed"]["detail"]
    assert host.side_effects() == [] and host.commit == OLD


def test_busy_again_after_the_stop_starts_both_back_and_keeps_waiting(store, cluster_home):
    host = FakeHost()
    def wakes() -> None:  # a session starts acting while the loops stop, once
        _busy(store, "s-w")
        del host.on[f"kill {SUP}"]

    host.on[f"kill {SUP}"] = wakes
    calmed = []

    def calm_later(s, real=host.sleep):
        if not calmed and host.units[SUP]:
            calmed.append(1)
            _calm(store, "s-w")
        real(s)

    host.sleep = calm_later  # type: ignore[method-assign]
    r = run(host, cluster_home, wait_quiet_min=25)
    assert r["ok"], r
    steps = [s["step"] for s in r["steps"]]
    assert steps.index("busy_after_stop") < steps.index("installed")
    starts = host.ran("systemctl", "--user", "start")
    assert starts == [["systemctl", "--user", "start", SUP], ["systemctl", "--user", "start",
                                                              CLI]] * 2
    assert len(host.ran("uv")) == 1


# -- failures and the rollback


def test_a_failed_install_reinstalls_the_previous_commit_and_restarts(store, cluster_home):
    host = FakeHost()
    host.fail_install.add(NEW)
    r = run(host, cluster_home)
    assert not r["ok"] and r["error"] == "upgrade_failed" and r["rolled_back"]
    assert r["failed"]["step"] == "install"
    assert r["rollback"] == {"ok": True, "to": OLD}
    assert host.commit == OLD and host.units[SUP] and host.units[CLI]
    assert [c[-1] for c in host.ran("uv")] == [f"git+{URL}@{NEW}", f"git+{URL}@{OLD}"]


def test_a_supervisor_that_never_ticks_after_its_start_is_rolled_back(store, cluster_home):
    host = FakeHost()
    host.no_tick = True
    r = run(host, cluster_home)
    assert not r["ok"] and r["failed"]["step"] == "verify" and "tick" in r["failed"]["detail"]
    assert r["rollback"]["ok"] and host.commit == OLD
    kills = host.ran("systemctl", "--user", "kill")
    assert [k[-1] for k in kills] == [CLI, SUP, CLI, SUP]  # the new ones stopped gracefully


def _bump_schema_on_new_start(host: FakeHost, conn) -> None:
    """The new supervisor's first open migrates the store one version up"""
    real_run = host.run

    def run_(argv, timeout=None):
        out = real_run(argv, timeout)
        if list(argv)[:3] == ["systemctl", "--user", "start"] and argv[-1] == SUP and (
                host.commit == NEW):
            with db.write(conn):
                conn.execute("UPDATE meta SET value = ? WHERE key = 'schema_version'",
                             (str(schema.SCHEMA_VERSION + 1),))
        return out

    host.run = run_  # type: ignore[method-assign]


def test_a_failed_verify_after_a_schema_bump_refuses_the_rollback(store, cluster_home):
    """Review of #64: the previous code refuses a migrated store, so no rollback; the new
    code stays installed and running, the report says so with the way back by hand, and a
    copy of the store from before the new code started is there"""
    host = FakeHost()
    host.no_tick = True
    _bump_schema_on_new_start(host, store)
    r = run(host, cluster_home)
    assert not r["ok"] and r["failed"]["step"] == "verify"
    assert r["rolled_back"] is False
    assert r["rollback"]["refused"] == "schema_moved"
    assert host.commit == NEW and host.all_up()
    assert [c[-1] for c in host.ran("uv")] == [f"git+{URL}@{NEW}"]  # nothing reinstalled
    backup = Path(r["backup"])
    assert backup == cluster_home / f"store-before-upgrade-{OLD[:12]}.db"
    copy = sqlite3.connect(backup)
    try:
        assert schema.version(copy) == schema.SCHEMA_VERSION
        assert copy.execute("SELECT count(*) FROM orders").fetchone()[0] == 2
    finally:
        copy.close()
    text = upgrade.render(r)
    assert "ROLLBACK REFUSED" in text and "rolled back" not in text.lower().replace(
        "rolled_back", "")
    assert any(f"cp {backup} " in n and f"git+{URL}@{OLD}" in n for n in r["notes"])


def test_a_store_migrated_right_after_the_install_still_refuses_the_rollback(store,
                                                                          cluster_home):
    """Review of #64 (follow-up): the new code is on PATH from the install on, so a session's
    `cluster` verb may migrate the store before the units start; the schema read before the
    install still sees the bump and the rollback is refused"""
    host = FakeHost()
    host.no_tick = True

    def migrate_now() -> None:  # a `cluster` verb on the new code, during the install
        with db.write(store):
            store.execute("UPDATE meta SET value = ? WHERE key = 'schema_version'",
                          (str(schema.SCHEMA_VERSION + 1),))

    host.on[f"install {NEW}"] = once(migrate_now)
    r = run(host, cluster_home)
    assert not r["ok"] and r["failed"]["step"] == "verify"
    assert r["rolled_back"] is False and r["rollback"]["refused"] == "schema_moved"
    assert host.commit == NEW and host.all_up()
    # the copy the go-back-by-hand steps restore is the pre-install store, not the migrated one
    copy = sqlite3.connect(r["rollback"]["backup"])
    try:
        held = int(copy.execute(
            "SELECT value FROM meta WHERE key = 'schema_version'").fetchone()[0])
    finally:
        copy.close()
    assert held == schema.SCHEMA_VERSION, (
        f"backup holds schema {held}, the pre-install store was {schema.SCHEMA_VERSION}")


def test_a_failed_verify_without_a_schema_bump_still_rolls_back_and_keeps_a_copy(
        store, cluster_home):
    host = FakeHost()
    host.no_tick = True
    r = run(host, cluster_home)
    assert r["rolled_back"] and r["rollback"] == {"ok": True, "to": OLD}
    assert host.commit == OLD
    assert Path(r["backup"]).is_file()


def test_upgrade_polls_doctor_without_vendors_and_falls_back_on_an_older_commit(
        store, cluster_home):
    """Review of #64: a poll forks no vendor CLI; a commit from before `--no-vendors` is
    asked again without it, so a rollback to it still verifies"""
    host = FakeHost()
    host.no_flag.add(OLD)
    host.fail_install.add(NEW)
    r = run(host, cluster_home)
    assert r["rollback"] == {"ok": True, "to": OLD}
    doctors = [c for c in host.calls if c[1:2] == ["doctor"]]
    assert doctors[0] == ["/opt/bin/cluster", "doctor", "--json", "--no-vendors"]
    assert ["/opt/bin/cluster", "doctor", "--json"] in doctors


def test_an_order_newly_held_after_the_start_is_rolled_back(store, cluster_home):
    host = FakeHost()
    real_run = host.run

    def run_(argv, timeout=None):
        out = real_run(argv, timeout)
        if list(argv)[:3] == ["systemctl", "--user", "start"] and argv[-1] == SUP and (
                host.commit == NEW):  # the new supervisor holds an order at once
            with db.write(store):
                o2 = store.execute("SELECT * FROM orders WHERE order_id = 'o-2'").fetchone()
                ca.pause_order(store, o2, "guard_unsafe", db.now())
        return out

    host.run = run_  # type: ignore[method-assign]
    r = run(host, cluster_home)
    assert not r["ok"] and r["failed"]["step"] == "verify" and "o-2" in r["failed"]["detail"]
    assert r["rolled_back"] and host.commit == OLD


# -- a stop asked for is the upgrade's to finish: the unit comes back


def test_a_supervisor_slower_than_the_stop_timeout_is_stopped_and_upgraded(store,
                                                                         cluster_home):
    host = FakeHost()
    host.linger[SUP] = 600  # SIGTERM takes 10 minutes; `systemctl stop` ends it
    r = run(host, cluster_home)
    assert r["ok"], r
    assert ["systemctl", "--user", "stop", SUP] in host.calls
    assert "stop_escalated" in [s["step"] for s in r["steps"]]
    assert host.commit == NEW and host.all_up() and host.runs[SUP] == NEW


def test_a_supervisor_that_exits_after_every_timeout_is_still_started_back(store,
                                                                         cluster_home):
    """The review's case: the stop gives up, the old process exits 0 later on its own (no
    Restart=on-failure for an exit 0): the upgrade waits for that exit and starts the unit"""
    host = FakeHost()
    host.linger[SUP] = 400  # past stop_timeout_s (240) and the wait after `stop` (30)
    host.unstoppable.add(SUP)
    r = run(host, cluster_home)
    assert not r["ok"] and r["failed"]["step"] == "stop" and not host.ran("uv")
    assert r["down"] == [] and not r["rolled_back"]
    assert host.t >= 1_000_000.0 + 400
    assert host.all_up() and host.commit == OLD
    assert host.ran("systemctl", "--user", "start")[-2:] == [
        ["systemctl", "--user", "start", SUP], ["systemctl", "--user", "start", CLI]]


def test_a_unit_that_never_exits_is_named_down_with_its_command(store, cluster_home):
    host = FakeHost()
    host.linger[SUP] = float("inf")
    host.unstoppable.add(SUP)
    r = run(host, cluster_home)
    assert not r["ok"] and r["error"] == "upgrade_failed"
    assert r["down"] == [{"unit": SUP, "why": f"{SUP}: its old process will not exit",
                          "command": f"systemctl --user start {SUP}"}]
    assert any(n.startswith(f"UNIT DOWN: {SUP}") and f"systemctl --user start {SUP}" in n
               for n in r["notes"])
    assert host.up(CLI) and not host.ran("uv")


def test_a_slow_new_supervisor_in_a_rollback_is_waited_for_and_started(store, cluster_home):
    host = FakeHost()
    host.no_tick = True  # the new supervisor never ticks: rolled back
    def slow_new_one() -> None:  # the new supervisor takes 400 s to stop
        if host.commit == NEW:
            host.linger[SUP] = 400

    host.on[f"kill {CLI}"] = slow_new_one
    host.unstoppable.add(SUP)
    r = run(host, cluster_home)
    assert not r["ok"] and r["failed"]["step"] == "verify"
    assert r["rolled_back"] and host.commit == OLD and host.all_up()
    assert host.runs[SUP] == OLD and r["down"] == []


# -- an upgrade cut short anywhere leaves a working install, both units running


def test_interrupted_while_waiting_for_a_stop_installs_nothing_and_starts_both(store,
                                                                             cluster_home):
    host = FakeHost()
    host.linger[SUP] = 50
    host.on[f"kill {SUP}"] = interrupt(signal.SIGINT)
    r = run(host, cluster_home)
    assert not r["ok"] and r["interrupted"] == "SIGINT" and not r["rolled_back"]
    assert not host.ran("uv") and host.all_up() and host.commit == OLD
    assert host.runs[SUP] == OLD and host.t >= 1_000_000.0 + 50  # waited for its exit


def test_interrupted_during_the_install_rolls_back_and_starts_both(store, cluster_home):
    host = FakeHost()
    host.on[f"install {NEW}"] = interrupt(signal.SIGHUP)
    r = run(host, cluster_home)
    assert r["interrupted"] == "SIGHUP" and r["rolled_back"] and r["rollback"]["ok"]
    assert host.commit == OLD and host.all_up() and r["down"] == []
    assert [c[-1] for c in host.ran("uv")] == [f"git+{URL}@{NEW}", f"git+{URL}@{OLD}"]


def test_interrupted_while_verifying_the_install_rolls_back(store, cluster_home):
    host = FakeHost()
    def checking_the_install() -> None:
        if host.commit == NEW and not host.up(SUP):
            del host.on["doctor"]
            raise upgrade.Interrupted(signal.SIGTERM)

    host.on["doctor"] = checking_the_install
    r = run(host, cluster_home)
    assert r["interrupted"] == "SIGTERM" and r["rolled_back"]
    assert host.commit == OLD and host.all_up()


def test_interrupted_while_starting_keeps_the_verified_install_and_starts_both(
        store, cluster_home):
    host = FakeHost()
    host.on[f"start {CLI}"] = interrupt()
    r = run(host, cluster_home)
    assert r["interrupted"] == "SIGTERM" and not r["rolled_back"]
    assert host.commit == NEW and host.all_up() and host.runs[CLI] == NEW


def test_a_real_signal_in_the_window_is_caught_and_ignored_during_recovery(store,
                                                                         cluster_home):
    host = FakeHost()
    host.on[f"install {NEW}"] = once(lambda: os.kill(os.getpid(), signal.SIGTERM))
    host.on[f"install {OLD}"] = once(lambda: os.kill(os.getpid(), signal.SIGINT))
    r = run(host, cluster_home)
    assert r["interrupted"] == "SIGTERM" and r["rollback"] == {"ok": True, "to": OLD}
    assert host.commit == OLD and host.all_up()
    assert signal.getsignal(signal.SIGTERM) == signal.SIG_DFL or callable(
        signal.getsignal(signal.SIGTERM))  # handlers restored


def test_an_unexpected_error_in_the_window_recovers_too(store, cluster_home):
    host = FakeHost()

    def boom() -> None:
        raise RuntimeError("disk full")

    host.on[f"install {NEW}"] = once(boom)
    r = run(host, cluster_home)
    assert r["failed"] == {"step": "internal", "detail": "RuntimeError: disk full"}
    assert r["rolled_back"] and host.commit == OLD and host.all_up()


def test_a_failed_rollback_install_leaves_the_units_down_and_says_how(store, cluster_home):
    host = FakeHost()
    host.fail_install |= {NEW, OLD}
    r = run(host, cluster_home)
    assert not r["ok"] and r["rollback"]["ok"] is False
    assert not host.up(SUP) and not host.up(CLI)  # never started on a broken install
    assert [d["unit"] for d in r["down"]] == [SUP, CLI]
    assert all(d["command"].startswith(f"uv tool install --force git+{URL}@{OLD} && ")
               for d in r["down"])


# -- one at a time


def test_a_second_upgrade_is_refused_and_a_dead_ones_lock_is_taken_over(store, cluster_home):
    held = upgrade.acquire_lock(cluster_home)
    try:
        with pytest.raises(upgrade.Locked) as e:
            run(FakeHost(), cluster_home)
        assert e.value.error == "upgrade_running" and str(os.getpid()) in str(e.value.fields)
    finally:
        held.close()
    (cluster_home / upgrade.LOCK_NAME).write_text("999999\n")  # left by a dead upgrade
    host = FakeHost()
    assert run(host, cluster_home)["ok"] and host.commit == NEW


def test_the_verb_reports_a_running_upgrade(store, cluster_home, monkeypatch, capsys):
    monkeypatch.setattr(upgrade, "SystemRunner", lambda: FakeHost())
    monkeypatch.setattr(upgrade, "installed", lambda: ("0.1.0", OLD))
    monkeypatch.setattr(upgrade, "source_url", lambda: URL)
    monkeypatch.setattr(upgrade, "resolve_cluster_bin", lambda _g: "/opt/bin/cluster")
    held = upgrade.acquire_lock(cluster_home)
    try:
        assert main(["upgrade", "--json"]) != 0
    finally:
        held.close()
    assert json.loads(capsys.readouterr().out)["error"] == "upgrade_running"


# -- the target installed, older processes still running


def test_an_installed_target_restarts_only_what_runs_an_older_commit(store, cluster_home):
    host = FakeHost(commit=NEW)
    host.runs[SUP] = OLD  # installed by hand, the supervisor never restarted
    r = run(host, cluster_home, to=NEW[:10])
    assert r["ok"], r
    assert host.side_effects() == [
        ["systemctl", "--user", "kill", "--kill-whom=main", "--signal=SIGTERM", SUP],
        ["systemctl", "--user", "start", SUP]]
    assert host.runs[SUP] == NEW and host.all_up() and not host.ran("uv")


def test_a_restarted_service_still_on_old_code_fails_but_a_hand_run_one_does_not(
        store, cluster_home):
    host = FakeHost()
    host.keeps_old.add(SUP)  # a unit that runs some other `cluster` than the installed one
    r = run(host, cluster_home)
    assert not r["ok"] and r["failed"]["step"] == "verify" and SUP in r["failed"]["detail"]
    assert r["rolled_back"] and host.all_up()


# -- the verb


def test_the_verb_refuses_bad_arguments(capsys):
    assert main(["upgrade", "--wait-quiet", "-1", "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["error"] == "bad_args"
    assert main(["upgrade", "--bogus", "--json"]) == 2


def test_the_verb_runs_with_the_system_runner_replaced(store, cluster_home, monkeypatch,
                                                       capsys):
    host = FakeHost()
    monkeypatch.setattr(upgrade, "SystemRunner", lambda: host)
    monkeypatch.setattr(upgrade, "installed", lambda: ("0.1.0", OLD))
    monkeypatch.setattr(upgrade, "source_url", lambda: URL)
    monkeypatch.setattr(upgrade, "resolve_cluster_bin", lambda _g: "/opt/bin/cluster")
    assert main(["upgrade", "--dry-run", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] and out["to"] == NEW and host.side_effects() == []
    assert main(["upgrade", "--dry-run"]) == 0
    assert "would run: uv tool install" in capsys.readouterr().out


# -- doctor: long-running processes on old code


def test_doctor_lists_live_processes_and_flags_one_on_old_code(cluster_home, monkeypatch):
    monkeypatch.setattr(doctor, "installed", lambda: ("0.1.0", NEW))
    procs.record("supervisor", pid=101, version=("0.1.0", NEW))
    procs.record("ui", pid=102, version=("0.1.0", OLD))
    procs.record("client", pid=103, version=("0.1.0", OLD))
    monkeypatch.setattr(procs, "alive", lambda pid, _started=None: pid != 103)  # client gone
    out = doctor.doctor()
    assert [(p["kind"], p["pid"], p["stale"]) for p in out["processes"]] == [
        ("supervisor", 101, False), ("ui", 102, True)]
    assert [p for p in out["problems"] if "restart it" in p] == [
        f"ui (pid 102) runs {OLD[:12]}, installed is {NEW[:12]}: restart it"]
    assert "STALE" in doctor.render(out)


def test_a_process_record_lives_as_long_as_its_process(cluster_home, monkeypatch):
    monkeypatch.setattr(procs, "alive", lambda pid, _started=None: pid == os.getpid())
    procs.record("client", pid=999_999, version=("0.1.0", OLD))  # a dead one left behind
    with procs.running("client") as path:
        assert path is not None and path.exists()
        assert [p["pid"] for p in procs.listed()] == [os.getpid()]
        assert len(procs.listed(live_only=False)) == 1  # the dead record was removed
    assert procs.listed(live_only=False) == []


@pytest.mark.skipif(not Path("/proc/self/stat").exists(), reason="needs /proc")
def test_a_process_is_its_pid_and_its_start_time(cluster_home):
    me = os.getpid()
    ticks = procs.start_ticks(me)
    assert ticks is not None and procs.alive(me, ticks) and procs.alive(me)
    assert not procs.alive(me, ticks + 1)  # the pid, reused by another process
    assert not procs.alive(2 ** 22 + 12345)  # no such pid
    procs.record("ui", version=("0.1.0", OLD))
    rec = json.loads(next(procs.run_dir().glob(f"ui-{me}.json")).read_text())
    assert rec["start_ticks"] == ticks
    sleeper = subprocess.Popen(["sleep", "30"])
    try:
        procs.record("client", pid=sleeper.pid, version=("0.1.0", OLD))
        path = next(procs.run_dir().glob(f"client-{sleeper.pid}.json"))
        rec = json.loads(path.read_text())
        rec["start_ticks"] += 1  # as if the recorded process died and the pid was reused
        path.write_text(json.dumps(rec))
        assert [p["kind"] for p in procs.listed()] == ["ui"]
    finally:
        sleeper.kill()
        sleeper.wait()


def test_versions_compare_by_commit_then_version():
    assert procs.stale({"commit": OLD, "version": "1"}, "1", NEW)
    assert not procs.stale({"commit": NEW, "version": "0"}, "1", NEW)
    assert procs.stale({"commit": None, "version": "1"}, "1", NEW)
    assert procs.stale({"commit": None, "version": "1"}, "2", None)
    assert not procs.stale({"commit": None, "version": "2"}, "2", None)


TAG_OBJECT = "e" * 40


@pytest.mark.parametrize(("out", "sha"), [
    (f"{NEW}\trefs/heads/main\n", NEW),
    (f"{NEW}\trefs/tags/v0.2.0\n", NEW),  # a lightweight tag names the commit
    # an annotated tag's own line names the tag object; its peeled line names the commit
    (f"{TAG_OBJECT}\trefs/tags/v0.2.0\n{NEW}\trefs/tags/v0.2.0^{{}}\n", NEW),
    (f"{OLD}\trefs/heads/v0.2.0\n{TAG_OBJECT}\trefs/tags/v0.2.0\n"
     f"{NEW}\trefs/tags/v0.2.0^{{}}\n", OLD),  # a branch first, as before
    ("", None),
    ("garbage\n", None),
])
def test_ls_remote_commit_peels_an_annotated_tag(out, sha):
    assert upgrade.ls_remote_commit(out) == sha
