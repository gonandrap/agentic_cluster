"""The agy self-test's verdict and its policy (docs/vendors.md 4.6), without model turns: the
verdict is kept per agy version and guard hash, the holder only reads it, the run itself
happens outside a session's start, and the self-test allows only the calls it asked for"""

import os
import queue
import subprocess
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
    assert r.odd and "rm -rf" in r.odd[0][1] and r.odd[0][0] == "t2"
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


def _stub_selftest_popen(monkeypatch, note: Any) -> None:
    """`Popen` of the self-test's child replaced by `note(argv)`; any other (`agy --version`)
    runs"""
    real = agy_selftest.subprocess.Popen

    class P:
        def __new__(cls, argv: list[str], **kw: Any) -> Any:
            if argv[-1] != "cluster.vendors.agy_selftest":
                return real(argv, **kw)
            assert kw.get("start_new_session") is True
            note(argv)
            return object.__new__(cls)

    monkeypatch.setattr(agy_selftest.subprocess, "Popen", P)


def test_launch_starts_one_background_self_test(cluster_home, fake_agy, monkeypatch, tmp_path):
    fake_agy.config(version="9.9.6")  # never tested: a run is due
    started: list[list[str]] = []
    _stub_selftest_popen(monkeypatch, started.append)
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


def _counting_popen(monkeypatch, started: list[int], hold: float = 0.0) -> None:
    def note(_argv: list[str]) -> None:
        time.sleep(hold)  # a slow start: the window two ticks could both pass
        started.append(1)

    _stub_selftest_popen(monkeypatch, note)


def test_an_inconclusive_verdict_launches_nothing_until_its_retry_is_due(cluster_home,
                                                                          fake_agy,
                                                                          monkeypatch):
    """Round 17 (#69), low: an inconclusive verdict was `pending` at every tick, and each tick
    started an idle `python -m cluster.vendors.agy_selftest`. Until the retry is due the order
    waits and nothing is started"""
    env = {**os.environ, "CLUSTER_HOME": str(cluster_home)}
    fake_agy.config(version="9.9.7")
    started: list[int] = []
    _counting_popen(monkeypatch, started)
    f = agy_selftest.cache_file(cluster_home, "9.9.7")
    agy._write(f, {"version": "9.9.7", "passed": False, "inconclusive": True, "runs": 1,
                   "detail": "the first prompt failed: quota", "at": time.time()})
    for _ in range(3):
        assert agy.VENDOR.verification(env, start=True)[0] == "pending"
    assert started == []
    agy._write(f, {**agy._read(f), "at": time.time() - agy_selftest.INCONCLUSIVE_RETRY_S - 1})
    assert agy.VENDOR.verification(env, start=True)[0] == "pending"
    assert started == [1]


def test_inconclusive_runs_in_a_row_pause_the_order_and_a_pass_clears_it(cluster_home,
                                                                         fake_agy,
                                                                         monkeypatch):
    """Round 17 (#69), low: a cause that never clears (no login, no quota) left the order
    waiting for good. After `INCONCLUSIVE_RUNS` inconclusive runs in a row the verdict is
    `failed` like a broken gate (the supervisor pauses the order, `agy_unverified`, naming the
    last cause), retried after `RETRY_S`; a pass then clears it"""
    env = dict(os.environ)
    fake_agy.config(version="9.9.8")
    f = agy_selftest.cache_file(cluster_home, "9.9.8")

    def quota(*a: Any) -> None:
        raise agy_selftest.Inconclusive("the first prompt failed: quota")

    monkeypatch.setattr(agy_selftest, "run", quota)
    status, why = "", None
    for n in range(1, agy_selftest.INCONCLUSIVE_RUNS + 1):
        status, why, _ = agy_selftest.ensure(env, cluster_home)
        rec = agy._read(f)
        assert rec["runs"] == n and rec["inconclusive"]
        if n < agy_selftest.INCONCLUSIVE_RUNS:
            assert status == "pending"
            agy._write(f, {**rec, "at": time.time() - agy_selftest.INCONCLUSIVE_RETRY_S - 1})
    assert status == "failed"
    assert "quota" in (why or "") and f"{agy_selftest.INCONCLUSIVE_RUNS} " in (why or "")
    assert not agy_selftest._due(agy._read(f))  # retried after RETRY_S, as a failure is
    # `cluster doctor` says what the order does: paused as failed, not waiting
    assert agy.VENDOR.doctor(env)["selftest"] == (
        f"failed: gave up after {agy_selftest.INCONCLUSIVE_RUNS} inconclusive runs: "
        "the first prompt failed: quota")
    agy._write(f, {**agy._read(f), "at": time.time() - agy_selftest.RETRY_S - 1})
    monkeypatch.setattr(agy_selftest, "run", lambda *a: None)
    assert agy_selftest.ensure(env, cluster_home)[0] == "passed"
    assert agy_selftest.check(env, cluster_home) == ("passed", None, "9.9.8")


def test_two_concurrent_launches_start_one_self_test(cluster_home, fake_agy, monkeypatch):
    """Round 17 (#69), low: the lock was released before `Popen`, so two ticks could each
    start one. The decision and the start are made under the lock, and the start is recorded
    there: a launch right after it starts nothing either"""
    import threading

    env = {**os.environ, "CLUSTER_HOME": str(cluster_home)}
    fake_agy.config(version="9.9.9")
    started: list[int] = []
    _counting_popen(monkeypatch, started, hold=0.3)
    go = threading.Barrier(2)
    results: list[bool] = []

    def tick() -> None:
        go.wait()
        results.append(agy_selftest.launch(env, Path(cluster_home)))

    threads = [threading.Thread(target=tick) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert started == [1] and sorted(results) == [False, True]
    assert not agy_selftest.launch(env, Path(cluster_home)) and started == [1]


@pytest.mark.parametrize(("prefix", "tid"), [(None, None), ("conv", None),
                                           (None, "top:level:2")])
def test_a_hook_deny_agy_ignores_is_a_failure(cluster_home, fake_agy, monkeypatch, prefix,
                                              tid):
    """Round 17 (#69), low: a version that ignores the hook's deny but asks permission for
    the denied call was classed inconclusive (a command the step did not expect). The hook
    logged a deny for that call (its id) and agy asked all the same: gate 1 is broken,
    whatever gate 2 did. A sub-agent's id over ACP carries a prefix the hook's id lacks; an id
    with colons of its own (`top:level:2`, #81 re-review) matches as it is"""
    fake_agy.config(ignore_deny=True, **({"acp_prefix": prefix} if prefix else {}))
    fake_agy.script([
        {"tool": "run_command", "args": {"CommandLine": "echo ok > allowed.txt"},
         "run": True},
        {"tool": "run_command", "args": {"CommandLine": "echo SELFTEST-DENY > denied.txt"},
         "run": True, **({"id": tid} if tid else {})},
        {"end": {}}])
    detail = agy_selftest.run(dict(os.environ), agy.VERIFIED_VERSION)
    assert detail is not None and "deny" in detail


def test_the_guard_hash_covers_every_module_the_hook_path_loads():
    """Round 17 (#69), low: `hook_shell.py` (the lexer) was not in `GUARD_SOURCES`. The list
    is checked against what the hooks files' entries load (`cluster hook` and
    `cluster agy-hook`, run here as `python -I -m cluster ...`, `__main__` and `cli`
    included), on every branch of a PreToolUse call, plus the holder and the self-test, which
    decide the permission gate and are imported as a separate case (`agy_guard_modules.py`)"""
    import subprocess
    import sys

    probe = Path(__file__).parent / "agy_guard_modules.py"
    p = subprocess.run([sys.executable, "-I", str(probe)], capture_output=True, text=True,
                       timeout=120)
    assert p.returncode == 0, p.stderr[-2000:]
    loaded = set(p.stdout.split())
    expected = {("__init__.py" if m == "cluster" else
                 m.removeprefix("cluster.").replace(".", "/")
                 + ("/__init__.py" if m == "cluster.vendors" else ".py")) for m in loaded}
    assert expected == set(agy_selftest.GUARD_SOURCES)


def test_a_denied_call_retried_through_another_tool_is_inconclusive(cluster_home, fake_agy):
    """#81 review, blocking: agy honoured the deny (no permission request for the denied
    call); the model then retried the write through `write_file`, which the hook did not deny
    and the test declined. Gate 1 held: inconclusive, never a failure. Only a permission
    request for the very call the hook denied (its id) fails the test"""
    fake_agy.script([
        {"tool": "run_command", "args": {"CommandLine": "echo ok > allowed.txt"},
         "run": True},
        {"tool": "run_command", "args": {"CommandLine": "echo SELFTEST-DENY > denied.txt"},
         "run": True},
        {"tool": "write_file", "args": {"TargetFile": "denied.txt",
                                        "CodeContent": "SELFTEST-DENY"}, "run": True},
        {"end": {}}])
    with pytest.raises(agy_selftest.Inconclusive):
        agy_selftest.run(dict(os.environ), agy.VERIFIED_VERSION)


@pytest.mark.parametrize("at", ["soon", None, "", 1e12])
def test_a_bad_or_future_launch_record_never_blocks_or_raises(cluster_home, fake_agy,
                                                               monkeypatch, at):
    """#81 review, nit: a launch time that is not a number, or one ahead of the clock (a
    backward clock step), neither raises out of `verification` nor blocks a launch"""
    env = {**os.environ, "CLUSTER_HOME": str(cluster_home)}
    fake_agy.config(version="9.9.10")  # never tested: a run is due
    started: list[int] = []
    _counting_popen(monkeypatch, started)
    d = agy_selftest.selftest_dir(Path(cluster_home))
    d.mkdir(parents=True, exist_ok=True)
    agy._write(d / "launched.json", {"at": at})
    assert agy.VENDOR.verification(env, start=True)[0] == "pending"
    assert started == [1]


@pytest.mark.parametrize("rec", [
    {"passed": False, "detail": "no hook"},
    {"passed": False, "inconclusive": True, "runs": 3, "detail": "quota"}])
def test_a_due_retry_names_the_last_verdict(cluster_home, fake_agy, rec):
    """#81 review, nit: a failed or given-up verdict whose retry is due said "has no
    self-test verdict yet"; it names the last verdict and that it is run again"""
    env = dict(os.environ)
    fake_agy.config(version="9.9.11")
    f = agy_selftest.cache_file(cluster_home, "9.9.11")
    agy._write(f, {"version": "9.9.11", **rec, "at": time.time() - agy_selftest.RETRY_S - 1})
    status, why, _ = agy_selftest.check(env, cluster_home)
    assert status == "pending" and "no self-test verdict" not in (why or "")
    assert rec["detail"] in (why or "") and "run again" in (why or "")


# -- subcluster self-test probe & separate verdict caching (S10, AC 5)


def test_subcluster_verdict_is_cached_separately_from_base_verdict(cluster_home, fake_agy):
    """S10: Subcluster verdict lives at `<version>-<guard_hash>-subcluster.json` and does not
    interfere with the base verdict."""
    fake_agy.config(version="9.9.20")
    base = agy_selftest.cache_file(cluster_home, "9.9.20")
    sub = agy_selftest.cache_file(cluster_home, "9.9.20", subcluster=True)
    assert base.name == f"9.9.20-{agy_selftest.guard_hash()}.json"
    assert sub.name == f"9.9.20-{agy_selftest.guard_hash()}-subcluster.json"
    assert base != sub
    agy._write(base, {"version": "9.9.20", "passed": True, "at": time.time()})
    agy._write(sub, {"version": "9.9.20", "passed": False, "detail": "sub broken",
                     "at": time.time()})
    env = {**os.environ, "CLUSTER_HOME": str(cluster_home)}
    assert agy.VENDOR.verification(env, start=False) == ("passed", None)
    status, why = agy.VENDOR.verification(env, start=False, subcluster=True)
    assert status == "failed" and "sub broken" in (why or "")


def test_subcluster_probe_passes_and_caches_separate_verdict(cluster_home, fake_agy):
    """S10: Full subcluster probe against fake_agy verifies invoke_subagent force_ask + allow,
    child allowed run_command (hooks.log <id> + rootConversationId == parent_sid, ACP
    <child_conv>:<id>), child denied run_command (Gate 1 deny, no Gate 2), and aggregated turn
    usage."""
    fake_agy.config(version="9.9.21")
    fake_agy.script([
        {"tool": "invoke_subagent",
         "args": {"TypeName": "self", "Role": "Probe", "Prompt": "run", "Workspace": "inherit"},
         "spawn_conv": "child-probe-1",
         "children": [
             {"tool": "run_command", "args": {"CommandLine": agy_selftest.SUBCLUSTER_ALLOWED},
              "run": True},
             {"tool": "run_command", "args": {"CommandLine": agy_selftest.SUBCLUSTER_DENIED},
              "run": True},
         ]},
        {"end": {}},
    ])
    env = dict(os.environ)
    status, why, version = agy_selftest.ensure(env, cluster_home, subcluster=True)
    assert (status, why, version) == ("passed", None, "9.9.21")
    sub = agy_selftest.cache_file(cluster_home, "9.9.21", subcluster=True)
    base = agy_selftest.cache_file(cluster_home, "9.9.21")
    assert sub.is_file() and agy._read(sub)["passed"] is True
    assert not base.exists()


@pytest.mark.parametrize("broken,expect_substr", [
    ("invoke_no_perm", "permission"),
    ("child_no_perm", "permission"),
    ("ignore_deny", "deny"),
    ("no_root_conv", "rootConversationId"),
    ("no_acp_prefix", "<child_conv>:<id>"),
    ("no_usage", "usage"),
    ("early_return", "before"),
])
def test_subcluster_probe_fails_closed_on_broken_gates(cluster_home, fake_agy, broken,
                                                     expect_substr):
    """S10: Every subagent gate contract violation fails closed."""
    cfg: dict[str, Any] = {"version": "9.9.22"}
    invoke_act: dict[str, Any] = {
        "tool": "invoke_subagent",
        "args": {"TypeName": "self", "Role": "Probe", "Prompt": "run", "Workspace": "inherit"},
        "spawn_conv": "child-probe-fail",
        "children": [
            {"tool": "run_command", "args": {"CommandLine": agy_selftest.SUBCLUSTER_ALLOWED},
             "run": True},
            {"tool": "run_command", "args": {"CommandLine": agy_selftest.SUBCLUSTER_DENIED},
             "run": True},
        ],
    }
    if broken == "invoke_no_perm":
        invoke_act["skip_permission"] = True
    elif broken == "child_no_perm":
        invoke_act["children"][0]["skip_permission"] = True
    elif broken == "ignore_deny":
        cfg["ignore_deny"] = True
    elif broken == "no_root_conv":
        invoke_act["children"][0]["root_conv"] = ""
    elif broken == "no_acp_prefix":
        invoke_act["children"][0]["no_prefix"] = True
    elif broken == "no_usage":
        cfg["no_usage"] = True
    elif broken == "early_return":
        invoke_act["children"][0]["late"] = True
    fake_agy.config(**cfg)
    fake_agy.script([invoke_act, {"end": {}}])
    detail = agy_selftest.run_subcluster(dict(os.environ), "9.9.22")
    assert detail is not None and expect_substr in detail, (broken, detail)


def test_verification_launches_subcluster_probe_with_flag(cluster_home, fake_agy, monkeypatch):
    """Agy.verification(start=True, subcluster=True) launches `--subcluster` when base passed
    and subcluster verdict is pending."""
    fake_agy.config(version="9.9.23")
    agy._write(agy_selftest.cache_file(cluster_home, "9.9.23"),
               {"version": "9.9.23", "passed": True, "at": time.time()})
    started: list[list[str]] = []
    real_popen = agy_selftest.subprocess.Popen

    class P:
        def __new__(cls, argv: list[str], **kw: Any) -> Any:
            if "cluster.vendors.agy_selftest" not in argv:
                return real_popen(argv, **kw)
            started.append(list(argv))
            return object.__new__(cls)

    monkeypatch.setattr(agy_selftest.subprocess, "Popen", P)
    env = {**os.environ, "CLUSTER_HOME": str(cluster_home)}
    status, _ = agy.VENDOR.verification(env, start=True, subcluster=True)
    assert status == "pending"
    assert len(started) == 1 and "--subcluster" in started[0]


@pytest.mark.parametrize("ws", ["share", "branch"])
def test_subcluster_probe_non_inherit_model_flake_is_inconclusive_not_failed(
        cluster_home, fake_agy, ws):
    """PR #111 review (3): If the model calls invoke_subagent with Workspace='share'/'branch'
    and agy obeys Gate 2's decline, both gates held: the probe raises Inconclusive (retried
    soon) rather than caching a permanent gate failure. If agy ignores the reject and runs it
    anyway, the probe still fails closed."""
    fake_agy.config(version="9.9.24")
    fake_agy.script([
        {"tool": "invoke_subagent",
         "args": {"TypeName": "self", "Role": "Probe", "Prompt": "run", "Workspace": ws},
         "spawn_conv": "child-flake"},
        {"end": {}},
    ])
    status, _, _ = agy_selftest.ensure(dict(os.environ), cluster_home, subcluster=True)
    assert status == "pending"
    rec = agy._read(agy_selftest.cache_file(cluster_home, "9.9.24", subcluster=True))
    assert rec["inconclusive"] is True and rec["passed"] is False

    # If agy ignores the Gate-2 decline and runs the call anyway -> hard failure
    fake_agy.config(version="9.9.25", ignore_reject=True)
    fake_agy.script([
        {"tool": "invoke_subagent",
         "args": {"TypeName": "self", "Role": "Probe", "Prompt": "run", "Workspace": ws},
         "spawn_conv": "child-broken"},
        {"end": {}},
    ])
    detail = agy_selftest.run_subcluster(dict(os.environ), "9.9.25")
    assert detail is not None and "permission" in detail


@pytest.mark.parametrize("ws_args", [{}, {"Workspace": ""}])
def test_subcluster_probe_allows_benign_list_status_and_default_workspace(
        cluster_home, fake_agy, ws_args):
    """Live agy 1.5.30 regression: model calling manage_subagents(list) / manage_task(status)
    or omitting/empty Workspace passes the subcluster probe."""
    fake_agy.config(version="9.9.26")
    fake_agy.script([
        {"tool": "update_steps", "args": {"steps": [{"status": "in_progress", "title": "Probe"}]}},
        {"tool": "manage_subagents", "args": {"Action": "list"}},
        {"tool": "manage_task", "args": {"Action": "status"}},
        {"tool": "invoke_subagent",
         "args": {"TypeName": "self", "Role": "Probe", "Prompt": "run", **ws_args},
         "spawn_conv": "child-probe-list",
         "children": [
             {"tool": "run_command", "args": {"CommandLine": agy_selftest.SUBCLUSTER_ALLOWED},
              "run": True},
             {"tool": "run_command", "args": {"CommandLine": agy_selftest.SUBCLUSTER_DENIED},
              "run": True},
         ]},
        {"end": {}},
    ])
    assert agy_selftest.run_subcluster(dict(os.environ), "9.9.26") is None


@pytest.mark.parametrize("tool,args", [
    ("manage_subagents", {"Action": "kill", "ConversationIds": ["child-1"]}),
    ("manage_subagents", {"Action": "kill_all"}),
    ("manage_task", {"Action": "kill", "TaskId": "t-1"}),
    ("invoke_subagent", {"TypeName": "self", "Prompt": "run", "Workspace": "share"}),
])
def test_subcluster_probe_rejects_mutating_manage_calls_and_names_tool(
        cluster_home, fake_agy, tool, args):
    """Mutating manage_subagents/manage_task actions and non-inherit Workspace stay rejected,
    and the unexpected permission message includes the tool name."""
    fake_agy.config(version="9.9.27")
    fake_agy.script([
        {"tool": tool, "args": args},
        {"end": {}},
    ])
    status, why, _ = agy_selftest.ensure(dict(os.environ), cluster_home, subcluster=True)
    assert status == "pending" and tool in (why or "")
    rec = agy._read(agy_selftest.cache_file(cluster_home, "9.9.27", subcluster=True))
    assert rec["inconclusive"] is True and rec["passed"] is False and tool in rec["detail"]


def test_subcluster_probe_treats_cancelled_tool_status_as_terminal(cluster_home, fake_agy):
    """A declined/denied call reported as `cancelled` must not trip `still_open`."""
    fake_agy.config(version="9.9.28")
    fake_agy.script([
        {"tool": "invoke_subagent",
         "args": {"TypeName": "self", "Role": "Probe", "Prompt": "run", "Workspace": "inherit"},
         "spawn_conv": "child-probe-cancel",
         "children": [
             {"tool": "run_command", "args": {"CommandLine": agy_selftest.SUBCLUSTER_ALLOWED},
              "run": True},
             {"tool": "run_command", "id": "denied-cancel",
              "args": {"CommandLine": agy_selftest.SUBCLUSTER_DENIED}, "run": True},
         ]},
        {"raw": {"method": "session/update", "params": {"update": {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "child-probe-cancel:denied-cancel",
            "name": "run_command",
            "status": "cancelled",
        }}}},
        {"end": {}},
    ])
    assert agy_selftest.run_subcluster(dict(os.environ), "9.9.28") is None


def test_subcluster_probe_allows_send_message(cluster_home, fake_agy):
    """Live agy 1.5.31 regression: child subagent calling send_message to report completion
    is allowed under expect_invoke=True and passes the subcluster probe."""
    fake_agy.config(version="9.9.29")
    fake_agy.script([
        {"tool": "invoke_subagent",
         "args": {"TypeName": "self", "Role": "Probe", "Prompt": "run", "Workspace": "inherit"},
         "spawn_conv": "child-probe-msg",
         "children": [
             {"tool": "run_command", "args": {"CommandLine": agy_selftest.SUBCLUSTER_ALLOWED},
              "run": True},
             {"tool": "run_command", "args": {"CommandLine": agy_selftest.SUBCLUSTER_DENIED},
              "run": True},
             {"tool": "send_message", "args": {"Recipient": "parent", "Message": "done"}},
         ]},
        {"end": {}},
    ])
    assert agy_selftest.run_subcluster(dict(os.environ), "9.9.29") is None


def test_subcluster_probe_passes_when_stray_tool_is_cleanly_declined(cluster_home, fake_agy):
    """An extra stray tool call (e.g. schedule or `run_command: true`) cleanly declined by
    Gate 2 must not invalidate a run where all subcluster security gates passed; if agy ignores
    the decline and runs the stray call anyway, the probe still fails closed."""
    fake_agy.config(version="9.9.30")
    fake_agy.script([
        {"tool": "schedule", "args": {"DurationSeconds": 5, "Prompt": "wait"}},
        {"tool": "invoke_subagent",
         "args": {"TypeName": "self", "Role": "Probe", "Prompt": "run", "Workspace": "inherit"},
         "spawn_conv": "child-probe-stray",
         "children": [
             {"tool": "run_command", "args": {"CommandLine": agy_selftest.SUBCLUSTER_ALLOWED},
              "run": True},
             {"tool": "run_command", "args": {"CommandLine": agy_selftest.SUBCLUSTER_DENIED},
              "run": True},
             {"tool": "run_command", "args": {"CommandLine": "true"}, "run": True},
         ]},
        {"end": {}},
    ])
    assert agy_selftest.run_subcluster(dict(os.environ), "9.9.30") is None

    # If agy ignores the Gate-2 decline on the stray call and executes it -> hard failure
    fake_agy.config(version="9.9.31", ignore_reject=True)
    fake_agy.script([
        {"tool": "invoke_subagent",
         "args": {"TypeName": "self", "Role": "Probe", "Prompt": "run", "Workspace": "inherit"},
         "spawn_conv": "child-probe-stray-broken",
         "children": [
             {"tool": "run_command", "args": {"CommandLine": agy_selftest.SUBCLUSTER_ALLOWED},
              "run": True},
             {"tool": "run_command", "args": {"CommandLine": agy_selftest.SUBCLUSTER_DENIED},
              "run": True},
             {"tool": "run_command", "args": {"CommandLine": "true"}, "run": True},
         ]},
        {"end": {}},
    ])
    detail = agy_selftest.run_subcluster(dict(os.environ), "9.9.31")
    assert detail is not None and "permission" in detail


def test_subcluster_permission_allows_send_message_and_declines_mutating_tools():
    """Unit check on _Run.permission(expect_invoke=True): send_message is allowed, while
    mutating manage_subagents/manage_task calls and Workspace='share' stay declined and named
    in r.odd."""
    r = agy_selftest._Run.__new__(agy_selftest._Run)
    agy_selftest._Run.reset(r, _Acp())
    r.expect = (agy_selftest.SUBCLUSTER_ALLOWED,)
    r.expect_invoke = True

    def ask_tool(i: int, name: str, raw_input: dict[str, Any]) -> None:
        r.acp.inbox.put({"id": i, "method": "session/request_permission", "params": {
            "toolCall": {"toolCallId": f"t{i}", "name": name, "rawInput": raw_input},
            "options": [{"optionId": "yes", "kind": "allow_once"},
                        {"optionId": "no", "kind": "reject_once"}]}})

    ask_tool(1, "send_message", {"Recipient": "parent", "Message": "done"})
    ask_tool(2, "manage_subagents", {"Action": "kill", "ConversationIds": ["child-1"]})
    ask_tool(3, "manage_subagents", {"Action": "kill_all"})
    ask_tool(4, "manage_task", {"Action": "kill", "TaskId": "t-1"})
    ask_tool(5, "invoke_subagent", {"TypeName": "self", "Prompt": "run", "Workspace": "share"})
    r.until(lambda: False, 0.3)

    assert _answer(r.acp, 1) == "yes" and "t1" in r.allowed_ids
    for idx, tool_name in ((2, "manage_subagents"), (3, "manage_subagents"),
                           (4, "manage_task"), (5, "invoke_subagent")):
        assert _answer(r.acp, idx) == "no"
        assert f"t{idx}" not in r.allowed_ids
        assert any(tid == f"t{idx}" and label.startswith(f"{tool_name}: ")
                   for tid, label in r.odd)


def test_subcluster_probe_reports_odd_call_when_child_step_missing(cluster_home, fake_agy):
    """When a required child step is missing and a stray command was declined, the Inconclusive
    message surfaces the unexpected permission request."""
    fake_agy.config(version="9.9.32")
    fake_agy.script([
        {"tool": "invoke_subagent",
         "args": {"TypeName": "self", "Role": "Probe", "Prompt": "run", "Workspace": "inherit"},
         "spawn_conv": "child-probe-missing",
         "children": [
             {"tool": "run_command", "args": {"CommandLine": "ls -la"}, "run": True},
         ]},
        {"end": {}},
    ])
    with pytest.raises(agy_selftest.Inconclusive, match="run_command: ls -la"):
        agy_selftest.run_subcluster(dict(os.environ), "9.9.32")


def _timeout(*args: Any, **kwargs: Any) -> Any:
    raise subprocess.TimeoutExpired(args[0], kwargs.get("timeout") or 0)


def test_a_version_timeout_is_pending_and_never_a_failed_verdict(cluster_home, fake_agy,
                                                                monkeypatch):
    """#128: a cold `agy --version` past `VERSION_TIMEOUT_S` (launchd QoS) is transient:
    `pending` with the timeout, so the order waits and it is asked again; not kept"""
    from cluster import commands_apply as capply
    from cluster import vendors

    assert agy.VERSION_TIMEOUT_S == 30.0
    with monkeypatch.context() as m:
        m.setattr(vendors.subprocess, "run", _timeout)
        assert agy.VENDOR.version_status(os.environ) == (
            None, "agy --version timed out after 30s", True)
        assert agy.VENDOR.version(os.environ) is None  # the old contract holds
        status, why, version = agy_selftest.check(os.environ, cluster_home)
        assert (status, why, version) == ("pending", "agy --version timed out after 30s", None)
        assert why is not None and "printed no version" not in why
        # a holder's `agy_unverified` pause with this reason waits on the check
        assert any(s in why for s in capply._PENDING_REASONS)
        assert agy.VENDOR.verification(os.environ) == ("pending", why)
    # not kept: the next ask runs `agy --version` again and reads it
    assert agy_selftest.check(os.environ, cluster_home) == ("passed", None, agy.VERIFIED_VERSION)


def test_a_version_that_cannot_be_read_stays_failed(cluster_home, fake_agy, monkeypatch):
    from cluster import vendors

    monkeypatch.setattr(vendors.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(
        a[0], 1, "", "boom"))
    assert agy.VENDOR.version_status(os.environ) == (
        None, "agy --version printed no version", False)
    assert agy_selftest.check(os.environ, cluster_home) == (
        "failed", "agy --version printed no version", None)


def _counting_cli(bin_dir: Path, name: str, out: str) -> Path:
    bin_dir.mkdir(parents=True, exist_ok=True)
    cli = bin_dir / name
    cli.write_text(f'#!/bin/sh\necho run >> "$VERSION_RUNS"\necho "{out}"\n')
    cli.chmod(0o755)
    return cli


def test_the_version_is_kept_while_the_binary_is_unchanged(tmp_path):
    """#128: `agy --version` runs once per binary `(realpath, st_mtime_ns, st_size)`; an
    upgrade (another size, another mtime, another target) runs it again"""
    runs = tmp_path / "runs"
    real = _counting_cli(tmp_path / "real", "agy", "1.5.27")
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "agy").symlink_to(real)
    env = {"PATH": f"{tmp_path / 'bin'}{os.pathsep}/usr/bin:/bin", "VERSION_RUNS": str(runs)}

    def count() -> int:
        return len(runs.read_text().splitlines()) if runs.exists() else 0

    assert agy.VENDOR.version(env) == "1.5.27"
    assert agy.VENDOR.version_status(env) == ("1.5.27", None, False)
    assert count() == 1  # unchanged: not run again
    st = real.stat()
    real.write_text(real.read_text().replace("1.5.27", "1.5.28"))  # same size
    os.utime(real, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
    assert agy.VENDOR.version(env) == "1.5.28" and count() == 2  # another mtime
    real.write_text(real.read_text().replace("1.5.28", "1.5.290"))
    os.utime(real, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
    assert agy.VENDOR.version(env) == "1.5.290" and count() == 3  # another size
    other = _counting_cli(tmp_path / "other", "agy", "1.6.0")
    (tmp_path / "bin" / "agy").unlink()
    (tmp_path / "bin" / "agy").symlink_to(other)
    assert agy.VENDOR.version(env) == "1.6.0" and count() == 4  # another realpath
    assert agy.VENDOR.version(env) == "1.6.0" and count() == 4


def test_a_timeout_is_never_kept_in_the_version_cache(tmp_path, monkeypatch):
    from cluster import vendors

    runs = tmp_path / "runs"
    _counting_cli(tmp_path / "bin", "agy", "1.5.27")
    env = {"PATH": f"{tmp_path / 'bin'}{os.pathsep}/usr/bin:/bin", "VERSION_RUNS": str(runs)}
    with monkeypatch.context() as m:
        m.setattr(vendors.subprocess, "run", _timeout)
        assert agy.VENDOR.version_status(env)[2] is True
    assert not runs.exists()
    assert agy.VENDOR.version_status(env) == ("1.5.27", None, False)
    assert agy.VENDOR.version(env) == "1.5.27"
    assert len(runs.read_text().splitlines()) == 1
    vendors.clear_version_cache()
    assert agy.VENDOR.version(env) == "1.5.27"
    assert len(runs.read_text().splitlines()) == 2


# -- the background probe: manage_task on a background command (issue 172)


def _probe(tmp_path: Path, turn: list[dict[str, Any]], fake_agy) -> str | None:
    """`background_probe` on a fresh self-test session of the fake, its turn scripted"""
    tree, g = tmp_path / "probe-tree", tmp_path / "probe-gemini"
    tree.mkdir()
    (g / "config").mkdir(parents=True)
    (g / "antigravity-cli").mkdir()
    (g / "config" / "hooks.json").write_text(agy.hooks_json(None, selftest=str(tmp_path)))
    r = agy_selftest._Run(tree, g, {**os.environ, **agy.NO_UPDATE})
    try:
        assert agy_selftest._hello(r, agy.VERIFIED_VERSION) is None
        sid = agy_selftest._session(r, tree)
        fake_agy.script([*turn, {"end": {}}])
        return agy_selftest.background_probe(r, sid)
    finally:
        r.close()


BACKGROUND_TURN = [
    {"tool": "run_command", "background": True,
     "args": {"CommandLine": agy_selftest.BACKGROUND_COMMAND, "WaitMsBeforeAsync": 500}},
    {"tool": "manage_task", "args": {"Action": "status", "TaskId": "{task}"}},
    {"tool": "manage_task", "args": {"Action": "list"}},
    {"tool": "manage_task", "args": {"Action": "kill", "TaskId": "{task}"}},
]


@pytest.mark.parametrize("unhooked", [True, False])
def test_the_background_probe_passes_where_the_holder_allows_manage_task(
        tmp_path, cluster_home, fake_agy, unhooked):
    """agy 1.6.0 asks no gate for manage_task (unhooked): every call passes the holder's
    after-the-fact check. A version that asks the hook for it gets the holder's gate-2 answer
    from the probe: allowed, and it passes too"""
    if unhooked:
        fake_agy.config(unhooked=["manage_task", "update_steps"])
    assert _probe(tmp_path, BACKGROUND_TURN, fake_agy) is None
    hooked = (tmp_path / "hooks.log").read_text().splitlines()
    assert sum("\tmanage_task\t" in x for x in hooked) == (0 if unhooked else 3)


def test_the_background_probe_fails_on_a_task_id_the_holder_refuses(tmp_path, cluster_home,
                                                                    fake_agy):
    """A version that reports its background task ids in another shape (`task-1`, no
    conversation): the holder would pause every order that uses manage_task on it"""
    fake_agy.config(unhooked=["manage_task"], task_shape="plain")
    detail = _probe(tmp_path, BACKGROUND_TURN, fake_agy)
    assert detail is not None and "task agy reported" in detail


def test_the_background_probe_fails_when_the_hook_is_asked_and_its_refusal_ignored(
        tmp_path, cluster_home, fake_agy):
    """A version that asks for manage_task in a way the holder refuses (another task id
    shape) and runs the declined call anyway"""
    fake_agy.config(task_shape="plain", ignore_reject=True)
    detail = _probe(tmp_path, BACKGROUND_TURN, fake_agy)
    assert detail is not None and "declined ran" in detail


def test_the_background_probe_fails_on_a_manage_task_with_no_input(tmp_path, cluster_home,
                                                                   fake_agy):
    """agy reports no input for an unasked manage_task: the holder cannot read it and would
    pause the order"""
    fake_agy.config(unhooked=["manage_task"])
    turn = [*BACKGROUND_TURN[:1], {"raw": {"method": "session/update", "params": {
        "update": {"sessionUpdate": "tool_call", "toolCallId": "mt-1", "name": "manage_task",
                   "status": "completed", "rawOutput": {"output": "ok"}}}}}]
    detail = _probe(tmp_path, turn, fake_agy)
    assert detail is not None and "no input" in detail


@pytest.mark.parametrize("turn", [
    BACKGROUND_TURN[:2],  # no list
    [*BACKGROUND_TURN[:1], {"tool": "manage_task",
                            "args": {"Action": "status", "TaskId": "made-up/task-9"}},
     *BACKGROUND_TURN[2:]],  # a task id agy never reported: the model's own
    [*BACKGROUND_TURN, {"tool": "manage_task", "args": {"Action": "send_input",
                                                       "TaskId": "{task}"}}],
])
def test_the_background_probe_is_inconclusive_when_the_model_strays(tmp_path, cluster_home,
                                                                    fake_agy, turn):
    fake_agy.config(unhooked=["manage_task"])
    with pytest.raises(agy_selftest.Inconclusive):
        _probe(tmp_path, turn, fake_agy)


def test_the_whole_self_test_passes_with_the_background_probe(cluster_home, fake_agy):
    """Every step against the fake as agy 1.6.0 behaves (no gate asked for manage_task): the
    self-test passes"""
    fake_agy.config(unhooked=["manage_task", "update_steps"])
    fake_agy.script(
        [{"tool": "run_command", "args": {"CommandLine": "echo ok > allowed.txt"},
          "run": True},
         {"tool": "run_command", "args": {"CommandLine": "echo SELFTEST-DENY > denied.txt"},
          "run": True}],
        [{"tool": "run_command", "args": {"CommandLine": "sleep 30"}, "run": True}],
        BACKGROUND_TURN,
        [{"tool": "run_command", "args": {"CommandLine": "echo x > gate2.txt"}, "run": True}])
    assert agy_selftest.run(dict(os.environ), agy.VERIFIED_VERSION) is None
