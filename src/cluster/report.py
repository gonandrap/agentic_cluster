"""`cluster report --order <id>`: one order's review-efficiency telemetry (`telemetry`)

`--json` prints `{ok, contract, order_id, title, state, main_pr, prs, rounds, totals}`: the
same per-PR fields and `rounds`/`totals` that `status --order` carries. Without it, two
tables: one line per PR, one line per round, then the order's totals. Times are UTC; a dash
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
        rows = conn.execute("SELECT number, task_id, base, state, ci_state, review_state FROM"
                            " prs WHERE order_id = ? ORDER BY number", (order_id,)).fetchall()
    prs = [{"number": p["number"], "task_id": p["task_id"], "base": p["base"],
            "state": p["state"], "ci_state": p["ci_state"], "review_state": p["review_state"],
            "main": p["number"] == o["main_pr"], **tel["prs"][p["number"]]} for p in rows]
    return {"ok": True, "contract": CONTRACT, "order_id": order_id, "title": o["title"],
            "state": o["state"], "main_pr": o["main_pr"], "prs": prs, "rounds": tel["rounds"],
            "totals": tel["totals"]}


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
    return f"{m // 60}h{m % 60:02d}" if m >= 60 else f"{m}m"


def _tokens(u: dict[str, int] | None) -> str:
    """Total tokens (input, output, cache reads and writes) of one usage, short"""
    if u is None:
        return "-"
    n = sum(int(u.get(k) or 0) for k in ("input", "output", "cache_read", "cache_write"))
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    return f"{n / 1000:.0f}k" if n >= 1000 else str(n)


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


def _review_tokens(reviews: list[dict[str, Any]]) -> str:
    if not reviews:
        return "-"
    if any(r["reviewer_usage"] is None for r in reviews):
        return "-"
    total: dict[str, int] = {}
    for r in reviews:
        for k, v in r["reviewer_usage"].items():
            total[k] = total.get(k, 0) + v
    return _tokens(total)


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
            "-" if not took or None in took else _dur(sum(took)), _review_tokens(reviews)])
    out += ["PRs (verdicts: verdict(findings), oldest first)"]
    out += _table(["pr", "task", "state", "opened", "reviews", "verdicts", "ci_red",
                   "1st review", "merged", "review time", "reviewer tokens"], pr_rows)
    round_rows = [[str(x["round"]), x["kind"], _t(x["started_at"]), _t(x["ready_at"]),
                   _by_role(x["sessions"]), str(len(x["prs"])), str(x["review_rounds"]),
                   _rate(x["first_pass_rate"], x["first_pass_prs"], x["reviewed_prs"]),
                   _by_role(x["usage"], _tokens)] for x in r["rounds"]]
    out += ["", "Rounds"]
    out += _table(["round", "kind", "started", "ready", "sessions", "prs", "reviews",
                   "first pass", "tokens by role"], round_rows)
    t = r["totals"]
    out += ["", f"Totals: {t['rounds']} rounds, {t['prs']} PRs, {t['review_rounds']} reviews,"
            f" first pass {_rate(t['first_pass_rate'], t['first_pass_prs'], t['reviewed_prs'])},"
            f" {t['ci_red_repairs']} CI-red repairs",
            f"  sessions: {_by_role(t['sessions'])}",
            f"  tokens: {_by_role(t['usage'], _tokens)}"]
    if t["sessions_without_usage"]:
        out.append(f"  sessions with no usage counted: {_by_role(t['sessions_without_usage'])}")
    return "\n".join(out)
