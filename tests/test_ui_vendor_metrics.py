"""Vendor-agnostic UI metrics and capability reporting across Claude, agy, and future vendors."""

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from cluster import db, events, status, telemetry, vendors
from cluster.ui import snapshot, store

NOW = 1_800_000_000.0


def _insert(conn: sqlite3.Connection, table: str, **cols: Any) -> None:
    with db.write(conn):
        names = ", ".join(cols)
        marks = ", ".join("?" for _ in cols)
        conn.execute(f"INSERT INTO {table} ({names}) VALUES ({marks})", tuple(cols.values()))


def _order(conn: sqlite3.Connection, order_id: str, *, vendor: str = "claude") -> None:
    _insert(conn, "orders", order_id=order_id, cluster_id=f"k-{order_id[2:]}", args_hash="h",
            project="p", repo="o/r", kind="work", title=f"title {order_id}", brief="brief",
            ci_timeout_min=45, default_branch="main", state="running", vendor=vendor,
            created_at=NOW - 3600, updated_at=NOW - 3600)


def _task(conn: sqlite3.Connection, task_id: str, order_id: str) -> None:
    _insert(conn, "tasks", task_id=task_id, order_id=order_id, kind="work", title=f"task {task_id}",
            brief="brief", state="running", branch=f"work/k-{order_id[2:]}/{task_id}",
            created_at=NOW - 3000, updated_at=NOW - 100)


def _session(conn: sqlite3.Connection, session_id: str, order_id: str, role: str, *,
             vendor: str = "claude", task_id: str | None = None, **extra: Any) -> None:
    _insert(conn, "sessions", session_id=session_id, name=f"{order_id}-{role}-{session_id}",
            order_id=order_id, task_id=task_id, role=role, state="idle", vendor=vendor,
            cwd="/tmp/wt", settings_path="/tmp/s.json", transcript_path="/tmp/t.jsonl",
            created_at=NOW - 2000, **extra)


def _snap(cluster_home: Path) -> dict[str, Any]:
    ro = store.open_readonly(cluster_home / "cluster.db")
    assert ro is not None
    try:
        return snapshot.snapshot(ro, NOW, cluster_home)
    finally:
        ro.close()


# -- vendor capability abstraction


def test_vendor_reporting_capabilities_for_claude_agy_and_unknown():
    assert vendors.get("claude").reporting_capabilities() == {
        "per_call_usage": True,
        "explicit_cache_write": True,
    }
    assert vendors.get("agy").reporting_capabilities() == {
        "per_call_usage": False,
        "explicit_cache_write": False,
    }
    assert vendors.get("codex").reporting_capabilities() == {
        "per_call_usage": False,
        "explicit_cache_write": False,
    }
    assert vendors.reporting_capabilities(None) == vendors.reporting_capabilities("claude")
    assert vendors.reporting_capabilities("") == vendors.reporting_capabilities("claude")
    for per_turn in ("agy", "codex"):
        assert vendors.reporting_capabilities(per_turn) == {
            "per_call_usage": False,
            "explicit_cache_write": False,
        }
    assert vendors.reporting_capabilities("future-cli") == {
        "per_call_usage": True,
        "explicit_cache_write": False,
    }


# -- direct normalize_usage unit tests


def test_normalize_claude_explicit_cache_and_split():
    raw = {
        "input": 100,
        "cache_read": 8000,
        "cache_write": 1900,
        "cache_write_5m": 1200,
        "cache_write_1h": 700,
        "output": 450,
        "api_calls": 6,
        "context_now": 24_500,
        "by_model": {"claude-sonnet-4-6": {"input": 100, "output": 450}},
    }
    before = dict(raw)
    m = vendors.normalize_usage(
        "claude", raw,
        start_context=21_000, start_context_target=20_000,
        last_wake_calls=2, last_wake_reads=22_000,
        resumes=3, respawns=1,
    )
    assert raw == before  # raw billing buckets never mutated
    assert m == {
        "usage_scope": "session",
        "has_usage": True,
        "uncached_input": 2000,
        "cached_input": 8000,
        "cache_hit_rate": 0.8,
        "output": 450,
        "context_now": 24_500,
        "cache_write_breakdown": {
            "input": 100,
            "cache_write": 1900,
            "cache_write_5m": 1200,
            "cache_write_1h": 700,
        },
        "resumes": 3,
        "respawns": 1,
        "context": {
            "available": True,
            "start": 21_000,
            "target": 20_000,
            "current": 24_500,
            "over_target": True,
        },
        "wake": {
            "mode": "per_call",
            "calls": 2,
            "reads": 22_000,
            "total_calls": 6,
            "turns": None,
            "last_turn_tokens": None,
        },
    }
    assert m["cache_hit_rate"] == telemetry.hit_rate(raw)


def test_normalize_claude_explicit_cache_zero_cw_and_missing_split():
    raw = {"input": 50, "cache_read": 950, "cache_write": 0, "output": 20}
    m = vendors.normalize_usage("claude", raw, start_context=15_000, start_context_target=18_000)
    assert m["uncached_input"] == 50
    assert m["cached_input"] == 950
    assert m["cache_hit_rate"] == 0.95
    assert m["context_now"] is None
    assert m["cache_write_breakdown"] == {
        "input": 50,
        "cache_write": 0,
        "cache_write_5m": None,
        "cache_write_1h": None,
    }
    assert m["context"]["over_target"] is False


def test_normalize_agy_implicit_cache_and_per_turn_usage():
    raw = {
        "input": 1200,
        "cache_read": 48_800,
        "cache_write": 0,
        "output": 350,
        "api_calls": 4,
        "context_now": 18_500,
    }
    m = vendors.normalize_usage(
        "agy", raw,
        start_context=99_999,  # ignored for per-turn vendors
        start_context_target=18_000,
        last_wake_calls=9,     # ignored for per-turn vendors
        last_wake_reads=99_999,
        resumes=5, respawns=0,
    )
    assert m == {
        "usage_scope": "session",
        "has_usage": True,
        "uncached_input": 1200,
        "cached_input": 48_800,
        "cache_hit_rate": 0.976,
        "output": 350,
        "context_now": 18_500,
        "cache_write_breakdown": None,
        "resumes": 5,
        "respawns": 0,
        "context": {
            "available": False,
            "start": None,
            "target": 18_000,
            "current": None,
            "over_target": False,
        },
        "wake": {
            "mode": "per_turn",
            "calls": None,
            "reads": None,
            "total_calls": None,
            "turns": 4,
            "last_turn_tokens": 18_500,
        },
    }


def test_normalize_implicit_cache_vendor_emits_breakdown_when_cache_write_nonzero():
    raw = {"input": 100, "cache_read": 400, "cache_write": 500, "output": 40, "api_calls": 2}
    for vendor in ("agy", "codex", "future-cli"):
        m = vendors.normalize_usage(vendor, raw)
        assert m["uncached_input"] == 600
        assert m["cached_input"] == 400
        assert m["cache_hit_rate"] == 0.4
        assert m["cache_write_breakdown"] == {
            "input": 100,
            "cache_write": 500,
            "cache_write_5m": None,
            "cache_write_1h": None,
        }


def test_normalize_codex_and_unknown_vendor_fallback():
    raw = {
        "input": 400,
        "cache_read": 9600,
        "cache_write": 0,
        "output": 200,
        "api_calls": 3,
        "context_now": 10_200,
    }
    # codex: registered per-turn implicit-cache vendor — multi-call turn sums must never be
    # treated as single-call start_context or trigger over_target
    mc = vendors.normalize_usage(
        "codex", raw,
        start_context=24_000, start_context_target=20_000,
        last_wake_calls=1, last_wake_reads=24_000,
        resumes=1, respawns=0,
    )
    assert mc["has_usage"] is True
    assert mc["uncached_input"] == 400
    assert mc["cached_input"] == 9600
    assert mc["cache_hit_rate"] == 0.96
    assert mc["cache_write_breakdown"] is None
    assert mc["context"] == {
        "available": False,
        "start": None,
        "target": 20_000,
        "current": None,
        "over_target": False,
    }
    assert mc["wake"] == {
        "mode": "per_turn",
        "calls": None,
        "reads": None,
        "total_calls": None,
        "turns": 3,
        "last_turn_tokens": 10_200,
    }

    # unregistered / unknown vendor falls back cleanly without raising
    m = vendors.normalize_usage(
        "unknown-future", raw,
        start_context=10_000, start_context_target=20_000,
        last_wake_calls=1, last_wake_reads=10_000,
        resumes=1, respawns=0,
    )
    assert m["has_usage"] is True
    assert m["uncached_input"] == 400
    assert m["cached_input"] == 9600
    assert m["cache_hit_rate"] == 0.96
    assert m["cache_write_breakdown"] is None
    assert m["context"] == {
        "available": True,
        "start": 10_000,
        "target": 20_000,
        "current": 10_200,
        "over_target": False,
    }
    assert m["wake"] == {
        "mode": "per_call",
        "calls": 1,
        "reads": 10_000,
        "total_calls": 3,
        "turns": None,
        "last_turn_tokens": None,
    }


@pytest.mark.parametrize("raw", [None, {}, {"counted_path": "/x.jsonl"}, {"input": None}])
@pytest.mark.parametrize("vendor", ["claude", "agy", "codex"])
def test_normalize_empty_or_null_usage(vendor, raw):
    m = vendors.normalize_usage(vendor, raw, start_context_target=18_000, resumes=2, respawns=-1)
    assert m["usage_scope"] == "session"
    assert m["has_usage"] is False
    assert m["uncached_input"] is None
    assert m["cached_input"] is None
    assert m["cache_hit_rate"] is None
    assert m["output"] is None
    assert m["context_now"] is None
    assert m["cache_write_breakdown"] is None
    assert m["resumes"] == 2
    assert m["respawns"] == -1
    assert m["context"]["target"] == 18_000
    assert m["context"]["start"] is None
    assert m["context"]["current"] is None
    assert m["context"]["over_target"] is False


def test_normalize_zero_denominator_hit_rate_is_none():
    raw = {"input": 0, "cache_read": 0, "cache_write": 0, "output": 12}
    m = vendors.normalize_usage("claude", raw)
    assert m["has_usage"] is True
    assert m["uncached_input"] == 0
    assert m["cached_input"] == 0
    assert m["cache_hit_rate"] is None
    assert m["output"] == 12


def test_normalize_ignores_booleans_and_negative_values():
    raw = {
        "input": True,
        "cache_read": -5,
        "cache_write": False,
        "output": 10,
        "context_now": True,
        "cache_write_5m": False,
        "cache_write_1h": -1,
    }
    m = vendors.normalize_usage("claude", raw, start_context=True, resumes=False)  # type: ignore[arg-type]
    assert m["uncached_input"] == 0
    assert m["cached_input"] == 0
    assert m["output"] == 10
    assert m["context_now"] is None
    assert m["cache_write_breakdown"] == {
        "input": 0,
        "cache_write": 0,
        "cache_write_5m": None,
        "cache_write_1h": None,
    }
    assert m["context"]["start"] is None
    assert m["resumes"] == 0


# -- end-to-end snapshot tests


def test_snapshot_emits_normalized_metrics_for_claude_agy_and_codex(conn, cluster_home):
    _order(conn, "o-claude", vendor="claude")
    _task(conn, "t-c1", "o-claude")
    claude_usage = {
        "input": 6, "cache_read": 122_528, "cache_write": 1_614,
        "cache_write_5m": 1_000, "cache_write_1h": 614,
        "output": 184, "api_calls": 5, "context_now": 124_332,
        "by_model": {"claude-opus-4-6": {"input": 6, "output": 184, "cache_read": 122_528,
                                         "cache_write": 1_614, "cache_write_5m": 1_000,
                                         "cache_write_1h": 614, "cache_write_unsplit": 0,
                                         "api_calls": 5}},
    }
    _session(conn, "s-c-lead", "o-claude", "lead", vendor="claude",
             start_context=17_500, last_wake_calls=2, last_wake_reads=122_000,
             respawns=0, usage=json.dumps(claude_usage))
    _session(conn, "s-c-empty", "o-claude", "worker", vendor="claude", task_id="t-c1",
             respawns=1, usage=None)

    _order(conn, "o-agy", vendor="agy")
    _task(conn, "t-a1", "o-agy")
    agy_usage = {
        "input": 2_000, "cache_read": 18_000, "cache_write": 0,
        "output": 600, "api_calls": 3, "context_now": 9_400,
    }
    _session(conn, "s-a-lead", "o-agy", "lead", vendor="agy",
             respawns=0, usage=json.dumps(agy_usage))
    _session(conn, "s-a-w1", "o-agy", "worker", vendor="agy", task_id="t-a1",
             respawns=0, usage=None)

    _order(conn, "o-codex", vendor="codex")
    codex_usage = {"input": 500, "cache_read": 4_500, "cache_write": 0, "output": 100,
                   "api_calls": 2, "context_now": 5_100}
    _session(conn, "s-x-lead", "o-codex", "lead", vendor="codex",
             start_context=24_000, last_wake_calls=1, last_wake_reads=24_000,
             usage=json.dumps(codex_usage))

    _order(conn, "o-future", vendor="future-cli")
    future_usage = {"input": 500, "cache_read": 4_500, "cache_write": 0, "output": 100,
                    "api_calls": 2, "context_now": 5_100}
    _session(conn, "s-f-lead", "o-future", "lead", vendor="future-cli",
             start_context=5_000, last_wake_calls=1, last_wake_reads=5_000,
             usage=json.dumps(future_usage))

    with db.write(conn):
        for i in range(3):
            events.append_for_order(conn, "session", "o-claude", ts=NOW - 100 + i,
                                    session_id="s-c-lead", reason="resumed")
        for i in range(2):
            events.append_for_order(conn, "session", "o-agy", ts=NOW - 100 + i,
                                    session_id="s-a-lead", reason="resumed")

    out = _snap(cluster_home)
    clusters = {c["order_id"]: c for c in out["projects"]["p"]["clusters"]}

    # Claude lead: raw usage intact + normalized metrics + explicit cache breakdown + resumes
    c_lead = clusters["o-claude"]["sessions"][0]
    assert c_lead["usage"] == claude_usage  # backward-compatible raw billing buckets untouched
    assert c_lead["start_context"] == 17_500
    assert c_lead["start_context_target"] == 18_000
    assert c_lead["last_wake_calls"] == 2
    assert c_lead["last_wake_reads"] == 122_000
    assert c_lead["resumes"] == 3
    assert c_lead["respawns"] == 0
    assert c_lead["capabilities"] == {"per_call_usage": True, "explicit_cache_write": True}
    assert c_lead["metrics"]["uncached_input"] == 1_620
    assert c_lead["metrics"]["cached_input"] == 122_528
    assert c_lead["metrics"]["cache_hit_rate"] == c_lead["cache_hit_rate"] == 0.987
    assert c_lead["metrics"]["output"] == 184
    assert c_lead["metrics"]["context_now"] == 124_332
    assert c_lead["metrics"]["cache_write_breakdown"] == {
        "input": 6, "cache_write": 1_614, "cache_write_5m": 1_000, "cache_write_1h": 614,
    }
    assert c_lead["metrics"]["usage_scope"] == "session"
    assert c_lead["metrics"]["resumes"] == 3
    assert c_lead["metrics"]["respawns"] == 0
    assert c_lead["metrics"]["context"] == {
        "available": True, "start": 17_500, "target": 18_000,
        "current": 124_332, "over_target": False,
    }
    assert c_lead["metrics"]["wake"] == {
        "mode": "per_call", "calls": 2, "reads": 122_000, "total_calls": 5,
        "turns": None, "last_turn_tokens": None,
    }

    # Claude worker with null usage
    c_empty = clusters["o-claude"]["tasks"][0]["sessions"][0]
    assert c_empty["usage"] is None
    assert c_empty["capabilities"] == {"per_call_usage": True, "explicit_cache_write": True}
    assert c_empty["metrics"]["has_usage"] is False
    assert c_empty["metrics"]["uncached_input"] is None
    assert c_empty["metrics"]["cache_write_breakdown"] is None
    assert c_empty["metrics"]["respawns"] == 1
    assert c_empty["metrics"]["resumes"] == 0
    assert c_empty["metrics"]["context"]["target"] == 20_000

    # agy lead: implicit cache (no breakdown), per-turn wake summary, resumes counted
    a_lead = clusters["o-agy"]["sessions"][0]
    assert a_lead["usage"] == agy_usage
    assert a_lead["capabilities"] == {"per_call_usage": False, "explicit_cache_write": False}
    assert a_lead["metrics"]["uncached_input"] == 2_000
    assert a_lead["metrics"]["cached_input"] == 18_000
    assert a_lead["metrics"]["cache_hit_rate"] == 0.9
    assert a_lead["metrics"]["cache_write_breakdown"] is None
    assert a_lead["metrics"]["context_now"] == 9_400
    assert a_lead["metrics"]["resumes"] == 2
    assert a_lead["metrics"]["context"] == {
        "available": False, "start": None, "target": 18_000,
        "current": None, "over_target": False,
    }
    assert a_lead["metrics"]["wake"] == {
        "mode": "per_turn", "calls": None, "reads": None, "total_calls": None,
        "turns": 3, "last_turn_tokens": 9_400,
    }

    # agy worker with null usage
    a_w1 = clusters["o-agy"]["tasks"][0]["sessions"][0]
    assert a_w1["capabilities"] == {"per_call_usage": False, "explicit_cache_write": False}
    assert a_w1["metrics"]["has_usage"] is False
    assert a_w1["metrics"]["wake"] == {
        "mode": "per_turn", "calls": None, "reads": None, "total_calls": None,
        "turns": None, "last_turn_tokens": None,
    }

    # codex lead: registered per-turn implicit-cache vendor (one transcript entry per turn)
    x_lead = clusters["o-codex"]["sessions"][0]
    assert x_lead["vendor"] == "codex"
    assert x_lead["capabilities"] == {"per_call_usage": False, "explicit_cache_write": False}
    assert x_lead["metrics"]["uncached_input"] == 500
    assert x_lead["metrics"]["cached_input"] == 4_500
    assert x_lead["metrics"]["cache_hit_rate"] == 0.9
    assert x_lead["metrics"]["cache_write_breakdown"] is None
    assert x_lead["metrics"]["context"] == {
        "available": False, "start": None, "target": 18_000,
        "current": None, "over_target": False,
    }
    assert x_lead["metrics"]["wake"] == {
        "mode": "per_turn", "calls": None, "reads": None, "total_calls": None,
        "turns": 2, "last_turn_tokens": 5_100,
    }

    # future-cli lead: unregistered vendor falls back cleanly without raising
    f_lead = clusters["o-future"]["sessions"][0]
    assert f_lead["vendor"] == "future-cli"
    assert f_lead["capabilities"] == {"per_call_usage": True, "explicit_cache_write": False}
    assert f_lead["metrics"]["uncached_input"] == 500
    assert f_lead["metrics"]["cached_input"] == 4_500
    assert f_lead["metrics"]["cache_hit_rate"] == 0.9
    assert f_lead["metrics"]["cache_write_breakdown"] is None
    assert f_lead["metrics"]["context"] == {
        "available": True, "start": 5_000, "target": 18_000,
        "current": 5_100, "over_target": False,
    }
    assert f_lead["metrics"]["wake"]["mode"] == "per_call"

    # snapshot remains a strict superset of `cluster status --json`
    st = status.status(conn)
    for oid, c in clusters.items():
        st_c = next(x for x in st["projects"]["p"]["clusters"] if x["order_id"] == oid)
        for s_snap, s_st in zip(c["sessions"], st_c["sessions"], strict=True):
            for k, v in s_st.items():
                assert s_snap[k] == v, (oid, k)

    # no forbidden UI secret keys introduced by capabilities/metrics
    text = json.dumps(out)
    for word in ("settings_path", "cwd", "transcript", "brief", "review_notes", "answer",
                 "test_cmd", "env"):
        assert f'"{word}"' not in text, word


def test_snapshot_reads_v1_store_without_vendor_column(cluster_home):
    from cluster import schema

    path = cluster_home / "cluster.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    raw_conn = sqlite3.connect(path)
    for stmt in schema.V1:
        raw_conn.execute(stmt)
    raw_conn.execute("INSERT INTO meta (key, value) VALUES ('schema_version', '1')")
    raw_conn.execute(
        "INSERT INTO orders (order_id, cluster_id, args_hash, project, repo, kind, title,"
        " brief, ci_timeout_min, default_branch, state, created_at, updated_at)"
        " VALUES ('o-v1', 'k-v1', 'h', 'p', 'a/b', 'work', 'v1', 'b', 45, 'main', 'running', 1, 1)"
    )
    raw_conn.execute(
        "INSERT INTO sessions (session_id, name, order_id, role, state, created_at, usage)"
        " VALUES ('s-v1', 'k-v1-lead-1', 'o-v1', 'lead', 'idle', 1, ?)",
        (json.dumps({"input": 10, "cache_read": 90, "cache_write": 0, "output": 5}),),
    )
    raw_conn.commit()
    raw_conn.close()

    out = _snap(cluster_home)
    s = out["projects"]["p"]["clusters"][0]["sessions"][0]
    assert s["vendor"] == "claude"
    assert s["capabilities"] == {"per_call_usage": True, "explicit_cache_write": True}
    assert s["metrics"]["uncached_input"] == 10
    assert s["metrics"]["cached_input"] == 90
    assert s["metrics"]["cache_hit_rate"] == 0.9
    assert s["metrics"]["cache_write_breakdown"] == {
        "input": 10, "cache_write": 0, "cache_write_5m": None, "cache_write_1h": None,
    }
