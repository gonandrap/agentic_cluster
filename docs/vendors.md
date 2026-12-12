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
| `--role-model`, `--role-effort` (order file `models`, `efforts`) | each role's model and effort are checked at push against the order's vendor: `check_model` (`bad_args`) and `efforts` (`bad_effort`); docs/client.md |
| `status`, `status --order`, `report --order`, UI | the order's `vendor`; each session's `vendor` |
| `cluster doctor` | per known vendor: whether this install can run it, its CLI, whether `PATH` has it and where; the `--version` line only for a vendor this install runs (scrubbed environment, 3 s timeout); `--no-vendors` leaves it out (`cluster upgrade`'s polls); for agy also the version the adapter was verified on and the installed version's self-test (`passed`, `failed: <why>`, `not run`) |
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
| `role_model(bundle_model)` | the model a role runs when neither the task nor the order (per role or order-wide) names one | the bundle's |
| `background_wait` | a session can keep `cluster wait` running in the background. False: the supervisor wakes an idle lead with waiting items after `lead_wake_floor_s`, doubled after each wake that left them unread, up to `lead_unread_s` (decisions V33) | True |
| `live_resume` | a live idle session takes a resume's message as it runs. False: a resume stops its process first | False |
| `facts` | the CLI's entry in `harness.VENDOR_FACTS`: its own directories, configuration dirs, login files and in-tree configuration roots, as data on the guard's path; the guard keeps every session from them, whatever its vendor (`harness.vendor_guarded`) | none |

Claude's shapes stay the internal formats: the roster row, the hook payload and exit protocol, the
transcript. The Claude goldens (`tests/golden/launch-*.json`, `settings-*.json`) are unchanged.

## 3. Later phases

- Phase 3, Codex: an adapter on `codex app-server` / `codex queue`, with its hook translation and
  guards.
- Each adds to the interface only the members it needs, and registers its name.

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
    only). A root made by a call ends agy before its next call. A
    repository that tracks one cannot run on agy: there is no allowance; removing it and
    resuming the order is the way out. (AGENTS.md and GEMINI.md are instructions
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
| the tools of no rule kind (`search_web`, browser, sub-agents, `send_message`, `schedule`, `manage_task`, ...) | runs unasked (seen for `search_web`); checked as its result arrives: agy is killed and the order paused |
| any call agy fails by itself (no permission request, no hook entry) | no gate's evidence that it did not run: flagged as unguarded, agy killed and the order paused. With the hook dead this pauses even a call that did nothing; a dead hook is abnormal and pauses anyway |

A session cannot stop the hook itself: signals to processes the guard cannot name (`pkill`,
`killall`, `kill` of a group, of `$PPID` or of a computed pid) are refused for every session by
the guard (`signal_sender`, in the guard follow-up of #65).

With the hook working, the hook denies every tool by name except the shell, the file tools,
`manage_task` (`list`, `status`, `kill`) and `update_steps`.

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
Claude session may edit a repository's skills. A repository that tracks one cannot run agy
sessions: the holder refuses the tree (`vendor_files_in_tree`). On 1.5.27 the probe saw agy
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
4. A new `agy acp` loads the conversation.
5. The hook off (an empty hooks file), one shell call. It must still ask permission. The test
   declines it, and it must not run: gate 2 holds alone.

The test allows a permission request (`allow_once`, never `allow_always`) only for the exact
command its step asked for. Any other request is declined and fails the test.

It takes three model turns on `gemini-3.8-flash`, effort low. It never runs inside a session's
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
