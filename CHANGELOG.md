# Changelog

What each release of `agentic_cluster` changes for the person who runs a cluster. Versions
follow [semantic versioning](https://semver.org/) and are tagged `vX.Y.Z`; before 1.0.0 a minor
release may change behaviour, the store schema or the contract. How a release is cut:
[docs/release.md](docs/release.md).

A pull request that changes what an operator sees (a verb, a flag, a default, a refusal, the
UI, the store schema, an upgrade step) adds a line under `## [Unreleased]`. Cutting a release
renames that section; nothing else is written at release time.

## [Unreleased]

## [0.2.0] - 2026-12-19

The first tagged release: everything built since the v0 design.

### Added

- `cluster`: one order per cluster of Claude Code background sessions (a lead and its
  workers), each in its own clone and integration branch, behind contract 1
  ([docs/design.md](docs/design.md)).
- Store, client verbs and the thin client: orders, questions and escalation, PR notices,
  learnings, pause, resume, cancel, feedback.
- The cluster hook: fail-closed PreToolUse guards, delivery and activity.
- Sessions: spawn, resume, stop, roster, transcript usage; a model and an effort per role.
- Supervisor loop: reconcile, stalls, re-drives, usage-limit pauses, graceful stop.
- Merge queue with exact-SHA CI and a fresh reviewer per PR, default-branch sync and the
  final PR; dependency graph and file-overlap edges across orders.
- `cluster report` and order cost (sessions, subagents, review and cache telemetry).
- `cluster doctor`: schema, indexes, installed version and commit, loop ticks, stale
  processes, vendors.
- `cluster upgrade`: one command upgrades every cluster home on the machine (systemd and
  launchd), with a staged build, vendor self-tests, verification and rollback.
- Vendors: Claude (default), `agy` and Codex behind one vendor interface
  ([docs/vendors.md](docs/vendors.md)).
- Per-node subclusters and the validation contract; N-arm A/B experiments (phase 1).
- `cluster ui`: the read-only status page, with cross-order dependencies, vendor-agnostic
  session metrics and experiments. The header shows the version and commit the UI runs
  (`agentic_cluster 0.2.0 (abc1234)`), also in `/api/status` as `build`.
- macOS: launchd services for the supervisor, client loop and UI.
- A release process: `vX.Y.Z` tags, this changelog, GitHub releases and
  `scripts/release.py` ([docs/release.md](docs/release.md)).

### Fixed

- `cluster upgrade --to <tag>` installs the commit an annotated tag points at, not the tag
  object (which no install records as its commit).

## [0.1.0]

The package skeleton's version. Never tagged or released.
