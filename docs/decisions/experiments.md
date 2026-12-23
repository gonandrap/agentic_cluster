# Decisions: N-Arm A/B Experiments ("Bakeoff")

The decisions in force for parallel N-arm experiments (`cluster exp`), blind cold final-PR
judging (`cluster exp judge` / `cluster judge`), multi-vendor pricing, and per-arm harness
comparison (with a forward-compatible `agentic_venv` / `avenv` seam), by topic.
[design.md](../design.md) stays the source of truth for `CONTRACT = 1` and the merge queue;
[decisions/vendor-agnostic.md](vendor-agnostic.md) for the `Vendor` interface;
[decisions/subclusters.md](subclusters.md) for `allow_subcluster` and `validation_contract`.

---

## 1. Problem, Goal & User Workflow

### Problem

With three registered vendors (`claude`, `agy`, `codex`), per-role model/effort overrides
(Schema v3), per-role subclusters + validation contracts (Schema v4), and multiple harness
bundles, comparing 2+ configurations on a real feature today fails in four ways:

1. **Observed overlap deadlock (`src/cluster/graph.py:516-581`, `src/cluster/queue.py:1629-1638`):**
   Competing orders implementing the same brief in one `project` touch the same files.
   `graph._observe()` creates an observed order-level edge (`arm_B -> arm_A`), blocking Arm B
   in `finishing` forever waiting for Arm A to merge to `main` — deadlocking a bakeoff where
   no arm should merge before all arms finish and are judged.
2. **Base commit & release skew (`src/cluster/clones.py:142-151`, `src/cluster/thin_client/client.py:544-575`):**
   Releasing arms separately lets `origin/<default_branch>` advance between starts and skews
   wall-clock and rate-limit conditions.
3. **Missing USD pricing for non-Claude vendors (`src/cluster/prices.toml`, `src/cluster/prices.py`):**
   `prices.toml` prices only Anthropic Claude models, so `agy` (Gemini) and `codex` (OpenAI)
   orders report `usd_total: null` (`model_unpriced`).
4. **No unified N-arm scorecard or blind final-PR evaluation:**
   Telemetry is scattered across `ordercost`, `telemetry`, `phases`, `questions`, and `events`,
   and there is no neutral, anonymized cold judge ranking all N final PR diffs side by side.

### Goal: Zero-Wasted-Work N-Arm Bakeoffs

Run `N >= 2` competing arms on **real features** in parallel (varying vendor, model, effort,
harness bundle / future `avenv`, `role_models`, `role_efforts`, `role_subclusters`, or
`validation_contract`), compare every operational and quality metric side by side, run an
optional blind cold judge over all N anonymized final diffs, **pick and merge the winner**,
and cleanly cancel/tear down all `N - 1` losing arms.

### End-to-End User Workflow

```
1. Author experiment spec TOML (shared brief + N >= 2 [arms.<name>] profiles)
        │
        ▼
2. cluster exp push bakeoff.toml [--base-sha <sha>] [--release]
   ├─ pins base_sha from origin/<default_branch> once
   ├─ resolves & snapshots each arm's harness (bundle hash + forward-compatible avenv seam)
   └─ atomically creates experiments + experiment_arms + N held orders (experiment_id, base_sha)
        │
        ▼
3. cluster exp release <exp_id> --command-id <id>   (or the thin client loop, once all N arms fit)
   └─ atomically moves all N held arms -> starting; all cut cluster/<id> from base_sha
        │
        ▼
4. All N arms build, review internal PRs, pass CI, open --draft final PRs -> ready_for_main
   (same-experiment arms never block each other via observed overlap; unrelated orders still serialize)
        │
        ▼
5. cluster exp judge <exp_id> [--vendor claude --model opus --effort high] [--seed <n>]
   │                          [--permutations <k>] [--timeout <sec>]
   └─ fresh read-only blind judge at base_sha scores & ranks all N anonymized, shuffled diffs
      (k passes under different label orders with --permutations, then a consensus)
        │
        ▼
6. cluster exp report <exp_id> [--baseline <arm>] [--json | --markdown]   (and cluster ui)
   └─ N-column scorecard: USD, tokens, harness, autonomy, velocity, internal quality, external judge
        │
        ▼
7. cluster exp pick <exp_id> --arm <winner> --command-id <id>
   ├─ marks experiment decided (winner_arm)
   ├─ enqueues mode-A cancel for all N - 1 losing arms (cleanup.py tears down clones/worktrees/branches)
   └─ prints exact gh commands to ready/merge winner PR & close all N - 1 losing draft PRs
        │
        ▼
8. cluster exp summary [--since <window>] [--project <p>] [--json | --markdown]
   └─ across experiments: win rates and medians per profile + harness signature
```

### Experiment Spec TOML (`expfile.py`)

Zero third-party runtime deps (`tomllib`). Reuses `orderfile.py` field names and validation
rules verbatim, supporting arbitrary `N >= 2` arms:

```toml
# bakeoff.toml
exp_id = "bakeoff-2026-12"             # optional; default: exp-<slug>-<8hex>
kind = "feature"                       # feature | work_order | investigation
project = "agentic_cluster"
repo = "owner/agentic_cluster"
default_branch = "main"
title = "A/B Experiments Phase 1"
brief_file = "phase1-brief.md"         # or inline `brief = "..."`
ci_checks = []                         # optional; give ci_checks and/or test_cmd
test_cmd = "uv run pytest"
local_tests = true                     # run test_cmd on the supervisor's machine (default false)
ci_timeout_min = 45

# Shared defaults inherited by every arm unless overridden:
vendor = "agy"
model = "gemini-4-neon"
effort = "high"
bundle = "default@1"
validation_contract = "outer_owns_review"

[arms.baseline]
description = "Single-session agy workers (allow_subcluster=false)"
harness_label = "default@1"
subclusters = { lead = false, worker = false, reviewer = false, integrator = false }

[arms.subcluster]
description = "Worker/integrator subagents enabled (allow_subcluster=true)"
harness_label = "default@1+subcluster"
subclusters = { lead = false, worker = true, reviewer = false, integrator = true }

[arms.alt-harness]
description = "Candidate prompt bundle on Claude Opus"
vendor = "claude"
model = "opus"
bundle = "strict-tdd@2"
harness_label = "strict-tdd@2"
# avenv = "my-env@1"   # reserved forward-compatible seam (refused cleanly in Phase 1; see E15)
```

Each `[arms.<name>]` table may override any execution knob: `vendor`, `model`, `effort`,
`bundle`, `harness_label`, `models` (`role_models`), `efforts` (`role_efforts`),
`subclusters` (`role_subclusters`), `validation_contract`, `description`, and reserved `avenv`.
Everything else is top-level only and shared by every arm, `local_tests` included. Without
`local_tests = true` the queue does not run `test_cmd`, so a spec with no `ci_checks` needs it to
get any CI signal.

---

## 2. Numbered Design Decisions (E1–E15)

### Scope, Spec & Storage

**E1. First-class N-arm experiments (`N >= 2`), reusing `orders.PushArgs` verbatim.**
An experiment defines one shared requirement (`kind`, `project`, `repo`, `default_branch`,
`title`, `brief`, `ci_checks`, `test_cmd`, `local_tests`, `ci_timeout_min`, optional
`depends_on`) and `N >= 2` uniquely named arms (`^[a-z0-9][a-z0-9._-]{0,31}$`). Declaration
order is preserved in `experiment_arms.arm_order` (`0, 1, ..., N-1`), with arm `0` serving as the default delta
baseline unless `--baseline <arm>` is passed. Every arm compiles to one standard
`orders.PushArgs` (`order_id = "<exp_id>--<arm_name>"`, `title = "<title> [<arm_name>]"`) and
runs through `orders._invalid`, `orders._invalid_against_bundle`, `orders._against_store`,
and `resolve_arm_harness` inside one `BEGIN IMMEDIATE` transaction. If any arm fails
validation, the entire `exp push` is refused atomically (zero half-created experiments).
Nothing in the schema, CLI, judge, scorecard, or UI hardcodes `N = 2`.

**E2. `CONTRACT` stays 1; Schema v5 adds `experiments`, `experiment_arms`,
`experiment_judgements`, `orders.experiment_id`, and `orders.base_sha`.**
Mirroring V2, V3, V5, and S2:
- `CONTRACT = 1` stays unchanged; all new fields and keys are additive and optional.
- `orders.experiment_id` (`TEXT`, NULL for non-experiment orders) and `orders.base_sha`
  (`TEXT`, NULL for floating `origin/<default_branch>`) are added via `ALTER TABLE` in `V5`.
- `PushArgs.hashed()` omits `experiment_id` and `base_sha` when `None`, so all existing
  pushes replay with byte-identical `args_hash`.
- Read-only readers (`status.py`, `report.py`, `graph.py`, `ui/snapshot.py`) check
  `"experiment_id" in row.keys()` and table existence in `sqlite_master`, remaining safe on
  unmigrated v4 stores.
- Schema rollback follows V7 (`cluster upgrade --wait-quiet` / `--allow-schema-change`).

**E3. Pinned `base_sha` at experiment creation; `mainsync` kept for mergeability.**
At `cluster exp push`, `base_sha` is pinned once as a 40-char lowercase hex SHA — either
explicitly (`--base-sha <sha>`) or resolved via `git ls-remote <source> refs/heads/<default_branch>`
before opening the write transaction.
- In `clones.py:setup_clone()` / `_ensure_cluster_branch()`, when `order["base_sha"]` is set:
  1. Verify `base_sha` resolves to a commit in the clone (`git rev-parse -q --verify <base_sha>^{commit}`;
     if absent after default clone, `git fetch -q origin <base_sha>`).
  2. Run `tracked_settings(clone, base_sha)` before pushing.
  3. Push `<base_sha>:refs/heads/cluster/<cluster_id>` via `prepush.supervisor_push` instead
     of `refs/remotes/origin/<default_branch>`.
- **Interaction with `mainsync` in `finishing`:** `queue._finish()` (`src/cluster/queue.py:1648`)
  still runs `mainsync.sync_main(ctx, force=True)` so every final PR is green against current
  `<default_branch>` and immediately mergeable when picked. To ensure unrelated commits landed
  on `<default_branch>` mid-experiment never pollute an arm's diff during blind judging, the
  judge diffs each arm against `git merge-base <arm_base> <arm_head>` where `<arm_base>` is
  `order["synced_main_sha"]` (falling back to `base_sha`), and flags `main_moved: bool` in
  `test_proof.json` and the scorecard whenever `synced_main_sha != base_sha`.

**E4. Same-experiment observed overlap exclusion (`overlap.py` & `graph.py`).**
To prevent any pair among the N arms from deadlocking in `finishing`:
- Add `experiment_id: str | None = None` to `overlap.Candidate` (`src/cluster/overlap.py:228`).
- Populate `experiment_id` in `graph._candidates()` (`src/cluster/graph.py:523-539`) from
  `o.experiment_id` (falling back to `None` on v4 stores).
- In `overlap.pairs()` (`src/cluster/overlap.py:281-283`), update `eligible(x, y)`:
  ```python
  def eligible(x: str, y: str) -> bool:
      a, b = by_id[x], by_id[y]
      if a.order_id == b.order_id:
          return not (a.integrated or b.integrated)
      if a.experiment_id is not None and a.experiment_id == b.experiment_id:
          return False
      return True
  ```
- **Invariants preserved:**
  - Within-arm task-to-task overlap (`a.order_id == b.order_id`) is unchanged.
  - Cross-order overlap against unrelated orders (other experiments or non-experiment orders
    in the same project) is unchanged (`a.experiment_id != b.experiment_id`).
  - `EVERYTHING` (`> max_paths()`) still never links sibling arms of the same experiment.
  - Declared `depends_on` edges on the experiment apply identically to every arm.

**E5. Experiment and Judgement state machines via CAS (`machines.py`, `events.py`).**
Two new `Machine` instances in `machines.py`, all moves guarded by compare-and-set inside
`db.write()`:
- `EXPERIMENT`:
  - `held -> (running, cancelled)`
  - `running -> (judging, decided, cancelled)`
  - `judging -> (running, decided, cancelled)`
  - `decided -> ()`, `cancelled -> ()`
- `JUDGEMENT`:
  - `pending -> (running, failed)`
  - `running -> (completed, failed)`
  - `completed -> ()`, `failed -> ()`
- New event types in `events.TYPES` (`src/cluster/events.py:21`):
  `"experiment_created"`, `"experiment_state"`, `"experiment_judged"`, `"experiment_decided"`.

### Concurrency, Release & Draft Final PRs

**E6. Atomic multi-arm release and `max_ready` accounting.**
- **Explicit verb:** `cluster exp release <exp_id> --command-id <id>` atomically
  verifies all N arms are `held` (or replays idempotently), moves `experiments.state`
  `held -> running` (`released_at = ts`), and moves all N arm orders `held -> starting`
  (`released_at = ts`) in **one** `BEGIN IMMEDIATE` transaction. It does not look at the cap.
- **Thin client loop (`thin_client/client.py` `release()`, rules in
  `thin_client/release_units.py`):** held orders sharing an `experiment_id` are one release unit
  of N arms, queued at its earliest arm.
  - `live + N <= cap`: the loop runs `cluster exp release` once for all N arms.
  - `N <= cap` but fewer than N slots are free: the experiment waits, and nothing behind it is
    released, so its slots are not taken.
  - `N > cap`: the loop never releases it. It passes it over, later units go on, and `held_why`
    says `experiment <exp_id> needs <N> slots (cap = <cap>)`. Raise `cap`, or run
    `cluster exp release`.
  - An arm, or the experiment itself, has already left `held`: `exp release` refuses it
    for good, so the loop passes it over. Its remaining held arms carry
    `held_why.stranded: true` until each is released alone or cancelled.
  - **Experiment-aware `max_ready`:** all `ready_for_main` arms of one `experiment_id` count
    as **1** pending merge against `max_ready` (only one arm will ever merge).
- `whyheld.py` explains held arms in `status` and `inbox` with the same rules.

**E7. Draft final PRs for experiment arms (Phase 1).**
In `queue.py:_main_pr()` (`src/cluster/queue.py:1596`), when `order["experiment_id"]` is
non-null:
- Pass `"--draft"` to `gh pr create` so no arm is accidentally merged before all N arms
  finish and judging completes.
- Prepend an experiment metadata header in `_main_pr_text()`:
  `Experiment: <exp_id> | Arm: <arm_name> | Harness: <harness_label> | Base SHA: <short_sha>`.
- **No required `--label` on `gh pr create`:** `gh pr create --label ...` fails with `GhError`
  if the label does not exist on GitHub. Labels are omitted from `pr create` so `_main_pr()`
  never fails on repos without pre-created labels.

### Pricing & N-Arm Side-by-Side Scorecard

**E8. Multi-vendor `prices.toml` + `[meta] merge = true` user overlay (`prices.py`, `prices.toml`).**
Two clean upgrades to `prices.py` + `prices.toml`:
1. **Optional cache-write columns:** `prices.py:59-61` currently requires all 5 keys
   (`input`, `output`, `cache_read`, `cache_write_5m`, `cache_write_1h`). For implicit-cache
   vendors (`agy` Gemini, `codex` OpenAI; `explicit_cache_write = False`), `cache_write` is
   always 0. Require `input`, `output`, `cache_read`; default omitted `cache_write_5m` and
   `cache_write_1h` to `0.0`. `model_cost()` still returns `None` (`cache_write_unsplit`)
   whenever `counts["cache_write"] > 0` lacks a 5m/1h split, keeping Anthropic behavior exact.
2. **Overlay merge mode:** `$CLUSTER_HOME/prices.toml` keeps whole-table replacement by
   default (100% backwards-compatible with existing tests and `docs/design.md`), AND supports
   `[meta] merge = true` to overlay/override individual `[models.*]` entries on top of the
   shipped `prices.toml`.
3. **Shipped GA list prices + preview yardstick:** Add dated, cited first-party list prices
   for GA Google Gemini (`gemini-2.5-pro`: `$1.25` input / `$10.00` output / `$0.3125` cache
   read per 1M; `gemini-2.5-flash`) and GA OpenAI (`gpt-5.4`, `gpt-5.3-codex`, `gpt-5.2-codex`,
   `gpt-5-codex`, `o3`, `o4-mini`) models alongside Anthropic Claude. Preview/internal models
   without published API list prices (e.g., `gemini-4-neon`, `gemini-4-carbon`) stay omitted
   from the shipped file ("never a guess", `prices.toml:14`); users can price them cleanly via
   `$CLUSTER_HOME/prices.toml` with `merge = true` (default documented yardstick for
   `gemini-4-neon`: Gemini 2.5 Pro list rates — `$1.25` input, `$10.00` output, `$0.3125`
   cache read per 1M).
4. **Display (`report.py` & `exp_report.py`):** Once priced, `ordercost.order_cost()` already
   produces real `usd_total` and `usd_by_role` for `agy` and `codex` sessions. Always display
   `usd_total` when non-null even when `per_call = False`, label call counts as `turns` for
   `PER_TURN_USAGE` vendors (`agy`, `codex`), and note `subagents_folded: true` for `agy`.

**E9. Comprehensive N-arm side-by-side scorecard grounded strictly in `cluster.db`.**
`cluster exp report <exp_id> [--baseline <arm>] [--json | --markdown]` computes one normalized
scorecard per arm in a single `db.read()` snapshot (plus read-only `leadview.client_state()`
and `prices.load()`). Missing values are `null` / `-`, never guessed. Text and Markdown
renderers orient **metrics as rows and the N arms as columns** (scaling cleanly for `N = 2, 3,
4, ...`), with optional per-arm deltas against the baseline arm (`--baseline <arm>`, default
arm `0`).

`cluster exp summary` reads the same per-arm entries across experiments (section 4, Phase 2).

| Section | Metrics (per arm) | Grounded Source |
|---|---|---|
| **0. Profile & Harness** | `vendor`, `model`, `effort`, `harness_label`, `bundle_name@version`, `bundle_hash[:12]`, `role_subclusters`, `validation_contract`, `state`, `main_pr`, `main_moved` | `experiment_arms.profile_json`, `harness_spec_json`, `orders` |
| **1. Cost & Tokens** | `usd_total`, `usd_cluster`, `usd_by_role` (`lead`, `workers`, `reviewers`, `integrator`, `client_lead`), `usd_complete`, `estimated`, `known_gaps`, `tokens_by_class` (`input`, `cache_read`, `cache_write`, `output`), `cache_hit_rate`, `calls_or_turns` (`usage_unit: "api_calls" \| "turns"`), `subagents_folded` | `ordercost.order_cost()`, `vendors.per_call_usage()`, `subagents.is_folded()` |
| **2. Autonomy & Clarifications** | `human_escalations` (`questions` reaching `owner = 'client'` or `answered_by = 'client'`), `human_wait_s` (sum of client wait spans), `internal_questions` (worker→lead answered without client), `stalls` (`stalled` event count + `stalled_s` / `blocked_s`), `turn_recoveries` (`turn_recovery` events), `guard_refusals` (`guard_refused` total + by rule), `pauses` (`count`, `paused_usage_limit_s`, `paused_other_s`) | `questions`, `events`, `ordercost.pause_spans()`, `phases` |
| **3. Velocity & Turns** | `wall_s`, `working_s`, all 8 net `phases` buckets (`held`, `work` + `active_s`, `review`, `review_repair`, `ci_repair`, `finishing`, `waiting_on_orders`, `waiting_for_merge`), `sessions_total` & by role, `resumes`, `respawns`, `tasks` (`created`, `integrated`, `failed`, `cancelled`, `reopened`) | `phases.partition()`, `sessions`, `tasks`, `events` (`session`, `reopen`) |
| **4. Internal Quality** | `internal_prs`, `review_rounds`, `first_pass_rate` (`first_pass_prs / reviewed_prs`), `internal_findings` (sum of `findings` across applied `review` commands on internal PRs), `ci_red_repairs` (task PRs + final PR), `review_redrives`, `final_diff_stat` (`files_changed`, `insertions`, `deletions`) | `telemetry.order_telemetry()`, `commands` (`verb = 'review'`), `experiment_arms.diff_stat_json` |
| **5. External Final-PR Review (Blind Judge)** | Per-arm rubric (`correctness`, `completeness`, `architecture`, `tests`, `diff_hygiene` 1–5 + mean), `external_bugs` (`total`, `blocker`, `major`, `minor` + full file/line list), `rank` (`1..N`), `winner`, `rationale`, `judge_vendor` / `judge_model` / `label_map` | `experiment_judgements` (latest completed + full list in `--json`) |

### Blind Cold Judge Architecture (Sync CLI Runner, N-Arm)

**E10. Blind judge confinement: sync CLI runner reusing `reviewer` role in an isolated
`base_sha` checkout.**
To preserve S1 (4 fixed bundle roles, byte-identical golden files) and avoid changing
`supervisor.STAGES`, `cluster exp judge <exp_id> [--vendor ...] [--model ...]
[--effort ...] [--seed <n>] [--permutations <k>] [--timeout <sec>]` runs synchronously in the
CLI process and spawns one fresh session per pass (one pass by default) with
**`role = "reviewer"`** (`READ_ONLY_ROLES`, `allow_subcluster = False`) across all N arms:
- **Workspace layout:** `$CLUSTER_HOME/experiments/<exp_id>/judge/<judgement_id>/`
  - `tree/` — clean detached git checkout at `base_sha` with **`git remote remove origin`**
    and all non-`HEAD` refs deleted. Contains **zero** arm branches, arm commits, or PR data.
  - `inputs/` — read-only anonymized artifacts built before spawn:
    - `brief.md` — shared experiment brief (zero arm names).
    - `arm_A.patch`, `arm_B.patch`, ..., `arm_<L>.patch` — pure unified diff
      (`git diff <arm_base>..<arm_head>`) for each anonymized label `L` (`A..Z`, or `A1..`
      when `N > 26`), stripped of commit hashes, branch names, and author metadata.
    - `arm_A.stat`, ..., `arm_<L>.stat` — `git diff --stat <arm_base>..<arm_head>`.
    - `test_proof.json` — per anonymized label: `{ci_state, test_state, checks_passed,
      main_moved}` — **zero** order IDs, cluster IDs, PR numbers/URLs, vendor/model names, or
      harness labels.
    - `manifest.json` — per anonymized label: `{files_changed, insertions, deletions,
      patch_bytes, patch_file, stat_file}` so for `N > 2` (or large diffs exceeding
      `MAX_INLINE_DIFF_BYTES = 256 * 1024` total / `128 * 1024` per arm) the initial prompt
      stays lean and points the judge to inspect `inputs/arm_<L>.patch` on disk via `Read` /
      `read_file` without truncation of ground truth!
  - **Randomization:** Arm names are shuffled with CSPRNG (or deterministic `--seed`; passes
    after the first of a panel also avoid label orders already used) into
    `label_map_json` (`{"A": "<arm_k>", "B": "<arm_j>", ...}`) stored only in SQLite
    (`experiment_judgements.label_map_json`), unreadable by the judge.
- **Guard confinement:**
  - `ctx.own = (tree/, inputs/)`; `role = "reviewer"` enforces `role_no_edit` and
    `role_no_pr_write`.
  - Every other path under `$CLUSTER_HOME` (including `clusters/`, `cluster.db`, vendor dirs,
    other judge runs) is refused by `guards.py` (`cluster_home`, `vendor_dir`, `transcripts`).
  - `origin` is removed and `gh` PR reads are unnecessary (and refused/unauthenticated in the
    judge tree), preventing deanonymization via GitHub.
  - On completion or timeout, the runner counts the judge's transcript, stops/removes the
    judge session, and removes `tree/` (keeping DB judgement row and metadata).

**E11. `verb_calls`-authenticated `cluster judge` verb with N-arm rubric & strict ranking.**
- Add `"judge": ("reviewer",)` to `roleverbs.VERB_ROLES` (`src/cluster/roleverbs.py:9`) and
  add `"judge"` to `guards.CHILD_REFUSED_VERBS`.
- Register `cluster judge <judgement_id> --scores-file <path> | --scores-json '<json>'` in
  `cli.py` + `session_verbs.py`.
- Authentication & validation (exact mirror of `delivery.py:140`):
  1. `session_verbs.authenticate()` resolves `caller` from `verb_calls` (`role == "reviewer"`).
  2. Verify `experiment_judgements.session_id == caller.session_id` and `state == "running"`,
     else `role_refused` / `state_changed`.
  3. Strictly validate JSON payload before committing:
     ```json
     {
       "arms": {
         "A": {
           "scores": {
             "correctness": 5,
             "completeness": 4,
             "architecture": 4,
             "tests": 5,
             "diff_hygiene": 4
           },
           "external_bugs": [
             {
               "severity": "major",
               "file": "src/cluster/graph.py",
               "line": 534,
               "description": "Missing NULL guard when reading experiment_id on v4 store."
             }
           ],
           "summary": "Clean implementation; one v4 fallback edge case."
         },
         "B": { "...": "..." },
         "C": { "...": "..." }
       },
       "ranking": ["A", "C", "B"],
       "winner": "A",
       "rationale": "Arm A has zero blockers and the tightest diff; Arm C beats B on tests."
     }
     ```
     - `arms` keys must match `set(label_map.keys())` exactly (all N labels, no extras).
     - All 5 rubric keys required, integers in `1..5`.
     - Every bug entry requires `severity in ("blocker", "major", "minor")`, non-empty `file`,
       `line` (positive int or `null`), non-empty `description`.
     - `ranking` must be a strict permutation of all N anonymized labels (`len == N`, exact
       set match).
     - `winner` must be `ranking[0]` or `"tie"`.
  4. Inside `db.write()`: map all anonymized labels back to real arm names (storing
     `ranking_json`, `winner_arm`, de-anonymized `scores_json`, and verbatim `raw_json`),
     move judgement `running -> completed`, emit `experiment_judged`, and return
     `{"ok": True, "judgement_id": ..., "next": "end your turn"}`.
- Multiple judgements per experiment are supported (different neutral models or swapped seeds);
  `--permutations <k>` runs several in one call and aggregates them (section 4, Phase 2).

**E12. Judge cost isolation.**
The judge's `sessions` row uses `order_id = exp_id` (distinct from every arm's `order_id`).
- Arm `ordercost.order_cost()` and `telemetry.order_telemetry()` query `WHERE order_id = <arm_order_id>`,
  so judge spend never contaminates any arm's cost or token counts.
- `cluster exp report` reads judge session usage separately and reports `judgements[].cost_usd`
  and `judgements[].usage`.

### Winner Selection, Cleanup, UI & Per-Arm Harness / `avenv` Seam

**E13. Winner selection & N-1 losing-arm teardown (`cluster exp pick`) — preserving
`design.md:190`.**
`cluster exp pick <exp_id> --arm <name> --command-id <id>` (mode S, idempotent):
1. Validates experiment is in `running` or `judging` and `<name>` is an arm of `<exp_id>`
   whose order is `ready_for_main` or `merged` (refusing non-ready arms unless `--force`).
2. In one `BEGIN IMMEDIATE` transaction:
   - Moves experiment `-> decided` (`winner_arm = <name>`, `decided_at = ts`).
   - Emits `experiment_decided` (`exp_id`, `winner_arm`, `winner_order_id`, `cancelled_arms`).
   - For every one of the `N - 1` losing arms whose order is non-terminal, enqueues a standard
     mode-A `cancel` command (`command_id = f"exp-pick-cancel-{exp_id}-{arm_name}"`) via
     `client_commands.record()`.
3. The supervisor's `stage_commands` + `stage_cleanup` (`src/cluster/cleanup.py`) stops losing
   sessions, closes internal PRs based on `cluster/<id>`, deletes remote & local branches,
   removes worktrees, untrusts and deletes losing clones.
4. **Supervisor non-close invariant (`design.md:190`, `ghcmd.py:227`):** Neither `exp pick` nor
   the supervisor ever closes or merges a PR targeting `<default_branch>`. `exp pick` returns
   exact copy-pasteable `gh` commands in `next_actions`:
   - `gh pr ready <winner_pr> --repo <repo>` (un-draft winner)
   - `gh pr merge <winner_pr> --repo <repo>` (after the owner's review)
   - For each of the `N - 1` losing final PRs:
     `gh pr close <loser_pr> --repo <repo> --comment "Superseded by #<winner_pr> (experiment <exp_id>)"`
5. `cluster exp cancel <exp_id> --command-id <id>` transitions the experiment `-> cancelled`
   and enqueues mode-A `cancel` for all N non-terminal arms.

**E14. Read-only UI integration (`ui/snapshot.py` & `ui/page.html`).**
Preserving every `cluster ui` security invariant (loopback GET-only, strict CSP, zero new HTTP
routes, explicit field allowlist — never briefs, prompts, transcripts, raw review notes, or
filesystem paths):
- Add top-level additive key `"experiments": [...]` to `/api/status` (`[]` on v4 stores).
- Each experiment entry exposes only allowlisted fields:
  - `exp_id`, `project`, `repo`, `title` (clipped), `state`, `base_sha` (12-char),
    `winner_arm`, `created_at`, `decided_at`, `arm_count`
  - `arms` (ordered by `arm_order`, arbitrary `N >= 2`): `{arm_name, order_id, state, vendor,
    model, effort, harness_label, bundle_ref, bundle_hash_short, role_subclusters,
    validation_contract, main_pr, main_pr_url (via safe_url), usd_total, usd_complete,
    working_s, phases_net, internal_prs, review_rounds, first_pass_rate, internal_findings,
    ci_red_repairs, human_escalations, stalls, guard_refusals, judge_rank, judge_mean_score,
    external_bugs_total, external_bugs_blocker}`
  - `latest_judgement`: `{judgement_id, state, judge_vendor, judge_model, winner_arm, ranking,
    rationale (clipped <= 300 chars), created_at}`
- In `page.html`, render an **Experiments** section using existing `.cluster`, `.scroll`,
  `table`, `.badge`, `prLink`, and `code.cmd` primitives supporting arbitrary N-arm tables
  with rank badges (`#1..#N`), winner highlights, and harness labels.

**E15. First-class per-arm harness comparison & forward-compatible `agentic_venv` (`avenv`)
seam.**
*(Note: `https://github.com/gonandrap/agentic_venv` is currently private / not publicly
indexed, so this seam models harness-environment identity abstractly without coupling to
unreleased private internals.)*
- **Per-arm harness testing in Phase 1:** Every `[arms.<name>]` can specify its own
  `bundle = "<name>@<version>"` and optional `harness_label = "<tag>"` so users can bake off
  different system prompts, tool denials, rotation thresholds, or role configs side by side on
  the exact same vendor/model/brief.
- **Content-addressed harness snapshot at `exp push`:** Introduce a single provider boundary
  `resolve_arm_harness(cluster_home: Path, arm: ArmSpec) -> ResolvedHarness` (backed by a
  `HarnessProvider` Protocol) that resolves the arm's harness input before inserting rows:
  ```python
  @dataclass(frozen=True)
  class ResolvedHarness:
      kind: str              # "bundle" (Phase 1) | "avenv" (future)
      label: str             # arm.harness_label or "<bundle_name>@<bundle_version>"
      bundle_ref: str        # passed to orders.PushArgs.bundle (e.g. "default@1")
      bundle_name: str       # manifest["name"]
      bundle_version: str    # manifest["version"]
      bundle_hash: str       # sha256 over canonical manifest.json + sorted agents/*.md bytes
      source: dict[str, Any] # provider provenance (no raw absolute host paths in UI)
  ```
  The serialized JSON is stored immutably in `experiment_arms.harness_spec_json`. Even if a
  bundle is later replaced or reinstalled, historical scorecards still report the exact
  `bundle_name@version` and `bundle_hash[:12]` that produced each arm.
- **Forward-compatible `avenv` seam (zero schema migration / zero breaking CLI changes):**
  - `expfile.py` reserves `avenv` in `ARM_KEYS` (accepting a string ref or inline table in
    future phases, mutually exclusive with `bundle` when both are explicitly given).
  - In Phase 1, passing `avenv` is refused cleanly at validation with `bad_args`:
    `"avenv input is not available yet; use bundle = '<name>@<version>'"` (exact same
    fail-closed pattern as `UNAVAILABLE_VALIDATION_CONTRACTS` in `harness.py:385` and
    `vendors.KNOWN` in `vendors/__init__.py`).
  - When `agentic_cluster` migrates from explicit `--bundle` to accepting an `avenv` directly,
    adding an `AvenvHarnessProvider` behind `resolve_arm_harness()` populates the exact same
    `experiment_arms.harness_spec_json` (`kind = "avenv"`, `bundle_hash = <avenv lock/content
    hash>`, `source = {"avenv_ref": ..., ...}`) — requiring **zero** SQLite schema migration,
    **zero** scorecard schema changes, and **zero** UI changes.

---

## 3. Schema v5 DDL & Module Map

### Schema v5 (`src/cluster/schema.py`)

```sql
-- V5 migration statements (SCHEMA_VERSION = 5)
ALTER TABLE orders ADD COLUMN experiment_id TEXT;
ALTER TABLE orders ADD COLUMN base_sha TEXT;

CREATE INDEX orders_experiment ON orders (experiment_id);

CREATE TABLE experiments (
    exp_id          TEXT PRIMARY KEY,
    project         TEXT NOT NULL,
    repo            TEXT NOT NULL,
    default_branch  TEXT NOT NULL,
    title           TEXT NOT NULL,
    brief           TEXT NOT NULL,
    base_sha        TEXT NOT NULL,
    state           TEXT NOT NULL,       -- held | running | judging | decided | cancelled
    winner_arm      TEXT,
    spec_hash       TEXT NOT NULL,
    created_at      REAL NOT NULL,
    released_at     REAL,
    decided_at      REAL,
    updated_at      REAL NOT NULL
);
CREATE INDEX experiments_project_state ON experiments (project, state, created_at);

CREATE TABLE experiment_arms (
    exp_id            TEXT NOT NULL,
    arm_name          TEXT NOT NULL,
    arm_order         INTEGER NOT NULL DEFAULT 0,
    order_id          TEXT NOT NULL UNIQUE,
    description       TEXT,
    profile_json      TEXT NOT NULL,     -- normalized per-arm overrides snapshot
    harness_spec_json TEXT NOT NULL,     -- ResolvedHarness JSON (kind, label, bundle_name, version, hash, source)
    diff_stat_json    TEXT,              -- cached {files_changed, insertions, deletions, head_sha} before cleanup
    created_at        REAL NOT NULL,
    PRIMARY KEY (exp_id, arm_name)
);

CREATE TABLE experiment_judgements (
    judgement_id    TEXT PRIMARY KEY,
    exp_id          TEXT NOT NULL,
    session_id      TEXT,
    judge_vendor    TEXT NOT NULL,
    judge_model     TEXT,
    judge_effort    TEXT,
    seed            INTEGER NOT NULL,
    label_map_json  TEXT NOT NULL,       -- JSON {"A": "<arm_name>", "B": "<arm_name>", ...}
    state           TEXT NOT NULL,       -- pending | running | completed | failed
    winner_arm      TEXT,                -- mapped arm name or "tie"
    ranking_json    TEXT,                -- mapped strict rank order ["arm_1", "arm_2", ..., "arm_N"]
    scores_json     TEXT,                -- mapped rubric + external_bugs + rationale
    raw_json        TEXT,                -- exact anonymized payload submitted by judge
    error           TEXT,
    created_at      REAL NOT NULL,
    completed_at    REAL
);
CREATE INDEX experiment_judgements_exp ON experiment_judgements (exp_id, created_at);
```

### ID Prefixes (`src/cluster/ids.py`)

Add `"experiment": "exp-"`, `"judgement": "j-"` to `ids.PREFIXES`.

### Module Map

| File | Change |
|---|---|
| `src/cluster/schema.py` | Bump `SCHEMA_VERSION = 5`, add `V5` migration |
| `src/cluster/ids.py` | Add `experiment` (`exp-`), `judgement` (`j-`) prefixes |
| `src/cluster/machines.py` | Add `EXPERIMENT`, `JUDGEMENT` machines + `move_experiment`, `move_judgement` |
| `src/cluster/events.py` | Add `experiment_created`, `experiment_state`, `experiment_judged`, `experiment_decided` |
| `src/cluster/orders.py` | Optional `experiment_id`, `base_sha` on `PushArgs` & `_insert()` (omitted from `hashed()` when `None`) |
| `src/cluster/clones.py` | Cut `cluster/<id>` from `order["base_sha"]` when set (fetch + `tracked_settings` check) |
| `src/cluster/overlap.py` | `Candidate.experiment_id` + skip cross-order pair when same non-null `experiment_id` |
| `src/cluster/graph.py` | Pass `o.experiment_id` in `_candidates()` (v4-safe) |
| `src/cluster/queue.py` | In `_main_pr()` / `_main_pr_text()`: pass `--draft` and prepend experiment header when `order["experiment_id"]` is non-null |
| `src/cluster/prices.py` + `prices.toml` | Optional `cache_write_5m`/`1h` (default `0.0`), `[meta] merge = true` overlay, shipped GA Gemini & OpenAI list prices |
| `src/cluster/expfile.py` *(new)* | Parse & validate N-arm experiment TOML/JSON spec (`brief`/`brief_file` + `[arms.<name>]` + `harness_label` + reserved `avenv` refusal) |
| `src/cluster/experiments.py` *(new)* | `HarnessProvider` / `resolve_arm_harness()` (`bundle_hash`), `push`, `release`, `status`, `pick`, `cancel`, `exp_verb` CLI dispatcher |
| `src/cluster/exp_report.py` *(new)* | N-arm side-by-side scorecard aggregation + CLI text / JSON / Markdown renderers + baseline deltas |
| `src/cluster/exp_judge.py` *(new)* | Clean detached `base_sha` checkout, N-arm anonymized shuffled diff bundle + size guard (`manifest.json`), sync `reviewer`-confined runner, `submit_judgement()` |
| `src/cluster/roleverbs.py` | Add `"judge": ("reviewer",)` to `VERB_ROLES` |
| `src/cluster/guards.py` | Add `"judge"` to `CHILD_REFUSED_VERBS`; allow judge `inputs/` in `ctx.own` |
| `src/cluster/session_verbs.py` | Wire `cluster judge <judgement_id> --scores-file/--scores-json` |
| `src/cluster/cli.py` | Register `exp` (Client verb) and `judge` (Worker/reviewer verb) |
| `src/cluster/ui/snapshot.py` + `page.html` | Allowlisted N-arm `experiments` snapshot + read-only comparison table |
| *(Phase 2)* `src/cluster/expfile.py`, `experiments.py` | Top-level `local_tests`, forwarded to every arm's order; `exp summary` dispatch |
| *(Phase 2)* `src/cluster/exp_report.py` | `parse_since()`, `build_summary()`, `render_summary_text()`, `render_summary_markdown()` |
| *(Phase 2)* `src/cluster/exp_judge.py` | `run_judge_panel()`, `aggregate_panel()`, `render_judge_panel()` |
| *(Phase 2)* `src/cluster/thin_client/release_units.py` *(new)* | Release units, `max_ready` slots and the wording shared by the loop and `whyheld.py` |
| *(Phase 2)* `src/cluster/thin_client/client.py`, `transport.py` | Atomic multi-arm release + experiment-aware `max_ready`; the `exp` subcommand goes before the options |
| *(Phase 2)* `src/cluster/whyheld.py` | `held_why` per experiment, `stranded` |

---

## 4. Phased Implementation Plan

### Phase 1 — MVP (Complete N-Arm Bakeoff + Draft PRs + Sync Blind Judge + Harness Seam)

1. **Schema v5 & Order Columns (`schema.py`, `ids.py`, `machines.py`, `events.py`, `orders.py`, `status.py`):**
   - Add `V5` migration (`experiments`, `experiment_arms`, `experiment_judgements`,
     `orders.experiment_id`, `orders.base_sha`).
   - Preserve `args_hash` when `experiment_id`/`base_sha` are `None` and v4 read-only fallback.
2. **Fairness Isolation & Draft Final PRs (`overlap.py`, `graph.py`, `clones.py`, `queue.py`):**
   - Exclude same-`experiment_id` arm pairs from observed overlap edges.
   - Cut `cluster/<id>` from `orders.base_sha` in `clones.setup_clone()`.
   - Open experiment final PRs as `--draft` with experiment/arm/harness header in `queue._main_pr()`.
3. **Multi-Vendor Pricing (`prices.py`, `prices.toml`, `report.py`):**
   - Optional `cache_write_5m`/`1h` (default `0.0`); `[meta] merge = true` overlay in
     `$CLUSTER_HOME/prices.toml`; ship GA Gemini (including Gemini 2.5 Pro `$1.25/$10.00/$0.3125`)
     and OpenAI list prices.
4. **Per-Arm Harness Snapshotting & `avenv` Seam (`expfile.py`, `experiments.py`):**
   - `HarnessProvider` + `resolve_arm_harness()` computing deterministic `bundle_hash` stored
     in `experiment_arms.harness_spec_json`.
   - Reserve `avenv` key in `[arms.<name>]`, refusing cleanly with `bad_args`
     (`"avenv input is not available yet"`).
5. **N-Arm Lifecycle CLI (`expfile.py`, `experiments.py`, `cli.py`):**
   - `cluster exp push <spec.toml> [--base-sha <sha>] [--release]`
   - `cluster exp release <exp_id> --command-id <id>`
   - `cluster exp status [<exp_id>] [--project <p>] [--json]`
   - `cluster exp pick <exp_id> --arm <name> --command-id <id>` (cancels all `N - 1` losers)
   - `cluster exp cancel <exp_id> --command-id <id>` (cancels all N arms)
6. **N-Arm Side-by-Side Scorecard (`exp_report.py`):**
   - `cluster exp report <exp_id> [--baseline <arm>] [--json | --markdown]` with all 6
     sections (Profile/Harness, Cost/Tokens, Autonomy, Velocity, Internal Quality, External
     Judge) + deltas against baseline.
7. **Sync N-Arm Blind Cold Judge (`exp_judge.py`, `roleverbs.py`, `guards.py`, `session_verbs.py`, `cli.py`):**
   - `cluster exp judge <exp_id> [--vendor ...] [--model ...] [--effort ...] [--seed <n>]`
   - `cluster judge <judgement_id> --scores-file <path> | --scores-json <json>`
   - Isolated `base_sha` checkout (`origin` removed, zero arm refs), shuffled labels `A..N`,
     `inputs/manifest.json` size guard, 5-dim 1–5 rubric + `external_bugs` + strict N-arm
     `ranking` + `winner`, judge cost isolated via `order_id = exp_id`.
8. **Read-Only UI Experiments View (`ui/snapshot.py`, `ui/page.html`):**
   - Allowlisted `experiments` key in `/api/status` and responsive N-arm table in `page.html`.

### Phase 1 Acceptance Criteria & Verification

All four local checks must pass with zero regressions:
```bash
uv run ruff check src tests
uv run pyright
uv run pytest
uv run pytest -n 0 -m serial
```

Required test coverage:
- **`tests/test_store.py`:** v4 -> v5 in-place migration; `args_hash` unchanged for
  non-experiment pushes; v4 read-only fallback in `status`, `report`, `ui/snapshot`, `graph`.
- **`tests/test_graph.py` / `tests/test_overlap.py`:** 2-arm and 3-arm experiments touching
  identical files (and `EVERYTHING`) create **zero** cross-arm observed edges; intra-arm task
  overlap and cross-order overlap against unrelated orders still create edges.
- **`tests/test_clones.py`:** `setup_clone` with `orders.base_sha` cuts `cluster/<id>` at
  `base_sha` even after `origin/main` moves; rejects invalid/missing `base_sha`.
- **`tests/test_queue_finish.py` (or `test_queue.py`):** `_main_pr()` passes `--draft` and
  includes experiment banner when `order["experiment_id"]` is set; unchanged for normal orders.
- **`tests/test_prices.py`:** Omitted `cache_write_5m`/`1h` defaults to `0.0`; `$CLUSTER_HOME/prices.toml`
  default replace vs `merge = true` overlay; `ordercost.order_cost()` returns non-null
  `usd_total` for priced `agy` and `codex` sessions.
- **`tests/test_experiments.py` *(new)*:** Spec TOML parsing for `N = 2` and `N = 3+` arms;
  rejects `< 2` arms, bad arm names, `avenv` (`bad_args` "not available yet"), bad vendor/subcluster;
  atomic `exp push` rollback; `bundle_hash` determinism & `harness_spec_json` snapshot;
  atomic `exp release`; `exp pick` marks winner, enqueues `cancel` for all `N - 1` losers,
  outputs `gh` commands without closing final PRs; `exp cancel` cancels all N arms.
- **`tests/test_exp_report.py` *(new)*:** N-column JSON, text, and Markdown scorecards
  covering harness identity, USD, tokens, human escalations + wait time, stalls, turn
  recoveries, guard refusals, pauses, 8 phase buckets, internal review rounds/findings/first-pass
  rate, judge ranking/scores/bugs, and `--baseline` deltas.
- **`tests/test_exp_judge.py` *(new)*:** Anonymized N-arm diff bundle (`N = 2` and `N = 3`)
  contains zero arm names, order IDs, cluster IDs, vendor/model names, harness labels, or PR
  URLs; deterministic `--seed` shuffle & de-anonymization; `manifest.json` size guard when
  diffs exceed threshold; `cluster judge` refuses non-reviewer, wrong `session_id`, missing
  `verb_calls`, incomplete `ranking`, invalid rubric/severity; judge cost excluded from arm
  `order_cost()`.
- **`tests/test_ui.py`:** `/api/status` exposes allowlisted `experiments` (zero briefs,
  prompts, transcripts, or host paths) for N-arm experiments; `page.html` stays CSP-clean.
- **Goldens:** `tests/golden/launch-*.json` and `tests/golden/settings-*.json` stay
  byte-identical.

### Phase 2 — Polish (Post-MVP)

1. **Atomic thin-client release — implemented (`thin_client/client.py`, `release_units.py`,
   `whyheld.py`):** The loop releases all N held arms together when `live + N <= cap`, and never
   releases an experiment with `N > cap`; `held_why` says why an experiment waits; its
   `ready_for_main` arms take 1 `max_ready` slot. Rules: E6.
2. **Position-bias defense & cross-experiment analytics — implemented:**
   - **`cluster exp judge <exp_id> --permutations <k>`** (`exp_judge.py`; `k` in 1..10, default
     1, which is a plain single judgement) runs `k` blind passes one after another.
     - *Label orders:* no order repeats until all `N!` have been used, so with 2 arms pass 2 is
       the reverse of pass 1. With `--seed <n>`, pass `i` records seed `n + i - 1`; each pass's
       `label_map` is authoritative, not its seed.
     - *Result:* `consensus_winner` (needs more than half of the passes, else `tie`),
       `agreement_rate`, `borda_scores` and `borda_ranking`, `mean_rubric_scores`,
       `external_bugs` (deduplicated, with `seen_in_passes`), `total_cost_usd` (null when any
       pass has no cost) and `passes`.
     - *Bias:* `position_bias_detected` is set when passes differ in the winner (`winner_flip`)
       or anywhere in the ranking (`ranking_flip`). It cannot tell position bias from a judge
       that is merely inconsistent.
     - *Limits:* every pass is a full judge session, so `k` passes cost about `k` times one, and
       `--timeout` (default 900 s) applies to each. The aggregate is printed, not stored: each
       pass is an ordinary judgement row, and `exp report` shows only the latest completed one
       (`--json` lists all under `judgements`).
     - *Failure:* a pass that fails stops the panel with `judge_failed` (`failed_pass`,
       `completed_judgement_ids`); completed passes keep their rows, with no aggregate. A
       refusal before pass 1 starts keeps its own error.
   - **`cluster exp summary [--since <window>] [--project <p>] [--json | --markdown]`**
     (`exp_report.py`) aggregates every arm of the matching experiments, one row per signature.
     - *Window:* `--since` is `<n>h`, `<n>d`, `<n>w` or a UTC date `YYYY-MM-DD`, compared with
       the experiment's creation; without it, all experiments.
     - *Signature:* vendor, model, effort, harness label and the roles with subclusters on.
       Arms that differ only in per-role models or efforts, or in `validation_contract`, share
       a row unless their `harness_label` differs.
     - *Rates:* `win_rate` is picked arms over runs in decided experiments; `judge_win_rate` uses
       each experiment's latest completed judgement, so one pass of a panel, not its consensus.
     - *Medians:* USD, `working_s`, calls or turns, first-pass rate, internal findings, external
       bugs and judge score, over measured values only. Running and cancelled experiments count
       with what they have.
     - *USD totals* can cover only part of the arms (an unpriced model has no USD):
       `arms_usd_measured` of `arms_total`, `judgements_usd_measured` of `judgements_total`, and
       per row `usd_measured_runs` of `runs`; the tables show `(n/m)` when partial.
3. **Real `avenv` (`agentic_venv`) provider:** Plug `AvenvHarnessProvider` into
   `resolve_arm_harness()` once `agentic_cluster` adopts `avenv` inputs natively.
4. **Optional per-arm pre-`ready_for_main` cold integration review:** Shares the
   `queue.py:_finish()` L1687–1715 hook with Subclusters Phase 2 Mode B.
5. **`local_tests` in the experiment spec — implemented (`expfile.py`, `experiments.py`):** A
   top-level boolean (default `false`) that opts every arm in to running `test_cmd` on the
   supervisor's machine, as `cluster push --local-tests` does for one order. `true` without
   `test_cmd` is refused, and so is the key inside an `[arms.<name>]` table. It enters
   `spec_hash` only when `true`, so older specs keep their hash.

---

## 5. Bootstrap Runbook: Running Our Immediate A/B Test on Current `main`

To dogfood immediately — testing `allow_subcluster=false` (Arm A) vs `allow_subcluster=true`
(Arm B) on `agy` (`gemini-4-neon`) building **Phase 1 of this feature** on current `main`
(`55f7fb06dbefb885fee121fa06af909b5f5fe1b3`) before Schema v5 exists:

### Collision Avoidance on Current `main`

On current `main`, `graph._candidates(conn, project)` (`src/cluster/graph.py:528`) filters
`WHERE o.project = ?`. Pushing both arms under the same `project` will create an observed
cross-order edge (`arm_b -> arm_a`) and deadlock Arm B in `finishing`.

**Zero-code workaround:** Give each bootstrap arm a distinct `project` key pointing at the
exact same `repo` and `default_branch`:
- Arm A: `project = "agentic_cluster-ab-nosub"`
- Arm B: `project = "agentic_cluster-ab-sub"`

`graph.py` scopes observed edges strictly by `o.project` (so cross-arm overlap is eliminated
while intra-arm task overlap stays active), `clones.py` isolates clones/branches by random
`cluster_id`, and `thin_client` allocates independent `cap`/`max_ready` slots per project.

### Execution Steps

1. **Pin base SHA & verify `agy` selftests:**
   ```bash
   BASE_SHA=$(git rev-parse origin/main)
   cluster doctor
   ```
   Confirm `agy` base `selftest` and `selftest_subcluster` both pass (S10).
2. **Configure local `$CLUSTER_HOME/prices.toml` yardstick for `gemini-4-neon`:**
   Copy shipped `src/cluster/prices.toml` to `$CLUSTER_HOME/prices.toml` and append (using
   Gemini 2.5 Pro list rates as configurable yardstick; current `prices.py` requires all 5 keys):
   ```toml
   [models.gemini-4-neon]
   input = 1.25
   output = 10.0
   cache_read = 0.3125
   cache_write_5m = 0.0
   cache_write_1h = 0.0
   ```
3. **Push & release both orders back-to-back** (using identical `brief_file = "ab-experiments-brief.md"`,
   local `test_cmd` only, `vendor = "agy"`, `model = "gemini-4-neon"`, `effort = "high"`,
   `subclusters` all `false` on Arm A vs `worker = true, integrator = true` on Arm B):
   ```bash
   cluster client push bootstrap-arm-a-nosub.toml
   cluster client push bootstrap-arm-b-sub.toml
   cluster release ab-exp-p1-nosub --command-id boot-rel-a
   cluster release ab-exp-p1-sub   --command-id boot-rel-b
   ```
4. **Collect full scorecard once both reach `ready_for_main`:**
   Dump `cluster report --order <id> --json` for each arm and query `questions`, `events`
   (`stalled`, `turn_recovery`, `guard_refused`, `reopen`, `review_redrive`), and `commands`
   (`verb = 'review'`) in `$CLUSTER_HOME/cluster.db`.
5. **Run blind cold external judge** over anonymized `git diff "$BASE_SHA..origin/cluster/<k>"`
   patches with the E11 5-dimension rubric + external bug list.
6. **Merge winning PR on GitHub**, cancel losing order (`cluster cancel <loser>`), and close
   losing final PR (`gh pr close <loser_pr>`). Subsequent bakeoffs run natively via `cluster exp`.
