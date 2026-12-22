"""Tests for N-arm side-by-side scorecard (`exp_report` / `cluster exp report`)"""

import json
import re
import sqlite3
import statistics
from datetime import UTC, datetime
from typing import Any

import pytest

from cluster import db, events, exp_report, experiments, expfile, prices, schema, sessions
from cluster.cli import main
from cluster.errors import VerbError

SHA1 = "1" * 40
SHA2 = "2" * 40


def _make_usage(model: str, *, inp: int, out: int, cr: int, cw: int = 0,
                cw5: int = 0, cw1: int = 0, calls: int = 5) -> str:
    return json.dumps({
        "input": inp,
        "output": out,
        "cache_read": cr,
        "cache_write": cw,
        "cache_write_5m": cw5,
        "cache_write_1h": cw1,
        "api_calls": calls,
        "by_model": {
            model: {
                "input": inp,
                "output": out,
                "cache_read": cr,
                "cache_write": cw,
                "cache_write_5m": cw5,
                "cache_write_1h": cw1,
                "cache_write_unsplit": 0,
                "api_calls": calls,
            }
        },
    })


def _seed_arm_data(
    conn: sqlite3.Connection,
    *,
    exp_id: str,
    arm_name: str,
    order_id: str,
    vendor: str,
    model: str,
    t0: float,
    work_s: float,
    main_pr: int,
    synced_main_sha: str,
    inp: int,
    out: int,
    cr: int,
    cw: int = 0,
    calls: int = 10,
    human_esc: int = 0,
    human_wait: float = 0.0,
    internal_q: int = 0,
    stalls_n: int = 0,
    turn_rec: int = 0,
    guard_rules: list[str] | None = None,
    findings: list[int] | None = None,
    ci_red_task: int = 0,
    ci_red_final: int = 0,
    redrives: int = 0,
    reopens: int = 0,
    diff_stat: dict[str, Any] | None = None,
) -> None:
    """Populate realistic store rows & events for one experiment arm"""
    t_rel = t0 + 10.0
    t_fin = t_rel + work_s
    t_ready = t_fin + 30.0
    with db.write(conn):
        conn.execute(
            "UPDATE orders SET created_at = ?, released_at = ?, state = 'ready_for_main',"
            " main_pr = ?, synced_main_sha = ?, lead_respawns = 1, updated_at = ?"
            " WHERE order_id = ?",
            (t0, t_rel, main_pr, synced_main_sha, t_ready, order_id),
        )
        if diff_stat is not None:
            conn.execute(
                "UPDATE experiment_arms SET diff_stat_json = ? WHERE exp_id = ? AND arm_name = ?",
                (json.dumps(diff_stat), exp_id, arm_name),
            )
        # Cluster lifecycle events for phases.partition()
        events.append_for_order(conn, "cluster_state", order_id, ts=t_rel,
                                **{"from": "held", "to": "starting", "reason": "release"})
        events.append_for_order(conn, "cluster_state", order_id, ts=t_rel + 5.0,
                                **{"from": "starting", "to": "running", "reason": "started"})
        if ci_red_final:
            t_f1 = t_rel + work_s * 0.5
            events.append_for_order(conn, "cluster_state", order_id, ts=t_f1,
                                    **{"from": "running", "to": "finishing", "reason": "complete"})
            events.append_for_order(conn, "cluster_state", order_id, ts=t_f1 + 10.0,
                                    **{"from": "finishing", "to": "running", "reason": "ci_red"})
        events.append_for_order(conn, "cluster_state", order_id, ts=t_fin,
                                **{"from": "running", "to": "finishing", "reason": "complete"})
        events.append_for_order(conn, "cluster_state", order_id, ts=t_ready,
                                **{"from": "finishing", "to": "ready_for_main", "reason": "green"})

        # Sessions (lead + worker + reviewer + an abandoned session with respawns=-1)
        lead_sid = f"s-lead-{arm_name}"
        work_sid = f"s-work-{arm_name}"
        rev_sid = f"s-rev-{arm_name}"
        ab_sid = f"s-ab-{arm_name}"
        u_lead = _make_usage(model, inp=inp // 3, out=out // 3, cr=cr // 3, cw=cw // 3,
                             cw5=cw // 3, calls=max(1, calls // 3))
        u_work = _make_usage(model, inp=inp - inp // 3, out=out - out // 3, cr=cr - cr // 3,
                             cw=cw - cw // 3, cw5=cw - cw // 3, calls=calls - max(1, calls // 3))
        for sid, role, usage, respawns, created in [
            (lead_sid, "lead", u_lead, 0, t_rel + 5.0),
            (work_sid, "worker", u_work, 2, t_rel + 10.0),
            (rev_sid, "reviewer", None, 0, t_rel + 40.0),
            (ab_sid, "worker", None, sessions.ABANDONED, t_rel + 12.0),
        ]:
            conn.execute(
                "INSERT INTO sessions (session_id, name, order_id, role, state, usage, model,"
                " respawns, created_at, vendor) VALUES (?, ?, ?, ?, 'ended', ?, ?, ?, ?, ?)",
                (sid, f"{order_id}-{sid}", order_id, role, usage, model, respawns, created,
                 vendor),
            )
            events.append_for_order(conn, "session", order_id, ts=created,
                                    session_id=sid, role=role, state="working")
        events.append_for_order(conn, "session", order_id, ts=t_rel + 20.0,
                                session_id=work_sid, role="worker", state="working",
                                reason="resumed")

        # Tasks
        tid = f"t-{arm_name}-1"
        conn.execute(
            "INSERT INTO tasks (task_id, order_id, kind, title, brief, state, pr, created_at,"
            " updated_at) VALUES (?, ?, 'work', 'Task 1', 'Do it', 'integrated', ?, ?, ?)",
            (tid, order_id, 100 + main_pr, t_rel + 10.0, t_fin - 5.0),
        )
        for _ in range(reopens):
            events.append_for_order(conn, "reopen", order_id, ts=t_rel + 25.0,
                                    task_id=tid, phase="requested")
            events.append_for_order(conn, "reopen", order_id, ts=t_rel + 26.0,
                                    task_id=tid, phase="resumed")

        # Internal PR + reviews + findings + CI-red repairs + redrives
        pr_num = 100 + main_pr
        conn.execute(
            "INSERT INTO prs (order_id, number, task_id, base, state, created_at, updated_at)"
            " VALUES (?, ?, ?, 'cluster/k-x', 'merged', ?, ?)",
            (order_id, pr_num, tid, t_rel + 30.0, t_fin - 5.0),
        )
        f_list = findings or []
        for idx, fcount in enumerate(f_list):
            verdict = "pass" if idx == len(f_list) - 1 else "fail"
            v_ts = t_rel + 45.0 + idx * 15.0
            conn.execute(
                "INSERT INTO commands (command_id, verb, issuer, order_id, mode, args, args_hash,"
                " state, created_at, applied_at) VALUES (?, 'review', ?, ?, 'S', ?, 'h',"
                " 'applied', ?, ?)",
                (f"cmd-rev-{arm_name}-{idx}", rev_sid, order_id,
                 json.dumps({"pr": pr_num, "verdict": verdict, "findings": fcount}), v_ts, v_ts),
            )
        for idx in range(ci_red_task):
            events.append_for_order(
                conn, "task_state", order_id, ts=t_rel + 32.0 + idx * 2.0,
                task_id=tid, pr=pr_num, reason="ci_red", **{"from": "in_queue", "to": "repair"},
            )
            events.append_for_order(
                conn, "task_state", order_id, ts=t_rel + 33.0 + idx * 2.0,
                task_id=tid, pr=pr_num, reason="delivered",
                **{"from": "repair", "to": "in_queue"},
            )
        for idx in range(redrives):
            events.append_for_order(
                conn, "review_redrive", order_id, ts=t_rel + 42.0 + idx, pr=pr_num,
            )

        # Questions (human escalations + internal questions)
        for idx in range(human_esc):
            q_ts = t_rel + 15.0 + idx * 5.0
            ans_ts = q_ts + (human_wait / human_esc)
            conn.execute(
                "INSERT INTO questions (question_id, order_id, asker_session_id, owner, level,"
                " text, state, answer, answered_by, answered_at, created_at)"
                " VALUES (?, ?, ?, 'client', 1, 'Need input', 'answered', 'Yes', 'client', ?, ?)",
                (f"q-h-{arm_name}-{idx}", order_id, lead_sid, ans_ts, q_ts),
            )
        for idx in range(internal_q):
            q_ts = t_rel + 18.0 + idx * 5.0
            conn.execute(
                "INSERT INTO questions (question_id, order_id, asker_session_id, owner, level,"
                " text, state, answer, answered_by, answered_at, created_at)"
                " VALUES (?, ?, ?, ?, 1, 'Worker Q', 'answered', 'Done', ?, ?, ?)",
                (f"q-i-{arm_name}-{idx}", order_id, work_sid, lead_sid, lead_sid, q_ts + 4.0, q_ts),
            )

        # Stalls, turn recoveries, guard refusals (place worker stall inside work phase)
        for idx in range(stalls_n):
            s_ts = t_rel + 20.0 + idx * 10.0
            events.append_for_order(conn, "stalled", order_id, ts=s_ts,
                                    session_id=work_sid, role="worker", reason="stalled")
            events.append_for_order(conn, "stall_cleared", order_id, ts=s_ts + 5.0,
                                    session_id=work_sid, since=s_ts, until=s_ts + 5.0)
        for idx in range(turn_rec):
            events.append_for_order(conn, "turn_recovery", order_id, ts=t_rel + 60.0 + idx,
                                    session_id=work_sid)
        for idx, rule in enumerate(guard_rules or []):
            events.append_for_order(conn, "guard_refused", order_id, ts=t_rel + 65.0 + idx,
                                    rule=rule)


def _seed_judgement(conn: sqlite3.Connection, exp_id: str, judgement_id: str,
                    ranking: list[str], scores_by_arm: dict[str, dict[str, Any]],
                    rationale: str, *, judge_session_id: str = "s-judge-1",
                    judge_model: str = "claude-opus-4-6",
                    judge_vendor: str = "claude", now: float = 2000.0) -> None:
    label_map = {chr(ord("A") + i): name for i, name in enumerate(ranking)}
    with db.write(conn):
        # Judge session uses order_id = exp_id (isolated from every arm's order_id!)
        conn.execute(
            "INSERT INTO sessions (session_id, name, order_id, role, state, usage, model,"
            " respawns, created_at, vendor) VALUES (?, ?, ?, 'reviewer', 'ended', ?, ?, 0, ?, ?)",
            (
                judge_session_id, f"judge-{judgement_id}", exp_id,
                _make_usage(judge_model, inp=500_000, out=100_000, cr=0, cw=0, calls=4),
                judge_model, now - 30.0, judge_vendor,
            ),
        )
        conn.execute(
            "INSERT INTO experiment_judgements (judgement_id, exp_id, session_id, judge_vendor,"
            " judge_model, judge_effort, seed, label_map_json, state, winner_arm, ranking_json,"
            " scores_json, raw_json, error, created_at, completed_at)"
            " VALUES (?, ?, ?, ?, ?, 'high', 42, ?, 'completed', ?, ?, ?, ?, NULL, ?, ?)",
            (
                judgement_id, exp_id, judge_session_id, judge_vendor, judge_model,
                json.dumps(label_map), ranking[0], json.dumps(ranking),
                json.dumps({"arms": scores_by_arm, "ranking": ranking, "winner": ranking[0],
                            "rationale": rationale}),
                json.dumps({"rationale": rationale}), now - 30.0, now,
            ),
        )


def test_3arm_scorecard_all_sections_deltas_judge_isolation_and_renderers(tmp_path, conn, cli,
                                                                        capsys):
    spec = expfile.parse({
        "exp_id": "exp-3col",
        "kind": "feature",
        "project": "demo",
        "repo": "owner/demo",
        "default_branch": "main",
        "title": "3-Arm Full Scorecard",
        "brief": "Implement feature Z.",
        "test_cmd": "uv run pytest",
        "arms": {
            "base": {
                "vendor": "claude", "model": "claude-sonnet-4-6", "effort": "high",
                "harness_label": "default@1", "subclusters": {"worker": False},
            },
            "sub": {
                "vendor": "claude", "model": "claude-sonnet-4-6", "effort": "high",
                "harness_label": "default@1+sub", "subclusters": {"worker": True},
            },
            "agy-arm": {
                "vendor": "agy", "model": "gemini-2.5-pro", "effort": "high",
                "harness_label": "agy-g25p", "subclusters": {"worker": True},
            },
        },
    }, tmp_path)
    experiments.push(conn, spec, base_sha=SHA1, now=1000.0)

    _seed_arm_data(
        conn, exp_id="exp-3col", arm_name="base", order_id="exp-3col--base",
        vendor="claude", model="claude-sonnet-4-6", t0=1000.0, work_s=300.0,
        main_pr=101, synced_main_sha=SHA1, inp=200_000, out=50_000, cr=800_000, cw=100_000,
        calls=20, human_esc=2, human_wait=120.0, internal_q=1, stalls_n=1, turn_rec=0,
        guard_rules=["outside_tree", "outside_tree"], findings=[3, 0], ci_red_task=1,
        ci_red_final=1, redrives=1, reopens=1,
        diff_stat={"files_changed": 5, "insertions": 200, "deletions": 20},
    )
    _seed_arm_data(
        conn, exp_id="exp-3col", arm_name="sub", order_id="exp-3col--sub",
        vendor="claude", model="claude-sonnet-4-6", t0=1000.0, work_s=180.0,
        main_pr=102, synced_main_sha=SHA2, inp=100_000, out=30_000, cr=900_000, cw=50_000,
        calls=12, human_esc=0, human_wait=0.0, internal_q=2, stalls_n=0, turn_rec=0,
        guard_rules=[], findings=[0], ci_red_task=0, ci_red_final=0, redrives=0, reopens=0,
        diff_stat={"files_changed": 4, "insertions": 150, "deletions": 10},
    )
    _seed_arm_data(
        conn, exp_id="exp-3col", arm_name="agy-arm", order_id="exp-3col--agy-arm",
        vendor="agy", model="gemini-2.5-pro", t0=1000.0, work_s=240.0,
        main_pr=103, synced_main_sha=SHA1, inp=400_000, out=80_000, cr=600_000, cw=0,
        calls=8, human_esc=1, human_wait=45.0, internal_q=0, stalls_n=0, turn_rec=2,
        guard_rules=["push_default"], findings=[1, 0], ci_red_task=0, ci_red_final=0, redrives=0,
        reopens=0, diff_stat={"files_changed": 6, "insertions": 220, "deletions": 30},
    )

    _seed_judgement(
        conn, "exp-3col", "j-0001",
        ranking=["sub", "agy-arm", "base"],
        scores_by_arm={
            "sub": {
                "scores": {"correctness": 5, "completeness": 5, "architecture": 5, "tests": 5,
                           "diff_hygiene": 4},
                "external_bugs": [],
                "summary": "Clean and complete.",
            },
            "agy-arm": {
                "scores": {"correctness": 4, "completeness": 4, "architecture": 4, "tests": 4,
                           "diff_hygiene": 4},
                "external_bugs": [{"severity": "minor", "file": "a.py", "line": 10,
                                   "description": "Minor style issue"}],
                "summary": "Solid.",
            },
            "base": {
                "scores": {"correctness": 4, "completeness": 3, "architecture": 4, "tests": 3,
                           "diff_hygiene": 3},
                "external_bugs": [
                    {"severity": "blocker", "file": "b.py", "line": 22, "description": "Crash"},
                    {"severity": "major", "file": "b.py", "line": 44, "description": "Leak"},
                ],
                "summary": "Two bugs.",
            },
        },
        rationale="sub has zero bugs and highest rubric mean.",
        now=2000.0,
    )

    table = prices.load()
    sc = exp_report.build_scorecard(conn, "exp-3col", table=table, now=2000.0)
    assert sc["ok"] is True
    assert sc["arm_count"] == 3
    assert sc["baseline_arm"] == "base"
    assert [a["arm_name"] for a in sc["arms"]] == ["base", "sub", "agy-arm"]

    a0, a1, a2 = sc["arms"]

    # Section 0: Profile & Harness
    assert a0["profile"]["main_moved"] is False
    assert a1["profile"]["main_moved"] is True
    assert a0["profile"]["harness_label"] == "default@1"
    assert len(a0["profile"]["bundle_hash_short"]) == 12
    assert a2["profile"]["vendor"] == "agy"

    # Section 1: Cost & Tokens (and E12 judge cost isolation!)
    assert a0["cost"]["usd_total"] is not None and a0["cost"]["usd_total"] > 0
    assert a1["cost"]["usd_total"] is not None and a1["cost"]["usd_total"] < a0["cost"]["usd_total"]
    assert a2["cost"]["usd_total"] is not None and a2["cost"]["usd_total"] > 0
    assert a0["cost"]["usage_unit"] == "api_calls"
    assert a2["cost"]["usage_unit"] == "turns"
    assert a2["cost"]["subagents_folded"] is True
    assert a0["cost"]["subagents_folded"] is False

    # Verify judge session cost is isolated in judgements[0], NOT in any arm's cost
    assert len(sc["judgements"]) == 1
    j0 = sc["judgements"][0]
    assert j0["cost_usd"] is not None and j0["cost_usd"] > 0
    assert j0["usage"]["input"] == 500_000
    assert a0["cost"]["tokens_by_class"]["input"] == 200_000
    assert a1["cost"]["tokens_by_class"]["input"] == 100_000
    assert a2["cost"]["tokens_by_class"]["input"] == 400_000

    # Section 2: Autonomy & Clarifications
    assert a0["autonomy"]["human_escalations"] == 2
    assert a0["autonomy"]["human_wait_s"] == 120.0
    assert a0["autonomy"]["internal_questions"] == 1
    assert a0["autonomy"]["stalls"]["count"] == 1
    assert a0["autonomy"]["stalls"]["stalled_s"] == 5.0
    assert a0["autonomy"]["guard_refusals"] == {"total": 2, "by_rule": {"outside_tree": 2}}
    assert a2["autonomy"]["turn_recoveries"] == 2

    # Section 3: Velocity & Turns
    assert a0["velocity"]["sessions_total"] == 4
    assert a0["velocity"]["resumes"] == 1
    # 2 worker respawns + 1 lead_respawns (ABANDONED = -1 ignored)
    assert a0["velocity"]["respawns"] == 3
    assert a0["velocity"]["tasks"] == {
        "created": 1, "integrated": 1, "failed": 0, "cancelled": 0, "reopened": 1
    }
    assert set(a0["velocity"]["phases"]) == {
        "held", "work", "review", "review_repair", "ci_repair",
        "finishing", "waiting_on_orders", "waiting_for_merge",
    }

    # Section 4: Internal Quality
    assert a0["quality"]["internal_prs"] == 1
    assert a0["quality"]["review_rounds"] == 2
    assert a0["quality"]["first_pass_rate"] == 0.0
    assert a1["quality"]["first_pass_rate"] == 1.0
    assert a0["quality"]["internal_findings"] == 3
    assert a0["quality"]["ci_red_repairs"] == 2  # 1 task + 1 final
    assert a0["quality"]["review_redrives"] == 1
    assert a0["quality"]["final_diff_stat"] == {
        "files_changed": 5, "insertions": 200, "deletions": 20
    }

    # Section 5: External Blind Judge
    assert a1["judge"]["rank"] == 1 and a1["judge"]["is_winner"] is True
    assert a1["judge"]["rubric"]["mean"] == 4.8
    assert a1["judge"]["external_bugs"]["total"] == 0
    assert a0["judge"]["rank"] == 3
    assert a0["judge"]["external_bugs"]["blocker"] == 1
    assert a0["judge"]["external_bugs"]["major"] == 1

    # Deltas against default baseline (arm 0 = base)
    assert a0["deltas"]["human_escalations"] == 0
    assert a1["deltas"]["human_escalations"] == -2
    assert a1["deltas"]["usd_total"] < 0
    assert a1["deltas"]["judge_mean_score"] == round(4.8 - 3.4, 2)

    # --baseline override (use sub as baseline)
    sc_sub = exp_report.build_scorecard(conn, "exp-3col", baseline="sub", table=table, now=2000.0)
    assert sc_sub["baseline_arm"] == "sub"
    sub_a0, sub_a1, _sub_a2 = sc_sub["arms"]
    assert sub_a1["deltas"]["human_escalations"] == 0
    assert sub_a0["deltas"]["human_escalations"] == 2
    assert sub_a0["deltas"]["usd_total"] > 0

    # Invalid --baseline raises unknown_arm
    with pytest.raises(VerbError) as exc:
        exp_report.build_scorecard(conn, "exp-3col", baseline="no-such-arm")
    assert exc.value.error == "unknown_arm"

    # Renderers: CLI JSON, CLI text, and GFM Markdown
    code, cli_json = cli("exp", "report", "exp-3col", "--baseline", "sub")
    assert code == 0 and cli_json["baseline_arm"] == "sub"

    capsys.readouterr()
    assert main(["exp", "report", "exp-3col"]) == 0
    txt = capsys.readouterr().out
    for heading in (
        "[0. Profile & Harness]", "[1. Cost & Tokens]", "[2. Autonomy & Clarifications]",
        "[3. Velocity & Turns]", "[4. Internal Quality]",
        "[5. External Final-PR Review (Blind Judge)]",
    ):
        assert heading in txt
    assert "base*" in txt and "sub" in txt and "agy-arm" in txt
    assert "isolated from arm costs" in txt

    capsys.readouterr()
    assert main(["exp", "report", "exp-3col", "--markdown"]) == 0
    md = capsys.readouterr().out
    assert "# Experiment `exp-3col`:" in md
    assert "| Metric | `base*` | `sub` | `agy-arm` |" in md
    assert "## 5. External Final-PR Review (Blind Judge)" in md

    # --json and --markdown together is refused cleanly
    capsys.readouterr()
    assert main(["exp", "report", "exp-3col", "--json", "--markdown"]) == 2


def test_2arm_missing_values_and_v4_fallback(tmp_path, conn):
    # 2-arm held experiment with zero usage, zero judgements, no diff_stat -> None / "-"
    spec = expfile.parse({
        "exp_id": "exp-empty",
        "kind": "investigation",
        "project": "demo",
        "repo": "owner/demo",
        "default_branch": "main",
        "title": "Empty 2-Arm",
        "brief": "Investigate Y.",
        "test_cmd": "pytest",
        "arms": {"left": {}, "right": {}},
    }, tmp_path)
    experiments.push(conn, spec, base_sha=SHA1, now=1000.0)
    sc = exp_report.build_scorecard(conn, "exp-empty", now=1060.0)
    assert sc["arm_count"] == 2
    assert sc["latest_judgement"] is None
    assert sc["judgements"] == []
    for arm in sc["arms"]:
        assert arm["cost"]["usd_total"] is None
        assert arm["cost"]["cache_hit_rate"] is None
        assert arm["quality"]["first_pass_rate"] is None
        assert arm["quality"]["final_diff_stat"] is None
        assert arm["judge"] is None
    txt = exp_report.render_text(sc)
    assert "left*" in txt and "right" in txt
    md = exp_report.render_markdown(sc)
    assert "| Metric | `left*` | `right` |" in md

    # V4 store (no experiments tables)
    v4 = sqlite3.connect(":memory:", isolation_level=None)
    v4.row_factory = sqlite3.Row
    for ver in (1, 2, 3, 4):
        for stmt in schema.MIGRATIONS[ver]:
            v4.execute(stmt)
    v4.execute("INSERT INTO meta (key, value) VALUES ('schema_version', '4')")
    assert exp_report.list_scorecards(v4) == []
    with pytest.raises(VerbError) as exc:
        exp_report.build_scorecard(v4, "exp-empty")
    assert exc.value.error == "unknown_experiment"
    v4.close()


def test_parse_since():
    now = datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC).timestamp()

    assert exp_report.parse_since(None, now=now) is None
    assert exp_report.parse_since("24h", now=now) == now - 24 * 3600.0
    assert exp_report.parse_since("7d", now=now) == now - 7 * 86400.0
    assert exp_report.parse_since("30d", now=now) == now - 30 * 86400.0
    assert exp_report.parse_since("2w", now=now) == now - 14 * 86400.0

    expected_iso = datetime(2026, 12, 1, 0, 0, 0, tzinfo=UTC).timestamp()
    assert exp_report.parse_since("2026-12-01", now=now) == expected_iso

    for bad in ("0d", "-5d", "foo", "2026-13-40", "", "0h"):
        with pytest.raises(VerbError) as exc:
            exp_report.parse_since(bad, now=now)
        assert exc.value.error == "bad_args", f"expected bad_args for {bad!r}"


def _push_summary_exp(
    conn: sqlite3.Connection,
    tmp_path: Any,
    *,
    exp_id: str,
    project: str,
    title: str,
    created_at: float,
    arms: dict[str, dict[str, Any]],
    state: str,
    winner_arm: str | None = None,
    decided_at: float | None = None,
) -> None:
    spec = expfile.parse({
        "exp_id": exp_id,
        "kind": "feature",
        "project": project,
        "repo": f"owner/{project}",
        "default_branch": "main",
        "title": title,
        "brief": f"Brief for {exp_id}.",
        "test_cmd": "uv run pytest",
        "arms": arms,
    }, tmp_path)
    experiments.push(conn, spec, base_sha=SHA1, now=created_at)
    with db.write(conn):
        conn.execute(
            "UPDATE experiments SET state = ?, winner_arm = ?, decided_at = ?,"
            " created_at = ?, updated_at = ? WHERE exp_id = ?",
            (state, winner_arm, decided_at, created_at, created_at + 100.0, exp_id),
        )


def test_build_summary_multi_experiment_filters_and_renderers(tmp_path, conn):
    now = datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC).timestamp()
    day = 86400.0
    table = prices.load()

    p_agy = {
        "vendor": "agy",
        "model": "gemini-2.5-pro",
        "effort": "medium",
        "harness_label": "h-agy",
        "subclusters": {"worker": True},
    }
    p_sub = {
        "vendor": "claude",
        "model": "claude-sonnet-4-6",
        "effort": "high",
        "harness_label": "h-sub",
        "subclusters": {"worker": True, "integrator": True},
    }
    p_aaa = {
        "vendor": "claude",
        "model": "claude-sonnet-4-6",
        "effort": "high",
        "harness_label": "h-aaa",
        "subclusters": {"worker": False},
    }
    p_base = {
        "vendor": "claude",
        "model": "claude-sonnet-4-6",
        "effort": "high",
        "harness_label": "h-base",
        "subclusters": {"worker": False},
    }
    p_raw = {
        "vendor": "claude",
        "model": "unpriced-local",
        "effort": "low",
        "harness_label": "h-raw",
        "subclusters": {},
    }

    sig_agy = "agy/gemini-2.5-pro/medium | h-agy | sub:worker"
    sig_sub = "claude/claude-sonnet-4-6/high | h-sub | sub:integrator,worker"
    sig_aaa = "claude/claude-sonnet-4-6/high | h-aaa | sub:none"
    sig_base = "claude/claude-sonnet-4-6/high | h-base | sub:none"
    sig_raw = "claude/unpriced-local/low | h-raw | sub:none"

    # Exp 1: decided (proj-a, 10 days ago -> 2026-12-10 12:00 UTC), winner = e1-agy
    t1 = now - 10 * day
    _push_summary_exp(
        conn, tmp_path, exp_id="exp-s1", project="proj-a", title="Exp 1",
        created_at=t1, state="decided", winner_arm="e1-agy", decided_at=t1 + 3600.0,
        arms={"e1-agy": p_agy, "e1-sub": p_sub, "e1-aaa": p_aaa, "e1-base": p_base},
    )
    _seed_arm_data(
        conn, exp_id="exp-s1", arm_name="e1-agy", order_id="exp-s1--e1-agy",
        vendor="agy", model="gemini-2.5-pro", t0=t1, work_s=210.0, main_pr=201,
        synced_main_sha=SHA1, inp=300_000, out=60_000, cr=200_000, calls=10, findings=[0],
    )
    _seed_arm_data(
        conn, exp_id="exp-s1", arm_name="e1-sub", order_id="exp-s1--e1-sub",
        vendor="claude", model="claude-sonnet-4-6", t0=t1, work_s=180.0, main_pr=202,
        synced_main_sha=SHA1, inp=100_000, out=30_000, cr=500_000, calls=12, findings=[1, 0],
    )
    _seed_arm_data(
        conn, exp_id="exp-s1", arm_name="e1-aaa", order_id="exp-s1--e1-aaa",
        vendor="claude", model="claude-sonnet-4-6", t0=t1, work_s=270.0, main_pr=203,
        synced_main_sha=SHA1, inp=180_000, out=45_000, cr=350_000, calls=18, findings=[2, 0],
    )
    _seed_arm_data(
        conn, exp_id="exp-s1", arm_name="e1-base", order_id="exp-s1--e1-base",
        vendor="claude", model="claude-sonnet-4-6", t0=t1, work_s=300.0, main_pr=204,
        synced_main_sha=SHA1, inp=200_000, out=50_000, cr=400_000, calls=20, findings=[3, 0],
    )
    _seed_judgement(
        conn, "exp-s1", "j-s1",
        ranking=["e1-agy", "e1-sub", "e1-aaa", "e1-base"],
        scores_by_arm={
            "e1-agy": {
                "scores": {"correctness": 5, "completeness": 5, "architecture": 4,
                           "tests": 5, "diff_hygiene": 5},
                "external_bugs": [],
                "summary": "Best.",
            },
            "e1-sub": {
                "scores": {"correctness": 4, "completeness": 4, "architecture": 4,
                           "tests": 4, "diff_hygiene": 4},
                "external_bugs": [{"severity": "minor", "file": "a.py", "line": 1,
                                   "description": "Nit"}],
                "summary": "Good.",
            },
            "e1-aaa": {
                "scores": {"correctness": 4, "completeness": 3, "architecture": 4,
                           "tests": 3, "diff_hygiene": 4},
                "external_bugs": [{"severity": "major", "file": "b.py", "line": 2,
                                   "description": "Edge case"}],
                "summary": "Fair.",
            },
            "e1-base": {
                "scores": {"correctness": 3, "completeness": 3, "architecture": 4,
                           "tests": 3, "diff_hygiene": 4},
                "external_bugs": [
                    {"severity": "blocker", "file": "c.py", "line": 3, "description": "Crash"},
                    {"severity": "major", "file": "c.py", "line": 9, "description": "Leak"},
                ],
                "summary": "Bugs.",
            },
        },
        rationale="e1-agy wins cleanly.",
        judge_session_id="s-judge-s1",
        now=t1 + 1800.0,
    )

    # Exp 2: running (proj-a, 3 days ago -> 2026-12-17 12:00 UTC), judged but not yet decided
    t2 = now - 3 * day
    _push_summary_exp(
        conn, tmp_path, exp_id="exp-s2", project="proj-a", title="Exp 2",
        created_at=t2, state="running",
        arms={"e2-sub": p_sub, "e2-agy": p_agy, "e2-base": p_base},
    )
    _seed_arm_data(
        conn, exp_id="exp-s2", arm_name="e2-sub", order_id="exp-s2--e2-sub",
        vendor="claude", model="claude-sonnet-4-6", t0=t2, work_s=120.0, main_pr=211,
        synced_main_sha=SHA1, inp=80_000, out=20_000, cr=300_000, calls=8, findings=[0],
    )
    _seed_arm_data(
        conn, exp_id="exp-s2", arm_name="e2-agy", order_id="exp-s2--e2-agy",
        vendor="agy", model="gemini-2.5-pro", t0=t2, work_s=270.0, main_pr=212,
        synced_main_sha=SHA1, inp=400_000, out=80_000, cr=300_000, calls=14, findings=[2, 0],
    )
    _seed_arm_data(
        conn, exp_id="exp-s2", arm_name="e2-base", order_id="exp-s2--e2-base",
        vendor="claude", model="claude-sonnet-4-6", t0=t2, work_s=360.0, main_pr=213,
        synced_main_sha=SHA1, inp=260_000, out=70_000, cr=500_000, calls=26, findings=[5, 0],
    )
    _seed_judgement(
        conn, "exp-s2", "j-s2",
        ranking=["e2-sub", "e2-base", "e2-agy"],
        scores_by_arm={
            "e2-sub": {
                "scores": {"correctness": 5, "completeness": 5, "architecture": 5,
                           "tests": 5, "diff_hygiene": 5},
                "external_bugs": [],
                "summary": "Perfect.",
            },
            "e2-base": {
                "scores": {"correctness": 4, "completeness": 4, "architecture": 4,
                           "tests": 4, "diff_hygiene": 3},
                "external_bugs": [{"severity": "minor", "file": "d.py", "line": 5,
                                   "description": "Style"}],
                "summary": "Solid.",
            },
            "e2-agy": {
                "scores": {"correctness": 4, "completeness": 3, "architecture": 4,
                           "tests": 3, "diff_hygiene": 4},
                "external_bugs": [
                    {"severity": "major", "file": "e.py", "line": 1, "description": "Bug 1"},
                    {"severity": "minor", "file": "e.py", "line": 8, "description": "Bug 2"},
                ],
                "summary": "Two issues.",
            },
        },
        rationale="e2-sub is spotless.",
        judge_session_id="s-judge-s2",
        now=t2 + 1800.0,
    )

    # Exp 3: cancelled (proj-b, 2 days ago -> 2026-12-18 12:00 UTC), no judgement
    t3 = now - 2 * day
    _push_summary_exp(
        conn, tmp_path, exp_id="exp-s3", project="proj-b", title="Exp 3",
        created_at=t3, state="cancelled",
        arms={"e3-sub": p_sub, "e3-aaa": p_aaa},
    )
    _seed_arm_data(
        conn, exp_id="exp-s3", arm_name="e3-sub", order_id="exp-s3--e3-sub",
        vendor="claude", model="claude-sonnet-4-6", t0=t3, work_s=240.0, main_pr=221,
        synced_main_sha=SHA1, inp=150_000, out=40_000, cr=600_000, calls=16, findings=[0],
    )
    _seed_arm_data(
        conn, exp_id="exp-s3", arm_name="e3-aaa", order_id="exp-s3--e3-aaa",
        vendor="claude", model="claude-sonnet-4-6", t0=t3, work_s=330.0, main_pr=222,
        synced_main_sha=SHA1, inp=220_000, out=55_000, cr=450_000, calls=22, findings=[4, 0],
    )

    # Exp 4: held (proj-b, 1 day ago -> 2026-12-19 12:00 UTC), unpriced & unjudged
    t4 = now - 1 * day
    _push_summary_exp(
        conn, tmp_path, exp_id="exp-s4", project="proj-b", title="Exp 4",
        created_at=t4, state="held",
        arms={"e4-raw-a": p_raw, "e4-raw-b": p_raw},
    )

    # Reference per-arm scorecards for exact USD and working_s ground truth
    scs = {
        eid: exp_report.build_scorecard(conn, eid, table=table, now=now)
        for eid in ("exp-s1", "exp-s2", "exp-s3", "exp-s4")
    }
    arms_by_name = {
        arm["arm_name"]: arm for sc in scs.values() for arm in sc["arms"]
    }
    expected_arm_usd = round(
        sum(
            a["cost"]["usd_total"]
            for a in arms_by_name.values()
            if a["cost"]["usd_total"] is not None
        ),
        4,
    )
    expected_judge_usd = round(
        sum(
            j["cost_usd"]
            for sc in scs.values()
            for j in sc["judgements"]
            if j["cost_usd"] is not None
        ),
        4,
    )

    summary = exp_report.build_summary(conn, table=table, now=now)
    assert summary["ok"] is True
    assert summary["since"] is None
    assert summary["since_ts"] is None
    assert summary["project"] is None
    assert summary["as_of"] == now

    # Exact totals
    assert summary["totals"] == {
        "experiments_total": 4,
        "experiments_decided": 1,
        "experiments_running": 1,
        "experiments_held": 1,
        "experiments_cancelled": 1,
        "arms_total": 11,
        "arms_usd_measured": 9,
        "judgements_completed": 2,
        "total_arm_usd": expected_arm_usd,
        "total_judge_usd": expected_judge_usd,
    }

    # Exact deterministic sorting: (-win_rate_or_neg1, -runs, signature)
    # 1. sig_agy:  win_rate=1.0, runs=2
    # 2. sig_sub:  win_rate=0.0, runs=3 (beats sig_aaa & sig_base on -runs)
    # 3. sig_aaa:  win_rate=0.0, runs=2 (beats sig_base alphabetically on signature)
    # 4. sig_base: win_rate=0.0, runs=2
    # 5. sig_raw:  win_rate=None, runs=2 (maps to -(-1.0) = 1.0 -> sorted last)
    assert [p["signature"] for p in summary["profiles"]] == [
        sig_agy, sig_sub, sig_aaa, sig_base, sig_raw,
    ]
    by_sig = {p["signature"]: p for p in summary["profiles"]}

    # Per-profile counts, win rates, and exact medians for sig_sub (odd runs=3, even judge_runs=2)
    sub_p = by_sig[sig_sub]
    assert sub_p["subclusters"] == "integrator,worker"
    assert sub_p["runs"] == 3
    assert sub_p["decided_runs"] == 1
    assert sub_p["wins"] == 0
    assert sub_p["win_rate"] == 0.0
    assert sub_p["judge_runs"] == 2
    assert sub_p["judge_wins"] == 1
    assert sub_p["judge_win_rate"] == 0.5
    sub_arms = [arms_by_name[n] for n in ("e1-sub", "e2-sub", "e3-sub")]
    assert sub_p["median_usd"] == round(
        statistics.median([a["cost"]["usd_total"] for a in sub_arms]), 4
    )
    assert sub_p["median_working_s"] == round(
        statistics.median([a["velocity"]["working_s"] for a in sub_arms]), 1
    )
    assert sub_p["median_turns"] == round(statistics.median([12, 8, 16]), 2)
    assert sub_p["median_first_pass_rate"] == round(statistics.median([0.0, 1.0, 1.0]), 4)
    assert sub_p["median_internal_findings"] == round(statistics.median([1, 0, 0]), 2)
    assert sub_p["median_external_bugs"] == round(statistics.median([1, 0]), 2)
    assert sub_p["median_judge_score"] == round(statistics.median([4.0, 5.0]), 2)

    # Per-profile counts, win rates, and exact medians for sig_agy (even runs=2, even judge_runs=2)
    agy_p = by_sig[sig_agy]
    assert agy_p["subclusters"] == "worker"
    assert agy_p["runs"] == 2
    assert agy_p["decided_runs"] == 1
    assert agy_p["wins"] == 1
    assert agy_p["win_rate"] == 1.0
    assert agy_p["judge_runs"] == 2
    assert agy_p["judge_wins"] == 1
    assert agy_p["judge_win_rate"] == 0.5
    agy_arms = [arms_by_name[n] for n in ("e1-agy", "e2-agy")]
    assert agy_p["median_usd"] == round(
        statistics.median([a["cost"]["usd_total"] for a in agy_arms]), 4
    )
    assert agy_p["median_working_s"] == round(
        statistics.median([a["velocity"]["working_s"] for a in agy_arms]), 1
    )
    assert agy_p["median_turns"] == round(statistics.median([10, 14]), 2)
    assert agy_p["median_first_pass_rate"] == round(statistics.median([1.0, 0.0]), 4)
    assert agy_p["median_internal_findings"] == round(statistics.median([0, 2]), 2)
    assert agy_p["median_external_bugs"] == round(statistics.median([0, 2]), 2)
    assert agy_p["median_judge_score"] == round(statistics.median([4.8, 3.6]), 2)

    # Unpriced / unjudged profile: None medians where zero measured observations exist
    raw_p = by_sig[sig_raw]
    assert raw_p["subclusters"] == "none"
    assert raw_p["runs"] == 2
    assert raw_p["decided_runs"] == 0
    assert raw_p["wins"] == 0
    assert raw_p["win_rate"] is None
    assert raw_p["judge_runs"] == 0
    assert raw_p["judge_wins"] == 0
    assert raw_p["judge_win_rate"] is None
    assert raw_p["median_usd"] is None
    assert raw_p["median_first_pass_rate"] is None
    assert raw_p["median_external_bugs"] is None
    assert raw_p["median_judge_score"] is None

    # --since relative window ("7d" excludes exp-s1 from 10 days ago)
    s_7d = exp_report.build_summary(conn, since="7d", table=table, now=now)
    assert s_7d["since"] == "7d"
    assert s_7d["since_ts"] == now - 7 * day
    assert s_7d["totals"]["experiments_total"] == 3
    assert s_7d["totals"]["experiments_decided"] == 0
    assert s_7d["totals"]["experiments_running"] == 1
    assert s_7d["totals"]["experiments_cancelled"] == 1
    assert s_7d["totals"]["experiments_held"] == 1
    assert s_7d["totals"]["arms_total"] == 7
    assert s_7d["totals"]["judgements_completed"] == 1

    # --since ISO date ("2026-12-18" excludes exp-s1 and exp-s2)
    s_iso = exp_report.build_summary(conn, since="2026-12-18", table=table, now=now)
    assert s_iso["since_ts"] == datetime(2026, 12, 18, 0, 0, 0, tzinfo=UTC).timestamp()
    assert s_iso["totals"]["experiments_total"] == 2
    assert s_iso["totals"]["experiments_cancelled"] == 1
    assert s_iso["totals"]["experiments_held"] == 1
    assert s_iso["totals"]["arms_total"] == 4
    assert s_iso["totals"]["judgements_completed"] == 0
    assert s_iso["totals"]["total_judge_usd"] is None

    # --project filtering
    s_proj_a = exp_report.build_summary(conn, project="proj-a", table=table, now=now)
    assert s_proj_a["project"] == "proj-a"
    assert s_proj_a["totals"]["experiments_total"] == 2
    assert s_proj_a["totals"]["experiments_decided"] == 1
    assert s_proj_a["totals"]["experiments_running"] == 1
    assert s_proj_a["totals"]["experiments_held"] == 0
    assert s_proj_a["totals"]["experiments_cancelled"] == 0
    assert s_proj_a["totals"]["arms_total"] == 7
    assert s_proj_a["totals"]["judgements_completed"] == 2

    s_proj_b = exp_report.build_summary(conn, project="proj-b", table=table, now=now)
    assert s_proj_b["totals"]["experiments_total"] == 2
    assert s_proj_b["totals"]["experiments_cancelled"] == 1
    assert s_proj_b["totals"]["experiments_held"] == 1
    assert s_proj_b["totals"]["arms_total"] == 4

    # render_summary_text
    txt = exp_report.render_summary_text(summary)
    assert "Experiment Summary (project: all, since: all time)" in txt
    assert "Profile / Harness" in txt
    assert "-" in txt
    assert "$" in txt
    assert "%" in txt
    assert re.search(r"\b\d+[ms]", txt) is not None
    for sig in (sig_agy, sig_sub, sig_aaa, sig_base, sig_raw):
        assert sig in txt

    # render_summary_markdown (valid GFM table, escaped \| inside signatures, uniform pipe count)
    md = exp_report.render_summary_markdown(summary)
    assert md.startswith("# Experiment Summary\n")
    table_lines = [line for line in md.splitlines() if line.startswith("|")]
    assert len(table_lines) == 2 + len(summary["profiles"])
    assert table_lines[0].startswith("| Profile / Harness | Runs |")
    assert table_lines[1].startswith("| --- | --- |")
    assert r"claude/claude-sonnet-4-6/high \| h-sub \| sub:integrator,worker" in md
    unescaped_pipes = [len(re.findall(r"(?<!\\)\|", line)) for line in table_lines]
    assert len(set(unescaped_pipes)) == 1
    assert unescaped_pipes[0] == 12


def test_build_summary_v4_empty_store_and_empty_renderers():
    now = datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC).timestamp()
    v4 = sqlite3.connect(":memory:", isolation_level=None)
    v4.row_factory = sqlite3.Row
    for ver in (1, 2, 3, 4):
        for stmt in schema.MIGRATIONS[ver]:
            v4.execute(stmt)
    v4.execute("INSERT INTO meta (key, value) VALUES ('schema_version', '4')")

    res = exp_report.build_summary(v4, now=now)
    v4.close()

    assert res["ok"] is True
    assert res["profiles"] == []
    assert res["totals"] == {
        "experiments_total": 0,
        "experiments_decided": 0,
        "experiments_running": 0,
        "experiments_held": 0,
        "experiments_cancelled": 0,
        "arms_total": 0,
        "arms_usd_measured": 0,
        "judgements_completed": 0,
        "total_arm_usd": None,
        "total_judge_usd": None,
    }

    txt = exp_report.render_summary_text(res)
    assert "no matching experiments" in txt
    md = exp_report.render_summary_markdown(res)
    assert "_No matching experiments._" in md
    assert "| Profile / Harness |" not in md
