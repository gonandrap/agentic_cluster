"""Minimal rows for tests, inserted straight into the store in a given state"""

import sqlite3

from cluster import db, integrity


def order(conn: sqlite3.Connection, order_id: str = "o-1", state: str = "held",
          project: str = "p", cluster_id: str | None = None, main_pr: int | None = None) -> None:
    with db.write(conn):
        conn.execute(
            "INSERT INTO orders (order_id, cluster_id, args_hash, project, repo, kind, title,"
            " brief, ci_timeout_min, default_branch, state, main_pr, created_at, updated_at)"
            " VALUES (?, ?, 'h', ?, 'o/r', 'work', 't', 'b', 45, 'main', ?, ?, 1, 1)",
            (order_id, cluster_id or f"k-{order_id}", project, state, main_pr))


def task(conn: sqlite3.Connection, task_id: str, state: str, order_id: str = "o-1",
         asked_from: str | None = None, branch: str | None = None) -> None:
    seal = integrity.task_seal(task_id, order_id, branch)
    with db.write(conn):
        conn.execute(
            "INSERT INTO tasks (task_id, order_id, kind, title, brief, state, branch, asked_from,"
            " created_at, updated_at, seal) VALUES (?, ?, 'work', 't', 'b', ?, ?, ?, 1, 1, ?)",
            (task_id, order_id, state, branch, asked_from, seal))


def question(conn: sqlite3.Connection, question_id: str, state: str = "open",
             owner: str = "client", order_id: str = "o-1", deadline: float | None = None,
             level: int = 2) -> None:
    with db.write(conn):
        conn.execute(
            "INSERT INTO questions (question_id, order_id, asker_session_id, owner, level, text,"
            " state, deadline, created_at) VALUES (?, ?, 's-asker', ?, ?, 'why?', ?, ?, 1)",
            (question_id, order_id, owner, level, state, deadline))


def session(conn: sqlite3.Connection, session_id: str, state: str, order_id: str = "o-1",
            task_id: str | None = None, role: str = "worker", cwd: str | None = None) -> None:
    seal = integrity.session_seal(session_id, order_id, role, task_id, cwd)
    with db.write(conn):
        conn.execute(
            "INSERT INTO sessions (session_id, name, order_id, task_id, role, cwd, state,"
            " created_at, seal) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?)",
            (session_id, f"name-{session_id}", order_id, task_id, role, cwd, state, seal))


def command(conn: sqlite3.Connection, command_id: str, state: str,
            order_id: str | None = "o-1") -> None:
    with db.write(conn):
        conn.execute(
            "INSERT INTO commands (command_id, verb, issuer, order_id, mode, args, args_hash,"
            " state, created_at) VALUES (?, 'cancel', 'client', ?, 'A', '{}', 'h', ?, 1)",
            (command_id, order_id, state))


def edge(conn: sqlite3.Connection, edge_id: str, state: str) -> None:
    with db.write(conn):
        conn.execute(
            "INSERT INTO edges (edge_id, project, kind, from_type, from_id, to_type, to_id,"
            " state, created_at) VALUES (?, 'p', 'observed', 'task', 't-b', 'task', 't-a', ?, 1)",
            (edge_id, state))


def pr(conn: sqlite3.Connection, number: int, state: str, order_id: str = "o-1") -> None:
    with db.write(conn):
        conn.execute(
            "INSERT INTO prs (order_id, number, task_id, base, state, created_at, updated_at)"
            " VALUES (?, ?, 't-1', 'cluster/k-1', ?, 1, 1)", (order_id, number, state))


def experiment(conn: sqlite3.Connection, exp_id: str = "exp-00000001", state: str = "held",
               project: str = "p") -> None:
    with db.write(conn):
        conn.execute(
            "INSERT INTO experiments (exp_id, project, repo, default_branch, title, brief,"
            " base_sha, state, spec_hash, created_at, updated_at)"
            " VALUES (?, ?, 'o/r', 'main', 'exp title', 'exp brief', ?, ?, 'sh', 1, 1)",
            (exp_id, project, "a" * 40, state))


def judgement(conn: sqlite3.Connection, judgement_id: str = "j-00000001",
              state: str = "pending", exp_id: str = "exp-00000001") -> None:
    with db.write(conn):
        conn.execute(
            "INSERT INTO experiment_judgements (judgement_id, exp_id, judge_vendor, seed,"
            " label_map_json, state, created_at)"
            " VALUES (?, ?, 'claude', 1, '{\"A\": \"a\", \"B\": \"b\"}', ?, 1)",
            (judgement_id, exp_id, state))
