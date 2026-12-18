"""Tests for `cluster.registry`, `units.own_systemd_unit`, and startup registration wiring."""

from __future__ import annotations

import json
import os
import plistlib
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from cluster import db, registry, supervisor, thin_client, units
from cluster.adapter import Runtime
from cluster.thin_client import config as client_config
from cluster.ui import server as ui_server


def _write_plist(path: Path, payload: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as fh:
        plistlib.dump(payload, fh)
    return path


# -- units.own_systemd_unit


def test_own_systemd_unit_detects_standard_and_wrapper_services():
    base = "0::/user.slice/user-1000.slice/user@1000.service/app.slice/"
    assert units.own_systemd_unit(base + "cluster-supervisor.service\n") == "cluster-supervisor"
    assert units.own_systemd_unit(base + "cluster-client.service\n") == "cluster-client"
    assert units.own_systemd_unit(base + "jarvis-cluster-node.service\n") == "jarvis-cluster-node"
    assert units.own_systemd_unit(
        "0::/system.slice/my-wrapper@relay.service\n") == "my-wrapper@relay"
    # Sub-cgroup under a service still resolves to the enclosing service.
    assert units.own_systemd_unit(
        base + "jarvis-cluster-node.service/worker\n") == "jarvis-cluster-node"
    # Scopes and bare user@<uid>.service are NOT service units.
    assert units.own_systemd_unit(base + "cluster-claude-ab12cd34.scope\n") is None
    assert units.own_systemd_unit(base + "app-ghostty-surface-transient-1.scope\n") is None
    assert units.own_systemd_unit("0::/user.slice/user-1000.slice/user@1000.service\n") is None
    assert units.own_systemd_unit("0::/\n") is None
    assert units.own_systemd_unit("") is None
    # Existing `own_unit` stays restricted to standard cluster units.
    assert units.own_unit(base + "jarvis-cluster-node.service\n") is None
    assert units.own_unit(base + "cluster-supervisor.service\n") == units.SUPERVISOR


def test_own_systemd_unit_handles_cgroup_v1_lines():
    v1 = (
        "12:memory:/user.slice/user-1000.slice/user@1000.service\n"
        "1:name=systemd:/user.slice/user-1000.slice/user@1000.service/jarvis-relay.service\n"
    )
    assert units.own_systemd_unit(v1) == "jarvis-relay"


# -- registry path resolution


def test_registry_path_resolution_order(tmp_path):
    explicit = tmp_path / "explicit.json"
    assert registry.registry_path(explicit) == explicit

    env_override = {"CLUSTER_REGISTRY": str(tmp_path / "env.json"),
                    "XDG_CONFIG_HOME": str(tmp_path / "xdg"),
                    "HOME": str(tmp_path / "home")}
    assert registry.registry_path(env=env_override) == tmp_path / "env.json"

    xdg_env = {"XDG_CONFIG_HOME": str(tmp_path / "xdg"), "HOME": str(tmp_path / "home")}
    assert registry.registry_path(env=xdg_env) == tmp_path / "xdg" / "cluster" / "homes.json"

    # Relative XDG_CONFIG_HOME is ignored per XDG spec; falls back to $HOME/.config.
    rel_xdg_env = {"XDG_CONFIG_HOME": "relative/xdg", "HOME": str(tmp_path / "home")}
    assert registry.registry_path(env=rel_xdg_env) == (
        tmp_path / "home" / ".config" / "cluster" / "homes.json")

    home_only = {"HOME": str(tmp_path / "home")}
    assert registry.registry_path(env=home_only) == (
        tmp_path / "home" / ".config" / "cluster" / "homes.json")


# -- service auto-detection


def test_detect_service_linux_standard_and_wrapper_units():
    base = "0::/user.slice/user-1000.slice/user@1000.service/app.slice/"
    std = registry.detect_service("supervisor", env={},
                                  cgroup_text=base + "cluster-supervisor.service\n")
    assert std == registry.DetectedService(
        kind="supervisor", manager="systemd", name="cluster-supervisor",
        plist=None, installer="cluster", owned=True)

    jarvis = registry.detect_service("supervisor", env={},
                                     cgroup_text=base + "jarvis-cluster-node.service\n")
    assert jarvis == registry.DetectedService(
        kind="supervisor", manager="systemd", name="jarvis-cluster-node",
        plist=None, installer="jarvis", owned=False)

    # Non-standard cluster-* unit infers installer from parent command when available.
    parent = registry.detect_service(
        "supervisor", env={}, cgroup_text=base + "cluster-node-relay.service\n",
        parent_cmd=["/opt/bin/python3", "-m", "jarvis.relay", "run"])
    assert parent.manager == "systemd"
    assert parent.name == "cluster-node-relay"
    assert parent.owned is False
    assert parent.installer == "jarvis"

    # Process inside a scope is unmanaged.
    unmanaged = registry.detect_service(
        "ui", env={}, cgroup_text=base + "session-3.scope\n")
    assert unmanaged.manager == "none" and unmanaged.name is None


def test_detect_service_macos_launchd_direct_and_wrapper(tmp_path):
    agents = tmp_path / "Library" / "LaunchAgents"
    # Direct cluster-owned LaunchAgent
    direct_plist = _write_plist(agents / "com.cluster.supervisor.plist", {
        "Label": "com.cluster.supervisor",
        "ProgramArguments": ["/Users/u/.local/bin/cluster", "supervisor", "run"],
    })
    det = registry.detect_service(
        "supervisor",
        env={"XPC_SERVICE_NAME": "com.cluster.supervisor"},
        launch_agents_dir=agents,
    )
    assert det.manager == "launchd"
    assert det.name == "com.cluster.supervisor"
    assert det.plist == str(direct_plist.parent.resolve() / direct_plist.name)
    assert det.owned is True
    assert det.installer == "cluster"

    # Jarvis wrapper LaunchAgent (filename intentionally different from label to verify scan)
    jarvis_plist = _write_plist(agents / "relay-node.plist", {
        "Label": "com.jarvis.cluster-node-supervisor",
        "ProgramArguments": ["/Users/u/.local/bin/jarvis", "cluster-node", "supervisor"],
    })
    jdet = registry.detect_service(
        "supervisor",
        env={"XPC_SERVICE_NAME": "com.jarvis.cluster-node-supervisor"},
        launch_agents_dir=agents,
    )
    assert jdet.manager == "launchd"
    assert jdet.name == "com.jarvis.cluster-node-supervisor"
    assert jdet.plist == str(jarvis_plist.parent.resolve() / jarvis_plist.name)
    assert jdet.owned is False
    assert jdet.installer == "jarvis"

    # Jarvis label even when plist directly invokes cluster
    _write_plist(agents / "com.jarvis.cluster-direct.plist", {
        "Label": "com.jarvis.cluster-direct",
        "ProgramArguments": ["/Users/u/.local/bin/cluster", "supervisor", "run"],
    })
    jdirect = registry.detect_service(
        "supervisor",
        env={"XPC_SERVICE_NAME": "com.jarvis.cluster-direct"},
        launch_agents_dir=agents,
    )
    assert jdirect.owned is False and jdirect.installer == "jarvis"

    # Generic cluster label whose ProgramArguments actually runs a wrapper
    _write_plist(agents / "com.cluster.wrapped.plist", {
        "Label": "com.cluster.wrapped",
        "ProgramArguments": ["/bin/sh", "-c", "exec /opt/bin/jarvis wrap-supervisor"],
    })
    wrapped = registry.detect_service(
        "supervisor",
        env={"XPC_SERVICE_NAME": "com.cluster.wrapped"},
        launch_agents_dir=agents,
    )
    assert wrapped.owned is False and wrapped.installer == "jarvis"


@pytest.mark.parametrize("xpc", ["", "0", "application.com.apple.Terminal.12345"])
def test_detect_service_ignores_non_agent_xpc_values(xpc, tmp_path):
    det = registry.detect_service(
        "supervisor", env={"XPC_SERVICE_NAME": xpc}, cgroup_text="",
        launch_agents_dir=tmp_path)
    assert det.manager == "none" and det.name is None


# -- registry read/write, locking, pruning, error handling


def test_register_load_unregister_and_prune(tmp_path):
    reg_file = tmp_path / "cfg" / "homes.json"
    h1 = tmp_path / "owner-home"
    h2 = tmp_path / "relay-home"
    h1.mkdir()
    h2.mkdir()
    agents = tmp_path / "LaunchAgents"
    jplist = _write_plist(agents / "com.jarvis.cluster-node-supervisor.plist", {
        "Label": "com.jarvis.cluster-node-supervisor",
        "ProgramArguments": ["/opt/bin/jarvis", "cluster-node"],
    })

    # Register supervisor under launchd wrapper, then hand-run ui on same home
    e1 = registry.register_service(
        "supervisor", h2, binary="/opt/bin/cluster", registry_path=reg_file,
        pid=2001, env={"XPC_SERVICE_NAME": "com.jarvis.cluster-node-supervisor"},
        launch_agents_dir=agents, now=100.0)
    assert e1 is not None
    assert e1["manager"] == "launchd" and e1["installer"] == "jarvis"

    e2 = registry.register_service(
        "ui", h2, binary="/opt/bin/cluster", registry_path=reg_file,
        pid=2002, env={}, cgroup_text="", now=105.0)
    assert e2 is not None
    # Hand-run UI must NOT clobber the home's launchd/jarvis manager/installer.
    assert e2["manager"] == "launchd" and e2["installer"] == "jarvis"
    assert set(e2["services"]) == {"supervisor", "ui"}
    assert e2["services"]["supervisor"]["plist"] == str(jplist.parent.resolve() / jplist.name)
    assert e2["services"]["supervisor"]["owned"] is False
    assert e2["services"]["ui"]["manager"] == "none"

    # Register owner home under systemd
    registry.register_service(
        "supervisor", h1, binary="/opt/bin/cluster", registry_path=reg_file,
        pid=1001, env={}, cgroup_text="0::/user.slice/cluster-supervisor.service\n", now=110.0)

    loaded = registry.load_registry(registry_path=reg_file)
    assert set(loaded) == {str(h1.resolve()), str(h2.resolve())}
    assert loaded[str(h1.resolve())]["manager"] == "systemd"
    assert loaded[str(h1.resolve())]["services"]["supervisor"]["owned"] is True

    # Prune drops missing homes and keeps existing ones
    h1.rmdir()
    pruned = registry.prune_registry(registry_path=reg_file)
    assert pruned == [str(h1.resolve())]
    assert list(registry.load_registry(registry_path=reg_file)) == [str(h2.resolve())]

    # Unregister removes remaining home
    assert registry.unregister_home(h2, registry_path=reg_file) is True
    assert registry.unregister_home(h2, registry_path=reg_file) is False
    assert registry.load_registry(registry_path=reg_file) == {}


def test_register_service_concurrent_writes_never_clobber(tmp_path):
    reg_file = tmp_path / "homes.json"
    homes = [tmp_path / f"home-{i}" for i in range(6)]
    for h in homes:
        h.mkdir()
    pairs = [(h, kind) for h in homes for kind in registry.KINDS]

    def worker(item: tuple[int, tuple[Path, str]]) -> None:
        idx, (h, kind) = item
        registry.register_service(
            kind, h, binary="/opt/bin/cluster", registry_path=reg_file,
            pid=5000 + idx, env={},
            cgroup_text=f"0::/user.slice/cluster-{kind}.service\n",
        )

    # 18 concurrent registrations covering all 6 homes x 3 service kinds
    with ThreadPoolExecutor(max_workers=9) as pool:
        list(pool.map(worker, enumerate(pairs)))

    loaded = registry.load_registry(registry_path=reg_file)
    assert len(loaded) == len(homes)
    for h in homes:
        entry = loaded[str(h.resolve())]
        assert set(entry["services"]) == set(registry.KINDS)


def test_register_service_swallows_oserror_and_load_handles_corrupt_json(tmp_path):
    # Unwritable path (parent is a regular file) must never raise on register_service
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("file")
    bad_reg = blocker / "homes.json"
    assert registry.register_service(
        "supervisor", tmp_path, binary="/opt/bin/cluster", registry_path=bad_reg,
        env={}, cgroup_text="") is None

    # Corrupt JSON returns empty dict on load and is recovered cleanly on next write
    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{not valid json")
    assert registry.load_registry(registry_path=corrupt) == {}
    assert registry.register_service(
        "supervisor", tmp_path, binary="/opt/bin/cluster", registry_path=corrupt,
        env={}, cgroup_text="") is not None
    assert str(tmp_path.resolve()) in registry.load_registry(registry_path=corrupt)


# -- startup wiring


def test_supervisor_loop_registers_before_db_connect_and_skips_once(
        cluster_home, tmp_path, monkeypatch):
    reg_file = Path(os.environ["CLUSTER_REGISTRY"])
    fake_bin = tmp_path / "cluster"
    fake_bin.write_text("#!/bin/sh\nexit 0\n")
    fake_bin.chmod(0o755)

    cfg = supervisor.Config(
        interval=0.01,
        threaded_queue=False,
        rt=Runtime(home=cluster_home, cluster_bin=str(fake_bin)),
    )

    # once=True (supervisor tick) must NOT pollute the registry
    loop_once = supervisor.Loop(cfg)
    monkeypatch.setattr(loop_once.sup, "ensure_selftest", lambda: None)
    monkeypatch.setattr(loop_once.sup, "tick", lambda _conn: supervisor.TickResult(now=0.0))
    loop_once.run(once=True)
    assert registry.load_registry(registry_path=reg_file) == {}

    # once=False registers right after lock acquisition, even if db.connect() fails
    def fail_connect() -> sqlite3.Connection:
        raise sqlite3.OperationalError("store broken")

    monkeypatch.setattr(db, "connect", fail_connect)
    loop_fail = supervisor.Loop(cfg)
    monkeypatch.setattr(loop_fail.sup, "ensure_selftest", lambda: None)
    with pytest.raises(sqlite3.OperationalError, match="store broken"):
        loop_fail.run(once=False)

    loaded = registry.load_registry(registry_path=reg_file)
    entry = loaded[str(cluster_home.resolve())]
    assert entry["binary"] == str(fake_bin)
    assert "supervisor" in entry["services"]
    assert entry["services"]["supervisor"]["pid"] == os.getpid()


def test_thin_client_run_loop_registers_client_and_skips_once(cluster_home, monkeypatch):
    reg_file = Path(os.environ["CLUSTER_REGISTRY"])
    cfg = client_config.Config()

    class DummyClient:
        def tick(self) -> None:
            return None

        def run(self, should_stop: Any) -> str | None:
            return None

        def halt(self, reason: str) -> None:
            return None

    monkeypatch.setattr(thin_client, "build", lambda *_a, **_k: DummyClient())

    # --once does not register
    assert thin_client.run_loop(cfg, once=True)["ok"] is True
    assert registry.load_registry(registry_path=reg_file) == {}

    # normal loop registers "client"
    assert thin_client.run_loop(cfg, once=False)["ok"] is True
    loaded = registry.load_registry(registry_path=reg_file)
    assert "client" in loaded[str(cluster_home.resolve())]["services"]


def test_ui_main_registers_ui_on_startup(cluster_home, monkeypatch):
    reg_file = Path(os.environ["CLUSTER_REGISTRY"])
    server = ui_server.make_server("127.0.0.1", 0, cluster_home)

    def stop_immediately() -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(server, "serve_forever", stop_immediately)
    monkeypatch.setattr(ui_server, "make_server", lambda *_a, **_k: server)

    # Run on a worker thread or main thread; main() handles both cleanly.
    t = threading.Thread(target=lambda: ui_server.main("ui", ["--port", "0", "--json"]))
    t.start()
    t.join(timeout=10)
    assert not t.is_alive()

    loaded = registry.load_registry(registry_path=reg_file)
    assert "ui" in loaded[str(cluster_home.resolve())]["services"]
    # Verify on-disk format has version + homes
    raw = json.loads(reg_file.read_text(encoding="utf-8"))
    assert raw["version"] == registry.SCHEMA_VERSION
    assert str(cluster_home.resolve()) in raw["homes"]
