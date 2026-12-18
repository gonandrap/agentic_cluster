# cluster hook protocol 1
"""`cluster push`'s look at the repository's tracked tree, before the order is recorded

An order whose vendor is agy runs every session in a tree agy loads customizations from. A
repository that tracks one of agy's own roots (`VendorFacts.own_roots`: `.agents`, `.agent`,
`_agents`, `_agent`, `.gemini/skills` at the top level) would have agy run them as the
project's own, and the agy holder refuses such a tree (`vendor_files_in_tree`) only once a
session starts. `own_roots_check` finds them at push instead: the commit the order starts
from is fetched (one commit deep, no file contents) from the source the supervisor clones,
and its top level is matched the way agy matches it (case folded, `agy.found_roots`).

Other vendors' roots agy also loads (`.claude/skills`, `.cursor/skills`) are not refused here.

The fetch failing (unreachable, no credentials, a time limit) skips the check: the push goes
on, with a warning saying why, and the holder's own check still refuses the tree at start.
"""

import os
import tempfile
from dataclasses import dataclass, field

from . import gitcmd, harness

#: Vendors whose own roots a push refuses: the ones whose holder refuses a tree holding one
VENDORS = ("agy",)
#: Seconds the fetch of the order's start commit may take
FETCH_TIMEOUT_S = 30.0
#: Tracked files named per root in the refusal; more are counted
MAX_NAMED_FILES = 20

_AUTH_MARKS = ("authentication failed", "could not read username", "could not read password",
               "permission denied", "terminal prompts disabled", "403", "401")


@dataclass(frozen=True)
class TreeCheck:
    """The repository's tracked own roots (`roots`, as tracked, and `files` under them), or
    why the check could not run (`skipped`: `timeout`, `auth`, `unreachable`) with `detail`"""

    roots: list[str] = field(default_factory=list)
    files: list[str] = field(default_factory=list)
    skipped: str = ""
    detail: str = ""

    def refusal_detail(self, vendor: str) -> str:
        shown = self.files[:MAX_NAMED_FILES]
        more = len(self.files) - len(shown)
        files = ", ".join(shown) + (f" and {more} more" if more > 0 else "")
        return (f"the repository tracks {', '.join(self.roots)}"
                + (f" ({files})" if files else "")
                + f": {vendor}'s own customization roots, which {vendor} would run as the"
                " project's own; an order on it cannot run there (remove them from the"
                " repository, or push with another vendor)")

    def warning(self, vendor: str) -> str:
        return (f"cluster push: warning: {vendor} own-roots check skipped ({self.skipped}):"
                f" {self.detail}")


def repo_source(repo: str) -> str:
    """Where the supervisor clones `repo` from (`supervisor.default_source`)"""
    template = os.environ.get("CLUSTER_REPO_SOURCE") or "https://github.com/{repo}.git"
    return template.format(repo=repo)


def _why(exc: gitcmd.GitError) -> str:
    if exc.interrupted:
        return "timeout"
    text = exc.stderr.casefold()
    return "auth" if any(m in text for m in _AUTH_MARKS) else "unreachable"


def _one_line(text: str) -> str:
    return " ".join(text.split())[:300]


def _entries(git_dir: str, tree: str) -> dict[str, tuple[str, str]]:
    """`tree`'s entries by case-folded name: (type, name as tracked)"""
    out = gitcmd.run("ls-tree", "-z", tree, cwd=git_dir).stdout
    found: dict[str, tuple[str, str]] = {}
    for item in out.split("\0"):
        if not item:
            continue
        meta, _, name = item.partition("\t")
        found.setdefault(name.casefold(), (meta.split()[1], name))
    return found


def _tracked(git_dir: str, roots: tuple[str, ...]) -> tuple[list[str], list[str]]:
    """(roots, files under them) of `roots` tracked at FETCH_HEAD's top level"""
    top = _entries(git_dir, "FETCH_HEAD")
    found: list[str] = []
    for root in roots:
        first, _, rest = root.casefold().partition("/")
        if first not in top:
            continue
        kind, name = top[first]
        if not rest:
            found.append(name)
            continue
        if kind != "tree":
            continue
        inner = _entries(git_dir, f"FETCH_HEAD:{name}")
        if rest in inner:
            found.append(f"{name}/{inner[rest][1]}")
    files: list[str] = []
    if found:
        out = gitcmd.run("ls-tree", "-r", "-z", "--name-only", "FETCH_HEAD", "--", *found,
                         cwd=git_dir).stdout
        files = sorted(f for f in out.split("\0") if f)
    return sorted(found), files


def own_roots_check(vendor: str, repo: str, default_branch: str,
                    base_sha: str | None = None) -> TreeCheck:
    """The own roots of `vendor` (`VendorFacts.own_roots`) the order's start commit tracks:
    `base_sha` when pinned, else the head of `default_branch` at `repo_source(repo)`"""
    roots = harness.VENDOR_FACTS[vendor].own_roots
    source = repo_source(repo)
    rev = base_sha or f"refs/heads/{default_branch}"
    with tempfile.TemporaryDirectory(prefix="cluster-push-tree-") as git_dir:
        try:
            gitcmd.run("init", "-q", "--bare", git_dir, timeout=FETCH_TIMEOUT_S)
            gitcmd.run("fetch", "-q", "--no-tags", "--depth=1", "--filter=blob:none", "--",
                       source, rev, cwd=git_dir, timeout=FETCH_TIMEOUT_S)
        except gitcmd.GitError as exc:
            return TreeCheck(skipped=_why(exc), detail=_one_line(
                f"cannot fetch {rev} from {source}: {exc.stderr or exc}"))
        found, files = _tracked(git_dir, roots)
    return TreeCheck(roots=found, files=files)

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
