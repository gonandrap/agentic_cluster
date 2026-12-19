"""Tests for the three layers preventing codex and agy holders from outliving pytest runs:
1. Safe force-kill fallback in fake_codex / fake_agy teardown (`teardown_holders`).
2. Session-scoped basetemp safety-net sweep (`sweep_basetemp`).
3. Test-only self-exit watchdog in `codex_holder` and `agy_holder`, plus env propagation
   through vendor/supervisor spawn paths.
"""

import contextlib
import os
import secrets
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from holder_cleanup import force_kill_holder, sweep_basetemp, teardown_holders, verify_holder_pid
from homeguard import REAL_CLUSTER_HOME, REAL_HOME
from supfix import make

from cluster import guards, harness, procs, sessions
from cluster.vendors import agy, agy_holder, codex, holder

CID, TASK, SID = "k-0123abcd", "t-1", "s-0000aaaa"

#: Stub holder that acquires the session lock, records its pid + pid_started + child group,
#: and ignores both the `stop` file and SIGTERM (so only SIGKILL ends it).
_STUBBORN_HOLDER_CODE = """\
import fcntl, json, os, signal, subprocess, sys, time
from pathlib import Path

d = Path(sys.argv[1])
vendor = sys.argv[2]
mark = sys.argv[3]
signal.signal(signal.SIGTERM, signal.SIG_IGN)

fd = os.open(d / "lock", os.O_RDWR | os.O_CREAT, 0o600)
fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

child_env = dict(os.environ)
if mark:
    child_env["CLUSTER_SESSION_MARK"] = mark
child_code = "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(300)"
child = subprocess.Popen(
    [sys.executable, "-c", child_code],
    start_new_session=True,
    env=child_env,
)
tool_child = None
if vendor == "codex":
    tool_child = subprocess.Popen(
        [sys.executable, "-c", child_code],
        start_new_session=True,
        env=child_env,
    )

def lstart(pid: int) -> str | None:
    p = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True,
                       env={"PATH": "/bin:/usr/bin", "LC_ALL": "C"})
    return p.stdout.strip() or None

state = {
    "pid": os.getpid(),
    "pid_started": lstart(os.getpid()),
    "status": "idle",
}
if vendor == "agy":
    state["agy_pgid"] = child.pid
    state["agy_started"] = lstart(child.pid)
else:
    state["child_pgid"] = child.pid
    state["child_started"] = lstart(child.pid)
    if tool_child is not None:
        state["child_groups"] = [[tool_child.pid, lstart(tool_child.pid)]]
        state["tool_pgid"] = tool_child.pid

tmp = d / f".state.json.{os.getpid()}.tmp"
tmp.write_text(json.dumps(state))
os.replace(tmp, d / "state.json")

time.sleep(300)
"""


def _wait(pred: Callable[[], bool], timeout: float = 15.0, msg: str = "") -> None:
    deadline = time.monotonic() + timeout
    while not pred():
        assert time.monotonic() < deadline, msg or "timed out waiting for condition"
        time.sleep(0.05)


def _group_live(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except OSError:
        return False


def _spawn_sleeper() -> subprocess.Popen[bytes]:
    return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"])


def _spawn_stubborn_holder(d: Path, vendor: str, *,
                           with_mark: bool = False) -> subprocess.Popen[bytes]:
    d.mkdir(parents=True, exist_ok=True)
    mark = secrets.token_hex(16) if with_mark else ""
    p = subprocess.Popen(
        [sys.executable, "-c", _STUBBORN_HOLDER_CODE, str(d), vendor, mark],
        start_new_session=True,
    )
    alive_fn = agy.alive if vendor == "agy" else holder.alive
    _wait(lambda: alive_fn(d) and bool(holder.read_json(d / "state.json").get("pid")),
          timeout=10.0, msg=f"stubborn {vendor} holder did not start")
    return p


def _codex_spec(cluster_home: Path, sid: str = SID) -> dict[str, Any]:
    home = os.environ["HOME"]
    branch = f"work/{CID}/{TASK}"
    ctx = guards.context(holder.identity_env(str(cluster_home), sid, "worker", branch, home))
    Path(ctx.own[0]).mkdir(parents=True, exist_ok=True)
    return {
        "vendor": "codex", "role": "worker", "session_id": sid, "cluster_id": CID,
        "cluster_home": str(cluster_home), "user_home": home, "branch": branch,
        "cwd": ctx.own[0], "cluster_bin": "cluster", "model": "gpt-test", "effort": "low",
        "system_prompt": "ROLE-PROMPT", "name": f"{CID}-worker-{TASK}-1",
        "dir": str(codex.session_dir(cluster_home, CID, sid)),
        "transcript": str(codex.transcript_path(cluster_home, CID, sid)),
    }


def _agy_spec(cluster_home: Path, sid: str = SID) -> dict[str, Any]:
    home = os.environ["HOME"]
    branch = f"work/{CID}/{TASK}"
    ctx = guards.context(agy.identity_env(str(cluster_home), sid, "worker", branch, home))
    Path(ctx.own[0]).mkdir(parents=True, exist_ok=True)
    return {
        "vendor": "agy", "role": "worker", "session_id": sid, "cluster_id": CID,
        "cluster_home": str(cluster_home), "user_home": home, "branch": branch,
        "cwd": ctx.own[0], "cluster_bin": "cluster", "model": "gemini-3.8-flash", "effort": "low",
        "system_prompt": "ROLE-PROMPT", "name": f"{CID}-worker-{TASK}-1",
        "dir": str(agy.session_dir(cluster_home, CID, sid)),
        "transcript": str(agy.transcript_path(cluster_home, CID, sid)),
    }


class _StubFake:
    def __init__(self) -> None:
        self.kill_all_calls = 0

    def kill_all(self) -> None:
        self.kill_all_calls += 1


# -- Layer 1: teardown fallback and safe PID verification


@pytest.mark.parametrize("vendor,kill_first,expected_msg", [
    ("codex", False, "a codex holder outlived its test"),
    ("agy", True, "an agy holder outlived its test"),
])
def test_teardown_force_kills_holder_ignoring_stop_and_reaps_children(
        tmp_path: Path, vendor: str, kill_first: bool, expected_msg: str) -> None:
    root = tmp_path / vendor
    d = root / CID / SID
    p = _spawn_stubborn_holder(d, vendor, with_mark=(vendor == "codex"))
    state = holder.read_json(d / "state.json")
    holder_pid = int(state["pid"])
    child_pgid = int(state["agy_pgid"] if vendor == "agy" else state["child_pgid"])
    tool_pgid = state.get("tool_pgid")
    stub_fake = _StubFake()

    try:
        with pytest.raises(AssertionError, match=expected_msg):
            teardown_holders(root, vendor, stub_fake, grace=0.2, kill_fake_first=kill_first)

        assert stub_fake.kill_all_calls >= 1
        alive_fn = agy.alive if vendor == "agy" else holder.alive
        assert not alive_fn(d)
        assert not procs.alive(holder_pid)
        assert not _group_live(child_pgid)
        if isinstance(tool_pgid, int):
            assert not _group_live(tool_pgid)
    finally:
        with contextlib.suppress(OSError):
            os.kill(holder_pid, signal.SIGKILL)
        with contextlib.suppress(OSError):
            os.killpg(child_pgid, signal.SIGKILL)
        if isinstance(tool_pgid, int):
            with contextlib.suppress(OSError):
                os.killpg(tool_pgid, signal.SIGKILL)
        with contextlib.suppress(subprocess.TimeoutExpired):
            p.wait(timeout=5)


def test_verify_holder_pid_never_kills_reused_or_unrelated_or_unsafe_pids(tmp_path: Path) -> None:
    d = tmp_path / "codex" / CID / SID
    d.mkdir(parents=True)
    unrelated = _spawn_sleeper()
    try:
        assert not verify_holder_pid(0, d, {})
        assert not verify_holder_pid(1, d, {})
        assert not verify_holder_pid(-5, d, {})
        assert not verify_holder_pid(True, d, {})
        assert not verify_holder_pid(os.getpid(), d, {
            "pid_started": holder.start_time(os.getpid()),
        })

        # Unrelated process with mismatched pid_started (simulates PID reuse)
        holder.write_json(d / "state.json", {
            "pid": unrelated.pid,
            "pid_started": "Mon Jan  1 00:00:00 1990",
        })
        assert not verify_holder_pid(unrelated.pid, d, holder.read_json(d / "state.json"))
        force_kill_holder(d, "codex", term_grace=0.1, kill_grace=0.1)
        assert procs.alive(unrelated.pid)

        # Unrelated process with no pid_started and cmdline not naming d
        holder.write_json(d / "state.json", {"pid": unrelated.pid})
        assert not verify_holder_pid(unrelated.pid, d, holder.read_json(d / "state.json"))
        force_kill_holder(d, "codex", term_grace=0.1, kill_grace=0.1)
        assert procs.alive(unrelated.pid)

        # Positive case: matching pid_started
        started = holder.start_time(unrelated.pid)
        assert started is not None
        assert verify_holder_pid(unrelated.pid, d, {"pid": unrelated.pid, "pid_started": started})
    finally:
        unrelated.kill()
        unrelated.wait(timeout=5)


# -- Layer 2: session-scoped basetemp safety-net sweep


def test_sweep_basetemp_handles_none_missing_empty_and_real_cluster_home(tmp_path: Path) -> None:
    missing = tmp_path / "does-not-exist"
    assert sweep_basetemp(None) == []
    assert sweep_basetemp(missing) == []
    assert not missing.exists()  # never creates a temp dir

    empty = tmp_path / "empty"
    empty.mkdir()
    assert sweep_basetemp(empty) == []
    assert sweep_basetemp(REAL_CLUSTER_HOME) == []
    assert sweep_basetemp(REAL_HOME) == []


def test_sweep_basetemp_kills_and_reaps_codex_and_agy_holders_idempotently(
        tmp_path: Path) -> None:
    basetemp = tmp_path / "basetemp"
    codex_d = basetemp / "popen-gw0" / "test_a" / "cluster-home" / "codex" / CID / "s-00001111"
    agy_d = basetemp / "popen-gw1" / "test_b" / "cluster-home" / "agy" / CID / "s-00002222"
    p_codex = _spawn_stubborn_holder(codex_d, "codex", with_mark=True)
    p_agy = _spawn_stubborn_holder(agy_d, "agy")
    codex_state = holder.read_json(codex_d / "state.json")
    agy_state = holder.read_json(agy_d / "state.json")

    try:
        swept = sweep_basetemp(basetemp, grace=0.2)
        swept_dirs = {d for _, d in swept}
        assert codex_d in swept_dirs and agy_d in swept_dirs

        assert not holder.alive(codex_d)
        assert not agy.alive(agy_d)
        assert not procs.alive(int(codex_state["pid"]))
        assert not procs.alive(int(agy_state["pid"]))
        assert not _group_live(int(codex_state["child_pgid"]))
        assert not _group_live(int(agy_state["agy_pgid"]))
        assert not _group_live(int(codex_state["tool_pgid"]))

        # Idempotent second sweep succeeds cleanly
        sweep_basetemp(basetemp, grace=0.2)
    finally:
        for proc in (p_codex, p_agy):
            with contextlib.suppress(OSError):
                proc.kill()
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=5)
        for pgid in (int(codex_state["child_pgid"]), int(agy_state["agy_pgid"]),
                     int(codex_state["tool_pgid"])):
            with contextlib.suppress(OSError):
                os.killpg(pgid, signal.SIGKILL)


# -- Layer 3: test-only self-exit watchdog (real codex and agy holders)


def test_parse_test_owner_handles_plain_pid_lstart_and_invalid_values() -> None:
    assert holder.parse_test_owner(None) is None
    assert holder.parse_test_owner("") is None
    assert holder.parse_test_owner("   ") is None
    assert holder.parse_test_owner("not-a-pid") is None
    assert holder.parse_test_owner("0") is None
    assert holder.parse_test_owner("1") is None
    assert holder.parse_test_owner(str(os.getpid())) is None
    assert holder.parse_test_owner(f"{os.getpid()}:Mon Jan  1 00:00:00 2026") is None
    other = os.getpid() + 1000
    assert holder.parse_test_owner(str(other)) == (other, None)
    assert holder.parse_test_owner(f"{other}:") == (other, None)
    assert holder.parse_test_owner(f"{other}:Sat Dec 19 00:45:37 2026") == (
        other, "Sat Dec 19 00:45:37 2026"
    )


def test_codex_holder_self_exits_and_reaps_child_when_test_owner_is_sigkilled(
        cluster_home: Path, fake_codex) -> None:
    owner = _spawn_sleeper()
    try:
        spec = _codex_spec(cluster_home)
        d = Path(spec["dir"])
        env = {**os.environ, holder.TEST_OWNER_ENV: holder.format_test_owner(owner.pid)}
        holder.start_holder(d, spec, "hello", env, cli=codex.CLI, verb=codex.HOLDER_VERB)
        state = holder.read_json(d / "state.json")
        holder_pid = int(state["pid"])
        assert holder.alive(d)
        assert isinstance(state.get("pid_started"), str) and state["pid_started"]
        assert fake_codex.live()

        # Simulate OOM/SIGKILL of pytest: no stop file is written
        os.kill(owner.pid, signal.SIGKILL)
        owner.wait(timeout=5)

        _wait(lambda: not holder.alive(d) and not procs.alive(holder_pid)
              and fake_codex.live() == [],
              timeout=15.0, msg="codex holder or fake codex outlived SIGKILLed owner")
        assert not (d / "stop").exists()
    finally:
        with contextlib.suppress(OSError):
            owner.kill()
        with contextlib.suppress(subprocess.TimeoutExpired):
            owner.wait(timeout=5)


def test_agy_holder_self_exits_and_reaps_child_when_test_owner_is_sigkilled(
        cluster_home: Path, fake_agy) -> None:
    owner = _spawn_sleeper()
    try:
        spec = _agy_spec(cluster_home)
        d = Path(spec["dir"])
        env = {**os.environ, holder.TEST_OWNER_ENV: holder.format_test_owner(owner.pid)}
        agy.start_holder(d, spec, "hello", env)
        state = agy._read(d / "state.json")
        holder_pid = int(state["pid"])
        assert agy.alive(d)
        assert isinstance(state.get("pid_started"), str) and state["pid_started"]
        assert fake_agy.live()

        # Simulate OOM/SIGKILL of pytest: no stop file is written
        os.kill(owner.pid, signal.SIGKILL)
        owner.wait(timeout=5)

        _wait(lambda: not agy.alive(d) and not procs.alive(holder_pid)
              and fake_agy.live() == [],
              timeout=15.0, msg="agy holder or fake agy outlived SIGKILLed owner")
        assert not (d / "stop").exists()
    finally:
        with contextlib.suppress(OSError):
            owner.kill()
        with contextlib.suppress(subprocess.TimeoutExpired):
            owner.wait(timeout=5)


def test_holders_self_exit_when_session_dir_disappears(
        cluster_home: Path, fake_codex, fake_agy) -> None:
    owner = _spawn_sleeper()
    try:
        env = {**os.environ, holder.TEST_OWNER_ENV: holder.format_test_owner(owner.pid)}

        cspec = _codex_spec(cluster_home, "s-0000c0de")
        cd = Path(cspec["dir"])
        holder.start_holder(cd, cspec, "hello", env, cli=codex.CLI, verb=codex.HOLDER_VERB)
        cpid = int(holder.read_json(cd / "state.json")["pid"])

        aspec = _agy_spec(cluster_home, "s-0000a6ee")
        ad = Path(aspec["dir"])
        agy.start_holder(ad, aspec, "hello", env)
        apid = int(agy._read(ad / "state.json")["pid"])

        shutil.rmtree(cd)
        shutil.rmtree(ad)

        _wait(lambda: not procs.alive(cpid) and fake_codex.live() == []
              and not procs.alive(apid) and fake_agy.live() == [],
              timeout=15.0, msg="holders did not exit after session dir removal")
        assert not cd.exists() and not ad.exists()
    finally:
        owner.kill()
        owner.wait(timeout=5)


def test_holders_self_exit_when_owner_start_time_mismatches(
        cluster_home: Path, fake_codex, fake_agy) -> None:
    owner = _spawn_sleeper()
    try:
        # Live owner PID paired with an outdated start time (simulates PID reuse)
        stale_owner = f"{owner.pid}:Mon Jan  1 00:00:00 1990"
        env = {**os.environ, holder.TEST_OWNER_ENV: stale_owner}

        cspec = _codex_spec(cluster_home, "s-0000c0d2")
        cd = Path(cspec["dir"])
        with contextlib.suppress(holder.HolderError):
            holder.start_holder(cd, cspec, "hello", env, cli=codex.CLI, verb=codex.HOLDER_VERB)
        _wait(lambda: not holder.alive(cd) and fake_codex.live() == [],
              timeout=15.0, msg="codex holder did not exit on owner start-time mismatch")

        aspec = _agy_spec(cluster_home, "s-0000a6e2")
        ad = Path(aspec["dir"])
        with contextlib.suppress(agy.HolderError):
            agy.start_holder(ad, aspec, "hello", env)
        _wait(lambda: not agy.alive(ad) and fake_agy.live() == [],
              timeout=15.0, msg="agy holder did not exit on owner start-time mismatch")
    finally:
        owner.kill()
        owner.wait(timeout=5)


def test_holders_without_test_owner_do_not_self_exit_and_stay_detached(
        cluster_home: Path, fake_codex, fake_agy) -> None:
    env = {k: v for k, v in os.environ.items() if k != holder.TEST_OWNER_ENV}

    cspec = _codex_spec(cluster_home, "s-0000prod")
    cd = Path(cspec["dir"])
    holder.start_holder(cd, cspec, "hello", env, cli=codex.CLI, verb=codex.HOLDER_VERB)
    cpid = int(holder.read_json(cd / "state.json")["pid"])

    aspec = _agy_spec(cluster_home, "s-0000pr02")
    ad = Path(aspec["dir"])
    agy.start_holder(ad, aspec, "hello", env)
    apid = int(agy._read(ad / "state.json")["pid"])

    try:
        # Detached in their own sessions (production behavior preserved)
        assert os.getsid(cpid) == cpid and cpid != os.getsid(0)
        assert os.getsid(apid) == apid and apid != os.getsid(0)

        time.sleep(max(holder.TEST_WATCHDOG_POLL_S * 4, 0.8))

        assert holder.alive(cd) and procs.alive(cpid) and fake_codex.live()
        assert agy.alive(ad) and procs.alive(apid) and fake_agy.live()
    finally:
        assert holder.stop_holder(cd, 30.0)
        assert agy.stop_holder(ad, 30.0)


# -- Indirect launch propagation (vendor / supervisor paths)


def test_test_owner_env_survives_scrub_and_propagates_through_supervisor_spawns(
        conn, cli, fake_claude, fake_codex, fake_agy, fake_gh, tmp_path: Path,
        cluster_home: Path, monkeypatch) -> None:
    # 1. pytest_configure sets TEST_OWNER_ENV to this pytest process and cluster_home keeps it
    current = os.environ.get(holder.TEST_OWNER_ENV)
    assert current is not None
    pid_str = current.partition(":")[0]
    assert pid_str == str(os.getpid())
    assert harness.scrub_env(os.environ).get(holder.TEST_OWNER_ENV) == current
    assert sessions._base_env(None).get(holder.TEST_OWNER_ENV) == current

    # 2. Indirect launch through Supervisor -> sessions.spawn -> vendor.start -> _spawn
    #    inherits TEST_OWNER_ENV for both codex and agy orders.
    owner = _spawn_sleeper()
    try:
        monkeypatch.setenv(holder.TEST_OWNER_ENV, holder.format_test_owner(owner.pid))
        w = make(conn, cli, fake_claude, fake_gh, tmp_path)
        w.push("o-codex", "--vendor", "codex")
        w.tick()
        assert w.order("o-codex")["state"] == "running", (
            dict(w.order("o-codex")), w.results[-1].as_dict(), w.events("guard_refused", "o-codex")
        )
        assert w.sessions_of("lead", oid="o-codex") != []
        w.push("o-agy", "--vendor", "agy")
        w.tick()
        assert w.order("o-agy")["state"] == "running", (
            dict(w.order("o-agy")), w.results[-1].as_dict(), w.events("guard_refused", "o-agy")
        )
        assert w.sessions_of("lead", oid="o-agy") != []

        codex_dirs = list(codex.codex_root(cluster_home).glob("k-*/s-*"))
        agy_dirs = list(agy.agy_root(cluster_home).glob("k-*/s-*"))
        assert len(codex_dirs) == 1 and holder.alive(codex_dirs[0])
        assert len(agy_dirs) == 1 and agy.alive(agy_dirs[0])
        codex_pid = int(holder.read_json(codex_dirs[0] / "state.json")["pid"])
        agy_pid = int(agy._read(agy_dirs[0] / "state.json")["pid"])

        # Kill the simulated pytest owner with SIGKILL: both supervisor-spawned holders exit
        os.kill(owner.pid, signal.SIGKILL)
        owner.wait(timeout=5)

        _wait(lambda: not holder.alive(codex_dirs[0]) and not procs.alive(codex_pid)
              and fake_codex.live() == [],
              timeout=15.0, msg="supervisor-launched codex holder did not inherit watchdog")
        _wait(lambda: not agy.alive(agy_dirs[0]) and not procs.alive(agy_pid)
              and fake_agy.live() == [],
              timeout=15.0, msg="supervisor-launched agy holder did not inherit watchdog")
    finally:
        with contextlib.suppress(OSError):
            owner.kill()
        with contextlib.suppress(subprocess.TimeoutExpired):
            owner.wait(timeout=5)


def test_agy_watchdog_force_kill_verifies_stale_agy_pgid_before_killing(
        cluster_home: Path, monkeypatch) -> None:
    """When watchdog force-kills an agy holder before `holder.acp` is set (during setup),
    a stale `agy_pgid` from a prior run must only be signalled if `agy_started` matches and
    never if it is our own process group."""
    spec = _agy_spec(cluster_home, "s-0000f0rc")
    d = Path(spec["dir"])
    d.mkdir(parents=True, exist_ok=True)
    agy._write(d / "launch.json", spec)

    unrelated = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(300)"],
        start_new_session=True,
    )
    matching = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(300)"],
        start_new_session=True,
    )
    captured: list[Callable[[], None]] = []

    def fake_watchdog(_d: Path, _on_trigger: Callable[[], None],
                      on_force_kill: Callable[[], None], **_kw: Any) -> Callable[[], None]:
        captured.append(on_force_kill)
        return lambda: None

    try:
        matching_started = holder.start_time(matching.pid)
        assert matching_started is not None

        def fake_run(self: agy_holder.Holder) -> None:
            assert len(captured) == 1
            force_kill = captured[0]

            # 1. Stale agy_pgid whose PID was reused (mismatched agy_started): must NOT kill
            agy._write(d / "state.json", {
                "agy_pgid": unrelated.pid,
                "agy_started": "Mon Jan  1 00:00:00 1990",
            })
            force_kill()
            assert procs.alive(unrelated.pid) and _group_live(unrelated.pid)

            # 2. Own process group: must NOT kill self
            agy._write(d / "state.json", {"agy_pgid": os.getpgid(0), "agy_started": None})
            force_kill()

            # 3. Matching agy_pgid + agy_started: MUST kill
            agy._write(d / "state.json", {
                "agy_pgid": matching.pid,
                "agy_started": matching_started,
            })
            force_kill()
            matching.wait(timeout=5)
            assert not _group_live(matching.pid)

        monkeypatch.setattr(holder, "start_test_watchdog", fake_watchdog)
        monkeypatch.setattr(agy_holder.Holder, "run", fake_run)
        assert agy_holder.main("agy-holder", [str(d)]) == 0
        assert procs.alive(unrelated.pid)
    finally:
        for p in (unrelated, matching):
            with contextlib.suppress(OSError):
                os.killpg(p.pid, signal.SIGKILL)
            with contextlib.suppress(subprocess.TimeoutExpired):
                p.wait(timeout=5)
