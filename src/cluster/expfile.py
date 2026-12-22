# cluster hook protocol 1
"""N-arm experiment spec file: parse and validate TOML or JSON for `cluster exp push <file>`

Zero third-party runtime dependencies (`tomllib` / `json` from stdlib only). Reuses the field
names and validation conventions of `thin_client/orderfile.py` while supporting arbitrary
`N >= 2` competing arms (`[arms.<name>]`), per-arm harness comparison (`bundle`,
`harness_label`), and the reserved forward-compatible `avenv` seam (Decision E1, E15).
"""

import hashlib
import json
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import harness

#: Experiment kinds; all map to contract kind `"work"` (reviews are single-PR orders, not bakeoffs)
KINDS = ("feature", "work_order", "investigation")
HEADERS = {
    "feature": "Order kind: feature. Plan it into tasks and deliver it as one PR to the default"
               " branch.",
    "work_order": "Order kind: work order. One focused change.",
    "investigation": "Order kind: investigation. Deliver findings, not code: commit one report"
                     " at docs/investigations/{order_id}.md and change nothing else.",
}

#: Execution knobs shared at top-level (inherited by every arm) and overridable per arm
SHARED_ARM_KEYS = frozenset({
    "vendor", "model", "effort", "bundle", "models", "efforts",
    "subclusters", "validation_contract", "avenv",
})
TOP_KEYS = frozenset({
    "exp_id", "kind", "project", "repo", "default_branch", "title",
    "brief", "brief_file", "ci_checks", "test_cmd", "ci_timeout_min",
    "depends_on", "arms", "local_tests",
}) | SHARED_ARM_KEYS
ARM_KEYS = SHARED_ARM_KEYS | frozenset({"harness_label", "description"})

#: Canonical refusal text for the reserved `avenv` seam in Phase 1 (Decision E15)
AVENV_UNAVAILABLE = "avenv input is not available yet; use bundle = '<name>@<version>'"
AVENV_WITH_BUNDLE = (
    "avenv input is not available yet; cannot specify both avenv and bundle"
    " (use bundle = '<name>@<version>')"
)

_REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_BRANCH = re.compile(r"^[A-Za-z0-9._/-]+$")
ARM_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,31}$")
MAX_BRIEF_BYTES = 64 * 1024 - 512  # room for the kind header inside orders.MAX_BRIEF_BYTES


class ExpFileError(Exception):
    """A malformed or invalid experiment spec"""


@dataclass(frozen=True)
class ArmSpec:
    """One normalized arm of an N-arm experiment (preserving declaration order)"""

    arm_name: str
    arm_order: int
    description: str | None = None
    harness_label: str | None = None
    vendor: str | None = None
    model: str | None = None
    effort: str | None = None
    bundle: str | None = None
    models: dict[str, str] = field(default_factory=dict)
    efforts: dict[str, str] = field(default_factory=dict)
    subclusters: dict[str, bool] = field(default_factory=dict)
    validation_contract: str | None = None
    avenv: str | dict[str, Any] | None = None

    def canonical(self) -> dict[str, Any]:
        return {
            "arm_name": self.arm_name,
            "arm_order": self.arm_order,
            "description": self.description,
            "harness_label": self.harness_label,
            "vendor": self.vendor,
            "model": self.model,
            "effort": self.effort,
            "bundle": self.bundle,
            "models": dict(sorted(self.models.items())),
            "efforts": dict(sorted(self.efforts.items())),
            "subclusters": dict(sorted(self.subclusters.items())),
            "validation_contract": self.validation_contract,
        }


@dataclass(frozen=True)
class ExperimentSpec:
    """One validated N-arm experiment spec (N >= 2)"""

    exp_id: str
    kind: str
    project: str
    repo: str
    default_branch: str
    title: str
    brief: str
    arms: tuple[ArmSpec, ...]
    depends_on: list[str] = field(default_factory=list)
    ci_checks: list[str] = field(default_factory=list)
    test_cmd: str | None = None
    ci_timeout_min: int | None = None
    spec_hash: str = ""
    local_tests: bool = False

    @property
    def contract_kind(self) -> str:
        return "work"

    def full_brief(self, order_id: str) -> str:
        return HEADERS[self.kind].format(order_id=order_id) + "\n\n" + self.brief


def _str(raw: dict[str, Any], key: str, required: bool = False, *,
         where: str = "") -> str | None:
    prefix = f"{where}." if where else ""
    value = raw.get(key)
    if value is None:
        if required:
            raise ExpFileError(f"{prefix}{key} is required")
        return None
    if not isinstance(value, str) or not value.strip():
        raise ExpFileError(f"{prefix}{key} must be a non-empty string")
    return value.strip()


def _strs(raw: dict[str, Any], key: str) -> list[str]:
    value = raw.get(key, [])
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        raise ExpFileError(f"{key} must be a list of non-empty strings")
    return [v.strip() for v in value]


def _int(raw: dict[str, Any], key: str) -> int | None:
    value = raw.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ExpFileError(f"{key} must be a positive integer")
    return value


def _table(raw: dict[str, Any], key: str, *, where: str = "") -> dict[str, str]:
    prefix = f"{where}." if where else ""
    value = raw.get(key, {})
    if not isinstance(value, dict) or not all(
            isinstance(k, str) and k.strip() and isinstance(v, str) and v.strip()
            for k, v in value.items()):
        raise ExpFileError(f"{prefix}{key} must be a table of role = non-empty string")
    out: dict[str, str] = {}
    for k, v in value.items():
        role = k.strip()
        if "=" in role:
            raise ExpFileError(f"{prefix}{key}: a role name has no '=': {role!r}")
        if role in out:
            raise ExpFileError(f"{prefix}{key}: role {role!r} given twice")
        out[role] = v.strip()
    return out


def _bool_table(raw: dict[str, Any], key: str, *, where: str = "") -> dict[str, bool]:
    prefix = f"{where}." if where else ""
    value = raw.get(key, {})
    if not isinstance(value, dict) or not all(
            isinstance(k, str) and k.strip() and isinstance(v, bool)
            for k, v in value.items()):
        raise ExpFileError(f"{prefix}{key} must be a table of role = true or false")
    out: dict[str, bool] = {}
    for k, v in value.items():
        role = k.strip()
        if "=" in role:
            raise ExpFileError(f"{prefix}{key}: a role name has no '=': {role!r}")
        if role not in harness.ROLES:
            raise ExpFileError(
                f"{prefix}{key}: unknown role {role!r}; the roles are {', '.join(harness.ROLES)}"
            )
        if role in out:
            raise ExpFileError(f"{prefix}{key}: role {role!r} given twice")
        out[role] = v
    return out


def _check_avenv(raw: dict[str, Any]) -> None:
    """Refuse the reserved `avenv` key cleanly in Phase 1 (Decision E15)"""
    if "avenv" not in raw or raw["avenv"] is None:
        return
    if "bundle" in raw and raw["bundle"] is not None:
        raise ExpFileError(AVENV_WITH_BUNDLE)
    raise ExpFileError(AVENV_UNAVAILABLE)


def _check_bundle_ref(bundle: str | None, *, where: str = "") -> None:
    prefix = f"{where}." if where else ""
    if bundle is not None and "@" not in bundle:
        raise ExpFileError(f"{prefix}bundle must be name@version")


def _check_validation_contract(vc: str | None, *, where: str = "") -> None:
    if vc is None:
        return
    why = harness.validation_contract_error(vc)
    if why is not None:
        prefix = f"{where}: " if where else ""
        raise ExpFileError(f"{prefix}{why}")


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:32] or "exp"


def _canonical_hash(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def parse(raw: dict[str, Any], base_dir: Path, content: bytes = b"") -> ExperimentSpec:
    """Validate one N-arm experiment spec; `base_dir` resolves `brief_file`, `content` seeds
    the default `exp_id` when omitted"""
    unknown = set(raw) - TOP_KEYS
    if unknown:
        raise ExpFileError(f"unknown keys: {', '.join(sorted(unknown))}")
    _check_avenv(raw)

    kind = raw.get("kind")
    if kind not in KINDS:
        raise ExpFileError(f"kind must be one of {', '.join(KINDS)}")
    project = _str(raw, "project", True)
    repo = _str(raw, "repo", True)
    default_branch = _str(raw, "default_branch", True)
    title = _str(raw, "title", True)
    assert project and repo and default_branch and title
    if not _REPO.match(repo):
        raise ExpFileError("repo must be owner/name")
    if not _BRANCH.match(default_branch) or default_branch in "cluster/k-":
        raise ExpFileError("default_branch is not a usable branch name")

    has_brief = "brief" in raw and raw["brief"] is not None
    has_brief_file = "brief_file" in raw and raw["brief_file"] is not None
    if has_brief == has_brief_file:
        raise ExpFileError("give exactly one of brief and brief_file")
    if has_brief:
        brief = _str(raw, "brief", True) or ""
    else:
        name = _str(raw, "brief_file", True) or ""
        try:
            brief = (base_dir / name).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise ExpFileError(f"brief_file: {exc}") from exc
        if not brief.strip():
            raise ExpFileError("brief_file is empty")
    if len(brief.encode("utf-8")) > MAX_BRIEF_BYTES:
        raise ExpFileError(f"brief exceeds {MAX_BRIEF_BYTES} bytes")

    ci_checks = _strs(raw, "ci_checks")
    local_tests = raw.get("local_tests", False)
    if not isinstance(local_tests, bool):
        raise ExpFileError("local_tests must be true or false")
    raw_test_cmd = raw.get("test_cmd")
    if local_tests and not (isinstance(raw_test_cmd, str) and raw_test_cmd.strip()):
        raise ExpFileError("local_tests requires test_cmd")
    test_cmd = _str(raw, "test_cmd")
    if not ci_checks and not test_cmd:
        raise ExpFileError("give ci_checks or test_cmd: the cluster merges only on green CI")
    ci_timeout_min = _int(raw, "ci_timeout_min")
    depends_on = _strs(raw, "depends_on")

    # Shared arm defaults
    top_vendor = _str(raw, "vendor")
    top_model = _str(raw, "model")
    top_effort = _str(raw, "effort")
    top_bundle = _str(raw, "bundle")
    _check_bundle_ref(top_bundle)
    top_models = _table(raw, "models")
    top_efforts = _table(raw, "efforts")
    top_subclusters = _bool_table(raw, "subclusters")
    top_vc = _str(raw, "validation_contract")
    _check_validation_contract(top_vc)

    # [arms.<name>] tables (N >= 2, preserving declaration order)
    arms_raw = raw.get("arms")
    if not isinstance(arms_raw, dict):
        raise ExpFileError("arms must be a table with at least 2 named arms ([arms.<name>])")
    if len(arms_raw) < 2:
        raise ExpFileError(f"an experiment needs at least 2 arms (got {len(arms_raw)})")

    arms: list[ArmSpec] = []
    seen_names: set[str] = set()
    for order_idx, (arm_key, arm_raw) in enumerate(arms_raw.items()):
        if not isinstance(arm_key, str) or not ARM_NAME_RE.match(arm_key):
            raise ExpFileError(
                f"invalid arm name {arm_key!r}: must match {ARM_NAME_RE.pattern}"
            )
        if arm_key in seen_names:
            raise ExpFileError(f"duplicate arm name: {arm_key!r}")
        seen_names.add(arm_key)
        where = f"arms.{arm_key}"
        if not isinstance(arm_raw, dict):
            raise ExpFileError(f"{where} must be a table")
        arm_unknown = set(arm_raw) - ARM_KEYS
        if arm_unknown:
            raise ExpFileError(f"{where}: unknown keys: {', '.join(sorted(arm_unknown))}")
        _check_avenv(arm_raw)

        vendor = _str(arm_raw, "vendor", where=where) if "vendor" in arm_raw else top_vendor
        model = _str(arm_raw, "model", where=where) if "model" in arm_raw else top_model
        effort = _str(arm_raw, "effort", where=where) if "effort" in arm_raw else top_effort
        bundle = _str(arm_raw, "bundle", where=where) if "bundle" in arm_raw else top_bundle
        _check_bundle_ref(bundle, where=where)
        models = {**top_models, **_table(arm_raw, "models", where=where)}
        efforts = {**top_efforts, **_table(arm_raw, "efforts", where=where)}
        subclusters = {**top_subclusters, **_bool_table(arm_raw, "subclusters", where=where)}
        vc = (
            _str(arm_raw, "validation_contract", where=where)
            if "validation_contract" in arm_raw
            else top_vc
        )
        _check_validation_contract(vc, where=where)
        harness_label = _str(arm_raw, "harness_label", where=where)
        description = _str(arm_raw, "description", where=where)

        arms.append(ArmSpec(
            arm_name=arm_key,
            arm_order=order_idx,
            description=description,
            harness_label=harness_label,
            vendor=vendor,
            model=model,
            effort=effort,
            bundle=bundle,
            models=models,
            efforts=efforts,
            subclusters=subclusters,
            validation_contract=vc,
        ))

    canonical_body: dict[str, Any] = {
        "kind": kind,
        "project": project,
        "repo": repo,
        "default_branch": default_branch,
        "title": title,
        "brief": brief,
        "depends_on": sorted(set(depends_on)),
        "ci_checks": sorted(set(ci_checks)),
        "test_cmd": test_cmd,
        "ci_timeout_min": ci_timeout_min,
        "arms": [a.canonical() for a in arms],
    }
    if local_tests:  # only when True: a spec without it hashes as it always did
        canonical_body["local_tests"] = True
    spec_hash = _canonical_hash(canonical_body)

    seed = hashlib.sha256(content).hexdigest()[:8] if content else spec_hash[:8]
    exp_id = _str(raw, "exp_id") or f"exp-{_slug(title)}-{seed}"
    if not _ID.match(exp_id):
        raise ExpFileError("exp_id: letters, digits, '.', '_', '-' only, at most 128")
    for arm in arms:
        order_id = f"{exp_id}--{arm.arm_name}"
        if len(order_id) > 128:
            raise ExpFileError(
                f"arm order_id {order_id!r} exceeds 128 characters; shorten exp_id or arm name"
            )
        if order_id in depends_on:
            raise ExpFileError(f"arm order {order_id!r} cannot depend on itself")

    return ExperimentSpec(
        exp_id=exp_id,
        kind=kind,
        project=project,
        repo=repo,
        default_branch=default_branch,
        title=title,
        brief=brief,
        arms=tuple(arms),
        depends_on=depends_on,
        ci_checks=ci_checks,
        test_cmd=test_cmd,
        ci_timeout_min=ci_timeout_min,
        spec_hash=spec_hash,
        local_tests=local_tests,
    )


def load(path: Path) -> ExperimentSpec:
    """Load and validate an experiment spec from a `.toml` or `.json` file"""
    try:
        content = path.read_bytes()
    except OSError as exc:
        raise ExpFileError(f"{path}: {exc.strerror}") from exc
    try:
        text = content.decode("utf-8")
        raw = json.loads(text) if path.suffix.lower() == ".json" else tomllib.loads(text)
    except (UnicodeDecodeError, ValueError) as exc:
        raise ExpFileError(f"{path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ExpFileError(f"{path}: an experiment spec is one table/object")
    return parse(raw, path.parent, content)

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
