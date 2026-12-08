"""The complete per-order cost: cluster sessions' subagents counted (`subagents`), the client
lead's subagents as their own line, coverage and gaps, time context, `report --orders` and its
reconciliation (`ordercost`). Hand-written fixtures only (`costfix`)"""

import json
import os
import time
from pathlib import Path
from typing import Any

import costfix as f
import pytest
import rows

from cluster import db, leadview, ordercost, prices, sessions, subagents
from cluster.cli import main
from cluster.errors import VerbError
from cluster.thin_client import leadcost

OPUS, SONNET = "claude-opus-5-5", "claude-sonnet-5-5"


def _models(*calls: tuple[str, dict[str, int]]) -> dict[str, dict[str, int]]:
    """Counts per model of hand-written calls, as the readers keep them"""
    out: dict[str, dict[str, int]] = {}
    for model, c in calls:
        acc = out.setdefault(model, {"input": 0, "output": 0, "cache_read": 0,
                                     "cache_write": 0, "cache_write_5m": 0,
                                     "cache_write_1h": 0, "cache_write_unsplit": 0,
                                     "api_calls": 0})
        for k, v in c.items():
            acc[k] += v
        acc["api_calls"] += 1
    return out


def _c(inp: int = 10, out: int = 5, read: int = 1000, w5: int = 100) -> dict[str, int]:
    return {"input": inp, "output": out, "cache_read": read, "cache_write": w5,
            "cache_write_5m": w5}


def _usd(*calls: tuple[str, dict[str, int]]) -> float:
    v = prices.estimate(_models(*calls), prices.load())
    assert v is not None
    return v


def _report(cli: Any, oid: str = "o-1") -> dict[str, Any]:
    code, out = cli("report", "--order", oid)
    assert code == 0, out
    return out


def _usage(conn, sid: str) -> dict[str, Any]:
    return json.loads(sessions.session_row(conn, sid)["usage"])


@pytest.fixture
def two_roles(conn, tmp_path):
    """A running order: a lead with one subagent (two calls), a worker with one (one call)"""
    f.order(conn, "o-1", state="running")
    lead = f.transcript(tmp_path, "lead", f.prompt("lead", 1) + f.call("l1", 2))
    f.subagent(lead, "a1", f.prompt("check", 3) + f.call("sa1", 4) + f.call("sa1", 4)
               + f.call("sa2", 5, inp=20))
    work = f.transcript(tmp_path, "work", f.prompt("build", 6) + f.call("w1", 7, model=SONNET))
    f.subagent(work, "b1", f.prompt("look", 8) + f.call("sb1", 9, model=SONNET, out=50))
    f.session(conn, "s-lead", "lead", 1, lead, state="working")
    f.session(conn, "s-w", "worker", 6, work, task="t-1", state="working")
    for sid in ("s-lead", "s-w"):
        assert sessions.record_usage(conn, sid) is not None
    return SimpleWorld(conn, lead, work)


class SimpleWorld:
    def __init__(self, conn, lead: Path, work: Path):
        self.conn, self.lead, self.work = conn, lead, work


# -- 1. a cluster session's subagents -----------------------------------------------------------


def test_subagents_are_counted_under_their_session_role_apart_and_in_the_totals(two_roles, cli):
    r = _report(cli)
    t = r["totals"]
    # the existing fields keep their meaning: the sessions' own transcripts only
    assert t["usage"]["lead"]["api_calls"] == 1 and t["usage"]["worker"]["api_calls"] == 1
    assert t["usage_total"]["api_calls"] == 2
    assert t["subagent_usage"]["lead"]["api_calls"] == 2
    assert t["subagent_usage"]["worker"]["output"] == 50
    assert t["usage_total_with_subagents"]["api_calls"] == 5
    lead_own = _usd((OPUS, _c()))
    lead_sub = _usd((OPUS, _c()), (OPUS, _c(inp=20)))
    work_own, work_sub = _usd((SONNET, _c())), _usd((SONNET, _c(out=50)))
    assert t["estimated_usd"] == {"lead": lead_own, "worker": work_own}
    assert t["estimated_usd_subagents"] == {"lead": lead_sub, "worker": work_sub}
    assert t["estimated_usd_total_with_subagents"] == pytest.approx(
        lead_own + lead_sub + work_own + work_sub)
    lead = next(s for s in r["sessions"] if s["session_id"] == "s-lead")
    assert lead["subagents"]["usage"]["api_calls"] == 2 and lead["subagents"]["files"] == 1
    c = r["cost"]
    assert c["roles"]["lead"]["subagents"]["usage"]["api_calls"] == 2
    assert c["roles"]["lead"]["own"]["usage"]["api_calls"] == 1
    assert c["roles"]["lead"]["usage"]["api_calls"] == 3
    assert c["usd_by_role"]["lead"] == {"usd": pytest.approx(lead_own + lead_sub),
                                        "subagents": lead_sub, "sessions": 1}
    assert c["usd_by_role"]["workers"]["subagents"] == work_sub
    assert c["usd_by_role"]["integrator"] == {"usd": 0.0, "subagents": 0.0, "sessions": 0}
    assert c["usd_total"] == pytest.approx(lead_own + lead_sub + work_own + work_sub)
    assert c["tokens_by_class"]["api_calls"] == 5
    assert c["models"][OPUS]["api_calls"] == 3 and c["models"][SONNET]["api_calls"] == 2
    assert c["estimated"] is False  # no client lead part: everything measured
    assert c["coverage"]["calls_read"] == 5 and c["coverage"]["calls_priced"] == 5


def test_reading_again_counts_nothing_twice_and_only_what_was_appended(two_roles, cli):
    conn = two_roles.conn
    before = _usage(conn, "s-lead")
    assert sessions.record_usage(conn, "s-lead") is None  # nothing new anywhere
    assert _usage(conn, "s-lead") == before
    sub = two_roles.lead.with_suffix("") / "subagents" / "agent-a1.jsonl"
    with sub.open("a") as fh:
        fh.write(f.call("sa2", 5, inp=20) + f.call("sa3", 6, inp=1))  # sa2 again: once
    assert sessions.record_usage(conn, "s-lead") is not None
    u = _usage(conn, "s-lead")
    assert u["api_calls"] == 1  # the session's own transcript did not move
    assert u["subagents"]["by_model"][OPUS]["api_calls"] == 3
    assert u["subagents"]["by_model"][OPUS]["input"] == 10 + 20 + 1


def test_a_subagent_file_reachable_twice_or_copied_by_a_resume_counts_once(conn, tmp_path, cli):
    f.order(conn, "o-1", state="running")
    first = f.transcript(tmp_path, "first", f.prompt("go", 1) + f.call("m1", 2))
    body = f.prompt("check", 3) + f.call("s1", 4) + f.call("s2", 5)
    f.subagent(first, "x1", body)
    f.session(conn, "s-a", "worker", 1, first, task="t-1", state="working")
    assert sessions.record_usage(conn, "s-a") is not None
    # the same session resumed into a new transcript whose subagents copy the earlier file
    resumed = f.transcript(tmp_path, "resumed", f.prompt("go", 1) + f.call("m1", 2))
    f.subagent(resumed, "x1", body + f.call("s3", 6))
    with db.write(conn):
        conn.execute("UPDATE sessions SET transcript_path = ? WHERE session_id = 's-a'",
                     (str(resumed),))
    sessions.record_usage(conn, "s-a")
    # a second session of the order (a fork) reaching the same files again
    fork = f.transcript(tmp_path, "fork", f.prompt("go", 1))
    f.subagent(fork, "x1", body + f.call("s3", 6))
    f.session(conn, "s-b", "worker", 7, fork, task="t-2", state="working")
    sessions.record_usage(conn, "s-b")
    sessions.record_usage(conn, "s-a")
    r = _report(cli)
    assert r["totals"]["subagent_usage"]["worker"]["api_calls"] == 3  # s1, s2, s3 once each
    b = next(s for s in r["sessions"] if s["session_id"] == "s-b")
    assert b["subagents"]["usage"]["api_calls"] == 0
    assert r["cost"]["roles"]["workers"]["subagents"]["usage"]["api_calls"] == 3


def test_a_missing_truncated_or_huge_subagent_file_never_fails_the_count(conn, tmp_path, cli,
                                                                        monkeypatch):
    f.order(conn, "o-1", state="running")
    main_t = f.transcript(tmp_path, "w", f.prompt("go", 1) + f.call("m1", 2))
    gone = main_t.with_suffix("") / "subagents" / "agent-gone.jsonl"
    gone.parent.mkdir(parents=True)
    os.symlink(tmp_path / "nowhere.jsonl", gone)  # listed, never readable
    cut = f.subagent(main_t, "cut", f.prompt("a", 3) + f.call("c1", 4) + f.call("c2", 5))
    monkeypatch.setattr(leadcost, "MAX_LINE", 2000)
    monkeypatch.setattr(leadcost, "BLOCK", 1024)
    f.subagent(main_t, "huge", f.prompt("a", 3) + json.dumps({"type": "user", "pad": "x" * 5000})
               + "\n" + f.call("h1", 6))
    f.session(conn, "s-w", "worker", 1, main_t, task="t-1", state="working")
    assert sessions.record_usage(conn, "s-w") is not None
    u = _usage(conn, "s-w")
    assert u["api_calls"] == 1  # the session's own count went on
    sub = u["subagents"]
    assert (sub["missing"], sub["skipped_lines"]) == (1, 1)
    assert sub["by_model"][OPUS]["api_calls"] == 3  # c1, c2, h1
    # truncated (shorter than what was read): read again from its start, c1 not counted again
    cut.write_text(f.prompt("a", 3) + f.call("c1", 4))
    sessions.record_usage(conn, "s-w")
    assert _usage(conn, "s-w")["subagents"]["by_model"][OPUS]["api_calls"] == 3
    with cut.open("a") as fh:
        fh.write(f.call("c9", 9))
    sessions.record_usage(conn, "s-w")
    assert _usage(conn, "s-w")["subagents"]["by_model"][OPUS]["api_calls"] == 4
    # a read that raises is kept as an error; the session's own count still goes on
    monkeypatch.setattr(leadcost, "advance", lambda *a: (_ for _ in ()).throw(OSError("boom")))
    with main_t.open("a") as fh:
        fh.write(f.prompt("more", 20) + f.call("m2", 21))
    assert sessions.record_usage(conn, "s-w") is not None
    u = _usage(conn, "s-w")
    assert u["api_calls"] == 2 and "boom" in u["subagents"]["error"]
    c = _report(cli)["cost"]
    assert {"subagents_unreadable", "skipped_lines"} <= set(c["known_gaps"])
    [contrib] = [x for x in c["coverage"]["contributors"] if x["kind"] == "subagents"]
    assert contrib["status"] == "partial"


def test_a_read_budget_spreads_a_large_file_over_counts(conn, tmp_path, monkeypatch):
    f.order(conn, "o-1", state="running")
    main_t = f.transcript(tmp_path, "w", f.prompt("go", 1) + f.call("m1", 2))
    f.subagent(main_t, "big", "".join(f.call(f"b{i}", 3 + i) for i in range(20)))
    f.session(conn, "s-w", "worker", 1, main_t, task="t-1", state="working")
    monkeypatch.setattr(subagents, "FILE_BUDGET", 1500)
    counts = []
    for _ in range(40):
        sessions.record_usage(conn, "s-w")
        counts.append(_usage(conn, "s-w")["subagents"]["by_model"].get(OPUS, {}).get(
            "api_calls", 0))
    assert counts[0] < 20 and counts[-1] == 20


# -- 2. pricing gaps --------------------------------------------------------------------------


def test_an_unpriced_model_gives_the_priced_part_and_a_gap_never_a_silent_partial(conn,
                                                                                  tmp_path, cli):
    f.order(conn, "o-1", state="merged")
    ok = f.transcript(tmp_path, "ok", f.prompt("go", 1) + f.call("m1", 2))
    odd = f.transcript(tmp_path, "odd", f.prompt("go", 1) + f.call("m2", 2,
                                                                     model="claude-unknown-9"))
    f.session(conn, "s-ok", "worker", 1, ok, task="t-1")
    f.session(conn, "s-odd", "reviewer", 1, odd, task="t-1")
    for sid in ("s-ok", "s-odd"):
        sessions.record_usage(conn, sid)
    c = _report(cli)["cost"]
    assert c["usd_total"] == _usd((OPUS, _c()))
    assert c["usd_complete"] is False and "model_unpriced" in c["known_gaps"]
    assert c["usd_by_role"]["reviewers"]["usd"] is None
    assert (c["coverage"]["calls_read"], c["coverage"]["calls_priced"]) == (2, 1)
    assert c["coverage"]["calls_priced_ratio"] == 0.5
    assert c["models"]["claude-unknown-9"]["estimated_usd"] is None


def test_nothing_priced_is_null_never_zero(conn, tmp_path, cli):
    f.order(conn, "o-1", state="merged")
    odd = f.transcript(tmp_path, "odd", f.prompt("go", 1) + f.call("m2", 2,
                                                                     model="claude-unknown-9"))
    f.session(conn, "s-odd", "worker", 1, odd, task="t-1")
    sessions.record_usage(conn, "s-odd")
    c = _report(cli)["cost"]
    assert c["usd_total"] is None and c["usd_complete"] is False
    rows.order(conn, "o-2", state="held")
    c2 = _report(cli, "o-2")["cost"]
    assert c2["usd_total"] is None and "no_usage_measured" in c2["known_gaps"]


def test_a_pre_feature_session_keeps_its_tokens_and_names_the_gap(conn, tmp_path, cli):
    f.order(conn, "o-1", state="merged")
    f.session(conn, "s-old", "worker", 1, None, task="t-1")
    with db.write(conn):  # counted before `by_model` and subagent counting existed
        conn.execute("UPDATE sessions SET usage = ? WHERE session_id = 's-old'",
                     (json.dumps({"input": 7, "output": 3, "cache_read": 0,
                                  "cache_write": 0, "api_calls": 2}),))
    c = _report(cli)["cost"]
    assert {"pre_feature_session", "subagents_not_counted"} <= set(c["known_gaps"])
    assert c["tokens_by_class"]["input"] == 7 and c["tokens_by_class"]["api_calls"] == 2
    assert c["usd_total"] is None and c["coverage"]["calls_read"] == 2
    [s] = [x for x in c["coverage"]["contributors"] if x["kind"] == "session"]
    assert s["status"] == "partial"


# -- 3. the client lead -----------------------------------------------------------------------


def _client_state(home: Path, lead_usage: dict[str, Any]) -> None:
    d = home / "client"
    d.mkdir(parents=True, exist_ok=True)
    (d / "state.json").write_text(json.dumps({"lead_usage": lead_usage}))


def _bucket(*calls: tuple[str, dict[str, int]], units: int = leadcost.API_UNIT
            ) -> dict[str, Any]:
    out = _models(*calls)
    for c in out.values():
        c["api_units"] = c.pop("api_calls") * units
    return out


def test_client_lead_not_measured_or_not_sighted(conn, tmp_path, cli, cluster_home):
    f.golden(conn, tmp_path)
    c = _report(cli)["cost"]
    assert "client_not_measured" in c["known_gaps"]
    assert c["usd_by_role"]["client_lead"]["usd"] is None
    _client_state(cluster_home, {"read_at": f.T0, "orders": {}, "transcripts": {}})
    c = _report(cli)["cost"]
    assert "lead_not_sighted" in c["known_gaps"] and "client_not_measured" not in c["known_gaps"]
    [lead] = [x for x in c["coverage"]["contributors"] if x["kind"] == "client_lead"]
    assert lead["status"] == "missing" and lead["estimated"] is True


def test_mixed_measured_and_estimated_parts_with_the_lead_subagents_apart(conn, tmp_path, cli,
                                                                         cluster_home, capsys):
    f.golden(conn, tmp_path)
    att = _bucket((OPUS, _c(inp=1000)), (OPUS, _c(inp=50)))
    sub = _bucket((OPUS, _c(inp=50)))
    _client_state(cluster_home, {
        "read_at": f.T0, "transcripts": {},
        "orders": {"o-1": {"project": "p", "by_model": att, "subagent_by_model": sub,
                           "sessions": ["lead-1"]}},
        "unattributed": {"p": {"by_model": _bucket((OPUS, _c(inp=9))),
                               "subagent_by_model": _bucket((OPUS, _c(inp=9)))}}})
    r = _report(cli)
    c = r["cost"]
    assert c["estimated"] is True
    assert "lead_turns_unattributed_in_project" in c["known_gaps"]
    lead_usd = _usd((OPUS, _c(inp=1000)), (OPUS, _c(inp=50)))
    assert c["usd_by_role"]["client_lead"]["usd"] == lead_usd
    assert c["usd_by_role"]["client_lead"]["subagents"] == _usd((OPUS, _c(inp=50)))
    assert c["usd_total"] == pytest.approx(0.0261 + lead_usd)
    assert r["client_lead"]["subagents"]["usage"]["api_calls"] == 1
    assert r["client_lead"]["subagents"]["estimated_usd"] == _usd((OPUS, _c(inp=50)))
    proj = r["client_lead_project"]["subagents"]
    assert proj["unattributed"]["api_calls"] == 1 and proj["attributed"]["api_calls"] == 1
    statuses = {x["kind"]: x["status"] for x in c["coverage"]["contributors"]}
    assert statuses["client_lead"] == "partial" and statuses["session"] in (
        "measured", "missing")
    capsys.readouterr()
    assert main(["report", "--order", "o-1"]) == 0
    text = capsys.readouterr().out
    assert "Cost (list prices as of 2026-11-03" in text and "client_lead" in text


# -- 4. time context and the cluster lead while waiting ---------------------------------------


def test_time_fields_and_the_lead_waiting_versus_working_split(conn, tmp_path, cli):
    f.order(conn, "o-1", state="merged", main_pr=20)
    for t, a, b, reason in ((10, "held", "starting", "release"),
                            (12, "starting", "running", "started"),
                            (100, "running", "paused", "usage_limit"),
                            (160, "paused", "running", "usage_limit_reset"),
                            (200, "running", "paused", "client_pause"),
                            (230, "paused", "running", "resume"),
                            (300, "running", "finishing", "complete"),
                            (400, "finishing", "ready_for_main", "ci_green"),
                            (600, "ready_for_main", "merged", "merged")):
        f.ev(conn, "cluster_state", t, **{"from": a, "to": b, "reason": reason})
    lead = f.transcript(tmp_path, "lead", f.prompt("lead", 20) + f.call("l1", 20)
                        + f.call("l2", 21))
    f.subagent(lead, "p1", f.prompt("x", 120) + f.call("p1", 120) + f.call("p2", 130))
    f.session(conn, "s-lead", "lead", 15, lead)
    sessions.record_usage(conn, "s-lead")
    with lead.open("a") as fh:
        fh.write(f.prompt("ready", 405) + f.call("l3", 405) + f.call("l4", 410))
    sessions.record_usage(conn, "s-lead")
    c = _report(cli)["cost"]
    assert (c["pushed_at"], c["released_at"], c["merged_at"], c["ended_at"]) == (
        f.T0, f.T0 + 10, f.T0 + 600, f.T0 + 600)
    assert c["first_session_at"] == f.T0 + 15
    assert (c["wall_s"], c["held_before_release_s"], c["paused_usage_limit_s"],
            c["paused_other_s"], c["ready_for_main_s"], c["waiting_on_orders_s"],
            c["working_s"]) == (600, 10, 60, 30, 200, 0, 300)
    ls = c["lead_spend"]
    assert ls["estimated"] is True
    assert ls["waiting"]["api_calls"] == 4  # l3, l4 at ready_for_main; p1, p2 while paused
    assert ls["working"]["api_calls"] == 2
    assert ls["unplaced"]["api_calls"] == 0
    assert ls["waiting"]["usd"] + ls["working"]["usd"] == pytest.approx(
        c["usd_by_role"]["lead"]["usd"])


def test_a_pause_taken_over_by_the_client_splits_by_reason(conn):
    evs = [(0.0, {"from": "running", "to": "paused", "reason": "usage_limit"}),
           (50.0, {"from": "paused", "to": "paused", "reason": "client_pause", "held": False}),
           (80.0, {"from": "paused", "to": "running", "reason": "resume"}),
           (100.0, {"from": "finishing", "to": "finishing", "reason": "x", "held": True}),
           (130.0, {"from": "finishing", "to": "finishing", "reason": "x", "held": False})]
    assert ordercost.pause_spans(evs, 200.0) == [(0.0, 50.0, "usage_limit"),
                                                 (50.0, 80.0, "client_pause"),
                                                 (100.0, 130.0, "x")]


def test_lead_calls_without_a_timeline_are_unplaced(conn, cli):
    f.order(conn, "o-1", state="merged")
    f.session(conn, "s-lead", "lead", 1, None)
    with db.write(conn):
        conn.execute("UPDATE sessions SET usage = ? WHERE session_id = 's-lead'",
                     (json.dumps({"input": 1, "output": 1, "cache_read": 0, "cache_write": 0,
                                  "api_calls": 3, "by_model": _models(
                                      (OPUS, _c()), (OPUS, _c()), (OPUS, _c()))}),))
    ls = _report(cli)["cost"]["lead_spend"]
    assert ls["unplaced"]["api_calls"] == 3 and ls["waiting"]["api_calls"] == 0


# -- 5. the listing ---------------------------------------------------------------------------


@pytest.fixture
def three(conn, tmp_path):
    for i, (oid, project) in enumerate((("o-a", "p"), ("o-b", "p"), ("o-c", "q"))):
        f.order(conn, oid, state="merged", project=project, pushed=3600.0 * i)
        path = f.transcript(tmp_path, oid, f.prompt("go", 1) + f.call(f"{oid}-m", 2))
        f.subagent(path, "s", f.call(f"{oid}-s", 3))
        f.session(conn, f"s-{oid}", "worker", 3600.0 * i + 1, path, order_id=oid, task="t")
        sessions.record_usage(conn, f"s-{oid}")
    return conn


def test_the_date_range_includes_since_and_excludes_until(three, cli):
    code, out = cli("report", "--orders", "--since", f.iso(0), "--until", f.iso(7200))
    assert code == 0, out
    assert [o["order_id"] for o in out["orders"]] == ["o-a", "o-b"]
    code, out = cli("report", "--orders", "--since", f.iso(3600))
    assert [o["order_id"] for o in out["orders"]] == ["o-b", "o-c"]
    code, out = cli("report", "--orders", "--since", f.iso(0), "--project", "q")
    assert [o["order_id"] for o in out["orders"]] == ["o-c"]
    code, out = cli("report", "--orders", "--since", "2026-12-01")  # a date: UTC midnight
    assert len(out["orders"]) == 3 and out["since"] == f.T0 - 10 * 3600
    o = out["orders"][0]
    for k in ("order_id", "project", "state", "pushed_at", "merged_at", "usd_total",
              "usd_by_role", "tokens_by_class", "models", "estimated", "coverage",
              "known_gaps", "wall_s", "paused_usage_limit_s", "paused_other_s",
              "waiting_on_orders_s", "ready_for_main_s", "prices_as_of"):
        assert k in o, k
    assert set(o["usd_by_role"]) >= {"lead", "workers", "reviewers", "integrator",
                                     "client_lead"}
    assert all("subagents" in v for v in o["usd_by_role"].values())


@pytest.mark.parametrize("args", [
    ("--orders",), ("--orders", "--since", "yesterday"),
    ("--orders", "--since", f.iso(100), "--until", f.iso(0)),
    ("--order", "o-a", "--since", "7d"), ("--order", "o-a", "--orders", "--since", "7d")])
def test_bad_listing_arguments_are_refused(three, cli, args):
    code, out = cli("report", *args)
    assert (code, out["error"]) == (2, "bad_args")


def test_a_duration_counts_back_from_now():
    assert ordercost.parse_time("2h", 10_000.0) == 10_000.0 - 7200
    assert ordercost.parse_time("3d", 10**6) == 10**6 - 3 * 86400
    with pytest.raises(VerbError):
        ordercost.parse_time("3y", 0.0)


def test_the_cluster_reconciliation_is_exact(three, cli, capsys):
    code, out = cli("report", "--orders", "--since", f.iso(0))
    rc = out["reconciliation"]["cluster"]
    assert rc["overall"]["balanced"] is True
    assert rc["overall"]["read"]["api_calls"] == 6  # three orders: one own call, one subagent
    assert rc["projects"]["p"]["read"]["api_calls"] == 4 and rc["projects"]["q"]["balanced"]
    assert sum(o["tokens_by_class"]["api_calls"] for o in out["orders"]) == 6
    assert out["reconciliation"]["client_lead"] is None
    capsys.readouterr()
    assert main(["report", "--orders", "--since", f.iso(0)]) == 0
    text = capsys.readouterr().out
    assert "o-a" in text and "cluster sessions: 6 calls read, 6 over the orders" in text
    assert "client lead: not measured" in text


def test_the_client_lead_reconciliation_is_exact(three, tmp_path, cli, cluster_home,
                                                 monkeypatch):
    """Every client-lead call read lands in one bucket; their sum equals the independent count
    of calls read, exactly, also on a state from before that count (it starts from the sum)"""
    claude = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude))
    lead = claude / "projects" / "-work-proj" / "lead-1111-2222.jsonl"
    lead.parent.mkdir(parents=True)
    lead.write_text(f.prompt("chat", 0) + f.call("z1", 1) + f.prompt("work on o-a", 5)
                    + f.call("z2", 6) + f.call("z3", 7) + f.prompt("o-a and o-b", 10)
                    + f.call("z4", 11, inp=7) + f.prompt("bye", 20))
    sub = lead.with_suffix("") / "subagents" / "agent-rv1.jsonl"
    sub.parent.mkdir(parents=True)
    sub.write_text(f.call("y1", 8))
    other = claude / "projects" / "-elsewhere" / "other-3333-4444.jsonl"
    other.parent.mkdir(parents=True)
    other.write_text(f.prompt("look at o-b", 0) + f.call("x1", 1) + f.prompt("chat", 3)
                     + f.call("x2", 4) + f.call("z1", 1))
    data: dict[str, Any] = {"orders": {o: {"project": "p", "cluster_id": f"k-{o}", "pr": None}
                                       for o in ("o-a", "o-b")}}
    spool = tmp_path / "spool.jsonl.1.fold"
    spool.write_text("".join(json.dumps(x) + "\n" for x in (
        {"ts": f.T0, "verb": "status", "orders": ["o-a"], "project": "p",
         "session_id": "lead-1111-2222", "transcript": str(lead), "name": "cluster-lead-p",
         "cwd": "/work/proj"},
        {"ts": f.T0, "verb": "status", "orders": ["o-b"], "project": "p",
         "session_id": "other-3333-4444", "transcript": str(other), "name": None,
         "cwd": "/elsewhere"})))
    leadcost.fold(data, [spool])
    later = time.time() + 3600
    assert leadcost.read(data, later, settle_s=0, seen=leadcost.Seen())
    (cluster_home / "client").mkdir(parents=True, exist_ok=True)
    state = cluster_home / "client" / "state.json"
    state.write_text(json.dumps(data))
    code, out = cli("report", "--orders", "--since", f.iso(0), "--project", "p")
    lr = out["reconciliation"]["client_lead"]
    o = lr["overall"]
    assert o["balanced"] is True and lr["scope"] == "all_time"
    # x1, x2, z1 (the other session's copy of it counts once), z2, z3, z4, y1
    assert o["read"]["api_calls"] == o["sum"]["api_calls"] == 7
    parts = ("attributed_to_orders", "unattributed", "other_sessions", "ignored", "uncounted")
    assert sum(o[k]["input"] for k in parts) == o["read"]["input"] == o["sum"]["input"]
    assert (o["other_sessions"]["api_calls"], o["ignored"]["api_calls"]) == (1, 2)
    p = lr["projects"]["p"]
    assert p["attributed_to_listed_orders"]["api_calls"] == p["attributed_to_orders"][
        "api_calls"]
    # the turn naming two orders is split: each gets half a call, the sums stay exact
    a = next(x for x in out["orders"] if x["order_id"] == "o-a")
    b = next(x for x in out["orders"] if x["order_id"] == "o-b")
    assert a["client_lead"]["usage"]["api_calls"] == 3.5  # z2, z3, y1 (its subagent), z4 / 2
    assert a["client_lead"]["subagents"]["usage"]["api_calls"] == 1
    assert b["client_lead"]["usage"]["api_calls"] == 0.5
    # a state from before the independent count: it starts from the buckets' sum
    del data["lead_usage"]["read"]
    assert leadcost.read(data, later + 1, settle_s=0, seen=leadcost.Seen())
    again = leadview.reconcile(data, prices.load(), ["p"], [])
    assert again is not None and again["overall"]["balanced"] is True
    # and a bucket that lost a call is caught
    data["lead_usage"]["ignored"]["p"]["by_model"][f.MODEL]["input"] += 1
    off = leadview.reconcile(data, prices.load(), ["p"], [])
    assert off is not None and off["overall"]["balanced"] is False


# -- 6. the existing report, unchanged for an order with no subagents --------------------------


def test_the_existing_report_fields_are_unchanged_golden(conn, tmp_path, cli):
    f.golden(conn, tmp_path)
    golden = json.loads((Path(__file__).parent / "golden" / "report-no-subagents.json")
                        .read_text())
    now = f.stable(_report(cli))

    def same(old: Any, new: Any, where: str) -> None:
        if isinstance(old, dict):
            assert isinstance(new, dict), where
            for k, v in old.items():  # every field main printed, with its value; new ones ok
                assert k in new, f"{where}.{k}"
                same(v, new[k], f"{where}.{k}")
        elif isinstance(old, list):
            assert isinstance(new, list) and len(old) == len(new), where
            for i, (a, b) in enumerate(zip(old, new, strict=True)):
                same(a, b, f"{where}[{i}]")
        else:
            assert old == new, where

    same(golden, now, "report")
    added_top = set(now) - set(golden)
    assert added_top == {"cost"}
