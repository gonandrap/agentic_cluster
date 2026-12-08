"""Facts probed on the real `codex` (codex-cli 0.174.0, 2026-12-07; R1-R9 of the review round):
the hook payload shapes, apply_patch as a program, cumulative usage, the effort set, the
401 text, the AGENTS.md chain, `--strict-config`. Portable: no `/proc`, no `/home`"""

import os
import tomllib

import pytest

from cluster import sessions
from cluster.vendors import REFUSAL_TOOL, codex

V = codex.VENDOR
P = "*** Begin Patch\n*** Add File: a.txt\n+x\n*** End Patch"
HEREDOC = f"apply_patch <<'EOF'\n{P}\nEOF"
#: The exact `turn.failed` text of a run with no login (probed)
NO_AUTH = ("unexpected status 401 Unauthorized: Missing bearer or basic authentication in "
           "header, url: https://api.openai.com/v1/responses, cf-ray: a6693bbd6b2511db-LAX, "
           "request id: req_096ec57a086e4ba8bc9c782484390d8a")
#: The exact `turn.failed` text of an effort the API does not take (probed)
BAD_EFFORT = ('{\n  "type": "error",\n  "error": {\n    "type": "invalid_request_error",\n'
              '    "code": null,\n    "message": "[ReasoningEffortParam] [reasoning.effort] '
              "[invalid_enum_value] Invalid value: 'bogus'. Supported values are: 'none', "
              "'minimal', 'low', 'medium', 'high', 'xhigh', and 'max'.\",\n    \"param\": "
              'null\n  },\n  "status": 400\n}')


# -- R1: the real payload shapes


@pytest.mark.parametrize(("tool", "data", "want"), [
    ("Bash", {"command": "pwd; echo hello"}, [("Bash", {"command": "pwd; echo hello"})]),
    ("apply_patch", {"command": P}, [("Write", {"file_path": "a.txt"})]),
    ("view_image", {"path": "/w/dot.png"}, [("Read", {"file_path": "/w/dot.png"})]),
    ("Bash", {"command": HEREDOC}, [("Write", {"file_path": "a.txt"})]),
])
def test_the_real_payload_shapes_translate(tool, data, want):
    assert codex.translate(tool, data, pre=True) == want


# -- R4: apply_patch is a real program; every shell form but the plain one refuses


@pytest.mark.parametrize("command", [
    f"cd sub && {HEREDOC}",
    f"/bin/bash -c \"applypatch <<'EOF'\n{P}\nEOF\"",
    "sh -c 'apply_patch < p.diff'",
    "bash -lc \"cd x; applypatch < p\"",
    "/u/ch.hosts/clusters/k/s/codex-home/tmp/arg0-ab12/apply_patch p.diff",
    "\"$CODEX_HOME\"/tmp/arg0-x/applypatch p",
    f"  {HEREDOC.replace('*** Add', '   *** add')} ; ls",
])
def test_apply_patch_as_a_program_is_refused_in_every_shell_form(command):
    calls = codex.translate("Bash", {"command": command}, pre=True)
    assert calls[-1][0] == REFUSAL_TOOL and calls[-1][1]["rule"] == codex.APPLY_PATCH_RULE


# -- R7: usage is the thread's running total; reasoning and cache are inside


def test_turn_usage_is_the_difference_of_the_thread_totals():
    first = {"input_tokens": 26836, "cached_input_tokens": 17536,
             "cache_write_input_tokens": 0, "output_tokens": 74, "reasoning_output_tokens": 0}
    second = {"input_tokens": 35849, "cached_input_tokens": 26368,
              "cache_write_input_tokens": 0, "output_tokens": 79, "reasoning_output_tokens": 0}
    t1, t2 = codex.usage_totals(first), codex.usage_totals(second)
    assert t1 is not None and t2 is not None
    assert V.turn_usage(t1, None) == {"input_tokens": 9300, "cache_read_input_tokens": 17536,
                                      "cache_creation_input_tokens": 0, "output_tokens": 74}
    assert V.turn_usage(t2, t1) == {"input_tokens": 181, "cache_read_input_tokens": 8832,
                                    "cache_creation_input_tokens": 0, "output_tokens": 5}


def test_reasoning_is_not_added_to_the_output():
    usage = {"input_tokens": 100, "cached_input_tokens": 0, "output_tokens": 765,
             "reasoning_output_tokens": 182}
    assert codex.canonical_usage(usage)["output_tokens"] == 765  # type: ignore[index]


def test_totals_that_go_down_count_as_a_first_turn():
    big = {k: 100 for k in codex.USAGE_FIELDS}
    small = {k: 10 for k in codex.USAGE_FIELDS}
    assert codex.turn_delta(small, big) == small


# -- R8: the effort set, the configuration failure, no deprecated keys


def test_the_effort_set_is_the_apis():
    assert codex.EFFORTS == ("none", "minimal", "low", "medium", "high", "xhigh", "max")
    assert "multi_agent" not in codex.FEATURES


def test_an_invalid_effort_is_a_configuration_failure():
    e = V.classify(BAD_EFFORT, 1)
    assert isinstance(e, sessions.ConfigInvalid) and e.code == "config_invalid"


def test_no_login_is_an_auth_failure():
    assert isinstance(V.classify(NO_AUTH, 1), sessions.AuthFailed)
    reconnect = ("Reconnecting... 2/5 (unexpected status 401 Unauthorized: Missing bearer or "
                 "basic authentication in header, url: wss://api.openai.com/v1/responses)")
    assert isinstance(V.classify(reconnect, 1), sessions.AuthFailed)


def test_every_turn_runs_strict_and_with_the_hook_bypass():
    argv = codex.turn_argv("codex", "/w", "th")
    assert "--strict-config" in argv and "--dangerously-bypass-hook-trust" in argv
    assert argv.index("--strict-config") < argv.index("resume")


# -- R9: the tree's AGENTS.md chain goes into the developer instructions


def _tree(tmp_path):
    root = tmp_path / "repo"
    (root / "a" / "b").mkdir(parents=True)
    (root / ".git").mkdir()
    (root / "AGENTS.md").write_text("root rules\n")
    (root / "a" / "AGENTS.md").write_text("a rules\n")
    (root / "a" / "b" / "AGENTS.override.md").write_text("never read\n")
    return root


def test_the_agents_chain_runs_from_the_root_to_the_cwd(tmp_path):
    root = _tree(tmp_path)
    chain = codex.agents_chain(str(root / "a" / "b"))
    assert chain.startswith(codex.AGENTS_HEADER)
    assert chain.index("root rules") < chain.index("a rules")
    assert "never read" not in chain
    assert codex.developer_instructions("ROLE", str(root / "a")).startswith("ROLE\n\n---\n\n")
    assert codex.developer_instructions("ROLE", str(tmp_path)) == "ROLE"


def test_the_agents_chain_is_capped(tmp_path):
    root = _tree(tmp_path)
    (root / "AGENTS.md").write_text("x" * (codex.AGENTS_MAX_BYTES + 100))
    chain = codex.agents_chain(str(root / "a"))
    assert "[truncated]" in chain and "a rules" not in chain
    assert len(chain.encode()) < codex.AGENTS_MAX_BYTES + 200


def test_a_linked_agents_file_is_never_followed(tmp_path):
    root = _tree(tmp_path)
    secret = tmp_path / "secret.txt"
    secret.write_text("TOKEN-123")
    (root / "AGENTS.md").unlink()
    (root / "AGENTS.md").symlink_to(secret)
    (root / "a" / "AGENTS.md").unlink()
    os.symlink(secret, root / "a" / "AGENTS.md")
    assert "TOKEN-123" not in codex.agents_chain(str(root / "a"))


def test_the_chain_is_read_again_before_every_turn(tmp_path):
    root = _tree(tmp_path)
    home = tmp_path / "codex-home"
    name = str(home / "config.toml")
    first = f"model = \"m\"\ndeveloper_instructions = {codex.toml_string('ROLE')}\nx = 1\n"
    spec = {"codex_home": str(home), "developer_prompt": "ROLE", "cwd": str(root / "a")}
    files = V.turn_files(spec, {name: first})
    got = tomllib.loads(files[name])["developer_instructions"]
    assert got.startswith("ROLE") and "a rules" in got
    (root / "a" / "AGENTS.md").write_text("changed rules\n")
    again = tomllib.loads(V.turn_files(spec, files)[name])["developer_instructions"]
    assert "changed rules" in again and "a rules" not in again
