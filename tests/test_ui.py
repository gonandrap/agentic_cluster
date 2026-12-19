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
    assert out["experiments"] == []
    assert out["snapshot_at"] == NOW and out["last_reconcile"] is None
    assert not (cluster_home / "cluster.db").exists()


def test_empty_store(conn, cluster_home):
    out = snap(cluster_home)
    assert out["ok"] and out["store"] == "ok" and out["contract"] == 1
    assert out["projects"] == {} and out["needs_you"] == [] and out["events"] == []
    assert out["experiments"] == []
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


BUILD = {"version": "0.2.0", "commit": "0123456789abcdef0123456789abcdef01234567",
         "label": "agentic_cluster 0.2.0 (0123456)"}


@pytest.fixture
def built(cluster_home, monkeypatch) -> Iterator[int]:
    """A server whose install is `BUILD`; read once, when the server is made"""
    monkeypatch.setattr(server.build, "info", lambda: BUILD)
    srv = server.make_server("127.0.0.1", 0, cluster_home)
    monkeypatch.setattr(server.build, "info", lambda: {"label": "read again"})
    server.serve_in_thread(srv)
    try:
        yield srv.server_address[1]
    finally:
        srv.shutdown()
        srv.server_close()


def test_status_names_the_build_the_server_runs(conn, built):
    build_rich(conn)
    conn.close()
    code, _, body = request(built)
    out = json.loads(body)
    assert code == 200 and out["ok"] and out["build"] == BUILD


def test_status_names_the_build_with_no_store_and_on_errors(cluster_home, built):
    code, _, body = request(built)
    assert code == 200 and json.loads(body)["build"] == BUILD  # no store yet
    conn = db.connect()
    with db.write(conn):
        conn.execute("UPDATE meta SET value = '99' WHERE key = 'schema_version'")
    conn.close()
    code, _, body = request(built)
    out = json.loads(body)
    assert code == 500 and out["error"] == "schema_too_new" and out["build"] == BUILD


@pytest.mark.parametrize(("body", "shown"), [
    ({"ok": True, "store": "missing", "projects": {}, "build": BUILD}, BUILD["label"]),
    ({"ok": False, "error": "busy", "build": BUILD}, BUILD["label"]),  # errors too
    ({"ok": True, "store": "missing", "projects": {}}, ""),  # an older server: nothing
    ({"ok": True, "store": "missing", "projects": {}, "build": {"label": "<b>x</b>"}},
     "<b>x</b>"),  # text, never markup
])
def test_page_shows_the_build_label_as_text(body, shown):
    html = server.page_html().decode()
    assert '<span id="build"' in html
    node = shutil.which("node")
    if node is None:
        return
    m = re.search(r"<script>\s*(.*?)\s*</script>", html, re.S)
    assert m is not None
    harness = r"""
function makeNode(tag) {
  return {tag: tag, textContent: "", childNodes: [], attrs: {},
          setAttribute(k, v) { this.attrs[k] = String(v); }, appendChild(c) { return c; },
          addEventListener() {}, querySelector() { return null; },
          querySelectorAll() { return []; }};
}
const byId = {root: makeNode("div"), asof: makeNode("span"), reconcile: makeNode("span"),
              conn: makeNode("span"), build: makeNode("span")};
global.document = {getElementById(id) { return byId[id] || null; },
                   createElement: makeNode, createTextNode(t) { return makeNode("#text"); }};
const body = JSON.parse(process.argv[2]);
global.fetch = () => Promise.resolve({status: 200, json: () => Promise.resolve(body)});
global.setTimeout = () => 0;
require("vm").runInThisContext(process.argv[1]);
setImmediate(() => setImmediate(() => process.stdout.write(byId.build.textContent)));
"""
    proc = subprocess.run([node, "-e", harness, m.group(1), json.dumps(body)],
                          capture_output=True, text=True, check=False, timeout=15)
    assert proc.returncode == 0, f"stderr={proc.stderr}"
    assert proc.stdout == shown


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


# -- experiments read-only UI integration (Decision E14)

EXP_KEYS = {
    "exp_id", "project", "repo", "title", "state", "base_sha", "winner_arm",
    "created_at", "decided_at", "arm_count", "arms", "latest_judgement",
}
EXP_ARM_KEYS = {
    "arm_name", "order_id", "state", "vendor", "model", "effort", "harness_label",
    "bundle_ref", "bundle_hash_short", "role_subclusters", "validation_contract",
    "main_pr", "main_pr_url", "usd_total", "usd_complete", "working_s", "phases_net",
    "internal_prs", "review_rounds", "first_pass_rate", "internal_findings",
    "ci_red_repairs", "human_escalations", "stalls", "guard_refusals",
    "judge_rank", "judge_mean_score", "external_bugs_total", "external_bugs_blocker",
}
EXP_JUDGEMENT_KEYS = {
    "judgement_id", "state", "judge_vendor", "judge_model", "winner_arm",
    "ranking", "rationale", "created_at",
}


def _seed_ui_experiments(conn: sqlite3.Connection, tmp_path: Path) -> None:
    """Create a 3-arm judged experiment and a 2-arm unjudged experiment, planting sensitive
    markers in every non-allowlisted column to prove the UI allowlist never leaks them."""
    from cluster import events, experiments, expfile

    sha_full = "abcdef0123456789abcdef0123456789abcdef01"
    spec3 = expfile.parse({
        "exp_id": "exp-3arm",
        "kind": "feature",
        "project": "p",
        "repo": "o/r",
        "default_branch": "main",
        "title": "Bakeoff " + "T" * 150,
        "brief": f"{SECRET} exp3 brief prompt text",
        "test_cmd": f"{SECRET} exp3 test cmd",
        "arms": {
            "base": {
                "vendor": "claude", "model": "claude-sonnet-4-6", "effort": "high",
                "harness_label": "default@1", "subclusters": {"worker": False},
                "description": f"{SECRET} arm desc base",
            },
            "sub": {
                "vendor": "claude", "model": "claude-sonnet-4-6", "effort": "high",
                "harness_label": "default@1+sub", "subclusters": {"worker": True},
                "description": f"{SECRET} arm desc sub",
            },
            "alt": {
                "vendor": "agy", "model": "gemini-2.5-pro", "effort": "high",
                "harness_label": "alt-agy", "subclusters": {"worker": True},
                "description": f"{SECRET} arm desc alt",
            },
        },
    }, tmp_path)
    experiments.push(conn, spec3, base_sha=sha_full, now=NOW - 3000)

    spec2 = expfile.parse({
        "exp_id": "exp-2arm",
        "kind": "investigation",
        "project": "p",
        "repo": "o/r",
        "default_branch": "main",
        "title": "Two Arm Unjudged",
        "brief": f"{SECRET} exp2 brief",
        "test_cmd": f"{SECRET} exp2 test",
        "arms": {
            "left": {"vendor": "claude", "model": "claude-sonnet-4-6"},
            "right": {"vendor": "codex", "model": "gpt-5.4"},
        },
    }, tmp_path)
    experiments.push(conn, spec2, base_sha="9" * 40, now=NOW - 1000)

    usage_sonnet = json.dumps({
        "input": 200_000, "output": 40_000, "cache_read": 500_000,
        "cache_write": 50_000, "cache_write_5m": 50_000, "cache_write_1h": 0, "api_calls": 10,
        "by_model": {"claude-sonnet-4-6": {
            "input": 200_000, "output": 40_000, "cache_read": 500_000,
            "cache_write": 50_000, "cache_write_5m": 50_000, "cache_write_1h": 0,
            "cache_write_unsplit": 0, "api_calls": 10,
        }},
    })
    usage_gemini = json.dumps({
        "input": 100_000, "output": 20_000, "cache_read": 300_000, "cache_write": 0,
        "api_calls": 6,
        "by_model": {"gemini-2.5-pro": {
            "input": 100_000, "output": 20_000, "cache_read": 300_000, "cache_write": 0,
            "cache_write_unsplit": 0, "api_calls": 6,
        }},
    })

    with db.write(conn):
        conn.execute(
            "UPDATE experiments SET state = 'decided', winner_arm = 'sub', decided_at = ?"
            " WHERE exp_id = 'exp-3arm'",
            (NOW - 50,),
        )
        # Plant raw absolute host path in harness_spec_json.source to verify it never leaks
        for arm_name in ("base", "sub", "alt"):
            row = conn.execute(
                "SELECT harness_spec_json FROM experiment_arms"
                " WHERE exp_id = 'exp-3arm' AND arm_name = ?",
                (arm_name,),
            ).fetchone()
            hspec = json.loads(row["harness_spec_json"])
            hspec["source"] = {
                "bundle_dir": f"/Users/host/{SECRET}/bundles/{arm_name}",
                "prompt_file": f"/private/var/{SECRET}/prompt.md",
            }
            conn.execute(
                "UPDATE experiment_arms SET harness_spec_json = ?"
                " WHERE exp_id = 'exp-3arm' AND arm_name = ?",
                (json.dumps(hspec), arm_name),
            )

        arm_configs = [
            ("base", "exp-3arm--base", "claude", "claude-sonnet-4-6", usage_sonnet,
             101, "https://example.invalid/pr/101", 2, 1, 1, 3, 1),
            ("sub", "exp-3arm--sub", "claude", "claude-sonnet-4-6", usage_sonnet,
             102, "javascript:alert(1)", 0, 0, 0, 0, 0),
            ("alt", "exp-3arm--alt", "agy", "gemini-2.5-pro", usage_gemini,
             103, "https://example.invalid/pr/103", 1, 0, 2, 1, 0),
        ]
        for (arm_name, oid, vendor, model, usage_str, pr_num, pr_url,
             esc_n, stall_n, guard_n, findings_n, ci_red_n) in arm_configs:
            t0 = NOW - 3000
            t_rel = t0 + 10
            t_fin = t_rel + 200
            t_ready = t_fin + 20
            conn.execute(
                "UPDATE orders SET created_at = ?, released_at = ?, state = 'ready_for_main',"
                " main_pr = ?, updated_at = ? WHERE order_id = ?",
                (t0, t_rel, pr_num, t_ready, oid),
            )
            events.append_for_order(conn, "cluster_state", oid, ts=t_rel,
                                    **{"from": "held", "to": "starting", "reason": "release"})
            events.append_for_order(conn, "cluster_state", oid, ts=t_rel + 5,
                                    **{"from": "starting", "to": "running", "reason": "started"})
            events.append_for_order(conn, "cluster_state", oid, ts=t_fin,
                                    **{"from": "running", "to": "finishing", "reason": "complete"})
            events.append_for_order(conn, "cluster_state", oid, ts=t_ready,
                                    **{"from": "finishing", "to": "ready_for_main",
                                       "reason": "green"})
            # Main PR row (sub intentionally has an unsafe URL to test safe_url)
            conn.execute(
                "INSERT INTO prs (order_id, number, base, state, url, review_notes,"
                " created_at, updated_at) VALUES (?, ?, 'main', 'open', ?, ?, ?, ?)",
                (oid, pr_num, pr_url, f"{SECRET} main review notes", t_fin, t_ready),
            )
            # Worker session + internal task/PR with sensitive columns
            sid = f"s-w-{arm_name}"
            conn.execute(
                "INSERT INTO sessions (session_id, name, order_id, role, state, usage, model,"
                " vendor, cwd, settings_path, transcript_path, created_at)"
                " VALUES (?, ?, ?, 'worker', 'ended', ?, ?, ?, ?, ?, ?, ?)",
                (sid, f"{oid}-w", oid, usage_str, model, vendor,
                 f"/tmp/{SECRET}/cwd", f"/tmp/{SECRET}/settings.json",
                 f"/tmp/{SECRET}/transcript.jsonl", t_rel + 10),
            )
            tid = f"t-{arm_name}-1"
            ipr = 200 + pr_num
            conn.execute(
                "INSERT INTO tasks (task_id, order_id, kind, title, brief, state, pr,"
                " created_at, updated_at) VALUES (?, ?, 'work', 'task', ?, 'integrated', ?, ?, ?)",
                (tid, oid, f"{SECRET} task prompt brief", ipr, t_rel + 10, t_fin - 5),
            )
            conn.execute(
                "INSERT INTO prs (order_id, number, task_id, base, state, url, review_notes,"
                " created_at, updated_at) VALUES (?, ?, ?, 'cluster/k-x', 'merged',"
                " 'https://example.invalid/pr/internal', ?, ?, ?)",
                (oid, ipr, tid, f"{SECRET} internal review notes", t_rel + 30, t_fin - 5),
            )
            conn.execute(
                "INSERT INTO commands (command_id, verb, issuer, order_id, mode, args, args_hash,"
                " state, created_at, applied_at) VALUES (?, 'review', ?, ?, 'S', ?, 'h',"
                " 'applied', ?, ?)",
                (f"cmd-rev-{arm_name}", sid, oid,
                 json.dumps({"pr": ipr, "verdict": "pass", "findings": findings_n}),
                 t_rel + 50, t_rel + 50),
            )
            conn.execute(
                "INSERT INTO messages (order_id, sender, body, created_at)"
                " VALUES (?, 'lead', ?, ?)",
                (oid, f"{SECRET} prompt message body", t_rel + 12),
            )
            for idx in range(esc_n):
                conn.execute(
                    "INSERT INTO questions (question_id, order_id, asker_session_id, owner,"
                    " level, text, state, answer, answered_by, answered_at, created_at)"
                    " VALUES (?, ?, ?, 'client', 1, 'Need input', 'answered', ?, 'client', ?, ?)",
                    (f"q-e-{arm_name}-{idx}", oid, sid, f"{SECRET} q answer",
                     t_rel + 40 + idx, t_rel + 20 + idx),
                )
            for idx in range(stall_n):
                events.append_for_order(conn, "stalled", oid, ts=t_rel + 60 + idx,
                                        session_id=sid, role="worker", reason="stalled")
            for idx in range(guard_n):
                events.append_for_order(conn, "guard_refused", oid, ts=t_rel + 70 + idx,
                                        rule="outside_tree")
            for idx in range(ci_red_n):
                events.append_for_order(
                    conn, "task_state", oid, ts=t_rel + 35 + idx, task_id=tid, pr=ipr,
                    reason="ci_red", **{"from": "in_queue", "to": "repair"},
                )

        # Judgement for exp-3arm with >300-char rationale and sensitive raw bug notes
        long_rationale = "sub wins clearly on correctness and zero blockers. " + "R" * 400
        scores_doc = {
            "arms": {
                "sub": {
                    "scores": {"correctness": 5, "completeness": 5, "architecture": 5,
                               "tests": 5, "diff_hygiene": 4},
                    "external_bugs": [],
                    "summary": f"{SECRET} private judge summary sub",
                },
                "alt": {
                    "scores": {"correctness": 4, "completeness": 4, "architecture": 4,
                               "tests": 4, "diff_hygiene": 4},
                    "external_bugs": [{"severity": "minor", "file": "a.py", "line": 10,
                                       "description": f"{SECRET} raw bug note alt"}],
                    "summary": f"{SECRET} private judge summary alt",
                },
                "base": {
                    "scores": {"correctness": 3, "completeness": 3, "architecture": 4,
                               "tests": 3, "diff_hygiene": 3},
                    "external_bugs": [
                        {"severity": "blocker", "file": "b.py", "line": 22,
                         "description": f"{SECRET} raw blocker note"},
                        {"severity": "major", "file": "b.py", "line": 44,
                         "description": f"{SECRET} raw major note"},
                    ],
                    "summary": f"{SECRET} private judge summary base",
                },
            },
            "ranking": ["sub", "alt", "base"],
            "winner": "sub",
            "rationale": long_rationale,
        }
        conn.execute(
            "INSERT INTO experiment_judgements (judgement_id, exp_id, session_id, judge_vendor,"
            " judge_model, judge_effort, seed, label_map_json, state, winner_arm, ranking_json,"
            " scores_json, raw_json, error, created_at, completed_at)"
            " VALUES ('j-ui-1', 'exp-3arm', 's-judge', 'claude', 'claude-opus-4-6', 'high', 7,"
            " ?, 'completed', 'sub', ?, ?, ?, ?, ?, ?)",
            (
                json.dumps({"A": "sub", "B": "alt", "C": "base"}),
                json.dumps(["sub", "alt", "base"]),
                json.dumps(scores_doc),
                json.dumps({"raw_secret": f"{SECRET} raw judge payload"}),
                f"{SECRET} judge error",
                NOW - 90,
                NOW - 60,
            ),
        )


def test_v4_store_returns_empty_experiments_readonly(cluster_home):
    from cluster import schema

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
        " 'running', ?, ?)", (NOW - 100, NOW - 50)
    )
    raw.commit()
    raw.close()

    ro = store.open_readonly(db_path)
    assert ro is not None
    try:
        out = snapshot.snapshot(ro, NOW, cluster_home)
        assert out["ok"] is True
        assert out["experiments"] == []
        assert [c["order_id"] for c in out["projects"]["p"]["clusters"]] == ["o-v4"]
    finally:
        ro.close()

    code, http_out = server.read_status(db_path, cluster_home)
    assert code == 200 and http_out["experiments"] == []


def test_snapshot_exposes_allowlisted_n_arm_experiments_and_blocks_secrets(
        conn, cluster_home, tmp_path, running):
    from cluster import exp_report

    set_as_of(conn, NOW - 5)
    _seed_ui_experiments(conn, tmp_path)
    sc3 = exp_report.build_scorecard(conn, "exp-3arm", home_dir=cluster_home, now=NOW)
    out = snap(cluster_home)
    conn.close()

    # Check both direct snapshot and live HTTP /api/status
    port, _ = running
    code, _, body = request(port)
    assert code == 200
    http_out = json.loads(body)

    # Security allowlist invariant: ZERO secret markers or forbidden keys anywhere in /api/status
    for payload_text in (json.dumps(out), body.decode()):
        assert SECRET not in payload_text
        assert "/Users/host/" not in payload_text
        assert "/private/var/" not in payload_text
        for forbidden_key in ("brief", "review_notes", "transcript_path", "settings_path",
                              "raw_json", "label_map", "source", "test_cmd"):
            assert f'"{forbidden_key}"' not in payload_text, forbidden_key

    exps = {e["exp_id"]: e for e in out["experiments"]}
    assert set(exps) == {"exp-3arm", "exp-2arm"}
    assert {e["exp_id"] for e in http_out["experiments"]} == {"exp-3arm", "exp-2arm"}

    # 3-arm judged experiment: exact key allowlist & values matching exp_report.build_scorecard()
    e3 = exps["exp-3arm"]
    assert set(e3) == EXP_KEYS
    assert e3["project"] == "p" and e3["repo"] == "o/r" and e3["state"] == "decided"
    assert e3["winner_arm"] == "sub" and e3["decided_at"] == NOW - 50
    assert e3["arm_count"] == 3
    assert len(e3["title"]) == snapshot.TITLE_MAX and e3["title"].endswith("…")
    assert e3["base_sha"] == "abcdef012345" and len(e3["base_sha"]) == 12
    assert [a["arm_name"] for a in e3["arms"]] == ["base", "sub", "alt"]

    for ui_arm, sc_arm in zip(e3["arms"], sc3["arms"], strict=True):
        assert set(ui_arm) == EXP_ARM_KEYS
        assert ui_arm["order_id"] == sc_arm["order_id"]
        assert ui_arm["state"] == sc_arm["profile"]["state"]
        assert ui_arm["vendor"] == sc_arm["profile"]["vendor"]
        assert ui_arm["model"] == sc_arm["profile"]["model"]
        assert ui_arm["effort"] == sc_arm["profile"]["effort"]
        assert ui_arm["harness_label"] == sc_arm["profile"]["harness_label"]
        assert ui_arm["bundle_ref"] == sc_arm["profile"]["bundle_ref"]
        assert ui_arm["bundle_hash_short"] == sc_arm["profile"]["bundle_hash_short"]
        assert ui_arm["role_subclusters"] == sc_arm["profile"]["role_subclusters"]
        assert ui_arm["validation_contract"] == sc_arm["profile"]["validation_contract"]
        assert ui_arm["main_pr"] == sc_arm["profile"]["main_pr"]
        assert ui_arm["usd_total"] == sc_arm["cost"]["usd_total"]
        assert ui_arm["usd_complete"] == sc_arm["cost"]["usd_complete"]
        assert ui_arm["working_s"] == sc_arm["velocity"]["working_s"]
        assert ui_arm["phases_net"] == sc_arm["velocity"]["phases"]
        assert ui_arm["internal_prs"] == sc_arm["quality"]["internal_prs"]
        assert ui_arm["review_rounds"] == sc_arm["quality"]["review_rounds"]
        assert ui_arm["first_pass_rate"] == sc_arm["quality"]["first_pass_rate"]
        assert ui_arm["internal_findings"] == sc_arm["quality"]["internal_findings"]
        assert ui_arm["ci_red_repairs"] == sc_arm["quality"]["ci_red_repairs"]
        assert ui_arm["human_escalations"] == sc_arm["autonomy"]["human_escalations"]
        assert ui_arm["stalls"] == sc_arm["autonomy"]["stalls"]["count"]
        assert ui_arm["guard_refusals"] == sc_arm["autonomy"]["guard_refusals"]["total"]
        assert ui_arm["judge_rank"] == sc_arm["judge"]["rank"]
        assert ui_arm["judge_mean_score"] == sc_arm["judge"]["rubric"]["mean"]
        assert ui_arm["external_bugs_total"] == sc_arm["judge"]["external_bugs"]["total"]
        assert ui_arm["external_bugs_blocker"] == sc_arm["judge"]["external_bugs"]["blocker"]

    # safe_url enforced on main_pr_url
    by_arm = {a["arm_name"]: a for a in e3["arms"]}
    assert by_arm["base"]["main_pr_url"] == "https://example.invalid/pr/101"
    assert by_arm["sub"]["main_pr_url"] is None  # javascript: URL stripped
    assert by_arm["alt"]["main_pr_url"] == "https://example.invalid/pr/103"
    assert by_arm["sub"]["judge_rank"] == 1 and by_arm["sub"]["judge_mean_score"] == 4.8
    assert by_arm["base"]["judge_rank"] == 3 and by_arm["base"]["external_bugs_blocker"] == 1

    # latest_judgement allowlist & rationale clipping <= 300 chars
    j = e3["latest_judgement"]
    assert j is not None and set(j) == EXP_JUDGEMENT_KEYS
    assert j["judgement_id"] == "j-ui-1" and j["state"] == "completed"
    assert j["judge_vendor"] == "claude" and j["judge_model"] == "claude-opus-4-6"
    assert j["winner_arm"] == "sub" and j["ranking"] == ["sub", "alt", "base"]
    assert len(j["rationale"]) == 300 and j["rationale"].endswith("…")
    assert j["created_at"] == NOW - 90

    # 2-arm unjudged experiment: latest_judgement is None, judge arm metrics are None
    e2 = exps["exp-2arm"]
    assert set(e2) == EXP_KEYS
    assert e2["arm_count"] == 2 and e2["base_sha"] == "9" * 12
    assert e2["winner_arm"] is None and e2["decided_at"] is None
    assert e2["latest_judgement"] is None
    assert [a["arm_name"] for a in e2["arms"]] == ["left", "right"]
    for a in e2["arms"]:
        assert set(a) == EXP_ARM_KEYS
        assert a["judge_rank"] is None and a["judge_mean_score"] is None
        assert a["external_bugs_total"] is None and a["external_bugs_blocker"] is None
        assert a["main_pr"] is None and a["main_pr_url"] is None


def test_page_renders_experiments_safely_and_stays_csp_clean(conn, cluster_home, tmp_path):
    html = server.page_html().decode()
    test_page_has_no_external_urls()
    test_page_never_writes_markup_from_strings()
    test_the_page_uses_snapshot_metrics_without_vendor_branching()
    assert not re.search(r"<[^>]+\bon[a-z]+\s*=", html, re.I), "inline event handler found"
    for token in ("experimentsView", "latest_judgement", "harness_label", "judge_rank",
                  "cluster exp report "):
        assert token in html, token

    node = shutil.which("node")
    if node is None:
        return
    m = re.search(r"<script>\s*(.*?)\s*</script>", html, re.S)
    assert m is not None
    script = m.group(1)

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
function findAll(n, pred, out) {
  if (pred(n)) out.push(n);
  for (const c of n.childNodes) findAll(c, pred, out);
  return out;
}
require("vm").runInThisContext(scriptSrc);
setImmediate(() => setImmediate(() => {
  const winners = findAll(byId.root, n => n.tag === "tr" && n.className === "winner", []);
  const cmds = findAll(byId.root, n => n.tag === "code" && n.className === "cmd", []).map(textOf);
  const links = findAll(byId.root, n => n.tag === "a", []).map(n => n.attrs.href || "");
  process.stdout.write(JSON.stringify({
    conn: textOf(byId.conn), text: textOf(byId.root),
    winners: winners.length, cmds, links,
  }));
}));
"""

    # 1) Empty experiments -> section hidden cleanly
    empty_data = snap(cluster_home)
    proc_empty = subprocess.run([node, "-e", harness, script, json.dumps(empty_data)],
                                capture_output=True, text=True, check=False, timeout=15)
    assert proc_empty.returncode == 0, f"stderr={proc_empty.stderr}"
    res_empty = json.loads(proc_empty.stdout)
    assert res_empty["conn"] == ""
    assert "Experiments (" not in res_empty["text"]

    # 2) N=3 judged + N=2 unjudged experiments rendered cleanly
    set_as_of(conn, NOW - 5)
    _seed_ui_experiments(conn, tmp_path)
    data = snap(cluster_home)
    proc = subprocess.run([node, "-e", harness, script, json.dumps(data)],
                          capture_output=True, text=True, check=False, timeout=15)
    assert proc.returncode == 0, f"stderr={proc.stderr}"
    res = json.loads(proc.stdout)
    assert res["conn"] == ""
    text = res["text"]
    assert "Experiments (2)" in text
    assert "exp-3arm" in text and "exp-2arm" in text
    assert "abcdef012345" in text
    assert "#1" in text and "#2" in text and "#3" in text
    assert "winner: sub" in text
    assert "default@1+sub" in text and "alt-agy" in text
    assert "4.80/5" in text and "1 blocker" in text
    assert "Latest judgement j-ui-1" in text
    assert "#1 sub > #2 alt > #3 base" in text
    assert "sub wins clearly on correctness" in text
    assert res["winners"] == 1
    assert "cluster exp report exp-3arm" in res["cmds"]
    assert "cluster exp report exp-2arm" in res["cmds"]
    assert "https://example.invalid/pr/101" in res["links"]
    assert "https://example.invalid/pr/103" in res["links"]
    assert not any("javascript:" in href for href in res["links"])
    assert SECRET not in text
