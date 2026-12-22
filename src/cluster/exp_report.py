# cluster hook protocol 1
"""N-arm experiment side-by-side scorecard (`cluster exp report <exp_id>`)

Implements Decisions E9 and E12 (`docs/decisions/experiments.md`):
- Single `db.read()` snapshot (or shares the caller's active read snapshot, e.g. `ui/snapshot.py`),
  plus read-only `leadview.client_state()` and `prices.load()`.
- V4-safe (checks table existence via `status.has_table`); missing values are `None` / `"-"`,
  never guessed.
- Covers all 6 scorecard sections per arm in `arm_order`:
  0. Profile & Harness
  1. Cost & Tokens
  2. Autonomy & Clarifications
  3. Velocity & Turns
  4. Internal Quality
  5. External Final-PR Review (Blind Judge) + isolated judge session cost/usage
     (`order_id = exp_id`)
- Baseline deltas (`--baseline <arm>`, default arm 0).
- Renderers: JSON (returned dict), CLI text table (`render_text`), and GFM Markdown
  (`render_markdown`) with metrics as rows and N arms as columns.
"""

import json
import re
import sqlite3
import statistics
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import (
    CONTRACT,
    db,
    leadview,
    ordercost,
    phases,
    prices,
    status,
    subagents,
    telemetry,
    vendors,
)
from .errors import VerbError

RUBRIC_DIMS = ("correctness", "completeness", "architecture", "tests", "diff_hygiene")
ROLE_COLS = ("lead", "workers", "reviewers", "integrator", "client_lead")
TOKEN_CLASSES = ("input", "cache_read", "cache_write", "output")
TERMINAL_ORDERS = frozenset({"merged", "cancelled", "failed"})


def _load_json(raw: str | None) -> Any:
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None


def _client_state(home_dir: Path | None) -> dict[str, Any]:
    if home_dir is None:
        return leadview.client_state()
    try:
        raw = json.loads((home_dir / "client" / "state.json").read_text("utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _order_end(order: sqlite3.Row, cost: dict[str, Any], now: float) -> float:
    ended = cost.get("ended_at")
    if isinstance(ended, int | float):
        return float(ended)
    if order["state"] in TERMINAL_ORDERS:
        return float(order["updated_at"])
    return now


def _autonomy_metrics(conn: sqlite3.Connection, order: sqlite3.Row, cost: dict[str, Any],
                      now: float) -> dict[str, Any]:
    oid = order["order_id"]
    end_ts = _order_end(order, cost, now)

    # Questions: human escalations (reaching owner='client' or answered_by='client')
    # and internal questions (worker->lead answered without client)
    q_rows = conn.execute(
        "SELECT * FROM questions WHERE order_id = ? ORDER BY created_at, rowid", (oid,)
    ).fetchall()
    ev_rows = conn.execute(
        "SELECT id, ts, type, payload FROM events WHERE order_id = ?"
        " AND type IN ('escalated', 'question_withdrawn', 'stalled', 'turn_recovery',"
        " 'guard_refused') ORDER BY id",
        (oid,),
    ).fetchall()

    client_esc_ts: dict[str, float] = {}
    withdrawn_ts: dict[str, float] = {}
    stalled_count = 0
    turn_recoveries = 0
    guard_total = 0
    guard_by_rule: dict[str, int] = {}

    for ev in ev_rows:
        typ = ev["type"]
        p = _load_json(ev["payload"])
        if not isinstance(p, dict):
            p = {}
        if typ == "escalated" and p.get("to_owner") == "client":
            qid = p.get("question_id")
            if isinstance(qid, str) and qid not in client_esc_ts:
                client_esc_ts[qid] = float(ev["ts"])
        elif typ == "question_withdrawn":
            qid = p.get("question_id")
            if isinstance(qid, str) and qid not in withdrawn_ts:
                withdrawn_ts[qid] = float(ev["ts"])
        elif typ == "stalled":
            if not p.get("surfaced"):
                stalled_count += 1
        elif typ == "turn_recovery":
            turn_recoveries += 1
        elif typ == "guard_refused":
            guard_total += 1
            rule = str(p.get("rule") or "unknown")
            guard_by_rule[rule] = guard_by_rule.get(rule, 0) + 1

    human_qids: set[str] = set()
    human_wait_s = 0.0
    for q in q_rows:
        qid = str(q["question_id"])
        reached_client = (
            q["owner"] == "client"
            or q["answered_by"] == "client"
            or qid in client_esc_ts
        )
        if not reached_client:
            continue
        human_qids.add(qid)
        start = client_esc_ts.get(qid, float(q["created_at"]))
        if q["answered_at"] is not None:
            stop = float(q["answered_at"])
        elif q["state"] == "withdrawn":
            stop = withdrawn_ts.get(qid, end_ts)
        else:
            stop = end_ts
        human_wait_s += max(0.0, stop - start)

    internal_questions = sum(
        1 for q in q_rows
        if q["state"] == "answered"
        and q["answered_by"] not in (None, "client")
        and str(q["question_id"]) not in human_qids
    )

    ph = cost.get("phases") or {}
    work_ph = ph.get("work") or {}
    rev_ph = ph.get("review") or {}
    stalled_vals = [v for v in (work_ph.get("stalled_s"), rev_ph.get("stalled_s"))
                    if isinstance(v, int | float)]
    blocked_vals = [v for v in (work_ph.get("blocked_s"), rev_ph.get("blocked_s"))
                    if isinstance(v, int | float)]
    stalled_s = round(sum(stalled_vals), 1) if stalled_vals else None
    blocked_s = round(sum(blocked_vals), 1) if blocked_vals else None

    # Pauses: count spans clamped to [pushed, end] matching ordercost._times
    cluster_evs = ordercost._cluster_events(conn, oid)
    pushed = float(order["created_at"])
    raw_pauses = ordercost.pause_spans(cluster_evs, now)
    clamped_pauses = [
        (max(a, pushed), min(b, end_ts), r)
        for a, b, r in raw_pauses
        if min(b, end_ts) > max(a, pushed)
    ]

    return {
        "human_escalations": len(human_qids),
        "human_wait_s": round(human_wait_s, 1),
        "internal_questions": internal_questions,
        "stalls": {
            "count": stalled_count,
            "stalled_s": stalled_s,
            "blocked_s": blocked_s,
        },
        "turn_recoveries": turn_recoveries,
        "guard_refusals": {
            "total": guard_total,
            "by_rule": dict(sorted(guard_by_rule.items())),
        },
        "pauses": {
            "count": len(clamped_pauses),
            "paused_usage_limit_s": cost["paused_usage_limit_s"],
            "paused_other_s": cost["paused_other_s"],
        },
    }


def _velocity_metrics(conn: sqlite3.Connection, order: sqlite3.Row, cost: dict[str, Any],
                      tel: dict[str, Any]) -> dict[str, Any]:
    oid = order["order_id"]
    ph = cost.get("phases") or {}
    phase_nets: dict[str, float | None] = {
        name: (ph.get(name) or {}).get("net_s") for name in phases.PHASES
    }
    work_active_s = (ph.get("work") or {}).get("active_s")

    session_rows = conn.execute(
        "SELECT session_id, role, respawns FROM sessions WHERE order_id = ?", (oid,)
    ).fetchall()
    by_role: dict[str, int] = {}
    session_respawns = 0
    for s in session_rows:
        role = str(s["role"])
        by_role[role] = by_role.get(role, 0) + 1
        session_respawns += max(0, int(s["respawns"] or 0))
    respawns = session_respawns + max(0, int(order["lead_respawns"] or 0))
    resumes = sum(int(v.get("resumes") or 0) for v in (tel.get("sessions") or {}).values())

    task_rows = conn.execute(
        "SELECT state, COUNT(*) AS n FROM tasks WHERE order_id = ? GROUP BY state", (oid,)
    ).fetchall()
    task_counts = {str(r["state"]): int(r["n"]) for r in task_rows}
    reopen_rows = conn.execute(
        "SELECT payload FROM events WHERE order_id = ? AND type = 'reopen'", (oid,)
    ).fetchall()
    reopened = 0
    for r in reopen_rows:
        p = _load_json(r["payload"])
        if not isinstance(p, dict) or p.get("phase") in (None, "requested"):
            reopened += 1

    return {
        "wall_s": cost["wall_s"],
        "working_s": cost["working_s"],
        "phases": phase_nets,
        "work_active_s": work_active_s,
        "sessions_total": len(session_rows),
        "sessions_by_role": dict(sorted(by_role.items())),
        "resumes": resumes,
        "respawns": respawns,
        "tasks": {
            "created": sum(task_counts.values()),
            "integrated": task_counts.get("integrated", 0),
            "failed": task_counts.get("failed", 0),
            "cancelled": task_counts.get("cancelled", 0),
            "reopened": reopened,
        },
    }


def _quality_metrics(conn: sqlite3.Connection, order: sqlite3.Row, arm: sqlite3.Row,
                     cost: dict[str, Any], tel: dict[str, Any]) -> dict[str, Any]:
    oid = order["order_id"]
    totals = tel["totals"]
    pr_rows = conn.execute(
        "SELECT number, base FROM prs WHERE order_id = ?", (oid,)
    ).fetchall()
    internal_nums = {
        int(p["number"]) for p in pr_rows
        if p["number"] != order["main_pr"] and p["base"] != order["default_branch"]
    }
    findings_vals: list[int] = []
    review_count_internal = 0
    for num in internal_nums:
        pr_tel = tel["prs"].get(num) or {}
        for rev in pr_tel.get("reviews") or []:
            review_count_internal += 1
            if isinstance(rev.get("findings"), int):
                findings_vals.append(int(rev["findings"]))
    if review_count_internal == 0:
        internal_findings: int | None = 0
    elif findings_vals:
        internal_findings = sum(findings_vals)
    else:
        internal_findings = None

    ci_task = int(totals.get("ci_red_repairs") or 0)
    ci_final = int((cost.get("phases") or {}).get("ci_repairs") or 0)
    diff_stat = _load_json(arm["diff_stat_json"])
    if not isinstance(diff_stat, dict):
        diff_stat = None

    return {
        "internal_prs": int(totals.get("prs") or 0),
        "review_rounds": int(totals.get("review_rounds") or 0),
        "first_pass_rate": totals.get("first_pass_rate"),
        "first_pass_prs": int(totals.get("first_pass_prs") or 0),
        "reviewed_prs": int(totals.get("reviewed_prs") or 0),
        "internal_findings": internal_findings,
        "ci_red_repairs": ci_task + ci_final,
        "ci_red_repairs_task": ci_task,
        "ci_red_repairs_final": ci_final,
        "review_redrives": int(totals.get("redrives") or 0),
        "final_diff_stat": diff_stat,
    }


def _cost_metrics(order: sqlite3.Row, cost: dict[str, Any], vendor: str) -> dict[str, Any]:
    tokens = {
        k: int(cost["tokens_by_class"].get(k) or 0) for k in TOKEN_CLASSES
    }
    denom = tokens["cache_read"] + tokens["cache_write"] + tokens["input"]
    hit_rate = None if denom == 0 else round(tokens["cache_read"] / denom, 4)
    usd_by_role = {
        role: (cost["usd_by_role"].get(role) or {}).get("usd") for role in ROLE_COLS
    }
    per_call = vendors.per_call_usage(vendor)
    return {
        "usd_total": cost["usd_total"],
        "usd_cluster": cost["usd_cluster"],
        "usd_by_role": usd_by_role,
        "usd_complete": bool(cost["usd_complete"]),
        "estimated": bool(cost["estimated"]),
        "known_gaps": list(cost["known_gaps"]),
        "tokens_by_class": tokens,
        "cache_hit_rate": hit_rate,
        "calls_or_turns": cost["tokens_by_class"].get("api_calls"),
        "usage_unit": "api_calls" if per_call else "turns",
        "subagents_folded": bool(cost.get("subagents_folded") or subagents.is_folded(order)),
    }


def _profile_metrics(exp: sqlite3.Row, arm: sqlite3.Row, order: sqlite3.Row) -> dict[str, Any]:
    profile = _load_json(arm["profile_json"]) or {}
    hspec = _load_json(arm["harness_spec_json"]) or {}
    vendor = profile.get("vendor") or status.vendor_of(order)
    bhash = hspec.get("bundle_hash")
    synced = order["synced_main_sha"]
    main_moved = bool(synced is not None and synced != exp["base_sha"])
    return {
        "vendor": vendor,
        "model": profile.get("model") if "model" in profile else order["model"],
        "effort": profile.get("effort") if "effort" in profile else order["effort"],
        "harness_kind": hspec.get("kind") or "bundle",
        "harness_label": hspec.get("label") or profile.get("harness_label") or order["bundle"],
        "bundle_name": hspec.get("bundle_name"),
        "bundle_version": hspec.get("bundle_version"),
        "bundle_ref": hspec.get("bundle_ref") or profile.get("bundle") or order["bundle"],
        "bundle_hash": bhash,
        "bundle_hash_short": bhash[:12] if isinstance(bhash, str) else None,
        "role_models": profile.get("role_models") or _load_json(order["role_models"]) or {},
        "role_efforts": profile.get("role_efforts") or _load_json(order["role_efforts"]) or {},
        "role_subclusters": (
            profile.get("role_subclusters")
            if isinstance(profile.get("role_subclusters"), dict)
            else status.role_subclusters_of(order)
        ),
        "validation_contract": (
            profile.get("validation_contract") or status.validation_contract_of(order)
        ),
        "description": arm["description"],
        "state": order["state"],
        "main_pr": order["main_pr"],
        "synced_main_sha": synced,
        "main_moved": main_moved,
    }


def _judge_session_metrics(
    conn: sqlite3.Connection, exp_id: str, table: prices.Table
) -> dict[str, tuple[float | None, dict[str, Any] | None]]:
    """Query judge sessions strictly under `sessions.order_id = exp_id` (Decision E12)"""
    rows = conn.execute(
        "SELECT session_id, usage FROM sessions WHERE order_id = ?", (exp_id,)
    ).fetchall()
    out: dict[str, tuple[float | None, dict[str, Any] | None]] = {}
    for s in rows:
        usage = telemetry.session_usage(s["usage"])
        stored = _load_json(s["usage"])
        bm = stored.get("by_model") if isinstance(stored, dict) else None
        cost_usd = prices.estimate(bm, table) if isinstance(bm, dict) else None
        out[str(s["session_id"])] = (cost_usd, usage)
    return out


def _judgements(conn: sqlite3.Connection, exp_id: str,
                table: prices.Table) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    if not status.has_table(conn, "experiment_judgements"):
        return [], None
    rows = conn.execute(
        "SELECT * FROM experiment_judgements WHERE exp_id = ? ORDER BY created_at ASC, rowid ASC",
        (exp_id,),
    ).fetchall()
    session_costs = _judge_session_metrics(conn, exp_id, table)
    items: list[dict[str, Any]] = []
    latest_completed: dict[str, Any] | None = None
    for j in rows:
        label_map = _load_json(j["label_map_json"]) or {}
        ranking = _load_json(j["ranking_json"])
        scores = _load_json(j["scores_json"])
        raw = _load_json(j["raw_json"])
        rationale: str | None = None
        if isinstance(scores, dict) and isinstance(scores.get("rationale"), str):
            rationale = scores["rationale"]
        elif isinstance(raw, dict) and isinstance(raw.get("rationale"), str):
            rationale = raw["rationale"]
        sid = j["session_id"]
        cost_usd, usage = session_costs.get(str(sid), (None, None)) if sid else (None, None)
        entry = {
            "judgement_id": j["judgement_id"],
            "state": j["state"],
            "session_id": sid,
            "judge_vendor": j["judge_vendor"],
            "judge_model": j["judge_model"],
            "judge_effort": j["judge_effort"],
            "seed": j["seed"],
            "label_map": label_map,
            "winner_arm": j["winner_arm"],
            "ranking": ranking,
            "rationale": rationale,
            "scores": scores,
            "error": j["error"],
            "created_at": j["created_at"],
            "completed_at": j["completed_at"],
            "cost_usd": cost_usd,
            "usage": usage,
        }
        items.append(entry)
        if j["state"] == "completed":
            latest_completed = entry
    return items, latest_completed


def _arm_judge_view(arm_name: str, latest: dict[str, Any] | None) -> dict[str, Any] | None:
    if latest is None:
        return None
    scores_doc = latest.get("scores")
    arm_data: dict[str, Any] = {}
    if isinstance(scores_doc, dict):
        if isinstance(scores_doc.get("arms"), dict):
            arm_data = scores_doc["arms"].get(arm_name) or {}
        elif isinstance(scores_doc.get(arm_name), dict):
            arm_data = scores_doc[arm_name]
    maybe_rubric = arm_data.get("scores")
    raw_rubric: dict[str, Any] = maybe_rubric if isinstance(maybe_rubric, dict) else {}
    rubric: dict[str, int | float | None] = {}
    vals: list[int] = []
    for dim in RUBRIC_DIMS:
        v = raw_rubric.get(dim)
        if isinstance(v, int) and not isinstance(v, bool):
            rubric[dim] = v
            vals.append(v)
        else:
            rubric[dim] = None
    rubric["mean"] = round(sum(vals) / len(vals), 2) if len(vals) == len(RUBRIC_DIMS) else None

    raw_bugs = arm_data.get("external_bugs")
    bugs = [b for b in raw_bugs if isinstance(b, dict)] if isinstance(raw_bugs, list) else []
    maybe_ranking = latest.get("ranking")
    ranking: list[Any] = maybe_ranking if isinstance(maybe_ranking, list) else []
    rank = (ranking.index(arm_name) + 1) if arm_name in ranking else None

    return {
        "judgement_id": latest["judgement_id"],
        "rubric": rubric,
        "external_bugs": {
            "total": len(bugs),
            "blocker": sum(1 for b in bugs if b.get("severity") == "blocker"),
            "major": sum(1 for b in bugs if b.get("severity") == "major"),
            "minor": sum(1 for b in bugs if b.get("severity") == "minor"),
            "items": bugs,
        },
        "summary": arm_data.get("summary") if isinstance(arm_data.get("summary"), str) else None,
        "rank": rank,
        "winner": latest.get("winner_arm"),
        "is_winner": latest.get("winner_arm") == arm_name,
        "rationale": latest.get("rationale"),
        "judge_vendor": latest.get("judge_vendor"),
        "judge_model": latest.get("judge_model"),
        "label_map": latest.get("label_map") or {},
    }


def _diff(val: int | float | None, base: int | float | None,
          ndigits: int = 4) -> int | float | None:
    if val is None or base is None:
        return None
    d = val - base
    if isinstance(val, int) and isinstance(base, int):
        return d
    return round(float(d), ndigits)


def _compute_deltas(arm: dict[str, Any], base: dict[str, Any]) -> dict[str, Any]:
    ac, bc = arm["cost"], base["cost"]
    aa, ba = arm["autonomy"], base["autonomy"]
    av, bv = arm["velocity"], base["velocity"]
    aq, bq = arm["quality"], base["quality"]
    aj, bj = arm.get("judge"), base.get("judge")
    return {
        "usd_total": _diff(ac["usd_total"], bc["usd_total"], 4),
        "usd_cluster": _diff(ac["usd_cluster"], bc["usd_cluster"], 4),
        "calls_or_turns": _diff(ac["calls_or_turns"], bc["calls_or_turns"], 2),
        "cache_hit_rate": _diff(ac["cache_hit_rate"], bc["cache_hit_rate"], 4),
        "human_escalations": _diff(aa["human_escalations"], ba["human_escalations"], 0),
        "human_wait_s": _diff(aa["human_wait_s"], ba["human_wait_s"], 1),
        "stalls_count": _diff(aa["stalls"]["count"], ba["stalls"]["count"], 0),
        "guard_refusals_total": _diff(
            aa["guard_refusals"]["total"], ba["guard_refusals"]["total"], 0
        ),
        "wall_s": _diff(av["wall_s"], bv["wall_s"], 1),
        "working_s": _diff(av["working_s"], bv["working_s"], 1),
        "sessions_total": _diff(av["sessions_total"], bv["sessions_total"], 0),
        "review_rounds": _diff(aq["review_rounds"], bq["review_rounds"], 0),
        "first_pass_rate": _diff(aq["first_pass_rate"], bq["first_pass_rate"], 4),
        "internal_findings": _diff(aq["internal_findings"], bq["internal_findings"], 0),
        "ci_red_repairs": _diff(aq["ci_red_repairs"], bq["ci_red_repairs"], 0),
        "judge_mean_score": _diff(
            None if aj is None else aj["rubric"]["mean"],
            None if bj is None else bj["rubric"]["mean"],
            2,
        ),
        "external_bugs_total": _diff(
            None if aj is None else aj["external_bugs"]["total"],
            None if bj is None else bj["external_bugs"]["total"],
            0,
        ),
    }


def _build_in_read(conn: sqlite3.Connection, exp_id: str, *, baseline: str | None,
                   table: prices.Table, client: dict[str, Any], now: float) -> dict[str, Any]:
    if not status.has_table(conn, "experiments") or not status.has_table(conn, "experiment_arms"):
        raise VerbError("unknown_experiment", exp_id=exp_id)
    exp = conn.execute("SELECT * FROM experiments WHERE exp_id = ?", (exp_id,)).fetchone()
    if exp is None:
        raise VerbError("unknown_experiment", exp_id=exp_id)
    arm_rows = conn.execute(
        "SELECT * FROM experiment_arms WHERE exp_id = ? ORDER BY arm_order, arm_name", (exp_id,)
    ).fetchall()
    if not arm_rows:
        raise VerbError("unknown_experiment", exp_id=exp_id, detail="experiment has no arms")

    judgements, latest_judgement = _judgements(conn, exp_id, table)

    arms: list[dict[str, Any]] = []
    for arm in arm_rows:
        order = conn.execute(
            "SELECT * FROM orders WHERE order_id = ?", (arm["order_id"],)
        ).fetchone()
        if order is None:
            raise VerbError(
                "unknown_order", exp_id=exp_id, arm=arm["arm_name"], order_id=arm["order_id"]
            )
        profile = _profile_metrics(exp, arm, order)
        tel = telemetry.order_telemetry(conn, order, table, now)
        cost = ordercost.order_cost(conn, order, table, client, now)
        arm_entry: dict[str, Any] = {
            "arm_name": arm["arm_name"],
            "arm_order": arm["arm_order"],
            "order_id": arm["order_id"],
            "cluster_id": order["cluster_id"],
            "profile": profile,
            "cost": _cost_metrics(order, cost, profile["vendor"]),
            "autonomy": _autonomy_metrics(conn, order, cost, now),
            "velocity": _velocity_metrics(conn, order, cost, tel),
            "quality": _quality_metrics(conn, order, arm, cost, tel),
            "judge": _arm_judge_view(arm["arm_name"], latest_judgement),
        }
        arms.append(arm_entry)

    arm_names = [a["arm_name"] for a in arms]
    if baseline is None:
        baseline_arm = arm_names[0]
    else:
        if baseline not in arm_names:
            raise VerbError("unknown_arm", exp_id=exp_id, arm=baseline, arms=arm_names)
        baseline_arm = baseline
    base_entry = next(a for a in arms if a["arm_name"] == baseline_arm)
    for a in arms:
        a["deltas"] = _compute_deltas(a, base_entry)

    return {
        "ok": True,
        "contract": CONTRACT,
        "exp_id": exp["exp_id"],
        "project": exp["project"],
        "repo": exp["repo"],
        "default_branch": exp["default_branch"],
        "title": exp["title"],
        "base_sha": exp["base_sha"],
        "base_sha_short": exp["base_sha"][:12],
        "state": exp["state"],
        "winner_arm": exp["winner_arm"],
        "created_at": exp["created_at"],
        "released_at": exp["released_at"],
        "decided_at": exp["decided_at"],
        "updated_at": exp["updated_at"],
        "arm_count": len(arms),
        "baseline_arm": baseline_arm,
        "prices": table.describe(),
        "arms": arms,
        "latest_judgement": latest_judgement,
        "judgements": judgements,
    }


def build_scorecard(conn: sqlite3.Connection, exp_id: str, *, baseline: str | None = None,
                    home_dir: Path | None = None, table: prices.Table | None = None,
                    now: float | None = None) -> dict[str, Any]:
    """Compute the full N-arm scorecard in a single `db.read()` snapshot (or reuse the caller's
    active transaction when invoked from `ui/snapshot.py`). V4-safe."""
    price_table = prices.load(home_dir) if table is None else table
    client = _client_state(home_dir)
    ts = db.now() if now is None else now
    if conn.in_transaction:
        return _build_in_read(
            conn, exp_id, baseline=baseline, table=price_table, client=client, now=ts,
        )
    with db.read(conn):
        return _build_in_read(
            conn, exp_id, baseline=baseline, table=price_table, client=client, now=ts,
        )


def list_scorecards(conn: sqlite3.Connection, *, project: str | None = None,
                    home_dir: Path | None = None, table: prices.Table | None = None,
                    now: float | None = None, limit: int | None = None,
                    skip_errors: bool = False) -> list[dict[str, Any]]:
    """Build scorecards for all matching experiments (returns `[]` safely on v4 stores)"""
    price_table = prices.load(home_dir) if table is None else table
    client = _client_state(home_dir)
    ts = db.now() if now is None else now

    def _run() -> list[dict[str, Any]]:
        if not status.has_table(conn, "experiments") or not status.has_table(
            conn, "experiment_arms"
        ):
            return []
        sql = "SELECT exp_id FROM experiments"
        params: list[Any] = []
        if project is not None:
            sql += " WHERE project = ?"
            params.append(project)
        sql += " ORDER BY created_at DESC, exp_id"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        rows = conn.execute(sql, params).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            try:
                out.append(_build_in_read(
                    conn, str(r["exp_id"]), baseline=None, table=price_table,
                    client=client, now=ts,
                ))
            except VerbError:
                if not skip_errors:
                    raise
        return out

    if conn.in_transaction:
        return _run()
    with db.read(conn):
        return _run()


# -- formatting helpers & renderers (CLI text table and GFM Markdown)


def _fmt_usd(v: float | None) -> str:
    return "-" if v is None else f"${v:,.2f}"


def _fmt_delta_usd(d: float | None) -> str:
    if d is None:
        return ""
    sign = "+" if d >= 0 else "-"
    return f" ({sign}${abs(d):,.2f})"


def _fmt_dur(seconds: float | None) -> str:
    if seconds is None:
        return "-"
    s = int(round(seconds))
    if s < 60:
        return f"{s}s"
    m = s // 60
    if m < 60:
        return f"{m}m{s % 60:02d}s" if s % 60 else f"{m}m"
    return f"{m // 60}h{m % 60:02d}m"


def _fmt_delta_dur(d: float | None) -> str:
    if d is None:
        return ""
    sign = "+" if d >= 0 else "-"
    return f" ({sign}{_fmt_dur(abs(d))})"


def _fmt_k(n: int | float | None) -> str:
    if n is None:
        return "-"
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}k"
    return str(int(n)) if n == int(n) else f"{n:.1f}"


def _fmt_pct(r: float | None) -> str:
    return "-" if r is None else f"{r * 100:.1f}%"


def _fmt_int(v: int | None) -> str:
    return "-" if v is None else str(v)


def _fmt_delta_int(d: int | float | None) -> str:
    if d is None:
        return ""
    sign = "+" if d >= 0 else ""
    if isinstance(d, int) or d == int(d):
        return f" ({sign}{int(d)})"
    return f" ({sign}{d:.2f})"


def _fmt_subclusters(sc: dict[str, bool]) -> str:
    if not sc:
        return "default"
    return ",".join(f"{k}={'on' if v else 'off'}" for k, v in sorted(sc.items()))


def _fmt_diff_stat(stat: dict[str, Any] | None) -> str:
    if not stat:
        return "-"
    fc = stat.get("files_changed")
    ins = stat.get("insertions")
    dels = stat.get("deletions")
    if fc is None and ins is None and dels is None:
        return "-"
    return f"{fc or 0}f +{ins or 0}/-{dels or 0}"


def _scorecard_sections(sc: dict[str, Any]) -> list[tuple[str, list[tuple[str, list[str]]]]]:
    """Build all 6 sections as `(section_title, [(metric_label, [col_0, ..., col_N-1])])`"""
    arms: list[dict[str, Any]] = sc["arms"]
    baseline = sc["baseline_arm"]

    def is_base(a: dict[str, Any]) -> bool:
        return a["arm_name"] == baseline

    def row(label: str, fn: Any) -> tuple[str, list[str]]:
        return label, [str(fn(a)) for a in arms]

    # Section 0: Profile & Harness
    sec0 = [
        row("vendor / model / effort",
            lambda a: f"{a['profile']['vendor']} / {a['profile']['model'] or '-'}"
                      f" / {a['profile']['effort'] or '-'}"),
        row("harness label", lambda a: a["profile"]["harness_label"] or "-"),
        row("bundle",
            lambda a: (f"{a['profile']['bundle_name']}@{a['profile']['bundle_version']}"
                       if a["profile"]["bundle_name"] else (a["profile"]["bundle_ref"] or "-"))),
        row("bundle hash", lambda a: a["profile"]["bundle_hash_short"] or "-"),
        row("subclusters", lambda a: _fmt_subclusters(a["profile"]["role_subclusters"])),
        row("validation contract", lambda a: a["profile"]["validation_contract"]),
        row("state", lambda a: a["profile"]["state"]),
        row("main PR",
            lambda a: (f"#{a['profile']['main_pr']}"
                       if a["profile"]["main_pr"] is not None else "-")),
        row("main moved", lambda a: "yes" if a["profile"]["main_moved"] else "no"),
    ]

    # Section 1: Cost & Tokens
    sec1 = [
        row("USD total",
            lambda a: _fmt_usd(a["cost"]["usd_total"])
            + ("" if a["cost"]["usd_complete"] else "*")
            + ("" if is_base(a) else _fmt_delta_usd(a["deltas"]["usd_total"]))),
        row("USD cluster", lambda a: _fmt_usd(a["cost"]["usd_cluster"])),
        row("USD lead / workers",
            lambda a: f"{_fmt_usd(a['cost']['usd_by_role']['lead'])} /"
                      f" {_fmt_usd(a['cost']['usd_by_role']['workers'])}"),
        row("USD reviewers / integrator",
            lambda a: f"{_fmt_usd(a['cost']['usd_by_role']['reviewers'])} /"
                      f" {_fmt_usd(a['cost']['usd_by_role']['integrator'])}"),
        row("USD client_lead",
            lambda a: _fmt_usd(a["cost"]["usd_by_role"]["client_lead"])),
        row("tokens (in / cr / cw / out)",
            lambda a: f"{_fmt_k(a['cost']['tokens_by_class']['input'])} /"
                      f" {_fmt_k(a['cost']['tokens_by_class']['cache_read'])} /"
                      f" {_fmt_k(a['cost']['tokens_by_class']['cache_write'])} /"
                      f" {_fmt_k(a['cost']['tokens_by_class']['output'])}"),
        row("cache hit rate", lambda a: _fmt_pct(a["cost"]["cache_hit_rate"])),
        row("calls / turns",
            lambda a: f"{_fmt_k(a['cost']['calls_or_turns'])} {a['cost']['usage_unit']}"),
        row("subagents folded", lambda a: "yes" if a["cost"]["subagents_folded"] else "no"),
        row("known gaps",
            lambda a: ", ".join(a["cost"]["known_gaps"]) if a["cost"]["known_gaps"] else "none"),
    ]

    # Section 2: Autonomy & Clarifications
    sec2 = [
        row("human escalations",
            lambda a: _fmt_int(a["autonomy"]["human_escalations"])
            + ("" if is_base(a) else _fmt_delta_int(a["deltas"]["human_escalations"]))),
        row("human wait time",
            lambda a: _fmt_dur(a["autonomy"]["human_wait_s"])
            + ("" if is_base(a) else _fmt_delta_dur(a["deltas"]["human_wait_s"]))),
        row("internal questions", lambda a: _fmt_int(a["autonomy"]["internal_questions"])),
        row("stalls (count / stall / blk)",
            lambda a: f"{a['autonomy']['stalls']['count']} /"
                      f" {_fmt_dur(a['autonomy']['stalls']['stalled_s'])} /"
                      f" {_fmt_dur(a['autonomy']['stalls']['blocked_s'])}"),
        row("turn recoveries", lambda a: _fmt_int(a["autonomy"]["turn_recoveries"])),
        row("guard refusals",
            lambda a: _fmt_int(a["autonomy"]["guard_refusals"]["total"])
            + ("" if is_base(a) else _fmt_delta_int(a["deltas"]["guard_refusals_total"]))),
        row("pauses (n / limit / other)",
            lambda a: f"{a['autonomy']['pauses']['count']} /"
                      f" {_fmt_dur(a['autonomy']['pauses']['paused_usage_limit_s'])} /"
                      f" {_fmt_dur(a['autonomy']['pauses']['paused_other_s'])}"),
    ]

    # Section 3: Velocity & Turns
    sec3 = [
        row("wall time",
            lambda a: _fmt_dur(a["velocity"]["wall_s"])
            + ("" if is_base(a) else _fmt_delta_dur(a["deltas"]["wall_s"]))),
        row("working time",
            lambda a: _fmt_dur(a["velocity"]["working_s"])
            + ("" if is_base(a) else _fmt_delta_dur(a["deltas"]["working_s"]))),
        row("phase: held", lambda a: _fmt_dur(a["velocity"]["phases"]["held"])),
        row("phase: work (active)",
            lambda a: f"{_fmt_dur(a['velocity']['phases']['work'])}"
                      f" ({_fmt_dur(a['velocity']['work_active_s'])})"),
        row("phase: review / rev_repair",
            lambda a: f"{_fmt_dur(a['velocity']['phases']['review'])} /"
                      f" {_fmt_dur(a['velocity']['phases']['review_repair'])}"),
        row("phase: ci_repair / finishing",
            lambda a: f"{_fmt_dur(a['velocity']['phases']['ci_repair'])} /"
                      f" {_fmt_dur(a['velocity']['phases']['finishing'])}"),
        row("phase: wait_ord / wait_mrg",
            lambda a: f"{_fmt_dur(a['velocity']['phases']['waiting_on_orders'])} /"
                      f" {_fmt_dur(a['velocity']['phases']['waiting_for_merge'])}"),
        row("sessions (resumes / respawns)",
            lambda a: f"{a['velocity']['sessions_total']}"
                      f" ({a['velocity']['resumes']} / {a['velocity']['respawns']})"),
        row("tasks (cr/int/fail/can/reop)",
            lambda a: f"{a['velocity']['tasks']['created']}/{a['velocity']['tasks']['integrated']}/"
                      f"{a['velocity']['tasks']['failed']}/{a['velocity']['tasks']['cancelled']}/"
                      f"{a['velocity']['tasks']['reopened']}"),
    ]

    # Section 4: Internal Quality
    sec4 = [
        row("internal PRs", lambda a: _fmt_int(a["quality"]["internal_prs"])),
        row("review rounds",
            lambda a: _fmt_int(a["quality"]["review_rounds"])
            + ("" if is_base(a) else _fmt_delta_int(a["deltas"]["review_rounds"]))),
        row("first-pass rate", lambda a: _fmt_pct(a["quality"]["first_pass_rate"])),
        row("internal findings",
            lambda a: _fmt_int(a["quality"]["internal_findings"])
            + ("" if is_base(a) else _fmt_delta_int(a["deltas"]["internal_findings"]))),
        row("CI-red repairs",
            lambda a: _fmt_int(a["quality"]["ci_red_repairs"])
            + ("" if is_base(a) else _fmt_delta_int(a["deltas"]["ci_red_repairs"]))),
        row("review redrives", lambda a: _fmt_int(a["quality"]["review_redrives"])),
        row("final diff stat", lambda a: _fmt_diff_stat(a["quality"]["final_diff_stat"])),
    ]

    # Section 5: External Final-PR Review (Blind Judge)
    def _j_dim(a: dict[str, Any], dim: str) -> str:
        j = a.get("judge")
        if j is None:
            return "-"
        return _fmt_int(j["rubric"].get(dim))

    def _j_mean(a: dict[str, Any]) -> str:
        j = a.get("judge")
        if j is None or j["rubric"].get("mean") is None:
            return "-"
        val = f"{j['rubric']['mean']:.2f}"
        return val if is_base(a) else val + _fmt_delta_int(a["deltas"]["judge_mean_score"])

    def _j_bugs(a: dict[str, Any]) -> str:
        j = a.get("judge")
        if j is None:
            return "-"
        b = j["external_bugs"]
        return f"{b['total']} (B:{b['blocker']} M:{b['major']} m:{b['minor']})"

    def _j_rank(a: dict[str, Any]) -> str:
        j = a.get("judge")
        if j is None or j.get("rank") is None:
            return "-"
        tag = " [WINNER]" if j.get("is_winner") else ""
        return f"#{j['rank']}{tag}"

    sec5 = [
        row("judge rank", _j_rank),
        row("rubric mean (1-5)", _j_mean),
        row("  correctness", lambda a: _j_dim(a, "correctness")),
        row("  completeness", lambda a: _j_dim(a, "completeness")),
        row("  architecture", lambda a: _j_dim(a, "architecture")),
        row("  tests", lambda a: _j_dim(a, "tests")),
        row("  diff_hygiene", lambda a: _j_dim(a, "diff_hygiene")),
        row("external bugs (B/M/m)", _j_bugs),
    ]

    return [
        ("0. Profile & Harness", sec0),
        ("1. Cost & Tokens", sec1),
        ("2. Autonomy & Clarifications", sec2),
        ("3. Velocity & Turns", sec3),
        ("4. Internal Quality", sec4),
        ("5. External Final-PR Review (Blind Judge)", sec5),
    ]


def _col_headers(sc: dict[str, Any]) -> list[str]:
    baseline = sc["baseline_arm"]
    return [
        f"{a['arm_name']}*" if a["arm_name"] == baseline else a["arm_name"]
        for a in sc["arms"]
    ]


def _judge_footer_lines(sc: dict[str, Any]) -> list[str]:
    latest = sc.get("latest_judgement")
    if latest is None:
        return []
    lines = [
        f"Judge ({latest['judgement_id']}): vendor={latest['judge_vendor']}"
        f" model={latest.get('judge_model') or '-'} winner={latest.get('winner_arm') or '-'}"
        f" cost={_fmt_usd(latest.get('cost_usd'))} (isolated from arm costs)"
    ]
    if latest.get("rationale"):
        lines.append(f"  rationale: {latest['rationale']}")
    return lines


def render_text(sc: dict[str, Any]) -> str:
    """Clean CLI text scorecard: metrics as rows, N arms as columns (scales cleanly for N >= 2)"""
    winner = f"  winner: {sc['winner_arm']}" if sc.get("winner_arm") else ""
    out = [
        f"Experiment {sc['exp_id']} ({sc['state']}): {sc['title']}",
        f"  project: {sc['project']}  repo: {sc['repo']}  base: {sc['base_sha_short']}"
        f"  baseline: {sc['baseline_arm']}*{winner}",
    ]
    headers = ["Metric", *_col_headers(sc)]
    sections = _scorecard_sections(sc)

    # Compute uniform column widths across all 6 sections so every section aligns vertically
    widths = [len(h) for h in headers]
    for _title, rows in sections:
        for label, cols in rows:
            widths[0] = max(widths[0], len(label))
            for i, cell in enumerate(cols):
                widths[i + 1] = max(widths[i + 1], len(cell))
    fmt = "  ".join(f"{{:<{w}}}" for w in widths)
    sep = "  ".join("-" * w for w in widths)

    out += ["", fmt.format(*headers).rstrip(), sep]
    for title, rows in sections:
        out.append(f"\n[{title}]")
        for label, cols in rows:
            out.append(fmt.format(label, *cols).rstrip())

    footer = _judge_footer_lines(sc)
    if footer:
        out += ["", *footer]
    out.append("\n(* baseline arm for deltas; usd* = incomplete cost coverage; '-' = missing)")
    return "\n".join(out)


def _md_escape(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def render_markdown(sc: dict[str, Any]) -> str:
    """GFM Markdown scorecard with metrics as rows and N arms as columns"""
    winner = f" | **Winner:** `{sc['winner_arm']}`" if sc.get("winner_arm") else ""
    lines = [
        f"# Experiment `{sc['exp_id']}`: {sc['title']}",
        "",
        f"**State:** `{sc['state']}` | **Project:** `{sc['project']}` | **Repo:** `{sc['repo']}`"
        f" | **Base SHA:** `{sc['base_sha_short']}` | **Baseline:** `{sc['baseline_arm']}`{winner}",
        "",
    ]
    headers = ["Metric", *[f"`{h}`" for h in _col_headers(sc)]]
    header_line = "| " + " | ".join(headers) + " |"
    sep_line = "| " + " | ".join(["---"] * len(headers)) + " |"

    for title, rows in _scorecard_sections(sc):
        lines.append(f"## {title}")
        lines.append("")
        lines.append(header_line)
        lines.append(sep_line)
        for label, cols in rows:
            cells = [_md_escape(label.strip()), *[_md_escape(c) for c in cols]]
            lines.append("| " + " | ".join(cells) + " |")
        lines.append("")

    latest = sc.get("latest_judgement")
    if latest is not None:
        lines.append(
            f"> **Blind Judge (`{latest['judgement_id']}`):** vendor `{latest['judge_vendor']}`,"
            f" model `{latest.get('judge_model') or '-'}`,"
            f" winner `{latest.get('winner_arm') or '-'}`,"
            f" judge cost `{_fmt_usd(latest.get('cost_usd'))}` (isolated from arm costs)."
        )
        if latest.get("rationale"):
            lines.append(">")
            lines.append(f"> {_md_escape(latest['rationale'])}")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


# -- cross-experiment analytics (`cluster exp summary`)


_SINCE_REL = re.compile(r"^([0-9]+)([hdw])$")
_SINCE_DATE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
_SINCE_UNITS = {"h": 3600.0, "d": 86400.0, "w": 7 * 86400.0}


def parse_since(raw: str | None, now: float | None = None) -> float | None:
    """Parse `--since` window into a UTC epoch cutoff (or `None` for all time).

    Accepts `<int>h`, `<int>d`, `<int>w` (strictly positive integers) or ISO date `YYYY-MM-DD`
    (interpreted as `00:00:00 UTC`). Raises `VerbError("bad_args", ...)` otherwise.
    """
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise VerbError("bad_args", detail="invalid --since window: expected string")
    s = raw.strip()
    if not s:
        raise VerbError(
            "bad_args",
            detail="invalid --since window ''; expected <N>h, <N>d, <N>w, or YYYY-MM-DD",
        )
    m = _SINCE_REL.match(s)
    if m:
        amount = int(m.group(1))
        if amount <= 0:
            raise VerbError(
                "bad_args",
                detail=f"invalid --since window {raw!r}: duration must be > 0",
            )
        ref_now = db.now() if now is None else float(now)
        return ref_now - amount * _SINCE_UNITS[m.group(2)]
    if _SINCE_DATE.match(s):
        try:
            dt = datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=UTC)
        except ValueError as exc:
            raise VerbError("bad_args", detail=f"invalid --since date {raw!r}: {exc}") from exc
        return dt.timestamp()
    raise VerbError(
        "bad_args",
        detail=f"invalid --since window {raw!r}; expected <N>h, <N>d, <N>w, or YYYY-MM-DD",
    )


def _subclusters_canonical(sc: dict[str, bool] | None) -> str:
    if not sc:
        return "none"
    enabled = sorted(role for role, on in sc.items() if on)
    return ",".join(enabled) if enabled else "none"


def _profile_signature(
    profile: dict[str, Any],
) -> tuple[tuple[str, str | None, str | None, str | None, str], str]:
    vendor = str(profile.get("vendor") or "")
    model = profile.get("model") if isinstance(profile.get("model"), str) else None
    effort = profile.get("effort") if isinstance(profile.get("effort"), str) else None
    harness_label = (
        profile.get("harness_label") if isinstance(profile.get("harness_label"), str) else None
    )
    raw_sc = profile.get("role_subclusters")
    sub_canon = _subclusters_canonical(raw_sc if isinstance(raw_sc, dict) else None)
    key = (vendor, model, effort, harness_label, sub_canon)
    dash = "-"
    sig = (
        f"{vendor}/{model or dash}/{effort or dash}"
        f" | {harness_label or dash} | sub:{sub_canon}"
    )
    return key, sig


def _median(vals: list[float], ndigits: int = 4) -> float | None:
    if not vals:
        return None
    return round(float(statistics.median(vals)), ndigits)


def _empty_summary(
    *, since: str | None, since_ts: float | None, project: str | None, as_of: float
) -> dict[str, Any]:
    return {
        "ok": True,
        "contract": CONTRACT,
        "since": since,
        "since_ts": since_ts,
        "project": project,
        "as_of": as_of,
        "totals": {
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
        },
        "profiles": [],
    }


def _build_summary_in_read(
    conn: sqlite3.Connection,
    *,
    since: str | None,
    since_ts: float | None,
    project: str | None,
    table: prices.Table,
    client: dict[str, Any],
    now: float,
) -> dict[str, Any]:
    if not status.has_table(conn, "experiments") or not status.has_table(conn, "experiment_arms"):
        return _empty_summary(since=since, since_ts=since_ts, project=project, as_of=now)

    sql = "SELECT exp_id FROM experiments"
    clauses: list[str] = []
    params: list[Any] = []
    if since_ts is not None:
        clauses.append("created_at >= ?")
        params.append(since_ts)
    if project is not None:
        clauses.append("project = ?")
        params.append(project)
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY created_at DESC, exp_id"
    exp_rows = conn.execute(sql, params).fetchall()

    scorecards: list[dict[str, Any]] = [
        _build_in_read(
            conn, str(r["exp_id"]), baseline=None, table=table, client=client, now=now
        )
        for r in exp_rows
    ]

    exp_decided = 0
    exp_running = 0
    exp_held = 0
    exp_cancelled = 0
    arms_total = 0
    arm_usd_vals: list[float] = []
    judgements_completed = 0
    judge_usd_vals: list[float] = []

    groups: dict[tuple[str, str | None, str | None, str | None, str], dict[str, Any]] = {}

    for sc in scorecards:
        st = sc["state"]
        if st == "decided":
            exp_decided += 1
        elif st in ("running", "judging"):
            exp_running += 1
        elif st == "held":
            exp_held += 1
        elif st == "cancelled":
            exp_cancelled += 1

        for j in sc["judgements"]:
            if j["state"] == "completed":
                judgements_completed += 1
            j_cost = j.get("cost_usd")
            if isinstance(j_cost, int | float) and not isinstance(j_cost, bool):
                judge_usd_vals.append(float(j_cost))

        latest_j = sc.get("latest_judgement")
        is_decided = st == "decided"
        exp_winner = sc.get("winner_arm")

        for arm in sc["arms"]:
            arms_total += 1
            key, sig = _profile_signature(arm["profile"])
            g = groups.get(key)
            if g is None:
                vendor, model, effort, harness_label, sub_canon = key
                g = {
                    "signature": sig,
                    "vendor": vendor,
                    "model": model,
                    "effort": effort,
                    "harness_label": harness_label,
                    "subclusters": sub_canon,
                    "runs": 0,
                    "decided_runs": 0,
                    "wins": 0,
                    "judge_runs": 0,
                    "judge_wins": 0,
                    "usd": [],
                    "working_s": [],
                    "turns": [],
                    "first_pass_rate": [],
                    "internal_findings": [],
                    "external_bugs": [],
                    "judge_score": [],
                }
                groups[key] = g

            g["runs"] += 1
            if is_decided:
                g["decided_runs"] += 1
                if exp_winner == arm["arm_name"]:
                    g["wins"] += 1
            if latest_j is not None:
                g["judge_runs"] += 1
                if latest_j.get("winner_arm") == arm["arm_name"]:
                    g["judge_wins"] += 1

            usd = arm["cost"].get("usd_total")
            if isinstance(usd, int | float) and not isinstance(usd, bool):
                arm_usd_vals.append(float(usd))
                g["usd"].append(float(usd))

            working_s = arm["velocity"].get("working_s")
            if isinstance(working_s, int | float) and not isinstance(working_s, bool):
                g["working_s"].append(float(working_s))

            turns = arm["cost"].get("calls_or_turns")
            if isinstance(turns, int | float) and not isinstance(turns, bool):
                g["turns"].append(float(turns))

            fpr = arm["quality"].get("first_pass_rate")
            if isinstance(fpr, int | float) and not isinstance(fpr, bool):
                g["first_pass_rate"].append(float(fpr))

            findings = arm["quality"].get("internal_findings")
            if isinstance(findings, int | float) and not isinstance(findings, bool):
                g["internal_findings"].append(float(findings))

            arm_j = arm.get("judge")
            if isinstance(arm_j, dict):
                ext_bugs = (arm_j.get("external_bugs") or {}).get("total")
                if isinstance(ext_bugs, int | float) and not isinstance(ext_bugs, bool):
                    g["external_bugs"].append(float(ext_bugs))
                j_mean = (arm_j.get("rubric") or {}).get("mean")
                if isinstance(j_mean, int | float) and not isinstance(j_mean, bool):
                    g["judge_score"].append(float(j_mean))

    profiles: list[dict[str, Any]] = []
    for g in groups.values():
        decided_runs: int = g["decided_runs"]
        judge_runs: int = g["judge_runs"]
        win_rate = round(g["wins"] / decided_runs, 4) if decided_runs > 0 else None
        judge_win_rate = round(g["judge_wins"] / judge_runs, 4) if judge_runs > 0 else None
        profiles.append({
            "signature": g["signature"],
            "vendor": g["vendor"],
            "model": g["model"],
            "effort": g["effort"],
            "harness_label": g["harness_label"],
            "subclusters": g["subclusters"],
            "runs": g["runs"],
            "decided_runs": decided_runs,
            "wins": g["wins"],
            "win_rate": win_rate,
            "judge_runs": judge_runs,
            "judge_wins": g["judge_wins"],
            "judge_win_rate": judge_win_rate,
            "median_usd": _median(g["usd"], 4),
            "median_working_s": _median(g["working_s"], 1),
            "median_turns": _median(g["turns"], 2),
            "median_first_pass_rate": _median(g["first_pass_rate"], 4),
            "median_internal_findings": _median(g["internal_findings"], 2),
            "median_external_bugs": _median(g["external_bugs"], 2),
            "median_judge_score": _median(g["judge_score"], 2),
        })

    profiles.sort(
        key=lambda p: (
            -(p["win_rate"] if p["win_rate"] is not None else -1.0),
            -p["runs"],
            p["signature"],
        )
    )

    return {
        "ok": True,
        "contract": CONTRACT,
        "since": since,
        "since_ts": since_ts,
        "project": project,
        "as_of": now,
        "totals": {
            "experiments_total": len(scorecards),
            "experiments_decided": exp_decided,
            "experiments_running": exp_running,
            "experiments_held": exp_held,
            "experiments_cancelled": exp_cancelled,
            "arms_total": arms_total,
            "arms_usd_measured": len(arm_usd_vals),
            "judgements_completed": judgements_completed,
            "total_arm_usd": round(sum(arm_usd_vals), 4) if arm_usd_vals else None,
            "total_judge_usd": round(sum(judge_usd_vals), 4) if judge_usd_vals else None,
        },
        "profiles": profiles,
    }


def build_summary(
    conn: sqlite3.Connection,
    *,
    since: str | None = None,
    project: str | None = None,
    home_dir: Path | None = None,
    table: prices.Table | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Aggregate cross-experiment win rates, cost, velocity, and quality grouped by canonical
    profile/harness signature inside a single `db.read()` snapshot. V4-safe."""
    ts = db.now() if now is None else float(now)
    since_ts = parse_since(since, now=ts)
    price_table = prices.load(home_dir) if table is None else table
    client = _client_state(home_dir)
    if conn.in_transaction:
        return _build_summary_in_read(
            conn, since=since, since_ts=since_ts, project=project,
            table=price_table, client=client, now=ts,
        )
    with db.read(conn):
        return _build_summary_in_read(
            conn, since=since, since_ts=since_ts, project=project,
            table=price_table, client=client, now=ts,
        )


def _fmt_num(v: int | float | None, ndigits: int = 1) -> str:
    if v is None:
        return "-"
    if float(v).is_integer():
        return str(int(v))
    return f"{v:.{ndigits}f}"


def _summary_rows(summary: dict[str, Any]) -> tuple[list[str], list[list[str]]]:
    headers = [
        "Profile / Harness",
        "Runs",
        "Win Rate",
        "Judge Win",
        "Med USD",
        "Med Work",
        "Med Turns",
        "1st-Pass",
        "Int Find",
        "Ext Bugs",
        "Judge",
    ]
    rows: list[list[str]] = []
    for p in summary.get("profiles") or []:
        win_cell = (
            "-"
            if p["win_rate"] is None
            else f"{_fmt_pct(p['win_rate'])} ({p['wins']}/{p['decided_runs']})"
        )
        jwin_cell = (
            "-"
            if p["judge_win_rate"] is None
            else f"{_fmt_pct(p['judge_win_rate'])} ({p['judge_wins']}/{p['judge_runs']})"
        )
        jscore_cell = (
            "-" if p["median_judge_score"] is None else f"{p['median_judge_score']:.2f}"
        )
        rows.append([
            str(p["signature"]),
            str(p["runs"]),
            win_cell,
            jwin_cell,
            _fmt_usd(p["median_usd"]),
            _fmt_dur(p["median_working_s"]),
            _fmt_num(p["median_turns"], 1),
            _fmt_pct(p["median_first_pass_rate"]),
            _fmt_num(p["median_internal_findings"], 1),
            _fmt_num(p["median_external_bugs"], 1),
            jscore_cell,
        ])
    return headers, rows


def render_summary_text(summary: dict[str, Any]) -> str:
    """Aligned CLI table for cross-experiment profile/harness summary"""
    t = summary["totals"]
    proj = summary.get("project") or "all"
    window = summary.get("since") or "all time"
    out = [
        f"Experiment Summary (project: {proj}, since: {window})",
        f"  experiments: {t['experiments_total']}"
        f" (decided={t['experiments_decided']}, running={t['experiments_running']},"
        f" held={t['experiments_held']}, cancelled={t['experiments_cancelled']})"
        f"  arms: {t['arms_total']} ({t['arms_usd_measured']} priced)"
        f"  judgements: {t['judgements_completed']}",
        f"  total arm USD: {_fmt_usd(t['total_arm_usd'])}"
        f"  total judge USD: {_fmt_usd(t['total_judge_usd'])}",
    ]
    headers, rows = _summary_rows(summary)
    if not rows:
        out.append("\nno matching experiments")
        return "\n".join(out)
    widths = [
        max(len(headers[i]), *(len(r[i]) for r in rows)) for i in range(len(headers))
    ]
    fmt = "  ".join(f"{{:<{w}}}" for w in widths)
    sep = "  ".join("-" * w for w in widths)
    out += ["", fmt.format(*headers).rstrip(), sep]
    for r in rows:
        out.append(fmt.format(*r).rstrip())
    return "\n".join(out)


def render_summary_markdown(summary: dict[str, Any]) -> str:
    """GFM Markdown table for cross-experiment profile/harness summary"""
    t = summary["totals"]
    proj = summary.get("project") or "all"
    window = summary.get("since") or "all time"
    lines = [
        "# Experiment Summary",
        "",
        f"**Project:** `{proj}` | **Since:** `{window}`"
        f" | **Experiments:** `{t['experiments_total']}`"
        f" (`{t['experiments_decided']}` decided, `{t['experiments_running']}` running,"
        f" `{t['experiments_held']}` held, `{t['experiments_cancelled']}` cancelled)"
        f" | **Arms:** `{t['arms_total']}` (`{t['arms_usd_measured']}` priced)"
        f" | **Judgements:** `{t['judgements_completed']}`"
        f" | **Arm USD:** `{_fmt_usd(t['total_arm_usd'])}`"
        f" | **Judge USD:** `{_fmt_usd(t['total_judge_usd'])}`",
        "",
    ]
    headers, rows = _summary_rows(summary)
    if not rows:
        lines.append("_No matching experiments._")
        return "\n".join(lines) + "\n"
    lines.append("| " + " | ".join(_md_escape(h) for h in headers) + " |")
    lines.append("| " + " | ".join(["---"] * len(headers)) + " |")
    for r in rows:
        lines.append("| " + " | ".join(_md_escape(cell) for cell in r) + " |")
    return "\n".join(lines) + "\n"

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
