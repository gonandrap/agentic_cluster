"""Step 14: `cluster ui`, the read-only status page (design 5)"""

import http.client
import json
import re
import shlex
import shutil
import socket
import sqlite3
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import rows

from cluster import db, status
from cluster.cli import main as cli_main
from cluster.ui import graph_read, server, snapshot, store

NOW = 1_800_000_000.0
SECRET = "SECRET-MARKER"  # planted in every column the UI must never show


def insert(conn: sqlite3.Connection, table: str, **cols: Any) -> None:
    with db.write(conn):
        names = ", ".join(cols)
        marks = ", ".join("?" for _ in cols)
        conn.execute(f"INSERT INTO {table} ({names}) VALUES ({marks})", tuple(cols.values()))


def order(conn: sqlite3.Connection, order_id: str, state: str, project: str = "p",
          created_at: float = NOW - 3600, **extra: Any) -> None:
    insert(conn, "orders", order_id=order_id, cluster_id=f"k-{order_id[2:]}", args_hash="h",
           project=project, repo="o/r", kind="work", title=extra.pop("title", f"title {order_id}"),
           brief=f"{SECRET} brief", ci_timeout_min=45, default_branch="main", state=state,
           test_cmd=f"{SECRET} test", created_at=created_at,
           updated_at=extra.pop("updated_at", created_at), **extra)


def session(conn: sqlite3.Connection, session_id: str, order_id: str, role: str, state: str,
            task_id: str | None = None, **extra: Any) -> None:
    insert(conn, "sessions", session_id=session_id, name=f"{order_id}-{role}-{session_id}",
           order_id=order_id, task_id=task_id, role=role, state=state,
           cwd=f"/tmp/{SECRET}", settings_path=f"/tmp/{SECRET}.json",
           transcript_path=f"/tmp/{SECRET}.jsonl", created_at=NOW - 3000, **extra)


def set_as_of(conn: sqlite3.Connection, when: float) -> None:
    with db.write(conn):
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('as_of', ?)", (str(when),))


def build_rich(conn: sqlite3.Connection) -> None:
    """One running cluster with a lead, workers, tasks in several states, edges, questions,
    internal PRs; one ready for main; one held; one failed; and some events"""
    set_as_of(conn, NOW - 10)
    order(conn, "o-run", "running", released_at=NOW - 3500, lead_respawns=1)
    session(conn, "s-lead", "o-run", "lead", "idle", start_context=17_500, last_wake_calls=2,
            last_wake_reads=122_000, last_turn_at=NOW - 60, last_hook_at=NOW - 30,
            waiting_since=NOW - 30,
            usage=json.dumps({"input": 6, "cache_read": 122_528, "cache_write": 1_614,
                              "output": 184}))
    for tid, state, pr, delivered, title in (
            ("t-a", "integrated", 11, NOW - 2000, "API change"),
            ("t-b", "in_queue", 12, NOW - 900, "callers"),
            ("t-c", "in_queue", 13, NOW - 600, "docs"),
            ("t-d", "asking", None, None, "x" * 300),
            ("t-e", "pending", None, None, "after callers")):
        insert(conn, "tasks", task_id=tid, order_id="o-run", kind="work", title=title,
               brief=f"{SECRET} task brief", state=state, branch=f"work/k-run/{tid}",
               asked_from="running" if state == "asking" else None, pr=pr,
               delivered_at=delivered, created_at=NOW - 3000 + ord(tid[-1]),
               updated_at=NOW - 100)
    session(conn, "s-w1", "o-run", "worker", "working", task_id="t-b", start_context=21_000,
            last_wake_calls=1, last_wake_reads=30_000, last_hook_at=NOW - 2000,
            stalled_at=NOW - 200, usage=json.dumps({"input": 3, "cache_read": 29_000,
                                                    "cache_write": 900, "output": 50}))
    session(conn, "s-w2", "o-run", "worker", "parked", task_id="t-d", start_context=19_000)
    for number, task_id, state, ci, review in ((11, "t-a", "merged", "green", "pass"),
                                               (12, "t-b", "open", "pending", "assigned"),
                                               (13, "t-c", "open", "red", "none")):
        insert(conn, "prs", order_id="o-run", number=number, task_id=task_id,
               base="cluster/k-run", head_sha="abc", ci_state=ci, review_state=review,
               state=state, url=f"https://example.invalid/pr/{number}", test_state="green",
               review_notes=f"{SECRET} notes", created_at=NOW - 900, updated_at=NOW - 50)
    for eid, kind, frm, to, state, reason, paths in (
            ("e-1", "observed", "t-b", "t-a", "active", None, ["src/api.py"]),
            ("e-2", "declared", "t-e", "t-b", "active", None, []),
            ("e-3", "observed", "t-c", "t-x", "dropped", "target_dead", ["README.md"])):
        insert(conn, "edges", edge_id=eid, project="p", kind=kind, from_type="task",
               from_id=frm, to_type="task", to_id=to, paths=json.dumps(paths), state=state,
               reason=reason, created_at=NOW - 500)
    insert(conn, "questions", question_id="q-client", order_id="o-run",
           asker_session_id="s-lead", owner="client", level=2, text="Which API version?",
           state="open", answer=f"{SECRET} answer", created_at=NOW - 400)
    insert(conn, "questions", question_id="q-lead", order_id="o-run",
           asker_session_id="s-w2", owner="s-lead", level=1, text="Rename it?",
           state="claimed", deadline=NOW + 120, claimed_by="s-lead", claimed_at=NOW - 180,
           created_at=NOW - 300)
    insert(conn, "messages", order_id="o-run", sender="client", body=f"{SECRET} message",
           created_at=NOW - 100)

    order(conn, "o-ready", "ready_for_main", created_at=NOW - 7200, main_pr=40,
          updated_at=NOW - 120)
    order(conn, "o-held", "held", created_at=NOW - 60)
    order(conn, "o-held2", "held", created_at=NOW - 30)
    order(conn, "o-fail", "failed", created_at=NOW - 9000, reason="lead_lost",
          updated_at=NOW - 5000)
    order(conn, "o-old", "merged", created_at=NOW - 900_000, updated_at=NOW - 800_000)
    order(conn, "o-pause", "paused", project="q", paused_at=NOW - 50)
    with db.write(conn):
        from cluster import events
        events.append(conn, "session", project="p", order_id="o-run", cluster_id="k-run",
                      ts=NOW - 20, session_id="s-lead", transcript_path=f"/x/{SECRET}",
                      state="idle")
        events.append(conn, "learning", project="p", order_id="o-run", cluster_id="k-run",
                      ts=NOW - 10, session_id="s-w1", text="y" * 500)
        events.append(conn, "ready_for_main", project="p", order_id="o-ready",
                      cluster_id="k-ready", ts=NOW - 120, pr=40, head_sha="abc",
                      url="https://example.invalid/pr/40")


def snap(cluster_home: Path) -> dict[str, Any]:
    conn = store.open_readonly(cluster_home / "cluster.db")
    try:
        return snapshot.snapshot(conn, NOW, cluster_home)
    finally:
        if conn is not None:
            conn.close()


def contains(big: Any, small: Any, where: str = "$") -> None:
    """Every key and value of `small` is in `big` (lists: same length, element-wise)"""
    if isinstance(small, dict):
        assert isinstance(big, dict), where
        for k, v in small.items():
            assert k in big, f"{where}.{k} missing"
            contains(big[k], v, f"{where}.{k}")
    elif isinstance(small, list):
        assert isinstance(big, list) and len(big) == len(small), where
        for i, (b, s) in enumerate(zip(big, small, strict=True)):
            contains(b, s, f"{where}[{i}]")
    else:
        assert big == small, f"{where}: {big!r} != {small!r}"


# -- the JSON

def test_no_store_is_an_empty_snapshot_and_creates_nothing(cluster_home):
    out = snap(cluster_home)
    assert out["store"] == "missing" and out["projects"] == {} and out["needs_you"] == []
    assert out["snapshot_at"] == NOW and out["last_reconcile"] is None
    assert not (cluster_home / "cluster.db").exists()


def test_empty_store(conn, cluster_home):
    out = snap(cluster_home)
    assert out["ok"] and out["store"] == "ok" and out["contract"] == 1
    assert out["projects"] == {} and out["needs_you"] == [] and out["events"] == []
    assert out["as_of"] is None and out["reconcile_stale"] is True


@pytest.mark.parametrize("fixture", ["empty", "rich", "held", "failed", "ready"])
def test_matches_status(conn, cluster_home, fixture):
    if fixture == "rich":
        build_rich(conn)
    elif fixture == "held":
        rows.order(conn, "o-1")
        rows.order(conn, "o-2")
        rows.order(conn, "o-3", state="running")
    elif fixture == "failed":
        rows.order(conn, "o-1", state="failed")
    elif fixture == "ready":
        rows.order(conn, "o-1", state="ready_for_main", main_pr=7)
    contains(snap(cluster_home), status.status(conn))


def test_rich_cluster(conn, cluster_home):
    build_rich(conn)
    out = snap(cluster_home)
    assert out["last_reconcile"] == NOW - 10 and out["reconcile_stale"] is False
    p = out["projects"]["p"]
    assert [c["order_id"] for c in p["clusters"]] == ["o-ready", "o-run", "o-held", "o-held2"]
    assert p["live_count"] == 1 and p["cap"] is None
    c = p["clusters"][1]
    assert c["branch"] == "cluster/k-run" and c["lead_respawns"] == 1
    lead = c["sessions"][0]
    assert lead["role"] == "lead" and lead["start_context_target"] == 18_000
    assert lead["usage"] == {"input": 6, "cache_read": 122_528, "cache_write": 1_614,
                             "output": 184}
    assert lead["last_activity"] == NOW - 30 and lead["last_wake_calls"] == 2
    tasks = {t["task_id"]: t for t in c["tasks"]}
    w1 = tasks["t-b"]["sessions"][0]
    assert w1["start_context_target"] == 20_000 and w1["task_title"] == "callers"
    assert (tasks["t-b"]["queue_position"], tasks["t-c"]["queue_position"]) == (1, 2)
    assert tasks["t-a"]["queue_position"] is None
    assert tasks["t-c"]["ci_state"] == "red" and tasks["t-b"]["review_state"] == "assigned"
    assert tasks["t-d"]["asked_from"] == "running" and len(tasks["t-d"]["title"]) <= 120
    assert c["prs"][0]["url"] == "https://example.invalid/pr/11"
    qs = {q["question_id"]: q for q in c["questions"]}
    assert qs["q-lead"]["deadline"] == NOW + 120 and qs["q-lead"]["claimed_by"] == "s-lead"
    graph = p["graph"]
    # e-3 is dropped and names a task that is not open: left out
    assert {(e["edge_id"], e["kind"], e["state"], e["reason"]) for e in graph["edges"]} == {
        ("e-1", "observed", "active", None), ("e-2", "declared", "active", None)}
    assert graph["truncated"] is False
    assert {"t-a", "t-b", "o-run"} <= {n["id"] for n in graph["nodes"]}
    assert [h["order_id"] for h in p["held_orders"]] == ["o-held", "o-held2"] == p["held"]
    assert [f["order_id"] for f in p["finished"]] == ["o-fail"]  # o-old is too old


def test_needs_you_order(conn, cluster_home):
    build_rich(conn)
    needs = snap(cluster_home)["needs_you"]
    assert [(n["kind"], n["order_id"]) for n in needs] == [
        ("question", "o-run"), ("ready_for_main", "o-ready"), ("failed", "o-fail"),
        ("stalled", "o-run"), ("paused", "o-pause")]
    assert needs[0]["question_id"] == "q-client" and needs[1]["main_pr"] == 40
    assert needs[2]["reason"] == "lead_lost" and needs[3]["session_id"] == "s-w1"
    assert needs[0]["answer_command"] == (
        'cluster answer q-client "<your answer>" --command-id answer-q-client')
    assert needs[1]["url"] == "https://example.invalid/pr/40"  # from the ready_for_main event


def test_answer_command_is_the_real_verb(conn, cluster_home, cli):
    build_rich(conn)
    command = snap(cluster_home)["needs_you"][0]["answer_command"]
    argv = [w.replace("<your answer>", "v2") for w in shlex.split(command)]
    assert argv[0] == "cluster"
    code, out = cli(*argv[1:])
    assert code == 0 and out["ok"], out


def test_main_pr_url_from_prs_row(conn, cluster_home):
    rows.order(conn, "o-1", state="ready_for_main", main_pr=7)
    insert(conn, "prs", order_id="o-1", number=7, base="main", state="open",
           url="https://example.invalid/pr/7", created_at=NOW, updated_at=NOW)
    out = snap(cluster_home)
    assert out["projects"]["p"]["clusters"][0]["main_pr_url"] == "https://example.invalid/pr/7"
    assert out["needs_you"][0]["url"] == "https://example.invalid/pr/7"


@pytest.mark.parametrize("url", ["javascript:alert(1)", "http://example.invalid/pr/1",
                                 "//example.invalid/pr/1", "https://x.invalid/a b",
                                 'https://x.invalid/"onmouseover=1', " https://x.invalid/",
                                 "JAVASCRIPT:alert(1)", None])
def test_unsafe_pr_urls_become_null(conn, cluster_home, url):
    rows.order(conn, "o-1", state="ready_for_main", main_pr=7)
    rows.task(conn, "t-1", "in_queue")
    with db.write(conn):
        conn.execute("UPDATE tasks SET pr = 3 WHERE task_id = 't-1'")
    for number in (3, 7):
        insert(conn, "prs", order_id="o-1", number=number, task_id="t-1", base="b",
               state="open", url=url, created_at=NOW, updated_at=NOW)
    c = snap(cluster_home)["projects"]["p"]["clusters"][0]
    assert c["main_pr_url"] is None and c["tasks"][0]["pr_url"] is None
    assert [p["url"] for p in c["prs"]] == [None, None]
    assert snapshot.safe_url(url) is None


def test_ready_for_main_pr_state(conn, cluster_home):
    rows.order(conn, "o-1", state="ready_for_main", main_pr=7)
    c = snap(cluster_home)["projects"]["p"]["clusters"][0]
    assert (c["main_pr"], c["main_pr_state"]) == (7, "open")


def test_held_pushes(conn, cluster_home):
    for oid in ("o-1", "o-2", "o-3"):
        rows.order(conn, oid)
    p = snap(cluster_home)["projects"]["p"]
    assert p["held"] == ["o-1", "o-2", "o-3"] and p["live_count"] == 0
    assert [h["position"] for h in p["held_orders"]] == [1, 2, 3]
    assert snap(cluster_home)["needs_you"] == []


def test_events_tail_drops_transcript_path_and_clips_text(conn, cluster_home):
    build_rich(conn)
    ev = snap(cluster_home)["events"]
    assert [e["type"] for e in ev] == ["ready_for_main", "learning", "session"]
    assert "transcript_path" not in ev[2]["fields"] and len(ev[1]["fields"]["text"]) <= 200


def test_hidden_event_fields_are_dropped_at_any_depth(conn, cluster_home):
    from cluster import events
    with db.write(conn):
        events.append(conn, "cleaned", project="p", order_id="o-1", ts=NOW,
                      removed=["sessions"],
                      detail={"transcript_path": f"/x/{SECRET}",
                              "list": [{"transcript_path": f"/y/{SECRET}", "keep": "z" * 400}]})
    fields = snap(cluster_home)["events"][0]["fields"]
    assert SECRET not in json.dumps(fields)
    assert fields["detail"]["list"][0] == {"keep": "z" * 199 + "…"}
    assert fields["removed"] == ["sessions"]


def test_never_shows_settings_env_briefs_transcripts(conn, cluster_home):
    build_rich(conn)
    text = json.dumps(snap(cluster_home))
    assert SECRET not in text
    for word in ("settings_path", "cwd", "transcript", "brief", "review_notes", "answer",
                 "test_cmd", "env"):
        assert f'"{word}"' not in text, word


def test_target_from_an_installed_bundle(conn, cluster_home):
    bundle = cluster_home / "bundles" / "lean" / "2"
    bundle.mkdir(parents=True)
    (bundle / "manifest.json").write_text(json.dumps(
        {"start_context_target": {"lead": 9000, "worker": 11000}}))
    order(conn, "o-1", "running", bundle="lean@2")
    session(conn, "s-1", "o-1", "lead", "idle")
    session(conn, "s-2", "o-1", "lead", "idle", bundle="missing@1")
    sessions = snap(cluster_home)["projects"]["p"]["clusters"][0]["sessions"]
    assert [s["start_context_target"] for s in sessions] == [9000, 18_000]


def test_graph_read_alone(conn):
    order(conn, "o-1", "running")
    order(conn, "o-2", "merged")
    order(conn, "o-3", "held")
    insert(conn, "edges", edge_id="e-9", project="p", kind="declared", from_type="order",
           from_id="o-3", to_type="order", to_id="o-2", paths="[]", state="active",
           created_at=NOW)
    with db.read(conn):
        g = graph_read.read_graph(conn, "p")
    assert [n["id"] for n in g["nodes"]] == ["o-1", "o-3", "o-2"]  # o-2 named by an edge
    assert g["edges"][0]["from"] == "o-3" and g["edges"][0]["to"] == "o-2"


def test_graph_is_bounded_and_skips_dead_edges(conn):
    order(conn, "o-old", "merged")
    order(conn, "o-1", "running", title="t" * 400)
    for i in range(4):
        insert(conn, "tasks", task_id=f"t-old{i}", order_id="o-old", kind="work", title="x",
               brief="b", state="integrated", created_at=NOW, updated_at=NOW)
        insert(conn, "tasks", task_id=f"t-{i}", order_id="o-1", kind="work", title="y" * 300,
               brief="b", state="running" if i else "failed", created_at=NOW + i,
               updated_at=NOW)

    def edge(eid: str, frm: str, to: str, state: str, at: float = NOW) -> None:
        insert(conn, "edges", edge_id=eid, project="p", kind="observed", from_type="task",
               from_id=frm, to_type="task", to_id=to, paths="[]", state=state,
               reason="target_dead" if state == "dropped" else None, created_at=at)

    with db.write(conn):
        conn.executemany(
            "INSERT INTO edges (edge_id, project, kind, from_type, from_id, to_type, to_id,"
            " paths, state, reason, created_at) VALUES (?, 'p', 'observed', 'task', ?, 'task',"
            " ?, '[]', ?, ?, ?)",
            [(f"e-dead{i}", "t-old1", "t-old0", "dropped", "target_dead", NOW)
             for i in range(5000)]
            + [(f"e-half{i}", "t-1", "t-0", "dropped", "target_dead", NOW) for i in range(50)]
            + [(f"e-gone{i}", "t-old2", "t-old3", "active", None, NOW) for i in range(50)])
    edge("e-live", "t-2", "t-1", "active")
    edge("e-drop", "t-3", "t-2", "dropped")
    edge("e-toold", "t-3", "t-old0", "active")
    with db.read(conn):
        g = graph_read.read_graph(conn, "p")
    kept = {e["edge_id"] for e in g["edges"]}
    assert kept == {"e-live", "e-drop", "e-toold"} and g["truncated"] is False
    assert "t-old0" in {n["id"] for n in g["nodes"]}  # named by an active edge
    assert "t-old1" not in {n["id"] for n in g["nodes"]}
    assert all(len(n["title"]) <= graph_read.TITLE_MAX for n in g["nodes"])

    with db.write(conn):
        conn.executemany(
            "INSERT INTO edges (edge_id, project, kind, from_type, from_id, to_type, to_id,"
            " paths, state, created_at) VALUES (?, 'p', 'observed', 'task', 't-2', 'task',"
            " 't-1', '[]', 'active', ?)",
            [(f"e-many{i}", NOW + 10 + i) for i in range(graph_read.MAX_EDGES + 20)])
    with db.read(conn):
        g = graph_read.read_graph(conn, "p")
    assert len(g["edges"]) == graph_read.MAX_EDGES and g["truncated"] is True
    assert g["edges"][-1]["edge_id"] == f"e-many{graph_read.MAX_EDGES + 19}"  # newest kept
    assert len(json.dumps(g)) < 200_000


# -- the store is read-only

def test_readonly_connection_refuses_writes(conn, cluster_home):
    ro = store.open_readonly(cluster_home / "cluster.db")
    assert ro is not None
    try:
        with pytest.raises(sqlite3.OperationalError):
            ro.execute("INSERT INTO meta (key, value) VALUES ('x', 'y')")
        with pytest.raises(sqlite3.OperationalError):
            ro.execute("CREATE TABLE z (a)")
    finally:
        ro.close()
    assert conn.execute("SELECT COUNT(*) FROM meta WHERE key = 'x'").fetchone()[0] == 0


def test_too_new_store(conn, cluster_home):
    with db.write(conn):
        conn.execute("UPDATE meta SET value = '99' WHERE key = 'schema_version'")
    code, out = server.read_status(cluster_home / "cluster.db", cluster_home)
    assert code == 500 and out["error"] == "schema_too_new"


# -- the page

def test_page_has_no_external_urls():
    html = server.page_html().decode()
    assert not re.search(r"(https?:)?//[a-z0-9.-]+\.[a-z]{2,}", html, re.I)
    assert "<link" not in html and not re.search(r"<script[^>]*\bsrc=", html)
    assert "@import" not in html and "url(" not in html
    assert "api/status" in html  # it reads only the JSON route


def test_page_never_writes_markup_from_strings():
    html = server.page_html().decode()
    for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(",
                 "new Function"):
        assert sink not in html, sink


def test_handler_socket_timeout():
    assert server.Handler.timeout == 30


# -- the server

@pytest.fixture
def running(cluster_home, monkeypatch) -> Iterator[tuple[int, Path]]:
    def no_writable_store(*_a: Any, **_k: Any) -> None:
        raise AssertionError("the UI opened the store read-write")

    srv = server.make_server("127.0.0.1", 0, cluster_home)
    monkeypatch.setattr(db, "connect", no_writable_store)
    server.serve_in_thread(srv)
    try:
        yield srv.server_address[1], cluster_home
    finally:
        srv.shutdown()
        srv.server_close()


def request(port: int, method: str = "GET", path: str = "/api/status",
            host: str | None = None, body: bytes | None = None
            ) -> tuple[int, dict[str, str], bytes]:
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        c.putrequest(method, path, skip_host=True)
        c.putheader("Host", host if host is not None else f"127.0.0.1:{port}")
        if body is not None:
            c.putheader("Content-Length", str(len(body)))
        c.endheaders(body)
        r = c.getresponse()
        return r.status, {k.lower(): v for k, v in r.getheaders()}, r.read()
    finally:
        c.close()


def test_smoke_both_routes(conn, running):
    build_rich(conn)
    conn.close()
    port, _ = running
    code, headers, body = request(port, path="/")
    assert code == 200 and headers["content-type"].startswith("text/html")
    assert "set-cookie" not in headers and "default-src 'none'" in headers[
        "content-security-policy"]
    assert b"cluster" in body
    code, headers, body = request(port)
    assert code == 200 and headers["content-type"].startswith("application/json")
    assert "set-cookie" not in headers
    out = json.loads(body)
    assert out["ok"] and "o-run" in [c["order_id"] for c in out["projects"]["p"]["clusters"]]
    assert {"contract", "as_of", "snapshot_at", "last_reconcile", "projects", "needs_you",
            "events", "store"} <= set(out)
    assert SECRET.encode() not in body


def test_smoke_no_store_is_not_created(running):
    port, home = running
    code, _, body = request(port)
    assert code == 200 and json.loads(body)["store"] == "missing"
    assert not (home / "cluster.db").exists()


@pytest.mark.parametrize("host", ["evil.example:{port}", "127.0.0.1:1", "localhost",
                                  "127.0.0.1", "", "localhost:{port}.evil.example"])
def test_bad_host_is_421(running, host):
    port, _ = running
    code, _, body = request(port, host=host.format(port=port))
    assert code == 421 and json.loads(body)["error"] == "misdirected_request"
    code, _, _ = request(port, path="/", host=host.format(port=port))
    assert code == 421


@pytest.mark.parametrize("host", ["127.0.0.1:{port}", "localhost:{port}",
                                  "LOCALHOST:{port}"])
def test_good_hosts(running, host):
    port, _ = running
    assert request(port, host=host.format(port=port))[0] == 200


def test_missing_host_header_is_421(running):
    port, _ = running
    with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
        s.sendall(b"GET /api/status HTTP/1.0\r\n\r\n")
        reply = b""
        while chunk := s.recv(4096):  # the server closes after a 421
            reply += chunk
    assert reply.startswith(b"HTTP/1.1 421") or reply.startswith(b"HTTP/1.0 421")


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD"])
def test_non_get_is_refused(conn, running, method):
    port, _ = running
    code, headers, _ = request(port, method=method, body=b"{}" if method != "HEAD" else None)
    assert code == 405 and headers["allow"] == "GET"


def test_unknown_route_is_404(running):
    port, _ = running
    assert request(port, path="/api/answer")[0] == 404
    assert request(port, path="/../cluster.db")[0] == 404


# -- the verb

def test_ui_verb_bad_args(capsys):
    assert cli_main(["ui", "--port", "70000"]) == 2
    assert json.loads(capsys.readouterr().out)["error"] == "bad_args"
    assert cli_main(["ui", "--host", "0.0.0.0"]) == 2
    assert "loopback" in json.loads(capsys.readouterr().out)["detail"]


def test_ui_verb_serves_until_interrupted(monkeypatch, capsys):
    served: list[int] = []

    def fake_serve(self: Any) -> None:
        served.append(self.server_address[1])
        raise KeyboardInterrupt

    monkeypatch.setattr(server.ThreadingHTTPServer, "serve_forever", fake_serve)
    assert cli_main(["ui", "--port", "0", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] and out["url"] == f"http://127.0.0.1:{served[0]}/"
    assert out["status"].endswith("/api/status")


def test_reconcile_staleness(conn, cluster_home):
    set_as_of(conn, NOW - 600)
    assert snap(cluster_home)["reconcile_stale"] is True
    set_as_of(conn, time.time())
    assert store.open_readonly(cluster_home / "cluster.db") is not None


def test_a_session_row_adds_no_key_for_per_turn_usage(conn, cluster_home):
    """A Claude session's object is the golden set; an agy one is the same set, its vendor
    telling the UI the per-call numbers are `n/a`"""
    golden = {"session_id", "role", "state", "start_context", "last_wake_calls",
              "last_wake_reads", "usage", "vendor"}
    for vendor in ("claude", "agy"):
        row = conn.execute(
            "SELECT 's-1' AS session_id, 'worker' AS role, 'idle' AS state, ? AS vendor,"
            " NULL AS start_context, NULL AS last_wake_calls, NULL AS last_wake_reads,"
            " NULL AS usage", (vendor,)).fetchone()
        got = status._session(row)
        assert set(got) == golden and got["vendor"] == vendor


def test_the_page_uses_snapshot_metrics_without_vendor_branching():
    html = server.page_html().decode()
    assert "PER_TURN_USAGE" not in html
    for vendor in ("agy", "claude", "codex"):
        assert f'"{vendor}"' not in html and f"'{vendor}'" not in html
    assert "s.metrics" in html and "s.capabilities" in html
    assert '"per_turn"' in html and "cache_write_breakdown" in html


def test_snapshot_exposes_subclusters_and_reads_v3_store_readonly(cluster_home):
    from cluster import report, schema

    # Build a v3 store without role_subclusters / validation_contract columns
    db_path = cluster_home / "cluster.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    raw = sqlite3.connect(db_path)
    for stmt in (*schema.V1, *schema.V2, *schema.V3):
        raw.execute(stmt)
    raw.execute("INSERT INTO meta (key, value) VALUES ('schema_version', '3')")
    raw.execute(
        "INSERT INTO orders (order_id, cluster_id, args_hash, project, repo, kind, title,"
        " brief, ci_timeout_min, default_branch, state, created_at, updated_at)"
        " VALUES ('o-v3', 'k-v3', 'h', 'p', 'o/r', 'work', 'v3 order', 'b', 45, 'main',"
        " 'running', ?, ?)", (NOW - 100, NOW - 50)
    )
    raw.execute(
        "INSERT INTO orders (order_id, cluster_id, args_hash, project, repo, kind, title,"
        " brief, ci_timeout_min, default_branch, state, created_at, updated_at)"
        " VALUES ('o-v3-done', 'k-v3d', 'h2', 'p', 'o/r', 'work', 'v3 done', 'b', 45, 'main',"
        " 'merged', ?, ?)", (NOW - 200, NOW - 10)
    )
    raw.commit()
    raw.close()

    ro = store.open_readonly(db_path)
    assert ro is not None
    try:
        out = snapshot.snapshot(ro, NOW, cluster_home)
        [c] = out["projects"]["p"]["clusters"]
        assert c["role_subclusters"] == {}
        assert c["validation_contract"] == "outer_owns_review"
        [fin] = out["projects"]["p"]["finished"]
        assert fin["role_subclusters"] == {}
        assert fin["validation_contract"] == "outer_owns_review"
        rep = report.report(ro, "o-v3")
        assert rep["role_subclusters"] == {}
        assert rep["validation_contract"] == "outer_owns_review"
    finally:
        ro.close()


def test_snapshot_exposes_configured_role_subclusters(conn, cluster_home):
    order(conn, "o-sub", "running", role_subclusters=json.dumps({"worker": True}))
    out = snap(cluster_home)
    [c] = out["projects"]["p"]["clusters"]
    assert c["role_subclusters"] == {"worker": True}
    assert c["validation_contract"] == "outer_owns_review"


# -- cross-order dependency visibility


def test_graph_read_keeps_active_cross_order_integrated_edges_until_target_merges(conn):
    order(conn, "o-target", "running", created_at=NOW - 4000)
    order(conn, "o-wait", "finishing", created_at=NOW - 3000)
    for tid, oid, state in (
            ("t-t1", "o-target", "integrated"),
            ("t-t2", "o-target", "integrated"),
            ("t-tdead", "o-target", "failed"),
            ("t-w1", "o-wait", "integrated"),
            ("t-wdead", "o-wait", "cancelled")):
        insert(conn, "tasks", task_id=tid, order_id=oid, kind="work", title=f"task {tid}",
               brief="b", state=state, created_at=NOW - 2000, updated_at=NOW - 1000)
    for eid, frm, to, state, paths in (
            ("e-cross", "t-w1", "t-t1", "active", ["src/a.py", "src/b.py"]),
            ("e-intra-int", "t-t2", "t-t1", "active", ["src/c.py"]),
            ("e-dead-to", "t-w1", "t-tdead", "active", ["src/d.py"]),
            ("e-dead-from", "t-wdead", "t-t1", "active", ["src/e.py"]),
            ("e-cross-drop", "t-w1", "t-t1", "dropped", ["src/f.py"])):
        insert(conn, "edges", edge_id=eid, project="p", kind="observed", from_type="task",
               from_id=frm, to_type="task", to_id=to, paths=json.dumps(paths), state=state,
               reason="lead_override" if state == "dropped" else None, created_at=NOW - 500)

    with db.read(conn):
        g = graph_read.read_graph(conn, "p")
    assert [e["edge_id"] for e in g["edges"]] == ["e-cross"]
    edge = g["edges"][0]
    assert edge["level"] == "order"
    assert edge["from_order"] == "o-wait" and edge["to_order"] == "o-target"
    assert edge["paths"] == ["src/a.py", "src/b.py"]
    assert {"o-target", "o-wait", "t-t1", "t-w1"} <= {n["id"] for n in g["nodes"]}

    # Once the target order merges, the cross-order edge between integrated tasks drops out.
    with db.write(conn):
        conn.execute("UPDATE orders SET state = 'merged' WHERE order_id = 'o-target'")
    with db.read(conn):
        g_after = graph_read.read_graph(conn, "p")
    assert g_after["edges"] == []


def test_graph_read_edge_levels_for_intra_task_and_declared_order_edges(conn):
    order(conn, "o-1", "running")
    order(conn, "o-2", "held")
    insert(conn, "tasks", task_id="t-1", order_id="o-1", kind="work", title="t1", brief="b",
           state="running", created_at=NOW - 200, updated_at=NOW - 100)
    insert(conn, "tasks", task_id="t-2", order_id="o-1", kind="work", title="t2", brief="b",
           state="running", created_at=NOW - 150, updated_at=NOW - 100)
    insert(conn, "edges", edge_id="e-task", project="p", kind="observed", from_type="task",
           from_id="t-2", to_type="task", to_id="t-1", paths='["x.py"]', state="active",
           created_at=NOW - 100)
    insert(conn, "edges", edge_id="e-order", project="p", kind="declared", from_type="order",
           from_id="o-2", to_type="order", to_id="o-1", paths="[]", state="active",
           created_at=NOW - 90)
    with db.read(conn):
        by_id = {e["edge_id"]: e for e in graph_read.read_graph(conn, "p")["edges"]}
    assert by_id["e-task"]["level"] == "task"
    assert (by_id["e-task"]["from_order"], by_id["e-task"]["to_order"]) == ("o-1", "o-1")
    assert by_id["e-order"]["level"] == "order"
    assert (by_id["e-order"]["from_order"], by_id["e-order"]["to_order"]) == ("o-2", "o-1")


@pytest.mark.parametrize("pr_url,expected_url", [
    ("https://example.invalid/pr/99", "https://example.invalid/pr/99"),
    ("javascript:alert(1)", None),
])
def test_snapshot_exposes_order_wait_and_blocked_by_orders(
        conn, cluster_home, pr_url, expected_url):
    set_as_of(conn, NOW - 5)
    order(conn, "o-target", "running", title="Target vendor", main_pr=99, created_at=NOW - 4000)
    order(conn, "o-fin", "finishing", title="Finishing phase1", created_at=NOW - 3000,
          updated_at=NOW - 600)
    order(conn, "o-run2", "running", title="Running phase2", created_at=NOW - 2000)
    insert(conn, "prs", order_id="o-target", number=99, base="main", head_sha="abc",
           state="open", url=pr_url, created_at=NOW - 1000, updated_at=NOW - 500)
    for tid, oid in (("t-t1", "o-target"), ("t-f1", "o-fin"), ("t-f2", "o-fin"),
                     ("t-r1", "o-run2")):
        insert(conn, "tasks", task_id=tid, order_id=oid, kind="work", title=f"task {tid}",
               brief="b", state="integrated", created_at=NOW - 1500, updated_at=NOW - 900)
    for eid, frm, to, paths in (
            ("e-1", "t-f1", "t-t1", ["src/b.py", "src/a.py"]),
            ("e-2", "t-f2", "t-t1", ["src/c.py", "src/a.py"]),
            ("e-3", "t-r1", "t-t1", ["src/d.py"])):
        insert(conn, "edges", edge_id=eid, project="p", kind="observed", from_type="task",
               from_id=frm, to_type="task", to_id=to, paths=json.dumps(paths), state="active",
               created_at=NOW - 800)

    out = snap(cluster_home)
    p = out["projects"]["p"]
    by_oid = {c["order_id"]: c for c in p["clusters"]}

    # Finishing order: both order_wait and blocked_by_orders populated, URL sanitized
    fin = by_oid["o-fin"]
    assert fin["order_wait"] is not None
    assert fin["order_wait"]["reason"] == "orders"
    assert fin["order_wait"]["waited_s"] >= 0
    assert fin["order_wait"]["on"] == [{
        "order_id": "o-target", "title": "Target vendor", "state": "running",
        "main_pr": 99, "url": expected_url,
    }]
    assert {e["edge_id"] for e in fin["order_wait"]["edges"]} == {"e-1", "e-2"}
    assert fin["blocked_by_orders"] == [{
        "order_id": "o-target", "title": "Target vendor", "state": "running",
        "main_pr": 99, "url": expected_url, "kinds": ["observed"],
        "paths": ["src/a.py", "src/b.py", "src/c.py"], "edge_count": 2,
    }]

    # Running order: order_wait is None, but blocked_by_orders already surfaces the dependency
    run2 = by_oid["o-run2"]
    assert run2["order_wait"] is None
    assert run2["blocked_by_orders"] == [{
        "order_id": "o-target", "title": "Target vendor", "state": "running",
        "main_pr": 99, "url": expected_url, "kinds": ["observed"],
        "paths": ["src/d.py"], "edge_count": 1,
    }]

    # Target order has no blockers
    assert by_oid["o-target"]["order_wait"] is None
    assert by_oid["o-target"]["blocked_by_orders"] == []

    # Graph keeps all 3 active cross-order edges over integrated tasks
    assert {e["edge_id"] for e in p["graph"]["edges"]} == {"e-1", "e-2", "e-3"}
    assert all(e["level"] == "order" and e["to_order"] == "o-target" for e in p["graph"]["edges"])

    # Once target merges, order_wait and blocked_by_orders clear
    with db.write(conn):
        conn.execute("UPDATE orders SET state = 'merged' WHERE order_id = 'o-target'")
    after = {c["order_id"]: c for c in snap(cluster_home)["projects"]["p"]["clusters"]}
    assert after["o-fin"]["order_wait"] is None and after["o-fin"]["blocked_by_orders"] == []
    assert after["o-run2"]["blocked_by_orders"] == []


def test_page_renders_cross_order_dependencies_safely(conn, cluster_home):
    html = server.page_html().decode()
    for token in ("order_wait", "blocked_by_orders", "from_order", "to_order",
                  "order dependencies", "dur("):
        assert token in html, token
    test_page_has_no_external_urls()
    test_page_never_writes_markup_from_strings()

    node = shutil.which("node")
    if node is None:
        return
    m = re.search(r"<script>\s*(.*?)\s*</script>", html, re.S)
    assert m is not None
    script = m.group(1)

    set_as_of(conn, NOW - 5)
    order(conn, "o-target", "running", title="Target vendor", created_at=NOW - 4000)
    order(conn, "o-fin", "finishing", title="Finishing phase1",
          depends_on=json.dumps(["o-target", "o-earlier"]),
          created_at=NOW - 3000, updated_at=NOW - 125)
    for tid, oid in (("t-t1", "o-target"), ("t-f1", "o-fin")):
        insert(conn, "tasks", task_id=tid, order_id=oid, kind="work", title=f"task {tid}",
               brief="b", state="integrated", created_at=NOW - 1500, updated_at=NOW - 900)
    insert(conn, "edges", edge_id="e-1", project="p", kind="observed", from_type="task",
           from_id="t-f1", to_type="task", to_id="t-t1",
           paths=json.dumps(["src/a.py", "src/b.py"]), state="active", created_at=NOW - 800)

    data = snap(cluster_home)
    harness = r"""
const scriptSrc = process.argv[1];
const snap = JSON.parse(process.argv[2]);
function makeNode(tag, text) {
  return {
    tag: tag || "#text", textContent: text !== undefined ? String(text) : "",
    className: "", attrs: {}, childNodes: [], open: false,
    setAttribute(k, v) { this.attrs[k] = String(v); },
    getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; },
    appendChild(c) { this.childNodes.push(c); return c; },
    addEventListener() {}, querySelector() { return null; }, querySelectorAll() { return []; },
  };
}
const byId = {root: makeNode("div"), asof: makeNode("span"),
              reconcile: makeNode("span"), conn: makeNode("span")};
global.document = {
  getElementById(id) { return byId[id] || null; },
  createElement(tag) { return makeNode(tag); },
  createTextNode(text) { return makeNode("#text", text); },
};
global.fetch = () => Promise.resolve({status: 200, json: () => Promise.resolve(snap)});
global.setTimeout = () => 0;
function textOf(n) {
  if (n.tag === "#text") return n.textContent;
  return (n.textContent || "") + n.childNodes.map(textOf).join("");
}
require("vm").runInThisContext(scriptSrc);
setImmediate(() => setImmediate(() => {
  process.stdout.write(JSON.stringify({conn: textOf(byId.conn), text: textOf(byId.root)}));
}));
"""
    proc = subprocess.run([node, "-e", harness, script, json.dumps(data)],
                          capture_output=True, text=True, check=False, timeout=15)
    assert proc.returncode == 0, f"stderr={proc.stderr}"
    rendered = json.loads(proc.stdout)
    assert rendered["conn"] == ""
    text = rendered["text"]
    assert "waiting on o-target" in text
    assert "blocked by o-target (1 edge)" in text
    assert "after o-earlier" in text
    assert "after o-target" not in text
    assert "no PR yet" in text
    assert "shared paths: src/a.py, src/b.py" in text
    assert "order dependencies:" in text
    assert "o-fin waits on o-target (1 edge: src/a.py, src/b.py)" in text
    assert "[o-fin]" in text and "[o-target]" in text


# -- read-only UI Experiments view (Decision E14)

_EXP_TOP_KEYS = {
    "exp_id", "project", "repo", "title", "state", "base_sha", "winner_arm",
    "created_at", "decided_at", "arm_count", "arms", "latest_judgement",
}
_EXP_ARM_KEYS = {
    "arm_name", "order_id", "state", "vendor", "model", "effort",
    "harness_label", "bundle_ref", "bundle_hash_short", "role_subclusters",
    "validation_contract", "main_pr", "main_pr_url", "usd_total", "usd_complete",
    "working_s", "phases_net", "internal_prs", "review_rounds", "first_pass_rate",
    "internal_findings", "ci_red_repairs", "human_escalations", "stalls",
    "guard_refusals", "judge_rank", "judge_mean_score", "external_bugs_total",
    "external_bugs_blocker",
}
_EXP_JUDGEMENT_KEYS = {
    "judgement_id", "state", "judge_vendor", "judge_model", "winner_arm",
    "ranking", "rationale", "created_at",
}

_CANARY_BRIEF = "CANARY-BRIEF-SECRET-991"
_CANARY_PROMPT = "CANARY-PROMPT-SECRET-992"
_CANARY_NOTES = "CANARY-REVIEW-NOTES-993"
_CANARY_RAW_JSON = "CANARY-RAW-JSON-994"
_CANARY_PATH = "CANARY-HOST-PATH-995"


def _build_n3_experiment(conn: sqlite3.Connection) -> str:
    """Insert an N = 3 v5 experiment with a completed judgement and secret canaries planted in
    briefs, descriptions, review notes, raw_json, transcripts, and host filesystem paths."""
    from cluster import events

    exp_id = "exp-bakeoff-01"
    base_sha = "0123456789abcdef0123456789abcdef01234567"
    long_title = "N-arm bakeoff " + ("T" * 160)
    long_rationale = "Arm alpha delivered zero blockers with clean tests. " + ("R" * 340)

    set_as_of(conn, NOW - 5)
    insert(
        conn,
        "experiments",
        exp_id=exp_id,
        project="p",
        repo="o/r",
        default_branch="main",
        title=long_title,
        brief=f"{_CANARY_BRIEF} shared experiment brief",
        base_sha=base_sha,
        state="decided",
        winner_arm="alpha",
        spec_hash="deadbeef",
        created_at=NOW - 4000,
        released_at=NOW - 3900,
        decided_at=NOW - 100,
        updated_at=NOW - 100,
    )

    arm_specs: list[dict[str, Any]] = [
        {
            "arm_name": "zeta",
            "arm_order": 0,
            "order_id": f"{exp_id}--zeta",
            "state": "ready_for_main",
            "vendor": "agy",
            "model": "gemini-2.5-pro",
            "effort": "high",
            "harness_label": "default@1",
            "bundle_ref": "default@1",
            "bundle_hash": "1111222233334444555566667777888899990000aaaabbbbccccddddeeeeffff",
            "subclusters": {"worker": False},
            "main_pr": 101,
            "pr_url": "https://github.com/o/r/pull/101",
            "usage_model": "gemini-2.5-pro",
            "input_tok": 100_000,
            "output_tok": 10_000,
        },
        {
            "arm_name": "alpha",
            "arm_order": 1,
            "order_id": f"{exp_id}--alpha",
            "state": "ready_for_main",
            "vendor": "claude",
            "model": "claude-opus-4-6",
            "effort": "high",
            "harness_label": "strict-tdd@2",
            "bundle_ref": "strict-tdd@2",
            "bundle_hash": "aaaa1111bbbb2222cccc3333dddd4444eeee5555ffff66667777888899990000",
            "subclusters": {"worker": True, "integrator": True},
            "main_pr": 102,
            "pr_url": "javascript:alert(1)",
            "usage_model": "claude-opus-4-6",
            "input_tok": 200_000,
            "output_tok": 20_000,
        },
        {
            "arm_name": "mid",
            "arm_order": 2,
            "order_id": f"{exp_id}--mid",
            "state": "ready_for_main",
            "vendor": "codex",
            "model": "gpt-5.4",
            "effort": "medium",
            "harness_label": "default@1+codex",
            "bundle_ref": "default@1",
            "bundle_hash": "cccc3333dddd4444eeee5555ffff666600001111222233334444555566667777",
            "subclusters": {},
            "main_pr": 103,
            "pr_url": None,  # falls back to ready_for_main event URL
            "usage_model": "gpt-5.4",
            "input_tok": 150_000,
            "output_tok": 15_000,
        },
    ]

    for spec in arm_specs:
        oid = spec["order_id"]
        cid = f"k-{spec['arm_name']}"
        insert(
            conn,
            "orders",
            order_id=oid,
            cluster_id=cid,
            args_hash=f"h-{spec['arm_name']}",
            project="p",
            repo="o/r",
            kind="feature",
            title=f"{long_title} [{spec['arm_name']}]",
            brief=f"{_CANARY_BRIEF} order brief for {oid}",
            ci_timeout_min=45,
            default_branch="main",
            state=spec["state"],
            vendor=spec["vendor"],
            model=spec["model"],
            effort=spec["effort"],
            bundle=spec["bundle_ref"],
            role_subclusters=json.dumps(spec["subclusters"]),
            validation_contract="outer_owns_review",
            experiment_id=exp_id,
            base_sha=base_sha,
            main_pr=spec["main_pr"],
            created_at=NOW - 4000,
            released_at=NOW - 3900,
            updated_at=NOW - 200,
        )
        profile = {
            "vendor": spec["vendor"],
            "model": spec["model"],
            "effort": spec["effort"],
            "bundle": spec["bundle_ref"],
            "harness_label": spec["harness_label"],
            "role_subclusters": spec["subclusters"],
            "validation_contract": "outer_owns_review",
        }
        hspec = {
            "kind": "bundle",
            "label": spec["harness_label"],
            "bundle_ref": spec["bundle_ref"],
            "bundle_name": spec["bundle_ref"].split("@")[0],
            "bundle_version": spec["bundle_ref"].split("@")[1],
            "bundle_hash": spec["bundle_hash"],
            "source": {
                "provider": "bundle",
                "host_path": f"/Users/alice/{_CANARY_PATH}/bundles/{spec['bundle_ref']}",
            },
        }
        insert(
            conn,
            "experiment_arms",
            exp_id=exp_id,
            arm_name=spec["arm_name"],
            arm_order=spec["arm_order"],
            order_id=oid,
            description=f"{_CANARY_PROMPT} description for {spec['arm_name']}",
            profile_json=json.dumps(profile),
            harness_spec_json=json.dumps(hspec),
            diff_stat_json=json.dumps({"files_changed": 4, "insertions": 120, "deletions": 10}),
            created_at=NOW - 4000,
        )
        usage_payload = {
            "input": spec["input_tok"],
            "output": spec["output_tok"],
            "cache_read": 0,
            "cache_write": 0,
            "api_calls": 4,
            "by_model": {
                spec["usage_model"]: {
                    "input": spec["input_tok"],
                    "output": spec["output_tok"],
                    "cache_read": 0,
                    "cache_write": 0,
                    "cache_write_5m": 0,
                    "cache_write_1h": 0,
                    "api_calls": 4,
                }
            },
        }
        insert(
            conn,
            "sessions",
            session_id=f"s-{spec['arm_name']}",
            name=f"{cid}-worker-1",
            order_id=oid,
            role="worker",
            state="ended",
            vendor=spec["vendor"],
            model=spec["model"],
            cwd=f"/var/private/{_CANARY_PATH}/wt/{spec['arm_name']}",
            settings_path=f"/var/private/{_CANARY_PATH}/settings-{spec['arm_name']}.json",
            transcript_path=f"/var/private/{_CANARY_PATH}/tx-{spec['arm_name']}.jsonl",
            usage=json.dumps(usage_payload),
            created_at=NOW - 3800,
            last_turn_at=NOW - 500,
            stopped_at=NOW - 400,
        )
        if spec["pr_url"] is not None:
            insert(
                conn,
                "prs",
                order_id=oid,
                number=spec["main_pr"],
                base="main",
                head_sha="abc123",
                state="open",
                url=spec["pr_url"],
                review_notes=f"{_CANARY_NOTES} main pr review notes",
                created_at=NOW - 300,
                updated_at=NOW - 200,
            )
        # Internal task & PR for arm zeta to exercise internal quality & autonomy metrics
        if spec["arm_name"] == "zeta":
            insert(
                conn,
                "tasks",
                task_id="t-zeta-1",
                order_id=oid,
                kind="work",
                title="zeta task",
                brief=f"{_CANARY_BRIEF} zeta task brief",
                state="integrated",
                branch=f"work/{cid}/t-zeta-1",
                pr=11,
                delivered_at=NOW - 2000,
                created_at=NOW - 3500,
                updated_at=NOW - 1000,
            )
            insert(
                conn,
                "prs",
                order_id=oid,
                number=11,
                task_id="t-zeta-1",
                base=f"cluster/{cid}",
                head_sha="def456",
                ci_state="green",
                review_state="pass",
                state="merged",
                url="https://github.com/o/r/pull/11",
                review_notes=f"{_CANARY_NOTES} internal task pr notes",
                created_at=NOW - 2000,
                updated_at=NOW - 1000,
            )
            insert(
                conn,
                "commands",
                command_id="cmd-rev-zeta-1",
                verb="review",
                issuer="s-rev",
                order_id=oid,
                mode="S",
                args=json.dumps({"pr": 11, "verdict": "fail", "findings": 2}),
                args_hash="ah1",
                state="applied",
                created_at=NOW - 1800,
                applied_at=NOW - 1800,
            )
            insert(
                conn,
                "commands",
                command_id="cmd-rev-zeta-2",
                verb="review",
                issuer="s-rev",
                order_id=oid,
                mode="S",
                args=json.dumps({"pr": 11, "verdict": "pass", "findings": 0}),
                args_hash="ah2",
                state="applied",
                created_at=NOW - 1200,
                applied_at=NOW - 1200,
            )
            insert(
                conn,
                "questions",
                question_id="q-zeta-esc",
                order_id=oid,
                asker_session_id="s-zeta",
                owner="client",
                level=2,
                text="Clarify zeta?",
                state="answered",
                answer=f"{_CANARY_NOTES} secret human answer",
                answered_by="client",
                answered_at=NOW - 2500,
                created_at=NOW - 2800,
            )
            insert(
                conn,
                "messages",
                order_id=oid,
                sender="client",
                body=f"{_CANARY_PROMPT} secret message body",
                created_at=NOW - 2400,
            )
        with db.write(conn):
            events.append(
                conn, "cluster_state", project="p", order_id=oid, cluster_id=cid,
                ts=NOW - 3900, **{"from": "held", "to": "running"},
            )
            events.append(
                conn, "cluster_state", project="p", order_id=oid, cluster_id=cid,
                ts=NOW - 200, **{"from": "running", "to": "ready_for_main"},
            )
            if spec["arm_name"] == "zeta":
                events.append(
                    conn, "stalled", project="p", order_id=oid, cluster_id=cid,
                    ts=NOW - 1500, session_id="s-zeta",
                )
                events.append(
                    conn, "guard_refused", project="p", order_id=oid, cluster_id=cid,
                    ts=NOW - 1400, rule="role_no_edit",
                )
            if spec["arm_name"] == "mid":
                events.append(
                    conn, "ready_for_main", project="p", order_id=oid, cluster_id=cid,
                    ts=NOW - 200, pr=103, head_sha="midsha",
                    url="https://github.com/o/r/pull/103",
                )

    scores_obj = {
        "arms": {
            "alpha": {
                "scores": {
                    "correctness": 5, "completeness": 5, "architecture": 5,
                    "tests": 5, "diff_hygiene": 4,
                },
                "external_bugs": [],
                "summary": f"{_CANARY_PROMPT} alpha summary should not leak",
            },
            "zeta": {
                "scores": {
                    "correctness": 4, "completeness": 4, "architecture": 4,
                    "tests": 4, "diff_hygiene": 4,
                },
                "external_bugs": [
                    {
                        "severity": "minor",
                        "file": f"/Users/alice/{_CANARY_PATH}/zeta.py",
                        "line": 12,
                        "description": f"{_CANARY_NOTES} minor issue description",
                    }
                ],
                "summary": f"{_CANARY_PROMPT} zeta summary should not leak",
            },
            "mid": {
                "scores": {
                    "correctness": 3, "completeness": 3, "architecture": 3,
                    "tests": 3, "diff_hygiene": 3,
                },
                "external_bugs": [
                    {
                        "severity": "blocker",
                        "file": f"/Users/alice/{_CANARY_PATH}/mid.py",
                        "line": 42,
                        "description": f"{_CANARY_NOTES} blocker issue description",
                    },
                    {
                        "severity": "major",
                        "file": f"/Users/alice/{_CANARY_PATH}/mid2.py",
                        "line": 88,
                        "description": f"{_CANARY_NOTES} major issue description",
                    },
                ],
                "summary": f"{_CANARY_PROMPT} mid summary should not leak",
            },
        },
        "ranking": ["alpha", "zeta", "mid"],
        "winner": "alpha",
        "rationale": long_rationale,
    }
    raw_obj = {
        "canary": _CANARY_RAW_JSON,
        "arms": {"A": {"summary": _CANARY_RAW_JSON}},
        "ranking": ["A", "B", "C"],
        "winner": "A",
        "rationale": long_rationale,
    }
    insert(
        conn,
        "experiment_judgements",
        judgement_id="j-01",
        exp_id=exp_id,
        session_id="s-judge-1",
        judge_vendor="claude",
        judge_model="claude-opus-4-6",
        judge_effort="high",
        seed=42,
        label_map_json=json.dumps({"A": "alpha", "B": "zeta", "C": "mid"}),
        state="completed",
        winner_arm="alpha",
        ranking_json=json.dumps(["alpha", "zeta", "mid"]),
        scores_json=json.dumps(scores_obj),
        raw_json=json.dumps(raw_obj),
        created_at=NOW - 150,
        completed_at=NOW - 120,
    )
    return exp_id


def test_api_status_v4_store_returns_empty_experiments(cluster_home):
    from cluster import schema

    # Missing store also includes additive experiments: []
    missing = snap(cluster_home)
    assert missing["experiments"] == []

    # Build an unmigrated v4 store (no experiments tables, no orders.experiment_id / base_sha)
    db_path = cluster_home / "cluster.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    raw = sqlite3.connect(db_path)
    for stmt in (*schema.V1, *schema.V2, *schema.V3, *schema.V4):
        raw.execute(stmt)
    raw.execute("INSERT INTO meta (key, value) VALUES ('schema_version', '4')")
    raw.execute(
        "INSERT INTO orders (order_id, cluster_id, args_hash, project, repo, kind, title,"
        " brief, ci_timeout_min, default_branch, state, created_at, updated_at)"
        " VALUES ('o-v4', 'k-v4', 'h', 'p', 'o/r', 'work', 'v4 order', 'b', 45, 'main',"
        " 'running', ?, ?)",
        (NOW - 100, NOW - 50),
    )
    raw.commit()
    raw.close()

    code, out = server.read_status(db_path, cluster_home)
    assert code == 200 and out["ok"] is True and out["contract"] == 1
    assert out["experiments"] == []
    assert [c["order_id"] for c in out["projects"]["p"]["clusters"]] == ["o-v4"]


def test_api_status_v5_n3_experiment_allowlist_and_zero_canary_leaks(conn, running):
    from cluster import exp_report

    exp_id = _build_n3_experiment(conn)
    expected_card = exp_report.build_scorecard(conn, exp_id, cluster_home=running[1], now=NOW)
    conn.close()

    port, home_dir = running
    code, headers, body = request(port, path="/api/status")
    assert code == 200 and headers["content-type"].startswith("application/json")
    out = json.loads(body)
    assert out["ok"] is True and out["contract"] == 1

    # Top-level experiment entry allowlist
    assert len(out["experiments"]) == 1
    exp = out["experiments"][0]
    assert set(exp) == _EXP_TOP_KEYS
    assert exp["exp_id"] == exp_id
    assert exp["project"] == "p" and exp["repo"] == "o/r"
    assert len(exp["title"]) <= snapshot.TITLE_MAX and exp["title"].endswith("…")
    assert exp["state"] == "decided"
    assert exp["base_sha"] == "0123456789ab" and len(exp["base_sha"]) == 12
    assert exp["winner_arm"] == "alpha"
    assert exp["created_at"] == NOW - 4000 and exp["decided_at"] == NOW - 100
    assert exp["arm_count"] == 3

    # Arms ordered strictly by arm_order (zeta=0, alpha=1, mid=2) with exact 29 allowlisted keys
    arms = exp["arms"]
    assert [a["arm_name"] for a in arms] == ["zeta", "alpha", "mid"]
    for a in arms:
        assert set(a) == _EXP_ARM_KEYS

    zeta, alpha, mid = arms
    assert zeta["main_pr"] == 101 and zeta["main_pr_url"] == "https://github.com/o/r/pull/101"
    assert alpha["main_pr"] == 102 and alpha["main_pr_url"] is None  # javascript: sanitized
    assert mid["main_pr"] == 103 and mid["main_pr_url"] == "https://github.com/o/r/pull/103"

    assert zeta["harness_label"] == "default@1" and zeta["bundle_hash_short"] == "111122223333"
    assert alpha["harness_label"] == "strict-tdd@2" and alpha["bundle_hash_short"] == "aaaa1111bbbb"
    assert mid["harness_label"] == "default@1+codex" and mid["bundle_hash_short"] == "cccc3333dddd"
    assert alpha["role_subclusters"] == {"worker": True, "integrator": True}
    assert zeta["validation_contract"] == "outer_owns_review"

    # Consistency with exp_report.build_scorecard() across all 3 arms
    by_name = {a["arm_name"]: a for a in expected_card["arms"]}
    for a in arms:
        ref = by_name[a["arm_name"]]
        assert a["usd_total"] == ref["cost"]["usd_total"] and a["usd_total"] is not None
        assert a["usd_complete"] == ref["cost"]["usd_complete"]
        assert a["internal_prs"] == ref["internal_quality"]["internal_prs"]
        assert a["review_rounds"] == ref["internal_quality"]["review_rounds"]
        assert a["first_pass_rate"] == ref["internal_quality"]["first_pass_rate"]
        assert a["internal_findings"] == ref["internal_quality"]["internal_findings"]
        assert a["ci_red_repairs"] == ref["internal_quality"]["ci_red_repairs"]
        assert a["human_escalations"] == ref["autonomy"]["human_escalations"]
        assert a["stalls"] == ref["autonomy"]["stalls"]["count"]
        assert a["guard_refusals"] == ref["autonomy"]["guard_refusals"]["total"]
        assert set(a["phases_net"]) == set(ref["velocity"]["phases"])

    # Specific operational & external judge assertions
    assert zeta["internal_prs"] == 1 and zeta["review_rounds"] == 2
    assert zeta["internal_findings"] == 2
    assert zeta["human_escalations"] == 1 and zeta["stalls"] == 1 and zeta["guard_refusals"] == 1
    assert [(a["arm_name"], a["judge_rank"], a["judge_mean_score"],
             a["external_bugs_total"], a["external_bugs_blocker"]) for a in arms] == [
        ("zeta", 2, 4.0, 1, 0),
        ("alpha", 1, 4.8, 0, 0),
        ("mid", 3, 3.0, 2, 1),
    ]

    # Latest judgement allowlist & rationale clipping (<= 300 chars)
    lj = exp["latest_judgement"]
    assert lj is not None and set(lj) == _EXP_JUDGEMENT_KEYS
    assert lj["judgement_id"] == "j-01" and lj["state"] == "completed"
    assert lj["judge_vendor"] == "claude" and lj["judge_model"] == "claude-opus-4-6"
    assert lj["winner_arm"] == "alpha" and lj["ranking"] == ["alpha", "zeta", "mid"]
    assert isinstance(lj["rationale"], str)
    assert len(lj["rationale"]) <= 300 and lj["rationale"].endswith("…")
    assert lj["created_at"] == NOW - 150

    # Zero canary leaks and zero host filesystem paths anywhere in the serialized /api/status JSON
    raw_text = body.decode("utf-8")
    for canary in (_CANARY_BRIEF, _CANARY_PROMPT, _CANARY_NOTES, _CANARY_RAW_JSON,
                   _CANARY_PATH, SECRET, "/Users/", "/var/private/", str(home_dir)):
        assert canary not in raw_text, f"canary leaked into /api/status: {canary!r}"

    exp_text = json.dumps(out["experiments"])
    for forbidden_key in ("brief", "review_notes", "raw_json", "label_map", "transcript_path",
                          "settings_path", "cwd", "description", "source", "answer", "summary"):
        assert f'"{forbidden_key}"' not in exp_text, (
            f"forbidden key {forbidden_key!r} in experiments"
        )


def test_page_renders_experiments_section_and_preserves_csp(conn, cluster_home):
    html = server.page_html().decode()
    test_page_has_no_external_urls()
    test_page_never_writes_markup_from_strings()
    test_the_page_uses_snapshot_metrics_without_vendor_branching()
    # Strictly CSP-clean: zero inline on*= event handlers in HTML markup
    markup_only = re.sub(r"<script>.*?</script>", "", html, flags=re.S)
    assert not re.search(r"\bon[a-z]+\s*=", markup_only, re.I)

    node = shutil.which("node")
    if node is None:
        return
    m = re.search(r"<script>\s*(.*?)\s*</script>", html, re.S)
    assert m is not None
    script = m.group(1)

    _build_n3_experiment(conn)
    data = snap(cluster_home)
    harness = r"""
const scriptSrc = process.argv[1];
const snap = JSON.parse(process.argv[2]);
function makeNode(tag, text) {
  return {
    tag: tag || "#text", textContent: text !== undefined ? String(text) : "",
    className: "", attrs: {}, childNodes: [], open: false,
    setAttribute(k, v) { this.attrs[k] = String(v); },
    getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; },
    appendChild(c) { this.childNodes.push(c); return c; },
    addEventListener() {}, querySelector() { return null; }, querySelectorAll() { return []; },
  };
}
const byId = {root: makeNode("div"), asof: makeNode("span"),
              reconcile: makeNode("span"), conn: makeNode("span")};
global.document = {
  getElementById(id) { return byId[id] || null; },
  createElement(tag) { return makeNode(tag); },
  createTextNode(text) { return makeNode("#text", text); },
};
global.fetch = () => Promise.resolve({status: 200, json: () => Promise.resolve(snap)});
global.setTimeout = () => 0;
function textOf(n) {
  if (n.tag === "#text") return n.textContent;
  return (n.textContent || "") + n.childNodes.map(textOf).join("");
}
function findAll(n, pred, out = []) {
  if (pred(n)) out.push(n);
  for (const c of n.childNodes) findAll(c, pred, out);
  return out;
}
require("vm").runInThisContext(scriptSrc);
setImmediate(() => setImmediate(() => {
  const sec = findAll(byId.root, (n) => n.tag === "section" && n.className === "experiments")[0];
  const rows = sec ? findAll(sec, (n) => n.tag === "tr") : [];
  const winners = rows.filter((r) => r.className === "winner").map(textOf);
  const links = sec ? findAll(sec, (n) => n.tag === "a").map(
    (a) => ({href: a.attrs.href, text: textOf(a)})
  ) : [];
  const cmds = sec ? findAll(
    sec, (n) => n.tag === "code" && n.className === "cmd"
  ).map(textOf) : [];
  process.stdout.write(JSON.stringify({
    conn: textOf(byId.conn),
    hasSec: Boolean(sec),
    text: sec ? textOf(sec) : "",
    rowCount: rows.length,
    winners,
    links,
    cmds,
  }));
}));
"""
    proc = subprocess.run([node, "-e", harness, script, json.dumps(data)],
                          capture_output=True, text=True, check=False, timeout=15)
    assert proc.returncode == 0, f"stderr={proc.stderr}"
    rendered = json.loads(proc.stdout)
    assert rendered["conn"] == ""
    assert rendered["hasSec"] is True
    assert rendered["rowCount"] == 4  # 1 header row + 3 arm rows
    assert len(rendered["winners"]) == 1 and "alpha" in rendered["winners"][0]
    assert rendered["links"] == [
        {"href": "https://github.com/o/r/pull/101", "text": "#101"},
        {"href": "https://github.com/o/r/pull/103", "text": "#103"},
    ]
    assert rendered["cmds"] == ["cluster exp report exp-bakeoff-01"]
    text = rendered["text"]
    for expected in (
        "Experiments (1)", "exp-bakeoff-01", "0123456789ab", "3 arms",
        "#1", "#2", "#3", "winner: alpha",
        "default@1", "111122223333", "strict-tdd@2", "aaaa1111bbbb",
        "default@1+codex", "cccc3333dddd",
        "4.80/5", "4.00/5", "3.00/5", "1B",
        "Latest judgement", "j-01", "ranking: #1 alpha > #2 zeta > #3 mid",
        "Arm alpha delivered zero blockers",
    ):
        assert expected in text, expected
    for canary in (_CANARY_BRIEF, _CANARY_PROMPT, _CANARY_NOTES, _CANARY_RAW_JSON, _CANARY_PATH):
        assert canary not in text, canary
