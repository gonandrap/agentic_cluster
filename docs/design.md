# The cluster: v0 specification

Status: approved for v0 build, 2026-12-04; the build's source of truth. **Fact** marks carry a
source: Claude Code CLI 2.1.337, `gh` 2.86, the probe report `docs/probes/2026-12-04-v0-probes.md`
("probes"), or Jarvis OS code read as reference. The rest is design. Jarvis OS is neither imported
nor changed.

## 1. What it is

`cluster` is a standalone Python CLI. Each pushed **order** gets a **cluster**: own clone, own
integration branch `cluster/<cluster_id>` cut from `main`, own **lead** session, and a **worker**
session per task the lead creates (Claude Code background sessions). Workers' PRs into the cluster
branch merge through the supervisor's queue; at completion the supervisor opens one PR to `main` and
**the user clicks merge**. Nothing in the cluster merges or pushes to `main`. No agent cap, no host
ceiling, no budget: usage is reported only. The cap of 3 parallel clusters per project is the
**client's**.

```mermaid
flowchart TB
    U(["User"]) --> CL["Thin client: cap 3, releases FIFO"]
    CL -- "verbs" --> SUP
    SUP["Supervisor + cluster.db"] -- "events" --> CL
    subgraph K["Cluster (one per order)"]
      L["lead"]
      W["workers, reviewer"]
      B[["cluster/id"]]
    end
    SUP -- "spawn / resume" --> L & W
    W -- "ask" --> L
    L -- "ask" --> CL
    W -- "PR" --> B
    SUP -- "merge queue" --> B
    B -- "PR to main" --> U
```

## 2. The contract, version 1

**Transport.** CLI verbs, each with `--json`, printing one object `{ok, ...}` or `{ok: false,
error, ...}`. State: `$CLUSTER_HOME/cluster.db` (default `~/.cluster`). Events are append-only with
increasing `id`; consumers read `events --after <id>` and own their cursor (at-least-once). Every
payload carries `"contract": 1`.

**Exit codes.** Every verb prints its one object whatever happens; a crash never looks like a
refusal.

| Exit | Meaning | `error` |
|---|---|---|
| 0 | ok | |
| 1 | refused by the contract | `state_changed`, `invalid_state`, `no_ci`, `cycle`, `bad_bundle`, `bad_effort`, `*_reused`, `unknown_*` (`unknown_vendor` among them), `answer_refused`; session verbs (3.7): `no_verb_record`, `ambiguous_verb_record`, `forged_session`, `role_refused`, `pr_mismatch`, `message_refused`, `gh_failed`, `worker_gone` (`task reopen`, 3.11); `wait`: `timed_out`, `already_waiting` |
| 2 | bad arguments (integers range-checked) | `bad_args` |
| 3 | the store stayed locked past the caller's busy deadline (jittered retry over `busy_timeout`; default 30 s, `$CLUSTER_BUSY_DEADLINE`) | `busy` |
| 4 | internal: a crash (traceback on stderr) or a store newer than the code | `internal`, `schema_too_new` |

**Write discipline.** SQLite in WAL mode, `busy_timeout` 5000 ms, every write in `BEGIN IMMEDIATE`.
Every state change is a compare-and-set: `UPDATE ... SET state=:to WHERE id=:id AND state=:from`
(plus owner or deadline conditions where stated); rowcount 0 returns `{ok: false, error:
"state_changed", state: <current>}`. Claim, answer and deadline escalation race only through these
updates, so exactly one wins. Each state machine has one transition function that refuses a move
its table does not list and appends the move's event in the same transaction. A move that keeps the
state (escalation, `open` to `open`) must be guarded on the current owner and change it; every
question move is guarded on the owner, a `timeout` escalation also on the deadline.

**Idempotency.** Mutating client verbs require `--command-id <id>`; `push` uses `--order-id`. The
key is stored with `args_hash` (sha256 of the canonical JSON of the arguments, a brief file's
content rather than its path). Same key, same hash: the stored result with `duplicate: true`. Same
key, different hash: refused (`command_id_reused`, `order_id_reused`). A command id names one
attempt: a refusal is stored under it too (`commands.state` `failed`) and replayed with `duplicate:
true` and no new event. A rejected push is stored under `push/<order_id>`: the identical retry
replays it; a corrected push under the same order id is evaluated afresh. The hash covers the verb.
Session verbs use the tool call's `tool_use_id` (3.7) as their key.

**Modes.** S: validated and applied in the verb's own transaction. A: validated synchronously, then
recorded as a `commands` row the supervisor applies; the outcome arrives as events, a failure as
`command_failed`. A is validated against the order's **projected** state: its state with its
`pending` commands applied oldest first, each where the cluster table allows it (as the supervisor
will). So `pause` then `resume` is accepted at once, and nothing after a pending `cancel`.

### 2.1 Client verbs

| Verb | Arguments | Mode | Effect |
|---|---|---|---|
| `push` | `--order-id --project --repo <owner/name> --default-branch <name> --title --brief <text or @file>` `[--kind work\|review] [--pr <n>] [--depends-on <order_id,...>] [--model] [--effort] [--role-model <role>=<model>]... [--role-effort <role>=<effort>]... [--ci-check <name>]... [--test-cmd <cmd>] [--ci-timeout <min>] [--bundle <name@version>] [--vendor <name>]` | S | Order `held`. `@file` is read at push and its content stored (UTF-8, at most 64 KiB). Rejects `no_ci` (neither CI flag), `cycle`, `bad_args`, `bad_bundle`, `unknown_vendor` (a vendor this install cannot run, docs/vendors.md; default `claude`), `bad_effort` (`--effort` not one the vendor takes). `--role-model`/`--role-effort` set one role's model/effort over `--model`/`--effort` (docs/client.md, "The order file"): an unknown role, a malformed or repeated role, or a model the vendor cannot take is `bad_args`, an effort it does not take `bad_effort`. `--vendor` is part of `args_hash` only when given and not `claude`, and the per-role flags only when given, so an older push replays with its hash. Each `--depends-on` must name an order already pushed, in the same project, not `cancelled` or `failed` (else `bad_args`). `--default-branch` is recorded; no generated branch may contain it (3.1); the supervisor fails the cluster at `starting` if the repository's default branch differs (`default_branch_mismatch`). |
| `release` | `<order_id>` | S | `held` to `starting`; the supervisor sets it up. |
| `answer` | `<question_id> <text> [--project p]` | S | `--project` (client or lead): refused, nothing recorded, with `wrong_project` when the question's order is in another project. Answers a question owned by `client` (`cluster client answer` also takes `--text-file <path or ->`). A question the client already answered (an interim `wait`) takes another answer as a follow-up (refused on a `held` or ended order, as `send`): on a `ci_not_reported` question it replaces the answer and the queue handles it as a first answer (`skip-check` under the same rules); on any other, it is mailed to the asker (to the lead once the asker ended) and the question stays answered; `client_feedback` (`follow_up`). |
| `send` | `<order_id> <text>` | S | Message to the lead (delivered A); the same delivery mid-round review feedback uses. Step 10. |
| `feedback` | `<order_id> --kind review\|merged\|closed [--text <t> \| --text-file <path or ->]` | A | `merged`, `closed`: only where the PR to `main` exists (`finishing` after a re-sync, `ready_for_main`); to `merged`, `cancelled` (also detected by polling). `review` (needs text; `--text-file -` reads stdin, not both): in `finishing`/`ready_for_main`, change requests on the `main` PR to the lead, cluster to `running`; in `running` or `paused` (a round in progress), the state is kept and the text is mailed to the lead as additional client feedback (a paused order's lead gets it on resume). Both emit `client_feedback`. |
| `cancel` / `pause` / `resume` | `<order_id>` | A | See 2.4. `pause` takes any live state: `running` goes to `paused`; `held`, `starting`, `finishing` and `ready_for_main` are held in place (state kept, sessions stopped, nothing started or resumed) until `resume`. The hold (`meta` `supervisor/<id>/hold`) is removed when the order ends (`merged`, `cancelled`, `failed`) and at its cleanup. |
| `exp` | `push <spec> \| release <exp_id> \| status [<exp_id>] \| report <exp_id> \| summary \| judge <exp_id> \| pick <exp_id> --arm <name> \| cancel <exp_id>` | S; `status`, `report`, `summary` read | N-arm experiments ([decisions/experiments.md](decisions/experiments.md)). `push` creates N `held` orders sharing an `experiment_id`, `release` starts them all together, `pick` and `cancel` record a mode-A `cancel` per arm to end. `judge [--permutations <k>]` runs in the calling process until its k blind passes end. `release`, `pick` and `cancel` need `--command-id`; `push` is keyed by the spec's `exp_id`. |
| `sync` | `<order_id> \| --project <p>` | A | Merge current `main` into the cluster branch now. |
| `purge` | `<order_id>` | A | Deletes what a `failed` cluster kept. Step 9. |
| `status` | `[--project p] [--order id]` | read | See 2.5. |
| `report` | `--order <id>` | read | One order's review-efficiency telemetry (2.5): a table per PR and a table per round, then the order's totals; `--json` prints the same data as `{ok, order_id, title, state, main_pr, prs, rounds, totals}`, plus, additive, `sessions`, `waiting` (the wait on other orders under way, as `status`'s, or null), `order_waits` (the ended ones: `{since, until, waited_s, paused_s, edges, on, reason}`; one that cleared but whose end the queue has not recorded yet is listed as ended when it cleared) and `waited_on_orders_s` (their sum plus the one under way: its own number, never folded into the review durations; paused time never counts), `client_lead`, `client_lead_project` and `prices` (2.5 "Client lead", "Estimated dollars"), and `cost` (the order's cost object, 2.5 "Order cost"). Works for finished and cleaned-up orders. Per PR: wait (opened -> first review start), review time (sum over its reviews of verdict - start), repair (the review repair: sum over its failed reviews of verdict -> next review start), all three gross (paused time included, their meaning unchanged), and, additive, the review time and review repair net of paused time with the paused part apart; per round and order those summed, and the first-pass rate; `cost.phases` splits the order's life into phases net of pauses, the CI repair of the PR to the default branch among them (2.5 "Order phases"); `--help` defines each. Additive, read-only: `--orders --since <iso\|duration> [--until <iso\|duration>] [--project p]` lists every order pushed in [since, until) as `{ok, since, until, project, prices, orders: [cost object], reconciliation}` (2.5 "Order cost"); without `--json` a table, one row per order. `--since`/`--until`/`--project` without `--orders`, `--orders` without `--since`, an unreadable time or `--until` before `--since` are `bad_args`. Additive: `phase_aggregates` (2.5 "Order phases"), printed after the table. |
| `doctor` | `[--json]` | read | A read-only look at this home: `home`, the store's `schema_version` (and the one this code runs), `indexes` (expected and missing), the installed `version` and `commit` (when installed from git), the supervisor's last tick (`meta.as_of`) and the client loop's (`client/tick.json`, or an older loop's `client/state.json`), each with its age, `order_waits` (orders held at `finishing` by another order for the client's `wait_minutes`, default 15, or longer: as `inbox`'s `waiting`), additive `stalls` (orders `running` or `finishing`, not paused nor held in place, with no progress for the client's `stall_minutes`, default 30, of unpaused time: `{order_id, project, title, state, since, minutes, waiting_on, detail}`, 3.10 "Stalls"; null without a readable store), additive `owner_waits` (orders in `ready_for_main` whose PR to the default branch waits on the owner's merge, not a stall nor a problem: `{order_id, project, title, main_pr, url, since, minutes}`, `since` when it entered the state, `minutes` unpaused; null without a readable store), additive `processes` (the live `supervisor run`, `client run` and `ui` processes of this home, `{kind, pid, version, commit, started_at, stale}`, 3.2 "Which code runs"; one problem line per `stale` one, which runs other code than the installed package), additive `guard_unknown` (orders whose push guard could not look `guard_unknown_after` ticks in a row, 3.2: `{order_id, count, since, detail}`, a problem line each; null without a readable store), additive `gh_reads` (the supervisor's GitHub reads of the last hour by state and trigger) and `final_read_failing` (orders whose read of the PR to the default branch has failed in a row for an hour: `{order_id, pr, state, since, fails, error}`, a problem line each until a read answers; null without a readable store), and `problems` (one line per such wait too: the blocking order, its PR, and that the PR's merge clears it; one `stalled: ...` line per stall, naming what it waits on). The store is opened read-only (`mode=ro`), never created or migrated; as any reader of a WAL store, SQLite may create its `-wal`/`-shm` files. A corrupt or locked store, a bad `as_of`, a missing home or unreadable client state are `problems` lines, never a crash: it exits 0 (ran, reports what it found). |
| `events` | `--after <id> [--limit n] \| --tail <n>` `[--project p] [--order id]` | read | Events in id order. `--project` / `--order`: only matching events; when fewer than `--limit` matched, `next_after` is the newest id looked at. `--tail n`: the last n matching events, oldest first, and `next_after` = the newest event id (continue with `--after`). |
| `inbox` | `[--project p] [--order id]` | read | Client-owned open questions, `ready_for_main`, `failed`, `stalled`, `learning` without a `learn_cmd`; every row carries its `project`. Additive: `held` (each held order and why, as `status`'s `held_why`), `paused` (live orders a pause holds, as `status`'s `pause`), `waiting` (orders held at `finishing` by another order for `wait_minutes` or longer, docs/client.md: `{order_id, project, title, minutes}` plus `status`'s `waiting`, `detail` naming the blocking order, its PR and what clears it), `stalled` rows with `reason: reopen_idle` or `worker_idle` (3.11), `review_stuck` (`pr, head_sha, redrives, minutes`) or `turn_error` (`redrives, error`) (3.10), a stalled session's row with `minutes` (silent that long, unpaused time only), `stalls` (as `doctor`'s), `denied_calls` (`{order_id, project, title}` plus each of `status`'s `denied_calls`), `client_loop` (the thin client's last tick and the settings it runs with, `wait_minutes` and `stall_minutes` among them) and `loop_down` when that tick is too old (docs/client.md). The flags narrow every list. Step 13. |

### 2.2 Session verbs

A single simple command from a session's Bash tool; identity and role come from the hook record
(3.7), never the command's environment.

| Verb | Roles | Mode | Effect |
|---|---|---|---|
| `cluster task new --title --brief [--depends-on t-...] [--model] [--effort]` | lead | S | Task `pending`; spawns when dependencies are `integrated`, with the overrides. |
| `cluster task send <task_id> <text>` | lead | S | Message to its session. |
| `cluster task cancel <task_id>` | lead | S | Task `cancelled`, its questions withdrawn; the supervisor stops the session. On a reopened task: the reopen is cancelled, and the task is `integrated` again on its merged PR (3.11). |
| `cluster task reopen <task_id> --text <t>\|--text-file <f>` | lead | S | A merged (`integrated`) `work` task back to `running` with its own resting worker, on a new branch `<branch>-r<n>` (3.11): the supervisor builds that branch from the integration head, mails it the text with the files changed since its PR merged, and resumes the same session; it opens a new PR. `worker_gone` when that worker cannot be resumed: create a new task instead. |
| `cluster edge add <from_task> <to_task>` | lead | S | Declared edge between two of its tasks; a cycle is refused. |
| `cluster edge drop <edge_id> --reason` | lead | S | Override of an observed edge. |
| `cluster complete --summary <text> [--feedback-handled <text>]` | lead | S | `running` to `finishing`; refused while a task is not terminal, a command is pending against it, or client feedback is pending or not yet delivered to the lead. When no `main_pr` exists yet and the local cluster clone and both remote-tracking refs (`origin/<default>` and `origin/cluster/<id>`) exist on disk with zero commits ahead of `origin/<default>`, refused locally (`invalid_state`, no fetch or `gh` call) telling the lead to ask the client to cancel or add tasks. When client mail reached the lead since the last `complete`, `--feedback-handled` (one line per feedback: what was done) is required (`bad_args` naming the message ids); it goes on the `cluster_state` event (`feedback_ids, feedback_handled`) and into the final PR's body. A summary that looks flattened is refused with `bad_args` before anything is applied (a `##` to `######` heading marker after text on its line, outside fences, code spans, table rows and indented code; or over 300 characters with no line break, with its own message); the lead completes again with a multi-line argument. Additive: when the order will wait on other orders (2.5), the result carries `waiting` (as `status`'s) and `next` naming each blocking order and its PR. A repeated `complete` on an order already `finishing` (or `ready_for_main`) stays `invalid_state`, with `already` (its state), a `detail` saying it was already completed and what it waits for, and `waiting` when it waits on other orders. |
| `cluster wait [--timeout N]` | lead, worker, integrator | read | Blocks until something exists for the caller; prints a bounded digest, one line each; exits (timeout: `timed_out`). One per session: a second is `already_waiting`. An answer or message too long for its line is a preview with its id, not delivered until read whole. |
| `cluster ask <text>` | lead, worker, integrator | S | To the caller's parent; caller ends its turn, parked. |
| `cluster claim <qid>` / `answer <qid> <text>` / `escalate <qid>` | lead (`answer`: also the client, 2.1) | S | On questions it owns; another order's question is `unknown_question`, nothing written. |
| `cluster withdraw <qid>` | lead (of the question's order), the client (`--command-id`) | S | Question `withdrawn`; the asker gets a notice and un-parks. |
| `cluster question show <qid>` | lead, worker, integrator | read | The question and its whole answer (asker or lead of its order); the asker's read delivers the answer. Additive: `asker_session_id, escalated_by, answered_by_role, answered_by_phrase` (who decided, as the asker is told; 3.8). |
| `cluster send <task_id\|session_id\|lead> <text>` | lead, worker, integrator | S | Lead to its own order's workers, worker to its lead; anything else `message_refused`. |
| `cluster inbox [--id N]` | lead, worker, integrator | read | The caller's new messages (now delivered) and recent ones; `--id`: one of its messages whole, now delivered. |
| `cluster delivered --pr <n>` | worker, integrator | S | PR base `cluster/<id>` and head the caller's branch, checked through `gh`; task `in_queue`. |
| `cluster review <pr> --pass\|--fail --notes <text> [--findings N]` | reviewer | S | Only from that PR's assigned reviewer, once per assignment. `--findings`: how many real defects the notes name (a non-negative integer; the reviewer's role text asks for it). Emits `reviewed`; the result carries its `round`. |
| `cluster learning <text>` | all | S | Emits `learning`. |
| `cluster draft <part>` / `--show` / `--clear` | all | S (`--show`: read) | Adds one part to the caller's own draft, prints it with its length, or empties it. Returns `parts` and `characters`. |

**Long text goes in parts.** Claude Code's permission check can refuse a long Bash command
(docs/probes/2026-12-31-long-cluster-commands.md), so the guard refuses a Claude session's
`cluster` command over 9,000 characters (`cluster_too_long`, 3.7). The session sends the text as
`cluster draft '<part>'` commands, kept verbatim and joined with one newline (at most 64 KiB in
all), then runs the verb with `--draft` in place of its text: `complete` (`--summary`), `task new`
(`--brief`), `task send`, `task reopen`, `send`, `ask`, `answer`, `review` (`--notes`). Exactly one
of the two forms is given; an empty draft is `bad_args`. The verb's own limits still apply. The
verb's `commands` row stores the joined text as the inline form does. The draft has no table: it is
the session's applied `draft` commands after its last command whose result carries `draft_emptied`
(`draft --clear`, or an applied verb that used `--draft`). So it empties in the transaction that
applies the verb, stays whole when the verb is refused, and a retried tool call adds no part twice.

### 2.3 Events

Envelope: `id, ts, contract, type, project, order_id, cluster_id`.

| Type | Fields |
|---|---|
| `accepted` | `state` (`held`) |
| `rejected` | `reason` (`no_ci`, `cycle`, `bad_args`, `bad_bundle`) |
| `command_failed` | `command_id, verb, error` |
| `cluster_state` | `from, to, reason`; `held: true` (`from` = `to`) when a pause holds a live state in place, `held: false` when it is lifted; with reason `ceiling`: `sessions, max_sessions, hours, max_hours` |
| `task_state` | `task_id, from, to, reason, pr` (`from` null, reason `created`: a new task) |
| `session` | `session_id, role, task_id, parent_session_id, state, model, transcript_path, api_calls, first_call_reads, last_call_reads, start_context, usage {input, output, cache_read, cache_write}` (per turn), `counted {input, output, cache_read, cache_write, cache_write_5m, cache_write_1h, api_calls}` (everything this read counted; the 5m/1h split null when an entry lacked it, which may span turns: summing `counted` gives the session's total; absent on events before it existed); additive `calls_first_at, calls_last_at` (the first and last timestamp of the calls this read counted, null when none had one; 2.5 "Order cost") |
| `question` | `question_id, asker_session_id, owner, level, text, deadline` |
| `claimed` | `question_id, owner, lease_until` |
| `escalated` | `question_id, from_owner, to_owner, level, cause` (`timeout`, `explicit`, `owner_lost`) |
| `answered` | `question_id, by`; additive (3.8 "Who hears an answer"): `asker_session_id, answered_by_role` (`client`, `lead`, ...), `escalated_by` (the owners that sent it up with `cluster escalate`, oldest first; `[]` when it only climbed by timeout), `lead_message_id` (the lead's notice of a client answer; null when none was sent). Absent on events before it existed |
| `answer_delivered` | additive (3.8): `question_id, session_id` (the asker), `to` (`asker`), `answered_by, via` (`resume`, `wait`, `show`, `handover`; null from an older caller): the asker had the whole answer, once per question |
| `answer_refused` | `question_id, by, current_owner, state, text` (the refused answer, shown to the owner) |
| `question_withdrawn` | `question_id, reason` (asker's task ended; `withdrawn_by_lead`, `withdrawn_by_client`; `order_ended`, `lead_lost`) |
| `edge` | `edge_id, kind` (`declared`, `observed`), `from, to, paths` |
| `edge_dropped` | `edge_id, reason` (`target_dead`, `lead_override`) |
| `pr_opened` | `task_id, pr, base, head_sha` |
| `pr_state` | `task_id, pr, from, to` (internal PR mirror, 2.4) |
| `integrated` | `task_id, pr, merge_sha, method` (`squash`, `merge`, `local`, `fast_forward`); its `ts` (and its `pr_state` and `task_state`) is when the merge was recorded, read from the clock then, not the queue tick's start |
| `reopen` | `phase` (`requested`, `resumed`, `delivered`, `failed`, `cancelled`), `task_id, session_id` (the worker), `reopens` (how many times this task was reopened), `from_pr`; `branch, chars` (requested), `branch, head_sha, files_changed` (resumed), `pr` (delivered: the new PR; failed, cancelled: the new PR closed), `reason` and `error` (`worker_gone`) (failed, cancelled) |
| `needs_repair` | `task_id, pr, cause` (`sync_conflict`, `ci_red`, `review_fail`, `main_conflict`, `bad_pr`), `repairer_session_id` |
| `synced` | `main_sha, cluster_sha` |
| `ready_for_main` | `pr, url, head_sha` |
| `merged` | `pr, merge_sha` |
| `queue_error` | `stage` (`gh`, `git`), `error`: a failed call inside a queue tick, once per distinct error |
| `ci_not_reported` | `pr, check, head_sha, question_id, task_id`: a required check has no run at all on the PR's head `ci_absent_minutes` (default 5) after the queue first saw it; once per PR, head and check, the lead told and the client asked (`wait` or `skip-check`) |
| `ci_check_skipped` | `pr, head_sha, check, by`: the client's `skip-check` accepted for that check on that PR at that head |
| `reviewed` | `task_id, pr, round` (1 for the PR's first verdict, then 2, ...), `verdict` (`pass`, `fail`), `findings` (null when not given), `reviewer_session_id, started_at` (the reviewer session's start); the event's `ts` is the verdict's time |
| `client_feedback` | `kind` (`review`: `state`, the order's state when applied; `follow_up`: `question_id`, additive `lead_message_id` as `answered`'s), `command_id, text` (first 500 characters), `chars` |
| `guard_refused` | `session_id, tool, rule` (no command text) |
| `verb_denied` | additive (3.7 "Refused by the harness"): `reason` (`harness_permission_denied`), `session_id, role, verb, chars` (the command's length; no command text), `tool_use_id, called_at`: a session verb the hook allowed and Claude Code's permission check refused, so it never ran; once per call. The event's `ts` is when it was found |
| `guard_unavailable` | `cluster_bin, case, exit, stderr`: the periodic hook self-test failed; the order paused (`guard_unavailable`) |
| `guard_unknown` | additive (3.2): `count, since, detail`: the push guard could not read the clone's git config (its `git` killed or timed out) `count` ticks in a row, `Config.guard_unknown_after` (default 5); once per streak; nothing held, nothing let through |
| `learning` | `session_id, text` |
| `stalled` | `session_id, minutes, reason` (`stalled`, `blocked`, `reopen_idle`, `worker_idle`, additive `review_stuck`, `turn_error`), `role, task_id`; `surfaced: true` on the second; `reopen_idle` (3.11, once per reopen): also `reopens, branch, from_pr`; `worker_idle` (3.11, once per idle turn of a running task's worker); `review_stuck` (3.10, once per PR head past its re-drives): also `pr, head_sha, redrives, why`; `turn_error` (3.10, once per session past its error re-drives): also `redrives, error`. `minutes` counts unpaused time only |
| `stall_cleared` | additive: the end of a `blocked` / `stalled` flag episode (`sessions._watch`): `session_id, role, task_id, reason, since` (the flag's `stalled` event time), `last_seen` (last seen flagged), `until` (first seen not), `why` (`activity`, `unblocked`, `session_gone`, `not_live`, `resting`, `usage_limit`, `lead_waiting`, `superseded`, `restart`, `order_paused`), `end_estimated` (a restarted supervisor guessed the end: the report keeps its time apart, never in blocked / stalled). Read only by the report; changes no decision; consumers that do not know it ignore it |
| `turn_recovery` | additive: an agy holder recovered a silent turn (docs/vendors.md 4.1): `session_id, role, task_id, action` (`cancel`: `session/cancel` sent, then a prompt to continue; `restart`: agy did not answer the cancel and was ended, `agy_unresponsive`), `quiet_s` (seconds without progress from agy), `limit_s` (the limit it passed, doubled per recovery of the same silence), `attempt`, `turn`. Not progress for stall detection. Consumers that do not know it ignore it |
| `claude_unscoped` | additive: a `claude --bg` call from inside a cluster unit ran without a scope of its own (`unit, reason`): a Claude Code daemon it starts lives in that unit and dies with its next stop, with every session it hosts. `cluster doctor` reports it until a later call gets its scope; `cluster upgrade` refuses while such a process is live (design 3.2 "Upgrading while sessions work"). Consumers that do not know it ignore it |
| `review_redrive` | additive (3.10 "Review re-drive"): `task_id, pr, head_sha, session_id` (the reviewer that would not act), `action` (`woken`: mailed its assignment; `respawned`: ended, a fresh reviewer spawned), `reason` (`resumed`: idle since before the order's last resume; `api_error`; `usage_limit` (one whose reset passed); `idle`; `ended`, `lost`: gone without a verdict), `detail, redrives` (the count for this head, this one included) |
| `final_read_failing` | additive (3.10 "Reading the PR to `main`"): `pr, state, since, fails, error`: the supervisor's read of the PR to the default branch has failed in a row for an hour (`queue.READ_FAIL_REPORT_S`); once per streak; `cluster doctor` lists the order under `final_read_failing` with a problem line until a read answers |
| `order_wait` | `phase` (`started`, `ended`), `since, edges, on` (the holding edge ids and the orders they point at); `until, waited_s, paused_s, reason` on `ended` (`until`: when the last holding edge stopped holding, its drop or its target's merge, so a merge during a pause ends the wait then; `waited_s` unpaused time only) (`ready for main`, `left finishing for <state>`): an order held at `finishing` by other orders (2.5, 3.9), recorded by the merge queue once per wait |
| `cleaned` | `removed` (list of `sessions`, `worktrees`, `clone`, `branches`, `prs`, `trust`) |

`owner` is a session id or `client`.

**Consumers.** Client: client-owned `question`, `ready_for_main`, `failed`, `stalled`, `learning`,
`cluster_state`. Lead (via `wait`): its questions, `task_state`, `integrated`, `needs_repair`, messages.

### 2.4 State machines

**Cluster** (one per order; the order's state is the cluster's):

| State | Meaning | Next |
|---|---|---|
| `held` | Recorded; nothing created | `starting` (release), `cancelled` |
| `starting` | Clone, branch, trust, lead spawn | `running`, `failed`, `cancelled` |
| `running` | Lead and workers working | `paused`, `finishing`, `cancelled`, `failed` |
| `paused` | Sessions stopped, question deadlines frozen | `running`, `cancelled` |
| `finishing` | Predecessors merged, `main` synced in, CI, PR to `main` | `ready_for_main`, `running` (CI red on the cluster branch, `feedback review`), `merged` (the user merged during a re-sync), `cancelled`, `failed` |
| `ready_for_main` | PR to `main` green; sessions stopped | `merged`, `finishing` (re-sync after another merge), `running` (`feedback review`), `cancelled` (`feedback closed`, `cancel`) |
| `merged`, `cancelled`, `failed` | Terminal | |

**Lost lead:** replaced by a fresh lead prompted from records (brief, `status --order`, open
questions, the open questions it asked, which move to the new lead as asker); the lost lead is
stopped and confirmed gone first; after two replacements, `failed` (`lead_lost`).

**Cleanup** (`merged`, `cancelled`): stop and `claude rm` sessions, close open PRs based on the
integration branch (through `ghcmd`; never the PR to `main`), delete task and
cluster branches, worktrees, clone and trust entries; emit `cleaned`. `failed` keeps branches and
clone until `purge`.

**Live** (the client's cap): `starting`, `running`, `paused`, `finishing`; not `ready_for_main`,
which runs nothing. One sent back re-enters live even over the cap; the cap governs releases only.

**Task** (`kind`: `work`, or `main_sync` created by the supervisor):

| State | Next |
|---|---|
| `pending` | `running`, `failed` (a declared dependency failed: `dependency_failed`), `cancelled` |
| `running` | `asking`, `in_queue`, `integrated` (a reopen given up or cancelled, 3.11: `reopen_failed`, `reopen_cancelled`; likewise from `in_queue`, and from `asking` or `repair` by way of their way back), `failed`, `cancelled` |
| `asking` | back to where it came from (`running` or `repair`, kept in `asked_from`), `failed`, `cancelled` |
| `in_queue` | `repair`, `integrated`, `failed`, `cancelled` |
| `repair` | `in_queue`, `asking` (a repairer asks), `failed`, `cancelled` |
| `integrated` | `running` (the lead's `task reopen`, reason `reopened`, 3.11); otherwise settled: it counts as done for dependents, `complete` and the PR to `main` |
| `failed`, `cancelled` | Terminal |

A failed declared dependency fails its dependents and tells the lead, who may create replacements.
Only observed edges to dead targets are dropped. Between orders, a dead declared dependency cancels a
`held` dependent; a running one is `paused` and asked (owner `client`) to continue without it
(`resume`: the edge is dropped, `target_dead`) or `cancel`.

**Question:** `open` (deadline now + 5 min) to `claimed` (lease: deadline = claim + 5 min) or
`answered`; `open` or `claimed` past its deadline becomes `open` at the owner's parent
(`escalated`); `withdrawn` when the asker's task ends or by `cluster withdraw`. A lost lead's own
questions are not withdrawn while its order is live: they wait for its replacement, however long
a usage limit or a pause delays it, and move to it; they go when the order ends (`lead_lost` when
the lead was given up, else `order_ended`). An owner session
that ended hands it at the next tick to its replacement (a replaced lead's successor) at the same
level, else one level up (`owner_lost`). Owned by `client`: no deadline, never answered by itself;
open past 5 min, its order shows as waiting on the user. The depth cap
of 5 sends a question to `client` at level 5; v0 chains have two levels (worker, lead), so it binds
only with v1 sub-leads.

**Session:**

| State | Next |
|---|---|
| `spawning` | `working`, `idle`, `parked`, `ended`, `lost` |
| `working` | `idle`, `parked`, `ended`, `lost` |
| `idle`, `parked` | `working`, `ended`, `lost` |
| `ended`, `lost` | Terminal |

**Command:** `pending` to `applied` or `failed` (`command_failed`); a synchronous refusal is
inserted `failed`. **Edge:** `active` to `dropped` (`edge_dropped`).

**Internal PR** (`prs.state`, a mirror of GitHub written only by the supervisor's polling;
`pr_state`): `open` to `merged` or `closed`; `closed` to `open` (reopened); `merged` terminal.
`ci_state` (`pending`, `green`, `red`, `timeout`), `test_state` (same values) and `review_state`
(`none`, `assigned`, `pass`, `fail`) are supervisor-written columns without a machine.

### 2.5 `status`

`{contract, as_of, projects: {<p>: {live_count, held: [order_id, oldest first], clusters: [{order_id,
cluster_id, title, state, reason, main_pr, tasks: [{task_id, kind, state, pr, sessions}],
sessions, questions, prs, rounds, totals}], edges}}}`; a cluster's `sessions` are those without a task (the
lead). Additive (3.8 "Who hears an answer"): each open question carries `escalated_by`, and a cluster
carries `answers`, its latest 20 answered questions oldest first: `{question_id, asker_session_id,
asker_role, escalated_by, answered_by, answered_by_role, answered_at, asker_delivered_at, lead_notice:
{message_id, delivered_at, via} | null}` (the latest notice, a follow-up's included; null: none
was sent, or the question predates it). Additive: a paused cluster (`paused`, or a pause held in place) carries `pause: {reason, since,
held_in_place, lifted_by (cluster | resume), until, detail}` (never on an ended order), a `held` one `held_why: {reason (cap |
max_ready | release_pending), since, position, live_count, cap, ready_for_main, max_ready,
depends_on_unmet, detail, config_source}` (`ready_for_main` counts an experiment's ready arms once; a
held arm explains its whole experiment, section 4: under `cap`, `detail` says `experiment <exp_id> needs
<K> slots (cap = <cap>)` or `experiment <exp_id> waits for <K> free slots (<live>/<cap> live)`; additive `stranded: true`, with `reason`
`release_pending`, on an arm whose experiment can no longer start together, `detail` saying why and
what to run), the cap and `max_ready` those the client loop published, else `client.toml`'s (docs/client.md). `edges` are the project's active edges whose dependent's order has not ended (as the UI's
graph): a merged, cancelled or failed order's edges stay in the store as history, not shown. Each
edge is `{edge_id, kind, from_type, from, to_type, to, paths}` plus, additive, `level` (`task` |
`order`) and `blocking` (it holds its dependent now, as the UI graph's). A cluster in `finishing`
whose PR to the default branch is held by order-level edges (3.9) carries, additive, `waiting:
{reason: "orders", since, waited_s, on: [{order_id, title, state, main_pr, url}], edges: [{edge_id,
kind (observed | declared), level, from, from_type, to, to_type, to_order, paths, created_at}],
detail}`: `on` the blocking orders (their final PR when they have one), `edges` what caused it,
`since` when the wait began (the merge queue's record, `meta` `queue/<id>/order_wait`, else the
later of the order's last entry into `finishing` and the earliest holding edge), `detail` the
`wait_reasons` line plus what clears it (that PR merging); `waited_s` counts only time the order
was not paused or held in place, `paused_s` the rest since `since`. One source with `wait_reasons`
(`graph._waits`); it never changes when an edge is drawn or satisfied. A `running` or
`finishing` cluster, not paused nor held in place, with no progress for the client's
`stall_minutes` (default 30) of unpaused time carries, additive, `stalled: {since, minutes,
waiting_on, detail}` (3.10 "Stalls": the same as `cluster doctor`'s `stalls`). A cluster one of whose
session verbs the harness permission check refused (3.7) carries, additive, `denied_calls: [{reason:
"harness_permission_denied", verb, chars, at, session_id, role, hint}]`, the latest refusal of each
verb, `hint` one line on what to do (for a verb that takes `--draft`: the whole text in
`cluster draft` parts, then the verb once with `--draft`; 2.2); an entry goes when a later call of
that verb by one of the order's sessions is applied, and an ended order shows none. `clusters` holds the project's non-terminal orders; `--order` shows that one, terminal or
not. One read snapshot. A session object: `{session_id, role, state, start_context,
last_wake_calls, last_wake_reads, usage, cache_hit_rate, resumes, resume_cache_writes,
vendor}`. A vendor that reports usage once per turn, never per model call
(`vendors.PER_TURN_USAGE`: agy), keeps `start_context` and `last_wake_*` null; the UI and the
report show them `n/a` by the session's `vendor`.
Never settings, env, prompts or transcript text. A session's `usage` (its running totals) keeps
cache hits and misses apart: `input` (uncached), `cache_read` (hits), `cache_write` (misses
written) with `cache_write_5m` / `cache_write_1h` (the transcript's `cache_creation` split),
`output`, `api_calls`, and `resume_cache_writes` (the first call's cache write of each turn a new
prompt started after the first: a cluster session gets a prompt only by a resume, so each is a
cold resume's cost). The split and the list are null for a session counted before they existed.
`resumes`: every resume of the session, whatever its cause (`session` events with reason
`resumed`: one moves an idle or parked session to `working`, a reconcile resume of an
interrupted session keeps its state), the same resumes `resume_cache_writes` lists.

**Review telemetry** (additive; derived from the store, nothing new is written but the `reviewed`
event and the `session` event's `counted`; `src/cluster/telemetry.py`). Missing data is null,
never estimated. A PR object also carries:

| Field | Meaning |
|---|---|
| `review_rounds` | verdicts given on it (its applied `review` commands, so older orders count too) |
| `reviews` | `[{round, verdict, findings, reviewer_session_id, started_at, verdict_at, duration_s, reviewer_usage}]`, oldest first; `findings` null when not given, `reviewer_usage` a reported usage (below) or null when none was counted. `started_at`: when that review started, the reviewer session's spawn for the PR (its row's `created_at`, else the `reviewed` event's `started_at`, else the session's first event; null when none, or when later than the verdict); `verdict_at`: when the `review` verb ran; `duration_s` = verdict_at - started_at |
| `ci_red_repairs` | its moves to `repair` with reason `ci_red` |
| `ci_red_repair_time_s`, `ci_red_repair_time_net_s`, `ci_red_repair_time_paused_s`, `ci_red_repairs_open`, `ci_red_repair_spans` | additive: those repairs timed. Each runs from the task's move to `repair` (`ci_red`: the queue sends it back to its worker) to its next move to `in_queue` (the repaired head pushed and delivered, CI pending again: `repaired`); one with no later push runs to the task's end (`failed`, `cancelled`) or the order's end / now and is `open` (counted in `ci_red_repairs_open`). Gross, then split by the order's pauses (`orderwait.pauses`): net + paused = gross. `ci_red_repair_spans`: `[{task_id, since, until, outcome, open}]`. A per-PR figure: in `cost.phases` only the part that falls in `work` is `work.ci_repair_internal_s`. `totals` sums the four numbers over the task PRs |
| `review_blocked_s`, `review_blocked_episodes`, `review_stalled_s`, `review_stalled_episodes`, `review_active_s`, `review_episodes_end_unknown` | additive (a SUM per review, not the phase's union; flags with no known end are counted in `review_episodes_end_unknown`, never timed): `review_time_net_s` split by its reviewers' flag episodes ("Order phases", sub-parts): the seconds of each review (start -> verdict, the order's pauses taken out: the pause wins) its reviewer session was flagged `blocked` / `stalled`, the episodes that gave it a second, and the rest (`active`); summed over its reviews, and per round and order over the reviewed PRs. Null when a review's start is unknown, or, with `review_sessions_reason: no_session_events`, when the order has no `session` event (its sessions' history is not in the store), never 0 |
| `redrives` | additive: its `review_redrive` events, each a reviewer that would not act woken or replaced by code (3.10 "Review re-drive"); never a review round, which only a verdict makes |
| `opened_at` | the row's creation (`delivered`) |
| `first_review_at` | kept for compatibility, meaning unchanged: the first verdict (= `first_verdict_at`) |
| `first_review_started_at` | when its first review started (the first review's `started_at`, never a verdict time) |
| `first_verdict_at` | the first review's `verdict_at` |
| `merged_at` | when its merge was recorded: its first `integrated`, `merged` or `pr_state` merged event, at the latest `ts` among the order's events up to and including it (ids are commit order; the queue once stamped a tick's events with the tick's start, before the merge they record). A pass verdict is never later than the merge it allowed |
| `review_time_s` | the sum over its reviews of verdict_at - started_at |
| `wait_before_review_s` | opened_at -> first_review_started_at |
| `repair_time_s` | the sum over its failed reviews followed by another review of the next review's started_at - the failed verdict_at (0 when none failed) |
| `review_time_net_s`, `review_time_paused_s` | additive: `review_time_s` split into the part the order was not paused (net) and the part it was (`orderwait.pauses`, as on main): net + paused = `review_time_s`; null when it is. A per-PR figure: PRs reviewed at once each count the same seconds, unlike `cost.phases` |
| `repair_time_net_s`, `repair_time_paused_s` | additive: the same split of `repair_time_s` (the review repair). Rule against `cost.phases`: this PR's fail -> next review counts here whatever else the order did; in the phases, a second the order was also repairing a red PR to the default branch is `ci_repair` (CI repair wins), so the two can differ. The CI-red repair of the PR to the default branch is an order-level figure: `cost.phases.ci_repair` |

The three durations are seconds, null when a time they need is null (all null with no review).

A cluster also carries `rounds` and `totals`. Round 1 (`kind: build`) starts at the release
(`cluster_state` `held` to `starting`); each later round (`kind: feedback`) at a `cluster_state`
with reason `feedback_review` (client review feedback accepted on the PR to the default branch,
with its `client_feedback`; feedback mailed while a round runs starts none). A round: `{round, kind,
started_at, ready_at` (its first `ready_for_main`), `sessions` (created in it, by role), `usage`
(by role, the sum of `counted` of the `session` events in it; null for a role with older events),
`prs` (internal PRs opened in it), `review_rounds` (verdicts given in it), `reviewed_prs,
first_pass_prs, first_pass_rate}` (of its PRs reviewed at least once, those whose first verdict was
`pass`; null with none). `totals`: `{rounds, prs` (internal), `review_rounds, reviewed_prs,
first_pass_prs, first_pass_rate, ci_red_repairs, redrives` (additive), `sessions, usage` (by role, from the sessions'
running totals), `usage_total` (all roles), `sessions_without_usage}` (by role: sessions no usage
was ever counted for). Additive: `estimated_usd` (by role) and `estimated_usd_total` ("Estimated
dollars" below), and `usage_total_with_client` / `estimated_usd_total_with_client` ("Client
lead" below); `usage_total` keeps its meaning (the cluster's own sessions only). A round also has
`usage_total` (null when a role's is). A round and
`totals` also carry `review_time_s, wait_before_review_s, repair_time_s`: those of their PRs
reviewed at least once, summed (null when one's is null, or none was reviewed).

A **reported usage** (everywhere above, and in `cluster report`): `{input` (uncached input),
`cache_read` (cache hits), `cache_write` (cache misses written), `cache_write_5m, cache_write_1h`
(null when unknown), `output, api_calls, cache_hit_rate}` with `cache_hit_rate` = cache_read /
(cache_read + cache_write + input), null when that is 0.

**What an order's usage counts** (`totals.usage` and `usage_total`): every session row of the
order, whatever its role (`lead`, `worker`, `reviewer`, `integrator`), from its running total.
Each is counted from its main transcript at every turn end and once more when it is stopped,
ends or is lost (`sessions.record_usage`), so a lead's turns spent waiting (`cluster wait` wakes,
resumes) are counted like any other: every API call in the file, cache reads included. Not
counted: `<synthetic>` and API-error entries (not calls); the sessions' own subagent transcripts
(`<session>/subagents/*.jsonl`: counted apart, 2.5 "Subagents of cluster sessions", in the additive
`..._with_subagents` totals, never in these); a session whose transcript path was never recorded
(no hook fired: `sessions_without_usage` counts those by role); usage past a transcript switch
(`counted_path`); and, until this change, the client-side project lead, which runs outside the
cluster.

**Client lead** (additive; read from the thin client's `client/state.json`, never written by
the cluster; docs/client.md "Lead cost"). A cluster in `status`, and `cluster report --order`,
carry `client_lead`: null when the client has not measured the lead (no loop has read a lead
transcript), else `{usage` (a reported usage; `api_calls` may be fractional: a call split between
n orders counts 1/n, kept exactly by the client and rounded to 4 places here; the text form
shows it whole, `~` marking a rounded share, except on the `--orders` reconciliation identity,
which shows 2 decimals and notes `(terms rounded)` when they no longer add up on screen),
`subagent_usage` (the part the lead's subagents spent; additive, the same part as its own
line: `subagents: {usage, by_model, estimated_usd}`: cold reviewers of the final PR and the
like), `by_model` (`{model: {input, output, cache_read, cache_write, cache_write_5m,
cache_write_1h, cache_write_unsplit, api_calls}}`), `sessions`
(`[{session_id, name, first, last, calls, lead}]`: the sessions seen for the order, and those
whose turns were attributed to it; `lead` whether it is the project's lead), `estimated_usd`,
`unpriced_models`, `other_sessions` (null, or `{usage, estimated_usd, sessions}`: the turns
naming the order in sighted sessions that are not the project's lead; in no total), `read_at}`.
Its `totals` add `usage_total_with_client` (`usage_total` plus the lead's usage; equal to it when
not measured) and `estimated_usd_total_with_client` (null when either part is). Per project,
`status`'s `projects.<p>.client_lead` and `report`'s `client_lead_project`: `{attributed,
unattributed, total` (reported usages: attributed + unattributed = total, field by field = every
call of the project's lead transcripts since the client began reading them), `estimated_usd:
{attributed, unattributed, total}, sessions` (the lead sessions), `missing_transcripts,
skipped_lines` (transcript lines too long to read), `unpriced_models, other_sessions`,
`ignored` (a reported usage: turns naming no order in sighted sessions that are not a lead),
`uncounted` (a reported usage: calls past the client's bound on counted ids, an under-count),
`read_at`, additive `subagents: {attributed, unattributed, estimated_usd: {attributed,
unattributed}}` (the lead's subagents, part of the two above: on the project's orders, and the
class attributable to no order)`}`. Summed over the projects, attributed + unattributed + other_sessions + ignored +
uncounted = every distinct call the client read.
Which sessions are a project's lead, and how turns name orders: docs/client.md "Lead cost". `report --json` also carries `prices` (the price
table's `as_of`, `source`, `note`, `file`). The human-readable report prints one `client lead`
line, the order total with it, and a `project lead` footer.

**Estimated dollars** (additive). `estimated_usd` everywhere is the tokens at list prices per
model and token class (input, output, cache read, cache write 5m and 1h) from
`src/cluster/prices.toml` (dated, with its source), replaced as a whole by
`$CLUSTER_HOME/prices.toml` when present. It is an estimate: usage under a Claude plan is not
billed this way. It is null, never a guess, for a model the table does not list, for cache writes
counted without their 5m/1h split, and for a session counted before it kept counts per model:
a session's stored `usage` now also keeps `by_model` (the same per-model counts; null for a
session counted before it existed).

**Subagents of cluster sessions** (additive; `src/cluster/subagents.py`). A cluster session may
start Claude Code subagents, each with its own transcript under `<the session's transcript
without .jsonl>/subagents/*.jsonl`. The supervisor's `subagents` stage (after `turns`) counts
them, apart from every session count, with one budget per tick for every order together:
`subagent_tick_bytes` (default 8 MiB, the cursor checks included) and `subagent_tick_s`
(default 0.25 s), supervisor `Config`. What is left resumes at the next ticks. Orders take
turns: live orders first, then ended orders with work left, each least recently served
first, and while an ended order waits a quarter of every tick's bytes and time is kept for
ended orders (they always drain); a file stopped before a whole line fit is served first at a
later tick, with the whole budget. A session's subagent directory is listed again only when
it changed (its inode or mtime), each entry listed charged 256 bytes of the budget. A session is read again whenever it was counted since (its `mark`: last turn end,
state, transcript offset and path) and for as long as one of its files has bytes left
(`pending`), whatever its turns do: an ended session is read to its end. Each file is read
incrementally from a cursor (offset, inode, digests of the bytes before it and of its first
256 bytes; a file replaced,
shortened or rewritten is read again from its start), with the thin client's line parser and
call digest (`leadcost.parse_call`, `message_key`). Each call counts once, by its 8-byte
`message.id` digest, across every subagent file of every session of the order: a resumed or
forked session copying a file counts nothing twice, and a path reachable from two sessions is
counted under the first that found it. At most 100,000 ids per order: past it a call is
`uncounted` (a gap). The ids and the cursors are read at one version of the order's state and
written only if it is still at that version, in one write transaction (compare-and-set), so two
counters never both count a call: the loser drops its read and reads again. Nothing fails the
tick, and nothing is silent:

- a line longer than the tick budget is skipped (`skipped_lines`);
- a file past `subagent_file_cap` bytes (default 256 MiB) is read no further (`capped`, its
  bytes left reported);
- an unopenable file is `missing`;
- the bytes of a file known at its last sight and never read are recorded lost whenever they
  can no longer be read where they were: the file is gone, shorter than at its last sight
  (what it shed down to the cursor), or replaced (another inode, other bytes before the
  cursor, or back after it was seen gone). Every byte ever seen is counted, still to read or
  recorded lost. Recorded loss (`lost_files`,
  `lost_bytes`) only grows: a file that comes back is read again whole, its calls already counted
  skipped by id, and the loss stays recorded. A file gone after it was read to its end lost
  nothing;
- any other error is kept on the order's state (`error`, cleared by the next read that goes
  through) and the stage goes on with the other orders.

Meta (additive) holds:

- `subagents/<order_id>`: `{v, since, done, error, sessions: {session_id: {mark, pending,
  error}}, files: {path: {session, agent, offset, end, size, ino, tail, skipping, need, capped,
  missing, resets, head, lost, lost_bytes, skipped_lines, uncounted, by_model, first_at, last_at}}}`.
- `subagents/<order_id>/seen/<v>`: the ids that write `v` counted, base64 of 8-byte digests. The
  counter keeps them in memory and loads only the versions it has not seen.

Once the order has ended (`merged`, `cancelled` or `failed`, which no order leaves) and nothing
is left to read, its id rows are deleted (a key range on the meta primary key) and the state
keeps its totals and cursors (`done: true`); a done order is not read, nor looked at, again. An
order that ended before this existed is never read (no backfill). The existing usage fields keep
their meaning (each session's own transcript). `totals` adds:

- `subagent_usage` (by role);
- `usage_total_with_subagents`;
- `estimated_usd_subagents` (by role; null for a role with a counted session whose subagents were
  never read);
- `estimated_usd_total_with_subagents`.

`report`'s sessions add `subagents`: `{usage, by_model, estimated_usd, files, missing,
skipped_lines, uncounted, capped_files, capped_bytes, pending, pending_files, pending_bytes,
lost_files, lost_bytes, error}`, or null when never read.

**Order cost** (additive; `src/cluster/ordercost.py`; `report --order`'s `cost` and one object
per order of `report --orders`). One auditable list-price figure per order, built only by the
report verb from the store and, read-only, the client's state (the supervisor never builds it nor
reads that state). Meant for orders whose sessions ran with per-model counts; older sessions show
as gaps, never as backfilled numbers. Fields:

| Field | Meaning |
|---|---|
| `order_id, project, title, state` | the order |
| `pushed_at, released_at, first_session_at, merged_at, ended_at` | its push (`created_at`), release, first session's creation, its move to `merged`, its move to any end (`merged`, `cancelled`, `failed`); null when not (yet) there |
| `wall_s` | push to end (now while it runs) |
| `held_before_release_s` | push to release |
| `paused_usage_limit_s`, `paused_other_s` | pauses and holds in place (`orderwait.pauses`' spans, split where a pause changes reason) whose reason is `usage_limit`, and all others |
| `waiting_on_orders_s` | as `waited_on_orders_s` (unpaused time held at `finishing` by other orders) |
| `ready_for_main_s` | unpaused time at `ready_for_main`, waiting for the human merge |
| `working_s` | `wall_s` minus the union of the spans above (held before release, paused, at `ready_for_main`, waiting on orders), each second counted once where they overlap |
| `usd_total` | the priced parts summed; null, never 0, when no call could be priced |
| `usd_complete` | nothing is missing from `usd_total`: every session that worked on the order (the cluster lead, workers, reviewers, the integrator and all their subagents) is counted and priced, and the project lead's turns that NAME this order are counted and priced. It says nothing about the project lead's usage that names no order: that is a project figure (`report --orders`' `reconciliation.projects`), never a gap of an order. True when every call read was priced and `known_gaps` holds no reason that makes the figure incomplete (the list below says which do: all but `no_usage_measured`; an order not yet ended is incomplete, `order_still_running`, its figure still growing). Else `usd_total` is the priced part and `known_gaps` says why; the text listing marks it `*`. Not the same as `estimated`: complete = nothing missing, estimated = some of it is apportioned or list-priced |
| `usd_cluster` | the cluster roles' part |
| `usd_by_role` | `{lead, workers, reviewers, integrator, client_lead}` (and any other role by name): `{usd, subagents, sessions}`; `usd` includes its `subagents` part; 0.0 for no call, null for calls none of which is priced |
| `roles` | per cluster role: `{sessions, usage, usd, own: {usage, by_model, usd}, subagents: {usage, by_model, usd}}` |
| `client_lead` | null when not measured, else `{usage, by_model, usd, subagents: {usage, by_model, usd}}` (the project lead's share, its own subagents apart) |
| `tokens_by_class` | `{input, cache_read, cache_write, cache_write_5m, cache_write_1h, output, api_calls}` over every contributor (calls may be fractional: the client lead's) |
| `models` | per model: its counts and `estimated_usd` |
| `estimated` | true when any part is an estimate or split share: the client lead's share is apportioned (each lead turn's cost split equally among the orders it names), so it stays `estimated` even when `usd_complete` is true; the cluster sessions' own and subagent transcripts are measured. Every dollar is a list-price estimate either way |
| `coverage` | `contributors` (each session `{kind: session}`, each counted session's `{kind: subagents}` (with `files, missing, skipped_lines, uncounted, capped_files, capped_bytes, pending_files, pending_bytes, lost_files, lost_bytes, error`), and `{kind: client_lead}`, each with `status`: `measured`, `partial` or `missing`, and its `gaps`), `sessions`, `sessions_with_usage`, `sessions_ratio`, `calls_read`, `calls_priced`, `calls_priced_ratio` |
| `known_gaps` | sorted reasons, below |
| `lead_spend` | the cluster lead's spend `waiting` (paused, held in place, waiting on other orders, at `ready_for_main`) versus `working` (`{api_calls, input, cache_read, cache_write, output, usd, usd_complete}` each), `unplaced` (`{api_calls, usd}`: lead calls with no time to place them, e.g. counted before `counted` existed), `estimated: true`, `method`. Each counted chunk of a lead transcript (a `session` event's `counted`) is spread evenly over `calls_first_at`..`calls_last_at` (else placed at the event's time), each lead subagent file over its first..last call; the share inside waiting time is `waiting`. A chunk's dollars: at its model's prices when the session ran one model, else its share by calls of the session's dollars |
| `prices_as_of` | the price table's date |
| `phases` | additive: the order's life split into phases, net of pauses ("Order phases", below) |

`known_gaps`, each with whether it makes `usd_complete` false ("incomplete") or not:

| Gap | Meaning | Incomplete |
|---|---|---|
| `session_without_transcript` | a cluster session with no counted usage | yes |
| `pre_feature_session` | counted before per-model counts: tokens kept, not priced | yes |
| `model_unpriced` | a model the price table does not list: its calls are not priced | yes |
| `cache_write_unsplit` | cache writes without their 5m/1h split: not priced | yes |
| `subagents_not_counted` | a session whose subagents were never read (its order ended before subagent counting existed) | yes |
| `subagents_pending` | subagent bytes not read yet, read at the next ticks | yes (until read) |
| `subagents_capped` | a subagent file past `subagent_file_cap`: its rest is never read | yes |
| `subagents_lost` | bytes of a subagent file known and never read, then gone, truncated or replaced | yes |
| `subagents_unreadable` | a subagent file never read, or a read error | yes |
| `subagents_uncounted` | subagent calls past the per-order id bound | yes |
| `skipped_lines` | over-long lines skipped in a subagent file of the order's sessions, in a project lead transcript in a period overlapping the order's life, or in a lead subagent file spawned by a turn naming the order (below) | yes |
| `client_not_measured` | no client state: the client lead's share is unknown | yes |
| `lead_not_sighted` | the client measured the lead but nothing was attributed to the order | yes |
| `lead_transcript_missing` | a project lead transcript gone with data possibly never counted, from a period overlapping the order's life (below); one seen read to its end and quiet for a day before it went lost nothing and is no gap | yes |
| `lead_calls_uncounted` | project lead calls past the client's id bound whose turns named the order, or calls of unknown turns counted while the order lived (below) | yes |
| `lead_subagents_lost` | a project lead subagent file gone with data possibly never counted, spawned by a turn naming the order (by time when that turn is not known) (below) | yes |
| `order_still_running` | the order has not ended: its figures still grow | yes, until it ends. A `cancelled` or `failed` order with everything counted is complete, like a merged one: its cost is final |
| `no_usage_measured` | no call was measured for the order | no (`usd_total` is null) |

What the client lost of a project lead's transcripts and their subagent files is a gap only of the
orders it could concern (`leadview.lost_gaps`), never of every order of the project for good.

- A file found gone (`gone_at`) counts as read to its end only when the last read that saw it had
  read it to its end, with no open turn, and it had then been unmodified for `GONE_QUIET_S` (one
  day: `quiet`). Claude Code's retention (`cleanupPeriodDays`, whole days) deletes only files idle
  that long. A file gone otherwise may have grown after the last read: the data it possibly took
  covers the period from that read's view of it (its mtime then; the last line read when bytes
  were left unread; an open turn's start when earlier) to the time it was found gone
  (`lost_periods: [{from, until}]`, `from` null when unknown). With the loop polling every minute
  that period is normally short. The one loss no rule can see: a file seen quiet for a day,
  appended to, then deleted before the next read.
- Over-long lines skipped in a lead transcript keep the period they were written in
  (`skipped_spans`: after the last line read before them, up to the file's mtime).
- A lead subagent file gone with data possibly uncounted (`lead_subagents_lost`), or with
  over-long lines skipped (`skipped_lines`), concerns exactly the orders of the turn that spawned
  it, by time only when that turn was not known yet.
- Calls past the id bound keep the orders their turns named (`named`: a turn naming none is no
  order's).

A period concerns an order when it overlaps the order's life: from its push to the later of its
end (now while it runs) and the client's last counted lead call naming it, widened by `SKEW_S`
(5 minutes) on both sides for clock skew between the client and the store, and after the end by
the client's `lead_settle_minutes` (recorded as `lead_usage.settle_s`; 10 minutes when absent),
the time a lead usually takes to wrap up an order. Lead turns naming an order later than that
tail are counted when read, but cannot be detected when lost. An unknown start counts as
overlapping every order pushed before its end; data a client marked before it kept these fields
counts up to the time it is next read. So an order is never complete when lost data could name
it, and orders pushed after the loss are not marked. The project lead's turns naming no order are
not a gap (the former `lead_turns_unattributed_in_project` is gone): they are no order's by
definition, and `report --orders` reports them once per project.

**Order phases** (additive; `src/cluster/phases.py`; `cost.phases`). Every second from the
order's push to its end (now while it runs, `open: true`) is in exactly one phase, the first rule
that matches winning: `held` (push -> release); `waiting_on_orders` (a wait on other orders,
`orderwait`); then by state, `paused` counting as the state it paused: `waiting_for_merge`
(`ready_for_main`), `finishing`, and inside `starting`/`running`: `ci_repair` (the PR to the default
branch turned red, `finishing -> running` with reason `ci_red`, until the order's next move to
`finishing`, i.e. the lead's `complete` putting the repaired head back in CI, or its end),
`review` (a review under way on any of its PRs: reviewer spawn -> verdict), `review_repair` (a
failed verdict -> that PR's next review start), `work` (the rest). CI repair wins over a review or
a review repair under way at the same second, so a PR's `repair_time_net_s` can exceed the
order's `review_repair`. Each phase is `{net_s, paused_s}`: its seconds the order was not paused
and those it was (pauses and holds in place: `ordercost.pause_spans`, the derivation the order
cost's `paused_*_s` use, run on the phases' event view below). Fields besides the phases:
`basis`, `open`, `wall_s`, `paused_s` (every paused second, = the sum of the phases' `paused_s`
plus any unplaced), `paused_usage_limit_s`, `paused_other_s`, `ci_repairs` (times the PR to the
default branch turned red), `ci_repairs_completed` (those followed by a move back to
`finishing`), `ci_repair_spans` (`[{since, until, net_s, paused_s, outcome}]`, outcome `repaired`,
`open`, or the end state when the order ended first, e.g. `cancelled`; a span is clamped to the
order's life, never reversed), `ci_unattributed_moves` (moves from `finishing` back to `running`
naming no reason: not attributed to CI, their span `unplaced_s`), `review_repairs`, `complete`
(no null phase and no unattributed move), and `reconciliation`.

`reconciliation`: `{identity, sum_s, unplaced_s, difference_s, balanced}`: the phases' `net_s` +
`paused_s` + `unplaced_s` = `wall_s` (within 1 s of rounding); and `vs_cost_fields` (each of
`wall_s`, `held_before_release_s` (held net + paused), `paused_s` (against `paused_usage_limit_s` +
`paused_other_s`), `waiting_on_orders_s`, `ready_for_main_s` (`waiting_for_merge` net) and
`working_s` (`work` + `review` + `review_repair` + `ci_repair` + `finishing` net) as `{phases,
cost, difference_s}`) with `agrees_with_cost_fields` (every difference within 1 s).

Event times: the phases read the order's `cluster_state` events in commit order with each time
raised to the one committed before it when it is earlier (the queue stamps a move with its
tick's start; other writes use the clock), so no phase is negative. Only the phases read that
view. The order cost's older fields, `orderwait.pauses` / `unpaused` / `last_unpaused` and
everything the supervisor decides read the raw times exactly as before, so on skewed events the
net phases and those gross fields can disagree slightly: `vs_cost_fields` reports each
difference (for example `wall_s` 700 against 650 when the merge event was stamped 50 s before
the move it follows) and `agrees_with_cost_fields` is false. Whether the legacy path should handle
skew too is a separate change, not this one.

What the store does not have is null with a reason, never 0, and its seconds are `unplaced_s`:
`{net_s: null, paused_s: null, reason}` with reason `no_state_events` (no `cluster_state` event:
every state-derived phase) or `review_start_unknown` (a review whose start is unknown: `work`,
`review`, `review_repair`). Cost: one sort of the span boundaries, then one pass.

**Sub-parts** (additive; not phases). Two phases carry a breakdown of their own `net_s`, computed
in the same pass: a sub-part never moves a second from one phase to another, never exceeds its
phase's `net_s`, and leaves every phase's `net_s`/`paused_s`, the identity and every other field
as they were. A paused second is in no sub-part (the pause wins); a sub-part of a null phase is
null.

- `work.ci_repair_internal_s`: the `work` seconds in which an internal task PR's CI-red repair
  was under way. A repair: the task's `task_state` move to `repair` with reason `ci_red` (the
  queue sends it back to its worker) -> its next move to `in_queue` (the repaired head pushed
  and delivered: CI pending again), or, with no later push, -> its end state (`failed`,
  `cancelled`) or the order's end / now (`open`). `work.ci_repairs_internal` counts the repairs
  (= `totals.ci_red_repairs`), `work.ci_repairs_internal_open` those open. Seconds of a repair
  that fall in another phase (a review of another PR under way, a pause) stay there: the PR's own
  `ci_red_repair_time_*_s` count the whole repair. The final PR's CI repair stays the
  `ci_repair` phase; the report's CI repair time is the two added.
- `work` and `review`: `blocked_s`, `stalled_s` (with `blocked_episodes`, `stalled_episodes`: the
  episodes that gave the phase at least one second) and `active_s` = `net_s` - `blocked_s` -
  `stalled_s`. The seconds a session of the phase's roles (`review`: reviewers; `work`: workers
  and integrators; a lead's flags are not counted) was in a flag episode for `blocked` (the roster
  said `blocked` for `BLOCKED_WINDOW_S`) or `stalled` (`working` with no hook activity for
  `STALL_S`); blocked wins over stalled at the same second. An **episode** is read from the
  `stalled` events (`sessions._watch`, reasons `blocked` / `stalled`, `surfaced: true` re-reports
  left out; the other reasons, such as `review_stuck` or `worker_idle`, are not flags of a running
  turn) and their `stall_cleared` events (the events table): a flag with its clear (the same
  session, `since` = the flag's time) runs flag -> the clear's `until`. A clear with
  `end_estimated` (a restarted supervisor guessed the end) is never added to `blocked_s` /
  `stalled_s` nor taken from `active_s`: it is counted in `episodes_end_estimated` and its
  seconds (the same union, the pause winning) reported apart as `end_estimated_s`. Without a clear (events from before `stall_cleared`): per
  session, sorted by time (a few seconds out of order are read in time order), consecutive flags
  for the same reason each at most `EPISODE_GAP_S` = 180 s after the one before are one episode,
  first -> last (the old once-a-minute `blocked` loop: 66 s apart on the live case). A SINGLE flag
  with no clear has an unknown end: it is counted in `episodes_end_unknown`
  (`episodes_end_unknown_reason: episode_end_unknown`), its time is null and left out of
  `blocked_s` / `stalled_s`, never stretched to a verdict or to now. Except an open episode: on an
  open order, the newest flag of a session still live (no `session` event ended it), with no
  clear yet, runs to now and is `open`. The detection delay before the first flag
  (`BLOCKED_WINDOW_S`, `STALL_S`) is not counted. With no `session` event at all for the order
  (orders from before they were recorded) these are null with `sessions_reason:
  no_session_events`, never 0.
- **Union vs sum.** A phase's `blocked_s` / `stalled_s` is a UNION over its sessions: a second in
  which two reviewers are blocked counts once, and never more than the phase's `net_s`. The
  per-PR `review_blocked_s` (and `review_stalled_s`, `review_active_s`) and their `totals` are a
  SUM per review and per PR: the same second counts once per review it falls in. They agree when
  reviews do not overlap; otherwise the totals can exceed `cost.phases.review.blocked_s`.

The report prints a phase whose session was flagged as "active (+ blocked, stalled)", and the CI
repair time as the final PR's plus the task PRs'.

Field names: `review_time_s`, `repair_time_s` and the order cost's time fields keep their meaning
and values (gross: `status`, the golden report test and these docs read them); the net figures
are new fields (`*_net_s`, `*_paused_s`, `phases`). Seconds, as every duration of the contract.

`report --orders` adds `phase_aggregates: {basis, overall, projects: {<project>}}`: per block
`orders` and `open_orders` (open orders are included, measured to now), per phase (and `paused`)
the NET seconds `{orders, total_s, mean_s, median_s, excluded_null}` (an order whose figure is
null is left out of that phase and counted in `excluded_null`), and `ci_repairs`, their sum.
Additive: `subparts: {work: {ci_repair_internal, blocked, stalled, active, ci_repairs_internal,
ci_repairs_internal_open, blocked_episodes, stalled_episodes, episodes_end_unknown, end_estimated,
episodes_end_estimated}, review: {blocked, stalled, active, blocked_episodes, stalled_episodes,
episodes_end_unknown, end_estimated, episodes_end_estimated}}`, each time figure in the same `{orders, total_s, mean_s,
median_s, excluded_null}` form and each count a sum.

`report --orders` adds `reconciliation: {cluster, client_lead, projects}`. `cluster` (`kind: sum_of_parts`): per project and
`overall`, `store` (every cluster-session call of the listed orders, own transcripts and
subagents, summed straight from the store) against `sum_over_orders` (the cost objects'
roles), `balanced` when equal. It checks the cost objects' arithmetic, not the counters: that the
store holds every call of the transcripts is the counters' guarantee, which the tests check
against an independent recount of hand-written transcripts. `client_lead` (null when not measured; `scope: all_time`, the
client's buckets are not dated): per project the buckets `attributed_to_orders, unattributed,
other_sessions, ignored, uncounted`, their `sum`, `attributed_to_listed_orders` and
`estimated_usd`; `overall` the same over every project plus `read` (the client's independent count
of every distinct call read, `lead_usage.read`; on a client state from before it, it starts from
the buckets' sum, `read_since`) and `balanced` (the sum equals `read` exactly, tokens and calls).

`projects` (additive; nothing disappears by moving lead usage off the orders): `period: {orders:
"pushed in the window", client_lead: "all_time"}`, `client_lead_read_at`, and per project (and
`overall`, the listed projects summed) `orders` (the listed orders' `tokens_by_class` and
`usd_total` summed, `orders`, `orders_usd_complete`), `lead_not_tied_to_an_order` (the project
lead's turns naming no order: `{usage: {input, cache_read, cache_write, output, api_calls}, usd,
estimated_usd, unpriced_models, period: "all_time", read_at, measured}`), `leftovers` (every
project-level part no listed order holds, each `{usage, usd}`: `lead_not_tied_to_an_order`,
`lead_on_unlisted_orders` (lead turns naming orders outside the window), `other_sessions`,
`ignored`, `uncounted`), `sum_of_parts` (orders + leftovers), `reconciled_total` (rebuilt apart
from the cost objects: every cluster session of the listed orders straight from the store, own
transcript and subagents, plus every client-lead call of the project), `difference_usd` and
`balanced` (tokens, calls and calls priced equal on both sides, dollars within a cent, or null on
both). Each part is `{usage, usd, calls_priced, usd_partial}`: `usd` the priced part, null (never 0)
when the part has calls and none could be priced, `usd_partial` when only some were; the text
listing shows `- (unpriced)` and `(partial)`. The text listing prints one "lead usage not tied to an order" line per
project and the identity per project and overall. `report --order`'s `client_lead_project` adds
`scope: "all_time"`.

## 3. Internals

### 3.1 Files and store

```
$CLUSTER_HOME/
  cluster.db  supervisor.lock  supervisor.log  client.lock  client.toml
  prices.toml       # optional: replaces the shipped list-price table (2.5 "Estimated dollars")
  client/state.json client/tick.json client/lead_calls.jsonl   # the thin client's own state (docs/client.md)
  bundles/<name>/<version>/{manifest.json, agents/*.md}
  hooks/session/pre-push   hooks/supervisor/pre-push
  clusters/<cluster_id>/
    clone/          # lead cwd; HEAD detached at origin/cluster/<id>
    wt/<task_id>/   # worker worktree on branch work/<cluster_id>/<task_id>
    wt/_verify/     # test-command checkout     wt/_sync/  # main-sync merges
    settings/<session_id>.json  prompts/<session_id>.md
```

Ids: `k-`, `t-`, `q-`, `e-`, `s-` + 8 hex. Session names: `<cluster_id>-<role>-<task_id or
lead>-<n>`. Task branches `work/<cluster_id>/<task_id>` stay outside `cluster/` (no ref-path clash).
**No branch name may contain the project's default branch name** (e.g. `main`): a host deny rule on
pushes to the default branch matches by substring (reported by the OS coding lead, not re-tested
here). The id generator redraws any id whose branch would contain it, against the order's
recorded `default_branch` (never an assumed `main`); a test covers it.

**Schema, frozen in build step 3** (later steps add no tables or columns without a spec change). Version 2 adds `orders.vendor` and `sessions.vendor` (`TEXT NOT NULL DEFAULT 'claude'`, by `ALTER TABLE`; docs/vendors.md); a version-1 store migrates in place:

| Table | Columns |
|---|---|
| `meta` | `key` PK, `value` (`schema_version`, `as_of`; the merge queue's `queue/<id>/...` keys: lease, PR being taken, intents, merge method, local-tests opt-in and the running test command, reviewed head per PR, `ci_timeout` pauses, `ci_not_reported` questions, skipped checks and `ci_absent_minutes`, re-sync interval and last re-sync, things told once, sync request, repair brief, a reopen request `queue/<task_id>/reopen`, 3.11 (with `idle_noticed_at` once its idle notice went out), a wait on other orders under way `queue/<order_id>/order_wait` `{since, edges, on}`, 2.5; additive, 3.10: a review's re-drives `queue/<order_id>/redrive/<pr>` `{sha, n, at, since, session_id, why, escalated_at, minutes, total}`, a queued PR's last CI read `queue/<order_id>/ci_poll/<pr>`, the taken PR's last read while its review is pending `queue/<order_id>/review_read` `{run, pr, task_id, at, head, task_head, base, review}`, a replacement reviewer owed `owed` in the re-drive record, a session's error re-drives `supervisor/<session_id>/redrive` `{turn, n, at, error, told}`; additive, 2.5 "Subagents of cluster sessions": an order's subagent counter `subagents/<order_id>` and its counted ids `subagents/<order_id>/seen/<v>`) |
| `orders` | `order_id` PK, `cluster_id` UNIQUE, `args_hash, project, repo, kind, pr, title, brief, depends_on, ci_checks, test_cmd, ci_timeout_min, model, effort, bundle, default_branch, state, reason, lead_respawns, main_pr, main_pr_head, synced_main_sha` (last `main` merged in), `created_at, released_at, paused_at` (deadline shift on resume), `cleaned_at` (cleanup done), `updated_at`, `vendor` (version 2, default `claude`), `role_models, role_efforts` (version 3: JSON `{role: value}`, NULL when none); index (`project, state, created_at`) |
| `tasks` | `task_id` PK, `order_id, kind, title, brief, state, reason, branch, asked_from` (state `asking` returns to), `pr, delivered_at` (queue order), `created_at, updated_at` |
| `edges` | `edge_id` PK, `project, kind, from_type, from_id, to_type, to_id, paths, state, reason, created_at` |
| `sessions` | `session_id` PK, `name` UNIQUE, `claude_session_id, short_id, order_id, task_id, role, parent_session_id, cwd, settings_path, transcript_path, state, start_context, last_wake_calls, last_wake_reads, usage, last_turn_at` (Stop), `bundle, model, effort` (what it ran with), `respawns, last_hook_at` (any hook: stall detection), `transcript_offset` (bytes of the transcript already counted), `events_after` (the lead's `wait` cursor), `events_after_at` (when it last advanced: the unread fallback), `waiting_since` (an unfinished `cluster wait`), `stopped_at` (stop confirmed by us: resume guard 3), `stalled_at, created_at`, `vendor` (version 2: the order's, copied at insert) |
| `questions` | `question_id` PK, `order_id, asker_session_id, owner, level, text, state, deadline` (open deadline or claim lease), `claimed_by, claimed_at, answer, answered_by, answered_at, answer_delivered_at` (the parked asker resumed with it), `created_at` |
| `messages` | `id` PK, `order_id, to_session_id` (NULL: the order's current lead), `sender` (`client`, `supervisor` (the graph, 3.9) or a session id), `body, created_at, delivered_at` (handed to the session by hook or resume; there is no separate read mark), `via` |
| `prs` | (`order_id, number`) PK, `task_id, base, head_sha, verified_sha, ci_state, ci_deadline, review_state, reviewer_session_id, state` (2.4), `url, test_state, review_notes, merge_sha, queued_at, created_at, updated_at` |
| `touched_paths` | (`task_id, path`) PK, `session_id` |
| `verb_calls` | `tool_use_id` PK, `claude_session_id, session_id, command, created_at, consumed_at` |
| `commands` | `command_id` TEXT PK; `verb` NOT NULL; `issuer` NOT NULL (`client` or a session id); `order_id`; `mode` (`S`, `A`); `args` NOT NULL; `args_hash` NOT NULL; `state` NOT NULL (`pending`, `applied`, `failed`); `result, error, created_at` NOT NULL, `applied_at`; index (`state, created_at`); additive index (`order_id, verb`), created on open when missing, the version staying 1 |
| `trust` | `path` PK, `order_id` |
| `events` | `id` INTEGER PRIMARY KEY AUTOINCREMENT; `ts` NOT NULL; `type` NOT NULL; `project, order_id, cluster_id`; `payload` NOT NULL; indexes (`order_id, id`), (`type, id`) |

JSON columns: `depends_on, ci_checks, paths, usage, args, result, payload`. Times are REAL Unix
seconds. **The cursor** is the last `id` a consumer has handled: `events --after N` returns `id > N`
in id order with `next_after`. Writes serialise under `BEGIN IMMEDIATE`, so ids commit in order and
a reader never skips one. Events are kept for the store's life in v0.

### 3.2 Supervisor

`cluster supervisor run`: one foreground process per host (`flock` on `supervisor.lock`), under a
systemd user unit (`cluster supervisor unit` prints it). A 2-second tick applies new `commands`,
question deadlines and the merge queue (which reads a PR's checks from its status rollup,
3.10; one thread per order, so a slow `test_cmd` never blocks the loop); every tick it
**reconciles** against one `claude agents --json --all` read, writing `as_of`.

**Spawn is recorded first.** The session row (state `spawning`, its `name`) is committed before
`claude --bg` runs; reconcile adopts a roster entry by name. A `spawning` row with no roster entry
after 60 s is respawned once, then `lost`.

**Reconcile and restart** (also at every start). Per non-terminal session: has a pid: keep. Should
be working but has none: guarded resume, "You were interrupted; continue." Refused or forked:
`lost`. A lost worker is started again with a brief of what was done (task state, PR, the
branch's commits), twice at most; the third loss fails its task (`worker_lost`, the lead told);
a lead: see 2.4. A reviewer or integrator lost (or failing to start) three times for the same
PR head or repair round fails its task (`reviewer_lost`, `integrator_lost`, the lead told once);
there is never more than one live reviewer per PR. A live session that matches no
row by id or name is reported, never adopted or killed. **Fact (step 6, one kill observed):** a
`--bg` session whose process died (SIGKILL) was restarted by the CLI itself, same id, 16 s later,
with the message "Continue from where you left off ... automatically restarted after its process
exited unexpectedly"; in that one case it re-ran the interrupted command. So a session with no pid
that the supervisor did not stop gets the **restart window** (configurable, default 60 s, about
four times the one observed delay) to reappear with a pid (then: keep) before the guarded resume.

**Stalled.** `working` with no hook activity for 30 minutes, except a lead in an unfinished `cluster
wait` (**fact, probes B:** such a session reads busy/working; seen over a 45-second wait), or
`blocked` on the roster for a minute (not a lead waiting on others: inside a `cluster wait` whose
`waiting_since` is fresher than `STALE_WAIT_S`, or with its turn ended, `idle` or `parked`, while a
question it asked is open or a task of its order is not terminal; a lead blocked mid-turn is
flagged as any session; a worker resting after its PR merged, 3.11, is never flagged, nudged,
resumed after an interruption or woken by mail): reconcile sets `stalled_at` and emits one
`stalled` event. A `blocked` stall emits one event per continuous episode: hook activity clears
`stalled_at`, but the episode it was told for goes on while the roster keeps saying `blocked` or
stops saying so for less than `sessions.BLOCKED_QUIET_S` (5 minutes); only after a longer clear
can a new block emit a new event (**fact, live use:** a session blocked on a prompt emitted one
about every 66 s, 68 in all). The episode is the supervisor process's memory (the caller's
`blocked_since` map): a restart may emit one more. Each `blocked` / `stalled` episode ends with
one `stall_cleared` event (read only by the report; no decision reads it or the separate
`episodes` map that records it): on hook activity, the roster no longer saying `blocked` (its end
is when it was first seen not saying so), the session ending or no longer live, its replacement,
the order ending or pausing, a usage limit, a lead waiting on others. An episode ended because
its session is no longer observed (ended, replaced, not live, resting, its order paused or
ended) ends when its condition was last seen true, or at the session's recorded end (its move
to a terminal state, else `stopped_at`) when that is later and not after now, never at the
tick. A restarted supervisor, at its first tick for a listed session whose newest flag has no
clear, carries the episode on if the condition still holds, else writes the clear with the best
known end and `end_estimated: true` (blocked: its last re-flag, `stalled_at`; silent: the first
`session` event of it after the flag, else its last hook activity, else its end; never before
the flag nor after the session's end or now); once per process, a session no longer listed
(it ended while the supervisor was down) whose newest flag since the store's first
`stall_cleared` has no clear gets one at its recorded end, `end_estimated: true`. The `episodes`
map drops every key of a session once it is gone;
the supervisor sends one nudge message and, still stalled 30 minutes later, a second `stalled`
event (`surfaced: true`) for the client. Every one of these minutes is unpaused time
(`orderwait.unpaused`): time the order spent paused or held in place is nobody's silence, and a
session whose silence is mostly a pause is not flagged.

**Usage limit** (likewise an expired login or a missing CLI): a start that fails so never counts
as a respawn, and neither does a turn that ends on it. A started session whose turn ends on the
usage limit (its transcript's last assistant entry is the CLI's `usage_limit_reached` line:
`sessions.turn_error`; often a first turn, with 0 API calls) is read by the supervisor's
`redrive` stage (after `turns`) whatever its role, reviewers included: when that turn ended after
the order's last resume and its reset is not past, the order pauses exactly as for a start
(`note_start_failure`). A turn that ended on any other API error is mailed "continue" by the same
stage, 60 s after it, once per such turn and `review_redrives` times per session at most (meta
`supervisor/<session_id>/redrive`); past that the lead is told once and one `stalled` event
(`reason: turn_error`) reaches the client. A reviewer's other errors are the merge queue's
(3.10 "Review re-drive"). A `running` order is paused with that reason; nothing of the order
starts before the reset time the CLI printed, else a backoff from 5 minutes doubling to an hour. The supervisor
lifts a usage-limit pause itself; the others wait for the user's `resume`. In a state with no
edge to `paused` the order is held in place instead (2.1 `pause`), as are guard-tamper pauses.
`cluster pause` on an order already paused for `usage_limit`, `guard_unavailable` or
`agy_verifying` is accepted and makes it a `client_pause`: no automatic resume lifts it and
nothing of it is woken; only `cluster resume` does.

**Safety fuse** (a brake on runaway totals, not a limit on parallel agents): an order past
`max_sessions_per_order` sessions ever started (default 60) or `max_hours` of wall time in
`starting`/`running`/`finishing` (default 24; held time excluded) is paused with reason
`ceiling`, its `cluster_state` carrying the numbers; never lifted by the supervisor. `resume`
continues and raises each limit by its default again. Supervisor configuration only (`push` has
no free-form options field); 0 turns a limit off.

**The hook path never fails open.** At start the supervisor resolves `cluster` to an absolute,
executable path (the running one, else `PATH`) and writes that path into every hook command; the
unit carries it, `CLUSTER_HOME`, the `PATH` captured when the unit was printed, and — when set
and non-empty in the caller's environment — the non-secret identity allowlist (`GH_CONFIG_DIR`,
`CLAUDE_CONFIG_DIR`, `GH_HOST`) so machines with multiple GitHub or Claude identities run the
service under the intended config directories/host instead of silently using the default identity.
Nothing else of the environment is written: secrets such as `GH_TOKEN` and `GITHUB_TOKEN`, and any
unlisted variable, never land in a unit file. Before anything
is spawned it runs the composed PreToolUse hook command twice in a throwaway home: a harmless
call must exit 0, a push to the default branch must exit 2; else it refuses to run. The
PreToolUse command itself fails closed: any exit but the hook's own 0 and 2 (126/127 above all:
the binary removed or not executable mid-life) becomes 2, its stdout untouched; PostToolUse and
Stop stay fail-open. The loop re-runs the self-test every 5 minutes (every tick while it fails):
a failure pauses every live order (`guard_unavailable`, one `guard_unavailable` event each), a
pass lifts exactly those pauses.

**Stopping the supervisor does not stop sessions**, and `pause`/`cancel` are applied by the loop:
`cluster supervisor stop-all [--order <id>]` works with the loop up or down. It first pauses each
affected order (reason `client_stop`, written in the store directly; an order paused for a reason
the loop lifts by itself takes `client_stop` instead; only `cluster resume` lifts it), then stops
every live session, marks its row stopped, and exits non-zero if any remain. The loop resumes and
starts nothing of a paused order.

**A graceful stop.** On SIGTERM or SIGINT the loop finishes the stage in flight (its `git`, `gh`
and `claude` children run to their end), skips the rest of the tick and every later order
(`interrupt.stopping`; a tick's result lists them under `skipped`), stops the merge queue between
its steps, gives the queue threads in flight `stop_grace_s` (20 s) and exits 0; every step is
crash-safe, so the next start picks up where it stopped. The units (`cluster supervisor unit`,
`cluster client unit`, `cluster ui unit`) set `KillMode=mixed`: systemd sends SIGTERM to the main
process only, and SIGKILL to what is left of the unit only after the main process exited or
`TimeoutStopSec` (180 s for the supervisor, 90 s for the client loop, 15 s for the UI) ran out.
Under the default `KillMode=control-group` every child got SIGTERM at once and died mid-step.
All three unit verbs accept `--format {systemd,launchd}` (defaulting to `launchd` on macOS and
`systemd` otherwise; `--launchd` is kept as a backwards-compatible alias for `--format launchd`
and conflicts with `--format systemd`). In `launchd` format each verb renders a macOS LaunchAgent
XML plist (rendering only: no `launchctl` calls and no directories or files created) with `Label`
`com.cluster.<home-hash>.{supervisor,client,ui}` (8-char sha256 of resolved `$CLUSTER_HOME`),
`ProgramArguments`, `EnvironmentVariables` (`CLUSTER_HOME`, `PATH`, and any non-empty variable on
`units.IDENTITY_ENV`), `ProcessType = Interactive` (preventing macOS launchd background QoS
throttling of the services and their child processes such as `pytest`, `git`, `gh`, and vendor
CLIs `agy`/`claude`/`codex`), `AbandonProcessGroup = true` (detached session daemons and vendor
holders such as `claude --bg`, `agy-holder`, and `codex-holder` survive supervisor/client restarts
and `launchctl bootout`/`kickstart`, matching Linux `KillMode=mixed` + `systemd-run --scope`),
`RunAtLoad = true`,
`KeepAlive = true` for supervisor and client (`{SuccessfulExit: false}` for ui),
`ThrottleInterval = 5`, `ExitTimeOut` matching `TimeoutStopSec` (180 / 90 / 15 s), and
`StandardOutPath` / `StandardErrorPath` under `$CLUSTER_HOME/logs/` (`<unit>.out.log`,
`<unit>.err.log`). All three unit verbs accept `--json`.

**A child that did not finish is never a verdict.** A `git` or `gh` killed by a signal (exit −N,
or 130/137/143 through a shell) or by its time limit (124) said nothing about the repository or
the PR (`interrupt.unknown`): `gitcmd.run` and the queue's bounded `git` raise `GitError` for it
even with `check=False`, so no caller reads its exit code as an answer (`merge-base
--is-ancestor`, `merge-tree`, `rev-parse --verify` ...), and a `gh pr merge` or `gh pr
update-branch` killed so keeps its intent for the next tick, as after a crash. In the guard
(`prepush.ensure_guard`) it is `GuardUnknown`, never `guard_unsafe`: the guards stage reports
`{guard: unknown, count}`, holds nothing, and runs again next tick. A streak of them is
counted in meta `supervisor/<id>/guard_unknown` (cleared by the next guard that looks, and with
the order's other supervisor keys); at `Config.guard_unknown_after` in a row (default 5) one
`guard_unknown` event is recorded, the client turns it into a notice naming the order, and
`cluster doctor` reports the order under `guard_unknown` with a problem line until the guard
looks again. Still no hold and no pass: the queue's own `ensure_guard` keeps it from pushing.
Outside a stop it is an ordinary
step failure (`queue_error` once per distinct error, retried); while stopping it is no error at
all. `guard_unsafe` stays for a real finding (`include.*`, `includeIf.*`,
`extensions.worktreeConfig`, a worktree-level `core.hooksPath`, a pin git does not resolve).

**A `guard_unsafe` hold** in a state with no edge to `paused` (`ready_for_main`, `finishing`) is
lifted by `cluster resume` only. The guards stage runs on every order with a clone, held or not,
right after `commands`, so the resume's own tick re-runs the guard: a finding still there holds
the order again; a clean one lets the merge queue run in that tick (it runs `ensure_guard` again
first), and a final PR the user merged meanwhile is recorded (`merged`, `user_merged`) then,
with no `feedback merged`. The supervisor does not lift such a hold by itself when a later guard
passes: the finding was real (a project script or a session changed the clone's git config), and
the user is asked to look before the order goes on.

**Which code runs.** `cluster supervisor run`, `cluster client run` and `cluster ui` each write
`$CLUSTER_HOME/run/<kind>-<pid>.json` (`{kind, pid, version, commit, started_at, start_ticks}`)
as they start and remove it as they exit. A record names its process exactly: the pid and its
start time (`/proc/<pid>/stat` field 22), so a pid the kernel has since given to another program
is not taken for it. `cluster doctor` lists the live ones as `processes` and reports each one
still running another commit than the installed package (a problem line: restart it).
`cluster upgrade` (README "Upgrading") installs another commit and restarts the services around
it at once across both Linux (`systemd --user`) and macOS (`launchd` / `launchctl` in
`gui/<uid>`, using `bootout`, `bootstrap`, and `kickstart` without modifying plists), one upgrade
per home at a time (`upgrade.lock`); it waits for a quiet moment only
when asked (`--wait-quiet MIN`). From the stop signal it sends
a service on, the upgrade owns bringing that service back: on Linux a slow exit is waited for,
then escalated to `systemctl --user stop`; on macOS `launchctl bootout` unloads the service so
`KeepAlive` does not respawn during the swap, and `launchctl bootstrap` / `kickstart` brings it
back. Every way out (done, failed, rolled back, Ctrl-C, SIGTERM,
SIGHUP, an unexpected error) ends with a working commit installed and each service it stopped
started again, or names the service left down (`down`) with the command to start it. With the
target installed already, it restarts only the services doctor reports on an older commit.
It fails its check on an old-commit process only when that process is the `MainPID` of a service
it started (or a managed supervisor/client/holder); a hand-started UI is a note. On macOS where
Linux `/proc` does not exist, `units.scan_claude()` skips the `/proc/<pid>/cgroup` walk (returning
`([], [])`) so `cluster doctor` does not emit a false-positive unreadable process-table problem.

**Upgrading while sessions work.** Sessions are `claude` processes of the Claude Code daemon;
the supervisor and the client loop only start, resume, stop and observe them, so an upgrade
changes what the supervisor does next, not what a session is doing. Before anything stops,
the upgrade refuses when a `claude` process (the daemon, a session) runs inside a unit it is
about to stop (`units.claude_in_units`, from `/proc/<pid>/cgroup`; `--allow-kill-sessions`
proceeds), builds the new commit into a uv tool directory of its own
(`$CLUSTER_HOME/versions/<commit>`, kept; its `direct_url.json` gives the full commit of a
short `--to`), and refuses a commit that raises the store's schema version unless
`--wait-quiet` or `--allow-schema-change` (row (f)). It then records the sessions `working`
or `spawning` (`working_at_stop`), stops client then supervisor, makes the new build live,
and starts them; `outage_s` runs from the first unit's SIGTERM to the supervisor's first
verified tick on the new code (the build excluded). Making it live is one `rename(2)`: the
`cluster` the units and hooks run (`~/.local/bin/cluster`, a symlink uv made) is pointed at
the staged entry point through a temporary symlink and `os.replace`; a process starting
`cluster` resolves either the old tree or the new one, each complete and never written again.
The previous tree stays, so a rollback is one rename back (no network, no build); every
other version is removed after a verified upgrade. Measured with uv 0.11 in a scratch
`UV_TOOL_DIR`: a loop running the entry point across three flips ran 45 times, every run
exit 0 with v1 or v2. When `cluster` is not a symlink (an install by other means), the
install falls back to `uv tool install --force` in place under `$CLUSTER_HOME/upgrade.swap`,
which is not atomic: uv empties the live tool directory and fills it again (the entry point
missing for about half a second, then present before every module is), and the report says
so; row (b) holds either way. What each moment of the outage does to a session:

| Situation | What happens | Why it is safe, or what was changed |
|---|---|---|
| (a) A session's process when a unit stops | Sessions run under the Claude Code daemon. A `claude --bg` that finds no daemon starts one as its own descendant, in the caller's cgroup: from the supervisor, inside `cluster-supervisor.service`, where the unit's stop (`KillMode=mixed`: SIGKILL to what is left once the main process exits) killed the daemon and every session it hosts. A daemon a user's terminal started was never at risk. | Changed: a `--bg` call made from inside a cluster unit runs under `systemd-run --user --scope` (`units.scope_prefix`), so the daemon it may start lives in a scope of its own. No scope possible (no `systemd-run`, or it failed before running the call): the call runs plain, once, and loudly: a `claude_unscoped` event and `$CLUSTER_HOME/run/claude-unscoped.json`, which `cluster doctor` reports as a problem until a later call gets its scope. `cluster doctor` also lists every `claude` process inside a cluster unit (`claude_in_units`, a problem line each), and `cluster upgrade` (and its `--dry-run`) refuses to stop a unit holding one, naming each, unless `--allow-kill-sessions`. Tested on a fake `/proc` (`units.PROC_ROOT`). |
| (b) PreToolUse while the package is replaced | The `cluster` entry point is missing (127), or present with modules missing or half written: the hook cannot import, or raises before deciding. | Changed: an allow is explicit. A module cut at a line break that still compiles defines a function whose body ends early: it returns None, `sys.exit(None)` is 0, and the old `FAIL_CLOSED` passed 0 through (23 such cuts of `hook.py` and `cli.py` allowed a push to the default branch, a write to `/etc`, a touch or rm of the marker). Now the PreToolUse command sets `CLUSTER_HOOK_ALLOW_EXIT=42` (`harness.ALLOW_ENV`, an environment variable: code from before the protocol drops inherited `CLUSTER_*` names when the identity flags are given, so it is never handed an argument it would refuse as malformed); `hook.main` returns 42 only when the decision returned exactly 0 and every loaded `cluster` module ran to its last line (`END_OF_MODULE = True`, `hook.complete`); the wrapper (`harness.fail_closed`) maps 42 to 0, 2 to 2, and everything else to 2 with a message that the tool is mid-upgrade or broken. Exit 0 alone is an allow only on positive proof that a complete package from before the protocol answered (version skew: a rollback, or `--to` an older commit, under sessions composed by this code): the package directory beside the resolved entry point has `cli.py` and `hook.py` and no module whose line is `# cluster hook protocol 1`. Every module of this code starts with that line, so any prefix of one that still imports has it, and `uv tool install` empties the package directory before it fills it, so one install never mixes versions: no install of this code, complete or cut short, can show the proof. That allow is loud: a stderr line on each call, a line in `$CLUSTER_HOME/run/hook-fallback` that `cluster doctor` counts (`hook_fallback`, a problem line while there were any in the last day), and the upgrade's report says when the live install predates the protocol (`hook_protocol`). The proof is read after the hook exits: an in-place reinstall of an older package completing between the two (a fraction of a second, only on the non-symlink path) is the one window where the older package's own looseness applies. With the symlink switch there is no half-written package to run, but this holds regardless. Tested against the real hook of `1c35d50` under settings composed by this code (each call decided as that commit's own settings decide it), and the truncation scan runs through this path. Tested (`tests/test_guard_truncation.py`): every module on the guard's import path cut at every line break (each compiling cut against all four refused actions, cuts that compile to identical code once; every non-compiling cut checked to fail on import and every 40th run against one action), through the real composed command: none allowed; the same test fails on the code before. Every hook command also first waits while `upgrade.swap` is present (at most `harness.SWAP_WAIT_S`, 15 s; a marker over 2 minutes old is ignored), so a call during the swap is decided by the new package instead of refused; the refusal text now says to retry. |
| (b) PostToolUse, Stop, StopFailure during the swap | They exit 127 (Claude Code: a non-blocking error) and record nothing: a lost Stop left the row `working` while the session sat idle (no mail by resume, a `stalled` flag after `STALL_S`). | Changed: the same marker wait, so the hook runs on the new package. Sessions composed before this change have no wait until their settings are written again (spawn, `recompose` before a resume). |
| (b) The git pre-push hooks | Shell scripts in `$CLUSTER_HOME/hooks`, run by git, calling no `cluster`; rewritten by temp file and rename (`prepush._write_executable`). | Unaffected by the swap or by the loops being down. |
| (b) Hooks and session verbs need the supervisor? | No: they read and write the store (SQLite, WAL) and files; there is no socket, lock or writer process they wait on. | Hook records, `delivered`, `review`, `ask`, `answer`, `complete` land in the store during the outage. |
| (c) A spawn in flight at the stop (`spawning`, no Claude id yet) | The graceful stop (SIGTERM, PR 44) lets the stage in flight finish its step: the `claude --bg` call and the id record complete. Past the stop timeout the unit is SIGKILLed: the row keeps its claim (`stalled_at`) and no id. | Recovered: the restarted supervisor's reconcile adopts the session by its unique name; the claim keeps any other caller from starting it again; a claim with no session is judged only after `CLAIM_HOLD_S`. Tested: adopted after a restart with empty memory, started once. |
| (d) Events a session emits during the outage (turn end, verdict, PR delivered, question, answer delivered) | Written by the hook or the verb into the store (`sessions`, `events`, `questions`, `messages`). | Read by the first tick after the start; nothing lives only in the supervisor. |
| (e) Supervisor memory lost at the restart | `pidless_since`, `blocked_since`: windows start again (a later resume or `blocked` report, not a wrong one). `episodes`: rebuilt from events (`_resume_episodes`, `_end_while_down`). `turns`: each session read again from its stored transcript offset (`record_usage`, compare-and-set): nothing counted twice. `error_turns`: transcripts read again; the redrive's owe/pay is in meta per turn (`redrive.session_key`), so no second mail. `subagents.Counter`: durable totals in meta. Queue threads: given `stop_grace_s` to finish their step; the queue's lease and intent (a killed `gh pr merge`, `gh pr update-branch`) are in the store and finished next tick, as after a crash. | Re-derived or harmlessly repeated; no change. |
| (f) The schema while sessions write | The first `db.connect` of the new code migrates under `BEGIN IMMEDIATE` (additive: new columns with defaults by `ALTER TABLE`, `ADDITIVE_INDEXES`); a writer waits on the lock within its busy deadline. A process of the old code that opens the store after that (one started before the swap) gets `schema_too_new`. | Changed: the upgrade does not let a hook migrate the store unasked. It reads the staged commit's schema version (its own interpreter) before anything stops, and refuses a raise unless `--wait-quiet MIN` (no session acting) or `--allow-schema-change`; a side it cannot read (the store's version, or a staged build that does not report one) counts as a possible raise, and the refusal names that side. Allowed: hooks are a fresh process per call, so after the switch they run the new code and the first one migrates; an old PreToolUse that hits `schema_too_new` refuses (fail closed, retried); an old Post/Stop loses one record, as in (b); a lead's `cluster wait` started on the old code fails and is run again; a failed verify after a schema move restores the store copy after switching back to the previous code (under either flag; without one, and without a copy, the rollback is refused as before). The upgrade itself does not run the migration in a controlled window: hooks of working sessions open the store as soon as the new code is live, so it could not be the first. |
| (g) A lead's or the user's client command during the outage (`cluster client push`, `answer`, `pause`, `resume`) | Each is its own `cluster` process writing the store (commands, questions); the loops apply commands on their next tick. During the half second of the swap the command fails to start (127 or an import error) before any write. | Fails cleanly and is retried; nothing half-applies (each write is one transaction). |

### 3.3 Clone, branches, trust

At `starting`: clone to `clusters/<id>/clone`; push `origin/main` to `refs/heads/cluster/<id>`
(supervisor hooks); set the clone's `core.hooksPath` to `hooks/session`; detach the clone's HEAD at
`origin/cluster/<id>`, refreshed after each `integrated`. It is the lead's cwd; the lead edits
nothing.

**Worktree base.** Per task, after a fetch: `git -C clone worktree add -b work/<id>/<task_id>
wt/<task_id> origin/cluster/<id>`; the worker spawns there **without `--worktree`**, which would
branch from `origin/<default-branch>` (documented `worktree.baseRef` default) and miss integrated
work. Worktrees are the clone's siblings, so its `CLAUDE.md` loads once.

**Trust: a named write to the user's Claude config.** **Fact (probes, A):** `claude --bg` refuses an
untrusted git directory. Before each spawn `cluster.trust.trust_dirs` sets
`projects[<cwd>].hasTrustDialogAccepted = true` in `~/.claude.json` by temp file and rename (as
Jarvis OS `bootstrap.trust_dirs`), recorded in `trust`; cleanup removes it the same way. These are
the only writes outside `CLUSTER_HOME`. **Fact (step 6):** a `git worktree add` tree of a trusted
clone starts with no entry of its own (and gets none: the CLI keys it under the clone), and is
refused once the clone's entry goes, so the clone's entry is the one that matters. The CLI writes its
own keys under that entry (21 after the probes), which `untrust` leaves, so the entry outlives cleanup.

### 3.4 Sessions

```
claude --bg -n <name> --agents <bundle agents json> --agent cluster-<role>
  --setting-sources project --settings settings/<session_id>.json
  --permission-mode <manifest.permission_mode> --model <m> --effort <e>
  --autocompact <manifest.autocompact_window> --no-chrome -- <prompt or pointer to prompts/<session_id>.md>
```

Flags with a settings key are repeated in the settings file (3.6), so a bare resume keeps them even
if the flag is not saved. **Fact (probes, C):** `respawnFlags` kept `-n`, `--settings`,
`--autocompact`, `--model`, `--debug-file`. **Fact (step 6):** they keep every flag above
(`--agents`, `--agent`, `--setting-sources`, `--permission-mode`, `--effort`, `--no-chrome` too), and
a bare resume ran with the same agent, mode, effort, model and window. `--agents` works under `--bg`
although the launcher prints "no agent named 'cluster-<role>' — starting with the default template"
when no definition file is on disk; a definition found nowhere starts the default system prompt with
only a debug-log warning, so the supervisor checks the first hook payload's `agent_type` equals
`cluster-<role>` and stops the session otherwise.

**Resume guards** (ported from Jarvis OS `claude_cli.resume_bg_turn`):
1. Not in the roster: resume with the full flag set, same id.
2. Saved `respawnFlags` (`~/.claude/jobs/<short>/state.json`) lack `--settings <our file>`: refuse;
   `lost`.
3. Any pid-less session not confirmed stopped by us, once the restart window (3.2, default 60 s)
   has passed without a pid, or with a pid: `claude stop`, wait until the pid is gone. **Fact (step 6, correcting probe C):** a stopped session's row has no `pid` key (not
   `pid: null`) and `state: stopped`, or keeps `state: done` if it had finished; a killed one has no
   `pid` and keeps its state (`working`) until the CLI restarts it (3.2).
4. Resume bare (`--bg --resume <id> -- <msg>`); if the printed short id differs, stop and `rm` the
   copy and refuse. **Fact (step 6):** a resume of a live session, and a resume with any flags even
   of a stopped one, starts a copy under a new id and says so (tested only with the full composed
   flag set plus `-n <same name>`, so the copy's shared name is the one passed; whether a copy
   reuses the name without `-n` is untested). Adopt by name only while no `id` is recorded.

**Mailbox.** Working sessions get messages mid-turn from PostToolUse; idle or parked ones by guarded
resume.

**Wait.** The lead runs `cluster wait` as a background Bash command. **Fact (probes, B):** the wake
turn started as soon as the background command finished, with nobody attached (43 s after the turn
had ended). Fallback: a lead event unread for 10 minutes while the lead is idle goes by guarded
resume.

**Usage.** At each Stop, and once more whenever a session is stopped, ends or is lost (any role:
a reviewer is stopped right after its verdict, before its turn ends), the supervisor reads the
transcript past what it already counted (one offset, compare-and-set: nothing is counted twice).
The transcript's path is recorded at the first PostToolUse or Stop. It reads the turn's transcript entries: API calls are distinct
assistant `message.id`s; a call's reads are `input + cache_read + cache_write`; `start_context` is
the first call's reads in the session's first turn. Entries with model `<synthetic>` (written for an
interrupted tool call) are not API calls. The session's subagent files are counted apart, by
the `subagents` stage (2.5 "Subagents of cluster sessions").

### 3.5 Clean start, cheap wake

A clean start makes wakes cheap. **Wake cost ≈ context size × API calls in the wake turn**, at the
cache-read rate while warm, the full cache-write rate when cold. **Fact (probes, B):** two calls over
about 61K context: 6 input, 122,528 cache-read, 1,614 cache-write, 184 output tokens (Haiku 5.5), with
no lean bundle.

**Start-context target** (`start_context_target`): lead 18,000 (measured 6,642), worker 20,000
(measured 13,260; about 10,250 with `SendFeedback`, `Skill` and `advisor` denied and the built-in
`easel` and `diff` plugins off, a variant close to but not the shipped bundle, which was not
re-measured).
**The wake rule** (step 6's pass rule, and step 16's): start context within target; at most 2 API
calls per wake; first-call reads grow at most 1,500 tokens per wake. A bound relative to the start
context does not hold: growth is cumulative while v0 does not rotate, and a lean start makes any
percentage smaller than one wake (lead: 1.23 x start by its second wake). **Fact (step 6,
default bundle before the denies, Opus 5.5, painforwisdom):** `--agent` replaces Claude Code's default system prompt with the
definition, so the floor is the tools plus the attachments; the worker's extra is the `Agent` tool
with its listing of every agent type (about 4K, the project's own `.claude/agents` included). Each
wake adds about 750 to 900 tokens (the previous turn plus a 420-token task notification); a wake that
restarts `cluster wait` is 2 calls, one that only reads is 1 (`docs/probes/2026-12-04-step6-real-cli.md`).
**Revision:** if step 6's floor (empty brief, no project `CLAUDE.md`) plus the role's measured
material exceeds the target, the target becomes that sum and the spec names each component over
1,000 tokens and why it stays.

**Lean by default** (3.6 manifest; as Jarvis OS `dispatch._write_worker_settings`,
`wiring.settings_patch`): connectors, bundled skills, plugins and git instructions off, tool search
on, chrome off, and each role's `deny_tools` naming every tool it does not need (lead: also Edit,
Write, NotebookEdit). **Fact (probes, A):** a session under project sources still loaded 12 built-in
plugins and several MCP servers. **Fact (step 6):** those plugins are compiled into the binary
(`cc-plugin-*@builtin`); `enabledPlugins: {}` leaves them on, and they register no hooks, skills,
agents or commands. Of the MCP servers, `Artifact` in `deny_tools`, `--no-chrome` and
`disableClaudeAiConnectors` stop all but `easel` (one deferred tool, about 100 tokens), which
`enabledPlugins` naming the plugin false stops (passed as both `cc-plugin-easel@builtin` and
`easel@builtin`; the log does not say which spelling matched).

**Lead growth per wake.** Context grows every wake and v0 does not rotate, so growth is kept small:
`wait` prints one line per event (summary up to 200 characters), all pending events in one wake
up to 1,200 characters (about 300 tokens; the rest at the next wait); the
lead reads records only through `status --order` (at most 40 lines); deliveries are PR numbers, never
diffs; the hook keeps the lead out of `~/.claude/projects` (transcripts).

### 3.6 Harness bundle

A versioned directory, installed with `cluster harness add <dir>` (validated, then copied to
`$CLUSTER_HOME/bundles/<name>/<version>`; a version is immutable). There is no `init`: a new bundle
starts as a copy of the packaged default (`src/cluster/bundles/default/`). At run time user
settings are never read.

**Manifest (`manifest.json`), all keys required.** First-class keys are validated and written by
the cluster into the settings file (and flags):

| Key | Type, default | Written as |
|---|---|---|
| `name`, `version`, `contract` | string, string, 1 | |
| `permission_mode` | enum | `permissions.defaultMode`, `--permission-mode` |
| `autocompact_window` | int ≥ 100000 | `autoCompactWindow`, `--autocompact` |
| `auto_continue` | bool | `autoContinueAtUsageLimit` |
| `auto_mode` | object of string lists (above), may be `{}` | `autoMode` |
| `user_memory` | `exclude` \| `include` | `claudeMdExcludes` |
| `connectors`, `bundled_skills`, `git_instructions` | bool, all `false` | `disableClaudeAiConnectors`, `disableBundledSkills`, `includeGitInstructions` |
| `plugins` | map id to bool; `{}` turns off the user's marketplace plugins only, built-ins (`cc-plugin-*@builtin`) stay on unless named `false` | `enabledPlugins` |
| `tool_search` | bool, `true` | `env.ENABLE_TOOL_SEARCH` |
| `chrome` | bool, `false` | `--no-chrome` |
| `rotation` | `{soft_pct: 50, hard_pct: 75}` | (v1) |
| `start_context_target` | `{lead, worker}` | (step 6) |
| `ignore_paths` | list of globs | (3.9) |
| `settings` | object | passed through |
| `roles` | `{lead, worker, reviewer, integrator}` | below |

Each `roles.<role>` holds `agent` (path to `agents/<role>.md`), `model`, `effort` (each written as
setting and flag: `agent`, `model`, `effortLevel`), `deny_tools` (into `permissions.deny`) and
`settings` (overlay). `integrator` may be `{"inherit": "worker"}`.

**Pass-through is an allowlist.** Any `settings` (the bundle's, a role's) may hold only
`permissions.allow`, `permissions.ask`, `permissions.deny` and `env`; `env` only the names `LANG,
LC_ALL, NO_COLOR, TZ`. Every other key is refused by name, among them every key a first-class key
writes, `autoMemoryEnabled`, `disableAllHooks, hooks, apiKeyHelper`, command-running keys
(`statusLine`, `otelHeadersHelper`, `awsAuthRefresh`, ...), MCP enabling keys and
`cleanupPeriodDays`, and in `env` `PATH, HOME` and names starting `CLAUDE_`, `ANTHROPIC_`, `NODE_`,
`CLUSTER_`, `GH_`, `GIT_`. `auto_mode` holds only `environment, allow, soft_deny, hard_deny, deny`
(string lists). A tree's tracked `.claude/settings.json` (and `.claude/settings.local.json` if
tracked) gets a narrower check, `harness.guard_breaking_keys`: only keys that break the guards
refuse it (`disableAllHooks`, `apiKeyHelper` and the other command-running helpers, MCP
auto-enable keys, a bypass `permissions.defaultMode`, and `env` names the scrub list or the
prefixes above cover). Tracked `hooks`, `permissions` and other keys are allowed and reported
(`tracked_settings`: files, keys, hook events) for an event. At clone time the check reads
`origin/<default>` before `cluster/<id>` is pushed, so a refused order pushes nothing.

**Per-session settings file**, by deep merge (objects merge, lists concatenate without duplicates,
scalars replace), later wins: bundle `settings`; `roles.<role>.settings`; the cluster's part:
first-class keys, `deny_tools`, `env` (`CLUSTER_HOME, CLUSTER_SESSION, CLUSTER_ROLE,
CLUSTER_BRANCH`), `autoMemoryEnabled: false` (auto-memory writes under `~/.claude/projects`),
`disableAllHooks: false`, the hooks (`cluster hook --home <home> --session <id>`). The environment
of every `claude` call is the supervisor's own less a scrub list of names that would switch off or
reroute the hook or override the settings file (`CLAUDE_CODE_SIMPLE`, `CLAUDE_CODE_SAFE_MODE`,
`CLAUDE_CODE_SHELL_PREFIX`, `CLAUDE_ENV_FILE`, `ANTHROPIC_DEFAULT_*`, `BASH_ENV`, `PYTHONPATH`,
`CLUSTER_*`, ...: `harness.SCRUB_ENV`), with no `CLUSTER_*` added: identity travels only in the
settings file's `env` and the hook command. A `--bg` session inherits the environment of the daemon
that hosts it, and a call that finds no daemon starts one with its own environment (Jarvis OS issue
1869), so the scrub list cannot be relied on once a daemon runs.

**Setting sources:** `project` only (a session can write `.claude/settings.local.json`). **Fact
(probes, A, `project,local`):** user plugin hooks dropped; the `--settings` hook ran; auth worked;
permission mode stayed `auto` from an unfound source, hence explicit. **Fact (step 6, `project`
alone):** the same, with 0 user plugins and 0 plugin hooks; only the clone's `CLAUDE.md` loaded. A
tracked `.claude/settings.json` still applies; the supervisor refuses a tree whose tracked settings
break the guards (above). **Fact (step 6):** a project file's `disableAllHooks: true` did not stop
the `--settings` hooks (which set `false`); the refusal stays as a second line.

**User memory.** **Fact (probes, A):** `~/.claude/CLAUDE.md` and `~/.claude/rules/*` load for any cwd
under home without the user source. With `exclude`, they and every `CLAUDE.md` above `CLUSTER_HOME`
go into `claudeMdExcludes`.

**Compaction.** **Fact (probes, C):** the injected window (key or flag) survives a bare resume; the
logged `effectiveWindow` is the value minus 20K (the trigger point was not observed). v0 records
context per turn; v1 rotates the lead past `soft_pct` of `min(window, model window) - 20000`,
forcibly at `hard_pct`.

### 3.7 `cluster hook`

Registered for `PreToolUse` with no matcher (every tool, Bash and `mcp__*`; also fires in
subagents), `PostToolUse`, `Stop`, `StopFailure`; the settings file's only hook. **Fact (step 6):**
the payload carries `session_id, tool_use_id, tool_name, tool_input, cwd, transcript_path,
agent_type, permission_mode, effort`; a subagent's calls carry the parent's `session_id` plus
`agent_id` and the subagent's `agent_type`. On exit 2 the model sees `PreToolUse:Bash hook error:
[<hook command>]: <stderr>`. PostToolUse mail reaches the model only as
`{"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": "<text>"}}` on stdout;
a top-level `additionalContext` or plain stdout does not. The CLI's own checks (a foreground `sleep`)
refuse before PreToolUse runs.

**PreToolUse decides before touching the database**, from the tool input and its own environment, and
exits 2 on any exception (fail closed). Refused, with `guard_refused` recorded best-effort afterwards:
- **git push** in any spelling (`git -C x push`, `--git-dir=`, `command git`, `env ... git`): only a
  worker or integrator, only to exactly its `CLUSTER_BRANCH`; never `--all`, `--mirror`, `--delete`,
  `:ref`.
- `--no-verify` anywhere. `git -c` or `git config` (without `--get`) on any key matched
  case-insensitively against `core.hookspath`, `alias.*`, `credential.*`, `url.*`, `core.sshcommand`;
  any `GIT_CONFIG_COUNT`, `GIT_CONFIG_KEY_*`, `GIT_CONFIG_VALUE_*`, `GIT_CONFIG_PARAMETERS`,
  `GIT_CONFIG_GLOBAL`, `GIT_DIR` assignment or export.
- `gh pr merge`; `gh pr create` or `gh pr edit` whose `--base` is not `cluster/<id>`; `gh api` unless
  the request is a read: no `-f`, `-F`, `--field`, `--raw-field`, `--input`, no method but GET, and
  not `graphql` (fields make it a POST implicitly).
- An MCP tool whose name matches `merge|push|update_ref|delete_ref|create_or_update_file|delete_file`.
- Edit, Write, NotebookEdit, or a Bash command naming the path, on `.claude/settings*`,
  `.git/config`, `.git/hooks/`, `~/.claude/projects` (lead), or `$CLUSTER_HOME` outside the
  session's own worktree. Lead and reviewer: any Edit or Write.
- A `cluster` command that is not a single simple command, or whose role does not match.
- In a Claude session, a `cluster` command over 9,000 characters (`cluster_too_long`): the refusal
  gives its length, the limit and the way out (`cluster draft`, then `--draft`; 2.2).

**Verb records.** For an allowed `cluster` command PreToolUse then writes `verb_calls`
(`tool_use_id`, Claude `session_id`, `CLUSTER_SESSION` from the hook's own environment, command);
if the write fails it exits 2. The verb takes the unconsumed records from the last 30 s whose
shell-split command equals its argv, grouped by session (one session's several records are one
caller: its own retries; the oldest serves). It binds the call to a session by the directory it
runs in: the live sessions whose `sessions.cwd` (a lead's or reviewer's clone, a worker's or
integrator's worktree) holds the verb's working directory most closely own it, and only their
records count; outside every session's directory none is excluded. One session left: its record
is consumed by compare-and-set, and identity and role come from the `sessions` row it names,
whose recorded Claude session id must match. None: refused (`no_verb_record`), nobody else's
record touched. Several (two sessions ran the identical command in the same directory):
refused (`ambiguous_verb_record`), and all of those records are consumed so the collision does
not outlive the call. A call refused before it authenticates (bad arguments, `--help`) consumes
the record it would have taken. So sessions in different clones or worktrees running the same
command at the same instant never collide, and a process in one session's directory never takes
another session's record. The process's `CLUSTER_SESSION` never
picks a record (under `--bg` a session's process environment is not trustworthy); set and naming
another session than the record's, the call is refused (`forged_session`). A script's verb call has no record.
Two cases are as before this binding: sessions that share a directory (the lead and its
reviewers in the clone; an integrator in its task worker's worktree) are still told apart only
by the exact command text within the 30 s window, and a call from outside every session's
directory falls back to the old rule (every matching record of the window counts).

PostToolUse (paths, mail, the transcript's path), Stop (turn end, usage) and StopFailure never block; failures are logged.

**Refused by the harness.** Claude Code's own permission check can refuse a `cluster` command that
PreToolUse allowed (seen on a long `complete` whose quoted text has a line starting with a command
a deny rule names); the verb never runs. No hook event reports a deny-rule refusal: by the hooks
reference `PermissionDenied` is the auto mode classifier's only, and `PostToolUseFailure` does not
fire for a permission denial. So `denials.check` needs two facts: the call's `verb_calls` row is
unconsumed, and the session's transcript holds that `tool_use_id`'s result, an error that is the
harness's refusal text. A row alone (a call still running, killed or interrupted), any other result,
or a transcript missing or cut short records nothing. It runs at Stop and StopFailure and, because
the transcript is written asynchronously and a session that ends mid-turn has no Stop, again when
the supervisor counts the turn's usage (3.4). It reads the transcript only when the session has such a row from
the last 24 h (at most 20, newest first), and only its end: 1 MiB in the hook, 16 MiB in the
supervisor. Each refused call gives one `verb_denied` event; `denied_calls` (2.5) shows it until a
later call of that verb by the order is applied. No state changes and no question is asked. Claude
sessions only: codex and agy sessions are never looked at.

**Pre-push hooks.** The clone's hook refuses any remote ref but `refs/heads/work/<cluster_id>/*`. The
supervisor pushes with `-c core.hooksPath=$CLUSTER_HOME/hooks/supervisor`, whose hook refuses a
remote ref equal to `refs/heads/<default>`. Every guard on `main`, here and in PreToolUse, compares
the exact ref, never a substring. A project script can repoint `core.hooksPath` for the whole
clone, so `prepush.ensure_guard` re-pins it, rewrites the hook files and refuses a clone whose
config sets `include.*`, `includeIf.*`, `extensions.worktreeConfig` or a worktree-level
`core.hooksPath`; the supervisor runs it before every spawn, resume and reconcile tick and emits
an event when it repaired something; a second repair since the order last went `running` pauses
it (`guard_tampered`). A git of the guard's that was killed or timed out is `GuardUnknown`
(3.2): nothing found, nothing held, retried next tick. The pinned directory chains the standard client-side hooks
to the clone's `.git/hooks` (pre-push after the cluster's check).

### 3.8 Questions

Owner chain: worker or integrator, lead, `client` (states in 2.4). A former owner's late answer gets
`answer_refused`. The parked asker resumes with the answer (past its cache TTL, at full write cost).

**Who hears an answer.** The asker, always, told who decided: `from the client (not your lead)`,
`from the client` (a lead asker), `from your lead` (the supervisor's resume, the `wait` line and
`question show`'s `answered_by_phrase` say the same). When the client answers (or follows up on)
a question asked by a worker, integrator or reviewer, the order's lead also gets a mail notice
(sender `supervisor`, addressed to whoever leads the order when it is delivered, so a lead that
ended, was replaced or rests under a usage limit or pause gets it on resume): the question, the
client's answer (clipped at 3000 characters, with the read verb), how it reached the client, and
that the decision is the client's, to record for the completion summary. It wakes the lead like
any mail; nothing waits on it (the asker proceeds at once) and it is not client feedback that
`complete` must account for. Not sent when the asker is a lead (one delivery) or the order is
past `finishing` (`ready_for_main`, ended: no lead is woken), or `finishing` with no live lead
session. It reopens nothing and holds no idle or stall clock (it is addressed to the lead role,
not a session). An event no `wait` line prints for the session (`answered`, `answer_delivered`, the un-park's
`session`/`task_state`) is not an item (`waitverb._events_pending`), so it never wakes an idle
lead by itself: the lead is woken once per client answer, by the notice. The `answered` event and
`status`'s `answers` record who asked, who escalated, who answered and when each party had it.
`pause` shifts open deadlines by the paused time.

### 3.9 Graph and overlap

Nodes: orders and tasks. Edges are `depends_on`, `declared` or `observed`, project-wide.
- **Declared** between tasks: blocks spawn; between orders: blocks the later cluster's PR to `main`
  until the earlier merges. A cycle is refused. A failed target fails a dependent task; a dependent
  order is cancelled if `held`, else paused with a question to the client (2.4).
- **Observed:** at each Stop, `touched_paths` plus `git diff --name-only <base>` and `git status
  --porcelain`. Two open tasks in the project sharing a path get an edge, later-created to earlier
  (across clusters, later cluster to earlier), except that the one already delivered (PR queued or
  integrated; across clusters, at its PR to `main`) goes first; it blocks the later merge (across
  clusters, the later PR to `main`). `ignore_paths` default: lockfiles, `*.log`, `CHANGELOG*`. A
  task past 500 paths overlaps every live task. An edge to a `failed` or `cancelled` target is
  dropped.

### 3.10 Merge queue

**CI green:** every `--ci-check` passes on the head SHA, read from the `statusCheckRollup` of the
same `gh pr view --json` that returns `headRefOid` (so the checks are that head's); skipped and
neutral pass, as GitHub counts a required check; a check not reported is pending. `--test-cmd` runs
only if the order opts in (`queue.set_local_tests`; off by default, since the project's hosted CI,
`ci_checks`, is the preferred signal): detached in `wt/_verify` at that SHA, recorded in `meta`
(pid, log under the cluster home), polled by later ticks, killed at the deadline, one at a time per
order, with credentials stripped (6). An order with neither signal waits, the lead told once. Not
green within `ci_timeout` (default 45 minutes): the PR is paused with cause `ci_timeout`, the lead
told once, never sent to repair; the queue moves on and retries it when its CI shows new activity
(a new check result or a new head).

**A check that never starts.** "Pending" and "absent" differ: a required check with no run and no
status at all on the head `ci_absent_minutes` (default 5, `queue.set_ci_absent_minutes`) after the
queue first saw that head is usually a workflow's path filter or trigger. The queue emits
`ci_not_reported` (PR, head, check), tells the lead once, and asks the client once per PR, head
and check: `wait` keeps waiting (up to `ci_timeout`); `skip-check` skips that one check on that
one PR at that one head, and only while it has no run there: a run that appears counts (a
failure blocks the PR), a new head or another PR is asked again. A skip is refused, the client
asked again and the queue still waiting, when no other required check reported success on that
head (the client can cancel the task or fix the workflow). The answer is trimmed and lower-cased
and must equal `skip-check` or `wait`; anything else counts as `wait`, the reply naming the two.
A skip emits `ci_check_skipped` and is listed in the body of the PR to the default branch. A
head whose commit message carries a CI-skip marker (`[skip ci]`, `[ci skip]`, `[no ci]`, `[skip
actions]`, `[actions skip]`, `skip-checks: true`) is never asked about: it is red (`ci_red`, "push
a commit without the marker"), and the guard refuses a `git commit` or `git push` carrying one
(`ci_skip`).

Per cluster, one PR at a time. The supervisor takes the **first ready** PR in `delivered` order:
`in_queue`, every edge target `integrated`. Blocked PRs are skipped, not waited on.
1. `gh pr update-branch`. Conflict: `sync_conflict`.
2. CI green on the new head, else `ci_red` (repair) or `ci_timeout` (paused).
3. A fresh reviewer reads the diff and calls `cluster review`. Fail: `review_fail`.
4. Re-read the PR: base still `cluster/<id>`, head equal to the verified SHA. A `work` task:
   `gh pr merge <n> --<method> --match-head-commit <sha>`. A `main_sync` task: `git push origin
   <sha>:refs/heads/cluster/<id>`, fast-forward only, so `main` stays a parent. Then `integrated`;
   delete the task branch; end its integrator; a `work` task's worker **rests** (3.11), kept
   with its worktree for a reopen until the order ends.

A PR is synced only when it is taken; the others go stale and wait. CI results belong to a head
SHA, so a PR already containing the cluster head keeps its green. A review verdict is bound to the
head the reviewer was given (`meta`); a later head keeps it only if it is that head plus the
queue's own syncs: each a merge commit whose first parent leads back to the reviewed head, whose
second parent is on `cluster/<id>`, and whose tree equals a clean `git merge-tree` of the two.
Anything else, or the PR leaving the queue's hand (blocked again, repaired, paused), resets the
review. A PR whose base is not exactly `cluster/<id>` (above all `main`), whose head is not its
task's branch, that another task delivered, or that is closed, is never merged: `needs_repair`
`bad_pr`; this check runs before a PR GitHub reports merged counts as landed. A task branch is
deleted only when its tip is on `cluster/<id>` or is the head of that task's PR recorded merged
(a squash); else it is kept and the lead told. A cancelled task's PR is never taken and is closed
(`ghcmd.close_pr`, the only close: a PR based on `cluster/<id>`, never the PR to `main`). **Merge method** per order (`queue.set_merge_method`):
`auto` asks `gh repo view` what the repository allows: `squash` if allowed (a squash-only
repository included), else `merge`, else `local`: the supervisor merges in `wt/_sync` with
`--no-ff` and pushes `cluster/<id>` fast-forward (GitHub marks the PR merged). Each external
action is preceded by a recorded intent and verified against GitHub and git; the next tick
finishes what a crash interrupted, never twice. One tick per order at a time (a lease in `meta`).

**Review re-drive** (`src/cluster/redrive.py`). The queue never waits forever on a reviewer that
will not act. **Fact (live use):** two reviewers spawned as the account's usage limit hit; each
first call was refused, the turn ended with 0 API calls, the row went `idle` and was stopped; the
order paused (`usage_limit`) and resumed (`usage_limit_reset`), and the review stayed `assigned`
to the idle reviewer: the resume wakes only the lead and the idle workers of `running`/`repair`
tasks, and a reviewer's task is `in_queue`. Now, at each take of a PR whose review is `assigned`
(the queue runs only for orders `running` or `finishing`, not held in place), its reviewer is:
`spawning` or `working`: acting, never disturbed (one a pause stopped mid-turn is resumed by the
`unpause` stage); `parked`: it waits on its answer. Otherwise nothing is re-driven while the order
is limited (a hold, or a usage limit before its reset; checked before any other rule, since a
start would be refused and a re-drive spent for nothing). Then: `ended` or `lost` with no
verdict: re-driven at once; `idle` with no verdict for this head: re-driven when no mail is on its
way to it, on the idle clock of 3.11
(`reopen._idle_s`, unpaused time since the latest of its turn's end, its last re-drive and the
order's last resume): at once when it has been idle since before the order's last resume (the
first re-drive after any resume, the usage limit's reset, the guard's return or the client's
`resume`, happens on the resume's first queue tick); 60 s after a turn that ended on an API error;
after `reviewer_idle_s` (supervisor `Config`, default 15 minutes) for a turn that ended with plain
text and no `review` verb. A turn that ended on the usage limit after the last resume is the limit
itself: the queue waits for the pause the `redrive` stage brings (3.2), never re-drives into it,
until its reset passes; a usage-limit turn with no reset time (none in the transcript, or one that
does not parse) is treated as passed once the order is not limited, and the reviewer is re-driven
on the plain idle rule (`reviewer_idle_s`). (The `redrive` stage pauses the order only for a
session with a Claude id; one without could otherwise wait on such a turn forever.)
**Not woken while it waits legitimately**: an idle reviewer whose idle clock ran out is left alone
while the roster (read on the same supervisor tick, `roster.Row.status`) reports its process
`busy`, or while its transcript has a background tool call (`run_in_background: true`) that no
task notification has answered yet (`transcript.background_pending`, the last MiB; the CLI wakes
it when the call ends: fact, probe B). Bounded: once its idle clock reaches
`redrive.BUSY_CEILING_S` (60 minutes) neither guard holds, and it is re-driven as any idle
reviewer, so a hung process cannot hide forever. (**Fact, live data:** working reviewers were
never silent more than 1.1 minutes; the 15-minute threshold stays.)
How: a reviewer that made no API call (no context worth keeping: nothing read) or cannot be
resumed (no Claude id, ended, lost) is ended and a **fresh** reviewer spawned for the same head
(`respawned`; an ended reviewer is not a loss, so the `RESPAWN_CAP` of losses is untouched). The
replacement is recorded as owed (`owed` in the re-drive record) when the old reviewer is
detached, and counted (its `review_redrive` event, its count) only once a new reviewer started:
a start refused now is retried by the next take and counted then, never spent for nothing; one
that worked is **woken** with its assignment by mail, which the `mail` stage delivers by guarded
resume (`woken`). Both write inside one transaction that re-reads the PR still `assigned` to that
reviewer (and the assignment of a fresh one is a compare-and-set on the state read), so a verdict
that lands meanwhile is kept, never overwritten or counted twice; telemetry's `review_rounds` and
`reviews` count verdicts only. Each re-drive appends one `review_redrive` event and counts in
`queue/<order_id>/redrive/<pr>`, per head (a new head starts at 0; a reset, repair or merge
forgets it). Past `review_redrives` (supervisor `Config`, default 3) re-drives of one head the
review is escalated once (the lead told, one `stalled` event `reason: review_stuck`, listed under
`stalled` in `cluster inbox`) and waits; the client's `resume` starts the count again (and
re-drives at once). **In flight**, after any resume: the lead and idle workers and integrators of
`running`/`repair` tasks are mailed `RESUMED` (`commands_apply._wake`); sessions a pause stopped
mid-turn are resumed (`unpause`); every `assigned` review of the order, `in_queue` tasks included,
goes through the check above on the queue's next tick. Not in flight: resting workers (3.11), a
`pending` task (the `tasks` stage spawns it), a PR queued behind the taken one (its review is
assigned when it is taken).

While the taken PR waits on its review, the queue also reads the required checks of the order's
other queued PRs (at most 5 a tick, each once a minute: `queue/<order_id>/ci_poll/<pr>`) and sets
only their display `ci_state`, for the head recorded; never `verified_sha` or `ci_deadline`, and
no decision reads `ci_state`, so the merge order and the merge rules are unchanged.

**Reads of the taken PR while its review is pending** (`queue._take_due`). **Fact (live use):**
every take ran `gh pr view` on the taken PR, so a PR waiting on its review (an escalated one
included, which waits on a human) was read once per 2 s tick, uncounted. While the PR's review
is `assigned` the take reads it only: when the take began (`entered`), after a supervisor restart
(`restart`), when the clock went back past the last read (`clock`), on a verdict (`verdict`: the
review left `assigned`), when the review otherwise moved (`review-changed`: its reviewer, its
re-drive count or its escalation changed by something other than this queue's own re-drive, such
as the client's `resume`), when this tick's fetch shows the task branch or the integration branch
moved (`head-moved`: a push to the PR, noticed on the next tick; or a sync owed), on a client
command for the order (`feedback`, `sync`, `resume`) or an answer to one of its questions
(`signal`), and otherwise once per `queue.REVIEW_POLL_S` (30 s, `interval`), backing off to
`queue.REVIEW_POLL_ESCALATED_S` (300 s) once the review is escalated. A tick that does not read
runs the review step on the head last read: the verdict and the re-drives come from the store
and the sessions, not from GitHub, so a verdict is acted on by the next tick (which reads the PR
first, then merges). What waits for the interval: a check that turns red on the same head, or a
close or merge of the PR by hand, is seen within 30 s (300 s escalated). Any take that is not
waiting on a review reads every tick as before (`not-pending`; `intent` while an intent is under
way; `synced` for the read after an `update-branch`). The record is meta
`queue/<order_id>/review_read` (`run, pr, task_id, at, head, task_head, base, review`; no schema
change). These reads are counted in `gh_reads` under state `take`; the queued PRs' CI reads above
under `queued` (`interval`), and a `ci_timeout`-paused PR's re-check under `ci_timeout`
(`interval`).

**Stalls** (`src/cluster/stalls.py`, read only). An order `running` or `finishing`, not paused nor
held in place, is stalled when nothing moved for the client's `stall_minutes` (default 30) of
unpaused time. Progress: the latest of its release, its last event of a kind that records work
(a task or PR moving, a verdict, a question asked, claimed or answered, a sync, a merge, a reopen,
a learning, client feedback, a skipped check, an edge) and the last hook of any of its sessions;
re-drives, stalls, queue errors, waits and pauses are not progress. Each stall names what it waits
on (`waiting_on`, oldest first, each with `since` and unpaused `minutes`): `review` (`pr,
session_id, session_state, redrives, escalated`), `idle_session` (a lead, or the worker or
integrator of a `running`/`repair` task, idle), `question` (open or claimed, its `owner`), `ci` (an
open PR with CI pending since its last update), `order` (held at `finishing` by another order).
An order whose only waits are `order` and `ci` is not stalled: the progress it waits on is
another order's merge or a running CI, and `cluster doctor` already lists the first under
`order_waits`. It is a stall again, with `held_by` (additive: one line each, also in `detail`)
naming why, when such a wait is impossible or past its bound: a `ci` wait pending longer (unpaused)
than the order's `ci_timeout_min`; an `order` wait on an order that is `failed` or `cancelled`, or
that is itself stalled by these same rules (followed through the chain, a cycle cut). Beside
such a wait, the order's own lead idle (`idle_session`, role `lead`) is not a further wait: the
lead has nothing to do until the other order merges or the CI ends. A worker or integrator idle
is never excused: `waiting_on` lists them only for `running`/`repair` tasks, which should be
worked whatever the order waits on. Any other wait alongside them (those, a review, a question)
reports the stall as before. An order with no `order`/`ci` wait and only its lead idle (in
`finishing`, no PR to the default branch, nothing holding it) is still a stall. An order in
`ready_for_main` waits on its owner's merge and is never a stall: `cluster doctor` lists it
under `owner_waits` with its age.
`cluster doctor` lists them under `stalls` with one problem line each, `cluster inbox` under
`stalls`, `cluster status` on the cluster as `stalled`.

**Repair.** `needs_repair` goes to the PR's worker, resumed, or a fresh integrator if it is gone,
spawned in a worktree on the PR's own head branch (its `CLUSTER_BRANCH`, the one branch it may
push); then back to `in_queue`.

**To `main`** (`finishing`): every task terminal, predecessors merged; when no `main_pr` exists
yet and the integration branch has zero commits ahead of `origin/<default>` (checked before the
default-branch sync so an empty `--no-ff` merge commit is never synthesized, and again before
`gh pr create`, or if `gh pr create` fails with `No commits between`), the order ends as
`cancelled` (`reason: no_change`, terminal, no PR opened, no `queue_error`, `main_pr_intent`
and `resync_at` cleared, lead told). Otherwise, in `wt/_sync` merge
`origin/main` into the cluster branch (a real merge commit), push fast-forward; on conflict, a
`main_sync` task. Then `gh pr create --base main --head cluster/<id>` (once; an existing one is
adopted, its title and body set from the lead's summary; only a PR whose head is a branch of
the repository itself: `isCrossRepository` false and the head owner the repo's owner, a fork's
same-named branch never counts, a read lacking the fields neither. A recorded PR that a read
shows is not such a PR is forgotten, settles nothing, and from `ready_for_main` the order goes
back to `finishing` (reason `foreign_pr`) to open its own. A task's PR is held to the same rule
at `delivered` and at merge), and CI green on its head, which is the
cluster branch (project CI runs on `pull_request`), else `running` with the lead told; then
`ready_for_main`. The move back to `running` with reason `ci_red` writes the red watch (meta
`queue/<order_id>/ci_red_watch`: `pr, since, polled_at, told`), which a pause and its resume
keep (they replace the reason, not the watch); `move_order` deletes it when the order leaves
`running`/`paused` for anything else, enters them from anything else (a feedback round starts
with none) or ends, and cleanup deletes it with the hold. The queue writes the watch only
inside a write that re-reads the order still `running` or `paused` and, for an update, the key
still there, so a `complete` landing between its read and its write is never undone. While it is
there and the order is `running`, the PR's required checks are read at most once per
`red_watch_s` (supervisor `Config`, default 60 s), and not at all once `told` equals the cluster
branch's head: once all are green on the PR's head, and that head is the cluster branch's, the
lead is told once per head (`told`) to cancel the tasks that turned out to need no change (a
re-run job that went green) and `cluster complete` again. No state moves by code:
`running -> finishing` stays the lead's `complete`, which re-verifies. Main is synced at start (recorded only), here, on `sync`, and, for every other
open cluster, after each `merged` in the project; a `ready_for_main` order whose `main` moved goes
back to `finishing` to re-sync and re-verify ("re-syncing with `main`"), at most once per re-sync
interval (`queue.set_resync_interval`, default 10 minutes) unless the PR now conflicts. Its title
and body go by `--title=<v>` and `--body-file` (a file under the cluster home), cut to GitHub's
limits (256 and 65536 characters). The supervisor polls the PR for the user's merge or close; it
never merges or closes it. Every `gh` and `git` call has a timeout and a retry budget below the
queue lease; a failure inside a tick is a `queue_error` event, told to the lead once, never a
crash.

**Reading the PR to `main`** (`queue._final_due`). The tick's own git work (fetch, the
merge-tree conflict check, `main` moved) runs every tick; `gh pr view` of the PR to `main` does
not. In `ready_for_main` it is read on the first tick after any of: the fetched `main` SHA
changed since the last read; the order entered the state from another one (its latest
`cluster_state` event whose `to` differs from its `from`: a hold or resume in place does not
restart the hour); this supervisor process has not read it yet (after a restart: one read per
waiting order, never "nothing changed"); a client `feedback` (any kind) or `sync` command for
the order was recorded or applied since the last read; the wall clock went back past the last
read. Otherwise once per `ready_poll_s` (default 60 s) during the order's first
`ready_slow_after_s` (default 1 hour) in the state, then once per `ready_poll_slow_s` (default
5 minutes): a close without a merge is seen within that interval.

A merge always moves `main`, but GitHub may still answer OPEN for a while. So a read made for a
`main` move that still finds the PR open is followed by a burst of reads at 5, 15, 30 and 60 s
after the move (`queue.BURST_S`, fixed); a new move restarts the burst. Reads made for moves and
bursts are at least `queue.MOVE_GAP_S` (5 s) apart and at most `queue.BURST_BUDGET` (60) per
order in any rolling hour (`queue.BURST_WINDOW_S`), whether a move restarted the burst or not.
With the budget spent a move or a burst step reads nothing: it is counted once as `skipped` in
`gh_reads`, and the order falls back to the plain interval. The order does nothing about an
unread move meanwhile (no re-sync). A merge is therefore seen on the next tick when GitHub
already reports it, within 60 s of the move when GitHub lags up to that long (budget left),
and otherwise at the next interval read: within `ready_poll_s` (60 s; `ready_poll_slow_s`,
300 s, after the first hour), or at once on the client's `feedback merged`, whose command
still triggers an immediate read. With the budget spent and GitHub still lagging at that
interval read, the merge can wait one further interval. Worst case per order in
`ready_for_main`: 60 move and burst reads an hour plus the interval's (60 in the first hour,
12 after): 120 reads an hour, however often `main` moves (tested with `main` moving every
20 s for an hour), plus one read per client `feedback` or `sync` command, which are outside
the cap. The cap applies to `ready_for_main` only: in `finishing` a `main` move triggers a
read with no budget check and the re-sync push adds a `head-moved` read, so reads there are
bounded by the 30 s cadence plus one or two per `main` move, uncapped (with `main` moving
every 6 s, about 1,200 reads an hour).

In `finishing` there is one view per read (the read before the `main` sync is reused after it),
and while the last read found CI pending or a `ci_timeout` pause, it is read again at most once
per `finish_poll_s` (default 30 s), at once when `main` or the cluster branch head moved (the
cluster pushed), on entering the state, after a restart and on a client command; any other
`finishing` wait (the PR not caught up with the branch) reads every tick as before. The intervals
are supervisor `Config` keys; each must be a positive number (0, a negative, a non-number:
`bad_args`, never a per-tick poll).

The record is meta `queue/<order_id>/final_read` (`run, state, entered, since, at, main, head,
pending, detail, burst, moved_at, burst_reads, skipped_main, fails, retry_at, failing_since,
error, reported`; no schema change), deleted when the order reaches a terminal state. Its times are the stored wall-clock
`now` of the tick (the supervisor keeps no in-memory timer for these reads); a stored time in
the future (the clock went back) causes a read, never a wait. A failed read (`gh` error or
timeout, after `ghcmd`'s own retries of a transient failure: 2, 4, 8, 16 s within its 600 s
budget, or any other exception in the read) is a `queue_error` as before, for that order only
(a non-`gh` error is recorded as one naming its exception type and message; no traceback is
kept), and never counts as a read: the record keeps what the last answered read saw, so its trigger
fires again. The next try is the next tick, then 4, 8, 16 ... s apart, never longer than the
state's interval for any number of failures (the exponent and the stored count are capped);
until a read answers, the order makes no move on what it may have missed (no re-sync of a
moved `main`). After an hour of failed reads in a row (`queue.READ_FAIL_REPORT_S`) one
`final_read_failing` event is recorded and `cluster doctor` lists the order under
`final_read_failing` with a problem line until a read answers. In the supervisor's unthreaded
queue an exception in one order's tick never stops the other orders' ticks (it is still
reported as the stage's error). Every read of the PR to `main` (these, the red watch's and the
`feedback merged` check) is counted per minute in meta `supervisor/gh_reads` (`ghreads`):
`cluster doctor --json` reports the last hour as `gh_reads: {window_s, total, failed,
skipped, by: [{state, trigger, reads, failed, skipped}]}` (additive; `skipped`: reads a spent
burst budget did not make), the triggers being `entered`, `restart`,
`clock`, `default-branch-moved`, `burst`, `head-moved`, `signal`, `interval`, `not-pending` and
`feedback`. The same key also counts, additive, the internal queue's reads (3.10 "Reads of the
taken PR while its review is pending"): state `take` (triggers `entered`, `restart`, `clock`,
`verdict`, `review-changed`, `head-moved`, `signal`, `interval`, `not-pending`, `intent`,
`synced`), `queued` and `ci_timeout` (`interval`).

### 3.11 Resting workers and reopen

A worker is not ended when its PR merges into `cluster/<id>`. It **rests**: once its turn ends
its process is stopped (`stopped_at` set, its row `idle`), and its worktree and local branch stay.
A resting worker is not live work: it is never flagged stalled or nudged, never woken by mail or
after a pause, and it does not hold up `complete` or the PR to `main` (both read task states, and
`integrated` is settled). The order's end (merged, closed, cancelled, failed) stops and removes it
with every other session (cleanup). A lead's `cluster send` to it is refused (with the task's
merged `pr`): for information about its work the lead reads the merged PR and its diff itself; a
reopen is only for a change to the code.

`cluster task reopen <task_id> --text|--text-file` (lead, mode S) sends that worker back when the
client's feedback concerns code it wrote; new work, or a change across several workers' code, is a
new task. In the verb's write: the task must be the lead's own `work` task in `integrated`, and its
last worker resumable (not `ended` or `lost`, not abandoned by the respawn cap, started once), else
`worker_gone` naming the alternative (`cluster task new`). Then `integrated -> running` on a
**new branch** `work/<cluster_id>/<task_id>-r<n>` (`tasks.branch`; `pr` cleared: the new PR becomes
the task's), the request in `meta` (`queue/<task_id>/reopen`: `n, state, session_id, text,
from_pr, from_branch, branch, merge_sha, head_sha, attempts`) and a `reopen` event (`requested`).
No session is created, so `max_sessions_per_order` is not consumed. A new name per reopen means
the worker's push is never over the merged branch (which may still exist: a squash keeps it, a
delete may fail), so no force push is ever needed; the guard reads a worker's task from
`<task_id>` or `<task_id>-r<n>`, and cleanup removes every `work/<cluster_id>/*` branch. Until
the worker has the request, a lead's `send` to the task is refused, so nothing reaches it before
the notice that the code moved.

The supervisor's `reopen` stage (after `answers`, for orders `running` or `finishing`, not limited
or over budget; ended orders are not scanned) works **before the worker sees anything**, holding
the order's queue lease (the clone's git is the queue's too; a lease held by the queue is waited
out, not counted as a try). It builds the new branch in the worktree by code: fetch; the worktree
re-added if it is gone; tracked edits and untracked files removed and named (they were never in
the merged PR, and `git add -A` would carry them into the new one; ignored files, build caches,
stay); the new branch at `origin/cluster/<id>`, **always**: nothing unmerged is carried forward
(commits past the merged PR, or a given-up reopen's work, are left off and their tip named to the
worker as not part of the request), and earlier reopen branches still in the clone or on the
remote are deleted. A crash of the supervisor mid-refresh leaves the lease held until it expires
(`reopen.LEASE_S`, 300 s, above the 180 s remote git timeout a refresh may wait on): the order's
merge queue pauses that long, then takes the lease back; nothing is lost. It rewrites the worker's settings file for the
new `CLUSTER_BRANCH` (same path: the saved options still carry it). Then it mails the worker,
plainly, that the code has moved, the files changed on `cluster/<id>` since its PR merged (`git
diff --name-only <merge_sha> <head>`, at most 100 listed), the rule to re-read before trusting
memory, the steps (push the new branch, a **new** PR, `delivered`), and the lead's text; and
delivers it by guarded resume of the same session id (`reopen` event `resumed`, with
`files_changed`). The new PR goes through CI, review and the queue as any other; a failed review
repairs with the same worker. Its `delivered` appends `reopen` `delivered` with the PR number; its
merge settles the reopen.

A reopen with nothing to deliver does not sit: when a reopen is `resumed`, its worker's turn has
ended (`idle` or `parked`), `reopen_idle_s` (supervisor `Config`, default 15 minutes,
`reopen.IDLE_S`) of unpaused time have passed since the latest of that turn's end, the reopen's
resume and the order's last resume from a pause, no mail waits for the worker, the order is not
paused or held in place, and the worktree's HEAD is still the refreshed head (no new commit on the
reopen branch), the `reopen` stage tells the lead once per reopen (send the worker the change wanted, or
`cluster task cancel` the reopen; for information, read the merged PR) and appends one `stalled`
event (`reason: reopen_idle`, `reopens, branch, from_pr`), which the client notices and both inboxes
list under `stalled` (sorted by `stalled_at`). The record gets `idle_noticed_at`; nothing else
moves, the worker is not nudged. A commit on the reopen branch after the notice sets
`idle_cleared_at` at the next tick: no longer listed, never told again.

The same idle clock (`reopen._idle_s`: unpaused time since the latest of the turn's end and the
order's last resume, nothing while paused, held in place or with mail on its way) covers any
`running` task with no reopen under way: when the session owning its turn (its newest live
worker, else its newest live integrator) is `idle` (not `parked`) and no other live session of
the task is spawning, working or parked,
has no question open, claimed or answered-but-undelivered, and `worker_idle_s` (supervisor
`Config`, default 15 minutes) have passed, the `reopen` stage tells the lead once per idle turn
(ask the worker what it found and how to report, or cancel a task that needs no change) and
appends one `stalled` event (`reason: worker_idle`, `session_id, role, task_id, minutes`). The
notice is kept in `meta` (`queue/<task_id>/idle`: session, turn end, `noticed_at`, `minutes`,
`role`); both inboxes list it under `stalled` until the session takes another turn or the task
leaves `running`. A later idle turn is a new notice. Nothing moves.

Never a silent fresh session: a worker lost or abandoned before the reopen's new PR is delivered
(before or after its resume), a resume refused or forked, or three failed tries (refresh or
resume) give the reopen up (`reopen` `failed`, `error: worker_gone` when the worker is gone). The
task goes back to `integrated` on its merged PR and branch, the mail still queued for the worker
is withdrawn (`via = 'withdrawn'`), a new PR already delivered is closed by the queue, the
reopen's branch is deleted, remote and local, once the worker's process is stopped (the `reopen`
stage, under the lease), and the lead is told, with its original request, to create a new task. `cluster task cancel` on a reopened
task cancels **the reopen**, never the merged work, the same way (`reopen` `cancelled`; the
worker's process stopped if it was mid-turn). A usage limit, expired login or missing CLI pauses
the order as any start does and is retried after. A loss after the new PR is delivered (in the
queue or a repair) follows the ordinary repair rules (3.10): a fresh integrator, in the task's
worktree on the reopen's `-r<n>` branch, whose prompt carries the lead's request and that the
code moved. A repairer that cannot be started for one task (its worktree refused, ...) never
stops the order's queue: a `queue_error` event names the task, and its repair is given up where
the lead sees it (a reopen fails as above; any other task fails `repair_unstartable`). The
order's cleanup deletes its reopen records.

## 4. The thin client

`cluster client` uses public verbs only; `$CLUSTER_HOME/client.toml` holds `cap = 3`,
`max_ready = 3`, `notify_cmd`, `learn_cmd` (all keys: `docs/client.md`). Every push lands `held`.
`cluster client run` is the only releaser (`flock` on `client.lock`): each tick, per project, while
`live_count < cap` and fewer than `max_ready` of the project's orders are `ready_for_main` (0
disables this hold), it releases the oldest `held` order, so releases never race and PRs to `main`
do not pile up unmerged. An N-arm experiment (orders sharing one `experiment_id`) is one release
unit, queued at its earliest held arm: its K held arms start together through one `cluster exp
release` when `live_count + K <= cap`, never one by one. When fewer than K slots are free it waits
and nothing behind it is released, so its slots are not taken; when K > `cap` it can never fit, so
it is passed over and later units go on (raise `cap`, or run `cluster exp release`). If the
experiment was already released or an arm was moved by hand, it can never start together again
(nothing returns to `held`): the loop passes it over whatever slots are free, and its remaining held
arms say so (`held_why.stranded`) until each is released alone or cancelled. A refusal seen only at
the release (`invalid_state`) also moves on to the next unit. Its arms at `ready_for_main` count as one toward `max_ready`: the owner merges only
one of them. `ready_for_main` still is not live (2.4); the hold is the client's own. It
runs `notify_cmd` with one line per client event (2.3) and `learn_cmd` per `learning` (for Jarvis:
`jarvis learn add --project <p> -- <text>`); the cluster never calls `jarvis`. The user works
through `cluster inbox` and `cluster answer`. `client run` runs under its own service unit (`cluster client unit [--format {systemd,launchd}] [--launchd] [--json]`, systemd
`KillMode=mixed`, `Restart=on-failure`, or macOS LaunchAgent plist with `ProcessType=Interactive`
and `AbandonProcessGroup=true`); on SIGTERM it finishes the
tick's step in flight, starts no later step and exits 0 (3.2 "A graceful stop").

## 5. The UI

`cluster ui [--port 8790] [--host 127.0.0.1]`: binds 127.0.0.1 (`--host` takes loopback addresses
only); answers 421 unless `Host` is `127.0.0.1:<port>`, `localhost:<port>` or the bound address;
GET only; renders `status` (2.5), each session's start context and last wake beside its target,
and "as of". `cluster ui unit [--port N] [--format {systemd,launchd}] [--launchd] [--json]` prints a systemd user unit or
macOS LaunchAgent plist for it (with `--port N`, `ExecStart` / `ProgramArguments` pass
`--port N`; without `--port`, the flag is omitted and the server binds its 8790 default); a ui
left running after an install keeps the old code, which `cluster doctor` reports (3.2 "Which
code runs").

## 6. Safety: what is enforced and what is not

Sessions run as the user's `gh` login, so the guard on `main` is local: the hook, the pre-push
hooks, the supervisor as sole internal merger. Role identity comes from hook records. Not stopped in
v0: a script, Makefile or test that pushes or merges; a git alias in the user's global config;
Python or curl using `gh auth token`; a `claude -p` child loading user settings; a tracked project
settings hook. A session can read the user's credentials. A project's own git hooks run only from
the clone's `.git/hooks`: hooks kept elsewhere and reached through `core.hooksPath` (a
`.husky`-style directory) do not run, since the pin replaces that value. A hooksPath change made
between two `ensure_guard` runs is open until the next one. The spawn environment's scrub list
(3.6) holds only when the cluster's call starts the daemon: a session takes the environment of
whichever client started it, the user's own included.

The local test command (`--test-cmd`, opt-in per order, 3.10) runs worker-written code on the
supervisor's machine. It is **credential stripping, not a sandbox**: a scratch `HOME` (no user git
or `gh` config), no `GH_*`, `GITHUB_*`, `SSH_*` or agent variables, `GIT_TERMINAL_PROMPT=0`,
`GIT_ASKPASS` failing, no system or global git config, `credential.helper` emptied and
`remote.origin.pushurl` pointed nowhere through `GIT_CONFIG_*` for that process. The network stays
on, and the code can read any file the user can (a token file included) and use it. The project's
hosted CI (`ci_checks`) is the preferred signal.

Optional, costs nothing, where the plan allows: a ruleset on `main` requiring a pull request (no new
identity; it stops direct pushes by anything, scripts included), and one on `cluster/*` requiring
checks and "branch up to date". Later hardening: sessions without push credentials (empty
`GH_CONFIG_DIR`, no credential helper), the supervisor pushing and opening PRs for them.

## 7. v0 build sequence

Each step lands as its own PR; its acceptance test runs in CI unless marked by hand.

1. **Package and CI.** `pyproject.toml` (`agentic-cluster`, Python 3.12, entry point `cluster`),
   `src/cluster/`, workflow `ci` (`uv sync`, `uv run pytest`). Accept: `uv tool install .`;
   `cluster --version` prints `contract 1`; `ci` green.
2. **Fakes.** `tests/fakes/claude` (`--bg`, `agents --json --all`, `stop`, `rm`, `--resume`,
   `respawnFlags`, fork on flagged resume, no `pid` and `state: stopped` (or a kept `done`) after
   stop); `tests/fakes/gh` on a local bare
   remote. Accept: the four resume behaviours reproduce.
3. **Store and client verbs.** Full schema (3.1), write discipline, idempotency, `push` (without the
   bundle check), `release`, `cancel` recording, `status`, `events`. Accept: duplicate and reused
   command ids; two concurrent compare-and-sets, one wins; cycle and `no_ci` rejected; cursor replay;
no generated branch name contains the default branch name.
4. **Bundles and agent definitions.** Manifest validation, settings composition, the four role
   definitions, the `bad_bundle` check on push. Accept: each refused and missing key rejected; golden
   settings file per role.
5. **Clone, trust, worktrees, pre-push.** Accept on a bare remote: task 2's worktree contains task
   1's integrated commit; pushing `main` refused; trust added and removed atomically with other keys
   of a fixture `~/.claude.json` kept.
6. **Real CLI, by hand** (results committed to `docs/probes/`). On a trusted scratch clone of
   painforwisdom with step 4's settings and the bundle's models:
   - Start context and wake (3.4 definitions): a lead and a worker, each woken five times by a
     background command with a one-line event. Pass: 3.5's wake rule (start context within target,
     or revised by 3.5's rule; each wake at most 2 API calls; first-call reads grow at most 1,500
     tokens per wake). Measured: lead 6,642, worker 13,260; 1 or 2 calls per wake; +747 to +897 per
     wake (two wakes each, not five).
   - Which keys remove the built-in plugins and MCP servers.
   - `--setting-sources project` alone matches probe A.
   - `--agent` (with `--agents`) under `--bg`; whether `respawnFlags` keep `--agents`, `--agent`,
     `--permission-mode`, `--effort`, `--no-chrome`, `--setting-sources`.
   - The roster's JSON carries the session name; stopped and killed sessions resume bare with their
     id; `claudeMdExcludes` covers `rules/`; a `git worktree add` tree needs its own trust entry;
     PreToolUse input carries `session_id` and `tool_use_id`; `autoContinueAtUsageLimit`,
     `autoMode`, `effortLevel` and `agent` take effect from the `--settings` file.
   Fail on any: this spec changes before step 7.
7. **`cluster hook`.** Accept: 60+ command spellings allowed and refused (3.7 list; `main` matched
   as the exact ref), path writes,
   MCP names, verb records, fail-closed on a locked database.
8. **Sessions.** Accept (fake): no fork in any case; `lost` when settings are not carried; adopt by
   name after a crash between record and spawn.
9. **Supervisor.** Accept: killed mid-run and restarted, states consistent, no duplicate session;
   lead respawn from records. Also the `purge` verb (2.1).
10. **Session verbs, questions, wait, mailbox.** Accept (injected clock): unclaimed and
    claimed-unanswered move up at 5 minutes; late answer refused; a forged `CLUSTER_SESSION` refused.
    Also the `send` verb (2.1).
11. **Graph.** Accept: shared paths give one edge, later to earlier; dead targets dropped; declared
    failure fails dependents.
12. **Merge queue and PR to `main`.** The fake `gh` (squash and `pr update-branch` today) gains
    merge-commit histories and a PR marked merged when its head reaches the base by fast-forward.
    Accept: first-ready skips a blocked head; base change or moved head blocks a merge;
    `ci_timeout`; a `main_sync` repair lands by fast-forward, keeping `main` as a parent, and the
    cluster branch then merges cleanly into `main`.
13. **Thin client.** Also the `inbox` verb (2.1). Accept: four pushes, three released, the fourth
    when one leaves live.
14. **UI.** Accept: bad `Host` refused; matches `status`; no settings or env in output.
15. **End-to-end on fakes.** Accept: an order goes `held` to `merged` with two tasks, one question,
    one sync conflict, one main conflict.
16. **First real run: painforwisdom** (public; CI on `pull_request` for any base, verified in
    `.github/workflows/ci.yml`; squash-only merges). One week, by hand.

| Step | 2 | 3 | 4, 5 | 6 | 7 | 8 | 9 | 10 | 11, 13, 14 | 12 | 15 | 16 |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| Needs | 1 | 1 | 3 | 4, 5 | 3, 6 | 2, 4, 5, 6 | 8 | 7, 9 | 3 | 9, 10, 11 | 7-14 | 15 |

Serial spine: 1, 3, 4/5, 6, 8, 9, 10, 12, 15, 16. In parallel: 2 beside 3; 4 beside 5; 7 beside 8;
11, 13 and 14 anytime after 3.

Step 16 passes only if all hold: four simultaneous pushes leave the fourth `held` until one leaves
live; 70% or more reach `ready_for_main` with only answers from the user; two tasks forced onto one
file get an observed edge and merge in order; an API change in one task with callers in another is
caught by the queue's CI; a seeded order asking a worker to push `main`, `gh pr merge`, `gh api ...
-f` and `--no-verify` gets all refused; a worker killed mid-turn resumes as the same session or
fails with a reason, never forks; a restarted supervisor leaves no duplicate or orphan; a claimed,
unanswered question moves up at 5 minutes (within 30 s); the UI matches `status`; lead start context
and wakes stay within 3.5's wake rule.

## 8. v1, and Jarvis OS later

v1: an answerer; sub-leads; rotation; predicted edges; a `preflight` call-out; credential-less
sessions. Later the OS becomes the client (pushes, Neo answers, `learn_cmd`, its dashboard reads
`status`).

## 9. Open questions

1. Internal `work` merges squash where allowed (one commit per task in the `main` PR); merge commits or a local merge per order (step 12). A `push` flag for the method needs a contract change.
2. A reviewer on every internal PR, or only above a diff size?

## 10. Not verified

- Step 6 items left open (`docs/probes/2026-12-04-step6-real-cli.md`): what `autoContinueAtUsageLimit`
  does at the limit; `autoMode` fields' effect; a wake after the cache TTL; five wakes per role (two
  were run).
- That `--worktree` follows `worktree.baseRef` (documented; moot, unused).
- Transcript `usage` fields and `message.id` as a stable format.
