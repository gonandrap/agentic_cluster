"""The client-side project lead's usage attributed to orders (`thin_client.leadcost`), its view
in `status` and `report` (`leadview`), and the dollar estimate (`prices`)

Every transcript here is a small hand-written fixture; nothing under the real Claude config is
read, and no `claude` runs (`CLAUDE_CONFIG_DIR` is a scratch directory, conftest)."""

import fcntl
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import rows

from cluster import db, leadview, prices
from cluster.thin_client import config, leadcost
from cluster.thin_client.client import Client
from cluster.thin_client.judge import AskUser
from cluster.thin_client.notify import DefaultNotifier
from cluster.thin_client.state import StateFile
from cluster.thin_client.transport import GhCli, InProcessTransport

SID = "11111111-2222-3333-4444-555555555555"
SID2 = "66666666-7777-8888-9999-000000000000"
T0 = datetime(2026, 12, 1, 10, 0, tzinfo=UTC).timestamp()
MODEL = "claude-opus-5-5"


def _iso(t: float) -> str:
    return datetime.fromtimestamp(T0 + t, UTC).isoformat().replace("+00:00", "Z")


def prompt(text: str, t: float) -> str:
    return json.dumps({"type": "user", "timestamp": _iso(t),
                       "message": {"role": "user", "content": text}}) + "\n"


def result(text: str, t: float, extra: Any = None) -> str:
    obj: dict[str, Any] = {"type": "user", "timestamp": _iso(t), "message": {
        "role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu",
                                     "content": text}]}}
    if extra is not None:
        obj["toolUseResult"] = extra
    return json.dumps(obj) + "\n"


def call(mid: str, t: float, *, inp: int = 10, out: int = 5, read: int = 1000,
         w5: int = 100, w1: int = 0, model: str = MODEL, command: str | None = None,
         split: bool = True) -> str:
    usage: dict[str, Any] = {"input_tokens": inp, "output_tokens": out,
                             "cache_read_input_tokens": read,
                             "cache_creation_input_tokens": w5 + w1}
    if split:
        usage["cache_creation"] = {"ephemeral_5m_input_tokens": w5,
                                   "ephemeral_1h_input_tokens": w1}
    content: list[dict[str, Any]] = [{"type": "text", "text": "thinking about it"}]
    if command is not None:
        content = [{"type": "tool_use", "id": "tu", "name": "Bash",
                    "input": {"command": command}}]
    return json.dumps({"type": "assistant", "timestamp": _iso(t), "message": {
        "id": mid, "model": model, "role": "assistant", "content": content,
        "usage": usage}}) + "\n"


@pytest.fixture
def claude_home(tmp_path, monkeypatch) -> Path:
    root = tmp_path / "claude"
    (root / "projects").mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(root))
    return root


def transcript_for(root: Path, sid: str, cwd: str = "/work/proj") -> Path:
    d = root / "projects" / leadcost.project_dir_name(cwd)
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{sid}.jsonl"


def state_with(orders: dict[str, dict[str, Any]], seen: dict[str, list[tuple[str, str]]],
               name: str | None = "cluster-lead-p", cwd: str = "/work/proj"
               ) -> dict[str, Any]:
    """A client state knowing `orders` and sessions `seen` per order (named as project p's
    lead by default)"""
    data: dict[str, Any] = {"orders": {oid: dict(o) for oid, o in orders.items()}}
    lines = []
    for oid, sessions in seen.items():
        for sid, path in sessions:
            lines.append({"ts": T0, "verb": "status", "orders": [oid],
                          "project": orders[oid]["project"], "session_id": sid,
                          "transcript": path, "name": name, "cwd": cwd})
    return {**data, "_lines": lines}


def fold_lines(data: dict[str, Any], tmp_path: Path) -> None:
    spool = tmp_path / "spool.jsonl.1.fold"
    spool.write_text("".join(json.dumps(x) + "\n" for x in data.pop("_lines")))
    leadcost.fold(data, [spool])


def rd(data: dict[str, Any], now: float | None = None, **kw: Any) -> bool:
    """`leadcost.read` with one id store per state (as the loop keeps one)"""
    seen = data.setdefault("_seen", leadcost.Seen())
    return leadcost.read(data, NOW if now is None else now, seen=seen, **kw)


def old(path: Path, age: float = 3600) -> None:
    """Make the file look idle (its last line `age` seconds before 'now')"""
    os.utime(path, (NOW - age, NOW - age))


NOW = T0 + 10_000


def totals(bucket: dict[str, Any]) -> dict[str, Any]:
    return leadview.usage_of(bucket.get("by_model") or {})


ORDERS = {"o-1": {"project": "p", "cluster_id": "k-abc", "pr": None},
          "o-2": {"project": "p", "cluster_id": "k-def", "pr": 12}}


def standard(path: Path) -> None:
    path.write_text(
        prompt("let us plan a login feature", 0) + call("a1", 1, inp=7)
        + prompt("push the order o-1 now", 60)
        + call("a2", 61, inp=20, command="cluster client push order.toml")
        + result('{"ok": true, "order_id": "o-1"}', 62)
        + call("a3", 63, inp=30)
        + prompt("<task-notification>an event</task-notification>", 120)
        + call("a4", 121, inp=11, command="cluster status --order o-2 --json")
        + call("a4", 121, inp=11, command="cluster status --order o-2 --json")  # same id
        + result("cluster k-abc is running", 122)
        + call("a5", 123, inp=40)
        + prompt("check the PR #12 for me", 180) + call("a6", 181, inp=50))


# -- attribution ----------------------------------------------------------------------------


def test_turns_are_attributed_to_the_orders_they_name(tmp_path, claude_home):
    path = transcript_for(claude_home, SID)
    standard(path)
    data = state_with(ORDERS, {"o-1": [(SID, str(path))]})
    fold_lines(data, tmp_path)
    rd(data, settle_s=600)  # the last turn is open: the file is fresh
    os.utime(path, (NOW, NOW))
    lu = data["lead_usage"]
    o1, o2 = lu["orders"]["o-1"], lu["orders"]["o-2"]
    un = lu["unattributed"]["p"]
    # turn B (2 calls) goes to o-1; turn C (2 calls: a4 once) splits between o-1 and o-2
    assert totals(o1)["api_calls"] == 3 and totals(o2)["api_calls"] == 1
    assert totals(o1)["input"] == 20 + 30 + 6 + 20 and totals(o2)["input"] == 5 + 20
    assert totals(un)["api_calls"] == 1 and totals(un)["input"] == 7
    # the open turn (PR #12) is not counted yet: kept, its line not read again
    t = lu["transcripts"][str(path)]
    assert t["open"] is not None and t["offset"] == path.stat().st_size

    old(path)
    rd(data, settle_s=600)
    assert totals(lu["orders"]["o-2"])["api_calls"] == 2
    assert totals(lu["orders"]["o-2"])["input"] == 25 + 50
    # attributed + unattributed = every call of the transcript, each counted once
    every = sum(totals(b)["input"] for b in (*lu["orders"].values(), un))
    assert every == 7 + 20 + 30 + 11 + 40 + 50
    calls = sum(totals(b)["api_calls"] for b in (*lu["orders"].values(), un))
    assert calls == 6


def test_reading_again_never_counts_twice_and_appends_count_once(tmp_path, claude_home):
    path = transcript_for(claude_home, SID)
    standard(path)
    old(path)
    data = state_with(ORDERS, {"o-1": [(SID, str(path))]})
    fold_lines(data, tmp_path)
    rd(data)
    before = json.loads(json.dumps(data["lead_usage"]["orders"]))
    rd(data)
    rd(data, now=NOW + 5)
    assert data["lead_usage"]["orders"] == before
    with open(path, "a") as f:  # a new turn naming o-2, and a repeat line of a counted call
        f.write(call("a6", 181, inp=50) + prompt("o-2 again", 300) + call("a7", 301, inp=9))
    old(path)
    rd(data)
    o2 = totals(data["lead_usage"]["orders"]["o-2"])
    assert o2["api_calls"] == 3 and o2["input"] == 25 + 50 + 9


def test_a_turn_continued_after_being_counted_keeps_its_orders(tmp_path, claude_home):
    path = transcript_for(claude_home, SID)
    path.write_text(prompt("work on o-1", 0) + call("b1", 1))
    old(path)
    data = state_with(ORDERS, {"o-1": [(SID, str(path))]})
    fold_lines(data, tmp_path)
    rd(data)
    with open(path, "a") as f:  # the same turn goes on: a tool result, another call
        f.write(result("done", 2) + call("b2", 3))
    old(path)
    rd(data)
    assert totals(data["lead_usage"]["orders"]["o-1"])["api_calls"] == 2
    assert not data["lead_usage"]["unattributed"].get("p")


def test_a_subagent_lands_on_the_turn_that_spawned_it(tmp_path, claude_home):
    path = transcript_for(claude_home, SID)
    path.write_text(
        prompt("verify the final PR of o-2", 0)
        + call("c1", 1, command="spawn a reviewer")
        + result("review done", 500, extra={"agentId": "abc123def", "status": "completed"})
        + call("c2", 501)
        + prompt("unrelated chat", 600) + call("c3", 601))
    sub = path.with_suffix("") / "subagents" / "agent-abc123def.jsonl"
    sub.parent.mkdir(parents=True)
    sub.write_text(prompt("review PR 12 against its brief", 2)
                   + call("s1", 3, inp=100, out=300) + call("s2", 4, inp=200, out=400))
    other = sub.with_name("agent-zzz999zzz.jsonl")  # matched by time: inside the first turn
    other.write_text(prompt("look at the diff", 10) + call("s3", 11, inp=1))
    old(path)
    data = state_with(ORDERS, {"o-2": [(SID, str(path))]})
    fold_lines(data, tmp_path)
    rd(data)
    o2 = data["lead_usage"]["orders"]["o-2"]
    assert totals(o2)["api_calls"] == 2 + 3
    sub_u = leadview.usage_of(o2["subagent_by_model"])
    assert sub_u["api_calls"] == 3 and sub_u["input"] == 301 and sub_u["output"] == 705
    rd(data)  # read again: nothing twice
    assert totals(data["lead_usage"]["orders"]["o-2"])["api_calls"] == 5


def test_a_subagent_of_an_open_turn_waits_for_it(tmp_path, claude_home):
    path = transcript_for(claude_home, SID)
    path.write_text(prompt("verify o-1", 0) + call("d1", 1))
    sub = path.with_suffix("") / "subagents" / "agent-qqq111qqq.jsonl"
    sub.parent.mkdir(parents=True)
    sub.write_text(prompt("review", 2) + call("e1", 3))
    os.utime(path, (NOW, NOW))  # fresh: the turn is still open
    data = state_with(ORDERS, {"o-1": [(SID, str(path))]})
    fold_lines(data, tmp_path)
    rd(data)
    assert "o-1" not in data["lead_usage"]["orders"]
    assert data["lead_usage"]["transcripts"][str(path)]["subagents"][sub.name]["orders"] is None
    old(path)
    rd(data)
    assert totals(data["lead_usage"]["orders"]["o-1"])["api_calls"] == 2


def test_a_lead_restarted_under_a_new_session_id_counts_both(tmp_path, claude_home):
    first = transcript_for(claude_home, SID)
    first.write_text(prompt("push o-1", 0) + call("f1", 1, inp=3))
    second = transcript_for(claude_home, SID2)
    second.write_text(prompt("resume work on o-1", 100) + call("g1", 101, inp=4))
    old(first)
    old(second)
    data = state_with(ORDERS, {"o-1": [(SID, str(first)), (SID2, str(second))]})
    fold_lines(data, tmp_path)
    rd(data)
    o1 = data["lead_usage"]["orders"]["o-1"]
    assert totals(o1)["input"] == 7 and sorted(o1["sessions"]) == sorted([SID, SID2])
    assert sorted(data["lead_calls"]["orders"]["o-1"]["sessions"]) == sorted([SID, SID2])


def test_missing_and_rewritten_transcripts_do_not_fail(tmp_path, claude_home):
    path = transcript_for(claude_home, SID)
    gone = str(transcript_for(claude_home, SID2))
    path.write_text(prompt("o-1", 0) + call("h1", 1) + prompt("o-1 again", 50) + call("h2", 51))
    old(path)
    data = state_with(ORDERS, {"o-1": [(SID, str(path)), (SID2, gone)]})
    fold_lines(data, tmp_path)
    rd(data)
    assert data["lead_usage"]["transcripts"][gone]["missing"] is True
    assert totals(data["lead_usage"]["orders"]["o-1"])["api_calls"] == 2
    path.write_text(prompt("o-1", 0))  # rewritten shorter (compacted, rotated)
    rd(data)
    t = data["lead_usage"]["transcripts"][str(path)]
    assert t["resets"] == 1 and t["offset"] == path.stat().st_size
    assert totals(data["lead_usage"]["orders"]["o-1"])["api_calls"] == 2


def _gaps(data: dict[str, Any], oid: str, lo: float, hi: float) -> list[str]:
    """The lost-data gaps the report would put on `oid`, living `lo`..`hi`"""
    return leadview.lost_gaps(leadview.lost_data(data, "p"), oid, lo, hi)


def test_a_transcript_quiet_for_a_day_then_deleted_lost_nothing(tmp_path, claude_home):
    """Claude Code deletes old transcripts after its retention period (whole days): one seen
    read to its end and unmodified for `GONE_QUIET_S` is not missing data"""
    path = transcript_for(claude_home, SID)
    path.write_text(prompt("o-1", 0) + call("g1", 1) + prompt("bye", 50) + call("g2", 51))
    old(path, leadcost.GONE_QUIET_S + 60)
    data = state_with(ORDERS, {"o-1": [(SID, str(path))]})
    fold_lines(data, tmp_path)
    rd(data)
    t = data["lead_usage"]["transcripts"][str(path)]
    assert t["quiet"] is True
    path.unlink()
    rd(data, NOW + 100)
    assert t["missing"] is True and t["gone_at"] == NOW + 100 and "lost_periods" not in t
    assert leadview.lost_data(data, "p")["transcripts"] == []  # type: ignore[index]
    assert _gaps(data, "o-1", T0, NOW) == []
    rd(data, NOW + 200)  # found gone again: when it went is kept
    assert t["gone_at"] == NOW + 100


def test_lines_appended_after_the_last_read_then_deleted_are_possibly_lost(tmp_path,
                                                                           claude_home):
    """Read to its end is no proof: a turn naming o-1 appended after the read and deleted
    before the next one was never counted"""
    path = transcript_for(claude_home, SID)
    path.write_text(prompt("o-1", 0) + call("g1", 1))
    old(path)  # quiet for an hour: not the day it takes
    data = state_with(ORDERS, {"o-1": [(SID, str(path))]})
    fold_lines(data, tmp_path)
    rd(data)
    t = data["lead_usage"]["transcripts"][str(path)]
    assert t["offset"] == t["size"] and "quiet" not in t
    with open(path, "a") as fh:
        fh.write(prompt("o-1 again", 10_010) + call("g2", 10_011))
    os.utime(path, (NOW + 10, NOW + 10))
    path.unlink()
    rd(data, NOW + 60)
    assert t["lost_periods"] == [{"from": NOW - 3600, "until": NOW + 60}]
    assert totals(data["lead_usage"]["orders"]["o-1"])["api_calls"] == 1  # g2 never counted
    assert _gaps(data, "o-1", NOW - 100, NOW + 30) == ["lead_transcript_missing"]
    # an order that ended (plus the tail and the skew margin) before that period: untouched
    assert _gaps(data, "o-1", T0, NOW - 3600 - 600 - 300 - 1) == []


def test_a_transcript_growing_when_deleted_lost_from_its_open_turn(tmp_path, claude_home):
    path = transcript_for(claude_home, SID)
    path.write_text(prompt("o-1", 0) + call("g1", 1) + prompt("o-1 again", 50)
                    + call("g2", 51) + '{"type": "user", "partial')  # no newline yet
    data = state_with(ORDERS, {"o-1": [(SID, str(path))]})
    fold_lines(data, tmp_path)
    rd(data, NOW, settle_s=10**9)  # the last turn stays open: g2 not counted yet
    path.unlink()
    rd(data, NOW + 100, settle_s=10**9)
    t = data["lead_usage"]["transcripts"][str(path)]
    assert t["lost_periods"] == [{"from": T0 + 50, "until": NOW + 100}]
    assert _gaps(data, "o-1", T0, T0 + 100) == ["lead_transcript_missing"]
    assert _gaps(data, "o-1", NOW + 1000, NOW + 2000) == []  # pushed after it went


def test_a_transcript_marked_missing_by_an_older_client_is_dated_now(tmp_path, claude_home):
    gone = str(transcript_for(claude_home, SID2))
    data = state_with(ORDERS, {"o-1": [(SID2, gone)]})
    fold_lines(data, tmp_path)
    rd(data)
    t = data["lead_usage"]["transcripts"][gone]
    for k in ("gone_at", "lost_periods", "size", "quiet"):  # as an older client left it
        t.pop(k, None)
    assert _gaps(data, "o-1", T0, T0 + 1) == ["lead_transcript_missing"]  # up to its read
    rd(data, NOW + 100)
    assert t["lost_periods"] == [{"from": None, "until": NOW + 100}]
    assert _gaps(data, "o-1", NOW + 1000, NOW + 2000) == []


def test_a_lead_subagent_file_lost_mid_read_is_a_gap_of_its_turns_orders(tmp_path,
                                                                         claude_home):
    path = transcript_for(claude_home, SID)
    path.write_text(prompt("verify the final PR of o-2", 0)
                    + call("c1", 1, command="spawn a reviewer")
                    + result("done", 500, extra={"agentId": "abc123def"})
                    + prompt("now o-1", 600) + call("c2", 601))
    sub = path.with_suffix("") / "subagents" / "agent-abc123def.jsonl"
    sub.parent.mkdir(parents=True)
    sub.write_text(prompt("review PR 12", 2) + call("s1", 3, inp=100))
    old(path)
    data = state_with(ORDERS, {"o-2": [(SID, str(path))], "o-1": [(SID, str(path))]})
    fold_lines(data, tmp_path)
    rd(data)
    cur = data["lead_usage"]["transcripts"][str(path)]["subagents"][sub.name]
    assert cur["orders"] == ["o-2"]
    with open(sub, "a") as fh:  # it goes on, and is deleted before the next read
        fh.write(call("s2", 4, inp=200))
    sub.unlink()
    rd(data, NOW + 60)
    assert cur["missing"] is True and cur["lost_periods"][0]["orders"] == ["o-2"]
    assert _gaps(data, "o-2", T0, NOW) == ["lead_subagents_lost"]
    assert _gaps(data, "o-1", T0, NOW) == []  # the spawning turn named only o-2


@pytest.mark.parametrize("seed", range(40))
def test_no_read_append_delete_sequence_leaves_an_unread_order_line_undetected(
        tmp_path, claude_home, seed):
    """Any sequence of appends (turns naming o-1 or none), reads, deletions and time passing:
    whenever a call of a turn naming o-1 was never counted, o-1 (alive throughout) gets
    `lead_transcript_missing`. The one sequence the quiet rule cannot see is excluded, as
    documented: a file seen read to its end and quiet for `GONE_QUIET_S`, appended to, then
    deleted before the next read (Claude Code's retention deletes only files idle that long)"""
    import random
    rnd = random.Random(seed)
    path = transcript_for(claude_home, SID)
    data = state_with(ORDERS, {"o-1": [(SID, str(path))]})
    fold_lines(data, tmp_path)
    now, written, n = NOW, 0, 0
    appended_since_quiet = False
    for _ in range(30):
        op = rnd.choice(["append", "append", "poll", "poll", "delete", "wait"])
        t = data.get("lead_usage", {}).get("transcripts", {}).get(str(path), {})
        if op == "append":
            n += 1
            named = rnd.random() < 0.6
            with open(path, "a") as fh:
                fh.write(prompt("work on o-1" if named else "chat", now - T0)
                         + call(f"m{seed}-{n}", now - T0 + 1, inp=1))
            os.utime(path, (now, now))
            written += named
            appended_since_quiet = bool(t.get("quiet"))
        elif op == "poll":
            rd(data, now, settle_s=rnd.choice([0, 10**9]))
            appended_since_quiet = False
        elif op == "delete" and path.exists():
            if appended_since_quiet:
                continue  # the documented blind spot
            path.unlink()
        elif op == "wait":
            now += rnd.choice([5, 60, 3600, 2 * leadcost.GONE_QUIET_S])
    now += 1
    rd(data, now, settle_s=0)  # a last read settles what is still there
    counted = totals(data["lead_usage"]["orders"].get("o-1", {}))["api_calls"]
    assert counted <= written
    if counted < written:
        assert "lead_transcript_missing" in _gaps(data, "o-1", T0, now)


def test_the_property_sequences_do_lose_lines(tmp_path, claude_home):
    """The generator above reaches real losses (not a vacuous property): a fixed sequence"""
    path = transcript_for(claude_home, SID)
    data = state_with(ORDERS, {"o-1": [(SID, str(path))]})
    fold_lines(data, tmp_path)
    path.write_text(prompt("work on o-1", 0) + call("q1", 1, inp=1))
    os.utime(path, (NOW, NOW))
    path.unlink()
    rd(data, NOW + 60, settle_s=0)
    assert data["lead_usage"]["orders"].get("o-1") is None
    assert _gaps(data, "o-1", T0, NOW + 60) == ["lead_transcript_missing"]


def test_a_turn_naming_no_order_of_several_projects_is_split_between_them(tmp_path,
                                                                           claude_home):
    path = transcript_for(claude_home, SID)
    path.write_text(prompt("good morning", 0) + call("i1", 1, inp=11))
    old(path)
    orders = {"o-1": {"project": "p"}, "x-1": {"project": "q"}}
    data = state_with(orders, {"o-1": [(SID, str(path))], "x-1": [(SID, str(path))]},
                      name=None, cwd="/work/proj/sub")
    fold_lines(data, tmp_path)
    rd(data, checkouts={"p": "/work/proj", "q": "/work/proj"})
    un = data["lead_usage"]["unattributed"]
    assert totals(un["p"])["input"] + totals(un["q"])["input"] == 11
    assert totals(un["p"])["api_calls"] == 0.5


# -- who is calling -------------------------------------------------------------------------


def test_the_caller_is_found_from_the_session_env(claude_home, tmp_path):
    path = transcript_for(claude_home, SID, "/work/proj")
    path.write_text("")
    env = {"CLAUDE_CODE_SESSION_ID": SID, "CLAUDE_CONFIG_DIR": str(claude_home)}
    who = leadcost.caller(env, proc=tmp_path / "noproc", cwd="/work/proj/sub")
    assert who == {"session_id": SID, "transcript": str(path), "name": None,
                   "cwd": "/work/proj/sub"}
    # elsewhere: the unique `projects/*/<id>.jsonl`
    elsewhere = leadcost.caller(env, proc=tmp_path / "noproc", cwd="/else")
    assert elsewhere is not None and elsewhere["transcript"] == str(path)
    for marker in ("CLUSTER_SESSION", "CLUSTER_ROLE", "CLUSTER_CLIENT_LOOP"):
        assert leadcost.caller({**env, marker: "1"}, proc=tmp_path / "noproc") is None


def test_the_caller_is_found_through_the_parent_processes(claude_home, tmp_path):
    proc = tmp_path / "proc"
    for pid, ppid in ((300, 200), (200, 100), (100, 1)):
        (proc / str(pid)).mkdir(parents=True)
        (proc / str(pid) / "stat").write_text(f"{pid} (weird name) S {ppid} 0 0\n")
    (claude_home / "sessions").mkdir()
    (claude_home / "sessions" / "100.json").write_text(json.dumps(
        {"pid": 100, "sessionId": SID, "cwd": "/work/proj", "name": "cluster-lead-p"}))
    path = transcript_for(claude_home, SID, "/work/proj")
    path.write_text("")
    env = {"CLAUDE_CONFIG_DIR": str(claude_home)}
    who = leadcost.caller(env, proc=proc, pid=300, cwd="/tmp")
    assert who == {"session_id": SID, "transcript": str(path), "name": "cluster-lead-p",
                   "cwd": "/work/proj"}


def test_a_shell_outside_claude_records_nothing(cluster_home, claude_home, tmp_path, cli):
    rows_conn = db.connect()
    rows.order(rows_conn, "o-1", state="running")
    rows_conn.close()
    assert leadcost.note("status", ["o-1"], "p", env={}, proc=tmp_path / "noproc") is None
    code, out = cli("status", "--order", "o-1")
    assert code == 0 and out["ok"]
    assert not (cluster_home / "client" / leadcost.SPOOL).exists()


def test_a_claude_session_calling_a_verb_is_recorded_and_read(cluster_home, claude_home,
                                                              monkeypatch, cli):
    conn = db.connect()
    rows.order(conn, "o-1", state="running", cluster_id="k-abc")
    rows.session(conn, "s-lead", "working", role="lead")
    path = transcript_for(claude_home, SID, os.getcwd())
    path.write_text(prompt("how is o-1 doing", 0)
                    + call("j1", 1, inp=10, out=10, read=1000, w5=100, w1=50,
                           command="cluster status --order o-1")
                    + result("running", 2) + call("j2", 3, inp=10, out=10, read=1000,
                                                  w5=0, w1=0)
                    + prompt("nothing in particular", 100)
                    + call("j3", 101, inp=1, out=1, read=0, w5=0, w1=0))
    old(path)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", SID)
    code, out = cli("status", "--order", "o-1")
    assert code == 0
    assert out["projects"]["p"]["clusters"][0]["client_lead"] is None  # not read yet
    spool = cluster_home / "client" / leadcost.SPOOL
    line = json.loads(spool.read_text().splitlines()[0])
    assert (line["session_id"], line["orders"], line["transcript"]) == (SID, ["o-1"], str(path))

    state = StateFile(cluster_home / "client")
    with state.transaction() as data:
        data["orders"]["o-1"] = {"project": "p", "cluster_id": "k-abc", "pr": None}
    cfg = config.Config(lead_checkouts={"p": os.getcwd()})  # the caller's cwd: the lead
    client = Client(cfg, InProcessTransport(), GhCli(), DefaultNotifier(None),
                    AskUser(), state, clock=lambda: NOW)
    client.read_lead_usage()
    assert not spool.exists()

    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
    code, out = cli("report", "--order", "o-1")
    assert code == 0
    lead = out["client_lead"]
    assert lead["usage"]["api_calls"] == 2 and lead["usage"]["input"] == 20
    assert lead["usage"]["cache_write_5m"] == 100 and lead["usage"]["cache_write_1h"] == 50
    assert [s["session_id"] for s in lead["sessions"]] == [SID]
    # list prices of claude-opus-5-5: $4 in, $20 out, $0.20 read, $5 / $8 write (per MTok)
    want = (20 * 4 + 20 * 20 + 2000 * 0.2 + 100 * 5 + 50 * 8) / 1e6
    assert lead["estimated_usd"] == pytest.approx(want, abs=1e-4)
    t = out["totals"]
    assert t["usage_total"]["api_calls"] == 0  # the old total keeps its meaning
    assert t["usage_total_with_client"]["api_calls"] == 2
    proj = out["client_lead_project"]
    assert proj["attributed"]["api_calls"] == 2 and proj["unattributed"]["api_calls"] == 1
    assert proj["total"]["input"] == proj["attributed"]["input"] + proj["unattributed"]["input"]
    code, st = cli("status", "--order", "o-1")
    cl = st["projects"]["p"]["clusters"][0]
    assert cl["client_lead"]["usage"]["api_calls"] == 2
    assert cl["totals"]["usage_total_with_client"]["api_calls"] == 2
    assert st["projects"]["p"]["client_lead"]["total"]["api_calls"] == 3


def test_the_report_prints_the_client_lead_line_and_footer(cluster_home, capsys):
    from cluster.cli import main

    conn = db.connect()
    rows.order(conn, "o-1", state="running")
    conn.close()
    main(["report", "--order", "o-1"])
    assert "client lead: not measured" in capsys.readouterr().out
    state = StateFile(cluster_home / "client")
    with state.transaction() as data:
        data["lead_usage"] = {"read_at": NOW, "orders": {"o-1": {"project": "p", "by_model": {
            MODEL: {"input": 1, "output": 2, "cache_read": 3, "cache_write": 0,
                    "cache_write_5m": 0, "cache_write_1h": 0, "cache_write_unsplit": 0,
                    "api_units": leadcost.API_UNIT * 3 // 2}}, "sessions": [SID]}},
            "unattributed": {"p": {"by_model": {"mystery-model": {
                "input": 5, "output": 0, "cache_read": 0, "cache_write": 0,
                "api_units": leadcost.API_UNIT}}}}, "transcripts": {}}
    main(["report", "--order", "o-1"])
    text = capsys.readouterr().out
    # a call split between orders is kept exactly in the JSON; the text shows a whole count
    assert "client lead: ~2 calls" in text
    assert "project lead (all orders): attributed ~2 calls" in text
    assert "unattributed 1 calls ~-" in text  # an unknown model is never priced


def test_the_report_text_never_prints_a_fraction_of_a_call(cluster_home, capsys):
    """A call of a session seen for three projects is split between them (1/3 each): the
    JSON keeps 62.6667 exactly, the text shows ~63 calls, not "62.6667 calls" (#54 review)"""
    from cluster.cli import main

    conn = db.connect()
    rows.order(conn, "o-1", state="running")
    conn.close()
    zero = {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0, "cache_write_5m": 0,
            "cache_write_1h": 0, "cache_write_unsplit": 0}
    state = StateFile(cluster_home / "client")
    with state.transaction() as data:
        data["lead_usage"] = {"read_at": NOW, "orders": {"o-1": {"project": "p", "by_model": {
            MODEL: {**zero, "api_units": 0}}, "sessions": [SID]}},
            "ignored": {"p": {"by_model": {MODEL: {
                **zero, "api_units": leadcost.API_UNIT * 188 // 3}}}},
            "transcripts": {}}
    main(["report", "--order", "o-1", "--json"])
    out = json.loads(capsys.readouterr().out)
    assert out["client_lead_project"]["ignored"]["api_calls"] == 62.6667
    main(["report", "--order", "o-1"])
    text = capsys.readouterr().out
    assert "other sessions naming no order (ignored) ~63 calls" in text
    assert "62.6667" not in text


@pytest.mark.parametrize(("v", "shown"), [
    (None, "-"), (0, "0"), (3, "3"), (3.0, "3"), (1.5, "~2"), (2.5, "~3"), (62.6667, "~63"),
    (0.3333, "<1"), (1234, "1234")])
def test_a_call_count_is_shown_whole(v, shown):
    from cluster import report

    assert report.shown_calls(v) == shown


def test_client_loop_children_record_nothing(monkeypatch, cluster_home, claude_home):
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", SID)
    monkeypatch.setenv("CLUSTER_CLIENT_LOOP", "1")
    assert leadcost.note("status", ["o-1"], "p") is None
    monkeypatch.delenv("CLUSTER_CLIENT_LOOP")
    rec = leadcost.note("status", ["o-1"], "p")
    assert rec is not None and rec["session_id"] == SID
    assert leadcost.note("status", [], None) is None  # names nothing: nothing to attribute


# -- prices ---------------------------------------------------------------------------------


def test_prices_estimate_known_models_and_never_guess():
    table = prices.load()
    counts = {"input": 1_000_000, "output": 0, "cache_read": 0, "cache_write": 0,
              "cache_write_5m": 0, "cache_write_1h": 0, "cache_write_unsplit": 0}
    assert prices.estimate({MODEL: counts}, table) == 4.0
    assert prices.estimate({"claude-opus-4-6-20260101": counts}, table) == 5.0
    assert prices.estimate({"claude-sonnet-4-6[1m]": counts}, table) == 3.0
    assert prices.estimate({"claude-unknown-9": counts}, table) is None
    assert prices.unpriced({"claude-unknown-9": counts, MODEL: counts}, table) == [
        "claude-unknown-9"]
    unsplit = {**counts, "cache_write": 10, "cache_write_unsplit": 10}
    assert prices.estimate({MODEL: unsplit}, table) is None
    assert prices.estimate(None, table) is None
    assert table.describe()["as_of"] == "2026-11-03"


def test_a_prices_file_in_the_home_replaces_the_table(cluster_home):
    cluster_home.mkdir(parents=True, exist_ok=True)
    (cluster_home / "prices.toml").write_text(
        '[meta]\nas_of = "2030-01-01"\n[models.m]\ninput = 1.0\noutput = 2.0\n'
        'cache_read = 0.1\ncache_write_5m = 1.25\ncache_write_1h = 2.0\n')
    table = prices.load()
    assert table.price(MODEL) is None and table.price("m") is not None
    assert prices.estimate({"m": {"input": 2_000_000}}, table) == 2.0


def test_cluster_sessions_get_estimated_dollars_by_role(cluster_home, tmp_path, cli):
    from cluster import sessions

    conn = db.connect()
    rows.order(conn, "o-1", state="running")
    rows.session(conn, "s-w", "working", role="worker")
    rows.session(conn, "s-r", "working", role="reviewer")
    rows.session(conn, "s-old", "working", role="integrator")
    for sid, model in (("s-w", MODEL), ("s-r", "claude-unknown-9")):
        path = tmp_path / f"{sid}.jsonl"
        path.write_text(prompt("go", 0) + call("m1", 1, inp=1_000_000, out=0, read=0, w5=0,
                                                 model=model))
        with db.write(conn):
            conn.execute("UPDATE sessions SET transcript_path = ? WHERE session_id = ?",
                         (str(path), sid))
        sessions.record_usage(conn, sid)
    with db.write(conn):  # counted before `by_model` existed
        conn.execute("UPDATE sessions SET usage = ? WHERE session_id = 's-old'",
                     (json.dumps({"input": 1, "output": 0, "cache_read": 0,
                                  "cache_write": 0, "api_calls": 1}),))
    conn.close()
    code, out = cli("report", "--order", "o-1")
    assert code == 0
    usd = out["totals"]["estimated_usd"]
    assert usd == {"worker": 4.0, "reviewer": None, "integrator": None}
    assert out["totals"]["estimated_usd_total"] is None
    assert out["totals"]["usage_total"]["api_calls"] == 3


# -- review fixes: each test failed on the first version of this PR --------------------------


def test_a_fork_copying_earlier_messages_counts_them_once(tmp_path, claude_home):
    """A forked or resumed session writes a new file holding the earlier messages, ids and
    all: each call counts once across every transcript (and so does a subagent file found
    under both sessions)"""
    first = transcript_for(claude_home, SID)
    first.write_text(prompt("work on o-1", 0) + call("m1", 1, inp=100))
    fork = transcript_for(claude_home, SID2)
    fork.write_text(prompt("work on o-1", 0) + call("m1", 1, inp=100)
                    + prompt("go on with o-1", 50) + call("m2", 51, inp=7))
    for path in (first, fork):
        sub = path.with_suffix("") / "subagents" / "agent-abc123def.jsonl"
        sub.parent.mkdir(parents=True)
        sub.write_text(prompt("review", 2) + call("s1", 3, inp=1000))
        old(path)
    data = state_with(ORDERS, {"o-1": [(SID, str(first)), (SID2, str(fork))]})
    fold_lines(data, tmp_path)
    rd(data)
    o1 = totals(data["lead_usage"]["orders"]["o-1"])
    assert (o1["input"], o1["api_calls"]) == (100 + 7 + 1000, 3)


def test_counted_ids_survive_the_loop_and_their_bound_under_counts(tmp_path):
    store = tmp_path / "seen.bin"
    a = leadcost.Seen(store)
    assert [a.take("m1"), a.take("m1"), a.take("m2")] == ["new", "seen", "new"]
    assert a.flush() == 16
    b = leadcost.Seen(store)
    b.sync(16)
    assert b.take("m1") == "seen" and b.take("m3") == "new"
    assert b.flush() == 24
    b.sync(16)  # the state never covered m3: cut, so a later read counts it
    assert b.take("m3") == "new" and store.stat().st_size == 16
    full = leadcost.Seen(limit=1)
    assert [full.take("x"), full.take("y"), full.take("x")] == ["new", "full", "seen"]


def test_past_the_id_bound_calls_are_not_counted(tmp_path, claude_home):
    path = transcript_for(claude_home, SID)
    path.write_text(prompt("o-1", 0) + call("n1", 1, inp=5) + call("n2", 2, inp=6))
    old(path)
    data = state_with(ORDERS, {"o-1": [(SID, str(path))]})
    fold_lines(data, tmp_path)
    data["_seen"] = leadcost.Seen(limit=1)
    rd(data)
    assert totals(data["lead_usage"]["orders"]["o-1"])["input"] == 5
    assert totals(data["lead_usage"]["uncounted"]["p"])["input"] == 6
    # whose they could have been: the orders their turn named
    assert data["lead_usage"]["uncounted"]["p"]["named"] == ["o-1"]
    assert "named_unknown_until" not in data["lead_usage"]["uncounted"]["p"]


def test_uncounted_calls_of_a_turn_naming_no_order_name_none(tmp_path, claude_home):
    path = transcript_for(claude_home, SID)
    path.write_text(prompt("o-1", 0) + call("n1", 1, inp=5) + prompt("just chatting", 10)
                    + call("n2", 11, inp=6))
    old(path)
    data = state_with(ORDERS, {"o-1": [(SID, str(path))]})
    fold_lines(data, tmp_path)
    data["_seen"] = leadcost.Seen(limit=1)
    rd(data)
    rec = data["lead_usage"]["uncounted"]["p"]
    assert totals(rec)["input"] == 6 and rec["named"] == []


REPO_ORDERS = {"o-1": {"project": "p", "cluster_id": "k-abc", "pr": None, "repo": "acme/shop"},
               "o-2": {"project": "p", "cluster_id": "k-def", "pr": 12, "repo": "acme/shop"}}


@pytest.mark.parametrize(("text", "orders"), [
    ("https://github.com/other/repo/pull/12", []),
    ("issue #12 in other repo", []),
    ("color #12abcd", []),
    ("see #12", []),
    ("PR #12 of other/repo#3", []),
    ("review PR #12 please", ["o-2"]),
    ("gh pr view 12 --json state", ["o-2"]),
    ("https://github.com/acme/shop/pull/12/files", ["o-2"]),
    ("https://github.com/acme/shop/pull/123", []),
    ("version o-1.5 of the plan", []),
    ("o-10 and o-1_x and xo-1", []),
    ("done with o-1.", ["o-1"]),
    ("cluster k-abc, merged", ["o-1"]),
])
def test_an_order_is_named_only_by_its_own_words(text, orders):
    data = {"orders": REPO_ORDERS}
    assert leadcost.mentions(text, leadcost.aliases(data, "p")) == orders


def test_a_pr_number_in_a_turn_naming_another_repo_is_not_the_orders(tmp_path, claude_home):
    path = transcript_for(claude_home, SID)
    path.write_text(prompt("review PR #12", 0)
                    + call("p1", 1, command="gh pr view 12 --repo other/tool")
                    + result("an unrelated PR", 2) + call("p2", 3))
    old(path)
    data = state_with(REPO_ORDERS, {"o-1": [(SID, str(path))]})
    fold_lines(data, tmp_path)
    rd(data)
    assert "o-2" not in data["lead_usage"]["orders"]
    assert totals(data["lead_usage"]["unattributed"]["p"])["api_calls"] == 2


def test_a_line_longer_than_the_cap_is_skipped_never_stalls(tmp_path, claude_home,
                                                            monkeypatch):
    monkeypatch.setattr(leadcost, "MAX_LINE", 1000)
    monkeypatch.setattr(leadcost, "BLOCK", 256)
    path = transcript_for(claude_home, SID)
    path.write_text(prompt("o-1", 0) + call("l1", 1, inp=1)
                    + result("x" * 5000, 2) + call("l2", 3, inp=2)
                    + prompt("o-1 again", 10) + call("l3", 11, inp=4)
                    + '{"type": "user", "content": "' + "y" * 3000)  # no newline yet
    old(path)
    data = state_with(ORDERS, {"o-1": [(SID, str(path))]})
    fold_lines(data, tmp_path)
    rd(data)
    t = data["lead_usage"]["transcripts"][str(path)]
    assert t["offset"] == path.stat().st_size and t["skipping"] is True
    with open(path, "a") as f:
        f.write('"}\n' + prompt("o-1 once more", 20) + call("l4", 21, inp=8))
    old(path)
    rd(data)
    assert totals(data["lead_usage"]["orders"]["o-1"])["input"] == 1 + 2 + 4 + 8
    assert t["skipped_lines"] == 2 and t["skipping"] is False
    # when: both were met by the first read (nothing read before it: an unknown start), up to
    # the file's mtime then
    assert t["skipped_spans"] == [[None, NOW - 3600, 2]]


def test_the_read_runs_outside_the_state_lock_and_writes_only_on_change(
        cluster_home, claude_home, monkeypatch):
    path = transcript_for(claude_home, SID)
    path.write_text(prompt("o-1", 0) + call("q1", 1))
    old(path)
    state = StateFile(cluster_home / "client")
    with state.transaction() as data:
        data["orders"]["o-1"] = dict(ORDERS["o-1"])
    leadcost.note("status", ["o-1"], "p", base=cluster_home,
                  env={"CLAUDE_CODE_SESSION_ID": SID, "CLAUDE_CONFIG_DIR": str(claude_home)},
                  proc=cluster_home / "noproc")
    real = leadcost.read
    held = []

    def probe(*a: Any, **kw: Any) -> bool:
        with open(state.lock_path, "a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(lock, fcntl.LOCK_UN)
                held.append(False)
            except BlockingIOError:
                held.append(True)
        return real(*a, **kw)

    monkeypatch.setattr(leadcost, "read", probe)
    cfg = config.Config(lead_checkouts={"p": "/"})
    client = Client(cfg, InProcessTransport(), GhCli(), DefaultNotifier(None), AskUser(),
                    state, clock=lambda: NOW)
    client.read_lead_usage()
    assert held == [False]
    assert totals(state.peek()["lead_usage"]["orders"]["o-1"])["api_calls"] == 1
    ino = state.path.stat().st_ino
    client.next_lead_read = 0.0
    client.read_lead_usage()  # nothing new: state.json is not rewritten
    assert state.path.stat().st_ino == ino
    assert (state.dir / leadcost.SEEN_FILE).stat().st_size == 8


def test_a_tick_reads_within_its_budget_and_resumes(tmp_path, claude_home):
    a, b = transcript_for(claude_home, SID), transcript_for(claude_home, SID2)
    a.write_text(prompt("o-1", 0) + call("r1", 1))
    b.write_text(prompt("o-1", 0) + call("r2", 1))
    old(a)
    old(b)
    data = state_with(ORDERS, {"o-1": [(SID, str(a)), (SID2, str(b))]})
    fold_lines(data, tmp_path)
    budget = a.stat().st_size  # one file's worth per tick
    rd(data, budget_bytes=budget)
    assert totals(data["lead_usage"]["orders"]["o-1"])["api_calls"] == 1
    assert data["lead_usage"]["resume_at"] == str(b)
    rd(data, budget_bytes=budget)
    assert totals(data["lead_usage"]["orders"]["o-1"])["api_calls"] == 2


def test_a_file_replaced_in_place_by_a_longer_one_is_read_from_its_start(tmp_path,
                                                                        claude_home):
    path = transcript_for(claude_home, SID)
    path.write_text(prompt("work on o-1", 0) + call("x1", 1, inp=1))
    old(path)
    data = state_with(ORDERS, {"o-1": [(SID, str(path))]})
    fold_lines(data, tmp_path)
    rd(data)
    new = path.with_name("new.jsonl")
    new.write_text(prompt("now o-2 " + "z" * 2000, 100) + call("y1", 101, inp=5)
                   + call("y2", 102, inp=6) + prompt("o-1 again", 200) + call("x1", 1, inp=1))
    new.replace(path)
    old(path)
    rd(data)
    lu = data["lead_usage"]
    assert totals(lu["orders"]["o-2"])["input"] == 11
    assert totals(lu["orders"]["o-1"])["input"] == 1  # its copied call: not again
    assert lu["transcripts"][str(path)]["resets"] == 1


def test_a_call_split_three_ways_sums_back_exactly(tmp_path, claude_home):
    path = transcript_for(claude_home, SID)
    path.write_text(prompt("o-1, o-2 and o-3", 0) + call("e1", 1, inp=10, read=1000))
    old(path)
    orders = {**ORDERS, "o-3": {"project": "p"}}
    data = state_with(orders, {"o-1": [(SID, str(path))]})
    fold_lines(data, tmp_path)
    rd(data)
    lu = data["lead_usage"]
    units = sum(m["api_units"] for o in lu["orders"].values() for m in o["by_model"].values())
    assert units == leadcost.API_UNIT
    proj = leadview.project_block(data, "p", prices.load())
    assert proj is not None
    assert proj["attributed"]["api_calls"] == 1 and proj["total"]["api_calls"] == 1
    assert proj["total"]["input"] == 10 and proj["total"]["cache_read"] == 1000


def test_final_orders_and_idle_transcripts_keep_only_their_totals(tmp_path, claude_home):
    path = transcript_for(claude_home, SID)
    path.write_text(prompt("o-1", 0) + call("g1", 1, inp=3) + prompt("o-2", 5) + call("g2", 6))
    old(path)
    orders = {"o-1": {**ORDERS["o-1"], "state": "merged"},
              "o-2": {**ORDERS["o-2"], "state": "running"}}
    data = state_with(orders, {"o-1": [(SID, str(path))], "o-2": [(SID, str(path))]})
    fold_lines(data, tmp_path)
    rd(data)
    later = NOW + 40 * 86400
    rd(data, now=later, keep_days=30)
    lu = data["lead_usage"]
    o1, o2 = lu["orders"]["o-1"], lu["orders"]["o-2"]
    assert o1["pruned"] is True and "sessions" not in o1 and totals(o1)["input"] == 3
    assert "o-1" not in data["lead_calls"]["orders"]
    assert o2.get("pruned") is None and o2["sessions"] == [SID]  # still running
    t = lu["transcripts"][str(path)]
    assert t["pruned"] is True and t["turns"] == [] and t["offset"] == path.stat().st_size


def test_the_view_reads_the_units_the_client_writes():
    assert (leadview.API_UNIT, leadview.KEYS) == (leadcost.API_UNIT, leadcost.KEYS)


def test_the_lead_config_keys_are_validated():
    cfg = config.parse({"lead_checkouts": {"p": " ~/src/p "}, "lead_keep_days": 7})
    assert cfg.lead_checkouts == {"p": "~/src/p"} and cfg.lead_keep_days == 7.0
    for bad in ({"lead_checkouts": ["x"]}, {"lead_checkouts": {"p": ""}},
                {"lead_keep_days": 0}):
        with pytest.raises(config.ConfigError):
            config.parse(bad)


def test_a_session_that_is_not_the_lead_adds_only_its_turns_naming_an_order(tmp_path,
                                                                           claude_home):
    lead = transcript_for(claude_home, SID)
    lead.write_text(prompt("plan things", 0) + call("w1", 1, inp=1)
                    + prompt("o-1", 5) + call("w2", 6, inp=2))
    other = transcript_for(claude_home, SID2, "/elsewhere")
    other.write_text(prompt("unrelated work", 0) + call("v1", 1, inp=500)
                     + prompt("how is o-1", 5) + call("v2", 6, inp=20))
    old(lead)
    old(other)
    data = state_with(ORDERS, {"o-1": [(SID, str(lead))]}, name=None, cwd="/work/proj/a")
    more = state_with(ORDERS, {"o-1": [(SID2, str(other))]}, name=None, cwd="/elsewhere")
    data["_lines"] += more["_lines"]
    fold_lines(data, tmp_path)
    rd(data, checkouts={"p": "/work/proj"})
    lu = data["lead_usage"]
    assert totals(lu["orders"]["o-1"])["input"] == 2
    assert totals(lu["unattributed"]["p"])["input"] == 1  # the other's 500: nowhere
    assert totals(lu["other"]["o-1"])["input"] == 20
    assert totals(lu["ignored"]["p"])["input"] == 500
    block = leadview.order_block(data, "o-1", prices.load())
    assert block is not None and block["other_sessions"]["usage"]["input"] == 20
    assert [(s["session_id"], s["lead"]) for s in block["sessions"]] == [(SID, True),
                                                                         (SID2, False)]
    proj = leadview.project_block(data, "p", prices.load())
    assert proj is not None and proj["total"]["input"] == 3 and proj["sessions"] == [SID]


def test_client_send_records_its_sighting_after_the_verb_and_never_fails_it(
        conn, cli, monkeypatch):
    import verbworld as w

    from cluster import mailbox

    w.world(conn)
    steps: list[str] = []
    real_send = mailbox.client_send

    def send(*a: Any, **kw: Any) -> Any:
        steps.append("send")
        return real_send(*a, **kw)

    def note(*a: Any, **kw: Any) -> None:
        steps.append("note")
        raise RuntimeError("the sighting failed")

    monkeypatch.setattr(mailbox, "client_send", send)
    monkeypatch.setattr(leadcost, "note", note)
    code, out = cli("send", w.ORDER, "please prioritise auth", "--command-id", "c-1")
    assert (code, out["to"]) == (0, "lead")
    assert steps == ["send", "note"]
    code, out = cli("status", "--order", w.ORDER)  # a client verb's sighting fails too
    assert code == 0 and out["ok"]


# -- second review: crash safety, roles decided late, every class reported -------------------


class _Crash(BaseException):
    """The process dies: no `except Exception` cleanup runs"""


def _loop(cluster_home: Path, claude_home: Path) -> tuple[StateFile, Path]:
    """A client home whose lead (project p's, by name) has one counted call on o-1"""
    path = transcript_for(claude_home, SID)
    path.write_text(prompt("o-1", 0) + call("q1", 1, inp=1))
    old(path)
    state = StateFile(cluster_home / "client")
    with state.transaction() as data:
        data["orders"]["o-1"] = dict(ORDERS["o-1"])
    (claude_home / "sessions").mkdir(exist_ok=True)
    leadcost.note("status", ["o-1"], "p", base=cluster_home,
                  env={"CLAUDE_CODE_SESSION_ID": SID, "CLAUDE_CONFIG_DIR": str(claude_home)},
                  proc=cluster_home / "noproc")
    spool = cluster_home / "client" / leadcost.SPOOL
    line = json.loads(spool.read_text())
    spool.write_text(json.dumps({**line, "name": "cluster-lead-p"}) + "\n")
    _client(state).read_lead_usage()
    return state, path


def _client(state: StateFile) -> Client:
    """A fresh loop process (its own in-memory id store)"""
    return Client(config.Config(), InProcessTransport(), GhCli(), DefaultNotifier(None),
                  AskUser(), state, clock=lambda: NOW)


def _o1(state: StateFile) -> dict[str, Any]:
    return totals(state.peek()["lead_usage"]["orders"]["o-1"])


def _more(path: Path) -> None:
    with open(path, "a") as f:
        f.write(prompt("o-1 again", 50) + call("q2", 51, inp=10))
    old(path)


def test_a_crash_after_the_ids_are_saved_loses_nothing(cluster_home, claude_home,
                                                       monkeypatch):
    state, path = _loop(cluster_home, claude_home)
    assert _o1(state)["input"] == 1
    _more(path)
    client = _client(state)

    def crash() -> Any:
        raise _Crash

    with monkeypatch.context() as m:
        m.setattr(state, "transaction", crash)
        with pytest.raises(_Crash):
            client.read_lead_usage()  # q2's id is appended, the state is not written
    assert (state.dir / leadcost.SEEN_FILE).stat().st_size == 16
    _client(state).read_lead_usage()  # the next process
    assert (_o1(state)["input"], _o1(state)["api_calls"]) == (11, 2)
    assert (state.dir / leadcost.SEEN_FILE).stat().st_size == 16


def test_a_crash_after_the_state_is_written_counts_nothing_twice(cluster_home, claude_home):
    state, path = _loop(cluster_home, claude_home)
    _more(path)
    _client(state).read_lead_usage()
    for _ in range(2):  # new processes after it: nothing to add
        c = _client(state)
        c.read_lead_usage()
    assert (_o1(state)["input"], _o1(state)["api_calls"]) == (11, 2)
    assert state.peek()["lead_usage"]["seen_bytes"] == 16


def test_a_state_write_that_fails_is_counted_again_by_the_same_loop(cluster_home,
                                                                   claude_home,
                                                                   monkeypatch):
    state, path = _loop(cluster_home, claude_home)
    _more(path)
    client = _client(state)

    def failing() -> Any:
        raise OSError("disk full")

    with monkeypatch.context() as m:
        m.setattr(state, "transaction", failing)
        client.read_lead_usage()  # logged, not raised
    assert (state.dir / leadcost.SEEN_FILE).stat().st_size == 8  # this tick's id cut
    client.next_lead_read = 0.0
    client.read_lead_usage()
    assert (_o1(state)["input"], _o1(state)["api_calls"]) == (11, 2)


def test_a_torn_id_store_is_cut_back_to_what_the_state_covers(cluster_home, claude_home):
    state, path = _loop(cluster_home, claude_home)
    store = state.dir / leadcost.SEEN_FILE
    with open(store, "ab") as f:
        f.write(b"\x01\x02\x03")
    _more(path)
    _client(state).read_lead_usage()
    assert (_o1(state)["input"], _o1(state)["api_calls"]) == (11, 2)
    assert store.stat().st_size == 16 == state.peek()["lead_usage"]["seen_bytes"]


def test_a_session_recognised_as_the_lead_later_keeps_its_earlier_calls(tmp_path,
                                                                       claude_home):
    path = transcript_for(claude_home, SID)
    path.write_text(prompt("plan things", 0) + call("u1", 1, inp=5)
                    + prompt("o-1", 5) + call("u2", 6, inp=7))
    old(path)
    data = state_with(ORDERS, {"o-1": [(SID, str(path))]}, name=None)
    fold_lines(data, tmp_path)
    rd(data)
    lu = data["lead_usage"]
    assert "o-1" not in lu["orders"] and totals(lu["other"]["o-1"])["input"] == 7
    assert totals(lu["ignored"]["p"])["input"] == 5
    later = state_with(ORDERS, {"o-1": [(SID, str(path))]})  # now named cluster-lead-p
    data["_lines"] = later["_lines"]
    fold_lines(data, tmp_path)
    rd(data)
    assert totals(lu["orders"]["o-1"])["input"] == 7 and lu["orders"]["o-1"]["sessions"] == [SID]
    assert totals(lu["unattributed"]["p"])["input"] == 5
    assert "o-1" not in lu["other"] and "p" not in lu["ignored"]
    proj = leadview.project_block(data, "p", prices.load())
    assert proj is not None and proj["total"]["input"] == 12 and proj["other_sessions"] is None


def test_every_call_read_is_in_exactly_one_reported_class(tmp_path, claude_home):
    lead = transcript_for(claude_home, SID)
    lead.write_text(prompt("chat", 0) + call("z1", 1, inp=1) + prompt("o-1", 5)
                    + call("z2", 6, inp=2) + call("z3", 7, inp=4))
    other = transcript_for(claude_home, SID2, "/elsewhere")
    other.write_text(prompt("chat", 0) + call("z4", 1, inp=8) + prompt("o-2", 5)
                     + call("z5", 6, inp=16) + call("z1", 1, inp=1))  # z1 copied: once
    old(lead)
    old(other)
    data = state_with(ORDERS, {"o-1": [(SID, str(lead))]})
    more = state_with(ORDERS, {"o-2": [(SID2, str(other))]}, name=None)
    data["_lines"] += more["_lines"]
    fold_lines(data, tmp_path)
    data["_seen"] = leadcost.Seen(limit=4)  # the fifth distinct call: past the bound
    rd(data)
    proj = leadview.project_block(data, "p", prices.load())
    assert proj is not None
    parts = [proj["attributed"], proj["unattributed"], proj["other_sessions"]["usage"],
             proj["ignored"], proj["uncounted"]]
    assert sum(u["input"] for u in parts) == 1 + 2 + 4 + 8 + 16
    assert sum(u["api_calls"] for u in parts) == 5
    assert proj["uncounted"]["api_calls"] == 1


@pytest.mark.parametrize(("cwd", "project", "lead"), [
    ("/w/app/src", "a", True), ("/w/app/src", "b", False),
    ("/w/tools", "b", True), ("/w/tools", "a", False), ("/w", "b", True),
])
def test_the_longest_registered_checkout_holding_the_cwd_wins(cwd, project, lead):
    checkouts = {"a": "/w/app", "b": "/w"}
    assert leadcost.is_lead({"cwd": cwd}, project, checkouts) is lead


def _lead_line(terms, total, balanced=True):
    from cluster import report

    keys = ("attributed_to_orders", "unattributed", "other_sessions", "ignored", "uncounted")
    overall: dict[str, Any] = {k: {"api_calls": v} for k, v in zip(keys, terms, strict=True)}
    overall.update({"sum": {"api_calls": total}, "read": {"api_calls": total},
                    "balanced": balanced})
    r = {"orders": [], "since": NOW, "until": NOW, "project": None,
         "prices": {"as_of": "2026-01-01"},
         "reconciliation": {"cluster": {"overall": {"store": {"api_calls": 0},
                                                    "sum_over_orders": {"api_calls": 0},
                                                    "balanced": True}},
                            "client_lead": {"overall": overall}, "projects": None},
         "phase_aggregates": None}
    [line] = [ln for ln in report.render_orders(r).splitlines()
              if ln.startswith("client lead (all time)")]
    return line


def test_the_reconciliation_identity_shows_exact_shares():
    """Rounded whole, three shares of 188/3 read `~63 + ~63 + ~63 = 188`: a false mismatch on
    screen. The identity shows 2 decimals, and says when they cannot add up (#72 review)"""
    third = 62.6667
    line = _lead_line([0, 0, third, third, third], 188)
    assert ("attributed 0 + unattributed 0 + other sessions 62.67 + ignored 62.67"
            " + uncounted 62.67 = 188 calls (terms rounded); read 188") in line
    assert "~" not in line and "NOT BALANCED" not in line
    assert "(terms rounded)" not in _lead_line([0.5, 0.25, 1, 0, 0], 1.75)
    assert "NOT BALANCED" in _lead_line([0.5, 0.25, 1, 0, 0], 1.75, balanced=False)


def test_a_whole_number_identity_reads_as_before():
    line = _lead_line([3, 1, 2, 0, 4], 10)
    assert ("client lead (all time): attributed 3 + unattributed 1 + other sessions 2"
            " + ignored 0 + uncounted 4 = 10 calls; read 10") == line


@pytest.mark.parametrize(("v", "shown"), [
    (None, "-"), (0, "0"), (3.0, "3"), (62.6667, "62.67"), (1.5, "1.5"), (0.004, "0"),
    (1234, "1234")])
def test_an_identity_call_count_is_exact_to_two_places(v, shown):
    from cluster import report

    assert report.exact_calls(v) == shown
