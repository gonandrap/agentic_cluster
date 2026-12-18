# cluster hook protocol 1
"""`cluster doctor [--json]`: a read-only look at this cluster home (design 2.1)

Prints `{ok, contract, home, db_path, db_exists, schema_version, schema_expected, indexes:
{expected, missing}, version, commit, supervisor: {last_tick, age_s}, client_loop: {last_tick,
age_s, loop, down, detail}, processes, order_waits, stalls, owner_waits, gh_reads,
final_read_failing, gh_repos, gh_repo_errors, vendors: [{name, available, cli, found, path,
version}], problems}`. The store's content is never written: it is opened read-only (`mode=ro`),
never created or migrated (a missing store is reported). Reading a WAL store as any SQLite reader
does may create its `-wal` / `-shm` companion files when absent; the database itself is
unchanged. The thin client's `client/state.json` is only read.

A doctor never crashes on what it inspects: a corrupt or locked store, a non-numeric
`meta.as_of`, a missing home or unreadable client state become `problems` lines (the value
null) and the verb still ends `ok` (exit 0): it ran and reports what it found.

- `schema_version`: the store's `meta.schema_version` (null without a store);
  `schema_expected` the version this code runs.
- `indexes.expected`: every index the schema and its additive indexes name; `missing` those
  the store lacks (an additive one is created by the next command that opens the store), null
  without a store.
- `version`: the installed package's version; `commit`: the git commit it was installed from
  (`direct_url.json` of a `uv tool install git+...`), null when not known.
- `supervisor.last_tick`: the supervisor's last reconcile (`meta.as_of`, written every tick);
  `age_s` its age. `client_loop`: the thin client loop's last tick, as `cluster inbox` shows it.
- `order_waits`: orders held at `finishing` by another order for the client's `wait_minutes`
  (default 15) or longer, as `cluster inbox`'s `waiting` (`{order_id, project, title, since,
  waited_s, minutes, on, edges, detail}`); null without a readable store.
- `stalls`: live orders (`running`, `finishing`), not paused nor held in place, with no
  progress for the client's `stall_minutes` (default 30) of unpaused time, as `cluster
  inbox`'s `stalls` (`{order_id, project, title, state, since, minutes, waiting_on, detail}`;
  `waiting_on` names each review assigned to an idle or gone reviewer and since when, idle
  sessions, unanswered questions, CI pending, another order); null without a readable store.
- `processes` (additive): the long-running cluster processes alive on this home (`cluster
  supervisor run`, `cluster client run`, `cluster ui`), from the records each writes as it
  starts (`procs`): `{kind, pid, version, commit, started_at, stale}`; `stale` when it runs
  other code than the installed package (it was not restarted after an install), which is
  also a problem line naming it.
- `gh_reads` (additive): the supervisor's `gh pr view` reads of PRs to the default branch in
  the last hour (`{window_s, total, failed, by: [{state, trigger, reads, failed}]}`; triggers
  in `ghreads`: `interval`, `default-branch-moved`, `entered`, `restart`, `signal`,
  `head-moved`, `not-pending`, `feedback`); null without a readable store.
- `owner_waits` (additive): orders in `ready_for_main`, their PR to the default branch waiting
  on the owner's merge (not a stall, not a problem): `{order_id, project, title, main_pr, url,
  since, minutes}` (`stalls.owner_waits`); null without a readable store.
- `final_read_failing` (additive): orders whose read of the PR to the default branch has
  failed in a row for an hour or longer (`queue.READ_FAIL_REPORT_S`): `{order_id, pr, state,
  since, fails, error}`, a problem line each until a read answers; null without a store.
- `gh_repos` (additive): every distinct repository with an open (non-terminal) order, checked
  with `gh repo view <repo>` under the supervisor's `ghcmd.env()` and a short timeout:
  `{repo, ok, user, error}` (plus `user_error` when `gh api user` also fails). A failing repo
  adds a problem line naming both the repository and the `gh api user` login (or why `gh`
  could not identify a user); null without a readable store.
- `gh_repo_errors` (additive): deduplicated `queue_error` events at stage `gh` whose error
  contains `Could not resolve to a Repository` on open orders:
  `{order_id, repo, count, last_ts, error}`, one problem line per affected order/repo; null
  without a readable store.
- `vendors` (additive): one line per known vendor (`vendors.KNOWN`): `available` (this
  install runs it), `cli` (its command), `found`/`path` (on `PATH`, and where), `version`
  (the `--version` line, only for an available vendor found on `PATH`, run with the scrubbed
  environment and a 3 s timeout; a vendor not available yet is never executed). Null with
  `--no-vendors` (`cluster upgrade`'s polls).
- `hook_fallback` (additive): `{last_day, last}`, PreToolUse calls of sessions composed by
  this code that an install from before the explicit-allow protocol answered (a problem line
  while there were any in the last day); `proc_unreadable` (additive): pids of this user's
  processes the cgroup check could not read (a problem line).
- `claude_in_units` (additive): `claude` processes running inside a cluster unit's cgroup
  (`{pid, unit, role}`, role `daemon` or `session`), each killed by that unit's next stop;
  `claude_unscoped` (additive): the last `claude --bg` call a unit made without a scope of
  its own (`{ts, unit, reason}`) or null. A problem line each.
- `problems`: one line each for what looks wrong (no store, an unreadable one, an older or
  newer schema, missing indexes, no or unreadable tick, an order waiting on another order
  past `wait_minutes`: which order, its PR, and that the PR's merge clears it; a stall and
  what it waits on); empty when
  nothing does. The exit
  code stays 0: it is a report, not a check.
"""

import json
import os
import re
import shutil
import sqlite3
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from . import (
    CONTRACT,
    boundary,
    db,
    ghcmd,
    ghreads,
    graph,
    harness,
    home,
    prepush,
    procs,
    schema,
    stalls,
    units,
    whyheld,
)
from . import queuestate as qs
from .build import DIST, installed  # noqa: F401 - re-exported

_INDEX = re.compile(r"CREATE INDEX (?:IF NOT EXISTS )?(\w+)", re.IGNORECASE)


def expected_indexes() -> list[str]:
    """Every index the schema's migrations and its additive indexes create"""
    names = [m.group(1) for v in range(1, schema.SCHEMA_VERSION + 1)
             for sql in schema.MIGRATIONS[v] if (m := _INDEX.match(sql.strip()))]
    return sorted({*names, *schema.ADDITIVE_INDEXES})


def _age(ts: float | None, now: float) -> float | None:
    return None if ts is None else round(max(0.0, now - ts), 1)


def doctor(now: float | None = None, vendors: bool = True) -> dict[str, Any]:
    ts = db.now() if now is None else now
    root = home.cluster_home()
    path = home.db_path(root)
    version, commit = installed()
    expected = expected_indexes()
    out: dict[str, Any] = {
        "ok": True, "contract": CONTRACT, "home": str(root), "db_path": str(path),
        "db_exists": path.is_file(), "schema_version": None,
        "schema_expected": schema.SCHEMA_VERSION,
        "indexes": {"expected": expected, "missing": None}, "version": version,
        "commit": commit, "supervisor": {"last_tick": None, "age_s": None}}
    problems: list[str] = []
    if not root.is_dir():
        problems.append(f"no cluster home at {root}")
    if out["db_exists"]:
        problems += _store(out, path, expected, ts)
    else:
        problems.append(f"no store at {path}")
    if out["supervisor"]["last_tick"] is None and not any("as_of" in p for p in problems):
        problems.append("the supervisor never ticked on this home")
    out["client_loop"] = {"last_tick": None, "age_s": None, "loop": None, "down": None,
                          "detail": None}
    loop: dict[str, Any] = {}
    try:
        loop = whyheld.client_loop(ts)
        out["client_loop"] = {k: loop[k] for k in out["client_loop"]}
    except Exception as exc:  # noqa: BLE001 - a doctor reports what it cannot read
        problems.append(f"client loop state unreadable: {type(exc).__name__}: {exc}")
    problems += _processes(out, version, commit)
    problems += _claude_cgroups(out, root)
    out["vendors"] = vendor_lines(os.environ) if vendors else None
    out["guard_unknown"] = None
    if out["db_exists"] and out["schema_version"]:
        problems += _guard_unknown(out, path)
    out["order_waits"] = None
    out["stalls"] = None
    out["owner_waits"] = None
    out["gh_reads"] = None
    out["final_read_failing"] = None
    out["local_tests"] = None
    out["gh_repos"] = None
    out["gh_repo_errors"] = None
    if out["db_exists"] and out["schema_version"]:
        problems += _waits(out, path, loop, ts)
        problems += _stalls(out, path, root, loop, ts)
        problems += _gh_reads(out, path, ts)
        problems += _read_failing(out, path)
        problems += _local_tests(out, path, root, ts)
        problems += _gh_repos(out, path)
        problems += _gh_repo_errors(out, path)
    out["problems"] = problems
    return out


def vendor_lines(env: Mapping[str, str]) -> list[dict[str, Any]]:
    """Per known vendor (docs/vendors.md): whether this install can run it, its CLI, whether
    `PATH` has it and where. The `--version` line only for a vendor this install runs, through
    the scrubbed environment every CLI call gets and a short timeout; a CLI not available yet
    is never executed. Never a problem: an install uses the vendors its orders name"""
    from . import sessions, vendors

    clean = sessions._base_env(env)  # noqa: SLF001 - the one scrub of every CLI call
    out: list[dict[str, Any]] = []
    for name in vendors.KNOWN:
        cli = vendors.CLI[name]
        path = shutil.which(cli, path=env.get("PATH", ""))
        line: dict[str, Any] = {"name": name, "available": vendors.enabled(name), "cli": cli,
                                "found": path is not None, "path": path, "version": None}
        if line["available"] and path is not None:
            v = vendors.get(name)
            line["version"] = v.version(clean)
            line.update(v.doctor(clean))
        out.append(line)
    return out


def _guard_unknown(out: dict[str, Any], path: Any) -> list[str]:
    """`guard_unknown`: orders whose push guard could not look (its git killed or timed out)
    `prepush.UNKNOWN_REPORT_AFTER` ticks or more in a row, a problem line each; never raised"""
    try:
        conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=LOCK_WAIT_S)
    except sqlite3.Error as exc:
        return [f"guard streaks unreadable: {type(exc).__name__}: {exc}"]
    try:
        rows = conn.execute("SELECT key, value FROM meta WHERE key LIKE"
                            " 'supervisor/%/guard_unknown' ORDER BY key").fetchall()
    except sqlite3.Error as exc:
        return [f"guard streaks unreadable: {type(exc).__name__}: {exc}"]
    finally:
        conn.close()
    found, problems = [], []
    for k, raw in rows:
        try:
            rec = json.loads(raw)
            count = int(rec["count"])
        except (TypeError, ValueError, KeyError):
            continue
        if count < prepush.UNKNOWN_REPORT_AFTER:
            continue
        oid = k.split("/")[1]
        found.append({"order_id": oid, "count": count, "since": rec.get("since"),
                      "detail": rec.get("detail")})
        problems.append(f"order {oid}: the push guard could not read its clone's git config"
                        f" for {count} ticks in a row (git killed or timed out: "
                        f"{str(rec.get('detail'))[:120]}); nothing is held, the guard keeps"
                        " retrying: check git on that clone")
    out["guard_unknown"] = found
    return problems


def _claude_cgroups(out: dict[str, Any], root: Path) -> list[str]:
    """`claude_in_units`: the `claude` processes inside a cluster unit's cgroup;
    `claude_unscoped`: the last unscoped `--bg` call from a unit. A problem line each"""
    found, unreadable = units.scan_claude()
    out["claude_in_units"] = found
    out["proc_unreadable"] = unreadable
    out["claude_unscoped"] = units.unscoped_record(root)
    problems = [units.describe_in_unit(p) for p in found]
    if unreadable:
        problems.append(units.describe_unreadable(unreadable))
    out["hook_fallback"] = _hook_fallback(root)
    if out["hook_fallback"]["last_day"]:
        problems.append(f"{out['hook_fallback']['last_day']} PreToolUse call(s) in the last day"
                        " were answered by an install from before the explicit-allow hook"
                        " protocol (its exit 0 taken as allow): upgrade to this commit")
    rec = out["claude_unscoped"]
    if rec:
        problems.append(f"a claude --bg call ran inside {rec.get('unit')}.service without a"
                        f" scope of its own ({rec.get('reason')}): a daemon it started dies"
                        f" with that unit")
    return problems


def _hook_fallback(root: Path) -> dict[str, Any]:
    """`hook_fallback` (additive): PreToolUse calls of sessions composed by this code that an
    older install answered (`harness.fail_closed`): `{last_day, last}`"""
    import time

    try:
        stamps = [float(x) for x in (root / "run" / harness.FALLBACK_FILE).read_text().split()
                  if x.strip().isdigit()]
    except OSError:
        stamps = []
    now = time.time()
    return {"last_day": sum(1 for t in stamps if now - t < 86400),
            "last": max(stamps) if stamps else None}


def _processes(out: dict[str, Any], version: str, commit: str | None) -> list[str]:
    """`processes`: the live records (`procs.listed`); a problem line for each that runs other
    code than the installed package. Never raised"""
    try:
        found = procs.listed()
    except Exception as exc:  # noqa: BLE001 - a doctor reports what it cannot read
        out["processes"] = None
        return [f"process records unreadable: {type(exc).__name__}: {exc}"]
    rows = []
    problems = []
    for p in found:
        old = procs.stale(p, version, commit)
        rows.append({k: p[k] for k in ("kind", "pid", "version", "commit", "started_at")}
                    | {"stale": old})
        if old:
            problems.append(
                f"{p['kind']} (pid {p['pid']}) runs {procs.short(p['commit'], p['version'])},"
                f" installed is {procs.short(commit, version)}: restart it")
    out["processes"] = rows
    return problems


#: Seconds a doctor waits for a locked store before reporting it
LOCK_WAIT_S = 2.0


def _store(out: dict[str, Any], path: Any, expected: list[str], ts: float) -> list[str]:
    """Fill the store's fields of `out` (read-only); the problems found, never raised"""
    problems: list[str] = []
    try:
        conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=LOCK_WAIT_S)
    except sqlite3.Error as exc:
        return [f"store unreadable: {type(exc).__name__}: {exc}"]
    try:
        v = schema.version(conn)
        out["schema_version"] = v
        have = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index'")}
        out["indexes"]["missing"] = [n for n in expected if n not in have]
        if v != schema.SCHEMA_VERSION:
            problems.append(f"store schema {v}, this cluster runs {schema.SCHEMA_VERSION}")
        if out["indexes"]["missing"]:
            problems.append(f"missing indexes: {', '.join(out['indexes']['missing'])}")
        if v:
            row = conn.execute("SELECT value FROM meta WHERE key = 'as_of'").fetchone()
            raw = None if row is None else row[0]
            try:
                last = None if raw is None else float(raw)
            except (TypeError, ValueError):
                problems.append(f"meta as_of is not a time: {str(raw)[:40]!r}")
                last = None
            out["supervisor"] = {"last_tick": last, "age_s": _age(last, ts)}
    except sqlite3.Error as exc:  # corrupt, not a database, locked past the wait
        problems.append(f"store unreadable: {type(exc).__name__}: {exc}")
    finally:
        conn.close()
    return problems


def _waits(out: dict[str, Any], path: Any, loop: dict[str, Any], ts: float) -> list[str]:
    """`order_waits`: orders held at `finishing` by another order for `wait_minutes` or longer
    (`graph.long_waits`, read-only), one problem line each; never raised"""
    from .inbox import wait_threshold_s

    try:
        conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=LOCK_WAIT_S)
    except sqlite3.Error as exc:
        return [f"order waits unreadable: {type(exc).__name__}: {exc}"]
    conn.row_factory = sqlite3.Row
    try:
        waits = graph.long_waits(conn, wait_threshold_s(loop), now=ts)
    except Exception as exc:  # noqa: BLE001 - a doctor reports what it cannot read
        return [f"order waits unreadable: {type(exc).__name__}: {exc}"]
    finally:
        conn.close()
    out["order_waits"] = [{k: w[k] for k in ("order_id", "project", "title", "since",
                                             "waited_s", "minutes", "on", "edges", "detail")}
                          for w in waits]
    return [w["detail"] for w in waits]


def _format_activity(act: Mapping[str, Any], now: float) -> str:
    """Concise non-secret phase summary for stall diagnostic lines"""
    phase = str(act.get("phase") or "")
    if not phase:
        return ""
    parts: list[str] = []
    tool = act.get("active_tool")
    tool_since = act.get("active_tool_since")
    if phase == "running_tool" and isinstance(tool, str) and tool:
        if isinstance(tool_since, int | float) and not isinstance(tool_since, bool):
            tool_m = int(max(0.0, now - float(tool_since)) // 60)
            parts.append(f"phase running_tool: {tool} {tool_m}m")
        else:
            parts.append(f"phase running_tool: {tool}")
    else:
        parts.append(f"phase {phase}")
    last_prog = act.get("last_progress_at")
    if isinstance(last_prog, int | float) and not isinstance(last_prog, bool):
        silent_m = int(max(0.0, now - float(last_prog)) // 60)
        if phase != "running_tool" or tool_since is None:
            parts.append(f"silent {silent_m}m")
    recoveries = act.get("silent_recoveries")
    if isinstance(recoveries, int) and not isinstance(recoveries, bool) and recoveries > 0:
        parts.append(f"recoveries {recoveries}")
    return ", ".join(parts)


def _enrich_stall_activity(conn: sqlite3.Connection, root: Path,
                           found: list[dict[str, Any]], ts: float) -> None:
    """Attach safe live holder phase metadata to stalled orders' sessions and diagnostic lines"""
    if not found:
        return
    marks = ", ".join("?" for _ in qs.LIVE_SESSION)
    for s in found:
        oid = s["order_id"]
        order = conn.execute("SELECT cluster_id FROM orders WHERE order_id = ?", (oid,)).fetchone()
        if order is None:
            continue
        cid = order["cluster_id"]
        rows = conn.execute(
            f"SELECT * FROM sessions WHERE order_id = ? AND state IN ({marks})"
            " ORDER BY created_at", (oid, *qs.LIVE_SESSION)).fetchall()
        by_sid: dict[str, tuple[sqlite3.Row, dict[str, Any] | None]] = {}
        for row in rows:
            vendor = row["vendor"] if "vendor" in row.keys() else "claude"
            act = None
            if vendor == "agy":
                from .vendors import agy

                act = agy.session_activity(root, cid, row["session_id"])
            by_sid[row["session_id"]] = (row, act)
        wait_sids: set[str] = set()
        for w in s.get("waiting_on") or []:
            sid = w.get("session_id")
            if isinstance(sid, str):
                wait_sids.add(sid)
                if sid in by_sid and by_sid[sid][1] is not None:
                    w["activity"] = by_sid[sid][1]
        diag_sessions: list[dict[str, Any]] = []
        diag_parts: list[str] = []
        for sid, (row, act) in by_sid.items():
            if act is None:
                continue
            if row["state"] != "working" and act["phase"] == "idle" and sid not in wait_sids:
                continue
            since = row["last_hook_at"] or row["last_turn_at"] or row["created_at"]
            age_m = int(max(0.0, ts - float(since)) // 60) if since is not None else 0
            phase_text = _format_activity(act, ts)
            diag_sessions.append({
                "session_id": sid, "role": row["role"], "state": row["state"],
                "minutes": age_m, "activity": act,
            })
            diag_parts.append(f"{sid} ({row['state']} {age_m}m, {phase_text})")
        if diag_sessions:
            s["sessions"] = diag_sessions
            s["detail"] = f"{s['detail']}; sessions: {', '.join(diag_parts)}"


def _stalls(out: dict[str, Any], path: Any, root: Path, loop: dict[str, Any],
            ts: float) -> list[str]:
    """`stalls`: live orders, not paused, with no progress for `stall_minutes` of unpaused
    time, each with what it waits on (`stalls.stalls`, read-only), one problem line each;
    never raised"""
    try:
        conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=LOCK_WAIT_S)
    except sqlite3.Error as exc:
        return [f"stalls unreadable: {type(exc).__name__}: {exc}"]
    conn.row_factory = sqlite3.Row
    try:
        found = stalls.stalls(conn, stalls.threshold_s(loop), now=ts)
        _enrich_stall_activity(conn, root, found, ts)
        owners = stalls.owner_waits(conn, ts)
    except Exception as exc:  # noqa: BLE001 - a doctor reports what it cannot read
        return [f"stalls unreadable: {type(exc).__name__}: {exc}"]
    finally:
        conn.close()
    out["stalls"] = found
    out["owner_waits"] = owners
    return [f"stalled: {s['detail']}" for s in found]


def _gh_reads(out: dict[str, Any], path: Any, ts: float) -> list[str]:
    """`gh_reads`: the supervisor's reads of final PRs in the last hour by state and trigger
    (`ghreads.summary`, read-only); never raised"""
    try:
        conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=LOCK_WAIT_S)
    except sqlite3.Error as exc:
        return [f"gh reads unreadable: {type(exc).__name__}: {exc}"]
    try:
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (ghreads.KEY,)).fetchone()
    except sqlite3.Error as exc:
        return [f"gh reads unreadable: {type(exc).__name__}: {exc}"]
    finally:
        conn.close()
    out["gh_reads"] = ghreads.summary(None if row is None else row[0], ts)
    return []


def _read_failing(out: dict[str, Any], path: Any) -> list[str]:
    """`final_read_failing`: orders whose final PR read has failed in a row for
    `queue.READ_FAIL_REPORT_S` or longer (meta `queue/<id>/final_read`), a problem line each,
    until a read answers; never raised"""
    try:
        conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=LOCK_WAIT_S)
    except sqlite3.Error as exc:
        return [f"final PR reads unreadable: {type(exc).__name__}: {exc}"]
    try:
        rows = conn.execute("SELECT key, value FROM meta WHERE key LIKE 'queue/%/final_read'"
                            " ORDER BY key").fetchall()
    except sqlite3.Error as exc:
        return [f"final PR reads unreadable: {type(exc).__name__}: {exc}"]
    finally:
        conn.close()
    found, problems = [], []
    for k, raw in rows:
        try:
            rec = json.loads(raw)
            if not (rec.get("reported") and int(rec.get("fails") or 0)):
                continue
        except (TypeError, ValueError, AttributeError):
            continue
        oid = k.split("/")[1]
        found.append({"order_id": oid, "pr": rec.get("pr"), "state": rec.get("state"),
                      "since": rec.get("failing_since"), "fails": rec.get("fails"),
                      "error": rec.get("error")})
        problems.append(f"order {oid}: reading its PR #{rec.get('pr')} to the default branch"
                        f" has failed {rec.get('fails')} times in a row since"
                        f" {rec.get('failing_since')} ({str(rec.get('error'))[:120]}); a merge"
                        " or close is not seen until it reads again: check gh access")
    out["final_read_failing"] = found
    return problems


def _local_tests(out: dict[str, Any], path: Any, root: Path, ts: float) -> list[str]:
    """`local_tests`: active or `ci_timeout`-paused local test runs on live orders with
    `local_tests` enabled (bounded log tail, CLI doctor only, read-only); never raised"""
    try:
        conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=LOCK_WAIT_S)
    except sqlite3.Error as exc:
        return [f"local tests unreadable: {type(exc).__name__}: {exc}"]
    conn.row_factory = sqlite3.Row
    found: list[dict[str, Any]] = []
    problems: list[str] = []
    try:
        rows = conn.execute("SELECT key, value FROM meta WHERE key LIKE 'queue/%/local_tests'"
                            " ORDER BY key").fetchall()
        for k, raw in rows:
            try:
                enabled = bool(json.loads(raw))
            except (TypeError, ValueError):
                continue
            if not enabled:
                continue
            oid = k.split("/")[1]
            order = conn.execute("SELECT state FROM orders WHERE order_id = ?", (oid,)).fetchone()
            if order is None or order["state"] not in ("starting", "running", "paused",
                                                       "finishing"):
                continue
            active = qs.get(conn, qs.key(oid, "tests"))
            paused = qs.ci_timeout_prs(conn, oid)
            if not active and not paused:
                continue
            run = qs.local_test_run(conn, oid, now=ts, cluster_home=root)
            if run is None:
                continue
            found.append({"order_id": oid, **run})
            if paused or run["state"] in ("timeout", "red"):
                elapsed = (f" ({int(run['elapsed_s'])}s)"
                           if run.get("elapsed_s") is not None else "")
                last_line = next((ln.strip() for ln in reversed(run["tail"].splitlines())
                                  if ln.strip()), "")
                suffix = f": {last_line[:160]}" if last_line else ""
                problems.append(
                    f"order {oid}: PR #{run['pr']} local tests {run['state']}{elapsed}{suffix}")
    except Exception as exc:  # noqa: BLE001 - a doctor reports what it cannot read
        return [f"local tests unreadable: {type(exc).__name__}: {exc}"]
    finally:
        conn.close()
    out["local_tests"] = found
    return problems


#: Seconds one read-only `gh` probe in `doctor` may take (bounded, no retry loop)
GH_TIMEOUT_S = 10.0
#: GitHub GraphQL error substring when `gh` cannot resolve a repository under the active identity
REPO_RESOLVE_ERROR = "Could not resolve to a Repository"


def _one_line(text: str, fallback: str, limit: int = 200) -> str:
    flat = " ".join(ln.strip() for ln in text.splitlines() if ln.strip())
    return flat[:limit] if flat else fallback


def _run_gh(argv: list[str], env: Mapping[str, str], timeout: float = GH_TIMEOUT_S
            ) -> tuple[int, str, str]:
    """Run one read-only `gh` command with a bounded timeout; never raises"""
    try:
        p = subprocess.run(["gh", *argv], capture_output=True, text=True, env=dict(env),
                           timeout=timeout)
    except FileNotFoundError:
        return 127, "", "gh not found on PATH"
    except subprocess.TimeoutExpired:
        return 124, "", f"timed out after {int(timeout)} s"
    except OSError as exc:
        return 126, "", str(exc)[:200]
    return p.returncode, p.stdout, p.stderr


def _gh_user(env: Mapping[str, str], timeout: float = GH_TIMEOUT_S
             ) -> tuple[str | None, str | None]:
    """The authenticated `gh` login from `gh api user` `(login, error)`; never raises"""
    code, stdout, stderr = _run_gh(["api", "user"], env, timeout=timeout)
    if code != 0:
        return None, _one_line(stderr or stdout, f"exited {code}")
    try:
        data = json.loads(stdout)
    except ValueError:
        return None, "gh api user returned non-JSON"
    login = data.get("login") if isinstance(data, dict) else None
    if isinstance(login, str) and login:
        return login, None
    return None, "gh api user returned no login"


def _gh_repos(out: dict[str, Any], path: Any) -> list[str]:
    """`gh_repos`: check `gh repo view <repo>` for every distinct repo with an open
    (non-terminal) order under `ghcmd.env()` and a short timeout. On failure, query
    `gh api user` and report both repo and user as a problem line; never raised"""
    try:
        conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=LOCK_WAIT_S)
    except sqlite3.Error as exc:
        return [f"open order repos unreadable: {type(exc).__name__}: {exc}"]
    try:
        marks = ", ".join("?" for _ in graph.TERMINAL_ORDER)
        rows = conn.execute(
            f"SELECT DISTINCT repo FROM orders WHERE state NOT IN ({marks}) ORDER BY repo",
            graph.TERMINAL_ORDER).fetchall()
    except sqlite3.Error as exc:
        return [f"open order repos unreadable: {type(exc).__name__}: {exc}"]
    finally:
        conn.close()
    repos = [r[0] for r in rows if isinstance(r[0], str) and r[0]]
    found: list[dict[str, Any]] = []
    problems: list[str] = []
    if not repos:
        out["gh_repos"] = found
        return problems
    env = ghcmd.env()
    user_checked = False
    gh_user: str | None = None
    gh_user_err: str | None = None
    for repo in repos:
        if repo.startswith("-") or not ghcmd._REPO.match(repo):  # noqa: SLF001
            code, stdout, stderr = 1, "", f"bad repository name {repo!r}"
        else:
            code, stdout, stderr = _run_gh(["repo", "view", repo, "--json", "nameWithOwner"], env)
        if code == 0:
            found.append({"repo": repo, "ok": True, "user": None, "error": None})
            continue
        err = _one_line(stderr or stdout, f"exited {code}")
        if not user_checked:
            gh_user, gh_user_err = _gh_user(env)
            user_checked = True
        entry: dict[str, Any] = {"repo": repo, "ok": False, "user": gh_user, "error": err}
        if gh_user is None and gh_user_err:
            entry["user_error"] = gh_user_err
        found.append(entry)
        if gh_user is not None:
            problems.append(
                f"gh cannot access repo {repo} as user {gh_user} ({err}):"
                " check GH_CONFIG_DIR / gh auth")
        else:
            why = (f"gh user unknown: {gh_user_err}" if gh_user_err == err
                   else f"gh user unknown: {gh_user_err}; {err}")
            problems.append(f"gh cannot access repo {repo} ({why}): check GH_CONFIG_DIR / gh auth")
    out["gh_repos"] = found
    return problems


def _gh_repo_errors(out: dict[str, Any], path: Any) -> list[str]:
    """`gh_repo_errors`: `queue_error` events at stage `gh` whose error mentions
    `Could not resolve to a Repository` on open orders (deduplicated per order/repo);
    never raised"""
    try:
        conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=LOCK_WAIT_S)
    except sqlite3.Error as exc:
        return [f"gh queue errors unreadable: {type(exc).__name__}: {exc}"]
    try:
        marks = ", ".join("?" for _ in graph.TERMINAL_ORDER)
        rows = conn.execute(
            "SELECT e.order_id, o.repo, e.ts, e.payload FROM events e"
            " LEFT JOIN orders o ON o.order_id = e.order_id"
            f" WHERE e.type = 'queue_error' AND (o.state IS NULL OR o.state NOT IN ({marks}))"
            " ORDER BY e.id",
            graph.TERMINAL_ORDER).fetchall()
    except sqlite3.Error as exc:
        return [f"gh queue errors unreadable: {type(exc).__name__}: {exc}"]
    finally:
        conn.close()
    grouped: dict[tuple[str | None, str | None], dict[str, Any]] = {}
    for oid, repo, ev_ts, raw in rows:
        try:
            payload = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict) or payload.get("stage") != "gh":
            continue
        err = payload.get("error")
        if not isinstance(err, str) or REPO_RESOLVE_ERROR not in err:
            continue
        k = (oid, repo)
        entry = grouped.get(k)
        if entry is None:
            grouped[k] = {"order_id": oid, "repo": repo, "count": 1,
                          "last_ts": ev_ts, "error": err}
        else:
            entry["count"] += 1
            entry["last_ts"] = ev_ts
            entry["error"] = err
    found = list(grouped.values())
    problems: list[str] = []
    for item in found:
        oid, repo = item["order_id"], item["repo"]
        if oid and repo:
            label = f"order {oid} ({repo})"
        elif oid:
            label = f"order {oid}"
        elif repo:
            label = f"repo {repo}"
        else:
            label = "merge queue"
        err_line = _one_line(item["error"], REPO_RESOLVE_ERROR, limit=160)
        problems.append(f"{label}: gh queue_error ({item['count']}x): {err_line}")
    out["gh_repo_errors"] = found
    return problems


def _when(age: float | None) -> str:
    return "never" if age is None else f"{age:.0f} s ago"


def render(r: dict[str, Any]) -> str:
    idx = r["indexes"]
    lines = [
        f"home        {r['home']}",
        f"store       {r['db_path']}" + ("" if r["db_exists"] else " (missing)"),
        f"schema      {r['schema_version'] if r['schema_version'] is not None else '-'}"
        f" (this cluster: {r['schema_expected']})",
        "indexes     -" if idx["missing"] is None else
        f"indexes     {len(idx['expected']) - len(idx['missing'])}/{len(idx['expected'])}"
        + (f", missing: {', '.join(idx['missing'])}" if idx["missing"] else ""),
        f"version     {r['version']}" + (f" ({r['commit']})" if r["commit"] else ""),
        f"supervisor  last tick {_when(r['supervisor']['age_s'])}",
        f"client loop {r['client_loop']['loop'] or '-'},"
        f" last tick {_when(r['client_loop']['age_s'])}",
    ]
    lines += [f"process     {p['kind']} pid {p['pid']}"
              f" ({procs.short(p['commit'], p['version'])})" + (" STALE" if p["stale"] else "")
              for p in r.get("processes") or []]
    lines += [f"vendor      {v['name']}: " + (
        f"{v['cli']} {v['version'] or '(no version)'}" + (
            f" (verified {v['verified_version']}; self-test {v['selftest']})"
            if "selftest" in v else "") if v["available"] and v["found"]
        else f"{v['cli']} not on PATH" if v["available"]
        else "not available yet" + (f" ({v['cli']} at {v['path']})" if v["found"] else ""))
        for v in r.get("vendors") or []]
    for t in r.get("local_tests") or []:
        elapsed = f" {int(t['elapsed_s'])}s" if t.get("elapsed_s") is not None else ""
        lines.append(f"local tests {t['order_id']} PR #{t['pr']} {qs.short(t.get('sha'))}"
                     f" {t['state']}{elapsed}")
        for tl in (t.get("tail") or "").splitlines():
            lines.append(f"            {tl}")
    lines += [f"problem: {p}" for p in r["problems"]] or ["no problems found"]
    return "\n".join(lines)


def main(verb: str, argv: list[str]) -> int:
    """`cluster doctor [--json] [--no-vendors]`"""
    as_json = "--json" in argv
    with_vendors = "--no-vendors" not in argv
    rest = [a for a in argv if a not in ("--json", "--no-vendors")]
    if rest in (["-h"], ["--help"]):
        print(__doc__)
        return 0
    if rest:
        boundary.emit({"ok": False, "error": "bad_args",
                       "detail": f"cluster doctor takes only --json and --no-vendors, not"
                                 f" {rest[0]!r}"}, as_json)
        return boundary.BAD_ARGS
    return boundary.guarded(lambda: doctor(vendors=with_vendors), as_json, render)

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
