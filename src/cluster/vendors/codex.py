"""OpenAI Codex CLI (`codex`) behind the session host (docs/vendors.md 3.4, decisions D7, D12)

Built from the documentation and source of rust-v0.174.0 without running the CLI: every fact
about Codex this adapter relies on is in the ASSUMPTIONS block below (constants and the small
functions right after it), so a smoke run (`scripts/probes/vendor_smoke.py codex`) can correct
them in one place. Everything else is the cluster's own: one `CODEX_HOME` per session under its
host directory (`config.toml`, `hooks.json`, `auth.json`), the hook translation to the
canonical payload, and the usage mapping.
"""

import json
import os
import re
import shlex
import time
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from .. import harness
from . import hosted

# ---------------------------------------------------------------- ASSUMPTIONS (rust-v0.174.0)
# Unverified on a real CLI; `scripts/probes/vendor_smoke.py codex` checks each.

#: `codex --version` prints `codex-cli X.Y.Z`
VERSION_PREFIX = "codex-cli "
#: Reasoning efforts `model_reasoning_effort` takes
EFFORTS = ("minimal", "low", "medium", "high", "xhigh")
#: `codex exec` options before the prompt; `-C`/`--skip-git-repo-check` go BEFORE `resume`.
#: The model is set in `config.toml`, never by `-m` (a role default of Claude's never leaks)
EXEC_HEAD = ("exec",)
EXEC_TAIL = ("--json", "--dangerously-bypass-hook-trust", "-")
RESUME = "resume"
#: The sandbox a session runs in unless the bundle says otherwise (`vendors.codex.sandbox`)
DEFAULT_SANDBOX = "workspace-write"
SANDBOXES = ("read-only", "workspace-write")
#: `[features]` switches: hooks on; what could act outside the hook off
FEATURES = {"hooks": True, "memories": False, "multi_agent": False, "apps": False,
            "plugins": False}
#: Hook events the cluster registers (turn ends come from the host, not a Stop hook)
HOOK_EVENTS = ("PreToolUse", "PostToolUse")
#: `hooks.json`'s match-everything matcher
HOOK_MATCHER = "*"
#: Seconds Codex gives a hook command; past it the tool call RUNS (decision D10): generous
HOOK_TIMEOUT_S = 600
#: Shell tools and the field holding the command (a string, or an argv list)
SHELL_TOOLS = ("Bash", "shell", "local_shell", "exec_command", "container.exec",
               "unified_exec")
#: An argv command `[<shell>, "-c" | "-lc", <script>]` is its script
SHELLS = ("sh", "bash", "zsh", "dash")
#: Tools whose input may hold an `apply_patch` text (`*** Begin Patch`), in any string field
PATCH_TOOLS = ("apply_patch", "Edit", "Write")
PATCH_BEGIN = "*** Begin Patch"
PATCH_HEADERS = re.compile(r"^\*\*\* (Add File|Update File|Delete File|Move to): (.+?)\s*$",
                           re.MULTILINE)
#: Tools that neither write nor run anything (decision D11's allowlist)
HARMLESS_TOOLS = ("update_plan", "todo_write", "TodoWrite", "todo_list")
#: Tools that read one file: checked as the canonical Read of that path
READ_TOOLS = {"view_image": "path"}
#: Usage-limit, login and missing-CLI texts (`codex exec` stderr or a `turn.failed` message)
LIMIT_TEXT = re.compile(r"hit your usage limit|quota exceeded", re.IGNORECASE)
AUTH_TEXT = re.compile(r"not logged in|codex login|\b401\b|unauthori[sz]ed|invalid api key"
                       r"|token (?:has )?expired|refresh token", re.IGNORECASE)
TRY_AGAIN = re.compile(
    r"try again at\s+(?:(?P<mon>[A-Za-z]{3,9})\.?\s+(?P<day>\d{1,2})(?:st|nd|rd|th)?,?\s+"
    r"(?P<year>\d{4}),?\s+)?(?P<h>\d{1,2}):(?P<mi>\d{2})\s*(?P<ap>[AaPp][Mm])?", re.IGNORECASE)
MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")


def turn_argv(cli: str, cwd: str, vendor_session_id: str | None) -> list[str]:
    """A first turn: `codex exec -C <cwd> --skip-git-repo-check --json
    --dangerously-bypass-hook-trust -`; a resume: the same with `resume <thread id>` before
    `--json`"""
    head = [cli, *EXEC_HEAD, "-C", cwd, "--skip-git-repo-check"]
    if vendor_session_id:
        head += [RESUME, vendor_session_id]
    return [*head, *EXEC_TAIL]


def canonical_usage(usage: Any) -> dict[str, int] | None:
    """`turn.completed.usage` as the transcript's canonical usage. Codex's `input_tokens`
    includes the cached part, and reasoning is counted apart from the output:
    `input_tokens` = input - cached_input; `cache_read_input_tokens` = cached_input;
    `cache_creation_input_tokens` = cache_write_input; `output_tokens` = output + reasoning"""
    if not isinstance(usage, dict):
        return None

    def n(key: str) -> int:
        v = usage.get(key)
        return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else 0

    return {"input_tokens": max(n("input_tokens") - n("cached_input_tokens"), 0),
            "cache_read_input_tokens": n("cached_input_tokens"),
            "cache_creation_input_tokens": n("cache_write_input_tokens"),
            "output_tokens": n("output_tokens") + n("reasoning_output_tokens")}


def parse_event(obj: Mapping[str, Any]) -> list[hosted.Event]:
    """`codex exec --json`: `thread.started {thread_id}`, `turn.completed {usage}`,
    `turn.failed {error: {message}}`, `error {message}`, `item.completed {item}` (an
    `agent_message` item carries the model's text)"""
    kind = obj.get("type")
    if kind == "thread.started":
        return [hosted.Event("session", obj.get("thread_id"))]
    if kind == "turn.completed":
        return [hosted.Event("usage", canonical_usage(obj.get("usage"))), hosted.Event("end")]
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


def hook_command(ctx: harness.SessionContext, event: str) -> str:
    """`cluster hook --vendor codex` with the session's identity and the event; a PreToolUse
    one fails closed when it cannot run (`harness.fail_closed`)"""
    vendor_home = f" --vendor-home {_q(ctx.vendor_home)}" if ctx.vendor_home else ""
    command = (f"{_q(ctx.cluster_bin)} hook --vendor codex --home {_q(ctx.cluster_home)}"
               f" --session {_q(ctx.session_id)} --role {_q(ctx.role)}"
               f" --branch {_q(ctx.branch)} --user-home {_q(ctx.home)}{vendor_home} {event}")
    return harness.fail_closed(command) if event == "PreToolUse" else command


def hooks_json(ctx: harness.SessionContext) -> str:
    return json.dumps({"hooks": {event: [{"matcher": HOOK_MATCHER, "hooks": [{
        "type": "command", "command": hook_command(ctx, event), "timeout": HOOK_TIMEOUT_S}]}]
        for event in HOOK_EVENTS}}, indent=2, sort_keys=True) + "\n"


def config_toml(ctx: harness.SessionContext, *, prompt: str, model: str | None,
                effort: str | None, sandbox: str) -> str:
    top: dict[str, Any] = {}
    if model:
        top["model"] = model
    if effort:
        top["model_reasoning_effort"] = effort
    top.update(approval_policy="never", sandbox_mode=sandbox, developer_instructions=prompt,
               check_for_update_on_startup=False, web_search="disabled")
    identity = {"CLUSTER_HOME": ctx.cluster_home, "CLUSTER_SESSION": ctx.session_id,
                "CLUSTER_ROLE": ctx.role, "CLUSTER_BRANCH": ctx.branch}
    tables: dict[str, dict[str, Any]] = {
        "sandbox_workspace_write": {"network_access": True,
                                    "writable_roots": [ctx.cluster_home]},
        "history": {"persistence": "none"},
        "features": dict(FEATURES),
        "agents": {"enabled": False},
        "shell_environment_policy.set": identity,
    }
    if ctx.cwd:
        tables[f"projects.{toml_string(ctx.cwd)}"] = {"trust_level": "trusted"}
    return toml_doc(top, tables)


class Codex(hosted.Hosted):
    name = "codex"
    cli = "codex"
    enabled = True
    efforts = EFFORTS
    background_wait = False
    mid_turn_mail = False
    child_programs = ("codex",)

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
        sandbox = harness.vendor_options(bundle, self.name).get("sandbox") or DEFAULT_SANDBOX
        prompt = bundle.agent_for(self.name, role).prompt
        spec = self.spec_of(bundle, role, ctx, codex_home=str(codex_home), model=model,
                            effort=effort, sandbox=sandbox, user_codex_home=ctx.vendor_home)
        files = {str(codex_home / "config.toml"): config_toml(
                     ctx, prompt=prompt, model=model, effort=effort, sandbox=sandbox),
                 str(codex_home / "hooks.json"): hooks_json(ctx)}
        return hosted.HostedComposed(spec, [], {"CODEX_HOME": str(codex_home)},
                                     ctx.settings_path, host_dir=str(d), files=files)

    # -- turns

    def turn_argv(self, spec: Mapping[str, Any], vendor_session_id: str | None) -> list[str]:
        return turn_argv(self.cli, str(spec.get("cwd") or "."), vendor_session_id)

    def turn_env(self, spec: Mapping[str, Any], base: Mapping[str, str]) -> dict[str, str]:
        return {**base, "CODEX_HOME": str(spec["codex_home"])}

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

    def hook_payload(self, raw: str) -> str | None:
        found = self.hook_payloads(raw)
        if found is None or len(found) != 1:
            return None
        return found[0]

    def hook_payloads(self, raw: str) -> list[str] | None:
        """The canonical payloads of one Codex hook call: one, or one per path of an
        `apply_patch`. None: unreadable. Raises ValueError (refused, the reason named) for a
        tool the cluster does not know or a patch with no path"""
        try:
            data = json.loads(raw)
        except ValueError:
            return None
        if not isinstance(data, dict):
            return None
        event = data.get("hook_event_name")
        if event not in HOOK_EVENTS:
            return [json.dumps(data)]
        base = {k: data[k] for k in ("hook_event_name", "session_id", "transcript_path",
                                     "cwd", "permission_mode", "model", "turn_id",
                                     "tool_use_id", "tool_response") if k in data}
        calls = translate(data.get("tool_name"), data.get("tool_input"),
                          pre=event == "PreToolUse")
        return [json.dumps({**base, "tool_name": t, "tool_input": i}) for t, i in calls]

    def not_pre_tool(self, raw: str, arg_event: str | None) -> bool:
        try:
            data = json.loads(raw)
            named = data.get("hook_event_name") if isinstance(data, dict) else None
        except ValueError:
            named = None
        said = {e for e in (named, arg_event) if e is not None}
        return bool(said) and said <= {"PostToolUse"}


def patch_paths(tool_input: Any) -> list[tuple[str, str]] | None:
    """(header kind, path) of every `*** ... File:` / `*** Move to:` header of the patch text
    in any string field (or argv list) of the input; None when no field holds a patch"""
    texts: list[str] = []
    todo = [tool_input]
    while todo:
        v = todo.pop()
        if isinstance(v, str) and PATCH_BEGIN in v:
            texts.append(v)
        elif isinstance(v, dict):
            todo += list(v.values())
        elif isinstance(v, list):
            todo += v
    if not texts:
        return None
    return [(m.group(1), m.group(2)) for t in texts for m in PATCH_HEADERS.finditer(t)]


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
        return [(tool, data)]  # its target is `file_path`; patch text in it is only content
    if tool in PATCH_TOOLS:
        return _patch(tool, data)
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
    r"apply_patch[ \t]*<<[ \t]*(?P<q>['\"]?)(?P<tag>[A-Za-z_][A-Za-z0-9_]*)(?P=q)[ \t]*\n"
    r"(?P<body>.*?)\n(?P=tag)[ \t]*\n?", re.DOTALL)


def _shell(tool: str, data: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """A shell call is a patch only when the whole invocation is one `apply_patch`: the argv
    `["apply_patch", <patch>]`, or a script that is exactly an `apply_patch` heredoc (no line of
    its body ending it early; an unquoted tag only with no expansion in the body). Anything
    else is checked as the Bash command it is, plus the paths of any patch headers in it"""
    workdir = data.get("workdir")
    workdir = workdir if isinstance(workdir, str) and workdir else None
    command = data.get("command", data.get("cmd"))
    if isinstance(command, list) and command and all(isinstance(w, str) for w in command):
        if command[0] == "apply_patch" and len(command) == 2:
            return _patch_paths(tool, command[1], workdir)
        if (len(command) == 3 and os.path.basename(command[0]) in SHELLS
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
    if PATCH_BEGIN in command:
        out += _patch_paths(tool, command, workdir, required=False)
    return out


def _patch(tool: str, data: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    return _patch_paths(tool, data, None)


def _patch_paths(tool: str, source: Any, workdir: str | None, *, required: bool = True
                 ) -> list[tuple[str, dict[str, Any]]]:
    """One canonical Write (`Add File`) or Edit per patch header path (relative paths taken
    from `workdir` when the call names one)"""
    found = patch_paths(source) or []
    if not found and required:
        raise ValueError(f"{tool}: a patch with no path the cluster can read: refused")
    return [("Write" if kind == "Add File" else "Edit",
             {"file_path": path if workdir is None or path.startswith("/")
              else f"{workdir.rstrip('/')}/{path}"})
            for kind, path in found]


VENDOR = Codex()
