# Decisions: per-node subclusters and validation contract

The decisions in force for two-layer parallelism (`allow_subcluster`) and the shared validation
contract (`validation_contract`), by topic. Each says what holds and why.
[design.md](../design.md) stays the source of truth for contract 1 and the merge queue;
[vendors.md](../vendors.md) and [decisions/vendor-agnostic.md](vendor-agnostic.md) stay the source
of truth for the vendor interface and `agy`'s dual-gate holder.

## Problem and motivation

`agentic_cluster` runs one deterministic outer control plane per order: isolated clone,
integration branch `cluster/<id>`, SQLite state machine (`cluster.db`), per-task worktrees
(`wt/<task_id>`), cross-order overlap graph (`graph.py`), fail-closed PreToolUse guards
(`guards.py`), and a serial merge queue (`queue.py`) with exact-SHA CI and a fresh cold
`reviewer` per PR.

Two bottlenecks show up when orders grow beyond small tasks:

1. **Coarse-only parallelism on non-Claude vendors.** On Claude, `worker` and `integrator`
   already keep the `Agent` tool (`bundles/default/manifest.json`) for bounded in-task
   delegation, while `lead` and `reviewer` deny it to keep start context lean
   (`design.md:994-1015`). On `agy`, `agy.translate()` (`src/cluster/vendors/agy.py:553-589`)
   hardcodes a closed allowlist of shell and file tools and ignores `manifest.json` `deny_tools`,
   so every `agy` worker runs strictly single-threaded even when a task has independent
   read/analysis/test sub-parts.
2. **Validation duplication across layers.** When a worker delegates inside its task (an inner
   subcluster with its own verification/review child), naive layering duplicates work:
   - **3x test execution:** worker (and/or its inner verifier) runs tests -> merge queue runs
     hosted CI (`ci_checks`) or local `test_cmd` -> `_review_brief()`
     (`src/cluster/queue.py:1103-1107`) unconditionally appends `Tests: `<test_cmd>`.` to the
     reviewer prompt whenever `orders.test_cmd` is set (even when `queue.local_tests` is off or
     CI already passed on `head`), causing the cold `reviewer` to re-run tests a third time.
   - **2x LLM code review:** an inner verifier doing a full defect review duplicates the outer
     cold `reviewer` pass (`queue.py:666`, unconditional on every taken PR, `opus` / `medium`).

The goal is a clean two-layer architecture: keep `agentic_cluster` as the sole outer control
plane (branches, worktrees, cross-order overlap, CI, PRs, merge queue, guards, cost accounting),
allow bounded vendor-native **subagents** inside an individual node (`wt/<task_id>`) behind an
explicit per-role `allow_subcluster` knob, and advertise one explicit `validation_contract` to
both layers so neither layer duplicates the other's job.

## Scope and configuration

**S1. Two-layer per-role `allow_subcluster`, mirroring `role_models` and `role_efforts`.**
`agentic_cluster` has strictly four fixed roles (`harness.ROLES`, `guards.ROLES`): `lead`,
`worker`, `reviewer`, `integrator` (`docs/client.md:323-324`: there is no separate analyzer,
coder, or tester role). Subcluster permission is configured per role across two layers:

1. **Bundle default (`manifest.json`):** optional boolean `roles.<role>.allow_subcluster` in
   `harness.ROLE_KEYS`. Default when omitted: `false` across all roles, except that a v1 bundle
   without `allow_subcluster` keeps Claude's existing `deny_tools` behavior unchanged (so
   existing goldens in `tests/golden/settings-*.json` stay byte-identical when no order override
   is passed). In updated bundles, recommended defaults are `false` for `lead` and `reviewer`
   and opt-in `true` for `worker` and `integrator`.
2. **Order override (`cluster push` / order file):**
   - Order TOML/JSON (`src/cluster/thin_client/orderfile.py`): optional table
     `subclusters = {worker = true, integrator = true}` (map of role name to bool).
   - CLI (`src/cluster/client_verbs.py`, `src/cluster/orders.py`): repeatable
     `--role-subcluster <role>=true|false`.
   - Precedence: order `role_subclusters[role]` > bundle `roles.<role>.allow_subcluster` >
     `false`.
   - Validation at push: unknown role or non-boolean value -> `bad_args`; enabling for a vendor
     whose adapter does not advertise subcluster support (`Vendor.supports_subcluster == False`)
     -> `bad_args` naming the vendor.

**S2. `CONTRACT` stays 1; schema version 4 adds `orders.role_subclusters` and
`orders.validation_contract`.**
Mirroring V2, V3, and V5 (`vendor-agnostic.md`) and schema v3 (`src/cluster/schema.py:225-228`):

- `ALTER TABLE orders ADD COLUMN role_subclusters TEXT` (JSON `{role: bool}`, NULL when omitted).
- `ALTER TABLE orders ADD COLUMN validation_contract TEXT` (NULL means default
  `outer_owns_review`).
- `args_hash` (`src/cluster/orders.py`) includes `role_subclusters` only when non-empty and
  `validation_contract` only when non-default, so existing pushes replay with unchanged hashes.
- Read-only readers (`ui/store.py`, `report.py`, `status.py`) treat missing columns on a v3
  store as `{}` / `outer_owns_review`.

**S3. `lead` and `reviewer` default to `allow_subcluster = false`.**
`lead` runs read-only in `clone/` with a strict 18k start-context target (`design.md:994-1015`;
Claude's `Agent` tool alone adds ~4k tokens) and orchestrates through `cluster task new` — its
parallelism IS the outer cluster. `reviewer` is a single cold read-only pass over one PR diff
(`agents/reviewer.md`). Both stay `false` by default; `allow_subcluster = true` is intended for
`worker` and `integrator`.

## Vendor subcluster backends and exclusions

Each vendor adapter maps `allow_subcluster` onto its own bounded parent-child subagent primitive
inside the node's existing worktree. Full peer-swarm / multi-workspace features are excluded.

| Vendor | Allowed backend (`allow_subcluster = true`) | Explicitly excluded |
|---|---|---|
| `claude` | `Agent` tool + `--agents` (`EnterWorktree`/`ExitWorktree` remain denied) | Agent Teams (`CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS`), `ListAgents`, `SendMessage`, `Workflow`, `ScheduleWakeup` |
| `agy` | `invoke_subagent`, `define_subagent`, `manage_subagents`, `send_message` — forced to `workspace: "inherit"` | `/swarm` (`swarm`, `post_message`, `read_board`, `swarm_wait`), `/teamwork`, raw model-authored `run_workflow` (`Script`) |
| `codex` (Phase 3) | `multi_agent_v2` over `codex app-server` (`max_depth = 1`, capped `max_threads`, `--worktree` disabled) | `agent_message_board` (pre-alpha), vendor-managed `--worktree` / `subagent_thread_environments` |

**S4. Claude backend: `Agent` tool only; Agent Teams stay excluded.**
When `allow_subcluster` resolves to `false` for a role, `Claude.compose` ensures `"Agent"` is in
`permissions.deny`; when `true`, `"Agent"` is permitted while `EnterWorktree`, `ExitWorktree`,
`ListAgents`, `SendMessage`, `Workflow`, `ScheduleWakeup`, `AskUserQuestion`, and `EnterPlanMode`
stay denied (`manifest.json:40-45`). `CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS` is added to
`harness.SCRUB_ENV` and never enabled: Agent Teams are interactive-only (degrading to plain
subagents under `-p` / Agent SDK), lack headless resume for in-process teammates, write to
proprietary `~/.claude/teams/` mailboxes, and can orphan tmux servers on lead crashes.

**S5. Antigravity (`agy`) backend: `invoke_subagent` family with `workspace: "inherit"` only.**
When `allow_subcluster = true`, `agy.translate()` (`src/cluster/vendors/agy.py:553-589`) adds a
strictly schema-checked allowlist for `invoke_subagent`, `define_subagent`, `manage_subagents`,
and `send_message` (only to the session's own child subagents). Any `workspace` parameter other
than `"inherit"` (or omitted, defaulting to `"inherit"`) is refused in both Gate 1 (`agy-hook`)
and Gate 2 (`agy.permission`). `agy` already forwards subagent permission requests through ACP
(`session/request_permission`), populates `rootConversationId` in `hooks.json` payloads, keeps
`session/prompt` open while non-daemon subagents run, and matches `<conversation>:<id>` to `<id>`
via `agy_holder._plain_id()` (`src/cluster/vendors/agy_holder.py:971-973`).

**S6. Explicit exclusions on `agy`: why `/swarm`, `/teamwork`, and raw `run_workflow` are
rejected.**

- **`/swarm` rejected:**
  1. `native_swarm/SKILL.md` sets `disable-model-invocation: true`, so the model cannot self-start
     it; invoking it would require holder-side `/swarm ` prompt injection and is unverified under
     `--include-default-customizations=false` (`agy.NO_DEFAULTS`, `agy_holder.py:411`).
  2. Swarm workers are peer conversations rather than subagent tool calls; ACP Gate-2
     `session/request_permission` forwarding and `tool_call_update` correlation are unconfirmed
     for peer swarm workers, and any mismatch immediately trips `agy_unguarded_tool_call` /
     `agy_hook_missing` and pauses the order (`agy_holder.py:840-856`).
  3. Swarm tools (`swarm`, `post_message`, `read_board`, `swarm_wait`) have no `settings.json`
     permission rule kind, leaving a fail-open gap if Gate 1 dies (`docs/vendors.md:264`).
  4. Turn and stall fragility: board tools mount 1 turn late; quota exhaustion parks workers
     silently in `waiting`; the `monitor` role depends on an `IsDaemon: true` cron that conflicts
     with `session/prompt` turn boundaries and `agy_holder`'s `TURN_SILENCE_S` (600 s) watchdog
     (V35).
  5. Workers strip MCP servers and plugins, multiply quota burn (coordinator + workers +
     verifier + monitor), and `workspace: "share"` creates out-of-tree copies that `guards.py`
     refuses and `kill`/crash permanently deletes.
- **`/teamwork` rejected:** Two-phase interactive scoping interview requiring human approval and
  writing to `~/teamwork_projects/...` outside the cluster tree; incompatible with headless
  cluster orders.
- **Raw model-authored `run_workflow` (`Script`) rejected — critical security bypass:**
  `run_workflow` executes arbitrary Python (`Script` or `ScriptPath`) in a `python3` subprocess
  at `Cwd`. Model-written Python can `import os, subprocess` and execute shell commands, push to
  `main`, or read credentials **completely outside** `run_command`/`edit_file` PreToolUse hooks
  and Gate-2 permission checks. Raw `Script` must stay unconditionally denied. (A future phase
  could only ever consider `ScriptPath` restricted by exact hash/path to cluster-authored preset
  scripts shipped in `$CLUSTER_HOME`.)

**S7. Codex backend (Phase 3): `multi_agent_v2` over `codex app-server`.**
When the Phase 3 `codex` adapter lands (`docs/vendors.md` §3), `allow_subcluster = true` enables
`multi_agent_v2` with `max_depth = 1`, a capped `max_threads` budget, and vendor-managed
worktrees (`--worktree` / `subagent_thread_environments`) disabled so child threads share
`wt/<task_id>` under `codex` `preToolUse` hooks + `app-server` approval RPCs. Pre-alpha
`agent_message_board` stays disabled.

## Required invariants and security/telemetry seams

**S8. Root session identity propagation and child verb restriction.**
- **Identity normalization:**
  - `agy.py:_hook_answer` (`src/cluster/vendors/agy.py:784`) currently passes
    `payload.get("conversationId")` as canonical `session_id`. It must pass
    `payload.get("rootConversationId") or payload.get("conversationId")` as canonical
    `session_id` (preserving `child_conversation_id = payload.get("conversationId")` when
    distinct), so `hook.py:_session()` (L390) and `identity.py:253-254` recognize the parent
    session row instead of rejecting as `forged_session` or dropping `PostToolUse`.
  - Codex (Phase 3) must likewise normalize child thread events to the root `thread_id` while
    carrying the child `thread_id` as `agent_id`.
  - `hook.py:258` skips `check_agent` when `"agent_id" in payload` (already true for Claude;
    extend to any child marker set by `agy` or `codex`).
- **Child agents cannot invoke mutating cluster verbs:**
  `guards.decide()` / `hook.pre_tool_use()` refuses cluster lifecycle verbs (`delivered`, `ask`,
  `send`, `complete`, `review`, `task`, `edge`, `claim`, `answer`, `escalate`, `withdraw`) when
  the hook payload carries a child marker (`agent_id` set, or `conversationId !=
  rootConversationId`), with rule `subagent_verb_refused`. Only the parent session drives
  cluster state transitions (preventing duplicate `delivered`, premature `ask` parking, or race
  conditions across children). Read-only inspection (`cluster status`) remains allowed.

**S9. Hard `workspace: "inherit"` confinement inside `wt/<task_id>`.**
No child agent may run in a separate worktree or clone:
- `guards.py` keeps refusing `git worktree add|move|repair`, `git clone`, nested vendor CLIs
  (`claude_child`, `agy_child`), and writes outside `ctx.own[0]` (`wt/<task_id>`) + `/tmp`.
- Claude keeps `EnterWorktree`/`ExitWorktree` denied; `agy` refuses `workspace != "inherit"` in
  Gate 1 and Gate 2; Codex disables `--worktree`.
- Because every child executes inside `wt/<task_id>`, `identity.py` CWD matching stays exact,
  `hook.touched_paths` (`src/cluster/hook.py:395-439`) sees every child edit immediately for
  `graph.py` observed overlap edges, and `agy_holder.roots_check()` keeps guarding the single
  tree top level against customization roots (`.agents`, `_agents`, etc.).

**S10. `agy_selftest` subagent gate probe.**
`agy_holder.py:check()` (`src/cluster/vendors/agy_holder.py:840-856`) kills `agy` and pauses the
order (`agy_unguarded_tool_call` / `agy_hook_missing`) if any ACP tool call lacks BOTH a Gate-1
`force_ask` in `hooks.log` AND a Gate-2 `allow_once` in `self.allowed`. Because
`invoke_subagent` has no `settings.json` rule kind, `agy_selftest.py` must prove the subagent
gate contract on the real `agy acp` binary before any `agy` order with `allow_subcluster = true`
starts:
1. One prompt invoking a subagent (`workspace: "inherit"`) that executes one allowed
   `run_command` and one denied `run_command` (`SELFTEST-DENY`).
2. Verify `invoke_subagent` itself produces a matching `hooks.log` `force_ask` AND an ACP
   `session/request_permission` allow (if `agy` does not send `session/request_permission` on
   `force_ask` for `invoke_subagent`, the probe fails closed and `agy` subclusters stay disabled
   until `agy` supports it).
3. Verify the child's allowed `run_command` fires Gate 1 (`hooks.log` with `<id>` and
   `rootConversationId == parent_sid`) AND Gate 2 (`session/request_permission` with
   `<child_conv>:<id>` matched by `_plain_id()`), and runs.
4. Verify the child's denied `run_command` fires Gate 1 (`deny`), receives no Gate-2 request,
   and does not run.
5. Verify `session/prompt` stays open until the child finishes and reports aggregated turn usage.

The subagent probe verdict is cached separately from the base verdict
(`<CLUSTER_HOME>/agy/selftest/<version>-<guard_hash>-subcluster.json`). A failed subcluster
probe pauses only `allow_subcluster = true` `agy` orders (`agy_subcluster_unverified`);
single-session `agy` orders remain unaffected.

**S11. Vendor-neutral subagent cost and transcript seam.**
`src/cluster/subagents.py` currently hardcodes Claude's filesystem layout
(`Path(transcript_path).with_suffix("") / "subagents"/*.jsonl`, L114-116). Add a vendor-level
declaration on `Vendor` (`src/cluster/vendors/__init__.py`):
- `subagent_cost_mode`:
  - `"separate_jsonl"` (Claude): `subagents.Counter` scans `<stem>/subagents/*.jsonl` as today.
  - `"folded_in_parent"` (`agy`): `agy acp` aggregates child token usage into the parent's
    `session/prompt` response (`agy_holder.py:758-777`), already recorded in the parent's
    synthetic transcript (`PER_TURN_USAGE`); `subagents.Counter` skips scanning so usage is
    never double-counted, and `report` / `ordercost` notes `subagents_folded: true` (no false
    gap). If a future `agy` release splits subagent usage out of `session/prompt`, the self-test
    catches it and the adapter switches modes.
  - `"thread_stream"` (Codex Phase 3): adapter writes per-child-thread JSONL records from
    `thread/tokenUsage/updated` notifications into `<stem>/subagents/<thread_id>.jsonl` in
    Claude's canonical transcript shape (V8), letting `subagents.Counter` count them unchanged.

**S12. Fan-out caps (`max_depth = 1` and bounded child count).**
- **`max_depth = 1`:** Children may never spawn grandchildren. In Gate 1 / Gate 2, any
  `Agent` / `invoke_subagent` / `define_subagent` call whose hook payload carries a child marker
  (`agent_id` present, or `conversationId != rootConversationId`) is refused
  (`subagent_depth_exceeded`). Codex configures `max_depth = 1` directly.
- **Bounded child count:** Default cap of `max_subagents_per_turn = 4` concurrent and
  `max_subagents_per_session = 12` total (configurable in `manifest.json` under `roles.<role>`),
  tracked in `agy_holder.py` (in-memory + `state.json`) and in Claude PreToolUse (counted in
  `meta` per session) so a confused worker cannot spawn unbounded parallel subagents.

## Validation contract (`validation_contract`)

A single order-level contract (`orders.validation_contract`) is advertised top-down to `lead`,
`worker`, `integrator`, `reviewer`, and `queue.py`, so both layers agree on who runs tests and
who owns code review.

**S13. Immediate bugfix (all modes): stop `reviewer` from re-running verified `test_cmd`.**
In `src/cluster/queue.py:_review_brief()` (L1103-1107), `Tests: `<test_cmd>`.` is currently
appended unconditionally whenever `orders.test_cmd` is set, even though `_take()` (`queue.py:663`)
only reaches `_review()` AFTER `_ci()` succeeded on `head`. Fix:
- When `_ci()` already verified `head` via hosted `ci_checks` and/or local `test_cmd`
  (`queue.local_tests`), `_review_brief()` omits `Tests: ...` and tells the reviewer:
  `"CI/tests already passed on <head>; inspect diff and code only, do not re-run the test suite."`
- `Tests: `<test_cmd>`.` is passed to the reviewer ONLY if an order somehow reached review
  with no automated test signal having run on `head` (never true under current `_ci_state`
  rules). This eliminates the 3x test-run duplication immediately in both Mode A and Mode B.

**S14. Mode A — `outer_owns_review` (default).**
- **Contract:** The outer merge queue owns post-sync CI/tests and the fresh cold `reviewer` per
  task PR (`queue.py:663-672`, unchanged).
- **Top-down advertisement (injected by `compose` into role system prompts):**
  - `worker` / `integrator`: *"Validation contract: `outer_owns_review`. Run only tests your
    change touches plus lint/typecheck (never the full suite). Do NOT spawn a code-review
    subagent — the outer merge queue spawns a fresh cold reviewer after CI passes. Use subagents
    (if enabled) only for codebase exploration, independent implementation slices, or targeted
    checks."*
  - `lead`: *"Validation contract: `outer_owns_review`. Never create review-only tasks. When
    `worker` has `allow_subcluster = true`, prefer coarser, cohesive tasks over micro-tasks so
    workers can parallelize internally without extra PR queue hops."*
- **Trade-off:** Zero change to `queue.py`'s cold-review security invariant; eliminates inner
  review duplication and 3x test execution immediately.

**S15. Mode B — `inner_owns_task_review` (opt-in, Phase 2).**
Valid at `cluster push` ONLY when `worker` resolves to `allow_subcluster = true` (else
`bad_args`, detail explaining `inner_owns_task_review` requires worker subclusters).

- **Worker obligation:** Before calling `cluster delivered`, the worker spawns a **distinct,
  read-only** child reviewer against its final `HEAD` diff (`git diff origin/cluster/<id>...HEAD`),
  fixes any defects found (re-running a fresh read-only child reviewer on the new `HEAD` after
  fixes), and reports structured metadata on `cluster delivered`:
  ```
  cluster delivered --pr <n> \
    --inner-review-sha <40-hex-sha> \
    --inner-review-findings <N> \
    --inner-review-summary '<one-line summary>'
  ```
  Stored in `prs` (`inner_review_sha`, `inner_review_findings`, `inner_review_summary`) and on
  the `pr_opened` / `delivered` event.
- **Mechanical verification — never trust model prose:**
  The worker's flags and PR body are claims, NOT proof. The supervisor verifies an inner review
  exclusively from its own tamper-resistant hook / holder audit records:
  1. `hook.py` (Claude `PostToolUse` / `SubagentStop`) and `agy_holder.py` (child completion)
     record a mechanical receipt in `meta` (`inner_review/<task_id>`) whenever a child agent
     completes with:
     - `child_id != parent_id` (distinct child conversation / `agent_id`),
     - **zero** mutating tool calls during that child's lifetime (no `Write`, `Edit`,
       `NotebookEdit`, and no Bash command that modified `wt/<task_id>` per `git status`
       before/after — enforced by `guards.py` read-only check when `child_readonly` is set or
       by verifying clean `git status` + zero write-tool invocations),
     - `head_sha` read directly by the hook/holder via `git -C <wt> rev-parse HEAD` (with clean
       worktree, no uncommitted edits) at child start and completion, matching both ways.
  2. At `queue.py:_take()`, `_review()` checks:
     - `prs.inner_review_sha == receipt.head_sha`, AND
     - `receipt.head_sha == pr.head_sha` OR `_queue_synced(ctx, receipt.head_sha, pr.head_sha)`
       (reusing the exact clean `git merge-tree` sync-chain proof in `queue.py:584-603`), AND
     - `prs.inner_review_findings == 0` (or non-blocking notes explicitly passed).
  3. **Fail-closed fallback:** If the receipt is missing, dirty, has a mismatched SHA (e.g.
     worker edited after inner review), or the child performed any write, `queue.py` **does not
     trust the claim** — it automatically falls back to spawning the standard outer cold
     `reviewer` (emitting a `review_fallback` reason on the `reviewed` / `queue` log) so
     unreviewed code never merges.
- **Single cold integration reviewer on the final PR (`finishing` -> `ready_for_main`):**
  Skipping per-task cold reviewers removes cold cross-task scrutiny. To preserve independent cold
  review before the user sees the final PR, Mode B adds **one cold integration `reviewer`** in
  `queue.py`'s `finishing` stage (after `main` sync and final-PR CI green, before moving to
  `ready_for_main`). It reviews the whole `cluster/<id> -> <default_branch>` PR cold with the
  existing `reviewer` role (`READ_ONLY_ROLES`, `clone/`). On `--fail`, the order returns to
  `running` (`reason: final_review_fail`) with the notes mailed to `lead` (same path as red CI
  on the final PR). Result: O(1) cold reviews per order instead of O(N tasks), with no loss of
  cold independence before human merge.

## Phased rollout plan

### Phase 1 — `allow_subcluster` + Mode A + `_review_brief` dedup (target for first cluster order)
1. **Merge queue dedup fix (`src/cluster/queue.py`):** Update `_review_brief()` (L1103-1107) so
   cold reviewers are not told to re-run `test_cmd` once `_ci()` passed on `head` (S13).
2. **Two-layer config & Schema v4 (`schema.py`, `harness.py`, `orders.py`, `client_verbs.py`,
   `thin_client/orderfile.py`, `status.py`, `report.py`, `ui/snapshot.py`):**
   - Add `orders.role_subclusters` and `orders.validation_contract` (schema v4, S2).
   - Add `roles.<role>.allow_subcluster` to `manifest.json` validation (`harness.py`, S1).
   - Add `--role-subcluster <role>=true|false` and `--validation-contract outer_owns_review`
     (Phase 1 accepts `outer_owns_review`; refuses `inner_owns_task_review` with `bad_args`
     "not available yet" until Phase 2 lands).
   - Mirror in `orderfile.py` (`subclusters = {...}`, `validation_contract = "..."`).
3. **Top-down Mode A prompt advertisement (`harness.py`, `vendors/claude.py`, `vendors/agy.py`):**
   - Compose role prompt addendum stating active `validation_contract` (`outer_owns_review`) and
     whether `allow_subcluster` is on/off for that role (S14).
   - Claude adapter: add/remove `"Agent"` in `permissions.deny` based on resolved
     `allow_subcluster`; add `CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS` to `SCRUB_ENV` (S4).
4. **Root identity, child verb restriction, and fan-out caps (`hook.py`, `guards.py`,
   `vendors/agy.py`, `vendors/agy_holder.py`):**
   - Normalize `rootConversationId` -> `session_id` in `agy.py:_hook_answer` (L784) and preserve
     child marker; skip `check_agent` for children (S8).
   - Refuse mutating cluster verbs from child agents (`subagent_verb_refused`, S8) and enforce
     `max_depth = 1` (`subagent_depth_exceeded`) + per-turn/per-session child count caps (S12).
5. **`agy` subagent enablement (`vendors/agy.py`, `vendors/agy_holder.py`,
   `vendors/agy_selftest.py`):**
   - Allow `invoke_subagent`, `define_subagent`, `manage_subagents`, `send_message` in
     `agy.translate()` ONLY when `spec["allow_subcluster"]` is `True` and `workspace` is
     `"inherit"` (or omitted) (S5, S9).
   - Extend `agy_selftest.py` with the cached subcluster probe (`-subcluster.json`) and wire
     `Vendor.verification(..., subcluster=True)` into `supervisor.py:stage_starting` /
     `agy_holder.py:setup` (S10).
6. **Vendor-neutral subagent cost seam (`vendors/__init__.py`, `subagents.py`, `ordercost.py`,
   `report.py`):**
   - Add `Vendor.subagent_cost_mode` (`"separate_jsonl"` for Claude, `"folded_in_parent"` for
     `agy`) so `subagents.Counter` skips non-Claude layouts cleanly without reporting false cost
     gaps (S11).

### Phase 2 — Mode B (`inner_owns_task_review`)
1. Mechanical read-only child receipt recording in `hook.py` (Claude) and `agy_holder.py`
   (`agy`), keyed by `(task_id, head_sha)`.
2. `cluster delivered` optional flags (`--inner-review-sha`, `--inner-review-findings`,
   `--inner-review-summary`) and `prs` columns (schema v5).
3. `queue.py:_review()` receipt verification with `_queue_synced()` reuse and automatic
   fail-closed fallback to outer cold `reviewer`.
4. Final-PR cold integration `reviewer` in `queue.py` `finishing` stage before `ready_for_main`
   (including `final_review_fail` return to `running` and `redrive.py` coverage).

### Phase 3 — Codex (`multi_agent_v2`)
1. Land `src/cluster/vendors/codex.py` over `codex app-server` (`docs/vendors.md` §3).
2. Map `allow_subcluster = true` to `multi_agent_v2` with `max_depth = 1`, `max_threads` cap,
   no `--worktree`, root `thread_id` identity normalization, and `subagent_cost_mode =
   "thread_stream"` writing child usage JSONL for `subagents.Counter`.

## Phase 1 acceptance criteria and test plan

An implementation PR (or cluster order) for Phase 1 is complete when all of the following pass
under `uv run ruff check src tests`, `uv run pyright`, `uv run pytest` (parallel), and
`uv run pytest -n 0 -m serial`:

### Acceptance criteria
1. **Zero regression on existing orders & goldens:**
   - Every existing test in `tests/golden/launch-*.json` and `tests/golden/settings-*.json`
     passes unchanged when `allow_subcluster` and `validation_contract` are omitted.
   - A v3 SQLite store migrates cleanly in place to schema v4 (`tests/test_store.py`), and a
     replay of a push without the new flags preserves its exact `args_hash`.
2. **Two-layer config validation (`tests/test_cli.py`, `tests/test_thin_client.py`,
   `tests/test_harness.py`):**
   - `cluster push --role-subcluster worker=true` and TOML `subclusters = {worker = true}` store
     `orders.role_subclusters`, override bundle defaults, and appear in `status --order`,
     `report --order`, and UI snapshot JSON.
   - Unknown role, non-boolean value, or `--validation-contract inner_owns_task_review` (in
     Phase 1) are refused with exit 2 / `bad_args`.
   - On Claude, `worker` with `allow_subcluster=false` adds `"Agent"` to `permissions.deny`;
     with `true`, `"Agent"` is not denied while `"EnterWorktree"` stays denied;
     `CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS` is scrubbed by `harness.scrub_env`.
3. **`_review_brief` test-dedup fix (`tests/test_queue_review.py`):**
   - When an order has `test_cmd` set and `_ci()` passed on `head`, the spawned reviewer's
     prompt does NOT tell it to run `test_cmd` and explicitly notes tests already passed on that
     SHA.
   - `lead` and `worker` composed prompts include the active `validation_contract`
     (`outer_owns_review`) note.
4. **Child identity, confinement, verb restriction, and caps (`tests/test_hook.py`,
   `tests/test_hook_guard.py`, `tests/test_agy.py`, `tests/test_agy_holder.py`):**
   - `agy.translate()` denies `invoke_subagent` / `define_subagent` / `manage_subagents` /
     `send_message` when `allow_subcluster=false`, allows them with `workspace="inherit"` (or
     omitted) when `true`, and **refuses** `workspace="share"` or `"branch"` in both Gate 1 and
     Gate 2.
   - `run_workflow`, `swarm`, `post_message`, `read_board`, `swarm_wait` stay unconditionally
     refused even when `allow_subcluster=true`.
   - Child hook payload (`agent_id` on Claude, `conversationId != rootConversationId` on `agy`):
     - normalizes to parent `session_id` (no `forged_session`, `touched_paths` recorded),
     - skips `check_agent`,
     - refuses mutating cluster verbs (`cluster delivered`, `cluster ask`, `cluster send`,
       `cluster complete`) with `subagent_verb_refused`,
     - refuses nested `Agent` / `invoke_subagent` (`max_depth = 1`, `subagent_depth_exceeded`),
     - refuses spawns past `max_subagents_per_turn` / `max_subagents_per_session`.
5. **Fake-ACP holder & selftest end-to-end (`tests/fakes/fake_agy.py`,
   `tests/test_agy_holder.py`, `tests/test_agy_selftest.py`, `tests/test_agy_supervisor.py`):**
   - Extend `tests/fakes/fake_agy.py` to simulate `invoke_subagent` emitting child
     `hooks.json` payloads (`rootConversationId` != `conversationId`) + ACP
     `session/request_permission` / `tool_call_update` with `<child_conv>:<id>`.
   - Prove `agy_holder` passes `check()` for an allowed child `run_command`, rejects a guarded
     child call (`git push origin HEAD:main`) without killing the parent on clean refusal, and
     still kills `agy` + pauses the order (`agy_unguarded_tool_call`) if a child call runs
     without Gate 2.
   - Prove `agy_selftest` subcluster verdict caching (`-subcluster.json`): a failed subcluster
     verdict pauses `allow_subcluster=true` `agy` orders (`agy_subcluster_unverified`) while
     single-session `agy` orders still run.
6. **Subagent cost seam (`tests/test_subagents.py`, `tests/test_report_agy_na.py`,
   `tests/test_ordercost.py`):**
   - `subagents.Counter` reads `Vendor.subagent_cost_mode`: counts Claude
     `<stem>/subagents/*.jsonl` as before and skips `agy` (`folded_in_parent`) with no missing
     directory error and no spurious cost gap.
7. **Real-CLI smoke check (manual / post-PR verification before enabling on live `agy` orders):**
   - Run the new `agy_selftest` subcluster probe against the installed `agy` binary to confirm
     live Gate-1 + Gate-2 + `rootConversationId` + aggregated `session/prompt` usage behavior
     (S10) and record the verified `agy` version in `docs/vendors.md` §4.4.
