# The cluster: v0 specification

Status: approved for v0 build, 2026-12-04; the build's source of truth. **Fact** marks carry a
source (Claude Code CLI 2.1.337, `gh` 2.86, `docs/probes/2026-12-04-v0-probes.md`, or Jarvis OS
code read as reference). The rest is design. The cluster imports nothing from Jarvis OS and changes
nothing in it.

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
    U(["User"]) --> CL["Thin client: cap 3 per project, FIFO hold, inbox, notifier"]
    CL -- "push / answer / feedback / cancel / pause / sync" --> SUP
    SUP["Supervisor (one per host) + cluster.db"] -- "events" --> CL
    subgraph K["Cluster k-1a2b3c4d (one per order)"]
      L["lead (cwd: clone, detached)"]
      W1["worker t-1 (worktree)"]
      W2["worker t-2 (worktree)"]
      R["reviewer (read-only)"]
      B[["cluster/k-1a2b3c4d"]]
    end
    SUP -- "spawn / stop / resume" --> L & W1 & W2 & R
    W1 & W2 -- "ask" --> L
    L -- "ask (after 5 min: up)" --> CL
    W1 & W2 -- "PR" --> B
    SUP -- "merge queue" --> B
    B -- "PR to main" --> U
    UI["cluster ui (127.0.0.1, read-only)"] -. "status" .-> SUP
```

## 2. The contract, version 1

**Transport.** CLI verbs; every verb takes `--json` and prints one JSON object. State lives in
`$CLUSTER_HOME/cluster.db` (SQLite, WAL; `CLUSTER_HOME` defaults to `~/.cluster`). Commands are
written as rows and are idempotent (keyed by `order_id` or a command id). Events are append-only with
an increasing integer `id`; consumers read `cluster events --after <id>` and own their cursor;
delivery is at-least-once. Every payload carries `"contract": 1`.

### 2.1 Client verbs

| Verb | Arguments | Effect |
|---|---|---|
| `push` | `--project --repo <owner/name> --title --brief <text or @file>` `[--order-id] [--kind work\|review] [--pr <n>] [--depends-on <order_id,...>] [--model] [--effort] [--ci-check <name>]... [--test-cmd <cmd>] [--bundle <name@version>] [--hold]` | Records the order. `--hold`: state `held`, nothing created. Otherwise `starting`. Rejected if no `--ci-check` and no `--test-cmd`, if a dependency cycle forms, or if `kind=review` lacks `--pr`. |
| `release` | `<order_id>` | `held` to `starting`. |
| `answer` | `<question_id> <text>` | Answers a question the client owns. |
| `send` | `<order_id> <text>` | A message to the order's lead. |
| `feedback` | `<order_id> --kind review\|merged\|closed --text` | `review`: comments on the PR to `main`, delivered to the lead. `merged`/`closed`: same as the supervisor detecting it. |
| `cancel` / `pause` / `resume` | `<order_id>` | See the state machine. |
| `sync` | `<order_id> \| --project <p>` | Merge current `main` into the cluster branch now. |
| `status` | `[--project p] [--order id]` | Everything the UI shows, plus `live_count` and `held` (FIFO list) per project, and `as_of` (last reconcile). |
| `events` | `--after <id> [--limit n]` | Events in id order. |
| `inbox` | | Client-owned open questions, `ready_for_main` orders, `failed` orders. |

### 2.2 Lead verbs (from the lead session's Bash; identity from `CLUSTER_SESSION`)

| Verb | Effect |
|---|---|
| `cluster task new --title --brief [--depends-on t-...] ` | Creates a task. Its worker spawns when every declared dependency is `integrated`. Prints the task id. |
| `cluster task send <task_id> <text>` | Message to that task's worker. |
| `cluster task cancel <task_id>` | Stops its worker; task `cancelled`. |
| `cluster edge drop <edge_id> --reason` | Lead override of an observed edge. |
| `cluster ask <text>` | Question to the lead's parent (the client). |
| `cluster claim <question_id>` / `cluster answer <question_id> <text>` / `cluster escalate <question_id>` | Questions from its workers. |
| `cluster wait` | Blocks until an event addressed to this lead exists, prints it, exits (run in background). |
| `cluster complete --summary <text>` | Order work is done; supervisor starts `finishing`. Refused while any task is not terminal. |
| `cluster learning <text>` | Emits a `learning` event. |

### 2.3 Worker verbs

`cluster ask <text>` (then end the turn; the answer arrives as the next message), `cluster delivered
--pr <n>` (the PR into the cluster branch is open and the worker is done), `cluster learning <text>`.
A reviewer has one verb: `cluster review <pr> --pass|--fail --notes <text>`.

Every verb checks the role of `CLUSTER_SESSION` and refuses others.

### 2.4 Events

Envelope on every event: `id, ts, contract, type, project, order_id, cluster_id`.

| Type | Fields |
|---|---|
| `accepted` | `state` (`held` or `starting`) |
| `rejected` | `reason` (`no_ci`, `cycle`, `bad_args`, `bad_bundle`) |
| `cluster_state` | `from, to, reason` |
| `task_state` | `task_id, from, to, reason, pr` |
| `session` | `session_id, role, task_id, parent_session_id, state, transcript_path, model, usage {input, output, cache_read, cache_write}` (per turn) |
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
| `finishing` | Sync `main` in, CI on the cluster branch, open PR to `main`; waits for cross-cluster predecessors | `ready_for_main`, `running` (conflict or red: lead repairs), `cancelled`, `failed` |
| `ready_for_main` | PR to `main` open and green; sessions stopped | `merged`, `finishing` (`main` moved: re-sync), `running` (review feedback), `cancelled` |
| `merged`, `cancelled`, `failed` | Terminal | |

**Live**, for the client's cap: `starting`, `running`, `paused`, `finishing`. `ready_for_main` is not
live: it holds no running sessions and waits only on the user's click. A cluster sent back from
`ready_for_main` re-enters a live state even over the cap; the cap governs starts only.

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

Ids: `k-` + 8 hex (cluster), `t-` + 8 hex (task), `q-` + 8 hex (question), `e-` + 8 hex (edge).
Task branches are `work/<cluster_id>/<task_id>`, outside `cluster/` so they never collide with the
integration branch's ref path.

Tables: `meta` (schema version, `as_of`), `orders` (push fields, `cluster_id`, `state`,
`held_since`), `tasks`, `sessions` (ids, role, parent, task, cwd, settings path, state, usage),
`questions`, `edges`, `prs` (number, task, base, head sha, CI and review verdicts),
`touched_paths`, `commands`, `events`.

### 3.2 Supervisor

`cluster supervisor run`: one foreground process per host, single instance by `flock` on
`supervisor.lock`, run under a systemd user unit (`cluster supervisor unit` prints it). A loop with a
2-second tick: execute new `commands`; fire question deadlines; advance the merge queue; poll PR
checks (`gh pr checks --json`) every 30 s; every 30 s **reconcile** against `claude agents --json
--all` and write `as_of`.

**Reconcile and restart** (also at every start). Per non-terminal session: has a pid: keep. Should
be working but has none: guarded resume, "You were interrupted; continue." Refused or forked: session
`lost`, task `failed` with the reason, edges to it dropped. A live session unknown to the store is
reported, never adopted or killed.

**Fact (probe B):** a lead in `cluster wait` shows busy/working all along, so `stalled` (no turn for
30 minutes while working) exempts a lead whose latest Bash call is `cluster wait`.

### 3.3 Clone, branches, trust

At `starting`: `git clone <repo> clusters/<id>/clone`; `git push origin origin/main:refs/heads/cluster/<id>`
(supervisor hook path); `git config core.hooksPath $CLUSTER_HOME/hooks/session` in the clone; the
clone's checkout is `git checkout --detach origin/cluster/<id>`, refreshed after each `integrated`.
The lead's cwd is the clone and it edits nothing.

**Worktree base.** For each task the supervisor runs `git -C clone worktree add -b
work/<id>/<task_id> wt/<task_id> origin/cluster/<id>` (after `git fetch`) and spawns the worker in
it, **without `--worktree`**, which branches from `origin/<default-branch>` (Claude Code's documented
`worktree.baseRef` default, `fresh`) and would miss integrated work. Worktrees are the clone's
siblings, so its `CLAUDE.md` does not load twice.

**Trust (a named write to the user's Claude config).** **Fact (probe A):** `claude --bg` refuses an
untrusted git directory ("Workspace not trusted"). Before any spawn, `cluster.trust.trust_dirs`
sets `projects[<path>].hasTrustDialogAccepted = true` in `~/.claude.json` for the clone and each
worktree, via temp file and rename (as Jarvis OS `bootstrap.trust_dirs`). It is the cluster's only
write outside `CLUSTER_HOME`. On a trust refusal at spawn the supervisor re-trusts and retries once.

### 3.4 Sessions

Spawn (cwd = clone or worktree):

```
claude --bg -n <cluster_id>-<role>-<task_id> --agents <bundle agents json> --agent cluster-<role>
  --setting-sources project --settings <settings/<session>.json>
  --permission-mode <manifest.permission_mode> --model <m> --effort <e>
  --autocompact <manifest.autocompact_window> -- <prompt or pointer to prompts/<session>.md>
```

The short id comes from the `backgrounded · <id>` line; the full id from the roster.

**Resume guards** (ported from Jarvis OS `claude_cli.resume_bg_turn`):
1. Not in the roster: resume with the full flag set, same id.
2. In the roster but its saved `respawnFlags` (`~/.claude/jobs/<short>/state.json`) lack our
   `--settings <file>`: refuse; session `lost`.
3. Has a pid, or any state: `claude stop`, wait until the pid is gone.
4. Resume bare (`--bg --resume <id> -- <msg>`); if the printed short id differs, stop and `rm` the
   copy and refuse.

**Fact (probe report):** after `claude stop` a session shows `state: done`, `pid: null`, not
`stopped`; the OS guard keys on `stopped`. So guard 3 here runs `claude stop` on every pid-less
session that is not already confirmed stopped by us, and guard 4 (fork detection) is the backstop.
Build check: a stopped session and a killed one, each resumed bare, keep their id.

**Mailbox.** Messages are rows: a working session gets them mid-turn from PostToolUse; an idle or
parked one by guarded resume.

**Wait.** The lead runs `cluster wait` as a background Bash command. **Fact (probe B):** a finished
background command woke an unattended `--bg` session 43 s later; one wake at about 61K warm context
cost 6 input, 122,528 cache-read, 1,614 cache-write, 184 output tokens. Fallback: a lead event unread
for 10 minutes while the lead is idle goes by guarded resume.

**Usage.** At each Stop the supervisor sums transcript `usage` numbers and emits a `session` event.

### 3.5 Harness bundle

A versioned directory registered with `cluster harness add <dir>`; `cluster harness init --from-user`
copies values from the user's settings into a first bundle, once. At run time user settings are never read.

**Required manifest keys:** `name`, `version`, `contract` (1), `permission_mode`, `models` (`lead`,
`worker`, `reviewer`), `effort`, `autocompact_window` (tokens, at least 100000), `rotation`
(`soft_pct` 50, `hard_pct` 75), `auto_continue` (bool), `env` (object; the auto-mode environment,
may be `{}`), `agents` (`lead`, `worker`, `reviewer`, `integrator`: files), `settings` (object),
`user_memory` (`exclude` or `include`).

**Refused** (the bundle is rejected): in `settings`: `disableAllHooks`, `hooks`, `apiKeyHelper`,
`autoCompactWindow`, `permissions.defaultMode`; in `env` or `settings.env`: `PATH`, `HOME`, and any
key starting `CLUSTER_`, `GH_`, `GIT_`.

**Per-session settings file**: bundle `settings`, then role overlay, then the cluster's part, which
wins: `env` (`CLUSTER_HOME`, `CLUSTER_SESSION`, `CLUSTER_ROLE`, `CLUSTER_BRANCH`, manifest `env`),
`disableAllHooks: false`, `autoCompactWindow` and `permissions.defaultMode` from the manifest,
auto-continue, `claudeMdExcludes`, the hooks (3.6). Agents are named `cluster-<role>`, so they
cannot clash with the project's `.claude/agents`.

**Setting sources.** `--setting-sources project`; `local` is excluded because a session can write
`.claude/settings.local.json`. **Fact (probe A, with `project,local`):** user plugins drop (0 plugin
hooks instead of 1; no superpowers hook, no serena server); the `--settings` hook runs; auth works;
permission mode stayed `auto` from an unfound source, so the cluster sets it explicitly. A tracked
`.claude/settings.json` still loads (its hooks, permissions, env apply); the supervisor refuses to
spawn in a tree whose tracked settings set `disableAllHooks` or `apiKeyHelper` (task `failed`).

**User memory.** **Fact (probe A):** `~/.claude/CLAUDE.md` and `~/.claude/rules/*` load for any cwd
under the home directory even without the user source. With `user_memory: exclude` (default) the
settings file lists them, and every `CLAUDE.md` between `CLUSTER_HOME` and `/`, in `claudeMdExcludes`.

**Compaction.** **Fact (probe C):** the injected window, by settings key or `--autocompact`, is
honoured and survives a bare `--bg --resume`; the effective window is the value minus 20K.

**Rotation.** v0 records context per turn and compactions. Thresholds for v1: effective window =
`min(autocompact_window, model window) - 20000`; rotate the lead between tasks past `soft_pct`,
force at `hard_pct`.

### 3.6 `cluster hook`

Registered for `PreToolUse` with no matcher (every tool, Bash and `mcp__*` included; hooks also fire
in subagents), `PostToolUse`, `Stop`, `StopFailure`. It is the only hook in the settings file.

PreToolUse refuses (exit 2, reason to the model, `guard_refused` event):
- **git push** in any spelling (`git -C x push`, `git --git-dir=... push`, `command git push`): allowed
  only for a worker or integrator whose refspec destination is exactly its own `CLUSTER_BRANCH`;
  `--all`, `--mirror`, `--delete`, a `:` deletion, `--force*` with another target, and every lead or
  reviewer push are refused.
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
- **Observed:** at each Stop the supervisor unions `touched_paths` with `git diff --name-only
  <base>` and `git status --porcelain` in the worktree. Two open tasks (any clusters in the project)
  sharing a path get an edge from the later-created to the earlier; it blocks the later task's
  merge, or across clusters the later PR to `main`. Ignore list (bundle, default: lockfiles,
  `*.log`, `CHANGELOG*`).
- An edge to a `failed` or `cancelled` target is dropped (`edge_dropped`).

### 3.9 Merge queue

**CI green**: every `--ci-check` succeeds on the head SHA (`gh pr checks --json`), and `--test-cmd`,
if set, exits 0 in `wt/_verify` at that SHA (30-minute timeout).

Per internal PR, FIFO by `delivered` time, one at a time per cluster:
1. Wait for every edge target to be `integrated`.
2. `gh pr update-branch` (merge the cluster branch in). Conflict: `needs_repair` `sync_conflict`;
   the PR's worker is resumed to fix it; if its session is gone, a fresh integrator worker takes the
   branch.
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

`cluster client run` (same package, uses only public verbs; config `$CLUSTER_HOME/client.toml`:
`cap = 3`, `notify_cmd`, `learn_cmd`).

- `cluster client push --project --repo --title --brief ...`: reads `status`; if
  `live_count[project] >= cap`, pushes with `--hold`. On every `cluster_state` event leaving a live
  state, it releases the oldest `held` order of that project.
- Notifier: on `question` owned by `client`, `ready_for_main`, `failed`, runs `notify_cmd` with a
  one-line summary.
- Learnings: on `learning`, runs `learn_cmd` (for Jarvis: `jarvis learn add "<text>" --project
  <project>`); without one, they show in `inbox`. The cluster itself never calls `jarvis`.
- `cluster inbox` and `cluster answer` are the user's surface.

## 5. The UI

`cluster ui [--port 8790]`: binds 127.0.0.1; answers 421 unless `Host` is `127.0.0.1:<port>` or
`localhost:<port>`; GET only; renders `status --json`: per project the clusters, tasks and sessions
with state and usage, the edge graph, open questions and owners, internal PRs and the PR to `main`,
held orders, and "as of" (last reconcile). Never settings, env, prompts or transcript contents.

## 6. Safety: what is enforced and what is not

Sessions run as the host user's `gh` login, so GitHub cannot tell a session from the user. The guard
on `main` is local: the hook (3.6), the pre-push hooks, and the supervisor as sole merger of internal
PRs, checking base and head first. The user merges `main`.

Not stopped in v0: a script, Makefile or test that pushes or merges; a git alias in the user's
global config; Python or curl using `gh auth token`; a `claude -p` child loading user settings; a
tracked project settings hook. A session can read the user's credentials.

Later hardening (not v0): sessions with no push credentials (empty `GH_CONFIG_DIR`, credential helper
unset) while the supervisor pushes and opens PRs for them. Optional for the user, on repos whose plan
allows it: a ruleset on `cluster/*` with required checks and "branch up to date".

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
5. **Clone, trust, worktrees, pre-push.** Accept: task 2's worktree contains task 1's integrated
   commit; pushing `main` refused; trust written atomically, other keys of a fixture `~/.claude.json`
   kept.
6. **`cluster hook`.** Accept: 40+ command spellings allowed and refused, path writes, MCP names.
7. **Sessions.** Accept: no fork in any case; `lost` when settings are not carried.
8. **Supervisor.** Accept: killed mid-run and restarted, states consistent, no duplicate session.
9. **Verbs, questions, wait, mailbox.** Accept (injected clock): unclaimed and claimed-unanswered move
   up at 5 minutes; late answer refused; depth cap 5.
10. **Graph.** Accept: shared paths give one edge, later to earlier; dead targets dropped.
11. **Merge queue, PR to `main`.** Accept (fake `gh`): changed base or moved head blocks the merge;
    conflict to the worker, else an integrator; `merged` syncs the others.
12. **Thin client.** Accept: fourth push held, released FIFO; `learn_cmd`, `notify_cmd` invoked.
13. **UI.** Accept: bad `Host` refused; matches `status`; no settings or env in output.
14. **End-to-end on fakes.** Accept: an order goes `starting` to `merged` with two tasks, one
    question, one sync conflict.
15. **Real-CLI checks** (beside `docs/probes/`): `--setting-sources project` alone behaves as probe A's
    `project,local`; whether `respawnFlags` keeps `--setting-sources` (if not, guard 2 requires it);
    stopped and killed sessions resume with their id; `claudeMdExcludes` covers `rules/`. Accept:
    recorded in `docs/probes/`; a failure changes this spec before step 16.
16. **First real run: painforwisdom** (public; CI on `pull_request` for any base, verified in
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

## 8. v1

Answerer session before the client; sub-leads; rotation acting; predicted edges; a `preflight`
call-out for external gates; credential-less sessions; usage-limit resume; more order kinds.

## 9. Integration with Jarvis OS, later

The OS becomes the client: it pushes orders, Neo answers client-owned questions, `learn_cmd` files
learnings, its dashboard reads `status --json`, `preflight` hands it gates. No cluster change needed.

## 10. Open questions

1. Internal merges squash each task; the PR to `main` then carries one commit per task. Keep, or merge
   commits?
2. A reviewer per internal PR doubles session count; required on every PR, or only above a diff size?
3. Should a project's tracked `.claude/settings.json` hooks be allowed at all, or should the bundle
   choose `--setting-sources ""`?

## 11. Not verified

- The four checks of step 15.
- That `--worktree` follows `worktree.baseRef` (documented for Claude Code worktrees; moot, unused).
- Whether `git worktree add` trees need their own trust entry (trusted explicitly anyway).
- The settings key carrying auto-continue (copied by `harness init`).
- Transcript `usage` fields as a stable format.
- Whether flag-file `disableAllHooks: false` beats a project file's `true` (hence the refusal).
