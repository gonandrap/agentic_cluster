# cluster hook protocol 1
"""N-arm experiment specification parser (`cluster exp push <spec>`): TOML or JSON.

Zero third-party dependencies (`tomllib`, `json`). Reuses `orderfile.py` / `orders.PushArgs`
field names and validation rules, preserves arm declaration order (`arm_order = 0..N-1`), and
reserves `avenv` as a forward-compatible harness seam refused cleanly with `bad_args` (E1, E15).
"""

import hashlib
import json
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import harness, idempotency, orders
from .errors import VerbError

#: Kinds accepted in experiment spec files; all map to `orders.PushArgs.kind = "work"`
SPEC_KINDS = ("feature", "work_order", "investigation", "work")
HEADERS = {
    "feature": "Order kind: feature. Plan it into tasks and deliver it as one PR to the default"
               " branch.",
    "work_order": "Order kind: work order. One focused change.",
    "investigation": "Order kind: investigation. Deliver findings, not code: commit one report"
                     " at docs/investigations/{order_id}.md and change nothing else.",
}

TOP_LEVEL_KEYS = frozenset({
    "exp_id", "kind", "project", "repo", "default_branch", "title", "brief", "brief_file",
    "ci_checks", "test_cmd", "ci_timeout_min", "depends_on",
    "vendor", "model", "effort", "bundle", "models", "efforts", "subclusters",
    "validation_contract", "avenv", "arms",
})
ARM_KEYS = frozenset({
    "vendor", "model", "effort", "bundle", "harness_label", "models", "efforts",
    "subclusters", "validation_contract", "description", "avenv",
})

ARM_NAME_RE = re.compile(r"\A[a-z0-9][a-z0-9._-]{0,31}\Z")
EXP_ID_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
_REPO_RE = re.compile(r"\A[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")
_BRANCH_RE = re.compile(r"\A[A-Za-z0-9._/-]+\Z")

AVENV_UNAVAILABLE_DETAIL = "avenv input is not available yet; use bundle = <name>@<version>"
MAX_BRIEF_BYTES = orders.MAX_BRIEF_BYTES


@dataclass(frozen=True)
class ArmSpec:
    """One normalized arm of an N-arm experiment (shared defaults merged with arm overrides)"""

    name: str
    arm_order: int
    vendor: str | None = None
    model: str | None = None
    effort: str | None = None
    bundle: str | None = None
    harness_label: str | None = None
    models: dict[str, str] = field(default_factory=dict)
    efforts: dict[str, str] = field(default_factory=dict)
    subclusters: dict[str, bool] = field(default_factory=dict)
    validation_contract: str | None = None
    description: str | None = None
    avenv: Any = None

    def profile_dict(self) -> dict[str, Any]:
        """Normalized per-arm execution profile snapshot for `experiment_arms.profile_json`"""
        return {
            "vendor": self.vendor,
            "model": self.model,
            "effort": self.effort,
            "bundle": self.bundle,
            "harness_label": self.harness_label,
            "models": dict(self.models),
            "efforts": dict(self.efforts),
            "subclusters": dict(self.subclusters),
            "validation_contract": self.validation_contract,
        }


@dataclass(frozen=True)
class ExperimentSpec:
    """Validated N-arm experiment specification (`N >= 2`, declaration order preserved)"""

    exp_id: str
    kind: str
    project: str
    repo: str
    default_branch: str
    title: str
    brief: str
    arms: tuple[ArmSpec, ...]
    ci_checks: tuple[str, ...] = ()
    test_cmd: str | None = None
    ci_timeout_min: int | None = None
    depends_on: tuple[str, ...] = ()
    spec_hash: str = ""

    @property
    def contract_kind(self) -> str:
        return "work"

    def arm_brief(self, order_id: str) -> str:
        """Brief passed to one arm's `orders.PushArgs` (prepends `orderfile` kind header when
        the spec names `feature`, `work_order` or `investigation`)"""
        header = HEADERS.get(self.kind)
        if header is None:
            return self.brief
        return header.format(order_id=order_id) + "\n\n" + self.brief


def _bad(detail: str) -> VerbError:
    return VerbError("bad_args", detail=detail)


def _str(raw: dict[str, Any], key: str, *, required: bool = False, where: str = "") -> str | None:
    label = f"{where}.{key}" if where else key
    value = raw.get(key)
    if value is None:
        if required:
            raise _bad(f"{label} is required")
        return None
    if not isinstance(value, str) or not value.strip():
        raise _bad(f"{label} must be a non-empty string")
    return value.strip()


def _strs(raw: dict[str, Any], key: str) -> list[str]:
    value = raw.get(key)
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        raise _bad(f"{key} must be a list of non-empty strings")
    return [v.strip() for v in value]


def _int_pos(raw: dict[str, Any], key: str) -> int | None:
    value = raw.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise _bad(f"{key} must be a positive integer")
    return value


def _str_table(raw: dict[str, Any], key: str, *, where: str = "") -> dict[str, str]:
    label = f"{where}.{key}" if where else key
    value = raw.get(key)
    if value is None:
        return {}
    if not isinstance(value, dict) or not all(
        isinstance(k, str) and k.strip() and isinstance(v, str) and v.strip()
        for k, v in value.items()
    ):
        raise _bad(f"{label} must be a table of role = non-empty string")
    out: dict[str, str] = {}
    for k, v in value.items():
        role = k.strip()
        if "=" in role:
            raise _bad(f"{label}: a role name has no '=': {role!r}")
        if role not in harness.ROLES:
            raise _bad(f"{label}: unknown role {role!r}; the roles are {', '.join(harness.ROLES)}")
        if role in out:
            raise _bad(f"{label}: role {role!r} given twice")
        out[role] = v.strip()
    return out


def _bool_table(raw: dict[str, Any], key: str, *, where: str = "") -> dict[str, bool]:
    label = f"{where}.{key}" if where else key
    value = raw.get(key)
    if value is None:
        return {}
    if not isinstance(value, dict) or not all(
        isinstance(k, str) and k.strip() and isinstance(v, bool)
        for k, v in value.items()
    ):
        raise _bad(f"{label} must be a table of role = true or false")
    out: dict[str, bool] = {}
    for k, v in value.items():
        role = k.strip()
        if "=" in role:
            raise _bad(f"{label}: a role name has no '=': {role!r}")
        if role not in harness.ROLES:
            raise _bad(f"{label}: unknown role {role!r}; the roles are {', '.join(harness.ROLES)}")
        if role in out:
            raise _bad(f"{label}: role {role!r} given twice")
        out[role] = v
    return out


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:40] or "exp"


def _read_brief(raw: dict[str, Any], base_dir: Path | None) -> str:
    has_brief = raw.get("brief") is not None
    has_file = raw.get("brief_file") is not None
    if has_brief and has_file:
        raise _bad("give exactly one of brief and brief_file, not both")
    if not has_brief and not has_file:
        raise _bad("give exactly one of brief and brief_file")
    if has_brief:
        value = raw["brief"]
        if not isinstance(value, str):
            raise _bad("brief must be a string")
        text = value
    else:
        name = _str(raw, "brief_file", required=True)
        assert name is not None
        root = Path.cwd() if base_dir is None else base_dir
        path = (root / name) if not Path(name).is_absolute() else Path(name)
        try:
            with path.open("rb") as fh:
                data = fh.read(MAX_BRIEF_BYTES + 1)
        except OSError as exc:
            raise _bad(f"brief_file: {exc.strerror or exc}") from exc
        if len(data) > MAX_BRIEF_BYTES:
            raise _bad("brief_file exceeds 64 KiB")
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise _bad("brief_file is not UTF-8") from exc
    if len(text.encode("utf-8")) > MAX_BRIEF_BYTES:
        raise _bad("brief exceeds 64 KiB")
    if not text.strip():
        raise _bad("brief is empty")
    return text


def _compute_spec_hash(
    *,
    exp_id: str,
    kind: str,
    project: str,
    repo: str,
    default_branch: str,
    title: str,
    brief: str,
    ci_checks: tuple[str, ...],
    test_cmd: str | None,
    ci_timeout_min: int | None,
    depends_on: tuple[str, ...],
    arms: tuple[ArmSpec, ...],
) -> str:
    payload = {
        "exp_id": exp_id,
        "kind": kind,
        "project": project,
        "repo": repo,
        "default_branch": default_branch,
        "title": title,
        "brief": brief,
        "ci_checks": list(ci_checks),
        "test_cmd": test_cmd,
        "ci_timeout_min": ci_timeout_min,
        "depends_on": list(depends_on),
        "arms": [
            {
                "name": arm.name,
                "arm_order": arm.arm_order,
                "description": arm.description,
                **arm.profile_dict(),
            }
            for arm in arms
        ],
    }
    return idempotency.args_hash(payload)


def parse_spec(
    raw: dict[str, Any],
    *,
    base_dir: Path | None = None,
    content: bytes | None = None,
) -> ExperimentSpec:
    """Validate and normalize one N-arm experiment spec mapping (`N >= 2`)."""
    if not isinstance(raw, dict):
        raise _bad("experiment spec must be a table/object")
    unknown = set(raw) - TOP_LEVEL_KEYS
    if unknown:
        raise _bad(f"unknown top-level keys: {', '.join(sorted(unknown))}")

    # Reserved top-level avenv seam (E15)
    if raw.get("avenv") is not None:
        if raw.get("bundle") is not None:
            raise _bad(f"specify either bundle or avenv, not both ({AVENV_UNAVAILABLE_DETAIL})")
        raise _bad(AVENV_UNAVAILABLE_DETAIL)

    kind_raw = raw.get("kind", "work")
    if not isinstance(kind_raw, str) or kind_raw not in SPEC_KINDS:
        raise _bad(f"kind must be one of {', '.join(SPEC_KINDS)}")

    project = _str(raw, "project", required=True)
    repo = _str(raw, "repo", required=True)
    default_branch = _str(raw, "default_branch", required=True)
    title = _str(raw, "title", required=True)
    assert project and repo and default_branch and title

    if not _REPO_RE.fullmatch(repo):
        raise _bad("repo must be <owner/name>")
    if not _BRANCH_RE.fullmatch(default_branch) or default_branch in "cluster/k-":
        raise _bad("default_branch is not a usable branch name")

    brief = _read_brief(raw, base_dir)
    ci_checks = tuple(_strs(raw, "ci_checks"))
    test_cmd = _str(raw, "test_cmd")
    if not ci_checks and not test_cmd:
        raise _bad("give ci_checks or test_cmd")
    ci_timeout_min = _int_pos(raw, "ci_timeout_min")
    depends_on = tuple(_strs(raw, "depends_on"))

    seed = content if content is not None else idempotency.canonical(raw).encode("utf-8")
    exp_id = _str(raw, "exp_id") or f"exp-{_slug(title)}-{hashlib.sha256(seed).hexdigest()[:8]}"
    if not EXP_ID_RE.fullmatch(exp_id):
        raise _bad("exp_id: letters, digits, '.', '_', '-' only, starting with alphanumeric,"
                   " at most 128 characters")

    # Shared optional execution defaults inherited by every arm
    shared_vendor = _str(raw, "vendor")
    shared_model = _str(raw, "model")
    shared_effort = _str(raw, "effort")
    shared_bundle = _str(raw, "bundle")
    shared_models = _str_table(raw, "models")
    shared_efforts = _str_table(raw, "efforts")
    shared_subclusters = _bool_table(raw, "subclusters")
    shared_vc = _str(raw, "validation_contract")
    if shared_vc is not None:
        vc_why = harness.validation_contract_error(shared_vc)
        if vc_why:
            raise _bad(vc_why)

    arms_raw = raw.get("arms")
    if not isinstance(arms_raw, dict):
        raise _bad("arms table is required and must be a mapping of arm name to table")
    if len(arms_raw) < 2:
        raise _bad(f"experiment requires at least 2 arms (got {len(arms_raw)})")

    arms: list[ArmSpec] = []
    for arm_order, (arm_name, arm_val) in enumerate(arms_raw.items()):
        if not isinstance(arm_name, str) or not ARM_NAME_RE.fullmatch(arm_name):
            raise _bad(f"invalid arm name {arm_name!r}: must match {ARM_NAME_RE.pattern}")
        if not isinstance(arm_val, dict):
            raise _bad(f"arms.{arm_name} must be a table/object")
        unknown_arm = set(arm_val) - ARM_KEYS
        if unknown_arm:
            raise _bad(f"arms.{arm_name}: unknown keys: {', '.join(sorted(unknown_arm))}")

        where = f"arms.{arm_name}"
        arm_has_avenv = arm_val.get("avenv") is not None
        arm_has_bundle = arm_val.get("bundle") is not None
        if arm_has_avenv:
            if arm_has_bundle:
                raise _bad(
                    f"{where}: specify either bundle or avenv, not both"
                    f" ({AVENV_UNAVAILABLE_DETAIL})"
                )
            raise _bad(f"{where}: {AVENV_UNAVAILABLE_DETAIL}")

        vendor = _str(arm_val, "vendor", where=where)
        model = _str(arm_val, "model", where=where)
        effort = _str(arm_val, "effort", where=where)
        bundle = _str(arm_val, "bundle", where=where)
        harness_label = _str(arm_val, "harness_label", where=where)
        description = _str(arm_val, "description", where=where)
        arm_models = _str_table(arm_val, "models", where=where)
        arm_efforts = _str_table(arm_val, "efforts", where=where)
        arm_subclusters = _bool_table(arm_val, "subclusters", where=where)
        arm_vc = _str(arm_val, "validation_contract", where=where)
        if arm_vc is not None:
            vc_why = harness.validation_contract_error(arm_vc)
            if vc_why:
                raise _bad(f"{where}: {vc_why}")

        arms.append(ArmSpec(
            name=arm_name,
            arm_order=arm_order,
            vendor=vendor if vendor is not None else shared_vendor,
            model=model if model is not None else shared_model,
            effort=effort if effort is not None else shared_effort,
            bundle=bundle if bundle is not None else shared_bundle,
            harness_label=harness_label,
            models={**shared_models, **arm_models},
            efforts={**shared_efforts, **arm_efforts},
            subclusters={**shared_subclusters, **arm_subclusters},
            validation_contract=arm_vc if arm_vc is not None else shared_vc,
            description=description,
            avenv=None,
        ))

    arms_tuple = tuple(arms)
    spec_hash = _compute_spec_hash(
        exp_id=exp_id,
        kind=kind_raw,
        project=project,
        repo=repo,
        default_branch=default_branch,
        title=title,
        brief=brief,
        ci_checks=ci_checks,
        test_cmd=test_cmd,
        ci_timeout_min=ci_timeout_min,
        depends_on=depends_on,
        arms=arms_tuple,
    )
    return ExperimentSpec(
        exp_id=exp_id,
        kind=kind_raw,
        project=project,
        repo=repo,
        default_branch=default_branch,
        title=title,
        brief=brief,
        arms=arms_tuple,
        ci_checks=ci_checks,
        test_cmd=test_cmd,
        ci_timeout_min=ci_timeout_min,
        depends_on=depends_on,
        spec_hash=spec_hash,
    )


def load_spec(path: Path | str) -> ExperimentSpec:
    """Load and validate an experiment spec file (TOML or `.json`)."""
    spec_path = Path(path)
    try:
        content = spec_path.read_bytes()
    except OSError as exc:
        raise _bad(f"{spec_path}: {exc.strerror or exc}") from exc
    try:
        text = content.decode("utf-8")
        raw = json.loads(text) if spec_path.suffix.lower() == ".json" else tomllib.loads(text)
    except (UnicodeDecodeError, ValueError) as exc:
        raise _bad(f"{spec_path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise _bad(f"{spec_path}: experiment spec must be one table/object")
    return parse_spec(raw, base_dir=spec_path.parent, content=content)


#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
