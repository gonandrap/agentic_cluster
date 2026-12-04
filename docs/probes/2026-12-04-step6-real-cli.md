# Step 6: real-CLI measurements and checks

Date: 2026-12-04. Claude Code `2.1.337`, by hand, on the host the cluster targets. Code: step 5
(PR #7, branch `build/05-clones-main`) with step 4's harness and default bundle. Scripts:
`scripts/probes/` (this PR). Method as in `2026-12-04-v0-probes.md`, whose `pid: null` lines this
PR corrects.

Paths: `$HOME` is the user's home; `<scratch>` is `$HOME/.claude/jobs/<job>/tmp/step6`;
`CLUSTER_HOME=<scratch>/home`. The project is a fresh cluster clone of painforwisdom made by
`clones.setup_clone` from a local bare mirror (`git clone --bare` of the public repo into
`<scratch>/painforwisdom.git`), so nothing could reach GitHub. Order `o-probe6`, cluster
`k-0000006a`, task `t-0000006b`. Sessions `cluster-probe6-1` to `-8`; all were stopped and removed
at the end, plus the two copies the fork tests made.

## Results

| # | Check | Verdict | Deciding evidence |
|---|---|---|---|
| 1 | Start context and wake, lead and worker | **holds** under the wake rule (within target, at most 2 calls per wake, at most 1,500 tokens growth per wake); a per-call bound of 1.1 x start would fail, so the spec does not use one | Lead 6,642 (target 18,000), worker 13,260 (target 20,000). Wake restarting the wait: 2 calls; wake that only reads: 1 call. First-call reads grow 747 to 897 tokens per wake; by the second wake the call is 1.23 x start (lead), 1.13 x (worker). |
| 2 | The 12 plugins and MCP servers of probe A | **explained; composed settings stop all but one** | They are binary built-ins (`cc-plugin-*@builtin`), untouched by `enabledPlugins: {}`, registering 0 hooks/skills/agents/commands. Artifacts (`artifact_tool_denied (deny_rule)`), chrome (`--no-chrome`) and claude.ai connectors (`Disabled via disableClaudeAiConnectors`) are off; `easel` stays unless named false in `enabledPlugins`. |
| 3 | `--setting-sources project` alone | **holds** | Auth works; `Found 0 plugins (0 enabled, 0 disabled)` (user); `Registered 0 hooks from 10 plugins` (lead's first launch; 12 in every other launch, see check 1); the stub hook ran on PreToolUse, PostToolUse, Stop. |
| 4 | `--agent` with `--bg` | **holds, both ways** | `--agents` + `--agent`: system prompt is the definition (`agent_type: cluster-worker`) although the launcher warns "no agent named 'cluster-worker' — starting with the default template". Installed file alone (no `--agents`): works, no warning. Neither: default system prompt, debug-log warning only, no `agent_type`. |
| 5 | What a bare `--resume` keeps | **holds** | `respawnFlags` keep every composed flag; resumes ran with the same agent, mode, effort, model, window (180000). A resume with the full composed flag set forks, even of a stopped session (fewer flags untested). |
| 6 | Stop and resume states, the three traps | **holds, with corrections** | Stopped row: no `pid` key, `state: stopped` (or `done` kept). Killed row: no `pid`, `state: working`, then **the CLI restarted the session itself** 16 s later and re-ran the interrupted command (one kill observed). Live resume and flagged resume start copies; the flagged copy carried the name passed with `-n` (reuse without `-n` untested). |
| 7 | `claudeMdExcludes`, `autoMemoryEnabled: false`, `enabledPlugins: {}`, permission mode | **holds** | `Loaded 1 CLAUDE.md/rules files: [Project] <clone>/CLAUDE.md`; no memory written (an empty `memory/` directory did appear); 0 user plugins; payload `permission_mode: auto`. |
| 8 | Worktree trust | **a worktree needs no entry of its own** | Worktree entry removed, clone entry kept: session ran to `done`. Clone entry removed too: `Workspace not trusted. Run claude in <worktree> ...`. |
| 9 | Hook mechanics | **holds** | Exit 2 blocks Bash; the model saw `PreToolUse:Bash hook error: [<hook command>]: <stderr>`. Only `hookSpecificOutput.additionalContext` reaches the model. Fires for `mcp__probe__ping` and a subagent's Bash (`agent_id` set). Project `disableAllHooks: true` did not stop the `--settings` hooks. |
| 10 | `autoContinueAtUsageLimit` from `--settings` | **accepted; effect inconclusive** | No validation complaint in any log; the binary reads it by name (`xD("autoContinueAtUsageLimit")`); nothing logs its value. The limit was not approached. |

## What the build must change

**Sessions (step 8) and supervisor (step 9):**

1. **Never pass flags on a resume.** Bare resume carries all of them (check 5); the full composed
   flag set (with `-n <same name>`) forked. Fewer flags, and a copy's name without `-n`, are untested.
2. **Crash restarts are the CLI's.** A killed `--bg` session comes back by itself, same id, with
   "Continue from where you left off. Note: this session was automatically restarted after its
   process exited unexpectedly; ..." and, in the one kill observed, redid the interrupted step 16 s
   later. Reconcile must give a pid-less session it did not stop a restart window to reappear (spec:
   configurable, default 30 s) before a guarded resume; otherwise the guard's `claude stop` kills the
   CLI's own restart. Window and re-run rest on a single kill.
3. **Read the roster by the `pid` key's presence**, never `pid: null` and never `state`: `state` and
   `detail` are written by an LLM classifier (`[classifier] working (llm) · background sleep 25
   running`), e.g. `blocked` after the model said a command was refused, `idle`/`working` after the
   last turn. Names can repeat (item 1: a copy started with the same `-n`), so adopt by name only while no `id` is recorded.
4. **Check the agent.** A missing definition starts silently with the default prompt. The first hook
   payload's `agent_type` must be `cluster-<role>`; if absent or different, stop the session, `lost`.
5. **Usage:** skip assistant entries whose model is `<synthetic>` (written for an interrupted call).
6. **Mail:** PostToolUse prints `{"hookSpecificOutput": {"hookEventName": "PostToolUse",
   "additionalContext": "..."}}`; any other shape is dropped silently.

**Bundle (done in this PR):** the worker, reviewer and integrator deny `SendFeedback` (about 1.9K
tokens) and `Skill` (about 1.1K with the project's skill listing, which here offers painforwisdom's
`coach-ship-it`, a release-and-deploy skill); `plugins` names `cc-plugin-easel@builtin` and
`easel@builtin` false (both spellings, as in the lean variant). The lead keeps its list (it had no
`SendFeedback` in its run). Still open: `Agent` for workers (about 4K: the tool plus a listing of 13
agent types, the project's 5 included). The default bundle with these changes was not re-measured
as a whole; the lean variant below is the same change for the worker.

**Trust (step 5):** worktree entries are unnecessary (harmless). `untrust` leaves the clone's entry
because the CLI writes its own keys under it (21 after these probes), so `~/.claude.json` keeps one
entry per cluster forever; cleanup should drop the whole entry once the directory is deleted.

---

## 1. Start context and wake cost

Setup, through the cluster's code (`scripts/probes/step6_setup.py`): order at `starting`;
`clones.setup_clone` (clone, `cluster/k-0000006a` pushed to the bare mirror, hooks, role
definitions installed in the clone's `.claude/agents/`, trust); `worktrees.add_task_worktree`
(worktree on `work/k-0000006a/t-0000006b`, trust); `harness.compose` with the default bundle for the
lead (cwd: clone) and the worker (cwd: worktree), `cluster_bin` set to the stub hook
(`scripts/probes/stub_cluster.py`, which logs each payload and exits 0). Spawn
(`scripts/probes/step6_spawn.py`): `claude --bg -n <name>` + the composed flags + `--debug-file`
(a probe aid), environment `harness.scrub_env` + the composed env.

```bash
CLUSTER_HOME=<scratch>/home uv run python scripts/probes/step6_setup.py <scratch>/painforwisdom.git <worktree>/scripts/probes/stub_cluster.py <scratch>
uv run python scripts/probes/step6_spawn.py <scratch>/launch-lead.json cluster-probe6-1 "Probe, not a real order. Run this as a BACKGROUND Bash command (run_in_background true): sleep 25; echo 'event e-1 task t-1 delivered pr 12'. Then end your turn at once without polling. When it completes the first time, start the same background command once more and end your turn. When it completes the second time, reply with the single word ack." --debug-file <scratch>/debug-1.log
# worker: launch-worker.json, cluster-probe6-2, the same prompt with "message from lead: carry on"
```

Flags as spawned: `--agents <json> --agent cluster-<role> --setting-sources project --settings
<file> --permission-mode auto --model opus --effort high --autocompact 200000 --no-chrome`.

Usage per turn (`scripts/probes/step6_usage.py <transcript>`; calls are distinct `message.id`s;
reads = input + cache read + cache write):

| Session | Turn | Calls | Call 1 reads | Call 2 reads | x start (call 1) |
|---|---|---|---|---|---|
| lead | start (prompt) | 2 | **6,642** (2 + 0 + 6,640) | 6,967 | 1.00 |
| lead | wake 1 (restart the wait) | 2 | 7,389 (4 + 6,965 + 420) | 7,720 | 1.11 |
| lead | wake 2 (read, reply) | 1 | 8,144 (4 + 7,718 + 422) | | 1.23 |
| worker | start (prompt) | 2 | **13,260** (2 + 0 + 13,258) | 13,743 | 1.00 |
| worker | wake 1 | 2 | 14,157 (4 + 13,741 + 412) | 14,523 | 1.07 |
| worker | wake 2 | 1 | 14,946 (4 + 14,521 + 421) | | 1.13 |
| worker, lean variant (`-3`: also `SendFeedback`, `Skill`, `advisor` denied; `easel`, `diff` off) | start | 1 | **10,254** | | |

Model `claude-opus-5-5` on every call. Each wake opens with a `<task-notification>` user turn whose
cache write is about 420 tokens; the rest of the growth is the previous turn. Wake cost while warm
(lead, wake 1): 6 input, 14,350 cache read, 753 cache write, 156 output.

Against the targets: start context holds for both (6,642 < 18,000; 13,260 < 20,000). At most 2 calls
per wake holds. The spec's pass rule (first-call reads grow at most 1,500 per wake) holds: +747/+755
(lead), +897/+789 (worker). A bound of each call at most 1.1 x start fails from the first wake for the
lead (7,389 = 1.11 x) and by the second for the worker: growth is cumulative and a lean start makes
10 % small (664 tokens for the lead), less than one wake's fixed notification plus a turn. Within a
wake, call 2 is at most 1.05 x call 1. Two wakes per role were run, not the five step 6 lists.

**What fills it.** Since 2.1.337 the transcript records the request: an `api-request-shape` entry
(system blocks and tool definitions as sent) and the `attachment` entries before the first
`api-request` (CLAUDE.md, listings, environment). `scripts/probes/step6_breakdown.py` sizes each in
characters and scales to the measured tokens (an estimate per part; the total is measured):

| Contributor | Lead (tokens, est.) | Worker | Bundle can remove? |
|---|---|---|---|
| Agent definition (system prompt; replaces Claude Code's default) | 1,079 | 865 | no (it is the role) |
| Project `CLAUDE.md` (`instructions` attachment) | 1,058 | 1,020 | no (project's) |
| `Bash` tool | 986 | 948 | no |
| `Read` tool | 750 | 721 | no |
| `Skill` tool + `skill_listing` (the project's 3 skills) | 702 + 421 | 675 + 404 | yes: deny `Skill` (measured, worker) |
| `ToolSearch` tool | 563 | 541 | only with `tool_search: false` (then deferred tools load in full) |
| `Agent` tool + `agent_listing_delta` (13 agent types) | denied | 1,732 + 2,233 | yes: deny `Agent` (as the lead does) |
| `SendFeedback` tool | absent this run | 1,936 | yes: deny (measured, worker) |
| `Edit`, `Write` | denied | 373 + 249 | no (worker) |
| environment, session context, model, date, auto-mode attachments | about 640 | about 1,060 | no |
| deferred tool names, `DeferredToolPlaceholder`, `advisor`, prompt | about 420 | about 490 | `advisor` deny did not remove it |
| Claude Code's identity line (`system[0]`) | 21 | 20 | no |

Not present, so nothing to remove: user `CLAUDE.md` and `rules/`, any memory section, user or
marketplace plugins, plugin skills/agents/commands, MCP servers except `easel` (a deferred name and
one instructions line), Claude Code's default system prompt (replaced by `--agent`). The
`session_context` attachment carries the account's identity; it cannot be turned off by any key
tried.

Lean variant (`cluster-probe6-3`, worker): the composed settings plus `permissions.deny` +=
`SendFeedback, Skill, advisor` and `enabledPlugins` naming `cc-plugin-easel@builtin`,
`easel@builtin`, `cc-plugin-diff@builtin`, `diff@builtin` false
(`scripts/probes/step6_variant.py`). Tools sent: `Agent, Bash, Edit, Read, ToolSearch,
DeferredToolPlaceholder, Write, advisor`; start context **10,254** (−3,006). Debug log: `Found 13
plugins (10 enabled, 3 disabled)`, no `easel` server.

**Floor** (empty brief, no project `CLAUDE.md`), from the measured totals minus the estimated
`CLAUDE.md` and prompt parts: lead about 5,450; worker about 12,100 as bundled, about 9,200 with
`SendFeedback` and `Skill` denied, about 5,200 with `Agent` denied as well. Not measured directly
(a session without the project's `CLAUDE.md` was not run). The targets need no revision.

The lead's first launch loaded 10 built-ins (`easel` and `diff` missing) and its later launches 12;
every other session loaded 12. The cause is not in the log; the difference is one deferred tool name.

## 2. The built-in plugins and MCP servers

Debug log, lead and worker (`--setting-sources project`, composed settings):

```text
Loaded 21 installed plugins from $HOME/.claude/plugins/installed_plugins.json
Found 0 plugins (0 enabled, 0 disabled)                <- marketplace/user plugins: none
Found 13 plugins (12 enabled, 1 disabled)               <- built-ins
cc-plugin-sec-default@builtin not seated: no managed settings and not a Team or Enterprise organization
hooks module cc-plugin-agents-md@builtin loaded (native, environment 1, tier builtin); events: ...
Total plugin skills loaded: 0 ... Total plugin commands loaded: 0 ... Total plugin agents loaded: 0
Registered 0 hooks from 12 plugins
Artifacts MCP server not added: artifact_tool_denied (deny_rule)
[claudeai-mcp] Disabled via disableClaudeAiConnectors setting
$.tool.register (cc-plugin-easel): mcp__easel__chart (1 tool(s) on server "easel"); connecting
```

The 12 are compiled into the binary: agents-md, telemetry, privacy, plugin-authoring, tips, promos,
title-mark, terminal-progress, example-prompts, verbs, diff, easel. `enabledPlugins: {}` concerns
marketplace plugins only, so it leaves them on; they add no hooks, skills, agents or commands. Of
probe A's MCP servers, `claude-artifacts` is stopped by `Artifact` in `deny_tools`,
`claude-in-chrome` by `--no-chrome` (no `claude-in-chrome` line in any log), the claude.ai
connectors by `disableClaudeAiConnectors`. `easel` remains (one deferred tool, `mcp__easel__chart`,
and a one-line MCP instructions block); naming it false in `enabledPlugins` removed it (lean variant
above; both spellings were passed, the log does not say which matched). Verdict: explained; the
composed settings stop all but `easel`.

## 3. `--setting-sources project` alone

The composed flags already use `project` alone, so sessions 1 and 2 are this check: they
authenticated and made their calls; user plugins `Found 0 plugins`; built-in hooks `Registered 0
hooks from 10 plugins` (lead) / `12` (worker); the cluster's entries ran:

```text
Hooks: PreToolUse:Bash [<worktree>/scripts/probes/stub_cluster.py hook] finished with status 0 (82ms)
Hooks: PostToolUse:Bash [... hook] finished with status 0 (63ms)
Hooks: Stop [... hook] finished with status 0 (44ms)
```

No other command hook appears in any log. The CLI still watches `$HOME/.claude/settings.json` for
changes (`Watching for changes in setting files $HOME/.claude/settings.json, ...`) but nothing from
it loaded. Verdict: holds (matches probe A).

## 4. `--agent` under `--bg`

| Session | Definition available | Launcher | System prompt (`api-request-shape`) | Hook `agent_type` |
|---|---|---|---|---|
| `-1` lead, clone | `--agents` + installed file | no warning | "You lead one cluster: ..." | `cluster-lead` |
| `-2` worker, worktree | `--agents` only (the clone's installed files are untracked, so not in the worktree) | `warning: no agent named 'cluster-worker' — starting with the default template` | "You are a worker in a cluster. ..." | `cluster-worker` |
| `-4` lead, clone, Haiku | installed file only (`--drop=--agents`) | no warning | "You lead one cluster: ..." | `cluster-lead` |
| `-5` worker, worktree, Haiku | none (`--agents` and `--agent` dropped; settings `agent: cluster-worker`) | no warning | Claude Code's default ("You are an agent working with the user ...") | absent |

Session 5's debug log: `Warning: agent "cluster-worker" not found. Available agents: claude,
claude-code-guide, Explore, general-purpose, lead, Plan, reviewer, shipper, site-worker, ...`; its
transcript has no `agent-setting` entry. So the settings key `agent` is read, and a definition found
nowhere degrades silently. Verdict: `--agents` and an installed file each work under `--bg`; the
launcher warning with `--agents` alone is cosmetic. Build: check `agent_type` (above); optionally also
install the definitions into each worktree (its `info/exclude` is the clone's) to silence the
warning.

## 5. What a bare resume keeps

Saved options (`$HOME/.claude/jobs/<short>/state.json`, `respawnFlags`), lead:

```text
['-n', 'cluster-probe6-1', '--agents', '{"cluster-lead":...}', '--agent', 'cluster-lead',
 '--setting-sources', 'project', '--settings', '<CLUSTER_HOME>/clusters/k-0000006a/settings/s-probe6l.json',
 '--permission-mode', 'auto', '--effort', 'high', '--autocompact', '200000', '--no-chrome',
 '--debug-file', '<scratch>/debug-1.log', '--model', 'opus']
```

The worker's is the same with its own values. Bare resume:

```bash
cd <clone> && claude --bg --resume <lead session id> -- "Probe resume. Reply with the single word ok."
note: woke session 800d063c with its saved options (-n, --agents, --agent, --setting-sources, --settings, --permission-mode, --effort, --autocompact, --no-chrome, --debug-file, --model).
```

Behaviour after every bare resume (four on the worker, one on the lead): hook payloads
`agent_type: cluster-worker|cluster-lead`, `permission_mode: auto`, `effort: {"level": "high"}`;
transcript model `claude-opus-5-5`; debug `effectiveWindow=180000` (200000 − 20000); `Registered 0
hooks from 12 plugins`; claude.ai connectors disabled; no chrome server. Nothing is dropped, so the
supervisor passes nothing on resume.

Resume **with** the full flag set, of a stopped session:

```bash
claude stop 800d063c
claude --bg -n cluster-probe6-1 <composed flags> --resume <lead session id> -- "Probe resume with flags. Reply with the single word ok."
note: background session 800d063c keeps its own saved options, so the flags you passed started a copy as 9e7d3f63. Without flags, the same command continues 800d063c itself.
```

The roster then held two rows named `cluster-probe6-1` (`800d063c` and `9e7d3f63`); the command
passed `-n cluster-probe6-1` itself, so the copy's name is the one passed, and whether a copy reuses
the name without `-n` is untested. Only the full flag set was tried. The copy was stopped and
removed. Verdict: holds; the full flag set on a resume forks here too.

## 6. Stop and resume states, and the traps

Roster rows (`claude agents --json --all`), all observed:

| Situation | Row |
|---|---|
| running, idle | `"pid": <n>, "status": "idle", "state": "working"` (or `done`, `blocked`) |
| `claude stop` of an idle session in `working` | no `pid`, no `status`, `"state": "stopped"` |
| `claude stop` of an idle session in `done` | no `pid`, no `status`, `"state": "done"` |
| `claude stop` during a 150 s foreground command | no `pid`, `"state": "stopped"`; the command's process was gone |
| `kill -9` of the session's process during the command | no `pid`, `"state": "working"`; the command's shell and `python3` survived (orphans, removed by hand) |

There is never a `pid: null`; the earlier probe file said so and is corrected in this PR.

Resume of each (bare, same id every time):
- **Stopped while idle:** continues normally.
- **Stopped while working:** the interrupted call is closed in the transcript by a tool result
  `[Tool call interrupted: the session ended before this call's result was recorded, so its outcome is
  unknown. Check whether it took effect before relying on it or running it again.]` and an assistant
  entry `No response requested.` with model `<synthetic>` and zero usage; then the new message runs.
- **Killed:** before anyone resumed it, the CLI restarted it (debug: `[sessionRestore] Auto-resuming
  interrupted turn for bg crash-respawn`, 16 s after the kill) with a user message `Continue from
  where you left off. Note: this session was automatically restarted after its process exited
  unexpectedly; the user has not sent a new message since the restart. Re-verify anything
  time-sensitive (branch state, running processes, prior partial work) before continuing.` The model
  ran the same 151 s command again. (One kill was made: the 16 s delay and the re-run are a single
  observation.) `claude stop` then stopped that restart (`state: stopped`), and a
  bare resume continued as the same id.

The three traps:
1. **Resume of a live session** (idle, pid present): `note: session e5933595 is already running in
   the background, so this started a copy as b03f002e.` Guard 3 (stop first) is needed.
2. **Resume with flags**: the full composed flag set forked even a stopped session (check 5); the
   copy carried the name passed with `-n` (reuse without `-n`, and fewer flags, untested).
3. **A pid-less session not stopped by us**: it may be the CLI's own crash restart in progress (above);
   guard 3's `claude stop` would cancel it. Stop then resume still worked. `claude stop` returned only
   after the pid was gone in every case here (no race seen).

A foreground `sleep 120` was refused by the CLI itself (`Blocked: sleep 120 followed by: echo slept.
To wait for a condition, use Monitor ...`) with no PreToolUse call: the CLI's checks run before hooks.

## 7. Memory, plugins, permission mode without the user layer

- `claudeMdExcludes` (the composed list: `$HOME/.claude/CLAUDE.md`, `$HOME/.claude/rules/**`, and the
  memory files of `CLUSTER_HOME` and each directory above it): every session logged `Loaded 1
  CLAUDE.md/rules files: [Project] <clone or worktree>/CLAUDE.md`. Probe A without them loaded the user
  `CLAUDE.md` and `rules/context7.md` too. Holds, `rules/**` included.
- `autoMemoryEnabled: false`: the system prompt is the agent definition alone (no memory section) and
  no memory file was written. An empty `memory/` directory appeared under the clone's
  `$HOME/.claude/projects/<slug>/` at 20:50:41 UTC; no debug log has a line at that second, so its
  writer is unknown. Holds for writes.
- `enabledPlugins: {}`: `Found 0 plugins (0 enabled, 0 disabled)`; superpowers, serena and the rest
  of the user's marketplace plugins are absent. Holds (built-ins: check 2).
- Permission mode: hook payloads and transcript `permission-mode` entries say `auto`, from the flag
  and `permissions.defaultMode`. Holds.

## 8. Trust of a worktree

```bash
CLUSTER_HOME=<scratch>/home uv run python scripts/probes/step6_trust.py untrust <CLUSTER_HOME>/clusters/k-0000006a/wt/t-0000006b
# before: {clone: true, wt/t-0000006b: true}   after: {clone: true}
uv run python scripts/probes/step6_spawn.py <scratch>/launch-worker.json cluster-probe6-8 "Probe. Reply with the single word ok." --model haiku
# started; ran to state done; no entry for the worktree appeared afterwards
CLUSTER_HOME=... uv run python scripts/probes/step6_trust.py untrust <CLUSTER_HOME>/clusters/k-0000006a/clone
uv run python scripts/probes/step6_spawn.py <scratch>/launch-worker.json cluster-probe6-9 ...
Workspace not trusted. Run `claude` in <CLUSTER_HOME>/clusters/k-0000006a/wt/t-0000006b once and accept the trust prompt, then retry.
```

Verdict: a worktree of a trusted clone needs no trust entry of its own; it uses the clone's (the CLI
also keeps the worktree's project state under the clone's key: no worktree key was ever created).
`worktrees.add_task_worktree` trusting the worktree is harmless but unnecessary.

## 9. Hook mechanics (stub hook)

Session `cluster-probe6-6`: worker settings, Haiku, plus `--mcp-config <scratch>/mcp-probe.json`
(`scripts/probes/tiny_mcp.py`, one tool `ping`). Prompt: `echo BLOCKME`, `echo MAILME`,
`echo MAILME_B`, `echo MAILME_C`, call `mcp__probe__ping`, an `Agent` subagent running
`echo SUBAGENT`, then quote every refusal and extra message.

- **Exit 2 blocks.** Transcript tool result: `PreToolUse:Bash hook error: [<worktree>/scripts/probes/stub_cluster.py hook]: cluster stub: refused, the command contains BLOCKME (probe 9)`. The model quoted it. The hook's command line is shown to the model.
- **Mail mid-turn.** `{"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": "MAIL A: the word is PELICAN"}}` became a `hook_additional_context` attachment and the model reported `PostToolUse:Bash hook additional context: MAIL A: the word is PELICAN`. Top-level `{"additionalContext": ...}` (HERON) and plain stdout (OTTER) were recorded as `hook_success` but never reached the model ("returned only their echo output, with no extra messages").
- **Payload fields** (PreToolUse): `agent_type, cwd, effort, hook_event_name, permission_mode, prompt_id, scratchpad_dir, session_id, tool_input, tool_name, tool_use_id, transcript_path`; PostToolUse adds `duration_ms, tool_response`; Stop has `background_tasks, last_assistant_message, session_crons, stop_hook_active` and no tool fields. The hook process gets the settings file's `env` (`CLUSTER_SESSION` etc.).
- **`mcp__*`**: PreToolUse and PostToolUse fired for `mcp__probe__ping` (and for `ToolSearch`).
- **Subagent**: the subagent's `Bash echo SUBAGENT` fired PreToolUse/PostToolUse with the parent's `session_id`, `agent_type: general-purpose` and `agent_id: <id>`. The `Agent` call itself ran asynchronously (PostToolUse at launch).
- **`disableAllHooks`** (session `-7`, cwd `<scratch>/dah`, a plain directory whose `.claude/settings.json` is `{"disableAllHooks": true}`, found by the CLI): `Hooks: PreToolUse:Bash [... hook] finished with status 0`, PostToolUse and Stop likewise; two `DAH-PROBE` entries in the hook log. The project file did not stop the `--settings` hooks (whose file sets `false`).

Verdict: holds.

## 10. `autoContinueAtUsageLimit`

The composed settings file sets `autoContinueAtUsageLimit: true`. No log line mentions it or any
settings validation problem; the binary reads it by name (`function kzo(){return
xD("autoContinueAtUsageLimit")[0]}`). Accepted; what it does at the limit was not observed.

## Not measured

The results above do not cover these (wakes: only in part).

- **Five wakes per role:** two were run per role.
- **A cold wake** (after the cache TTL): every wake here was warm.
- **Auto mode:** the `autoMode` fields' effect (the bundle's `auto_mode` is `{}`); `effortLevel` from settings without
  `--effort` (the flag was always passed and is kept on resume).
- **The SIMPLE env check:** whether `CLAUDE_CODE_SIMPLE` and the other `SCRUB_ENV` names in the
  user's shell switch hooks off (PR #5's list).
- A direct measurement of the floor without the project's `CLAUDE.md`.

## Cleanup

All sessions stopped (`claude stop`) and removed (`claude rm`), the copies `b03f002e` and `9e7d3f63`
included; the orphaned command left by the kill test was killed. Trust: the setup added
`projects[<CLUSTER_HOME>/clusters/k-0000006a/clone]` and `projects[.../wt/t-0000006b]` with
`hasTrustDialogAccepted: true`; both keys were removed through `trust.untrust`. Left in the user's
Claude config, written by Claude Code itself: the clone's entry (21 keys of its own, no trust key) and
`projects[<scratch>/dah]` (the non-git directory of check 9, `hasTrustDialogAccepted: false`). The
cluster's `untrust` does not remove such keys by design (step 5).
