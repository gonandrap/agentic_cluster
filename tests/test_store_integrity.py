"""Store row integrity (issue #173, Section D): HMAC sealing over security-critical
`sessions` and `tasks` fields, layout cross-checks for `cwd` and `branch`, and migration
backfill for existing databases."""

import json
import sqlite3
import stat

import pytest
from gitfix import new_cluster

from cluster import (
    db,
    home,
    integrity,
    layout,
    machines,
    orders,
    schema,
    sessions,
    trust,
    worktrees,
)

CID = "k-0000000a"
TASK = "t-0000000b"
OTHER_TASK = "t-0000000c"


@pytest.fixture
def world(conn, tmp_path, fake_claude):
    """Order `o-1` with clone, task `TASK` worktree, and an idle worker session."""
    _, clone = new_cluster(conn, tmp_path, config=trust.config_path())
    branch = f"work/{CID}/{TASK}"
    with db.write(conn):
        conn.execute(
            "INSERT INTO tasks (task_id, order_id, kind, title, brief, state, branch,"
            " created_at, updated_at, seal) VALUES (?, 'o-1', 'work', 'Fix it',"
            " 'Fix the thing.', 'running', ?, 1, 1, ?)",
            (TASK, branch, integrity.task_seal(TASK, "o-1", branch)),
        )
    wt = worktrees.add_task_worktree(conn, "o-1", TASK, config=trust.config_path())
    worker = sessions.spawn(conn, "o-1", "worker", TASK)
    with db.write(conn):
        machines.move_session(conn, worker["session_id"], "spawning", "idle")
    return clone, wt, sessions.session_row(conn, worker["session_id"])


def _guard_refused(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        "SELECT payload FROM events WHERE type = 'guard_refused' ORDER BY id"
    ).fetchall()
    return [json.loads(r["payload"]) for r in rows]


# -- seal key management


def test_seal_key_created_lazily_at_mode_0600_with_32_bytes(cluster_home):
    kp = integrity.key_path(cluster_home)
    assert not kp.exists()
    key = integrity.ensure_key(cluster_home)
    assert len(key) == 32
    assert kp.is_file() and not kp.is_symlink()
    assert stat.S_IMODE(kp.stat().st_mode) == 0o600
    assert integrity.ensure_key(cluster_home) == key


def test_seal_key_symlink_is_refused(cluster_home, tmp_path):
    target = tmp_path / "elsewhere.key"
    target.write_bytes(b"A" * 32)
    kp = integrity.key_path(cluster_home)
    kp.parent.mkdir(parents=True, exist_ok=True)
    kp.symlink_to(target)
    with pytest.raises(integrity.StoreIntegrityError) as exc:
        integrity.ensure_key(cluster_home)
    assert exc.value.rule == "seal_key_symlink"


# -- attack 1: escalating sessions.role / task_id / clearing seal via raw SQL


def test_escalating_session_role_via_raw_sql_is_refused_at_compose_resume_recompose(
        conn, world):
    _, _, worker = world
    sid = worker["session_id"]
    orig_seal = worker["seal"]
    order = orders.order_row(conn, "o-1")

    for new_role in ("integrator", "lead", "reviewer"):
        with db.write(conn):
            conn.execute("UPDATE sessions SET role = ?, seal = ? WHERE session_id = ?",
                         (new_role, orig_seal, sid))
        tampered = sessions.session_row(conn, sid)

        with pytest.raises(integrity.StoreIntegrityError) as exc:
            sessions._compose(conn, tampered, order, "cluster", None)  # noqa: SLF001
        assert exc.value.rule == "session_seal_invalid"

        with pytest.raises(integrity.StoreIntegrityError) as exc:
            sessions.resume(conn, sid, "continue")
        assert exc.value.rule == "session_seal_invalid"

        with pytest.raises(integrity.StoreIntegrityError) as exc:
            sessions.recompose(conn, sid)
        assert exc.value.rule == "session_seal_invalid"

    # Clearing seal = NULL alongside role escalation is still strictly refused
    with db.write(conn):
        conn.execute("UPDATE sessions SET role = 'integrator', seal = NULL WHERE session_id = ?",
                     (sid,))
    tampered = sessions.session_row(conn, sid)
    for call in (
        lambda: sessions._compose(conn, tampered, order, "cluster", None),  # noqa: SLF001
        lambda: sessions.resume(conn, sid, "continue"),
        lambda: sessions.recompose(conn, sid),
    ):
        with pytest.raises(integrity.StoreIntegrityError) as exc:
            call()
        assert exc.value.rule == "session_seal_missing"

    # Editing sessions.task_id via raw SQL is refused
    with db.write(conn):
        conn.execute("UPDATE sessions SET role = 'worker', task_id = ?, seal = ?"
                     " WHERE session_id = ?", (OTHER_TASK, orig_seal, sid))
    tampered = sessions.session_row(conn, sid)
    for call in (
        lambda: sessions._compose(conn, tampered, order, "cluster", None),  # noqa: SLF001
        lambda: sessions.resume(conn, sid, "continue"),
        lambda: sessions.recompose(conn, sid),
    ):
        with pytest.raises(integrity.StoreIntegrityError) as exc:
            call()
        assert exc.value.rule == "session_seal_invalid"

    refusals = _guard_refused(conn)
    assert len(refusals) >= 15
    assert any(r["rule"] == "session_seal_invalid" and r["session_id"] == sid for r in refusals)
    assert any(r["rule"] == "session_seal_missing" and r["session_id"] == sid for r in refusals)


# -- attack 2: editing tasks.branch via raw SQL + layout cross-check


def test_editing_task_branch_via_raw_sql_and_layout_cross_check(conn, world):
    _, _, worker = world
    sid = worker["session_id"]
    order = orders.order_row(conn, "o-1")
    orig_task = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (TASK,)).fetchone()
    orig_seal = orig_task["seal"]

    # Raw SQL edits without valid seal are refused by HMAC verification
    for bad_branch in ("main", f"cluster/{CID}", f"work/{CID}/{OTHER_TASK}",
                       f"work/{CID}/{TASK}-r0", f"work/{CID}/{TASK}-r1", ""):
        with db.write(conn):
            conn.execute("UPDATE tasks SET branch = ?, seal = ? WHERE task_id = ?",
                         (bad_branch, orig_seal, TASK))

        with pytest.raises(integrity.StoreIntegrityError) as exc:
            sessions._compose(conn, worker, order, "cluster", None)  # noqa: SLF001
        assert exc.value.rule == "task_seal_invalid"

        with pytest.raises(integrity.StoreIntegrityError) as exc:
            sessions.resume(conn, sid, "continue")
        assert exc.value.rule == "task_seal_invalid"

        with pytest.raises(integrity.StoreIntegrityError) as exc:
            sessions.recompose(conn, sid)
        assert exc.value.rule == "task_seal_invalid"

    # Defense-in-depth (Fix Option 3): even with a forged valid seal, invalid branch names fail
    for bad_branch in ("main", f"cluster/{CID}", f"work/{CID}/{OTHER_TASK}",
                       f"work/{CID}/{TASK}-r0", f"work/{CID}/{TASK}-r-1",
                       f"work/{CID}/{TASK}-r01", f"work/{CID}/{TASK}/extra", ""):
        forged = integrity.task_seal(TASK, "o-1", bad_branch)
        with db.write(conn):
            conn.execute("UPDATE tasks SET branch = ?, seal = ? WHERE task_id = ?",
                         (bad_branch, forged, TASK))

        with pytest.raises(integrity.StoreIntegrityError) as exc:
            sessions._compose(conn, worker, order, "cluster", None)  # noqa: SLF001
        assert exc.value.rule == "task_branch_mismatch"

        with pytest.raises(integrity.StoreIntegrityError) as exc:
            sessions.resume(conn, sid, "continue")
        assert exc.value.rule == "task_branch_mismatch"

    # A legitimately sealed reopen branch `<base>-r<positive-int>` succeeds
    reopen_b = layout.reopen_branch(CID, TASK, 2, order["default_branch"])
    seal = integrity.task_seal(TASK, "o-1", reopen_b)
    with db.write(conn):
        conn.execute("UPDATE tasks SET branch = ?, seal = ? WHERE task_id = ?",
                     (reopen_b, seal, TASK))
    composed = sessions._compose(conn, worker, order, "cluster", None)  # noqa: SLF001
    assert composed.settings["env"]["CLUSTER_BRANCH"] == reopen_b
    assert any(r["rule"] == "task_branch_mismatch" for r in _guard_refused(conn))


# -- attack 3: editing sessions.cwd via raw SQL + layout cross-check


def test_editing_session_cwd_via_raw_sql_and_layout_cross_check(conn, world, tmp_path):
    _, _, worker = world
    sid = worker["session_id"]
    order = orders.order_row(conn, "o-1")
    evil_dir = tmp_path / "evil-cwd"
    evil_dir.mkdir()

    # Raw SQL edit without updating seal -> refused by HMAC seal verification
    with db.write(conn):
        conn.execute("UPDATE sessions SET cwd = ? WHERE session_id = ?", (str(evil_dir), sid))
    tampered = sessions.session_row(conn, sid)

    with pytest.raises(integrity.StoreIntegrityError) as exc:
        sessions.resume(conn, sid, "continue")
    assert exc.value.rule == "session_seal_invalid"

    with pytest.raises(integrity.StoreIntegrityError) as exc:
        sessions._compose(conn, tampered, order, "cluster", None)  # noqa: SLF001
    assert exc.value.rule == "session_seal_invalid"

    with pytest.raises(integrity.StoreIntegrityError) as exc:
        sessions.recompose(conn, sid)
    assert exc.value.rule == "session_seal_invalid"

    # Defense-in-depth (Fix Option 3): even with a forged valid seal, wrong cwd fails layout check
    forged = integrity.session_seal(sid, "o-1", "worker", TASK, str(evil_dir))
    with db.write(conn):
        conn.execute("UPDATE sessions SET cwd = ?, seal = ? WHERE session_id = ?",
                     (str(evil_dir), forged, sid))
    tampered = sessions.session_row(conn, sid)

    with pytest.raises(integrity.StoreIntegrityError) as exc:
        sessions.resume(conn, sid, "continue")
    assert exc.value.rule == "session_cwd_mismatch"

    with pytest.raises(integrity.StoreIntegrityError) as exc:
        sessions._compose(conn, tampered, order, "cluster", None)  # noqa: SLF001
    assert exc.value.rule == "session_cwd_mismatch"

    assert any(r["rule"] == "session_cwd_mismatch" for r in _guard_refused(conn))


# -- normal flow & migration backfill


def test_normal_spawn_resume_recompose_succeed_with_seals(conn, world, fake_claude):
    _, wt, worker = world
    sid = worker["session_id"]
    assert worker["seal"] and worker["seal"].startswith("v1:")
    sessions.recompose(conn, sid)
    resumed = sessions.resume(conn, sid, "carry on")
    assert resumed["state"] == "working"
    assert resumed["cwd"] == str(wt)


def test_v5_store_migration_backfills_seals_and_detects_later_tampering(cluster_home):
    path = home.db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = sqlite3.connect(path)
    for ver in (1, 2, 3, 4, 5):
        for stmt in schema.MIGRATIONS[ver]:
            raw.execute(stmt)
    raw.execute("INSERT INTO meta (key, value) VALUES ('schema_version', '5')")
    raw.execute(
        "INSERT INTO orders (order_id, cluster_id, args_hash, project, repo, kind, title,"
        " brief, ci_timeout_min, default_branch, state, created_at, updated_at)"
        " VALUES ('o-1', ?, 'h', 'p', 'a/b', 'work', 't', 'b', 45, 'main', 'running', 1, 1)",
        (CID,),
    )
    branch = f"work/{CID}/{TASK}"
    wt = layout.task_worktree(CID, TASK, cluster_home)
    raw.execute(
        "INSERT INTO tasks (task_id, order_id, kind, title, brief, state, branch,"
        " created_at, updated_at) VALUES (?, 'o-1', 'work', 't', 'b', 'running', ?, 1, 1)",
        (TASK, branch),
    )
    raw.execute(
        "INSERT INTO sessions (session_id, name, order_id, task_id, role, cwd, state,"
        " created_at) VALUES ('s-migrated', 'n', 'o-1', ?, 'worker', ?, 'idle', 1)",
        (TASK, str(wt)),
    )
    raw.commit()
    raw.close()

    conn = db.connect()
    try:
        assert schema.version(conn) == 6
        s = sessions.session_row(conn, "s-migrated")
        t = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (TASK,)).fetchone()
        assert s["seal"] and s["seal"].startswith("v1:")
        assert t["seal"] and t["seal"].startswith("v1:")
        integrity.verify_session(conn, s)
        integrity.verify_task(conn, t)

        # Post-migration tampering is caught immediately
        with db.write(conn):
            conn.execute("UPDATE sessions SET role = 'lead' WHERE session_id = 's-migrated'")
        with pytest.raises(integrity.StoreIntegrityError) as exc:
            integrity.verify_session(conn, sessions.session_row(conn, "s-migrated"))
        assert exc.value.rule == "session_seal_invalid"
    finally:
        conn.close()
