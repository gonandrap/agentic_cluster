# Decision log: vendor-agnostic sessions (2026-12-07)

Decisions taken without the user, for review. Each has what was chosen, why, and what was turned
down. "Reverse" says what changing it later costs. The design is in [../vendors.md](../vendors.md).
Later entries (from the build) are appended at the end.

## Needs your eye first

- **D3**: the contract number stays 1 although `push` gains a flag.
- **D7**: Codex is built from documentation only; the CLI is not installed here.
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
mail one turn late. To revisit after a real-CLI probe.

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
`CODEX_HOME` are under the cluster home, already refused by `cluster_home`.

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
the line; the patch paths are an addition, never a substitute).

**D45. The user's Codex home is named on the hook command** (phase 2 review fix). Compose
resolves `$CODEX_HOME` (else `~/.codex`) through its symlinks (`Vendor.user_dir`, from the
supervisor's environment) and writes it as `--vendor-home` (`CLUSTER_VENDOR_HOME`), as
Claude's `--config-dir`; the session's environment never supplies it. The same resolved path
is recorded in the host's spec and is what the session's `auth.json` links to, so the login
the session uses is the one the guards protect. The guards hold both the named path and its
real path.

**D46. The other CLIs' homes are guarded exactly as `~/.claude` is** (phase 2 review fix;
amends D42, which refused reads of `~/.codex` and `~/.gemini` outright). Parity, per branch:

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
