# Decision log: vendor-agnostic sessions (2026-12-07)

Decisions taken without the user, for review. Each has what was chosen, why, and what was turned
down. "Reverse" says what changing it later costs. The design is in [../vendors.md](../vendors.md).
Later entries (from the build) are appended at the end.

## Needs your eye first

- **D3**: the contract number stays 1 although `push` gains a flag.
- **D7** (superseded): Codex was first built from documentation only. `codex` was installed later and the adapter was verified against the real `codex-cli 0.174.0`; see D61 to D70.
- **D10**: a hook timeout lets a tool call run on Codex and `agy`; accepted and documented.
- **D12**: Codex login shared through a symlinked `auth.json`.
- **D13**: `agy` runs with `toolPermission: "always-proceed"` and the user's global `~/.gemini`.

## Interface

**D1. The option is called `vendor`** (`vendor = "codex"`, `--vendor`, `orders.vendor`).
Why: you asked to "specify the harness", but `harness` already names bundles in this code
(`harness.py`, `cluster harness`, design 3.6). Two meanings for one word in one interface would
mislead. Turned down: `harness`, `cli`, `runtime`. Reverse: a rename across the flag, the key and
two columns.

**D2. One vendor per order; default `claude`.** Every role of the order runs on it.
Why: smallest interface that meets the request; the lead's prompts and wake behaviour differ per
vendor, so a mixed cluster needs more design. `sessions.vendor` is stored per session, so a
per-task or per-role override later needs no schema change. Turned down: `task new --vendor`,
per-role vendors in the bundle.

**D3. `CONTRACT` stays 1.** The flag is optional and its default is today's behaviour; old clients
and installed bundles keep working. design.md 9.1 says a new `push` flag "needs a contract change":
read here as a change to the written contract (made in design.md section 2), not to the number.
Turned down: `CONTRACT = 2`, which would refuse every installed bundle (`contract` must equal it)
for no behaviour change. Reverse: bump the constant and the bundles.

**D4. Schema version 2**: `orders.vendor`, `sessions.vendor`, `TEXT NOT NULL DEFAULT 'claude'`, by
`ALTER TABLE` in `MIGRATIONS[2]`. Existing stores migrate in place; existing rows are Claude.

**D5. `sessions.claude_session_id` keeps its name** and holds the vendor's session id for any
vendor (Codex thread id, `agy` conversation id). Why: a rename touches about 15 modules and most
test files for no behaviour. Turned down: `RENAME COLUMN` to `vendor_session_id`. Reverse: a
mechanical rename in a later change.

**D6. `effort` is checked at push against the vendor's set; refusal `bad_effort`.** Today a bad
order effort passes push and raises an uncaught `ValueError` at spawn. Sets: claude
`low|medium|high|xhigh|max`; codex `minimal|low|medium|high|xhigh`; agy `low|medium|high|xhigh|max`
(the model may still refuse one at start; that is a start failure). `model` stays a free string
checked by the vendor's pattern only.

## Architecture

**D7. Codex is built against documentation and a fake.** `codex` is not installed here and
installing software on your machine was not asked for. The adapter follows rust-v0.174.0 docs and
source; unverified points (the `apply_patch` hook payload, hook trust in `exec`, effort values,
`auth.json` symlink behaviour, the stop signal) are listed in vendors.md section 5 and covered by
a smoke script you can run once `codex` is installed. Codex is documented as experimental.

*Superseded.* `codex` was installed during the build and this no longer holds. The adapter was
probed and corrected against the real `codex-cli 0.174.0` (D61 to D67, D70), the smoke script
`scripts/probes/vendor_smoke.py codex` was run against it, and two real orders ran end to end on
it. What is still unverified for Codex is listed in vendors.md section 5.

**D8. Today's Claude shapes are the canonical internal formats; adapters translate at the edge.**
Why: `guards.py` (1,800 lines), `hook.py`, the supervisor and telemetry are the safety model and
are well tested; a neutral re-model of all of them would be a rewrite with real regression risk.
Turned down: a new neutral event model with three translators.

**D9. A session host process (`cluster host run`) gives Codex and `agy` the daemon they lack.**
One detached process per session; it stays alive between turns, takes messages from an inbox
directory, runs one CLI process per turn. Why: reconcile, the resume guards, stop and the roster
assume a long-lived process with a pid; the host keeps those semantics, so `sessions.py` changes
little. Turned down: (a) one detached process per turn with no host: "idle" would have no pid,
which reconcile treats as a crash; (b) `codex app-server` and `agy acp`: richer, but two different
protocols, one labelled experimental, and neither can gate every tool call by approvals;
(c) `agy`'s long-lived `--input-format stream-json`: `agy` only, so the host would still be needed
for Codex.

**D10. Hooks stay the guard on every vendor; the timeout gap is accepted.** Codex and `agy` both
have a pre-tool hook; both let the call run when the hook errors or times out. A shell wrapper
turns every crash into a refusal (Codex: exit 2; `agy`: a deny reply), which leaves only the
timeout. Mitigations kept: Codex sandbox, `agy` deny rules, the pre-push hooks, the supervisor as
sole merger. Turned down: refusing to support vendors whose hooks can fail open.

**D11. Tools the adapter does not know are refused** on Codex and `agy` (fail closed), with a short
allowlist of harmless ones. Sub-agent, browser and web tools are refused. Why: `agy` lists 60
tools; an unmapped tool would pass the path guards unseen. Cost: a new CLI version's new tool is
refused until mapped; the refusal names the tool.

**D12. Codex: one `CODEX_HOME` per session; login by `CODEX_API_KEY`, else a symlink to the user's
`auth.json`.** Why per session: it is the only switch that keeps the user's global `AGENTS.md`,
hooks, rules and memories out, and it keeps the cluster's hooks out of the user's home. Risk: the
docs warn against sharing `auth.json`; a refresh may replace the link with a stale copy. Outcome
then: `auth_failed`, the order pauses, `resume` after a re-link. Turned down: the user's real
`CODEX_HOME` with `--ignore-user-config` (their global instructions and hooks would still load,
and our hooks would have to go in by untested `-c` overrides).

**D13. `agy` runs in the user's `~/.gemini`, with `toolPermission: "always-proceed"`.** No setting
moves its home; a different `HOME` loses the login. So the user's global rules and hooks load
(`user_memory: exclude` is not enforced for `agy`). Always-proceed, because headless `agy` silently
skips any tool that would ask; the verified hook deny is the guard, as on Claude. Turned down:
`proceed-in-sandbox` as the default (its limits on the store, git and the network are unprobed;
the bundle can select it); agents with `inheritCustomizations: false` (whether workspace hooks
still fire under it is unverified, and the hooks matter more than a lean context).

**D14. `agy` identity comes from the host's environment**, because `.agents/hooks.json` is per
tree, not per session (the lead and reviewers share the clone). Fallback: the payload's
conversation id looked up in the store. Neither: refused.

**D15. Lead wake without background commands**: the lead's prompt for such vendors says to end the
turn; the supervisor's existing unread-event fallback delivers by resume with no delay. Turned
down: the host running `cluster wait` for the session (a second identity path for verbs).

**D16. Usage for hosted vendors is written by the host as canonical transcript entries**, one per
turn. `api_calls` then counts turns and cache-write splits are zero. Telemetry stays one code path.

**D17. Bundles: one manifest, an optional `vendors` table.** Top-level keys keep their Claude
meaning; `vendors.<name>` carries role models, efforts, prompt variants and vendor options. Turned
down: one bundle per vendor (three copies of four prompts to keep in step).

## Process

**D18. One branch, one draft PR, four phases**, each implemented, independently tested and reviewed
by separate subagents (Opus 5.5) before the next starts. The orchestrator writes design and
decisions only.

**D19. Real-CLI probing is limited.** `agy`: a few tiny turns on its cheapest model, in scratch
directories. Side effect seen: the first `agy` call self-updated the binary from 1.5.11 to 1.5.25
(its own background updater; `agy update` was not run). Codex: none.

## Added during the build

**D20. Registry by module presence plus an `enabled` flag** (phase 1). `vendors.KNOWN` lists
`claude`, `codex`, `agy`; a name is registered when `cluster.vendors.<name>` exists and defines
`VENDOR`, and accepted (push, spawn, hook) only when that adapter's `enabled` is true. Phases 2
and 3 add a module; nothing in the core or the registry changes. Why: no second list to keep in
step, and an adapter can land disabled until its tests pass. Turned down: an explicit name-to-class
dict (one more edit per vendor); entry points (packaging for an internal seam).

**D21. The adapter's process methods are thinner than vendors.md 3.1's table** (phase 1).
`start(name, composed, prompt, cwd=, env=)` returns the printed short id only; the session id comes
from the roster row `sessions` already waits for. `resume(session_id, message, cwd=, env=,
full=(name, composed) | None)` returns `(short id or None, stderr)`, the stderr quoted when a copy
is refused. `stop`/`remove`/`roster`/`settings_carried` take a short id and an environment rather
than a store row. `settings_carried` (resume guard 2) is a member the table did not list: guard 2
reads Claude's saved `respawnFlags`; a hosted vendor answers true. `classify` returns the error
object, not just its code. Why: the guarded-resume logic, adoption by name and copy detection stay
in `sessions.py` unchanged, so Claude's behaviour is byte-identical and a hosted vendor only has
to supply these primitives. Turned down: moving the guards into the adapter (a rewrite of tested
code for no phase-1 gain).

**D22. `cluster hook --vendor`, absent means `claude`; Claude's hook command is not changed**
(phase 1). The composed hook command carries no `--vendor` for Claude, so settings goldens stay
byte-identical. `Vendor.canonical_hooks` true (Claude): the hook writes to the real streams as
before (the refusal line is flushed before the best-effort refusal record) and `hook_reply` sees
only the exit code; false: output is buffered and `hook_reply` rewrites code and streams. An
unknown vendor, a malformed `--vendor`, or `hook_payload` returning None fails closed (2 on a
PreToolUse-shaped event, 0 on the others, as for identity errors). `cluster.vendors` imports no
`sqlite3` at module level (the hook's allow path is tested for it).

**D23. The supervisor reads one roster per vendor with a watched session, none without** (phase
1). `sessions.read_roster` merges the rosters of the enabled vendors of `spawning|working|idle|
parked` sessions. Before, every reconcile tick ran `claude agents` even with no session; now no
CLI is called then. Why: a machine without `claude` must be able to run a `codex` order (phase 2).
Effect on Claude: one fewer `claude agents` call per idle tick; nothing else.

**D24. Efforts and models are checked against the order's vendor everywhere** (phase 1): push
(`bad_effort`), `task new --effort` (`bad_args`, as before, with the vendor's set) and
`sessions.spawn` (`Vendor.efforts`, `Vendor.check_model`). `--vendor claude` given explicitly is
normalised out of `args_hash`, so it is the same push as no flag.

**D25. Early hook failures for a vendor other than Claude always refuse, in the vendor's
protocol** (phase 1 review fix; amends D22). Before the hook's own logic runs (unknown vendor,
an adapter that raises or returns no payload, malformed identity flags) the old rule picked the
exit code from the raw payload's event name, so a vendor naming its events differently failed
open, and the refusal skipped `hook_reply` (an `agy` refusal is exit 0 plus a deny). Now: for an
adapter whose protocol is not Claude's, every early failure is a refusal unless the adapter
positively says the event cannot gate a tool call (`Vendor.not_pre_tool`, default "refuse"),
and the refusal goes out through `hook_reply`. Claude, and a vendor with no adapter, keep the
old rule, widened to "the argument OR the payload names PreToolUse". The import of
`cluster.vendors` and both reply calls sit inside handlers that fall back to exit 2. Turned
down: deciding from the payload for every vendor (each CLI names events its own way).

**D26. An empty or blank `--vendor` is refused** (phase 1 review fix): `push --vendor ''` is
`bad_args` (it used to mean `claude`, while the order file refused `vendor = ""`), and
`cluster hook --vendor ''` is a malformed argument (refused, not Claude). Absent still means
`claude`, so no hash changes.

**D27. A vendor this install has no adapter for** (phase 1 review fix). Teardown skips what
only the adapter could do and says so: cleanup's untrust is skipped with a `notes` entry (in the
result and the `cleaned` event), `stop_sessions` ends the rows with a `note` on the event,
`remove_task_worktree` skips the untrust. A claimed start or a resume of such a session is
`lost` with reason `unknown_vendor` (`sessions.VendorMissing`, a `StartFailed`), instead of
raising before anything was recorded and leaving a claimed row `spawning`. Why lost is safe:
nothing on this machine could have started a process for it. `unknown_vendor` is not an
environment failure: it does not pause the order (it is not a reason `resume` could fix).

**D28. Process methods take a `Ref`, not a name or a row** (phase 2). `vendors.Ref(home,
session_id, cluster_id, name)`: `start(ref, composed, prompt, *, cwd, env)`, `resume(ref,
vendor_session_id, message, *, cwd, env, full)`, `stop(ref, short_id, env, wait)`, `remove(ref,
short_id, env)`, `settings_carried(ref, short_id, settings_path, env)`, `roster(home, env)`.
`sessions.ref_of(conn, row, home)` builds it. Why: a hosted vendor finds its host directory from
the cluster home, cluster id and session id; Claude only needs the name. `full` is the composed
session (not flags), so a hosted full resume can rewrite its files. Turned down: passing the
store row (couples every adapter to the schema) or the host directory (Claude has none).

**D29. The hosted roster row contract** (phase 2; written down in `roster.py`). `short_id` is the
cluster session id; `session_id` is the CLI's thread id, and a host directory is listed only
once that id is known; `pid` only while the host lives; `status` busy or idle; `state` is
`blocked` while a usage limit has not reset. A hosted `start` waits (`START_WAIT_S`, 60 s) for
the thread id or a failure and stops the host before raising, so the claimed-start path sees
the same "id or error" as with Claude. Turned down: listing rows with an empty `session_id`
(the copy and fork checks would read it as a stranger).

**D30. A host is alive when its pid is alive and leads its own process group** (phase 2). The
host double-forks and calls `setpgid(0, 0)`; `host.alive(pid)` checks `getpgid(pid) == pid`.
Why: no `/proc` on macOS, and a reused pid would otherwise read as a live host. Turned down:
reading the command line from `/proc` (Linux only) and a heartbeat file (a write every few
seconds per session). A `host.lock` (flock) makes a second host for the same directory exit.

**D31. Two capabilities for hosts: `self_restarts` false, `host_between_turns` true** (phase 2;
corrects vendors.md 3.2). Guard 3 of `resume` does not stop an idle host before handing it a
message: the message goes to its inbox (the bare resume). Reconcile skips the restart window for
a hosted session with no pid, because nothing but the supervisor restarts a host; it resumes at
once. Claude keeps both rules.

**D32. Turn ends come from the stream; the host runs the canonical Stop / StopFailure in
process** (phase 2). `turn.completed` with exit 0 runs `hook.run(["Stop"], ...)` with the
session's identity and `agent_type = cluster-<role>`; anything else runs StopFailure. The Codex
`hooks.json` registers only PreToolUse and PostToolUse. `Vendor.agent_type` answers the role
check from the identity for a hosted vendor, because its role prompt is in `config.toml`, not a
named agent. Turned down: a Codex Stop hook (it fires per turn but carries no failure reason).

**D33. Failures inside a turn** (phase 2). The host classifies the turn's error text with the
adapter's `classify`. A usage limit writes the transcript entry `turn_usage_limit` reads (with a
`|<unix>` reset when the text names one), and the order pauses through
`adapter.note_start_failure`, but only for a session whose thread is recorded: an unrecorded
start's caller pauses it once from the raised error. With the bundle's `auto_continue` the host
posts a continue message after the reset. A crash is a `start_failed` failure on the turn; the
host stays up. Turned down: the host exiting on every failure (reconcile would restart it in a
loop while the limit holds).

**D34. Codex `mid_turn_mail` is false** (phase 2; corrects vendors.md 3.5). Whether Codex shows a
PostToolUse `additionalContext` to the model is undocumented in behaviour and unprobed; marking a
message delivered that the model never saw loses it. So PostToolUse hands no mail and mail waits
for the turn's end, then goes by resume (`sessions.send`). Cost: a working Codex session sees
mail one turn late. To revisit after a real-CLI probe. (Reversed by D65: probed, the
context reaches the model.)

**D35. The Codex model and effort go in `config.toml`, never `-m`** (phase 2). With no order or
task model, `vendors.codex.roles.<role>.model` is used, else the CLI's default; the bundle's
top-level (Claude) model never reaches Codex (`Vendor.role_defaults`). The integrator takes the
worker's vendor model and effort under its own keys, as its top-level `inherit` does.

**D36. The Codex sandbox's writable root is the cluster home** (phase 2; corrects vendors.md
3.4's "cluster directory"). The store (`cluster.db` at the home's root) and the clone's `.git`
must be writable for `cluster` verbs and commits from inside the sandbox. The guards still
refuse writes to the home outside the session's own area; the sandbox is a second line, not
the guard. Turned down: the cluster directory only (every verb that writes the store would fail).

**D37. A hosted `remove` keeps `transcript.jsonl`** (phase 2). It stops the host, deletes the
rest of the directory and leaves a `REMOVED` marker the roster skips. Why: `count_final_usage`
reads the transcript after the remove, as it reads Claude's.

**D38. One Codex hook call may be several canonical calls** (phase 2). `Vendor.hook_payloads`
returns a list: an `apply_patch` touching several files is checked once per path (`Add File`
as Write, `Update File`, `Delete File` and `Move to` as Edit), and the first refusal refuses the
call. A shell argv `[sh|bash|zsh|dash, -c|-lc, script]` is its script; another argv is joined
with shell quoting; a `workdir` becomes a `cd <workdir> &&` prefix so relative paths resolve.
A patch with no readable path is refused. `hook_payload` stays for single-call vendors.

**D39. The hook self-test runs per enabled vendor** (phase 2). Claude's result stays at the top
level (its shape unchanged); others go under `vendors.<name>`. A failure of any vendor fails the
self-test, which pauses every order. Turned down: pausing only that vendor's orders (the stage
has no vendor; a broken `cluster` binary breaks every vendor alike).

**D40. The host is started as `<cluster_bin> host run <dir>`**, or `python -m cluster` when the
recorded `cluster_bin` is not an absolute executable path (phase 2). The parent waits up to
`SPAWN_WAIT_S` for the double fork. Why: the host must run the same code as the hook command.

**D41. Codex prompt variants for all four roles** (phase 2). Every role's "Never" line names
`.codex/`, `AGENTS.override.md` and `~/.codex` instead of Claude's paths. The lead's step 3 says
to end the turn, and, once woken, to run `cluster wait --timeout 10` once: the wake message
(`LEAD_ITEMS`, shared with Claude) tells it to run `cluster wait`, which returns at once when
items are waiting. Turned down: a vendor-specific wake message (changes Claude's text) and
"never run `cluster wait`" (contradicted the wake message).

**D42. The guards protect the other CLIs' files for every order** (phase 2, moved up from phase
4: Codex is enabled now; as vendors.md 3.3 says). New rules: `vendor_config` (writing `.codex`, `.agents` or `AGENTS.override.md`
anywhere), `vendor_home` (reading or writing `~/.codex`, `~/.gemini`), `vendor_child` (running
`codex` or `agy`, except `--version`/`--help`). Why: a Codex session in a trusted tree would load
a `.codex/config.toml` it wrote, which could switch hooks off. This is a deliberate behaviour
change for Claude orders too; no Claude test or golden changed. The host directory and
`CODEX_HOME` are under the cluster home, already refused by `cluster_home`. (Amended: D54
keeps the reads refused after D46; D61 moves the host directories beside the cluster home,
guarded as transcripts.)

**D43. The fake `codex` is scriptable and runs the real hooks** (phase 2). `tests/fakes/codex`
reads `CODEX_HOME/config.toml` (parsed) and `hooks.json`, runs each scripted tool call's
PreToolUse hooks (exit 2 blocks it), runs an allowed string `Bash` command, then PostToolUse.
Scripts: tool calls, usage, a turn failure (usage limit), a stderr failure (login), crash, hang.
The conftest stubs `codex` on PATH for every test and points `CODEX_HOME` at scratch.

**D44. A Codex shell call is a patch only when the whole invocation is one `apply_patch`**
(phase 2 review fix; amends D38). Before, any shell call holding `*** Begin Patch` was checked
by its patch paths alone, so `git push origin HEAD:main; echo '*** Begin Patch ...'` passed
the push guard. Now a shell call is a patch only as the argv `["apply_patch", <patch>]`
(nothing else), or a script that fully matches one `apply_patch <<TAG ... TAG` heredoc whose
body has no line equal to its tag (no early end with commands after it) and, with an unquoted
tag, no `$`, backtick or backslash (no expansion). Every other shell call is checked as the
Bash command it is, and the paths of any patch headers in it are checked too; any refusal
refuses the call. A `workdir` resolves a patch's relative paths. An `Edit`/`Write` with a
`file_path` is checked by that path, whatever patch text its content holds. Turned down:
parsing the shell to find `apply_patch` inside a longer line (the Bash guard already reads
the line; the patch paths are an addition, never a substitute). (Amended by D51 and D67: any
other shell call naming `apply_patch`, and `apply_patch` run as a program anywhere, including
`sh -c` and an absolute path, is refused, `apply_patch_shell`.)

**D45. The user's Codex home is named on the hook command** (phase 2 review fix). Compose
resolves `$CODEX_HOME` (else `~/.codex`) through its symlinks (`Vendor.user_dir`, from the
supervisor's environment) and writes it as `--vendor-home` (`CLUSTER_VENDOR_HOME`), as
Claude's `--config-dir`; the session's environment never supplies it. The same resolved path
is recorded in the host's spec and is what the session's `auth.json` links to, so the login
the session uses is the one the guards protect. The guards hold both the named path and its
real path.

**D46. The other CLIs' homes are guarded exactly as `~/.claude` is** (phase 2 review fix;
amends D42, which refused reads of `~/.codex` and `~/.gemini` outright; reversed by D54 for
the other CLIs' homes). Parity, per branch:

| Path | Bash write | Bash read | Write tools | Read / Grep / Glob | MCP |
|---|---|---|---|---|---|
| `~/.claude/**` | `claude_config` | allowed | `claude_config` | allowed | `claude_config` |
| `~/.codex/**`, `~/.gemini/**`, the named Codex home | `vendor_home` | allowed | `vendor_home` | allowed | `vendor_home` |
| `~/.claude/projects` | `transcripts` | `transcripts` (and recursive readers above it) | `transcripts` | `transcripts` (and a Grep/Glob prefix above it) | `transcripts` |
| `<codex home>/sessions`, `archived_sessions`; `clusters/<cid>/hosts` | the same, rule `transcripts` | | | | |
| `~/.config/gh`, `~/.ssh`... | `credentials` | `credentials` | `credentials` | `credentials` (real path too) | `credentials` |
| `<codex home>/auth.json` | the same, rule `credentials` | | | | |

Reads of a CLI home are allowed as `~/.claude` reads are (design 6 accepts what a session can
read through the shell); only the transcripts and the login are kept from it. The session
host directories of the session's cluster (each holding a canonical transcript and a
`CODEX_HOME` whose `auth.json` links to the login) count as a transcripts directory, so no tool
reads or writes them. The MCP refusal list gains `vendor_home` and `vendor_config`.

The shape is `~/.claude`'s: reads allowed by default, with named exceptions, not an allowlist
(the code does not allowlist `~/.claude` either). The named lists, completed: transcripts are
each Codex home's `sessions`, `archived_sessions`, `history.jsonl` and `log`, and
`~/.gemini/tmp`, `~/.gemini/antigravity-cli/{conversations,brain,log}`; logins are each Codex
home's `auth.json`, `~/.gemini/oauth_creds.json`, `~/.gemini/google_accounts.json`, and any
file under `~/.gemini/antigravity-cli/` whose name says cred, token, oauth, auth, account,
secret or api key. Each is checked on the given path and its real path, with any tool, and
a recursive reader or Grep/Glob prefix above it is refused. A Bash read now also checks the
real path of a link, for the read-guarded rules only (transcripts, credentials): before, only
writes followed links in the shell, so `cat link-to-login` passed. This applies to Claude
sessions too. The real path of a read is resolved once per path per process (a hook is one
process per call), and not for option words (`-x`), whose `=value` part is checked apart:
every word of a command is read as a path, and on a machine where a lookup goes to an
automounter (macOS `/home`) resolving each would slow every hook. The `agy` paths come from
its documentation, not a probe: phase 3 checks them.

**D47. The session host trusts nothing in its directory** (phase 2 fixes, F1). The host
directory is inside the session's sandbox (D36), so a session could rewrite `config.toml`
(hooks off), `hooks.json`, `spec.json` or the vendor session id between turns. Now the adapter
sends the host its launch on stdin (`host run <dir> --stdin`: the composed spec, the CLI's
files, the vendor session id from the store, the caller's group); the host keeps it in memory
and rewrites the CLI's files atomically, inside the directory only, before every turn. A host
started without a launch exits 2. A resume with no live host is always a full resume: the
session composed again, the thread id from the store. Defence in depth: the security
settings go again as `-c` overrides (hooks on, sandbox, `approval_policy = "never"`, network,
writable roots, web search and sub-agents off, `shell_environment_policy.exclude`), which
outrank every config file, and `CODEX_HOME` and `CODEX_API_KEY` are excluded from every shell.
Turned down: making the directory read-only (the CLI writes its own state there; the sandbox
grants the whole cluster home) and checksumming the files (detects, does not prevent, and the
checksum would sit in the same directory).

**D48. A host is live while it holds its lock; a recorded pid is verified before any signal**
(phase 2 fixes, F10, F11). `host.lock` is `flock`ed for the host's life; `running` probes it
without blocking. A pid from `state.json` is signalled (`live_pid`) only when the lock is held,
the pid is > 1, not ours, leads its group, started at the recorded `pid_start` (`ps -o lstart=`)
and runs `host run <this directory>` (`ps -ww -o command=`). The running turn's pid, start time
and group are recorded as `child`. Portable: `ps` only, no `/proc`. Turned down: `kill -0` on
the recorded pid (a reused pid passes) and a pid file outside the sandbox (see D49).

**D49. A recorded turn is killed only as this session's own orphan** (phase 2 fixes, F24 and
its follow-up). A dead host's turn (`state.json` `child`) is SIGKILLed by `host.kill_child`
only when every check passes, else nothing is signalled and the reason is logged: pid > 1,
not ours; started when recorded; runs the vendor's CLI (first two words); its whole command
line carries every marker the caller knows of this session from the store
(`Hosted.child_markers`: for Codex the session's host directory, in the
`-c shell_environment_policy.set.CLUSTER_HOST_DIR` override (D61) so `ps` shows it, and
`-C <cwd>` when the caller has the tree); its parent is pid 1 (an orphan) or this directory's verified live host. The
CLI's group is killed only when it leads its live group, which is neither ours nor the
caller's (the supervisor's); else the pid alone; the recorded tree under D69. The authoritative copy: kept
nowhere else. No place is cheaply out of the session's reach (the store and every file of
the cluster home are written by processes running as the same user inside the sandbox's
writable root), so the choice is verification of the live process against what the cluster
itself knows (the host directory and tree come from the store, never from `state.json`).
Residual, accepted: sessions sharing one tree (the lead and reviewers in the clone) could
still name each other's orphaned CLI; a session runs as the user and can signal the user's
processes by itself anyway, so the aim is only that the cluster is never the tool for it.
Where an init subreaper (not pid 1) adopts orphans, a dead host's turn is not killed and runs
on to its end. Turned down: an env marker (not visible in `ps`), and a `-c` key Codex does not
know (unknown keys may be refused).

**D50. A turn is bounded: SIGKILL after the grace, an idle-output timeout** (phase 2 fixes,
F12, F15). A stop sends the adapter's stop signal (SIGTERM; Codex SIGINT, D62), waits
`CHILD_GRACE_S`, then SIGKILLs the turn's tree and its group, never the host. A watchdog kills a turn with no output on stdout
or stderr for `turn_idle_timeout_min` minutes (bundle `vendors.<name>.turn_idle_timeout_min`,
a positive whole number; else `CLUSTER_TURN_IDLE_TIMEOUT_MIN`; else 30); the turn fails as
`turn_timeout`, which reconcile handles as any failed turn. Turned down: a wall-clock limit
per turn (long honest turns exist; silence is the signal).

**D51. A shell call naming `apply_patch` outside the two plain forms is refused** (phase 2
fixes, F2; amends D44). Before, `cd /outside && apply_patch <<EOF` was checked as a Bash
command whose header paths resolved against the session's cwd, not the `cd`'s. Now the
adapter reads a shell call as a patch only as the argv `[apply_patch|applypatch, <patch>]` or
a script wholly one `apply_patch <<TAG` heredoc; any other shell call matching `apply_?patch`
or `*** Begin Patch` (any case) is refused (`apply_patch_shell`), with a message telling the
model to use the patch tool or the plain form. The guards refuse `apply_patch`/`applypatch`
run as a program anywhere on a line, for every vendor. Turned down: following `cd` to resolve
the paths (the shell can change directory in too many ways to follow).

**D52. Codex tool input is read as Codex reads it, and anything else refuses** (phase 2
fixes, F3, F4, F22, F23, F26 adapter part). Patch text: split on `\n` only, one trailing `\r`
dropped, each line trimmed with Unicode White_Space (Rust's `lines()` and `trim()`), markers
matched in any case; any other line or paragraph break (`\x0b`, `\x0c`, `\x1c`-`\x1e`, `\x85`,
U+2028, U+2029, a lone `\r`), a control character in a header path, or an unknown `***` line
refuses the patch; past `MAX_PATCH_PATHS` (5000) headers it is refused. Shell tools: per tool
the keys that may carry its command (`SHELL_TOOLS`, the one Codex runs first: `cmd` for
`exec_command`/`unified_exec`, `command` otherwise); several present and different refuse; a
key outside `SHELL_HARMLESS_KEYS` refuses; the `shell` key, and an argv's shell, must be a
system shell (`/bin/sh`, `/bin/bash`, `/usr/bin/bash`, `/bin/zsh`, `/usr/bin/zsh`, `/bin/dash`)
or a bare shell name. An `Edit`/`Write` is checked by its `file_path` and by any patch headers
in its content. A payload without `hook_event_name` takes the event its hook command names
(`PreToolUse`/`PostToolUse`); neither: refused (F5). Turned down: ignoring unknown keys (Codex
accepts them silently; one could carry the real command).

**D53. A usage limit pauses the order once** (phase 2 fixes, F19). The host only writes the
transcript entry `sessions.turn_usage_limit` reads; reconcile pauses the order from it. Before,
the host paused it too, so `attempts` counted one limit twice. `auth_failed` and `cli_missing`
are still paused by the host, through the one start-failure path.

**D54. The other CLIs' homes are refused to reads too** (phase 2 fixes, F1, F8, F9; reverses
D46, restores D42's reading). `~/.codex`, `~/.gemini`, the named Codex home and the
`$CODEX_HOME` of the hook's own environment are refused to reads as well as writes, by every
tool, each by its given and real path (`vendor_home`). A home at or above the session's trusted
places (the hook command's identity, never the payload's cwd; F25) is left out of that rule,
but its logins and transcripts stay refused. A shell word expanding `$CODEX_HOME`, and
interpreter code naming it, are refused as the home is. Credentials gain each Claude dir's
`.credentials.json`, any `mcp-oauth-tokens.json`, and a `.env` in a Claude dir or CLI home. A
glob is refused when its literal prefix or real path can reach a guarded root or one of its
first matches links to a login. Why: D46's parity left every CLI's config, rules and memory
readable, and those homes hold hooks and instructions a session could copy into a tree it
controls. Claude-visible: these refusals apply to Claude sessions too (`~/.claude` itself keeps
D46's shape). Turned down: an allowlist of readable files in each home (every CLI release adds
files).

**D55. Codex projects are untrusted, and a tree tracking Codex's project files is refused**
(phase 2 fixes, F7). `[projects."<cwd>"] trust_level = "untrusted"`: Codex layers a project's
`.codex/config.toml` only for a trusted project, so a file the session (or the repository)
put there is never loaded. Defence in depth: an order whose vendor is Codex, and each of its
task worktrees, is refused at setup (`bad_tracked_settings`, nothing pushed) when the tree
tracks `.codex/config.toml`, `.codex/hooks.json` or anything under `.codex/rules/`
(`Vendor.tracked_refused`, empty for Claude). Turned down: `trusted` with the guards
refusing writes to `.codex/` (a tracked file is there before any write).

**D56. A lead without background wait is woken only for what concerns it** (phase 2 fixes,
F6; amends vendors.md 3.5 "no delay"). Only an item `cluster wait` would print for it that its
own turn did not cause (its own `session` moves, its own question, its explicit escalation or
task cancel, the order's start and complete moves), mail, or an undelivered answer wakes it;
wakes are at least `lead_wake_floor_s` (20 s) apart; after `lead_wake_tries` (3) wakes that
leave its read cursor still, only on design 3.4's `lead_unread_s` delay until the cursor
moves. The wake count is kept in the store (`supervisor/<sid>/wake`). Why: any event past the
cursor counted, including the lead's own working-to-idle move, so an idle Codex lead was
resumed every tick. Turned down: waking on any unread event (the loop), and no wakes at all
after the cap (strands a lead whose `cluster wait` failed).

**D57. A hosted turn's end is not lost** (phase 2 fixes, F14). The host runs the canonical Stop
with backoff (0.2 s up to 30 s) while the store is locked. A resume that sees the turn end
before `_resumed` marked the row `working` applies that end itself (`_ended_meanwhile`).
Reconcile ends a hosted session whose row says `working` while its live host is idle with an
empty inbox on the same turn (`turns`, `turn_ended_at`) for two ticks in a row, applying
`hook.stop_event` with the identity from the store. Turned down: comparing `turn_ended_at`
with the row's last move (misses the resume race) and the host's own backoff inside a tick
(blocks the tick).

**D58. Codex usage stays one mapping, marked unverified** (phase 2 fixes, F18;
superseded by D63 once probed).
`canonical_usage` is the one place `turn.completed.usage` becomes canonical usage, read as per
turn with reasoning apart from `output_tokens`. The fake can emit cumulative usage and
reasoning inside the output (`usage_cumulative`, `reasoning_in_output`), so tests show what a
wrong guess would do; the smoke probe gives a verdict only where the numbers decide it.
Turned down: guessing cumulative and diffing (wrong by a whole thread if the guess is wrong).

**D59. The hook self-test gates per vendor** (phase 2 fixes, F16; amends D39). A failing
vendor pauses only its own orders (`guard_unavailable`, the event names the vendor); its pass
lifts them; `stage_starting` holds a failed vendor's orders. Only when every vendor fails does
the supervisor refuse to start and pause every order, as before. Claude's result keeps its
top-level shape; a failed vendor is listed under `failed.<name>`. Why: one adapter's broken
composition should not stop working Claude orders, while a broken `cluster` binary still
fails every vendor. Claude-visible edge: if only Claude's hook fails, the supervisor no longer
refuses to start; it pauses Claude orders.

**D60. Smaller host and fake fixes** (phase 2 fixes, F13, F17, F20). An inbox entry the host
cannot read as text (or a directory) is moved to `inbox/bad/`, an empty one is skipped, so
neither blocks the queue. A stopped turn keeps the usage it reported. The fake `codex` is
strict: nothing but `-` after `resume <id>`, unknown config keys warn (exit 1 under `--strict-config`, as probed), config layered as
Codex does (`config.toml`, a trusted project's `.codex/config.toml`, then `-c`), hooks only
with `features.hooks`, the shell environment's exclusions applied. Several Codex hook payloads
of one call record deferred verbs only when every payload is allowed. A payload naming the
tool `cluster:refusal` is refused for any vendor (it is the adapter's refusal sentinel).

**D61. Session host directories live beside the cluster home, not in it** (phase 2 real-CLI
fixes, R3). `layout.hosts_root(home)` is `<cluster home>.hosts`; a session's host directory is
`<cluster home>.hosts/clusters/<cid>/<session_id>`. Why: the Codex sandbox's writable roots
include the cluster home (the store), so a host directory inside it was writable by the
session's shell (D36); outside every root, the session's own `CODEX_HOME`, `state.json` and
transcript are out of the sandbox's reach. The guards refuse `<cluster home>.hosts` as a
transcripts directory; `cleanup` removes a cluster's hosts directory with the cluster. The
turn marker moves with it: the host directory is written as
`-c shell_environment_policy.set.CLUSTER_HOST_DIR="<dir>"` (D49's marker; the codex home is no
longer a writable root). Turned down: a directory under `~/.cache` (a second root to configure
and clean) and keeping the directory with D47's distrust alone (the CLI's own state files
would still be writable).

**D62. Stopping a turn: the CLI's own session, its stop signal, then its tree** (phase 2
real-CLI fixes, R6, R13; amends D50). Probed: SIGTERM to `codex exec` orphans its running tool
command; SIGINT makes it kill the command and end. The CLI now runs with
`start_new_session=True`; `Hosted.stop_signal` names the signal (Codex SIGINT, default
SIGTERM). The host snapshots the CLI's descendants with start times (`ps -A -o pid=,ppid=` and
`lstart`, repeated until two looks agree) every `TREE_EVERY_S` (1 s), keeps it in memory and
writes it as `child.tree`; a stop sends the signal, waits `CHILD_GRACE_S`, then SIGKILLs what
is left (D69's checks) and the CLI's group. A SIGINT stop has no terminal event: it is recorded
as a stop (`stopped mid-turn`), never a failure, with the usage the turn reported. Stdout is
read to its end in every path. Turned down: killing the CLI's group alone (the tool command
runs in its own session) and SIGTERM then SIGKILL (leaves the tool command running).

**D63. Codex usage is cumulative per thread; the host records the difference** (phase 2
real-CLI fixes, R7; supersedes D58). Probed: `turn.completed.usage` is the thread's running
total; cached tokens are inside `input_tokens` and reasoning inside `output_tokens`.
`parse_event` emits `usage_total`; the host keeps the last totals per thread in
`usage-totals.json` and `Hosted.turn_usage(total, previous)` gives the turn's delta (no previous
or another thread: the totals themselves). `canonical_usage` no longer adds reasoning to
output. Turned down: reading the rollout file for per-call usage (a second source the session
can write).

**D64. Codex configuration is strict, and a refused one pauses the order** (phase 2 real-CLI
fixes, R8, R12). Efforts are the seven the API takes (`none`, `minimal`, `low`, `medium`,
`high`, `xhigh`, `max`); others are refused at compose. A turn the API refuses for its
configuration (an effort or model it does not take: HTTP 400) is `config_invalid`, a
`StartFailed` that is an environment failure and pauses the order (`adapter.ENV_FAILURES`,
`host.PAUSES`): no retry fixes it until the order changes. `features.multi_agent` is dropped
(an unknown key). Every turn passes `--strict-config` (probed: the composed config and every
override accepted), so a key the CLI no longer knows stops the turn instead of being ignored.
No `-c` key holds a path or a name (the per-project trust stays in `config.toml`, where a
quoted table key is plain TOML); the marker key of D61 is a fixed name. Turned down: retrying
a 400 (the same configuration fails again).

**D65. Codex gets mail mid-turn, and the tree's `AGENTS.md` chain in its instructions**
(phase 2 real-CLI fixes, R9; reverses D34). Probed: PostToolUse `additionalContext` reaches the
model, so `mid_turn_mail` is true for Codex and mail to a working session goes with its next
tool call, as for Claude. Codex reads `AGENTS.md` only for a trusted project, and the cluster's
projects are untrusted (D55); so the adapter appends the tree's chain (from the repository root
to the cwd, `AGENTS.md` files only, no links, at most 32 KiB) to `developer_instructions` under
`# Project instructions (AGENTS.md)`, read again before every turn (`Hosted.turn_files`). The
hooks run only under `--dangerously-bypass-hook-trust` with `features.hooks`; the fake follows
both. Turned down: trusting the project to get `AGENTS.md` (it would also layer the tree's
`.codex/config.toml`).

**D66. Writable roots: the worktree's own gitdir and the cluster home, from the layout**
(phase 2 real-CLI fixes, R10, F28, F29). Probed with codex-cli 0.174.0 (scratch home, tiny
turns): in `workspace-write` a worktree's gitdir lies outside its tree and git fails to commit;
`[<clone>/.git/worktrees/<name>, <cluster home>]` commits from a worktree; the clone's git
reads work with `[<cluster home>]` alone (a commit in the clone fails: `.git` under the cwd root
is read-only; no clone role commits). So a task worktree gets its gitdir and the cluster home,
the clone gets the cluster home. The gitdir is never taken from `git rev-parse` in the session's
tree (F28): a session that rewrote its worktree's `.git` or `commondir` would name any
directory as a root at the next recompose. It comes from the layout: the worktree's `.git`
must be a plain file naming a directory directly under `realpath(<clone>)/.git/worktrees/`
whose `gitdir` file points back at it; anything else fails the start (`worktree_invalid`, the
row lost). No git command runs (the clone's config is session-writable). `<clone>/.git` is not
listed (F29). The cluster home must stay a root (the store), and it holds the clone's `.git`:
`.git/config`, `.git/hooks/` and `info/` stay writable to the sandboxed shell through it. That
is parity with Claude sessions, which have no sandbox: the hook's `git_config`,
`git_config_override` and `git_hooks` rules and `ensure_guard` are the protection on every
vendor, tested through Bash and `apply_patch` from the clone, `.git` and the session's tree.
The sandbox is defence in depth for paths outside the cluster home, not a boundary inside it.
Turned down: the common dir as a root (not needed, and writable anyway through the home) and
running `git worktree list` in the clone (its config could run code).

**D67. Codex payloads as the real CLI sends them; a shell call runs where its `cwd` says**
(phase 2 real-CLI fixes, R1, R2, R4, R14). Probed shapes: every shell call is
`Bash {command}`; `apply_patch` is `apply_patch {command}`; PostToolUse `tool_response` is a
string; the payload's `cwd` is the command's directory (its `workdir` resolved). The adapter
marks the canonical payload (`cluster:cwd_is_the_commands`, one constant in `vendors` and
`hook`) and the hook refuses a shell call whose `cwd` is outside the session's own tree and
write area (`cwd_outside`). `apply_patch` run as a program is refused in any position (sh -c,
an absolute path; D51). Tools: `write_stdin` (probed: fires no hook) and
`request_user_input*` (nobody answers) are refused by name; the goal and clock tools are
harmless; MCP tools arrive as `mcp__*`. Safety is never derived from `item.*` stream events, and
a PreToolUse with no PostToolUse is normal. A rewritten input (`updatedInput` from a bundle
step) is refused for Codex: it is in the canonical shape, and Codex applies one only with a
`permissionDecision` of "allow". Not built here (R5): Codex's direct tool mode with a
rollout cross-check of `tool_use_id` (closed by D70). Turned down: following `workdir` in
the guard instead (the CLI's own `cwd` is the one it runs).

**D68. The hook's trusted anchors and bounded work** (phase 2 guards, F25, F26, F27). A CLI
home is left out of `vendor_home` only when at or above the places the hook command names,
never the payload's cwd; logins stay refused. One budgets block: `CHECK_DEADLINE_S` (5 s),
`MAX_GLOB_ENTRIES`, `MAX_GLOB_WILDCARDS`, `MAX_REALPATHS`, `MAX_SCAN`; globs are expanded by
the guard within the entry budget; over any budget the call is refused (`over_budget`), never
allowed, because a hook that times out fails open on Codex and `agy`. Then one hard deadline
outside every blocking call: `hook.main` arms `setitimer` for `HOOK_DEADLINE_S` (8 s) on a
PreToolUse call and, when it fires, writes the vendor's refusal (`adapter.hook_reply`: exit 2,
or `agy`'s deny JSON) and exits. Automount refusal is by prefix of real automount points only:
macOS `/net`, `/System/Volumes/Data/home`, and `/home` when it resolves there; Linux none, so a
Linux `/home` is an ordinary path. Turned down: a thread watchdog (cannot interrupt a blocked
`stat`) and refusing every `/home` path (Linux users live there).

**D69. A recorded process tree is killed pid by pid, only what passes every check** (phase 2
fixes, F30; amends D49). The snapshot on disk is outside the Codex sandbox, but an `agy`
session has none. A recorded descendant is SIGKILLed only when all hold: pid and start time
match the record; it started no earlier than the turn (the CLI's recorded start; `ps` runs in
the C locale so `lstart` parses); it is not the caller, its group, an ancestor (the supervisor
or host), or a spared group; and either it is still a descendant (by parent chain) of the
verified, live CLI, or the CLI is dead and it is a true orphan (parent init, or a recorded
process that is one). A CLI that runs on unverified leaves the record untouched. Single pids
only: a recorded group id is never signalled; the verified CLI's group is killed only when it
leads its live group. The host stopping its own turn uses its in-memory snapshot; the copy on
disk serves only when the host died. Residual: an unsandboxed session that defeats the guard
could name another orphan of the same user started since the turn began (vendors.md section
4). Turned down: killing the recorded group (any group of the user could be named).

**D70. Codex runs in direct tool mode, and a shell call runs only as the rollout records it**
(R5; closes what D67 left open). Probed with codex-cli 0.174.0: in the models' own code mode
(`tool_mode: "code_mode_only"`) the model writes one JS `exec` program whose nested
`tools.exec_command` reaches PreToolUse as `Bash {command}`, but whose `tools.write_stdin`
fires no hook: `exec_command({cmd: "cat > f", tty: true})` then `write_stdin` wrote the file
with no hook for the text, and no switch removes `write_stdin`. With `model_catalog_json`
naming a copy of the CLI's `models_cache.json` whose models say `tool_mode: "direct"`, every
tool is a top-level call, the hook payloads keep their shape, and the pending call is already
in the rollout when PreToolUse runs: a `response_item` `function_call` named `exec_command`,
its `call_id` the payload's `tool_use_id`, its full arguments as JSON text. Without `tty` a
started process has its stdin closed, so `write_stdin` can feed only a `tty` process.
Chosen: direct mode by default (bundle `vendors.codex.tool_mode`: `"direct"` or `"code"`).
Compose copies the user's `models_cache.json` (the resolved Codex home of the `auth.json`
link) with every model's `tool_mode` set to `direct` and all else kept, into
`<codex home>/model_catalog.json`, named in `config.toml` and as a `-c` override; the host
rewrites it before every turn with the other files. No readable catalog with a model fails
the start as `codex_catalog_missing` ("run `codex` once so it writes its model catalog"), an
environment failure (`adapter.ENV_FAILURES`, `host.PAUSES`) handled as `cli_missing` and
`config_invalid`: the row is lost, the order pauses, no respawn is counted; on a resume the
row is left as it was. The PreToolUse hook command carries `--tool-mode direct --codex-home
<h> --codex-cwd <tree>` (`Vendor.hook_flags`, taken off by `cluster hook` and handed to the
adapter with the session's identity, `HookContext`), and the adapter refuses a shell call
unless the rollout backs it exactly (vendors.md 3.3): the transcript inside this session's
own Codex home by real path, the call found in the last 4 MiB within 2 s, `exec_command`,
known argument keys of their types, no `tty`, the same `cmd`, `sandbox_permissions` at most
`use_default`, a system shell, and `workdir` resolved from the session's tree equal to the
payload's `cwd`. `write_stdin` stays refused by name. Why: it closes the one way a session
could run text no hook saw, with facts the CLI writes before the hook runs, read from a file
the session can neither write (outside the sandbox's roots, refused by the guards) nor name
(the path is checked against the hook command's home). Verified on the real CLI through the
adapter's own composition (vendors.md 5). Cost: the catalog is a snapshot taken at compose
time; a model the CLI learns of later is missing until the session is composed again, and a
model the catalog lacks runs on the CLI's fallback metadata, which may be code mode, where
the cross-check finds nothing and refuses every shell call (fails closed, visibly). A user
who has never run `codex` (no `models_cache.json`; the build machine's `~/.codex` has none)
cannot start a Codex order until they do. Turned down: staying in code mode and documenting
the gap (a `tty` process takes any text); refusing `tty` from the payload (code mode's payload
has no `tty`, and its rollout has only the JS source); the binary's bundled catalog
(`codex debug models --bundled`: it lists other models than the account's, so the configured
model could be missing); writing the catalog once at clone setup (a stale copy shared by every
session of the order, with the same snapshot cost and a second place to keep in step);
cross-checking `apply_patch` the same way (its payload already carries the whole patch, which
the guard reads; the rollout's `custom_tool_call` adds nothing). Reverse: set
`vendors.codex.tool_mode = "code"` in the bundle; nothing else changes.

**D71. Nothing is killed from the record on disk unless the recorded CLI is verified alive**
(second verification, G1; reverses the part of D69 that killed a dead CLI's orphans from the
recorded tree, and removes `child.tree` from `state.json`). D69 took the "not earlier than the
turn" floor from the same `child.start` it distrusted for the pid: a record with a dead
`child.pid`, a 1970 start and a `tree` naming any parent-1 process of the user (on macOS every
app launchd started) made a stop, a resume or a host start SIGKILL it. Chosen: `kill_child`
signals only a recorded CLI that passes every check (lock, pid and start time, the CLI's name,
the session's markers on its command line, parent init or the verified host), and then only
the processes that are its descendants now, by parent chain, in a snapshot taken at that
moment (`kill_tree`'s other checks still apply), then its own live group. A CLI that is gone
leaves its tool commands running; the host log says so. The running host still kills its own
turn's tree from its in-memory snapshot, which no session can write. Why: the record is a file
a session without a sandbox can write; nothing in it may choose a victim. Cost: a host that
dies (SIGKILL, a crash) and whose CLI also dies leaves the turn's tool commands running until
they end by themselves (vendors.md 4). A tool started less than a second before the host died
was never in any snapshot anyway; with no snapshot read from disk that gap no longer matters.
Turned down: keeping the floor but taking it from the host's own `pid_start` (as forgeable);
killing the dead CLI's process group (any group of the user could be named); a signed record
(the key would live where the session can read it).

**D72. The guard reads commands as the shells that run them, names as the volume compares
them, and places by their real paths** (second verification, G2-G5, G7, G12; every vendor,
Claude included). (a) zsh: Codex runs every shell call as `zsh -lc` on macOS and Claude
Code's Bash tool uses the user's shell, while the guard models POSIX/bash. Chosen: one rule,
`zsh_syntax`, refuses the zsh-only constructs that run code or name a program: parameter
flags and forms (`${(e)...}`, `${~x}`, `${=x}`, `$~x`, nested `${${x}}`), `$[...]`, `=prog`
at a word's start, a `(` that continues a word or opens one inside a command's words (glob
qualifiers `*(e:...:)`, `*(+f)`, `ls *(N)`, `=(...)`; function definitions, `[[ ( ) ]]` and
`case` patterns excepted), `>!`, the builtins `repeat`, `foreach`, `zmodload`, `autoload`,
`setopt`, `unsetopt`, `emulate`, `sched`, `zpty`..., `print -z|-s`, `set -o` with a name bash
does not know, and assignments to zsh's special hashes (`aliases[x]=`, `options[...]=`,
`functions`, `commands`, `mapfile`...); in a here-document that expands too. `noglob`,
`nocorrect` and `-` are read as wrappers. Why: these are rare in agent-written commands (the
everyday set loses nothing but `printf ... =x`), and modelling zsh's expansions is a second
parser. Turned down: parsing zsh (two dialects to keep right); relying on Codex's shell
choice (not verified this round: G2(b) is open, so (a) is the only protection for now).
(b) A bash array assignment `x=(...)` makes `x` unknown, and git's subcommand (and gh's
command group) must be a plain literal word: no expansion, substitution, glob, brace or `~`;
git's global options may hold no expansion (G3). The session pre-push hook also takes the
task from the pushing worktree's own git dir: a task's worktree pushes only
`work/<cluster>/<task>` or `<task>-r<n>`. (c) Names are folded (NFC, then case-folded) on
every platform before they are compared: program names (`GIT`, `Gh`, `CLAUDE`), git and gh
subcommands, guarded path components and guarded places (`.Claude/settings.json`,
`.GIT/config`, `~/.CODEX`). Chosen over a volume probe: a probe costs a stat at hook start
and can differ between the tree and the homes; on a case-sensitive volume folding only
refuses more (a `.GIT` directory is guarded too). (d) "Inside the own tree" is decided on
real paths: the payload's cwd, `cd` targets (logical `..` then links resolved; `cd -P` and a
path's own `..` physically) and `git -C` are resolved, and a write's or read's real path is
taken from the unnormalised path, so `d/..` after a link is the link target's parent. A real
path is read back in the rules' names only through the cluster home's own pair and the write
areas outside it whose real path is at, under or above no guarded place; the guarded rules
are checked on the bare real path as well, so a renaming never stands alone (security
review). TMPDIR is a write area when it is a directory, not a link, the user's and writable
by no one else; its parent may be the user's (macOS `/var/folders/<x>/<y>`), and a link put
in its place is caught by the real-path check. (e) A recursive reader that follows links
(`grep -R`, `rg -L`, `find -L|-follow`, `ls -RL`, `du -L`, `tar -h`, `cp -RL`, `rsync -L|-k`,
`zip` without `-y`, `scp -r`) has its roots walked within the entry budget (`.git` aside)
and every link's real path checked (a link to a directory is walked in turn; over budget
refuses); `ls -R` is a recursive reader, and one rooted above a guarded home reads it.
Turned down: refusing every follow flag (`grep -R` in a clean tree is ordinary). (f) A
coding CLI is a child only when run: its name in interpreter code counts after a quote, `/`
or a shell separator, not inside prose; `make|just|task|rake|ninja` targets and a package
manager's install/remove/show subcommand at its real position (known options skipped with
their values; an unknown option voids it; never `run`, `exec`, `x`, `dlx`) name packages,
not runs; `cmake -E`, `bazel run`, `npx`, `uvx`, `pipx run`, `npm exec`, `env`, `xargs`
stay refused (security review). A make target's recipe may run the CLI: the recipe is not
seen by the hook anyway (module docstring). A program word whose own name comes from a
substitution or a glob (`$(which codex)`, `.../cod?x`) is refused. Reverse: each part is
one function in guards.py / hook_shell.py.

**D73. A coding CLI named anywhere in text the guard cannot parse is refused; a guess at an
opaque program word never waives its refusal** (security review of D72; reverses D72(f) in
part). (a) In interpreter code and unparsed lines the CLI names (`claude`, `codex`, `agy`)
count as a run wherever they stand as a word, not only after a quote, `/` or separator:
`subprocess.run('env codex exec hi'.split())`, `os.system('nice claude -p hi')` and
`execSync('timeout 9 agy -p hi')` ran a CLI past D72's position rule. Prose in interpreter
code (`print('the agy tool')`) is now refused too: code cannot be told from a run safely,
and refusing is the safe side. Packages and path segments (`claude-sdk`, `@openai/codex-sdk`)
a Python import (`from cluster.vendors import codex`) and parsed commands (`make codex`,
`echo codex`) are unchanged. (b) A program word that is
opaque (`$(echo git)`, `` `which gh` ``) is checked as git and as gh; every refusal of those
guesses now stands, the opaque-verb one included (`$(echo git) $x origin HEAD:main`,
`` `which gh` $v merge 1 ``), where D72 waived it by matching its detail text. The everyday
form the waiver was for, `[[ $a =~ ^b ]]`, is handled by its caller instead: the words of a
`[[ ... ]]` conditional are operands read as paths, never a program (a substitution in it is
still checked as its own command line); the everyday payload set is unchanged but for the
prose line above. Turned down: applying `_ACTION_WORDS` to interpreter
code only (the same false refusal, a second rule to keep in step).
Follow-up (second review of D73): (c) a path's last segment is the CLI's name too
(`os.system('/usr/local/bin/claude -p')`, `./codex exec`); only a dotted name, a package
(`claude-sdk`) and `@openai/codex-sdk` are not. The Python-import exemption is no longer a
lookbehind on the word `import ` (abusable: `'import codex -p'.split()[1:]`) but the removal
of whole import statements at a line's or a `;` statement's start before the scan; what
string games can still build a name (`'co'+'dex'`) the mention scan never claimed to stop.
(d) A reserved word counts only as its plain source (`_keyword`: unquoted, unescaped): a
quoted `"[["`, `'{'` or `"if"` is a program and gets the program checks. A `[[` conditional
must end with its own plain `]]` as the command's last word, else the command is refused
(`[[ a ]] git push` is a syntax error to bash, not a test).

**D74. agy runs as a hosted vendor, one `agy` process per turn, the message on stdin**
(decisions A, H, I; probed on agy 1.5.25/1.5.26, 2026-12-08, the user's login, scratch
trees). agy has no long-lived headless mode: `-p` runs one turn and exits; `--conversation
<id>` resumes it (same id, same context, probed). So it reuses `vendors/hosted.py` and `cluster
host run` as Codex does: per-turn processes, the host between turns, mail at turn end
(`mid_turn_mail` false, `background_wait` false, `self_restarts` false, `canonical_hooks`
false). The message goes on stdin, never in the argv (which `ps` shows every local user):
`--input-format stream-json` reads one NDJSON line, `{"event": "user", "message": {"content":
"<text>"}}`, runs that turn and ends at EOF (probed: a turn and a resume of it; the event and
field names were found from the CLI's own errors). The hosted base's `stdin_text` shapes the
line. (A first build passed `-p=<text>`: a bare `-p` reading stdin fails, "flag needs an
argument"; a security review flagged the argv exposure.) Session id: the `init` event's `conversation_id`. Usage:
`result.usage` is the conversation's running total across processes (probed: 9732 then 14218
input), turned into per-turn deltas; `cache_read_tokens` is outside `input_tokens`;
`thinking_tokens` counts as output. Efforts: one list in harness.VENDOR_EFFORTS; a model is
passed as `--model`, none means the CLI's default. A stop sends agy SIGTERM: it exits at
once and leaves its running tool command (`zsh -c ...`, its own session) behind, reparented to
init (seen in the real run); so the host now also kills, after any interrupted turn, what the
CLI left behind, under `kill_tree`'s checks (D71), not only when the CLI outlives its grace.
Turned down: a long-lived interactive process driven through a pty (no stable protocol; the
stream-json mode exists only with `-p`); SIGINT as agy's stop signal (its effect not probed).

**D75. No `--sandbox`; the PreToolUse hook is agy's only boundary** (decision B). Probed
with `--sandbox`: it refused `ls ~/.ssh`, but a command wrote a file outside the tree, read
`~/.gemini/settings.json` and reached the network; hooks still fired and a commit in a
worktree worked. It confines nothing the cluster relies on, and an unknown partial sandbox
would make refusals harder to reason about. Turned down: `--sandbox` (no write confinement,
no protection of `~/.gemini`), a cluster-made sandbox-exec profile (macOS-only, untested).
Stated as a weaker point in vendors.md §4.

**D76. Permissions off, every tool through the hook, tools narrowed by the agent file; the
session's files rewritten each turn and compared after it** (decisions C, D, G).
`--dangerously-skip-permissions` (permission mode `always-proceed`): no prompt can stall a
headless turn, and a hook deny still blocks (probed). The tools the hook sees are not the
init event's names: `run_command` {CommandLine, IsDaemon, ...} maps to Bash (no cwd
parameter: the shell starts in the session's tree; IsDaemon and unknown keys refused),
`read_file`/`write_file`/`edit_file` to Read/Write/Edit, `manage_task` list/status/kill and
`update_steps` are harmless; every other name (search_web, invoke_subagent, define_subagent,
swarm, call_mcp_tool, ...) is refused by name. `.agents/agents/cluster-<role>.md` carries a
`tools:` list that leaves the model those six (probed: plus the three MCP tools, which cannot
be removed and are refused). `inheritCustomizations: false` is never used: it also dropped
the workspace hooks (probed: a deny hook never ran). The files (`.agents/hooks.json`, the
agent file) live in the tree, so: the guard refuses any write to `.agents/`; both are in
`.git/info/exclude` and a tree tracking the hooks file is refused; the host rewrites them
before every turn and compares them after it. Which files are the adapter's is decided by
the composed path, never a resolved one; such a file is written and read back by
descriptors walked from the tree down (`O_NOFOLLOW` at each step, the temp file and the rename
relative to the last one), so a link anywhere on the way, the `.agents` root included, fails
the walk instead of being followed, even one swapped in mid-walk; a link at the file's own
name is replaced. After every agy turn the host kills what the turn left running (its
snapshots' descendants, `kill_tree`'s checks), so nothing of the session's is alive while the
files are written. A
change, a removal or any such link is `vendor_files_changed`, a StopFailure that pauses the order. Turned
down: `~/.gemini/config/hooks.json` (the user's global file, shared by every agy use);
trusting the files between turns without a check.

**D77. The hook learns who it serves from the turn's environment** (decision E). agy runs a
hook with its own environment (probed), with cwd `<tree>/.agents` and the payload's `cwd` as
the tree. The host sets `CLUSTER_HOME`, `CLUSTER_SESSION`, `CLUSTER_ROLE`, `CLUSTER_BRANCH`
and the homes from the launch for each turn (stripping inherited `CLUSTER_*`), so
`hooks.json` names no one and the lead and a reviewer sharing the clone share it safely.
Turned down: identity in the hooks file (two sessions in one tree would overwrite each
other's), a lookup by conversation id (unknown before the first init event).

**D78. A hook that fails is a deny** (decision F). agy fails OPEN on a hook that exits 2,
crashes or prints nothing (probed: both exit 2 and a crash let the call run). The composed
command is a `/bin/sh` wrapper: it prints the hook's output only when the hook exited 0 with
output, otherwise a deny JSON, and always exits 0. The hook's own deadline (8 s) is inside
agy's timeout (30 s). An agy-side timeout (a wrapper that hangs) still lets the call run: not
fixable from inside the hook, stated in vendors.md §4.

**D79. First run: no trust step, no update** (decision J). A fresh tree showed no trust
prompt and loaded `.agents/hooks.json` headless with no flag. Every turn sets
`AGY_CLI_DISABLE_AUTO_UPDATE=1`; it did not stop the CLI's update check (`update_status.json`
written during a turn), and the binary changed from 1.5.25 to 1.5.26 during the build by an
unknown hand. The adapter's ASSUMPTIONS block records the probed version; the smoke script
(`scripts/probes/vendor_smoke.py agy`) re-checks each fact and is the step to run after an
update.

**D80. The mention scan has no exemptions: a CLI's name in text the guard cannot parse is
refused** (orchestrator decision after a third review; reverses D72(f) and D73(c) in part).
D73's refinements were themselves differentials: removing import statements before the scan
hid the rest of the line from it (`import` can be a program or a shell function), and the
`@openai/` lookbehind in the shared word pattern also exempted `@openai/claude`. In text the
guard cannot parse (interpreter code, an opaque program, a substitution's output, an unparsed
line) the scan is now the plain word match `(?<![\w.-])(claude|codex|agy)(?![\w.-])` plus the
existing path and package forms, with nothing removed first and no lookbehind beyond it. False
refusals there are accepted (`python3 -c "print('the agy tool')"`, `python3 -c "import
codex"`); the refusal tells the model to put such code in a file. The allowances for a
package or target named as a plain argument stay only where the shell line is fully parsed
and the word is an argument of a known non-exec subcommand (`npm install @openai/codex-sdk`,
`pip install claude-sdk`, `make codex`). Turned down: further exemptions in the scan (each one
reviewed so far was a bypass).

**D81. agy's four customization roots and its rule files are watched around every turn**
(PR #54, B1/B2). agy loads `hooks.json`, `mcp_config.json`, `rules/`, `skills/`, `plugins/`
and `agents/` from `.agents/`, `.agent/`, `_agents/` and `_agent/` (real agy 1.5.26 ran a hook
from each for one call). (a) The guard's `vendor_config` covers all four (any case, through
links, every tool, every vendor). (b) The host lists the four roots by descriptors (no link
followed) before and after every turn. Expected there: its own composed files and the
directories leading to them, and a file a sibling host of the same tree composed, only with the
content whose hash that host's `spec.json` records (`file_hashes`, written by the supervisor).
Anything else is `vendor_files_changed` (the pause); before a turn the path is named and
nothing is removed. A role's agent file is never accepted by its name alone. (c) `GEMINI.md` and
`AGENTS.md`, which agy loads as rules from every directory between the turn's cwd and the
tree's root: see D86 (it supersedes the "tracked by git" rule first taken here). Turned down:
accepting `cluster-<role>.md` for every role (a session could plant another role's prompt). Residual in docs/vendors.md section 4.

**D82. The agy hook wrapper forwards one decision object only, run by `/bin/sh` by name**
(PR #54, B3; refines D78). agy fails open on any hook output that is not a decision. The
wrapper prints the hook's stdout only when the hook exited 0 and printed, on one line,
`{"decision":"allow"}` or `{"decision":"deny","reason":"..."}` (the forms `reply_json`
writes), else its own deny. The command is `/bin/sh -c '<script>'` with no single quote in the
script, so a user's fish or nu reads it as one word (an install path holding a single quote
is the exception). POSIX sh only: no jq, no python.

**D83. Process start times come from /proc on Linux** (PR #54, CI). procps derives `ps -o
lstart` from the clock minus the uptime on each call, so one process's start moved by a
second between two calls: a recorded turn tree never matched a fresh look and a stop killed
nothing. On Linux the host takes `/proc/stat`'s fixed `btime` plus the process's start ticks,
in lstart's form; macOS keeps `ps`. Also: on Linux `/tmp` is a write area that covered a
cluster home made under it; a temporary root of the write area never covers the cluster home
or `<cluster home>.hosts` now (only a write-area place inside them counts there).

**D84. A live host is never stopped by a resume; a turn's end seen early is waited for**
(PR #54, B4). `sessions.resume` of a hosted session whose host holds its lock posts the
message to the inbox, idle or mid-turn; the store's state is not asked, since it can read idle
while the host runs a turn that took a message before the row moved, and a stop then killed that
turn. A host that exits between the look and the post is composed again (`_resume_full`). And
when the resumed turn's Stop hook lands before the resume marks the row working, the host has
not yet written the turn's end: `_ended_meanwhile` waits up to `ENDED_SETTLE_S` (3 s) for it,
only when a Stop since the resume was recorded, instead of leaving the row working forever.

**D85. A turn's process groups are killed with its tree** (PR #54, B5). Each turn's CLI runs
in its own session (`start_new_session`), and agy and Codex run each tool command in its own
session too, so a process a tool command orphans at once is reparented to init before a
snapshot sees it. Each snapshot now also records which of the turn's processes lead their own
process group; on a stop and at every agy turn end the host SIGKILLs those groups as well as the
tree (`kill_groups`): never its own group, an ancestor's or a spared one, only a leader that
started no earlier than the turn and is still that process or gone (a pid is not reused while
its group has members). Residual: a process that leaves its group (`setsid`) between two
snapshots escapes.

**D86. Rule files without git: a worker's own worktree unchecked, every other tree held to a
baseline the supervisor moves** (orchestrator decision after two security reviews of the
hardened git helper; supersedes D81(c)-(d)). The host runs no git at all for GEMINI.md and
AGENTS.md: repository configuration a session can write reached git through per-protocol
keys, promisor remotes and upload-pack settings faster than a helper could be hardened, so
`gitcmd.hardened` and "tracked at composition" are gone. (a) A worker's rule files in its own
task worktree are not checked (`rule_files` is empty in its spec): they change only its own
later instructions, and the hook still guards every call. (b) Every other agy session (lead
and reviewer on the clone, integrator) holds its tree's rule files to a baseline taken at
composition (`rule_baseline`), kept in the host directory (`rules.json`): any difference before
or after a turn is `vendor_files_changed`, naming the path. (c) How the baseline moves: D88.

**D87. A hosted turn's zsh reads no user startup file** (PR #54, B6). agy and Codex run tool
commands with the user's login shell; zsh reads `$ZDOTDIR/.zshenv` (default `~/.zshenv`)
before the command the hook saw, so anything there ran unchecked. Every agy and Codex turn
gets `ZDOTDIR=<host dir>/zdotdir`, an empty directory the host owns; one found with anything
in it is moved aside (`zdotdir.bad-<time>`), never emptied, and a fresh one made. Claude
sessions are unchanged (not hosted; their goldens are byte-identical). Variables such as
`ANTIGRAVITY_CSRF_TOKEN` are not set by the cluster: agy sets them itself in its tool shells
(e2e evidence), so the cluster cannot scrub them (docs/vendors.md section 4). `/etc/zshenv` stays a residual.

**D88. Only the client's resume accepts changed rule files** (orchestrator decision after a
security review of D86's first form, which re-baselined when the supervisor detached the clone
at a new integration head: that read the new baseline from disk, so a rule file a session had
changed beside it was laundered in). The baseline is written once, at composition, and never
moved by the host or the supervisor on their own. Any difference, a legitimate new integration
head that changes a tracked GEMINI.md / AGENTS.md included, pauses the order with
`vendor_files_changed`, naming the path. That pause is not one the supervisor lifts
(`AUTO_RESUMED` is the usage limit and the hook self-test only; its backoff `until` does not
resume a paused order). The client's `resume` of an order paused for it is the explicit act
that accepts what the pause named, and only that: at the pause the host records the hashes it
found and the paths it named (`rules-pending.json` in its host directory). At the resume
(`host.accept_rules`), each session that recorded one takes those hashes as its baseline only
if the files still hash the same; a session that recorded nothing is left alone. If anything
changed since, the order stays paused, the resume's result lists the paths
(`changed_since_pause`) and the record is updated, so the next resume accepts that state. Cost:
an integration that edits those files pauses the lead once per change.

**D89. Cleanup keeps each hosted session's transcript** (PR #54, D-d). Order cleanup deleted
`<cluster home>.hosts/clusters/<cid>` whole, so the store's `transcript_path` named deleted
files, against D37. It now empties each session's host directory but `transcript.jsonl` (the
inbox, state, raw stream, logs and CLI home go, a Codex rollout and login link included) and
leaves the `removed` marker the roster skips; a directory left with nothing is removed.

**D90. A hosted session's transcript is its host's, recorded at composition** (PR #54, D-b,
D-c). The hook recorded the first `transcript_path` a payload named and never replaced it:
for Codex that was the CLI's rollout, whose format usage is not read from (usage stayed 0), and
an agy reviewer stopped after its verdict had none at all (never counted). The supervisor now
records `<host dir>/transcript.jsonl` when it composes a hosted session (a start and a full
resume), before any hook can run; the hook's "only when none" rule then keeps it.

**D91. A removed hosted session takes its composed files out of the shared tree** (PR #54,
N1, e2e blocker). The lead's host accepts a sibling's file only by the hash the sibling's
`spec.json` records; a reviewer's remove deleted its spec and left `cluster-reviewer.md` in
the clone, so the lead paused after every review and every resume paused again. `remove` (the
one path an ended, lost or dead session goes through, its host killed included) now deletes,
by descriptors from the tree down, each file its host composed, before the spec: never a file
another live host of the tree also composed (the shared `hooks.json`), and never one whose
content is no longer what it composed (left for the other hosts' check to report). A checking
host meets only "spec and file", "spec, no file" or "neither". Codex composes nothing in a tree.

**D92. A `vendor_files_changed` pause says what it found, and the user's resume of it acts at
once** (PR #54, N2, N3). The pause's detail names each path for what it is: "changed cluster
file <path>" (a file the host composed), "unexpected file <path>" (in a root agy loads from),
"changed rule file <path>" (GEMINI.md / AGENTS.md), prefixed "before the turn" or "after the
turn". `whyheld.pause` carries it (`found`, and in `detail`), so `cluster status`, `inbox`,
`report` (JSON `pause` and its text), `/api/status` and the UI (the order's line and "Needs
you") show it; the resume result lists `changed_since_pause` when the files moved again. The
client's resume that lifts this pause also clears the order's start-failure backoff record, so
the lead is woken at the next tick rather than after `until` (300 s, doubling): the backoff
exists to space out automatic retries, and this pause has none.

**D93. A hosted turn stopped mid-way keeps the usage its CLI had counted** (PR #54, N4).
Codex says a turn's usage only at `turn.completed` and agy only in `result`; a hold's stop at
`ready_for_main` cut the turn before either, so its calls were never counted. When a turn
ends with no total, the host takes what the CLI recorded so far: agy, the `step_update`
`agent_response` steps' usage (`DONE`; e2e: their sum equals `result.usage`'s turn share)
added to the thread's last totals; Codex, the last `token_count` (`info.total_token_usage`,
the same running totals) in the thread's rollout under its `CODEX_HOME`, read from the end. It
is recorded only when it is above the last totals (a turn stopped before its first model call
adds no entry), and it becomes the thread's last totals, so the next turn's delta stays right.
The row ends as a stopped Claude session's does: `working` with `stopped_at` (what an unpause
or a reopen resumes); unchanged.

**D94. agy's self-update is a known weak point; doctor says when the CLI is not the version
the adapter was verified on** (PR #54, N5). The e2e run showed agy updating itself inside a
cluster turn despite `AGY_CLI_DISABLE_AUTO_UPDATE=1`. The cluster does not stop it (it does
not own the install). A vendor declares `verified_version` (agy: the ASSUMPTIONS block's,
1.5.25); `cluster doctor`'s vendor line and `--json` (`verified_on`, `version_mismatch`) warn
when the found version differs, with the advice to rerun `scripts/probes/vendor_smoke.py agy`.
A warning, never a problem: doctor's exit status is unchanged. Also in this round: the UI's
finished table shows the vendor; a session at `spawning` whose `stalled_at` is only the
start's claim is not shown stalled; the host's stop log no longer says nothing was killed when
the group kill killed the tool commands.
