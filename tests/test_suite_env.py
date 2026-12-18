"""The suite is hermetic against the environment of a cluster session that runs it

A worker of an order on this very repository runs `pytest` from a Bash call whose environment
carries `CLUSTER_SESSION`, `CLUSTER_ROLE` and `CLUSTER_BRANCH` (its settings file's `env`). Seen
on the first real run: about 60 tests failed with `no_verb_record`, the verbs under test acting
as that worker."""

import os

import homeguard
import pytest
from gitfix import scrub_git_config


def test_no_cluster_variable_but_the_test_home_reaches_a_test(cluster_home):
    own = ("CLUSTER_HOME", "CLUSTER_REGISTRY", "CLUSTER_REPO_SOURCE")
    leaked = sorted(v for v in os.environ if v.startswith("CLUSTER_") and v not in own)
    assert leaked == []
    assert os.environ["CLUSTER_HOME"] == str(cluster_home)
    # the suite's own source, a missing path beside the test home: no test reaches a network
    assert os.environ["CLUSTER_REPO_SOURCE"] == str(
        cluster_home.parent / "no-such-source" / "{repo}")


def _git_config_vars() -> list[str]:
    return sorted(v for v in os.environ if v in ("GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS")
                  or v.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_")))


def test_no_injected_git_config_reaches_a_test():
    """A suite run as an order's local test command (`queuestate.test_env()`) inherits
    `GIT_CONFIG_COUNT` and its keys and values, `origin`'s push URL pointing nowhere: the
    tests that push to their own local remotes would fail"""
    assert _git_config_vars() == []


def test_the_scrub_drops_every_injected_git_config_variable(monkeypatch):
    """What the autouse guard runs, fed the variables `queuestate.test_env()` injects"""
    injected = {"GIT_CONFIG_COUNT": "2", "GIT_CONFIG_KEY_0": "credential.helper",
                "GIT_CONFIG_VALUE_0": "", "GIT_CONFIG_KEY_1": "remote.origin.pushurl",
                "GIT_CONFIG_VALUE_1": "https://cluster-test-command-may-not-push.invalid/",
                "GIT_CONFIG_PARAMETERS": "'core.askPass='"}
    for k, v in injected.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    scrub_git_config(monkeypatch)
    assert _git_config_vars() == []
    assert os.environ["GIT_CONFIG_NOSYSTEM"] == "1"  # only the injected overrides go


@pytest.mark.parametrize("event, args", [
    ("open", (str(homeguard.REAL_CLUSTER_HOME / "cluster.db"), "w", 0)),
    ("open", (str(homeguard.REAL_CLUSTER_HOME / "x"), None, os.O_WRONLY | os.O_CREAT)),
    ("os.mkdir", (str(homeguard.REAL_CLUSTER_HOME / "clusters"), 0o777, None)),
    ("sqlite3.connect", (str(homeguard.REAL_CLUSTER_HOME / "cluster.db"),)),
])
def test_a_hard_coded_write_to_the_real_cluster_home_is_refused_and_recorded(event, args):
    """The audit hook's decision, fed the event directly: nothing is opened"""
    before = len(homeguard.REAL_HOME_WRITES)
    with pytest.raises(PermissionError):
        homeguard.audit(event, args)
    assert len(homeguard.REAL_HOME_WRITES) == before + 1
    del homeguard.REAL_HOME_WRITES[before:]  # this test's own probe, not a real write


def test_reads_and_other_paths_pass_the_audit_hook(tmp_path):
    homeguard.audit("open", (str(homeguard.REAL_CLUSTER_HOME / "cluster.db"), "r", 0))
    homeguard.audit("open", (str(tmp_path / "x"), "w", 0))
    homeguard.audit("os.mkdir", (str(homeguard.REAL_HOME / ".cluster-other"), 0o777, None))
    (tmp_path / "y").write_text("1")  # a real write through the installed hook
    assert homeguard.installed()
