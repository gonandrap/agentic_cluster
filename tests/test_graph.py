"""The dependency graph (design 3.9, step 11): every rule on the store.

Accept: shared paths give one edge, later to earlier; dead targets dropped; declared failure
fails dependents.
"""

import json
import shutil

import graph_rows as g
import pytest

from cluster import db, graph, harness
from cluster.errors import VerbError


def _edges(conn, state="active"):
    return conn.execute("SELECT * FROM edges WHERE state = ? ORDER BY created_at, rowid",
                        (state,)).fetchall()


def _messages(conn):
    return conn.execute("SELECT * FROM messages ORDER BY id").fetchall()


# -- the owner's example ---------------------------------------------------------------------


def test_two_tasks_one_file_same_cluster_end_to_end(conn):
    g.order(conn, "o-1")
    g.task(conn, "t-1", "o-1")
    g.task(conn, "t-2", "o-1")
    g.touch(conn, "t-1", "src/app.py", "src/one.py")
    g.touch(conn, "t-2", "src/app.py", "src/two.py")

    result = graph.tick(conn)  # both running: the edge appears mid-flight
    [e] = _edges(conn)
    assert (e["kind"], e["from_id"], e["to_id"]) == ("observed", "t-2", "t-1")
    assert json.loads(e["paths"]) == ["src/app.py"]
    assert result.edges_added == [e["edge_id"]] and result.messages == 1
    [ev] = conn.execute("SELECT * FROM events WHERE type = 'edge'").fetchall()
    payload = json.loads(ev["payload"])
    assert (ev["order_id"], payload["kind"], payload["from"], payload["to"],
            payload["paths"]) == ("o-1", "observed", "t-2", "t-1", ["src/app.py"])
    [m] = _messages(conn)
    assert (m["order_id"], m["to_session_id"], m["sender"]) == ("o-1", None, "supervisor")
    assert e["edge_id"] in m["body"] and "t-1" in m["body"]

    # both keep working and deliver; the dependent even delivers first
    g.deliver(conn, "t-2", at=10)
    g.deliver(conn, "t-1", at=20)
    assert graph.merge_order(conn, "o-1") == ["t-1"]  # the blocked head is skipped
    assert not graph.task_ready(conn, "t-2") and graph.task_ready(conn, "t-1")
    assert graph.task_blockers(conn, "t-2") == [e["edge_id"]]

    g.move_task(conn, "t-1", "in_queue", "integrated")
    assert graph.merge_order(conn, "o-1") == ["t-2"]
    assert graph.task_ready(conn, "t-2")
    assert not graph.tick(conn).changed  # nothing new: one edge, one event, one message
    assert g.events_of(conn, "edge") == 1 and len(_messages(conn)) == 1


def test_two_tasks_one_file_across_clusters(conn):
    g.order(conn, "o-1")
    g.order(conn, "o-2")
    g.task(conn, "t-2", "o-2")  # created before t-1, but its ORDER is later
    g.task(conn, "t-1", "o-1")
    g.touch(conn, "t-1", "lib/shared.py")
    g.touch(conn, "t-2", "lib/shared.py")
    graph.tick(conn)
    [e] = _edges(conn)
    assert (e["from_id"], e["to_id"]) == ("t-2", "t-1")
    [m] = _messages(conn)
    assert m["order_id"] == "o-2" and "PR to main waits until o-1" in m["body"]

    # the dependent's own merge into its cluster branch is not blocked; its PR to main is
    g.deliver(conn, "t-2", at=1)
    assert graph.task_ready(conn, "t-2")
    assert graph.order_blockers(conn, "o-2") == [e["edge_id"]]
    assert graph.order_ready_for_main(conn, "o-1")
    g.move_task(conn, "t-2", "in_queue", "integrated")
    g.deliver(conn, "t-1", at=2)
    g.move_task(conn, "t-1", "in_queue", "integrated")
    assert not graph.order_ready_for_main(conn, "o-2")  # integrated is not merged
    g.move_order(conn, "o-1", "running", "finishing", "merged")
    assert graph.order_ready_for_main(conn, "o-2")


def test_integrated_task_of_an_unmerged_cluster_still_collides(conn):
    g.order(conn, "o-1")
    g.order(conn, "o-2")
    g.task(conn, "t-1", "o-1", state="integrated")
    g.task(conn, "t-2", "o-2")
    g.task(conn, "t-3", "o-1")
    for t in ("t-1", "t-2", "t-3"):
        g.touch(conn, t, "f.py")
    graph.tick(conn)
    pairs = {(e["from_id"], e["to_id"]) for e in _edges(conn)}
    # t-3 vs t-1: same cluster, t-1 already in the base: no edge
    assert pairs == {("t-2", "t-1"), ("t-2", "t-3")}


def test_api_change_without_a_shared_file_gives_no_edge(conn):
    """Callers of a changed API in another task's files: no textual overlap, no edge. The merge
    queue catches it: it syncs the PR onto the current head and requires green CI (3.10)."""
    g.order(conn, "o-1")
    g.task(conn, "t-1", "o-1")
    g.task(conn, "t-2", "o-1")
    g.touch(conn, "t-1", "src/api.py")
    g.touch(conn, "t-2", "src/caller.py", "tests/test_caller.py")
    assert not graph.tick(conn).changed
    assert _edges(conn) == []


def test_hot_files_never_make_an_edge(conn):
    g.order(conn, "o-1")
    g.task(conn, "t-1", "o-1")
    g.task(conn, "t-2", "o-1")
    g.touch(conn, "t-1", "uv.lock", "CHANGELOG.md", "run.log")
    g.touch(conn, "t-2", "uv.lock", "CHANGELOG.md", "run.log")
    graph.tick(conn)
    assert _edges(conn) == []
    g.touch(conn, "t-1", "src/x.py")
    g.touch(conn, "t-2", "src/x.py")
    graph.tick(conn)
    [e] = _edges(conn)
    assert json.loads(e["paths"]) == ["src/x.py"]


def test_bundle_ignore_paths_apply(conn, cluster_home, tmp_path):
    src = tmp_path / "bundle"
    shutil.copytree(harness.DEFAULT_BUNDLE_DIR, src)
    manifest = json.loads((src / "manifest.json").read_text())
    manifest.update(name="gen", version="1", ignore_paths=["generated/*"])
    (src / "manifest.json").write_text(json.dumps(manifest))
    harness.add(src, cluster_home)
    g.order(conn, "o-1", bundle="gen@1")
    g.task(conn, "t-1", "o-1")
    g.task(conn, "t-2", "o-1")
    g.touch(conn, "t-1", "generated/schema.py", "uv.lock")
    g.touch(conn, "t-2", "generated/schema.py", "uv.lock")
    graph.tick(conn)
    [e] = _edges(conn)  # uv.lock is no longer ignored under this bundle
    assert json.loads(e["paths"]) == ["uv.lock"]


def test_absolute_paths_under_the_worktree_match_relative_ones(conn, cluster_home):
    g.order(conn, "o-1")
    g.task(conn, "t-1", "o-1")
    g.task(conn, "t-2", "o-1")
    g.touch(conn, "t-1", f"{cluster_home}/clusters/k-o-1/wt/t-1/src/a.py")
    g.touch(conn, "t-2", "src/a.py")
    graph.tick(conn)
    assert len(_edges(conn)) == 1


def test_new_shared_paths_widen_the_edge_without_a_new_event(conn):
    g.order(conn, "o-1")
    g.task(conn, "t-1", "o-1")
    g.task(conn, "t-2", "o-1")
    g.touch(conn, "t-1", "a.py", "b.py")
    g.touch(conn, "t-2", "a.py")
    graph.tick(conn)
    g.touch(conn, "t-2", "b.py")
    result = graph.tick(conn)
    [e] = _edges(conn)
    assert json.loads(e["paths"]) == ["a.py", "b.py"]
    assert result.edges_widened == [e["edge_id"]] and not result.edges_added
    assert g.events_of(conn, "edge") == 1 and len(_messages(conn)) == 1


def test_pending_and_dead_tasks_and_other_projects_do_not_overlap(conn):
    g.order(conn, "o-1")
    g.order(conn, "o-x", project="other")
    g.task(conn, "t-1", "o-1")
    g.task(conn, "t-p", "o-1", state="pending")
    g.task(conn, "t-f", "o-1", state="failed")
    g.task(conn, "t-o", "o-x")
    for t in ("t-1", "t-p", "t-f", "t-o"):
        g.touch(conn, t, "f.py")
    assert not graph.tick(conn).changed


# -- dead targets ----------------------------------------------------------------------------


@pytest.mark.parametrize("dead", ["failed", "cancelled"])
def test_observed_edge_to_a_dead_task_is_dropped(conn, dead):
    g.order(conn, "o-1")
    g.task(conn, "t-1", "o-1")
    g.task(conn, "t-2", "o-1")
    g.touch(conn, "t-1", "f")
    g.touch(conn, "t-2", "f")
    graph.tick(conn)
    [e] = _edges(conn)
    g.deliver(conn, "t-2", at=1)
    g.move_task(conn, "t-1", "running", dead)
    assert graph.task_ready(conn, "t-2")  # readiness does not wait for the next tick
    result = graph.tick(conn)
    assert result.edges_dropped == [e["edge_id"]]
    [d] = _edges(conn, "dropped")
    assert d["reason"] == "target_dead"
    [ev] = conn.execute("SELECT payload FROM events WHERE type = 'edge_dropped'").fetchall()
    assert json.loads(ev["payload"]) == {"edge_id": e["edge_id"], "reason": "target_dead"}
    assert not graph.tick(conn).changed


def test_observed_edge_to_a_task_of_a_cancelled_order_is_dropped(conn):
    g.order(conn, "o-1")
    g.order(conn, "o-2")
    g.task(conn, "t-1", "o-1")
    g.task(conn, "t-2", "o-2")
    g.touch(conn, "t-1", "f")
    g.touch(conn, "t-2", "f")
    graph.tick(conn)
    g.move_order(conn, "o-1", "running", "cancelled")  # cleanup has not ended t-1 yet
    assert graph.tick(conn).edges_dropped and graph.order_ready_for_main(conn, "o-2")


def test_declared_failure_fails_dependents_in_a_chain(conn):
    g.order(conn, "o-1")
    g.task(conn, "t-1", "o-1")
    g.task(conn, "t-2", "o-1", state="pending")
    g.task(conn, "t-3", "o-1", state="pending")
    with db.write(conn):
        graph.add_declared_task_deps(conn, "t-2", ["t-1"])
        graph.add_declared_task_deps(conn, "t-3", ["t-2"])
    assert not graph.task_spawnable(conn, "t-2")
    g.move_task(conn, "t-1", "running", "failed")
    result = graph.tick(conn)
    assert result.tasks_failed == ["t-2", "t-3"]
    for t in ("t-2", "t-3"):
        row = conn.execute("SELECT state, reason FROM tasks WHERE task_id = ?", (t,)).fetchone()
        assert (row["state"], row["reason"]) == ("failed", "dependency_failed")
    assert len(_edges(conn)) == 2  # declared edges are kept: only observed ones drop
    assert not graph.tick(conn).changed


def test_declared_dependency_blocks_spawn_until_integrated(conn):
    g.order(conn, "o-1")
    g.task(conn, "t-1", "o-1")
    g.task(conn, "t-2", "o-1", state="pending")
    with db.write(conn):
        [eid] = graph.add_declared_task_deps(conn, "t-2", ["t-1"])
    ev = json.loads(conn.execute("SELECT payload FROM events WHERE type = 'edge'").fetchone()[0])
    assert ev == {"edge_id": eid, "kind": "declared", "from": "t-2", "to": "t-1", "paths": []}
    assert not graph.task_spawnable(conn, "t-2")
    g.deliver(conn, "t-1", at=1)
    g.move_task(conn, "t-1", "in_queue", "integrated")
    assert graph.task_spawnable(conn, "t-2")


def test_declared_order_dependency(conn):
    g.order(conn, "o-1")
    g.order(conn, "o-2")
    with db.write(conn):
        eid = graph.add_edge(conn, kind="declared", from_type="order", from_id="o-2",
                             to_type="order", to_id="o-1")
    assert graph.order_blockers(conn, "o-2") == [eid]
    g.move_order(conn, "o-1", "running", "finishing", "merged")
    assert graph.order_ready_for_main(conn, "o-2")


def _declare_order_dep(conn, dependent, target):
    with db.write(conn):
        return graph.add_edge(conn, kind="declared", from_type="order", from_id=dependent,
                              to_type="order", to_id=target)


def _order(conn, oid):
    return conn.execute("SELECT * FROM orders WHERE order_id = ?", (oid,)).fetchone()


def _graph_questions(conn, oid):
    return conn.execute("SELECT * FROM questions WHERE order_id = ? AND asker_session_id ="
                        " 'supervisor'", (oid,)).fetchall()


def test_dead_declared_order_cancels_a_held_dependent(conn):
    g.order(conn, "o-1")
    g.order(conn, "o-2", state="held")
    _declare_order_dep(conn, "o-2", "o-1")
    g.move_order(conn, "o-1", "running", "failed")
    assert graph.tick(conn).orders_cancelled == ["o-2"]
    assert (_order(conn, "o-2")["state"], _order(conn, "o-2")["reason"]) == (
        "cancelled", "dependency_failed")


@pytest.mark.parametrize("state", ["running", "finishing"])
def test_dead_declared_order_pauses_a_running_dependent_and_asks_the_client(conn, state):
    g.order(conn, "o-1")
    g.order(conn, "o-2", state=state)
    eid = _declare_order_dep(conn, "o-2", "o-1")
    g.move_order(conn, "o-1", "running", "failed")
    result = graph.tick(conn)
    assert result.orders_paused == ["o-2"] and len(result.questions) == 1
    row = _order(conn, "o-2")
    assert (row["state"], row["reason"]) == ("paused", "dependency_failed")
    [q] = _graph_questions(conn, "o-2")
    assert (q["owner"], q["state"], q["deadline"]) == ("client", "open", None)
    assert q["text"].startswith("dependency o-1 ended as failed")
    assert "cluster resume o-2" in q["text"] and "cluster cancel o-2" in q["text"]
    assert g.events_of(conn, "question") == 1
    assert not graph.tick(conn).changed  # waits for the client
    assert graph.wait_reasons(conn, "p")["o-2"].startswith("dependency order o-1 ended")

    # the client resumes: it continues without the dependency
    g.move_order(conn, "o-2", "paused", "running")
    result = graph.tick(conn)
    assert result.edges_dropped == [eid] and _order(conn, "o-2")["state"] == "running"
    [q] = _graph_questions(conn, "o-2")
    assert (q["state"], q["answered_by"]) == ("answered", "client")
    assert graph.order_ready_for_main(conn, "o-2")
    assert not graph.tick(conn).changed


def test_dead_declared_order_then_client_cancels(conn):
    g.order(conn, "o-1")
    g.order(conn, "o-2")
    _declare_order_dep(conn, "o-2", "o-1")
    g.move_order(conn, "o-1", "running", "cancelled")
    graph.tick(conn)
    g.move_order(conn, "o-2", "paused", "cancelled")
    graph.tick(conn, project="p")
    [q] = _graph_questions(conn, "o-2")
    assert q["state"] == "withdrawn"


def test_dead_declared_order_asks_a_paused_dependent_without_moving_it(conn):
    g.order(conn, "o-1")
    g.order(conn, "o-2", state="paused")
    _declare_order_dep(conn, "o-2", "o-1")
    g.move_order(conn, "o-1", "running", "failed")
    result = graph.tick(conn)
    assert not result.orders_paused and len(result.questions) == 1
    assert _order(conn, "o-2")["state"] == "paused"


def test_a_starting_dependent_waits_until_it_runs(conn):
    g.order(conn, "o-1")
    g.order(conn, "o-2", state="starting")
    _declare_order_dep(conn, "o-2", "o-1")
    g.move_order(conn, "o-1", "running", "failed")
    assert not graph.tick(conn).changed
    g.move_order(conn, "o-2", "starting", "running")
    assert graph.tick(conn).orders_paused == ["o-2"]


def test_a_dead_tasks_edge_does_not_hold_its_clusters_pr(conn):
    g.order(conn, "o-a")
    g.order(conn, "o-b")
    g.task(conn, "a1", "o-a")
    g.task(conn, "b1", "o-b")
    g.task(conn, "b2", "o-b")
    g.touch(conn, "a1", "shared.py")
    g.touch(conn, "b1", "shared.py")
    g.touch(conn, "b2", "own.py")
    graph.tick(conn)
    assert graph.order_blockers(conn, "o-b")
    g.move_task(conn, "b1", "running", "cancelled")
    g.deliver(conn, "b2", at=1)
    g.move_task(conn, "b2", "in_queue", "integrated")
    assert graph.order_blockers(conn, "o-b") == []
    assert "o-b" not in graph.wait_reasons(conn, "p")


def test_read_view_and_cycle_check_follow_live_work_not_history(conn):
    for i in range(30):
        g.order(conn, f"o-{i}", created_at=float(i))
        g.task(conn, f"t-{i}", f"o-{i}", created_at=float(i))
        g.touch(conn, f"t-{i}", "hot.py")
        graph.tick(conn)
        if i:
            g.deliver(conn, f"t-{i - 1}", at=float(i))
            g.move_task(conn, f"t-{i - 1}", "in_queue", "integrated")
            g.move_order(conn, f"o-{i - 1}", "running", "finishing", "merged")
    assert g.count(conn, "SELECT COUNT(*) FROM edges") == 29
    out = graph.project_graph(conn, "p")
    assert [(e["from"], e["to"]) for e in out["edges"]] == [("t-29", "t-28")]
    assert {n["id"] for n in out["nodes"]} == {"o-29", "t-29", "o-28", "t-28"}
    assert len(graph.edges(conn, "p", live_only=True)) == 1
    full = graph.project_graph(conn, "p", include_terminal=True)
    assert len(full["edges"]) == 29


def test_a_task_over_the_path_cap_overlaps_every_live_task(conn, monkeypatch):
    from cluster import overlap
    monkeypatch.setenv(overlap.MAX_PATHS_ENV, "5")
    g.order(conn, "o-1")
    g.order(conn, "o-2")
    g.task(conn, "t-big", "o-1")
    g.task(conn, "t-2", "o-1")
    g.task(conn, "t-3", "o-2")
    g.touch(conn, "t-big", *[f"gen/{i}.py" for i in range(9)])
    g.touch(conn, "t-2", "unrelated.py")
    graph.tick(conn)
    found = {(e["from_id"], e["to_id"]): e for e in _edges(conn)}
    assert set(found) == {("t-2", "t-big"), ("t-3", "t-big")}
    assert all(e["reason"] == "touches_everything" for e in found.values())
    assert all("more than 5 paths" in m["body"] for m in _messages(conn))


def test_symlinked_cluster_home_does_not_hide_an_overlap(conn, cluster_home, tmp_path,
                                                          monkeypatch):
    g.order(conn, "o-1")
    g.task(conn, "t-1", "o-1")
    g.task(conn, "t-2", "o-1")
    real = cluster_home.resolve()
    link = tmp_path / "home-link"
    link.symlink_to(real)
    with db.write(conn):  # raw rows as a hook might write them, through either spelling
        conn.execute("INSERT INTO touched_paths (task_id, path) VALUES"
                     " ('t-1', ?), ('t-2', ?)",
                     (f"{link}/clusters/k-o-1/wt/t-1/src/a.py",
                      f"{real}/clusters/k-o-1/wt/t-2/src/./a.py"))
    monkeypatch.setenv("CLUSTER_HOME", str(link))
    graph.tick(conn)
    [e] = _edges(conn)
    assert json.loads(e["paths"]) == ["src/a.py"]


def test_the_earlier_delivered_goes_first_on_the_store(conn):
    g.order(conn, "o-1")
    g.task(conn, "t-1", "o-1")
    g.task(conn, "t-2", "o-1")
    g.deliver(conn, "t-2", at=1)  # the later task's PR is queued; t-1 still running
    g.touch(conn, "t-1", "f.py")
    g.touch(conn, "t-2", "f.py")
    graph.tick(conn)
    [e] = _edges(conn)
    assert (e["from_id"], e["to_id"]) == ("t-1", "t-2")
    assert graph.next_ready(conn, "o-1") == "t-2"


def test_wait_reasons_lines(conn):
    g.order(conn, "o-1")
    g.order(conn, "o-2")
    g.task(conn, "t-1", "o-1")
    g.task(conn, "t-2", "o-1")
    g.task(conn, "t-3", "o-2")
    for t in ("t-1", "t-2", "t-3"):
        g.touch(conn, t, "f.py")
    graph.tick(conn)
    reasons = graph.wait_reasons(conn, "p")
    assert reasons["t-2"] == "waiting on task task t-1 to integrate"
    assert reasons["o-2"] == "waiting on order o-1's merge to main"
    assert "t-1" not in reasons and "t-3" not in reasons
    nodes = {n["id"]: n for n in graph.project_graph(conn, "p")["nodes"]}
    assert nodes["t-2"]["waiting"] == reasons["t-2"] and nodes["t-1"]["waiting"] is None


# -- refusals and cycles ---------------------------------------------------------------------


def test_declared_task_deps_refusals(conn):
    g.order(conn, "o-1")
    g.order(conn, "o-2")
    g.task(conn, "t-1", "o-1")
    g.task(conn, "t-2", "o-1")
    g.task(conn, "t-x", "o-2")
    g.task(conn, "t-dead", "o-1", state="cancelled")
    for deps, detail in ((["t-nope"], "not a task"), (["t-x"], "another order"),
                         (["t-dead"], "cancelled")):
        with pytest.raises(VerbError) as exc, db.write(conn):
            graph.add_declared_task_deps(conn, "t-2", deps)
        assert exc.value.error == "bad_args" and detail in exc.value.fields["detail"]
    with db.write(conn):
        graph.add_declared_task_deps(conn, "t-2", ["t-1"])
    with pytest.raises(VerbError) as exc, db.write(conn):
        graph.add_declared_task_deps(conn, "t-1", ["t-2"])
    assert exc.value.error == "cycle"
    with pytest.raises(VerbError) as exc, db.write(conn):
        graph.add_edge(conn, kind="declared", from_type="task", from_id="t-1",
                       to_type="task", to_id="t-1")
    assert exc.value.error == "cycle"
    assert len(_edges(conn)) == 1 and g.events_of(conn, "edge") == 1


def test_order_level_cycle_through_a_cross_cluster_edge_is_refused(conn):
    g.order(conn, "o-1")
    g.order(conn, "o-2")
    g.task(conn, "t-1", "o-1")
    g.task(conn, "t-2", "o-2")
    with db.write(conn):
        graph.add_edge(conn, kind="declared", from_type="order", from_id="o-2",
                       to_type="order", to_id="o-1")
    assert graph.would_cycle(conn, "task", "t-1", "task", "t-2")  # projects onto o-1 -> o-2
    assert not graph.would_cycle(conn, "task", "t-2", "task", "t-1")


def test_an_observed_edge_that_would_close_a_cycle_is_reversed(conn):
    g.order(conn, "o-1")
    g.task(conn, "t-1", "o-1")
    g.task(conn, "t-2", "o-1")
    g.task(conn, "t-3", "o-1", state="pending")
    with db.write(conn):  # t-1 -> t-3 -> t-2 already: t-2 -> t-1 would close a cycle
        graph.add_edge(conn, kind="declared", from_type="task", from_id="t-1",
                       to_type="task", to_id="t-3")
        graph.add_edge(conn, kind="declared", from_type="task", from_id="t-3",
                       to_type="task", to_id="t-2")
    g.touch(conn, "t-1", "f")
    g.touch(conn, "t-2", "f")
    result = graph.tick(conn)
    [eid] = result.edges_reversed
    row = conn.execute("SELECT from_id, to_id FROM edges WHERE edge_id = ?", (eid,)).fetchone()
    assert (row["from_id"], row["to_id"]) == ("t-1", "t-2")


def test_edges_cannot_cross_projects(conn):
    g.order(conn, "o-1")
    g.order(conn, "o-x", project="other")
    with pytest.raises(VerbError) as exc, db.write(conn):
        graph.add_edge(conn, kind="declared", from_type="order", from_id="o-x",
                       to_type="order", to_id="o-1")
    assert exc.value.error == "bad_args"


# -- lead override ---------------------------------------------------------------------------


def test_lead_drops_an_observed_edge_and_it_stays_dropped(conn):
    g.order(conn, "o-1")
    g.order(conn, "o-2")
    g.task(conn, "t-1", "o-1")
    g.task(conn, "t-2", "o-1")
    g.touch(conn, "t-1", "f")
    g.touch(conn, "t-2", "f")
    graph.tick(conn)
    [e] = _edges(conn)
    with pytest.raises(VerbError) as exc, db.write(conn):
        graph.drop_edge(conn, e["edge_id"], order_id="o-2")
    assert exc.value.error == "invalid_state"
    with pytest.raises(VerbError) as exc, db.write(conn):
        graph.drop_edge(conn, "e-nope", order_id="o-1")
    assert exc.value.error == "unknown_edge"
    with db.write(conn):
        out = graph.drop_edge(conn, e["edge_id"], order_id="o-1")
    assert out["state"] == "dropped"
    ev = json.loads(conn.execute(
        "SELECT payload FROM events WHERE type = 'edge_dropped'").fetchone()[0])
    assert ev["reason"] == "lead_override"
    g.touch(conn, "t-2", "g")
    g.touch(conn, "t-1", "g")
    assert not graph.tick(conn).changed  # the override sticks: no new edge for the pair


def test_declared_edges_are_not_droppable(conn):
    g.order(conn, "o-1")
    g.task(conn, "t-1", "o-1")
    g.task(conn, "t-2", "o-1", state="pending")
    with db.write(conn):
        [eid] = graph.add_declared_task_deps(conn, "t-2", ["t-1"])
    with pytest.raises(VerbError) as exc, db.write(conn):
        graph.drop_edge(conn, eid, order_id="o-1")
    assert exc.value.error == "invalid_state"


# -- tick and the read view ------------------------------------------------------------------


def test_tick_skips_projects_with_only_terminal_orders(conn):
    g.order(conn, "o-1", state="merged")
    assert graph.tick(conn).as_dict()["changed"] is False


def test_project_graph_shape(conn):
    g.order(conn, "o-1")
    g.order(conn, "o-2")
    g.task(conn, "t-1", "o-1")
    g.task(conn, "t-2", "o-2")
    g.task(conn, "t-3", "o-2")
    with db.write(conn):
        conn.execute("INSERT INTO sessions (session_id, name, order_id, task_id, role, state,"
                     " created_at) VALUES ('s-1', 'n1', 'o-1', 't-1', 'worker', 'working', 1),"
                     " ('s-2', 'n2', 'o-1', NULL, 'lead', 'idle', 1),"
                     " ('s-3', 'n3', 'o-1', NULL, 'lead', 'lost', 1)")
    for t in ("t-1", "t-2", "t-3"):
        g.touch(conn, t, "f")
    graph.tick(conn)
    out = graph.project_graph(conn, "p")
    assert out["contract"] == 1 and out["project"] == "p"
    kinds = {n["id"]: (n["kind"], n["parent"]) for n in out["nodes"]}
    assert kinds == {"o-1": ("order", None), "o-2": ("order", None), "t-1": ("task", "o-1"),
                     "t-2": ("task", "o-2"), "t-3": ("task", "o-2"),
                     "s-1": ("session", "t-1"), "s-2": ("session", "o-1")}
    by = {(e["from"], e["to"]): e for e in out["edges"]}
    assert set(by) == {("t-2", "t-1"), ("t-3", "t-1"), ("t-3", "t-2")}
    assert by[("t-3", "t-2")]["level"] == "task" and by[("t-2", "t-1")]["level"] == "order"
    assert all(e["blocking"] and e["kind"] == "observed" for e in out["edges"])
    nodes = {n["id"]: n for n in out["nodes"]}
    assert nodes["o-2"]["blocked"] and not nodes["o-1"]["blocked"]
    assert nodes["t-3"]["blocked"] and not nodes["t-2"]["blocked"]
    assert set(out["edges"][0]) == {"edge_id", "kind", "level", "from", "from_type", "to",
                                    "to_type", "paths", "state", "reason", "blocking",
                                    "created_at"}

    g.move_order(conn, "o-1", "running", "finishing", "merged")
    later = graph.project_graph(conn, "p")
    assert "o-1" in {n["id"] for n in later["nodes"]}  # an edge endpoint stays visible
    assert not {n["id"]: n for n in later["nodes"]}["o-2"]["blocked"]


def test_status_shows_no_edges_of_an_order_that_ended(conn):
    """A project whose only order merged (and was cleaned up) lists no edges in `status`; the
    edge rows stay as history. A live order's edge, to the ended order's task too, still shows"""
    from cluster import status

    g.order(conn, "o-1")
    g.task(conn, "t-1", "o-1")
    g.task(conn, "t-2", "o-1")
    g.touch(conn, "t-1", "f.py")
    g.touch(conn, "t-2", "f.py")
    graph.tick(conn)
    [e] = _edges(conn)
    assert [x["edge_id"] for x in status.status(conn, "p")["projects"]["p"]["edges"]] == [
        e["edge_id"]]
    for t in ("t-1", "t-2"):
        g.deliver(conn, t, at=1)
        g.move_task(conn, t, "in_queue", "integrated")
    g.move_order(conn, "o-1", "running", "finishing", "merged")
    with db.write(conn):
        conn.execute("UPDATE orders SET cleaned_at = 9 WHERE order_id = 'o-1'")
    assert status.status(conn, "p")["projects"]["p"]["edges"] == []
    assert status.status(conn, order_id="o-1")["projects"]["p"]["edges"] == []
    assert len(_edges(conn)) == 1  # kept in the store, not retired

    g.order(conn, "o-2")
    g.task(conn, "t-3", "o-2")
    with db.write(conn):
        eid = graph.add_edge(conn, kind="declared", from_type="order", from_id="o-2",
                             to_type="order", to_id="o-1")
    assert status.status(conn, "p")["projects"]["p"]["edges"] == [
        {"edge_id": eid, "kind": "declared", "from_type": "order", "from": "o-2",
         "to_type": "order", "to": "o-1", "paths": [], "level": "order",
         "blocking": False}]  # o-1 merged: the edge holds nothing


# -- experiment fairness isolation (E4) ------------------------------------------------------


def test_same_experiment_arms_create_zero_observed_edges_for_2_and_3_arms(conn, monkeypatch):
    from cluster import overlap

    monkeypatch.setenv(overlap.MAX_PATHS_ENV, "4")
    # 2-arm experiment touching identical files
    g.order(conn, "exp1--a", experiment_id="exp-1", created_at=1.0)
    g.order(conn, "exp1--b", experiment_id="exp-1", created_at=2.0)
    g.task(conn, "t-a1", "exp1--a")
    g.task(conn, "t-b1", "exp1--b")
    g.touch(conn, "t-a1", "src/shared.py")
    g.touch(conn, "t-b1", "src/shared.py")
    assert not graph.tick(conn).changed
    assert _edges(conn) == []
    assert graph.order_ready_for_main(conn, "exp1--a")
    assert graph.order_ready_for_main(conn, "exp1--b")

    # Add a 3rd arm and push arm A past max_paths() (EVERYTHING): still zero cross-arm edges
    g.order(conn, "exp1--c", experiment_id="exp-1", created_at=3.0)
    g.task(conn, "t-c1", "exp1--c")
    g.touch(conn, "t-c1", "src/shared.py")
    g.touch(conn, "t-a1", *[f"gen/{i}.py" for i in range(6)])
    assert not graph.tick(conn).changed
    assert _edges(conn) == []
    for oid in ("exp1--a", "exp1--b", "exp1--c"):
        assert graph.order_ready_for_main(conn, oid)


def test_experiment_preserves_intra_arm_and_unrelated_order_edges(conn):
    g.order(conn, "exp1--a", experiment_id="exp-1", created_at=1.0)
    g.order(conn, "exp1--b", experiment_id="exp-1", created_at=2.0)
    g.order(conn, "o-plain", experiment_id=None, created_at=3.0)
    g.order(conn, "exp2--a", experiment_id="exp-2", created_at=4.0)
    g.task(conn, "t-a1", "exp1--a", created_at=1.0)
    g.task(conn, "t-a2", "exp1--a", created_at=2.0)
    g.task(conn, "t-b1", "exp1--b", created_at=3.0)
    g.task(conn, "t-plain", "o-plain", created_at=4.0)
    g.task(conn, "t-exp2", "exp2--a", created_at=5.0)
    for t in ("t-a1", "t-a2", "t-b1", "t-plain", "t-exp2"):
        g.touch(conn, t, "src/core.py")

    graph.tick(conn)
    pairs = {(e["from_id"], e["to_id"]) for e in _edges(conn)}
    # Intra-arm task overlap within exp1--a preserved
    assert ("t-a2", "t-a1") in pairs
    # Zero cross-arm edges within exp-1
    assert ("t-b1", "t-a1") not in pairs and ("t-b1", "t-a2") not in pairs
    assert graph.order_ready_for_main(conn, "exp1--a")
    assert graph.order_ready_for_main(conn, "exp1--b")
    # Unrelated orders (non-experiment and different experiment_id) still serialize
    assert ("t-plain", "t-a1") in pairs and ("t-plain", "t-b1") in pairs
    assert ("t-exp2", "t-a1") in pairs and ("t-exp2", "t-b1") in pairs
    assert ("t-exp2", "t-plain") in pairs
    assert not graph.order_ready_for_main(conn, "o-plain")
    assert not graph.order_ready_for_main(conn, "exp2--a")


def test_graph_candidates_safe_on_unmigrated_v4_store(tmp_path):
    import sqlite3

    from cluster import schema
    from cluster.ui import store

    path = tmp_path / "v4.db"
    c = sqlite3.connect(path)
    for stmt in (*schema.V1, *schema.V2, *schema.V3, *schema.V4):
        c.execute(stmt)
    c.execute("INSERT INTO meta (key, value) VALUES ('schema_version', '4')")
    c.execute(
        "INSERT INTO orders (order_id, cluster_id, args_hash, project, repo, kind, title,"
        " brief, ci_timeout_min, default_branch, state, created_at, updated_at)"
        " VALUES ('o-1', 'k-00000001', 'h', 'p', 'o/r', 'work', 't', 'b', 45, 'main',"
        " 'running', 1, 1)"
    )
    c.execute(
        "INSERT INTO tasks (task_id, order_id, kind, title, brief, state, created_at, updated_at)"
        " VALUES ('t-1', 'o-1', 'work', 'task 1', 'b', 'running', 1, 1)"
    )
    c.execute("INSERT INTO touched_paths (task_id, path) VALUES ('t-1', 'src/a.py')")
    c.commit()
    c.close()

    ro = store.open_readonly(path)
    assert ro is not None
    try:
        assert schema.version(ro) == 4
        cands, paths = graph._candidates(ro, "p")
        assert len(cands) == 1
        assert cands[0].task_id == "t-1"
        assert cands[0].experiment_id is None
        assert paths == {"t-1": {"src/a.py"}}
    finally:
        ro.close()
