# cluster hook protocol 1
"""The two pre-push hooks, the guard around them, and the supervisor's push (design 3.7)

`hooks/session/pre-push` is every clone's pinned `core.hooksPath`: a push from a clone or its
worktrees passes only when every remote ref is `refs/heads/work/<cluster_id>/<name>`, and a
push from a task worktree (`<clone>/.git/worktrees/<task>`, by real path) only when it is that
task's own branch, `work/<cluster_id>/<task>` or its reopened `<task>-r<n>` (design 3.11).
`hooks/supervisor/pre-push` runs only for the supervisor, which pushes with
`-c core.hooksPath=$CLUSTER_HOME/hooks/supervisor` (`supervisor_push`); it refuses a remote ref
equal to `refs/heads/<default>`, so the supervisor may push `cluster/<id>` and delete branches.

Both hooks read the cluster id from where the repository lives
(`$CLUSTER_HOME/clusters/<id>/clone/.git`, resolved), never from git config or the environment,
and the default branch from `clusters/<id>/default-branch`. Git hands the hook every remote ref
already resolved (`HEAD:<b>`, `+<b>`, `:<b>`, `--all`, `--mirror` all arrive as
`refs/heads/<b>`), so each rule is an exact compare on that field. Any error refuses the push.

Who may push the integration branch is decided by which hooks directory git runs, and nothing
in the hook can tell a supervisor from a session that passes the same `-c core.hooksPath=`.
What stops a session doing that is PreToolUse (design 3.7: `git -c` on `core.hookspath`,
`--no-verify`); git itself skips any pre-push hook under `--no-verify` or an overridden
`core.hooksPath`, and a non-executable or missing hook file is skipped silently. So
`ensure_guard` re-pins `core.hooksPath` and rewrites the hooks before every spawn, resume and
reconcile tick.

The pinned `hooks/session` directory also holds a small dispatcher for each standard
client-side hook (`CHAINED`): it runs the project's hook of the same name from the clone's
`.git/hooks` (for pre-push, after the cluster's own check). Only `.git/hooks`: hooks a project
keeps elsewhere and points `core.hooksPath` at (a `.husky`-style directory) do not run, since the
pin replaces that value (design 6).
"""

import os
import shlex
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from . import gitcmd, layout
from .errors import VerbError

_LOCATE = """\
CLUSTERS={clusters}
refuse() {{ echo "cluster pre-push: refused: $*" >&2; exit 1; }}
common=$(git rev-parse --git-common-dir 2>/dev/null) || refuse "cannot locate the repository"
[ -n "$common" ] || refuse "cannot locate the repository"
common=$(cd "$common" 2>/dev/null && pwd -P) || refuse "cannot resolve the repository"
rest=${{common#"$CLUSTERS"/}}
[ "$rest" != "$common" ] || refuse "not a cluster clone"
cluster=${{rest%%/*}}
case "$cluster" in
  k-[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]) ;;
  *) refuse "not a cluster clone" ;;
esac
[ "$common" = "$CLUSTERS/$cluster/clone/.git" ] || refuse "not a cluster clone"
"""

SESSION = """\
#!/bin/sh
# cluster: the session pre-push hook (design 3.7). Written by cluster; do not edit.
# Passes only when every remote ref is refs/heads/work/<cluster_id>/<name>, and from a task
# worktree only that task's own branch (<task> or <task>-r<n>); refuses on error.
# Then runs the project's own pre-push from the clone's .git/hooks, if any.
{locate}
gitdir=$(git rev-parse --absolute-git-dir 2>/dev/null) || refuse "cannot locate the git dir"
gitdir=$(cd "$gitdir" 2>/dev/null && pwd -P) || refuse "cannot resolve the git dir"
own=
case "$gitdir" in
  "$common") ;;
  "$common"/worktrees/?*)
    # the task from the worktree's real path (.../wt/<task>), not from git's admin dir name,
    # which gets a number when a stale one of that name is left (t-abc1)
    top=$(git rev-parse --show-toplevel 2>/dev/null) || refuse "cannot locate the worktree"
    top=$(cd "$top" 2>/dev/null && pwd -P) || refuse "cannot resolve the worktree"
    own=${{top#"$CLUSTERS/$cluster"/wt/}}
    [ "$own" != "$top" ] || refuse "not a cluster worktree"
    case "$own" in ""|*/*) refuse "not a cluster worktree" ;; esac ;;
  *) refuse "not a cluster worktree" ;;
esac
input=$(cat) || refuse "cannot read the refs being pushed"
while IFS=' ' read -r local_ref local_sha remote_ref remote_sha; do
  [ -n "$local_ref$remote_ref" ] || continue
  case "$remote_ref" in
    refs/heads/work/"$cluster"/?*) ;;
    *) refuse "a session may push only refs/heads/work/$cluster/* (got '$remote_ref')" ;;
  esac
  if [ -n "$own" ]; then
    case "${{remote_ref#refs/heads/work/"$cluster"/}}" in
      "$own"|"$own"-r[0-9]|"$own"-r[0-9][0-9]|"$own"-r[0-9][0-9][0-9]) ;;
      *) refuse "a task worktree pushes only work/$cluster/$own (got '$remote_ref')" ;;
    esac
  fi
done <<EOF
$input
EOF
project="$common/hooks/pre-push"
if [ -x "$project" ]; then
  if [ -n "$input" ]; then printf '%s\\n' "$input"; fi | "$project" "$@"
  exit $?
fi
exit 0
"""

#: Any other standard client-side hook: the project's own, from the clone's `.git/hooks`
CHAIN = """\
#!/bin/sh
# cluster: runs the project's own {name} hook from the clone's .git/hooks.
# Written by cluster; do not edit.
common=$(git rev-parse --git-common-dir 2>/dev/null) || exit 0
hook="$common/hooks/{name}"
[ -x "$hook" ] || exit 0
exec "$hook" "$@"
"""

#: Client-side hooks git runs (githooks(5)) that the pinned directory chains to `.git/hooks`
CHAINED = ("applypatch-msg", "pre-applypatch", "post-applypatch", "pre-commit",
           "pre-merge-commit", "prepare-commit-msg", "commit-msg", "post-commit", "pre-rebase",
           "post-checkout", "post-merge", "pre-auto-gc", "post-rewrite", "sendemail-validate",
           "reference-transaction", "post-index-change")

SUPERVISOR = """\
#!/bin/sh
# cluster: the supervisor pre-push hook (design 3.7). Written by cluster; do not edit.
# Refuses any remote ref equal to refs/heads/<default branch>; refuses on error.
{locate}
default=$(cat "$CLUSTERS/$cluster/default-branch" 2>/dev/null) || refuse "no default branch"
[ -n "$default" ] || refuse "no default branch"
while IFS=' ' read -r local_ref local_sha remote_ref remote_sha; do
  [ -n "$remote_ref" ] || refuse "malformed push"
  if [ "$remote_ref" = "refs/heads/$default" ]; then
    refuse "nothing in the cluster pushes the default branch ($remote_ref)"
  fi
done
exit 0
"""


def scripts(kind: str, home: Path | None = None) -> dict[str, str]:
    """Every file the `kind` hooks directory holds, by name"""
    locate = _LOCATE.format(clusters=shlex.quote(str(layout.clusters_dir(home))))
    if kind == "supervisor":
        return {"pre-push": SUPERVISOR.format(locate=locate)}
    out = {name: CHAIN.format(name=name) for name in CHAINED}
    out["pre-push"] = SESSION.format(locate=locate)
    return out


def script(kind: str, home: Path | None = None) -> str:
    return scripts(kind, home)["pre-push"]


def _write_executable(path: Path, text: str) -> str | None:
    """Write `text` at `path`, mode 0755, atomically; "created", "repaired" or None"""
    existed = path.exists() or path.is_symlink()
    try:
        if not path.is_symlink() and path.read_text() == text and (
                path.stat().st_mode & 0o777 == 0o755):
            return None
    except OSError:
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
        os.chmod(tmp, 0o755)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return "repaired" if existed else "created"


@dataclass(frozen=True)
class Hooks:
    created: list[Path] = field(default_factory=list)
    repaired: list[Path] = field(default_factory=list)
    removed: list[Path] = field(default_factory=list)

    @property
    def changed(self) -> list[Path]:
        return [*self.created, *self.repaired, *self.removed]


def ensure_hooks(home: Path | None = None) -> Hooks:
    """Both hooks directories exactly as the cluster writes them: each file rewritten when
    missing, different or not 0755; any other (non-dot) file in them removed"""
    out = Hooks()
    for kind in ("session", "supervisor"):
        wanted = scripts(kind, home)
        root = layout.hooks_dir(kind, home)
        for name, text in wanted.items():
            what = _write_executable(root / name, text)
            if what == "created":
                out.created.append(root / name)
            elif what == "repaired":
                out.repaired.append(root / name)
        for extra in sorted(root.iterdir()):
            if extra.name in wanted or extra.name.startswith("."):
                continue  # git runs hooks by exact name; dot-files are writers' temp files
            if extra.is_dir() and not extra.is_symlink():
                shutil.rmtree(extra)
            else:
                extra.unlink()
            out.removed.append(extra)
    return out


class GuardError(VerbError):
    """The clone's git config routes around the pinned hooks in a way the cluster does not
    repair by itself"""

    def __init__(self, clone: Path, problems: list[str]) -> None:
        super().__init__("guard_unsafe", path=str(clone), problems=problems)
        self.problems = problems


@dataclass(frozen=True)
class Guard:
    """What `ensure_guard` found changed and put back; empty: nothing was tampered with"""

    tampered: list[str]


class GuardUnknown(gitcmd.GitError):
    """A git the guard ran did not finish (killed by a signal, or past `GUARD_TIMEOUT_S`): the
    guard knows nothing, so it neither passes nor finds anything. Not `guard_unsafe` and never
    a hold: the caller's step fails as any git failure does and is retried on the next tick"""


#: Seconds one of the guard's `git config` reads may take
GUARD_TIMEOUT_S = 60.0
#: Consecutive `GuardUnknown` ticks of one order before it is reported (one `guard_unknown`
#: event, a `cluster doctor` problem line); the order is still neither held nor let through
#: by the guards stage
UNKNOWN_REPORT_AFTER = 5


def _git(clone: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """One guard read; `GuardUnknown` when git did not finish"""
    try:
        return gitcmd.run(*args, cwd=clone, check=False, timeout=GUARD_TIMEOUT_S)
    except gitcmd.GitError as exc:
        if exc.interrupted:
            raise GuardUnknown(exc.git_args, exc.code, exc.stderr) from exc
        raise


def _local(clone: Path, *args: str) -> list[str]:
    p = _git(clone, "config", "--local", *args)
    if p.returncode not in (0, 1):  # 1: no such key; a killed git raised above
        raise GuardError(clone, [f"git config failed: {p.stderr.strip()[:200]}"])
    return p.stdout.splitlines()


def ensure_guard(clone: Path, home: Path | None = None) -> Guard:
    """Re-pin and verify the clone's guard; repair what was changed and say so.

    Refused (`GuardError`, `guard_unsafe`): the clone's own config sets `include.path`,
    `includeIf.*` or `extensions.worktreeConfig`, or a `config.worktree` file sets
    `core.hooksPath`. Repaired and reported in `tampered`: `core.hooksPath` not exactly one
    local value equal to `hooks/session` (put back, then git's effective value must match), and
    any hook file missing, changed, not executable, or extra (`ensure_hooks`). Run on a clone
    `setup_clone` made, so its hooks exist: a missing one counts as tampered.

    The supervisor calls it before every spawn, every resume and every reconcile tick (steps 8
    and 9); `add_task_worktree` and `refresh_lead_checkout` call it too. A project script (a
    package manager's prepare step running `git config core.hooksPath ...`) changes the pin for
    the whole clone, so a non-empty `tampered` is worth an event.

    A git it runs that is killed by a signal or past `GUARD_TIMEOUT_S` raises `GuardUnknown`
    (a `GitError`), never `GuardError`: a guard that could not look found nothing."""
    pinned = str(layout.hooks_dir("session", home))
    problems = [f"{line.split()[0]} is set" for line in _local(
        clone, "--get-regexp", r"^(include\.|includeif\.|extensions\.worktreeconfig)")]
    common = Path(gitcmd.out("rev-parse", "--git-common-dir", cwd=clone))
    common = common if common.is_absolute() else clone / common
    for wt_config in [common / "config.worktree", *common.glob("worktrees/*/config.worktree")]:
        if wt_config.exists() and _git(
                clone, "config", "--file", str(wt_config), "--get-all",
                "core.hooksPath").stdout.strip():
            problems.append(f"{wt_config} sets core.hooksPath")
    if problems:
        raise GuardError(clone, problems)
    tampered = []
    if _local(clone, "--get-all", "core.hooksPath") != [pinned]:
        gitcmd.run("config", "--local", "--replace-all", "core.hooksPath", pinned, cwd=clone)
        tampered.append("core.hooksPath")
    effective = _git(clone, "config", "--get", "core.hooksPath").stdout.strip()
    if effective != pinned:
        raise GuardError(clone, [f"core.hooksPath resolves to {effective!r}, not the pin"])
    hooks = ensure_hooks(home)
    # the clone exists, so its hooks were written before: a created one had been deleted
    tampered += [f"hook {p.parent.name}/{p.name}" for p in hooks.changed]
    return Guard(tampered)


def supervisor_config(home: Path | None = None) -> list[str]:
    return [f"core.hooksPath={layout.hooks_dir('supervisor', home)}"]


def supervisor_push(repo: Path, *args: str, home: Path | None = None) -> str:
    """`git -c core.hooksPath=<supervisor hooks> push <args>` from `repo`"""
    ensure_hooks(home)
    return gitcmd.run("push", *args, cwd=repo, config=supervisor_config(home)).stderr

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
