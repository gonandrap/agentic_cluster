"""Tests for `cluster.services`: fake systemd/launchd managers, live process scan, and
multi-home discovery."""

from __future__ import annotations

import hashlib
import plistlib
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from cluster import registry, services, units


def _write_plist(path: Path, payload: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as fh:
        plistlib.dump(payload, fh)
    return path


def _file_digest(path: Path) -> tuple[bytes, int]:
    return hashlib.sha256(path.read_bytes()).digest(), path.stat().st_mtime_ns


class FakeSystemd:
    """In-memory fake `systemctl --user` runner implementing `services.Runner`."""

    def __init__(self, active: dict[str, bool] | None = None) -> None:
        self.t = 1000.0
        self.active = dict(active or {})
        self.pids: dict[str, int] = {u: 100 + i for i, u in enumerate(self.active)}
        self.linger: dict[str, float] = {}
        self.exits_at: dict[str, float] = {}
        self.unstoppable: set[str] = set()
        self.fail_start: set[str] = set()
        self.calls: list[list[str]] = []

    def now(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += seconds

    def _is_up(self, unit: str) -> bool:
        if unit in self.exits_at and self.t >= self.exits_at[unit]:
            del self.exits_at[unit]
            self.active[unit] = False
        return self.active.get(unit, False)

    def run(self, argv: Sequence[str], timeout: float | None = None) -> tuple[int, str, str]:
        cmd = list(argv)
        self.calls.append(cmd)
        assert cmd[:2] == ["systemctl", "--user"], cmd
        verb, unit = cmd[2], cmd[-1]
        if verb == "is-active":
            up = self._is_up(unit)
            return (0 if up else 3), ("active\n" if up else "inactive\n"), ""
        if verb == "show":
            assert cmd[3:6] == ["-p", "MainPID", "--value"]
            return 0, f"{self.pids.get(unit, 0) if self._is_up(unit) else 0}\n", ""
        if verb == "kill":
            assert "--kill-whom=main" in cmd and "--signal=SIGTERM" in cmd
            if unit in self.linger:
                self.exits_at.setdefault(unit, self.t + self.linger[unit])
            else:
                self.active[unit] = False
            return 0, "", ""
        if verb == "stop":
            if unit not in self.unstoppable:
                self.active[unit] = False
                self.exits_at.pop(unit, None)
            return 0, "", ""
        if verb in ("start", "restart"):
            if unit in self.fail_start:
                return 1, "", f"Job for {unit} failed"
            self.exits_at.pop(unit, None)
            self.active[unit] = True
            self.pids[unit] = self.pids.get(unit, 100) + 10
            return 0, "", ""
        raise AssertionError(f"unexpected systemctl call: {cmd}")


class FakeLaunchd:
    """In-memory fake `launchctl` runner for `gui/<uid>` implementing `services.Runner`."""

    def __init__(self, uid: int = 501) -> None:
        self.uid = uid
        self.domain = f"gui/{uid}"
        self.t = 1000.0
        #: label -> {"running": bool, "pid": int | None, "path": str | None}
        self.loaded: dict[str, dict[str, Any]] = {}
        self.bootout_delay: dict[str, float] = {}
        self.unloads_at: dict[str, float] = {}
        self.bootstrap_starts_running: set[str] = set()
        self.fail_bootstrap: set[str] = set()
        self.fail_kickstart: set[str] = set()
        self.next_pid = 4000
        self.calls: list[list[str]] = []

    def now(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += seconds

    def add_loaded(self, label: str, *, running: bool = True, pid: int | None = 4001,
                   path: str | None = None) -> None:
        self.loaded[label] = {"running": running, "pid": pid if running else None, "path": path}

    def _refresh(self, label: str) -> None:
        if label in self.unloads_at and self.t >= self.unloads_at[label]:
            del self.unloads_at[label]
            self.loaded.pop(label, None)

    def run(self, argv: Sequence[str], timeout: float | None = None) -> tuple[int, str, str]:
        cmd = list(argv)
        self.calls.append(cmd)
        assert cmd[0] == "launchctl", cmd
        verb = cmd[1]
        if verb == "print":
            target = cmd[2]
            assert target.startswith(self.domain + "/")
            label = target.removeprefix(self.domain + "/")
            self._refresh(label)
            info = self.loaded.get(label)
            if info is None:
                return (
                    113,
                    "",
                    f'Could not find service "{label}" in domain for user gui: {self.uid}',
                )
            lines = [f"{target} = {{"]
            if info.get("path"):
                lines.append(f"    path = {info['path']}")
            lines.append(f"    state = {'running' if info['running'] else 'not running'}")
            if info.get("pid") is not None:
                lines.append(f"    pid = {info['pid']}")
            lines.append("}")
            return 0, "\n".join(lines) + "\n", ""

        if verb == "bootout":
            target = cmd[2]
            assert target.startswith(self.domain + "/")
            label = target.removeprefix(self.domain + "/")
            self._refresh(label)
            if label not in self.loaded:
                return 3, "", "No such process"
            if label in self.bootout_delay:
                self.unloads_at[label] = self.t + self.bootout_delay[label]
            else:
                self.loaded.pop(label, None)
            return 0, "", ""

        if verb == "bootstrap":
            assert cmd[2] == self.domain
            plist_path = Path(cmd[3])
            with open(plist_path, "rb") as fh:
                data = plistlib.load(fh)
            label = str(data["Label"])
            if label in self.fail_bootstrap:
                return 5, "", "Bootstrap failed: 5: Input/output error"
            runs = label in self.bootstrap_starts_running
            self.next_pid += 1
            self.loaded[label] = {
                "running": runs,
                "pid": self.next_pid if runs else None,
                "path": str(plist_path),
            }
            return 0, "", ""

        if verb == "kickstart":
            kill_flag = cmd[2] == "-k"
            target = cmd[3] if kill_flag else cmd[2]
            assert target.startswith(self.domain + "/")
            label = target.removeprefix(self.domain + "/")
            self._refresh(label)
            if label not in self.loaded:
                return 113, "", "Could not find service"
            if label in self.fail_kickstart:
                return 1, "", "kickstart failed"
            self.next_pid += 1
            self.loaded[label]["running"] = True
            self.loaded[label]["pid"] = self.next_pid
            return 0, "", ""

        raise AssertionError(f"unexpected launchctl call: {cmd}")


# -- SystemdManager tests


def test_systemd_manager_lifecycle_graceful_and_escalated():
    fake = FakeSystemd({units.SUPERVISOR: True, "jarvis-cluster-node": True})
    mgr = services.SystemdManager(fake)
    sup = services.ServiceSpec("supervisor", units.SUPERVISOR, "systemd")
    wrapper = services.ServiceSpec(
        "supervisor", "jarvis-cluster-node", "systemd", owned=False, installer="jarvis")

    assert mgr.is_active(sup) is True
    assert mgr.main_pid(sup) == 100

    # Graceful stop
    escalated = mgr.stop(sup, timeout_s=10.0)
    assert escalated is False
    assert mgr.is_active(sup) is False
    assert mgr.main_pid(sup) is None

    # Start and restart
    mgr.start(sup)
    assert mgr.is_active(sup) is True
    pid_after_start = mgr.main_pid(sup)
    assert pid_after_start is not None and pid_after_start > 100
    mgr.restart(sup)
    assert mgr.main_pid(sup) == pid_after_start + 10

    # Wrapper unit lingering past SIGTERM escalates to `systemctl --user stop`
    fake.linger["jarvis-cluster-node"] = 999.0
    assert mgr.stop(wrapper, timeout_s=5.0) is True
    assert ["systemctl", "--user", "stop", "jarvis-cluster-node"] in fake.calls
    assert mgr.is_active(wrapper) is False
    mgr.start(wrapper)
    assert mgr.is_active(wrapper) is True


def test_systemd_manager_accepts_plain_callable_runner():
    seen: list[list[str]] = []

    def run_fn(argv: Sequence[str], timeout: float | None = None) -> tuple[int, str, str]:
        seen.append(list(argv))
        if argv[2] == "is-active":
            return 0, "active\n", ""
        if argv[2] == "show":
            return 0, "777\n", ""
        return 0, "", ""

    mgr = services.SystemdManager(run_fn)
    spec = services.ServiceSpec("ui", units.UI, "systemd")
    assert mgr.is_active(spec) is True
    assert mgr.main_pid(spec) == 777
    assert seen[0] == ["systemctl", "--user", "is-active", units.UI]


def test_systemd_manager_unstoppable_raises_service_error():
    fake = FakeSystemd({units.SUPERVISOR: True})
    fake.linger[units.SUPERVISOR] = float("inf")
    fake.unstoppable.add(units.SUPERVISOR)
    mgr = services.SystemdManager(fake)
    spec = services.ServiceSpec("supervisor", units.SUPERVISOR, "systemd")
    with pytest.raises(services.ServiceError) as exc:
        mgr.stop(spec, timeout_s=2.0, after_escalate_s=2.0)
    assert exc.value.action == "stop" and units.SUPERVISOR in exc.value.detail


# -- LaunchdManager tests


def test_launchd_manager_bootout_bootstrap_kickstart_and_plist_untouched(tmp_path):
    agents = tmp_path / "LaunchAgents"
    plist = _write_plist(agents / "com.jarvis.cluster-node-supervisor.plist", {
        "Label": "com.jarvis.cluster-node-supervisor",
        "ProgramArguments": ["/Users/u/.local/bin/jarvis", "cluster-node", "supervisor"],
        "KeepAlive": True,
    })
    before = _file_digest(plist)

    fake = FakeLaunchd(uid=501)
    fake.add_loaded("com.jarvis.cluster-node-supervisor", running=True, pid=4001, path=str(plist))
    mgr = services.LaunchdManager(fake, uid=501, launch_agents_dir=agents)
    spec = services.ServiceSpec(
        kind="supervisor",
        name="com.jarvis.cluster-node-supervisor",
        manager="launchd",
        plist=str(plist),
        owned=False,
        installer="jarvis",
    )

    assert mgr.is_active(spec) is True
    assert mgr.main_pid(spec) == 4001

    # stop uses bootout (stops & unloads so KeepAlive cannot respawn) and waits until unloaded
    fake.bootout_delay[spec.name] = 3.0
    mgr.stop(spec, timeout_s=10.0)
    assert ["launchctl", "bootout", "gui/501/com.jarvis.cluster-node-supervisor"] in fake.calls
    assert mgr.is_loaded(spec) is False
    assert mgr.is_active(spec) is False
    assert mgr.main_pid(spec) is None

    # start runs bootstrap, then kickstart because fake bootstrap leaves it loaded/not running
    mgr.start(spec)
    assert ["launchctl", "bootstrap", "gui/501", str(plist)] in fake.calls
    assert ["launchctl", "kickstart", "gui/501/com.jarvis.cluster-node-supervisor"] in fake.calls
    assert mgr.is_active(spec) is True
    pid_started = mgr.main_pid(spec)
    assert pid_started is not None and pid_started != 4001

    # restart when loaded uses `kickstart -k`
    mgr.restart(spec)
    assert ["launchctl", "kickstart", "-k", "gui/501/com.jarvis.cluster-node-supervisor"] in (
        fake.calls)
    assert mgr.main_pid(spec) != pid_started

    # Wrapper plist must NEVER be modified or re-rendered
    assert _file_digest(plist) == before


def test_launchd_manager_restart_when_unloaded_bootstraps_and_resolve_plist_fallbacks(tmp_path):
    agents = tmp_path / "LaunchAgents"
    plist = _write_plist(agents / "custom-name.plist", {
        "Label": "com.cluster.ui",
        "ProgramArguments": ["/opt/bin/cluster", "ui"],
    })
    before = _file_digest(plist)

    fake = FakeLaunchd(uid=502)
    fake.bootstrap_starts_running.add("com.cluster.ui")
    mgr = services.LaunchdManager(fake, uid=502, launch_agents_dir=agents)
    # spec.plist is None: must resolve via scanning launch_agents_dir
    spec = services.ServiceSpec("ui", "com.cluster.ui", "launchd", plist=None)

    assert mgr.resolve_plist(spec) == str(plist.parent.resolve() / plist.name)
    assert mgr.is_active(spec) is False

    # restart on unloaded service falls back to start() -> bootstrap
    mgr.restart(spec)
    assert mgr.is_active(spec) is True
    assert any(c[:3] == ["launchctl", "bootstrap", "gui/502"] for c in fake.calls)
    # Did not need kickstart because bootstrap already started it running
    assert not any(c[1] == "kickstart" for c in fake.calls)

    # resolve_plist parses `path = ...` from `launchctl print` even without launch_agents_dir
    mgr_no_dir = services.LaunchdManager(fake, uid=502, launch_agents_dir=tmp_path / "empty")
    assert mgr_no_dir.resolve_plist(spec) == str(plist.parent.resolve() / plist.name)
    assert _file_digest(plist) == before


def test_launchd_manager_start_refuses_without_readable_plist(tmp_path):
    fake = FakeLaunchd(uid=501)
    mgr = services.LaunchdManager(fake, uid=501, launch_agents_dir=tmp_path / "empty")
    spec = services.ServiceSpec(
        "supervisor", "com.jarvis.missing", "launchd",
        plist=str(tmp_path / "deleted.plist"), owned=False, installer="jarvis")
    with pytest.raises(services.ServiceError) as exc:
        mgr.start(spec)
    assert exc.value.action == "start" and "no readable LaunchAgent plist" in exc.value.detail
    assert not any(c[1] == "bootstrap" for c in fake.calls)


# -- Live process discovery: fake /proc and fake ps


def _make_proc(
    proc_root: Path,
    pid: int,
    argv: list[str],
    *,
    env: dict[str, str] | None = None,
    cgroup: str | None = None,
    exe: Path | None = None,
    ppid: int = 1,
) -> None:
    d = proc_root / str(pid)
    d.mkdir(parents=True)
    (d / "cmdline").write_bytes(b"\0".join(a.encode() for a in argv) + b"\0")
    if env is not None:
        raw_env = b"\0".join(f"{k}={v}".encode() for k, v in env.items()) + b"\0"
        (d / "environ").write_bytes(raw_env)
    if cgroup is not None:
        (d / "cgroup").write_text(cgroup)
    if exe is not None:
        (d / "exe").symlink_to(exe)
    (d / "stat").write_text(f"{pid} (python3) S {ppid} 1 1 0 -1 0 0 0 0 0 0 0 0 0 0 1 0 100\n")


def test_scan_live_cluster_processes_via_fake_proc(tmp_path):
    proc_root = tmp_path / "proc"
    proc_root.mkdir()
    h1 = tmp_path / "home1"
    h2 = tmp_path / "home2"
    bin_path = "/opt/bin/cluster"
    py_exe = tmp_path / "python3.12"
    py_exe.write_text("")

    _make_proc(proc_root, 101, [str(py_exe), bin_path, "supervisor", "run"],
               env={"CLUSTER_HOME": str(h1), "HOME": str(tmp_path)},
               cgroup="0::/user.slice/user-1000.slice/user@1000.service/cluster-supervisor.service\n",
               exe=py_exe, ppid=1)
    _make_proc(proc_root, 102, [bin_path, "client", "run"],
               env={"CLUSTER_HOME": str(h1)},
               cgroup="0::/user.slice/cluster-client.service\n", ppid=1)
    _make_proc(proc_root, 103, [bin_path, "ui", "--port", "8790"],
               env={"HOME": str(tmp_path / "u")}, ppid=50)
    _make_proc(proc_root, 104,
               [bin_path, "agy-holder", str(h2 / "agy" / "k-12345678" / "s-abcdef01")],
               env={}, ppid=101)
    _make_proc(proc_root, 105,
               [bin_path, "codex-holder", str(h2 / "codex" / "k-12345678" / "s-abcdef02")],
               env={"CLUSTER_HOME": str(h2)}, ppid=101)
    # Ignored processes: one-shot, unit printer, doctor, unrelated command
    _make_proc(proc_root, 200, [bin_path, "supervisor", "run", "--once"],
               env={"CLUSTER_HOME": str(h1)})
    _make_proc(proc_root, 201, [bin_path, "ui", "unit"], env={"CLUSTER_HOME": str(h1)})
    _make_proc(proc_root, 202, [bin_path, "doctor", "--json"], env={"CLUSTER_HOME": str(h1)})
    _make_proc(proc_root, 203, ["/usr/bin/grep", "cluster", "supervisor", "run"], env={})

    found = services.scan_live_cluster_processes(proc_root=proc_root)
    by_pid = {p.pid: p for p in found}
    assert set(by_pid) == {101, 102, 103, 104, 105}
    assert by_pid[101].kind == "supervisor" and by_pid[101].home == str(h1.resolve())
    assert by_pid[101].binary == bin_path and by_pid[101].cgroup_unit == "cluster-supervisor"
    assert by_pid[102].kind == "client" and by_pid[102].cgroup_unit == "cluster-client"
    assert by_pid[103].kind == "ui"
    assert by_pid[103].home == str((tmp_path / "u" / ".cluster").resolve())
    assert by_pid[104].kind == "agy-holder" and by_pid[104].home == str(h2.resolve())
    assert by_pid[105].kind == "codex-holder" and by_pid[105].home == str(h2.resolve())


def test_scan_live_cluster_processes_via_fake_ps(tmp_path):
    h1 = tmp_path / "owner-home"
    h2 = tmp_path / "relay home"  # space in path!
    ps_output = "\n".join([
        f"  512     1 /opt/venv/bin/python /Users/u/.local/bin/cluster supervisor run"
        f" PATH=/usr/bin:/bin CLUSTER_HOME={h1} XPC_SERVICE_NAME=com.cluster.supervisor",
        f"  612     1 /Users/u/.local/bin/cluster supervisor run"
        f" CLUSTER_HOME={h2} XPC_SERVICE_NAME=com.jarvis.cluster-node-supervisor",
        f"  712   512 /Users/u/.local/bin/cluster agy-holder {h1}/agy/k-12345678/s-11111111"
        f" HOME=/Users/u CLUSTER_HOME={h1}",
        f"  812   512 /Users/u/.local/bin/cluster codex-holder {h1}/codex/k-12345678/s-22222222"
        f" CLUSTER_HOME={h1}",
        f"  912     1 /Users/u/.local/bin/cluster ui --host=127.0.0.1 --port 8790"
        f" HOME={tmp_path / 'user'} XPC_SERVICE_NAME=0",
        "  999     1 /usr/sbin/syslogd",
        f" 1000   512 /Users/u/.local/bin/cluster client run --once CLUSTER_HOME={h1}",
    ]) + "\n"

    seen_argv: list[list[str]] = []

    def fake_ps(argv: Sequence[str], timeout: float | None = None) -> tuple[int, str, str]:
        seen_argv.append(list(argv))
        return 0, ps_output, ""

    found = services.scan_live_cluster_processes(ps_runner=fake_ps)
    assert seen_argv == [["ps", "eww", "-ax", "-o", "pid=,ppid=,command="]]
    by_pid = {p.pid: p for p in found}
    assert set(by_pid) == {512, 612, 712, 812, 912}
    assert by_pid[512].kind == "supervisor" and by_pid[512].home == str(h1.resolve())
    assert by_pid[512].xpc_service == "com.cluster.supervisor"
    assert by_pid[612].kind == "supervisor" and by_pid[612].home == str(h2.resolve())
    assert by_pid[612].xpc_service == "com.jarvis.cluster-node-supervisor"
    assert by_pid[712].kind == "agy-holder" and by_pid[812].kind == "codex-holder"
    assert by_pid[912].kind == "ui" and by_pid[912].xpc_service is None
    assert by_pid[912].home == str((tmp_path / "user" / ".cluster").resolve())


# -- discover_homes tests


def test_discover_homes_combines_registry_live_procs_and_filters_by_binary(tmp_path):
    reg_file = tmp_path / "homes.json"
    agents = tmp_path / "LaunchAgents"

    # Real symlink binary: `~/.local/bin/cluster -> versions/v1/bin/cluster`
    target_bin = tmp_path / "versions" / "v1" / "bin" / "cluster"
    target_bin.parent.mkdir(parents=True)
    target_bin.write_text("#!/bin/sh\n")
    target_bin.chmod(0o755)
    link_bin = tmp_path / "bin" / "cluster"
    link_bin.parent.mkdir()
    link_bin.symlink_to(target_bin)

    other_bin = tmp_path / "other" / "bin" / "cluster"
    other_bin.parent.mkdir(parents=True)
    other_bin.write_text("#!/bin/sh\n")
    other_bin.chmod(0o755)

    primary = tmp_path / "owner-home"
    relay = tmp_path / "jarvis-relay-home"
    unregistered = tmp_path / "unregistered-home"
    unrelated = tmp_path / "other-install-home"
    for h in (primary, relay, unregistered, unrelated):
        h.mkdir()

    owner_plist = _write_plist(agents / "com.cluster.supervisor.plist", {
        "Label": "com.cluster.supervisor",
        "ProgramArguments": [str(link_bin), "supervisor", "run"],
    })
    relay_plist = _write_plist(agents / "com.jarvis.cluster-node-supervisor.plist", {
        "Label": "com.jarvis.cluster-node-supervisor",
        "ProgramArguments": ["/opt/bin/jarvis", "cluster-node", "supervisor"],
    })
    unreg_plist = _write_plist(agents / "com.cluster.extra.plist", {
        "Label": "com.cluster.extra",
        "ProgramArguments": [str(target_bin), "supervisor", "run"],
    })

    # Register primary (via symlink path), relay (via resolved realpath!), and unrelated (other bin)
    registry.register_service(
        "supervisor", primary, binary=str(link_bin), registry_path=reg_file,
        env={"XPC_SERVICE_NAME": "com.cluster.supervisor"}, launch_agents_dir=agents)
    registry.register_service(
        "supervisor", relay, binary=str(target_bin), registry_path=reg_file,
        env={"XPC_SERVICE_NAME": "com.jarvis.cluster-node-supervisor"}, launch_agents_dir=agents)
    registry.register_service(
        "supervisor", unrelated, binary=str(other_bin), registry_path=reg_file,
        env={}, cgroup_text="0::/user.slice/cluster-supervisor.service\n")

    ps_output = "\n".join([
        f" 101 1 {link_bin} supervisor run CLUSTER_HOME={primary}"
        " XPC_SERVICE_NAME=com.cluster.supervisor",
        f" 102 1 {target_bin} supervisor run CLUSTER_HOME={relay}"
        " XPC_SERVICE_NAME=com.jarvis.cluster-node-supervisor",
        f" 103 1 {target_bin} supervisor run CLUSTER_HOME={unregistered}"
        " XPC_SERVICE_NAME=com.cluster.extra",
        f" 104 1 {other_bin} supervisor run CLUSTER_HOME={unrelated}"
        " XPC_SERVICE_NAME=com.other.sup",
    ]) + "\n"

    found = services.discover_homes(
        str(link_bin), primary,
        registry_path=reg_file,
        ps_runner=lambda _argv, _t=None: (0, ps_output, ""),
        launch_agents_dir=agents,
    )

    assert [d.home for d in found] == [primary.resolve(), relay.resolve(), unregistered.resolve()]
    by_home = {d.home: d for d in found}

    # Primary home is first and upgradeable
    p = by_home[primary.resolve()]
    assert p.primary is True and p.registered is True and p.upgradeable is True
    assert p.services["supervisor"].plist == str(owner_plist.parent.resolve() / owner_plist.name)

    # Relay home matched via realpath, wrapper owned=False, upgradeable
    r = by_home[relay.resolve()]
    assert r.primary is False and r.registered is True and r.upgradeable is True
    assert r.installer == "jarvis" and r.services["supervisor"].owned is False
    assert r.services["supervisor"].plist == str(relay_plist.parent.resolve() / relay_plist.name)

    # Unregistered live home is caught and its LaunchAgent plist discovered
    u = by_home[unregistered.resolve()]
    assert u.registered is False and u.upgradeable is True
    assert u.services["supervisor"].name == "com.cluster.extra"
    assert u.services["supervisor"].plist == str(unreg_plist.parent.resolve() / unreg_plist.name)

    # Unrelated home running a different binary is excluded
    assert unrelated.resolve() not in by_home


def test_discover_homes_flags_unupgradeable_homes_with_clear_reasons(tmp_path):
    reg_file = tmp_path / "homes.json"
    agents = tmp_path / "LaunchAgents"
    agents.mkdir()
    cluster_bin = "/opt/bin/cluster"

    primary = tmp_path / "primary"
    no_plist_home = tmp_path / "launchd-no-plist"
    unmanaged_home = tmp_path / "hand-run-supervisor"
    hand_ui_home = tmp_path / "hand-run-ui-only"
    for h in (primary, no_plist_home, unmanaged_home, hand_ui_home):
        h.mkdir()

    # Register `no_plist_home` pointing to a deleted plist
    registry.register_service(
        "supervisor", no_plist_home, binary=cluster_bin, registry_path=reg_file,
        detected=registry.DetectedService(
            kind="supervisor", manager="launchd",
            name="com.jarvis.missing-plist", plist=str(tmp_path / "gone.plist"),
            installer="jarvis", owned=False))

    ps_output = "\n".join([
        f" 201 1 {cluster_bin} supervisor run CLUSTER_HOME={no_plist_home}"
        " XPC_SERVICE_NAME=com.jarvis.missing-plist",
        f" 202 1 {cluster_bin} supervisor run CLUSTER_HOME={unmanaged_home} XPC_SERVICE_NAME=0",
        f" 203 1 {cluster_bin} ui --port 8791 CLUSTER_HOME={hand_ui_home} XPC_SERVICE_NAME=0",
    ]) + "\n"

    found = services.discover_homes(
        cluster_bin, primary,
        registry_path=reg_file,
        ps_runner=lambda _argv, _t=None: (0, ps_output, ""),
        launch_agents_dir=agents,
    )
    by_home = {d.home: d for d in found}

    # Live launchd service with missing plist -> blocked
    np = by_home[no_plist_home.resolve()]
    assert np.upgradeable is False
    assert any("no readable LaunchAgent plist" in b and "com.jarvis.missing-plist" in b
               for b in np.blockers)

    # Live supervisor with no known service manager/unit -> blocked
    um = by_home[unmanaged_home.resolve()]
    assert um.registered is False and um.upgradeable is False
    assert any("no known service manager or unit/label" in b and "pid 202" in b
               for b in um.blockers)

    # Hand-run `cluster ui` alone is NOT a blocker (reported as a note by upgrade, never fatal)
    ui = by_home[hand_ui_home.resolve()]
    assert ui.upgradeable is True and ui.blockers == []


def test_discover_homes_via_fake_proc_catches_unregistered_linux_wrapper(tmp_path):
    reg_file = tmp_path / "homes.json"
    proc_root = tmp_path / "proc"
    proc_root.mkdir()
    cluster_bin = "/opt/bin/cluster"
    primary = tmp_path / "primary"
    relay = tmp_path / "relay"
    primary.mkdir()
    relay.mkdir()

    _make_proc(proc_root, 301, [cluster_bin, "supervisor", "run"],
               env={"CLUSTER_HOME": str(primary)},
               cgroup="0::/user.slice/cluster-supervisor.service\n")
    _make_proc(proc_root, 302, [cluster_bin, "supervisor", "run"],
               env={"CLUSTER_HOME": str(relay)},
               cgroup="0::/user.slice/jarvis-cluster-node.service\n")

    found = services.discover_homes(
        cluster_bin, primary, registry_path=reg_file, proc_root=proc_root)
    assert len(found) == 2
    by_home = {d.home: d for d in found}
    r = by_home[relay.resolve()]
    assert r.registered is False and r.upgradeable is True
    assert r.manager == "systemd" and r.installer == "jarvis"
    assert r.services["supervisor"] == services.ServiceSpec(
        kind="supervisor", name="jarvis-cluster-node", manager="systemd",
        plist=None, owned=False, installer="jarvis")
