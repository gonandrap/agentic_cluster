"""Harness bundles (design 3.6): manifest validation, the role overlay, and composing one
per-session settings file plus the launch flags for a role (3.4).

A bundle is a directory `{manifest.json, agents/<role>.md}`; installed bundles live in
`$CLUSTER_HOME/bundles/<name>/<version>/`, and the default one ships in this package
(`cluster/bundles/default/`). Everything here is pure except `load`, `add` and
`install_agents`, which read or write the files they name.
"""

import copy
import json
import os
import re
import shutil
import tempfile
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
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
#: Optional manifest keys
OPTIONAL_KEYS = ("vendors",)
#: `vendors.<name>`: the vendors another CLI's options apply to, and what each may set
VENDOR_NAMES = ("codex", "agy")
VENDOR_ROLE_KEYS = ("agent", "model", "effort")
VENDOR_OPTIONS: dict[str, dict[str, Any]] = {
    "codex": {"sandbox": ("read-only", "workspace-write"), "tool_mode": ("direct", "code"),
              "turn_idle_timeout_min": int},
    "agy": {"tool_permission": None, "turn_idle_timeout_min": int}}
#: Efforts per vendor, for `vendors.<name>.roles.<role>.effort` (`vendors` itself imports
#: this module; the adapters' sets are the same, checked in their tests)
VENDOR_EFFORTS = {"codex": ("minimal", "low", "medium", "high", "xhigh"),
                  "agy": ("low", "medium", "high", "xhigh", "max")}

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
    """`base` without the SCRUB_ENV names"""
    exact = {n for n in SCRUB_ENV if not n.endswith("*")}
    prefixes = tuple(n[:-1] for n in SCRUB_ENV if n.endswith("*"))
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
    for key in sorted(keys - set(ROLE_KEYS)):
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


def resolve_roles(roles: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """Each role's own entry; `{"inherit": "worker", ...}` is the worker's, with its own keys
    on top"""
    out: dict[str, dict[str, Any]] = {}
    for role in ROLES:
        spec = dict(roles[role])
        if "inherit" in spec:
            base = dict(roles[spec.pop("inherit")])
            spec = {**base, **spec}
        out[role] = spec
    return out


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
    for key in sorted(set(manifest) - set(MANIFEST_KEYS) - set(OPTIONAL_KEYS)):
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
    if "vendors" in m:
        _check_vendors(m["vendors"], agents, errors)
    return errors


def _check_vendors(table: Any, agents: Mapping[str, str | None] | None,
                   errors: list[str]) -> None:
    """`vendors.<name>.{roles.<role>.{agent, model, effort}, <option>}` (docs/vendors.md 3.4)"""
    if not isinstance(table, dict):
        errors.append("vendors: must be an object")
        return
    for name in sorted(table):
        where = f"vendors.{name}"
        entry = table[name]
        if name not in VENDOR_NAMES:
            errors.append(f"{where}: unknown vendor (one of {', '.join(VENDOR_NAMES)})")
            continue
        if not isinstance(entry, dict):
            errors.append(f"{where}: must be an object")
            continue
        options = VENDOR_OPTIONS[name]
        for key in sorted(set(entry) - {"roles"} - set(options)):
            errors.append(f"{where}.{key}: unknown key")
        for key, allowed in options.items():
            if key not in entry:
                continue
            value = entry[key]
            if allowed is int:
                if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                    errors.append(f"{where}.{key}: must be a positive whole number")
            elif allowed is None and not (isinstance(value, str) and value.strip()):
                errors.append(f"{where}.{key}: must be a non-empty string")
            elif allowed is not None and value not in allowed:
                errors.append(f"{where}.{key}: must be one of {', '.join(allowed)}")
        roles = entry.get("roles", {})
        if not isinstance(roles, dict):
            errors.append(f"{where}.roles: must be an object")
            continue
        for role in sorted(roles):
            spec = roles[role]
            rw = f"{where}.roles.{role}"
            if role not in ROLES:
                errors.append(f"{rw}: unknown role")
                continue
            if not isinstance(spec, dict):
                errors.append(f"{rw}: must be an object")
                continue
            for key in sorted(set(spec) - set(VENDOR_ROLE_KEYS)):
                errors.append(f"{rw}.{key}: unknown key")
            if "model" in spec and not (isinstance(spec["model"], str) and spec["model"].strip()):
                errors.append(f"{rw}.model: must be a non-empty string")
            if "effort" in spec and spec["effort"] not in VENDOR_EFFORTS[name]:
                errors.append(f"{rw}.effort: must be one of {', '.join(VENDOR_EFFORTS[name])}")
            if "agent" in spec:
                agent = spec["agent"]
                parts = PurePosixPath(agent).parts if isinstance(agent, str) else ()
                if (not parts or PurePosixPath(agent).is_absolute() or ".." in parts
                        or parts[0] != "agents" or not agent.endswith(".md")):
                    errors.append(f"{rw}.agent: must be a path agents/<file>.md inside the"
                                  " bundle")
                elif agents is not None:
                    _check_agent(role, agent, agents.get(agent), errors)


def vendor_role(bundle: "Bundle", vendor: str, role: str) -> dict[str, Any]:
    """`vendors.<vendor>.roles.<role>`; the integrator's is the worker's model and effort
    under its own keys (as its top-level `inherit`)"""
    roles = vendor_options(bundle, vendor).get("roles") or {}
    spec = dict(roles.get(role) or {})
    if role == "integrator":
        worker = roles.get("worker") or {}
        spec = {**{k: v for k, v in worker.items() if k != "agent"}, **spec}
    return spec


def vendor_options(bundle: "Bundle", vendor: str) -> dict[str, Any]:
    """`vendors.<vendor>` of the bundle's manifest (empty: none)"""
    return dict((bundle.manifest.get("vendors") or {}).get(vendor) or {})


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
    #: `vendors.<name>.roles.<role>.agent` definitions, by vendor then role
    vendor_agents: dict[str, dict[str, Agent]] = field(default_factory=dict)

    @property
    def ref(self) -> str:
        return f"{self.manifest['name']}@{self.manifest['version']}"

    def agent_for(self, vendor: str, role: str) -> Agent:
        """The role definition a session of `vendor` runs as: its variant, else the role's"""
        return self.vendor_agents.get(vendor, {}).get(role) or self.agents[role]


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
    paths = [spec.get("agent") if isinstance(spec, dict) else None for spec in roles.values()]
    paths += _vendor_agent_paths(manifest)
    for path in paths:
        if isinstance(path, str) and path not in texts:
            try:
                texts[path] = (root / path).read_text()
            except OSError:
                texts[path] = None
    return texts


def _vendor_agent_paths(manifest: Any) -> list[str]:
    table = manifest.get("vendors") if isinstance(manifest, dict) else None
    out: list[str] = []
    if not isinstance(table, dict):
        return out
    for entry in table.values():
        roles = entry.get("roles") if isinstance(entry, dict) else None
        for spec in (roles or {}).values() if isinstance(roles, dict) else ():
            agent = spec.get("agent") if isinstance(spec, dict) else None
            if isinstance(agent, str) and agent:
                out.append(agent)
    return out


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
    vendor_agents: dict[str, dict[str, Agent]] = {}
    for vendor, entry in (manifest.get("vendors") or {}).items():
        for role, spec in (entry.get("roles") or {}).items():
            if spec.get("agent"):
                meta, body = parse_agent(texts[spec["agent"]] or "")
                meta = {**meta, "name": f"cluster-{role}"}
                vendor_agents.setdefault(vendor, {})[role] = Agent(
                    meta["name"], meta["description"], body, meta)
    return Bundle(root, manifest, roles, agents, vendor_agents)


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
    files = ["manifest.json", *sorted({spec["agent"] for spec in bundle.roles.values()}
                                      | set(_vendor_agent_paths(bundle.manifest)))]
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
    #: For a hosted vendor (its host directory, its trust entry); Claude's compose ignores them
    cluster_id: str | None = None
    cwd: str | None = None
    name: str | None = None
    #: The user's own home of the session's CLI, resolved (`Vendor.user_dir`): guarded
    vendor_home: str | None = None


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


def hook_entries(cluster_bin: str = "cluster", cluster_home: str | None = None,
                 session_id: str | None = None, *, role: str | None = None,
                 branch: str | None = None, user_home: str | None = None,
                 config_dir: str | None = None) -> dict[str, list[dict[str, Any]]]:
    """The settings file's only hooks: `cluster hook --home <home> --session <id> --role <r>
    --branch <b> --user-home <dir> --config-dir <dir>` on each event, so neither the hook's
    identity nor the paths it guards depend on the process environment (3.6): a `--bg`
    session's hooks run in the daemon's. PreToolUse has no matcher, so it sees every tool, Bash,
    file writes and `mcp__*` included (3.7)"""
    command = f"{_quote(cluster_bin)} hook"
    for flag, value in (("home", cluster_home), ("session", session_id), ("role", role),
                        ("branch", branch), ("user-home", user_home),
                        ("config-dir", config_dir)):
        if value is not None:
            command += f" --{flag} {_quote(value)}"
    return {event: [{"hooks": [{"type": "command",
                                "command": fail_closed(command) if event == "PreToolUse"
                                else command}]}]
            for event in HOOK_EVENTS}


#: What the PreToolUse command appends: the hook's own 0 (allow) and 2 (refuse) pass through
#: with its stdout untouched; any other exit, 126/127 above all (the `cluster` binary removed
#: or not executable mid-life, which Claude Code would treat as a non-blocking error and run
#: the tool unguarded), becomes 2 with one line on stderr. PostToolUse/Stop stay fail-open
FAIL_CLOSED = ('; c=$?; [ "$c" -eq 0 ] || [ "$c" -eq 2 ] || { echo "cluster hook could not'
               ' run (exit $c): tool call refused" >&2; exit 2; }; exit "$c"')


def fail_closed(command: str) -> str:
    """The PreToolUse form of a hook command: fails closed when the command cannot run"""
    return command + FAIL_CLOSED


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
                              config_dir=f"{ctx.home.rstrip('/')}/.claude"),
    }
    settings = deep_merge(deep_merge(m["settings"], spec["settings"]), cluster_part)
    # Replaced, not merged: nothing below the cluster may add to these
    for key in ("hooks", "enabledPlugins", "autoMode", "claudeMdExcludes"):
        settings[key] = copy.deepcopy(cluster_part[key])
    flags = [
        "--agents", agents_json(bundle, [role]),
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
