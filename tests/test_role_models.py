"""A model and an effort per role on the order (docs/client.md, "The order file"): the order
file's `models` and `efforts` tables, `cluster push --role-model/--role-effort`, their checks at
push against the order's vendor, schema 3, and the precedence a session's model and effort
follow: the task's override, then the order's per-role value, then the order's `model` /
`effort`, then the bundle's role"""

import json
import sqlite3

import pytest
import rows

from cluster import db, harness, home, idempotency, layout, orders, schema, sessions
from cluster.thin_client import orderfile
from cluster.vendors import agy


def push(cli, order_id="o-1", *extra):
    return cli("push", "--order-id", order_id, "--project", "p", "--repo", "acme/app",
               "--default-branch", "main", "--title", f"title {order_id}", "--brief", "do it",
               "--ci-check", "ci", *extra)


def rejected(conn):
    return [json.loads(r["payload"])["reason"] for r in conn.execute(
        "SELECT payload FROM events WHERE type = 'rejected' ORDER BY id")]


def _order(tmp_path, **extra):
    raw = {"kind": "work_order", "project": "p", "repo": "a/b", "default_branch": "main",
           "title": "t", "brief": "b", "ci_checks": ["ci"], **extra}
    return orderfile.parse(raw, tmp_path)


def _session(conn, order_id, role, task_id=None, model=None, effort=None):
    """The row a spawn would record for `role` (nothing runs)"""
    if task_id is not None:
        if conn.execute("SELECT 1 FROM tasks WHERE task_id = ?", (task_id,)).fetchone() is None:
            rows.task(conn, task_id, "running", order_id=order_id)
        order = orders.order_row(conn, order_id)
        layout.task_worktree(order["cluster_id"], task_id).mkdir(parents=True, exist_ok=True)
    return sessions._find_or_insert(  # noqa: SLF001
        conn, orders.order_row(conn, order_id), role, task_id, "go", None, None, None,
        model=model, effort=effort)


# -- the order file


def test_order_file_models_and_efforts_become_repeated_push_flags(tmp_path):
    order = _order(tmp_path, models={"worker": "gemini-4-neon", "lead": "gemini-4-carbon"},
                   efforts={"reviewer": "low"})
    assert order.models == {"lead": "gemini-4-carbon", "worker": "gemini-4-neon"}
    assert order.efforts == {"reviewer": "low"}
    options = order.push_options(tmp_path / "brief.md")
    assert [o for o in options if o[0] in ("role-model", "role-effort")] == [
        ("role-model", "lead=gemini-4-carbon"), ("role-model", "worker=gemini-4-neon"),
        ("role-effort", "reviewer=low")]
    plain = _order(tmp_path)
    assert plain.models == {} and plain.efforts == {}
    assert not [o for o in plain.push_options(tmp_path / "b.md")
                if o[0] in ("role-model", "role-effort")]


@pytest.mark.parametrize("value", [["lead"], "lead=x", {"lead": 3}, {"lead": " "}, {" ": "x"}])
def test_order_file_models_must_be_a_table_of_names(tmp_path, value):
    with pytest.raises(orderfile.OrderFileError, match="models must be a table"):
        _order(tmp_path, models=value)
    with pytest.raises(orderfile.OrderFileError, match="efforts must be a table"):
        _order(tmp_path, efforts=value)


def test_order_file_refuses_roles_that_collide_once_stripped(tmp_path):
    for key in ("models", "efforts"):
        with pytest.raises(orderfile.OrderFileError,
                           match=f"{key}: role 'worker' given twice"):
            _order(tmp_path, **{key: {"worker": "a", " worker": "b"}})


def test_order_file_refuses_a_role_with_an_equals_sign(tmp_path):
    """`"lead=x" = "m"` would become `--role-model lead=x=m`: role `lead`, model `x=m`"""
    for key in ("models", "efforts"):
        with pytest.raises(orderfile.OrderFileError,
                           match=f"{key}: a role name has no '=': 'lead=x'"):
            _order(tmp_path, **{key: {"lead=x": "m"}})


def test_order_file_from_toml_with_inline_tables(tmp_path):
    path = tmp_path / "o.toml"
    path.write_text('kind = "work_order"\nproject = "p"\nrepo = "a/b"\n'
                    'default_branch = "main"\ntitle = "t"\nbrief = "b"\n'
                    'ci_checks = ["ci"]\nvendor = "agy"\n'
                    'models = {lead = "gemini-4-carbon", worker = "gemini-4-neon"}\n')
    assert orderfile.load(path).models == {"lead": "gemini-4-carbon",
                                           "worker": "gemini-4-neon"}


# -- push


def test_push_records_per_role_models_and_efforts(cli, conn):
    code, out = push(cli, "o-1", "--role-model", "worker=sonnet", "--role-model", "lead=opus",
                     "--role-effort", "reviewer=low")
    assert code == 0, out
    row = conn.execute("SELECT role_models, role_efforts FROM orders").fetchone()
    assert json.loads(row["role_models"]) == {"lead": "opus", "worker": "sonnet"}
    assert json.loads(row["role_efforts"]) == {"reviewer": "low"}
    assert push(cli, "o-2")[0] == 0
    plain = conn.execute("SELECT role_models, role_efforts FROM orders"
                         " WHERE order_id = 'o-2'").fetchone()
    assert tuple(plain) == (None, None)


def test_push_refuses_an_unknown_role(cli, conn):
    code, out = push(cli, "o-1", "--role-model", "coder=opus")
    assert (code, out["error"]) == (2, "bad_args")
    assert out["detail"] == ("--role-model: unknown role 'coder'; the roles are lead, worker,"
                             " reviewer, integrator")
    code, out = push(cli, "o-2", "--role-effort", "tester=low")
    assert (code, out["error"]) == (2, "bad_args") and "unknown role 'tester'" in out["detail"]
    assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0
    assert rejected(conn) == ["bad_args", "bad_args"]


def test_push_checks_each_role_model_against_the_vendor(cli, conn):
    code, out = push(cli, "o-1", "--vendor", "agy", "--role-model", "lead=gemini-4-carbon",
                     "--role-model", "worker=opus")
    assert (code, out["error"]) == (2, "bad_args")
    assert out["detail"] == "--role-model worker: 'opus' is not a model name agy takes"
    code, out = push(cli, "o-2", "--role-model", "worker=x; rm -rf /")
    assert (code, out["error"]) == (2, "bad_args") and "claude takes" in out["detail"]
    assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0


def test_push_checks_each_role_effort_against_the_vendor(cli, conn):
    code, out = push(cli, "o-1", "--vendor", "agy", "--role-effort", "reviewer=max")
    assert (code, out["error"]) == (1, "bad_effort")
    assert out["detail"] == "--role-effort reviewer: agy takes effort low, medium, high"
    assert push(cli, "o-2", "--vendor", "agy", "--role-effort", "reviewer=low")[0] == 0


@pytest.mark.parametrize("flag", ["worker", "=opus", "worker=", "worker= "])
def test_push_refuses_a_malformed_role_value(cli, conn, flag):
    code, out = push(cli, "o-1", "--role-model", flag)
    assert (code, out["error"]) == (2, "bad_args"), out
    assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0


def test_push_refuses_a_role_named_twice(cli, conn):
    code, out = push(cli, "o-1", "--role-model", "worker=opus", "--role-model", "worker=sonnet")
    assert (code, out["error"]) == (2, "bad_args")
    assert out["detail"] == "--role-model: role 'worker' given twice"


def test_push_hash_without_role_values_is_unchanged_and_with_them_differs(cli, conn):
    plain = orders.normalise(order_id="o-1", project="p", repo="acme/app",
                             default_branch="main", title="t", brief="b", ci_checks=["ci"])
    assert "role_models" not in plain.hashed() and "role_efforts" not in plain.hashed()
    with_roles = orders.normalise(order_id="o-1", project="p", repo="acme/app",
                                  default_branch="main", title="t", brief="b", ci_checks=["ci"],
                                  role_models={"worker": "sonnet"})
    assert with_roles.digest() == idempotency.args_hash(
        {**plain.hashed(), "role_models": {"worker": "sonnet"}})
    assert push(cli, "o-1", "--role-model", "worker=sonnet")[0] == 0
    code, dup = push(cli, "o-1", "--role-model", "worker=sonnet")
    assert code == 0 and dup["duplicate"] is True
    code, out = push(cli, "o-1", "--role-model", "worker=opus")
    assert (code, out["error"]) == (1, "order_id_reused")


# -- the session's model and effort


def _agy_launch(conn, order_id, role):
    """The session row for `role` and what agy is launched with (its composed spec)"""
    row = _session(conn, order_id, role, None if role == "lead" else "t-0000000a")
    composed = sessions._compose(  # noqa: SLF001
        conn, row, orders.order_row(conn, order_id), "cluster", None)
    return row, composed.settings


def test_motivating_agy_order_runs_each_role_on_its_model(cli, conn):
    """An agy order with an order-wide `--model`: the lead and the reviewer run on
    gemini-4-carbon and the workers on gemini-4-neon, from the order alone (no custom bundle);
    the integrator, not in the table, gets the order's `--model`; the worker's per-role effort
    reaches agy's launch too"""
    code, out = push(cli, "o-1", "--vendor", "agy", "--model", "gemini-4-x",
                     "--role-model", "lead=gemini-4-carbon",
                     "--role-model", "worker=gemini-4-neon",
                     "--role-model", "reviewer=gemini-4-carbon", "--role-effort", "worker=low")
    assert code == 0, out
    with db.write(conn):
        conn.execute("UPDATE orders SET state = 'running'")
    want = {"lead": "gemini-4-carbon", "worker": "gemini-4-neon",
            "reviewer": "gemini-4-carbon", "integrator": "gemini-4-x"}
    for role in harness.ROLES:
        row, launch = _agy_launch(conn, "o-1", role)
        assert (row["model"], launch["model"]) == (want[role], want[role]), role
        assert launch["vendor"] == "agy" and launch["role"] == role
    _, worker = _agy_launch(conn, "o-1", "worker")
    assert worker["effort"] == "low"
    _, lead = _agy_launch(conn, "o-1", "lead")
    assert lead["effort"] == harness.load_default().roles["lead"]["effort"]


def test_agy_role_not_in_the_table_without_an_order_model_runs_agys_default(cli, conn):
    code, out = push(cli, "o-1", "--vendor", "agy", "--role-model", "worker=gemini-4-neon")
    assert code == 0, out
    with db.write(conn):
        conn.execute("UPDATE orders SET state = 'running'")
    _, integrator = _agy_launch(conn, "o-1", "integrator")
    assert integrator["model"] == agy.DEFAULT_MODEL


def _order_with(conn, *, model=None, effort=None, role_models=None, role_efforts=None):
    rows.order(conn, "o-1", "running", cluster_id="k-0000000a")
    with db.write(conn):
        conn.execute("UPDATE orders SET model = ?, effort = ?, role_models = ?,"
                     " role_efforts = ?",
                     (model, effort, role_models and json.dumps(role_models),
                      role_efforts and json.dumps(role_efforts)))


def test_precedence_task_override_then_role_then_order_then_bundle(conn):
    _order_with(conn, model="sonnet", effort="medium",
                role_models={"worker": "haiku"}, role_efforts={"worker": "low"})
    worker = _session(conn, "o-1", "worker", "t-0000000a")
    assert (worker["model"], worker["effort"]) == ("haiku", "low")  # the role's, over the order's
    overridden = _session(conn, "o-1", "worker", "t-0000000b", model="opus", effort="max")
    assert (overridden["model"], overridden["effort"]) == ("opus", "max")  # the task's wins
    lead = _session(conn, "o-1", "lead")
    assert (lead["model"], lead["effort"]) == ("sonnet", "medium")  # no role value: the order's


def test_a_role_value_beats_the_bundle_and_no_values_keep_todays_behaviour(conn):
    bundle = harness.load_default()
    _order_with(conn, role_models={"reviewer": "sonnet"}, role_efforts={"lead": "low"})
    reviewer = _session(conn, "o-1", "reviewer", "t-0000000a")
    assert (reviewer["model"], reviewer["effort"]) == (
        "sonnet", bundle.roles["reviewer"]["effort"])
    lead = _session(conn, "o-1", "lead")
    assert (lead["model"], lead["effort"]) == (bundle.roles["lead"]["model"], "low")


def test_an_order_without_role_values_resolves_as_before(conn):
    bundle = harness.load_default()
    _order_with(conn)
    for role in harness.ROLES:
        row = _session(conn, "o-1", role, None if role == "lead" else "t-0000000a")
        assert (row["model"], row["effort"]) == (bundle.roles[role]["model"],
                                                 bundle.roles[role]["effort"])


# -- schema 3


def _v2_store(path):
    c = sqlite3.connect(path)
    for statement in (*schema.V1, *schema.V2):
        c.execute(statement)
    c.execute("INSERT INTO meta (key, value) VALUES ('schema_version', '2')")
    c.execute("INSERT INTO orders (order_id, cluster_id, args_hash, project, repo, kind, title,"
              " brief, ci_timeout_min, default_branch, state, created_at, updated_at)"
              " VALUES ('o-old', 'k-0000000a', 'h', 'p', 'a/b', 'work', 't', 'b', 45, 'main',"
              " 'running', 1, 1)")
    c.commit()
    c.close()


def test_a_version_2_store_migrates_in_place(cluster_home):
    path = home.db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    _v2_store(path)
    migrated = db.connect()
    assert schema.version(migrated) == schema.SCHEMA_VERSION == 3
    old = migrated.execute("SELECT role_models, role_efforts FROM orders").fetchone()
    assert tuple(old) == (None, None)
    row = _session(migrated, "o-old", "lead")
    assert row["model"] == harness.load_default().roles["lead"]["model"]
