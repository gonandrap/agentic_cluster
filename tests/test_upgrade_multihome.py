"""Comprehensive tests for multi-home `cluster upgrade` (issue #147):

1. Fake launchd host with two homes sharing one symlinked binary upgraded in one command.
2. Real agy holder started before upgrade, stopped gracefully during upgrade, resumed as
   interrupted by the supervisor afterwards (without spending respawns), and Stop hook succeeds.
3. Vendor self-tests (agy returning status='failed'/'pending' with exit 0, codex failing,
   passing agy + --subcluster + codex): failure rolls back ALL homes atomically.
4. Wrapper service (`com.jarvis.cluster-node-supervisor`, `owned=False`): controlled via
   bootout/bootstrap on upgrade and `kickstart -k` on restart-only, plist untouched (bytes+mtime).
5. Unupgradeable home (missing plist, unmanaged live supervisor, locked home, schema raise)
   refuses ENTIRE upgrade before stopping ANY service or holder on ANY home.
6. Verification failures (newly stalled order, stale holder remaining, holder refusing to stop,
   multi-home schema bump rollback restore vs refusal) trigger full rollback across all homes.
7. Hand-started UI (not a service) is clearly reported in per-home output without breaking
   the upgrade.
"""

from __future__ import annotations

import hashlib
import json
import os
import plistlib
import sqlite3
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import pytest
import rows
from supfix import SupWorld, make
from test_agy_supervisor import AgyWorld
from test_upgrade import NEW, OLD, URL, FakeHost, fake_tool_dir

from cluster import db, holders, registry, schema, sessions, upgrade
from cluster.cli import main
from cluster.vendors import agy

UID = 501


def _write_plist(path: Path, payload: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as fh:
        plistlib.dump(payload, fh)
    return path


def _file_fingerprint(path: Path) -> tuple[bytes, int]:
    return hashlib.sha256(path.read_bytes()).digest(), path.stat().st_mtime_ns


def _init_store(home_dir: Path, order_ids: Sequence[str] = ("o-1",)) -> Path:
    home_dir.mkdir(parents=True, exist_ok=True)
    db_file = home_dir / "cluster.db"
    conn = db.connect(db_file)
    try:
        for oid in order_ids:
            rows.order(conn, oid, "running")
    finally:
        conn.close()
    return db_file


def _make_linked_binary(tmp_path: Path, primary_home: Path, commit: str = OLD) -> tuple[Path, Path]:
    """Create a real staged version dir for `commit` and a symlink `cluster_bin` pointing to it."""
    old_dir = primary_home / upgrade.VERSIONS_NAME / commit
    fake_tool_dir(old_dir / "tools", old_dir / "bin", commit)
    entry = old_dir / "tools" / upgrade.TOOL_NAME / "bin" / "cluster"
    link = tmp_path / "bin" / "cluster"
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(entry)
    return link, entry


class FakeLaunchdHost:
    """In-memory multi-home fake macOS launchd host implementing `upgrade.Runner`.

    Handles `launchctl`, `git ls-remote`, staged `env UV_TOOL_DIR=... uv tool install`,
    target schema checks (`.../bin/python -I -c ...`), per-home `cluster doctor --json`,
    and per-home vendor self-tests (`python -I -m cluster.vendors.{agy,codex}_selftest`).
    """

    def __init__(self, link: Path, *, uid: int = UID, commit: str = OLD) -> None:
        self.link = link
        self.uid = uid
        self.domain = f"gui/{uid}"
        self.t = 1_000_000.0
        self.commit = commit
        self.next_pid = 4000
        self.calls: list[list[str]] = []
        #: label -> {"home": str, "kind": str, "running": bool, "pid": int | None,
        #:           "path": str, "commit": str}
        self.services: dict[str, dict[str, Any]] = {}
        #: home_str -> float | None
        self.ticks: dict[str, float | None] = {}
        self.no_tick_homes: set[str] = set()
        #: home_str -> list of vendor dicts returned by `doctor --json` (with vendors)
        self.vendors_by_home: dict[str, list[dict[str, Any]]] = {}
        #: home_str -> list of extra process dicts returned by `doctor`
        self.extra_procs_by_home: dict[str, list[dict[str, Any]]] = {}
        #: home_str -> list of stall dicts returned by `doctor` (before/after keyed by commit)
        self.stalls_by_home_commit: dict[tuple[str, str], list[dict[str, Any]]] = {}
        #: (home_str, vendor, subcluster) -> (rc, payload_dict)
        self.selftest_results: dict[tuple[str, str, bool], tuple[int, dict[str, Any]]] = {}
        #: list of (home_str, vendor, subcluster, services_running_snapshot)
        self.selftest_calls: list[tuple[str, str, bool, list[str]]] = []
        #: home_str -> commit to bump schema on when its supervisor starts on NEW
        self.bump_schema_on_start: set[str] = set()
        self.target_schema: int | None = schema.SCHEMA_VERSION
        self.bootstrap_starts_running = True
        self.on: dict[str, Callable[[], None]] = {}

    def now(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += seconds

    def _current_commit(self) -> str:
        if self.link.is_symlink() or self.link.is_file():
            out = subprocess.run([str(self.link)], capture_output=True, text=True)
            c = out.stdout.strip()
            if c:
                self.commit = c
        return self.commit

    def add_service(
        self,
        home_dir: Path,
        kind: str,
        label: str,
        plist: Path,
        *,
        running: bool = True,
        commit: str | None = None,
    ) -> int:
        hstr = str(home_dir.resolve())
        self.next_pid += 1
        pid = self.next_pid
        self.services[label] = {
            "home": hstr,
            "kind": kind,
            "loaded": True,
            "running": running,
            "pid": pid if running else None,
            "path": str(plist),
            "commit": commit or self.commit,
        }
        self.ticks.setdefault(hstr, self.t - 5.0)
        return pid

    def running_labels(self) -> list[str]:
        return sorted(lbl for lbl, info in self.services.items() if info.get("running"))

    def _strip_env(self, argv: list[str]) -> tuple[dict[str, str], list[str]]:
        env_map: dict[str, str] = {}
        i = 0
        if argv and argv[0] == "env":
            i = 1
            while i < len(argv) and "=" in argv[i] and not argv[i].startswith("/"):
                k, _, v = argv[i].partition("=")
                env_map[k] = v
                i += 1
        return env_map, argv[i:]

    def _bump_store(self, home_str: str) -> None:
        conn = sqlite3.connect(Path(home_str) / "cluster.db")
        try:
            conn.execute("UPDATE meta SET value = ? WHERE key = 'schema_version'",
                         (str(schema.SCHEMA_VERSION + 1),))
            conn.commit()
        finally:
            conn.close()

    def run(self, argv: Sequence[str], timeout: float | None = None) -> tuple[int, str, str]:
        cmd = list(argv)
        self.calls.append(cmd)
        cur_commit = self._current_commit()
        env_map, rest = self._strip_env(cmd)

        # 1. Staged uv tool install
        if env_map.get("UV_TOOL_DIR") and rest[:4] == ["uv", "tool", "install", "--force"]:
            sha = rest[4].rsplit("@", 1)[1]
            fake_tool_dir(Path(env_map["UV_TOOL_DIR"]), Path(env_map["UV_TOOL_BIN_DIR"]), sha)
            return 0, "", ""

        # 2. git ls-remote
        if rest and rest[0] == "git":
            assert rest[1:3] == ["ls-remote", URL]
            return 0, f"{NEW}\trefs/heads/main\n", ""

        # 3. target_schema check or vendor self-test
        if rest and rest[0].endswith("/bin/python"):
            if "-c" in rest and "schema.SCHEMA_VERSION" in rest[-1]:
                if self.target_schema is None:
                    return 1, "", "ModuleNotFoundError"
                return 0, f"{self.target_schema}\n", ""
            if "-m" in rest:
                mod = rest[rest.index("-m") + 1]
                hstr = str(Path(env_map["CLUSTER_HOME"]).resolve())
                if mod == "cluster.vendors.agy_selftest":
                    sub = "--subcluster" in rest
                    self.selftest_calls.append((hstr, "agy", sub, self.running_labels()))
                    rc, payload = self.selftest_results.get(
                        (hstr, "agy", sub),
                        (0, {"version": "1.5.27", "status": "passed", "detail": None}),
                    )
                    return rc, json.dumps(payload) + "\n", ""
                if mod == "cluster.vendors.codex_selftest":
                    self.selftest_calls.append((hstr, "codex", False, self.running_labels()))
                    rc, payload = self.selftest_results.get(
                        (hstr, "codex", False),
                        (0, {"version": "0.174.0", "passed": True, "detail": None}),
                    )
                    return rc, json.dumps(payload) + "\n", ""
            raise AssertionError(f"unexpected python call: {cmd}")

        # 4. launchctl
        if rest and rest[0] == "launchctl":
            verb = rest[1]
            if verb == "print":
                target = rest[2]
                assert target.startswith(self.domain + "/")
                label = target.removeprefix(self.domain + "/")
                info = self.services.get(label)
                if info is None or not info.get("loaded"):
                    return 113, "", f'Could not find service "{label}"'
                lines = [
                    f"{target} = {{",
                    f"    path = {info['path']}",
                    f"    state = {'running' if info['running'] else 'not running'}",
                ]
                if info.get("pid") is not None:
                    lines.append(f"    pid = {info['pid']}")
                lines.append("}")
                return 0, "\n".join(lines) + "\n", ""

            if verb == "bootout":
                target = rest[2]
                label = target.removeprefix(self.domain + "/")
                info = self.services.get(label)
                if info is None or not info.get("loaded"):
                    return 3, "", "No such process"
                info["loaded"] = False
                info["running"] = False
                info["pid"] = None
                return 0, "", ""

            if verb == "bootstrap":
                assert rest[2] == self.domain
                plist_path = Path(rest[3])
                with open(plist_path, "rb") as fh:
                    data = plistlib.load(fh)
                label = str(data["Label"])
                info = self.services[label]
                info["loaded"] = True
                info["path"] = str(plist_path)
                if self.bootstrap_starts_running:
                    self.next_pid += 1
                    info["running"] = True
                    info["pid"] = self.next_pid
                    info["commit"] = cur_commit
                    hstr = info["home"]
                    if info["kind"] == "supervisor":
                        if cur_commit == NEW and hstr in self.bump_schema_on_start:
                            self._bump_store(hstr)
                        if hstr not in self.no_tick_homes:
                            self.ticks[hstr] = self.t + 1.0
                return 0, "", ""

            if verb == "kickstart":
                kill_flag = rest[2] == "-k"
                target = rest[3] if kill_flag else rest[2]
                label = target.removeprefix(self.domain + "/")
                info = self.services.get(label)
                if info is None or not info.get("loaded"):
                    return 113, "", "Could not find service"
                self.next_pid += 1
                info["running"] = True
                info["pid"] = self.next_pid
                info["commit"] = cur_commit
                hstr = info["home"]
                if info["kind"] == "supervisor" and hstr not in self.no_tick_homes:
                    self.ticks[hstr] = self.t + 1.0
                return 0, "", ""

            raise AssertionError(f"unexpected launchctl call: {cmd}")

        # 5. cluster doctor --json [--no-vendors]
        if len(rest) >= 3 and rest[1:3] == ["doctor", "--json"]:
            with_vendors = "--no-vendors" not in rest[3:]
            raw_home = env_map.get("CLUSTER_HOME")
            if raw_home is not None:
                hstr = str(Path(raw_home).resolve())
            else:
                hstr = next(iter(self.ticks))
            procs_list: list[dict[str, Any]] = []
            for info in self.services.values():
                if info["home"] == hstr and info.get("running"):
                    procs_list.append({
                        "kind": info["kind"],
                        "pid": info["pid"],
                        "commit": info["commit"],
                        "version": "0.1.0",
                        "started_at": 1.0,
                        "stale": info["commit"] != cur_commit,
                    })
            for ep in self.extra_procs_by_home.get(hstr, []):
                procs_list.append({
                    **ep,
                    "stale": ep.get("commit") != cur_commit,
                })
            # Read actual store schema version so schema bump / restore tests are realistic
            db_file = Path(hstr) / "cluster.db"
            sv = upgrade.store_version(Path(hstr)) if db_file.is_file() else None
            stalls_list = self.stalls_by_home_commit.get((hstr, cur_commit), [])
            doc: dict[str, Any] = {
                "ok": True,
                "contract": 1,
                "home": hstr,
                "db_exists": db_file.is_file(),
                "version": "0.1.0",
                "commit": cur_commit,
                "schema_version": sv if sv is not None else schema.SCHEMA_VERSION,
                "schema_expected": schema.SCHEMA_VERSION,
                "indexes": {"expected": [], "missing": []},
                "supervisor": {"last_tick": self.ticks.get(hstr), "age_s": 1.0},
                "processes": procs_list,
                "stalls": stalls_list,
                "problems": [],
            }
            if with_vendors and hstr in self.vendors_by_home:
                doc["vendors"] = self.vendors_by_home[hstr]
            return 0, json.dumps(doc) + "\n", ""

        raise AssertionError(f"unexpected command: {cmd}")


def _setup_two_launchd_homes(tmp_path: Path) -> dict[str, Any]:
    """Create two LaunchAgent-managed cluster homes sharing one symlinked `cluster_bin`."""
    reg_file = tmp_path / "homes.json"
    agents = tmp_path / "LaunchAgents"
    owner_home = tmp_path / "owner-home"
    relay_home = tmp_path / "relay-home"
    _init_store(owner_home, ("o-owner",))
    _init_store(relay_home, ("o-relay",))
    link, old_entry = _make_linked_binary(tmp_path, owner_home, OLD)

    owner_sup_plist = _write_plist(agents / "com.cluster.supervisor.plist", {
        "Label": "com.cluster.supervisor",
        "ProgramArguments": [str(link), "supervisor", "run"],
        "KeepAlive": True,
    })
    owner_ui_plist = _write_plist(agents / "com.cluster.ui.plist", {
        "Label": "com.cluster.ui",
        "ProgramArguments": [str(link), "ui"],
        "KeepAlive": True,
    })
    relay_sup_plist = _write_plist(agents / "com.jarvis.cluster-node-supervisor.plist", {
        "Label": "com.jarvis.cluster-node-supervisor",
        "ProgramArguments": ["/opt/bin/jarvis", "cluster-node", "supervisor"],
        "KeepAlive": True,
    })
    relay_ui_plist = _write_plist(agents / "com.jarvis.cluster-node-ui.plist", {
        "Label": "com.jarvis.cluster-node-ui",
        "ProgramArguments": ["/opt/bin/jarvis", "cluster-node", "ui"],
        "KeepAlive": True,
    })

    for kind, hdir, lbl in (
        ("supervisor", owner_home, "com.cluster.supervisor"),
        ("ui", owner_home, "com.cluster.ui"),
        ("supervisor", relay_home, "com.jarvis.cluster-node-supervisor"),
        ("ui", relay_home, "com.jarvis.cluster-node-ui"),
    ):
        registry.register_service(
            kind, hdir, binary=str(link), registry_path=reg_file,
            env={"XPC_SERVICE_NAME": lbl}, launch_agents_dir=agents,
        )

    host = FakeLaunchdHost(link, uid=UID, commit=OLD)
    host.add_service(owner_home, "supervisor", "com.cluster.supervisor", owner_sup_plist)
    host.add_service(owner_home, "ui", "com.cluster.ui", owner_ui_plist)
    host.add_service(relay_home, "supervisor", "com.jarvis.cluster-node-supervisor",
                     relay_sup_plist)
    host.add_service(relay_home, "ui", "com.jarvis.cluster-node-ui", relay_ui_plist)

    return {
        "reg_file": reg_file,
        "agents": agents,
        "owner_home": owner_home,
        "relay_home": relay_home,
        "link": link,
        "old_entry": old_entry,
        "host": host,
        "plists": {
            "owner_sup": owner_sup_plist,
            "owner_ui": owner_ui_plist,
            "relay_sup": relay_sup_plist,
            "relay_ui": relay_ui_plist,
        },
    }


# ---------------------------------------------------------------------------
# Scenario 1: Fake launchd, two homes sharing one binary, one `cluster upgrade`
# ---------------------------------------------------------------------------


def test_multihome_launchd_two_homes_one_upgrade_call(tmp_path):
    env = _setup_two_launchd_homes(tmp_path)
    owner, relay = env["owner_home"], env["relay_home"]
    host: FakeLaunchdHost = env["host"]
    link: Path = env["link"]

    # Track live holders per home and record exact ordering relative to launchctl bootout/bootstrap
    live_holders: dict[str, list[dict[str, Any]]] = {
        str(owner.resolve()): [
            {"kind": "agy-holder", "vendor": "agy", "pid": 8101, "commit": OLD, "version": "0.1.0"}
        ],
        str(relay.resolve()): [
            {"kind": "codex-holder", "vendor": "codex", "pid": 8201, "commit": OLD,
             "version": "0.1.0"}
        ],
    }
    holder_stop_events: list[tuple[str, list[str]]] = []

    def stop_holders(root: Path, _wait: float) -> dict[str, Any]:
        hstr = str(root.resolve())
        holder_stop_events.append((hstr, host.running_labels()))
        stopped = [dict(h, method="graceful", reaped=True) for h in live_holders.get(hstr, [])]
        live_holders[hstr] = []
        return {"stopped": stopped, "remaining": []}

    def list_holders(root: Path) -> list[dict[str, Any]]:
        return list(live_holders.get(str(root.resolve()), []))

    r = upgrade.upgrade(
        upgrade.Options(poll_s=5),
        host,
        cluster_bin=str(link),
        root=owner,
        version=("0.1.0", OLD),
        url=URL,
        registry_path=env["reg_file"],
        launch_agents_dir=env["agents"],
        uid=UID,
        stop_holders=stop_holders,
        list_holders=list_holders,
    )

    assert r["ok"], r
    assert (r["from"], r["to"], r["rolled_back"]) == (OLD, NEW, False)
    assert host._current_commit() == NEW
    assert os.readlink(link).endswith(f"/{NEW}/tools/{upgrade.TOOL_NAME}/bin/cluster")

    # Both supervisors and UIs ended on the NEW commit
    for lbl in (
        "com.cluster.supervisor",
        "com.cluster.ui",
        "com.jarvis.cluster-node-supervisor",
        "com.jarvis.cluster-node-ui",
    ):
        assert host.services[lbl]["running"] is True
        assert host.services[lbl]["commit"] == NEW

    # Holders were stopped ONLY after BOTH supervisors were booted out (never running!)
    assert len(holder_stop_events) == 2
    for _hstr, running_during_stop in holder_stop_events:
        assert "com.cluster.supervisor" not in running_during_stop
        assert "com.jarvis.cluster-node-supervisor" not in running_during_stop

    # Both stores backed up and verified
    owner_key, relay_key = str(owner.resolve()), str(relay.resolve())
    assert set(r["homes"]) == {owner_key, relay_key}
    for key in (owner_key, relay_key):
        hinfo = r["homes"][key]
        assert hinfo["verified"] is True
        assert hinfo["manager"] == "launchd"
        assert hinfo["backup"] is not None and Path(hinfo["backup"]).is_file()
        assert len(hinfo["holders_stopped"]) == 1
        assert hinfo["after"]["changed"] == []

    # Per-home summary rendered cleanly
    rendered = upgrade.render(r)
    assert owner_key in rendered and relay_key in rendered
    assert "holders_stopped=1" in rendered


# ---------------------------------------------------------------------------
# Scenario 2: Real agy holder stopped during upgrade, resumed as interrupted,
#             and its Stop hook succeeds afterwards
# ---------------------------------------------------------------------------


@pytest.fixture
def agy_world(conn, cli, fake_claude, fake_agy, fake_gh, tmp_path) -> AgyWorld:
    base = make(conn, cli, fake_claude, fake_gh, tmp_path)
    world = AgyWorld(**{k: getattr(base, k) for k in SupWorld.__dataclass_fields__})
    world.fake = fake_agy
    return world


def test_real_agy_holder_stopped_during_upgrade_resumed_interrupted_and_stop_hook_succeeds(
    agy_world: AgyWorld, cluster_home: Path
):
    # 1. Start an agy order so a real agy-holder subprocess is alive and working
    agy_world.push("o-1", "--vendor", "agy")
    agy_world.until(lambda: agy_world.order()["state"] == "running"
                    and agy_world.sessions_of("lead") != [])
    lead_id = agy_world.lead()["session_id"]
    d = agy_world.dir(lead_id)
    assert agy.alive(d)
    # Run one allowed tool call so PostToolUse moves the live session into `working`
    res = agy_world.fake.tool(agy_world.conv(lead_id), "run_command", {"CommandLine": "true"})
    assert not res["blocked"] and res["asked"], res
    agy_world.until(lambda: agy_world.session(lead_id)["state"] == "working")
    pre_holders = holders.list_live_holders(cluster_home)
    assert len(pre_holders) == 1 and pre_holders[0]["kind"] == "agy-holder"
    old_holder_pid = pre_holders[0]["pid"]
    assert agy_world.session(lead_id)["respawns"] == 0
    assert agy_world.session(lead_id)["state"] == "working"

    # 2. Run `cluster upgrade` using real `holders.stop_home_holders` (default!)
    host = FakeHost()
    host.home = cluster_home
    r = upgrade.upgrade(
        upgrade.Options(poll_s=5),
        host,
        cluster_bin="/opt/bin/cluster",
        root=cluster_home,
        version=("0.1.0", OLD),
        url=URL,
    )
    assert r["ok"], r
    hinfo = r["homes"][str(cluster_home.resolve())]
    assert len(hinfo["holders_stopped"]) == 1
    assert hinfo["holders_stopped"][0]["kind"] == "agy-holder"
    assert hinfo["holders_stopped"][0]["pid"] == old_holder_pid
    assert hinfo["holders_stopped"][0]["method"] == "graceful"
    assert not agy.alive(d)
    assert holders.list_live_holders(cluster_home) == []

    # 3. Restarted supervisor reconciles the working session -> resumes it as interrupted
    #    on a fresh holder without spending respawns
    resumed_decision = sessions.reconcile_one(
        agy_world.conn,
        lead_id,
        agy.VENDOR.roster(dict(os.environ)),
        pidless_since={},
        blocked_since={},
        restart_window=0.0,
    )
    assert resumed_decision.action == "resumed", resumed_decision
    assert resumed_decision.reason == "interrupted"
    assert agy_world.session(lead_id)["respawns"] == 0
    assert agy.alive(d)
    new_holders = holders.list_live_holders(cluster_home)
    assert len(new_holders) == 1 and new_holders[0]["pid"] != old_holder_pid

    # Verify the resumed holder received the interrupted continue prompt
    prompts = [
        c["params"]["prompt"][0]["text"]
        for c in agy_world.fake.calls("session/prompt")
        if c["params"]["sessionId"] == agy_world.conv(lead_id)
    ]
    assert any(sessions.INTERRUPTED in p for p in prompts), prompts

    # 4. End the resumed turn -> its Stop hook succeeds (`last_hook_at` moves, state -> idle)
    agy_world.end_turn(lead_id)
    assert agy_world.session(lead_id)["state"] == "idle"
    assert agy_world.session(lead_id)["last_hook_at"] is not None


# ---------------------------------------------------------------------------
# Scenario 3: Vendor self-tests before supervisors start; failure rolls back ALL homes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("agy_status", ["failed", "pending"])
def test_agy_selftest_failure_exit_0_rolls_back_all_homes(tmp_path, agy_status):
    """`agy_selftest` exits 0 even on failure or pending/inconclusive; upgrade MUST parse JSON
    strictly, require status=='passed', and roll back ALL homes."""
    env = _setup_two_launchd_homes(tmp_path)
    owner, relay = env["owner_home"], env["relay_home"]
    host: FakeLaunchdHost = env["host"]
    link: Path = env["link"]
    owner_key, relay_key = str(owner.resolve()), str(relay.resolve())

    # Both homes have agy installed with missing verdict for the new guard hash
    for key in (owner_key, relay_key):
        host.vendors_by_home[key] = [{
            "name": "agy", "available": True, "found": True, "cli": "agy",
            "path": "/usr/local/bin/agy", "version": "1.5.27",
            "selftest": "not run", "selftest_subcluster": "not run",
        }]
    host.selftest_results[(owner_key, "agy", False)] = (
        0, {"version": "1.5.27", "status": "passed", "detail": None})
    # Relay home returns exit 0 with status="failed" / "pending"!
    host.selftest_results[(relay_key, "agy", False)] = (
        0, {"version": "1.5.27", "status": agy_status, "detail": "gate 1 broken"})

    r = upgrade.upgrade(
        upgrade.Options(poll_s=5),
        host,
        cluster_bin=str(link),
        root=owner,
        version=("0.1.0", OLD),
        url=URL,
        registry_path=env["reg_file"],
        launch_agents_dir=env["agents"],
        uid=UID,
    )

    assert not r["ok"] and r["error"] == "upgrade_failed"
    assert r["failed"]["step"] == "selftest"
    assert r["rolled_back"] is True and r["rollback"]["ok"] is True

    # Self-tests ran while ALL supervisors were stopped!
    assert len(host.selftest_calls) == 2
    for _h, vendor, _sub, running in host.selftest_calls:
        assert vendor == "agy"
        assert "com.cluster.supervisor" not in running
        assert "com.jarvis.cluster-node-supervisor" not in running

    # Binary flipped back to OLD and ALL homes' services are back running on OLD
    assert host._current_commit() == OLD
    assert os.readlink(link) == str(env["old_entry"])
    for lbl in (
        "com.cluster.supervisor",
        "com.cluster.ui",
        "com.jarvis.cluster-node-supervisor",
        "com.jarvis.cluster-node-ui",
    ):
        assert host.services[lbl]["running"] is True
        assert host.services[lbl]["commit"] == OLD


def test_codex_selftest_failure_rolls_back_all_homes_and_exits_nonzero(
    tmp_path, monkeypatch, capsys
):
    env = _setup_two_launchd_homes(tmp_path)
    owner, relay = env["owner_home"], env["relay_home"]
    host: FakeLaunchdHost = env["host"]
    link: Path = env["link"]
    owner_key, relay_key = str(owner.resolve()), str(relay.resolve())

    host.vendors_by_home[owner_key] = [{
        "name": "codex", "available": True, "found": True, "cli": "codex",
        "path": "/usr/local/bin/codex", "version": "0.174.0", "selftest": "not run",
    }]
    host.vendors_by_home[relay_key] = [{
        "name": "codex", "available": True, "found": True, "cli": "codex",
        "path": "/usr/local/bin/codex", "version": "0.174.0", "selftest": "passed",
    }]
    host.selftest_results[(owner_key, "codex", False)] = (
        1, {"version": "0.174.0", "passed": False, "detail": "hooks/list untrusted"})

    monkeypatch.setenv("CLUSTER_HOME", str(owner))
    monkeypatch.setenv("CLUSTER_REGISTRY", str(env["reg_file"]))
    monkeypatch.setattr(upgrade, "SystemRunner", lambda: host)
    monkeypatch.setattr(upgrade, "installed", lambda: ("0.1.0", OLD))
    monkeypatch.setattr(upgrade, "source_url", lambda: URL)
    monkeypatch.setattr(upgrade, "resolve_cluster_bin", lambda _g: str(link))
    monkeypatch.setattr(os, "getuid", lambda: UID)

    exit_code = main(["upgrade", "--json"])
    assert exit_code != 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False and out["failed"]["step"] == "selftest"
    assert out["rolled_back"] is True and out["rollback"]["ok"] is True
    assert host._current_commit() == OLD
    for lbl in host.services:
        assert host.services[lbl]["running"] is True and host.services[lbl]["commit"] == OLD


def test_selftests_run_subcluster_when_verdicts_exist_and_skip_when_already_passed(tmp_path):
    env = _setup_two_launchd_homes(tmp_path)
    owner, relay = env["owner_home"], env["relay_home"]
    host: FakeLaunchdHost = env["host"]
    link: Path = env["link"]
    owner_key, relay_key = str(owner.resolve()), str(relay.resolve())

    # Owner home previously had a subcluster verdict -> must run `--subcluster` too!
    sub_dir = owner / "agy" / "selftest"
    sub_dir.mkdir(parents=True)
    (sub_dir / "1.5.26-oldhash-subcluster.json").write_text(json.dumps({"passed": True}))

    host.vendors_by_home[owner_key] = [
        {"name": "agy", "available": True, "found": True, "cli": "agy",
         "path": "/bin/agy", "version": "1.5.27",
         "selftest": "not run", "selftest_subcluster": "not run"},
        {"name": "codex", "available": True, "found": True, "cli": "codex",
         "path": "/bin/codex", "version": "0.174.0", "selftest": "not run"},
    ]
    # Relay home already has passing verdicts for the new install -> skipped!
    host.vendors_by_home[relay_key] = [
        {"name": "agy", "available": True, "found": True, "cli": "agy",
         "path": "/bin/agy", "version": "1.5.27",
         "selftest": "passed", "selftest_subcluster": "passed"},
        {"name": "codex", "available": True, "found": True, "cli": "codex",
         "path": "/bin/codex", "version": "0.174.0", "selftest": "passed"},
    ]

    r = upgrade.upgrade(
        upgrade.Options(poll_s=5),
        host,
        cluster_bin=str(link),
        root=owner,
        version=("0.1.0", OLD),
        url=URL,
        registry_path=env["reg_file"],
        launch_agents_dir=env["agents"],
        uid=UID,
    )
    assert r["ok"], r
    assert [(h, v, sub) for h, v, sub, _ in host.selftest_calls] == [
        (owner_key, "agy", False),
        (owner_key, "agy", True),
        (owner_key, "codex", False),
    ]
    assert len(r["homes"][owner_key]["selftests"]) == 3
    assert r["homes"][relay_key]["selftests"] == []


# ---------------------------------------------------------------------------
# Scenario 4: Wrapper label (`owned=False`) via bootout/bootstrap and kickstart -k,
#             plist untouched (exact bytes and mtime)
# ---------------------------------------------------------------------------


def test_wrapper_service_launchd_upgrade_and_restart_only_keep_plist_untouched(tmp_path):
    env = _setup_two_launchd_homes(tmp_path)
    owner = env["owner_home"]
    host: FakeLaunchdHost = env["host"]
    link: Path = env["link"]
    wrapper_plist: Path = env["plists"]["relay_sup"]
    before_fp = _file_fingerprint(wrapper_plist)

    # 4a. Normal upgrade OLD -> NEW: bootout then bootstrap with existing plist
    r1 = upgrade.upgrade(
        upgrade.Options(poll_s=5),
        host,
        cluster_bin=str(link),
        root=owner,
        version=("0.1.0", OLD),
        url=URL,
        registry_path=env["reg_file"],
        launch_agents_dir=env["agents"],
        uid=UID,
    )
    assert r1["ok"], r1
    assert ["launchctl", "bootout", f"gui/{UID}/com.jarvis.cluster-node-supervisor"] in host.calls
    assert ["launchctl", "bootstrap", f"gui/{UID}", str(wrapper_plist)] in host.calls
    assert _file_fingerprint(wrapper_plist) == before_fp

    # 4b. Restart-only (NEW already installed, wrapper supervisor still running OLD):
    #     uses `launchctl kickstart -k` without bootout/bootstrap
    host.calls.clear()
    host.services["com.jarvis.cluster-node-supervisor"]["commit"] = OLD
    r2 = upgrade.upgrade(
        upgrade.Options(to=NEW, poll_s=5),
        host,
        cluster_bin=str(link),
        root=owner,
        version=("0.1.0", NEW),
        url=URL,
        registry_path=env["reg_file"],
        launch_agents_dir=env["agents"],
        uid=UID,
    )
    assert r2["ok"], r2
    assert ["launchctl", "kickstart", "-k", f"gui/{UID}/com.jarvis.cluster-node-supervisor"] in (
        host.calls)
    assert not any(c[:2] == ["launchctl", "bootout"] for c in host.calls)
    assert not any(c[:2] == ["launchctl", "bootstrap"] for c in host.calls)
    assert host.services["com.jarvis.cluster-node-supervisor"]["commit"] == NEW
    assert _file_fingerprint(wrapper_plist) == before_fp


# ---------------------------------------------------------------------------
# Scenario 5: Unupgradeable home refuses ENTIRE upgrade before stopping anything
# ---------------------------------------------------------------------------


def test_unupgradeable_home_missing_plist_refuses_before_stopping_anything(tmp_path):
    env = _setup_two_launchd_homes(tmp_path)
    owner = env["owner_home"]
    host: FakeLaunchdHost = env["host"]
    link: Path = env["link"]

    # Delete the wrapper home's LaunchAgent plist -> cannot bootstrap it back!
    env["plists"]["relay_sup"].unlink()
    holder_stops: list[Path] = []

    r = upgrade.upgrade(
        upgrade.Options(poll_s=5),
        host,
        cluster_bin=str(link),
        root=owner,
        version=("0.1.0", OLD),
        url=URL,
        registry_path=env["reg_file"],
        launch_agents_dir=env["agents"],
        uid=UID,
        stop_holders=lambda p, _w: (holder_stops.append(p), {"stopped": [], "remaining": []})[1],
    )
    assert not r["ok"] and r["failed"]["step"] == "preflight"
    assert "no readable LaunchAgent plist" in r["failed"]["detail"]
    assert holder_stops == []
    assert not any(c[:2] in (["launchctl", "bootout"], ["launchctl", "bootstrap"])
                   for c in host.calls)
    assert host._current_commit() == OLD
    for lbl in host.services:
        assert host.services[lbl]["running"] is True and host.services[lbl]["commit"] == OLD


def test_unupgradeable_unmanaged_live_supervisor_refuses_before_stopping_anything(tmp_path):
    env = _setup_two_launchd_homes(tmp_path)
    owner = env["owner_home"]
    host: FakeLaunchdHost = env["host"]
    link: Path = env["link"]
    rogue = tmp_path / "rogue-home"
    _init_store(rogue)

    ps_output = f" 9001 1 {link} supervisor run CLUSTER_HOME={rogue} XPC_SERVICE_NAME=0\n"
    holder_stops: list[Path] = []

    r = upgrade.upgrade(
        upgrade.Options(poll_s=5),
        host,
        cluster_bin=str(link),
        root=owner,
        version=("0.1.0", OLD),
        url=URL,
        registry_path=env["reg_file"],
        launch_agents_dir=env["agents"],
        ps_runner=lambda _argv, _t=None: (0, ps_output, ""),
        uid=UID,
        stop_holders=lambda p, _w: (holder_stops.append(p), {"stopped": [], "remaining": []})[1],
    )
    assert not r["ok"] and r["failed"]["step"] == "preflight"
    assert "no known service manager" in r["failed"]["detail"]
    assert holder_stops == []
    assert not any(c[:2] == ["launchctl", "bootout"] for c in host.calls)
    assert host._current_commit() == OLD


def test_locked_secondary_home_refuses_upgrade_and_releases_primary_lock(tmp_path):
    env = _setup_two_launchd_homes(tmp_path)
    owner, relay = env["owner_home"], env["relay_home"]
    host: FakeLaunchdHost = env["host"]
    link: Path = env["link"]

    held = upgrade.acquire_lock(relay)
    try:
        with pytest.raises(upgrade.Locked) as exc:
            upgrade.upgrade(
                upgrade.Options(poll_s=5),
                host,
                cluster_bin=str(link),
                root=owner,
                version=("0.1.0", OLD),
                url=URL,
                registry_path=env["reg_file"],
                launch_agents_dir=env["agents"],
                uid=UID,
            )
        assert exc.value.error == "upgrade_running"
        assert str(relay.resolve()) in str(exc.value.fields["lock"])
        # Primary lock must have been cleanly released when relay lock failed!
        primary_lock = upgrade.acquire_lock(owner)
        primary_lock.close()
    finally:
        held.close()
    assert not any(c[:2] == ["launchctl", "bootout"] for c in host.calls)


def test_secondary_home_schema_raise_refuses_entire_upgrade_before_stopping(tmp_path):
    env = _setup_two_launchd_homes(tmp_path)
    owner, relay = env["owner_home"], env["relay_home"]
    host: FakeLaunchdHost = env["host"]
    link: Path = env["link"]

    # Primary store is already at SCHEMA_VERSION + 1, but secondary store is at SCHEMA_VERSION
    conn = sqlite3.connect(owner / "cluster.db")
    try:
        conn.execute("UPDATE meta SET value = ? WHERE key = 'schema_version'",
                     (str(schema.SCHEMA_VERSION + 1),))
        conn.commit()
    finally:
        conn.close()
    host.target_schema = schema.SCHEMA_VERSION + 1

    r = upgrade.upgrade(
        upgrade.Options(poll_s=5),
        host,
        cluster_bin=str(link),
        root=owner,
        version=("0.1.0", OLD),
        url=URL,
        registry_path=env["reg_file"],
        launch_agents_dir=env["agents"],
        uid=UID,
    )
    assert not r["ok"] and r["failed"]["step"] == "schema"
    assert str(relay.resolve()) in r["failed"]["detail"]
    assert not any(c[:2] == ["launchctl", "bootout"] for c in host.calls)
    assert host._current_commit() == OLD


# ---------------------------------------------------------------------------
# Scenario 6: Newly stalled order or stale holder remaining fails verification
#             and triggers full rollback; holder stop failure aborts cleanly
# ---------------------------------------------------------------------------


def test_newly_stalled_order_fails_verify_and_rolls_back_all_homes(tmp_path):
    env = _setup_two_launchd_homes(tmp_path)
    owner, relay = env["owner_home"], env["relay_home"]
    host: FakeLaunchdHost = env["host"]
    link: Path = env["link"]
    owner_key, relay_key = str(owner.resolve()), str(relay.resolve())

    # Owner had a pre-existing stall (should NOT fail on its own); relay gets a NEW stall on NEW!
    host.stalls_by_home_commit[(owner_key, OLD)] = [
        {"order_id": "o-owner", "detail": "pre-existing stall"}]
    host.stalls_by_home_commit[(owner_key, NEW)] = [
        {"order_id": "o-owner", "detail": "pre-existing stall"}]
    host.stalls_by_home_commit[(relay_key, NEW)] = [
        {"order_id": "o-relay", "detail": "worker unresponsive"}]

    r = upgrade.upgrade(
        upgrade.Options(poll_s=5),
        host,
        cluster_bin=str(link),
        root=owner,
        version=("0.1.0", OLD),
        url=URL,
        registry_path=env["reg_file"],
        launch_agents_dir=env["agents"],
        uid=UID,
    )
    assert not r["ok"] and r["failed"]["step"] == "verify"
    assert "newly stalled" in r["failed"]["detail"] and "o-relay" in r["failed"]["detail"]
    assert r["rolled_back"] is True and r["rollback"]["ok"] is True
    assert host._current_commit() == OLD
    for lbl in host.services:
        assert host.services[lbl]["running"] is True and host.services[lbl]["commit"] == OLD


def test_stale_holder_remaining_after_upgrade_fails_verify_and_rolls_back(tmp_path):
    env = _setup_two_launchd_homes(tmp_path)
    owner, relay = env["owner_home"], env["relay_home"]
    host: FakeLaunchdHost = env["host"]
    link: Path = env["link"]
    relay_key = str(relay.resolve())

    # Simulate a rogue stale agy-holder still running on OLD reported by doctor after upgrade
    host.extra_procs_by_home[relay_key] = [
        {"kind": "agy-holder", "pid": 9999, "commit": OLD, "version": "0.1.0", "started_at": 1.0}
    ]

    r = upgrade.upgrade(
        upgrade.Options(poll_s=5),
        host,
        cluster_bin=str(link),
        root=owner,
        version=("0.1.0", OLD),
        url=URL,
        registry_path=env["reg_file"],
        launch_agents_dir=env["agents"],
        uid=UID,
    )
    assert not r["ok"] and r["failed"]["step"] == "verify"
    assert "stale agy-holder" in r["failed"]["detail"] and "9999" in r["failed"]["detail"]
    assert r["rolled_back"] is True and r["rollback"]["ok"] is True
    assert host._current_commit() == OLD
    for lbl in host.services:
        assert host.services[lbl]["running"] is True and host.services[lbl]["commit"] == OLD


def test_holder_refusing_to_stop_aborts_before_switch_and_restarts_services(tmp_path):
    env = _setup_two_launchd_homes(tmp_path)
    owner, relay = env["owner_home"], env["relay_home"]
    host: FakeLaunchdHost = env["host"]
    link: Path = env["link"]

    def failing_stop_holders(root: Path, _wait: float) -> dict[str, Any]:
        if root.resolve() == relay.resolve():
            return {
                "stopped": [],
                "remaining": [{"kind": "agy-holder", "pid": 7777, "reason": "process still alive"}],
            }
        return {"stopped": [], "remaining": []}

    r = upgrade.upgrade(
        upgrade.Options(poll_s=5),
        host,
        cluster_bin=str(link),
        root=owner,
        version=("0.1.0", OLD),
        url=URL,
        registry_path=env["reg_file"],
        launch_agents_dir=env["agents"],
        uid=UID,
        stop_holders=failing_stop_holders,
    )
    assert not r["ok"] and r["failed"]["step"] == "holders"
    assert "7777" in r["failed"]["detail"]
    assert r["rolled_back"] is False  # binary never switched
    assert host._current_commit() == OLD
    for lbl in host.services:
        assert host.services[lbl]["running"] is True and host.services[lbl]["commit"] == OLD


def test_multihome_schema_bump_rollback_restores_all_migrated_stores(tmp_path):
    env = _setup_two_launchd_homes(tmp_path)
    owner, relay = env["owner_home"], env["relay_home"]
    host: FakeLaunchdHost = env["host"]
    link: Path = env["link"]
    owner_key, relay_key = str(owner.resolve()), str(relay.resolve())

    # Both homes migrate their store on NEW start, and relay's supervisor never ticks -> rollback!
    host.bump_schema_on_start |= {owner_key, relay_key}
    host.no_tick_homes.add(relay_key)

    r = upgrade.upgrade(
        upgrade.Options(poll_s=5, settle_s=15, allow_schema_change=True),
        host,
        cluster_bin=str(link),
        root=owner,
        version=("0.1.0", OLD),
        url=URL,
        registry_path=env["reg_file"],
        launch_agents_dir=env["agents"],
        uid=UID,
    )
    assert not r["ok"] and r["failed"]["step"] == "verify"
    assert r["rolled_back"] is True and r["rollback"]["ok"] is True
    assert set(r["rollback"]["restored_homes"]) == {owner_key, relay_key}
    assert upgrade.store_version(owner) == schema.SCHEMA_VERSION
    assert upgrade.store_version(relay) == schema.SCHEMA_VERSION
    assert host._current_commit() == OLD
    for lbl in host.services:
        assert host.services[lbl]["running"] is True and host.services[lbl]["commit"] == OLD


# ---------------------------------------------------------------------------
# Scenario 7: Hand-started UI (not a service) reported clearly without breaking
# ---------------------------------------------------------------------------


def test_hand_started_ui_reported_per_home_without_breaking_upgrade(tmp_path):
    env = _setup_two_launchd_homes(tmp_path)
    owner, relay = env["owner_home"], env["relay_home"]
    host: FakeLaunchdHost = env["host"]
    link: Path = env["link"]
    relay_key = str(relay.resolve())

    # Add a hand-started `cluster ui` running on OLD in relay_home (not managed by launchd)
    host.extra_procs_by_home[relay_key] = [
        {"kind": "ui", "pid": 5544, "commit": OLD, "version": "0.1.0", "started_at": 1.0}
    ]

    r = upgrade.upgrade(
        upgrade.Options(poll_s=5),
        host,
        cluster_bin=str(link),
        root=owner,
        version=("0.1.0", OLD),
        url=URL,
        registry_path=env["reg_file"],
        launch_agents_dir=env["agents"],
        uid=UID,
    )
    assert r["ok"], r
    assert host._current_commit() == NEW
    relay_info = r["homes"][relay_key]
    assert relay_info["verified"] is True
    assert any(u["pid"] == 5544 for u in relay_info["hand_uis"])
    assert any("cluster ui" in n and "5544" in n for n in relay_info["notes"])
    assert any("cluster ui" in n and "5544" in n for n in r["notes"])
    rendered = upgrade.render(r)
    assert "hand_ui_pids=5544" in rendered


def test_multihome_launchd_dry_run_plans_bootout_bootstrap_without_side_effects(tmp_path):
    env = _setup_two_launchd_homes(tmp_path)
    owner = env["owner_home"]
    host: FakeLaunchdHost = env["host"]
    link: Path = env["link"]
    before_fps = {k: _file_fingerprint(p) for k, p in env["plists"].items()}

    # 1. Normal upgrade dry-run: plans staging, bootout, symlink rename, bootstrap, UI kickstart
    r = upgrade.upgrade(
        upgrade.Options(dry_run=True, poll_s=5),
        host,
        cluster_bin=str(link),
        root=owner,
        version=("0.1.0", OLD),
        url=URL,
        registry_path=env["reg_file"],
        launch_agents_dir=env["agents"],
        uid=UID,
    )
    assert r["ok"] is True and r["dry_run"] is True and r["schema_checked"] is False
    assert r["to"] == NEW
    plan = r["plan"]
    assert any(f"launchctl bootout gui/{UID}/com.cluster.supervisor" == c for c in plan)
    assert any(f"launchctl bootout gui/{UID}/com.jarvis.cluster-node-supervisor" == c for c in plan)
    assert any(f"launchctl bootstrap gui/{UID} {env['plists']['owner_sup']}" == c for c in plan)
    assert any(f"launchctl bootstrap gui/{UID} {env['plists']['relay_sup']}" == c for c in plan)
    assert any(f"launchctl kickstart -k gui/{UID}/com.cluster.ui" == c for c in plan)
    assert any(f"launchctl kickstart -k gui/{UID}/com.jarvis.cluster-node-ui" == c for c in plan)
    assert not any(c[:2] in (["launchctl", "bootout"], ["launchctl", "bootstrap"],
                             ["launchctl", "kickstart"]) for c in host.calls)
    assert host._current_commit() == OLD
    assert {k: _file_fingerprint(p) for k, p in env["plists"].items()} == before_fps
    rendered = upgrade.render(r)
    assert f"would run: launchctl bootout gui/{UID}/com.cluster.supervisor" in rendered
    assert f"would run: launchctl bootstrap gui/{UID} {env['plists']['owner_sup']}" in rendered

    # 2. Restart-only dry-run (target already installed, stale service -> plans kickstart -k only)
    host.calls.clear()
    host.services["com.jarvis.cluster-node-supervisor"]["commit"] = "0" * 40
    r2 = upgrade.upgrade(
        upgrade.Options(to=OLD, dry_run=True, poll_s=5),
        host,
        cluster_bin=str(link),
        root=owner,
        version=("0.1.0", OLD),
        url=URL,
        registry_path=env["reg_file"],
        launch_agents_dir=env["agents"],
        uid=UID,
    )
    assert r2["ok"] is True and r2["dry_run"] is True and "schema_checked" not in r2
    assert r2["plan"] == [f"launchctl kickstart -k gui/{UID}/com.jarvis.cluster-node-supervisor"]
    assert not any("bootout" in c or "bootstrap" in c for c in r2["plan"])
    assert (f"would run: launchctl kickstart -k gui/{UID}/com.jarvis.cluster-node-supervisor"
            in upgrade.render(r2))
    assert not any(c[:2] in (["launchctl", "bootout"], ["launchctl", "bootstrap"],
                             ["launchctl", "kickstart"]) for c in host.calls)
