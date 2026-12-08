"""Vendors phase 1, black box (docs/vendors.md 2, 6): an independent tester's regression set.

Pins what a push without `--vendor` hashes to against the commit before vendors existed, the
refusals and their replay at the CLI and through order files, a version 1 store read through
the verbs, and the hook's fail-closed exits for every `--vendor` shape.
"""

import io
import json
import sqlite3
import sys

import pytest

from cluster import home, hook, orders, schema
from cluster.thin_client import orderfile

P = ("--project", "p", "--repo", "acme/app", "--default-branch", "main", "--title", "t",
     "--brief", "b", "--ci-check", "ci")


def push(cli, order_id, *extra):
    return cli("push", "--order-id", order_id, *P, *extra)


def rejected(conn):
    return [json.loads(r["payload"])["reason"] for r in conn.execute(
        "SELECT payload FROM events WHERE type = 'rejected' ORDER BY id")]


# -- args_hash: the values below were computed by the code of bcc234d (before vendors)


BASE_HASH_PLAIN = "4fb50be55c4444f59fa663c06e8d09fdad5ea5c9ec0736c1af546b8314b590ca"
BASE_HASH_FULL = "4862c21bcc078621aed4be26669cb7632bfb40a68902d4cb542755c6d73f9c0d"
BASE_HASH_CLI = "96eba6b17e44b6af229296cd880b2d123ada1d84f6eb2b7762182ffae28bb488"


def _plain(**extra):
    return orders.normalise(order_id="o-1", project="p", repo="acme/app", default_branch="main",
                            title="title o-1", brief="do it", ci_checks=["ci"], **extra)


def _full(**extra):
    return orders.normalise(order_id=" o-2 ", project="p", repo="acme/app",
                            default_branch="main", title=" T ", brief="x", kind="review", pr=7,
                            depends_on=["o-1", "o-0"], model="opus", effort="high",
                            ci_checks=["ci", "lint"], test_cmd="make t", ci_timeout_min=30,
                            bundle="b@1", **extra)


@pytest.mark.parametrize("vendor", [None, "claude", " claude "])
def test_hash_of_a_claude_push_is_the_pre_vendor_hash(vendor):
    assert _plain(vendor=vendor).digest() == BASE_HASH_PLAIN
    assert _full(vendor=vendor).digest() == BASE_HASH_FULL


def test_cli_push_stores_the_pre_vendor_hash_and_replays_with_or_without_the_flag(cli, conn):
    assert push(cli, "a")[0] == 0  # BASE_HASH_CLI is order `a` pushed with P by bcc234d
    row = conn.execute("SELECT args_hash, vendor FROM orders WHERE order_id = 'a'").fetchone()
    assert tuple(row) == (BASE_HASH_CLI, "claude")
    for extra in ((), ("--vendor", "claude")):
        code, out = push(cli, "a", *extra)
        assert (code, out["duplicate"]) == (0, True), extra
    assert push(cli, "o-2", "--vendor", "claude")[0] == 0
    code, out = push(cli, "o-2")
    assert (code, out["duplicate"]) == (0, True)


# -- refusals at push


@pytest.mark.parametrize("vendor", ["codex", "agy", "nope", "Claude", "cla ude", "x" * 5000,
                                    "claude;rm -rf /", "../claude"])
def test_a_vendor_not_enabled_is_unknown_vendor(cli, conn, vendor):
    code, out = push(cli, "o-v", "--vendor", vendor)
    assert (code, out["ok"], out["error"]) == (1, False, "unknown_vendor"), out
    assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0


def test_vendor_flag_without_a_value_is_bad_args(cli):
    code, out = cli("push", "--order-id", "o-1", *P, "--vendor")
    assert (code, out["error"]) == (2, "bad_args")


@pytest.mark.parametrize("effort", ["low", "medium", "high", "xhigh", "max"])
def test_every_claude_effort_is_taken(cli, conn, effort):
    assert push(cli, "o-1", "--effort", effort)[0] == 0
    assert conn.execute("SELECT effort FROM orders").fetchone()[0] == effort


@pytest.mark.parametrize(("bad", "error"), [(("--effort", "bogus"), "bad_effort"),
                                            (("--effort", "minimal"), "bad_effort"),
                                            (("--vendor", "nope"), "unknown_vendor")])
def test_a_rejection_replays_and_a_corrected_push_is_evaluated_afresh(cli, conn, bad, error):
    code, first = push(cli, "o-1", *bad)
    assert (code, first["error"]) == (1, error)
    code, again = push(cli, "o-1", *bad)
    assert (code, again["error"], again["duplicate"]) == (1, error, True)
    assert rejected(conn) == [error]  # the replay writes no new event
    code, fixed = push(cli, "o-1", "--effort", "high")
    assert (code, fixed["state"]) == (0, "held")
    assert "duplicate" not in fixed
    code, dup = push(cli, "o-1", "--effort", "high")
    assert (code, dup["duplicate"]) == (0, True)
    code, reused = push(cli, "o-1", *bad)  # the order exists now: other arguments are a reuse
    assert (code, reused["error"]) == (1, "order_id_reused")


# -- order files


def _order(tmp_path, suffix, **extra):
    body = {"kind": "feature", "project": "p", "repo": "acme/app", "default_branch": "main",
            "title": "t", "brief": "b", "order_id": "o-1", "ci_checks": ["ci"], **extra}
    path = tmp_path / f"order{suffix}"
    if suffix == ".json":
        path.write_text(json.dumps(body))
    else:
        lines = [f"{k} = {json.dumps(v)}" for k, v in body.items()]
        path.write_text("\n".join(lines) + "\n")
    return path


@pytest.mark.parametrize("suffix", [".toml", ".json"])
@pytest.mark.parametrize("value", [3, True, [], ["claude"], "", "  "])
def test_order_file_vendor_must_be_a_non_empty_string(tmp_path, suffix, value):
    with pytest.raises(orderfile.OrderFileError, match="vendor must be"):
        orderfile.load(_order(tmp_path, suffix, vendor=value))


def test_order_file_json_null_vendor_is_absent(tmp_path):
    assert orderfile.load(_order(tmp_path, ".json", vendor=None)).vendor is None


@pytest.mark.parametrize("suffix", [".toml", ".json"])
def test_client_push_of_an_order_file_carries_its_vendor(cli, conn, tmp_path, suffix):
    code, out = cli("client", "push", str(_order(tmp_path, suffix, vendor="nope")))
    assert (code, out["error"]) == (1, "unknown_vendor"), out
    code, out = cli("client", "push", str(_order(tmp_path, suffix, vendor="claude")))
    assert (code, out["state"]) == (0, "held"), out
    code, out = cli("client", "push", str(_order(tmp_path, suffix, vendor="claude")))
    assert (code, out["duplicate"]) == (0, True), out
    assert conn.execute("SELECT vendor FROM orders").fetchone()[0] == "claude"


# -- a version 1 store, read through the verbs


def test_a_version_1_store_reads_claude_through_status_and_doctor(cli, cluster_home, capsys):
    path = home.db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(path)
    for statement in schema.V1:
        c.execute(statement)
    c.execute("INSERT INTO meta (key, value) VALUES ('schema_version', '1')")
    c.execute("INSERT INTO orders (order_id, cluster_id, args_hash, project, repo, kind, title,"
              " brief, ci_timeout_min, default_branch, state, created_at, updated_at)"
              f" VALUES ('a', 'k-0000000a', '{BASE_HASH_CLI}', 'p', 'acme/app', 'work', 't',"
              " 'b', 45, 'main', 'held', 1, 1)")
    c.execute("INSERT INTO sessions (session_id, name, order_id, role, state, created_at)"
              " VALUES ('s-1', 'k-0000000a-lead', 'a', 'lead', 'stopped', 1)")
    c.commit()
    c.close()
    code, out = cli("status", "--order", "a")
    assert code == 0, out
    [cluster] = out["projects"]["p"]["clusters"]
    assert cluster["vendor"] == "claude"
    assert [s["vendor"] for s in cluster["sessions"]] == ["claude"]
    # an order pushed before the upgrade replays as a duplicate after it
    code, dup = push(cli, "a")
    assert (code, dup["duplicate"]) == (0, True), dup
    with sqlite3.connect(path) as c:
        assert c.execute("SELECT value FROM meta WHERE key = 'schema_version'"
                         ).fetchone()[0] == "2"
    capsys.readouterr()
    from cluster.cli import main

    assert main(["doctor"]) == 0
    report = capsys.readouterr().out
    assert "schema      2 (this cluster: 2)" in report
    assert "schema 2, this cluster" not in report and "indexes" in report


# -- the hook's fail-closed exits


def _hook(monkeypatch, argv, payload):
    monkeypatch.setattr(sys, "stdin", io.StringIO(payload))
    out, err = io.StringIO(), io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)
    return hook.main("hook", argv), err.getvalue()


EVENTS = {
    "PreToolUse": ('{"hook_event_name": "PreToolUse", "tool_name": "Bash", "session_id": "x",'
                   ' "tool_input": {"command": "ls"}}', 2),
    "PostToolUse": ('{"hook_event_name": "PostToolUse", "tool_name": "Bash", "session_id": "x",'
                    ' "tool_input": {"command": "ls"}}', 0),
    "Stop": ('{"hook_event_name": "Stop", "session_id": "x"}', 0),
    "StopFailure": ('{"hook_event_name": "StopFailure", "session_id": "x"}', 0),
    "unreadable": ("not json", 2),
}
BAD_VENDOR_ARGS = [["--vendor", "nope"], ["--vendor", "codex"], ["--vendor", "agy"],
                   ["--vendor", "Claude"], ["--vendor"], ["--vendor", "claude", "--vendor",
                                                          "claude"],
                   ["--vendor", ""], ["--vendor", " "]]


@pytest.mark.parametrize("event", list(EVENTS))
@pytest.mark.parametrize("bad", BAD_VENDOR_ARGS, ids=" ".join)
def test_hook_with_a_bad_vendor_fails_closed_only_for_a_pre_tool_use(monkeypatch, cluster_home,
                                                                     event, bad):
    payload, expected = EVENTS[event]
    code, err = _hook(monkeypatch, [*bad, "--home", str(cluster_home), "--session",
                                    "s-00000001", "--role", "worker"], payload)
    assert code == expected and "refused (vendor)" in err, err


@pytest.mark.parametrize("event", list(EVENTS))
def test_hook_vendor_claude_is_the_same_as_no_flag(monkeypatch, cluster_home, event):
    payload, _ = EVENTS[event]
    ident = ["--home", str(cluster_home), "--session", "s-00000001", "--role", "worker"]
    assert _hook(monkeypatch, ident, payload) == _hook(monkeypatch, ["--vendor", "claude",
                                                                     *ident], payload)
