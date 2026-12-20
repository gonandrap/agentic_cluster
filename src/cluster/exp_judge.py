# cluster hook protocol 1
"""Synchronous N-arm blind cold judge (`cluster exp judge`) and `cluster judge` verb

Implements Decisions E3, E10, E11, and E12 (`docs/decisions/experiments.md`):
- Isolated detached `base_sha` checkout (`tree/`) with `origin` removed and all non-HEAD refs
  deleted, plus read-only anonymized artifacts (`inputs/`): `brief.md`, `arm_<L>.patch`,
  `arm_<L>.stat`, `test_proof.json`, and `manifest.json` (with size guard for large diffs).
- Deterministic (`--seed <n>`) or CSPRNG shuffling into `experiment_judgements.label_map_json`.
- Synchronous CLI runner reusing `role = "reviewer"` (`allow_subcluster = False`) and
  `sessions.order_id = exp_id` (judge cost completely isolated from arm `order_cost()`).
- `verb_calls`-authenticated `submit_judgement()` with strict N-arm rubric, external bug, and
  permutation ranking validation, mapping labels back to real arm names before committing.
"""

import argparse
import errno
import json
import math
import os
import posixpath
import random
import re
import secrets
import shutil
import sqlite3
import stat
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NoReturn

from . import (
    CONTRACT,
    boundary,
    clones,
    db,
    events,
    exe,
    experiments,
    gitcmd,
    harness,
    ids,
    integrity,
    layout,
    machines,
    orders,
    prepush,
    prices,
    roster,
    sessions,
    status,
    telemetry,
    vendors,
)
from .errors import StateChanged, VerbError
from .identity import Caller

#: Inline diff size guard (Decision E10): keep prompt lean when exceeded
MAX_INLINE_DIFF_BYTES = 256 * 1024
MAX_INLINE_ARM_DIFF_BYTES = 128 * 1024
#: Maximum size of a `--scores-file` or `--scores-json` judgement payload (1 MiB)
MAX_SCORES_FILE_BYTES = 1024 * 1024
_TMP_ROOTS = ("/tmp", "/var/tmp", "/dev/shm")

RUBRIC_DIMS = ("correctness", "completeness", "architecture", "tests", "diff_hygiene")
BUG_SEVERITIES = ("blocker", "major", "minor")
_SEVERITY_RANK = {sev: idx for idx, sev in enumerate(BUG_SEVERITIES)}
MAX_PERMUTATIONS = 10
DEFAULT_TIMEOUT_S = 900.0
POLL_INTERVAL_S = 0.5
IDLE_GRACE_S = 5.0
TRANSCRIPT_GRACE_S = 5.0

_SHA = re.compile(r"^[0-9a-f]{40}$")
_STRIP_HEADER_LINE = re.compile(
    r"^(?:From [0-9a-f]{7,40}\b|From:|Author:|AuthorDate:|Commit:|CommitDate:|Date:|Subject:"
    r"|commit [0-9a-f]{7,40}\b)"
)


# -- anonymized labels & shuffling


def arm_labels(count: int) -> list[str]:
    """Generate `count` anonymized arm labels: `A..Z` for up to 26 arms, `A1..` when `N > 26`"""
    if count < 2:
        raise VerbError("bad_args", detail="an experiment needs at least 2 arms to judge")
    if count <= 26:
        return [chr(ord("A") + i) for i in range(count)]
    return [f"A{i + 1}" for i in range(count)]


def shuffle_arms(arm_names: Sequence[str], *,
                 seed: int | None = None) -> tuple[int, dict[str, str]]:
    """Shuffle `arm_names` deterministically from `seed` (or CSPRNG when None) into
    `{label: arm_name}`"""
    if seed is None:
        resolved = secrets.randbelow(2**31)
    elif isinstance(seed, bool) or not isinstance(seed, int):
        raise VerbError("bad_args", detail="seed must be an integer")
    else:
        resolved = seed
    labels = arm_labels(len(arm_names))
    order = list(arm_names)
    random.Random(resolved).shuffle(order)
    return resolved, dict(zip(labels, order, strict=True))


def _plan_pass_label_maps(
    arm_names: Sequence[str],
    pass_seeds: Sequence[int],
    *,
    max_retries: int = 32,
) -> list[dict[str, str]]:
    """Plan `{label: arm_name}` mappings across `pass_seeds`.

    For the 2-arm x 2-pass panel, guarantees reversed labels (`A/B` then `B/A`) regardless of
    seed. For all other shapes, deterministically retries colliding seeds while unseen
    permutations remain.
    """
    n = len(arm_names)
    if n < 2:
        raise VerbError("bad_args", detail="an experiment needs at least 2 arms to judge")
    if n == 2 and len(pass_seeds) == 2:
        _, lm1 = shuffle_arms(arm_names, seed=pass_seeds[0])
        lm2 = {"A": lm1["B"], "B": lm1["A"]}
        return [lm1, lm2]

    max_unique = math.factorial(n) if n <= 10 else None
    seen: set[tuple[tuple[str, str], ...]] = set()
    planned: list[dict[str, str]] = []
    for base_seed in pass_seeds:
        _, chosen = shuffle_arms(arm_names, seed=base_seed)
        sig = tuple(chosen.items())
        if sig in seen and (max_unique is None or len(seen) < max_unique):
            for attempt in range(1, max_retries + 1):
                _, cand = shuffle_arms(arm_names, seed=base_seed + attempt * 1000003)
                cand_sig = tuple(cand.items())
                if cand_sig not in seen:
                    chosen = cand
                    sig = cand_sig
                    break
        seen.add(sig)
        planned.append(chosen)
    return planned


# -- paths & identity helpers


def judge_dir(exp_id: str, judgement_id: str, home: Path | None = None) -> Path:
    return layout.home_dir(home) / "experiments" / exp_id / "judge" / judgement_id


def judge_branch(cluster_id: str, exp_id: str, judgement_id: str) -> str:
    return f"judge/{cluster_id}/{exp_id}/{judgement_id}"


# -- workspace & anonymized diff bundle


@dataclass(frozen=True)
class JudgeWorkspace:
    root: Path
    tree: Path
    inputs: Path
    manifest: dict[str, Any]
    test_proof: dict[str, dict[str, Any]]
    patches: dict[str, str]
    stats: dict[str, str]


def _sanitize_patch(raw: str) -> str:
    """Keep pure unified diff content; strip any commit/branch/author preamble lines"""
    lines = raw.splitlines(keepends=True)
    out: list[str] = []
    seen_diff = False
    for line in lines:
        if line.startswith("diff --git "):
            seen_diff = True
        if not seen_diff and _STRIP_HEADER_LINE.match(line):
            continue
        out.append(line)
    return "".join(out)


def _parse_numstat(numstat: str) -> tuple[int, int, int]:
    files_changed = 0
    insertions = 0
    deletions = 0
    for line in numstat.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t", 2)
        if len(parts) < 3:
            continue
        files_changed += 1
        if parts[0].isdigit():
            insertions += int(parts[0])
        if parts[1].isdigit():
            deletions += int(parts[1])
    return files_changed, insertions, deletions


def _has_commit(repo: Path, rev: str) -> bool:
    return gitcmd.run("rev-parse", "-q", "--verify", f"{rev}^{{commit}}",
                      cwd=repo, check=False).returncode == 0


def _resolve_commit(repo: Path, rev: str) -> str | None:
    p = gitcmd.run("rev-parse", "-q", "--verify", f"{rev}^{{commit}}", cwd=repo, check=False)
    if p.returncode != 0:
        return None
    sha = p.stdout.strip()
    return sha if _SHA.match(sha) else None


def _pick_source_for_base(conn: sqlite3.Connection, exp: sqlite3.Row, arms: Sequence[sqlite3.Row],
                          repo_source: str | None, home: Path | None) -> str:
    """Prefer an existing local arm clone carrying `base_sha`, else the configured repo source"""
    if repo_source is not None:
        return repo_source
    base_sha = str(exp["base_sha"])
    for arm in arms:
        order = conn.execute(
            "SELECT cluster_id FROM orders WHERE order_id = ?", (arm["order_id"],)
        ).fetchone()
        if order is None:
            continue
        clone = layout.clone_dir(str(order["cluster_id"]), home)
        if (clone / ".git").is_dir() and _has_commit(clone, base_sha):
            return str(clone)
    return experiments._repo_source(str(exp["repo"]), None)


def _fetch_only_base_commit(tree: Path, base_sha: str, source: str, default_branch: str) -> None:
    """Populate `tree` with ONLY `base_sha` (shallow fetch) so zero arm commits or blobs enter
    `tree/.git/objects`."""
    gitcmd.run("init", "-q", str(tree))
    gitcmd.run("remote", "add", "origin", source, cwd=tree)
    # Direct shallow fetch of exact SHA (fast path on remotes that allow SHA wants)
    direct = gitcmd.run("fetch", "-q", "--no-tags", "--depth=1", "origin", base_sha,
                        cwd=tree, check=False)
    if direct.returncode == 0 and _has_commit(tree, base_sha):
        return
    # Fallback for local/file remotes without uploadpack.allowAnySHA1InWant: stage a
    # throwaway single-ref bare repo pointing solely at base_sha, then shallow-fetch that ref.
    with tempfile.TemporaryDirectory(prefix="cluster-judge-base-") as tmp:
        stage = Path(tmp) / "stage"
        bare = Path(tmp) / "only-base.git"
        gitcmd.run("init", "-q", str(stage))
        gitcmd.run("remote", "add", "origin", source, cwd=stage)
        got = gitcmd.run("fetch", "-q", "--no-tags", "origin", base_sha, cwd=stage, check=False)
        if got.returncode != 0 or not _has_commit(stage, base_sha):
            gitcmd.run("fetch", "-q", "--no-tags", "origin",
                       f"refs/heads/{default_branch}:refs/heads/_default", cwd=stage, check=False)
        if not _has_commit(stage, base_sha):
            gitcmd.run("fetch", "-q", "--no-tags", "origin", cwd=stage, check=False)
        if not _has_commit(stage, base_sha):
            raise VerbError("bad_base_sha", base_sha=base_sha,
                            detail=f"base_sha {base_sha} not found in {source}")
        gitcmd.run("init", "-q", "--bare", str(bare))
        gitcmd.run("push", "-q", "--no-verify", str(bare),
                   f"{base_sha}:refs/heads/_judge_base", cwd=stage)
        gitcmd.run("fetch", "-q", "--no-tags", "--depth=1", str(bare),
                   "refs/heads/_judge_base", cwd=tree)
    if not _has_commit(tree, base_sha):
        raise VerbError("bad_base_sha", base_sha=base_sha,
                        detail=f"could not isolate base_sha {base_sha} in judge tree")


def _build_clean_tree(tree: Path, base_sha: str, source: str, default_branch: str,
                      bundle: harness.Bundle, home: Path | None) -> None:
    """Create a clean detached git checkout at `base_sha` with `origin` removed and every
    non-HEAD ref deleted (Decision E10)."""
    if tree.exists():
        shutil.rmtree(tree)
    tree.parent.mkdir(parents=True, exist_ok=True)
    _fetch_only_base_commit(tree, base_sha, source, default_branch)
    clones.tracked_settings(tree, base_sha)
    gitcmd.run("checkout", "-q", "--detach", base_sha, cwd=tree)
    # Remove origin remote and every non-HEAD ref so zero arm/remote metadata exists
    if gitcmd.run("remote", "get-url", "origin", cwd=tree, check=False).returncode == 0:
        gitcmd.run("remote", "remove", "origin", cwd=tree)
    refs_out = gitcmd.out("for-each-ref", "--format=%(refname)", cwd=tree)
    for ref in refs_out.splitlines():
        ref = ref.strip()
        if ref:
            gitcmd.run("update-ref", "-d", ref, cwd=tree)
    git_dir = tree / ".git"
    for extra in ("FETCH_HEAD", "ORIG_HEAD", "packed-refs"):
        (git_dir / extra).unlink(missing_ok=True)
    logs_dir = git_dir / "logs"
    if logs_dir.exists():
        shutil.rmtree(logs_dir)
    # Pin session hooks & install reviewer role definition (excluded from git status)
    prepush.ensure_hooks(home)
    gitcmd.run("config", "--local", "core.hooksPath", str(layout.hooks_dir("session", home)),
               cwd=tree)
    exclude = git_dir / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    lines = exclude.read_text().splitlines() if exclude.exists() else []
    missing = [e for e in clones.EXCLUDES if e not in lines]
    if missing:
        exclude.write_text("\n".join([*lines, *missing]) + "\n")
    harness.install_agents(bundle, tree, roles=("reviewer",))


def _diff_in_repo(repo: Path, base_ref: str, arm_head: str,
                  fallback_base: str) -> tuple[str, str, tuple[int, int, int]]:
    """Compute pure unified diff, `--stat`, and `(files, ins, dels)` from
    `merge-base(base_ref, arm_head)..arm_head`."""
    mb = gitcmd.run("merge-base", base_ref, arm_head, cwd=repo, check=False)
    if mb.returncode == 0 and _SHA.match(mb.stdout.strip()):
        arm_base = mb.stdout.strip()
    elif _has_commit(repo, fallback_base):
        mb2 = gitcmd.run("merge-base", fallback_base, arm_head, cwd=repo, check=False)
        arm_base = mb2.stdout.strip() if mb2.returncode == 0 and _SHA.match(mb2.stdout.strip()) \
            else fallback_base
    else:
        raise VerbError("diff_unavailable",
                        detail=f"could not compute merge-base for {arm_head[:12]}")
    raw_patch = gitcmd.run(
        "diff", "--no-color", "--no-ext-diff", "--src-prefix=a/", "--dst-prefix=b/",
        arm_base, arm_head, cwd=repo,
    ).stdout
    stat_text = gitcmd.run(
        "diff", "--no-color", "--no-ext-diff", "--stat", arm_base, arm_head, cwd=repo,
    ).stdout
    numstat = gitcmd.run(
        "diff", "--no-color", "--no-ext-diff", "--numstat", arm_base, arm_head, cwd=repo,
    ).stdout
    return _sanitize_patch(raw_patch), stat_text, _parse_numstat(numstat)


def _resolve_arm_diff(exp: sqlite3.Row, order: sqlite3.Row, *,
                      repo_source: str | None,
                      home: Path | None) -> tuple[str, str, tuple[int, int, int], str]:
    """Compute `(patch_text, stat_text, (files, ins, dels), arm_head_sha)` for one arm without
    placing any arm commits into the judge tree."""
    base_sha = str(exp["base_sha"])
    synced = order["synced_main_sha"]
    want_synced = str(synced) if isinstance(synced, str) and _SHA.match(synced) else None
    want_base = want_synced or base_sha
    cid = str(order["cluster_id"])
    raw_head = order["main_pr_head"]
    want_head = str(raw_head) if isinstance(raw_head, str) and _SHA.match(raw_head) else None

    # 1. Try the arm's own local clone first (fast, read-only, zero network calls) ONLY when
    #    it already has the exact recorded head & base commits; never silently fall back to
    #    stale local refs when recorded commits are missing locally.
    arm_clone = layout.clone_dir(cid, home)
    if (arm_clone / ".git").is_dir():
        if want_head is not None:
            local_head = _resolve_commit(arm_clone, want_head)
        else:
            local_head = (
                _resolve_commit(arm_clone, f"refs/remotes/origin/cluster/{cid}")
                or _resolve_commit(arm_clone, f"refs/heads/cluster/{cid}")
                or _resolve_commit(arm_clone, "HEAD")
            )
        if local_head is not None and _has_commit(arm_clone, want_base):
            patch, stat_text, counts = _diff_in_repo(arm_clone, want_base, local_head, base_sha)
            return patch, stat_text, counts, local_head

    # 2. Fall back to a throwaway temporary repo fetching the exact commits from repo_source
    source = experiments._repo_source(str(exp["repo"]), repo_source)
    default_branch = str(exp["default_branch"])
    with tempfile.TemporaryDirectory(prefix="cluster-judge-diff-") as tmp:
        stage = Path(tmp) / "stage"
        gitcmd.run("init", "-q", str(stage))
        gitcmd.run("remote", "add", "origin", source, cwd=stage)
        # Fetch cluster branch, default branch, and any pinned SHAs needed
        gitcmd.run("fetch", "-q", "--no-tags", "origin",
                   f"refs/heads/cluster/{cid}:refs/heads/cluster/{cid}",
                   cwd=stage, check=False)
        gitcmd.run("fetch", "-q", "--no-tags", "origin",
                   f"refs/heads/{default_branch}:refs/heads/{default_branch}",
                   cwd=stage, check=False)
        for sha in dict.fromkeys(s for s in (base_sha, want_base, want_head) if s):
            if not _has_commit(stage, sha):
                gitcmd.run("fetch", "-q", "--no-tags", "origin", sha, cwd=stage, check=False)
        if want_head is not None:
            head_sha = _resolve_commit(stage, want_head)
        else:
            head_sha = _resolve_commit(stage, f"refs/heads/cluster/{cid}")
        if head_sha is None:
            raise VerbError(
                "diff_unavailable",
                order_id=order["order_id"],
                detail=f"could not resolve head commit for order {order['order_id']}",
            )
        if not _has_commit(stage, want_base):
            raise VerbError(
                "diff_unavailable",
                order_id=order["order_id"],
                detail=f"could not resolve base commit {want_base[:12]} for order"
                       f" {order['order_id']}",
            )
        patch, stat_text, counts = _diff_in_repo(stage, want_base, head_sha, base_sha)
        return patch, stat_text, counts, head_sha


def _test_proof_entry(conn: sqlite3.Connection, exp: sqlite3.Row,
                      order: sqlite3.Row) -> dict[str, Any]:
    """Strictly allowlisted anonymized test proof for one arm (Decision E10)"""
    pr_row = None
    if order["main_pr"] is not None:
        pr_row = conn.execute(
            "SELECT ci_state, test_state FROM prs WHERE order_id = ? AND number = ?",
            (order["order_id"], int(order["main_pr"])),
        ).fetchone()
    ci_state: str | None = pr_row["ci_state"] if pr_row is not None else None
    test_state: str | None = pr_row["test_state"] if pr_row is not None else None
    if ci_state is None and order["state"] in ("ready_for_main", "merged"):
        ci_state = "green"
    checks_passed = bool(
        order["state"] in ("ready_for_main", "merged")
        or (ci_state == "green" and test_state in (None, "green"))
    )
    synced = order["synced_main_sha"]
    main_moved = bool(synced is not None and synced != exp["base_sha"])
    return {
        "ci_state": ci_state,
        "test_state": test_state,
        "checks_passed": checks_passed,
        "main_moved": main_moved,
    }


def _write_readonly(path: Path, text: str) -> None:
    if path.exists():
        path.chmod(0o644)
    path.write_text(text, encoding="utf-8")
    path.chmod(0o444)


def prepare_judge_workspace(
    conn: sqlite3.Connection,
    exp: sqlite3.Row,
    arms: Sequence[sqlite3.Row],
    label_map: Mapping[str, str],
    judgement_id: str,
    *,
    bundle: harness.Bundle | None = None,
    repo_source: str | None = None,
    home: Path | None = None,
) -> JudgeWorkspace:
    """Build `$CLUSTER_HOME/experiments/<exp_id>/judge/<judgement_id>/{tree,inputs}` with
    strict anonymization and clean detached `base_sha` checkout (Decision E10)."""
    exp_id = str(exp["exp_id"])
    ch = layout.home_dir(home)
    active_bundle = bundle or harness.load(harness.bundle_dir(ch, harness.DEFAULT_REF))
    root = judge_dir(exp_id, judgement_id, ch)
    tree = root / "tree"
    inputs = root / "inputs"

    arm_by_name = {str(a["arm_name"]): a for a in arms}
    order_by_arm: dict[str, sqlite3.Row] = {}
    for arm_name, arm in arm_by_name.items():
        order_by_arm[arm_name] = orders.order_row(conn, str(arm["order_id"]))

    # 1. Build clean detached base_sha tree (zero arm commits, zero remotes, zero non-HEAD refs)
    base_source = _pick_source_for_base(conn, exp, arms, repo_source, ch)
    _build_clean_tree(tree, str(exp["base_sha"]), base_source, str(exp["default_branch"]),
                      active_bundle, ch)

    # 2. Build anonymized read-only inputs/
    if inputs.exists():
        shutil.rmtree(inputs)
    inputs.mkdir(parents=True, exist_ok=True)
    _write_readonly(inputs / "brief.md", str(exp["brief"]))

    test_proof: dict[str, dict[str, Any]] = {}
    manifest_arms: dict[str, dict[str, Any]] = {}
    patches: dict[str, str] = {}
    stats: dict[str, str] = {}
    cached_diff_stats: list[tuple[str, dict[str, Any]]] = []

    for label, arm_name in label_map.items():
        arm = arm_by_name[arm_name]
        order = order_by_arm[arm_name]
        patch_text, stat_text, (files_changed, insertions, deletions), head_sha = (
            _resolve_arm_diff(exp, order, repo_source=repo_source, home=ch)
        )
        patch_name = f"arm_{label}.patch"
        stat_name = f"arm_{label}.stat"
        _write_readonly(inputs / patch_name, patch_text)
        _write_readonly(inputs / stat_name, stat_text)
        patch_bytes = len(patch_text.encode("utf-8"))
        patches[label] = patch_text
        stats[label] = stat_text
        test_proof[label] = _test_proof_entry(conn, exp, order)
        manifest_arms[label] = {
            "files_changed": files_changed,
            "insertions": insertions,
            "deletions": deletions,
            "patch_bytes": patch_bytes,
            "patch_file": f"inputs/{patch_name}",
            "stat_file": f"inputs/{stat_name}",
        }
        if not arm["diff_stat_json"]:
            cached_diff_stats.append((arm_name, {
                "files_changed": files_changed,
                "insertions": insertions,
                "deletions": deletions,
                "head_sha": head_sha,
            }))

    total_patch_bytes = sum(a["patch_bytes"] for a in manifest_arms.values())
    inline_diffs = (
        total_patch_bytes <= MAX_INLINE_DIFF_BYTES
        and all(a["patch_bytes"] <= MAX_INLINE_ARM_DIFF_BYTES for a in manifest_arms.values())
    )
    manifest: dict[str, Any] = {
        "arm_count": len(label_map),
        "labels": list(label_map.keys()),
        "inline_diffs": inline_diffs,
        "total_patch_bytes": total_patch_bytes,
        "max_inline_diff_bytes": MAX_INLINE_DIFF_BYTES,
        "max_inline_arm_diff_bytes": MAX_INLINE_ARM_DIFF_BYTES,
        "arms": manifest_arms,
    }
    _write_readonly(inputs / "test_proof.json", json.dumps(test_proof, indent=2, sort_keys=True)
                    + "\n")
    _write_readonly(inputs / "manifest.json", json.dumps(manifest, indent=2, sort_keys=True)
                    + "\n")

    if cached_diff_stats:
        with db.write(conn):
            for arm_name, stat_obj in cached_diff_stats:
                conn.execute(
                    "UPDATE experiment_arms SET diff_stat_json = ?"
                    " WHERE exp_id = ? AND arm_name = ? AND diff_stat_json IS NULL",
                    (json.dumps(stat_obj, sort_keys=True), exp_id, arm_name),
                )

    return JudgeWorkspace(
        root=root, tree=tree, inputs=inputs, manifest=manifest,
        test_proof=test_proof, patches=patches, stats=stats,
    )


def build_judge_prompt(judgement_id: str, workspace: JudgeWorkspace) -> str:
    """Build the anonymized initial prompt for the blind cold judge session.

    When `manifest["inline_diffs"]` is True, includes the full unified diffs inline; when False
    (exceeding `MAX_INLINE_DIFF_BYTES` total or `MAX_INLINE_ARM_DIFF_BYTES` per arm), keeps the
    prompt lean and instructs the judge to read each `inputs/arm_<L>.patch` on disk via
    `Read` / `read_file` without truncating ground truth.
    """
    labels: list[str] = list(workspace.manifest["labels"])
    inline_diffs = bool(workspace.manifest["inline_diffs"])
    brief = (workspace.inputs / "brief.md").read_text(encoding="utf-8")
    labels_str = ", ".join(labels)
    example_scores = ", ".join(f'"{d}": 4' for d in RUBRIC_DIMS)
    example_arms = ", ".join(
        f'"{lbl}": {{"scores": {{{example_scores}}}, "external_bugs": [], "summary": "..."}}'
        for lbl in labels
    )
    example_ranking = json.dumps(labels)
    score_file_hint = f"/tmp/judge-{judgement_id}.json"

    lines = [
        f"# Blind Cold N-Arm Judge ({judgement_id})",
        "",
        f"You are evaluating {len(labels)} anonymized competing implementations ({labels_str})"
        " of the shared brief below against the clean base repository checked out in your"
        " current working directory (`tree/`).",
        "",
        "## Rules & Environment",
        "- Your working directory is a read-only detached checkout at the shared base commit.",
        f"- All anonymized inputs live in `../inputs/` (`{workspace.inputs}`):",
        "  - `../inputs/brief.md` — shared requirement brief",
        "  - `../inputs/manifest.json` — per-arm diff sizes and paths",
        "  - `../inputs/test_proof.json` — per-arm CI/test verification status",
        "  - `../inputs/arm_<L>.stat` and `../inputs/arm_<L>.patch` — per-arm unified diffs",
        "- You are strictly read-only in this repository (do not edit repo files). You may"
        " write your final JSON payload to `/tmp` if using `--scores-file`.",
        "- Judge solely on technical merit against the brief and base codebase. Do not guess"
        " which vendor/model/configuration produced any arm.",
        "",
        "## Shared Brief",
        "",
        brief.rstrip(),
        "",
        "## Test & CI Proof (`inputs/test_proof.json`)",
        "```json",
        json.dumps(workspace.test_proof, indent=2, sort_keys=True),
        "```",
        "",
        "## Diff Manifest (`inputs/manifest.json`)",
        "```json",
        json.dumps(workspace.manifest, indent=2, sort_keys=True),
        "```",
        "",
    ]

    if inline_diffs:
        lines.append("## Anonymized Arm Diffs")
        for lbl in labels:
            lines += [
                "",
                f"### Arm {lbl} (`inputs/arm_{lbl}.patch`)",
                "```diff",
                workspace.patches[lbl].rstrip(),
                "```",
            ]
    else:
        lines += [
            "## Anonymized Arm Diffs (Read on Disk — Large Diffs Not Truncated)",
            "Total or per-arm patch size exceeds the inline threshold; inspect every arm's"
            " complete diff on disk using `Read` / `read_file` before scoring:",
        ]
        for lbl in labels:
            arm_m = workspace.manifest["arms"][lbl]
            patch_abs = workspace.inputs / f"arm_{lbl}.patch"
            lines += [
                "",
                f"### Arm {lbl}: `{arm_m['patch_file']}` (`{patch_abs}`)",
                f"Stats: {arm_m['files_changed']} files changed, +{arm_m['insertions']}/"
                f"-{arm_m['deletions']}, {arm_m['patch_bytes']} bytes.",
                "```",
                workspace.stats[lbl].rstrip(),
                "```",
            ]

    lines += [
        "",
        "## Submitting Your Judgement",
        "Submit exactly one judgement via the `cluster judge` verb as a single simple Bash"
        " command (do not combine with `&&` or `;`):",
        f"  cluster judge {judgement_id} --scores-file {score_file_hint}",
        "  (or: cluster judge " + judgement_id + " --scores-json '<json>')",
        "",
        "Required JSON schema (validated strictly before commit):",
        f'- `arms`: object with EXACT keys {json.dumps(labels)}. Each arm entry must have:',
        f"  - `scores`: object with ALL 5 integer scores in 1..5: {', '.join(RUBRIC_DIMS)}",
        '  - `external_bugs`: list of `{"severity": "blocker"|"major"|"minor", "file": "<path>",'
        ' "line": <positive int or null>, "description": "<non-empty>"}`',
        '  - `summary`: string summarizing that arm',
        f"- `ranking`: strict permutation of all {len(labels)} labels from best to worst",
        '- `winner`: must equal `ranking[0]` or `"tie"`',
        "- `rationale`: non-empty string explaining the ranking and winner",
        "",
        "Example shape:",
        "```json",
        f'{{"arms": {{{example_arms}}}, "ranking": {example_ranking},'
        f' "winner": "{labels[0]}", "rationale": "..."}}',
        "```",
        "",
        "After `cluster judge` returns `{\"ok\": true, ...}`, end your turn immediately.",
    ]
    return "\n".join(lines) + "\n"


# -- payload loading & strict validation (Decision E11)


@dataclass(frozen=True)
class ScoresFilePolicy:
    """Allowed and excluded root directories for reading `cluster judge --scores-file`."""

    workspace_roots: tuple[str, ...]
    temp_roots: tuple[str, ...] = ()
    excluded_roots: tuple[str, ...] = ()
    cwd: str | None = None


def _norm_abs(path: str) -> str:
    p = posixpath.normpath(path)
    return "/" + p.lstrip("/") if p.startswith("//") else p


def _under(path: str, root: str) -> bool:
    r = root.rstrip("/")
    if not r:
        return path.startswith("/")
    return path == r or path.startswith(r + "/")


def _strictly_under(path: str, root: str) -> str | None:
    r = root.rstrip("/")
    prefix = "/" if not r else r + "/"
    if path.startswith(prefix) and len(path) > len(prefix):
        return path[len(prefix):]
    return None


def _root_pairs(roots: Sequence[Path | str]) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for raw in roots:
        s = str(raw)
        if not s.startswith("/"):
            continue
        named = _norm_abs(s)
        try:
            real = _norm_abs(os.path.realpath(named))
        except OSError:
            continue
        if not os.path.isdir(real):
            continue
        pair = (named, real)
        if pair not in seen:
            seen.add(pair)
            pairs.append(pair)
    return pairs


def _expand_excluded(roots: Sequence[Path | str]) -> tuple[str, ...]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in roots:
        s = str(raw)
        if not s.startswith("/"):
            continue
        named = _norm_abs(s)
        candidates = [named]
        try:
            candidates.append(_norm_abs(os.path.realpath(named)))
        except OSError:
            pass
        for c in candidates:
            if c not in seen:
                seen.add(c)
                out.append(c)
    return tuple(out)


def _authorize_judgement_row(
    conn: sqlite3.Connection, caller: Caller, judgement_id: str
) -> sqlite3.Row:
    if caller.role != "reviewer":
        raise VerbError(
            "role_refused", judgement_id=judgement_id,
            detail="only a reviewer session may submit a judgement",
        )
    if not status.has_table(conn, "experiment_judgements"):
        raise VerbError("unknown_judgement", judgement_id=judgement_id)
    row = conn.execute(
        "SELECT * FROM experiment_judgements WHERE judgement_id = ?", (judgement_id,)
    ).fetchone()
    if row is None:
        raise VerbError("unknown_judgement", judgement_id=judgement_id)
    if row["session_id"] != caller.session_id:
        raise VerbError(
            "role_refused", judgement_id=judgement_id,
            detail="only the judge session assigned to this judgement may submit it",
        )
    if row["state"] != "running":
        raise VerbError("state_changed", judgement_id=judgement_id, state=row["state"])
    return row


def resolve_scores_policy(
    conn: sqlite3.Connection,
    caller: Caller,
    judgement_id: str,
    *,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> ScoresFilePolicy:
    """Authorize the judge caller and derive the confined read policy for `--scores-file`.

    Allows only the assigned judge's workspace (`tree/`) and fixed system temp roots
    (`/tmp`, `/var/tmp`, `/dev/shm`), while always excluding `$CLUSTER_HOME` (outside `tree/`)
    and user credential/config directories from temp roots. Never trusts caller-controlled
    `TMPDIR` from the judge process environment.
    """
    def _fetch() -> tuple[sqlite3.Row, sqlite3.Row | None]:
        jrow = _authorize_judgement_row(conn, caller, judgement_id)
        srow = conn.execute(
            "SELECT cwd FROM sessions WHERE session_id = ?", (caller.session_id,)
        ).fetchone()
        return jrow, srow

    if conn.in_transaction:
        row, sess = _fetch()
    else:
        with db.read(conn):
            row, sess = _fetch()

    base_env = os.environ if env is None else env
    raw_ch = env.get("CLUSTER_HOME") if env is not None else os.environ.get("CLUSTER_HOME")
    if home is not None:
        ch_path = layout.home_dir(home)
    elif raw_ch and raw_ch.startswith("/"):
        ch_path = layout.home_dir(Path(raw_ch))
    else:
        ch_path = layout.home_dir(None)

    tree = judge_dir(str(row["exp_id"]), judgement_id, ch_path) / "tree"
    tree_real = _norm_abs(os.path.realpath(str(tree)))
    workspace_roots: list[str] = [_norm_abs(str(tree))]
    if sess is not None and isinstance(sess["cwd"], str) and sess["cwd"].startswith("/"):
        sess_cwd = _norm_abs(sess["cwd"])
        try:
            if (
                _norm_abs(os.path.realpath(sess_cwd)) == tree_real
                and sess_cwd not in workspace_roots
            ):
                workspace_roots.append(sess_cwd)
        except OSError:
            pass

    user_homes: list[str] = []
    for cand in (
        base_env.get("CLUSTER_USER_HOME"),
        base_env.get("HOME"),
        os.environ.get("HOME"),
        str(Path.home()),
    ):
        if cand and cand.startswith("/"):
            norm_h = _norm_abs(cand)
            if norm_h not in user_homes:
                user_homes.append(norm_h)

    excluded_raw: list[str] = [str(ch_path)]
    if raw_ch and raw_ch.startswith("/"):
        excluded_raw.append(raw_ch)
    for var in ("CLAUDE_CONFIG_DIR", "GH_CONFIG_DIR", "CODEX_HOME", "XDG_CONFIG_HOME"):
        for src in (base_env, os.environ):
            val = src.get(var)
            if val and val.startswith("/"):
                excluded_raw.append(val)
    for h in user_homes:
        for rel_cfg in (
            ".ssh", ".claude", ".config/gh", ".config/git", ".gemini", ".codex",
            ".netrc", ".git-credentials",
        ):
            excluded_raw.append(posixpath.join(h, rel_cfg))

    temp_roots: list[str] = [t for t in _TMP_ROOTS if os.path.isdir(t)]

    return ScoresFilePolicy(
        workspace_roots=tuple(workspace_roots),
        temp_roots=tuple(temp_roots),
        excluded_roots=_expand_excluded(excluded_raw),
    )


def _read_confined_scores_file(
    scores_file: str,
    policy: ScoresFilePolicy,
    *,
    max_bytes: int = MAX_SCORES_FILE_BYTES,
) -> str:
    if not isinstance(scores_file, str) or not scores_file or "\x00" in scores_file:
        raise VerbError("bad_args", detail="invalid --scores-file path")
    if ".." in Path(scores_file).parts:
        raise VerbError("bad_args", detail="--scores-file path must not contain '..'")

    if scores_file.startswith("/"):
        candidate = _norm_abs(scores_file)
    else:
        base_cwd = policy.cwd
        if base_cwd is None:
            try:
                base_cwd = os.getcwd()
            except OSError:
                raise VerbError(
                    "bad_args",
                    detail="--scores-file path is outside the allowed judge workspace",
                ) from None
        if not base_cwd.startswith("/"):
            raise VerbError(
                "bad_args",
                detail="--scores-file path is outside the allowed judge workspace",
            )
        candidate = _norm_abs(posixpath.join(base_cwd, scores_file))

    workspace_pairs = _root_pairs(policy.workspace_roots)
    temp_pairs = _root_pairs(policy.temp_roots)
    if not workspace_pairs and not temp_pairs:
        raise VerbError(
            "bad_args",
            detail="--scores-file is not permitted without an allowed workspace",
        )
    excluded = _expand_excluded(policy.excluded_roots)

    matched_real_root: str | None = None
    rel_path: str | None = None
    is_workspace = False

    # 1. Judge workspace roots (`tree/`), allowed even though they live under $CLUSTER_HOME
    for named, real in workspace_pairs:
        for root in dict.fromkeys((named, real)):
            if candidate == root:
                raise VerbError("bad_args", detail="--scores-file must be a regular file")
            rel = _strictly_under(candidate, root)
            if rel is not None:
                matched_real_root = real
                rel_path = rel
                is_workspace = True
                break
        if matched_real_root is not None:
            break

    # 2. Explicitly allowed temp roots, never covering $CLUSTER_HOME or guarded config dirs
    if matched_real_root is None:
        if any(_under(candidate, ex) for ex in excluded):
            raise VerbError(
                "bad_args",
                detail="--scores-file path is outside the allowed judge workspace",
            )
        for named, real in temp_pairs:
            for root in dict.fromkeys((named, real)):
                if candidate == root:
                    raise VerbError("bad_args", detail="--scores-file must be a regular file")
                rel = _strictly_under(candidate, root)
                if rel is not None:
                    canonical = _norm_abs(posixpath.join(real, rel))
                    if any(_under(canonical, ex) for ex in excluded):
                        raise VerbError(
                            "bad_args",
                            detail="--scores-file path is outside the allowed judge workspace",
                        )
                    matched_real_root = real
                    rel_path = rel
                    break
            if matched_real_root is not None:
                break

    if matched_real_root is None or rel_path is None:
        raise VerbError(
            "bad_args",
            detail="--scores-file path is outside the allowed judge workspace",
        )

    parts = [p for p in rel_path.split("/") if p]
    if not parts or any(p in (".", "..") for p in parts):
        raise VerbError("bad_args", detail="invalid --scores-file path")

    # Verify resolved realpath stays inside matched_real_root (and outside excluded roots)
    joined = posixpath.join(matched_real_root, *parts)
    try:
        resolved = _norm_abs(os.path.realpath(joined))
    except OSError:
        raise VerbError("bad_args", detail="--scores-file could not be read") from None
    if _strictly_under(resolved, matched_real_root) is None:
        raise VerbError(
            "bad_args", detail="--scores-file must not be or traverse a symlink"
        )
    if not is_workspace and any(_under(resolved, ex) for ex in excluded):
        raise VerbError(
            "bad_args",
            detail="--scores-file path is outside the allowed judge workspace",
        )

    # Open component-by-component with dir_fd + O_NOFOLLOW to prevent symlinks & TOCTOU races
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    if hasattr(os, "O_CLOEXEC"):
        dir_flags |= os.O_CLOEXEC
    file_flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0)
    if hasattr(os, "O_CLOEXEC"):
        file_flags |= os.O_CLOEXEC

    try:
        cur_fd = os.open(matched_real_root, dir_flags)
    except OSError:
        raise VerbError("bad_args", detail="--scores-file could not be read") from None

    file_fd: int | None = None
    try:
        for comp in parts[:-1]:
            try:
                next_fd = os.open(comp, dir_flags | os.O_NOFOLLOW, dir_fd=cur_fd)
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise VerbError(
                        "bad_args", detail="--scores-file must not be or traverse a symlink"
                    ) from None
                if exc.errno == errno.ENOTDIR:
                    try:
                        st_c = os.lstat(comp, dir_fd=cur_fd)
                    except OSError:
                        st_c = None
                    if st_c is not None and stat.S_ISLNK(st_c.st_mode):
                        raise VerbError(
                            "bad_args", detail="--scores-file must not be or traverse a symlink"
                        ) from None
                    raise VerbError(
                        "bad_args", detail="--scores-file must be a regular file"
                    ) from None
                raise VerbError("bad_args", detail="--scores-file could not be read") from None
            os.close(cur_fd)
            cur_fd = next_fd

        try:
            file_fd = os.open(parts[-1], file_flags, dir_fd=cur_fd)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise VerbError(
                    "bad_args", detail="--scores-file must not be or traverse a symlink"
                ) from None
            if exc.errno in (errno.EISDIR, errno.ENOTDIR, errno.ENXIO):
                raise VerbError(
                    "bad_args", detail="--scores-file must be a regular file"
                ) from None
            raise VerbError("bad_args", detail="--scores-file could not be read") from None
    finally:
        os.close(cur_fd)

    try:
        st = os.fstat(file_fd)
        if not stat.S_ISREG(st.st_mode):
            raise VerbError("bad_args", detail="--scores-file must be a regular file")
        if st.st_uid != os.getuid():
            raise VerbError(
                "bad_args", detail="--scores-file must be owned by the current user"
            )
        if st.st_nlink != 1:
            raise VerbError("bad_args", detail="--scores-file must not be a hard link")
        if st.st_size > max_bytes:
            raise VerbError("bad_args", detail="--scores-file exceeds maximum allowed size")
        chunks: list[bytes] = []
        remaining = max_bytes + 1
        while remaining > 0:
            chunk = os.read(file_fd, min(65536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        data = b"".join(chunks)
    except VerbError:
        raise
    except OSError:
        raise VerbError("bad_args", detail="--scores-file could not be read") from None
    finally:
        os.close(file_fd)

    if len(data) > max_bytes:
        raise VerbError("bad_args", detail="--scores-file exceeds maximum allowed size")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise VerbError("bad_args", detail="--scores-file must be valid UTF-8") from None


def load_scores_payload(
    scores_json: str | None,
    scores_file: str | None,
    *,
    policy: ScoresFilePolicy | None = None,
    max_bytes: int = MAX_SCORES_FILE_BYTES,
) -> Any:
    """Parse JSON from `--scores-json` or `--scores-file`; raises `VerbError("bad_args")`.

    When `--scores-file` is provided, `policy` is required and confines reads strictly to the
    allowed judge workspace/temp roots without following symlinks or echoing file contents.
    """
    if (scores_json is None) == (scores_file is None):
        raise VerbError("bad_args", detail="give exactly one of --scores-file or --scores-json")
    if scores_file is not None:
        if policy is None:
            raise VerbError(
                "bad_args",
                detail="--scores-file is not permitted without an allowed workspace",
            )
        raw = _read_confined_scores_file(scores_file, policy, max_bytes=max_bytes)
    else:
        assert scores_json is not None
        if len(scores_json.encode("utf-8")) > max_bytes:
            raise VerbError("bad_args", detail="--scores-json exceeds maximum allowed size")
        raw = scores_json
    try:
        return json.loads(raw)
    except ValueError:
        raise VerbError("bad_args", detail="scores payload is not valid JSON") from None


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def validate_judgement_payload(payload: Any, label_map: Mapping[str, str]) -> dict[str, Any]:
    """Strictly validate an anonymized N-arm judgement payload before committing (Decision E11).
    Returns normalized payload or raises `VerbError("bad_args", ...)`."""
    if not isinstance(payload, dict):
        raise VerbError("bad_args", detail="judgement payload must be a JSON object")

    expected_labels = set(label_map.keys())
    if not expected_labels:
        raise VerbError("bad_args", detail="judgement has an empty label map")

    arms = payload.get("arms")
    if not isinstance(arms, dict):
        raise VerbError("bad_args", detail="'arms' must be a JSON object keyed by arm label")
    actual_labels = set(arms.keys())
    if actual_labels != expected_labels:
        missing = sorted(expected_labels - actual_labels)
        extra_count = len(actual_labels - expected_labels)
        parts = [f"'arms' keys must match labels {sorted(expected_labels)} exactly"]
        if missing:
            parts.append(f"missing={missing}")
        if extra_count:
            parts.append(f"unexpected={extra_count}")
        raise VerbError("bad_args", detail="; ".join(parts))

    normalized_arms: dict[str, dict[str, Any]] = {}
    for label in sorted(expected_labels):
        entry = arms[label]
        if not isinstance(entry, dict):
            raise VerbError("bad_args", detail=f"arms.{label} must be a JSON object")

        scores = entry.get("scores")
        if not isinstance(scores, dict):
            raise VerbError("bad_args", detail=f"arms.{label}.scores must be a JSON object")
        if set(scores.keys()) != set(RUBRIC_DIMS):
            missing_d = sorted(set(RUBRIC_DIMS) - set(scores.keys()))
            extra_d_count = len(set(scores.keys()) - set(RUBRIC_DIMS))
            parts = [f"arms.{label}.scores must contain exactly {list(RUBRIC_DIMS)}"]
            if missing_d:
                parts.append(f"missing={missing_d}")
            if extra_d_count:
                parts.append(f"unexpected={extra_d_count}")
            raise VerbError("bad_args", detail="; ".join(parts))
        norm_scores: dict[str, int] = {}
        for dim in RUBRIC_DIMS:
            val = scores[dim]
            if not (_is_strict_int(val) and 1 <= val <= 5):
                raise VerbError(
                    "bad_args",
                    detail=f"arms.{label}.scores.{dim} must be an integer in 1..5",
                )
            norm_scores[dim] = int(val)

        bugs = entry.get("external_bugs")
        if not isinstance(bugs, list):
            raise VerbError("bad_args", detail=f"arms.{label}.external_bugs must be a list")
        norm_bugs: list[dict[str, Any]] = []
        for idx, bug in enumerate(bugs):
            if not isinstance(bug, dict):
                raise VerbError(
                    "bad_args", detail=f"arms.{label}.external_bugs[{idx}] must be an object"
                )
            sev = bug.get("severity")
            if not isinstance(sev, str) or sev not in BUG_SEVERITIES:
                raise VerbError(
                    "bad_args",
                    detail=f"arms.{label}.external_bugs[{idx}].severity must be one of"
                           f" {list(BUG_SEVERITIES)}",
                )
            fpath = bug.get("file")
            if not isinstance(fpath, str) or not fpath.strip():
                raise VerbError(
                    "bad_args",
                    detail=f"arms.{label}.external_bugs[{idx}].file must be a non-empty string",
                )
            line = bug.get("line")
            if line is not None and not (_is_strict_int(line) and line >= 1):
                raise VerbError(
                    "bad_args",
                    detail=f"arms.{label}.external_bugs[{idx}].line must be a positive int or null",
                )
            desc = bug.get("description")
            if not isinstance(desc, str) or not desc.strip():
                raise VerbError(
                    "bad_args",
                    detail=f"arms.{label}.external_bugs[{idx}].description must be a non-empty"
                           " string",
                )
            norm_bugs.append({
                "severity": sev,
                "file": fpath.strip(),
                "line": None if line is None else int(line),
                "description": desc.strip(),
            })

        summary = entry.get("summary")
        if not isinstance(summary, str):
            raise VerbError("bad_args", detail=f"arms.{label}.summary must be a string")

        normalized_arms[label] = {
            "scores": norm_scores,
            "external_bugs": norm_bugs,
            "summary": summary,
        }

    ranking = payload.get("ranking")
    if not isinstance(ranking, list) or not all(isinstance(x, str) for x in ranking):
        raise VerbError("bad_args", detail="'ranking' must be a list of arm labels")
    if len(ranking) != len(expected_labels) or set(ranking) != expected_labels:
        raise VerbError(
            "bad_args",
            detail=f"'ranking' must be a strict permutation of {sorted(expected_labels)}",
        )

    winner = payload.get("winner")
    if not isinstance(winner, str) or winner not in (ranking[0], "tie"):
        raise VerbError(
            "bad_args",
            detail=f"'winner' must be ranking[0] ({ranking[0]!r}) or 'tie'",
        )

    rationale = payload.get("rationale")
    if not isinstance(rationale, str) or not rationale.strip():
        raise VerbError("bad_args", detail="'rationale' must be a non-empty string")

    return {
        "arms": normalized_arms,
        "ranking": list(ranking),
        "winner": winner,
        "rationale": rationale.strip(),
    }


def submit_judgement(
    conn: sqlite3.Connection,
    caller: Caller,
    judgement_id: str,
    payload: Any,
    now: float,
) -> dict[str, Any]:
    """Authenticate assignment, validate N-arm payload, de-anonymize back to real arm names,
    commit `running -> completed`, and emit `experiment_judged` (Decision E11).

    Called inside `session_verbs.apply()`'s write transaction.
    """
    row = _authorize_judgement_row(conn, caller, judgement_id)

    try:
        label_map = json.loads(row["label_map_json"])
    except ValueError:
        raise VerbError("bad_args", detail="corrupt label_map_json") from None
    if not isinstance(label_map, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in label_map.items()
    ):
        raise VerbError("bad_args", detail="corrupt label_map_json")

    validated = validate_judgement_payload(payload, label_map)

    # De-anonymize every label back to its real arm name
    mapped_ranking = [label_map[lbl] for lbl in validated["ranking"]]
    mapped_winner = "tie" if validated["winner"] == "tie" else label_map[validated["winner"]]
    mapped_arms = {
        label_map[lbl]: validated["arms"][lbl]
        for lbl in label_map
    }
    scores_doc = {
        "arms": mapped_arms,
        "rationale": validated["rationale"],
        "label_map": dict(label_map),
    }
    raw_json = json.dumps(payload, sort_keys=True)

    machines.move_judgement(
        conn,
        judgement_id,
        "running",
        "completed",
        guards=[("session_id", "=", caller.session_id)],
        sets={
            "winner_arm": mapped_winner,
            "ranking_json": json.dumps(mapped_ranking),
            "scores_json": json.dumps(scores_doc, sort_keys=True),
            "raw_json": raw_json,
            "completed_at": now,
        },
        now=now,
    )

    exp = conn.execute(
        "SELECT project FROM experiments WHERE exp_id = ?", (row["exp_id"],)
    ).fetchone()
    events.append(
        conn,
        "experiment_judged",
        project=None if exp is None else exp["project"],
        ts=now,
        exp_id=row["exp_id"],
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


# -- synchronous judge runner (Decisions E10 & E12)


def _judge_usage_and_cost(
    conn: sqlite3.Connection, session_id: str, home: Path | None
) -> tuple[float | None, dict[str, Any] | None]:
    row = conn.execute(
        "SELECT usage FROM sessions WHERE session_id = ?", (session_id,)
    ).fetchone()
    if row is None or not row["usage"]:
        return None, None
    usage = telemetry.session_usage(row["usage"])
    try:
        stored = json.loads(row["usage"])
    except ValueError:
        stored = None
    bm = stored.get("by_model") if isinstance(stored, dict) else None
    table = prices.load(home)
    cost_usd = prices.estimate(bm, table) if isinstance(bm, dict) else None
    return cost_usd, usage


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
        projects_dir = cfg_dir / "projects"
        matches = sorted(projects_dir.glob(f"*/{row['claude_session_id']}.jsonl")) \
            if projects_dir.is_dir() else []
        if not matches:
            return
        candidate = matches[0]
    with db.write(conn):
        conn.execute(
            "UPDATE sessions SET transcript_path = ? WHERE session_id = ?"
            " AND transcript_path IS NULL",
            (str(candidate), session_id),
        )


def _fail_judgement(conn: sqlite3.Connection, judgement_id: str, error: str, now: float) -> None:
    """Move a non-terminal judgement to `failed` with `error` (best-effort idempotent)"""
    with db.write(conn):
        row = conn.execute(
            "SELECT state FROM experiment_judgements WHERE judgement_id = ?", (judgement_id,)
        ).fetchone()
        if row is None or row["state"] in machines.JUDGEMENT.terminal:
            return
        try:
            machines.move_judgement(
                conn, judgement_id, row["state"], "failed",
                sets={"error": error[:500], "completed_at": now}, now=now,
            )
        except StateChanged:
            return


def _restore_experiment_running(conn: sqlite3.Connection, exp_id: str, now: float) -> None:
    """Restore experiment `judging -> running` unless concurrently decided/cancelled"""
    with db.write(conn):
        row = conn.execute(
            "SELECT state FROM experiments WHERE exp_id = ?", (exp_id,)
        ).fetchone()
        if row is None or row["state"] != "judging":
            return
        try:
            machines.move_experiment(
                conn, exp_id, "judging", "running", reason="judge_done", now=now
            )
        except StateChanged:
            return


@dataclass(frozen=True)
class _JudgeRequest:
    ch: Path
    vendor_name: str
    vendor: vendors.Vendor
    bundle: harness.Bundle
    judge_model: str
    judge_effort: str | None
    base_env: dict[str, str]
    exp: sqlite3.Row
    arms: list[sqlite3.Row]


def _validate_judge_request(
    conn: sqlite3.Connection,
    exp_id: str,
    *,
    vendor: str | None,
    model: str | None,
    effort: str | None,
    timeout: float,
    bundle_ref: str | None,
    env: Mapping[str, str] | None,
    home: Path | None,
) -> _JudgeRequest:
    """Pre-flight validation shared by `run_judge` and `run_judge_panel` so invalid options,
    missing CLIs, or non-running experiments fail before any pass starts."""
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, int | float)
        or not math.isfinite(timeout)
        or timeout <= 0
    ):
        raise VerbError("bad_args", detail="timeout must be a positive number of seconds")

    ch = layout.home_dir(home)
    vendor_name = vendor or vendors.DEFAULT
    v = vendors.get(vendor_name)
    why = vendors.effort_refusal(v, effort)
    if why:
        raise VerbError("bad_args", detail=why)
    if model is not None and not v.check_model(model):
        raise VerbError("bad_args", detail=f"bad model name {model!r}")

    ref = bundle_ref or harness.DEFAULT_REF
    problems = harness.ref_errors(ch, ref)
    if problems:
        raise VerbError("bad_bundle", detail="; ".join(problems))
    bundle = harness.load(harness.bundle_dir(ch, ref))
    reviewer_spec = bundle.roles["reviewer"]
    judge_model = model or v.role_model(reviewer_spec["model"])
    if effort is not None:
        judge_effort: str | None = effort
    else:
        raw_effort = reviewer_spec.get("effort")
        if v.efforts:
            judge_effort = raw_effort if raw_effort in v.efforts else v.efforts[-1]
        else:
            judge_effort = None

    base_env = harness.scrub_env(os.environ if env is None else env)
    if not v.available(base_env):
        raise sessions.CliMissing(f"{v.cli} is not on PATH")

    with db.read(conn):
        if not status.has_table(conn, "experiments") or not status.has_table(
            conn, "experiment_judgements"
        ):
            raise VerbError("unknown_experiment", exp_id=exp_id)
        exp = conn.execute("SELECT * FROM experiments WHERE exp_id = ?", (exp_id,)).fetchone()
        if exp is None:
            raise VerbError("unknown_experiment", exp_id=exp_id)
        if exp["state"] != "running":
            raise VerbError(
                "invalid_state", exp_id=exp_id, state=exp["state"], accepts=["running"]
            )
        arms = conn.execute(
            "SELECT * FROM experiment_arms WHERE exp_id = ? ORDER BY arm_order, arm_name",
            (exp_id,),
        ).fetchall()
        if len(arms) < 2:
            raise VerbError(
                "invalid_state", exp_id=exp_id, detail="experiment has fewer than 2 arms"
            )

    return _JudgeRequest(
        ch=ch,
        vendor_name=vendor_name,
        vendor=v,
        bundle=bundle,
        judge_model=judge_model,
        judge_effort=judge_effort,
        base_env=base_env,
        exp=exp,
        arms=arms,
    )


def run_judge(
    conn: sqlite3.Connection,
    exp_id: str,
    *,
    vendor: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    seed: int | None = None,
    timeout: float = DEFAULT_TIMEOUT_S,
    bundle_ref: str | None = None,
    repo_source: str | None = None,
    cluster_bin: str | None = None,
    env: Mapping[str, str] | None = None,
    config: Path | None = None,
    home: Path | None = None,
    poll_interval: float = POLL_INTERVAL_S,
    now_fn: Callable[[], float] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
    _label_map: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Run one synchronous N-arm blind cold judge session for `exp_id`.

    Runs entirely in the CLI process (no `supervisor.STAGES` change). Spawns a single
    `role = "reviewer"` (`allow_subcluster = False`) session with `order_id = exp_id` (Decision
    E12) inside an isolated `base_sha` checkout (`tree/`) alongside anonymized `inputs/`, waits
    until `cluster judge` commits or `timeout` elapses, counts transcript usage, stops/removes
    the session, removes `tree/`, and restores experiment `judging -> running`.
    """
    clock = db.now if now_fn is None else now_fn
    sleeper = time.sleep if sleep_fn is None else sleep_fn

    req = _validate_judge_request(
        conn,
        exp_id,
        vendor=vendor,
        model=model,
        effort=effort,
        timeout=timeout,
        bundle_ref=bundle_ref,
        env=env,
        home=home,
    )
    ch = req.ch
    vendor_name = req.vendor_name
    v = req.vendor
    bundle = req.bundle
    judge_model = req.judge_model
    judge_effort = req.judge_effort
    base_env = req.base_env
    resolved_bin = cluster_bin or exe.resolve_cluster_bin()
    exp = req.exp
    arms = req.arms

    arm_names = [str(a["arm_name"]) for a in arms]
    if _label_map is None:
        resolved_seed, label_map = shuffle_arms(arm_names, seed=seed)
    else:
        if seed is None:
            resolved_seed = secrets.randbelow(2**31)
        elif not _is_strict_int(seed):
            raise VerbError("bad_args", detail="seed must be an integer")
        else:
            resolved_seed = seed
        if not isinstance(_label_map, Mapping):
            raise VerbError("bad_args", detail="_label_map must be a mapping")
        expected_labels = arm_labels(len(arm_names))
        if (
            set(_label_map.keys()) != set(expected_labels)
            or set(_label_map.values()) != set(arm_names)
        ):
            raise VerbError(
                "bad_args",
                detail="_label_map must map exact arm labels to exact experiment arms",
            )
        label_map = {lbl: _label_map[lbl] for lbl in expected_labels}
    judgement_id = ids.new_id("judgement")
    judge_cid = ids.new_id("cluster")
    session_id = ids.new_id("session")
    start_ts = clock()

    with db.write(conn):
        conn.execute(
            "INSERT INTO experiment_judgements (judgement_id, exp_id, session_id, judge_vendor,"
            " judge_model, judge_effort, seed, label_map_json, state, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)",
            (judgement_id, exp_id, session_id, vendor_name, judge_model, judge_effort,
             resolved_seed, json.dumps(label_map, sort_keys=True), start_ts),
        )
        machines.move_experiment(
            conn, exp_id, "running", "judging", reason="judge",
            fields={"judgement_id": judgement_id}, now=start_ts,
        )

    root = judge_dir(exp_id, judgement_id, ch)
    tree = root / "tree"
    sess_name = f"{judge_cid}-reviewer-{judgement_id}-1"
    session_inserted = False
    trusted = False
    started_short: str | None = None

    try:
        workspace = prepare_judge_workspace(
            conn, exp, arms, label_map, judgement_id,
            bundle=bundle, repo_source=repo_source, home=ch,
        )
        prompt_text = build_judge_prompt(judgement_id, workspace)
        if len(prompt_text.encode("utf-8")) <= sessions.PROMPT_ARGV_LIMIT:
            prompt_arg = prompt_text
        else:
            prompt_file = workspace.inputs / "prompt.md"
            _write_readonly(prompt_file, prompt_text)
            prompt_arg = (
                f"Your full blind-judging instructions are in {prompt_file} "
                "(also accessible at ../inputs/prompt.md): read that whole file first and "
                "follow it exactly."
            )

        settings_file = root / "settings" / f"{session_id}.json"
        branch = judge_branch(judge_cid, exp_id, judgement_id)
        ctx = harness.SessionContext(
            role="reviewer",
            session_id=session_id,
            cluster_home=str(ch),
            home=str(Path.home()),
            branch=branch,
            settings_path=str(settings_file),
            cluster_bin=resolved_bin,
            model=judge_model,
            effort=judge_effort,
            allow_subcluster=False,
        )
        composed = v.compose(bundle, "reviewer", ctx)
        composed.write()
        # Record deterministic vendor transcript paths (agy, codex) upfront so first-tool-call
        # submissions never lose usage accounting before PostToolUse/Stop fires.
        composed_transcript = composed.settings.get("transcript")
        initial_transcript = (
            composed_transcript
            if isinstance(composed_transcript, str) and composed_transcript.startswith("/")
            else None
        )

        ts_spawn = clock()
        judge_seal = integrity.session_seal(
            session_id, exp_id, "reviewer", None, str(tree), home=ch)
        with db.write(conn):
            conn.execute(
                "INSERT INTO sessions (session_id, name, order_id, task_id, role,"
                " parent_session_id, cwd, settings_path, transcript_path, state, bundle, model,"
                " effort, vendor, created_at, seal)"
                " VALUES (?, ?, ?, NULL, 'reviewer', NULL, ?, ?, ?, 'spawning', ?, ?, ?, ?, ?,"
                " ?)",
                (session_id, sess_name, exp_id, str(tree), str(settings_file), initial_transcript,
                 bundle.ref, judge_model, judge_effort, vendor_name, ts_spawn, judge_seal),
            )
            session_inserted = True
            events.append(
                conn, "session", project=exp["project"], order_id=exp_id, ts=ts_spawn,
                session_id=session_id, role="reviewer", task_id=None, parent_session_id=None,
                state="spawning", model=judge_model, transcript_path=initial_transcript,
            )
            machines.move_judgement(conn, judgement_id, "pending", "running", now=ts_spawn)

        v.trust(conn, exp_id, [tree], trust_store=config, home=ch)
        trusted = True

        started_short = v.start(sess_name, composed, prompt_arg, cwd=str(tree), env=base_env)
        # Persist short_id immediately so teardown always stops/removes it even if _wait_appear
        # fails or returns None.
        with db.write(conn):
            conn.execute(
                "UPDATE sessions SET short_id = ? WHERE session_id = ? AND short_id IS NULL",
                (started_short, session_id),
            )
        entry = sessions._wait_appear(v, started_short, base_env, sessions.APPEAR_WAIT_S)
        if entry is None:
            raise sessions.StartFailed(f"judge session {started_short} never appeared in roster")
        with db.write(conn):
            conn.execute(
                "UPDATE sessions SET claude_session_id = ?, short_id = ? WHERE session_id = ?",
                (entry.session_id, entry.short_id, session_id),
            )

        # Synchronous wait loop until judgement completes, fails, session dies, or timeout
        deadline = clock() + float(timeout)
        grace_deadline: float | None = None
        while True:
            j_row = conn.execute(
                "SELECT state, error FROM experiment_judgements WHERE judgement_id = ?",
                (judgement_id,),
            ).fetchone()
            if j_row is None or j_row["state"] == "failed":
                break
            now = clock()
            if j_row["state"] == "completed":
                # If the judge submitted on its very first tool call, PostToolUse/Stop may not
                # have recorded `transcript_path` yet: wait briefly so cost is never dropped.
                s_done = conn.execute(
                    "SELECT state, transcript_path FROM sessions WHERE session_id = ?",
                    (session_id,),
                ).fetchone()
                if (
                    s_done is None
                    or s_done["transcript_path"]
                    or s_done["state"] in (*machines.SESSION.terminal, "idle", "parked")
                ):
                    break
                if grace_deadline is None:
                    grace_deadline = min(deadline, now + TRANSCRIPT_GRACE_S)
                grace_rem = grace_deadline - now
                if grace_rem <= 0:
                    break
                sleeper(min(poll_interval, 0.25, grace_rem))
                continue
            if now >= deadline:
                _fail_judgement(
                    conn, judgement_id,
                    f"judge timed out after {int(round(timeout))}s without submitting",
                    now,
                )
                break
            s_row = conn.execute(
                "SELECT state, short_id, last_turn_at FROM sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if s_row is not None and s_row["state"] in machines.SESSION.terminal:
                # Re-check judgement once in case `cluster judge` raced right before exit
                j_again = conn.execute(
                    "SELECT state FROM experiment_judgements WHERE judgement_id = ?",
                    (judgement_id,),
                ).fetchone()
                if j_again is not None and j_again["state"] not in machines.JUDGEMENT.terminal:
                    _fail_judgement(
                        conn, judgement_id,
                        f"judge session {s_row['state']} before submitting judgement",
                        now,
                    )
                break
            if (s_row is not None and s_row["state"] == "idle"
                    and s_row["last_turn_at"] is not None
                    and now - float(s_row["last_turn_at"]) >= IDLE_GRACE_S):
                # Re-check judgement before failing to avoid racing with `cluster judge`
                j_again = conn.execute(
                    "SELECT state FROM experiment_judgements WHERE judgement_id = ?",
                    (judgement_id,),
                ).fetchone()
                if j_again is None or j_again["state"] in machines.JUDGEMENT.terminal:
                    break
                try:
                    live_row = roster.by_short(v.roster(base_env), str(s_row["short_id"] or ""))
                except roster.RosterError:
                    live_row = None
                # After Stop moved the session to `idle` (+ grace), both dead processes and
                # live idle processes/holders (claude --bg / agy / codex with status != 'busy')
                # have finished their turn without submitting a judgement.
                if live_row is None or not live_row.alive or live_row.status != "busy":
                    _fail_judgement(
                        conn, judgement_id,
                        "judge session finished its turn without calling cluster judge",
                        now,
                    )
                    break
            sleeper(min(poll_interval, max(0.0, deadline - now)))
    except BaseException as exc:
        msg = (str(exc.fields.get("detail") or exc) if isinstance(exc, VerbError) else str(exc))
        _fail_judgement(conn, judgement_id, f"{type(exc).__name__}: {msg}", clock())
        if not isinstance(exc, VerbError):
            raise
    finally:
        # Stop/remove judge session (including unrecorded starts) & count transcript usage
        stopped_shorts: set[str] = set()
        if session_inserted:
            cur_row = conn.execute(
                "SELECT short_id FROM sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
            rec_short = str(cur_row["short_id"]) if cur_row and cur_row["short_id"] else None
            try:
                sessions.stop(conn, session_id, end=True, remove=True, env=base_env, home=ch)
                if rec_short:
                    stopped_shorts.add(rec_short)
            except Exception:  # noqa: BLE001 - best-effort teardown
                sessions.count_final_usage(conn, session_id, home=ch)
        to_stop: list[str] = []
        if started_short and started_short not in stopped_shorts:
            to_stop.append(started_short)
        try:
            for r_entry in roster.by_name(v.roster(base_env), sess_name):
                if (r_entry.short_id and r_entry.short_id not in stopped_shorts
                        and r_entry.short_id not in to_stop):
                    to_stop.append(r_entry.short_id)
        except Exception:  # noqa: BLE001
            pass
        for sh in to_stop:
            try:
                v.stop(sh, base_env, sessions.STOP_WAIT_S)
                v.remove(sh, base_env)
            except Exception:  # noqa: BLE001
                pass
        if session_inserted:
            _backfill_claude_transcript_path(conn, session_id, base_env)
            sessions.count_final_usage(conn, session_id, home=ch)
        if trusted:
            try:
                v.untrust(conn, exp_id, [tree], trust_store=config, home=ch)
            except Exception:  # noqa: BLE001
                pass
        shutil.rmtree(tree, ignore_errors=True)
        _restore_experiment_running(conn, exp_id, clock())

    final_j = conn.execute(
        "SELECT * FROM experiment_judgements WHERE judgement_id = ?", (judgement_id,)
    ).fetchone()
    assert final_j is not None
    cost_usd, usage = _judge_usage_and_cost(conn, session_id, ch)
    if final_j["state"] != "completed":
        raise VerbError(
            "judge_failed",
            exp_id=exp_id,
            judgement_id=judgement_id,
            session_id=session_id,
            state=final_j["state"],
            detail=final_j["error"] or "judgement did not complete",
        )
    return {
        "ok": True,
        "contract": CONTRACT,
        "exp_id": exp_id,
        "judgement_id": judgement_id,
        "session_id": session_id,
        "state": "completed",
        "judge_vendor": final_j["judge_vendor"],
        "judge_model": final_j["judge_model"],
        "judge_effort": final_j["judge_effort"],
        "seed": final_j["seed"],
        "label_map": json.loads(final_j["label_map_json"]),
        "winner_arm": final_j["winner_arm"],
        "ranking": json.loads(final_j["ranking_json"]),
        "scores": json.loads(final_j["scores_json"]),
        "cost_usd": cost_usd,
        "usage": usage,
        "completed_at": final_j["completed_at"],
    }


def aggregate_panel(
    passes: Sequence[Mapping[str, Any]],
    arm_names: Sequence[str],
) -> dict[str, Any]:
    """Aggregate K shuffled judge passes into consensus winner, position-bias flags, Borda
    ranking, mean rubric scores, deduplicated external bugs, and total cost."""
    if not passes:
        raise VerbError("bad_args", detail="passes must be non-empty")
    arms_list = list(arm_names)
    if len(arms_list) < 2:
        raise VerbError("bad_args", detail="arm_names must contain at least 2 arms")
    if len(set(arms_list)) != len(arms_list):
        raise VerbError("bad_args", detail="arm_names must be unique")

    k = len(passes)
    n = len(arms_list)
    arm_set = set(arms_list)

    vote_counts: dict[str, int] = {}
    distinct_winners: set[str] = set()
    distinct_rankings: set[tuple[str, ...]] = set()
    borda_scores: dict[str, int] = {a: 0 for a in arms_list}
    dim_totals: dict[str, dict[str, list[float]]] = {
        a: {d: [] for d in RUBRIC_DIMS} for a in arms_list
    }
    bug_records: dict[str, dict[tuple[str, str, int | None, str], dict[str, Any]]] = {
        a: {} for a in arms_list
    }
    bug_passes: dict[str, dict[tuple[str, str, int | None, str], set[int]]] = {
        a: {} for a in arms_list
    }
    costs: list[float] = []
    all_costs_present = True
    pass_summaries: list[dict[str, Any]] = []

    for pass_idx, p in enumerate(passes):
        winner = p.get("winner_arm")
        if not isinstance(winner, str) or (winner != "tie" and winner not in arm_set):
            raise VerbError(
                "bad_args",
                detail=f"pass {pass_idx + 1} has invalid winner_arm {winner!r}",
            )
        vote_counts[winner] = vote_counts.get(winner, 0) + 1
        distinct_winners.add(winner)

        ranking = p.get("ranking")
        if (
            not isinstance(ranking, Sequence)
            or isinstance(ranking, str)
            or len(ranking) != n
            or set(ranking) != arm_set
        ):
            raise VerbError(
                "bad_args",
                detail=f"pass {pass_idx + 1} ranking must be a permutation of"
                       f" {sorted(arm_set)}",
            )
        ranking_list = list(ranking)
        distinct_rankings.add(tuple(ranking_list))
        for rank_idx, arm_name in enumerate(ranking_list):
            borda_scores[arm_name] += n - 1 - rank_idx

        scores_doc = p.get("scores")
        if not isinstance(scores_doc, Mapping) or not isinstance(scores_doc.get("arms"), Mapping):
            raise VerbError(
                "bad_args",
                detail=f"pass {pass_idx + 1} must contain scores.arms mapping",
            )
        arms_doc = scores_doc["arms"]
        for arm_name in arms_list:
            arm_entry = arms_doc.get(arm_name)
            if not isinstance(arm_entry, Mapping):
                raise VerbError(
                    "bad_args",
                    detail=f"pass {pass_idx + 1} missing scores.arms.{arm_name}",
                )
            arm_scores = arm_entry.get("scores")
            if not isinstance(arm_scores, Mapping):
                raise VerbError(
                    "bad_args",
                    detail=f"pass {pass_idx + 1} missing scores.arms.{arm_name}.scores",
                )
            for dim in RUBRIC_DIMS:
                val = arm_scores.get(dim)
                if isinstance(val, bool) or not isinstance(val, int | float):
                    raise VerbError(
                        "bad_args",
                        detail=f"pass {pass_idx + 1} scores.arms.{arm_name}.scores.{dim}"
                               " must be numeric",
                    )
                dim_totals[arm_name][dim].append(float(val))

            raw_bugs = arm_entry.get("external_bugs") or []
            if not isinstance(raw_bugs, Sequence) or isinstance(raw_bugs, str):
                raise VerbError(
                    "bad_args",
                    detail=f"pass {pass_idx + 1} scores.arms.{arm_name}.external_bugs"
                           " must be a sequence",
                )
            for bug in raw_bugs:
                if not isinstance(bug, Mapping):
                    continue
                sev = str(bug.get("severity") or "")
                file_trimmed = str(bug.get("file") or "").strip()
                line_raw = bug.get("line")
                line_val = (
                    int(line_raw)
                    if isinstance(line_raw, int) and not isinstance(line_raw, bool)
                    else None
                )
                desc_trimmed = str(bug.get("description") or "").strip()
                normalized_desc = " ".join(desc_trimmed.lower().split())
                key = (sev, file_trimmed, line_val, normalized_desc)
                if key not in bug_records[arm_name]:
                    bug_records[arm_name][key] = {
                        "severity": sev,
                        "file": file_trimmed,
                        "line": line_val,
                        "description": desc_trimmed,
                    }
                    bug_passes[arm_name][key] = {pass_idx}
                else:
                    bug_passes[arm_name][key].add(pass_idx)

        cost = p.get("cost_usd")
        if (
            isinstance(cost, bool)
            or not isinstance(cost, int | float)
            or not math.isfinite(float(cost))
        ):
            all_costs_present = False
        elif all_costs_present:
            costs.append(float(cost))

        raw_lmap = p.get("label_map")
        pass_summaries.append({
            "pass_index": pass_idx + 1,
            "judgement_id": p.get("judgement_id"),
            "session_id": p.get("session_id"),
            "seed": p.get("seed"),
            "label_map": dict(raw_lmap) if isinstance(raw_lmap, Mapping) else None,
            "winner_arm": winner,
            "ranking": ranking_list,
            "cost_usd": cost,
            "completed_at": p.get("completed_at"),
        })

    consensus_winner = "tie"
    for candidate, count in vote_counts.items():
        if candidate != "tie" and count * 2 > k:
            consensus_winner = candidate
            break

    winner_flip = len(distinct_winners) > 1
    ranking_flip = len(distinct_rankings) > 1
    position_bias_detected = bool(winner_flip or ranking_flip)
    max_winner_count = (
        vote_counts[consensus_winner]
        if consensus_winner != "tie"
        else max(vote_counts.values())
    )
    agreement_rate = round(max_winner_count / k, 4)

    mean_rubric_scores: dict[str, dict[str, float]] = {}
    raw_overall_means: dict[str, float] = {}
    for arm_name in arms_list:
        per_dim: dict[str, float] = {}
        all_vals: list[float] = []
        for dim in RUBRIC_DIMS:
            vals = dim_totals[arm_name][dim]
            per_dim[dim] = round(sum(vals) / len(vals), 2)
            all_vals.extend(vals)
        raw_mean = sum(all_vals) / len(all_vals)
        raw_overall_means[arm_name] = raw_mean
        per_dim["mean"] = round(raw_mean, 2)
        mean_rubric_scores[arm_name] = per_dim

    borda_ranking = sorted(
        arms_list,
        key=lambda a: (
            -borda_scores[a],
            -mean_rubric_scores[a]["mean"],
            -raw_overall_means[a],
            a,
        ),
    )

    external_bugs: dict[str, list[dict[str, Any]]] = {}
    for arm_name in arms_list:
        arm_bugs: list[dict[str, Any]] = []
        for key, rec in bug_records[arm_name].items():
            seen = len(bug_passes[arm_name][key])
            arm_bugs.append({
                **rec,
                "seen_in_passes": seen,
                "pass_fraction": round(seen / k, 4),
            })
        arm_bugs.sort(
            key=lambda b: (
                _SEVERITY_RANK.get(b["severity"], len(BUG_SEVERITIES)),
                -b["seen_in_passes"],
                b["file"],
                b["line"] or 0,
                b["description"].lower(),
            )
        )
        external_bugs[arm_name] = arm_bugs

    total_cost_usd: float | None = round(sum(costs), 4) if all_costs_present else None

    return {
        "consensus_winner": consensus_winner,
        "agreement_rate": agreement_rate,
        "position_bias_detected": position_bias_detected,
        "winner_flip": winner_flip,
        "ranking_flip": ranking_flip,
        "borda_scores": borda_scores,
        "borda_ranking": borda_ranking,
        "mean_rubric_scores": mean_rubric_scores,
        "external_bugs": external_bugs,
        "total_cost_usd": total_cost_usd,
        "passes": pass_summaries,
    }


def run_judge_panel(
    conn: sqlite3.Connection,
    exp_id: str,
    *,
    permutations: int,
    vendor: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    seed: int | None = None,
    timeout: float = DEFAULT_TIMEOUT_S,
    bundle_ref: str | None = None,
    repo_source: str | None = None,
    cluster_bin: str | None = None,
    env: Mapping[str, str] | None = None,
    config: Path | None = None,
    home: Path | None = None,
    poll_interval: float = POLL_INTERVAL_S,
    now_fn: Callable[[], float] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
) -> dict[str, Any]:
    """Run `permutations` sequential shuffled blind cold judge passes for `exp_id` and
    aggregate them into a position-bias-aware panel result."""
    if not (_is_strict_int(permutations) and 1 <= permutations <= MAX_PERMUTATIONS):
        raise VerbError(
            "bad_args",
            detail=f"permutations must be an integer between 1 and {MAX_PERMUTATIONS}",
        )
    if permutations == 1:
        return run_judge(
            conn,
            exp_id,
            vendor=vendor,
            model=model,
            effort=effort,
            seed=seed,
            timeout=timeout,
            bundle_ref=bundle_ref,
            repo_source=repo_source,
            cluster_bin=cluster_bin,
            env=env,
            config=config,
            home=home,
            poll_interval=poll_interval,
            now_fn=now_fn,
            sleep_fn=sleep_fn,
        )
    if seed is not None and not _is_strict_int(seed):
        raise VerbError("bad_args", detail="seed must be an integer")

    req = _validate_judge_request(
        conn,
        exp_id,
        vendor=vendor,
        model=model,
        effort=effort,
        timeout=timeout,
        bundle_ref=bundle_ref,
        env=env,
        home=home,
    )
    arm_names = [str(a["arm_name"]) for a in req.arms]

    if seed is not None:
        pass_seeds = [seed + i for i in range(permutations)]
    else:
        seen_seeds: set[int] = set()
        pass_seeds = []
        while len(pass_seeds) < permutations:
            cand = secrets.randbelow(2**31)
            if cand not in seen_seeds:
                seen_seeds.add(cand)
                pass_seeds.append(cand)

    pass_label_maps = _plan_pass_label_maps(arm_names, pass_seeds)
    clock = db.now if now_fn is None else now_fn
    pass_results: list[dict[str, Any]] = []
    completed_judgement_ids: list[str] = []

    for pass_idx, (pass_seed, pass_lmap) in enumerate(
        zip(pass_seeds, pass_label_maps, strict=True), start=1
    ):
        try:
            res = run_judge(
                conn,
                exp_id,
                vendor=vendor,
                model=model,
                effort=effort,
                seed=pass_seed,
                timeout=timeout,
                bundle_ref=bundle_ref,
                repo_source=repo_source,
                cluster_bin=cluster_bin,
                env=env,
                config=config,
                home=home,
                poll_interval=poll_interval,
                now_fn=now_fn,
                sleep_fn=sleep_fn,
                _label_map=pass_lmap,
            )
        except Exception as exc:
            _restore_experiment_running(conn, exp_id, clock())
            extra: dict[str, Any] = {}
            if isinstance(exc, VerbError):
                detail_msg = str(exc.fields.get("detail") or exc.error)
                if "judgement_id" in exc.fields:
                    extra["judgement_id"] = exc.fields["judgement_id"]
            else:
                detail_msg = f"{type(exc).__name__}: {exc}"
            raise VerbError(
                "judge_failed",
                exp_id=exp_id,
                permutations=permutations,
                failed_pass=pass_idx,
                completed_judgement_ids=list(completed_judgement_ids),
                detail=f"pass {pass_idx}/{permutations} failed: {detail_msg}",
                **extra,
            ) from exc
        except BaseException:
            _restore_experiment_running(conn, exp_id, clock())
            raise
        pass_results.append(res)
        if isinstance(res.get("judgement_id"), str):
            completed_judgement_ids.append(res["judgement_id"])

    aggregated = aggregate_panel(pass_results, arm_names)
    return {
        "ok": True,
        "contract": CONTRACT,
        "exp_id": exp_id,
        "permutations": permutations,
        "judge_vendor": pass_results[0]["judge_vendor"],
        "judge_model": pass_results[0]["judge_model"],
        "judge_effort": pass_results[0]["judge_effort"],
        **aggregated,
    }


# -- CLI subcommand (`cluster exp judge <exp_id> ...`)


def render_judge(result: dict[str, Any]) -> str:
    ranking = " > ".join(result.get("ranking") or [])
    scores_doc = result.get("scores") or {}
    rationale = scores_doc.get("rationale") or ""
    cost = f"${result['cost_usd']:,.4f}" if isinstance(result.get("cost_usd"), int | float) \
        else "-"
    lines = [
        f"judgement {result['judgement_id']} ({result['state']}) for {result['exp_id']}",
        f"  judge: {result['judge_vendor']} / {result.get('judge_model') or '-'}"
        f" / {result.get('judge_effort') or '-'}  seed: {result['seed']}  cost: {cost}",
        f"  winner: {result.get('winner_arm') or '-'}",
        f"  ranking: {ranking or '-'}",
    ]
    arms = scores_doc.get("arms") if isinstance(scores_doc, dict) else None
    if isinstance(arms, dict):
        lines.append("")
        for arm_name in result.get("ranking") or list(arms.keys()):
            entry = arms.get(arm_name) or {}
            sc = entry.get("scores") or {}
            vals = [sc[d] for d in RUBRIC_DIMS if isinstance(sc.get(d), int)]
            mean = f"{sum(vals) / len(vals):.2f}" if vals else "-"
            bugs = entry.get("external_bugs") or []
            blockers = sum(
                1 for b in bugs if isinstance(b, dict) and b.get("severity") == "blocker"
            )
            dims_s = ", ".join(f"{d}={sc.get(d)}" for d in RUBRIC_DIMS)
            lines.append(
                f"  - {arm_name}: mean={mean} ({dims_s})  bugs={len(bugs)} (blockers={blockers})"
            )
    if rationale:
        lines.append(f"\n  rationale: {rationale}")
    return "\n".join(lines)


def render_judge_panel(result: dict[str, Any]) -> str:
    total_cost_raw = result.get("total_cost_usd")
    total_cost = (
        f"${total_cost_raw:,.4f}"
        if isinstance(total_cost_raw, int | float) and not isinstance(total_cost_raw, bool)
        else "-"
    )
    agreement_raw = result.get("agreement_rate")
    agreement_s = (
        f"{agreement_raw * 100:.1f}%"
        if isinstance(agreement_raw, int | float) and not isinstance(agreement_raw, bool)
        else "-"
    )
    bias = bool(result.get("position_bias_detected"))
    w_flip = bool(result.get("winner_flip"))
    r_flip = bool(result.get("ranking_flip"))
    bias_s = (
        f"YES (winner_flip={w_flip}, ranking_flip={r_flip})"
        if bias
        else f"no (winner_flip={w_flip}, ranking_flip={r_flip})"
    )
    borda_ranking = result.get("borda_ranking") or []
    borda_scores = result.get("borda_scores") or {}
    borda_s = " > ".join(
        f"{arm} ({borda_scores.get(arm, 0)} pts)" for arm in borda_ranking
    )
    lines = [
        f"judge panel ({result['permutations']} permutations) for {result['exp_id']}",
        f"  judge: {result.get('judge_vendor') or '-'} / {result.get('judge_model') or '-'}"
        f" / {result.get('judge_effort') or '-'}  total cost: {total_cost}",
        f"  consensus winner: {result.get('consensus_winner') or '-'}  agreement: {agreement_s}",
        f"  position bias: {bias_s}",
        f"  borda ranking: {borda_s or '-'}",
    ]
    mean_scores = result.get("mean_rubric_scores") or {}
    ext_bugs = result.get("external_bugs") or {}
    arm_order = list(borda_ranking) if borda_ranking else list(mean_scores.keys())
    if arm_order:
        lines.append("")
        lines.append("  mean rubric scores:")
        for arm_name in arm_order:
            sc = mean_scores.get(arm_name) or {}
            mean_val = sc.get("mean")
            mean_s = (
                f"{mean_val:.2f}"
                if isinstance(mean_val, int | float) and not isinstance(mean_val, bool)
                else "-"
            )
            dims_s = ", ".join(
                f"{d}={sc[d]:.2f}"
                if isinstance(sc.get(d), int | float) and not isinstance(sc.get(d), bool)
                else f"{d}=-"
                for d in RUBRIC_DIMS
            )
            bugs = ext_bugs.get(arm_name) or []
            blockers = sum(
                1 for b in bugs if isinstance(b, dict) and b.get("severity") == "blocker"
            )
            lines.append(
                f"  - {arm_name}: mean={mean_s} ({dims_s})"
                f"  bugs={len(bugs)} (blockers={blockers})"
            )
    passes_list = result.get("passes") or []
    if passes_list:
        lines.append("")
        lines.append("  passes:")
        for p in passes_list:
            p_cost_raw = p.get("cost_usd")
            p_cost = (
                f"${p_cost_raw:,.4f}"
                if isinstance(p_cost_raw, int | float) and not isinstance(p_cost_raw, bool)
                else "-"
            )
            p_rank = " > ".join(p.get("ranking") or []) or "-"
            lmap = p.get("label_map")
            lmap_s = (
                ", ".join(f"{k}={v}" for k, v in lmap.items())
                if isinstance(lmap, Mapping)
                else "-"
            )
            lines.append(
                f"  - pass {p.get('pass_index')}: {p.get('judgement_id') or '-'}"
                f"  seed={p.get('seed')}  winner={p.get('winner_arm') or '-'}"
                f"  ranking={p_rank}  cost={p_cost}  labels=[{lmap_s}]"
            )
    return "\n".join(lines)


class _ArgsError(Exception):
    pass


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise _ArgsError(message)


def _positive_float(value: str) -> float:
    try:
        n = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a number: {value!r}") from None
    if not 0 < n <= 24 * 3600:
        raise argparse.ArgumentTypeError(f"{value} must be between 0 and 86400 seconds")
    return n


def _permutations_int(value: str) -> int:
    try:
        n = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not an integer: {value!r}") from None
    if not 1 <= n <= MAX_PERMUTATIONS:
        raise argparse.ArgumentTypeError(
            f"permutations must be between 1 and {MAX_PERMUTATIONS}, got {n}"
        )
    return n


def judge_subcommand(argv: list[str]) -> int:
    """CLI entry point for `cluster exp judge <exp_id> ...`"""
    as_json = "--json" in argv
    p = _Parser(
        prog="cluster exp judge",
        description="run a synchronous N-arm blind cold judge over an experiment's arms",
    )
    p.add_argument("exp_id")
    p.add_argument("--vendor", help="judge vendor (default: claude)")
    p.add_argument("--model", help="judge model override")
    p.add_argument("--effort", help="judge effort override")
    p.add_argument("--seed", type=int, help="deterministic shuffle seed")
    p.add_argument(
        "--permutations",
        type=_permutations_int,
        default=1,
        help=f"number of shuffled judge passes to aggregate (1..{MAX_PERMUTATIONS}, default: 1)",
    )
    p.add_argument("--timeout", type=_positive_float, default=DEFAULT_TIMEOUT_S,
                   help=f"timeout in seconds (default: {int(DEFAULT_TIMEOUT_S)})")
    p.add_argument("--json", action="store_true", help="print one JSON object on one line")

    try:
        ns = p.parse_args(argv)
    except _ArgsError as exc:
        boundary.emit({"ok": False, "error": "bad_args", "detail": str(exc)}, as_json)
        return boundary.BAD_ARGS
    except SystemExit as exc:
        return int(exc.code or 0)

    def body() -> dict[str, Any]:
        conn = db.connect()
        try:
            if ns.permutations == 1:
                return run_judge(
                    conn,
                    ns.exp_id,
                    vendor=ns.vendor,
                    model=ns.model,
                    effort=ns.effort,
                    seed=ns.seed,
                    timeout=ns.timeout,
                )
            return run_judge_panel(
                conn,
                ns.exp_id,
                permutations=ns.permutations,
                vendor=ns.vendor,
                model=ns.model,
                effort=ns.effort,
                seed=ns.seed,
                timeout=ns.timeout,
            )
        finally:
            conn.close()

    renderer = render_judge if ns.permutations == 1 else render_judge_panel
    return boundary.guarded(body, ns.json, renderer)


#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
