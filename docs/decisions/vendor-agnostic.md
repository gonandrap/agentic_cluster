# Decisions: vendor-agnostic sessions

The decisions in force for running cluster sessions on Claude Code (`claude`), OpenAI Codex
(`codex`) and Google Antigravity (`agy`), grouped by topic. Each entry states the rule, why it
was chosen, what was turned down and, where known, what reversing it costs. The design is in
[../vendors.md](../vendors.md). The history of how each decision was reached is in git.

Ids are stable: code, tests and docs cite them. A gap in the numbering is a decision that was
merged into another entry or is no longer in force.

## Needs your eye first

- [D3](#d3): the contract number stays 1 although `push` gains a flag.
- [D10](#d10): a hook that times out lets the tool call run on Codex and agy.
- [D12](#d12): the Codex login is shared through a symlinked `auth.json`.
- [D13](#d13), [D75](#d75), [D76](#d76): agy runs on the user's `~/.gemini`, with permissions
  off and no sandbox; the PreToolUse hook is its only boundary.
- [D54](#d54), [D80](#d80): guard rules that also apply to Claude orders: the other CLIs'
  homes are refused to reads, and a CLI name in text the guard cannot parse is refused, false
  refusals included.
- [D70](#d70): Codex direct tool mode runs on a snapshot of the user's model catalog; a user
  who never ran `codex` cannot start a Codex order.
- [D71](#d71): a host that dies together with its CLI leaves the turn's tool commands running.
- [D88](#d88): a legitimate change to a tracked `AGENTS.md` or `GEMINI.md` pauses the lead
  until the user resumes the order.

## 1. Interface

<a id="d1"></a>
**D1. The option is called `vendor`.** It is `vendor = "codex"` in the order file,
`cluster push --vendor`, and the columns `orders.vendor` and `sessions.vendor`. An empty or
blank value is refused: `push --vendor ''` is `bad_args`, and `cluster hook --vendor ''` is a
malformed argument. Why: `harness` already names bundles (`harness.py`, `cluster harness`,
design 3.6); one word with two meanings in one interface misleads. Turned down: `harness`,
`cli`, `runtime`. Reverse: rename the flag, the key and two columns.

<a id="d2"></a>
**D2. One vendor per order; the default is `claude`.** Every role of the order runs on it. An
absent flag means `claude`, and an explicit `--vendor claude` is dropped from `args_hash`, so it
is the same push as no flag and a replay of an old push keeps its hash. Why: the smallest
interface that meets the need; the lead's prompts and wake behaviour differ per vendor, so a
mixed cluster needs more design. `sessions.vendor` is stored per session, so a per-task or
per-role override later needs no schema change. Turned down: `task new --vendor`; per-role
vendors in the bundle.

<a id="d3"></a>
**D3. `CONTRACT` stays 1.** The flag is optional and its default is the Claude behaviour, so
old clients and installed bundles keep working. design.md 9.1 says a new `push` flag "needs a
contract change": read here as a change to the written contract (design.md section 2), not to
the number. Turned down: `CONTRACT = 2`, which would refuse every installed bundle (`contract`
must equal it) for no behaviour change. Reverse: bump the constant and the bundles.

<a id="d4"></a>
**D4. Store schema version 2.** `orders.vendor` and `sessions.vendor`, `TEXT NOT NULL DEFAULT
'claude'`, added by `ALTER TABLE` in `MIGRATIONS[2]`. Existing stores migrate in place;
existing rows are Claude.

<a id="d5"></a>
**D5. `sessions.claude_session_id` keeps its name.** It holds the vendor's session id for any
vendor (the Codex thread id, the agy conversation id). Why: a rename touches about 15 modules
and most test files for no behaviour. Turned down: `RENAME COLUMN` to `vendor_session_id`.
Reverse: a mechanical rename.

<a id="d6"></a>
**D6. `effort` and `model` are checked against the order's vendor at push, at `task new` and
at spawn.** Push refuses with `bad_effort`, `task new --effort` with `bad_args`, and
`sessions.spawn` checks `Vendor.efforts` and `Vendor.check_model`. The sets: claude
`low|medium|high|xhigh|max` (`harness.EFFORTS`); codex
`none|minimal|low|medium|high|xhigh|max` (`vendors/codex.py` `EFFORTS`, the values the API
takes, D64); agy `low|medium|high|xhigh|max` (`harness.VENDOR_EFFORTS["agy"]`). A model may
still refuse an effort at start: that is a start failure. `model` is a free string checked
only by the vendor's pattern. Why: an effort the vendor does not take used to pass push and
raise an uncaught `ValueError` at spawn. Known gap: the bundle check of
`vendors.codex.roles.<role>.effort` uses `harness.VENDOR_EFFORTS["codex"]`, which lacks `none`
and `max` ([Open items](#open-items)).

<a id="d17"></a>
**D17. A bundle has one manifest with an optional `vendors` table.** Top-level keys keep their
Claude meaning. `vendors.<name>.roles.<role>.{model, effort, agent}` sets a role's model,
effort and prompt variant. Vendor options: `vendors.codex.sandbox` (`read-only` or
`workspace-write`), `vendors.codex.tool_mode` ([D70](#d70)) and
`vendors.<name>.turn_idle_timeout_min` ([D50](#d50)). The default bundle ships Codex and agy
variants of all four role prompts ([D41](#d41)). Turned down: one bundle per vendor (four
prompts kept in step three times).

## 2. The adapter interface and the canonical formats

<a id="d8"></a>
**D8. Claude's shapes are the canonical internal formats; adapters translate at the edge.**
The roster row, the hook payload, the hook exit protocol and the transcript JSONL stay as
Claude has them. Why: `guards.py`, `hook.py`, the supervisor and telemetry are the safety
model and are well tested; a neutral re-model of all of them would be a rewrite with real
regression risk. Turned down: a neutral event model with three translators.

<a id="d20"></a>
**D20. The registry is module presence plus an `enabled` flag.** `vendors.KNOWN` lists
`claude`, `codex` and `agy`. A name is registered when `cluster.vendors.<name>` exists and
defines `VENDOR`, and accepted (push, spawn, hook) only when that adapter's `enabled` is true.
Why: no second list to keep in step, and an adapter can land disabled. Turned down: an explicit
name-to-class dict (one more edit per vendor); entry points (packaging for an internal seam).

<a id="d28"></a>
**D28. The adapter's process methods are thin primitives that take a `Ref`.**
`vendors.Ref(home, session_id, cluster_id, name)` is built by `sessions.ref_of`.
`start(ref, composed, prompt, *, cwd, env)` returns the short id; the vendor session id comes
from the roster row. `resume(ref, vendor_session_id, message, *, cwd, env, full)` returns
`(short id or None, stderr)`; `full` is the composed session, so a hosted full resume can
rewrite its files. Also `stop(ref, short_id, env, wait)`, `remove(ref, short_id, env)`,
`roster(home, env)` and `settings_carried(ref, short_id, settings_path, env)` (resume guard 2:
Claude reads its saved `respawnFlags`; a hosted vendor answers true). `classify` returns the
error object, not only its code. Why: the guarded-resume logic, adoption by name and copy
detection stay in `sessions.py`, so Claude's behaviour is unchanged and a hosted vendor supplies
only primitives; a hosted vendor finds its host directory from the cluster home, cluster id and
session id. Turned down: moving the guards into the adapter (a rewrite of tested code); passing
the store row (couples every adapter to the schema) or the host directory (Claude has none).

<a id="d29"></a>
**D29. The hosted roster row contract** (written in `roster.py`). `short_id` is the cluster
session id; `session_id` is the CLI's thread id, and a host directory is listed only once that
id is known; `pid` is present only while the host lives; `status` is busy or idle; `state` is
`blocked` while a usage limit has not reset. A hosted `start` waits up to `START_WAIT_S` (60 s)
for the thread id or a failure, and stops the host before raising, so the claimed-start path
sees "id or error" as with Claude. Turned down: rows with an empty `session_id` (the copy and
fork checks would read it as a stranger).

<a id="d25"></a>
**D25. `cluster hook --vendor` translates at the edge; Claude's hook command is unchanged; an
early failure refuses in the vendor's own protocol.** An absent `--vendor` means `claude`, and
Claude's composed hook command carries none, so the settings goldens are byte-identical. With
`Vendor.canonical_hooks` true (Claude) the hook writes to the real streams and `hook_reply` sees
only the exit code; with false, output is buffered and `hook_reply` rewrites code and streams.
A failure before the hook's own logic runs (unknown vendor, an adapter that raises or returns
no payload, malformed identity flags) is, for a vendor whose protocol is not Claude's, always a
refusal sent through `hook_reply`, unless the adapter says the event cannot gate a tool call
(`Vendor.not_pre_tool`, default false). Claude, and a vendor with no adapter, refuse with exit 2
when the argument or the payload names PreToolUse or neither names an event. `cluster.vendors`
imports no `sqlite3` at module level (the hook's allow path is tested for it). Why: each CLI
names its events its own way, so choosing the exit code from the raw payload failed open, and
an agy refusal is exit 0 plus a deny. Turned down: deciding from the payload for every vendor.

<a id="d27"></a>
**D27. A vendor this install has no adapter for is torn down without it and never started.**
Cleanup skips the untrust with a `notes` entry (in the result and the `cleaned` event);
`stop_sessions` ends the rows with a `note` on the event; `remove_task_worktree` skips the
untrust. A claimed start or a resume of such a session is `lost` with reason `unknown_vendor`
(`sessions.VendorMissing`, a `StartFailed`). It is not an environment failure and does not
pause the order: no `resume` could fix it. Why lost is safe: nothing on this machine could have
started a process for it.

<a id="d11"></a>
**D11. Tools an adapter does not know are refused on Codex and agy.** Codex: shell tools map to
`Bash`, `apply_patch` to `Write`/`Edit` ([D38](#d38)), `view_image` to `Read`; MCP tools arrive
as `mcp__*` and go to the guard as on Claude; harmless are the plan and todo tools and the goal
and clock tools; `write_stdin` and `request_user_input*` are refused by name ([D67](#d67)).
agy: the tools of [D76](#d76); every other name is refused, MCP included. Why: agy lists about
60 tools, and an unmapped tool would pass the path guards unseen. Cost: a new CLI version's new
tool is refused until mapped; the refusal names it.

## 3. The session host

<a id="d9"></a>
**D9. A session host process (`cluster host run`) gives Codex and agy the daemon they lack.**
One detached process per session (double fork, its own session and process group). It stays
alive between turns, takes messages from `inbox/` in name order, runs one CLI process per turn
and writes the canonical transcript. An inbox entry it cannot read as text (or a directory) goes
to `inbox/bad/`, an empty one is skipped, so neither blocks the queue. Why: reconcile, the
resume guards, stop and the roster assume a long-lived process with a pid; the host keeps those
semantics, so `sessions.py` changes little. Turned down: one detached process per turn with no
host ("idle" would have no pid, which reconcile reads as a crash); `codex app-server` and `agy
acp` (two protocols, one experimental, neither gates every tool call); agy's long-lived
stream mode (agy only; Codex would still need the host).

<a id="d40"></a>
**D40. The host is started as `<cluster_bin> host run <dir> --stdin`**, or with the running
Python's `-m cluster` when the recorded `cluster_bin` is not an absolute executable path. The
parent waits up to `SPAWN_WAIT_S` (15 s) for the double fork. Why: the host must run the same
code as the hook command.

<a id="d61"></a>
**D61. Host directories live beside the cluster home, not in it.** `layout.hosts_root(home)` is
`<cluster home>.hosts`; a session's directory is `<cluster home>.hosts/clusters/<cid>/<session_id>`.
Why: the Codex sandbox's writable roots include the cluster home (the store, [D66](#d66)); outside
every root, the session's `CODEX_HOME`, `state.json` and transcript are out of the sandbox's
reach. The guard refuses all of `<cluster home>.hosts` as transcripts ([D54](#d54)). Turned
down: a directory under `~/.cache` (a second root to configure and clean).

<a id="d47"></a>
**D47. The host trusts nothing in its directory.** The directory is outside the Codex sandbox,
but an agy session has no sandbox, and the guard alone keeps it out. So the adapter sends the
host its launch on stdin (the composed spec, the CLI's files, the vendor session id from the
store, the caller's process group); the host keeps it in memory and rewrites the CLI's files
atomically before every turn (Codex: `config.toml`, `hooks.json` and `model_catalog.json` in its
`CODEX_HOME`; agy: the files in the tree, [D76](#d76)). A host started without a launch exits 2.
`spec.json` decides nothing for its own host. A resume with no live host is a full resume: the
session composed again, the thread id from the store. For Codex the security settings are
repeated as `-c` overrides (hooks on, sandbox, `approval_policy = "never"`, network, writable
roots, web search and sub-agents off, the shell environment's exclusions, and in direct mode
`model_catalog_json`), which outrank every config file; `CODEX_HOME` and `CODEX_API_KEY` are
excluded from every shell. Turned down: a read-only directory (the CLI writes its own state
there); checksums (they detect but do not prevent, and would sit in the same directory).

<a id="d48"></a>
**D48. A host is live while it holds its lock; a recorded pid is verified before any signal.**
`host.lock` is `flock`ed for the host's life; a second host for the same directory exits;
`running` probes the lock without blocking. A pid from `state.json` is signalled (`live_pid`)
only when the lock is held, the pid is above 1, is neither ours nor in our group, leads its own
process group, started at the recorded `pid_start` ([D83](#d83)), and its command line holds
`host`, `run` and this directory. `state.json` records the running turn's pid, start time and
group as `child`. Why: macOS has no `/proc`, and a reused pid must never read as a live host.
Turned down: `kill -0` on the recorded pid (a reused pid passes); a heartbeat file (a write every
few seconds per session).

<a id="d83"></a>
**D83. Process start times come from `/proc` on Linux and from `ps` on macOS.** On Linux the
host takes `/proc/stat`'s fixed `btime` plus the process's start ticks, in `lstart`'s form; on
macOS `ps -o lstart` in the C locale. Why: procps derives `lstart` from the clock minus the
uptime on each call, so one process's start moved by a second between two calls and a recorded
process never matched a fresh look.

<a id="d31"></a>
**D31. Hosted vendors declare `self_restarts` false and `host_between_turns` true.** Reconcile
gives a hosted session with no pid no restart window and resumes it at once, because nothing but
the supervisor restarts a host. A live process between turns is an idle host, not a session to
stop before a resume ([D84](#d84)). Claude keeps both rules as before.

<a id="d84"></a>
**D84. A resume never stops a live host.** `sessions.resume` of a hosted session whose host
holds its lock posts the message to the inbox, whether the host is idle or mid-turn; the store's
state is not asked. A host that exits between the look and the post is composed again
(`_resume_full`). Why: the store can read idle while the host runs a turn that took a message
before the row moved, and stopping the host then killed that turn.

<a id="d32"></a>
**D32. Turn ends come from the CLI's stream; the host runs the canonical Stop or StopFailure in
process.** A completed turn runs `hook.run(["Stop"], ...)` with the session's identity and
`agent_type = cluster-<role>`; anything else runs StopFailure. Codex's `hooks.json` registers
only PreToolUse and PostToolUse. `Vendor.agent_type` answers the role check from the identity,
because a hosted role prompt is not a named Claude agent. Turned down: a Codex Stop hook (it
fires per turn but carries no failure reason).

<a id="d57"></a>
**D57. A hosted turn's end is not lost.** The host runs the canonical Stop with backoff (one
try, then 0.2 s up to 30 s) while the store is locked. When a resume sees the turn end before it
marked the row `working`, `_ended_meanwhile` applies that end; it waits up to `ENDED_SETTLE_S`
(3 s) for the host to write it, only when a Stop since the resume was recorded. Reconcile ends a
hosted session whose row says `working` while its live host is idle with an empty inbox on the
same turn (`turns`, `turn_ended_at`) for two ticks in a row, applying Stop (StopFailure when the
turn failed) with the identity from the store. Turned down: comparing `turn_ended_at` with the
row's last move (misses the resume race); the host's backoff inside a tick (blocks the tick).

<a id="d53"></a>
**D53. A failure inside a turn pauses the order once, by one path.** The host classifies the
turn's error text with the adapter's `classify`. A usage limit only writes the transcript entry
`sessions.turn_usage_limit` reads (with `|<unix>` when the text names the reset); reconcile
pauses the order from it. With the bundle's `auto_continue`, the host posts itself a continue
message 60 s after the reset. The failures in `host.PAUSES` (`auth_failed`, `cli_missing`,
`config_invalid`, `codex_catalog_missing`, `vendor_files_changed`) pause through
`adapter.note_start_failure`, the path every start failure takes. Any other failure ends the
turn as StopFailure; the host stays up. Why: a host that paused too counted one limit twice in
`attempts`, and a host that exited on every failure would be restarted in a loop while the limit
holds.

<a id="d62"></a>
**D62. A turn is stopped by its CLI's own stop signal, then its process tree and groups are
killed.** The CLI runs in its own session (`start_new_session`). Every `TREE_EVERY_S` (1 s) the
host snapshots the CLI's descendants with their start times (repeated until two looks agree), in
memory only, and notes which of them lead their own process group. A stop sends
`Hosted.stop_signal` (Codex SIGINT, agy SIGTERM), waits `CHILD_GRACE_S` (5 s), then SIGKILLs,
pid by pid, what is left of the tree under `kill_tree`'s checks, the groups those processes led
(`kill_groups`: never the host's own group, an ancestor or a spared group; only a leader that
started no earlier than the turn and is still that process or gone), and the CLI's own group.
The host itself is never killed. The same kill runs after any interrupted turn and after every
agy turn. A SIGINT stop has no terminal event: it is recorded as a stop ("stopped mid-turn"),
never a failure. Stdout is read to its end in every path. Why: SIGTERM to `codex exec` orphans
its running tool command, SIGINT makes it kill the command and end (probed); agy exits at once
on SIGTERM and leaves its tool command behind; tool commands run in their own sessions, so a
process one orphans at once is reparented to init before a snapshot sees it and is reached only
through its group. Turned down: killing the CLI's group alone (the tool command is in another
session); SIGTERM then SIGKILL for Codex (leaves the tool command running); SIGINT for agy (its
effect not probed). Residual: a process that leaves its group (`setsid`) between two snapshots
escapes.

<a id="d50"></a>
**D50. A silent turn is killed: an idle-output timeout, no wall-clock limit.** A turn with no
output on stdout or stderr for N minutes is killed with its tree and fails as `turn_timeout`,
which reconcile handles as any failed turn. N is `CLUSTER_TURN_IDLE_TIMEOUT_MIN` in the host's
environment, else the bundle's `vendors.<name>.turn_idle_timeout_min` (a positive whole number),
else 30. Why: long honest turns exist; silence is the signal. Turned down: a wall-clock limit per
turn.

<a id="d71"></a>
**D71. A turn a dead host left running is killed only when it is verified as this session's
live CLI, and then only its live descendants.** A new host, `stop` and `remove` call
`host.kill_child` when no host holds the lock. It signals the recorded CLI only when every check
passes: pid above 1 and not ours; started at the recorded time; runs the vendor's CLI; its
command line carries every marker of this session the caller knows from the store
(`Hosted.child_markers`: for Codex the host directory, in the
`-c shell_environment_policy.set.CLUSTER_HOST_DIR=...` override, and `-C <cwd>` when the caller
has the tree; for agy `--log-file <host dir>/agy.log`); its parent is pid 1 or this directory's
verified host. Then it kills, under `kill_tree`'s checks, the processes that are the CLI's
descendants now, by parent chain in a snapshot taken at that moment, then the CLI's own group
when it leads a live group that is neither ours nor the caller's. Otherwise nothing is signalled
and the host log says why. Nothing on disk names a victim: `state.json` holds no process tree,
and a recorded group id is never signalled. Why: `state.json` is a file an unsandboxed session
can write; the markers come from the store, never from `state.json`. Cost: a host that dies
(SIGKILL, a crash) while its CLI also dies leaves the turn's tool commands running until they
end; where an init subreaper other than pid 1 adopts orphans, a dead host's turn runs to its end.
Residual: sessions sharing one tree (the lead and reviewers in the clone) could name each
other's orphaned CLI through a forged `state.json`. A session runs as the user and can signal the
user's processes by itself anyway; the aim is that the cluster is never the tool for it. Turned
down: killing from a recorded tree or group (any process or group of the user could be named);
an environment marker (not visible in `ps`); a `-c` key Codex does not know (refused under
`--strict-config`); a signed record (the key would sit where the session can read it).

<a id="d87"></a>
**D87. A hosted turn's zsh reads no user startup file.** agy and Codex run tool commands with
the user's login shell, and zsh reads `$ZDOTDIR/.zshenv` (default `~/.zshenv`) before the
command the hook saw. Every agy and Codex turn gets `ZDOTDIR=<host dir>/zdotdir`, an empty
directory the host owns; one found with anything in it is moved aside (`zdotdir.bad-<time>`),
never emptied, and a fresh one made. Claude sessions are unchanged. `/etc/zshenv` and a non-zsh
login shell's own files stay residual (vendors.md section 4).

<a id="d16"></a>
**D16. The host writes hosted usage as canonical transcript entries, one per turn.** Telemetry
keeps one code path. `api_calls` counts turns, and the cache-write 5m/1h split is zero (Codex
cache writes are recorded unsplit; agy reports none). Per-vendor usage: Codex [D63](#d63), agy
[D74](#d74).

<a id="d93"></a>
**D93. A turn stopped mid-way keeps the usage its CLI had counted.** Codex states a turn's usage
only at `turn.completed`, and agy only in `result`. When a turn ends with no total, the host takes
what the CLI recorded so far: for agy, the usage of the `step_update` `agent_response` steps
(`DONE`) added to the thread's last totals; for Codex, the last `token_count`
(`info.total_token_usage`) in the thread's rollout under its `CODEX_HOME`, read from the end. It
is recorded only when it is above the last totals, and it becomes the thread's last totals, so the
next turn's delta stays right. The row ends as a stopped Claude session's does: `working` with
`stopped_at`.

<a id="d90"></a>
**D90. A hosted session's transcript is its host's, recorded at composition.** `sessions.py`
records `<host dir>/transcript.jsonl` as the session's `transcript_path` when it composes a
hosted session (a start and a full resume), before any hook can run; the hook records a path only
when none is set. Why: the first payload's `transcript_path` is the CLI's own file (for Codex the
rollout, which usage is not read from), and an agy session stopped early may never send one.

<a id="d89"></a>
**D89. A hosted session's transcript outlives its remove and the order's cleanup.** `remove`
stops the host, deletes the rest of its directory and leaves a `removed` marker the roster skips.
Order cleanup empties each session's host directory but `transcript.jsonl` (the inbox, state, raw
stream, logs and CLI home go, a Codex rollout and login link included) and leaves the marker; a
directory left with nothing is removed. Why: `count_final_usage` reads the transcript after the
remove, and the store's `transcript_path` must keep naming a file.

## 4. The guard

<a id="d10"></a>
**D10. Hooks are the guard on every vendor; the timeout gap is accepted.** Codex and agy both run
a pre-tool hook, and both let the call run when the hook errors or times out. A wrapper turns
every hook crash into a refusal (Codex: `harness.fail_closed`, exit 2; agy: [D82](#d82)), which
leaves only a timeout: Codex gives a hook 600 s, agy 30 s, and the hook's own deadline is 8 s
([D68](#d68)). Further mitigations: the Codex sandbox, the pre-push hooks, the supervisor as sole
merger; agy has no sandbox ([D75](#d75)). Turned down: refusing to support vendors whose hooks can
fail open.

<a id="d42"></a>
**D42. For every order, the guard refuses writing the other CLIs' in-tree configuration and
running the other CLIs.** `vendor_config` refuses a write to `.codex`, `.agents`, `.agent`,
`_agents`, `_agent` (any case, through links, by every tool) or `AGENTS.override.md`, anywhere.
`vendor_child` refuses running `codex` or `agy` (as `claude_child` refuses `claude`), except
`--version` and `--help`. On a fully parsed line, `make|just|task|rake|ninja` targets and a
package manager's install, remove or show subcommand at its real position (known options skipped
with their values; an unknown option voids it; never `run`, `exec`, `x`, `dlx`) name packages,
not runs. `cmake -E`, `bazel run`, `npx`, `uvx`, `pipx run`, `npm exec`, `env` and `xargs` stay
refused, and so does a program word whose name comes from a substitution or a glob
(`$(which codex)`, `.../cod?x`). A make target's recipe is not seen by the hook. Why: a Codex
session in a trusted tree would load a `.codex/config.toml` it wrote, which could switch hooks
off, and agy loads hooks from all four roots ([D81](#d81)). The rule applies to Claude orders too;
no Claude golden changed. A CLI name in text the guard cannot parse: [D80](#d80).

<a id="d54"></a>
**D54. The other CLIs' homes are refused to reads and writes, by every tool, by given and real
path.** `vendor_home` covers `.codex` and `.gemini` under the user's home, the Codex home named
on the hook command ([D45](#d45)), and the `$CODEX_HOME` of the hook's own environment, each with
its real path; a shell word expanding `$CODEX_HOME`, and interpreter code naming it, are refused
as the home is. A home at or above the session's trusted places (the user's home, the cluster
home, the own tree, all from the hook command, never the payload's cwd), or under the cluster
home, is left out of that rule, but its logins and transcripts stay refused.
Transcripts (`transcripts`): `~/.claude/projects`; each Codex home's `sessions`,
`archived_sessions`, `history.jsonl` and `log`; `~/.gemini/tmp`;
`~/.gemini/antigravity-cli/{conversations,brain,log}`; all of `<cluster home>.hosts`.
Logins (`credentials`): each Codex home's `auth.json`; `~/.gemini/oauth_creds.json` and
`google_accounts.json`; any file under `~/.gemini/antigravity-cli/` whose name matches
`cred|token|oauth|auth|account|secret|session_key|api_?key`; each Claude dir's
`.credentials.json`; any `mcp-oauth-tokens.json`; `.env` or `.env.*` in a Claude dir or CLI
home. Each is checked on the given and the real path, with any tool; a recursive reader or a
Grep/Glob prefix above one is refused; a glob is refused when its literal prefix or real path
reaches a guarded root or one of its first matches links to a guarded place. A Bash read also
checks a link's real path for the read-guarded rules (transcripts, credentials); a real path is
resolved once per path per process, and not for option words. The MCP refusal list includes
`vendor_home` and `vendor_config`. `~/.claude` keeps its own shape: reads allowed except
transcripts and logins. Why: the other homes hold hooks, rules and instructions a session could
copy into a tree it controls. These refusals apply to Claude sessions too. Turned down: treating
the other homes as `~/.claude` (readable), which left every CLI's config, rules and memory open;
an allowlist of readable files per home (every CLI release adds files).

<a id="d45"></a>
**D45. The user's Codex home is named on the hook command.** Compose resolves `$CODEX_HOME`
(else `~/.codex`) through its symlinks (`Vendor.user_dir`, from the supervisor's environment) and
writes it as `--vendor-home` (`CLUSTER_VENDOR_HOME`), as Claude's `--config-dir`; the session's
environment never supplies it. The same path is recorded in the host's spec and is what the
session's `auth.json` links to, so the login the session uses is the one the guard protects. The
guard holds both the named path and its real path. Claude's hook command names none (known gap,
[Open items](#open-items)).

<a id="d72"></a>
**D72. The guard reads commands as the shells that run them, names as the volume compares them,
and places by their real paths.** Every vendor, Claude included.
(a) zsh: Codex runs shell calls as `zsh -lc` on macOS, and Claude Code's Bash tool and agy use
the user's shell, while the guard models POSIX/bash. One rule, `zsh_syntax`, refuses the zsh-only
constructs that run code or name a program: parameter flags and forms (`${(e)...}`, `${~x}`,
`${=x}`, `$~x`, nested `${${x}}`), `$[...]`, `=prog` at a word's start, a `(` that continues or
opens a word inside a command's words (glob qualifiers, `=(...)`; function definitions,
`[[ ( ) ]]` and `case` patterns excepted), `>!`, the builtins `repeat`, `foreach`, `zmodload`,
`autoload`, `setopt`, `unsetopt`, `emulate`, `sched`, `zpty` and the like, `print -z|-s`,
`set -o` with a name bash does not know, and assignments to zsh's special hashes (`aliases[x]=`,
`options[...]=`, `functions`, `commands`, `mapfile`...), here-documents included. `noglob`,
`nocorrect` and `-` are read as wrappers. Why: these are rare in agent-written commands, and
modelling zsh's expansions is a second parser. Turned down: parsing zsh.
(b) A bash array assignment `x=(...)` makes `x` unknown. git's subcommand and gh's command group
must be a plain literal word (no expansion, substitution, glob, brace or `~`), and git's global
options hold no expansion. The session pre-push hook takes the task from the pushing worktree's
own git dir: a task's worktree pushes only `work/<cluster>/<task>` or `<task>-r<n>`.
(c) Names are folded (NFC, then case-folded) on every platform before they are compared: program
names, git and gh subcommands, guarded path components and guarded places (`.Claude/settings.json`,
`.GIT/config`, `~/.CODEX`). Chosen over a volume probe (a stat at hook start, possibly different
for the tree and the homes); on a case-sensitive volume folding only refuses more.
(d) "Inside the own tree" is decided on real paths: the payload's cwd, `cd` targets (logical `..`
then links resolved; `cd -P` and a path's own `..` physically) and `git -C` are resolved, and a
path's real path is taken from the unnormalised path. A real path is read back in the rules'
names only through the cluster home's own pair and write areas whose real path is at, under or
above no guarded place; the guarded rules are also checked on the bare real path. `TMPDIR` is a
write area only when it is a directory, not a link, the user's and writable by no one else, and
not at or above the user's home, the cluster home or the own tree. A temporary root never covers
the cluster home or `<cluster home>.hosts`.
(e) A recursive reader that follows links (`grep -R`, `rg -L`, `find -L|-follow`, `ls -RL`,
`du -L`, `tar -h`, `cp -RL`, `rsync -L|-k`, `zip` without `-y`, `scp -r`) has its roots walked
within the entry budget (`.git` aside) and every link's real path checked; over budget refuses.
`ls -R` is a recursive reader. Turned down: refusing every follow flag (`grep -R` in a clean tree
is ordinary).
Reverse: each part is one function in `guards.py` or `hook_shell.py`.

<a id="d73"></a>
**D73. An opaque program word is checked as git and as gh, and every refusal of those guesses
stands; reserved words count only as plain source.** A program word the guard cannot read
(`$(echo git)`, `` `which gh` ``) is checked as git and as gh, and each refusal stands, the
opaque-verb one included. The words of a `[[ ... ]]` conditional are operands read as paths,
never a program (a substitution in it is still checked as its own command line). A reserved word
counts only as its plain source (`_keyword`: unquoted, unescaped): a quoted `"[["`, `'{'` or
`"if"` is a program and gets the program checks. A `[[` conditional must end with its own plain
`]]` as the command's last word, else the command is refused. Turned down: waiving a guess's
refusal by matching its detail text (it let `$(echo git) $x origin HEAD:main` through).

<a id="d80"></a>
**D80. The mention scan has no exemptions: a CLI's name in text the guard cannot parse is
refused.** In interpreter code, an opaque program, a substitution's output and an unparsed line,
the scan is two plain word matches (case-insensitive), with nothing removed first:
`claude_child` `(?<![\w.-])claude(?![\w.-])|claude-code\b(?!-)|claude/versions` and
`vendor_child` `(?<![\w.-])(codex|agy)(?![\w.-])|@openai/codex(?![\w-])`. False refusals are
accepted (`python3 -c "print('the agy tool')"`, `python3 -c "import codex"`); the refusal tells
the model to put such code in a file. The allowances for a package or target named as a plain
argument exist only where the shell line is fully parsed and the word is an argument of a known
non-exec subcommand ([D42](#d42): `npm install @openai/codex-sdk`, `pip install claude-sdk`,
`make codex`). Why: interpreter code cannot be told from a run safely
(`subprocess.run('env codex exec hi'.split())`). Turned down: exemptions inside the scan (each one
reviewed, such as removing import statements first or a lookbehind on `@openai/`, was a bypass).

<a id="d68"></a>
**D68. The hook's work is bounded, and over any bound it refuses.** One budget block:
`CHECK_DEADLINE_S` (5 s), `MAX_GLOB_ENTRIES` (20 000), `MAX_GLOB_WILDCARDS` (4), `MAX_REALPATHS`
(4096), `MAX_SCAN` (1 000 000); globs are expanded by the guard within the entry budget; over any
budget the call is refused (`over_budget`). Then one hard deadline outside every blocking call:
`hook.main` arms `setitimer` for `HOOK_DEADLINE_S` (8 s) on a PreToolUse call and, when it fires,
writes the vendor's refusal (`hook_reply`) and exits. A path under a real automount point is
refused by prefix: macOS `/net`, `/System/Volumes/Data/home`, and `/home` when it resolves there;
none on Linux. Why: a hook that times out fails open on Codex and agy ([D10](#d10)). Turned down:
a thread watchdog (cannot interrupt a blocked `stat`); refusing every `/home` path (Linux users
live there).

## 5. Codex

<a id="d12"></a>
**D12. Each Codex session has its own `CODEX_HOME`; the login is `CODEX_API_KEY`, else a symlink
to the user's `auth.json`.** The home is `<host dir>/codex-home`. The link points into the
resolved user home of [D45](#d45); a file the CLI put in place of the link is kept. Why per
session: it is the only switch that keeps the user's global `AGENTS.md`, hooks, rules and
memories out, and the cluster's hooks out of the user's home. Risk: Codex's docs warn against
sharing `auth.json`; a refresh may replace the link with a stale copy. Outcome: `auth_failed`,
the order pauses, `resume` after a re-link. Turned down: the user's real `CODEX_HOME` with
`--ignore-user-config` (their global instructions and hooks would still load, and the cluster's
hooks would need untested `-c` overrides).

<a id="d35"></a>
**D35. The Codex model and effort go in `config.toml`, never `-m`.** With no order or task
model, `vendors.codex.roles.<role>.model` is used, else the CLI's default; the bundle's top-level
(Claude) model never reaches Codex (`Vendor.role_defaults`). The integrator takes the worker's
vendor model and effort, as its top-level `inherit` does.

<a id="d55"></a>
**D55. Codex projects are untrusted, and a tree tracking Codex's project files is refused.**
`[projects."<cwd>"] trust_level = "untrusted"`: Codex layers a project's `.codex/config.toml`
only for a trusted project, so a file the session or the repository put there is never loaded.
An order whose vendor is Codex, and each of its task worktrees, is refused at setup
(`bad_tracked_settings`, nothing pushed) when the tree tracks `.codex/config.toml`,
`.codex/hooks.json` or anything under `.codex/rules` (`Vendor.tracked_refused`, empty for
Claude). Turned down: trusting the project with the guard refusing writes to `.codex/` (a tracked
file is there before any write).

<a id="d65"></a>
**D65. Codex gets mail mid-turn, and the tree's `AGENTS.md` chain in its instructions.**
PostToolUse `additionalContext` reaches the model (probed), so `mid_turn_mail` is true and mail
to a working Codex session goes with its next tool call, as for Claude. Codex reads `AGENTS.md`
only for a trusted project ([D55](#d55)), so the adapter appends the tree's chain (repository root
to cwd, `AGENTS.md` files only, no links, at most 32 KiB) to `developer_instructions` under
`# Project instructions (AGENTS.md)`, read again before every turn (`Hosted.turn_files`). Turned
down: trusting the project to get `AGENTS.md` (it would also layer the tree's
`.codex/config.toml`); holding mail to the turn's end (a working session would see it one turn
late).

<a id="d64"></a>
**D64. Codex configuration is strict, and a configuration the API refuses pauses the order.**
Efforts are the seven the API takes ([D6](#d6)); others are refused at compose. A turn the API
refuses for its configuration (an effort or model it does not take: HTTP 400) is
`config_invalid`, an environment failure that pauses the order (`adapter.ENV_FAILURES`,
`host.PAUSES`). Every turn passes `--strict-config`, so a key the CLI no longer knows stops the
turn instead of being ignored. Sub-agents are off through a known key, not `features.multi_agent`
(unknown to the CLI). No `-c` key holds a path or a name: the per-project trust stays in
`config.toml`, and the marker key of [D71](#d71) is a fixed name. Turned down: retrying a 400 (the
same configuration fails again).

<a id="d66"></a>
**D66. Codex writable roots: the worktree's own gitdir and the cluster home, from the layout.**
Default sandbox `workspace-write` with network on. A task worktree gets
`[<clone>/.git/worktrees/<name>, <cluster home>]`; the clone gets `[<cluster home>]` alone (its
git reads work; no clone role commits). The gitdir is never taken from git run in the session's
tree: the worktree's `.git` must be a plain file naming a directory directly under
`realpath(<clone>)/.git/worktrees/` whose `gitdir` file points back at it; anything else fails
the start (`worktree_invalid`, the row lost). No git command runs. The cluster home must stay a
root (the store), and it holds the clone's `.git`, so `.git/config`, `.git/hooks/` and `info/`
stay writable to the sandboxed shell through it. That is parity with Claude sessions, which have
no sandbox: the hook's `git_config`, `git_config_override` and `git_hooks` rules and
`ensure_guard` protect them on every vendor. The sandbox is defence in depth for paths outside
the cluster home, not a boundary inside it. Turned down: the cluster directory alone (every verb
that writes the store would fail); the common dir as a root (not needed, and writable anyway);
`git rev-parse` or `git worktree list` (the session can rewrite `.git` files and the clone's
config could run code).

<a id="d67"></a>
**D67. Codex payloads are read as the real CLI sends them; a shell call runs where its `cwd`
says.** Every shell call is `Bash {command}`; `apply_patch` is `apply_patch {command}`;
PostToolUse `tool_response` is a string; the payload's `cwd` is the command's directory (its
`workdir` resolved). The adapter marks the canonical payload (`cluster:cwd_is_the_commands`) and
the guard refuses a shell call whose `cwd` is outside the session's own tree and write area
(`cwd_outside`). `write_stdin` (it fires no hook) and `request_user_input*` (nobody answers) are
refused by name. Safety is never derived from `item.*` stream events, and a PreToolUse with no
PostToolUse is normal. A rewritten input (`updatedInput` from a bundle step) is refused for
Codex: it is in the canonical shape, and Codex applies one only with an "allow". Turned down:
following `workdir` in the guard (the CLI's own `cwd` is the one it runs).

<a id="d38"></a>
**D38. One Codex hook call may be several canonical calls.** `Vendor.hook_payloads` returns a
list. An `apply_patch` is checked once per path (`Add File` as Write; `Update File`,
`Delete File` and `Move to` as Edit), and the first refusal refuses the call. A shell argv
`[<shell>, -c|-lc, script]` is its script; another argv is joined with shell quoting; a `workdir`
becomes a `cd <workdir> &&` prefix. Deferred verbs of a multi-payload call are recorded only when
every payload is allowed. A payload naming the tool `cluster:refusal` (the adapter's refusal
sentinel) is refused for any vendor. `hook_payload` stays for single-call vendors.

<a id="d51"></a>
**D51. A Codex shell call is a patch only in two plain forms; any other shell call naming
`apply_patch` is refused.** The forms: the argv `[apply_patch|applypatch, <patch>]` with nothing
else, or a script that is wholly one `apply_patch <<TAG ... TAG` heredoc whose body has no line
equal to its tag and, with an unquoted tag, no `$`, backtick or backslash. Any other shell call
matching `apply_?patch` or `*** Begin Patch` (any case) is refused (`apply_patch_shell`), with a
message telling the model to use the patch tool or a plain form. The guard refuses
`apply_patch`/`applypatch` run as a program anywhere on a line (`sh -c`, an absolute path), for
every vendor. An `Edit`/`Write` with a `file_path` is checked by that path and by any patch
headers in its content. Turned down: parsing the shell to find `apply_patch` inside a longer line
and following `cd` to resolve its paths (the shell changes directory in too many ways).

<a id="d52"></a>
**D52. Codex tool input is read as Codex reads it, and anything else refuses.** Patch text: split
on `\n` only, one trailing `\r` dropped, each line trimmed of Unicode White_Space (Rust's
`lines()` and `trim()`), markers in any case. Another line or paragraph break (`\x0b`, `\x0c`,
`\x1c`-`\x1e`, `\x85`, U+2028, U+2029, a lone `\r`), a control character in a header path, an
unknown `***` line, or more than `MAX_PATCH_PATHS` (5000) headers refuses the patch. Shell tools:
per tool the keys that may carry its command (`SHELL_TOOLS`, the one Codex runs first); several
present and different refuse; a key outside `SHELL_HARMLESS_KEYS` holding a string, list or
object refuses; the `shell` key, and an argv's shell, must be a system shell (`/bin/sh`,
`/bin/bash`, `/usr/bin/bash`, `/bin/zsh`, `/usr/bin/zsh`, `/bin/dash`) or a bare shell name. A
payload without `hook_event_name` takes the event its hook command names; neither refuses.
Turned down: ignoring unknown keys (Codex accepts them silently; one could carry the real
command).

<a id="d70"></a>
**D70. Codex runs in direct tool mode, and a shell call runs only as the rollout records it.**
In the models' own code mode the model writes one JS `exec` program whose nested
`tools.write_stdin` fires no hook, so a `tty` process could be fed any text unseen, and no switch
removes `write_stdin`. In direct mode every tool is a top-level call, and the pending call is
already in the rollout when PreToolUse runs. Chosen: direct mode by default (bundle
`vendors.codex.tool_mode`: `"direct"` or `"code"`). Compose copies the user's
`models_cache.json` (from the resolved home of [D45](#d45)) with every model's `tool_mode` set to
`direct`, all else kept, into `<codex home>/model_catalog.json`, named in `config.toml` and as a
`-c` override; the host rewrites it before every turn. No readable catalog with a model fails the
start as `codex_catalog_missing` ("run `codex` once so it writes its model catalog"), an
environment failure that pauses the order like `cli_missing`. The PreToolUse hook command carries
`--tool-mode direct --codex-home <h> --codex-cwd <tree>` (`Vendor.hook_flags`), and the adapter
refuses a shell call unless the rollout backs it exactly: the transcript inside this session's
own Codex home by real path; the call found in the rollout's last 4 MiB within 2 s; an
`exec_command` with known argument keys of their types; no `tty`; the same `cmd`;
`sandbox_permissions` at most `use_default`; a system shell; and `workdir` resolved from the
session's tree equal to the payload's `cwd`. The full list is in vendors.md 3.3. Why: it closes
the one way a session could run text no hook saw, with facts the CLI writes before the hook runs,
in a file the session can neither write nor name. Cost: the catalog is a snapshot taken at
compose time, so a model the CLI learns of later is missing until the session is composed again;
a model the catalog lacks may run in code mode, where the cross-check finds nothing and every
shell call is refused (fails closed, visibly); a user who never ran `codex` cannot start a Codex
order. Turned down: code mode with the gap documented; refusing `tty` from the payload (code
mode's payload has none); the binary's bundled catalog (`codex debug models --bundled` lists
other models than the account's); writing the catalog once at clone setup (a stale copy shared
by every session); cross-checking `apply_patch` (its payload already carries the whole patch).
Reverse: set `vendors.codex.tool_mode = "code"` in the bundle.

<a id="d63"></a>
**D63. Codex usage is cumulative per thread; the host records the difference.**
`turn.completed.usage` is the thread's running total, with cached tokens inside `input_tokens`
and reasoning inside `output_tokens` (probed). `parse_event` emits `usage_total`; the host keeps
the last totals per thread in `usage-totals.json` and `Hosted.turn_usage(total, previous)` gives
the turn's delta (no previous, or another thread: the totals themselves). Turned down: reading
the rollout for per-call usage (a second source); treating the total as per turn.

## 6. agy

<a id="d74"></a>
**D74. agy runs as a hosted vendor: one `agy` process per turn, the message on stdin.** agy has
no long-lived headless mode: one process runs one turn and exits, and `--conversation <id>`
resumes it with the same context. The argv: `agy --output-format stream-json --input-format
stream-json --dangerously-skip-permissions --agent cluster-<role> --log-file <host dir>/agy.log
[--model m] [--effort e] [--conversation <id>]`, run in the tree. The message is one NDJSON line
on stdin, `{"event": "user", "message": {"content": "<text>"}}` (`Agy.stdin_text`), never in the
argv, which `ps` shows to every local user. Capabilities: `mid_turn_mail`, `background_wait`,
`self_restarts` and `canonical_hooks` all false. Session id: the `init` event's
`conversation_id`. Usage: `result.usage` is the conversation's running total, turned into per-turn
deltas; `cache_read_tokens` is outside `input_tokens`; `thinking_tokens` counts as output. Efforts:
`harness.VENDOR_EFFORTS["agy"]`; no model means the CLI's default. Stop: SIGTERM ([D62](#d62)).
Turned down: a long-lived interactive process through a pty (no stable protocol); the message as
an argument (visible in `ps`).

<a id="d13"></a>
**D13. agy runs on the user's `~/.gemini`.** No setting moves its home, and a different `HOME`
loses the login. So the user's global rules (`~/.gemini/AGENTS.md`), plugins and global hooks
load, and `user_memory: exclude` is not enforced for agy. The guard refuses the session every
read and write of `~/.gemini` ([D54](#d54)). Turned down: another `HOME` (no login).

<a id="d75"></a>
**D75. No `--sandbox`; the PreToolUse hook is agy's only boundary.** Probed: `--sandbox` refused
`ls ~/.ssh`, but a command wrote a file outside the tree, read `~/.gemini/settings.json` and
reached the network. It confines nothing the cluster relies on, and a partial sandbox would make
refusals harder to reason about. Turned down: `--sandbox`; a cluster-made `sandbox-exec` profile
(macOS only, untested). Stated as a weaker point in vendors.md section 4.

<a id="d76"></a>
**D76. Permissions are off, every tool goes through the hook, the agent file narrows the tools,
and the session's files are rewritten before each turn and compared after it.**
`--dangerously-skip-permissions`: no prompt can stall a headless turn, and a hook deny still
blocks (probed). Tool mapping, by the names the hook sees: `run_command` `{CommandLine, ...}` to
Bash (no cwd parameter: the shell starts in the tree; `IsDaemon` and unknown keys refused);
`read_file`, `write_file`, `edit_file` to Read, Write, Edit; `manage_task` `list`/`status`/`kill`
and `update_steps` harmless; every other name refused. `.agents/agents/cluster-<role>.md` carries a
`tools:` list of those six, less the file tools a role's `deny_tools` takes away (the three MCP
tools cannot be removed and are refused). `inheritCustomizations: false` is never used: it also
drops the workspace hooks (probed). The files (`.agents/hooks.json`, the agent file) live in the
tree, so: the guard refuses writes to `.agents/` ([D42](#d42)); both are in `.git/info/exclude`,
and a tree tracking the hooks file is refused at setup; the host rewrites them before every turn
and compares them after it. Which files are the adapter's is decided by the composed path, never
a resolved one. They are written and read back by descriptors walked from the tree down
(`O_NOFOLLOW` at each step, the temp file and the rename relative to the last directory), so a
link anywhere on the way fails the walk; a link at the file's own name is replaced. The host kills
what each turn left running before it writes ([D62](#d62)). A change, a removal or a link is
`vendor_files_changed`, which pauses the order. Turned down: `~/.gemini/config/hooks.json` (the
user's global file, shared by every agy use); trusting the files between turns without a check.

<a id="d77"></a>
**D77. The agy hook learns whom it serves from the turn's environment.** agy runs a hook with its
own environment, cwd `<tree>/.agents` and the payload's `cwd` as the tree (probed). For each turn
the host strips inherited `CLUSTER_*` and sets `CLUSTER_HOME`, `CLUSTER_SESSION`, `CLUSTER_ROLE`,
`CLUSTER_BRANCH` and the homes from the launch, so `hooks.json` names no one and sessions sharing
a tree share it safely. No other identity path exists. Turned down: identity in the hooks file
(two sessions in one tree would overwrite each other's); a lookup by conversation id (unknown
before the first `init` event).

<a id="d82"></a>
**D82. A hook that fails is a deny: the agy wrapper forwards one decision object only.** agy fails
open on a hook that exits 2, crashes or prints nothing (probed). The composed command is
`/bin/sh -c '<script>'`, run by `/bin/sh` by name whatever the user's shell. It prints the hook's
stdout only when the hook exited 0 and printed, on one line, `{"decision":"allow"}` or
`{"decision":"deny","reason":"..."}`; otherwise it prints its own deny. It always exits 0. POSIX
sh only: no jq, no python; the script holds no single quote (an install path holding one is the
exception). The hook's own deadline (8 s) is inside agy's timeout (30 s); a wrapper that hangs past
it still lets the call run ([D10](#d10)).

<a id="d81"></a>
**D81. agy's four customization roots are watched around every turn.** agy loads `hooks.json`,
`mcp_config.json`, `rules/`, `skills/`, `plugins/` and `agents/` from `.agents/`, `.agent/`,
`_agents/` and `_agent/` (probed: a hook in each ran for one call). The guard refuses writes to
all four ([D42](#d42)). The host lists the four roots by descriptors, no link followed, before and
after every turn. Expected there: its own composed files and the directories leading to them, a
host's in-flight temp file, and a file a sibling host of the same tree composed, only with the
content whose hash that host's `spec.json` records (`file_hashes`, written at composition).
Anything else is `vendor_files_changed`; before a turn the path is named and nothing is removed. A
role's agent file is never accepted by its name alone. Turned down: accepting `cluster-<role>.md`
for every role (a session could plant another role's prompt).

<a id="d91"></a>
**D91. A removed hosted session takes its composed files out of the shared tree.** `remove` (the
one path an ended, lost or dead session goes through) deletes, by descriptors from the tree down,
each file its host composed, before the spec: never a file another live host of the tree also
composed (the shared `hooks.json`), and never one whose content is no longer what it composed (left
for the other hosts' check to report). A checking host meets only "spec and file", "spec, no file"
or "neither". Why: a reviewer's leftover `cluster-reviewer.md` with no spec to account for it
paused the lead after every review. Codex composes nothing in a tree.

<a id="d88"></a>
**D88. Rule files (`GEMINI.md`, `AGENTS.md`) are held to a baseline that only the client's resume
moves; a worker's own worktree is not checked.** agy loads them as rules from every directory
between the turn's cwd and the tree's root. The host runs no git for this. (a) A worker's rule
files in its own task worktree are not checked (`rule_files` is empty in its spec): they change
only its own later instructions, and the hook still guards every call. (b) Every other agy session
(the lead and reviewers on the clone, the integrator) holds its tree's rule files to a baseline
taken at composition (`rule_baseline`, kept in the host directory as `rules.json`); any difference
before or after a turn is `vendor_files_changed`, naming the path. (c) The baseline never moves by
itself, a legitimate new integration head included. The supervisor does not lift this pause
(`AUTO_RESUMED` is the usage limit and the hook self-test only). At the pause the host records the
hashes it found and the paths it named (`rules-pending.json`). The client's `resume` of the order
(`host.accept_rules`) makes each session that recorded one take those hashes as its baseline, only
if the files still hash the same; if anything changed since, the order stays paused, the result
lists the paths (`changed_since_pause`) and the record is updated, so the next resume accepts that
state. Cost: an integration that edits those files pauses the lead once per change. Turned down:
running git to tell tracked files (session-writable repository configuration reaches git through
too many keys); re-baselining when the supervisor moves the clone to a new integration head (it
read the new baseline from disk, so a file a session changed beside it was accepted).

<a id="d79"></a>
**D79. agy needs no trust step.** A fresh tree loads `.agents/hooks.json` headless with no prompt
and no flag (probed); the hosted base's `trust` does nothing. Every turn sets
`AGY_CLI_DISABLE_AUTO_UPDATE=1`; it does not stop the updater ([D94](#d94)).

## 7. Supervisor behaviour for hosted vendors

<a id="d56"></a>
**D56. A lead without background wait is told to end its turn and woken only for what concerns
it.** Its prompt says to end the turn instead of running `cluster wait` in the background
([D41](#d41)). The supervisor wakes it (by resume) only for an item `cluster wait` would print for
it that its own turn did not cause (its own `session` moves, its own question, its explicit
escalation or task cancel, the order's start and complete moves), for mail, or for an undelivered
answer. Wakes are at least `lead_wake_floor_s` (20 s) apart; after `lead_wake_tries` (3) wakes
that leave its read cursor still, it is woken only on design 3.4's `lead_unread_s` delay until the
cursor moves. The wake count is kept in the store (`supervisor/<sid>/wake`). Why: counting any
event past the cursor, the lead's own working-to-idle move included, resumed an idle lead every
tick. Turned down: waking on any unread event (a loop); no wakes after the cap (strands a lead
whose `cluster wait` failed); the host running `cluster wait` for the session (a second identity
path for verbs).

<a id="d41"></a>
**D41. Codex and agy have their own variants of the four role prompts.** Every role's "Never"
line names the vendor's paths instead of Claude's (Codex: `.codex/`, `AGENTS.override.md`,
`~/.codex`; agy: `.agents/`, `~/.gemini`). The lead's step 3 says to end the turn and, once woken,
to run `cluster wait --timeout 10` once: the wake message (`LEAD_ITEMS`, shared with Claude) tells
it to run `cluster wait`, which returns at once when items are waiting. Turned down: a
vendor-specific wake message (changes Claude's text); "never run `cluster wait`" (contradicts the
wake message).

<a id="d23"></a>
**D23. The supervisor reads one roster per vendor with a watched session, and none without.**
`sessions.read_roster` merges the rosters of the enabled vendors of `spawning|working|idle|parked`
sessions. With no session, no CLI is called. Why: a machine without `claude` must be able to run a
`codex` order. Effect on Claude: no `claude agents` call on an idle tick.

<a id="d59"></a>
**D59. The hook self-test runs per enabled vendor and gates per vendor.** Claude's result keeps
its top-level shape; others go under `vendors.<name>`. A failing vendor pauses only its own orders
(`guard_unavailable`, the event names the vendor, the failure is listed under `failed.<name>`);
its pass lifts them; `stage_starting` holds a failed vendor's orders. Only when every vendor fails
does the supervisor refuse to start and pause every order. Why: one adapter's broken composition
should not stop working Claude orders, while a broken `cluster` binary still fails every vendor.
Claude-visible edge: if only Claude's hook fails, the supervisor does not refuse to start; it
pauses Claude orders. Turned down: pausing every order on any vendor's failure.

Cleanup of hosted sessions: [D27](#d27) (no adapter), [D89](#d89) (transcripts kept),
[D91](#d91) (composed files removed).

## 8. Status, doctor and UI

<a id="d92"></a>
**D92. A `vendor_files_changed` pause says what it found, and the client's resume of it acts at
once.** The detail names each path for what it is: "changed cluster file <path>" (a file the host
composed), "unexpected file <path>" (in a root agy loads from), "changed rule file <path>",
prefixed "before the turn" or "after the turn". `whyheld.pause` carries it (`found`, and in
`detail`), so `cluster status`, `inbox`, `report` (JSON `pause` and its text), `/api/status` and
the UI (the order's line and "Needs you") show it. The resume that lifts this pause also clears the
order's start-failure backoff record, so the lead is woken at the next tick rather than after the
backoff (300 s, doubling, at most 3600 s): the backoff spaces out automatic retries, and this pause
has none.

<a id="d94"></a>
**D94. agy's self-update is accepted as a weak point; doctor warns when a CLI is not the version
its adapter was verified on.** agy updates itself inside cluster turns despite
`AGY_CLI_DISABLE_AUTO_UPDATE=1` (seen in an e2e run); the cluster does not own the install and
does not stop it. A vendor declares `verified_version` (agy: 1.5.25, the version of the ASSUMPTIONS
block in `agy.py`). `cluster doctor` shows each registered vendor's CLI and `--version` line, and
its vendor line and `--json` (`verified_on`, `version_mismatch`) warn when the found version
differs, with the advice to rerun `scripts/probes/vendor_smoke.py agy`. A warning, never a
problem: doctor's exit status is unchanged.

## 9. Testing and verification

<a id="d43"></a>
**D43. Adapters are tested against scriptable fakes that follow the probed CLIs, and checked
against the real CLIs by a smoke script.** `tests/fakes/codex` reads `CODEX_HOME/config.toml` and
`hooks.json`, layers config as Codex does (`config.toml`, a trusted project's `.codex/config.toml`,
then `-c`), runs hooks only with `features.hooks` and `--dangerously-bypass-hook-trust`, runs each
scripted tool call's PreToolUse hooks (exit 2 blocks it), runs an allowed `Bash` command, then
PostToolUse. It is strict as the CLI is: nothing but `-` after `resume <id>`, an unknown config key
fails under `--strict-config`, the shell environment's exclusions applied, the tool mode and model
catalog followed. Scripts: tool calls, usage, a turn failure (usage limit), a stderr failure
(login), crash, hang. `tests/fakes/agy` does the same for agy. The conftest puts fail-loudly stubs
for `claude`, `codex`, `agy` and `gh` on `PATH` and points `CODEX_HOME` at scratch with a
`models_cache.json`; a test gets a fake through its fixture. Facts known only from the real CLIs
are recorded in each adapter's ASSUMPTIONS block and in `tests/test_codex_real.py`;
`scripts/probes/vendor_smoke.py codex|agy` checks them again and is the step to run after a CLI
update. The versions verified are in vendors.md section 5. Turned down: building on documentation
alone (several documented or assumed behaviours differed from the real CLI: payload shapes,
cumulative usage, the stop signal, mid-turn mail).

## Open items

Known not done or not verified. Details: [vendors.md section 4](../vendors.md#4-what-is-weaker-on-codex-and-agy-design-6-addendum)
(weaker points) and [section 5](../vendors.md#5-verification-state) (verification state).

- Codex bundle efforts: `harness.VENDOR_EFFORTS["codex"]` lacks `none` and `max`, so a bundle's
  `vendors.codex.roles.<role>.effort` cannot name them while push and spawn accept them ([D6](#d6)).
- Known guard defects, `xfail(strict=True)` in `tests/test_codex_verify.py`: a variable whose name
  also appears as a word elsewhere on the line is not tracked as unknown (`p=apply; ${p}_patch <
  p.txt` runs unchecked); in a Claude order a custom Codex home is guarded only when the hook's
  environment carries `CODEX_HOME` ([D45](#d45)).
- Accepted gaps: a hook timeout lets the call run ([D10](#d10)); agy has no sandbox ([D75](#d75));
  a process that `setsid`s between two snapshots escapes ([D62](#d62)); a host and CLI that die
  together leave tool commands running ([D71](#d71)); agy updates itself ([D94](#d94)).
- Unverified on the real CLIs: agy's usage-limit and login-failure texts, a hook timeout, whether
  agy re-reads `hooks.json` mid-turn; the Codex points vendors.md section 5 lists.
- `status` and `doctor` do not show a Codex session's tool mode.
