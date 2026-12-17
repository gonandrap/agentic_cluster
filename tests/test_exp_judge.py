"""Tests for synchronous N-arm blind cold judge (`exp_judge.py`), `cluster judge` verb auth &
validation, strict guard confinement, and judge cost isolation (Decisions E3, E10, E11, E12)."""

import io
import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from cluster import (
    db,
    exp_judge,
    experiments,
    expfile,
    gitcmd,
    guards,
    hook,
    ordercost,
    prices,
    sessions,
)
from cluster.errors import VerbError
from cluster.identity import Caller


@pytest.fixture(autouse=True)
def no_session_env(monkeypatch):
    for name in ("CLUSTER_SESSION", "CLUSTER_ROLE", "CLUSTER_BRANCH"):
        monkeypatch.delenv(name, raising=False)


def _git_init_repo(tmp_path: Path, name: str = "origin") -> tuple[Path, Path, str]:
    """Create a bare origin repo + working clone with an initial commit on `main`.
    Returns `(bare_origin, work_dir, base_sha)`."""
    bare = tmp_path / f"{name}.git"
    work = tmp_path / f"{name}-work"
    gitcmd.run("init", "-q", "--bare", "--initial-branch=main", str(bare))
    gitcmd.run("clone", "-q", str(bare), str(work))
    gitcmd.run("config", "user.name", "Base Author", cwd=work)
    gitcmd.run("config", "user.email", "base@example.com", cwd=work)
    (work / "README.md").write_text("# Demo project\n", encoding="utf-8")
    (work / "app.py").write_text("def greet() -> str:\n    return 'hello'\n", encoding="utf-8")
    gitcmd.run("add", ".", cwd=work)
    gitcmd.run("commit", "-q", "-m", "initial base commit", cwd=work)
    gitcmd.run("push", "-q", "origin", "main", cwd=work)
    base_sha = gitcmd.out("rev-parse", "HEAD", cwd=work)
    return bare, work, base_sha


def _push_arm_branch(
    work: Path,
    cluster_id: str,
    base_ref: str,
    files: dict[str, str],
    *,
    commit_msg: str,
    author_name: str = "Secret Arm Author",
    author_email: str = "arm-secret@example.com",
) -> str:
    """Create and push `cluster/<cluster_id>` from `base_ref` with `files`, return head SHA."""
    branch = f"cluster/{cluster_id}"
    gitcmd.run("checkout", "-q", "-B", branch, base_ref, cwd=work)
    gitcmd.run("config", "user.name", author_name, cwd=work)
    gitcmd.run("config", "user.email", author_email, cwd=work)
    for rel, content in files.items():
        target = work / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    gitcmd.run("add", ".", cwd=work)
    gitcmd.run("commit", "-q", "-m", commit_msg, cwd=work)
    head_sha = gitcmd.out("rev-parse", "HEAD", cwd=work)
    gitcmd.run("push", "-q", "origin", f"HEAD:refs/heads/{branch}", cwd=work)
    return head_sha


def _advance_main(work: Path, base_sha: str, rel: str = "unrelated_main.txt") -> str:
    """Land an unrelated commit on `main` after `base_sha` and push it to `origin`."""
    gitcmd.run("checkout", "-q", "-B", "main", base_sha, cwd=work)
    gitcmd.run("config", "user.name", "Main Committer", cwd=work)
    gitcmd.run("config", "user.email", "main@example.com", cwd=work)
    (work / rel).write_text("unrelated main change after experiment start\n", encoding="utf-8")
    gitcmd.run("add", rel, cwd=work)
    gitcmd.run("commit", "-q", "-m", "unrelated main commit", cwd=work)
    new_main = gitcmd.out("rev-parse", "HEAD", cwd=work)
    gitcmd.run("push", "-q", "origin", "main", cwd=work)
    return new_main


def _create_experiment(
    conn: sqlite3.Connection,
    cluster_home: Path,
    *,
    exp_id: str,
    base_sha: str,
    bare_origin: Path,
    arms_spec: dict[str, dict[str, Any]],
    release: bool = True,
) -> dict[str, Any]:
    raw = {
        "exp_id": exp_id,
        "kind": "feature",
        "project": "demo-proj",
        "repo": "acme/demo-repo",
        "default_branch": "main",
        "title": "Blind Judge Test Feature",
        "brief": "Implement greeting customization with unit tests.",
        "test_cmd": "pytest",
        "arms": arms_spec,
    }
    spec = expfile.parse_spec(raw)
    return experiments.push_experiment(
        conn,
        spec,
        cluster_home=cluster_home,
        base_sha=base_sha,
        release=release,
        git_source=str(bare_origin),
    )


def _valid_payload(
    labels: list[str],
    *,
    winner: str | None = None,
    ranking: list[str] | None = None,
) -> dict[str, Any]:
    rank = list(labels) if ranking is None else list(ranking)
    win = rank[0] if winner is None else winner
    arms: dict[str, Any] = {}
    for idx, lbl in enumerate(labels):
        arms[lbl] = {
            "scores": {
                "correctness": max(1, 5 - idx),
                "completeness": 4,
                "architecture": 4,
                "tests": 5,
                "diff_hygiene": 4,
            },
            "external_bugs": (
                []
                if idx == 0
                else [
                    {
                        "severity": "minor",
                        "file": "app.py",
                        "line": 2,
                        "description": f"Minor edge case in candidate {lbl}.",
                    }
                ]
            ),
            "summary": f"Candidate {lbl} implementation summary.",
        }
    return {
        "arms": arms,
        "ranking": rank,
        "winner": win,
        "rationale": f"Ranked {rank} based on correctness, tests, and diff hygiene.",
    }


def _transcript_jsonl(path: Path, *, model: str = "claude-opus-4-6") -> Path:
    """Write a minimal Claude-format JSONL transcript with known token counts."""
    path.parent.mkdir(parents=True, exist_ok=True)
    entry = {
        "type": "assistant",
        "timestamp": "2026-12-16T18:00:00Z",
        "message": {
            "id": "msg_judge_001",
            "model": model,
            "usage": {
                "input_tokens": 1000,
                "output_tokens": 500,
                "cache_read_input_tokens": 2000,
                "cache_creation_input_tokens": 100,
                "cache_creation": {
                    "ephemeral_5m_input_tokens": 100,
                    "ephemeral_1h_input_tokens": 0,
                },
            },
        },
    }
    path.write_text(json.dumps(entry) + "\n", encoding="utf-8")
    return path


# -- 1. label generation & deterministic shuffling


def test_labels_for_and_build_label_map():
    assert exp_judge.labels_for(2) == ["A", "B"]
    assert exp_judge.labels_for(3) == ["A", "B", "C"]
    assert exp_judge.labels_for(26) == [chr(ord("A") + i) for i in range(26)]
    assert exp_judge.labels_for(27)[:3] == ["A1", "A2", "A3"]
    assert exp_judge.labels_for(27)[-1] == "A27"

    with pytest.raises(ValueError):
        exp_judge.labels_for(1)
    with pytest.raises(ValueError):
        exp_judge.labels_for(True)  # type: ignore[arg-type]

    s1, m1 = exp_judge.build_label_map(["alpha", "beta", "gamma"], seed=42)
    s2, m2 = exp_judge.build_label_map(["alpha", "beta", "gamma"], seed=42)
    assert s1 == s2 == 42
    assert m1 == m2
    assert set(m1.keys()) == {"A", "B", "C"}
    assert set(m1.values()) == {"alpha", "beta", "gamma"}

    # CSPRNG seed when seed=None
    rand_seed, rand_map = exp_judge.build_label_map(["alpha", "beta"])
    assert isinstance(rand_seed, int) and rand_seed >= 0
    assert set(rand_map.values()) == {"alpha", "beta"}

    with pytest.raises(VerbError) as exc:
        exp_judge.build_label_map(["only-one"])
    assert exc.value.error == "bad_args"
    with pytest.raises(VerbError) as exc2:
        exp_judge.build_label_map(["dup", "dup"])
    assert exc2.value.error == "bad_args"


# -- 2. anonymized N-arm diff bundle (N = 2 and N = 3, main_moved, zero leaks)


@pytest.mark.parametrize("n_arms", [2, 3])
def test_build_judge_inputs_anonymized_clean_tree_and_main_moved(
    n_arms, conn, cluster_home, tmp_path
):
    bare, work, base_sha = _git_init_repo(tmp_path)
    new_main = _advance_main(work, base_sha)

    arm_defs: dict[str, dict[str, Any]] = {
        "zebra-baseline": {
            "vendor": "claude",
            "model": "claude-sonnet-4-6",
            "effort": "medium",
            "harness_label": "harness-alpha-tag",
        },
        "mango-candidate": {
            "vendor": "agy",
            "model": "gemini-2.5-pro",
            "effort": "high",
            "harness_label": "harness-beta-tag",
        },
    }
    if n_arms == 3:
        arm_defs["cobalt-third"] = {
            "vendor": "codex",
            "model": "gpt-5.4",
            "effort": "high",
            "harness_label": "harness-gamma-tag",
        }

    pushed = _create_experiment(
        conn,
        cluster_home,
        exp_id=f"exp-n{n_arms}",
        base_sha=base_sha,
        bare_origin=bare,
        arms_spec=arm_defs,
    )

    arm_heads: dict[str, str] = {}
    with db.write(conn):
        for idx, arm in enumerate(pushed["arms"]):
            cid = arm["cluster_id"]
            oid = arm["order_id"]
            # Arm 0 simulates mainsync merging new_main into its branch before final PR!
            if idx == 0:
                head = _push_arm_branch(
                    work,
                    cid,
                    new_main,
                    {"app.py": f"def greet() -> str:\n    return 'hi-{idx}'\n"},
                    commit_msg=f"Secret commit by {arm['arm_name']} for {oid}",
                )
                synced = new_main
            else:
                head = _push_arm_branch(
                    work,
                    cid,
                    base_sha,
                    {"app.py": f"def greet() -> str:\n    return 'hi-{idx}'\n"},
                    commit_msg=f"Secret commit by {arm['arm_name']} for {oid}",
                )
                synced = base_sha
            arm_heads[arm["arm_name"]] = head
            conn.execute(
                "UPDATE orders SET state = 'ready_for_main', main_pr = ?, main_pr_head = ?,"
                " synced_main_sha = ? WHERE order_id = ?",
                (100 + idx, head, synced, oid),
            )
            conn.execute(
                "INSERT INTO prs (order_id, number, task_id, base, head_sha, ci_state,"
                " test_state, state, url, created_at, updated_at)"
                " VALUES (?, ?, NULL, 'main', ?, 'green', 'green', 'open', ?, 1, 1)",
                (oid, 100 + idx, head, f"https://github.com/acme/demo-repo/pull/{100 + idx}"),
            )

    arm_names = [a["arm_name"] for a in pushed["arms"]]
    _, label_map = exp_judge.build_label_map(arm_names, seed=7)
    jid = "j-11223344"

    jbundle = exp_judge.build_judge_inputs(
        conn,
        pushed["exp_id"],
        jid,
        label_map,
        cluster_home=cluster_home,
        git_source=str(bare),
    )

    # 1. Clean detached tree/ at base_sha, zero remotes, zero non-HEAD refs, zero arm objects
    assert gitcmd.out("rev-parse", "HEAD", cwd=jbundle.tree_dir) == base_sha
    sym = gitcmd.run("symbolic-ref", "-q", "HEAD", cwd=jbundle.tree_dir, check=False)
    assert sym.returncode != 0
    assert gitcmd.out("remote", cwd=jbundle.tree_dir) == ""
    assert gitcmd.out("for-each-ref", cwd=jbundle.tree_dir) == ""
    for head in arm_heads.values():
        assert (
            gitcmd.run("cat-file", "-e", head, cwd=jbundle.tree_dir, check=False).returncode != 0
        )
    assert not (jbundle.tree_dir / "unrelated_main.txt").exists()

    # 2. main_moved flag & merge-base diff excludes unrelated main commit
    proof = json.loads((jbundle.inputs_dir / "test_proof.json").read_text(encoding="utf-8"))
    assert set(proof.keys()) == set(label_map.keys())
    for lbl, arm_name in label_map.items():
        if arm_name == "zebra-baseline":
            assert proof[lbl]["main_moved"] is True
        else:
            assert proof[lbl]["main_moved"] is False
        assert proof[lbl]["ci_state"] == "green"
        assert proof[lbl]["test_state"] == "green"
        assert proof[lbl]["checks_passed"] is True
        patch_text = (jbundle.inputs_dir / f"arm_{lbl}.patch").read_text(encoding="utf-8")
        assert "unrelated_main.txt" not in patch_text
        assert "app.py" in patch_text

    # 3. manifest.json structure & diff_stat_json backfilled on experiment_arms
    manifest = json.loads((jbundle.inputs_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["inline_diffs"] is True
    assert set(manifest["arms"].keys()) == set(label_map.keys())
    for lbl in label_map:
        entry = manifest["arms"][lbl]
        assert entry["files_changed"] == 1
        assert entry["insertions"] == 1
        assert entry["deletions"] == 1
        assert entry["patch_file"] == f"arm_{lbl}.patch"
        assert entry["stat_file"] == f"arm_{lbl}.stat"
        assert entry["patch_bytes"] > 0

    for arm in pushed["arms"]:
        stat_json = conn.execute(
            "SELECT diff_stat_json FROM experiment_arms WHERE exp_id = ? AND arm_name = ?",
            (pushed["exp_id"], arm["arm_name"]),
        ).fetchone()[0]
        assert stat_json is not None
        parsed_stat = json.loads(stat_json)
        assert parsed_stat["files_changed"] == 1
        assert parsed_stat["head_sha"] == arm_heads[arm["arm_name"]]

    # 4. Zero-leak audit across EVERY artifact in inputs/ AND the generated prompt
    prompt = exp_judge.build_judge_prompt(jid, jbundle.inputs_dir, manifest, jbundle.labels)
    forbidden = [
        *arm_names,
        *(a["order_id"] for a in pushed["arms"]),
        *(a["cluster_id"] for a in pushed["arms"]),
        "claude", "agy", "codex",
        "claude-sonnet-4-6", "gemini-2.5-pro", "gpt-5.4",
        "harness-alpha-tag", "harness-beta-tag", "harness-gamma-tag",
        "https://github.com/acme/demo-repo/pull/",
        "Secret Arm Author", "arm-secret@example.com",
        *arm_heads.values(),
    ]
    all_texts: dict[str, str] = {"prompt": prompt}
    for f in sorted(jbundle.inputs_dir.iterdir()):
        all_texts[f.name] = f.read_text(encoding="utf-8")
    for source_name, text in all_texts.items():
        for needle in forbidden:
            assert needle not in text, f"leaked {needle!r} in {source_name}"


# -- 3. manifest size guard (inline_diffs=False, untruncated patch on disk)


def test_manifest_size_guard_keeps_full_patch_on_disk_and_omits_inline(
    conn, cluster_home, tmp_path
):
    bare, work, base_sha = _git_init_repo(tmp_path)
    pushed = _create_experiment(
        conn,
        cluster_home,
        exp_id="exp-large",
        base_sha=base_sha,
        bare_origin=bare,
        arms_spec={"small": {"model": "sonnet"}, "big": {"model": "opus"}},
    )
    # Single arm diff > MAX_ARM_INLINE_DIFF_BYTES (128 KiB)
    big_content = "".join(f"line_{i:05d} = 'x' * 40\n" for i in range(6000))
    assert len(big_content.encode("utf-8")) > exp_judge.MAX_ARM_INLINE_DIFF_BYTES

    with db.write(conn):
        for arm in pushed["arms"]:
            cid = arm["cluster_id"]
            oid = arm["order_id"]
            if arm["arm_name"] == "big":
                head = _push_arm_branch(
                    work, cid, base_sha, {"huge.py": big_content}, commit_msg="big change"
                )
            else:
                head = _push_arm_branch(
                    work, cid, base_sha, {"small.py": "x = 1\n"}, commit_msg="small change"
                )
            conn.execute(
                "UPDATE orders SET state = 'ready_for_main', main_pr_head = ? WHERE order_id = ?",
                (head, oid),
            )

    _, label_map = exp_judge.build_label_map(["small", "big"], seed=1)
    big_label = next(k for k, v in label_map.items() if v == "big")
    jid = "j-aabbccdd"

    jbundle = exp_judge.build_judge_inputs(
        conn, "exp-large", jid, label_map, cluster_home=cluster_home, git_source=str(bare)
    )
    assert jbundle.manifest["inline_diffs"] is False
    assert jbundle.manifest["arms"][big_label]["patch_bytes"] > exp_judge.MAX_ARM_INLINE_DIFF_BYTES

    # Ground-truth patch on disk is NOT truncated
    disk_patch = (jbundle.inputs_dir / f"arm_{big_label}.patch").read_text(encoding="utf-8")
    assert "line_00000 = 'x' * 40" in disk_patch
    assert "line_05999 = 'x' * 40" in disk_patch

    # Prompt stays lean and points judge to Read ../inputs/arm_<L>.patch (relative to tree/ cwd)
    prompt = exp_judge.build_judge_prompt(
        jid, jbundle.inputs_dir, jbundle.manifest, jbundle.labels
    )
    assert "line_05999" not in prompt
    assert f"../inputs/arm_{big_label}.patch" in prompt
    assert "Read" in prompt or "read_file" in prompt


# -- 4. guard confinement for judge sessions


def test_judge_guard_confinement_allows_tree_and_inputs_and_refuses_escape(tmp_path):
    # Put CLUSTER_HOME under its own subdir so Path(ch).parent is an ancestor of CLUSTER_HOME
    # only (not of home_dir / transcripts), isolating cluster_home confinement assertions.
    ch = str(tmp_path / "store" / "ch")
    home_dir = str(tmp_path / "home")
    cid = "k-12345678"
    exp_id = "exp-confine"
    jid = "j-abcdef01"
    tree = f"{ch}/experiments/{exp_id}/judge/{jid}/tree"
    inputs = f"{ch}/experiments/{exp_id}/judge/{jid}/inputs"
    Path(tree).mkdir(parents=True)
    Path(inputs).mkdir(parents=True)

    env = {
        "CLUSTER_ROLE": "reviewer",
        "CLUSTER_SESSION": "s-11111111",
        "CLUSTER_HOME": ch,
        "CLUSTER_BRANCH": exp_judge.judge_branch(cid, exp_id, jid),
        "HOME": home_dir,
    }
    ctx = guards.context(env, tree)
    assert ctx.own == (tree, inputs)
    assert ctx.cluster_id == cid

    # Reads inside tree/ and inputs/ are allowed
    assert guards.decide("Read", {"file_path": f"{tree}/app.py"}, ctx).refusal is None
    assert guards.decide("Read", {"file_path": f"{inputs}/arm_A.patch"}, ctx).refusal is None

    # Writes inside tree/ and inputs/ are refused (role_no_edit)
    assert guards.decide("Write", {"file_path": f"{tree}/app.py", "content": "x"}, ctx).refusal == (
        guards.Refusal("role_no_edit", "Write")
    )
    assert guards.decide(
        "Write", {"file_path": f"{inputs}/arm_A.patch", "content": "x"}, ctx
    ).refusal == guards.Refusal("role_no_edit", "Write")

    # Reads elsewhere in CLUSTER_HOME are refused (cluster_home)
    assert guards.decide("Read", {"file_path": f"{ch}/cluster.db"}, ctx).refusal == guards.Refusal(
        "cluster_home", "Read"
    )
    assert guards.decide(
        "Read", {"file_path": f"{ch}/clusters/k-99999999/clone/app.py"}, ctx
    ).refusal == guards.Refusal("cluster_home", "Read")
    assert guards.decide(
        "Read", {"file_path": f"{ch}/experiments/{exp_id}/judge/j-00000000/inputs/brief.md"}, ctx
    ).refusal == guards.Refusal("cluster_home", "Read")

    # Glob with relative, absolute, ~, or brace `..` / leading-brace patterns is refused
    for bad_glob in (
        {"pattern": "../../../../clusters/*"},
        {"pattern": "../settings/*"},
        {"pattern": "../*"},
        {"pattern": "*/../../settings/*"},
        {"path": inputs, "pattern": "../settings/*"},
        {"pattern": f"{tree}/**/../settings/*"},
        {"pattern": f"{tree}/**/**/**/**/**/../../../../../clusters/*"},
        {"pattern": "{a/b,c}/../../*"},
        {"pattern": f"{tree}/{{../settings,src}}/*"},
        {"pattern": f"{{{ch}/clusters/*,a}}"},
        {"pattern": "{~/.cluster/clusters/*,a}"},
        {"pattern": f"{tree}/src/{{a/{{b,c}}}}"},
        {"pattern": f"{tree}/src/{{a,b.py"},
    ):
        assert guards.decide("Glob", bad_glob, ctx).refusal == guards.Refusal(
            "cluster_home", "Glob"
        ), bad_glob
    # Glob inside tree/ or ../inputs/ stays allowed
    assert guards.decide("Glob", {"pattern": "**/*.py"}, ctx).refusal is None
    assert guards.decide("Glob", {"pattern": "**/*.{py,toml}"}, ctx).refusal is None
    assert guards.decide("Glob", {"pattern": "../inputs/*.patch"}, ctx).refusal is None
    assert guards.decide("Glob", {"pattern": f"{tree}/**/*.py"}, ctx).refusal is None
    assert guards.decide("Glob", {"pattern": f"{tree}/src/{{a,b}}.py"}, ctx).refusal is None

    # Bash globs and recursive reads escaping tree/ into CLUSTER_HOME are refused (even with real
    # files present on disk under ../settings and clusters/)
    settings_dir = Path(ch) / "experiments" / exp_id / "judge" / jid / "settings"
    settings_dir.mkdir(parents=True)
    (settings_dir / "s-11111111.json").write_text("{}", encoding="utf-8")
    arm_clone = Path(ch) / "clusters" / "k-99999999" / "clone"
    arm_clone.mkdir(parents=True)
    (arm_clone / "app.py").write_text("# arm code\n", encoding="utf-8")
    (Path(inputs) / "arm_A.patch").write_text("diff\n", encoding="utf-8")
    for bad_bash in (
        "cat ../settings/*",
        "ls ../*",
        "ls ../../../../clusters/*",
        "cat ../../../../clusters/*/settings/*",
        "cat ../../../../clusters/*/clone/app.py",
        "find ../../../../clusters/*",
        "grep -r arm ../../../../clusters",
        "cat */../../settings/*",
    ):
        d = guards.check_command(bad_bash, ctx)
        assert d.refusal is not None and d.refusal.rule == "cluster_home", (bad_bash, d)
    # Legitimate Bash reads/globs inside tree/ and ../inputs/ stay allowed
    for ok_bash in (
        "ls ../inputs/*.patch",
        "cat ../inputs/arm_*.patch",
        "ls *.py",
        "find . -name '*.py'",
    ):
        d = guards.check_command(ok_bash, ctx)
        assert d.refusal is None, (ok_bash, d)

    # Link-following recursive reads (`grep -R`, `find -L`) targeting a directory outside
    # CLUSTER_HOME whose symlinks lead into CLUSTER_HOME or an ancestor of CLUSTER_HOME are refused
    ext_dir = tmp_path / "ext"
    ext_dir.mkdir()
    (Path(ch) / "cluster.db").write_text("", encoding="utf-8")
    for idx, target in enumerate((Path(ch) / "cluster.db", arm_clone, Path(ch).parent)):
        sub = ext_dir / f"case{idx}"
        sub.mkdir()
        (sub / "lnk").symlink_to(target)
        for cmd in (f"grep -R secret {sub}", f"find -L {sub}"):
            d = guards.check_command(cmd, ctx)
            assert d.refusal is not None and d.refusal.rule == "cluster_home", (cmd, target, d)
    root_lnk = ext_dir / "root-ancestor-lnk"
    root_lnk.symlink_to(Path(ch).parent)
    d_root = guards.check_command(f"find -L {root_lnk}", ctx)
    assert d_root.refusal is not None and d_root.refusal.rule in ("cluster_home", "vendor_dir"), (
        d_root
    )
    assert guards._followed_rule(str(root_lnk), ctx) == "cluster_home"

    # gh and cluster status are refused to blind judge
    assert guards.check_command("gh pr list", ctx).refusal is not None
    assert guards.check_command("gh api repos/acme/demo/pulls", ctx).refusal is not None
    assert guards.check_command("cluster status", ctx).refusal == guards.Refusal(
        "cluster_role", "blind judge may not call status"
    )

    # cluster judge is allowed and recorded as verb "judge"
    d_file = guards.check_command(
        f"cluster judge {jid} --scores-file /tmp/scores.json", ctx
    )
    assert d_file.refusal is None and d_file.verb == "judge"
    d_inline = guards.check_command(
        f"cluster judge {jid} --scores-json '{{\"winner\":\"A\"}}'", ctx
    )
    assert d_inline.refusal is None and d_inline.verb == "judge"

    # Child subagents cannot invoke cluster judge
    child_ctx = guards.context(env, tree, is_child=True)
    d_child = guards.check_command(f"cluster judge {jid} --scores-json '{{}}'", child_ctx)
    assert d_child.refusal is not None and d_child.refusal.rule == "subagent_verb_refused"

    # Valid exp_id containing consecutive dots (accepted by expfile.EXP_ID_RE) works in guards
    dot_exp = "exp-v1..v2"
    dot_ctx = guards.context({**env, "CLUSTER_BRANCH": exp_judge.judge_branch(cid, dot_exp, jid)})
    assert dot_ctx.own == (
        f"{ch}/experiments/{dot_exp}/judge/{jid}/tree",
        f"{ch}/experiments/{dot_exp}/judge/{jid}/inputs",
    )

    # Non-reviewer or malformed judge branch is rejected with IdentityError
    for bad_env in (
        {**env, "CLUSTER_ROLE": "worker"},
        {**env, "CLUSTER_BRANCH": f"judge/{cid}/../{jid}"},
        {**env, "CLUSTER_BRANCH": f"judge/{cid}/../escape/{jid}"},
        {**env, "CLUSTER_BRANCH": f"judge/badcid/{exp_id}/{jid}"},
        {**env, "CLUSTER_BRANCH": f"judge/{cid}/{exp_id}/badjid"},
    ):
        with pytest.raises(guards.IdentityError):
            guards.context(bad_env, tree)


# -- 5. cluster judge verb auth & strict payload validation


def _setup_running_judgement(
    conn: sqlite3.Connection,
    cluster_home: Path,
    *,
    exp_id: str = "exp-val",
    jid: str = "j-12345678",
    sid: str = "s-judge001",
    label_map: dict[str, str] | None = None,
    jstate: str = "running",
    exp_state: str = "judging",
) -> dict[str, str]:
    lmap = label_map or {"A": "arm-beta", "B": "arm-alpha"}
    with db.write(conn):
        conn.execute(
            "INSERT INTO experiments (exp_id, project, repo, default_branch, title, brief,"
            " base_sha, state, spec_hash, created_at, updated_at)"
            " VALUES (?, 'proj', 'acme/repo', 'main', 'Title', 'Brief', ?, ?, 'hash', 1, 1)",
            (exp_id, "a" * 40, exp_state),
        )
        conn.execute(
            "INSERT INTO sessions (session_id, name, claude_session_id, order_id, task_id, role,"
            " cwd, state, vendor, created_at)"
            " VALUES (?, ?, ?, ?, NULL, 'reviewer', ?, 'working', 'claude', 1)",
            (sid, f"k-11111111-reviewer-judge-{jid}", f"cl-{sid}", exp_id, str(cluster_home)),
        )
        conn.execute(
            "INSERT INTO experiment_judgements (judgement_id, exp_id, session_id, judge_vendor,"
            " judge_model, judge_effort, seed, label_map_json, state, created_at)"
            " VALUES (?, ?, ?, 'claude', 'opus', 'high', 42, ?, ?, 1)",
            (jid, exp_id, sid, json.dumps(lmap, sort_keys=True), jstate),
        )
    return lmap


def test_submit_judgement_auth_state_and_deanonymization(conn, cluster_home):
    lmap = _setup_running_judgement(conn, cluster_home)
    jid = "j-12345678"
    sid = "s-judge001"
    valid = _valid_payload(["A", "B"], ranking=["A", "B"], winner="A")

    # Non-reviewer role refused
    for bad_role in ("lead", "worker", "integrator"):
        with db.write(conn), pytest.raises(VerbError) as exc:
            exp_judge.submit_judgement(
                conn, Caller(bad_role, sid, "exp-val", None, None, "u1"), jid, valid, now=10.0
            )
        assert exc.value.error == "role_refused"

    # Wrong session_id refused
    with db.write(conn), pytest.raises(VerbError) as exc:
        exp_judge.submit_judgement(
            conn, Caller("reviewer", "s-other999", "exp-val", None, None, "u2"), jid, valid,
            now=10.0,
        )
    assert exc.value.error == "role_refused"

    # Unknown judgement refused
    with db.write(conn), pytest.raises(VerbError) as exc:
        exp_judge.submit_judgement(
            conn, Caller("reviewer", sid, "exp-val", None, None, "u3"), "j-99999999", valid,
            now=10.0,
        )
    assert exc.value.error == "unknown_judgement"

    # Valid submission succeeds and de-anonymizes A->arm-beta, B->arm-alpha
    with db.write(conn):
        res = exp_judge.submit_judgement(
            conn, Caller("reviewer", sid, "exp-val", None, None, "u4"), jid, valid, now=10.0
        )
    assert res == {"ok": True, "contract": 1, "judgement_id": jid, "next": "end your turn"}

    row = conn.execute(
        "SELECT * FROM experiment_judgements WHERE judgement_id = ?", (jid,)
    ).fetchone()
    assert row["state"] == "completed"
    assert row["winner_arm"] == lmap["A"] == "arm-beta"
    assert json.loads(row["ranking_json"]) == ["arm-beta", "arm-alpha"]
    scores = json.loads(row["scores_json"])
    assert set(scores["arms"].keys()) == {"arm-beta", "arm-alpha"}
    assert scores["arms"]["arm-beta"]["scores"]["correctness"] == 5
    assert scores["arms"]["arm-alpha"]["scores"]["correctness"] == 4
    assert scores["rationale"] == valid["rationale"]
    assert json.loads(row["raw_json"]) == valid
    assert row["completed_at"] == 10.0

    # Experiment restored to running
    assert conn.execute("SELECT state FROM experiments WHERE exp_id = 'exp-val'").fetchone()[0] == (
        "running"
    )
    # experiment_judged event emitted
    ev = conn.execute(
        "SELECT payload FROM events WHERE type = 'experiment_judged'"
    ).fetchone()
    assert ev is not None
    ev_payload = json.loads(ev["payload"])
    assert ev_payload["winner_arm"] == "arm-beta"
    assert ev_payload["ranking"] == ["arm-beta", "arm-alpha"]

    # Re-submitting on completed judgement fails with state_changed
    with db.write(conn), pytest.raises(VerbError) as exc:
        exp_judge.submit_judgement(
            conn, Caller("reviewer", sid, "exp-val", None, None, "u5"), jid, valid, now=11.0
        )
    assert exc.value.error == "state_changed"


def test_submit_judgement_supports_tie_and_n3(conn, cluster_home):
    lmap = {"A": "third", "B": "first", "C": "second"}
    _setup_running_judgement(conn, cluster_home, exp_id="exp-n3-sub", jid="j-33333333",
                             sid="s-judge003", label_map=lmap)
    payload = _valid_payload(["A", "B", "C"], ranking=["B", "C", "A"], winner="tie")
    with db.write(conn):
        res = exp_judge.submit_judgement(
            conn, Caller("reviewer", "s-judge003", "exp-n3-sub", None, None, "u1"),
            "j-33333333", payload, now=20.0,
        )
    assert res["ok"] is True
    row = conn.execute(
        "SELECT winner_arm, ranking_json, scores_json FROM experiment_judgements"
        " WHERE judgement_id = 'j-33333333'"
    ).fetchone()
    assert row["winner_arm"] == "tie"
    assert json.loads(row["ranking_json"]) == ["first", "second", "third"]
    assert set(json.loads(row["scores_json"])["arms"].keys()) == {"first", "second", "third"}


@pytest.mark.parametrize("mutator", [
    lambda p: "not-a-dict",
    lambda p: {k: v for k, v in p.items() if k != "rationale"},
    lambda p: {**p, "rationale": "   "},
    lambda p: {**p, "arms": {"A": p["arms"]["A"]}},  # missing label B
    lambda p: {**p, "arms": {**p["arms"], "C": p["arms"]["A"]}},  # extra label C
    lambda p: {
        **p,
        "arms": {
            **p["arms"],
            "A": {**p["arms"]["A"], "scores": {**p["arms"]["A"]["scores"], "correctness": 0}},
        },
    },
    lambda p: {
        **p,
        "arms": {
            **p["arms"],
            "A": {**p["arms"]["A"], "scores": {**p["arms"]["A"]["scores"], "correctness": 6}},
        },
    },
    lambda p: {
        **p,
        "arms": {
            **p["arms"],
            "A": {**p["arms"]["A"], "scores": {**p["arms"]["A"]["scores"], "tests": True}},
        },
    },
    lambda p: {
        **p,
        "arms": {
            **p["arms"],
            "A": {**p["arms"]["A"], "scores": {**p["arms"]["A"]["scores"], "tests": 4.5}},
        },
    },
    lambda p: {
        **p,
        "arms": {
            **p["arms"],
            "A": {
                **p["arms"]["A"],
                "external_bugs": [
                    {"severity": "critical", "file": "a.py", "line": 1, "description": "x"}
                ],
            },
        },
    },
    lambda p: {
        **p,
        "arms": {
            **p["arms"],
            "A": {
                **p["arms"]["A"],
                "external_bugs": [
                    {"severity": "major", "file": "", "line": 1, "description": "x"}
                ],
            },
        },
    },
    lambda p: {
        **p,
        "arms": {
            **p["arms"],
            "A": {
                **p["arms"]["A"],
                "external_bugs": [
                    {"severity": "major", "file": "a.py", "line": 0, "description": "x"}
                ],
            },
        },
    },
    lambda p: {
        **p,
        "arms": {
            **p["arms"],
            "A": {
                **p["arms"]["A"],
                "external_bugs": [
                    {"severity": "major", "file": "a.py", "line": -3, "description": "x"}
                ],
            },
        },
    },
    lambda p: {
        **p,
        "arms": {
            **p["arms"],
            "A": {
                **p["arms"]["A"],
                "external_bugs": [
                    {"severity": "major", "file": "a.py", "line": True, "description": "x"}
                ],
            },
        },
    },
    lambda p: {
        **p,
        "arms": {
            **p["arms"],
            "A": {
                **p["arms"]["A"],
                "external_bugs": [
                    {"severity": "major", "file": "a.py", "description": "missing line key"}
                ],
            },
        },
    },
    lambda p: {
        **p,
        "arms": {
            **p["arms"],
            "A": {
                **p["arms"]["A"],
                "external_bugs": [
                    {"severity": "major", "file": "a.py", "line": None, "description": "  "}
                ],
            },
        },
    },
    lambda p: {
        **p,
        "arms": {**p["arms"], "A": {**p["arms"]["A"], "summary": ""}},
    },
    lambda p: {**p, "ranking": ["A"]},  # incomplete ranking
    lambda p: {**p, "ranking": ["A", "A"]},  # duplicate ranking
    lambda p: {**p, "ranking": ["A", "B", "C"]},  # extra ranking
    lambda p: {**p, "ranking": ["A", "B"], "winner": "B"},  # winner != ranking[0] and != tie
    lambda p: {**p, "ranking": ["A", "B"], "winner": "nobody"},
])
def test_validate_judgement_payload_refuses_invalid_shapes(mutator):
    base = _valid_payload(["A", "B"])
    bad = mutator(base)
    with pytest.raises(VerbError) as exc:
        exp_judge.validate_judgement_payload(bad, {"A", "B"})
    assert exc.value.error == "bad_args"


def test_cluster_judge_cli_via_real_hook_and_scores_file(conn, cli, cluster_home, tmp_path):
    jid = "j-55667788"
    sid = "s-judge009"
    cid = "k-12345678"
    exp_id = "exp-cli-j"
    tree = cluster_home / "experiments" / exp_id / "judge" / jid / "tree"
    inputs = cluster_home / "experiments" / exp_id / "judge" / jid / "inputs"
    tree.mkdir(parents=True)
    inputs.mkdir(parents=True)
    _setup_running_judgement(conn, cluster_home, exp_id=exp_id, jid=jid, sid=sid)
    with db.write(conn):
        conn.execute("UPDATE sessions SET cwd = ? WHERE session_id = ?", (str(tree), sid))

    scores_file = tmp_path / "scores.json"
    scores_file.write_text(json.dumps(_valid_payload(["A", "B"])), encoding="utf-8")

    # Missing verb_calls token is refused!
    rc, out = cli("judge", jid, "--scores-file", str(scores_file))
    assert rc == 1 and out["error"] == "no_verb_record"

    # Record via real PreToolUse hook as reviewer
    cmd = f"cluster judge {jid} --scores-file {scores_file} --json"
    payload = {
        "session_id": f"cl-{sid}",
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_use_id": "toolu_judge_1",
        "cwd": str(tree),
        "tool_input": {"command": cmd},
    }
    env = {
        "CLUSTER_ROLE": "reviewer",
        "CLUSTER_SESSION": sid,
        "CLUSTER_HOME": str(cluster_home),
        "CLUSTER_BRANCH": exp_judge.judge_branch(cid, exp_id, jid),
        "HOME": str(tmp_path / "home"),
    }
    out_buf, err_buf = io.StringIO(), io.StringIO()
    assert hook.run([], json.dumps(payload), env, out_buf, err_buf) == 0, err_buf.getvalue()

    rc, res = cli("judge", jid, "--scores-file", str(scores_file))
    assert rc == 0 and res["ok"] is True and res["judgement_id"] == jid

    # Invalid JSON or missing scores-file returns bad_args (exit 2)
    bad_file = tmp_path / "bad.json"
    bad_file.write_text("{not-json", encoding="utf-8")
    with pytest.raises(VerbError) as exc:
        exp_judge.load_scores_payload(str(bad_file), None)
    assert exc.value.error == "bad_args"
    with pytest.raises(VerbError) as exc2:
        exp_judge.load_scores_payload(str(tmp_path / "missing.json"), None)
    assert exc2.value.error == "bad_args"
    with pytest.raises(VerbError) as exc3:
        exp_judge.load_scores_payload(None, None)
    assert exc3.value.error == "bad_args"
    with pytest.raises(VerbError) as exc4:
        exp_judge.load_scores_payload(str(scores_file), "{}")
    assert exc4.value.error == "bad_args"


# -- 6. judge cost isolation (Decision E12)


def test_judge_cost_isolated_from_arm_order_cost(conn, cluster_home, tmp_path):
    bare, work, base_sha = _git_init_repo(tmp_path)
    pushed = _create_experiment(
        conn,
        cluster_home,
        exp_id="exp-cost",
        base_sha=base_sha,
        bare_origin=bare,
        arms_spec={"left": {"model": "claude-opus-4-6"}, "right": {"model": "claude-opus-4-6"}},
    )
    # Record a judge session with order_id = exp_id and real transcript usage
    judge_transcript = _transcript_jsonl(tmp_path / "judge.jsonl", model="claude-opus-4-6")
    with db.write(conn):
        conn.execute(
            "INSERT INTO sessions (session_id, name, order_id, task_id, role, state, vendor,"
            " model, transcript_path, created_at)"
            " VALUES ('s-judgecost', 'k-11111111-reviewer-judge-j-1', 'exp-cost', NULL,"
            " 'reviewer', 'ended', 'claude', 'claude-opus-4-6', ?, 1)",
            (str(judge_transcript),),
        )
    recorded = sessions.record_usage(conn, "s-judgecost", home=cluster_home)
    assert recorded is not None
    judge_usage = json.loads(
        conn.execute("SELECT usage FROM sessions WHERE session_id = 's-judgecost'").fetchone()[0]
    )
    assert judge_usage["input"] == 1000
    assert judge_usage["output"] == 500

    # Every arm's order_cost() must exclude the judge session completely!
    table = prices.load(cluster_home)
    with db.read(conn):
        for arm in pushed["arms"]:
            orow = conn.execute(
                "SELECT * FROM orders WHERE order_id = ?", (arm["order_id"],)
            ).fetchone()
            cost = ordercost.order_cost(conn, orow, table, {})
            assert cost["coverage"]["sessions"] == 0
            assert cost["tokens_by_class"]["input"] == 0
            assert cost["tokens_by_class"]["output"] == 0
            assert cost["usd_total"] is None


# -- 7. synchronous runner lifecycle (success + timeout + cleanup)


def test_run_judge_success_and_cleanup(conn, cluster_home, tmp_path):
    bare, work, base_sha = _git_init_repo(tmp_path)
    pushed = _create_experiment(
        conn,
        cluster_home,
        exp_id="exp-sync-ok",
        base_sha=base_sha,
        bare_origin=bare,
        arms_spec={"arm-a": {"model": "sonnet"}, "arm-b": {"model": "opus"}},
    )
    with db.write(conn):
        for idx, arm in enumerate(pushed["arms"]):
            head = _push_arm_branch(
                work,
                arm["cluster_id"],
                base_sha,
                {"app.py": f"def greet() -> str:\n    return 'v{idx}'\n"},
                commit_msg=f"arm {idx}",
            )
            conn.execute(
                "UPDATE orders SET state = 'ready_for_main', main_pr_head = ? WHERE order_id = ?",
                (head, arm["order_id"]),
            )

    seen_spawn: dict[str, Any] = {}
    stopped_sids: list[str] = []
    judge_transcript = _transcript_jsonl(tmp_path / "run-judge.jsonl")

    def fake_spawn(conn_arg, **kw):
        seen_spawn.update(kw)
        srow = kw["session_row"]
        assert srow["role"] == "reviewer"
        assert srow["order_id"] == "exp-sync-ok"
        assert Path(kw["tree_dir"]).is_dir()
        with db.write(conn_arg):
            conn_arg.execute(
                "UPDATE sessions SET claude_session_id = 'cl-j1', short_id = 'sh1',"
                " state = 'working', transcript_path = ? WHERE session_id = ?",
                (str(judge_transcript), srow["session_id"]),
            )
        return sessions.session_row(conn_arg, srow["session_id"])

    def fake_wait(conn_arg, **kw):
        jid = kw["judgement_id"]
        sid = kw["session_id"]
        # Experiment is in 'judging' while judge runs
        assert conn_arg.execute(
            "SELECT state FROM experiments WHERE exp_id = 'exp-sync-ok'"
        ).fetchone()[0] == "judging"
        with db.write(conn_arg):
            exp_judge.submit_judgement(
                conn_arg,
                Caller("reviewer", sid, "exp-sync-ok", None, None, "u-sync"),
                jid,
                _valid_payload(["A", "B"], ranking=["A", "B"], winner="A"),
                now=50.0,
            )
        return "completed"

    def fake_stop(conn_arg, **kw):
        stopped_sids.append(kw["session_id"])

    result = exp_judge.run_judge(
        conn,
        "exp-sync-ok",
        seed=99,
        cluster_home=cluster_home,
        git_source=str(bare),
        spawn_fn=fake_spawn,
        wait_fn=fake_wait,
        stop_fn=fake_stop,
    )
    assert result["ok"] is True
    assert result["state"] == "completed"
    assert result["seed"] == 99
    assert result["winner_arm"] == result["label_map"]["A"]
    assert result["usage"]["input"] == 1000
    assert stopped_sids == [result["session_id"]]

    # tree/ cleaned up; session ended; experiment back to running
    assert not Path(seen_spawn["tree_dir"]).exists()
    assert conn.execute(
        "SELECT state FROM sessions WHERE session_id = ?", (result["session_id"],)
    ).fetchone()[0] == "ended"
    assert conn.execute(
        "SELECT state FROM experiments WHERE exp_id = 'exp-sync-ok'"
    ).fetchone()[0] == "running"


def test_run_judge_timeout_marks_failed_cleans_tree_and_restores_running(
    conn, cluster_home, tmp_path
):
    bare, work, base_sha = _git_init_repo(tmp_path)
    pushed = _create_experiment(
        conn,
        cluster_home,
        exp_id="exp-sync-to",
        base_sha=base_sha,
        bare_origin=bare,
        arms_spec={"arm-a": {"model": "sonnet"}, "arm-b": {"model": "opus"}},
    )
    with db.write(conn):
        for idx, arm in enumerate(pushed["arms"]):
            head = _push_arm_branch(
                work,
                arm["cluster_id"],
                base_sha,
                {"app.py": f"def greet() -> str:\n    return 't{idx}'\n"},
                commit_msg=f"arm {idx}",
            )
            conn.execute(
                "UPDATE orders SET state = 'ready_for_main', main_pr_head = ? WHERE order_id = ?",
                (head, arm["order_id"]),
            )

    seen_tree: list[Path] = []
    now_clock = [0.0]

    def fake_clock() -> float:
        return now_clock[0]

    def fake_sleep(dt: float) -> None:
        now_clock[0] += dt

    def fake_spawn(conn_arg, **kw):
        seen_tree.append(Path(kw["tree_dir"]))
        assert seen_tree[0].is_dir()
        return kw["session_row"]

    with pytest.raises(VerbError) as exc:
        exp_judge.run_judge(
            conn,
            "exp-sync-to",
            seed=5,
            timeout=3.0,
            poll=1.0,
            cluster_home=cluster_home,
            git_source=str(bare),
            spawn_fn=fake_spawn,
            stop_fn=lambda conn_arg, **kw: None,
            sleep=fake_sleep,
            clock=fake_clock,
        )
    assert exc.value.error == "judge_timeout"
    assert len(seen_tree) == 1 and not seen_tree[0].exists()

    jrow = conn.execute(
        "SELECT state, error, session_id FROM experiment_judgements WHERE exp_id = 'exp-sync-to'"
    ).fetchone()
    assert jrow["state"] == "failed"
    assert "timed out" in jrow["error"]
    assert conn.execute(
        "SELECT state FROM sessions WHERE session_id = ?", (jrow["session_id"],)
    ).fetchone()[0] == "ended"
    assert conn.execute(
        "SELECT state FROM experiments WHERE exp_id = 'exp-sync-to'"
    ).fetchone()[0] == "running"


def test_run_judge_exits_promptly_when_session_becomes_idle_without_submitting(
    conn, cluster_home, tmp_path
):
    bare, work, base_sha = _git_init_repo(tmp_path)
    pushed = _create_experiment(
        conn,
        cluster_home,
        exp_id="exp-sync-idle",
        base_sha=base_sha,
        bare_origin=bare,
        arms_spec={"arm-a": {"model": "sonnet"}, "arm-b": {"model": "opus"}},
    )
    with db.write(conn):
        for idx, arm in enumerate(pushed["arms"]):
            head = _push_arm_branch(
                work,
                arm["cluster_id"],
                base_sha,
                {"app.py": f"def greet() -> str:\n    return 'i{idx}'\n"},
                commit_msg=f"arm {idx}",
            )
            conn.execute(
                "UPDATE orders SET state = 'ready_for_main', main_pr_head = ? WHERE order_id = ?",
                (head, arm["order_id"]),
            )

    sleeps: list[float] = []

    def fake_spawn(conn_arg, **kw):
        # Simulate Stop hook moving the single-turn judge to idle without submitting
        sid = kw["session_row"]["session_id"]
        with db.write(conn_arg):
            conn_arg.execute("UPDATE sessions SET state = 'idle' WHERE session_id = ?", (sid,))
        return sessions.session_row(conn_arg, sid)

    with pytest.raises(VerbError) as exc:
        exp_judge.run_judge(
            conn,
            "exp-sync-idle",
            seed=3,
            timeout=1800.0,
            poll=2.0,
            cluster_home=cluster_home,
            git_source=str(bare),
            spawn_fn=fake_spawn,
            stop_fn=lambda conn_arg, **kw: None,
            sleep=sleeps.append,
        )
    assert exc.value.error == "judge_failed"
    assert "finished its turn without submitting" in exc.value.fields["detail"]
    assert sleeps == []  # exited immediately without waiting for timeout
    assert conn.execute(
        "SELECT state FROM experiments WHERE exp_id = 'exp-sync-idle'"
    ).fetchone()[0] == "running"


def test_failing_concurrent_run_judge_does_not_clobber_active_judging_state(
    conn, cluster_home, tmp_path, monkeypatch
):
    bare, work, base_sha = _git_init_repo(tmp_path)
    _create_experiment(
        conn,
        cluster_home,
        exp_id="exp-race",
        base_sha=base_sha,
        bare_origin=bare,
        arms_spec={"arm-a": {"model": "sonnet"}, "arm-b": {"model": "opus"}},
    )

    def racing_build(conn_arg, exp_id, jid, lmap, **kw):
        # Simulate an active first judge moving the experiment running -> judging before
        # this second run_judge finishes building inputs (or fails mid-build)
        with db.write(conn_arg):
            conn_arg.execute(
                "UPDATE experiments SET state = 'judging' WHERE exp_id = ?", (exp_id,)
            )
        raise VerbError("git_error", detail="simulated build failure")

    monkeypatch.setattr(exp_judge, "build_judge_inputs", racing_build)
    with pytest.raises(VerbError) as exc:
        exp_judge.run_judge(
            conn,
            "exp-race",
            seed=1,
            cluster_home=cluster_home,
            git_source=str(bare),
        )
    assert exc.value.error == "git_error"
    # Active first judge's `judging` state must NOT be clobbered back to `running`!
    assert conn.execute(
        "SELECT state FROM experiments WHERE exp_id = 'exp-race'"
    ).fetchone()[0] == "judging"


def test_test_proof_ignores_internal_task_prs_when_main_pr_absent(
    conn, cluster_home, tmp_path
):
    bare, work, base_sha = _git_init_repo(tmp_path)
    pushed = _create_experiment(
        conn,
        cluster_home,
        exp_id="exp-proof",
        base_sha=base_sha,
        bare_origin=bare,
        arms_spec={"incomplete": {"model": "sonnet"}, "ready": {"model": "opus"}},
    )
    with db.write(conn):
        for arm in pushed["arms"]:
            head = _push_arm_branch(
                work,
                arm["cluster_id"],
                base_sha,
                {"app.py": f"def greet() -> str:\n    return '{arm['arm_name']}'\n"},
                commit_msg=f"work for {arm['arm_name']}",
            )
            if arm["arm_name"] == "incomplete":
                # Arm has NO final PR (main_pr IS NULL, state='failed') but HAS a green
                # internal task PR (task_id IS NOT NULL): must NOT report checks_passed=True!
                conn.execute(
                    "UPDATE orders SET state = 'failed', main_pr = NULL, main_pr_head = ?"
                    " WHERE order_id = ?",
                    (head, arm["order_id"]),
                )
                conn.execute(
                    "INSERT INTO prs (order_id, number, task_id, base, head_sha, ci_state,"
                    " test_state, state, url, created_at, updated_at)"
                    " VALUES (?, 10, 't-00000001', 'cluster/k', ?, 'green', 'green', 'merged',"
                    " 'https://github.com/acme/demo-repo/pull/10', 1, 1)",
                    (arm["order_id"], head),
                )
            else:
                conn.execute(
                    "UPDATE orders SET state = 'ready_for_main', main_pr = 20, main_pr_head = ?"
                    " WHERE order_id = ?",
                    (head, arm["order_id"]),
                )
                conn.execute(
                    "INSERT INTO prs (order_id, number, task_id, base, head_sha, ci_state,"
                    " test_state, state, url, created_at, updated_at)"
                    " VALUES (?, 20, NULL, 'main', ?, 'green', 'green', 'open',"
                    " 'https://github.com/acme/demo-repo/pull/20', 1, 1)",
                    (arm["order_id"], head),
                )

    _, label_map = exp_judge.build_label_map(["incomplete", "ready"], seed=4)
    inc_label = next(k for k, v in label_map.items() if v == "incomplete")
    ready_label = next(k for k, v in label_map.items() if v == "ready")

    jbundle = exp_judge.build_judge_inputs(
        conn, "exp-proof", "j-77889900", label_map, cluster_home=cluster_home, git_source=str(bare)
    )
    proof = json.loads((jbundle.inputs_dir / "test_proof.json").read_text(encoding="utf-8"))
    assert proof[inc_label]["ci_state"] is None
    assert proof[inc_label]["test_state"] is None
    assert proof[inc_label]["checks_passed"] is False
    assert proof[ready_label]["ci_state"] == "green"
    assert proof[ready_label]["test_state"] == "green"
    assert proof[ready_label]["checks_passed"] is True


def test_default_wait_waits_for_transcript_path_and_backfills_claude_transcript(
    conn, cluster_home, tmp_path
):
    jid = "j-99887766"
    sid = "s-judge099"
    tree = cluster_home / "experiments" / "exp-tr" / "judge" / jid / "tree"
    tree.mkdir(parents=True)
    _setup_running_judgement(
        conn, cluster_home, exp_id="exp-tr", jid=jid, sid=sid, jstate="completed"
    )
    with db.write(conn):
        conn.execute(
            "UPDATE sessions SET cwd = ?, claude_session_id = 'cl-tr-1', transcript_path = NULL,"
            " state = 'working' WHERE session_id = ?",
            (str(tree), sid),
        )

    # 1. `_default_wait` waits briefly when completed & transcript_path is NULL, then exits as
    # soon as PostToolUse populates `transcript_path`
    tpath = _transcript_jsonl(tmp_path / "late-hook.jsonl")
    ticks = [0.0]

    def clock() -> float:
        return ticks[0]

    def sleep(dt: float) -> None:
        ticks[0] += dt
        if ticks[0] >= 0.25:
            with db.write(conn):
                conn.execute(
                    "UPDATE sessions SET transcript_path = ? WHERE session_id = ?",
                    (str(tpath), sid),
                )

    outcome = exp_judge._default_wait(
        conn,
        judgement_id=jid,
        session_id=sid,
        timeout=60.0,
        poll=2.0,
        sleep=sleep,
        clock=clock,
    )
    assert outcome == "completed"
    assert 0 < ticks[0] < exp_judge.TRANSCRIPT_GRACE_S
    assert conn.execute(
        "SELECT transcript_path FROM sessions WHERE session_id = ?", (sid,)
    ).fetchone()[0] == str(tpath)

    # 2. Fallback `_backfill_claude_transcript_path` finds Claude's transcript under
    # CLAUDE_CONFIG_DIR/projects/<cwd-key>/<claude_session_id>.jsonl when hook never fired
    with db.write(conn):
        conn.execute("UPDATE sessions SET transcript_path = NULL WHERE session_id = ?", (sid,))
    cfg_dir = tmp_path / "claude-cfg"
    import re as _re

    cwd_key = _re.sub(r"[^A-Za-z0-9]", "-", str(tree))
    expected = _transcript_jsonl(cfg_dir / "projects" / cwd_key / "cl-tr-1.jsonl")
    exp_judge._backfill_claude_transcript_path(conn, sid, {"CLAUDE_CONFIG_DIR": str(cfg_dir)})
    assert conn.execute(
        "SELECT transcript_path FROM sessions WHERE session_id = ?", (sid,)
    ).fetchone()[0] == str(expected)
    recorded = sessions.record_usage(conn, sid, home=cluster_home)
    assert recorded is not None
    usage = json.loads(
        conn.execute("SELECT usage FROM sessions WHERE session_id = ?", (sid,)).fetchone()[0]
    )
    assert usage["input"] == 1000 and usage["output"] == 500


def test_run_judge_resolves_absolute_cluster_bin_via_exe(
    conn, cluster_home, tmp_path, monkeypatch
):
    bare, work, base_sha = _git_init_repo(tmp_path)
    pushed = _create_experiment(
        conn,
        cluster_home,
        exp_id="exp-bin",
        base_sha=base_sha,
        bare_origin=bare,
        arms_spec={"arm-a": {"model": "sonnet"}, "arm-b": {"model": "opus"}},
    )
    with db.write(conn):
        for idx, arm in enumerate(pushed["arms"]):
            head = _push_arm_branch(
                work,
                arm["cluster_id"],
                base_sha,
                {"app.py": f"def greet() -> str:\n    return 'b{idx}'\n"},
                commit_msg=f"arm {idx}",
            )
            conn.execute(
                "UPDATE orders SET state = 'ready_for_main', main_pr_head = ? WHERE order_id = ?",
                (head, arm["order_id"]),
            )

    # 1. With spawn_fn=None and no executable `cluster` on PATH, fails fast before DB/tree writes
    empty_bin = tmp_path / "empty-bin"
    empty_bin.mkdir()
    monkeypatch.setattr("sys.argv", ["pytest"])
    with pytest.raises(VerbError) as exc:
        exp_judge.run_judge(
            conn,
            "exp-bin",
            seed=1,
            cluster_home=cluster_home,
            git_source=str(bare),
            env={"PATH": str(empty_bin)},
        )
    assert exc.value.error == "cluster_bin_missing"
    assert conn.execute(
        "SELECT COUNT(*) FROM experiment_judgements WHERE exp_id = 'exp-bin'"
    ).fetchone()[0] == 0

    # 2. With an executable `cluster` in a venv bin dir on PATH, resolves to its absolute path
    venv_bin = tmp_path / "venv" / "bin"
    venv_bin.mkdir(parents=True)
    fake_cluster = venv_bin / "cluster"
    fake_cluster.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_cluster.chmod(0o755)
    seen_bin: list[str] = []

    def fake_spawn(conn_arg, **kw):
        seen_bin.append(kw["cluster_bin"])
        return kw["session_row"]

    def fake_wait(conn_arg, **kw):
        with db.write(conn_arg):
            exp_judge.submit_judgement(
                conn_arg,
                Caller("reviewer", kw["session_id"], "exp-bin", None, None, "u-bin"),
                kw["judgement_id"],
                _valid_payload(["A", "B"]),
                now=10.0,
            )
        return "completed"

    res = exp_judge.run_judge(
        conn,
        "exp-bin",
        seed=1,
        cluster_home=cluster_home,
        git_source=str(bare),
        env={"PATH": str(venv_bin)},
        spawn_fn=fake_spawn,
        wait_fn=fake_wait,
        stop_fn=lambda conn_arg, **kw: None,
    )
    assert res["ok"] is True
    assert seen_bin == [str(fake_cluster)]


def test_run_judge_finally_untrusts_restores_and_removes_tree_when_stopper_raises(
    conn, cluster_home, tmp_path, monkeypatch
):
    bare, work, base_sha = _git_init_repo(tmp_path)
    pushed = _create_experiment(
        conn,
        cluster_home,
        exp_id="exp-stop-err",
        base_sha=base_sha,
        bare_origin=bare,
        arms_spec={"arm-a": {"model": "sonnet"}, "arm-b": {"model": "opus"}},
    )
    with db.write(conn):
        for idx, arm in enumerate(pushed["arms"]):
            head = _push_arm_branch(
                work,
                arm["cluster_id"],
                base_sha,
                {"app.py": f"def greet() -> str:\n    return 's{idx}'\n"},
                commit_msg=f"arm {idx}",
            )
            conn.execute(
                "UPDATE orders SET state = 'ready_for_main', main_pr_head = ? WHERE order_id = ?",
                (head, arm["order_id"]),
            )

    seen_tree: list[Path] = []
    untrusted: list[list[Path]] = []

    from cluster.vendors import claude as claude_vendor

    monkeypatch.setattr(
        claude_vendor.VENDOR,
        "untrust",
        lambda conn_arg, oid, dirs=None, **kw: untrusted.append(list(dirs or [])) or [],
    )

    def fake_spawn(conn_arg, **kw):
        seen_tree.append(Path(kw["tree_dir"]))
        return kw["session_row"]

    def fake_wait(conn_arg, **kw):
        with db.write(conn_arg):
            exp_judge.submit_judgement(
                conn_arg,
                Caller("reviewer", kw["session_id"], "exp-stop-err", None, None, "u-stop"),
                kw["judgement_id"],
                _valid_payload(["A", "B"]),
                now=10.0,
            )
        return "completed"

    def broken_stop(conn_arg, **kw):
        raise OSError("stop process crashed")

    with pytest.raises(OSError, match="stop process crashed"):
        exp_judge.run_judge(
            conn,
            "exp-stop-err",
            seed=2,
            cluster_home=cluster_home,
            git_source=str(bare),
            spawn_fn=fake_spawn,
            wait_fn=fake_wait,
            stop_fn=broken_stop,
        )

    assert len(seen_tree) == 1 and not seen_tree[0].exists()
    assert untrusted == [[seen_tree[0]]]
    jrow = conn.execute(
        "SELECT session_id FROM experiment_judgements WHERE exp_id = 'exp-stop-err'"
    ).fetchone()
    assert conn.execute(
        "SELECT state FROM sessions WHERE session_id = ?", (jrow["session_id"],)
    ).fetchone()[0] == "ended"
    assert conn.execute(
        "SELECT state FROM experiments WHERE exp_id = 'exp-stop-err'"
    ).fetchone()[0] == "running"
