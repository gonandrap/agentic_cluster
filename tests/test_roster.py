"""Roster reading (step 6: no `pid` key without a process; `state` is not liveness)"""

import json
import os
import subprocess

import pytest

from cluster import roster


def test_a_row_without_a_pid_key_is_not_alive_whatever_its_state():
    [row] = roster.parse(json.dumps([{"id": "abcd1234", "sessionId": "abcd1234-x",
                                      "name": "k-0000000a-lead-lead-1", "state": "working"}]))
    assert row.pid is None and not row.alive and row.state == "working"


def test_a_pid_key_counts_only_while_the_process_lives():
    p = subprocess.Popen(["sleep", "30"])
    try:
        live, = roster.parse(json.dumps([{"id": "a", "sessionId": "a-1", "pid": p.pid,
                                          "state": "done"}]))
        assert live.alive and live.pid == p.pid
    finally:
        p.kill()
        p.wait()
    dead, = roster.parse(json.dumps([{"id": "a", "sessionId": "a-1", "pid": p.pid}]))
    assert not dead.alive


def test_unknown_fields_are_kept_and_bad_items_skipped():
    rows = roster.parse(json.dumps([{"sessionId": "s-123456789", "detail": "x", "new": 1},
                                    {"id": "no-session-id"}, 3]))
    assert len(rows) == 1 and rows[0].short_id == "s-123456" and rows[0].raw["new"] == 1


def test_not_json_is_an_error():
    with pytest.raises(roster.RosterError):
        roster.parse("oops")


def test_read_keeps_the_clusters_background_sessions(tmp_path, fake_claude):
    plain = tmp_path / "plain"
    plain.mkdir()

    def bg(name):
        subprocess.run(["claude", "--bg", "-n", name, "--", "x"], cwd=plain, check=True,
                       capture_output=True)

    bg("k-0000000a-lead-lead-1")
    bg("someone-else")
    fake_claude.add_interactive(plain, "k-0000000a-lead-lead-9")
    other = next(r for r in fake_claude.rows() if r["name"] == "someone-else")
    names = sorted(r.name for r in roster.read())
    assert names == ["k-0000000a-lead-lead-1"]
    assert sorted(r.name for r in roster.read([other["sessionId"]])) == [
        "k-0000000a-lead-lead-1", "someone-else"]
    assert len(roster.by_name(roster.read(), "k-0000000a-lead-lead-1")) == 1


def test_a_missing_cli_is_an_error(monkeypatch):
    with pytest.raises(roster.RosterError):
        roster.list_all(env={**os.environ, "PATH": "/nonexistent"})
