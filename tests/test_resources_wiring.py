"""Integration tests wiring `cluster.resources` into supervisor, workload spawns, status,
doctor, and local test runs."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

from cluster import (
    db,
    doctor,
    harness,
    resources,
    sessions,
    units,
)
from cluster import queuestate as qs
from cluster import supervisor as sv
from cluster.ui import snapshot
from cluster.vendors import agy, holder


def _make_cgroup_tree(tmp_path: Path, *, uid: int = 1000) -> tuple[Path, Path]:
    """Create a fake Linux cgroup v2 hierarchy with delegated cpu/memory/pids controllers."""
    cg_root = tmp_path / "sys_fs_cgroup"
    cg_root.mkdir(parents=True, exist_ok=True)
    (cg_root / "cgroup.controllers").write_text("cpu memory pids\n", encoding="utf-8")
    user_svc = cg_root / "user.slice" / f"user-{uid}.slice" / f"user@{uid}.service"
    user_svc.mkdir(parents=True, exist_ok=True)
    (user_svc / "cgroup.controllers").write_text("cpu memory pids\n", encoding="utf-8")
    proc_cg = tmp_path / "proc_self_cgroup"
    proc_cg.write_text(
        f"0::/user.slice/user-{uid}.slice/user@{uid}.service/app.slice/"
        "cluster-supervisor.service\n",
        encoding="utf-8",
    )
    return cg_root, proc_cg


def _write_limits(
    cluster_home: Path, text: str = 'memory_max = "8G"\ncpu_quota = "200%"\n'
) -> None:
    cluster_home.mkdir(parents=True, exist_ok=True)
    resources.path(cluster_home).write_text(text, encoding="utf-8")


def _seed_enforced_linux(
    cluster_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    *, systemd_run_body: str | None = None, systemctl_body: str | None = None,
    boot_id: str = "11111111-2222-3333-4444-555555555555",
) -> tuple[Path, Path, str, str]:
    """Configure Linux cgroup v2 mocks, fake user-manager identity, and stub
    `systemctl` + `systemd-run` on `PATH`."""
    cg_root, proc_cg = _make_cgroup_tree(tmp_path, uid=1000)
    boot_id_path = tmp_path / "boot_id"
    boot_id_path.write_text(f"{boot_id}\n", encoding="utf-8")
    runtime_dir = tmp_path / "runtime"
    priv_sock = runtime_dir / "systemd" / "private"
    priv_sock.parent.mkdir(parents=True, exist_ok=True)
    priv_sock.write_text("sock\n", encoding="utf-8")
    sbin = tmp_path / "sbin"
    sd_run = _stub(
        sbin / "systemd-run",
        systemd_run_body
        or 'while [ "$1" != "--" ]; do shift; done; shift; exec "$@"',
    )
    sd_ctl = _stub(sbin / "systemctl", systemctl_body or "exit 0")
    monkeypatch.setenv("PATH", f"{sbin}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(resources.sys, "platform", "linux")
    monkeypatch.setattr(resources.os, "getuid", lambda: 1000)
    orig_delegated = resources.delegated_controllers

    def fake_delegated(
        *,
        cgroup_root: Path = cg_root,
        proc_cgroup: Path = proc_cg,
        uid: int | None = 1000,
    ) -> tuple[bool, frozenset[str], str | None]:
        return orig_delegated(cgroup_root=cg_root, proc_cgroup=proc_cg, uid=1000)

    monkeypatch.setattr(resources, "delegated_controllers", fake_delegated)
    orig_identity = resources.current_manager_identity

    def fake_identity(
        *,
        boot_id_path: Path = boot_id_path,
        runtime_dir: Path | str | None = runtime_dir,
        cgroup_root: Path = cg_root,
        proc_cgroup: Path = proc_cg,
        uid: int | None = 1000,
    ) -> tuple[str | None, str | None]:
        resolved_boot = (
            boot_id_path if boot_id_path != resources.DEFAULT_BOOT_ID_PATH else tmp_path / "boot_id"
        )
        resolved_rt = runtime_dir if runtime_dir is not None else tmp_path / "runtime"
        return orig_identity(
            boot_id_path=resolved_boot,
            runtime_dir=resolved_rt,
            cgroup_root=cg_root,
            proc_cgroup=proc_cg,
            uid=1000,
        )

    monkeypatch.setattr(resources, "current_manager_identity", fake_identity)
    return cg_root, proc_cg, sd_run, sd_ctl


def _seed_healthy_doctor_store(conn: Any, cluster_home: Path) -> None:
    now = time.time()
    with db.write(conn):
        qs.put(conn, "as_of", now - 5)
    (cluster_home / "client").mkdir(parents=True, exist_ok=True)
    (cluster_home / "client" / "state.json").write_text(json.dumps({"last_tick": now - 2}))


def _stub(path: Path, body: str) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    path.chmod(0o755)
    return str(path)


# ---------------------------------------------------------------------------
# 1. cluster status (and ui snapshot)
# ---------------------------------------------------------------------------


def test_status_resources_unconfigured(cli, conn, cluster_home):
    code, out = cli("status")
    assert code == 0, out
    res = out["resources"]
    assert "config_path" not in res
    assert set(res) == {"configured", "status", "enforced", "backend", "slice", "limits", "reason"}
    assert res["status"] == resources.STATUS_UNCONFIGURED
    assert res["configured"] is False
    assert res["enforced"] is False
    assert res["limits"] == {}
    assert not resources.state_path(cluster_home).exists()

    snap = snapshot.snapshot(conn, time.time(), cluster_home)
    assert snap["resources"] == res


def test_status_resources_linux_enforced(cli, conn, cluster_home, tmp_path, monkeypatch):
    _write_limits(cluster_home)
    cg_root, proc_cg, _, _ = _seed_enforced_linux(cluster_home, tmp_path, monkeypatch)
    # Apply once to record the slice state marker
    applied = resources.apply(
        cluster_home,
        platform="linux",
        runner=lambda argv, timeout=None: (0, "", ""),
        cgroup_root=cg_root,
        proc_cgroup=proc_cg,
        uid=1000,
    )
    assert applied["status"] == resources.STATUS_ENFORCED

    # Strictly read-only: status must not spawn subprocesses
    monkeypatch.setattr(
        resources, "_default_run",
        lambda *a, **k: pytest.fail("status must not spawn subprocesses"),
    )
    code, out = cli("status")
    assert code == 0, out
    res = out["resources"]
    assert res["status"] == resources.STATUS_ENFORCED
    assert res["configured"] is True
    assert res["enforced"] is True
    assert res["backend"] == resources.BACKEND_SYSTEMD
    assert res["slice"] == resources.slice_name(cluster_home)
    assert res["limits"] == {"memory_max": "8G", "cpu_quota": "200%"}
    assert res["reason"] is None

    snap = snapshot.snapshot(conn, time.time(), cluster_home)
    assert snap["resources"] == res


def test_status_resources_macos_configured_unenforced(cli, conn, cluster_home, monkeypatch):
    _write_limits(cluster_home)
    monkeypatch.setattr(resources.sys, "platform", "darwin")
    code, out = cli("status")
    assert code == 0, out
    res = out["resources"]
    assert res["status"] == resources.STATUS_UNENFORCED
    assert res["configured"] is True
    assert res["enforced"] is False
    assert res["backend"] is None
    assert res["slice"] is None
    assert res["limits"] == {"memory_max": "8G", "cpu_quota": "200%"}
    assert res["reason"] == resources.DARWIN_UNENFORCED_REASON
    assert not resources.state_path(cluster_home).exists()


def test_status_resources_invalid_config(cli, conn, cluster_home):
    _write_limits(cluster_home, "tasks_max = -1\n")
    code, out = cli("status")
    assert code == 0, out
    res = out["resources"]
    assert res["status"] == resources.STATUS_INVALID
    assert res["configured"] is False
    assert res["enforced"] is False
    assert res["reason"] is not None and "tasks_max" in res["reason"]


def test_status_and_snapshot_scrub_host_paths_from_invalid_resource_reason(
    cli, conn, cluster_home
):
    host_markers = {str(cluster_home), str(cluster_home.resolve())}

    # Case 1: malformed TOML syntax (unclosed string)
    _write_limits(cluster_home, 'memory_max = "8G\n')
    code, out = cli("status")
    assert code == 0, out
    res = out["resources"]
    assert res["status"] == resources.STATUS_INVALID
    assert "config_path" not in res
    assert res["reason"] is not None and res["reason"].startswith("resources.toml:")
    snap = snapshot.snapshot(conn, time.time(), cluster_home)
    assert snap["resources"] == res
    for payload in (json.dumps(out), json.dumps(snap)):
        for marker in host_markers:
            assert marker not in payload

    # Case 2: unreadable resources.toml (directory triggers OSError containing full path twice)
    resources.path(cluster_home).unlink()
    resources.path(cluster_home).mkdir()
    code2, out2 = cli("status")
    assert code2 == 0, out2
    res2 = out2["resources"]
    assert res2["status"] == resources.STATUS_INVALID
    assert res2["reason"] is not None and "resources.toml" in res2["reason"]
    snap2 = snapshot.snapshot(conn, time.time(), cluster_home)
    assert snap2["resources"] == res2
    for payload in (json.dumps(out2), json.dumps(snap2)):
        for marker in host_markers:
            assert marker not in payload


# ---------------------------------------------------------------------------
# 2. cluster doctor and doctor.render
# ---------------------------------------------------------------------------


def test_doctor_resources_unconfigured_has_no_problem_and_omits_render_line(
    conn, cluster_home, monkeypatch
):
    _seed_healthy_doctor_store(conn, cluster_home)
    monkeypatch.setattr(units, "scan_claude", lambda: ([], []))
    out = doctor.doctor(vendors=False)
    assert out["resources"]["config_path"] == str(resources.path(cluster_home))
    assert out["resources"]["status"] == resources.STATUS_UNCONFIGURED
    assert out["problems"] == []
    rendered = doctor.render(out)
    assert "resources   " not in rendered
    assert "no problems found" in rendered


def test_doctor_resources_enforced_has_no_problem_and_renders_summary(
    conn, cluster_home, tmp_path, monkeypatch
):
    _seed_healthy_doctor_store(conn, cluster_home)
    monkeypatch.setattr(units, "scan_claude", lambda: ([], []))
    _write_limits(cluster_home, 'memory_max = "4G"\ntasks_max = 256\n')
    cg_root, proc_cg, _, _ = _seed_enforced_linux(cluster_home, tmp_path, monkeypatch)
    resources.apply(
        cluster_home,
        platform="linux",
        runner=lambda argv, timeout=None: (0, "", ""),
        cgroup_root=cg_root,
        proc_cgroup=proc_cg,
        uid=1000,
    )
    out = doctor.doctor(vendors=False)
    assert out["resources"]["status"] == resources.STATUS_ENFORCED
    assert out["problems"] == []
    rendered = doctor.render(out)
    expected_slice = resources.slice_name(cluster_home)
    assert f"resources   enforced ({expected_slice}: memory_max=4G, tasks_max=256)" in rendered
    assert "no problems found" in rendered


def test_doctor_resources_macos_unenforced_emits_problem_and_renders(
    conn, cluster_home, monkeypatch
):
    _seed_healthy_doctor_store(conn, cluster_home)
    monkeypatch.setattr(units, "scan_claude", lambda: ([], []))
    monkeypatch.setattr(resources.sys, "platform", "darwin")
    _write_limits(cluster_home, 'memory_max = "8G"\n')
    out = doctor.doctor(vendors=False)
    assert out["resources"]["status"] == resources.STATUS_UNENFORCED
    assert any(
        "resource limits configured, unenforced" in p and "macOS" in p
        for p in out["problems"]
    ), out["problems"]
    rendered = doctor.render(out)
    assert "resources   configured, unenforced (" in rendered
    assert "problem: resource limits configured, unenforced:" in rendered
    assert not resources.state_path(cluster_home).exists()


def test_doctor_resources_invalid_config_emits_problem_and_renders(
    conn, cluster_home, monkeypatch
):
    _seed_healthy_doctor_store(conn, cluster_home)
    monkeypatch.setattr(units, "scan_claude", lambda: ([], []))
    _write_limits(cluster_home, "bogus = 123\n")
    out = doctor.doctor(vendors=False)
    assert out["resources"]["status"] == resources.STATUS_INVALID
    assert any("resources.toml invalid:" in p and "bogus" in p for p in out["problems"])
    rendered = doctor.render(out)
    assert "resources   invalid (" in rendered
    assert "problem: resources.toml invalid:" in rendered


# ---------------------------------------------------------------------------
# 3. Supervisor tick & Loop.run apply resources.toml (and supervisor stays out of slice)
# ---------------------------------------------------------------------------


def test_supervisor_tick_and_loop_apply_resources(conn, cluster_home, monkeypatch):
    seen: list[Path | str | None] = []

    def fake_apply(home: Path | str | None = None, **kwargs: Any) -> dict[str, Any]:
        seen.append(home)
        return {
            "config_path": str(resources.path(home)),
            "configured": False,
            "status": resources.STATUS_UNCONFIGURED,
            "enforced": False,
            "backend": None,
            "slice": None,
            "limits": {},
            "reason": None,
        }

    monkeypatch.setattr(resources, "apply", fake_apply)
    monkeypatch.setattr(sv, "hook_selftest", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(sv.sessions, "read_roster", lambda *a, **k: [])

    cfg = sv.Config(threaded_queue=False, rt=sv.Runtime(home=cluster_home))
    sup = sv.Supervisor(cfg)
    sup._selftest_at = 100.0
    res = sup.tick(conn, now=100.0)
    assert res.errors == {}
    assert seen == [cluster_home]

    # Loop.run calls apply before entering the tick loop and during tick
    seen.clear()
    loop = sv.Loop(cfg)
    loop.sup._selftest_at = time.time()
    monkeypatch.setattr(loop.sup, "ensure_selftest", lambda: {"ok": True})
    loop.run(once=True)
    assert len(seen) == 2 and all(h == cluster_home for h in seen)


def test_supervisor_tick_catches_unexpected_resource_errors(
    conn, cluster_home, monkeypatch, capsys
):
    def boom(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("unexpected cgroup glitch")

    monkeypatch.setattr(resources, "apply", boom)
    monkeypatch.setattr(sv, "hook_selftest", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(sv.sessions, "read_roster", lambda *a, **k: [])

    cfg = sv.Config(threaded_queue=False, rt=sv.Runtime(home=cluster_home))
    sup = sv.Supervisor(cfg)
    sup._selftest_at = 100.0
    res = sup.tick(conn, now=100.0)
    assert res.errors == {}
    err = capsys.readouterr().err
    assert "cluster supervisor: resources: RuntimeError: unexpected cgroup glitch" in err


def test_supervisor_unit_stays_outside_workload_slice(cluster_home):
    text = units.unit_text(units.SUPERVISOR, home=cluster_home, exe="/usr/local/bin/cluster")
    assert "Slice=" not in text
    assert resources.slice_name(cluster_home) not in text


# ---------------------------------------------------------------------------
# 4. sessions._claude wiring
# ---------------------------------------------------------------------------


def test_claude_bg_uses_resource_slice_prefix_even_outside_unit(
    fake_claude, cluster_home, tmp_path, monkeypatch
):
    log = tmp_path / "systemd-run.log"
    _write_limits(cluster_home, 'memory_max = "4G"\n')
    _seed_enforced_linux(
        cluster_home,
        tmp_path,
        monkeypatch,
        systemd_run_body=(
            f'echo "$@" >> {log}\nwhile [ "$1" != "--" ]; do shift; done; shift; exec "$@"'
        ),
    )
    monkeypatch.setattr(resources, "_default_run", lambda argv, timeout=None: (0, "", ""))
    # Explicitly outside any cluster unit (`own_unit()` is None)
    monkeypatch.setattr(units, "own_unit", lambda *_a, **_k: None)

    env = harness.scrub_env(dict(os.environ))
    p = sessions._claude(["--bg", "-n", "k-00000001-lead-lead-1", "--", "hi"],
                         str(tmp_path), env, cluster_home=cluster_home)
    assert p.returncode == 0, p.stderr
    lines = log.read_text().splitlines()
    assert len(lines) == 1
    expected_slice = resources.slice_name(cluster_home)
    assert f"--user --scope --slice={expected_slice} --collect --quiet --unit=cluster-claude-" in (
        lines[0]
    )
    assert " -- claude --bg -n k-00000001-lead-lead-1 -- hi" in lines[0]

    # Non-`--bg` calls must NOT be wrapped
    log.unlink()
    sessions._claude(["stop", "abcdef12"], None, env, cluster_home=cluster_home)
    assert not log.exists()


def test_claude_bg_resource_prefix_failure_falls_back_and_notes_unenforced(
    fake_claude, conn, cluster_home, tmp_path, monkeypatch
):
    _write_limits(cluster_home, 'memory_max = "4G"\n')
    _seed_enforced_linux(
        cluster_home,
        tmp_path,
        monkeypatch,
        systemd_run_body='echo "Failed to connect to bus: No medium found" >&2; exit 1',
    )
    monkeypatch.setattr(resources, "_default_run", lambda argv, timeout=None: (0, "", ""))

    # Case A: outside a unit -> notes resource unenforced, does NOT record claude_unscoped
    monkeypatch.setattr(units, "own_unit", lambda *_a, **_k: None)
    env = harness.scrub_env(dict(os.environ))
    p = sessions._claude(["--bg", "-n", "k-00000001-lead-lead-1", "--", "hi"],
                         str(tmp_path), env, cluster_home=cluster_home)
    assert p.returncode == 0, p.stderr
    inspected = resources.inspect(cluster_home)
    assert inspected["status"] == resources.STATUS_UNENFORCED
    assert inspected["reason"] is not None and "systemd-run failed:" in inspected["reason"]
    assert units.unscoped_record(cluster_home) is None

    # Case B: inside a cluster unit -> notes resource unenforced AND records claude_unscoped
    resources.apply(
        cluster_home,
        platform="linux",
        runner=lambda argv, timeout=None: (0, "", ""),
        force=True,
    )
    monkeypatch.setattr(units, "own_unit", lambda *_a, **_k: units.SUPERVISOR)
    p2 = sessions._claude(["--bg", "-n", "k-00000001-lead-lead-2", "--", "hi"],
                          str(tmp_path), env, cluster_home=cluster_home)
    assert p2.returncode == 0, p2.stderr
    inspected2 = resources.inspect(cluster_home)
    assert inspected2["status"] == resources.STATUS_UNENFORCED
    assert inspected2["reason"] is not None and "systemd-run failed:" in inspected2["reason"]
    rec = units.unscoped_record(cluster_home)
    assert rec is not None and rec["unit"] == units.SUPERVISOR
    ev_count = conn.execute(
        "SELECT COUNT(*) FROM events WHERE type = 'claude_unscoped'"
    ).fetchone()[0]
    assert ev_count == 1


def test_claude_bg_preserves_units_scope_prefix_when_unconfigured(
    fake_claude, cluster_home, tmp_path, monkeypatch
):
    log = tmp_path / "unit-sd.log"
    sd_run = _stub(
        tmp_path / "sbin" / "systemd-run",
        f'echo "$@" >> {log}\nwhile [ "$1" != "--" ]; do shift; done; shift; exec "$@"',
    )
    cgroup = tmp_path / "cgroup"
    cgroup.write_text("0::/user.slice/app.slice/cluster-supervisor.service\n", encoding="utf-8")
    monkeypatch.setattr(units, "CGROUP_FILE", str(cgroup))
    real_which = shutil.which
    monkeypatch.setattr(
        units.shutil, "which",
        lambda n, *a, **k: sd_run if n == "systemd-run" else real_which(n, *a, **k),
    )

    env = harness.scrub_env(dict(os.environ))
    p = sessions._claude(["--bg", "-n", "k-00000001-lead-lead-1", "--", "hi"],
                         str(tmp_path), env, cluster_home=cluster_home)
    assert p.returncode == 0, p.stderr
    lines = log.read_text().splitlines()
    assert len(lines) == 1
    assert "--slice=" not in lines[0]
    assert lines[0].startswith("--user --scope --collect --quiet --unit=cluster-claude-")


# ---------------------------------------------------------------------------
# 5. agy._spawn and holder._spawn wiring
# ---------------------------------------------------------------------------


def test_agy_spawn_prepends_prefix_on_linux_and_omits_when_unconfigured_or_macos(
    cluster_home, tmp_path, monkeypatch
):
    fake_bin = tmp_path / "bin"
    _stub(fake_bin / "agy", "exit 0")
    d = tmp_path / "sess"
    d.mkdir()
    env = {**os.environ, "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}"}
    launch = {"cluster_home": str(cluster_home), "cluster_bin": "/usr/local/bin/cluster"}

    recorded: list[tuple[list[str], dict[str, Any]]] = []

    class _RunningProc:
        pid = 12345

        def wait(self, timeout: float | None = None) -> int:
            raise subprocess.TimeoutExpired(cmd="fake", timeout=timeout or 0.0)

    def fake_popen(argv: list[str], **kwargs: Any) -> Any:
        recorded.append((list(argv), kwargs))
        return _RunningProc()

    monkeypatch.setattr(agy.subprocess, "Popen", fake_popen)

    # Linux with configured limits -> prefix prepended
    _write_limits(cluster_home, 'memory_max = "4G"\n')
    _, _, sd_run, _ = _seed_enforced_linux(cluster_home, tmp_path, monkeypatch)
    monkeypatch.setattr(resources, "_default_run", lambda argv, timeout=None: (0, "", ""))
    agy._spawn(d, launch, env)
    assert len(recorded) == 1
    argv, kwargs = recorded[0]
    assert argv[:4] == [
        sd_run,
        "--user",
        "--scope",
        f"--slice={resources.slice_name(cluster_home)}",
    ]
    assert any(a.startswith("--unit=cluster-agy-") for a in argv)
    assert argv[-2:] == ["agy-holder", str(d)]
    assert kwargs["start_new_session"] is True
    assert kwargs["cwd"] == str(d)

    # macOS with configured limits -> no prefix
    recorded.clear()
    monkeypatch.setattr(resources.sys, "platform", "darwin")
    agy._spawn(d, launch, env)
    assert recorded[0][0][0] != sd_run and recorded[0][0][-2:] == ["agy-holder", str(d)]

    # Unconfigured on Linux -> no prefix
    recorded.clear()
    resources.path(cluster_home).unlink()
    _seed_enforced_linux(cluster_home, tmp_path, monkeypatch)
    agy._spawn(d, launch, env)
    assert recorded[0][0][0] != sd_run and recorded[0][0][-2:] == ["agy-holder", str(d)]

    # Missing cluster_home in launch -> no prefix
    recorded.clear()
    _write_limits(cluster_home, 'memory_max = "4G"\n')
    agy._spawn(d, {"cluster_bin": "/usr/local/bin/cluster"}, env)
    assert recorded[0][0][0] != sd_run and recorded[0][0][-2:] == ["agy-holder", str(d)]


def test_holder_spawn_prepends_prefix_on_linux_and_omits_when_unconfigured_or_macos(
    cluster_home, tmp_path, monkeypatch
):
    fake_bin = tmp_path / "bin"
    _stub(fake_bin / "codex", "exit 0")
    d = tmp_path / "codex-sess"
    d.mkdir()
    env = {**os.environ, "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}"}
    launch = {"cluster_home": str(cluster_home), "cluster_bin": "/usr/local/bin/cluster"}

    recorded: list[tuple[list[str], dict[str, Any]]] = []

    class _RunningProc:
        pid = 12346

        def wait(self, timeout: float | None = None) -> int:
            raise subprocess.TimeoutExpired(cmd="fake", timeout=timeout or 0.0)

    def fake_popen(argv: list[str], **kwargs: Any) -> Any:
        recorded.append((list(argv), kwargs))
        return _RunningProc()

    monkeypatch.setattr(holder.subprocess, "Popen", fake_popen)

    # Linux with configured limits -> prefix prepended with kind="codex"
    _write_limits(cluster_home, "tasks_max = 100\n")
    _, _, sd_run, _ = _seed_enforced_linux(cluster_home, tmp_path, monkeypatch)
    monkeypatch.setattr(resources, "_default_run", lambda argv, timeout=None: (0, "", ""))
    holder._spawn(d, launch, env, cli="codex", verb="codex-holder")
    assert len(recorded) == 1
    argv, kwargs = recorded[0]
    assert argv[:4] == [
        sd_run,
        "--user",
        "--scope",
        f"--slice={resources.slice_name(cluster_home)}",
    ]
    assert any(a.startswith("--unit=cluster-codex-") for a in argv)
    assert argv[-2:] == ["codex-holder", str(d)]
    assert kwargs["start_new_session"] is True

    # macOS with configured limits -> no prefix
    recorded.clear()
    monkeypatch.setattr(resources.sys, "platform", "darwin")
    holder._spawn(d, launch, env, cli="codex", verb="codex-holder")
    assert recorded[0][0][0] != sd_run and recorded[0][0][-2:] == ["codex-holder", str(d)]

    # Unconfigured on Linux -> no prefix
    recorded.clear()
    resources.path(cluster_home).unlink()
    _seed_enforced_linux(cluster_home, tmp_path, monkeypatch)
    holder._spawn(d, launch, env, cli="codex", verb="codex-holder")
    assert recorded[0][0][0] != sd_run and recorded[0][0][-2:] == ["codex-holder", str(d)]


# ---------------------------------------------------------------------------
# 6. queuestate.start_tests wiring and hermeticity
# ---------------------------------------------------------------------------


def _make_queue_ctx(conn: Any, cluster_home: Path, wt: Path) -> qs.Ctx:
    class _NoSessions:
        def spawn_reviewer(self, *a: Any, **k: Any) -> None:
            return None

        def spawn_integrator(self, *a: Any, **k: Any) -> None:
            return None

        def rest_task(self, *a: Any, **k: Any) -> None:
            return None

    return qs.Ctx(
        conn=conn,
        order_id="o-test",
        cluster_id="k-00001234",
        project="p",
        repo="acme/app",
        default_branch="main",
        branch="cluster/k-00001234",
        clone=wt,
        sessions=_NoSessions(),
        home=cluster_home,
        now=1000.0,
        owner="test",
        result=qs.TickResult("o-test"),
    )


def test_start_tests_linux_wraps_with_scope_and_keeps_test_cmd_hermetic(
    conn, cluster_home, tmp_path, monkeypatch
):
    wt = tmp_path / "verify-wt"
    wt.mkdir()
    ctx = _make_queue_ctx(conn, cluster_home, wt)
    monkeypatch.setattr(qs, "aux_worktree", lambda _ctx, _name, _sha: wt)

    # Fake systemd-run that records the env IT sees and its args, then execs after `--`
    sd_seen = tmp_path / "sd-seen.txt"
    sd_args = tmp_path / "sd-args.txt"
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/run/user/1000")
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/run/user/1000/bus")
    _write_limits(cluster_home, 'memory_max = "2G"\n')
    _seed_enforced_linux(
        cluster_home,
        tmp_path,
        monkeypatch,
        systemd_run_body=(
            f'printf "XDG=%s\\nDBUS=%s\\n" "${{XDG_RUNTIME_DIR:-}}"'
            f' "${{DBUS_SESSION_BUS_ADDRESS:-}}" > {sd_seen}\n'
            f'echo "$@" > {sd_args}\n'
            'while [ "$1" != "--" ]; do shift; done; shift; exec "$@"'
        ),
    )
    monkeypatch.setattr(resources, "_default_run", lambda argv, timeout=None: (0, "", ""))

    cmd_env = tmp_path / "cmd-env.txt"
    test_cmd = (
        f'printf "XDG=%s\\nDBUS=%s\\n" "${{XDG_RUNTIME_DIR-UNSET}}"'
        f' "${{DBUS_SESSION_BUS_ADDRESS-UNSET}}" > {cmd_env}'
    )
    qs.start_tests(ctx, 7, "abcdef1234567890", test_cmd, deadline=1060.0)

    deadline = time.monotonic() + 10.0
    result = None
    while time.monotonic() < deadline:
        result = qs.poll_tests(ctx, 7, "abcdef1234567890")
        if result is not None and result[0] != "pending":
            break
        time.sleep(0.05)

    assert result is not None and result[0] == "green", result
    # systemd-run received the scope flags and XDG/DBUS env vars
    sd_argv_line = sd_args.read_text(encoding="utf-8").strip()
    assert f"--user --scope --slice={resources.slice_name(cluster_home)}" in sd_argv_line
    assert "--unit=cluster-test-" in sd_argv_line
    assert sd_seen.read_text(encoding="utf-8").splitlines() == [
        "XDG=/run/user/1000",
        "DBUS=unix:path=/run/user/1000/bus",
    ]
    # The executed test command itself STILL never sees XDG_RUNTIME_DIR or DBUS_SESSION_BUS_ADDRESS
    assert cmd_env.read_text(encoding="utf-8").splitlines() == [
        "XDG=UNSET",
        "DBUS=UNSET",
    ]


def test_start_tests_omits_prefix_and_bus_env_when_unconfigured_or_macos(
    conn, cluster_home, tmp_path, monkeypatch
):
    wt = tmp_path / "verify-wt"
    wt.mkdir()
    ctx = _make_queue_ctx(conn, cluster_home, wt)
    monkeypatch.setattr(qs, "aux_worktree", lambda _ctx, _name, _sha: wt)
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/run/user/1000")
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/run/user/1000/bus")

    recorded: list[tuple[list[str], dict[str, str]]] = []

    class _FakeProc:
        pid = 99999

    def fake_popen(argv: list[str], **kwargs: Any) -> Any:
        recorded.append((list(argv), dict(kwargs["env"])))
        return _FakeProc()

    monkeypatch.setattr(qs.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(qs, "_alive", lambda _pid: False)

    # Case 1: unconfigured
    qs.start_tests(ctx, 1, "111111111111", "true", deadline=1060.0)
    argv, env = recorded[-1]
    assert argv[:3] == ["sh", "-c", 'sh -c "$1"; echo $? > "$2"']
    assert "XDG_RUNTIME_DIR" not in env
    assert "DBUS_SESSION_BUS_ADDRESS" not in env

    # Case 2: configured on macOS
    _write_limits(cluster_home, 'memory_max = "2G"\n')
    monkeypatch.setattr(resources.sys, "platform", "darwin")
    qs.start_tests(ctx, 2, "222222222222", "true", deadline=1060.0)
    argv2, env2 = recorded[-1]
    assert argv2[:3] == ["sh", "-c", 'sh -c "$1"; echo $? > "$2"']
    assert "XDG_RUNTIME_DIR" not in env2
    assert "DBUS_SESSION_BUS_ADDRESS" not in env2


def test_cli_verbs_unchanged():
    """Confirm no new top-level CLI verbs were introduced."""
    from cluster import cli

    assert "resources" not in cli.VERBS


# ---------------------------------------------------------------------------
# 7. Scoped Popen fallback & non-double-run tests (agy, holder, start_tests)
# ---------------------------------------------------------------------------


def _wait_for_file(path: Path, timeout_s: float = 5.0) -> str:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if path.is_file() and path.read_text(encoding="utf-8").strip():
            return path.read_text(encoding="utf-8")
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for {path}")


def test_agy_spawn_systemd_run_scope_failed_and_file_not_found_fallback(
    cluster_home, tmp_path, monkeypatch
):
    fake_bin = tmp_path / "bin"
    _stub(fake_bin / "agy", "exit 0")
    ran_file = tmp_path / "agy-fallback.log"
    fake_cluster = _stub(fake_bin / "cluster", f'echo "$@" >> {ran_file}\nexit 0')
    d = tmp_path / "agy-sess"
    d.mkdir()
    launch = {"cluster_home": str(cluster_home), "cluster_bin": fake_cluster}

    # Case 1: systemd-run fails with scope_failed stderr
    _write_limits(cluster_home, 'memory_max = "4G"\n')
    _seed_enforced_linux(
        cluster_home,
        tmp_path,
        monkeypatch,
        systemd_run_body='echo "Failed to connect to bus: No medium found" >&2; exit 1',
    )
    monkeypatch.setattr(resources, "_default_run", lambda argv, timeout=None: (0, "", ""))
    env = {**os.environ, "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}"}

    agy._spawn(d, launch, env)
    text = _wait_for_file(ran_file)
    assert len(text.splitlines()) == 1
    assert f"agy-holder {d}" in text

    # note_unenforced recorded AND subsequent apply() does NOT erase the failure
    insp = resources.inspect(cluster_home)
    assert insp["status"] == resources.STATUS_UNENFORCED
    assert insp["reason"] is not None and "Failed to connect to bus" in insp["reason"]
    after_tick = resources.apply(cluster_home)
    assert after_tick["status"] == resources.STATUS_UNENFORCED
    assert after_tick["reason"] == insp["reason"]

    # Case 2: systemd-run raises FileNotFoundError (disappears between which() and Popen)
    ran_file.unlink()
    resources.apply(cluster_home, force=True)
    real_popen = subprocess.Popen
    calls: list[list[str]] = []

    def flaky_popen(argv: list[str], **kwargs: Any) -> Any:
        calls.append(list(argv))
        if argv[0].endswith("systemd-run"):
            raise FileNotFoundError("systemd-run gone")
        return real_popen(argv, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", flaky_popen)
    agy._spawn(d, launch, env)
    text2 = _wait_for_file(ran_file)
    assert len(text2.splitlines()) == 1
    assert len(calls) == 2
    assert calls[0][0].endswith("systemd-run")
    assert calls[1][0] == fake_cluster
    insp2 = resources.inspect(cluster_home)
    assert insp2["status"] == resources.STATUS_UNENFORCED
    assert insp2["reason"] == "systemd-run went away"
    assert resources.apply(cluster_home)["status"] == resources.STATUS_UNENFORCED


def test_holder_spawn_systemd_run_scope_failed_and_file_not_found_fallback(
    cluster_home, tmp_path, monkeypatch
):
    fake_bin = tmp_path / "bin"
    _stub(fake_bin / "codex", "exit 0")
    ran_file = tmp_path / "codex-fallback.log"
    fake_cluster = _stub(fake_bin / "cluster", f'echo "$@" >> {ran_file}\nexit 0')
    d = tmp_path / "codex-sess"
    d.mkdir()
    launch = {"cluster_home": str(cluster_home), "cluster_bin": fake_cluster}

    # Case 1: systemd-run fails with scope_failed stderr
    _write_limits(cluster_home, "tasks_max = 100\n")
    _seed_enforced_linux(
        cluster_home,
        tmp_path,
        monkeypatch,
        systemd_run_body='echo "Failed to start transient scope unit: Unit exists" >&2; exit 1',
    )
    monkeypatch.setattr(resources, "_default_run", lambda argv, timeout=None: (0, "", ""))
    env = {**os.environ, "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}"}

    holder._spawn(d, launch, env, cli="codex", verb="codex-holder")
    text = _wait_for_file(ran_file)
    assert len(text.splitlines()) == 1
    assert f"codex-holder {d}" in text

    insp = resources.inspect(cluster_home)
    assert insp["status"] == resources.STATUS_UNENFORCED
    assert insp["reason"] is not None and "Failed to start transient scope unit" in insp["reason"]
    assert resources.apply(cluster_home)["status"] == resources.STATUS_UNENFORCED

    # Case 2: FileNotFoundError fallback
    ran_file.unlink()
    resources.apply(cluster_home, force=True)
    real_popen = subprocess.Popen
    calls: list[list[str]] = []

    def flaky_popen(argv: list[str], **kwargs: Any) -> Any:
        calls.append(list(argv))
        if argv[0].endswith("systemd-run"):
            raise FileNotFoundError("systemd-run gone")
        return real_popen(argv, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", flaky_popen)
    holder._spawn(d, launch, env, cli="codex", verb="codex-holder")
    text2 = _wait_for_file(ran_file)
    assert len(text2.splitlines()) == 1
    assert len(calls) == 2
    assert calls[1][0] == fake_cluster
    assert resources.inspect(cluster_home)["reason"] == "systemd-run went away"
    assert resources.apply(cluster_home)["status"] == resources.STATUS_UNENFORCED


def test_start_tests_systemd_run_scope_failed_and_file_not_found_fallback_hermetic(
    conn, cluster_home, tmp_path, monkeypatch
):
    wt = tmp_path / "verify-wt"
    wt.mkdir()
    ctx = _make_queue_ctx(conn, cluster_home, wt)
    monkeypatch.setattr(qs, "aux_worktree", lambda _ctx, _name, _sha: wt)
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/run/user/1000")
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/run/user/1000/bus")

    # Case 1: systemd-run fails with scope_failed stderr
    _write_limits(cluster_home, 'memory_max = "2G"\n')
    _seed_enforced_linux(
        cluster_home,
        tmp_path,
        monkeypatch,
        systemd_run_body='echo "Failed to connect to bus: No medium found" >&2; exit 1',
    )
    monkeypatch.setattr(resources, "_default_run", lambda argv, timeout=None: (0, "", ""))

    run_count = tmp_path / "test-runs.log"
    cmd_env = tmp_path / "fallback-env.txt"
    test_cmd = (
        f'echo ran >> {run_count}; '
        f'printf "XDG=%s\\nDBUS=%s\\n" "${{XDG_RUNTIME_DIR-UNSET}}"'
        f' "${{DBUS_SESSION_BUS_ADDRESS-UNSET}}" > {cmd_env}'
    )
    qs.start_tests(ctx, 10, "aaaa1111bbbb2222", test_cmd, deadline=1060.0)

    deadline = time.monotonic() + 10.0
    result = None
    while time.monotonic() < deadline:
        result = qs.poll_tests(ctx, 10, "aaaa1111bbbb2222")
        if result is not None and result[0] != "pending":
            break
        time.sleep(0.02)

    assert result is not None and result[0] == "green", result
    assert len(run_count.read_text(encoding="utf-8").splitlines()) == 1
    assert cmd_env.read_text(encoding="utf-8").splitlines() == [
        "XDG=UNSET",
        "DBUS=UNSET",
    ]
    insp = resources.inspect(cluster_home)
    assert insp["status"] == resources.STATUS_UNENFORCED
    assert insp["reason"] is not None and "Failed to connect to bus" in insp["reason"]
    # Next apply() tick does NOT erase the failure
    assert resources.apply(cluster_home)["status"] == resources.STATUS_UNENFORCED

    # Case 2: FileNotFoundError fallback keeps hermetic plain_env (no XDG/DBUS)
    run_count.unlink()
    cmd_env.unlink()
    resources.apply(cluster_home, force=True)
    real_popen = subprocess.Popen
    popen_envs: list[tuple[list[str], dict[str, str]]] = []

    def flaky_popen(argv: list[str], **kwargs: Any) -> Any:
        popen_envs.append((list(argv), dict(kwargs["env"])))
        if argv[0].endswith("systemd-run"):
            raise FileNotFoundError("systemd-run gone")
        return real_popen(argv, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", flaky_popen)
    qs.start_tests(ctx, 11, "cccc3333dddd4444", test_cmd, deadline=1060.0)

    deadline = time.monotonic() + 10.0
    result2 = None
    while time.monotonic() < deadline:
        result2 = qs.poll_tests(ctx, 11, "cccc3333dddd4444")
        if result2 is not None and result2[0] != "pending":
            break
        time.sleep(0.02)

    assert result2 is not None and result2[0] == "green", result2
    assert len(run_count.read_text(encoding="utf-8").splitlines()) == 1
    assert len(popen_envs) == 2
    assert popen_envs[0][0][0].endswith("systemd-run")
    assert "XDG_RUNTIME_DIR" not in popen_envs[1][1]
    assert "DBUS_SESSION_BUS_ADDRESS" not in popen_envs[1][1]
    assert cmd_env.read_text(encoding="utf-8").splitlines() == [
        "XDG=UNSET",
        "DBUS=UNSET",
    ]
    assert resources.inspect(cluster_home)["reason"] == "systemd-run went away"
    assert resources.apply(cluster_home)["status"] == resources.STATUS_UNENFORCED


def test_start_tests_nonzero_test_exit_is_not_double_run(
    conn, cluster_home, tmp_path, monkeypatch
):
    wt = tmp_path / "verify-wt"
    wt.mkdir()
    ctx = _make_queue_ctx(conn, cluster_home, wt)
    monkeypatch.setattr(qs, "aux_worktree", lambda _ctx, _name, _sha: wt)
    _write_limits(cluster_home, 'memory_max = "2G"\n')
    _seed_enforced_linux(cluster_home, tmp_path, monkeypatch)
    monkeypatch.setattr(resources, "_default_run", lambda argv, timeout=None: (0, "", ""))

    run_count = tmp_path / "nonzero-runs.log"
    test_cmd = f'echo ran >> {run_count}; echo "assertion failed" >&2; exit 2'
    qs.start_tests(ctx, 12, "eeee5555ffff6666", test_cmd, deadline=1060.0)

    deadline = time.monotonic() + 10.0
    result = None
    while time.monotonic() < deadline:
        result = qs.poll_tests(ctx, 12, "eeee5555ffff6666")
        if result is not None and result[0] != "pending":
            break
        time.sleep(0.02)

    assert result is not None and result[0] == "red", result
    assert len(run_count.read_text(encoding="utf-8").splitlines()) == 1
    assert resources.inspect(cluster_home)["status"] == resources.STATUS_ENFORCED

    # Also verify popen_scoped directly when the scoped process itself exits non-zero
    # (not matching units.scope_failed) -> NOT double-run and remains enforced
    direct_runs = tmp_path / "direct-nonzero.log"
    log_path = tmp_path / "direct.log"
    proc = resources.popen_scoped(
        cluster_home,
        plain_argv=["sh", "-c", f'echo ran >> {direct_runs}; echo "app crash" >&2; exit 3'],
        plain_env=dict(os.environ),
        log_path=log_path,
        log_mode="wb",
        kind="test",
        probe_s=1.0,
    )
    assert proc.wait(timeout=5.0) == 3
    assert len(direct_runs.read_text(encoding="utf-8").splitlines()) == 1
    assert resources.inspect(cluster_home)["status"] == resources.STATUS_ENFORCED


def test_claude_bg_success_clears_prior_scope_error_via_note_enforced_scope(
    fake_claude, cluster_home, tmp_path, monkeypatch
):
    _write_limits(cluster_home, 'memory_max = "4G"\n')
    _seed_enforced_linux(cluster_home, tmp_path, monkeypatch)
    monkeypatch.setattr(resources, "_default_run", lambda argv, timeout=None: (0, "", ""))
    monkeypatch.setattr(units, "own_unit", lambda *_a, **_k: None)

    # Apply once, then record a scope_error; force=True isn't needed if a scoped launch succeeds
    resources.apply(cluster_home)
    resources.note_unenforced(cluster_home, "systemd-run failed: transient bus hiccup")
    assert resources.inspect(cluster_home)["status"] == resources.STATUS_UNENFORCED

    # Simulate a scoped launch where workload_scope_prefix is passed through and succeeds
    sd_run = shutil.which("systemd-run")
    assert sd_run is not None
    monkeypatch.setattr(
        resources,
        "workload_scope_prefix",
        lambda *_a, **_k: [
            sd_run,
            "--user",
            "--scope",
            f"--slice={resources.slice_name(cluster_home)}",
            "--collect",
            "--quiet",
            "--unit=cluster-claude-test",
            "--",
        ],
    )
    env = harness.scrub_env(dict(os.environ))
    p = sessions._claude(["--bg", "-n", "k-00000001-lead-lead-9", "--", "hi"],
                         str(tmp_path), env, cluster_home=cluster_home)
    assert p.returncode == 0, p.stderr
    insp = resources.inspect(cluster_home)
    assert insp["status"] == resources.STATUS_ENFORCED
    assert insp["enforced"] is True
    assert insp["reason"] is None


def test_status_and_snapshot_stale_boot_marker_leak_no_host_paths(
    cli, conn, cluster_home, tmp_path, monkeypatch
):
    _write_limits(cluster_home)
    _seed_enforced_linux(cluster_home, tmp_path, monkeypatch, boot_id="boot-old")
    monkeypatch.setattr(resources, "_default_run", lambda argv, timeout=None: (0, "", ""))
    assert resources.apply(cluster_home)["status"] == resources.STATUS_ENFORCED

    # Reboot: boot_id changes
    (tmp_path / "boot_id").write_text("boot-new\n", encoding="utf-8")
    code, out = cli("status")
    assert code == 0, out
    res = out["resources"]
    assert res["status"] == resources.STATUS_UNENFORCED
    assert res["enforced"] is False
    assert res["reason"] is not None and "previous boot" in res["reason"]
    snap = snapshot.snapshot(conn, time.time(), cluster_home)
    assert snap["resources"] == res
    for payload in (json.dumps(out), json.dumps(snap)):
        for marker in (str(cluster_home), str(cluster_home.resolve()), str(tmp_path)):
            assert marker not in payload
