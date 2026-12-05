"""Review-efficiency telemetry per PR and per round of an order (design 2.5, `cluster report`)

Everything here is derived from what the store already keeps; nothing is written. Finished
orders (merged, cleaned up) keep their rows and events, so they report the same way.

- **Reviews** of a PR: its applied `review` commands (the reviewer's verb, stored with its
  arguments and issuer), oldest first; round `n` is the `n`th verdict. `findings` is the
  verb's `--findings` (null when not given); `started_at` is when the reviewer's session was
  created; `verdict_at` when the verb ran; `reviewer_usage` the reviewer session's counted
  usage (null when none was counted).
- **CI-red repairs**: `task_state` moves to `repair` with reason `ci_red` for that PR.
- **Rounds**: round 1 (`build`) starts when the order is released (`cluster_state` `held` to
  `starting`); each later round (`feedback`) at a `cluster_state` with reason
  `feedback_review`: client review feedback accepted on the PR to the default branch (the same
  transaction emits `client_feedback`). Review feedback mailed while a round runs starts no
  round. A round's `ready_at` is its first `ready_for_main`. Sessions belong to the round they
  were created in, PRs to the round they were opened in, verdicts to the round they were given
  in. A round's usage is the sum of the `counted` field of the `session` usage events inside
  it; a role whose events predate that field shows null.
- **Order totals**: usage by role from the sessions' running totals (and `usage_total`, all
  roles); `sessions_without_usage` counts the sessions no usage was ever counted for.
- **Usage** everywhere: `input` (uncached), `cache_read` (hits), `cache_write` (misses
  written) and its split `cache_write_5m` / `cache_write_1h` (null when the transcript or an
  older count did not give it), `output`, `api_calls`, and `cache_hit_rate` = cache_read /
  (cache_read + cache_write + input), null when that is 0.
- **Per session**: `cache_hit_rate`, `resumes` (the supervisor's resumes of an idle or parked
  session: `session` events with reason `resumed`) and `resume_cache_writes` (the first call's
  cache write after each new prompt in the transcript, i.e. each resume's cold cost; null for
  a session counted before it existed).

Missing data is null, never estimated.
"""

import json
import sqlite3
from collections.abc import Iterable
from typing import Any

#: The usage counts reported. `input` is the uncached input; `cache_read` the cache hits;
#: `cache_write` the cache misses written, split by lifetime when the transcript said
#: (`cache_write_5m`, `cache_write_1h`, else null). The stored JSON also keeps bookkeeping
#: such as `counted_path`, not reported.
BASE_KEYS = ("input", "output", "cache_read", "cache_write", "api_calls")
SPLIT_KEYS = ("cache_write_5m", "cache_write_1h")
USAGE_KEYS = BASE_KEYS + SPLIT_KEYS

Usage = dict[str, Any]


def hit_rate(u: Usage) -> float | None:
    """cache_read / (cache_read + cache_write + uncached input); null when that is 0"""
    den = int(u.get("cache_read") or 0) + int(u.get("cache_write") or 0) + int(
        u.get("input") or 0)
    return None if den == 0 else round(int(u.get("cache_read") or 0) / den, 4)


def _usage(raw: str | dict[str, Any] | None) -> Usage | None:
    """The reported usage of a stored running total or an event's `counted`, with its
    `cache_hit_rate`; a lifetime split the source predates is null"""
    if raw is None:
        return None
    u = json.loads(raw) if isinstance(raw, str) else raw
    if not isinstance(u, dict):
        return None
    out: Usage = {k: int(u.get(k) or 0) for k in BASE_KEYS}
    for k in SPLIT_KEYS:
        v = u.get(k, None if out["api_calls"] else 0)
        out[k] = v if isinstance(v, int) else None
    out["cache_hit_rate"] = hit_rate(out)
    return out


def _add(into: Usage, u: Usage) -> None:
    for k in BASE_KEYS:
        into[k] = into.get(k, 0) + int(u.get(k) or 0)
    for k in SPLIT_KEYS:
        into[k] = None if into.get(k) is None or u.get(k) is None else into[k] + u[k]
    into["cache_hit_rate"] = hit_rate(into)


def _zero() -> Usage:
    return {**{k: 0 for k in USAGE_KEYS}, "cache_hit_rate": None}


def _rate(passed: int, reviewed: int) -> float | None:
    return None if reviewed == 0 else round(passed / reviewed, 4)


def _events(conn: sqlite3.Connection, order_id: str) -> list[dict[str, Any]]:
    types = ("cluster_state", "task_state", "integrated", "merged", "pr_state",
             "ready_for_main", "session")
    return [{"id": r["id"], "ts": r["ts"], "type": r["type"], **json.loads(r["payload"])}
            for r in conn.execute(
                f"SELECT id, ts, type, payload FROM events WHERE order_id = ? AND type IN"
                f" ({', '.join('?' for _ in types)}) ORDER BY id", (order_id, *types))]


def _reviews(conn: sqlite3.Connection, order_id: str,
             sessions: dict[str, sqlite3.Row]) -> dict[int, list[dict[str, Any]]]:
    out: dict[int, list[dict[str, Any]]] = {}
    for c in conn.execute("SELECT issuer, args, created_at FROM commands WHERE verb = 'review'"
                          " AND order_id = ? AND state = 'applied' ORDER BY created_at, rowid",
                          (order_id,)):
        args = json.loads(c["args"])
        number = args.get("pr")
        if not isinstance(number, int):
            continue
        s = sessions.get(c["issuer"])
        started = None if s is None else s["created_at"]
        verdict_at = c["created_at"]
        findings = args.get("findings")
        lst = out.setdefault(number, [])
        lst.append({"round": len(lst) + 1, "verdict": args.get("verdict"),
                    "findings": findings if isinstance(findings, int) else None,
                    "reviewer_session_id": c["issuer"], "started_at": started,
                    "verdict_at": verdict_at,
                    "duration_s": None if started is None else round(verdict_at - started, 3),
                    "reviewer_usage": None if s is None else _usage(s["usage"])})
    return out


def _first_pass(reviews: list[dict[str, Any]]) -> bool | None:
    return None if not reviews else reviews[0]["verdict"] == "pass"


def _pr(p: sqlite3.Row, reviews: list[dict[str, Any]], evs: list[dict[str, Any]]
        ) -> dict[str, Any]:
    number = p["number"]
    ci_red = sum(1 for e in evs if e["type"] == "task_state" and e.get("to") == "repair"
                 and e.get("reason") == "ci_red" and e.get("pr") == number)
    merged_at = next((e["ts"] for e in evs if e.get("pr") == number and (
        e["type"] in ("integrated", "merged")
        or (e["type"] == "pr_state" and e.get("to") == "merged"))), None)
    return {"review_rounds": len(reviews), "reviews": reviews, "ci_red_repairs": ci_red,
            "opened_at": p["created_at"],
            "first_review_at": reviews[0]["verdict_at"] if reviews else None,
            "merged_at": merged_at}


def _round_starts(order: sqlite3.Row, evs: list[dict[str, Any]]
                  ) -> list[tuple[str, int | None, float]]:
    """(kind, event id or None, ts) of each round's start, oldest first"""
    starts: list[tuple[str, int | None, float]] = []
    release = next((e for e in evs if e["type"] == "cluster_state" and e.get("from") == "held"
                    and e.get("to") == "starting"), None)
    if release is not None:
        starts.append(("build", release["id"], release["ts"]))
    elif order["released_at"] is not None:
        starts.append(("build", None, float(order["released_at"])))
    else:
        return []
    starts += [("feedback", e["id"], e["ts"]) for e in evs
               if e["type"] == "cluster_state" and e.get("reason") == "feedback_review"]
    return starts


def _in(e_id: int, ts: float, lo: tuple[int | None, float], hi: tuple[int | None, float] | None
        ) -> bool:
    """An event (`e_id`) in [lo, hi): by id where the bound is an event, else by time"""
    def after(bound: tuple[int | None, float]) -> bool:
        return e_id >= bound[0] if bound[0] is not None else ts >= bound[1]
    return after(lo) and (hi is None or not after(hi))


def _ts_in(ts: float | None, lo: float, hi: float | None) -> bool:
    return ts is not None and ts >= lo and (hi is None or ts < hi)


def _round_usage(evs: Iterable[dict[str, Any]]) -> dict[str, Usage | None]:
    """Usage by role from the `counted` field of `session` usage events; null for a role with
    an event from before that field existed"""
    out: dict[str, Usage | None] = {}
    for e in evs:
        if e["type"] != "session" or "usage" not in e:
            continue
        role = str(e.get("role"))
        counted = e.get("counted")
        if role in out and out[role] is None:
            continue
        if not isinstance(counted, dict):
            out[role] = None
            continue
        acc = out.setdefault(role, _zero())
        assert acc is not None
        _add(acc, _usage(counted) or {})
    return out


def order_telemetry(conn: sqlite3.Connection, order: sqlite3.Row) -> dict[str, Any]:
    """`{prs: {number: fields}, rounds: [...], totals: {...}}` for one order (inside the
    caller's read)"""
    oid = order["order_id"]
    session_rows = conn.execute("SELECT * FROM sessions WHERE order_id = ? ORDER BY created_at",
                                (oid,)).fetchall()
    sessions = {s["session_id"]: s for s in session_rows}
    evs = _events(conn, oid)
    reviews = _reviews(conn, oid, sessions)
    pr_rows = conn.execute("SELECT * FROM prs WHERE order_id = ? ORDER BY number",
                           (oid,)).fetchall()
    prs = {p["number"]: _pr(p, reviews.get(p["number"], []), evs) for p in pr_rows}
    internal = [p["number"] for p in pr_rows
                if p["number"] != order["main_pr"] and p["base"] != order["default_branch"]]

    starts = _round_starts(order, evs)
    rounds: list[dict[str, Any]] = []
    for i, (kind, e_id, ts) in enumerate(starts):
        nxt = starts[i + 1] if i + 1 < len(starts) else None
        lo, hi = (e_id, ts), (None if nxt is None else (nxt[1], nxt[2]))
        hi_ts = None if nxt is None else nxt[2]
        inside = [e for e in evs if _in(e["id"], e["ts"], lo, hi)]
        ready = next((e["ts"] for e in inside if e["type"] == "ready_for_main"), None)
        by_role: dict[str, int] = {}
        for s in session_rows:
            if _ts_in(s["created_at"], ts, hi_ts):
                by_role[s["role"]] = by_role.get(s["role"], 0) + 1
        round_prs = [n for n in internal if _ts_in(prs[n]["opened_at"], ts, hi_ts)]
        verdicts = sum(1 for n in internal for r in prs[n]["reviews"]
                       if _ts_in(r["verdict_at"], ts, hi_ts))
        reviewed = [n for n in round_prs if prs[n]["reviews"]]
        passed = sum(1 for n in reviewed if _first_pass(prs[n]["reviews"]))
        rounds.append({"round": i + 1, "kind": kind, "started_at": ts, "ready_at": ready,
                       "sessions": by_role, "usage": _round_usage(inside), "prs": round_prs,
                       "review_rounds": verdicts, "reviewed_prs": len(reviewed),
                       "first_pass_prs": passed, "first_pass_rate": _rate(passed,
                                                                          len(reviewed))})

    sessions_by_role: dict[str, int] = {}
    usage_by_role: dict[str, Usage] = {}
    without: dict[str, int] = {}
    for s in session_rows:
        role = s["role"]
        sessions_by_role[role] = sessions_by_role.get(role, 0) + 1
        u = _usage(s["usage"])
        acc = usage_by_role.setdefault(role, _zero())
        if u is None:
            without[role] = without.get(role, 0) + 1
        else:
            _add(acc, u)
    reviewed_all = [n for n in internal if prs[n]["reviews"]]
    passed_all = sum(1 for n in reviewed_all if _first_pass(prs[n]["reviews"]))
    totals = {"rounds": len(rounds), "prs": len(internal),
              "review_rounds": sum(prs[n]["review_rounds"] for n in internal),
              "reviewed_prs": len(reviewed_all), "first_pass_prs": passed_all,
              "first_pass_rate": _rate(passed_all, len(reviewed_all)),
              "ci_red_repairs": sum(prs[n]["ci_red_repairs"] for n in internal),
              "sessions": sessions_by_role, "usage": usage_by_role,
              "usage_total": total(usage_by_role.values()),
              "sessions_without_usage": without}
    resumes: dict[str, int] = {}
    for e in evs:
        if e["type"] == "session" and e.get("reason") == "resumed":
            sid = str(e.get("session_id"))
            resumes[sid] = resumes.get(sid, 0) + 1
    per_session = {}
    for s in session_rows:
        stored = json.loads(s["usage"]) if s["usage"] else None
        u = _usage(stored)
        writes = None if stored is None else stored.get("resume_cache_writes")
        per_session[s["session_id"]] = {
            "cache_hit_rate": None if u is None else u["cache_hit_rate"],
            "resumes": resumes.get(s["session_id"], 0),
            "resume_cache_writes": writes if isinstance(writes, list) else None}
    for r in rounds:
        r["usage_total"] = (None if any(v is None for v in r["usage"].values())
                            else total(r["usage"].values()))
    return {"prs": prs, "rounds": rounds, "totals": totals, "sessions": per_session}


def session_usage(raw: str | None) -> Usage | None:
    """A session's stored running total as reported (cache hits and misses apart)"""
    return _usage(raw)


def total(usages: Iterable[Usage | None]) -> Usage:
    """The sum of usages (an unknown one skipped), with its hit rate"""
    acc = _zero()
    for u in usages:
        if u is not None:
            _add(acc, u)
    return acc
