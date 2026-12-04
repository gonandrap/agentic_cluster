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


@pytest.mark.parametrize(("state", "after"), [
    ("held", "cancelled"), ("starting", "failed"), ("running", "failed"),
    ("finishing", "failed"), ("paused", "paused")])
def test_declared_order_target_dead_fails_or_holds_the_dependent(conn, state, after):
    g.order(conn, "o-1")
    g.order(conn, "o-2", state=state)
    with db.write(conn):
        graph.add_edge(conn, kind="declared", from_type="order", from_id="o-2",
                       to_type="order", to_id="o-1")
    g.move_order(conn, "o-1", "running", "failed")
    graph.tick(conn)
    row = conn.execute("SELECT state, reason FROM orders WHERE order_id = 'o-2'").fetchone()
    assert row["state"] == after
    if after != state:
        assert row["reason"] == "dependency_failed"
    if state == "paused":  # held until resumed, then failed
        g.move_order(conn, "o-2", "paused", "running")
        assert graph.tick(conn).orders_failed == ["o-2"]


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
