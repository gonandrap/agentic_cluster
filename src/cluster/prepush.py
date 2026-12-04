"""The two pre-push hooks and the supervisor's push (design 3.7, "Pre-push hooks")

`hooks/session/pre-push` is every clone's pinned `core.hooksPath`: a push from a clone or its
worktrees passes only when every remote ref is `refs/heads/work/<cluster_id>/<name>`.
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
`core.hooksPath`, and a non-executable or missing hook file is skipped silently, so
`ensure_hooks` rewrites both files on every clone and worktree operation.
"""

import os
import shlex
import tempfile
from pathlib import Path

from . import gitcmd, layout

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
# Passes only when every remote ref is refs/heads/work/<cluster_id>/<name>; refuses on error.
{locate}
while IFS=' ' read -r local_ref local_sha remote_ref remote_sha; do
  case "$remote_ref" in
    refs/heads/work/"$cluster"/?*) ;;
    *) refuse "a session may push only refs/heads/work/$cluster/* (got '$remote_ref')" ;;
  esac
done
exit 0
"""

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


def script(kind: str, home: Path | None = None) -> str:
    template = {"session": SESSION, "supervisor": SUPERVISOR}[kind]
    clusters = str(layout.clusters_dir(home))
    return template.format(locate=_LOCATE.format(clusters=shlex.quote(clusters)))


def _write_executable(path: Path, text: str) -> bool:
    try:
        st = path.stat()
        if path.read_text() == text and st.st_mode & 0o777 == 0o755:
            return False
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
    return True


def ensure_hooks(home: Path | None = None) -> list[Path]:
    """Write both hooks (atomically, mode 0755) when missing or different; returns what changed"""
    changed = []
    for kind in ("session", "supervisor"):
        path = layout.hooks_dir(kind, home) / "pre-push"
        if _write_executable(path, script(kind, home)):
            changed.append(path)
    return changed


def supervisor_config(home: Path | None = None) -> list[str]:
    return [f"core.hooksPath={layout.hooks_dir('supervisor', home)}"]


def supervisor_push(repo: Path, *args: str, home: Path | None = None) -> str:
    """`git -c core.hooksPath=<supervisor hooks> push <args>` from `repo`"""
    ensure_hooks(home)
    return gitcmd.run("push", *args, cwd=repo, config=supervisor_config(home)).stderr
