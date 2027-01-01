# The thin client

`cluster client` (design 4, build step 13) stands in for a future external client. It talks to the
cluster only through the public verbs (`cluster <verb> --json`) and to GitHub only through
`gh pr view`. It never opens `cluster.db` and never merges: the user clicks merge.

## What it does

| Job | How |
|---|---|
| Push orders | `cluster client push <order file>`: validates the file, then `cluster push`. Every push lands `held`. |
| Cap and FIFO | Each tick, per project, while `live_count < cap` it releases the oldest `held` order (`cluster release`). An experiment's K held arms are released together (`cluster exp release`), only when K slots are free ("Experiments" below). `ready_for_main` is not live (design 2.4), but while `max_ready` or more of a project's PRs to the default branch await the user's merge (an experiment's ready arms count as one), releases in that project wait, and `client inbox` says why (`releases_held`, and per order `held`). |
| Questions | Client-owned questions (from `question` events, or `escalated` to `client`, text read through `status --order`) are recorded, shown once, reminded after `remind_minutes`, and answered with `cluster client answer`. A question whose text cannot be read now is not recorded: its event is handled again next tick. The answer is recorded first, then delivered with `cluster answer`; a delivery that fails for now is retried with backoff, one the cluster refuses (exit 1 or 2) is final and shows in the inbox as `failed` with the reason. A question you already answered (an interim `wait`) takes another `cluster client answer`: on a `ci_not_reported` question it replaces your answer and the queue applies it (`skip-check` under the usual rules); otherwise the cluster mails it to the asker as a follow-up and the question stays answered. Your answer to a question a worker, integrator or reviewer asked also reaches the order's lead as a notice naming you as the one who decided (docs/design.md 3.8 "Who hears an answer"); `status --order`'s `answers` shows who asked, escalated and answered and when each had it. |
| PR ready | `ready_for_main` is shown once per head SHA. The loop polls the PR with `gh pr view <n> --repo <owner/name> --json state,url,reviews,comments,isCrossRepository,headRepositoryOwner` every `poll_seconds` (backing off while `gh` fails) and sends `cluster feedback --kind merged`, `closed`, or `review --text`. Only these send the cluster back to work, each once, and only from a trusted author: a CHANGES_REQUESTED review, or a COMMENTED review or a PR comment starting with `review_marker` (default `/cluster`; the marker is stripped). Trusted: the login is `review_login` (default: the repo's owner; compared without case), or GitHub reports the item's `authorAssociation` (part of `reviews` and `comments`) as `OWNER`, `MEMBER` or `COLLABORATOR`; an item without an association trusts only that login, so an app's review (association `NONE`) is not trusted; `[bot]` logins are refused as well. Approvals and other comments are ignored. A CHANGES_REQUESTED review by anyone else is not relayed: a `review` notice names its author and says it was ignored, without its text, for the first 3 per order, then one notice counts the rest and no more follow. A review relayed before this rule existed is not noticed. To trust another reviewer, make them a collaborator on GitHub. The poll also reads `isCrossRepository,headRepositoryOwner`: a PR whose head is not a branch of the repository (or whose read lacks them) is not acted on at all, with one notice. While the round that feedback started runs (`running`, `paused`, `finishing`), the PR is still polled and new review feedback is relayed the same way: the cluster mails it to the lead without changing the order's state. Merged and closed are relayed only from `ready`. |
| Learnings | Each `learning` event is filed once through `learn_cmd` (default: appended to `$CLUSTER_HOME/client/learnings.md`). A learning that fails is retried with backoff and listed under `failing_learnings`; it never blocks the others. |
| Problems | `failed`, `stalled`, `command_failed`, `rejected`, `merged`, `cancelled` become notices. A `stalled` event with `reason: reopen_idle` (design 3.11: a reopened worker idle with no new commit) is worded as such and listed under `stalled` with its `reason` and `task_id`; so is one with `reason: worker_idle` (a running task's worker idle with nothing delivered, asked or mailed: the lead was told), `reason: review_stuck` (design 3.10: a PR's reviewer re-driven `review_redrives` times with no verdict; also `pr`; `cluster pause` then `cluster resume` tries the review again) and `reason: turn_error` (a session whose turns keep ending on an API error, past its re-drives). Every `minutes` on a `stalled` event counts unpaused time only. A `guard_unknown` event (design 3.2: the push guard could not read the clone's git config for `guard_unknown_after` ticks in a row, its `git` killed or timed out) becomes one `[guard_unknown <order>]` notice per streak; nothing is held, the guard keeps retrying, and `cluster doctor` names the order until it looks again. An order held at `finishing` by another order for `wait_minutes` or longer becomes one `[waiting <order>]` notice per wait (not per tick), naming the blocking order and its PR to the default branch, whose merge clears it. |
| Contract | Every reply and every event must carry `contract: 1`. Another contract, or `schema_too_new`, stops `client run` with a `[halted]` notice and `halted` in `client inbox`; nothing of that reply is taken in. |

The contract has no budget or usage-limit event (design 1: usage is reported only), so there is
nothing of that kind to surface yet.

## Commands

```bash
cluster client run                        # the loop; Ctrl-C or SIGTERM ends it after the step in flight
cluster client unit                       # a systemd user unit for it (below)
cluster client run --once                 # one tick (for cron or a test)
cluster client push examples/orders/feature.toml
cluster client push --check my-order.toml # validate only
cluster client inbox                      # questions, ready PRs oldest first, failures, stalls,
                                          # held orders and why, the loop's last tick
cluster client inbox --project app        # only app's rows (and `--order <id>`: one order's)
cluster client answer q-1a2b3c4d "Use SQLite"
cluster client answer q-1a2b3c4d -- "-h is fine"   # an answer starting with a dash
cluster client answer q-1a2b3c4d --text-file answer.md   # or `--text-file -` for stdin
cluster client answer q-1a2b3c4d "Use SQLite" --project app   # refused unless it is app's
cluster exp summary --since 30d           # which profile wins across experiments ("Experiments")
cluster inbox                             # the cluster's own view (design 2.1), read from the store
cluster inbox --project app --json        # the same, one project (or `--order <id>`)
cluster events --tail 50 --project app    # the last 50 of app's events, and the cursor after them
cluster events --after 1234 --project app # then continue from that cursor, app's events only
cluster answer q-1a2b3c4d "Use SQLite" --project app --command-id c-1   # the verb, guarded
```

Only one `client run` at a time (`flock` on `$CLUSTER_HOME/client.lock`); a second one exits with
`client_running`. Every command prints one JSON object (`--json`: on one line); `run` also prints
its notices, one line each, before that object.

## Running the loop as a service

`cluster client unit` prints a systemd user unit for `client run`, as `cluster supervisor unit`
does for the supervisor: the absolute `cluster`, `CLUSTER_HOME` and the `PATH` captured when it
is printed, `Restart=on-failure`, `After=cluster-supervisor.service`, and `KillMode=mixed` with
`TimeoutStopSec=90`. A stop sends SIGTERM to the loop only: the step in flight (a `cluster` or
`gh pr view` child included) runs to its end, no later step of the tick starts, and the loop
exits 0. Each step is resumable from `client/state.json`, so the next start continues.

```bash
cluster client unit > ~/.config/systemd/user/cluster-client.service
systemctl --user daemon-reload
systemctl --user enable --now cluster-client
```

**Moving off the transient unit.** A loop started with `systemd-run --user --unit=cluster-client
... client run` runs in a transient unit: it has no file, is gone once stopped, and its
`KillMode` is the default (every child signalled). One-time migration, at a quiet moment (no
session `working` or `spawning`):

```bash
cluster client unit > ~/.config/systemd/user/cluster-client.service   # with CLUSTER_HOME set
systemctl --user kill --kill-whom=main --signal=SIGTERM cluster-client  # the loop only
while systemctl --user is-active --quiet cluster-client; do sleep 1; done
systemctl --user reset-failed cluster-client 2>/dev/null || true       # forget the transient unit
systemctl --user daemon-reload
systemctl --user enable --now cluster-client
systemctl --user cat cluster-client | grep -E 'KillMode|ExecStart'     # the file, not a transient
```

The supervisor's unit file is replaced the same way (`cluster supervisor unit >
~/.config/systemd/user/cluster-supervisor.service`, `daemon-reload`): the new one adds
`KillMode=mixed` and `TimeoutStopSec=180`; it takes effect at the unit's next start.

## The body of the PR to the default branch

The cluster writes it from the lead's latest `cluster complete --summary` (or `--draft`, a long
text sent in parts), byte for byte (through `gh --body-file`), followed by the skipped-checks and
feedback-handled sections and the footer; it rewrites it on every round and on every re-sync with
the default branch. GitHub takes at most 65,536 characters: a summary that does not fit with those
sections is cut at its end, with `…` there. A summary the lead passed
as one line arrives as one paragraph: a heading a project's CI requires on its own line is then
missing. The lead's `complete` now refuses such a summary (`bad_args`: a `##`..`######` heading after
text on its line, or over 300 characters with no line break), so the lead retries with line breaks. To repair
an order already at `ready_for_main`:

- Ask for it as review feedback: a `/cluster` comment on the PR such as `/cluster re-complete with
  the same summary as Markdown, the heading "## How to validate in production" on its own line`.
  The order goes back to `running`, the lead completes again (no task is needed), and the body is
  rewritten; CI is re-verified on the same head.
- Editing the body on GitHub by hand holds only until the cluster next writes it (the next round or
  re-sync), which puts the stored summary back.

There is no verb that replaces the stored summary without a round: the lead's session is stopped
while the order is `ready_for_main`, and `complete` is accepted only from `running`.

## Several leads on one home: filters and guards

Each project's lead reads and acts on its own project only. Without these flags every output is as
before.

| Need | How |
|---|---|
| My project's inbox | `cluster inbox --project <p>` and `cluster client inbox --project <p>`; `--order <id>` narrows to one order (`cluster inbox`: `unknown_order` if there is none, `bad_args` if it is in another project). Every row carries its `project`. |
| Answer safely | `cluster answer <qid> <text> --project <p>` (client or lead) and `cluster client answer <qid> <text> --project <p>` refuse with `wrong_project` (exit 1; the error names the question's real project and order) when the question belongs to another project, before anything is recorded: the command id stays free, the question stays open. `cluster client answer` also refuses (`unknown_question`) when it cannot confirm the project: it has no record of the question and the cluster does not list it as open. A question whose order row is gone is refused with `order_missing`. |
| Start reading events near the end | `cluster events --tail N [--project p] [--order id]`: the last N matching events, oldest first (N at most 1000), and `next_after`, the newest event id; continue with `--after <next_after>` and the same filters. `--tail` and `--after` exclude each other, and so do `--tail` and `--limit` (`bad_args`: N is the count). |
| Read one project's or order's events | `cluster events --after <id> --project <p>` / `--order <id>`. When fewer than `--limit` events matched, `next_after` is the newest event id looked at, so the next read does not scan the other projects' events again. |
| Why is my order not moving? | `cluster status`: a paused order (`paused`, or a pause held in place: `held`, `starting`, `finishing`, `ready_for_main` keep their state) carries `pause: {reason, since, held_in_place, lifted_by, until, detail}`. `lifted_by` is `cluster` when the supervisor lifts it by itself (`usage_limit` at `until`, its reset; `guard_unavailable` once the hook self-test passes; `agy_verifying` once the agy self-test passes), else `resume`: only `cluster resume <order>` lifts it (`ceiling`, `client_pause`, `client_stop`, `guard_tampered`, `agy_unverified`, `auth_failed`, `cli_missing`, `dependency_failed`, ...). `cluster inbox` lists the live ones under `paused`. An ended order (`merged`, `cancelled`, `failed`) never shows a pause. |
| Why did my order fail with `start_refused`? | Its lead's start was refused for a reason no resume clears: the vendor refuses what the repository itself tracks (today agy's `vendor_files_in_tree`), which every clone and every start meets again. The first such lost lead is the last: a `starting` order moves to `failed` (`start_refused`), and its `cluster_state` event carries `rule`, `detail` (the vendor's message), `final: true` and `hint`; the `[failed <order>]` notice names them. A lead replaced mid-run stays paused for good with the rule instead (`pause.lifted_by: none`). Either way `cluster status` shows `refused: {rule, detail, at, hint, final}`, and `cluster resume` is refused with error `start_refused` (the same fields) and starts nothing: change the repository or the vendor, and push a new order (a paused one: `cancel` it). Other start failures keep their handling (retries up to `lead_replacements`, environment holds, gate pauses). |
| Why is my order still held? | `cluster status`: each held order carries `held_why: {reason, since, position, live_count, cap, ready_for_main, max_ready, depends_on_unmet, detail}`, `reason` one of `cap` (the project's live count, plus the held orders ahead of it, is at the cap), `max_ready` (that many PRs to the default branch await the owner's merge), `release_pending` (under the cap: the loop releases it at its next tick; with no loop ever run on this home the detail says to release it with `cluster release <order>`, or `cluster exp release <exp_id>` for an experiment's arm). An experiment's arm explains its whole experiment: under `cap`, `experiment <exp_id> needs <K> slots (cap = <cap>)` (the loop never releases it) or `experiment <exp_id> waits for <K> free slots (<live>/<cap> live)`; `stranded: true` marks an arm whose experiment can no longer start together, and the detail names the commands that free it. `ready_for_main` counts an experiment's ready arms once. `since` is when it was pushed. A `depends_on` not merged yet is listed too: it does not hold the release, it holds the order's PR to main. The cap and `max_ready` are those the client loop runs with: it loads `client.toml` once at start and publishes `config: {cap, max_ready, tick_seconds, wait_minutes, stall_minutes, loaded_at}` in `client/state.json` (written when it differs, so once per start) (`config_source: client_loop`; restart the loop to apply an edited file). Without that, `client.toml` is read (`config_source: client.toml`), or the defaults when it does not parse (`defaults`), and `config_note` says why the numbers may differ from a running loop. `cluster inbox` lists them under `held`; `cluster client inbox` shows the same as of the loop's last tick. |
| Why is my order stuck at `finishing`? | `cluster status`: a cluster whose PR to the default branch is held by another order carries `waiting: {reason: "orders", since, waited_s, on, edges, detail}` (design 2.5): `on` the blocking orders with their state and final PR (`main_pr`, `url`), `edges` the edges holding it (`edge_id`, `kind` observed or declared, `paths` that caused it), `detail` what clears it; each of the project's `edges` says whether it is `blocking`. `cluster report --order` shows the same and `waited_on_orders_s`, kept apart from review time. Once the wait passes `wait_minutes`, `cluster inbox`, `cluster client inbox` (as of the loop's last tick) and `cluster doctor` list it under `waiting` / `order_waits`. Nothing to do but merge (or close) the blocking order's PR. |
| Is my order stuck with nothing paused? | `cluster doctor` (and `--json`): `stalls` lists every live order, not paused, with no progress for `stall_minutes` (default 30) of unpaused time, and what it waits on (`waiting_on`: a review assigned to a reviewer and its state since when, an idle lead, worker or integrator, an unanswered question, CI pending since when, another order), with one `stalled: ...` problem line each. `cluster inbox` lists the same under `stalls`, `cluster status` on the cluster as `stalled`. A review whose reviewer will not act is re-driven by the queue itself (design 3.10); one past its re-drives shows under `stalled` with `reason: review_stuck`. |
| Was a session's `cluster` command refused by Claude Code itself? | `cluster status`: the cluster carries `denied_calls: [{reason: "harness_permission_denied", verb, chars, at, session_id, role, hint}]`; `cluster inbox` lists the same under `denied_calls`, with the order. The cluster's hook allowed the call, Claude Code's permission check refused it, and the verb never ran, so an order can sit still on it (a refused `complete` leaves it `running`). For `complete` the text is too long or quotes a command a deny rule names: the lead should send the whole summary with `cluster draft '<part>'`, in parts of at most 8,000 characters, then run `cluster complete --draft` once (never one `complete` per part: once one is applied a second is refused, and its summary alone is the PR text); changing an allow rule does not help. The hint for every other verb that takes `--draft` says the same; for a verb without it, send it again shorter or reworded. No question is asked and no notice is sent. The entry goes once a later call of the same verb is applied; the `verb_denied` event stays. |
| Is the client loop running? | Each tick records `last_tick` in `client/tick.json` (a loop from before that file kept it in `client/state.json`: the later of the two counts). Both inboxes carry `client_loop: {last_tick, age_s, loop, down, detail}` (`cluster inbox`: also `config`, as above). `loop` is `running`, `down` (the last tick is older than 30 ticks, at least 5 minutes: then `loop_down` gives the words and a `release_pending` order's `detail` says so too) or `never_run` (no tick ever recorded on this home: a neutral fact, no warning). |

## Lead cost: the client-side project lead's usage per order

Each project has one long-lived Claude Code session outside the cluster, the project lead (started
by hand in the project's checkout, e.g. `cluster-lead-<project>`): it elicits the work, writes the
order file, `cluster client push`es it, follows it with `cluster status/events/inbox/report`,
answers (`cluster client answer`), relays (`cluster feedback`, `cluster send`), verifies the final
PR (often through a `reviewer` subagent of its own) and merges or hands it over. It has no hook and
no session row, so the cluster's own usage counts never include it. The client counts it, with no
model call (`src/cluster/thin_client/leadcost.py`):

- **Who is calling.** Every `cluster client push|answer|inbox` and every client verb of the cluster
  that names an order or a project (`status --order|--project`, `report --order`, `events --order`,
  `feedback`, `send`, `cancel`, `pause`, `resume`, `release`, `sync`, `push`) appends one line to
  `client/lead_calls.jsonl` when it runs inside a Claude Code session: the session id from
  `CLAUDE_CODE_SESSION_ID` (Claude Code sets it for its tool subprocesses; a subagent's Bash gets
  its parent session's id), else from `<claude config>/sessions/<pid>.json` of `CLAUDE_PID` or of
  the nearest ancestor process that has one (that file also gives the session's `name` and `cwd`);
  its transcript `<claude config>/projects/<cwd, non-alphanumerics as ->/<id>.jsonl`, else the one
  `projects/*/<id>.jsonl`. Nothing is recorded from a plain shell (no session found), from a
  cluster session (`CLUSTER_SESSION`/`CLUSTER_ROLE`: the cluster counts those) or from the loop's
  own `cluster` children (it sets `CLUSTER_CLIENT_LOOP`). The line is appended outside any store
  transaction (`send` records it after the verb has run), takes no lock, and every error is
  swallowed: a sighting never slows or fails a verb. A plain `cluster status` names no order and
  records nothing.
- **Which sessions count.** A sighted session is project P's **lead** when its cwd is inside P's
  registered checkout (`lead_checkouts`; with nested checkouts, the longest one holding the cwd
  wins), or, for a project with none registered, when its name is `cluster-lead-<P>`. A lead's
  whole transcript counts for P. Any other sighted session (one that merely ran a verb) adds its
  turns that name an order to `other_sessions` (never in the order total) and the rest to
  `ignored`. Both are also kept on its transcript, so when the session is recognised as P's lead
  later (a later sighting gives its name or cwd, or `lead_checkouts` changes), they move to P's
  attributed and unattributed buckets: a role decided late loses nothing. A lead that stops being
  one keeps what it added. Every call read is in exactly one class: attributed, unattributed,
  `other_sessions`, `ignored` or `uncounted`; summed over the projects they are every distinct
  call read.
- **Folding.** The loop moves the spool aside and folds it into `state.json` `lead_calls`: per order
  (and per project), each session's `{transcript, name, cwd, first, last, calls}`. A lead
  restarted under a new session id is a second session of the same order; both are read.
- **Attribution.** At most every `poll_seconds` the loop reads each sighted transcript
  incrementally. The unit is the **turn** (a user prompt to the next; tool results, Stop-hook
  feedback and compaction summaries continue it), not the API call: the order is usually named
  once (the prompt, a `--order` argument, a tool result) while the turn's other calls serve the
  same request. A turn's orders are those of the transcript's projects named in its prompt, its
  tool calls' inputs or its tool results (assistant prose is not read): the order id or cluster
  id (`k-...`), not followed by a letter, digit, `_`, `-` or a `.` that goes on (`o-1.5` is not
  `o-1`; `o-1.` at a sentence's end is); the URL of the order's PR in the order's own repository
  (`github.com/<owner>/<repo>/pull/<n>`); or `PR #<n>` / `gh pr <verb> <n>`, only in a turn that
  names no other repository (a GitHub URL, `--repo`/`-R`, `owner/repo#n`). In doubt, a turn names
  nothing. Each API call of the turn (a distinct `message.id`, not `<synthetic>`, not an API
  error) is split equally between its orders by the largest remainder: tokens, and calls kept as
  integer units (720720 per call), so every share sums back exactly; a call shared by three
  orders shows 0.3333 calls each in the JSON and the totals stay exact. The text of `cluster
  report` shows every call count whole: a count holding a share is rounded and marked `~`
  (`~63 calls`), and under half a call reads `<1`. A lead's turn naming none goes to its
  project's `unattributed` bucket (split equally between the projects it leads). Attributed plus
  unattributed is therefore every call of the lead's transcripts, field by field. Subagent
  transcripts (`<session>/subagents/*.jsonl`) go wholly to the turn that spawned them: the turn
  whose prompt, tool calls or results name the file's agent id, else the turn whose time span
  holds the subagent's first entry; they are also kept apart (`subagent_usage`).
- **Counting once.** A turn is counted once it is closed (the next prompt) or the file has had no
  new line for `lead_settle_minutes`; the open turn is kept in the state, so no line is read
  twice. Every call counts at most once across all transcripts and subagent files, by its
  message id: a forked or resumed session copies earlier messages, ids included, into a new file.
  The counted ids are 8-byte digests appended to `client/lead_seen.bin`, at most 1,000,000 (8 MB);
  past that bound a new call is not counted (`uncounted`), an under-count, never a double count.
  The state is the single source of truth: `lead_usage.seen_bytes` records how much of that file
  its counts cover. Each read first cuts the file back to that length, then appends its ids, then
  writes the state with the new length. A crash after the append, a failed state write or a torn
  tail leaves bytes past `seen_bytes`; they are cut at the next read, and the calls they stood for
  are read again from the committed offsets and counted then: a crash at any point loses nothing
  and counts nothing twice. Only one loop runs per home (`client.lock`, taken by `client run`
  and `--once`), so one process owns the file. A
  file that is no longer the one read (another inode, shorter than the position, or other bytes
  just before it) is read again from its start (`resets`); its calls already counted are skipped
  by id. A line longer than 32 MiB is skipped unparsed, streamed past, never held whole
  (`skipped_lines`, with when: `skipped_spans`); a missing file is marked `missing`, with when it was
found gone and the period of data it may have taken uncounted (`gone_at`, `lost_periods`; none
when the last read had read it to its end and seen it unmodified for a day: `quiet`), lead
subagent files likewise, with the orders of their spawning turn. Calls past
the id bound keep the orders their turns named (`named`). `cluster report` makes each a gap only of
the orders it could concern (design 2.5 "Order cost"). None of these fails the loop or a report.
- **Lock and budget.** The transcripts are read outside the state's lock, on a snapshot, at most
  64 MiB and 5 s per tick (16 MiB per file; the next tick resumes where this one stopped). The lock
  is taken only to fold the spool and to write `lead_usage` and `lead_calls` back, and
  `state.json` is written only when something changed, so `client push`, `answer` and `inbox`
  never wait on a read. Only this loop step writes those two keys.
- **Pruning.** An order in a final state (`merged`, `cancelled`, `failed`, or its merge or close
  reported) whose last lead call is older than `lead_keep_days` keeps only its totals: its
  sightings and session list go. A transcript not modified for as long keeps its position and
  totals, not its turns (a subagent file appearing later lands in `unattributed`).
- **Limits.** Turns before an order id exists (eliciting the order before it is pushed) name no
  order: they land in `unattributed`. Aliases are those known when a line is read (the cluster
  id from the order's first event, the PR from `ready_for_main`). A `cluster status` with no
  `--order` lists every live order, so the turn it ran in is shared by all of them. The supervisor
  never reads any of this; `cluster status` and `cluster report` only read `state.json`.

`cluster status` and `cluster report --order` show it (design 2.5 "Client lead"): `client_lead`
per order (with `other_sessions`, and its subagents as their own line `subagents: {usage,
by_model, estimated_usd}`), `usage_total_with_client` and
`estimated_usd_total_with_client` in its totals, and per project the attributed, unattributed and
total usage of the lead, `other_sessions`, `ignored`, `uncounted`, `skipped_lines` and
`subagents` (the lead's subagents on the project's orders, and those attributable to none).

**Reconciliation.** Besides the buckets, every distinct call read is counted once more, whatever
bucket it lands in: `lead_usage.read` (`{by_model, since}`; on a state from before it, it starts
from the buckets' sum at `since`). `cluster report --orders` (design 2.5 "Order cost") compares
the two exactly: attributed + unattributed + other_sessions + ignored + uncounted = read.

## Configuration: `$CLUSTER_HOME/client.toml`

Every key is optional; an unknown key or a bad value is refused (`bad_args`).

| Key | Default | Meaning |
|---|---|---|
| `cap` | `3` | live clusters per project before pushed orders wait `held`; each arm of an experiment is one, and an experiment with more arms than `cap` is never released by the loop |
| `max_ready` | `3` | PRs to the default branch awaiting your merge, per project, at which further releases wait (and `client inbox` warns); all the ready arms of one experiment count as one; `0` disables |
| `notify_cmd` | unset | argv template run per notice, besides printing it; placeholders `{line}`, `{kind}`, `{order_id}`, `{project}`; the line is also on stdin |
| `learn_cmd` | unset | argv template run per learning; placeholders `{text}`, `{project}`, `{order_id}`. Unset: append to `client/learnings.md`. `""`: file nothing, and `cluster inbox` lists recent learnings |
| `tick_seconds` | `2` | pause between ticks |
| `poll_seconds` | `60` | how often a ready PR is read with `gh` |
| `remind_minutes` | `30` | re-notify an unanswered question after this long |
| `wait_minutes` | `15` | an order waiting at `finishing` on another order this long gets a `[waiting]` notice (once per wait) and is listed under `waiting` in both inboxes and in `cluster doctor`; published in the loop's `config` |
| `stall_minutes` | `30` | an order `running` or `finishing`, not paused, with no progress this long (unpaused time) is a stall: listed under `stalls` in `cluster inbox` and `cluster doctor` (with a problem line naming what it waits on) and as `stalled` on its cluster in `cluster status`; published in the loop's `config` |
| `judge` | `"user"` | who answers questions at the client; v0 has only the user (an answering model is v1, design 8) |
| `gh` | `"gh"` | the `gh` executable |
| `cluster_cmd` | unset | argv prefix for the verbs; unset: this Python's `-m cluster` |
| `review_marker` | `"/cluster"` | the prefix that makes a comment review feedback |
| `review_login` | the repo owner | the login whose reviews and marked comments always count (owners, members and collaborators count too) |
| `backoff_max_seconds` | `300` | ceiling of the jittered exponential backoff (5 s, 10 s, ... times 0.5 to 1) on failing notices, learnings, answer deliveries and `gh` reads |
| `lead_cost` | `true` | read the client-side project lead's transcripts into usage per order ("Lead cost"); `false`: sightings are still appended, nothing is read |
| `lead_settle_minutes` | `10` | a lead turn with no new line in its transcript this long is counted although no next prompt has closed it |
| `lead_checkouts` | `{}` | a table `project = "<path>"`: a session whose cwd is inside that path is the project's lead ("Lead cost"); a project not listed takes the session named `cluster-lead-<project>` |
| `lead_keep_days` | `30` | after this many days a final order's lead usage keeps only its totals, and a transcript not modified keeps only its position and totals |

Templates are split like a shell line and each placeholder is replaced inside its own argument; no
shell ever parses a learning's or a notice's text. A text can still start with a dash, so put `--`
before any placeholder that carries text, or the tool you call may read it as an option. For
Jarvis OS: `learn_cmd = "jarvis learn add --project {project} -- {text}"`.

```toml
cap = 3
max_ready = 3
notify_cmd = "notify-send -- cluster {line}"
learn_cmd = "jarvis learn add --project {project} -- {text}"
```

## State: `$CLUSTER_HOME/client/`

`state.json` holds the event cursor, the orders and questions the client knows, an outbox of
notices (with the channels each was delivered on), the learnings still to file, the settings the
running loop loaded (`config`), and the
project leads' sessions and usage ("Lead cost"): `lead_calls` (`{orders: {order_id: {project,
sessions: {session_id: {transcript, name, cwd, first, last, calls}}}}, projects: {project:
{session_id: ...}}}`) and `lead_usage` (`{orders: {order_id: {project, by_model,
subagent_by_model, sessions, last, pruned}}, other: {order_id: ...the same}, unattributed,
ignored, uncounted: {project: {by_model, subagent_by_model, sessions, last}}, (`uncounted` also
`named`, `named_unknown_until`, `named_overflow_until`), transcripts: {path: {session_id, projects,
leads, offset, size, ino, tail, skipping, skipped_lines, skipped_spans, read_through, open, carry,
turns, subagents, held: {other: {order_id: counts}, ignored: {project: counts}}, missing, gone_at,
lost_periods, quiet, resets, mtime, pruned}}, seen_bytes, resume_at, read_at, settle_s}` (a
subagent cursor also keeps `size, read_through, missing, gone_at, lost_periods, quiet`);
`by_model`: `{model: {input, output, cache_read, cache_write, cache_write_5m, cache_write_1h,
cache_write_unsplit, api_units}}`, 720720 units per call). Sightings wait in `lead_calls.jsonl`
(append only) until the loop folds them; the counted message ids are in `lead_seen.bin`. An order record also keeps its `cluster_id` (from its events). It is rewritten
under `flock` on `state.lock` by temp file, fsync and rename, and only when its content changed: a
transaction that changes nothing and every read leave the file alone, so an idle loop does not
write it at all (before, each tick rewrote the whole file about eight times).

What the loop refreshes every tick is kept in the small `tick.json` instead: `last_tick`, the last
tick's `status` snapshot (`holds`: per project, why nothing was released,
`max_ready` or an experiment wider than `cap`;
`held_why`: why each held order waited; `ready_experiments`: `{order_id: experiment_id}` of the
experiment arms at `ready_for_main`; `waiting`: the orders
waiting at `finishing` on another order for `wait_minutes` or longer, with `waited_s`), and the PR
poll schedule (`polls: {order_id: {reset, next_poll, gh_attempts}}`, counted from the order's last
`ready_for_main`, event id `reset`, which polls the PR at once). Only the loop writes it, by temp
file and rename without fsync: a lost copy is rebuilt at the next tick, at worst a PR is polled
early. A `state.json` from an older loop that still holds `last_tick`, `holds`, `held_why` or
`waiting` is read for them until `tick.json` has them; the loop's next tick drops them. An event's reactions and the cursor past it
are written together, so after a crash an event is handled again only if nothing of it was saved;
every reaction is keyed (question id, order and head SHA, event id), so handling it twice queues
nothing twice. A notice is printed once and its command retried until it succeeds; a learning
stays queued until `learn_cmd` exits 0. Command ids are derived (`client-release-<order>`,
`client-exp-release-<exp_id>`, `client-answer-<qid>-<hash of the text>`, `client-feedback-<order>-<kind>-<attempt>`), so a retry
after a crash is a duplicate, not a second command. Every verb is called with its options as
`--name=value`, then `--json`, then `--` and the positionals (`exp`'s subcommand goes before the
options), so no answer or comment text is ever read as an option.

A `state.json` that does not parse (or has the wrong shape) is moved aside to
`state.json.corrupt-<unix time>` and the state is rebuilt from the event log (cursor 0). During
the replay reactions are recorded but notices and learnings are suppressed; once caught up, the
client re-sends only what is still open (questions awaiting an answer, PRs still ready), adds a
`[recovered]` notice, and `client inbox` shows `recovered`. Learnings not yet filed when the file
was lost are not filed again (`cluster inbox` lists recent ones when `learn_cmd = ""`).

## The order file

TOML (`.toml`) or JSON (`.json`), one table. Examples: `examples/orders/`.

| Key | Required | Type | Becomes |
|---|---|---|---|
| `kind` | yes | `feature`, `work_order`, `investigation`, `review` | `--kind work` (the first three) or `review` |
| `project` | yes | string | `--project` |
| `repo` | yes | `owner/name` | `--repo` |
| `default_branch` | yes | string | `--default-branch` |
| `title` | yes | string | `--title` |
| `brief` or `brief_file` | exactly one | text, or a path relative to the order file | `--brief` (content behind a one-line kind header) |
| `ci_checks` or `test_cmd` | at least one | list of check names / string | `--ci-check` each / `--test-cmd` |
| `order_id` | no | default `<project>-<slug of title>-<8 hex of the file>` | `--order-id` (push's idempotency key) |
| `depends_on` | no | list of order ids | `--depends-on` |
| `ci_timeout_min` | no | positive int | `--ci-timeout` |
| `pr` | review only | positive int | `--pr` |
| `bundle` | no | `name@version` | `--bundle` |
| `model`, `effort` | no | string | `--model`, `--effort` |
| `vendor` | no | `claude` (default); `codex`, `agy` once their adapters land (docs/vendors.md) | `--vendor` (refused `unknown_vendor`; `effort` must be one the vendor takes, else `bad_effort`) |
| `models`, `efforts` | no | table of role to string, e.g. `models = {lead = "gemini-4-carbon", worker = "gemini-4-neon"}` | `--role-model <role>=<model>`, `--role-effort <role>=<effort>`, one per role (see below) |
| `local_tests` | no | `true` or `false` (default `false`); `true` needs `test_cmd` | `--local-tests` (see below) |

**Running `test_cmd` on the supervisor's machine.** By default the queue does not run an order's
`test_cmd` itself: the project's hosted CI (`ci_checks`) is the signal, and the local run is
credential stripping, not a sandbox (docs/design.md 3.10). `local_tests = true` in the order file,
or `cluster push --local-tests`, opts the order in: the push stores `queue/<order_id>/local_tests`
in the same write that records the order, so the queue runs the `test_cmd` from the first tick (the
same switch as `queue.set_local_tests`). Without `test_cmd` / `--test-cmd` the push is refused
`bad_args` (`--local-tests requires --test-cmd`). A push that leaves the flag out hashes as it
always did, so its replay is still a duplicate. `cluster status --order <id>` shows the switch as
`local_tests` (true or false) next to `local_test_run`.

An experiment spec file (`cluster exp push <spec>`) takes the same key at its top level: it opts
in every arm, is refused inside an `[arms.<name>]` table, and also needs `test_cmd`. A spec with
`test_cmd`, no `ci_checks` and no `local_tests = true` gets no CI signal.

**A model and an effort per role.** The roles are the bundle's: `lead`, `worker` (every task's
coding session; there is no separate coder or tester role), `reviewer` and `integrator`. A role
the table leaves out is not affected; the integrator does not follow the worker. Each value is
checked at push against the order's vendor, as a session's start would: an unknown role and a
model name the vendor cannot take are `bad_args`, an effort it does not take is `bad_effort`
(the detail names the flag and the role). A session's model, and its effort the same way, is the
first of:

1. the task's own, `cluster task new --model/--effort` (a worker only);
2. the order's per-role value, `models.<role>` / `--role-model`;
3. the order's `model` / `--model`;
4. the bundle's `roles.<role>.model`, as the vendor reads it (agy: a non-Gemini name is
   `gemini-4-carbon`).

An order with no `models` and no `efforts` runs exactly as before, and its push hashes as
before (the flags are part of `args_hash` only when given). The store keeps them in
`orders.role_models` and `orders.role_efforts` (schema version 3).

The contract has two kinds, `work` and `review`. A feature, a work order and an investigation are
all `work` to the cluster; the brief's first line says which, and an investigation's names its
deliverable: one report at `docs/investigations/<order_id>.md`, no other change. The contract has
no budget, so neither has the file. Pushing the same file again is a duplicate; a changed file
under the same `order_id` is refused (`order_id_reused`).

## Experiments

An experiment runs one brief as N competing orders, its arms. The spec file, the verbs and the
reasons are in [decisions/experiments.md](decisions/experiments.md); this is what the owner of a
client loop meets.

**Release.** `cluster exp push <spec>` leaves the arms `held` (`--release` starts them at once).
The loop starts all K held arms together when `live_count + K <= cap`. Until then the experiment
waits in its place, and nothing behind it is released. With more arms than `cap` the loop never
releases it and goes on to the orders behind: raise `cap` and restart the loop, or run
`cluster exp release <exp_id> --command-id <id>`, which does not look at the cap.

**Judging more than once.** `cluster exp judge <exp_id> --permutations <k>` (1 to 10, default 1)
runs `k` blind judge passes one after another, each showing the arms in a different order (an
order repeats only once all were used), and prints a consensus: the winner of more than half of
the passes, else `tie`, the agreement rate, and whether the winner or the ranking changed between
passes (`position_bias_detected`).

- `k` passes cost about `k` times one, and `--timeout` (default 900 seconds) applies to each pass.
- The consensus is printed, not stored: keep the output (`--json`). `cluster exp report` shows the
  latest completed judgement only, right after a panel its last pass; its `--json` lists them all.
- A pass that fails ends the run with `judge_failed`; the passes completed before it are kept.

**Comparing across experiments.** `cluster exp summary [--since <window>] [--project <p>]
[--json | --markdown]` prints one row per profile and harness (vendor, model, effort, harness
label, roles with subclusters): runs, wins, judge wins, and medians of dollars, working time,
calls or turns, first-pass rate, findings, bugs and judge score. `--since` takes `<n>h`, `<n>d`,
`<n>w` or a UTC date `YYYY-MM-DD`, and filters on when the experiment was created; without it,
every experiment counts.

- Wins count decided experiments only; judge wins use each experiment's latest completed judgement.
- Medians and dollar totals cover measured arms only. `(n/m arms measured)` after a total means
  that the other `m - n` arms have no dollar figure (an unpriced model, or no usage yet) and are
  not in the total.
