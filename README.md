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
uv tool install --force git+https://github.com/gonandrap/agentic_cluster@vX.Y.Z   # a release
uv tool install --force git+https://github.com/gonandrap/agentic_cluster@main     # the head of main
cluster --version
```

Releases are `vX.Y.Z` tags with notes on GitHub and in [CHANGELOG.md](CHANGELOG.md); how one
is cut: [docs/release.md](docs/release.md).

`--force` replaces an installed copy. Needs `claude` and `gh` (logged in) on `PATH`. On machines
with multiple GitHub or Claude identities, export `GH_CONFIG_DIR`, `CLAUDE_CONFIG_DIR`, or
`GH_HOST` before printing service units (see "Running the supervisor" below; secrets such as
`GH_TOKEN` and `GITHUB_TOKEN` are never written into unit files). Over a running cluster, use
`cluster upgrade` ("Upgrading" below): the services keep the old code until they restart.

## Running an order

The commands of the first real run, in order:

```bash
# start: write the supervisor's user unit; enabling it is your own step
cluster supervisor unit > ~/.config/systemd/user/cluster-supervisor.service
systemctl --user enable --now cluster-supervisor   # or: cluster supervisor run (foreground)

# push: validate the order file, push it (it lands held) and let the client release it
# (an order file may name `vendor`, the CLI its sessions run on: only `claude`, the default,
# runs today; docs/vendors.md)
cluster client push examples/orders/feature.toml
cluster client run                     # releases held orders, shows questions and ready PRs

# watch
cluster status --order <order_id>      # one order: tasks, PRs, sessions
cluster report --order <order_id>      # review telemetry: per PR, per round (--json for data)
                                       # (--help defines wait, review time and repair)
                                       # usage by role, the client-side project lead's
                                       # (`client_lead`, docs/client.md "Lead cost") and
                                       # estimated list-price dollars (src/cluster/prices.toml)
cluster doctor                         # read-only: schema, indexes, version, loop tick ages,
                                       # GitHub reads of final PRs in the last hour (--json: gh_reads),
                                       # gh repo visibility for open orders (--json: gh_repos, gh_repo_errors)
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

## The cost report

```bash
cluster report --order <order_id> --json     # `cost`: one order's list-price figure
cluster report --orders --since 7d [--until <t>] [--project <p>] [--json]
```

Each order has `usd_total`, `coverage`, `known_gaps`, `usd_complete` and `estimated`
(docs/design.md 2.5 "Order cost" defines every field and gap).

- `usd_complete`: nothing is missing. Every session that worked on the order (cluster lead,
  workers, reviewers, integrator, their subagents) is counted and priced, and so are the project
  lead's turns that name this order. It says nothing about the project lead's turns that name no
  order (talking to you, checking status): those belong to no order, so they are reported once
  per project, never as a gap of each order. An order not yet ended is incomplete
  (`order_still_running`): its figure still grows.
- `estimated`: some of it is apportioned or list-priced. A project-lead turn naming several
  orders is split equally among them, so an order with a client-lead share is always
  `estimated`, complete or not.
- `report --orders` ends with, per project, the lead usage not tied to an order (all time: the
  client's buckets are not dated) and the identity: orders' totals + lead usage not tied to an
  order + other project-level leftovers = the reconciled project total, so moving usage off the
  orders loses nothing (`reconciliation.projects` in `--json`).

## Running the supervisor

Linux (`systemd --user`):

```bash
cluster supervisor run                 # the loop, in the foreground (one per CLUSTER_HOME)
cluster supervisor unit > ~/.config/systemd/user/cluster-supervisor.service
cluster client unit > ~/.config/systemd/user/cluster-client.service
cluster ui unit > ~/.config/systemd/user/cluster-ui.service          # optional (add --port N for a non-default port)
systemctl --user daemon-reload
systemctl --user enable --now cluster-supervisor cluster-client   # your own step
cluster supervisor stop-all [--order <id>]
```

macOS (`launchd` / LaunchAgents):

```bash
mkdir -p "${CLUSTER_HOME:-$HOME/.cluster}/logs" ~/Library/LaunchAgents
cluster supervisor unit > ~/Library/LaunchAgents/com.cluster.supervisor.plist
cluster client unit > ~/Library/LaunchAgents/com.cluster.client.plist
cluster ui unit --port 8791 > ~/Library/LaunchAgents/com.cluster.ui.plist   # optional
launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/com.cluster.supervisor.plist
launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/com.cluster.client.plist
launchctl bootout "gui/$(id -u)" ~/Library/LaunchAgents/com.cluster.supervisor.plist     # stop / unload
```

All three unit verbs accept `--format {systemd,launchd}` (defaulting to `launchd` on macOS and
`systemd` on Linux; `--launchd` is a backwards-compatible alias for `--format launchd` and cannot
be combined with `--format systemd`). Rendering is strictly read-only: it creates no directories or
files and never calls `systemctl` or `launchctl`. Each LaunchAgent plist carries a deterministic
`Label` (`com.cluster.<home-hash>.{supervisor,client,ui}`), `ProcessType=Interactive` (preventing
macOS `launchd` from throttling the services and their child processes — `pytest`, `git`, `gh`,
and vendor CLIs such as `agy`, `claude`, and `codex` — to background QoS),
`AbandonProcessGroup=true` (so detached session daemons and vendor holders such as `claude --bg`,
`agy-holder`, and `codex-holder` survive supervisor/client restarts and `launchctl
bootout`/`kickstart`, matching Linux `KillMode=mixed` + `systemd-run --scope`), `ExitTimeOut`
matching Linux `TimeoutStopSec` (180 / 90 / 15 s), the unit environment below, and log paths under
`$CLUSTER_HOME/logs/`, so a second cluster home on the same machine does not collide (give its
plist files distinct names and pass `--port N` to `cluster ui unit`).

**Unit environment.** Each unit (`systemd` or `launchd` plist) carries `CLUSTER_HOME`, `PATH`
(captured when the unit is printed), and — when set and non-empty in the calling shell — the
non-secret identity variables `GH_CONFIG_DIR`, `CLAUDE_CONFIG_DIR`, and `GH_HOST`. On machines with
multiple GitHub or Claude identities, carrying those paths/host keeps the supervisor's `gh`, `git`,
and `claude` calls on the same identity instead of silently falling back to the default profile.
Secrets such as `GH_TOKEN`, `GITHUB_TOKEN`, API keys, and any unlisted variable are never written:
a unit file is not a secret store.

**A stop is graceful.** On Linux, the units set `KillMode=mixed`: `systemctl --user stop` sends
SIGTERM to the main process only. On macOS, the LaunchAgent plists set `ExitTimeOut` and
`AbandonProcessGroup=true` so `launchctl bootout` sends SIGTERM, waits for a clean exit, and leaves
detached session daemons untouched. The supervisor finishes the stage in flight (its `git`, `gh`
and `claude` children run to their end), starts nothing new, gives the merge-queue threads in
flight 20 s and exits 0; the client loop finishes its step in flight and exits 0. A `git` or `gh`
killed anyway (an old unit file, an OOM kill) is "unknown, retry next tick": never `guard_unsafe`,
never a hold, and no `queue_error` while stopping. A client loop started with
`systemd-run --user --unit=cluster-client ...` is a transient unit: move it to the unit file once
(docs/client.md "Moving off the transient unit").

**Stopping the supervisor does not stop the sessions.** They run under the Claude daemon and
keep working with the loop down. `cluster pause` and `cluster cancel` are applied by the loop,
so with the loop down they only wait: use `cluster supervisor stop-all` to stop every live
session now (it exits non-zero if any could not be stopped). When the loop starts again it
resumes the stopped sessions of orders still running, so record a `cluster pause` first to keep
them stopped.

### Resource limits

To cap the aggregate memory, CPU, and task count of all workloads belonging to a cluster home,
create `$CLUSTER_HOME/resources.toml` with any subset of these optional keys:

```toml
memory_max = "16G"        # hard memory limit (bytes, K/M/G/T, KiB/MiB/GiB/TiB, or %)
memory_high = "12G"       # soft throttling threshold (must not exceed memory_max)
memory_swap_max = "0"     # swap cap (0 disables swap; no percentages)
cpu_quota = "400%"        # CPU bandwidth cap (positive number or percentage string)
tasks_max = 2048          # maximum threads/processes (integer >= 1)
```

- **Linux (enforced):** The supervisor applies `$CLUSTER_HOME/resources.toml` to a single
  rootless systemd user cgroup v2 slice (`cluster-<hash>.slice`) at startup and on ticks when
  the config changes. Every workload spawned for that home — `claude` sessions, `agy-holder`,
  `codex-holder`, and local `test_cmd` runs — runs in a transient scope inside that slice,
  keeping sessions alive across supervisor restarts. `cluster-supervisor.service` itself stays
  outside the workload slice so an OOM in the slice kills runaway tasks or tests instead of
  the supervisor.
- **macOS (unenforced):** Resource limits are parsed and reported, but enforce nothing on
  macOS. Both `cluster status` and `cluster doctor` report them as `"configured, unenforced"`
  (and `cluster doctor` emits a problem line noting that limits are not enforced). macOS has
  no native public equivalent to Linux cgroups v2 and no drop-in open-source solution to
  enforce aggregate per-home caps (`memory_max`, `memory_high`, `memory_swap_max`,
  `cpu_quota`, `tasks_max`) across native macOS process trees without a custom daemon:
  - **XNU coalitions (closest kernel concept):** Private entitlement-gated API, unavailable to
    userland tools or `launchd`.
  - **`launchd` `SoftResourceLimits`/`HardResourceLimits` and `setrlimit(2)`:** Per-process
    rather than aggregate across workloads (except `RLIMIT_NPROC`, which is per-UID and would
    cap the entire user session and supervisor); `RLIMIT_RSS` is advisory only; `RLIMIT_CPU`
    caps cumulative CPU seconds rather than CPU bandwidth percentage; no swap cap or
    `memory_high`.
  - **`taskpolicy -m <MiB>` (jetsam):** Hard memory kill on the direct process only, not
    inherited by child processes and not aggregated across a process tree; `taskpolicy -b`/`-c`
    and `launchd` `ProcessType=Background` only lower scheduling/QoS/I/O priority, not numeric
    caps.
  - **Open-source host-native tools (e.g. `cpulimit`):** Per-PID `SIGSTOP`/`SIGCONT` polling
    hacks with no memory, swap, or task-count caps, unsuitable for forking/interactive agent
    CLIs.
  - **Escape hatch (Linux VM):** If hard resource limits are needed on a Mac, run the cluster
    inside a Linux VM/container runtime (e.g. Lima, Colima, Docker/Podman, or Apple
    Containerization) for real Linux cgroup v2 or VM-level CPU and memory caps — at the cost
    of running workloads, CLIs, credentials, and `test_cmd` in Linux rather than natively on
    macOS.

## Upgrading

```bash
cluster upgrade --dry-run                  # read-only: the target commit, active units, who works now (no schema check: builds nothing)
cluster upgrade                            # to the head of main, at once
cluster upgrade --to <sha|branch|tag>      # e.g. --to v0.2.0; --wait-quiet 25: opt in to waiting for no session acting
cluster doctor                             # `process ... STALE`: a process still on the old code
```

`cluster upgrade` works on both Linux (`systemd --user`) and macOS (`launchd` / `launchctl` in
`gui/<uid>`), upgrading every cluster home on the machine that runs from the installed `cluster`
binary (including wrapper-owned services; LaunchAgent plists and systemd unit files are never
modified). Run it from a shell (never from a session): it records
`cluster doctor` and every order's state (on macOS, `cluster doctor` skips the Linux `/proc`
cgroup scan when `/proc` does not exist); refuses (`sessions_in_unit`, also in `--dry-run`)
when a `claude` process, the Claude Code daemon or a session, runs inside a systemd unit it would
stop, since the stop would kill it (`--allow-kill-sessions` stops anyway; `cluster doctor`
lists them too); builds the commit first, with everything running, into a uv tool directory of
its own (`$CLUSTER_HOME/versions/<commit>`; a short `--to` becomes the full commit there);
refuses a commit that raises the store's schema version unless `--wait-quiet` or
`--allow-schema-change`; records the sessions working at that moment (`working_at_stop`);
stops each home's client loop then supervisor — on Linux by SIGTERM to each main process
(`systemctl --user kill --kill-whom=main`, systemd 252 or later), and on macOS via `launchctl
bootout gui/<uid>/<label>` (so `KeepAlive=true` does not respawn during the swap) — and waits for
each to exit, then gracefully stops live vendor holders (`agy-holder`, `codex-holder`); makes the
new build live by pointing `~/.local/bin/cluster` (the symlink uv made) at it with one rename, so
a hook or verb starting then runs the old tree or the new one, each whole (when `cluster` is
not a symlink: `uv tool install --force git+<repo>@<commit>` in place, with
`$CLUSTER_HOME/upgrade.swap` present, which session hooks wait out, at most 15 s); checks
`cluster doctor` reports that commit; starts each home's supervisor then client loop (`systemctl
--user start` on Linux, `launchctl bootstrap gui/<uid> <plist>` and `launchctl kickstart` on
macOS) and restarts a service-managed UI (`systemctl --user restart` / `launchctl kickstart -k`);
then checks the supervisor ticked, the services are active,
doctor's schema and indexes, no service or holder on the old commit, and that no order became
`failed`, paused, held, or stalled, and removes every staged version but the live one and the
previous one. A
failure from the switch on goes back to the previous commit (one rename back to the previous
tree: no network) and starts the units again; the report says both. Before the
new code starts, a copy of the store is written with SQLite's backup API
(`$CLUSTER_HOME/store-before-upgrade-<from>.db`, `backup` in the report). When the new code moved
the store to a newer schema (it migrates on its first open; such a commit, or one whose
schema cannot be read on either side, runs only with `--wait-quiet` or `--allow-schema-change`)
and the verify then fails, the rollback switches back to the previous code and restores the
copy; what the new code wrote meanwhile is lost, and the report says so. Without a copy, the
rollback is refused (`ROLLBACK REFUSED`, with the commands that go back by hand). A failed
upgrade removes its staged build.
The report gives the outage (`outage_s`, `outage: N s`): from the first unit's SIGTERM to the
supervisor's first tick on the new code. A session hook allows a tool call only on an explicit
allow: a hook that ends without deciding (a module cut short, a crash, a missing binary) refuses
it, with a message to retry. A session composed by this code whose hook is answered by an older
install (a rollback, `--to` an older commit) keeps working on that install's own exit codes,
with a stderr line on each call and a `cluster doctor` problem line counting them.

It does not wait for a quiet moment: sessions are processes of the Claude Code daemon, not of the
units, and work on through the outage (what each moment does to a session: docs/design.md 3.2
"Upgrading while sessions work"). `--wait-quiet MIN` opts in to the old behaviour: wait up to MIN
minutes for no session `working` or `spawning` (a lead inside `cluster wait` is quiet), and after
the stop re-check (else start both again and keep waiting). Only units
active before are stopped and started. A `cluster ui` run by hand is not restarted: the report and
`cluster doctor` name it while it runs the old code. Exit 0 when done (or nothing to do), 1 with
`upgrade_failed` and the failed step.

Safe to interrupt. Once it has sent a unit SIGTERM it owns bringing it back: a unit slower than
the stop timeout is stopped with `systemctl --user stop` and waited for, and its start waits for
the old process to exit (`systemctl start` on a unit still stopping does nothing, and an exit 0
is not restarted by `Restart=on-failure`). Ctrl-C, SIGTERM, a closed terminal or an unexpected
error while the units are down runs the same recovery: the previous commit reinstalled when the
new install was cut short or not yet verified, then both units started. A unit it could not
bring back is listed under `down` and printed as `UNIT DOWN: <unit>` with the command to start it.
One upgrade runs per cluster home: a second one exits with `upgrade_running` and the first one's
pid (`$CLUSTER_HOME/upgrade.lock`; a lock left by a dead upgrade is taken over). With the target
installed already, it restarts only the services `cluster doctor` reports on an older commit.

By hand, the same: `systemctl --user kill --kill-whom=main
--signal=SIGTERM cluster-client cluster-supervisor`, wait until neither `is-active`, `uv tool
install --force git+https://github.com/gonandrap/agentic_cluster@<sha>`, `systemctl --user start
cluster-supervisor cluster-client`, `systemctl --user restart cluster-ui` (or restart a hand-run
`cluster ui`), `cluster doctor`.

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
  suite split over 5 runners (`TEST_SHARD=i/5`, a stable hash of each test id, handled in
  `tests/conftest.py`); and the serial group on its own runner. The required check `ci` passes
  when all of them do.
