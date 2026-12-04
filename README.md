# agentic_cluster

`cluster`: a standalone Python CLI that runs Claude Code background sessions (a lead and its
workers) per order, each order in its own cluster with its own clone and integration branch, behind
a versioned contract. Workers integrate into the cluster branch through a merge queue; the user
merges the final PR to `main`.

**Status:** v0 in build.

**Spec:** [docs/design.md](docs/design.md) is the source of truth for the build.
