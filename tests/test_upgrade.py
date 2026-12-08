"""`cluster upgrade` on a fake host (every `systemctl`, `uv`, `git ls-remote` and `cluster
doctor` call goes to `FakeHost`; nothing real runs), and doctor's long-running processes"""

import json
import os
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import pytest
import rows

from cluster import commands_apply as ca
from cluster import db, doctor, procs, schema, units, upgrade
from cluster.cli import main

OLD = "a" * 40
NEW = "b" * 40
URL = "https://example.invalid/acme/cluster"
SUP, CLI, UI = units.SUPERVISOR, units.CLIENT, units.UI


class FakeHost:
    """systemd user units, `uv tool install` and the installed `cluster doctor`, in memory"""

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

    def sleep(self, seconds: float) -> None:
        self.t += seconds

    def now(self) -> float:
        return self.t

    def run(self, argv: Sequence[str], timeout: float | None = None) -> tuple[int, str, str]:
        argv = list(argv)
        self.calls.append(argv)
        if argv[0] == "systemctl":
            assert argv[1] == "--user"
            verb, unit = argv[2], argv[-1]
            if verb == "is-active":
                up = self.units.get(unit, False)
                return (0 if up else 3), ("active\n" if up else "inactive\n"), ""
            if verb == "kill":
                assert "--kill-whom=main" in argv and "--signal=SIGTERM" in argv
                self.units[unit] = False
                if f"kill {unit}" in self.on:
                    self.on[f"kill {unit}"]()
                return 0, "", ""
            if verb in ("start", "restart"):
                if unit in self.fail_start:
                    return 1, "", f"Job for {unit} failed"
                self.units[unit] = True
                if unit == SUP and not self.no_tick:
                    self.tick_at = self.t + 1
                return 0, "", ""
            raise AssertionError(argv)
        if argv[0] == "uv":
            assert argv[:4] == ["uv", "tool", "install", "--force"]
            spec = argv[4]
            assert spec.startswith(f"git+{URL}@")
            sha = spec.rsplit("@", 1)[1]
            if sha in self.fail_install:
                return 1, "", "resolution failed"
            self.commit = sha
            return 0, "", ""
        if argv[0] == "git":
            assert argv[1:3] == ["ls-remote", URL]
            return 0, f"{NEW}\trefs/heads/main\n", ""
        if argv[1:] == ["doctor", "--json"]:
            procs_ = []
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


def run(host: FakeHost, cluster_home: Path, **opts: Any) -> dict[str, Any]:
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
        "recorded", "quiet", "stopped", "stopped", "installed", "version", "started",
        "started", "verified"]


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
    assert r["plan"] == [
        f"systemctl --user kill --kill-whom=main --signal=SIGTERM {CLI}",
        f"systemctl --user kill --kill-whom=main --signal=SIGTERM {SUP}",
        f"uv tool install --force git+{URL}@{NEW}",
        f"systemctl --user start {SUP}", f"systemctl --user start {CLI}"]
    assert [b["session_id"] for b in r["busy"]] == ["s-w"]


def test_an_installed_target_is_nothing_to_do(store, cluster_home):
    host = FakeHost(commit=NEW)
    r = run(host, cluster_home, to=NEW[:10])
    assert r["ok"] and host.side_effects() == [] and "installed already" in r["notes"][0]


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
    r = run(host, cluster_home)
    assert r["ok"], r
    assert len(slept) >= 3 and host.commit == NEW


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
    r = run(host, cluster_home)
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


def test_a_supervisor_that_will_not_stop_is_started_back_and_nothing_installed(
        store, cluster_home):
    host = FakeHost()
    host.on[f"kill {SUP}"] = lambda: host.units.__setitem__(SUP, True)  # ignores SIGTERM
    r = run(host, cluster_home)
    assert not r["ok"] and r["failed"]["step"] == "stop" and not host.ran("uv")
    assert host.units[CLI] and host.units[SUP]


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
    monkeypatch.setattr(procs, "alive", lambda pid: pid != 103)  # the client is gone
    out = doctor.doctor()
    assert [(p["kind"], p["pid"], p["stale"]) for p in out["processes"]] == [
        ("supervisor", 101, False), ("ui", 102, True)]
    assert [p for p in out["problems"] if "restart it" in p] == [
        f"ui (pid 102) runs {OLD[:12]}, installed is {NEW[:12]}: restart it"]
    assert "STALE" in doctor.render(out)


def test_a_process_record_lives_as_long_as_its_process(cluster_home, monkeypatch):
    monkeypatch.setattr(procs, "alive", lambda pid: pid == os.getpid())
    procs.record("client", pid=999_999, version=("0.1.0", OLD))  # a dead one left behind
    with procs.running("client") as path:
        assert path is not None and path.exists()
        assert [p["pid"] for p in procs.listed()] == [os.getpid()]
        assert len(procs.listed(live_only=False)) == 1  # the dead record was removed
    assert procs.listed(live_only=False) == []


def test_alive_checks_the_command_line(cluster_home):
    assert not procs.alive(2 ** 22 + 12345)  # no such pid
    assert procs.alive(os.getpid()) == (
        b"cluster" in Path(f"/proc/{os.getpid()}/cmdline").read_bytes()
        if Path("/proc").is_dir() else True)


def test_versions_compare_by_commit_then_version():
    assert procs.stale({"commit": OLD, "version": "1"}, "1", NEW)
    assert not procs.stale({"commit": NEW, "version": "0"}, "1", NEW)
    assert procs.stale({"commit": None, "version": "1"}, "1", NEW)
    assert procs.stale({"commit": None, "version": "1"}, "2", None)
    assert not procs.stale({"commit": None, "version": "2"}, "2", None)
