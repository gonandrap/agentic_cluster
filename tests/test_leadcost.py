"""The client-side project lead's usage attributed to orders (`thin_client.leadcost`), its view
in `status` and `report` (`leadview`), and the dollar estimate (`prices`)

Every transcript here is a small hand-written fixture; nothing under the real Claude config is
read, and no `claude` runs (`CLAUDE_CONFIG_DIR` is a scratch directory, conftest)."""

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


def state_with(orders: dict[str, dict[str, Any]], seen: dict[str, list[tuple[str, str]]]
               ) -> dict[str, Any]:
    """A client state knowing `orders` and lead sessions `seen` per order"""
    data: dict[str, Any] = {"orders": {oid: dict(o) for oid, o in orders.items()}}
    lines = []
    for oid, sessions in seen.items():
        for sid, path in sessions:
            lines.append({"ts": T0, "verb": "status", "orders": [oid],
                          "project": orders[oid]["project"], "session_id": sid,
                          "transcript": path, "name": "cluster-lead-p"})
    return {**data, "_lines": lines}


def fold_lines(data: dict[str, Any], tmp_path: Path) -> None:
    spool = tmp_path / "spool.jsonl.1.fold"
    spool.write_text("".join(json.dumps(x) + "\n" for x in data.pop("_lines")))
    leadcost.fold(data, [spool])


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
    leadcost.read(data, NOW, settle_s=600)  # the last turn is open: the file is fresh
    os.utime(path, (NOW, NOW))
    lu = data["lead_usage"]
    o1, o2 = lu["orders"]["o-1"], lu["orders"]["o-2"]
    un = lu["unattributed"]["p"]
    # turn B (2 calls) goes to o-1; turn C (2 calls: a4 once) splits between o-1 and o-2
    assert totals(o1)["api_calls"] == 3 and totals(o2)["api_calls"] == 1
    assert totals(o1)["input"] == 20 + 30 + 6 + 20 and totals(o2)["input"] == 5 + 20
    assert totals(un)["api_calls"] == 1 and totals(un)["input"] == 7
    # the open turn (PR #12) is not counted yet
    assert lu["transcripts"][str(path)]["offset"] < path.stat().st_size

    old(path)
    leadcost.read(data, NOW, settle_s=600)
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
    leadcost.read(data, NOW)
    before = json.loads(json.dumps(data["lead_usage"]["orders"]))
    leadcost.read(data, NOW)
    leadcost.read(data, NOW + 5)
    assert data["lead_usage"]["orders"] == before
    with open(path, "a") as f:  # a new turn naming o-2, and a repeat line of a counted call
        f.write(call("a6", 181, inp=50) + prompt("o-2 again", 300) + call("a7", 301, inp=9))
    old(path)
    leadcost.read(data, NOW)
    o2 = totals(data["lead_usage"]["orders"]["o-2"])
    assert o2["api_calls"] == 3 and o2["input"] == 25 + 50 + 9


def test_a_turn_continued_after_being_counted_keeps_its_orders(tmp_path, claude_home):
    path = transcript_for(claude_home, SID)
    path.write_text(prompt("work on o-1", 0) + call("b1", 1))
    old(path)
    data = state_with(ORDERS, {"o-1": [(SID, str(path))]})
    fold_lines(data, tmp_path)
    leadcost.read(data, NOW)
    with open(path, "a") as f:  # the same turn goes on: a tool result, another call
        f.write(result("done", 2) + call("b2", 3))
    old(path)
    leadcost.read(data, NOW)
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
    leadcost.read(data, NOW)
    o2 = data["lead_usage"]["orders"]["o-2"]
    assert totals(o2)["api_calls"] == 2 + 3
    sub_u = leadview.usage_of(o2["subagent_by_model"])
    assert sub_u["api_calls"] == 3 and sub_u["input"] == 301 and sub_u["output"] == 705
    leadcost.read(data, NOW)  # read again: nothing twice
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
    leadcost.read(data, NOW)
    assert "o-1" not in data["lead_usage"]["orders"]
    assert data["lead_usage"]["transcripts"][str(path)]["subagents"][sub.name]["orders"] is None
    old(path)
    leadcost.read(data, NOW)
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
    leadcost.read(data, NOW)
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
    leadcost.read(data, NOW)
    assert data["lead_usage"]["transcripts"][gone]["missing"] is True
    assert totals(data["lead_usage"]["orders"]["o-1"])["api_calls"] == 2
    path.write_text(prompt("o-1", 0))  # rewritten shorter (compacted, rotated)
    leadcost.read(data, NOW)
    t = data["lead_usage"]["transcripts"][str(path)]
    assert t["resets"] == 1 and t["offset"] == path.stat().st_size
    assert totals(data["lead_usage"]["orders"]["o-1"])["api_calls"] == 2


def test_a_turn_naming_no_order_of_several_projects_is_split_between_them(tmp_path,
                                                                           claude_home):
    path = transcript_for(claude_home, SID)
    path.write_text(prompt("good morning", 0) + call("i1", 1, inp=11))
    old(path)
    orders = {"o-1": {"project": "p"}, "x-1": {"project": "q"}}
    data = state_with(orders, {"o-1": [(SID, str(path))], "x-1": [(SID, str(path))]})
    fold_lines(data, tmp_path)
    leadcost.read(data, NOW)
    un = data["lead_usage"]["unattributed"]
    assert totals(un["p"])["input"] + totals(un["q"])["input"] == 11
    assert totals(un["p"])["api_calls"] == 0.5


# -- who is calling -------------------------------------------------------------------------


def test_the_caller_is_found_from_the_session_env(claude_home, tmp_path):
    path = transcript_for(claude_home, SID, "/work/proj")
    path.write_text("")
    env = {"CLAUDE_CODE_SESSION_ID": SID, "CLAUDE_CONFIG_DIR": str(claude_home)}
    who = leadcost.caller(env, proc=tmp_path / "noproc", cwd="/work/proj/sub")
    assert who == {"session_id": SID, "transcript": str(path), "name": None}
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
    assert who == {"session_id": SID, "transcript": str(path), "name": "cluster-lead-p"}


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
    client = Client(config.Config(), InProcessTransport(), GhCli(), DefaultNotifier(None),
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
                    "api_calls": 1.5}}, "sessions": [SID]}},
            "unattributed": {"p": {"by_model": {"mystery-model": {
                "input": 5, "output": 0, "cache_read": 0, "cache_write": 0,
                "api_calls": 1}}}}, "transcripts": {}}
    main(["report", "--order", "o-1"])
    text = capsys.readouterr().out
    assert "client lead: 1.5 calls" in text
    assert "project lead (all orders): attributed 1.5 calls" in text
    assert "unattributed 1 calls ~-" in text  # an unknown model is never priced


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
