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

from .. import (
    CONTRACT,
    db,
    exp_report,
    graph,
    harness,
    machines,
    phases,
    refusals,
    status,
    vendors,
)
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


def _refused(conn: sqlite3.Connection, r: sqlite3.Row) -> dict[str, Any]:
    """Additive, only on an order whose lead start was refused for good (`refusals`)"""
    rec = refusals.view(conn, r)
    return {} if rec is None else {"refused": rec}


def _finished(conn: sqlite3.Connection, project: str, now: float) -> list[dict[str, Any]]:
    terminal = sorted(machines.CLUSTER.terminal)
    marks = ", ".join("?" for _ in terminal)
    rows = conn.execute(
        f"SELECT * FROM orders WHERE project = ? AND state IN ({marks})"
        " AND ((state = 'failed' AND cleaned_at IS NULL) OR updated_at >= ?)"
        " ORDER BY updated_at DESC, rowid DESC LIMIT ?",
        (project, *terminal, now - FINISHED_WINDOW_S, FINISHED_MAX))
    return [{**_refused(conn, r), "order_id": r["order_id"], "cluster_id": r["cluster_id"],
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
                                  "since": f["updated_at"],
                                  **({"refused": f["refused"]} if "refused" in f else {})}))
    found.sort(key=lambda item: (item[0], item[1]["since"] or now))
    return [item for _, item in found]


def _arm_main_pr_url(conn: sqlite3.Connection, order_id: str, main_pr: int | None) -> str | None:
    if main_pr is None:
        return None
    row = conn.execute(
        "SELECT url FROM prs WHERE order_id = ? AND number = ?",
        (order_id, main_pr),
    ).fetchone()
    prs = {main_pr: row} if row is not None else {}
    return _main_pr_url(conn, order_id, main_pr, prs)


def _experiment_arm_view(conn: sqlite3.Connection, arm: dict[str, Any]) -> dict[str, Any]:
    """Explicit allowlist projection for one experiment arm (Decision E14)"""
    profile = arm["profile"]
    cost = arm["cost"]
    velocity = arm["velocity"]
    quality = arm["quality"]
    autonomy = arm["autonomy"]
    judge = arm.get("judge")
    raw_sub = profile.get("role_subclusters")
    role_subclusters = (
        {str(k): bool(v) for k, v in raw_sub.items()} if isinstance(raw_sub, Mapping) else {}
    )
    raw_phases = velocity.get("phases")
    phases_net = {
        name: raw_phases.get(name) if isinstance(raw_phases, Mapping) else None
        for name in phases.PHASES
    }
    main_pr = profile.get("main_pr")
    return {
        "arm_name": arm["arm_name"],
        "order_id": arm["order_id"],
        "state": profile["state"],
        "vendor": profile["vendor"],
        "model": profile["model"],
        "effort": profile["effort"],
        "harness_label": _clip(profile["harness_label"], TITLE_MAX),
        "bundle_ref": profile["bundle_ref"],
        "bundle_hash_short": profile["bundle_hash_short"],
        "role_subclusters": role_subclusters,
        "validation_contract": profile["validation_contract"],
        "main_pr": main_pr,
        "main_pr_url": _arm_main_pr_url(conn, arm["order_id"], main_pr),
        "usd_total": cost["usd_total"],
        "usd_complete": bool(cost["usd_complete"]),
        "working_s": velocity["working_s"],
        "phases_net": phases_net,
        "internal_prs": quality["internal_prs"],
        "review_rounds": quality["review_rounds"],
        "first_pass_rate": quality["first_pass_rate"],
        "internal_findings": quality["internal_findings"],
        "ci_red_repairs": quality["ci_red_repairs"],
        "human_escalations": autonomy["human_escalations"],
        "stalls": int(autonomy["stalls"]["count"]),
        "guard_refusals": int(autonomy["guard_refusals"]["total"]),
        "judge_rank": judge["rank"] if isinstance(judge, Mapping) else None,
        "judge_mean_score": (
            judge["rubric"]["mean"]
            if isinstance(judge, Mapping) and isinstance(judge.get("rubric"), Mapping)
            else None
        ),
        "external_bugs_total": (
            judge["external_bugs"]["total"]
            if isinstance(judge, Mapping) and isinstance(judge.get("external_bugs"), Mapping)
            else None
        ),
        "external_bugs_blocker": (
            judge["external_bugs"]["blocker"]
            if isinstance(judge, Mapping) and isinstance(judge.get("external_bugs"), Mapping)
            else None
        ),
    }


def _judgement_view(j: Any) -> dict[str, Any] | None:
    """Explicit allowlist projection for `latest_judgement` (Decision E14)"""
    if not isinstance(j, Mapping):
        return None
    raw_ranking = j.get("ranking")
    ranking = [str(x) for x in raw_ranking] if isinstance(raw_ranking, list) else None
    return {
        "judgement_id": j["judgement_id"],
        "state": j["state"],
        "judge_vendor": j["judge_vendor"],
        "judge_model": j["judge_model"],
        "winner_arm": j["winner_arm"],
        "ranking": ranking,
        "rationale": _clip(j.get("rationale"), RATIONALE_MAX),
        "created_at": j["created_at"],
    }


def _experiment_view(conn: sqlite3.Connection, sc: dict[str, Any]) -> dict[str, Any]:
    """Explicit allowlist projection for one N-arm experiment (Decision E14)"""
    base_sha = sc.get("base_sha_short")
    if not isinstance(base_sha, str):
        raw_sha = sc.get("base_sha")
        base_sha = raw_sha[:12] if isinstance(raw_sha, str) else ""
    arms = [_experiment_arm_view(conn, a) for a in sc["arms"]]
    return {
        "exp_id": sc["exp_id"],
        "project": sc["project"],
        "repo": sc["repo"],
        "title": _clip(sc["title"], TITLE_MAX),
        "state": sc["state"],
        "base_sha": base_sha[:12],
        "winner_arm": sc["winner_arm"],
        "created_at": sc["created_at"],
        "decided_at": sc["decided_at"],
        "arm_count": len(arms),
        "arms": arms,
        "latest_judgement": _judgement_view(sc.get("latest_judgement")),
    }


def _experiments(conn: sqlite3.Connection, cluster_home: Path, now: float) -> list[dict[str, Any]]:
    """Allowlisted N-arm experiments list; returns `[]` safely on unmigrated v4 stores"""
    if not status.has_table(conn, "experiments") or not status.has_table(conn, "experiment_arms"):
        return []
    if conn.execute("SELECT 1 FROM experiments LIMIT 1").fetchone() is None:
        return []
    scorecards = exp_report.list_scorecards(
        conn, home_dir=cluster_home, now=now, limit=EXPERIMENTS_MAX, skip_errors=True,
    )
    return [_experiment_view(conn, sc) for sc in scorecards]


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
        tail = conn.execute("SELECT * FROM events ORDER BY id DESC LIMIT ?",
                            (EVENTS_TAIL,)).fetchall()
        experiments_list = _experiments(conn, cluster_home, now)
    as_of = out["as_of"]
    out.update({"store": "ok", "snapshot_at": now, "last_reconcile": as_of,
                "reconcile_stale": as_of is None or now - as_of > RECONCILE_STALE_S,
                "needs_you": _needs_you(out["projects"], now),
                "events": [_event(r) for r in tail],
                "experiments": experiments_list})
    return out

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
