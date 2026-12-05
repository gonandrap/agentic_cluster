# agentic_cluster

`cluster`: a standalone Python CLI that runs Claude Code background sessions (a lead and its
workers) per order, each order in its own cluster with its own clone and integration branch, behind
a versioned contract. Workers integrate into the cluster branch through a merge queue; the user
merges the final PR to `main`.

**Status:** v0 in build.

**Spec:** [docs/design.md](docs/design.md) is the source of truth for the build.

A first real run of the cluster on its own repository has been made.

## Running the supervisor

```
cluster supervisor run                 # the loop, in the foreground (one per CLUSTER_HOME)
cluster supervisor unit > ~/.config/systemd/user/cluster-supervisor.service
systemctl --user enable --now cluster-supervisor
cluster supervisor stop-all [--order <id>]
```

**Stopping the supervisor does not stop the sessions.** They run under the Claude daemon and
keep working with the loop down. `cluster pause` and `cluster cancel` are applied by the loop,
so with the loop down they only wait: use `cluster supervisor stop-all` to stop every live
session now (it exits non-zero if any could not be stopped). When the loop starts again it
resumes the stopped sessions of orders still running, so record a `cluster pause` first to keep
them stopped.
