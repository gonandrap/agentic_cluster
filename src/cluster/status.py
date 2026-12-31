# cluster hook protocol 1
"""`status` (design 2.5): what the client, the lead and the UI read

Never settings, env, prompts or transcript text.
"""

import json
import sqlite3
from pathlib import Path
from typing import Any

from . import (
    CONTRACT,
    db,
    denials,
    graph,
    home,
    leadview,
    machines,
    prices,
    refusals,
    resources,
    stalls,
    telemetry,
    whyheld,
)
from . import questions as qmod
from . import queuestate as qs
from .errors import VerbError

#: `vendors.DEFAULT`, not imported: the status path loads no adapter
DEFAULT_VENDOR = "claude"
#: `harness.DEFAULT_VALIDATION_CONTRACT`, not imported on the status path
DEFAULT_VALIDATION_CONTRACT = "outer_owns_review"
#: The client's cap counts these (design 2.4); `ready_for_main` runs nothing
LIVE = ("starting", "running", "paused", "finishing")
OPEN_QUESTIONS = ("open", "claimed")


def _json(value: str | None) -> Any:
    return None if value is None else json.loads(value)


def vendor_of(row: sqlite3.Row) -> str:
    """The row's vendor; `claude` for a store from before schema 2 (the UI reads a store
    read-only, without migrating it)"""
    return row["vendor"] if "vendor" in row.keys() else DEFAULT_VENDOR


def role_subclusters_of(row: sqlite3.Row) -> dict[str, bool]:
    """The order's per-role subcluster overrides; `{}` when NULL or before schema 4"""
    if "role_subclusters" not in row.keys():
        return {}
    raw = row["role_subclusters"]
    return json.loads(raw) if raw else {}


def validation_contract_of(row: sqlite3.Row) -> str:
    """The order's validation contract; `outer_owns_review` when NULL or before schema 4"""
    if "validation_contract" not in row.keys():
        return DEFAULT_VALIDATION_CONTRACT
    return row["validation_contract"] or DEFAULT_VALIDATION_CONTRACT


def has_table(conn: sqlite3.Connection, name: str) -> bool:
    """Whether `name` exists in `sqlite_master` (read-only fallback on older schemas)"""
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone() is not None


def experiment_id_of(row: sqlite3.Row) -> str | None:
    """The order's experiment id; None when NULL or before schema 5"""
    if "experiment_id" not in row.keys():
        return None
    return row["experiment_id"] or None


def base_sha_of(row: sqlite3.Row) -> str | None:
    """The order's pinned base commit SHA; None when NULL or before schema 5"""
    if "base_sha" not in row.keys():
        return None
    return row["base_sha"] or None


def _session(row: sqlite3.Row, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"session_id": row["session_id"], "role": row["role"], "state": row["state"],
            "vendor": vendor_of(row),
            "start_context": row["start_context"], "last_wake_calls": row["last_wake_calls"],
            "last_wake_reads": row["last_wake_reads"], "usage": _json(row["usage"]),
            **(extra or {})}


def _session_activity(cluster_home: Path, cluster_id: str,
                      row: sqlite3.Row) -> dict[str, Any] | None:
    """Non-secret live holder phase metadata for a live `agy` session, else None"""
    if row["state"] not in qs.LIVE_SESSION or vendor_of(row) != "agy":
        return None
    from .vendors import agy

    return agy.session_activity(cluster_home, cluster_id, row["session_id"])


def _cluster(conn: sqlite3.Connection, o: sqlite3.Row,
             held_why: dict[str, dict[str, Any]] | None = None,
             stall_s: float | None = None, now: float | None = None,
             lead: tuple[dict[str, Any], prices.Table] | None = None, *,
             cluster_home: Path | None = None,
             include_local_tests: bool = False) -> dict[str, Any]:
    oid = o["order_id"]
    root = home.cluster_home() if cluster_home is None else cluster_home
    sessions = conn.execute("SELECT * FROM sessions WHERE order_id = ? ORDER BY created_at",
                            (oid,)).fetchall()
    client, table = lead or (leadview.client_state(), prices.load())
    tel = telemetry.order_telemetry(conn, o, table)
    by_task: dict[str | None, list[dict[str, Any]]] = {}
    for s in sessions:
        extra = dict(tel["sessions"].get(s["session_id"]) or {})
        act = _session_activity(root, o["cluster_id"], s)
        if act is not None:
            extra["activity"] = act
        by_task.setdefault(s["task_id"], []).append(_session(s, extra))
    tasks = [{"task_id": t["task_id"], "kind": t["kind"], "state": t["state"], "pr": t["pr"],
              "sessions": by_task.get(t["task_id"], [])}
             for t in conn.execute("SELECT * FROM tasks WHERE order_id = ? ORDER BY created_at,"
                                   " rowid", (oid,))]
    questions = [{"question_id": q["question_id"], "asker_session_id": q["asker_session_id"],
                  "owner": q["owner"], "level": q["level"], "state": q["state"],
                  "text": q["text"], "deadline": q["deadline"]}
                 for q in conn.execute(
                     "SELECT * FROM questions WHERE order_id = ? AND state IN (?, ?)"
                     " ORDER BY created_at, rowid", (oid, *OPEN_QUESTIONS))]
    # additive: who sent each open question up, and the order's answered questions
    sent_up = qmod.escalations(conn, oid)
    for item in questions:
        item["escalated_by"] = sent_up.get(item["question_id"], [])
    answered = qmod.answers(conn, oid, sent_up=sent_up)
    prs = [{"number": p["number"], "task_id": p["task_id"], "base": p["base"],
            "head_sha": p["head_sha"], "ci_state": p["ci_state"],
            "review_state": p["review_state"], "state": p["state"],
            **tel["prs"][p["number"]]}
           for p in conn.execute("SELECT * FROM prs WHERE order_id = ? ORDER BY number", (oid,))]
    out = {"order_id": oid, "cluster_id": o["cluster_id"], "title": o["title"],
           "state": o["state"], "reason": o["reason"], "main_pr": o["main_pr"],
           "vendor": vendor_of(o),
           "role_subclusters": role_subclusters_of(o),
           "validation_contract": validation_contract_of(o),
           "sessions": by_task.get(None, []), "tasks": tasks, "questions": questions,
           "prs": prs, "rounds": tel["rounds"], "totals": tel["totals"], "answers": answered}
    # additive: the client-side project lead's usage for this order (null: not measured) and
    # the order total including it (`usage_total` keeps its meaning)
    block = leadview.order_block(client, oid, table)
    out["client_lead"] = block
    leadview.extend_totals(out["totals"], block)
    # additive: experiment membership and pinned base SHA when set (v4-safe)
    exp_id = experiment_id_of(o)
    if exp_id is not None:
        out["experiment_id"] = exp_id
    base_sha = base_sha_of(o)
    if base_sha is not None:
        out["base_sha"] = base_sha
    # additive: only on a paused order (held in place or `paused`) and on a held one
    paused = whyheld.pause(conn, o)
    if paused is not None:
        out["pause"] = paused
    # additive: only on an order whose lead start was refused for good (`refusals`): failed
    # (`start_refused`) or paused with a final reason; `cluster resume` refuses it
    refused = refusals.view(conn, o)
    if refused is not None:
        out["refused"] = refused
    # additive: only while a session verb the harness permission check refused has not been
    # applied since (`denials`)
    denied = denials.view(conn, o)
    if denied:
        out["denied_calls"] = denied
    if o["state"] == "held" and held_why and oid in held_why:
        out["held_why"] = held_why[oid]
    # additive: only on an order held at `finishing` by edges to other orders
    waiting = graph.order_wait(conn, o)
    if waiting is not None:
        out["waiting"] = waiting
    # additive: only on a live order with no progress for `stall_minutes` (unpaused time)
    if stall_s is not None:
        stall = stalls.order_stall(conn, o, db.now() if now is None else now, stall_s)
        if stall is not None:
            out["stalled"] = {k: stall[k] for k in ("since", "minutes", "waiting_on",
                                                    "detail")}
    # additive (CLI `--order` only, never UI snapshot): whether the order runs its `test_cmd`
    # here (`local_tests`), and the active or last red/timed-out local test run
    if include_local_tests:
        out["local_tests"] = bool(qs.get(conn, qs.key(oid, "local_tests")))
        run = qs.local_test_run(conn, oid, db.now() if now is None else now, cluster_home=root)
        if run is not None:
            out["local_test_run"] = run
    return out


def _edges(conn: sqlite3.Connection, project: str) -> list[dict[str, Any]]:
    """Active edges whose dependent's order has not ended, as the UI's graph shows them
    (`graph.edges(live_only=True)`). An ended order's edges stay in the store as history (a
    declared edge to a dead target stays by design; the edge machine drops only `target_dead`
    and `lead_override`), but they hold nothing and are not shown. Additive: `level` (`task` |
    `order`) and `blocking` (it holds its dependent now: `not Edge.satisfied`, as the UI's)"""
    return [{"edge_id": e.edge_id, "kind": e.kind, "from_type": e.from_type,
             "from": e.from_id, "to_type": e.to_type, "to": e.to_id, "paths": list(e.paths),
             "level": e.level, "blocking": not e.satisfied}
            for e in graph.edges(conn, project, live_only=True)]


def _project(conn: sqlite3.Connection, project: str, order_id: str | None,
             loop: dict[str, Any],
             lead: tuple[dict[str, Any], prices.Table] | None = None, *,
             cluster_home: Path | None = None,
             include_local_tests: bool = False) -> dict[str, Any]:
    marks = ", ".join("?" for _ in LIVE)
    live = conn.execute(f"SELECT COUNT(*) FROM orders WHERE project = ? AND state IN ({marks})",
                        (project, *LIVE)).fetchone()[0]
    held = [r["order_id"] for r in conn.execute(
        "SELECT order_id FROM orders WHERE project = ? AND state = 'held'"
        " ORDER BY created_at, rowid", (project,))]
    if order_id is not None:
        rows = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchall()
    else:
        terminal = sorted(machines.CLUSTER.terminal)
        rows = conn.execute(
            f"SELECT * FROM orders WHERE project = ? AND state NOT IN"
            f" ({', '.join('?' for _ in terminal)}) ORDER BY created_at, rowid",
            (project, *terminal)).fetchall()
    why = whyheld.project_held(conn, project, loop) if held else {}
    lead = lead or (leadview.client_state(), prices.load())
    return {"live_count": live, "held": held,
            "clusters": [_cluster(conn, o, why, stalls.threshold_s(loop), lead=lead,
                                  cluster_home=cluster_home,
                                  include_local_tests=include_local_tests)
                         for o in rows],
            "edges": _edges(conn, project),
            # additive: the client-side lead's usage for the project (attributed to orders,
            # unattributed, total); null when the client has not measured it
            "client_lead": leadview.project_block(lead[0], project, lead[1])}


def status(conn: sqlite3.Connection, project: str | None = None,
           order_id: str | None = None) -> dict[str, Any]:
    """Every project (or one), its live count, held queue, non-terminal clusters and edges;
    `order_id` narrows to that one cluster, terminal or not. One read snapshot."""
    with db.read(conn):
        return _status(conn, project, order_id, include_local_tests=(order_id is not None))


def _scrub_resource_reason(reason: Any, root: Path, config_path: Any) -> Any:
    """Replace host filesystem paths to `resources.toml` or `CLUSTER_HOME` in `reason` so
    neither `status` nor `/api/status` leaks host paths."""
    if not isinstance(reason, str) or not reason:
        return reason
    text = reason
    cfg_candidates: list[str] = []
    if isinstance(config_path, str) and config_path:
        cfg_candidates.append(config_path)
    raw_cfg = str(root / resources.FILE)
    if raw_cfg not in cfg_candidates:
        cfg_candidates.append(raw_cfg)
    for c in cfg_candidates:
        text = text.replace(c, resources.FILE)
    home_candidates: list[str] = []
    for p in (root, root.resolve()):
        s = str(p).rstrip("/")
        if s and s not in home_candidates:
            home_candidates.append(s)
    if isinstance(config_path, str) and config_path:
        parent = str(Path(config_path).parent).rstrip("/")
        if parent and parent not in home_candidates:
            home_candidates.append(parent)
    for h in sorted(home_candidates, key=len, reverse=True):
        text = text.replace(h, "$CLUSTER_HOME")
    return text


def _resources(root: Path) -> dict[str, Any]:
    """Read-only per-home resource status for `status` and the UI: omits `config_path` and
    scrubs host paths from `reason` so neither `status` nor `/api/status` exposes host
    filesystem paths."""
    info = resources.inspect(root)
    out = {k: info[k] for k in ("configured", "status", "enforced", "backend", "slice",
                                "limits", "reason")}
    out["reason"] = _scrub_resource_reason(out["reason"], root, info.get("config_path"))
    return out


def _status(conn: sqlite3.Connection, project: str | None,
            order_id: str | None, *, cluster_home: Path | None = None,
            include_local_tests: bool = False) -> dict[str, Any]:
    if order_id is not None:
        row = conn.execute("SELECT project FROM orders WHERE order_id = ?",
                           (order_id,)).fetchone()
        if row is None:
            raise VerbError("unknown_order", order_id=order_id)
        if project is not None and project != row["project"]:
            raise VerbError("bad_args", detail="order is not in that project")
        projects = [row["project"]]
    elif project is not None:
        projects = [project]
    else:
        projects = [r[0] for r in conn.execute(
            "SELECT DISTINCT project FROM orders ORDER BY project")]
    as_of = conn.execute("SELECT value FROM meta WHERE key = 'as_of'").fetchone()
    loop = whyheld.client_loop()
    lead = (leadview.client_state(), prices.load())
    root = home.cluster_home() if cluster_home is None else cluster_home
    return {"ok": True, "contract": CONTRACT,
            "as_of": None if as_of is None else float(as_of[0]),
            "resources": _resources(root),
            "projects": {p: _project(conn, p, order_id, loop, lead, cluster_home=cluster_home,
                                     include_local_tests=include_local_tests)
                         for p in projects}}

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
