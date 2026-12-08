"""The client-side project lead's usage, as `status` and `report` show it (design 2.5)

The thin client's loop reads the project lead's transcripts into its own `client/state.json`
(`thin_client.leadcost`); this module only reads that file, never writes it, and the
supervisor never calls it. Absent or unreadable state: every block is null ("not measured").

`order_block(state, order_id)`: the order's `client_lead` block, `{usage, subagent_usage,
by_model, sessions, estimated_usd, unpriced_models, read_at}`: `usage` a reported usage (the
cluster's fields; `api_calls` may be fractional: a call split between n orders counts 1/n),
`subagent_usage` the part of it that the lead's subagents spent (a final-PR reviewer pass),
`sessions` the lead sessions seen for the order or whose turns were attributed to it.

`project_block(state, project)`: `{attributed, unattributed, total, estimated_usd: {attributed,
unattributed, total}, sessions, read_at}`, where attributed + unattributed = total = every call
in the lead transcripts seen for the project since the client started reading them.
"""

import json
from collections.abc import Iterable
from typing import Any

from . import home, prices
from .transcript import MODEL_KEYS

BASE = ("input", "output", "cache_read", "cache_write")


def client_state() -> dict[str, Any]:
    """The thin client's `client/state.json`, read-only; {} when absent or unreadable"""
    try:
        raw = json.loads((home.cluster_home() / "client" / "state.json").read_text("utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _merge(models: Iterable[dict[str, Any] | None]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for bm in models:
        for model, c in (bm or {}).items():
            acc = out.setdefault(model, {**dict.fromkeys(MODEL_KEYS, 0), "api_calls": 0.0})
            for k in MODEL_KEYS:
                if k == "api_calls":
                    acc[k] = round(float(acc[k]) + float(c.get(k) or 0), 4)
                else:
                    acc[k] = int(acc[k]) + int(c.get(k) or 0)
    return out


def usage_of(by_model: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """A reported usage (telemetry's fields) of counts per model; the 5m/1h split null when a
    cache write was counted without it"""
    u: dict[str, Any] = {k: sum(int(c.get(k) or 0) for c in by_model.values()) for k in BASE}
    unsplit = sum(int(c.get("cache_write_unsplit") or 0) for c in by_model.values())
    for k in ("cache_write_5m", "cache_write_1h"):
        u[k] = None if unsplit else sum(int(c.get(k) or 0) for c in by_model.values())
    calls = round(sum(float(c.get("api_calls") or 0) for c in by_model.values()), 4)
    u["api_calls"] = int(calls) if calls == int(calls) else calls
    den = u["cache_read"] + u["cache_write"] + u["input"]
    u["cache_hit_rate"] = None if den == 0 else round(u["cache_read"] / den, 4)
    return u


def _measured(state: dict[str, Any]) -> dict[str, Any] | None:
    lu = state.get("lead_usage")
    return lu if isinstance(lu, dict) and lu.get("read_at") is not None else None


def _sessions(state: dict[str, Any], order_id: str, attributed: list[str]
              ) -> list[dict[str, Any]]:
    seen = (((state.get("lead_calls") or {}).get("orders") or {}).get(order_id) or {}).get(
        "sessions") or {}
    out = [{"session_id": sid, "name": s.get("name"), "first": s.get("first"),
            "last": s.get("last"), "calls": s.get("calls")} for sid, s in seen.items()]
    out += [{"session_id": sid, "name": None, "first": None, "last": None, "calls": 0}
            for sid in attributed if sid not in seen]
    return sorted(out, key=lambda s: (s["first"] is None, s["first"] or 0, s["session_id"]))


def order_block(state: dict[str, Any], order_id: str,
                table: prices.Table) -> dict[str, Any] | None:
    lu = _measured(state)
    if lu is None:
        return None
    rec = (lu.get("orders") or {}).get(order_id) or {}
    bm = _merge([rec.get("by_model")])
    sub = _merge([rec.get("subagent_by_model")])
    return {"usage": usage_of(bm), "subagent_usage": usage_of(sub), "by_model": bm,
            "sessions": _sessions(state, order_id, list(rec.get("sessions") or [])),
            "estimated_usd": prices.estimate(bm, table),
            "unpriced_models": prices.unpriced(bm, table), "read_at": lu.get("read_at")}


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
    sessions = sorted({t.get("session_id") for t in (lu.get("transcripts") or {}).values()
                       if project in (t.get("projects") or []) and t.get("session_id")})
    missing = sorted(t.get("session_id") for t in (lu.get("transcripts") or {}).values()
                     if project in (t.get("projects") or []) and t.get("missing"))
    usd = {k: prices.estimate(v, table) for k, v in (
        ("attributed", attributed), ("unattributed", unattributed), ("total", whole))}
    return {"attributed": usage_of(attributed), "unattributed": usage_of(unattributed),
            "total": usage_of(whole), "estimated_usd": usd, "sessions": sessions,
            "missing_transcripts": missing, "unpriced_models": prices.unpriced(whole, table),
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
    `estimated_usd_total_with_client` (null when either part is). Existing fields unchanged"""
    totals["usage_total_with_client"] = add_usage(totals["usage_total"],
                                                  None if block is None else block["usage"])
    totals["estimated_usd_total_with_client"] = (
        None if block is None else prices.add(totals.get("estimated_usd_total"),
                                              block["estimated_usd"]))
