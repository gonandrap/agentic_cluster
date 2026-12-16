"""Ids and branch names (design 3.1): no branch name contains the default branch name"""

import itertools
import re

import pytest

from cluster import ids


def _scripted(*values: str):
    it = iter(values)
    return lambda: next(it)


def test_id_shapes():
    for kind, prefix in ids.PREFIXES.items():
        assert re.fullmatch(prefix + r"[0-9a-f]{8}", ids.new_id(kind))


def test_experiment_and_judgement_prefixes():
    assert ids.PREFIXES["experiment"] == "exp-"
    assert ids.PREFIXES["judgement"] == "j-"
    assert re.fullmatch(r"exp-[0-9a-f]{8}", ids.new_id("experiment"))
    assert re.fullmatch(r"j-[0-9a-f]{8}", ids.new_id("judgement"))


def test_cluster_id_redraws_when_its_branch_contains_the_default_branch():
    draw = _scripted("00dead00", "0abc1234")
    assert ids.new_cluster_id(default_branch="dead", draw=draw) == "k-0abc1234"


def test_task_id_redraws_when_its_branch_contains_the_default_branch():
    draw = _scripted("cafe0000", "12345678")
    tid = ids.new_task_id("k-00000001", default_branch="cafe", draw=draw)
    assert tid == "t-12345678"
    assert "cafe" not in ids.task_branch("k-00000001", tid)


def test_redraw_spanning_prefix_and_random_part():
    # "k-a" spans the fixed prefix and the first random character
    draw = _scripted("a0000000", "b0000000")
    assert ids.new_cluster_id(default_branch="k-a", draw=draw) == "k-b0000000"


def test_redraw_skips_taken_ids():
    draw = _scripted("11111111", "22222222")
    assert ids.new_cluster_id(draw=draw, taken=lambda i: i == "k-11111111") == "k-22222222"


@pytest.mark.parametrize("default", ["cluster", "k-", "ster/k"])
def test_impossible_default_branch_is_refused(default):
    with pytest.raises(ValueError):
        ids.new_cluster_id(default_branch=default)


def test_no_id_free_after_max_draws_is_an_error():
    with pytest.raises(RuntimeError):
        ids.new_cluster_id(default_branch="0", draw=lambda: "00000000")


@pytest.mark.parametrize("default", ["main", "master", "trunk", "dev", "a", "ab", "1"])
def test_no_generated_branch_contains_the_default_branch(default):
    for _ in range(300):
        cid = ids.new_cluster_id(default_branch=default)
        assert default not in ids.cluster_branch(cid)
        tid = ids.new_task_id(cid, default_branch=default)
        assert default not in ids.task_branch(cid, tid)


def test_branches_never_contain_main_for_every_hex_pair():
    # exhaustive over the characters an id can hold: none spells "main"
    for a, b in itertools.product("0123456789abcdef", repeat=2):
        assert "main" not in ids.cluster_branch(f"k-{a}{b}000000")
