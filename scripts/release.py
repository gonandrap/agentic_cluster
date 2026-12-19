#!/usr/bin/env python3
"""Cut an agentic_cluster release: docs/release.md is the procedure, this is its two steps.

    scripts/release.py prepare [X.Y.Z|major|minor|patch] [--dry-run]
    scripts/release.py cut [--dry-run]

`prepare` opens the release pull request. From a clean checkout at `origin/main` it bumps the
version in `pyproject.toml`, `src/cluster/__init__.py` and `uv.lock` (the relock may move only
the package's own version line), turns `## [Unreleased]` in CHANGELOG.md into
`## [X.Y.Z] - <date>` under a fresh empty `## [Unreleased]`, commits that on
`release/vX.Y.Z`, pushes the branch and opens a PR against `main`. `main` takes changes only
by pull request, so the bump is reviewed and merged like any other change.

`cut` releases the merged result. From a clean checkout at `origin/main` whose version
(`pyproject.toml`, equal to `cluster.__version__`) has a CHANGELOG section and no release
yet, and whose `ci` run on that exact commit (the push to `main`) concluded `success`, it
tags `vX.Y.Z` (annotated) on that commit, pushes the tag and publishes the GitHub release:
the CHANGELOG section, the first-parent log since the previous tag (one line per landed PR)
and a compare link. A re-run after a failure resumes: a tag already on that commit is
reused, a release page that exists is left alone.

Neither step runs the tests: CI already did, on the exact commit. `--dry-run` prints every
command and the release notes and changes nothing. `gh` runs as the caller's own login
(`GH_CONFIG_DIR` as set in the environment).
"""

from __future__ import annotations

import argparse
import datetime
import difflib
import json
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REPO = "gonandrap/agentic_cluster"
DIST = "agentic-cluster"
WORKFLOW = "ci.yml"
INIT = Path("src/cluster/__init__.py")
CHANGELOG = Path("CHANGELOG.md")
UNRELEASED = "## [Unreleased]"

_VERSION = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
_PYPROJECT_VERSION = re.compile(r'^version = "([^"]+)"$', re.M)
_INIT_VERSION = re.compile(r'^__version__ = "([^"]+)"$', re.M)
_SECTION = re.compile(r"^## \[([^\]]+)\]", re.M)


class Refused(Exception):
    """A precondition failed; nothing was changed"""


# -- pure helpers (tests/test_release_script.py)

def parse(version: str) -> tuple[int, int, int]:
    m = _VERSION.match(version)
    if not m:
        raise Refused(f"{version!r} is not X.Y.Z (tags are vX.Y.Z; give the version without v)")
    return int(m[1]), int(m[2]), int(m[3])


def next_version(current: str, spec: str) -> str:
    """`spec` is `major`, `minor`, `patch` or an explicit X.Y.Z above `current`"""
    ma, mi, pa = parse(current)
    bumped = {"major": f"{ma + 1}.0.0", "minor": f"{ma}.{mi + 1}.0",
              "patch": f"{ma}.{mi}.{pa + 1}"}.get(spec)
    if bumped is not None:
        return bumped
    if parse(spec) <= (ma, mi, pa):
        raise Refused(f"{spec} is not above the current version {current}")
    return spec


def one_sub(pattern: re.Pattern[str], text: str, version: str, what: str) -> str:
    """`text` with the one version `pattern` matches set to `version`"""
    if len(pattern.findall(text)) != 1:
        raise Refused(f"{what}: expected exactly one version line")
    return pattern.sub(lambda m: m[0].replace(f'"{m[1]}"', f'"{version}"'), text)


def pyproject_version(text: str) -> str:
    m = _PYPROJECT_VERSION.search(text)
    if not m:
        raise Refused("pyproject.toml: no version line")
    return m[1]


def init_version(text: str) -> str:
    m = _INIT_VERSION.search(text)
    if not m:
        raise Refused(f"{INIT}: no __version__ line")
    return m[1]


def lock_bumped(lock: str, version: str) -> str:
    """`uv.lock` with only the root package's own version moved to `version`"""
    pattern = re.compile(rf'(^name = "{DIST}"\nversion = ")[^"]+(")', re.M)
    if len(pattern.findall(lock)) != 1:
        raise Refused(f"uv.lock: expected one {DIST} entry")
    return pattern.sub(rf"\g<1>{version}\g<2>", lock)


def section(changelog: str, name: str) -> str | None:
    """The body of `## [name]` (without its heading), stripped; None when there is none"""
    heads = list(_SECTION.finditer(changelog))
    for i, m in enumerate(heads):
        if m[1] == name:
            end = heads[i + 1].start() if i + 1 < len(heads) else len(changelog)
            body = changelog[m.end():end]
            return body.split("\n", 1)[1].strip() if "\n" in body else ""
    return None


def roll_changelog(changelog: str, version: str, date: str) -> str:
    """`## [Unreleased]` becomes `## [version] - date` under a fresh empty `## [Unreleased]`"""
    body = section(changelog, "Unreleased")
    if body is None:
        raise Refused(f"{CHANGELOG}: no `{UNRELEASED}` section")
    if not body:
        raise Refused(f"{CHANGELOG}: `{UNRELEASED}` is empty: write what this release "
                      "changes there first (a PR), then prepare")
    if section(changelog, version) is not None:
        raise Refused(f"{CHANGELOG}: already has a section for {version}")
    # the heading line itself, never a mention of it in prose
    return re.sub(r"^## \[Unreleased\]$", f"{UNRELEASED}\n\n## [{version}] - {date}",
                  changelog, count=1, flags=re.M)


def release_notes(changelog_body: str, log: str, prev_tag: str | None, tag: str) -> str:
    """The GitHub release body: the CHANGELOG section, then what `main` gained since the
    previous tag (`git log --first-parent`, one line per landed PR) and a compare link"""
    out = [changelog_body.strip(), ""]
    if prev_tag:
        out += ["## Merged since " + prev_tag, "", log.strip() or "- (nothing)", "",
                f"**Full changelog**: https://github.com/{REPO}/compare/{prev_tag}...{tag}"]
    return "\n".join(out).rstrip() + "\n"


def ci_verdict(runs: list[dict[str, str]], sha: str) -> str | None:
    """None when the newest `ci` push run on `sha` passed, else why it cannot ship"""
    if not runs:
        return (f"no `ci` run on the push of {sha[:9]} to main: wait for it, or start one "
                f"with `gh workflow run {WORKFLOW} --ref main`")
    run = runs[0]
    if run.get("status") != "completed":
        return f"`ci` on {sha[:9]} is still {run.get('status')}: wait for it ({run.get('url')})"
    if run.get("conclusion") != "success":
        return (f"`ci` on {sha[:9]} concluded {run.get('conclusion')}: main is not green "
                f"({run.get('url')})")
    return None


# -- git, gh, uv

class Ops:
    def __init__(self, dry_run: bool) -> None:
        self.dry_run = dry_run

    def read(self, *argv: str, cwd: Path = ROOT, check: bool = True) -> str:
        p = subprocess.run(argv, cwd=cwd, capture_output=True, text=True)
        if check and p.returncode != 0:
            raise Refused(f"`{' '.join(argv)}` exited {p.returncode}: {p.stderr.strip()[:500]}")
        return p.stdout

    def write(self, *argv: str, cwd: Path = ROOT) -> None:
        print(("  [dry-run] " if self.dry_run else "  $ ") + " ".join(argv))
        if not self.dry_run:
            if subprocess.run(argv, cwd=cwd).returncode != 0:
                raise Refused(f"`{' '.join(argv)}` failed")


def say(text: str) -> None:
    print(f"▶ {text}", flush=True)


def at_origin_main(ops: Ops) -> str:
    """The sha of HEAD, refusing a dirty tree or a HEAD that is not origin/main"""
    ops.read("git", "fetch", "--quiet", "--tags", "origin")
    if ops.read("git", "status", "--porcelain").strip():
        raise Refused("the working tree is not clean")
    head = ops.read("git", "rev-parse", "HEAD").strip()
    main = ops.read("git", "rev-parse", "origin/main").strip()
    if head != main:
        raise Refused(f"HEAD {head[:9]} is not origin/main {main[:9]}: "
                      "`git checkout main && git pull --ff-only` first")
    return head


def remote_tag_commit(ops: Ops, tag: str) -> str | None:
    """The commit `tag` names on origin (an annotated tag peeled), None when it has no such tag"""
    out = ops.read("git", "ls-remote", "origin", f"refs/tags/{tag}", f"refs/tags/{tag}^{{}}")
    found: dict[str, str] = {}
    for line in out.splitlines():
        sha, _, ref = line.partition("\t")
        found[ref] = sha
    return found.get(f"refs/tags/{tag}^{{}}") or found.get(f"refs/tags/{tag}")


def previous_tag(ops: Ops, version: str) -> str | None:
    tags = [t for t in ops.read("git", "tag", "-l", "v*").split() if _VERSION.match(t[1:])]
    below = sorted((parse(t[1:]), t) for t in tags if parse(t[1:]) < parse(version))
    return below[-1][1] if below else None


def prepare(ops: Ops, spec: str) -> int:
    at_origin_main(ops)
    pyproject = (ROOT / "pyproject.toml").read_text()
    current = pyproject_version(pyproject)
    version = next_version(current, spec)
    tag, branch = f"v{version}", f"release/v{version}"
    if remote_tag_commit(ops, tag):
        raise Refused(f"{tag} is already on origin")
    date = datetime.date.today().isoformat()
    changelog = roll_changelog((ROOT / CHANGELOG).read_text(), version, date)
    say(f"preparing {tag} ({current} -> {version}) on {branch}")
    body = section(changelog, version) or ""
    print("\n".join("    " + line for line in body.splitlines()))
    if shutil.which("uv") is None:
        raise Refused("uv is not on PATH (the relock needs it)")

    wt = Path(tempfile.mkdtemp(prefix="cluster-release-"))
    wt.rmdir()
    ops.write("git", "worktree", "add", "--quiet", "-b", branch, str(wt), "origin/main")
    try:
        expected = ""
        if not ops.dry_run:
            (wt / "pyproject.toml").write_text(
                one_sub(_PYPROJECT_VERSION, pyproject, version, "pyproject.toml"))
            init = (wt / INIT).read_text()
            (wt / INIT).write_text(one_sub(_INIT_VERSION, init, version, str(INIT)))
            (wt / CHANGELOG).write_text(changelog)
            expected = lock_bumped((wt / "uv.lock").read_text(), version)
        ops.write("uv", "lock", "--quiet", cwd=wt)
        if not ops.dry_run:
            got = (wt / "uv.lock").read_text()
            if got != expected:
                stray = "".join(difflib.unified_diff(
                    expected.splitlines(True), got.splitlines(True), "expected", "relocked"))
                raise Refused("`uv lock` moved more than the version: relock on main in its "
                              f"own PR first\n{stray}")
        ops.write("git", "add", "pyproject.toml", str(INIT), "uv.lock", str(CHANGELOG), cwd=wt)
        ops.write("git", "commit", "--quiet", "-m", f"Release {tag}", cwd=wt)
        ops.write("git", "push", "--quiet", "-u", "origin", f"{branch}:{branch}", cwd=wt)
        ops.write("gh", "pr", "create", "--repo", REPO, "--base", "main", "--head", branch,
                  "--title", f"Release {tag}", "--body",
                  f"Bumps the version to {version} and dates its CHANGELOG section.\n\n"
                  f"{body}\n\nAfter merge: `scripts/release.py cut` (docs/release.md).",
                  cwd=wt)
    finally:
        if not ops.dry_run and wt.exists():
            subprocess.run(["git", "worktree", "remove", "--force", str(wt)], cwd=ROOT)
    say("merge the PR once `ci` is green, then: git checkout main && git pull --ff-only "
        "&& scripts/release.py cut")
    return 0


def cut(ops: Ops) -> int:
    head = at_origin_main(ops)
    version = pyproject_version((ROOT / "pyproject.toml").read_text())
    parse(version)
    in_code = init_version((ROOT / INIT).read_text())
    if in_code != version:
        raise Refused(f"pyproject.toml says {version}, {INIT} says {in_code}")
    tag = f"v{version}"
    changelog = (ROOT / CHANGELOG).read_text()
    body = section(changelog, version)
    if not body or not re.search(rf"^## \[{re.escape(version)}\] - \d{{4}}-\d{{2}}-\d{{2}}$",
                                 changelog, re.M):
        raise Refused(f"{CHANGELOG} has no dated `## [{version}] - <date>` section: run "
                      "`scripts/release.py prepare` and merge its PR first")
    on_origin = remote_tag_commit(ops, tag)
    if on_origin and on_origin != head:
        raise Refused(f"{tag} is already on origin at {on_origin[:9]}, not {head[:9]}")

    runs = json.loads(ops.read(
        "gh", "run", "list", "--repo", REPO, "--workflow", WORKFLOW, "--branch", "main",
        "--event", "push", "--commit", head, "--limit", "1",
        "--json", "status,conclusion,url"))
    why = ci_verdict(runs, head)
    if why:
        raise Refused(why)
    say(f"releasing {tag} at {head[:9]} (ci green: {runs[0]['url']})")

    prev = previous_tag(ops, version)
    log = ops.read("git", "log", "--first-parent", "--format=- %s (%h)",
                   f"{prev}..{head}") if prev else ""
    notes = release_notes(body, log, prev, tag)
    print("\n".join("    " + line for line in notes.splitlines()))

    if on_origin:
        say(f"{tag} is already on origin at {head[:9]}: reusing it")
    else:
        local = ops.read("git", "rev-parse", "-q", "--verify", f"refs/tags/{tag}^{{commit}}",
                         check=False).strip()
        if local and local != head:
            raise Refused(f"a local tag {tag} points at {local[:9]}: delete it "
                          f"(`git tag -d {tag}`) and re-run")
        if not local:
            ops.write("git", "tag", "-a", tag, "-m", f"agentic_cluster {version}", head)
        ops.write("git", "push", "origin", f"refs/tags/{tag}")

    exists = subprocess.run(["gh", "release", "view", tag, "--repo", REPO],
                            cwd=ROOT, capture_output=True).returncode == 0
    if exists:
        say(f"the GitHub release {tag} exists already: left as it is")
    else:
        with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as f:
            f.write(notes)
        try:
            ops.write("gh", "release", "create", tag, "--repo", REPO, "--verify-tag",
                      "--title", f"agentic_cluster {version}", "--notes-file", f.name)
        finally:
            Path(f.name).unlink(missing_ok=True)
    say(f"released {tag}: https://github.com/{REPO}/releases/tag/{tag}")
    say("upgrade a running cluster: cluster upgrade --to " + tag)
    say("fresh install: uv tool install --force "
        f"git+https://github.com/{REPO}@{tag}")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="scripts/release.py",
                                description="docs/release.md: prepare, then cut")
    sub = p.add_subparsers(dest="step", required=True)
    pp = sub.add_parser("prepare", help="open the release PR (version bump + CHANGELOG)")
    pp.add_argument("version", nargs="?", default="patch",
                    help="X.Y.Z, major, minor or patch (default patch)")
    pp.add_argument("--dry-run", action="store_true")
    pc = sub.add_parser("cut", help="tag the merged release and publish its GitHub release")
    pc.add_argument("--dry-run", action="store_true")
    a = p.parse_args(argv)
    ops = Ops(a.dry_run)
    try:
        return prepare(ops, a.version) if a.step == "prepare" else cut(ops)
    except Refused as exc:
        print(f"✗ {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
