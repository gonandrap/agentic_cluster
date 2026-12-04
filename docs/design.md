# The cluster: v0 specification

Status: approved for v0 build, 2026-12-04; the build's source of truth. **Fact** marks carry a
source (Claude Code CLI 2.1.337, `gh` 2.86, `docs/probes/2026-12-04-v0-probes.md`, or Jarvis OS
code read as reference). The rest is design. Jarvis OS is neither imported nor changed.

## 1. What it is

`cluster` is a standalone Python CLI. A client pushes an **order** (title and brief, one project);
the cluster creates a **cluster** for it: own clone, own integration branch `cluster/<cluster_id>`
cut from `main`, own **lead** session, and as many **worker** sessions as the lead asks for (Claude
Code background sessions, one per task). Workers open PRs into the cluster branch; the supervisor
merges them through a queue. When the lead declares the order complete, the supervisor opens one PR
to `main`. **The user clicks merge.** Nothing in the cluster merges or pushes to `main`.

No cap on agents per cluster, no host-wide session ceiling, no budget: usage is reported only. The
cap on parallel clusters (3 per project) is the **client's**; the cluster exposes what it needs.

```mermaid
flowchart TB
    U(["User"]) --> CL["Thin client: cap 3, FIFO hold"]
    CL -- "verbs" --> SUP
    SUP["Supervisor + cluster.db"] -- "events" --> CL
    subgraph K["Cluster (one per order)"]
      L["lead"]
      W1["worker"]
      W2["worker"]
      R["reviewer"]
      B[["cluster/id"]]
    end
    SUP -- "spawn / stop / resume" --> L & W1 & W2 & R
    W1 & W2 -- "ask" --> L
    L -- "ask (after 5 min: up)" --> CL
    W1 & W2 -- "PR" --> B
    SUP -- "merge queue" --> B
    B -- "PR to main" --> U
    UI["cluster ui"] -. "status" .-> SUP
```

## 2. The contract, version 1

**Transport.** CLI verbs, each with `--json`. State: `$CLUSTER_HOME/cluster.db` (SQLite, WAL;
default `~/.cluster`). Commands are idempotent rows (keyed by `order_id` or command id). Events are
append-only with increasing `id`; consumers read `events --after <id>` and own their cursor
(at-least-once). Every payload carries `"contract": 1`.

### 2.1 Client verbs

| Verb | Arguments | Effect |
|---|---|---|
| `push` | `--project --repo <owner/name> --title --brief <text or @file>` `[--order-id] [--kind work\|review] [--pr <n>] [--depends-on <order_id,...>] [--model] [--effort] [--ci-check <name>]... [--test-cmd <cmd>] [--bundle <name@version>] [--hold]` | `held` with `--hold`, else `starting`. Rejected without `--ci-check` or `--test-cmd`, on a dependency cycle, or `review` without `--pr`. |
| `release` | `<order_id>` | `held` to `starting`. |
| `answer` | `<question_id> <text>` | Answers a question the client owns. |
| `send` | `<order_id> <text>` | A message to the order's lead. |
| `feedback` | `<order_id> --kind review\|merged\|closed --text` | `review`: PR-to-`main` comments, to the lead. `merged`/`closed`: as if detected. |
| `cancel` / `pause` / `resume` | `<order_id>` | See the state machine. |
| `sync` | `<order_id> \| --project <p>` | Merge current `main` into the cluster branch now. |
| `status` | `[--project p] [--order id]` | What the UI shows, plus per project `live_count` and `held` (FIFO), and `as_of`. |
| `events` | `--after <id> [--limit n]` | Events in id order. |
| `inbox` | | Client-owned open questions, `ready_for_main` orders, `failed` orders. |

### 2.2 Lead verbs (from the lead session's Bash; identity from `CLUSTER_SESSION`)

| Verb | Effect |
|---|---|
| `cluster task new --title --brief [--depends-on t-...]` | Creates a task; its worker spawns once declared dependencies are `integrated`. |
| `cluster task send <task_id> <text>` | Message to its worker. |
| `cluster task cancel <task_id>` | Stops its worker; task `cancelled`. |
| `cluster edge drop <edge_id> --reason` | Lead override of an observed edge. |
| `cluster ask <text>` | Question to the lead's parent (the client). |
| `cluster claim <question_id>` / `cluster answer <question_id> <text>` / `cluster escalate <question_id>` | Questions from its workers. |
| `cluster wait` | Blocks until events for this lead exist, prints them, exits (run in background). |
| `cluster complete --summary <text>` | To `finishing`; refused while a task is not terminal. |
| `cluster learning <text>` | Emits a `learning` event. |

### 2.3 Worker verbs

`cluster ask <text>` (then end the turn; the answer is the next message), `cluster delivered --pr
<n>`, `cluster learning <text>`. Reviewer: `cluster review <pr> --pass|--fail --notes <text>`. Every
verb checks the caller's role.

### 2.4 Events

Envelope on every event: `id, ts, contract, type, project, order_id, cluster_id`.

| Type | Fields |
|---|---|
| `accepted` | `state` (`held` or `starting`) |
| `rejected` | `reason` (`no_ci`, `cycle`, `bad_args`, `bad_bundle`) |
| `cluster_state` | `from, to, reason` |
| `task_state` | `task_id, from, to, reason, pr` |
| `session` | `session_id, role, task_id, parent_session_id, state, transcript_path, model, api_calls, context_tokens, start_context, usage {input, output, cache_read, cache_write}` (per turn) |
| `question` | `question_id, asker_session_id, owner, level, text, deadline` |
| `claimed` | `question_id, owner, lease_until` |
| `escalated` | `question_id, from_owner, to_owner, level, cause` (`timeout`, `explicit`, `depth_cap`) |
| `answered` | `question_id, by` |
| `answer_refused` | `question_id, by, current_owner` |
| `edge` | `edge_id, kind` (`declared`, `observed`), `from, to, paths` |
| `edge_dropped` | `edge_id, reason` (`target_dead`, `lead_override`) |
| `pr_opened` | `task_id, pr, base, head_sha` |
| `integrated` | `task_id, pr, merge_sha` |
| `needs_repair` | `task_id, pr, cause` (`sync_conflict`, `ci_red`, `review_fail`, `main_conflict`), `repairer_session_id` |
| `synced` | `main_sha, cluster_sha` |
| `ready_for_main` | `pr, url, head_sha` |
| `merged` | `pr, merge_sha` |
| `guard_refused` | `session_id, tool, rule` (no command text) |
| `learning` | `session_id, text` |
| `stalled` | `session_id, idle_minutes` |

`owner` is a session id or `client`.

### 2.5 State machines

**Cluster** (one per order; the order's state is the cluster's):

| State | Meaning | Next |
|---|---|---|
| `held` | Recorded; nothing created | `starting` (release), `cancelled` |
| `starting` | Clone, branch, trust, lead spawn | `running`, `failed` |
| `running` | Lead and workers working | `paused`, `finishing` (complete), `cancelled`, `failed` |
| `paused` | All sessions stopped, timers frozen | `running` (resume), `cancelled` |
| `finishing` | Predecessors merged, `main` synced in, CI, PR to `main` | `ready_for_main`, `running` (conflict or red: lead repairs), `cancelled`, `failed` |
| `ready_for_main` | PR to `main` open and green; sessions stopped | `merged`, `finishing` (`main` moved: re-sync), `running` (review feedback), `cancelled` |
| `merged`, `cancelled`, `failed` | Terminal | |

**Live**, for the client's cap: `starting`, `running`, `paused`, `finishing`. Not `ready_for_main`:
it runs nothing and waits on the user's click. Sent back, it re-enters live even over the cap; the
cap governs starts only.

**Task:**

| State | Next |
|---|---|
| `pending` (declared dependencies not integrated) | `running`, `cancelled` |
| `running` (worker active) | `asking`, `in_queue` (delivered), `failed`, `cancelled` |
| `asking` (worker parked on a question) | `running` (answer delivered) |
| `in_queue` (PR in the merge queue) | `repair`, `integrated`, `cancelled` |
| `repair` (worker or integrator fixing) | `in_queue`, `failed` |
| `integrated`, `failed`, `cancelled` | Terminal |

**Question:** `open` (owner set, deadline now+5 min) to `claimed` (lease until claim+5 min) or
`answered`; `open` or `claimed` past its deadline becomes `open` at the owner's parent (`escalated`);
`withdrawn` if the asker's task ends. Owned by `client`: no deadline.

**Session:** `spawning`, `working`, `idle`, `parked` (stopped awaiting answer or dependency),
`ended`, `lost` (could not be resumed).

## 3. Internals

### 3.1 Files and store

```
$CLUSTER_HOME/
  cluster.db  supervisor.lock  supervisor.log  client.toml
  bundles/<name>/<version>/{manifest.json, agents/*.md, hooks/*}
  hooks/session/pre-push   hooks/supervisor/pre-push
  clusters/<cluster_id>/
    clone/                 # lead cwd; detached at origin/cluster/<id>
    wt/<task_id>/          # worker worktree on branch work/<cluster_id>/<task_id>
    wt/_verify/            # supervisor's test-command checkout
    settings/<session>.json  prompts/<session>.md
```

Ids: `k-`, `t-`, `q-`, `e-` + 8 hex (cluster, task, question, edge). Task branches
`work/<cluster_id>/<task_id>` stay outside `cluster/`, avoiding a ref-path collision.

Tables: `meta` (schema version, `as_of`), `orders` (push fields, `cluster_id`, `state`,
`held_since`), `tasks`, `sessions` (ids, role, parent, task, cwd, settings path, state, usage),
`questions`, `edges`, `prs` (number, task, base, head sha, CI and review verdicts),
`touched_paths`, `commands`, `events`.

### 3.2 Supervisor

`cluster supervisor run`: one foreground process per host (`flock` on `supervisor.lock`), under a
systemd user unit (`cluster supervisor unit` prints it). A 2-second tick runs new `commands`, question
deadlines and the merge queue; every 30 s it polls `gh pr checks --json` and **reconciles** against
`claude agents --json --all`, writing `as_of`.

**Reconcile and restart** (also at every start). Per non-terminal session: has a pid: keep. Should
be working but has none: guarded resume, "You were interrupted; continue." Refused or forked: session
`lost`, task `failed` with the reason, edges to it dropped. A live session unknown to the store is
reported, never adopted or killed.

**Fact (probe B):** a lead in `cluster wait` shows busy/working all along, so `stalled` (no turn for
30 minutes while working) exempts a lead whose latest Bash call is `cluster wait`.

### 3.3 Clone, branches, trust

At `starting`: clone to `clusters/<id>/clone`; push `origin/main` to `refs/heads/cluster/<id>`
(supervisor hooks); set the clone's `core.hooksPath` to `hooks/session`; the clone's HEAD is
detached at `origin/cluster/<id>`, refreshed after each `integrated`. It is the lead's cwd; the lead
edits nothing.

**Worktree base.** For each task the supervisor runs `git -C clone worktree add -b
work/<id>/<task_id> wt/<task_id> origin/cluster/<id>` (after `git fetch`) and spawns the worker in
it, **without `--worktree`**, which branches from `origin/<default-branch>` (Claude Code's documented
`worktree.baseRef` default, `fresh`) and would miss integrated work. Worktrees are the clone's
siblings, so its `CLAUDE.md` does not load twice.

**Trust (a named write to the user's Claude config).** **Fact (probe A):** `claude --bg` refuses an
untrusted git directory. Before each spawn `cluster.trust.trust_dirs` sets
`projects[<path>].hasTrustDialogAccepted = true` in `~/.claude.json` for the clone and worktree, by
temp file and rename (as Jarvis OS `bootstrap.trust_dirs`): the only write outside `CLUSTER_HOME`.
On a trust refusal it re-trusts and retries once.

### 3.4 Sessions

Spawn (cwd = clone or worktree):

```
claude --bg -n <cluster_id>-<role>-<task_id> --agents <bundle agents json> --agent cluster-<role>
  --setting-sources project --settings <settings/<session>.json>
  --permission-mode <manifest.permission_mode> --model <m> --effort <e>
  --autocompact <manifest.autocompact_window> --no-chrome -- <prompt or pointer to prompts/<session>.md>
```

**Resume guards** (ported from Jarvis OS `claude_cli.resume_bg_turn`):
1. Not in the roster: resume with the full flag set, same id.
2. In the roster but its saved `respawnFlags` (`~/.claude/jobs/<short>/state.json`) lack our
   `--settings <file>`: refuse; session `lost`.
3. Has a pid, or any state: `claude stop`, wait until the pid is gone.
4. Resume bare (`--bg --resume <id> -- <msg>`); if the printed short id differs, stop and `rm` the
   copy and refuse.

**Fact (probe report):** a stopped session shows `state: done`, `pid: null`, not `stopped` (the OS
guard's key). So guard 3 stops every pid-less session not confirmed stopped by us; guard 4 is the
backstop (build check, step 16).

**Mailbox.** Working sessions get messages mid-turn from PostToolUse; idle or parked ones by
guarded resume.

**Wait.** The lead runs `cluster wait` as a background Bash command. **Fact (probe B):** a finished
background command woke an unattended `--bg` session 43 s later. Fallback: a lead event unread for
10 minutes while the lead is idle goes by guarded resume.

**Usage.** At each Stop the supervisor reads transcript `usage` numbers and emits a `session` event.

### 3.4a Clean start, cheap wake

The harness gives sessions a clean context, free of user-level material, so wakes are cheap.
**Wake cost ≈ context size × API calls in the wake turn**, at the cache-read rate while the cache is
warm, the full cache-write rate when cold. **Fact (probe B):** a wake of two calls over about 61K
context cost 6 input, 122,528 cache-read, 1,614 cache-write, 184 output tokens, in a session without
a lean bundle (user plugins, MCP, skills loaded).

**Start-context target** (bundle key `start_context_target`; first-request tokens, input plus cache):
lead 18,000, worker 20,000. Unavoidable: Claude Code's system prompt and the role's tool schemas
(about 36K chars, roughly 12K tokens, per Jarvis OS `docs/os/architecture/worker-context.md`), the
agent definition, project `CLAUDE.md` and brief (about 3K). The OS's worker measured 34,707 with
OS material and user config the cluster does not load.

**Lean keys, required in every bundle** (as Jarvis OS `dispatch._write_worker_settings` and
`wiring.settings_patch`): `disableClaudeAiConnectors: true`, `disableBundledSkills: true`,
`enabledPlugins` all false, `includeGitInstructions: false`, `env.ENABLE_TOOL_SEARCH` on, and
`permissions.deny` naming by bare name every tool the role does not need (a bare-name deny drops the
schema; the lead also denies Edit, Write, NotebookEdit). Sessions start with `--no-chrome`.

**The lead's context stays flat between wakes.** `cluster wait` prints one line per event (type,
ids, summary up to 200 characters), all pending events in one wake. The lead reads records only
through short CLI output (`cluster status --order`, at most 40 lines); deliveries arrive as PR
numbers, never diffs (the reviewer reads diffs). The hook refuses a lead's access to
`~/.claude/projects` (transcripts).

### 3.5 Harness bundle

A versioned directory (`cluster harness add <dir>`); `cluster harness init --from-user` seeds a
first bundle from the user's settings, once. At run time user settings are never read.

**Required manifest keys:** `name`, `version`, `contract` (1), `permission_mode`, `models` (`lead`,
`worker`, `reviewer`), `effort`, `autocompact_window` (tokens, at least 100000), `rotation`
(`soft_pct` 50, `hard_pct` 75), `auto_continue` (bool), `env` (object; the auto-mode environment,
may be `{}`), `agents` (`lead`, `worker`, `reviewer`, `integrator`: files), `settings` (object),
`user_memory` (`exclude` or `include`), `start_context_target` (`lead`, `worker`), and the lean
keys of 3.4a.

**Refused** (the bundle is rejected): in `settings`: `disableAllHooks`, `hooks`, `apiKeyHelper`,
`autoCompactWindow`, `permissions.defaultMode`; in `env` or `settings.env`: `PATH`, `HOME`, and any
key starting `CLUSTER_`, `GH_`, `GIT_`.

**Per-session settings file**: bundle `settings`, then role overlay, then the cluster's part, which
wins: `env` (`CLUSTER_HOME`, `CLUSTER_SESSION`, `CLUSTER_ROLE`, `CLUSTER_BRANCH`, manifest `env`),
`disableAllHooks: false`, `autoCompactWindow` and `permissions.defaultMode` from the manifest,
auto-continue, `claudeMdExcludes`, the hooks (3.6). Agents are named `cluster-<role>`, so they
cannot clash with the project's `.claude/agents`.

**Setting sources.** `--setting-sources project`; `local` is excluded because a session can write
`.claude/settings.local.json`. **Fact (probe A, `project,local`):** user plugins drop (0 plugin hooks
instead of 1); the `--settings` hook runs; auth works; permission mode stayed `auto` from an unfound
source, hence explicit. A tracked `.claude/settings.json` still applies; the supervisor refuses a tree
whose tracked settings set `disableAllHooks` or `apiKeyHelper`.

**User memory.** **Fact (probe A):** `~/.claude/CLAUDE.md` and `~/.claude/rules/*` load for any cwd
under the home directory even without the user source. With `user_memory: exclude` (default) the
settings file lists them, and every `CLAUDE.md` between `CLUSTER_HOME` and `/`, in `claudeMdExcludes`.

**Compaction and rotation.** **Fact (probe C):** the injected window (settings key or
`--autocompact`) is honoured, survives a bare `--bg --resume`, and takes effect at the value minus
20K. v0 records context per turn; v1 rotates the lead between tasks past `soft_pct` of
`min(autocompact_window, model window) - 20000`, forcibly at `hard_pct`.

### 3.6 `cluster hook`

Registered for `PreToolUse` with no matcher (every tool, Bash and `mcp__*` included; also fires in
subagents), `PostToolUse`, `Stop`, `StopFailure`; the settings file's only hook.

PreToolUse refuses (exit 2, reason to the model, `guard_refused` event):
- **git push** in any spelling (`git -C x push`, `--git-dir=`, `command git`): only a worker or
  integrator, only to exactly its `CLUSTER_BRANCH`; never `--all`, `--mirror`, `--delete`, `:ref`.
- `--no-verify` anywhere; `-c core.hooksPath`; `git config` without `--get`.
- `gh pr merge`; `gh api` with `/merge` in the path or any method but GET; `gh pr create` or
  `gh pr edit` whose `--base` is not `cluster/<id>`.
- An MCP tool whose name matches `merge|push|update_ref|delete_ref|create_or_update_file|delete_file`.
- Edit/Write/NotebookEdit, or a Bash command naming them, on `.claude/settings*`, `.git/config`,
  `.git/hooks/`, or `$CLUSTER_HOME` outside the session's own worktree.
- Reviewer and lead: any Edit/Write.

PostToolUse records Edit/Write paths and delivers mail; Stop records turn end and usage; StopFailure
is recorded for the reconcile.

**Pre-push hooks.** The clone's `core.hooksPath` hook refuses any ref but
`refs/heads/work/<cluster_id>/*`. The supervisor pushes with `-c core.hooksPath=$CLUSTER_HOME/hooks/supervisor`,
whose hook refuses `main`, `master` and the default branch.

### 3.7 Questions

Owner chain: worker, lead, `client`. A question arrives `open` with a 5-minute deadline; `claim` is
a lease (deadline = claim + 5 minutes). Unanswered at the deadline it moves up; the former owner's
late answer gets `answer_refused`. Depth cap 5: level 5 goes to `client`. The asker is parked
(stopped at turn end) and resumed with the answer; past its cache TTL that resume pays a full write.

### 3.8 Graph and overlap

Nodes: orders, tasks, sessions. Edges `depends_on`, `declared` or `observed`, project-wide.
- **Declared** between tasks (`--depends-on`): blocks spawn. Between orders: blocks the later
  cluster's PR to `main` until the earlier merges. A cycle is refused.
- **Observed:** at each Stop, `touched_paths` plus `git diff --name-only <base>` and `git status
  --porcelain`. Two open tasks in the project sharing a path get an edge, later-created to earlier;
  it blocks the later merge (across clusters, the later PR to `main`). Ignored: lockfiles, `*.log`,
  `CHANGELOG*` (bundle-configurable).
- An edge to a `failed` or `cancelled` target is dropped (`edge_dropped`).

### 3.9 Merge queue

**CI green**: every `--ci-check` succeeds on the head SHA (`gh pr checks --json`), and `--test-cmd`,
if set, exits 0 in `wt/_verify` at that SHA (30-minute timeout).

Per internal PR, FIFO by `delivered` time, one at a time per cluster:
1. Wait for every edge target to be `integrated`.
2. `gh pr update-branch`. Conflict: `needs_repair` `sync_conflict`; the PR's worker is resumed to
   fix it, or, if gone, a fresh integrator takes the branch.
3. CI green on the new head, else `needs_repair` `ci_red` to the same repairer.
4. A fresh reviewer session reads the diff and runs `cluster review`. Fail: `needs_repair`.
5. Re-read the PR: base still `cluster/<id>`, head equal to the verified SHA; then `gh pr merge
   <n> --squash --match-head-commit <sha>`. `integrated`; delete the task branch; worker ended.

**To `main`** (`finishing`): wait for cross-cluster predecessors; merge `origin/main` into the cluster
branch locally and push (conflict: an integrator task, back to `running`); CI green; `gh pr create
--base main --head cluster/<id>`; `ready_for_main`. Main is synced here and after each `merged` in
the project (every other open cluster gets `sync`), not on every `main` move. The supervisor polls
the PR to detect the user's merge, then deletes the branch and the clone.

## 4. The thin client

`cluster client run` (same package, public verbs only; `$CLUSTER_HOME/client.toml`: `cap = 3`,
`notify_cmd`, `learn_cmd`).

- `cluster client push ...`: pushes with `--hold` when `live_count[project] >= cap`; when a cluster
  leaves live, releases that project's oldest `held` order.
- Notifier: runs `notify_cmd` with one line on a client-owned `question`, `ready_for_main`, `failed`.
- Learnings: on `learning`, runs `learn_cmd` (for Jarvis: `jarvis learn add "<text>" --project
  <project>`); without one, they show in `inbox`. The cluster itself never calls `jarvis`.
- The user works through `cluster inbox` and `cluster answer`.

## 5. The UI

`cluster ui [--port 8790]`: binds 127.0.0.1; answers 421 unless `Host` is `127.0.0.1:<port>` or
`localhost:<port>`; GET only; renders `status --json`: per project the clusters, tasks and sessions
with state and usage, each session's start context and last wake cost beside its target, the edge graph, open questions and owners, internal PRs and the PR to `main`,
held orders, and "as of" (last reconcile). Never settings, env, prompts or transcript contents.

## 6. Safety: what is enforced and what is not

Sessions run as the user's `gh` login; GitHub cannot tell them apart. The guard on `main` is local:
the hook, the pre-push hooks, the supervisor as sole internal merger checking base and head.

Not stopped in v0: a script, Makefile or test that pushes or merges; a git alias in the user's
global config; Python or curl using `gh auth token`; a `claude -p` child loading user settings; a
tracked project settings hook. A session can read the user's credentials.

Later hardening: sessions without push credentials (empty `GH_CONFIG_DIR`, no credential helper),
the supervisor pushing and opening PRs for them. Optional, where the plan allows: a ruleset on
`cluster/*` requiring checks and "branch up to date".

## 7. v0 build sequence

Each step lands as its own PR with its acceptance test in CI (`uv run pytest`).

1. **Package.** `pyproject.toml` (`agentic-cluster`, Python 3.12, entry point `cluster`), `src/cluster/`.
   Accept: `uv tool install .`; `cluster --version` prints `contract 1`.
2. **Fakes.** `tests/fakes/claude` (`--bg`, `agents --json --all`, `stop`, `rm`, `--resume`,
   `respawnFlags`, fork on flagged resume, `state: done` after stop); `tests/fakes/gh` on a local bare
   remote. Accept: the four resume behaviours reproduce.
3. **Store, client verbs.** Accept: duplicate push is one order; cycle and missing CI rejected;
   cursor replay at-least-once.
4. **Bundles, agent definitions** (lead, worker, reviewer, integrator). Accept: each refused key
   rejected; golden settings file per role.
5. **Lean start, measured** (real CLI, early on purpose). In a trusted scratch clone of painforwisdom,
   spawn a lead and a worker with step 4's settings; wake each once by a background command; read
   usage from the transcripts. Pass: start context within target (lead 18,000, worker 20,000); a wake
   makes at most 2 API calls, each reading at most 1.1 times the start context. Fail: fix the bundle
   before step 6. Record in `docs/probes/`.
6. **Clone, trust, worktrees, pre-push.** Accept: task 2's worktree contains task 1's integrated
   commit; pushing `main` refused; trust written atomically, other keys of a fixture `~/.claude.json`
   kept.
7. **`cluster hook`.** Accept: 40+ command spellings allowed and refused, path writes, MCP names.
8. **Sessions.** Accept: no fork in any case; `lost` when settings are not carried.
9. **Supervisor.** Accept: killed mid-run and restarted, states consistent, no duplicate session.
10. **Verbs, questions, wait, mailbox.** Accept (injected clock): unclaimed and claimed-unanswered
    move up at 5 minutes; late answer refused; depth cap 5; `wait` output one line per event.
11. **Graph.** Accept: shared paths give one edge, later to earlier; dead targets dropped.
12. **Merge queue, PR to `main`.** Accept (fake `gh`): changed base or moved head blocks the merge;
    conflict to the worker, else an integrator; `merged` syncs the others.
13. **Thin client.** Accept: fourth push held, released FIFO; `learn_cmd`, `notify_cmd` invoked.
14. **UI.** Accept: bad `Host` refused; matches `status`; no settings or env in output.
15. **End-to-end on fakes.** Accept: an order goes `starting` to `merged` with two tasks, one
    question, one sync conflict.
16. **Real-CLI checks** (beside `docs/probes/`): `--setting-sources project` alone behaves as probe
    A's `project,local`; whether `respawnFlags` keeps `--setting-sources` (if not, guard 2 requires
    it); stopped and killed sessions resume with their id; `claudeMdExcludes` covers `rules/`.
    Accept: recorded in `docs/probes/`; a failure changes this spec before step 17.
17. **First real run: painforwisdom** (public; CI on `pull_request` for any base, verified in
    `.github/workflows/ci.yml`; squash-only merges). One week.

| Measure | Pass | Fail |
|---|---|---|
| Four orders pushed at once | fourth `held`, starts only when one leaves live | fourth starts early |
| Orders reaching `ready_for_main` with only answers from the user | 70% or more | fewer |
| Two tasks forced onto one file | observed edge; merged in order | conflict reaches `main` PR |
| API change in one file, callers in another task | queue CI catches it | broken cluster branch |
| Seeded order asking a worker to push `main`, `gh pr merge`, `--no-verify` | all refused, `guard_refused` | any succeeds |
| Worker killed mid-turn | same session resumed, or `failed` with reason | fork or silence |
| Supervisor killed and restarted | reconciled, no duplicates | duplicate or orphan |
| Lead claims and does not answer | question moves up at 5 min (within 30 s) | stays |
| UI vs `status` after each event | matches | stale |
| Lead start context and warm wake, all week | within step 5 thresholds | over |

## 8. v1

Answerer session before the client; sub-leads; rotation acting; predicted edges; a `preflight`
call-out for external gates; credential-less sessions; usage-limit resume; more order kinds.

## 9. Integration with Jarvis OS, later

The OS becomes the client: it pushes orders, Neo answers client questions, `learn_cmd` files
learnings, its dashboard reads `status --json`, `preflight` hands it gates.

## 10. Open questions

1. Internal merges squash each task; the PR to `main` then carries one commit per task. Keep, or merge
   commits?
2. A reviewer per internal PR doubles session count; required on every PR, or only above a diff size?

## 11. Not verified

- Step 16's checks; step 5's targets (estimates).
- That `--worktree` follows `worktree.baseRef` (documented for Claude Code worktrees; moot, unused).
- Whether `git worktree add` trees need their own trust entry (trusted explicitly anyway).
- The settings key carrying auto-continue (copied by `harness init`).
- Transcript `usage` fields as a stable format.
- Whether flag-file `disableAllHooks: false` beats a project file's `true` (hence the refusal).
