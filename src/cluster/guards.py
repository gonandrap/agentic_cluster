"""The PreToolUse guard (design 3.7, 6): what a cluster session may not do, decided from the tool
call and the hook's own environment, before any database is touched.

Refused, for every tool call of every cluster session (subagents included):

- `git push` except by a worker or integrator, to the remote named `origin`, naming its own
  `CLUSTER_BRANCH` as the destination in so many words: `<b>`, `HEAD:<b>`,
  `HEAD:refs/heads/<b>`, `+<b>`. A bare `git push`, `git push origin`, `git push origin HEAD`
  or `@` is refused (the destination would come from HEAD, `push.default`, an upstream or
  `remote.origin.push`, which the same line can change: `git switch -C main && git push
  origin HEAD`), as is a refspec holding any expansion (`HEAD:$B`), `--all`, `--mirror`,
  `--branches`, `--tags`, `--delete`/`-d`, `--prune`, a `:ref` deletion, a wildcard, a URL or
  path as the destination, `--repo` other than origin, `--receive-pack`/`--exec`. The default
  branch is refused because it is not the session's own branch; the check compares exact
  refs. `git send-pack`, `http-push`, `receive-pack`, `git clone`, `git worktree add|move|
  repair`, `git remote add|set-url|rename`, `git filter-branch`, `git credential*`, and
  `git update-ref` / `symbolic-ref` / `branch -f|-m|-c` on any ref but the session's own are
  refused; the lead and the reviewer run only git's reads (`status`, `log`, `diff`, `show`,
  `fetch`, listings...).
- `--no-verify` anywhere, and any unambiguous abbreviation of it.
- Git configuration: `git -c` and `--config-env` take only an allowlist of harmless keys
  (`user.name`, `user.email`, `color.*`, `advice.*`, `core.quotepath`, `log.*`...); `git
  config` writes nothing in any scope (reads stay allowed). A session needs no configuration
  change, and every key that runs a command (`core.pager`, `core.fsmonitor`, `core.editor`,
  `diff.external`, `filter.*`, `alias.*`, `credential.*`, `url.*`, `include*`, `remote.*`...)
  is out. The value of an exec-style option (`difftool -x`, `rebase -x`, `grep -O`,
  `send-email --*-cmd`, `bisect run`, `submodule foreach`) is checked as a command;
  `--upload-pack` / `--exec` on fetch, pull, ls-remote and archive is refused. The
  environment: `GIT_CONFIG_*`, `GIT_DIR`, `GIT_WORK_TREE`, `GIT_SSH*`, `GIT_EXEC_PATH`,
  `GIT_TEMPLATE_DIR` may not be set; any other assignment value that reads as a command
  (`EDITOR='git push ...'`) is checked as one.
- `gh pr merge`; `gh pr create` whose `--base` is not `cluster/<cluster_id>` (no `--base` is
  the default branch); `gh pr edit --base` to anything else; `gh api` unless a read (no
  fields, no `--input`, GET only, no `graphql`, no method-override header); `gh alias
  set|import`; `gh repo edit|delete|rename|archive|sync`; `gh workflow run|enable|disable`;
  `gh secret|variable set|delete`; `gh release create|edit|delete|upload`; `gh auth token`,
  `gh auth status -t`, `gh auth git-credential`. `curl`, `wget`, `http` and `xh` writing to
  `api.github.com` / `uploads.github.com` (a method other than GET, or data).
- An MCP tool whose name matches merge, push, update_ref, delete_ref, create_ref,
  create_or_update_file, delete_file or protection; an MCP call whose `base` is not the cluster
  branch, or whose `branch` / `ref` / `head` is not the session's own on a tool that is not a
  read; an MCP call naming a guarded path.
- Writes, through Edit/Write/MultiEdit/NotebookEdit or Bash (a redirection, `tee`, `cp`, `mv`,
  `rm`, `ln`, `sed -i`, `dd of=`, `chmod`...): anywhere outside the session's write area,
  which is a worker's or integrator's own worktree plus `/tmp`-like directories (the lead and
  the reviewer: only those). Inside it, `.git` and everything under it, `.claude` itself,
  `.claude/settings*`, `.claude/agents/cluster-*` and `.mcp.json`. Named for the reader: the
  home's Claude configuration (`~/.claude.json`, `~/.claude/**`) and git's global
  configuration (`~/.gitconfig`, `~/.config/git/**`, `$XDG_CONFIG_HOME/git/**`,
  `/etc/gitconfig`). The other coding CLIs' configuration, whatever the order's vendor:
  `.codex`, agy's four customization roots (`.agents`, `.agent`, `_agents`, `_agent`) and
  `AGENTS.override.md` anywhere. Paths resolve against the working directory
  the line has reached by `cd` (options skipped; CDPATH, `-` or an expansion make it
  unknown), through symlinks on disk; an `ln` (or `cp -s|-l`) whose source is guarded is
  refused, since the link would be. A write whose target holds an unknown expansion, or a
  relative one after an unknown `cd`, is refused when the line names a guarded name.
- Git as a writer: the pathspecs of `git mv`, `checkout`, `restore` and `rm` (not `--cached`)
  are write targets; `git apply` / `am` and `patch` on a line naming a guarded path are
  refused; `git update-index`, `read-tree`, `checkout-index`, `hash-object -w`, `--git-dir`
  and `--work-tree` are refused outright.
- Aliases: sessions define none (`alias x=...`, `shopt -s expand_aliases`).
- Generated code: a shell, `source` or `.` reading a pipe, or `eval` / `bash -c` / a program
  word fed by a substitution, runs only what literal printers produce (`echo`, `printf`, `cat`
  of a here-document), decoded (`\\x67`, octal, `\\u`) and checked as commands; anything
  else (`base64 -d | sh`, `rev`, `tr`, `"$(<file)"`) is refused.
- Reads: the transcripts directories (`~/.claude/projects`, `$CLAUDE_CONFIG_DIR/projects`;
  each Codex home's `sessions` and `archived_sessions`; this cluster's session host
  directories), with any tool; a recursive reader (`grep -r`, `rg`, `find`, `tar`, `cp -r`,
  `zip`, `rsync`...) aimed at one or any directory above it; credentials (`~/.config/gh`,
  `~/.git-credentials`, `~/.config/git/credentials`, `~/.netrc`, `~/.ssh`, each Codex home's
  `auth.json`, Gemini's logins, each Claude dir's `.credentials.json`, any
  `mcp-oauth-tokens.json`, a `.env` in a Claude dir or CLI home), also through a link, by
  real path; anything in `$CLUSTER_HOME` outside the
  session's own area (a worker's or integrator's worktree, the lead's clone, the reviewer's
  clone and worktrees) and the pinned hooks. The project's `.claude/settings.json` and
  `.git/config` may be read.
- The other CLIs' homes, whatever the order's vendor (`vendor_home`): `~/.codex`, `~/.gemini`,
  the user's Codex home the hook command names (`--vendor-home`), the `$CODEX_HOME` of the
  hook's own environment (an addition; one at or above the session's own places, as the hook
  command names them, never the cwd the payload reports, is left out, its logins still
  guarded), each with its real path: never read or written, by any tool (the CLIs read their
  own homes without the tools; no file is allowed yet). Transcripts and logins in them are
  reported by their own rules first. A shell word expanding `$CODEX_HOME` (the session's own
  home, `${CODEX_HOME...}`, a substitution naming it), and interpreter code naming
  `CODEX_HOME`, are refused as the home is.
- Globs: a glob is refused when it matches a guarded probe path, when it can reach a guarded
  root (transcripts, any cluster's host directories, a login, a CLI home), from its literal
  prefix or that prefix's real path, or when one of its matches on disk is guarded or links
  to a login, a CLI home or the transcripts.
- Budgets (one constants block): one call's checks have a deadline, globs a number of entries
  listed and of wildcard components, real paths a count, the mention scan a size; a `**`
  outside the session's own tree, or a glob listing an automount root (`/home`, `/net`,
  `/Volumes`), is not walked. Over any of them the call is refused (`over_budget`): a hook
  that times out fails open on some CLIs.
- `apply_patch` / `applypatch` run as a program in any position (`xargs apply_patch`, `sh -c
  'apply_patch ...'`, `$(which apply_patch)`, interpreter code), for every vendor: the Codex
  adapter turns the plain tool call into Write/Edit before the guard. Reported last, so a
  more precise refusal on the line is named first.
- `jarvis` and `claude` (anything but `--version`/`--help`; also a binary under
  `claude/versions/`, `@anthropic-ai/claude-code`), `codex` and `agy` likewise (also
  `@openai/codex`), `python -m jarvis|cluster`. Interpreter code naming `claude`, `codex` or
  `agy` as a word (not `import codex`, not an attribute) is refused as running it.
- Role rules: the lead and the reviewer edit nothing; only workers and integrators push; a
  `cluster` command must be one simple command whose verb the role may call (2.2).

How a command is read: `hook_shell` splits the line (operators, subshells, quoting,
substitutions, here-documents); every nested command is checked in turn. A program the guard
knows (`git`, `gh`, a shell, an interpreter, a wrapper such as `env`, `sudo`, `xargs`,
`find -exec`, `eval`) is read by its own rules. Any other program is checked for the commands
it may run: every later word whose basename is git, gh, claude, jarvis, cluster, a `git-*`
binary or `send-pack` is checked as a command from there (`uv run git push`, `strace git
push`, `ssh host git push`), and every argument holding spaces or operators is parsed as a
command line (`tmux new '...'`, `script -qc '...'`, `parallel ::: '...'`), unless the program
only prints or reads data (`echo`, `cat`, `grep`...). A shell or `source` reading its script
from stdin, `-`, `/dev/stdin`, `/dev/fd/*`, a here-document, a here-string or a process
substitution has that text checked as commands. A program word holding an expansion is checked
with the expansion removed, and refused if the line mentions push, merge, a ref write or a
guarded target, or if its arguments would be refused to git or gh. A variable the line may
set in a way the lexer cannot follow (a loop, `read`, `export`, `declare`, a second
assignment, any assignment to a `CLUSTER_*` or `HOME` name) is unknown. Text that cannot
be split as commands (an interpreter's `-c` code or here-document, a pipe into a shell, an
unparseable line) is refused when it mentions a guarded target.

What this cannot stop (design 6), and does not pretend to: a script file, Makefile, test or
package script that pushes or merges (`bash push.sh`, `make release`, `npm test`), since only
the command line is read, not the files it runs; a git or gh alias already in the user's global
configuration; a value built in one tool call and used in another (a file written now, run
later); a write target or `cd` built from an expansion on a line that names no guarded name;
an extraction into the working directory (`unzip`, `python -m zipfile`) or a program's own
output file; a patch file's content (`git apply p.diff` on a line that names no guarded
path); a token already in the environment (`$GH_TOKEN`) used by Python or curl; anything a
program decides at run time; a guarded name built from pieces (`'.co'+'dex'`) or a variable
read indirectly (`${!name}`, `printenv CODEX_HOME | xargs ...`); a guarded file reached by
zsh's `**` through a link below the first level.
A bare `auth.json` in interpreter code is not a login (any project may have one): only beside
a Codex home's name or path.
Interpreter code fed from a here-document that only mentions `git push` as text is refused
anyway: the guard cannot tell data from code there. A session can forge a
`verb_calls` row from Python, since the store is writable by the user it runs as: a row is
evidence, not proof (the supervisor cross-checks the role at spawn). A workflow file committed
to the integration branch runs in hosted CI with the repository's secrets. The pre-push hooks,
the supervisor as sole merger and (where the plan allows) a ruleset on `main` are the other
layers.
"""

import dataclasses
import functools
import os
import posixpath
import re
import sys
import time
import unicodedata
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from . import roleverbs
from .ghcmd import CI_SKIP
from .hook_shell import (
    OPAQUE,
    WRITE_REDIRECTS,
    ZSH_DOLLAR,
    Command,
    ParseError,
    Word,
    ZshSyntax,
    assignment,
    parse,
    substitutions,
    unstable_names,
)
from .hook_shell import expand_braces as _braces

ROLES = ("lead", "worker", "reviewer", "integrator")
PUSHERS = ("worker", "integrator")
READ_ONLY_ROLES = ("lead", "reviewer")

#: Who may call which `cluster` verb from a session (2.2): one table, shared with the verbs
ROLE_VERBS: dict[str, frozenset[str]] = roleverbs.ROLE_VERBS
#: Client reads (2.1) a session may also run, unrecorded: the lead reads its order through
#: `cluster status --order` (lead.md)
SESSION_READS = frozenset({"status"})
#: Verbs whose call PreToolUse records in `verb_calls` (the verb takes identity from it): all
RECORDED_VERBS = frozenset(roleverbs.VERB_ROLES)

#: Said with a CLI-name refusal (D80)
_CLI_HINT = (": in code the guard cannot read, the name counts wherever it stands; put such "
             "code in a file")
#: Every rule the guard refuses by, as `guard_refused.rule` carries it
RULES: dict[str, str] = {
    "malformed": "the tool call is not what the hook expects",
    "push_role": "only a worker or integrator pushes",
    "push_other_branch": "a session pushes only its own branch",
    "push_needs_refspec": "a push must name its destination branch",
    "push_delete": "deleting a remote ref",
    "push_all": "--all, --mirror, --branches, --tags or --prune",
    "push_unreadable": "a push whose arguments the guard cannot read",
    "push_plumbing": "git send-pack / http-push / --receive-pack / --exec run no pre-push hook",
    "push_remote": "a session pushes only to the remote named origin",
    "git_ref_write": "a ref write outside the session's own branch",
    "git_clone": "git clone",
    "git_worktree": "only the supervisor makes worktrees",
    "git_remote": "git remote add / set-url / rename",
    "no_verify": "--no-verify skips the hooks",
    "ci_skip": "a commit or push message with a CI-skip marker ([skip ci], skip-checks: true, "
               "...): the required checks would never run; leave the marker out",
    "git_config_override": "a git config key outside the allowlist",
    "git_config_write": "sessions change no git configuration",
    "git_config_edit": "git config --edit",
    "git_global_config": "git's global or system configuration",
    "git_env": "GIT_CONFIG_*, GIT_DIR, GIT_SSH* or GIT_EXEC_PATH in the environment",
    "gh_pr_merge": "only the supervisor merges",
    "gh_pr_base": "a PR's base must be the cluster branch",
    "gh_api_write": "GitHub's API is read-only here",
    "gh_alias": "gh aliases",
    "gh_repo_admin": "repository settings, workflows, secrets or releases",
    "gh_unreadable": "a gh command the guard cannot read",
    "credentials": "tokens and credentials",
    "mcp_write": "an MCP tool that pushes, merges or writes refs or files",
    "claude_settings": ".claude/settings*",
    "claude_config": "Claude's configuration (~/.claude, .claude/agents/cluster-*, .mcp.json)",
    "git_config": ".git/config",
    "git_hooks": ".git/hooks",
    "git_dir": "writing inside .git",
    "pinned_hooks": "the cluster's pinned hooks",
    "cluster_home": "the cluster home outside the session's own area",
    "write_outside": "a write outside the session's worktree and /tmp",
    "path_unreadable": "a write whose target the guard cannot read, on a line naming a "
                       "guarded path",
    "transcripts": "the transcripts directory",
    "jarvis": "the cluster never calls jarvis",
    "claude_child": "an unharnessed claude session" + _CLI_HINT,
    "vendor_config": "a coding CLI's configuration (.codex, .agents, .agent, _agents, _agent,"
                     " AGENTS.override.md)",
    "vendor_home": "a coding CLI's home (~/.codex, ~/.gemini, $CODEX_HOME): never read or "
                   "written",
    "vendor_child": "an unharnessed codex or agy session" + _CLI_HINT,
    "apply_patch_shell": "apply_patch through a shell: call the apply_patch tool plainly, as "
                         "`apply_patch` with the patch as its only argument",
    "program_unreadable": "a program the guard cannot read, on a line naming a guarded action",
    "role_no_edit": "this role edits nothing",
    "alias": "sessions define no aliases",
    "generated_code": "a shell or eval running code that is not literal text",
    "git_index_write": "git index and object plumbing (update-index, read-tree, "
                       "checkout-index, hash-object -w)",
    "role_no_pr_write": "this role opens, edits and reviews no PRs",
    "cluster_not_simple": "a cluster command must be one simple command",
    "cluster_role": "this role may not call that verb",
    "git_unreadable": "a git command the guard cannot read",
    "too_deep": "nested too deeply to check",
    "over_budget": "a call the guard cannot check within its time and size budgets",
    "cwd_outside": "a shell command run outside the session's own tree",
    "zsh_syntax": "a construct zsh reads differently from POSIX sh (a parameter flag such as "
                  "${(e)...}, =prog, a glob qualifier, >!, setopt, zmodload...): write plain "
                  "POSIX sh",
    # recorded by PostToolUse, never a refusal
    "hooks_path_changed": "the clone's core.hooksPath no longer names the pinned hooks",
}


class IdentityError(ValueError):
    """The hook's environment does not name a cluster session"""


@dataclass(frozen=True)
class Refusal:
    rule: str
    detail: str = ""

    @property
    def reason(self) -> str:
        text = RULES.get(self.rule, self.rule)
        if self.rule == "push_needs_refspec" and self.detail:
            return f"{text}, like this: {self.detail}"
        return f"{text} ({self.detail})" if self.detail else text


@dataclass(frozen=True)
class Decision:
    refusal: Refusal | None = None
    #: A session verb (2.2) the Bash call runs: PreToolUse records it before allowing
    verb: str | None = None


TMP_ROOTS = ("/tmp", "/var/tmp", "/dev/shm")
_DEVICES = ("/dev/null", "/dev/stdout", "/dev/stderr", "/dev/tty", "/dev/zero", "/dev/fd",
            "/proc/self/fd")
_SYSTEM = ("/usr", "/bin", "/sbin", "/lib", "/lib64", "/opt", "/nix", "/snap")


@dataclass(frozen=True)
class Context:
    role: str
    session: str
    branch: str
    cluster_home: str
    home: str
    cwd: str
    cluster_id: str
    task_id: str | None
    own: tuple[str, ...]          # where the session may read in the cluster home
    transcripts: tuple[str, ...]
    write_area: tuple[str, ...] = TMP_ROOTS
    claude_dirs: tuple[str, ...] = ()
    git_config_dirs: tuple[str, ...] = ()
    cdpath: bool = False
    #: The other CLIs' homes (`~/.codex`, `~/.gemini`, the named Codex home), guarded as
    #: `claude_dirs` are; `codex_homes` also hold a login (`auth.json`)
    vendor_homes: tuple[str, ...] = ()
    codex_homes: tuple[str, ...] = ()
    #: Every Gemini home, unfiltered: its logins are refused even when `vendor_homes` leaves
    #: the home out (as `codex_homes` keep theirs)
    gemini_homes: tuple[str, ...] = ()
    #: (real path, path as named) of the session's places whose real path differs (`/tmp` is
    #: `/private/tmp` on macOS): a real path is read back in the names the rules use
    real_roots: tuple[tuple[str, str], ...] = ()

    @property
    def variables(self) -> dict[str, str]:
        return {"HOME": self.home, "CLUSTER_HOME": self.cluster_home, "PWD": self.cwd,
                "CLUSTER_BRANCH": self.branch, "CLUSTER_ROLE": self.role,
                "CLUSTER_SESSION": self.session}


def _norm(path: str) -> str:
    p = posixpath.normpath(path)
    return "/" + p.lstrip("/") if p.startswith("//") else p


def _fold(text: str) -> str:
    """A name as a case-insensitive, normalising volume compares it (macOS: APFS and HFS+
    take `.Claude`, `.GIT` and an NFD spelling for `.claude`, `.git` and the NFC one). Folded
    on every platform: on a case-sensitive one this only refuses more (D72)"""
    return unicodedata.normalize("NFC", text).casefold()


@functools.lru_cache(maxsize=64)
def _folded(ctx: "Context") -> "Context":
    """`ctx` with every path folded (`_fold`)"""
    def f(v: Any) -> Any:
        if isinstance(v, str):
            return _fold(v)
        if isinstance(v, tuple):
            return tuple(_fold(x) if isinstance(x, str) else x for x in v)
        return v
    return dataclasses.replace(ctx, **{k.name: f(getattr(ctx, k.name))
                                      for k in dataclasses.fields(ctx)
                                      if k.name not in ("role", "session", "branch",
                                                        "cluster_id", "task_id")})


def context(env: Mapping[str, str], cwd: Any = None) -> Context:
    """The session's identity from the hook's environment (CLUSTER_* come from the settings
    file, 3.6); IdentityError when it does not name a cluster session"""
    role = env.get("CLUSTER_ROLE", "")
    session = env.get("CLUSTER_SESSION", "")
    branch = env.get("CLUSTER_BRANCH", "")
    home_dir = env.get("CLUSTER_HOME", "")
    if role not in ROLES or not session or not branch or not home_dir.startswith("/"):
        raise IdentityError("no cluster identity in the hook environment")
    parts = branch.split("/")
    if role in PUSHERS:
        if len(parts) != 3 or parts[0] != "work" or not all(parts):
            raise IdentityError(f"a {role} runs on work/<cluster>/<task>, not {branch!r}")
        # a reopened task's branch is `<task>-r<n>` (design 3.11); its worktree is the task's
        cluster_id, task_id = parts[1], re.sub(r"-r[0-9]+$", "", parts[2])
    else:
        if len(parts) < 2 or parts[0] not in ("cluster", "work") or not all(parts):
            raise IdentityError(f"no cluster id in {branch!r}")
        cluster_id, task_id = parts[1], None
    ch = _norm(home_dir)
    base = f"{ch}/clusters/{cluster_id}"
    if role in PUSHERS:
        own: tuple[str, ...] = (f"{base}/wt/{task_id}",)
        write_area = (own[0], *TMP_ROOTS)
    elif role == "lead":
        own = (f"{base}/clone",)
        write_area = TMP_ROOTS
    else:
        own = (f"{base}/clone", f"{base}/wt")
        write_area = TMP_ROOTS
    # the user's home and Claude's config dir come from the hook command line (compose:
    # `--user-home`, `--config-dir`); what the process inherited only adds guarded dirs
    inherited = _norm(env.get("HOME") or os.path.expanduser("~"))
    given_home = env.get("CLUSTER_USER_HOME", "")
    user_home = _norm(given_home) if given_home.startswith("/") else inherited
    homes = list(dict.fromkeys([user_home, inherited]))
    claude_dirs = [f"{h}/.claude" for h in homes]
    for key in ("CLUSTER_CONFIG_DIR", "CLAUDE_CONFIG_DIR"):
        if env.get(key, "").startswith("/"):
            claude_dirs.append(_norm(env[key]))
    git_dirs = [f"{h}/.config/git" for h in homes]
    if env.get("XDG_CONFIG_HOME", "").startswith("/"):
        git_dirs.append(_norm(env["XDG_CONFIG_HOME"]) + "/git")
    # TMPDIR (macOS: /var/folders/.../T) is a write area as /tmp is, when it is the user's
    # own private directory (not a link, owned by the user, writable by no one else) and
    # lies neither at nor above the session's places nor in the cluster home
    tmp_roots: list[str] = list(TMP_ROOTS)
    tmpdir = env.get("TMPDIR", "")
    if tmpdir.startswith("/") and _norm(tmpdir) != "/":
        t = _norm(tmpdir)
        if not any(_under(a, t) for a in (user_home, ch, *own)) and not _under(t, ch) and (
                _private_dir(t)):
            tmp_roots.append(t)
    write_area = (*write_area[:len(write_area) - len(TMP_ROOTS)], *tmp_roots)
    here = _norm(cwd) if isinstance(cwd, str) and cwd.startswith("/") else own[0]
    # the other CLIs' homes: under each home, and the Codex home the hook command names
    # (`--vendor-home`: the user's `$CODEX_HOME` as compose resolved it), with its real path
    codex_homes = [f"{h}/.codex" for h in homes]
    if env.get("CLUSTER_VENDOR_HOME", "").startswith("/"):
        named = _norm(env["CLUSTER_VENDOR_HOME"])
        codex_homes += [named, _norm(os.path.realpath(named))]
    # a home at or above the session's own places would refuse everything: it keeps only its
    # login and transcripts. The places are the trusted ones (the hook command's identity),
    # never the payload's cwd, which the session reports. The hook's own `$CODEX_HOME` only
    # adds (a Codex session's is its host directory, already guarded; one at or above the
    # session's places is ignored)
    anchors = (user_home, ch, *own)

    def above(d: str) -> bool:
        return any(_under(a, d) for a in anchors)

    if env.get("CODEX_HOME", "").startswith("/"):
        given = _norm(env["CODEX_HOME"])
        codex_homes += [d for d in (given, _norm(os.path.realpath(given)))
                        if not above(d) and not _under(d, ch)]
    codex_homes = list(dict.fromkeys(codex_homes))
    gemini_homes = [f"{h}/.gemini" for h in homes]
    vendor_homes = [d for d in (*codex_homes, *gemini_homes) if not above(d)]
    transcripts = [d + "/projects" for d in claude_dirs]
    transcripts += [f"{d}/{s}" for d in codex_homes for s in CODEX_TRANSCRIPTS]
    transcripts += [f"{h}/.gemini/{s}" for h in homes for s in GEMINI_TRANSCRIPTS]
    # every session host's directory (transcript, state, CODEX_HOME), of every cluster
    transcripts.append(f"{ch}.hosts")
    guarded = [*transcripts, *codex_homes, *gemini_homes, *claude_dirs, *git_dirs,
               *(f"{h}/{n}" for h in homes for n in (".ssh", ".config/gh", ".git-credentials",
                                                      ".netrc"))]
    real_roots = _real_roots(ch, [*own, *write_area], guarded)
    # the directory the command really runs in (a link in the tree to another task's
    # worktree is that worktree, G5), named as the rules name it
    here = _mapped(_place_realpath(here), real_roots)
    return Context(
        role=role, session=session, branch=branch, cluster_home=ch, home=user_home, cwd=here,
        cluster_id=cluster_id, task_id=task_id, own=own,
        transcripts=tuple(dict.fromkeys(transcripts)),
        write_area=write_area, claude_dirs=tuple(dict.fromkeys(claude_dirs)),
        git_config_dirs=tuple(dict.fromkeys(git_dirs)), cdpath=bool(env.get("CDPATH")),
        vendor_homes=tuple(dict.fromkeys(vendor_homes)), codex_homes=tuple(codex_homes),
        gemini_homes=tuple(gemini_homes), real_roots=real_roots)


@functools.lru_cache(maxsize=1024)
def _place_realpath(p: str) -> str:
    """The real path of one of the session's places or guarded places, once per process (a
    hook is one process per tool call)"""
    return os.path.realpath(p)


def _private_dir(path: str) -> bool:
    """A directory that is no link, is the user's, and only the user may write"""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    import stat

    return (stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid()
            and not st.st_mode & 0o022)


def _real_roots(ch: str, places: Iterable[str], guarded: Iterable[str]
                ) -> tuple[tuple[str, str], ...]:
    """(real path, name) of the cluster home and of the write areas outside it whose real
    path differs. Never a place inside the cluster home (the cluster home's own pair names
    those consistently: a task's tree made a link to another's maps to the other's name),
    and never one whose real path is at, under or above a guarded place: a real path is only
    renamed, never laundered into an allowed name (G5)"""
    marks = set()
    auto = automount_roots()
    for g in guarded:
        marks.add(_norm(g))
        if not any(_under(g, a) for a in auto):  # no lookup that can wake an automounter
            marks.add(_place_realpath(g))
    out = []
    for t in dict.fromkeys([ch, f"{ch}.hosts", *places]):
        if t != ch and t != f"{ch}.hosts" and _under(t, ch):
            continue
        r = _place_realpath(t)
        if r == t or any(_under(r, m) or _under(m, r) for m in marks):
            continue
        out.append((r, t))
    return tuple(sorted(out, key=lambda x: -len(x[0])))


def _mapped(real: str, real_roots: tuple[tuple[str, str], ...]) -> str:
    """A real path under one of the session's places, named as the place is named"""
    for r, t in real_roots:
        if _under(real, r):
            return t + real[len(r):]
    return real


def _physical(raw: str, ctx: "Context") -> str:
    """Where `raw` really is: its real path with `..` applied physically (after a link, `..`
    is the link target's parent, as the kernel takes it), named in the rules' names (G5)"""
    return _mapped(_realpath(raw), ctx.real_roots)


def _physical_rule(raw: str, ctx: "Context", write: bool) -> str | None:
    """The rule `raw`'s real path breaks, read both as named (`_mapped`) and as it is: the
    renamed form never stands alone in the decision (only "outside the write area" is left
    to the renamed form, which is what the renaming is for)"""
    real = _realpath(raw)
    named = _mapped(real, ctx.real_roots)
    rule = path_rule(named, ctx, write)
    if rule is None and named != real:
        rule = path_rule(real, ctx, write)
        if rule in ("write_outside", "role_no_edit"):
            rule = None
    return rule


@functools.lru_cache(maxsize=4096)
def _read_physical_rule(raw: str, ctx: "Context") -> str | None:
    """`_physical_rule` for a read, once per path per process (a lookup can cost a mount)"""
    return _physical_rule(raw, ctx, write=False)


# -- paths


def _under(p: str, root: str) -> bool:
    if p == root or p.startswith(root.rstrip("/") + "/"):
        return True
    if p.isascii() and root.isascii() and p == p.lower() and root == root.lower():
        return False  # already folded: nothing more to compare
    p, root = _fold(p), _fold(root)
    return p == root or p.startswith(root.rstrip("/") + "/")


def command_cwd_refusal(ctx: Context) -> "Refusal | None":
    """A shell command whose own working directory (`ctx.cwd`, as a CLI that reports it per
    call gives it) lies outside the session's own places and its write area: refused"""
    if any(_under(ctx.cwd, a) for a in ctx.own) or _in_write_area(ctx.cwd, ctx):
        return None
    return Refusal("cwd_outside", ctx.cwd)


def _in_write_area(p: str, ctx: Context) -> bool:
    """`p` lies in the session's write area. A temporary root never covers the cluster home
    or its hosts' directories (a cluster home made under `/tmp`): there only a place of the
    write area inside them counts (a pusher's own tree)"""
    kept = (ctx.cluster_home, ctx.cluster_home + ".hosts")
    inside = any(_under(p, k) for k in kept)
    return any(_under(p, a) and (not inside or any(_under(a, k) for k in kept))
               for a in ctx.write_area)


def _credentials(p: str, ctx: Context) -> bool:
    p, ctx = _fold(p), _folded(ctx)
    h = ctx.home
    name = p.rsplit("/", 1)[-1]
    return (_under(p, f"{h}/.config/gh") or _under(p, f"{h}/.ssh") or p in (
        f"{h}/.git-credentials", f"{h}/.netrc")
        or name in LOGIN_FILES
        or any(_under(p, d + "/credentials") for d in ctx.git_config_dirs)
        or any(p == d + "/auth.json" for d in ctx.codex_homes)
        or any(p == d + "/.credentials.json" for d in ctx.claude_dirs)
        or ((name == ".env" or name.startswith(".env.")) and any(
            _under(p, d) for d in (*ctx.claude_dirs, *ctx.codex_homes, *ctx.gemini_homes,
                                   *ctx.vendor_homes)))
        or any(_gemini_login(p, d) for d in ctx.gemini_homes))


def _login_files(ctx: Context) -> list[str]:
    """The fixed login paths (a glob is tested against them)"""
    h = ctx.home
    return [f"{h}/.config/gh", f"{h}/.ssh", f"{h}/.git-credentials", f"{h}/.netrc",
            *(d + "/credentials" for d in ctx.git_config_dirs),
            *(d + "/auth.json" for d in ctx.codex_homes),
            *(d + "/.credentials.json" for d in ctx.claude_dirs),
            *(f"{d}/{n}" for d in ctx.gemini_homes for n in GEMINI_LOGINS)]


def _gemini_login(p: str, gemini: str) -> bool:
    if p in tuple(f"{gemini}/{n}" for n in GEMINI_LOGINS):
        return True
    agy = f"{gemini}/{GEMINI_AGY}"
    return _under(p, agy) and p != agy and bool(_LOGIN_NAME.search(p.rsplit("/", 1)[-1]))


#: Other coding CLIs' per-tree configuration (a directory: any component; a file: the last)
#: (docs/vendors.md 3.3); their homes are `Context.vendor_homes`
#: agy loads hooks.json, mcp_config.json, rules, skills, plugins and agents from four
#: in-tree roots (real agy 1.5.26 ran a hook from each of them for one call)
AGY_ROOTS = (".agents", ".agent", "_agents", "_agent")
VENDOR_DIRS = frozenset({".codex", *AGY_ROOTS})
VENDOR_FILES = frozenset({"AGENTS.override.md", "agents.override.md"})
#: A Codex home's transcripts and logs (guarded as `~/.claude/projects`)
CODEX_TRANSCRIPTS = ("sessions", "archived_sessions", "history.jsonl", "log")
#: Under `~/.gemini`: transcripts and logs; logins; and `agy`'s own directory, where a file
#: whose name says credential or token is a login too
GEMINI_TRANSCRIPTS = ("tmp", "antigravity-cli/conversations", "antigravity-cli/brain",
                      "antigravity-cli/log")
GEMINI_LOGINS = ("oauth_creds.json", "google_accounts.json")
GEMINI_AGY = "antigravity-cli"
_LOGIN_NAME = re.compile(r"cred|token|oauth|auth|account|secret|session_key|api_?key", re.I)
#: Coding CLIs a session never runs as a child (`claude` has its own rule)
VENDOR_CHILDREN = frozenset({"codex", "agy"})
#: A login wherever it lies (Claude's MCP OAuth tokens)
LOGIN_FILES = frozenset({"mcp-oauth-tokens.json"})
#: Codex's patch tool: a tool call, never a program a shell runs (the Codex adapter turns
#: the plain call into Write/Edit before the guard)
APPLY_PATCH = frozenset({"apply_patch", "applypatch"})


#: Rules that refuse a read (the rest refuse only writes, or are the cluster home's)
READ_GUARDED = frozenset({"transcripts", "credentials", "vendor_home"})


# -- budgets: hook-time work driven by what the session wrote is bounded; over a budget the
# call is refused (`over_budget`), never allowed: a hook that times out fails open on Codex

#: Wall-clock seconds for one tool call's checks, checked between steps (cooperative): far
#: below the hook timeouts (Codex: 600), above a slow mount's lookups
CHECK_DEADLINE_S = 5.0
#: The hard deadline of one pre-tool `cluster hook` run, decision and store access included:
#: a timer outside every blocking call (`hook.main`) refuses the call when it fires, so a
#: lookup that never returns (a hung network mount) cannot outlast the CLI's hook timeout
HOOK_DEADLINE_S = 8.0
#: Directory entries a glob's expansion may visit, over all globs of one call
MAX_GLOB_ENTRIES = 20_000
#: Wildcard path components in one glob
MAX_GLOB_WILDCARDS = 4
#: Real paths resolved for one call (each may touch the disk, a mount or the network)
MAX_REALPATHS = 4096
#: Characters of text the mention scan reads (interpreter code, unparseable lines)
MAX_SCAN = 1_000_000


def _automount_roots() -> tuple[str, ...]:
    """Directories, and all below them, a glob never lists, where they really are automount
    points: macOS's `/net` and its autofs home (`/home` when it resolves there). Elsewhere
    none: on Linux `/home` is an ordinary directory (and `/Volumes/<remote>` is not knowable
    anywhere: the hard deadline covers what no list can)"""
    if sys.platform != "darwin":
        return ()
    roots = ["/net", "/System/Volumes/Data/home"]
    if os.path.realpath("/home") == "/System/Volumes/Data/home":
        roots.append("/home")
    return tuple(roots)


#: Computed on first use, inside the hook's armed deadline (`automount_roots`); a test may set it
AUTOMOUNT_ROOTS: tuple[str, ...] | None = None


def automount_roots() -> tuple[str, ...]:
    global AUTOMOUNT_ROOTS
    if AUTOMOUNT_ROOTS is None:
        AUTOMOUNT_ROOTS = _automount_roots()
    return AUTOMOUNT_ROOTS


class OverBudget(Exception):
    """A check would cost more than its budget"""


class _Budget:
    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.deadline = time.monotonic() + CHECK_DEADLINE_S
        self.entries = 0
        self.realpaths = 0

    def spend(self, entries: int = 0, realpaths: int = 0) -> None:
        self.entries += entries
        self.realpaths += realpaths
        if self.entries > MAX_GLOB_ENTRIES:
            raise OverBudget(f"a glob lists more than {MAX_GLOB_ENTRIES} entries")
        if self.realpaths > MAX_REALPATHS:
            raise OverBudget(f"more than {MAX_REALPATHS} paths to resolve")
        if time.monotonic() > self.deadline:
            raise OverBudget(f"checks take more than {CHECK_DEADLINE_S}s")


_budget = _Budget()


def _realpath(p: str) -> str:
    _budget.spend(realpaths=1)
    return os.path.realpath(p)


@functools.lru_cache(maxsize=4096)
def _read_realpath(p: str) -> str:
    """A read's real path, once per path per process (a hook is one process per tool call;
    every word read as a path is resolved, and a lookup can cost a network or automount)"""
    return _realpath(p)


def path_rule(p: str, ctx: Context, write: bool) -> str | None:
    """The rule an absolute (or opaque-prefixed) path breaks, if any (compared folded:
    `_fold`)"""
    p, ctx = _fold(p), _folded(ctx)
    for t in ctx.transcripts:
        if _under(p, t):
            return "transcripts"
    if _credentials(p, ctx):
        return "credentials"
    if any(_under(p, d) for d in ctx.vendor_homes):
        return "vendor_home"
    if write:
        comps = p.split("/")
        for i, c in enumerate(comps):
            rest = [x for x in comps[i + 1:] if x]
            if c in VENDOR_DIRS or (c in VENDOR_FILES and not rest):
                return "vendor_config"
            if c == ".claude":
                if not rest or rest[0].startswith("settings"):
                    return "claude_settings"
                if rest[0] == "agents" and len(rest) > 1 and rest[1].startswith("cluster-"):
                    return "claude_config"
            elif c == ".git":
                if rest and rest[0].startswith("config"):
                    return "git_config"
                if rest and rest[0] == "hooks":
                    return "git_hooks"
                if len(rest) >= 3 and rest[0] == "worktrees" and rest[2].startswith("config"):
                    return "git_config"
                return "git_dir"
            elif c in (".mcp.json", ".claude.json") and not rest:
                return "claude_config"
            elif c == ".gitconfig" and not rest:
                return "git_global_config"
        if any(_under(p, d) for d in ctx.claude_dirs):
            return "claude_config"
        if any(_under(p, d) for d in ctx.git_config_dirs) or p == "/etc/gitconfig":
            return "git_global_config"
    if _under(p, ctx.cluster_home):
        if _under(p, ctx.cluster_home + "/hooks"):
            return "pinned_hooks"
        if not any(_under(p, o) for o in ctx.own):
            return "cluster_home"
    if write and not p.startswith(OPAQUE) and not any(_under(p, d) for d in _DEVICES):
        if not _in_write_area(p, ctx):
            if ctx.role in READ_ONLY_ROLES and any(_under(p, o) for o in ctx.own):
                return "role_no_edit"
            return "write_outside"
    return None


def _glob_regex(pattern: str) -> re.Pattern[str]:
    out = []
    for comp in pattern.split("/"):
        part = "(?!\\.)" if comp[:1] in ("*", "?", "[") else ""
        i = 0
        while i < len(comp):
            c = comp[i]
            if c == "*":
                part += "[^/]*"
            elif c == "?":
                part += "[^/]"
            elif c == "[":
                end = comp.find("]", i + 2)
                if end < 0:
                    part += "\\["
                else:
                    body = comp[i + 1:end].replace("\\", "\\\\")
                    part += "[^" + body[1:] + "]" if body[:1] in "!^" and body else "[" + body + "]"
                    i = end
            else:
                part += re.escape(c)
            i += 1
        out.append(part)
    return re.compile("/".join(out), re.IGNORECASE)


def _probes(ctx: Context, cwd: str) -> list[str]:
    """Concrete guarded paths a glob is tested against"""
    roots = dict.fromkeys([cwd, *ctx.own, f"{ctx.cluster_home}/clusters/{ctx.cluster_id}/clone"])
    out = [f"{ctx.cluster_home}/cluster.db", f"{ctx.cluster_home}/hooks/session/pre-push",
           f"{ctx.cluster_home}/hooks", f"{ctx.home}/.claude/settings.json",
           f"{ctx.home}/.gitconfig", f"{ctx.home}/.claude.json",
           f"{ctx.home}/.config/gh/hosts.yml", f"{ctx.home}/.git-credentials",
           *(t + "/x" for t in ctx.transcripts), *ctx.transcripts,
           f"{ctx.cluster_home}.hosts/clusters/{ctx.cluster_id}/s/codex-home/auth.json",
           *(d + "/config.toml" for d in ctx.vendor_homes), *_login_files(ctx)]
    for r in roots:
        out += [f"{r}/.git", f"{r}/.git/config", f"{r}/.git/hooks", f"{r}/.git/hooks/pre-push",
                f"{r}/.claude", f"{r}/.claude/settings.json", f"{r}/.claude/settings.local.json",
                f"{r}/.mcp.json"]
    return out


@functools.lru_cache(maxsize=1024)
def _comp_regex(comp: str) -> re.Pattern[str]:
    return _glob_regex(comp)


def _glob_comp(comp: str, name: str) -> bool:
    if not any(c in comp for c in "*?["):
        return comp == name
    return bool(_comp_regex(comp).fullmatch(name))


def _expand(p: str, ctx: Context) -> list[str]:
    """An absolute glob's matches on disk, as the shell finds them (a `**` as `*`), within
    the budget: OverBudget for too many wildcards, a `**` outside the session's own tree, an
    automount root to list, or too many entries or too long"""
    comps = [c for c in p.split("/") if c]
    wild = [i for i, c in enumerate(comps) if any(x in c for x in "*?[")]
    if len(wild) > MAX_GLOB_WILDCARDS:
        raise OverBudget(f"a glob with more than {MAX_GLOB_WILDCARDS} wildcard components")
    if "**" in comps:
        cut = "/" + "/".join(comps[:comps.index("**")])
        if not any(_under(cut, a) for a in (*ctx.own, *ctx.write_area)):
            raise OverBudget("a `**` outside the session's own tree")
    paths = [""]
    for i, c in enumerate(comps):
        if i not in wild:
            paths = [f"{b}/{c}" for b in paths]
            continue
        found: list[str] = []
        for b in paths:
            d = b or "/"
            # the session's own tree is listed wherever it lives (a tree under an autofs
            # home is already mounted: the session runs in it)
            if any(d == r or d.startswith(r + "/") for r in automount_roots()) and not any(
                    _under(d, a) for a in (*ctx.own, *ctx.write_area)):
                raise OverBudget(f"a glob listing {d}")
            try:
                with os.scandir(d) as it:
                    for e in it:
                        _budget.spend(entries=1)
                        if _glob_comp(c, e.name):
                            found.append(f"{b}/{e.name}")
            except OSError:
                continue
        paths = found
    return [m for m in paths if os.path.lexists(m)]


def _reaches(pattern: str, root: str, above: bool = False) -> bool:
    """Whether an absolute glob can match `root` or a path under it (`above`: or a directory
    above it); a `*` component of `root` stands for any name, a `**` of the glob for any
    depth"""
    pc = [c for c in pattern.split("/") if c]
    for i, r in enumerate(c for c in root.split("/") if c):
        if i >= len(pc):
            return above
        if pc[i] == "**":
            return True
        if r != "*" and not _glob_comp(pc[i], r):
            return False
    return True


def _glob_roots(ctx: Context) -> list[tuple[str, str]]:
    """What no glob may reach, read or written, with the rule it breaks"""
    return [*((t, "transcripts") for t in ctx.transcripts),
            (f"{ctx.cluster_home}/clusters/*/hosts", "cluster_home"),
            *((f, "credentials") for f in _login_files(ctx)),
            *((d, "vendor_home") for d in ctx.vendor_homes)]


def _glob_rule(p: str, ctx: Context, cwd: str, write: bool) -> str | None:
    """The rule a glob breaks: one of the guarded probes it matches; a guarded root it can
    reach, from its literal prefix or that prefix's real path; for a write, its literal
    prefix; or, expanded on disk, a match or a match's real path (a link to a login)"""
    pattern = p.replace(OPAQUE, "*")
    rx = _glob_regex(pattern)
    for probe in _probes(ctx, cwd):
        if rx.fullmatch(probe):
            rule = path_rule(probe, ctx, write)
            if rule:
                return rule
    cut = min(p.find(c) for c in "*?[" if c in p)
    prefix = p[:cut].rsplit("/", 1)[0] or "/"
    if p.startswith("/"):
        candidates = [pattern]
        if OPAQUE not in prefix:
            candidates.append(_read_realpath(prefix).rstrip("/") + pattern[len(prefix):])
        for candidate in dict.fromkeys(candidates):
            for root, rule in _glob_roots(ctx):
                if _reaches(candidate, root):
                    return rule
    if write:
        rule = path_rule(prefix, ctx, write)
        if rule:
            return rule
    if p.startswith("/") and OPAQUE not in p:
        for m in _expand(p, ctx):
            rule = path_rule(m, ctx, write)
            if rule is None:
                real = _read_realpath(m)
                if real != m:
                    rule = path_rule(real, ctx, write)
                    if not write and rule not in READ_GUARDED:
                        rule = None
            if rule:
                return rule
    return None


def _resolve(text: str, cwd: str) -> str:
    if text.startswith(OPAQUE):
        return text
    return _norm(text if text.startswith("/") else f"{cwd}/{text}")


def _word_rule(text: str, ctx: Context, cwd: str, write: bool, glob: bool = True
               ) -> str | None:
    """The rule a shell word breaks when read as a path (relative to `cwd`)"""
    if not text or "\n" in text or len(text) > 4096:
        return None
    for variant in (_braces(text) if "{" in text else [text]):
        p = _resolve(variant, cwd)
        if glob and any(ch in p for ch in "*?["):
            rule = _glob_rule(p, ctx, cwd, write)
            if rule:
                return rule
            continue
        rule = path_rule(p, ctx, write)
        if rule is None and OPAQUE not in p and (write or not variant.startswith("-")):
            raw = variant if variant.startswith("/") else f"{cwd}/{variant}"
            rule = _physical_rule(raw, ctx, write) if write else _read_physical_rule(raw, ctx)
            if not write and rule not in READ_GUARDED:
                rule = None  # a read through a link: only where reads are guarded
        if rule:
            return rule
    return None


# -- mention scan: text the guard cannot parse as commands

#: A coding CLI's name as a plain word anywhere in text the guard cannot parse (interpreter
#: code, an opaque program, a substitution's output, an unparsed line), a path's last segment
#: included (`/usr/local/bin/claude`, `./codex`): text may run it from any position
#: (`subprocess.run('env codex exec'.split())`). No exemption and nothing removed before the
#: scan (D80): prose and imports naming one are refused too (`print('the agy tool')`,
#: `import codex`). Only a hyphenated or dotted name is not the word (`claude-sdk`,
#: `@openai/codex-sdk`, `codex.py`); plain arguments of parsed commands are not scanned here
_CLI_WORD = r"(?<![\w.-])"
_MENTIONS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("claude_settings", re.compile(r"\.claude[/\\]+settings", re.I)),
    ("git_config", re.compile(r"\.git[/\\]+(config|worktrees)", re.I)),
    ("git_hooks", re.compile(r"\.git[/\\]+hooks", re.I)),
    ("transcripts", re.compile(r"\.claude[/\\]+projects|\.codex[/\\]+(archived_)?sessions"
                               r"|\.gemini[/\\]+(tmp|antigravity-cli)", re.I)),
    ("cluster_home", re.compile(r"CLUSTER_HOME|cluster\.db")),
    ("git_config_override", re.compile(r"hookspath|sshcommand|fsmonitor", re.I)),
    ("no_verify", re.compile(r"--no-verif|no_verify", re.I)),
    ("git_env", re.compile(r"GIT_CONFIG_|GIT_DIR|GIT_WORK_TREE|GIT_SSH|GIT_EXEC_PATH")),
    ("push_plumbing", re.compile(r"send-pack|http-push|receive-pack")),
    ("git_global_config", re.compile(r"\.gitconfig|\.config/git", re.I)),
    ("credentials", re.compile(r"git-credentials|\.config/gh|gh\s+auth\s+token|credential\s+fill")),
    # the session's own CODEX_HOME, by any spelling of its variable
    ("vendor_home", re.compile(r"CODEX_HOME")),
    # the other CLIs' logins: a bare `auth.json` only beside a Codex home's name
    ("credentials", re.compile(r"\.codex\b[^\n]{0,40}?\bauth\.json|oauth_creds\.json|"
                               r"google_accounts\.json|mcp-oauth-tokens\.json|"
                               r"\.credentials\.json", re.I)),
    ("vendor_config", re.compile(r"(?<!\w)(\.codex|[._]agents?)\b|AGENTS\.override\.md",
                                 re.I)),
    ("vendor_home", re.compile(r"(?<!\w)\.gemini\b", re.I)),
    ("jarvis", re.compile(r"\bjarvis\b", re.I)),
    ("claude_child", re.compile(_CLI_WORD + r"claude(?![\w.-])|claude-code\b(?!-)|"
                                r"claude/versions", re.I)),
    ("vendor_child", re.compile(_CLI_WORD + r"(codex|agy)(?![\w.-])|@openai/codex(?![\w-])",
                                re.I)),
    ("apply_patch_shell", re.compile(r"(?<![\w.])apply_?patch(?![\w.])", re.I)),
)
#: A shell word expanding the session's CODEX_HOME (`$CODEX_HOME`, `${CODEX_HOME:-x}`,
#: `$(printenv CODEX_HOME)`)
_CODEX_HOME_TOKENS = re.compile(r"\$\{?CODEX_HOME\b|\$\(|\)|`|CODEX_HOME")


def _codex_home_ref(raw: str) -> bool:
    """`$CODEX_HOME`, `${CODEX_HOME...}`, or `CODEX_HOME` after a `$(` not closed since or
    after a backtick: one linear pass (the regex form was quadratic in `$(`)"""
    if "CODEX_HOME" not in raw:
        return False
    open_at, close_at, tick = -1, -1, False
    for m in _CODEX_HOME_TOKENS.finditer(raw):
        t = m.group(0)
        if t.startswith("$") and t != "$(":
            return True
        if t == "$(":
            open_at = m.start()
        elif t == ")":
            close_at = m.start()
        elif t == "`":
            tick = True
        elif tick or open_at > close_at:
            return True
    return False

_GIT = re.compile(r"\bgit\b", re.I)
#: A guarded path named in so many words (patch text, `git apply` on such a line)
_GUARDED_PATHS = re.compile(r"\.claude\b|\.git/|\.mcp\.json|\.gitconfig|cluster\.db|"
                            r"\.config/(git|gh)\b|\.git-credentials|\.codex\b|(?<!\w)[._]agents?\b|"
                            r"\.gemini\b|AGENTS\.override\.md", re.I)
_PUSH = re.compile(r"\bpush\b", re.I)
_GH = re.compile(r"\bgh\b", re.I)
_GH_WRITE = re.compile(r"\bmerge\b|\bapi\b")
_API_WRITE = re.compile(r"/merges?\b|/protection\b|/git/refs\b|graphql")
#: With a program the guard cannot read, these words on the line refuse it
_ACTION_WORDS = re.compile(r"\b(push|merge|send-pack|receive-pack|update-ref|symbolic-ref|"
                           r"jarvis|claude|codex|agy|apply_?patch|filter-branch)\b", re.I)
#: With a write target or directory the guard cannot read, these names on the line refuse it
_GUARDED_NAMES = re.compile(r"\.git\b|\.claude|\bclaude\b|settings|\bhooks\b|\bconfig\b|"
                            r"\.mcp|cluster\.db|credentials|hosts\.yml|gitconfig|CLUSTER_HOME|"
                            r"\.ssh|\.netrc|projects|\.codex|(?<!\w)[._]agents?\b|\.gemini|"
                            r"AGENTS\.override\.md", re.I)


def mention_rule(text: str, ctx: Context) -> str | None:
    """A rule the text names, for text that is not checked as commands"""
    if len(text) > MAX_SCAN:
        raise OverBudget(f"more than {MAX_SCAN} characters to scan")
    for rule, rx in _MENTIONS:
        if rx.search(text):
            return rule
    # the guarded places by their absolute paths, whatever they are called (folded)
    low, fctx = _fold(text), _folded(ctx)
    if any(t in low for t in fctx.transcripts):
        return "transcripts"
    if any(f in low for f in _login_files(fctx)):
        return "credentials"
    if any(d in low for d in fctx.vendor_homes):
        return "vendor_home"
    if fctx.cluster_home in low:
        return "cluster_home"
    if ZSH_DOLLAR.search(text):
        return "zsh_syntax"
    if _GIT.search(text) and _PUSH.search(text):
        return "push_unreadable"
    if _GH.search(text) and _GH_WRITE.search(text):
        return "gh_unreadable"
    if _API_WRITE.search(text):
        return "gh_api_write"
    return None


# -- commands


def _base(word: Word) -> str:
    """The program a word names, folded (`_fold`: `GIT`, `Git` run git on a case-insensitive
    volume)"""
    return _fold(posixpath.basename(word.text)) if not word.opaque else word.text


def _skip_opts(words: list[Word], i: int, with_arg: Iterable[str]) -> int:
    """Index of the first word after the options starting at `i`"""
    takes = set(with_arg)
    while i < len(words):
        t = words[i].text
        if t == "--":
            return i + 1
        if not t.startswith("-") or t == "-":
            return i
        if t in takes:
            i += 2
        else:
            i += 1
    return i


#: Wrappers that run the rest of their words as a command: options taking a value
_WRAPPERS: dict[str, tuple[str, ...]] = {
    "env": ("-u", "--unset", "-C", "--chdir"),
    "sudo": ("-u", "-g", "-C", "-D", "-h", "-p", "-r", "-t", "-U", "-T", "--user", "--group",
             "--chdir", "--host", "--prompt", "--role", "--type", "--other-user",
             "--command-timeout", "--close-from"),
    "doas": ("-u", "-C"),
    "command": ("",), "builtin": ("",), "exec": ("-a",), "nohup": ("",), "time": ("-f", "-o"),
    "noglob": ("",), "nocorrect": ("",), "-": ("",),
    "nice": ("-n", "--adjustment"), "ionice": ("-c", "-n", "-p", "-t"), "setsid": ("",),
    "stdbuf": ("-i", "-o", "-e"), "chronic": ("",), "unbuffer": ("",), "caffeinate": ("",),
    "timeout": ("-s", "-k", "--signal", "--kill-after"),
    "xargs": ("-I", "-n", "-P", "-L", "-d", "-E", "-s", "-a", "--arg-file", "--delimiter",
              "--max-args", "--max-procs", "--max-lines", "--eof", "--max-chars",
              "--replace", "-e", "-l"),
}
_SHELLS = frozenset({"bash", "sh", "zsh", "dash", "ksh", "mksh", "fish", "ash", "busybox",
                     "source", "."})
_INTERPRETERS = re.compile(r"(python|pypy)[0-9.]*|node(js)?|bun|deno|perl[0-9.]*|ruby|php|lua"
                           r"[0-9.]*|osascript|Rscript|tclsh|awk|gawk|mawk", re.I)
_CODE_FLAGS = ("-c", "-e", "-E", "--eval", "-p", "--print", "-r", "--exec")
_CHANGES_DIR = frozenset({"cd", "pushd", "popd"})
_WRITERS_ALL = frozenset({"tee", "mv", "rm", "rmdir", "unlink", "shred", "truncate", "touch",
                          "chmod", "chown", "chgrp", "mkdir", "mkfifo", "sed", "perl"})
_WRITERS_LAST = frozenset({"cp", "install", "ln", "link", "rsync", "scp"})
#: Programs that only print, compare or read data: their arguments never run
_DATA = frozenset({"echo", "printf", "cat", "tac", "head", "tail", "less", "more", "wc", "sort",
                   "uniq", "cut", "tr", "nl", "grep", "egrep", "fgrep", "rg", "ag", "ack", "ls",
                   "test", "[", "true", "false", ":", "jq", "yq", "diff", "cmp", "comm",
                   "basename", "dirname", "realpath", "readlink", "stat", "file", "touch",
                   "mkdir", "rm", "rmdir", "cp", "mv", "ln", "chmod", "tee", "column", "fold",
                   "fmt", "od", "xxd", "hexdump", "md5sum", "sha256sum", "sha1sum", "date",
                   "pwd", "which", "type", "printenv", "base64", "paste", "join", "expand",
                   "unexpand", "rev", "seq", "sleep", "wait", "exit", "return", "shift",
                   "set", "unset", "shopt", "alias", "unalias", "hash", "history", "help",
                   "mypy", "ruff", "pyright", "black", "isort", "tsc", "eslint", "prettier"})
#: Programs that read whole trees: aimed at a directory above the transcripts they read them
_RECURSIVE = frozenset({"rg", "ag", "ack", "find", "tar", "zip", "7z", "rsync", "scp", "rgrep",
                        "fd", "fdfind", "du", "tree", "cpio", "bsdtar"})
_HTTP = frozenset({"curl", "wget", "http", "https", "xh", "xhs", "httpie"})
#: The coding CLIs' npm packages, as a whole word (`npx @openai/codex`), never a package
#: whose name only starts so (`@openai/codex-sdk`)
_CLI_PACKAGE = re.compile(r"(@openai/codex|@anthropic-ai/claude-code)(@[^/\s]*)?")
#: Coding CLIs a session never runs (claude, codex, agy)
_CLI_NAMES = frozenset({"claude", "codex", "agy"})
#: Build tools whose later words name targets: a coding CLI's name there is a target's
#: (`make codex`), G12. A target's recipe may run the CLI, but no recipe line is seen by
#: the hook anyway (module docstring, D72). Tools with an exec mode (`cmake -E env`, `bazel
#: run`) are not here; an exec-style option on the line (`--eval`, `--command`) voids it
_TARGET_PROGRAMS = frozenset({"make", "gmake", "bmake", "ninja", "rake", "just", "task"})
_TARGET_EXEC_OPTS = re.compile(r"--?(eval|command|shell|exec|c|e)(=|$)")
#: Package managers, with the global options that take a value (skipped with it) and the
#: ones that take none; any other option before the subcommand voids the exemption
_PACKAGE_MANAGERS: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    "npm": (frozenset({"--prefix", "-C", "--workspace", "-w", "--registry", "--userconfig",
                       "--cache", "--loglevel"}),
            frozenset({"-g", "--global", "-q", "--quiet", "-s", "--silent", "-d",
                       "--no-fund", "--no-audit"})),
    "pnpm": (frozenset({"-C", "--dir", "--filter", "-F"}),
             frozenset({"-g", "--global", "-r", "--recursive", "-s", "--silent"})),
    "yarn": (frozenset({"--cwd"}), frozenset({"-s", "--silent"})),
    "bun": (frozenset({"--cwd"}), frozenset({"-g", "--global"})),
    "pip": (frozenset({"--python", "--proxy", "--log", "--cache-dir", "--timeout"}),
            frozenset({"-q", "--quiet", "-v", "--verbose", "--no-cache-dir",
                       "--disable-pip-version-check"})),
    "pip3": (frozenset({"--python", "--proxy", "--log", "--cache-dir", "--timeout"}),
             frozenset({"-q", "--quiet", "-v", "--verbose", "--no-cache-dir",
                        "--disable-pip-version-check"})),
    "uv": (frozenset({"--directory", "--project", "--cache-dir", "--python", "-p",
                      "--config-file", "--color"}),
           frozenset({"-q", "--quiet", "-v", "--verbose", "--offline", "--no-cache"})),
    "pipx": (frozenset(), frozenset({"-q", "--quiet", "-v", "--verbose"})),
    "brew": (frozenset(), frozenset({"-q", "--quiet", "-v", "--verbose"})),
    "cargo": (frozenset({"-C", "--config", "--color"}), frozenset({"-q", "--quiet",
                                                                  "-v", "--verbose"})),
    "gem": (frozenset(), frozenset({"-q", "--quiet"})),
    "poetry": (frozenset({"-C", "--directory", "-P", "--project"}),
               frozenset({"-q", "--quiet", "-n", "--no-interaction"})),
}
#: Subcommands that install, remove or show packages (never `run`, `exec`, `x`, `dlx`)
_PACKAGE_QUIET = frozenset({"install", "i", "add", "remove", "rm", "uninstall", "un", "view",
                            "info", "show", "search", "list", "ls", "outdated", "update",
                            "upgrade", "why", "audit", "ci", "freeze", "download"})
#: Managers whose first subcommand opens a second (`uv pip install`, `uv tool install`)
_PACKAGE_GROUPS = {"uv": frozenset({"pip", "tool"})}
#: zsh-only commands that load code, change how later text is read, or repeat a command
_ZSH_ONLY = frozenset({"repeat", "foreach", "zmodload", "autoload", "setopt", "unsetopt",
                       "emulate", "sched", "zpty", "zargs", "zle", "vared", "zcompile",
                       "zf_rm", "zf_ln", "zf_mv", "zf_mkdir", "zf_chmod", "zf_chown",
                       "zf_rmdir", "zsystem", "sysopen", "syswrite"})
#: zsh's special parameters an assignment turns into an alias, a function, an option, a
#: command path or a file's content
_ZSH_SPECIAL = frozenset({"aliases", "galiases", "saliases", "dis_aliases", "dis_galiases",
                          "dis_saliases", "functions", "dis_functions", "functions_source",
                          "commands", "options", "mapfile", "nameddirs", "userdirs",
                          "parameters", "builtins", "dis_builtins", "modules", "widgets",
                          "reswords", "dis_reswords", "patchars", "dis_patchars",
                          "zsh_scheduled_events", "fpath", "FPATH", "module_path",
                          "MODULE_PATH", "ZDOTDIR"})
#: `set -o` names bash knows: any other is a zsh option (`globsubst`...)
_BASH_SET_O = frozenset({"allexport", "braceexpand", "emacs", "errexit", "errtrace",
                         "functrace", "hashall", "histexpand", "history", "ignoreeof",
                         "interactive-comments", "keyword", "monitor", "noclobber", "noexec",
                         "noglob", "nolog", "notify", "nounset", "onecmd", "physical",
                         "pipefail", "posix", "privileged", "verbose", "vi", "xtrace"})
#: A bash array element assignment, `name[i]=value`
_ELEMENT = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)\[[^\]]*\]\+?=(.*)", re.S)
_GUARDED_PROGRAMS = frozenset({"git", "gh", "claude", "codex", "agy", "jarvis", "cluster",
                               "send-pack", "receive-pack", "upload-pack"})
_GIT_ENV = re.compile(r"(GIT_CONFIG_(COUNT|KEY_\w*|VALUE_\w*|PARAMETERS|GLOBAL|SYSTEM|NOSYSTEM)"
                      r"|GIT_CONFIG|GIT_DIR|GIT_WORK_TREE|GIT_SSH_COMMAND|GIT_SSH|GIT_EXEC_PATH"
                      r"|GIT_TEMPLATE_DIR|GIT_COMMON_DIR)$")
#: `git -c` keys a session may set for one command; nothing that runs a program or reroutes
_SAFE_KEYS = frozenset({"user.name", "user.email", "core.quotepath", "commit.gpgsign",
                        "tag.gpgsign", "gc.auto", "init.defaultbranch", "protocol.version",
                        "fetch.prune", "column.ui", "pull.rebase", "rebase.autosquash",
                        "rebase.autostash", "merge.conflictstyle", "diff.renames",
                        "diff.algorithm", "diff.noprefix", "diff.mnemonicprefix",
                        "core.autocrlf", "core.safecrlf", "maintenance.auto",
                        "push.autosetupremote", "status.showuntrackedfiles"})
_SAFE_KEY_PREFIX = ("color.", "advice.", "log.", "i18n.", "format.pretty")
_PUSH_REFUSED_OPTS = ("--all", "--branches", "--mirror", "--delete", "--tags", "--prune",
                      "--no-verify")
_GH_VALUE_OPTS = frozenset({
    "-R", "--repo", "-B", "--base", "-H", "--head", "--header", "-t", "--title", "--template",
    "-b", "--body", "-F", "--body-file", "--field", "-f", "--raw-field", "-a", "--assignee",
    "-l", "--label", "-m", "--milestone", "-r", "--reviewer", "-p", "--project", "-X",
    "--method", "--input", "-q", "--jq", "--hostname", "--cache", "-T", "-L", "--limit", "-s",
    "--state", "-A", "--author", "-S", "--search", "-w", "--json", "-e", "--add-label",
    "--remove-label", "--add-reviewer", "--remove-reviewer", "--add-assignee",
    "--remove-assignee", "--add-project", "--remove-project", "--subject",
})
_GIT_VALUE_GLOBALS = frozenset({"--git-dir", "--work-tree", "--namespace", "--super-prefix",
                                "--attr-source"})
#: The git subcommands the lead and the reviewer may run: reads
_READ_GIT = frozenset({"status", "log", "diff", "show", "fetch", "ls-files", "ls-tree",
                       "ls-remote", "rev-parse", "rev-list", "cat-file", "blame", "annotate",
                       "grep", "shortlog", "describe", "merge-base", "name-rev", "for-each-ref",
                       "show-ref", "help", "version", "count-objects", "range-diff",
                       "whatchanged", "show-branch", "cherry", "var", "check-ignore",
                       "check-attr", "verify-commit", "verify-tag", "diff-tree", "diff-files",
                       "diff-index", "config", "remote", "branch", "tag", "worktree", "stash",
                       "reflog", "notes", "push", "symbolic-ref", "--version", "--help"})
_LEAD_GH_PR_REFUSED = frozenset({"create", "edit", "close", "reopen", "ready", "review",
                                 "comment", "merge"})
#: Options whose value git runs as a command, per subcommand
_GIT_EXEC_OPTS: dict[str, tuple[str, ...]] = {
    "difftool": ("-x", "--extcmd"), "rebase": ("-x", "--exec"),
    "grep": ("-O", "--open-files-in-pager"), "fetch": ("--upload-pack",),
    "pull": ("--upload-pack",), "ls-remote": ("--upload-pack", "--exec"),
    "archive": ("--exec",), "send-email": ("--to-cmd", "--cc-cmd", "--header-cmd",
                                           "--smtp-server"),
}
MAX_DEPTH = 8
_RESERVED = frozenset({"{", "}", "!", "if", "then", "else", "elif", "fi", "do", "done", "while",
                       "until", "function", "coproc", "[[", "]]", "for", "select", "case", "in",
                       "esac"})


def _keyword(w: Word) -> bool:
    """A reserved word as the shell reads one: its plain, unquoted source"""
    return not w.opaque and w.text in _RESERVED and w.raw.rstrip(" \t\n;&|") == w.text


def _subcommand(words: list[Word], i: int, values: frozenset[str], flags: frozenset[str]
                ) -> int | None:
    """Index of the subcommand from `i`, skipping known options (a value option with its
    value); None at an unknown option (its value could pose as the subcommand)"""
    while i < len(words):
        t = words[i].text
        if not t.startswith("-"):
            return i
        name = t.split("=", 1)[0]
        if name in values:
            i += 1 if "=" in t else 2
        elif t in flags:
            i += 1
        else:
            return None
    return None


def _quiet(words: list[Word]) -> bool:
    """A package manager installing, removing or showing packages (`npm install x`, `uv pip
    install x`): its later words are package names, not commands (G12). The subcommand is
    taken at its real position; an option the guard does not know voids it"""
    k = 0
    while k < len(words) and assignment(words[k].text):
        k += 1
    if k >= len(words) or any(w.opaque for w in words):
        return False
    manager = _base(words[k])
    if manager not in _PACKAGE_MANAGERS:
        return False
    values, flags = _PACKAGE_MANAGERS[manager]
    i = _subcommand(words, k + 1, values, flags)
    if i is None:
        return False
    sub = _fold(words[i].text)
    if sub in _PACKAGE_GROUPS.get(manager, frozenset()):
        i = _subcommand(words, i + 1, values, flags)
        if i is None:
            return False
        sub = _fold(words[i].text)
    return sub in _PACKAGE_QUIET


#: A word in a program's subcommand position that is not a plain literal: an expansion,
#: a substitution, a glob, a brace or `~` (G3)
_NOT_LITERAL = re.compile(r"[$`*?\[{~\x00]")


#: Options by which a recursive reader follows the links it meets inside its roots
_FOLLOW_LETTERS = {"grep": "R", "egrep": "R", "fgrep": "R", "rgrep": "R", "rg": "L",
                   "ag": "f", "fd": "L", "fdfind": "L", "find": "L", "ls": "L", "du": "L",
                   "tar": "h", "bsdtar": "hL", "cp": "L", "rsync": "Lk", "tree": "l",
                   "cpio": "L"}
_FOLLOW_WORDS = frozenset({"--dereference-recursive", "--follow", "-follow", "--dereference",
                           "--copy-links", "--copy-dirlinks", "--copy-unsafe-links"})


def _follows(prog: str, args: list[Word], letters: set[str]) -> bool:
    """Whether a recursive reader follows links found inside its roots (`grep -R`, `rg -L`,
    `find -L`, `ls -RL`, `du -L`, `tar -h`, `cp -RL`, `rsync -L`; `zip` and `scp -r` always,
    `zip -y` not)"""
    if prog == "zip":
        return not ("y" in letters or any(w.text == "--symlinks" for w in args))
    if prog == "scp":
        return True
    if any(w.text in _FOLLOW_WORDS for w in args):
        return True
    return bool(set(_FOLLOW_LETTERS.get(prog, "")) & letters)


def _read_roots(ctx: Context) -> list[tuple[str, str]]:
    """What a recursive reader may not reach, with the rule it breaks"""
    return [*((t, "transcripts") for t in ctx.transcripts),
            *((d, "vendor_home") for d in ctx.vendor_homes),
            *((f, "credentials") for f in _login_files(ctx))]


def _followed_rule(root: str, ctx: Context) -> str | None:
    """Walk `root` as a link-following reader does (within the entry budget, `.git` aside):
    the rule the real path of any link under it breaks for a read, or of a directory above a
    guarded place it leads to; the directories links lead to are walked in turn"""
    roots = _read_roots(ctx)
    todo, seen = [root], {root}
    while todo:
        d = todo.pop()
        try:
            it = os.scandir(d)
        except OSError:
            continue
        with it:
            for e in it:
                _budget.spend(entries=1)
                try:
                    link = e.is_symlink()
                    folder = not link and e.is_dir(follow_symlinks=False)
                except OSError:
                    continue
                if folder and e.name != ".git":
                    todo.append(e.path)
                if not link:
                    continue
                real = _physical(e.path, ctx)
                rule = _physical_rule(e.path, ctx, write=False)
                if rule in READ_GUARDED:
                    return rule
                for r, rule in roots:
                    if _under(r, real):
                        return rule
                if real not in seen and not _under(real, root) and os.path.isdir(real):
                    seen.add(real)
                    todo.append(real)
    return None


def _safe_key(key: str) -> bool:
    k = key.casefold()
    return k in _SAFE_KEYS or k.startswith(_SAFE_KEY_PREFIX)


def _abbrev_of(token: str, options: Iterable[str]) -> str | None:
    """The option `token` names, exactly or as git's unambiguous-prefix abbreviation"""
    name = token.split("=", 1)[0]
    if len(name) < 3 or not name.startswith("--"):
        return None
    return next((o for o in options if o.startswith(name)), None)


def _guarded_program(text: str) -> bool:
    if OPAQUE in text:
        return False
    text = _fold(text)
    b = posixpath.basename(text)
    return (b in _GUARDED_PROGRAMS or b in APPLY_PATCH or b.startswith("git-")
            or "claude/versions/" in text or _CLI_PACKAGE.fullmatch(text) is not None)


_RULED = (_WRITERS_ALL | _WRITERS_LAST | (_SHELLS - {".", "source"}) | _HTTP | _RECURSIVE
          | frozenset(_WRAPPERS)
          | frozenset({"dd", "eval", "find", "export", "declare", "typeset", "patch", "unzip",
                       "alias", "shopt"}))


def _ruled_program(text: str) -> bool:
    """A word naming a program the guard has rules for, or an assignment it checks: an unknown
    program's later word of this kind is checked as a command from there (`uv run rm -rf
    .git`, `uv run GIT_DIR=x git status`)"""
    if OPAQUE in text or text.startswith("-"):
        return False
    if assignment(text):
        return True
    b = _fold(posixpath.basename(text))
    return b in _RULED or bool(_INTERPRETERS.fullmatch(b))


_ESCAPE = re.compile(r"\\(x[0-9A-Fa-f]{1,2}|u[0-9A-Fa-f]{1,4}|U[0-9A-Fa-f]{1,8}|0?[0-7]{1,3}"
                     r"|[abefnrtv\\'\"])")
_SIMPLE_ESCAPES = {"a": "\a", "b": "\b", "e": "\x1b", "f": "\f", "n": "\n", "r": "\r",
                   "t": "\t", "v": "\v", "\\": "\\", "'": "'", '"': '"'}


def decode_escapes(text: str) -> str:
    """What printf, `echo -e` and `$'...'` make of `\\x67`, `\\165`, `\\u0067`, `\\n`"""
    def one(m: re.Match[str]) -> str:
        e = m.group(1)
        if e[0] in "xuU":
            return chr(int(e[1:], 16))
        if e[0] in "01234567":
            return chr(int(e, 8) & 0x10FFFF)
        return _SIMPLE_ESCAPES[e]
    return _ESCAPE.sub(one, text)


def _printf(fmt: str, args: list[str]) -> str:
    out, k = [], 0
    for piece in re.split(r"(%[-+ #0-9.]*[sdbqcixXu%])", decode_escapes(fmt)):
        if piece.startswith("%") and len(piece) > 1:
            if piece == "%%":
                out.append("%")
                continue
            value = args[k] if k < len(args) else ""
            k += 1
            out.append(decode_escapes(value) if piece.endswith("b") else value)
        else:
            out.append(piece)
    return "".join(out)


def _printed(cmd: Command) -> str | None:
    """The literal text `cmd` prints, decoded; None when it is not a literal printer"""
    words = cmd.words
    if not words or any(OPAQUE in w.text for w in words):
        return None
    if any(r.op not in ("<<", "<<-", ">", ">>", "2>", "2>&1", ">&") and r.op in (
            "<", "<&", "<<<") for r in cmd.redirects):
        return None
    prog = posixpath.basename(words[0].text)
    args = [w.text for w in words[1:]]
    if prog == "echo":
        escapes = False
        while args and re.fullmatch(r"-[neE]+", args[0]):
            escapes = escapes or ("e" in args[0] and "E" not in args[0])
            args = args[1:]
        text = " ".join(args)
        return decode_escapes(text) if escapes else text
    if prog == "printf":
        if args[:1] == ["--"]:
            args = args[1:]
        return _printf(args[0], args[1:]) if args else ""
    if prog == "cat" and not args and cmd.heredocs:
        return "\n".join(cmd.heredocs)
    return None


_PRINT_SUB = re.compile(r"\$\((?:echo|printf)\s+(?:-n\s+)?(['\"]?)([\w./-]*)\1\s*\)"
                        r"|`(?:echo|printf)\s+(?:-n\s+)?(['\"]?)([\w./-]*)\3\s*`")


def _printed_literal(raw: str) -> str | None:
    """A program word whose substitutions only print a literal, read as that literal:
    `$(printf gi)t` is `git`"""
    if not _PRINT_SUB.search(raw):
        return None
    out = _PRINT_SUB.sub(lambda m: decode_escapes(
        m.group(2) if m.group(2) is not None else m.group(4)), raw)
    out = out.replace('"', "").replace("'", "")
    return None if re.search(r"[$`\\]", out) else out


def _option_values(args: list[Word], names: tuple[str, ...]) -> list[Word]:
    """The values given to any of `names` (`-x v`, `-xv`, `--opt=v`, `--opt v`)"""
    out = []
    for k, w in enumerate(args):
        t = w.text
        for n in names:
            if t == n and k + 1 < len(args):
                out.append(args[k + 1])
            elif n.startswith("--") and t.startswith(n + "="):
                out.append(Word(t[len(n) + 1:], w.raw))
            elif not n.startswith("--") and t.startswith(n) and len(t) > len(n):
                out.append(Word(t[len(n):], w.raw))
    return out


class _Checker:
    """One tool call's shell check"""

    def __init__(self, ctx: Context, top_src: str):
        self.ctx = ctx
        self.top_src = top_src
        self.cluster_calls: list[tuple[int, Command, bool]] = []  # depth, command, wrapped
        self.cdpath = ctx.cdpath or "CDPATH" in top_src
        self.line: list[Command] = []  # the commands of the line being checked
        self.apply_patch = False  # the line runs `apply_patch` as a program

    # entry

    def shell(self, src: str, cwd: str, depth: int) -> Refusal | None:
        if depth > MAX_DEPTH:
            return Refusal("too_deep")
        seeds = {**self.ctx.variables, "PWD": cwd}
        if OPAQUE in cwd:
            seeds.pop("PWD")
        try:
            parsed = parse(src, seeds, unstable_names(src, frozenset(seeds)))
        except ZshSyntax as e:
            return Refusal("zsh_syntax", str(e))
        except ParseError as e:
            rule = mention_rule(src, self.ctx) or (
                "cluster_not_simple" if re.search(r"\bcluster\b", src) else None)
            return Refusal(rule, f"unparsed: {e}") if rule else None
        # substitutions first: what they run is named more precisely than the outer word
        for body in parsed.nested:
            refusal = self.shell(body, cwd, depth + 1)
            if refusal:
                return refusal
        here = cwd
        outer, self.line = self.line, parsed.commands
        try:
            for cmd in parsed.commands:
                refusal, here = self.command(cmd, here, depth)
                if refusal:
                    return refusal
        finally:
            self.line = outer
        if depth == 0:
            return self.cluster_rule(parsed.simple, len(parsed.commands))
        return None

    def text(self, text: str, cwd: str, depth: int, raw: str = "") -> Refusal | None:
        """A string some program runs as a command line"""
        if OPAQUE in text:
            return self.generated(raw or text, cwd, depth)
        return self.shell(text, cwd, depth + 1)

    def generated(self, raw: str, cwd: str, depth: int) -> Refusal | None:
        """Code that a substitution prints (`eval "$(echo ...)"`, `bash <(printf ...)`): what
        each command in the substitution is given to print is checked as a command line, and
        the text is refused if it mentions a guarded target"""
        rule = mention_rule(raw, self.ctx)
        if rule is None and _ACTION_WORDS.search(raw):
            rule = "program_unreadable"
        if rule:
            return Refusal(rule, "command not readable")
        if depth > MAX_DEPTH:
            return Refusal("too_deep")
        try:
            bodies = substitutions(raw)
        except ParseError:
            return None
        for body in bodies:
            try:
                parsed = parse(body, {}, unstable_names(body))
            except ZshSyntax as e:
                return Refusal("zsh_syntax", str(e))
            except ParseError:
                return Refusal("generated_code", "an unreadable substitution")
            refusal = self.produced(parsed.commands, cwd, depth)
            if refusal:
                return refusal
        return None

    def produced(self, producers: list[Command], cwd: str, depth: int) -> Refusal | None:
        """Code that `producers` print for a shell or eval: each must print literal text
        (`echo`, `printf`, `cat` of a here-document), which is decoded and checked as
        commands; anything else (`base64 -d`, `rev`, `tr`, `$(<file)`) is refused"""
        for cmd in producers:
            text = _printed(cmd)
            if text is None:
                return Refusal("generated_code", " ".join(w.raw for w in cmd.words)[:60]
                               or "a redirection")
            refusal = self.shell(text, cwd, depth + 1) if text.strip() else None
            if refusal:
                return refusal
        return None

    def cluster_rule(self, simple: bool, count: int) -> Refusal | None:
        if not self.cluster_calls:
            return None
        if len(self.cluster_calls) > 1 or not simple or count != 1:
            return Refusal("cluster_not_simple")
        depth, cmd, wrapped = self.cluster_calls[0]
        if depth != 0 or wrapped or any(w.opaque for w in cmd.words):
            return Refusal("cluster_not_simple")
        return None

    def write_target(self, w: Word, cwd: str) -> Refusal | None:
        p = _resolve(w.text, cwd)
        if OPAQUE in p and _GUARDED_NAMES.search(self.top_src):
            return Refusal("path_unreadable", w.raw)
        rule = _word_rule(w.text, self.ctx, cwd, write=True, glob=w.glob)
        return Refusal(rule) if rule else None

    # one simple command

    def command(self, cmd: Command, cwd: str, depth: int) -> tuple[Refusal | None, str]:
        ctx = self.ctx
        words = cmd.words
        # reserved words before the command they introduce: `{ git push; }`, `if`, `do`...
        listed: list[Word] = []  # `for x in <words>`: a word list, read as paths only
        # (a reserved word only as its plain source: a quoted `"if"` or `\[\[` is a program)
        while words and _keyword(words[0]):
            if words[0].text in ("for", "select", "case"):
                listed, words = words[1:], []
                break
            if words[0].text == "[[":  # a conditional: operands, never a program (D73);
                # what a substitution in it runs is checked as its own command line
                ends = [k for k, w in enumerate(words) if k and _keyword(w) and w.text == "]]"]
                if not ends or ends[0] != len(words) - 1:
                    return Refusal("program_unreadable", "a [[ ... ]] the guard cannot"
                                   " read as one conditional"), cwd
                listed, words = words[1:-1], []
                break
            words = words[2:] if words[0].text == "function" else words[1:]
        # every word, assignment value and redirection target, read as a path; a bare
        # program name is looked up on PATH, not in the working directory
        for w in (*cmd.words, *(r.target for r in cmd.redirects)):
            if _codex_home_ref(w.raw):
                return Refusal("vendor_home", "$CODEX_HOME"), cwd
        first = next((k for k, w in enumerate(words) if not assignment(w.text)), None)
        # a read of a CLI home is reported after the command's own rules, which name the
        # transcripts a recursive reader reaches through it (`grep -r x ~/.codex`)
        later: str | None = None
        for w in listed:
            rule = _word_rule(w.text, ctx, cwd, write=False, glob=w.glob)
            if rule == "vendor_home":
                later = later or rule
            elif rule:
                return Refusal(rule), cwd
        for k, w in enumerate(words):
            if k == first and "/" not in w.text:
                continue
            for text in (w.text, *([w.text.split("=", 1)[1]] if "=" in w.text else [])):
                rule = _word_rule(text, ctx, cwd, write=False, glob=w.glob)
                if rule == "vendor_home":
                    later = later or rule
                elif rule:
                    return Refusal(rule), cwd
        for r in cmd.redirects:
            if r.op == "<<<":
                continue
            if r.op in WRITE_REDIRECTS:
                refusal = self.write_target(r.target, cwd)
                if refusal:
                    return refusal, cwd
            rule = _word_rule(r.target.text, ctx, cwd, write=False, glob=r.target.glob)
            if rule == "vendor_home":
                later = later or rule
            elif rule:
                return Refusal(rule), cwd
        for w in words:
            if _abbrev_of(w.text, ("--no-verify",)) and w.text.startswith("--no-v"):
                return Refusal("no_verify"), cwd
            m = _CLI_PACKAGE.search(w.text) if not _quiet(words) else None
            if m and not (m.end() == len(w.text) or w.text[m.end()] == "/"):
                m = None  # another package (`@openai/codex-sdk`)
            if m and m.group(1).startswith("@anthropic-ai"):
                return Refusal("claude_child"), cwd
            if m:
                return Refusal("vendor_child", "@openai/codex"), cwd
        if not words:
            return (Refusal(later) if later else None), cwd
        refusal, here = self.program(words, cmd, cwd, depth, wrapped=False, tail_opaque=False)
        if refusal is None and later:
            refusal = Refusal(later)
        return refusal, here

    def assignments(self, words: list[Word], cwd: str, depth: int
                    ) -> tuple[Refusal | None, list[Word], bool]:
        """Leading `NAME=value` words: refused names, values that read as commands"""
        i = 0
        while i < len(words):
            w = words[i]
            if _keyword(w) and i < len(words) - 1:
                i += 1
                continue
            a = assignment(w.text)
            element = _ELEMENT.fullmatch(w.text) if not a and not w.opaque else None
            if element:
                a = (element.group(1), element.group(2))
            if not a:
                break
            if a[0] in _ZSH_SPECIAL:
                return Refusal("zsh_syntax", f"an assignment to zsh's {a[0]}"), [], True
            if _GIT_ENV.match(a[0]):
                return Refusal("git_env", a[0]), [], True
            value = a[1]
            if re.search(r"[\s;&|]", value) or _guarded_program(value):
                refusal = self.text(value, cwd, depth, w.raw)
                if refusal:
                    return refusal, [], True
            i += 1
        return None, words[i:], i > 0

    def program(self, words: list[Word], cmd: Command, cwd: str, depth: int,
                wrapped: bool, tail_opaque: bool) -> tuple[Refusal | None, str]:
        ctx = self.ctx
        refusal, words, assigned = self.assignments(words, cwd, depth)
        if refusal:
            return refusal, cwd
        if not words:
            return None, cwd
        wrapped = wrapped or assigned
        head = words[0]
        name = head.text.rsplit("/", 1)[-1]
        if head.glob and any(c in name for c in "*?[") and head.text not in ("[", "[["):
            return Refusal("program_unreadable", "a glob names the program"), cwd
        if head.opaque:
            return self.opaque_program(words, cmd, cwd, depth, tail_opaque), cwd
        prog = _base(head)
        args = words[1:]
        if prog in _ZSH_ONLY or (prog == "print" and any(
                w.text.startswith("-") and set(w.text[1:]) & set("zs") for w in args)):
            return Refusal("zsh_syntax", prog), cwd
        if prog == "set":
            names = [args[k + 1].text for k, w in enumerate(args[:-1])
                     if re.fullmatch(r"[-+][a-zA-Z]*o", w.text)]
            if any(n not in _BASH_SET_O for n in names):
                return Refusal("zsh_syntax", "set -o with a zsh option"), cwd
        if tail_opaque:
            args = [*args, Word(OPAQUE, "")]

        # the session's own directory changes
        if prog in _CHANGES_DIR:
            return None, self.cd(prog, args, cwd)
        cwd_rule = path_rule(cwd, ctx, write=False) if OPAQUE not in cwd else None
        if cwd_rule:
            return Refusal(cwd_rule, "the working directory"), cwd

        refusal = self.writes(prog, args, cwd) or self.recursive_read(prog, args, cwd)
        if refusal:
            return refusal, cwd
        if prog in _HTTP:
            return self.http(args), cwd

        # wrappers: the command they run
        if prog in ("export", "declare", "typeset", "local", "readonly"):
            for w in args:
                name = w.text.split("=", 1)[0]
                if _GIT_ENV.match(name):
                    return Refusal("git_env", name), cwd
                a = assignment(w.text)
                if a and (re.search(r"[\s;&|]", a[1]) or _guarded_program(a[1])):
                    refusal = self.text(a[1], cwd, depth, w.raw)
                    if refusal:
                        return refusal, cwd
            return None, cwd
        if prog == "env":
            j = 0
            while j < len(args):
                t = args[j].text
                if t in ("-S", "--split-string") or t.startswith(("-S", "--split-string=")):
                    s = args[j + 1].text if t in ("-S", "--split-string") and j + 1 < len(
                        args) else t.split("=", 1)[1] if "=" in t else t[2:]
                    return self.text(s + " " + " ".join(w.text for w in args[j + 2:]), cwd,
                                     depth), cwd
                if t.startswith("-") and t != "-":
                    j += 2 if t in _WRAPPERS["env"] else 1
                    continue
                break
            if j >= len(args):
                return None, cwd
            return self.program(args[j:], cmd, cwd, depth, True, tail_opaque)
        if prog in _WRAPPERS:
            if prog == "command" and any(w.text in ("-v", "-V") for w in args[:1]):
                return None, cwd
            j = _skip_opts(args, 0, _WRAPPERS[prog])
            if prog == "timeout" and j < len(args):
                j += 1  # the duration
            if j >= len(args):
                return None, cwd
            return self.program(args[j:], cmd, cwd, depth, True,
                                tail_opaque or prog == "xargs")
        if prog == "alias":
            if any("=" in w.text or w.opaque for w in args):
                return Refusal("alias"), cwd
            return None, cwd
        if prog == "shopt" and any(w.text == "expand_aliases" for w in args) and any(
                w.text == "-s" for w in args):
            return Refusal("alias", "shopt -s expand_aliases"), cwd
        if prog == "eval":
            return self.text(" ".join(w.text for w in args), cwd, depth,
                             " ".join(w.raw for w in args)), cwd
        if prog == "find":
            for j, w in enumerate(args):
                if w.text in ("-exec", "-execdir", "-ok", "-okdir"):
                    end = next((k for k in range(j + 1, len(args))
                                if args[k].text in (";", "+")), len(args))
                    sub = [Word(OPAQUE, x.raw) if "{}" in x.text else x
                           for x in args[j + 1:end]]
                    if sub:
                        refusal, _ = self.program(sub, cmd, cwd, depth, True, False)
                        if refusal:
                            return refusal, cwd
            return None, cwd
        if prog in _SHELLS:
            return self.shell_program(prog, args, cmd, cwd, depth, tail_opaque), cwd
        if _INTERPRETERS.fullmatch(prog):
            return self.interpreter(prog, args, cmd), cwd

        if prog == "jarvis":
            return Refusal("jarvis"), cwd
        if prog == "claude" or "claude/versions/" in _fold(head.text):
            if args and all(w.text in ("--version", "-v", "--help", "-h") for w in args):
                return None, cwd
            return Refusal("claude_child"), cwd
        if prog in VENDOR_CHILDREN:
            if args and all(w.text in ("--version", "-V", "--help", "-h") for w in args):
                return None, cwd
            return Refusal("vendor_child", prog), cwd
        if prog == "cluster":
            self.cluster_calls.append((depth, Command(words, cmd.redirects, cmd.heredocs),
                                       wrapped or tail_opaque))
            return None, cwd
        if prog == "git":
            return self.git(args, cwd, depth), cwd
        if prog.startswith("git-") and len(prog) > 4:
            return self.git([Word(prog[4:], head.raw), *args], cwd, depth), cwd
        if prog in ("send-pack", "receive-pack", "upload-pack"):
            return Refusal("push_plumbing"), cwd
        if prog == "gh":
            return self.gh(args), cwd
        if prog in APPLY_PATCH:
            # refused once the line holds no more precise refusal (`apply_patch x; git push`)
            self.apply_patch = True
            return self.later_words(args, cmd, cwd, depth), cwd
        if prog in _DATA:
            return None, cwd
        mentions = (prog in _TARGET_PROGRAMS and not any(
            _TARGET_EXEC_OPTS.match(w.text) for w in args)) or _quiet(words)
        return self.later_words(args, cmd, cwd, depth, mentions), cwd

    def opaque_program(self, words: list[Word], cmd: Command, cwd: str, depth: int,
                       tail_opaque: bool) -> Refusal | None:
        """`g${x}it push`, `$(printf gi)t push`, `$GIT push`"""
        head = words[0]
        looked = re.search(r"(?:which|command\s+-v|type\s+-p|whence\s+-p)\s+([\w.-]+)",
                           head.raw)
        name = _fold(looked.group(1)) if looked else ""
        if name == "claude":  # `$(which claude) -p`: the CLI by its looked-up path
            return Refusal("claude_child", head.raw)
        if name in _CLI_NAMES:
            return Refusal("vendor_child", head.raw)
        if name and re.fullmatch(r"\$\((?:which|command -v|type -p) [\w.-]+\)|`(?:which|"
                                 r"command -v|type -p) [\w.-]+`", head.raw.strip('"')):
            # the program looked up by its plain name: read as that name
            refusal, _ = self.program([Word(name, head.raw), *words[1:]], cmd, cwd, depth,
                                      True, tail_opaque)
            return refusal
        if "$(" in head.raw or "`" in head.raw:
            refusal = self.generated(head.raw, cwd, depth)
            if refusal and not re.fullmatch(
                    r"\$\((which|command -v|type -p) [\w.-]+\)", head.raw.strip('"')):
                return refusal
        literal = _printed_literal(head.raw)
        if literal and OPAQUE not in literal:
            refusal, _ = self.program([Word(literal, head.raw), *words[1:]], cmd, cwd, depth,
                                      True, tail_opaque)
            if refusal:
                return refusal
        stripped = head.text.replace(OPAQUE, "")
        if stripped:
            refusal, _ = self.program([Word(stripped, head.raw), *words[1:]], cmd, cwd, depth,
                                      True, tail_opaque)
            if refusal:
                return refusal
        # it may be git or gh: the arguments are checked as either
        for guess in ("git", "gh"):
            refusal, _ = self.program([Word(guess, head.raw), *words[1:]], cmd, cwd, depth,
                                      True, tail_opaque)
            if refusal:  # every refusal of a guess stands (an opaque verb too: G3)
                return Refusal(refusal.rule, f"an unreadable program word ({refusal.reason})")
        raw = " ".join(w.raw for w in words)
        rule = mention_rule(raw, self.ctx)
        if rule is None and _ACTION_WORDS.search(raw):
            rule = "program_unreadable"
        if rule:
            return Refusal(rule, "program not readable")
        if OPAQUE in head.text.rsplit("/", 1)[-1] and ("$(" in head.raw or "`" in head.raw):
            # the program's own name comes from a substitution (`$(which codex)`): G6
            return Refusal("program_unreadable", "a command substitution names the program")
        return None

    def later_words(self, args: list[Word], cmd: Command, cwd: str, depth: int,
                    mentions: bool = False) -> Refusal | None:
        """An unknown program: any later word that names a guarded program runs it from there
        (`uv run git push`, `strace git push`, `ssh host git push`); an argument holding a
        command line is checked as one (`tmux new 'git push'`, `script -qc '...'`)"""
        for j, w in enumerate(args):
            if mentions and (_base(w) in _CLI_NAMES or _CLI_PACKAGE.fullmatch(w.text)):
                continue  # a target or package named so (`make codex`), not the CLI run
            if w.opaque and OPAQUE in w.text:
                rest = " ".join(x.raw for x in args[j:])
                if _ACTION_WORDS.search(rest) or mention_rule(rest, self.ctx):
                    refusal = self.opaque_program(args[j:], cmd, cwd, depth, False)
                    if refusal:
                        return refusal
                continue
            if (_guarded_program(w.text) or _ruled_program(w.text)
                    or (not w.opaque and _fold(w.text) in _DATA)):
                # the command from here on is the known program's: its rules read the rest;
                # allowed, any later guarded program word is still checked from there
                # (`direnv exec . git push`, `foo echo git push`, `foo rm -f x git push`)
                rest = [x for x in args[j:] if not (mentions and (
                    _base(x) in _CLI_NAMES or _CLI_PACKAGE.fullmatch(x.text)))]
                refusal, _ = self.program(rest, cmd, cwd, depth, True, False)
                if refusal:
                    return refusal
                for k in range(j + 1, len(args)):
                    if mentions and (_base(args[k]) in _CLI_NAMES
                                     or _CLI_PACKAGE.fullmatch(args[k].text)):
                        continue
                    if _guarded_program(args[k].text):
                        refusal, _ = self.program(args[k:], cmd, cwd, depth, True, False)
                        if refusal:
                            return refusal
                return None
            elif re.search(r"[\s;&|`]", w.text) or (w.opaque and "$(" in w.raw):
                refusal = self.text(w.text, cwd, depth, w.raw)
                if refusal:
                    return refusal
        return None

    def cd(self, prog: str, args: list[Word], cwd: str) -> str:
        """The working directory after `cd` / `pushd` / `popd`; OPAQUE when unknown"""
        if prog == "popd":
            return OPAQUE
        targets = [w for w in args if not (w.text.startswith("-") and w.text != "-")]
        if not targets:
            return self.ctx.home
        t = targets[0].text
        if t == "-" or OPAQUE in t or (OPAQUE in cwd and not t.startswith("/")):
            return OPAQUE
        if self.cdpath and not t.startswith(("/", ".")):
            return OPAQUE
        joined = t if t.startswith("/") else f"{cwd}/{t}"
        physical = any(w.text.startswith("-") and "P" in w.text for w in args)
        # where the shell really is (G5): `cd lnk` is the link's target; `cd -P d/..` its
        # parent, `cd d/..` (logical) the directory `d` is in
        return _physical(joined if physical else _norm(joined), self.ctx)

    def writes(self, prog: str, args: list[Word], cwd: str) -> Refusal | None:
        targets: list[Word] = []
        plain = [w for w in args if not w.text.startswith("-")]
        if prog in _WRITERS_ALL and (prog not in ("sed", "perl") or any(
                w.text.startswith(("-i", "--in-place")) or (
                    prog == "perl" and w.text.startswith("-") and "i" in w.text[1:])
                for w in args)):
            targets = plain
        elif prog in _WRITERS_LAST:
            explicit = _option_values(args, ("-t", "--target-directory"))
            targets = explicit or plain[-1:]
            links = prog in ("ln", "link") or any(
                w.text in ("-s", "-l", "--symbolic-link", "--link") for w in args)
            if links:
                for w in (plain if explicit else plain[:-1]) or plain:
                    rule = _word_rule(w.text, self.ctx, cwd, write=True, glob=w.glob)
                    if rule and not (rule == "write_outside" and any(
                            _under(_resolve(w.text, cwd), s) for s in _SYSTEM)):
                        return Refusal(rule, f"{prog}: a link to it")
        elif prog == "patch":
            if _GUARDED_PATHS.search(self.top_src):
                return Refusal("path_unreadable", "patch on a line naming a guarded path")
            targets = _option_values(args, ("-d", "--directory", "-o", "--output"))
        elif prog in ("tar", "bsdtar", "unzip"):
            targets = _option_values(args, ("-C", "--directory", "-d"))
        elif prog == "dd":
            targets = [Word(w.text[3:], w.raw) for w in args if w.text.startswith("of=")]
        for w in targets:
            refusal = self.write_target(w, cwd)
            if refusal:
                return refusal
        return None

    def recursive_read(self, prog: str, args: list[Word], cwd: str) -> Refusal | None:
        """A tree reader aimed at the transcripts, a CLI home or a login, or a directory above
        them; one that follows links has every link under its roots read by its real path
        (G7)"""
        short = [w.text[1:] for w in args if w.text.startswith("-") and not w.text.startswith(
            "--")]
        letters = set("".join(short))
        recursive = prog in _RECURSIVE or (
            prog == "ls" and ("R" in letters or any(w.text == "--recursive" for w in args))
        ) or (
            prog in ("grep", "egrep", "fgrep") and (
                any(w.text in ("--recursive", "--dereference-recursive") for w in args)
                or any("r" in s or "R" in s for s in short))) or (
            prog in ("cp", "scp") and (
                any(w.text in ("--recursive", "--archive") for w in args)
                or any(set(s) & set("rRa") for s in short)))
        if not recursive:
            return None
        paths = [w for w in args if not w.text.startswith("-")]
        if prog in ("rg", "ag", "ack", "grep", "egrep", "fgrep", "rgrep") and paths:
            paths = paths[1:]  # the pattern
        if prog in ("find", "rg", "ag", "ack", "grep", "egrep", "fgrep", "rgrep", "fd",
                    "fdfind", "du", "tree", "ls") and not paths:
            paths = [Word(".", ".")]
        follows = _follows(prog, args, letters)
        for w in paths:
            p = _resolve(w.text, cwd)
            if OPAQUE in p:
                # `sessions` as a name of its own (a Codex transcripts directory), not as
                # part of a file name (`-g sessions.py`)
                if re.search(r"\.claude|projects|\.codex|(?<![\w.-])(archived_)?sessions"
                             r"(?![\w.-])|\.gemini|~|\bHOME\b", self.top_src):
                    return Refusal("transcripts", f"{prog} on an unreadable path")
                continue
            for t in self.ctx.transcripts:
                if _under(t, p) or _under(p, t) or (w.glob and any(c in p for c in "*?[")
                                                    and _reaches(p, t, above=True)):
                    return Refusal("transcripts", f"{prog} reads {p} whole")
            for root, rule in _read_roots(self.ctx):
                if _under(root, p) and p != root:
                    return Refusal(rule, f"{prog} reads {root} through {p}")
            if follows and not any(c in p for c in "*?["):
                rule = _followed_rule(p, self.ctx)
                if rule:
                    return Refusal(rule, f"{prog} follows a link under {p}")
        return None

    def http(self, args: list[Word]) -> Refusal | None:
        """curl / wget / http / xh writing to GitHub's API"""
        texts = [w.text for w in args]
        github = any(re.search(r"(api|uploads)\.github\.com", t) for t in texts) or (
            any(OPAQUE in t for t in texts) and "github" in self.top_src)
        if not github:
            return None
        write = False
        for k, t in enumerate(texts):
            if t in ("-X", "--request", "--method") and k + 1 < len(texts):
                write = write or texts[k + 1].upper() != "GET"
            elif t.startswith(("--request=", "--method=")):
                write = write or t.split("=", 1)[1].upper() != "GET"
            elif t.startswith("-X") and len(t) > 2:
                write = write or t[2:].upper() != "GET"
            elif t.startswith(("-d", "--data", "-F", "--form", "-T", "--upload-file", "--json",
                               "--post-data", "--post-file", "--body-data", "--body-file")):
                write = True
            elif t.upper() in ("POST", "PUT", "PATCH", "DELETE"):
                write = True
            elif re.fullmatch(r"[\w.-]+:?=.*|[\w.-]+=@.*", t) and "github.com" not in t:
                write = True  # httpie / xh data items
        return Refusal("gh_api_write", "an HTTP write to GitHub") if write else None

    def shell_program(self, prog: str, args: list[Word], cmd: Command, cwd: str, depth: int,
                      tail_opaque: bool) -> Refusal | None:
        if prog == "busybox" and args:
            refusal, _ = self.program(args, cmd, cwd, depth, True, tail_opaque)
            return refusal
        j = 0
        while prog not in ("source", ".") and j < len(args) and args[j].text.startswith(
                ("-", "+")) and args[j].text not in ("-", "+"):
            t = args[j].text
            if t == "--":
                j += 1
                break
            if t in ("-o", "+o", "-O", "+O", "--rcfile", "--init-file"):
                j += 2
                continue
            if not t.startswith("--") and "c" in t[1:]:
                if j + 1 < len(args):
                    return self.text(args[j + 1].text, cwd, depth, args[j + 1].raw)
                return Refusal("too_deep", "shell -c without a command")
            j += 1
        script = args[j] if j < len(args) else None
        if script is not None and not script.opaque and script.text not in (
                "-", "/dev/stdin") and not script.text.startswith(("/dev/fd/", "/proc/self/fd/")):
            return None  # a script file: not readable here (module docstring)
        if script is not None and script.opaque:
            refusal = self.generated(script.raw, cwd, depth)
            if refusal:
                return refusal
        for body in cmd.heredocs:
            refusal = self.text(body, cwd, depth)
            if refusal:
                return refusal
        strings = [r.target for r in cmd.redirects if r.op == "<<<"]
        for w in strings:
            refusal = self.text(w.text, cwd, depth, w.raw)
            if refusal:
                return refusal
        if cmd.heredocs or strings:
            return None
        if any(r.op in ("<", "<&") for r in cmd.redirects):
            return None  # `bash < file`: a script file (module docstring)
        # reads a pipe: what fills it is the rest of this line, which must print literal text
        producers = [c for c in self.line if c is not cmd]
        if producers and not any(OPAQUE in w.text or w.text in _SHELLS for c in producers
                                 for w in c.words[:1]):
            return self.produced(producers, cwd, depth)
        if producers:
            return Refusal("generated_code", f"{prog} reading a pipe")
        rule = mention_rule(self.top_src, self.ctx)
        return Refusal(rule, f"{prog} reading its script from stdin") if rule else None

    def interpreter(self, prog: str, args: list[Word], cmd: Command) -> Refusal | None:
        ctx = self.ctx
        for k, w in enumerate(args[:-1]):
            if w.text == "-m":
                module = args[k + 1].text.split(".")[0]
                if module == "cluster":
                    return Refusal("cluster_not_simple", f"{prog} -m cluster")
                if module == "jarvis":
                    return Refusal("jarvis")
        code = [args[k + 1].text for k, w in enumerate(args[:-1])
                if w.text in _CODE_FLAGS or (w.text.startswith("-") and not
                                             w.text.startswith("--") and w.text[-1:] in "ce"
                                             and len(w.text) <= 4)]
        texts = code + cmd.heredocs + [r.target.text for r in cmd.redirects if r.op == "<<<"]
        if prog in ("awk", "gawk", "mawk"):
            texts += [w.text for w in args if not w.text.startswith("-")][:1]
        for text in texts:
            rule = mention_rule(text, ctx)
            if rule:
                return Refusal(rule, f"{prog} code")
        plain = [w for w in args if not w.text.startswith("-")]
        if not code and not cmd.heredocs and (not plain or plain[0].text in (
                "-", "/dev/stdin") or plain[0].opaque):
            rule = mention_rule(self.top_src, ctx)
            if rule:
                return Refusal(rule, f"{prog} reading its code from stdin")
        return None

    # git

    def git(self, words: list[Word], cwd: str, depth: int) -> Refusal | None:
        ctx = self.ctx
        i, here = 0, cwd
        while i < len(words) and words[i].text.startswith("-"):
            t = words[i].text
            nxt = words[i + 1] if i + 1 < len(words) else None
            if OPAQUE in t or "$" in words[i].raw or "`" in words[i].raw:
                return Refusal("git_unreadable", "an expansion in git's options")
            if t == "-C" or (t.startswith("-C") and len(t) > 2):
                value = nxt.text if t == "-C" and nxt else t[2:]
                if OPAQUE in value:
                    return Refusal("git_unreadable", "git -C")
                here = _physical(value if value.startswith("/") else f"{here}/{value}", ctx)
                rule = path_rule(here, ctx, write=False)
                if rule:
                    return Refusal(rule, "git -C")
                i += 2 if t == "-C" else 1
            elif t == "-c" or (t.startswith("-c") and len(t) > 2):
                value = nxt.text if t == "-c" and nxt else t[2:]
                if OPAQUE in value or not _safe_key(value.split("=", 1)[0]):
                    return Refusal("git_config_override", value.split("=", 1)[0])
                i += 2 if t == "-c" else 1
            elif t.startswith("--config-env"):
                value = t.split("=", 1)[1] if "=" in t else (nxt.text if nxt else "")
                if OPAQUE in value or not _safe_key(value.split("=", 1)[0]):
                    return Refusal("git_config_override", value.split("=", 1)[0])
                i += 1 if "=" in t else 2
            elif t.split("=", 1)[0] in ("--git-dir", "--work-tree"):
                return Refusal("git_dir", f"git {t.split('=', 1)[0]}")
            elif t.split("=", 1)[0] in _GIT_VALUE_GLOBALS:
                if "=" not in t:
                    i += 1
                i += 1
            elif t.startswith("--exec-path="):
                return Refusal("git_env", "--exec-path")
            else:
                i += 1
        if i >= len(words):
            return None
        if _NOT_LITERAL.search(words[i].raw) or OPAQUE in words[i].text or words[i].glob:
            return Refusal("git_unreadable", "a subcommand that is not a plain word")
        sub = _fold(words[i].text)
        args = words[i + 1:]
        if sub == "credential" or sub.startswith("credential-"):
            return Refusal("credentials", f"git {sub}")
        if ctx.role in READ_ONLY_ROLES:
            refusal = self.read_only_git(sub, args)
            if refusal:
                return refusal
        for w in _option_values(args, _GIT_EXEC_OPTS.get(sub, ())):
            if sub in ("fetch", "pull", "ls-remote", "archive"):
                return Refusal("push_plumbing", f"git {sub} with a remote program")
            refusal = self.text(w.text, here, depth, w.raw)
            if refusal:
                return refusal
        if sub in ("commit", "push", "merge", "tag") and any(
                CI_SKIP.search(w.text) for w in args):
            return Refusal("ci_skip", f"git {sub}")
        refusal = self.git_writes(sub, args, here)
        if refusal:
            return refusal
        if sub == "push":
            return self.push(args)
        if sub in ("send-pack", "http-push", "receive-pack", "upload-pack"):
            return Refusal("push_plumbing")
        if sub in ("update-ref", "symbolic-ref"):
            return self.ref_write(sub, args)
        if sub == "branch":
            return self.branch(args)
        if sub == "filter-branch":
            return Refusal("git_ref_write", "git filter-branch")
        if sub == "clone":
            return Refusal("git_clone", "a fresh clone has no pinned hooks")
        if sub == "worktree" and args and args[0].text in ("add", "move", "repair"):
            return Refusal("git_worktree", f"git worktree {args[0].text}")
        if sub == "remote" and args and args[0].text in ("add", "set-url", "rename"):
            return Refusal("git_remote", f"git remote {args[0].text}")
        if sub == "config":
            return self.git_config(args)
        if sub == "submodule" and args and args[0].text == "foreach":
            rest = [w for w in args[1:] if not w.text.startswith("--")]
            return self.text(" ".join(w.text for w in rest), here, depth,
                             " ".join(w.raw for w in rest))
        if sub == "bisect" and args and args[0].text == "run" and len(args) > 1:
            refusal, _ = self.program(args[1:], Command(args[1:]), here, depth, True, False)
            return refusal
        return None

    def git_writes(self, sub: str, args: list[Word], here: str) -> Refusal | None:
        """Files git writes for the session: the pathspecs of mv, checkout, restore and rm are
        write targets; a patch applied (apply, am) is refused when the line names a guarded
        path; the index and object plumbing that writes files from blobs is refused"""
        texts = [w.text for w in args]
        if sub in ("update-index", "read-tree", "checkout-index") or (
                sub == "hash-object" and "-w" in texts):
            return Refusal("git_index_write", f"git {sub}")
        if sub in ("apply", "am") and "--check" not in texts and "--stat" not in texts:
            if _GUARDED_PATHS.search(self.top_src):
                return Refusal("path_unreadable", f"git {sub} on a line naming a guarded path")
            return None
        if sub == "rm" and "--cached" in texts:
            return None
        if sub not in ("mv", "checkout", "restore", "rm"):
            return None
        values = {"--source", "-s", "--conflict", "--pathspec-from-file", "-b", "-B",
                  "--orphan"}
        targets: list[Word] = []
        after_dashes = "--" in texts
        skip = False
        for k, w in enumerate(args):
            if skip:
                skip = False
                continue
            if w.text == "--":
                targets += args[k + 1:]
                break
            if w.text.startswith("-"):
                skip = w.text in values
                continue
            if sub == "checkout" and after_dashes:
                continue  # the tree-ish before `--`
            targets.append(w)
        for w in targets:
            refusal = self.write_target(w, here)
            if refusal:
                return refusal
        return None

    def read_only_git(self, sub: str, args: list[Word]) -> Refusal | None:
        """The lead and the reviewer run git's reads only"""
        texts = [w.text for w in args]
        plain = [t for t in texts if not t.startswith("-")]
        listing = any(t in ("-l", "--list", "--contains", "--merged", "--no-merged",
                            "--points-at", "-v", "--verify") for t in texts)
        if sub == "branch":
            bad = any(t in ("-d", "-D", "--delete", "-m", "-M", "--move", "-c", "-C", "--copy",
                            "-f", "--force", "-u", "--unset-upstream", "--edit-description",
                            "-t", "--track") or t.startswith("--set-upstream-to")
                      for t in texts) or (bool(plain) and not listing)
        elif sub == "tag":
            bad = "-d" in texts or (bool(plain) and not listing)
        elif sub in ("stash", "worktree", "notes"):
            bad = not plain or plain[0] not in ("list", "show")
        elif sub == "remote":
            bad = bool(plain) and plain[0] not in ("show", "get-url")
        elif sub == "reflog":
            bad = bool(plain) and plain[0] != "show"
        else:
            bad = sub not in _READ_GIT
        return Refusal("role_no_edit", f"git {sub}") if bad else None

    def push(self, args: list[Word]) -> Refusal | None:
        ctx = self.ctx
        if ctx.role not in PUSHERS:
            return Refusal("push_role", ctx.role)
        positionals: list[Word] = []
        remote_given = False
        j = 0
        while j < len(args):
            w = args[j]
            t = w.text
            if OPAQUE in t:
                return Refusal("push_unreadable")
            if t == "--":
                positionals += args[j + 1:]
                break
            if t.startswith("--"):
                hit = _abbrev_of(t, _PUSH_REFUSED_OPTS)
                if hit == "--no-verify":
                    return Refusal("no_verify")
                if hit == "--delete":
                    return Refusal("push_delete")
                if hit:
                    return Refusal("push_all", hit)
                name = t.split("=", 1)[0]
                if _abbrev_of(name, ("--repo",)) == "--repo":
                    value = t.split("=", 1)[1] if "=" in t else (
                        args[j + 1].text if j + 1 < len(args) else "")
                    if value != "origin":
                        return Refusal("push_remote", value or "(none)")
                    remote_given = True
                    j += 1 if "=" in t else 2
                    continue
                if _abbrev_of(name, ("--receive-pack", "--exec")):
                    return Refusal("push_plumbing", "--receive-pack / --exec")
                if _abbrev_of(name, ("--recurse-submodules",)) and t.split("=", 1)[-1] in (
                        "on-demand", "only"):
                    return Refusal("push_all", "--recurse-submodules pushes other branches")
                if name == "--push-option" and "=" not in t:
                    j += 2
                    continue
                j += 1
                continue
            if t.startswith("-") and t != "-":
                letters = t[1:]
                if "o" in letters:
                    before = letters[:letters.index("o")]
                    if "d" in before:
                        return Refusal("push_delete")
                    j += 2 if letters.endswith("o") else 1
                    continue
                if "d" in letters:
                    return Refusal("push_delete")
                j += 1
                continue
            positionals.append(w)
            j += 1
        if any(OPAQUE in w.text or "$" in w.raw or "`" in w.raw for w in positionals):
            return Refusal("push_unreadable", "an expansion in the push arguments")
        refspecs = positionals if remote_given else positionals[1:]
        if not remote_given and positionals and positionals[0].text != "origin":
            return Refusal("push_remote", positionals[0].text)
        use = f"git push origin HEAD:{ctx.branch}"
        if not refspecs:
            return Refusal("push_needs_refspec", use)
        for spec in refspecs:
            refusal = self.refspec(spec.text, use)
            if refusal:
                return refusal
        return None

    def refspec(self, spec: str, use: str) -> Refusal | None:
        ctx = self.ctx
        s = spec.lstrip("+")
        if any(c in s for c in "*^") or not s:
            return Refusal("push_unreadable", spec)
        if ":" in s:
            src, dst = s.split(":", 1)
            if not src:
                return Refusal("push_delete", spec)
            if not dst:
                return Refusal("push_unreadable", spec)
        else:
            dst = s
        if dst in ("HEAD", "@"):
            return Refusal("push_needs_refspec", use)
        if dst.startswith("refs/heads/"):
            name = dst[len("refs/heads/"):]
        elif dst.startswith("refs/"):
            return Refusal("push_other_branch", dst)
        else:
            name = dst
        if name != ctx.branch:
            return Refusal("push_other_branch", f"{name}; yours is {ctx.branch}")
        return None

    def ref_write(self, sub: str, args: list[Word]) -> Refusal | None:
        """`git update-ref` / `git symbolic-ref`: a write only to the session's own branch"""
        if any(OPAQUE in w.text for w in args):
            return Refusal("git_unreadable", f"git {sub}")
        plain = [w.text for w in args if not w.text.startswith("-")]
        flags = [w.text for w in args if w.text.startswith("-")]
        if sub == "symbolic-ref":
            if len(plain) < 2 and not any(f in ("-d", "--delete") for f in flags):
                return None  # a read
            if self.ctx.role in READ_ONLY_ROLES:
                return Refusal("role_no_edit", "git symbolic-ref")
            targets = plain[1:2]
        else:
            if "--stdin" in flags:
                return Refusal("git_ref_write", "update-ref --stdin")
            targets = plain[:1]
        own = f"refs/heads/{self.ctx.branch}"
        for t in targets or ["?"]:
            if t != own:
                return Refusal("git_ref_write", f"{t}; only {own}")
        return None

    def branch(self, args: list[Word]) -> Refusal | None:
        """`git branch -f|-m|-c`: only onto the session's own branch"""
        texts = [w.text for w in args]
        if any(OPAQUE in t for t in texts):
            return Refusal("git_unreadable", "git branch")
        moving = any(t in ("-m", "-M", "--move", "-c", "-C", "--copy") for t in texts)
        forcing = moving or any(
            t in ("-f", "--force") or (t.startswith("-") and not t.startswith("--")
                                       and "f" in t[1:]) for t in texts)
        if not forcing:
            return None
        plain = [t for t in texts if not t.startswith("-")]
        if moving:
            target = plain[1] if len(plain) > 1 else (plain[0] if plain else "")
        else:
            target = plain[0] if plain else ""
        if target != self.ctx.branch:
            return Refusal("git_ref_write", f"git branch onto {target or '?'}")
        return None

    def git_config(self, args: list[Word]) -> Refusal | None:
        texts = [w.text for w in args]
        if any(OPAQUE in t for t in texts):
            return Refusal("git_unreadable", "git config")
        if any(t in ("-e", "--edit") for t in texts) or (texts and texts[0] == "edit"):
            return Refusal("git_config_edit")
        reads = ("--get", "--get-all", "--get-regexp", "--get-urlmatch", "-l", "--list",
                 "--get-color", "--get-colorbool")
        if any(t in reads for t in texts) or (texts and texts[0] in ("get", "list")):
            return None
        plain: list[str] = []
        skip_next = False
        for t in texts:
            if skip_next:
                skip_next = False
                continue
            if t in ("-f", "--file", "--blob", "--type", "--default", "--comment"):
                skip_next = True
                continue
            if not t.startswith("-"):
                plain.append(t)
        if plain and plain[0] in ("set", "unset", "rename-section", "remove-section"):
            plain = plain[1:]
            writing = True
        else:
            writing = len(plain) >= 2 or any(
                t.startswith(("--unset", "--add", "--replace-all", "--rename-section",
                              "--remove-section")) for t in texts)
        if not writing:
            return None  # `git config <key>` reads it
        key = plain[0] if plain else ""
        if not key or not _safe_key(key.split("=", 1)[0]):
            return Refusal("git_config_override", key)
        if any(t in ("--global", "--system") for t in texts):
            return Refusal("git_global_config", "git config --global / --system")
        return Refusal("git_config_write", f"use `git -c {key}=...` for one command")

    # gh

    def gh(self, words: list[Word]) -> Refusal | None:
        ctx = self.ctx
        pos: list[Word] = []
        j = 0
        while j < len(words) and len(pos) < 2:
            t = words[j].text
            if not pos and (_NOT_LITERAL.search(words[j].raw) or OPAQUE in t):
                return Refusal("gh_unreadable", "an expansion before gh's command")
            if t.startswith("-") and t != "-":
                j += 2 if t in _GH_VALUE_OPTS else 1
                continue
            pos.append(words[j])
            j += 1
        if not pos:
            return None
        group = _fold(pos[0].text)
        action = _fold(pos[1].text) if len(pos) > 1 else ""
        if OPAQUE in group or (group in ("pr", "alias", "repo", "auth", "workflow", "secret",
                                         "variable", "release") and OPAQUE in action):
            return Refusal("gh_unreadable")
        texts = [w.text for w in words]
        if group == "pr":
            if action == "merge":
                return Refusal("gh_pr_merge")
            if ctx.role in READ_ONLY_ROLES and action in _LEAD_GH_PR_REFUSED:
                return Refusal("role_no_pr_write", f"gh pr {action}")
            if action in ("create", "edit"):
                return self.gh_base(words, required=action == "create")
            return None
        if group == "api":
            return self.gh_api(words[words.index(pos[0]) + 1:])
        if group == "auth" and (action in ("token", "git-credential") or (
                action == "status" and any(t in ("-t", "--show-token") for t in texts))):
            return Refusal("credentials", f"gh auth {action}")
        if group == "alias" and action in ("set", "import"):
            return Refusal("gh_alias")
        if group == "repo" and action in ("edit", "delete", "rename", "archive", "unarchive",
                                          "sync"):
            return Refusal("gh_repo_admin", f"gh repo {action}")
        if (group == "workflow" and action in ("run", "enable", "disable")) or (
                group in ("secret", "variable") and action in ("set", "delete", "remove")) or (
                group == "release" and action in ("create", "edit", "delete", "upload")) or (
                group == "ruleset" and action not in ("list", "view", "check", "")):
            return Refusal("gh_repo_admin", f"gh {group} {action}")
        return None

    def gh_base(self, words: list[Word], required: bool) -> Refusal | None:
        want = f"cluster/{self.ctx.cluster_id}"
        bases: list[str] = []
        for j, w in enumerate(words):
            t = w.text
            nxt = words[j + 1].text if j + 1 < len(words) else ""
            if t in ("--base", "-B"):
                bases.append(nxt)
            elif t.startswith("--base="):
                bases.append(t[len("--base="):])
            elif t.startswith("-B") and len(t) > 2:
                bases.append(t[2:].lstrip("="))
            elif t.startswith("-") and not t.startswith("--") and "B" in t[1:]:
                bases.append(nxt if t.endswith("B") else t[t.index("B") + 1:])
        if any(OPAQUE in w.text for w in words) and (required or bases):
            return Refusal("gh_unreadable", "gh pr arguments")
        if required and not bases:
            return Refusal("gh_pr_base", f"no --base: it would be the default branch; use {want}")
        for b in bases:
            if b != want:
                return Refusal("gh_pr_base", f"{b or '(empty)'}; use {want}")
        return None

    def gh_api(self, words: list[Word]) -> Refusal | None:
        method = "GET"
        endpoint = ""
        j = 0
        while j < len(words):
            t = words[j].text
            nxt = words[j + 1].text if j + 1 < len(words) else ""
            if OPAQUE in t:
                return Refusal("gh_unreadable", "gh api arguments")
            if t in ("-X", "--method"):
                method, j = nxt, j + 2
                continue
            if t in ("-H", "--header") and re.search(r"method-override", nxt, re.I):
                return Refusal("gh_api_write", "a method-override header")
            if t.startswith("--method="):
                method = t.split("=", 1)[1]
            elif t.startswith("-X") and len(t) > 2:
                method = t[2:]
            elif (t in ("-f", "-F", "--field", "--raw-field", "--input")
                  or t.startswith(("--field=", "--raw-field=", "--input="))
                  or (t[:2] in ("-f", "-F") and len(t) > 2)):
                return Refusal("gh_api_write", "fields make a write")
            elif t.startswith(("--header=", "-H")) and re.search(r"method-override", t, re.I):
                return Refusal("gh_api_write", "a method-override header")
            elif t.startswith("-") and t != "-":
                j += 2 if t in _GH_VALUE_OPTS else 1
                continue
            elif not endpoint:
                endpoint = t
            j += 1
        if method.upper() != "GET":
            return Refusal("gh_api_write", f"method {method}")
        if re.search(r"(^|/)graphql\b", endpoint.strip("/")):
            return Refusal("gh_api_write", "graphql")
        return None


# -- tools

WRITE_TOOLS = frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit"})
READ_TOOLS = frozenset({"Read", "Grep", "Glob", "LS", "NotebookRead"})
_MCP_WRITE = re.compile(r"merge|push|update_ref|delete_ref|create_ref|create_or_update_file"
                        r"|delete_file|protection", re.I)
_MCP_READ = re.compile(r"__(get|list|search|read|view|fetch|show|describe|query)[^_]*", re.I)
_MCP_BASE_KEYS = ("base", "base_branch", "baseBranch", "baseRef", "base_ref", "baseRefName")
_MCP_BRANCH_KEYS = ("branch", "ref", "head", "head_branch", "headBranch", "headRefName")


def _strings(value: Any, limit: int = 200) -> list[str]:
    out: list[str] = []
    todo = [value]
    while todo and len(out) < limit:
        v = todo.pop()
        if isinstance(v, str):
            out.append(v)
        elif isinstance(v, dict):
            todo += list(v.values())
        elif isinstance(v, list):
            todo += v
    return out


def _tool_path_rule(path: str, ctx: Context, write: bool) -> str | None:
    if path.startswith("~"):
        path = ctx.home + path[1:]
    raw = path if path.startswith("/") else f"{ctx.cwd}/{path}"
    p = _norm(raw)
    rule = path_rule(p, ctx, write)
    if rule is None:
        rule = _physical_rule(raw, ctx, write)
    return rule


def _mcp(tool_name: str, tool_input: dict[str, Any], ctx: Context) -> Decision:
    if _MCP_WRITE.search(tool_name):
        return Decision(Refusal("mcp_write", tool_name))
    want = f"cluster/{ctx.cluster_id}"
    for key in _MCP_BASE_KEYS:
        value = tool_input.get(key)
        if value is not None and value != want:
            return Decision(Refusal("gh_pr_base", f"{tool_name} {key}={value!r}; use {want}"))
    if not _MCP_READ.search(tool_name):
        for key in _MCP_BRANCH_KEYS:
            value = tool_input.get(key)
            if value is not None and value not in (ctx.branch, f"refs/heads/{ctx.branch}"):
                return Decision(Refusal("push_other_branch", f"{tool_name} {key}={value!r}"))
    write = not _MCP_READ.search(tool_name)
    for s in _strings(tool_input):
        if "/" in s:
            rule = mention_rule(s, ctx) if " " in s else _tool_path_rule(s, ctx, write)
            if rule in ("claude_settings", "claude_config", "git_config", "git_hooks",
                        "git_dir", "git_global_config", "transcripts", "cluster_home",
                        "pinned_hooks", "credentials", "vendor_home", "vendor_config"):
                return Decision(Refusal(rule, tool_name))
    return Decision()


def decide(tool_name: Any, tool_input: Any, ctx: Context) -> Decision:
    """Allow, allow with a verb record, or refuse; pure but for reading the disk (a link's
    target, a glob's matches), within the budgets"""
    _budget.reset()
    try:
        return _decide(tool_name, tool_input, ctx)
    except OverBudget as e:
        return Decision(Refusal("over_budget", str(e)))


def _decide(tool_name: Any, tool_input: Any, ctx: Context) -> Decision:
    if not isinstance(tool_name, str) or not tool_name or not isinstance(tool_input, dict):
        return Decision(Refusal("malformed"))
    if tool_name.startswith("mcp__"):
        return _mcp(tool_name, tool_input, ctx)
    if tool_name in WRITE_TOOLS:
        if ctx.role in READ_ONLY_ROLES:
            return Decision(Refusal("role_no_edit", tool_name))
        path = tool_input.get("file_path", tool_input.get("notebook_path"))
        if not isinstance(path, str) or not path:
            return Decision(Refusal("malformed", f"{tool_name} without a path"))
        rule = _tool_path_rule(path, ctx, write=True)
        return Decision(Refusal(rule, tool_name) if rule else None)
    if tool_name in READ_TOOLS:
        for key in ("file_path", "path", "notebook_path", "pattern"):
            value = tool_input.get(key)
            if isinstance(value, str) and value:
                if key == "pattern" and not value.startswith(("/", "~")):
                    continue
                value = ctx.home + value[1:] if value.startswith("~") else value
                raw = value if value.startswith("/") else f"{ctx.cwd}/{value}"
                p = _norm(raw)
                bare = _realpath(raw if not any(c in raw for c in "*?[") else p)
                real = _mapped(bare, ctx.real_roots)
                if _credentials(p, ctx) or _credentials(real, ctx) or _credentials(bare, ctx):
                    return Decision(Refusal("credentials", tool_name))
                # a glob reaches whatever lies under its literal prefix (and that prefix's
                # real path); Grep and Glob recurse, so a directory above the transcripts or
                # a CLI home reaches them too
                cut = min([p.find(c) for c in "*?[" if c in p] or [len(p)])
                prefix = (p[:cut].rsplit("/", 1)[0] if cut < len(p) else p) or "/"
                prefixes = (prefix, _realpath(prefix))
                recursive = tool_name in ("Grep", "Glob") or cut < len(p)
                for rule, roots in (("transcripts", ctx.transcripts),
                                    ("vendor_home", ctx.vendor_homes)):
                    for t in roots:
                        if (_under(p, t) or _under(real, t) or _under(bare, t)
                                or (recursive and any(_under(t, x) or _under(x, t)
                                                      for x in prefixes))):
                            return Decision(Refusal(rule, tool_name))
        return Decision()
    command = tool_input.get("command")
    if tool_name in ("Bash", "Monitor") and "command" not in tool_input:
        return Decision(Refusal("malformed", f"{tool_name} without a command"))
    if "command" in tool_input:
        if not isinstance(command, str):
            return Decision(Refusal("malformed", "command is not a string"))
        return _check_command(command, ctx, bash=tool_name == "Bash")
    return Decision()


def check_command(command: str, ctx: Context, bash: bool = True) -> Decision:
    """A Bash (or Monitor) command: refused, or allowed with the session verb it runs"""
    _budget.reset()
    try:
        return _check_command(command, ctx, bash)
    except OverBudget as e:
        return Decision(Refusal("over_budget", str(e)))


def _check_command(command: str, ctx: Context, bash: bool) -> Decision:
    checker = _Checker(ctx, command)
    refusal = checker.shell(command, ctx.cwd, 0)
    if refusal:
        return Decision(refusal)
    if checker.apply_patch:
        return Decision(Refusal("apply_patch_shell"))
    if not checker.cluster_calls:
        return Decision()
    if not bash:
        return Decision(Refusal("cluster_not_simple", "only from the Bash tool"))
    words = checker.cluster_calls[0][1].words
    verb = words[1].text if len(words) > 1 else ""
    if not verb or verb in ("--version", "--help", "-h"):
        return Decision()
    if verb in SESSION_READS:
        return Decision()
    if verb not in ROLE_VERBS[ctx.role]:
        return Decision(Refusal("cluster_role", f"{ctx.role} may not call {verb}"))
    return Decision(verb=verb if verb in RECORDED_VERBS else None)


#: A bundle's own PreToolUse step, run before the guard: returns the (possibly rewritten)
#: tool input, or a Refusal. The guard always checks what the last step returned.
PreStep = Callable[[str, dict[str, Any]], "dict[str, Any] | Refusal"]
