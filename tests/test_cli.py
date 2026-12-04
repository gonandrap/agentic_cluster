import subprocess
import sys

import pytest

from cluster import client_verbs
from cluster.cli import HANDLERS, VERBS, handler_for, main


def test_version_names_the_contract(capsys):
    assert main(["--version"]) == 0
    assert "contract 1" in capsys.readouterr().out


def test_help_lists_every_verb_group(capsys):
    assert main(["--help"]) == 0
    out = capsys.readouterr().out
    for group in ("Client verbs", "Lead verbs", "Worker and reviewer verbs", "Host"):
        assert group in out
    for verb in VERBS:
        assert f"  {verb} " in out


def test_every_verb_has_a_handler_and_a_build_step():
    assert set(HANDLERS) == VERBS
    # `answer` is the client's and the lead's: step 10 routes it by the caller's verb record
    assert {v for v, (target, step) in HANDLERS.items() if step == 3} == (
        set(client_verbs.VERBS) - {"answer"})
    assert HANDLERS["answer"] == ("cluster.session_verbs:answer_verb", 10)
    for target, step in HANDLERS.values():
        assert target.startswith("cluster.") and ":" in target and 3 <= step <= 14


@pytest.mark.parametrize("verb", sorted(v for v in VERBS if handler_for(v) is None))
def test_verbs_of_steps_not_landed_are_stubs(verb, capsys):
    assert main([verb, "--json"]) == 1
    assert "not implemented (build step" in capsys.readouterr().err


def test_unknown_verb_is_refused(capsys):
    assert main(["merge"]) == 2
    assert "unknown verb" in capsys.readouterr().err


def test_module_entry_point():
    out = subprocess.run([sys.executable, "-m", "cluster", "--version"],
                         capture_output=True, text=True, check=True).stdout
    assert out.strip() == "cluster 0.1.0 (contract 1)"
