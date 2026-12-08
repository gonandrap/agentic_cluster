# agentic_cluster

`cluster`: a standalone Python CLI that runs Claude Code background sessions (a lead and its
workers) per order, each order in its own cluster with its own clone and integration branch, behind
a versioned contract. Workers integrate into the cluster branch through a merge queue; the user
merges the final PR to `main`.

**Status:** v0 in build.

**Spec:** [docs/design.md](docs/design.md) is the source of truth for the build.

A first real run of the cluster has been made on its own repository (agentic_cluster).

## Install

```bash
uv tool install --force git+https://github.com/gonandrap/agentic_cluster@main
```

`--force` replaces an installed copy. Needs `claude` and `gh` (logged in) on `PATH`.

## Running an order

The commands of the first real run, in order:

```bash
# start: write the supervisor's user unit; enabling it is your own step
cluster supervisor unit > ~/.config/systemd/user/cluster-supervisor.service
systemctl --user enable --now cluster-supervisor   # or: cluster supervisor run (foreground)

# push: validate the order file, push it (it lands held) and let the client release it
cluster client push examples/orders/feature.toml
cluster client run                     # releases held orders, shows questions and ready PRs

# watch
cluster status --order <order_id>      # one order: tasks, PRs, sessions
cluster report --order <order_id>      # review telemetry: per PR, per round (--json for data)
                                       # (--help defines wait, review time and repair)
                                       # usage by role, the client-side project lead's
                                       # (`client_lead`, docs/client.md "Lead cost") and
                                       # estimated list-price dollars (src/cluster/prices.toml)
cluster doctor                         # read-only: schema, indexes, version, loop tick ages
cluster client inbox                   # questions for you, ready PRs, failures
cluster ui                             # the local status page
cluster client answer <qid> 'wait'     # e.g. a `ci_not_reported` question: wait or skip-check
cluster client answer <qid> 'skip-check'   # later: replaces `wait`; the queue applies it (skip rules hold)
cluster client answer <qid> --text-file a.md   # any other question answered again: mailed to the asker

# talking to the lead: which verb when
#   final PR ready (ready_for_main): feedback --kind review sends the order back to work
#   round in progress (running, paused): send, or feedback --kind review; both mail the lead
#   and keep the state (feedback also lands in the event log as client_feedback)
cluster feedback <order_id> --kind review --text-file review.md --command-id review-1
cluster send <order_id> 'also cover the empty cart' --command-id note-1

# pause, resume, cancel
cluster pause <order_id> --command-id pause-1
cluster resume <order_id> --command-id resume-1   # wakes the lead and idle workers, re-drives idle reviewers
cluster cancel <order_id> --command-id cancel-1

# stop every live session now (the loop need not be running)
cluster supervisor stop-all [--order <order_id>]
```

The order's repository must run its required checks on pull requests into `cluster/**`
branches, with no path filter that skips some PRs: a required check that never starts on a PR is
reported (`ci_not_reported`, after 5 minutes) and asked about, not merged past.

## Running the supervisor

```
cluster supervisor run                 # the loop, in the foreground (one per CLUSTER_HOME)
cluster supervisor unit > ~/.config/systemd/user/cluster-supervisor.service
systemctl --user enable --now cluster-supervisor   # your own step: the cluster never runs it
cluster supervisor stop-all [--order <id>]
```

**Stopping the supervisor does not stop the sessions.** They run under the Claude daemon and
keep working with the loop down. `cluster pause` and `cluster cancel` are applied by the loop,
so with the loop down they only wait: use `cluster supervisor stop-all` to stop every live
session now (it exits non-zero if any could not be stopped). When the loop starts again it
resumes the stopped sessions of orders still running, so record a `cluster pause` first to keep
them stopped.

## Running tests

**Locally, run only the test files your change touches; CI runs everything.**

```bash
uv sync
uv run pytest tests/test_queue.py            # the affected files: parallel by default
uv run pytest tests/test_queue.py -n 0       # serial, for debugging (pdb, prints, -x)
```

- Parallel is the default (`pytest-xdist`, `-n auto --dist worksteal` in `pyproject.toml`).
  Every test has its own `$CLUSTER_HOME`, git remotes and ports, so tests share nothing.
- Tests marked `serial` assert wall-clock bounds or race real writers, so busy neighbours would
  make them flaky: a parallel run skips them, and they run in a second, serial invocation:
  `uv run pytest -n 0 -m serial`. They are `tests/test_busy.py` (SQLite lock holders and
  deadline bounds), the hook's cold-start latency budget (`tests/test_hook.py`), the trust
  test racing two config writers (`tests/test_trust.py`) and two concurrent waits against one
  writer (`tests/test_wait.py`). Mark a new test `serial` only when it
  measures time or races writers for a lock on purpose (deliberate lock contention).
- CI (`.github/workflows/ci.yml`) runs these jobs side by side: ruff and pyright; the parallel
  suite split over 4 runners (`TEST_SHARD=i/4`, a stable hash of each test id, handled in
  `tests/conftest.py`); and the serial group on its own runner. The required check `ci` passes
  when all of them do.
