# cluster hook protocol 1
"""The order file: one order, serialized, for `cluster client push <file>`

TOML (`.toml`) or JSON (`.json`), one table; every key, its type and the `cluster push` flag it
becomes are in docs/client.md ("The order file"). Required: `kind` (`feature`, `work_order`,
`investigation`, `review`), `project`, `repo`, `default_branch`, `title`, one of `brief` and
`brief_file`, and one of `ci_checks` and `test_cmd`. Optional: `order_id` (default
`<project>-<slug of title>-<8 hex of the file's content>`), `depends_on`, `ci_timeout_min`, `pr`
(a review only), `bundle`, `model`, `effort`, `vendor` (the CLI the sessions run on; the cluster
checks the name and the effort against it at push), `models` and `efforts` (tables of role to
model / effort, over `model` / `effort` for that role; the cluster checks the roles and the
values at push), `local_tests` (true: run `test_cmd` on the supervisor's machine; needs
`test_cmd`).

The contract knows two kinds, `work` and `review`. A feature, a work order and an investigation
are all `work` to the cluster; the client says which in the brief's first line, and an
investigation's header names its deliverable (a findings report, no code changes).
"""

import hashlib
import json
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

KINDS = ("feature", "work_order", "investigation", "review")
HEADERS = {
    "feature": "Order kind: feature. Plan it into tasks and deliver it as one PR to the default"
               " branch.",
    "work_order": "Order kind: work order. One focused change.",
    "investigation": "Order kind: investigation. Deliver findings, not code: commit one report"
                     " at docs/investigations/{order_id}.md and change nothing else.",
    "review": "Order kind: review.",
}
KEYS = {"kind", "project", "repo", "default_branch", "title", "brief", "brief_file", "order_id",
        "depends_on", "ci_checks", "test_cmd", "ci_timeout_min", "pr", "bundle", "model",
        "effort", "vendor", "models", "efforts", "subclusters", "validation_contract",
        "local_tests"}
ROLES = ("lead", "worker", "reviewer", "integrator")
SUPPORTED_VALIDATION_CONTRACTS = ("outer_owns_review",)
UNAVAILABLE_VALIDATION_CONTRACTS = ("inner_owns_task_review",)
_REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
MAX_BRIEF_BYTES = 64 * 1024 - 512  # room for the kind header inside the cluster's 64 KiB


class OrderFileError(Exception):
    pass


@dataclass(frozen=True)
class Order:
    kind: str
    order_id: str
    project: str
    repo: str
    default_branch: str
    title: str
    brief: str
    depends_on: list[str] = field(default_factory=list)
    ci_checks: list[str] = field(default_factory=list)
    test_cmd: str | None = None
    ci_timeout_min: int | None = None
    pr: int | None = None
    bundle: str | None = None
    model: str | None = None
    effort: str | None = None
    vendor: str | None = None
    models: dict[str, str] = field(default_factory=dict)
    efforts: dict[str, str] = field(default_factory=dict)
    subclusters: dict[str, bool] = field(default_factory=dict)
    validation_contract: str | None = None
    local_tests: bool = False

    @property
    def contract_kind(self) -> str:
        return "review" if self.kind == "review" else "work"

    def full_brief(self) -> str:
        return HEADERS[self.kind].format(order_id=self.order_id) + "\n\n" + self.brief

    def push_options(self, brief_path: Path) -> list[tuple[str, str | int | bool | None]]:
        """`cluster push` options (each sent as `--name=value`); the brief as `@brief_path`"""
        return [("order-id", self.order_id), ("project", self.project), ("repo", self.repo),
                ("default-branch", self.default_branch), ("title", self.title),
                ("brief", f"@{brief_path}"), ("kind", self.contract_kind),
                ("depends-on", ",".join(self.depends_on) or None),
                *[("ci-check", check) for check in self.ci_checks],
                ("test-cmd", self.test_cmd), ("ci-timeout", self.ci_timeout_min),
                ("pr", self.pr), ("bundle", self.bundle), ("model", self.model),
                ("effort", self.effort), ("vendor", self.vendor),
                *[("role-model", f"{role}={m}") for role, m in sorted(self.models.items())],
                *[("role-effort", f"{role}={e}") for role, e in sorted(self.efforts.items())],
                *[("role-subcluster", f"{role}={'true' if v else 'false'}")
                  for role, v in sorted(self.subclusters.items())],
                ("validation-contract", self.validation_contract),
                ("local-tests", True if self.local_tests else None)]


def _str(raw: dict[str, Any], key: str, required: bool = False) -> str | None:
    value = raw.get(key)
    if value is None:
        if required:
            raise OrderFileError(f"{key} is required")
        return None
    if not isinstance(value, str) or not value.strip():
        raise OrderFileError(f"{key} must be a non-empty string")
    return value.strip()


def _strs(raw: dict[str, Any], key: str) -> list[str]:
    value = raw.get(key, [])
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        raise OrderFileError(f"{key} must be a list of non-empty strings")
    return [v.strip() for v in value]


def _table(raw: dict[str, Any], key: str) -> dict[str, str]:
    """A table of role to non-empty string (`models`, `efforts`); the roles are the cluster's
    to check"""
    value = raw.get(key, {})
    if not isinstance(value, dict) or not all(
            isinstance(k, str) and k.strip() and isinstance(v, str) and v.strip()
            for k, v in value.items()):
        raise OrderFileError(f"{key} must be a table of role = non-empty string")
    out: dict[str, str] = {}
    for k, v in value.items():
        role = k.strip()
        if "=" in role:  # it would split differently in `--role-model <role>=<value>`
            raise OrderFileError(f"{key}: a role name has no '=': {role!r}")
        if role in out:
            raise OrderFileError(f"{key}: role {role!r} given twice")
        out[role] = v.strip()
    return out


def _bool_table(raw: dict[str, Any], key: str) -> dict[str, bool]:
    """A table of role to bool (`subclusters`); role names and bool types are validated"""
    value = raw.get(key, {})
    if not isinstance(value, dict) or not all(
            isinstance(k, str) and k.strip() and isinstance(v, bool)
            for k, v in value.items()):
        raise OrderFileError(f"{key} must be a table of role = true or false")
    out: dict[str, bool] = {}
    for k, v in value.items():
        role = k.strip()
        if "=" in role:
            raise OrderFileError(f"{key}: a role name has no '=': {role!r}")
        if role not in ROLES:
            raise OrderFileError(f"{key}: unknown role {role!r}; the roles are"
                                 f" {', '.join(ROLES)}")
        if role in out:
            raise OrderFileError(f"{key}: role {role!r} given twice")
        out[role] = v
    return out


def _int(raw: dict[str, Any], key: str) -> int | None:
    value = raw.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise OrderFileError(f"{key} must be a positive integer")
    return value


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:40] or "order"


def parse(raw: dict[str, Any], base_dir: Path, content: bytes = b"") -> Order:
    """Validate one order; `base_dir` resolves `brief_file`, `content` seeds the default id"""
    unknown = set(raw) - KEYS
    if unknown:
        raise OrderFileError(f"unknown keys: {', '.join(sorted(unknown))}")
    kind = raw.get("kind")
    if kind not in KINDS:
        raise OrderFileError(f"kind must be one of {', '.join(KINDS)}")
    project = _str(raw, "project", True)
    repo = _str(raw, "repo", True)
    default_branch = _str(raw, "default_branch", True)
    title = _str(raw, "title", True)
    assert project and repo and default_branch and title
    if not _REPO.match(repo):
        raise OrderFileError("repo must be owner/name")
    if ("brief" in raw) == ("brief_file" in raw):
        raise OrderFileError("give exactly one of brief and brief_file")
    if "brief" in raw:
        brief = _str(raw, "brief", True) or ""
    else:
        name = _str(raw, "brief_file", True) or ""
        try:
            brief = (base_dir / name).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise OrderFileError(f"brief_file: {exc}") from exc
        if not brief.strip():
            raise OrderFileError("brief_file is empty")
    if len(brief.encode("utf-8")) > MAX_BRIEF_BYTES:
        raise OrderFileError(f"brief exceeds {MAX_BRIEF_BYTES} bytes")
    ci_checks = _strs(raw, "ci_checks")
    test_cmd = _str(raw, "test_cmd")
    if not ci_checks and not test_cmd:
        raise OrderFileError("give ci_checks or test_cmd: the cluster merges only on green CI")
    local_tests = raw.get("local_tests", False)
    if not isinstance(local_tests, bool):
        raise OrderFileError("local_tests must be true or false")
    if local_tests and not test_cmd:
        raise OrderFileError("--local-tests requires --test-cmd")
    pr = _int(raw, "pr")
    if (kind == "review") != (pr is not None):
        raise OrderFileError("pr is required for a review and only for a review")
    order_id = _str(raw, "order_id") or (
        f"{project}-{_slug(title)}-{hashlib.sha256(content).hexdigest()[:8]}")
    if not _ID.match(order_id):
        raise OrderFileError("order_id: letters, digits, '.', '_', '-' only, at most 128")
    depends_on = _strs(raw, "depends_on")
    if order_id in depends_on:
        raise OrderFileError("an order cannot depend on itself")
    bundle = _str(raw, "bundle")
    if bundle is not None and "@" not in bundle:
        raise OrderFileError("bundle must be name@version")
    validation_contract = _str(raw, "validation_contract")
    if (validation_contract is not None
            and validation_contract not in SUPPORTED_VALIDATION_CONTRACTS):
        if validation_contract in UNAVAILABLE_VALIDATION_CONTRACTS:
            raise OrderFileError(
                f"validation_contract {validation_contract!r} is not available yet; available: "
                f"{', '.join(SUPPORTED_VALIDATION_CONTRACTS)}")
        raise OrderFileError(
            f"validation_contract must be one of {', '.join(SUPPORTED_VALIDATION_CONTRACTS)}")
    return Order(kind=kind, order_id=order_id, project=project, repo=repo,
                 default_branch=default_branch, title=title, brief=brief,
                 depends_on=depends_on, ci_checks=ci_checks, test_cmd=test_cmd,
                 ci_timeout_min=_int(raw, "ci_timeout_min"), pr=pr, bundle=bundle,
                 model=_str(raw, "model"), effort=_str(raw, "effort"),
                 vendor=_str(raw, "vendor"), models=_table(raw, "models"),
                 efforts=_table(raw, "efforts"), subclusters=_bool_table(raw, "subclusters"),
                 validation_contract=validation_contract, local_tests=local_tests)


def load(path: Path) -> Order:
    try:
        content = path.read_bytes()
    except OSError as exc:
        raise OrderFileError(f"{path}: {exc.strerror}") from exc
    try:
        text = content.decode("utf-8")
        raw = json.loads(text) if path.suffix == ".json" else tomllib.loads(text)
    except (UnicodeDecodeError, ValueError) as exc:
        raise OrderFileError(f"{path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise OrderFileError(f"{path}: an order is one table/object")
    return parse(raw, path.parent, content)

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
