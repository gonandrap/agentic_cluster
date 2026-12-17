# cluster hook protocol 1
"""N-arm A/B experiment lifecycle (`cluster exp`): harness snapshotting, atomic push/release,
status, winner selection (`pick`), and cancellation (Decisions E1, E3, E5, E6, E13, E15).
"""

import hashlib
import importlib
import importlib.util
import json
import os
import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, cast

from . import (
    CONTRACT,
    boundary,
    client_commands,
    client_verbs,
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
    status,
)
from .errors import VerbError
from .expfile import ArmSpec, ExperimentSpec

_SHA40 = re.compile(r"\A[0-9a-f]{40}\Z")

#: Subcommands handled by `cluster exp`
SUBCOMMANDS = ("push", "release", "status", "report", "judge", "pick", "cancel")


# -- per-arm harness snapshotting & forward-compatible avenv seam (E15)


@dataclass(frozen=True)
class ResolvedHarness:
    """Immutable per-arm harness identity snapshot stored in `experiment_arms.harness_spec_json`"""

    kind: str
    label: str
    bundle_ref: str
    bundle_name: str
    bundle_version: str
    bundle_hash: str
    source: dict[str, Any]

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
    """Provider seam for resolving an arm's harness into a content-addressed snapshot"""

    def resolve(self, cluster_home: Path, arm: ArmSpec) -> ResolvedHarness: ...


def compute_bundle_hash(root: Path, bundle: harness.Bundle) -> str:
    """Deterministic SHA-256 over canonical `manifest.json` plus sorted `agents/*.md` paths
    and raw bytes."""
    agents_dir = root / "agents"
    rel_paths: set[str] = {spec["agent"] for spec in bundle.roles.values()}
    if agents_dir.is_dir():
        for path in agents_dir.rglob("*.md"):
            if path.is_file():
                rel_paths.add(path.relative_to(root).as_posix())
    h = hashlib.sha256()
    h.update(b"manifest.json\0")
    h.update(idempotency.canonical(bundle.manifest).encode("utf-8"))
    h.update(b"\0")
    for rel in sorted(rel_paths):
        data = (root / rel).read_bytes()
        h.update(rel.encode("utf-8"))
        h.update(b"\0")
        h.update(str(len(data)).encode("ascii"))
        h.update(b"\0")
        h.update(data)
        h.update(b"\0")
    return h.hexdigest()


class BundleHarnessProvider:
    """Phase 1 provider resolving harness bundles via `harness.py`."""

    def resolve(self, cluster_home: Path, arm: ArmSpec) -> ResolvedHarness:
        if arm.avenv is not None:
            raise VerbError("bad_args", arm=arm.name, detail=expfile.AVENV_UNAVAILABLE_DETAIL)
        problems = harness.ref_errors(cluster_home, arm.bundle)
        if problems:
            raise VerbError("bad_bundle", arm=arm.name, detail="; ".join(problems))
        ref = arm.bundle or harness.DEFAULT_REF
        try:
            root = harness.bundle_dir(cluster_home, ref)
            bundle = harness.load(root)
        except harness.BundleError as exc:
            raise VerbError("bad_bundle", arm=arm.name, detail="; ".join(exc.errors)) from exc
        bundle_name = str(bundle.manifest["name"])
        bundle_version = str(bundle.manifest["version"])
        bundle_ref = arm.bundle or f"{bundle_name}@{bundle_version}"
        label = arm.harness_label or f"{bundle_name}@{bundle_version}"
        bundle_hash = compute_bundle_hash(root, bundle)
        return ResolvedHarness(
            kind="bundle",
            label=label,
            bundle_ref=bundle_ref,
            bundle_name=bundle_name,
            bundle_version=bundle_version,
            bundle_hash=bundle_hash,
            source={"provider": "bundle", "bundle_ref": bundle_ref},
        )


def resolve_arm_harness(
    cluster_home: Path,
    arm: ArmSpec,
    *,
    provider: HarnessProvider | None = None,
) -> ResolvedHarness:
    """Resolve one arm's harness through `provider` (default `BundleHarnessProvider`).
    Always refuses `arm.avenv` cleanly with `bad_args` in Phase 1 even if called directly."""
    if arm.avenv is not None:
        raise VerbError("bad_args", arm=arm.name, detail=expfile.AVENV_UNAVAILABLE_DETAIL)
    active: HarnessProvider = BundleHarnessProvider() if provider is None else provider
    return active.resolve(cluster_home, arm)


# -- base_sha pinning (E3)


def resolve_base_sha(
    repo: str,
    default_branch: str,
    *,
    base_sha: str | None = None,
    git_source: str | None = None,
) -> str:
    """Return a validated 40-char lowercase hex SHA: either `--base-sha` verbatim, or
    resolved via `git ls-remote <source> refs/heads/<default_branch>`."""
    if base_sha is not None:
        sha = base_sha.strip()
        if not _SHA40.match(sha):
            raise VerbError("bad_args", detail="base_sha must be a 40-character lowercase hex SHA")
        return sha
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
    ref = f"refs/heads/{default_branch}"
    try:
        output = gitcmd.out("ls-remote", "--", source, ref)
    except gitcmd.GitError as exc:
        raise VerbError("git_error", detail=f"cannot resolve {ref} from {source}: {exc}") from exc
    for line in output.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1] == ref and _SHA40.match(parts[0]):
            return parts[0]
    raise VerbError("bad_args", detail=f"branch {default_branch!r} not found at {source}")


# -- helpers


def _experiment_row(conn: sqlite3.Connection, exp_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM experiments WHERE exp_id = ?", (exp_id,)).fetchone()
    if row is None:
        raise VerbError("unknown_experiment", exp_id=exp_id)
    return row


def _arm_rows(conn: sqlite3.Connection, exp_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM experiment_arms WHERE exp_id = ? ORDER BY arm_order, arm_name",
        (exp_id,),
    ).fetchall()


def _enqueue_cancel_in_tx(
    conn: sqlite3.Connection,
    order_row: sqlite3.Row,
    command_id: str,
    ts: float,
) -> dict[str, Any] | None:
    """Enqueue a standard mode-A `cancel` command for `order_row` inside the caller's open
    `BEGIN IMMEDIATE` transaction (matching `client_commands.record` byte-for-byte).
    Returns the recorded command summary, or None if the order is already terminal or already
    projected to cancel."""
    order_id = order_row["order_id"]
    if order_row["state"] in machines.CLUSTER.terminal:
        return None
    projected = client_commands.projected_state(conn, order_id, order_row["state"])
    if projected in machines.CLUSTER.terminal:
        return None
    args = {"order_id": order_id}
    digest = idempotency.command_hash("cancel", args)
    existing = conn.execute(
        "SELECT * FROM commands WHERE command_id = ?", (command_id,)
    ).fetchone()
    if existing is not None:
        if existing["args_hash"] != digest:
            raise VerbError("command_id_reused", command_id=command_id)
        return idempotency.command_view(existing)
    client_commands._validate(conn, "cancel", args)
    row = idempotency.record_command(
        conn,
        command_id=command_id,
        verb="cancel",
        mode="A",
        args=args,
        digest=digest,
        order_id=order_id,
        now=ts,
    )
    return idempotency.command_view(row)


# -- lifecycle verbs (E1, E3, E5, E6, E13, E15)


def push_experiment(
    conn: sqlite3.Connection,
    spec: ExperimentSpec,
    *,
    cluster_home: Path | None = None,
    base_sha: str | None = None,
    release: bool = False,
    git_source: str | None = None,
    provider: HarnessProvider | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Pin `base_sha`, resolve and validate all N arms, and atomically create the experiment,
    `experiment_arms`, and N `orders` rows in one `BEGIN IMMEDIATE` transaction."""
    ch = home.cluster_home() if cluster_home is None else cluster_home
    ts = db.now() if now is None else now
    pinned_sha = resolve_base_sha(
        spec.repo, spec.default_branch, base_sha=base_sha, git_source=git_source
    )

    compiled: list[tuple[ArmSpec, orders.PushArgs, ResolvedHarness]] = []
    for arm in spec.arms:
        resolved = resolve_arm_harness(ch, arm, provider=provider)
        order_id = f"{spec.exp_id}--{arm.name}"
        push_args = orders.normalise(
            order_id=order_id,
            project=spec.project,
            repo=spec.repo,
            default_branch=spec.default_branch,
            title=f"{spec.title} [{arm.name}]",
            brief=spec.arm_brief(order_id),
            kind=spec.contract_kind,
            depends_on=list(spec.depends_on),
            model=arm.model,
            effort=arm.effort,
            ci_checks=list(spec.ci_checks),
            test_cmd=spec.test_cmd,
            ci_timeout_min=spec.ci_timeout_min,
            bundle=resolved.bundle_ref,
            vendor=arm.vendor,
            role_models=arm.models,
            role_efforts=arm.efforts,
            role_subclusters=arm.subclusters,
            validation_contract=arm.validation_contract,
            experiment_id=spec.exp_id,
            base_sha=pinned_sha,
        )
        problem = orders._invalid(push_args)
        if problem is not None:
            reason, detail = problem
            extra = {"vendor": push_args.vendor} if reason == "unknown_vendor" else {}
            raise VerbError(
                reason,
                exp_id=spec.exp_id,
                arm=arm.name,
                order_id=order_id,
                detail=detail,
                **extra,
            )
        bundle_obj: harness.Bundle | None = None
        if resolved.kind == "bundle":
            try:
                root = harness.bundle_dir(ch, resolved.bundle_ref)
                if root.is_dir():
                    bundle_obj = harness.load(root)
            except harness.BundleError as exc:
                raise VerbError(
                    "bad_bundle",
                    exp_id=spec.exp_id,
                    arm=arm.name,
                    order_id=order_id,
                    detail="; ".join(exc.errors),
                ) from exc
        bundle_problem = orders._invalid_against_bundle(push_args, bundle_obj)
        if bundle_problem is not None:
            reason, detail = bundle_problem
            raise VerbError(
                reason,
                exp_id=spec.exp_id,
                arm=arm.name,
                order_id=order_id,
                detail=detail,
            )
        compiled.append((arm, push_args, resolved))

    inserted: list[tuple[ArmSpec, orders.PushArgs, ResolvedHarness, str]] = []
    with db.write(conn):
        if conn.execute(
            "SELECT 1 FROM experiments WHERE exp_id = ?", (spec.exp_id,)
        ).fetchone() is not None:
            raise VerbError(
                "exp_id_reused",
                exp_id=spec.exp_id,
                detail=f"experiment {spec.exp_id!r} already exists",
            )
        for arm, push_args, _ in compiled:
            if conn.execute(
                "SELECT 1 FROM orders WHERE order_id = ?", (push_args.order_id,)
            ).fetchone() is not None:
                raise VerbError(
                    "order_id_reused",
                    exp_id=spec.exp_id,
                    arm=arm.name,
                    order_id=push_args.order_id,
                )
            store_problem = orders._against_store(conn, push_args)
            if store_problem is not None:
                reason, detail = store_problem
                raise VerbError(
                    reason,
                    exp_id=spec.exp_id,
                    arm=arm.name,
                    order_id=push_args.order_id,
                    detail=detail,
                )

        conn.execute(
            "INSERT INTO experiments (exp_id, project, repo, default_branch, title, brief,"
            " base_sha, state, winner_arm, spec_hash, created_at, released_at, decided_at,"
            " updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, 'held', NULL, ?, ?, NULL, NULL, ?)",
            (
                spec.exp_id,
                spec.project,
                spec.repo,
                spec.default_branch,
                spec.title,
                spec.brief,
                pinned_sha,
                spec.spec_hash,
                ts,
                ts,
            ),
        )
        for arm, push_args, resolved in compiled:
            cluster_id = ids.new_cluster_id(
                push_args.default_branch,
                taken=lambda cid: conn.execute(
                    "SELECT 1 FROM orders WHERE cluster_id = ?", (cid,)
                ).fetchone() is not None,
            )
            orders._insert(conn, push_args, cluster_id, push_args.digest(), ts)
            profile = {
                "vendor": push_args.vendor,
                "model": push_args.model,
                "effort": push_args.effort,
                "bundle": resolved.bundle_ref,
                "harness_label": resolved.label,
                "role_models": dict(push_args.role_models),
                "role_efforts": dict(push_args.role_efforts),
                "role_subclusters": dict(push_args.role_subclusters),
                "validation_contract": push_args.validation_contract,
            }
            conn.execute(
                "INSERT INTO experiment_arms (exp_id, arm_name, arm_order, order_id, description,"
                " profile_json, harness_spec_json, diff_stat_json, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?)",
                (
                    spec.exp_id,
                    arm.name,
                    arm.arm_order,
                    push_args.order_id,
                    arm.description,
                    json.dumps(profile, sort_keys=True),
                    json.dumps(resolved.to_dict(), sort_keys=True),
                    ts,
                ),
            )
            inserted.append((arm, push_args, resolved, cluster_id))

        events.append(
            conn,
            "experiment_created",
            project=spec.project,
            ts=ts,
            exp_id=spec.exp_id,
            base_sha=pinned_sha,
            arms=[
                {
                    "arm_name": arm.name,
                    "arm_order": arm.arm_order,
                    "order_id": push_args.order_id,
                    "cluster_id": cid,
                    "harness_label": resolved.label,
                    "bundle_hash": resolved.bundle_hash,
                }
                for arm, push_args, resolved, cid in inserted
            ],
        )

        if release:
            machines.move_experiment(
                conn,
                spec.exp_id,
                "held",
                "running",
                reason="release",
                set_cols={"released_at": ts},
                ts=ts,
            )
            for _, push_args, _, _ in inserted:
                machines.move_order(
                    conn,
                    push_args.order_id,
                    "held",
                    "starting",
                    reason="release",
                    sets={"released_at": ts},
                    now=ts,
                )

    return {
        "ok": True,
        "contract": CONTRACT,
        "exp_id": spec.exp_id,
        "project": spec.project,
        "repo": spec.repo,
        "default_branch": spec.default_branch,
        "title": spec.title,
        "base_sha": pinned_sha,
        "spec_hash": spec.spec_hash,
        "state": "running" if release else "held",
        "arms": [
            {
                "arm_name": arm.name,
                "arm_order": arm.arm_order,
                "order_id": push_args.order_id,
                "cluster_id": cid,
                "state": "starting" if release else "held",
                "vendor": push_args.vendor,
                "model": push_args.model,
                "effort": push_args.effort,
                "harness": resolved.to_dict(),
            }
            for arm, push_args, resolved, cid in inserted
        ],
    }


def release_experiment(
    conn: sqlite3.Connection,
    exp_id: str,
    *,
    command_id: str,
    now: float | None = None,
) -> dict[str, Any]:
    """Atomically move a `held` experiment -> `running` and all N `held` arm orders ->
    `starting` in one `BEGIN IMMEDIATE` transaction (idempotent via `command_id`)."""
    ts = db.now() if now is None else now

    def apply() -> dict[str, Any]:
        exp = _experiment_row(conn, exp_id)
        if exp["state"] != "held":
            raise VerbError(
                "invalid_state",
                exp_id=exp_id,
                state=exp["state"],
                accepts=["held"],
            )
        arms = _arm_rows(conn, exp_id)
        if not arms:
            raise VerbError("invalid_state", exp_id=exp_id, detail="experiment has no arms")
        not_held = []
        for arm in arms:
            row = orders.order_row(conn, arm["order_id"])
            if row["state"] != "held":
                not_held.append({
                    "arm_name": arm["arm_name"],
                    "order_id": arm["order_id"],
                    "state": row["state"],
                })
        if not_held:
            raise VerbError(
                "invalid_state",
                exp_id=exp_id,
                not_held=not_held,
                detail="all arms must be held to release the experiment",
            )
        machines.move_experiment(
            conn,
            exp_id,
            "held",
            "running",
            reason="release",
            set_cols={"released_at": ts},
            ts=ts,
        )
        released_arms = []
        for arm in arms:
            row = machines.move_order(
                conn,
                arm["order_id"],
                "held",
                "starting",
                reason="release",
                sets={"released_at": ts},
                now=ts,
            )
            released_arms.append({
                "arm_name": arm["arm_name"],
                "arm_order": arm["arm_order"],
                "order_id": arm["order_id"],
                "cluster_id": row["cluster_id"],
                "state": "starting",
            })
        return {
            "ok": True,
            "contract": CONTRACT,
            "command_id": command_id,
            "exp_id": exp_id,
            "state": "running",
            "arms": released_arms,
        }

    return idempotency.run(
        conn,
        command_id=command_id,
        verb="exp_release",
        mode="S",
        args={"exp_id": exp_id},
        order_id=None,
        apply=apply,
        now=ts,
    )


def status_experiments(
    conn: sqlite3.Connection,
    *,
    exp_id: str | None = None,
    project: str | None = None,
) -> dict[str, Any]:
    """Read-only snapshot of experiments, their arms (ordered by `arm_order`), parsed harness
    snapshots, and latest judgement summary. Safe on pre-v5 stores."""
    with db.read(conn):
        if not status.has_table(conn, "experiments"):
            if exp_id is not None:
                raise VerbError("unknown_experiment", exp_id=exp_id)
            return {"ok": True, "contract": CONTRACT, "experiments": []}

        if exp_id is not None:
            row = _experiment_row(conn, exp_id)
            if project is not None and row["project"] != project:
                raise VerbError("bad_args", detail="experiment is not in that project")
            exp_rows = [row]
        elif project is not None:
            exp_rows = conn.execute(
                "SELECT * FROM experiments WHERE project = ? ORDER BY created_at, exp_id",
                (project,),
            ).fetchall()
        else:
            exp_rows = conn.execute(
                "SELECT * FROM experiments ORDER BY created_at, exp_id"
            ).fetchall()

        has_arms = status.has_table(conn, "experiment_arms")
        has_judgements = status.has_table(conn, "experiment_judgements")

        items: list[dict[str, Any]] = []
        for exp in exp_rows:
            eid = exp["exp_id"]
            arm_views: list[dict[str, Any]] = []
            if has_arms:
                rows = conn.execute(
                    "SELECT a.*, o.cluster_id, o.state AS order_state, o.main_pr, o.vendor,"
                    " o.model, o.effort, o.bundle, o.synced_main_sha"
                    " FROM experiment_arms a"
                    " LEFT JOIN orders o ON o.order_id = a.order_id"
                    " WHERE a.exp_id = ?"
                    " ORDER BY a.arm_order, a.arm_name",
                    (eid,),
                ).fetchall()
                for r in rows:
                    arm_views.append({
                        "arm_name": r["arm_name"],
                        "arm_order": r["arm_order"],
                        "order_id": r["order_id"],
                        "cluster_id": r["cluster_id"],
                        "description": r["description"],
                        "state": r["order_state"],
                        "main_pr": r["main_pr"],
                        "vendor": r["vendor"],
                        "model": r["model"],
                        "effort": r["effort"],
                        "bundle": r["bundle"],
                        "profile": json.loads(r["profile_json"]),
                        "harness": json.loads(r["harness_spec_json"]),
                        "diff_stat": (
                            json.loads(r["diff_stat_json"]) if r["diff_stat_json"] else None
                        ),
                    })

            latest_judgement: dict[str, Any] | None = None
            if has_judgements:
                jrow = conn.execute(
                    "SELECT judgement_id, state, judge_vendor, judge_model, judge_effort,"
                    " winner_arm, ranking_json, created_at, completed_at"
                    " FROM experiment_judgements"
                    " WHERE exp_id = ?"
                    " ORDER BY created_at DESC, rowid DESC"
                    " LIMIT 1",
                    (eid,),
                ).fetchone()
                if jrow is not None:
                    latest_judgement = {
                        "judgement_id": jrow["judgement_id"],
                        "state": jrow["state"],
                        "judge_vendor": jrow["judge_vendor"],
                        "judge_model": jrow["judge_model"],
                        "judge_effort": jrow["judge_effort"],
                        "winner_arm": jrow["winner_arm"],
                        "ranking": (
                            json.loads(jrow["ranking_json"]) if jrow["ranking_json"] else None
                        ),
                        "created_at": jrow["created_at"],
                        "completed_at": jrow["completed_at"],
                    }

            items.append({
                "exp_id": eid,
                "project": exp["project"],
                "repo": exp["repo"],
                "default_branch": exp["default_branch"],
                "title": exp["title"],
                "base_sha": exp["base_sha"],
                "state": exp["state"],
                "winner_arm": exp["winner_arm"],
                "spec_hash": exp["spec_hash"],
                "created_at": exp["created_at"],
                "released_at": exp["released_at"],
                "decided_at": exp["decided_at"],
                "updated_at": exp["updated_at"],
                "arms": arm_views,
                "latest_judgement": latest_judgement,
            })

        return {"ok": True, "contract": CONTRACT, "experiments": items}


def pick_experiment(
    conn: sqlite3.Connection,
    exp_id: str,
    *,
    arm_name: str,
    command_id: str,
    force: bool = False,
    now: float | None = None,
) -> dict[str, Any]:
    """Select the winning arm (`running`/`judging` -> `decided`), enqueue mode-A `cancel`
    for all N - 1 non-terminal losing arms, and return copy-pasteable `gh` next actions
    without closing or merging any final PR (Decision E13)."""
    ts = db.now() if now is None else now

    def apply() -> dict[str, Any]:
        exp = _experiment_row(conn, exp_id)
        if exp["state"] not in ("running", "judging"):
            raise VerbError(
                "invalid_state",
                exp_id=exp_id,
                state=exp["state"],
                accepts=["judging", "running"],
            )
        arms = _arm_rows(conn, exp_id)
        by_name = {arm["arm_name"]: arm for arm in arms}
        winner = by_name.get(arm_name)
        if winner is None:
            raise VerbError(
                "bad_args",
                exp_id=exp_id,
                arm_name=arm_name,
                detail=f"unknown arm {arm_name!r} for experiment {exp_id!r}",
            )
        winner_order = orders.order_row(conn, winner["order_id"])
        if not force and winner_order["state"] not in ("ready_for_main", "merged"):
            raise VerbError(
                "invalid_state",
                exp_id=exp_id,
                arm_name=arm_name,
                order_id=winner["order_id"],
                state=winner_order["state"],
                accepts=["merged", "ready_for_main"],
                detail="winner arm is not ready_for_main or merged; pass --force to pick anyway",
            )

        machines.move_experiment(
            conn,
            exp_id,
            exp["state"],
            "decided",
            reason="pick",
            set_cols={"winner_arm": arm_name, "decided_at": ts},
            ts=ts,
        )

        cancelled_arms: list[str] = []
        cancel_commands: list[dict[str, Any]] = []
        loser_orders: list[tuple[sqlite3.Row, sqlite3.Row]] = []
        for arm in arms:
            if arm["arm_name"] == arm_name:
                continue
            loser_order = orders.order_row(conn, arm["order_id"])
            loser_orders.append((arm, loser_order))
            cmd_id = f"exp-pick-cancel-{exp_id}-{arm['arm_name']}"
            enqueued = _enqueue_cancel_in_tx(conn, loser_order, cmd_id, ts)
            if enqueued is not None:
                cancelled_arms.append(arm["arm_name"])
                cancel_commands.append({
                    "arm_name": arm["arm_name"],
                    "order_id": arm["order_id"],
                    "command_id": enqueued["command_id"],
                    "state": enqueued["state"],
                })

        events.append(
            conn,
            "experiment_decided",
            project=exp["project"],
            ts=ts,
            exp_id=exp_id,
            winner_arm=arm_name,
            winner_order_id=winner["order_id"],
            cancelled_arms=cancelled_arms,
        )

        repo = exp["repo"]
        winner_pr = winner_order["main_pr"]
        next_actions: list[str] = []
        if winner_pr is not None:
            next_actions.append(f"gh pr ready {winner_pr} --repo {repo}")
            next_actions.append(
                f"Review and merge winner PR #{winner_pr}: https://github.com/{repo}/pull/{winner_pr}"
            )
        for _arm, loser_order in loser_orders:
            loser_pr = loser_order["main_pr"]
            if loser_pr is not None:
                if winner_pr is not None:
                    comment = f"Superseded by #{winner_pr} (experiment {exp_id})"
                else:
                    comment = f"Superseded by winner arm {arm_name} (experiment {exp_id})"
                next_actions.append(
                    f'gh pr close {loser_pr} --repo {repo} --comment "{comment}"'
                )

        return {
            "ok": True,
            "contract": CONTRACT,
            "command_id": command_id,
            "exp_id": exp_id,
            "state": "decided",
            "winner_arm": arm_name,
            "winner_order_id": winner["order_id"],
            "winner_main_pr": winner_pr,
            "cancelled_arms": cancelled_arms,
            "cancel_commands": cancel_commands,
            "next_actions": next_actions,
        }

    return idempotency.run(
        conn,
        command_id=command_id,
        verb="exp_pick",
        mode="S",
        args={"exp_id": exp_id, "arm_name": arm_name, "force": force},
        order_id=None,
        apply=apply,
        now=ts,
    )


def cancel_experiment(
    conn: sqlite3.Connection,
    exp_id: str,
    *,
    command_id: str,
    now: float | None = None,
) -> dict[str, Any]:
    """Transition a non-terminal experiment -> `cancelled` and enqueue mode-A `cancel`
    for all non-terminal arm orders in one `BEGIN IMMEDIATE` transaction."""
    ts = db.now() if now is None else now

    def apply() -> dict[str, Any]:
        exp = _experiment_row(conn, exp_id)
        if exp["state"] in machines.EXPERIMENT.terminal:
            raise VerbError(
                "invalid_state",
                exp_id=exp_id,
                state=exp["state"],
                accepts=sorted(machines.EXPERIMENT.states - machines.EXPERIMENT.terminal),
            )
        machines.move_experiment(
            conn,
            exp_id,
            exp["state"],
            "cancelled",
            reason="cancel",
            ts=ts,
        )
        cancelled_arms: list[str] = []
        cancel_commands: list[dict[str, Any]] = []
        for arm in _arm_rows(conn, exp_id):
            arm_order = orders.order_row(conn, arm["order_id"])
            cmd_id = f"exp-cancel-{exp_id}-{arm['arm_name']}"
            enqueued = _enqueue_cancel_in_tx(conn, arm_order, cmd_id, ts)
            if enqueued is not None:
                cancelled_arms.append(arm["arm_name"])
                cancel_commands.append({
                    "arm_name": arm["arm_name"],
                    "order_id": arm["order_id"],
                    "command_id": enqueued["command_id"],
                    "state": enqueued["state"],
                })
        return {
            "ok": True,
            "contract": CONTRACT,
            "command_id": command_id,
            "exp_id": exp_id,
            "state": "cancelled",
            "cancelled_arms": cancelled_arms,
            "cancel_commands": cancel_commands,
        }

    return idempotency.run(
        conn,
        command_id=command_id,
        verb="exp_cancel",
        mode="S",
        args={"exp_id": exp_id},
        order_id=None,
        apply=apply,
        now=ts,
    )


# -- CLI dispatcher (`cluster exp ...`)


def _exp_usage() -> str:
    return (
        "usage: cluster exp <subcommand> [args...]\n\n"
        "Subcommands:\n"
        "  push <spec_path> [--base-sha <sha>] [--git-source <url|path>] [--release] [--json]\n"
        "  release <exp_id> --command-id <id> [--json]\n"
        "  status [<exp_id>] [--project <p>] [--json]\n"
        "  report <exp_id> [args...]\n"
        "  judge <exp_id> [args...]\n"
        "  pick <exp_id> --arm <name> --command-id <id> [--force] [--json]\n"
        "  cancel <exp_id> --command-id <id> [--json]"
    )


def _subparser(sub: str, help_: str) -> client_verbs.Parser:
    p = client_verbs.Parser(prog=f"cluster exp {sub}", description=help_)
    p.add_argument("--json", action="store_true", help="print one JSON object on one line")
    return p


def _push_parser() -> client_verbs.Parser:
    p = _subparser("push", "parse an experiment spec, pin base_sha and push all N arms")
    p.add_argument("spec_path", help="path to TOML or JSON experiment spec")
    p.add_argument("--base-sha", dest="base_sha", help="explicit 40-char hex base commit SHA")
    p.add_argument("--git-source", dest="git_source",
                   help="override repository URL or local path for base_sha resolution")
    p.add_argument("--release", action="store_true", help="immediately release all N arms")
    return p


def _release_parser() -> client_verbs.Parser:
    p = _subparser("release", "atomically release all N held arms of an experiment")
    p.add_argument("exp_id")
    p.add_argument("--command-id", required=True, help="idempotency key for this command")
    return p


def _status_parser() -> client_verbs.Parser:
    p = _subparser("status", "show experiments, arms and latest judgement")
    p.add_argument("exp_id", nargs="?", default=None)
    p.add_argument("--project", default=None)
    return p


def _pick_parser() -> client_verbs.Parser:
    p = _subparser("pick", "pick the winning arm and enqueue cancel for all N - 1 losing arms")
    p.add_argument("exp_id")
    p.add_argument("--arm", required=True, help="winning arm name")
    p.add_argument("--command-id", required=True, help="idempotency key for this command")
    p.add_argument("--force", action="store_true",
                   help="allow picking an arm not yet in ready_for_main or merged")
    return p


def _cancel_parser() -> client_verbs.Parser:
    p = _subparser("cancel", "cancel an experiment and enqueue cancel for all non-terminal arms")
    p.add_argument("exp_id")
    p.add_argument("--command-id", required=True, help="idempotency key for this command")
    return p


def _dispatch_optional(module_name: str, func_name: str, sub: str, rest: list[str],
                       as_json: bool) -> int:
    if importlib.util.find_spec(module_name) is None:
        boundary.emit(
            {
                "ok": False,
                "error": "not_implemented",
                "detail": f"cluster exp {sub} is not implemented yet",
            },
            as_json,
        )
        return boundary.REFUSED
    mod = importlib.import_module(module_name)
    fn = getattr(mod, func_name, None)
    if not callable(fn):
        boundary.emit(
            {
                "ok": False,
                "error": "not_implemented",
                "detail": f"cluster exp {sub} is not implemented yet",
            },
            as_json,
        )
        return boundary.REFUSED
    return int(cast(Callable[[list[str]], int], fn)(rest))


def exp_verb(_verb: str, argv: list[str]) -> int:
    """`cluster exp <push|release|status|report|judge|pick|cancel> ...`"""
    as_json = "--json" in argv
    if not argv:
        boundary.emit({"ok": False, "error": "bad_args", "detail": _exp_usage()}, as_json)
        return boundary.BAD_ARGS
    if argv[0] in ("-h", "--help", "help"):
        print(_exp_usage())
        return boundary.OK

    sub_idx = next((i for i, tok in enumerate(argv) if tok != "--json"), None)
    if sub_idx is None:
        boundary.emit({"ok": False, "error": "bad_args", "detail": _exp_usage()}, as_json)
        return boundary.BAD_ARGS
    sub = argv[sub_idx]
    rest = [tok for i, tok in enumerate(argv) if i != sub_idx]

    if sub in ("-h", "--help", "help"):
        print(_exp_usage())
        return boundary.OK
    if sub == "report":
        return _dispatch_optional("cluster.exp_report", "report_verb", "report", rest, as_json)
    if sub == "judge":
        return _dispatch_optional("cluster.exp_judge", "judge_verb", "judge", rest, as_json)

    parsers: dict[str, tuple[client_verbs.Parser, Any]] = {
        "push": (
            _push_parser(),
            lambda conn, ns: push_experiment(
                conn,
                expfile.load_spec(Path(ns.spec_path)),
                cluster_home=home.cluster_home(),
                base_sha=ns.base_sha,
                release=ns.release,
                git_source=ns.git_source,
            ),
        ),
        "release": (
            _release_parser(),
            lambda conn, ns: release_experiment(conn, ns.exp_id, command_id=ns.command_id),
        ),
        "status": (
            _status_parser(),
            lambda conn, ns: status_experiments(conn, exp_id=ns.exp_id, project=ns.project),
        ),
        "pick": (
            _pick_parser(),
            lambda conn, ns: pick_experiment(
                conn,
                ns.exp_id,
                arm_name=ns.arm,
                command_id=ns.command_id,
                force=ns.force,
            ),
        ),
        "cancel": (
            _cancel_parser(),
            lambda conn, ns: cancel_experiment(conn, ns.exp_id, command_id=ns.command_id),
        ),
    }
    if sub not in parsers:
        boundary.emit(
            {
                "ok": False,
                "error": "bad_args",
                "detail": (
                    f"unknown exp subcommand {sub!r}; expected one of {', '.join(SUBCOMMANDS)}"
                ),
            },
            as_json,
        )
        return boundary.BAD_ARGS

    parser, handler = parsers[sub]
    try:
        ns = parser.parse_args(rest)
    except client_verbs.ArgsError as exc:
        boundary.emit({"ok": False, "error": "bad_args", "detail": str(exc)}, as_json)
        return boundary.BAD_ARGS
    except SystemExit as exc:
        return int(exc.code or 0)

    def body() -> dict[str, Any]:
        conn = db.connect()
        try:
            return handler(conn, ns)
        finally:
            conn.close()

    return boundary.guarded(body, ns.json)


#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
