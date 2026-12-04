import subprocess
import sys

import pytest

from cluster import client_verbs
from cluster.cli import VERBS, main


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


@pytest.mark.parametrize("verb", sorted(VERBS - set(client_verbs.VERBS)))
def test_later_steps_verbs_are_stubs(verb, capsys):
    assert main([verb, "--json"]) == 1
    assert "not implemented" in capsys.readouterr().err


def test_unknown_verb_is_refused(capsys):
    assert main(["merge"]) == 2
    assert "unknown verb" in capsys.readouterr().err


def test_module_entry_point():
    out = subprocess.run([sys.executable, "-m", "cluster", "--version"],
                         capture_output=True, text=True, check=True).stdout
    assert out.strip() == "cluster 0.1.0 (contract 1)"
