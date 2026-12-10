# Vendors: the session CLI of an order

The decisions and their reasons are in [decisions/vendor-agnostic.md](decisions/vendor-agnostic.md).
`docs/design.md` stays the source of truth for the contract and the Claude behaviour; this document
specifies what the `vendor` option adds.

## 1. The option

An order names the CLI its sessions run on. Every session of the order (lead, workers, reviewers,
integrators) runs on that vendor. Today only `claude` (Claude Code, the default) can run; `codex`
and `agy` are known names that are refused until their adapters land. Nothing changes for an order
that names no vendor.

| Where | What |
|---|---|
| Order file (`docs/client.md`) | optional key `vendor` |
| `cluster push` | optional flag `--vendor <name>`; default `claude`; part of `args_hash` only when it is not `claude`, so a replay of an older push keeps its hash |
| Refusals at push | `unknown_vendor` (a name this install cannot run; for `codex` and `agy` the detail says "not available yet"); `bad_effort` (an `effort` the vendor does not take); a blank name is `bad_args` |
| `task new --effort`, a session's start | the effort is checked against the order's vendor (`bad_args`, as before) |
| `status`, `status --order`, `report --order`, UI | the order's `vendor`; each session's `vendor` |
| `cluster doctor` | per known vendor: whether this install can run it, its CLI, whether `PATH` has it and where; the `--version` line only for a vendor this install runs (scrubbed environment, 3 s timeout); `--no-vendors` leaves it out (`cluster upgrade`'s polls) |
| Store | schema version 2: `orders.vendor` and `sessions.vendor`, `TEXT NOT NULL DEFAULT 'claude'`; a version-1 store migrates in place |

The contract number stays 1: the flag is optional and its default is today's behaviour.

## 2. The interface

`src/cluster/vendors/__init__.py` holds the `Vendor` interface and the registry;
`src/cluster/vendors/claude.py` is today's behaviour behind it. The core picks the adapter by the
row's vendor (`vendors.of(row)`); teardown paths (stop, remove, untrust, an abandoned row's retry,
cleanup) use `vendors.for_teardown(row)`, which never raises: a row whose vendor this install
cannot run has nothing running here, so that step is skipped and the row still ends.

The interface holds only what the core calls and Claude does now:

| Member | Meaning | Claude |
|---|---|---|
| `name`, `cli` | registry name; the executable | `claude` |
| `efforts`, `check_model(m)` | what `effort` and `model` may be | `harness.EFFORTS`, `sessions.MODEL_NAME` |
| `available(env)`, `version(env)` | CLI on `PATH`; its version line (`doctor`) | `shutil.which`, `claude --version` |
| `compose(bundle, role, ctx)` | the session's settings file, launch flags and environment | `harness.compose` |
| `trust`, `untrust`, `ensure_trusted` | the CLI's trust store, passed as a neutral `trust_store` the adapter resolves (None: the CLI's default) | `trust.py`; the store is `~/.claude.json` |
| `start(name, composed, prompt, cwd, env)` | start a session; its short id | `claude --bg -n ...` |
| `resume(session_id, message, cwd, env, name, full)` | bare resume, or with the full launch set for a session the roster lost | `claude --bg --resume` |
| `settings_carried(short_id, settings_path, env)` | resume guard 2 | the saved `respawnFlags` |
| `stop`, `remove` | end and forget a session by short id | `claude stop`, `claude rm` |
| `roster(env)` | every session the CLI knows, as `roster.Row` | `claude agents --json --all` |
| `classify(text, rc)` | the start-failure error for the CLI's output | `sessions.classify` |

Claude's shapes stay the internal formats: the roster row, the hook payload and exit protocol, the
transcript. The Claude goldens (`tests/golden/launch-*.json`, `settings-*.json`) are unchanged.

## 3. Later phases

- Phase 2, agy: an adapter on agy's own long-lived mode (`agy acp`, or one `--input-format
  stream-json` process per session), with its hook translation and guards.
- Phase 3, Codex: an adapter on `codex app-server` / `codex queue`, with its hook translation and
  guards.
- Each adds to the interface only the members it needs, and registers its name.

## 4. agy

agy is not a registered vendor: `--vendor agy` is refused as not available yet, and nothing in
the supervisor starts an agy session. What is here runs and gates one agy session:
`src/cluster/vendors/agy.py` holds the session directory, the holder's start and stop, the tool
translation and the hook; `agy_holder.py` is the holder. The facts they rest on are in the
`ASSUMPTIONS` block of `agy.py` and in 4.4 (probed on agy 1.5.27).

### 4.1 One holder per session, on `agy acp`

agy has no daemon. `agy acp` is its long-lived mode: the Agent Client Protocol, JSON-RPC over
stdio. Each session has one holder process, `cluster agy-holder <dir>`, that runs one `agy acp` and
speaks ACP to it. Its directory `<dir>` is `<CLUSTER_HOME>/agy/<cluster_id>/<session_id>/`:
outside every tree, and inside the cluster home, which the guard refuses every session (reads and
writes; a session never needs its own gemini dir through a tool):

| File | What |
|---|---|
| `launch.json` | written by whoever starts the holder: identity, tree, model, effort, role prompt |
| `state.json` | written by the holder: pid, agy's process group and start time, conversation id, `busy`/`idle`/`stopped`, the failure, `pause_pending` |
| `lock` | flock held by the live holder, never passed to agy: the session's liveness |
| `inbox/` | one file per message for the session |
| `stop` | asks the holder to stop |
| `hooks.log` | per tool call the PreToolUse hook saw: its id, tool and the hook's decision |
| `gemini/` | agy's `--gemini-dir`: `config/hooks.json`, `antigravity-cli/settings.json`, agy's conversations |

The canonical transcript is `<CLUSTER_HOME>/agy/<cluster_id>/transcripts/<session_id>.jsonl`. It is
kept when the session is removed.

The holder:

- **Start.**
  - It takes the lock. If another holder holds it, it exits.
  - It refuses a tree where agy would load a customization root: `vendor_files_in_tree`.
    `agy.found_roots` looks exactly where agy 1.5.27 looks (4.4): the four roots `.agents`,
    `.agent`, `_agents`, `_agent` and the skill dirs `.claude/skills`, `.gemini/skills`,
    `.cursor/skills`, case-folded, in the tree and in each parent up to the repository root
    (the first directory holding `.git`; a worktree's own top level). Not below the top level:
    agy does not load `src/pkg/_agent`. It checks again before every prompt and at the end of
    every turn, since a tracked one can arrive by a checkout or a merge that no hook sees. A
    repository that tracks one cannot run on agy: there is no allowance; removing it and
    resuming the order is the way out.
  - It writes the hook and the permission rules into the gemini dir and keeps their hashes;
    before every prompt and at every turn's end they must be unchanged, else
    `agy_config_changed` (agy reloads them). Then it spawns `agy acp --gemini-dir
    <dir>/gemini --include-default-customizations=false` in the tree, in its own process
    group, with `AGY_CLI_DISABLE_AUTO_UPDATE=1`. agy gets no fd but its stdio: it passes
    the fds it inherits on to its tools' processes (4.4), so a tool could hold or release
    the lock. Before it spawns agy, the holder ends what is left of the previous holder's
    agy (below).
  - `initialize` must advertise `loadSession`. Then `session/new` with the role prompt in
    `_meta.antigravity.systemPrompt.append`, or `session/load` of the stored conversation with
    the same `_meta`. Then `session/set_config_option` for `mode` (`default`), `model` and
    `thought_level`, after every load too.
- **Messages.** Each inbox file becomes a `session/prompt`, sent at once, mid-turn too. agy
  injects it into the running turn and answers each prompt with its own usage. A file is taken
  (renamed) before it is prompted, read without following a link, and skipped unless regular.
- **Gate 2.** The holder answers every `session/request_permission` with the guard's decision,
  in-process (`agy.permission`), under the hook's deadline (8 s: past it, rejected). Only an
  explicit allow selects `allow_once`, and it holds for that turn, that call id and that tool.
  These all select `reject_once`: an unknown tool, an argument the cluster does not read,
  `IsDaemon`, `BypassSandbox`, an exception, a stopping holder, a call id from an earlier
  turn. A request without a call id, a tool name or options is answered `cancelled` and ends
  the session (`agy_malformed_request`).
- **Tool calls.** The update stream goes to the transcript. Each tool call is checked as its
  result arrives, by the per-turn check's rule (below): one that ran unguarded ends agy at once
  rather than at the turn's end. Each completed tool call runs the canonical PostToolUse
  in-process: hook activity, touched paths, mail. Mail it delivers is prompted, and agy
  injects it.
- **Turn end.** The last `session/prompt` response ends the turn:
  - the turn's usage goes to the transcript as one assistant entry (4.3);
  - the per-turn check runs. Every tool call agy reported, whatever its status, must have had
    the holder's allow of that turn, id and tool (else `agy_unguarded_tool_call`) and a hook
    entry of that turn, id and tool (else `agy_hook_missing`). A sub-agent's call id is
    `<conversation>:<id>` over ACP and `<id>` in the hook payload; both match. A call id agy
    used in an earlier turn is `agy_tool_call_reused`. Exempt are only the calls a gate is
    known to have stopped: status `failed`, not allowed, and either the holder rejected its
    permission request and the `rawOutput` is agy's reject text (`permission
    check failed for <tool> ...: user denied permission for ...`), or the cluster's hook denied
    it (the hook's own `deny` in `hooks.log`) and the `rawOutput` starts with agy's hook-denied
    text, `tool call denied by pre-tool hook: `. A call that ran has a structured `{output,
    exit_code}`; a rejected or denied call that reports having run fails the check. A prompt
    answered with an error is `agy_turn_failed`;
  - the roots and the config files are checked again;
  - then the canonical Stop hook runs, unless the turn failed or the holder is stopping.
- **A failure.** Any failed check (a turn's end, a call as it arrives, a late call, a
  malformed request, a root, a config file), wherever it happens and whether the holder is
  stopping or not, goes through one path:
  1. `record_failure` writes it to `state.json`. The first failure of a holder is kept; later
     ones are listed after it and never replace it.
  2. agy's process group is killed at once.
  3. The order is paused, with a `guard_refused` event. A pause that fails (a busy store) is
     retried for 30 s, then left as `pause_pending` in `state.json` for the supervisor; it
     never changes the recorded failure.
- **Residual, between a call and its check.** A call that runs unguarded (the hook dead, a
  tool of no permission kind) has run by the time its result arrives; agy is killed then, so
  nothing after it in the turn runs. Calls agy runs in parallel with it may complete too.
- **After the turn.** A shell call runs in the background once it outlasts its
  `WaitMsBeforeAsync` (agy sets 5000 or 10000 ms on every call, so the cluster cannot refuse
  the argument). Its end then arrives with no turn running. The holder records it, runs
  PostToolUse for it and holds it to the same check; an unaccounted call pauses the order.
  Updates during `session/load` are the conversation's replay and are skipped.
- **Stop.** `session/cancel`, then up to 5 s for the turn to end. Close agy's stdin, then up to
  5 s. SIGTERM to agy, then up to 5 s. Last, SIGKILL to agy's process group. The status ends
  `stopped` whatever happened on the way (a cancel to an agy that is gone included).
- **agy exits.** A turn that was running is checked over what agy reported so far; its verdict
  is recorded first. agy's exit alone is `agy_exited`: a session failure, which the supervisor
  treats as a crashed Claude session (the next resume starts a new holder, which loads the
  conversation, within the role's respawns).
- **The holder dies (SIGKILL).** The lock is free and agy may still run, with its async
  commands. The holder records agy's process group and its leader's start time in one write
  at spawn, before agy gets any request; a start time it cannot read ends that agy at once
  (`agy_unrecorded`). `stop_holder`, and every new holder before it spawns agy, end that
  group: SIGTERM, up to 5 s, SIGKILL, up to 5 s, until no member is left. A new holder whose
  old group does not empty does not start agy (`agy_still_running`, which pauses the order).
  So no second agy runs on one gemini dir, and the old agy's late completions never arrive
  unchecked. A group id is a pid, and is not reused while the group has a member. A group is
  left alone only when both start times are known and differ (its leader is another
  process); a live group whose leader's start time is not known is taken as the old agy. A command agy ran that left its process
  group (`setsid`, a daemon) is not in it and is not cleaned up.

The holder reads `ps` once per check of a recorded group (its leader's start time), signals
no process outside agy's process group, and never restarts agy itself.

### 4.2 The two gates

| Gate | Where | Answers |
|---|---|---|
| 1. The hook | `<gemini>/config/hooks.json`, PreToolUse, matcher `*`: `cluster agy-hook <identity> --dir <dir>` under `/bin/sh` | `deny` with the guard's reason, or `force_ask`; never allow. The wrapper prints a deny when `cluster agy-hook` prints no decision |
| 2. The permission request | the holder, `agy.permission` | `allow_once` only on the guard's explicit allow; `reject_once` otherwise |

`force_ask` makes agy ask permission for every call the hook lets through. So every call that
runs was allowed twice by the same guard. agy fails open when the hook fails (exit code, timeout,
bad output). The wrapper passes exactly one line, a `deny` or a `force_ask`; anything else (no
output, an allow, a second line) becomes its deny. The permission rules in
`antigravity-cli/settings.json` ask for every action (`read_file(*)`, `write_file(*)`,
`command(*)`, `read_url(*)`, `execute_url(*)`, `mcp(*)`), so some tools still ask with no hook.
What fails closed when the hook does not run:

| Tool kind | Without a working hook |
|---|---|
| `run_command`, `write_file`, `edit_file` | asks; gate 2 decides: fail-closed |
| `read_file` outside the workspace | asks (ask rule); gate 2 decides: fail-closed |
| `read_file` inside the workspace | runs unasked; checked as its result arrives: agy is killed and the order paused |
| `search_web` and every other tool (web, browser, MCP, sub-agents, `send_message`, `manage_task`) | runs unasked (seen for `search_web`); checked as its result arrives: agy is killed and the order paused |
| any call agy fails by itself (no permission request, no hook entry) | no gate's evidence that it did not run: flagged as unguarded, agy killed and the order paused. With the hook dead this pauses even a call that did nothing; a dead hook is abnormal and pauses anyway |

A session cannot stop the hook itself: signals to processes the guard cannot name (`pkill`,
`killall`, `kill` of a group, of `$PPID` or of a computed pid) are refused for every session by
the guard (`signal_sender`, in the guard follow-up of #65).

With the hook working, the hook denies every tool by name except the shell, the file tools,
`manage_task` (`list`, `status`, `kill`) and `update_steps`.

### 4.3 Usage and the transcript

agy's `session/prompt` response carries the turn's usage: `inputTokens` (not cached),
`outputTokens` (thought tokens included), `cachedReadTokens`, `cachedWriteTokens`,
`thoughtTokens`, `totalTokens`. The holder sums the responses of one turn; a mid-turn prompt is
answered separately, with its own usage. It writes one assistant entry in Claude's transcript
shape: `input_tokens`, `output_tokens`, `cache_read_input_tokens`,
`cache_creation_input_tokens`. `transcript.usage` reads it as it reads Claude's. Nothing is
cumulative.

### 4.4 Facts the holder rests on (agy 1.5.27)

Each was seen on the real `agy` 1.5.27, on the user's login, with a scratch `--gemini-dir`
(smoke: `scripts/probes/vendor_smoke.py agy`, in PR 2b, runs 2 and 3; probe: a one-off script
of this phase, its output kept with the PR's evidence).

| Fact | Seen in |
|---|---|
| `session/update` `tool_call` / `tool_call_update` carry `toolCallId`, `name`, `status`, `rawInput` | smoke (`acp.jsonl`) |
| `rawInput` is the hook payload's `toolCall.args` (`run_command`: `CommandLine`, `WaitMsBeforeAsync`, `toolSummary`; `write_file`: `Path`, `Content`) | smoke (`hook-log.jsonl` against `acp.jsonl`) |
| A call that ran has a structured `rawOutput` `{output, exit_code}`; one the hook denied is `failed` with `tool call denied by pre-tool hook: <reason>`; one whose permission was rejected is `failed` with `permission check failed for <tool> "<path>": user denied permission for <tool>(...)` | smoke |
| `session/new` `_meta.antigravity.systemPrompt.append` reaches the model | smoke |
| `session/set_config_option` takes `mode`, `model`, `thought_level` (`low`, `medium`, `high`) | smoke |
| The customization roots agy loads for a session whose cwd is a git worktree: `<tree>/.agents/skills` and `<tree>/_agents/skills` were loaded; `sub/.agents/skills`, a parent of the worktree's `.agents/skills`, `~/.agents/skills`, and `<tree>/.claude/skills`, `.gemini/skills`, `.cursor/skills` were not, with `--include-default-customizations` true or false. The binary's own docs: roots are looked for "between the current working directory and the project root" (the first directory with `.git`) | probe, no model turn (skills are listed in `available_commands_update` after `session/new`) |
| `.agents/rules/*.md` and `.agents/workflows/*.md` in that tree were not loaded (one model turn) | probe |
| A tool's process inherits the fds agy inherited: with fd 9 passed to `agy acp`, the `run_command` shell (zsh) had fd 9 open on the same file (one model turn) | probe |
