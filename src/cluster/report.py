"""`cluster report --order <id>`: one order's review-efficiency telemetry (`telemetry`)

`--json` prints `{ok, contract, order_id, title, state, main_pr, prs, rounds, totals,
sessions, waiting, order_waits, waited_on_orders_s, client_lead, client_lead_project, prices}`
(the last three: the client-side project lead's usage, `leadview`, and the price table behind
every `estimated_usd`): the same per-PR fields and
`rounds`/`totals` that `status --order` carries, and each session's reported usage (cache
hits and misses apart), resumes and resume cache writes. Without it, tables: per PR, per
round, usage by round and role (uncached input, cache reads, cache writes and their 5m/1h
split, output, calls, hit rate), the order's totals, per session. Times are UTC; a dash is a
value the store does not have (never an estimate). Works for any order, finished and
cleaned-up ones included.

Per PR (`HELP`): `review start` is when the first review started (the reviewer's spawn for
that PR, `first_review_started_at`), `1st verdict` its verdict (`first_verdict_at`, the same as
the compatibility field `first_review_at`), `merged` when the merge was recorded; `wait` =
opened -> first review start (`wait_before_review_s`); `review time` = the sum over its
reviews of verdict - that review's start (`review_time_s`); `repair` = the sum over its
failed reviews of verdict -> the next review's start (`repair_time_s`). Rounds and totals sum
the three over their reviewed PRs.

Waiting on other orders is its own number, never folded into the review durations: `waiting`
is the wait under way at `finishing` (as `status`'s, null when none), `order_waits` the ended
ones (`orderwait.history`: `{since, until, waited_s, paused_s, edges, on, reason}`; one that
cleared but whose end the queue has not recorded yet is listed as ended when it cleared), and
`waited_on_orders_s` their sum plus the one under way. Paused time is never waiting.
"""

import sqlite3
from datetime import UTC, datetime
from typing import Any

from . import CONTRACT, db, graph, leadview, orderwait, prices, telemetry
from .errors import VerbError

#: `cluster report --help`: what the times and durations are
HELP = """per PR, times (UTC) and durations (null / '-' when the store lacks a time):
  opened          the PR's delivery (opened_at)
  review start    when its first review started: the reviewer's spawn for it
                  (first_review_started_at; each review's started_at likewise)
  1st verdict     its first verdict (first_verdict_at; first_review_at, kept for
                  compatibility, is the same)
  merged          when its merge was recorded (merged_at); a pass verdict is never later
  wait            opened -> first review start (wait_before_review_s)
  review time     sum over its reviews of verdict_at - started_at (review_time_s)
  repair          sum over its failed reviews of verdict_at -> the next review's
                  started_at (repair_time_s; 0 when no review failed)
per round (the PRs opened in it) and per order: the same three summed over the reviewed PRs,
and the first-pass rate (reviewed PRs whose first verdict was pass)."""


def report(conn: sqlite3.Connection, order_id: str) -> dict[str, Any]:
    with db.read(conn):
        o = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        if o is None:
            raise VerbError("unknown_order", order_id=order_id)
        table = prices.load()
        tel = telemetry.order_telemetry(conn, o, table)
        srows = conn.execute("SELECT session_id, role, task_id, state, usage FROM sessions"
                             " WHERE order_id = ? ORDER BY created_at", (order_id,)).fetchall()
        rows = conn.execute("SELECT number, task_id, base, state, ci_state, review_state FROM"
                            " prs WHERE order_id = ? ORDER BY number", (order_id,)).fetchall()
        now = db.now()
        waiting = graph.order_wait(conn, o, now)
        ended = orderwait.history(conn, order_id)
        seen = orderwait.current(conn, order_id)
        if waiting is None and seen is not None:
            # cleared, its end not yet recorded (the queue's next tick, or after a pause):
            # counted as ended at the time it cleared, so the total never leaves it out
            ended.append(orderwait.settle(conn, order_id, seen, now,
                                          "cleared (recorded at the queue's next tick)"))
    prs = [{"number": p["number"], "task_id": p["task_id"], "base": p["base"],
            "state": p["state"], "ci_state": p["ci_state"], "review_state": p["review_state"],
            "main": p["number"] == o["main_pr"], **tel["prs"][p["number"]]} for p in rows]
    client = leadview.client_state()
    lead = leadview.order_block(client, order_id, table)
    leadview.extend_totals(tel["totals"], lead)
    waited = sum(float(w.get("waited_s") or 0.0) for w in ended)
    if waiting is not None:
        waited += float(waiting["waited_s"])
    return {"ok": True, "contract": CONTRACT, "order_id": order_id, "title": o["title"],
            "state": o["state"], "main_pr": o["main_pr"], "prs": prs, "rounds": tel["rounds"],
            "totals": tel["totals"], "waiting": waiting, "order_waits": ended,
            "waited_on_orders_s": round(waited, 1),
            "client_lead": lead,
            "client_lead_project": leadview.project_block(client, o["project"], table),
            "prices": table.describe(),
            "sessions": [{"session_id": s["session_id"], "role": s["role"],
                          "task_id": s["task_id"], "state": s["state"],
                          "usage": telemetry.session_usage(s["usage"]),
                          **tel["sessions"][s["session_id"]]} for s in srows]}


# -- the human-readable form


def _usd(v: float | None) -> str:
    return "-" if v is None else f"${v:,.2f}"


def _lead_lines(r: dict[str, Any]) -> list[str]:
    """The order's client-lead line, its totals with it, and the project's footer"""
    lead, proj, t = r.get("client_lead"), r.get("client_lead_project"), r["totals"]
    if lead is None:
        return ["  client lead: not measured (the client loop has not read a lead transcript)"]
    u = lead["usage"]
    lines = [f"  client lead: {_n(u['api_calls'])} calls, input {_k(u['input'])}, cache read"
             f" {_k(u['cache_read'])}, cache write {_k(u['cache_write'])}, output"
             f" {_k(u['output'])}, hit {_pct(u['cache_hit_rate'])}; subagents"
             f" {_n(lead['subagent_usage']['api_calls'])} calls;"
             f" {len(lead['sessions'])} session(s); ~{_usd(lead['estimated_usd'])}",
             f"  order total with client lead: {_n(t['usage_total_with_client']['api_calls'])}"
             f" calls, ~{_usd(t.get('estimated_usd_total_with_client'))} (cluster alone"
             f" ~{_usd(t.get('estimated_usd_total'))}; list prices, an estimate)"]
    if proj is not None:
        a, un = proj["attributed"], proj["unattributed"]
        lines.append(f"  project lead (all orders): attributed {_n(a['api_calls'])} calls"
                     f" ~{_usd(proj['estimated_usd']['attributed'])}, unattributed"
                     f" {_n(un['api_calls'])} calls ~{_usd(proj['estimated_usd']['unattributed'])}"
                     f", total {_n(proj['total']['api_calls'])} calls"
                     f" ~{_usd(proj['estimated_usd']['total'])}"
                     + (f"; {proj['skipped_lines']} line(s) skipped (too long)"
                        if proj.get("skipped_lines") else "")
                     + "".join(
                         f"; {label} {_n(proj[key]['api_calls'])} calls"
                         for key, label in (
                             ("ignored", "other sessions naming no order (ignored)"),
                             ("uncounted", "not counted (id store full)"))
                         if (proj.get(key) or {}).get("api_calls")))
    po = proj.get("other_sessions") if proj is not None else None
    if po is not None:
        lines.append(f"  other sessions (all orders, not the project lead): "
                     f"{_n(po['usage']['api_calls'])} calls ~{_usd(po['estimated_usd'])}")
    other = lead.get("other_sessions")
    if other is not None:
        lines.append(f"  other sessions naming this order (not the project lead; not in the"
                     f" total): {_n(other['usage']['api_calls'])} calls"
                     f" ~{_usd(other['estimated_usd'])}, {len(other['sessions'])} session(s)")
    return lines


def _t(ts: float | None) -> str:
    if ts is None:
        return "-"
    return datetime.fromtimestamp(ts, UTC).strftime("%m-%d %H:%M")


def _n(v: Any) -> str:
    return "-" if v is None else str(v)


def _dur(seconds: float | None) -> str:
    if seconds is None:
        return "-"
    m = int(seconds // 60)
    if m == 0:
        return f"{int(seconds)}s"
    return f"{m // 60}h{m % 60:02d}" if m >= 60 else f"{m}m"


def _k(n: int | None) -> str:
    if n is None:
        return "-"
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    return f"{n / 1000:.0f}k" if n >= 1000 else str(n)


def _pct(r: float | None) -> str:
    return "-" if r is None else f"{r * 100:.0f}%"


USAGE_HEAD = ["calls", "input", "cache read", "cache write", "write 5m", "write 1h", "output",
              "hit"]


def _usage_cells(u: dict[str, Any] | None) -> list[str]:
    """One usage, its counts kept apart: uncached input, cache hits, cache writes (and their
    lifetime split), output, calls, hit rate"""
    if u is None:
        return ["-"] * len(USAGE_HEAD)
    return [str(u["api_calls"]), _k(u["input"]), _k(u["cache_read"]), _k(u["cache_write"]),
            _k(u["cache_write_5m"]), _k(u["cache_write_1h"]), _k(u["output"]),
            _pct(u["cache_hit_rate"])]


#: The review durations' columns (`telemetry.DURATIONS`) and what they mean
DUR_HEAD = ["wait", "review time", "repair"]
DUR_NOTE = ("  wait: opened -> first review started; review time: sum over its reviews of"
            " verdict - review start; repair: sum over its failed reviews of verdict -> next"
            " review start")


def _dur_cells(x: dict[str, Any]) -> list[str]:
    return [_dur(x["wait_before_review_s"]), _dur(x["review_time_s"]),
            _dur(x["repair_time_s"])]


def _rate(r: float | None, passed: int, reviewed: int) -> str:
    return "-" if r is None else f"{passed}/{reviewed} {round(r * 100)}%"


def _table(head: list[str], rows: list[list[str]]) -> list[str]:
    widths = [max(len(head[i]), *(len(r[i]) for r in rows)) if rows else len(head[i])
              for i in range(len(head))]
    fmt = "  ".join(f"{{:<{w}}}" for w in widths)
    return [fmt.format(*head).rstrip()] + [fmt.format(*r).rstrip() for r in rows]


def _verdicts(reviews: list[dict[str, Any]]) -> str:
    if not reviews:
        return "-"
    return " ".join(f"{r['verdict']}({_n(r['findings'])})" for r in reviews)


def _review_usage(reviews: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The PR's reviewers' usage summed; null when any review's usage is unknown"""
    if not reviews or any(r["reviewer_usage"] is None for r in reviews):
        return None
    return telemetry.total(r["reviewer_usage"] for r in reviews)


def _by_role(d: dict[str, Any], fmt: Any = str) -> str:
    return " ".join(f"{role}={fmt(v)}" for role, v in sorted(d.items())) or "-"


def render(r: dict[str, Any]) -> str:
    out = [f"order {r['order_id']} ({r['state']}): {r['title']}", ""]
    pr_rows = []
    for p in r["prs"]:
        reviews = p["reviews"]
        pr_rows.append([
            f"#{p['number']}" + (" main" if p["main"] else ""), _n(p["task_id"]), p["state"],
            _t(p["opened_at"]), str(p["review_rounds"]), _verdicts(reviews),
            str(p["ci_red_repairs"]), _t(p["first_review_started_at"]),
            _t(p["first_verdict_at"]), _t(p["merged_at"]),
            *_dur_cells(p), *_usage_cells(_review_usage(reviews))])
    out += ["PRs (verdicts: verdict(findings), oldest first; review start: the first review's"
            " reviewer spawn; usage: its reviewers')"]
    out += _table(["pr", "task", "state", "opened", "reviews", "verdicts", "ci_red",
                   "review start", "1st verdict", "merged", *DUR_HEAD, *USAGE_HEAD], pr_rows)
    out.append(DUR_NOTE)
    round_rows = [[str(x["round"]), x["kind"], _t(x["started_at"]), _t(x["ready_at"]),
                   _by_role(x["sessions"]), str(len(x["prs"])), str(x["review_rounds"]),
                   _rate(x["first_pass_rate"], x["first_pass_prs"], x["reviewed_prs"]),
                   *_dur_cells(x)]
                  for x in r["rounds"]]
    out += ["", "Rounds (times: summed over the round's reviewed PRs)"]
    out += _table(["round", "kind", "started", "ready", "sessions", "prs", "reviews",
                   "first pass", *DUR_HEAD], round_rows)
    t = r["totals"]
    usage_rows = []
    for x in r["rounds"]:
        for role, u in sorted(x["usage"].items()):
            usage_rows.append([str(x["round"]), role, *_usage_cells(u)])
        usage_rows.append([str(x["round"]), "all", *_usage_cells(x["usage_total"])])
    for role, u in sorted(t["usage"].items()):
        usage_rows.append(["order", role, *_usage_cells(u)])
    usage_rows.append(["order", "all", *_usage_cells(t["usage_total"])])
    out += ["", "Usage by round and role (input: uncached; hit: cache read / (read + write +"
            " input))"]
    out += _table(["round", "role", *USAGE_HEAD], usage_rows)
    out += ["", f"Totals: {t['rounds']} rounds, {t['prs']} PRs, {t['review_rounds']} reviews,"
            f" first pass {_rate(t['first_pass_rate'], t['first_pass_prs'], t['reviewed_prs'])},"
            f" {t['ci_red_repairs']} CI-red repairs"
            + (f", {t['redrives']} review re-drives" if t.get("redrives") else ""),
            f"  wait {_dur(t['wait_before_review_s'])}, review time"
            f" {_dur(t['review_time_s'])}, repair {_dur(t['repair_time_s'])}"
            " (summed over the reviewed PRs)",
            f"  sessions: {_by_role(t['sessions'])}",
            f"  waited on other orders: {_dur(r['waited_on_orders_s'])}"
            f" ({len(r['order_waits'])} ended wait{'' if len(r['order_waits']) == 1 else 's'}"
            + ("; one under way" if r["waiting"] else "") + ")"]
    if r["waiting"]:
        out.append(f"  waiting now (since {_t(r['waiting']['since'])}):"
                   f" {r['waiting']['detail']}")
        out += [f"    edge {e['edge_id']} {e['kind']} {e['from']} -> {e['to']}"
                f" (order {e['to_order']})" + (f": {', '.join(e['paths'])}" if e["paths"] else "")
                for e in r["waiting"]["edges"]]
    if t["sessions_without_usage"]:
        out.append(f"  sessions with no usage counted: {_by_role(t['sessions_without_usage'])}")
    out += _lead_lines(r)
    sess = [[s["session_id"], s["role"], str(s["resumes"]),
             "-" if s["resume_cache_writes"] is None
             else " ".join(_k(n) for n in s["resume_cache_writes"]) or "none",
             *_usage_cells(s["usage"])] for s in r["sessions"]]
    out += ["", "Sessions (resume writes: cache write of the first call after each resume)"]
    out += _table(["session", "role", "resumes", "resume writes", *USAGE_HEAD], sess)
    return "\n".join(out)
