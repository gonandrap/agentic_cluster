# Releasing agentic_cluster

A release is a `vX.Y.Z` tag on a commit of `main` whose `ci` run passed, plus a GitHub release
whose notes say what it changes. An installed cluster moves to it with `cluster upgrade --to
vX.Y.Z`. `scripts/release.py` does the steps; this page says what they are and why.

## Versions

- [Semantic versioning](https://semver.org/). The version lives in `pyproject.toml`, in
  `cluster.__version__` (`src/cluster/__init__.py`, what `cluster --version` prints) and in
  `uv.lock`'s own entry for the package. The three are bumped together, and a test keeps the
  first two equal.
- The tag is `v` + that version, annotated, on the commit of `main` that carries it.
- Before 1.0.0, a minor release may change behaviour, the store schema or the contract, and a
  patch release only fixes. The changelog says which.
- Between releases `main` keeps the last released version. An install from `main` shows that
  version and its own commit (`agentic_cluster 0.2.0 (abc1234)`): the commit tells it apart
  from the release.

## The changelog

[CHANGELOG.md](../CHANGELOG.md), newest first. A pull request that changes what an operator
sees adds a line under `## [Unreleased]`. A release renames that section to
`## [X.Y.Z] - <date>`, so the notes are written and reviewed with the change, not at release
time. The GitHub release repeats the section and adds the list of pull requests merged since
the previous tag.

## Cutting a release

`main` takes changes only through a pull request, so a release takes two steps: a pull request
that bumps the version, then the tag on the merged commit. Run both from a clean checkout of
`main` with `gh` logged in as an account that can push to the repository.

```bash
git checkout main && git pull --ff-only

# 1. the release PR: version bump + dated CHANGELOG section, on release/vX.Y.Z
scripts/release.py prepare minor --dry-run     # shows the version, the section, the commands
scripts/release.py prepare minor               # or major, patch, or an explicit X.Y.Z

# review and merge the PR once `ci` is green; then wait for `ci` on main's new commit

# 2. the tag and the GitHub release, on the merged commit
git checkout main && git pull --ff-only
scripts/release.py cut --dry-run               # shows the tag, the commit, the CI run, the notes
scripts/release.py cut
```

`prepare` refuses a dirty tree, a checkout that is not `origin/main`, an empty
`## [Unreleased]`, a version not above the current one, and a tag that exists already. It
bumps the version in a throwaway worktree and relocks; if `uv lock` moves anything but the
package's own version line, it stops: relock on `main` in a pull request of its own first.

`cut` releases the version `pyproject.toml` names. It refuses a dirty tree or a checkout that is
not `origin/main`, a version with no dated CHANGELOG section (`prepare` writes it; 0.1.0 has
none, so `cut` before the first `prepare` does nothing), a `pyproject.toml` and
`cluster.__version__` that disagree, and a tag already on another commit. It runs no tests:
the evidence is the `ci` run on the push of that exact commit to `main`, which must have
concluded `success`. If it is still running, wait; if it failed or was cancelled (a later
merge cancels it), fix `main` or re-run that run. Then it tags, pushes the tag and publishes
the GitHub release. If it stops after the tag, run it again: a tag already on that commit is
reused and an existing release page is left alone.

### The first release

0.1.0 was the skeleton's version and was never tagged. The first release is **0.2.0**: the
`## [Unreleased]` section of CHANGELOG.md already describes it.

```bash
scripts/release.py prepare 0.2.0
# merge the PR (ci green), then on main:
scripts/release.py cut
```

## Upgrading to a release

Over a running cluster (stops and restarts its services, verifies, rolls back on failure;
README, "Upgrading"):

```bash
cluster upgrade --to vX.Y.Z --dry-run
cluster upgrade --to vX.Y.Z
cluster doctor                      # version X.Y.Z, commit = the tag's commit
```

A machine with no cluster running, or by hand:

```bash
uv tool install --force git+https://github.com/gonandrap/agentic_cluster@vX.Y.Z
cluster --version                   # cluster X.Y.Z (contract 1)
```

The UI header and `cluster doctor` show the version and the commit the code was installed from.
A release changes `cluster/__init__.py`, which is one of the guard sources of the `agy` and
Codex self-tests (`GUARD_SOURCES`): every release has a new guard hash, and `cluster upgrade`
runs the self-tests again for it. After a `uv tool install` by hand, an `agy` or Codex order
waits while the supervisor runs the self-test for the new hash ([vendors.md](vendors.md) 4.6,
5.5); `cluster doctor` shows its verdict.

Rolling back is the same command with the previous tag.

## What this takes from agentic_os, and what it leaves out

agentic_os ships with `scripts/shipit.sh` (its `shipit` skill). This process keeps:

- **Release only from reviewed, merged `main`**: refuse a dirty tree or a `HEAD` that is not
  `origin/main`.
- **No tests at release time**: the evidence is CI's verdict on the exact commit, read, not
  produced again.
- **The version as `X.Y.Z` bumps** (`major`, `minor`, `patch` or explicit), with a relock that
  may move nothing but the package's own version (agentic_os's lock guard).
- **An annotated tag pushed to origin, and a GitHub release for it**, its notes built from
  `git log --first-parent <previous tag>..<commit>` with a compare link.
- **`--dry-run`** that prints the plan and the notes; **re-runs resume** a cut that stopped
  after the tag.

It leaves out, and why:

- **Release branches carrying the bump, with `main` never bumped.** agentic_os tags a bump
  commit on `release/jarvis-X.Y.Z`. Here the bump goes to `main` through a pull request, so
  `main`, an install from it and CHANGELOG.md all say the latest release, and `main`'s
  protection (changes by pull request only) holds without exceptions.
- **The deploy steps**: production checkout, systemd or launchd restarts, Telegram, the
  `--stage` hand-off to the daemon, Morpheus release monitors, `--deploy`, `--cherry-pick`.
  This is a CLI installed with `uv tool install`; `cluster upgrade --to vX.Y.Z` already owns
  stopping, swapping, verifying and rolling back an installed cluster.
- **The full-suite loop's `last_green_sha`.** agentic_os runs only smoke on PRs and the full
  suite in a loop on `main`. Here `ci` runs the full suite on every push to `main`, so the
  release reads that run.
- **Release notes only from the git log.** A curated CHANGELOG.md is the primary record here,
  written in the pull requests themselves; the log list is appended for completeness.
