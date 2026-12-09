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

- State: `<cluster home>.hosts/clusters/<cid>/<session_id>/` (a sibling of the cluster home,
  outside every sandbox writable root, D61) holds `state.json` (pid and its start time, status
  `busy|idle`, vendor session id, name, cwd, started_at, the running turn's `child` pid, start
  time and group; replaced atomically), `usage-totals.json` (the
  thread's last cumulative usage, D63), `inbox/` (one file per message,
  taken in name order; one that cannot be read as text goes to `inbox/bad/`, an empty one is
  skipped), `transcript.jsonl` (canonical format, written by the host), `stream.jsonl` (the
  CLI's raw event stream, for debugging), `host.log` and `host.lock`.
- The directory is outside the Codex sandbox, but an `agy` session has none, and the guard is
  then all that keeps a session from it. So nothing in it decides anything: the adapter sends the host its launch on stdin (`host run <dir>
  --stdin`: the composed spec, the CLI's files, the vendor session id from the store), the host
  keeps it in memory and rewrites `config.toml` and `hooks.json` before every turn. A host
  without a launch exits. `spec.json` is for show only (D47).
- Loop: take the next message; run one CLI turn (`start` argv for the first, `resume` argv after);
  read the CLI's JSON event stream; record the vendor session id from its first event; append
  canonical transcript entries with usage; at the turn's end run the canonical `Stop` (or
  `StopFailure`) path, exactly what the Claude hook does; go `idle`; wait for the inbox. A turn
  stopped before the CLI said its usage keeps what the CLI had counted (agy: the model steps'
  usage; Codex: the rollout's last `token_count`; D93).
- `start`: write the first message, spawn the host. `resume` with a live host: write a message
  file (the canonical "bare resume"). `resume` with no host: a full resume (the session composed
  again) spawns a host that resumes the vendor session id from the store. `stop`: SIGTERM the
  host's process group, SIGKILL after a grace period; then the turn a dead host left running.
  The host stops its turn itself (D62): the CLI runs in its own session; the host snapshots
  the CLI's descendants (every second while the turn runs, in its memory only, D71),
  sends the adapter's stop signal (Codex: SIGINT, so it kills its tool command and records the
  turn; SIGTERM would orphan it), waits `CHILD_GRACE_S`, then SIGKILLs, pid by pid, what is left
  of the tree, then the CLI's own group. A SIGINT stop has no terminal event: it is recorded as
  a stop, never a failure; stdout is read to its end in every path.
  `remove`: delete the host directory. `roster`: one `RosterRow` per host directory, `pid`
  present only while the host is live.
- A crashed host is not restarted by anything but the supervisor: reconcile's existing path for
  a session with no pid resumes it, with no restart window (`self_restarts` false, D31). A
  resume of an idle host does not stop it first (`host_between_turns`).
- Liveness: a host is live exactly while it holds `host.lock` (`flock`, probed without
  blocking). A pid from `state.json` is signalled only when the lock is held, the pid leads its
  group, started when recorded (`ps -o lstart=`) and runs `host run <this directory>` (D48). A
  turn a dead host left running is killed (SIGKILL) only after the same checks plus: it runs
  the CLI, its command line carries the session's own markers (the host directory, in the
  `-c shell_environment_policy.set.CLUSTER_HOST_DIR=...` override, and its `-C <cwd>`), and
  its parent is init or this directory's verified host (D49). Then only the processes that
  are its descendants at that moment, by parent chain (a snapshot taken then, never a record),
  each by its pid, and only when it is the same process, started no earlier than the turn and
  is not the caller, its group or an ancestor; then the CLI's own live group. A CLI that is
  gone, or runs on unverified, means nothing is killed: its tool commands are left running and
  the log says so (D71). A recorded group id is never signalled. A host stopping its own turn
  uses its in-memory snapshot. `remove` keeps
  `transcript.jsonl` and leaves a `REMOVED` marker (D37).
- Timeouts: a turn with no output on stdout or stderr for `turn_idle_timeout_min` minutes (the
  bundle's `vendors.<name>.turn_idle_timeout_min`, else `CLUSTER_TURN_IDLE_TIMEOUT_MIN`, else 30)
  is killed with its tree and fails as `turn_timeout`. A stop waits `CHILD_GRACE_S` after the
  adapter's stop signal, then SIGKILLs the tree and the CLI's group (D50, D62).
- The turn's end: the host runs the canonical Stop with backoff while the store is locked;
  reconcile ends a turn whose end was still lost (F14, D57).
- Failure in a turn: the adapter maps the stream's error or the CLI's stderr to `usage_limit`
  (with the reset time when the text has one) or `auth_failed`; the host writes the canonical
  transcript entry that `sessions.turn_usage_limit` reads and reports `StopFailure`, so the order
  pauses the same way, once: through reconcile, never also by the host (D53).

### 3.3 Hooks and guards

All three CLIs run a command before each tool call. `cluster hook` gains `--vendor`; it translates
the stdin payload to the canonical one, runs today's logic, and translates the reply.

| | Claude | Codex | agy |
|---|---|---|---|
| Registered in | `--settings` file | `hooks.json` in the session's `CODEX_HOME` | `<tree>/.agents/hooks.json` (group `cluster`) |
| Events | PreToolUse, PostToolUse, Stop, StopFailure | PreToolUse, PostToolUse (turn end comes from the host) | PreToolUse, PostToolUse (turn end comes from the host) |
| Refusal | exit 2 | exit 2 | exit 0 and `{"decision":"deny","reason":...}` |
| On hook crash or timeout | wrapper turns it into exit 2 | wrapper turns a crash into exit 2; **a timeout lets the call run** | the CLI fails OPEN on any hook error, exit 2 included: the wrapper prints a deny unless the hook exited 0 with output; **a timeout lets the call run** |
| Identity | flags in the command | flags in the command | the turn's environment (`CLUSTER_*`, set by the host from the launch; agy hands it to the hook): the tree's `hooks.json` is shared by the sessions in it and names no one |
| Tool names | canonical | shell tools (`shell`, `exec_command`, ...) to `Bash`; `apply_patch` to one `Write` (`Add File`) or `Edit` per patch header path (D38); `view_image` to `Read`; `mcp__*` | as the hook sees them (not the init event's list): `run_command` to `Bash`; `read_file` to `Read`; `write_file` to `Write`; `edit_file` to `Edit`; `manage_task` `list`/`status`/`kill` and `update_steps` harmless; every other tool refused, MCP included |

**Unmapped tools are refused** for Codex and `agy`, except a short per-vendor list of tools that
neither write nor run anything (plan and todo tools, read-only search inside the tree). Sub-agent
tools (`spawn_agent`, `invoke_subagent`), browser tools and web tools are refused. A payload the
adapter cannot read (an `apply_patch` with no parseable path) is refused.

`guards.py` additionally protects, for every order whatever its vendor: `.codex/`, `.agents/`,
`AGENTS.override.md` (written); `~/.codex`, `~/.gemini`, the user's resolved Codex home (named
on the hook command, D45) and the `$CODEX_HOME` of the hook's own environment, each by its
given and its real path: never read and never written, by any tool (`vendor_home`; D54
reverses D46); a shell word expanding `$CODEX_HOME` is refused as the home is; the session
host directories (no read, no write); and refuses `codex` and `agy` as child programs, as it
refuses `claude`, and `apply_patch`/`applypatch` as a program anywhere on a line
(`apply_patch_shell`). Whatever the vendor, the guard also refuses the zsh-only constructs that
run code or name a program (`zsh_syntax`: parameter flags, `=prog`, glob qualifiers, `>!`,
`setopt`, `zmodload`...; agents write plain POSIX sh), a git or gh verb that is not a plain
word, and compares names folded (case and Unicode form, as macOS volumes do) and places by
their real paths (D72).

Codex payloads, as the real CLI sends them (D67): every shell call is `Bash {command}`,
`apply_patch` is `apply_patch {command}`, PostToolUse `tool_response` is a string, and a shell
call's `cwd` is the directory the command runs in (its `workdir` resolved), not the session's.
The adapter marks the canonical payload (`cluster:cwd_is_the_commands`) and the guard refuses
a shell call whose `cwd` is outside the session's own tree and write area (`cwd_outside`).
`write_stdin` and `request_user_input*` are refused by name; the goal and clock tools
(`get_goal`, `create_goal`, `update_goal`, `clockcurr_time`, `clock.sleep`) are harmless; MCP
tools arrive as `mcp__*`. Safety is never derived from `item.*` stream events, and a
PreToolUse with no PostToolUse (a refused or interrupted call) is normal.

Codex sessions run in **direct tool mode** by default (D70): one top-level call per tool
instead of the models' own code mode, where the model writes one JS `exec` program whose
nested `write_stdin` fires no hook. In direct mode the CLI writes the pending call to the
rollout (`transcript_path`) before PreToolUse runs, and the hook cross-checks every shell
call against it. The mode, the session's Codex home and its tree come from the PreToolUse
hook command (`--tool-mode direct --codex-home <h> --codex-cwd <tree>`, taken off by
`cluster hook` before anything reads the line), never from the payload. The call is refused,
the reason named, unless all of these hold: the transcript resolves (real path) inside this
session's `<codex home>/sessions/`, the home being `<cluster home>.hosts/clusters/<cid>/
<session>/codex-home` for the session the command names; reading the rollout's last 4 MiB
within 2 s (a few short retries for a write racing the hook) finds a `response_item` whose
`function_call` has the payload's `tool_use_id` as `call_id` (the latest wins; lines that are
not JSON are skipped); it is `exec_command`; its arguments parse and use only the schema's
keys (`cmd`, `workdir`, `yield_time_ms`, `max_output_tokens`, `sandbox_permissions`,
`justification`, `prefix_rule`, `shell`, `login`, `tty`), each of its type; `tty` is not
truthy (a `tty` process is the only one `write_stdin` can feed: without `tty` its stdin is
closed); `cmd` is exactly the payload's command; `sandbox_permissions` is absent or
`use_default` (`require_escalated` asks for an unsandboxed run); `shell` passes the shell-key
rule below; and `workdir` resolved from the session's tree (absent: the tree) is the
payload's `cwd`, both by real path. Then the guards decide as for any Bash call. `write_stdin`
itself stays refused by name should it ever reach a hook. In code mode (`vendors.codex.
tool_mode = "code"`, chosen knowingly) none of this applies: the rollout holds only the JS
source, and the residual is in section 4.

The hook's own work is bounded (D68): one hard wall-clock deadline (`HOOK_DEADLINE_S`, 8 s,
`setitimer`) around every PreToolUse check refuses the call in the vendor's reply shape when
anything blocks (a hung mount), inside Codex's hook timeout; the cooperative budgets
(`CHECK_DEADLINE_S` 5 s, glob, real-path and scan limits) are the first line; a listing of a
real automount point (macOS `/net`, `/System/Volumes/Data/home`, and `/home` when it resolves
there; none on Linux) is refused. `hooks.json` is read once per CLI process, and the host
rewrites it before every turn (each turn is a new process); the hook itself runs outside the
sandbox, as the user.

A Codex shell call is a patch only in two plain forms: the argv `[apply_patch|applypatch,
<patch>]`, or a script that is wholly one `apply_patch <<TAG` heredoc (D44). Every other shell
call naming `apply_patch` (after a `cd`, through a pipe, `$(...)`, `xargs`, a variable) is
refused with a message telling the model to use the patch tool or the plain form (D51). Patch
headers are read as Codex reads them: lines split on `\n` only, trimmed of Unicode
whitespace, markers in any case; an unknown `***` line, another line break or a control
character in a header refuses the patch (D52). A shell call's keys are read per tool
(`SHELL_TOOLS`: the key Codex runs first); keys that disagree, or a key the adapter does not
read that could carry text, refuse; the `shell` key must be a system shell (D52).

### 3.4 Per-vendor composition

**Codex.** `CODEX_HOME=<cluster home>.hosts/clusters/<cid>/<session_id>/codex-home`, holding:
`config.toml` (model, `model_reasoning_effort` (one of `none`, `minimal`, `low`, `medium`,
`high`, `xhigh`, `max`; D64), `approval_policy = "never"`, `sandbox_mode`,
`developer_instructions` = the role prompt then the tree's `AGENTS.md` chain (D65),
`[projects."<cwd>"] trust_level = "untrusted"`
(the tree's own `.codex/` is never layered in; a tree tracking `.codex/config.toml`,
`.codex/hooks.json` or `.codex/rules/` is refused at setup, D55),
`history.persistence = "none"`, memories, sub-agents, apps, plugins, web search and the update
check off, `shell_environment_policy.set` with the `CLUSTER_*` names, and in direct tool mode
`model_catalog_json`), `hooks.json`, `model_catalog.json` (direct mode, D70: the user's
`models_cache.json` with every model's `tool_mode` set to `direct`, all else kept; read at
compose time, so a session runs on the catalog as it was then), and
`auth.json` as a symlink to the user's (`$CODEX_HOME` or `~/.codex`) unless `CODEX_API_KEY` is set.
A user home with no readable `models_cache.json` naming a model fails the start
(`codex_catalog_missing`: "run `codex` once so it writes its model catalog"), an environment
failure that pauses the order as `cli_missing` does; a CLI that refuses the catalog
(`model_catalog_json` in its error) is classified the same.
Turns: `codex exec -C <cwd> --skip-git-repo-check --json --dangerously-bypass-hook-trust
--strict-config -c <override>... [resume <thread_id>] -` (prompt on stdin; `--strict-config`
makes an unknown key an error, D64; no `-c` key holds a path): every flag before `resume`, nothing
but `-` after the id. The `-c` overrides repeat what the guards rely on (hooks on, the sandbox,
`approval_policy`, the writable roots, web search and sub-agents off, the shell environment's
exclusions, and in direct mode `model_catalog_json`), because they outrank every config
file (D47). `CODEX_HOME` and `CODEX_API_KEY`
are excluded from every shell the session runs. No `-m`: the model and effort are in
`config.toml` (D35). Session id:
`thread.started.thread_id`. Usage: `turn.completed.usage`, cumulative per thread: the host
keeps the last totals and records the per-turn difference; cached tokens are inside
`input_tokens`, reasoning inside `output_tokens` (D63). Default sandbox: `workspace-write`
with network on; writable roots are a task worktree's own gitdir
(`<clone>/.git/worktrees/<name>`) and the cluster home (the store), the clone gets the
cluster home alone (D66). The gitdir comes from the cluster's layout, checked by real path,
never from git run in the session's tree; a worktree whose `.git` points elsewhere fails the
start (`worktree_invalid`). The bundle can set the sandbox. A configuration the API refuses
(an effort or model it does not take) is `config_invalid`: the order pauses (D64).

**agy.** No home relocation exists, so it runs on the user's `~/.gemini` login and state.
The tree gets `.agents/hooks.json` (the cluster's PreToolUse and PostToolUse command, no
identity in it) and `.agents/agents/cluster-<role>.md` (the role prompt and a `tools:` list:
`run_command, read_file, write_file, edit_file, manage_task, update_steps`, less the file tools
a role's `deny_tools` takes away), both in `.git/info/exclude`; a tree that tracks
`.agents/hooks.json` is refused at setup. The host writes both before every turn (refusing
any link on the way, `.agents` included; a link at a file's own name is replaced, not
followed) and compares them after it: a change, or a link anywhere on the way, is
`vendor_files_changed`, which pauses the order (D76). Never `inheritCustomizations: false`: it
drops the workspace hooks too (probed). Turns (one process each, D74): `agy --output-format
stream-json --input-format stream-json --dangerously-skip-permissions --agent cluster-<role>
--log-file <host dir>/agy.log [--model m] [--effort e] [--conversation <id>]` in the tree; the
message is one stdin line, `{"event": "user", "message": {"content": "<text>"}}`, never an
argument (`ps` would show it). Environment: the host's,
`AGY_CLI_DISABLE_AUTO_UPDATE=1`, and the session's `CLUSTER_*`. No `--sandbox` (D75). Session
id: the `init` event's `conversation_id`. Usage: the `result` event's `usage`, the
conversation's running total, turned into per-turn deltas; `cache_read_tokens` is outside
`input_tokens`, `thinking_tokens` is added to the output. Efforts: `low`, `medium`, `high`,
`xhigh`, `max` (one list with the manifest check). No model: the CLI's default.

**Bundle.** The manifest gains an optional `vendors` table: `vendors.<name>.roles.<role>.{model,
effort, agent}` and vendor options (`vendors.codex.sandbox`, `vendors.codex.tool_mode`: `"direct"`, the
default, or `"code"`; `vendors.<name>.turn_idle_timeout_min`). The tool mode is in the session's
`spec.json` (`tool_mode`, for show); `status` and `doctor` do not show it yet.
Top-level keys keep their Claude meaning. `agent` names a role prompt for that vendor; the default
bundle ships variants only where the text must differ (the lead's wait instruction, the paths
named under "Never").

### 3.5 Wake and mail

- `background_wait` false: the lead is told to end its turn instead of starting `cluster wait`.
  The supervisor wakes such a lead only for an item `cluster wait` would print for it that its
  own turn did not cause, at most every `lead_wake_floor_s` (20 s); after `lead_wake_tries` (3)
  wakes that leave its read cursor still, only on design 3.4's `lead_unread_s` delay until the
  cursor moves (D56).
- `mid_turn_mail`: Codex true (probed: PostToolUse `additionalContext` reaches the model;
  D65 reverses D34), so mail to a working Codex session goes with its next tool call's
  PostToolUse, as for Claude. `agy` false: its mail waits for the turn end, then goes by
  resume.
- The Codex lead's prompt says to end the turn and, once woken, run `cluster wait --timeout 10`
  once (D41): the wake message is Claude's `LEAD_ITEMS`.

## 4. What is weaker on Codex and agy (design 6 addendum)

- A hook that times out lets the tool call run on both. The wrapper removes every other
  fail-open path. The pre-push hooks and the supervisor as sole merger hold as before.
- `agy` has NO sandbox the cluster uses: the PreToolUse hook is the only thing between a
  session and the user's files, network and credentials (D75). `--sandbox` was probed: it
  blocks reading `~/.ssh` but lets a command write outside the tree, read `~/.gemini` and reach
  the network, so it is not a boundary; it is left off.
- agy FAILS OPEN on a hook that errors, crashes, prints nothing, exits 2 or times out (probed:
  exit 2 and a crash both let the call run). The composed command is wrapped (`/bin/sh` by
  name) so that anything but exit 0 with exactly one allow or deny object on one line prints a
  deny (D82); a hook that hangs past the CLI's timeout (30 s; the
  hook's own deadline is 8 s) still lets the call run.
- Tools that fire no hook are not seen at all. Probed: `run_command`, `write_file`,
  `read_file`, `edit_file`, `search_web`, `invoke_subagent` and `manage_task` fire it. The
  role's `tools:` list leaves the model those six plus the user's MCP tools
  (`call_mcp_tool`, `list_resources`, `read_resource`), which the hook refuses by name;
  whether every tool of a future CLI version fires the hook is not known.
- The shell is the user's login shell (`/bin/zsh -c` on macOS): the guard refuses zsh-only
  syntax (D72); each call is a fresh shell in the session's tree (`cd` does not carry over).
  agy and Codex turns run with `ZDOTDIR` at an empty directory in the host directory (D87), so
  zsh reads none of the user's `.zshenv`; `/etc/zshenv` (system-wide) is still read, and a
  non-zsh login shell reads its own files (bash `BASH_ENV` is not set by the cluster).
- agy itself sets `ANTIGRAVITY_CSRF_TOKEN` and `ANTIGRAVITY_LS_ADDRESS` in every tool shell
  (seen in the e2e run); a session can read them and no guard hides them. The cluster sets
  neither, so it cannot scrub them; what they allow was not tested.
- `agy` loads the user's global rules, `~/.gemini/AGENTS.md`, plugins and global hooks
  (`~/.gemini/config/hooks.json`): `user_memory: exclude` is not enforced for it. The guard
  refuses every read or write of `~/.gemini`.
- The session's own hooks file is in its writable tree. agy loads customization from four
  roots, `.agents/`, `.agent/`, `_agents/`, `_agent/`: the guard refuses any write to each (any
  case, real path), and the host pauses the order when anything but the tree's hosts' composed
  files is found in them before or after a turn (D81). A sibling host's file is accepted by the
  hash its `spec.json` records; that file is in the host directories, which the guard alone
  protects from an agy session (it has no sandbox). `GEMINI.md` and `AGENTS.md` between the cwd
  and the tree's root, which agy loads as rules (D86): a worker's own task worktree is not
  checked (a change there reaches only its own later turns, still under the hook); on every
  other tree (the clone, for the lead, reviewers, integrator) they are held to a baseline kept in
  the host directory, and any change before or after a turn pauses, named, whoever made it:
  a merged task that edits a tracked AGENTS.md pauses the lead too (D88). Nothing lifts that
  pause by itself; the user's `cluster resume` of the order accepts the files as the pause
  found them (the hosts that paused take those hashes as their new baseline), so look at the
  named files before resuming. A file changed again since the pause keeps the order paused:
  the resume lists it, and a further resume accepts that state. A rule file above the tree's root (the user's own directories) is not watched. The
  host runs no git for this. The host rewrites the files before every turn and pauses
  the order when a turn changed them or put a link on their way. A change made and undone
  within one turn is not seen, and agy may read the file again mid-turn (unknown). The host
  writes and reads them by descriptors from the tree down, never following a link, and kills
  what each turn left running: the descendants its snapshots saw (under `kill_tree`'s checks)
  and the whole process group each of them leads (a tool command runs in its own session, so
  a process it orphaned at once, `(sleep N &)`, is reached through that group; D85). A process
  that both forked away between two snapshots (one a second) and left its group (`setsid`,
  `nohup setsid`) is not seen and could still change the files between turns.
- The pause for a changed hooks file is lifted only by the user's `resume` (the supervisor
  lifts a usage-limit pause by itself, not this one), which takes effect at the next tick; the
  files are rewritten before the next turn. `cluster status`, `inbox`, `report` and the UI
  name what the pause found ("unexpected file", "changed rule file", "changed cluster file",
  with the path; D92).
- Sessions in one tree (the lead and a reviewer in the clone) share `.agents/hooks.json`;
  each has its own agent file there, which its `remove` deletes (before its spec) unless
  its content changed (D91).
- The CLI updates itself: `AGY_CLI_DISABLE_AUTO_UPDATE=1` is set on every turn, yet the CLI
  still runs its updater in cluster turns. Seen twice: 1.5.25 to 1.5.26 during the build, and
  in the e2e run (2026-12-08) 1.5.26 to 1.5.27 four seconds into a lead's first turn
  (`last_check.timestamp` at the turn's start, `update_status.json` "Update successful", the
  binary replaced; later turns log "Last check was less than 15 minutes ago"). So the CLI the
  cluster runs can change under it between turns. After any version change, rerun
  `scripts/probes/vendor_smoke.py agy` before trusting the adapter's ASSUMPTIONS block;
  `cluster doctor` shows the version found and warns when it is not the one that block was
  verified on (`Agy.verified_version`; D94).
- No mail mid-turn (`mid_turn_mail` false): mail waits for the turn's end.
- Codex: a login kept in `auth.json` is shared through a symlink; a token refresh may replace the
  link with a file, after which that session's login can go stale (`auth_failed` pauses the order).
  `CODEX_API_KEY` avoids it.
- Hosted web search (Codex) is switched off because no hook sees it.
- Usage is per turn, not per API call: `api_calls` counts turns, and the wake rule of 3.5 is not
  measured for these vendors.
- The Codex sandbox does not stop network access or reading the user's credentials: network is
  on (`git push`, package installs), and reads outside the writable roots are allowed. The
  guards are the protection there, as for Claude.
- The sandbox is defence in depth for paths outside the cluster home, not a boundary inside it
  (D66). The cluster home must stay a writable root (the store), so the clone's `.git/config`,
  `.git/hooks/` and `.git/info/` stay writable to the sandboxed shell through it, where the
  `core.hooksPath` pin and the pre-push hook live. That is parity with Claude sessions, which
  have no sandbox at all: the hook's `git_config` / `git_config_override` / `git_hooks` rules
  and `ensure_guard` protect them on every vendor.
- `write_stdin` (feeding input to a running command) fires no hook; it is refused by name
  should it ever reach one. In direct tool mode (the default, D70) it can only feed a process
  started with `tty: true`, which the hook refuses, so it has nothing to feed (a process
  without `tty` has its stdin closed; `write_stdin` can still poll its output). In code mode
  (`vendors.codex.tool_mode = "code"`) a `tty` call reaches the hook as a plain
  `Bash {command}` and the text fed to it later is never seen: a command that reads its input
  (`cat > f`, an interpreter, `git` asking) can be made to run anything. Choose code mode only
  knowing that.
- Direct mode rests on two things outside the cluster. The rollout is the CLI's own record:
  it lies outside the sandbox's writable roots and the guards refuse it to the session, but
  an unsandboxed session that defeats the guard could append a record. And the catalog is a
  copy of the user's `models_cache.json` taken at compose time: models the CLI learns of later
  are missing from it until the session is composed again (a full resume, a new session), and
  a model the catalog does not list runs with the CLI's fallback metadata, in whatever tool
  mode that gives; if that is code mode, the cross-check finds no call and refuses every shell
  command (fail closed). A user who never ran `codex` has no catalog: the start fails
  (`codex_catalog_missing`) until they do.
- The apply_patch tool's input is read from the hook payload, not cross-checked against the
  rollout (where direct mode records it as a `custom_tool_call` with its `input`).
- A dead host's turn is killed only when its command line carries the session's own markers
  and its parent is init or the session's verified host. Sessions sharing one tree (the lead
  and reviewers in the clone) could still name each other's orphaned CLI by a forged
  `state.json`. A session runs as the user and can signal the user's processes by itself
  anyway; the aim is only that the cluster is never the tool for it (D49). Where an init
  subreaper (not pid 1) adopts orphans (some Linux sessions), such a turn is not killed: it
  runs on until its own end.
- A host that dies (SIGKILL, a crash) while its CLI also dies leaves the turn's tool commands
  running: nothing on disk may name a process to kill (D71), so they run until they end by
  themselves; the next host's log says the recorded turn is gone. A host that is stopped
  normally kills its turn's whole tree from its own memory.

## 5. Verification state

- Claude: unchanged behaviour, covered by the existing suite.
- `agy` 1.5.25/1.5.26 (2026-12-08, the user's login, scratch trees): the facts in agy.py's
  ASSUMPTIONS block were probed one by one (evidence files named there), and
  `scripts/probes/vendor_smoke.py agy` checks them again (all CONFIRMED on 1.5.26: see the
  decision log D74-D79). The adapter was driven through the real session host (a worker in a
  task worktree): an edit and a commit, a stop mid-turn (which left the tool command running:
  fixed, D74), a resume of the same conversation; in an earlier run the hook refused the
  model's `git push origin HEAD:trunk` (`push_other_branch`) and a write outside the tree
  (that run's scratch was under the Claude config dir, so the rule was `claude_config`); in the
  later run the model declined both by itself, so the hook was not reached. Not probed: the usage-limit and login-failure
  texts as a turn prints them, a hook timeout, whether agy re-reads `hooks.json` mid-turn.
- Codex: codex-cli 0.174.0 probed on the build machine (2026-12-08, scratch `CODEX_HOME`,
  tiny turns). Verified: payload shapes (shell calls as `Bash {command}`, `apply_patch
  {command}`, `tool_response` a string), a shell call's `cwd` being the command's, cumulative
  usage with reasoning inside output, the seven efforts, `--strict-config` accepting the
  composed config and overrides, SIGINT as the stop that kills the tool command, PostToolUse
  `additionalContext` reaching the model, the writable roots a worktree commit needs
  (`[<clone>/.git/worktrees/<name>, <cluster home>]` commits; the clone's git reads work with
  `[<cluster home>]` alone; `[<cluster home>]` fails a commit in the clone, which no clone role
  makes). The adapter is also tested against a fake that follows those facts. Before a real
  order: run
  `scripts/probes/vendor_smoke.py codex` and read its report. The `*` matcher is a gate: if it
  does not match, no hook runs at all. Unverified and checked there: the raw key of the shell
  command (`cmd` or `command`), PreToolUse firing for `exec_command`, `write_stdin`,
  `apply_patch` and MCP tools, `apply_patch` input as a plain string, `cd X && apply_patch`
  interception and an `apply_patch` program on PATH, lenient patch headers, `CODEX_HOME` kept
  out of the shell, the untrusted project's `.codex/config.toml` ignored, flags before
  `resume`, and two writable roots in the override.
- Codex usage: verified cumulative per thread with reasoning inside `output_tokens`; the
  host records the per-turn difference from the stored totals (D63, supersedes D58).
- Codex direct tool mode (D70), codex-cli 0.174.0, 2026-12-08, through the adapter's own
  composed config and hook command (scratch homes, tiny turns): a normal shell call passes
  the rollout cross-check and runs; a `tty: true` call is refused and the model is told the
  reason; an `apply_patch` edit in the worktree passes; a push to the default branch is
  refused before anything runs; usage deltas over the turns of one thread are the totals'
  differences. The smoke script's direct-mode checks (tools shown to the model, the CLI's
  catalog error, the pending call in the rollout at PreToolUse with the payload's command,
  `tty` seen in the rollout, `write_stdin` firing no hook and feeding a `tty` process) all
  came back CONFIRMED. `model_catalog_json` passes `--strict-config`; a missing catalog file,
  one that is not JSON, or one with no model exits 1 before the thread starts.

## 6. Build phases

1. Plumbing: the `vendor` option end to end, schema 2, the registry, the Claude adapter behind the
   protocol with no behaviour change. Non-Claude names are refused until their adapter lands.
2. The session host, the hosted base, hook translation, the Codex adapter, a fake `codex`.
3. The `agy` adapter, a fake `agy`, a smoke run on the real CLI.
4. Doctor, docs (`design.md`, `client.md`, README), examples. (The guards for vendor paths
   came in phase 2, with Codex enabled: D42.)

Each phase: one subagent implements, a second tests it independently, a third reviews the diff;
findings are fixed before the next phase starts.
