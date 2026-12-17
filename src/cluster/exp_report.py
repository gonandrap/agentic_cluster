# cluster hook protocol 1
"""N-arm side-by-side experiment scorecard (`cluster exp report`, Decisions E8, E9, E12, E15).

Grounded strictly in `cluster.db` in a single `db.read()` snapshot (plus read-only
`leadview.client_state()` and `prices.load()`). Missing values are `None` / `-`, never guessed.
Supports arbitrary `N >= 2` arms ordered by `experiment_arms.arm_order`, baseline deltas
(`--baseline <arm>`, default arm 0), isolated judge cost accounting (`sessions.order_id = exp_id`),
and JSON, plain-text table, and GitHub-flavored Markdown renderers.
"""

import json
import sqlite3
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from . import (
    CONTRACT,
    boundary,
    client_verbs,
    db,
    leadview,
    ordercost,
    phases,
    prices,
    questions,
    report,
    status,
    subagents,
    telemetry,
    vendors,
)
from .errors import VerbError

#: The 5 rubric dimensions scored 1..5 by the blind external judge (Decision E11)
RUBRIC_KEYS: tuple[str, ...] = (
    "correctness",
    "completeness",
    "architecture",
    "tests",
    "diff_hygiene",
)

#: Standard role columns in `usd_by_role`
ROLE_COLS: tuple[str, ...] = ("lead", "workers", "reviewers", "integrator", "client_lead")

#: Key delta metrics rendered in the Deltas vs Baseline comparison section:
#: `(key, label, format_kind)` where `format_kind` is `usd | dur | pct | int | score`
DELTA_ROWS: tuple[tuple[str, str, str], ...] = (
    ("usd_total", "usd_total", "usd"),
    ("working_s", "working_s", "dur"),
    ("wall_s", "wall_s", "dur"),
    ("cache_hit_rate", "cache_hit_rate", "pct"),
    ("human_escalations", "human_escalations", "int"),
    ("stalls", "stalls", "int"),
    ("guard_refusals", "guard_refusals", "int"),
    ("internal_findings", "internal_findings", "int"),
    ("first_pass_rate", "first_pass_rate", "pct"),
    ("judge_mean_score", "judge_mean_score", "score"),
    ("external_bugs_total", "external_bugs_total", "int"),
)


# -- parsing & small helpers


def _json_dict(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        obj = json.loads(raw)
    except ValueError:
        return {}
    return obj if isinstance(obj, dict) else {}


def _json_list(raw: str | None) -> list[Any] | None:
    if not raw:
        return None
    try:
        obj = json.loads(raw)
    except ValueError:
        return None
    return obj if isinstance(obj, list) else None


def _is_number(v: Any) -> bool:
    return isinstance(v, int | float) and not isinstance(v, bool)


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _client_state(cluster_home: Path | None) -> dict[str, Any]:
    if cluster_home is None:
        return leadview.client_state()
    try:
        raw = json.loads((cluster_home / "client" / "state.json").read_text("utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _sum_opt_s(values: Sequence[float | None]) -> float | None:
    known = [float(v) for v in values if v is not None]
    return None if not known else round(sum(known), 1)


def _price_by_model(
    by_model: Mapping[str, Any] | None,
    table: prices.Table,
) -> float | None:
    """List-price USD for a single session's `by_model` dict.
    Returns `None` when `by_model` is missing or when calls exist and none could be priced,
    or if any counted model is unpriced / has unsplit cache writes."""
    if not isinstance(by_model, Mapping):
        return None
    usd = 0.0
    any_tokens = False
    for model, counts in sorted(by_model.items()):
        if not isinstance(counts, Mapping):
            continue
        has_counts = bool(float(counts.get("api_calls") or 0)) or any(
            int(counts.get(k) or 0) for k in ("input", "output", "cache_read", "cache_write")
        )
        if not has_counts:
            continue
        any_tokens = True
        price = table.price(str(model))
        if price is None:
            return None
        cost = prices.model_cost(dict(counts), price)
        if cost is None:
            return None
        usd += cost
    return round(usd, 4) if any_tokens else 0.0


def _merge_by_model(
    a: Mapping[str, Any] | None,
    b: Mapping[str, Any] | None,
) -> dict[str, dict[str, Any]] | None:
    if a is None and b is None:
        return None
    out: dict[str, dict[str, Any]] = {}
    for src in (a, b):
        if not isinstance(src, Mapping):
            continue
        for model, counts in src.items():
            if not isinstance(counts, Mapping):
                continue
            acc = out.setdefault(str(model), {})
            for k, v in counts.items():
                if _is_number(v):
                    acc[k] = acc.get(k, 0) + v
    return out


# -- section builders


def _cluster_events(conn: sqlite3.Connection, oid: str) -> list[tuple[float, dict[str, Any]]]:
    out: list[tuple[float, dict[str, Any]]] = []
    for r in conn.execute(
        "SELECT ts, payload FROM events WHERE order_id = ? AND type = 'cluster_state' ORDER BY id",
        (oid,),
    ):
        p = _json_dict(r["payload"])
        if p:
            out.append((float(r["ts"]), p))
    return out


def _build_profile(
    exp: sqlite3.Row,
    arm: sqlite3.Row,
    order: sqlite3.Row | None,
) -> dict[str, Any]:
    prof = _json_dict(arm["profile_json"])
    hspec = _json_dict(arm["harness_spec_json"])

    vendor = (
        status.vendor_of(order)
        if order is not None
        else str(prof.get("vendor") or vendors.DEFAULT)
    )
    model = (
        order["model"]
        if (order is not None and order["model"] is not None)
        else prof.get("model")
    )
    effort = (
        order["effort"]
        if (order is not None and order["effort"] is not None)
        else prof.get("effort")
    )

    bundle_name = hspec.get("bundle_name")
    bundle_version = hspec.get("bundle_version")
    if (
        isinstance(bundle_name, str)
        and bundle_name
        and isinstance(bundle_version, str)
        and bundle_version
    ):
        bundle_ref: str | None = f"{bundle_name}@{bundle_version}"
    else:
        raw_ref = hspec.get("bundle_ref") or prof.get("bundle") or (
            order["bundle"] if order is not None else None
        )
        bundle_ref = str(raw_ref) if isinstance(raw_ref, str) and raw_ref else None

    raw_label = hspec.get("label") or prof.get("harness_label") or bundle_ref
    harness_label = str(raw_label) if isinstance(raw_label, str) and raw_label else None
    raw_hash = hspec.get("bundle_hash")
    bundle_hash = str(raw_hash) if isinstance(raw_hash, str) and raw_hash else None
    bundle_hash_short = bundle_hash[:12] if bundle_hash is not None else None
    raw_kind = hspec.get("kind")
    harness_kind = str(raw_kind) if isinstance(raw_kind, str) and raw_kind else None

    role_subclusters = (
        status.role_subclusters_of(order)
        if order is not None
        else {
            str(k): bool(v)
            for k, v in (prof.get("role_subclusters") or {}).items()
            if isinstance(v, bool)
        }
    )
    validation_contract = (
        status.validation_contract_of(order)
        if order is not None
        else str(prof.get("validation_contract") or status.DEFAULT_VALIDATION_CONTRACT)
    )

    base_sha = (
        (status.base_sha_of(order) or exp["base_sha"])
        if order is not None
        else exp["base_sha"]
    )
    synced_main_sha = order["synced_main_sha"] if order is not None else None
    main_moved = bool(
        synced_main_sha is not None
        and base_sha is not None
        and synced_main_sha != base_sha
    )

    return {
        "vendor": vendor,
        "model": model,
        "effort": effort,
        "harness_label": harness_label,
        "bundle_name": bundle_name if isinstance(bundle_name, str) else None,
        "bundle_version": bundle_version if isinstance(bundle_version, str) else None,
        "bundle_ref": bundle_ref,
        "bundle_hash": bundle_hash,
        "bundle_hash_short": bundle_hash_short,
        "harness_kind": harness_kind,
        "role_subclusters": role_subclusters,
        "validation_contract": validation_contract,
        "state": order["state"] if order is not None else None,
        "main_pr": order["main_pr"] if order is not None else None,
        "main_moved": main_moved,
    }


def _build_cost(
    order: sqlite3.Row,
    cost_obj: dict[str, Any],
    vendor: str,
) -> dict[str, Any]:
    tbc = cost_obj["tokens_by_class"]
    tokens_by_class: dict[str, int | None] = {
        "input": int(tbc.get("input") or 0),
        "cache_read": int(tbc.get("cache_read") or 0),
        "cache_write": int(tbc.get("cache_write") or 0),
        "cache_write_5m": tbc.get("cache_write_5m"),
        "cache_write_1h": tbc.get("cache_write_1h"),
        "output": int(tbc.get("output") or 0),
    }
    cache_hit_rate = telemetry.hit_rate(tokens_by_class)
    per_call = vendors.per_call_usage(vendor)
    usage_unit = "api_calls" if per_call else "turns"
    raw_calls = tbc.get("api_calls")
    calls_or_turns: int | float | None = raw_calls if _is_number(raw_calls) else 0
    subagents_folded = bool(cost_obj.get("subagents_folded")) or subagents.is_folded(order)

    usd_by_role = dict(cost_obj["usd_by_role"])
    for role in ROLE_COLS:
        usd_by_role.setdefault(role, {"usd": 0.0, "subagents": 0.0, "sessions": 0})

    return {
        "usd_total": cost_obj["usd_total"],
        "usd_cluster": cost_obj["usd_cluster"],
        "usd_by_role": usd_by_role,
        "usd_complete": bool(cost_obj["usd_complete"]),
        "estimated": bool(cost_obj["estimated"]),
        "known_gaps": list(cost_obj["known_gaps"]),
        "tokens_by_class": tokens_by_class,
        "cache_hit_rate": cache_hit_rate,
        "calls_or_turns": calls_or_turns,
        "usage_unit": usage_unit,
        "subagents_folded": subagents_folded,
    }


def _build_autonomy(
    conn: sqlite3.Connection,
    oid: str,
    cost_obj: dict[str, Any],
    cluster_evs: list[tuple[float, dict[str, Any]]],
    ts: float,
) -> dict[str, Any]:
    q_rows = conn.execute(
        "SELECT * FROM questions WHERE order_id = ? ORDER BY created_at, rowid",
        (oid,),
    ).fetchall()
    withdrawn_at: dict[str, float] = {}
    for r in conn.execute(
        "SELECT ts, payload FROM events WHERE order_id = ? AND type = 'question_withdrawn'"
        " ORDER BY id",
        (oid,),
    ):
        p = _json_dict(r["payload"])
        qid = p.get("question_id")
        if isinstance(qid, str):
            withdrawn_at[qid] = float(r["ts"])

    human_escalations = 0
    human_wait_s = 0.0
    internal_questions = 0
    for q in q_rows:
        reached_client = q["owner"] == "client" or q["answered_by"] == "client"
        if reached_client:
            human_escalations += 1
            start = questions.client_since(conn, q)
            if q["answered_at"] is not None:
                end = float(q["answered_at"])
            elif q["state"] == "withdrawn" and q["question_id"] in withdrawn_at:
                end = withdrawn_at[q["question_id"]]
            else:
                end = ts
            human_wait_s += max(0.0, end - start)
        elif q["state"] == "answered":
            internal_questions += 1

    stall_count = 0
    for r in conn.execute(
        "SELECT payload FROM events WHERE order_id = ? AND type = 'stalled' ORDER BY id",
        (oid,),
    ):
        p = _json_dict(r["payload"])
        if not p.get("surfaced"):
            stall_count += 1

    ph = cost_obj.get("phases") or {}
    raw_work = ph.get("work")
    raw_rev = ph.get("review")
    work_ph: dict[str, Any] = raw_work if isinstance(raw_work, dict) else {}
    rev_ph: dict[str, Any] = raw_rev if isinstance(raw_rev, dict) else {}
    stalled_s = _sum_opt_s([work_ph.get("stalled_s"), rev_ph.get("stalled_s")])
    blocked_s = _sum_opt_s([work_ph.get("blocked_s"), rev_ph.get("blocked_s")])

    turn_recoveries = int(
        conn.execute(
            "SELECT COUNT(*) FROM events WHERE order_id = ? AND type = 'turn_recovery'",
            (oid,),
        ).fetchone()[0]
    )

    guard_total = 0
    guard_by_rule: dict[str, int] = {}
    for r in conn.execute(
        "SELECT payload FROM events WHERE order_id = ? AND type = 'guard_refused' ORDER BY id",
        (oid,),
    ):
        guard_total += 1
        p = _json_dict(r["payload"])
        rule = p.get("rule")
        key = rule if isinstance(rule, str) and rule else "unknown"
        guard_by_rule[key] = guard_by_rule.get(key, 0) + 1

    raw_pauses = ordercost.pause_spans(cluster_evs, ts)
    pushed = float(cost_obj["pushed_at"])
    end_ts = float(cost_obj["ended_at"]) if cost_obj.get("ended_at") is not None else ts
    clipped_pauses = [
        (max(a, pushed), min(b, end_ts), reason)
        for a, b, reason in raw_pauses
        if min(b, end_ts) >= max(a, pushed)
    ]

    return {
        "human_escalations": human_escalations,
        "human_wait_s": round(human_wait_s, 1),
        "internal_questions": internal_questions,
        "stalls": {
            "count": stall_count,
            "stalled_s": stalled_s,
            "blocked_s": blocked_s,
        },
        "turn_recoveries": turn_recoveries,
        "guard_refusals": {
            "total": guard_total,
            "by_rule": dict(sorted(guard_by_rule.items())),
        },
        "pauses": {
            "count": len(clipped_pauses),
            "paused_usage_limit_s": cost_obj["paused_usage_limit_s"],
            "paused_other_s": cost_obj["paused_other_s"],
        },
    }


def _build_velocity(
    conn: sqlite3.Connection,
    order: sqlite3.Row,
    cost_obj: dict[str, Any],
    tel: dict[str, Any],
) -> dict[str, Any]:
    oid = order["order_id"]
    ph = cost_obj.get("phases") or {}
    phases_net: dict[str, float | None] = {
        name: (ph[name]["net_s"] if isinstance(ph.get(name), dict) else None)
        for name in phases.PHASES
    }
    work_active_s = ph["work"].get("active_s") if isinstance(ph.get("work"), dict) else None
    review_active_s = ph["review"].get("active_s") if isinstance(ph.get("review"), dict) else None

    session_rows = conn.execute(
        "SELECT session_id, role, respawns FROM sessions WHERE order_id = ? ORDER BY created_at",
        (oid,),
    ).fetchall()
    sessions_by_role: dict[str, int] = {}
    session_respawns = 0
    for s in session_rows:
        role = str(s["role"])
        sessions_by_role[role] = sessions_by_role.get(role, 0) + 1
        session_respawns += max(0, int(s["respawns"] or 0))
    respawns = session_respawns + max(0, int(order["lead_respawns"] or 0))

    resumes = sum(int(info.get("resumes") or 0) for info in tel["sessions"].values())

    task_rows = conn.execute(
        "SELECT state FROM tasks WHERE order_id = ?",
        (oid,),
    ).fetchall()
    reopen_count = 0
    for r in conn.execute(
        "SELECT payload FROM events WHERE order_id = ? AND type = 'reopen' ORDER BY id",
        (oid,),
    ):
        p = _json_dict(r["payload"])
        if p.get("phase") in (None, "requested"):
            reopen_count += 1

    tasks = {
        "created": len(task_rows),
        "integrated": sum(1 for t in task_rows if t["state"] == "integrated"),
        "failed": sum(1 for t in task_rows if t["state"] == "failed"),
        "cancelled": sum(1 for t in task_rows if t["state"] == "cancelled"),
        "reopened": reopen_count,
    }

    return {
        "wall_s": cost_obj["wall_s"],
        "working_s": cost_obj["working_s"],
        "phases": phases_net,
        "work_active_s": work_active_s,
        "review_active_s": review_active_s,
        "sessions_total": len(session_rows),
        "sessions_by_role": dict(sorted(sessions_by_role.items())),
        "resumes": resumes,
        "respawns": respawns,
        "tasks": tasks,
    }


def _build_internal_quality(
    conn: sqlite3.Connection,
    order: sqlite3.Row,
    arm: sqlite3.Row,
    cost_obj: dict[str, Any],
    tel: dict[str, Any],
) -> dict[str, Any]:
    oid = order["order_id"]
    totals = tel["totals"]

    pr_bases: dict[int, str | None] = {
        int(r["number"]): r["base"]
        for r in conn.execute("SELECT number, base FROM prs WHERE order_id = ?", (oid,))
    }
    main_pr = order["main_pr"]
    default_branch = order["default_branch"]

    internal_findings = 0
    for c in conn.execute(
        "SELECT args FROM commands WHERE verb = 'review' AND order_id = ? AND state = 'applied'"
        " ORDER BY created_at, rowid",
        (oid,),
    ):
        args = _json_dict(c["args"])
        pr_num = args.get("pr")
        if not _is_int(pr_num):
            continue
        if pr_num == main_pr:
            continue
        if pr_num in pr_bases and pr_bases[pr_num] == default_branch:
            continue
        findings = args.get("findings")
        if isinstance(findings, int) and not isinstance(findings, bool) and findings >= 0:
            internal_findings += findings

    ci_red_task = int(totals.get("ci_red_repairs") or 0)
    ph = cost_obj.get("phases") or {}
    ci_red_final = int(ph.get("ci_repairs") or 0)

    raw_stat = _json_dict(arm["diff_stat_json"]) if arm["diff_stat_json"] else None
    final_diff_stat: dict[str, Any] | None = None
    if raw_stat:
        final_diff_stat = {
            "files_changed": raw_stat.get("files_changed"),
            "insertions": raw_stat.get("insertions"),
            "deletions": raw_stat.get("deletions"),
            **({"head_sha": raw_stat["head_sha"]} if "head_sha" in raw_stat else {}),
        }

    return {
        "internal_prs": int(totals.get("prs") or 0),
        "review_rounds": int(totals.get("review_rounds") or 0),
        "reviewed_prs": int(totals.get("reviewed_prs") or 0),
        "first_pass_prs": int(totals.get("first_pass_prs") or 0),
        "first_pass_rate": totals.get("first_pass_rate"),
        "internal_findings": internal_findings,
        "ci_red_repairs": ci_red_task + ci_red_final,
        "ci_red_repairs_task": ci_red_task,
        "ci_red_repairs_final": ci_red_final,
        "review_redrives": int(totals.get("redrives") or 0),
        "final_diff_stat": final_diff_stat,
    }


def _parse_arm_judgement_entry(
    arm_name: str,
    scores_obj: Mapping[str, Any],
    raw_obj: Mapping[str, Any],
    label_map: Mapping[str, Any],
) -> dict[str, Any] | None:
    entry: Any = None
    arms_block = scores_obj.get("arms")
    if isinstance(arms_block, Mapping) and arm_name in arms_block:
        entry = arms_block[arm_name]
    elif arm_name in scores_obj and isinstance(scores_obj[arm_name], Mapping):
        entry = scores_obj[arm_name]
    elif isinstance(raw_obj.get("arms"), Mapping):
        raw_arms = raw_obj["arms"]
        for lbl, mapped_name in label_map.items():
            if mapped_name == arm_name and lbl in raw_arms:
                entry = raw_arms[lbl]
                break
    if not isinstance(entry, Mapping):
        return None

    raw_rubric = entry.get("scores")
    rubric_src: Mapping[str, Any] = raw_rubric if isinstance(raw_rubric, Mapping) else entry
    rubric: dict[str, int | float | None] = {}
    present: list[float] = []
    for k in RUBRIC_KEYS:
        v = rubric_src.get(k)
        if isinstance(v, int | float) and not isinstance(v, bool):
            rubric[k] = v
            present.append(float(v))
        else:
            rubric[k] = None
    mean = round(sum(present) / len(present), 2) if present else None

    raw_bugs = entry.get("external_bugs")
    items = (
        [dict(b) for b in raw_bugs if isinstance(b, Mapping)]
        if isinstance(raw_bugs, list)
        else []
    )
    blocker = sum(1 for b in items if b.get("severity") == "blocker")
    major = sum(1 for b in items if b.get("severity") == "major")
    minor = sum(1 for b in items if b.get("severity") == "minor")

    summary = entry.get("summary")
    return {
        "scores": {**rubric, "mean": mean},
        "external_bugs": {
            "total": len(items),
            "blocker": blocker,
            "major": major,
            "minor": minor,
            "items": items,
        },
        "summary": summary if isinstance(summary, str) else None,
    }


def _judge_session_cost(
    s: sqlite3.Row | None,
    judge_vendor: str,
    judge_sub_state: dict[str, Any],
    table: prices.Table,
) -> tuple[float | None, dict[str, Any] | None, str]:
    vendor = status.vendor_of(s) if s is not None else judge_vendor
    usage_unit = "api_calls" if vendors.per_call_usage(vendor) else "turns"
    if s is None:
        return None, None, usage_unit
    own_usage = telemetry.session_usage(s["usage"])
    stored = _json_dict(s["usage"])
    own_bm = stored.get("by_model") if isinstance(stored.get("by_model"), dict) else None
    sub_view = subagents.session_view(judge_sub_state, s, vendor=vendor)
    sub_bm = sub_view["by_model"] if sub_view is not None and sub_view.get("by_model") else None
    merged_bm = _merge_by_model(own_bm, sub_bm)
    if own_usage is None and sub_bm is None:
        return None, None, usage_unit
    sub_usage = telemetry.models_usage(sub_bm) if sub_bm else None
    total_usage = telemetry.total([own_usage, sub_usage])
    cost_usd = _price_by_model(merged_bm, table)
    return cost_usd, total_usage, usage_unit


def _build_judgements(
    conn: sqlite3.Connection,
    exp_id: str,
    arm_names: list[str],
    table: prices.Table,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any] | None], str | None]:
    if not status.has_table(conn, "experiment_judgements"):
        return [], dict.fromkeys(arm_names), None

    jrows = conn.execute(
        "SELECT * FROM experiment_judgements WHERE exp_id = ? ORDER BY created_at ASC, rowid ASC",
        (exp_id,),
    ).fetchall()
    judge_sessions = {
        s["session_id"]: s
        for s in conn.execute(
            "SELECT * FROM sessions WHERE order_id = ? ORDER BY created_at, session_id",
            (exp_id,),
        ).fetchall()
    }
    judge_sub_state = subagents.load(conn, exp_id)

    judgements: list[dict[str, Any]] = []
    latest_completed: dict[str, Any] | None = None

    for j in jrows:
        label_map = _json_dict(j["label_map_json"])
        ranking = _json_list(j["ranking_json"])
        scores_obj = _json_dict(j["scores_json"])
        raw_obj = _json_dict(j["raw_json"])
        rationale_raw = scores_obj.get("rationale") or raw_obj.get("rationale")
        rationale = rationale_raw if isinstance(rationale_raw, str) else None

        per_arm: dict[str, dict[str, Any]] = {}
        if j["state"] == "completed":
            for name in arm_names:
                parsed = _parse_arm_judgement_entry(name, scores_obj, raw_obj, label_map)
                if parsed is not None:
                    per_arm[name] = parsed

        sid = j["session_id"]
        srow = judge_sessions.get(sid) if isinstance(sid, str) else None
        cost_usd, usage, usage_unit = _judge_session_cost(
            srow, str(j["judge_vendor"]), judge_sub_state, table
        )

        rec: dict[str, Any] = {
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
            "scores": per_arm if per_arm else None,
            "error": j["error"],
            "created_at": j["created_at"],
            "completed_at": j["completed_at"],
            "cost_usd": cost_usd,
            "usage": usage,
            "usage_unit": usage_unit,
        }
        judgements.append(rec)
        if j["state"] == "completed":
            latest_completed = rec

    per_arm_judge: dict[str, dict[str, Any] | None] = dict.fromkeys(arm_names)
    if latest_completed is not None:
        ranking_list = latest_completed["ranking"] or []
        scores_map = latest_completed["scores"] or {}
        winner_arm = latest_completed["winner_arm"]
        for name in arm_names:
            arm_entry = scores_map.get(name)
            rank = (
                ranking_list.index(name) + 1
                if isinstance(ranking_list, list) and name in ranking_list
                else None
            )
            default_scores = {**dict.fromkeys(RUBRIC_KEYS), "mean": None}
            default_bugs = {"total": 0, "blocker": 0, "major": 0, "minor": 0, "items": []}
            per_arm_judge[name] = {
                "judgement_id": latest_completed["judgement_id"],
                "judge_vendor": latest_completed["judge_vendor"],
                "judge_model": latest_completed["judge_model"],
                "judge_effort": latest_completed["judge_effort"],
                "label_map": latest_completed["label_map"],
                "rank": rank,
                "winner": winner_arm,
                "is_winner": bool(winner_arm == name) if winner_arm is not None else False,
                "rationale": latest_completed["rationale"],
                "summary": arm_entry["summary"] if arm_entry is not None else None,
                "scores": arm_entry["scores"] if arm_entry is not None else default_scores,
                "external_bugs": (
                    arm_entry["external_bugs"] if arm_entry is not None else default_bugs
                ),
            }

    latest_id = latest_completed["judgement_id"] if latest_completed is not None else None
    return judgements, per_arm_judge, latest_id


# -- baseline deltas


def _delta_float(a: float | int | None, b: float | int | None, digits: int) -> float | None:
    if a is None or b is None:
        return None
    return round(float(a) - float(b), digits)


def _delta_int(a: int | None, b: int | None) -> int | None:
    if a is None or b is None:
        return None
    return int(a) - int(b)


def _delta_num(a: int | float | None, b: int | float | None) -> int | float | None:
    if a is None or b is None:
        return None
    if isinstance(a, int) and isinstance(b, int):
        return a - b
    d = round(float(a) - float(b), 4)
    return int(d) if d == int(d) else d


def _delta_pct(a: float | None, b: float | None) -> float | None:
    if a is None or b is None or b == 0:
        return None
    return round((float(a) - float(b)) / float(b), 4)


def _compute_deltas(arm: dict[str, Any], base: dict[str, Any]) -> dict[str, Any]:
    ac, bc = arm["cost"], base["cost"]
    aa, ba = arm["autonomy"], base["autonomy"]
    av, bv = arm["velocity"], base["velocity"]
    aq, bq = arm["internal_quality"], base["internal_quality"]
    aj, bj = arm["external_judge"], base["external_judge"]

    aj_mean = aj["scores"]["mean"] if isinstance(aj, dict) else None
    bj_mean = bj["scores"]["mean"] if isinstance(bj, dict) else None
    aj_bugs = aj["external_bugs"]["total"] if isinstance(aj, dict) else None
    bj_bugs = bj["external_bugs"]["total"] if isinstance(bj, dict) else None
    aj_blockers = aj["external_bugs"]["blocker"] if isinstance(aj, dict) else None
    bj_blockers = bj["external_bugs"]["blocker"] if isinstance(bj, dict) else None

    return {
        "usd_total": _delta_float(ac["usd_total"], bc["usd_total"], 4),
        "usd_total_pct": _delta_pct(ac["usd_total"], bc["usd_total"]),
        "usd_cluster": _delta_float(ac["usd_cluster"], bc["usd_cluster"], 4),
        "calls_or_turns": _delta_num(ac["calls_or_turns"], bc["calls_or_turns"]),
        "cache_hit_rate": _delta_float(ac["cache_hit_rate"], bc["cache_hit_rate"], 4),
        "human_escalations": _delta_int(aa["human_escalations"], ba["human_escalations"]),
        "human_wait_s": _delta_float(aa["human_wait_s"], ba["human_wait_s"], 1),
        "internal_questions": _delta_int(aa["internal_questions"], ba["internal_questions"]),
        "stalls": _delta_int(aa["stalls"]["count"], ba["stalls"]["count"]),
        "turn_recoveries": _delta_int(aa["turn_recoveries"], ba["turn_recoveries"]),
        "guard_refusals": _delta_int(aa["guard_refusals"]["total"], ba["guard_refusals"]["total"]),
        "wall_s": _delta_float(av["wall_s"], bv["wall_s"], 1),
        "working_s": _delta_float(av["working_s"], bv["working_s"], 1),
        "sessions_total": _delta_int(av["sessions_total"], bv["sessions_total"]),
        "resumes": _delta_int(av["resumes"], bv["resumes"]),
        "respawns": _delta_int(av["respawns"], bv["respawns"]),
        "internal_prs": _delta_int(aq["internal_prs"], bq["internal_prs"]),
        "review_rounds": _delta_int(aq["review_rounds"], bq["review_rounds"]),
        "first_pass_rate": _delta_float(aq["first_pass_rate"], bq["first_pass_rate"], 4),
        "internal_findings": _delta_int(aq["internal_findings"], bq["internal_findings"]),
        "ci_red_repairs": _delta_int(aq["ci_red_repairs"], bq["ci_red_repairs"]),
        "review_redrives": _delta_int(aq["review_redrives"], bq["review_redrives"]),
        "judge_mean_score": _delta_float(aj_mean, bj_mean, 2),
        "external_bugs_total": _delta_int(aj_bugs, bj_bugs),
        "external_bugs_blocker": _delta_int(aj_blockers, bj_blockers),
    }


# -- scorecard builder


def _build_scorecard_in_read(
    conn: sqlite3.Connection,
    exp_id: str,
    *,
    baseline: str | None = None,
    cluster_home: Path | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    if not status.has_table(conn, "experiments"):
        raise VerbError("unknown_experiment", exp_id=exp_id)
    exp = conn.execute("SELECT * FROM experiments WHERE exp_id = ?", (exp_id,)).fetchone()
    if exp is None:
        raise VerbError("unknown_experiment", exp_id=exp_id)

    if not status.has_table(conn, "experiment_arms"):
        raise VerbError("unknown_experiment", exp_id=exp_id)
    arm_rows = conn.execute(
        "SELECT * FROM experiment_arms WHERE exp_id = ? ORDER BY arm_order ASC, arm_name ASC",
        (exp_id,),
    ).fetchall()
    if not arm_rows:
        raise VerbError("invalid_state", exp_id=exp_id, detail="experiment has no arms")

    arm_names = [str(r["arm_name"]) for r in arm_rows]
    if baseline is None:
        baseline_arm = arm_names[0]
    else:
        if baseline not in arm_names:
            raise VerbError(
                "bad_args",
                exp_id=exp_id,
                baseline=baseline,
                detail=(
                    f"unknown baseline arm {baseline!r}; expected one of {', '.join(arm_names)}"
                ),
            )
        baseline_arm = baseline

    ts = db.now() if now is None else float(now)
    table = prices.load(cluster_home)
    client = _client_state(cluster_home)

    judgements, per_arm_judge, latest_judgement_id = _build_judgements(
        conn, exp_id, arm_names, table
    )

    arms_out: list[dict[str, Any]] = []
    for arm in arm_rows:
        arm_name = str(arm["arm_name"])
        oid = str(arm["order_id"])
        order = conn.execute("SELECT * FROM orders WHERE order_id = ?", (oid,)).fetchone()
        if order is None:
            raise VerbError("unknown_order", exp_id=exp_id, arm_name=arm_name, order_id=oid)

        profile = _build_profile(exp, arm, order)
        cost_obj = ordercost.order_cost(conn, order, table, client, ts)
        tel = telemetry.order_telemetry(conn, order, table, ts)
        cluster_evs = _cluster_events(conn, oid)

        arm_card: dict[str, Any] = {
            "arm_name": arm_name,
            "arm_order": int(arm["arm_order"]),
            "order_id": oid,
            "cluster_id": order["cluster_id"],
            "description": arm["description"],
            "is_baseline": arm_name == baseline_arm,
            "profile": profile,
            "cost": _build_cost(order, cost_obj, profile["vendor"]),
            "autonomy": _build_autonomy(conn, oid, cost_obj, cluster_evs, ts),
            "velocity": _build_velocity(conn, order, cost_obj, tel),
            "internal_quality": _build_internal_quality(conn, order, arm, cost_obj, tel),
            "external_judge": per_arm_judge.get(arm_name),
            "deltas_vs_baseline": None,
        }
        arms_out.append(arm_card)

    base_card = next(a for a in arms_out if a["arm_name"] == baseline_arm)
    deltas_map: dict[str, dict[str, Any]] = {}
    for arm_card in arms_out:
        if arm_card["arm_name"] == baseline_arm:
            arm_card["deltas_vs_baseline"] = None
        else:
            d = _compute_deltas(arm_card, base_card)
            arm_card["deltas_vs_baseline"] = d
            deltas_map[arm_card["arm_name"]] = d

    base_sha = exp["base_sha"]
    return {
        "ok": True,
        "contract": CONTRACT,
        "exp_id": exp["exp_id"],
        "project": exp["project"],
        "repo": exp["repo"],
        "default_branch": exp["default_branch"],
        "title": exp["title"],
        "base_sha": base_sha,
        "base_sha_short": base_sha[:12] if isinstance(base_sha, str) and base_sha else None,
        "state": exp["state"],
        "winner_arm": exp["winner_arm"],
        "created_at": exp["created_at"],
        "released_at": exp["released_at"],
        "decided_at": exp["decided_at"],
        "baseline_arm": baseline_arm,
        "arm_count": len(arms_out),
        "prices": table.describe(),
        "arms": arms_out,
        "deltas": deltas_map,
        "judgements": judgements,
        "latest_judgement_id": latest_judgement_id,
    }


def build_scorecard(
    conn: sqlite3.Connection,
    exp_id: str,
    *,
    baseline: str | None = None,
    cluster_home: Path | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Build the N-arm side-by-side scorecard for `exp_id` in one `db.read()` snapshot."""
    with db.read(conn):
        return _build_scorecard_in_read(
            conn,
            exp_id,
            baseline=baseline,
            cluster_home=cluster_home,
            now=now,
        )


# -- formatting helpers for text & Markdown renderers


def _fmt_opt(v: Any) -> str:
    return "-" if v is None else str(v)


def _fmt_usd(v: float | None) -> str:
    return "-" if v is None else f"${v:,.2f}"


def _fmt_usd_total(c: dict[str, Any]) -> str:
    if c["usd_total"] is None:
        return "-"
    suffix = "" if c["usd_complete"] else "*"
    return f"{_fmt_usd(c['usd_total'])}{suffix}"


def _fmt_role_usd(v: dict[str, Any] | None) -> str:
    if v is None:
        return "-"
    usd = v.get("usd")
    if usd is None:
        return "-"
    sub = v.get("subagents")
    return _fmt_usd(usd) + (f" (sub {_fmt_usd(sub)})" if sub else "")


def _fmt_dur(seconds: float | None) -> str:
    if seconds is None:
        return "-"
    total = round(abs(seconds))
    if total == 0:
        return "0s"
    m, rem = divmod(total, 60)
    if m == 0:
        body = f"{rem}s"
    elif m >= 60:
        body = f"{m // 60}h{m % 60:02d}"
    else:
        body = f"{m}m{rem:02d}s" if rem else f"{m}m"
    return f"-{body}" if seconds < 0 else body


def _fmt_pct(r: float | None) -> str:
    return "-" if r is None else f"{r * 100:.1f}%"


def _fmt_k(n: int | None) -> str:
    if n is None:
        return "-"
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    return f"{n / 1000:.1f}k" if n >= 1000 else str(n)


def _fmt_subclusters(d: Mapping[str, Any]) -> str:
    if not d:
        return "default"
    return ", ".join(f"{k}={'on' if v else 'off'}" for k, v in sorted(d.items()))


def _fmt_calls(c: dict[str, Any]) -> str:
    v = c.get("calls_or_turns")
    if v is None:
        return "-"
    unit = c.get("usage_unit") or "api_calls"
    return f"{report.shown_calls(v)} {unit}"


def _fmt_stalls(st: dict[str, Any]) -> str:
    cnt = st["count"]
    parts = []
    if st.get("stalled_s") is not None:
        parts.append(f"stalled {_fmt_dur(st['stalled_s'])}")
    if st.get("blocked_s") is not None:
        parts.append(f"blocked {_fmt_dur(st['blocked_s'])}")
    return f"{cnt} ({', '.join(parts)})" if parts else str(cnt)


def _fmt_guards(g: dict[str, Any]) -> str:
    total = g["total"]
    by_rule = g.get("by_rule") or {}
    if not by_rule:
        return str(total)
    detail = ", ".join(f"{k}={v}" for k, v in sorted(by_rule.items()))
    return f"{total} ({detail})"


def _fmt_pauses(p: dict[str, Any]) -> str:
    cnt = p["count"]
    lim = p.get("paused_usage_limit_s")
    oth = p.get("paused_other_s")
    if cnt == 0 and not lim and not oth:
        return "0"
    return f"{cnt} (limit {_fmt_dur(lim)}, other {_fmt_dur(oth)})"


def _fmt_work_phase(v: dict[str, Any]) -> str:
    net = v["phases"].get("work")
    if net is None:
        return "-"
    active = v.get("work_active_s")
    if active is None:
        return _fmt_dur(net)
    return f"{_fmt_dur(net)} (active {_fmt_dur(active)})"


def _fmt_sessions(v: dict[str, Any]) -> str:
    total = v["sessions_total"]
    by_role = v.get("sessions_by_role") or {}
    if not by_role:
        return str(total)
    detail = " ".join(f"{r}={n}" for r, n in sorted(by_role.items()))
    return f"{total} ({detail})"


def _fmt_tasks(t: dict[str, Any]) -> str:
    return (
        f"{t['created']} created, {t['integrated']} int, {t['failed']} fail,"
        f" {t['cancelled']} can, {t['reopened']} reopen"
    )


def _fmt_first_pass(q: dict[str, Any]) -> str:
    r = q.get("first_pass_rate")
    if r is None:
        return "-"
    return f"{q['first_pass_prs']}/{q['reviewed_prs']} ({r * 100:.0f}%)"


def _fmt_ci_red(q: dict[str, Any]) -> str:
    total = q["ci_red_repairs"]
    if total == 0:
        return "0"
    return f"{total} (task={q['ci_red_repairs_task']}, final={q['ci_red_repairs_final']})"


def _fmt_diff_stat(stat: dict[str, Any] | None) -> str:
    if not stat:
        return "-"
    files = stat.get("files_changed")
    ins = stat.get("insertions")
    dels = stat.get("deletions")
    return f"{_fmt_opt(files)} files (+{_fmt_opt(ins)}/-{_fmt_opt(dels)})"


def _fmt_rubric_score(judge: dict[str, Any] | None, key: str) -> str:
    if judge is None:
        return "-"
    v = judge["scores"].get(key)
    if v is None:
        return "-"
    if key == "mean":
        return f"{float(v):.2f}/5"
    return f"{v}/5"


def _fmt_judge_rank(judge: dict[str, Any] | None) -> str:
    if judge is None or judge.get("rank") is None:
        return "-"
    suffix = " (winner)" if judge.get("is_winner") else ""
    return f"#{judge['rank']}{suffix}"


def _fmt_ext_bugs(judge: dict[str, Any] | None) -> str:
    if judge is None:
        return "-"
    b = judge["external_bugs"]
    return f"{b['total']} ({b['blocker']}B/{b['major']}M/{b['minor']}m)"


def _fmt_delta(val: Any, kind: str) -> str:
    if val is None:
        return "-"
    sign = "+" if float(val) > 0 else ""
    if kind == "usd":
        f = float(val)
        return f"-${abs(f):,.2f}" if f < 0 else f"{sign}${f:,.2f}"
    if kind == "dur":
        formatted = _fmt_dur(float(val))
        if formatted == "0s" or formatted.startswith("-"):
            return formatted
        return f"+{formatted}"
    if kind == "pct":
        return f"{sign}{float(val) * 100:.1f}pp"
    if kind == "score":
        return f"{sign}{float(val):.2f}"
    return f"{sign}{int(val)}"


def _arm_headers(card: dict[str, Any]) -> list[str]:
    base = card["baseline_arm"]
    return [
        f"{a['arm_name']} (base)" if a["arm_name"] == base else str(a["arm_name"])
        for a in card["arms"]
    ]


def _section_rows(card: dict[str, Any]) -> list[tuple[str, list[list[str]]]]:
    arms: list[dict[str, Any]] = card["arms"]

    sec0: list[list[str]] = [
        ["vendor", *[a["profile"]["vendor"] for a in arms]],
        ["model", *[_fmt_opt(a["profile"]["model"]) for a in arms]],
        ["effort", *[_fmt_opt(a["profile"]["effort"]) for a in arms]],
        ["harness_label", *[_fmt_opt(a["profile"]["harness_label"]) for a in arms]],
        ["bundle", *[_fmt_opt(a["profile"]["bundle_ref"]) for a in arms]],
        ["bundle_hash", *[_fmt_opt(a["profile"]["bundle_hash_short"]) for a in arms]],
        ["harness_kind", *[_fmt_opt(a["profile"]["harness_kind"]) for a in arms]],
        ["role_subclusters", *[_fmt_subclusters(a["profile"]["role_subclusters"]) for a in arms]],
        ["validation_contract", *[a["profile"]["validation_contract"] for a in arms]],
        ["state", *[_fmt_opt(a["profile"]["state"]) for a in arms]],
        [
            "main_pr",
            *[f"#{a['profile']['main_pr']}" if a["profile"]["main_pr"] else "-" for a in arms],
        ],
        ["main_moved", *["yes" if a["profile"]["main_moved"] else "no" for a in arms]],
    ]

    sec1: list[list[str]] = [
        ["usd_total", *[_fmt_usd_total(a["cost"]) for a in arms]],
        ["usd_cluster", *[_fmt_usd(a["cost"]["usd_cluster"]) for a in arms]],
        *[
            [f"usd: {role}", *[_fmt_role_usd(a["cost"]["usd_by_role"].get(role)) for a in arms]]
            for role in ROLE_COLS
        ],
        ["usd_complete", *["yes" if a["cost"]["usd_complete"] else "no" for a in arms]],
        ["estimated", *["yes" if a["cost"]["estimated"] else "no" for a in arms]],
        ["known_gaps", *[", ".join(a["cost"]["known_gaps"]) or "none" for a in arms]],
        ["tokens: input", *[_fmt_k(a["cost"]["tokens_by_class"]["input"]) for a in arms]],
        ["tokens: cache_read", *[_fmt_k(a["cost"]["tokens_by_class"]["cache_read"]) for a in arms]],
        [
            "tokens: cache_write",
            *[_fmt_k(a["cost"]["tokens_by_class"]["cache_write"]) for a in arms],
        ],
        ["tokens: output", *[_fmt_k(a["cost"]["tokens_by_class"]["output"]) for a in arms]],
        ["cache_hit_rate", *[_fmt_pct(a["cost"]["cache_hit_rate"]) for a in arms]],
        ["calls / turns", *[_fmt_calls(a["cost"]) for a in arms]],
        [
            "subagents_folded",
            *["yes (folded in parent)" if a["cost"]["subagents_folded"] else "no" for a in arms],
        ],
    ]

    sec2: list[list[str]] = [
        ["human_escalations", *[str(a["autonomy"]["human_escalations"]) for a in arms]],
        ["human_wait_s", *[_fmt_dur(a["autonomy"]["human_wait_s"]) for a in arms]],
        ["internal_questions", *[str(a["autonomy"]["internal_questions"]) for a in arms]],
        ["stalls", *[_fmt_stalls(a["autonomy"]["stalls"]) for a in arms]],
        ["turn_recoveries", *[str(a["autonomy"]["turn_recoveries"]) for a in arms]],
        ["guard_refusals", *[_fmt_guards(a["autonomy"]["guard_refusals"]) for a in arms]],
        ["pauses", *[_fmt_pauses(a["autonomy"]["pauses"]) for a in arms]],
    ]

    sec3: list[list[str]] = [
        ["wall_s", *[_fmt_dur(a["velocity"]["wall_s"]) for a in arms]],
        ["working_s", *[_fmt_dur(a["velocity"]["working_s"]) for a in arms]],
        ["phase: held", *[_fmt_dur(a["velocity"]["phases"]["held"]) for a in arms]],
        ["phase: work", *[_fmt_work_phase(a["velocity"]) for a in arms]],
        ["phase: review", *[_fmt_dur(a["velocity"]["phases"]["review"]) for a in arms]],
        [
            "phase: review_repair",
            *[_fmt_dur(a["velocity"]["phases"]["review_repair"]) for a in arms],
        ],
        ["phase: ci_repair", *[_fmt_dur(a["velocity"]["phases"]["ci_repair"]) for a in arms]],
        ["phase: finishing", *[_fmt_dur(a["velocity"]["phases"]["finishing"]) for a in arms]],
        [
            "phase: waiting_on_orders",
            *[_fmt_dur(a["velocity"]["phases"]["waiting_on_orders"]) for a in arms],
        ],
        [
            "phase: waiting_for_merge",
            *[_fmt_dur(a["velocity"]["phases"]["waiting_for_merge"]) for a in arms],
        ],
        ["sessions", *[_fmt_sessions(a["velocity"]) for a in arms]],
        ["resumes", *[str(a["velocity"]["resumes"]) for a in arms]],
        ["respawns", *[str(a["velocity"]["respawns"]) for a in arms]],
        ["tasks", *[_fmt_tasks(a["velocity"]["tasks"]) for a in arms]],
    ]

    sec4: list[list[str]] = [
        ["internal_prs", *[str(a["internal_quality"]["internal_prs"]) for a in arms]],
        ["review_rounds", *[str(a["internal_quality"]["review_rounds"]) for a in arms]],
        ["first_pass_rate", *[_fmt_first_pass(a["internal_quality"]) for a in arms]],
        ["internal_findings", *[str(a["internal_quality"]["internal_findings"]) for a in arms]],
        ["ci_red_repairs", *[_fmt_ci_red(a["internal_quality"]) for a in arms]],
        ["review_redrives", *[str(a["internal_quality"]["review_redrives"]) for a in arms]],
        [
            "final_diff_stat",
            *[_fmt_diff_stat(a["internal_quality"]["final_diff_stat"]) for a in arms],
        ],
    ]

    sec5: list[list[str]] = [
        ["rank", *[_fmt_judge_rank(a["external_judge"]) for a in arms]],
        *[
            [f"rubric: {k}", *[_fmt_rubric_score(a["external_judge"], k) for a in arms]]
            for k in RUBRIC_KEYS
        ],
        ["rubric: mean", *[_fmt_rubric_score(a["external_judge"], "mean") for a in arms]],
        ["external_bugs", *[_fmt_ext_bugs(a["external_judge"]) for a in arms]],
    ]

    delta_rows: list[list[str]] = []
    for key, label, kind in DELTA_ROWS:
        cells = []
        for a in arms:
            if a["is_baseline"]:
                cells.append("base")
            else:
                d = a["deltas_vs_baseline"] or {}
                cells.append(_fmt_delta(d.get(key), kind))
        delta_rows.append([label, *cells])

    return [
        ("0. Profile & Harness", sec0),
        ("1. Cost & Tokens", sec1),
        ("2. Autonomy & Clarifications", sec2),
        ("3. Velocity & Turns", sec3),
        ("4. Internal Quality", sec4),
        ("5. External Final-PR Review (Blind Judge)", sec5),
        (f"Deltas vs Baseline ({card['baseline_arm']})", delta_rows),
    ]


def _judge_notes(card: dict[str, Any]) -> list[str]:
    notes: list[str] = []
    judgements: list[dict[str, Any]] = card.get("judgements") or []
    latest_id = card.get("latest_judgement_id")
    latest = next((j for j in judgements if j["judgement_id"] == latest_id), None)

    if latest is None:
        notes.append("No completed blind judge evaluation yet.")
    else:
        lmap = ", ".join(f"{k}={v}" for k, v in sorted((latest.get("label_map") or {}).items()))
        model_str = latest["judge_model"] or "-"
        notes.append(
            f"Latest judgement: {latest['judgement_id']}"
            f" ({latest['judge_vendor']}/{model_str}; winner: {_fmt_opt(latest['winner_arm'])}"
            + (f"; labels: {lmap}" if lmap else "")
            + ")"
        )
        if latest.get("rationale"):
            notes.append(f"Rationale: {latest['rationale']}")
        for a in card["arms"]:
            ej = a.get("external_judge")
            if not ej:
                continue
            items = ej["external_bugs"]["items"]
            if items:
                notes.append(f"External bugs ({a['arm_name']}):")
                for b in items:
                    loc = f"{b.get('file', '?')}:{b['line']}" if b.get("line") else str(
                        b.get("file", "?")
                    )
                    notes.append(
                        f"  - [{b.get('severity', '?')}] {loc}: {b.get('description', '')}"
                    )

    if judgements:
        notes.append("Judge runs (cost isolated from arm spend):")
        for j in judgements:
            u = j.get("usage")
            calls_txt = (
                f"{report.shown_calls(u['api_calls'])} {j['usage_unit']}"
                if isinstance(u, dict)
                else "-"
            )
            notes.append(
                f"  - {j['judgement_id']} [{j['state']}] {j['judge_vendor']}"
                f"/{j['judge_model'] or '-'}: cost {_fmt_usd(j['cost_usd'])}, {calls_txt}"
            )
    return notes


def _render_text_table(headers: list[str], rows: list[list[str]]) -> list[str]:
    widths = [
        max(len(headers[i]), *(len(r[i]) for r in rows)) if rows else len(headers[i])
        for i in range(len(headers))
    ]
    fmt = "  ".join(f"{{:<{w}}}" for w in widths)
    sep = "  ".join("-" * w for w in widths)
    return [
        fmt.format(*headers).rstrip(),
        sep,
        *[fmt.format(*r).rstrip() for r in rows],
    ]


def _md_escape(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def _render_md_table(headers: list[str], rows: list[list[str]]) -> list[str]:
    out = [
        "| " + " | ".join(_md_escape(h) for h in headers) + " |",
        "| " + " | ".join("---" for _ in headers) + " |",
    ]
    for r in rows:
        out.append("| " + " | ".join(_md_escape(c) for c in r) + " |")
    return out


def render_text(card: dict[str, Any]) -> str:
    """Render an N-arm scorecard as aligned plain-text tables (metrics as rows, arms as columns)."""
    head_cols = ["Metric", *_arm_headers(card)]
    as_of = (card.get("prices") or {}).get("as_of") or "-"
    out: list[str] = [
        f"Experiment {card['exp_id']} ({card['state']}): {card['title']}",
        f"Project: {card['project']} | Repo: {card['repo']}"
        f" | Base SHA: {_fmt_opt(card.get('base_sha_short'))}"
        f" | Arms: {card['arm_count']} | Baseline: {card['baseline_arm']}"
        + (f" | Winner: {card['winner_arm']}" if card.get("winner_arm") else ""),
        f"Prices as of {as_of} (list-price estimate; usd* = incomplete)",
    ]
    for title, rows in _section_rows(card):
        out.append("")
        out.append(f"== {title} ==")
        out.extend(_render_text_table(head_cols, rows))
        if title.startswith("5."):
            out.extend(_judge_notes(card))
    return "\n".join(out)


def render_markdown(card: dict[str, Any]) -> str:
    """Render an N-arm scorecard as GitHub-flavored Markdown tables
    (metrics as rows, arms as columns)."""
    head_cols = ["Metric", *_arm_headers(card)]
    as_of = (card.get("prices") or {}).get("as_of") or "-"
    out: list[str] = [
        f"# Experiment Scorecard: {card['title']} (`{card['exp_id']}`)",
        "",
        f"- **State:** `{card['state']}`"
        f" | **Project:** `{card['project']}`"
        f" | **Repo:** `{card['repo']}`"
        f" | **Base SHA:** `{_fmt_opt(card.get('base_sha_short'))}`",
        f"- **Arms:** {card['arm_count']}"
        f" | **Baseline:** `{card['baseline_arm']}`"
        + (f" | **Winner:** `{card['winner_arm']}`" if card.get("winner_arm") else "")
        + f" | **Prices as of:** `{as_of}` (`*` = incomplete)",
    ]
    for title, rows in _section_rows(card):
        out.append("")
        out.append(f"## {title}")
        out.append("")
        out.extend(_render_md_table(head_cols, rows))
        if title.startswith("5."):
            notes = _judge_notes(card)
            if notes:
                out.append("")
                out.extend(notes)
    return "\n".join(out)


# -- CLI handler (`cluster exp report <exp_id> [--baseline <arm>] [--json | --markdown]`)


def _report_parser() -> client_verbs.Parser:
    p = client_verbs.Parser(
        prog="cluster exp report",
        description="N-arm side-by-side experiment scorecard grounded in cluster.db",
    )
    p.add_argument("exp_id", help="experiment identifier")
    p.add_argument(
        "--baseline",
        default=None,
        help="arm name to use as delta baseline (default: arm 0 by arm_order)",
    )
    fmt = p.add_mutually_exclusive_group()
    fmt.add_argument("--json", action="store_true", help="print one JSON object on one line")
    fmt.add_argument(
        "--markdown",
        action="store_true",
        help="render scorecard as GitHub-flavored Markdown tables",
    )
    return p


def report_verb(argv: list[str]) -> int:
    """CLI handler for `cluster exp report <exp_id> [--baseline <arm>] [--json | --markdown]`."""
    as_json = "--json" in argv
    parser = _report_parser()
    try:
        ns = parser.parse_args(argv)
    except client_verbs.ArgsError as exc:
        boundary.emit({"ok": False, "error": "bad_args", "detail": str(exc)}, as_json)
        return boundary.BAD_ARGS
    except SystemExit as exc:
        return int(exc.code or 0)

    def body() -> dict[str, Any]:
        conn = db.connect()
        try:
            return build_scorecard(conn, ns.exp_id, baseline=ns.baseline)
        finally:
            conn.close()

    renderer = None if ns.json else (render_markdown if ns.markdown else render_text)
    return boundary.guarded(body, ns.json, render=renderer)


#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
