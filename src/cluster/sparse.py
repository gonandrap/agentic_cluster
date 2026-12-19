# cluster hook protocol 1
"""Other vendors' skill roots left out of the trees a session runs in (docs/vendors.md 4.4, V34)

The agy holder refuses a tree holding a root agy would load (`agy.found_roots`,
`vendor_files_in_tree`), and `.claude/skills` is ordinary content of a project Claude
sessions work on. So in an order whose vendor hides roots (`harness.hidden_roots`: every
vendor's `session_roots` less that vendor's own), the clone and every task worktree are sparse
checkouts without them. The files stay in the index (skip-worktree) and so in every commit,
absent from disk only: `git add -A`, `commit -a`, a merge or a rebase leave them as they are in
git. Nothing is deleted, nothing is listed in `.gitignore` or `info/exclude`.

How, without `extensions.worktreeConfig` (`prepush.ensure_guard` refuses it): the clone's shared
config sets `core.sparseCheckout` and `core.sparseCheckoutCone=false` (gitignore-style
patterns), and each tree has its own `<git dir>/info/sparse-checkout`: `/*`, then one negated
pattern per hidden root, case-folded (`agy.found_roots` compares names folded). A tree with
no hidden root in a sparse clone (`git worktree add` copies the clone's patterns: the
supervisor's `_sync` and `_verify` trees) gets `/*` alone, all of it. A clone that hides
nothing is never touched: a Claude or codex order's trees are as before. `git sparse-checkout
reapply` (no mode given, so it writes no config) brings a checked-out tree in line and keeps
its local changes; a checkout, a reset or a merge keeps the patterns.
"""

import os
from collections.abc import Sequence
from pathlib import Path

from . import gitcmd

#: Glob characters a root name would need escaped in a pattern
_GLOB = "*?[]\\"


def _folded(root: str) -> str:
    """`root` as a pattern matching it in any case"""
    out = []
    for ch in root:
        if ch.lower() != ch.upper():
            out.append(f"[{ch.lower()}{ch.upper()}]")
        else:
            out.append("\\" + ch if ch in _GLOB else ch)
    return "".join(out)


def patterns(hidden: Sequence[str]) -> str:
    """The `info/sparse-checkout` of a tree leaving out `hidden` (top-level paths), and
    nothing else: without a trailing slash a pattern matches a file or a directory"""
    return "".join(f"{line}\n" for line in ["/*", *(f"!/{_folded(r)}" for r in hidden)])


def _sparse_on(tree: Path) -> bool:
    p = gitcmd.run("config", "--local", "--type=bool", "--get", "core.sparseCheckout",
                   cwd=tree, check=False)
    return p.stdout.strip() == "true"


def apply(tree: Path, hidden: Sequence[str]) -> bool:
    """Make `tree` (the clone or one of its worktrees) leave `hidden` out of its working tree,
    and show all of it when `hidden` is empty. Before the tree's first checkout (no index
    yet) only the patterns are written, and that checkout follows them. Idempotent; True
    when the tree is a sparse checkout"""
    if not hidden and not _sparse_on(tree):
        return False
    for key, value in (("core.sparseCheckout", "true"), ("core.sparseCheckoutCone", "false")):
        if gitcmd.run("config", "--local", "--type=bool", "--get", key, cwd=tree,
                      check=False).stdout.strip() != value:
            gitcmd.run("config", "--local", key, value, cwd=tree)
    git_dir = Path(gitcmd.out("rev-parse", "--absolute-git-dir", cwd=tree))
    path = git_dir / "info" / "sparse-checkout"
    want = patterns(hidden)
    if not path.is_file() or path.read_text() != want:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(".sparse-checkout.tmp")
        tmp.write_text(want)
        os.replace(tmp, path)
    if (git_dir / "index").exists():
        gitcmd.run("sparse-checkout", "reapply", cwd=tree)
    return True

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
