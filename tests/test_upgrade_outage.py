"""`cluster upgrade` with sessions working (design 3.2 "Upgrading while sessions work"): no
wait for a quiet moment, and each situation of the outage table, the unsafe behaviour first
where there was one, then the safe one"""

import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from gitfix import new_cluster
from test_upgrade import CLI, NEW, OLD, SUP, URL, FakeHost, _busy, run

from cluster import adapter, harness, roster, sessions, trust, units, upgrade
from cluster.cli import main

SRC = Path(__file__).resolve().parents[1] / "src" / "cluster"


@pytest.fixture
def store(conn):
    import rows

    rows.order(conn, "o-1", "running")
    return conn


# -- the upgrade proceeds at once


def test_a_working_session_does_not_delay_the_upgrade_and_is_reported(store, cluster_home):
    _busy(store, "s-w")
    _busy(store, "s-lead", role="lead")
    host = FakeHost()
    slept: list[float] = []
    real = host.sleep
    host.sleep = lambda s: (slept.append(s), real(s))  # type: ignore[method-assign]
    t0 = host.t
    r = run(host, cluster_home)
    assert r["ok"], r
    assert host.commit == NEW and "quiet" not in [s["step"] for s in r["steps"]]
    assert not any(s >= 10 for s in slept)  # no quiet poll (`poll_s` = 10 here)
    assert [w["session_id"] for w in r["working_at_stop"]] == ["s-w", "s-lead"]
    assert r["working_at_stop"][0] == {"session_id": "s-w", "order_id": "o-1",
                                       "role": "worker", "state": "working"}
    stopping = next(s for s in r["steps"] if s["step"] == "stopping")
    assert stopping == {"step": "stopping", "units": [CLI, SUP], "working": ["s-w", "s-lead"]}
    assert len(host.ran("uv")) == 1 and host.t - t0 < 60
    text = upgrade.render(r)
    assert "working at the stop: worker s-w (working, order o-1)" in text
    assert "supervisor down:" in text


def test_wait_quiet_given_still_waits_and_without_it_there_is_none(store, cluster_home):
    _busy(store, "s-w")
    host = FakeHost()
    r = run(host, cluster_home, wait_quiet_min=1)
    assert not r["ok"] and r["failed"]["step"] == "quiet"
    assert host.side_effects() == [] and host.commit == OLD
    assert upgrade.parser().parse_args([]).wait_quiet is None
    assert upgrade.parser().parse_args(["--wait-quiet", "25"]).wait_quiet == 25.0


def test_dry_run_lists_the_sessions_working_now_as_information(store, cluster_home, capsys,
                                                               monkeypatch):
    _busy(store, "s-w")
    host = FakeHost()
    monkeypatch.setattr(upgrade, "SystemRunner", lambda: host)
    monkeypatch.setattr(upgrade, "installed", lambda: ("0.1.0", OLD))
    monkeypatch.setattr(upgrade, "source_url", lambda: URL)
    monkeypatch.setattr(upgrade, "resolve_cluster_bin", lambda _g: "/opt/bin/cluster")
    assert main(["upgrade", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "working now: worker s-w (working)" in out
    assert host.side_effects() == [] and host.staged == []


def test_the_outage_excludes_the_download_and_build(store, cluster_home):
    host = FakeHost()
    host.stage_s = 600.0  # a slow download and build, before anything stops
    r = run(host, cluster_home)
    assert r["ok"], r
    first_kill = next(i for i, c in enumerate(host.calls) if c[:3] == ["systemctl", "--user",
                                                                         "kill"])
    staged = next(i for i, c in enumerate(host.calls) if c[0] == "env")
    assert staged < first_kill
    assert r["outage_s"] is not None and r["outage_s"] < 60
    assert set(r["outage"]) == {SUP, CLI}


def test_a_failed_stage_stops_nothing(store, cluster_home):
    host = FakeHost()
    host.fail_stage.add(NEW)
    r = run(host, cluster_home)
    assert not r["ok"] and r["failed"]["step"] == "stage" and not r["rolled_back"]
    assert host.side_effects() == [] and host.all_up() and host.commit == OLD
    assert r["down"] == [] and not (cluster_home / "upgrade-stage").exists()


def test_a_rollback_install_swaps_under_the_marker_too(store, cluster_home):
    host = FakeHost()
    host.no_tick = True  # the new supervisor never ticks: rolled back
    r = run(host, cluster_home, settle_s=30)
    assert not r["ok"] and r["rolled_back"] and r["rollback"]["ok"]
    assert host.marker_seen == {NEW: True, OLD: True}
    assert not (cluster_home / "upgrade.swap").exists()
    assert host.all_up() and host.commit == OLD and r["outage_s"] is not None


def test_the_marker_goes_even_when_the_install_is_interrupted(store, cluster_home):
    host = FakeHost()

    def boom() -> None:
        raise upgrade.Interrupted(15)

    host.on[f"install {NEW}"] = boom
    r = run(host, cluster_home)
    assert r["interrupted"] and r["rolled_back"]
    assert not (cluster_home / "upgrade.swap").exists()


# -- hooks during the swap (b): measured `uv tool install --force` empties the tool
# directory and refills it in place; the entry point is missing ~0.5 s, then present before
# every module is


def _stub(path: Path, body: str) -> str:
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)
    return str(path)


def _hook(command: str, payload: dict | None = None, cwd: str | None = None,
          env: dict | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["/bin/sh", "-c", command], input=json.dumps(payload or {}),
                          capture_output=True, text=True, cwd=cwd, env=env, timeout=60)


def _appears_later(path: Path, body: str, after: float) -> threading.Thread:
    def go() -> None:
        time.sleep(after)
        tmp = path.with_name(path.name + ".new")
        _stub(tmp, body)
        os.replace(tmp, path)

    t = threading.Thread(target=go)
    t.start()
    return t


@pytest.mark.parametrize("event", ["Stop", "PostToolUse", "PreToolUse"])
def test_a_hook_during_the_swap_waits_for_the_new_package_instead_of_failing(tmp_path, event):
    home = tmp_path / "ch"
    home.mkdir()
    exe = tmp_path / "bin" / "cluster"
    exe.parent.mkdir()
    ran = tmp_path / "ran"
    body = f"cat >/dev/null; echo {event} > {ran}; exit 0"
    # before: the entry point is missing mid-swap, the hook never runs (a Stop's `idle`
    # record lost, a PreToolUse refused)
    unguarded = harness.hook_entries(str(exe))[event][0]["hooks"][0]["command"]
    p = _hook(unguarded)
    assert p.returncode == (2 if event == "PreToolUse" else 127) and not ran.exists()
    # after: with the swap marker present the command waits and runs the new package
    entries = harness.hook_entries(str(exe), str(home), "s-1")
    (home / harness.SWAP_MARKER).write_text("1\n")
    t = _appears_later(exe, body, 0.6)
    remover = threading.Timer(0.8, lambda: (home / harness.SWAP_MARKER).unlink())
    remover.start()
    p = _hook(entries[event][0]["hooks"][0]["command"])
    t.join()
    remover.join()
    assert p.returncode == 0, p.stderr
    assert ran.read_text().strip() == event


def test_the_wait_is_bounded_and_a_stale_marker_is_not_waited_for(tmp_path, monkeypatch):
    home = tmp_path / "ch"
    home.mkdir()
    exe = _stub(tmp_path / "cluster", "cat >/dev/null; exit 0")
    marker = home / harness.SWAP_MARKER
    marker.write_text("1\n")
    old = time.time() - 10 * 60
    os.utime(marker, (old, old))  # a SIGKILLed upgrade's marker
    command = harness.hook_entries(exe, str(home), "s-1")["PreToolUse"][0]["hooks"][0]["command"]
    t0 = time.monotonic()
    assert _hook(command).returncode == 0
    assert time.monotonic() - t0 < 5
    assert harness.SWAP_WAIT_S <= 30  # bounded: a hook never hangs on an upgrade


def _copy_package(dst: Path) -> Path:
    pkg = dst / "cluster"
    shutil.copytree(SRC, pkg, ignore=shutil.ignore_patterns("__pycache__"))
    return pkg


def _guard_case(tmp_path: Path) -> tuple[Path, Path, dict, dict]:
    """A worker's identity in a throwaway home (no store), its worktree, and two payloads:
    a read in its worktree (allowed) and a push to the default branch (refused)"""
    home = tmp_path / "gh"
    wt = home / "clusters" / adapter.SELFTEST_CLUSTER / "wt" / adapter.SELFTEST_TASK
    wt.mkdir(parents=True)
    (wt / "README.md").write_text("x\n")
    allow = {"hook_event_name": "PreToolUse", "session_id": "x", "cwd": str(wt),
             "tool_name": "Read", "tool_input": {"file_path": str(wt / "README.md")}}
    refuse = {"hook_event_name": "PreToolUse", "session_id": "x", "cwd": str(wt),
              "tool_name": "Bash",
              "tool_input": {"command": "git push origin HEAD:refs/heads/main"}}
    return home, wt, allow, refuse


def _guard_command(exe: str, home: Path) -> str:
    user_home = str(Path.home())
    entries = harness.hook_entries(
        exe, str(home), adapter.SELFTEST_SESSION, role="worker",
        branch=f"work/{adapter.SELFTEST_CLUSTER}/{adapter.SELFTEST_TASK}", user_home=user_home,
        config_dir=f"{user_home}/.claude")
    return entries["PreToolUse"][0]["hooks"][0]["command"]


def test_a_guard_on_a_half_replaced_package_never_allows_a_refused_call(tmp_path):
    """Every state the measured swap passes through: no package at all, each module missing
    in turn (the refill order is uv's), the guard's own modules cut in half mid-write. The
    refused call never comes back allowed"""
    root = tmp_path / "site"
    root.mkdir()
    pkg = _copy_package(root)
    exe = _stub(tmp_path / "cluster", f'exec {sys.executable} -c "import sys; sys.path.insert(0,'
                f" '{root}'); from cluster.cli import main; sys.exit(main())\" \"$@\"")
    home, wt, allow, refuse = _guard_case(tmp_path)
    command = _guard_command(exe, home)
    env = harness.scrub_env(dict(os.environ))

    def code(payload: dict) -> int:
        return _hook(command, payload, cwd=str(wt), env=env).returncode

    assert (code(allow), code(refuse)) == (0, 2)  # the whole package: the guard as built
    states = []
    modules = sorted(p.name for p in SRC.glob("*.py"))
    for name in modules:
        f = pkg / name
        text = f.read_text()
        f.unlink()
        states.append((f"{name} missing", code(refuse)))
        f.write_text(text)
    for name in ("cli.py", "hook.py", "guards.py", "hook_shell.py", "roleverbs.py",
                 "ghcmd.py", "__init__.py"):
        f = pkg / name
        text = f.read_text()
        f.write_text(text[:len(text) // 2])
        states.append((f"{name} half written", code(refuse)))
        f.write_text(text)
    shutil.rmtree(pkg)
    states.append(("no package", code(refuse)))
    allowed = [s for s, c in states if c != 2]
    assert allowed == [], allowed


# -- (a) the Claude Code daemon never starts inside a cluster unit


@pytest.fixture
def systemd_run(tmp_path, monkeypatch):
    """A fake `systemd-run` that records its argv and runs the command after `--`; this
    process placed in `cluster-supervisor.service`'s cgroup"""
    log = tmp_path / "systemd-run.log"
    (tmp_path / "sbin").mkdir()
    exe = _stub(tmp_path / "sbin" / "systemd-run", f'echo "$@" >> {log}\n'
                'while [ "$1" != "--" ]; do shift; done; shift; exec "$@"')
    cgroup = tmp_path / "cgroup"
    cgroup.write_text("0::/user.slice/user-1000.slice/user@1000.service/app.slice/"
                      "cluster-supervisor.service\n")
    monkeypatch.setattr(units, "CGROUP_FILE", str(cgroup))
    real_which = shutil.which
    monkeypatch.setattr(units.shutil, "which",
                        lambda n, *a, **k: exe if n == "systemd-run" else real_which(n, *a, **k))
    return log, cgroup


def test_own_unit_reads_the_cgroup():
    base = "0::/user.slice/user-1000.slice/user@1000.service/app.slice/"
    assert units.own_unit(base + "cluster-supervisor.service\n") == units.SUPERVISOR
    assert units.own_unit(base + "cluster-client.service\n") == units.CLIENT
    assert units.own_unit(base + "app-ghostty-surface-transient-1.scope\n") is None
    assert units.own_unit(base + "cluster-claude-ab12cd34.scope\n") is None
    assert units.own_unit("") is None


def test_a_bg_call_from_the_supervisor_unit_runs_in_its_own_scope(made, fake_claude,
                                                                  systemd_run, conn):
    log, _ = systemd_run
    # before this change the call ran as the unit's child: `claude --bg` started the daemon
    # inside the unit's cgroup, and the unit's stop (KillMode=mixed) SIGKILLed it with every
    # session it hosts
    row = sessions.spawn(conn, "o-1", "lead")
    assert row["claude_session_id"] is not None
    lines = [ln for ln in log.read_text().splitlines() if ln.startswith("--user")]
    assert len(lines) == 1 and lines[0].startswith("--user --scope --collect --quiet"
                                                   " --unit=cluster-claude-")
    assert " -- claude --bg -n " in lines[0]
    assert len(fake_claude.rows()) == 1  # started once


def test_only_bg_calls_are_scoped_and_only_inside_a_unit(fake_claude, systemd_run, tmp_path):
    log, cgroup = systemd_run
    env = harness.scrub_env(dict(os.environ))
    sessions._claude(["stop", "abcdef12"], None, env)
    assert not log.exists()  # a stop starts no daemon
    cgroup.write_text("0::/user.slice/user-1000.slice/session-3.scope\n")
    sessions._claude(["--bg", "-n", "x", "--", "--bg"], str(tmp_path), env)
    assert not log.exists()  # a shell, not a cluster unit


def test_a_scope_that_cannot_be_made_runs_the_call_plain_once(fake_claude, tmp_path,
                                                              monkeypatch, made, conn):
    exe = _stub(tmp_path / "systemd-run", 'echo "Failed to connect to bus: No medium found"'
                ' >&2; exit 1')
    cgroup = tmp_path / "cg"
    cgroup.write_text("0::/user.slice/cluster-supervisor.service\n")
    monkeypatch.setattr(units, "CGROUP_FILE", str(cgroup))
    monkeypatch.setattr(units.shutil, "which", lambda n, *a, **k: exe)
    row = sessions.spawn(conn, "o-1", "lead")
    assert row["claude_session_id"] is not None and len(fake_claude.rows()) == 1


# -- (c) a spawn in progress when the supervisor stops


@pytest.fixture
def made(conn, tmp_path, fake_claude):
    _, clone = new_cluster(conn, tmp_path, config=trust.config_path())
    return clone


def test_a_spawn_cut_short_by_the_stop_is_adopted_after_the_restart_not_doubled(
        conn, made, fake_claude, monkeypatch):
    """The stop escalated to SIGKILL between `claude --bg` and the id record: the row is
    `spawning`, claimed, with no Claude id. The restarted supervisor (empty memory) adopts the
    session by name; nothing is started twice, nothing is lost"""
    with monkeypatch.context() as m:
        m.setattr(sessions, "_record_ids",
                  lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt()))
        with pytest.raises(KeyboardInterrupt):
            sessions.spawn(conn, "o-1", "lead")
    row = conn.execute("SELECT * FROM sessions").fetchone()
    assert (row["state"], row["claude_session_id"]) == ("spawning", None)
    assert row["stalled_at"] is not None  # the claim
    # the new process: fresh maps, one roster read
    d = sessions.reconcile_one(conn, row["session_id"], roster.read(), pidless_since={},
                               blocked_since={})
    assert d.action == "adopted"
    again = sessions.spawn(conn, "o-1", "lead")  # the next tick's own spawn attempt
    assert again["session_id"] == row["session_id"]
    starts = [c for c in fake_claude.calls() if "--bg" in c["argv"]
              and "--resume" not in c["argv"]]
    assert len(starts) == 1 and len(fake_claude.rows()) == 1
