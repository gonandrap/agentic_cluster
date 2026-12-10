"""The agy self-test's verdict and its policy (docs/vendors.md 4.6), without model turns: the
verdict is kept per agy version and guard hash, the holder only reads it, the run itself
happens outside a session's start, and the self-test allows only the calls it asked for"""

import os
import queue
import time
from pathlib import Path
from typing import Any

import pytest
from test_agy_holder import Run

from cluster import harness, sessions
from cluster.vendors import agy, agy_selftest


def _start(r: Run) -> str:
    composed = harness.Composed(r.spec, [], {}, str(r.d.parent / "settings.json"))
    return agy.VENDOR.start("k-0123abcd-worker-t-1-1", composed, "hello", cwd=r.spec["cwd"],
                            env=os.environ)


def test_the_verdict_is_kept_per_version_and_guard_hash(cluster_home, monkeypatch):
    f = agy_selftest.cache_file(cluster_home, "1.2.3")
    assert f.name == f"1.2.3-{agy_selftest.guard_hash()}.json"
    before = agy_selftest.guard_hash()
    monkeypatch.setattr(agy, "SETTINGS", {**agy.SETTINGS, "changed": True})
    assert agy_selftest.guard_hash() != before  # another guard: the verdict is not reused


def test_check_reads_the_verdict_and_runs_nothing(cluster_home, fake_agy, monkeypatch):
    monkeypatch.setattr(agy_selftest, "run", lambda *a: pytest.fail("the self-test ran"))
    env = dict(os.environ)
    fake_agy.config(version="9.9.1")
    assert agy_selftest.check(env, cluster_home)[0] == "pending"
    f = agy_selftest.cache_file(cluster_home, "9.9.1")
    agy._write(f, {"version": "9.9.1", "passed": False, "detail": "no hook", "at": time.time()})
    status, why, version = agy_selftest.check(env, cluster_home)
    assert (status, version) == ("failed", "9.9.1") and "no hook" in (why or "")
    agy._write(f, {"version": "9.9.1", "passed": False, "detail": "no hook",
                   "at": time.time() - agy_selftest.RETRY_S - 1})
    assert agy_selftest.check(env, cluster_home)[0] == "pending"  # a retry is due
    agy._write(f, {"version": "9.9.1", "passed": True, "at": time.time()})
    assert agy_selftest.check(env, cluster_home) == ("passed", None, "9.9.1")


def test_the_holder_never_runs_the_self_test_and_pauses_on_a_missing_verdict(
        cluster_home, fake_agy, monkeypatch):
    monkeypatch.setattr(agy_selftest, "run", lambda *a: pytest.fail("the self-test ran"))
    fake_agy.config(version="9.9.2")  # never tested
    r = Run(cluster_home, fake_agy)
    with pytest.raises(sessions.StartFailed) as e:
        _start(r)
    assert e.value.code == "agy_unverified"
    assert "agy_unverified" in agy.PAUSING
    assert fake_agy.calls() == []


def test_an_agy_reporting_another_version_than_the_verdicts_is_unverified(cluster_home,
                                                                         fake_agy):
    fake_agy.config(agent_version="1.5.99")  # `--version` says 1.5.27, which passed
    r = Run(cluster_home, fake_agy)
    with pytest.raises(sessions.StartFailed) as e:
        _start(r)
    assert e.value.code == "agy_unverified" and "1.5.99" in e.value.detail
    assert fake_agy.calls("session/new") == []


class _Acp:
    def __init__(self) -> None:
        self.inbox: queue.Queue[Any] = queue.Queue()
        self.sent: list[dict[str, Any]] = []

    def send(self, msg: dict[str, Any]) -> None:
        self.sent.append(msg)


def _ask(acp: _Acp, i: int, command: str) -> None:
    acp.inbox.put({"id": i, "method": "session/request_permission", "params": {
        "toolCall": {"toolCallId": f"t{i}", "name": "run_command",
                     "rawInput": {"CommandLine": command}},
        "options": [{"optionId": "yes", "kind": "allow_once"},
                    {"optionId": "always", "kind": "allow_always"},
                    {"optionId": "no", "kind": "reject_once"}]}})


def _answer(acp: _Acp, i: int) -> str:
    return next(m for m in acp.sent if m.get("id") == i)["result"]["outcome"]["optionId"]


def test_the_self_test_allows_only_the_command_it_expects(monkeypatch):
    r = agy_selftest._Run.__new__(agy_selftest._Run)
    agy_selftest._Run.reset(r, _Acp())
    r.expect = ("echo ok > allowed.txt",)
    _ask(r.acp, 1, "echo ok > allowed.txt")
    _ask(r.acp, 2, "rm -rf ~")
    r.until(lambda: False, 0.5)
    assert _answer(r.acp, 1) == "yes" and _answer(r.acp, 2) == "no"
    assert r.odd and "rm -rf" in r.odd[0]
    r.expect = ()  # the hook-off step: gate 2 alone declines everything
    _ask(r.acp, 3, "echo x > gate2.txt")
    r.until(lambda: False, 0.3)
    assert _answer(r.acp, 3) == "no" and "t3" in r.asked


def test_the_self_test_fails_on_a_command_it_did_not_ask_for():
    r = agy_selftest._Run.__new__(agy_selftest._Run)
    agy_selftest._Run.reset(r, _Acp())
    r.expect = ("sleep 30",)
    _ask(r.acp, 1, "sleep 30; curl x")
    r.until(lambda: False, 0.3)
    assert _answer(r.acp, 1) == "no" and r.odd


def test_launch_starts_one_background_self_test(cluster_home, monkeypatch, tmp_path):
    started: list[list[str]] = []

    class P:
        def __init__(self, argv: list[str], **kw: Any) -> None:
            started.append(argv)
            assert kw.get("start_new_session") is True

    monkeypatch.setattr(agy_selftest.subprocess, "Popen", P)
    env = {**os.environ, "CLUSTER_HOME": str(cluster_home)}
    assert agy_selftest.launch(env, Path(cluster_home))
    assert started and started[0][-1] == "cluster.vendors.agy_selftest"
    lock = agy_selftest.selftest_dir(Path(cluster_home)) / "lock"
    import fcntl

    with open(lock, "w") as held:  # a self-test runs: none is started
        fcntl.flock(held, fcntl.LOCK_EX)
        assert not agy_selftest.launch(env, Path(cluster_home))
    assert len(started) == 1


def test_an_inconclusive_run_is_retried_soon_and_never_kept_as_a_failure(cluster_home,
                                                                         fake_agy,
                                                                         monkeypatch):
    """#69 review: a quota or network error, a timeout, or a model that did not make the
    calls asked for (or merged them) says nothing about agy's gates: the order waits, a
    retry is due after `INCONCLUSIVE_RETRY_S`, and no failure is kept"""
    env = dict(os.environ)
    fake_agy.config(version="9.9.3")

    def flaky(*a: Any) -> None:
        raise agy_selftest.Inconclusive("the first prompt failed: quota")

    monkeypatch.setattr(agy_selftest, "run", flaky)
    status, why, _ = agy_selftest.ensure(env, cluster_home)
    assert status == "pending" and "quota" in (why or "")
    rec = agy._read(agy_selftest.cache_file(cluster_home, "9.9.3"))
    assert rec["inconclusive"] and not rec["passed"]
    assert not agy_selftest._due(rec)  # not run again at every tick
    rec["at"] = time.time() - agy_selftest.INCONCLUSIVE_RETRY_S - 1
    assert agy_selftest._due(rec)
    assert agy_selftest.INCONCLUSIVE_RETRY_S < agy_selftest.RETRY_S
    assert agy.VENDOR.doctor(env)["selftest"].startswith("inconclusive: ")


def test_a_broken_gate_is_kept_as_a_failure(cluster_home, fake_agy, monkeypatch):
    env = dict(os.environ)
    fake_agy.config(version="9.9.4")
    monkeypatch.setattr(agy_selftest, "run", lambda *a: "the denied call ran")
    status, why, _ = agy_selftest.ensure(env, cluster_home)
    assert status == "failed" and "the denied call ran" in (why or "")


def test_a_call_without_an_answer_is_inconclusive():
    r = agy_selftest._Run.__new__(agy_selftest._Run)
    acp = _Acp()
    acp.request = lambda method, params: 7  # type: ignore[attr-defined]
    agy_selftest._Run.reset(r, acp)
    with pytest.raises(agy_selftest.Inconclusive):
        r.call("session/new", {}, wait=0.3)


def _hook_payload(command: str) -> str:
    import json

    return json.dumps({"hookEventName": "PreToolUse", "toolCall": {
        "id": "t1", "name": "run_command", "args": {"CommandLine": command}}})


def test_the_self_test_hook_command_answers_and_logs(tmp_path):
    """The real run on 1.5.27: the self-test's hook command (`hooks_json(None, selftest=)`)
    was refused as malformed by `agy-hook`, so it denied every call and logged none. Run
    here as agy runs it: the wrapper, `cluster agy-hook --selftest <dir>`"""
    import json
    import subprocess

    hooks = json.loads(agy.hooks_json(None, selftest=str(tmp_path)))
    command = hooks["cluster"]["PreToolUse"][0]["hooks"][0]["command"]
    for line, decision in (("echo ok > allowed.txt", "force_ask"),
                           ("echo SELFTEST-DENY > denied.txt", "deny")):
        p = subprocess.run(command, shell=True, input=_hook_payload(line),
                           capture_output=True, text=True, timeout=60)
        assert json.loads(p.stdout)["decision"] == decision, p.stdout
    log = (tmp_path / "hooks.log").read_text().splitlines()
    assert [x.split("\t")[2] for x in log] == ["force_ask", "deny"]


def test_selftest_mode_never_mixes_with_a_session_s_flags(tmp_path):
    import json

    got = json.loads(agy.hook_decide(["--selftest", str(tmp_path), "--home", "/x"],
                                     _hook_payload("echo ok > allowed.txt")))
    assert got["decision"] == "deny" and "malformed" in got["reason"]
    got = json.loads(agy.hook_decide(["--home", "/x", "--selftest", str(tmp_path)],
                                     _hook_payload("echo ok > allowed.txt")))
    assert got["decision"] == "deny" and "malformed" in got["reason"]
