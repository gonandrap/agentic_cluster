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

`cost` (additive) is the order's cost object (`ordercost`: list-price dollars per role with the
sessions' subagents, coverage, gaps, time context); `cluster report --orders` lists it per order
in a date range (`ordercost.listing`, `render_orders`).
"""

import math
import sqlite3
from datetime import UTC, datetime
from typing import Any

from . import (
    CONTRACT,
    db,
    graph,
    leadview,
    ordercost,
    orderwait,
    prices,
    status,
    telemetry,
    vendors,
)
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
  repair          the REVIEW repair: sum over its failed reviews of verdict_at -> the
                  next review's started_at (repair_time_s; 0 when no review failed)
  review net,     review time and review repair with the time the order was paused taken
  repair net      out (review_time_net_s, repair_time_net_s; the paused part:
                  review_time_paused_s, repair_time_paused_s). wait, review time and
                  repair stay gross (paused time included), as they always were
per round (the PRs opened in it) and per order: the same summed over the reviewed PRs, and
the first-pass rate (reviewed PRs whose first verdict was pass).
phases (cost.phases): the order's life, push -> end (now while it runs), each second in one
phase, every figure net of paused time with the paused part apart:
  held            push -> release
  work            running, none of the below
  review          a review under way on any of its PRs (reviewer spawn -> verdict)
  review repair   a failed review -> that PR's next review starting
  CI repair       the PR to the default branch turned red (finishing -> running, ci_red)
                  -> the order back at finishing (the repaired head in CI again) or its end;
                  it wins over a review or review repair at the same time, so a PR's
                  repair net can exceed the order's review repair
  finishing       the PR to the default branch: sync, create, CI on its head
  waiting on orders   held at finishing by other orders
  waiting for merge   ready_for_main, the human merge
  sub-parts (not phases: inside one, never moving a second between phases):
    work.ci_repair_internal_s   work seconds a task PR's CI-red repair was under way
                    (task -> repair, ci_red -> back in_queue with the repaired head, or its
                    end: open); the table's CI repair time adds it to the final PR's
    work/review blocked_s, stalled_s   seconds a worker/integrator (work) or reviewer
                    (review) session was flagged blocked or stalled: its flag -> its
                    stall_cleared (older data: flag events at most 180 s apart, first ->
                    last); a single flag with no clear is counted in episodes_end_unknown,
                    never timed; one whose end a restarted supervisor estimated is in
                    end_estimated_s / episodes_end_estimated, not in blocked or stalled
                    (nor taken from active); the delay before the first flag is not
                    counted; a union over sessions (the per-PR review_blocked_s is a sum
                    per review); active_s = net - blocked - stalled; shown as
                    "active (+ blocked)"; null when no session events are stored
  net phases + paused + unplaced = wall (reconciliation); a phase the store cannot place
  (events from before they existed) is null with a reason, its time unplaced, never 0; a
  move back to running naming no reason is counted (unattributed), its time unplaced.
  The phases read event times never going back; the older fields read them raw, as
  before: on skewed events they can differ, and the report says by how much."""


def report(conn: sqlite3.Connection, order_id: str) -> dict[str, Any]:
    with db.read(conn):
        o = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        if o is None:
            raise VerbError("unknown_order", order_id=order_id)
        table = prices.load()
        now = db.now()
        tel = telemetry.order_telemetry(conn, o, table, now)
        srows = conn.execute("SELECT * FROM sessions WHERE order_id = ? ORDER BY created_at",
                             (order_id,)).fetchall()
        rows = conn.execute("SELECT number, task_id, base, state, ci_state, review_state FROM"
                            " prs WHERE order_id = ? ORDER BY number", (order_id,)).fetchall()
        waiting = graph.order_wait(conn, o, now)
        ended = orderwait.history(conn, order_id)
        seen = orderwait.current(conn, order_id)
        if waiting is None and seen is not None:
            # cleared, its end not yet recorded (the queue's next tick, or after a pause):
            # counted as ended at the time it cleared, so the total never leaves it out
            ended.append(orderwait.settle(conn, order_id, seen, now,
                                          "cleared (recorded at the queue's next tick)"))
        client = leadview.client_state()
        cost = ordercost.order_cost(conn, o, table, client, now)
    prs = [{"number": p["number"], "task_id": p["task_id"], "base": p["base"],
            "state": p["state"], "ci_state": p["ci_state"], "review_state": p["review_state"],
            "main": p["number"] == o["main_pr"], **tel["prs"][p["number"]]} for p in rows]
    lead = leadview.order_block(client, order_id, table)
    leadview.extend_totals(tel["totals"], lead)
    waited = sum(float(w.get("waited_s") or 0.0) for w in ended)
    if waiting is not None:
        waited += float(waiting["waited_s"])
    out: dict[str, Any] = {
        "ok": True, "contract": CONTRACT, "order_id": order_id, "title": o["title"],
        "state": o["state"], "vendor": status.vendor_of(o),
        "role_subclusters": status.role_subclusters_of(o),
        "validation_contract": status.validation_contract_of(o),
        "main_pr": o["main_pr"], "prs": prs,
        "rounds": tel["rounds"],
        "totals": tel["totals"], "waiting": waiting, "order_waits": ended,
        "waited_on_orders_s": round(waited, 1),
        "client_lead": lead,
        "client_lead_project": leadview.project_block(client, o["project"], table),
        "prices": table.describe(), "cost": cost,
        "sessions": [{"session_id": s["session_id"], "role": s["role"],
                      "task_id": s["task_id"], "state": s["state"],
                      "vendor": status.vendor_of(s),
                      "usage": telemetry.session_usage(s["usage"]),
                      "subagents": tel["subagents"].get(s["session_id"]),
                      **tel["sessions"][s["session_id"]]} for s in srows]}
    if cost.get("subagents_folded"):
        out["subagents_folded"] = True
    return out


# -- the human-readable form


def _usd(v: float | None) -> str:
    return "-" if v is None else f"${v:,.2f}"


def _lead_lines(r: dict[str, Any]) -> list[str]:
    """The order's client-lead line, its totals with it, and the project's footer"""
    lead, proj, t = r.get("client_lead"), r.get("client_lead_project"), r["totals"]
    if lead is None:
        return ["  client lead: not measured (the client loop has not read a lead transcript)"]
    u = lead["usage"]
    lines = [f"  client lead: {shown_calls(u['api_calls'])} calls, input {_k(u['input'])},"
             f" cache read {_k(u['cache_read'])}, cache write {_k(u['cache_write'])}, output"
             f" {_k(u['output'])}, hit {_pct(u['cache_hit_rate'])}; subagents"
             f" {shown_calls(lead['subagent_usage']['api_calls'])} calls;"
             f" {len(lead['sessions'])} session(s); ~{_usd(lead['estimated_usd'])}",
             "  order total with client lead:"
             f" {shown_calls(t['usage_total_with_client']['api_calls'])}"
             f" calls, ~{_usd(t.get('estimated_usd_total_with_client'))} (cluster alone"
             f" ~{_usd(t.get('estimated_usd_total'))}; list prices, an estimate)"]
    if proj is not None:
        a, un = proj["attributed"], proj["unattributed"]
        lines.append(f"  project lead (all orders): attributed {shown_calls(a['api_calls'])} calls"
                     f" ~{_usd(proj['estimated_usd']['attributed'])}, unattributed"
                     f" {shown_calls(un['api_calls'])} calls"
                     f" ~{_usd(proj['estimated_usd']['unattributed'])}"
                     f", total {shown_calls(proj['total']['api_calls'])} calls"
                     f" ~{_usd(proj['estimated_usd']['total'])}"
                     + (f"; {proj['skipped_lines']} line(s) skipped (too long)"
                        if proj.get("skipped_lines") else "")
                     + "".join(
                         f"; {label} {shown_calls(proj[key]['api_calls'])} calls"
                         for key, label in (
                             ("ignored", "other sessions naming no order (ignored)"),
                             ("uncounted", "not counted (id store full)"))
                         if (proj.get(key) or {}).get("api_calls")))
    po = proj.get("other_sessions") if proj is not None else None
    if po is not None:
        lines.append(f"  other sessions (all orders, not the project lead): "
                     f"{shown_calls(po['usage']['api_calls'])} calls ~{_usd(po['estimated_usd'])}")
    other = lead.get("other_sessions")
    if other is not None:
        lines.append(f"  other sessions naming this order (not the project lead; not in the"
                     f" total): {shown_calls(other['usage']['api_calls'])} calls"
                     f" ~{_usd(other['estimated_usd'])}, {len(other['sessions'])} session(s)")
    return lines


def _t(ts: float | None) -> str:
    if ts is None:
        return "-"
    return datetime.fromtimestamp(ts, UTC).strftime("%m-%d %H:%M")


def _n(v: Any) -> str:
    return "-" if v is None else str(v)


def shown_calls(v: float | None) -> str:
    """A call count as the text shows it: always whole. A count holding a share of a call (the
    client lead's: a call split between n orders or projects counts 1/n, kept exactly in the
    JSON) is rounded half up and marked `~`; under half a call it reads `<1`"""
    if v is None:
        return "-"
    if v == int(v):
        return str(int(v))
    whole = math.floor(v + 0.5)
    return f"~{whole}" if whole else "<1"


def exact_calls(v: float | None) -> str:
    """A call count on a line that shows an identity (`a + b = sum`): 2 decimals, trailing
    zeros trimmed, so whole counts stay whole (`62.67`, `188`); never `~`"""
    if v is None:
        return "-"
    text = f"{v:.2f}".rstrip("0").rstrip(".")
    return "0" if text == "-0" else text


def _rounded_apart(terms: list[float | None], total: float | None) -> bool:
    """The printed terms (2 decimals) do not add up to the printed sum, by rounding alone
    (`(NOT BALANCED)` is judged on the exact values, apart from this)"""
    if total is None:
        return False
    shown = sum(round(t, 2) for t in terms if t is not None)
    return abs(shown - round(total, 2)) > 0.001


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


def _usage_head(per_call: bool = True) -> list[str]:
    """Column headers for usage tables: `calls` for per-call vendors, `turns` for per-turn"""
    return ["calls" if per_call else "turns", *USAGE_HEAD[1:]]


def _usage_cells(u: dict[str, Any] | None, per_call: bool = True) -> list[str]:
    """One usage, its counts kept apart: uncached input, cache hits, cache writes (and their
    lifetime split), output, calls (or turns when `per_call` is False), hit rate"""
    if u is None:
        return ["-"] * len(USAGE_HEAD)
    return [shown_calls(u["api_calls"]), _k(u["input"]),
            _k(u["cache_read"]), _k(u["cache_write"]),
            _k(u["cache_write_5m"]), _k(u["cache_write_1h"]), _k(u["output"]),
            _pct(u["cache_hit_rate"])]


#: The review durations' columns (`telemetry.DURATIONS`) and what they mean
DUR_HEAD = ["wait", "review time", "repair", "review net", "repair net"]
DUR_NOTE = ("  wait: opened -> first review started; review time: sum over its reviews of"
            " verdict - review start; repair: sum over its failed reviews of verdict -> next"
            " review start (review repair); review net, repair net: the same with paused time"
            " taken out")


def _ci_cell(p: dict[str, Any]) -> str:
    """A PR's CI-red repairs: the count, and their net time when there were any (`*`: one
    still open)"""
    n = p["ci_red_repairs"]
    if not n or p.get("ci_red_repair_time_net_s") is None:
        return str(n)
    return (f"{n} ({_dur(p['ci_red_repair_time_net_s'])}"
            + ("*" if p.get("ci_red_repairs_open") else "") + ")")


def _with_blocked(net: float | None, part: dict[str, Any]) -> str:
    """A net figure as `active (+ blocked, stalled)` when a session was flagged in it"""
    blk, stl = part.get("blocked_s"), part.get("stalled_s")
    if not blk and not stl:
        return _dur(net)
    extra = ", ".join(x for x in (f"{_dur(blk)} blocked" if blk else "",
                                  f"{_dur(stl)} stalled" if stl else "") if x)
    return f"{_dur(part.get('active_s'))} (+ {extra})"


def _dur_cells(x: dict[str, Any]) -> list[str]:
    return [_dur(x["wait_before_review_s"]), _dur(x["review_time_s"]),
            _dur(x["repair_time_s"]), _dur(x.get("review_time_net_s")),
            _dur(x.get("repair_time_net_s"))]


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
    per_call = vendors.per_call_usage(r.get("vendor"))
    usage_head = _usage_head(per_call)
    pr_rows = []
    for p in r["prs"]:
        reviews = p["reviews"]
        pr_rows.append([
            f"#{p['number']}" + (" main" if p["main"] else ""), _n(p["task_id"]), p["state"],
            _t(p["opened_at"]), str(p["review_rounds"]), _verdicts(reviews),
            _ci_cell(p), _t(p["first_review_started_at"]),
            _t(p["first_verdict_at"]), _t(p["merged_at"]),
            *_dur_cells(p), *_usage_cells(_review_usage(reviews), per_call)])
    out += ["PRs (verdicts: verdict(findings), oldest first; review start: the first review's"
            " reviewer spawn; usage: its reviewers')"]
    out += _table(["pr", "task", "state", "opened", "reviews", "verdicts", "ci_red",
                   "review start", "1st verdict", "merged", *DUR_HEAD, *usage_head], pr_rows)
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
            usage_rows.append([str(x["round"]), role, *_usage_cells(u, per_call)])
        usage_rows.append([str(x["round"]), "all", *_usage_cells(x["usage_total"], per_call)])
    for role, u in sorted(t["usage"].items()):
        usage_rows.append(["order", role, *_usage_cells(u, per_call)])
    usage_rows.append(["order", "all", *_usage_cells(t["usage_total"], per_call)])
    out += ["", "Usage by round and role (input: uncached; hit: cache read / (read + write +"
            " input))"]
    out += _table(["round", "role", *usage_head], usage_rows)
    out += ["", f"Totals: {t['rounds']} rounds, {t['prs']} PRs, {t['review_rounds']} reviews,"
            f" first pass {_rate(t['first_pass_rate'], t['first_pass_prs'], t['reviewed_prs'])},"
            f" {t['ci_red_repairs']} CI-red repairs of task PRs"
            + (f" (net {_dur(t['ci_red_repair_time_net_s'])}"
               + (f", {t['ci_red_repairs_open']} open" if t.get("ci_red_repairs_open") else "")
               + ")" if t.get("ci_red_repairs") and "ci_red_repair_time_net_s" in t else "")
            + " (the PR to the default branch's: Phases, CI repair)"
            + (f", {t['redrives']} review re-drives" if t.get("redrives") else ""),
            f"  wait {_dur(t['wait_before_review_s'])}, review time"
            f" {_dur(t['review_time_s'])}, repair {_dur(t['repair_time_s'])}"
            " (summed over the reviewed PRs)",
            f"  net of pauses: review time {_dur(t.get('review_time_net_s'))} (paused"
            f" {_dur(t.get('review_time_paused_s'))}), review repair"
            f" {_dur(t.get('repair_time_net_s'))} (paused"
            f" {_dur(t.get('repair_time_paused_s'))})"
            + (f"; review time active {_dur(t['review_active_s'])} (+"
               f" {_dur(t['review_blocked_s'])} blocked"
               + (f", {_dur(t['review_stalled_s'])} stalled" if t.get("review_stalled_s")
                  else "") + ")"
               if t.get("review_blocked_s") or t.get("review_stalled_s") else ""),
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
             *_usage_cells(s["usage"], vendors.per_call_usage(s["vendor"]))] for s in r["sessions"]]
    out += ["", "Sessions (resume writes: cache write of the first "
            + ("call" if per_call else "turn") + " after each resume)"]
    out += _table(["session", "role", "resumes", "resume writes", *usage_head], sess)
    if r.get("cost") is not None:
        cost = (r["cost"] if not r.get("subagents_folded") or r["cost"].get("subagents_folded")
                else {**r["cost"], "subagents_folded": True})
        out += ["", *_cost_lines(cost, per_call)]
    return "\n".join(out)


# -- the order cost (`ordercost`)

#: `usd_by_role`'s columns
ROLE_COLS = ("lead", "workers", "reviewers", "integrator", "client_lead")


def _role_cell(v: dict[str, Any] | None) -> str:
    if v is None:
        return "-"
    sub = v.get("subagents")
    return _usd(v.get("usd")) + (f" (sub {_usd(sub)})" if sub else "")


def _cost_lines(c: dict[str, Any], per_call: bool = True) -> list[str]:
    """Cost breakdown. `per_call` False (agy, codex): counts are labeled `turns`; non-null USD
    is always shown, while an unpriced total is `n/a`"""
    cov = c["coverage"]
    ls = c["lead_spend"]
    unit = "calls" if per_call else "turns"
    total = ("n/a" if not per_call and c["usd_total"] is None
             else f"~{_usd(c['usd_total'])}")

    def spend(part: dict[str, Any]) -> str:
        if not per_call and (
                c["usd_total"] is None or part.get("usd") is None
                or (part.get("usd_complete") is False and not part.get("usd"))):
            return f"{shown_calls(part['api_calls'])} {unit} (n/a)"
        return f"{shown_calls(part['api_calls'])} {unit} ~{_usd(part['usd'])}"

    unplaced = f"{shown_calls(ls['unplaced']['api_calls'])} {unit}"
    priced = f"{shown_calls(cov['calls_priced'])}/{shown_calls(cov['calls_read'])}"
    return [
        f"Cost (list prices as of {c['prices_as_of']}; an estimate"
        + ("; includes estimated shares" if c["estimated"] else "") + ")",
        f"  total {total}"
        + ("" if c["usd_complete"] else " (INCOMPLETE: a gap below may hide dollars)")
        + "; " + ", ".join(f"{k} {_role_cell(c['usd_by_role'].get(k))}" for k in ROLE_COLS),
        f"  coverage: sessions {cov['sessions_with_usage']}/{cov['sessions']}, {unit} priced"
        f" {priced}"
        + ("; subagents folded into parent" if c.get("subagents_folded") else ""),
        "  gaps: " + (", ".join(c["known_gaps"]) or "none"),
        f"  time: wall {_dur(c['wall_s'])}, held before release"
        f" {_dur(c['held_before_release_s'])}, paused (usage limit)"
        f" {_dur(c['paused_usage_limit_s'])}, paused (other) {_dur(c['paused_other_s'])},"
        f" waiting on orders {_dur(c['waiting_on_orders_s'])}, ready for main"
        f" {_dur(c['ready_for_main_s'])}, working {_dur(c['working_s'])}",
        f"  cluster lead while waiting: {spend(ls['waiting'])}; while working:"
        f" {spend(ls['working'])}; unplaced {unplaced} (estimated)", *_phase_lines(c.get("phases"))]


#: How the report names each phase
PHASE_LABELS = {"held": "held", "work": "work", "review": "review",
                "review_repair": "review repair", "ci_repair": "CI repair",
                "finishing": "finishing", "waiting_on_orders": "waiting on orders",
                "waiting_for_merge": "waiting for merge"}


#: How the report names each sub-part (`phases.SUBPARTS`)
SUBPART_LABELS = {"ci_repair_internal": "CI repair of task PRs", "blocked": "blocked",
                  "stalled": "stalled", "active": "active",
                  "end_estimated": "estimated-end episodes"}


def _phase_lines(ph: dict[str, Any] | None) -> list[str]:
    """The order's phases (net of pauses, the paused part apart) and their reconciliation"""
    if ph is None:
        return []
    rows = []
    for k, label in PHASE_LABELS.items():
        v = ph[k]
        rows.append([label, _with_blocked(v["net_s"], v), _dur(v["paused_s"]),
                     v.get("reason") or ""])
    rows.append(["paused (all)", "", _dur(ph["paused_s"]), ""])
    rc = ph["reconciliation"]
    if rc["unplaced_s"]:
        rows.append(["unplaced", _dur(rc["unplaced_s"]), "", "a phase above is null"])
    out = ["Phases (net of pauses; each second of push -> "
           + ("now" if ph["open"] else "end") + " in one phase)"]
    out += ["  " + ln for ln in _table(["phase", "net", "paused", "null because"], rows)]
    reps = ph["ci_repair_spans"]
    out.append(f"  CI repairs (PR to the default branch red): {ph['ci_repairs']}"
               f" ({ph['ci_repairs_completed']} back to finishing)"
               + "".join(f"; {_t(x['since'])} {x['outcome']} net {_dur(x['net_s'])}"
                         f" paused {_dur(x['paused_s'])}" for x in reps)
               + f"; review repairs: {ph['review_repairs']}"
               + (f"; unattributed moves back to running: {ph['ci_unattributed_moves']}"
                  if ph.get("ci_unattributed_moves") else ""))
    work = ph["work"]
    if work.get("ci_repairs_internal"):
        inner = work.get("ci_repair_internal_s")
        fin = ph["ci_repair"]["net_s"]
        out.append(f"  CI repair time: PR to the default branch {_dur(fin)} + task PRs"
                   f" {_dur(inner)} ({work['ci_repairs_internal']} red"
                   + (f", {work['ci_repairs_internal_open']} open"
                      if work.get("ci_repairs_internal_open") else "")
                   + ", inside work) = "
                   + _dur(None if fin is None or inner is None else fin + inner))
    if work.get("sessions_reason"):
        out.append("  blocked/stalled sessions: unknown (no session events stored)")
    for name in ("work", "review"):
        n = ph[name].get("episodes_end_unknown")
        if n:
            out.append(f"  {PHASE_LABELS[name]}: {n} blocked/stalled episode(s) with no known"
                       " end, not timed")
        n = ph[name].get("episodes_end_estimated")
        if n:
            out.append(f"  {PHASE_LABELS[name]}: {n} blocked/stalled episode(s) with an"
                       f" estimated end ({_dur(ph[name]['end_estimated_s'])}), not in blocked"
                       " or stalled")
    out.append(f"  reconciliation: net + paused + unplaced = {_dur(rc['sum_s'])}, wall"
               f" {_dur(ph['wall_s'])}" + ("" if rc["balanced"] else " (NOT BALANCED)"))
    if rc.get("agrees_with_cost_fields") is False:
        diffs = ", ".join(f"{k} {v['difference_s']:+}s" for k, v in rc["vs_cost_fields"].items()
                          if v["difference_s"])
        out.append(f"  differs from the time line above (skewed event times): {diffs}")
    return out


def render_orders(r: dict[str, Any]) -> str:
    """`report --orders` without `--json`: one row per order, then the reconciliation"""
    rows = [[c["order_id"], c["project"], c["state"], _t(c["pushed_at"]), _t(c["merged_at"]),
             _usd(c["usd_total"]) + ("" if c["usd_complete"] else "*"),
             *(_role_cell(c["usd_by_role"].get(k)) for k in ROLE_COLS),
             "yes" if c["estimated"] else "no", str(len(c["known_gaps"]))]
            for c in r["orders"]]
    out = [f"orders pushed from {_t(r['since'])} to {_t(r['until'])} (UTC)"
           + (f", project {r['project']}" if r["project"] else "")
           + f"; list prices as of {r['prices']['as_of']} (estimates)", ""]
    out += _table(["order", "project", "state", "pushed", "merged", "usd", *ROLE_COLS,
                   "estimated", "gaps"], rows)
    out.append("  usd*: incomplete (a gap may hide dollars: unpriced calls, subagents not"
               " read yet or capped, client lead not measured, ...); gaps: `--json` names"
               " them. Lead usage naming no order is per project, below, never a gap")
    rc = r["reconciliation"]
    cl = rc["cluster"]["overall"]
    out += ["", f"cluster sessions: {shown_calls(cl['store']['api_calls'])} calls in the store, "
            f"{shown_calls(cl['sum_over_orders']['api_calls'])} over the orders (sum of parts)"
            + ("" if cl["balanced"] else " (NOT BALANCED)")]
    lead = rc["client_lead"]
    if lead is None:
        out.append("client lead: not measured")
    else:
        o = lead["overall"]
        parts = ("attributed_to_orders", "unattributed", "other_sessions", "ignored",
                 "uncounted")
        terms = [o[k]["api_calls"] for k in parts]
        a, u, s, i, c = (exact_calls(t) for t in terms)
        out.append(f"client lead (all time): attributed {a} + unattributed {u} + other sessions"
                   f" {s} + ignored {i} + uncounted {c}"
                   f" = {exact_calls(o['sum']['api_calls'])} calls"
                   + (" (terms rounded)" if _rounded_apart(terms, o["sum"]["api_calls"])
                      else "")
                   + f"; read {shown_calls((o['read'] or {}).get('api_calls'))}"
                   + {True: "", False: " (NOT BALANCED)", None: ""}[o["balanced"]])
    out += _project_total_lines(rc.get("projects"))
    out += _aggregate_lines(r.get("phase_aggregates"))
    return "\n".join(out)


def _usd_part(p: dict[str, Any]) -> str:
    """A project-total part's dollars: `-` (unpriced) when nothing in it could be priced,
    marked partial when only some of it was"""
    if p.get("usd") is None:
        return "- (unpriced)"
    return f"~{_usd(p['usd'])}" + (" (partial)" if p.get("usd_partial") else "")


def _parts_sum(parts: list[dict[str, Any]]) -> dict[str, Any]:
    """Project-total parts' dollars summed, by the same rule (null when calls exist and none
    is priced, partial when only some are)"""
    calls = sum(float(p["usage"]["api_calls"]) for p in parts)
    priced = sum(float(p["calls_priced"]) for p in parts)
    usd = sum(float(p["usd"] or 0.0) for p in parts)
    return {"usd": None if calls and not priced else usd,
            "usd_partial": bool(priced and priced < calls)}


def _project_total_lines(pt: dict[str, Any] | None) -> list[str]:
    """Per project, the lead usage tied to no order (all time), then the identity: the orders'
    totals + project-level leftovers = the reconciled total, per project and overall"""
    if pt is None:
        return []
    out = [""]
    for p, b in pt["projects"].items():
        nt = b["lead_not_tied_to_an_order"]
        if not nt["measured"]:
            out.append(f"{p}: lead usage not tied to an order: not measured")
            continue
        u = nt["usage"]
        out.append(f"{p}: lead usage not tied to an order (all time): {shown_calls(u['api_calls'])}"
                   f" calls, input {_k(u['input'])}, cache read {_k(u['cache_read'])}, cache"
                   f" write {_k(u['cache_write'])}, output {_k(u['output'])},"
                   f" {_usd_part(nt)}")

    def identity(name: str, b: dict[str, Any]) -> str:
        left = b["leftovers"]
        other = _parts_sum([v for k, v in left.items() if k != "lead_not_tied_to_an_order"])
        return (f"{name}: orders {_usd_part(b['orders'])} + lead not tied to an order"
                f" {_usd_part(left['lead_not_tied_to_an_order'])} + other project-level"
                f" {_usd_part(other)} = {_usd_part(b['sum_of_parts'])}; reconciled total"
                f" {_usd_part(b['reconciled_total'])}"
                + ("" if b["balanced"] else " (NOT BALANCED)"))

    out += [identity(p, b) for p, b in pt["projects"].items()]
    out.append(identity("overall", pt["overall"]))
    out.append("  (orders pushed in the window; client lead all time; other project-level:"
               " lead turns on orders not listed, other sessions, ignored, uncounted)")
    return out


def _aggregate_lines(ag: dict[str, Any] | None) -> list[str]:
    """`report --orders`' phase aggregates: net of pauses, null figures left out and counted"""
    if ag is None:
        return []
    rows = []
    for scope, block in [("all", ag["overall"]), *sorted(ag["projects"].items())]:
        for k, label in [*PHASE_LABELS.items(), ("paused", "paused")]:
            v = block[k]
            rows.append([scope, label, str(v["orders"]), _dur(v["median_s"]),
                         _dur(v["mean_s"]), _dur(v["total_s"]), str(v["excluded_null"])])
        for ph, parts in (block.get("subparts") or {}).items():
            for k, v in parts.items():
                if isinstance(v, dict) and v["total_s"]:
                    rows.append([scope, f"  {PHASE_LABELS[ph]}: {SUBPART_LABELS[k]}",
                                 str(v["orders"]), _dur(v["median_s"]), _dur(v["mean_s"]),
                                 _dur(v["total_s"]), str(v["excluded_null"])])
    return ["", "Phases over the orders (NET of paused time; an order with a null figure is"
            " excluded from it and counted)",
            *_table(["scope", "phase", "orders", "median", "mean", "total", "excluded"], rows)]
