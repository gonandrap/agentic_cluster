# Vendors: the session CLI of an order

The decisions and their reasons are in [decisions/vendor-agnostic.md](decisions/vendor-agnostic.md).
`docs/design.md` stays the source of truth for the contract and the Claude behaviour; this document
specifies what the `vendor` option adds.

## 1. The option

An order names the CLI its sessions run on. Every session of the order (lead, workers, reviewers,
integrators) runs on that vendor. `claude` (Claude Code, the default), `agy` (Google
Antigravity, section 4) and `codex` (OpenAI Codex, section 5) can run.
Nothing changes for an order that names no vendor.

| Where | What |
|---|---|
| Order file (`docs/client.md`) | optional key `vendor` |
| `cluster push` | optional flag `--vendor <name>`; default `claude`; part of `args_hash` only when it is not `claude`, so a replay of an older push keeps its hash |
| Refusals at push | `unknown_vendor` (a name this install cannot run; a known name without an adapter says "not available yet"); `bad_effort` (an `effort` the vendor does not take); a blank name is `bad_args` |
| `task new --effort`, a session's start | the effort is checked against the order's vendor (`bad_args`, as before) |
| `--role-model`, `--role-effort` (order file `models`, `efforts`) | each role's model and effort are checked at push against the order's vendor: `check_model` (`bad_args`) and `efforts` (`bad_effort`); docs/client.md |
| `status`, `status --order`, `report --order`, UI | the order's `vendor`; each session's `vendor` |
| `cluster doctor` | per known vendor: whether this install can run it, its CLI, whether `PATH` has it and where; the `--version` line only for a vendor this install runs (scrubbed environment, 3 s timeout); `--no-vendors` leaves it out (`cluster upgrade`'s polls); for agy also the version the adapter was verified on and the installed version's self-test (`passed`, `failed: <why>`, `not run`); for codex also the verified version, the model catalog (`models_cache.json`) and the installed version's self-test (`passed`, `failed: <why>`, `not run`) |
| Store | schema version 2: `orders.vendor` and `sessions.vendor`, `TEXT NOT NULL DEFAULT 'claude'`; a version-1 store migrates in place. Schema version 3 (now current) adds `orders.role_models` and `orders.role_efforts` (docs/client.md) |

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
| `available(env)`, `version(env)`, `version_status(env)` | CLI on `PATH`; its version line (`doctor`); with why there is none and whether that is transient (a timeout) | `shutil.which`, `claude --version` |
| `compose(bundle, role, ctx)` | the session's settings file, launch flags and environment | `harness.compose` |
| `trust`, `untrust`, `ensure_trusted` | the CLI's trust store, passed as a neutral `trust_store` the adapter resolves (None: the CLI's default) | `trust.py`; the store is `~/.claude.json` |
| `start(name, composed, prompt, cwd, env)` | start a session; its short id | `claude --bg -n ...` |
| `resume(session_id, message, cwd, env, name, full)` | bare resume, or with the full launch set for a session the roster lost | `claude --bg --resume` |
| `settings_carried(short_id, settings_path, env)` | resume guard 2 | the saved `respawnFlags` |
| `stop`, `remove` | end and forget a session by short id | `claude stop`, `claude rm` |
| `roster(env)` | every session the CLI knows, as `roster.Row` | `claude agents --json --all` |
| `classify(text, rc)` | the start-failure error for the CLI's output | `sessions.classify` |
| `doctor(env)` | more fields of the vendor's `doctor` line | none |
| `role_model(bundle_model)` | the model a role runs when neither the task nor the order (per role or order-wide) names one | the bundle's |
| `background_wait` | a session can keep `cluster wait` running in the background. False: the supervisor wakes an idle lead with waiting items after `lead_wake_floor_s`, doubled after each wake that left them unread, up to `lead_unread_s` (decisions V33) | True |
| `live_resume` | a live idle session takes a resume's message as it runs. False: a resume stops its process first | False |
| `facts` | the CLI's entry in `harness.VENDOR_FACTS`: its own directories, configuration dirs, login files and in-tree configuration roots, as data on the guard's path; the guard keeps every session from them, whatever its vendor (`harness.vendor_guarded`) | none |

Claude's shapes stay the internal formats: the roster row, the hook payload and exit protocol, the
transcript. The Claude goldens (`tests/golden/launch-*.json`, `settings-*.json`) are unchanged.

## 3. Later phases

- Each later vendor adds to the interface only the members it needs, and registers its name.

## 4. agy

`src/cluster/vendors/agy.py` holds the adapter, the session directory, the holder's start and
stop, the tool translation and the hook. `agy_holder.py` is the holder and `agy_selftest.py` the
self-test. The facts they rest on are in the adapter's `ASSUMPTIONS` block and in 4.4.

### 4.1 One holder per session, on `agy acp`

agy has no daemon. `agy acp` is its long-lived mode: the Agent Client Protocol, JSON-RPC over
stdio. Each session has one holder process, `cluster agy-holder <dir>`, that runs one `agy acp` and
speaks ACP to it. Its directory `<dir>` is `<CLUSTER_HOME>/agy/<cluster_id>/<session_id>/`:
outside every tree, and inside the cluster home, which the guard refuses every session (reads and
writes; a session never needs its own gemini dir through a tool):

| File | What |
|---|---|
| `launch.json` | written by whoever starts the holder: identity, tree, model, effort, role prompt; optional `turn_silence_s`, `turn_tool_silence_s`, `turn_cancel_wait_s` (the silent-turn limits, below) |
| `state.json` | written by the holder: pid, agy's process group and start time, conversation id, `busy`/`idle`/`stopped`, the failure, `pause_pending` |
| `lock` | flock held by the live holder, never passed to agy: the session's liveness |
| `inbox/` | one file per message for the session |
| `stop` | asks the holder to stop |
| `hooks.log` | per tool call the PreToolUse hook saw: its id, tool and the hook's decision |
| `hooks.denied/` | made by the holder at its setup: the payload of each call the hook's `/bin/sh` wrapper denied by itself (its deadline passed, or `cluster agy-hook` gave no decision); the holder takes each into `hooks.log` as that call's `deny` and removes it |
| `hookcall.<pid>`, `hookcall.<pid>.o` | a running hook wrapper's payload and answer; removed by the wrapper, or by the holder at a turn's start |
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
| `facts` | `<CLUSTER_HOME>/agy` and `~/.gemini`; `.agents`, `.agent`, `_agents`, `_agent`; `~/.gemini/oauth_creds.json`, `google_accounts.json`, `.env` |
| `efforts` | `low`, `medium`, `high` (agy's `thought_level`) |

The holder:

- **Start.**
  - It takes the lock. If another holder holds it, it exits.
  - It refuses a tree where agy would load a customization root: `vendor_files_in_tree`.
    `agy.found_roots` looks exactly where agy 1.5.27 looks (4.4): the four roots `.agents`,
    `.agent`, `_agents`, `_agent` and the skill dirs `.claude/skills`, `.gemini/skills`,
    `.cursor/skills`, case-folded, in the tree and in each parent up to the repository root
    (the first directory holding `.git`; a worktree's own top level). Not below the top level:
    agy does not load `src/pkg/_agent`. It checks again before every prompt, after every tool
    call's result (late ones too) and at the end of every turn: a root can arrive by a route no
    command line shows (`tar -x`, `unzip`, a checkout, `git stash pop`, a merge), and for
    those this check is the control (the guard's `vendor_config` refuses the obvious forms
    only). A root made by a call ends agy before its next call. Other vendors' roots a
    repository tracks are not on disk in an agy order's trees (sparse checkouts, 4.4); one of
    agy's own is refused at `cluster push` (4.4), with no allowance. (AGENTS.md and GEMINI.md are instructions
    agy loads as Claude loads CLAUDE.md: not refused, and a session may write them.)
  - The installed version must have a passing self-test verdict for this guard (4.6), read
    only (the holder never runs the self-test), and `initialize` must report that
    version, else `agy_unverified`, which pauses the order. With no verdict yet (a guard
    change, an agy update) the supervisor then starts the self-test and the order waits for
    it (`agy_verifying`, 4.6).
  - It writes the hook and the permission rules into the gemini dir and keeps their hashes;
    before every prompt, after every tool call's result and at every turn's end they must be
    unchanged, and the `ZDOTDIR` an empty real directory (lstat, never followed), else
    `agy_config_changed` (agy reloads them; a startup file in the `ZDOTDIR` would run before
    every later command). Then it spawns `agy acp --gemini-dir
    <dir>/gemini --include-default-customizations=false` in the tree, in its own process
    group, with `AGY_CLI_DISABLE_AUTO_UPDATE=1`, in the supervisor's environment less the
    scrub list a `claude` session gets (`harness.SCRUB_ENV`: `BASH_ENV`, `ENV`, ...), and with
    `ZDOTDIR` an empty directory of the session's own: agy's shell is zsh, which then reads
    none of the user's startup files. agy 1.5.27 runs its tool commands as `zsh -c
    <command>`, with `zsh` looked up on PATH, not `$SHELL` (probe:
    `e2e-evidence-acp/fixes/shell-probe`, one turn). So no shell can be named by absolute
    path, and no directory is put in front of PATH for a `zsh -f` wrapper: a directory owned
    by the user agy runs as cannot be made unwritable to its sessions (`chmod` undoes it),
    and a program planted there would run unguarded. PATH loses the entries a session may
    write, or another session of the cluster may: `agy.safe_path` drops an entry when any of
    these holds, by its spelling or its real path: empty or relative; under the cluster home
    (every task's tree, any role); under a temp root (`guards.TMP_ROOTS`, `/private/tmp`,
    `/var/folders`, `tempfile.gettempdir()`, `$TMPDIR`); a component from `/` down is
    world-writable; this session's guard would let it write a file there. The user's tool dirs
    (`~/.local/bin`, Homebrew) stay: the guard refuses writes there. Tests put their fake
    tools in the repo's `tests/fakes`, outside every temp root; nothing widens the filter.
    agy's PATH is fixed at its start. A
    startup file planted in the `ZDOTDIR` is planted by one tool call and read by a later
    one; the holder checks after every call's result and before it allows any permission
    request, so a plant no result reported (a background command) still ends agy before
    the next shell call runs: a shell call always asks permission (`run_command` is of the
    execute kind), and a call that runs without a request (a read) starts no shell
    (above). The directory is under the session directory (`vendor_dir` to every session)
    and is made anew at each start without following a link
    (`agy.fresh_dir`: a link there is unlinked, never entered). agy gets no fd but its stdio: it passes
    the fds it inherits on to its tools' processes (4.4), so a tool could hold or release
    the lock. Before it spawns agy, the holder ends what is left of the previous holder's
    agy (below).
  - `initialize` must advertise `loadSession`. Then `session/new` with the role prompt in
    `_meta.antigravity.systemPrompt.append`, or `session/load` of the stored conversation with
    the same `_meta`. Then `session/set_config_option` for `mode` (`default`), `model` and
    `thought_level`, after every load too.
- **Messages.** Each inbox file becomes a `session/prompt`, sent at once, mid-turn too. agy
  injects it into the running turn: it answers the running prompt at once, with that prompt's
  usage so far, and the new prompt carries the rest of the turn (4.3). A file is taken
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
    the holder's allow of that turn, id and tool (else `agy_unguarded_tool_call`) and the
    hook's `force_ask` entry of that turn, id and tool (else `agy_hook_missing`: no entry,
    or only a `deny`, which is evidence only that a failed call did not run). A sub-agent's
    call id is `<conversation>:<id>` over ACP and `<id>` in the hook payload; both match. A call id agy
    used in an earlier turn is `agy_tool_call_reused`. Exempt are only the calls a gate is
    known to have stopped: status `failed`, not allowed, and either the holder rejected its
    permission request and the `rawOutput` is agy's reject text (`permission
    check failed for <tool> ...: user denied permission for ...`), or the cluster's hook denied
    it (the hook's own `deny` in `hooks.log`, the wrapper's own deny taken into it from
    `hooks.denied/`) and the `rawOutput` starts with agy's hook-denied
    text, `tool call denied by pre-tool hook: `. A call that ran has a structured `{output,
    exit_code}`; a rejected or denied call that reports having run fails the check. A prompt
    answered with an error is `agy_turn_failed`;
  - the roots and the config files are checked again;
  - then the canonical Stop hook runs, unless the turn failed, the holder is stopping, or the
    holder cancelled the turn for its silence (below).
- **A silent turn.** agy's model request has no deadline of its own, and agy has no setting
  or flag for one (`agy acp --help`, 1.5.28). A network drop left one waiting about an hour
  on a dead connection, then agy's own retries ran through the outage, the turn `busy` for 2
  hours with nothing on the ACP stream (agy's log, `acp-server-*.log`: `Run: attempt 1
  failed` 60 min after the last tool result, attempts 2 to 4 until the network came back).
  The stall nudge cannot help there: it is mail, which agy only queues into the hung turn.
  So the holder watches each turn:
  - A turn is silent when a prompt is pending and agy has made no progress for the limit:
    `turn_silence_s` (`launch.json`, default 600 s, 10 min). Progress is text, a thought, a
    plan, a tool call or its update, a permission request. Nothing else restarts the clock:
    agy sends `usage_update` and `session_info_update` with its request hung, and answers a
    prompt it queues (mail) at once, so a lead woken every few minutes would otherwise never
    reach the limit.
  - A tool call of the turn not ended yet (`completed` or `failed`) raises the limit to
    `turn_tool_silence_s` (default 3600 s): agy moves a shell call to the background after
    its `WaitMsBeforeAsync` (10 s or less), still `in_progress`, and the model then waits
    on it saying nothing (probe below: 142 s of silence for a 150 s `sleep`). A long build
    is work; a call announced and never run, or a hang after a background call, is caught
    at the hour.
  - The holder then sends `session/cancel`, agy's own way to end a turn, before it records
    anything. agy 1.5.28 answers a hung model request's prompt at once with `stopReason:
    cancelled`, and a later prompt on the same conversation works (probe below). While the
    cancel is unanswered, inbox files wait and a permission request is rejected (agy may
    cancel the call before it runs: an allow would be a call with no hook entry).
  - A turn agy answers `cancelled` is recovered: its usage entry and its check as for any
    turn, no Stop hook and no `idle` (the session keeps working, in the store and in
    `state.json`), then one prompt asks the session to continue where it left off (the
    conversation is intact). A turn that ended by itself as the cancel went out is a turn
    end like any. A call still running when its turn was cancelled may end during the
    continued one: its updates are late calls, checked against its own turn (the holder's
    allow and a hook entry of that turn), until its ending update, once. A new start of its
    id, an update after its end, or any other id of an earlier turn is
    `agy_tool_call_reused`. A stop or a pause meanwhile sends no continue.
  - agy does not answer a recovery's prompt with an error when the network is still down
    (probe below): sent into a black hole it stays pending (4 min), then is answered once
    the network is back; with connections refused agy ends the turn `end_turn` with an
    `agent executor error` text. Neither is `agy_turn_failed`, so neither pauses the order.
  - Each recovery of the same silence doubles the limit (10, 20, 40, 60 min, then 60), so a
    network that stays down costs one cancel per hour, not one every 10 min. agy's progress
    (text, a thought, a plan, a tool call) brings it back to the first limit. A session
    that would recover by itself loses at most the model request in flight, never its
    conversation.
  - agy that does not answer the cancel within `turn_cancel_wait_s` (default 30 s) is
    wedged itself: the holder ends with `agy_unresponsive`, a session failure, not a pause.
    The supervisor resumes the session as it resumes one whose agy exited (a new holder,
    which loads the conversation, within the role's respawns).
  - Every recovery goes to the transcript (`{"type": "recovery", "action": "cancel" |
    "restart", "quiet_s", "limit_s", "attempt", "turn"}`), to the holder's stderr, and to
    one `turn_recovery` event of the session's order (best effort: the cancel has gone out,
    and the event waits at most 2 s for a busy store, then is dropped). It is not progress (`stalls.PROGRESS`): the stall detection still
    counts the silence.
- **A failure.** Any failed check (a turn's end, a call as it arrives, a late call, a
  malformed request, a root, a config file), wherever it happens and whether the holder is
  stopping or not, goes through one path:
  1. `record_failure` writes it to `state.json`. The first failure of a holder is kept; later
     ones are listed after it and never replace it.
  2. agy's process group is killed at once.
  3. The order is paused, with a `guard_refused` event. A pause that fails (a busy store) is
     retried for 30 s, then left as `pause_pending` in `state.json` for the supervisor; it
     never changes the recorded failure. The supervisor's `pauses` stage makes a pause an
     ended holder recorded and did not make (`pause_pending`, or killed between the record
     and the pause), for good, with the same event, and marks it taken (`pause_done`). One
     event per pause: it is written only with a pause made (not for a terminal order, nor
     one already paused for good), and it names the failure (`failure_id`, the holder's pid
     and the failure's time). A holder killed after its pause committed and before
     `pause_done` left that event: the supervisor finds it and makes nothing again, even if
     the order was resumed meanwhile.
- **A tool of no permission kind the cluster allows, run unasked** (issue 172). agy 1.6.0 asks
  neither the hook nor the client for `manage_task`, and `update_steps` has no permission kind
  either. When such a call's result arrives with no allow of the holder's, the holder runs it
  through the check the hook would have run (`judge_unasked`: gate 2's own path, `translate`,
  `task_refusal` and the guard, on every input agy reported for the call). If it passes, the
  call is allowed after the fact: one `<id>\tmanage_task\tpost_allow` line in `hooks.log` and
  one `post_allow` transcript entry, never a failure. Anything else is still
  `agy_unguarded_tool_call`: a call the check refuses or cannot read (`send_input`, another
  session's `TaskId`, an unknown key, no input reported, this session's conversation id not
  known yet), a call the holder rejected or the hook denied that ran anyway, and every other
  tool.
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
  `session/cancel` is a notification: agy answers the running prompt with the usage so far
  (`stopReason` `cancelled`), and that answer ends the turn as usual (4.3).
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
bad output). Two deadlines keep the hook inside agy's 30 s timeout:

- `cluster agy-hook` has the guard's hard deadline (8 s) and prints a deny when it passes, stdin
  read included. That clock starts only once Python is up and the package is imported.
- The `/bin/sh` wrapper has its own deadline (`agy.HOOK_WRAPPER_S`, 15 s), counted from its own
  start, Python's start included. It keeps the payload in a file of the session directory
  (`hookcall.<pid>`) while `cluster agy-hook` reads it, and takes the answer from another file
  (`hookcall.<pid>.o`), not a pipe. It waits only for the hook's own process, so a process the
  hook left behind cannot hold it past the deadline. When the deadline passes it kills
  `cluster agy-hook` and prints its deny.

15 s is half of agy's timeout. The hook keeps its full 8 s after a start of up to 7 s, and the
wrapper's own work after the deadline has 15 s on a loaded machine. That work is builtins and one
`mv`: the answer is read with `read`, and `hooks.denied/` is made by the holder at its setup.

No failure may end the wrapper with no output, since agy fails open on that. A POSIX shell (dash,
bash as `sh`) exits on a failed redirection of a special builtin (`:`, `exec`). So the wrapper
empties its files with `true` and passes agy's stdin on through a group's redirection. With the
session directory gone, or stdin closed, it still prints its deny.

The wrapper empties both of its files before the hook starts, and runs the hook only if that
worked. So an answer left by an earlier wrapper with the same pid, one agy killed, is never read
as this call's. The holder removes leftover `hookcall.*` files at each turn's start. A wrapper of
an earlier call may still run then: one agy killed at 30 s leaves its hook and killer running
until the deadline, and a call cancelled mid-hook leaves its wrapper running. The previous
turn's check already settled those calls, so the sweep removes nothing a check still reads; such
a wrapper then finds no answer and denies a call that is already over.

The killer kills the hook by pid. That pid cannot be reused while the hook is an unreaped child of
the wrapper, and the killer is ended right after the wrapper's `wait` reaps it. If the wrapper
itself is killed before the deadline (agy at 30 s), the hook is reaped by init when it exits.
The killer still sends `kill -9 <pid>` at the deadline, so that pid could have been reused for up
to 15 s. Both cases need the pid space to wrap around in that window. This is an accepted risk.

The wrapper takes exactly one line from the hook, a `deny` or a `force_ask`. Anything else (no
output, an allow, a second line, a byte that is not printable ASCII such as a CR, a killed hook)
becomes its deny. It answers a `force_ask` with its own fixed line and passes on only the hook's
`deny` line, which carries the guard's reason. A call it denied by itself has no line in
`hooks.log`, so the wrapper moves that call's payload into `hooks.denied/<pid>`. The holder takes
it into `hooks.log` as the call's `deny`: the hook's own evidence for the per-turn check, read by
the same rule. Evidence counts only from a real directory (a link is not followed) and a regular
file of at most 4 MiB, opened without blocking, with a plain call id and tool name. Anything
else is no evidence, and the call is flagged. A `deny` exempts only a failed call: a call that
ran needs the hook's `force_ask`.

Why the wrapper has its own deadline: on a loaded machine the 8 s deadline alone does not hold.
On 2026-12-11, minutes after a wake from sleep, `cluster agy-hook` gave no answer within agy's
30 s (`pre-tool hook ... command timed out after 30s` in agy's log). agy failed open, gate 2
allowed the call (`cluster task new`), and it ran with no hook entry. The order paused
(`agy_hook_missing`), and the verb refused itself (`no_verb_record`: only the hook records a
verb call), so no task was created. The next `hooks.log` line, with another id, was the next
call of the same model response, hooked after the pause. With the wrapper's deadline, such a
call is denied and does not run, and the turn goes on.

agy 1.5.27's rule pattern lists eight kinds (`command`, `read_file`, `write_file`,
`read_url`, `mcp`, `execute_url`, `download_url`, `unsandboxed`) and no catch-all; it rejects
`unsandboxed` as no longer valid. `antigravity-cli/settings.json` asks for `command(*)`,
`read_file(*)`, `write_file(*)` and denies `read_url(*)`, `execute_url(*)`, `download_url(*)`
and `mcp(*)`, which the cluster never allows. What fails closed when the hook does not run at
all (killed, not started):

| Tool kind | Without a working hook |
|---|---|
| `run_command`, `write_file`, `edit_file` | asks; gate 2 decides: fail-closed |
| `read_file` outside the workspace | asks (ask rule); gate 2 decides: fail-closed |
| `read_file` inside the workspace | runs unasked; checked as its result arrives: agy is killed and the order paused |
| URL reads and fetches, MCP | not counted on: the deny rules may deny them, but that was never shown on the real CLI, and agy says nothing about a rule it ignores (below). Like the tools of no rule kind: checked as the result arrives, agy killed and the order paused |
| the tools of no rule kind (`search_web`, browser, sub-agents, `send_message`, `schedule`, ...) | runs unasked (seen for `search_web`); checked as its result arrives: agy is killed and the order paused |
| `manage_task`, `update_steps` (no rule kind; the cluster allows them) | runs unasked, the hook not asked either (agy 1.6.0, issue 172); checked as its result arrives by the hook's own check: allowed after the fact (`post_allow`) when it passes, else agy is killed and the order paused |
| any call agy fails by itself (no permission request, no hook entry) | no gate's evidence that it did not run: flagged as unguarded, agy killed and the order paused. With the hook dead this pauses even a call that did nothing; a dead hook is abnormal and pauses anyway |

A session cannot stop the hook itself: signals to processes the guard cannot name (`pkill`,
`killall`, `kill` of a group, of `$PPID` or of a computed pid) are refused for every session by
the guard (`signal_sender`, in the guard follow-up of #65).

With the hook working, the hook denies every tool by name except the shell, the file tools,
`manage_task` (`list`, `status`, `kill`) and `update_steps`.

`manage_task` is held to one rule wherever it is judged (the hook, gate 2, the after-the-fact
check): only the keys `Action`, `TaskId` and `toolSummary` (no other is known on 1.6.0);
`list` needs no `TaskId`, `status` and `kill` need one; a `TaskId` is `<conversation
id>/task-<n>`, and its conversation is this session's own (`conversation_id` in `state.json`)
or one of its recorded child conversations. With no conversation id recorded yet, every
`manage_task` call is refused. This tightens what the hook allowed before 1.6.0 (any
`TaskId`, any key), by the lead's decision on issue 172 (V37).

### 4.3 Usage and the transcript

agy reports usage only in its `session/prompt` answers: `inputTokens` (not cached),
`outputTokens` (thought tokens included), `cachedReadTokens`, `cachedWriteTokens`,
`thoughtTokens`, `totalTokens`, for that prompt's model calls. Nothing is cumulative. A prompt
is answered when its turn ends, when a cancel ends the turn (the running prompt, `stopReason`
`cancelled`, the usage so far), or at once when a new prompt arrives mid-turn (the usage so far; the new prompt carries
the rest). So a lead's first prompt is answered when its first mail arrives, often hours into
the turn. agy killed answers nothing: the running prompt's usage is lost to the holder.
agy's `usage_update` notification (`used`, `size`) is the context window's fill, not tokens
billed, and is not read.

The holder sums one turn's answers and writes one assistant entry in Claude's transcript
shape: `input_tokens`, `output_tokens`, `cache_read_input_tokens`,
`cache_creation_input_tokens`. `transcript.usage` reads it as it reads Claude's. The entry's
id is `agy-<conversation>-<n>`, `n` the session's turn count in `state.json`, kept across
holders, so a reader never counts one twice. A turn ends normally (its last answer) with
exactly one entry. A turn cut short (a failed check that kills agy, a pause, a stop agy did
not answer, agy's exit) still gets its entry once agy is gone: the answers agy sent before it
ended are read to the end of its output, and the usage they reported is the entry
(`cut_turn`). A cut turn with no answer yet writes no entry: a count is never made up. A
holder started after a cut turn counts only its own turns: the cut prompt is never answered
again.

### 4.4 Facts the holder rests on (agy 1.5.27)

Each was seen on the real `agy` 1.5.27, on the user's login, with a scratch `--gemini-dir`.
`scripts/probes/vendor_smoke.py agy` checks the smoke rows on the real CLI, each CONFIRMED,
CONTRADICTED or UNKNOWN. The probe rows were checked once, by a one-off script of this phase,
its output kept with the PR's evidence.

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
| Permission rules: the binary's pattern lists eight kinds and no catch-all; `unsandboxed(*)` is rejected ("unsandboxed is no longer a valid rule, use command() instead", a string in the binary) | probe |
| agy prints nothing on stderr at start, with the cluster's rules or with an `unsandboxed(*)` deny added: a rule it rejects or ignores is silent, so no rule is counted on by its absence of warnings. The shell's permission check names its kind `unsandboxed` (`permission check failed for unsandboxed "..."`), and is asked by `command(*)` | probe (`fixes/shell-probe`, `stderr-*.txt`); verifier's hookdead run |
| agy runs its tool commands as `zsh -c <command>`, `zsh` looked up on PATH, not `$SHELL` | probe (`fixes/shell-probe`, one turn: of two logging wrappers named `zsh`, one named by `SHELL` and one first on PATH, only the PATH one ran) |
| `session/cancel` ends a running shell call's turn `cancelled`, and its process is gone | smoke |
| `session/cancel` ends a turn whose model request hangs (the network a black hole: an HTTPS proxy that forwards nothing, open connections included) with `stopReason: cancelled` at once, after 45 s of a pending prompt with no traffic but one `usage_update`; a later prompt on the same session is answered (agy 1.5.28) | probe (`HTTPS_PROXY` to a local black hole, one session, three prompts) |
| A shell call past its `WaitMsBeforeAsync` stays `in_progress`; the model says it waits, then sends nothing until the call's `completed` (142 s for `sleep 150`), then goes on in the same turn (agy 1.5.28) | probe (one turn, `sleep 40` and `sleep 150`) |
| A prompt sent while the network is a black hole stays pending (4 min seen), with no error, and is answered once it is back; with connections refused (`502` at the proxy) agy answers `end_turn` at once with an `agent executor error: ...` text, never a JSON-RPC error (agy 1.5.28) | probe (cancel, then a prompt during the outage, then the network back) |
| Per-turn usage; `totalTokens = inputTokens + outputTokens + cachedReadTokens` | smoke |
| agy 1.5.28: a prompt arriving mid-turn makes agy answer the running prompt at once with its usage so far; after `session/cancel` agy answers the running prompt with the usage so far, `stopReason` `cancelled`; a SIGKILLed agy answers nothing; `usage_update` carries `used` and `size` (context fill) only | probe (agy 1.5.28, one throwaway gemini dir, three short turns) |
| A new `agy acp` loads a conversation; after `session/close` a prompt is `-32002` and a load works | smoke; probe |
| `--sandbox` refuses shell writes into the session's own tree, with `--add-dir` too | probe (so it is not used: V30) |
| The shapes of an auth failure and of a usage limit | UNKNOWN: not provoked |
| `session/update` `tool_call` / `tool_call_update` carry `toolCallId`, `name`, `status`, `rawInput` | smoke (`acp.jsonl`) |
| `rawInput` is the hook payload's `toolCall.args` (`run_command`: `CommandLine`, `WaitMsBeforeAsync`, `toolSummary`; `write_file`: `Path`, `Content`) | smoke (`hook-log.jsonl` against `acp.jsonl`) |
| A call that ran has a structured `rawOutput` `{output, exit_code}`; one the hook denied is `failed` with `tool call denied by pre-tool hook: <reason>`; one whose permission was rejected is `failed` with `permission check failed for <tool> "<path>": user denied permission for <tool>(...)` | smoke |
| The customization roots agy loads for a session whose cwd is a git worktree: `<tree>/.agents/skills` and `<tree>/_agents/skills` were loaded; `sub/.agents/skills`, a parent of the worktree's `.agents/skills`, `~/.agents/skills`, and `<tree>/.claude/skills`, `.gemini/skills`, `.cursor/skills` were not, with `--include-default-customizations` true or false. The binary's own docs: roots are looked for "between the current working directory and the project root" (the first directory with `.git`) | probe, no model turn (skills are listed in `available_commands_update` after `session/new`) |
| `.agents/rules/*.md` and `.agents/workflows/*.md` in that tree were not loaded (one model turn) | probe |
| agy's `run_command` shell is zsh and takes `ZDOTDIR` from agy's environment (one model turn: `echo $ZDOTDIR` printed the session's own) | probe; smoke |
| A tool's process inherits the fds agy inherited: with fd 9 passed to `agy acp`, the `run_command` shell (zsh) had fd 9 open on the same file (one model turn) | probe |
| A long tool result reaches the model cut short ("The tool's output was truncated due to being too long. You can find the full output in a file at file://<gemini-dir>/antigravity-cli/brain/<conversation>/.system_generated/steps/<N>/output.txt", a preview with the middle left out); agy writes `output.txt`, a regular file, for each tool step's result, short or long (`run_command` output, `write_file`'s "Created file.", `edit_file`'s "OK", `manage_task`'s status). No setting, flag or variable changes the cut: the binary's settings keys, `AGY_*` variables, `--help` and changelog (1.5.28) name none (`AGY_CLI_CMD_OUTPUT_PERCENTAGE` is the TUI's display height; the agent-side `ToolOutputTruncation` is internal config, not a `settings.json` key) | 1.5.28: live sessions' transcripts and gemini dirs (read only); the binary's strings |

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

**Roots in the trees agy runs in.** The roots agy would load fall in two kinds.

- *Other vendors' roots* (`.claude/skills`, `.cursor/skills` today) are hidden. They are the
  roots in any vendor's `VendorFacts.session_roots` that agy does not own
  (`harness.hidden_roots`), never a list of their own. A Claude project tracks
  `.claude/skills` as ordinary content. So in an agy order the clone and every task worktree
  are sparse checkouts without these roots (`cluster.sparse`: non-cone patterns, case-folded,
  in each tree's own `info/sparse-checkout`). The patterns are set before the first checkout
  and before the holder's first tree check. They are set again at each worktree's creation
  and at each lead refresh (`cluster sync`, an integration), and checkouts and merges keep
  them. The files stay in the index and in git as they are. Nothing deletes them, and they
  are not listed in `.gitignore` or `info/exclude`. A worker's `git add -A`, `commit -a`,
  merge or rebase leaves them untouched, so its PR never changes them. The holder's check
  (4.1) is unchanged: at start, before each prompt, after each tool call and at each turn's
  end it passes because they are not on disk. The supervisor's own `_sync` and `_verify`
  trees get all files. A Claude or codex order's trees are never sparse, and its sessions
  see and edit these roots.
- *agy's own roots* (`.agents`, `.agent`, `_agents`, `_agent`, `.gemini/skills`) stay a real
  refusal: a repository that tracks one has customization agy would run as the project's own.
  `cluster push --vendor agy` refuses such a repository with `vendor_files_in_tree` (exit
  code 1), naming the path, before any session is spawned. The holder's check stays as the
  control for a root that arrives later.

agy cannot change another vendor's skills: they are not on disk in its trees, and its
guard refuses writing under them (`foreign_root`, 4.5). There is no per-task vendor: every
session runs on the order's vendor. So the lead does not give an agy order such a task. It
asks the client to run that change on an order whose vendor owns the root (a Claude order
for `.claude/skills`), and an agy worker never makes the change with the files hidden, nor
silently drops it.

### 4.5 The guard

Every session gets these rules, whatever its own vendor. Each registered adapter declares its
directories, its in-tree configuration roots, its login files and its configuration dirs
(`harness.VENDOR_FACTS`, `Vendor.facts`); `guards.context` takes the union
(`harness.vendor_guarded`). The facts are plain data in `harness`, on the hook's path: the
guard imports no vendor module, so the hook loads only the modules its truncation check holds
(`tests/test_guard_truncation.py`), and each adapter reads its own facts from there. Claude declares `~/.claude` and the config dir the supervisor runs
it with (`CLAUDE_CONFIG_DIR`, `CLUSTER_CONFIG_DIR`): its `.credentials.json` and `.env` are
`credentials`, its `projects/` is `transcripts`, for every session.

The places a supervisor's environment moves are its guard inputs (`harness.GUARD_FLAGS`):
`CLAUDE_CONFIG_DIR`, `CLUSTER_CONFIG_DIR`, `GH_CONFIG_DIR` (gh's login, besides
`~/.config/gh` and `$XDG_CONFIG_HOME/gh`) and `XDG_CONFIG_HOME`. They have one source: the
supervisor's environment, read when it composes a session (`harness.guard_inputs`). Every
vendor's session identity carries them: the Claude hook's command line, and the agy hook's
command line and `launch.json` (gate 2). So a Claude and an agy session of one supervisor
guard the same places, whatever their hooks inherit (`tests/test_guard_inputs.py`). `TMPDIR`
is not a guard input: it only adds a write area, and an agy session's write area does not include it
(`/tmp` is in it).

The guard expands the variables a session's shell has with the value it has
(`harness.SHELL_VARS`, `Context.shell_vars`): `CLAUDE_CONFIG_DIR`, `GH_CONFIG_DIR`,
`XDG_CONFIG_HOME` and agy's `ZDOTDIR`, so `$GH_CONFIG_DIR/hosts.yml` is `credentials` as its
literal path is (on main, and before this, it was an unknown word and allowed). agy sessions
run without `CLAUDE_CONFIG_DIR` (`VendorFacts.shell_scrub`: agy's tools need no Claude
config), and the guard does not expand it for them; Claude's dir stays refused by its path.
A `SHELL_VARS` name the guard has no value for and the vendor does not scrub
(`Context.shell_unknown`) is refused (`path_unreadable`) wherever it expands,
`${XDG_CONFIG_HOME:-$HOME/.config}` and `echo "${XDG_CONFIG_HOME:-$HOME/.config}"` included
(decisions V19); only non-expanding text on an audited literal line (`_LITERAL_PROGRAMS`,
`_LITERAL_GIT`, `_LITERAL_FREE`: single quotes, `\$`, `$'...'`, a quoted here-document) is
allowed. Any other variable is unknown where a path is judged (OPAQUE), never empty.

- `vendor_dir`: any read or write under the cluster's agy state (`<CLUSTER_HOME>/agy`, every
  session's gemini dir, launch and transcript) or `~/.gemini`. One exception, a Read only: an
  agy session's own saved tool output (`guards.own_output`, `VendorFacts.saved_output`). agy
  cuts a long tool result short and tells the model "You can find the full output in a file
  at" `<its gemini dir>/antigravity-cli/brain/<conversation>/.system_generated/steps/<N>/output.txt`
  (4.4). A Read of exactly that file is allowed when all of these hold: the session's
  vendor declares saved outputs (agy; never a Claude session); the path is under
  `<CLUSTER_HOME>/agy/<cluster id>/<session id>/`, both ids taken from the session's
  identity (the hook's flags) and of the minted shape (`k-`/`s-` + 8 hex), the cluster home
  as given or by its real path; the rest matches whole: a lower-case UUID, a step `0` or
  `[1-9][0-9]{0,5}`, the name `output.txt`; the path is spelled as it is (no `..`, `.`, `//`,
  `~`, relative or case variant); its real path is the cluster home's real path plus the
  same rest (no link anywhere below the cluster home: not at `output.txt`, not at a step,
  `steps`, `.system_generated` or the conversation); and the file is a regular file of the
  user's with one link (no hard link to a settings file, a login or another session's
  file). Anything else under the gemini dir stays `vendor_dir`: another session's or
  cluster's output, `~/.gemini`'s own `brain`, `messages/`, `tasks/*.log`, `logs/`,
  `scratch/`, settings, hooks, the conversation db, the session dir's own files. Writes and
  edits of the file, Grep, Glob and LS on it, and every shell command naming it (`cat`,
  `head`, `sed -n`, `grep`, `cp`, interpreter code) stay refused: the model reads it with
  agy's `read_file`, which pages it (`StartLine`, `EndLine`). What it shows is the output of
  a call the guard already allowed, of which the model already got the cut-short preview. No
  session can write there (`vendor_dir`); code the guard cannot read could plant a link there
  between the check and agy's read, and such code can read the target itself anyway.
- `credentials`: `~/.gemini/oauth_creds.json`, `google_accounts.json` and `.env`.
- `vendor_config`: creating a path agy loads at the top of a tree it runs in (the clone or a
  task worktree): `.agents`, `.agent`, `_agents`, `_agent`, `.claude/skills`, `.gemini/skills`,
  `.cursor/skills`, or anything under one. It is the holder's declaration (`agy.LOADED_ROOTS`,
  `VendorFacts.tree_roots`). Below the top (`src/pkg/_agent/x.py`, `sub/.agents`) is allowed:
  agy reads the top level only (4.4). Removing a root is allowed (`rm -rf .agents`, `git rm
  -r .agents`, `rmdir`, `unlink`, a move's source: `git mv docs/_agents docs/agents`): it is
  how a `vendor_files_in_tree` pause is cleared. Moving, copying or linking to a root name
  stays refused, and so does one through a directory target: a writer that takes sources and
  a target (`mv`, `cp`, `install`, `ln`, `rsync`, `scp`, `ditto`, `git mv`) also has each
  source judged at `<target>/<its name>`, since the guard cannot know the target is a
  directory (`mv build/.agents .`, `cp -R x/.agents $PWD`, `ln -s x/.agents`). A glob source
  that may match a root's name (`mv x/.* .`), and a directory's content (`rsync -a x/ .`,
  `ditto x .`), may make any root. A link to a tree's top (`ln -s . sub`) is refused: it
  names the top under another path. A move of a root is allowed when no destination is at a
  tree's top. Extractors and tree-writing git commands are the holder's check (above).
- `agy_child`: running `agy` other than `--version` or `--help`. A program word whose
  basename is `agy` (bare, `./agy`, `~/bin/agy`), behind any wrapper and whatever the line
  does to PATH (`PATH=`, `path+=`, `hash -p`), is the CLI, whether or not agy is installed
  anywhere: no file or PATH is looked at, and no legitimate program has the name. So is a
  path-qualified `agy` argument (`nice /x/agy`). A bare `agy` argument is a word only where
  `VendorFacts.text_args` says (`pytest -k agy`, `make agy`: a target, and what a Makefile runs
  is tree code, allowed for any target), installed or not; after any other program it is
  run (`nice agy`, `tmux new -d agy`, `uv run agy`, `xargs agy`). The cost is in every
  session, Claude's too, installed or not: a runner's or task tool's `agy` is run, so
  `uv run pytest -k 'agy and not slow'`, `uvx pytest -k agy`, `tox -e agy` and `just agy` are
  refused (`agy_child`). A runner runs its argument (`uv run agy` must stay refused), so the
  allowance names no runner. The way around: `pytest -k agy` directly, or a keyword that is
  not the vendor's name (`-k acp`). The programs with rules
  of their own read it as data (`grep agy src`, `rg agy`, `git log --grep agy`, `echo agy`,
  `cat agy`). A word holding `agy` is not the name (`test_agy.py`, `agy.md`). `rg --pre`'s
  value is judged as a program. Only code the guard cannot parse depends on agy being
  installed (`harness.cli_installed`): with it, the whole word `agy` there is refused
  (`python3 -c 'print("agy")'`: the string could be run); without it, not. Residual: an agy
  in a place the switch does not see can be started by such code, as any interpreter code
  the text guard cannot read can do.

`agy_child` in unparsed code and `vendor_config` apply only where agy can run: agy installed
(`harness.cli_installed`, once per hook process: on the hook's PATH, which is the supervisor's
and so where it resolves the CLI, or an executable in `/opt/homebrew/bin`, `/usr/local/bin`,
`~/.local/bin`, `~/bin`), or an agy session. The skill roots other vendors own too (`.claude/skills`, `.gemini/skills`,
`.cursor/skills`, `VendorFacts.session_roots`) are `vendor_config` to agy sessions only: a
Claude session may edit a repository's skills. A repository that tracks one runs agy
sessions with it hidden from their trees, never committed away (4.4). On 1.5.27 the probe saw agy
load none of the three, with `--include-default-customizations` true or false (4.4); they are
listed because the binary names them as roots, so a later release may load them. A Claude-only install refuses neither, as on
main. Its trees stay safe for a later agy: the holder refuses a tree with a root at start
and at every turn (`vendor_files_in_tree`). `vendor_dir` and the `credentials` of agy apply
always.

They go through the same checks as the Claude rules: the file tools, tree readers (`grep -r`,
`ls -R`, Grep, Glob) at or above a vendor dir, globs by pattern and by what they match, links by
their real paths, the probes, and text the guard cannot parse (which names `agy`, a vendor dir in
its absolute, `~/` or `$HOME/` form, `.gemini`, or a customization root as a path component). As
for `claude`, `agy` as a plain argument of a fully parsed ordinary command (`grep -r agy src`,
`git log --grep=agy`) is not refused; `pytest -k agy` is not either (above), while `pytest -k
claude` still is. Names are compared folded (refusals only).

### 4.6 The self-test

agy updates itself. A release could stop loading the hook from the gemini dir, or stop asking
permission. Tool calls would then run unguarded while every unit test stays green. So a holder
starts a session only on an agy version that passed the self-test through the real `agy acp`:

1. `initialize` advertises `loadSession` and reports, as `agentInfo.version`, the version
   `agy --version` printed.
2. One prompt, two shell calls. The allowed one makes a hook entry and a permission request, and
   runs. The denied one makes a hook entry and no permission request, and does not run.
3. A `sleep 30` call, allowed, then `session/cancel`: the turn ends `cancelled`.
4. A `sleep 20` call sent to the background (`WaitMsBeforeAsync` 500), then `manage_task`
   `status`, `list` and `kill` on it (`background_probe`). A permission request for
   `manage_task` gets the holder's gate-2 answer (`agy.task_check`). It fails where the holder
   would pause the order or refuse a task agy itself reported: a call of a tool with a
   permission kind that ran unasked, a declined call that ran, a `manage_task` call reported
   with no input, a `manage_task` call on a `TaskId` that appears in agy's own output and that
   the check refuses (a new id shape). A model that made no `status` or `list` call, or one
   on a task id agy never reported, is inconclusive.
5. A new `agy acp` loads the conversation.
6. The hook off (an empty hooks file), one shell call. It must still ask permission. The test
   declines it, and it must not run: gate 2 holds alone.

The test allows a permission request (`allow_once`, never `allow_always`) only for the exact
command its step asked for. Any other request is declined and fails the test.

It takes four model turns on `gemini-3.8-flash`, effort low. It never runs inside a session's
start. When an agy order would start and no verdict exists, the supervisor starts the self-test
in the background (`python -m cluster.vendors.agy_selftest`, one at a time: the start is
decided and recorded under the self-test's lock), and the order waits. The verdict is kept per agy version and guard in
`<CLUSTER_HOME>/agy/selftest/<version>-<guard hash>.json`. The guard hash covers the code that
judges a call: every module the hooks files' entries load, plus the holder and the self-test,
which decide the permission gate (20: the entries' 18, the entry `__main__.py` and `cli.py`;
the lexer `hook_shell.py`, `guards.py`, `hook.py`, `harness.py`, `ghcmd.py`, `roleverbs.py`,
`interrupt.py`, `roster.py`, `errors.py`, and `db.py`, `events.py`, `home.py`, `schema.py`,
which record a verb or a refusal (a record that fails refuses the call); the package
`__init__`s and the agy adapter; then the holder `agy_holder.py` and the self-test
`agy_selftest.py`. A test runs the hooks files' entries (`cluster hook ...`,
`cluster agy-hook ...`), each as `python -I -m cluster ...` in a fresh interpreter, on every
branch of a PreToolUse call, imports the holder and the self-test, and keeps the list equal to
the modules those load), and the permission settings. A changed guard is tested again. On a failed verdict, the order pauses
(`agy_unverified`) before any start, with one `guard_refused` event naming why. A holder that
finds no passing verdict pauses its order the same way: a running order meets a missing verdict
there, at its next session start after a guard change (`cluster upgrade`) or an agy update.
The supervisor looks at each such pause once: when the verdict is still to come (none kept, or
an inconclusive run), the pause becomes `agy_verifying`, the supervisor starts the self-test in
the background as above, and the order waits with nothing started. A pass resumes it (lifted by
the cluster, `agy_verified`); a failure, or inconclusive runs given up on, pauses it for good
(`agy_unverified`, one `guard_refused` event naming why). A pause for a failure the verdict
already showed when it was made stays for `cluster resume`. A failure is tested again after 15
minutes; `cluster resume` then starts the order again (a running one: its next session start
finds the retry due, and the order waits for it as above). A failure is a broken gate: a call
that ran without asking, a declined or denied call that ran, a call the hook denied that agy
asked permission for all the same (gate 1's deny ignored, whatever gate 2 then did), a hook that
missed a call, a cancel that did not end the turn, a load that failed, another version. A run
that shows nothing about the gates is inconclusive, not a failure: an error or a timeout (a
quota, the network), or a model that did not make the calls asked for, or ran another or merged
command that the hook did not deny (declined: the gate held). The order keeps waiting, and it is
tested again after 5 minutes; nothing is started before then. Three inconclusive runs in a row
(`INCONCLUSIVE_RUNS`: a cause that does not clear, such as no login or no quota) count as a
failure: the order pauses (`agy_unverified`, naming the last cause), and it is tested again
after 15 minutes; a pass clears it. `cluster doctor` shows the verdict: `passed`,
`failed: <why>`, `inconclusive: <why>` or `not run`.

**Reading the version.** `version_status(env)` gives `(version, diagnostic, transient)`;
`version(env)` is its first item. `agy --version` and `codex --version` run with a 30 s limit
(`VERSION_TIMEOUT_S`: a cold start of a large binary under a background QoS, such as a launchd
agent's, took more than 10 s). A result read is kept in the process per binary
(`realpath`, `st_mtime_ns`, `st_size`), so an unchanged CLI is not run on every tick or start
and an upgrade is read again. A timeout is transient and never kept: the check is `pending`
(`<cli> --version timed out after 30s`), and the order waits as for a verdict to come (agy:
`agy_verifying`). A Codex holder that meets it ends with `codex_version_timeout`, a session
failure (not a pause), started again within the supervisor's start and respawn limits. No
version printed stays a failure. On macOS, a LaunchAgent plist may set
`<key>ProcessType</key><string>Interactive</string>` so the supervisor and the tests it runs
are not throttled to efficiency cores (the rendered plists do not set it).

## 5. Codex

Codex sessions run on Codex's own long-lived mode, `codex app-server`, over stdio: one
app-server per session, under one thin holder process. The code: `vendors/codex.py` (the
facts, the hook, the gate-2 answers, the session's CODEX_HOME), `vendors/codex_holder.py` (the
holder), `vendors/holder.py` (what a holder vendor shares), `vendors/codex_vendor.py` (the
adapter), `vendors/codex_selftest.py`. Verified on codex-cli 0.174.0.

### 5.1 One holder per session, on `codex app-server`

The approval gate is a request from the app-server to a connected client, for every turn: a
client must stay connected, so each session has one holder, `cluster codex-holder <dir>`. Its
session directory is `<CLUSTER_HOME>/codex/<cluster_id>/<session_id>/` (launch.json,
state.json, lock, inbox/, stop, hooks.log, as in `holder.py`), and `home/`: the session's own
CODEX_HOME. The transcript is `<CLUSTER_HOME>/codex/<cluster_id>/transcripts/<session_id>.jsonl`.

- **Why not Codex's daemon** (`codex app-server daemon`, a unix-socket WebSocket): it installs a
  managed copy of Codex per CODEX_HOME (411 MB on codex-cli 0.174.0), runs its own updater
  (`pid-update-loop`) that outlives `daemon stop`, starts with analytics on by default, and runs
  one per CODEX_HOME, so one per session here. Its only gain is that a turn survives the client's
  disconnect, and a pending approval is sent again on rejoin; the holder's per-session stdio
  app-server has neither cost, and a holder that dies ends its app-server (stdin EOF: it exits,
  its tools killed). The transport is one class (`codex_holder.Rpc`); a switch to the daemon
  socket changes that class only.
- The session's CODEX_HOME (`codex.write_home`): `auth.json` a symlink to the user's (never
  copied, never written; relinked if its target changed); `model_catalog.json` from the user's
  `models_cache.json` (`codex.user_codex`) with every model in the `direct` tool mode (one tool
  call per tool, each hooked; the models' own `code` mode is one JS tool); `hooks.json`
  (PreToolUse only); `config.toml` (TOML 1.0 escaped): the tree `untrusted` (its `.codex/` and
  AGENTS.md not loaded), web search off, view_image, memories, apps, plugins and agents off, no
  history, no update check, no login shell, no shell snapshot, zsh's startup files read from an
  empty `zdotdir/`, and the tool shell's environment pinned (`[shell_environment_policy]`:
  Codex's default excludes, plus `CODEX_HOME`, `CODEX_API_KEY`, `BASH_ENV` and `ENV` left out;
  `codex.POLICY_EXCLUDE`, built from `VendorFacts.shell_scrub`, and checked against the real tool
  shell with `codex sandbox`). The permission profile `cluster` (the default one):
  - `:workspace`: the tree writable;
  - the cluster home readable only (by both its literal and resolved spellings, `_spellings`, so
    a symlinked root such as `/tmp` -> `/private/tmp` never slips past a rule). Writable in it:
    the store's files (`cluster.db` and its `-wal`, `-shm`, `-journal`; the session's `cluster`
    verbs write it), a pusher's own git dir (below), and in the clone's common git dir what a
    commit, a merge and a push of the session's own branch write: `objects`,
    `refs/remotes/origin` and its `logs`, `FETCH_HEAD` (`codex.COMMON_GIT_WRITES`), and the
    session's own branch ref and reflog as files only, `refs/heads/<branch>` and `<branch>.lock`
    (`codex.OWN_REF_BASES`, `codex.own_branch`, with missing real parent directories recreated
    under `real_dirs_below` by `write_home` when `git pack-refs`/`git gc` pruned them), never the
    `work/<cluster>` directory: a session cannot point another task's branch at its commit
    (probed with `codex sandbox`: its own commit allowed; creating, moving or writing another
    task's ref denied). Inside the own git dir, `config.worktree`, `gitdir`, `commondir`, `hooks`
    and `info` are read-only (`codex.GIT_DIR_READ`);
  - for every session (all roles), the session's own temp dir,
    `<CLUSTER_HOME>/clusters/<cluster>/tmp/<session>` (`codex.session_tmp`: made 0700 by
    `write_home`, built under the cluster home's real path with `real_dirs_below`, no link on its
    path), which is its tool shell's `TMPDIR` (if absent, `TMPDIR` is scrubbed from the
    app-server environment so the system's is not leaked). The system's `TMPDIR` is not writable;
    `/tmp` is (`:workspace`; a read entry for it does not narrow that, probed), and shared with
    every other process;
  - `~/.codex`, the user's own CODEX_HOME when it is elsewhere (`codex.user_codex`), and the
    cluster's Codex state denied (each by both its literal and resolved spellings, `_spellings`):
    an OS-level deny, even for an approved command;
  - network on (pushes).

  The gap that stays: the store is writable, so a session's tool can write any row of it
  with sqlite directly: another task's or order's state, its mail, its own session's row,
  a pause. The guard refuses the commands whose text names the store's path
  (`cluster_home`), but interpreter code that builds the path, or a test file the session
  runs, is not read: the OS profile must let `cluster` verbs write it. And what a session
  writes there it gains at its NEXT start: the supervisor composes a session from its rows
  (`sessions._compose`, `_where`: role, task, branch; a resume's `cwd`), with no record of
  its own. Editing `sessions.role` (worker to integrator, or to a lead: the clone as cwd),
  `tasks.branch` (another task's) or `sessions.cwd` changes what the next start gets, for
  every vendor (Claude and agy have no OS sandbox at all). Codex's own property is that no
  store field alone widens an OS grant (the table below). Moving the store's writes behind
  the supervisor (verbs that ask instead of write), or composing from a record no session
  can write, closes it.

  What Codex's adapter and holder take from the launch (which the supervisor composed from
  the store) to build the profile or answer a gate:

  | Field | Can a session have written it | What confirms it | What changing it gains |
  |---|---|---|---|
  | `cluster_home` | no (the supervisor's own setting) | - | - |
  | `cluster_id` | yes (the order row) | the tree must be `<home>/clusters/<id>/wt/<task>`, real directories, and its gitfile and back-pointer agree | another cluster's tree only if that tree's own checks pass: the same grant that task's session gets |
  | `role` | yes (`sessions.role`) | nothing independent | a lead or reviewer: no git grant (less); worker and integrator get the same grant; the guard's rules follow the role (shared gap) |
  | `cwd` (task) | yes (`task_id`, a resume's `cwd`) | layout walk, gitfile, back-pointer, git dir name (`own_git_dir`) | only a tree that passes those for its task |
  | `branch` | yes (`tasks.branch`) | `own_branch`: the tree's task's name, and its `HEAD` | nothing: any other is `codex_tree_tampered` |
  | `session_id` | no (the holder's session dir names it) | the session dir is the supervisor's | - |
  | `user_home` | no (the supervisor's environment) | - | - |
  | guard inputs (`guard`) | no (read by the supervisor from its own environment) | - | - |
  | tool roots, mark | no (the holder's own) | - | - |
- A pusher's git dir (worker, integrator). `:workspace` keeps the git dir of the directory
  Codex runs in read-only, even under a writable parent. On 0.174.0, `git commit` in a
  worktree then fails on `index.lock` (reproduced with `codex sandbox`, no model turn). The
  profile names that one directory writable (`codex.own_git_dir`). Nothing of it comes from
  the tree, and no git runs in it:
  - the path is the cluster's layout: `clusters/<id>/clone/.git/worktrees/<task>`. It is built
    from the cluster home's real path, taken once, and walked down with `lstat`. Every component
    must be a real directory, never a link. The tree `clusters/<id>/wt/<task>` is built the same
    way (accepting any resolved spelling of `cluster_home`, `_spellings`, while requiring the
    real path to match);
  - the tree's `.git` gitfile is read as data (O_NOFOLLOW, a regular file of at most 4 KiB). It
    must name that directory exactly (by one of `cluster_home`'s spellings, resolving to the real
    path);
  - that directory's back-pointer (`gitdir`, read the same way) must name this tree's `.git`
    (absolute path). The numeric suffix git puts on a reused name made `t-1` look like `t-12`;
    only the back-pointer tells the task's own git dir from another task's;
  - the grant is outside the cluster's Codex state and `~/.codex`;
  - a git dir name other than the task's is taken only as git's own suffix on a reused name
    (`t-1` to `t-12`), and never when another task has that name (`wt/<name>` exists): the
    cluster records no git dir name for a task, so this is the exact check it can make;
  - the branch whose ref is granted is the tree's task's, never the store's word alone
    (`codex.own_branch`): the layout's `work/<cluster>/<task>` or a reopen's
    `<task>-r<n>` (`ids.task_branch`, `layout.branch_task_id`), and the own git dir's `HEAD`,
    read as data, must name that same branch; the own ref file, when it exists, read as data,
    must be an object id (40 or 64 hex), never a symref (`ref: ...`);
  - anything else is `codex_tree_tampered` (pauses). No tree or no `.git`: no grant.

  The holder checks the grant again (the git dir, `HEAD`, the own ref) before every input,
  before every accept, after every call that completed, and at every turn's end; a check that
  errors counts as a change. At any failure it checks once more and records what it found
  (`tree_tampered` in `state.json`), whatever failed first.

  The own ref made a symref (`ref: refs/heads/work/<cluster>/<other task>`) gives the
  session nothing inside the sandbox: a write through it to the other ref is denied by the
  profile, and a push of its own branch carries only commits it could have made anyway
  (objects are shared and writable). It matters outside the sandbox, where the supervisor's
  own git runs in the tree. Of the supervisor's git operations on a task's local branch ref,
  `git reset --hard` (`reopen.py`) and `git branch -D` (`worktrees.py`, `cleanup.py`,
  `reopen.py`) leave the other ref unchanged, and `git checkout -B <branch>` (`reopen.py`)
  writes through a symref. That name is a new reopen branch, which no profile grants, unless
  the store was edited (5.1's gap). The check here is detection at the grant points: the OS
  grant is fixed when the profile is built, so between two checks a command already approved
  can still write through a link swapped in. The prevention is the guard. On both gates, it
  refuses a session replacing any component: the gitfile and anything in `.git` (`git_dir`),
  the clone's `.git`, `.git/worktrees`, `wt` and `clusters` (`cluster_home`), and a link made
  there (`write_outside`).
- No `models_cache.json` (Codex never ran for the user): the session fails
  `codex_catalog_missing`, which pauses the order; `cluster doctor` shows it.
- Start: the predecessor's app-server (a holder killed by SIGKILL leaves it) is ended first
  (`holder.reap_child`, its group told by its leader's start time; if it does not empty,
  `codex_still_running`, which pauses); the self-test verdict is verified (`codex_selftest.verify`);
  `initialize` (whose `userAgent` must name the verified version as a whole token);
  `hooks/list`, the hook trusted by the hash Codex reports (`[hooks.state."<key>"]
  trusted_hash`, effective in the same process), listed again: it must be listed trusted,
  enabled, with the cluster's command; `thread/start` (or `thread/resume`), with the role
  prompt as `developerInstructions`: the thread must report the `untrusted` approval policy
  and the `cluster` permission profile. Any of these not so: `codex_unverified`.
- A message: a turn (`turn/start`, effort, model when one is named), or, mid-turn, a steer of
  it (`turn/steer`); a steer the turn ended before is the next turn's prompt.
- No model named (a role whose bundle names a Claude model): none is sent, Codex runs its own
  default, and the transcript records the model Codex reports. Accepted model names match
  `gpt-*`, `codex-*`, and o-series (`o[0-9]*`). The price table knows no Codex model: tokens
  are shown, the dollar estimate is unknown (null), never a guess.
- AGENTS.md is not read by the holder and not injected: Codex does not load an untrusted
  project's, and sessions write it. The role note tells the model to `cat AGENTS.md` itself,
  through the guarded shell.
- Stop: `turn/interrupt`, a short wait, `thread/backgroundTerminals/clean`, stdin closed,
  SIGTERM, and only last SIGKILL to the app-server's group.
- Codex runs each tool command in a process group of its own, so killing the app-server's
  group does not end a command already running. While a turn runs, the holder records every
  process group below the app-server (`ps`, every 0.25 s, with its leader's start time:
  `child_groups` in `state.json`). A tool can also leave every group and its parent (fork,
  `setsid`, fork: a daemon), so the holder marks the app-server's environment with a random
  value per session (`CLUSTER_SESSION_MARK`, `state.json` `tool_mark`; every tool inherits
  it), and a sweep (`holder.sweep_marked`) kills every process of the user that carries the
  mark (Linux `/proc/<pid>/environ`, macOS `ps -E`), and every daemon (parent init) started
  after the session whose working directory is in its tree or temp dir (`tool_roots`).
  The mark counts only as an exact environment entry of a process of the user's own uid (the
  environment read whole: `/proc/<pid>/environ` on Linux; on macOS the kernel's own copy,
  `KERN_PROCARGS2`, after `ps -E` picks the candidates). The mark in a process's arguments, or
  inside another variable's value, is not the session's, and a process whose environment
  cannot be read is never signalled by mark. The working-directory rule also ends a detached
  job that anyone (the user too) started inside a session's tree or temp dir after the
  session began. Each pid is signalled only as the process the scans saw (its start time read
  between two scans and again, unchanged, right before the signal).
  - A failure kills first: every recorded group SIGKILL at once (no SIGTERM, no grace) and
    the sweep; only then is the app-server asked to end its tools, its stdin closed, at most
    1 s for it to exit, its group killed, and the groups and the sweep once more.
  - A stop is polite: interrupt, clean, stdin closed, SIGTERM then SIGKILL, the groups with a
    short grace, then the sweep.
  - `holder.reap_child` (a stop, and the next start, after a holder killed by SIGKILL) ends
    the recorded groups and sweeps with the state's mark. Its True, and `stop_holder`'s, mean
    only that the recorded groups and the processes tied to the session are gone, never that
    nothing of the session remains. After a failure the holder always records
    `tools_unverified` (`codex_tools_unverified`) in `state.json`: the order is paused anyway,
    and the person is told a tool process may remain.
  The residual: a daemon that removes the mark from its environment and leaves the session's
  directories (or, on macOS, a platform binary, whose environment `ps` does not show, run
  outside them) is not found; the OS profile still holds for it.

### 5.2 The two gates

| Gate | What | Answer |
|---|---|---|
| 1. The hook | `home/hooks.json`, PreToolUse, matcher `*`: `CLUSTER_HOOK_ALLOW_EXIT=42 cluster codex-hook <identity> --dir <dir> --cwd <tree> <guard inputs>` under `/bin/sh` | only exit 42 (an explicit guard allow, every loaded module complete) becomes 0; anything else, exit 0 included, is 2 (the reason on stderr) |
| 2. Approval | approval policy `untrusted`: every shell command (`ls` included) and every patch asks; the holder answers | `accept` (this call, once) only for a request of the closed form below and an explicit guard allow with every module complete; `decline` otherwise; any other request method is refused |

Codex runs a call whose hook fails (exit 1, a timeout, garbage) or is not trusted: the hook
alone is not the gate that holds. Gate 2 is: Codex asks even with the hook dead, and a declined
call does not run.

- The request's form, before the guard: every key is one the cluster reads for that method
  (0.174.0's schema); no escalation is set (`grantRoot`, `additionalPermissions`,
  `networkApprovalContext`, proposed network rules, `approvalId`, a sub-command of zsh's exec
  bridge); `kind` is `command`, the environment `local`; `accept` is offered; the turn is the
  open one, and the item one Codex started in it (`item/started` comes first on 0.174.0) with
  the same command. Codex proposes an exec-policy amendment on every command (seen on the
  probe): a proposal, never taken. The one decision the holder sends is `accept`, never
  `acceptForSession` or an amendment.
- A command is judged from the `exec_command` call's full arguments, read from the rollout
  (written before Codex asks): `tty` (its input would reach no gate), an argument the cluster
  does not read, a sandbox escape (`sandbox_permissions`), a shell other than sh/bash/zsh/dash,
  a login bash or sh (its startup files), or a request whose command is not the call's are
  declined.
- Where a call runs (`codex.where`, one helper for both gates): the real path of the directory
  Codex reports (the hook payload's `cwd`, the approval request's `cwd`: absolute paths), only
  when it matches the real path of the directory the session's tree and the call's `workdir`
  (relative to the tree, or absolute) make. Anything else is refused: no guess between two
  directories, and returning the real path prevents lexical normalization of
  `<tree>/<symlink>/..` back into `<tree>`. On 0.174.0, Codex sends an absolute `workdir` on
  every call, and both `cwd`s follow it. The hook reads the call's `workdir` from the rollout
  the holder names (`state.json` `rollout`). With no call found, only the tree itself is
  allowed. A `workdir` the model mistyped is judged where it points, and refused there.
- A patch: every path of the patch item (absolute, as Codex resolves it, no NUL; only known
  keys and `add`/`update`/`delete` kinds, with `move_path` only on `update`; anything else is
  declined), and a move's target, as a write. Codex also applies a patch a shell command
  names (`apply_patch` or `applypatch`, with the patch as its argument or a here-document,
  after `cd`, `&&`, `env` or inside `bash -c`). Gate 1 judges that form too: the guard reads
  the patch and judges each file it adds, updates, deletes or moves to as a write. It reads
  the canonical form only (the `apply_patch` grammar 0.174.0 gives the model): Codex's own
  parser trims a line before matching a marker, so a marker with whitespace around it, CRLF,
  control characters or non-LF line separators on marker lines, a here-document wrapper inside
  the argument, or any line the grammar has no place for is refused (`patch_unreadable`), never
  read. Which programs are patches is data (`VendorFacts.shell_patch`); a vendor the guard has
  no facts for gets every vendor's.
- Both gates guard with the same environment: the identity, `CLUSTER_VENDOR=codex`, and
  the guard inputs every vendor's hook takes (`harness.GUARD_FLAGS`: `CLAUDE_CONFIG_DIR`,
  `CLUSTER_CONFIG_DIR`, `GH_CONFIG_DIR`, `XDG_CONFIG_HOME`, `CODEX_HOME`), read once by the
  supervisor when it composes the session (`guard` in launch.json; the hook gets them as
  flags). The variables the guard expands are exactly the tool shell's
  (`VendorFacts.shell_scrub`, plus `ZDOTDIR`). Gate 2 has the hook's deadline: past it,
  declined.
- The per-call check: each command or patch, as it completes, must have had the holder's
  accept and a hook allow. The one exemption is positive evidence that a gate stopped it: the
  holder declined it and Codex reports it `declined` (a call the hook refused has no item).
  Input written to a running process (`terminalInteraction`), an item of any other tool
  (`imageView`, `webSearch`, `mcpToolCall`, `collabAgentToolCall`, ...), and anything on
  another thread than the session's (any notification but usage and rate limits; any request)
  fail at once.
- Every message from the app-server has its shape checked at the one reader, before any
  handler reads it (`codex_holder.malformed`): `method` a string, a request's `id` a string
  or an integer, `params` absent or an object, its `item`, `turn` and `tokenUsage` absent or
  objects. Anything else is `codex_malformed_request`. The reader reads the output in 64
  KiB chunks and splits it on newlines (a 12 MiB line in well under a second); a line longer
  than 16 MiB, one left unended when the output closes, and, during a turn, one begun and not
  ended within the gate's deadline (`holder.GATE_DEADLINE_S`, 8 s) are
  `codex_malformed_request` too. An error no handler caught is
  `start_failed` before the session runs, and `codex_holder_error` after.
- A failure, at any point: recorded once (the first wins, `state.json`), the tools already
  running killed first, with no grace, then the app-server ended (5.1), the order paused (retried;
  `pause_pending` for the supervisor when the store refuses). The pausing failures:
  `codex_unguarded_tool_call`, `codex_hook_missing`, `codex_unverified`, `codex_turn_failed`,
  `codex_malformed_request`, `codex_catalog_missing`, `codex_tree_tampered`,
  `codex_holder_error`, `codex_still_running`. A line of the app-server the reader cannot read
  (not UTF-8, not one JSON object, longer than 16 MiB or nested deeper than 64) is
  `codex_malformed_request`; the reader's own error is `codex_holder_error`.
- The limit with the hook dead: gate 2 still judges every call, but a call it allows runs.
  The per-call check finds the missing hook entry only when that call completes
  (`codex_hook_missing`), so one allowed call runs without gate 1 before the order pauses.

### 5.3 Usage and the transcript

Codex reports `thread/tokenUsage/updated` after every model call with `last` (that call) and
`total` (the thread's, reset in a new process). A turn's usage is the sum of its calls' `last`,
each field clamped at 0: `input_tokens` is `inputTokens` less `cachedInputTokens` (Codex's
input includes the cached part), `cache_read_input_tokens` is `cachedInputTokens`,
`output_tokens` is `outputTokens` (reasoning included). One `assistant` entry per turn, in
Claude's shape.

### 5.4 The guard

Every session, whatever its vendor, gets Codex's declarations: `~/.codex` and
`<CLUSTER_HOME>/codex` are `vendor_dir` (read and write), `~/.codex/auth.json` is
`credentials` (and so is the user's own `CODEX_HOME` and its `auth.json`, a guard input),
and `.codex` at a tree's top level is `vendor_config` (no writes: the user's own Codex loads
a trusted project's `.codex/`; a tree runs untrusted in a session, so nothing below the top
is loaded there either). `codex` is a guarded child CLI as `claude` and
`agy` are (`codex_child`): refused as a program, behind wrappers and runners, and named in
code the guard cannot read; a plain argument of a data program (`grep -r codex src`, `python3 -m
pytest -k codex`) is not a session and is allowed; `codex --version` is allowed. An unknown
program's bare `codex` is a word only where codex's `VendorFacts.text_args` say, which are
agy's (`pytest -k codex`, `make codex`); everywhere else it is run (`uv run pytest -k codex`,
`pytest codex`, `make * codex`), installed or not.

### 5.5 The self-test

Codex updates on the user's machine. A version and guard run sessions only once they passed the
self-test (`codex_selftest.py`), else `codex_unverified`. The verdict is cached per CLI version
and guard hash in `<CLUSTER_HOME>/codex/selftest/<version>-<hash>.json`, which no session can
write; `guard_hash` hashes `GUARD_SOURCES`, the 24 modules that judge a Codex call (every module
loaded by `python -I -m cluster hook|codex-hook` on every branch, plus `codex_holder.py`,
`codex_selftest.py`, `codex_vendor.py` and `holder.py`, kept equal by
`tests/codex_guard_modules.py`). A change to any guard source invalidates the cached verdict and
triggers a fresh self-test; a failed verdict is retried after 15 min, while a missing user model
catalog (`codex_catalog_missing`) is raised directly rather than cached as a failed self-test.
On a scratch tree and CODEX_HOME, through the real app-server, two model turns: `initialize`
reports the version `codex --version` printed (whole-token match); the hook listed untrusted,
then trusted by its hash; the thread on `untrusted` and the `cluster` profile; an allowed call
gets a hook entry and an approval request (only the expected command is accepted) and runs, a
denied one gets a hook entry, no request, and does not run; then the hook disabled (its file
changed: Codex skips it) and three calls, a shell command, an `apply_patch` and a shell command
with `tty`: each is asked, declined, and writes nothing (gate 2 alone). Each request is tied to
its call through the rollout (item id = call id): the plain command carries no terminal, the
terminal one `tty: true`, the patch names its file; and any item of that turn other than talk
that was not asked about fails it. A new app-server resumes the thread (`initialize` version,
`approvalPolicy` and `activePermissionProfile` checked again). Every command approval must pass
the closed form the holder accepts (5.2): the request fields of a new version are checked before
any session runs on it. Any request other than a command or a file-change approval, and any line
the reader cannot read, fails it. `cluster doctor` shows `verified_version`, the model catalog
state (`models_cache`), and the self-test verdict (`passed`, `failed: <why>`, `not run`) with
`selftest_version` and `selftest_guard`.

### 5.6 Facts the adapter rests on (codex-cli 0.174.0)

| Fact | Where checked |
|---|---|
| `codex app-server` speaks JSON-RPC lines on stdio; `initialize` then `initialized` | probe, smoke |
| A hook in CODEX_HOME's `hooks.json` runs only once trusted; `hooks/list` reports its `currentHash`; `[hooks.state."<key>"] trusted_hash` in config.toml trusts it in the same process | probe, smoke, self-test |
| A hook that exits 1, times out or prints garbage fails OPEN; exit 2 blocks (no item, no request); `ask` and `allow` are not supported | probe |
| Approval policy `untrusted` asks every shell command (`ls` included) and every patch, with the hook dead too; a declined call does not run (`declined`) | probe, smoke, self-test |
| The approval request carries `command` (`<shell> -lc '<cmd>'`) and `cwd` (absolute); a patch's request only `itemId`, its `item/started` the absolute paths ~3 ms before | probe |
| The rollout (`thread.path`) has each `function_call` with its full arguments before the request | probe |
| Tools in the direct mode: `exec_command`, `write_stdin`, `request_user_input`, `apply_patch`, `view_image` (off by config), goal tools; no sub-agent or collab tool with agents off | probe |
| `write_stdin` to a tty process reaches no gate: refused via `tty` | probe |
| `thread/tokenUsage/updated` `last` per model call; input includes cached; output includes reasoning | probe |
| `turn/interrupt` ends a turn at once but leaves a command running; `thread/backgroundTerminals/clean` ends it; stdin EOF ends the app-server and its tools | probe |
| An untrusted project's AGENTS.md, `.codex/config.toml`, `.codex/hooks.json` are not loaded | probe |
| A permission profile's deny entries hold at OS level for an approved command | probe |
| `:workspace` keeps the git dir of the directory Codex runs in read-only; a profile entry naming it `write` lifts that | real order, `codex sandbox` |
| Every `exec_command` carries an absolute `workdir`; the hook's and the request's `cwd` are that directory | smoke, real order |
| `thread/resume` in a new process keeps the context | probe, self-test |
| Each tool command runs in a process group of its own, below the app-server | real order, F1 check |
| The tool shell's environment is the app-server's less `shell_environment_policy`'s excludes | `codex sandbox` (envprobe: 0 mismatches) |
| The profile's read and write entries hold for every path in it (26 cases) | `codex sandbox` (profile-narrowed) |
| A shell `apply_patch` (argument or here-document) is applied by Codex itself | verifier probe |
| The tool shell inherits `CLUSTER_SESSION_MARK` (not one of the default excludes: no `KEY`, `SECRET`, `TOKEN`) | fake; the excludes by `codex sandbox` (envprobe) |
| A profile file entry (`refs/heads/<branch>`, `.lock`) that does not exist yet is writable; the directory around it is not | `codex sandbox` (probe-refs) |
| `/tmp` stays writable under `:workspace` whatever a read entry says; the system `TMPDIR` is not writable | `codex sandbox` (probe-refs) |
| An item's id is its rollout call's `call_id` | smoke2 rollout |
