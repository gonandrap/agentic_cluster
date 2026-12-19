# cluster hook protocol 1
"""OpenAI Codex (`codex`) sessions on Codex's own long-lived mode, `codex app-server` over stdio
(docs/vendors.md section 5)

A client must stay connected for every turn (the approval gate is a request from the
app-server to its client), so each session has one thin holder process (`cluster codex-holder
<dir>`, `codex_holder.py`) that runs one `codex app-server` and speaks its JSON-RPC. Everything
the cluster keeps for a Codex session is in its session directory
`<CLUSTER_HOME>/codex/<cluster_id>/<session_id>/` (the files `holder.py` names), outside every
tree, inside the cluster home (which the guard refuses every session), plus:

    home/         the session's own CODEX_HOME: config.toml, hooks.json, the login link,
                  the model catalog; Codex's threads (rollouts) are written here

The canonical transcript is `<CLUSTER_HOME>/codex/<cluster_id>/transcripts/<session_id>.jsonl`.

The two gates: the hook (`cluster codex-hook`) refuses with exit 2; Codex runs a call when the
hook fails, so it is not the gate that holds. The approval policy `untrusted` makes Codex ask
for every shell command and every patch; the holder answers each request with the guard
in-process, from the call's full arguments (`approve_command`, `approve_changes`), and accepts
only an explicit allow.
"""

import fcntl
import hashlib
import io
import json
import math
import os
import re
import shlex
import shutil
import stat
import sys
import tempfile
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .. import harness
from . import holder

# ---------------------------------------------------------------- ASSUMPTIONS (codex 0.174.0)
# Probed on the real CLI (docs/vendors.md 5.6); `scripts/probes/vendor_smoke.py codex` checks
# them again.

CLI = "codex"
#: The session vendor the guard keys its shell facts on (`CLUSTER_VENDOR`)
VENDOR = "codex"
#: What the guard knows of a Codex session (`harness.VENDOR_FACTS`): one source
FACTS = harness.VENDOR_FACTS[VENDOR]
#: What the tool shell does not inherit from the app-server (`shell_environment_policy`,
#: pinned in `config_toml`): the facts' `shell_scrub`, the API key, and the shell startup
#: hooks
POLICY_EXCLUDE = (*FACTS.shell_scrub, "CODEX_API_KEY", "BASH_ENV", "ENV")
#: `codex --version` prints `codex-cli X.Y.Z`
VERSION_TEXT = re.compile(r"codex-cli (\d+\.\d+\.\d+)")
#: The approval policy that asks for every shell command and every patch, `ls` included
APPROVAL = "untrusted"
#: The user's Codex login and the model catalog Codex fetched, in `~/.codex`
LOGIN_FILE = "auth.json"
MODELS_CACHE = "models_cache.json"
#: The catalog copy the session runs with: every model in the direct tool mode (one call per
#: tool, each hooked) rather than the models' own code mode (one JS tool)
CATALOG_FILE = "model_catalog.json"
DIRECT = "direct"
#: The permission profile the session's config defines and names default; `thread/start` and
#: `thread/resume` report it as `activePermissionProfile`
PROFILE = "cluster"
#: The hook timeout Codex honours, seconds; a hook that fails or times out FAILS OPEN
HOOK_TIMEOUT_S = 30
#: Tools and what the cluster reads of them. PreToolUse names the shell `Bash` (`command`)
#: and the patch tool `apply_patch` (`command`: the patch text)
SHELL_TOOL = "Bash"
PATCH_TOOL = "apply_patch"
#: `exec_command`'s arguments, from the rollout (the hook and the approval request show only
#: the command). `tty` is refused: a tty process takes `write_stdin`, which no gate sees
EXEC_TOOL = "exec_command"
EXEC_ARG_KEYS = frozenset({"cmd", "workdir", "yield_time_ms", "max_output_tokens",
                           "sandbox_permissions", "justification", "prefix_rule", "shell",
                           "login", "tty"})
SANDBOX_PERMISSIONS = (None, "use_default")
SHELLS = frozenset({"/bin/sh", "/bin/bash", "/bin/zsh", "/bin/dash", "/usr/bin/bash",
                    "/usr/bin/zsh", "sh", "bash", "zsh", "dash"})
#: The approval request's command is `<shell> -lc <cmd>` (a login shell) or `<shell> -c
#: <cmd>`; its `cwd` is absolute (a real path). The config asks for no login shell
#: (`allow_login_shell = false`); a shell must source none of the user's startup files: zsh
#: reads them from `ZDOTDIR`, which the session's config points at an empty directory, so zsh
#: may be a login shell; bash and sh only `-c` (a login bash reads `~/.bash_profile`; a plain
#: one reads `BASH_ENV`, which the session's shells never get)
SHELL_FLAGS: dict[str, tuple[str, ...]] = {"zsh": ("-c", "-lc"), "bash": ("-c",),
                                           "sh": ("-c",), "dash": ("-c",)}
#: Patch markers, matched trimmed and in any case (Codex trims each line)
PATCH_FILE = re.compile(r"\*\*\*\s*(add|update|delete) file\s*:\s*(.+)", re.IGNORECASE)
PATCH_MOVE = re.compile(r"\*\*\*\s*move to\s*:\s*(.+)", re.IGNORECASE)
PATCH_MARK = re.compile(r"\*\*\*\s*(begin patch|end patch|end of file)\s*", re.IGNORECASE)
#: Item types a turn may hold; any other (a tool the cluster never allows: `imageView`,
#: `webSearch`, `mcpToolCall`, `collabAgentToolCall`, ...) fails the per-turn check
TALK_ITEMS = frozenset({"userMessage", "agentMessage", "reasoning", "plan", "hookPrompt",
                        "contextCompaction"})
TOOL_ITEMS = frozenset({"commandExecution", "fileChange"})

# ------------------------------------------------------------------------ END OF ASSUMPTIONS

#: The cluster's Codex state, a directory of the cluster home
STATE_DIR = "codex"
#: Cluster-owned versioned model catalogs (`<CLUSTER_HOME>/codex/catalog/<version>.json`),
#: used when the user's `~/.codex/models_cache.json` belongs to another Codex version (e.g. a
#: managed background daemon)
CATALOG_DIR = "catalog"
CATALOG_TTL_S = 24 * 3600.0
CATALOG_FETCH_TIMEOUT_S = 30.0
_VERSION_NAME = re.compile(r"\d+\.\d+\.\d+")
HOLDER_VERB = "codex-holder"
#: The tree's AGENTS.md: Codex does not load an untrusted project's, and the cluster does not
#: inject it (sessions write it; no unguarded read of the tree). The role note tells the model
#: to read it itself, through the guarded shell (docs/decisions, "AGENTS.md on Codex")
AGENTS_FILE = "AGENTS.md"


def codex_root(cluster_home: str | Path | None = None) -> Path:
    from .. import layout

    return layout.home_dir(Path(cluster_home) if cluster_home else None) / STATE_DIR


def session_dir(cluster_home: str | Path, cluster_id: str, session_id: str) -> Path:
    return codex_root(cluster_home) / cluster_id / session_id


def transcript_path(cluster_home: str | Path, cluster_id: str, session_id: str) -> Path:
    return codex_root(cluster_home) / cluster_id / "transcripts" / f"{session_id}.jsonl"


def codex_home(d: Path) -> Path:
    return d / "home"


# -- the session's CODEX_HOME


_TOML_ESCAPES = {"\\": "\\\\", '"': '\\"', "\b": "\\b", "\t": "\\t",
                 "\n": "\\n", "\f": "\\f", "\r": "\\r"}


def _toml(v: Any) -> str:
    """Encode a string (or bool/list of strings) as TOML 1.0. Unlike `json.dumps`, non-BMP
    Unicode scalars use `\\UXXXXXXXX` (never UTF-16 surrogate pairs) and `U+007F` is escaped"""
    if isinstance(v, str):
        out = ['"']
        for ch in v:
            esc = _TOML_ESCAPES.get(ch)
            if esc is not None:
                out.append(esc)
            else:
                cp = ord(ch)
                if cp < 0x20 or cp == 0x7F:
                    out.append(f"\\u{cp:04x}")
                elif cp > 0xFFFF:
                    out.append(f"\\U{cp:08x}")
                else:
                    out.append(ch)
        out.append('"')
        return "".join(out)
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, list):
        return "[" + ", ".join(_toml(x) for x in v) + "]"
    return json.dumps(v, ensure_ascii=False)


def zdotdir(home: Path) -> Path:
    """An empty directory: zsh's startup files are read from it, not from the user's home"""
    return home / "zdotdir"


def _spellings(path: str | Path) -> list[str]:
    """`path` as named and by its real path (`os.path.realpath` on an existing path, or
    `os.path.realpath(parent)/name` when the leaf does not exist yet), deduplicated: under a
    symlinked root (macOS `/tmp` -> `/private/tmp`, writable under `:workspace`), a profile
    rule must name both spellings so neither slips through"""
    lit = str(path).rstrip("/") or "/"
    if os.path.lexists(lit):
        real = os.path.realpath(lit)
        parent, name = os.path.split(lit)
        parent_real = os.path.join(os.path.realpath(parent), name) if name else real
        return list(dict.fromkeys((lit, parent_real, real)))
    parent, name = os.path.split(lit)
    real = os.path.join(os.path.realpath(parent), name) if name else os.path.realpath(lit)
    return list(dict.fromkeys((lit, real)))


def config_toml(spec: Mapping[str, Any], home: Path) -> str:
    """The session's `config.toml`: the tree untrusted (its `.codex/` and AGENTS.md are not
    loaded), every tool the cluster does not gate off, and a permission profile: the
    workspace's (the tree writable), plus the cluster home (the store, the clone's git) and
    network for pushes; Codex's own state of every session and `~/.codex` unreadable"""
    cluster_home = str(spec["cluster_home"]).rstrip("/") or "/"
    user_home = str(spec["user_home"]).rstrip("/")
    deny = list(dict.fromkeys([
        *_spellings(f"{user_home}/.codex"),
        *_spellings(user_codex(spec)),
        *_spellings(f"{cluster_home.rstrip('/')}/{STATE_DIR}"),
        *_spellings(codex_root(spec["cluster_home"])),
    ]))
    ch_reads = [r for r in _spellings(cluster_home) if r not in deny]
    writes = profile_writes(spec)
    lines = [
        f"model_catalog_json = {_toml(str(home / CATALOG_FILE))}",
        "check_for_update_on_startup = false",
        "allow_login_shell = false",
        'web_search = "disabled"',
        f"default_permissions = {_toml(PROFILE)}",
        "",
        "[history]", 'persistence = "none"', "",
        "[features]", "hooks = true", "memories = false", "apps = false", "plugins = false",
        "view_image = false", "shell_snapshot = false", "",
        "[agents]", "enabled = false", "",
        "[shell_environment_policy]", 'inherit = "all"', "ignore_default_excludes = false",
        f"exclude = [{', '.join(_toml(n) for n in POLICY_EXCLUDE)}]",
        f"set = {{ ZDOTDIR = {_toml(str(zdotdir(home)))} }}", "",
        f"[projects.{_toml(str(spec['cwd']))}]", 'trust_level = "untrusted"', "",
        f"[permissions.{PROFILE}]", 'extends = ":workspace"', "",
        f"[permissions.{PROFILE}.filesystem]",
        *(f"{_toml(r)} = \"read\"" for r in ch_reads),
        *(f"{_toml(w)} = \"write\"" for w in writes),
        *(f"{_toml(r)} = \"read\"" for r in profile_reads(writes)),
        *(f"{_toml(p)} = \"deny\"" for p in deny), "",
        f"[permissions.{PROFILE}.network]", "enabled = true", ""]
    return "\n".join(lines)


#: The most a worktree's gitfile (`gitdir: <path>`) is read of
GITFILE_MAX = 4096
#: A worktree's git dir name in the clone: the task's, or git's own suffix on a reused name
_WORKTREE_NAME = r"{task}[0-9]*"


def real_dirs_below(root: str, parts: Sequence[str]) -> str | None:
    """`root` (a real path) joined with `parts`, each component checked with `lstat` from
    the top down: a real directory, never a link, and no `.`, `..` or `/` in a name. None
    when any is not. Every path of the session's profile that is not fixed is built with it"""
    path = root
    for part in parts:
        if part in ("", ".", "..") or "/" in part or "\0" in part:
            return None
        path = os.path.join(path, part)
        try:
            st = os.lstat(path)
        except OSError:
            return None
        if not stat.S_ISDIR(st.st_mode):
            return None
    return path


def _tampered(detail: str) -> holder.HolderError:
    return holder.HolderError("codex_tree_tampered", detail)


def own_git_dir(spec: Mapping[str, Any]) -> str | None:
    """The git dir of a pusher's worktree (worker, integrator), granted writable by the
    profile: `:workspace` keeps the git dir of the directory Codex runs in read-only (seen on
    0.174.0: `git commit` could not create `index.lock`). Nothing of it comes from the tree,
    and no git is run in it:
    - the path is the one the cluster made, from its layout: `<cluster home>/clusters/<id>/
      clone/.git/worktrees/<task>` (git's numeric suffix on a reused name allowed), with
      every component below the cluster home's real path a real directory, never a link
      (`real_dirs_below`), and outside the cluster's Codex state and `~/.codex`;
    - the tree is `<cluster home>/clusters/<id>/wt/<task>`, built the same way;
    - the tree's `.git` gitfile, read as data (O_NOFOLLOW, a regular file of at most 4 KiB),
      must name that directory exactly;
    - and that directory's back-pointer (`gitdir`, read the same way) must name this tree's
      `.git`: the suffix git puts on a reused name makes `t-1` and `t-12` look alike, and only
      the back-pointer tells the task's own git dir from another task's.
    Anything else is `codex_tree_tampered`. None for a session that does not commit, or a
    tree with no `.git` (less, never more). The holder checks it again before every turn"""
    from .. import guards

    if spec.get("role") not in guards.PUSHERS:
        return None
    homes = set(_spellings(spec["cluster_home"]))
    home = os.path.realpath(str(spec["cluster_home"]))
    cid = str(spec["cluster_id"])
    cwd = str(spec["cwd"])
    cwd_lit = cwd.rstrip("/")
    task = os.path.basename(cwd_lit)
    if not os.path.lexists(cwd):
        return None  # no tree yet: nothing to grant
    tree = real_dirs_below(home, ["clusters", cid, "wt", task])
    trees = {f"{h.rstrip('/')}/clusters/{cid}/wt/{task}" for h in homes}
    if tree is None or cwd_lit not in trees or os.path.realpath(cwd) != tree:
        raise _tampered(f"{cwd} is not the worktree the cluster made, or a link is on its path")
    try:
        fd = os.open(os.path.join(tree, ".git"), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError as e:
        raise _tampered(f"{tree}/.git: {e}") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > GITFILE_MAX:
            raise _tampered(f"{tree}/.git is not a worktree's gitfile")
        raw = os.read(fd, GITFILE_MAX + 1)
        if len(raw) > GITFILE_MAX:
            raise _tampered(f"{tree}/.git is not a worktree's gitfile")
        text = raw.decode("utf-8", "replace")
    finally:
        os.close(fd)
    m = re.fullmatch(r"gitdir: (/[^\n\0]+)\n?", text)
    if m is None:
        raise _tampered(f"{tree}/.git names {text.strip()[:200]!r}, not its own git dir")
    name = os.path.basename(m.group(1).rstrip("/"))
    # git's suffix on a reused name is the only other name; a name that is another task's
    # own worktree (`wt/<name>` exists) is that task's git dir, whatever its back-pointer says.
    # The cluster records no git dir name for a task: this is the exact check it can make
    other_task = name != task and os.path.lexists(os.path.join(home, "clusters", cid, "wt",
                                                               name))
    if other_task or not re.fullmatch(_WORKTREE_NAME.format(task=re.escape(task)), name):
        raise _tampered(f"{tree}/.git names {text.strip()[:200]!r}, not its own git dir")
    expected = real_dirs_below(home, ["clusters", cid, "clone", ".git", "worktrees", name])
    gitdirs = {f"{h.rstrip('/')}/clusters/{cid}/clone/.git/worktrees/{name}" for h in homes}
    state = os.path.realpath(str(codex_root(home)))
    users = {os.path.realpath(os.path.join(str(spec["user_home"]), ".codex")),
             os.path.realpath(user_codex(spec))}
    if (expected is None or m.group(1).rstrip("/") not in gitdirs
            or os.path.realpath(m.group(1)) != expected
            or any(expected == d or expected.startswith(d + "/") for d in (state, *users))):
        raise _tampered(f"{tree}/.git names {text.strip()[:200]!r}, not the git dir the "
                        "cluster made (a link on its path, or another directory)")
    back = _read_small(os.path.join(expected, "gitdir"))
    bm = re.fullmatch(r"(/[^\n\0]+)\n?", back) if back is not None else None
    gitfiles = {f"{t}/.git" for t in trees}
    if (bm is None or bm.group(1) not in gitfiles
            or os.path.realpath(bm.group(1)) != os.path.join(tree, ".git")):
        raise _tampered(f"{expected} is another worktree's git dir: its gitdir names "
                        f"{(back or '').strip()[:200]!r}, not {tree}/.git")
    return expected


def own_branch(spec: Mapping[str, Any], gitdir: str) -> str:
    """The branch whose ref the profile grants: never the store's word alone (a session can
    write the store). The task is the worktree's own (`own_git_dir` verified the tree from the
    layout: `wt/<task>`), and the branch must be that task's name from the layout's own
    functions, `work/<cid>/<task>` or a reopen's `<task>-r<n>` (`layout.branch_task_id`
    strips the suffix); and the worktree's `HEAD`, read as data, must name that same branch.
    Anything else is `codex_tree_tampered`"""
    from .. import ids, layout

    cid = str(spec["cluster_id"])
    task = os.path.basename(str(spec["cwd"]).rstrip("/"))
    branch = str(spec.get("branch") or "")
    base = ids.task_branch(cid, task)
    leaf = branch.rsplit("/", 1)[-1]
    suffix = leaf[len(task):]
    ok = (branch.split("/")[:-1] == base.split("/")[:-1] and leaf.startswith(task)
          and layout.branch_task_id(leaf) == task
          and (suffix == "" or re.fullmatch(r"-r[1-9][0-9]*", suffix) is not None))
    if not ok:
        raise _tampered(f"branch {branch[:200]!r} is not task {task}'s ({base} or a reopen's)")
    head = _read_small(os.path.join(gitdir, "HEAD"))
    if head is None or head not in (f"ref: refs/heads/{branch}", f"ref: refs/heads/{branch}\n"):
        raise _tampered(f"{gitdir}/HEAD names {(head or '').strip()[:200]!r}, not {branch}")
    # the own ref, when it exists, is an object id: a symref (`ref: ...` to another task's
    # branch) would move that branch on the next commit (verifier pass 3)
    common = os.path.dirname(os.path.dirname(gitdir))
    ref = os.path.join(common, "refs", "heads", *branch.split("/"))
    if os.path.lexists(ref):
        text = _read_small(ref)
        if text is None or re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\n?", text) is None:
            raise _tampered(f"{ref} is not an object id: {(text or '').strip()[:200]!r}")
    return branch


def _read_small(path: str) -> str | None:
    """A regular file of at most `GITFILE_MAX` bytes, read as data (O_NOFOLLOW); None when it
    is not one"""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > GITFILE_MAX:
            return None
        raw = os.read(fd, GITFILE_MAX + 1)
        if len(raw) > GITFILE_MAX:
            return None
        return raw.decode("utf-8", "replace")
    finally:
        os.close(fd)


#: The store's files a session's `cluster` verbs write (sqlite in WAL mode creates the last
#: three next to it; a file entry lets it, the directory staying read-only)
STORE_FILES = ("", "-wal", "-shm", "-journal")
#: What a commit, a merge and a push of a pusher's own branch write in the clone's common git
#: dir (`<clone>/.git`), besides its worktree's own git dir. Probed with `codex sandbox`:
#: without them `git commit` cannot write its objects and ref
COMMON_GIT_WRITES = ("objects", "refs/remotes/origin", "logs/refs/remotes/origin")
#: Where the session's own branch ref and its reflog live in the common git dir: each granted
#: as two files (`<branch>` and `<branch>.lock`, which git renames onto it), never the
#: directory, so a session cannot point another task's branch at its commit (verifier pass 2,
#: F2a; probed with `codex sandbox`)
OWN_REF_BASES = ("refs/heads", "logs/refs/heads")


#: What git reads configuration or its common dir from in a worktree's own git dir: read-only
#: inside the granted dir (a `config.worktree` could name a filter or a hooks path that a
#: git outside the sandbox runs; `gitdir` and `commondir` point git elsewhere)
GIT_DIR_READ = ("config.worktree", "gitdir", "commondir", "hooks", "info")


def profile_reads(writes: Sequence[str]) -> list[str]:
    """The `read` entries inside the granted git dir (`GIT_DIR_READ`); a more specific entry
    wins over the dir's `write`"""
    return [f"{w}/{name}" for w in writes if "/.git/worktrees/" in w for name in GIT_DIR_READ]


def session_tmp(spec: Mapping[str, Any], create: bool = False) -> str | None:
    """The session's own temp dir, `<cluster home>/clusters/<id>/tmp/<session>`: its tool
    shell's `TMPDIR`, writable in its profile (the system's is not; `/tmp` is, by
    `:workspace`). Built from the layout under the cluster home's real path, a real directory
    with no link on it; None when it is not one (or the spec names no session)"""
    sid, cid = str(spec.get("session_id") or ""), str(spec.get("cluster_id") or "")
    if any(p in ("", ".", "..") or "/" in p or "\0" in p for p in (cid, sid)):
        return None
    home = os.path.realpath(str(spec["cluster_home"]))
    if create and real_dirs_below(home, ["clusters", cid]) is not None:
        for part in (["clusters", cid, "tmp"], ["clusters", cid, "tmp", sid]):
            if real_dirs_below(home, part) is None:
                try:
                    os.mkdir(os.path.join(home, *part), 0o700)
                except FileExistsError:
                    pass
                except OSError:
                    return None
                if real_dirs_below(home, part) is None:
                    return None
    return real_dirs_below(home, ["clusters", cid, "tmp", sid])


def profile_writes(spec: Mapping[str, Any]) -> list[str]:
    """Every path the session's profile makes writable, besides the tree (`:workspace`) and
    the temp dirs: the cluster home itself is read-only. Each is built from the cluster's
    layout under the cluster home's real path, never from the tree, and checked with `lstat`:
    - every session: the store's files (`cluster.db` and the files sqlite makes next to it),
      each a regular file or not there yet; a link gets no entry;
    - every session whose `write_home` created it: its own temp dir (`session_tmp`), which is
      its `TMPDIR`;
    - a pusher (worker, integrator) with a git dir (`own_git_dir`): that dir, and in the clone's
      common git dir what its own branch's commit and push write (`COMMON_GIT_WRITES`, each a
      real directory below the home, no link; one that is not gets no entry) and
      `FETCH_HEAD`;
    - its own branch's ref and reflog, as files (`OWN_REF_BASES`), never another task's.
    What a session can still write there: the store (any row), objects (unreferenced ones
    change nothing), and the remote-tracking refs (`git fetch` writes them all; a push goes
    from the local branch, which no other session can move)"""
    home = os.path.realpath(str(spec["cluster_home"]))
    out: list[str] = []
    for x in STORE_FILES:
        f = f"{home}/cluster.db{x}"
        try:
            st = os.lstat(f)
        except FileNotFoundError:
            out.append(f)
            continue
        except OSError:
            continue
        if stat.S_ISREG(st.st_mode):
            out.append(f)
    tmp = session_tmp(spec)
    if tmp is not None:
        out.append(tmp)
    gitdir = own_git_dir(spec)
    if gitdir is None:
        return out
    out.append(gitdir)
    cid = str(spec["cluster_id"])
    common = ["clusters", cid, "clone", ".git"]
    for part in COMMON_GIT_WRITES:
        d = real_dirs_below(home, [*common, *part.split("/")])
        if d is not None:
            out.append(d)
    branch = own_branch(spec, gitdir).split("/")
    for base in OWN_REF_BASES:
        d = real_dirs_below(home, [*common, *base.split("/"), *branch[:-1]])
        if d is None:
            continue
        for name in (branch[-1], f"{branch[-1]}.lock"):
            f = f"{d}/{name}"
            try:
                if stat.S_ISREG(os.lstat(f).st_mode):
                    out.append(f)
            except FileNotFoundError:
                out.append(f)
            except OSError:
                pass
    git = real_dirs_below(home, common)
    if git is not None:
        fetch_head = f"{git}/FETCH_HEAD"
        try:
            st = os.lstat(fetch_head)
            if stat.S_ISREG(st.st_mode):
                out.append(fetch_head)
        except FileNotFoundError:
            out.append(fetch_head)
        except OSError:
            pass
    return out


def hook_command(spec: Mapping[str, Any] | None, *, selftest: str | None = None) -> str:
    """The PreToolUse command: `cluster codex-hook` with the session's identity, under
    `/bin/sh`, so that any failure of it is exit 2 (Codex runs a call whose hook fails)"""
    if selftest is not None:
        flags, cbin = ["--selftest", selftest], ""
    else:
        assert spec is not None
        flags = ["--home", spec["cluster_home"], "--session", spec["session_id"], "--role",
                 spec["role"], "--branch", spec["branch"], "--user-home", spec["user_home"],
                 "--dir", spec["dir"], "--cwd", spec["cwd"],
                 *harness.guard_flags(spec.get("guard") or {})]
        cbin = str(spec.get("cluster_bin") or "")
    inner = shlex.join([*holder.cluster_argv(cbin), "codex-hook", *flags])
    # #67's protocol: only the explicit allow code allows (a process that ends without
    # deciding exits 0); no fallback for an install from before it, which has no codex-hook
    allow = harness.ALLOW_EXIT
    script = (f"{harness.ALLOW_ENV}={allow} {inner}; rc=$?; [ $rc -eq {allow} ] && exit 0; "
              f"[ $rc -eq 2 ] || echo 'cluster: refused: the cluster hook failed' >&2; exit 2")
    return f"/bin/sh -c {shlex.quote(script)}"


def hooks_json(spec: Mapping[str, Any] | None, *, selftest: str | None = None) -> str:
    entry = {"type": "command", "command": hook_command(spec, selftest=selftest),
             "timeout": HOOK_TIMEOUT_S}
    return json.dumps({"hooks": {"PreToolUse": [{"matcher": "*", "hooks": [entry]}]}},
                      indent=2, sort_keys=True) + "\n"


def user_codex(spec: Mapping[str, Any]) -> Path:
    """The user's own Codex home: their `CODEX_HOME` as the supervisor had it (the launch's
    guard inputs, `harness.GUARD_FLAGS`), else `~/.codex`. Its login is the one a session's
    CODEX_HOME links to, its catalog the one copied; the profile denies it"""
    g = spec.get("guard")
    v = g.get("CODEX_HOME") if isinstance(g, Mapping) else None
    if isinstance(v, str) and v.startswith("/"):
        return Path(v)
    return Path(str(spec["user_home"])) / ".codex"


def _ensure_ref_parents(spec: Mapping[str, Any]) -> None:
    """Create missing real parent directories (`refs/heads/work/<cid>`,
    `logs/refs/heads/work/<cid>`) for a pusher's own branch ref before `config_toml` runs
    `profile_writes`: `git pack-refs --all` / `git gc --auto` prunes empty loose-ref dirs,
    leaving `refs/heads` read-only in the sandbox with no parent dir for `git commit` to
    write the branch's loose ref into. Every step is verified with `real_dirs_below` so a
    symlink is never followed"""
    gitdir = own_git_dir(spec)
    if gitdir is None:
        return
    home = os.path.realpath(str(spec["cluster_home"]))
    cid = str(spec["cluster_id"])
    common = ["clusters", cid, "clone", ".git"]
    if real_dirs_below(home, common) is None:
        return
    branch = own_branch(spec, gitdir).split("/")
    for base in OWN_REF_BASES:
        steps = [*base.split("/"), *branch[:-1]]
        for i in range(1, len(steps) + 1):
            part = [*common, *steps[:i]]
            if real_dirs_below(home, part) is None:
                try:
                    os.mkdir(os.path.join(home, *part))
                except FileExistsError:
                    pass
                except OSError:
                    break
                if real_dirs_below(home, part) is None:
                    break


def catalog_file(catalog_root: Path, version: str) -> Path:
    """Path to the cluster-owned model catalog for `version` under `catalog_root`"""
    if not _VERSION_NAME.fullmatch(version):
        raise ValueError(f"invalid codex version: {version!r}")
    return catalog_root / CATALOG_DIR / f"{version}.json"


def auth_fingerprint(users: Path, env: Mapping[str, str] | None = None) -> str:
    """One-way hash of the active Codex credentials (never the credentials themselves), so a
    cluster-cached catalog refreshes if the user switches accounts or API keys"""
    h = hashlib.sha256()
    try:
        h.update((users / LOGIN_FILE).read_bytes())
    except OSError:
        pass
    h.update(b"\0")
    if env is not None:
        key = env.get("OPENAI_API_KEY")
        if isinstance(key, str) and key:
            h.update(key.encode("utf-8", "replace"))
    return h.hexdigest()[:16]


def _parse_models(data: Any) -> list[dict[str, Any]]:
    if not isinstance(data, Mapping):
        raise ValueError("catalog is not an object")
    raw = data.get("models")
    if not isinstance(raw, list):
        raise ValueError("models is not a list")
    models = [m for m in raw if isinstance(m, dict)]
    if not models:
        raise ValueError("no model")
    return models


def _read_cluster_catalog(path: Path, version: str, auth_fp: str,
                          *, allow_expired: bool = False) -> list[dict[str, Any]] | None:
    """Read a cluster-owned catalog if it matches `version` and `auth_fp` (and is within
    `CATALOG_TTL_S` unless `allow_expired`)"""
    rec = holder.read_json(path)
    if not rec:
        return None
    if rec.get("client_version") != version or rec.get("auth_hash") != auth_fp:
        return None
    try:
        models = _parse_models(rec)
    except ValueError:
        return None
    if not allow_expired:
        raw_at = rec.get("cached_at")
        if raw_at is None or isinstance(raw_at, bool):
            return None
        try:
            cached_at = float(raw_at)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(cached_at):
            return None
        age = time.time() - cached_at
        if age < 0 or age >= CATALOG_TTL_S:
            return None
    return models


def cached_catalog(catalog_root: Path, users: Path, version: str,
                   env: Mapping[str, str] | None = None) -> list[dict[str, Any]] | None:
    """Return the cluster-owned catalog for `version` and `users`'s current auth if fresh"""
    if not _VERSION_NAME.fullmatch(version):
        return None
    return _read_cluster_catalog(catalog_file(catalog_root, version), version,
                                 auth_fingerprint(users, env))


def _rpc_call(rpc: Any, method: str, params: dict[str, Any], timeout: float) -> dict[str, Any]:
    req_id = rpc.request(method, params)
    deadline = time.monotonic() + timeout
    while True:
        left = deadline - time.monotonic()
        if left <= 0:
            raise RuntimeError(f"{method}: timed out")
        try:
            msg = rpc.inbox.get(timeout=min(left, 0.2))
        except Exception:  # noqa: BLE001 - queue.Empty
            continue
        if msg is None:
            raise RuntimeError(f"{method}: codex exited")
        if not isinstance(msg, dict):
            raise RuntimeError(
                f"{method}: {getattr(msg, 'code', '?')}: {getattr(msg, 'detail', '')}")
        if msg.get("method") and "id" in msg:
            rpc.send({"id": msg["id"], "error": {"code": -32601, "message": "refused"}})
        elif msg.get("id") == req_id and "method" not in msg:
            if "error" in msg:
                raise RuntimeError(f"{method}: {json.dumps(msg['error'])[:200]}")
            res = msg.get("result")
            return res if isinstance(res, dict) else {}


def fetch_catalog(users: Path, version: str, env: Mapping[str, str], *,
                  cluster_home: str | Path | None = None) -> list[dict[str, Any]]:
    """Fetch `version`'s own model catalog via `codex app-server` `model/list` in an isolated
    scratch CODEX_HOME (linking the user's login, never modifying the user's `~/.codex`)"""
    from .. import layout
    from . import codex_selftest
    from .codex_holder import Rpc

    with tempfile.TemporaryDirectory(prefix="codex-catalog-") as tmp:
        scratch = Path(tmp)
        zdotdir(scratch).mkdir()
        (scratch / LOGIN_FILE).symlink_to(str(users / LOGIN_FILE))
        (scratch / "config.toml").write_text("check_for_update_on_startup = false\n")
        rpc_env = {**harness.scrub_env(env), "CODEX_HOME": str(scratch),
                   "ZDOTDIR": str(zdotdir(scratch))}
        ch = cluster_home if cluster_home is not None else layout.home_dir()
        filtered = os.pathsep.join(harness.safe_path(
            rpc_env.get("PATH", os.defpath), None, ch, harness.tmp_roots(env)))
        rpc_env["PATH"] = filtered
        if not filtered or shutil.which(CLI, path=filtered) is None:
            raise RuntimeError(f"{CLI} is not on safe PATH")
        with open(scratch / "codex.stderr", "ab") as stderr:
            rpc = Rpc([CLI, "app-server"], str(scratch), rpc_env, stderr)
        try:
            init = _rpc_call(rpc, "initialize",
                             {"clientInfo": {"name": "cluster-catalog", "version": "1"},
                              "capabilities": {"experimentalApi": True}},
                             CATALOG_FETCH_TIMEOUT_S)
            if not codex_selftest.version_matches(init.get("userAgent"), version):
                raise RuntimeError(
                    f"initialize reported {init.get('userAgent')!r}, not {version}")
            rpc.send({"method": "initialized", "params": {}})
            _rpc_call(rpc, "model/list", {}, CATALOG_FETCH_TIMEOUT_S)
        finally:
            rpc.close()
        cache_path = scratch / MODELS_CACHE
        if not cache_path.is_file():
            raise RuntimeError(f"codex did not write {MODELS_CACHE}")
        data = json.loads(cache_path.read_text())
        got_ver = data.get("client_version") if isinstance(data, Mapping) else None
        if isinstance(got_ver, str) and got_ver and got_ver != version:
            raise RuntimeError(f"fetched catalog client_version is {got_ver!r}, not {version!r}")
        return _parse_models(data)


def resolve_models(users: Path, *, version: str | None = None,
                   env: Mapping[str, str] | None = None,
                   catalog_root: Path | None = None) -> list[dict[str, Any]]:
    """Load the model list for `version`. Uses `users / MODELS_CACHE` when its `client_version`
    matches `version` (or is absent); when another Codex binary (such as a managed background
    daemon) wrote a different `client_version`, falls back to a cluster-owned per-version cache
    under `catalog_root` refreshed via `fetch_catalog`"""
    try:
        cache = json.loads((users / MODELS_CACHE).read_text())
        models = _parse_models(cache)
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise holder.HolderError("codex_catalog_missing", f"{users / MODELS_CACHE}: {e}; "
                                 "run `codex` once so it writes its model catalog") from None
    cache_ver = cache.get("client_version") if isinstance(cache, Mapping) else None
    if not version or not isinstance(cache_ver, str) or not cache_ver or cache_ver == version:
        return models
    auth_fp = auth_fingerprint(users, env)
    if catalog_root is not None and _VERSION_NAME.fullmatch(version):
        cpath = catalog_file(catalog_root, version)
        hit = _read_cluster_catalog(cpath, version, auth_fp)
        if hit is not None:
            return hit
        if env is not None:
            cpath.parent.mkdir(parents=True, exist_ok=True)
            with open(cpath.parent / "lock", "w") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                hit = _read_cluster_catalog(cpath, version, auth_fp)
                if hit is not None:
                    return hit
                try:
                    fetched = fetch_catalog(users, version, env,
                                            cluster_home=catalog_root.parent)
                except Exception as e:  # noqa: BLE001 - fall back to stale cache or fail closed
                    stale = _read_cluster_catalog(cpath, version, auth_fp, allow_expired=True)
                    if stale is not None:
                        return stale
                    raise holder.HolderError(
                        "codex_catalog_missing",
                        f"{users / MODELS_CACHE}: client_version {cache_ver!r} != {version!r}, "
                        f"and catalog refresh failed: {e}") from None
                holder.write_json(cpath, {"client_version": version, "auth_hash": auth_fp,
                                          "cached_at": time.time(), "models": fetched})
                return fetched
        stale = _read_cluster_catalog(cpath, version, auth_fp, allow_expired=True)
        if stale is not None:
            return stale
    elif env is not None:
        try:
            return fetch_catalog(users, version, env)
        except Exception as e:  # noqa: BLE001 - fail closed as codex_catalog_missing
            raise holder.HolderError(
                "codex_catalog_missing",
                f"{users / MODELS_CACHE}: client_version {cache_ver!r} != {version!r}, "
                f"and catalog refresh failed: {e}") from None
    raise holder.HolderError(
        "codex_catalog_missing",
        f"{users / MODELS_CACHE}: client_version {cache_ver!r} != {version!r}; "
        "run `codex` once so it writes its model catalog")


def write_home(home: Path, spec: Mapping[str, Any], hooks: str, *,
               version: str | None = None, env: Mapping[str, str] | None = None,
               catalog_root: Path | None = None) -> None:
    """The session's CODEX_HOME: the login linked to the user's (never copied), the catalog
    from the user's `models_cache.json` (or the cluster-owned catalog for `version` when the
    user's cache belongs to another Codex version) with every model direct, config and hooks.
    `codex_catalog_missing` when no usable catalog exists"""
    users = user_codex(spec)
    root = catalog_root if catalog_root is not None else codex_root(spec["cluster_home"])
    raw_models = resolve_models(users, version=version, env=env, catalog_root=root)
    models = [{**m, "tool_mode": DIRECT} for m in raw_models]
    home.mkdir(parents=True, exist_ok=True)
    zdotdir(home).mkdir(exist_ok=True)
    session_tmp(spec, create=True)
    _ensure_ref_parents(spec)
    link = home / LOGIN_FILE
    target = str(users / LOGIN_FILE)
    if not link.is_symlink() or os.readlink(link) != target:
        link.unlink(missing_ok=True)
        link.symlink_to(target)
    holder.write_json(home / CATALOG_FILE, {"models": models})
    (home / "hooks.json").write_text(hooks)
    (home / "config.toml").write_text(config_toml(spec, home))


def trust_toml(hooks: Sequence[Mapping[str, Any]]) -> str:
    """`[hooks.state]` entries trusting the hooks `hooks/list` reported (key, currentHash)"""
    out = ""
    for h in hooks:
        key, digest = h.get("key"), h.get("currentHash")
        if isinstance(key, str) and isinstance(digest, str):
            out += f"\n[hooks.state.{_toml(key)}]\ntrusted_hash = {_toml(digest)}\n"
    return out


# -- shell & app-server environment


def shell_vars(guard: Mapping[str, str], d: str | Path | None) -> dict[str, str]:
    """The `harness.SHELL_VARS` a Codex session's tool shell has, with their values: one
    source for the app-server's environment (`app_server_env`) and both gates'
    (`guard_env`). The guard inputs less `FACTS.shell_scrub` (the pinned
    `shell_environment_policy` excludes them), and `ZDOTDIR`, the session's own empty one
    (`d`: its directory)"""
    inputs = harness.guard_inputs(guard)
    out = {k: inputs[k] for k in harness.SHELL_VARS
           if k in inputs and k not in FACTS.shell_scrub}
    if d is not None:
        out["ZDOTDIR"] = str(zdotdir(codex_home(Path(d))))
    return out


def app_server_env(base: Mapping[str, str], spec: Mapping[str, Any]) -> dict[str, str]:
    """The app-server's environment: `base` (the holder's) scrubbed as a Claude session's is
    (no `BASH_ENV`, `ENV`, CLUSTER_*, ...), with `PATH` filtered through `harness.safe_path`
    so no writable, relative, cluster-home, temp-root, or world-writable directory reaches
    the session or its tool shells, with the `harness.SHELL_VARS` the guard expands for the
    session (`shell_vars`: the launch's guard inputs, zsh's empty startup directory) and no
    other, the session's identity (what the `cluster` verbs a session runs see), and its
    CODEX_HOME (which the tool shell does not get: `POLICY_EXCLUDE`)"""
    from .. import guards

    env = harness.scrub_env(base)
    for k in harness.SHELL_VARS:
        env.pop(k, None)
    env.update(shell_vars(spec.get("guard") or {}, spec["dir"]))
    env.update({k: v for k, v in holder.spec_env(spec).items()
                if k in ("CLUSTER_HOME", "CLUSTER_SESSION", "CLUSTER_ROLE", "CLUSTER_BRANCH")})
    env["CODEX_HOME"] = str(codex_home(Path(spec["dir"])))
    tmp = session_tmp(spec)
    if tmp is not None:
        env["TMPDIR"] = tmp
    else:
        env.pop("TMPDIR", None)
    guard = guards.context(gate_env(spec), spec.get("cwd"))
    env["PATH"] = os.pathsep.join(harness.safe_path(
        env.get("PATH", os.defpath), guard, spec["cluster_home"], harness.tmp_roots(base)))
    return env


def guard_env(cluster_home: str, session: str, role: str, branch: str, user_home: str,
              guard: Mapping[str, str], d: str | Path | None) -> dict[str, str]:
    """What the guard decides by for a Codex session: its guard inputs, its identity, its
    vendor (`CLUSTER_VENDOR`: the facts of its shell) and its shell's variables"""
    return {**harness.guard_inputs(guard),
            **holder.identity_env(cluster_home, session, role, branch, user_home),
            "CLUSTER_VENDOR": VENDOR, **shell_vars(guard, d)}


def hook_env(flags: Mapping[str, str]) -> dict[str, str]:
    """Gate 1's: from the hook's command line only"""
    return guard_env(flags["--home"], flags["--session"], flags["--role"], flags["--branch"],
                     flags["--user-home"], {name: flags[flag] for flag, name
                                            in harness.GUARD_FLAGS.items() if flag in flags},
                     flags.get("--dir"))


def gate_env(spec: Mapping[str, Any]) -> dict[str, str]:
    """Gate 2's: from the launch (`guard`: the supervisor's guard inputs)"""
    return guard_env(str(spec["cluster_home"]), str(spec["session_id"]), str(spec["role"]),
                     str(spec["branch"]), str(spec["user_home"]), spec.get("guard") or {},
                     spec.get("dir"))


# -- gate 1: the hook


def parse_patch(text: Any, cwd: str) -> list[str]:
    """The paths a patch adds, updates, deletes or moves to (relative ones from `cwd`);
    ValueError for CR/NUL/undecodable bytes, control or non-LF separator characters on a
    marker line, or a line starting `***` that is no marker the cluster reads"""
    if not isinstance(text, str):
        raise ValueError("a patch that is not text")
    if "\r" in text or "\0" in text or "\ufffd" in text:
        raise ValueError("a patch with CR, NUL or undecodable bytes")
    paths = []
    # Split only on LF (matching Rust `str::lines()` once CR is rejected), never
    # `str.splitlines()` which also splits on `\v`, `\f`, `\x1c-\x1e`, `\x85`, `\u2028`, `\u2029`.
    for line in text.split("\n"):
        t = line.strip()
        if not t.startswith("***"):
            continue
        # Reject ASCII control chars (including `\x1c-\x1f`, which Python `strip()`/`\s` treat
        # as whitespace unlike Rust `str::trim()`) and non-LF line separators on marker lines.
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F or ch in "\x85\u2028\u2029" for ch in line):
            raise ValueError(f"a patch marker line with control characters: {line[:80]!r}")
        m = PATCH_FILE.fullmatch(t) or PATCH_MOVE.fullmatch(t)
        if m:
            paths.append(os.path.join(cwd, m.groups()[-1].strip()))
        elif not PATCH_MARK.fullmatch(t):
            raise ValueError(f"a patch line the cluster does not read: {t[:80]!r}")
    if not paths:
        raise ValueError("a patch that names no file")
    return paths


def translate(tool: Any, tool_input: Any, cwd: str) -> list[tuple[str, dict[str, Any]]]:
    """The canonical (tool, input) calls of one Codex PreToolUse; ValueError for a tool or an
    input the cluster does not read"""
    if not isinstance(tool_input, dict):
        raise ValueError(f"{tool}: an input that is not an object")
    if tool == SHELL_TOOL:
        if set(tool_input) != {"command"} or not isinstance(tool_input["command"], str):
            raise ValueError(f"Bash with an input the cluster does not read: {sorted(tool_input)}")
        return [("Bash", {"command": tool_input["command"]})]
    if tool == PATCH_TOOL:
        if set(tool_input) != {"command"}:
            raise ValueError(f"apply_patch with an input the cluster does not read: "
                             f"{sorted(tool_input)}")
        return [("Write", {"file_path": p, "content": ""})
                for p in parse_patch(tool_input["command"], cwd)]
    raise ValueError(f"the codex tool {tool!r} is not one the cluster allows")


#: The hook flags `hook_command` writes for a session (the guard inputs as Claude's and agy's
#: hooks take them, `harness.GUARD_FLAGS`). `--selftest` is intentionally absent: it is only
#: accepted alone, never mixed with session flags
HOOK_FLAGS = ("--home", "--session", "--role", "--branch", "--user-home", "--dir", "--cwd",
              *harness.GUARD_FLAGS)
#: Required identity flags for a session hook invocation (outside `--selftest`)
_REQUIRED_HOOK_FLAGS = ("--home", "--session", "--role", "--branch", "--user-home", "--cwd")
#: The self-test hook's marker: a command naming it is refused
SELFTEST_DENY = "SELFTEST-DENY"


def hook_main(_verb: str, argv: list[str]) -> int:
    """`cluster codex-hook <flags>`: gate 1. `harness.ALLOW_EXIT` allows, and only when the
    guard allowed with every loaded module complete; anything else is exit 2, the reason on
    stderr (the wrapper takes any other exit for 2). The guard's hard deadline
    (`guards.HOOK_DEADLINE_S`) holds through a watchdog thread, stdin read included"""
    from .. import guards, hook

    done = hook.watchdog(guards.HOOK_DEADLINE_S)
    try:
        try:
            raw = sys.stdin.read()
            code, reason = hook_decide(argv, raw)
        except BaseException as e:  # noqa: BLE001 - refuse on anything
            code, reason = 2, f"cluster: refused (internal): {type(e).__name__}: {e}"
        if type(code) is int and code == 0:
            reason = holder.incomplete() or ""
            code = 2 if reason else 0
        else:
            code = 2
        if code != 0:
            print(reason, file=sys.stderr, flush=True)
    finally:
        done()
    return harness.ALLOW_EXIT if code == 0 else 2


def hook_decide(argv: Sequence[str], raw: str) -> tuple[int, str]:
    flags: dict[str, str] = {}
    if len(argv) == 2 and argv[0] == "--selftest" and argv[1]:
        # the self-test's hook (`hooks_json(None, selftest=)`): its flag alone, never mixed
        # with a session's identity flags (any other place for it is malformed below)
        flags["--selftest"] = argv[1]
        argv = ()
    elif len(argv) % 2 != 0:
        return 2, f"cluster: refused (malformed): hook argument {argv[-1]}"
    for flag, value in zip(argv[::2], argv[1::2], strict=True):
        if flag not in HOOK_FLAGS or flag in flags:
            return 2, f"cluster: refused (malformed): hook argument {flag}"
        flags[flag] = value
    try:
        payload = json.loads(raw)
    except ValueError:
        return 2, "cluster: refused (malformed): not JSON"
    if not isinstance(payload, dict) or payload.get("hook_event_name") != "PreToolUse":
        return 2, "cluster: refused (malformed): not a PreToolUse tool call"
    code, reason = _hook_answer(flags, payload)
    log = flags.get("--selftest") or flags.get("--dir")
    if log:  # the holder's check reads it: the call id, the tool, this hook's decision
        with open(Path(log) / "hooks.log", "a") as f:
            f.write(f"{payload.get('tool_use_id')}\t{payload.get('tool_name')}\t"
                    f"{'allow' if code == 0 else 'deny'}\n")
    return code, reason


def _hook_answer(flags: Mapping[str, str], payload: Mapping[str, Any]) -> tuple[int, str]:
    from .. import hook

    if "--selftest" in flags:
        if SELFTEST_DENY in json.dumps(payload.get("tool_input")):
            return 2, "self-test deny"
        return 0, ""
    missing = [k for k in _REQUIRED_HOOK_FLAGS if k not in flags]
    if missing:
        return 2, f"cluster: refused (malformed): missing hook argument {missing[0]}"
    # Codex reports the directory the call runs in (its `workdir`, seen on 0.174.0); the
    # call's own workdir, from the rollout the holder names, must make that same directory
    # from the tree. No call found: only the tree itself
    workdir = None
    rollout = holder.read_json(Path(flags["--dir"]) / "state.json").get("rollout") \
        if flags.get("--dir") else None
    call_id = payload.get("tool_use_id")
    if (isinstance(rollout, str) and rollout and payload.get("tool_name") == SHELL_TOOL
            and isinstance(call_id, str) and call_id):
        found = rollout_call(rollout, call_id, wait=1.0)
        if (found is not None and found.get("name") == EXEC_TOOL
                and isinstance(found.get("arguments"), dict)):
            workdir = found["arguments"].get("workdir")
    cwd = where(flags.get("--cwd"), payload.get("cwd"), workdir)
    if cwd is None:
        return 2, (f"cluster: refused (malformed): the call runs in {payload.get('cwd')!r}, "
                   "not in the session's directory")
    try:
        calls = translate(payload.get("tool_name"), payload.get("tool_input"), cwd)
    except ValueError as e:
        return 2, f"cluster: refused (vendor_tool): {e}"
    env = hook_env(flags)
    for tool, tool_input in calls:
        canonical = {"hook_event_name": "PreToolUse", "session_id": payload.get("session_id"),
                     "cwd": cwd, "tool_use_id": payload.get("tool_use_id"), "tool_name": tool,
                     "tool_input": tool_input}
        out, err = io.StringIO(), io.StringIO()
        if hook.pre_tool_use(canonical, env, out, err) != 0:
            return 2, err.getvalue().strip() or "cluster: refused"
        if "updatedInput" in out.getvalue():
            return 2, ("cluster: refused (malformed): a bundle step rewrote the call, which "
                       "codex cannot take")
    return 0, ""


# -- gate 2: the holder's answer to an approval request


def rollout_call(path: str | Path, call_id: str, wait: float = 2.0) -> dict[str, Any] | None:
    """The function call `call_id` as the rollout holds it (written before Codex asks), its
    arguments parsed; None when it is not there within `wait`"""
    if not call_id:
        return None
    deadline = time.monotonic() + wait
    while True:
        try:
            raw_lines = Path(path).read_bytes().split(b"\n")
        except OSError:
            raw_lines = []
        for raw_line in reversed(raw_lines):
            if not raw_line:
                continue
            try:
                p = json.loads(raw_line.decode("utf-8")).get("payload") or {}
            except (UnicodeDecodeError, ValueError, AttributeError):
                continue
            if not isinstance(p, dict):
                continue
            if p.get("type") == "function_call" and p.get("call_id") == call_id:
                raw_args = p.get("arguments")
                if not isinstance(raw_args, str):
                    return None
                try:
                    args = json.loads(raw_args)
                except ValueError:
                    return None
                return {"name": p.get("name"), "arguments": args}
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.05)


def where(thread_cwd: Any, reported: Any, workdir: Any) -> str | None:
    """Where a call runs, for both gates: the real path of the directory Codex reports
    (absolute), when it is the one the session's thread directory and the call's `workdir`
    (relative to it, or absolute) make, compared as real paths; None (refused) when either
    is missing or they differ. Returning the real path prevents `guards.context` from
    lexically normalizing `<tree>/<symlink>/..` back into `<tree>`"""
    if not isinstance(thread_cwd, str) or "\0" in thread_cwd or not os.path.isabs(thread_cwd):
        return None
    if not isinstance(reported, str) or "\0" in reported or not os.path.isabs(reported):
        return None
    if workdir is not None and (not isinstance(workdir, str) or not workdir or "\0" in workdir):
        return None
    made = os.path.join(thread_cwd, workdir or "")
    real = os.path.realpath(reported)
    if os.path.realpath(made) != real:
        return None
    return real


def _decide(spec: Mapping[str, Any], tool: str, tool_input: dict[str, Any],
            cwd: str) -> str | None:
    """The guard's decision under the hook's deadline (`holder.GATE_DEADLINE_S`)"""
    from .. import guards

    def decide() -> str | None:
        try:
            decision = guards.decide(tool, tool_input,
                                     guards.context(gate_env(spec), cwd))
        except Exception as e:  # noqa: BLE001 - anything unexpected declines
            return f"{type(e).__name__}: {e}"
        if decision.refusal is not None:
            return f"{decision.refusal.rule}: {decision.refusal.reason}"
        return holder.incomplete()

    return holder.within_deadline(decide, "the guard")


#: An approval request's keys the cluster reads, per method (codex 0.174.0's schema,
#: `CommandExecutionRequestApprovalParams`, `FileChangeRequestApprovalParams`). A key not
#: here is declined: it may widen what `accept` grants
REQUEST_KEYS = {
    "item/commandExecution/requestApproval": frozenset({
        "threadId", "turnId", "itemId", "startedAtMs", "kind", "environmentId", "approvalId",
        "command", "cwd", "commandActions", "reason", "availableDecisions",
        "additionalPermissions", "networkApprovalContext", "proposedExecpolicyAmendment",
        "proposedNetworkPolicyAmendments"}),
    "item/fileChange/requestApproval": frozenset({
        "threadId", "turnId", "itemId", "startedAtMs", "reason", "grantRoot"}),
}
#: Fields that make `accept` grant more than this one call: any value but null (or empty) is
#: declined. `approvalId` set is a sub-command of a call (zsh's exec bridge), not the call
ESCALATIONS = ("additionalPermissions", "networkApprovalContext", "grantRoot", "approvalId",
               "proposedNetworkPolicyAmendments")
#: The one decision the holder ever sends for an approval: this call, once. Never
#: `acceptForSession` or an amendment (which Codex proposes on every command and the cluster
#: never takes)
ACCEPT = "accept"
#: `fileChange` item's change shapes (`FileUpdateChange` on codex 0.174.0): any other key or
#: change kind may name another target path the cluster does not read, so it is declined
CHANGE_KEYS = frozenset({"path", "kind", "diff"})
CHANGE_KINDS = frozenset({"add", "update", "delete"})
CHANGE_KIND_KEYS = frozenset({"type", "move_path"})


def request_refusal(method: str, p: Mapping[str, Any], turn_id: Any,
                    seen: Mapping[str, Any] | None) -> str | None:
    """The approval request's own form, before the guard judges the call: None when the
    request asks for this one call only, in the open turn, for an item seen in it; else why
    it is declined. `seen` is the turn's item of the request's `itemId`"""
    if method not in REQUEST_KEYS:
        return f"the request method {method!r} is not one the cluster reads"
    odd = sorted(set(p) - REQUEST_KEYS[method])
    if odd:
        return f"the request has fields the cluster does not read: {', '.join(odd)}"
    wide = [k for k in ESCALATIONS if p.get(k) not in (None, [], {})]
    if wide:
        return f"the request asks for more than this call: {', '.join(wide)}"
    if p.get("kind", "command") != "command" or p.get("environmentId") not in (None, "local"):
        return f"a {p.get('kind')} request in environment {p.get('environmentId')!r}"
    offered = p.get("availableDecisions")
    if offered is not None and (not isinstance(offered, list) or ACCEPT not in offered):
        return "the request does not offer accepting this call once"
    if not isinstance(turn_id, str) or not turn_id or p.get("turnId") != turn_id:
        return f"the request is for turn {p.get('turnId')!r}, not the open one"
    if seen is None:
        return f"no item {p.get('itemId')!r} started in this turn"
    if method == "item/commandExecution/requestApproval" and (
            seen.get("type") != "commandExecution" or not isinstance(p.get("command"), str)
            or seen.get("command") != p.get("command")):
        return "the request's command is not its item's"
    if method == "item/fileChange/requestApproval" and seen.get("type") != "fileChange":
        return "the request's item is not a file change"
    return None


def approve_command(spec: Mapping[str, Any], call: Mapping[str, Any] | None, command: Any,
                    cwd: Any) -> str | None:
    """Gate 2 for a shell command: None accepts; anything else is why it is declined. `call`
    is the rollout's (`rollout_call`); `command` and `cwd` the approval request's"""
    if call is None:
        return "the call is not in the rollout"
    args = call.get("arguments")
    if call.get("name") != EXEC_TOOL or not isinstance(args, dict):
        return f"{call.get('name')!r} is not a shell call the cluster reads"
    odd = sorted(set(args) - EXEC_ARG_KEYS)
    if odd:
        return f"exec_command with arguments the cluster does not read: {odd}"
    if args.get("tty") not in (None, False):
        return "exec_command with tty (its input would reach no gate)"
    if args.get("sandbox_permissions") not in SANDBOX_PERMISSIONS:
        return "exec_command asking to leave the sandbox"
    if args.get("shell") is not None and args.get("shell") not in SHELLS:
        return f"exec_command with the shell {args.get('shell')!r}"
    cmd, workdir = args.get("cmd"), args.get("workdir")
    if not isinstance(cmd, str) or (workdir is not None and not isinstance(workdir, str)):
        return "exec_command without a command line"
    try:
        words = shlex.split(command) if isinstance(command, str) else []
    except ValueError:
        words = []
    if len(words) != 3 or words[0] not in SHELLS or words[2] != cmd:
        return "the approval request does not run the call's command"
    if words[1] not in SHELL_FLAGS.get(os.path.basename(words[0]), ()):
        return f"{words[0]} {words[1]} would source the user's startup files"
    here = where(spec.get("cwd"), cwd, workdir)
    if here is None:
        return (f"the call runs in {cwd!r}, not where the session's directory and its workdir "
                f"{workdir!r} make")
    return _decide(spec, "Bash", {"command": cmd}, here)


def approve_changes(spec: Mapping[str, Any], changes: Any, cwd: str) -> str | None:
    """Gate 2 for a patch: every path it adds, updates, deletes or moves to, as a write"""
    if not isinstance(changes, list) or not changes:
        return "a patch whose changes were not reported"
    for c in changes:
        if not isinstance(c, dict):
            return f"a patch change that is not an object: {c!r}"
        odd = sorted(set(c) - CHANGE_KEYS)
        if odd:
            return f"a patch change with fields the cluster does not read: {', '.join(odd)}"
        kind = c.get("kind")
        if not isinstance(kind, dict):
            return f"a patch change without a kind: {kind!r}"
        odd_k = sorted(set(kind) - CHANGE_KIND_KEYS)
        if odd_k or kind.get("type") not in CHANGE_KINDS:
            return f"a patch change kind the cluster does not read: {kind!r}"
        paths: list[Any] = [c.get("path")]
        if kind.get("move_path") is not None:
            if kind.get("type") != "update":
                return f"a {kind.get('type')} patch change with move_path"
            paths.append(kind["move_path"])
        for p in paths:
            if not isinstance(p, str) or "\0" in p or not os.path.isabs(p):
                return f"a patch change whose path is not absolute: {p!r}"
            why = _decide(spec, "Write", {"file_path": p, "content": ""}, cwd)
            if why is not None:
                return why
    return None


#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the hooks then allow nothing (`hook.complete`)
END_OF_MODULE = True
