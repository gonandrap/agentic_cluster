# Vendors: sessions on Claude Code, Codex and Antigravity

Status: design for the build on branch `worktree-vendor-agnostic`. The decisions and their reasons
are in [decisions/2026-12-07-vendor-agnostic.md](decisions/2026-12-07-vendor-agnostic.md).
`docs/design.md` stays the source of truth for the contract and the Claude behaviour; this document
specifies what changes.

## 1. Goal

An order names the CLI its sessions run on: `claude` (Claude Code, the default), `codex` (OpenAI
Codex CLI) or `agy` (Google Antigravity CLI). Every session of the order (lead, workers, reviewers,
integrators) runs on that vendor. Nothing changes for an order that does not name one.

## 2. The interface

| Where | Change |
|---|---|
| Order file (`docs/client.md`) | optional key `vendor = "claude" \| "codex" \| "agy"` |
| `cluster push` | optional flag `--vendor <name>`; default `claude`; part of `args_hash` only when given, so a replay of an old push keeps its hash |
| Refusals at push | `unknown_vendor` (not a registered vendor); `bad_effort` (the effort is not one the vendor takes) |
| `status`, `status --order`, UI snapshot | the order's `vendor`; each session's `vendor` |
| `cluster doctor` | per registered vendor: CLI found on `PATH`, its `--version` line |
| Store | schema version 2: `orders.vendor` and `sessions.vendor`, `TEXT NOT NULL DEFAULT 'claude'` |

`model` and `effort` keep their meaning and are interpreted by the vendor. With no `model`, the
bundle's per-vendor role model is used, else the CLI's own default. The contract number stays 1:
the flag is optional and its default is today's behaviour (decision D3).

## 3. Architecture

Today's Claude shapes are the **canonical internal formats**: the roster row (`roster.RosterRow`),
the hook payload (`hook_event_name`, `tool_name`, `tool_input`, `tool_use_id`, `session_id`,
`transcript_path`), the hook exit protocol (0 allow, 2 refuse), and the transcript JSONL that
`transcript.usage` reads. A vendor adapter translates at the edge, so `guards.py`, `hook.py`'s
decisions, the supervisor, the merge queue and telemetry stay vendor-neutral and keep their tests.

```
src/cluster/vendors/__init__.py   Vendor protocol, registry: get(name), names()
src/cluster/vendors/claude.py     today's behaviour, moved behind the protocol (no change)
src/cluster/vendors/hosted.py     shared base for CLIs with no daemon: drives the session host
src/cluster/vendors/codex.py      argv, per-session CODEX_HOME, stream and hook translation
src/cluster/vendors/agy.py        argv, .agents files, stream and hook translation
src/cluster/host.py               `cluster host run`: the session host process (internal verb)
```

### 3.1 The `Vendor` protocol

| Member | Meaning | Claude today |
|---|---|---|
| `name`, `cli` | registry name; the executable | `claude` |
| `efforts`, `check_model(m)` | what `effort` and `model` may be | `harness.EFFORTS`, `sessions.MODEL_NAME` |
| `background_wait` | a background shell command ending wakes the session | true |
| `mid_turn_mail` | PostToolUse output reaches the model mid-turn | true |
| `available(env)`, `version(env)` | CLI on `PATH`; its version line | `shutil.which` |
| `compose(bundle, role, ctx)` | the session's files, launch arguments and environment | `harness.compose` |
| `prepare_tree(tree, bundle, roles)` | files the CLI reads from the working tree | `harness.install_agents` |
| `tree_excludes()` | paths kept out of commits (`.git/info/exclude`) | `.claude/agents/cluster-*` |
| `trust(dirs)`, `untrust`, `ensure_trusted` | the CLI's trust store | `trust.py` |
| `self_restarts`, `host_between_turns` | the CLI restarts a dead session itself; a live process between turns is an idle host (D31) | true, false |
| `start(ref, composed, prompt, cwd, env)` | start a session; returns its vendor session id and short id | `claude --bg -n ...` |
| `resume(ref, vendor_sid, message, cwd, env, full)` | deliver a message to an idle session, or restart a stopped one (`full`: the composed session) | `claude --bg --resume` |
| `stop(ref, short, env, wait)`, `remove(ref, short, env)` | end the process; forget the session | `claude stop`, `claude rm` |
| `roster(home, env)` | the live sessions, as `roster.Row`s (the row contract: `roster.py`, D29) | `claude agents --json --all` |
| `classify(text, rc)` | start-failure code: `cli_missing`, `auth_failed`, `usage_limit`, ... | `sessions.classify` |
| `hook_payloads(raw)` | vendor hook stdin to canonical payloads (several for a multi-file patch, D38); `None` or `ValueError` refuses | identity |
| `hook_reply(decision)` | canonical decision to the vendor's stdout and exit code | identity |
| `agent_type(given, env)` | the role the role check compares | the payload's `agent_type` |
| `role_defaults(bundle, role)` | model and effort when the order and task name none | the role's |
| `selftest(...)` | the composed PreToolUse command and its allow / refuse cases | the settings hook |
| `guarded_paths(home)`, `child_programs` | config and transcript paths sessions may not touch; CLIs they may not run | `~/.claude`, `claude` |

`Ref` is `(home, session_id, cluster_id, name)`, built by `sessions.ref_of` (D28).

`sessions.py` picks the adapter from `sessions.vendor`. `roster.read` merges the rosters of the
vendors that have live or recent sessions in the store, so a machine without `claude` runs a
`codex` order.

### 3.2 The session host

Codex and `agy` have no background daemon: a headless run is one process per turn. The cluster
gives them one: `cluster host run`, a detached process per session (own process group, started by
the supervisor, survives the supervisor like the Claude daemon does).

- State: `$CLUSTER_HOME/clusters/<cid>/hosts/<session_id>/` holds `state.json` (pid, status
  `busy|idle`, vendor session id, name, cwd, started_at; replaced atomically), `inbox/` (one file
  per message, taken in name order), `transcript.jsonl` (canonical format, written by the host),
  `stream.jsonl` (the CLI's raw event stream, for debugging) and `host.log`.
- Loop: take the next message; run one CLI turn (`start` argv for the first, `resume` argv after);
  read the CLI's JSON event stream; record the vendor session id from its first event; append
  canonical transcript entries with usage; at the turn's end run the canonical `Stop` (or
  `StopFailure`) path, exactly what the Claude hook does; go `idle`; wait for the inbox.
- `start`: write the first message, spawn the host. `resume` with a live host: write a message
  file (the canonical "bare resume"). `resume` with no host: spawn a host that resumes the vendor
  session id (the canonical "full resume"). `stop`: SIGTERM the host's process group, SIGKILL
  after a grace period. `remove`: delete the host directory. `roster`: one `RosterRow` per host
  directory, `pid` present only while the host process lives.
- A crashed host is not restarted by anything but the supervisor: reconcile's existing path for
  a session with no pid resumes it, with no restart window (`self_restarts` false, D31). A
  resume of an idle host does not stop it first (`host_between_turns`).
- Liveness: the host leads its own process group, and a pid counts as the host only while
  `getpgid(pid) == pid` (D30). `remove` keeps `transcript.jsonl` and leaves a `REMOVED` marker
  (D37).
- Failure in a turn: the adapter maps the stream's error or the CLI's stderr to `usage_limit`
  (with the reset time when the text has one) or `auth_failed`; the host writes the canonical
  transcript entry that `sessions.turn_usage_limit` reads and reports `StopFailure`, so the order
  pauses the same way.

### 3.3 Hooks and guards

All three CLIs run a command before each tool call. `cluster hook` gains `--vendor`; it translates
the stdin payload to the canonical one, runs today's logic, and translates the reply.

| | Claude | Codex | agy |
|---|---|---|---|
| Registered in | `--settings` file | `hooks.json` in the session's `CODEX_HOME` | `<tree>/.agents/hooks.json` |
| Events | PreToolUse, PostToolUse, Stop, StopFailure | PreToolUse, PostToolUse (turn end comes from the host) | PreToolUse, PostToolUse (turn end comes from the host) |
| Refusal | exit 2 | exit 2 | exit 0 and `{"decision":"deny","reason":...}` |
| On hook crash or timeout | wrapper turns it into exit 2 | wrapper turns a crash into exit 2; **a timeout lets the call run** | wrapper prints a deny; **a timeout lets the call run** |
| Identity | flags in the command | flags in the command | the host's environment (`CLUSTER_SESSION`...), else the conversation id looked up in the store, else refused |
| Tool names | canonical | shell tools (`shell`, `exec_command`, ...) to `Bash`; `apply_patch` to one `Write` (`Add File`) or `Edit` per patch header path (D38); `view_image` to `Read`; `mcp__*` | `run_command` to `Bash`; `view_file` to `Read`; `write_to_file`, `replace_file_content`, `multi_replace_file_content`, `sed_file`, `notebook_edit` to `Write`/`Edit`; `call_mcp_tool` to `mcp__*` |

**Unmapped tools are refused** for Codex and `agy`, except a short per-vendor list of tools that
neither write nor run anything (plan and todo tools, read-only search inside the tree). Sub-agent
tools (`spawn_agent`, `invoke_subagent`), browser tools and web tools are refused. A payload the
adapter cannot read (an `apply_patch` with no parseable path) is refused.

`guards.py` additionally protects, for every order whatever its vendor: `.codex/`, `.agents/`,
`AGENTS.override.md` (written); `~/.codex`, `~/.gemini` and the user's resolved Codex home
(named on the hook command, D45), guarded as `~/.claude` is: never written, read except their
transcripts (`sessions`, `archived_sessions`) and the login (`auth.json`) (D46); the session
host directories (no read, no write); and refuses `codex` and `agy` as child programs, as it
refuses `claude`. A Codex shell call is a patch only when it is wholly one `apply_patch` (D44).

### 3.4 Per-vendor composition

**Codex.** `CODEX_HOME=$CLUSTER_HOME/clusters/<cid>/hosts/<session_id>/codex-home`, holding:
`config.toml` (model, `model_reasoning_effort`, `approval_policy = "never"`, `sandbox_mode`,
`developer_instructions` = the role prompt, `[projects."<cwd>"] trust_level = "trusted"`,
`history.persistence = "none"`, memories, sub-agents, apps, plugins, web search and the update
check off, `shell_environment_policy.set` with the `CLUSTER_*` names), `hooks.json`, and
`auth.json` as a symlink to the user's (`$CODEX_HOME` or `~/.codex`) unless `CODEX_API_KEY` is set.
Turns: `codex exec -C <cwd> --skip-git-repo-check --json --dangerously-bypass-hook-trust -`
(prompt on stdin), then `codex exec -C <cwd> --skip-git-repo-check resume <thread_id> --json ...
-`. No `-m`: the model and effort are in `config.toml` (D35). Session id:
`thread.started.thread_id`. Usage: `turn.completed.usage`. Default sandbox: `workspace-write`
with network on and the cluster home writable (the store and the clone's `.git`, D36); the
bundle can set it.

**agy.** No home relocation exists, so it runs on the user's `~/.gemini` login. The tree gets
`.agents/agents/cluster-<role>.md` (the role prompt) and `.agents/hooks.json`, both excluded from
commits. Turns: `agy -p <message> --agent cluster-<role> --output-format stream-json --model <m>
--effort <e> --settings <json>` in the tree, then the same with `--conversation <id>`. The
settings JSON sets `toolPermission: "always-proceed"`, `trustedWorkspaces` and `permissions.deny`.
`AGY_CLI_DISABLE_AUTO_UPDATE=1` always. Session id: the `init` event's `conversation_id`. Usage:
the `result` event's cumulative `usage`, turned into per-turn deltas.

**Bundle.** The manifest gains an optional `vendors` table: `vendors.<name>.roles.<role>.{model,
effort, agent}` and vendor options (`vendors.codex.sandbox`, `vendors.agy.tool_permission`).
Top-level keys keep their Claude meaning. `agent` names a role prompt for that vendor; the default
bundle ships variants only where the text must differ (the lead's wait instruction, the paths
named under "Never").

### 3.5 Wake and mail

- `background_wait` false: the lead is told to end its turn instead of starting `cluster wait`;
  the supervisor's existing fallback (a lead event unread while the lead is idle goes by guarded
  resume) runs with no delay for such a vendor, at the next tick.
- `mid_turn_mail` false: mail for a working session waits for its turn end, then goes by resume.
  Codex and `agy` are both false until a real-CLI probe shows Codex's PostToolUse
  `additionalContext` reaching the model (D34).
- The Codex lead's prompt says to end the turn and, once woken, run `cluster wait --timeout 10`
  once (D41): the wake message is Claude's `LEAD_ITEMS`.

## 4. What is weaker on Codex and agy (design 6 addendum)

- A hook that times out lets the tool call run on both. The wrapper removes every other
  fail-open path. The pre-push hooks and the supervisor as sole merger hold as before.
- `agy` loads the user's global rules, hooks and memory (`~/.gemini`): `user_memory: exclude` is
  not enforced for it. Sessions in one tree share `.agents/hooks.json`.
- Codex: a login kept in `auth.json` is shared through a symlink; a token refresh may replace the
  link with a file, after which that session's login can go stale (`auth_failed` pauses the order).
  `CODEX_API_KEY` avoids it.
- Hosted web search (Codex) is switched off because no hook sees it.
- Usage is per turn, not per API call: `api_calls` counts turns, and the wake rule of 3.5 is not
  measured for these vendors.

## 5. Verification state

- Claude: unchanged behaviour, covered by the existing suite.
- `agy` 1.5.25: start, resume, stream events, hook payloads and the deny reply were probed on the
  real CLI (2026-12-07). Not probed: the stop signal's result, the sandbox, trust for a directory
  outside `trustedWorkspaces`.
- Codex: **not installed on the build machine**. The adapter follows the documentation and source
  of rust-v0.174.0 and is tested against a fake. Before a real order: run
  `scripts/probes/vendor_smoke.py codex` and read its report.

## 6. Build phases

1. Plumbing: the `vendor` option end to end, schema 2, the registry, the Claude adapter behind the
   protocol with no behaviour change. Non-Claude names are refused until their adapter lands.
2. The session host, the hosted base, hook translation, the Codex adapter, a fake `codex`.
3. The `agy` adapter, a fake `agy`, a smoke run on the real CLI.
4. Doctor, docs (`design.md`, `client.md`, README), examples. (The guards for vendor paths
   came in phase 2, with Codex enabled: D42.)

Each phase: one subagent implements, a second tests it independently, a third reviews the diff;
findings are fixed before the next phase starts.
