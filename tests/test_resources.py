"""Unit tests for `cluster.resources` (per-home cgroup v2 resource limits)."""

from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from cluster import resources

CANONICAL_KEYS = {
    "config_path",
    "configured",
    "status",
    "enforced",
    "backend",
    "slice",
    "limits",
    "reason",
}


def _make_cgroup_tree(
    tmp_path: Path,
    *,
    uid: int = 1000,
    root_controllers: str = "cpuset cpu io memory hugetlb pids rdma misc\n",
    user_controllers: str | None = "cpu memory pids\n",
    proc_rel: str | None = None,
    custom_dir_controllers: tuple[str, str] | None = None,
) -> tuple[Path, Path]:
    """Create a fake Linux cgroup v2 filesystem and `/proc/self/cgroup` file."""
    cgroup_root = tmp_path / "sys_fs_cgroup"
    cgroup_root.mkdir(parents=True, exist_ok=True)
    if root_controllers is not None:
        (cgroup_root / "cgroup.controllers").write_text(root_controllers, encoding="utf-8")

    user_service = cgroup_root / "user.slice" / f"user-{uid}.slice" / f"user@{uid}.service"
    if user_controllers is not None:
        user_service.mkdir(parents=True, exist_ok=True)
        (user_service / "cgroup.controllers").write_text(user_controllers, encoding="utf-8")

    if custom_dir_controllers is not None:
        rel_dir, content = custom_dir_controllers
        target = cgroup_root / rel_dir.lstrip("/")
        target.mkdir(parents=True, exist_ok=True)
        (target / "cgroup.controllers").write_text(content, encoding="utf-8")

    proc_cgroup = tmp_path / "proc_self_cgroup"
    if proc_rel is not None:
        proc_cgroup.write_text(f"0::{proc_rel}\n", encoding="utf-8")
    else:
        proc_cgroup.write_text(
            f"0::/user.slice/user-{uid}.slice/user@{uid}.service/app.slice/cluster-supervisor.service\n",
            encoding="utf-8",
        )
    return cgroup_root, proc_cgroup


def _make_manager_env(
    tmp_path: Path,
    *,
    boot_id: str = "11111111-2222-3333-4444-555555555555",
    with_socket: bool = True,
) -> tuple[Path, Path]:
    """Create a fake Linux `boot_id` file and `XDG_RUNTIME_DIR` with `systemd/private`."""
    boot_id_path = tmp_path / "boot_id"
    boot_id_path.write_text(f"{boot_id}\n", encoding="utf-8")
    runtime_dir = tmp_path / "runtime"
    if with_socket:
        sock = runtime_dir / "systemd" / "private"
        sock.parent.mkdir(parents=True, exist_ok=True)
        sock.write_text("sock\n", encoding="utf-8")
    else:
        runtime_dir.mkdir(parents=True, exist_ok=True)
    return boot_id_path, runtime_dir


def _recreate_manager_socket(runtime_dir: Path) -> None:
    """Replace `<runtime_dir>/systemd/private` with a distinct inode (simulating a
    `systemd --user` restart without a reboot)."""
    sock = runtime_dir / "systemd" / "private"
    sock.parent.mkdir(parents=True, exist_ok=True)
    fresh = sock.with_name("private.new")
    fresh.write_text("new-sock\n", encoding="utf-8")
    os.replace(fresh, sock)


def _fake_which(available: dict[str, str] | None = None):
    table = (
        {"systemctl": "/usr/bin/systemctl", "systemd-run": "/usr/bin/systemd-run"}
        if available is None
        else available
    )
    return lambda name: table.get(name)


class FakeRunner:
    """Records `argv` and `timeout` passed to `apply()` and returns configured results."""

    def __init__(self, rc: int = 0, stdout: str = "", stderr: str = "") -> None:
        self.rc = rc
        self.stdout = stdout
        self.stderr = stderr
        self.calls: list[tuple[list[str], float | None]] = []

    def __call__(
        self, argv: Sequence[str], timeout: float | None = None
    ) -> tuple[int, str, str]:
        self.calls.append((list(argv), timeout))
        return self.rc, self.stdout, self.stderr


# ---------------------------------------------------------------------------
# Module invariants (hook protocol + store-free)
# ---------------------------------------------------------------------------


def test_module_protocol_header_footer_and_store_free():
    src = Path(resources.__file__).read_text(encoding="utf-8")
    lines = src.splitlines()
    assert lines[0] == "# cluster hook protocol 1"
    assert lines[-1] == "END_OF_MODULE = True"

    tree = ast.parse(src)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                imported.add(node.module.split(".")[0])
            for alias in node.names:
                imported.add(alias.name)
    forbidden = {"sqlite3", "db", "supervisor", "vendors"}
    assert imported.isdisjoint(forbidden), imported & forbidden


# ---------------------------------------------------------------------------
# Config parsing & validation
# ---------------------------------------------------------------------------


class TestParseAndLoad:
    def test_empty_config(self):
        lim = resources.parse({})
        assert not lim.configured
        assert lim.as_dict() == {}
        assert lim.required_controllers() == ()
        assert lim.systemd_properties() == [
            "MemoryMax=",
            "MemoryHigh=",
            "MemorySwapMax=",
            "CPUQuota=",
            "TasksMax=",
        ]

    def test_all_five_fields_and_methods(self):
        lim = resources.parse(
            {
                "memory_max": "16GiB",
                "memory_high": "12g",
                "memory_swap_max": "0M",
                "cpu_quota": 400,
                "tasks_max": 2048,
            }
        )
        assert lim.configured
        assert lim.memory_max == "16G"
        assert lim.memory_high == "12G"
        assert lim.memory_swap_max == "0"
        assert lim.cpu_quota == "400%"
        assert lim.tasks_max == 2048
        assert list(lim.as_dict().items()) == [
            ("memory_max", "16G"),
            ("memory_high", "12G"),
            ("memory_swap_max", "0"),
            ("cpu_quota", "400%"),
            ("tasks_max", 2048),
        ]
        assert lim.required_controllers() == ("cpu", "memory", "pids")
        assert lim.systemd_properties() == [
            "MemoryAccounting=yes",
            "CPUAccounting=yes",
            "TasksAccounting=yes",
            "MemoryMax=16G",
            "MemoryHigh=12G",
            "MemorySwapMax=0",
            "CPUQuota=400%",
            "TasksMax=2048",
        ]

    def test_partial_limits_clear_unset_properties(self):
        lim = resources.parse({"memory_max": "4G"})
        assert lim.required_controllers() == ("memory",)
        assert lim.systemd_properties() == [
            "MemoryAccounting=yes",
            "CPUAccounting=yes",
            "TasksAccounting=yes",
            "MemoryMax=4G",
            "MemoryHigh=",
            "MemorySwapMax=",
            "CPUQuota=",
            "TasksMax=",
        ]

    def test_config_hash_deterministic_and_sensitive(self):
        a = resources.parse({"memory_max": "8GiB", "tasks_max": 100})
        b = resources.parse({"tasks_max": 100, "memory_max": "8g"})
        c = resources.parse({"memory_max": "8G", "tasks_max": 101})
        assert a.config_hash() == b.config_hash()
        assert len(a.config_hash()) == 64
        assert a.config_hash() != c.config_hash()

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            (1024, "1024"),
            ("1024", "1024"),
            ("1024B", "1024"),
            ("1024b", "1024"),
            ("512K", "512K"),
            ("512k", "512K"),
            ("512KiB", "512K"),
            ("512kib", "512K"),
            ("256M", "256M"),
            ("256m", "256M"),
            ("256MiB", "256M"),
            ("8G", "8G"),
            ("8g", "8G"),
            ("8GiB", "8G"),
            ("1T", "1T"),
            ("1TiB", "1T"),
            ("50%", "50%"),
            ("75.5%", "75.5%"),
            ("75.50%", "75.5%"),
            ("100%", "100%"),
            ("100.0%", "100%"),
            ("0.25%", "0.25%"),
        ],
    )
    def test_memory_max_and_high_valid(self, raw: Any, expected: str):
        assert resources.parse({"memory_max": raw}).memory_max == expected
        assert resources.parse({"memory_high": raw}).memory_high == expected

    @pytest.mark.parametrize(
        "bad",
        [
            0,
            -1,
            -1024,
            1.5,
            1024.0,
            True,
            False,
            "",
            " ",
            "0",
            "0B",
            "0G",
            "-1G",
            "1.5G",
            "8GB",
            "8MB",
            "8KB",
            "8TB",
            " 8G",
            "8G ",
            "8G\n",
            "8\tG",
            "0%",
            "0.0%",
            "-10%",
            "100.01%",
            "150%",
            "50%%",
            ".5%",
            "50.%",
            "unlimited",
            "infinity",
            ["8G"],
        ],
    )
    def test_memory_max_and_high_invalid(self, bad: Any):
        with pytest.raises(resources.ResourceConfigError):
            resources.parse({"memory_max": bad})
        with pytest.raises(resources.ResourceConfigError):
            resources.parse({"memory_high": bad})

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            (0, "0"),
            ("0", "0"),
            ("0B", "0"),
            ("0b", "0"),
            ("0K", "0"),
            ("0KiB", "0"),
            ("0M", "0"),
            ("0MiB", "0"),
            ("0G", "0"),
            ("0GiB", "0"),
            ("0T", "0"),
            ("0TiB", "0"),
            (4096, "4096"),
            ("2GiB", "2G"),
        ],
    )
    def test_memory_swap_max_valid(self, raw: Any, expected: str):
        assert resources.parse({"memory_swap_max": raw}).memory_swap_max == expected

    @pytest.mark.parametrize(
        "bad",
        [
            -1,
            "-1M",
            1.5,
            0.0,
            True,
            False,
            "50%",
            "0%",
            "100%",
            "0\n",
            " 0",
            "2GB",
            "invalid",
        ],
    )
    def test_memory_swap_max_invalid(self, bad: Any):
        with pytest.raises(resources.ResourceConfigError):
            resources.parse({"memory_swap_max": bad})

    def test_memory_high_vs_memory_max_cross_validation(self):
        # Absolute byte comparison across units
        assert resources.parse({"memory_max": "4G", "memory_high": "4096M"}).memory_high == "4096M"
        with pytest.raises(resources.ResourceConfigError, match="memory_high"):
            resources.parse({"memory_max": "4G", "memory_high": "4097M"})
        with pytest.raises(resources.ResourceConfigError, match="memory_high"):
            resources.parse({"memory_max": 1024, "memory_high": "2K"})

        # Percentage comparison
        assert resources.parse({"memory_max": "80%", "memory_high": "80%"}).memory_high == "80%"
        with pytest.raises(resources.ResourceConfigError, match="memory_high"):
            resources.parse({"memory_max": "75%", "memory_high": "75.5%"})

        # Mixed absolute and percentage is allowed (cannot compare without host RAM)
        lim = resources.parse({"memory_max": "80%", "memory_high": "4G"})
        assert lim.memory_max == "80%" and lim.memory_high == "4G"
        lim2 = resources.parse({"memory_max": "8G", "memory_high": "50%"})
        assert lim2.memory_max == "8G" and lim2.memory_high == "50%"

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            (200, "200%"),
            (50.5, "50.5%"),
            (200.0, "200%"),
            (0.25, "0.25%"),
            ("400%", "400%"),
            ("50.5%", "50.5%"),
            ("50.50%", "50.5%"),
            ("100.0%", "100%"),
        ],
    )
    def test_cpu_quota_valid(self, raw: Any, expected: str):
        assert resources.parse({"cpu_quota": raw}).cpu_quota == expected

    @pytest.mark.parametrize(
        "bad",
        [
            0,
            0.0,
            -10,
            -0.5,
            float("nan"),
            float("inf"),
            float("-inf"),
            True,
            False,
            "",
            "0%",
            "0.0%",
            "-50%",
            "200",
            " 200%",
            "200% ",
            "200%\n",
            "nan%",
            "inf%",
            "50%%",
            "2cores",
        ],
    )
    def test_cpu_quota_invalid(self, bad: Any):
        with pytest.raises(resources.ResourceConfigError):
            resources.parse({"cpu_quota": bad})

    def test_tasks_max_valid_and_invalid(self):
        assert resources.parse({"tasks_max": 1}).tasks_max == 1
        assert resources.parse({"tasks_max": 4096}).tasks_max == 4096
        for bad in (0, -1, 1.5, 1.0, True, False, "512", ""):
            with pytest.raises(resources.ResourceConfigError):
                resources.parse({"tasks_max": bad})

    def test_unknown_keys_rejected(self):
        with pytest.raises(resources.ResourceConfigError, match="unknown"):
            resources.parse({"memory_max": "4G", "bogus_key": 1})

    def test_load_missing_file_returns_empty(self, tmp_path: Path):
        lim = resources.load(tmp_path)
        assert lim == resources.ResourceLimits()
        assert not lim.configured

    def test_load_valid_toml(self, tmp_path: Path):
        resources.path(tmp_path).write_text(
            'memory_max = "8GiB"\n'
            'memory_high = "6G"\n'
            'memory_swap_max = 0\n'
            'cpu_quota = "250%"\n'
            "tasks_max = 512\n",
            encoding="utf-8",
        )
        lim = resources.load(tmp_path)
        assert lim.as_dict() == {
            "memory_max": "8G",
            "memory_high": "6G",
            "memory_swap_max": "0",
            "cpu_quota": "250%",
            "tasks_max": 512,
        }

    def test_load_malformed_toml(self, tmp_path: Path):
        resources.path(tmp_path).write_text("memory_max = [unclosed\n", encoding="utf-8")
        with pytest.raises(resources.ResourceConfigError):
            resources.load(tmp_path)

    def test_load_invalid_utf8(self, tmp_path: Path):
        resources.path(tmp_path).write_bytes(b"\xff\xfe\xfd")
        with pytest.raises(resources.ResourceConfigError):
            resources.load(tmp_path)

    def test_load_unreadable_file(self, tmp_path: Path):
        cfg = resources.path(tmp_path)
        cfg.mkdir()  # directory at file path triggers IsADirectoryError (OSError)
        with pytest.raises(resources.ResourceConfigError):
            resources.load(tmp_path)


# ---------------------------------------------------------------------------
# Slice naming
# ---------------------------------------------------------------------------


def test_slice_name_deterministic_and_distinct(tmp_path: Path):
    h1 = tmp_path / "home-a"
    h2 = tmp_path / "home-b"
    h1.mkdir()
    h2.mkdir()
    s1 = resources.slice_name(h1)
    assert re.fullmatch(r"cluster-[0-9a-f]{8}\.slice", s1)
    assert s1 == resources.slice_name(str(h1))
    assert s1 == resources.slice_name(h1 / ".")
    assert s1 != resources.slice_name(h2)


# ---------------------------------------------------------------------------
# Linux cgroup v2 delegated_controllers()
# ---------------------------------------------------------------------------


class TestDelegatedControllers:
    def test_cgroup_v2_ok_via_proc_cgroup(self, tmp_path: Path):
        cg_root, proc_cg = _make_cgroup_tree(
            tmp_path, uid=1000, user_controllers="cpu io memory pids\n"
        )
        ok, ctrls, err = resources.delegated_controllers(
            cgroup_root=cg_root, proc_cgroup=proc_cg, uid=1000
        )
        assert ok is True
        assert ctrls == frozenset({"cpu", "io", "memory", "pids"})
        assert err is None

    def test_proc_cgroup_walkup_takes_precedence_over_fallback(self, tmp_path: Path):
        cg_root, proc_cg = _make_cgroup_tree(
            tmp_path,
            uid=1000,
            user_controllers="cpu\n",
            proc_rel="/custom.slice/user@1000.service/app.slice/worker.scope",
            custom_dir_controllers=("/custom.slice/user@1000.service", "cpu memory pids\n"),
        )
        ok, ctrls, err = resources.delegated_controllers(
            cgroup_root=cg_root, proc_cgroup=proc_cg, uid=1000
        )
        assert ok is True
        assert ctrls == frozenset({"cpu", "memory", "pids"})
        assert err is None

    def test_fallback_when_proc_cgroup_missing(self, tmp_path: Path):
        cg_root, _ = _make_cgroup_tree(tmp_path, uid=1000, user_controllers="memory pids\n")
        ok, ctrls, err = resources.delegated_controllers(
            cgroup_root=cg_root, proc_cgroup=tmp_path / "nonexistent", uid=1000
        )
        assert ok is True
        assert ctrls == frozenset({"memory", "pids"})
        assert err is None

    def test_parsed_dir_inside_user_slice_when_no_user_service_dir(self, tmp_path: Path):
        cg_root, proc_cg = _make_cgroup_tree(
            tmp_path,
            uid=1000,
            user_controllers=None,
            proc_rel="/user.slice/user-1000.slice/session-3.scope",
            custom_dir_controllers=("/user.slice/user-1000.slice/session-3.scope", "memory pids\n"),
        )
        ok, ctrls, err = resources.delegated_controllers(
            cgroup_root=cg_root, proc_cgroup=proc_cg, uid=1000
        )
        assert ok is True
        assert ctrls == frozenset({"memory", "pids"})
        assert err is None

    def test_missing_cgroup_root_or_non_v2(self, tmp_path: Path):
        missing_root = tmp_path / "no_cgroup"
        ok, ctrls, err = resources.delegated_controllers(
            cgroup_root=missing_root, proc_cgroup=tmp_path / "no_proc", uid=1000
        )
        assert ok is False
        assert ctrls == frozenset()
        assert err is not None and "cgroup v2" in err

        # Directory exists (e.g. cgroup v1) but no cgroup.controllers
        v1_root = tmp_path / "v1_cgroup"
        (v1_root / "memory").mkdir(parents=True)
        ok2, ctrls2, err2 = resources.delegated_controllers(
            cgroup_root=v1_root, proc_cgroup=tmp_path / "no_proc", uid=1000
        )
        assert ok2 is False
        assert ctrls2 == frozenset()
        assert err2 is not None

    def test_missing_user_delegation_dir(self, tmp_path: Path):
        cg_root, proc_cg = _make_cgroup_tree(
            tmp_path, uid=1000, user_controllers=None, proc_rel="/system.slice/foo.service"
        )
        ok, ctrls, err = resources.delegated_controllers(
            cgroup_root=cg_root, proc_cgroup=proc_cg, uid=1000
        )
        assert ok is False
        assert ctrls == frozenset()
        assert err is not None and "user@1000.service" in err

    def test_empty_delegated_controllers_still_available(self, tmp_path: Path):
        cg_root, proc_cg = _make_cgroup_tree(tmp_path, uid=1000, user_controllers="\n")
        ok, ctrls, err = resources.delegated_controllers(
            cgroup_root=cg_root, proc_cgroup=proc_cg, uid=1000
        )
        assert ok is True
        assert ctrls == frozenset()
        assert err is None


# ---------------------------------------------------------------------------
# apply(), caching, clearing, failure handling, macOS/non-Linux
# ---------------------------------------------------------------------------


class TestApply:
    def test_linux_apply_caches_and_reapplies_on_change_and_force(self, tmp_path: Path):
        home = tmp_path / "home"
        home.mkdir()
        cg_root, proc_cg = _make_cgroup_tree(tmp_path, uid=1000)
        boot_id_path, runtime_dir = _make_manager_env(tmp_path)
        runner = FakeRunner()

        resources.path(home).write_text(
            'memory_max = "8G"\ncpu_quota = "200%"\ntasks_max = 512\n', encoding="utf-8"
        )

        # First apply calls systemctl
        res1 = resources.apply(
            home,
            platform="linux",
            which=_fake_which(),
            runner=runner,
            cgroup_root=cg_root,
            proc_cgroup=proc_cg,
            boot_id_path=boot_id_path,
            runtime_dir=runtime_dir,
            uid=1000,
        )
        assert set(res1) == CANONICAL_KEYS
        assert res1["status"] == resources.STATUS_ENFORCED
        assert res1["configured"] is True
        assert res1["enforced"] is True
        assert res1["backend"] == resources.BACKEND_SYSTEMD
        assert res1["slice"] == resources.slice_name(home)
        assert res1["limits"] == {"memory_max": "8G", "cpu_quota": "200%", "tasks_max": 512}
        assert res1["reason"] is None
        assert len(runner.calls) == 1
        argv, timeout = runner.calls[0]
        assert argv == [
            "/usr/bin/systemctl",
            "--user",
            "set-property",
            "--runtime",
            resources.slice_name(home),
            "MemoryAccounting=yes",
            "CPUAccounting=yes",
            "TasksAccounting=yes",
            "MemoryMax=8G",
            "MemoryHigh=",
            "MemorySwapMax=",
            "CPUQuota=200%",
            "TasksMax=512",
        ]
        assert timeout == 10.0

        # Marker file written atomically with expected lifetime fields
        marker = json.loads(resources.state_path(home).read_text(encoding="utf-8"))
        live_boot, live_mgr = resources.current_manager_identity(
            boot_id_path=boot_id_path,
            runtime_dir=runtime_dir,
            cgroup_root=cg_root,
            proc_cgroup=proc_cg,
            uid=1000,
        )
        assert marker["enforced"] is True
        assert marker["slice"] == resources.slice_name(home)
        assert marker["boot_id"] == live_boot
        assert marker["manager_id"] == live_mgr
        assert marker["reason"] is None

        # Second apply with identical config hits fast path (no systemctl call)
        res2 = resources.apply(
            home,
            platform="linux",
            which=_fake_which(),
            runner=runner,
            cgroup_root=cg_root,
            proc_cgroup=proc_cg,
            boot_id_path=boot_id_path,
            runtime_dir=runtime_dir,
            uid=1000,
        )
        assert res2["status"] == resources.STATUS_ENFORCED
        assert len(runner.calls) == 1

        # force=True bypasses cache
        res_forced = resources.apply(
            home,
            platform="linux",
            which=_fake_which(),
            runner=runner,
            cgroup_root=cg_root,
            proc_cgroup=proc_cg,
            boot_id_path=boot_id_path,
            runtime_dir=runtime_dir,
            uid=1000,
            force=True,
        )
        assert res_forced["status"] == resources.STATUS_ENFORCED
        assert len(runner.calls) == 2

        # Editing resources.toml changes config_hash -> triggers re-apply
        resources.path(home).write_text('memory_max = "4G"\n', encoding="utf-8")
        res3 = resources.apply(
            home,
            platform="linux",
            which=_fake_which(),
            runner=runner,
            cgroup_root=cg_root,
            proc_cgroup=proc_cg,
            boot_id_path=boot_id_path,
            runtime_dir=runtime_dir,
            uid=1000,
        )
        assert res3["status"] == resources.STATUS_ENFORCED
        assert res3["limits"] == {"memory_max": "4G"}
        assert len(runner.calls) == 3
        assert "MemoryMax=4G" in runner.calls[2][0]
        assert "CPUQuota=" in runner.calls[2][0]
        assert "TasksMax=" in runner.calls[2][0]

    def test_linux_apply_clears_stale_slice_when_config_removed(self, tmp_path: Path):
        home = tmp_path / "home"
        home.mkdir()
        cg_root, proc_cg = _make_cgroup_tree(tmp_path, uid=1000)
        boot_id_path, runtime_dir = _make_manager_env(tmp_path)
        runner = FakeRunner()

        resources.path(home).write_text('memory_max = "8G"\n', encoding="utf-8")
        resources.apply(
            home,
            platform="linux",
            which=_fake_which(),
            runner=runner,
            cgroup_root=cg_root,
            proc_cgroup=proc_cg,
            boot_id_path=boot_id_path,
            runtime_dir=runtime_dir,
            uid=1000,
        )
        assert resources.state_path(home).is_file()
        assert len(runner.calls) == 1

        # Remove resources.toml -> clears runtime properties and removes marker
        resources.path(home).unlink()
        res_clear = resources.apply(
            home,
            platform="linux",
            which=_fake_which(),
            runner=runner,
            cgroup_root=cg_root,
            proc_cgroup=proc_cg,
            boot_id_path=boot_id_path,
            runtime_dir=runtime_dir,
            uid=1000,
        )
        assert res_clear["status"] == resources.STATUS_UNCONFIGURED
        assert res_clear["configured"] is False
        assert res_clear["enforced"] is False
        assert res_clear["backend"] is None
        assert res_clear["slice"] is None
        assert res_clear["limits"] == {}
        assert res_clear["reason"] is None
        assert not resources.state_path(home).exists()
        assert len(runner.calls) == 2
        assert runner.calls[1][0] == [
            "/usr/bin/systemctl",
            "--user",
            "set-property",
            "--runtime",
            resources.slice_name(home),
            "MemoryMax=",
            "MemoryHigh=",
            "MemorySwapMax=",
            "CPUQuota=",
            "TasksMax=",
        ]

        # Subsequent unconfigured apply makes no subprocess call
        res_again = resources.apply(
            home,
            platform="linux",
            which=_fake_which(),
            runner=runner,
            cgroup_root=cg_root,
            proc_cgroup=proc_cg,
            boot_id_path=boot_id_path,
            runtime_dir=runtime_dir,
            uid=1000,
        )
        assert res_again["status"] == resources.STATUS_UNCONFIGURED
        assert len(runner.calls) == 2

    def test_linux_apply_handles_missing_controllers(self, tmp_path: Path):
        home = tmp_path / "home"
        home.mkdir()
        cg_root, proc_cg = _make_cgroup_tree(tmp_path, uid=1000, user_controllers="pids\n")
        runner = FakeRunner()
        resources.path(home).write_text('memory_max = "4G"\ncpu_quota = "100%"\n', encoding="utf-8")

        res = resources.apply(
            home,
            platform="linux",
            which=_fake_which(),
            runner=runner,
            cgroup_root=cg_root,
            proc_cgroup=proc_cg,
            uid=1000,
        )
        assert res["status"] == resources.STATUS_UNENFORCED
        assert res["configured"] is True
        assert res["enforced"] is False
        assert res["backend"] is None
        assert res["reason"] is not None
        assert "cpu" in res["reason"] and "memory" in res["reason"]
        assert runner.calls == []
        marker = json.loads(resources.state_path(home).read_text(encoding="utf-8"))
        assert marker["enforced"] is False

    def test_linux_apply_handles_missing_systemd_binaries(self, tmp_path: Path):
        home = tmp_path / "home"
        home.mkdir()
        cg_root, proc_cg = _make_cgroup_tree(tmp_path, uid=1000)
        runner = FakeRunner()
        resources.path(home).write_text("tasks_max = 128\n", encoding="utf-8")

        res = resources.apply(
            home,
            platform="linux",
            which=_fake_which({"systemctl": "/usr/bin/systemctl"}),
            runner=runner,
            cgroup_root=cg_root,
            proc_cgroup=proc_cg,
            uid=1000,
        )
        assert res["status"] == resources.STATUS_UNENFORCED
        assert res["enforced"] is False
        assert res["reason"] is not None and "systemd-run" in res["reason"]
        assert runner.calls == []

    def test_linux_apply_handles_systemctl_failure(self, tmp_path: Path):
        home = tmp_path / "home"
        home.mkdir()
        cg_root, proc_cg = _make_cgroup_tree(tmp_path, uid=1000)
        runner = FakeRunner(rc=1, stderr="Failed to connect to bus: No medium found\n")
        resources.path(home).write_text('memory_max = "4G"\n', encoding="utf-8")

        res = resources.apply(
            home,
            platform="linux",
            which=_fake_which(),
            runner=runner,
            cgroup_root=cg_root,
            proc_cgroup=proc_cg,
            uid=1000,
        )
        assert res["status"] == resources.STATUS_UNENFORCED
        assert res["configured"] is True
        assert res["enforced"] is False
        assert res["backend"] is None
        assert res["reason"] is not None
        assert "rc=1" in res["reason"] and "Failed to connect to bus" in res["reason"]
        marker = json.loads(resources.state_path(home).read_text(encoding="utf-8"))
        assert marker["enforced"] is False
        assert "Failed to connect to bus" in marker["reason"]

    def test_apply_invalid_config_never_raises(self, tmp_path: Path):
        home = tmp_path / "home"
        home.mkdir()
        runner = FakeRunner()
        resources.path(home).write_text("tasks_max = -5\n", encoding="utf-8")

        res = resources.apply(home, platform="linux", which=_fake_which(), runner=runner)
        assert set(res) == CANONICAL_KEYS
        assert res["status"] == resources.STATUS_INVALID
        assert res["configured"] is False
        assert res["enforced"] is False
        assert res["backend"] is None
        assert res["slice"] is None
        assert res["limits"] == {}
        assert res["reason"] is not None and "tasks_max" in res["reason"]
        assert runner.calls == []

    def test_macos_enforces_nothing_and_removes_stale_marker(self, tmp_path: Path):
        home = tmp_path / "home"
        home.mkdir()
        resources.path(home).write_text('memory_max = "8G"\ntasks_max = 512\n', encoding="utf-8")
        stale_marker = resources.state_path(home)
        stale_marker.parent.mkdir(parents=True, exist_ok=True)
        stale_marker.write_text('{"enforced": true}\n', encoding="utf-8")

        def fail_runner(*_args: Any, **_kwargs: Any) -> tuple[int, str, str]:
            raise AssertionError("macOS must never invoke runner")

        res = resources.apply(
            home,
            platform="darwin",
            which=_fake_which(),
            runner=fail_runner,
        )
        assert set(res) == CANONICAL_KEYS
        assert res["status"] == resources.STATUS_UNENFORCED
        assert res["configured"] is True
        assert res["enforced"] is False
        assert res["backend"] is None
        assert res["slice"] is None
        assert res["limits"] == {"memory_max": "8G", "tasks_max": 512}
        assert res["reason"] == "macOS does not support cgroups; limits are configured, unenforced"
        assert not stale_marker.exists()

    def test_other_non_linux_platform_unenforced(self, tmp_path: Path):
        home = tmp_path / "home"
        home.mkdir()
        resources.path(home).write_text('memory_max = "4G"\n', encoding="utf-8")
        runner = FakeRunner()

        res = resources.apply(home, platform="freebsd14", which=_fake_which(), runner=runner)
        assert res["status"] == resources.STATUS_UNENFORCED
        assert res["configured"] is True
        assert res["enforced"] is False
        assert res["backend"] is None
        assert res["slice"] is None
        assert res["reason"] is not None and "freebsd14" in res["reason"]
        assert runner.calls == []


# ---------------------------------------------------------------------------
# workload_scope_prefix() & note_unenforced()
# ---------------------------------------------------------------------------


class TestScopePrefixAndNoteUnenforced:
    def test_workload_scope_prefix_linux_enforced_and_kind_sanitized(self, tmp_path: Path):
        home = tmp_path / "home"
        home.mkdir()
        cg_root, proc_cg = _make_cgroup_tree(tmp_path, uid=1000)
        boot_id_path, runtime_dir = _make_manager_env(tmp_path)
        runner = FakeRunner()
        resources.path(home).write_text('memory_max = "8G"\n', encoding="utf-8")

        prefix = resources.workload_scope_prefix(
            home,
            kind="Claude_Worker/1!",
            platform="linux",
            which=_fake_which(),
            runner=runner,
            cgroup_root=cg_root,
            proc_cgroup=proc_cg,
            boot_id_path=boot_id_path,
            runtime_dir=runtime_dir,
            uid=1000,
        )
        assert prefix[:6] == [
            "/usr/bin/systemd-run",
            "--user",
            "--scope",
            f"--slice={resources.slice_name(home)}",
            "--collect",
            "--quiet",
        ]
        assert re.fullmatch(r"--unit=cluster-claude-worker-1-[0-9a-f]{8}", prefix[6])
        assert prefix[7] == "--"
        assert len(prefix) == 8

        # Weird/empty kind falls back to "workload"
        prefix2 = resources.workload_scope_prefix(
            home,
            kind="!!!",
            platform="linux",
            which=_fake_which(),
            runner=runner,
            cgroup_root=cg_root,
            proc_cgroup=proc_cg,
            boot_id_path=boot_id_path,
            runtime_dir=runtime_dir,
            uid=1000,
        )
        assert re.fullmatch(r"--unit=cluster-workload-[0-9a-f]{8}", prefix2[6])
        # Second call hit the apply() cache -> still only 1 systemctl invocation
        assert len(runner.calls) == 1

    def test_workload_scope_prefix_macos_unconfigured_and_unenforced(self, tmp_path: Path):
        home = tmp_path / "home"
        home.mkdir()
        cg_root, proc_cg = _make_cgroup_tree(tmp_path, uid=1000)
        boot_id_path, runtime_dir = _make_manager_env(tmp_path)
        runner = FakeRunner()

        # Unconfigured -> []
        assert (
            resources.workload_scope_prefix(
                home,
                platform="linux",
                which=_fake_which(),
                runner=runner,
                cgroup_root=cg_root,
                proc_cgroup=proc_cg,
                boot_id_path=boot_id_path,
                runtime_dir=runtime_dir,
                uid=1000,
            )
            == []
        )

        # Configured on macOS -> []
        resources.path(home).write_text('memory_max = "4G"\n', encoding="utf-8")
        assert (
            resources.workload_scope_prefix(
                home, platform="darwin", which=_fake_which(), runner=runner
            )
            == []
        )

        # Configured on Linux but unenforced (systemctl fails) -> []
        failing = FakeRunner(rc=1, stderr="bus error")
        assert (
            resources.workload_scope_prefix(
                home,
                platform="linux",
                which=_fake_which(),
                runner=failing,
                cgroup_root=cg_root,
                proc_cgroup=proc_cg,
                boot_id_path=boot_id_path,
                runtime_dir=runtime_dir,
                uid=1000,
            )
            == []
        )

    def test_note_unenforced_preserves_hash_and_slice_and_never_raises(self, tmp_path: Path):
        home = tmp_path / "home"
        home.mkdir()
        cg_root, proc_cg = _make_cgroup_tree(tmp_path, uid=1000)
        boot_id_path, runtime_dir = _make_manager_env(tmp_path)
        runner = FakeRunner()
        resources.path(home).write_text('memory_max = "8G"\n', encoding="utf-8")

        resources.apply(
            home,
            platform="linux",
            which=_fake_which(),
            runner=runner,
            cgroup_root=cg_root,
            proc_cgroup=proc_cg,
            boot_id_path=boot_id_path,
            runtime_dir=runtime_dir,
            uid=1000,
        )
        before = json.loads(resources.state_path(home).read_text(encoding="utf-8"))
        assert before["enforced"] is True

        resources.note_unenforced(
            home,
            "systemd-run scope launch failed",
            boot_id_path=boot_id_path,
            runtime_dir=runtime_dir,
            cgroup_root=cg_root,
            proc_cgroup=proc_cg,
            uid=1000,
        )
        after = json.loads(resources.state_path(home).read_text(encoding="utf-8"))
        assert after["enforced"] is False
        assert after["reason"] == "systemd-run scope launch failed"
        assert after["config_hash"] == before["config_hash"]
        assert after["slice"] == before["slice"]
        assert after["scope_error"]["reason"] == "systemd-run scope launch failed"
        assert after["scope_error"]["config_hash"] == before["config_hash"]
        assert after["scope_error"]["slice"] == before["slice"]
        assert after["scope_error"]["boot_id"] == before["boot_id"]
        assert after["scope_error"]["manager_id"] == before["manager_id"]

        # inspect() reflects the noted reason
        status = resources.inspect(
            home,
            platform="linux",
            which=_fake_which(),
            cgroup_root=cg_root,
            proc_cgroup=proc_cg,
            boot_id_path=boot_id_path,
            runtime_dir=runtime_dir,
            uid=1000,
        )
        assert status["status"] == resources.STATUS_UNENFORCED
        assert status["reason"] == "systemd-run scope launch failed"

        # note_unenforced never raises even if run dir is blocked by a file
        blocked_home = tmp_path / "blocked"
        blocked_home.mkdir()
        (blocked_home / "run").write_text("not a directory", encoding="utf-8")
        resources.note_unenforced(blocked_home, "cannot write")


# ---------------------------------------------------------------------------
# Strictly read-only inspect()
# ---------------------------------------------------------------------------


class TestInspect:
    def test_inspect_never_writes_files_or_spawns_subprocesses(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        home = tmp_path / "home"
        home.mkdir()
        cg_root, proc_cg = _make_cgroup_tree(tmp_path, uid=1000)

        def forbid_subprocess(*_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError("inspect() must never call subprocess.run")

        monkeypatch.setattr(subprocess, "run", forbid_subprocess)

        # 1. Unconfigured
        r_unconf = resources.inspect(
            home, platform="linux", which=_fake_which(), cgroup_root=cg_root, proc_cgroup=proc_cg
        )
        assert set(r_unconf) == CANONICAL_KEYS
        assert r_unconf["status"] == resources.STATUS_UNCONFIGURED
        assert not (home / "run").exists()

        # 2. Invalid
        resources.path(home).write_text("memory_max = 0\n", encoding="utf-8")
        r_invalid = resources.inspect(
            home, platform="linux", which=_fake_which(), cgroup_root=cg_root, proc_cgroup=proc_cg
        )
        assert r_invalid["status"] == resources.STATUS_INVALID
        assert r_invalid["configured"] is False
        assert r_invalid["enforced"] is False
        assert r_invalid["reason"] is not None
        assert not (home / "run").exists()

        # 3. Configured on macOS
        resources.path(home).write_text('memory_max = "8G"\n', encoding="utf-8")
        r_mac = resources.inspect(home, platform="darwin", which=_fake_which())
        assert r_mac["status"] == resources.STATUS_UNENFORCED
        assert r_mac["configured"] is True
        assert r_mac["enforced"] is False
        assert r_mac["backend"] is None
        assert r_mac["slice"] is None
        assert (
            r_mac["reason"]
            == "macOS does not support cgroups; limits are configured, unenforced"
        )
        assert not (home / "run").exists()

        # 4. Configured on other non-Linux
        r_win = resources.inspect(home, platform="win32", which=_fake_which())
        assert r_win["status"] == resources.STATUS_UNENFORCED
        assert r_win["backend"] is None and r_win["slice"] is None

        # 5. Configured on Linux, missing marker -> not yet applied
        r_no_marker = resources.inspect(
            home,
            platform="linux",
            which=_fake_which(),
            cgroup_root=cg_root,
            proc_cgroup=proc_cg,
            uid=1000,
        )
        assert r_no_marker["status"] == resources.STATUS_UNENFORCED
        assert r_no_marker["reason"] == "slice limits not yet applied by supervisor"
        assert not (home / "run").exists()

        # 6. Configured on Linux, missing systemd-run
        r_no_bin = resources.inspect(
            home,
            platform="linux",
            which=_fake_which({"systemctl": "/usr/bin/systemctl"}),
            cgroup_root=cg_root,
            proc_cgroup=proc_cg,
            uid=1000,
        )
        assert r_no_bin["status"] == resources.STATUS_UNENFORCED
        assert r_no_bin["reason"] is not None and "systemd-run" in r_no_bin["reason"]

        # 7. Configured on Linux, missing controller delegation
        cg_limited, proc_limited = _make_cgroup_tree(
            tmp_path / "lim", uid=1000, user_controllers="cpu pids\n"
        )
        r_no_ctrl = resources.inspect(
            home,
            platform="linux",
            which=_fake_which(),
            cgroup_root=cg_limited,
            proc_cgroup=proc_limited,
            uid=1000,
        )
        assert r_no_ctrl["status"] == resources.STATUS_UNENFORCED
        assert r_no_ctrl["reason"] is not None and "memory" in r_no_ctrl["reason"]

    def test_inspect_linux_enforced_mismatched_and_failed_markers(self, tmp_path: Path):
        home = tmp_path / "home"
        home.mkdir()
        cg_root, proc_cg = _make_cgroup_tree(tmp_path, uid=1000)
        boot_id_path, runtime_dir = _make_manager_env(tmp_path)
        runner = FakeRunner()
        resources.path(home).write_text('memory_max = "8G"\n', encoding="utf-8")

        # Apply -> inspect reports enforced
        resources.apply(
            home,
            platform="linux",
            which=_fake_which(),
            runner=runner,
            cgroup_root=cg_root,
            proc_cgroup=proc_cg,
            boot_id_path=boot_id_path,
            runtime_dir=runtime_dir,
            uid=1000,
        )
        r_enf = resources.inspect(
            home,
            platform="linux",
            which=_fake_which(),
            cgroup_root=cg_root,
            proc_cgroup=proc_cg,
            boot_id_path=boot_id_path,
            runtime_dir=runtime_dir,
            uid=1000,
        )
        assert r_enf["status"] == resources.STATUS_ENFORCED
        assert r_enf["enforced"] is True
        assert r_enf["backend"] == resources.BACKEND_SYSTEMD
        assert r_enf["slice"] == resources.slice_name(home)
        assert r_enf["reason"] is None

        # Change config without re-applying -> config_hash mismatch
        resources.path(home).write_text('memory_max = "16G"\n', encoding="utf-8")
        r_stale = resources.inspect(
            home,
            platform="linux",
            which=_fake_which(),
            cgroup_root=cg_root,
            proc_cgroup=proc_cg,
            boot_id_path=boot_id_path,
            runtime_dir=runtime_dir,
            uid=1000,
        )
        assert r_stale["status"] == resources.STATUS_UNENFORCED
        assert r_stale["enforced"] is False
        assert r_stale["reason"] == "slice limits not yet applied by supervisor"

        # Apply fails -> inspect reports marker reason
        failing = FakeRunner(rc=1, stderr="Permission denied")
        resources.apply(
            home,
            platform="linux",
            which=_fake_which(),
            runner=failing,
            cgroup_root=cg_root,
            proc_cgroup=proc_cg,
            boot_id_path=boot_id_path,
            runtime_dir=runtime_dir,
            uid=1000,
        )
        r_fail = resources.inspect(
            home,
            platform="linux",
            which=_fake_which(),
            cgroup_root=cg_root,
            proc_cgroup=proc_cg,
            boot_id_path=boot_id_path,
            runtime_dir=runtime_dir,
            uid=1000,
        )
        assert r_fail["status"] == resources.STATUS_UNENFORCED
        assert r_fail["reason"] is not None and "Permission denied" in r_fail["reason"]


# ---------------------------------------------------------------------------
# User-manager lifetime binding, pending_clear preservation, and scope_error
# ---------------------------------------------------------------------------


class TestLifetimeAndErrorPreservation:
    def test_current_manager_identity_socket_cgroup_fallback_and_missing(self, tmp_path: Path):
        cg_root, proc_cg = _make_cgroup_tree(tmp_path, uid=1000)
        boot_id_path, runtime_dir = _make_manager_env(tmp_path, boot_id="boot-abc")

        boot_id, mgr_id = resources.current_manager_identity(
            boot_id_path=boot_id_path,
            runtime_dir=runtime_dir,
            cgroup_root=cg_root,
            proc_cgroup=proc_cg,
            uid=1000,
        )
        assert boot_id == "boot-abc"
        assert mgr_id is not None and mgr_id.startswith("sock:")

        # Missing socket -> falls back to user@<uid>.service cgroup directory
        (runtime_dir / "systemd" / "private").unlink()
        boot_id2, mgr_id2 = resources.current_manager_identity(
            boot_id_path=boot_id_path,
            runtime_dir=runtime_dir,
            cgroup_root=cg_root,
            proc_cgroup=proc_cg,
            uid=1000,
        )
        assert boot_id2 == "boot-abc"
        assert mgr_id2 is not None and mgr_id2.startswith("cg:")

        # Missing both socket and cgroup dir + missing boot_id -> (None, None)
        boot_id3, mgr_id3 = resources.current_manager_identity(
            boot_id_path=tmp_path / "no-boot-id",
            runtime_dir=tmp_path / "no-runtime",
            cgroup_root=tmp_path / "no-cgroup",
            proc_cgroup=tmp_path / "no-proc",
            uid=1000,
        )
        assert boot_id3 is None
        assert mgr_id3 is None

    def test_previous_boot_id_invalidates_marker_and_forces_reapply(self, tmp_path: Path):
        home = tmp_path / "home"
        home.mkdir()
        cg_root, proc_cg = _make_cgroup_tree(tmp_path, uid=1000)
        boot_id_path, runtime_dir = _make_manager_env(tmp_path, boot_id="boot-0001")
        runner = FakeRunner()
        resources.path(home).write_text('memory_max = "8G"\n', encoding="utf-8")

        # Initial apply on boot-0001
        r1 = resources.apply(
            home,
            platform="linux",
            which=_fake_which(),
            runner=runner,
            cgroup_root=cg_root,
            proc_cgroup=proc_cg,
            boot_id_path=boot_id_path,
            runtime_dir=runtime_dir,
            uid=1000,
        )
        assert r1["status"] == resources.STATUS_ENFORCED
        assert len(runner.calls) == 1

        # Simulate host reboot: boot_id changes, marker keeps matching config_hash & slice
        boot_id_path.write_text("boot-0002\n", encoding="utf-8")
        inspected_stale = resources.inspect(
            home,
            platform="linux",
            which=_fake_which(),
            cgroup_root=cg_root,
            proc_cgroup=proc_cg,
            boot_id_path=boot_id_path,
            runtime_dir=runtime_dir,
            uid=1000,
        )
        assert inspected_stale["status"] == resources.STATUS_UNENFORCED
        assert inspected_stale["enforced"] is False
        assert inspected_stale["reason"] is not None
        assert "previous boot" in inspected_stale["reason"]
        assert str(boot_id_path) not in inspected_stale["reason"]
        assert str(runtime_dir) not in inspected_stale["reason"]

        # apply() must re-run systemctl set-property and update boot_id/manager_id
        r2 = resources.apply(
            home,
            platform="linux",
            which=_fake_which(),
            runner=runner,
            cgroup_root=cg_root,
            proc_cgroup=proc_cg,
            boot_id_path=boot_id_path,
            runtime_dir=runtime_dir,
            uid=1000,
        )
        assert r2["status"] == resources.STATUS_ENFORCED
        assert len(runner.calls) == 2

        marker = json.loads(resources.state_path(home).read_text(encoding="utf-8"))
        assert marker["boot_id"] == "boot-0002"

        # Now inspect() reports enforced again
        inspected_ok = resources.inspect(
            home,
            platform="linux",
            which=_fake_which(),
            cgroup_root=cg_root,
            proc_cgroup=proc_cg,
            boot_id_path=boot_id_path,
            runtime_dir=runtime_dir,
            uid=1000,
        )
        assert inspected_ok["status"] == resources.STATUS_ENFORCED
        assert inspected_ok["enforced"] is True

    def test_previous_manager_id_without_reboot_invalidates_marker(self, tmp_path: Path):
        home = tmp_path / "home"
        home.mkdir()
        cg_root, proc_cg = _make_cgroup_tree(tmp_path, uid=1000)
        boot_id_path, runtime_dir = _make_manager_env(tmp_path, boot_id="boot-same")
        runner = FakeRunner()
        resources.path(home).write_text('memory_max = "4G"\n', encoding="utf-8")

        resources.apply(
            home,
            platform="linux",
            which=_fake_which(),
            runner=runner,
            cgroup_root=cg_root,
            proc_cgroup=proc_cg,
            boot_id_path=boot_id_path,
            runtime_dir=runtime_dir,
            uid=1000,
        )
        before = json.loads(resources.state_path(home).read_text(encoding="utf-8"))
        assert len(runner.calls) == 1

        # Simulate systemd --user restart without reboot: same boot_id, new private socket
        _recreate_manager_socket(runtime_dir)
        inspected_stale = resources.inspect(
            home,
            platform="linux",
            which=_fake_which(),
            cgroup_root=cg_root,
            proc_cgroup=proc_cg,
            boot_id_path=boot_id_path,
            runtime_dir=runtime_dir,
            uid=1000,
        )
        assert inspected_stale["status"] == resources.STATUS_UNENFORCED
        assert inspected_stale["enforced"] is False
        assert inspected_stale["reason"] is not None
        assert "user-manager" in inspected_stale["reason"]
        assert str(runtime_dir) not in inspected_stale["reason"]

        # apply() re-runs set-property and updates manager_id
        r2 = resources.apply(
            home,
            platform="linux",
            which=_fake_which(),
            runner=runner,
            cgroup_root=cg_root,
            proc_cgroup=proc_cg,
            boot_id_path=boot_id_path,
            runtime_dir=runtime_dir,
            uid=1000,
        )
        assert r2["status"] == resources.STATUS_ENFORCED
        assert len(runner.calls) == 2
        after = json.loads(resources.state_path(home).read_text(encoding="utf-8"))
        assert after["boot_id"] == before["boot_id"]
        assert after["manager_id"] != before["manager_id"]

    def test_legacy_marker_without_lifetime_ids_is_not_trusted(self, tmp_path: Path):
        home = tmp_path / "home"
        home.mkdir()
        cg_root, proc_cg = _make_cgroup_tree(tmp_path, uid=1000)
        boot_id_path, runtime_dir = _make_manager_env(tmp_path, boot_id="boot-legacy")
        runner = FakeRunner()
        resources.path(home).write_text('memory_max = "4G"\n', encoding="utf-8")
        lim = resources.load(home)

        marker_path = resources.state_path(home)
        marker_path.parent.mkdir(parents=True, exist_ok=True)
        marker_path.write_text(
            json.dumps(
                {
                    "enforced": True,
                    "config_hash": lim.config_hash(),
                    "slice": resources.slice_name(home),
                    "limits": lim.as_dict(),
                    "ts": 1.0,
                    "reason": None,
                }
            )
            + "\n",
            encoding="utf-8",
        )

        insp = resources.inspect(
            home,
            platform="linux",
            which=_fake_which(),
            cgroup_root=cg_root,
            proc_cgroup=proc_cg,
            boot_id_path=boot_id_path,
            runtime_dir=runtime_dir,
            uid=1000,
        )
        assert insp["status"] == resources.STATUS_UNENFORCED
        assert insp["enforced"] is False

        applied = resources.apply(
            home,
            platform="linux",
            which=_fake_which(),
            runner=runner,
            cgroup_root=cg_root,
            proc_cgroup=proc_cg,
            boot_id_path=boot_id_path,
            runtime_dir=runtime_dir,
            uid=1000,
        )
        assert applied["status"] == resources.STATUS_ENFORCED
        assert len(runner.calls) == 1

    def test_failed_clear_preserves_marker_retries_and_drops_on_stale_lifetime(
        self, tmp_path: Path
    ):
        home = tmp_path / "home"
        home.mkdir()
        cg_root, proc_cg = _make_cgroup_tree(tmp_path, uid=1000)
        boot_id_path, runtime_dir = _make_manager_env(tmp_path, boot_id="boot-clear-1")
        ok_runner = FakeRunner()
        resources.path(home).write_text('memory_max = "8G"\n', encoding="utf-8")

        # Apply limits in current lifetime
        resources.apply(
            home,
            platform="linux",
            which=_fake_which(),
            runner=ok_runner,
            cgroup_root=cg_root,
            proc_cgroup=proc_cg,
            boot_id_path=boot_id_path,
            runtime_dir=runtime_dir,
            uid=1000,
        )
        applied_marker = json.loads(resources.state_path(home).read_text(encoding="utf-8"))
        assert applied_marker["enforced"] is True

        # Remove resources.toml while systemctl clear fails (rc != 0)
        resources.path(home).unlink()
        fail_runner = FakeRunner(rc=1, stderr="bus temporarily unavailable")
        res_fail = resources.apply(
            home,
            platform="linux",
            which=_fake_which(),
            runner=fail_runner,
            cgroup_root=cg_root,
            proc_cgroup=proc_cg,
            boot_id_path=boot_id_path,
            runtime_dir=runtime_dir,
            uid=1000,
        )
        assert res_fail["status"] == resources.STATUS_UNCONFIGURED
        assert len(fail_runner.calls) == 1
        assert resources.state_path(home).is_file()
        pending = json.loads(resources.state_path(home).read_text(encoding="utf-8"))
        assert pending["pending_clear"] is True
        assert "bus temporarily unavailable" in pending["clear_error"]
        assert pending["slice"] == applied_marker["slice"]
        assert pending["boot_id"] == applied_marker["boot_id"]
        assert pending["manager_id"] == applied_marker["manager_id"]

        # Missing systemctl also keeps pending_clear marker intact
        resources.apply(
            home,
            platform="linux",
            which=_fake_which({}),
            runner=fail_runner,
            cgroup_root=cg_root,
            proc_cgroup=proc_cg,
            boot_id_path=boot_id_path,
            runtime_dir=runtime_dir,
            uid=1000,
        )
        assert resources.state_path(home).is_file()
        pending_missing = json.loads(resources.state_path(home).read_text(encoding="utf-8"))
        assert pending_missing["pending_clear"] is True
        assert "systemctl" in pending_missing["clear_error"]

        # Next apply() with healthy systemctl retries clearing and removes marker on rc == 0
        retry_runner = FakeRunner()
        res_ok = resources.apply(
            home,
            platform="linux",
            which=_fake_which(),
            runner=retry_runner,
            cgroup_root=cg_root,
            proc_cgroup=proc_cg,
            boot_id_path=boot_id_path,
            runtime_dir=runtime_dir,
            uid=1000,
        )
        assert res_ok["status"] == resources.STATUS_UNCONFIGURED
        assert len(retry_runner.calls) == 1
        assert "MemoryMax=" in retry_runner.calls[0][0]
        assert not resources.state_path(home).exists()

        # Stale marker from a previous boot/manager is removed WITHOUT calling systemctl
        resources.path(home).write_text('memory_max = "4G"\n', encoding="utf-8")
        resources.apply(
            home,
            platform="linux",
            which=_fake_which(),
            runner=ok_runner,
            cgroup_root=cg_root,
            proc_cgroup=proc_cg,
            boot_id_path=boot_id_path,
            runtime_dir=runtime_dir,
            uid=1000,
        )
        resources.path(home).unlink()
        boot_id_path.write_text("boot-clear-2\n", encoding="utf-8")
        no_call_runner = FakeRunner()
        res_reboot = resources.apply(
            home,
            platform="linux",
            which=_fake_which(),
            runner=no_call_runner,
            cgroup_root=cg_root,
            proc_cgroup=proc_cg,
            boot_id_path=boot_id_path,
            runtime_dir=runtime_dir,
            uid=1000,
        )
        assert res_reboot["status"] == resources.STATUS_UNCONFIGURED
        assert no_call_runner.calls == []
        assert not resources.state_path(home).exists()

    def test_note_unenforced_persists_across_apply_until_cleared(self, tmp_path: Path):
        home = tmp_path / "home"
        home.mkdir()
        cg_root, proc_cg = _make_cgroup_tree(tmp_path, uid=1000)
        boot_id_path, runtime_dir = _make_manager_env(tmp_path, boot_id="boot-scope-1")
        runner = FakeRunner()
        resources.path(home).write_text('memory_max = "8G"\n', encoding="utf-8")

        common: dict[str, Any] = {
            "platform": "linux",
            "which": _fake_which(),
            "cgroup_root": cg_root,
            "proc_cgroup": proc_cg,
            "boot_id_path": boot_id_path,
            "runtime_dir": runtime_dir,
            "uid": 1000,
        }

        # Apply succeeds initially
        r1 = resources.apply(home, runner=runner, **common)
        assert r1["status"] == resources.STATUS_ENFORCED
        assert len(runner.calls) == 1

        # Workload spawn fails under systemd-run -> note_unenforced records scope_error
        resources.note_unenforced(
            home,
            "systemd-run failed: Failed to connect to bus",
            boot_id_path=boot_id_path,
            runtime_dir=runtime_dir,
            cgroup_root=cg_root,
            proc_cgroup=proc_cg,
            uid=1000,
        )

        # Next supervisor tick (apply with force=False) MUST NOT erase scope_error!
        r_tick = resources.apply(home, runner=runner, **common)
        assert r_tick["status"] == resources.STATUS_UNENFORCED
        assert r_tick["enforced"] is False
        assert r_tick["reason"] == "systemd-run failed: Failed to connect to bus"
        assert len(runner.calls) == 1

        insp_tick = resources.inspect(home, **common)
        assert insp_tick["status"] == resources.STATUS_UNENFORCED
        assert insp_tick["reason"] == "systemd-run failed: Failed to connect to bus"

        # note_enforced_scope() clears scope_error and restores enforced=True
        resources.note_enforced_scope(
            home,
            boot_id_path=boot_id_path,
            runtime_dir=runtime_dir,
            cgroup_root=cg_root,
            proc_cgroup=proc_cg,
            uid=1000,
        )
        insp_restored = resources.inspect(home, **common)
        assert insp_restored["status"] == resources.STATUS_ENFORCED
        assert insp_restored["enforced"] is True
        assert insp_restored["reason"] is None

        # Config change also clears a recorded scope_error on next apply()
        resources.note_unenforced(
            home,
            "systemd-run failed: transient error",
            boot_id_path=boot_id_path,
            runtime_dir=runtime_dir,
            cgroup_root=cg_root,
            proc_cgroup=proc_cg,
            uid=1000,
        )
        assert (
            resources.apply(home, runner=runner, **common)["status"]
            == resources.STATUS_UNENFORCED
        )
        resources.path(home).write_text('memory_max = "16G"\n', encoding="utf-8")
        r_changed = resources.apply(home, runner=runner, **common)
        assert r_changed["status"] == resources.STATUS_ENFORCED
        assert len(runner.calls) == 2
        assert resources.inspect(home, **common)["status"] == resources.STATUS_ENFORCED

    def test_transient_scope_error_retries_and_recovers_end_to_end(self, tmp_path: Path):
        """End-to-end spawn recovery without calling note_enforced_scope() directly:
        a transient systemd-run failure falls back plain once, subsequent spawns retry
        the --slice prefix, and a successful scoped spawn restores status='enforced'."""
        home = tmp_path / "home"
        home.mkdir()
        cg_root, proc_cg = _make_cgroup_tree(tmp_path, uid=1000)
        boot_id_path, runtime_dir = _make_manager_env(tmp_path, boot_id="boot-retry-1")
        runner = FakeRunner()
        resources.path(home).write_text('memory_max = "8G"\n', encoding="utf-8")

        sd_run = tmp_path / "sbin" / "systemd-run"
        sd_run.parent.mkdir(parents=True, exist_ok=True)
        sd_run.write_text(
            '#!/bin/sh\necho "Failed to connect to bus: No medium found" >&2\nexit 1\n',
            encoding="utf-8",
        )
        sd_run.chmod(0o755)

        which = _fake_which(
            {"systemctl": "/usr/bin/systemctl", "systemd-run": str(sd_run)}
        )
        common: dict[str, Any] = {
            "platform": "linux",
            "which": which,
            "cgroup_root": cg_root,
            "proc_cgroup": proc_cg,
            "boot_id_path": boot_id_path,
            "runtime_dir": runtime_dir,
            "uid": 1000,
        }

        # 1. Apply limits -> enforced
        applied = resources.apply(home, runner=runner, **common)
        assert applied["status"] == resources.STATUS_ENFORCED
        assert applied["enforced"] is True
        assert resources.inspect(home, **common)["status"] == resources.STATUS_ENFORCED

        # 2. First popen_scoped with failing systemd-run -> falls back plain ONCE
        runs_log = tmp_path / "runs.log"
        log1 = tmp_path / "spawn1.log"
        proc1 = resources.popen_scoped(
            home,
            plain_argv=["sh", "-c", f'echo spawn1 >> "{runs_log}"'],
            plain_env=dict(os.environ),
            log_path=log1,
            log_mode="wb",
            kind="worker",
            runner=runner,
            **common,
        )
        assert proc1.wait(timeout=5.0) == 0
        assert runs_log.read_text(encoding="utf-8").splitlines() == ["spawn1"]

        # inspect() and apply() both report configured, unenforced while scope_error is active
        insp_fail = resources.inspect(home, **common)
        assert insp_fail["status"] == resources.STATUS_UNENFORCED
        assert insp_fail["enforced"] is False
        assert insp_fail["reason"] is not None and "Failed to connect to bus" in insp_fail["reason"]
        assert (
            resources.apply(home, runner=runner, **common)["status"]
            == resources.STATUS_UNENFORCED
        )

        # workload_scope_prefix() STILL returns --slice=<slice> so the next spawn retries
        expected_slice = resources.slice_name(home)
        retry_prefix = resources.workload_scope_prefix(home, kind="worker", runner=runner, **common)
        assert retry_prefix[:4] == [str(sd_run), "--user", "--scope", f"--slice={expected_slice}"]

        # 3. Replace systemd-run with a working stub that logs its args and execs the target
        sd_args_log = tmp_path / "sd-args.log"
        sd_run.write_text(
            f'#!/bin/sh\necho "$@" >> "{sd_args_log}"\n'
            'while [ "$1" != "--" ]; do shift; done; shift; exec "$@"\n',
            encoding="utf-8",
        )
        sd_run.chmod(0o755)

        log2 = tmp_path / "spawn2.log"
        proc2 = resources.popen_scoped(
            home,
            plain_argv=["sh", "-c", f'echo spawn2 >> "{runs_log}"'],
            plain_env=dict(os.environ),
            log_path=log2,
            log_mode="wb",
            kind="worker",
            runner=runner,
            **common,
        )
        assert proc2.wait(timeout=5.0) == 0
        assert runs_log.read_text(encoding="utf-8").splitlines() == ["spawn1", "spawn2"]
        sd_lines = sd_args_log.read_text(encoding="utf-8").splitlines()
        assert len(sd_lines) == 1
        assert f"--slice={expected_slice}" in sd_lines[0]

        # Successful scoped spawn automatically clears scope_error and restores enforced
        insp_recovered = resources.inspect(home, **common)
        assert insp_recovered["status"] == resources.STATUS_ENFORCED
        assert insp_recovered["enforced"] is True
        assert insp_recovered["reason"] is None
        assert resources.apply(home, runner=runner, **common)["status"] == resources.STATUS_ENFORCED

    def test_invalid_config_fails_safe_while_slice_applied_and_drops_on_lifetime_change(
        self, tmp_path: Path
    ):
        """A typo in resources.toml makes apply()/inspect() report 'invalid' while keeping
        new workloads inside the already-applied slice until boot_id or manager_id changes."""
        home = tmp_path / "home"
        home.mkdir()
        cg_root, proc_cg = _make_cgroup_tree(tmp_path, uid=1000)
        boot_id_path, runtime_dir = _make_manager_env(tmp_path, boot_id="boot-typo-1")
        runner = FakeRunner()
        resources.path(home).write_text(
            'memory_max = "8G"\ncpu_quota = "200%"\n', encoding="utf-8"
        )

        common: dict[str, Any] = {
            "platform": "linux",
            "which": _fake_which(),
            "cgroup_root": cg_root,
            "proc_cgroup": proc_cg,
            "boot_id_path": boot_id_path,
            "runtime_dir": runtime_dir,
            "uid": 1000,
        }

        # Apply valid limits
        r_ok = resources.apply(home, runner=runner, **common)
        assert r_ok["status"] == resources.STATUS_ENFORCED
        expected_slice = resources.slice_name(home)
        marker_before = json.loads(resources.state_path(home).read_text(encoding="utf-8"))
        assert marker_before["slice_applied"] is True

        # Introduce a typo into resources.toml
        resources.path(home).write_text("memory_max = [unclosed\n", encoding="utf-8")

        # apply() and inspect() both report invalid and preserve the marker
        r_inv = resources.apply(home, runner=runner, **common)
        assert r_inv["status"] == resources.STATUS_INVALID
        assert r_inv["enforced"] is False
        assert r_inv["reason"] is not None
        insp_inv = resources.inspect(home, **common)
        assert insp_inv["status"] == resources.STATUS_INVALID
        assert insp_inv["enforced"] is False
        marker_after = json.loads(resources.state_path(home).read_text(encoding="utf-8"))
        assert marker_after == marker_before

        # workload_scope_prefix() still returns --slice=<slice> for the already-applied slice
        prefix = resources.workload_scope_prefix(home, kind="test", runner=runner, **common)
        assert prefix[:4] == [
            "/usr/bin/systemd-run",
            "--user",
            "--scope",
            f"--slice={expected_slice}",
        ]
        assert prefix[-1] == "--"

        # note_enforced_scope() must never cause inspect()/apply() to report enforced while invalid
        resources.note_enforced_scope(
            home,
            boot_id_path=boot_id_path,
            runtime_dir=runtime_dir,
            cgroup_root=cg_root,
            proc_cgroup=proc_cg,
            uid=1000,
        )
        assert resources.inspect(home, **common)["status"] == resources.STATUS_INVALID
        assert resources.apply(home, runner=runner, **common)["status"] == resources.STATUS_INVALID

        # If delegated controllers for the marker's limits disappear, prefix becomes []
        cg_limited, proc_limited = _make_cgroup_tree(
            tmp_path / "limited", uid=1000, user_controllers="memory\n"
        )
        assert (
            resources.workload_scope_prefix(
                home,
                kind="test",
                platform="linux",
                which=_fake_which(),
                runner=runner,
                cgroup_root=cg_limited,
                proc_cgroup=proc_limited,
                boot_id_path=boot_id_path,
                runtime_dir=runtime_dir,
                uid=1000,
            )
            == []
        )

        # On macOS, invalid config never returns a Linux prefix even if marker exists
        assert (
            resources.workload_scope_prefix(
                home, kind="test", platform="darwin", which=_fake_which(), runner=runner
            )
            == []
        )

        # Once manager_id changes (user-manager restarted), runtime slice is gone -> []
        _recreate_manager_socket(runtime_dir)
        assert resources.workload_scope_prefix(home, kind="test", runner=runner, **common) == []

        # Re-apply under new manager_id, re-introduce typo, then change boot_id -> []
        resources.path(home).write_text('memory_max = "4G"\n', encoding="utf-8")
        assert resources.apply(home, runner=runner, **common)["status"] == resources.STATUS_ENFORCED
        resources.path(home).write_text("tasks_max = -1\n", encoding="utf-8")
        assert (
            resources.workload_scope_prefix(home, kind="test", runner=runner, **common)[:4]
            == [
                "/usr/bin/systemd-run",
                "--user",
                "--scope",
                f"--slice={expected_slice}",
            ]
        )
        boot_id_path.write_text("boot-typo-2\n", encoding="utf-8")
        assert resources.workload_scope_prefix(home, kind="test", runner=runner, **common) == []


class TestStillInSystemdRunAndSlowProbe:
    def test_still_in_systemd_run_proc_checks(self, tmp_path: Path):
        fake_proc = tmp_path / "proc"
        pid_dir = fake_proc / "4242"
        pid_dir.mkdir(parents=True)
        sd_exe = "/usr/bin/systemd-run"
        sl = "cluster-deadbeef.slice"

        # Missing pid directory -> None
        assert resources._still_in_systemd_run(9999, sd_exe, sl, proc_root=fake_proc) is None

        # Entered the slice in cgroup -> False even if cmdline still mentions systemd-run
        (pid_dir / "cgroup").write_text(
            f"0::/user.slice/user-1000.slice/user@1000.service/{sl}/cluster-test-1234.scope\n",
            encoding="utf-8",
        )
        (pid_dir / "cmdline").write_bytes(b"/usr/bin/systemd-run\x00--user\x00")
        assert resources._still_in_systemd_run(4242, sd_exe, sl, proc_root=fake_proc) is False

        # Not yet in slice, still executing systemd-run binary -> True
        (pid_dir / "cgroup").write_text(
            "0::/user.slice/user-1000.slice/user@1000.service/app.slice/cluster-supervisor.service\n",
            encoding="utf-8",
        )
        assert resources._still_in_systemd_run(4242, sd_exe, sl, proc_root=fake_proc) is True

        # Shell wrapper stub executing systemd-run script in argv[1] -> True
        (pid_dir / "cmdline").write_bytes(b"/bin/sh\x00/tmp/sbin/systemd-run\x00--user\x00")
        assert (
            resources._still_in_systemd_run(
                4242, "/tmp/sbin/systemd-run", sl, proc_root=fake_proc
            )
            is True
        )

        # Exec completed into workload (neither exe nor 'systemd-run' in argv[:2]) -> False
        (pid_dir / "cmdline").write_bytes(b"sh\x00-c\x00echo systemd-run\x00")
        assert resources._still_in_systemd_run(4242, sd_exe, sl, proc_root=fake_proc) is False

        # Empty cmdline (zombie/exiting) -> None
        (pid_dir / "cmdline").write_bytes(b"")
        assert resources._still_in_systemd_run(4242, sd_exe, sl, proc_root=fake_proc) is None

    def test_still_in_systemd_run_ps_fallback(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        missing_proc = tmp_path / "no-proc"
        sd_exe = "/tmp/sbin/systemd-run"
        sl = "cluster-deadbeef.slice"

        def _fake_ps(rc: int, out: str):
            def _run(*_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
                return subprocess.CompletedProcess(
                    args=["ps"], returncode=rc, stdout=out, stderr=""
                )
            return _run

        monkeypatch.setattr(subprocess, "run", _fake_ps(0, f"/bin/sh {sd_exe} --user --scope\n"))
        assert resources._still_in_systemd_run(123, sd_exe, sl, proc_root=missing_proc) is True

        monkeypatch.setattr(subprocess, "run", _fake_ps(0, "python3 -m cluster.worker\n"))
        assert resources._still_in_systemd_run(123, sd_exe, sl, proc_root=missing_proc) is False

        monkeypatch.setattr(subprocess, "run", _fake_ps(1, ""))
        assert resources._still_in_systemd_run(123, sd_exe, sl, proc_root=missing_proc) is None

    def test_popen_scoped_catches_slow_systemd_run_failure_and_avoids_premature_enforced(
        self, tmp_path: Path
    ):
        """A systemd-run failure slower than 0.5 s (0.7 s) is still caught and falls back
        once; a hanging systemd-run sleeping past probe_s does NOT clear scope_error; and
        a healthy exec returns quickly without waiting for DEFAULT_SCOPE_PROBE_S."""
        home = tmp_path / "home"
        home.mkdir()
        cg_root, proc_cg = _make_cgroup_tree(tmp_path, uid=1000)
        boot_id_path, runtime_dir = _make_manager_env(tmp_path, boot_id="boot-slow-1")
        runner = FakeRunner()
        resources.path(home).write_text('memory_max = "4G"\n', encoding="utf-8")

        sd_run = tmp_path / "sbin" / "systemd-run"
        sd_run.parent.mkdir(parents=True, exist_ok=True)
        which = _fake_which(
            {"systemctl": "/usr/bin/systemctl", "systemd-run": str(sd_run)}
        )
        common: dict[str, Any] = {
            "platform": "linux",
            "which": which,
            "cgroup_root": cg_root,
            "proc_cgroup": proc_cg,
            "boot_id_path": boot_id_path,
            "runtime_dir": runtime_dir,
            "uid": 1000,
        }

        assert resources.apply(home, runner=runner, **common)["status"] == resources.STATUS_ENFORCED

        # Case 1: slow systemd-run fails after 0.7 s (> old 0.5 s probe)
        sd_run.write_text(
            "#!/bin/sh\n"
            "sleep 0.7\n"
            'echo "Failed to connect to bus: No medium found" >&2\n'
            "exit 1\n",
            encoding="utf-8",
        )
        sd_run.chmod(0o755)

        runs_log = tmp_path / "slow-runs.log"
        proc_fb = resources.popen_scoped(
            home,
            plain_argv=["sh", "-c", f'echo fallback >> "{runs_log}"'],
            plain_env=dict(os.environ),
            log_path=tmp_path / "slow-fail.log",
            log_mode="wb",
            kind="test",
            runner=runner,
            **common,
        )
        assert proc_fb.wait(timeout=5.0) == 0
        assert runs_log.read_text(encoding="utf-8").splitlines() == ["fallback"]
        insp_fail = resources.inspect(home, **common)
        assert insp_fail["status"] == resources.STATUS_UNENFORCED
        assert insp_fail["reason"] is not None and "Failed to connect to bus" in insp_fail["reason"]

        # Case 2: hanging systemd-run sleeps past probe_s without execing ->
        # MUST NOT clear the existing scope_error or report enforced
        sd_run.write_text("#!/bin/sh\nsleep 5\n", encoding="utf-8")
        sd_run.chmod(0o755)

        proc_hang = resources.popen_scoped(
            home,
            plain_argv=["sh", "-c", "sleep 5"],
            plain_env=dict(os.environ),
            log_path=tmp_path / "slow-hang.log",
            log_mode="wb",
            kind="test",
            probe_s=0.2,
            runner=runner,
            **common,
        )
        try:
            insp_still_unenforced = resources.inspect(home, **common)
            assert insp_still_unenforced["status"] == resources.STATUS_UNENFORCED
            assert insp_still_unenforced["enforced"] is False
            assert (
                insp_still_unenforced["reason"] is not None
                and "Failed to connect to bus" in insp_still_unenforced["reason"]
            )
        finally:
            proc_hang.terminate()
            try:
                proc_hang.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                proc_hang.kill()
                proc_hang.wait(timeout=2.0)

        # Case 3: healthy systemd-run that execs a long-running workload returns quickly
        # (well under probe_s) and clears scope_error
        sd_run.write_text(
            '#!/bin/sh\nwhile [ "$1" != "--" ]; do shift; done; shift; exec "$@"\n',
            encoding="utf-8",
        )
        sd_run.chmod(0o755)

        t0 = time.monotonic()
        proc_ok = resources.popen_scoped(
            home,
            plain_argv=["sleep", "10"],
            plain_env=dict(os.environ),
            log_path=tmp_path / "healthy.log",
            log_mode="wb",
            kind="test",
            probe_s=5.0,
            runner=runner,
            **common,
        )
        elapsed = time.monotonic() - t0
        try:
            assert elapsed < 2.5, f"healthy exec probe took too long: {elapsed:.2f}s"
            insp_ok = resources.inspect(home, **common)
            assert insp_ok["status"] == resources.STATUS_ENFORCED
            assert insp_ok["enforced"] is True
            assert insp_ok["reason"] is None
        finally:
            proc_ok.terminate()
            try:
                proc_ok.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                proc_ok.kill()
                proc_ok.wait(timeout=2.0)


def test_default_run_handles_timeout_and_oserror():
    rc_os, out_os, err_os = resources._default_run(
        ["/nonexistent/cluster-resources-binary-xyz"], timeout=5.0
    )
    assert rc_os == 127
    assert out_os == ""
    assert err_os

    rc_to, _, err_to = resources._default_run(
        [sys.executable, "-c", "import time; time.sleep(5)"], timeout=0.05
    )
    assert rc_to == 124
    assert "timed out" in err_to

    rc_ok, out_ok, _ = resources._default_run([sys.executable, "-c", "print('ok')"], timeout=5.0)
    assert rc_ok == 0
    assert out_ok.strip() == "ok"


def test_state_path_and_config_path_helpers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CLUSTER_HOME", str(tmp_path))
    assert resources.path() == tmp_path.resolve() / "resources.toml"
    assert resources.state_path() == tmp_path.resolve() / "run" / "resources-slice.json"
    assert resources.path(str(tmp_path)) == tmp_path.resolve() / "resources.toml"
    assert (
        resources.state_path(str(tmp_path))
        == tmp_path.resolve() / "run" / "resources-slice.json"
    )
    assert os.fspath(resources.path(tmp_path)).endswith("resources.toml")
