# The thin client

`cluster client` (design 4, build step 13) stands in for a future external client. It talks to the
cluster only through the public verbs (`cluster <verb> --json`) and to GitHub only through
`gh pr view`. It never opens `cluster.db` and never merges: the user clicks merge.

## What it does

| Job | How |
|---|---|
| Push orders | `cluster client push <order file>`: validates the file, then `cluster push`. Every push lands `held`. |
| Cap and FIFO | Each tick, per project, while `live_count < cap` it releases the oldest `held` order (`cluster release`). `ready_for_main` is not live (design 2.4), so the next order starts when a cluster reaches it. |
| Questions | Client-owned questions (from `question` events, or `escalated` to `client`, text read through `status --order`) are recorded, shown once, reminded after `remind_minutes`, and answered with `cluster client answer`. The answer is recorded first, then delivered with `cluster answer`; an undelivered one is retried by the loop. |
| PR ready | `ready_for_main` is shown once per head SHA. The loop polls the PR with `gh pr view <n> --repo <owner/name> --json state,url,reviews` every `poll_seconds` and sends `cluster feedback --kind merged`, `closed`, or `review --text` (changes-requested or commented reviews with a body, each relayed once). |
| Learnings | Each `learning` event is filed once through `learn_cmd` (default: appended to `$CLUSTER_HOME/client/learnings.md`). |
| Problems | `failed`, `stalled`, `command_failed`, `rejected`, `merged`, `cancelled` become notices. |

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
| `notify_cmd` | unset | argv template run per notice, besides printing it; placeholders `{line}`, `{kind}`, `{order_id}`, `{project}`; the line is also on stdin |
| `learn_cmd` | unset | argv template run per learning; placeholders `{text}`, `{project}`, `{order_id}`. Unset: append to `client/learnings.md`. `""`: file nothing, and `cluster inbox` lists recent learnings |
| `tick_seconds` | `2` | pause between ticks |
| `poll_seconds` | `60` | how often a ready PR is read with `gh` |
| `remind_minutes` | `30` | re-notify an unanswered question after this long |
| `judge` | `"user"` | who answers questions at the client; v0 has only the user (an answering model is v1, design 8) |
| `gh` | `"gh"` | the `gh` executable |
| `cluster_cmd` | unset | argv prefix for the verbs; unset: this Python's `-m cluster` |

Templates are split like a shell line and each placeholder is replaced inside its own argument; no
shell ever parses a learning's or a notice's text. For Jarvis OS:
`learn_cmd = "jarvis learn add {text} --project {project}"`.

```toml
cap = 3
notify_cmd = "notify-send cluster {line}"
learn_cmd = "jarvis learn add {text} --project {project}"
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
after a crash is a duplicate, not a second command.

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
