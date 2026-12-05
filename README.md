# agentic_cluster

`cluster`: a standalone Python CLI that runs Claude Code background sessions (a lead and its
workers) per order, each order in its own cluster with its own clone and integration branch, behind
a versioned contract. Workers integrate into the cluster branch through a merge queue; the user
merges the final PR to `main`.

**Status:** v0 in build.

**Spec:** [docs/design.md](docs/design.md) is the source of truth for the build.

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
  measures time.
- CI (`.github/workflows/ci.yml`) runs these jobs side by side: ruff and pyright; the parallel
  suite split over 4 runners (`TEST_SHARD=i/4`, a stable hash of each test id, handled in
  `tests/conftest.py`); and the serial group on its own runner. The required check `ci` passes
  when all of them do.
