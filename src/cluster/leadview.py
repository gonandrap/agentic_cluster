# cluster hook protocol 1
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

Additive: `order_block`'s `subagents` (`{usage, by_model, estimated_usd}`: the lead's subagents
on the order, the same part as `subagent_usage`, as their own line), `project_block`'s
`subagents` (`{attributed, unattributed, estimated_usd}`) and `scope: "all_time"`, `reconcile`
(`report --orders`: the buckets against `lead_usage.read`, the client's count of every distinct
call read), and `project_parts` (`report --orders`' project totals: the buckets split into the
listed orders' part and the project-level leftovers), and `lost_data` / `lost_gaps` (what the
client lost, each with the period it could cover, and the gaps it puts on one order: only those
it could concern).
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
            "subagents": {"usage": usage_of(sub), "by_model": shown(sub),
                          "estimated_usd": prices.estimate(sub, table)},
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
    sub_att = _merge(o.get("subagent_by_model") for o in (lu.get("orders") or {}).values()
                     if o.get("project") == project)
    sub_un = _merge([un.get("subagent_by_model")])
    return {"attributed": usage_of(attributed), "unattributed": usage_of(unattributed),
            "total": usage_of(whole), "estimated_usd": usd,
            # the lead's subagents (cold reviewers of a final PR and the like), a part of the
            # two above: on its orders (each order's `client_lead.subagents`) and on none
            "subagents": {"attributed": usage_of(sub_att), "unattributed": usage_of(sub_un),
                          "estimated_usd": {"attributed": prices.estimate(sub_att, table),
                                            "unattributed": prices.estimate(sub_un, table)}},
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
            "read_at": lu.get("read_at"),
            # the client's buckets are not dated: every figure above covers all time
            "scope": "all_time"}


#: Seconds the window an order can be concerned by is widened on both sides: the client's and
#: the store's clocks need not agree
SKEW_S = 300.0
#: The tail after an order's end in which lead turns may still name it, when the client did not
#: record its own settle time (`thin_client.leadcost.DEFAULT_SETTLE_S`, not imported)
DEFAULT_TAIL_S = 600.0


def lost_data(state: dict[str, Any], project: str) -> dict[str, Any] | None:
    """What the client lost of `project`'s lead transcripts, each with the period it could
    cover (`from` null: unknown start): `transcripts` (files gone with data possibly never
    counted, `{session_id, from, until}`; one seen read to its end and quiet for a day before
    it went lost nothing and is not here; one marked missing before the client kept that, up
    to `read_at`), `skipped` (over-long lines: `{session_id, from, until, lines}`),
    `subagents` (lead subagent files gone with data possibly never counted, `{session_id,
    orders, from, until}`, `orders` those of the turn that spawned it, null when not known),
    `subagent_skipped` (`{session_id, orders, lines}`), `uncounted` (calls past the id bound:
    `{named, unknown_until}`), and `tail_s` (the client's settle time: how long after an
    order's end lead turns are taken to still name it). Null when not measured"""
    lu = _measured(state)
    if lu is None:
        return None
    read_at = lu.get("read_at")
    gone: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    subs: list[dict[str, Any]] = []
    sub_skipped: list[dict[str, Any]] = []
    for t in (lu.get("transcripts") or {}).values():
        if project not in (t.get("leads") or []):
            continue
        sid = t.get("session_id")
        if t.get("missing") and "gone_at" not in t:  # marked before the client kept when
            gone.append({"session_id": sid, "from": None, "until": read_at})
        for x in t.get("lost_periods") or []:
            gone.append({"session_id": sid, "from": x.get("from"), "until": x.get("until")})
        spans = t.get("skipped_spans")
        if spans is None and t.get("skipped_lines"):
            spans = [[None, read_at, int(t["skipped_lines"])]]
        for a, b, n in spans or []:
            skipped.append({"session_id": sid, "from": a, "until": b, "lines": n})
        for cur in (t.get("subagents") or {}).values():
            for x in cur.get("lost_periods") or []:
                subs.append({"session_id": sid, "orders": x.get("orders"),
                             "from": x.get("from"), "until": x.get("until")})
            if cur.get("skipped_lines"):
                sub_skipped.append({"session_id": sid, "orders": cur.get("orders"),
                                    "lines": int(cur["skipped_lines"])})
    rec = (lu.get("uncounted") or {}).get(project) or {}
    unknown = None
    if rec.get("by_model"):
        if "named" not in rec:
            unknown = rec.get("last") or read_at
        else:
            ends = [x for x in (rec.get("named_unknown_until"),
                                rec.get("named_overflow_until")) if x is not None]
            unknown = max(ends) if ends else None
    tail = lu.get("settle_s")
    return {"transcripts": gone, "skipped": skipped, "subagents": subs,
            "subagent_skipped": sub_skipped,
            "uncounted": {"named": sorted(rec.get("named") or []) if rec.get("by_model")
                          else [], "unknown_until": unknown},
            "tail_s": DEFAULT_TAIL_S if tail is None else float(tail)}


def order_last(state: dict[str, Any], order_id: str) -> float | None:
    """When the client last counted a lead call naming the order (null: never)"""
    lu = _measured(state)
    rec = ((lu or {}).get("orders") or {}).get(order_id) or {}
    return None if rec.get("last") is None else float(rec["last"])


def _overlaps(start: float | None, until: float | None, lo: float, hi: float) -> bool:
    return (start is None or float(start) <= hi) and (until is None or float(until) >= lo)


def lost_gaps(lost: dict[str, Any] | None, order_id: str, lo: float, hi: float) -> list[str]:
    """The gaps `lost` (`lost_data`) puts on an order whose life is `lo`..`hi` (its push to
    its end or the lead's last counted call naming it): only what could concern it. A period
    counts when it overlaps the order's life, widened by `SKEW_S` before and by the tail
    (`tail_s`) plus `SKEW_S` after; a subagent file whose spawning turn is known concerns
    exactly that turn's orders; calls past the id bound concern the orders their turns
    named. Lead turns naming an order later than the tail are counted when read, but cannot
    be detected when lost"""
    if lost is None:
        return []
    lo, hi = lo - SKEW_S, hi + float(lost.get("tail_s") or 0.0) + SKEW_S

    def concerns(x: dict[str, Any]) -> bool:
        if x.get("orders") is not None:
            return order_id in x["orders"]
        return _overlaps(x.get("from"), x.get("until"), lo, hi)

    out = []
    if any(concerns(x) for x in lost["transcripts"]):
        out.append("lead_transcript_missing")
    if any(concerns(x) for x in lost["subagents"]):
        out.append("lead_subagents_lost")
    if (any(concerns(x) for x in lost["skipped"])
            or any(order_id in (x.get("orders") or []) for x in lost["subagent_skipped"])):
        out.append("skipped_lines")
    u = lost["uncounted"]
    if order_id in u["named"] or (u["unknown_until"] is not None
                                  and float(u["unknown_until"]) >= lo):
        out.append("lead_calls_uncounted")
    return out


#: The client's buckets, as the reconciliation names them
BUCKETS = (("orders", "attributed_to_orders"), ("unattributed", "unattributed"),
           ("other", "other_sessions"), ("ignored", "ignored"), ("uncounted", "uncounted"))


def _records(lu: dict[str, Any], kind: str, project: str | None) -> list[dict[str, Any]]:
    """A bucket's records (`project` None: every project's). `orders` and `other` are keyed
    by order and carry their project; the others are keyed by project"""
    recs = lu.get(kind) or {}
    if kind in ("orders", "other"):
        return [r for r in recs.values() if project is None or r.get("project") == project]
    return [r for p, r in recs.items() if project is None or p == project]


def _exact(bm: dict[str, dict[str, Any]]) -> dict[str, dict[str, int]]:
    """The integer counts that must match exactly (tokens and `api_units`), zero models out"""
    return {m: {k: int(c.get(k) or 0) for k in (*BASE, "api_units")} for m, c in bm.items()
            if any(int(c.get(k) or 0) for k in (*BASE, "api_units"))}


def reconcile(state: dict[str, Any], table: prices.Table, projects: Iterable[str],
              listed: Iterable[str]) -> dict[str, Any] | None:
    """The client lead's side of `report --orders`' reconciliation: per project, every call
    read in exactly one bucket (`attributed_to_orders` + `unattributed` + `other_sessions` +
    `ignored` + `uncounted` = `sum`), the listed orders' part of the first; overall, that sum
    against the independent count of every distinct call read (`read`: `lead_usage.read`,
    counted once per call whatever its bucket; it starts from the buckets' sum on a state
    from before it, `read_since`), `balanced` when the two agree exactly (tokens and calls).
    All time (the client's buckets are not dated). Null when the lead is not measured"""
    lu = _measured(state)
    if lu is None:
        return None
    listed = set(listed)

    def block(project: str | None) -> dict[str, Any]:
        parts = {name: _merge(r.get("by_model") for r in _records(lu, kind, project))
                 for kind, name in BUCKETS}
        whole = _merge(parts.values())
        out: dict[str, Any] = {name: usage_of(bm) for name, bm in parts.items()}
        out["sum"] = usage_of(whole)
        out["estimated_usd"] = {name: prices.estimate(bm, table)
                                for name, bm in (*parts.items(), ("sum", whole))}
        out["_whole"] = whole
        return out

    per: dict[str, Any] = {}
    for p in sorted(set(projects)):
        b = block(p)
        b.pop("_whole")
        mine = _merge(r.get("by_model") for oid, r in (lu.get("orders") or {}).items()
                      if oid in listed and r.get("project") == p)
        b["attributed_to_listed_orders"] = usage_of(mine)
        per[p] = b
    overall = block(None)
    whole = overall.pop("_whole")
    read = (lu.get("read") or {}).get("by_model")
    overall["read"] = None if read is None else usage_of(_merge([read]))
    overall["read_since"] = (lu.get("read") or {}).get("since")
    overall["balanced"] = None if read is None else _exact(whole) == _exact(_merge([read]))
    return {"scope": "all_time", "read_at": lu.get("read_at"), "projects": per,
            "overall": overall}


#: The parts of a project's client-lead usage that no listed order's total holds, as
#: `project_parts` names them
LEFTOVERS = ("lead_not_tied_to_an_order", "lead_on_unlisted_orders", "other_sessions",
             "ignored", "uncounted")


def project_parts(state: dict[str, Any], project: str | None, listed: Iterable[str]
                  ) -> dict[str, dict[str, dict[str, Any]]] | None:
    """A project's client-lead buckets (`project` None: every project's) as exact counts per
    model (`api_units`), split by where `report --orders` puts them: `lead_on_listed_orders`
    (inside the listed orders' totals) and the `LEFTOVERS` (project-level: turns naming no
    order, turns naming orders not listed, other sessions' turns, ignored, uncounted). Their
    sum is every call of the project the client read. All time. Null when not measured"""
    lu = _measured(state)
    if lu is None:
        return None
    listed = set(listed)
    orders = [(oid, r) for oid, r in (lu.get("orders") or {}).items()
              if project is None or r.get("project") == project]
    return {
        "lead_on_listed_orders": _merge(r.get("by_model") for oid, r in orders
                                        if oid in listed),
        "lead_not_tied_to_an_order": _merge(r.get("by_model") for r in _records(
            lu, "unattributed", project)),
        "lead_on_unlisted_orders": _merge(r.get("by_model") for oid, r in orders
                                          if oid not in listed),
        "other_sessions": _merge(r.get("by_model") for r in _records(lu, "other", project)),
        "ignored": _merge(r.get("by_model") for r in _records(lu, "ignored", project)),
        "uncounted": _merge(r.get("by_model") for r in _records(lu, "uncounted", project))}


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

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
