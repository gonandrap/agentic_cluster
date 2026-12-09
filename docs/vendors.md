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

Claude's shapes stay the internal formats: the roster row, the hook payload and exit protocol, the
transcript. The Claude goldens (`tests/golden/launch-*.json`, `settings-*.json`) are unchanged.

## 3. Later phases

- Phase 3, Codex: an adapter on `codex app-server` / `codex queue`, with its hook translation and
  guards.
- Each adds to the interface only the members it needs, and registers its name.

## 4. agy

`src/cluster/vendors/agy.py` holds the adapter, the tool translation and the hook.
`agy_holder.py` is the holder and `agy_selftest.py` the self-test. The facts they rest on are in
the adapter's `ASSUMPTIONS` block and in 4.6.

### 4.1 One holder per session, on `agy acp`

agy has no daemon. `agy acp` is its long-lived mode: the Agent Client Protocol, JSON-RPC over
stdio. Each session has one holder process, `cluster agy-holder <dir>`, that runs one `agy acp` and
speaks ACP to it. Its directory `<dir>` is `<CLUSTER_HOME>.agy/<cluster_id>/<session_id>/`, outside
every tree and outside the cluster home:

| File | What |
|---|---|
| `launch.json` | written by the adapter: identity, tree, model, effort, role prompt |
| `state.json` | written by the holder: pid, agy's conversation id, `busy`/`idle`/`stopped`, a failure |
| `lock` | flock held by the live holder: the session's liveness |
| `inbox/` | one file per message for the session |
| `stop` | asks the holder to stop |
| `hooks.log` | per tool call the PreToolUse hook saw: its id, tool and the hook's decision |
| `gemini/` | agy's `--gemini-dir`: `config/hooks.json`, `antigravity-cli/settings.json`, agy's conversations |

The canonical transcript is `<CLUSTER_HOME>.agy/<cluster_id>/transcripts/<session_id>.jsonl`. It is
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
| `efforts` | `low`, `medium`, `high` (agy's `thought_level`) |

The holder:

- **Start.**
  - It takes the lock. If another holder holds it, it exits.
  - It refuses a tree with agy's customization roots (`.agents`, `.agent`, `_agents`, `_agent`):
    `vendor_files_in_tree`.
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
    `agy_hook_missing`). Only a call a gate stopped before it ran is exempt: one whose
    permission request the holder rejected (its own record), or one the cluster's hook denied
    (the hook's decision in `hooks.log` and agy's hook-denied text together). A prompt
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
bad output). The permission rules in `antigravity-cli/settings.json` ask for every action
(`read_file(*)`, `write_file(*)`, `command(*)`, `read_url(*)`, `execute_url(*)`, `mcp(*)`), so some
tools still ask with no hook. What fails closed when the hook does not run:

| Tool kind | Without a working hook |
|---|---|
| `run_command`, `write_file`, `edit_file` | asks; gate 2 decides: fail-closed |
| `read_file` outside the workspace | asks (ask rule); gate 2 decides: fail-closed |
| `read_file` inside the workspace | runs unasked; the per-turn check pauses the order after the turn |
| `search_web` and every other tool (web, browser, MCP, sub-agents, `send_message`, `manage_task`) | runs unasked (seen for `search_web`); the per-turn check pauses the order after the turn |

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

Rules active when the identity names them (`CLUSTER_VENDOR_DIRS`, `CLUSTER_VENDOR_ROOTS`; agy
sessions do):

- `vendor_dir`: any read or write under `<CLUSTER_HOME>.agy` or `~/.gemini`, a session's own
  gemini dir included.
- `vendor_config`: a write to a path with an agy customization root (`.agents`, `.agent`,
  `_agents`, `_agent`) as a component.
- `agy_child`: running `agy` other than `--version` or `--help`, by name (case-folded), by
  path, behind a wrapper or runner, or by its looked-up path (`$(which agy)`).

They apply where the Claude rules apply:
- A tree reader (Grep, Glob, `grep -r`, `ls -R`, `find`, ...) whose root, or a glob root's
  literal prefix, is at, above or under a vendor dir, a login dir or the transcripts is refused.
  Both sides are compared as named and by their real paths, so a link above a vendor dir, or a
  vendor dir that is a link, changes nothing.
- A glob whose leading components match a vendor dir or a login dir names it, whatever follows
  (`cat ~/.gemin?/oauth_creds.json`).
- A read through a link into a vendor dir is refused, as one into the transcripts or a login.
- Text the guard cannot parse as commands (interpreter code, an opaque program, substitution
  output) is refused when it names `agy` (a word, or a path ending in `/agy`), a vendor dir
  (absolute or `~/` form), `.gemini`, or a customization root as a path component.
- As for `claude`, `agy` as a plain argument of a fully parsed ordinary command (`grep -r agy
  src`, `git log --grep=agy`) is not refused, but `pytest -k agy` is, as `pytest -k claude` is.
- Vendor dirs and customization roots are compared case-folded and NFC-normalised (refusals
  only).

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
`<CLUSTER_HOME>.agy/selftest/<version>.json`. A failed version blocks turns (`agy_unverified`) and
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
| With the hook failing, a read outside the workspace still asks; `search_web` does not | smoke |
| `session/cancel` ends a running shell call's turn `cancelled`, and its process is gone | smoke |
| Per-turn usage; `totalTokens = inputTokens + outputTokens + cachedReadTokens` | smoke |
| A new `agy acp` loads a conversation; after `session/close` a prompt is `-32002` and a load works | smoke; probe |
| `--sandbox` refuses shell writes into the session's own tree, with `--add-dir` too | probe (so it is not used: V27) |
| The shapes of an auth failure and of a usage limit | UNKNOWN: not provoked |
