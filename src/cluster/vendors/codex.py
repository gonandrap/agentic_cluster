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

import json
import os
import re
import stat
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


def write_home(home: Path, spec: Mapping[str, Any], hooks: str) -> None:
    """The session's CODEX_HOME: the login linked to the user's (never copied), the catalog
    from the user's `models_cache.json` with every model direct, config and hooks.
    `codex_catalog_missing` when the user's Codex has no catalog (run `codex` once)"""
    users = user_codex(spec)
    try:
        cache = json.loads((users / MODELS_CACHE).read_text())
        models = [{**m, "tool_mode": DIRECT} for m in cache["models"] if isinstance(m, dict)]
        if not models:
            raise ValueError("no model")
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise holder.HolderError("codex_catalog_missing", f"{users / MODELS_CACHE}: {e}; "
                                 "run `codex` once so it writes its model catalog") from None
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
    (no `BASH_ENV`, `ENV`, CLUSTER_*, ...), with the `harness.SHELL_VARS` the guard expands
    for the session (`shell_vars`: the launch's guard inputs, zsh's empty startup directory)
    and no other, the session's identity (what the `cluster` verbs a session runs see), and
    its CODEX_HOME (which the tool shell does not get: `POLICY_EXCLUDE`)"""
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
    return env


def guard_env(cluster_home: str, session: str, role: str, branch: str, user_home: str,
              guard: Mapping[str, str], d: str | Path | None) -> dict[str, str]:
    """What the guard decides by for a Codex session: its guard inputs, its identity, its
    vendor (`CLUSTER_VENDOR`: the facts of its shell) and its shell's variables"""
    return {**harness.guard_inputs(guard),
            **holder.identity_env(cluster_home, session, role, branch, user_home),
            "CLUSTER_VENDOR": VENDOR, **shell_vars(guard, d)}


#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the hooks then allow nothing (`hook.complete`)
END_OF_MODULE = True
