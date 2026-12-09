"""OpenAI Codex CLI (`codex`) behind the session host (docs/vendors.md 3.4, decisions D12, D43)

Built from the documentation and source of rust-v0.174.0 and checked against codex-cli 0.174.0
(docs/vendors.md 5): every fact about Codex this adapter relies on is in the ASSUMPTIONS block
below (constants and the small functions right after it), so a smoke run
(`scripts/probes/vendor_smoke.py codex`) can correct them in one place. Everything else is the
cluster's own: one `CODEX_HOME` per session under its host directory (`config.toml`,
`hooks.json`, `auth.json`), the hook translation to the canonical payload, and the usage
mapping.
"""

import json
import os
import re
import shlex
import signal
import stat
import time
import tomllib
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from .. import harness, layout
from . import CWD_IS_THE_COMMANDS, REFUSAL_TOOL, HookContext, HookReply, hosted

# ---------------------------------------------------------------- ASSUMPTIONS (rust-v0.174.0)
# `scripts/probes/vendor_smoke.py codex` checks each on a real CLI.

#: `codex --version` prints `codex-cli X.Y.Z`
VERSION_PREFIX = "codex-cli "
#: Reasoning efforts `model_reasoning_effort` takes
EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
#: `codex exec` options. Every flag goes BEFORE `resume` (valid whether or not the CLI takes
#: them as global flags), then the `-c` overrides; the prompt is `-` (stdin). The model is set
#: in `config.toml`, never by `-m` (a role default of Claude's never leaks)
EXEC_HEAD = ("exec",)
#: (probed) without `--dangerously-bypass-hook-trust` no hook runs at all and nothing is said;
#: `--strict-config` turns an unknown key from a warning item into an error (every key the
#: cluster writes is accepted under it)
EXEC_FLAGS = ("--skip-git-repo-check", "--json", "--dangerously-bypass-hook-trust",
              "--strict-config")
RESUME = "resume"
#: A thread id as `thread.started` gives it (it goes on the argv: never an option)
THREAD_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
#: The sandbox a session runs in unless the bundle says otherwise (`vendors.codex.sandbox`)
DEFAULT_SANDBOX = "workspace-write"
SANDBOXES = ("read-only", "workspace-write")
#: `[features]` switches: hooks on; what could act outside the hook off
FEATURES = {"hooks": True, "memories": False, "apps": False, "plugins": False}
#: Names kept out of every shell the session runs (`[shell_environment_policy] exclude`): its
#: own home (config, hooks, the login link) and an API key
SHELL_ENV_EXCLUDE = ("CODEX_HOME", "CODEX_API_KEY")
#: (probed) SIGTERM ends `codex exec` at once and leaves the running tool command orphaned in
#: its own group, the turn's usage lost; SIGINT makes it kill the tool command and exit 1,
#: the usage counted in the thread's total. Both threads resume
STOP_SIGNAL = signal.SIGINT
#: The argv marker `ps` shows for a session's turn (`Codex.child_markers`, `host.kill_child`):
#: `-c shell_environment_policy.set.<MARKER_ENV>="<host directory>"`, accepted under
#: `--strict-config` (a `set` table takes any name; the shell sees the host directory's path,
#: which the guards refuse to read)
MARKER_ENV = "CLUSTER_HOST_DIR"
#: The project's own `.codex/` is not loaded: Codex layers a project's `config.toml` above
#: `$CODEX_HOME/config.toml` only for a trusted project (we pass `--skip-git-repo-check`)
PROJECT_TRUST = "untrusted"
#: (probed) An untrusted project's AGENTS.md is NOT loaded either: the cluster appends the
#: tree's AGENTS.md chain (the repository root down to the cwd; `AGENTS.override.md` never)
#: to `developer_instructions`, at most `AGENTS_MAX_BYTES` in all, re-read before every turn
AGENTS_FILE = "AGENTS.md"
AGENTS_MAX_BYTES = 32 * 1024
AGENTS_HEADER = "# Project instructions (AGENTS.md)"
#: The project files Codex would load from a trusted tree (config, hooks, exec-policy rules):
#: a tree tracking any is refused at setup as well (`Vendor.tracked_refused`)
TRACKED_REFUSED = (".codex/config.toml", ".codex/hooks.json", ".codex/rules")
#: Hook events the cluster registers (turn ends come from the host, not a Stop hook)
HOOK_EVENTS = ("PreToolUse", "PostToolUse")
#: `hooks.json`'s match-everything matcher. A GATE: if Codex does not match every tool with
#: it, no hook runs at all (the smoke probe checks it first)
HOOK_MATCHER = "*"
#: Seconds Codex gives a hook command; past it the tool call RUNS (decision D10): generous
HOOK_TIMEOUT_S = 600
#: Shell tools, and per tool the input keys that may carry its command: the FIRST is the one
#: Codex runs (`exec_command`/`unified_exec`: `ExecCommandArgs.cmd`, no
#: `deny_unknown_fields`; the others: `command`). Several present and different refuse
SHELL_TOOLS: dict[str, tuple[str, ...]] = {
    "Bash": ("command", "cmd"), "shell": ("command", "cmd"), "local_shell": ("command", "cmd"),
    "container.exec": ("command", "cmd"), "exec_command": ("cmd", "command"),
    "unified_exec": ("cmd", "command")}
#: The other keys a shell call may carry. A string or a list under a key not named here
#: refuses the call (a field the CLI might run or pass on, which the guard would not read)
SHELL_HARMLESS_KEYS = frozenset({"workdir", "timeout", "timeout_ms", "yield_time_ms",
                                 "max_output_tokens", "login", "tty", "justification",
                                 "with_escalated_permissions"})
#: `exec_command`'s `shell` (the program the command runs under): only a system shell by its
#: absolute path, or a bare name of one (never a path the session could have written)
SHELL_KEY = "shell"
SHELL_PATHS = frozenset({"/bin/sh", "/bin/bash", "/usr/bin/bash", "/bin/zsh", "/usr/bin/zsh",
                         "/bin/dash"})
SHELL_NAMES = frozenset({"sh", "bash", "zsh", "dash"})
#: An argv command `[<shell>, "-c" | "-lc", <script>]` is its script
SHELLS = ("sh", "bash", "zsh", "dash")
#: The names Codex takes as `apply_patch` in a shell call (codex-rs `invocation.rs`, which
#: also applies `cd <dir> && apply_patch <<EOF` in <dir>: refused here, see `_shell`)
APPLY_PATCH_NAMES = ("apply_patch", "applypatch")
#: Tools whose input may hold an `apply_patch` text, in any string field
PATCH_TOOLS = ("apply_patch", "Edit", "Write")
#: Codex's patch parser trims each line before matching a marker (`streaming_parser.rs`):
#: markers here are matched trimmed and in any case; a `***` line that is no marker refuses
PATCH_BEGIN = re.compile(r"\*\*\*\s*begin\s+patch", re.IGNORECASE)
PATCH_HEADER = re.compile(r"\*\*\*\s*(add file|update file|delete file|move to)\s*:\s*(.*?)\s*",
                          re.IGNORECASE)
PATCH_MARKERS = re.compile(r"\*\*\*\s*(begin patch|end patch|end of file)\s*", re.IGNORECASE)
#: Codex splits a patch as Rust's `str::lines` (on `\n`, one trailing `\r` dropped) and trims as
#: `str::trim` (Unicode White_Space). Any other line or paragraph break refuses the patch, so
#: no line is seen one way by Codex and another way here
PATCH_ODD_BREAK = re.compile("[\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029]|\r(?!\n|\\Z)")
RUST_WHITESPACE = ("\t\n\x0b\x0c\r \x85\xa0\u1680\u2000\u2001\u2002\u2003\u2004"
                   "\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000")
#: A header holding a control character (NUL included; a tab is whitespace) refuses
PATCH_PATH_CONTROL = re.compile("[\x00-\x08\x0a-\x1f\x7f-\x9f]")
#: Hook-time budget: a patch naming more paths than this is refused (each path is one guard
#: decision; a hook that runs past Codex's timeout lets the call run, D10)
MAX_PATCH_PATHS = 5000
#: Tools that neither write nor run anything (decision D11's allowlist)
HARMLESS_TOOLS = ("update_plan", "todo_write", "TodoWrite", "todo_list",
                  # (probed) the goal and clock tools: they neither write nor run anything
                  "get_goal", "create_goal", "update_goal", "clockcurr_time", "clock.sleep",
                  "clocksleep")
#: Tools refused by name whatever their input: `write_stdin` feeds a running process input no
#: hook sees (probed: it fires no hook today; refused should it ever reach one), and
#: `request_user_input*` waits for a person nobody is there to be
REFUSED_TOOLS = ("write_stdin", "request_user_input", "request_user_input_async")
#: (probed) A shell call's PreToolUse `cwd` is the directory the command runs in (its
#: `workdir` resolved), not the session's: the canonical payload is marked so the guard
#: refuses a command run outside the session's own tree (`hook.CWD_IS_THE_COMMANDS`)
COMMAND_CWD = True
#: Tools that read one file: checked as the canonical Read of that path
READ_TOOLS = {"view_image": "path"}
#: (probed, R5) The tool mode. `code`: the models' own `code_mode_only`; the model calls one
#: JS tool `exec` whose nested `tools.exec_command` fires PreToolUse as `Bash {command}`, but
#: whose `tools.write_stdin` fires no hook and feeds a `tty` process text no hook sees; the
#: rollout holds only the JS source. `direct`: the catalog's `tool_mode: "direct"`; one
#: top-level call per tool (`exec_command`, `write_stdin`, `apply_patch`, `view_image`, the
#: goal and clock tools, `request_user_input*`), the same hook payloads, and the pending call
#: in the rollout before PreToolUse runs (`ROLLOUT_*`), which the hook cross-checks (D70)
TOOL_MODES = ("direct", "code")
DEFAULT_TOOL_MODE = "direct"
DIRECT = "direct"
#: (probed) The catalog Codex fetched, in the user's Codex home: `{"models": [{"slug",
#: "tool_mode", ...}, ...], "fetched_at", "etag", "client_version", "identity"}`. A copy with
#: every model's `tool_mode` set to `direct` is named by `model_catalog_json` (accepted
#: under `--strict-config`; the top-level keys besides `models` are ignored). The CLI exits 1
#: on a missing file ("No such file or directory"), bad JSON ("failed to parse
#: model_catalog_json path") or no model ("must contain at least one model")
MODELS_CACHE = "models_cache.json"
CATALOG_KEY = "model_catalog_json"
CATALOG_FILE = "model_catalog.json"
CATALOG_TEXT = re.compile(r"model_catalog_json", re.IGNORECASE)
CATALOG_HOW = "run `codex` once so it writes its model catalog"
#: (probed) At PreToolUse time in direct mode the rollout (`transcript_path`,
#: `$CODEX_HOME/sessions/YYYY/MM/DD/rollout-*.jsonl`) already holds the pending call as one
#: line: `{"timestamp", "ordinal", "type": "response_item", "payload": {"type":
#: "function_call", "status", "id", "name": "exec_command", "arguments": "<JSON text>",
#: "call_id": <the payload's tool_use_id>, ...}, "metadata"}`; the last line or close to it
#: (a `token_usage_record` may follow)
ROLLOUT_DIR = "sessions"
ROLLOUT_ITEM = "response_item"
ROLLOUT_CALL = "function_call"
EXEC_CALLS = ("exec_command",)
#: (probed schema, `additionalProperties: false`) `exec_command`'s arguments; any other key
#: refuses the call
EXEC_ARG_KEYS = frozenset({"cmd", "workdir", "yield_time_ms", "max_output_tokens",
                           "sandbox_permissions", "justification", "prefix_rule", "shell",
                           "login", "tty"})
#: `sandbox_permissions`: `use_default` (the default) or `require_escalated` (unsandboxed):
#: only the default is taken
SANDBOX_PERMISSIONS = ("use_default",)
#: (probed) Without `tty`, a started process has its stdin closed: `write_stdin` can feed
#: only a `tty: true` process, and such a call is refused in direct mode
TTY_KEY = "tty"
#: Usage-limit, login and missing-CLI texts (`codex exec` stderr or a `turn.failed` message)
LIMIT_TEXT = re.compile(r"hit your usage limit|quota exceeded", re.IGNORECASE)
AUTH_TEXT = re.compile(r"not logged in|codex login|\b401\b|unauthori[sz]ed|invalid api key"
                       r"|token (?:has )?expired|refresh token", re.IGNORECASE)
#: A request the API refused as invalid (an effort or model it does not take: HTTP 400 as
#: `turn.failed`, rc 1): the order's configuration, not the login or the usage
CONFIG_TEXT = re.compile(r"invalid value\b.*supported values|invalid_request_error",
                         re.IGNORECASE | re.DOTALL)
TRY_AGAIN = re.compile(
    r"try again at\s+(?:(?P<mon>[A-Za-z]{3,9})\.?\s+(?P<day>\d{1,2})(?:st|nd|rd|th)?,?\s+"
    r"(?P<year>\d{4}),?\s+)?(?P<h>\d{1,2}):(?P<mi>\d{2})\s*(?P<ap>[AaPp][Mm])?", re.IGNORECASE)
MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")


def worktree_gitdir(clone: Path, tree: Path) -> Path:
    """A task worktree's own gitdir, `<clone>/.git/worktrees/<name>`, from the cluster's
    layout, never from git run in a tree the session controls: the worktree's `.git` must be a
    plain file naming a directory directly under the clone's `.git/worktrees/` (real paths),
    and that directory's `gitdir` must point back at the worktree (git's own pair). Anything
    else is `WorktreeInvalid`: a rewritten `.git` or `gitdir` would otherwise name any
    directory as a writable root (F28)"""
    from .. import sessions
    dot = tree / ".git"
    try:
        if not stat.S_ISREG(os.lstat(dot).st_mode):
            raise sessions.WorktreeInvalid(f"{dot} is not a plain file")
        text = dot.read_text(errors="replace").strip()
    except OSError as e:
        raise sessions.WorktreeInvalid(f"{dot}: {e.strerror or e}") from None
    if not text.startswith("gitdir:"):
        raise sessions.WorktreeInvalid(f"{dot} names no gitdir")
    gitdir = Path(os.path.realpath(os.path.join(tree, text[len("gitdir:"):].strip())))
    worktrees = Path(os.path.realpath(clone)) / ".git" / "worktrees"
    if gitdir.parent != worktrees or not gitdir.is_dir():
        raise sessions.WorktreeInvalid(f"{dot} points at {gitdir}, not under {worktrees}")
    try:
        back = (gitdir / "gitdir").read_text(errors="replace").strip()
    except OSError as e:
        raise sessions.WorktreeInvalid(f"{gitdir}/gitdir: {e.strerror or e}") from None
    if os.path.realpath(back) != os.path.realpath(dot):
        raise sessions.WorktreeInvalid(f"{gitdir} belongs to {back}, not {dot}")
    return gitdir


def git_roots(ctx: harness.SessionContext) -> list[str]:
    """(probed, R10/F29) The writable roots git needs beyond the cluster home: in
    `workspace-write` a worktree's gitdir lies outside its tree and a root's own top-level
    `.git` is read-only. The paths come from the cluster's layout and are checked by real path
    (`worktree_gitdir`), never taken from `git rev-parse` in the session's tree (F28). A task
    worktree gets its own gitdir only; the clone gets nothing: its sessions (lead, reviewer)
    only read git, which works with `.git` read-only. None when the tree is neither, or does
    not exist yet"""
    if not ctx.cwd or not ctx.cluster_id:
        return []
    home = Path(ctx.cluster_home)
    clone = layout.clone_dir(ctx.cluster_id, home)
    tree = Path(os.path.realpath(ctx.cwd))
    if not tree.is_dir():
        return []
    real_clone = Path(os.path.realpath(clone))
    if tree == real_clone:
        return []
    if tree.parent == Path(os.path.realpath(layout.worktrees_dir(ctx.cluster_id, home))):
        return [str(worktree_gitdir(real_clone, tree))]
    return []


def config_overrides(cluster_home: str, sandbox: str, host_dir: str | None = None,
                     roots: Iterable[str] = (), catalog: str | None = None) -> list[str]:
    """The security-critical settings again as `-c key=value` (TOML values): they outrank every
    config file, so a `config.toml` edited mid-session cannot switch them off. `catalog`: the
    direct-mode model catalog's path. `host_dir`, the session's host directory, goes last as
    the argv marker that names this session's turn process (`MARKER_ENV`, `child_markers`)"""
    values: dict[str, Any] = {
        "features.hooks": True, "sandbox_mode": sandbox, "approval_policy": "never",
        "sandbox_workspace_write.network_access": True,
        "sandbox_workspace_write.writable_roots": [*roots, cluster_home],
        "web_search": "disabled", "agents.enabled": False,
        "shell_environment_policy.exclude": list(SHELL_ENV_EXCLUDE)}
    if catalog:
        values[CATALOG_KEY] = catalog
    if host_dir:
        values[f"shell_environment_policy.set.{MARKER_ENV}"] = host_dir
    return [f"{k}={toml_value(v)}" for k, v in values.items()]


def turn_argv(cli: str, cwd: str, vendor_session_id: str | None,
              overrides: Iterable[str] = ()) -> list[str]:
    """`codex exec -C <cwd> --skip-git-repo-check --json --dangerously-bypass-hook-trust
    [-c k=v ...] -`; a resume puts `resume <thread id>` right before the `-`"""
    argv = [cli, *EXEC_HEAD, "-C", cwd, *EXEC_FLAGS]
    for o in overrides:
        argv += ["-c", o]
    if vendor_session_id:
        if not THREAD_ID.fullmatch(vendor_session_id):
            raise ValueError(f"not a codex thread id: {vendor_session_id[:80]!r}")
        argv += [RESUME, vendor_session_id]
    return [*argv, "-"]


#: `turn.completed.usage` fields (probed, 0.174.0): totals for the whole THREAD, across
#: resumes; `cached_input_tokens` is inside `input_tokens`, `reasoning_output_tokens` inside
#: `output_tokens`
USAGE_FIELDS = ("input_tokens", "cached_input_tokens", "cache_write_input_tokens",
                "output_tokens", "reasoning_output_tokens")


def usage_totals(usage: Any) -> dict[str, int] | None:
    """The thread's running totals `turn.completed.usage` carries (absent or bad: 0)"""
    if not isinstance(usage, dict):
        return None

    def n(key: str) -> int:
        v = usage.get(key)
        return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else 0

    return {k: n(k) for k in USAGE_FIELDS}


def turn_delta(total: Mapping[str, int], previous: Mapping[str, int] | None
               ) -> dict[str, int]:
    """This turn's share of the thread's totals: `total` less the previous turn's (first turn,
    or totals that went down, as from another thread: the total itself)"""
    if not previous or any(total.get(k, 0) < previous.get(k, 0) for k in USAGE_FIELDS):
        return dict(total)
    return {k: total.get(k, 0) - previous.get(k, 0) for k in USAGE_FIELDS}


def canonical_usage(usage: Any) -> dict[str, int] | None:
    """One turn's usage (a `turn_delta`) as the transcript's canonical usage: the ONE place
    this mapping lives. `input_tokens` = input - cached_input; `cache_read_input_tokens` =
    cached_input; `cache_creation_input_tokens` = cache_write_input; `output_tokens` = output
    (reasoning is already inside it)"""
    totals = usage_totals(usage)
    if totals is None:
        return None
    return {"input_tokens": max(totals["input_tokens"] - totals["cached_input_tokens"], 0),
            "cache_read_input_tokens": totals["cached_input_tokens"],
            "cache_creation_input_tokens": totals["cache_write_input_tokens"],
            "output_tokens": totals["output_tokens"]}


def parse_event(obj: Mapping[str, Any]) -> list[hosted.Event]:
    """`codex exec --json`: `thread.started {thread_id}`, `turn.completed {usage}`,
    `turn.failed {error: {message}}`, `error {message}`, `item.completed {item}` (an
    `agent_message` item carries the model's text)"""
    kind = obj.get("type")
    if kind == "thread.started":
        return [hosted.Event("session", obj.get("thread_id"))]
    if kind == "turn.completed":
        return [hosted.Event("usage_total", usage_totals(obj.get("usage"))),
                hosted.Event("end")]
    if kind == "turn.failed":
        error = obj.get("error")
        message = error.get("message") if isinstance(error, dict) else None
        return [hosted.Event("failure", str(message or "turn failed"))]
    if kind == "error":
        # may be transient (a retried stream); it decides nothing if the turn completes
        return [hosted.Event("error", str(obj.get("message") or ""))]
    if kind == "item.completed":
        item = obj.get("item")
        if isinstance(item, dict) and item.get("type") == "agent_message":
            return [hosted.Event("text", str(item.get("text") or ""))]
    return []


def reset_at(text: str, now: float) -> float | None:
    """The reset a usage-limit text names ("Try again at 3:05 PM." or "Try again at Dec 8th,
    2026 3:05 PM.", local time), or a `|<unix seconds>` suffix; None for "Try again later." """
    m = re.search(r"\|(\d{10})\b", text or "")
    if m:
        return float(m.group(1))
    m = TRY_AGAIN.search(text or "")
    if not m:
        return None
    hour, minute = int(m.group("h")), int(m.group("mi"))
    half = (m.group("ap") or "").lower()
    if half:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if half == "pm" else 0)
    if hour > 23 or minute > 59:
        return None
    base = datetime.fromtimestamp(now)
    try:
        if m.group("mon"):
            month = MONTHS.index(m.group("mon")[:3].lower()) + 1
            at = datetime(int(m.group("year")), month, int(m.group("day")), hour, minute)
            return at.timestamp()
        at = base.replace(hour=hour, minute=minute, second=0, microsecond=0)
    except ValueError:
        return None
    if at.timestamp() <= now:
        at += timedelta(days=1)
    return at.timestamp()

# ------------------------------------------------------------------------ END OF ASSUMPTIONS


def toml_string(value: str) -> str:
    """A TOML basic string: backslash, quote and every control character escaped"""
    out = ['"']
    for ch in value:
        code = ord(ch)
        if ch == "\\":
            out.append("\\\\")
        elif ch == '"':
            out.append('\\"')
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\t":
            out.append("\\t")
        elif ch == "\r":
            out.append("\\r")
        elif code < 0x20 or code == 0x7F:
            out.append(f"\\u{code:04X}")
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        return toml_string(value)
    if isinstance(value, list | tuple):
        return "[" + ", ".join(toml_value(v) for v in value) + "]"
    raise TypeError(f"no TOML for {type(value).__name__}")


def toml_doc(top: Mapping[str, Any], tables: Mapping[str, Mapping[str, Any]]) -> str:
    """Top-level keys, then each `[table]` (its name already quoted where needed)"""
    lines = [f"{toml_key(k)} = {toml_value(v)}" for k, v in top.items()]
    for name, body in tables.items():
        lines += ["", f"[{name}]", *(f"{toml_key(k)} = {toml_value(v)}" for k, v in body.items())]
    return "\n".join(lines) + "\n"


def toml_key(key: str) -> str:
    """A bare key when it can be one, else a quoted one"""
    return key if re.fullmatch(r"[A-Za-z0-9_-]+", key) else toml_string(key)


def _q(word: str) -> str:
    return word if re.fullmatch(r"[A-Za-z0-9_./-]+", word) else shlex.quote(word)


#: The hook command's own flags (`Vendor.hook_flags`): the tool mode, and in direct mode the
#: session's Codex home and tree, which the rollout cross-check needs (never the payload's)
MODE_FLAG, HOME_FLAG, CWD_FLAG = "--tool-mode", "--codex-home", "--codex-cwd"
#: The user's catalog is read at most this big
CATALOG_MAX_BYTES = 16 * 1024 * 1024


def hook_command(ctx: harness.SessionContext, event: str, codex_home: str | None = None
                 ) -> str:
    """`cluster hook --vendor codex` with the session's identity and the event; a PreToolUse
    one fails closed when it cannot run (`harness.fail_closed`). `codex_home`: the session's
    Codex home in direct tool mode: the PreToolUse command then names the mode, the home and
    the tree, for the rollout cross-check (`direct_refusal`)"""
    vendor_home = f" --vendor-home {_q(ctx.vendor_home)}" if ctx.vendor_home else ""
    direct = ""
    if codex_home and event == "PreToolUse":
        direct = f" {MODE_FLAG} {DIRECT} {HOME_FLAG} {_q(codex_home)}" + (
            f" {CWD_FLAG} {_q(ctx.cwd)}" if ctx.cwd else "")
    command = (f"{_q(ctx.cluster_bin)} hook --vendor codex --home {_q(ctx.cluster_home)}"
               f" --session {_q(ctx.session_id)} --role {_q(ctx.role)}"
               f" --branch {_q(ctx.branch)} --user-home {_q(ctx.home)}{vendor_home}{direct}"
               f" {event}")
    return harness.fail_closed(command) if event == "PreToolUse" else command


def hooks_json(ctx: harness.SessionContext, codex_home: str | None = None) -> str:
    return json.dumps({"hooks": {event: [{"matcher": HOOK_MATCHER, "hooks": [{
        "type": "command", "command": hook_command(ctx, event, codex_home),
        "timeout": HOOK_TIMEOUT_S}]}] for event in HOOK_EVENTS}}, indent=2,
        sort_keys=True) + "\n"


def model_catalog(user_home: str | None) -> str:
    """The catalog a direct-mode session runs on: the user's `models_cache.json` with every
    model's `tool_mode` set to `direct`, everything else kept. `CatalogMissing` when there is
    none to read, it is not JSON, or it names no model"""
    from .. import sessions

    if not user_home:
        raise sessions.CatalogMissing(f"no Codex home to read {MODELS_CACHE} from: "
                                      f"{CATALOG_HOW}")
    path = Path(user_home) / MODELS_CACHE
    try:
        if path.stat().st_size > CATALOG_MAX_BYTES:
            raise sessions.CatalogMissing(f"{path} is over {CATALOG_MAX_BYTES} bytes")
        data = json.loads(path.read_text())
    except OSError as e:
        raise sessions.CatalogMissing(f"{path}: {e.strerror or e}: {CATALOG_HOW}") from None
    except ValueError as e:
        raise sessions.CatalogMissing(f"{path} is not JSON ({e}): {CATALOG_HOW}") from None
    models = data.get("models") if isinstance(data, dict) else None
    if not isinstance(models, list) or not models or \
            not all(isinstance(m, dict) for m in models):
        raise sessions.CatalogMissing(f"{path} names no model: {CATALOG_HOW}")
    return json.dumps({**data, "models": [{**m, "tool_mode": DIRECT} for m in models]},
                      ensure_ascii=False) + "\n"


def _tree_root(cwd: Path) -> Path:
    """The repository root above `cwd` (a `.git` entry: a directory or a worktree's file),
    else `cwd` itself"""
    for d in (cwd, *cwd.parents):
        if os.path.lexists(d / ".git"):
            return d
    return cwd


def _read_agents(path: Path, root: str) -> bytes | None:
    """An AGENTS.md that is a regular file inside the tree (a link is never followed: it
    could name a secret outside the tree), else None"""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        if not (os.path.realpath(path.parent) + "/").startswith(root + "/"):
            return None
        return os.read(fd, AGENTS_MAX_BYTES + 1)
    finally:
        os.close(fd)


def agents_chain(cwd: str | None) -> str:
    """The tree's AGENTS.md files from its root down to `cwd`, each named, capped at
    `AGENTS_MAX_BYTES` in all ("" when there is none)"""
    if not cwd:
        return ""
    here = Path(cwd)
    root = _tree_root(here)
    real_root = os.path.realpath(root)
    dirs = [root, *(root / Path(*here.relative_to(root).parts[:i + 1])
                    for i in range(len(here.relative_to(root).parts)))]
    parts: list[str] = []
    left = AGENTS_MAX_BYTES
    for d in dirs:
        data = _read_agents(d / AGENTS_FILE, real_root)
        if not data:
            continue
        text = data[:left].decode("utf-8", "replace")
        cut = len(data) > left
        left -= min(len(data), left)
        name = os.path.relpath(d / AGENTS_FILE, root)
        parts.append(f"## {name}\n\n{text}" + ("\n\n[truncated]" if cut else ""))
        if left <= 0:
            break
    if not parts:
        return ""
    return f"{AGENTS_HEADER}\n\n" + "\n\n".join(parts)


def developer_instructions(prompt: str, cwd: str | None) -> str:
    """The role prompt, then the tree's AGENTS.md chain (clearly delimited) when it has one"""
    chain = agents_chain(cwd)
    return f"{prompt}\n\n---\n\n{chain}" if chain else prompt


def config_toml(ctx: harness.SessionContext, *, prompt: str, model: str | None,
                effort: str | None, sandbox: str, roots: Iterable[str] = (),
                catalog: str | None = None) -> str:
    top: dict[str, Any] = {}
    if model:
        top["model"] = model
    if effort:
        top["model_reasoning_effort"] = effort
    if catalog:
        top[CATALOG_KEY] = catalog
    top.update(approval_policy="never", sandbox_mode=sandbox,
               developer_instructions=developer_instructions(prompt, ctx.cwd),
               check_for_update_on_startup=False, web_search="disabled")
    identity = {"CLUSTER_HOME": ctx.cluster_home, "CLUSTER_SESSION": ctx.session_id,
                "CLUSTER_ROLE": ctx.role, "CLUSTER_BRANCH": ctx.branch}
    tables: dict[str, dict[str, Any]] = {
        "sandbox_workspace_write": {"network_access": True,
                                    "writable_roots": [*roots, ctx.cluster_home]},
        "history": {"persistence": "none"},
        "features": dict(FEATURES),
        "agents": {"enabled": False},
        "shell_environment_policy": {"exclude": list(SHELL_ENV_EXCLUDE)},
        "shell_environment_policy.set": identity,
    }
    if ctx.cwd:
        tables[f"projects.{toml_string(ctx.cwd)}"] = {"trust_level": PROJECT_TRUST}
    return toml_doc(top, tables)


class Codex(hosted.Hosted):
    name = "codex"
    cli = "codex"
    enabled = True
    efforts = EFFORTS
    background_wait = False
    #: PostToolUse `additionalContext` reaches the model (probed, 0.174.0; D65)
    mid_turn_mail = True
    child_programs = ("codex",)
    tracked_refused = TRACKED_REFUSED
    stop_signal = STOP_SIGNAL
    hook_flags = (MODE_FLAG, HOME_FLAG, CWD_FLAG)

    def check_model(self, model: str) -> bool:
        from .. import sessions

        return sessions.MODEL_NAME.fullmatch(model) is not None

    def guarded_paths(self, home: str) -> tuple[str, ...]:
        return (f"{home.rstrip('/')}/.codex",)

    def user_dir(self, env: Mapping[str, str], home: str) -> str | None:
        """`$CODEX_HOME`, else `~/.codex`, through its symlinks"""
        given = env.get("CODEX_HOME") or ""
        path = given if given.startswith("/") else f"{home.rstrip('/')}/.codex"
        return os.path.realpath(path)

    def role_defaults(self, bundle: harness.Bundle, role: str) -> tuple[str | None, str | None]:
        spec = harness.vendor_role(bundle, self.name, role)
        return spec.get("model"), spec.get("effort")

    def compose(self, bundle: harness.Bundle, role: str,
                ctx: harness.SessionContext) -> harness.Composed:
        if ctx.role != role:
            raise ValueError(f"context is for {ctx.role!r}, not {role!r}")
        if ctx.effort is not None and ctx.effort not in EFFORTS:
            raise ValueError(f"effort must be one of {', '.join(EFFORTS)}")
        d = self.host_dir_for(ctx)
        codex_home = d / "codex-home"
        model, effort = self.role_defaults(bundle, role)
        model, effort = ctx.model or model, ctx.effort or effort
        roots = git_roots(ctx)
        options = harness.vendor_options(bundle, self.name)
        sandbox = options.get("sandbox") or DEFAULT_SANDBOX
        mode = options.get("tool_mode") or DEFAULT_TOOL_MODE
        if mode not in TOOL_MODES:
            raise ValueError(f"tool_mode must be one of {', '.join(TOOL_MODES)}")
        catalog = str(codex_home / CATALOG_FILE) if mode == DIRECT else None
        # the catalog is read first: a session without one never gets a launch (D70)
        catalog_text = model_catalog(ctx.vendor_home or self.user_dir(
            os.environ, ctx.home)) if catalog else None
        prompt = bundle.agent_for(self.name, role).prompt
        spec = self.spec_of(bundle, role, ctx, codex_home=str(codex_home), model=model,
                            effort=effort, sandbox=sandbox, user_codex_home=ctx.vendor_home,
                            developer_prompt=prompt, git_roots=roots, tool_mode=mode,
                            model_catalog=catalog)
        files = {str(codex_home / "config.toml"): config_toml(
                     ctx, prompt=prompt, model=model, effort=effort, sandbox=sandbox,
                     roots=roots, catalog=catalog),
                 str(codex_home / "hooks.json"): hooks_json(
                     ctx, str(codex_home) if catalog else None)}
        if catalog and catalog_text is not None:
            files[catalog] = catalog_text
        return hosted.HostedComposed(spec, [], {"CODEX_HOME": str(codex_home)},
                                     ctx.settings_path, host_dir=str(d), files=files)

    # -- turns

    def turn_argv(self, spec: Mapping[str, Any], vendor_session_id: str | None) -> list[str]:
        sandbox = str(spec.get("sandbox") or DEFAULT_SANDBOX)
        if sandbox not in SANDBOXES:
            raise ValueError(f"sandbox must be one of {', '.join(SANDBOXES)}")
        catalog = spec.get("model_catalog")
        return turn_argv(self.cli, str(spec.get("cwd") or "."), vendor_session_id,
                         config_overrides(str(spec["cluster_home"]), sandbox,
                                          str(Path(str(spec["codex_home"])).parent),
                                          [str(r) for r in spec.get("git_roots") or ()],
                                          str(catalog) if catalog else None))

    def child_markers(self, d: Path, cwd: str | None = None) -> tuple[str, ...]:
        """The host directory as `turn_argv` writes it in the marker override, and
        `-C <cwd>` when the caller knows the tree"""
        marker = f"shell_environment_policy.set.{MARKER_ENV}={toml_value(str(d))}"
        return (marker, f" -C {cwd} ") if cwd else (marker,)

    def turn_env(self, spec: Mapping[str, Any], base: Mapping[str, str]) -> dict[str, str]:
        return {**base, "CODEX_HOME": str(spec["codex_home"]), **self.shell_env(spec)}

    def prepare_host(self, spec: Mapping[str, Any], env: Mapping[str, str]) -> None:
        """`auth.json`: a link to the user's login, unless `CODEX_API_KEY` is set (D12)"""
        link = Path(str(spec["codex_home"])) / "auth.json"
        link.parent.mkdir(parents=True, exist_ok=True)
        if env.get("CODEX_API_KEY"):
            if link.is_symlink():
                link.unlink()
            return
        user = spec.get("user_codex_home") or self.user_dir(
            env, env.get("HOME") or str(Path("~").expanduser()))
        target = Path(str(user)) / "auth.json"  # the home the hook command guards
        if link.is_symlink() and Path(link.readlink()) == target:
            return
        if link.exists() and not link.is_symlink():
            return  # the CLI replaced the link by a refreshed copy: kept (vendors.md 4)
        link.unlink(missing_ok=True)
        link.symlink_to(target)

    def parse_event(self, obj: Mapping[str, Any]) -> Iterable[hosted.Event]:
        return parse_event(obj)

    def turn_usage(self, total: Mapping[str, int], previous: Mapping[str, int] | None
                   ) -> dict[str, int] | None:
        return canonical_usage(turn_delta(total, previous))

    def stopped_total(self, spec: Mapping[str, Any], vsid: str) -> dict[str, int] | None:
        """The last `token_count` in the thread's rollout (`event_msg`, `info.
        total_token_usage`: the same running totals `turn.completed.usage` carries, written
        after each model call), read from the file's end (N4)"""
        home = spec.get("codex_home")
        if not isinstance(home, str) or not re.fullmatch(r"[0-9A-Za-z-]{1,64}", vsid):
            return None
        found = sorted(Path(home, ROLLOUT_DIR).glob(f"*/*/*/rollout-*-{vsid}.jsonl"),
                       key=lambda p: p.stat().st_mtime if p.is_file() else 0)
        if not found or found[-1].is_symlink():
            return None
        try:
            with open(found[-1], "rb") as f:
                f.seek(max(0, f.seek(0, os.SEEK_END) - ROLLOUT_MAX_BYTES))
                lines = f.read().splitlines()
        except OSError:
            return None
        for line in reversed(lines):
            if b'"token_count"' not in line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            payload = obj.get("payload") if isinstance(obj, dict) else None
            info = payload.get("info") if isinstance(payload, dict) else None
            if (isinstance(payload, dict) and payload.get("type") == "token_count"
                    and isinstance(info, dict)):
                return usage_totals(info.get("total_token_usage"))
        return None

    def turn_files(self, spec: Mapping[str, Any], files: Mapping[str, str]) -> dict[str, str]:
        """`config.toml` with `developer_instructions` made again: the role prompt and the
        tree's AGENTS.md chain as it is now"""
        out = dict(files)
        name = str(Path(str(spec["codex_home"])) / "config.toml")
        text, prompt = out.get(name), spec.get("developer_prompt")
        if not isinstance(text, str) or not isinstance(prompt, str):
            return out
        try:
            current = tomllib.loads(text).get("developer_instructions")
        except tomllib.TOMLDecodeError:
            return out
        line = f"developer_instructions = {toml_string(str(current))}\n"
        fresh = developer_instructions(prompt, spec.get("cwd"))
        if isinstance(current, str) and line in text:
            out[name] = text.replace(line, f"developer_instructions = {toml_string(fresh)}\n",
                                     1)
        return out

    def reset_at(self, text: str, now: float) -> float | None:
        return reset_at(text, now)

    def classify(self, text: str, returncode: int | None = None) -> Exception:
        from .. import sessions

        if returncode == 127:
            return sessions.CliMissing(text or "codex: command not found")
        if LIMIT_TEXT.search(text or ""):
            resets = reset_at(text, time.time())
            return sessions.UsageLimit(f"{text}|{int(resets)}" if resets and "|" not in text
                                       else text)
        if AUTH_TEXT.search(text or ""):
            return sessions.AuthFailed(text)
        if CATALOG_TEXT.search(text or ""):
            return sessions.CatalogMissing(text)
        if CONFIG_TEXT.search(text or ""):
            return sessions.ConfigInvalid(text)
        return sessions.StartFailed(text or f"codex exited {returncode}")

    # -- hooks

    def selftest(self, cluster_bin: str, cluster_home: str, session: str, branch: str,
                 user_home: str, tree: str, default_branch: str
                 ) -> tuple[str, dict[str, tuple[str, int]]]:
        """The composed `hooks.json` PreToolUse command of a worker, fed Codex payloads: a
        read in the worktree exits 0, a push to the default branch exits 2"""
        ctx = harness.SessionContext(role="worker", session_id=session,
                                     cluster_home=cluster_home, home=user_home, branch=branch,
                                     settings_path=f"{cluster_home}/selftest.json",
                                     cluster_bin=cluster_bin)
        base = {"hook_event_name": "PreToolUse", "session_id": "selftest", "cwd": tree,
                "transcript_path": f"{tree}/.selftest.jsonl", "model": "selftest",
                "permission_mode": "bypassPermissions", "turn_id": "selftest",
                "tool_use_id": "selftest", "tool_name": "Bash"}
        cases = {"allow": ({**base, "tool_input": {"command": "cat README.md"}}, 0),
                 "push_default": ({**base, "tool_input": {
                     "command": f"git push origin HEAD:refs/heads/{default_branch}"}}, 2)}
        return (hook_command(ctx, "PreToolUse"),
                {k: (json.dumps(p), code) for k, (p, code) in cases.items()})

    def hook_payload(self, raw: str, event: str | None = None) -> str | None:
        found = self.hook_payloads(raw, event)
        if found is None or len(found) != 1:
            return None
        return found[0]

    def hook_payloads(self, raw: str, event: str | None = None,
                      context: HookContext | None = None) -> list[str] | None:
        """The canonical payloads of one Codex hook call: one, or one per path of an
        `apply_patch`. The event is the payload's, else the hook command's own (`event`); a
        payload is never passed on untranslated. None: unreadable. Raises ValueError (refused,
        the reason named) for no known event, a tool the cluster does not know, a patch with
        no path, or, when the hook command says direct tool mode (`context`), a shell call
        the rollout does not back exactly (`direct_refusal`)"""
        try:
            data = json.loads(raw)
        except ValueError:
            return None
        if not isinstance(data, dict):
            return None
        named = data.get("hook_event_name")
        event = named if named is not None else event
        if event not in HOOK_EVENTS:
            raise ValueError(f"no hook event the cluster registers ({event!r}): refused")
        base = {k: data[k] for k in ("session_id", "transcript_path", "cwd", "permission_mode",
                                     "model", "turn_id", "tool_use_id", "tool_response")
                if k in data}
        base["hook_event_name"] = event
        if COMMAND_CWD:
            base[CWD_IS_THE_COMMANDS] = True
        if event == "PreToolUse" and data.get("tool_name") in REFUSED_TOOLS:
            raise ValueError(f"{data.get('tool_name')} is refused")
        options = context.options if context is not None else {}
        mode = options.get(MODE_FLAG, "code")
        if mode not in TOOL_MODES:
            raise ValueError(f"the hook command names no tool mode the cluster knows ({mode!r})")
        if event == "PreToolUse" and mode == DIRECT and data.get("tool_name") in SHELL_TOOLS:
            assert context is not None
            direct_refusal(data, options, context.env)
        calls = translate(data.get("tool_name"), data.get("tool_input"),
                          pre=event == "PreToolUse")
        return [json.dumps({**base, "tool_name": t, "tool_input": i}) for t, i in calls]

    def hook_reply(self, reply: HookReply) -> HookReply:
        """A rewritten tool input (`updatedInput`, from a bundle step) is refused: it is in the
        canonical shape, not Codex's, and Codex applies one only with a `permissionDecision`
        of "allow" that would skip its own checks; the call is refused instead of run
        unrewritten. Decided on the reply's structure (a PreToolUse reply object with an
        `updatedInput` key), never on its text: a mail body may name the word (G8)"""
        if reply.code == 0 and _rewrites_input(reply.out):
            return HookReply(2, "", "cluster: refused (malformed): a bundle step rewrote the "
                             "call, which Codex cannot take; run the rewritten call yourself\n")
        return reply

    def not_pre_tool(self, raw: str, arg_event: str | None) -> bool:
        try:
            data = json.loads(raw)
            named = data.get("hook_event_name") if isinstance(data, dict) else None
        except ValueError:
            named = None
        said = {e for e in (named, arg_event) if e is not None}
        return bool(said) and said <= {"PostToolUse"}


def _rewrites_input(out: str) -> bool:
    """A canonical PreToolUse reply object carrying `updatedInput`, on any line of `out`"""
    for line in out.splitlines():
        try:
            data = json.loads(line)
        except ValueError:
            continue
        specific = data.get("hookSpecificOutput") if isinstance(data, dict) else None
        if isinstance(specific, dict) and specific.get("hookEventName") == "PreToolUse" and (
                "updatedInput" in specific):
            return True
    return False


def _strings(value: Any) -> list[str]:
    """Every string of a tool input: the input itself, dict values, list items, at any depth"""
    out: list[str] = []
    todo = [value]
    while todo:
        v = todo.pop()
        if isinstance(v, str):
            out.append(v)
        elif isinstance(v, dict):
            todo += list(v.values())
        elif isinstance(v, list):
            todo += v
    return out


def patch_paths(tool_input: Any) -> list[tuple[str, str]] | None:
    """(header kind, path) of every `*** Add File:` / `Update File:` / `Delete File:` /
    `Move to:` header of the patch text in any string of the input, read as Codex reads it
    (each line trimmed, any case); the kind is lower case. None when no string holds a patch.
    ValueError: a `***` line that is no marker the cluster knows, or a header with no path"""
    texts = [t for t in _strings(tool_input) if PATCH_BEGIN.search(t)]
    if not texts:
        return None
    found: list[tuple[str, str]] = []
    for text in texts:
        odd = PATCH_ODD_BREAK.search(text)
        if odd:
            raise ValueError(f"a patch with a line break other than \\n ({odd.group()!r}):"
                             " refused")
        for line in text.split("\n"):  # as Rust's `str::lines`
            t = line.removesuffix("\r").strip(RUST_WHITESPACE)  # as Rust's `str::trim`
            if not t.startswith("***"):
                continue
            m = PATCH_HEADER.fullmatch(t)
            if m and m.group(2):
                if PATCH_PATH_CONTROL.search(t):
                    raise ValueError(f"a patch header with a control character "
                                     f"({t[:80]!r}): refused")
                found.append((m.group(1).lower(), m.group(2)))
                if len(found) > MAX_PATCH_PATHS:
                    raise ValueError(f"a patch naming more than {MAX_PATCH_PATHS} paths:"
                                     " refused (split it)")
            elif not PATCH_MARKERS.fullmatch(t):
                raise ValueError(f"a patch line the cluster cannot read ({t[:80]!r}): refused")
    return found


def translate(tool: Any, tool_input: Any, *, pre: bool) -> list[tuple[str, dict[str, Any]]]:
    """Canonical (tool, input) pairs for one Codex tool call. On a PreToolUse anything
    unknown raises ValueError, which refuses the call with its reason; a PostToolUse (it
    cannot block) keeps an unknown tool under its own name"""
    if not isinstance(tool, str) or not tool:
        raise ValueError("a tool call without a name")
    data = tool_input if isinstance(tool_input, dict) else {}
    if tool in SHELL_TOOLS:
        return _shell(tool, data)
    if tool in ("Edit", "Write") and isinstance(data.get("file_path"), str):
        # its target is `file_path`; patch headers in its input are checked as well
        return [(tool, data), *_patch_paths(tool, data, None, required=False)]
    if tool in PATCH_TOOLS:
        return _patch_paths(tool, tool_input, None)  # the input may be the patch text itself
    if tool.startswith("mcp__"):
        return [(tool, data)]
    if tool in READ_TOOLS:
        path = data.get(READ_TOOLS[tool])
        if not isinstance(path, str) or not path:
            raise ValueError(f"{tool} without a path")
        return [("Read", {"file_path": path})]
    if tool in HARMLESS_TOOLS or not pre:
        return [(tool, {})]
    raise ValueError(f"the codex tool {tool!r} is not one the cluster knows: refused")


#: A shell script that is one `apply_patch` heredoc and nothing else
APPLY_PATCH_HEREDOC = re.compile(
    r"(?:apply_patch|applypatch)[ \t]*<<[ \t]*(?P<q>['\"]?)(?P<tag>[A-Za-z_][A-Za-z0-9_]*)"
    r"(?P=q)[ \t]*\n(?P<body>.*?)\n(?P=tag)[ \t]*\n?", re.DOTALL)
#: A shell command that runs `apply_patch` in any other way, or holds patch text
SHELL_PATCH = re.compile(r"apply_?patch|\*\*\*\s*begin\s+patch", re.IGNORECASE)
#: The rule a shell `apply_patch` that is not one of the two plain forms is refused by
APPLY_PATCH_RULE = "apply_patch_shell"
APPLY_PATCH_HOW = ("call apply_patch plainly: the apply_patch tool, or a shell call that is "
                   "only `apply_patch <patch>` (no cd, no pipe, no other command)")


def _command(tool: str, data: dict[str, Any]) -> Any:
    """The command Codex runs for this shell call: every key that may carry it must agree,
    and no other key may hold text the guard would not read"""
    keys = SHELL_TOOLS[tool]
    given = {k: data[k] for k in keys if k in data}
    if len({json.dumps(v, sort_keys=True) for v in given.values()}) > 1:
        raise ValueError(f"{tool}: {' and '.join(given)} differ: refused")
    for k, v in data.items():
        if k in keys or v is None or isinstance(v, bool | int | float):
            continue
        if k == "workdir" and isinstance(v, str):
            continue
        if k == SHELL_KEY and v in SHELL_PATHS | SHELL_NAMES:
            continue
        if k in SHELL_HARMLESS_KEYS and k != "workdir" and isinstance(v, str):
            continue
        raise ValueError(f"{tool}: an input key the cluster does not read ({k!r}): refused")
    return given.get(keys[0], next(iter(given.values()), None))


def _shell(tool: str, data: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """A shell call is a patch only when the whole invocation is one `apply_patch`: the argv
    `["apply_patch", <patch>]`, or a script that is exactly an `apply_patch` heredoc (no `cd`,
    no line of its body ending it early; an unquoted tag only with no expansion in the body).
    Anything else is the Bash command it is; one that also runs `apply_patch` in any other way
    or holds patch text is refused after it (Codex applies `cd <dir> && apply_patch` in <dir>,
    and the other forms are opaque)"""
    workdir = data.get("workdir")
    workdir = workdir if isinstance(workdir, str) and workdir else None
    command = _command(tool, data)
    if isinstance(command, list) and command and all(isinstance(w, str) for w in command):
        if command[0] in APPLY_PATCH_NAMES and len(command) == 2:
            return _patch_paths(tool, command[1], workdir)
        if os.path.basename(command[0]) in SHELLS and \
                command[0] not in SHELL_PATHS | SHELL_NAMES:
            raise ValueError(f"{tool}: a shell that is not a system one ({command[0][:80]!r}):"
                             " refused")
        if (len(command) == 3 and command[0] in SHELL_PATHS | SHELL_NAMES
                and command[1] in ("-c", "-lc")):
            command = command[2]  # `["bash", "-lc", "<script>"]`: the script is the call
        else:
            command = shlex.join(command)
    if not isinstance(command, str) or not command.strip():
        raise ValueError(f"{tool} without a readable command")
    m = APPLY_PATCH_HEREDOC.fullmatch(command)
    if m and m.group("tag") not in m.group("body").split("\n") and (
            m.group("q") or not re.search(r"[$`\\]", m.group("body"))):
        return _patch_paths(tool, m.group("body"), workdir)
    bash = f"cd {shlex.quote(workdir)} && {command}" if workdir else command
    out: list[tuple[str, dict[str, Any]]] = [("Bash", {"command": bash})]
    if SHELL_PATCH.search(command):
        out.append((REFUSAL_TOOL, {"rule": APPLY_PATCH_RULE, "detail": APPLY_PATCH_HOW}))
    return out


def _patch_paths(tool: str, source: Any, workdir: str | None, *, required: bool = True
                 ) -> list[tuple[str, dict[str, Any]]]:
    """One canonical Write (`Add File`) or Edit per patch header path (relative paths taken
    from `workdir` when the call names one)"""
    found = patch_paths(source) or []
    if not found and required:
        raise ValueError(f"{tool}: a patch with no path the cluster can read: refused")
    return [("Write" if kind == "add file" else "Edit",
             {"file_path": path if workdir is None or path.startswith("/")
              else f"{workdir.rstrip('/')}/{path}"})
            for kind, path in found]


# -- direct tool mode: the rollout cross-check (D70)

#: The rollout is read from its end, at most this much (the pending call is its last line or
#: close to it; a line holding encrypted reasoning runs to a few KiB)
ROLLOUT_MAX_BYTES = 4 * 1024 * 1024
#: Wall-clock budget of the cross-check, retries included: well inside the hook's hard
#: deadline (`guards.HOOK_DEADLINE_S`) with the guard's own `CHECK_DEADLINE_S` after it
ROLLOUT_DEADLINE_S = 2.0
#: Pauses before reading the rollout again when the call is not in it yet (a write racing
#: the hook; never seen on the real CLI)
ROLLOUT_RETRY_S = (0.05, 0.1, 0.2, 0.4)
ROLLOUT_CHUNK = 256 * 1024
TOOL_USE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,255}")
DIRECT_WHY = "direct tool mode"


def _refuse(reason: str) -> ValueError:
    return ValueError(f"{DIRECT_WHY}: {reason}: refused")


def session_rollouts(options: Mapping[str, str], env: Mapping[str, str]) -> str:
    """The real path of THIS session's rollout directory, `<codex home>/sessions`, from the
    hook command alone: its `--codex-home` must be `<cluster home>.hosts/clusters/<cid>/
    <session>/codex-home` for the session the command names (real paths)"""
    given, home = options.get(HOME_FLAG) or "", env.get("CLUSTER_HOME") or ""
    session = env.get("CLUSTER_SESSION") or ""
    if not given.startswith("/") or not home.startswith("/") or not session:
        raise _refuse("the hook command names no Codex home for this session")
    real = Path(os.path.realpath(given))
    hosts = Path(os.path.realpath(layout.hosts_root(Path(home)))) / "clusters"
    if real.name != "codex-home" or real.parent.name != session or \
            real.parent.parent.parent != hosts:
        raise _refuse(f"{given} is not this session's Codex home")
    return str(real / ROLLOUT_DIR)


def _tail_lines(path: str, deadline: float) -> list[bytes]:
    """The rollout's last `ROLLOUT_MAX_BYTES`, as whole lines (a regular file only)"""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise _refuse("the transcript is not a regular file")
        start = max(0, st.st_size - ROLLOUT_MAX_BYTES)
        os.lseek(fd, start, os.SEEK_SET)
        chunks: list[bytes] = []
        left = st.st_size - start
        while left > 0:
            if time.monotonic() > deadline:
                raise _refuse(f"reading the transcript took over {ROLLOUT_DEADLINE_S:g} s"
                              " (over_budget)")
            chunk = os.read(fd, min(ROLLOUT_CHUNK, left))
            if not chunk:
                break
            chunks.append(chunk)
            left -= len(chunk)
    finally:
        os.close(fd)
    lines = b"".join(chunks).split(b"\n")
    return lines[1:] if start > 0 else lines  # the first may be cut


def find_call(path: str, call_id: str, deadline: float) -> dict[str, Any] | None:
    """The latest rollout record whose payload is a function call with this `call_id` (its
    payload), or None. Lines that are not JSON are skipped"""
    needle = json.dumps(call_id).encode()
    for line in reversed(_tail_lines(path, deadline)):
        if needle not in line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        item = obj.get("payload") if isinstance(obj, dict) else None
        if (isinstance(item, dict) and obj.get("type") == ROLLOUT_ITEM
                and item.get("call_id") == call_id
                and item.get("type") in (ROLLOUT_CALL, "custom_tool_call")):
            return item
    return None


def exec_arguments(item: Mapping[str, Any]) -> dict[str, Any]:
    """The arguments of a pending `exec_command` call, each of the type its schema gives;
    anything else refuses"""
    if item.get("type") != ROLLOUT_CALL or item.get("name") not in EXEC_CALLS:
        raise _refuse(f"the call is {item.get('name')!r}, not a shell command")
    try:
        args = json.loads(item.get("arguments"))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        raise _refuse("the call's arguments cannot be read") from None
    if not isinstance(args, dict):
        raise _refuse("the call's arguments cannot be read")
    unknown = sorted(set(args) - EXEC_ARG_KEYS)
    if unknown:
        raise _refuse(f"an argument the cluster does not read ({unknown[0]!r})")

    def number(v: Any) -> bool:
        return isinstance(v, int | float) and not isinstance(v, bool)

    checks: dict[str, Callable[[Any], bool]] = {
        "cmd": lambda v: isinstance(v, str), "workdir": lambda v: isinstance(v, str),
        "yield_time_ms": number, "max_output_tokens": number,
        "justification": lambda v: isinstance(v, str),
        "prefix_rule": lambda v: isinstance(v, list) and all(isinstance(w, str) for w in v),
        "shell": lambda v: isinstance(v, str), "login": lambda v: isinstance(v, bool),
        "sandbox_permissions": lambda v: isinstance(v, str),
        TTY_KEY: lambda v: isinstance(v, bool)}
    for key, value in args.items():
        if key == TTY_KEY and value:
            raise _refuse("a shell call with tty: true (its input could come by write_stdin,"
                          " which no hook sees); run the command without tty")
        if value is not None and not checks[key](value):
            raise _refuse(f"the call's {key!r} is not what Codex takes")
    if not isinstance(args.get("cmd"), str):
        raise _refuse("the call has no command")
    return args


def direct_refusal(data: Mapping[str, Any], options: Mapping[str, str],
                   env: Mapping[str, str]) -> None:
    """A direct-mode shell call runs only as the rollout records it: the pending
    `exec_command` call with the payload's `tool_use_id`, in this session's own rollout, its
    `cmd` exactly the payload's command, no `tty`, the default sandbox, a system shell, its
    `workdir` (from the session's tree) the payload's `cwd`. ValueError names what fails"""
    deadline = time.monotonic() + ROLLOUT_DEADLINE_S
    tool_input = data.get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    if not isinstance(command, str):
        raise _refuse("a shell call without a command string")
    call_id = data.get("tool_use_id")
    if not isinstance(call_id, str) or not TOOL_USE_ID.fullmatch(call_id):
        raise _refuse("a shell call without a readable tool_use_id")
    rollouts = session_rollouts(options, env)
    given = data.get("transcript_path")
    if not isinstance(given, str) or not given.startswith("/"):
        raise _refuse("a shell call without a transcript path")
    path = os.path.realpath(given)
    if not path.startswith(rollouts + "/"):
        raise _refuse(f"the transcript {given} is not in this session's Codex home")
    item = None
    for pause in (*ROLLOUT_RETRY_S, None):
        try:
            item = find_call(path, call_id, deadline)
        except OSError as e:
            raise _refuse(f"the transcript cannot be read ({e.strerror or e})") from None
        if item is not None or pause is None or time.monotonic() + pause > deadline:
            break
        time.sleep(pause)
    if item is None:
        raise _refuse(f"no pending call {call_id} in the transcript")
    args = exec_arguments(item)
    if args["cmd"] != command:
        raise _refuse("the command differs from the one the model sent")
    permissions = args.get("sandbox_permissions")
    if permissions is not None and permissions not in SANDBOX_PERMISSIONS:
        raise _refuse(f"sandbox_permissions {permissions!r} asks for more than the default")
    shell = args.get(SHELL_KEY)
    if shell is not None and shell not in SHELL_PATHS | SHELL_NAMES:
        raise _refuse(f"a shell that is not a system one ({str(shell)[:80]!r})")
    tree = options.get(CWD_FLAG) or ""
    cwd = data.get("cwd")
    if not tree.startswith("/") or not isinstance(cwd, str) or not cwd.startswith("/"):
        raise _refuse("the session's tree or the call's cwd is not known")
    workdir = args.get("workdir") or ""
    where = os.path.realpath(os.path.join(tree, workdir))
    if where != os.path.realpath(cwd):
        raise _refuse(f"the call's workdir ({workdir or '.'}) is not its cwd ({cwd})")


VENDOR = Codex()
