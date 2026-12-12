"""Unit tests for the vendor-neutral session holder core (`cluster.vendors.holder`)."""

import contextlib
import json
import os
import signal
import subprocess
import sys
import threading
import time
import types
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
import rows

from cluster import db, guards, hook
from cluster.vendors import holder

CID, TASK, SID = "k-0123abcd", "t-1", "s-0000aaaa"

#: Standalone fake holder executable run by `_spawn` via `cluster_bin`. Uses only stdlib so it
#: runs cleanly regardless of PYTHONPATH or `-I`.
FAKE_HOLDER_SCRIPT = """\
import fcntl
import contextlib
import json
import os
import sys
import time
from pathlib import Path


def read_json(p: Path) -> dict:
    try:
        data = json.loads(p.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_json(p: Path, data: dict) -> None:
    tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True))
    os.replace(tmp, p)


def main() -> int:
    verb, d = sys.argv[1], Path(sys.argv[2])
    launch = read_json(d / "launch.json")
    mode = launch.get("mode", "ok")

    if mode == "fail_early":
        state = read_json(d / "state.json")
        state["failure"] = {
            "code": launch.get("fail_code", "vendor_failed"),
            "detail": launch.get("fail_detail", "refused to start"),
            "at": time.time(),
            "holder": os.getpid(),
        }
        write_json(d / "state.json", state)
        print(f"{verb}: failing early", file=sys.stderr, flush=True)
        return 1

    fd = os.open(d / "lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return 1

    try:
        state = read_json(d / "state.json")
        state["pid"] = os.getpid()
        state["verb"] = verb
        state["starts"] = int(state.get("starts") or 0) + 1
        if mode in ("crash_on_signal", "fail_after_lock"):
            state["locked"] = True
            write_json(d / "state.json", state)
            print("holder crashing on signal", file=sys.stderr, flush=True)
            deadline = time.monotonic() + 30.0
            while not (d / "die").exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            if mode == "fail_after_lock":
                state["failure"] = {
                    "code": launch.get("fail_code", "usage_limit"),
                    "detail": launch.get("fail_detail", "quota exceeded"),
                    "at": time.time(),
                    "holder": os.getpid(),
                }
                write_json(d / "state.json", state)
            return 1

        if mode in ("never_ready", "fail_on_stop"):
            print("stuck before ready", file=sys.stderr, flush=True)
            write_json(d / "state.json", state)
            deadline = time.monotonic() + 30.0
            while not (d / "stop").exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            if mode == "fail_on_stop":
                state["failure"] = {
                    "code": launch.get("fail_code", "auth_failed"),
                    "detail": launch.get("fail_detail", "expired while stopping"),
                    "at": time.time(),
                    "holder": os.getpid(),
                }
                write_json(d / "state.json", state)
            return 0

        state["conversation_id"] = state.get("conversation_id") or "conv-1"
        state["ready_at"] = time.time()
        seen = list(state.get("seen") or [])
        write_json(d / "state.json", state)

        deadline = time.monotonic() + 60.0
        while time.monotonic() < deadline:
            inbox = d / "inbox"
            if inbox.is_dir():
                for msg in sorted(inbox.glob("*.msg")):
                    seen.append(msg.read_text())
                    msg.unlink()
                    state["seen"] = seen
                    write_json(d / "state.json", state)
            if (d / "force_exit").exists():
                break
            if mode != "ignore_stop" and (d / "stop").exists():
                break
            time.sleep(0.02)
    finally:
        os.close(fd)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
"""


def _wait_until(pred: Callable[[], bool], timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not pred():
        assert time.monotonic() < deadline, "condition not met before deadline"
        time.sleep(0.02)


def _make_spec(cluster_home: Path, session_dir: Path, *, role: str = "worker",
               vendor: str = "agy", guard: dict[str, str] | None = None) -> dict[str, Any]:
    home = os.environ["HOME"]
    branch = f"work/{CID}/{TASK}" if role == "worker" else f"cluster/{CID}"
    cwd = cluster_home / "clusters" / CID / "wt" / TASK
    cwd.mkdir(parents=True, exist_ok=True)
    transcript = cluster_home / "clusters" / CID / "transcripts" / f"{SID}.jsonl"
    spec: dict[str, Any] = {
        "vendor": vendor,
        "role": role,
        "session_id": SID,
        "cluster_id": CID,
        "cluster_home": str(cluster_home),
        "user_home": home,
        "branch": branch,
        "cwd": str(cwd),
        "cluster_bin": "cluster",
        "dir": str(session_dir),
        "transcript": str(transcript),
    }
    if guard is not None:
        spec["guard"] = guard
    return spec


@pytest.fixture
def fake_env(tmp_path: Path) -> Iterator[tuple[dict[str, str], Path, list[Path]]]:
    """A PATH with `fake-cli`, a fake `cluster_bin` running FAKE_HOLDER_SCRIPT, and guaranteed
    cleanup of any session dirs spawned during the test."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    cli = bin_dir / "fake-cli"
    cli.write_text("#!/bin/sh\nexit 0\n")
    cli.chmod(0o755)

    cluster_bin = bin_dir / "fake-cluster"
    cluster_bin.write_text(f"#!{sys.executable}\n{FAKE_HOLDER_SCRIPT}")
    cluster_bin.chmod(0o755)

    tracked: list[Path] = []
    env = {"PATH": str(bin_dir), "HOME": os.environ["HOME"]}
    yield env, cluster_bin, tracked

    for d in tracked:
        if d.exists():
            (d / "die").write_text("")
            (d / "force_exit").write_text("")
            (d / "stop").write_text("")
            pid = holder.read_json(d / "state.json").get("pid")
            deadline = time.monotonic() + 10.0
            while holder.alive(d) and time.monotonic() < deadline:
                time.sleep(0.02)
            if holder.alive(d) and isinstance(pid, int):
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
                _wait_until(lambda d=d: not holder.alive(d), timeout=5.0)


# -- HolderError, identity_env, spec_env, incomplete, cluster_argv, within_deadline


def test_holder_error_attributes_and_message() -> None:
    err = holder.HolderError("cli_missing", "codex is not on PATH")
    assert err.code == "cli_missing"
    assert err.detail == "codex is not on PATH"
    assert str(err) == "cli_missing: codex is not on PATH"


def test_identity_env_sets_all_guard_identity_keys() -> None:
    env = holder.identity_env("/ch", SID, "worker", f"work/{CID}/{TASK}", "/home/u")
    assert env == {
        "CLUSTER_HOME": "/ch",
        "CLUSTER_SESSION": SID,
        "CLUSTER_ROLE": "worker",
        "CLUSTER_BRANCH": f"work/{CID}/{TASK}",
        "CLUSTER_USER_HOME": "/home/u",
        "HOME": "/home/u",
    }


def test_spec_env_merges_guard_inputs_identity_and_vendor(
        cluster_home: Path, tmp_path: Path) -> None:
    spec = _make_spec(
        cluster_home, tmp_path / "sess", vendor="codex",
        guard={
            "CLUSTER_CONFIG_DIR": "/cfg/cluster",
            "GH_CONFIG_DIR": "/cfg/gh",
            "XDG_CONFIG_HOME": "relative/ignored",
            "UNRELATED": "/ignored",
        },
    )
    env = holder.spec_env(spec)
    assert env["CLUSTER_CONFIG_DIR"] == "/cfg/cluster"
    assert env["GH_CONFIG_DIR"] == "/cfg/gh"
    assert "XDG_CONFIG_HOME" not in env
    assert "UNRELATED" not in env
    assert env["CLUSTER_HOME"] == str(cluster_home)
    assert env["CLUSTER_SESSION"] == SID
    assert env["CLUSTER_ROLE"] == "worker"
    assert env["CLUSTER_BRANCH"] == f"work/{CID}/{TASK}"
    assert env["CLUSTER_USER_HOME"] == os.environ["HOME"]
    assert env["HOME"] == os.environ["HOME"]
    assert env["CLUSTER_VENDOR"] == "codex"


def test_spec_env_handles_absent_guard(cluster_home: Path, tmp_path: Path) -> None:
    spec = _make_spec(cluster_home, tmp_path / "sess", vendor="agy")
    env = holder.spec_env(spec)
    assert env["CLUSTER_VENDOR"] == "agy"
    assert env["CLUSTER_SESSION"] == SID


def test_incomplete_allows_complete_package_and_refuses_truncated_module(
        monkeypatch: pytest.MonkeyPatch) -> None:
    assert holder.incomplete() is None

    truncated = types.ModuleType("cluster._synthetic_truncated")
    monkeypatch.setitem(sys.modules, "cluster._synthetic_truncated", truncated)
    assert holder.incomplete() == hook.MID_UPGRADE

    # Setting END_OF_MODULE to a non-True truthy value still fails closed
    truncated.END_OF_MODULE = 1  # type: ignore[attr-defined]
    assert holder.incomplete() == hook.MID_UPGRADE

    truncated.END_OF_MODULE = True  # type: ignore[attr-defined]
    assert holder.incomplete() is None


def test_cluster_argv_prefers_absolute_executable_else_isolated_python(tmp_path: Path) -> None:
    exe = tmp_path / "cluster"
    exe.write_text("#!/bin/sh\nexit 0\n")
    exe.chmod(0o755)
    assert holder.cluster_argv(str(exe)) == [str(exe)]

    non_exec = tmp_path / "not-exec"
    non_exec.write_text("#!/bin/sh\nexit 0\n")
    non_exec.chmod(0o644)
    fallback = [sys.executable, "-I", "-m", "cluster"]
    assert holder.cluster_argv(str(non_exec)) == fallback
    assert holder.cluster_argv(str(tmp_path / "missing")) == fallback
    assert holder.cluster_argv("cluster") == fallback
    assert holder.cluster_argv("") == fallback


def test_within_deadline_returns_fast_allow_and_refusal() -> None:
    assert holder.within_deadline(lambda: None, "gate") is None
    assert holder.within_deadline(lambda: "denied: bad tool", "gate") == "denied: bad tool"


def test_within_deadline_refuses_past_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(holder, "GATE_DEADLINE_S", 0.05)
    release = threading.Event()
    try:
        result = holder.within_deadline(lambda: (release.wait(10.0), None)[1], "shell_check")
        assert result == "over_budget: shell_check did not decide within 0.05s"
    finally:
        release.set()


# -- read_json, write_json, hook_log, mail_of, post


def test_read_write_json_roundtrip_and_invalid_inputs(tmp_path: Path) -> None:
    d = tmp_path / "json"
    d.mkdir()
    path = d / "state.json"
    assert holder.read_json(path) == {}

    holder.write_json(path, {"b": 2, "a": 1})
    assert holder.read_json(path) == {"a": 1, "b": 2}
    # atomic write leaves no temporary sibling files behind
    assert list(d.iterdir()) == [path]

    path.write_text("{not json")
    assert holder.read_json(path) == {}

    path.write_text("[1, 2, 3]")
    assert holder.read_json(path) == {}

    path.write_text('"scalar"')
    assert holder.read_json(path) == {}


def test_hook_log_parses_last_decision_per_id(tmp_path: Path) -> None:
    assert holder.hook_log(tmp_path) == {}

    (tmp_path / "hooks.log").write_text(
        "c-1\tBash\tallow\n"
        "short-line\n"
        "c-2\tWrite\tdeny\textra\n"
        "c-1\tBash\tdeny\n"
    )
    assert holder.hook_log(tmp_path) == {"c-1": "deny", "c-2": "deny"}


def test_mail_of_extracts_additional_context_lines() -> None:
    output = "\n".join([
        json.dumps({"hookSpecificOutput": {"additionalContext": "msg one"}}),
        "not json",
        json.dumps({"hookSpecificOutput": {"additionalContext": ""}}),
        json.dumps({"hookSpecificOutput": {"other": "ignored"}}),
        json.dumps({"hookSpecificOutput": {"additionalContext": "msg two"}}),
    ])
    assert holder.mail_of(output) == ["msg one", "msg two"]


def test_post_writes_atomic_ordered_inbox_files(tmp_path: Path) -> None:
    d = tmp_path / "sess"
    holder.post(d, "first")
    holder.post(d, "second")
    inbox = d / "inbox"
    files = sorted(inbox.iterdir())
    assert [f.suffix for f in files] == [".msg", ".msg"]
    assert [f.read_text() for f in files] == ["first", "second"]


# -- lock acquisition and alive(d)


def test_lock_and_alive_in_process_and_cross_process(tmp_path: Path) -> None:
    d = tmp_path / "sess"
    d.mkdir()
    assert holder.alive(d) is False

    fd = holder.take_lock(d, wait=0.5)
    assert fd is not None
    try:
        assert holder.alive(d) is True
        # contending acquisition fails after its wait expires
        assert holder.take_lock(d, wait=0.05) is None
    finally:
        os.close(fd)
    assert holder.alive(d) is False

    # lock held by another process is detected and released when that process exits
    ready = d / "child_locked"
    release = d / "child_release"
    code = (
        "import fcntl, os, sys, time; from pathlib import Path\n"
        "d = Path(sys.argv[1])\n"
        "fd = os.open(d / 'lock', os.O_RDWR | os.O_CREAT, 0o600)\n"
        "fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
        "(d / 'child_locked').write_text('ok')\n"
        "end = time.monotonic() + 30.0\n"
        "while not (d / 'child_release').exists() and time.monotonic() < end:\n"
        "    time.sleep(0.02)\n"
        "os.close(fd)\n"
    )
    proc = subprocess.Popen([sys.executable, "-c", code, str(d)])
    try:
        _wait_until(ready.exists)
        assert holder.alive(d) is True
        assert holder.take_lock(d, wait=0.05) is None
        release.write_text("go")
        fd2 = holder.take_lock(d, wait=10.0)
        assert fd2 is not None
        os.close(fd2)
    finally:
        release.write_text("go")
        proc.wait(timeout=10)
    assert holder.alive(d) is False


# -- start_holder, deliver, stop_holder, remove_holder


def test_start_deliver_stop_and_remove_holder_lifecycle(
        tmp_path: Path, fake_env: tuple[dict[str, str], Path, list[Path]]) -> None:
    env, cluster_bin, tracked = fake_env
    d = tmp_path / "s-lifecycle"
    tracked.append(d)
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text('{"kind":"turn"}\n')
    launch = {"cluster_bin": str(cluster_bin), "mode": "ok"}

    # earlier failure in state.json is archived before starting
    d.mkdir()
    holder.write_json(d / "state.json", {"failure": {"code": "old", "detail": "stale"}})

    holder.start_holder(d, launch, "first prompt", env, cli="fake-cli", verb="fake-holder")
    assert holder.alive(d) is True
    state = holder.read_json(d / "state.json")
    assert state["conversation_id"] == "conv-1"
    assert state["verb"] == "fake-holder"
    assert state["starts"] == 1
    assert "failure" not in state
    assert state["earlier_failure"] == {"code": "old", "detail": "stale"}
    _wait_until(lambda: holder.read_json(d / "state.json").get("seen") == ["first prompt"])

    # starting a second holder while live is refused
    with pytest.raises(holder.HolderError) as exc:
        holder.start_holder(d, launch, "dup", env, cli="fake-cli", verb="fake-holder")
    assert exc.value.code == "start_failed"

    # deliver while alive posts without respawning
    holder.deliver(d, "second prompt", env, cli="fake-cli", verb="fake-holder")
    _wait_until(
        lambda: holder.read_json(d / "state.json").get("seen") == ["first prompt", "second prompt"]
    )
    assert holder.read_json(d / "state.json")["starts"] == 1

    # stop_holder stops the live holder cleanly
    assert holder.stop_holder(d, wait=10.0) is True
    assert holder.alive(d) is False
    # calling stop_holder when already stopped returns True immediately
    assert holder.stop_holder(d, wait=0.0) is True

    # deliver when stopped respawns and resumes the conversation
    holder.deliver(
        d, "third prompt", env, cli="fake-cli", verb="fake-holder",
        launch={**launch, "updated": True}, conversation="conv-resumed",
    )
    assert holder.alive(d) is True
    assert holder.read_json(d / "launch.json")["updated"] is True
    assert holder.read_json(d / "state.json")["conversation_id"] == "conv-resumed"
    assert holder.read_json(d / "state.json")["starts"] == 2
    _wait_until(lambda: "third prompt" in (holder.read_json(d / "state.json").get("seen") or []))

    # remove_holder stops and deletes the session dir, leaving the transcript intact
    assert holder.remove_holder(d) is True
    assert not d.exists()
    assert transcript.is_file()


def test_start_holder_missing_cli_raises_cli_missing(tmp_path: Path) -> None:
    d = tmp_path / "s-nocli"
    empty_path = tmp_path / "empty-bin"
    empty_path.mkdir()
    with pytest.raises(holder.HolderError) as exc:
        holder.start_holder(
            d, {"cluster_bin": "cluster"}, "hi", {"PATH": str(empty_path)},
            cli="no-such-cli", verb="fake-holder",
        )
    assert exc.value.code == "cli_missing"


def test_start_holder_propagates_early_holder_failure(
        tmp_path: Path, fake_env: tuple[dict[str, str], Path, list[Path]]) -> None:
    env, cluster_bin, tracked = fake_env
    d = tmp_path / "s-fail"
    tracked.append(d)
    launch = {
        "cluster_bin": str(cluster_bin),
        "mode": "fail_early",
        "fail_code": "bad_auth",
        "fail_detail": "token expired",
    }
    with pytest.raises(holder.HolderError) as exc:
        holder.start_holder(d, launch, "hi", env, cli="fake-cli", verb="fake-holder")
    assert exc.value.code == "bad_auth"
    assert exc.value.detail == "token expired"


def test_start_holder_timeout_stops_stuck_holder(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
        fake_env: tuple[dict[str, str], Path, list[Path]]) -> None:
    env, cluster_bin, tracked = fake_env
    d = tmp_path / "s-timeout"
    tracked.append(d)
    real_spawn = holder._spawn

    def spawn_and_wait(*args: Any, **kwargs: Any) -> None:
        real_spawn(*args, **kwargs)
        _wait_until(
            lambda: holder.alive(d) and "stuck before ready" in (d / "holder.log").read_text()
        )

    monkeypatch.setattr(holder, "_spawn", spawn_and_wait)
    monkeypatch.setattr(holder, "START_WAIT_S", 0.25)
    launch = {"cluster_bin": str(cluster_bin), "mode": "never_ready"}
    with pytest.raises(holder.HolderError) as exc:
        holder.start_holder(d, launch, "hi", env, cli="fake-cli", verb="fake-holder")
    assert exc.value.code == "start_failed"
    assert "stuck before ready" in exc.value.detail
    assert holder.alive(d) is False


def test_wait_detects_holder_dying_after_being_seen_alive(
        tmp_path: Path, fake_env: tuple[dict[str, str], Path, list[Path]]) -> None:
    env, cluster_bin, tracked = fake_env
    d = tmp_path / "s-crash"
    tracked.append(d)
    d.mkdir()
    launch = {"cluster_bin": str(cluster_bin), "mode": "crash_on_signal"}
    holder.write_json(d / "launch.json", launch)
    holder._spawn(d, launch, env, cli="fake-cli", verb="fake-holder")

    # Wait deterministically until _wait has observed alive(d) once, then tell child to exit.
    seen_locked = 0

    def ready(state: dict[str, Any]) -> bool:
        nonlocal seen_locked
        if state.get("locked"):
            seen_locked += 1
            if seen_locked == 2:
                (d / "die").write_text("")
        return False

    with pytest.raises(holder.HolderError) as exc:
        holder._wait(d, ready, "fake-holder")
    assert exc.value.code == "start_failed"
    assert "holder crashing on signal" in exc.value.detail


def test_wait_preserves_failure_recorded_on_exit_after_lock(
        tmp_path: Path, fake_env: tuple[dict[str, str], Path, list[Path]]) -> None:
    env, cluster_bin, tracked = fake_env
    d = tmp_path / "s-fail-exit"
    tracked.append(d)
    d.mkdir()
    launch = {
        "cluster_bin": str(cluster_bin),
        "mode": "fail_after_lock",
        "fail_code": "usage_limit",
        "fail_detail": "quota exceeded",
    }
    holder.write_json(d / "launch.json", launch)
    holder._spawn(d, launch, env, cli="fake-cli", verb="fake-holder")

    seen_locked = 0

    def ready(state: dict[str, Any]) -> bool:
        nonlocal seen_locked
        if state.get("locked"):
            seen_locked += 1
            if seen_locked == 2:
                (d / "die").write_text("")
        return False

    with pytest.raises(holder.HolderError) as exc:
        holder._wait(d, ready, "fake-holder")
    assert exc.value.code == "usage_limit"
    assert exc.value.detail == "quota exceeded"


def test_wait_preserves_failure_recorded_while_stopping_at_deadline(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
        fake_env: tuple[dict[str, str], Path, list[Path]]) -> None:
    env, cluster_bin, tracked = fake_env
    d = tmp_path / "s-fail-stop"
    tracked.append(d)
    real_spawn = holder._spawn

    def spawn_and_wait(*args: Any, **kwargs: Any) -> None:
        real_spawn(*args, **kwargs)
        _wait_until(
            lambda: holder.alive(d) and "stuck before ready" in (d / "holder.log").read_text()
        )

    monkeypatch.setattr(holder, "_spawn", spawn_and_wait)
    monkeypatch.setattr(holder, "START_WAIT_S", 0.25)
    launch = {
        "cluster_bin": str(cluster_bin),
        "mode": "fail_on_stop",
        "fail_code": "auth_failed",
        "fail_detail": "expired while stopping",
    }
    with pytest.raises(holder.HolderError) as exc:
        holder.start_holder(d, launch, "hi", env, cli="fake-cli", verb="fake-holder")
    assert exc.value.code == "auth_failed"
    assert exc.value.detail == "expired while stopping"
    assert not list((d / "inbox").glob("*.msg")) if (d / "inbox").exists() else True


def test_deliver_leaves_no_inbox_file_on_spawn_or_wait_failure(
        tmp_path: Path, fake_env: tuple[dict[str, str], Path, list[Path]]) -> None:
    env, cluster_bin, tracked = fake_env
    d = tmp_path / "s-deliver-retry"
    tracked.append(d)
    d.mkdir()

    # 1. _spawn failure (cli_missing) leaves no .msg behind
    holder.write_json(d / "launch.json", {"cluster_bin": str(cluster_bin), "mode": "ok"})
    empty_bin = tmp_path / "empty-bin"
    empty_bin.mkdir()
    with pytest.raises(holder.HolderError) as exc:
        holder.deliver(
            d, "retry me", {"PATH": str(empty_bin)}, cli="no-such-cli", verb="fake-holder"
        )
    assert exc.value.code == "cli_missing"
    assert not (d / "inbox").exists() or list((d / "inbox").glob("*.msg")) == []

    # 2. _wait failure (usage_limit) leaves no .msg behind
    fail_launch = {
        "cluster_bin": str(cluster_bin),
        "mode": "fail_early",
        "fail_code": "usage_limit",
        "fail_detail": "rate limited",
    }
    with pytest.raises(holder.HolderError) as exc:
        holder.deliver(
            d, "retry me", env, cli="fake-cli", verb="fake-holder", launch=fail_launch
        )
    assert exc.value.code == "usage_limit"
    assert not (d / "inbox").exists() or list((d / "inbox").glob("*.msg")) == []

    # 3. Retrying once healthy delivers the message exactly once
    ok_launch = {"cluster_bin": str(cluster_bin), "mode": "ok"}
    holder.deliver(d, "retry me", env, cli="fake-cli", verb="fake-holder", launch=ok_launch)
    _wait_until(lambda: holder.read_json(d / "state.json").get("seen") == ["retry me"])


def test_bare_deliver_and_write_launch_clear_prior_pause_and_failure_markers(
        tmp_path: Path, fake_env: tuple[dict[str, str], Path, list[Path]]) -> None:
    env, cluster_bin, tracked = fake_env
    d = tmp_path / "s-stale-markers"
    tracked.append(d)
    d.mkdir()
    holder.write_json(d / "launch.json", {"cluster_bin": str(cluster_bin), "mode": "ok"})
    holder.write_json(d / "state.json", {
        "conversation_id": "conv-1",
        "failure": {"code": "gate_failed", "detail": "old", "at": 1.0, "holder": 99},
        "later_failures": [{"code": "extra", "detail": "x"}],
        "pause_pending": None,
        "pause_done": True,
    })

    # Bare resume (launch=None) clears all prior failure/pause markers before spawning
    holder.deliver(d, "resumed", env, cli="fake-cli", verb="fake-holder")
    state = holder.read_json(d / "state.json")
    assert "failure" not in state
    assert "later_failures" not in state
    assert "pause_pending" not in state
    assert "pause_done" not in state
    assert state["earlier_failure"]["code"] == "gate_failed"


def test_stop_holder_and_remove_holder_return_false_on_timeout(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
        fake_env: tuple[dict[str, str], Path, list[Path]]) -> None:
    env, cluster_bin, tracked = fake_env
    d = tmp_path / "s-stubborn"
    tracked.append(d)
    launch = {"cluster_bin": str(cluster_bin), "mode": "ignore_stop"}
    holder.start_holder(d, launch, "hi", env, cli="fake-cli", verb="fake-holder")
    assert holder.alive(d) is True

    assert holder.stop_holder(d, wait=0.15) is False
    assert (d / "stop").exists()
    assert holder.alive(d) is True

    monkeypatch.setattr(holder, "STOP_GRACE_S", 0.15)
    assert holder.remove_holder(d) is False
    assert d.exists()


# -- Base lifecycle


class _StubHolder(holder.Base):
    pausing = frozenset({"gate_failed", "unverified"})
    name = "stub-holder"

    def __init__(self, d: Path) -> None:
        super().__init__(d)
        self.killed = 0

    def kill_child(self) -> None:
        self.killed += 1


def test_base_init_save_and_record_transcript(cluster_home: Path, tmp_path: Path) -> None:
    d = tmp_path / "s-base"
    d.mkdir()
    spec = _make_spec(cluster_home, d)
    holder.write_json(d / "launch.json", spec)
    holder.write_json(d / "state.json", {
        "conversation_id": "conv-prev",
        "failure": {"code": "prev_err", "detail": "from prior holder"},
        "later_failures": [{"code": "prev_later", "detail": "x"}],
        "pause_pending": {"code": "gate_failed", "detail": "x", "error": "busy"},
        "pause_done": True,
    })

    h = _StubHolder(d)
    assert h.stopping is False
    assert "failure" not in h.state
    assert "later_failures" not in h.state
    assert "pause_pending" not in h.state
    assert "pause_done" not in h.state
    assert h.state["earlier_failure"] == {"code": "prev_err", "detail": "from prior holder"}

    h.save(busy=True, pid=os.getpid())
    assert holder.read_json(d / "state.json")["busy"] is True
    h.save(busy=False)
    assert holder.read_json(d / "state.json")["busy"] is False

    h.record({"type": "assistant", "text": "hello"})
    h.record({"type": "tool", "name": "Bash"})
    lines = [json.loads(ln) for ln in Path(spec["transcript"]).read_text().splitlines()]
    assert len(lines) == 2
    assert lines[0]["type"] == "assistant" and lines[0]["text"] == "hello"
    assert lines[1]["type"] == "tool" and lines[1]["name"] == "Bash"
    assert all("timestamp" in ln and ln["timestamp"].endswith("+00:00") for ln in lines)


def test_base_kill_child_is_abstract(cluster_home: Path, tmp_path: Path) -> None:
    d = tmp_path / "s-abstract"
    d.mkdir()
    holder.write_json(d / "launch.json", _make_spec(cluster_home, d))
    base = holder.Base(d)
    with pytest.raises(NotImplementedError):
        base.kill_child()


def test_base_record_failure_first_wins_and_caps_later_failures(
        cluster_home: Path, tmp_path: Path) -> None:
    d = tmp_path / "s-fail"
    d.mkdir()
    holder.write_json(d / "launch.json", _make_spec(cluster_home, d))
    h = _StubHolder(d)

    long_detail = "x" * 500
    assert h.record_failure("first_code", long_detail) is True
    persisted = holder.read_json(d / "state.json")
    assert persisted["failure"]["code"] == "first_code"
    assert len(persisted["failure"]["detail"]) == 300
    assert persisted["failure"]["holder"] == os.getpid()

    for i in range(12):
        assert h.record_failure(f"later_{i}", f"detail {i}") is False
    persisted = holder.read_json(d / "state.json")
    assert persisted["failure"]["code"] == "first_code"
    assert len(persisted["later_failures"]) == 10
    assert persisted["later_failures"][-1]["code"] == "later_11"


def test_base_fail_non_pausing_does_not_pause(
        cluster_home: Path, tmp_path: Path, conn) -> None:
    rows.order(conn, "o-1", state="running", cluster_id=CID)
    rows.session(conn, SID, state="working", order_id="o-1", task_id=TASK)
    d = tmp_path / "s-nonpause"
    d.mkdir()
    holder.write_json(d / "launch.json", _make_spec(cluster_home, d))
    h = _StubHolder(d)

    h.fail("crash", "unexpected EOF")
    assert h.stopping is True
    assert h.killed == 1
    assert holder.read_json(d / "state.json")["failure"]["code"] == "crash"
    order_state = conn.execute(
        "SELECT state FROM orders WHERE order_id = 'o-1'"
    ).fetchone()["state"]
    assert order_state == "running"


def test_base_fail_pausing_pauses_order_and_only_on_first_failure(
        cluster_home: Path, tmp_path: Path, conn) -> None:
    rows.order(conn, "o-1", state="running", cluster_id=CID)
    rows.session(conn, SID, state="working", order_id="o-1", task_id=TASK)
    d = tmp_path / "s-pause"
    d.mkdir()
    holder.write_json(d / "launch.json", _make_spec(cluster_home, d))
    h = _StubHolder(d)

    h.fail("gate_failed", "tool bypassed hook")
    assert h.stopping is True
    assert h.killed == 1
    persisted = holder.read_json(d / "state.json")
    assert persisted["pause_pending"] is None
    assert persisted["pause_done"] is True
    order_state = conn.execute(
        "SELECT state, reason FROM orders WHERE order_id = 'o-1'"
    ).fetchone()
    assert order_state["state"] == "paused"
    assert order_state["reason"] == "gate_failed"
    ev = conn.execute("SELECT type, payload FROM events WHERE type = 'guard_refused'").fetchall()
    assert len(ev) == 1
    payload = json.loads(ev[0]["payload"])
    assert payload["rule"] == "gate_failed"
    assert payload["failure_id"] == holder.failure_id(persisted["failure"])

    # A second pausing failure kills again and logs to later_failures, but does not re-pause
    h.fail("unverified", "second check")
    assert h.killed == 2
    ev_after = conn.execute("SELECT type FROM events WHERE type = 'guard_refused'").fetchall()
    assert len(ev_after) == 1


def test_base_pause_replaces_auto_resumed_and_skips_permanent_or_terminal(
        cluster_home: Path, tmp_path: Path, conn) -> None:
    # 1. Order paused for AUTO_RESUMED reason (`usage_limit`): replaced for good + 1 event
    rows.order(conn, "o-auto", state="paused", cluster_id=CID)
    with db.write(conn):
        conn.execute("UPDATE orders SET reason = 'usage_limit' WHERE order_id = 'o-auto'")
    rows.session(conn, SID, state="working", order_id="o-auto", task_id=TASK)
    d1 = tmp_path / "s-auto"
    d1.mkdir()
    holder.write_json(d1 / "launch.json", _make_spec(cluster_home, d1))
    h1 = _StubHolder(d1)
    h1.fail("gate_failed", "bypassed hook during quota pause")
    row = conn.execute("SELECT state, reason FROM orders WHERE order_id = 'o-auto'").fetchone()
    assert row["state"] == "paused" and row["reason"] == "gate_failed"
    ev = conn.execute(
        "SELECT payload FROM events WHERE order_id = 'o-auto' AND type = 'guard_refused'"
    ).fetchall()
    assert len(ev) == 1
    assert json.loads(ev[0]["payload"])["failure_id"] == holder.failure_id(
        holder.read_json(d1 / "state.json")["failure"]
    )

    # 2. Order already paused for good (non-AUTO_RESUMED): no change, no spurious event
    rows.order(conn, "o-perm", state="paused", cluster_id="k-perm")
    with db.write(conn):
        conn.execute("UPDATE orders SET reason = 'guard_tampered' WHERE order_id = 'o-perm'")
    rows.session(conn, "s-perm", state="working", order_id="o-perm", task_id=TASK)
    d2 = tmp_path / "s-perm"
    d2.mkdir()
    spec2 = {**_make_spec(cluster_home, d2), "session_id": "s-perm"}
    holder.write_json(d2 / "launch.json", spec2)
    h2 = _StubHolder(d2)
    h2.fail("gate_failed", "already paused permanently")
    assert conn.execute(
        "SELECT reason FROM orders WHERE order_id = 'o-perm'"
    ).fetchone()["reason"] == "guard_tampered"
    assert conn.execute(
        "SELECT 1 FROM events WHERE order_id = 'o-perm' AND type = 'guard_refused'"
    ).fetchall() == []

    # 3. Terminal order (`done`): no spurious event
    rows.order(conn, "o-done", state="done", cluster_id="k-done")
    rows.session(conn, "s-done", state="ended", order_id="o-done", task_id=TASK)
    d3 = tmp_path / "s-done"
    d3.mkdir()
    spec3 = {**_make_spec(cluster_home, d3), "session_id": "s-done"}
    holder.write_json(d3 / "launch.json", spec3)
    h3 = _StubHolder(d3)
    h3.fail("gate_failed", "after completion")
    assert conn.execute(
        "SELECT 1 FROM events WHERE order_id = 'o-done' AND type = 'guard_refused'"
    ).fetchall() == []


def test_base_pause_noop_when_store_or_session_absent(
        cluster_home: Path, tmp_path: Path) -> None:
    d = tmp_path / "s-nostore"
    d.mkdir()
    holder.write_json(d / "launch.json", _make_spec(cluster_home, d))
    h = _StubHolder(d)

    # No store file exists yet: pause does not create one
    h.pause("gate_failed", "detail")
    assert not (cluster_home / "cluster.db").exists()

    # Store exists, but session row does not: pause is a clean no-op
    conn = db.connect()
    try:
        h.pause("gate_failed", "detail")
    finally:
        conn.close()


def test_base_pause_retried_records_pause_pending_when_store_unavailable(
        cluster_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(holder, "PAUSE_RETRY_S", 0.05)
    d = tmp_path / "s-pending"
    d.mkdir()
    holder.write_json(d / "launch.json", _make_spec(cluster_home, d))
    h = _StubHolder(d)

    def broken_pause(reason: str, detail: str) -> None:
        raise RuntimeError("database is locked")

    monkeypatch.setattr(h, "pause", broken_pause)
    h.pause_retried("gate_failed", "store locked during failure")

    pending = holder.read_json(d / "state.json")["pause_pending"]
    assert pending["code"] == "gate_failed"
    assert pending["detail"] == "store locked during failure"
    assert "RuntimeError: database is locked" in pending["error"]
    assert "stub-holder: pause failed: database is locked" in capsys.readouterr().err


def test_base_pause_retried_clears_pending_after_transient_error(
        cluster_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(holder, "PAUSE_RETRY_S", 5.0)
    d = tmp_path / "s-retry-ok"
    d.mkdir()
    holder.write_json(d / "launch.json", _make_spec(cluster_home, d))
    h = _StubHolder(d)
    h.save(pause_pending={"code": "old", "detail": "old", "error": "old"})

    attempts = 0

    def flaky_pause(reason: str, detail: str) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("transient busy")

    monkeypatch.setattr(h, "pause", flaky_pause)
    h.pause_retried("gate_failed", "ok on retry")
    assert attempts == 2
    persisted = holder.read_json(d / "state.json")
    assert persisted["pause_pending"] is None
    assert persisted["pause_done"] is True


def test_base_hook_runs_post_tool_use_and_stop_in_process(
        cluster_home: Path, tmp_path: Path, conn) -> None:
    rows.order(conn, "o-1", state="running", cluster_id=CID)
    rows.task(conn, TASK, state="running", order_id="o-1")
    rows.session(conn, SID, state="spawning", order_id="o-1", task_id=TASK)
    with db.write(conn):
        conn.execute(
            "INSERT INTO messages (order_id, sender, to_session_id, body, created_at)"
            " VALUES ('o-1', 'lead', ?, 'hello from lead', 1)",
            (SID,),
        )

    d = tmp_path / "s-hook"
    d.mkdir()
    spec = _make_spec(cluster_home, d)
    holder.write_json(d / "launch.json", spec)
    h = _StubHolder(d)

    out = h.hook(
        "conv-1", "PostToolUse",
        {"tool_name": "Read", "tool_input": {"file_path": spec["cwd"]}},
    )
    mail = holder.mail_of(out)
    assert len(mail) == 1 and "hello from lead" in mail[0]
    row = conn.execute(
        "SELECT state, transcript_path FROM sessions WHERE session_id = ?", (SID,)
    ).fetchone()
    assert row["state"] == "working"
    assert row["transcript_path"] == spec["transcript"]

    h.hook("conv-1", "Stop", {})
    row = conn.execute(
        "SELECT state, last_turn_at FROM sessions WHERE session_id = ?", (SID,)
    ).fetchone()
    assert row["state"] == "idle"
    assert row["last_turn_at"] is not None


def test_guards_context_accepts_spec_env(cluster_home: Path, tmp_path: Path) -> None:
    d = tmp_path / "s-ctx"
    spec = _make_spec(cluster_home, d, vendor="agy")
    ctx = guards.context(holder.spec_env(spec), spec["cwd"])
    assert ctx.session == SID
    assert ctx.role == "worker"
    assert ctx.cluster_id == CID


# -- session mark, process-group reap, and orphan sweep


_DAEMON = """\
import os, sys, time
if os.fork():
    os._exit(0)
os.setsid()
if os.fork():
    os._exit(0)
pidfile, how = sys.argv[1], sys.argv[2]
child_code = (
    "import os, sys, time\\n"
    "end = time.monotonic() + 5.0\\n"
    "while os.getppid() != 1 and time.monotonic() < end:\\n"
    "    time.sleep(0.01)\\n"
    "tmp = sys.argv[1] + '.tmp'\\n"
    "open(tmp, 'w').write(str(os.getpid()))\\n"
    "os.replace(tmp, sys.argv[1])\\n"
    "time.sleep(30)\\n"
)
if how == "scrub":
    os.environ.pop("CLUSTER_SESSION_MARK", None)
    os.execv(sys.executable, [sys.executable, "-c", child_code, pidfile])
if how == "away":
    os.chdir("/")
    os.environ.pop("CLUSTER_SESSION_MARK", None)
    os.execv(sys.executable, [sys.executable, "-c", child_code, pidfile])
end = time.monotonic() + 5.0
while os.getppid() != 1 and time.monotonic() < end:
    time.sleep(0.01)
tmp = pidfile + ".tmp"
open(tmp, "w").write(str(os.getpid()))
os.replace(tmp, pidfile)
time.sleep(30)
"""


_READY_SLEEP = (
    "import sys, time; from pathlib import Path; "
    "Path(sys.argv[1]).write_text('ok'); time.sleep(30)"
)


def _own_group(tmp_path: Path, name: str) -> tuple[subprocess.Popen[bytes], Path]:
    ready = tmp_path / f"{name}.ready"
    proc = subprocess.Popen(
        ["/bin/sh", "-c", f": > {ready}; sleep 30; : > {tmp_path / name}"],
        start_new_session=True,
    )
    return proc, ready


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _kill_and_wait(pid: int) -> None:
    with contextlib.suppress(OSError):
        os.kill(pid, signal.SIGKILL)
    _wait_until(lambda: not _pid_alive(pid), timeout=10.0)


def _daemon(tmp_path: Path, mark: str, how: str) -> int:
    pidfile = tmp_path / f"pid-{how}-{os.urandom(4).hex()}"
    tree = tmp_path / "tree"
    tree.mkdir(exist_ok=True)
    env = {**os.environ, holder.MARK_ENV: mark}
    subprocess.run([sys.executable, "-c", _DAEMON, str(pidfile), how], cwd=tree, env=env,
                   check=True)
    _wait_until(pidfile.exists, timeout=10.0)
    return int(pidfile.read_text())


def _orphan(tmp_path: Path, cwd: Path, tag: str) -> int:
    """A daemon (parent init) of this user, with no mark, running in `cwd`"""
    cwd.mkdir(parents=True, exist_ok=True)
    pidfile = tmp_path / f"pid-{tag}"
    env = {k: v for k, v in os.environ.items() if k != holder.MARK_ENV}
    subprocess.run([sys.executable, "-c", _DAEMON, str(pidfile), "scrub"],
                   cwd=cwd, env=env, check=True)
    _wait_until(pidfile.exists, timeout=10.0)
    return int(pidfile.read_text())


def test_mark_env_avoids_codex_default_policy_excludes() -> None:
    """Codex's default `shell_environment_policy` excludes `*KEY*`, `*SECRET*`, `*TOKEN*`;
    `MARK_ENV` avoids all three so tool shells inherit it."""
    assert holder.MARK_ENV == "CLUSTER_SESSION_MARK"
    upper = holder.MARK_ENV.upper()
    for excluded in ("KEY", "SECRET", "TOKEN"):
        assert excluded not in upper


def test_start_time_and_group_live(monkeypatch: pytest.MonkeyPatch) -> None:
    assert holder.start_time(os.getpid())
    assert holder._group_live(os.getpgid(0)) is True

    # A freshly reaped child's pid is gone
    short = subprocess.Popen([sys.executable, "-c", "pass"])
    dead_pid = short.pid
    short.wait(timeout=10)
    assert holder.start_time(dead_pid) is None

    # Another user's group (PermissionError) is not treated as our live child group
    def deny(pgid: int, sig: int) -> None:
        raise PermissionError

    monkeypatch.setattr(os, "killpg", deny)
    assert holder._group_live(os.getpgid(0)) is False


@pytest.mark.parametrize(
    ("text", "secs"),
    [
        ("00:31", 31),
        ("1:02:03", 3723),
        ("2-00:00:01", 172801),
        ("10-23:59:59", 950399),
        ("x", None),
        ("1", None),
        ("", None),
        ("bad-00:10", None),
    ],
)
def test_ps_elapsed_times_are_read(text: str, secs: int | None) -> None:
    assert holder._elapsed_s(text) == secs


def test_darwin_environ_reads_child_env_on_macos_else_none(tmp_path: Path) -> None:
    if sys.platform != "darwin":
        assert holder._darwin_environ(os.getpid()) is None
        return

    token = os.urandom(12).hex()
    ready = tmp_path / "darwin.ready"
    p = subprocess.Popen(
        [sys.executable, "-c", _READY_SLEEP, str(ready)],
        env={**os.environ, "CLUSTER_TEST_DARWIN_ENV": token},
    )
    try:
        _wait_until(ready.exists)
        entries = holder._darwin_environ(p.pid)
        assert entries is not None
        assert f"CLUSTER_TEST_DARWIN_ENV={token}".encode() in entries
    finally:
        p.kill()
        p.wait(timeout=10)
    assert holder._darwin_environ(p.pid) is None


def test_orphan_cwds_finds_daemon_cwd_and_respects_since(tmp_path: Path) -> None:
    cwd = tmp_path / "orphan-dir"
    pid = _orphan(tmp_path, cwd, f"cwds-{os.urandom(4).hex()}")
    try:
        cwds = holder._orphan_cwds()
        assert pid in cwds
        assert os.path.realpath(cwds[pid]) == os.path.realpath(cwd)
        assert pid not in holder._orphan_cwds(since=time.time() + 60)
    finally:
        _kill_and_wait(pid)


def test_reap_child_ends_the_tool_groups_the_holder_recorded(tmp_path: Path) -> None:
    d = tmp_path / "s"
    d.mkdir()
    tool, tool_ready = _own_group(tmp_path, "late")
    other, other_ready = _own_group(tmp_path, "other")
    for p in (tool, other):  # its parent reaps it (a zombie still holds a group on Linux)
        threading.Thread(target=p.wait, daemon=True).start()
    try:
        _wait_until(lambda: tool_ready.exists() and other_ready.exists())
        tool_started = holder.start_time(tool.pid)
        assert tool_started is not None
        holder.write_json(d / "state.json", {"child_groups": [
            [tool.pid, tool_started],
            [other.pid, "Thu Jan  1 00:00:00 1970"],  # a later process with that pid
        ]})
        assert holder.reap_child(d, grace=5.0)
        tool.wait(timeout=10)
        assert tool.returncode is not None and tool.returncode != 0
        assert other.poll() is None  # proven not the recorded group: left alone
    finally:
        for p in (tool, other):
            with contextlib.suppress(OSError):
                os.killpg(p.pid, signal.SIGKILL)
            p.wait(timeout=10)
    assert not (tmp_path / "late").exists()


def test_stop_holder_reaps_orphaned_child_pgid_when_holder_already_dead(tmp_path: Path) -> None:
    """A holder killed by SIGKILL leaves its lock free and its child group running;
    `stop_holder` calls `reap_child` to end that group."""
    d = tmp_path / "s-sigkilled"
    d.mkdir()
    child, ready = _own_group(tmp_path, "child-late")
    threading.Thread(target=child.wait, daemon=True).start()
    try:
        _wait_until(ready.exists)
        started = holder.start_time(child.pid)
        assert started is not None
        holder.write_json(d / "state.json", {"child_pgid": child.pid, "child_started": started})
        assert holder.alive(d) is False
        assert holder.stop_holder(d, wait=1.0) is True
        child.wait(timeout=10)
        assert child.returncode is not None and child.returncode != 0
    finally:
        with contextlib.suppress(OSError):
            os.killpg(child.pid, signal.SIGKILL)
        child.wait(timeout=10)
    assert not (tmp_path / "child-late").exists()


@pytest.mark.parametrize("how", ["plain", "scrub"])
def test_reap_child_ends_a_daemon_that_left_every_group(tmp_path: Path, how: str) -> None:
    """`plain`: it keeps the session's mark in its environment; `scrub`: it removed the mark
    but runs in the session's tree"""
    mark = os.urandom(16).hex()
    pid = _daemon(tmp_path, mark, how)
    try:
        assert os.getpgid(pid) != os.getpgid(0) and _pid_alive(pid)
        d = tmp_path / "session"
        d.mkdir()
        holder.write_json(d / "state.json", {
            "tool_mark": mark,
            "tool_roots": [str(tmp_path / "tree")],
        })
        assert holder.reap_child(d, grace=5.0)
        _wait_until(lambda: not _pid_alive(pid), timeout=10.0)
        assert not _pid_alive(pid)
    finally:
        _kill_and_wait(pid)


def test_a_daemon_without_the_mark_outside_the_session_is_the_residual(tmp_path: Path) -> None:
    """Removed the mark and left the tree: nothing the holder can read ties it to the session
    (docs 5.1); `reap_child` does not claim more than it verified: this is not one it saw"""
    mark = os.urandom(16).hex()
    pid = _daemon(tmp_path, mark, "away")
    try:
        assert pid not in holder.marked(mark, (str(tmp_path / "tree"),))
    finally:
        _kill_and_wait(pid)


def test_a_failures_reap_gives_no_grace(tmp_path: Path) -> None:
    """`polite=False`: SIGKILL at once; a tool that works when asked to end never does"""
    out = tmp_path / "late.txt"
    ready = tmp_path / "trap.ready"
    p = subprocess.Popen(
        ["/bin/sh", "-c", f"trap 'echo late > {out}; exit 0' TERM; : > {ready}; sleep 30 & wait"],
        start_new_session=True,
    )
    try:
        _wait_until(ready.exists)
        # the leader is this test's child: a zombie until waited for (Linux counts it live)
        holder.reap_group(p.pid, holder.start_time(p.pid), grace=0.5, polite=False)
        assert p.wait(timeout=10) == -signal.SIGKILL  # killed outright: its TERM trap never ran
        _wait_until(lambda: not holder._group_live(p.pid), timeout=10.0)
        assert not out.exists()
    finally:
        with contextlib.suppress(OSError):
            os.killpg(p.pid, signal.SIGKILL)
        p.wait(timeout=10)


def test_reap_group_ignores_invalid_or_self_pgid_and_escalates_to_sigkill(tmp_path: Path) -> None:
    for bad in (None, True, False, 0, 1, -5, os.getpgid(0), "123"):
        assert holder.reap_group(bad, None, grace=0.1) is True

    ready = tmp_path / "ignore-term.ready"
    code = (
        "import signal, sys, time; from pathlib import Path\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "Path(sys.argv[1]).write_text('ok')\n"
        "time.sleep(30)\n"
    )
    p = subprocess.Popen([sys.executable, "-c", code, str(ready)], start_new_session=True)
    threading.Thread(target=p.wait, daemon=True).start()
    try:
        _wait_until(ready.exists)
        started = holder.start_time(p.pid)
        assert started is not None
        assert holder.reap_group(p.pid, started, grace=1.0, polite=True) is True
        assert p.wait(timeout=10) == -signal.SIGKILL
    finally:
        with contextlib.suppress(OSError):
            os.killpg(p.pid, signal.SIGKILL)
        p.wait(timeout=10)


def test_a_daemon_older_than_the_session_is_not_its(tmp_path: Path) -> None:
    mark = os.urandom(16).hex()
    pid = _daemon(tmp_path, mark, "scrub")
    try:
        roots = (str(tmp_path / "tree"),)
        assert pid in holder.marked(mark, roots)
        assert pid not in holder.marked(mark, roots, since=time.time() + 60)
    finally:
        _kill_and_wait(pid)


@pytest.mark.parametrize("where", ["elsewhere", "another_sessions_tree", "a_sibling_prefix"])
def test_the_sweep_leaves_a_daemon_outside_the_session_alone(tmp_path: Path, where: str) -> None:
    """Parent init, same user, started after the session, no mark: outside the session's tree
    and temp dir it is not the session's, whatever else it shares (`t-1` vs `t-12`)"""
    since = time.time() - 1
    tree = tmp_path / "wt" / "t-1"
    tree.mkdir(parents=True)
    cwd = {
        "elsewhere": tmp_path / "elsewhere",
        "another_sessions_tree": tmp_path / "wt" / "t-2",
        "a_sibling_prefix": tmp_path / "wt" / "t-12",
    }[where]
    tag = f"orphan-{os.urandom(6).hex()}"
    pid = _orphan(tmp_path, cwd, tag)
    try:
        mark = os.urandom(16).hex()
        assert pid not in holder.marked(mark, (str(tree),), since)
        assert holder.sweep_marked(mark, (str(tree),), grace=1.0, since=since)
        assert _pid_alive(pid)
    finally:
        _kill_and_wait(pid)


def test_a_pid_reused_between_the_scan_and_the_kill_is_left_alone(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The start time read before the signal is not the one read at the scan: another process
    has that pid now, and it is not signalled"""
    mark = os.urandom(16).hex()
    pid = _daemon(tmp_path, mark, "plain")
    try:
        real = holder.start_time
        seen: dict[int, int] = {}

        def reused(p: int) -> str | None:
            seen[p] = seen.get(p, 0) + 1
            st = real(p)
            # each read after the first: yet another process on that pid
            return st if seen[p] == 1 or st is None else f"{st} #{seen[p]}"

        monkeypatch.setattr(holder, "start_time", reused)
        assert not holder.sweep_marked(mark, (), grace=0.3)
        assert _pid_alive(pid)
    finally:
        _kill_and_wait(pid)


@pytest.mark.parametrize("how", ["argv", "value_after_space", "value_prefix"])
def test_a_mark_outside_an_exact_environment_entry_is_not_the_sessions(
        tmp_path: Path, how: str) -> None:
    """The mark in a process's arguments, or inside another variable's value, is not the
    session's: such a process is never signalled by mark"""
    mark = os.urandom(16).hex()
    want = f"{holder.MARK_ENV}={mark}"
    ready = tmp_path / f"mark-{how}.ready"
    env = {k: v for k, v in os.environ.items() if k != holder.MARK_ENV}
    argv = [sys.executable, "-c", _READY_SLEEP, str(ready)]
    if how == "argv":
        argv.append(want)
    elif how == "value_after_space":
        env["FOO"] = f"a {want}"
    else:
        env[holder.MARK_ENV] = f"{mark}x"
    p = subprocess.Popen(argv, env=env)
    try:
        _wait_until(ready.exists)
        assert p.pid not in holder.marked(mark)
        assert holder.sweep_marked(mark, grace=0.5)
        assert p.poll() is None
    finally:
        p.kill()
        p.wait(timeout=10)


def test_an_exact_environment_entry_is_the_sessions(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mark = os.urandom(16).hex()
    ready = tmp_path / "exact.ready"
    p = subprocess.Popen(
        [sys.executable, "-c", _READY_SLEEP, str(ready)],
        env={**os.environ, holder.MARK_ENV: mark},
    )
    try:
        _wait_until(ready.exists)
        assert holder.marked(mark) == [p.pid]
        # Marks shorter than 16 chars are ignored
        assert holder.marked(mark[:15]) == []
        # Current process is never included
        monkeypatch.setenv(holder.MARK_ENV, mark)
        assert os.getpid() not in holder.marked(mark)
    finally:
        p.kill()
        p.wait(timeout=10)
