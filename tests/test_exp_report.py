"""Tests for N-arm side-by-side scorecard (`exp_report` / `cluster exp report`)"""

import json
import re
import sqlite3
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

DAY = 86400.0
NOW = 1_800_000_000.0


@pytest.mark.parametrize(("raw", "cutoff"), [
    (None, None),
    ("24h", NOW - DAY),
    ("7d", NOW - 7 * DAY),
    ("30d", NOW - 30 * DAY),
    ("40000d", NOW - 40_000 * DAY),
    ("2w", NOW - 14 * DAY),
    ("4w", NOW - 28 * DAY),
    ("2026-12-01", 1_796_083_200.0),
    ("0001-01-01", -62_135_596_800.0),
])
def test_parse_since(raw, cutoff):
    assert exp_report.parse_since(raw, NOW) == cutoff


@pytest.mark.parametrize("raw", [
    "0d", "0h", "-5d", "+5d", "foo", "", " ", "7", "d", "7 d", " 7d", "7d\n", "1.5d", "7m", "7D",
    "\u0667d", "2026-13-40", "2026-02-30", "0000-01-01", "2026-1-1", "20261201",
    "2026-12-01T00:00", "99999999d", "999999999w",
    pytest.param("9" * 400 + "d", id="400-digits"),
    pytest.param("9" * 5000 + "h", id="5000-digits"),
])
def test_parse_since_refuses_everything_else(raw):
    with pytest.raises(VerbError) as exc:
        exp_report.parse_since(raw, NOW)
    assert exc.value.error == "bad_args"
    assert "--since" in exc.value.fields["detail"] and len(exc.value.fields["detail"]) < 300


BASE = {"vendor": "claude", "model": "claude-opus-4-6", "effort": "high", "harness_label": "base@1"}
AGY = {"vendor": "agy", "model": "gemini-2.5-pro", "effort": "high", "harness_label": "base@1"}
# the same enabled roles, declared in two orders and with and without a role switched off
TDD = {**BASE, "harness_label": "tdd@2", "subclusters": {"integrator": True, "worker": True}}
TDD_2 = {**BASE, "harness_label": "tdd@2",
         "subclusters": {"worker": True, "lead": False, "integrator": True}}
CODEX = {"vendor": "codex"}

BASE_SIG = "claude/claude-opus-4-6/high | base@1 | sub:none"
AGY_SIG = "agy/gemini-2.5-pro/high | base@1 | sub:none"
TDD_SIG = "claude/claude-opus-4-6/high | tdd@2 | sub:worker,integrator"
CODEX_SIG = "codex/-/- | default@1 | sub:none"


def _push(conn, tmp_path, exp_id: str, arms: dict[str, Any], *, at: float,
          project: str = "demo", state: str = "held", winner: str | None = None) -> None:
    spec = expfile.parse({
        "exp_id": exp_id, "kind": "feature", "project": project, "repo": "owner/demo",
        "default_branch": "main", "title": exp_id, "brief": "Build it.", "test_cmd": "pytest",
        "arms": arms,
    }, tmp_path)
    experiments.push(conn, spec, base_sha=SHA1, now=at)
    with db.write(conn):
        conn.execute("UPDATE experiments SET state = ?, winner_arm = ? WHERE exp_id = ?",
                     (state, winner, exp_id))


def _seed(conn, exp_id: str, arm: str, vendor: str, model: str, at: float, work_s: float,
          pr: int, *, calls: int, inp: int, findings: list[int] | None) -> None:
    _seed_arm_data(
        conn, exp_id=exp_id, arm_name=arm, order_id=f"{exp_id}--{arm}", vendor=vendor,
        model=model, t0=at, work_s=work_s, main_pr=pr, synced_main_sha=SHA1, inp=inp, out=0,
        cr=0, calls=calls, findings=findings,
    )


def _scores(value: int, bugs: int) -> dict[str, Any]:
    return {
        "scores": dict.fromkeys(exp_report.RUBRIC_DIMS, value),
        "external_bugs": [{"severity": "minor", "file": "a.py", "line": 1, "description": "x"}]
        * bugs,
    }


@pytest.fixture
def bakeoffs(conn, tmp_path):
    """Four experiments: two decided, one running, one cancelled before any arm was released"""
    opus, gem = "claude-opus-4-6", "gemini-2.5-pro"
    _push(conn, tmp_path, "e1", {"a1": BASE, "b1": AGY}, at=1000.0, state="decided", winner="a1")
    _seed(conn, "e1", "a1", "claude", opus, 1000.0, 100.0, 11, calls=10, inp=300_000,
          findings=[2, 0])
    _seed(conn, "e1", "b1", "agy", gem, 1000.0, 400.0, 12, calls=6, inp=800_000, findings=[0])
    _seed_judgement(conn, "e1", "j-1", ["b1", "a1"], {"b1": _scores(5, 0), "a1": _scores(3, 2)},
                    "b1", judge_session_id="s-j1")

    _push(conn, tmp_path, "e2", {"a2": BASE, "t2": TDD}, at=2000.0, state="decided", winner="t2")
    _seed(conn, "e2", "a2", "claude", opus, 2000.0, 300.0, 21, calls=20, inp=600_000,
          findings=[0])
    _seed(conn, "e2", "t2", "claude", opus, 2000.0, 200.0, 22, calls=30, inp=900_000,
          findings=[1, 0])
    _seed_judgement(conn, "e2", "j-2", ["t2", "a2"], {"t2": _scores(5, 1), "a2": _scores(4, 4)},
                    "t2", judge_session_id="s-j2")
    with db.write(conn):  # a later failed judgement does not replace the completed one
        conn.execute(
            "INSERT INTO experiment_judgements (judgement_id, exp_id, judge_vendor, seed,"
            " label_map_json, state, error, created_at) VALUES ('j-2b', 'e2', 'claude', 1, '{}',"
            " 'failed', 'timeout', 9000.0)")

    # running: a3 has worked but was not reviewed; t3 and c3 were never released
    _push(conn, tmp_path, "e3", {"a3": BASE, "t3": TDD_2, "c3": CODEX}, at=3000.0,
          state="running")
    _seed(conn, "e3", "a3", "claude", opus, 3000.0, 800.0, 31, calls=60, inp=1_200_000,
          findings=None)

    _push(conn, tmp_path, "e4", {"a4": BASE, "b4": AGY}, at=4000.0, project="other",
          state="cancelled")
    return conn


def _by_signature(summary: dict[str, Any]) -> dict[str, dict[str, Any]]:
    out = {p["signature"]: p for p in summary["profiles"]}
    assert len(out) == len(summary["profiles"])
    return out


def test_summary_rates_medians_and_totals(bakeoffs):
    table = prices.load()
    res = exp_report.build_summary(bakeoffs, table=table, now=10_000.0)
    assert (res["ok"], res["contract"], res["as_of"]) == (True, 1, 10_000.0)
    assert (res["since"], res["since_ts"], res["project"]) == (None, None, None)
    # win rate, then runs, then signature; no decided run sorts last
    assert [p["signature"] for p in res["profiles"]] == [TDD_SIG, BASE_SIG, AGY_SIG, CODEX_SIG]
    rows = _by_signature(res)

    cards = {a["arm_name"]: a for exp_id in ("e1", "e2", "e3", "e4")
             for a in exp_report.build_scorecard(bakeoffs, exp_id, table=table,
                                                 now=10_000.0)["arms"]}
    usd = {name: a["cost"]["usd_total"] for name, a in cards.items()}
    # $5 per 1M input tokens for Opus 4.6; $1.25 for Gemini 2.5 Pro
    assert {k: v for k, v in usd.items() if v is not None} == {
        "a1": 1.5, "b1": 1.0, "a2": 3.0, "t2": 4.5, "a3": 6.0}

    base = rows[BASE_SIG]
    assert (base["vendor"], base["model"], base["effort"], base["harness_label"],
            base["subclusters"]) == ("claude", "claude-opus-4-6", "high", "base@1", "none")
    assert (base["runs"], base["decided_runs"], base["wins"], base["win_rate"]) == (4, 2, 1, 0.5)
    assert (base["judge_runs"], base["judge_wins"], base["judge_win_rate"]) == (2, 0, 0.0)
    assert (base["usd_measured_runs"], base["median_usd"]) == (3, 3.0)
    # the scorecard shows zeros for a4, which was never released: none is an observation
    a4 = cards["a4"]
    assert (a4["velocity"]["working_s"], a4["cost"]["calls_or_turns"],
            a4["quality"]["internal_findings"]) == (0.0, 0, 0)
    assert base["median_working_s"] == 330.0  # 130, 330, 830
    assert base["median_turns"] == 20 and base["usage_unit"] == "api_calls"  # 10, 20, 60
    assert base["median_first_pass_rate"] == 0.5  # 0.0, 1.0; a3 was never reviewed
    assert base["median_internal_findings"] == 1.0  # 2, 0
    assert base["median_external_bugs"] == 3.0  # 2, 4
    assert base["median_judge_score"] == 3.5  # 3, 4

    tdd = rows[TDD_SIG]  # one group, whatever order the roles were stored in
    assert (tdd["runs"], tdd["decided_runs"], tdd["wins"], tdd["win_rate"]) == (2, 1, 1, 1.0)
    assert (tdd["judge_runs"], tdd["judge_wins"], tdd["judge_win_rate"]) == (1, 1, 1.0)
    assert (tdd["median_usd"], tdd["median_working_s"], tdd["median_turns"]) == (4.5, 230.0, 30)

    agy = rows[AGY_SIG]
    assert (agy["runs"], agy["decided_runs"], agy["win_rate"]) == (2, 1, 0.0)
    assert (agy["judge_win_rate"], agy["usage_unit"], agy["median_turns"]) == (1.0, "turns", 6)

    codex = rows[CODEX_SIG]
    assert (codex["runs"], codex["model"], codex["effort"]) == (1, None, None)
    for key in ("win_rate", "judge_win_rate", *(k for k in codex if k.startswith("median_"))):
        assert codex[key] is None, key

    judge_usd = [j["cost_usd"] for e in ("e1", "e2")
                 for j in exp_report.build_scorecard(bakeoffs, e, table=table)["judgements"]]
    assert res["totals"] == {
        "experiments_total": 4, "experiments_decided": 2, "experiments_running": 1,
        "experiments_held": 0, "experiments_cancelled": 1,
        "arms_total": 9, "arms_usd_measured": 5, "total_arm_usd": 16.0,
        "judgements_total": 3, "judgements_completed": 2, "judgements_usd_measured": 2,
        "total_judge_usd": round(sum(v for v in judge_usd if v is not None), 4),
    }


def test_enabled_roles_have_one_fixed_order():
    roles = ["integrator", "reviewer", "lead", "worker"]
    for stored in (roles, roles[::-1]):
        assert exp_report._enabled_roles(dict.fromkeys(stored, True)) == (
            "lead,worker,reviewer,integrator")
    assert exp_report._enabled_roles({"worker": False}) == "none"
    assert exp_report._enabled_roles({}) == "none"


def test_summary_rounds_rates_and_counts_judging_and_ties(bakeoffs):
    with db.write(bakeoffs):
        bakeoffs.execute("UPDATE experiments SET state = 'decided', winner_arm = 'c3'"
                         " WHERE exp_id = 'e3'")
        bakeoffs.execute("UPDATE experiments SET state = 'judging' WHERE exp_id = 'e4'")
        bakeoffs.execute("UPDATE experiment_judgements SET winner_arm = 'tie'"
                         " WHERE judgement_id = 'j-1'")
    res = exp_report.build_summary(bakeoffs, now=10_000.0)
    rows = _by_signature(res)
    assert rows[BASE_SIG]["win_rate"] == 0.3333  # 1 of 3
    assert (rows[AGY_SIG]["judge_runs"], rows[AGY_SIG]["judge_win_rate"]) == (1, 0.0)
    assert res["totals"]["experiments_running"] == 1  # e4, judging
    assert res["totals"]["experiments_cancelled"] == 0


def test_summary_filters_by_since_and_project(bakeoffs):
    now = 3000.0 + DAY
    res = exp_report.build_summary(bakeoffs, since="24h", now=now)
    assert (res["since"], res["since_ts"]) == ("24h", 3000.0)
    assert res["totals"]["experiments_total"] == 2  # e3, created exactly then, and e4
    res = exp_report.build_summary(bakeoffs, since="24h", project="demo", now=now)
    assert (res["totals"]["experiments_total"], res["totals"]["arms_total"]) == (1, 3)
    res = exp_report.build_summary(bakeoffs, project="other", now=now)
    assert [p["signature"] for p in res["profiles"]] == [AGY_SIG, BASE_SIG]  # ties: by signature
    assert res["totals"]["total_arm_usd"] is None and res["totals"]["total_judge_usd"] is None
    assert res["totals"]["arms_usd_measured"] == 0
    res = exp_report.build_summary(bakeoffs, since="1970-01-03", now=now)
    assert res["totals"]["experiments_total"] == 0 and res["profiles"] == []


def test_summary_renderers(bakeoffs):
    res = exp_report.build_summary(bakeoffs, now=10_000.0)
    text = exp_report.render_summary_text(res)
    lines = text.splitlines()
    head = next(i for i, line in enumerate(lines) if line.startswith("Signature"))
    row = {line.split("  ")[0]: line for line in lines[head + 2:head + 6]}
    assert set(row) == {TDD_SIG, BASE_SIG, AGY_SIG, CODEX_SIG}
    # aligned: every column starts where its header does
    for name in exp_report.SUMMARY_HEADERS[1:]:
        at = lines[head].index(f"  {name}") + 2
        assert all(line[at - 1] == " " and line[at] != " " for line in row.values())
    for cell in ("1/2", "50.0%", "0/2", "0.0%", "$3.00 (3/4)", "5m30s", "20 api_calls", "3.50"):
        assert f"  {cell}" in row[BASE_SIG]
    assert row[CODEX_SIG].split()[-1] == "-" and "None" not in text
    assert "$16.00 (5/9 arms measured)" in text
    assert "(2/3 judgements measured)" in text

    md = exp_report.render_summary_markdown(res)
    table = [line for line in md.splitlines() if line.startswith("|")]
    assert len(table) == 2 + 4 and "None" not in md
    # unescaped pipes delimit the same number of cells in every row
    assert {len(re.findall(r"(?<!\\)\|", line)) for line in table} == {
        len(exp_report.SUMMARY_HEADERS) + 1}
    assert BASE_SIG.replace("|", "\\|") in md
    assert "$3.00 (3/4)" in md and "$16.00 (5/9 arms measured)" in md

    # full coverage is not annotated, nor is none at all
    assert exp_report._fmt_covered_usd(1.5, 2, 2) == "$1.50"
    assert exp_report._fmt_covered_usd(None, 0, 2) == "-"


def test_summary_reads_its_own_snapshot_or_the_callers(bakeoffs):
    with db.read(bakeoffs):
        assert exp_report.build_summary(bakeoffs, now=10_000.0)["totals"]["arms_total"] == 9
        assert bakeoffs.in_transaction
    exp_report.build_summary(bakeoffs, now=10_000.0)
    assert not bakeoffs.in_transaction


def test_summary_of_a_v4_store_is_empty_and_well_formed(conn):
    v4 = sqlite3.connect(":memory:", isolation_level=None)
    v4.row_factory = sqlite3.Row
    for ver in (1, 2, 3, 4):
        for stmt in schema.MIGRATIONS[ver]:
            v4.execute(stmt)
    res = exp_report.build_summary(v4, since="7d", now=NOW)
    v4.close()
    # the same object as an empty v5 store's
    assert res == exp_report.build_summary(conn, since="7d", now=NOW)
    assert res["ok"] is True and res["profiles"] == []
    assert res["totals"]["total_arm_usd"] is None and res["totals"]["total_judge_usd"] is None
    assert all(v == 0 for k, v in res["totals"].items() if not k.startswith("total_"))
    assert "no experiment arms" in exp_report.render_summary_text(res)
    assert "| Signature |" in exp_report.render_summary_markdown(res)
