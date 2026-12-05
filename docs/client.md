# The thin client

`cluster client` (design 4, build step 13) stands in for a future external client. It talks to the
cluster only through the public verbs (`cluster <verb> --json`) and to GitHub only through
`gh pr view`. It never opens `cluster.db` and never merges: the user clicks merge.

## What it does

| Job | How |
|---|---|
| Push orders | `cluster client push <order file>`: validates the file, then `cluster push`. Every push lands `held`. |
| Cap and FIFO | Each tick, per project, while `live_count < cap` it releases the oldest `held` order (`cluster release`). `ready_for_main` is not live (design 2.4), but while `max_ready` or more of a project's PRs to the default branch await the user's merge, releases in that project wait, and `client inbox` says why. |
| Questions | Client-owned questions (from `question` events, or `escalated` to `client`, text read through `status --order`) are recorded, shown once, reminded after `remind_minutes`, and answered with `cluster client answer`. A question whose text cannot be read now is not recorded: its event is handled again next tick. The answer is recorded first, then delivered with `cluster answer`; a delivery that fails for now is retried with backoff, one the cluster refuses (exit 1 or 2) is final and shows in the inbox as `failed` with the reason. A question you already answered (an interim `wait`) takes another `cluster client answer`: on a `ci_not_reported` question it replaces your answer and the queue applies it (`skip-check` under the usual rules); otherwise the cluster mails it to the asker as a follow-up and the question stays answered. |
| PR ready | `ready_for_main` is shown once per head SHA. The loop polls the PR with `gh pr view <n> --repo <owner/name> --json state,url,reviews,comments` every `poll_seconds` (backing off while `gh` fails) and sends `cluster feedback --kind merged`, `closed`, or `review --text`. Only these send the cluster back to work, each once: a CHANGES_REQUESTED review, or a COMMENTED review or a PR comment by `review_login` (default: the repo's owner) starting with `review_marker` (default `/cluster`; the marker is stripped). Bots (`[bot]` logins), approvals and other comments are ignored. While the round that feedback started runs (`running`, `paused`, `finishing`), the PR is still polled and new review feedback is relayed the same way: the cluster mails it to the lead without changing the order's state. Merged and closed are relayed only from `ready`. |
| Learnings | Each `learning` event is filed once through `learn_cmd` (default: appended to `$CLUSTER_HOME/client/learnings.md`). A learning that fails is retried with backoff and listed under `failing_learnings`; it never blocks the others. |
| Problems | `failed`, `stalled`, `command_failed`, `rejected`, `merged`, `cancelled` become notices. |
| Contract | Every reply and every event must carry `contract: 1`. Another contract, or `schema_too_new`, stops `client run` with a `[halted]` notice and `halted` in `client inbox`; nothing of that reply is taken in. |

The contract has no budget or usage-limit event (design 1: usage is reported only), so there is
nothing of that kind to surface yet.

## Commands

```bash
cluster client run                        # the loop; Ctrl-C or SIGTERM ends it after the tick
cluster client run --once                 # one tick (for cron or a test)
cluster client push examples/orders/feature.toml
cluster client push --check my-order.toml # validate only
cluster client inbox                      # questions, ready PRs oldest first, failures, stalls
cluster client answer q-1a2b3c4d "Use SQLite"
cluster client answer q-1a2b3c4d -- "-h is fine"   # an answer starting with a dash
cluster client answer q-1a2b3c4d --text-file answer.md   # or `--text-file -` for stdin
cluster inbox                             # the cluster's own view (design 2.1), read from the store
```

Only one `client run` at a time (`flock` on `$CLUSTER_HOME/client.lock`); a second one exits with
`client_running`. Every command prints one JSON object (`--json`: on one line); `run` also prints
its notices, one line each, before that object.

## Configuration: `$CLUSTER_HOME/client.toml`

Every key is optional; an unknown key or a bad value is refused (`bad_args`).

| Key | Default | Meaning |
|---|---|---|
| `cap` | `3` | live clusters per project before pushed orders wait `held` |
| `max_ready` | `3` | PRs to the default branch awaiting your merge, per project, at which further releases wait (and `client inbox` warns); `0` disables |
| `notify_cmd` | unset | argv template run per notice, besides printing it; placeholders `{line}`, `{kind}`, `{order_id}`, `{project}`; the line is also on stdin |
| `learn_cmd` | unset | argv template run per learning; placeholders `{text}`, `{project}`, `{order_id}`. Unset: append to `client/learnings.md`. `""`: file nothing, and `cluster inbox` lists recent learnings |
| `tick_seconds` | `2` | pause between ticks |
| `poll_seconds` | `60` | how often a ready PR is read with `gh` |
| `remind_minutes` | `30` | re-notify an unanswered question after this long |
| `judge` | `"user"` | who answers questions at the client; v0 has only the user (an answering model is v1, design 8) |
| `gh` | `"gh"` | the `gh` executable |
| `cluster_cmd` | unset | argv prefix for the verbs; unset: this Python's `-m cluster` |
| `review_marker` | `"/cluster"` | the prefix that makes a comment review feedback |
| `review_login` | the repo owner | whose marked comments count |
| `backoff_max_seconds` | `300` | ceiling of the jittered exponential backoff (5 s, 10 s, ... times 0.5 to 1) on failing notices, learnings, answer deliveries and `gh` reads |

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
notices (with the channels each was delivered on) and the learnings still to file. It is rewritten
under `flock` on `state.lock` by temp file and rename. An event's reactions and the cursor past it
are written together, so after a crash an event is handled again only if nothing of it was saved;
every reaction is keyed (question id, order and head SHA, event id), so handling it twice queues
nothing twice. A notice is printed once and its command retried until it succeeds; a learning
stays queued until `learn_cmd` exits 0. Command ids are derived (`client-release-<order>`,
`client-answer-<qid>-<hash of the text>`, `client-feedback-<order>-<kind>-<attempt>`), so a retry
after a crash is a duplicate, not a second command. Every verb is called with its options as
`--name=value`, then `--json`, then `--` and the positionals, so no answer or comment text is ever
read as an option.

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

The contract has two kinds, `work` and `review`. A feature, a work order and an investigation are
all `work` to the cluster; the brief's first line says which, and an investigation's names its
deliverable: one report at `docs/investigations/<order_id>.md`, no other change. The contract has
no budget, so neither has the file. Pushing the same file again is a duplicate; a changed file
under the same `order_id` is refused (`order_id_reused`).
