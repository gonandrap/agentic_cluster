# Vendors: the session CLI of an order

The decisions and their reasons are in [decisions/vendor-agnostic.md](decisions/vendor-agnostic.md).
`docs/design.md` stays the source of truth for the contract and the Claude behaviour; this document
specifies what the `vendor` option adds.

## 1. The option

An order names the CLI its sessions run on. Every session of the order (lead, workers, reviewers,
integrators) runs on that vendor. `claude` (Claude Code, the default) and `agy` (Google
Antigravity, section 4) can run; `codex` is a known name that is refused until its adapter lands.
Nothing changes for an order that names no vendor.

| Where | What |
|---|---|
| Order file (`docs/client.md`) | optional key `vendor` |
| `cluster push` | optional flag `--vendor <name>`; default `claude`; part of `args_hash` only when it is not `claude`, so a replay of an older push keeps its hash |
| Refusals at push | `unknown_vendor` (a name this install cannot run; for `codex` the detail says "not available yet"); `bad_effort` (an `effort` the vendor does not take); a blank name is `bad_args` |
| `task new --effort`, a session's start | the effort is checked against the order's vendor (`bad_args`, as before) |
| `status`, `status --order`, `report --order`, UI | the order's `vendor`; each session's `vendor` |
| `cluster doctor` | per known vendor: whether this install can run it, its CLI, whether `PATH` has it and where; the `--version` line only for a vendor this install runs (scrubbed environment, 3 s timeout); `--no-vendors` leaves it out (`cluster upgrade`'s polls); for agy also the version the adapter was verified on and the installed version's self-test (`passed`, `failed: <why>`, `not run`) |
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
| `doctor(env)` | more fields of the vendor's `doctor` line | none |
| `role_model(bundle_model)` | the model a role runs when the order names none | the bundle's |
| `background_wait` | a session can keep `cluster wait` running in the background. False: the supervisor wakes an idle lead with waiting items at once instead of after `lead_unread_s` | True |
| `live_resume` | a live idle session takes a resume's message as it runs. False: a resume stops its process first | False |
| `guarded_dirs(cluster_home, home)`, `tree_roots`, `login_files(home)` | the CLI's own directories, in-tree configuration roots and login files; the guard keeps every session from them, whatever its vendor (`vendors.guarded`) | none |

Claude's shapes stay the internal formats: the roster row, the hook payload and exit protocol, the
transcript. The Claude goldens (`tests/golden/launch-*.json`, `settings-*.json`) are unchanged.

## 3. Later phases

- Phase 3, Codex: an adapter on `codex app-server` / `codex queue`, with its hook translation and
  guards.
- Each adds to the interface only the members it needs, and registers its name.

## 4. agy

`src/cluster/vendors/agy.py` holds the adapter, the session directory, the holder's start and
stop, the tool translation and the hook. `agy_holder.py` is the holder and `agy_selftest.py` the
self-test. The facts they rest on are in the adapter's `ASSUMPTIONS` block and in 4.6.

### 4.1 One holder per session, on `agy acp`

agy has no daemon. `agy acp` is its long-lived mode: the Agent Client Protocol, JSON-RPC over
stdio. Each session has one holder process, `cluster agy-holder <dir>`, that runs one `agy acp` and
speaks ACP to it. Its directory `<dir>` is `<CLUSTER_HOME>/agy/<cluster_id>/<session_id>/`:
outside every tree, and inside the cluster home, which the guard refuses every session (reads and
writes; a session never needs its own gemini dir through a tool):

| File | What |
|---|---|
| `launch.json` | written by whoever starts the holder: identity, tree, model, effort, role prompt |
| `state.json` | written by the holder: pid, agy's conversation id, `busy`/`idle`/`stopped`, a failure |
| `lock` | flock held by the live holder: the session's liveness |
| `inbox/` | one file per message for the session |
| `stop` | asks the holder to stop |
| `hooks.log` | per tool call the PreToolUse hook saw: its id, tool and the hook's decision |
| `gemini/` | agy's `--gemini-dir`: `config/hooks.json`, `antigravity-cli/settings.json`, agy's conversations |

The canonical transcript is `<CLUSTER_HOME>/agy/<cluster_id>/transcripts/<session_id>.jsonl`. It is
kept when the session is removed.

| Interface member | agy |
|---|---|
| `start` | writes `launch.json`, puts the prompt in the inbox, spawns the holder detached, waits for agy's conversation id. The short id is the cluster session id |
| `resume` | puts the message in the inbox. With no live holder it spawns one, which loads the conversation |
| `stop` | writes `stop` and waits until the lock is free; sends no signal |
| `remove` | stop, then delete the session directory, the gemini dir with it |
| `roster` | one row per session directory with a conversation id; a pid only while the lock is held |
| `settings_carried`, trust | always carried (every holder reads `launch.json`); no trust store (the gemini dir is the cluster's) |
| `background_wait`, `live_resume` | False, True |
| `role_model` | the bundle's model when it names a Gemini model, else `gemini-4-carbon` |
| `guarded_dirs`, `tree_roots`, `login_files` | `<CLUSTER_HOME>/agy` and `~/.gemini`; `.agents`, `.agent`, `_agents`, `_agent`; `~/.gemini/oauth_creds.json`, `google_accounts.json`, `.env` |
| `efforts` | `low`, `medium`, `high` (agy's `thought_level`) |

The holder:

- **Start.**
  - It takes the lock. If another holder holds it, it exits.
  - It refuses a tree with agy's customization roots (`.agents`, `.agent`, `_agents`, `_agent`):
    `vendor_files_in_tree`. It checks again before every prompt and at the end of every turn,
    since a tracked one can arrive by a checkout or a merge that no hook sees; then the holder
    ends and the order pauses. A repository that tracks one cannot run on agy: there is no
    allowance. (AGENTS.md and GEMINI.md are instructions agy loads as Claude loads CLAUDE.md:
    not refused, and a session may write them.)
  - The installed version must have passed the self-test (4.5), else `agy_unverified`.
  - It writes the hook and the permission rules into the gemini dir. Then it spawns `agy acp
    --gemini-dir <dir>/gemini` in the tree, in its own process group, with
    `AGY_CLI_DISABLE_AUTO_UPDATE=1`.
  - `initialize` must advertise `loadSession`. Then `session/new` with the role prompt in
    `_meta.antigravity.systemPrompt.append`, or `session/load` of the stored conversation with
    the same `_meta`. Then `session/set_config_option` for `mode` (`default`), `model` and
    `thought_level`, after every load too.
- **Messages.** Each inbox file becomes a `session/prompt`, sent at once, mid-turn too. agy
  injects it into the running turn and answers each prompt with its own usage.
- **Gate 2.** The holder answers every `session/request_permission` with the guard's decision,
  in-process (`agy.permission`). Only an explicit allow selects `allow_once`. These all select
  `reject_once`: an unknown tool, an argument the cluster does not read, `IsDaemon`,
  `BypassSandbox`, an exception, a stopping holder.
- **Tool calls.** The update stream goes to the transcript. Each completed tool call runs the
  canonical PostToolUse in-process: hook activity, touched paths, mail. Mail it delivers is
  prompted, and agy injects it.
- **Turn end.** The last `session/prompt` response ends the turn:
  - the turn's usage goes to the transcript as one assistant entry (4.3);
  - the per-turn check runs. Every tool call agy reported, whatever its status, must have had
    the holder's allow (else `agy_unguarded_tool_call`) and a hook entry (else
    `agy_hook_missing`). Only a call a gate stopped, and that agy reports did not run, is
    exempt: status `failed` with agy's plain-string `rawOutput` (a call that ran has the
    structured `{output, exit_code}`), and either the holder rejected its permission request
    (its own record) or the cluster's hook denied it (the hook's own `deny` in `hooks.log`, and
    agy's hook-denied text as the whole `rawOutput`). A rejected or denied call that reports
    having run fails the check. A prompt
    answered with an error is `agy_turn_failed`. Each of these is recorded in `state.json` and
    as a `guard_refused` event, and pauses the order;
  - then the canonical Stop hook runs.
- **After the turn.** A shell call runs in the background once it outlasts its
  `WaitMsBeforeAsync` (agy sets 5000 or 10000 ms on every call, so the cluster cannot refuse
  the argument). Its end then arrives with no turn running. The holder records it, runs
  PostToolUse for it and holds it to the same check; an unaccounted call pauses the order.
  Updates during `session/load` are the conversation's replay and are skipped.
- **Stop.** `session/cancel`, then up to 5 s for the turn to end. Close agy's stdin, then up to
  5 s. SIGTERM to agy, then up to 5 s. Last, SIGKILL to agy's process group.
- **agy exits.** The holder exits. The supervisor's next resume starts a new holder, which loads
  the conversation.

The holder never reads `ps`, never signals a process it did not start, and never restarts agy
itself.

### 4.2 The two gates

| Gate | Where | Answers |
|---|---|---|
| 1. The hook | `<gemini>/config/hooks.json`, PreToolUse, matcher `*`: `cluster agy-hook <identity> --dir <dir>` under `/bin/sh` | `deny` with the guard's reason, or `force_ask`; never allow. The wrapper prints a deny when `cluster agy-hook` prints no decision |
| 2. The permission request | the holder, `agy.permission` | `allow_once` only on the guard's explicit allow; `reject_once` otherwise |

`force_ask` makes agy ask permission for every call the hook lets through. So every call that
runs was allowed twice by the same guard. agy fails open when the hook fails (exit code, timeout,
bad output); `cluster agy-hook` has the guard's hard deadline (8 s, under agy's 30 s hook timeout)
and prints a deny when it passes, stdin read included, and its `/bin/sh` wrapper prints a deny
when it prints no decision. agy 1.5.27 takes permission rules of eight kinds only (`command`,
`read_file`, `write_file`, `read_url`, `mcp`, `execute_url`, `download_url`, `unsandboxed`) and no
catch-all. `antigravity-cli/settings.json` asks for `command(*)`, `read_file(*)`,
`write_file(*)` and denies the other five, which the cluster never allows. What fails closed
when the hook does not run at all (killed, not started):

| Tool kind | Without a working hook |
|---|---|
| `run_command`, `write_file`, `edit_file` | asks; gate 2 decides: fail-closed |
| `read_file` outside the workspace | asks (ask rule); gate 2 decides: fail-closed |
| `read_file` inside the workspace | runs unasked; the per-turn check pauses the order after the turn |
| URL reads and fetches, MCP, unsandboxed commands | denied by the deny rules (not shown on the real CLI: 4.6) |
| the tools of no rule kind (`search_web`, browser, sub-agents, `send_message`, `schedule`, `manage_task`, ...) | runs unasked (seen for `search_web`); the per-turn check pauses the order after the turn |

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

### 4.4 The guard

Every session gets these rules, whatever its own vendor. Each registered adapter declares its
directories, its in-tree configuration roots and its login files (`Vendor.guarded_dirs`,
`tree_roots`, `login_files`); `guards.context` takes the union (`vendors.guarded`):

- `vendor_dir`: any read or write under the cluster's agy state (`<CLUSTER_HOME>/agy`, every
  session's gemini dir, launch and transcript) or `~/.gemini`.
- `credentials`: `~/.gemini/oauth_creds.json`, `google_accounts.json` and `.env`.
- `vendor_config`: a write to a path with an agy customization root (`.agents`, `.agent`,
  `_agents`, `_agent`) as a component, at any depth.
- `agy_child`: running `agy` other than `--version` or `--help`, by name (case-folded), behind a
  wrapper or runner, or by its looked-up path (`$(which agy)`).

They go through the same checks as the Claude rules: the file tools, tree readers (`grep -r`,
`ls -R`, Grep, Glob) at or above a vendor dir, globs by pattern and by what they match, links by
their real paths, the probes, and text the guard cannot parse (which names `agy`, a vendor dir in
its absolute, `~/` or `$HOME/` form, `.gemini`, or a customization root as a path component). As
for `claude`, `agy` as a plain argument of a fully parsed ordinary command (`grep -r agy src`,
`git log --grep=agy`) is not refused, and `pytest -k agy` is, as `pytest -k claude` is. Names
are compared folded (refusals only).

### 4.5 The self-test

agy updates itself. A release could stop loading the hook from the gemini dir, or stop asking
permission. Tool calls would then run unguarded while every unit test stays green. So a holder
starts a session only on an agy version that passed the self-test through the real `agy acp`:

1. `initialize` advertises `loadSession`.
2. One prompt, two shell calls. The allowed one makes a hook entry and a permission request, and
   runs. The denied one makes a hook entry and no permission request, and does not run.
3. A `sleep 30` call, allowed, then `session/cancel`: the turn ends `cancelled`.
4. A new `agy acp` loads the conversation.

It takes two model turns on `gemini-3.8-flash`, effort low. The verdict is cached per version in
`<CLUSTER_HOME>/agy/selftest/<version>.json`. A failed version blocks turns (`agy_unverified`) and
is tested again after 15 minutes. `cluster doctor` shows the verdict.

### 4.6 Facts the adapter rests on (agy 1.5.27)

`scripts/probes/vendor_smoke.py agy` checks the smoke rows on the real CLI, each CONFIRMED,
CONTRADICTED or UNKNOWN. The probe rows were checked once by hand.

| Fact | Checked by |
|---|---|
| `initialize` advertises `loadSession`; `session/new`, `load`, `set_config_option`, `cancel`, `close` work | smoke |
| `_meta.antigravity.systemPrompt.append` on `session/new` reaches the model; a top-level `_meta.systemPrompt` does not | smoke; probe |
| AGENTS.md and GEMINI.md in the tree load as rules | smoke (AGENTS.md); probe (both) |
| `thought_level` takes `low`, `medium`, `high`; a bad model or level is `-32602` | smoke |
| The hook in `<gemini-dir>/config/hooks.json` runs; its payload fields; its `cwd` is the tree | smoke |
| A hook deny fails the call with `tool call denied by pre-tool hook: <reason>`, unasked | smoke |
| `force_ask` gives a permission request; a rejected request does not run, workspace reads included | smoke; probe |
| `run_command` and `write_file` argument keys | smoke |
| With the hook failing, a read outside the workspace still asks; `search_web` runs unasked | smoke |
| With the hook failing and `read_url(*)` denied, a URL read does not run | UNKNOWN: the model made no URL call and replied refused |
| Permission rules have eight kinds and no catch-all (the rule pattern in the binary) | probe |
| `session/cancel` ends a running shell call's turn `cancelled`, and its process is gone | smoke |
| Per-turn usage; `totalTokens = inputTokens + outputTokens + cachedReadTokens` | smoke |
| A new `agy acp` loads a conversation; after `session/close` a prompt is `-32002` and a load works | smoke; probe |
| `--sandbox` refuses shell writes into the session's own tree, with `--add-dir` too | probe (so it is not used: V29) |
| The shapes of an auth failure and of a usage limit | UNKNOWN: not provoked |

agy 1.5.27's tool list, as the `init` event of its stream-json mode names it: `ask_custom_permission`, `ask_permission`,
`ask_question`, `browser_*` (16 tools, `browser_subagent` included), `call_mcp_tool`, `capture_browser_console_logs`,
`capture_browser_screenshot`, `click_browser_pixel`, `command_status`, `define_subagent`,
`delete_knowledge`, `execute_browser_javascript`, `find_by_name`, `finish`, `generate_image`,
`grep_search`, `invoke_subagent`, `list_browser_pages`, `list_dir`, `list_permissions`,
`list_plugin_accounts`, `list_resources`, `manage_inbox`, `manage_subagents`, `manage_task`,
`multi_replace_file_content`, `notebook_edit`, `notebook_execution`, `open_browser_url`,
`read_browser_page`, `read_resource`, `read_url_content`, `replace_file_content`,
`run_command`, `run_workflow`, `schedule`, `search_marketplace`, `search_web`, `sed_file`,
`send_command_input`, `send_message`, `view_file`, `wait`, `wait_5_seconds`, `write_to_file`.
Over ACP the file tools are reported as `read_file`, `write_file` and `edit_file`. The cluster
translates only `run_command`, the three file tools, `manage_task` (`list`, `status`, `kill`) and
`update_steps`; the hook denies every other tool by name, and the holder rejects any permission
request it cannot translate.
