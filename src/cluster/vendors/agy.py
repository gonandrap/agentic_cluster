"""Google Antigravity CLI (`agy`) behind the session host (docs/vendors.md 3.4, decisions D7,
D73-D79)

Every fact about agy this adapter relies on is in the ASSUMPTIONS block below, each with the
probe that showed it (agy 1.5.25, 2026-12-08, scratch trees under the job's `agy3/`; earlier
probes under `agy-probe/`), so a smoke run (`scripts/probes/vendor_smoke.py agy`) can correct
them in one place. Everything else is the cluster's own.

agy has no home relocation: a session runs on the user's `~/.gemini` login and state. The
session's files are in its tree: `.agents/hooks.json` (the cluster's PreToolUse/PostToolUse
hook) and `.agents/agents/cluster-<role>.md` (the role prompt and its tool list). The host
rewrites both from memory before every turn and compares them after it: a change is
`vendor_files_changed`, which pauses the order (D76). Sessions sharing a tree (the lead and a
reviewer in the clone) write the same `hooks.json`: it carries no identity. The identity is the
turn's environment (`CLUSTER_*`, set by the host from the launch), which agy passes to the hook
command (probed) and which the model cannot change for the agy process (D77).
"""

import json
import os
import re
import shlex
import subprocess
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from .. import gitcmd, harness, host, layout
from . import HookContext, HookReply, hosted

# ---------------------------------------------------------------- ASSUMPTIONS (agy 1.5.25)
# Probed on the real CLI; `scripts/probes/vendor_smoke.py agy` checks each again.

#: `agy --version` prints the bare version (`1.5.25`)
VERSION_TEXT = re.compile(r"\d+\.\d+\.\d+")
#: `--effort` (agy --help: low|medium|high|xhigh|max); one source with the manifest check
EFFORTS = harness.VENDOR_EFFORTS["agy"]
#: The CLI updates itself unless this is set (agy changelog; set on every turn)
NO_UPDATE = {"AGY_CLI_DISABLE_AUTO_UPDATE": "1"}
#: One headless turn (D73): `--output-format stream-json`; tools run without a prompt under
#: `--dangerously-skip-permissions` (permission_mode `always-proceed` in the init event) and
#: the PreToolUse hook still fires and its deny blocks (agy3/p2, p5). The message comes on
#: stdin, never in the argv (ps shows an argv to every local user): `--input-format
#: stream-json` reads one NDJSON line per turn, `{"event": "user", "message": {"content":
#: "<text>"}}`, and the process ends at EOF after that turn (agy3/pstdin: a turn and a resume;
#: a bare `-p` reading stdin is refused: "flag needs an argument: -p")
TURN_FLAGS = ("--output-format", "stream-json", "--input-format", "stream-json",
              "--dangerously-skip-permissions")
RESUME_FLAG = "--conversation"
AGENT_FLAG = "--agent"
#: The CLI's own log, in the host directory: also the argv marker naming this session's turn
LOG_FLAG = "--log-file"
CONVERSATION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")

#: The tree's files (agy reads `<workspace>/.agents/hooks.json` and `.agents/agents/*.md`;
#: agy-probe/hooks-log.json, agy3/p1). `hooks.json` is `{<group name>: {<event>: [{matcher,
#: hooks: [{type, command, timeout}]}]}}`
AGENTS_DIR = ".agents"
HOOKS_FILE = f"{AGENTS_DIR}/hooks.json"
AGENT_FILES = f"{AGENTS_DIR}/agents"
#: Every in-tree root agy loads customization from (hooks.json, mcp_config.json, rules,
#: skills, plugins, agents; real agy 1.5.26 ran a hook from each); the host watches them all
CUSTOMIZATION_ROOTS = (".agents", ".agent", "_agents", "_agent")
#: Instructions agy loads from every directory between the workspace and the repository root
RULE_FILES = ("GEMINI.md", "AGENTS.md")
HOOK_GROUP = "cluster"
HOOK_EVENTS = ("PreToolUse", "PostToolUse")
HOOK_MATCHER = "*"
HOOK_TIMEOUT_S = 30
#: A PreToolUse hook that errors, times out or prints no decision FAILS OPEN (changelog
#: 1.5.x: "safety gates must now exit 0 with {"decision": "deny"}"); exit 2 does not block
#: (agy-probe/run3). Deny: exit 0 + this object (agy-probe/run2, agy3/p2)
DENY = "deny"
ALLOW = "allow"
#: The agent file's frontmatter: `tools: [...]` limits the model's tools (agy3/p4: the model
#: listed only those, plus the MCP tools). NEVER `inheritCustomizations: false`: it drops the
#: workspace hooks too (agy3/p6: the deny hook did not run)
AGENT_TOOLS = ("run_command", "read_file", "write_file", "edit_file", "manage_task",
               "update_steps")
#: Canonical tools a role's `deny_tools` names, as agy's
DENY_MAP = {"Edit": ("edit_file",), "Write": ("write_file",), "NotebookEdit": ()}

#: Tool names as the hook sees them (agy3/p2, p4; they differ from the init event's list)
SHELL_TOOL = "run_command"
#: run_command's parameters (agy3/p4). It has no working directory: a call runs in the
#: session's tree, in a fresh `/bin/zsh -c` (the user's shell) every time (agy3/p1, p7:
#: `cd` and `export` do not carry over). `IsDaemon` starts a process that outlives the turn:
#: refused
SHELL_KEYS = frozenset({"CommandLine", "IsDaemon", "NotificationTimeoutSeconds",
                        "WaitMsBeforeAsync", "toolSummary"})
#: file tools: (canonical tool, the path key, the keys it may carry)
FILE_TOOLS: dict[str, tuple[str, frozenset[str]]] = {
    "read_file": ("Read", frozenset({"Path", "StartLine", "EndLine", "ByteOffset",
                                     "toolSummary"})),
    "write_file": ("Write", frozenset({"Path", "Content", "Overwrite", "Append",
                                       "ArtifactMetadata", "toolSummary"})),
    "edit_file": ("Edit", frozenset({"Path", "Target", "Replacement", "Edits",
                                     "ArtifactMetadata", "toolSummary"})),
}
#: manage_task's `Action` (agy3/p4): `send_input` feeds a running command's stdin, which no
#: hook sees (as Codex's `write_stdin`): refused; the others read or end the session's own
#: background commands
TASK_TOOL = "manage_task"
TASK_ACTIONS = ("list", "status", "kill")
HARMLESS_TOOLS = ("update_steps",)
#: Everything else is refused by name: web (`search_web`, `read_url_content`), sub-agents
#: (`invoke_subagent`, `define_subagent`, `manage_subagents`, `swarm`), `send_message`,
#: `schedule`, `run_workflow`, `ask_question`, MCP (`call_mcp_tool`, `list_resources`,
#: `read_resource`), browser and image tools

#: Usage: `result.usage` is the CONVERSATION's running total across turns and processes
#: (agy-probe/run1 then run4, run5); `cache_read_tokens` is outside `input_tokens`
#: (step usages add up to the result's), thinking is counted apart from output
USAGE_FIELDS = ("input_tokens", "output_tokens", "thinking_tokens", "cache_read_tokens")
LIMIT_TEXT = re.compile(r"quota|resource[_ ]exhausted|rate limit|usage limit|\b429\b",
                        re.IGNORECASE)
AUTH_TEXT = re.compile(r"authentication (required|failed)|not (signed|logged) in|\b401\b|"
                       r"unauthenticated", re.IGNORECASE)
CONFIG_TEXT = re.compile(r"available models|unknown model|cannot be resolved|invalid effort",
                         re.IGNORECASE)


def turn_argv(cli: str, *, role: str, log: str, model: str | None, effort: str | None,
              conversation: str | None) -> list[str]:
    """`agy --output-format stream-json --dangerously-skip-permissions --agent cluster-<role>
    --log-file <host dir>/agy.log [--model m] [--effort e] [--conversation <id>]`; the message
    goes on stdin (`stdin_text`)"""
    argv = [cli, *TURN_FLAGS, AGENT_FLAG, f"cluster-{role}", LOG_FLAG, log]
    if model:
        argv += ["--model", model]
    if effort:
        argv += ["--effort", effort]
    if conversation:
        if not CONVERSATION_ID.fullmatch(conversation):
            raise ValueError(f"not an agy conversation id: {conversation[:80]!r}")
        argv += [RESUME_FLAG, conversation]
    return argv


def usage_totals(usage: Any) -> dict[str, int] | None:
    if not isinstance(usage, dict):
        return None

    def n(key: str) -> int:
        v = usage.get(key)
        return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else 0

    return {k: n(k) for k in USAGE_FIELDS}


def parse_event(obj: Mapping[str, Any]) -> list[hosted.Event]:
    """`init {conversation_id}`, `step_update` (deltas, ignored), `result {conversation_id,
    status: SUCCESS|ERROR, response, error, usage}` (agy-probe/run1, noauth.out)"""
    kind = obj.get("event")
    if kind == "init":
        return [hosted.Event("session", obj.get("conversation_id"))]
    if kind == "result":
        result = obj.get("result")
        if not isinstance(result, dict):
            return [hosted.Event("failure", "a result event without a result")]
        out = [hosted.Event("usage_total", usage_totals(result.get("usage")))]
        if result.get("conversation_id"):
            out.insert(0, hosted.Event("session", result.get("conversation_id")))
        if result.get("status") == "SUCCESS":
            return [*out, hosted.Event("text", str(result.get("response") or "")),
                    hosted.Event("end")]
        return [*out, hosted.Event("failure", str(result.get("error") or "turn failed"))]
    return []

# ------------------------------------------------------------------------ END OF ASSUMPTIONS


def turn_delta(total: Mapping[str, int], previous: Mapping[str, int] | None
               ) -> dict[str, int]:
    if not previous or any(total.get(k, 0) < previous.get(k, 0) for k in USAGE_FIELDS):
        return dict(total)
    return {k: total.get(k, 0) - previous.get(k, 0) for k in USAGE_FIELDS}


def canonical_usage(usage: Mapping[str, int]) -> dict[str, int]:
    """One turn's agy usage as the transcript's canonical usage: thinking counts as output"""
    return {"input_tokens": usage.get("input_tokens", 0),
            "cache_read_input_tokens": usage.get("cache_read_tokens", 0),
            "cache_creation_input_tokens": 0,
            "output_tokens": usage.get("output_tokens", 0) + usage.get("thinking_tokens", 0)}


def _q(word: str) -> str:
    return shlex.quote(word)


def reply_json(decision: str, reason: str | None = None) -> str:
    body: dict[str, str] = {"decision": decision}
    if reason is not None:
        body["reason"] = reason
    return json.dumps(body, separators=(",", ":"))


#: What the wrapper prints when `cluster hook` itself cannot run or exits non-zero
WRAPPER_DENY = reply_json(DENY, "cluster hook could not run: tool call refused")


def _dq(word: str) -> str:
    """`word` in POSIX sh double quotes (no single quote in the result)"""
    return '"' + re.sub(r'([\\"$`])', r"\\\1", word) + '"'


#: The only stdouts of `cluster hook --vendor agy` the wrapper passes on (`reply_json`): one
#: line, an allow with no reason or a deny with one; as POSIX `case` patterns
_PASSED = ('"{\\"decision\\":\\"allow\\"}"', '"{\\"decision\\":\\"deny\\",\\"reason\\":\\""*"\\"}"')


def hook_command(cluster_bin: str, event: str) -> str:
    """`cluster hook --vendor agy <event>`, run so that agy always gets exit 0 and a JSON
    decision: the hook's stdout only when it exited 0 and printed exactly one allow or deny
    object on one line, else the wrapper's deny (agy fails OPEN on a hook error and on any
    output that is not a decision; D78, D82). Run by `/bin/sh` by name, whatever shell agy
    hands the command to (fish, nu: the user's `$SHELL`); the script holds no single quote,
    so its one quoted word reads the same there. No identity flags: the tree's file is shared;
    the identity is the turn's environment"""
    inner = f"{_dq(cluster_bin)} hook --vendor agy {event}"
    nl = "\n"
    script = (f"o=$({inner}); c=$?; d={_dq(WRAPPER_DENY)}; "
              f'case "$o" in *"{nl}"*) o="$d";; esac; '
              f'if [ "$c" -ne 0 ]; then o="$d"; fi; '
              f'case "$o" in {_PASSED[0]}|{_PASSED[1]}) ;; *) o="$d";; esac; '
              f'printf "%s\\n" "$o"; exit 0')
    return f"/bin/sh -c {_q(script)}"


def hooks_json(cluster_bin: str) -> str:
    entry = {event: [{"matcher": HOOK_MATCHER, "hooks": [{
        "type": "command", "command": hook_command(cluster_bin, event),
        "timeout": HOOK_TIMEOUT_S}]}] for event in HOOK_EVENTS}
    return json.dumps({HOOK_GROUP: entry}, indent=2, sort_keys=True) + "\n"


def role_tools(deny: Iterable[str]) -> list[str]:
    """The agy tools a role gets: `AGENT_TOOLS` less the role's denied canonical tools"""
    gone = {t for d in deny for t in DENY_MAP.get(d, ())}
    return [t for t in AGENT_TOOLS if t not in gone]


def agent_file(role: str, prompt: str, tools: Iterable[str]) -> str:
    return (f"---\nname: cluster-{role}\ndescription: cluster {role}\n"
            f"tools: [{', '.join(tools)}]\n---\n{prompt}")


def tree_root(cwd: str) -> str:
    """The tree's `.agents` directory, under the tree's real path (a link at `.agents` itself
    is not followed: the host refuses to write through it)"""
    return f"{os.path.realpath(cwd)}/{AGENTS_DIR}"


def tracked(git_dir: str, branch: str, paths: Iterable[str]) -> list[str]:
    """Those of `paths` (relative to the tree's root) that `branch`'s commit in the clone's
    repository `git_dir` (from the cluster layout, never found from the tree) tracks, by
    `gitcmd.hardened`; [] when the branch does not resolve"""
    paths = sorted(paths)
    if not paths or not branch or branch.startswith("-"):
        return []
    try:
        rev = gitcmd.hardened(git_dir, "rev-parse", "--verify", "--quiet",
                              f"refs/heads/{branch}^{{commit}}")
        commit = rev.stdout.decode("ascii", "replace").strip()
        if rev.returncode != 0 or not re.fullmatch(r"[0-9a-f]{40,64}", commit):
            return []
        p = gitcmd.hardened(git_dir, "ls-tree", "-z", "--full-tree", "--name-only", commit,
                            "--", *paths)
    except (OSError, subprocess.SubprocessError):
        return []
    if p.returncode != 0:
        return []
    return sorted(x for x in p.stdout.decode("utf-8", "replace").split("\0") if x)


class Agy(hosted.Hosted):
    name = "agy"
    cli = "agy"
    enabled = True
    efforts = EFFORTS
    background_wait = False
    #: No PostToolUse field reaching the model was verified: mail goes at the turn's end
    mid_turn_mail = False
    child_programs = ("agy",)
    #: A tree tracking the files the cluster writes there is refused at setup
    tracked_refused = (HOOKS_FILE,)

    def check_model(self, model: str) -> bool:
        from .. import sessions

        return sessions.MODEL_NAME.fullmatch(model) is not None

    def guarded_paths(self, home: str) -> tuple[str, ...]:
        return (f"{home.rstrip('/')}/.gemini",)

    def user_dir(self, env: Mapping[str, str], home: str) -> str | None:
        return os.path.realpath(f"{home.rstrip('/')}/.gemini")

    def role_defaults(self, bundle: harness.Bundle, role: str) -> tuple[str | None, str | None]:
        spec = harness.vendor_role(bundle, self.name, role)
        return spec.get("model"), spec.get("effort")

    def tree_excludes(self) -> tuple[str, ...]:
        return (HOOKS_FILE, f"{AGENT_FILES}/cluster-*")

    def compose(self, bundle: harness.Bundle, role: str,
                ctx: harness.SessionContext) -> harness.Composed:
        if ctx.role != role:
            raise ValueError(f"context is for {ctx.role!r}, not {role!r}")
        if ctx.effort is not None and ctx.effort not in EFFORTS:
            raise ValueError(f"effort must be one of {', '.join(EFFORTS)}")
        if not ctx.cwd:
            raise ValueError("an agy session needs its tree")
        d = self.host_dir_for(ctx)
        model, effort = self.role_defaults(bundle, role)
        model, effort = ctx.model or model, ctx.effort or effort
        agent = bundle.agent_for(self.name, role)
        tools = role_tools(bundle.roles[role].get("deny_tools") or ())
        root = tree_root(ctx.cwd)
        spec = self.spec_of(bundle, role, ctx, model=model, effort=effort,
                            user_gemini_home=ctx.vendor_home or self.user_dir({}, ctx.home),
                            tree_files=root, log=str(d / "agy.log"), tools=tools)
        files = {f"{root}/hooks.json": hooks_json(ctx.cluster_bin),
                 f"{root}/agents/cluster-{role}.md": agent_file(role, agent.prompt, tools)}
        # what the host checks without trusting the tree (D81): the files' hashes (a sibling
        # host of the tree accepts them by these), the rule files now, and those the tree's
        # commit tracks (the host runs no git)
        base = os.path.dirname(root)
        spec["file_hashes"] = {p: host.sha256_text(t) for p, t in files.items()}
        spec["rule_baseline"] = host.rule_hashes(base, ctx.cwd, RULE_FILES)
        spec["tracked_rules"] = tracked(
            str(layout.clone_dir(ctx.cluster_id, Path(ctx.cluster_home)) / ".git"),
            ctx.branch, spec["rule_baseline"]) if ctx.cluster_id else []
        return hosted.HostedComposed(spec, [], {}, ctx.settings_path, host_dir=str(d),
                                     files=files)

    # -- turns

    def file_roots(self, spec: Mapping[str, Any]) -> tuple[str, ...]:
        root = spec.get("tree_files")
        return (str(root),) if root else ()

    def watched_roots(self, spec: Mapping[str, Any]) -> tuple[str, tuple[str, ...]] | None:
        root = spec.get("tree_files")
        return (os.path.dirname(str(root)), CUSTOMIZATION_ROOTS) if root else None

    def rule_files(self, spec: Mapping[str, Any]) -> tuple[str, ...]:
        return RULE_FILES

    def turn_argv(self, spec: Mapping[str, Any], vendor_session_id: str | None) -> list[str]:
        effort = spec.get("effort")
        if effort is not None and effort not in EFFORTS:
            raise ValueError(f"effort must be one of {', '.join(EFFORTS)}")
        return turn_argv(self.cli, role=str(spec["role"]), log=str(spec["log"]),
                         model=spec.get("model"), effort=effort,
                         conversation=vendor_session_id)

    def stdin_text(self, text: str) -> str:
        return json.dumps({"event": "user", "message": {"content": text}}) + "\n"

    def child_markers(self, d: Path, cwd: str | None = None) -> tuple[str, ...]:
        return (f" {LOG_FLAG} {d / 'agy.log'} ",)

    def turn_env(self, spec: Mapping[str, Any], base: Mapping[str, str]) -> dict[str, str]:
        """The host's environment, `AGY_CLI_DISABLE_AUTO_UPDATE`, and the session's identity:
        agy hands its environment to the hook command and to the shell"""
        env = {k: v for k, v in base.items() if not k.startswith("CLUSTER_")}
        env.update(NO_UPDATE)
        env.update({"CLUSTER_HOME": str(spec["cluster_home"]),
                    "CLUSTER_SESSION": str(spec["session_id"]),
                    "CLUSTER_ROLE": str(spec["role"]), "CLUSTER_BRANCH": str(spec["branch"]),
                    "CLUSTER_USER_HOME": str(spec["user_home"])})
        if spec.get("user_gemini_home"):
            env["CLUSTER_VENDOR_HOME"] = str(spec["user_gemini_home"])
        return env

    def parse_event(self, obj: Mapping[str, Any]) -> Iterable[hosted.Event]:
        return parse_event(obj)

    def turn_usage(self, total: Mapping[str, int], previous: Mapping[str, int] | None
                   ) -> dict[str, int] | None:
        return canonical_usage(turn_delta(total, previous))

    def reset_at(self, text: str, now: float) -> float | None:
        m = re.search(r"\|(\d{10})\b", text or "")
        return float(m.group(1)) if m else None

    def classify(self, text: str, returncode: int | None = None) -> Exception:
        from .. import sessions

        if returncode == 127:
            return sessions.CliMissing(text or "agy: command not found")
        if AUTH_TEXT.search(text or ""):
            return sessions.AuthFailed(text)
        if LIMIT_TEXT.search(text or ""):
            return sessions.UsageLimit(text)
        if CONFIG_TEXT.search(text or ""):
            return sessions.ConfigInvalid(text)
        return sessions.StartFailed(text or f"agy exited {returncode}")

    # -- hooks

    def selftest(self, cluster_bin: str, cluster_home: str, session: str, branch: str,
                 user_home: str, tree: str, default_branch: str
                 ) -> tuple[str, dict[str, tuple[str, int]]]:
        """The composed PreToolUse command with a worker's identity in its environment, fed
        agy payloads; its JSON decision read back as an exit code (allow 0, deny 2,
        anything else 3: agy would let it run)"""
        ident = {"CLUSTER_HOME": cluster_home, "CLUSTER_SESSION": session,
                 "CLUSTER_ROLE": "worker", "CLUSTER_BRANCH": branch,
                 "CLUSTER_USER_HOME": user_home,
                 "CLUSTER_VENDOR_HOME": self.user_dir({}, user_home) or ""}
        exports = "; ".join(f"export {k}={_q(v)}" for k, v in ident.items())
        command = (f"o=$({exports}; {hook_command(cluster_bin, 'PreToolUse')}); case \"$o\" in"
                   f" *'\"decision\":\"deny\"'*) exit 2;; *'\"decision\":\"allow\"'*) exit 0;;"
                   " esac; exit 3")
        base = {"hookEventName": "PreToolUse", "conversationId": "selftest", "cwd": tree,
                "workspacePaths": [tree], "stepIdx": 1}
        cases = {"allow": ({**base, "toolCall": {"name": SHELL_TOOL, "id": "selftest",
                                                 "args": {"CommandLine": "cat README.md"}}},
                           0),
                 "push_default": ({**base, "toolCall": {"name": SHELL_TOOL, "id": "selftest",
                                   "args": {"CommandLine": "git push origin HEAD:refs/heads/"
                                            f"{default_branch}"}}}, 2)}
        return command, {k: (json.dumps(p), code) for k, (p, code) in cases.items()}

    def hook_payload(self, raw: str, event: str | None = None) -> str | None:
        found = self.hook_payloads(raw, event)
        return found[0] if found and len(found) == 1 else None

    def hook_payloads(self, raw: str, event: str | None = None,
                      context: HookContext | None = None) -> list[str] | None:
        """The canonical payload of one agy hook call. None: unreadable. ValueError (refused,
        the reason named): no known event, a tool or a parameter the cluster does not know"""
        try:
            data = json.loads(raw)
        except ValueError:
            return None
        if not isinstance(data, dict):
            return None
        named = data.get("hookEventName")
        event = named if named is not None else event
        if event not in HOOK_EVENTS:
            raise ValueError(f"no hook event the cluster registers ({event!r}): refused")
        call = data.get("toolCall")
        if not isinstance(call, dict):
            raise ValueError("a hook call without its tool call: refused")
        base: dict[str, Any] = {"hook_event_name": event}
        if isinstance(data.get("conversationId"), str):
            base["session_id"] = data["conversationId"]
        if isinstance(data.get("cwd"), str):
            base["cwd"] = data["cwd"]
        if isinstance(call.get("id"), str):
            base["tool_use_id"] = call["id"]
        if event == "PostToolUse":
            base["tool_response"] = data.get("result") if data.get("result") is not None \
                else data.get("error")
        tool, tool_input = translate(call.get("name"), call.get("args"),
                                     pre=event == "PreToolUse")
        return [json.dumps({**base, "tool_name": tool, "tool_input": tool_input})]

    def hook_reply(self, reply: HookReply) -> HookReply:
        """Exit 0 always; stdout one JSON decision: allow, or deny with the refusal's text.
        A rewritten input (`updatedInput`) is refused as for Codex"""
        if reply.code == 0 and not _rewrites_input(reply.out):
            return HookReply(0, reply_json(ALLOW) + "\n", reply.err)
        reason = (reply.err.strip() or "cluster: refused")
        if reply.code == 0:
            reason = ("cluster: refused (malformed): a bundle step rewrote the call, which agy"
                      " cannot take; run the rewritten call yourself")
        return HookReply(0, reply_json(DENY, reason[:2000]) + "\n", reply.err)

    def not_pre_tool(self, raw: str, arg_event: str | None) -> bool:
        try:
            data = json.loads(raw)
            named = data.get("hookEventName") if isinstance(data, dict) else None
        except ValueError:
            named = None
        said = {e for e in (named, arg_event) if e is not None}
        return bool(said) and said <= {"PostToolUse"}


def _rewrites_input(out: str) -> bool:
    for line in out.splitlines():
        try:
            data = json.loads(line)
        except ValueError:
            continue
        specific = data.get("hookSpecificOutput") if isinstance(data, dict) else None
        if isinstance(specific, dict) and "updatedInput" in specific:
            return True
    return False


def translate(tool: Any, args: Any, *, pre: bool) -> tuple[str, dict[str, Any]]:
    """The canonical (tool, input) of one agy tool call. On a PreToolUse anything unknown
    raises ValueError (refused, the reason named); a PostToolUse (it cannot block) keeps an
    unknown tool under its own name"""
    if not isinstance(tool, str) or not tool:
        raise ValueError("a tool call without a name")
    data = args if isinstance(args, dict) else {}
    if not pre:
        return _known(tool, data) if tool in (SHELL_TOOL, *FILE_TOOLS) else (tool, {})
    if args is not None and not isinstance(args, dict):
        raise ValueError(f"{tool}: arguments that are not an object")
    return _known(tool, data)


def _known(tool: str, data: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    if tool == SHELL_TOOL:
        odd = sorted(set(data) - SHELL_KEYS)
        if odd:
            raise ValueError(f"run_command with parameters the cluster does not read: {odd}")
        command = data.get("CommandLine")
        if not isinstance(command, str):
            raise ValueError("run_command without a command line")
        if data.get("IsDaemon"):
            raise ValueError("run_command with IsDaemon: a process that outlives the turn")
        return "Bash", {"command": command}
    if tool in FILE_TOOLS:
        canonical, keys = FILE_TOOLS[tool]
        odd = sorted(set(data) - keys)
        if odd:
            raise ValueError(f"{tool} with parameters the cluster does not read: {odd}")
        path = data.get("Path")
        if not isinstance(path, str) or not path:
            raise ValueError(f"{tool} without a path")
        if canonical == "Read":
            return "Read", {"file_path": path}
        if canonical == "Write":
            return "Write", {"file_path": path, "content": str(data.get("Content") or "")}
        return "Edit", {"file_path": path, "old_string": str(data.get("Target") or ""),
                        "new_string": str(data.get("Replacement") or "")}
    if tool == TASK_TOOL:
        action = data.get("Action")
        if action not in TASK_ACTIONS:
            raise ValueError(f"manage_task {action!r} is refused (only {', '.join(TASK_ACTIONS)})")
        return tool, {}
    if tool in HARMLESS_TOOLS:
        return tool, {}
    raise ValueError(f"the agy tool {tool!r} is not one the cluster allows: refused")


VENDOR = Agy()
