# cluster hook protocol 1
"""N-arm experiments (`cluster exp`): harness snapshotting, lifecycle verbs, and CLI dispatcher

Implements Decisions E1, E3, E5, E6, E13, and E15 (`docs/decisions/experiments.md`):
- Per-arm harness snapshotting via `HarnessProvider` / `BundleHarnessProvider` /
  `resolve_arm_harness()` with deterministic `bundle_hash` and forward-compatible `avenv` seam.
- Atomic `push` (resolve `base_sha` once, validate all N arms inside one `BEGIN IMMEDIATE`
  transaction, insert experiment + arms + N held orders, optionally `--release` atomically).
- Mode-S idempotent `release`, `pick` (marks winner, enqueues mode-A cancel for N-1 losers,
  prints copy-pasteable `gh` commands without touching final PRs), and `cancel` (cancels all N).
- Read-only `status` (v4-safe), `summary` (`exp_report.build_summary`) and `exp_verb` CLI
  dispatcher (including lazy `judge` hook).
"""

import argparse
import hashlib
import importlib
import importlib.util
import json
import os
import re
import sqlite3
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NoReturn, Protocol

from . import (
    CONTRACT,
    boundary,
    client_commands,
    db,
    events,
    expfile,
    gitcmd,
    harness,
    home,
    idempotency,
    ids,
    machines,
    orders,
)
from . import status as status_mod
from .errors import VerbError

_SHA = re.compile(r"^[0-9a-f]{40}$")
SUBCOMMANDS = ("push", "release", "status", "report", "summary", "judge", "pick", "cancel")


# -- per-arm harness snapshotting & forward-compatible avenv seam (Decision E15)


@dataclass(frozen=True)
class ResolvedHarness:
    """Immutable content-addressed harness snapshot stored in `experiment_arms.harness_spec_json`"""

    kind: str               # "bundle" (Phase 1) | "avenv" (future)
    label: str              # arm.harness_label or "<bundle_name>@<bundle_version>"
    bundle_ref: str         # passed to orders.PushArgs.bundle (e.g. "default@1")
    bundle_name: str        # manifest["name"]
    bundle_version: str     # manifest["version"]
    bundle_hash: str        # sha256 over canonical manifest.json + sorted agents/*.md bytes
    source: dict[str, Any]  # provider provenance (no raw absolute host paths)

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "label": self.label,
            "bundle_ref": self.bundle_ref,
            "bundle_name": self.bundle_name,
            "bundle_version": self.bundle_version,
            "bundle_hash": self.bundle_hash,
            "source": dict(self.source),
        }


class HarnessProvider(Protocol):
    """Provider boundary for resolving an arm's harness input into a `ResolvedHarness`"""

    def resolve(self, cluster_home: Path, arm: expfile.ArmSpec) -> ResolvedHarness: ...


def compute_bundle_hash(bundle: harness.Bundle) -> str:
    """Deterministic sha256 hex digest over canonical `manifest.json` + sorted `agents/*.md`
    bytes from the resolved bundle directory"""
    h = hashlib.sha256()
    canonical_manifest = json.dumps(
        bundle.manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    h.update(b"manifest.json\0")
    h.update(f"{len(canonical_manifest)}\0".encode("ascii"))
    h.update(canonical_manifest)
    agents_dir = bundle.root / "agents"
    if agents_dir.is_dir():
        agent_files = sorted(p for p in agents_dir.glob("*.md") if p.is_file())
        rel_paths = [f"agents/{p.name}" for p in agent_files]
    else:
        rel_paths = sorted({spec["agent"] for spec in bundle.roles.values()})
    for rel in rel_paths:
        data = (bundle.root / rel).read_bytes()
        h.update(b"\0")
        h.update(rel.encode("utf-8"))
        h.update(b"\0")
        h.update(f"{len(data)}\0".encode("ascii"))
        h.update(data)
    return h.hexdigest()


class BundleHarnessProvider:
    """Phase 1 provider resolving `bundle = "<name>@<version>"` from `$CLUSTER_HOME`"""

    def resolve(self, cluster_home: Path, arm: expfile.ArmSpec) -> ResolvedHarness:
        ref = arm.bundle or harness.DEFAULT_REF
        problems = harness.ref_errors(cluster_home, arm.bundle)
        if problems:
            raise VerbError("bad_bundle", arm=arm.arm_name, detail="; ".join(problems))
        root = harness.bundle_dir(cluster_home, ref)
        try:
            bundle = harness.load(root)
        except harness.BundleError as exc:
            raise VerbError("bad_bundle", arm=arm.arm_name, detail="; ".join(exc.errors)) from exc
        bundle_name = str(bundle.manifest["name"])
        bundle_version = str(bundle.manifest["version"])
        bundle_ref = bundle.ref
        is_packaged = root.resolve() == harness.DEFAULT_BUNDLE_DIR.resolve()
        return ResolvedHarness(
            kind="bundle",
            label=arm.harness_label or bundle_ref,
            bundle_ref=bundle_ref,
            bundle_name=bundle_name,
            bundle_version=bundle_version,
            bundle_hash=compute_bundle_hash(bundle),
            source={
                "provider": "bundle",
                "origin": "packaged_default" if is_packaged else "installed",
                "ref": bundle_ref,
            },
        )


_DEFAULT_PROVIDER = BundleHarnessProvider()


def resolve_arm_harness(cluster_home: Path, arm: expfile.ArmSpec, *,
                        provider: HarnessProvider | None = None) -> ResolvedHarness:
    """Resolve one arm's harness into an immutable `ResolvedHarness` snapshot"""
    if arm.avenv is not None:
        detail = expfile.AVENV_WITH_BUNDLE if arm.bundle is not None else expfile.AVENV_UNAVAILABLE
        raise VerbError("bad_args", arm=arm.arm_name, detail=detail)
    active = _DEFAULT_PROVIDER if provider is None else provider
    return active.resolve(cluster_home, arm)


# -- base SHA pinning (Decision E3)


def _repo_source(repo: str, override: str | None = None) -> str:
    if override is not None:
        return override
    template = os.environ.get("CLUSTER_REPO_SOURCE") or "https://github.com/{repo}.git"
    return template.format(repo=repo)


def resolve_base_sha(repo: str, default_branch: str, *, base_sha: str | None = None,
                     repo_source: str | None = None) -> str:
    """Resolve `base_sha` once as a 40-char lowercase hex SHA: explicit `--base-sha` or via
    `git ls-remote <source> refs/heads/<default_branch>` before opening any write transaction"""
    if base_sha is not None:
        sha = base_sha.strip()
        if not _SHA.match(sha):
            raise VerbError("bad_args", detail="base_sha must be a 40-char lowercase hex SHA")
        return sha
    source = _repo_source(repo, repo_source)
    ref = f"refs/heads/{default_branch}"
    try:
        out = gitcmd.run("ls-remote", source, ref, timeout=30).stdout.strip()
    except gitcmd.GitError as exc:
        raise VerbError(
            "base_sha_unavailable", repo=repo, branch=default_branch,
            detail=f"could not resolve {ref} from {source}: {exc}",
        ) from exc
    first = out.splitlines()[0] if out else ""
    sha = first.split("\t")[0].strip() if first else ""
    if not _SHA.match(sha):
        raise VerbError(
            "base_sha_unavailable", repo=repo, branch=default_branch,
            detail=f"branch {default_branch!r} not found at {source}",
        )
    return sha


# -- helpers


def _exp_row(conn: sqlite3.Connection, exp_id: str) -> sqlite3.Row:
    if not status_mod.has_table(conn, "experiments"):
        raise VerbError("unknown_experiment", exp_id=exp_id)
    row = conn.execute("SELECT * FROM experiments WHERE exp_id = ?", (exp_id,)).fetchone()
    if row is None:
        raise VerbError("unknown_experiment", exp_id=exp_id)
    return row


def _arm_rows(conn: sqlite3.Connection, exp_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM experiment_arms WHERE exp_id = ? ORDER BY arm_order, arm_name",
        (exp_id,),
    ).fetchall()


def _load_json(raw: str | None) -> Any:
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None


def _arm_push_args(spec: expfile.ExperimentSpec, arm: expfile.ArmSpec,
                   resolved_harness: ResolvedHarness, base_sha: str) -> orders.PushArgs:
    order_id = f"{spec.exp_id}--{arm.arm_name}"
    return orders.normalise(
        order_id=order_id,
        project=spec.project,
        repo=spec.repo,
        default_branch=spec.default_branch,
        title=f"{spec.title} [{arm.arm_name}]",
        brief=spec.full_brief(order_id),
        kind=spec.contract_kind,
        depends_on=spec.depends_on,
        model=arm.model,
        effort=arm.effort,
        ci_checks=spec.ci_checks,
        test_cmd=spec.test_cmd,
        ci_timeout_min=spec.ci_timeout_min,
        bundle=resolved_harness.bundle_ref,
        vendor=arm.vendor,
        role_models=arm.models,
        role_efforts=arm.efforts,
        role_subclusters=arm.subclusters,
        validation_contract=arm.validation_contract,
        experiment_id=spec.exp_id,
        base_sha=base_sha,
        local_tests=spec.local_tests,
    )


def _profile_snapshot(a: orders.PushArgs, resolved: ResolvedHarness) -> dict[str, Any]:
    return {
        "vendor": a.vendor,
        "model": a.model,
        "effort": a.effort,
        "bundle": resolved.bundle_ref,
        "harness_label": resolved.label,
        "role_models": dict(a.role_models),
        "role_efforts": dict(a.role_efforts),
        "role_subclusters": dict(a.role_subclusters),
        "validation_contract": a.validation_contract,
    }


def _arm_summary(conn: sqlite3.Connection, arm: sqlite3.Row) -> dict[str, Any]:
    order = conn.execute("SELECT * FROM orders WHERE order_id = ?", (arm["order_id"],)).fetchone()
    profile = _load_json(arm["profile_json"]) or {}
    hspec = _load_json(arm["harness_spec_json"]) or {}
    bhash = hspec.get("bundle_hash")
    return {
        "arm_name": arm["arm_name"],
        "arm_order": arm["arm_order"],
        "order_id": arm["order_id"],
        "cluster_id": None if order is None else order["cluster_id"],
        "state": None if order is None else order["state"],
        "main_pr": None if order is None else order["main_pr"],
        "description": arm["description"],
        "vendor": profile.get("vendor") or (None if order is None else status_mod.vendor_of(order)),
        "model": profile.get("model") if "model" in profile else (
            None if order is None else order["model"]),
        "effort": profile.get("effort") if "effort" in profile else (
            None if order is None else order["effort"]),
        "harness_label": hspec.get("label") or profile.get("harness_label"),
        "bundle_ref": hspec.get("bundle_ref") or profile.get("bundle"),
        "bundle_hash": bhash,
        "bundle_hash_short": bhash[:12] if isinstance(bhash, str) else None,
        "role_subclusters": profile.get("role_subclusters") or {},
        "validation_contract": profile.get("validation_contract")
        or harness.DEFAULT_VALIDATION_CONTRACT,
    }


# -- lifecycle verbs (Decisions E1, E3, E5, E6, E13)


def push(conn: sqlite3.Connection, spec: expfile.ExperimentSpec, *,
         base_sha: str | None = None, release: bool = False,
         repo_source: str | None = None, cluster_home: Path | None = None,
         provider: HarnessProvider | None = None,
         now: float | None = None) -> dict[str, Any]:
    """Atomically validate all N arms and create the experiment, arm rows, and N held orders.
    With `release=True`, atomically release all N arms in the same transaction."""
    resolved_sha = resolve_base_sha(
        spec.repo, spec.default_branch, base_sha=base_sha, repo_source=repo_source,
    )
    ch = home.cluster_home() if cluster_home is None else cluster_home
    ts = db.now() if now is None else now

    with db.write(conn):
        existing = conn.execute(
            "SELECT * FROM experiments WHERE exp_id = ?", (spec.exp_id,)
        ).fetchone()
        if existing is not None:
            same_spec = existing["spec_hash"] == spec.spec_hash
            same_sha = base_sha is None or existing["base_sha"] == resolved_sha
            if not (same_spec and same_sha):
                raise VerbError("experiment_id_reused", exp_id=spec.exp_id)
            arm_rows = _arm_rows(conn, spec.exp_id)
            return {
                "ok": True,
                "contract": CONTRACT,
                "exp_id": existing["exp_id"],
                "project": existing["project"],
                "repo": existing["repo"],
                "default_branch": existing["default_branch"],
                "title": existing["title"],
                "base_sha": existing["base_sha"],
                "state": existing["state"],
                "arms": [_arm_summary(conn, a) for a in arm_rows],
                "local_tests": spec.local_tests,
                "duplicate": True,
            }

        # Validate every arm before writing anything; any failure rolls back atomically.
        compiled: list[tuple[expfile.ArmSpec, orders.PushArgs, ResolvedHarness]] = []
        for arm in spec.arms:
            resolved_harness = resolve_arm_harness(ch, arm, provider=provider)
            bundle = harness.load(harness.bundle_dir(ch, resolved_harness.bundle_ref))
            push_args = _arm_push_args(spec, arm, resolved_harness, resolved_sha)

            problem = (
                orders._invalid(push_args)
                or orders._invalid_against_bundle(push_args, bundle)
                or orders._against_store(conn, push_args)
            )
            if problem is not None:
                reason, detail = problem
                extra = {"vendor": push_args.vendor} if reason == "unknown_vendor" else {}
                raise VerbError(
                    reason, exp_id=spec.exp_id, arm=arm.arm_name,
                    order_id=push_args.order_id, detail=detail, **extra,
                )
            dup = conn.execute(
                "SELECT 1 FROM orders WHERE order_id = ?", (push_args.order_id,)
            ).fetchone()
            if dup is not None:
                raise VerbError(
                    "order_id_reused", exp_id=spec.exp_id, arm=arm.arm_name,
                    order_id=push_args.order_id,
                    detail=f"order {push_args.order_id} already exists",
                )
            compiled.append((arm, push_args, resolved_harness))

        conn.execute(
            "INSERT INTO experiments (exp_id, project, repo, default_branch, title, brief,"
            " base_sha, state, winner_arm, spec_hash, created_at, released_at, decided_at,"
            " updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, 'held', NULL, ?, ?, NULL, NULL, ?)",
            (spec.exp_id, spec.project, spec.repo, spec.default_branch, spec.title, spec.brief,
             resolved_sha, spec.spec_hash, ts, ts),
        )

        arm_results: list[dict[str, Any]] = []
        for arm, push_args, resolved_harness in compiled:
            cluster_id = ids.new_cluster_id(
                push_args.default_branch,
                taken=lambda cid: conn.execute(
                    "SELECT 1 FROM orders WHERE cluster_id = ?", (cid,)
                ).fetchone() is not None,
            )
            orders._insert(conn, push_args, cluster_id, push_args.digest(), ts)
            profile = _profile_snapshot(push_args, resolved_harness)
            hspec_dict = resolved_harness.to_dict()
            conn.execute(
                "INSERT INTO experiment_arms (exp_id, arm_name, arm_order, order_id, description,"
                " profile_json, harness_spec_json, diff_stat_json, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?)",
                (spec.exp_id, arm.arm_name, arm.arm_order, push_args.order_id, arm.description,
                 json.dumps(profile, sort_keys=True), json.dumps(hspec_dict, sort_keys=True), ts),
            )
            arm_results.append({
                "arm_name": arm.arm_name,
                "arm_order": arm.arm_order,
                "order_id": push_args.order_id,
                "cluster_id": cluster_id,
                "state": "starting" if release else "held",
                "vendor": push_args.vendor,
                "model": push_args.model,
                "effort": push_args.effort,
                "harness": hspec_dict,
            })

        events.append(
            conn, "experiment_created", project=spec.project, ts=ts,
            exp_id=spec.exp_id, base_sha=resolved_sha,
            arms=[a["arm_name"] for a in arm_results],
            orders=[a["order_id"] for a in arm_results],
        )

        if release:
            machines.move_experiment(
                conn, spec.exp_id, "held", "running", reason="release",
                sets={"released_at": ts}, now=ts,
            )
            for a_res in arm_results:
                machines.move_order(
                    conn, a_res["order_id"], "held", "starting", reason="release",
                    sets={"released_at": ts}, now=ts,
                )

    return {
        "ok": True,
        "contract": CONTRACT,
        "exp_id": spec.exp_id,
        "project": spec.project,
        "repo": spec.repo,
        "default_branch": spec.default_branch,
        "title": spec.title,
        "base_sha": resolved_sha,
        "state": "running" if release else "held",
        "arms": arm_results,
        "local_tests": spec.local_tests,
    }


def release(conn: sqlite3.Connection, exp_id: str, command_id: str, *,
            now: float | None = None) -> dict[str, Any]:
    """Mode-S idempotent atomic release of all N held arms (Decision E6)"""
    ts = db.now() if now is None else now

    def apply() -> dict[str, Any]:
        exp = _exp_row(conn, exp_id)
        if exp["state"] != "held":
            raise VerbError(
                "invalid_state", exp_id=exp_id, state=exp["state"], accepts=["held"],
            )
        arm_rows = _arm_rows(conn, exp_id)
        if not arm_rows:
            raise VerbError("invalid_state", exp_id=exp_id, detail="experiment has no arms")
        arm_orders: list[tuple[sqlite3.Row, sqlite3.Row]] = []
        for arm in arm_rows:
            o = orders.order_row(conn, arm["order_id"])
            if o["state"] != "held":
                raise VerbError(
                    "invalid_state", exp_id=exp_id, arm=arm["arm_name"],
                    order_id=o["order_id"], state=o["state"], accepts=["held"],
                    detail=f"arm {arm['arm_name']} order {o['order_id']} is {o['state']},"
                           " expected held",
                )
            arm_orders.append((arm, o))

        machines.move_experiment(
            conn, exp_id, "held", "running", reason="release",
            sets={"released_at": ts}, now=ts,
        )
        released_arms: list[dict[str, Any]] = []
        for arm, o in arm_orders:
            moved = machines.move_order(
                conn, o["order_id"], "held", "starting", reason="release",
                sets={"released_at": ts}, now=ts,
            )
            released_arms.append({
                "arm_name": arm["arm_name"],
                "arm_order": arm["arm_order"],
                "order_id": moved["order_id"],
                "cluster_id": moved["cluster_id"],
                "state": moved["state"],
            })
        return {
            "ok": True,
            "contract": CONTRACT,
            "command_id": command_id,
            "exp_id": exp_id,
            "state": "running",
            "released_at": ts,
            "arms": released_arms,
        }

    return idempotency.run(
        conn, command_id=command_id, verb="exp_release", mode="S",
        args={"exp_id": exp_id}, order_id=None, apply=apply, now=ts,
    )


def _status_one(conn: sqlite3.Connection, exp: sqlite3.Row) -> dict[str, Any]:
    arm_rows = _arm_rows(conn, exp["exp_id"])
    latest_j: dict[str, Any] | None = None
    if status_mod.has_table(conn, "experiment_judgements"):
        j = conn.execute(
            "SELECT judgement_id, state, judge_vendor, judge_model, winner_arm, ranking_json,"
            " created_at, completed_at FROM experiment_judgements WHERE exp_id = ?"
            " ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (exp["exp_id"],),
        ).fetchone()
        if j is not None:
            latest_j = {
                "judgement_id": j["judgement_id"],
                "state": j["state"],
                "judge_vendor": j["judge_vendor"],
                "judge_model": j["judge_model"],
                "winner_arm": j["winner_arm"],
                "ranking": _load_json(j["ranking_json"]),
                "created_at": j["created_at"],
                "completed_at": j["completed_at"],
            }
    return {
        "exp_id": exp["exp_id"],
        "project": exp["project"],
        "repo": exp["repo"],
        "default_branch": exp["default_branch"],
        "title": exp["title"],
        "base_sha": exp["base_sha"],
        "base_sha_short": exp["base_sha"][:12],
        "state": exp["state"],
        "winner_arm": exp["winner_arm"],
        "created_at": exp["created_at"],
        "released_at": exp["released_at"],
        "decided_at": exp["decided_at"],
        "updated_at": exp["updated_at"],
        "arm_count": len(arm_rows),
        "arms": [_arm_summary(conn, a) for a in arm_rows],
        "latest_judgement": latest_j,
    }


def status(conn: sqlite3.Connection, exp_id: str | None = None,
           project: str | None = None) -> dict[str, Any]:
    """Read-only status of one experiment or all matching experiments (v4-safe)"""
    with db.read(conn):
        if not status_mod.has_table(conn, "experiments"):
            if exp_id is not None:
                raise VerbError("unknown_experiment", exp_id=exp_id)
            return {"ok": True, "contract": CONTRACT, "experiments": []}
        if exp_id is not None:
            row = conn.execute("SELECT * FROM experiments WHERE exp_id = ?", (exp_id,)).fetchone()
            if row is None:
                raise VerbError("unknown_experiment", exp_id=exp_id)
            if project is not None and row["project"] != project:
                raise VerbError("bad_args", detail="experiment is not in that project")
            return {"ok": True, "contract": CONTRACT, "experiment": _status_one(conn, row)}
        sql = "SELECT * FROM experiments"
        params: list[Any] = []
        if project is not None:
            sql += " WHERE project = ?"
            params.append(project)
        rows = conn.execute(sql + " ORDER BY created_at DESC, exp_id", params).fetchall()
        return {
            "ok": True,
            "contract": CONTRACT,
            "experiments": [_status_one(conn, r) for r in rows],
        }


def pick(conn: sqlite3.Connection, exp_id: str, arm_name: str, command_id: str, *,
         force: bool = False, now: float | None = None) -> dict[str, Any]:
    """Mode-S idempotent winner selection: marks experiment `decided`, enqueues mode-A `cancel`
    for all N-1 non-terminal losing arms, and returns exact copy-pasteable `gh` commands without
    closing or merging any PR targeting `default_branch` (Decision E13)"""
    ts = db.now() if now is None else now

    def apply() -> dict[str, Any]:
        exp = _exp_row(conn, exp_id)
        if exp["state"] not in ("running", "judging"):
            raise VerbError(
                "invalid_state", exp_id=exp_id, state=exp["state"],
                accepts=["running", "judging"],
            )
        arm_rows = _arm_rows(conn, exp_id)
        by_name = {a["arm_name"]: a for a in arm_rows}
        if arm_name not in by_name:
            raise VerbError(
                "unknown_arm", exp_id=exp_id, arm=arm_name,
                arms=[a["arm_name"] for a in arm_rows],
            )
        winner_arm = by_name[arm_name]
        winner_order = orders.order_row(conn, winner_arm["order_id"])
        if winner_order["state"] not in ("ready_for_main", "merged") and not force:
            raise VerbError(
                "invalid_state", exp_id=exp_id, arm=arm_name,
                order_id=winner_order["order_id"], state=winner_order["state"],
                accepts=["ready_for_main", "merged"],
                detail=f"arm {arm_name} is {winner_order['state']}, not ready_for_main/merged"
                       " (pass --force to override)",
            )

        machines.move_experiment(
            conn, exp_id, exp["state"], "decided", reason="pick",
            sets={"winner_arm": arm_name, "decided_at": ts},
            fields={"winner_arm": arm_name}, now=ts,
        )

        cancelled_arms: list[str] = []
        loser_prs: list[tuple[str, int]] = []
        for arm in arm_rows:
            if arm["arm_name"] == arm_name:
                continue
            loser_order = orders.order_row(conn, arm["order_id"])
            if loser_order["main_pr"] is not None:
                loser_prs.append((arm["arm_name"], int(loser_order["main_pr"])))
            if loser_order["state"] not in machines.CLUSTER.terminal:
                projected = client_commands.projected_state(
                    conn, loser_order["order_id"], loser_order["state"]
                )
                if projected not in machines.CLUSTER.terminal:
                    cancel_cmd_id = f"exp-pick-cancel-{exp_id}-{arm['arm_name']}"
                    client_commands.record(
                        conn, "cancel", cancel_cmd_id, {"order_id": loser_order["order_id"]},
                        now=ts,
                    )
                    cancelled_arms.append(arm["arm_name"])

        events.append(
            conn, "experiment_decided", project=exp["project"], ts=ts,
            exp_id=exp_id, winner_arm=arm_name,
            winner_order_id=winner_order["order_id"],
            cancelled_arms=cancelled_arms,
        )

        repo = exp["repo"]
        winner_pr = winner_order["main_pr"]
        next_actions: list[str] = []
        if winner_pr is not None and winner_order["state"] != "merged":
            next_actions.append(f"gh pr ready {winner_pr} --repo {repo}")
            next_actions.append(f"gh pr merge {winner_pr} --repo {repo}")
        for _loser_name, lpr in loser_prs:
            if winner_pr is not None:
                comment = f"Superseded by #{winner_pr} (experiment {exp_id})"
            else:
                comment = f"Superseded by arm {arm_name} (experiment {exp_id})"
            next_actions.append(f'gh pr close {lpr} --repo {repo} --comment "{comment}"')

        return {
            "ok": True,
            "contract": CONTRACT,
            "command_id": command_id,
            "exp_id": exp_id,
            "state": "decided",
            "winner_arm": arm_name,
            "winner_order_id": winner_order["order_id"],
            "winner_main_pr": winner_pr,
            "decided_at": ts,
            "cancelled_arms": cancelled_arms,
            "next_actions": next_actions,
        }

    return idempotency.run(
        conn, command_id=command_id, verb="exp_pick", mode="S",
        args={"exp_id": exp_id, "arm": arm_name, "force": force},
        order_id=None, apply=apply, now=ts,
    )


def cancel(conn: sqlite3.Connection, exp_id: str, command_id: str, *,
           now: float | None = None) -> dict[str, Any]:
    """Mode-S idempotent experiment cancellation: marks experiment `cancelled` and enqueues
    mode-A `cancel` for all N non-terminal arms (Decision E13)"""
    ts = db.now() if now is None else now

    def apply() -> dict[str, Any]:
        exp = _exp_row(conn, exp_id)
        if not machines.EXPERIMENT.legal(exp["state"], "cancelled"):
            raise VerbError(
                "invalid_state", exp_id=exp_id, state=exp["state"],
                accepts=["held", "running", "judging"],
            )
        arm_rows = _arm_rows(conn, exp_id)
        machines.move_experiment(
            conn, exp_id, exp["state"], "cancelled", reason="cancel", now=ts,
        )
        cancelled_arms: list[str] = []
        open_prs: list[int] = []
        for arm in arm_rows:
            o = orders.order_row(conn, arm["order_id"])
            if o["main_pr"] is not None:
                open_prs.append(int(o["main_pr"]))
            if o["state"] not in machines.CLUSTER.terminal:
                projected = client_commands.projected_state(conn, o["order_id"], o["state"])
                if projected not in machines.CLUSTER.terminal:
                    cancel_cmd_id = f"exp-cancel-{exp_id}-{arm['arm_name']}"
                    client_commands.record(
                        conn, "cancel", cancel_cmd_id, {"order_id": o["order_id"]}, now=ts,
                    )
                    cancelled_arms.append(arm["arm_name"])
        repo = exp["repo"]
        next_actions = [
            f'gh pr close {pr} --repo {repo} --comment "Experiment {exp_id} cancelled"'
            for pr in open_prs
        ]
        return {
            "ok": True,
            "contract": CONTRACT,
            "command_id": command_id,
            "exp_id": exp_id,
            "state": "cancelled",
            "cancelled_arms": cancelled_arms,
            "next_actions": next_actions,
        }

    return idempotency.run(
        conn, command_id=command_id, verb="exp_cancel", mode="S",
        args={"exp_id": exp_id}, order_id=None, apply=apply, now=ts,
    )


# -- text renderers


def _table(head: list[str], rows: list[list[str]]) -> list[str]:
    widths = [max(len(head[i]), *(len(r[i]) for r in rows)) if rows else len(head[i])
              for i in range(len(head))]
    fmt = "  ".join(f"{{:<{w}}}" for w in widths)
    return [fmt.format(*head).rstrip()] + [fmt.format(*r).rstrip() for r in rows]


def _render_exp_detail(exp: dict[str, Any]) -> list[str]:
    winner = f"  winner: {exp['winner_arm']}" if exp.get("winner_arm") else ""
    out = [
        f"experiment {exp['exp_id']} ({exp['state']}): {exp['title']}",
        f"  project: {exp['project']}  repo: {exp['repo']}  base: {exp['base_sha_short']}{winner}",
    ]
    rows = []
    for a in exp["arms"]:
        pr = f"#{a['main_pr']}" if a["main_pr"] is not None else "-"
        h = a.get("harness_label") or a.get("bundle_ref") or "-"
        bh = a.get("bundle_hash_short") or "-"
        rows.append([
            str(a["arm_order"]), a["arm_name"], a["order_id"], a["state"] or "-",
            a.get("vendor") or "-", a.get("model") or "-", a.get("effort") or "-",
            f"{h} ({bh})", pr,
        ])
    out += ["", *_table(["#", "arm", "order", "state", "vendor", "model", "effort", "harness",
                         "main_pr"], rows)]
    j = exp.get("latest_judgement")
    if j is not None:
        rank = " > ".join(j["ranking"]) if j.get("ranking") else "-"
        out.append(
            f"\nlatest judgement {j['judgement_id']} ({j['state']}): "
            f"vendor={j['judge_vendor']} model={j.get('judge_model') or '-'} "
            f"winner={j.get('winner_arm') or '-'} ranking={rank}"
        )
    return out


def render_status(result: dict[str, Any]) -> str:
    if "experiment" in result:
        return "\n".join(_render_exp_detail(result["experiment"]))
    exps = result.get("experiments") or []
    if not exps:
        return "no experiments"
    rows = []
    for e in exps:
        arms_str = ", ".join(f"{a['arm_name']}({a['state'] or '?'})" for a in e["arms"])
        rows.append([
            e["exp_id"], e["project"], e["state"], str(e["arm_count"]),
            e.get("winner_arm") or "-", e["base_sha_short"], arms_str,
        ])
    return "\n".join(_table(
        ["exp_id", "project", "state", "arms", "winner", "base_sha", "arm states"], rows
    ))


def render_pick(result: dict[str, Any]) -> str:
    lines = [
        f"experiment {result['exp_id']}: decided (winner: {result['winner_arm']})",
        f"  winner order: {result['winner_order_id']}"
        + (f" (PR #{result['winner_main_pr']})" if result.get("winner_main_pr") else ""),
        f"  cancelled losing arms: {', '.join(result['cancelled_arms']) or 'none'}",
    ]
    if result.get("next_actions"):
        lines.append("\nNext actions (run manually; supervisor never merges/closes final PRs):")
        lines += [f"  {cmd}" for cmd in result["next_actions"]]
    return "\n".join(lines)


def render_cancel(result: dict[str, Any]) -> str:
    lines = [
        f"experiment {result['exp_id']}: cancelled",
        f"  cancelled arms: {', '.join(result['cancelled_arms']) or 'none'}",
    ]
    if result.get("next_actions"):
        lines.append("\nNext actions (final PRs targeting default branch stay untouched):")
        lines += [f"  {cmd}" for cmd in result["next_actions"]]
    return "\n".join(lines)


# -- CLI dispatcher (`cluster exp <subcommand>`)


class _ArgsError(Exception):
    pass


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise _ArgsError(message)


def _sub_parser(sub: str, help_: str) -> _Parser:
    p = _Parser(prog=f"cluster exp {sub}", description=help_)
    p.add_argument("--json", action="store_true", help="print one JSON object on one line")
    return p


def _usage() -> str:
    return "\n".join([
        "usage: cluster exp <subcommand> [args...]",
        "",
        "Subcommands:",
        "  push <spec> [--base-sha <sha>] [--release] [--json]",
        "  release <exp_id> --command-id <id> [--json]",
        "  status [<exp_id>] [--project <p>] [--json]",
        "  report <exp_id> [--baseline <arm>] [--json | --markdown]",
        "  summary [--since <window>] [--project <p>] [--json | --markdown]",
        "  judge <exp_id> [--vendor <v>] [--model <m>] [--effort <e>] [--seed <n>]"
        " [--permutations <k>] [--timeout <sec>] [--json]",
        "  pick <exp_id> --arm <name> --command-id <id> [--force] [--json]",
        "  cancel <exp_id> --command-id <id> [--json]",
    ])


def _run_judge(argv: list[str]) -> int:
    as_json = "--json" in argv
    if importlib.util.find_spec("cluster.exp_judge") is None:
        if as_json:
            boundary.emit(
                {"ok": False, "error": "not_implemented",
                 "detail": "cluster exp judge: not implemented"}, True
            )
        else:
            print("cluster exp judge: not implemented", file=sys.stderr)
        return 1
    mod = importlib.import_module("cluster.exp_judge")
    fn = getattr(mod, "judge_subcommand", None)
    if not callable(fn):
        if as_json:
            boundary.emit(
                {"ok": False, "error": "not_implemented",
                 "detail": "cluster exp judge: not implemented"}, True
            )
        else:
            print("cluster exp judge: not implemented", file=sys.stderr)
        return 1
    res = fn(argv)
    return res if isinstance(res, int) else 0


def exp_verb(verb: str, argv: list[str]) -> int:
    """CLI entry point for `cluster exp <subcommand>`"""
    del verb
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(_usage())
        return 0 if argv else boundary.BAD_ARGS

    sub, rest = argv[0], argv[1:]
    as_json = "--json" in rest
    if sub not in SUBCOMMANDS:
        if as_json:
            boundary.emit({"ok": False, "error": "bad_args",
                           "detail": f"unknown exp subcommand: {sub!r}"}, True)
        else:
            print(f"cluster exp: unknown subcommand {sub!r}\n\n{_usage()}", file=sys.stderr)
        return boundary.BAD_ARGS

    if sub == "judge":
        return _run_judge(rest)

    if sub == "push":
        p = _sub_parser("push", "parse experiment spec and atomically create N held arms")
        p.add_argument("spec", help="path to experiment .toml or .json spec file")
        p.add_argument("--base-sha", help="40-char lowercase hex commit SHA to pin")
        p.add_argument("--release", action="store_true",
                       help="atomically release all N arms after creating them")
        render = None
    elif sub == "release":
        p = _sub_parser("release", "atomically release all N held arms of an experiment")
        p.add_argument("exp_id")
        p.add_argument("--command-id", required=True, help="idempotency key")
        render = None
    elif sub == "status":
        p = _sub_parser("status", "show one experiment or list matching experiments")
        p.add_argument("exp_id", nargs="?")
        p.add_argument("--project")
        render = render_status
    elif sub == "report":
        from . import exp_report

        p = _sub_parser("report", "N-arm side-by-side scorecard")
        p.add_argument("exp_id")
        p.add_argument("--baseline", help="arm name for delta baseline (default: arm 0)")
        p.add_argument("--markdown", action="store_true", help="render GFM Markdown tables")
        render = exp_report.render_text
    elif sub == "summary":
        from . import exp_report

        p = _sub_parser("summary", "win rates and medians per profile + harness signature,"
                                   " across experiments")
        p.add_argument("--since", help="only experiments created since: <n>h, <n>d, <n>w or"
                                       " YYYY-MM-DD (UTC); default: all")
        p.add_argument("--project")
        p.add_argument("--markdown", action="store_true", help="render a GFM Markdown table")
        render = exp_report.render_summary_text
    elif sub == "pick":
        p = _sub_parser("pick", "pick winning arm, cancel losing arms, print gh commands")
        p.add_argument("exp_id")
        p.add_argument("--arm", required=True, help="winning arm name")
        p.add_argument("--command-id", required=True, help="idempotency key")
        p.add_argument("--force", action="store_true",
                       help="allow picking an arm not yet ready_for_main/merged")
        render = render_pick
    else:  # cancel
        p = _sub_parser("cancel", "cancel experiment and all N non-terminal arms")
        p.add_argument("exp_id")
        p.add_argument("--command-id", required=True, help="idempotency key")
        render = render_cancel

    try:
        ns = p.parse_args(rest)
    except _ArgsError as exc:
        boundary.emit({"ok": False, "error": "bad_args", "detail": str(exc)}, as_json)
        return boundary.BAD_ARGS
    except SystemExit as exc:  # --help
        return int(exc.code or 0)

    if sub in ("report", "summary") and ns.markdown and ns.json:
        boundary.emit(
            {"ok": False, "error": "bad_args", "detail": "give --json or --markdown, not both"},
            True,
        )
        return boundary.BAD_ARGS

    if sub in ("report", "summary") and ns.markdown:
        from . import exp_report

        render = (exp_report.render_markdown if sub == "report"
                  else exp_report.render_summary_markdown)

    def body() -> dict[str, Any]:
        if sub == "push":
            try:
                spec = expfile.load(Path(ns.spec))
            except expfile.ExpFileError as exc:
                raise VerbError("bad_args", detail=str(exc)) from exc
            conn = db.connect()
            try:
                return push(conn, spec, base_sha=ns.base_sha, release=ns.release)
            finally:
                conn.close()
        conn = db.connect()
        try:
            if sub == "release":
                return release(conn, ns.exp_id, ns.command_id)
            if sub == "status":
                return status(conn, ns.exp_id, ns.project)
            if sub == "report":
                from . import exp_report

                return exp_report.build_scorecard(conn, ns.exp_id, baseline=ns.baseline)
            if sub == "summary":
                from . import exp_report

                return exp_report.build_summary(conn, since=ns.since, project=ns.project)
            if sub == "pick":
                return pick(conn, ns.exp_id, ns.arm, ns.command_id, force=ns.force)
            return cancel(conn, ns.exp_id, ns.command_id)
        finally:
            conn.close()

    return boundary.guarded(body, ns.json, render)

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
