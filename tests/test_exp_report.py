"""Tests for the N-arm side-by-side experiment scorecard (`exp_report.py`)."""

import json
import sqlite3
from typing import Any

import pytest

from cluster import db, events, exp_report, experiments, expfile, machines, schema
from cluster.cli import main
from cluster.errors import VerbError

SHA_BASE = "1" * 40
SHA_MOVED = "2" * 40


def _usage_json(
    model: str,
    *,
    input_: int,
    output: int,
    cache_read: int,
    cache_write: int = 0,
    cache_write_5m: int = 0,
    cache_write_1h: int = 0,
    api_calls: int = 10,
) -> str:
    return json.dumps({
        "input": input_,
        "output": output,
        "cache_read": cache_read,
        "cache_write": cache_write,
        "cache_write_5m": cache_write_5m,
        "cache_write_1h": cache_write_1h,
        "api_calls": api_calls,
        "by_model": {
            model: {
                "input": input_,
                "output": output,
                "cache_read": cache_read,
                "cache_write": cache_write,
                "cache_write_5m": cache_write_5m,
                "cache_write_1h": cache_write_1h,
                "cache_write_unsplit": 0,
                "api_calls": api_calls,
            }
        },
    })


def _insert_session(
    conn: sqlite3.Connection,
    *,
    session_id: str,
    order_id: str,
    role: str,
    vendor: str,
    model: str,
    usage: str | None,
    created_at: float,
    task_id: str | None = None,
    state: str = "ended",
    respawns: int = 0,
) -> None:
    conn.execute(
        "INSERT INTO sessions (session_id, name, order_id, task_id, role, state, vendor,"
        " model, usage, respawns, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            session_id,
            f"name-{session_id}",
            order_id,
            task_id,
            role,
            state,
            vendor,
            model,
            usage,
            respawns,
            created_at,
        ),
    )


def _mark_subagents_done(conn: sqlite3.Connection, order_id: str, session_ids: list[str]) -> None:
    """Record clean empty subagent state so claude/codex arms have complete USD coverage."""
    state = {
        "v": 1,
        "done": True,
        "sessions": {
            sid: {"mark": [None, "ended", 0, None], "pending": False} for sid in session_ids
        },
        "files": {},
    }
    conn.execute(
        "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
        (f"subagents/{order_id}", json.dumps(state)),
    )


def _push_3arm_experiment(conn: sqlite3.Connection, exp_id: str = "exp-3arm") -> dict[str, Any]:
    spec = expfile.parse_spec({
        "exp_id": exp_id,
        "kind": "feature",
        "project": "demo",
        "repo": "owner/demo",
        "default_branch": "main",
        "title": "Three-Vendor Bakeoff",
        "brief": "Implement feature across claude, agy, and codex.",
        "test_cmd": "uv run pytest",
        "arms": {
            "claude-arm": {
                "vendor": "claude",
                "model": "claude-opus-5",
                "effort": "high",
                "harness_label": "default@1-claude",
                "subclusters": {"lead": False, "worker": False},
                "description": "Claude Opus baseline",
            },
            "agy-arm": {
                "vendor": "agy",
                "model": "gemini-2.5-pro",
                "effort": "high",
                "harness_label": "default@1-agy-sub",
                "subclusters": {"worker": True, "integrator": True},
                "description": "AGY Gemini 2.5 Pro with subclusters",
            },
            "codex-arm": {
                "vendor": "codex",
                "model": "gpt-5.3-codex",
                "effort": "medium",
                "harness_label": "default@1-codex",
                "subclusters": {"worker": False},
                "description": "Codex GPT-5.3",
            },
        },
    })
    return experiments.push_experiment(conn, spec, base_sha=SHA_BASE, release=False, now=1000.0)


def _populate_rich_3arm(conn: sqlite3.Connection, exp_id: str = "exp-3arm") -> float:
    """Populate realistic orders, sessions, tasks, PRs, reviews, questions, events, diff stats,
    and a completed judgement + isolated judge session for a 3-arm experiment. Returns `now`."""
    _push_3arm_experiment(conn, exp_id)
    now = 2500.0

    oid_c = f"{exp_id}--claude-arm"
    oid_a = f"{exp_id}--agy-arm"
    oid_x = f"{exp_id}--codex-arm"

    with db.write(conn):
        # Release all 3 arms at t=1100 (held_s = 100.0)
        machines.move_experiment(
            conn,
            exp_id,
            "held",
            "running",
            reason="release",
            set_cols={"released_at": 1100.0},
            ts=1100.0,
        )
        for oid in (oid_c, oid_a, oid_x):
            machines.move_order(
                conn,
                oid,
                "held",
                "starting",
                reason="release",
                sets={"released_at": 1100.0},
                now=1100.0,
            )
            machines.move_order(conn, oid, "starting", "running", now=1110.0)

        # -- Arm 0: claude-arm (baseline)
        # Paused for usage_limit 1200..1260 (60s), final PR CI-red repair 1500..1560 (60s),
        # finishing 1480..1500 (20s) + 1560..1600 (40s), ready_for_main 1600..1700, merged at 1700.
        machines.move_order(conn, oid_c, "running", "paused", reason="usage_limit", now=1200.0)
        machines.move_order(conn, oid_c, "paused", "running", reason="resume", now=1260.0)
        machines.move_order(conn, oid_c, "running", "finishing", now=1480.0)
        machines.move_order(conn, oid_c, "finishing", "running", reason="ci_red", now=1500.0)
        machines.move_order(conn, oid_c, "running", "finishing", now=1560.0)
        machines.move_order(conn, oid_c, "finishing", "ready_for_main", now=1600.0)
        machines.move_order(conn, oid_c, "ready_for_main", "merged", now=1700.0)
        conn.execute(
            "UPDATE orders SET main_pr = 101, synced_main_sha = ?, lead_respawns = 1"
            " WHERE order_id = ?",
            (SHA_BASE, oid_c),
        )
        conn.execute(
            "UPDATE experiment_arms SET diff_stat_json = ? WHERE exp_id = ? AND arm_name = ?",
            (
                json.dumps({"files_changed": 4, "insertions": 180, "deletions": 25}),
                exp_id,
                "claude-arm",
            ),
        )

        # Sessions for claude-arm: lead ($0.50) + worker ($0.85)
        # Lead: input=40k ($0.20), output=10k ($0.25), cache_read=100k ($0.05), calls=4 -> $0.50
        # Worker: input=60k ($0.30), output=10k ($0.25), cache_read=100k ($0.05),
        #   cw5m=40k ($0.25), calls=8 -> $0.85
        # Total claude-arm USD = $1.35; tokens: in=100k, out=20k, cr=200k, cw=40k, calls=12
        _insert_session(
            conn,
            session_id="s-c-lead",
            order_id=oid_c,
            role="lead",
            vendor="claude",
            model="claude-opus-5",
            usage=_usage_json(
                "claude-opus-5", input_=40_000, output=10_000, cache_read=100_000, api_calls=4
            ),
            created_at=1110.0,
            respawns=0,
        )
        _insert_session(
            conn,
            session_id="s-c-w1",
            order_id=oid_c,
            task_id="t-c-1",
            role="worker",
            vendor="claude",
            model="claude-opus-5",
            usage=_usage_json(
                "claude-opus-5",
                input_=60_000,
                output=10_000,
                cache_read=100_000,
                cache_write=40_000,
                cache_write_5m=40_000,
                api_calls=8,
            ),
            created_at=1120.0,
            respawns=2,
        )
        _insert_session(
            conn,
            session_id="s-c-r1",
            order_id=oid_c,
            task_id="t-c-1",
            role="reviewer",
            vendor="claude",
            model="claude-opus-5",
            usage=_usage_json(
                "claude-opus-5", input_=0, output=0, cache_read=0, api_calls=0
            ),
            created_at=1300.0,
        )
        _insert_session(
            conn,
            session_id="s-c-r2",
            order_id=oid_c,
            task_id="t-c-1",
            role="reviewer",
            vendor="claude",
            model="claude-opus-5",
            usage=_usage_json(
                "claude-opus-5", input_=0, output=0, cache_read=0, api_calls=0
            ),
            created_at=1400.0,
        )
        _mark_subagents_done(conn, oid_c, ["s-c-lead", "s-c-w1", "s-c-r1", "s-c-r2"])

        # Session events (needed so phases computes active_s / stalled_s / blocked_s) + resumes
        events.append_for_order(
            conn, "session", oid_c, ts=1110.0, session_id="s-c-lead", role="lead", state="working"
        )
        events.append_for_order(
            conn,
            "session",
            oid_c,
            ts=1120.0,
            session_id="s-c-w1",
            role="worker",
            task_id="t-c-1",
            state="working",
        )
        events.append_for_order(
            conn,
            "session",
            oid_c,
            ts=1265.0,
            session_id="s-c-w1",
            role="worker",
            task_id="t-c-1",
            state="working",
            reason="resumed",
        )
        events.append_for_order(
            conn,
            "session",
            oid_c,
            ts=1370.0,
            session_id="s-c-w1",
            role="worker",
            task_id="t-c-1",
            state="working",
            reason="resumed",
        )

        # Stall + stall_cleared (1140..1170 -> 30s) + surfaced duplicate (must not double count)
        events.append_for_order(
            conn,
            "stalled",
            oid_c,
            ts=1140.0,
            session_id="s-c-w1",
            role="worker",
            task_id="t-c-1",
            reason="stalled",
        )
        events.append_for_order(
            conn,
            "stalled",
            oid_c,
            ts=1155.0,
            session_id="s-c-w1",
            role="worker",
            task_id="t-c-1",
            reason="stalled",
            surfaced=True,
        )
        events.append_for_order(
            conn,
            "stall_cleared",
            oid_c,
            ts=1170.0,
            session_id="s-c-w1",
            role="worker",
            task_id="t-c-1",
            reason="stalled",
            since=1140.0,
            until=1170.0,
        )
        # Blocked flag (1175..1195 -> 20s blocked)
        events.append_for_order(
            conn,
            "stalled",
            oid_c,
            ts=1175.0,
            session_id="s-c-w1",
            role="worker",
            task_id="t-c-1",
            reason="blocked",
        )
        events.append_for_order(
            conn,
            "stall_cleared",
            oid_c,
            ts=1195.0,
            session_id="s-c-w1",
            role="worker",
            task_id="t-c-1",
            reason="blocked",
            since=1175.0,
            until=1195.0,
        )

        # Guard refusals (2 rules, 3 events) + turn_recovery (1) + review_redrive (1)
        events.append_for_order(conn, "guard_refused", oid_c, ts=1130.0, rule="role_no_edit")
        events.append_for_order(conn, "guard_refused", oid_c, ts=1135.0, rule="role_no_edit")
        events.append_for_order(conn, "guard_refused", oid_c, ts=1138.0, rule="push_default")
        events.append_for_order(conn, "turn_recovery", oid_c, ts=1139.0, session_id="s-c-w1")
        events.append_for_order(conn, "review_redrive", oid_c, ts=1310.0, pr=10)

        # Tasks & PRs & Reviews for claude-arm:
        # 2 tasks: t-c-1 integrated (reopened once, 1 task CI-red), t-c-2 failed
        conn.execute(
            "INSERT INTO tasks (task_id, order_id, kind, title, brief, state, pr,"
            " created_at, updated_at)"
            " VALUES ('t-c-1', ?, 'work', 'Task 1', 'b', 'integrated', 10, 1115.0, 1450.0)",
            (oid_c,),
        )
        conn.execute(
            "INSERT INTO tasks (task_id, order_id, kind, title, brief, state, pr,"
            " created_at, updated_at)"
            " VALUES ('t-c-2', ?, 'work', 'Task 2', 'b', 'failed', NULL, 1116.0, 1460.0)",
            (oid_c,),
        )
        events.append_for_order(
            conn, "reopen", oid_c, ts=1465.0, phase="requested", task_id="t-c-1"
        )
        events.append_for_order(
            conn, "reopen", oid_c, ts=1470.0, phase="resumed", task_id="t-c-1"
        )
        events.append_for_order(
            conn,
            "task_state",
            oid_c,
            ts=1270.0,
            task_id="t-c-1",
            pr=10,
            **{"from": "in_queue", "to": "repair", "reason": "ci_red"},
        )
        events.append_for_order(
            conn,
            "task_state",
            oid_c,
            ts=1290.0,
            task_id="t-c-1",
            pr=10,
            **{"from": "repair", "to": "in_queue"},
        )
        # Internal PR #10 (fail with 3 findings, then pass with 0 findings) + main PR #101
        conn.execute(
            "INSERT INTO prs (order_id, number, task_id, base, state, created_at, updated_at)"
            " VALUES (?, 10, 't-c-1', 'cluster/k-1', 'merged', 1295.0, 1450.0)",
            (oid_c,),
        )
        conn.execute(
            "INSERT INTO prs (order_id, number, task_id, base, state, created_at, updated_at)"
            " VALUES (?, 101, NULL, 'main', 'merged', 1490.0, 1700.0)",
            (oid_c,),
        )
        conn.execute(
            "INSERT INTO commands (command_id, verb, issuer, order_id, mode, args, args_hash,"
            " state, created_at, applied_at) VALUES"
            " ('cmd-c-r1', 'review', 's-c-r1', ?, 'S', ?, 'h1', 'applied', 1350.0, 1350.0),"
            " ('cmd-c-r2', 'review', 's-c-r2', ?, 'S', ?, 'h2', 'applied', 1440.0, 1440.0)",
            (
                oid_c,
                json.dumps({"pr": 10, "verdict": "fail", "findings": 3}),
                oid_c,
                json.dumps({"pr": 10, "verdict": "pass", "findings": 0}),
            ),
        )

        # Questions for claude-arm:
        # 1) Worker question escalated to client at t=1150, answered at t=1270 (wait=120s)
        # 2) Lead question directly to client at t=1300, answered at t=1345 (wait=45s) -> sum 165s
        # 3) Worker question answered internally by lead (internal_questions=1)
        conn.execute(
            "INSERT INTO questions (question_id, order_id, asker_session_id, owner, level, text,"
            " state, answered_by, answered_at, created_at) VALUES"
            " ('q-c-1', ?, 's-c-w1', 'client', 2, 'API choice', 'answered', 'client', 1270, 1125),"
            " ('q-c-2', ?, 's-c-lead', 'client', 1, 'Scope', 'answered', 'client', 1345, 1300),"
            " ('q-c-3', ?, 's-c-w1', 's-c-lead', 1, 'Module?', 'answered', 's-c-lead', 1135, 1130)",
            (oid_c, oid_c, oid_c),
        )
        events.append_for_order(
            conn,
            "escalated",
            oid_c,
            ts=1150.0,
            question_id="q-c-1",
            from_owner="s-c-lead",
            to_owner="client",
        )

        # -- Arm 1: agy-arm (gemini-2.5-pro, subagents_folded=True, per_call_usage=False)
        # Running 1110..1410, finishing 1410..1450, ready_for_main 1450..1500, merged at 1500.
        # main_moved = True (synced_main_sha != SHA_BASE)
        machines.move_order(conn, oid_a, "running", "finishing", now=1410.0)
        machines.move_order(conn, oid_a, "finishing", "ready_for_main", now=1450.0)
        machines.move_order(conn, oid_a, "ready_for_main", "merged", now=1500.0)
        conn.execute(
            "UPDATE orders SET main_pr = 102, synced_main_sha = ? WHERE order_id = ?",
            (SHA_MOVED, oid_a),
        )
        conn.execute(
            "UPDATE experiment_arms SET diff_stat_json = ? WHERE exp_id = ? AND arm_name = ?",
            (
                json.dumps({"files_changed": 3, "insertions": 140, "deletions": 10}),
                exp_id,
                "agy-arm",
            ),
        )
        # gemini-2.5-pro: input=200k ($0.25), output=50k ($0.50), cache_read=320k ($0.10),
        #   turns=18 -> $0.85
        _insert_session(
            conn,
            session_id="s-a-lead",
            order_id=oid_a,
            role="lead",
            vendor="agy",
            model="gemini-2.5-pro",
            usage=_usage_json(
                "gemini-2.5-pro", input_=200_000, output=50_000, cache_read=320_000, api_calls=18
            ),
            created_at=1110.0,
        )
        _insert_session(
            conn,
            session_id="s-a-r1",
            order_id=oid_a,
            task_id="t-a-1",
            role="reviewer",
            vendor="agy",
            model="gemini-2.5-pro",
            usage=_usage_json(
                "gemini-2.5-pro", input_=0, output=0, cache_read=0, api_calls=0
            ),
            created_at=1300.0,
        )
        events.append_for_order(
            conn, "session", oid_a, ts=1110.0, session_id="s-a-lead", role="lead", state="working"
        )
        conn.execute(
            "INSERT INTO tasks (task_id, order_id, kind, title, brief, state, pr,"
            " created_at, updated_at)"
            " VALUES ('t-a-1', ?, 'work', 'Task A1', 'b', 'integrated', 20, 1120.0, 1360.0)",
            (oid_a,),
        )
        conn.execute(
            "INSERT INTO prs (order_id, number, task_id, base, state, created_at, updated_at)"
            " VALUES (?, 20, 't-a-1', 'cluster/k-2', 'merged', 1290.0, 1360.0)",
            (oid_a,),
        )
        conn.execute(
            "INSERT INTO commands (command_id, verb, issuer, order_id, mode, args, args_hash,"
            " state, created_at, applied_at) VALUES"
            " ('cmd-a-r1', 'review', 's-a-r1', ?, 'S', ?, 'ha1', 'applied', 1340.0, 1340.0)",
            (oid_a, json.dumps({"pr": 20, "verdict": "pass", "findings": 1})),
        )

        # -- Arm 2: codex-arm (gpt-5.3-codex, subagents_folded=False, per_call_usage=False)
        # Running 1110..1510, paused other 1300..1330 (30s), finishing 1510..1550,
        # ready_for_main 1550..1600, merged 1600.
        machines.move_order(conn, oid_x, "running", "paused", reason="client_pause", now=1300.0)
        machines.move_order(conn, oid_x, "paused", "running", reason="resume", now=1330.0)
        machines.move_order(conn, oid_x, "running", "finishing", now=1510.0)
        machines.move_order(conn, oid_x, "finishing", "ready_for_main", now=1550.0)
        machines.move_order(conn, oid_x, "ready_for_main", "merged", now=1600.0)
        conn.execute(
            "UPDATE orders SET main_pr = 103, synced_main_sha = ? WHERE order_id = ?",
            (SHA_BASE, oid_x),
        )
        conn.execute(
            "UPDATE experiment_arms SET diff_stat_json = ? WHERE exp_id = ? AND arm_name = ?",
            (
                json.dumps({"files_changed": 6, "insertions": 210, "deletions": 45}),
                exp_id,
                "codex-arm",
            ),
        )
        # gpt-5.3-codex: input=400k ($0.70), output=50k ($0.70), cache_read=400k ($0.07),
        #   turns=15 -> $1.47
        _insert_session(
            conn,
            session_id="s-x-lead",
            order_id=oid_x,
            role="lead",
            vendor="codex",
            model="gpt-5.3-codex",
            usage=_usage_json(
                "gpt-5.3-codex", input_=400_000, output=50_000, cache_read=400_000, api_calls=15
            ),
            created_at=1110.0,
        )
        _mark_subagents_done(conn, oid_x, ["s-x-lead"])
        events.append_for_order(
            conn, "session", oid_x, ts=1110.0, session_id="s-x-lead", role="lead", state="working"
        )
        conn.execute(
            "INSERT INTO tasks (task_id, order_id, kind, title, brief, state, pr,"
            " created_at, updated_at)"
            " VALUES ('t-x-1', ?, 'work', 'Task X1', 'b', 'cancelled', NULL, 1120.0, 1400.0)",
            (oid_x,),
        )

        # -- Isolated Judge session (order_id = exp_id!) + completed experiment_judgements row
        # claude-sonnet-5: input=100k ($0.20), output=10k ($0.10), cache_read=500k ($0.10),
        #   calls=5 -> $0.40
        _insert_session(
            conn,
            session_id="s-judge-1",
            order_id=exp_id,
            role="reviewer",
            vendor="claude",
            model="claude-sonnet-5",
            usage=_usage_json(
                "claude-sonnet-5", input_=100_000, output=10_000, cache_read=500_000, api_calls=5
            ),
            created_at=1800.0,
        )
        label_map = {"A": "agy-arm", "B": "codex-arm", "C": "claude-arm"}
        scores_payload = {
            "arms": {
                "agy-arm": {
                    "scores": {
                        "correctness": 5,
                        "completeness": 5,
                        "architecture": 4,
                        "tests": 5,
                        "diff_hygiene": 5,
                    },
                    "external_bugs": [],
                    "summary": "Zero bugs and tightest diff.",
                },
                "claude-arm": {
                    "scores": {
                        "correctness": 4,
                        "completeness": 4,
                        "architecture": 5,
                        "tests": 4,
                        "diff_hygiene": 4,
                    },
                    "external_bugs": [
                        {
                            "severity": "major",
                            "file": "src/demo.py",
                            "line": 42,
                            "description": "Missing null guard on empty payload.",
                        }
                    ],
                    "summary": "Solid architecture, one major bug.",
                },
                "codex-arm": {
                    "scores": {
                        "correctness": 3,
                        "completeness": 3,
                        "architecture": 3,
                        "tests": 3,
                        "diff_hygiene": 3,
                    },
                    "external_bugs": [
                        {
                            "severity": "blocker",
                            "file": "src/core.py",
                            "line": 88,
                            "description": "Unhandled exception in write path.",
                        },
                        {
                            "severity": "minor",
                            "file": "src/core.py",
                            "line": 12,
                            "description": "Unused import.",
                        },
                    ],
                    "summary": "Has a blocker and unused code.",
                },
            },
            "rationale": (
                "agy-arm has zero bugs and highest rubric mean; claude-arm beats codex-arm."
            ),
        }
        conn.execute(
            "INSERT INTO experiment_judgements (judgement_id, exp_id, session_id, judge_vendor,"
            " judge_model, judge_effort, seed, label_map_json, state, winner_arm, ranking_json,"
            " scores_json, raw_json, error, created_at, completed_at)"
            " VALUES ('j-1', ?, 's-judge-1', 'claude', 'claude-sonnet-5', 'high', 7, ?,"
            " 'completed', 'agy-arm', ?, ?, NULL, NULL, 1800.0, 1850.0)",
            (
                exp_id,
                json.dumps(label_map),
                json.dumps(["agy-arm", "claude-arm", "codex-arm"]),
                json.dumps(scores_payload),
            ),
        )
    return now


# -- 1. Full 3-arm scorecard: all 6 sections, exact numbers, judge cost isolation, baselines


def test_build_scorecard_3arm_all_sections_and_judge_cost_isolation(conn):
    now = _populate_rich_3arm(conn)
    card = exp_report.build_scorecard(conn, "exp-3arm", now=now)

    assert card["ok"] is True
    assert card["exp_id"] == "exp-3arm"
    assert card["arm_count"] == 3
    assert card["baseline_arm"] == "claude-arm"
    assert [a["arm_name"] for a in card["arms"]] == ["claude-arm", "agy-arm", "codex-arm"]
    assert card["latest_judgement_id"] == "j-1"

    c_arm, a_arm, x_arm = card["arms"]

    # Section 0: Profile & Harness
    assert c_arm["profile"]["vendor"] == "claude"
    assert c_arm["profile"]["model"] == "claude-opus-5"
    assert c_arm["profile"]["effort"] == "high"
    assert c_arm["profile"]["harness_label"] == "default@1-claude"
    assert c_arm["profile"]["bundle_name"] == "default"
    assert c_arm["profile"]["bundle_version"] == "1"
    assert c_arm["profile"]["bundle_ref"] == "default@1"
    assert len(c_arm["profile"]["bundle_hash"]) == 64
    assert c_arm["profile"]["bundle_hash_short"] == c_arm["profile"]["bundle_hash"][:12]
    assert c_arm["profile"]["harness_kind"] == "bundle"
    assert c_arm["profile"]["role_subclusters"] == {"lead": False, "worker": False}
    assert c_arm["profile"]["validation_contract"] == "outer_owns_review"
    assert c_arm["profile"]["state"] == "merged"
    assert c_arm["profile"]["main_pr"] == 101
    assert c_arm["profile"]["main_moved"] is False

    assert a_arm["profile"]["vendor"] == "agy"
    assert a_arm["profile"]["harness_label"] == "default@1-agy-sub"
    assert a_arm["profile"]["role_subclusters"] == {"integrator": True, "worker": True}
    assert a_arm["profile"]["main_moved"] is True

    assert x_arm["profile"]["vendor"] == "codex"
    assert x_arm["profile"]["main_pr"] == 103
    assert x_arm["profile"]["main_moved"] is False

    # Section 1: Cost & Tokens (plus E12 judge cost isolation!)
    # Claude arm: $1.35 (judge's $0.40 MUST NOT be included!)
    assert c_arm["cost"]["usd_total"] == pytest.approx(1.35)
    assert c_arm["cost"]["usd_cluster"] == pytest.approx(1.35)
    assert c_arm["cost"]["usd_by_role"]["lead"]["usd"] == pytest.approx(0.50)
    assert c_arm["cost"]["usd_by_role"]["workers"]["usd"] == pytest.approx(0.85)
    assert c_arm["cost"]["tokens_by_class"]["input"] == 100_000
    assert c_arm["cost"]["tokens_by_class"]["cache_read"] == 200_000
    assert c_arm["cost"]["tokens_by_class"]["cache_write"] == 40_000
    assert c_arm["cost"]["tokens_by_class"]["output"] == 20_000
    assert c_arm["cost"]["cache_hit_rate"] == pytest.approx(200_000 / 340_000, abs=1e-4)
    assert c_arm["cost"]["calls_or_turns"] == 12
    assert c_arm["cost"]["usage_unit"] == "api_calls"
    assert c_arm["cost"]["subagents_folded"] is False

    # AGY arm: non-null USD $0.85, turns, subagents_folded=True
    assert a_arm["cost"]["usd_total"] == pytest.approx(0.85)
    assert a_arm["cost"]["usage_unit"] == "turns"
    assert a_arm["cost"]["calls_or_turns"] == 18
    assert a_arm["cost"]["subagents_folded"] is True
    assert a_arm["cost"]["cache_hit_rate"] == pytest.approx(320_000 / 520_000, abs=1e-4)

    # Codex arm: non-null USD $1.47, turns, subagents_folded=False
    assert x_arm["cost"]["usd_total"] == pytest.approx(1.47)
    assert x_arm["cost"]["usage_unit"] == "turns"
    assert x_arm["cost"]["calls_or_turns"] == 15
    assert x_arm["cost"]["subagents_folded"] is False
    assert x_arm["cost"]["cache_hit_rate"] == pytest.approx(0.5)

    # Section 2: Autonomy & Clarifications
    assert c_arm["autonomy"]["human_escalations"] == 2
    assert c_arm["autonomy"]["human_wait_s"] == pytest.approx(165.0)
    assert c_arm["autonomy"]["internal_questions"] == 1
    assert c_arm["autonomy"]["stalls"]["count"] == 2  # surfaced duplicate excluded!
    assert c_arm["autonomy"]["stalls"]["stalled_s"] == pytest.approx(30.0)
    assert c_arm["autonomy"]["stalls"]["blocked_s"] == pytest.approx(20.0)
    assert c_arm["autonomy"]["turn_recoveries"] == 1
    assert c_arm["autonomy"]["guard_refusals"] == {
        "total": 3,
        "by_rule": {"push_default": 1, "role_no_edit": 2},
    }
    assert c_arm["autonomy"]["pauses"] == {
        "count": 1,
        "paused_usage_limit_s": 60.0,
        "paused_other_s": 0.0,
    }
    assert x_arm["autonomy"]["pauses"] == {
        "count": 1,
        "paused_usage_limit_s": 0.0,
        "paused_other_s": 30.0,
    }

    # Section 3: Velocity & Turns
    assert c_arm["velocity"]["wall_s"] == pytest.approx(700.0)  # 1700 - 1000
    # 700 - 100(held) - 60(pause) - 100(ready) = 440
    assert c_arm["velocity"]["working_s"] == pytest.approx(440.0)
    assert set(c_arm["velocity"]["phases"].keys()) == {
        "held",
        "work",
        "review",
        "review_repair",
        "ci_repair",
        "finishing",
        "waiting_on_orders",
        "waiting_for_merge",
    }
    assert c_arm["velocity"]["phases"]["held"] == pytest.approx(100.0)
    assert c_arm["velocity"]["phases"]["review"] == pytest.approx(90.0)  # 50s + 40s
    assert c_arm["velocity"]["phases"]["review_repair"] == pytest.approx(50.0)  # 1350..1400
    assert c_arm["velocity"]["phases"]["ci_repair"] == pytest.approx(60.0)  # 1500..1560
    assert c_arm["velocity"]["phases"]["finishing"] == pytest.approx(60.0)  # 20 + 40
    assert c_arm["velocity"]["phases"]["waiting_for_merge"] == pytest.approx(100.0)
    assert c_arm["velocity"]["phases"]["work"] == pytest.approx(180.0)
    # 180 - 30(stalled) - 20(blocked) = 130
    assert c_arm["velocity"]["work_active_s"] == pytest.approx(130.0)
    assert c_arm["velocity"]["sessions_total"] == 4
    assert c_arm["velocity"]["sessions_by_role"] == {"lead": 1, "reviewer": 2, "worker": 1}
    assert c_arm["velocity"]["resumes"] == 2
    assert c_arm["velocity"]["respawns"] == 3  # 2 worker + 1 lead_respawns
    assert c_arm["velocity"]["tasks"] == {
        "created": 2,
        "integrated": 1,
        "failed": 1,
        "cancelled": 0,
        "reopened": 1,
    }
    assert x_arm["velocity"]["tasks"]["cancelled"] == 1

    # Section 4: Internal Quality
    assert c_arm["internal_quality"]["internal_prs"] == 1
    assert c_arm["internal_quality"]["review_rounds"] == 2
    assert c_arm["internal_quality"]["first_pass_rate"] == pytest.approx(0.0)
    assert c_arm["internal_quality"]["internal_findings"] == 3
    assert c_arm["internal_quality"]["ci_red_repairs"] == 2  # 1 task + 1 final
    assert c_arm["internal_quality"]["ci_red_repairs_task"] == 1
    assert c_arm["internal_quality"]["ci_red_repairs_final"] == 1
    assert c_arm["internal_quality"]["review_redrives"] == 1
    assert c_arm["internal_quality"]["final_diff_stat"] == {
        "files_changed": 4,
        "insertions": 180,
        "deletions": 25,
    }
    assert a_arm["internal_quality"]["first_pass_rate"] == pytest.approx(1.0)
    assert a_arm["internal_quality"]["internal_findings"] == 1

    # Section 5: External Judge & isolated judge cost
    assert a_arm["external_judge"]["rank"] == 1
    assert a_arm["external_judge"]["is_winner"] is True
    assert a_arm["external_judge"]["winner"] == "agy-arm"
    assert a_arm["external_judge"]["scores"]["mean"] == pytest.approx(4.8)
    assert a_arm["external_judge"]["external_bugs"]["total"] == 0

    assert c_arm["external_judge"]["rank"] == 2
    assert c_arm["external_judge"]["scores"]["mean"] == pytest.approx(4.2)
    assert c_arm["external_judge"]["external_bugs"]["total"] == 1
    assert c_arm["external_judge"]["external_bugs"]["major"] == 1
    assert len(c_arm["external_judge"]["external_bugs"]["items"]) == 1

    assert x_arm["external_judge"]["rank"] == 3
    assert x_arm["external_judge"]["scores"]["mean"] == pytest.approx(3.0)
    assert x_arm["external_judge"]["external_bugs"]["total"] == 2
    assert x_arm["external_judge"]["external_bugs"]["blocker"] == 1
    assert x_arm["external_judge"]["external_bugs"]["minor"] == 1

    assert len(card["judgements"]) == 1
    j0 = card["judgements"][0]
    assert j0["judgement_id"] == "j-1"
    assert j0["cost_usd"] == pytest.approx(0.40)
    assert j0["usage"]["api_calls"] == 5
    assert j0["usage_unit"] == "api_calls"

    # Default baseline deltas (vs arm 0: claude-arm)
    assert c_arm["is_baseline"] is True
    assert c_arm["deltas_vs_baseline"] is None
    assert a_arm["deltas_vs_baseline"]["usd_total"] == pytest.approx(-0.50)
    assert a_arm["deltas_vs_baseline"]["human_escalations"] == -2
    assert a_arm["deltas_vs_baseline"]["stalls"] == -2
    assert a_arm["deltas_vs_baseline"]["guard_refusals"] == -3
    assert a_arm["deltas_vs_baseline"]["internal_findings"] == -2
    assert a_arm["deltas_vs_baseline"]["first_pass_rate"] == pytest.approx(1.0)
    assert a_arm["deltas_vs_baseline"]["judge_mean_score"] == pytest.approx(0.60)
    assert a_arm["deltas_vs_baseline"]["external_bugs_total"] == -1
    assert x_arm["deltas_vs_baseline"]["usd_total"] == pytest.approx(0.12)
    assert x_arm["deltas_vs_baseline"]["first_pass_rate"] is None  # codex has no reviewed PRs
    assert x_arm["deltas_vs_baseline"]["judge_mean_score"] == pytest.approx(-1.20)
    assert x_arm["deltas_vs_baseline"]["external_bugs_total"] == 1


def test_explicit_non_zero_baseline_deltas(conn):
    now = _populate_rich_3arm(conn)
    card = exp_report.build_scorecard(conn, "exp-3arm", baseline="agy-arm", now=now)

    assert card["baseline_arm"] == "agy-arm"
    by_name = {a["arm_name"]: a for a in card["arms"]}
    assert by_name["agy-arm"]["is_baseline"] is True
    assert by_name["agy-arm"]["deltas_vs_baseline"] is None
    assert by_name["claude-arm"]["deltas_vs_baseline"]["usd_total"] == pytest.approx(0.50)
    assert by_name["claude-arm"]["deltas_vs_baseline"]["judge_mean_score"] == pytest.approx(-0.60)
    assert by_name["codex-arm"]["deltas_vs_baseline"]["usd_total"] == pytest.approx(0.62)
    assert by_name["codex-arm"]["deltas_vs_baseline"]["external_bugs_total"] == 2
    assert set(card["deltas"].keys()) == {"claude-arm", "codex-arm"}


# -- 2. Text & Markdown renderers (N=2 and N=3 columns, all 6 sections)


def test_render_text_and_markdown_3arm(conn):
    now = _populate_rich_3arm(conn)
    card = exp_report.build_scorecard(conn, "exp-3arm", now=now)

    text = exp_report.render_text(card)
    md = exp_report.render_markdown(card)

    for rendered in (text, md):
        # All 6 sections + Deltas section present
        assert "0. Profile & Harness" in rendered
        assert "1. Cost & Tokens" in rendered
        assert "2. Autonomy & Clarifications" in rendered
        assert "3. Velocity & Turns" in rendered
        assert "4. Internal Quality" in rendered
        assert "5. External Final-PR Review (Blind Judge)" in rendered
        assert "Deltas vs Baseline (claude-arm)" in rendered
        # Arm columns
        assert "claude-arm (base)" in rendered
        assert "agy-arm" in rendered
        assert "codex-arm" in rendered
        # Harness labels & short bundle hashes
        assert "default@1-claude" in rendered
        assert "default@1-agy-sub" in rendered
        assert card["arms"][0]["profile"]["bundle_hash_short"] in rendered
        # Non-null USD for claude, agy, codex
        assert "$1.35" in rendered
        assert "$0.85" in rendered
        assert "$1.47" in rendered
        # api_calls vs turns labeling & subagents_folded note
        assert "12 api_calls" in rendered
        assert "18 turns" in rendered
        assert "15 turns" in rendered
        assert "yes (folded in parent)" in rendered
        # Judge scores, ranks, bugs, isolated judge cost
        assert "#1 (winner)" in rendered
        assert "4.80/5" in rendered
        assert "src/core.py:88" in rendered
        assert "$0.40" in rendered
        # Baseline deltas
        assert "-$0.50" in rendered
        assert "+0.60" in rendered

    # Verify Markdown actually produces 4-column GFM tables (Metric + 3 arms)
    header_line = "| Metric | claude-arm (base) | agy-arm | codex-arm |"
    assert md.count(header_line) == 7


# -- 3. N=2 experiment with missing/uncompleted judgements & unpriced models


def test_2arm_missing_judgement_and_unpriced_model_and_overlay(conn, cluster_home):
    spec = expfile.parse_spec({
        "exp_id": "exp-2arm",
        "kind": "work",
        "project": "demo",
        "repo": "owner/demo",
        "default_branch": "main",
        "title": "Two-Arm Unpriced Preview Test",
        "brief": "Compare unpriced preview model against priced model.",
        "test_cmd": "uv run pytest",
        "arms": {
            "preview": {
                "vendor": "agy",
                "model": "gemini-4-neon",
                "effort": "high",
                "harness_label": "default@1-neon",
            },
            "priced": {
                "vendor": "claude",
                "model": "claude-opus-5",
                "effort": "high",
                "harness_label": "default@1-opus",
            },
        },
    })
    experiments.push_experiment(conn, spec, base_sha=SHA_BASE, release=True, now=1000.0)

    with db.write(conn):
        _insert_session(
            conn,
            session_id="s-2-a",
            order_id="exp-2arm--preview",
            role="lead",
            vendor="agy",
            model="gemini-4-neon",
            usage=_usage_json(
                "gemini-4-neon", input_=100_000, output=20_000, cache_read=100_000, api_calls=6
            ),
            created_at=1010.0,
        )
        _insert_session(
            conn,
            session_id="s-2-b",
            order_id="exp-2arm--priced",
            role="lead",
            vendor="claude",
            model="claude-opus-5",
            usage=_usage_json(
                "claude-opus-5", input_=100_000, output=20_000, cache_read=100_000, api_calls=9
            ),
            created_at=1010.0,
        )
        # Insert a failed/uncompleted judgement (must NOT populate arm.external_judge)
        conn.execute(
            "INSERT INTO experiment_judgements (judgement_id, exp_id, session_id, judge_vendor,"
            " judge_model, judge_effort, seed, label_map_json, state, error, created_at)"
            " VALUES ('j-fail', 'exp-2arm', NULL, 'claude', 'claude-opus-5', 'high', 1,"
            " '{\"A\": \"preview\", \"B\": \"priced\"}', 'failed', 'timeout', 1050.0)"
        )

    card = exp_report.build_scorecard(conn, "exp-2arm", cluster_home=cluster_home, now=1200.0)
    assert card["arm_count"] == 2
    assert card["latest_judgement_id"] is None
    assert len(card["judgements"]) == 1
    assert card["judgements"][0]["state"] == "failed"

    arm_preview, arm_priced = card["arms"]
    assert arm_preview["cost"]["usd_total"] is None
    assert "model_unpriced" in arm_preview["cost"]["known_gaps"]
    assert arm_priced["cost"]["usd_total"] is not None
    assert arm_preview["external_judge"] is None
    assert arm_priced["external_judge"] is None
    # Delta is None whenever either arm lacks a value
    assert arm_priced["deltas_vs_baseline"]["usd_total"] is None
    assert arm_priced["deltas_vs_baseline"]["judge_mean_score"] is None
    assert arm_priced["deltas_vs_baseline"]["external_bugs_total"] is None

    text = exp_report.render_text(card)
    md = exp_report.render_markdown(card)
    assert "No completed blind judge evaluation yet." in text
    assert "No completed blind judge evaluation yet." in md
    assert "| Metric | preview (base) | priced |" in md

    # Adding $CLUSTER_HOME/prices.toml overlay with merge = true prices gemini-4-neon cleanly
    (cluster_home / "prices.toml").write_text(
        """
[meta]
merge = true

[models."gemini-4-neon"]
input = 1.25
output = 10.0
cache_read = 0.3125
""".strip()
        + "\n",
        encoding="utf-8",
    )
    priced_card = exp_report.build_scorecard(
        conn, "exp-2arm", cluster_home=cluster_home, now=1200.0
    )
    assert priced_card["arms"][0]["cost"]["usd_total"] == pytest.approx(0.3563, abs=1e-4)
    assert priced_card["arms"][1]["deltas_vs_baseline"]["usd_total"] is not None


# -- 4. CLI dispatch & error handling


def test_cli_dispatch_json_markdown_text_and_errors(conn, capsys):
    _populate_rich_3arm(conn)

    # --json
    capsys.readouterr()
    code = main(["exp", "report", "exp-3arm", "--json"])
    assert code == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert len(lines) == 1
    data = json.loads(lines[0])
    assert data["ok"] is True
    assert data["exp_id"] == "exp-3arm"
    assert data["baseline_arm"] == "claude-arm"

    # --json --baseline agy-arm
    capsys.readouterr()
    code = main(["exp", "report", "exp-3arm", "--baseline", "agy-arm", "--json"])
    assert code == 0
    data2 = json.loads(capsys.readouterr().out.strip())
    assert data2["baseline_arm"] == "agy-arm"

    # --markdown
    capsys.readouterr()
    code = main(["exp", "report", "exp-3arm", "--markdown"])
    assert code == 0
    md_out = capsys.readouterr().out
    assert "# Experiment Scorecard:" in md_out
    assert "| Metric | claude-arm (base) | agy-arm | codex-arm |" in md_out

    # default plain text
    capsys.readouterr()
    code = main(["exp", "report", "exp-3arm"])
    assert code == 0
    txt_out = capsys.readouterr().out
    assert "== 0. Profile & Harness ==" in txt_out
    assert "== 5. External Final-PR Review (Blind Judge) ==" in txt_out

    # Unknown experiment -> exit 1 (`unknown_experiment`)
    capsys.readouterr()
    code = main(["exp", "report", "no-such-exp", "--json"])
    assert code == 1
    err = json.loads(capsys.readouterr().out.strip())
    assert err["ok"] is False and err["error"] == "unknown_experiment"

    # Unknown baseline arm -> exit 2 (`bad_args`)
    capsys.readouterr()
    code = main(["exp", "report", "exp-3arm", "--baseline", "ghost-arm", "--json"])
    assert code == 2
    err = json.loads(capsys.readouterr().out.strip())
    assert err["ok"] is False and err["error"] == "bad_args"

    # Mutually exclusive --json and --markdown -> exit 2 (`bad_args`)
    capsys.readouterr()
    code = main(["exp", "report", "exp-3arm", "--json", "--markdown"])
    assert code == 2
    err = json.loads(capsys.readouterr().out.strip())
    assert err["ok"] is False and err["error"] == "bad_args"


# -- 5. Multiple judgements (ordering + latest completed) & open client wait span


def test_multiple_judgements_latest_completed_and_open_client_wait(conn):
    now = _populate_rich_3arm(conn)
    exp_id = "exp-3arm"
    oid_a = f"{exp_id}--agy-arm"

    with db.write(conn):
        # Add an open (unanswered) client-owned question on agy-arm escalated at t=2400 -> 100s wait
        conn.execute(
            "INSERT INTO questions (question_id, order_id, asker_session_id, owner, level, text,"
            " state, created_at) VALUES"
            " ('q-a-open', ?, 's-a-lead', 'client', 2, 'Waiting?', 'open', 2350.0)",
            (oid_a,),
        )
        events.append_for_order(
            conn,
            "escalated",
            oid_a,
            ts=2400.0,
            question_id="q-a-open",
            from_owner="s-a-lead",
            to_owner="client",
        )

        # Second judge session (order_id = exp_id) using gemini-2.5-pro ($0.25 + $0.10 = $0.35)
        _insert_session(
            conn,
            session_id="s-judge-2",
            order_id=exp_id,
            role="reviewer",
            vendor="agy",
            model="gemini-2.5-pro",
            usage=_usage_json(
                "gemini-2.5-pro", input_=200_000, output=10_000, cache_read=0, api_calls=4
            ),
            created_at=1900.0,
        )
        # Second completed judgement reversing winner via raw_json fallback + label_map
        lmap2 = {"A": "claude-arm", "B": "agy-arm", "C": "codex-arm"}
        raw2 = {
            "arms": {
                "A": {
                    "scores": {
                        "correctness": 5,
                        "completeness": 5,
                        "architecture": 5,
                        "tests": 5,
                        "diff_hygiene": 5,
                    },
                    "external_bugs": [],
                    "summary": "Top score on pass 2 | pipe safe.",
                },
                "B": {
                    "scores": {
                        "correctness": 4,
                        "completeness": 4,
                        "architecture": 4,
                        "tests": 4,
                        "diff_hygiene": 4,
                    },
                    "external_bugs": [],
                },
                "C": {
                    "scores": {
                        "correctness": 3,
                        "completeness": 3,
                        "architecture": 3,
                        "tests": 3,
                        "diff_hygiene": 3,
                    },
                    "external_bugs": [],
                },
            },
            "ranking": ["A", "B", "C"],
            "winner": "A",
            "rationale": "Pass 2 prefers claude-arm.",
        }
        conn.execute(
            "INSERT INTO experiment_judgements (judgement_id, exp_id, session_id, judge_vendor,"
            " judge_model, judge_effort, seed, label_map_json, state, winner_arm, ranking_json,"
            " scores_json, raw_json, error, created_at, completed_at)"
            " VALUES ('j-2', ?, 's-judge-2', 'agy', 'gemini-2.5-pro', 'high', 99, ?, 'completed',"
            " 'claude-arm', ?, NULL, ?, NULL, 1900.0, 1950.0)",
            (
                exp_id,
                json.dumps(lmap2),
                json.dumps(["claude-arm", "agy-arm", "codex-arm"]),
                json.dumps(raw2),
            ),
        )
        # Third judgement still running (must NOT override latest completed j-2)
        conn.execute(
            "INSERT INTO experiment_judgements (judgement_id, exp_id, session_id, judge_vendor,"
            " judge_model, judge_effort, seed, label_map_json, state, created_at)"
            " VALUES ('j-3', ?, NULL, 'codex', 'gpt-5.4', 'high', 100, ?, 'running', 2000.0)",
            (exp_id, json.dumps(lmap2)),
        )

    card = exp_report.build_scorecard(conn, exp_id, now=now)
    assert [j["judgement_id"] for j in card["judgements"]] == ["j-1", "j-2", "j-3"]
    assert card["latest_judgement_id"] == "j-2"
    assert card["judgements"][0]["cost_usd"] == pytest.approx(0.40)
    assert card["judgements"][1]["cost_usd"] == pytest.approx(0.35)
    assert card["judgements"][1]["usage_unit"] == "turns"
    assert card["judgements"][2]["cost_usd"] is None

    by_name = {a["arm_name"]: a for a in card["arms"]}
    # Arm costs stay strictly isolated from BOTH judge sessions ($0.40 and $0.35)
    assert by_name["claude-arm"]["cost"]["usd_total"] == pytest.approx(1.35)
    assert by_name["agy-arm"]["cost"]["usd_total"] == pytest.approx(0.85)
    # Latest completed judgement j-2 mapped via raw_json + label_map
    assert by_name["claude-arm"]["external_judge"]["judgement_id"] == "j-2"
    assert by_name["claude-arm"]["external_judge"]["rank"] == 1
    assert by_name["claude-arm"]["external_judge"]["scores"]["mean"] == pytest.approx(5.0)
    # Open client-escalated question wait span = 2500 - 2400 = 100s
    assert by_name["agy-arm"]["autonomy"]["human_escalations"] == 1
    assert by_name["agy-arm"]["autonomy"]["human_wait_s"] == pytest.approx(100.0)


# -- 6. Abandoned session respawns clamping & duration rounding edge cases


def test_abandoned_session_respawns_clamped_and_fmt_dur_rounding(conn):
    now = _populate_rich_3arm(conn)
    exp_id = "exp-3arm"
    oid_a = f"{exp_id}--agy-arm"
    oid_c = f"{exp_id}--claude-arm"

    with db.write(conn):
        # sessions.ABANDONED == -1 on agy-arm (0 real respawns) and claude-arm (3 real respawns)
        _insert_session(
            conn,
            session_id="s-a-abandoned",
            order_id=oid_a,
            role="worker",
            vendor="agy",
            model="gemini-2.5-pro",
            usage=None,
            created_at=1200.0,
            state="lost",
            respawns=-1,
        )
        _insert_session(
            conn,
            session_id="s-c-abandoned",
            order_id=oid_c,
            role="worker",
            vendor="claude",
            model="claude-opus-5",
            usage=None,
            created_at=1200.0,
            state="lost",
            respawns=-1,
        )

    card = exp_report.build_scorecard(conn, exp_id, now=now)
    by_name = {a["arm_name"]: a for a in card["arms"]}
    assert by_name["agy-arm"]["velocity"]["respawns"] == 0
    assert by_name["claude-arm"]["velocity"]["respawns"] == 3
    assert by_name["agy-arm"]["deltas_vs_baseline"]["respawns"] == -3

    # Duration rounding edge cases
    assert exp_report._fmt_dur(None) == "-"
    assert exp_report._fmt_dur(0.0) == "0s"
    assert exp_report._fmt_dur(-0.1) == "0s"
    assert exp_report._fmt_dur(0.1) == "0s"
    assert exp_report._fmt_dur(59.6) == "1m"
    assert exp_report._fmt_dur(119.6) == "2m"
    assert exp_report._fmt_dur(3599.6) == "1h00"
    assert exp_report._fmt_dur(-119.6) == "-2m"
    assert exp_report._fmt_dur(65.0) == "1m05s"
    assert exp_report._fmt_delta(-0.1, "dur") == "0s"
    assert exp_report._fmt_delta(0.1, "dur") == "0s"
    assert exp_report._fmt_delta(59.6, "dur") == "+1m"
    assert exp_report._fmt_delta(-119.6, "dur") == "-2m"


# -- 7. v4 store safety (experiments table absent)


def test_build_scorecard_safe_on_v4_store(tmp_path):
    v4_path = tmp_path / "v4.db"
    v4_conn = sqlite3.connect(v4_path, isolation_level=None)
    v4_conn.row_factory = sqlite3.Row
    try:
        for ver in (1, 2, 3, 4):
            for stmt in schema.MIGRATIONS[ver]:
                v4_conn.execute(stmt)
        v4_conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('schema_version', '4')")
        with pytest.raises(VerbError) as exc:
            exp_report.build_scorecard(v4_conn, "exp-any")
        assert exc.value.error == "unknown_experiment"
    finally:
        v4_conn.close()
