"""The client-side project lead's usage, as `status` and `report` show it (design 2.5)

The thin client's loop reads the project lead's transcripts into its own `client/state.json`
(`thin_client.leadcost`); this module only reads that file, never writes it, and the
supervisor never calls it. Absent or unreadable state: every block is null ("not measured").

`order_block(state, order_id)`: the order's `client_lead` block, `{usage, subagent_usage,
by_model, sessions, estimated_usd, unpriced_models, other_sessions, read_at}`: `usage` a
reported usage (the cluster's fields; `api_calls` may be fractional: a call split between n
orders counts 1/n, kept exactly and rounded here for display), `subagent_usage` the part of it
the lead's subagents spent (a final-PR reviewer pass), `sessions` the sessions seen for the
order (`lead`: whether it is the project's lead), `other_sessions` the turns naming the order
in sighted sessions that are not the project's lead (null when none): `{usage, estimated_usd,
sessions}`, never in `usage` nor the order total with the client.

`project_block(state, project)`: `{attributed, unattributed, total, estimated_usd: {attributed,
unattributed, total}, sessions, missing_transcripts, skipped_lines, other_sessions, ignored,
uncounted, read_at}`, where attributed + unattributed = total = every counted call of the
project's lead transcripts, exactly, field by field. `ignored` (turns naming no order in
sighted sessions that are not a lead) and `uncounted` (calls past the client's bound on counted
ids) are reported usages too: summed over the projects, attributed + unattributed +
other_sessions + ignored + uncounted = every distinct call the client read.
"""

import json
from collections.abc import Iterable
from typing import Any

from . import home, prices

BASE = ("input", "output", "cache_read", "cache_write")
#: As `thin_client.leadcost` keeps them (not imported: the thin client imports this side)
API_UNIT = 720720
KEYS = ("input", "output", "cache_read", "cache_write", "cache_write_5m", "cache_write_1h",
        "cache_write_unsplit")


def client_state() -> dict[str, Any]:
    """The thin client's `client/state.json`, read-only; {} when absent or unreadable"""
    try:
        raw = json.loads((home.cluster_home() / "client" / "state.json").read_text("utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _merge(models: Iterable[dict[str, Any] | None]) -> dict[str, dict[str, Any]]:
    """Counts per model summed; `api_units` exact (integers)"""
    out: dict[str, dict[str, Any]] = {}
    for bm in models:
        for model, c in (bm or {}).items():
            acc = out.setdefault(model, {**dict.fromkeys(KEYS, 0), "api_units": 0})
            for k in (*KEYS, "api_units"):
                acc[k] = int(acc[k]) + int(c.get(k) or 0)
    return out


def _calls(units: int) -> int | float:
    calls = round(units / API_UNIT, 4)
    return int(calls) if calls == int(calls) else calls


def shown(by_model: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Counts per model as reported: `api_calls` instead of the exact `api_units`"""
    return {m: {**{k: c[k] for k in KEYS}, "api_calls": _calls(int(c["api_units"]))}
            for m, c in by_model.items()}


def usage_of(by_model: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """A reported usage (telemetry's fields) of counts per model; the 5m/1h split null when a
    cache write was counted without it"""
    u: dict[str, Any] = {k: sum(int(c.get(k) or 0) for c in by_model.values()) for k in BASE}
    unsplit = sum(int(c.get("cache_write_unsplit") or 0) for c in by_model.values())
    for k in ("cache_write_5m", "cache_write_1h"):
        u[k] = None if unsplit else sum(int(c.get(k) or 0) for c in by_model.values())
    u["api_calls"] = _calls(sum(int(c.get("api_units") or 0) for c in by_model.values()))
    den = u["cache_read"] + u["cache_write"] + u["input"]
    u["cache_hit_rate"] = None if den == 0 else round(u["cache_read"] / den, 4)
    return u


def _measured(state: dict[str, Any]) -> dict[str, Any] | None:
    lu = state.get("lead_usage")
    return lu if isinstance(lu, dict) and lu.get("read_at") is not None else None


def _leads(lu: dict[str, Any], project: str | None) -> set[str]:
    return {t.get("session_id") for t in (lu.get("transcripts") or {}).values()
            if project in (t.get("leads") or [])}


def _sessions(state: dict[str, Any], lu: dict[str, Any], order_id: str, project: str | None,
              attributed: list[str]) -> list[dict[str, Any]]:
    seen = (((state.get("lead_calls") or {}).get("orders") or {}).get(order_id) or {}).get(
        "sessions") or {}
    leads = _leads(lu, project)
    out = [{"session_id": sid, "name": s.get("name"), "first": s.get("first"),
            "last": s.get("last"), "calls": s.get("calls"), "lead": sid in leads}
           for sid, s in seen.items()]
    out += [{"session_id": sid, "name": None, "first": None, "last": None, "calls": 0,
             "lead": sid in leads} for sid in attributed if sid not in seen]
    return sorted(out, key=lambda s: (s["first"] is None, s["first"] or 0, s["session_id"]))


def _other(recs: list[dict[str, Any]], table: prices.Table) -> dict[str, Any] | None:
    if not recs:
        return None
    bm = _merge(r.get("by_model") for r in recs)
    return {"usage": usage_of(bm), "estimated_usd": prices.estimate(bm, table),
            "sessions": sorted({s for r in recs for s in r.get("sessions") or []})}


def order_block(state: dict[str, Any], order_id: str,
                table: prices.Table) -> dict[str, Any] | None:
    lu = _measured(state)
    if lu is None:
        return None
    rec = (lu.get("orders") or {}).get(order_id) or {}
    other = (lu.get("other") or {}).get(order_id)
    project = rec.get("project") or (other or {}).get("project") or (
        (state.get("orders") or {}).get(order_id) or {}).get("project")
    bm = _merge([rec.get("by_model")])
    sub = _merge([rec.get("subagent_by_model")])
    return {"usage": usage_of(bm), "subagent_usage": usage_of(sub), "by_model": shown(bm),
            "sessions": _sessions(state, lu, order_id, project,
                                  list(rec.get("sessions") or [])),
            "estimated_usd": prices.estimate(bm, table),
            "unpriced_models": prices.unpriced(bm, table),
            "other_sessions": _other([other] if other else [], table),
            "read_at": lu.get("read_at")}


def project_block(state: dict[str, Any], project: str,
                  table: prices.Table) -> dict[str, Any] | None:
    lu = _measured(state)
    if lu is None:
        return None
    attributed = _merge(o.get("by_model") for o in (lu.get("orders") or {}).values()
                        if o.get("project") == project)
    un = (lu.get("unattributed") or {}).get(project) or {}
    unattributed = _merge([un.get("by_model")])
    whole = _merge([attributed, unattributed])
    mine = [t for t in (lu.get("transcripts") or {}).values()
            if project in (t.get("leads") or [])]
    usd = {k: prices.estimate(v, table) for k, v in (
        ("attributed", attributed), ("unattributed", unattributed), ("total", whole))}
    return {"attributed": usage_of(attributed), "unattributed": usage_of(unattributed),
            "total": usage_of(whole), "estimated_usd": usd,
            "sessions": sorted({t.get("session_id") for t in mine if t.get("session_id")}),
            "missing_transcripts": sorted(t.get("session_id") for t in mine
                                          if t.get("missing")),
            "skipped_lines": sum(int(t.get("skipped_lines") or 0) for t in mine),
            "ignored": usage_of(_merge([((lu.get("ignored") or {}).get(project) or {}).get(
                "by_model")])),
            "uncounted": usage_of(_merge([((lu.get("uncounted") or {}).get(project) or {}).get(
                "by_model")])),
            "unpriced_models": prices.unpriced(whole, table),
            "other_sessions": _other([o for o in (lu.get("other") or {}).values()
                                      if o.get("project") == project], table),
            "read_at": lu.get("read_at")}


def add_usage(a: dict[str, Any], b: dict[str, Any] | None) -> dict[str, Any]:
    """A reported usage plus another (the order total with the client lead)"""
    if b is None:
        return dict(a)
    out: dict[str, Any] = {k: int(a.get(k) or 0) + int(b.get(k) or 0) for k in BASE}
    for k in ("cache_write_5m", "cache_write_1h"):
        out[k] = None if a.get(k) is None or b.get(k) is None else a[k] + b[k]
    calls = round(float(a.get("api_calls") or 0) + float(b.get("api_calls") or 0), 4)
    out["api_calls"] = int(calls) if calls == int(calls) else calls
    den = out["cache_read"] + out["cache_write"] + out["input"]
    out["cache_hit_rate"] = None if den == 0 else round(out["cache_read"] / den, 4)
    return out


def extend_totals(totals: dict[str, Any], block: dict[str, Any] | None) -> None:
    """Additive order totals: `usage_total_with_client` (the cluster's `usage_total` plus the
    client lead's usage; equal to `usage_total` when the lead is not measured) and
    `estimated_usd_total_with_client` (null when either part is). Other sessions' turns
    (`other_sessions`) are not in either. Existing fields unchanged"""
    totals["usage_total_with_client"] = add_usage(totals["usage_total"],
                                                  None if block is None else block["usage"])
    totals["estimated_usd_total_with_client"] = (
        None if block is None else prices.add(totals.get("estimated_usd_total"),
                                              block["estimated_usd"]))
