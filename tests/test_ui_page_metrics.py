"""Frontend UI tests for vendor-agnostic session metrics in `src/cluster/ui/page.html`."""

from __future__ import annotations

import json
import re
import shutil
import sqlite3
import subprocess
from pathlib import Path
from typing import Any

import pytest

from cluster import db, events
from cluster.ui import server, snapshot, store

NOW = 1_800_000_000.0

_DOM_HARNESS = r"""
const scriptSrc = process.argv[1];
const snapshot = JSON.parse(process.argv[2]);

function makeNode(tag, text) {
  return {
    tag: tag || "#text",
    textContent: text !== undefined ? String(text) : "",
    className: "",
    attrs: {},
    childNodes: [],
    open: false,
    setAttribute(k, v) { this.attrs[k] = String(v); },
    getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; },
    appendChild(child) { this.childNodes.push(child); return child; },
    addEventListener() {},
    querySelector() { return null; },
    querySelectorAll() { return []; },
  };
}

const byId = {
  root: makeNode("div"),
  asof: makeNode("span"),
  reconcile: makeNode("span"),
  conn: makeNode("span"),
};

global.document = {
  getElementById(id) { return byId[id] || null; },
  createElement(tag) { return makeNode(tag); },
  createTextNode(text) { return makeNode("#text", text); },
};

global.fetch = () => Promise.resolve({
  status: 200,
  json: () => Promise.resolve(snapshot),
});

global.setTimeout = () => 0;

function textOf(node) {
  if (node.tag === "#text") return node.textContent;
  if (node.childNodes.length === 0) return node.textContent || "";
  return (node.textContent || "") + node.childNodes.map(textOf).join("");
}

function findAll(node, pred, out = []) {
  if (pred(node)) out.push(node);
  for (const c of node.childNodes) findAll(c, pred, out);
  return out;
}

const vm = require("vm");
vm.runInThisContext(scriptSrc);

setImmediate(() => {
  setImmediate(() => {
    const tables = findAll(byId.root, (n) => n.tag === "table");
    const parsed = tables.map((tbl) => {
      const headers = findAll(tbl, (n) => n.tag === "th").map(textOf);
      const tbody = findAll(tbl, (n) => n.tag === "tbody")[0];
      const rows = tbody ? tbody.childNodes.map((tr) =>
        tr.childNodes.map((td) => {
          const spans = findAll(td, (n) => n.tag === "span");
          const titled = spans.find((s) => s.attrs.title) || null;
          return {
            label: td.attrs["data-label"] || null,
            text: textOf(td).trim(),
            title: titled ? titled.attrs.title : (td.attrs.title || null),
            classes: spans.map((s) => s.className).filter(Boolean),
          };
        })
      ) : [];
      return { headers, rows };
    });
    const out = {
      conn: textOf(byId.conn).trim(),
      text: textOf(byId.root),
      tables: parsed,
    };
    process.stdout.write(JSON.stringify(out));
  });
});
"""


def _extract_script(html: str) -> str:
    m = re.search(r"<script>\s*(.*?)\s*</script>", html, re.S)
    assert m is not None, "page.html missing inline <script>"
    return m.group(1)


def _render_snapshot(data: dict[str, Any]) -> dict[str, Any]:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not available on PATH")
    script = _extract_script(server.page_html().decode())
    proc = subprocess.run(
        [node, "-e", _DOM_HARNESS, script, json.dumps(data)],
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    assert proc.returncode == 0, f"JS execution failed:\nstdout={proc.stdout}\nstderr={proc.stderr}"
    return json.loads(proc.stdout)


def _make_snapshot(sessions: list[dict[str, Any]], *, vendor: str = "claude") -> dict[str, Any]:
    return {
        "ok": True,
        "contract": 1,
        "store": "ok",
        "snapshot_at": NOW,
        "as_of": NOW - 5,
        "last_reconcile": NOW - 5,
        "reconcile_stale": False,
        "needs_you": [],
        "events": [],
        "projects": {
            "demo": {
                "live_count": 1,
                "cap": 4,
                "held": [],
                "held_orders": [],
                "finished": [],
                "graph": {"nodes": [], "edges": [], "truncated": False},
                "clusters": [
                    {
                        "order_id": "o-1",
                        "cluster_id": "k-1",
                        "title": "Demo cluster",
                        "state": "running",
                        "reason": None,
                        "vendor": vendor,
                        "branch": "cluster/k-1",
                        "default_branch": "main",
                        "main_pr": None,
                        "main_pr_url": None,
                        "main_pr_state": None,
                        "created_at": NOW - 1000,
                        "lead_respawns": 0,
                        "depends_on": [],
                        "questions": [],
                        "tasks": [],
                        "sessions": sessions,
                    }
                ],
            }
        },
    }


def _session_base(session_id: str, *, role: str = "worker", vendor: str = "claude",
                  state: str = "working", **extra: Any) -> dict[str, Any]:
    return {
        "session_id": session_id,
        "role": role,
        "vendor": vendor,
        "state": state,
        "last_activity": NOW - 20,
        "task_id": None,
        "task_title": None,
        "stalled_at": None,
        "waiting_since": None,
        "start_context": None,
        "start_context_target": 20_000,
        "last_wake_calls": None,
        "last_wake_reads": None,
        "usage": None,
        "respawns": 0,
        "resumes": 0,
        **extra,
    }


# -- static invariants


def test_page_has_no_hardcoded_vendor_metric_branching():
    html = server.page_html().decode()
    assert "PER_TURN_USAGE" not in html
    for vendor in ("agy", "claude", "codex"):
        assert f'"{vendor}"' not in html, f"hardcoded vendor literal {vendor!r}"
        assert f"'{vendor}'" not in html, f"hardcoded vendor literal {vendor!r}"
    assert not re.search(r"\bvendor\s*[!=]==?", html), "vendor equality branching found"
    assert '"n/a"' not in html and "'n/a'" not in html
    assert "wake tokens" not in html
    assert "last turn: input" not in html


def test_page_preserves_security_and_zero_dependency_invariants():
    html = server.page_html().decode()
    assert not re.search(r"(https?:)?//[a-z0-9.-]+\.[a-z]{2,}", html, re.I)
    assert "<link" not in html and not re.search(r"<script[^>]*\bsrc=", html)
    for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(",
                 "new Function"):
        assert sink not in html, sink
    assert "api/status" in html


# -- live DOM rendering across vendors & edge cases


def test_a_call_the_harness_refused_shows_on_its_cluster():
    snap = _make_snapshot([])
    out = _render_snapshot(snap)
    assert out["conn"] == "" and "call refused" not in out["text"]
    snap["projects"]["demo"]["clusters"][0]["denied_calls"] = [{
        "reason": "harness_permission_denied", "verb": "complete", "chars": 20_412,
        "at": NOW - 60, "session_id": "s-lead", "role": "lead", "hint": "send <b>shorter</b>"}]
    out = _render_snapshot(snap)
    assert out["conn"] == ""
    for part in ("call refused", "harness_permission_denied", "cluster complete",
                 "20412 characters", "s-lead", "send <b>shorter</b>"):
        assert part in out["text"], part


def test_renders_claude_and_agy_sessions_consistently():
    claude_lead = _session_base(
        "s-lead",
        role="lead",
        vendor="claude",
        state="idle",
        capabilities={"per_call_usage": True, "explicit_cache_write": True},
        metrics={
            "usage_scope": "session",
            "has_usage": True,
            "uncached_input": 1_620,
            "cached_input": 122_528,
            "cache_hit_rate": 0.9869,
            "output": 184,
            "context_now": 124_332,
            "cache_write_breakdown": {
                "input": 6,
                "cache_write": 1_614,
                "cache_write_5m": 1_614,
                "cache_write_1h": 0,
            },
            "resumes": 3,
            "respawns": 0,
            "context": {
                "available": True,
                "start": 17_500,
                "target": 18_000,
                "current": 124_332,
                "over_target": False,
            },
            "wake": {
                "mode": "per_call",
                "calls": 2,
                "reads": 122_000,
                "total_calls": 5,
                "turns": None,
                "last_turn_tokens": None,
            },
        },
    )
    claude_over = _session_base(
        "s-w1",
        role="worker",
        vendor="claude",
        state="working",
        capabilities={"per_call_usage": True, "explicit_cache_write": True},
        metrics={
            "usage_scope": "session",
            "has_usage": True,
            "uncached_input": 903,
            "cached_input": 29_000,
            "cache_hit_rate": 0.9698,
            "output": 50,
            "context_now": 29_953,
            "cache_write_breakdown": {
                "input": 3,
                "cache_write": 900,
                "cache_write_5m": None,
                "cache_write_1h": None,
            },
            "resumes": 1,
            "respawns": 2,
            "context": {
                "available": True,
                "start": 21_000,
                "target": 20_000,
                "current": 29_953,
                "over_target": True,
            },
            "wake": {
                "mode": "per_call",
                "calls": 1,
                "reads": 30_000,
                "total_calls": 1,
                "turns": None,
                "last_turn_tokens": None,
            },
        },
    )
    agy_worker = _session_base(
        "s-agy",
        role="worker",
        vendor="agy",
        state="working",
        capabilities={"per_call_usage": False, "explicit_cache_write": False},
        metrics={
            "usage_scope": "session",
            "has_usage": True,
            "uncached_input": 2_400,
            "cached_input": 45_000,
            "cache_hit_rate": 0.9494,
            "output": 512,
            "context_now": 48_200,
            "cache_write_breakdown": None,
            "resumes": 5,
            "respawns": 0,
            "context": {
                "available": False,
                "start": None,
                "target": 20_000,
                "current": None,
                "over_target": False,
            },
            "wake": {
                "mode": "per_turn",
                "calls": None,
                "reads": None,
                "total_calls": None,
                "turns": 4,
                "last_turn_tokens": 48_200,
            },
        },
    )

    out = _render_snapshot(_make_snapshot([claude_lead, claude_over, agy_worker]))
    assert out["conn"] == ""
    assert len(out["tables"]) == 1
    tbl = out["tables"][0]
    assert tbl["headers"] == [
        "role", "vendor", "state", "last activity", "task", "session",
        "context", "wake", "session miss / hit / hit% / out", "resumes",
    ]
    rows = [{cell["label"]: cell for cell in row} for row in tbl["rows"]]

    # Claude lead
    lead = rows[0]
    assert lead["vendor"]["text"] == "claude"
    assert lead["context"]["text"] == "17.5K / 18.0K"
    assert "over" not in lead["context"]["classes"]
    assert "current: 124332 tokens" in lead["context"]["title"]
    assert lead["wake"]["text"] == "2 calls, 122.0K"
    assert "session total: 5 calls" in lead["wake"]["title"]
    tok = lead["session miss / hit / hit% / out"]
    assert tok["text"] == "1620 / 122.5K / 99% / 184"
    assert "cumulative session usage" in tok["title"]
    assert "last turn" not in tok["title"]
    assert "in 6, cw 1614 (5m: 1614, 1h: 0)" in tok["title"]
    assert lead["resumes"]["text"] == "3"

    # Claude over-target worker + respawns badge + unsplit cache write
    w1 = rows[1]
    assert w1["context"]["text"] == "21.0K / 20.0K"
    assert "over" in w1["context"]["classes"]
    assert w1["wake"]["text"] == "1 call, 30.0K"
    tok1 = w1["session miss / hit / hit% / out"]
    assert "in 3, cw 900" in tok1["title"]
    assert "5m:" not in tok1["title"]
    assert "1" in w1["resumes"]["text"] and "2 respawns" in w1["resumes"]["text"]

    # agy worker: no n/a, no dead cw: 0 noise, per-turn wake summary
    agy = rows[2]
    assert agy["vendor"]["text"] == "agy"
    assert agy["context"]["text"] == "–"
    assert "n/a" not in agy["context"]["text"].lower()
    assert "per-turn" in agy["context"]["title"]
    assert agy["wake"]["text"] == "4 turns, 48.2K last"
    assert "n/a" not in agy["wake"]["text"].lower()
    tok_agy = agy["session miss / hit / hit% / out"]
    assert tok_agy["text"] == "2400 / 45.0K / 95% / 512"
    assert "cumulative session usage" in tok_agy["title"]
    assert "cw" not in tok_agy["title"] and "cache write" not in tok_agy["title"]
    assert agy["resumes"]["text"] == "5"


def test_renders_unknown_vendor_null_usage_and_abandoned_cleanly():
    codex_empty = _session_base(
        "s-codex",
        vendor="codex",
        capabilities={"per_call_usage": True, "explicit_cache_write": False},
        metrics={
            "usage_scope": "session",
            "has_usage": False,
            "uncached_input": None,
            "cached_input": None,
            "cache_hit_rate": None,
            "output": None,
            "context_now": None,
            "cache_write_breakdown": None,
            "resumes": 0,
            "respawns": -1,
            "context": {
                "available": True,
                "start": None,
                "target": 20_000,
                "current": None,
                "over_target": False,
            },
            "wake": {
                "mode": "per_call",
                "calls": None,
                "reads": None,
                "total_calls": None,
                "turns": None,
                "last_turn_tokens": None,
            },
        },
    )
    agy_empty = _session_base(
        "s-agy-empty",
        vendor="agy",
        capabilities={"per_call_usage": False, "explicit_cache_write": False},
        metrics={
            "usage_scope": "session",
            "has_usage": False,
            "uncached_input": None,
            "cached_input": None,
            "cache_hit_rate": None,
            "output": None,
            "context_now": None,
            "cache_write_breakdown": None,
            "resumes": 0,
            "respawns": 1,
            "context": {
                "available": False,
                "start": None,
                "target": 20_000,
                "current": None,
                "over_target": False,
            },
            "wake": {
                "mode": "per_turn",
                "calls": None,
                "reads": None,
                "total_calls": None,
                "turns": None,
                "last_turn_tokens": None,
            },
        },
    )
    # Fallback when `metrics` is absent (only `capabilities` + raw `usage`)
    legacy_fallback = _session_base(
        "s-legacy",
        vendor="future-cli",
        capabilities={"per_call_usage": True, "explicit_cache_write": False},
        start_context=12_000,
        start_context_target=20_000,
        last_wake_calls=3,
        last_wake_reads=15_000,
        usage={"input": 500, "cache_read": 500, "cache_write": 0, "output": 100},
        resumes=2,
        respawns=0,
    )

    out = _render_snapshot(
        _make_snapshot([codex_empty, agy_empty, legacy_fallback], vendor="codex")
    )
    assert out["conn"] == ""
    rows = [{cell["label"]: cell for cell in row} for row in out["tables"][0]["rows"]]

    # codex null usage + abandoned (-1)
    cx = rows[0]
    assert cx["vendor"]["text"] == "codex"
    assert cx["context"]["text"] == "– / 20.0K"
    assert cx["wake"]["text"] == "–"
    assert cx["session miss / hit / hit% / out"]["text"] == "–"
    assert "abandoned" in cx["resumes"]["text"] and "-1" not in cx["resumes"]["text"]

    # agy null usage + 1 respawn singular badge
    ae = rows[1]
    assert ae["context"]["text"] == "–"
    assert ae["wake"]["text"] == "–"
    assert ae["session miss / hit / hit% / out"]["text"] == "–"
    assert "1 respawn" in ae["resumes"]["text"] and "respawns" not in ae["resumes"]["text"]

    # legacy fallback computes normalized metrics cleanly without vendor names
    lg = rows[2]
    assert lg["vendor"]["text"] == "future-cli"
    assert lg["context"]["text"] == "12.0K / 20.0K"
    assert lg["wake"]["text"] == "3 calls, 15.0K"
    assert lg["session miss / hit / hit% / out"]["text"] == "500 / 500 / 50% / 100"
    assert "cw" not in lg["session miss / hit / hit% / out"]["title"]
    assert lg["resumes"]["text"] == "2"


def test_edge_formatting_and_xss_safety():
    zero_hit = _session_base(
        "s-zero",
        vendor="codex",
        capabilities={"per_call_usage": True, "explicit_cache_write": False},
        metrics={
            "usage_scope": "session",
            "has_usage": True,
            "uncached_input": 1_200_000,
            "cached_input": 0,
            "cache_hit_rate": 0.0,
            "output": 42,
            "context_now": 54_000,
            "cache_write_breakdown": {
                "input": 1_000_000,
                "cache_write": 200_000,
                "cache_write_5m": None,
                "cache_write_1h": None,
            },
            "resumes": 0,
            "respawns": 0,
            "context": {
                "available": True,
                "start": None,
                "target": None,
                "current": 54_000,
                "over_target": False,
            },
            "wake": {
                "mode": "per_call",
                "calls": None,
                "reads": None,
                "total_calls": 3,
                "turns": None,
                "last_turn_tokens": None,
            },
        },
    )
    null_rate_and_xss = _session_base(
        "s-<script>alert(1)</script>",
        role="worker<img src=x>",
        vendor="<b>custom</b>",
        task_id="t-1",
        task_title='<svg onload="alert(1)">',
        capabilities={"per_call_usage": False, "explicit_cache_write": False},
        metrics={
            "usage_scope": "session",
            "has_usage": True,
            "uncached_input": 0,
            "cached_input": 0,
            "cache_hit_rate": None,
            "output": 10,
            "context_now": None,
            "cache_write_breakdown": None,
            "resumes": 0,
            "respawns": 0,
            "context": {
                "available": False,
                "start": None,
                "target": None,
                "current": None,
                "over_target": False,
            },
            "wake": {
                "mode": "per_turn",
                "calls": None,
                "reads": None,
                "total_calls": None,
                "turns": 1,
                "last_turn_tokens": None,
            },
        },
    )

    out = _render_snapshot(_make_snapshot([zero_hit, null_rate_and_xss]))
    assert out["conn"] == ""
    rows = [{cell["label"]: cell for cell in row} for row in out["tables"][0]["rows"]]

    # 0% hit rate, 1.2M formatting, current-only context, non-empty breakdown when cw > 0
    z = rows[0]
    assert z["context"]["text"] == "now 54.0K"
    assert z["wake"]["text"] == "–"
    assert "session total: 3 calls" in z["wake"]["title"]
    ztok = z["session miss / hit / hit% / out"]
    assert ztok["text"] == "1.2M / 0 / 0% / 42"
    assert "in 1000000, cw 200000" in ztok["title"]

    # null hit rate (zero denominator), singular "1 turn", and literal text XSS preservation
    x = rows[1]
    assert x["vendor"]["text"] == "<b>custom</b>"
    assert x["role"]["text"] == "worker<img src=x>"
    assert "t-1" in x["task"]["text"] and '<svg onload="alert(1)">' in x["task"]["text"]
    assert x["wake"]["text"] == "1 turn"
    assert x["session miss / hit / hit% / out"]["text"] == "0 / 0 / – / 10"


def test_renders_real_snapshot_end_to_end(conn: sqlite3.Connection, cluster_home: Path):
    """End-to-end: real `snapshot.snapshot()` output rendered by `page.html`'s `<script>`."""
    with db.write(conn):
        conn.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('as_of', ?)", (str(NOW - 5),)
        )
        conn.execute(
            "INSERT INTO orders (order_id, cluster_id, args_hash, project, repo, kind, title,"
            " brief, ci_timeout_min, default_branch, state, vendor, created_at, updated_at)"
            " VALUES ('o-mix', 'k-mix', 'h', 'p', 'o/r', 'work', 'Mixed vendors', 'b', 45,"
            " 'main', 'running', 'claude', ?, ?)",
            (NOW - 1000, NOW - 100),
        )
        conn.execute(
            "INSERT INTO sessions (session_id, name, order_id, role, state, vendor, cwd,"
            " settings_path, transcript_path, start_context, last_wake_calls, last_wake_reads,"
            " usage, respawns, created_at, last_turn_at)"
            " VALUES ('s-cl', 'n1', 'o-mix', 'lead', 'idle', 'claude', '/tmp', '/tmp/s',"
            " '/tmp/t', 17500, 2, 122000, ?, 0, ?, ?)",
            (
                json.dumps(
                    {
                        "input": 6,
                        "cache_read": 122_528,
                        "cache_write": 1_614,
                        "cache_write_5m": 1_614,
                        "cache_write_1h": 0,
                        "output": 184,
                        "api_calls": 5,
                        "context_now": 124_332,
                    }
                ),
                NOW - 900,
                NOW - 20,
            ),
        )
        conn.execute(
            "INSERT INTO sessions (session_id, name, order_id, role, state, vendor, cwd,"
            " settings_path, transcript_path, usage, respawns, created_at, last_turn_at)"
            " VALUES ('s-ag', 'n2', 'o-mix', 'worker', 'working', 'agy', '/tmp', '/tmp/s2',"
            " '/tmp/t2', ?, 0, ?, ?)",
            (
                json.dumps(
                    {
                        "input": 2_400,
                        "cache_read": 45_000,
                        "cache_write": 0,
                        "output": 512,
                        "api_calls": 4,
                        "context_now": 48_200,
                    }
                ),
                NOW - 800,
                NOW - 10,
            ),
        )
        conn.execute(
            "INSERT INTO sessions (session_id, name, order_id, role, state, vendor, cwd,"
            " settings_path, transcript_path, usage, respawns, created_at)"
            " VALUES ('s-empty', 'n3', 'o-mix', 'worker', 'starting', 'codex', '/tmp', '/tmp/s3',"
            " '/tmp/t3', NULL, 0, ?)",
            (NOW - 100,),
        )
        events.append(
            conn, "session", project="p", order_id="o-mix", cluster_id="k-mix",
            ts=NOW - 50, session_id="s-ag", reason="resumed",
        )
        events.append(
            conn, "session", project="p", order_id="o-mix", cluster_id="k-mix",
            ts=NOW - 30, session_id="s-ag", reason="resumed",
        )

    ro = store.open_readonly(cluster_home / "cluster.db")
    assert ro is not None
    try:
        snap = snapshot.snapshot(ro, NOW, cluster_home)
    finally:
        ro.close()

    out = _render_snapshot(snap)
    assert out["conn"] == ""
    rows = [{cell["label"]: cell for cell in row} for row in out["tables"][0]["rows"]]
    by_sid = {r["session"]["text"]: r for r in rows}

    # Claude from real snapshot
    cl = by_sid["s-cl"]
    assert cl["context"]["text"] == "17.5K / 18.0K"
    assert cl["wake"]["text"] == "2 calls, 122.0K"
    assert cl["session miss / hit / hit% / out"]["text"] == "1620 / 122.5K / 99% / 184"
    assert "in 6, cw 1614 (5m: 1614, 1h: 0)" in cl["session miss / hit / hit% / out"]["title"]

    # agy from real snapshot: no n/a, no cw noise, resumes counted from events
    ag = by_sid["s-ag"]
    assert ag["context"]["text"] == "–"
    assert ag["wake"]["text"] == "4 turns, 48.2K last"
    assert ag["session miss / hit / hit% / out"]["text"] == "2400 / 45.0K / 95% / 512"
    assert "cw" not in ag["session miss / hit / hit% / out"]["title"]
    assert ag["resumes"]["text"] == "2"

    # codex null usage from real snapshot (per-turn vendor, same context display as agy)
    em = by_sid["s-empty"]
    assert em["vendor"]["text"] == "codex"
    assert em["context"]["text"] == "–"
    assert em["wake"]["text"] == "–"
    assert em["session miss / hit / hit% / out"]["text"] == "–"
