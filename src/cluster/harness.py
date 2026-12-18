# cluster hook protocol 1
"""Harness bundles (design 3.6): manifest validation, the role overlay, and composing one
per-session settings file plus the launch flags for a role (3.4).

A bundle is a directory `{manifest.json, agents/<role>.md}`; installed bundles live in
`$CLUSTER_HOME/bundles/<name>/<version>/`, and the default one ships in this package
(`cluster/bundles/default/`). Everything here is pure except `load`, `add` and
`install_agents`, which read or write the files they name.
"""

import contextlib
import copy
import functools
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from . import CONTRACT

ROLES = ("lead", "worker", "reviewer", "integrator")
#: The start-context targets name these two (3.5)
TARGET_ROLES = ("lead", "worker")
DEFAULT_BUNDLE_DIR = Path(__file__).parent / "bundles" / "default"
DEFAULT_REF = "default@1"

#: `claude --help` choices, less `bypassPermissions` (refused: it would skip every guard)
PERMISSION_MODES = ("acceptEdits", "auto", "dontAsk", "manual", "plan")
BYPASS_MODES = ("bypassPermissions",)
EFFORTS = ("low", "medium", "high", "xhigh", "max")
USER_MEMORY = ("exclude", "include")
MIN_AUTOCOMPACT = 100_000
#: Hook events the cluster registers; the settings file's only hooks (3.7)
HOOK_EVENTS = ("PreToolUse", "PostToolUse", "Stop", "StopFailure")
#: Setting sources a session loads (3.6): a session can write `.claude/settings.local.json`
SETTING_SOURCES = "project"

MANIFEST_KEYS = (
    "name", "version", "contract", "permission_mode", "autocompact_window", "auto_continue",
    "auto_mode", "user_memory", "connectors", "bundled_skills", "git_instructions", "plugins",
    "tool_search", "chrome", "rotation", "start_context_target", "ignore_paths", "settings",
    "roles",
)
ROLE_KEYS = ("agent", "model", "effort", "deny_tools", "settings")
OPTIONAL_ROLE_KEYS = ("allow_subcluster", "max_subagents_per_turn", "max_subagents_per_session")
DEFAULT_MAX_SUBAGENTS_PER_TURN = 4
DEFAULT_MAX_SUBAGENTS_PER_SESSION = 12
DEFAULT_VALIDATION_CONTRACT = "outer_owns_review"
SUPPORTED_VALIDATION_CONTRACTS = ("outer_owns_review",)
UNAVAILABLE_VALIDATION_CONTRACTS = ("inner_owns_task_review",)
#: Tools that must stay denied even when `allow_subcluster` enables `Agent` on Claude
SUBCLUSTER_KEEP_DENIED = (
    "AskUserQuestion", "EnterPlanMode", "EnterWorktree", "ExitWorktree",
    "ListAgents", "ScheduleWakeup", "SendMessage", "Workflow",
)

#: Settings keys the cluster writes itself (first-class keys, 3.6), as dotted paths
FIRST_CLASS_SETTINGS = {
    "permissions.defaultMode": "permission_mode",
    "autoCompactWindow": "autocompact_window",
    "autoContinueAtUsageLimit": "auto_continue",
    "autoMode": "auto_mode",
    "claudeMdExcludes": "user_memory",
    "disableClaudeAiConnectors": "connectors",
    "disableBundledSkills": "bundled_skills",
    "includeGitInstructions": "git_instructions",
    "enabledPlugins": "plugins",
    "env.ENABLE_TOOL_SEARCH": "tool_search",
    "agent": "roles.<role>.agent",
    "model": "roles.<role>.model",
    "effortLevel": "roles.<role>.effort",
    "autoMemoryEnabled": "the cluster (always false)",
}
#: Settings keys refused with a named reason; every other key off the pass-through
#: allowlist is refused too, with a generic one
REFUSED_SETTINGS = {
    "disableAllHooks": "would switch off `cluster hook`",
    "hooks": "the only hook is `cluster hook`, registered by the cluster",
    "apiKeyHelper": "runs a command outside the hook and swaps the session's credentials",
    "skipDangerousModePermissionPrompt": "only serves a bypass permission mode",
    "otelHeadersHelper": "runs a command outside the hook",
    "awsCredentialExport": "runs a command outside the hook",
    "awsAuthRefresh": "runs a command outside the hook",
    "gcpAuthRefresh": "runs a command outside the hook",
    "statusLine": "runs a command outside the hook",
    "fileSuggestion": "runs a command outside the hook",
    "enableAllProjectMcpServers": "starts the repository's own MCP servers",
    "enabledMcpjsonServers": "starts the repository's own MCP servers",
    "cleanupPeriodDays": "deletes the user's transcripts",
}
#: The pass-through allowlist: `settings` may hold only these keys (3.6)
PASS_THROUGH_KEYS = ("permissions", "env")
PASS_THROUGH_PERMISSIONS = ("allow", "ask", "deny")
#: `settings.env` may hold only these names
PASS_THROUGH_ENV = ("LANG", "LC_ALL", "NO_COLOR", "TZ")
#: `auto_mode` fields (CLI 2.1.337: `autoMode.{environment, allow, soft_deny, hard_deny,
#: deny}`), each a list of strings
AUTO_MODE_KEYS = ("allow", "deny", "environment", "hard_deny", "soft_deny")
#: Env names refused with a named reason (all are off the allowlist anyway)
REFUSED_ENV = {
    "PATH": "decides which `cluster`, `git` and `gh` the session and its hook run",
    "HOME": "moves user memory, git config and the Claude config the guards rely on",
    "BASH_ENV": "runs a file before every shell command, the hook's included",
    "ENV": "runs a file before every sh command, the hook's included",
    "GITHUB_TOKEN": "a different GitHub identity for gh",
    "ENABLE_TOOL_SEARCH": "the cluster writes it from `tool_search`",
}
REFUSED_ENV_PREFIXES = {
    "CLAUDE_": "configures Claude Code itself (hooks, shell, memory, compaction)",
    "ANTHROPIC_": "overrides models and credentials the manifest sets",
    "NODE_": "changes how the Claude Code runtime loads",
    "CLUSTER_": "the cluster's own identity variables",
    "GH_": "gh's configuration and identity",
    "GIT_": "git's configuration, hooks and directories",
    "LD_": "loads code into every process, the hook's included",
    "PYTHON": "loads code into the Python running `cluster hook`",
}
#: Removed from the environment the supervisor spawns a session with (`*`: a prefix):
#: names from the user's own shell that would switch off or reroute the hook, or override
#: what the settings file sets
SCRUB_ENV = (
    "ANTHROPIC_DEFAULT_*", "ANTHROPIC_MODEL", "BASH_ENV", "CLAUDE_CODE_AUTO_COMPACT_WINDOW",
    "CLAUDE_CODE_SAFE_MODE", "CLAUDE_CODE_SHELL_PREFIX", "CLAUDE_CODE_SIMPLE",
    "CLAUDE_ENV_FILE", "CLUSTER_*", "ENV", "GIT_CONFIG_*", "GIT_DIR", "LD_AUDIT",
    "LD_PRELOAD", "PYTHONHOME", "PYTHONPATH", "PYTHONSTARTUP",
)
#: Always stripped by `scrub_env` unconditionally; kept separate from `SCRUB_ENV` so
#: `Composed.unset` (and `tests/golden/launch-*.json`) stays unchanged when new flags are omitted
ALWAYS_SCRUB_ENV = ("CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS",)
#: Agent-file frontmatter keys a role definition may carry; others could set a permission
#: mode, register hooks or MCP servers, or fight the manifest's model and effort
AGENT_KEYS = ("name", "description", "tools", "disallowedTools")


class BundleError(ValueError):
    """A bundle that does not validate; `errors` lists every problem found"""

    def __init__(self, errors: list[str]):
        super().__init__("bad bundle: " + "; ".join(errors))
        self.errors = errors


# -- validation (pure)


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _ident(v: Any) -> bool:
    return isinstance(v, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", v) is not None


def _str_list(v: Any) -> bool:
    return isinstance(v, list) and all(isinstance(x, str) for x in v)


def _check_env(where: str, env: Any, errors: list[str]) -> None:
    if not isinstance(env, dict):
        errors.append(f"{where}: must be an object")
        return
    for key in sorted(env):
        prefix = next((p for p in REFUSED_ENV_PREFIXES if key.startswith(p)), None)
        if key in REFUSED_ENV:
            errors.append(f"{where}.{key}: refused: {REFUSED_ENV[key]}")
        elif prefix is not None:
            errors.append(f"{where}.{key}: refused: {prefix}* "
                          f"{REFUSED_ENV_PREFIXES[prefix]}")
        elif key not in PASS_THROUGH_ENV:
            errors.append(f"{where}.{key}: refused: not on the env allowlist "
                          f"({', '.join(PASS_THROUGH_ENV)})")
        elif not isinstance(env[key], str):
            errors.append(f"{where}.{key}: must be a string")


def check_settings(where: str, settings: Any) -> list[str]:
    """Problems with a pass-through `settings` object (bundle, role overlay, or a project's
    tracked `.claude/settings.json`). Allowlist only: `permissions.{allow, ask, deny}` and
    `env` names on PASS_THROUGH_ENV; every other key is refused, by name"""
    if not isinstance(settings, dict):
        return [f"{where}: must be an object"]
    errors: list[str] = []
    for key in sorted(settings):
        value = settings[key]
        if key in REFUSED_SETTINGS:
            errors.append(f"{where}.{key}: refused: {REFUSED_SETTINGS[key]}")
        elif key in FIRST_CLASS_SETTINGS:
            errors.append(f"{where}.{key}: refused: the cluster writes it from "
                          f"`{FIRST_CLASS_SETTINGS[key]}`")
        elif key == "permissions":
            if not isinstance(value, dict):
                errors.append(f"{where}.permissions: must be an object")
                continue
            for sub in sorted(value):
                if sub == "defaultMode":
                    errors.append(f"{where}.permissions.defaultMode: refused: the cluster "
                                  "writes it from `permission_mode`")
                elif sub not in PASS_THROUGH_PERMISSIONS:
                    errors.append(f"{where}.permissions.{sub}: refused: not on the "
                                  "pass-through allowlist (permissions.allow, ask, deny)")
                elif not _str_list(value[sub]):
                    errors.append(f"{where}.permissions.{sub}: must be a list of rules")
        elif key == "env":
            _check_env(f"{where}.env", value, errors)
        else:
            errors.append(f"{where}.{key}: refused: not on the pass-through allowlist "
                          "(permissions.allow, permissions.ask, permissions.deny, env)")
    return errors


def check_tracked_settings(path: Path | str) -> list[str]:
    """The same check over a project's tracked `.claude/settings.json` (absent: no problem),
    for the supervisor to run before it spawns in a tree"""
    path = Path(path)
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as e:
        return [f"{path.name}: unreadable or not JSON: {e}"]
    return check_settings(path.name, data)


#: Tracked project settings keys that break the cluster's guards (3.6): they switch the hook
#: off, run commands outside it, or start the repository's own MCP servers. Unlike the
#: bundle allowlist above, a project's tracked `hooks`, `permissions` and ordinary keys pass.
GUARD_BREAKING_SETTINGS = (
    "disableAllHooks", "apiKeyHelper", "otelHeadersHelper", "awsCredentialExport",
    "awsAuthRefresh", "gcpAuthRefresh", "statusLine", "fileSuggestion",
    "enableAllProjectMcpServers", "enabledMcpjsonServers", "skipDangerousModePermissionPrompt",
)
#: Tracked `env` names that reroute the hook, the shell it runs in, or git (`*`: a prefix)
GUARD_BREAKING_ENV = (
    "PATH", "HOME", "BASH_ENV", "ENV", "NODE_OPTIONS", "CLAUDE_CODE_SHELL_PREFIX",
    "CLAUDE_CODE_SIMPLE", "CLAUDE_CODE_SAFE_MODE", "CLAUDE_ENV_FILE", "CLUSTER_*", "GIT_*",
    "LD_*", "PYTHON*",
)


def guard_breaking_keys(settings: Any, where: str = "settings") -> list[str]:
    """Problems with a project's tracked settings file that break the guards (empty: none).
    Not the bundle allowlist (`check_settings`): tracked hooks and permissions are allowed."""
    if not isinstance(settings, dict):
        return [f"{where}: must be an object"]
    errors = [f"{where}.{k}: refused: {REFUSED_SETTINGS[k]}"
              for k in GUARD_BREAKING_SETTINGS if k in settings]
    perms = settings.get("permissions")
    if isinstance(perms, dict) and perms.get("defaultMode") in BYPASS_MODES:
        errors.append(f"{where}.permissions.defaultMode: refused: bypasses every guard")
    env = settings.get("env")
    if isinstance(env, dict):
        exact = {n for n in GUARD_BREAKING_ENV if not n.endswith("*")}
        prefixes = tuple(n[:-1] for n in GUARD_BREAKING_ENV if n.endswith("*"))
        errors += [f"{where}.env.{k}: refused: reroutes the hook, its shell or git"
                   for k in sorted(env) if k in exact or k.startswith(prefixes)]
    return errors


def scrub_env(base: Mapping[str, str]) -> dict[str, str]:
    """`base` without the SCRUB_ENV and ALWAYS_SCRUB_ENV names"""
    names = (*SCRUB_ENV, *ALWAYS_SCRUB_ENV)
    exact = {n for n in names if not n.endswith("*")}
    prefixes = tuple(n[:-1] for n in names if n.endswith("*"))
    return {k: v for k, v in base.items() if k not in exact and not k.startswith(prefixes)}


def parse_agent(text: str) -> tuple[dict[str, str], str]:
    """An agent file's `---` frontmatter (`key: value` lines) and its body"""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        raise ValueError("no frontmatter")
    try:
        end = next(i for i in range(1, len(lines)) if lines[i].strip() == "---")
    except StopIteration:
        raise ValueError("frontmatter not closed") from None
    meta: dict[str, str] = {}
    for line in lines[1:end]:
        if not line.strip():
            continue
        key, sep, value = line.partition(":")
        if not sep or not key.strip():
            raise ValueError(f"bad frontmatter line: {line!r}")
        meta[key.strip()] = value.strip()
    return meta, "\n".join(lines[end + 1:]).strip() + "\n"


def _check_agent(role: str, path: str, text: str | None, errors: list[str]) -> None:
    where = f"agents file {path}"
    if text is None:
        errors.append(f"{where}: missing")
        return
    try:
        meta, body = parse_agent(text)
    except ValueError as e:
        errors.append(f"{where}: {e}")
        return
    if meta.get("name") != f"cluster-{role}":
        errors.append(f"{where}: name must be cluster-{role}")
    if not meta.get("description"):
        errors.append(f"{where}: description is required")
    for key in sorted(set(meta) - set(AGENT_KEYS)):
        errors.append(f"{where}: {key}: refused: a role definition carries only "
                      f"{', '.join(AGENT_KEYS)}; the manifest sets the rest")
    if not body.strip():
        errors.append(f"{where}: empty prompt")


def _check_role(role: str, spec: Any, errors: list[str]) -> None:
    where = f"roles.{role}"
    if not isinstance(spec, dict):
        errors.append(f"{where}: must be an object")
        return
    if "inherit" in spec:
        if role != "integrator":
            errors.append(f"{where}.inherit: only the integrator may inherit")
        elif spec["inherit"] != "worker":
            errors.append(f"{where}.inherit: must be \"worker\"")
        keys = set(spec) - {"inherit"}
    else:
        keys = set(spec)
        for key in ROLE_KEYS:
            if key not in spec:
                errors.append(f"{where}: missing required key: {key}")
    for key in sorted(keys - (set(ROLE_KEYS) | set(OPTIONAL_ROLE_KEYS))):
        errors.append(f"{where}: unknown key: {key}")
    if "agent" in spec:
        agent = spec["agent"]
        parts = PurePosixPath(agent).parts if isinstance(agent, str) else ()
        if (not parts or PurePosixPath(agent).is_absolute() or ".." in parts
                or parts[0] != "agents" or not agent.endswith(".md")):
            errors.append(f"{where}.agent: must be a path agents/<file>.md inside the bundle")
    if "model" in spec and not (isinstance(spec["model"], str) and spec["model"].strip()):
        errors.append(f"{where}.model: must be a non-empty string")
    if "effort" in spec and spec["effort"] not in EFFORTS:
        errors.append(f"{where}.effort: must be one of {', '.join(EFFORTS)}")
    if "deny_tools" in spec:
        deny = spec["deny_tools"]
        if not (isinstance(deny, list) and all(isinstance(t, str) and t for t in deny)):
            errors.append(f"{where}.deny_tools: must be a list of tool names")
    if "settings" in spec:
        errors.extend(check_settings(f"{where}.settings", spec["settings"]))
    if "allow_subcluster" in spec and not isinstance(spec["allow_subcluster"], bool):
        errors.append(f"{where}.allow_subcluster: must be true or false")
    for cap in ("max_subagents_per_turn", "max_subagents_per_session"):
        if cap in spec and not (_is_int(spec[cap]) and spec[cap] > 0):
            errors.append(f"{where}.{cap}: must be a positive integer")


def resolve_roles(roles: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """Each role's own entry; `{"inherit": "worker", ...}` is the worker's, with its own keys
    on top. Optional subcluster fields are always present (`allow_subcluster` defaults to None
    so callers can distinguish omitted from explicit false; caps default to 4 and 12)"""
    out: dict[str, dict[str, Any]] = {}
    for role in ROLES:
        spec = dict(roles[role])
        if "inherit" in spec:
            base = dict(roles[spec.pop("inherit")])
            spec = {**base, **spec}
        spec.setdefault("allow_subcluster", None)
        spec.setdefault("max_subagents_per_turn", DEFAULT_MAX_SUBAGENTS_PER_TURN)
        spec.setdefault("max_subagents_per_session", DEFAULT_MAX_SUBAGENTS_PER_SESSION)
        out[role] = spec
    return out


def resolve_allow_subcluster(bundle_role: Mapping[str, Any],
                             order_override: bool | None = None) -> bool:
    """Effective `allow_subcluster` for one role: order override > bundle manifest > False"""
    if order_override is not None:
        return order_override
    bundle_val = bundle_role.get("allow_subcluster")
    if isinstance(bundle_val, bool):
        return bundle_val
    return False


def validation_contract_error(value: str) -> str | None:
    """Why `value` is not a supported `validation_contract` (None when valid)"""
    if value in SUPPORTED_VALIDATION_CONTRACTS:
        return None
    if value in UNAVAILABLE_VALIDATION_CONTRACTS:
        return (f"validation_contract {value!r} is not available yet; available: "
                f"{', '.join(SUPPORTED_VALIDATION_CONTRACTS)}")
    return f"validation_contract must be one of {', '.join(SUPPORTED_VALIDATION_CONTRACTS)}"


def validation_contract_note(role: str, validation_contract: str | None,
                             allow_subcluster: bool, *,
                             worker_allow_subcluster: bool | None = None) -> str:
    """Mode A (`outer_owns_review`) top-down prompt addendum for `role` (empty for reviewer)"""
    contract = validation_contract or DEFAULT_VALIDATION_CONTRACT
    if contract != "outer_owns_review" or role == "reviewer":
        return ""
    if role in ("worker", "integrator"):
        if allow_subcluster:
            sub = ("Subagents (`allow_subcluster`) are enabled for this role: use subagents only"
                   " for codebase exploration, independent implementation slices, or targeted"
                   " checks, never for code review.")
        else:
            sub = "Subagents (`allow_subcluster`) are disabled for this role."
        return (
            "\n## Validation contract\n"
            f"Active validation_contract: `{contract}`.\n"
            "- Run only the tests your change touches plus lint and typecheck (never the full"
            " suite; CI runs it on your PR).\n"
            "- Do NOT spawn a code-review subagent: the outer merge queue spawns a fresh cold"
            " reviewer after CI passes.\n"
            f"- {sub}\n"
        )
    if role == "lead":
        if worker_allow_subcluster:
            sub = ("Worker subclusters (`allow_subcluster`) are enabled: prefer coarser, cohesive"
                   " tasks over micro-tasks so workers can parallelize internally without extra"
                   " PR queue hops.")
        else:
            sub = ("Worker subclusters (`allow_subcluster`) are disabled: workers run as single"
                   " sessions without internal subagents.")
        return (
            "\n## Validation contract\n"
            f"Active validation_contract: `{contract}`.\n"
            "- Never create review-only tasks: the outer merge queue spawns a fresh cold"
            " reviewer after CI passes.\n"
            f"- {sub}\n"
        )
    return ""


def validate(manifest: Any, agents: Mapping[str, str | None] | None = None) -> list[str]:
    """Every problem with a manifest (empty: valid). `agents` maps each agent path the
    manifest names to the file's text (None: missing); omitted, agent files are not checked.
    Pure: what `push` calls for its `bad_bundle` check (2.1)"""
    if not isinstance(manifest, dict):
        return ["manifest: must be a JSON object"]
    errors: list[str] = []
    for key in MANIFEST_KEYS:
        if key not in manifest:
            errors.append(f"missing required key: {key}")
    for key in sorted(set(manifest) - set(MANIFEST_KEYS)):
        errors.append(f"unknown key: {key}")
    m = manifest
    for key in ("name", "version"):
        if key in m and not _ident(m[key]):
            errors.append(f"{key}: must be a string of letters, digits, '.', '_' or '-'")
    if "contract" in m and not (_is_int(m["contract"]) and m["contract"] == CONTRACT):
        errors.append(f"contract: must be {CONTRACT}")
    if "permission_mode" in m:
        mode = m["permission_mode"]
        if mode in BYPASS_MODES:
            errors.append(f"permission_mode: refused: {mode} skips every permission check")
        elif mode not in PERMISSION_MODES:
            errors.append(f"permission_mode: must be one of {', '.join(PERMISSION_MODES)}")
    if "autocompact_window" in m and not (_is_int(m["autocompact_window"])
                                          and m["autocompact_window"] >= MIN_AUTOCOMPACT):
        errors.append(f"autocompact_window: must be an integer >= {MIN_AUTOCOMPACT}")
    for key in ("auto_continue", "connectors", "bundled_skills", "git_instructions",
                "tool_search", "chrome"):
        if key in m and not isinstance(m[key], bool):
            errors.append(f"{key}: must be true or false")
    if "auto_mode" in m:
        auto = m["auto_mode"]
        if not isinstance(auto, dict):
            errors.append("auto_mode: must be an object (may be {})")
        else:
            for key in sorted(auto):
                if key not in AUTO_MODE_KEYS:
                    errors.append(f"auto_mode.{key}: refused: not an autoMode field "
                                  f"({', '.join(AUTO_MODE_KEYS)})")
                elif not _str_list(auto[key]):
                    errors.append(f"auto_mode.{key}: must be a list of strings")
    if "user_memory" in m and m["user_memory"] not in USER_MEMORY:
        errors.append("user_memory: must be exclude or include")
    if "plugins" in m:
        plugins = m["plugins"]
        if not (isinstance(plugins, dict)
                and all(isinstance(k, str) and isinstance(v, bool) for k, v in plugins.items())):
            errors.append("plugins: must map plugin ids to true or false")
    if "rotation" in m:
        rot = m["rotation"]
        if not (isinstance(rot, dict) and set(rot) == {"soft_pct", "hard_pct"}
                and all(_is_int(v) and 0 < v <= 100 for v in rot.values())
                and rot["soft_pct"] < rot["hard_pct"]):
            errors.append("rotation: must be {soft_pct, hard_pct}, percentages, soft < hard")
    if "start_context_target" in m:
        target = m["start_context_target"]
        if not (isinstance(target, dict) and set(target) == set(TARGET_ROLES)
                and all(_is_int(v) and v > 0 for v in target.values())):
            errors.append("start_context_target: must be {lead, worker}, positive token counts")
    if "ignore_paths" in m:
        paths = m["ignore_paths"]
        if not (isinstance(paths, list) and all(isinstance(p, str) and p for p in paths)):
            errors.append("ignore_paths: must be a list of globs")
    if "settings" in m:
        errors.extend(check_settings("settings", m["settings"]))
    if "roles" in m:
        roles = m["roles"]
        if not isinstance(roles, dict):
            errors.append("roles: must be an object")
        else:
            for role in ROLES:
                if role not in roles:
                    errors.append(f"roles: missing required role: {role}")
                else:
                    _check_role(role, roles[role], errors)
            for role in sorted(set(roles) - set(ROLES)):
                errors.append(f"roles: unknown role: {role}")
            if agents is not None and not [e for e in errors if e.startswith("roles")]:
                for role, spec in resolve_roles(roles).items():
                    _check_agent(role, spec["agent"], agents.get(spec["agent"]), errors)
    return errors


# -- loading


@dataclass(frozen=True)
class Agent:
    """One role definition: `--agent cluster-<role>`"""

    name: str
    description: str
    prompt: str
    meta: dict[str, str]

    def as_json(self) -> dict[str, Any]:
        """The `--agents` entry"""
        entry: dict[str, Any] = {"description": self.description, "prompt": self.prompt}
        for key in ("tools", "disallowedTools"):
            if key in self.meta:
                entry[key] = [t.strip() for t in self.meta[key].split(",") if t.strip()]
        return entry

    def as_file(self) -> str:
        """The `.claude/agents/<name>.md` text"""
        head = "".join(f"{k}: {self.meta[k]}\n" for k in AGENT_KEYS if k in self.meta)
        return f"---\n{head}---\n{self.prompt}"


@dataclass(frozen=True)
class Bundle:
    root: Path
    manifest: dict[str, Any]
    roles: dict[str, dict[str, Any]]
    agents: dict[str, Agent]

    @property
    def ref(self) -> str:
        return f"{self.manifest['name']}@{self.manifest['version']}"


def _read_manifest(root: Path) -> tuple[Any, list[str]]:
    try:
        return json.loads((root / "manifest.json").read_text()), []
    except OSError as e:
        return None, [f"manifest.json: unreadable: {e.strerror or e}"]
    except ValueError as e:
        return None, [f"manifest.json: not JSON: {e}"]


def _agent_texts(root: Path, manifest: Any) -> dict[str, str | None]:
    texts: dict[str, str | None] = {}
    roles = manifest.get("roles") if isinstance(manifest, dict) else None
    if not isinstance(roles, dict):
        return texts
    for spec in roles.values():
        path = spec.get("agent") if isinstance(spec, dict) else None
        if isinstance(path, str) and path not in texts:
            try:
                texts[path] = (root / path).read_text()
            except OSError:
                texts[path] = None
    return texts


def validate_dir(root: Path | str) -> list[str]:
    """Every problem with the bundle directory at `root` (empty: valid)"""
    root = Path(root)
    manifest, errors = _read_manifest(root)
    if errors:
        return errors
    return validate(manifest, _agent_texts(root, manifest))


def load(root: Path | str) -> Bundle:
    """The bundle at `root`, validated; BundleError lists every problem"""
    root = Path(root)
    manifest, errors = _read_manifest(root)
    texts = _agent_texts(root, manifest) if not errors else {}
    errors = errors or validate(manifest, texts)
    if errors:
        raise BundleError(errors)
    roles = resolve_roles(manifest["roles"])
    agents = {}
    for role, spec in roles.items():
        meta, body = parse_agent(texts[spec["agent"]] or "")
        meta = {**meta, "name": f"cluster-{role}"}
        agents[role] = Agent(meta["name"], meta["description"], body, meta)
    return Bundle(root, manifest, roles, agents)


def load_default() -> Bundle:
    return load(DEFAULT_BUNDLE_DIR)


def parse_ref(ref: str) -> tuple[str, str]:
    name, sep, version = ref.partition("@")
    if not sep or not _ident(name) or not _ident(version):
        raise BundleError([f"bundle reference {ref!r}: must be <name>@<version>"])
    return name, version


def bundle_dir(cluster_home: Path | str, ref: str) -> Path:
    """Where `name@version` lives: installed under CLUSTER_HOME, else the packaged default"""
    name, version = parse_ref(ref)
    installed = Path(cluster_home) / "bundles" / name / version
    if not installed.exists() and ref == DEFAULT_REF:
        return DEFAULT_BUNDLE_DIR
    return installed


def ref_errors(cluster_home: Path | str, ref: str | None) -> list[str]:
    """`push --bundle` check: problems with the named bundle (None: the default); a
    non-empty result is `bad_bundle`"""
    try:
        root = bundle_dir(cluster_home, ref or DEFAULT_REF)
    except BundleError as e:
        return e.errors
    if not root.is_dir():
        return [f"bundle {ref}: not installed (cluster harness add <dir>)"]
    return validate_dir(root)


def add(src: Path | str, cluster_home: Path | str) -> Path:
    """`cluster harness add <dir>`: validate, then copy into bundles/<name>/<version>.
    A version is immutable: the same content again is a no-op, different content is refused"""
    bundle = load(src)
    dest = Path(cluster_home) / "bundles" / bundle.manifest["name"] / bundle.manifest["version"]
    files = ["manifest.json", *sorted({spec["agent"] for spec in bundle.roles.values()})]
    if dest.exists():
        same = all((dest / f).is_file() and (dest / f).read_bytes() == (bundle.root / f)
                   .read_bytes() for f in files)
        if not same:
            raise BundleError([f"bundle {bundle.ref}: already installed with other content; "
                               "give it a new version"])
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix=".add-", dir=dest.parent))
    for f in files:
        (tmp / f).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(bundle.root / f, tmp / f)
    os.replace(tmp, dest)
    return dest


# -- composition


def deep_merge(base: Mapping[str, Any], over: Mapping[str, Any]) -> dict[str, Any]:
    """Objects merge, lists concatenate without duplicates, scalars replace; later wins"""
    out = copy.deepcopy(dict(base))
    for key, value in over.items():
        if isinstance(out.get(key), dict) and isinstance(value, dict):
            out[key] = deep_merge(out[key], value)
        elif isinstance(out.get(key), list) and isinstance(value, list):
            merged = list(out[key])
            for item in value:
                if item not in merged:
                    merged.append(copy.deepcopy(item))
            out[key] = merged
        else:
            out[key] = copy.deepcopy(value)
    return out


def _unique(items: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(items))


def memory_excludes(home: PurePosixPath, cluster_home: PurePosixPath) -> list[str]:
    """`user_memory: exclude`: the user's memory and rules, and every memory file in
    CLUSTER_HOME and the directories above it (probe A: they load as project memory).
    Pure: it names paths whether or not they exist, so the output is stable"""
    out = [str(home / ".claude" / "CLAUDE.md"), str(home / ".claude" / "rules" / "**")]
    for d in (cluster_home, *cluster_home.parents):
        for rel in ("CLAUDE.md", "CLAUDE.local.md", ".claude/CLAUDE.md", ".claude/rules/**"):
            out.append(str(d / rel))
    return _unique(out)


@dataclass(frozen=True)
class SessionContext:
    """What one session's composition needs to know about the session"""

    role: str
    session_id: str
    cluster_home: str
    home: str
    branch: str              # CLUSTER_BRANCH: the lead's cluster/<id>, a worker's work/<id>/<t>
    settings_path: str       # $CLUSTER_HOME/clusters/<id>/settings/<session_id>.json
    cluster_bin: str = "cluster"
    model: str | None = None   # the order's --model, over the role's
    effort: str | None = None  # the order's --effort, over the role's
    allow_subcluster: bool | None = None
    validation_contract: str | None = None
    worker_allow_subcluster: bool | None = None


@dataclass(frozen=True)
class Composed:
    settings: dict[str, Any]
    flags: list[str]
    env: dict[str, str]
    settings_path: str
    #: Names (`*`: prefix) to remove from the spawning environment before adding `env`
    unset: tuple[str, ...] = SCRUB_ENV

    def process_env(self, base: Mapping[str, str]) -> dict[str, str]:
        """The environment to spawn the session with: the supervisor's own less the scrub list,
        and never `env` (`CLUSTER_*`): a `claude` call that starts the daemon hands it its
        environment, and every session the daemon hosts later inherits it, the user's own
        included. The identity travels in the settings file's `env` and the hook command. The
        scrub list itself cannot be relied on once a daemon runs: a session takes the
        environment of whichever client started the daemon (design 3.6)."""
        return scrub_env(base)

    @property
    def settings_text(self) -> str:
        return json.dumps(self.settings, indent=2, sort_keys=True) + "\n"

    def write(self) -> Path:
        """Write the settings file (temp file and rename)"""
        path = Path(self.settings_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.tmp")
        tmp.write_text(self.settings_text)
        os.replace(tmp, path)
        return path


#: The supervisor's environment names that move guarded places, and the hook flag each
#: travels as: Claude's config dir (`--config-dir` is the cluster's name for it), gh's, the
#: XDG config home. Read once, from the supervisor's environment, when a session is composed
#: (`guard_inputs`), and carried in every vendor's session identity: the Claude hook's command
#: line, the agy hook's command line and launch (gate 2). The one source both vendors' guards
#: read, so a Claude and an agy session have the same guarded places
GUARD_FLAGS = {"--config-dir": "CLUSTER_CONFIG_DIR", "--claude-config-dir": "CLAUDE_CONFIG_DIR",
               "--gh-config-dir": "GH_CONFIG_DIR", "--xdg-config-home": "XDG_CONFIG_HOME",
               "--codex-home": "CODEX_HOME"}


@dataclass(frozen=True)
class VendorFacts:
    """What the guard keeps every session from, for one vendor: plain data on the guard path
    (the hook imports no vendor module). The adapter reads its own from here: one source"""

    #: The executable
    cli: str
    #: Directories under the user's home: no session reads or writes them (`vendor_dir`)
    home_dirs: tuple[str, ...] = ()
    #: Directories under the cluster home: the same
    state_dirs: tuple[str, ...] = ()
    #: Login files under the user's home (`credentials`)
    logins: tuple[str, ...] = ()
    #: Configuration dirs under the user's home that hold a login (`.credentials.json`,
    #: `.env`) and transcripts (`projects/`): Claude's kind (the guard's `claude_dirs`)
    config_dirs: tuple[str, ...] = ()
    #: Guard inputs (`GUARD_FLAGS`) whose value is one more such configuration dir
    config_env: tuple[str, ...] = ()
    #: Guard inputs (`GUARD_FLAGS`) whose value is one more of its home dirs (`vendor_dir`,
    #: as `home_dirs`): the CLI's own variable for it (Codex's `CODEX_HOME`)
    env_dirs: tuple[str, ...] = ()
    #: Login files under each `env_dirs` value (`credentials`)
    env_logins: tuple[str, ...] = ()
    #: Paths at a tree's top level the CLI loads configuration from (a name, or
    #: `<dir>/<name>`): created by no session while the CLI is installed (`vendor_config`)
    tree_roots: tuple[str, ...] = ()
    #: Programs this CLI's tool shell runs itself as a file patch (Codex: `apply_patch`, its
    #: patch format read from the argument or a here-document): every file the patch names is
    #: a write, judged by the guard as one (`patch_programs`)
    shell_patch: tuple[str, ...] = ()
    #: `SHELL_VARS` this CLI's sessions run without (its tools need none of them): left out
    #: of its shell's environment, and so never expanded by the guard for its sessions
    shell_scrub: tuple[str, ...] = ()
    #: Where the bare CLI name is text, not a command: (program, options) means the word
    #: right after one of `options` of an unknown program `program` (`pytest -k agy`); an
    #: option `""`: any operand (`make agy` names a target: what a Makefile runs is tree code,
    #: allowed for any target). Fail closed, installed or not: everywhere else an unknown
    #: program's word `cli` is run (`nice agy`, `uv run agy`), and a path to it (`./agy`)
    #: always. The programs with rules of their own (`grep`, `rg`, `git log`, `echo`, `cat`,
    #: `ls`, ...) judge their arguments themselves
    text_args: tuple[tuple[str, tuple[str, ...]], ...] = ()
    #: `tree_roots` other vendors own too (`.claude/skills`): refused to this CLI's own
    #: sessions only. Every other session may edit them; the CLI's holder refuses a tree
    #: holding one (agy: `vendor_files_in_tree`)
    session_roots: tuple[str, ...] = ()
    #: Where the CLI saves the whole output of a tool call it cut short in the conversation:
    #: a regex, matched whole, of a path relative to the session's own state dir
    #: (`<cluster home>/<state_dirs[0]>/<cluster id>/<session id>/`). The one read under
    #: `vendor_dir` a session of this CLI gets: Read only, of its own such file, exactly
    #: (`guards.own_output`)
    saved_output: str = ""


#: Every vendor's facts, by vendor name (`vendors.KNOWN`). agy's are probed on 1.5.27
#: (docs/vendors.md 4.4), codex's on 0.174.0
VENDOR_FACTS = {
    "claude": VendorFacts(cli="claude", config_dirs=(".claude",),
                          config_env=("CLUSTER_CONFIG_DIR", "CLAUDE_CONFIG_DIR")),
    "agy": VendorFacts(cli="agy", home_dirs=(".gemini",), state_dirs=("agy",),
                       logins=(".gemini/oauth_creds.json", ".gemini/google_accounts.json",
                               ".gemini/.env"),
                       tree_roots=(".agents", ".agent", "_agents", "_agent",
                                   ".claude/skills", ".gemini/skills", ".cursor/skills"),
                       shell_scrub=("CLAUDE_CONFIG_DIR",),
                       text_args=(("pytest", ("-k", "-m")), ("py.test", ("-k", "-m")),
                                  ("make", ("",))),
                       session_roots=(".claude/skills", ".gemini/skills", ".cursor/skills"),
                       # "The tool's output was truncated ... You can find the full output
                       # in a file at file://<this>" (agy 1.5.27, 1.5.28; docs/vendors.md 4.4)
                       saved_output=(r"gemini/antigravity-cli/brain/[0-9a-f]{8}-[0-9a-f]{4}-"
                                     r"[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/\.system_generated"
                                     r"/steps/(?:0|[1-9][0-9]{0,5})/output\.txt")),
    # codex-cli 0.174.0: `.codex` holds the login (`auth.json`), and a trusted project's
    # configuration in a tree (the cluster runs no tree trusted; the user's own Codex may).
    # Its tool shell runs without CODEX_HOME.
    "codex": VendorFacts(cli="codex", home_dirs=(".codex",), state_dirs=("codex",),
                         logins=(".codex/auth.json",), tree_roots=(".codex",),
                         env_dirs=("CODEX_HOME",), env_logins=("auth.json",),
                         shell_patch=("apply_patch", "applypatch"),
                         shell_scrub=("CODEX_HOME",),
                         text_args=(("pytest", ("-k", "-m")), ("py.test", ("-k", "-m")),
                                    ("make", ("",)))),
}

#: Where a CLI is installed when it is not on the PATH the guard sees: the package managers'
#: bin dirs, and the user's own (under the session's user home)
INSTALL_DIRS = ("/opt/homebrew/bin", "/usr/local/bin")
HOME_INSTALL_DIRS = (".local/bin", "bin")


@functools.lru_cache(maxsize=64)
def cli_installed(cli: str, path: str, user_home: str = "") -> bool:
    """`cli` is installed: an executable on `path` (the hook's PATH, which is the
    supervisor's, where it resolves the CLI) or in an install dir (`INSTALL_DIRS`, and
    `HOME_INSTALL_DIRS` under `user_home`). The one answer the guard uses (once per hook
    process)"""
    if shutil.which(cli, path=path) is not None:
        return True
    dirs = [*INSTALL_DIRS, *(f"{user_home.rstrip('/')}/{d}" for d in HOME_INSTALL_DIRS
                             if user_home.startswith("/"))]
    return any(os.path.isfile(f"{d}/{cli}") and os.access(f"{d}/{cli}", os.X_OK)
               for d in dirs)

#: Guard inputs a session's shell has, with the value the guard got them as: the guard
#: expands them as the shell does (`$GH_CONFIG_DIR/hosts.yml` is gh's login), and an unset
#: one stays unknown (OPAQUE), never empty. `CLUSTER_CONFIG_DIR` is not one: `CLUSTER_*` is
#: scrubbed from every session (`SCRUB_ENV`). `ZDOTDIR` is agy's and Codex's own (each
#: session's empty one)
SHELL_VARS = ("CLAUDE_CONFIG_DIR", "GH_CONFIG_DIR", "XDG_CONFIG_HOME", "ZDOTDIR", "CODEX_HOME")


def vendor_guarded(cluster_home: str, homes: Iterable[str], env: Mapping[str, str]
                   ) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...],
                              tuple[str, ...]]:
    """(directories, tree roots, login files, configuration dirs) every session is kept from,
    whatever its own vendor: the union of `VENDOR_FACTS` for each of the session's homes and
    its guard inputs `env`"""
    ch = cluster_home.rstrip("/")
    dirs: list[str] = []
    roots: list[str] = []
    logins: list[str] = []
    configs: list[str] = []
    homes = [h.rstrip("/") for h in homes]
    for f in VENDOR_FACTS.values():
        roots += f.tree_roots
        dirs += [f"{ch}/{d}" for d in f.state_dirs]
        for h in homes:
            dirs += [f"{h}/{d}" for d in f.home_dirs]
            logins += [f"{h}/{x}" for x in f.logins]
            configs += [f"{h}/{d}" for d in f.config_dirs]
        configs += [env[k] for k in f.config_env if env.get(k, "").startswith("/")]
        for k in f.env_dirs:
            if env.get(k, "").startswith("/"):
                dirs.append(env[k].rstrip("/"))
                logins += [f"{env[k].rstrip('/')}/{x}" for x in f.env_logins]
    return (tuple(dict.fromkeys(dirs)), tuple(dict.fromkeys(roots)),
            tuple(dict.fromkeys(logins)), tuple(dict.fromkeys(configs)))


def guard_inputs(environ: Mapping[str, str]) -> dict[str, str]:
    """The `GUARD_FLAGS` names set in `environ` to an absolute path"""
    return {k: environ[k] for k in GUARD_FLAGS.values() if environ.get(k, "").startswith("/")}


def guard_flags(guard: Mapping[str, str]) -> list[str]:
    """`guard` (`guard_inputs`) as hook flags"""
    out: list[str] = []
    for flag, name in GUARD_FLAGS.items():
        if guard.get(name, "").startswith("/"):
            out += [flag, guard[name]]
    return out


def hook_entries(cluster_bin: str = "cluster", cluster_home: str | None = None,
                 session_id: str | None = None, *, role: str | None = None,
                 branch: str | None = None, user_home: str | None = None,
                 config_dir: str | None = None, guard: Mapping[str, str] | None = None
                 ) -> dict[str, list[dict[str, Any]]]:
    """The settings file's only hooks: `cluster hook --home <home> --session <id> --role <r>
    --branch <b> --user-home <dir> --config-dir <dir>` on each event, so neither the hook's
    identity nor the paths it guards depend on the process environment (3.6): a `--bg`
    session's hooks run in the daemon's. PreToolUse has no matcher, so it sees every tool, Bash,
    file writes and `mcp__*` included (3.7)"""
    command = f"{_quote(cluster_bin)} hook"
    wait = "" if cluster_home is None else swap_wait(cluster_home)
    for flag, value in (("home", cluster_home), ("session", session_id), ("role", role),
                        ("branch", branch), ("user-home", user_home),
                        ("config-dir", config_dir)):
        if value is not None:
            command += f" --{flag} {_quote(value)}"
    rest = guard_flags({k: v for k, v in (guard or {}).items() if k != "CLUSTER_CONFIG_DIR"})
    for flag, value in zip(rest[::2], rest[1::2], strict=True):
        command += f" {flag} {_quote(value)}"
    return {event: [{"hooks": [{"type": "command",
                                "command": wait + (
                                    fail_closed(command, cluster_bin, cluster_home)
                                    if event == "PreToolUse" else command)}]}]
            for event in HOOK_EVENTS}


#: `$CLUSTER_HOME/upgrade.swap`: present while `cluster upgrade` runs `uv tool install --force`
#: over the live package (`upgrade.swap_marker`), which empties the tool directory and fills
#: it again in place: for about a second the `cluster` entry point is missing, then present
#: before every module is
SWAP_MARKER = "upgrade.swap"
#: Each hook command first waits while the marker is there, at most this long (0.25 s steps)
SWAP_WAIT_S = 15
#: A marker older than this many minutes (an upgrade killed by SIGKILL) is not waited for
SWAP_STALE_MIN = 2


def swap_wait(cluster_home: str) -> str:
    """The shell prefix of every hook command: while `upgrade.swap` is present (and fresh),
    sleep, at most `SWAP_WAIT_S` seconds. It reads no stdin, so the payload reaches the hook.
    Past the bound the hook runs anyway: a PreToolUse that cannot run is refused
    (`FAIL_CLOSED`), never allowed"""
    marker = _quote(f"{cluster_home.rstrip('/')}/{SWAP_MARKER}")
    steps = SWAP_WAIT_S * 4
    return (f'_w=0; while [ -e {marker} ] && [ -n "$(find {marker} -mmin -{SWAP_STALE_MIN}'
            f' 2>/dev/null)" ] && [ "$_w" -lt {steps} ]; do sleep 0.25; _w=$((_w+1)); done; ')


#: The exit code a PreToolUse hook gives for an allow when its command sets
#: `ALLOW_ENV=ALLOW_EXIT`, and only for an explicit one (`hook.main`): not 0, which any
#: process that ends without deciding also gives (a function cut short returns None, and
#: `sys.exit(None)` is 0). An environment variable, not an argument: code from before this
#: protocol drops every inherited `CLUSTER_*` name when the identity flags are given, so it
#: is never handed something it would refuse as malformed
ALLOW_EXIT = 42
ALLOW_ENV = "CLUSTER_HOOK_ALLOW_EXIT"
#: The first line of every module of a package that speaks the protocol
#: (`tests/test_guard_truncation.py` holds each to it). A prefix of such a module, however
#: short, that still imports has it; no module of an older package has it
PROTOCOL_HEADER = "# cluster hook protocol 1"
#: `$CLUSTER_HOME/run/hook-fallback`: one line (epoch seconds) per PreToolUse an older
#: package answered; `cluster doctor` reports the last day's
FALLBACK_FILE = "hook-fallback"


def fail_closed(command: str, cluster_bin: str = "cluster",
                cluster_home: str | None = None) -> str:
    """The PreToolUse form of a hook command. `ALLOW_EXIT` becomes 0 (allow) and 2 stays 2
    (refuse), stdout untouched. Exit 0 is an allow only on positive proof that a complete
    package from before the protocol answered (`_PRE_PROTOCOL`): the package directory
    beside the entry point `cluster_bin` resolves to has `cli.py` and `hook.py` and no module
    whose line is `PROTOCOL_HEADER` (grep's own "no match", exit 1: an unreadable file or
    folder, a file gone mid-scan, a grep without `--include` or no grep at all is no proof),
    which no install of this code, complete or cut short, can show while it imports (`uv tool
    install` empties the package directory before it fills it, so one install never mixes
    versions). That allow is loud: a stderr line and a
    `FALLBACK_FILE` line. Anything else becomes 2 with one line on stderr: 0 from this
    code (it ended without deciding), 1 (an import failed), 126/127 (the binary removed or
    not executable mid-life, which Claude Code would treat as a non-blocking error and run
    the tool unguarded). PostToolUse/Stop stay fail-open"""
    record = ""
    if cluster_home is not None:
        run_dir = _quote(f"{cluster_home.rstrip('/')}/run")
        record = (f' mkdir -p {run_dir} 2>/dev/null; date +%s >>'
                  f' {run_dir}/{FALLBACK_FILE} 2>/dev/null;')
    pre = (f'_p=$(readlink -f "$(command -v {_quote(cluster_bin)})") &&'
           ' _d=$(dirname "$(dirname "$_p")") &&'
           ' for _k in "$_d"/lib/python*/site-packages/cluster; do :; done &&'
           ' [ -f "$_k/cli.py" ] && [ -f "$_k/hook.py" ] &&'
           f' {{ grep -rqsx --include="*.py" {_quote(PROTOCOL_HEADER)} "$_k"; [ "$?" -eq 1 ]; }}')
    return (f"{ALLOW_ENV}={ALLOW_EXIT} {command}"
            f'; c=$?; [ "$c" -eq {ALLOW_EXIT} ] && exit 0; [ "$c" -eq 2 ] && exit 2;'
            f' if [ "$c" -eq 0 ] && {pre}; then'
            ' echo "cluster hook: answered by an install from before the explicit-allow'
            ' protocol: its exit 0 taken as allow (run cluster upgrade)" >&2;'
            f'{record} exit 0; fi;'
            ' echo "cluster hook could not run or decide (exit $c): tool call refused;'
            ' retry it in a few seconds (a cluster upgrade may be replacing the hook)" >&2;'
            ' exit 2')


def _quote(word: str) -> str:
    return word if re.fullmatch(r"[A-Za-z0-9_./-]+", word) else "'" + word.replace(
        "'", "'\\''") + "'"


def agents_json(bundle: Bundle, roles: Iterable[str]) -> str:
    """The `--agents` value: the named roles' definitions, compact and key-sorted"""
    return json.dumps({f"cluster-{r}": bundle.agents[r].as_json() for r in roles},
                      sort_keys=True, separators=(",", ":"))


def compose(bundle: Bundle, role: str, ctx: SessionContext) -> Composed:
    """One session's settings file content, launch flags and environment (3.4, 3.6).
    The flags exclude `claude --bg -n <name>` and the prompt, which the spawn adds"""
    if role not in ROLES:
        raise ValueError(f"unknown role {role!r}")
    if ctx.role != role:
        raise ValueError(f"context is for {ctx.role!r}, not {role!r}")
    for name in ("cluster_home", "home", "settings_path"):
        if not PurePosixPath(getattr(ctx, name)).is_absolute():
            raise ValueError(f"{name} must be an absolute path")
    if ctx.effort is not None and ctx.effort not in EFFORTS:
        raise ValueError(f"effort must be one of {', '.join(EFFORTS)}")
    m = bundle.manifest
    spec = bundle.roles[role]
    model = ctx.model or spec["model"]
    effort = ctx.effort or spec["effort"]
    agent = f"cluster-{role}"
    env = {"CLUSTER_HOME": ctx.cluster_home, "CLUSTER_SESSION": ctx.session_id,
           "CLUSTER_ROLE": role, "CLUSTER_BRANCH": ctx.branch}
    excludes = (memory_excludes(PurePosixPath(ctx.home), PurePosixPath(ctx.cluster_home))
                if m["user_memory"] == "exclude" else [])
    guard = guard_inputs(os.environ)  # the supervisor's (GUARD_FLAGS)
    cluster_part: dict[str, Any] = {
        "permissions": {"defaultMode": m["permission_mode"], "deny": list(spec["deny_tools"])},
        "autoCompactWindow": m["autocompact_window"],
        "autoContinueAtUsageLimit": m["auto_continue"],
        "autoMode": m["auto_mode"],
        "claudeMdExcludes": excludes,
        "disableClaudeAiConnectors": not m["connectors"],
        "disableBundledSkills": not m["bundled_skills"],
        "includeGitInstructions": m["git_instructions"],
        # auto-memory writes under ~/.claude/projects, which the hook keeps sessions out of
        "autoMemoryEnabled": False,
        "enabledPlugins": m["plugins"],
        "agent": agent,
        "model": model,
        "effortLevel": effort,
        "env": {**env, "ENABLE_TOOL_SEARCH": "true" if m["tool_search"] else "false"},
        "disableAllHooks": False,
        "hooks": hook_entries(ctx.cluster_bin, ctx.cluster_home, ctx.session_id, role=role,
                              branch=ctx.branch, user_home=ctx.home,
                              config_dir=guard.get("CLUSTER_CONFIG_DIR",
                                                   f"{ctx.home.rstrip('/')}/.claude"),
                              guard=guard),
    }
    settings = deep_merge(deep_merge(m["settings"], spec["settings"]), cluster_part)
    # Replaced, not merged: nothing below the cluster may add to these
    for key in ("hooks", "enabledPlugins", "autoMode", "claudeMdExcludes"):
        settings[key] = copy.deepcopy(cluster_part[key])
    # Subcluster Agent toggle: only when explicitly configured via order override or bundle key,
    # keeping v1 default bundle composition byte-identical when both are omitted
    if ctx.allow_subcluster is not None or spec.get("allow_subcluster") is not None:
        effective_allow = resolve_allow_subcluster(spec, ctx.allow_subcluster)
        deny = list(settings["permissions"]["deny"])
        if effective_allow:
            deny = [t for t in deny if t != "Agent"]
            for tool in SUBCLUSTER_KEEP_DENIED:
                if tool not in deny:
                    deny.append(tool)
        elif "Agent" not in deny:
            deny.append("Agent")
        settings["permissions"]["deny"] = deny
    if (ctx.validation_contract is not None or ctx.allow_subcluster is not None
            or ctx.worker_allow_subcluster is not None):
        effective_allow = resolve_allow_subcluster(spec, ctx.allow_subcluster)
        worker_allow = (ctx.worker_allow_subcluster if ctx.worker_allow_subcluster is not None
                        else resolve_allow_subcluster(bundle.roles["worker"]))
        note = validation_contract_note(role, ctx.validation_contract, effective_allow,
                                        worker_allow_subcluster=worker_allow)
        if note:
            entry = bundle.agents[role].as_json()
            entry["prompt"] = entry["prompt"] + note
            agents_arg = json.dumps({agent: entry}, sort_keys=True, separators=(",", ":"))
        else:
            agents_arg = agents_json(bundle, [role])
    else:
        agents_arg = agents_json(bundle, [role])
    flags = [
        "--agents", agents_arg,
        "--agent", agent,
        "--setting-sources", SETTING_SOURCES,
        "--settings", ctx.settings_path,
        "--permission-mode", m["permission_mode"],
        "--model", model,
        "--effort", effort,
        "--autocompact", str(m["autocompact_window"]),
    ]
    if not m["chrome"]:
        flags.append("--no-chrome")
    return Composed(settings, flags, env, ctx.settings_path)


def install_agents(bundle: Bundle, tree: Path | str,
                   roles: Iterable[str] = ROLES) -> list[Path]:
    """Write the role definitions into `<tree>/.claude/agents/cluster-<role>.md`, where a
    session started in that tree under `--setting-sources project` finds them without
    `--agents`. Compose passes `--agents` (only the session's own role, so the other
    definitions stay out of its context); this is the on-disk alternative"""
    target = Path(tree) / ".claude" / "agents"
    target.mkdir(parents=True, exist_ok=True)
    written = []
    for role in roles:
        path = target / f"cluster-{role}.md"
        tmp = path.with_name(f".{path.name}.tmp")
        tmp.write_text(bundle.agents[role].as_file())
        os.replace(tmp, path)
        written.append(path)
    return written


# -- the verb


def harness_verb(_verb: str, argv: list[str]) -> int:
    """`cluster harness add <dir> [--json]`: validate a bundle directory and install it under
    `$CLUSTER_HOME/bundles/<name>/<version>` (`add`); prints `{ok, ref, path}` or
    `{ok: false, error: "bad_bundle", errors}`"""
    from . import boundary, home

    as_json = "--json" in argv
    args = [a for a in argv if a != "--json"]
    if len(args) != 2 or args[0] != "add":
        boundary.emit({"ok": False, "error": "bad_args",
                       "detail": "usage: cluster harness add <dir> [--json]"}, as_json)
        return boundary.BAD_ARGS

    def body() -> dict[str, Any]:
        try:
            dest = add(args[1], home.cluster_home())
        except BundleError as exc:
            return {"ok": False, "error": "bad_bundle", "errors": exc.errors}
        return {"ok": True, "ref": load(dest).ref, "path": str(dest)}

    return boundary.guarded(body, as_json)


#: What `run_inert_git` blanks in each filter driver the repository's configuration defines
_FILTER_KEYS = (("clean", ""), ("smudge", ""), ("process", ""), ("required", "false"))
#: Its fixed overrides: no fsmonitor, no hooks, no attributes file of the user's, no
#: submodule read (a submodule's own configuration is not the one whose drivers are blanked),
#: and no transport at all: a promisor's lazy fetch of a missing object (a rename's source in
#: `diff -M` or `status`) would otherwise run the repository's `core.sshCommand`,
#: `core.gitProxy`, credential helper or `ext::` command
_INERT_CONFIG = (("core.fsmonitor", "false"), ("core.hooksPath", os.devnull),
                 ("core.untrackedCache", "false"), ("core.attributesFile", os.devnull),
                 ("diff.ignoreSubmodules", "all"), ("status.submoduleSummary", "false"),
                 ("submodule.recurse", "false"), ("fetch.recurseSubmodules", "false"),
                 ("protocol.allow", "never"))
#: The sections whose per-name keys `run_inert_git` overrides: every filter driver, and
#: every `protocol.<name>.allow` (which would win over `protocol.allow`)
_NAMED = ("filter", "protocol")
#: What the read-back reads: the fixed keys, every filter driver and every protocol
_CHECKED = ("^(filter\\.|protocol\\.|"
            + "|".join(re.escape(k.lower()) + "$" for k, _ in _INERT_CONFIG) + ")")
#: The environment names that would add configuration of their own
_CONFIG_ENV = ("GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT", "GIT_CONFIG", "GIT_DIR",
               "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE")
#: The environment names that point git at other files than the tree's own (another git dir,
#: index, object store, work tree or namespace), or make it write a trace: never passed on
_REDIRECT_ENV = ("GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE",
                 "GIT_CEILING_DIRECTORIES", "GIT_DISCOVERY_ACROSS_FILESYSTEM",
                 "GIT_REPLACE_REF_BASE", "GIT_NO_REPLACE_OBJECTS", "GIT_SHALLOW_FILE",
                 "GIT_EXEC_PATH", "GIT_EXTERNAL_DIFF", "GIT_SSH", "GIT_SSH_COMMAND",
                 "GIT_PAGER", "GIT_EDITOR", "GIT_ASKPASS", "GIT_PROXY_COMMAND",
                 "GIT_ALLOW_PROTOCOL", "GIT_PROTOCOL_FROM_USER", "GIT_NO_LAZY_FETCH")


def _scrubbed(env: Mapping[str, str]) -> dict[str, str]:
    """`env` without anything that adds configuration, redirects git or traces it"""
    return {k: v for k, v in env.items()
            if k not in _CONFIG_ENV and k not in _REDIRECT_ENV
            and not k.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_", "GIT_TRACE"))}


#: The longest one configuration read may take
INERT_CONFIG_TIMEOUT_S = 5.0


#: The `UnsafeGit` codes that pause the order (a slow git, `git_read_incomplete`, only makes
#: its caller read the task as touching everything)
UNSAFE_GIT_PAUSES = ("git_config_unsafe", "git_config_changed", "git_too_old")


class UnsafeGit(Exception):
    """git on a session's tree could not be kept from running a repository's program:
    `git_config_unsafe` (the configuration could not be read, or a driver could not be
    blanked: no git ran) or `git_config_changed` (a filter driver appeared while git ran: a
    program may already have run). The caller records the task as touching everything and
    pauses the order"""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code, self.detail = code, detail


def _config_entries(root: str, env: Mapping[str, str], fixed: Sequence[str] = (),
                    pattern: str = r"^(filter|protocol)\.", git: str = "git"
                    ) -> list[tuple[str, str]] | None:
    """Every entry matching `pattern` git sees at `root` (includes followed, with the `-c`
    arguments `fixed`), in git's order"""
    try:
        p = subprocess.run([git, *fixed, "-C", root, "config", "-z", "--get-regexp",
                            pattern],
                           capture_output=True, env=dict(env), stdin=subprocess.DEVNULL,
                           timeout=INERT_CONFIG_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError):
        return None
    if p.returncode not in (0, 1):  # 1: none
        return None
    out = []
    for item in p.stdout.decode("utf-8", "surrogateescape").split("\0"):
        if item:
            key, _, value = item.partition("\n")
            out.append((key, value))
    return out


def _filter_names(root: str, env: Mapping[str, str], git: str = "git"
                  ) -> frozenset[tuple[str, str]] | None:
    """The (section, name) of every filter driver and every named protocol the configuration
    at `root` defines; None when unreadable or when a name holds a newline (it could not be
    named back)"""
    entries = _config_entries(root, env, git=git)
    if entries is None:
        return None
    names = set()
    for key, _ in entries:
        if key.count(".") < 2:
            continue
        section, rest = key.split(".", 1)
        name = rest.rsplit(".", 1)[0]
        if "\n" in name or "\r" in name:
            return None
        if section in _NAMED:
            names.add((section, name))
    return frozenset(names)


def _inert_env(env: Mapping[str, str], names: frozenset[tuple[str, str]]) -> dict[str, str]:
    """`env` with every override as `GIT_CONFIG_KEY_n` / `GIT_CONFIG_VALUE_n`: key and value
    apart, so no name (`a=b`, dots, quotes) splits into another key. Every filter driver is
    blanked and every named protocol is `never`; `GIT_NO_LAZY_FETCH` also stops a promisor's
    fetch (a git before 2.45 ignores it: `protocol.allow=never` still holds there)"""
    out = {k: v for k, v in env.items()
           if k not in _CONFIG_ENV and not k.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))}
    pairs = [(f"filter.{n}.{k}", v) for s, n in sorted(names) if s == "filter"
             for k, v in _FILTER_KEYS]
    pairs += [(f"protocol.{n}.allow", "never") for s, n in sorted(names) if s == "protocol"]
    out["GIT_CONFIG_COUNT"] = str(len(pairs))
    for i, (k, v) in enumerate(pairs):
        out[f"GIT_CONFIG_KEY_{i}"], out[f"GIT_CONFIG_VALUE_{i}"] = k, v
    out.update({"GIT_CONFIG_NOSYSTEM": "1", "GIT_ATTR_NOSYSTEM": "1",
                "GIT_TERMINAL_PROMPT": "0", "GIT_NO_LAZY_FETCH": "1"})
    return out


#: The oldest git that reads `GIT_CONFIG_COUNT` / `GIT_CONFIG_KEY_n` (2.31)
GIT_ENV_CONFIG_MIN = (2, 31)


def git_version(path: str, git: str = "git") -> tuple[tuple[int, int] | None, str]:
    """(major, minor) of `git version` (`git`, as `path` finds it when not absolute) and its
    text; (None, why) when it does not run or answers otherwise (`cluster doctor` too)"""
    try:
        p = subprocess.run([git, "version"], capture_output=True, text=True,
                           env={"PATH": path, "LC_ALL": "C"}, stdin=subprocess.DEVNULL,
                           timeout=INERT_CONFIG_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError) as e:
        return None, f"git did not run: {e}"
    text = p.stdout.strip()
    m = re.match(r"git version (\d+)\.(\d+)", text)
    return ((int(m[1]), int(m[2])) if m else None), text


@functools.lru_cache(maxsize=8)
def _git_version_ok(path: str, git: str = "git") -> bool:
    """`git_version` is at least `GIT_ENV_CONFIG_MIN`; once per PATH and program"""
    v, _ = git_version(path, git)
    return v is not None and v >= GIT_ENV_CONFIG_MIN


def _fixed_args() -> list[str]:
    """The fixed overrides as `-c` arguments: constants, so nothing splits them"""
    return [x for k, v in _INERT_CONFIG for x in ("-c", f"{k}={v}")]


def run_inert_git(root: str, env: Mapping[str, str], args: Sequence[str], *,
                  timeout: float | None = None, git: str = "git"
                  ) -> subprocess.CompletedProcess[bytes]:
    """`git --no-optional-locks -C <root> <args>` on a session's tree, as the user and
    outside any sandbox, running no program the repository configures (the hook's `git
    status`, the supervisor's overlap read):
    - the fixed overrides (`_INERT_CONFIG`: no fsmonitor, hooks, user attributes file or
      submodule read) as `-c` arguments;
    - every filter driver the configuration defines, includes too, blanked (`clean`,
      `smudge`, `process` empty, `required` false), whatever `.gitattributes` or
      `info/attributes` name. The names come from `git config`, which runs no program; their
      overrides go through `GIT_CONFIG_KEY_n` (key and value apart), so a git older than
      2.31, which ignores them, runs nothing (`git_too_old`);
    - read back with every override applied: each fixed key must resolve to its value and
      every driver to blank, else no git runs (`git_config_unsafe`);
    - the driver names read again after the run, whatever its end: a difference is
      `git_config_changed` (a program the repository names may have run); a git that did not
      finish (time limit, an error starting it) is `git_read_incomplete`, its process group
      killed.
    Every program git could run here is named by a file no session writes (the guard's
    rules, and for Codex its OS profile): this is the second line. `git` is the program run
    for every step (the hook passes one no session could have planted). Raises `UnsafeGit`"""
    env = _scrubbed(env)  # every read below, the first included, sees this one
    if not _git_version_ok(env.get("PATH") or os.defpath, git):
        raise UnsafeGit("git_too_old", "git reads no GIT_CONFIG_COUNT overrides (before 2.31)")
    names = _filter_names(root, env, git)
    if names is None:
        raise UnsafeGit("git_config_unsafe", "the configuration's filter drivers could not "
                        "be read")
    inert = _inert_env(env, names)
    fixed = _fixed_args()
    entries = _config_entries(root, inert, fixed, _CHECKED, git)
    if entries is None:
        raise UnsafeGit("git_config_unsafe", "the overridden configuration could not be read")
    last = dict(entries)  # git lists in order: the last value of a key is the one it uses
    for k, v in _INERT_CONFIG:
        if last.get(k.lower()) != v:
            raise UnsafeGit("git_config_unsafe", f"{k} does not resolve to {v!r}")
    live = sorted(k for k, v in last.items() if k.startswith("filter.")
                  and k.rsplit(".", 1)[-1] in ("clean", "smudge", "process") and v != "")
    if live:
        raise UnsafeGit("git_config_unsafe", f"a filter driver stays live: {live[0]!r}")
    allowed = sorted(k for k, v in last.items() if k.startswith("protocol.")
                     and k.count(".") >= 2 and k.endswith(".allow") and v != "never")
    if allowed:
        raise UnsafeGit("git_config_unsafe", f"a protocol stays allowed: {allowed[0]!r}")
    if inert.get("GIT_NO_LAZY_FETCH") != "1":
        raise UnsafeGit("git_config_unsafe", "GIT_NO_LAZY_FETCH is not set")
    incomplete = None
    proc = None
    try:
        p = subprocess.Popen([git, *fixed, "--no-optional-locks", "-C", root, *args],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=inert,
                             stdin=subprocess.DEVNULL, start_new_session=True)
        try:
            out, err = p.communicate(timeout=timeout)
            proc = subprocess.CompletedProcess(p.args, p.returncode, out, err)
        except subprocess.TimeoutExpired:
            incomplete = f"git {args[0] if args else ''} ran past {timeout} s"
        finally:
            if proc is None:
                with contextlib.suppress(OSError):
                    os.killpg(p.pid, signal.SIGKILL)
                with contextlib.suppress(subprocess.SubprocessError):
                    p.communicate(timeout=INERT_CONFIG_TIMEOUT_S)
    except OSError as e:
        incomplete = f"git did not start: {e}"
    finally:
        if _filter_names(root, env, git) != names:
            raise UnsafeGit("git_config_changed", "a filter driver changed while git ran: "
                            "a program the repository names may have run")
    if proc is None:
        raise UnsafeGit("git_read_incomplete", incomplete or "git did not finish")
    return proc


#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
