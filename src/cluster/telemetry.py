# cluster hook protocol 1
"""Review-efficiency telemetry per PR and per round of an order (design 2.5, `cluster report`)

Everything here is derived from what the store already keeps; nothing is written. Finished
orders (merged, cleaned up) keep their rows and events, so they report the same way.

- **Reviews** of a PR: its applied `review` commands (the reviewer's verb, stored with its
  arguments and issuer), oldest first; round `n` is the `n`th verdict. `findings` is the
  verb's `--findings` (null when not given); `started_at` is when that review started: the
  reviewer's session was spawned for the PR (its row's `created_at`, else the `reviewed`
  event's `started_at`, else its first `session` event), null when none is known or it is
  later than the verdict; `verdict_at` when the verb ran (the command's time, the same as its
  `reviewed` event); `duration_s` = verdict_at - started_at; `reviewer_usage` the reviewer
  session's counted usage (null when none was counted).
- **PR times**: `opened_at` (the row's creation, `delivered`); `first_review_started_at` = the
  first review's `started_at`; `first_verdict_at` = its `verdict_at`; `first_review_at` is
  kept for compatibility with its meaning unchanged (the first verdict, = `first_verdict_at`);
  `merged_at` = when the merge was recorded: its
  first `integrated`, `merged` or `pr_state` merged event, at the latest `ts` of the order's
  events up to and including it (event ids are commit order; the merge queue used to stamp a
  tick's events with the tick's start, seconds before the merge they record, so an older merge
  event's own `ts` can precede the verdict that allowed it). A pass verdict is never later
  than the merge it allowed.
- **PR durations** (seconds; null when a time they need is null): `review_time_s` = the sum
  over its reviews of verdict_at - started_at; `wait_before_review_s` =
  first_review_started_at - opened_at; `repair_time_s` = the sum over its failed reviews
  followed by another review of the next review's started_at - the failed verdict_at (0 when
  none failed; null with no review).
- **CI-red repairs**: `task_state` moves to `repair` with reason `ci_red` for that PR; additive,
  timed (`CI_REPAIR_TIMES`, `phases.internal_ci_windows`).
- **Blocked / stalled reviewers** (additive, `REVIEW_PARTS`): each review's net time split by
  its reviewer's flag episodes (`phases.flag_episodes`).
- **Re-drives** (`redrives`): `review_redrive` events for that PR, each a reviewer that would
  not act woken or replaced by code (`redrive`); never a review round, which only a verdict
  makes. The order's `totals` sum them over its PRs.
- **Rounds**: round 1 (`build`) starts when the order is released (`cluster_state` `held` to
  `starting`); each later round (`feedback`) at a `cluster_state` with reason
  `feedback_review`: client review feedback accepted on the PR to the default branch (the same
  transaction emits `client_feedback`). Review feedback mailed while a round runs starts no
  round. A round's `ready_at` is its first `ready_for_main`. Sessions belong to the round they
  were created in, PRs to the round they were opened in, verdicts to the round they were given
  in. A round's usage is the sum of the `counted` field of the `session` usage events inside
  it; a role whose events predate that field shows null. A round's `review_time_s`,
  `wait_before_review_s` and `repair_time_s` sum those of its PRs reviewed at least once (null
  when one's is null, or none was reviewed); the order's `totals` the same over all its PRs.
- **Order totals**: usage by role from the sessions' running totals (and `usage_total`, all
  roles); `sessions_without_usage` counts the sessions no usage was ever counted for.
- **Usage** everywhere: `input` (uncached), `cache_read` (hits), `cache_write` (misses
  written) and its split `cache_write_5m` / `cache_write_1h` (null when the transcript or an
  older count did not give it), `output`, `api_calls`, and `cache_hit_rate` = cache_read /
  (cache_read + cache_write + input), null when that is 0.
- **Per session**: `cache_hit_rate`, `resumes` (every resume of the session, whatever its
  cause: `session` events with reason `resumed`) and `resume_cache_writes` (the first call's
  cache write after each new prompt in the transcript, i.e. each resume's cold cost; null for
  a session counted before it existed).

- **Estimated dollars** (`totals.estimated_usd` by role, `estimated_usd_total`): each
  session's counts per model (`by_model` in its stored usage) at the list prices of
  `prices.py`; null for a role when one of its counted sessions predates `by_model`, ran a
  model the table does not price, or wrote cache without the 5m/1h split. An estimate at list
  prices, never a bill (plan usage is not billed this way).

- **Subagents** (additive): each session's counted subagents (`subagents`, kept per order in
  meta) stay out of the fields above; `totals` adds `subagent_usage` by role,
  `usage_total_with_subagents`, `estimated_usd_subagents` by role and
  `estimated_usd_total_with_subagents`, and the result's `subagents` gives them per session.

Missing data is null, never estimated (the dollar estimate above is the one, labelled, exception).
"""

import json
import sqlite3
from collections.abc import Iterable, Sequence
from typing import Any

from . import db, orderwait, phases, prices, subagents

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
             "ready_for_main", "session", "reviewed", "review_redrive", "stalled",
             "stall_cleared")
    return [{"id": r["id"], "ts": r["ts"], "type": r["type"], **json.loads(r["payload"])}
            for r in conn.execute(
                f"SELECT id, ts, type, payload FROM events WHERE order_id = ? AND type IN"
                f" ({', '.join('?' for _ in types)}) ORDER BY id", (order_id, *types))]


def order_events(conn: sqlite3.Connection, order_id: str) -> list[dict[str, Any]]:
    """The order's events this module reads (`_events`), for `phases`' sub-parts"""
    return _events(conn, order_id)


def _review_start(sid: str, number: int, verdict_at: float, s: sqlite3.Row | None,
                  evs: list[dict[str, Any]]) -> float | None:
    """When the review by `sid` on PR `number` started: the reviewer session's spawn (its row,
    else the `reviewed` event's `started_at`, else the session's first event); null when
    unknown or later than the verdict (never another field's copy)"""
    started: float | None = None
    if s is not None:
        started = float(s["created_at"])
    else:
        rev = next((e for e in evs if e["type"] == "reviewed" and e.get("pr") == number
                    and e.get("reviewer_session_id") == sid
                    and isinstance(e.get("started_at"), int | float)), None)
        if rev is not None:
            started = float(rev["started_at"])
        else:
            first = next((e for e in evs if e["type"] == "session"
                          and e.get("session_id") == sid), None)
            started = None if first is None else float(first["ts"])
    return None if started is None or started > verdict_at else started


def _reviews(conn: sqlite3.Connection, order_id: str, sessions: dict[str, sqlite3.Row],
             evs: list[dict[str, Any]]) -> dict[int, list[dict[str, Any]]]:
    out: dict[int, list[dict[str, Any]]] = {}
    for c in conn.execute("SELECT issuer, args, created_at FROM commands WHERE verb = 'review'"
                          " AND order_id = ? AND state = 'applied' ORDER BY created_at, rowid",
                          (order_id,)):
        args = json.loads(c["args"])
        number = args.get("pr")
        if not isinstance(number, int):
            continue
        s = sessions.get(c["issuer"])
        verdict_at = c["created_at"]
        started = _review_start(c["issuer"], number, float(verdict_at), s, evs)
        findings = args.get("findings")
        lst = out.setdefault(number, [])
        lst.append({"round": len(lst) + 1, "verdict": args.get("verdict"),
                    "findings": findings if isinstance(findings, int) else None,
                    "reviewer_session_id": c["issuer"], "started_at": started,
                    "verdict_at": verdict_at,
                    "duration_s": None if started is None else round(verdict_at - started, 3),
                    "reviewer_usage": None if s is None else _usage(s["usage"])})
    return out


def reviews_of(conn: sqlite3.Connection, order_id: str) -> dict[int, list[dict[str, Any]]]:
    """Every PR's reviews of the order (`_reviews`), inside the caller's read"""
    rows = conn.execute("SELECT * FROM sessions WHERE order_id = ?", (order_id,)).fetchall()
    return _reviews(conn, order_id, {s["session_id"]: s for s in rows},
                    _events(conn, order_id))


def _first_pass(reviews: list[dict[str, Any]]) -> bool | None:
    return None if not reviews else reviews[0]["verdict"] == "pass"


def _merged_at(conn: sqlite3.Connection, order_id: str, number: int,
               evs: list[dict[str, Any]]) -> float | None:
    """When PR `number`'s merge was recorded: its first merge event, at the latest `ts` of the
    order's events up to it (ids are commit order; the queue used to stamp a tick's events
    with the tick's start, before the merge they record)"""
    e = next((e for e in evs if e.get("pr") == number and (
        e["type"] in ("integrated", "merged")
        or (e["type"] == "pr_state" and e.get("to") == "merged"))), None)
    if e is None:
        return None
    latest = conn.execute("SELECT MAX(ts) FROM events WHERE order_id = ? AND id <= ?",
                          (order_id, e["id"])).fetchone()[0]
    return max(float(e["ts"]), float(e["ts"] if latest is None else latest))


#: The per-PR review durations (seconds), summed per round and per order. The first three are
#: gross (wall time, paused time included: their meaning since they were added); the last four,
#: additive, split the review and review-repair times into the part the order was not paused
#: (`*_net_s`) and the part it was (`*_paused_s`): net + paused = gross. Per PR: unlike the
#: order's phases (`phases`), where CI repair wins over a review repair at the same second
DURATIONS = ("review_time_s", "wait_before_review_s", "repair_time_s",
             "review_time_net_s", "review_time_paused_s", "repair_time_net_s",
             "repair_time_paused_s")

Span = tuple[float, float]


def _paused_in(a: float, b: float, paused: Sequence[Span]) -> float:
    return sum(max(0.0, min(b, y) - max(a, x)) for x, y in paused)


def _durations(reviews: list[dict[str, Any]], opened_at: float | None,
               paused: Sequence[Span] = ()) -> dict[str, float | None]:
    """One PR's `review_time_s` (sum over its reviews of verdict_at - started_at),
    `wait_before_review_s` (opened -> first review's start) and `repair_time_s` (sum over its
    failed reviews followed by another of that one's start - the failed verdict); null when a
    time they need is null or out of order, all null with no review. `paused`: the order's
    pauses (`orderwait.pauses`): the review and repair times' paused part, and the rest"""
    if not reviews:
        return dict.fromkeys(DURATIONS)
    took = [r["duration_s"] for r in reviews]
    rev_paused = (None if None in took else
                  sum(_paused_in(r["started_at"], r["verdict_at"], paused) for r in reviews))
    first = reviews[0]["started_at"]
    repair: float | None = 0.0
    rep_paused = 0.0
    for prev, nxt in zip(reviews, reviews[1:], strict=False):
        if prev["verdict"] != "fail":
            continue
        if nxt["started_at"] is None or nxt["started_at"] < prev["verdict_at"]:
            repair = None
            break
        repair = (repair or 0.0) + nxt["started_at"] - prev["verdict_at"]
        rep_paused += _paused_in(prev["verdict_at"], nxt["started_at"], paused)
    review = None if None in took else sum(took)
    return {"review_time_s": None if review is None else round(review, 3),
            "wait_before_review_s": (None if first is None or opened_at is None
                                     or first < opened_at else round(first - opened_at, 3)),
            "repair_time_s": None if repair is None else round(repair, 3),
            "review_time_net_s": (None if review is None or rev_paused is None
                                  else round(max(0.0, review - rev_paused), 3)),
            "review_time_paused_s": None if rev_paused is None else round(rev_paused, 3),
            "repair_time_net_s": (None if repair is None
                                  else round(max(0.0, repair - rep_paused), 3)),
            "repair_time_paused_s": None if repair is None else round(rep_paused, 3)}


#: Additive sub-parts of a review's net time (`review_time_net_s`), per review (without the
#: `review_` prefix) and summed per PR, round and order: the seconds its reviewer session was in
#: a `blocked` or `stalled` flag episode (`phases.flag_episodes`) inside the review and outside
#: the order's pauses (the pause wins), the episodes that gave it a second, and the rest
#: (`active`); `episodes_end_unknown`: flags inside the review whose end is not known (old
#: data: a single flag with no `stall_cleared`), counted, never timed; `end_estimated_s` /
#: `episodes_end_estimated`: flags whose end a restarted supervisor estimated, timed apart
#: and never in blocked / stalled (nor taken from active). Null when the review's
#: start is unknown, or with `no_session_events` (the order has no `session` event: its
#: sessions' history is not in the store), never 0. A SUM over the reviews and PRs: two
#: reviewers blocked at once count twice here, once in `cost.phases.review.blocked_s` (a union)
REVIEW_PARTS = ("review_blocked_s", "review_blocked_episodes", "review_stalled_s",
                "review_stalled_episodes", "review_active_s", "review_episodes_end_unknown",
                "review_end_estimated_s", "review_episodes_end_estimated")
#: Additive: the CI-red repairs of a PR timed (`phases.internal_ci_windows`: its task's move
#: to `repair`, `ci_red` -> its next move to `in_queue`, or its end / the order's end: `open`),
#: gross and split by the order's pauses; summed per order over its task PRs
CI_REPAIR_TIMES = ("ci_red_repair_time_s", "ci_red_repair_time_net_s",
                   "ci_red_repair_time_paused_s", "ci_red_repairs_open")


def _review_parts(r: dict[str, Any], eps: Sequence[dict[str, Any]], known: bool,
                  paused: Sequence[Span]) -> dict[str, Any]:
    """One review's blocked / stalled / active seconds (`REVIEW_PARTS`, unprefixed)"""
    keys = [k.removeprefix("review_") for k in REVIEW_PARTS]
    if r["started_at"] is None or not known:
        return dict.fromkeys(keys)
    a0, b0 = float(r["started_at"]), float(r["verdict_at"])
    acc = {"blocked": [0.0, 0], "stalled": [0.0, 0]}
    unknown = 0
    est = [0.0, 0]  # ends a restarted supervisor estimated: apart, never blocked/stalled
    for e in eps:
        if e["until"] is None:
            unknown += a0 <= float(e["since"]) <= b0
            continue
        a, b = max(a0, float(e["since"])), min(b0, float(e["until"]))
        if b <= a:
            continue
        secs = (b - a) - _paused_in(a, b, paused)
        if secs > 0:
            cell = est if e.get("end_estimated") else acc[e["reason"]]
            cell[0] += secs
            cell[1] += 1
    net = max(0.0, (b0 - a0) - _paused_in(a0, b0, paused))
    blk = min(acc["blocked"][0], net)
    stl = min(acc["stalled"][0], net - blk)
    return {"blocked_s": round(blk, 3), "blocked_episodes": acc["blocked"][1],
            "stalled_s": round(stl, 3), "stalled_episodes": acc["stalled"][1],
            "active_s": round(max(0.0, net - blk - stl), 3), "episodes_end_unknown": unknown,
            "end_estimated_s": round(min(est[0], net), 3), "episodes_end_estimated": est[1]}


def _ci_repair_times(wins: Sequence[dict[str, Any]], paused: Sequence[Span]
                     ) -> dict[str, Any]:
    gross = sum(float(w["until"]) - float(w["since"]) for w in wins)
    p = sum(_paused_in(float(w["since"]), float(w["until"]), paused) for w in wins)
    return {"ci_red_repair_time_s": round(gross, 3),
            "ci_red_repair_time_net_s": round(max(0.0, gross - p), 3),
            "ci_red_repair_time_paused_s": round(p, 3),
            "ci_red_repairs_open": sum(1 for w in wins if w["open"])}


def _sum_durations(prs: Iterable[dict[str, Any]]) -> dict[str, float | None]:
    """Each duration summed over the PRs reviewed at least once; null when one's is null or
    none was reviewed"""
    reviewed = [p for p in prs if p["reviews"]]
    out: dict[str, float | None] = {}
    for k in DURATIONS + REVIEW_PARTS:
        vals = [p[k] for p in reviewed]
        out[k] = None if not vals or None in vals else round(sum(vals), 3)
    return out


def _pr(conn: sqlite3.Connection, order_id: str, p: sqlite3.Row,
        reviews: list[dict[str, Any]], evs: list[dict[str, Any]],
        paused: Sequence[Span] = (), wins: Sequence[dict[str, Any]] = (),
        eps: Sequence[dict[str, Any]] = (), known: bool = False) -> dict[str, Any]:
    number = p["number"]
    ci_red = sum(1 for e in evs if e["type"] == "task_state" and e.get("to") == "repair"
                 and e.get("reason") == "ci_red" and e.get("pr") == number)
    redrives = sum(1 for e in evs if e["type"] == "review_redrive" and e.get("pr") == number)
    first = reviews[0] if reviews else None
    mine = [w for w in wins if w["pr"] == number]
    each = [_review_parts(r, [e for e in eps if e["session_id"] == r["reviewer_session_id"]],
                          known, paused) for r in reviews]
    parts: dict[str, Any] = {}
    for k in REVIEW_PARTS:
        vals = [x[k.removeprefix("review_")] for x in each]
        parts[k] = None if not vals or None in vals else round(sum(vals), 3)
    if reviews and not known:
        parts["review_sessions_reason"] = "no_session_events"
    return {"review_rounds": len(reviews), "reviews": reviews, "ci_red_repairs": ci_red,
            **_ci_repair_times(mine, paused),
            "ci_red_repair_spans": [{k: w[k] for k in ("task_id", "since", "until", "outcome",
                                                       "open")} for w in mine],
            "redrives": redrives,
            "opened_at": p["created_at"],
            # kept for compatibility: the first verdict, as it always was
            "first_review_at": None if first is None else first["verdict_at"],
            "first_review_started_at": None if first is None else first["started_at"],
            "first_verdict_at": None if first is None else first["verdict_at"],
            "merged_at": _merged_at(conn, order_id, number, evs),
            **_durations(reviews, p["created_at"], paused), **parts}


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


def _by_model(raw: str | None) -> tuple[bool, dict[str, Any] | None]:
    """(counted at all, its `by_model` or None when it predates that field)"""
    if not raw:
        return False, None
    u = json.loads(raw)
    if not isinstance(u, dict):
        return False, None
    bm = u.get("by_model")
    return True, bm if isinstance(bm, dict) else None


def role_usd(session_rows: Iterable[sqlite3.Row], table: prices.Table
             ) -> dict[str, float | None]:
    """Estimated dollars by role (`prices.estimate` of each counted session's `by_model`)"""
    out: dict[str, float | None] = {}
    for s in session_rows:
        counted, bm = _by_model(s["usage"])
        role = s["role"]
        out.setdefault(role, 0.0)
        if not counted:
            continue
        out[role] = prices.add(out[role], prices.estimate(bm, table))
    return out


def models_usage(by_model: dict[str, Any] | None) -> Usage:
    """A reported usage of counts per model (`transcript.MODEL_KEYS`); the 5m/1h split null
    when a cache write was counted without it"""
    out = _zero()
    unsplit = 0
    for c in (by_model or {}).values():
        for k in BASE_KEYS:
            out[k] += int(c.get(k) or 0)
        for k in SPLIT_KEYS:
            out[k] += int(c.get(k) or 0)
        unsplit += int(c.get("cache_write_unsplit") or 0)
    if unsplit:
        out["cache_write_5m"] = out["cache_write_1h"] = None
    out["cache_hit_rate"] = hit_rate(out)
    return out


def subagents_of(view: dict[str, Any] | None, table: prices.Table) -> dict[str, Any] | None:
    """A session's counted subagents (`subagents.session_view`) as reported: `{usage, by_model,
    estimated_usd, files, missing, skipped_lines, uncounted, capped_files, capped_bytes,
    pending, pending_files, pending_bytes, error}`; null when they were never read"""
    if view is None:
        return None
    bm = view["by_model"]
    return {"usage": models_usage(bm), "by_model": bm, "estimated_usd": prices.estimate(bm, table),
            **{k: v for k, v in view.items() if k != "by_model"}}


def _subagent_totals(conn: sqlite3.Connection, oid: str, session_rows: Iterable[sqlite3.Row],
                     table: prices.Table, totals: dict[str, Any]
                     ) -> dict[str, dict[str, Any] | None]:
    """Additive order totals with the sessions' subagents (`subagents`): `subagent_usage` by
    role, `usage_total_with_subagents` (`usage_total` plus them), `estimated_usd_subagents` by
    role and `estimated_usd_total_with_subagents` (null when a counted session's subagents were
    never read, or are not priced). The existing fields keep their meaning: the sessions'
    own transcripts only. Returns each session's subagents as reported"""
    state = subagents.load(conn, oid)
    per: dict[str, dict[str, Any] | None] = {}
    usage: dict[str, Usage] = {}
    usd: dict[str, float | None] = {}
    for s in session_rows:
        role = s["role"]
        vendor = s["vendor"] if "vendor" in s.keys() else None
        sub = subagents_of(subagents.session_view(state, s, vendor=vendor), table)
        per[s["session_id"]] = sub
        acc = usage.setdefault(role, _zero())
        usd.setdefault(role, 0.0)
        if sub is not None:
            _add(acc, sub["usage"])
            usd[role] = prices.add(usd[role], sub["estimated_usd"])
        elif s["usage"]:  # counted, its subagents never: unknown, not 0
            usd[role] = None
    totals["subagent_usage"] = usage
    totals["usage_total_with_subagents"] = total([totals["usage_total"], *usage.values()])
    totals["estimated_usd_subagents"] = usd
    totals["estimated_usd_total_with_subagents"] = prices.add(
        totals["estimated_usd_total"], _usd_sum(usd.values()))
    return per


def order_telemetry(conn: sqlite3.Connection, order: sqlite3.Row,
                    table: prices.Table | None = None, now: float | None = None
                    ) -> dict[str, Any]:
    """`{prs: {number: fields}, rounds: [...], totals: {...}}` for one order (inside the
    caller's read); `table`: the price table (default `prices.load()`); `now`: where a pause
    still on ends (default the clock)"""
    oid = order["order_id"]
    now = db.now() if now is None else now
    paused = orderwait.pauses(conn, oid, now)
    session_rows = conn.execute("SELECT * FROM sessions WHERE order_id = ? ORDER BY created_at",
                                (oid,)).fetchall()
    sessions = {s["session_id"]: s for s in session_rows}
    evs = _events(conn, oid)
    reviews = _reviews(conn, oid, sessions, evs)
    pr_rows = conn.execute("SELECT * FROM prs WHERE order_id = ? ORDER BY number",
                           (oid,)).fetchall()
    # where an open CI-red repair or flag episode ends: the order's end, else now
    ended = phases.end_of(phases.monotone(
        [(float(e["ts"]), e) for e in evs if e["type"] == "cluster_state"]))
    until = now if ended is None else ended
    wins = phases.internal_ci_windows(evs, until)
    eps = phases.flag_episodes(evs, until, ended is None)
    known = phases.has_session_events(evs)
    prs = {p["number"]: _pr(conn, oid, p, reviews.get(p["number"], []), evs, paused, wins,
                            eps, known)
           for p in pr_rows}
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
                                                                          len(reviewed)),
                       **_sum_durations(prs[n] for n in round_prs)})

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
              **_sum_durations(prs[n] for n in internal),
              "ci_red_repairs": sum(prs[n]["ci_red_repairs"] for n in internal),
              **{k: round(sum(prs[n][k] for n in internal), 3) for k in CI_REPAIR_TIMES},
              "redrives": sum(prs[n]["redrives"] for n in internal),
              "sessions": sessions_by_role, "usage": usage_by_role,
              "usage_total": total(usage_by_role.values()),
              "sessions_without_usage": without}
    table = table or prices.load()
    usd = role_usd(session_rows, table)
    totals["estimated_usd"] = usd
    totals["estimated_usd_total"] = _usd_sum(usd.values())
    subs = _subagent_totals(conn, oid, session_rows, table, totals)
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
    # `subagents`: each session's counted subagents (`report` shows them per session)
    return {"prs": prs, "rounds": rounds, "totals": totals, "sessions": per_session,
            "subagents": subs}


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


def _usd_sum(values: Iterable[float | None]) -> float | None:
    acc: float | None = 0.0
    for v in values:
        acc = prices.add(acc, v)
    return acc

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
