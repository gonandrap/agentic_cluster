"""`cluster report --order <id>`: one order's review-efficiency telemetry (`telemetry`)

`--json` prints `{ok, contract, order_id, title, state, main_pr, prs, rounds, totals,
sessions}`: the same per-PR fields and `rounds`/`totals` that `status --order` carries, and
each session's reported usage (cache hits and misses apart), resumes and resume cache writes.
Without it, tables: per PR, per round, usage by round and role (uncached input, cache reads,
cache writes and their 5m/1h split, output, calls, hit rate), the order's totals, per
session. Times are UTC; a dash
is a value the store does not have (never an estimate). Works for any order, finished and
cleaned-up ones included.
"""

import sqlite3
from datetime import UTC, datetime
from typing import Any

from . import CONTRACT, db, telemetry
from .errors import VerbError


def report(conn: sqlite3.Connection, order_id: str) -> dict[str, Any]:
    with db.read(conn):
        o = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        if o is None:
            raise VerbError("unknown_order", order_id=order_id)
        tel = telemetry.order_telemetry(conn, o)
        srows = conn.execute("SELECT session_id, role, task_id, state, usage FROM sessions"
                             " WHERE order_id = ? ORDER BY created_at", (order_id,)).fetchall()
        rows = conn.execute("SELECT number, task_id, base, state, ci_state, review_state FROM"
                            " prs WHERE order_id = ? ORDER BY number", (order_id,)).fetchall()
    prs = [{"number": p["number"], "task_id": p["task_id"], "base": p["base"],
            "state": p["state"], "ci_state": p["ci_state"], "review_state": p["review_state"],
            "main": p["number"] == o["main_pr"], **tel["prs"][p["number"]]} for p in rows]
    return {"ok": True, "contract": CONTRACT, "order_id": order_id, "title": o["title"],
            "state": o["state"], "main_pr": o["main_pr"], "prs": prs, "rounds": tel["rounds"],
            "totals": tel["totals"],
            "sessions": [{"session_id": s["session_id"], "role": s["role"],
                          "task_id": s["task_id"], "state": s["state"],
                          "usage": telemetry.session_usage(s["usage"]),
                          **tel["sessions"][s["session_id"]]} for s in srows]}


# -- the human-readable form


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
        took = [x["duration_s"] for x in reviews]
        pr_rows.append([
            f"#{p['number']}" + (" main" if p["main"] else ""), _n(p["task_id"]), p["state"],
            _t(p["opened_at"]), str(p["review_rounds"]), _verdicts(reviews),
            str(p["ci_red_repairs"]), _t(p["first_review_at"]), _t(p["merged_at"]),
            "-" if not took or None in took else _dur(sum(took)),
            *_usage_cells(_review_usage(reviews))])
    out += ["PRs (verdicts: verdict(findings), oldest first; usage: its reviewers')"]
    out += _table(["pr", "task", "state", "opened", "reviews", "verdicts", "ci_red",
                   "1st review", "merged", "review time", *USAGE_HEAD], pr_rows)
    round_rows = [[str(x["round"]), x["kind"], _t(x["started_at"]), _t(x["ready_at"]),
                   _by_role(x["sessions"]), str(len(x["prs"])), str(x["review_rounds"]),
                   _rate(x["first_pass_rate"], x["first_pass_prs"], x["reviewed_prs"])]
                  for x in r["rounds"]]
    out += ["", "Rounds"]
    out += _table(["round", "kind", "started", "ready", "sessions", "prs", "reviews",
                   "first pass"], round_rows)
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
            f" {t['ci_red_repairs']} CI-red repairs",
            f"  sessions: {_by_role(t['sessions'])}"]
    if t["sessions_without_usage"]:
        out.append(f"  sessions with no usage counted: {_by_role(t['sessions_without_usage'])}")
    sess = [[s["session_id"], s["role"], str(s["resumes"]),
             "-" if s["resume_cache_writes"] is None
             else " ".join(_k(n) for n in s["resume_cache_writes"]) or "none",
             *_usage_cells(s["usage"])] for s in r["sessions"]]
    out += ["", "Sessions (resume writes: cache write of the first call after each resume)"]
    out += _table(["session", "role", "resumes", "resume writes", *USAGE_HEAD], sess)
    return "\n".join(out)
