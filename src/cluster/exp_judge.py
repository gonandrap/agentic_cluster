# cluster hook protocol 1
"""Synchronous N-arm blind cold judge (`cluster exp judge` and `cluster judge`,
Decisions E3, E10, E11, E12).

Builds an isolated detached `base_sha` checkout (`tree/`, with `origin` removed and every
non-HEAD ref deleted) beside a read-only anonymized diff bundle (`inputs/`), spawns one fresh
`reviewer` session (`allow_subcluster = False`, `order_id = exp_id` for strict cost isolation),
waits for the `verb_calls`-authenticated `cluster judge` submission (or timeout), records the
judge's transcript usage, tears down `tree/` and the session, and restores experiment state.
"""

import argparse
import json
import os
import random
import re
import secrets
import shutil
import sqlite3
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import (
    CONTRACT,
    boundary,
    client_verbs,
    db,
    events,
    exe,
    gitcmd,
    harness,
    home,
    ids,
    layout,
    machines,
    roster,
    sessions,
    vendors,
)
from .errors import VerbError
from .identity import Caller

#: Five 1..5 rubric dimensions evaluated per anonymized arm (Decision E11)
RUBRIC_DIMS: tuple[str, ...] = (
    "correctness",
    "completeness",
    "architecture",
    "tests",
    "diff_hygiene",
)
#: Allowed defect severities for `external_bugs` entries
SEVERITIES: tuple[str, ...] = ("blocker", "major", "minor")
#: Diff size guards: past either threshold, patches stay on disk (`inputs/arm_<L>.patch`)
#: without truncation instead of being inlined into the initial prompt (Decision E10)
MAX_INLINE_DIFF_BYTES = 256 * 1024
MAX_ARM_INLINE_DIFF_BYTES = 128 * 1024
#: Default synchronous judge timeout, polling interval, and transcript-path grace window
DEFAULT_JUDGE_TIMEOUT_S = 1800.0
DEFAULT_POLL_S = 2.0
TRANSCRIPT_GRACE_S = 5.0
#: Maximum size accepted for a `--scores-file` JSON payload (1 MiB)
MAX_SCORES_BYTES = 1024 * 1024

_SHA40 = re.compile(r"\A[0-9a-f]{40}\Z")


# -- anonymized labels & shuffling (E10)


def labels_for(n: int) -> list[str]:
    """Generate `n >= 2` anonymized labels: `A..Z` for `n <= 26`, and `A1..A<n>` when `n > 26`."""
    if isinstance(n, bool) or not isinstance(n, int) or n < 2:
        raise ValueError(f"n must be an integer >= 2 (got {n!r})")
    if n <= 26:
        return [chr(ord("A") + i) for i in range(n)]
    return [f"A{i + 1}" for i in range(n)]


def build_label_map(
    arm_names: Sequence[str],
    *,
    seed: int | None = None,
) -> tuple[int, dict[str, str]]:
    """Shuffle `arm_names` into `{label: arm_name}` using `seed` (deterministic) or CSPRNG."""
    names = list(arm_names)
    if len(names) < 2:
        raise VerbError("bad_args", detail=f"need at least 2 arms to judge (got {len(names)})")
    if len(set(names)) != len(names):
        raise VerbError("bad_args", detail="duplicate arm names")
    if seed is None:
        used_seed = secrets.randbits(31)
    else:
        if isinstance(seed, bool) or not isinstance(seed, int):
            raise VerbError("bad_args", detail="seed must be an integer")
        used_seed = int(seed)
    shuffled = list(names)
    random.Random(used_seed).shuffle(shuffled)
    labels = labels_for(len(shuffled))
    return used_seed, dict(zip(labels, shuffled, strict=True))


# -- workspace paths & git diff bundle (E3, E10)


def judge_root(exp_id: str, judgement_id: str, cluster_home: Path | None = None) -> Path:
    """`$CLUSTER_HOME/experiments/<exp_id>/judge/<judgement_id>`"""
    return layout.home_dir(cluster_home) / "experiments" / exp_id / "judge" / judgement_id


def judge_branch(judge_cluster_id: str, exp_id: str, judgement_id: str) -> str:
    """`CLUSTER_BRANCH` identity carrying strict judge confinement (`guards.context`)"""
    return f"judge/{judge_cluster_id}/{exp_id}/{judgement_id}"


@dataclass(frozen=True)
class JudgeBundle:
    """Paths and anonymized metadata produced by `build_judge_inputs`"""

    root: Path
    tree_dir: Path
    inputs_dir: Path
    manifest: dict[str, Any]
    test_proof: dict[str, Any]
    labels: tuple[str, ...]


def _repo_source(repo: str, git_source: str | None) -> str:
    if git_source is not None:
        source = git_source
    else:
        template = os.environ.get("CLUSTER_REPO_SOURCE") or "https://github.com/{repo}.git"
        try:
            source = template.format(repo=repo)
        except (KeyError, ValueError, IndexError) as exc:
            raise VerbError("bad_args", detail=f"invalid CLUSTER_REPO_SOURCE: {exc}") from exc
    if not source or source.startswith("-"):
        raise VerbError("bad_args", detail="bad git source")
    return source


def _has_commit(repo_dir: Path, rev: str) -> bool:
    return (
        gitcmd.run(
            "rev-parse", "-q", "--verify", f"{rev}^{{commit}}", cwd=repo_dir, check=False
        ).returncode
        == 0
    )


def _ensure_commit(staging: Path, sha: str, *, local_clone: Path | None = None) -> str:
    if _has_commit(staging, sha):
        return gitcmd.out("rev-parse", "--verify", f"{sha}^{{commit}}", cwd=staging)
    gitcmd.run("fetch", "-q", "origin", sha, cwd=staging, check=False)
    if _has_commit(staging, sha):
        return gitcmd.out("rev-parse", "--verify", f"{sha}^{{commit}}", cwd=staging)
    if local_clone is not None and (local_clone / ".git").exists():
        gitcmd.run("fetch", "-q", str(local_clone), sha, cwd=staging, check=False)
        if _has_commit(staging, sha):
            return gitcmd.out("rev-parse", "--verify", f"{sha}^{{commit}}", cwd=staging)
    raise VerbError("git_error", detail=f"commit {sha!r} not found in repository")


def _resolve_arm_head(
    staging: Path,
    arm_name: str,
    order_row: sqlite3.Row,
    cluster_home: Path,
) -> str:
    cid = str(order_row["cluster_id"])
    local_clone = layout.clone_dir(cid, cluster_home)
    main_pr_head = order_row["main_pr_head"]
    if isinstance(main_pr_head, str) and _SHA40.match(main_pr_head):
        try:
            return _ensure_commit(staging, main_pr_head, local_clone=local_clone)
        except VerbError:
            pass
    branch_ref = f"refs/heads/cluster/{cid}"
    remote_ref = f"refs/remotes/origin/cluster/{cid}"
    if _has_commit(staging, remote_ref):
        return gitcmd.out("rev-parse", "--verify", f"{remote_ref}^{{commit}}", cwd=staging)
    gitcmd.run(
        "fetch", "-q", "origin", f"{branch_ref}:{remote_ref}", cwd=staging, check=False
    )
    if _has_commit(staging, remote_ref):
        return gitcmd.out("rev-parse", "--verify", f"{remote_ref}^{{commit}}", cwd=staging)
    if (local_clone / ".git").exists():
        gitcmd.run(
            "fetch", "-q", str(local_clone), f"HEAD:{remote_ref}", cwd=staging, check=False
        )
        if _has_commit(staging, remote_ref):
            return gitcmd.out("rev-parse", "--verify", f"{remote_ref}^{{commit}}", cwd=staging)
    raise VerbError("git_error", detail=f"cannot resolve head commit for arm {arm_name!r}")


def _parse_numstat(text: str) -> tuple[int, int, int]:
    files = 0
    insertions = 0
    deletions = 0
    for line in text.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t", 2)
        if len(parts) < 3:
            continue
        files += 1
        if parts[0].isdigit():
            insertions += int(parts[0])
        if parts[1].isdigit():
            deletions += int(parts[1])
    return files, insertions, deletions


def _test_proof_for_arm(
    conn: sqlite3.Connection,
    order_row: sqlite3.Row,
    base_sha: str,
) -> dict[str, Any]:
    oid = str(order_row["order_id"])
    main_pr = order_row["main_pr"]
    pr_row: sqlite3.Row | None = None
    if main_pr is not None:
        pr_row = conn.execute(
            "SELECT ci_state, test_state FROM prs WHERE order_id = ? AND number = ?",
            (oid, main_pr),
        ).fetchone()
    if pr_row is None:
        pr_row = conn.execute(
            "SELECT ci_state, test_state FROM prs WHERE order_id = ? AND task_id IS NULL"
            " ORDER BY updated_at DESC, number DESC LIMIT 1",
            (oid,),
        ).fetchone()
    state = str(order_row["state"])
    ci_state = (
        pr_row["ci_state"]
        if pr_row is not None and pr_row["ci_state"] is not None
        else ("green" if state in ("ready_for_main", "merged") else None)
    )
    test_state = pr_row["test_state"] if pr_row is not None else None
    checks_passed = (
        state in ("ready_for_main", "merged")
        or (ci_state == "green" and test_state in (None, "green"))
    )
    synced = order_row["synced_main_sha"]
    main_moved = bool(synced and synced != base_sha)
    return {
        "ci_state": ci_state,
        "test_state": test_state,
        "checks_passed": bool(checks_passed),
        "main_moved": main_moved,
    }


def _create_clean_tree(staging: Path, base_sha: str, tree_dir: Path) -> None:
    """Create `tree_dir` as a clean detached checkout at `base_sha` with zero remotes,
    zero non-HEAD refs, and zero objects unreachable from `base_sha`."""
    if tree_dir.exists():
        shutil.rmtree(tree_dir)
    tree_dir.parent.mkdir(parents=True, exist_ok=True)
    # Create a temporary branch in staging at base_sha and single-branch clone with --no-tags
    # so zero arm commits/blobs/trees/refs ever enter tree/.git/objects.
    gitcmd.run("branch", "-f", "_judge_base", base_sha, cwd=staging)
    gitcmd.run(
        "clone",
        "-q",
        "--no-local",
        "--no-tags",
        "--no-hardlinks",
        "--single-branch",
        "--branch",
        "_judge_base",
        "--",
        str(staging),
        str(tree_dir),
    )
    gitcmd.run("checkout", "-q", "--detach", "HEAD", cwd=tree_dir)
    gitcmd.run("remote", "remove", "origin", cwd=tree_dir)
    refs_out = gitcmd.out("for-each-ref", "--format=%(refname)", cwd=tree_dir)
    for ref in refs_out.splitlines():
        ref = ref.strip()
        if ref:
            gitcmd.run("update-ref", "-d", ref, cwd=tree_dir)
    shutil.rmtree(tree_dir / ".git" / "logs", ignore_errors=True)
    actual = gitcmd.out("rev-parse", "--verify", "HEAD", cwd=tree_dir)
    if actual != base_sha:
        raise VerbError(
            "git_error",
            detail=f"judge tree HEAD {actual} does not match pinned base_sha {base_sha}",
        )


def build_judge_inputs(
    conn: sqlite3.Connection,
    exp_id: str,
    judgement_id: str,
    label_map: Mapping[str, str],
    *,
    cluster_home: Path | None = None,
    git_source: str | None = None,
) -> JudgeBundle:
    """Build the isolated `tree/` checkout at `base_sha` and the anonymized `inputs/`
    bundle (`brief.md`, `arm_<L>.patch`, `arm_<L>.stat`, `test_proof.json`, `manifest.json`)
    for all N arms. Updates `experiment_arms.diff_stat_json` where NULL (Decisions E3, E10)."""
    ch = layout.home_dir(cluster_home)
    with db.read(conn):
        exp = conn.execute("SELECT * FROM experiments WHERE exp_id = ?", (exp_id,)).fetchone()
        if exp is None:
            raise VerbError("unknown_experiment", exp_id=exp_id)
        arm_rows = {
            r["arm_name"]: r
            for r in conn.execute(
                "SELECT * FROM experiment_arms WHERE exp_id = ? ORDER BY arm_order, arm_name",
                (exp_id,),
            ).fetchall()
        }
        if set(label_map.values()) != set(arm_rows.keys()):
            raise VerbError("bad_args", detail="label_map does not match experiment arms")
        order_rows: dict[str, sqlite3.Row] = {}
        proof_by_label: dict[str, dict[str, Any]] = {}
        base_sha = str(exp["base_sha"])
        for label in sorted(label_map):
            arm_name = label_map[label]
            oid = str(arm_rows[arm_name]["order_id"])
            orow = conn.execute("SELECT * FROM orders WHERE order_id = ?", (oid,)).fetchone()
            if orow is None:
                raise VerbError("unknown_order", order_id=oid)
            order_rows[arm_name] = orow
            proof_by_label[label] = _test_proof_for_arm(conn, orow, base_sha)

    root = judge_root(exp_id, judgement_id, ch)
    tree_dir = root / "tree"
    inputs_dir = root / "inputs"
    if inputs_dir.exists():
        shutil.rmtree(inputs_dir)
    inputs_dir.mkdir(parents=True, exist_ok=True)

    source = _repo_source(str(exp["repo"]), git_source)
    sorted_labels = tuple(sorted(label_map))
    arm_manifest: dict[str, dict[str, Any]] = {}
    computed_stats: dict[str, dict[str, Any]] = {}

    with tempfile.TemporaryDirectory(prefix="cluster-judge-stage-") as stage_tmp:
        staging = Path(stage_tmp) / "repo"
        try:
            gitcmd.run(
                "clone", "-q", "--no-checkout", "--origin", "origin", "--", source, str(staging)
            )
            pinned = _ensure_commit(staging, base_sha)
            _create_clean_tree(staging, pinned, tree_dir)

            for label in sorted_labels:
                arm_name = label_map[label]
                orow = order_rows[arm_name]
                arm_head = _resolve_arm_head(staging, arm_name, orow, ch)
                target_base = str(orow["synced_main_sha"] or pinned)
                target_commit = _ensure_commit(staging, target_base)
                arm_base = gitcmd.out("merge-base", target_commit, arm_head, cwd=staging)

                # Pure unified diff: zero commit hashes, branch names, or author metadata
                patch_text = gitcmd.run(
                    "diff",
                    "--no-ext-diff",
                    "--no-color",
                    "--src-prefix=a/",
                    "--dst-prefix=b/",
                    f"{arm_base}..{arm_head}",
                    cwd=staging,
                ).stdout
                stat_text = gitcmd.run(
                    "diff",
                    "--no-ext-diff",
                    "--no-color",
                    "--stat",
                    f"{arm_base}..{arm_head}",
                    cwd=staging,
                ).stdout
                numstat_text = gitcmd.run(
                    "diff",
                    "--no-ext-diff",
                    "--no-color",
                    "--numstat",
                    f"{arm_base}..{arm_head}",
                    cwd=staging,
                ).stdout
                files_changed, insertions, deletions = _parse_numstat(numstat_text)

                patch_file = f"arm_{label}.patch"
                stat_file = f"arm_{label}.stat"
                patch_bytes = patch_text.encode("utf-8")
                (inputs_dir / patch_file).write_bytes(patch_bytes)
                (inputs_dir / stat_file).write_text(stat_text, encoding="utf-8")

                arm_manifest[label] = {
                    "files_changed": files_changed,
                    "insertions": insertions,
                    "deletions": deletions,
                    "patch_bytes": len(patch_bytes),
                    "patch_file": patch_file,
                    "stat_file": stat_file,
                }
                computed_stats[arm_name] = {
                    "files_changed": files_changed,
                    "insertions": insertions,
                    "deletions": deletions,
                    "head_sha": arm_head,
                }
        except gitcmd.GitError as exc:
            raise VerbError("git_error", detail=str(exc)) from exc

    total_patch_bytes = sum(entry["patch_bytes"] for entry in arm_manifest.values())
    any_over_arm = any(
        entry["patch_bytes"] > MAX_ARM_INLINE_DIFF_BYTES for entry in arm_manifest.values()
    )
    inline_diffs = (total_patch_bytes <= MAX_INLINE_DIFF_BYTES) and (not any_over_arm)

    manifest: dict[str, Any] = {
        "arms": arm_manifest,
        "total_patch_bytes": total_patch_bytes,
        "inline_diffs": inline_diffs,
    }

    (inputs_dir / "brief.md").write_text(str(exp["brief"]), encoding="utf-8")
    (inputs_dir / "test_proof.json").write_text(
        json.dumps(proof_by_label, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    (inputs_dir / "manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )

    with db.write(conn):
        for arm_name, stat_obj in computed_stats.items():
            conn.execute(
                "UPDATE experiment_arms SET diff_stat_json = ?"
                " WHERE exp_id = ? AND arm_name = ? AND diff_stat_json IS NULL",
                (json.dumps(stat_obj, sort_keys=True), exp_id, arm_name),
            )

    return JudgeBundle(
        root=root,
        tree_dir=tree_dir,
        inputs_dir=inputs_dir,
        manifest=manifest,
        test_proof=proof_by_label,
        labels=sorted_labels,
    )


# -- prompt builder (E10, E11)


def build_judge_prompt(
    judgement_id: str,
    inputs_dir: Path | str,
    manifest: Mapping[str, Any],
    labels: Sequence[str],
) -> str:
    """Build the blind cold judge prompt from anonymized `inputs/` artifacts only.
    Contains zero real arm names, order IDs, cluster IDs, vendor/model names, harness labels,
    or PR URLs."""
    inp = Path(inputs_dir)
    ordered = list(labels)
    brief = (inp / "brief.md").read_text(encoding="utf-8").strip()
    test_proof_text = (inp / "test_proof.json").read_text(encoding="utf-8").strip()
    inline = bool(manifest.get("inline_diffs", False))
    raw_arms = manifest.get("arms")
    arms_meta: Mapping[str, Any] = raw_arms if isinstance(raw_arms, Mapping) else {}

    lines: list[str] = [
        f"You are an independent blind cold judge for judgement `{judgement_id}`.",
        f"You are evaluating {len(ordered)} anonymized candidate implementations: "
        + ", ".join(f"Arm {lbl}" for lbl in ordered)
        + ".",
        "Your current working directory is a clean read-only checkout at the shared base commit.",
        "Do NOT edit files, commit, push, or inspect anything outside your working directory and "
        "the anonymized inputs directory.",
        "",
        "## Shared Brief",
        brief,
        "",
        "## Automated Verification Proof (`../inputs/test_proof.json`)",
        "```json",
        test_proof_text,
        "```",
        "",
        "## Diff Summary (`../inputs/manifest.json`)",
    ]

    for lbl in ordered:
        meta = arms_meta.get(lbl, {})
        stat_file = str(meta.get("stat_file") or f"arm_{lbl}.stat")
        patch_file = str(meta.get("patch_file") or f"arm_{lbl}.patch")
        stat_path = inp / stat_file
        stat_text = stat_path.read_text(encoding="utf-8").strip() if stat_path.is_file() else ""
        lines.append(
            f"### Arm {lbl} (`files_changed={meta.get('files_changed', 0)}`, "
            f"`+{meta.get('insertions', 0)}/-{meta.get('deletions', 0)}`, "
            f"`patch_bytes={meta.get('patch_bytes', 0)}`)"
        )
        if stat_text:
            lines.extend(["```", stat_text, "```"])
        else:
            lines.append("(empty diff)")
        if not inline:
            lines.append(
                f"Full patch file (untruncated): `{inp / patch_file}` "
                f"(relative to cwd: `../inputs/{patch_file}`)"
            )

    lines.append("")
    if inline:
        lines.append("## Candidate Unified Diffs")
        for lbl in ordered:
            meta = arms_meta.get(lbl, {})
            patch_file = str(meta.get("patch_file") or f"arm_{lbl}.patch")
            patch_text = (inp / patch_file).read_text(encoding="utf-8")
            lines.extend([
                f"### Arm {lbl} (`../inputs/{patch_file}`)",
                "```diff",
                patch_text.rstrip("\n"),
                "```",
                "",
            ])
    else:
        lines.extend([
            "## Candidate Unified Diffs (On Disk — Not Truncated)",
            "The combined or per-arm diffs exceed the inline prompt threshold. "
            "Read EVERY candidate's full, untruncated patch on disk using `Read` / `read_file` "
            "(and inspect base files in your working directory for full context) before scoring:",
        ])
        for lbl in ordered:
            meta = arms_meta.get(lbl, {})
            patch_file = str(meta.get("patch_file") or f"arm_{lbl}.patch")
            lines.append(f"- Arm {lbl}: `{inp / patch_file}` (`../inputs/{patch_file}`)")
        lines.append("")

    example_arm = {
        "scores": dict.fromkeys(RUBRIC_DIMS, 4),
        "external_bugs": [
            {
                "severity": "major",
                "file": "path/to/file.py",
                "line": 42,
                "description": "Concrete defect with input or state that fails.",
            }
        ],
        "summary": "Concise technical summary of this arm.",
    }
    schema_example = {
        "arms": {lbl: example_arm for lbl in ordered},
        "ranking": ordered,
        "winner": ordered[0],
        "rationale": "Concise comparison explaining the strict ranking and winner (or tie).",
    }

    lines.extend([
        "## Rubric & Required JSON Schema",
        "Score every arm independently on each of the 5 integer dimensions from 1 (poor) to 5 "
        "(excellent): " + ", ".join(RUBRIC_DIMS) + ".",
        "- `arms`: object keyed by EVERY anonymized label " + json.dumps(ordered) + " exactly.",
        "- `arms.<L>.scores`: all 5 rubric keys, strict integers 1..5.",
        "- `arms.<L>.external_bugs`: list of concrete defects (empty list `[]` if none); each item "
        "requires `severity` in " + json.dumps(list(SEVERITIES)) + ", non-empty `file`, positive "
        "integer `line` (or `null`), and non-empty `description`.",
        "- `arms.<L>.summary`: non-empty string.",
        f"- `ranking`: strict permutation of all {len(ordered)} labels from best to worst.",
        "- `winner`: must be `ranking[0]` or `\"tie\"`.",
        "- `rationale`: non-empty string.",
        "",
        "```json",
        json.dumps(schema_example, indent=2),
        "```",
        "",
        "## Submission",
        "Submit your judgement ONCE as one simple command, then end your turn:",
        f"- Write the JSON to `/tmp/judgement-{judgement_id}.json` and run:",
        f"  `cluster judge {judgement_id} --scores-file /tmp/judgement-{judgement_id}.json`",
        "- Or pass it inline:",
        f"  `cluster judge {judgement_id} --scores-json '<json>'`",
    ])
    return "\n".join(lines) + "\n"


# -- payload loading, validation & submission (E11)


def load_scores_payload(scores_file: str | None, scores_json: str | None) -> Any:
    """Load raw JSON judgement payload from `--scores-file` or `--scores-json`."""
    if bool(scores_file) == bool(scores_json):
        raise VerbError("bad_args", detail="give exactly one of --scores-file or --scores-json")
    if scores_file is not None:
        path = Path(scores_file)
        try:
            with path.open("rb") as fh:
                raw = fh.read(MAX_SCORES_BYTES + 1)
        except OSError as exc:
            raise VerbError(
                "bad_args", detail=f"--scores-file {scores_file!r}: {exc.strerror or exc}"
            ) from exc
        if len(raw) > MAX_SCORES_BYTES:
            raise VerbError("bad_args", detail="--scores-file exceeds 1 MiB")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise VerbError("bad_args", detail="--scores-file is not UTF-8") from exc
    else:
        assert scores_json is not None
        text = scores_json
    try:
        return json.loads(text)
    except ValueError as exc:
        raise VerbError("bad_args", detail=f"invalid JSON judgement payload: {exc}") from exc


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def validate_judgement_payload(payload: Any, expected_labels: AbstractSet[str]) -> dict[str, Any]:
    """Strictly validate an anonymized N-arm judgement payload before committing (Decision E11)."""
    if not isinstance(payload, dict):
        raise VerbError("bad_args", detail="judgement payload must be a JSON object")

    required_top = ("arms", "ranking", "winner", "rationale")
    missing_top = [k for k in required_top if k not in payload]
    if missing_top:
        raise VerbError(
            "bad_args", detail=f"missing required keys: {', '.join(missing_top)}"
        )

    rationale = payload["rationale"]
    if not isinstance(rationale, str) or not rationale.strip():
        raise VerbError("bad_args", detail="rationale must be a non-empty string")

    arms = payload["arms"]
    if not isinstance(arms, dict):
        raise VerbError("bad_args", detail="arms must be an object keyed by anonymized labels")
    if set(arms.keys()) != set(expected_labels):
        missing = sorted(set(expected_labels) - set(arms.keys()))
        extra = sorted(set(arms.keys()) - set(expected_labels))
        parts = []
        if missing:
            parts.append(f"missing labels {missing}")
        if extra:
            parts.append(f"unexpected labels {extra}")
        raise VerbError("bad_args", detail="arms keys must match expected labels exactly: "
                        + "; ".join(parts))

    for label in sorted(expected_labels):
        entry = arms[label]
        if not isinstance(entry, dict):
            raise VerbError("bad_args", detail=f"arms.{label} must be an object")

        scores = entry.get("scores")
        if not isinstance(scores, dict):
            raise VerbError("bad_args", detail=f"arms.{label}.scores must be an object")
        if set(scores.keys()) != set(RUBRIC_DIMS):
            raise VerbError(
                "bad_args",
                detail=f"arms.{label}.scores must contain exactly {list(RUBRIC_DIMS)}",
            )
        for dim in RUBRIC_DIMS:
            val = scores[dim]
            if not _is_strict_int(val) or not (1 <= val <= 5):
                raise VerbError(
                    "bad_args",
                    detail=f"arms.{label}.scores.{dim} must be an integer in 1..5 (got {val!r})",
                )

        bugs = entry.get("external_bugs")
        if not isinstance(bugs, list):
            raise VerbError("bad_args", detail=f"arms.{label}.external_bugs must be a list")
        for idx, bug in enumerate(bugs):
            if not isinstance(bug, dict):
                raise VerbError(
                    "bad_args", detail=f"arms.{label}.external_bugs[{idx}] must be an object"
                )
            sev = bug.get("severity")
            if not isinstance(sev, str) or sev not in SEVERITIES:
                raise VerbError(
                    "bad_args",
                    detail=f"arms.{label}.external_bugs[{idx}].severity must be one of "
                    f"{list(SEVERITIES)}",
                )
            fpath = bug.get("file")
            if not isinstance(fpath, str) or not fpath.strip():
                raise VerbError(
                    "bad_args",
                    detail=f"arms.{label}.external_bugs[{idx}].file must be a non-empty string",
                )
            if "line" not in bug:
                raise VerbError(
                    "bad_args",
                    detail=f"arms.{label}.external_bugs[{idx}].line is required "
                    "(positive integer or null)",
                )
            line = bug["line"]
            if line is not None and (not _is_strict_int(line) or line <= 0):
                raise VerbError(
                    "bad_args",
                    detail=f"arms.{label}.external_bugs[{idx}].line must be a positive integer "
                    "or null",
                )
            desc = bug.get("description")
            if not isinstance(desc, str) or not desc.strip():
                raise VerbError(
                    "bad_args",
                    detail=f"arms.{label}.external_bugs[{idx}].description must be a non-empty "
                    "string",
                )

        summary = entry.get("summary")
        if not isinstance(summary, str) or not summary.strip():
            raise VerbError(
                "bad_args", detail=f"arms.{label}.summary must be a non-empty string"
            )

    ranking = payload["ranking"]
    if not isinstance(ranking, list) or not all(isinstance(x, str) for x in ranking):
        raise VerbError("bad_args", detail="ranking must be a list of anonymized labels")
    if len(ranking) != len(expected_labels) or len(set(ranking)) != len(expected_labels):
        raise VerbError(
            "bad_args",
            detail="ranking must be a strict permutation of all anonymized labels "
            "(no duplicates or omissions)",
        )
    if set(ranking) != set(expected_labels):
        raise VerbError("bad_args", detail="ranking contains unknown labels")

    winner = payload["winner"]
    if not isinstance(winner, str) or winner not in (ranking[0], "tie"):
        raise VerbError(
            "bad_args",
            detail=f"winner must be ranking[0] ({ranking[0]!r}) or 'tie' (got {winner!r})",
        )

    return payload


def submit_judgement(
    conn: sqlite3.Connection,
    caller: Caller,
    judgement_id: str,
    payload: Any,
    *,
    now: float | None = None,
) -> dict[str, Any]:
    """Validate, de-anonymize, and commit one blind judge verdict inside the caller's write
    transaction (Decision E11)."""
    ts = db.now() if now is None else now
    if caller.role != "reviewer":
        raise VerbError("role_refused", role=caller.role, verb="judge", allowed=["reviewer"])

    row = conn.execute(
        "SELECT * FROM experiment_judgements WHERE judgement_id = ?", (judgement_id,)
    ).fetchone()
    if row is None:
        raise VerbError("unknown_judgement", judgement_id=judgement_id)
    if not caller.session_id or row["session_id"] != caller.session_id:
        raise VerbError(
            "role_refused",
            judgement_id=judgement_id,
            detail="only the reviewer session assigned to this judgement may submit it",
        )
    if row["state"] != "running":
        raise VerbError("state_changed", judgement_id=judgement_id, state=row["state"])

    label_map: dict[str, str] = json.loads(row["label_map_json"])
    validated = validate_judgement_payload(payload, set(label_map.keys()))

    mapped_arms: dict[str, Any] = {}
    for label, entry in validated["arms"].items():
        real_arm = label_map[label]
        mapped_arms[real_arm] = {
            "label": label,
            "scores": {dim: entry["scores"][dim] for dim in RUBRIC_DIMS},
            "external_bugs": [
                {
                    "severity": b["severity"],
                    "file": b["file"].strip(),
                    "line": b.get("line"),
                    "description": b["description"].strip(),
                }
                for b in entry["external_bugs"]
            ],
            "summary": entry["summary"].strip(),
        }
    mapped_ranking = [label_map[lbl] for lbl in validated["ranking"]]
    raw_winner = validated["winner"]
    mapped_winner = "tie" if raw_winner == "tie" else label_map[raw_winner]
    scores_obj = {
        "arms": mapped_arms,
        "rationale": validated["rationale"].strip(),
    }

    machines.move_judgement(
        conn,
        judgement_id,
        "running",
        "completed",
        set_cols={
            "winner_arm": mapped_winner,
            "ranking_json": json.dumps(mapped_ranking),
            "scores_json": json.dumps(scores_obj, sort_keys=True),
            "raw_json": json.dumps(validated, sort_keys=True),
            "completed_at": ts,
        },
        ts=ts,
    )

    exp_id = str(row["exp_id"])
    exp = conn.execute(
        "SELECT project, state FROM experiments WHERE exp_id = ?", (exp_id,)
    ).fetchone()
    if exp is not None and exp["state"] == "judging":
        machines.move_experiment(
            conn, exp_id, "judging", "running", reason="judgement_completed", ts=ts
        )
    events.append(
        conn,
        "experiment_judged",
        project=exp["project"] if exp is not None else None,
        ts=ts,
        exp_id=exp_id,
        judgement_id=judgement_id,
        session_id=caller.session_id,
        judge_vendor=row["judge_vendor"],
        judge_model=row["judge_model"],
        winner_arm=mapped_winner,
        ranking=mapped_ranking,
    )
    return {
        "ok": True,
        "contract": CONTRACT,
        "judgement_id": judgement_id,
        "next": "end your turn",
    }


# -- synchronous blind judge runner (E10, E12)


SpawnJudge = Callable[..., sqlite3.Row]
WaitJudge = Callable[..., str]
StopJudge = Callable[..., Any]


def _default_spawn(
    conn: sqlite3.Connection,
    *,
    session_row: sqlite3.Row,
    vendor: vendors.Vendor,
    bundle: harness.Bundle,
    branch: str,
    prompt_text: str,
    tree_dir: Path,
    exp_id: str,
    cluster_bin: str,
    cluster_home: Path,
    env: Mapping[str, str] | None,
) -> sqlite3.Row:
    sid = str(session_row["session_id"])
    base = sessions._base_env(env)
    if not vendor.available(base):
        sessions._lose(conn, sid, sessions.CliMissing.code, home=cluster_home)
        raise sessions.CliMissing(f"{vendor.cli} is not on PATH", session_id=sid)

    resolved_bin = exe.resolve_cluster_bin(cluster_bin, path=base.get("PATH"))
    ctx = harness.SessionContext(
        role="reviewer",
        session_id=sid,
        cluster_home=str(cluster_home),
        home=str(Path.home()),
        branch=branch,
        settings_path=str(session_row["settings_path"]),
        cluster_bin=resolved_bin,
        model=session_row["model"],
        effort=session_row["effort"],
        allow_subcluster=False,
    )
    composed = vendor.compose(bundle, "reviewer", ctx)
    composed.write()
    # Record deterministic vendor transcript paths (agy, codex) upfront so first-tool-call
    # submissions never lose usage accounting before PostToolUse/Stop fires.
    composed_transcript = composed.settings.get("transcript")
    if isinstance(composed_transcript, str) and composed_transcript.startswith("/"):
        with db.write(conn):
            conn.execute(
                "UPDATE sessions SET transcript_path = ? WHERE session_id = ?"
                " AND transcript_path IS NULL",
                (composed_transcript, sid),
            )
    vendor.trust(conn, exp_id, [tree_dir], home=cluster_home)

    if len(prompt_text.encode("utf-8")) <= sessions.PROMPT_ARGV_LIMIT:
        prompt_arg = prompt_text
    else:
        prompt_file = tree_dir.parent / "inputs" / "prompt.md"
        prompt_file.write_text(prompt_text, encoding="utf-8")
        prompt_arg = (
            f"Your full instructions are in {prompt_file}: read that whole file first and "
            "follow it exactly as if it were this message."
        )

    short: str | None = None
    try:
        short = vendor.start(
            str(session_row["name"]), composed, prompt_arg, cwd=str(tree_dir), env=base
        )
        entry = sessions._wait_appear(vendor, short, base, sessions.APPEAR_WAIT_S)
        if entry is None:
            raise sessions.StartFailed(f"judge session {short} never appeared in the roster")
    except sessions.StartFailed as exc:
        gone = sessions._finish_off(
            conn,
            sid,
            exc.code,
            shorts=[short] if short else None,
            env=base,
            home=cluster_home,
            detail=exc.detail[:300],
        )
        exc.fields.update(session_id=sid, abandoned=not gone)
        raise

    return sessions._record_ids(conn, sid, entry)


def _default_wait(
    conn: sqlite3.Connection,
    *,
    judgement_id: str,
    session_id: str,
    timeout: float,
    poll: float,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
) -> str:
    deadline = clock() + timeout
    grace_deadline: float | None = None
    while True:
        with db.read(conn):
            jrow = conn.execute(
                "SELECT state FROM experiment_judgements WHERE judgement_id = ?",
                (judgement_id,),
            ).fetchone()
            srow = conn.execute(
                "SELECT state, transcript_path FROM sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
        jstate = str(jrow["state"]) if jrow is not None else "failed"
        if jstate == "failed":
            return "failed"
        if jstate == "completed":
            # If the judge submitted on its very first tool call, PostToolUse/Stop may not have
            # populated `transcript_path` yet: wait briefly so usage is never dropped on teardown.
            if (
                srow is None
                or srow["transcript_path"]
                or srow["state"] in (*sessions.TERMINAL, "idle", "parked")
            ):
                return "completed"
            now_mono = clock()
            if grace_deadline is None:
                grace_deadline = min(deadline, now_mono + TRANSCRIPT_GRACE_S)
            grace_rem = grace_deadline - now_mono
            if grace_rem <= 0:
                return "completed"
            sleep(min(poll, 0.25, grace_rem))
            continue
        if srow is not None and srow["state"] in sessions.TERMINAL:
            return "session_ended"
        if srow is not None and srow["state"] in ("idle", "parked"):
            return "session_idle"
        remaining = deadline - clock()
        if remaining <= 0:
            return "timeout"
        sleep(min(poll, remaining))


def _backfill_claude_transcript_path(
    conn: sqlite3.Connection,
    session_id: str,
    env: Mapping[str, str] | None,
) -> None:
    """Best-effort fallback when a Claude judge session is torn down before PostToolUse/Stop
    recorded `transcript_path`: locate `<claude config>/projects/<cwd-key>/<claude_id>.jsonl`."""
    with db.read(conn):
        row = conn.execute(
            "SELECT vendor, claude_session_id, cwd, transcript_path FROM sessions"
            " WHERE session_id = ?",
            (session_id,),
        ).fetchone()
    if (
        row is None
        or row["transcript_path"]
        or (row["vendor"] or vendors.DEFAULT) != "claude"
        or not row["claude_session_id"]
        or not row["cwd"]
    ):
        return
    base = os.environ if env is None else env
    cfg_raw = base.get("CLAUDE_CONFIG_DIR")
    cfg_dir = Path(cfg_raw).expanduser() if cfg_raw else Path.home() / ".claude"
    cwd_key = re.sub(r"[^A-Za-z0-9]", "-", str(row["cwd"]))
    candidate = cfg_dir / "projects" / cwd_key / f"{row['claude_session_id']}.jsonl"
    if not candidate.is_file():
        matches = sorted((cfg_dir / "projects").glob(f"*/{row['claude_session_id']}.jsonl"))
        if not matches:
            return
        candidate = matches[0]
    with db.write(conn):
        conn.execute(
            "UPDATE sessions SET transcript_path = ? WHERE session_id = ?"
            " AND transcript_path IS NULL",
            (str(candidate), session_id),
        )


def _default_stop(
    conn: sqlite3.Connection,
    *,
    session_id: str,
    env: Mapping[str, str] | None,
    cluster_home: Path,
) -> None:
    try:
        sessions.stop(conn, session_id, end=True, remove=True, env=env, home=cluster_home)
    except (sessions.SessionError, roster.RosterError):
        with db.write(conn):
            row = conn.execute(
                "SELECT state FROM sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
            if row is not None and row["state"] not in sessions.TERMINAL:
                machines.move_session(
                    conn, session_id, row["state"], "ended", fields={"reason": "judge_cleanup"}
                )
        sessions.count_final_usage(conn, session_id, home=cluster_home)


def _fail_judgement_if_open(
    conn: sqlite3.Connection,
    judgement_id: str,
    error_msg: str,
    ts: float,
) -> None:
    with db.write(conn):
        jrow = conn.execute(
            "SELECT state FROM experiment_judgements WHERE judgement_id = ?", (judgement_id,)
        ).fetchone()
        if jrow is not None and jrow["state"] in ("pending", "running"):
            machines.move_judgement(
                conn,
                judgement_id,
                jrow["state"],
                "failed",
                set_cols={"error": error_msg[:1000], "completed_at": ts},
                ts=ts,
            )


def _restore_experiment_running(conn: sqlite3.Connection, exp_id: str, ts: float) -> None:
    with db.write(conn):
        exp = conn.execute(
            "SELECT state FROM experiments WHERE exp_id = ?", (exp_id,)
        ).fetchone()
        if exp is not None and exp["state"] == "judging":
            machines.move_experiment(
                conn, exp_id, "judging", "running", reason="judge_finished", ts=ts
            )


def run_judge(
    conn: sqlite3.Connection,
    exp_id: str,
    *,
    vendor: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    seed: int | None = None,
    timeout: float = DEFAULT_JUDGE_TIMEOUT_S,
    poll: float = DEFAULT_POLL_S,
    bundle: str | None = None,
    cluster_bin: str | None = None,
    cluster_home: Path | None = None,
    git_source: str | None = None,
    env: Mapping[str, str] | None = None,
    spawn_fn: SpawnJudge | None = None,
    wait_fn: WaitJudge | None = None,
    stop_fn: StopJudge | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    now: float | None = None,
) -> dict[str, Any]:
    """Run one synchronous blind N-arm judgement for `exp_id` (Decisions E3, E10, E11, E12)."""
    if isinstance(timeout, bool) or not isinstance(timeout, int | float) or timeout <= 0:
        raise VerbError("bad_args", detail="timeout must be a positive number of seconds")
    if isinstance(poll, bool) or not isinstance(poll, int | float) or poll <= 0:
        raise VerbError("bad_args", detail="poll must be a positive number of seconds")

    ch = layout.home_dir(cluster_home)
    ts = db.now() if now is None else now
    v = vendors.get(vendor or vendors.DEFAULT)
    effort_why = vendors.effort_refusal(v, effort)
    if effort_why:
        raise VerbError("bad_args", detail=effort_why)
    if model is not None and not v.check_model(model):
        raise VerbError("bad_args", detail=f"bad model name {model!r}")

    bundle_ref = bundle or harness.DEFAULT_REF
    try:
        loaded_bundle = harness.load(harness.bundle_dir(ch, bundle_ref))
    except harness.BundleError as exc:
        raise VerbError("bad_bundle", detail="; ".join(exc.errors)) from exc

    role_spec = loaded_bundle.roles["reviewer"]
    eff_model = model or v.role_model(role_spec["model"])
    eff_effort = effort or role_spec["effort"]
    if eff_effort not in v.efforts and v.efforts:
        eff_effort = v.efforts[0]

    with db.read(conn):
        exp = conn.execute("SELECT * FROM experiments WHERE exp_id = ?", (exp_id,)).fetchone()
        if exp is None:
            raise VerbError("unknown_experiment", exp_id=exp_id)
        if exp["state"] != "running":
            raise VerbError(
                "invalid_state",
                exp_id=exp_id,
                state=exp["state"],
                accepts=["running"],
            )
        arm_rows = conn.execute(
            "SELECT arm_name FROM experiment_arms WHERE exp_id = ? ORDER BY arm_order, arm_name",
            (exp_id,),
        ).fetchall()
    arm_names = [str(r["arm_name"]) for r in arm_rows]
    used_seed, label_map = build_label_map(arm_names, seed=seed)

    search_path = (env if env is not None else os.environ).get("PATH")
    if spawn_fn is None:
        resolved_cluster_bin = exe.resolve_cluster_bin(cluster_bin, path=search_path)
    elif cluster_bin is not None:
        resolved_cluster_bin = cluster_bin
    else:
        try:
            resolved_cluster_bin = exe.resolve_cluster_bin(None, path=search_path)
        except VerbError:
            resolved_cluster_bin = "cluster"

    judgement_id = ids.new_id("judgement")
    judge_cid = ids.new_id("cluster")
    sid = ids.new_id("session")
    branch = judge_branch(judge_cid, exp_id, judgement_id)

    with db.write(conn):
        conn.execute(
            "INSERT INTO experiment_judgements (judgement_id, exp_id, session_id, judge_vendor,"
            " judge_model, judge_effort, seed, label_map_json, state, created_at)"
            " VALUES (?, ?, NULL, ?, ?, ?, ?, ?, 'pending', ?)",
            (
                judgement_id,
                exp_id,
                v.name,
                eff_model,
                eff_effort,
                used_seed,
                json.dumps(label_map, sort_keys=True),
                ts,
            ),
        )

    tree_dir = judge_root(exp_id, judgement_id, ch) / "tree"
    session_inserted = False
    try:
        jbundle = build_judge_inputs(
            conn, exp_id, judgement_id, label_map, cluster_home=ch, git_source=git_source
        )
        tree_dir = jbundle.tree_dir
        prompt_text = build_judge_prompt(
            judgement_id, jbundle.inputs_dir, jbundle.manifest, jbundle.labels
        )

        settings_file = jbundle.root / "settings" / f"{sid}.json"
        sess_name = f"{judge_cid}-reviewer-judge-{judgement_id}"
        with db.write(conn):
            conn.execute(
                "INSERT INTO sessions (session_id, name, order_id, task_id, role,"
                " parent_session_id, cwd, settings_path, state, bundle, model, effort,"
                " vendor, created_at)"
                " VALUES (?, ?, ?, NULL, 'reviewer', NULL, ?, ?, 'spawning', ?, ?, ?, ?, ?)",
                (
                    sid,
                    sess_name,
                    exp_id,  # Decision E12: isolate judge spend from every arm order_id
                    str(tree_dir),
                    str(settings_file),
                    loaded_bundle.ref,
                    eff_model,
                    eff_effort,
                    v.name,
                    ts,
                ),
            )
            events.append(
                conn,
                "session",
                project=exp["project"],
                order_id=exp_id,
                ts=ts,
                session_id=sid,
                role="reviewer",
                task_id=None,
                parent_session_id=None,
                state="spawning",
                model=eff_model,
                transcript_path=None,
            )
            machines.move_experiment(conn, exp_id, "running", "judging", reason="judge", ts=ts)
            machines.move_judgement(
                conn,
                judgement_id,
                "pending",
                "running",
                set_cols={"session_id": sid},
                ts=ts,
            )
            sess_row = sessions.session_row(conn, sid)
        session_inserted = True

        spawner = _default_spawn if spawn_fn is None else spawn_fn
        spawner(
            conn,
            session_row=sess_row,
            vendor=v,
            bundle=loaded_bundle,
            branch=branch,
            prompt_text=prompt_text,
            tree_dir=tree_dir,
            exp_id=exp_id,
            cluster_bin=resolved_cluster_bin,
            cluster_home=ch,
            env=env,
        )

        waiter = _default_wait if wait_fn is None else wait_fn
        outcome = waiter(
            conn,
            judgement_id=judgement_id,
            session_id=sid,
            timeout=float(timeout),
            poll=float(poll),
            sleep=sleep,
            clock=clock,
        )

        end_ts = db.now() if now is None else now
        if outcome == "timeout":
            _fail_judgement_if_open(
                conn, judgement_id, f"judge timed out after {timeout:g}s", end_ts
            )
        elif outcome == "session_ended":
            _fail_judgement_if_open(
                conn, judgement_id, "judge session ended without submitting judgement", end_ts
            )
        elif outcome == "session_idle":
            _fail_judgement_if_open(
                conn,
                judgement_id,
                "judge session finished its turn without submitting judgement",
                end_ts,
            )
        elif outcome != "completed":
            _fail_judgement_if_open(
                conn, judgement_id, f"judge exited with outcome {outcome!r}", end_ts
            )
    except BaseException as exc:
        err_ts = db.now() if now is None else now
        _fail_judgement_if_open(conn, judgement_id, str(exc) or type(exc).__name__, err_ts)
        raise
    finally:
        cleanup_ts = db.now() if now is None else now
        cleanup_err: BaseException | None = None
        if session_inserted:
            stopper = _default_stop if stop_fn is None else stop_fn
            try:
                stopper(conn, session_id=sid, env=env, cluster_home=ch)
            except BaseException as exc:  # noqa: BLE001 - ensure remaining teardown still runs
                cleanup_err = exc
            try:
                _backfill_claude_transcript_path(conn, sid, env)
                sessions.record_usage(conn, sid, home=ch)
            except Exception:  # noqa: BLE001 - best effort usage count on teardown
                pass
            try:
                with db.write(conn):
                    cur_s = conn.execute(
                        "SELECT state FROM sessions WHERE session_id = ?", (sid,)
                    ).fetchone()
                    if cur_s is not None and cur_s["state"] not in sessions.TERMINAL:
                        machines.move_session(
                            conn,
                            sid,
                            cur_s["state"],
                            "ended",
                            fields={"reason": "judge_cleanup"},
                            now=cleanup_ts,
                        )
            except Exception as exc:  # noqa: BLE001 - keep running untrust/restore/rmtree
                if cleanup_err is None:
                    cleanup_err = exc
            try:
                v.untrust(conn, exp_id, [tree_dir], home=ch)
            except Exception:  # noqa: BLE001 - best effort untrust
                pass
            try:
                _restore_experiment_running(conn, exp_id, cleanup_ts)
            except Exception as exc:  # noqa: BLE001 - still remove tree_dir below
                if cleanup_err is None:
                    cleanup_err = exc
        if tree_dir.exists():
            shutil.rmtree(tree_dir, ignore_errors=True)
        if cleanup_err is not None and sys.exc_info()[0] is None:
            raise cleanup_err

    with db.read(conn):
        final = conn.execute(
            "SELECT * FROM experiment_judgements WHERE judgement_id = ?", (judgement_id,)
        ).fetchone()
        final_sess = conn.execute(
            "SELECT usage FROM sessions WHERE session_id = ?", (sid,)
        ).fetchone()

    assert final is not None
    if final["state"] != "completed":
        err_code = "judge_timeout" if "timed out" in str(final["error"] or "") else "judge_failed"
        raise VerbError(
            err_code,
            exp_id=exp_id,
            judgement_id=judgement_id,
            session_id=sid,
            state=final["state"],
            detail=str(final["error"] or "judgement did not complete"),
        )

    return {
        "ok": True,
        "contract": CONTRACT,
        "exp_id": exp_id,
        "judgement_id": judgement_id,
        "session_id": sid,
        "state": "completed",
        "judge_vendor": final["judge_vendor"],
        "judge_model": final["judge_model"],
        "judge_effort": final["judge_effort"],
        "seed": final["seed"],
        "label_map": json.loads(final["label_map_json"]),
        "winner_arm": final["winner_arm"],
        "ranking": json.loads(final["ranking_json"]) if final["ranking_json"] else None,
        "scores": json.loads(final["scores_json"]) if final["scores_json"] else None,
        "inline_diffs": jbundle.manifest["inline_diffs"],
        "usage": json.loads(final_sess["usage"]) if final_sess and final_sess["usage"] else None,
    }


# -- CLI (`cluster exp judge <exp_id> ...`)


def _positive_float(value: str) -> float:
    try:
        n = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a number: {value!r}") from None
    if not (0 < n <= 7 * 24 * 3600):
        raise argparse.ArgumentTypeError(f"{value} must be between 0 and 604800 seconds")
    return n


def _judge_parser() -> client_verbs.Parser:
    p = client_verbs.Parser(
        prog="cluster exp judge",
        description="run a synchronous blind cold judge across all N arms of an experiment",
    )
    p.add_argument("exp_id", help="experiment id")
    p.add_argument("--vendor", default=None, help="judge session vendor (default: claude)")
    p.add_argument("--model", default=None, help="judge model override")
    p.add_argument("--effort", default=None, help="judge effort override")
    p.add_argument("--seed", type=int, default=None, help="deterministic shuffle seed")
    p.add_argument(
        "--timeout",
        type=_positive_float,
        default=DEFAULT_JUDGE_TIMEOUT_S,
        help="timeout in seconds (default: 1800)",
    )
    p.add_argument("--bundle", default=None, help="harness bundle ref (default: default@1)")
    p.add_argument(
        "--git-source",
        dest="git_source",
        default=None,
        help="override repository URL or local path",
    )
    p.add_argument("--json", action="store_true", help="print one JSON object on one line")
    return p


def judge_verb(argv: list[str]) -> int:
    """`cluster exp judge <exp_id> [--vendor <v>] [--model <m>] [--effort <e>] [--seed <n>]
    [--timeout <sec>] [--json]`"""
    as_json = "--json" in argv
    try:
        ns = _judge_parser().parse_args(argv)
    except client_verbs.ArgsError as exc:
        boundary.emit({"ok": False, "error": "bad_args", "detail": str(exc)}, as_json)
        return boundary.BAD_ARGS
    except SystemExit as exc:
        return int(exc.code or 0)

    def body() -> dict[str, Any]:
        conn = db.connect()
        try:
            return run_judge(
                conn,
                ns.exp_id,
                vendor=ns.vendor,
                model=ns.model,
                effort=ns.effort,
                seed=ns.seed,
                timeout=ns.timeout,
                bundle=ns.bundle,
                cluster_home=home.cluster_home(),
                git_source=ns.git_source,
            )
        finally:
            conn.close()

    return boundary.guarded(body, ns.json)


#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
