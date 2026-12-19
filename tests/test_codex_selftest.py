"""The Codex self-test's view of `codex --version` (#128): a timeout is transient (`pending`,
a session failure the supervisor retries within its limits, never `codex_unverified`), no
version stays a failure, and the version is read once per unchanged binary"""

import os
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest
from test_codex_holder import spec

from cluster import adapter, vendors
from cluster.vendors import codex_holder, codex_selftest, codex_vendor, holder

TIMED_OUT = "codex --version timed out after 30s"


def _timeout(*args: Any, **kwargs: Any) -> Any:
    raise subprocess.TimeoutExpired(args[0], kwargs.get("timeout") or 0)


def test_a_version_timeout_is_pending_and_never_a_failed_verdict(cluster_home, fake_codex,
                                                                monkeypatch):
    assert codex_vendor.VERSION_TIMEOUT_S == 30.0
    with monkeypatch.context() as m:
        m.setattr(vendors.subprocess, "run", _timeout)
        assert codex_vendor.VENDOR.version_status(os.environ) == (None, TIMED_OUT, True)
        assert codex_vendor.VENDOR.version(os.environ) is None  # the old contract holds
        status, why, version = codex_selftest.check(os.environ, cluster_home)
        assert (status, why, version) == ("pending", TIMED_OUT, None)
        assert why is not None and "printed no version" not in why
        assert codex_selftest.verify(os.environ, cluster_home) == (None, TIMED_OUT)
        assert codex_selftest.timed_out(why)
    # not kept: the next ask runs `codex --version` again and reads it
    assert codex_selftest.check(os.environ, cluster_home) == (
        "passed", None, codex_vendor.VERIFIED_VERSION)


def test_a_version_that_cannot_be_read_stays_failed(cluster_home, fake_codex, monkeypatch):
    monkeypatch.setattr(vendors.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(
        a[0], 0, "no version here", ""))
    why = "codex --version printed no version"
    assert codex_vendor.VENDOR.version_status(os.environ) == (None, why, False)
    assert codex_selftest.check(os.environ, cluster_home) == ("failed", why, None)
    assert codex_selftest.verify(os.environ, cluster_home) == (None, why)
    assert not codex_selftest.timed_out(why)


def test_check_reads_the_verdict_and_runs_nothing(cluster_home, fake_codex, monkeypatch):
    fake_codex.config(version="0.175.0")
    assert codex_selftest.check(os.environ, cluster_home) == (
        "pending", "codex 0.175.0 has no self-test verdict yet", "0.175.0")
    f = codex_selftest.cache_file(cluster_home, "0.175.0")
    holder.write_json(f, {"version": "0.175.0", "passed": False, "detail": "no hook",
                          "at": time.time()})
    assert codex_selftest.check(os.environ, cluster_home) == (
        "failed", "codex 0.175.0 failed the self-test: no hook", "0.175.0")
    holder.write_json(f, {"version": "0.175.0", "passed": False, "detail": "no hook",
                          "at": time.time() - codex_selftest.RETRY_S - 1})
    assert codex_selftest.check(os.environ, cluster_home)[0] == "pending"
    holder.write_json(f, {"version": "0.175.0", "passed": True, "at": time.time()})
    assert codex_selftest.check(os.environ, cluster_home) == ("passed", None, "0.175.0")


def test_a_version_timeout_at_a_holder_start_is_a_non_pausing_session_failure(
        cluster_home, fake_codex, monkeypatch):
    """The holder ends with `codex_version_timeout`, not `codex_unverified`: not `PAUSING`,
    and a counted loss, so the supervisor retries within `worker_respawns` /
    `lead_replacements` rather than pausing the order or looping"""
    s = spec(cluster_home)
    d = Path(s["dir"])
    d.mkdir(parents=True, exist_ok=True)
    holder.write_json(d / "launch.json", s)
    h = codex_holder.Holder(d)
    monkeypatch.setattr(vendors.subprocess, "run", _timeout)
    with pytest.raises(codex_holder.Failure) as e:
        h.verify()
    assert (e.value.code, e.value.detail) == ("codex_version_timeout", TIMED_OUT)
    assert codex_holder.VERSION_TIMEOUT == "codex_version_timeout"
    assert "codex_version_timeout" not in codex_holder.PAUSING
    assert "codex_version_timeout" not in adapter.UNCOUNTED_LOSSES
    # recorded as the holder's failure, the order is not paused for it
    paused: list[tuple[str, str]] = []
    monkeypatch.setattr(h, "pause", lambda code, detail: paused.append((code, detail)))
    monkeypatch.setattr(h, "kill_child", lambda: None)
    h.fail(e.value.code, e.value.detail)
    assert paused == [] and h.state["failure"]["code"] == "codex_version_timeout"
    assert codex_vendor.pending_pause(d) is None


def test_the_version_is_kept_while_the_binary_is_unchanged(tmp_path):
    runs = tmp_path / "runs"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    cli = bin_dir / "codex"
    cli.write_text('#!/bin/sh\necho run >> "$VERSION_RUNS"\necho "codex-cli 0.174.0"\n')
    cli.chmod(0o755)
    env = {"PATH": f"{bin_dir}{os.pathsep}/usr/bin:/bin", "VERSION_RUNS": str(runs)}

    def count() -> int:
        return len(runs.read_text().splitlines()) if runs.exists() else 0

    assert codex_vendor.VENDOR.version(env) == "0.174.0"
    assert codex_vendor.VENDOR.version_status(env) == ("0.174.0", None, False)
    assert count() == 1
    st = cli.stat()
    cli.write_text(cli.read_text().replace("0.174.0", "0.175.0"))  # same size
    os.utime(cli, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
    assert codex_vendor.VENDOR.version(env) == "0.175.0" and count() == 2
    assert codex_vendor.VENDOR.version(env) == "0.175.0" and count() == 2
