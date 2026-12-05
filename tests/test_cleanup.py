"""Cleanup on merged, cancelled and failed (design 2.4)"""

import json
import subprocess

import pytest
from gitfix import git, new_cluster, order, sha

from cluster import cleanup, db, layout, machines, trust, worktrees
from cluster.errors import VerbError

CID = "k-0000000a"
OTHER = "k-0000000c"


def _move(conn, to):
    path = {"cancelled": ["cancelled"], "failed": ["failed"],
            "merged": ["running", "finishing", "ready_for_main", "merged"]}[to]
    frm = "starting"
    with db.write(conn):
        for nxt in path:
            machines.move_order(conn, "o-1", frm, nxt, reason="test")
            frm = nxt


@pytest.fixture
def busy(conn, tmp_path, fake_gh):
    """A cluster with two task worktrees, pushed task branches, two open task PRs and an open
    PR to the default branch; plus another cluster whose things must survive"""
    cfg = tmp_path / "claude.json"
    cfg.write_text(json.dumps({"keep": 1, "projects": {"/x": {"hasTrustDialogAccepted": True}}}))
    bare, made = new_cluster(conn, tmp_path, config=cfg)
    fake_gh.add_repo("acme/app", bare)
    order(conn, "o-2", OTHER)
    from cluster import clones
    clones.setup_clone(conn, "o-2", str(bare), config=cfg)
    wts = {}
    for i, (oid, cid) in enumerate([("o-1", CID), ("o-1", CID), ("o-2", OTHER)]):
        tid = f"t-0000000{i + 1}"
        wt = worktrees.add_task_worktree(conn, oid, tid, config=cfg)
        (wt / f"{tid}.txt").write_text("x\n")
        git("add", "-A", cwd=wt)
        git("commit", "-q", "-m", tid, cwd=wt)
        git("push", "-q", "origin", f"HEAD:refs/heads/work/{cid}/{tid}", cwd=wt)
        subprocess.run(["gh", "pr", "create", "--repo", "acme/app", "--base", f"cluster/{cid}",
                        "--head", f"work/{cid}/{tid}", "--title", tid, "--body", "b"],
                       check=True, capture_output=True)
        wts[tid] = wt
    subprocess.run(["gh", "pr", "create", "--repo", "acme/app", "--base", "trunk",
                    "--head", f"cluster/{CID}", "--title", "main pr", "--body", "b"],
                   check=True, capture_output=True)
    return bare, made, cfg, wts


def _cleaned(conn):
    return [json.loads(r["payload"]) for r in conn.execute(
        "SELECT payload FROM events WHERE type = 'cleaned' AND order_id = 'o-1' ORDER BY id")]


@pytest.mark.parametrize("state", ["cancelled", "merged"])
def test_cleanup_removes_everything_the_cluster_made_and_nothing_else(conn, busy, fake_gh,
                                                                     state):
    bare, made, cfg, wts = busy
    trunk = sha(bare, "refs/heads/trunk")
    _move(conn, state)
    stopped = []
    out = cleanup.cleanup(conn, "o-1", config=cfg,
                          stop_sessions=lambda oid: stopped.append(oid) or ["s-00000001"])
    removed = out["removed"]
    assert stopped == ["o-1"] and removed["sessions"] == ["s-00000001"]
    # only PRs based on the integration branch; the PR to the default branch (4) is the user's
    assert removed["prs"] == [1, 2]
    assert {p["number"]: p["state"] for p in fake_gh.prs("acme/app")} == {
        1: "CLOSED", 2: "CLOSED", 3: "OPEN", 4: "OPEN"}
    assert sorted(removed["branches"]) == sorted([
        f"origin:cluster/{CID}", f"origin:work/{CID}/t-00000001",
        f"origin:work/{CID}/t-00000002", f"work/{CID}/t-00000001", f"work/{CID}/t-00000002"])
    assert sorted(removed["worktrees"]) == ["t-00000001", "t-00000002"]
    assert len(removed["trust"]) == 3 and removed["clone"] is True
    # gone
    assert not layout.cluster_dir(CID).exists()
    assert sha(bare, f"refs/heads/cluster/{CID}") is None
    assert sha(bare, f"refs/heads/work/{CID}/t-00000001") is None
    assert conn.execute("SELECT count(*) FROM trust WHERE order_id = 'o-1'").fetchone()[0] == 0
    # kept: the default branch, the other cluster, the user's other config keys
    assert sha(bare, "refs/heads/trunk") == trunk
    assert sha(bare, f"refs/heads/cluster/{OTHER}") and sha(bare,
                                                         f"refs/heads/work/{OTHER}/t-00000003")
    assert wts["t-00000003"].exists() and trust.is_trusted(wts["t-00000003"], config=cfg)
    data = json.loads(cfg.read_text())
    assert data["keep"] == 1 and data["projects"]["/x"] == {"hasTrustDialogAccepted": True}
    assert len(data["projects"]) == 1 + 2
    assert git("worktree", "list", cwd=layout.clone_dir(OTHER)).stdout.count("\n") == 2
    assert _cleaned(conn) == [{"removed": removed}]
    # a rerun removes nothing and emits nothing
    again = cleanup.cleanup(conn, "o-1", config=cfg)
    assert not any(again["removed"].values())
    assert len(_cleaned(conn)) == 1


def test_failed_keeps_everything_until_purge(conn, busy):
    bare, made, cfg, wts = busy
    _move(conn, "failed")
    out = cleanup.cleanup(conn, "o-1", config=cfg)
    assert out["kept"] is True
    assert made.path.exists() and wts["t-00000001"].exists()
    assert sha(bare, f"refs/heads/cluster/{CID}") is not None
    assert _cleaned(conn) == []
    out = cleanup.cleanup(conn, "o-1", purge=True, config=cfg)
    assert out["removed"]["clone"] is True and not layout.cluster_dir(CID).exists()
    assert sha(bare, f"refs/heads/cluster/{CID}") is None


def test_a_live_order_is_not_cleaned(conn, busy):
    with pytest.raises(VerbError) as e:
        cleanup.cleanup(conn, "o-1")
    assert e.value.error == "state_changed"
    assert layout.cluster_dir(CID).exists()


class Crash(Exception):
    pass


@pytest.mark.parametrize("name", ["_close_prs", "_remote_branches", "_worktrees",
                                  "_local_branches", "_remove_dir"])
def test_a_crash_mid_cleanup_is_finished_by_a_rerun(conn, busy, fake_gh, monkeypatch, name):
    bare, made, cfg, _ = busy
    _move(conn, "cancelled")
    real = getattr(cleanup, name)

    def crash_after(*a, **k):
        real(*a, **k)
        raise Crash(name)

    with monkeypatch.context() as m:
        m.setattr(cleanup, name, crash_after)
        with pytest.raises(Crash):
            cleanup.cleanup(conn, "o-1", config=cfg)
    cleanup.cleanup(conn, "o-1", config=cfg)
    assert not layout.cluster_dir(CID).exists()
    assert not list(layout.clusters_dir().glob(".trash-*"))
    assert sha(bare, f"refs/heads/cluster/{CID}") is None
    assert {p["number"]: p["state"] for p in fake_gh.prs("acme/app")}[3] == "OPEN"
    assert all(p["state"] == "CLOSED" for p in fake_gh.prs("acme/app")
               if p["number"] not in (3, 4))
    assert conn.execute("SELECT count(*) FROM trust WHERE order_id = 'o-1'").fetchone()[0] == 0
    assert len(_cleaned(conn)) == 1


def test_a_cluster_never_set_up_is_cleaned_without_gh(conn):
    order(conn, state="held")
    with db.write(conn):
        machines.move_order(conn, "o-1", "held", "cancelled", reason="test")
    out = cleanup.cleanup(conn, "o-1")  # the guard's `gh` would fail if called
    assert not any(out["removed"].values())
    assert len(_cleaned(conn)) == 1


def test_cleanup_drops_a_hold_key_the_order_left_behind(conn):
    """An order that ended before its end cleared the pause hold: cleanup removes it"""
    from cluster import queuestate as qs

    order(conn, state="held")
    with db.write(conn):
        machines.move_order(conn, "o-1", "held", "cancelled", reason="test")
        qs.put(conn, machines.HOLD_KEY.format(order_id="o-1"), {"reason": "ceiling"})
        qs.put(conn, machines.HOLD_KEY.format(order_id="o-9"), {"reason": "ceiling"})
    cleanup.cleanup(conn, "o-1")
    assert qs.get(conn, machines.HOLD_KEY.format(order_id="o-1")) is None
    assert qs.get(conn, machines.HOLD_KEY.format(order_id="o-9")) is not None
