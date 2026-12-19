"""`cluster upgrade` with sessions working (design 3.2 "Upgrading while sessions work"): no
wait for a quiet moment, and each situation of the outage table, the unsafe behaviour first
where there was one, then the safe one"""

import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from gitfix import new_cluster
from test_upgrade import (
    CLI,
    NEW,
    OLD,
    SUP,
    URL,
    FakeHost,
    _bump_schema_on_new_start,
    _busy,
    fake_tool_dir,
    run,
)

from cluster import adapter, doctor, harness, roster, schema, sessions, trust, units, upgrade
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
    assert "outage:" in text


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
    assert r["down"] == [] and not (cluster_home / "versions" / NEW).exists()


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
    allow = harness.ALLOW_EXIT if event == "PreToolUse" else 0
    body = f"cat >/dev/null; echo {event} > {ran}; exit {allow}"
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
    exe = _stub(tmp_path / "cluster", f"cat >/dev/null; exit {harness.ALLOW_EXIT}")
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
    # loud: before this change the plain call left no trace
    ev = conn.execute("SELECT payload FROM events WHERE type = 'claude_unscoped'").fetchall()
    assert len(ev) == 1 and json.loads(ev[0]["payload"])["unit"] == units.SUPERVISOR
    found = doctor.doctor(vendors=False)
    assert found["claude_unscoped"]["unit"] == units.SUPERVISOR
    assert any("without a scope of its own" in p for p in found["problems"])
    # the next call that gets its scope clears the record
    ok = _stub(tmp_path / "systemd-run-ok", 'while [ "$1" != "--" ]; do shift; done; shift;'
               ' exec "$@"')
    monkeypatch.setattr(units.shutil, "which", lambda n, *a, **k: ok)
    sessions._claude(["--bg", "-n", "y"], str(tmp_path), harness.scrub_env(dict(os.environ)))
    assert doctor.doctor(vendors=False)["claude_unscoped"] is None


def test_no_systemd_run_inside_a_unit_is_loud_too(fake_claude, tmp_path, monkeypatch, conn):
    cgroup = tmp_path / "cg"
    cgroup.write_text("0::/user.slice/cluster-client.service\n")
    monkeypatch.setattr(units, "CGROUP_FILE", str(cgroup))
    real_which = shutil.which
    monkeypatch.setattr(units.shutil, "which",
                        lambda n, *a, **k: None if n == "systemd-run" else real_which(n, *a, **k))
    sessions._claude(["--bg", "-n", "x"], str(tmp_path), harness.scrub_env(dict(os.environ)))
    rec = units.unscoped_record()
    assert rec is not None and rec["unit"] == units.CLIENT and "not on PATH" in str(rec["reason"])
    assert conn.execute("SELECT COUNT(*) FROM events WHERE type = 'claude_unscoped'"
                        ).fetchone()[0] == 1


# -- a claude process inside a unit about to stop: found, and the upgrade refuses


def _proc(root: Path, pid: int, argv: list[str], cgroup: str) -> None:
    d = root / str(pid)
    d.mkdir(parents=True)
    (d / "cmdline").write_bytes(b"\0".join(a.encode() for a in argv) + b"\0")
    (d / "cgroup").write_text(f"0::/user.slice/user-1000.slice/user@1000.service/{cgroup}\n")


@pytest.fixture
def proc_table(tmp_path, monkeypatch):
    root = tmp_path / "proc"
    root.mkdir()
    monkeypatch.setattr(units, "PROC_ROOT", root)
    _proc(root, 300, ["/usr/bin/bash"], "app.slice/cluster-supervisor.service")
    _proc(root, 301, ["claude", "bg-spare", "--bg-spare", "/tmp/x.sock"],
          "app.slice/app-ghostty-transient-1.scope")  # a terminal's daemon: safe
    _proc(root, 302, ["/opt/claude/versions/2.1.340", "--resume", "x.jsonl"],
          "app.slice/cluster-claude-ab12cd34.scope")  # a session in its own scope: safe
    return root


def test_claude_processes_are_found_by_their_cgroup(proc_table):
    assert units.claude_in_units() == []
    _proc(proc_table, 400, ["/home/u/.local/bin/claude", "daemon", "run"],
          "app.slice/cluster-supervisor.service")
    _proc(proc_table, 401, ["/home/u/.local/share/claude/versions/2.1.340", "--resume", "y"],
          "app.slice/cluster-client.service")
    assert units.claude_in_units() == [
        {"pid": 400, "unit": units.SUPERVISOR, "role": "daemon"},
        {"pid": 401, "unit": units.CLIENT, "role": "session"}]
    assert units.claude_in_units((units.CLIENT,)) == [
        {"pid": 401, "unit": units.CLIENT, "role": "session"}]
    found = doctor.doctor(vendors=False)
    assert len(found["claude_in_units"]) == 2
    assert any("claude daemon pid 400 runs inside cluster-supervisor.service" in p
               and "every session it hosts" in p for p in found["problems"])


def test_the_upgrade_refuses_to_stop_a_unit_with_claude_inside_unless_told(
        store, cluster_home, proc_table):
    _proc(proc_table, 400, ["claude", "daemon", "run"], "app.slice/cluster-supervisor.service")
    for dry in (False, True):
        host = FakeHost()
        r = run(host, cluster_home, dry_run=dry)
        assert not r["ok"] and r["failed"]["step"] == "sessions_in_unit", r
        assert "claude daemon pid 400" in r["failed"]["detail"]
        assert "--allow-kill-sessions" in r["failed"]["detail"]
        assert host.side_effects() == [] and host.staged == [] and host.all_up()
    host = FakeHost()
    r = run(host, cluster_home, allow_kill_sessions=True)
    assert r["ok"] and host.commit == NEW
    assert any("--allow-kill-sessions" in n and "pid 400" in n for n in r["notes"])
    assert upgrade.parser().parse_args(["--allow-kill-sessions"]).allow_kill_sessions


# -- the outage, the commit, the schema


def test_the_outage_runs_from_the_first_stop_to_the_verified_tick(store, cluster_home):
    host = FakeHost()
    killed: list[float] = []
    host.on[f"kill {CLI}"] = lambda: killed.append(host.t)
    host.linger = {SUP: 7.0}  # the supervisor takes 7 s to finish its step
    r = run(host, cluster_home)
    assert r["ok"], r
    assert host.tick_at is not None and r["outage_s"] == round(host.tick_at - killed[0], 3)
    assert r["outage_s"] > r["outage"][SUP]  # the client's stop and the tick are in it


def test_a_short_commit_is_resolved_by_the_stage_and_installed_in_full(store, cluster_home):
    host = FakeHost()
    host.real_stage = True
    r = run(host, cluster_home, to=NEW[:9])
    assert r["ok"] and r["to"] == NEW
    assert not host.ran("git")  # a SHA is not looked up
    stage = next(c for c in host.calls if c[0] == "env")
    assert stage[-1].endswith(f"@{NEW[:9]}") and f"/versions/{NEW[:9]}/" in stage[1]
    assert [c[-1] for c in host.ran("uv")] == [f"git+{URL}@{NEW}"]  # nothing to fetch


def test_a_schema_raise_is_refused_before_anything_stops_unless_told(store, cluster_home):
    host = FakeHost()
    host.target_schema = schema.SCHEMA_VERSION + 1
    r = run(host, cluster_home)
    assert not r["ok"] and r["failed"]["step"] == "schema"
    assert "--allow-schema-change" in r["failed"]["detail"]
    assert host.side_effects() == [] and host.all_up() and host.commit == OLD
    for opts in ({"allow_schema_change": True}, {"wait_quiet_min": 1}):
        host = FakeHost()
        host.target_schema = schema.SCHEMA_VERSION + 1
        r = run(host, cluster_home, **opts)
        assert r["ok"] and host.commit == NEW, (opts, r)
        assert any(s["step"] == "schema_change" for s in r["steps"])


def test_a_dry_run_says_plainly_it_did_not_check_the_schema(store, cluster_home):
    """The dry run builds nothing, so it cannot know the target's schema: it says so rather
    than pass for a run the real upgrade would refuse"""
    host = FakeHost()
    host.target_schema = schema.SCHEMA_VERSION + 1
    r = run(host, cluster_home, dry_run=True)
    assert r["ok"] and host.side_effects() == [] and r["schema_checked"] is False
    text = upgrade.render(r)
    assert "schema check not performed in a dry run" in text, text
    # nothing to build, nothing to say
    host = FakeHost(commit=NEW)
    host.stale_ui = True
    r = run(host, cluster_home, to=NEW, dry_run=True)
    assert "schema_checked" not in r


# -- (b) the switch: one rename forward, one back


class LinkHost(FakeHost):
    """`cluster_bin` is a real symlink; the commit doctor reports is the one its target
    prints (the fake entry points of `fake_tool_dir`)"""

    def __init__(self, link: Path) -> None:
        super().__init__()
        self.link = link
        self.real_stage = True

    def run(self, argv, timeout=None):
        out = subprocess.run([str(self.link)], capture_output=True, text=True)
        self.commit = out.stdout.strip() or "none"
        return super().run(argv, timeout)


def _linked(tmp_path: Path, cluster_home: Path) -> tuple[Path, Path]:
    """The live install a previous upgrade made (`versions/OLD`), a leftover version, and
    `cluster_bin` pointing at the live one"""
    old = cluster_home / "versions" / OLD
    fake_tool_dir(old / "tools", old / "bin", OLD)
    junk = cluster_home / "versions" / ("c" * 40)
    fake_tool_dir(junk / "tools", junk / "bin", "c" * 40)
    link = tmp_path / "bin" / "cluster"
    link.parent.mkdir(parents=True)
    entry = old / "tools" / upgrade.TOOL_NAME / "bin" / "cluster"
    link.symlink_to(entry)
    return link, entry


def _run_linked(host: LinkHost, link: Path, cluster_home: Path, **opts) -> dict:
    host.home = cluster_home
    return upgrade.upgrade(upgrade.Options(poll_s=10, **opts), host, cluster_bin=str(link),
                           root=cluster_home, version=("0.1.0", OLD), url=URL)


def test_the_switch_is_one_rename_and_keeps_the_previous_version(store, cluster_home,
                                                                 tmp_path):
    link, old_entry = _linked(tmp_path, cluster_home)
    host = LinkHost(link)
    r = _run_linked(host, link, cluster_home)
    assert r["ok"], r
    new_entry = cluster_home / "versions" / NEW / "tools" / upgrade.TOOL_NAME / "bin" / "cluster"
    assert os.readlink(link) == str(new_entry) and host.commit == NEW
    assert host.ran("uv") == []  # nothing installed in the outage: a rename
    steps = [s["step"] for s in r["steps"]]
    assert steps.index("staged") < steps.index("stopping") < steps.index("switched")
    assert next(s for s in r["steps"] if s["step"] == "installed")["atomic"] is True
    # the live version and the one before it stay; older ones go
    assert sorted(p.name for p in (cluster_home / "versions").iterdir()) == [OLD, NEW]
    assert old_entry.is_file()
    assert not (cluster_home / "upgrade.swap").exists()


def test_the_rollback_is_one_rename_back(store, cluster_home, tmp_path):
    link, old_entry = _linked(tmp_path, cluster_home)
    host = LinkHost(link)
    host.no_tick = True  # the new supervisor never ticks: rolled back
    r = _run_linked(host, link, cluster_home, settle_s=30)
    assert not r["ok"] and r["rolled_back"] and r["rollback"]["ok"], r
    assert os.readlink(link) == str(old_entry) and host.commit == OLD
    assert host.ran("uv") == []  # no network, no build: the old tree is still there
    assert host.all_up()


#: Another process watching the link while the test flips it: it reads the link (`readlink`)
#: and execs it in turns, until it has run `runs` processes (or 30 s passed), and prints what
#: it saw as one JSON object (the first few anomalies of each kind, and their counts). A
#: process of its own: a thread would compete with the flipping loop for the GIL and start a
#: handful of processes at most
_WATCHER = r"""
import json, os, subprocess, sys, time
link, runs, targets = sys.argv[1], int(sys.argv[2]), sys.argv[3:]
seen = {"links": 0, "bad_links": [], "ran": {}, "kernel_dir": 0, "bad_runs": [], "bad": 0}
deadline = time.monotonic() + 30.0


def bad(kind, what):
    seen["bad"] += 1
    if len(seen[kind]) < 5:
        seen[kind].append(what)

while sum(seen["ran"].values()) < runs and time.monotonic() < deadline:
    for _ in range(20):
        try:
            target = os.readlink(link)
        except OSError as e:
            target = f"{type(e).__name__}: {e}"
        seen["links"] += 1
        if target not in targets:
            bad("bad_links", target)
    try:
        p = subprocess.run([link], capture_output=True, text=True)
    except (PermissionError, IsADirectoryError):
        seen["kernel_dir"] += 1  # execve walked the link to a directory (EACCES)
        continue
    except OSError as e:
        bad("bad_runs", f"{type(e).__name__}: {e}")
        continue
    if (p.returncode, p.stdout, p.stderr) == (0, "", ""):
        seen["kernel_dir"] += 1  # sh opened its script through the link as a directory: EOF
    elif p.returncode == 0 and p.stdout in ("v1\n", "v2\n"):
        v = p.stdout.strip()
        seen["ran"][v] = seen["ran"].get(v, 0) + 1
    else:
        bad("bad_runs", repr((p.returncode, p.stdout, p.stderr)))
print(json.dumps(seen))
"""


def test_a_process_starting_during_the_switch_runs_one_whole_version(tmp_path):
    """Real processes exec the link while it flips back and forth (`point`: one `rename(2)` of
    a symlink): the link always names one whole version, never none, and every process runs
    v1 or v2, never a mix and never a missing entry point.

    The Linux kernel of CI's runners (7.0, azure) has a path-walk race of its own: a lookup
    through a symlink that `rename(2)` is replacing at that instant can end on a directory.
    Measured there with this setup: 5 of 1.5M `open`s of the link read EISDIR, and 1 of 12.7k
    `/bin/sh <link>` runs exited 0 with no output (dash takes the failed read of its script
    for EOF), while 3.5M `readlink`s never saw anything but a whole target. Such a run is the
    kernel's: it is counted apart (`kernel_dir`) and bounded, never taken for a version. A
    missing link (ENOENT, exit 127), a wrong version or a partial target always fails"""
    entries = []
    for v in ("v1", "v2"):
        e = tmp_path / v / "cluster"
        e.parent.mkdir()
        e.write_text(f"#!/bin/sh\necho {v}\n")
        e.chmod(0o755)
        entries.append(str(e))
    link = tmp_path / "cluster"
    link.symlink_to(entries[0])
    watcher = subprocess.Popen([sys.executable, "-c", _WATCHER, str(link), "100", *entries],
                               stdout=subprocess.PIPE, text=True)
    i = 0
    try:
        while watcher.poll() is None:
            upgrade.point(str(link), entries[(i + 1) % 2])
            i += 1
        out, _ = watcher.communicate(timeout=10)
    finally:
        if watcher.poll() is None:
            watcher.kill()
            watcher.wait()
    assert watcher.returncode == 0, out
    seen = json.loads(out)
    assert seen["bad"] == 0, seen
    ran = seen["ran"]
    # processes started while the link flipped: both versions ran, nearly every start ran one
    assert ran.get("v1") and ran.get("v2"), seen
    assert sum(ran.values()) >= 20 and seen["kernel_dir"] <= max(2, sum(ran.values()) // 10), seen
    assert i >= 2  # the link did flip under it
    assert not list(tmp_path.glob("cluster.upgrade-*"))


# -- (c) a spawn in progress when the supervisor stops


@pytest.fixture
def made(conn, tmp_path, fake_claude):
    _, clone = new_cluster(conn, tmp_path, config=trust.config_path())
    return clone


def test_a_spawn_cut_short_by_the_stop_is_adopted_after_the_restart_not_doubled(
        conn, made, fake_claude, cluster_home):
    """The stop escalated to SIGKILL between `claude --bg` and the id record: the row is
    `spawning`, claimed, with no Claude id. The restarted supervisor (empty memory) adopts the
    session by name; nothing is started twice, nothing is lost. The spawn runs in a process of
    its own, SIGKILLed for real once its `claude --bg` has run"""
    child = subprocess.Popen(
        [sys.executable, "-c",
         "import time\n"
         "from cluster import db, sessions\n"
         "sessions._record_ids = lambda *a, **k: time.sleep(600)\n"
         "sessions.spawn(db.connect(), 'o-1', 'lead')\n"],
        env=dict(os.environ), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        deadline = time.monotonic() + 60
        while not fake_claude.rows():
            assert child.poll() is None, child.stderr.read() if child.stderr else ""
            assert time.monotonic() < deadline, "the child never ran claude --bg"
            time.sleep(0.05)
        child.send_signal(signal.SIGKILL)
        assert child.wait(timeout=30) == -signal.SIGKILL
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()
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


# -- review round 3: unknowns refuse, the restore, the staged build's lifetime


def test_a_store_whose_schema_cannot_be_read_is_a_possible_change(store, cluster_home,
                                                                  monkeypatch):
    def unreadable(_root):
        raise sqlite3.DatabaseError("file is not a database")

    monkeypatch.setattr(upgrade, "store_version", unreadable)
    host = FakeHost()
    r = run(host, cluster_home)
    assert not r["ok"] and r["failed"]["step"] == "schema"
    assert "store's schema version could not be read" in r["failed"]["detail"]
    assert host.side_effects() == [] and host.all_up() and host.commit == OLD
    # told: it goes ahead
    monkeypatch.setattr(upgrade, "store_version", lambda _root: schema.SCHEMA_VERSION)
    calls = iter([unreadable, None])

    def first_unreadable(root):
        fn = next(calls, None)
        if fn is not None:
            return fn(root)
        return schema.SCHEMA_VERSION

    monkeypatch.setattr(upgrade, "store_version", first_unreadable)
    host = FakeHost()
    assert run(host, cluster_home, allow_schema_change=True)["ok"] and host.commit == NEW


def test_a_staged_build_that_cannot_report_its_schema_is_a_possible_change(store,
                                                                          cluster_home):
    host = FakeHost()
    host.target_schema = None
    r = run(host, cluster_home)
    assert not r["ok"] and r["failed"]["step"] == "schema"
    assert "staged build did not report its schema version" in r["failed"]["detail"]
    assert "--allow-schema-change" in r["failed"]["detail"]
    assert host.side_effects() == [] and host.commit == OLD
    for opts in ({"allow_schema_change": True}, {"wait_quiet_min": 1}):
        host = FakeHost()
        host.target_schema = None
        r = run(host, cluster_home, **opts)
        assert r["ok"] and host.commit == NEW, (opts, r)


def test_an_unreadable_process_of_this_user_refuses_like_a_claude_in_a_unit(
        store, cluster_home, proc_table):
    _proc(proc_table, 500, ["claude", "daemon", "run"], "app.slice/cluster-supervisor.service")
    (proc_table / "500" / "cmdline").chmod(0)
    try:
        if os.access(proc_table / "500" / "cmdline", os.R_OK):
            pytest.skip("running as a user who reads anything")
        found, unreadable = units.scan_claude()
        assert found == [] and unreadable == [500]
        for dry in (False, True):
            host = FakeHost()
            r = run(host, cluster_home, dry_run=dry)
            assert not r["ok"] and r["failed"]["step"] == "sessions_in_unit"
            assert "1 process(es) of this user could not be read (pid 500)" in (
                r["failed"]["detail"])
            assert host.side_effects() == []
        assert doctor.doctor(vendors=False)["proc_unreadable"] == [500]
        host = FakeHost()
        assert run(host, cluster_home, allow_kill_sessions=True)["ok"]
    finally:
        (proc_table / "500" / "cmdline").chmod(0o644)


def test_a_rollback_under_allow_schema_change_restores_the_store_with_the_old_version(
        store, cluster_home):
    """The new code migrated the store and its verify failed: told the schema may change,
    the upgrade goes back to the previous code and the copy from before the install"""
    host = FakeHost()
    host.no_tick = True
    _bump_schema_on_new_start(host, store)
    r = run(host, cluster_home, allow_schema_change=True)
    assert not r["ok"] and r["failed"]["step"] == "verify"
    assert r["rolled_back"] and r["rollback"]["ok"], r
    assert r["rollback"]["restored"] == r["backup"]
    assert host.commit == OLD and host.all_up()
    assert "restored" in [s["step"] for s in r["steps"]]
    # the cluster works on it: the old code's version, every order still there
    assert upgrade.store_version(cluster_home) == schema.SCHEMA_VERSION
    assert store.execute("SELECT count(*) FROM orders").fetchone()[0] >= 1
    found = doctor.doctor(vendors=False)
    assert found["schema_version"] == found["schema_expected"]
    assert not any("schema" in p for p in found["problems"])
    assert any("restored from" in n for n in r["notes"])


def test_a_failed_upgrade_removes_its_staged_build(store, cluster_home, tmp_path):
    link, old_entry = _linked(tmp_path, cluster_home)
    host = LinkHost(link)
    host.no_tick = True
    r = _run_linked(host, link, cluster_home, settle_s=30)
    assert r["rolled_back"] and os.readlink(link) == str(old_entry)
    assert not (cluster_home / "versions" / NEW).exists()
    assert any(s["step"] == "stage_removed" for s in r["steps"])
    # refused before anything stopped: the build goes too
    host = LinkHost(link)
    host.target_schema = schema.SCHEMA_VERSION + 1
    r = _run_linked(host, link, cluster_home)
    assert r["failed"]["step"] == "schema" and not (cluster_home / "versions" / NEW).exists()


def test_a_version_a_process_still_runs_from_is_kept(store, cluster_home, tmp_path,
                                                     proc_table):
    link, _ = _linked(tmp_path, cluster_home)
    junk = cluster_home / "versions" / ("c" * 40)
    _proc(proc_table, 600, [sys.executable, str(junk / "tools" / "x" / "bin" / "cluster"), "ui"],
          "app.slice/session.scope")
    host = LinkHost(link)
    r = _run_linked(host, link, cluster_home)
    assert r["ok"] and junk.is_dir()
    assert any(f"kept {junk}: pid 600" in n for n in r["notes"])


def test_the_report_says_when_the_live_install_predates_the_hook_protocol(
        store, cluster_home, tmp_path, monkeypatch):
    import test_upgrade

    monkeypatch.setattr(test_upgrade, "PRE_PROTOCOL", {OLD})
    link, old_entry = _linked(tmp_path, cluster_home)
    host = LinkHost(link)
    r = _run_linked(host, link, cluster_home)
    assert r["ok"] and r["hook_protocol"] is True
    # a rollback to the older install
    link2, _ = _linked(tmp_path / "again", cluster_home / "h2")
    host = LinkHost(link2)
    host.no_tick = True
    r = _run_linked(host, link2, cluster_home / "h2", settle_s=30)
    assert r["rolled_back"] and r["hook_protocol"] is False
    assert any("predates the explicit-allow hook protocol" in n for n in r["notes"])
    assert "predates" in upgrade.render(r)


def test_doctor_counts_the_calls_an_older_install_answered(cluster_home):
    import time as time_

    run_dir = cluster_home / "run"
    run_dir.mkdir(parents=True)
    now = int(time_.time())
    (run_dir / harness.FALLBACK_FILE).write_text(f"{now - 90000}\n{now - 60}\n{now}\n")
    found = doctor.doctor(vendors=False)
    assert found["hook_fallback"] == {"last_day": 2, "last": float(now)}
    assert any("2 PreToolUse call(s) in the last day" in p for p in found["problems"])
