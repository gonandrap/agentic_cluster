"""Store rows for the graph tests, inserted in order so creation order follows the call order"""

import sqlite3

from cluster import db, machines, overlap


def order(conn: sqlite3.Connection, order_id: str, state: str = "running", project: str = "p",
          bundle: str | None = None, created_at: float = 1.0,
          experiment_id: str | None = None) -> None:
    with db.write(conn):
        conn.execute(
            "INSERT INTO orders (order_id, cluster_id, args_hash, project, repo, kind, title,"
            " brief, ci_timeout_min, default_branch, state, bundle, experiment_id, created_at,"
            " updated_at)"
            " VALUES (?, ?, 'h', ?, 'o/r', 'work', ?, 'b', 45, 'main', ?, ?, ?, ?, ?)",
            (order_id, f"k-{order_id}", project, f"order {order_id}", state, bundle,
             experiment_id, created_at, created_at))


def task(conn: sqlite3.Connection, task_id: str, order_id: str, state: str = "running",
         created_at: float = 1.0, delivered_at: float | None = None) -> None:
    with db.write(conn):
        conn.execute(
            "INSERT INTO tasks (task_id, order_id, kind, title, brief, state, delivered_at,"
            " created_at, updated_at) VALUES (?, ?, 'work', ?, 'b', ?, ?, ?, ?)",
            (task_id, order_id, f"task {task_id}", state, delivered_at, created_at,
             created_at))


def touch(conn: sqlite3.Connection, task_id: str, *paths: str) -> None:
    with db.write(conn):
        overlap.record_paths(conn, task_id, paths, session_id="s-w")


def move_task(conn: sqlite3.Connection, task_id: str, frm: str, to: str,
              **sets: object) -> None:
    with db.write(conn):
        machines.move_task(conn, task_id, frm, to, sets=sets or None)


def move_order(conn: sqlite3.Connection, order_id: str, *path: str) -> None:
    """Walk an order through legal moves: move_order(conn, "o", "running", "finishing", ...)"""
    with db.write(conn):
        for frm, to in zip(path, path[1:], strict=False):
            machines.move_order(conn, order_id, frm, to)


def deliver(conn: sqlite3.Connection, task_id: str, at: float) -> None:
    move_task(conn, task_id, "running", "in_queue", delivered_at=at)


def count(conn: sqlite3.Connection, sql: str, *params: object) -> int:
    return conn.execute(sql, params).fetchone()[0]


def events_of(conn: sqlite3.Connection, type_: str) -> int:
    return count(conn, "SELECT COUNT(*) FROM events WHERE type = ?", type_)
