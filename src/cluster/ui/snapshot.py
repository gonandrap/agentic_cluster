# cluster hook protocol 1
"""The UI's JSON: `status` (design 2.5) plus what the page needs to answer "what is each
cluster doing right now, and what is blocked on me", read in one snapshot

The object is a superset of `cluster status --json`: every key `status` returns is here with
the same value, and the UI's additions are extra keys beside them. Never settings, env,
prompts, transcript paths or text, briefs, review notes, answers, message bodies or file
contents: every added field is picked by name below, never copied wholesale from a row.
"""

import json
import re
import shlex
import sqlite3
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from .. import CONTRACT, db, exp_report, graph, harness, machines, status, vendors
from ..errors import VerbError
from . import graph_read

#: Spec 3.5 targets, used when a session's bundle cannot be read
DEFAULT_TARGETS = {"lead": 18_000, "worker": 20_000}
#: A reconcile older than this is flagged (the supervisor reconciles every 30 s, design 3.2)
RECONCILE_STALE_S = 120
#: Terminal clusters still listed: every unpurged `failed`, and others this recent
FINISHED_WINDOW_S = 24 * 3600
FINISHED_MAX = 20
EXPERIMENTS_MAX = 50
EVENTS_TAIL = 40
TEXT_MAX = 200
TITLE_MAX = 120
RATIONALE_MAX = 300
#: Event payload fields the UI never forwards (a path into the user's transcripts)
EVENT_HIDDEN = frozenset({"transcript_path"})
#: Safe live session activity enums and bare tool-name pattern (no paths, args, or raw text)
_SAFE_PHASES = frozenset({"idle", "waiting_model", "running_tool", "cancelling"})
_SAFE_TOOL_NAME = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")


def _safe_activity(raw: Any) -> dict[str, Any] | None:
    """Pick only safe non-secret live phase fields (zero paths, args, or log text)"""
    if not isinstance(raw, Mapping):
        return None
    phase = raw.get("phase")
    if not isinstance(phase, str) or phase not in _SAFE_PHASES:
        return None
    raw_tool = raw.get("active_tool")
    tool = (raw_tool if phase == "running_tool" and isinstance(raw_tool, str)
            and _SAFE_TOOL_NAME.fullmatch(raw_tool) else None)
    raw_since = raw.get("active_tool_since")
    tool_since = (float(raw_since) if tool is not None and isinstance(raw_since, int | float)
                  and not isinstance(raw_since, bool) else None)
    raw_prog = raw.get("last_progress_at")
    last_progress = (float(raw_prog) if isinstance(raw_prog, int | float)
                     and not isinstance(raw_prog, bool) else None)
    raw_rec = raw.get("silent_recoveries")
    recoveries = (int(raw_rec) if isinstance(raw_rec, int) and not isinstance(raw_rec, bool)
                  and raw_rec >= 0 else 0)
    return {
        "phase": phase,
        "active_tool": tool,
        "active_tool_since": tool_since,
        "last_progress_at": last_progress,
        "silent_recoveries": recoveries,
    }

TargetFor = Callable[[str | None, str], int | None]


def _clip(value: Any, limit: int = TEXT_MAX) -> Any:
    if isinstance(value, str) and len(value) > limit:
        return value[: limit - 1] + "…"
    return value


def _json(value: str | None) -> Any:
    return None if value is None else json.loads(value)


def safe_url(value: Any) -> str | None:
    """A link the page may render: an `https://` URL without spaces or control characters;
    anything else (`javascript:`, `http:`, relative, junk) is None"""
    if not isinstance(value, str) or not value.startswith("https://") or len(value) > 2048:
        return None
    if any(ch.isspace() or ord(ch) < 32 or ch in "\"'<>\\`" for ch in value):
        return None
    return value


def answer_command(question_id: str) -> str:
    """The exact command that answers a client-owned question (2.1 `answer`); the command id
    names this one answer, so a repeat is a harmless duplicate"""
    qid, cid = shlex.quote(question_id), shlex.quote(f"answer-{question_id}")
    return f'cluster answer {qid} "<your answer>" --command-id {cid}'


def _scrub(value: Any) -> Any:
    """An event payload with hidden fields removed at every depth and long strings clipped"""
    if isinstance(value, dict):
        return {k: _scrub(v) for k, v in value.items() if k not in EVENT_HIDDEN}
    if isinstance(value, list):
        return [_scrub(v) for v in value]
    return _clip(value)


def _main_pr_url(conn: sqlite3.Connection, order_id: str, main_pr: int | None,
                 prs: dict[int, sqlite3.Row]) -> str | None:
    """The PR to the default branch: its `prs` row's URL, else the newest `ready_for_main`
    event's (2.3 carries `url`)"""
    if main_pr is None:
        return None
    row = prs.get(main_pr)
    if row is not None and safe_url(row["url"]):
        return safe_url(row["url"])
    for ev in conn.execute("SELECT payload FROM events WHERE order_id = ? AND"
                           " type = 'ready_for_main' ORDER BY id DESC LIMIT 5", (order_id,)):
        payload = json.loads(ev["payload"])
        if payload.get("pr") == main_pr and safe_url(payload.get("url")):
            return safe_url(payload.get("url"))
    return None


def target_reader(cluster_home: Path) -> TargetFor:
    """`(bundle ref, role) -> start-context target`: only the manifest's
    `start_context_target` is read, never any other setting; lead uses `lead`, every other
    role `worker`"""
    cache: dict[str, dict[str, int]] = {}

    def targets(ref: str | None) -> dict[str, int]:
        ref = ref or harness.DEFAULT_REF
        if ref not in cache:
            found: dict[str, int] = {}
            try:
                manifest = json.loads(
                    (harness.bundle_dir(cluster_home, ref) / "manifest.json").read_text())
                raw = manifest.get("start_context_target", {})
                found = {k: int(raw[k]) for k in DEFAULT_TARGETS if isinstance(raw.get(k), int)}
            except (OSError, ValueError, AttributeError, harness.BundleError):
                found = {}
            cache[ref] = {**DEFAULT_TARGETS, **found}
        return cache[ref]

    def target_for(ref: str | None, role: str) -> int | None:
        return targets(ref)["lead" if role == "lead" else "worker"]

    return target_for


def _session_extra(row: sqlite3.Row, task_titles: dict[str, str], bundle: str | None,
                   target_for: TargetFor, *, resumes: int = 0,
                   raw_usage: Any = None) -> dict[str, Any]:
    times = [t for t in (row["last_hook_at"], row["last_turn_at"], row["created_at"])
             if t is not None]
    target = target_for(row["bundle"] or bundle, row["role"])
    vendor = status.vendor_of(row)
    usage = _json(row["usage"]) if raw_usage is None and row["usage"] is not None else raw_usage
    respawns = row["respawns"]
    return {"task_id": row["task_id"],
            "task_title": _clip(task_titles.get(row["task_id"] or ""), TITLE_MAX),
            "parent_session_id": row["parent_session_id"],
            "model": row["model"], "effort": row["effort"], "respawns": respawns,
            "created_at": row["created_at"], "last_turn_at": row["last_turn_at"],
            "last_hook_at": row["last_hook_at"], "last_activity": max(times),
            "waiting_since": row["waiting_since"], "stalled_at": row["stalled_at"],
            "start_context_target": target,
            "capabilities": vendors.reporting_capabilities(vendor),
            "metrics": vendors.normalize_usage(
                vendor, usage,
                start_context=row["start_context"],
                start_context_target=target,
                last_wake_calls=row["last_wake_calls"],
                last_wake_reads=row["last_wake_reads"],
                resumes=resumes,
                respawns=respawns or 0,
            )}


def _pr_extra(row: sqlite3.Row) -> dict[str, Any]:
    return {"test_state": row["test_state"], "queued_at": row["queued_at"],
            "url": safe_url(row["url"]),
            "created_at": row["created_at"], "updated_at": row["updated_at"]}


def _order_wait(conn: sqlite3.Connection, o: sqlite3.Row, now: float) -> dict[str, Any] | None:
    """`graph.order_wait` with sanitized PR URLs and clipped titles for UI display"""
    wait = graph.order_wait(conn, o, now=now)
    if wait is None:
        return None
    on: list[dict[str, Any]] = []
    for entry in wait["on"]:
        raw_url = entry.get("url")
        url = safe_url(raw_url)
        if url is None and raw_url is None and entry.get("main_pr") is not None:
            url = _main_pr_url(conn, entry["order_id"], entry["main_pr"], {})
        on.append({**entry, "title": _clip(entry.get("title"), TITLE_MAX), "url": url})
    return {**wait, "on": on}


def _blocked_by_orders(conn: sqlite3.Connection, oid: str) -> list[dict[str, Any]]:
    """Active order-level blocking edges for `oid`, aggregated by target order"""
    edges = graph.order_blocking_edges(conn, oid)
    if not edges:
        return []
    grouped: dict[str, dict[str, Any]] = {}
    for e in edges:
        target = e.to_order or e.to_id
        bucket = grouped.get(target)
        if bucket is None:
            bucket = {"kinds": set(), "paths": set(), "edge_count": 0}
            grouped[target] = bucket
        bucket["kinds"].add(e.kind)
        bucket["paths"].update(e.paths)
        bucket["edge_count"] += 1
    out: list[dict[str, Any]] = []
    for target, bucket in grouped.items():
        row = conn.execute(
            "SELECT order_id, title, state, main_pr FROM orders WHERE order_id = ?",
            (target,),
        ).fetchone()
        pr = row["main_pr"] if row is not None else None
        url: str | None = None
        if pr is not None:
            got = conn.execute(
                "SELECT url FROM prs WHERE order_id = ? AND number = ?",
                (target, pr),
            ).fetchone()
            if got is not None:
                url = safe_url(got["url"])
            else:
                url = _main_pr_url(conn, target, pr, {})
        out.append({
            "order_id": target,
            "title": _clip(row["title"], TITLE_MAX) if row is not None else None,
            "state": row["state"] if row is not None else None,
            "main_pr": pr,
            "url": url,
            "kinds": sorted(bucket["kinds"]),
            "paths": sorted(bucket["paths"]),
            "edge_count": bucket["edge_count"],
        })
    return out


def _enrich_cluster(conn: sqlite3.Connection, c: dict[str, Any],
                    target_for: TargetFor, now: float) -> None:
    """Add the UI's fields to one `status` cluster object, in place; nothing of status's own
    values changes"""
    oid = c["order_id"]
    o = conn.execute("SELECT * FROM orders WHERE order_id = ?", (oid,)).fetchone()
    tasks = {t["task_id"]: t for t in conn.execute(
        "SELECT * FROM tasks WHERE order_id = ?", (oid,))}
    titles = {tid: t["title"] for tid, t in tasks.items()}
    sessions = {s["session_id"]: s for s in conn.execute(
        "SELECT * FROM sessions WHERE order_id = ?", (oid,))}
    prs = {p["number"]: p for p in conn.execute("SELECT * FROM prs WHERE order_id = ?", (oid,))}
    queue = sorted((t for t in tasks.values() if t["state"] == "in_queue"),
                   key=lambda t: (t["delivered_at"] is None, t["delivered_at"] or 0,
                                  t["created_at"]))
    position = {t["task_id"]: i for i, t in enumerate(queue, 1)}

    main_pr = c["main_pr"]
    main_row = prs.get(main_pr) if main_pr is not None else None
    if main_row is not None:
        main_state = main_row["state"]
    elif main_pr is None:
        main_state = None
    else:  # the PR to main is mirrored on the order, not in `prs`: its state follows the order
        main_state = {"merged": "merged", "cancelled": "closed"}.get(c["state"], "open")
    c.update({
        "branch": f"cluster/{c['cluster_id']}", "kind": o["kind"], "repo": o["repo"],
        "default_branch": o["default_branch"], "depends_on": _json(o["depends_on"]) or [],
        "created_at": o["created_at"], "released_at": o["released_at"],
        "paused_at": o["paused_at"], "updated_at": o["updated_at"],
        "lead_respawns": o["lead_respawns"], "main_pr_state": main_state,
        "main_pr_url": _main_pr_url(conn, oid, main_pr, prs),
        "order_wait": _order_wait(conn, o, now),
        "blocked_by_orders": _blocked_by_orders(conn, oid),
    })
    c.pop("local_test_run", None)
    for s in c["sessions"]:
        if "activity" in s:
            act = _safe_activity(s["activity"])
            if act is not None:
                s["activity"] = act
            else:
                s.pop("activity", None)
        s.update(_session_extra(sessions[s["session_id"]], titles, o["bundle"], target_for,
                                resumes=int(s.get("resumes") or 0), raw_usage=s.get("usage")))
    for t in c["tasks"]:
        row = tasks[t["task_id"]]
        pr = prs.get(t["pr"]) if t["pr"] is not None else None
        t.update({"title": _clip(row["title"], TITLE_MAX), "reason": row["reason"],
                  "branch": row["branch"], "asked_from": row["asked_from"],
                  "delivered_at": row["delivered_at"], "queue_position":
                  position.get(t["task_id"]), "created_at": row["created_at"],
                  "updated_at": row["updated_at"],
                  "pr_state": pr["state"] if pr else None,
                  "pr_url": safe_url(pr["url"]) if pr else None,
                  "ci_state": pr["ci_state"] if pr else None,
                  "test_state": pr["test_state"] if pr else None,
                  "review_state": pr["review_state"] if pr else None})
        for s in t["sessions"]:
            if "activity" in s:
                act = _safe_activity(s["activity"])
                if act is not None:
                    s["activity"] = act
                else:
                    s.pop("activity", None)
            s.update(_session_extra(sessions[s["session_id"]], titles, o["bundle"], target_for,
                                    resumes=int(s.get("resumes") or 0), raw_usage=s.get("usage")))
    questions = {q["question_id"]: q for q in conn.execute(
        "SELECT question_id, created_at, claimed_by, claimed_at FROM questions"
        " WHERE order_id = ?", (oid,))}
    for q in c["questions"]:
        row = questions[q["question_id"]]
        q.update({"created_at": row["created_at"], "claimed_by": row["claimed_by"],
                  "claimed_at": row["claimed_at"]})
    for p in c["prs"]:
        p.update(_pr_extra(prs[p["number"]]))


def _held(conn: sqlite3.Connection, project: str) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT order_id, title, created_at, depends_on FROM orders"
                        " WHERE project = ? AND state = 'held' ORDER BY created_at, rowid",
                        (project,))
    return [{"order_id": r["order_id"], "title": _clip(r["title"], TITLE_MAX),
             "created_at": r["created_at"], "depends_on": _json(r["depends_on"]) or [],
             "position": i} for i, r in enumerate(rows, 1)]


def _finished(conn: sqlite3.Connection, project: str, now: float) -> list[dict[str, Any]]:
    terminal = sorted(machines.CLUSTER.terminal)
    marks = ", ".join("?" for _ in terminal)
    rows = conn.execute(
        f"SELECT * FROM orders WHERE project = ? AND state IN ({marks})"
        " AND ((state = 'failed' AND cleaned_at IS NULL) OR updated_at >= ?)"
        " ORDER BY updated_at DESC, rowid DESC LIMIT ?",
        (project, *terminal, now - FINISHED_WINDOW_S, FINISHED_MAX))
    return [{"order_id": r["order_id"], "cluster_id": r["cluster_id"],
             "vendor": status.vendor_of(r),
             "role_subclusters": status.role_subclusters_of(r),
             "validation_contract": status.validation_contract_of(r),
             "title": _clip(r["title"], TITLE_MAX),
             "state": r["state"], "reason": r["reason"],
             "main_pr": r["main_pr"], "updated_at": r["updated_at"],
             "main_pr_url": _main_pr_url(conn, r["order_id"], r["main_pr"], {})}
            for r in rows.fetchall()]


def _event(row: sqlite3.Row) -> dict[str, Any]:
    fields = _scrub(json.loads(row["payload"]))
    return {"id": row["id"], "ts": row["ts"], "type": row["type"], "project": row["project"],
            "order_id": row["order_id"], "cluster_id": row["cluster_id"], "fields": fields}


def _needs_you(projects: dict[str, Any], now: float) -> list[dict[str, Any]]:
    """What waits on the user, most urgent first: client-owned questions, PRs ready for main,
    failed clusters, stalled sessions, paused clusters"""
    found: list[tuple[int, dict[str, Any]]] = []
    for name, p in projects.items():
        for c in p["clusters"]:
            base = {"project": name, "order_id": c["order_id"], "title": c["title"]}
            for q in c["questions"]:
                if q["owner"] == "client":
                    found.append((0, {**base, "kind": "question", "question_id":
                                      q["question_id"], "text": _clip(q["text"]),
                                      "answer_command": answer_command(q["question_id"]),
                                      "since": q["created_at"]}))
            if c["state"] == "ready_for_main":
                found.append((1, {**base, "kind": "ready_for_main", "main_pr": c["main_pr"],
                                  "url": c["main_pr_url"], "since": c["updated_at"]}))
            every = c["sessions"] + [s for t in c["tasks"] for s in t["sessions"]]
            for s in every:
                if s["stalled_at"] is not None and s["state"] not in ("ended", "lost"):
                    item = {**base, "kind": "stalled", "session_id": s["session_id"],
                            "role": s["role"], "since": s["stalled_at"]}
                    if s.get("activity") is not None:
                        item["activity"] = s["activity"]
                    found.append((3, item))
            if c["state"] == "paused":
                found.append((4, {**base, "kind": "paused", "since": c["paused_at"]}))
        for f in p["finished"]:
            if f["state"] == "failed":
                found.append((2, {"project": name, "order_id": f["order_id"],
                                  "title": f["title"], "kind": "failed", "reason": f["reason"],
                                  "since": f["updated_at"]}))
    found.sort(key=lambda item: (item[0], item[1]["since"] or now))
    return [item for _, item in found]


def _allowlisted_judgement(card: Mapping[str, Any]) -> dict[str, Any] | None:
    """Strict UI allowlist for the latest judgement summary (zero raw_json/scores/label_map)."""
    judgements = card.get("judgements")
    if not isinstance(judgements, list) or not judgements:
        return None
    latest_id = card.get("latest_judgement_id")
    latest: Mapping[str, Any] | None = None
    if latest_id is not None:
        latest = next(
            (
                j for j in judgements
                if isinstance(j, Mapping) and j.get("judgement_id") == latest_id
            ),
            None,
        )
    if latest is None:
        cand = judgements[-1]
        latest = cand if isinstance(cand, Mapping) else None
    if latest is None:
        return None
    raw_ranking = latest.get("ranking")
    ranking = (
        [x for x in raw_ranking if isinstance(x, str)]
        if isinstance(raw_ranking, list)
        else None
    )
    raw_rationale = latest.get("rationale")
    rationale = (
        _clip(raw_rationale, RATIONALE_MAX)
        if isinstance(raw_rationale, str)
        else None
    )
    return {
        "judgement_id": latest.get("judgement_id"),
        "state": latest.get("state"),
        "judge_vendor": latest.get("judge_vendor"),
        "judge_model": latest.get("judge_model"),
        "winner_arm": latest.get("winner_arm"),
        "ranking": ranking,
        "rationale": rationale,
        "created_at": latest.get("created_at"),
    }


def _allowlisted_arm(conn: sqlite3.Connection, arm: Mapping[str, Any]) -> dict[str, Any]:
    """Strict UI allowlist for one experiment arm (zero briefs, paths, descriptions, or notes)."""
    oid = str(arm["order_id"])
    prof = arm["profile"]
    cost = arm["cost"]
    vel = arm["velocity"]
    iq = arm["internal_quality"]
    aut = arm["autonomy"]
    ej = arm.get("external_judge")

    raw_pr = prof.get("main_pr")
    main_pr = raw_pr if isinstance(raw_pr, int) and not isinstance(raw_pr, bool) else None
    prs_map: dict[int, sqlite3.Row] = {}
    if main_pr is not None:
        pr_row = conn.execute(
            "SELECT number, url FROM prs WHERE order_id = ? AND number = ?",
            (oid, main_pr),
        ).fetchone()
        if pr_row is not None:
            prs_map[main_pr] = pr_row
    main_pr_url = _main_pr_url(conn, oid, main_pr, prs_map)

    raw_sub = prof.get("role_subclusters")
    role_subclusters = (
        {str(k): bool(v) for k, v in raw_sub.items() if isinstance(v, bool)}
        if isinstance(raw_sub, Mapping)
        else {}
    )
    raw_phases = vel.get("phases")
    phases_net: dict[str, float | None] = (
        {
            str(k): (
                float(v)
                if isinstance(v, int | float) and not isinstance(v, bool)
                else None
            )
            for k, v in raw_phases.items()
        }
        if isinstance(raw_phases, Mapping)
        else {}
    )

    judge_rank = ej.get("rank") if isinstance(ej, Mapping) else None
    judge_mean_score = (
        ej["scores"].get("mean")
        if isinstance(ej, Mapping) and isinstance(ej.get("scores"), Mapping)
        else None
    )
    external_bugs_total = (
        ej["external_bugs"].get("total")
        if isinstance(ej, Mapping) and isinstance(ej.get("external_bugs"), Mapping)
        else None
    )
    external_bugs_blocker = (
        ej["external_bugs"].get("blocker")
        if isinstance(ej, Mapping) and isinstance(ej.get("external_bugs"), Mapping)
        else None
    )

    return {
        "arm_name": str(arm["arm_name"]),
        "order_id": oid,
        "state": prof.get("state"),
        "vendor": prof.get("vendor"),
        "model": prof.get("model"),
        "effort": prof.get("effort"),
        "harness_label": _clip(prof.get("harness_label"), TITLE_MAX),
        "bundle_ref": prof.get("bundle_ref"),
        "bundle_hash_short": prof.get("bundle_hash_short"),
        "role_subclusters": role_subclusters,
        "validation_contract": prof.get("validation_contract"),
        "main_pr": main_pr,
        "main_pr_url": main_pr_url,
        "usd_total": cost.get("usd_total"),
        "usd_complete": bool(cost.get("usd_complete")),
        "working_s": vel.get("working_s"),
        "phases_net": phases_net,
        "internal_prs": int(iq.get("internal_prs") or 0),
        "review_rounds": int(iq.get("review_rounds") or 0),
        "first_pass_rate": iq.get("first_pass_rate"),
        "internal_findings": int(iq.get("internal_findings") or 0),
        "ci_red_repairs": int(iq.get("ci_red_repairs") or 0),
        "human_escalations": int(aut.get("human_escalations") or 0),
        "stalls": int((aut.get("stalls") or {}).get("count") or 0),
        "guard_refusals": int((aut.get("guard_refusals") or {}).get("total") or 0),
        "judge_rank": judge_rank,
        "judge_mean_score": judge_mean_score,
        "external_bugs_total": external_bugs_total,
        "external_bugs_blocker": external_bugs_blocker,
    }


def _allowlisted_experiment(conn: sqlite3.Connection, card: Mapping[str, Any]) -> dict[str, Any]:
    """Strict UI allowlist for one experiment scorecard (Decision E14)."""
    raw_sha = card.get("base_sha_short")
    if isinstance(raw_sha, str) and raw_sha:
        base_sha: str | None = raw_sha[:12]
    else:
        full_sha = card.get("base_sha")
        base_sha = full_sha[:12] if isinstance(full_sha, str) and full_sha else None
    arms = [_allowlisted_arm(conn, a) for a in card["arms"]]
    return {
        "exp_id": card["exp_id"],
        "project": card["project"],
        "repo": card["repo"],
        "title": _clip(card["title"], TITLE_MAX),
        "state": card["state"],
        "base_sha": base_sha,
        "winner_arm": card.get("winner_arm"),
        "created_at": card.get("created_at"),
        "decided_at": card.get("decided_at"),
        "arm_count": len(arms),
        "arms": arms,
        "latest_judgement": _allowlisted_judgement(card),
    }


def _experiments(conn: sqlite3.Connection, cluster_home: Path,
                 now: float) -> list[dict[str, Any]]:
    """Allowlisted N-arm experiments read inside an active `db.read()` snapshot; safe on v4."""
    if not status.has_table(conn, "experiments") or not status.has_table(conn, "experiment_arms"):
        return []
    rows = conn.execute(
        "SELECT exp_id FROM experiments ORDER BY created_at DESC, rowid DESC LIMIT ?",
        (EXPERIMENTS_MAX,),
    ).fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        exp_id = str(row["exp_id"])
        try:
            card = exp_report._build_scorecard_in_read(  # noqa: SLF001
                conn, exp_id, cluster_home=cluster_home, now=now
            )
        except VerbError:
            continue
        out.append(_allowlisted_experiment(conn, card))
    return out


def snapshot(conn: sqlite3.Connection | None, now: float, cluster_home: Path) -> dict[str, Any]:
    """The UI's one object, read in one snapshot; `conn` None means no store yet"""
    if conn is None:
        return {"ok": True, "contract": CONTRACT, "store": "missing", "snapshot_at": now,
                "as_of": None, "last_reconcile": None, "reconcile_stale": True,
                "projects": {}, "needs_you": [], "events": [], "experiments": []}
    target_for = target_reader(cluster_home)
    with db.read(conn):
        out = status._status(conn, None, None, cluster_home=cluster_home,  # noqa: SLF001
                             include_local_tests=False)
        for name, p in out["projects"].items():
            for c in p["clusters"]:
                _enrich_cluster(conn, c, target_for, now)
            p["cap"] = None  # the cap lives in the client's config, not in the store
            p["held_orders"] = _held(conn, name)
            p["finished"] = _finished(conn, name, now)
            p["graph"] = graph_read.read_graph(conn, name)
        exps = _experiments(conn, cluster_home, now)
        tail = conn.execute("SELECT * FROM events ORDER BY id DESC LIMIT ?",
                            (EVENTS_TAIL,)).fetchall()
    as_of = out["as_of"]
    out.update({"store": "ok", "snapshot_at": now, "last_reconcile": as_of,
                "reconcile_stale": as_of is None or now - as_of > RECONCILE_STALE_S,
                "needs_you": _needs_you(out["projects"], now),
                "events": [_event(r) for r in tail],
                "experiments": exps})
    return out

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
