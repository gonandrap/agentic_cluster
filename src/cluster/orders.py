# cluster hook protocol 1
"""Orders: `push` (mode S, every push lands `held`) and `release` (design 2.1)"""

import json
import re
import sqlite3
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from . import CONTRACT, db, events, harness, home, idempotency, ids, machines, pushtree, vendors
from .errors import VerbError

MAX_BRIEF_BYTES = 64 * 1024
DEFAULT_CI_TIMEOUT_MIN = 45
KINDS = ("work", "review")
_REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_BRANCH = re.compile(r"^[A-Za-z0-9._/-]+$")
_SHA = re.compile(r"^[0-9a-f]{40}$")
DEAD = ("cancelled", "failed")


@dataclass(frozen=True)
class PushArgs:
    """A push's arguments after normalisation; their canonical JSON is the order's args_hash.
    `vendor` is in it only when it is not the default, and `role_models` / `role_efforts` only
    when they name a role, so a push from before they existed (or one that leaves the flags
    out) hashes as it always did. `local_tests` likewise is in it only when it is True"""

    order_id: str
    project: str
    repo: str
    default_branch: str
    title: str
    brief: str
    kind: str = "work"
    pr: int | None = None
    depends_on: list[str] = field(default_factory=list)
    model: str | None = None
    effort: str | None = None
    ci_checks: list[str] = field(default_factory=list)
    test_cmd: str | None = None
    ci_timeout_min: int = DEFAULT_CI_TIMEOUT_MIN
    bundle: str | None = None
    vendor: str = vendors.DEFAULT
    role_models: dict[str, str] = field(default_factory=dict)
    role_efforts: dict[str, str] = field(default_factory=dict)
    role_subclusters: dict[str, bool] = field(default_factory=dict)
    validation_contract: str = harness.DEFAULT_VALIDATION_CONTRACT
    experiment_id: str | None = None
    base_sha: str | None = None
    local_tests: bool = False

    def hashed(self) -> dict[str, Any]:
        """The arguments the hash covers"""
        args = asdict(self)
        if args["vendor"] == vendors.DEFAULT:
            del args["vendor"]
        for key in ("role_models", "role_efforts", "role_subclusters"):
            if not args[key]:
                del args[key]
        if args["validation_contract"] == harness.DEFAULT_VALIDATION_CONTRACT:
            del args["validation_contract"]
        for key in ("experiment_id", "base_sha"):
            if args[key] is None:
                del args[key]
        if not args["local_tests"]:
            del args["local_tests"]
        return args

    def digest(self) -> str:
        return idempotency.args_hash(self.hashed())


def read_brief(value: str) -> str:
    """`--brief <text or @file>`: a file is read now and its content stored (UTF-8, <= 64 KiB)"""
    if value.startswith("@"):
        try:
            data = Path(value[1:]).expanduser().read_bytes()
        except OSError as exc:
            raise VerbError("bad_args", detail=f"brief file: {exc.strerror}") from exc
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise VerbError("bad_args", detail="brief file is not UTF-8") from exc
    else:
        text = value
    if len(text.encode("utf-8")) > MAX_BRIEF_BYTES:
        raise VerbError("bad_args", detail="brief exceeds 64 KiB")
    if not text.strip():
        raise VerbError("bad_args", detail="brief is empty")
    return text


def _split(values: list[str] | None) -> list[str]:
    out = {item.strip() for value in values or [] for item in value.split(",")}
    return sorted(item for item in out if item)


def normalise(*, order_id: str, project: str, repo: str, default_branch: str, title: str,
              brief: str,
              kind: str = "work", pr: int | None = None, depends_on: list[str] | None = None,
              model: str | None = None, effort: str | None = None,
              ci_checks: list[str] | None = None, test_cmd: str | None = None,
              ci_timeout_min: int | None = None, bundle: str | None = None,
              vendor: str | None = None, role_models: dict[str, str] | None = None,
              role_efforts: dict[str, str] | None = None,
              role_subclusters: dict[str, bool] | None = None,
              validation_contract: str | None = None,
              experiment_id: str | None = None,
              base_sha: str | None = None,
              local_tests: bool = False) -> PushArgs:
    """Normalised push arguments; the brief is already resolved to its content. No vendor:
    the default; an empty or blank one is kept, and refused (`bad_args`). `role_models`,
    `role_efforts` and `role_subclusters` map a role to its overrides (checked by `_invalid`)"""
    return PushArgs(order_id=order_id.strip(), project=project.strip(), repo=repo.strip(),
                    default_branch=default_branch.strip(),
                    title=title.strip(), brief=brief, kind=kind, pr=pr,
                    depends_on=_split(depends_on), model=model, effort=effort,
                    ci_checks=_split(ci_checks), test_cmd=test_cmd or None,
                    ci_timeout_min=DEFAULT_CI_TIMEOUT_MIN if ci_timeout_min is None
                    else ci_timeout_min, bundle=bundle,
                    vendor=vendors.DEFAULT if vendor is None else vendor.strip(),
                    role_models=dict(role_models or {}),
                    role_efforts=dict(role_efforts or {}),
                    role_subclusters=dict(role_subclusters or {}),
                    validation_contract=(harness.DEFAULT_VALIDATION_CONTRACT
                                         if validation_contract is None
                                         else validation_contract.strip()),
                    experiment_id=None if experiment_id is None else experiment_id.strip(),
                    base_sha=None if base_sha is None else base_sha.strip(),
                    local_tests=bool(local_tests))


def _invalid(a: PushArgs) -> tuple[str, str] | None:
    """The first rejection a push earns without reading the store: (reason, detail)"""
    for name in ("order_id", "project", "title"):
        if not getattr(a, name):
            return "bad_args", f"{name} is empty"
    if not _REPO.match(a.repo):
        return "bad_args", "repo must be <owner/name>"
    if not _BRANCH.match(a.default_branch) or a.default_branch in "cluster/k-":
        return "bad_args", "default branch is not a usable branch name"
    if a.kind not in KINDS:
        return "bad_args", f"kind must be one of {', '.join(KINDS)}"
    if a.kind == "review" and a.pr is None:
        return "bad_args", "a review order needs --pr"
    if a.kind == "work" and a.pr is not None:
        return "bad_args", "--pr is for review orders"
    if a.pr is not None and a.pr <= 0:
        return "bad_args", "--pr must be a positive number"
    if a.ci_timeout_min <= 0:
        return "bad_args", "--ci-timeout must be positive"
    if a.local_tests and not a.test_cmd:
        return "bad_args", "--local-tests requires --test-cmd"
    if not a.ci_checks and not a.test_cmd:
        return "no_ci", "neither --ci-check nor --test-cmd"
    if a.order_id in a.depends_on:
        return "cycle", "an order cannot depend on itself"
    vc_why = harness.validation_contract_error(a.validation_contract)
    if vc_why:
        return "bad_args", vc_why
    if a.experiment_id is not None and not a.experiment_id:
        return "bad_args", "experiment_id must be a non-empty string"
    if a.base_sha is not None and not _SHA.match(a.base_sha):
        return "bad_args", "base_sha must be a 40-char lowercase hex SHA"
    if not a.vendor:
        return "bad_args", "vendor must be a non-empty string"  # as the order file says
    if not vendors.enabled(a.vendor):
        return "unknown_vendor", vendors.refusal(a.vendor)
    v = vendors.get(a.vendor)
    why = vendors.effort_refusal(v, a.effort)
    if why:
        return "bad_effort", why
    return _invalid_per_role(a, v)


def _invalid_per_role(a: PushArgs, v: vendors.Vendor) -> tuple[str, str] | None:
    """`--role-model` / `--role-effort` / `--role-subcluster`: a role the bundles know, a model
    name and an effort the order's vendor takes, and subcluster support for the vendor"""
    for flag, values in (("--role-model", a.role_models), ("--role-effort", a.role_efforts),
                         ("--role-subcluster", a.role_subclusters)):
        for role in values:
            if role not in harness.ROLES:
                return "bad_args", (f"{flag}: unknown role {role!r}; the roles are"
                                    f" {', '.join(harness.ROLES)}")
    for role, enabled in a.role_subclusters.items():
        if not isinstance(enabled, bool):
            return "bad_args", f"--role-subcluster {role}: must be true or false"
    if not v.supports_subcluster and any(a.role_subclusters.values()):
        return "bad_args", f"vendor {v.name!r} does not support subclusters"
    for role, model in a.role_models.items():
        if not v.check_model(model):
            return "bad_args", f"--role-model {role}: {model!r} is not a model name {v.name} takes"
    for role, effort in a.role_efforts.items():
        why = vendors.effort_refusal(v, effort)
        if why:
            return "bad_effort", f"--role-effort {role}: {why}"
    return None


def _invalid_against_bundle(a: PushArgs, bundle: harness.Bundle | None
                            ) -> tuple[str, str] | None:
    """Reject a bundle that enables subclusters on a vendor that does not support them"""
    if bundle is None:
        return None
    v = vendors.get(a.vendor)
    if not v.supports_subcluster:
        for role in harness.ROLES:
            if harness.resolve_allow_subcluster(bundle.roles[role],
                                                a.role_subclusters.get(role)):
                return "bad_args", (f"vendor {v.name!r} does not support subclusters"
                                    f" (enabled for role {role!r})")
    return None


def role_value(order: sqlite3.Row, column: str, role: str) -> str | None:
    """The order's per-role model (`role_models`) or effort (`role_efforts`) for `role`; None
    when the order names none for it"""
    raw = order[column]
    return json.loads(raw).get(role) if raw else None


def role_subclusters_of(order: sqlite3.Row) -> dict[str, bool]:
    """The order's per-role subcluster overrides (`{}` when NULL or before schema 4)"""
    if "role_subclusters" not in order.keys():
        return {}
    raw = order["role_subclusters"]
    return json.loads(raw) if raw else {}


def role_subcluster(order: sqlite3.Row, role: str) -> bool | None:
    """The order's per-role subcluster override for `role`, or None when omitted"""
    return role_subclusters_of(order).get(role)


def order_uses_subcluster(order: sqlite3.Row, cluster_home: Path | None = None) -> bool:
    """Whether any role of `order` resolves to `allow_subcluster = True` (checking order
    `role_subclusters` overrides on top of the order's bundle defaults)"""
    overrides = role_subclusters_of(order)
    if any(overrides.values()):
        return True
    ch = home.cluster_home() if cluster_home is None else cluster_home
    try:
        bundle = harness.load(
            harness.bundle_dir(ch, order["bundle"] or harness.DEFAULT_REF))
    except (harness.BundleError, OSError):
        return False
    return any(
        harness.resolve_allow_subcluster(bundle.roles[role], overrides.get(role))
        for role in harness.ROLES
    )


def validation_contract_of(order: sqlite3.Row) -> str:
    """The order's validation contract (`outer_owns_review` when NULL or before schema 4)"""
    if "validation_contract" not in order.keys():
        return harness.DEFAULT_VALIDATION_CONTRACT
    return order["validation_contract"] or harness.DEFAULT_VALIDATION_CONTRACT


def experiment_id_of(order: sqlite3.Row) -> str | None:
    """The order's experiment id (None when NULL or before schema 5)"""
    if "experiment_id" not in order.keys():
        return None
    return order["experiment_id"] or None


def base_sha_of(order: sqlite3.Row) -> str | None:
    """The order's pinned base commit SHA (None when NULL or before schema 5)"""
    if "base_sha" not in order.keys():
        return None
    return order["base_sha"] or None


def _would_cycle(conn: sqlite3.Connection, order_id: str, depends_on: list[str]) -> bool:
    """True if `order_id` is reachable from any dependency over declared order edges"""
    seen: set[str] = set()
    stack = list(depends_on)
    while stack:
        node = stack.pop()
        if node == order_id:
            return True
        if node in seen:
            continue
        seen.add(node)
        stack += [r["to_id"] for r in conn.execute(
            "SELECT to_id FROM edges WHERE kind = 'declared' AND from_type = 'order'"
            " AND from_id = ? AND to_type = 'order' AND state = 'active'", (node,))]
    return False


def rejection_key(order_id: str) -> str:
    """The `commands` row that stores a push's rejection, so an identical retry replays it"""
    return f"push/{order_id}"


def _store_rejection(conn: sqlite3.Connection, a: PushArgs, digest: str, reason: str,
                     detail: str, ts: float) -> VerbError:
    extra = {"vendor": a.vendor} if reason == "unknown_vendor" else {}  # as UnknownVendor
    refusal = VerbError(reason, order_id=a.order_id, detail=detail, **extra)
    events.append(conn, "rejected", project=a.project or None, order_id=a.order_id or None,
                  reason=reason, ts=ts)
    idempotency.record_command(conn, command_id=rejection_key(a.order_id), verb="push",
                               mode="S", args=a.hashed(), digest=digest, order_id=a.order_id,
                               state="failed", result=refusal.payload(), error=reason, now=ts)
    return refusal


def accepted(order_id: str, cluster_id: str) -> dict[str, Any]:
    return {"ok": True, "contract": CONTRACT, "order_id": order_id, "cluster_id": cluster_id,
            "state": "held"}


def push(conn: sqlite3.Connection, a: PushArgs, now: float | None = None) -> dict[str, Any]:
    """Record an order `held`, or refuse it with a `rejected` event.

    The key is the order id. An accepted order: same arguments replay it, others are
    `order_id_reused`. A rejected push is stored too: the identical retry replays the
    rejection without a new event; a corrected push under the same id is evaluated afresh.
    An agy order whose repository tracks agy's own roots is refused `vendor_files_in_tree`
    (`pushtree`), not stored: a retry after they are removed is evaluated afresh.
    """
    ts = db.now() if now is None else now
    digest = a.digest()
    bundle_problems = harness.ref_errors(home.cluster_home(), a.bundle)  # files, not the store
    bundle: harness.Bundle | None = None
    if not bundle_problems:
        try:
            bundle = harness.load(
                harness.bundle_dir(home.cluster_home(), a.bundle or harness.DEFAULT_REF))
        except harness.BundleError as exc:
            bundle_problems = exc.errors
    tree = _tree_check(conn, a, digest)
    refusal: VerbError | None = None
    cluster_id = ""
    with db.write(conn):
        existing = conn.execute("SELECT cluster_id, args_hash FROM orders WHERE order_id = ?",
                                (a.order_id,)).fetchone()
        if existing is not None:
            if existing["args_hash"] != digest:
                raise VerbError("order_id_reused", order_id=a.order_id)
            return {**accepted(a.order_id, existing["cluster_id"]), "duplicate": True}
        key = rejection_key(a.order_id)
        prior = conn.execute("SELECT args_hash, result FROM commands WHERE command_id = ?",
                             (key,)).fetchone()
        if prior is not None and prior["args_hash"] == digest:
            stored = json.loads(prior["result"])
            raise VerbError(stored.pop("error"),
                            **{k: v for k, v in stored.items() if k != "ok"}, duplicate=True)
        if prior is not None:
            conn.execute("DELETE FROM commands WHERE command_id = ?", (key,))
        problem = (_invalid(a)
                   or (("bad_bundle", "; ".join(bundle_problems)) if bundle_problems else None)
                   or _invalid_against_bundle(a, bundle)
                   or _against_store(conn, a))
        if problem is not None:
            refusal = _store_rejection(conn, a, digest, *problem, ts=ts)
        elif tree is not None and tree.roots:
            # not stored: the same push once the repository no longer tracks them is accepted
            events.append(conn, "rejected", project=a.project, order_id=a.order_id,
                          reason="vendor_files_in_tree", ts=ts)
            refusal = VerbError("vendor_files_in_tree", order_id=a.order_id,
                                vendor=a.vendor, paths=tree.roots, files=tree.files,
                                detail=tree.refusal_detail(a.vendor))
        else:
            cluster_id = ids.new_cluster_id(
                a.default_branch, taken=lambda cid: conn.execute(
                    "SELECT 1 FROM orders WHERE cluster_id = ?", (cid,)).fetchone() is not None)
            _insert(conn, a, cluster_id, digest, ts)
    if refusal is not None:
        raise refusal
    return accepted(a.order_id, cluster_id)


def _tree_check(conn: sqlite3.Connection, a: PushArgs, digest: str
                ) -> pushtree.TreeCheck | None:
    """The repository's tracked own roots of the order's vendor (`pushtree`), read before the
    store is locked; None for a vendor not checked, a push refused anyway without the store,
    or the replay of an order already pushed. A check that cannot run is a warning on stderr:
    the push goes on (the agy holder still checks the tree at start)"""
    if a.vendor not in pushtree.VENDORS or _invalid(a) is not None:
        return None
    if conn.execute("SELECT 1 FROM orders WHERE order_id = ? AND args_hash = ?",
                    (a.order_id, digest)).fetchone() is not None:
        return None
    tree = pushtree.own_roots_check(a.vendor, a.repo, a.default_branch, a.base_sha)
    if tree.skipped:
        print(tree.warning(a.vendor), file=sys.stderr)
    return tree


def _against_store(conn: sqlite3.Connection, a: PushArgs) -> tuple[str, str] | None:
    """Dependencies must be pushed already, in this project, and not dead (design 2.1)"""
    for dep in a.depends_on:
        row = conn.execute("SELECT project, state FROM orders WHERE order_id = ?",
                           (dep,)).fetchone()
        if row is None:
            return "bad_args", f"dependency {dep} is not a pushed order"
        if row["project"] != a.project:
            return "bad_args", f"dependency {dep} is in another project"
        if row["state"] in DEAD:
            return "bad_args", f"dependency {dep} is {row['state']}"
    if _would_cycle(conn, a.order_id, a.depends_on):
        return "cycle", "depends_on closes a cycle"
    return None


def _insert(conn: sqlite3.Connection, a: PushArgs, cluster_id: str, digest: str,
            ts: float) -> None:
    conn.execute(
        "INSERT INTO orders (order_id, cluster_id, args_hash, project, repo, kind, pr, title,"
        " brief, depends_on, ci_checks, test_cmd, ci_timeout_min, model, effort, bundle,"
        " default_branch, state, created_at, updated_at, vendor, role_models, role_efforts,"
        " role_subclusters, validation_contract, experiment_id, base_sha)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'held', ?, ?, ?, ?, ?, ?, ?,"
        " ?, ?)",
        (a.order_id, cluster_id, digest, a.project, a.repo, a.kind, a.pr, a.title, a.brief,
         json.dumps(a.depends_on), json.dumps(a.ci_checks), a.test_cmd, a.ci_timeout_min,
         a.model, a.effort, a.bundle, a.default_branch, ts, ts, a.vendor,
         json.dumps(a.role_models, sort_keys=True) if a.role_models else None,
         json.dumps(a.role_efforts, sort_keys=True) if a.role_efforts else None,
         json.dumps(a.role_subclusters, sort_keys=True) if a.role_subclusters else None,
         None if a.validation_contract == harness.DEFAULT_VALIDATION_CONTRACT
         else a.validation_contract, a.experiment_id, a.base_sha))
    if a.local_tests:  # in the insert's write, as `queue.set_local_tests` stores it
        from . import queuestate  # queuestate -> clones -> orders: imported here, not at the top

        queuestate.put(conn, queuestate.key(a.order_id, "local_tests"), True)
    envelope = {"project": a.project, "order_id": a.order_id, "cluster_id": cluster_id, "ts": ts}
    events.append(conn, "accepted", state="held", **envelope)
    for dep in a.depends_on:
        edge_id = ids.new_id("edge")
        conn.execute(
            "INSERT INTO edges (edge_id, project, kind, from_type, from_id, to_type, to_id,"
            " paths, state, created_at)"
            " VALUES (?, ?, 'declared', 'order', ?, 'order', ?, '[]', 'active', ?)",
            (edge_id, a.project, a.order_id, dep, ts))
        events.append(conn, "edge", edge_id=edge_id, kind="declared", paths=[],
                      **{"from": a.order_id, "to": dep}, **envelope)


def order_row(conn: sqlite3.Connection, order_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if row is None:
        raise VerbError("unknown_order", order_id=order_id)
    return row


def release(conn: sqlite3.Connection, order_id: str, command_id: str,
            now: float | None = None) -> dict[str, Any]:
    """`held` to `starting` by compare-and-set; the supervisor sets it up (design 2.1)"""
    ts = db.now() if now is None else now

    def apply() -> dict[str, Any]:
        order_row(conn, order_id)
        row = machines.move_order(conn, order_id, "held", "starting", reason="release",
                                  sets={"released_at": ts}, now=ts)
        return {"ok": True, "contract": CONTRACT, "command_id": command_id,
                "order_id": order_id, "cluster_id": row["cluster_id"], "state": "starting"}

    return idempotency.run(conn, command_id=command_id, verb="release", mode="S",
                           args={"order_id": order_id}, order_id=order_id, apply=apply, now=ts)

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
