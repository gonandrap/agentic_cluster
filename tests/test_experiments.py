"""Tests for N-arm experiment spec parsing (`expfile`), harness snapshotting (`avenv` seam),
and experiment lifecycle verbs (`experiments` / `cluster exp`)"""

import json
import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest

from cluster import db, experiments, expfile, harness, machines, orders, queue, schema
from cluster.cli import main
from cluster.errors import VerbError

SHA1 = "a" * 40
SHA2 = "b" * 40


def _write_spec(tmp_path: Path, text: str, name: str = "bakeoff.toml") -> Path:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def _minimal_toml(*, extra_top: str = "", arms: str | None = None,
                  brief_line: str = 'brief = "Implement feature X with tests."') -> str:
    arms_block = arms if arms is not None else """
[arms.baseline]
description = "Single-session baseline"
harness_label = "default@1"
subclusters = { worker = false }

[arms.subcluster]
description = "Worker subagents enabled"
harness_label = "default@1+sub"
subclusters = { worker = true }
"""
    return f"""
kind = "feature"
project = "demo"
repo = "owner/demo"
default_branch = "main"
title = "Bakeoff Feature X"
{brief_line}
test_cmd = "uv run pytest"
vendor = "claude"
model = "sonnet"
effort = "high"
bundle = "default@1"
validation_contract = "outer_owns_review"
{extra_top}
{arms_block}
"""


def _install_custom_bundle(cluster_home: Path, name: str, version: str,
                           worker_extra: str = "") -> Path:
    src = cluster_home.parent / f"src-{name}-{version}"
    shutil.copytree(harness.DEFAULT_BUNDLE_DIR, src)
    manifest = json.loads((src / "manifest.json").read_text())
    manifest["name"] = name
    manifest["version"] = version
    (src / "manifest.json").write_text(json.dumps(manifest, indent=2))
    if worker_extra:
        wf = src / "agents" / "worker.md"
        wf.write_text(wf.read_text() + f"\n{worker_extra}\n")
    return harness.add(src, cluster_home)


def _make_bare_repo(tmp_path: Path, branch: str = "main") -> tuple[Path, str]:
    bare = tmp_path / "remote.git"
    work = tmp_path / "seed"
    subprocess.run(["git", "init", "--bare", "-b", branch, str(bare)], check=True,
                   capture_output=True)
    subprocess.run(["git", "clone", str(bare), str(work)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(work), "config", "user.name", "Test"], check=True)
    (work / "README.md").write_text("hello\n")
    subprocess.run(["git", "-C", str(work), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(work), "commit", "-m", "init"], check=True,
                   capture_output=True)
    subprocess.run(["git", "-C", str(work), "push", "-u", "origin", branch], check=True,
                   capture_output=True)
    sha = subprocess.run(["git", "-C", str(work), "rev-parse", "HEAD"], check=True,
                         capture_output=True, text=True).stdout.strip()
    return bare, sha


# -- expfile parsing & validation


def test_parse_toml_2_arms_and_brief_file(tmp_path):
    (tmp_path / "brief.md").write_text("Build widget with full test coverage.\n")
    spec_path = _write_spec(tmp_path, _minimal_toml(brief_line='brief_file = "brief.md"'))
    spec = expfile.load(spec_path)
    assert spec.exp_id.startswith("exp-bakeoff-feature-x-")
    assert len(spec.exp_id.rsplit("-", 1)[1]) == 8
    assert spec.kind == "feature"
    assert spec.contract_kind == "work"
    assert spec.brief == "Build widget with full test coverage.\n"
    assert len(spec.arms) == 2
    assert [a.arm_name for a in spec.arms] == ["baseline", "subcluster"]
    assert [a.arm_order for a in spec.arms] == [0, 1]
    assert spec.arms[0].subclusters == {"worker": False}
    assert spec.arms[1].subclusters == {"worker": True}
    assert spec.arms[0].vendor == "claude"
    assert spec.arms[0].model == "sonnet"
    assert spec.arms[0].effort == "high"
    assert spec.arms[0].bundle == "default@1"


def test_parse_json_3_arms_declaration_order_and_overrides(tmp_path):
    raw = {
        "exp_id": "bakeoff-3arm",
        "kind": "work_order",
        "project": "demo",
        "repo": "owner/demo",
        "default_branch": "main",
        "title": "Three Arm Bakeoff",
        "brief": "Compare three configurations.",
        "ci_checks": ["ci/test"],
        "vendor": "agy",
        "model": "gemini-4-neon",
        "effort": "high",
        "models": {"reviewer": "gemini-4-carbon"},
        "arms": {
            "zeta": {"harness_label": "agy-nosub", "subclusters": {"worker": False}},
            "alpha": {"harness_label": "agy-sub", "subclusters": {"worker": True}},
            "mid": {
                "vendor": "claude",
                "model": "opus",
                "effort": "medium",
                "models": {"reviewer": "sonnet"},
                "efforts": {"worker": "low"},
                "bundle": "default@1",
                "harness_label": "claude-opus",
            },
        },
    }
    p = _write_spec(tmp_path, json.dumps(raw), name="bakeoff.json")
    spec = expfile.load(p)
    assert spec.exp_id == "bakeoff-3arm"
    assert [a.arm_name for a in spec.arms] == ["zeta", "alpha", "mid"]
    assert [a.arm_order for a in spec.arms] == [0, 1, 2]
    assert spec.arms[0].models == {"reviewer": "gemini-4-carbon"}
    assert spec.arms[2].vendor == "claude"
    assert spec.arms[2].model == "opus"
    assert spec.arms[2].models == {"reviewer": "sonnet"}
    assert spec.arms[2].efforts == {"worker": "low"}


@pytest.mark.parametrize("arms_block", [
    "",
    "[arms]\n",
    "[arms.only-one]\ndescription = 'just one'\n",
])
def test_rejects_fewer_than_2_arms(tmp_path, arms_block):
    p = _write_spec(tmp_path, _minimal_toml(arms=arms_block))
    with pytest.raises(expfile.ExpFileError, match="at least 2"):
        expfile.load(p)


@pytest.mark.parametrize("bad_name", ["Upper", "-leading", "has space", "a" * 33, "bad/slash"])
def test_rejects_bad_arm_names(tmp_path, bad_name):
    raw = {
        "kind": "feature", "project": "demo", "repo": "owner/demo", "default_branch": "main",
        "title": "Bad Arm", "brief": "x", "test_cmd": "pytest",
        "arms": {"good": {}, bad_name: {}},
    }
    with pytest.raises(expfile.ExpFileError, match="invalid arm name"):
        expfile.parse(raw, tmp_path)


def test_rejects_missing_or_both_brief_and_unknown_keys(tmp_path):
    p_none = _write_spec(tmp_path, _minimal_toml(brief_line=""), name="none.toml")
    with pytest.raises(expfile.ExpFileError, match="brief and brief_file"):
        expfile.load(p_none)

    (tmp_path / "b.md").write_text("hi\n")
    p_both = _write_spec(
        tmp_path,
        _minimal_toml(brief_line='brief = "inline"\nbrief_file = "b.md"'),
        name="both.toml",
    )
    with pytest.raises(expfile.ExpFileError, match="brief and brief_file"):
        expfile.load(p_both)

    p_unk = _write_spec(tmp_path, _minimal_toml(extra_top='mystery = "nope"'), name="unk.toml")
    with pytest.raises(expfile.ExpFileError, match="unknown keys"):
        expfile.load(p_unk)


def test_rejects_avenv_on_arm_top_level_and_with_bundle(tmp_path, cli):
    # Arm-level avenv (without explicit bundle on arm)
    p1 = _write_spec(tmp_path, _minimal_toml(arms="""
[arms.a]
bundle = "default@1"

[arms.b]
avenv = "my-env@1"
"""), name="avenv-arm.toml")
    code, res = cli("exp", "push", str(p1), "--base-sha", SHA1)
    assert code == 2
    assert res["error"] == "bad_args"
    assert res["detail"].startswith("avenv input is not available yet")

    # Top-level avenv
    p2 = _write_spec(
        tmp_path, _minimal_toml(extra_top='avenv = "top-env@1"'), name="avenv-top.toml"
    )
    with pytest.raises(expfile.ExpFileError) as exc_info:
        expfile.load(p2)
    assert str(exc_info.value).startswith("avenv input is not available yet")

    # Both avenv and explicit bundle on the same arm
    p3 = _write_spec(tmp_path, _minimal_toml(arms="""
[arms.a]
bundle = "default@1"

[arms.b]
bundle = "default@1"
avenv = "my-env@1"
"""), name="avenv-both.toml")
    with pytest.raises(expfile.ExpFileError) as exc_info2:
        expfile.load(p3)
    msg = str(exc_info2.value)
    assert msg.startswith("avenv input is not available yet")
    assert "both avenv and bundle" in msg


# -- harness snapshotting & bundle_hash determinism


def test_bundle_hash_determinism_and_snapshot(tmp_path, cluster_home, conn):
    _install_custom_bundle(cluster_home, "alt", "1", worker_extra="Always write edge-case tests.")
    spec_path = _write_spec(tmp_path, _minimal_toml(arms="""
[arms.base]
bundle = "default@1"
harness_label = "std-default"

[arms.alt]
bundle = "alt@1"
harness_label = "alt-strict"
"""))
    spec = expfile.load(spec_path)
    h1 = experiments.resolve_arm_harness(cluster_home, spec.arms[0])
    h1_again = experiments.resolve_arm_harness(cluster_home, spec.arms[0])
    h2 = experiments.resolve_arm_harness(cluster_home, spec.arms[1])

    assert h1.bundle_hash == h1_again.bundle_hash
    assert len(h1.bundle_hash) == 64
    assert h1.bundle_hash != h2.bundle_hash
    assert h1.kind == "bundle"
    assert h1.label == "std-default"
    assert h2.label == "alt-strict"
    assert h2.bundle_name == "alt"
    assert h2.bundle_version == "1"
    # No raw host filesystem paths in source provenance
    assert str(cluster_home) not in json.dumps(h2.source)

    res = experiments.push(conn, spec, base_sha=SHA1, cluster_home=cluster_home)
    assert res["ok"] is True
    rows = conn.execute(
        "SELECT arm_name, harness_spec_json FROM experiment_arms WHERE exp_id = ?"
        " ORDER BY arm_order",
        (spec.exp_id,),
    ).fetchall()
    assert len(rows) == 2
    snap0 = json.loads(rows[0]["harness_spec_json"])
    snap1 = json.loads(rows[1]["harness_spec_json"])
    assert snap0["bundle_hash"] == h1.bundle_hash
    assert snap1["bundle_hash"] == h2.bundle_hash
    assert snap1["bundle_name"] == "alt"
    assert snap1["bundle_version"] == "1"


# -- atomic push & rollback, base_sha resolution, release


def test_atomic_push_rollback_on_partial_arm_failure(tmp_path, conn):
    # Arm 0 is valid; Arm 1 uses an unknown vendor -> entire push rolls back cleanly
    spec_bad_vendor = expfile.parse({
        "exp_id": "exp-rollback-vendor",
        "kind": "feature", "project": "demo", "repo": "owner/demo", "default_branch": "main",
        "title": "Rollback Test", "brief": "hello", "test_cmd": "pytest",
        "arms": {
            "good": {"vendor": "claude"},
            "bad": {"vendor": "not-a-vendor"},
        },
    }, tmp_path)
    with pytest.raises(VerbError) as exc:
        experiments.push(conn, spec_bad_vendor, base_sha=SHA1)
    assert exc.value.error == "unknown_vendor"
    assert conn.execute("SELECT COUNT(*) FROM experiments").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM experiment_arms").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0

    # Arm 0 is valid; Arm 1 references an uninstalled bundle -> atomic rollback
    spec_bad_bundle = expfile.parse({
        "exp_id": "exp-rollback-bundle",
        "kind": "feature", "project": "demo", "repo": "owner/demo", "default_branch": "main",
        "title": "Rollback Bundle", "brief": "hello", "test_cmd": "pytest",
        "arms": {
            "good": {"bundle": "default@1"},
            "bad": {"bundle": "missing@9"},
        },
    }, tmp_path)
    with pytest.raises(VerbError) as exc2:
        experiments.push(conn, spec_bad_bundle, base_sha=SHA1)
    assert exc2.value.error == "bad_bundle"
    assert conn.execute("SELECT COUNT(*) FROM experiments").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0

    # Arm 0 is valid; Arm 1 enables subcluster on codex (supports_subcluster=False) -> rollback
    spec_bad_sub = expfile.parse({
        "exp_id": "exp-rollback-sub",
        "kind": "feature", "project": "demo", "repo": "owner/demo", "default_branch": "main",
        "title": "Rollback Sub", "brief": "hello", "test_cmd": "pytest",
        "arms": {
            "good": {"vendor": "claude", "subclusters": {"worker": True}},
            "bad": {"vendor": "codex", "subclusters": {"worker": True}},
        },
    }, tmp_path)
    with pytest.raises(VerbError) as exc3:
        experiments.push(conn, spec_bad_sub, base_sha=SHA1)
    assert exc3.value.error == "bad_args"
    assert "does not support subclusters" in exc3.value.fields["detail"]
    assert conn.execute("SELECT COUNT(*) FROM experiments").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0


def test_push_resolves_base_sha_via_ls_remote_and_push_release(tmp_path, monkeypatch, cli, conn):
    bare, head_sha = _make_bare_repo(tmp_path)
    monkeypatch.setenv("CLUSTER_REPO_SOURCE", str(bare))
    spec_path = _write_spec(tmp_path, _minimal_toml(extra_top='exp_id = "exp-lsremote"'))

    code, res = cli("exp", "push", str(spec_path), "--release")
    assert code == 0, res
    assert res["base_sha"] == head_sha
    assert res["state"] == "running"
    assert [a["state"] for a in res["arms"]] == ["starting", "starting"]
    # Verify orders carry experiment_id and base_sha
    rows = conn.execute(
        "SELECT order_id, state, experiment_id, base_sha FROM orders ORDER BY order_id"
    ).fetchall()
    assert len(rows) == 2
    for r in rows:
        assert r["state"] == "starting"
        assert r["experiment_id"] == "exp-lsremote"
        assert r["base_sha"] == head_sha


def test_atomic_release_and_idempotent_replay(tmp_path, cli, conn):
    spec_path = _write_spec(tmp_path, _minimal_toml(extra_top='exp_id = "exp-rel"'))
    code, pushed = cli("exp", "push", str(spec_path), "--base-sha", SHA1)
    assert code == 0 and pushed["state"] == "held"

    code, rel1 = cli("exp", "release", "exp-rel", "--command-id", "cmd-rel-1")
    assert code == 0
    assert rel1["state"] == "running"
    assert [a["state"] for a in rel1["arms"]] == ["starting", "starting"]
    assert "duplicate" not in rel1

    # Idempotent replay with same command_id
    code, rel2 = cli("exp", "release", "exp-rel", "--command-id", "cmd-rel-1")
    assert code == 0
    assert rel2["duplicate"] is True
    assert rel2["state"] == "running"

    # Reusing command_id for another exp_id fails
    code, bad = cli("exp", "release", "exp-other", "--command-id", "cmd-rel-1")
    assert code == 1
    assert bad["error"] == "command_id_reused"


# -- status, pick, cancel, judge hook


def test_status_single_list_text_and_v4_fallback(tmp_path, cli, capsys):
    spec_path = _write_spec(tmp_path, _minimal_toml(extra_top='exp_id = "exp-stat"'))
    assert cli("exp", "push", str(spec_path), "--base-sha", SHA1)[0] == 0

    code, single = cli("exp", "status", "exp-stat")
    assert code == 0
    assert single["experiment"]["exp_id"] == "exp-stat"
    assert single["experiment"]["arm_count"] == 2

    code, listing = cli("exp", "status", "--project", "demo")
    assert code == 0
    assert len(listing["experiments"]) == 1

    # Human-readable text rendering
    capsys.readouterr()
    assert main(["exp", "status", "exp-stat"]) == 0
    out = capsys.readouterr().out
    assert "experiment exp-stat (held)" in out
    assert "baseline" in out and "subcluster" in out

    # v4 fallback (no experiments table)
    v4 = sqlite3.connect(":memory:", isolation_level=None)
    v4.row_factory = sqlite3.Row
    for ver in (1, 2, 3, 4):
        for stmt in schema.MIGRATIONS[ver]:
            v4.execute(stmt)
    v4.execute("INSERT INTO meta (key, value) VALUES ('schema_version', '4')")
    res = experiments.status(v4)
    assert res["ok"] is True and res["experiments"] == []
    with pytest.raises(VerbError) as exc:
        experiments.status(v4, "exp-stat")
    assert exc.value.error == "unknown_experiment"
    v4.close()


def _advance_order_state(conn: sqlite3.Connection, order_id: str, state: str,
                         main_pr: int | None = None) -> None:
    with db.write(conn):
        conn.execute(
            "UPDATE orders SET state = ?, main_pr = ? WHERE order_id = ?",
            (state, main_pr, order_id),
        )


def test_pick_3_arms_cancels_losers_and_prints_gh_commands(tmp_path, cli, conn, capsys):
    spec_path = _write_spec(tmp_path, _minimal_toml(
        extra_top='exp_id = "exp-3pick"',
        arms="""
[arms.arm0]
model = "sonnet"

[arms.arm1]
model = "opus"

[arms.arm2]
model = "haiku"
""",
    ))
    assert cli("exp", "push", str(spec_path), "--base-sha", SHA1, "--release")[0] == 0

    # Refuses non-ready arm without --force
    code, refused = cli("exp", "pick", "exp-3pick", "--arm", "arm1", "--command-id", "pick-refuse")
    assert code == 1
    assert refused["error"] == "invalid_state"
    assert "ready_for_main" in refused["detail"]

    # Move arm0 -> ready_for_main (#10), arm1 -> ready_for_main (#11), arm2 -> running (#12)
    _advance_order_state(conn, "exp-3pick--arm0", "ready_for_main", main_pr=10)
    _advance_order_state(conn, "exp-3pick--arm1", "ready_for_main", main_pr=11)
    _advance_order_state(conn, "exp-3pick--arm2", "running", main_pr=12)

    code, picked = cli("exp", "pick", "exp-3pick", "--arm", "arm1", "--command-id", "pick-ok")
    assert code == 0, picked
    assert picked["state"] == "decided"
    assert picked["winner_arm"] == "arm1"
    assert picked["winner_order_id"] == "exp-3pick--arm1"
    assert picked["cancelled_arms"] == ["arm0", "arm2"]

    # Exact gh commands returned without closing/merging final PRs
    actions = picked["next_actions"]
    assert "gh pr ready 11 --repo owner/demo" in actions
    assert "gh pr merge 11 --repo owner/demo" in actions
    assert (
        'gh pr close 10 --repo owner/demo --comment "Superseded by #11 (experiment exp-3pick)"'
        in actions
    )
    assert (
        'gh pr close 12 --repo owner/demo --comment "Superseded by #11 (experiment exp-3pick)"'
        in actions
    )

    # Mode-A cancel commands recorded for all N-1 losing arms
    cmds = conn.execute(
        "SELECT command_id, verb, order_id, mode, state FROM commands"
        " WHERE verb = 'cancel' ORDER BY command_id"
    ).fetchall()
    assert [(c["command_id"], c["order_id"], c["mode"], c["state"]) for c in cmds] == [
        ("exp-pick-cancel-exp-3pick-arm0", "exp-3pick--arm0", "A", "pending"),
        ("exp-pick-cancel-exp-3pick-arm2", "exp-3pick--arm2", "A", "pending"),
    ]
    # experiment_decided event emitted
    ev = conn.execute(
        "SELECT payload FROM events WHERE type = 'experiment_decided'"
    ).fetchone()
    assert ev is not None
    payload = json.loads(ev["payload"])
    assert payload["exp_id"] == "exp-3pick"
    assert payload["winner_arm"] == "arm1"
    assert payload["cancelled_arms"] == ["arm0", "arm2"]

    # Idempotent replay on same command_id
    code, replay = cli("exp", "pick", "exp-3pick", "--arm", "arm1", "--command-id", "pick-ok")
    assert code == 0 and replay["duplicate"] is True and replay["winner_arm"] == "arm1"

    # Also check --force allows picking non-ready arm
    spec2 = _write_spec(tmp_path, _minimal_toml(extra_top='exp_id = "exp-force"'), name="f.toml")
    assert cli("exp", "push", str(spec2), "--base-sha", SHA2, "--release")[0] == 0
    capsys.readouterr()
    rc = main([
        "exp", "pick", "exp-force", "--arm", "baseline", "--command-id", "pick-f", "--force",
    ])
    assert rc == 0
    assert "decided (winner: baseline)" in capsys.readouterr().out


def test_cancel_cancels_all_n_arms(tmp_path, cli, conn):
    spec_path = _write_spec(tmp_path, _minimal_toml(
        extra_top='exp_id = "exp-can"',
        arms="""
[arms.a]
model = "sonnet"
[arms.b]
model = "opus"
[arms.c]
model = "haiku"
""",
    ))
    assert cli("exp", "push", str(spec_path), "--base-sha", SHA1, "--release")[0] == 0
    # Mark arm c already failed so only a and b need cancel commands
    _advance_order_state(conn, "exp-can--c", "failed", main_pr=None)
    _advance_order_state(conn, "exp-can--a", "running", main_pr=50)

    code, res = cli("exp", "cancel", "exp-can", "--command-id", "can-1")
    assert code == 0, res
    assert res["state"] == "cancelled"
    assert res["cancelled_arms"] == ["a", "b"]
    assert 'gh pr close 50 --repo owner/demo --comment "Experiment exp-can cancelled"' in res[
        "next_actions"
    ]
    exp_row = conn.execute("SELECT state FROM experiments WHERE exp_id = 'exp-can'").fetchone()
    assert exp_row["state"] == "cancelled"
    # Replay is idempotent
    code, replay = cli("exp", "cancel", "exp-can", "--command-id", "can-1")
    assert code == 0 and replay["duplicate"] is True


def test_exp_judge_hook_dispatches_and_handles_missing_module(capsys, cli, monkeypatch):
    # Real dispatch into cluster.exp_judge: unknown experiment refused cleanly
    monkeypatch.setattr("cluster.exe.resolve_cluster_bin", lambda: "/bin/true")
    code, res = cli("exp", "judge", "exp-nonexistent")
    assert code == 1
    assert res["ok"] is False
    assert res["error"] in ("unknown_experiment", "cli_missing")

    # Fallback when cluster.exp_judge is absent
    real_find_spec = experiments.importlib.util.find_spec
    monkeypatch.setattr(
        experiments.importlib.util, "find_spec",
        lambda name: None if name == "cluster.exp_judge" else real_find_spec(name),
    )
    capsys.readouterr()
    code = main(["exp", "judge", "exp-1"])
    assert code == 1
    assert "not implemented" in capsys.readouterr().err

    code, res = cli("exp", "judge", "exp-1")
    assert code == 1
    assert res["ok"] is False
    assert "not implemented" in res["detail"]


def test_orders_module_machines_unchanged():
    assert machines.EXPERIMENT.legal("held", "running")
    assert machines.EXPERIMENT.legal("running", "decided")
    assert not machines.EXPERIMENT.legal("decided", "cancelled")
    assert orders.PushArgs.hashed is not None


# -- local_tests support in experiment specs


def test_local_tests_enabled_sets_queue_flag_for_all_arms_and_surfaces_in_push(
    tmp_path, cli, conn
):
    spec_path = _write_spec(
        tmp_path,
        _minimal_toml(extra_top='exp_id = "exp-local-on"\nlocal_tests = true'),
        name="local-on.toml",
    )
    spec = expfile.load(spec_path)
    assert spec.local_tests is True

    code, res = cli("exp", "push", str(spec_path), "--base-sha", SHA1)
    assert code == 0, res
    assert res["local_tests"] is True
    for arm in res["arms"]:
        assert queue.local_tests(conn, arm["order_id"]) is True

    # Idempotent replay also surfaces local_tests
    code2, replay = cli("exp", "push", str(spec_path), "--base-sha", SHA1)
    assert code2 == 0, replay
    assert replay["duplicate"] is True
    assert replay["local_tests"] is True

    # Default (omitted local_tests) stays False for every arm order
    spec_off = _write_spec(
        tmp_path,
        _minimal_toml(extra_top='exp_id = "exp-local-off"'),
        name="local-off.toml",
    )
    code3, res_off = cli("exp", "push", str(spec_off), "--base-sha", SHA2)
    assert code3 == 0, res_off
    assert res_off["local_tests"] is False
    for arm in res_off["arms"]:
        assert queue.local_tests(conn, arm["order_id"]) is False


def test_local_tests_validation_errors(tmp_path):
    # local_tests = true without test_cmd (even when ci_checks is given) -> ExpFileError
    raw_no_cmd = {
        "kind": "feature",
        "project": "demo",
        "repo": "owner/demo",
        "default_branch": "main",
        "title": "No Test Cmd",
        "brief": "hello",
        "ci_checks": ["ci/test"],
        "local_tests": True,
        "arms": {"a": {}, "b": {}},
    }
    with pytest.raises(expfile.ExpFileError, match="local_tests requires test_cmd"):
        expfile.parse(raw_no_cmd, tmp_path)

    # Non-bool values rejected strictly
    for bad in ("yes", 1, None, ["true"]):
        raw_bad = {
            "kind": "feature",
            "project": "demo",
            "repo": "owner/demo",
            "default_branch": "main",
            "title": "Bad Local Tests",
            "brief": "hello",
            "test_cmd": "pytest",
            "local_tests": bad,
            "arms": {"a": {}, "b": {}},
        }
        with pytest.raises(expfile.ExpFileError, match="local_tests must be true or false"):
            expfile.parse(raw_bad, tmp_path)


def test_local_tests_spec_hash_backward_compatibility(tmp_path):
    base_raw = {
        "kind": "feature",
        "project": "demo",
        "repo": "owner/demo",
        "default_branch": "main",
        "title": "Hash Compat",
        "brief": "Keep hashes stable.",
        "test_cmd": "uv run pytest",
        "arms": {"a": {}, "b": {}},
    }
    spec_omitted = expfile.parse(base_raw, tmp_path)
    spec_false = expfile.parse({**base_raw, "local_tests": False}, tmp_path)
    spec_true = expfile.parse({**base_raw, "local_tests": True}, tmp_path)

    assert spec_omitted.local_tests is False
    assert spec_false.local_tests is False
    assert spec_true.local_tests is True
    assert spec_omitted.spec_hash == spec_false.spec_hash
    assert spec_true.spec_hash != spec_omitted.spec_hash


# -- exp summary CLI and help output


def test_exp_help_mentions_summary_and_permutations(capsys):
    capsys.readouterr()
    assert main(["exp", "--help"]) == 0
    out = capsys.readouterr().out
    assert "summary [--since <window>] [--project <p>] [--json | --markdown]" in out
    assert "--permutations <k>" in out


def test_exp_summary_cli_modes_filters_and_conflicts(tmp_path, cli, conn, capsys):
    spec_p = _write_spec(
        tmp_path,
        _minimal_toml(extra_top='exp_id = "exp-sum-cli"'),
        name="sum-cli.toml",
    )
    assert cli("exp", "push", str(spec_p), "--base-sha", SHA1)[0] == 0

    # --json mode
    code, res = cli("exp", "summary", "--since", "30d", "--project", "demo")
    assert code == 0, res
    assert res["ok"] is True
    assert res["since"] == "30d"
    assert res["project"] == "demo"
    assert res["totals"]["experiments_total"] == 1
    assert res["totals"]["arms_total"] == 2
    assert len(res["profiles"]) == 2

    # --project filter excluding demo
    code_other, res_other = cli("exp", "summary", "--project", "other-proj")
    assert code_other == 0, res_other
    assert res_other["totals"]["experiments_total"] == 0
    assert res_other["profiles"] == []

    # text mode
    capsys.readouterr()
    assert main(["exp", "summary"]) == 0
    txt = capsys.readouterr().out
    assert "Experiment Summary" in txt
    assert "claude/sonnet/high | default@1 | sub:none" in txt
    assert "claude/sonnet/high | default@1+sub | sub:worker" in txt

    # --markdown mode
    capsys.readouterr()
    assert main(["exp", "summary", "--markdown"]) == 0
    md = capsys.readouterr().out
    assert "# Experiment Summary" in md
    assert "| Profile | Runs | Win Rate |" in md
    assert "\\|" in md  # escaped pipe inside signature cell

    # --json + --markdown conflict -> bad_args (exit 2)
    capsys.readouterr()
    rc = main(["exp", "summary", "--json", "--markdown"])
    assert rc == 2
    err = json.loads(capsys.readouterr().out)
    assert err["ok"] is False
    assert err["error"] == "bad_args"

    # invalid --since -> bad_args (exit 2)
    code_bad, bad_res = cli("exp", "summary", "--since", "0d")
    assert code_bad == 2
    assert bad_res["ok"] is False
    assert bad_res["error"] == "bad_args"
