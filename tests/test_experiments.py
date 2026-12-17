"""Tests for N-arm experiment specs (`expfile.py`), harness/avenv seam and lifecycle
(`experiments.py`), and `cluster exp` CLI registration (`cli.py`)."""

import json
import shutil
import sqlite3
import sys
import types
from pathlib import Path
from typing import Any

import pytest

from cluster import db, experiments, expfile, gitcmd, harness, machines, orders
from cluster.cli import main
from cluster.errors import VerbError

SHA_A = "a" * 40
SHA_B = "b" * 40


def _raw_spec(
    *,
    exp_id: str | None = "exp-test-1",
    kind: str = "feature",
    project: str = "proj",
    repo: str = "owner/proj",
    default_branch: str = "main",
    title: str = "Bakeoff feature",
    brief: str | None = "Implement the feature cleanly.",
    brief_file: str | None = None,
    arms: dict[str, dict[str, Any]] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    raw: dict[str, Any] = {
        "kind": kind,
        "project": project,
        "repo": repo,
        "default_branch": default_branch,
        "title": title,
        "test_cmd": "uv run pytest",
        "arms": arms if arms is not None else {
            "baseline": {"model": "sonnet", "effort": "medium"},
            "candidate": {"model": "opus", "effort": "high"},
        },
        **extra,
    }
    if exp_id is not None:
        raw["exp_id"] = exp_id
    if brief is not None:
        raw["brief"] = brief
    if brief_file is not None:
        raw["brief_file"] = brief_file
    return raw


def _install_custom_bundle(
    cluster_home: Path,
    tmp_path: Path,
    name: str = "custom",
    version: str = "1",
    *,
    worker_note: str = "",
    allow_subcluster_worker: bool | None = None,
    pretty_manifest: bool = False,
) -> str:
    src = tmp_path / f"bundle-{name}-{version}"
    if src.exists():
        shutil.rmtree(src)
    shutil.copytree(harness.DEFAULT_BUNDLE_DIR, src)
    manifest = json.loads((src / "manifest.json").read_text())
    manifest["name"] = name
    manifest["version"] = version
    if allow_subcluster_worker is not None:
        manifest["roles"]["worker"]["allow_subcluster"] = allow_subcluster_worker
    if pretty_manifest:
        (src / "manifest.json").write_text(json.dumps(manifest, indent=4, sort_keys=False))
    else:
        (src / "manifest.json").write_text(json.dumps(manifest, separators=(",", ":")))
    if worker_note:
        wf = src / "agents" / "worker.md"
        wf.write_text(wf.read_text() + f"\n{worker_note}\n")
    harness.add(src, cluster_home)
    return f"{name}@{version}"


def _make_bare_repo(tmp_path: Path, branch: str = "main") -> tuple[Path, str]:
    work = tmp_path / "seed-work"
    bare = tmp_path / "origin.git"
    work.mkdir()
    gitcmd.run("init", "-q", "-b", branch, cwd=work)
    gitcmd.run("config", "user.email", "test@example.com", cwd=work)
    gitcmd.run("config", "user.name", "Test", cwd=work)
    (work / "README.md").write_text("hello\n")
    gitcmd.run("add", "README.md", cwd=work)
    gitcmd.run("commit", "-q", "-m", "initial", cwd=work)
    sha = gitcmd.out("rev-parse", "HEAD", cwd=work)
    gitcmd.run("clone", "-q", "--bare", str(work), str(bare))
    return bare, sha


# -- 1. Spec parsing (TOML & JSON, N=2 and N=3+, inheritance, errors, avenv seam)


def test_parse_toml_and_json_preserve_arm_order_and_inheritance(tmp_path):
    brief_path = tmp_path / "brief.md"
    brief_path.write_text("Build the N-arm experiment subsystem.\n", encoding="utf-8")
    toml_path = tmp_path / "bakeoff.toml"
    toml_path.write_text(
        """
exp_id = "bakeoff-3arm"
kind = "feature"
project = "agentic_cluster"
repo = "owner/agentic_cluster"
default_branch = "main"
title = "Three-Arm Bakeoff"
brief_file = "brief.md"
ci_checks = ["lint", "tests"]
test_cmd = "uv run pytest"
ci_timeout_min = 30
vendor = "agy"
model = "gemini-4-neon"
effort = "high"
bundle = "default@1"
validation_contract = "outer_owns_review"
models = { reviewer = "gemini-4-neon" }
subclusters = { lead = false, reviewer = false }

[arms.zeta]
description = "First declared arm"
harness_label = "default@1-nosub"
subclusters = { worker = false }

[arms.alpha]
description = "Second declared arm"
harness_label = "default@1-sub"
subclusters = { worker = true, integrator = true }

[arms.beta-2]
description = "Third declared arm on Claude"
vendor = "claude"
model = "opus"
effort = "max"
models = { lead = "sonnet" }
subclusters = { worker = false }
""".strip()
        + "\n",
        encoding="utf-8",
    )

    spec = expfile.load_spec(toml_path)
    assert spec.exp_id == "bakeoff-3arm"
    assert spec.kind == "feature"
    assert spec.contract_kind == "work"
    assert spec.ci_checks == ("lint", "tests")
    assert spec.ci_timeout_min == 30
    assert spec.brief == "Build the N-arm experiment subsystem.\n"
    assert [a.name for a in spec.arms] == ["zeta", "alpha", "beta-2"]
    assert [a.arm_order for a in spec.arms] == [0, 1, 2]
    assert spec.arms[0].vendor == "agy"
    assert spec.arms[0].subclusters == {"lead": False, "reviewer": False, "worker": False}
    assert spec.arms[1].subclusters == {
        "lead": False, "reviewer": False, "worker": True, "integrator": True,
    }
    assert spec.arms[2].vendor == "claude"
    assert spec.arms[2].model == "opus"
    assert spec.arms[2].models == {"reviewer": "gemini-4-neon", "lead": "sonnet"}
    assert spec.arm_brief("bakeoff-3arm--zeta").startswith("Order kind: feature.")

    # Equivalent JSON spec produces identical spec_hash
    json_path = tmp_path / "bakeoff.json"
    json_path.write_text(
        json.dumps({
            "exp_id": "bakeoff-3arm",
            "kind": "feature",
            "project": "agentic_cluster",
            "repo": "owner/agentic_cluster",
            "default_branch": "main",
            "title": "Three-Arm Bakeoff",
            "brief": "Build the N-arm experiment subsystem.\n",
            "ci_checks": ["lint", "tests"],
            "test_cmd": "uv run pytest",
            "ci_timeout_min": 30,
            "vendor": "agy",
            "model": "gemini-4-neon",
            "effort": "high",
            "bundle": "default@1",
            "validation_contract": "outer_owns_review",
            "models": {"reviewer": "gemini-4-neon"},
            "subclusters": {"lead": False, "reviewer": False},
            "arms": {
                "zeta": {
                    "description": "First declared arm",
                    "harness_label": "default@1-nosub",
                    "subclusters": {"worker": False},
                },
                "alpha": {
                    "description": "Second declared arm",
                    "harness_label": "default@1-sub",
                    "subclusters": {"worker": True, "integrator": True},
                },
                "beta-2": {
                    "description": "Third declared arm on Claude",
                    "vendor": "claude",
                    "model": "opus",
                    "effort": "max",
                    "models": {"lead": "sonnet"},
                    "subclusters": {"worker": False},
                },
            },
        }),
        encoding="utf-8",
    )
    jspec = expfile.load_spec(json_path)
    assert [a.name for a in jspec.arms] == ["zeta", "alpha", "beta-2"]
    assert jspec.spec_hash == spec.spec_hash


def test_default_exp_id_and_kind_variants():
    spec = expfile.parse_spec(_raw_spec(exp_id=None, kind="work", title="My Big Test!"))
    assert spec.exp_id.startswith("exp-my-big-test-")
    assert len(spec.exp_id.rsplit("-", 1)[1]) == 8
    assert spec.arm_brief("o-1") == spec.brief

    inv = expfile.parse_spec(_raw_spec(kind="investigation"))
    assert "docs/investigations/exp-test-1--baseline.md" in inv.arm_brief("exp-test-1--baseline")


@pytest.mark.parametrize("arms", [{}, {"only-one": {}}])
def test_rejects_fewer_than_two_arms(arms):
    with pytest.raises(VerbError) as exc:
        expfile.parse_spec(_raw_spec(arms=arms))
    assert exc.value.error == "bad_args"
    assert "at least 2 arms" in exc.value.fields["detail"]


@pytest.mark.parametrize(
    "bad_name", ["", "Upper", "-dash", "_under", "a b", "a/b", "a\n", "a" * 33]
)
def test_rejects_invalid_arm_names(bad_name):
    with pytest.raises(VerbError) as exc:
        expfile.parse_spec(_raw_spec(arms={bad_name: {}, "valid": {}}))
    assert exc.value.error == "bad_args"


def test_rejects_trailing_newline_colliding_arm_names():
    with pytest.raises(VerbError) as exc:
        expfile.parse_spec(_raw_spec(arms={"a": {}, "a\n": {}}))
    assert exc.value.error == "bad_args"


def test_rejects_unknown_top_level_and_arm_keys():
    with pytest.raises(VerbError) as exc:
        expfile.parse_spec(_raw_spec(bogus_key=123))
    assert exc.value.error == "bad_args"
    assert "bogus_key" in exc.value.fields["detail"]

    with pytest.raises(VerbError) as exc:
        expfile.parse_spec(_raw_spec(arms={"a": {"unknown_knob": True}, "b": {}}))
    assert exc.value.error == "bad_args"
    assert "unknown_knob" in exc.value.fields["detail"]


def test_rejects_missing_both_empty_oversize_and_non_utf8_brief(tmp_path):
    with pytest.raises(VerbError) as exc:
        expfile.parse_spec(_raw_spec(brief=None, brief_file=None))
    assert exc.value.error == "bad_args"

    bf = tmp_path / "b.md"
    bf.write_text("from file", encoding="utf-8")
    with pytest.raises(VerbError) as exc:
        expfile.parse_spec(_raw_spec(brief="inline", brief_file="b.md"), base_dir=tmp_path)
    assert exc.value.error == "bad_args"

    with pytest.raises(VerbError) as exc:
        expfile.parse_spec(_raw_spec(brief="   \n\t "))
    assert exc.value.error == "bad_args"

    with pytest.raises(VerbError) as exc:
        expfile.parse_spec(_raw_spec(brief="x" * (64 * 1024 + 1)))
    assert exc.value.error == "bad_args"

    bad_utf8 = tmp_path / "bad.bin"
    bad_utf8.write_bytes(b"\xff\xfe\xfd")
    with pytest.raises(VerbError) as exc:
        expfile.parse_spec(_raw_spec(brief=None, brief_file="bad.bin"), base_dir=tmp_path)
    assert exc.value.error == "bad_args"


def test_avenv_reserved_seam_refused_in_expfile_and_direct_resolve(cluster_home):
    # Arm-level avenv alone
    with pytest.raises(VerbError) as exc:
        expfile.parse_spec(_raw_spec(arms={"a": {"avenv": "my-env@1"}, "b": {}}))
    assert exc.value.error == "bad_args"
    assert "avenv input is not available yet" in exc.value.fields["detail"]

    # Arm-level avenv + bundle both specified
    with pytest.raises(VerbError) as exc:
        expfile.parse_spec(_raw_spec(arms={
            "a": {"avenv": "my-env@1", "bundle": "default@1"},
            "b": {},
        }))
    assert exc.value.error == "bad_args"
    assert "avenv input is not available yet" in exc.value.fields["detail"]

    # Top-level avenv
    with pytest.raises(VerbError) as exc:
        expfile.parse_spec(_raw_spec(avenv="my-env@1"))
    assert exc.value.error == "bad_args"
    assert "avenv input is not available yet" in exc.value.fields["detail"]

    # Direct resolve_arm_harness call with ArmSpec(avenv=...)
    direct_arm = expfile.ArmSpec(name="a", arm_order=0, avenv="my-env@1")
    with pytest.raises(VerbError) as exc:
        experiments.resolve_arm_harness(cluster_home, direct_arm)
    assert exc.value.error == "bad_args"
    assert "avenv input is not available yet" in exc.value.fields["detail"]


def test_rejects_bad_subcluster_and_validation_contract_in_spec():
    with pytest.raises(VerbError) as exc:
        expfile.parse_spec(_raw_spec(arms={"a": {"subclusters": {"worker": "yes"}}, "b": {}}))
    assert exc.value.error == "bad_args"

    with pytest.raises(VerbError) as exc:
        expfile.parse_spec(_raw_spec(arms={"a": {"subclusters": {"unknown": True}}, "b": {}}))
    assert exc.value.error == "bad_args"

    with pytest.raises(VerbError) as exc:
        expfile.parse_spec(_raw_spec(validation_contract="inner_owns_task_review"))
    assert exc.value.error == "bad_args"
    assert "not available yet" in exc.value.fields["detail"]


# -- 2. Harness snapshotting & bundle_hash determinism


def test_bundle_hash_determinism_and_immutability(conn, cluster_home, tmp_path):
    ref_compact = _install_custom_bundle(cluster_home, tmp_path, "h1", "1", pretty_manifest=False)
    ref_pretty = _install_custom_bundle(cluster_home, tmp_path, "h1", "2", pretty_manifest=True)
    # Different version changes manifest["version"], so compare same content across two homes
    ch2 = tmp_path / "other-home"
    _install_custom_bundle(ch2, tmp_path, "h1", "1", pretty_manifest=True)

    arm1 = expfile.ArmSpec(name="a", arm_order=0, bundle=ref_compact)
    r1 = experiments.resolve_arm_harness(cluster_home, arm1)
    r1_other_format = experiments.resolve_arm_harness(ch2, arm1)
    assert r1.bundle_hash == r1_other_format.bundle_hash
    assert len(r1.bundle_hash) == 64
    assert r1.kind == "bundle"
    assert r1.label == "h1@1"
    assert r1.bundle_ref == "h1@1"
    assert r1.source == {"provider": "bundle", "bundle_ref": "h1@1"}
    # No raw absolute host paths leak into source
    assert str(cluster_home) not in json.dumps(r1.to_dict())

    # Modified agent prompt produces a different hash
    ref_mod = _install_custom_bundle(
        cluster_home, tmp_path, "hmod", "1", worker_note="Prefer strict TDD."
    )
    ref_base = _install_custom_bundle(cluster_home, tmp_path, "hmod", "2")
    assert ref_pretty != ref_mod
    r_mod = experiments.resolve_arm_harness(
        cluster_home, expfile.ArmSpec(name="m", arm_order=0, bundle=ref_mod, harness_label="tdd")
    )
    r_base = experiments.resolve_arm_harness(
        cluster_home, expfile.ArmSpec(name="b", arm_order=1, bundle=ref_base)
    )
    assert r_mod.label == "tdd"
    assert r_mod.bundle_hash != r_base.bundle_hash

    # Stored immutably in experiment_arms even if the bundle on disk is removed later
    spec = expfile.parse_spec(_raw_spec(
        exp_id="exp-imm",
        arms={"a": {"bundle": ref_compact}, "b": {"bundle": ref_mod, "harness_label": "tdd"}},
    ))
    experiments.push_experiment(conn, spec, cluster_home=cluster_home, base_sha=SHA_A)
    shutil.rmtree(cluster_home / "bundles" / "hmod")
    st = experiments.status_experiments(conn, exp_id="exp-imm")
    arms_out = st["experiments"][0]["arms"]
    assert arms_out[0]["harness"]["bundle_hash"] == r1.bundle_hash
    assert arms_out[1]["harness"]["bundle_hash"] == r_mod.bundle_hash
    assert arms_out[1]["harness"]["label"] == "tdd"


# -- 3. base_sha pinning & atomic exp push rollback


def test_push_pins_base_sha_via_git_ls_remote(conn, cluster_home, tmp_path):
    bare, head_sha = _make_bare_repo(tmp_path, branch="main")
    spec = expfile.parse_spec(_raw_spec(exp_id="exp-pin"))
    out = experiments.push_experiment(
        conn, spec, cluster_home=cluster_home, git_source=str(bare)
    )
    assert out["ok"] is True
    assert out["base_sha"] == head_sha
    assert out["state"] == "held"
    rows = conn.execute(
        "SELECT order_id, experiment_id, base_sha, state FROM orders ORDER BY order_id"
    ).fetchall()
    assert len(rows) == 2
    assert all(r["experiment_id"] == "exp-pin" and r["base_sha"] == head_sha for r in rows)
    assert all(r["state"] == "held" for r in rows)


def test_push_resolves_base_sha_from_cluster_repo_source_and_cli_git_source(
    conn, cluster_home, tmp_path, cli, monkeypatch
):
    bare, head_sha = _make_bare_repo(tmp_path, branch="main")
    mirror = tmp_path / "mirrors" / "owner" / "proj.git"
    mirror.parent.mkdir(parents=True)
    shutil.copytree(bare, mirror)
    monkeypatch.setenv("CLUSTER_REPO_SOURCE", str(tmp_path / "mirrors" / "{repo}.git"))

    spec = expfile.parse_spec(_raw_spec(exp_id="exp-env-src"))
    out = experiments.push_experiment(conn, spec, cluster_home=cluster_home)
    assert out["ok"] is True
    assert out["base_sha"] == head_sha

    # CLI `exp push` also honors CLUSTER_REPO_SOURCE and accepts --git-source override
    spec_file = tmp_path / "env_src.toml"
    spec_file.write_text(
        """
exp_id = "exp-cli-env-src"
kind = "work"
project = "proj"
repo = "owner/proj"
default_branch = "main"
title = "Env Source"
brief = "Resolve via CLUSTER_REPO_SOURCE."
test_cmd = "uv run pytest"

[arms.a]
[arms.b]
""".strip()
        + "\n",
        encoding="utf-8",
    )
    code, pushed = cli("exp", "push", str(spec_file))
    assert code == 0 and pushed["base_sha"] == head_sha

    monkeypatch.delenv("CLUSTER_REPO_SOURCE")
    spec_file2 = tmp_path / "cli_src.toml"
    spec_file2.write_text(
        spec_file.read_text().replace("exp-cli-env-src", "exp-cli-flag-src"),
        encoding="utf-8",
    )
    code, pushed2 = cli("exp", "push", str(spec_file2), "--git-source", str(bare))
    assert code == 0 and pushed2["base_sha"] == head_sha


@pytest.mark.parametrize("bad_sha", ["abc", "A" * 40, "g" * 40, "a" * 39])
def test_push_rejects_invalid_base_sha(conn, cluster_home, bad_sha):
    spec = expfile.parse_spec(_raw_spec(exp_id="exp-badsha"))
    with pytest.raises(VerbError) as exc:
        experiments.push_experiment(conn, spec, cluster_home=cluster_home, base_sha=bad_sha)
    assert exc.value.error == "bad_args"
    assert conn.execute("SELECT COUNT(*) FROM experiments").fetchone()[0] == 0


@pytest.mark.parametrize("arm2_override,expected_error", [
    ({"vendor": "nonexistent"}, "unknown_vendor"),
    ({"effort": "ludicrous"}, "bad_effort"),
    ({"bundle": "missing@9"}, "bad_bundle"),
    ({"vendor": "codex", "subclusters": {"worker": True}}, "bad_args"),
])
def test_push_atomic_rollback_when_arm2_fails_validation(
    conn, cluster_home, arm2_override, expected_error
):
    spec = expfile.parse_spec(_raw_spec(
        exp_id="exp-rollback",
        arms={"good": {"vendor": "claude", "effort": "high"}, "bad": arm2_override},
    ))
    with pytest.raises(VerbError) as exc:
        experiments.push_experiment(conn, spec, cluster_home=cluster_home, base_sha=SHA_A)
    assert exc.value.error == expected_error
    assert conn.execute("SELECT COUNT(*) FROM experiments").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM experiment_arms").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0


def test_push_atomic_rollback_when_bundle_enables_subcluster_on_unsupported_vendor(
    conn, cluster_home, tmp_path
):
    sub_bundle = _install_custom_bundle(
        cluster_home, tmp_path, "subon", "1", allow_subcluster_worker=True
    )
    spec = expfile.parse_spec(_raw_spec(
        exp_id="exp-sub-bundle",
        arms={
            "good": {"vendor": "claude"},
            "bad": {"vendor": "codex", "bundle": sub_bundle},
        },
    ))
    with pytest.raises(VerbError) as exc:
        experiments.push_experiment(conn, spec, cluster_home=cluster_home, base_sha=SHA_A)
    assert exc.value.error == "bad_args"
    assert conn.execute("SELECT COUNT(*) FROM experiments").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM experiment_arms").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0


def test_push_atomic_rollback_on_missing_dependency_and_duplicate_ids(conn, cluster_home):
    dep_spec = expfile.parse_spec(_raw_spec(exp_id="exp-dep", depends_on=["no-such-order"]))
    with pytest.raises(VerbError) as exc:
        experiments.push_experiment(conn, dep_spec, cluster_home=cluster_home, base_sha=SHA_A)
    assert exc.value.error == "bad_args"
    assert conn.execute("SELECT COUNT(*) FROM experiments").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0

    # Pre-existing order colliding with arm 2's order_id rolls back cleanly
    existing_args = orders.normalise(
        order_id="exp-dup--candidate",
        project="proj",
        repo="owner/proj",
        default_branch="main",
        title="Existing",
        brief="already here",
        test_cmd="uv run pytest",
    )
    orders.push(conn, existing_args)
    dup_spec = expfile.parse_spec(_raw_spec(exp_id="exp-dup"))
    with pytest.raises(VerbError) as exc:
        experiments.push_experiment(conn, dup_spec, cluster_home=cluster_home, base_sha=SHA_A)
    assert exc.value.error == "order_id_reused"
    assert conn.execute("SELECT COUNT(*) FROM experiments").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM experiment_arms").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 1


def test_push_with_release_flag_starts_all_arms_atomically(conn, cluster_home):
    spec = expfile.parse_spec(_raw_spec(exp_id="exp-imm-rel"))
    out = experiments.push_experiment(
        conn, spec, cluster_home=cluster_home, base_sha=SHA_A, release=True, now=100.0
    )
    assert out["state"] == "running"
    assert all(a["state"] == "starting" for a in out["arms"])
    exp = conn.execute("SELECT state, released_at FROM experiments WHERE exp_id = ?",
                       ("exp-imm-rel",)).fetchone()
    assert (exp["state"], exp["released_at"]) == ("running", 100.0)
    ord_rows = conn.execute("SELECT state, released_at FROM orders WHERE experiment_id = ?",
                            ("exp-imm-rel",)).fetchall()
    assert [(r["state"], r["released_at"]) for r in ord_rows] == [
        ("starting", 100.0), ("starting", 100.0)
    ]


# -- 4. Atomic exp release


def test_release_atomic_idempotent_and_refuses_partial_held(conn, cluster_home):
    spec = expfile.parse_spec(_raw_spec(
        exp_id="exp-rel",
        arms={"a": {}, "b": {}, "c": {}},
    ))
    experiments.push_experiment(conn, spec, cluster_home=cluster_home, base_sha=SHA_A, now=10.0)

    # First verify refusal when one arm is not held (and zero arms move!)
    with db.write(conn):
        machines.move_order(conn, "exp-rel--b", "held", "cancelled", reason="manual", now=11.0)
    with pytest.raises(VerbError) as exc:
        experiments.release_experiment(conn, "exp-rel", command_id="rel-fail", now=12.0)
    assert exc.value.error == "invalid_state"
    assert conn.execute("SELECT state FROM experiments WHERE exp_id = ?",
                        ("exp-rel",)).fetchone()["state"] == "held"
    assert conn.execute("SELECT state FROM orders WHERE order_id = ?",
                        ("exp-rel--a",)).fetchone()["state"] == "held"
    assert conn.execute("SELECT state FROM orders WHERE order_id = ?",
                        ("exp-rel--c",)).fetchone()["state"] == "held"

    # Fresh experiment where all 3 arms are held -> atomic release + idempotent replay
    spec2 = expfile.parse_spec(_raw_spec(exp_id="exp-rel2", arms={"a": {}, "b": {}, "c": {}}))
    experiments.push_experiment(conn, spec2, cluster_home=cluster_home, base_sha=SHA_A, now=20.0)
    res = experiments.release_experiment(conn, "exp-rel2", command_id="rel-ok", now=25.0)
    assert res["ok"] is True
    assert res["state"] == "running"
    assert [a["arm_name"] for a in res["arms"]] == ["a", "b", "c"]
    assert all(a["state"] == "starting" for a in res["arms"])

    events_before = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    replay = experiments.release_experiment(conn, "exp-rel2", command_id="rel-ok", now=30.0)
    assert replay["duplicate"] is True
    assert replay["state"] == "running"
    assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == events_before

    with pytest.raises(VerbError) as exc:
        experiments.release_experiment(conn, "exp-rel", command_id="rel-ok", now=31.0)
    assert exc.value.error == "command_id_reused"


# -- 5. exp status (filtering, latest judgement, v4 fallback)


def test_status_lists_filters_and_includes_latest_judgement(conn, cluster_home):
    s1 = expfile.parse_spec(_raw_spec(exp_id="exp-p1", project="p1"))
    s2 = expfile.parse_spec(_raw_spec(exp_id="exp-p2", project="p2"))
    experiments.push_experiment(conn, s1, cluster_home=cluster_home, base_sha=SHA_A, now=1.0)
    experiments.push_experiment(conn, s2, cluster_home=cluster_home, base_sha=SHA_B, now=2.0)

    with db.write(conn):
        conn.execute(
            "INSERT INTO experiment_judgements (judgement_id, exp_id, session_id, judge_vendor,"
            " judge_model, judge_effort, seed, label_map_json, state, winner_arm, ranking_json,"
            " scores_json, raw_json, error, created_at, completed_at)"
            " VALUES ('j-00000001', 'exp-p1', NULL, 'claude', 'opus', 'high', 7,"
            " '{\"A\":\"baseline\",\"B\":\"candidate\"}', 'completed', 'candidate',"
            " '[\"candidate\",\"baseline\"]', '{}', '{}', NULL, 5.0, 6.0)"
        )

    all_out = experiments.status_experiments(conn)
    assert [e["exp_id"] for e in all_out["experiments"]] == ["exp-p1", "exp-p2"]
    assert all_out["experiments"][0]["latest_judgement"]["winner_arm"] == "candidate"
    assert all_out["experiments"][0]["latest_judgement"]["ranking"] == ["candidate", "baseline"]
    assert all_out["experiments"][1]["latest_judgement"] is None

    p2_out = experiments.status_experiments(conn, project="p2")
    assert [e["exp_id"] for e in p2_out["experiments"]] == ["exp-p2"]

    one_out = experiments.status_experiments(conn, exp_id="exp-p1", project="p1")
    assert len(one_out["experiments"]) == 1
    assert [a["arm_name"] for a in one_out["experiments"][0]["arms"]] == ["baseline", "candidate"]

    with pytest.raises(VerbError) as exc:
        experiments.status_experiments(conn, exp_id="exp-p1", project="p2")
    assert exc.value.error == "bad_args"


def test_status_v4_fallback_without_experiments_table(tmp_path):
    v4 = sqlite3.connect(tmp_path / "v4.db", isolation_level=None)
    v4.row_factory = sqlite3.Row
    v4.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
    v4.execute("INSERT INTO meta VALUES ('schema_version', '4')")
    try:
        assert experiments.status_experiments(v4)["experiments"] == []
        with pytest.raises(VerbError) as exc:
            experiments.status_experiments(v4, exp_id="exp-missing")
        assert exc.value.error == "unknown_experiment"
    finally:
        v4.close()


# -- 6. exp pick (3 arms, non-ready refusal, --force, cancel commands, next_actions)


def test_pick_3_arms_enqueues_cancel_for_losers_and_returns_gh_actions(conn, cluster_home):
    spec = expfile.parse_spec(_raw_spec(
        exp_id="exp-3way",
        repo="acme/widget",
        arms={"arm0": {}, "arm1": {}, "arm2": {}},
    ))
    experiments.push_experiment(
        conn, spec, cluster_home=cluster_home, base_sha=SHA_A, release=True, now=10.0
    )
    # Move all 3 orders to running; only arm1 reaches ready_for_main with PRs attached
    with db.write(conn):
        for name, pr_num in (("arm0", 101), ("arm1", 102), ("arm2", 103)):
            oid = f"exp-3way--{name}"
            machines.move_order(conn, oid, "starting", "running", now=11.0)
            conn.execute("UPDATE orders SET main_pr = ? WHERE order_id = ?", (pr_num, oid))
        machines.move_order(conn, "exp-3way--arm1", "running", "finishing", now=12.0)
        machines.move_order(conn, "exp-3way--arm1", "finishing", "ready_for_main", now=13.0)

    # Non-ready winner refused without --force
    with pytest.raises(VerbError) as exc:
        experiments.pick_experiment(conn, "exp-3way", arm_name="arm0", command_id="pick-bad")
    assert exc.value.error == "invalid_state"
    assert conn.execute("SELECT state FROM experiments WHERE exp_id = ?",
                        ("exp-3way",)).fetchone()["state"] == "running"

    # Picking ready_for_main winner succeeds
    res = experiments.pick_experiment(
        conn, "exp-3way", arm_name="arm1", command_id="pick-win", now=20.0
    )
    assert res["ok"] is True
    assert res["state"] == "decided"
    assert res["winner_arm"] == "arm1"
    assert res["winner_order_id"] == "exp-3way--arm1"
    assert res["cancelled_arms"] == ["arm0", "arm2"]

    exp_row = conn.execute("SELECT state, winner_arm, decided_at FROM experiments WHERE exp_id = ?",
                           ("exp-3way",)).fetchone()
    assert (exp_row["state"], exp_row["winner_arm"], exp_row["decided_at"]) == (
        "decided", "arm1", 20.0
    )

    # Standard mode-A cancel commands enqueued for BOTH losing arms (not the winner)
    cmds = conn.execute(
        "SELECT command_id, verb, mode, order_id, state FROM commands"
        " WHERE verb = 'cancel' ORDER BY command_id"
    ).fetchall()
    assert [(c["command_id"], c["mode"], c["order_id"], c["state"]) for c in cmds] == [
        ("exp-pick-cancel-exp-3way-arm0", "A", "exp-3way--arm0", "pending"),
        ("exp-pick-cancel-exp-3way-arm2", "A", "exp-3way--arm2", "pending"),
    ]

    # Exact copy-pasteable gh commands in next_actions (and gh was never invoked!)
    actions = res["next_actions"]
    assert "gh pr ready 102 --repo acme/widget" in actions
    assert any("https://github.com/acme/widget/pull/102" in a for a in actions)
    assert (
        'gh pr close 101 --repo acme/widget --comment "Superseded by #102 (experiment exp-3way)"'
        in actions
    )
    assert (
        'gh pr close 103 --repo acme/widget --comment "Superseded by #102 (experiment exp-3way)"'
        in actions
    )

    # experiment_decided event emitted
    ev = conn.execute(
        "SELECT payload FROM events WHERE type = 'experiment_decided'"
    ).fetchone()
    assert ev is not None
    payload = json.loads(ev["payload"])
    assert payload["winner_arm"] == "arm1"
    assert payload["cancelled_arms"] == ["arm0", "arm2"]

    # Idempotent replay
    replay = experiments.pick_experiment(
        conn, "exp-3way", arm_name="arm1", command_id="pick-win", now=25.0
    )
    assert replay["duplicate"] is True
    assert replay["winner_arm"] == "arm1"


def test_pick_with_force_and_skips_terminal_loser(conn, cluster_home):
    spec = expfile.parse_spec(_raw_spec(exp_id="exp-force", arms={"a": {}, "b": {}, "c": {}}))
    experiments.push_experiment(
        conn, spec, cluster_home=cluster_home, base_sha=SHA_A, release=True, now=1.0
    )
    with db.write(conn):
        machines.move_order(conn, "exp-force--c", "starting", "failed", reason="boom", now=2.0)
    res = experiments.pick_experiment(
        conn, "exp-force", arm_name="a", command_id="pick-f", force=True, now=3.0
    )
    assert res["winner_arm"] == "a"
    assert res["cancelled_arms"] == ["b"]  # c is already terminal (failed)


# -- 7. exp cancel


def test_cancel_experiment_cancels_all_non_terminal_arms(conn, cluster_home):
    spec = expfile.parse_spec(_raw_spec(exp_id="exp-can", arms={"a": {}, "b": {}, "c": {}}))
    experiments.push_experiment(
        conn, spec, cluster_home=cluster_home, base_sha=SHA_A, release=True, now=1.0
    )
    with db.write(conn):
        machines.move_order(conn, "exp-can--c", "starting", "cancelled", reason="prior", now=2.0)

    res = experiments.cancel_experiment(conn, "exp-can", command_id="can-1", now=3.0)
    assert res["ok"] is True
    assert res["state"] == "cancelled"
    assert res["cancelled_arms"] == ["a", "b"]
    cmds = conn.execute(
        "SELECT command_id, verb, mode, order_id, state FROM commands"
        " WHERE verb = 'cancel' ORDER BY command_id"
    ).fetchall()
    assert [(c["command_id"], c["mode"], c["order_id"], c["state"]) for c in cmds] == [
        ("exp-cancel-exp-can-a", "A", "exp-can--a", "pending"),
        ("exp-cancel-exp-can-b", "A", "exp-can--b", "pending"),
    ]

    # Idempotent replay
    replay = experiments.cancel_experiment(conn, "exp-can", command_id="can-1", now=4.0)
    assert replay["duplicate"] is True
    assert replay["state"] == "cancelled"

    # Cancelling again with a new command_id is refused
    with pytest.raises(VerbError) as exc:
        experiments.cancel_experiment(conn, "exp-can", command_id="can-2", now=5.0)
    assert exc.value.error == "invalid_state"


# -- 8. CLI wiring (`cli.main(["exp", ...])`)


def test_cli_exp_full_lifecycle_and_lazy_subcommands(cli, tmp_path, conn, capsys, monkeypatch):
    spec_file = tmp_path / "exp.toml"
    spec_file.write_text(
        """
exp_id = "exp-cli"
kind = "work"
project = "demo"
repo = "owner/demo"
default_branch = "main"
title = "CLI Experiment"
brief = "Test full CLI path."
test_cmd = "uv run pytest"

[arms.left]
model = "sonnet"

[arms.right]
model = "opus"
""".strip()
        + "\n",
        encoding="utf-8",
    )

    code, pushed = cli("exp", "push", str(spec_file), "--base-sha", SHA_A)
    assert code == 0
    assert pushed["ok"] is True
    assert pushed["exp_id"] == "exp-cli"
    assert pushed["state"] == "held"

    code, st = cli("exp", "status", "exp-cli")
    assert code == 0
    assert st["experiments"][0]["state"] == "held"
    assert [a["arm_name"] for a in st["experiments"][0]["arms"]] == ["left", "right"]

    code, rel = cli("exp", "release", "exp-cli", "--command-id", "cli-rel-1")
    assert code == 0
    assert rel["state"] == "running"

    with db.write(conn):
        machines.move_order(conn, "exp-cli--left", "starting", "running")
        machines.move_order(conn, "exp-cli--left", "running", "finishing")
        machines.move_order(conn, "exp-cli--left", "finishing", "ready_for_main")
        conn.execute("UPDATE orders SET main_pr = 55 WHERE order_id = 'exp-cli--left'")
        conn.execute("UPDATE orders SET main_pr = 56 WHERE order_id = 'exp-cli--right'")

    code, picked = cli("exp", "pick", "exp-cli", "--arm", "left", "--command-id", "cli-pick-1")
    assert code == 0
    assert picked["winner_arm"] == "left"
    assert "gh pr ready 55 --repo owner/demo" in picked["next_actions"]

    # Second experiment to test `exp cancel` via CLI
    spec_file2 = tmp_path / "exp2.toml"
    spec_file2.write_text(spec_file.read_text().replace("exp-cli", "exp-cli-2"), encoding="utf-8")
    code, _ = cli("exp", "push", str(spec_file2), "--base-sha", SHA_B, "--release")
    assert code == 0
    code, cancelled = cli("exp", "cancel", "exp-cli-2", "--command-id", "cli-can-1")
    assert code == 0
    assert cancelled["state"] == "cancelled"
    assert cancelled["cancelled_arms"] == ["left", "right"]

    # Help, missing subcommand, unknown subcommand
    capsys.readouterr()
    assert main(["exp", "--help"]) == 0
    assert "push <spec_path>" in capsys.readouterr().out
    assert cli("exp")[0] == 2
    assert cli("exp", "bogus")[0] == 2

    # `exp report` is implemented; unimplemented lazy subcommands return 1 cleanly
    code, rep = cli("exp", "report", "exp-cli")
    assert code == 0 and rep["ok"] is True and rep["exp_id"] == "exp-cli"
    code, jdg = cli("exp", "judge", "exp-cli")
    assert code == 1 and jdg["error"] == "not_implemented"

    # When module is present, lazy dispatch delegates to report_verb / judge_verb
    fake_report = types.ModuleType("cluster.exp_report")
    seen: list[list[str]] = []

    def _report_verb(argv: list[str]) -> int:
        seen.append(argv)
        print(json.dumps({"ok": True, "delegated": "report"}))
        return 0

    fake_report.report_verb = _report_verb  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "cluster.exp_report", fake_report)
    real_find_spec = experiments.importlib.util.find_spec
    monkeypatch.setattr(
        experiments.importlib.util,
        "find_spec",
        lambda name, package=None: (
            object() if name == "cluster.exp_report" else real_find_spec(name, package)
        ),
    )
    code, delegated = cli("exp", "report", "exp-cli")
    assert code == 0 and delegated["delegated"] == "report"
    assert seen == [["exp-cli", "--json"]]
