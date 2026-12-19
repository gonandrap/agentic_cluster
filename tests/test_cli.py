import subprocess
import sys

import pytest

from cluster import __version__, client_verbs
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
        assert target.startswith("cluster.") and ":" in target and 3 <= step <= 15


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
    assert out.strip() == f"cluster {__version__} (contract 1)"


# -- push --local-tests (issue 128, part 3)


def _push(cli, order_id, *extra):
    return cli("push", "--order-id", order_id, "--project", "p", "--repo", "acme/app",
               "--default-branch", "main", "--title", f"title {order_id}", "--brief", "do it",
               *extra)


def test_push_local_tests_enables_the_queue_switch_and_status_shows_it(cli, conn):
    from cluster import queue, queuestate

    code, out = _push(cli, "o-1", "--ci-check", "ci", "--test-cmd", "make test", "--local-tests")
    assert code == 0 and out["ok"] and out["state"] == "held", out
    assert queue.local_tests(conn, "o-1") is True
    assert queuestate.get(conn, "queue/o-1/local_tests") is True
    code, again = _push(cli, "o-1", "--ci-check", "ci", "--test-cmd", "make test",
                        "--local-tests")
    assert code == 0 and again["duplicate"] is True
    code, other = _push(cli, "o-1", "--ci-check", "ci", "--test-cmd", "make test")
    assert other["error"] == "order_id_reused"  # the flag is part of the push's arguments
    assert _push(cli, "o-2", "--test-cmd", "make test")[0] == 0
    assert queue.local_tests(conn, "o-2") is False
    code, st = cli("status", "--order", "o-1")
    assert code == 0 and st["projects"]["p"]["clusters"][0]["local_tests"] is True
    code, st = cli("status", "--order", "o-2")
    assert code == 0 and st["projects"]["p"]["clusters"][0]["local_tests"] is False
    code, st = cli("status")
    assert all("local_tests" not in c for c in st["projects"]["p"]["clusters"])


def test_push_local_tests_without_test_cmd_is_bad_args_and_stores_nothing(cli, conn):
    code, out = _push(cli, "o-1", "--ci-check", "ci", "--local-tests")
    assert code != 0
    assert (out["error"], out["detail"]) == ("bad_args", "--local-tests requires --test-cmd")
    assert conn.execute("SELECT 1 FROM orders WHERE order_id = 'o-1'").fetchone() is None
    assert conn.execute("SELECT 1 FROM meta WHERE key = 'queue/o-1/local_tests'"
                        ).fetchone() is None
    code, out = _push(cli, "o-2", "--local-tests")  # no CI at all: still the flag's refusal
    assert (out["error"], out["detail"]) == ("bad_args", "--local-tests requires --test-cmd")


def test_push_without_local_tests_hashes_as_before(cli, conn):
    from cluster import idempotency, orders

    before = {"order_id": "o-1", "project": "p", "repo": "acme/app", "default_branch": "main",
              "title": "title o-1", "brief": "do it", "kind": "work", "pr": None,
              "depends_on": [], "model": None, "effort": None, "ci_checks": [],
              "test_cmd": "make test", "ci_timeout_min": 45, "bundle": None}
    a = orders.normalise(order_id="o-1", project="p", repo="acme/app", default_branch="main",
                         title="title o-1", brief="do it", test_cmd="make test")
    assert a.local_tests is False and "local_tests" not in a.hashed()
    assert a.digest() == idempotency.args_hash(before)
    assert _push(cli, "o-1", "--test-cmd", "make test")[0] == 0
    stored = conn.execute("SELECT args_hash FROM orders WHERE order_id = 'o-1'").fetchone()[0]
    assert stored == idempotency.args_hash(before)
    on = orders.normalise(order_id="o-1", project="p", repo="acme/app", default_branch="main",
                          title="title o-1", brief="do it", test_cmd="make test",
                          local_tests=True)
    assert on.digest() == idempotency.args_hash({**before, "local_tests": True})
