"""The suite is hermetic against the environment of a cluster session that runs it

A worker of an order on this very repository runs `pytest` from a Bash call whose environment
carries `CLUSTER_SESSION`, `CLUSTER_ROLE` and `CLUSTER_BRANCH` (its settings file's `env`). Seen
on the first real run: about 60 tests failed with `no_verb_record`, the verbs under test acting
as that worker."""

import os


def test_no_cluster_variable_but_the_test_home_reaches_a_test(cluster_home):
    leaked = sorted(v for v in os.environ if v.startswith("CLUSTER_") and v != "CLUSTER_HOME")
    assert leaked == []
    assert os.environ["CLUSTER_HOME"] == str(cluster_home)
