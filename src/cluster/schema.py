# cluster hook protocol 1
"""The store's schema, frozen in build step 3 (design 3.1)

Later steps add no tables or columns without a spec change. JSON columns: `depends_on,
ci_checks, paths, usage, args, result, payload`. Times are REAL Unix seconds.

Version 2 (docs/vendors.md): `orders.vendor` and `sessions.vendor`, the session CLI, `claude`
for every row from before. A fresh store runs every migration in turn, so it ends with the
same schema as a migrated one.

Version 3 (docs/client.md, "The order file"): `orders.role_models` and `orders.role_efforts`,
a model and an effort per role (JSON objects `{role: value}`), NULL for an order that names
none, every row from before among them.

Version 4: `orders.role_subclusters` (JSON `{role: bool}`, NULL when omitted) and
`orders.validation_contract` (NULL when omitted or default `outer_owns_review`).

Version 5 (docs/decisions/experiments.md): `orders.experiment_id`, `orders.base_sha`, and the
`experiments`, `experiment_arms`, and `experiment_judgements` tables.

Version 6 (issue #173, Section D): `sessions.seal` and `tasks.seal` HMAC integrity seals.
"""

import sqlite3
from pathlib import Path

SCHEMA_VERSION = 6

#: Version 1: every table the spec names, created in one migration
V1: tuple[str, ...] = (
    """CREATE TABLE meta (
        key   TEXT PRIMARY KEY,
        value TEXT
    )""",
    """CREATE TABLE orders (
        order_id       TEXT PRIMARY KEY,
        cluster_id     TEXT NOT NULL UNIQUE,
        args_hash      TEXT NOT NULL,
        project        TEXT NOT NULL,
        repo           TEXT NOT NULL,
        kind           TEXT NOT NULL,
        pr             INTEGER,
        title          TEXT NOT NULL,
        brief          TEXT NOT NULL,
        depends_on     TEXT NOT NULL DEFAULT '[]',
        ci_checks      TEXT NOT NULL DEFAULT '[]',
        test_cmd       TEXT,
        ci_timeout_min INTEGER NOT NULL,
        model          TEXT,
        effort         TEXT,
        bundle         TEXT,
        default_branch TEXT NOT NULL,
        state          TEXT NOT NULL,
        reason         TEXT,
        lead_respawns  INTEGER NOT NULL DEFAULT 0,
        main_pr        INTEGER,
        main_pr_head   TEXT,
        synced_main_sha TEXT,
        created_at     REAL NOT NULL,
        released_at    REAL,
        paused_at      REAL,
        cleaned_at     REAL,
        updated_at     REAL NOT NULL
    )""",
    "CREATE INDEX orders_project_state ON orders (project, state, created_at)",
    """CREATE TABLE tasks (
        task_id      TEXT PRIMARY KEY,
        order_id     TEXT NOT NULL,
        kind         TEXT NOT NULL,
        title        TEXT NOT NULL,
        brief        TEXT NOT NULL,
        state        TEXT NOT NULL,
        reason       TEXT,
        branch       TEXT,
        asked_from   TEXT,
        pr           INTEGER,
        delivered_at REAL,
        created_at   REAL NOT NULL,
        updated_at   REAL NOT NULL
    )""",
    "CREATE INDEX tasks_order ON tasks (order_id, state)",
    """CREATE TABLE edges (
        edge_id    TEXT PRIMARY KEY,
        project    TEXT NOT NULL,
        kind       TEXT NOT NULL,
        from_type  TEXT NOT NULL,
        from_id    TEXT NOT NULL,
        to_type    TEXT NOT NULL,
        to_id      TEXT NOT NULL,
        paths      TEXT NOT NULL DEFAULT '[]',
        state      TEXT NOT NULL,
        reason     TEXT,
        created_at REAL NOT NULL
    )""",
    "CREATE INDEX edges_project ON edges (project, state)",
    "CREATE INDEX edges_to ON edges (to_type, to_id)",
    """CREATE TABLE sessions (
        session_id        TEXT PRIMARY KEY,
        name              TEXT NOT NULL UNIQUE,
        claude_session_id TEXT,
        short_id          TEXT,
        order_id          TEXT NOT NULL,
        task_id           TEXT,
        role              TEXT NOT NULL,
        parent_session_id TEXT,
        cwd               TEXT,
        settings_path     TEXT,
        transcript_path   TEXT,
        state             TEXT NOT NULL,
        start_context     INTEGER,
        last_wake_calls   INTEGER,
        last_wake_reads   INTEGER,
        usage             TEXT,
        last_turn_at      REAL,
        bundle            TEXT,
        model             TEXT,
        effort            TEXT,
        respawns          INTEGER NOT NULL DEFAULT 0,
        last_hook_at      REAL,
        transcript_offset INTEGER NOT NULL DEFAULT 0,
        events_after      INTEGER NOT NULL DEFAULT 0,
        events_after_at   REAL,
        waiting_since     REAL,
        stopped_at        REAL,
        stalled_at        REAL,
        created_at        REAL NOT NULL
    )""",
    "CREATE INDEX sessions_order ON sessions (order_id, task_id)",
    """CREATE TABLE questions (
        question_id      TEXT PRIMARY KEY,
        order_id         TEXT NOT NULL,
        asker_session_id TEXT NOT NULL,
        owner            TEXT NOT NULL,
        level            INTEGER NOT NULL,
        text             TEXT NOT NULL,
        state            TEXT NOT NULL,
        deadline         REAL,
        claimed_by       TEXT,
        claimed_at       REAL,
        answer           TEXT,
        answered_by      TEXT,
        answered_at      REAL,
        answer_delivered_at REAL,
        created_at       REAL NOT NULL
    )""",
    "CREATE INDEX questions_owner ON questions (owner, state)",
    "CREATE INDEX questions_order ON questions (order_id, state)",
    """CREATE TABLE messages (
        id            INTEGER PRIMARY KEY AUTOINCREMENT,
        order_id      TEXT NOT NULL,
        to_session_id TEXT,
        sender        TEXT NOT NULL,
        body          TEXT NOT NULL,
        created_at    REAL NOT NULL,
        delivered_at  REAL,
        via           TEXT
    )""",
    "CREATE INDEX messages_to ON messages (order_id, to_session_id, delivered_at)",
    """CREATE TABLE prs (
        order_id            TEXT NOT NULL,
        number              INTEGER NOT NULL,
        task_id             TEXT,
        base                TEXT,
        head_sha            TEXT,
        verified_sha        TEXT,
        ci_state            TEXT,
        ci_deadline         REAL,
        review_state        TEXT,
        reviewer_session_id TEXT,
        state               TEXT NOT NULL,
        url                 TEXT,
        test_state          TEXT,
        review_notes        TEXT,
        merge_sha           TEXT,
        queued_at           REAL,
        created_at          REAL NOT NULL,
        updated_at          REAL NOT NULL,
        PRIMARY KEY (order_id, number)
    )""",
    """CREATE TABLE touched_paths (
        task_id    TEXT NOT NULL,
        path       TEXT NOT NULL,
        session_id TEXT,
        PRIMARY KEY (task_id, path)
    )""",
    """CREATE TABLE verb_calls (
        tool_use_id       TEXT PRIMARY KEY,
        claude_session_id TEXT,
        session_id        TEXT,
        command           TEXT NOT NULL,
        created_at        REAL NOT NULL,
        consumed_at       REAL
    )""",
    "CREATE INDEX verb_calls_open ON verb_calls (consumed_at, created_at)",
    """CREATE TABLE commands (
        command_id TEXT PRIMARY KEY,
        verb       TEXT NOT NULL,
        issuer     TEXT NOT NULL,
        order_id   TEXT,
        mode       TEXT NOT NULL CHECK (mode IN ('S', 'A')),
        args       TEXT NOT NULL,
        args_hash  TEXT NOT NULL,
        state      TEXT NOT NULL,
        result     TEXT,
        error      TEXT,
        created_at REAL NOT NULL,
        applied_at REAL
    )""",
    "CREATE INDEX commands_state ON commands (state, created_at)",
    """CREATE TABLE trust (
        path     TEXT PRIMARY KEY,
        order_id TEXT
    )""",
    """CREATE TABLE events (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        ts         REAL NOT NULL,
        type       TEXT NOT NULL,
        project    TEXT,
        order_id   TEXT,
        cluster_id TEXT,
        payload    TEXT NOT NULL
    )""",
    "CREATE INDEX events_order ON events (order_id, id)",
    "CREATE INDEX events_type ON events (type, id)",
)

#: Version 2: the session CLI of an order and of each session (docs/vendors.md)
V2: tuple[str, ...] = (
    "ALTER TABLE orders ADD COLUMN vendor TEXT NOT NULL DEFAULT 'claude'",
    "ALTER TABLE sessions ADD COLUMN vendor TEXT NOT NULL DEFAULT 'claude'",
)

#: Version 3: a model and an effort per role on the order (docs/client.md)
V3: tuple[str, ...] = (
    "ALTER TABLE orders ADD COLUMN role_models TEXT",
    "ALTER TABLE orders ADD COLUMN role_efforts TEXT",
)

#: Version 4: per-role subcluster overrides and validation contract on the order
V4: tuple[str, ...] = (
    "ALTER TABLE orders ADD COLUMN role_subclusters TEXT",
    "ALTER TABLE orders ADD COLUMN validation_contract TEXT",
)

#: Version 5: N-arm experiments, arms, blind judgements, and experiment/base_sha order columns
V5: tuple[str, ...] = (
    "ALTER TABLE orders ADD COLUMN experiment_id TEXT",
    "ALTER TABLE orders ADD COLUMN base_sha TEXT",
    "CREATE INDEX orders_experiment ON orders (experiment_id)",
    """CREATE TABLE experiments (
        exp_id         TEXT PRIMARY KEY,
        project        TEXT NOT NULL,
        repo           TEXT NOT NULL,
        default_branch TEXT NOT NULL,
        title          TEXT NOT NULL,
        brief          TEXT NOT NULL,
        base_sha       TEXT NOT NULL,
        state          TEXT NOT NULL,
        winner_arm     TEXT,
        spec_hash      TEXT NOT NULL,
        created_at     REAL NOT NULL,
        released_at    REAL,
        decided_at     REAL,
        updated_at     REAL NOT NULL
    )""",
    "CREATE INDEX experiments_project_state ON experiments (project, state, created_at)",
    """CREATE TABLE experiment_arms (
        exp_id            TEXT NOT NULL,
        arm_name          TEXT NOT NULL,
        arm_order         INTEGER NOT NULL DEFAULT 0,
        order_id          TEXT NOT NULL UNIQUE,
        description       TEXT,
        profile_json      TEXT NOT NULL,
        harness_spec_json TEXT NOT NULL,
        diff_stat_json    TEXT,
        created_at        REAL NOT NULL,
        PRIMARY KEY (exp_id, arm_name)
    )""",
    """CREATE TABLE experiment_judgements (
        judgement_id   TEXT PRIMARY KEY,
        exp_id         TEXT NOT NULL,
        session_id     TEXT,
        judge_vendor   TEXT NOT NULL,
        judge_model    TEXT,
        judge_effort   TEXT,
        seed           INTEGER NOT NULL,
        label_map_json TEXT NOT NULL,
        state          TEXT NOT NULL,
        winner_arm     TEXT,
        ranking_json   TEXT,
        scores_json    TEXT,
        raw_json       TEXT,
        error          TEXT,
        created_at     REAL NOT NULL,
        completed_at   REAL
    )""",
    "CREATE INDEX experiment_judgements_exp ON experiment_judgements (exp_id, created_at)",
)

#: Version 6: HMAC integrity seals on security-critical `sessions` and `tasks` columns
V6: tuple[str, ...] = (
    "ALTER TABLE sessions ADD COLUMN seal TEXT",
    "ALTER TABLE tasks ADD COLUMN seal TEXT",
)

MIGRATIONS: dict[int, tuple[str, ...]] = {1: V1, 2: V2, 3: V3, 4: V4, 5: V5, 6: V6}

#: Indexes added within a schema version: no table or column changes, so the version stays and
#: a store opens with or without them, by code from before or after. Each is created on open
#: when missing. `commands_order_verb`: an order's applied commands of one verb (its reviews).
ADDITIVE_INDEXES: dict[str, str] = {
    "commands_order_verb": "CREATE INDEX IF NOT EXISTS commands_order_verb"
                           " ON commands (order_id, verb)",
}


class SchemaTooNew(RuntimeError):
    pass


def version(conn: sqlite3.Connection) -> int:
    has_meta = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'meta'").fetchone()
    if not has_meta:
        return 0
    row = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
    return int(row[0]) if row else 0


def _db_home(conn: sqlite3.Connection) -> Path | None:
    """The cluster home inferred from `conn`'s main database file, or None for `:memory:`."""
    rows = conn.execute("PRAGMA database_list").fetchall()
    db_file = next((str(r[2]) for r in rows if len(r) >= 3 and r[1] == "main"), "")
    if not db_file or db_file == ":memory:":
        return None
    return Path(db_file).parent


def _record_schema_too_new(conn: sqlite3.Connection, current: int, detail: str) -> None:
    """Best-effort write of `$CLUSTER_HOME/run/schema-too-new.json` from the DB path.
    Lazy-imports `procs` only on this error path so normal hook imports stay minimal;
    never raises or masks `SchemaTooNew`."""
    try:
        db_home = _db_home(conn)
        if db_home is None:
            return
        from . import procs

        procs.record_schema_too_new(
            db_home,
            store_schema=current,
            code_schema=SCHEMA_VERSION,
            detail=detail,
        )
    except Exception:  # noqa: BLE001 - best-effort marker, never masks SchemaTooNew
        pass


def _backfill_v6_seals(conn: sqlite3.Connection) -> None:
    """Seal pre-existing `sessions` and `tasks` rows during v5 -> v6 migration.

    Lazy-imports `integrity` only when there are rows to seal so fresh DBs and hooks keep
    minimal imports and do not create `seal.key` until a row is actually sealed."""
    has_rows = (
        conn.execute("SELECT 1 FROM sessions WHERE seal IS NULL LIMIT 1").fetchone() is not None
        or conn.execute("SELECT 1 FROM tasks WHERE seal IS NULL LIMIT 1").fetchone() is not None
    )
    if not has_rows:
        return
    from . import integrity

    integrity.backfill_seals(conn, home=_db_home(conn))


def migrate(conn: sqlite3.Connection) -> int:
    """Bring the store to SCHEMA_VERSION; safe to race, each step under BEGIN IMMEDIATE"""
    current = version(conn)
    if current == SCHEMA_VERSION:
        _ensure_indexes(conn)
        return current
    if current > SCHEMA_VERSION:
        detail = f"store schema {current} is newer than this cluster ({SCHEMA_VERSION})"
        _record_schema_too_new(conn, current, detail)
        raise SchemaTooNew(detail)
    conn.execute("BEGIN IMMEDIATE")
    try:
        current = version(conn)  # another process may have migrated while we waited
        if current > SCHEMA_VERSION:
            detail = f"store schema {current} is newer than this cluster ({SCHEMA_VERSION})"
            _record_schema_too_new(conn, current, detail)
            raise SchemaTooNew(detail)
        for target in range(current + 1, SCHEMA_VERSION + 1):
            for statement in MIGRATIONS[target]:
                conn.execute(statement)
            if target == 6:
                _backfill_v6_seals(conn)
            conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('schema_version', ?)",
                         (str(target),))
    except BaseException:
        conn.rollback()
        raise
    conn.commit()
    _ensure_indexes(conn)
    return SCHEMA_VERSION


def _ensure_indexes(conn: sqlite3.Connection) -> None:
    """Create the missing `ADDITIVE_INDEXES` (a read when none is missing)"""
    have = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
    missing = [sql for name, sql in ADDITIVE_INDEXES.items() if name not in have]
    if not missing:
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        for sql in missing:
            conn.execute(sql)
    except BaseException:
        conn.rollback()
        raise
    conn.commit()

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
