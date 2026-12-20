"""Tests for N-arm side-by-side scorecard (`exp_report` / `cluster exp report`)"""

import datetime
import json
import sqlite3
import statistics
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


# -- cross-experiment summary (`cluster exp summary`)

SUMMARY_NOW = datetime.datetime(2026, 12, 19, 12, 0, tzinfo=datetime.UTC).timestamp()
DAY = 86400.0


@pytest.mark.parametrize("raw, expected", [
    ("24h", SUMMARY_NOW - DAY),
    ("7d", SUMMARY_NOW - 7 * DAY),
    ("30d", SUMMARY_NOW - 30 * DAY),
    ("2w", SUMMARY_NOW - 14 * DAY),
    ("2026-12-01", datetime.datetime(2026, 12, 1, tzinfo=datetime.UTC).timestamp()),
    (None, None),
])
def test_parse_since_valid(raw, expected):
    assert exp_report.parse_since(raw, SUMMARY_NOW) == expected


@pytest.mark.parametrize("raw", ["0d", "-5d", "foo", "2026-13-40", "7", "5m", ""])
def test_parse_since_invalid(raw):
    with pytest.raises(VerbError) as exc:
        exp_report.parse_since(raw, SUMMARY_NOW)
    assert exc.value.error == "bad_args"
    assert "detail" in exc.value.fields


SUM_BASE = {"vendor": "claude", "model": "claude-sonnet-4-6", "effort": "high",
            "harness_label": "default@1", "subclusters": {"worker": False}}
SUM_SUB = {"vendor": "claude", "model": "claude-sonnet-4-6", "effort": "high",
           "harness_label": "default@1+sub",
           "subclusters": {"integrator": True, "worker": True, "lead": False}}
SUM_AGY = {"vendor": "agy", "model": "gemini-2.5-pro", "effort": "high",
           "harness_label": "agy-g25p", "subclusters": {"worker": True}}
SIG_BASE = "claude/claude-sonnet-4-6/high | default@1 | sub:none"
SIG_SUB = "claude/claude-sonnet-4-6/high | default@1+sub | sub:worker,integrator"
SIG_AGY = "agy/gemini-2.5-pro/high | agy-g25p | sub:worker"


def _push_summary_exp(conn: sqlite3.Connection, tmp_path, exp_id: str, project: str,
                      arms: dict[str, dict[str, Any]], created: float, state: str,
                      winner: str | None = None) -> None:
    spec = expfile.parse({
        "exp_id": exp_id, "kind": "feature", "project": project, "repo": "owner/demo",
        "default_branch": "main", "title": f"Summary {exp_id}", "brief": "Do it.",
        "test_cmd": "pytest", "arms": arms,
    }, tmp_path)
    experiments.push(conn, spec, base_sha=SHA1, now=created)
    with db.write(conn):
        conn.execute("UPDATE experiments SET state = ?, winner_arm = ? WHERE exp_id = ?",
                     (state, winner, exp_id))


def _rubric(mean_parts: tuple[int, int, int, int, int]) -> dict[str, int]:
    return dict(zip(exp_report.RUBRIC_DIMS, mean_parts, strict=True))


def _seed_summary_store(conn: sqlite3.Connection, tmp_path) -> None:
    """Four experiments: decided (judged), decided (unjudged), running (judged), cancelled
    (another project), mixing two vendors, three harness labels and three subcluster sets"""
    t_a = SUMMARY_NOW - 20 * DAY  # 2026-11-29: before 2026-12-01 and outside 7d
    t_b = SUMMARY_NOW - 5 * DAY
    t_c = SUMMARY_NOW - 3600.0
    t_d = SUMMARY_NOW - 2 * 3600.0
    _push_summary_exp(conn, tmp_path, "sum-a", "demo", {"base": SUM_BASE, "sub": SUM_SUB},
                      t_a, "decided", "sub")
    _push_summary_exp(conn, tmp_path, "sum-b", "demo", {"base": SUM_BASE, "sub": SUM_SUB},
                      t_b, "decided", "base")
    _push_summary_exp(conn, tmp_path, "sum-c", "demo", {"base": SUM_BASE, "agy-arm": SUM_AGY},
                      t_c, "running")
    _push_summary_exp(conn, tmp_path, "sum-d", "other", {"base": SUM_BASE, "sub": SUM_SUB},
                      t_d, "cancelled")

    _seed_arm_data(
        conn, exp_id="sum-a", arm_name="base", order_id="sum-a--base", vendor="claude",
        model="claude-sonnet-4-6", t0=t_a, work_s=300.0, main_pr=201, synced_main_sha=SHA1,
        inp=200_000, out=50_000, cr=800_000, cw=100_000, calls=20, findings=[3, 0],
    )
    _seed_arm_data(
        conn, exp_id="sum-a", arm_name="sub", order_id="sum-a--sub", vendor="claude",
        model="claude-sonnet-4-6", t0=t_a, work_s=180.0, main_pr=202, synced_main_sha=SHA1,
        inp=100_000, out=30_000, cr=900_000, cw=50_000, calls=12, findings=[0],
    )
    _seed_arm_data(
        conn, exp_id="sum-c", arm_name="agy-arm", order_id="sum-c--agy-arm", vendor="agy",
        model="gemini-2.5-pro", t0=t_c, work_s=240.0, main_pr=203, synced_main_sha=SHA1,
        inp=400_000, out=80_000, cr=600_000, calls=8, findings=[1, 0],
    )
    _seed_judgement(
        conn, "sum-a", "j-sum-a", ranking=["sub", "base"],
        scores_by_arm={
            "sub": {"scores": _rubric((5, 5, 5, 5, 4)), "external_bugs": []},
            "base": {"scores": _rubric((4, 3, 4, 3, 3)), "external_bugs": [
                {"severity": "blocker", "file": "b.py", "line": 1, "description": "x"},
                {"severity": "major", "file": "b.py", "line": 2, "description": "y"},
            ]},
        },
        rationale="sub wins", judge_session_id="s-judge-a", now=t_a + 1000.0,
    )
    _seed_judgement(
        conn, "sum-c", "j-sum-c", ranking=["agy-arm", "base"],
        scores_by_arm={
            "agy-arm": {"scores": _rubric((5, 4, 4, 4, 4)), "external_bugs": [
                {"severity": "minor", "file": "a.py", "line": 3, "description": "z"},
            ]},
            "base": {"scores": _rubric((4, 4, 4, 4, 4)), "external_bugs": []},
        },
        rationale="agy wins", judge_session_id="s-judge-c", now=t_c + 100.0,
    )


def _arm_metric(cards: list[dict[str, Any]], pairs: list[tuple[str, str]], fn: Any) -> list[Any]:
    by = {(c["exp_id"], a["arm_name"]): a for c in cards for a in c["arms"]}
    return [fn(by[p]) for p in pairs]


def _expected_median(values: list[Any]) -> Any:
    obs = [v for v in values if v is not None]
    if not obs:
        return None
    m = statistics.median(obs)
    return round(m, 4) if isinstance(m, float) else m


def test_summary_win_rates_medians_filters_and_renderers(tmp_path, conn, cli, capsys):
    _seed_summary_store(conn, tmp_path)
    table = prices.load()
    s = exp_report.build_summary(conn, table=table, now=SUMMARY_NOW)
    assert s["ok"] is True and s["since"] is None and s["since_ts"] is None
    assert s["project"] is None and s["as_of"] == SUMMARY_NOW

    t = s["totals"]
    assert (t["experiments_total"], t["experiments_decided"], t["experiments_running"],
            t["experiments_held"], t["experiments_cancelled"]) == (4, 2, 1, 0, 1)
    assert t["arms_total"] == 8
    assert t["judgements_completed"] == 2
    assert t["arms_usd_measured"] == 3

    cards = [exp_report.build_scorecard(conn, e, table=table, now=SUMMARY_NOW)
             for e in ("sum-a", "sum-b", "sum-c", "sum-d")]
    arm_usd = [a["cost"]["usd_total"] for c in cards for a in c["arms"]
               if a["cost"]["usd_total"] is not None]
    assert len(arm_usd) == 3
    assert t["total_arm_usd"] == round(sum(arm_usd), 4)
    judge_usd = [j["cost_usd"] for c in cards for j in c["judgements"]]
    assert all(v is not None and v > 0 for v in judge_usd) and len(judge_usd) == 2
    assert t["total_judge_usd"] == round(sum(judge_usd), 4)

    # Sorted by win rate (None last), then runs, then signature
    assert [p["signature"] for p in s["profiles"]] == [SIG_BASE, SIG_SUB, SIG_AGY]
    base, sub, agy = s["profiles"]

    assert (base["vendor"], base["model"], base["effort"], base["harness_label"],
            base["subclusters"]) == ("claude", "claude-sonnet-4-6", "high", "default@1", "none")
    assert (base["runs"], base["decided_runs"], base["wins"], base["win_rate"]) == (4, 2, 1, 0.5)
    assert (base["judge_runs"], base["judge_wins"], base["judge_win_rate"]) == (2, 0, 0.0)
    assert (sub["runs"], sub["decided_runs"], sub["wins"], sub["win_rate"]) == (3, 2, 1, 0.5)
    assert (sub["judge_runs"], sub["judge_wins"], sub["judge_win_rate"]) == (1, 1, 1.0)
    assert sub["subclusters"] == "worker,integrator"
    assert (agy["runs"], agy["decided_runs"], agy["wins"], agy["win_rate"]) == (1, 0, 0, None)
    assert (agy["judge_runs"], agy["judge_wins"], agy["judge_win_rate"]) == (1, 1, 1.0)

    # Judge medians: exact (base: means 3.4 and 4.0, bugs 2 and 0)
    assert base["median_judge_score"] == 3.7
    assert base["median_external_bugs"] == 1
    assert sub["median_judge_score"] == 4.8 and sub["median_external_bugs"] == 0
    assert agy["median_judge_score"] == 4.2 and agy["median_external_bugs"] == 1

    # USD medians: only the measured (seeded) arm of each profile counts
    base_pairs = [("sum-a", "base"), ("sum-b", "base"), ("sum-c", "base"), ("sum-d", "base")]
    sub_pairs = [("sum-a", "sub"), ("sum-b", "sub"), ("sum-d", "sub")]
    usd_of = _arm_metric(cards, [("sum-a", "base"), ("sum-a", "sub"), ("sum-c", "agy-arm")],
                         lambda a: a["cost"]["usd_total"])
    assert base["median_usd"] == round(usd_of[0], 4)
    assert sub["median_usd"] == round(usd_of[1], 4)
    assert agy["median_usd"] == round(usd_of[2], 4)
    # Remaining medians equal the median of the scorecard's own per-arm observations
    for prof, pairs in ((base, base_pairs), (sub, sub_pairs)):
        for key, fn in (
            ("median_working_s", lambda a: a["velocity"]["working_s"]),
            ("median_turns", lambda a: a["cost"]["calls_or_turns"]),
            ("median_first_pass_rate", lambda a: a["quality"]["first_pass_rate"]),
            ("median_internal_findings", lambda a: a["quality"]["internal_findings"]),
        ):
            assert prof[key] == _expected_median(_arm_metric(cards, pairs, fn)), key
    assert sub["median_first_pass_rate"] == 1.0
    assert agy["median_internal_findings"] == 1

    # --since: 7d drops sum-a (20 days old); the ISO date 2026-12-01 drops it too
    for since in ("7d", "2026-12-01"):
        s7 = exp_report.build_summary(conn, since=since, table=table, now=SUMMARY_NOW)
        assert s7["since"] == since and s7["since_ts"] is not None
        assert s7["totals"]["experiments_total"] == 3
        sigs = {p["signature"]: p for p in s7["profiles"]}
        assert (sigs[SIG_BASE]["runs"], sigs[SIG_BASE]["win_rate"]) == (3, 1.0)
        assert (sigs[SIG_SUB]["runs"], sigs[SIG_SUB]["win_rate"]) == (2, 0.0)
        assert sigs[SIG_SUB]["judge_runs"] == 0 and sigs[SIG_SUB]["judge_win_rate"] is None
        assert sigs[SIG_SUB]["median_usd"] is None
        assert s7["totals"]["judgements_completed"] == 1
    s24 = exp_report.build_summary(conn, since="24h", table=table, now=SUMMARY_NOW)
    assert s24["totals"]["experiments_total"] == 2  # sum-c, sum-d
    assert s24["totals"]["experiments_cancelled"] == 1

    # --project
    sp = exp_report.build_summary(conn, project="other", table=table, now=SUMMARY_NOW)
    assert sp["project"] == "other"
    assert sp["totals"]["experiments_total"] == 1 and sp["totals"]["arms_total"] == 2
    assert sp["totals"]["total_arm_usd"] is None and sp["totals"]["total_judge_usd"] is None
    assert sp["totals"]["arms_usd_measured"] == 0
    assert [p["signature"] for p in sp["profiles"]] == [SIG_BASE, SIG_SUB]
    assert all(p["win_rate"] is None and p["median_usd"] is None for p in sp["profiles"])
    combo = exp_report.build_summary(conn, project="demo", since="24h", table=table,
                                     now=SUMMARY_NOW)
    assert combo["totals"]["experiments_total"] == 1  # sum-c only

    with pytest.raises(VerbError) as exc:
        exp_report.build_summary(conn, since="0d", table=table, now=SUMMARY_NOW)
    assert exc.value.error == "bad_args"

    # Text renderer: aligned rows, '-' for None, $ for USD, % for rates, durations
    txt = exp_report.render_summary_text(s)
    lines = txt.splitlines()
    assert "Experiment summary (since: all time  project: all)" in lines[0]
    assert "experiments: 4 (decided 2, running 1, held 0, cancelled 1)" in txt
    assert "(3/8 measured)" in txt
    header = next(ln for ln in lines if ln.startswith("profile"))
    rows = [ln for ln in lines if ln.startswith(("claude/", "agy/"))]
    assert len(rows) == 3
    col = header.index("win%")
    assert rows[0][col:].startswith("50.0%")
    assert rows[2][col:].startswith("-")
    assert rows[0].index("| default@1 |") > 0
    assert "$" in rows[0] and "100.0%" in rows[1]
    assert exp_report._fmt_dur(base["median_working_s"]) in rows[0]
    empty_txt = exp_report.render_summary_text(sp | {"profiles": []})
    assert "(no experiment arms match)" in empty_txt

    # Markdown renderer: valid GFM table with escaped pipes inside the signature
    md = exp_report.render_summary_markdown(s)
    assert md.startswith("# Experiment summary\n")
    table_lines = [ln for ln in md.splitlines() if ln.startswith("|")]
    assert table_lines[0].startswith("| profile | runs | decided | wins | win% |")
    assert set(table_lines[1].replace("|", "").split()) == {"---"}
    ncols = table_lines[0].count(" | ") + 1
    assert len(table_lines) == 2 + 3
    for ln in table_lines[2:]:
        assert ln.replace("\\|", "").count(" | ") + 1 == ncols
    assert "`claude/claude-sonnet-4-6/high \\| default@1 \\| sub:none`" in md

    # CLI: --json, --markdown, text and the conflict refusal
    code, out = cli("exp", "summary", "--project", "demo")
    assert code == 0
    assert out["totals"]["experiments_total"] == 3
    assert {p["signature"] for p in out["profiles"]} == {SIG_BASE, SIG_SUB, SIG_AGY}
    capsys.readouterr()
    assert main(["exp", "summary", "--markdown", "--project", "demo"]) == 0
    assert "| profile | runs |" in capsys.readouterr().out
    capsys.readouterr()
    assert main(["exp", "summary", "--markdown", "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["error"] == "bad_args"


def test_summary_v4_store_is_empty_and_grounded():
    v4 = sqlite3.connect(":memory:", isolation_level=None)
    v4.row_factory = sqlite3.Row
    for ver in (1, 2, 3, 4):
        for stmt in schema.MIGRATIONS[ver]:
            v4.execute(stmt)
    v4.execute("INSERT INTO meta (key, value) VALUES ('schema_version', '4')")
    s = exp_report.build_summary(v4, since="30d", project="demo", table=prices.load(),
                                 now=SUMMARY_NOW)
    assert s["ok"] is True and s["profiles"] == []
    assert s["since_ts"] == SUMMARY_NOW - 30 * DAY
    assert s["totals"] == {
        "experiments_total": 0, "experiments_decided": 0, "experiments_running": 0,
        "experiments_held": 0, "experiments_cancelled": 0, "arms_total": 0,
        "judgements_completed": 0, "total_arm_usd": None, "total_judge_usd": None,
        "arms_usd_measured": 0,
    }
    assert "(no experiment arms match)" in exp_report.render_summary_text(s)
    assert "_No experiment arms match._" in exp_report.render_summary_markdown(s)
    v4.close()
