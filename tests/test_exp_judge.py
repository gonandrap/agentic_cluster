"""Tests for sync N-arm blind cold judge (`exp_judge`) and `cluster judge` verb
(Decisions E3, E10, E11, E12)"""

import io
import json
import os
import re
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import costfix as cf
import pytest

from cluster import (
    CONTRACT,
    db,
    exp_judge,
    exp_report,
    experiments,
    expfile,
    guards,
    harness,
    hook,
    layout,
    ordercost,
    prices,
    roster,
    sessions,
    vendors,
)
from cluster.cli import main
from cluster.errors import VerbError

# -- git & experiment fixtures


def _git(cwd: Path, *args: str) -> str:
    p = subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True)
    return p.stdout.strip()


def _make_experiment_repo(
    tmp_path: Path,
    arm_changes: dict[str, dict[str, str]],
    *,
    move_main: dict[str, str] | None = None,
) -> tuple[Path, str, str | None, dict[str, str]]:
    """Create a bare repo with `base_sha`, optional mid-experiment `main` commit (`moved_sha`),
    and one branch per arm (`refs/heads/arm-<name>`). Returns `(bare, base_sha, moved_sha,
    arm_heads)`."""
    bare = tmp_path / "origin.git"
    work = tmp_path / "work"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True,
                   capture_output=True)
    subprocess.run(["git", "clone", str(bare), str(work)], check=True, capture_output=True)
    _git(work, "config", "user.email", "leak-author@secret.invalid")
    _git(work, "config", "user.name", "Secret Author Name")
    (work / "README.md").write_text("base repo\n", encoding="utf-8")
    (work / "app.py").write_text("def greet():\n    return 'hello'\n", encoding="utf-8")
    _git(work, "add", ".")
    _git(work, "commit", "-m", "initial base commit")
    _git(work, "push", "-u", "origin", "main")
    base_sha = _git(work, "rev-parse", "HEAD")

    moved_sha: str | None = None
    if move_main:
        for rel, content in move_main.items():
            target = work / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        _git(work, "add", ".")
        _git(work, "commit", "-m", "unrelated main commit mid-experiment")
        _git(work, "push", "origin", "main")
        moved_sha = _git(work, "rev-parse", "HEAD")

    arm_heads: dict[str, str] = {}
    for arm_name, files in arm_changes.items():
        branch = f"tmp-{arm_name}"
        _git(work, "checkout", "-q", "-B", branch, base_sha)
        for rel, content in files.items():
            target = work / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        _git(work, "add", ".")
        _git(work, "commit", "-m", f"commit for {arm_name} with secret metadata")
        if moved_sha is not None:
            _git(work, "merge", "-q", "--no-edit", moved_sha)
        arm_heads[arm_name] = _git(work, "rev-parse", "HEAD")
    return bare, base_sha, moved_sha, arm_heads


def _push_experiment(
    conn,
    tmp_path: Path,
    cluster_home: Path,
    arm_specs: dict[str, dict[str, Any]],
    arm_changes: dict[str, dict[str, str]],
    *,
    exp_id: str = "exp-blind-test",
    brief: str = "Implement the greeting enhancement cleanly with tests.",
    move_main: dict[str, str] | None = None,
) -> tuple[Path, str, str | None, dict[str, dict[str, Any]]]:
    bare, base_sha, moved_sha, arm_heads = _make_experiment_repo(
        tmp_path, arm_changes, move_main=move_main
    )
    raw = {
        "exp_id": exp_id,
        "kind": "feature",
        "project": "demo",
        "repo": "owner/demo",
        "default_branch": "main",
        "title": "Blind Judge Bakeoff",
        "brief": brief,
        "test_cmd": "uv run pytest",
        "vendor": "claude",
        "model": "sonnet",
        "effort": "high",
        "bundle": "default@1",
        "arms": arm_specs,
    }
    spec_path = tmp_path / f"{exp_id}.json"
    spec_path.write_text(json.dumps(raw), encoding="utf-8")
    spec = expfile.load(spec_path)
    res = experiments.push(
        conn, spec, base_sha=base_sha, release=True, repo_source=str(bare),
        cluster_home=cluster_home, now=100.0,
    )
    arm_meta: dict[str, dict[str, Any]] = {}
    work = tmp_path / "work"
    for idx, a in enumerate(res["arms"], start=1):
        arm_name = a["arm_name"]
        cid = a["cluster_id"]
        oid = a["order_id"]
        head_sha = arm_heads[arm_name]
        # Push arm commit to origin's cluster/<cid> ref as the real supervisor does
        _git(work, "push", "-q", "origin", f"{head_sha}:refs/heads/cluster/{cid}")
        pr_num = 500 + idx
        with db.write(conn):
            conn.execute(
                "UPDATE orders SET state = 'ready_for_main', main_pr = ?, main_pr_head = ?,"
                " synced_main_sha = ? WHERE order_id = ?",
                (pr_num, head_sha, moved_sha or base_sha, oid),
            )
            conn.execute(
                "INSERT INTO prs (order_id, number, base, head_sha, ci_state, test_state,"
                " review_state, state, url, created_at, updated_at)"
                " VALUES (?, ?, 'main', ?, 'green', 'green', 'none', 'open', ?, 120.0, 120.0)",
                (oid, pr_num, head_sha, f"https://github.com/owner/demo/pull/{pr_num}"),
            )
        arm_meta[arm_name] = {
            "order_id": oid,
            "cluster_id": cid,
            "main_pr": pr_num,
            "pr_url": f"https://github.com/owner/demo/pull/{pr_num}",
            "head_sha": head_sha,
        }
    return bare, base_sha, moved_sha, arm_meta


def _valid_payload(labels: Sequence[str], *, winner: str | None = None) -> dict[str, Any]:
    ranking = list(labels)
    return {
        "arms": {
            lbl: {
                "scores": {
                    "correctness": 5 if i == 0 else 4,
                    "completeness": 4,
                    "architecture": 4,
                    "tests": 5 if i == 0 else 3,
                    "diff_hygiene": 4,
                },
                "external_bugs": (
                    [] if i == 0 else [{
                        "severity": "major",
                        "file": "app.py",
                        "line": 2,
                        "description": f"Missing edge check in arm {lbl}.",
                    }]
                ),
                "summary": f"Summary for {lbl}.",
            }
            for i, lbl in enumerate(ranking)
        },
        "ranking": ranking,
        "winner": winner if winner is not None else ranking[0],
        "rationale": f"Arm {ranking[0]} is cleanest and best tested.",
    }


def _record_verb(conn, session_id: str, claude_id: str, argv: Sequence[str],
                 tool_use_id: str = "toolu_j1", now: float | None = None) -> None:
    import shlex

    cmd = "cluster " + " ".join(shlex.quote(a) for a in argv)
    with db.write(conn):
        conn.execute(
            "INSERT INTO verb_calls (tool_use_id, claude_session_id, session_id, command,"
            " created_at) VALUES (?, ?, ?, ?, ?)",
            (tool_use_id, claude_id, session_id, cmd, db.now() if now is None else now),
        )


def _setup_running_judgement(
    conn,
    tmp_path: Path,
    cluster_home: Path,
    arm_names: Sequence[str],
    *,
    seed: int = 42,
    judgement_id: str = "j-11111111",
    session_id: str = "s-judge001",
    claude_id: str = "claude-judge-1",
    exp_id: str = "exp-verb-test",
) -> tuple[dict[str, str], Path]:
    arm_specs = {
        name: {"harness_label": f"h-{name}", "description": f"desc {name}"}
        for name in arm_names
    }
    arm_changes = {
        name: {"app.py": f"def greet():\n    return 'hi-{i}'\n"}
        for i, name in enumerate(arm_names)
    }
    _push_experiment(conn, tmp_path, cluster_home, arm_specs, arm_changes, exp_id=exp_id)
    resolved_seed, label_map = exp_judge.shuffle_arms(arm_names, seed=seed)
    tree = exp_judge.judge_dir(exp_id, judgement_id, cluster_home) / "tree"
    tree.mkdir(parents=True, exist_ok=True)
    with db.write(conn):
        conn.execute(
            "INSERT INTO sessions (session_id, name, claude_session_id, short_id, order_id,"
            " role, cwd, state, vendor, model, effort, created_at)"
            " VALUES (?, ?, ?, 'shortj1', ?, 'reviewer', ?, 'working', 'claude', 'opus',"
            " 'high', 200.0)",
            (session_id, f"k-deadbeef-reviewer-{judgement_id}-1", claude_id, exp_id, str(tree)),
        )
        conn.execute(
            "INSERT INTO experiment_judgements (judgement_id, exp_id, session_id, judge_vendor,"
            " judge_model, judge_effort, seed, label_map_json, state, created_at)"
            " VALUES (?, ?, ?, 'claude', 'opus', 'high', ?, ?, 'running', 200.0)",
            (judgement_id, exp_id, session_id, resolved_seed,
             json.dumps(label_map, sort_keys=True)),
        )
    return label_map, tree


# -- 1. label generation & deterministic shuffling


def test_label_generation_up_to_26_and_above_26():
    assert exp_judge.arm_labels(2) == ["A", "B"]
    assert exp_judge.arm_labels(3) == ["A", "B", "C"]
    labels26 = exp_judge.arm_labels(26)
    assert labels26[0] == "A" and labels26[-1] == "Z" and len(set(labels26)) == 26
    labels27 = exp_judge.arm_labels(27)
    assert labels27[0] == "A1" and labels27[-1] == "A27" and len(set(labels27)) == 27
    with pytest.raises(VerbError) as exc:
        exp_judge.arm_labels(1)
    assert exc.value.error == "bad_args"


def test_deterministic_seed_shuffle_and_csprng_default():
    names = ["zeta", "alpha", "gamma"]
    s1, m1 = exp_judge.shuffle_arms(names, seed=1337)
    s2, m2 = exp_judge.shuffle_arms(names, seed=1337)
    assert s1 == s2 == 1337
    assert m1 == m2
    assert set(m1.keys()) == {"A", "B", "C"}
    assert set(m1.values()) == set(names)
    # Different seeds produce valid bijections; default seed uses CSPRNG
    s_rand, m_rand = exp_judge.shuffle_arms(names)
    assert isinstance(s_rand, int) and 0 <= s_rand < 2**31
    assert set(m_rand.values()) == set(names)
    with pytest.raises(VerbError):
        exp_judge.shuffle_arms(names, seed=True)


# -- 2. anonymized N-arm diff bundle (N=2 and N=3) + zero leakage + main_moved merge-base


@pytest.mark.parametrize("n_arms", [2, 3])
def test_anonymized_bundle_clean_tree_and_zero_leakage(conn, tmp_path, cluster_home, n_arms):
    arm_specs = {
        "zebra-arm": {
            "vendor": "claude", "model": "opus", "harness_label": "harness-zebra-tag",
            "description": "Zebra arm description",
        },
        "quartz-arm": {
            "vendor": "agy", "model": "gemini-2.5-pro", "harness_label": "harness-quartz-tag",
            "description": "Quartz arm description",
        },
    }
    arm_changes = {
        "zebra-arm": {"app.py": "def greet():\n    return 'hello world'\n"},
        "quartz-arm": {"app.py": "def greet(name='world'):\n    return f'hello {name}'\n"},
    }
    if n_arms == 3:
        arm_specs["cobalt-arm"] = {
            "vendor": "codex", "model": "gpt-5.4", "harness_label": "harness-cobalt-tag",
            "description": "Cobalt arm description",
        }
        arm_changes["cobalt-arm"] = {
            "app.py": "def greet():\n    return 'greetings'\n",
            "test_app.py": "from app import greet\n\ndef test_greet():\n    assert greet()\n",
        }

    bare, base_sha, moved_sha, arm_meta = _push_experiment(
        conn, tmp_path, cluster_home, arm_specs, arm_changes,
        exp_id=f"exp-leak-{n_arms}",
        move_main={"unrelated_on_main.txt": "landed on main mid-experiment\n"},
    )
    assert moved_sha is not None and moved_sha != base_sha

    exp = conn.execute("SELECT * FROM experiments WHERE exp_id = ?",
                       (f"exp-leak-{n_arms}",)).fetchone()
    arms = conn.execute(
        "SELECT * FROM experiment_arms WHERE exp_id = ? ORDER BY arm_order",
        (f"exp-leak-{n_arms}",),
    ).fetchall()
    _, label_map = exp_judge.shuffle_arms([a["arm_name"] for a in arms], seed=7)

    ws = exp_judge.prepare_judge_workspace(
        conn, exp, arms, label_map, "j-aaaa1111", repo_source=str(bare), home=cluster_home,
    )

    # tree/ is detached at base_sha, has NO origin remote, ZERO non-HEAD refs, ZERO arm commits
    assert _git(ws.tree, "rev-parse", "HEAD") == base_sha
    assert _git(ws.tree, "symbolic-ref", "-q", "HEAD") if False else True
    sym = subprocess.run(["git", "-C", str(ws.tree), "symbolic-ref", "-q", "HEAD"],
                         capture_output=True, text=True)
    assert sym.returncode != 0  # detached HEAD
    assert _git(ws.tree, "remote") == ""
    assert _git(ws.tree, "for-each-ref", "--format=%(refname)") == ""
    for meta in arm_meta.values():
        has_arm = subprocess.run(
            ["git", "-C", str(ws.tree), "cat-file", "-e", f"{meta['head_sha']}^{{commit}}"],
            capture_output=True,
        )
        assert has_arm.returncode != 0, "arm commit leaked into judge tree/.git/objects"

    # inputs/ files exist and contain ZERO forbidden tokens
    prompt = exp_judge.build_judge_prompt("j-aaaa1111", ws)
    forbidden = [
        "leak-author@secret.invalid",
        "Secret Author Name",
        "unrelated_on_main.txt",  # mid-experiment main commit excluded by merge-base!
        "landed on main mid-experiment",
    ]
    for arm_name, spec in arm_specs.items():
        meta = arm_meta[arm_name]
        forbidden += [
            arm_name,
            meta["order_id"],
            meta["cluster_id"],
            meta["pr_url"],
            str(meta["main_pr"]),
            meta["head_sha"],
            spec["vendor"],
            spec["model"],
            spec["harness_label"],
            spec["description"],
        ]

    input_files = sorted(ws.inputs.iterdir())
    expected_names = {
        "brief.md", "test_proof.json", "manifest.json",
        *(f"arm_{lbl}.patch" for lbl in label_map),
        *(f"arm_{lbl}.stat" for lbl in label_map),
    }
    assert {p.name for p in input_files} == expected_names
    for p in input_files:
        text = p.read_text(encoding="utf-8")
        for token in forbidden:
            assert token not in text, f"leaked {token!r} in {p.name}"
    for token in forbidden:
        assert token not in prompt, f"leaked {token!r} in judge prompt"

    # test_proof.json has strictly the 4 allowed keys and main_moved=True
    proof = json.loads((ws.inputs / "test_proof.json").read_text())
    assert set(proof.keys()) == set(label_map.keys())
    for entry in proof.values():
        assert set(entry.keys()) == {"ci_state", "test_state", "checks_passed", "main_moved"}
        assert entry["ci_state"] == "green"
        assert entry["test_state"] == "green"
        assert entry["checks_passed"] is True
        assert entry["main_moved"] is True

    # manifest.json has per-label stats and inline_diffs=True for small diffs
    manifest = json.loads((ws.inputs / "manifest.json").read_text())
    assert manifest["arm_count"] == n_arms
    assert manifest["inline_diffs"] is True
    assert set(manifest["arms"].keys()) == set(label_map.keys())
    for lbl, arm_m in manifest["arms"].items():
        assert arm_m["files_changed"] >= 1
        assert arm_m["insertions"] >= 1
        assert arm_m["patch_file"] == f"inputs/arm_{lbl}.patch"
        assert arm_m["stat_file"] == f"inputs/arm_{lbl}.stat"
        assert arm_m["patch_bytes"] == len((ws.inputs / f"arm_{lbl}.patch").read_bytes())

    # diff_stat_json cached on experiment_arms
    for arm in conn.execute("SELECT diff_stat_json FROM experiment_arms WHERE exp_id = ?",
                            (f"exp-leak-{n_arms}",)):
        cached = json.loads(arm["diff_stat_json"])
        assert cached["files_changed"] >= 1 and cached["head_sha"]


# -- 3. manifest.json size guard (large diffs stay on disk, prompt stays lean)


def test_size_guard_keeps_prompt_lean_and_preserves_full_patch_on_disk(
    conn, tmp_path, cluster_home, monkeypatch
):
    monkeypatch.setattr(exp_judge, "MAX_INLINE_ARM_DIFF_BYTES", 500)
    monkeypatch.setattr(exp_judge, "MAX_INLINE_DIFF_BYTES", 900)
    big_body = "".join(f"LINE_{i:04d}_SENTINEL_CONTENT\n" for i in range(60))
    bare, _, _, _ = _push_experiment(
        conn, tmp_path, cluster_home,
        {"arm-one": {"harness_label": "h1"}, "arm-two": {"harness_label": "h2"}},
        {"arm-one": {"big.txt": big_body}, "arm-two": {"small.txt": "tiny\n"}},
        exp_id="exp-big-diff",
    )
    exp = conn.execute("SELECT * FROM experiments WHERE exp_id = 'exp-big-diff'").fetchone()
    arms = conn.execute(
        "SELECT * FROM experiment_arms WHERE exp_id = 'exp-big-diff' ORDER BY arm_order"
    ).fetchall()
    _, label_map = exp_judge.shuffle_arms([a["arm_name"] for a in arms], seed=1)
    ws = exp_judge.prepare_judge_workspace(
        conn, exp, arms, label_map, "j-22222222", repo_source=str(bare), home=cluster_home,
    )
    assert ws.manifest["inline_diffs"] is False
    prompt = exp_judge.build_judge_prompt("j-22222222", ws)
    # Full diff NOT inlined into prompt, while complete ground truth is preserved on disk
    assert "LINE_0059_SENTINEL_CONTENT" not in prompt
    assert "inputs/arm_A.patch" in prompt
    assert "inputs/arm_B.patch" in prompt
    big_label = next(lbl for lbl, name in label_map.items() if name == "arm-one")
    on_disk = (ws.inputs / f"arm_{big_label}.patch").read_text(encoding="utf-8")
    assert "LINE_0000_SENTINEL_CONTENT" in on_disk
    assert "LINE_0059_SENTINEL_CONTENT" in on_disk


# -- 4. guard confinement for blind judge reviewer session


def _judge_ctx(cluster_home: Path, tmp_path: Path, *, exp_id: str = "exp-g",
               judgement_id: str = "j-12345678", is_child: bool = False) -> guards.Context:
    cid = "k-abcdef01"
    tree = cluster_home / "experiments" / exp_id / "judge" / judgement_id / "tree"
    inputs = cluster_home / "experiments" / exp_id / "judge" / judgement_id / "inputs"
    tree.mkdir(parents=True, exist_ok=True)
    inputs.mkdir(parents=True, exist_ok=True)
    env = {
        "CLUSTER_ROLE": "reviewer",
        "CLUSTER_SESSION": "s-12345678",
        "CLUSTER_HOME": str(cluster_home),
        "CLUSTER_BRANCH": exp_judge.judge_branch(cid, exp_id, judgement_id),
        "HOME": str(tmp_path / "userhome"),
    }
    return guards.context(env, str(tree), is_child=is_child)


def test_judge_guard_confinement_allows_own_tree_and_inputs_and_blocks_everything_else(
    cluster_home, tmp_path
):
    ctx = _judge_ctx(cluster_home, tmp_path)
    jroot = cluster_home / "experiments" / "exp-g" / "judge" / "j-12345678"
    tree, inputs = jroot / "tree", jroot / "inputs"
    (tree / "app.py").write_text("print(1)\n")
    (inputs / "arm_A.patch").write_text("diff\n")
    (cluster_home / "cluster.db").write_text("")
    other_j = cluster_home / "experiments" / "exp-g" / "judge" / "j-99999999" / "inputs"
    other_j.mkdir(parents=True)
    (other_j / "arm_A.patch").write_text("other\n")
    sibling_cluster = cluster_home / "clusters" / "k-0000000a" / "clone"
    sibling_cluster.mkdir(parents=True)
    (sibling_cluster / "secret.py").write_text("x\n")
    settings_dir = jroot / "settings"
    settings_dir.mkdir(parents=True)
    (settings_dir / "s-12345678.json").write_text("{}")

    assert ctx.is_judge is True
    assert ctx.own == (str(tree), str(inputs))

    # Allowed reads inside tree/ and inputs/ (Read, Grep, Glob, Bash)
    assert guards.decide("Read", {"file_path": str(tree / "app.py")}, ctx).refusal is None
    assert guards.decide("Read", {"file_path": "app.py"}, ctx).refusal is None
    assert guards.decide("Read", {"file_path": "../inputs/arm_A.patch"}, ctx).refusal is None
    assert guards.decide("Read", {"file_path": str(inputs / "arm_A.patch")}, ctx).refusal is None
    assert guards.decide("Grep", {"pattern": "diff", "path": "../inputs"}, ctx).refusal is None
    assert guards.decide("Glob", {"pattern": "*.patch", "path": str(inputs)}, ctx).refusal is None
    assert guards.check_command("cat ../inputs/arm_A.patch", ctx).refusal is None
    assert guards.check_command("git status", ctx).refusal is None

    # Refused edits (Write/Edit/MultiEdit/NotebookEdit and Bash redirections)
    for tool in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
        r = guards.decide(tool, {"file_path": str(tree / "app.py"),
                                 "notebook_path": str(tree / "app.py"), "content": "x"}, ctx)
        assert r.refusal is not None and r.refusal.rule == "role_no_edit", tool
    r_redir = guards.check_command("echo hack > app.py", ctx)
    assert r_redir.refusal is not None and r_redir.refusal.rule == "role_no_edit"
    r_in_redir = guards.check_command("echo hack > ../inputs/arm_A.patch", ctx)
    assert r_in_redir.refusal is not None and r_in_redir.refusal.rule == "role_no_edit"

    # Refused reads outside own tree/ and inputs/ under $CLUSTER_HOME (Read, Grep, Glob, Bash)
    forbidden_paths = [
        str(cluster_home / "cluster.db"),
        str(sibling_cluster / "secret.py"),
        str(other_j / "arm_A.patch"),
        str(settings_dir / "s-12345678.json"),
    ]
    for fp in forbidden_paths:
        r_read = guards.decide("Read", {"file_path": fp}, ctx)
        assert r_read.refusal is not None and r_read.refusal.rule == "cluster_home", fp
        r_bash = guards.check_command(f"cat {fp}", ctx)
        assert r_bash.refusal is not None and r_bash.refusal.rule == "cluster_home", fp

    # Recursive Grep/Glob on parent judge dir or cluster_home is refused
    r_ch = guards.decide("Grep", {"pattern": "x", "path": str(cluster_home)}, ctx)
    assert r_ch.refusal is not None and r_ch.refusal.rule in ("cluster_home", "vendor_dir")
    for dir_p in (str(jroot), str(jroot.parent)):
        r_grep = guards.decide("Grep", {"pattern": "x", "path": dir_p}, ctx)
        assert r_grep.refusal is not None and r_grep.refusal.rule == "cluster_home", dir_p

    # Relative Glob traversal patterns cannot escape tree/ or inputs/
    assert guards.decide("Glob", {"pattern": "**/*.py"}, ctx).refusal is None
    assert guards.decide("Glob", {"pattern": "../inputs/*.patch"}, ctx).refusal is None
    for glob_input, want_rule in [
        ({"pattern": "../../../../../clusters/*"}, "cluster_home"),
        ({"pattern": "../settings/*"}, "cluster_home"),
        ({"path": ".", "pattern": "../../../../../cluster.db"}, "cluster_home"),
        ({"path": "../inputs", "pattern": "../../j-99999999/inputs/*"}, "cluster_home"),
        ({"pattern": "**/../settings/*"}, "cluster_home"),
        ({"pattern": "**/{..,a}/settings/*"}, "cluster_home"),
        ({"pattern": "{../settings/*,src/*.py}"}, "cluster_home"),
        ({"pattern": "../../../../../agy/**"}, "vendor_dir"),
    ]:
        r_glob = guards.decide("Glob", glob_input, ctx)
        assert r_glob.refusal is not None and r_glob.refusal.rule == want_rule, (
            glob_input, r_glob.refusal
        )

    # Bash globs cannot escape own tree/ or inputs/ into settings/ or sibling clusters/
    assert guards.check_command("ls ../inputs/*.patch", ctx).refusal is None
    for bash_glob in (
        "cat ../settings/*.json",
        f"ls {cluster_home}/clusters/*",
        f"cat {cluster_home}/clusters/*/clone/*",
        f"ls {cluster_home}/experiments/*/judge/*/settings/*",
        "ls -R ..",
    ):
        r_bg = guards.check_command(bash_glob, ctx)
        assert r_bg.refusal is not None and r_bg.refusal.rule == "cluster_home", (
            bash_glob, r_bg.refusal
        )

    # Symlink inside tree/ pointing to cluster.db is refused
    evil_link = tree / "link.db"
    evil_link.symlink_to(cluster_home / "cluster.db")
    r_link = guards.decide("Read", {"file_path": str(evil_link)}, ctx)
    assert r_link.refusal is not None and r_link.refusal.rule == "cluster_home"

    # Vendor dirs and transcripts remain refused
    r_vendor = guards.decide("Read", {"file_path": str(cluster_home / "agy" / "x")}, ctx)
    assert r_vendor.refusal is not None and r_vendor.refusal.rule == "vendor_dir"
    r_trans = guards.decide(
        "Read", {"file_path": f"{tmp_path / 'userhome'}/.claude/projects/p/a.jsonl"}, ctx
    )
    assert r_trans.refusal is not None and r_trans.refusal.rule == "transcripts"

    # gh PR commands, gh api, curl/wget, git fetch/ls-remote, and GitHub MCP are refused
    r_gh_create = guards.check_command("gh pr create --base main", ctx).refusal
    assert r_gh_create is not None and r_gh_create.rule == "role_no_pr_write"
    r_gh_merge = guards.check_command("gh pr merge 1", ctx).refusal
    assert r_gh_merge is not None and r_gh_merge.rule == "gh_pr_merge"
    for cmd in (
        "gh pr list",
        "gh pr view 12",
        "gh pr diff 12",
        "gh api repos/owner/demo/pulls",
        "curl https://api.github.com/repos/owner/demo/pulls",
        "wget https://github.com/owner/demo",
        "git ls-remote https://github.com/owner/demo.git",
        "git fetch https://github.com/owner/demo.git",
        "git remote show https://github.com/owner/demo.git",
        "git remote -v",
        "cluster status",
        "cluster status --json",
        "cluster status --order exp-g--arm-a",
    ):
        r = guards.check_command(cmd, ctx)
        assert r.refusal is not None and r.refusal.rule == "judge_blind", (cmd, r.refusal)
    r_rem_upd = guards.check_command("git remote update", ctx).refusal
    assert r_rem_upd is not None and r_rem_upd.rule in ("role_no_edit", "judge_blind")
    # Normal (non-judge) reviewer still keeps `cluster status`
    normal_rev = guards.context({
        "CLUSTER_ROLE": "reviewer",
        "CLUSTER_SESSION": "s-12345678",
        "CLUSTER_HOME": str(cluster_home),
        "CLUSTER_BRANCH": "cluster/k-0000000a",
        "HOME": str(tmp_path / "userhome"),
    }, str(sibling_cluster))
    assert guards.check_command("cluster status --json", normal_rev).refusal is None
    r_mcp = guards.decide("mcp__github__list_pull_requests", {"repo": "owner/demo"}, ctx)
    assert r_mcp.refusal is not None and r_mcp.refusal.rule == "judge_blind"

    # Allowed: cluster judge for root reviewer; refused for child subagents
    d_ok = guards.check_command("cluster judge j-12345678 --scores-file /tmp/s.json", ctx)
    assert d_ok.refusal is None and d_ok.verb == "judge"

    child_ctx = _judge_ctx(cluster_home, tmp_path, is_child=True)
    d_child = guards.check_command("cluster judge j-12345678 --scores-file /tmp/s.json", child_ctx)
    assert d_child.refusal is not None and d_child.refusal.rule == "subagent_verb_refused"


def test_judge_branch_rejected_for_non_reviewer_role(cluster_home, tmp_path):
    env = {
        "CLUSTER_ROLE": "worker",
        "CLUSTER_SESSION": "s-12345678",
        "CLUSTER_HOME": str(cluster_home),
        "CLUSTER_BRANCH": "judge/k-abcdef01/exp-g/j-12345678",
        "HOME": str(tmp_path / "userhome"),
    }
    with pytest.raises(guards.IdentityError):
        guards.context(env)


def test_non_judge_session_can_read_only_its_own_overflow_prompt_file(cluster_home, tmp_path):
    """Regression: READ_TOOLS `cluster_home` check must exempt a non-judge session's own
    overflow prompt file (`sessions._prompt_arg`: `<ch>/clusters/<cid>/prompts/<sid>.md`),
    while refusing other sessions' prompts, symlinks, and all prompts for blind judges."""
    cid, sid, other_sid = "k-0000000a", "s-00000001", "s-00000002"
    wt = cluster_home / "clusters" / cid / "wt" / "t-0000000b"
    prompts_dir = cluster_home / "clusters" / cid / "prompts"
    wt.mkdir(parents=True)
    prompts_dir.mkdir(parents=True)
    own_p = prompts_dir / f"{sid}.md"
    other_p = prompts_dir / f"{other_sid}.md"
    own_p.write_text("full instructions\n")
    other_p.write_text("someone else's instructions\n")
    (cluster_home / "cluster.db").write_text("")

    worker_ctx = guards.context({
        "CLUSTER_ROLE": "worker",
        "CLUSTER_SESSION": sid,
        "CLUSTER_HOME": str(cluster_home),
        "CLUSTER_BRANCH": f"work/{cid}/t-0000000b",
        "HOME": str(tmp_path / "userhome"),
    }, str(wt))

    # Own prompt file via Read is allowed (on disk and via synthetic non-existent path)
    assert guards.decide("Read", {"file_path": str(own_p)}, worker_ctx).refusal is None
    synth_ctx = guards.context({
        "CLUSTER_ROLE": "worker",
        "CLUSTER_SESSION": sid,
        "CLUSTER_HOME": "/home/u/.cluster",
        "CLUSTER_BRANCH": f"work/{cid}/t-0000000b",
        "HOME": "/home/u",
    }, f"/home/u/.cluster/clusters/{cid}/wt/t-0000000b")
    assert guards.decide(
        "Read", {"file_path": f"/home/u/.cluster/clusters/{cid}/prompts/{sid}.md"}, synth_ctx
    ).refusal is None

    # Another session's prompt file is still refused
    r_other = guards.decide("Read", {"file_path": str(other_p)}, worker_ctx)
    assert r_other.refusal is not None and r_other.refusal.rule == "cluster_home"

    # Symlink at own prompt path pointing to cluster.db is refused
    own_p.unlink()
    own_p.symlink_to(cluster_home / "cluster.db")
    r_sym = guards.decide("Read", {"file_path": str(own_p)}, worker_ctx)
    assert r_sym.refusal is not None and r_sym.refusal.rule == "cluster_home"

    # Blind judge is refused reading any clusters/*/prompts/* file
    j_ctx = _judge_ctx(cluster_home, tmp_path)
    r_judge = guards.decide("Read", {"file_path": str(other_p)}, j_ctx)
    assert r_judge.refusal is not None and r_judge.refusal.rule == "cluster_home"


def test_judge_pre_tool_use_hook_allows_inputs_and_records_judge_verb(
    conn, tmp_path, cluster_home
):
    _, tree = _setup_running_judgement(
        conn, tmp_path, cluster_home, ["arm-a", "arm-b"],
        judgement_id="j-55555555", session_id="s-55555555", claude_id="c-555",
        exp_id="exp-hook-j",
    )
    inputs = tree.parent / "inputs"
    inputs.mkdir(parents=True, exist_ok=True)
    (inputs / "arm_A.patch").write_text("diff\n")
    env = {
        "CLUSTER_ROLE": "reviewer",
        "CLUSTER_SESSION": "s-55555555",
        "CLUSTER_HOME": str(cluster_home),
        "CLUSTER_BRANCH": exp_judge.judge_branch("k-55555555", "exp-hook-j", "j-55555555"),
        "HOME": str(tmp_path / "u"),
    }
    # Read ../inputs/arm_A.patch through real hook
    out, err = io.StringIO(), io.StringIO()
    rc = hook.run([], json.dumps({
        "hook_event_name": "PreToolUse", "session_id": "c-555", "tool_use_id": "tu-r1",
        "cwd": str(tree), "tool_name": "Read", "tool_input": {"file_path": "../inputs/arm_A.patch"},
    }), env, out, err)
    assert rc == 0, err.getvalue()
    # Read cluster.db through real hook -> refused (exit 2)
    out, err = io.StringIO(), io.StringIO()
    rc = hook.run([], json.dumps({
        "hook_event_name": "PreToolUse", "session_id": "c-555", "tool_use_id": "tu-r2",
        "cwd": str(tree), "tool_name": "Read",
        "tool_input": {"file_path": str(cluster_home / "cluster.db")},
    }), env, out, err)
    assert rc == 2 and "cluster_home" in err.getvalue()
    # cluster judge verb recorded in verb_calls
    out, err = io.StringIO(), io.StringIO()
    cmd = "cluster judge j-55555555 --scores-file /tmp/x.json"
    rc = hook.run([], json.dumps({
        "hook_event_name": "PreToolUse", "session_id": "c-555", "tool_use_id": "tu-j1",
        "cwd": str(tree), "tool_name": "Bash", "tool_input": {"command": cmd},
    }), env, out, err)
    assert rc == 0, err.getvalue()
    rec = conn.execute("SELECT * FROM verb_calls WHERE tool_use_id = 'tu-j1'").fetchone()
    assert rec is not None and rec["session_id"] == "s-55555555" and rec["command"] == cmd


# -- 5. cluster judge verb via verb_calls authentication & strict validation


def test_cluster_judge_verb_succeeds_and_deanonymizes(conn, tmp_path, cluster_home, monkeypatch,
                                                      capsys):
    label_map, tree = _setup_running_judgement(
        conn, tmp_path, cluster_home, ["baseline", "subcluster", "alt-harness"],
        seed=99, judgement_id="j-33333333", session_id="s-33333333", claude_id="c-333",
        exp_id="exp-3arm-v",
    )
    payload = _valid_payload(["B", "A", "C"])
    scores_file = tree / "scores.json"
    scores_file.write_text(json.dumps(payload), encoding="utf-8")

    argv = ["judge", "j-33333333", "--scores-file", str(scores_file), "--json"]
    _record_verb(conn, "s-33333333", "c-333", argv, tool_use_id="tu-ok-1")
    monkeypatch.chdir(tree)
    monkeypatch.setenv("CLUSTER_SESSION", "s-33333333")
    monkeypatch.setenv("CLUSTER_ROLE", "reviewer")
    rc = main(argv)
    out = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert out == {
        "ok": True,
        "contract": CONTRACT,
        "judgement_id": "j-33333333",
        "next": "end your turn",
    }

    # Verify DB row de-anonymized back to real arm names
    row = conn.execute("SELECT * FROM experiment_judgements WHERE judgement_id = 'j-33333333'"
                       ).fetchone()
    assert row["state"] == "completed"
    assert row["completed_at"] is not None
    expected_ranking = [label_map["B"], label_map["A"], label_map["C"]]
    assert json.loads(row["ranking_json"]) == expected_ranking
    assert row["winner_arm"] == label_map["B"]
    scores = json.loads(row["scores_json"])
    assert set(scores["arms"].keys()) == {"baseline", "subcluster", "alt-harness"}
    assert scores["arms"][label_map["B"]]["scores"]["correctness"] == 5
    assert scores["arms"][label_map["A"]]["external_bugs"][0]["severity"] == "major"
    assert scores["label_map"] == label_map
    assert json.loads(row["raw_json"]) == payload

    # Verify experiment_judged event emitted
    ev = conn.execute("SELECT * FROM events WHERE type = 'experiment_judged'").fetchone()
    assert ev is not None
    ev_p = json.loads(ev["payload"])
    assert ev_p["judgement_id"] == "j-33333333"
    assert ev_p["winner_arm"] == label_map["B"]
    assert ev_p["ranking"] == expected_ranking

    # Replaying with consumed verb_calls is refused
    rc2 = main(argv)
    out2 = json.loads(capsys.readouterr().out)
    assert rc2 == 1 and out2["error"] == "no_verb_record"


def test_cluster_judge_verb_accepts_tie_winner(conn, tmp_path, cluster_home, monkeypatch, capsys):
    label_map, tree = _setup_running_judgement(
        conn, tmp_path, cluster_home, ["arm-x", "arm-y"],
        seed=5, judgement_id="j-44444444", session_id="s-44444444", claude_id="c-444",
        exp_id="exp-tie",
    )
    payload = _valid_payload(["A", "B"], winner="tie")
    argv = ["judge", "j-44444444", "--scores-json", json.dumps(payload), "--json"]
    _record_verb(conn, "s-44444444", "c-444", argv, tool_use_id="tu-tie-1")
    monkeypatch.chdir(tree)
    monkeypatch.setenv("CLUSTER_SESSION", "s-44444444")
    monkeypatch.setenv("CLUSTER_ROLE", "reviewer")
    assert main(argv) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True
    row = conn.execute("SELECT winner_arm, ranking_json FROM experiment_judgements"
                       " WHERE judgement_id = 'j-44444444'").fetchone()
    assert row["winner_arm"] == "tie"
    assert json.loads(row["ranking_json"]) == [label_map["A"], label_map["B"]]


def test_cluster_judge_verb_auth_and_state_refusals(conn, tmp_path, cluster_home, monkeypatch,
                                                    capsys):
    _, tree = _setup_running_judgement(
        conn, tmp_path, cluster_home, ["arm-a", "arm-b"],
        seed=7, judgement_id="j-66666666", session_id="s-66666666", claude_id="c-666",
        exp_id="exp-auth",
    )
    payload_str = json.dumps(_valid_payload(["A", "B"]))
    argv = ["judge", "j-66666666", "--scores-json", payload_str, "--json"]
    monkeypatch.chdir(tree)

    # 1. Missing verb_calls record -> no_verb_record
    monkeypatch.setenv("CLUSTER_SESSION", "s-66666666")
    monkeypatch.setenv("CLUSTER_ROLE", "reviewer")
    assert main(argv) == 1
    assert json.loads(capsys.readouterr().out)["error"] == "no_verb_record"

    # 2. Non-reviewer session (worker) -> role_refused
    with db.write(conn):
        conn.execute(
            "INSERT INTO sessions (session_id, name, claude_session_id, order_id, role,"
            " cwd, state, vendor, created_at) VALUES ('s-work99', 'k-w-99', 'c-w99',"
            " 'exp-auth--arm-a', 'worker', ?, 'working', 'claude', 200.0)",
            (str(tree),),
        )
    _record_verb(conn, "s-work99", "c-w99", argv, tool_use_id="tu-w1")
    monkeypatch.setenv("CLUSTER_SESSION", "s-work99")
    monkeypatch.setenv("CLUSTER_ROLE", "worker")
    assert main(argv) == 1
    assert json.loads(capsys.readouterr().out)["error"] == "role_refused"

    # 3. Wrong reviewer session_id -> role_refused
    with db.write(conn):
        conn.execute(
            "INSERT INTO sessions (session_id, name, claude_session_id, order_id, role,"
            " cwd, state, vendor, created_at) VALUES ('s-rev99', 'k-r-99', 'c-r99',"
            " 'exp-auth', 'reviewer', ?, 'working', 'claude', 200.0)",
            (str(tree),),
        )
    _record_verb(conn, "s-rev99", "c-r99", argv, tool_use_id="tu-r99")
    monkeypatch.setenv("CLUSTER_SESSION", "s-rev99")
    monkeypatch.setenv("CLUSTER_ROLE", "reviewer")
    assert main(argv) == 1
    assert json.loads(capsys.readouterr().out)["error"] == "role_refused"

    # 4. Non-running judgement (pending / completed / failed) -> state_changed
    with db.write(conn):
        conn.execute("UPDATE experiment_judgements SET state = 'failed'"
                     " WHERE judgement_id = 'j-66666666'")
    _record_verb(conn, "s-66666666", "c-666", argv, tool_use_id="tu-st1")
    monkeypatch.setenv("CLUSTER_SESSION", "s-66666666")
    monkeypatch.setenv("CLUSTER_ROLE", "reviewer")
    assert main(argv) == 1
    assert json.loads(capsys.readouterr().out)["error"] == "state_changed"


@pytest.mark.parametrize("mutator", [
    # incomplete ranking
    lambda p: p.update(ranking=["A"]),
    # duplicate ranking
    lambda p: p.update(ranking=["A", "A"]),
    # unknown label in ranking
    lambda p: p.update(ranking=["A", "Z"]),
    # winner != ranking[0] and != "tie"
    lambda p: p.update(winner="B"),
    # score out of range (0 and 6)
    lambda p: p["arms"]["A"]["scores"].update(correctness=0),
    lambda p: p["arms"]["A"]["scores"].update(tests=6),
    # bool score (isinstance(True, int) trap!)
    lambda p: p["arms"]["A"]["scores"].update(architecture=True),
    # missing rubric dimension
    lambda p: p["arms"]["A"]["scores"].pop("diff_hygiene"),
    # missing arm key
    lambda p: p["arms"].pop("B"),
    # extra arm key
    lambda p: p["arms"].update(C=p["arms"]["A"]),
    # invalid bug severity
    lambda p: p["arms"]["A"]["external_bugs"].append(
        {"severity": "critical", "file": "a.py", "line": 1, "description": "bad"}
    ),
    # empty bug file
    lambda p: p["arms"]["A"]["external_bugs"].append(
        {"severity": "minor", "file": "  ", "line": 1, "description": "bad"}
    ),
    # non-positive bug line
    lambda p: p["arms"]["A"]["external_bugs"].append(
        {"severity": "minor", "file": "a.py", "line": 0, "description": "bad"}
    ),
    # bool bug line
    lambda p: p["arms"]["A"]["external_bugs"].append(
        {"severity": "minor", "file": "a.py", "line": True, "description": "bad"}
    ),
    # empty bug description
    lambda p: p["arms"]["A"]["external_bugs"].append(
        {"severity": "minor", "file": "a.py", "line": None, "description": ""}
    ),
    # empty rationale
    lambda p: p.update(rationale="   "),
    # non-string summary
    lambda p: p["arms"]["A"].update(summary=123),
])
def test_cluster_judge_strict_payload_validation_refusals(
    conn, tmp_path, cluster_home, monkeypatch, capsys, mutator
):
    _, tree = _setup_running_judgement(
        conn, tmp_path, cluster_home, ["arm-a", "arm-b"],
        seed=3, judgement_id="j-77777777", session_id="s-77777777", claude_id="c-777",
        exp_id="exp-val",
    )
    payload = _valid_payload(["A", "B"])
    mutator(payload)
    argv = ["judge", "j-77777777", "--scores-json", json.dumps(payload), "--json"]
    _record_verb(conn, "s-77777777", "c-777", argv, tool_use_id="tu-bad-1")
    monkeypatch.chdir(tree)
    monkeypatch.setenv("CLUSTER_SESSION", "s-77777777")
    monkeypatch.setenv("CLUSTER_ROLE", "reviewer")
    rc = main(argv)
    out = json.loads(capsys.readouterr().out)
    assert rc == 2 and out["error"] == "bad_args", out
    # Judgement stays running (not corrupted or completed)
    state = conn.execute("SELECT state FROM experiment_judgements"
                         " WHERE judgement_id = 'j-77777777'").fetchone()["state"]
    assert state == "running"


# -- 6. synchronous runner (run_judge), multiple judgements, timeout, & cost isolation


class _FakeJudgeVendor(vendors.Vendor):
    """In-memory Vendor double that verifies judge spawn flags/isolation and optionally
    submits a judgement via the real `cluster judge` verb + writes a real transcript."""

    name = "claude"
    cli = "claude"
    efforts = harness.EFFORTS
    explicit_cache_write = True

    def __init__(self, conn, tmp_path: Path, *, submit: bool = True,
                 on_start: Any = None) -> None:
        self.conn = conn
        self.tmp_path = tmp_path
        self.submit = submit
        self.on_start = on_start
        self.started: list[dict[str, Any]] = []
        self.stopped: list[str] = []
        self.removed: list[str] = []
        self.trusted_dirs: list[str] = []
        self.untrusted_dirs: list[str] = []
        self._roster: list[roster.Row] = []

    def check_model(self, model: str) -> bool:
        return sessions.MODEL_NAME.fullmatch(model) is not None

    def available(self, env: Mapping[str, str]) -> bool:
        return True

    def version(self, env: Mapping[str, str]) -> str | None:
        return "fake 1.0"

    def compose(self, bundle: harness.Bundle, role: str,
                ctx: harness.SessionContext) -> harness.Composed:
        return harness.compose(bundle, role, ctx)

    def trust(self, conn, order_id: str, dirs: Sequence[Path | str], *,
              trust_store: Path | None = None, home: Path | None = None) -> list[str]:
        paths = [str(d) for d in dirs]
        self.trusted_dirs.extend(paths)
        return paths

    def untrust(self, conn, order_id: str, dirs: Sequence[Path | str] | None = None, *,
                trust_store: Path | None = None, home: Path | None = None) -> list[str]:
        paths = [str(d) for d in (dirs or [])]
        self.untrusted_dirs.extend(paths)
        return paths

    def ensure_trusted(self, conn, order_id: str, *, trust_store: Path | None = None,
                       home: Path | None = None) -> list[str]:
        return []

    def start(self, name: str, composed: harness.Composed, prompt: str, *, cwd: str,
              env: Mapping[str, str]) -> str:
        idx = len(self.started) + 1
        short = f"sh00{idx}"
        conv = f"conv-judge-{idx}"
        sid = composed.env["CLUSTER_SESSION"]
        self.started.append({
            "name": name, "composed": composed, "prompt": prompt, "cwd": cwd,
            "short": short, "conv": conv, "sid": sid,
        })
        self._roster.append(roster.Row(
            short_id=short, session_id=conv, name=name, cwd=cwd, pid=99999,
            status="running", state="", kind="background", raw={},
        ))
        # Write a real canonical transcript for usage/cost isolation testing
        tpath = cf.transcript(
            self.tmp_path, f"judge-{idx}",
            cf.prompt("judge", 10) + cf.call(f"jm-{idx}", 20, model="claude-opus-4-6",
                                             inp=100_000, out=10_000, read=50_000, w5=0),
        )
        with db.write(self.conn):
            self.conn.execute(
                "UPDATE sessions SET transcript_path = ?, state = 'working'"
                " WHERE session_id = ?",
                (str(tpath), sid),
            )
        if self.on_start is not None:
            self.on_start(sid, conv, cwd, composed)
        elif self.submit:
            # Read manifest.json from ../inputs and submit via real `cluster judge`
            tree = Path(cwd)
            manifest = json.loads((tree.parent / "inputs" / "manifest.json").read_text())
            j_id = tree.parent.name
            payload = _valid_payload(manifest["labels"])
            argv = ["judge", j_id, "--scores-json", json.dumps(payload), "--json"]
            _record_verb(self.conn, sid, conv, argv, tool_use_id=f"tu-auto-{idx}")
            from cluster import session_verbs
            # Execute in judge's tree cwd via session_verbs.execute
            old_cwd = Path.cwd()
            try:
                os.chdir(tree)
                session_verbs.execute("judge", argv[1:],
                                      {"CLUSTER_SESSION": sid, "CLUSTER_ROLE": "reviewer"})
            finally:
                os.chdir(old_cwd)
        return short

    def resume(self, session_id: str, message: str, *, cwd: str, env: Mapping[str, str],
               name: str | None = None, full: harness.Composed | None = None):
        return None, ""

    def settings_carried(self, short_id: str, settings_path: str, env: Mapping[str, str]) -> bool:
        return True

    def stop(self, short_id: str, env: Mapping[str, str], wait: float) -> bool:
        self.stopped.append(short_id)
        self._roster = [r for r in self._roster if r.short_id != short_id]
        return True

    def remove(self, short_id: str, env: Mapping[str, str]) -> bool:
        self.removed.append(short_id)
        return True

    def roster(self, env: Mapping[str, str]) -> list[roster.Row]:
        return list(self._roster)

    def classify(self, text: str, returncode: int | None = None) -> Exception:
        return sessions.StartFailed(text)


def test_sync_run_judge_multiple_judgements_and_cost_isolation(
    conn, tmp_path, cluster_home, monkeypatch
):
    bare, _, _, arm_meta = _push_experiment(
        conn, tmp_path, cluster_home,
        {
            "arm-alpha": {"vendor": "claude", "model": "sonnet", "harness_label": "h-alpha"},
            "arm-beta": {"vendor": "claude", "model": "sonnet", "harness_label": "h-beta"},
        },
        {
            "arm-alpha": {"app.py": "def greet():\n    return 'alpha'\n"},
            "arm-beta": {"app.py": "def greet():\n    return 'beta'\n"},
        },
        exp_id="exp-sync-cost",
    )
    # Seed arm session usage so we can assert judge cost never contaminates arm order_cost()
    for arm_name, meta in arm_meta.items():
        arm_t = cf.transcript(
            tmp_path, f"arm-{arm_name}",
            cf.prompt("work", 1) + cf.call(f"am-{arm_name}", 2, model="claude-sonnet-4-6",
                                           inp=10_000, out=1_000, read=0, w5=0),
        )
        cf.session(conn, f"s-arm-{arm_name}", "worker", 105.0, arm_t,
                   order_id=meta["order_id"], task=f"t-{arm_name}", state="ended")
        sessions.record_usage(conn, f"s-arm-{arm_name}")

    table = prices.load(cluster_home)
    arm_costs_before = {
        arm_name: ordercost.order_cost(
            conn, conn.execute("SELECT * FROM orders WHERE order_id = ?",
                               (meta["order_id"],)).fetchone(),
            table, {}, 300.0,
        )["usd_total"]
        for arm_name, meta in arm_meta.items()
    }

    fake = _FakeJudgeVendor(conn, tmp_path, submit=True)
    monkeypatch.setattr(vendors, "get", lambda name=None: fake)
    monkeypatch.setattr(vendors, "for_teardown", lambda row: fake)
    monkeypatch.setattr(layout, "home_dir", lambda home=None: Path(home or cluster_home).resolve())

    # Run 2 judgements with different seeds & models
    r1 = exp_judge.run_judge(
        conn, "exp-sync-cost", vendor="claude", model="opus", effort="high",
        seed=10, repo_source=str(bare), cluster_bin="/bin/true", home=cluster_home,
        poll_interval=0.01,
    )
    r2 = exp_judge.run_judge(
        conn, "exp-sync-cost", vendor="claude", model="sonnet", effort="medium",
        seed=20, repo_source=str(bare), cluster_bin="/bin/true", home=cluster_home,
        poll_interval=0.01,
    )

    assert r1["ok"] is True and r1["state"] == "completed" and r1["seed"] == 10
    assert r2["ok"] is True and r2["state"] == "completed" and r2["seed"] == 20
    assert r1["judgement_id"] != r2["judgement_id"]
    assert r1["session_id"] != r2["session_id"]
    assert isinstance(r1["cost_usd"], float) and r1["cost_usd"] > 0
    assert r1["usage"]["input"] == 100_000 and r1["usage"]["output"] == 10_000

    # Both judge sessions stopped, removed, ended, trusted & untrusted, and tree/ cleaned up
    assert len(fake.stopped) == 2 and len(fake.removed) == 2
    assert len(fake.trusted_dirs) == 2 and len(fake.untrusted_dirs) == 2
    for r in (r1, r2):
        jdir = exp_judge.judge_dir("exp-sync-cost", r["judgement_id"], cluster_home)
        assert not (jdir / "tree").exists(), "tree/ must be removed after judgement"
        assert (jdir / "inputs" / "manifest.json").exists()
        s_row = conn.execute("SELECT order_id, role, state FROM sessions WHERE session_id = ?",
                             (r["session_id"],)).fetchone()
        assert (s_row["order_id"], s_row["role"], s_row["state"]) == (
            "exp-sync-cost", "reviewer", "ended"
        )
    # Experiment restored back to running
    exp_state = conn.execute(
        "SELECT state FROM experiments WHERE exp_id = 'exp-sync-cost'"
    ).fetchone()["state"]
    assert exp_state == "running"
    # Verify allow_subcluster=False (Agent denied) in composed settings
    for started in fake.started:
        assert "Agent" in started["composed"].settings["permissions"]["deny"]

    # Cost isolation: arm order_cost() is 100% unchanged!
    for arm_name, meta in arm_meta.items():
        after = ordercost.order_cost(
            conn, conn.execute("SELECT * FROM orders WHERE order_id = ?",
                               (meta["order_id"],)).fetchone(),
            table, {}, 300.0,
        )["usd_total"]
        assert after == arm_costs_before[arm_name]

    # Scorecard exposes both judgements with their isolated cost_usd and usage
    sc = exp_report.build_scorecard(conn, "exp-sync-cost", home_dir=cluster_home, table=table)
    assert len(sc["judgements"]) == 2
    assert all(isinstance(j["cost_usd"], float) and j["cost_usd"] > 0 for j in sc["judgements"])
    assert all(j["usage"]["input"] == 100_000 for j in sc["judgements"])
    assert sc["latest_judgement"]["judgement_id"] == r2["judgement_id"]


def test_sync_run_judge_timeout_cleans_up_and_restores_experiment(
    conn, tmp_path, cluster_home, monkeypatch
):
    bare, _, _, _ = _push_experiment(
        conn, tmp_path, cluster_home,
        {"arm-1": {"harness_label": "h1"}, "arm-2": {"harness_label": "h2"}},
        {"arm-1": {"app.py": "x = 1\n"}, "arm-2": {"app.py": "x = 2\n"}},
        exp_id="exp-timeout",
    )
    fake = _FakeJudgeVendor(conn, tmp_path, submit=False)
    monkeypatch.setattr(vendors, "get", lambda name=None: fake)
    monkeypatch.setattr(vendors, "for_teardown", lambda row: fake)

    t = [1000.0]

    def clock() -> float:
        return t[0]

    def advance(dt: float) -> None:
        t[0] += max(dt, 1.0)

    with pytest.raises(VerbError) as exc:
        exp_judge.run_judge(
            conn, "exp-timeout", seed=1, timeout=2.0, repo_source=str(bare),
            cluster_bin="/bin/true", home=cluster_home, poll_interval=0.5,
            now_fn=clock, sleep_fn=advance,
        )
    assert exc.value.error == "judge_failed"
    assert "timed out" in exc.value.fields["detail"]
    j_id = exc.value.fields["judgement_id"]
    j_row = conn.execute("SELECT state, error FROM experiment_judgements"
                         " WHERE judgement_id = ?", (j_id,)).fetchone()
    assert j_row["state"] == "failed" and "timed out" in j_row["error"]
    assert not (exp_judge.judge_dir("exp-timeout", j_id, cluster_home) / "tree").exists()
    assert len(fake.stopped) == 1 and len(fake.removed) == 1
    assert conn.execute("SELECT state FROM experiments WHERE exp_id = 'exp-timeout'"
                        ).fetchone()["state"] == "running"


def test_cluster_exp_judge_cli_dispatches_cleanly(conn, tmp_path, cluster_home, monkeypatch,
                                                  capsys):
    bare, _, _, _ = _push_experiment(
        conn, tmp_path, cluster_home,
        {"a1": {"harness_label": "h1"}, "a2": {"harness_label": "h2"}},
        {"a1": {"app.py": "x = 1\n"}, "a2": {"app.py": "x = 2\n"}},
        exp_id="exp-cli-j",
    )
    fake = _FakeJudgeVendor(conn, tmp_path, submit=True)
    monkeypatch.setattr(vendors, "get", lambda name=None: fake)
    monkeypatch.setattr(vendors, "for_teardown", lambda row: fake)
    monkeypatch.setenv("CLUSTER_REPO_SOURCE", str(bare))
    monkeypatch.setattr("cluster.exe.resolve_cluster_bin", lambda: "/bin/true")

    rc = main(["exp", "judge", "exp-cli-j", "--vendor", "claude", "--model", "opus",
               "--effort", "high", "--seed", "123", "--timeout", "60", "--json"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0, out
    assert out["ok"] is True
    assert out["exp_id"] == "exp-cli-j"
    assert out["seed"] == 123
    assert out["state"] == "completed"
    assert set(out["ranking"]) == {"a1", "a2"}
    assert "winner" in exp_judge.render_judge(out)


def test_run_judge_stops_and_removes_process_when_wait_appear_returns_none(
    conn, tmp_path, cluster_home, monkeypatch
):
    """Regression: if _wait_appear returns None after v.start(), teardown must still stop and
    remove the started judge process (no orphaned process)."""
    bare, _, _, _ = _push_experiment(
        conn, tmp_path, cluster_home,
        {"arm-1": {"harness_label": "h1"}, "arm-2": {"harness_label": "h2"}},
        {"arm-1": {"app.py": "x = 1\n"}, "arm-2": {"app.py": "x = 2\n"}},
        exp_id="exp-orphan-appear",
    )
    fake = _FakeJudgeVendor(conn, tmp_path, submit=False)
    monkeypatch.setattr(vendors, "get", lambda name=None: fake)
    monkeypatch.setattr(vendors, "for_teardown", lambda row: fake)
    monkeypatch.setattr(sessions, "_wait_appear", lambda v, short, env, wait: None)

    with pytest.raises(VerbError) as exc:
        exp_judge.run_judge(
            conn, "exp-orphan-appear", seed=1, timeout=10.0, repo_source=str(bare),
            cluster_bin="/bin/true", home=cluster_home, poll_interval=0.05,
        )
    assert exc.value.error == "judge_failed"
    assert "never appeared" in exc.value.fields["detail"]
    assert fake.stopped == ["sh001"]
    assert fake.removed == ["sh001"]
    assert fake.roster({}) == []
    assert conn.execute("SELECT state FROM experiments WHERE exp_id = 'exp-orphan-appear'"
                        ).fetchone()["state"] == "running"


def test_run_judge_reaps_by_name_when_start_raises_after_spawning(
    conn, tmp_path, cluster_home, monkeypatch
):
    """Regression: if v.start() raises after spawning a roster entry (before returning short_id),
    teardown still reaps it by exact session name."""
    bare, _, _, _ = _push_experiment(
        conn, tmp_path, cluster_home,
        {"arm-1": {"harness_label": "h1"}, "arm-2": {"harness_label": "h2"}},
        {"arm-1": {"app.py": "x = 1\n"}, "arm-2": {"app.py": "x = 2\n"}},
        exp_id="exp-orphan-start",
    )
    fake = _FakeJudgeVendor(conn, tmp_path, submit=False)

    def crashing_start(name, composed, prompt, *, cwd, env):
        fake._roster.append(roster.Row(
            short_id="sh-ghost", session_id="conv-ghost", name=name, cwd=cwd, pid=88888,
            status="busy", state="", kind="background", raw={},
        ))
        raise sessions.StartFailed("start failed mid-flight")

    fake.start = crashing_start  # type: ignore[method-assign]
    monkeypatch.setattr(vendors, "get", lambda name=None: fake)
    monkeypatch.setattr(vendors, "for_teardown", lambda row: fake)

    with pytest.raises(VerbError) as exc:
        exp_judge.run_judge(
            conn, "exp-orphan-start", seed=1, timeout=10.0, repo_source=str(bare),
            cluster_bin="/bin/true", home=cluster_home, poll_interval=0.05,
        )
    assert exc.value.error == "judge_failed"
    assert fake.stopped == ["sh-ghost"]
    assert fake.removed == ["sh-ghost"]
    assert fake.roster({}) == []


def test_resolve_arm_diff_fetches_from_origin_when_local_clone_is_stale(
    conn, tmp_path, cluster_home
):
    """Regression: when an arm's local clone exists but lacks the recorded `main_pr_head` or
    `synced_main_sha`, `_resolve_arm_diff` must fall through to `repo_source` instead of
    silently diffing stale local refs or `base_sha`."""
    bare, base_sha, moved_sha, arm_meta = _push_experiment(
        conn, tmp_path, cluster_home,
        {"arm-a": {"harness_label": "ha"}, "arm-b": {"harness_label": "hb"}},
        {
            "arm-a": {"app.py": "def greet():\n    return 'fresh-a'\n"},
            "arm-b": {"app.py": "def greet():\n    return 'fresh-b'\n"},
        },
        exp_id="exp-stale-clone",
        move_main={"main_only.txt": "mid-experiment main file\n"},
    )
    assert moved_sha is not None

    # Create a STALE local arm clone for arm-a that only has base_sha + an outdated commit
    # (lacks BOTH the recorded main_pr_head and the recorded synced_main_sha).
    cid_a = arm_meta["arm-a"]["cluster_id"]
    stale_clone = layout.clone_dir(cid_a, cluster_home)
    stale_clone.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(stale_clone)], check=True)
    _git(stale_clone, "config", "user.email", "t@example.com")
    _git(stale_clone, "config", "user.name", "T")
    _git(stale_clone, "remote", "add", "origin", str(bare))
    _git(stale_clone, "fetch", "-q", "--no-tags", "--depth=1", "origin", base_sha)
    _git(stale_clone, "checkout", "-q", "-B", f"cluster/{cid_a}", base_sha)
    (stale_clone / "app.py").write_text("def greet():\n    return 'STALE_LOCAL'\n")
    _git(stale_clone, "add", "app.py")
    _git(stale_clone, "commit", "-m", "stale local commit")

    exp = conn.execute("SELECT * FROM experiments WHERE exp_id = 'exp-stale-clone'").fetchone()
    order_a = conn.execute(
        "SELECT * FROM orders WHERE order_id = ?", (arm_meta["arm-a"]["order_id"],)
    ).fetchone()

    patch, _stat, _counts, resolved_head = exp_judge._resolve_arm_diff(
        exp, order_a, repo_source=str(bare), home=cluster_home
    )
    assert resolved_head == arm_meta["arm-a"]["head_sha"]
    assert "fresh-a" in patch
    assert "STALE_LOCAL" not in patch
    assert "main_only.txt" not in patch


@pytest.mark.parametrize("roster_status", ["idle", ""])
def test_run_judge_fails_promptly_on_live_idle_session_without_verdict(
    conn, tmp_path, cluster_home, monkeypatch, roster_status
):
    """Regression: live idle holders (agy/codex with live_resume=True, status='idle') and
    live idle claude --bg sessions must fail promptly after IDLE_GRACE_S instead of hanging
    until the full 900s timeout."""
    bare, _, _, _ = _push_experiment(
        conn, tmp_path, cluster_home,
        {"arm-1": {"harness_label": "h1"}, "arm-2": {"harness_label": "h2"}},
        {"arm-1": {"app.py": "x = 1\n"}, "arm-2": {"app.py": "x = 2\n"}},
        exp_id=f"exp-idle-{roster_status or 'empty'}",
    )

    t = [2000.0]

    def clock() -> float:
        return t[0]

    def advance(dt: float) -> None:
        t[0] += max(dt, 1.0)

    def mark_idle(sid: str, conv: str, cwd: str, composed: harness.Composed) -> None:
        # Process remains ALIVE in roster (pid=99999) with status='idle' (or '')
        fake._roster[-1] = roster.Row(
            short_id=fake._roster[-1].short_id,
            session_id=conv,
            name=fake._roster[-1].name,
            cwd=cwd,
            pid=99999,
            status=roster_status,
            state="",
            kind="background",
            raw={},
        )
        with db.write(conn):
            conn.execute(
                "UPDATE sessions SET state = 'idle', last_turn_at = ? WHERE session_id = ?",
                (t[0], sid),
            )

    fake = _FakeJudgeVendor(conn, tmp_path, submit=False, on_start=mark_idle)
    monkeypatch.setattr(vendors, "get", lambda name=None: fake)
    monkeypatch.setattr(vendors, "for_teardown", lambda row: fake)

    with pytest.raises(VerbError) as exc:
        exp_judge.run_judge(
            conn, f"exp-idle-{roster_status or 'empty'}", seed=1, timeout=900.0,
            repo_source=str(bare), cluster_bin="/bin/true", home=cluster_home,
            poll_interval=0.5, now_fn=clock, sleep_fn=advance,
        )
    assert exc.value.error == "judge_failed"
    assert "without calling cluster judge" in exc.value.fields["detail"]
    # Failed well before the 900s timeout!
    assert t[0] - 2000.0 < 30.0
    assert len(fake.stopped) == 1 and len(fake.removed) == 1
    assert conn.execute(
        "SELECT state FROM experiments WHERE exp_id = ?",
        (f"exp-idle-{roster_status or 'empty'}",),
    ).fetchone()["state"] == "running"


def test_run_judge_upfront_transcript_and_claude_backfill_and_effort_clamp(
    conn, tmp_path, cluster_home, monkeypatch
):
    """Regression: deterministic holder transcripts are stored upfront before PostToolUse/Stop,
    Claude transcript paths are backfilled on teardown if missing, and default judge_effort
    clamps against `v.efforts`."""
    bare, _, _, _ = _push_experiment(
        conn, tmp_path, cluster_home,
        {"arm-a": {"harness_label": "ha"}, "arm-b": {"harness_label": "hb"}},
        {"arm-a": {"app.py": "x = 1\n"}, "arm-b": {"app.py": "x = 2\n"}},
        exp_id="exp-trans-race",
    )
    upfront_t = cf.transcript(
        tmp_path, "upfront-judge",
        cf.prompt("judge", 10) + cf.call("uj-1", 20, model="claude-opus-4-6",
                                         inp=50_000, out=5_000, read=0, w5=0),
    )

    class _UpfrontVendor(_FakeJudgeVendor):
        efforts = ("low", "medium")  # force clamp of bundle reviewer effort="high" -> "medium"

        def compose(self, bundle, role, ctx):
            composed = super().compose(bundle, role, ctx)
            composed.settings["transcript"] = str(upfront_t)
            return composed

        def start(self, name, composed, prompt, *, cwd, env):
            idx = len(self.started) + 1
            short = f"up00{idx}"
            conv = f"conv-up-{idx}"
            sid = composed.env["CLUSTER_SESSION"]
            self.started.append({
                "name": name, "composed": composed, "prompt": prompt, "cwd": cwd,
                "short": short, "conv": conv, "sid": sid,
            })
            self._roster.append(roster.Row(
                short_id=short, session_id=conv, name=name, cwd=cwd, pid=99999,
                status="running", state="", kind="background", raw={},
            ))
            # Do NOT update sessions.transcript_path here — verify upfront persistence works!
            tree = Path(cwd)
            manifest = json.loads((tree.parent / "inputs" / "manifest.json").read_text())
            j_id = tree.parent.name
            payload = _valid_payload(manifest["labels"])
            argv = ["judge", j_id, "--scores-json", json.dumps(payload), "--json"]
            _record_verb(self.conn, sid, conv, argv, tool_use_id=f"tu-up-{idx}")
            from cluster import session_verbs
            old_cwd = Path.cwd()
            try:
                os.chdir(tree)
                session_verbs.execute("judge", argv[1:],
                                      {"CLUSTER_SESSION": sid, "CLUSTER_ROLE": "reviewer"})
            finally:
                os.chdir(old_cwd)
            return short

    fake = _UpfrontVendor(conn, tmp_path, submit=True)
    monkeypatch.setattr(vendors, "get", lambda name=None: fake)
    monkeypatch.setattr(vendors, "for_teardown", lambda row: fake)
    monkeypatch.setattr(layout, "home_dir", lambda home=None: Path(home or cluster_home).resolve())

    res = exp_judge.run_judge(
        conn, "exp-trans-race", vendor="claude", seed=5, repo_source=str(bare),
        cluster_bin="/bin/true", home=cluster_home, poll_interval=0.01,
    )
    assert res["state"] == "completed"
    assert res["judge_effort"] == "medium"  # clamped to v.efforts[-1]
    assert isinstance(res["cost_usd"], float) and res["cost_usd"] > 0
    assert res["usage"]["input"] == 50_000 and res["usage"]["output"] == 5_000

    # Verify _backfill_claude_transcript_path discovers <CLAUDE_CONFIG_DIR>/projects/.../<id>.jsonl
    cfg_dir = tmp_path / "fake-claude-cfg"
    cwd = tmp_path / "fake-judge-tree"
    cwd.mkdir()
    cwd_key = re.sub(r"[^A-Za-z0-9]", "-", str(cwd))
    tfile = cfg_dir / "projects" / cwd_key / "cid-backfill.jsonl"
    tfile.parent.mkdir(parents=True)
    tfile.write_text("{}\n", encoding="utf-8")
    with db.write(conn):
        conn.execute(
            "INSERT INTO sessions (session_id, name, order_id, task_id, role, cwd, state,"
            " claude_session_id, vendor, created_at)"
            " VALUES ('s-bf000001', 'bf-1', 'exp-trans-race', NULL, 'reviewer', ?, 'ended',"
            " 'cid-backfill', 'claude', 1.0)",
            (str(cwd),),
        )
    exp_judge._backfill_claude_transcript_path(
        conn, "s-bf000001", {"CLAUDE_CONFIG_DIR": str(cfg_dir)}
    )
    got_path = conn.execute(
        "SELECT transcript_path FROM sessions WHERE session_id = 's-bf000001'"
    ).fetchone()["transcript_path"]
    assert got_path == str(tfile)


# -- 7. --scores-file confinement & error sanitization (Finding 2 / issue #185)


def test_scores_file_outside_workspace_refused_and_no_content_leak(
    conn, tmp_path, cluster_home, monkeypatch, capsys
):
    """Regression (#185 Finding 2): `--scores-file` must refuse paths outside the judge's
    allowed area and must not leak file contents, secret paths, or untrusted payload keys/values
    in VerbError details."""
    _, tree = _setup_running_judgement(
        conn, tmp_path, cluster_home, ["arm-a", "arm-b"],
        seed=11, judgement_id="j-88881111", session_id="s-88881111", claude_id="c-8881",
        exp_id="exp-sec-1",
    )
    outside_secret = tmp_path / "SECRET_OUTSIDE_TOKEN.json"
    outside_secret.write_text(
        json.dumps({"arms": {"LEAKED_ARM_KEY_XYZ": "LEAKED_VAL_999"}}),
        encoding="utf-8",
    )
    argv = ["judge", "j-88881111", "--scores-file", str(outside_secret), "--json"]
    _record_verb(conn, "s-88881111", "c-8881", argv, tool_use_id="tu-sec-outside-1")
    monkeypatch.chdir(tree)
    monkeypatch.setenv("CLUSTER_SESSION", "s-88881111")
    monkeypatch.setenv("CLUSTER_ROLE", "reviewer")
    rc = main(argv)
    out = json.loads(capsys.readouterr().out)
    assert rc == 2 and out["error"] == "bad_args", out
    detail = str(out.get("detail", ""))
    assert "outside" in detail.lower()
    assert "LEAKED_ARM_KEY_XYZ" not in detail
    assert "LEAKED_VAL_999" not in detail
    assert "SECRET_OUTSIDE_TOKEN" not in detail
    assert str(tmp_path) not in detail


def test_scores_file_allowed_in_workspace_relative_and_tmp(
    conn, tmp_path, cluster_home, monkeypatch, capsys
):
    """Valid `--scores-file` succeeds for relative paths inside `tree/` and for `/tmp` (the
    path `build_judge_prompt` instructs real confined judge sessions to write)."""
    # 1. Relative path inside judge workspace (`tree/sub/scores.json`)
    case1 = tmp_path / "case1"
    case1.mkdir()
    _, tree1 = _setup_running_judgement(
        conn, case1, cluster_home, ["arm-a", "arm-b"],
        seed=12, judgement_id="j-88882221", session_id="s-88882221", claude_id="c-8882",
        exp_id="exp-sec-ok1",
    )
    sub = tree1 / "sub"
    sub.mkdir()
    (sub / "scores.json").write_text(json.dumps(_valid_payload(["A", "B"])), encoding="utf-8")
    argv1 = ["judge", "j-88882221", "--scores-file", "sub/scores.json", "--json"]
    _record_verb(conn, "s-88882221", "c-8882", argv1, tool_use_id="tu-sec-rel-1")
    monkeypatch.chdir(tree1)
    monkeypatch.setenv("CLUSTER_SESSION", "s-88882221")
    monkeypatch.setenv("CLUSTER_ROLE", "reviewer")
    assert main(argv1) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True

    # 2. `/tmp/judge-<id>-<rand>.json` (real judge prompt path)
    case2 = tmp_path / "case2"
    case2.mkdir()
    _, tree2 = _setup_running_judgement(
        conn, case2, cluster_home, ["arm-a", "arm-b"],
        seed=13, judgement_id="j-88882222", session_id="s-88882222", claude_id="c-8883",
        exp_id="exp-sec-ok2",
    )
    tmp_scores = Path("/tmp") / f"judge-j-88882222-{os.getpid()}.json"
    tmp_scores.write_text(json.dumps(_valid_payload(["B", "A"])), encoding="utf-8")
    try:
        argv2 = ["judge", "j-88882222", "--scores-file", str(tmp_scores), "--json"]
        _record_verb(conn, "s-88882222", "c-8883", argv2, tool_use_id="tu-sec-tmp-1")
        monkeypatch.chdir(tree2)
        monkeypatch.setenv("CLUSTER_SESSION", "s-88882222")
        monkeypatch.setenv("CLUSTER_ROLE", "reviewer")
        assert main(argv2) == 0
        assert json.loads(capsys.readouterr().out)["ok"] is True
    finally:
        tmp_scores.unlink(missing_ok=True)


def test_scores_file_refuses_traversal_symlinks_nonregular_and_cluster_home(
    conn, tmp_path, cluster_home, monkeypatch, capsys
):
    """`--scores-file` must refuse `..` traversal, `$CLUSTER_HOME` files outside `tree/`,
    symlinks (file or intermediate dir, pointing outside or inside), directories, FIFOs, hard
    links, oversized files, invalid UTF-8, and fail-closed calls without policy."""
    _, tree = _setup_running_judgement(
        conn, tmp_path, cluster_home, ["arm-a", "arm-b"],
        seed=14, judgement_id="j-88883333", session_id="s-88883333", claude_id="c-8884",
        exp_id="exp-sec-deny",
    )
    jroot = tree.parent
    settings_dir = jroot / "settings"
    settings_dir.mkdir(parents=True, exist_ok=True)
    settings_file = settings_dir / "s-88883333.json"
    settings_file.write_text('{"SECRET_HOOK_SETTING": "DO_NOT_LEAK"}', encoding="utf-8")
    inputs_dir = jroot / "inputs"
    inputs_dir.mkdir(parents=True, exist_ok=True)
    (inputs_dir / "manifest.json").write_text('{"SECRET_MANIFEST": 1}', encoding="utf-8")

    outside_dir = tmp_path / "outside-dir"
    outside_dir.mkdir()
    outside_file = outside_dir / "secret.json"
    outside_file.write_text('{"SECRET_OUTSIDE": "TOP_SECRET_VALUE"}', encoding="utf-8")

    # Symlinks inside tree/
    sym_out = tree / "sym_out.json"
    sym_out.symlink_to(outside_file)
    real_in = tree / "real.json"
    real_in.write_text(json.dumps(_valid_payload(["A", "B"])), encoding="utf-8")
    sym_in = tree / "sym_in.json"
    sym_in.symlink_to(real_in)
    sym_dir = tree / "sym_dir"
    sym_dir.symlink_to(outside_dir)

    # Symlink inside /tmp pointing outside
    tmp_sym = Path("/tmp") / f"judge-sym-test-{os.getpid()}.json"
    tmp_sym.unlink(missing_ok=True)
    tmp_sym.symlink_to(outside_file)

    # Directory, FIFO, hard link, invalid UTF-8
    sub_dir = tree / "subdir"
    sub_dir.mkdir()
    fifo_path = tree / "pipe.json"
    os.mkfifo(fifo_path)
    hard_src = tree / "hard_src.json"
    hard_src.write_text(json.dumps(_valid_payload(["A", "B"])), encoding="utf-8")
    hard_link = tree / "hard_link.json"
    os.link(hard_src, hard_link)
    bad_utf8 = tree / "binary.json"
    bad_utf8.write_bytes(b"\xff\xfe\xfdSECRET_BINARY_BYTES")

    monkeypatch.chdir(tree)
    monkeypatch.setenv("CLUSTER_SESSION", "s-88883333")
    monkeypatch.setenv("CLUSTER_ROLE", "reviewer")

    cases = [
        ("traversal_settings", "../settings/s-88883333.json"),
        ("traversal_inputs", "../inputs/manifest.json"),
        ("traversal_nested", "subdir/../../settings/s-88883333.json"),
        ("traversal_tmp", "/tmp/../etc/passwd"),
        ("abs_outside", str(outside_file)),
        ("abs_cluster_db", str(cluster_home / "cluster.db")),
        ("abs_settings", str(settings_file)),
        ("abs_inputs", str(inputs_dir / "manifest.json")),
        ("abs_etc_passwd", "/etc/passwd"),
        ("sym_outside", str(sym_out)),
        ("sym_inside", str(sym_in)),
        ("sym_parent_dir", str(sym_dir / "secret.json")),
        ("sym_in_tmp", str(tmp_sym)),
        ("dir_tree", str(tree)),
        ("dir_subdir", str(sub_dir)),
        ("dir_tmp", "/tmp"),
        ("fifo", str(fifo_path)),
        ("hard_link", str(hard_link)),
        ("invalid_utf8", str(bad_utf8)),
        ("missing_file", str(tree / "does_not_exist_SECRET_NAME.json")),
    ]
    try:
        for idx, (label, path_arg) in enumerate(cases):
            argv = ["judge", "j-88883333", "--scores-file", path_arg, "--json"]
            _record_verb(conn, "s-88883333", "c-8884", argv, tool_use_id=f"tu-deny-{idx}")
            rc = main(argv)
            out = json.loads(capsys.readouterr().out)
            assert rc == 2 and out["error"] == "bad_args", (label, rc, out)
            detail = str(out.get("detail", ""))
            for secret in (
                "SECRET_HOOK_SETTING",
                "DO_NOT_LEAK",
                "SECRET_MANIFEST",
                "SECRET_OUTSIDE",
                "TOP_SECRET_VALUE",
                "SECRET_BINARY_BYTES",
                "SECRET_NAME",
                str(outside_file),
                str(settings_file),
                str(cluster_home),
            ):
                assert secret not in detail, (label, secret, detail)
    finally:
        tmp_sym.unlink(missing_ok=True)

    # Size bound enforced
    big_file = tree / "huge.json"
    big_file.write_text('{"x": "' + ("A" * 2048) + '"}', encoding="utf-8")
    policy = exp_judge.ScoresFilePolicy(workspace_roots=(str(tree),))
    with pytest.raises(VerbError) as exc_big:
        exp_judge.load_scores_payload(None, str(big_file), policy=policy, max_bytes=128)
    assert exc_big.value.error == "bad_args"
    assert "size" in str(exc_big.value.fields.get("detail", "")).lower()

    # Fail closed when policy is omitted
    with pytest.raises(VerbError) as exc_no_pol:
        exp_judge.load_scores_payload(None, str(real_in))
    assert exc_no_pol.value.error == "bad_args"


def test_scores_file_excludes_cluster_home_even_when_under_tmp(tmp_path):
    """If `$CLUSTER_HOME` lives under `/tmp`, temp-root allowance must still exclude
    `$CLUSTER_HOME` outside the judge's own `tree/`."""
    fake_tmp = tmp_path / "fake-tmp"
    ch = fake_tmp / "cluster-home"
    tree = ch / "experiments" / "exp-x" / "judge" / "j-12345678" / "tree"
    settings = ch / "experiments" / "exp-x" / "judge" / "j-12345678" / "settings"
    tree.mkdir(parents=True)
    settings.mkdir(parents=True)
    (ch / "cluster.db").write_text('{"LEAK_DB": 1}', encoding="utf-8")
    (settings / "s.json").write_text('{"LEAK_SETTINGS": 1}', encoding="utf-8")
    ok_tmp = fake_tmp / "judge-j-12345678.json"
    ok_tmp.write_text('{"ok": true}', encoding="utf-8")
    ok_tree = tree / "scores.json"
    ok_tree.write_text('{"ok": true}', encoding="utf-8")

    policy = exp_judge.ScoresFilePolicy(
        workspace_roots=(str(tree),),
        temp_roots=(str(fake_tmp),),
        excluded_roots=(str(ch),),
    )
    assert exp_judge.load_scores_payload(None, str(ok_tmp), policy=policy) == {"ok": True}
    assert exp_judge.load_scores_payload(None, str(ok_tree), policy=policy) == {"ok": True}
    for forbidden in (ch / "cluster.db", settings / "s.json"):
        with pytest.raises(VerbError) as exc:
            exp_judge.load_scores_payload(None, str(forbidden), policy=policy)
        assert exc.value.error == "bad_args"
        assert "LEAK_" not in str(exc.value.fields.get("detail", ""))


def test_scores_file_and_validation_errors_do_not_leak_payload_strings(
    conn, tmp_path, cluster_home, monkeypatch, capsys
):
    """Malformed JSON and invalid payloads from `--scores-file` must never echo file contents
    or untrusted keys/values while keeping actionable field/label names."""
    _, tree = _setup_running_judgement(
        conn, tmp_path, cluster_home, ["arm-a", "arm-b"],
        seed=15, judgement_id="j-88884444", session_id="s-88884444", claude_id="c-8885",
        exp_id="exp-sec-err",
    )
    monkeypatch.chdir(tree)
    monkeypatch.setenv("CLUSTER_SESSION", "s-88884444")
    monkeypatch.setenv("CLUSTER_ROLE", "reviewer")

    # 1. Malformed JSON in allowed file
    malformed = tree / "malformed.json"
    malformed.write_text("SECRET_RAW_FILE_BODY_ABC123\n{not valid json", encoding="utf-8")
    argv = ["judge", "j-88884444", "--scores-file", str(malformed), "--json"]
    _record_verb(conn, "s-88884444", "c-8885", argv, tool_use_id="tu-mal-1")
    rc = main(argv)
    out = json.loads(capsys.readouterr().out)
    assert rc == 2 and out["error"] == "bad_args"
    assert out["detail"] == "scores payload is not valid JSON"
    assert "SECRET_RAW_FILE_BODY_ABC123" not in json.dumps(out)

    # 2. Untrusted keys and values across every validation branch
    label_map = {"A": "arm-a", "B": "arm-b"}
    bad_cases: list[tuple[str, dict[str, Any], str]] = []

    p_extra_arm = _valid_payload(["A", "B"])
    p_extra_arm["arms"]["SECRET_EXTRA_ARM_KEY"] = p_extra_arm["arms"]["A"]
    bad_cases.append(("SECRET_EXTRA_ARM_KEY", p_extra_arm, "'arms'"))

    p_extra_dim = _valid_payload(["A", "B"])
    p_extra_dim["arms"]["A"]["scores"]["SECRET_EXTRA_DIM_KEY"] = 5
    bad_cases.append(("SECRET_EXTRA_DIM_KEY", p_extra_dim, "arms.A.scores"))

    p_bad_score = _valid_payload(["A", "B"])
    p_bad_score["arms"]["A"]["scores"]["correctness"] = "SECRET_SCORE_VALUE"
    bad_cases.append(("SECRET_SCORE_VALUE", p_bad_score, "arms.A.scores.correctness"))

    p_bad_sev = _valid_payload(["A", "B"])
    p_bad_sev["arms"]["A"]["external_bugs"].append(
        {"severity": "SECRET_SEV_VALUE", "file": "a.py", "line": 1, "description": "d"}
    )
    bad_cases.append(("SECRET_SEV_VALUE", p_bad_sev, "arms.A.external_bugs[0].severity"))

    p_bad_line = _valid_payload(["A", "B"])
    p_bad_line["arms"]["A"]["external_bugs"].append(
        {"severity": "minor", "file": "a.py", "line": "SECRET_LINE_VALUE", "description": "d"}
    )
    bad_cases.append(("SECRET_LINE_VALUE", p_bad_line, "arms.A.external_bugs[0].line"))

    p_bad_winner = _valid_payload(["A", "B"])
    p_bad_winner["winner"] = "SECRET_WINNER_VALUE"
    bad_cases.append(("SECRET_WINNER_VALUE", p_bad_winner, "'winner'"))

    for idx, (secret, payload, expected_hint) in enumerate(bad_cases):
        # Direct unit check
        with pytest.raises(VerbError) as exc:
            exp_judge.validate_judgement_payload(payload, label_map)
        detail = str(exc.value.fields.get("detail", ""))
        assert secret not in detail, (secret, detail)
        assert expected_hint in detail, (expected_hint, detail)

        # End-to-end via --scores-file
        f = tree / f"bad_payload_{idx}.json"
        f.write_text(json.dumps(payload), encoding="utf-8")
        argv_i = ["judge", "j-88884444", "--scores-file", str(f), "--json"]
        _record_verb(conn, "s-88884444", "c-8885", argv_i, tool_use_id=f"tu-val-leak-{idx}")
        rc_i = main(argv_i)
        out_i = json.loads(capsys.readouterr().out)
        assert rc_i == 2 and out_i["error"] == "bad_args", out_i
        assert secret not in json.dumps(out_i), (secret, out_i)
        assert expected_hint in str(out_i.get("detail", ""))


def test_scores_file_authorizes_caller_before_reading(
    conn, tmp_path, cluster_home, monkeypatch, capsys
):
    """An unauthorized reviewer session passing `--scores-file` must get `role_refused` before
    any file path is read or validated."""
    _, tree = _setup_running_judgement(
        conn, tmp_path, cluster_home, ["arm-a", "arm-b"],
        seed=16, judgement_id="j-88885555", session_id="s-88885555", claude_id="c-8886",
        exp_id="exp-sec-auth",
    )
    with db.write(conn):
        conn.execute(
            "INSERT INTO sessions (session_id, name, claude_session_id, order_id, role,"
            " cwd, state, vendor, created_at) VALUES ('s-other-rev', 'k-r-other', 'c-other',"
            " 'exp-sec-auth', 'reviewer', ?, 'working', 'claude', 200.0)",
            (str(tree),),
        )
    argv = ["judge", "j-88885555", "--scores-file", "/etc/passwd", "--json"]
    _record_verb(conn, "s-other-rev", "c-other", argv, tool_use_id="tu-auth-file-1")
    monkeypatch.chdir(tree)
    monkeypatch.setenv("CLUSTER_SESSION", "s-other-rev")
    monkeypatch.setenv("CLUSTER_ROLE", "reviewer")
    rc = main(argv)
    out = json.loads(capsys.readouterr().out)
    assert rc == 1 and out["error"] == "role_refused", out


def test_scores_file_ignores_caller_tmpdir_env(
    conn, tmp_path, cluster_home, monkeypatch, capsys
):
    """Regression: `resolve_scores_policy` must never trust caller-controlled `TMPDIR` from the
    judge shell environment (e.g., `export TMPDIR=~/Documents` or `~/.aws`) to expand
    `--scores-file` allowed roots."""
    _, tree = _setup_running_judgement(
        conn, tmp_path, cluster_home, ["arm-a", "arm-b"],
        seed=17, judgement_id="j-88886666", session_id="s-88886666", claude_id="c-8887",
        exp_id="exp-sec-tmpdir",
    )
    from cluster.identity import Caller

    caller = Caller(role="reviewer", session_id="s-88886666", order_id="exp-sec-tmpdir")
    fake_home = tmp_path / "victim-home"
    fake_home.mkdir()

    for idx, (dirname, mode) in enumerate([("Documents", 0o755), (".aws", 0o700)]):
        victim_dir = fake_home / dirname
        victim_dir.mkdir(mode=mode)
        victim_dir.chmod(mode)
        secret_file = victim_dir / "secret.json"
        secret_file.write_text(
            json.dumps({"arms": {"LEAKED_TMPDIR_KEY": "LEAKED_TMPDIR_SECRET"}}),
            encoding="utf-8",
        )

        # Policy must NOT admit caller's TMPDIR
        pol = exp_judge.resolve_scores_policy(
            conn, caller, "j-88886666",
            env={"HOME": str(fake_home), "CLUSTER_HOME": str(cluster_home),
                 "TMPDIR": str(victim_dir)},
        )
        assert str(victim_dir) not in pol.temp_roots
        assert str(tree) in pol.workspace_roots
        with pytest.raises(VerbError) as exc:
            exp_judge.load_scores_payload(None, str(secret_file), policy=pol)
        assert exc.value.error == "bad_args"
        assert "LEAKED_TMPDIR" not in str(exc.value.fields.get("detail", ""))

        # End-to-end via `cluster judge --scores-file` with exported TMPDIR
        argv = ["judge", "j-88886666", "--scores-file", str(secret_file), "--json"]
        _record_verb(conn, "s-88886666", "c-8887", argv, tool_use_id=f"tu-tmpdir-{idx}")
        monkeypatch.chdir(tree)
        monkeypatch.setenv("CLUSTER_SESSION", "s-88886666")
        monkeypatch.setenv("CLUSTER_ROLE", "reviewer")
        monkeypatch.setenv("HOME", str(fake_home))
        monkeypatch.setenv("TMPDIR", str(victim_dir))
        rc = main(argv)
        out = json.loads(capsys.readouterr().out)
        assert rc == 2 and out["error"] == "bad_args", out
        detail = str(out.get("detail", ""))
        assert "outside" in detail.lower()
        assert "LEAKED_TMPDIR" not in detail
        assert str(victim_dir) not in detail


# -- 8. multi-permutation blind judge panel & position-bias defense


def _make_panel_pass(
    idx: int,
    ranking: list[str],
    *,
    winner: str | None = None,
    scores_by_arm: dict[str, dict[str, int]] | None = None,
    bugs_by_arm: dict[str, list[dict[str, Any]]] | None = None,
    label_map: dict[str, str] | None = None,
    cost_usd: float | None = 0.1234,
    seed: int | None = None,
) -> dict[str, Any]:
    resolved_winner = ranking[0] if winner is None else winner
    if label_map is None:
        labels = exp_judge.arm_labels(len(ranking))
        label_map = dict(zip(labels, ranking, strict=True))
    arms_doc: dict[str, dict[str, Any]] = {}
    for rank_i, arm_name in enumerate(ranking):
        default_val = max(1, 5 - rank_i)
        arm_scores = (
            scores_by_arm[arm_name]
            if scores_by_arm and arm_name in scores_by_arm
            else {d: default_val for d in exp_judge.RUBRIC_DIMS}
        )
        arms_doc[arm_name] = {
            "scores": dict(arm_scores),
            "external_bugs": list((bugs_by_arm or {}).get(arm_name, [])),
            "summary": f"Summary for {arm_name} on pass {idx}.",
        }
    return {
        "ok": True,
        "contract": CONTRACT,
        "exp_id": "exp-panel-unit",
        "judgement_id": f"j-panel{idx:03d}",
        "session_id": f"s-panel{idx:03d}",
        "state": "completed",
        "judge_vendor": "claude",
        "judge_model": "opus",
        "judge_effort": "high",
        "seed": idx * 10 if seed is None else seed,
        "label_map": label_map,
        "winner_arm": resolved_winner,
        "ranking": list(ranking),
        "scores": {
            "arms": arms_doc,
            "ranking": list(ranking),
            "winner": resolved_winner,
            "rationale": f"Pass {idx} rationale.",
            "label_map": label_map,
        },
        "cost_usd": cost_usd,
        "usage": None,
        "completed_at": 1000.0 + idx,
    }


def _find_same_shuffle_seed(arm_names: Sequence[str], *, limit: int = 500) -> int:
    for candidate in range(limit):
        _, m_cur = exp_judge.shuffle_arms(arm_names, seed=candidate)
        _, m_nxt = exp_judge.shuffle_arms(arm_names, seed=candidate + 1)
        if m_cur == m_nxt:
            return candidate
    raise AssertionError(f"could not find consecutive matching shuffle seeds within {limit}")


def test_aggregate_panel_unanimous_agreement():
    arm_names = ["arm-a", "arm-b"]
    p1 = _make_panel_pass(
        1,
        ["arm-a", "arm-b"],
        scores_by_arm={
            "arm-a": {
                "correctness": 5, "completeness": 4, "architecture": 5,
                "tests": 4, "diff_hygiene": 5,
            },
            "arm-b": {
                "correctness": 3, "completeness": 4, "architecture": 3,
                "tests": 3, "diff_hygiene": 4,
            },
        },
        label_map={"A": "arm-a", "B": "arm-b"},
        cost_usd=0.1111,
        seed=10,
    )
    p2 = _make_panel_pass(
        2,
        ["arm-a", "arm-b"],
        scores_by_arm={
            "arm-a": {
                "correctness": 5, "completeness": 5, "architecture": 4,
                "tests": 5, "diff_hygiene": 4,
            },
            "arm-b": {
                "correctness": 4, "completeness": 3, "architecture": 4,
                "tests": 3, "diff_hygiene": 3,
            },
        },
        label_map={"A": "arm-b", "B": "arm-a"},
        cost_usd=0.2222,
        seed=11,
    )

    res = exp_judge.aggregate_panel([p1, p2], arm_names)
    assert res["consensus_winner"] == "arm-a"
    assert res["agreement_rate"] == 1.0
    assert res["position_bias_detected"] is False
    assert res["winner_flip"] is False
    assert res["ranking_flip"] is False
    assert res["borda_scores"] == {"arm-a": 2, "arm-b": 0}
    assert res["borda_ranking"] == ["arm-a", "arm-b"]
    assert res["mean_rubric_scores"] == {
        "arm-a": {
            "correctness": 5.0, "completeness": 4.5, "architecture": 4.5,
            "tests": 4.5, "diff_hygiene": 4.5, "mean": 4.6,
        },
        "arm-b": {
            "correctness": 3.5, "completeness": 3.5, "architecture": 3.5,
            "tests": 3.0, "diff_hygiene": 3.5, "mean": 3.4,
        },
    }
    assert res["total_cost_usd"] == 0.3333
    assert len(res["passes"]) == 2
    expected_pass_keys = {
        "pass_index", "judgement_id", "session_id", "seed", "label_map",
        "winner_arm", "ranking", "cost_usd", "completed_at",
    }
    assert [p["pass_index"] for p in res["passes"]] == [1, 2]
    for p in res["passes"]:
        assert set(p.keys()) == expected_pass_keys
    assert res["passes"][0]["judgement_id"] == "j-panel001"
    assert res["passes"][1]["judgement_id"] == "j-panel002"
    assert res["passes"][0]["label_map"] == {"A": "arm-a", "B": "arm-b"}
    assert res["passes"][1]["label_map"] == {"A": "arm-b", "B": "arm-a"}


def test_aggregate_panel_ab_flip_position_bias():
    arm_names = ["arm-a", "arm-b"]
    p1 = _make_panel_pass(
        1,
        ["arm-a", "arm-b"],
        winner="arm-a",
        scores_by_arm={
            "arm-a": {d: 4 for d in exp_judge.RUBRIC_DIMS},
            "arm-b": {d: 4 for d in exp_judge.RUBRIC_DIMS},
        },
        label_map={"A": "arm-a", "B": "arm-b"},
    )
    p2 = _make_panel_pass(
        2,
        ["arm-b", "arm-a"],
        winner="arm-b",
        scores_by_arm={
            "arm-a": {d: 3 for d in exp_judge.RUBRIC_DIMS},
            "arm-b": {d: 5 for d in exp_judge.RUBRIC_DIMS},
        },
        label_map={"A": "arm-b", "B": "arm-a"},
    )

    res = exp_judge.aggregate_panel([p1, p2], arm_names)
    assert res["consensus_winner"] == "tie"
    assert res["agreement_rate"] == 0.5
    assert res["position_bias_detected"] is True
    assert res["winner_flip"] is True
    assert res["ranking_flip"] is True
    assert res["borda_scores"] == {"arm-a": 1, "arm-b": 1}
    assert res["mean_rubric_scores"]["arm-b"]["mean"] == 4.5
    assert res["mean_rubric_scores"]["arm-a"]["mean"] == 3.5
    assert res["borda_ranking"] == ["arm-b", "arm-a"]


def test_aggregate_panel_tie_votes_and_ranking_flip_without_winner_flip():
    # 1. 3-pass with votes [arm-a, tie, tie] -> tie consensus, agreement 2/3, winner_flip=True
    arms2 = ["arm-a", "arm-b"]
    res_tie_maj = exp_judge.aggregate_panel(
        [
            _make_panel_pass(1, ["arm-a", "arm-b"], winner="arm-a"),
            _make_panel_pass(2, ["arm-a", "arm-b"], winner="tie"),
            _make_panel_pass(3, ["arm-a", "arm-b"], winner="tie"),
        ],
        arms2,
    )
    assert res_tie_maj["consensus_winner"] == "tie"
    assert res_tie_maj["agreement_rate"] == round(2 / 3, 4)
    assert res_tie_maj["winner_flip"] is True
    assert res_tie_maj["position_bias_detected"] is True

    # 2. 3-pass with votes [arm-a, arm-a, tie] -> arm-a consensus, agreement 2/3
    res_arm_maj = exp_judge.aggregate_panel(
        [
            _make_panel_pass(1, ["arm-a", "arm-b"], winner="arm-a"),
            _make_panel_pass(2, ["arm-a", "arm-b"], winner="arm-a"),
            _make_panel_pass(3, ["arm-a", "arm-b"], winner="tie"),
        ],
        arms2,
    )
    assert res_arm_maj["consensus_winner"] == "arm-a"
    assert res_arm_maj["agreement_rate"] == round(2 / 3, 4)
    assert res_arm_maj["winner_flip"] is True

    # 3. 3-arm 2-pass where winner is always arm-a but #2/#3 swap
    arms3 = ["arm-a", "arm-b", "arm-c"]
    res_rank_flip = exp_judge.aggregate_panel(
        [
            _make_panel_pass(1, ["arm-a", "arm-b", "arm-c"], winner="arm-a"),
            _make_panel_pass(2, ["arm-a", "arm-c", "arm-b"], winner="arm-a"),
        ],
        arms3,
    )
    assert res_rank_flip["winner_flip"] is False
    assert res_rank_flip["ranking_flip"] is True
    assert res_rank_flip["position_bias_detected"] is True
    assert res_rank_flip["consensus_winner"] == "arm-a"
    assert res_rank_flip["agreement_rate"] == 1.0


def test_aggregate_panel_3arm_3pass_borda_and_deterministic_tiebreak():
    # 1. Standard 3-arm 3-pass Borda point calculation (N - 1 - r -> 2, 1, 0)
    arms_a = ["arm-z", "arm-m", "arm-a"]
    res_borda = exp_judge.aggregate_panel(
        [
            _make_panel_pass(1, ["arm-z", "arm-m", "arm-a"]),
            _make_panel_pass(2, ["arm-m", "arm-z", "arm-a"]),
            _make_panel_pass(3, ["arm-a", "arm-z", "arm-m"]),
        ],
        arms_a,
    )
    assert res_borda["borda_scores"] == {"arm-z": 4, "arm-m": 3, "arm-a": 2}
    assert res_borda["borda_ranking"] == ["arm-z", "arm-m", "arm-a"]

    # 2. Equal Borda scores broken by higher mean_rubric_scores["mean"]
    arms_b = ["arm-a", "arm-b", "arm-c"]
    scores_tie_borda = {
        "arm-a": {d: 3 for d in exp_judge.RUBRIC_DIMS},
        "arm-b": {d: 4 for d in exp_judge.RUBRIC_DIMS},
        "arm-c": {d: 5 for d in exp_judge.RUBRIC_DIMS},
    }
    res_rubric_tb = exp_judge.aggregate_panel(
        [
            _make_panel_pass(1, ["arm-a", "arm-b", "arm-c"], scores_by_arm=scores_tie_borda),
            _make_panel_pass(2, ["arm-b", "arm-c", "arm-a"], scores_by_arm=scores_tie_borda),
            _make_panel_pass(3, ["arm-c", "arm-a", "arm-b"], scores_by_arm=scores_tie_borda),
        ],
        arms_b,
    )
    assert res_rubric_tb["borda_scores"] == {"arm-a": 3, "arm-b": 3, "arm-c": 3}
    assert res_rubric_tb["borda_ranking"] == ["arm-c", "arm-b", "arm-a"]

    # 3. Identical Borda AND identical mean rubric scores -> deterministic ascending arm_name
    arms_c = ["arm-zeta", "arm-alpha", "arm-mid"]
    equal_scores = {arm: {d: 4 for d in exp_judge.RUBRIC_DIMS} for arm in arms_c}
    res_name_tb = exp_judge.aggregate_panel(
        [
            _make_panel_pass(1, ["arm-zeta", "arm-alpha", "arm-mid"], scores_by_arm=equal_scores),
            _make_panel_pass(2, ["arm-alpha", "arm-mid", "arm-zeta"], scores_by_arm=equal_scores),
            _make_panel_pass(3, ["arm-mid", "arm-zeta", "arm-alpha"], scores_by_arm=equal_scores),
        ],
        arms_c,
    )
    assert res_name_tb["borda_scores"] == {"arm-zeta": 3, "arm-alpha": 3, "arm-mid": 3}
    assert res_name_tb["borda_ranking"] == ["arm-alpha", "arm-mid", "arm-zeta"]


def test_aggregate_panel_bug_deduplication_and_severity_ordering():
    arm_names = ["arm-a", "arm-b"]
    p1 = _make_panel_pass(
        1,
        arm_names,
        bugs_by_arm={
            "arm-a": [
                {
                    "severity": "major", "file": "app.py", "line": 42,
                    "description": "  Missing  NULL check  ",
                },
                # Duplicate inside the SAME pass must not inflate seen_in_passes
                {
                    "severity": "major", "file": "app.py", "line": 42,
                    "description": "missing null check",
                },
            ],
            "arm-b": [
                {"severity": "minor", "file": "a.py", "line": 1, "description": "Minor style"},
                {"severity": "blocker", "file": "z.py", "line": 99, "description": "SQL injection"},
                {"severity": "major", "file": "a.py", "line": 10, "description": "Race condition"},
                {"severity": "major", "file": "a.py", "line": None, "description": "Unhandled err"},
                {"severity": "major", "file": "b.py", "line": 5, "description": "Memory leak"},
                {"severity": "major", "file": "a.py", "line": 20, "description": "Unclosed handle"},
            ],
        },
    )
    p2 = _make_panel_pass(
        2,
        arm_names,
        bugs_by_arm={
            "arm-a": [
                {
                    "severity": "major", "file": "app.py", "line": 42,
                    "description": "MISSING\tNull\nCheck",
                },
            ],
            "arm-b": [
                {"severity": "minor", "file": "a.py", "line": 1, "description": "minor style"},
                {"severity": "major", "file": "b.py", "line": 5, "description": "memory leak"},
                {"severity": "major", "file": "a.py", "line": 20, "description": "unclosed handle"},
            ],
        },
    )
    p3 = _make_panel_pass(
        3,
        arm_names,
        bugs_by_arm={
            "arm-a": [],
            "arm-b": [
                {"severity": "minor", "file": "a.py", "line": 1, "description": "MINOR  STYLE"},
            ],
        },
    )

    res = exp_judge.aggregate_panel([p1, p2, p3], arm_names)

    # arm-a: deduplicated across passes & within same pass -> seen_in_passes == 2
    bugs_a = res["external_bugs"]["arm-a"]
    assert len(bugs_a) == 1
    assert bugs_a[0]["severity"] == "major"
    assert bugs_a[0]["file"] == "app.py"
    assert bugs_a[0]["line"] == 42
    assert bugs_a[0]["seen_in_passes"] == 2
    assert bugs_a[0]["pass_fraction"] == round(2 / 3, 4)

    # arm-b: sorted by blocker > major > minor, then -seen_in_passes, then (file, line or 0)
    bugs_b = res["external_bugs"]["arm-b"]
    assert [
        (b["severity"], b["seen_in_passes"], b["file"], b["line"])
        for b in bugs_b
    ] == [
        ("blocker", 1, "z.py", 99),
        ("major", 2, "a.py", 20),
        ("major", 2, "b.py", 5),
        ("major", 1, "a.py", None),
        ("major", 1, "a.py", 10),
        ("minor", 3, "a.py", 1),
    ]
    for b in bugs_b:
        assert b["pass_fraction"] == round(b["seen_in_passes"] / 3, 4)


def test_aggregate_panel_null_cost_propagation():
    arm_names = ["arm-a", "arm-b"]

    res_all = exp_judge.aggregate_panel(
        [
            _make_panel_pass(1, arm_names, cost_usd=0.10004),
            _make_panel_pass(2, arm_names, cost_usd=0.20004),
            _make_panel_pass(3, arm_names, cost_usd=0.30004),
        ],
        arm_names,
    )
    assert res_all["total_cost_usd"] == 0.6001

    res_one_null = exp_judge.aggregate_panel(
        [
            _make_panel_pass(1, arm_names, cost_usd=0.1),
            _make_panel_pass(2, arm_names, cost_usd=None),
            _make_panel_pass(3, arm_names, cost_usd=0.3),
        ],
        arm_names,
    )
    assert res_one_null["total_cost_usd"] is None

    res_all_null = exp_judge.aggregate_panel(
        [
            _make_panel_pass(1, arm_names, cost_usd=None),
            _make_panel_pass(2, arm_names, cost_usd=None),
        ],
        arm_names,
    )
    assert res_all_null["total_cost_usd"] is None


def test_run_judge_panel_2arm_2pass_guaranteed_swap_and_cost_isolation(
    conn, tmp_path, cluster_home, monkeypatch
):
    exp_id = "exp-panel-swap"
    bare, _, _, arm_meta = _push_experiment(
        conn, tmp_path, cluster_home,
        {
            "arm-alpha": {"vendor": "claude", "model": "sonnet", "harness_label": "h-alpha"},
            "arm-beta": {"vendor": "claude", "model": "sonnet", "harness_label": "h-beta"},
        },
        {
            "arm-alpha": {"app.py": "def greet():\n    return 'alpha'\n"},
            "arm-beta": {"app.py": "def greet():\n    return 'beta'\n"},
        },
        exp_id=exp_id,
    )
    # Seed arm usage to verify panel judge cost never contaminates arm order_cost()
    for arm_name, meta in arm_meta.items():
        arm_t = cf.transcript(
            tmp_path, f"panel-arm-{arm_name}",
            cf.prompt("work", 1) + cf.call(
                f"pam-{arm_name}", 2, model="claude-sonnet-4-6",
                inp=10_000, out=1_000, read=0, w5=0,
            ),
        )
        cf.session(conn, f"s-parm-{arm_name}", "worker", 105.0, arm_t,
                   order_id=meta["order_id"], task=f"t-{arm_name}", state="ended")
        sessions.record_usage(conn, f"s-parm-{arm_name}")

    table = prices.load(cluster_home)
    arm_costs_before = {
        arm_name: ordercost.order_cost(
            conn,
            conn.execute("SELECT * FROM orders WHERE order_id = ?", (meta["order_id"],)).fetchone(),
            table, {}, 300.0,
        )["usd_total"]
        for arm_name, meta in arm_meta.items()
    }

    s_same = _find_same_shuffle_seed(["arm-alpha", "arm-beta"])

    fake = _FakeJudgeVendor(conn, tmp_path, submit=True)
    monkeypatch.setattr(vendors, "get", lambda name=None: fake)
    monkeypatch.setattr(vendors, "for_teardown", lambda row: fake)
    monkeypatch.setattr(layout, "home_dir", lambda home=None: Path(home or cluster_home).resolve())

    res = exp_judge.run_judge_panel(
        conn, exp_id, permutations=2, vendor="claude", model="opus", effort="high",
        seed=s_same, repo_source=str(bare), cluster_bin="/bin/true", home=cluster_home,
        poll_interval=0.01,
    )

    assert res["ok"] is True
    assert res["contract"] == CONTRACT
    assert res["exp_id"] == exp_id
    assert res["permutations"] == 2
    assert res["judge_vendor"] == "claude"
    assert res["judge_model"] == "opus"
    assert res["judge_effort"] == "high"
    assert len(res["passes"]) == 2
    assert [p["seed"] for p in res["passes"]] == [s_same, s_same + 1]

    # Guaranteed reversed label_map on pass 2 even though seed+1 shuffled identically
    lm1, lm2 = res["passes"][0]["label_map"], res["passes"][1]["label_map"]
    assert lm2["A"] == lm1["B"] and lm2["B"] == lm1["A"]

    # Fake judge always votes for label "A", so swapping labels flips winner (position bias)
    assert res["winner_flip"] is True
    assert res["ranking_flip"] is True
    assert res["position_bias_detected"] is True
    assert res["consensus_winner"] == "tie"
    assert res["agreement_rate"] == 0.5

    # DB state: 2 completed judgements, 2 ended judge sessions on order_id=exp_id, exp running
    j_rows = conn.execute(
        "SELECT state FROM experiment_judgements WHERE exp_id = ?", (exp_id,)
    ).fetchall()
    assert len(j_rows) == 2 and all(r["state"] == "completed" for r in j_rows)
    s_rows = conn.execute(
        "SELECT order_id, role, state FROM sessions WHERE order_id = ?", (exp_id,)
    ).fetchall()
    assert len(s_rows) == 2
    assert all((r["order_id"], r["role"], r["state"]) == (exp_id, "reviewer", "ended")
               for r in s_rows)
    assert conn.execute(
        "SELECT state FROM experiments WHERE exp_id = ?", (exp_id,)
    ).fetchone()["state"] == "running"

    # Total panel cost equals sum of pass costs and never leaks into arm order_cost()
    c1, c2 = res["passes"][0]["cost_usd"], res["passes"][1]["cost_usd"]
    assert isinstance(c1, float) and c1 > 0
    assert isinstance(c2, float) and c2 > 0
    assert res["total_cost_usd"] == round(c1 + c2, 4)
    for arm_name, meta in arm_meta.items():
        after = ordercost.order_cost(
            conn,
            conn.execute("SELECT * FROM orders WHERE order_id = ?", (meta["order_id"],)).fetchone(),
            table, {}, 300.0,
        )["usd_total"]
        assert after == arm_costs_before[arm_name]

    # With seed=None: distinct CSPRNG seeds and still guaranteed reversed label maps
    res_rand = exp_judge.run_judge_panel(
        conn, exp_id, permutations=2, vendor="claude", model="opus", effort="high",
        seed=None, repo_source=str(bare), cluster_bin="/bin/true", home=cluster_home,
        poll_interval=0.01,
    )
    assert len(res_rand["passes"]) == 2
    assert res_rand["passes"][0]["seed"] != res_rand["passes"][1]["seed"]
    rlm1, rlm2 = res_rand["passes"][0]["label_map"], res_rand["passes"][1]["label_map"]
    assert rlm2["A"] == rlm1["B"] and rlm2["B"] == rlm1["A"]


def test_run_judge_panel_3arm_3pass_distinct_maps_and_validation(
    conn, tmp_path, cluster_home, monkeypatch
):
    exp_id = "exp-panel-3arm"
    bare, _, _, _ = _push_experiment(
        conn, tmp_path, cluster_home,
        {
            "arm-one": {"harness_label": "h1"},
            "arm-two": {"harness_label": "h2"},
            "arm-three": {"harness_label": "h3"},
        },
        {
            "arm-one": {"app.py": "x = 1\n"},
            "arm-two": {"app.py": "x = 2\n"},
            "arm-three": {"app.py": "x = 3\n"},
        },
        exp_id=exp_id,
    )
    fake = _FakeJudgeVendor(conn, tmp_path, submit=True)
    monkeypatch.setattr(vendors, "get", lambda name=None: fake)
    monkeypatch.setattr(vendors, "for_teardown", lambda row: fake)
    monkeypatch.setattr(layout, "home_dir", lambda home=None: Path(home or cluster_home).resolve())

    res = exp_judge.run_judge_panel(
        conn, exp_id, permutations=3, seed=7, repo_source=str(bare),
        cluster_bin="/bin/true", home=cluster_home, poll_interval=0.01,
    )
    assert res["ok"] is True
    assert res["permutations"] == 3
    assert len(res["passes"]) == 3
    distinct_maps = {tuple(sorted(p["label_map"].items())) for p in res["passes"]}
    assert len(distinct_maps) == 3
    assert set(res["borda_ranking"]) == {"arm-one", "arm-two", "arm-three"}
    assert len(res["borda_ranking"]) == 3
    j_rows = conn.execute(
        "SELECT state FROM experiment_judgements WHERE exp_id = ?", (exp_id,)
    ).fetchall()
    assert len(j_rows) == 3 and all(r["state"] == "completed" for r in j_rows)

    # permutations=1 delegates to run_judge returning single-judgement schema
    single = exp_judge.run_judge_panel(
        conn, exp_id, permutations=1, seed=42, repo_source=str(bare),
        cluster_bin="/bin/true", home=cluster_home, poll_interval=0.01,
    )
    assert single["ok"] is True
    assert single["state"] == "completed"
    assert "judgement_id" in single
    assert "passes" not in single

    # Invalid permutations raise VerbError("bad_args")
    for bad in (0, -1, 11, True):
        with pytest.raises(VerbError) as exc:
            exp_judge.run_judge_panel(
                conn, exp_id, permutations=bad, repo_source=str(bare),
                cluster_bin="/bin/true", home=cluster_home, poll_interval=0.01,
            )
        assert exc.value.error == "bad_args", bad


def test_run_judge_panel_mid_panel_failure_restores_state(
    conn, tmp_path, cluster_home, monkeypatch
):
    exp_id = "exp-panel-midfail"
    bare, _, _, _ = _push_experiment(
        conn, tmp_path, cluster_home,
        {"arm-1": {"harness_label": "h1"}, "arm-2": {"harness_label": "h2"}},
        {"arm-1": {"app.py": "x = 1\n"}, "arm-2": {"app.py": "x = 2\n"}},
        exp_id=exp_id,
    )

    t = [3000.0]

    def clock() -> float:
        return t[0]

    def advance(dt: float) -> None:
        t[0] += max(dt, 1.0)

    def submit_pass_1_only(sid: str, conv: str, cwd: str, _composed: harness.Composed) -> None:
        if len(fake.started) != 1:
            return  # pass 2 does not submit -> times out
        tree = Path(cwd)
        manifest = json.loads((tree.parent / "inputs" / "manifest.json").read_text())
        j_id = tree.parent.name
        payload = _valid_payload(manifest["labels"])
        argv = ["judge", j_id, "--scores-json", json.dumps(payload), "--json"]
        _record_verb(conn, sid, conv, argv, tool_use_id="tu-midfail-p1")
        from cluster import session_verbs

        old_cwd = Path.cwd()
        try:
            os.chdir(tree)
            session_verbs.execute(
                "judge", argv[1:], {"CLUSTER_SESSION": sid, "CLUSTER_ROLE": "reviewer"}
            )
        finally:
            os.chdir(old_cwd)

    fake = _FakeJudgeVendor(conn, tmp_path, submit=False, on_start=submit_pass_1_only)
    monkeypatch.setattr(vendors, "get", lambda name=None: fake)
    monkeypatch.setattr(vendors, "for_teardown", lambda row: fake)
    monkeypatch.setattr(layout, "home_dir", lambda home=None: Path(home or cluster_home).resolve())

    with pytest.raises(VerbError) as exc:
        exp_judge.run_judge_panel(
            conn, exp_id, permutations=3, seed=5, timeout=2.0, repo_source=str(bare),
            cluster_bin="/bin/true", home=cluster_home, poll_interval=0.5,
            now_fn=clock, sleep_fn=advance,
        )

    assert exc.value.error == "judge_failed"
    assert exc.value.fields["failed_pass"] == 2
    completed_ids = exc.value.fields["completed_judgement_ids"]
    assert isinstance(completed_ids, list) and len(completed_ids) == 1

    # Only 2 passes attempted (pass 3 must not run)
    assert len(fake.started) == 2
    j_rows = conn.execute(
        "SELECT judgement_id, state FROM experiment_judgements WHERE exp_id = ?"
        " ORDER BY rowid",
        (exp_id,),
    ).fetchall()
    assert len(j_rows) == 2
    assert j_rows[0]["judgement_id"] == completed_ids[0]
    assert j_rows[0]["state"] == "completed"
    assert j_rows[1]["state"] == "failed"

    # Experiment state restored to running
    assert conn.execute(
        "SELECT state FROM experiments WHERE exp_id = ?", (exp_id,)
    ).fetchone()["state"] == "running"


def test_cluster_exp_judge_cli_permutations_json_text_and_invalid_args(
    conn, tmp_path, cluster_home, monkeypatch, capsys
):
    exp_id = "exp-cli-panel"
    bare, _, _, _ = _push_experiment(
        conn, tmp_path, cluster_home,
        {"a1": {"harness_label": "h1"}, "a2": {"harness_label": "h2"}},
        {"a1": {"app.py": "x = 1\n"}, "a2": {"app.py": "x = 2\n"}},
        exp_id=exp_id,
    )
    s_same = _find_same_shuffle_seed(["a1", "a2"])

    fake = _FakeJudgeVendor(conn, tmp_path, submit=True)
    monkeypatch.setattr(vendors, "get", lambda name=None: fake)
    monkeypatch.setattr(vendors, "for_teardown", lambda row: fake)
    monkeypatch.setenv("CLUSTER_REPO_SOURCE", str(bare))
    monkeypatch.setattr("cluster.exe.resolve_cluster_bin", lambda: "/bin/true")

    # 1. JSON mode with --permutations 2
    rc = main(["exp", "judge", exp_id, "--permutations", "2", "--seed", str(s_same), "--json"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0, out
    assert out["ok"] is True
    assert out["exp_id"] == exp_id
    assert out["permutations"] == 2
    assert out["consensus_winner"] == "tie"
    assert out["position_bias_detected"] is True
    assert set(out["borda_ranking"]) == {"a1", "a2"}
    assert len(out["passes"]) == 2
    assert out["passes"][1]["label_map"]["A"] == out["passes"][0]["label_map"]["B"]

    # Direct render_judge_panel check includes pass judgement IDs
    rendered = exp_judge.render_judge_panel(out)
    assert out["passes"][0]["judgement_id"] in rendered
    assert out["passes"][1]["judgement_id"] in rendered

    # 2. Text mode with --permutations 2
    rc_txt = main(["exp", "judge", exp_id, "--permutations", "2", "--seed", str(s_same)])
    txt = capsys.readouterr().out
    assert rc_txt == 0, txt
    low = txt.lower()
    assert "consensus" in low and "tie" in low
    assert "agreement" in low and ("50" in txt or "0.5" in txt or "1/2" in txt)
    assert "position bias" in low or "position_bias" in low or "position-bias" in low
    assert "winner_flip" in low and "ranking_flip" in low
    assert "borda" in low
    assert "a1" in txt and "a2" in txt
    assert "mean" in low
    assert "cost" in low and "$" in txt
    assert any(tok in low for tok in ("pass 1", "pass #1", " 1:", "1."))
    assert any(tok in low for tok in ("pass 2", "pass #2", " 2:", "2."))

    # 3. --permutations 1 stays 100% backward compatible with single-pass run_judge schema
    rc_one = main(["exp", "judge", exp_id, "--permutations", "1", "--seed", str(s_same), "--json"])
    out_one = json.loads(capsys.readouterr().out)
    assert rc_one == 0, out_one
    assert out_one["ok"] is True and out_one["state"] == "completed"
    assert "judgement_id" in out_one and "passes" not in out_one

    # 4. Invalid --permutations values -> rc == 2, bad_args
    for bad_val in ("0", "-1", "11", "abc"):
        rc_bad = main(["exp", "judge", exp_id, "--permutations", bad_val, "--json"])
        out_bad = json.loads(capsys.readouterr().out)
        assert rc_bad == 2, (bad_val, rc_bad, out_bad)
        assert out_bad["ok"] is False and out_bad["error"] == "bad_args", (bad_val, out_bad)

