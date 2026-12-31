# cluster hook protocol 1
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
  `/etc/gitconfig`). Paths resolve against the working directory the line has reached by `cd`
  (options skipped; CDPATH, `-` or an expansion make it unknown), through symlinks on disk;
  an `ln` (or `cp -s|-l`) whose source is guarded is refused, since the link would be. A write
  whose target holds an unknown expansion, or a relative one after an unknown `cd`, is refused
  when the line names a guarded name. Real paths decide: the working directory, a `cd`, a
  `git -C` and every target are taken where they really are (`cd lnk` is the link's target),
  read back in the names the rules use (`/private/tmp` is `/tmp` on macOS) and checked both as
  named and as they really are, so a link never turns a guarded place into an allowed name.
  `$TMPDIR` is a write area as `/tmp` is when it is the user's own private directory (no link,
  owned by the user, writable by no one else) outside the session's places and the cluster
  home; a temporary root never covers the cluster home (one made under `/tmp`).
- Names as the volume compares them: in the checks that refuse (guarded names, program names,
  the transcripts, logins, the cluster home), a path or program is compared case-folded and
  NFC-normalised (`.Claude`, `GIT`); never in the checks that allow (the session's own tree,
  its write area), so folding only ever refuses more.
- Git as a writer: the pathspecs of `git mv`, `checkout`, `restore` and `rm` (not `--cached`)
  and the output-path options (`--output`, `format-patch -o`/`--output-directory`,
  `archive -o`) are write targets; `git apply` / `am` and `patch` on a line naming a guarded
  path are refused; `git update-index`, `read-tree`, `checkout-index`, `hash-object -w`,
  `--git-dir` and `--work-tree` are refused outright.
- Aliases: sessions define none (`alias x=...`, `shopt -s expand_aliases`).
- Generated code: a shell, `source` or `.` reading a pipe, or `eval` / `bash -c` / a program
  word fed by a substitution, runs only what literal printers produce (`echo`, `printf`, `cat`
  of a here-document), decoded (`\\x67`, octal, `\\u`) and checked as commands; anything
  else (`base64 -d | sh`, `rev`, `tr`, `"$(<file)"`) is refused.
- Reads: the transcripts directory (`~/.claude/projects`, `$CLAUDE_CONFIG_DIR/projects`), with
  any tool; a recursive reader (`grep -r`, `rg`, `find`, `tar`, `cp -r`, `zip`, `rsync`,
  `ls -R`...) aimed at it, at a login or at any directory above them; one that follows links
  (`grep -R`, `rg -L`, `find -L`, `tar -h`, `cp -L`, `zip`...) has every link under its roots
  read by its real path; credentials (`~/.config/gh`, `~/.git-credentials`,
  `~/.config/git/credentials`, `~/.netrc`, `~/.ssh`, each Claude dir's `.credentials.json`, any
  `mcp-oauth-tokens.json`, a `.env` in a Claude dir), also through a link, by real path;
  anything in `$CLUSTER_HOME` outside the
  session's own area (a worker's or integrator's worktree, the lead's clone, the reviewer's
  clone and worktrees) and the pinned hooks. The project's `.claude/settings.json` and
  `.git/config` may be read.
- `jarvis` and `claude` (anything but `--version`/`--help`; also a binary under
  `claude/versions/`, `@anthropic-ai/claude-code`, `$(which claude)`), `python -m
  jarvis|cluster`: as a program, behind a wrapper or a package runner, and anywhere in text the
  guard cannot parse (interpreter code, an unparsed line), where `claude` as a word counts
  wherever it stands. A data program's argument (`grep -r claude src`, `rg claude`) is a
  word; behind an unknown program a later `claude` word is read as a run.
- zsh-only syntax (zsh is the shell Claude Code runs on macOS): parameter flags (`${(e)...}`),
  `$[...]`, `=prog`, a glob qualifier or `=(...)`, `>!`, zsh-only builtins (`setopt`,
  `zmodload`, `autoload`, `repeat`...), assignments to zsh's special parameters, `set -o` with
  a zsh option. In shell source only (an unquoted here-document's body included): never in a
  quoted here-document or `-c`/`-e` interpreter code, which zsh does not expand. A `(` that
  starts a command after a reserved word (`if (`, `time (`) is a subshell.
- Budgets: one call's checks have a time limit, links resolved and directory entries walked a
  count, the mention scan a size; over any of them the call is refused (`over_budget`). The
  hook itself has a hard deadline (`HOOK_DEADLINE_S`): a watchdog thread refuses the call and
  exits when it passes, even with the decision stuck in a system call.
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
unparseable line) is refused when it mentions a guarded target; a line whose here-document
is never closed is refused outright (`heredoc_unclosed`).

What this cannot stop (design 6), and does not pretend to: a script file, Makefile, test or
package script that pushes or merges (`bash push.sh`, `make release`, `npm test`), since only
the command line is read, not the files it runs; a git or gh alias already in the user's global
configuration; a value built in one tool call and used in another (a file written now, run
later); a write target or `cd` built from an expansion on a line that names no guarded name;
an extraction into the working directory (`unzip`, `python -m zipfile`) or a program's own
output file; a patch file's content (`git apply p.diff` on a line that names no guarded
path); a token already in the environment (`$GH_TOKEN`) used by Python or curl; anything a
program decides at run time.
Interpreter code fed from a here-document that only mentions `git push` as text is refused
anyway: the guard cannot tell data from code there. A session can forge a
`verb_calls` row from Python, since the store is writable by the user it runs as: a row is
evidence, not proof (the supervisor cross-checks the role at spawn). A workflow file committed
to the integration branch runs in hosted CI with the repository's secrets. The pre-push hooks,
the supervisor as sole merger and (where the plan allows) a ruleset on `main` are the other
layers.
"""

import dataclasses
import fnmatch
import functools
import inspect
import itertools
import os
import posixpath
import re
import stat
import subprocess
import time
import unicodedata
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from . import harness, roleverbs
from .ghcmd import CI_SKIP
from .hook_shell import (
    _IMPLICIT,
    HIDDEN_MARK,
    OPAQUE,
    WRITE_REDIRECTS,
    Command,
    Parsed,
    ParseError,
    UnclosedHeredoc,
    Word,
    ZshSyntax,
    assigning_words,
    assignment,
    brace_expansion,
    parse,
    substitutions,
    unproven_braces,
    unstable_names,
)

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
#: Mutating cluster lifecycle verbs a child subagent may never invoke (S8)
CHILD_REFUSED_VERBS = frozenset({
    "delivered", "ask", "send", "complete", "review", "judge",
    "task", "edge", "claim", "answer", "escalate", "withdraw", "draft",
})
#: The longest `cluster` command (the whole command, in characters) a Claude session may run
#: (`cluster_too_long`). Claude Code's own permission check can refuse a Bash command over
#: about 10,000 characters without saying why (docs/probes/2026-12-31-long-cluster-commands.md):
#: this limit stays below that and names the way out
MAX_CLUSTER_COMMAND = 9_000
#: Subagent-spawning tools refused to child subagents (max_depth = 1, S12)
SUBAGENT_SPAWN_TOOLS = frozenset({"Agent", "invoke_subagent", "define_subagent"})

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
    "path_unreadable": "a path the guard cannot read: a write target on a line naming a "
                       "guarded path, or an argument an expansion can point anywhere unseen "
                       "(`${x%/}`, `~+`, a name set by `read`, `$(...)` or `printf -v`), or a "
                       "path a disk lookup fails on",
    "transcripts": "the transcripts directory",
    "jarvis": "the cluster never calls jarvis",
    "signal_sender": "a signal to processes the guard cannot name, or that this session did "
                     "not start (pkill, killall, kill of 0, a negative pid, $PPID, $$, a "
                     "computed pid, a pid outside the session): it could stop the hook that "
                     "guards every session; kill a job (%1), $! or a pid this session started",
    "process_attach": "a debugger, tracer or injector that can attach to a running process "
                      "or run commands from its own command language (stdin, init files): it "
                      "could change or stop the hook that guards every session; a tracer "
                      "(strace, ltrace, dtruss) running its own program is allowed",
    "claude_child": "an unharnessed claude session: in code the guard cannot read, the name "
                    "counts wherever it stands; put such code in a file",
    "agy_child": "an unharnessed agy session: in code the guard cannot read, the name counts "
                 "wherever it stands; put such code in a file",
    "codex_child": "an unharnessed codex session: in code the guard cannot read, the name "
                   "counts wherever it stands; put such code in a file",
    "vendor_dir": "a session CLI's own state or configuration (the cluster's agy and codex "
                  "state, ~/.gemini, ~/.codex)",
    "vendor_config": "a directory in the tree a session CLI loads configuration from (agy: "
                     ".agents, .agent, _agents, _agent; for an agy session also the skill "
                     "roots other CLIs own: .claude/skills, ...; codex: .codex)",
    "foreign_root": ("a skill root another CLI owns ("
                     + ", ".join(dict.fromkeys(r for n in harness.VENDOR_FACTS
                                               for r in harness.hidden_roots(n)))
                     + "): hidden from this CLI's trees, so a change under it would be lost. "
                     "Change nothing there; report to your lead (`cluster send lead`) that "
                     "your task must change it, so the lead runs that change on a vendor "
                     "that owns the root"),
    "patch_unreadable": "a file patch whose files the guard cannot read",
    "program_unreadable": "a program the guard cannot read, on a line naming a guarded action",
    "role_no_edit": "this role edits nothing",
    "alias": "sessions define no aliases",
    "generated_code": "a shell or eval running code that is not literal text",
    "git_index_write": "git index and object plumbing (update-index, read-tree, "
                       "checkout-index, hash-object -w)",
    "role_no_pr_write": "this role opens, edits and reviews no PRs",
    "judge_blind": "a blind judge session may not query GitHub or network remotes",
    "cluster_not_simple": "a cluster command must be one simple command",
    "cluster_too_long": "Claude Code's own permission check can refuse a cluster command "
                        "this long: send the text with `cluster draft '<part>'`, in parts of "
                        "at most 8,000 characters, then run the verb with --draft in place "
                        "of the text",
    "cluster_role": "this role may not call that verb",
    "subagent_verb_refused": "a subagent may not invoke mutating cluster lifecycle verbs",
    "subagent_depth_exceeded": "a subagent may not spawn nested subagents (max_depth = 1)",
    "subagent_cap_exceeded": "subagent spawn cap exceeded",
    "forged_session": "the hook payload's session does not match this cluster session",
    "git_unreadable": "a git command the guard cannot read",
    "heredoc_unclosed": "a here-document the command never closes: the shell reads the rest "
                        "of the text as its body; end it with its delimiter alone on a line",
    "too_deep": "nested too deeply to check",
    "over_budget": "a call the guard cannot check within its time and size budgets",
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


class Unreadable(Exception):
    """A filesystem helper failed on a word (a NUL in it, a name the OS rejects): the call is
    refused as `path_unreadable`, never let through and never crashed out of the guard"""


def _fail_closed(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Any exception in a helper that touches the disk becomes `Unreadable`, named with the
    helper and the exception type; the budget's own refusal passes through as it is"""
    def wrap(e: Exception) -> Unreadable:
        return Unreadable(f"{fn.__name__} raised {type(e).__name__}")

    if inspect.isgeneratorfunction(fn):
        @functools.wraps(fn)
        def gen(*args: Any, **kwargs: Any) -> Any:
            try:
                yield from fn(*args, **kwargs)
            except (OverBudget, Unreadable):
                raise
            except Exception as e:  # noqa: BLE001 - fail closed on anything
                raise wrap(e) from e
        return gen

    @functools.wraps(fn)
    def call(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except (OverBudget, Unreadable):
            raise
        except Exception as e:  # noqa: BLE001 - fail closed on anything
            raise wrap(e) from e
    return call


TMP_ROOTS =("/tmp", "/var/tmp", "/dev/shm")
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
    #: gh's config dirs (`~/.config/gh`, `$XDG_CONFIG_HOME/gh`, `$GH_CONFIG_DIR`): its login
    gh_config_dirs: tuple[str, ...] = ()
    cdpath: bool = False
    #: (real path, path as named) of the session's places whose real path differs (`/tmp` is
    #: `/private/tmp` on macOS): a real path is read back in the names the rules use
    real_roots: tuple[tuple[str, str], ...] = ()
    #: (real path, path as named) of the guarded places whose real path differs (a home
    #: reached through a link): a real path under one is also read in the guarded name,
    #: for refusing only
    guarded_real: tuple[tuple[str, str], ...] = ()
    #: Every registered vendor's own directories, read and written by no session
    #: (`harness.vendor_guarded`)
    vendor_dirs: tuple[str, ...] = ()
    #: Paths at a tree's top level an installed vendor CLI loads configuration from
    #: (`VendorFacts.tree_roots`, as `found_roots` reads them): created by no session
    vendor_roots: tuple[str, ...] = ()
    #: Those of `vendor_roots` the session's own vendor hides from its trees and does not
    #: own (`harness.hidden_roots`, all of them): a write under one is `foreign_root`, not
    #: `vendor_config`, so the session reports to its lead instead of dropping the change
    foreign_roots: tuple[str, ...] = ()
    #: The tree tops such a CLI runs in: the clone and every task worktree of the cluster
    tree_tops: tuple[str, ...] = ()
    #: agy is installed (on PATH) or this is an agy session: `agy_child` applies
    agy_cli: bool = True
    #: Every registered vendor's login files (`credentials`)
    vendor_logins: tuple[str, ...] = ()
    #: (name, value) of the `harness.SHELL_VARS` the session's shell has
    shell_vars: tuple[tuple[str, str], ...] = ()
    #: `harness.SHELL_VARS` names the guard has no value for and the vendor does not scrub:
    #: a word using one is refused
    shell_unknown: tuple[str, ...] = ()
    #: Programs the session's vendor runs as a file patch (`VendorFacts.shell_patch`; a vendor
    #: the guard has no facts for: every vendor's): each file a patch names is a write
    patch_programs: tuple[str, ...] = ()
    #: The session's own state dir in the cluster home (`<state dir>/<cluster id>/<session
    #: id>/`, from its identity) and the regex of its vendor's saved tool outputs in it
    #: (`VendorFacts.saved_output`): empty but for a session of such a vendor (`own_output`)
    saved_output: tuple[str, str] = ("", "")
    #: True when the hook payload carries a child subagent marker (S8, S12)
    is_child: bool = False
    #: True when this reviewer session is an isolated blind experiment judge (E10)
    is_judge: bool = False
    #: The session's vendor CLI (`CLUSTER_VENDOR`; a Claude session's hook has none)
    vendor: str = "claude"

    @property
    def variables(self) -> dict[str, str]:
        """Every variable the guard expands, with the session shell's value; any other one is
        unknown (OPAQUE) where a path is judged, never empty"""
        return {**dict(self.shell_vars), "HOME": self.home, "CLUSTER_HOME": self.cluster_home,
                "PWD": self.cwd, "CLUSTER_BRANCH": self.branch, "CLUSTER_ROLE": self.role,
                "CLUSTER_SESSION": self.session}


def _norm(path: str) -> str:
    p = posixpath.normpath(path)
    return "/" + p.lstrip("/") if p.startswith("//") else p


def context(env: Mapping[str, str], cwd: Any = None, *, is_child: bool = False) -> Context:
    """The session's identity from the hook's environment (CLUSTER_* come from the settings
    file, 3.6); IdentityError when it does not name a cluster session"""
    role = env.get("CLUSTER_ROLE", "")
    session = env.get("CLUSTER_SESSION", "")
    branch = env.get("CLUSTER_BRANCH", "")
    home_dir = env.get("CLUSTER_HOME", "")
    if role not in ROLES or not session or not branch or not home_dir.startswith("/"):
        raise IdentityError("no cluster identity in the hook environment")
    parts = branch.split("/")
    is_judge = False
    ch = _norm(home_dir)
    if role in PUSHERS:
        if len(parts) != 3 or parts[0] != "work" or not all(parts):
            raise IdentityError(f"a {role} runs on work/<cluster>/<task>, not {branch!r}")
        # a reopened task's branch is `<task>-r<n>` (design 3.11); its worktree is the task's
        cluster_id, task_id = parts[1], re.sub(r"-r[0-9]+$", "", parts[2])
        base = f"{ch}/clusters/{cluster_id}"
        own: tuple[str, ...] = (f"{base}/wt/{task_id}",)
        write_area = (own[0], *TMP_ROOTS)
        tree_tops: tuple[str, ...] = (f"{base}/clone", f"{base}/wt/{OPAQUE}")
    elif role == "reviewer" and parts[0] == "judge":
        # Blind cold judge (E10): `judge/<k-id>/<exp_id>/<judgement_id>` (or 3-part without k-id)
        if (len(parts) == 4 and _CLUSTER_ID.fullmatch(parts[1])
                and _EXP_ID.fullmatch(parts[2]) and _JUDGE_ID.fullmatch(parts[3])):
            cluster_id, exp_id, judge_id = parts[1], parts[2], parts[3]
        elif (len(parts) == 3 and _EXP_ID.fullmatch(parts[1])
              and _JUDGE_ID.fullmatch(parts[2])):
            cluster_id, exp_id, judge_id = "", parts[1], parts[2]
        else:
            raise IdentityError(f"bad judge branch {branch!r}")
        task_id = None
        is_judge = True
        judge_root = f"{ch}/experiments/{exp_id}/judge/{judge_id}"
        own = (f"{judge_root}/tree", f"{judge_root}/inputs")
        write_area = TMP_ROOTS
        tree_tops = (f"{judge_root}/tree",)
    else:
        if len(parts) < 2 or parts[0] not in ("cluster", "work") or not all(parts):
            raise IdentityError(f"no cluster id in {branch!r}")
        cluster_id, task_id = parts[1], None
        base = f"{ch}/clusters/{cluster_id}"
        if role == "lead":
            own = (f"{base}/clone",)
            write_area = TMP_ROOTS
        else:
            own = (f"{base}/clone", f"{base}/wt")
            write_area = TMP_ROOTS
        tree_tops = (f"{base}/clone", f"{base}/wt/{OPAQUE}")
    # the user's home and Claude's config dir come from the hook command line (compose:
    # `--user-home`, `--config-dir`); what the process inherited only adds guarded dirs
    inherited = _norm(env.get("HOME") or os.path.expanduser("~"))
    given_home = env.get("CLUSTER_USER_HOME", "")
    user_home = _norm(given_home) if given_home.startswith("/") else inherited
    homes = list(dict.fromkeys([user_home, inherited]))
    # every vendor's declarations (`harness.VENDOR_FACTS`: data, no vendor module on the
    # hook's path), from the session's guard inputs (`harness.GUARD_FLAGS`: the same for a
    # Claude and an agy session of one supervisor)
    vendor_dirs, vendor_roots, vendor_logins, config_dirs = harness.vendor_guarded(
        ch, homes, env)
    claude_dirs = [_norm(d) for d in config_dirs]
    git_dirs = [f"{h}/.config/git" for h in homes]
    gh_dirs = [f"{h}/.config/gh" for h in homes]
    if env.get("XDG_CONFIG_HOME", "").startswith("/"):
        git_dirs.append(_norm(env["XDG_CONFIG_HOME"]) + "/git")
        gh_dirs.append(_norm(env["XDG_CONFIG_HOME"]) + "/gh")
    if env.get("GH_CONFIG_DIR", "").startswith("/"):
        gh_dirs.append(_norm(env["GH_CONFIG_DIR"]))
    # TMPDIR (macOS: /var/folders/.../T) is a write area as /tmp is, when it is the user's
    # own private directory and lies neither at nor above the session's places nor in the
    # cluster home
    tmpdir = env.get("TMPDIR", "")
    if tmpdir.startswith("/") and _norm(tmpdir) != "/":
        t = _norm(tmpdir)
        if (not any(_under(a, t) for a in (user_home, ch, *own)) and not _under(t, ch)
                and _private_dir(t)):
            write_area = (*write_area, t)
    here = _norm(cwd) if isinstance(cwd, str) and cwd.startswith("/") else own[0]
    transcripts = [d + "/projects" for d in claude_dirs]
    vendor_dirs = tuple(_norm(d) for d in vendor_dirs)
    guarded = [*transcripts, *claude_dirs, *git_dirs, *gh_dirs,
               *(f"{h}/{n}" for h in homes for n in (".ssh", ".git-credentials", ".netrc"))]
    real_roots = _real_roots(ch, [*own, *write_area], guarded)
    # the directory the command really runs in (a link in the tree to another task's
    # worktree is that worktree), named as the rules name it
    here = _mapped(_place_realpath(here), real_roots)
    path = env.get("PATH") or os.environ.get("PATH") or ""
    found = {n for n, f in harness.VENDOR_FACTS.items()
             if env.get("CLUSTER_VENDOR") == n or harness.cli_installed(f.cli, path, user_home)}
    # a root other vendors own too (`.claude/skills`) only to the CLI's own sessions; and
    # every root the session's vendor hides from its trees (`harness.hidden_roots`, the
    # `foreign_root` backstop), whichever vendor declares it, installed or not
    hidden = harness.hidden_roots(env.get("CLUSTER_VENDOR"))
    vendor_roots = tuple(dict.fromkeys([*(r for n, f in harness.VENDOR_FACTS.items()
                                          if n in found for r in f.tree_roots
                                          if r not in f.session_roots
                                          or env.get("CLUSTER_VENDOR") == n), *hidden]))
    # only a known vendor's own scrub list is unset in its shell: a vendor the guard has no
    # facts for has every guard input expanded (fail closed), never "all unset"
    facts = harness.VENDOR_FACTS.get(env.get("CLUSTER_VENDOR") or "claude")
    unset = facts.shell_scrub if facts is not None else ()
    shell_vars = tuple((k, _norm(env[k])) for k in harness.SHELL_VARS
                       if k not in unset and env.get(k, "").startswith("/"))
    shell_unknown = tuple(k for k in harness.SHELL_VARS
                          if k not in unset and k not in dict(shell_vars))
    patch_programs = facts.shell_patch if facts is not None else tuple(dict.fromkeys(
        p for f in harness.VENDOR_FACTS.values() for p in f.shell_patch))
    # the session's own saved outputs: its state dir named from its identity alone, never
    # from a path a tool call gives, and only for ids of the shape the cluster mints
    saved = ("", "")
    if (facts is not None and facts.saved_output and facts.state_dirs
            and _CLUSTER_ID.fullmatch(cluster_id) and _SESSION_ID.fullmatch(session)):
        saved = (f"{facts.state_dirs[0]}/{cluster_id}/{session}/", facts.saved_output)
    return Context(
        role=role, session=session, branch=branch, cluster_home=ch, home=user_home, cwd=here,
        cluster_id=cluster_id, task_id=task_id, own=own,
        transcripts=tuple(dict.fromkeys(transcripts)),
        write_area=write_area, claude_dirs=tuple(dict.fromkeys(claude_dirs)),
        git_config_dirs=tuple(dict.fromkeys(git_dirs)), cdpath=bool(env.get("CDPATH")),
        gh_config_dirs=tuple(dict.fromkeys(gh_dirs)),
        # the agy state is in the cluster home: not a mark against the cluster home's own pair
        real_roots=real_roots, guarded_real=_guarded_real([*guarded, *vendor_dirs]),
        vendor_dirs=vendor_dirs, vendor_roots=vendor_roots,
        foreign_roots=hidden,
        vendor_logins=tuple(_norm(f) for f in vendor_logins), shell_vars=shell_vars,
        shell_unknown=shell_unknown, patch_programs=patch_programs,
        tree_tops=tree_tops, agy_cli="agy" in found,
        saved_output=saved, is_child=is_child, is_judge=is_judge,
        vendor=env.get("CLUSTER_VENDOR") or "claude")


#: A cluster id, session id, experiment id and judgement id as `ids.new_id` / `expfile` mint them
_CLUSTER_ID = re.compile(r"k-[0-9a-f]{8}")
_SESSION_ID = re.compile(r"s-[0-9a-f]{8}")
_JUDGE_ID = re.compile(r"j-[0-9a-f]{8}")
_EXP_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


def own_output(path: str, ctx: Context) -> bool:
    """`path`, as a Read gives it, is one of the session's own saved tool outputs
    (`VendorFacts.saved_output`): the one read under `vendor_dir` any session gets. Exactly:
    an absolute path spelled as it is (no `..`, `.`, `//`, `~`, case variant) under the
    session's own state dir as its identity names it, in the cluster home as given or by its
    real path (agy names the real one: `layout.home_dir` resolves it), the whole rest
    matching the vendor's pattern. Physically: no link below the cluster home on the way (the
    path's real path is the cluster home's real path plus the same rest), and the file is a
    regular file of the user's with one name (no hard link to another file). Anything else
    is judged by the read rules as before (`vendor_dir`)"""
    rel, pattern = ctx.saved_output
    if not rel or _norm(path) != path:
        return False
    ch = ctx.cluster_home
    real_ch = _place_realpath(ch)
    for home in dict.fromkeys((ch, real_ch)):
        own = f"{home}/{rel}"
        if (path.startswith(own) and re.fullmatch(pattern, path[len(own):])
                and _realpath(path) == real_ch + path[len(home):]):
            break
    else:
        return False
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and st.st_uid == os.getuid()


def own_prompt(path: str, ctx: Context) -> bool:
    """`path`, as a Read gives it, is a non-judge session's own overflow prompt file
    (`sessions.prompt_path`: `<cluster_home>/clusters/<cluster_id>/prompts/<session_id>.md`).
    Exact canonical absolute path only (no `..`, `.`, `//`, `~`, case variant); when present on
    disk it must not traverse a symlink below the cluster home and must be a single-link regular
    file owned by the user."""
    if ctx.is_judge or not ctx.cluster_id or not ctx.session or _norm(path) != path:
        return False
    if not (_CLUSTER_ID.fullmatch(ctx.cluster_id) and _SESSION_ID.fullmatch(ctx.session)):
        return False
    rel = f"clusters/{ctx.cluster_id}/prompts/{ctx.session}.md"
    ch = ctx.cluster_home
    real_ch = _place_realpath(ch)
    for home in dict.fromkeys((ch, real_ch)):
        if path == f"{home}/{rel}":
            if _realpath(path) != f"{real_ch}/{rel}":
                return False
            try:
                st = os.lstat(path)
            except FileNotFoundError:
                return True
            except OSError:
                return False
            return stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and st.st_uid == os.getuid()
    return False


#: The patch format's markers, exactly (Codex 0.174.0's `apply_patch` grammar, the one its
#: tool description gives the model). Codex's own parser is more lenient (it trims a line
#: before matching a marker): every form other than this one is refused, never read
_PATCH_HEADER = re.compile(r"\*\*\* (Add File|Update File|Delete File|Move to): (\S(?:.*\S)?)")
_PATCH_HUNK_LINE = re.compile(r"(?:[+\- ].*|@@|@@ .+)")


def _patch_targets(body: str) -> tuple[list[tuple[bool, str]], str | None]:
    """(removed, path) for every file a patch names, or why the guard cannot read it. Exact or
    refused: the canonical form only (`_PATCH_HEADER`), with `*** Begin Patch` the first line
    and `*** End Patch` the last (one final newline allowed); an added file's lines all `+`;
    an update's lines `+`, `-`, ` `, `@@` or `*** End of File`, `*** Move to:` only right after
    its header; any other line, a line that is a marker once trimmed (` *** Add File: x`),
    a carriage return, an undecodable byte, or no file at all: unreadable"""
    if "\r" in body or "\ufffd" in body:
        return [], "a carriage return or an undecodable byte"
    text = body[:-1] if body.endswith("\n") else body
    lines = text.split("\n")
    if len(lines) < 2 or lines[0] != "*** Begin Patch" or lines[-1] != "*** End Patch":
        return [], "not framed by *** Begin Patch and *** End Patch"
    targets: list[tuple[bool, str]] = []
    # "": start; "add": after Add File; "update": after Update File (Move to allowed next);
    # "moved": after Move to; "change": after a hunk line; "delete": after Delete File;
    # "eof": after *** End of File
    state = ""
    added = 0
    for n, line in enumerate(lines[1:-1], 2):
        m = _PATCH_HEADER.fullmatch(line)
        if m and m.group(1) != "Move to":
            if state == "add" and not added:
                return [], f"line {n}: an added file with no line"
            if state in ("update", "moved"):
                return [], f"line {n}: an updated file with no hunk line"
            kind, path = m.group(1), m.group(2)
            if len(path) > 4096:
                return [], f"line {n}: path too long"
            targets.append((kind == "Delete File", path))
            state = {"Add File": "add", "Update File": "update", "Delete File": "delete"}[kind]
            added = 0
        elif m:
            if state != "update":
                return [], f"line {n}: *** Move to: not right after *** Update File:"
            path = m.group(2)
            if len(path) > 4096:
                return [], f"line {n}: path too long"
            targets.append((False, path))
            state = "moved"
        elif line.lstrip().startswith("***"):
            if line == "*** End of File" and state == "change":
                state = "eof"
                continue
            return [], f"line {n}: a marker the guard does not read exactly ({line[:80]!r})"
        elif state == "add" and line.startswith("+"):
            added += 1
        elif state in ("update", "moved", "change") and _PATCH_HUNK_LINE.fullmatch(line):
            state = "change"
        else:
            return [], f"line {n}: not a line of the patch format ({line[:80]!r})"
    if state == "add" and not added:
        return [], "an added file with no line"
    if state in ("update", "moved"):
        return [], "an updated file with no hunk line"
    if not targets:
        return [], "no file"
    return targets, None


def _at_or_above_top(p: str, ctx: "Context") -> bool:
    """`p` (folded, absolute) is a tree's top, or a directory above one"""
    pc = p.rstrip("/").split("/")
    for top in ctx.tree_tops:
        tc = top.split("/")
        if len(pc) <= len(tc) and all(a == b or b == OPAQUE for a, b in zip(pc, tc,
                                                                            strict=False)):
            return True
    return False


#: Programs that never run an argument as code, each with the option words it may carry:
#: `(regex, takes)`, a full match of the option word, and the options whose next word is
#: their value (anything else, an abbreviated long option included, is judged as written).
#: For these alone a guard input named in quoted text is no use of it. The audit, by entry
#: (options that run a program, read a file or write; what is kept), from the installed
#: tools' help (ugrep 7.8.4 as `grep` here, BSD grep 2.6.0, rg 15.1.0, git's man pages):
#:   echo        none                                   -n -e -E
#:   grep/e/f    ugrep's --filter, --pager, --view,     short flags of no argument, -e,
#:               --config (run or load commands);       -A/-B/-C N, --include=, --exclude=,
#:               -f FILE reads patterns                 --exclude-dir= (globs: names only)
#:   rg          --pre, --pre-glob, --hostname-bin run  the same short flags, -e, -A/-B/-C N,
#:               programs; -z runs decompressors        -g GLOB, -t TYPE, --hidden
#:   ls          none                                   any short flags
#:   cat         none                                   -b -e -n -s -t -u -v
#:   wc          --files0-from=F reads the names of     -c -l -m -w -L
#:               the files to read from F (never judged)
#:   cut         none                                   -b/-c/-f LIST, -d DELIM, -s, -n, -w
#:   git commit  hooks run the repo's own code (never   -m[…] -a -q --amend --no-edit
#:               the argument); -e/--edit an editor;    --allow-empty
#:               -F/--template read files; -S gpg
#:   git log     --ext-diff, --textconv run drivers;    -S… -G… --grep[=…] --oneline -n…
#:               -p may run a configured diff; a pager  -<n> --all -i, --format=/--pretty=
#:               from config or the environment;        without %G (the %G placeholders
#:               --output=F writes F; --show-signature  run gpg to verify a signature)
#:               and %G… run gpg
#:   any other git subcommand, or a git option before one (`git -C x`): not listed
#:   sort        --compress-program runs a program      not listed
#:   uniq        writes its second operand, a write the not listed
#:               path rules would judge as a read
#: `--` ends the options: every word after it is an operand. An option's value is a word
#: like any other, so it too must be plain (`_plain`).
#: What each does with its stdin and its file operands, the ways a relaxed command's text
#: reaches another command of the line (a pipe, a file a redirection wrote): echo, ls, git
#: commit and git log (without --stdin, not listed) never read stdin; grep, rg, cat, wc,
#: cut, head and tail read it, and their file operands, as data and print it or a count.
#: None runs a file operand. A file a redirection writes is judged by the path rules (a
#: write to `.git/hooks` or `.git/config` is refused), and every word of the line by them.
#: Any assignment before a command (`GIT_PAGER=...`) makes the line not literal.
_GREP_OPTS = (r"-[rRnilLcvwxEFshHoq]+|-e|-[ABC]\d*|--(include|exclude|exclude-dir)=.+",
              frozenset({"-e", "-A", "-B", "-C"}))
_LITERAL_PROGRAMS: dict[str, tuple[str, frozenset[str]]] = {
    "echo": (r"-[neE]+", frozenset()),
    "grep": _GREP_OPTS, "egrep": _GREP_OPTS, "fgrep": _GREP_OPTS,
    "rg": (r"-[nilLcvwxFsHoq]+|-e|-[ABC]\d*|-[gt]|--hidden",
           frozenset({"-e", "-A", "-B", "-C", "-g", "-t"})),
    "ls": (r"-[A-Za-z1@]+", frozenset()),
    "cat": (r"-[benstuv]+", frozenset()),
    "wc": (r"-[clmwL]+", frozenset()),
    "cut": (r"-[bcf]([\d,-]+)?|-d.?|-[snw]+", frozenset({"-b", "-c", "-f", "-d"})),
}
_LITERAL_GIT: dict[str, tuple[str, frozenset[str]]] = {
    # `-m<message>` stuck: git takes the rest of the word as the message
    "commit": (r"-(a|q|aq)?m.*|-a|-q|--amend|--no-edit|--allow-empty",
               frozenset({"-m", "-am", "-qm", "-aqm"})),
    "log": (r"-S.*|-G.*|--grep(=.*)?|--oneline|-n\d*|-\d+|--all|-i"
            r"|--(format|pretty)=(?!.*%G).*", frozenset({"--grep", "-n"})),
}
#: Commands a literal line may hold with any options: none of their options runs a program,
#: reads a file as code or writes (`cd -P/-L/-e/-@`; `head`/`tail` `-n -c -q -v`, `tail`'s
#: `-f -F --pid -s --retry` only wait and print)
_LITERAL_FREE = frozenset({"cd", "head", "tail"})


def _listed_command(words: list[str]) -> bool:
    """`words` (the command's program word first) is one of `_LITERAL_FREE`, or a program of
    `_LITERAL_PROGRAMS` or a `_LITERAL_GIT` git subcommand carrying only the option words
    listed for it (a full match; the word after one of its `takes` is that option's value,
    every word after `--` an operand). Every command of a literal line must pass: a relaxed
    command's text reaches the others through a pipe or a file a redirection wrote (#80
    review: `echo '…' | git rebase -x sh` ran it)"""
    if not words:
        return False
    prog, args = words[0], words[1:]
    if prog in _LITERAL_FREE:
        return True
    if prog == "git":
        if not args or args[0] not in _LITERAL_GIT:
            return False  # `git -C x …`, `git --exec-path=…`: a git option before it
        (opts, takes), rest = _LITERAL_GIT[args[0]], args[1:]
    elif prog in _LITERAL_PROGRAMS:
        (opts, takes), rest = _LITERAL_PROGRAMS[prog], args
    else:
        return False
    after_arg = False  # the word after an option that takes one: its value
    for a in rest:
        if a == "--" and not after_arg:
            return True  # what follows is operands (`git log -- src`)
        if a.startswith("-") and not after_arg:
            if not re.fullmatch(opts, a):
                return False
            after_arg = a in takes
        else:
            after_arg = False
    return True


#: Redirections a literal line may carry: to and from a plain file, and a descriptor's copy
#: (`>&2`, `2>&1`: a digit, no file)
_LITERAL_REDIRECTS = frozenset({">", ">>", "<"})
_LITERAL_DUPS = frozenset({">&", "<&"})
#: `$NAME`, `${NAME...}` of a `harness.SHELL_VARS` name
_SHELL_VAR_USE = re.compile(r"\$\{?(" + "|".join(harness.SHELL_VARS) + r")(?![\w])")


def _root_at_top(comps: list[str], ctx: "Context") -> str | None:
    """The vendor root `comps` (a folded path) names at the top of a tree a vendor CLI runs
    in, or something under it: `<tree>/.agents/...`, `<tree>/.claude/skills/...`; None for
    `<tree>/src/pkg/_agent` (agy reads the tree's top level only, `agy.found_roots`)"""
    for top in ctx.tree_tops:
        t = top.split("/")
        if len(comps) <= len(t) or any(a != b for a, b in zip(t, comps, strict=False)
                                       if a != OPAQUE):
            continue
        rest = comps[len(t):]
        for r in ctx.vendor_roots:
            rc = r.split("/")
            if rest[:len(rc)] == rc:
                return r
    return None


@functools.lru_cache(maxsize=1024)
@_fail_closed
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
    return stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid() and not st.st_mode & 0o022


def _real_roots(ch: str, places: Iterable[str], guarded: Iterable[str]
                ) -> tuple[tuple[str, str], ...]:
    """(real path, name) of the cluster home and of the write areas outside it whose real
    path differs. Never a place inside the cluster home (the cluster home's own pair names
    those consistently: a task's tree made a link to another's maps to the other's name),
    and never one whose real path is at, under or above a guarded place: a real path is only
    renamed, never laundered into an allowed name"""
    marks = set()
    for g in guarded:
        marks.add(_norm(g))
        marks.add(_place_realpath(g))
    out = []
    for t in dict.fromkeys([ch, *places]):
        if t != ch and _under(t, ch):
            continue
        r = _place_realpath(t)
        if r == t or any(_under(r, m) or _under(m, r) for m in marks):
            continue
        out.append((r, t))
    return tuple(sorted(out, key=lambda x: -len(x[0])))


def _guarded_real(guarded: Iterable[str]) -> tuple[tuple[str, str], ...]:
    out = {(r, _norm(g)) for g in guarded if (r := _place_realpath(g)) != _norm(g)}
    return tuple(sorted(out, key=lambda x: -len(x[0])))


def _mapped(real: str, real_roots: tuple[tuple[str, str], ...]) -> str:
    """A real path under one of the session's places, named as the place is named"""
    for r, t in real_roots:
        if _under(real, r):
            return t + real[len(r):]
    return real


@_fail_closed
def _physical(raw: str, ctx: "Context") -> str:
    """Where `raw` really is: its real path with `..` applied physically (after a link, `..`
    is the link target's parent, as the kernel takes it), named in the rules' names"""
    return _mapped(_realpath(raw), ctx.real_roots)


@_fail_closed
def _real_rule(real: str, ctx: "Context", write: bool) -> str | None:
    """The rule a resolved path breaks, read both as named (`_mapped`) and as it is, plus
    through `guarded_real`: the renamed form never stands alone in the decision (only "outside
    the write area" is left to the renamed form, which is what the renaming is for)"""
    named = _mapped(real, ctx.real_roots)
    rule = path_rule(named, ctx, write)
    if rule is None and named != real:
        rule = path_rule(real, ctx, write)
        if rule in ("write_outside", "role_no_edit"):
            rule = None
    guarded = _mapped(real, ctx.guarded_real)
    if rule is None and guarded != real:
        rule = path_rule(guarded, ctx, write)
        if rule in ("write_outside", "role_no_edit"):
            rule = None
    return rule


@_fail_closed
def _physical_rule(raw: str, ctx: "Context", write: bool) -> str | None:
    """The rule `raw`'s real path breaks (`_real_rule`)"""
    return _real_rule(_realpath(raw), ctx, write)


def _write_target_rule(p: str, raw: str, ctx: "Context") -> str | None:
    """The rule a write to `raw` (`p` its lexical form) breaks: as written, then where it
    really is. Only "outside the write area" defers to the real path: a temporary root named
    by its real spelling (`/private/tmp/x`, `/private/var/folders/.../T/x` on macOS) is the
    root, judged by `_physical_rule` in the rules' names; every other refusal as written
    stands. The real path only allows what the name with just its parent resolved allows
    too, whatever the name as written gives: a write acts on the last component itself
    (`mv`, `ln -sf`, `rm`, `sed -i` replace or remove a link), so `~/.bashrc -> /tmp/t`
    stays outside, written as itself or through a link to the home (`/tmp/o -> ~`,
    `/tmp/o/.bashrc`)"""
    rule = path_rule(p, ctx, write=True)
    if rule in (None, "write_outside") and OPAQUE not in p and OPAQUE not in raw:
        rule = _physical_rule(raw, ctx, write=True)
        if rule is None:
            head, _, name = raw.rstrip("/").rpartition("/")
            if name not in ("", ".", ".."):
                parent = _realpath(head or "/").rstrip("/") + "/" + name
                rule = _real_rule(parent, ctx, write=True)
    elif rule in (None, "write_outside") and not p.startswith(OPAQUE):
        if OPAQUE in raw and re.search(r"/\.\.(?:/|$)", raw[raw.index(OPAQUE):]):
            return "path_unreadable"
        for src in dict.fromkeys((p, raw)):
            if not src.startswith("/") or OPAQUE not in src:
                continue
            before = src[:src.index(OPAQUE)]
            if before.endswith("/"):
                prefix = before.rstrip("/") or "/"
                rule = _write_target_rule(_norm(prefix), prefix, ctx)
            else:
                for m in _glob_walk(before + "*", create=False):
                    rule = _write_target_rule(_norm(m), m, ctx)
                    if rule:
                        break
                if not rule:
                    prefix = before.rsplit("/", 1)[0] or "/"
                    rule = _write_target_rule(_norm(prefix), prefix, ctx)
            if rule:
                break
    return rule


@functools.lru_cache(maxsize=64)
def _transcripts_folded(ctx: "Context") -> tuple[str, ...]:
    """The transcripts folded, as given and by real path, for a deny check: a case variant of
    their real spelling (a config dir given through a link) is them on a folding volume"""
    return tuple(dict.fromkeys(_fold(x) for t in ctx.transcripts
                               for x in (t, _place_realpath(t))))


@functools.lru_cache(maxsize=4096)
@_fail_closed
def _read_physical_rule(raw: str, ctx: "Context") -> str | None:
    """`_physical_rule` for a read, once per path per process"""
    return _physical_rule(raw, ctx, write=False)


def _fold(text: str) -> str:
    """A name as a case-insensitive, normalising volume compares it (macOS: APFS and HFS+
    take `.Claude`, `.GIT` and an NFD spelling for `.claude`, `.git` and the NFC one). Used
    only where a match refuses: on a case-sensitive volume it then only refuses more"""
    return unicodedata.normalize("NFC", text).casefold()


@functools.lru_cache(maxsize=64)
def _folded(ctx: "Context") -> "Context":
    """`ctx` with every path folded (`_fold`), for the checks that refuse"""
    def f(v: Any) -> Any:
        if isinstance(v, str):
            return _fold(v)
        if isinstance(v, tuple):
            return tuple(_fold(x) if isinstance(x, str) else x for x in v)
        return v
    return dataclasses.replace(ctx, **{k.name: f(getattr(ctx, k.name))
                                      for k in dataclasses.fields(ctx)
                                      if k.name not in ("role", "session", "branch",
                                                        "cluster_id", "task_id",
                                                        "real_roots", "guarded_real")})


# -- budgets: hook-time work driven by what the session wrote is bounded; over a budget the
# call is refused (`over_budget`), never allowed

#: Wall-clock seconds for one tool call's checks, checked between steps (cooperative)
CHECK_DEADLINE_S = 5.0
#: The hard deadline of one pre-tool `cluster hook` run, decision and store access included:
#: a watchdog thread (`hook.main`) refuses the call and exits when it passes, so a lookup
#: that never returns (a hung network mount) cannot outlast the CLI's hook timeout
HOOK_DEADLINE_S = 8.0
#: Directory entries a link-following reader's walk may visit in one call (one `scandir` per
#: directory, no `stat` per entry: about 2.5 s for a million on a warm macOS disk; the 5 s
#: check deadline still bounds a slow one). Past it, the reader is told to read without
#: following links
MAX_WALK_ENTRIES = 1_000_000
#: Real paths resolved for one call (each may touch the disk, a mount or the network)
MAX_REALPATHS = 4096
#: Characters of text the mention scan reads (interpreter code, unparseable lines)
MAX_SCAN = 1_000_000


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
        if self.entries > MAX_WALK_ENTRIES:
            raise OverBudget(f"a walk lists more than {MAX_WALK_ENTRIES} entries")
        if self.realpaths > MAX_REALPATHS:
            raise OverBudget(f"more than {MAX_REALPATHS} paths to resolve")
        if time.monotonic() > self.deadline:
            raise OverBudget(f"checks take more than {CHECK_DEADLINE_S}s")


_budget = _Budget()


@_fail_closed
def _realpath(p: str) -> str:
    _budget.spend(realpaths=1)
    return os.path.realpath(p)


# -- paths


def _under(p: str, root: str) -> bool:
    return p == root or p.startswith(root.rstrip("/") + "/")


def _in_write_area(p: str, ctx: Context) -> bool:
    """`p` lies in the session's write area (compared exactly: an allow-list). A temporary
    root never covers the cluster home (one made under `/tmp`): there only a place of the
    write area inside it counts (a pusher's own tree)"""
    ch = ctx.cluster_home
    inside = _under(p, ch)
    return any(_under(p, a) and (not inside or _under(a, ch)) for a in ctx.write_area)


def trusted_program(name: str, path: str, ctx: Context) -> str | None:
    """`name` on `path` as the hook runs it: only from absolute directories no session can
    write (none in the write area, the cluster home or a temporary root, by their real paths
    too), so a session cannot plant a program the hook then runs; None when there is none"""
    for d in path.split(os.pathsep):
        if not d.startswith("/"):
            continue
        real = os.path.realpath(d)
        if any(_in_write_area(x, ctx) or _under(x, ctx.cluster_home)
               or any(_under(x, t) for t in TMP_ROOTS) for x in (d, real)):
            continue
        exe = os.path.join(d, name)
        if os.path.isfile(exe) and os.access(exe, os.X_OK):
            return exe
    return None


#: A login wherever it lies (Claude's MCP OAuth tokens)
LOGIN_FILES = frozenset({"mcp-oauth-tokens.json"})
#: Rules that refuse a read (the rest refuse only writes, or are the cluster home's)
READ_GUARDED = frozenset({"transcripts", "credentials", "vendor_dir"})
#: Rules that refuse a read for a blind judge session (confined strictly to `ctx.own`)
_JUDGE_READ_GUARDED = READ_GUARDED | frozenset({"cluster_home", "pinned_hooks"})


def _read_guarded(ctx: Context) -> frozenset[str]:
    return _JUDGE_READ_GUARDED if ctx.is_judge else READ_GUARDED


def _judge_outside_own(folded_path: str, ctx: Context) -> bool:
    """True when `folded_path` is at/above `cluster_home` or inside `cluster_home` outside
    `ctx.own` (confines blind judge globs and recursive reads strictly to `ctx.own`)"""
    fchs = {_fold(ctx.cluster_home), _fold(_place_realpath(ctx.cluster_home))}
    fowns = tuple({_fold(o) for o in ctx.own} | {_fold(_place_realpath(o)) for o in ctx.own})
    return any(
        _under(fch, folded_path)
        or (_under(folded_path, fch) and not any(_under(folded_path, fo) for fo in fowns))
        for fch in fchs
    )


def _judge_glob_braces_unsafe(value: str) -> bool:
    """True when a judge `Glob` pattern starts with `{`, has unbalanced/nested braces, or
    places `/`, `~`, or `..` inside a brace group (or `..` alongside braces)."""
    if value.startswith("{"):
        return True
    if "{" not in value and "}" not in value:
        return False
    if ".." in value:
        return True
    depth = 0
    in_group: list[str] = []
    for ch in value:
        if ch == "{":
            if depth > 0:
                return True
            depth = 1
            in_group = []
        elif ch == "}":
            if depth != 1:
                return True
            body = "".join(in_group)
            if "/" in body or "~" in body or ".." in body:
                return True
            depth = 0
        elif depth == 1:
            in_group.append(ch)
    return depth != 0


def _credentials(p: str, ctx: Context) -> bool:
    """Whether `p` is a login (compared folded: a deny check)"""
    p, ctx = _fold(p), _folded(ctx)
    h = ctx.home
    name = p.rsplit("/", 1)[-1]
    return (_under(p, f"{h}/.config/gh") or any(_under(p, d) for d in ctx.gh_config_dirs)
            or _under(p, f"{h}/.ssh") or p in (
        f"{h}/.git-credentials", f"{h}/.netrc")
        or name in LOGIN_FILES
        or any(_under(p, d + "/credentials") for d in ctx.git_config_dirs)
        or any(p == d + "/.credentials.json" for d in ctx.claude_dirs)
        or p in ctx.vendor_logins
        or ((name == ".env" or name.startswith(".env.")) and any(
            _under(p, d) for d in ctx.claude_dirs)))


def _login_files(ctx: Context) -> list[str]:
    """The fixed login paths"""
    h = ctx.home
    return [f"{h}/.config/gh", *ctx.gh_config_dirs, f"{h}/.ssh", f"{h}/.git-credentials",
            f"{h}/.netrc",
            *(d + "/credentials" for d in ctx.git_config_dirs),
            *(d + "/.credentials.json" for d in ctx.claude_dirs), *ctx.vendor_logins]


def path_rule(p: str, ctx: Context, write: bool) -> str | None:
    """The rule an absolute (or opaque-prefixed) path breaks, if any. The checks that refuse
    compare folded (`_fold`); the ones that allow (the session's own tree, its write area)
    compare exactly"""
    exact = p
    p, fctx = _fold(p), _folded(ctx)
    for t in _transcripts_folded(ctx):
        if _under(p, t):
            return "transcripts"
    if _credentials(p, ctx):
        return "credentials"
    if any(_under(p, d) for d in fctx.vendor_dirs):
        return "vendor_dir"
    if write:
        comps = p.split("/")
        root = _root_at_top(comps, fctx) if fctx.vendor_roots else None
        if root is not None:
            return "foreign_root" if root in fctx.foreign_roots else "vendor_config"
        for i, c in enumerate(comps):
            rest = [x for x in comps[i + 1:] if x]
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
        if any(_under(p, d) for d in fctx.claude_dirs):
            return "claude_config"
        if any(_under(p, d) for d in fctx.git_config_dirs) or p == "/etc/gitconfig":
            return "git_global_config"
    if _under(p, fctx.cluster_home):
        if _under(p, fctx.cluster_home + "/hooks"):
            return "pinned_hooks"
        if not any(_under(exact, o) for o in ctx.own):
            return "cluster_home"
    if write and not exact.startswith(OPAQUE) and not any(_under(exact, d) for d in _DEVICES):
        if not _in_write_area(exact, ctx):
            if ctx.role in READ_ONLY_ROLES and any(_under(exact, o) for o in ctx.own):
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
        try:
            re.compile(part)
        except re.error:  # `[6-1]`, `[!z-a]`: a bracket not translated exactly reaches any name
            part = "[^/]*"
        out.append(part)
    return re.compile("/".join(out), re.IGNORECASE)


def _probes(ctx: Context, cwd: str) -> list[str]:
    """Concrete guarded paths a glob is tested against"""
    roots = dict.fromkeys([cwd, *ctx.own, *(
        [f"{ctx.cluster_home}/clusters/{ctx.cluster_id}/clone"]
        if ctx.cluster_id and not ctx.is_judge else [])])
    out = [f"{ctx.cluster_home}/cluster.db", f"{ctx.cluster_home}/hooks/session/pre-push",
           f"{ctx.cluster_home}/hooks", f"{ctx.home}/.claude/settings.json",
           f"{ctx.home}/.gitconfig", f"{ctx.home}/.claude.json",
           f"{ctx.home}/.config/gh/hosts.yml", f"{ctx.home}/.git-credentials",
           *(t + "/x" for t in ctx.transcripts), *ctx.transcripts,
           *(d + "/x" for d in ctx.vendor_dirs), *ctx.vendor_dirs]
    if ctx.is_judge:
        out += [
            f"{ctx.cluster_home}/clusters/k-00000000/clone/x",
            f"{ctx.cluster_home}/clusters/k-00000000/settings/x",
            f"{ctx.cluster_home}/experiments/x/judge/j-00000000/settings/x",
        ]
    for r in roots:
        out += [x for v in ctx.vendor_roots for x in (f"{r}/{v}", f"{r}/{v}/x")]
        out += [f"{r}/.git", f"{r}/.git/config", f"{r}/.git/hooks", f"{r}/.git/hooks/pre-push",
                f"{r}/.claude", f"{r}/.claude/settings.json", f"{r}/.claude/settings.local.json",
                f"{r}/.mcp.json"]
    return out


@functools.lru_cache(maxsize=4096)
def _comp_match(pattern: str, name: str) -> bool:
    """One path component against one glob component (folded; a leading wildcard does not
    match a leading dot, as in the shell)"""
    if not any(c in pattern for c in "*?["):
        return pattern == name
    return bool(_glob_regex(pattern).fullmatch(name))


def _reaches(pattern: tuple[str, ...], guarded: tuple[str, ...], ancestors: bool) -> bool:
    """Whether a glob (as components) can match `guarded` or a path under it, or, with
    `ancestors`, a directory above it. A component holding `**` matches any number of
    components (zsh's recursive glob)"""
    memo: dict[tuple[int, int], bool] = {}

    def m(i: int, j: int) -> bool:
        if (i, j) in memo:
            return memo[(i, j)]
        if j == len(guarded):
            out = True
        elif i == len(pattern):
            out = ancestors
        elif "**" in pattern[i]:
            out = m(i + 1, j) or m(i, j + 1)
        else:
            out = _comp_match(pattern[i], guarded[j]) and m(i + 1, j + 1)
        memo[(i, j)] = out
        return out

    return m(0, 0)


@_fail_closed
def _glob_walk(p: str, create: bool = False) -> Iterable[str]:
    """What an absolute glob matches on disk, as the shell expands it, every directory entry
    it lists paid from the walk budget: `*`, `?`, `[...]` within a component (a leading
    wildcard skips dotfiles); zsh's `**` any number of directories, not through links, and
    `***` through links. With `create`, non-existent literal components after a matched
    directory are yielded too so a write through `<area>/[o]/.new_zshrc` is judged"""
    comps = p.split("/")
    todo: list[tuple[str, int]] = [("", 1)]
    while todo:
        base, i = todo.pop()
        if i >= len(comps):
            if create or os.path.lexists(base or "/"):
                yield base or "/"
            continue
        c = comps[i]
        if not c or not any(ch in c for ch in "*?["):
            todo.append((f"{base}/{c}" if c else base, i + 1))
            continue
        recursive = c in ("**", "***")
        if recursive:
            todo.append((base, i + 1))
        try:
            it = os.scandir(base or "/")
        except OSError:
            continue
        with it:
            for e in it:
                _budget.spend(entries=1)
                if recursive:
                    try:
                        enter = e.is_dir(follow_symlinks=c == "***") and not e.name.startswith(".")
                    except OSError:
                        continue
                    if enter:
                        todo.append((e.path, i))
                    elif not e.name.startswith(".") and (i + 1 >= len(comps) or e.is_symlink()):
                        todo.append((e.path, i + 1))
                elif _comp_match(c, e.name):
                    todo.append((e.path, i + 1))


@_fail_closed
def _glob_rule(p: str, ctx: Context, cwd: str, write: bool = False, ancestors: bool = False
               ) -> str | None:
    """The read rule an absolute glob breaks by pattern: it can match a transcript or a login
    at its fixed place (or, with `ancestors`, a directory above one), as written or with its
    literal prefix resolved through links; then what it matches on disk now, each match read
    by its real path (a login that can lie anywhere, `mcp-oauth-tokens.json`, is found
    there). An unknown part (OPAQUE) matches anything"""
    if not p.startswith("/"):
        return None
    comps = p.split("/")
    k = next((i for i, c in enumerate(comps) if any(ch in c for ch in "*?[" + OPAQUE)),
             len(comps))
    pats = [p]
    prefix = "/".join(comps[:k]) or "/"
    if OPAQUE not in prefix:
        real = _physical(prefix, ctx)
        if real != prefix:
            pats.append(real.rstrip("/") + "/" + "/".join(comps[k:]))
    fctx = _folded(ctx)
    for pat in pats:
        parts = tuple(_fold(pat.replace(OPAQUE, "*")).split("/"))
        for t in fctx.transcripts:
            if _reaches(parts, tuple(t.split("/")), ancestors):
                return "transcripts"
        for f in _login_files(fctx):
            if _reaches(parts, tuple(f.split("/")), ancestors):
                return "credentials"
        for d in fctx.vendor_dirs:
            if _reaches(parts, tuple(d.split("/")), ancestors):
                return "vendor_dir"
        for d in fctx.claude_dirs:
            # `.env`, `.env.*` and `.credentials.json` at any depth: a component that can
            # match a dotfile under a Claude config directory
            if parts[-1].startswith(".") and _reaches(parts[:-1], tuple(d.split("/")), False):
                return "credentials"
    if OPAQUE in p:
        if write and not p.startswith(OPAQUE):
            before = p[:p.index(OPAQUE)]
            walk_pat = (before.rstrip("/") or "/") if before.endswith("/") else before + "*"
            if any(ch in walk_pat for ch in "*?["):
                for match in _glob_walk(walk_pat, create=True):
                    rule = _write_target_rule(_norm(match), match, ctx)
                    if rule:
                        return rule
        return None
    # the shell's own expansion: each match by its real path (a link among the matches or
    # in a matched directory leads elsewhere); one real path per directory and per link
    read_guarded = _read_guarded(ctx)
    parents: dict[str, str] = {}
    for match in _glob_walk(p, create=write):
        if write:
            rule = _write_target_rule(_norm(match), match, ctx)
            if rule:
                return rule
        head, _, name = match.rpartition("/")
        if head not in parents:
            parents[head] = _realpath(head or "/")
        real = parents[head].rstrip("/") + "/" + name
        if os.path.islink(match):
            real = _realpath(match)
        for candidate in dict.fromkeys((match, real, _mapped(real, ctx.real_roots),
                                        _mapped(real, ctx.guarded_real))):
            rule = path_rule(candidate, ctx, write=False)
            if rule in read_guarded:
                return rule
            if ancestors:
                fc = _fold(candidate)
                if ctx.is_judge and _judge_outside_own(fc, ctx):
                    return "cluster_home"
                for root, rule in _read_roots(fctx):
                    if _under(root, fc):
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
    for variant in [text]:
        p = _resolve(variant, cwd)
        raw = variant if variant.startswith("/") else f"{cwd}/{variant}"
        if glob and any(ch in raw for ch in "*?["):
            pats = tuple(dict.fromkeys(x for x in (p, raw)
                                       if x.startswith("/") and any(ch in x for ch in "*?[")))
            for pat in pats:
                rule = _glob_rule(pat, ctx, cwd, write)
                if rule:
                    return rule
            for pat in pats or (p,):
                rx = _glob_regex(pat.replace(OPAQUE, "*"))
                for probe in _probes(ctx, cwd):
                    if rx.fullmatch(probe):
                        rule = path_rule(probe, ctx, write)
                        if rule:
                            return rule
            if write:
                if not any(ch in p for ch in "*?["):
                    rule = _write_target_rule(p, p, ctx)
                    if rule:
                        return rule
                for pat in pats:
                    cut = min(pat.find(c) for c in "*?[" if c in pat)
                    prefix = pat[:cut].rsplit("/", 1)[0] or "/"
                    rule = _write_target_rule(_norm(prefix), prefix, ctx)
                    if rule:
                        return rule
            elif ctx.is_judge:
                # Blind judge: a read glob must never escape `ctx.own` into `cluster_home`
                # even when it matches zero files on disk or uses `..` after a wildcard
                if not any(ch in p for ch in "*?["):
                    rule = path_rule(p, ctx, write=False)
                    if rule in _JUDGE_READ_GUARDED:
                        return rule
                for pat in pats:
                    seg_parts = pat.split("/")
                    if ".." in seg_parts:
                        last_dd = len(seg_parts) - 1 - seg_parts[::-1].index("..")
                        if any(any(c in seg for c in "*?[") for seg in seg_parts[:last_dd]):
                            return "cluster_home"
                    cut = min(pat.find(c) for c in "*?[" if c in pat)
                    prefix = pat[:cut].rsplit("/", 1)[0] or "/"
                    norm_prefix = _norm(prefix)
                    rule = path_rule(norm_prefix, ctx, write=False)
                    if rule in _JUDGE_READ_GUARDED:
                        return rule
                    phys = _read_physical_rule(prefix, ctx)
                    if phys in _JUDGE_READ_GUARDED:
                        return phys
                    if "**" in pat and _judge_outside_own(_fold(norm_prefix), ctx):
                        return "cluster_home"
            continue
        if write:
            rule = _write_target_rule(p, raw, ctx)
        else:
            rule = path_rule(p, ctx, write)
        if (rule is None and OPAQUE not in p and OPAQUE not in raw and not write
                and not variant.startswith("-")):
            rule = _read_physical_rule(raw, ctx)
            if rule not in _read_guarded(ctx):
                rule = None  # a read through a link: only where reads are guarded
        if rule:
            return rule
    return None


# -- mention scan: text the guard cannot parse as commands

#: `claude` as a plain word anywhere in text the guard cannot parse (interpreter code, an
#: opaque program, a substitution's output, an unparsed line), a path's last segment included
#: (`/usr/local/bin/claude`): text may run it from any position. No exemption in such text:
#: prose naming it is refused too (`print('the claude tool')`). Only a hyphenated or dotted
#: name is not the word (`claude-sdk`, `claude.md`)
_CLI_WORD = r"(?<![\w.-])"
#: Debuggers, injectors, attach tools and kernel tracers refused outright, as a program and
#: as a whole word in code the guard cannot parse (one list for both): each attaches to a
#: running process or runs commands from a command language the guard cannot see (stdin from
#: any enclosing redirection, an init file under `$HOME` or `$XDG_CONFIG_HOME`, a script):
#: gdb and lldb (`shell`, `platform shell`) and their front ends and servers, rr (gdb), delve,
#: radare2, frida, jdb and the JVM attach tools (`jcmd` loads agents; the attach API signals
#: the target), pyrasite, memray (`attach` injects code), reptyr, gcore, py-spy and austin
#: (attach by pid), dtrace (`-c`, `system()`), bpftrace (`system()`, `signal()`), perf (`-p`,
#: `perf script`), sample and spindump (their argument is always a process)
_ATTACH_ALWAYS = frozenset({
    "gdb", "gdb-multiarch", "gdbserver", "cgdb", "ddd", "pwndbg", "gef", "udb", "lldb",
    "lldb-server", "lldb-dap", "lldb-vscode", "debugserver", "rr", "dlv", "r2", "radare2",
    "frida", "frida-trace", "frida-kill", "frida-discover", "frida-server", "frida-inject",
    "jdb", "jcmd", "jstack", "jmap", "jinfo", "jhsdb", "pyrasite", "memray", "reptyr", "gcore",
    "py-spy", "austin", "dtrace", "bpftrace", "perf", "sample", "spindump", "gdbtui", "ggdb",
    "scanmem", "gstack", "pstack", "eu-stack", "criu", "rbspy", "asprof", "pystack",
    # Instruments' CLI: `xctrace record --attach` (`--launch` refused too: an over-refusal);
    # macOS memory inspection tools (`leaks`, `vmmap`, `heap`) attach to a target process
    "xctrace", "leaks", "vmmap", "heap"})
#: Python debugger modules in code the guard cannot parse (`import debugpy`), as `pdb` is
_ATTACH_CODE_MODULES = ("debugpy", "pydevd", "bdb")
#: Names in code the guard cannot parse that attach by themselves: Python 3.14's
#: `sys.remote_exec`, node's `process._debugProcess`, and `ptrace`
_ATTACH_CALLS = ("remote_exec", "_debugProcess", "ptrace")
#: The debugger families, by any prefix or suffix: `rust-gdb`, `arm-none-eabi-gdb`, `gdb-15`,
#: `gdb-multiarch`, `rust-lldb`, `lldb-18`, `pdb3`, `pdb3.12`, `ipdb3`, `pudb3`
_ATTACH_FAMILY = (r"(?:[A-Za-z0-9_.+]+-)*(?:gdb|lldb)(?:-[A-Za-z0-9_.+]+)*"
                  r"|(?:i?pdb|pudb)[0-9.]*")
#: Names of the list too generic to find in code (`random.sample`, `console.log(perf)`,
#: `heap = []`, `leaks = []`): the program rule and quoted-string scan still refuse them
_ATTACH_GENERIC = frozenset({"sample", "perf", "rr", "gef", "heap", "leaks"})


#: Inline Python code invoking the `cluster` CLI/entrypoint (`runpy.run_module("cluster", ...)`,
#: `import/from cluster.cli`, `cluster.__main__`, `from cluster import cli|__main__`); non-CLI
#: library imports (`import cluster.hook`, `from cluster import guards`) stay allowed
_CLUSTER_CLI_CODE = re.compile(
    r"""(?<![\w])_?run_module(?:_as_main)?\s*\([^)]*?[rbuf]{0,2}['"]cluster(?:\.[^'"]*)?['"]"""
    r"""|(?<![\w.])cluster\s*\.\s*(?:cli|__main__)(?![\w])"""
    r"""|\bfrom\s+cluster\s+import\s+(?:\([^)]*\b(?:cli|__main__)\b"""
    r"""|[^;\n()]*\b(?:cli|__main__)\b)""",
    re.I | re.S,
)
#: `osascript` actions that quit or terminate applications/processes (AppleScript `quit`,
#: JXA `.quit()`, AppKit `terminate()` / `forceTerminate()`)
_OSASCRIPT = re.compile(r"\bosascript\b", re.I)
_OSASCRIPT_SIGNAL = re.compile(r"\b(?:quit|forceTerminate|terminate)\b", re.I)


def _attach_program(name: str) -> bool:
    """An attach tool or debugger as a program name: the list, or a debugger family"""
    return name in _ATTACH_ALWAYS or re.fullmatch(_ATTACH_FAMILY, name, re.I) is not None
_MENTIONS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("claude_settings", re.compile(r"\.claude[/\\]+settings", re.I)),
    ("git_config", re.compile(r"\.git[/\\]+(config|worktrees)", re.I)),
    ("git_hooks", re.compile(r"\.git[/\\]+hooks", re.I)),
    ("transcripts", re.compile(r"\.claude[/\\]+projects", re.I)),
    ("cluster_home", re.compile(r"CLUSTER_HOME|cluster\.db")),
    ("git_config_override", re.compile(r"hookspath|sshcommand|fsmonitor", re.I)),
    ("no_verify", re.compile(r"--no-verif|no_verify", re.I)),
    ("git_env", re.compile(r"GIT_CONFIG_|GIT_DIR|GIT_WORK_TREE|GIT_SSH|GIT_EXEC_PATH")),
    ("push_plumbing", re.compile(r"send-pack|http-push|receive-pack")),
    ("git_global_config", re.compile(r"\.gitconfig|\.config/git", re.I)),
    ("credentials", re.compile(r"git-credentials|\.config/gh|gh\s+auth\s+token|credential\s+fill")),
    ("credentials", re.compile(r"mcp-oauth-tokens\.json|\.credentials\.json", re.I)),
    ("credentials", re.compile(r"find-(generic|internet)-password|dump-keychain", re.I)),
    ("jarvis", re.compile(r"\bjarvis\b", re.I)),
    ("cluster_not_simple", _CLUSTER_CLI_CODE),
    # a signal sender in code the guard cannot read (`os.kill`, `subprocess.run(["pkill"])`,
    # `subprocess.run(["npx", "kill-port", "3000"])`): the whole word, whatever follows
    ("signal_sender", re.compile(
        r"(?<![\w-])(?:pkill|killall5?|xkill|skill|snice|kill(?:pg)?|"
        r"kill-port|killport|fkill(?:-cli)?|tree-kill)(?![\w-])", re.I)),
    # an attach tool in code the guard cannot read (`subprocess.run(["lldb", ...])`): every
    # name of `_ATTACH_ALWAYS` but the generic ones, a debugger family, not after a `.` (an
    # attribute: `random.sample`); and the calls that attach by themselves, also as attributes
    ("process_attach", re.compile(
        r"(?<![\w-])(?:" + "|".join(re.escape(n) for n in sorted(
            (_ATTACH_ALWAYS - _ATTACH_GENERIC) | set(_ATTACH_CALLS) | set(_ATTACH_CODE_MODULES),
            key=len, reverse=True))
        + "|" + _ATTACH_FAMILY + r")(?![\w-])"
        # a generic name only inside a quoted string (a string prefix allowed: `f"rr replay"`),
        # at its start, after a path (`"/usr/bin/sample 1"`) or after a space or separator
        # (`"x; sample 1"`), followed by the string's end, a space, a separator or an escape
        # (`"perf\ttrace"`); never as an attribute or a bare name (`random.sample(...)`)
        + r"""|(?<![\w.-])[rbuf]{0,2}['"](?:[^'"\n]*?[\s;&|/])?(?:"""
        + "|".join(sorted(_ATTACH_GENERIC)) + r""")(?=['"\s;&|\\])""", re.I)),
    ("claude_child", re.compile(_CLI_WORD + r"claude(?![\w.-])|claude-code\b(?!-)|"
                                r"claude/versions", re.I)),
    ("agy_child", re.compile(_CLI_WORD + r"agy(?![\w.-])", re.I)),
    ("codex_child", re.compile(_CLI_WORD + r"codex(?![\w.-])", re.I)),
)
_GIT = re.compile(r"\bgit\b", re.I)
#: A guarded path named in so many words (patch text, `git apply` on such a line)
_GUARDED_PATHS = re.compile(r"\.claude\b|\.gemini\b|\.codex\b|\.git/|\.mcp\.json|\.gitconfig|"
                            r"cluster\.db|"
                            r"\.config/(git|gh)\b|\.git-credentials")
_PUSH = re.compile(r"\bpush\b", re.I)
_GH = re.compile(r"\bgh\b", re.I)
_GH_WRITE = re.compile(r"\bmerge\b|\bapi\b")
_API_WRITE = re.compile(r"/merges?\b|/protection\b|/git/refs\b|graphql")
#: With a program the guard cannot read, these words on the line refuse it
_ACTION_WORDS = re.compile(
    r"\b(push|merge|send-pack|receive-pack|update-ref|symbolic-ref|"
    r"jarvis|claude|agy|codex|filter-branch|p?kill|killall5?|kill-port|killport|"
    r"fkill(?:-cli)?|tree-kill|parallel|gdb|lldb)\b",
    re.I,
)
#: With a write target or directory the guard cannot read, these names on the line refuse it
_GUARDED_NAMES = re.compile(r"\.git\b|\.claude|\bclaude\b|\.gemini|\bagy\b|\.agents?\b|"
                            r"\.codex\b|\bcodex\b|"
                            r"\b_agents?\b|settings|\bhooks\b|\bconfig\b|"
                            r"\.mcp|cluster\.db|credentials|hosts\.yml|gitconfig|CLUSTER_HOME|"
                            r"\.ssh|\.netrc|projects")


#: Patch-grammar markers that identify a file patch in unparsed or opaque shell text
_PATCH_HINT = re.compile(r"\b(?:Begin Patch|End Patch|Add File:|Update File:|Delete File:|"
                         r"Move to:)")


def _patch_word(text: str, ctx: Context) -> bool:
    """Whether `text` names one of `ctx.patch_programs` as a word (not as a substring of
    another identifier or filename such as `test_apply_patch.py`)"""
    if not ctx.patch_programs:
        return False
    low = _fold(text)
    return any(re.search(_CLI_WORD + re.escape(p) + r"(?![\w.-])", low)
               for p in ctx.patch_programs)


def mention_rule(text: str, ctx: Context) -> str | None:
    """A rule the text names, for text that is not checked as commands"""
    if len(text) > MAX_SCAN:
        raise OverBudget(f"more than {MAX_SCAN} characters to scan")
    for rule, rx in _MENTIONS:
        if rx.search(text) and (rule != "agy_child" or ctx.agy_cli):
            return rule
    # the guarded places by their absolute paths, whatever they are called (folded)
    low, fctx = _fold(text), _folded(ctx)
    if any(t in low for t in fctx.transcripts):
        return "transcripts"
    if any(f in low for f in _login_files(fctx)):
        return "credentials"
    for d in fctx.vendor_dirs:
        # absolute, `~/` and `$HOME/` forms, and the name under the home (`.gemini`)
        rel = d[len(fctx.home) + 1:] if _under(d, fctx.home) and d != fctx.home else None
        forms = [d] + ([f"~/{rel}", f"$home/{rel}", f"${{home}}/{rel}"] if rel else [])
        if any(f in low for f in forms) or (rel and re.search(
                r"(?<![\w.-])" + re.escape(rel) + r"(?![\w-])", low)):
            return "vendor_dir"
    for r in fctx.vendor_roots:
        if "/" not in r and re.search(
                r"(?:^|[/\\'\"\s=])" + re.escape(r) + r"(?:[/\\'\"\s]|$)", low):
            return "vendor_config"
    if fctx.cluster_home in low:
        return "cluster_home"
    if _OSASCRIPT.search(text) and _OSASCRIPT_SIGNAL.search(text):
        return "signal_sender"
    if _GIT.search(text) and _PUSH.search(text):
        return "push_unreadable"
    if _GH.search(text) and _GH_WRITE.search(text):
        return "gh_unreadable"
    if _API_WRITE.search(text):
        return "gh_api_write"
    if _patch_word(text, ctx) or (ctx.patch_programs and "***" in text
                                  and _PATCH_HINT.search(text)):
        return "patch_unreadable"
    return None


# -- commands


def _base(word: Word) -> str:
    """The program a word names, folded (`_fold`: `GIT`, `Git` run git on a case-insensitive
    volume)"""
    return _fold(posixpath.basename(word.text)) if not word.opaque else word.text


def _short_arg_opt(t: str, short_takes: set[str]) -> tuple[str, str | None] | None:
    """For a short-option token `-...`, the first arg-taking option letter and its attached
    value (or None if the value is the next argv word); None if no arg-taking option appears"""
    if not t.startswith("-") or t.startswith("--") or len(t) < 2:
        return None
    for k, ch in enumerate(t[1:], 1):
        if ch in short_takes:
            return ch, (t[k + 1:] if k + 1 < len(t) else None)
    return None


def _skip_opts(words: list[Word], i: int, with_arg: Iterable[str]) -> int:
    """Index of the first word after the options starting at `i`"""
    takes = set(with_arg)
    short_takes = {o[1] for o in takes if len(o) == 2 and o.startswith("-")}
    long_takes = tuple(o for o in takes if o.startswith("--"))
    while i < len(words):
        t = words[i].text
        if t == "--":
            return i + 1
        if not t.startswith("-") or t == "-":
            return i
        short = _short_arg_opt(t, short_takes)
        if short is not None:
            i += 2 if short[1] is None else 1
        elif t in takes or ("=" not in t and _abbrev_of(t, long_takes)):
            i += 2
        else:
            i += 1
    return i


#: Wrappers that run the rest of their words as a command: options taking a value
_WRAPPERS: dict[str, tuple[str, ...]] = {
    "env": ("-u", "--unset", "-C", "--chdir", "-P", "-a", "--argv0"),
    "sudo": ("-u", "-g", "-C", "-D", "-h", "-p", "-r", "-t", "-U", "-T", "--user", "--group",
             "--chdir", "--host", "--prompt", "--role", "--type", "--other-user",
             "--command-timeout", "--close-from"),
    "doas": ("-u", "-C"),
    "command": ("",), "builtin": ("",), "exec": ("-a",), "nohup": ("",),
    "time": ("-f", "-o", "--format", "--output"),
    "noglob": ("",), "nocorrect": ("",), "-": ("",),
    "nice": ("-n", "--adjustment"),
    "ionice": ("-c", "-n", "-p", "-P", "-t", "-u", "--class", "--classdata", "--pid", "--pgid",
               "--uid"),
    "setsid": ("",),
    "stdbuf": ("-i", "-o", "-e", "--input", "--output", "--error"),
    "chronic": ("",), "unbuffer": ("",), "caffeinate": ("",),
    "timeout": ("-s", "-k", "--signal", "--kill-after"),
    "xargs": ("-I", "-J", "-R", "-S", "-n", "-P", "-L", "-d", "-E", "-s", "-a", "--arg-file",
              "--delimiter", "--max-args", "--max-procs", "--max-chars", "--process-slot-var"),
}
#: `xargs` option tables across GNU findutils, FreeBSD/macOS, OpenBSD, NetBSD, BusyBox and POSIX:
#: short flags without an argument, short options requiring an argument, GNU/BusyBox short
#: options taking an optional attached value in the same word (`-e`, `-i`, `-l`; never the next
#: word), and long options split by `getopt_long` argument mode.
_XARGS_SHORT_NO_ARG = frozenset("0oprtx")
_XARGS_SHORT_REQ_ARG = frozenset("adEIJLnPRSs")
_XARGS_SHORT_OPT_ARG = frozenset("eil")
_XARGS_LONG_NO_ARG = frozenset({
    "--null", "--open-tty", "--interactive", "--no-run-if-empty", "--verbose", "--exit",
    "--show-limits", "--help", "--version",
})
_XARGS_LONG_REQ_ARG = frozenset({
    "--arg-file", "--delimiter", "--max-args", "--max-procs", "--max-chars",
    "--process-slot-var",
})
_XARGS_LONG_OPT_ARG = frozenset({"--eof", "--replace", "--max-lines"})
_XARGS_LONG_ALL = _XARGS_LONG_NO_ARG | _XARGS_LONG_REQ_ARG | _XARGS_LONG_OPT_ARG
_SHELLS = frozenset({"bash", "sh", "zsh", "dash", "ksh", "mksh", "fish", "ash", "busybox",
                     "source", "."})
#: Additional shells refused as `xargs` targets (outside `_SHELLS`)
_XARGS_EXTRA_SHELLS = frozenset({"csh", "tcsh", "ksh93", "pdksh", "posh", "yash", "elvish",
                                 "nu", "nushell", "pwsh"})
_INTERPRETERS = re.compile(
    r"(python|pypy)[0-9.]*|node(js)?|bun|deno|perl[0-9.]*|ruby[0-9.]*|php[0-9.]*|"
    r"lua(?:jit|[0-9.]*)|osascript|Rscript|tclsh|awk|gawk|mawk|nawk",
    re.I,
)
_CODE_FLAGS = ("-c", "-e", "-E", "--eval", "-p", "--print", "-r", "--exec")
_CHANGES_DIR = frozenset({"cd", "pushd", "popd"})
_WRITERS_ALL = frozenset({"tee", "mv", "rm", "rmdir", "unlink", "shred", "truncate", "touch",
                          "chmod", "chown", "chgrp", "mkdir", "mkfifo", "sed", "perl"})
_WRITERS_LAST = frozenset({"cp", "install", "ln", "link", "rsync", "scp", "ditto"})
#: Writers that put their sources in a target that may be a directory: each source also
#: lands at `<target>/<its name>` (`mv build/.agents .`), which is judged too
_INTO_DIR = frozenset({"mv", "cp", "install", "ln", "link", "rsync", "scp", "ditto"})
#: Writers whose every path argument goes away: removing a vendor root is allowed
_REMOVERS = frozenset({"rm", "rmdir", "unlink"})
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
_RECURSIVE = frozenset({"rg", "ag", "ack", "find", "tar", "gtar", "zip", "7z", "7za", "7zr",
                        "rsync", "scp", "rgrep", "fd", "fdfind", "du", "tree", "cpio", "pax",
                        "bsdtar"})
#: Programs that only print or compare their arguments: an unseen expansion there reads nothing
def _cannot_assign(words: list[Word]) -> bool:
    """A printer that sets no variable it does not show: not `printf -v` / `print -v` (also
    in a cluster of options), no unreadable first argument"""
    if _fold(words[0].text) not in _PRINTERS:
        return False
    if _fold(words[0].text) in ("printf", "print") and (
            (len(words) > 1 and words[1].text.startswith(OPAQUE))  # `printf $opt name ...`
            or any(re.fullmatch(r"-[A-Za-z]*v[A-Za-z]*", w.text) for w in words[1:])):
        return False
    # an assigning expansion (`: "${PORT:=8080}"`) is no exception: its word is judged where
    # it sits (`assigning_words`) and the name is unseen from then on (`unseen_names`)
    return True


_PRINTERS = frozenset({"echo", "printf", "print", "test", "[", ":", "true", "false"})
def _string_test(cmd: Command) -> bool:
    """A test with an unseen word that only compares strings, read exactly:
    - `[[ ... ]]`: its operators are syntax, so an unseen word is only an operand; allowed when
      every operator is `-z`, `-n`, `=`, `==`, `!=`, `&&`, `||`, `!` or a parenthesis;
    - `test` / `[`: an unseen value may itself be an operator or change the argument count,
      so only `-z "<w>"`, `-n "<w>"` and `"<w>" =|==|!= <w>` (either side), optionally after
      `!`, each unseen word one double-quoted word and every other word seen.
    No other operator is on the list: a number comparison (`-eq`...`-ge`) with an unseen
    operand is refused, as before this allowance (`[[` evaluates it as arithmetic)"""
    words = cmd.words
    texts = [w.text for w in words]
    while texts and texts[0] in ("if", "elif", "while", "until", "!", "then", "do"):
        words, texts = words[1:], texts[1:]
    if texts[:1] == ["[["]:
        # `=~` reaches here as `=` and a tilde expansion; `<` and `>` as redirections
        return not cmd.redirects and all(HIDDEN_MARK in t or not (
            (t.startswith("=") and t not in ("=", "=="))
            or (t.startswith("-") and t not in ("-z", "-n"))) for t in texts[1:-1])
    if texts[:1] == ["["] and texts[-1:] == ["]"]:
        args = words[1:-1]
    elif texts[:1] == ["test"]:
        args = words[1:]
    else:
        return False
    if args and args[0].text == "!":
        args = args[1:]

    def operand(w: Word) -> bool:
        if HIDDEN_MARK in w.text:
            return re.fullmatch(r'"[^"]*"', w.raw) is not None
        return OPAQUE not in w.text
    ops = [w.text for w in args]
    if len(args) == 2:
        return ops[0] in ("-z", "-n") and operand(args[1])
    if len(args) == 3:
        return (ops[1] in ("=", "==", "!=") and operand(args[0])
                and operand(args[2]))
    return False

#: Redirection targets that keep nothing
_SINKS = frozenset({"/dev/null", "/dev/stdout", "/dev/stderr", "/dev/tty"})


def _to_sink(r) -> bool:
    """A redirection that sends no output on: a read, a here-document, or an output to a
    sink or duplicated onto standard output or error (`>&2`, `2>&1`)"""
    if r.op.startswith("<") and r.op != "<>":
        return True
    return r.target.text in _SINKS or ("&" in r.op and r.target.text in ("1", "2"))
#: Programs whose operands are only paths: a brace word there is read as its paths
_PATH_ONLY = frozenset({"cp", "mv", "mkdir", "touch", "rm", "rmdir", "ls", "cat", "tac", "head",
                        "tail", "less", "more", "wc", "stat", "file", "du", "tree", "ln",
                        "chmod", "diff", "cmp", "basename", "dirname", "realpath"})
#: Most words one brace word may make, and most nested groups, before it is refused
MAX_BRACE_PATHS = 1024
MAX_BRACE_DEPTH = 8
_SEQUENCE = re.compile(
    r"(-?\d+)\.\.(-?\d+)(?:\.\.(-?\d+))?|([A-Za-z])\.\.([A-Za-z])(?:\.\.(-?\d+))?")


class _TooMany(Exception):
    """A brace the guard does not make exactly: too many words, or a form bash and zsh make
    differently (a step, zero padding)"""


def _group_end(text: str, i: int) -> int | None:
    depth = 0
    for j in range(i, len(text)):
        depth += (text[j] == "{") - (text[j] == "}")
        if depth == 0:
            return j
    return None


def _alternatives(inner: str, limit: int) -> list[str] | None:
    """What one `{...}` group stands for: its top-level `,` parts, or an `a..b` sequence;
    None when it is literal (`{a}`, `{}`)"""
    parts, depth, last = [], 0, 0
    for k, c in enumerate(inner):
        depth += (c == "{") - (c == "}")
        if c == "," and depth == 0:
            parts.append(inner[last:k])
            last = k + 1
    if parts:
        return [*parts, inner[last:]]
    m = _SEQUENCE.fullmatch(inner)
    if not m:
        return None
    if m.group(3) or m.group(6) or re.match(r"-?0\d", m.group(1) or "") or re.match(
            r"-?0\d", m.group(2) or ""):
        raise _TooMany  # bash 3.2 leaves `{1..5..2}` and `{01..03}` literal; zsh makes them
    if m.group(1) is not None:
        a, b = int(m.group(1)), int(m.group(2))
        if abs(b - a) >= limit:
            raise _TooMany
        return [str(n) for n in range(a, b + (1 if b >= a else -1), 1 if b >= a else -1)]
    a, b = ord(m.group(4)), ord(m.group(5))
    return [chr(c) for c in range(a, b + (1 if b >= a else -1), 1 if b >= a else -1)]


def _expand_exact(text: str, limit: int = MAX_BRACE_PATHS) -> list[str]:
    """Brace expansion of plain source (no quote, escape, `$` or backquote), as bash does it:
    a `{` with no valid group is literal and the scan goes on after it"""
    i = text.find("{")
    while i >= 0:
        j = _group_end(text, i)
        alts = _alternatives(text[i + 1:j], limit) if j is not None else None
        if j is not None and alts is not None:
            out: list[str] = []
            for a in alts:
                out += _expand_exact(text[:i] + a + text[j + 1:], limit)
                if len(out) > limit:
                    raise _TooMany
            return out
        i = text.find("{", i + 1)
    return [text]


def _tilde(v: str, home: str) -> str | None:
    """`~` read after the brace step, as the shells do: `~` and `~/...` are the home; any
    other `~word` (`~root`, `~+`) is not read (None)"""
    if not v.startswith("~"):
        return v
    return home + v[1:] if v == "~" or v.startswith("~/") else None


def _brace_paths(w: Word, home: str) -> list[str] | None:
    """The words a brace word makes, exactly as the shell makes them, `~` read in each; None
    when the guard cannot make them exactly"""
    if w.opaque or any(c in w.raw for c in "'\"\\$`"):
        return None
    depth = 0
    for c in w.raw:
        depth += (c == "{") - (c == "}")
        if depth < 0 or depth > MAX_BRACE_DEPTH:
            return None
    if depth:
        return None  # an unbalanced `{`: read alike by bash and zsh only in simple cases
    try:
        made = _expand_exact(w.raw)
    except _TooMany:
        return None
    out = [_tilde(v, home) for v in made if v]
    return None if any(v is None for v in out) else [v for v in out if v is not None]


_HTTP = frozenset({"curl", "wget", "http", "https", "xh", "xhs", "httpie"})
#: Tracers allowed only as `<tool> <program> [plain words]` (the program judged as a command):
#: no option, no word the guard cannot read, no all-digit word (a pid) and no input. None of
#: them reads commands: strace and dtruss read no init file, and ltrace's config files
#: (`-F`, `~/.ltrace.conf`) declare prototypes only
_ATTACHERS = frozenset({"strace", "ltrace", "dtruss"})
#: Service, session and message-bus control and terminal multiplexers: allowed only with a
#: subcommand of their read set (`_READ_SUBCOMMANDS`); a bus message can stop a unit
#: (`dbus-send ... StopUnit`), a multiplexer can type into or run commands in another
#: session's pane (`tmux send-keys`, `tmux new 'cmd'`, `screen -X stuff`)
_SIGNAL_ALWAYS = frozenset({"dbus-send", "gdbus", "kill-port", "killport", "fkill", "fkill-cli",
                            "tree-kill"})
_GUARDED_PROGRAMS = frozenset({"git", "gh", "claude", "agy", "codex", "jarvis", "cluster",
                               "send-pack", "receive-pack", "upload-pack", "security", "kill",
                               "pkill", "killall", "killall5", "xkill", "skill", "snice", "fuser",
                               "launchctl", "systemctl", "loginctl", "busctl", "tmux",
                               "screen", "parallel", *_SIGNAL_ALWAYS, *_ATTACH_ALWAYS,
                               *_ATTACHERS})
#: Programs that signal processes chosen by a pattern or a name: what they reach cannot be
#: judged, so they are refused whatever their arguments
_PATTERN_KILLERS = frozenset({"pkill", "killall", "killall5", "xkill", "skill", "snice"})
#: The only subcommands allowed of the programs that control services, login sessions, the
#: message bus and terminal multiplexers: they read (systemctl's from its man page: every
#: `is-*`, `list-*`, `show`, `status`, `cat`, `show-environment`); every other one may stop,
#: restart or signal a service (the supervisor may run as one), kill a user's processes or
#: type into another session's pane. A fixed set, never a pattern
_READ_SUBCOMMANDS: dict[str, frozenset[str]] = {
    "systemctl": frozenset({
        "status", "show", "cat", "is-active", "is-enabled", "is-failed", "is-system-running",
        "list-units", "list-unit-files", "list-timers", "list-dependencies", "list-jobs",
        "list-sockets", "list-automounts", "list-paths", "list-machines", "show-environment",
        "--version"}),
    "launchctl": frozenset({"list", "print", "print-disabled", "blame", "version", "help"}),
    "loginctl": frozenset({"list-sessions", "session-status", "show-session", "list-users",
                           "user-status", "show-user", "list-seats", "seat-status",
                           "show-seat", "--version"}),
    "busctl": frozenset({"list", "status", "tree", "introspect", "get-property", "--version"}),
    # no server is started by these; a format (`-F '#(cmd)'`) is refused below
    "tmux": frozenset({"ls", "list-sessions", "list-windows", "list-panes", "list-clients",
                       "has-session", "has"}),
    "screen": frozenset({"-ls", "-list", "-v", "--version"}),
}
#: The only options allowed before systemctl's subcommand: they take no value, so they cannot
#: shift it
_SYSTEMCTL_LEAD = frozenset({"--user", "--system", "--no-pager"})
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
#: A word naming a parameter, as an assignment or a typeset-family argument writes it:
#: `name`, `name[key]`, each with `=value` or `+=value` or neither
_PARAM = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)(?:\[[^\]]*\])?(?:\+?=(.*))?", re.S)
#: The builtins whose arguments name the parameters they set
_TYPESET = frozenset({"export", "declare", "typeset", "local", "readonly", "integer", "float"})


def _param_name(text: str) -> str | None:
    """The parameter a word assigns to or names (`functions[foo]=x`, `fpath+=x`, `ZDOTDIR`):
    the one reading for prefix assignments and typeset-family arguments"""
    m = _PARAM.fullmatch(text)
    return m.group(1) if m else None


def _assigned(text: str) -> tuple[str, str] | None:
    """`name=value`, `name+=value`, `name[key]=value` as (name, value)"""
    m = _PARAM.fullmatch(text)
    return (m.group(1), m.group(2)) if m and m.group(2) is not None else None


def _special(name: str | None) -> Refusal | None:
    if name in _ZSH_SPECIAL:
        return Refusal("zsh_syntax", f"a write to zsh's {name}")
    return None


def _param_rule(prog: str, args: list[Word]) -> Refusal | None:
    """A builtin that sets the parameters its arguments name (the typeset family, `read`,
    `getopts`, `printf -v`, `print -v`) may not set one of zsh's special parameters. A name
    the guard cannot read (`export $(cat .env)`) is data from a file or the environment, as
    a sourced file is, which the guard never reads: not refused"""
    if prog in _TYPESET:
        nameref = any(w.text[:1] in "-+" and w.text not in ("-", "--") and "n" in w.text[1:]
                      for w in args)
        for w in args:
            t = w.text
            if t[:1] in "-+":
                continue
            a = _assigned(t)
            refusal = _special(a[0] if a else _param_name(t)) or (
                _special(_param_name(a[1])) if nameref and a else None)
            if refusal:
                return refusal
    elif prog in ("read", "getopts"):
        for w in args:
            if not w.text.startswith("-"):
                refusal = _special(_param_name(w.text))
                if refusal:
                    return refusal
    elif prog in ("printf", "print"):
        for k, w in enumerate(args):
            t = w.text
            if t == "-v" and k + 1 < len(args):
                name = args[k + 1].text
            elif t.startswith("-v") and len(t) > 2:
                name = t[2:]
            else:
                continue
            refusal = _special(_param_name(name))
            if refusal:
                return refusal
    return None


#: The one-letter `set` options agents use that mean the same in bash and zsh; zsh reads
#: every other letter as one of its own options (`-T` CDABLE_VARS, `-y` SH_WORD_SPLIT...)
_SET_LETTERS = frozenset("euxv")


def _set_rule(args: list[Word]) -> Refusal | None:
    """`set`: `-o name` / `-oname` / `+o name` only with a name bash has, letters only from
    `_SET_LETTERS`, a cluster included (`-euo pipefail`)"""
    k = 0
    while k < len(args):
        t = args[k].text
        if t in ("-", "--"):
            return None
        if OPAQUE in t:
            # zsh does not split `$x`: its value may be one option word (`-T`)
            return Refusal("zsh_syntax", "a set argument the guard cannot read (after --)")
        if t[:1] not in "-+" or len(t) < 2:
            k += 1
            continue
        step = 1
        for j, c in enumerate(t[1:]):
            if c == "o":
                name = t[j + 2:]
                if not name and k + 1 < len(args):
                    name, step = args[k + 1].text, 2
                if name and name not in _BASH_SET_O:
                    return Refusal("zsh_syntax", f"set -o {name}")
                break
            if c not in _SET_LETTERS:
                return Refusal("zsh_syntax", f"set {t[0]}{c}")
        k += step
    return None


#: `security` commands that print a keychain secret (or the whole keychain)
_KEYCHAIN_READS = frozenset({"find-generic-password", "find-internet-password",
                             "dump-keychain", "export"})


def _security_rule(args: list[Word]) -> Refusal | None:
    """macOS's `security`: Claude Code keeps its login in the keychain. A command that prints a
    secret, interactive mode (it reads commands from stdin) and a command word that is not a
    plain word are refused"""
    j = 0
    while j < len(args):
        t = args[j].text
        if t.startswith("-") and t != "-":
            if OPAQUE in t or set(t[1:]) & {"i", "p"}:
                return Refusal("credentials", "security's interactive mode")
            j += 1
            continue
        break
    if j >= len(args):
        return None
    w = args[j]
    if _NOT_LITERAL.search(w.raw) or w.opaque or w.glob or brace_expansion(w.raw):
        return Refusal("credentials", "security's command is not a plain word")
    if _fold(w.text) in _KEYCHAIN_READS:
        return Refusal("credentials", f"security {w.text}")
    return None
#: A word in a program's subcommand position that is not a plain literal: an expansion,
#: a substitution, a glob, a brace or a leading `~`
_NOT_LITERAL = re.compile(r"[$`*?\[{\x00]|^~")
#: An unquoted brace expansion (`{a,b}`, `{1..3}`) in a word's source; gh's own
#: placeholders (`{owner}`) have neither a comma nor `..`
_brace_expansion = brace_expansion

#: Options by which a recursive reader follows the links it meets inside its roots (BSD
#: grep's `-S` too: macOS's default grep)
_FOLLOW_LETTERS = {"grep": "RS", "egrep": "RS", "fgrep": "RS", "rgrep": "RS", "ugrep": "RS",
                   "rg": "L",
                   "ag": "f", "fd": "L", "fdfind": "L", "find": "L", "ls": "L", "du": "L",
                   "tar": "hL", "gtar": "h", "bsdtar": "hL", "cp": "L", "rsync": "Lk",
                   "tree": "l", "cpio": "L", "pax": "L"}
#: Archivers that follow every link unless told not to (`7z -snl`)
_ALWAYS_FOLLOW = frozenset({"7z", "7za", "7zr"})
#: tar's first word, when it has no dash, is a bundle of option letters (`tar chf o.tar d`)
_TARS = frozenset({"tar", "gtar", "bsdtar"})
_GREPS = frozenset({"grep", "egrep", "fgrep", "rgrep", "ugrep"})
_FOLLOW_WORDS = frozenset({"--dereference-recursive", "--follow", "-follow", "--dereference",
                           "--copy-links", "--copy-dirlinks", "--copy-unsafe-links"})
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
#: Boolean short flags that may precede `-o` in a bundled short-option word
_GIT_FORMAT_PATCH_SHORT_FLAGS = frozenset("nNskpq")
_GIT_ARCHIVE_SHORT_FLAGS = frozenset("lv0123456789")
#: Long options of `git format-patch` that take no argument (cannot consume the next word)
_GIT_FP_NO_ARG_LONG = frozenset({
    "--stdout", "--no-stdout", "--numbered", "--no-numbered", "--signoff", "--no-signoff",
    "--cover-letter", "--no-cover-letter", "--numbered-files", "--no-numbered-files",
    "--keep-subject", "--no-keep-subject", "--binary", "--no-binary", "--zero-commit",
    "--no-zero-commit", "--ignore-if-in-upstream", "--no-ignore-if-in-upstream",
    "--no-stat", "--stat", "--quiet", "--no-quiet", "--progress", "--no-progress",
    "--force-in-body-from", "--no-force-in-body-from", "--root",
})
MAX_DEPTH = 8
_RESERVED = frozenset({"{", "}", "!", "if", "then", "else", "elif", "fi", "do", "done", "while",
                       "until", "function", "coproc", "[[", "]]", "for", "select", "case", "in",
                       "esac"})


def _follows(prog: str, args: list[Word], letters: set[str]) -> bool:
    """Whether a recursive reader follows links found inside its roots (`grep -R`, `rg -L`,
    `find -L`, `ls -RL`, `du -L`, `tar -h`, `cp -RL`, `rsync -L`; `zip` and `scp -r` always,
    `zip -y` not)"""
    if prog == "zip":
        return not ("y" in letters or any(w.text == "--symlinks" for w in args))
    if prog == "scp":
        return True
    if prog in _ALWAYS_FOLLOW:
        return not any(w.text == "-snl" for w in args)
    if any(w.text in _FOLLOW_WORDS for w in args):
        return True
    return bool(set(_FOLLOW_LETTERS.get(prog, "")) & letters)


def _read_roots(ctx: Context) -> list[tuple[str, str]]:
    """What a recursive reader may not reach, with the rule it breaks"""
    return [*((t, "transcripts") for t in ctx.transcripts),
            *((f, "credentials") for f in _login_files(ctx)),
            *((d, "vendor_dir") for d in ctx.vendor_dirs)]


@functools.lru_cache(maxsize=64)
def _folded_read_roots(ctx: Context) -> tuple[tuple[str, str], ...]:
    """The read roots (`_read_roots`) folded, as given and by real path"""
    roots = _read_roots(ctx)
    return tuple(dict.fromkeys([*((_fold(r), rule) for r, rule in roots),
                                *((_fold(_place_realpath(r)), rule) for r, rule in roots)]))


def _root_reached(paths: Iterable[str], ctx: Context, recursive: bool) -> str | None:
    """The rule of a read root (`_read_roots`) that a reader at `paths` (named and real)
    reaches: one the reader is at or under, or, when it recurses, one under it. The one
    ancestor check of the file tools and the shell's tree readers; compared folded"""
    fpaths = [_fold(x) for x in paths]
    # the read roots by their real paths too (a config dir given through a link)
    for root, rule in _folded_read_roots(ctx):
        if any(_under(x, root) or (recursive and _under(root, x)) for x in fpaths):
            return rule
    return None


@_fail_closed
def _own_git_dirs(ctx: Context) -> frozenset[str]:
    """The real git directories of the session's places and of its cluster's clone: the only
    `.git` a walk skips (a `.git` planted anywhere else is walked like any directory)"""
    places = [*ctx.own]
    if ctx.cluster_id and not ctx.is_judge:
        places.append(f"{ctx.cluster_home}/clusters/{ctx.cluster_id}/clone")
    return frozenset(_place_realpath(p + "/.git") for p in places
                     if os.path.isdir(p + "/.git"))


@_fail_closed
def _followed_rule(root: str, ctx: Context, skip: tuple[str, ...] = ()) -> str | None:
    """Walk `root` as a link-following reader does (within the entry budget, `.git` aside):
    the rule the real path of any link under it breaks for a read, or of a directory above a
    guarded place it leads to; the directories links lead to are walked in turn. A directory
    whose name matches `skip` (the reader's own `--exclude-dir`) is not entered: the reader
    does not enter it either. Links are checked whatever their name. One `scandir` per
    directory, no `stat` per entry"""
    roots = _read_roots(_folded(ctx))
    # the guarded places by their real paths too (a home reached through a link)
    roots += [(_fold(_place_realpath(r)), rule) for r, rule in _read_roots(ctx)]
    own_git = _own_git_dirs(ctx)
    # a root that is itself a link is read where it leads
    read_guarded = _read_guarded(ctx)
    if os.path.islink(root):
        rule = _physical_rule(root, ctx, write=False)
        if rule in read_guarded:
            return rule
        if ctx.is_judge and (
            _judge_outside_own(_fold(_physical(root, ctx)), ctx)
            or _judge_outside_own(_fold(_realpath(root)), ctx)
        ):
            return "cluster_home"
    todo, seen = [root], {root}
    while todo:
        d = todo.pop()
        try:
            it = os.scandir(d)
        except OSError:
            continue
        with it:
            count = 0
            for e in it:
                count += 1
                if count == 1024:
                    _budget.spend(entries=count)
                    count = 0
                try:
                    link = e.is_symlink()
                    folder = not link and e.is_dir(follow_symlinks=False)
                except OSError:
                    continue
                if folder and not (e.name == ".git" and _realpath(e.path) in own_git) and not (
                        skip and any(fnmatch.fnmatchcase(e.name, g) for g in skip)):
                    todo.append(e.path)
                if not link:
                    continue
                real = _physical(e.path, ctx)
                rule = _physical_rule(e.path, ctx, write=False)
                if rule in read_guarded:
                    return rule
                bare = _fold(_realpath(e.path))
                freal = _fold(real)
                if ctx.is_judge and (
                    _judge_outside_own(freal, ctx) or _judge_outside_own(bare, ctx)
                ):
                    return "cluster_home"
                for r, rule in roots:
                    if _under(r, freal) or _under(r, bare):
                        return rule
                if real not in seen and not _under(real, root) and os.path.isdir(real):
                    seen.add(real)
                    todo.append(real)
            _budget.spend(entries=count)
    return None


def _safe_key(key: str) -> bool:
    k = key.casefold()
    return k in _SAFE_KEYS or k.startswith(_SAFE_KEY_PREFIX)


#: CPython 3.12's options, exactly as its `python3 --help-all` lists them (a test compares):
#: the short flags with no value, those that take one (the rest of the group or the next
#: word), and the long options with none and with one (the next word). An option word outside
#: the table, and any option of another interpreter (PyPy: no table), is never guessed at
_PY_TABLE_VERSION = (3, 12)
_PY_FLAGS = frozenset("bBdEhiIOPqsSuvVx?")
_PY_VALUE_FLAGS = frozenset("WX")
_PY_LONG = frozenset({"--help", "--help-env", "--help-xoptions", "--help-all", "--version"})
_PY_VALUE_LONG = frozenset({"--check-hash-based-pycs"})
#: Modules refused as `python -m`: every attach tool's name as a module (`py-spy` is
#: `py_spy`), and the debuggers that are modules only (pdb's command language, or an attach)
_ATTACH_MODULES = frozenset({n.replace("-", "_") for n in _ATTACH_ALWAYS} | {
    "pdb", "bdb", "ipdb", "pudb", "debugpy", "pydevd", "pyrasite", "frida_tools"})
#: Python debugger modules that are files a script word can name (`.../pdb.py`); a tree file
#: named after another tool (`./gdb.py`) is the session's own code
_DEBUGGER_FILES = frozenset({"pdb", "bdb", "ipdb", "pudb", "debugpy", "pydevd", "pyrasite",
                             "frida_tools"})
#: Modules that run another module, program or code named by a later word (`-m runpy pdb`,
#: `-m cProfile -m pdb`, `-m timeit '<code>'`, `-m pipx run gdb`): their later words are all
#: judged, with no parser for each (casefolded)
_REENTRY_MODULES = frozenset({"runpy", "cprofile", "profile", "trace", "timeit", "coverage",
                              "kernprof", "ipython", "code", "pipx", "uv"})


def _python_module(prog: str, args: list[Word]) -> tuple[str, int] | None:
    """The module `python -m` runs and where its own words start, read exactly as CPython 3.12
    reads its options: `-m mod`, `-mmod`, `-m` ending a short-flag group (`-Im mod`), after
    `-W`/`-X` values; `-c`, a script, `-` or `--` ends them. An option word outside the table,
    one it cannot read, and any option of another interpreter give OPAQUE as the module"""
    found = _python_target(prog, args)
    return None if found is None or found[0] == _SCRIPT else (found[1], found[2])


_SCRIPT = "script"


def _python_target(prog: str, args: list[Word]) -> tuple[str, str, int] | None:
    """What a `python` command runs, by the one option reader: ("module", name, k) for `-m`,
    (_SCRIPT, word, k) for a script file at `args[k]`, ("module", OPAQUE, k) when an option
    cannot be read exactly; None for `-c`, `-` (the program on stdin, which the guard does not
    parse) or nothing. `--` ends the options: the next word is the script"""
    cpython = re.fullmatch(r"python[0-9.]*", _fold(prog)) is not None
    k = 0
    while k < len(args):
        t = args[k].text
        if t == "--" and k + 1 < len(args) and args[k + 1].text != "-":
            script = args[k + 1].text
            return ("module", OPAQUE, k + 1) if script.startswith(OPAQUE) else (
                _SCRIPT, script, k + 1)
        if t in ("-", "--"):
            return None
        if not t.startswith(("-", OPAQUE)):
            return _SCRIPT, t, k
        if OPAQUE in t or not cpython:
            return "module", OPAQUE, k
        if t.startswith("--"):
            if t not in _PY_LONG | _PY_VALUE_LONG:
                return "module", OPAQUE, k
            k += 2 if t in _PY_VALUE_LONG else 1
            continue
        for j, c in enumerate(t[1:], 1):
            if c == "c":
                return None
            if c == "m":
                if t[j + 1:]:
                    return "module", t[j + 1:], k + 1
                return ("module", args[k + 1].text, k + 2) if k + 1 < len(args) else None
            if c in _PY_VALUE_FLAGS:
                k += j + 1 == len(t)  # the value is the next word
                break
            if c not in _PY_FLAGS:
                return "module", OPAQUE, k
        k += 1
    return None


def _abbrev_of(token: str, options: Iterable[str]) -> str | None:
    """The option `token` names, exactly or as git's unambiguous-prefix abbreviation"""
    name = token.split("=", 1)[0]
    if len(name) < 3 or not name.startswith("--"):
        return None
    return next((o for o in options if o.startswith(name)), None)


#: A `kill` target the guard can name: a job (`%1`, `%+`, `%%`, `%name`) or `$!`, the last
#: background job of the same shell
_KILL_JOB = re.compile(r"%(?:\d+|[+%-]|[\w.][\w.-]*)")
_KILL_LAST = frozenset({"$!", '"$!"', "${!}", '"${!}"'})


def _kill_rule(args: list[Word], tail_opaque: bool) -> Refusal | None:
    """`kill` only of targets the guard can name: a job, `$!`, or a literal pid this session
    started (a descendant of its CLI process, `session_root`).
    Refused: 0 (the process group), a negative pid (a group, -1: every process), `$PPID`, `$$`,
    and any word it cannot read (`$(pgrep ...)`, `$x`, a glob), or targets from stdin
    (`pgrep x | xargs kill`)"""
    if tail_opaque:
        return Refusal("signal_sender", "kill with targets the guard cannot read")
    if args and not args[0].opaque and (args[0].text in ("-l", "-L", "--list", "--help")
                                        or args[0].text.startswith("-l")):
        return None  # lists signal names
    i = 0
    while i < len(args):
        w = args[i]
        if w.opaque:
            break
        if w.text == "--":
            i += 1
            break
        if w.text in ("-s", "-n", "--signal"):
            i += 2
            continue
        if i == 0 and w.text.startswith("-") and len(w.text) > 1:
            i += 1  # the signal: `-9`, `-KILL`, `-SIGTERM`, `-s9`
            continue
        break
    pids: list[int] = []
    for w in args[i:]:
        if w.raw in _KILL_LAST:
            continue
        if w.opaque or w.glob:
            return Refusal("signal_sender", f"kill {w.raw}: a target the guard cannot read")
        t = w.text
        if _KILL_JOB.fullmatch(t):
            continue
        if re.fullmatch(r"[1-9]\d*", t) and int(t) > 1:
            pids.append(int(t))
            continue
        return Refusal("signal_sender", f"kill {w.raw}")
    if pids:
        outside = _first_outside(pids)
        if outside is not None:
            return Refusal("signal_sender", f"kill {outside}: not a process this session "
                           "started")
    return None


#: Where `ps` is: absolute paths only, never the hook's PATH (the hook runs in the session's
#: tree, and a relative PATH entry would let the session plant a `ps`). macOS has `/bin/ps`;
#: Linux has `/bin/ps` (procps, or `/bin` a link to `/usr/bin`) or `/usr/bin/ps`
PS_PATHS = ("/bin/ps", "/usr/bin/ps")


def _ps() -> str | None:
    return next((p for p in PS_PATHS if os.path.isfile(p) and os.access(p, os.X_OK)), None)


@_fail_closed
def _process_table() -> dict[int, tuple[int, str]] | None:
    """pid: (parent pid, command line) of every process, from one `ps` run. `-ww`: procps
    cuts the command at `$COLUMNS` without it, and the hook-run marker could be cut off"""
    ps = _ps()
    if ps is None:
        return None
    try:
        out = subprocess.run([ps, "-ww", "-A", "-o", "pid=,ppid=,command="],
                             capture_output=True, text=True, timeout=3,
                             stdin=subprocess.DEVNULL).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    table: dict[int, tuple[int, str]] = {}
    for line in out.splitlines():
        parts = line.split(None, 2)
        if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
            table[int(parts[0])] = (int(parts[1]), parts[2] if len(parts) > 2 else "")
    return table or None


#: A hook command line: a process running one, or the shell that wraps it, is never a target.
#: Every vendor's hook verb: `cluster hook` (Claude), `cluster agy-hook` and any later
#: `cluster <vendor>-hook` (the vendor facts carry no hook command, so the verb's shape)
_HOOK_LINE = re.compile(r"(?:^|[\s/])cluster\s+(?:[a-z][a-z0-9]*-)?hook\b|"
                        r"CLUSTER_HOOK_ALLOW_EXIT")


def _program_name(command_line: str) -> str:
    return posixpath.basename(command_line.split(None, 1)[0]) if command_line.strip() else ""


#: Between the hook and its session's CLI: the shell that runs the hook command, and the hook's
#: own interpreter
_HOOK_RUNNERS = re.compile(r"-?(?:sh|bash|zsh|dash|ksh|fish|python[\d.]*|cluster|uv)",
                           re.I)


@_fail_closed
def session_root(table: dict[int, tuple[int, str]]) -> tuple[int, set[int]] | None:
    """The session's CLI process (the first ancestor of this hook process that is neither a
    shell nor the hook's interpreter) and the hook's own ancestry up to it; None when unknown.
    None too when the guard runs in no hook process: a holder's in-process gate (agy's
    permission answer, Codex's approval answer) is not under the CLI, so its ancestors name
    no session (under a terminal, every process of that terminal would pass)"""
    pid = os.getpid()
    if not _HOOK_LINE.search(table.get(pid, (0, ""))[1]):
        return None
    chain = {pid}
    for _ in range(32):
        parent = table.get(pid, (0, ""))[0]
        if parent <= 1:
            return None
        chain.add(parent)
        if not _HOOK_RUNNERS.fullmatch(_program_name(table.get(parent, (0, ""))[1])):
            return parent, chain
        pid = parent
    return None


@_fail_closed
def _first_outside(pids: list[int]) -> int | None:
    """The first of `pids` this session did not start (`_session_started`), from one process
    snapshot for them all; None when it started every one"""
    table = _process_table()
    found = session_root(table) if table is not None else None
    for pid in pids:
        if table is None or found is None or not _started(pid, table, found):
            return pid
    return None


@_fail_closed
def _session_started(pid: int) -> bool:
    """Whether `pid` is a descendant of the session's CLI process, and none of the hook's own
    ancestors (the CLI, the shell running the hook) nor another hook run (a parallel call)"""
    return _first_outside([pid]) is None


def _started(pid: int, table: dict[int, tuple[int, str]],
             found: tuple[int, set[int]]) -> bool:
    if pid not in table:
        return False
    root, own = found
    if pid in own:
        return False
    for _ in range(256):
        if _HOOK_LINE.search(table.get(pid, (0, ""))[1]):
            return False
        pid = table.get(pid, (0, ""))[0]
        if pid == root:
            return True
        if pid <= 1:
            return False
    return False


def _plain(w: Word) -> bool:
    """A word the shell passes as written, its quotes removed: no glob, no brace expansion,
    no array elements, no expansion of any kind. An option allowlist judges a word as
    written, so only a plain word can be judged: `*` or `{--pre=sh,x}` may become an option
    (a file named `--pre=sh` in the tree), a variable any word"""
    return (not w.opaque and not w.glob and not w.elements and w.live == ""
            and not brace_expansion(w.raw))


def _word_has_dollar_quote(raw: str) -> bool:
    """Whether a single shell word's source `raw` uses unquoted `$'...'` or `$"..."` (including
    inside `$(...)` or backticks in double quotes; `raw` has no comments or heredoc bodies)"""
    i, n = 0, len(raw)
    while i < n:
        c = raw[i]
        if c == "\\":
            i += 2
        elif c == "'":
            end = raw.find("'", i + 1)
            i = n if end < 0 else end + 1
        elif c == '"':
            i += 1
            while i < n and raw[i] != '"':
                if raw[i] == "\\":
                    i += 2
                elif raw.startswith("$(", i):
                    depth, j = 0, i + 1
                    while j < n:
                        if raw[j] == "\\":
                            j += 2
                            continue
                        if raw[j] == "'":
                            end = raw.find("'", j + 1)
                            j = n if end < 0 else end + 1
                            continue
                        if raw[j] == '"':
                            j += 1
                            while j < n and raw[j] != '"':
                                j += 2 if raw[j] == "\\" else 1
                            j += 1
                            continue
                        depth += (raw[j] == "(") - (raw[j] == ")")
                        if depth == 0:
                            break
                        j += 1
                    if _word_has_dollar_quote(raw[i + 2:j]):
                        return True
                    i = j + 1
                elif raw[i] == "`":
                    j = i + 1
                    while j < n and raw[j] != "`":
                        j += 2 if raw[j] == "\\" else 1
                    if _word_has_dollar_quote(raw[i + 1:j]):
                        return True
                    i = j + 1
                else:
                    i += 1
            i += 1
        elif c == "$" and i + 1 < n and raw[i + 1] in ("'", '"'):
            return True
        else:
            i += 1
    return False


def _parsed_has_dollar_quote(commands: list[Command], src: str, seeds: Mapping[str, str],
                             untracked: frozenset[str]) -> bool:
    """Whether any parsed word in `commands` used `$'...'` (ANSI-C quoting) or `$"..."` (locale
    translation), including `\\<newline>` between `$` and the quote. Operates on
    `hook_shell.parse`'s isolated words so comments, heredoc bodies, and double-quoted `$(...)`
    can never desynchronize quote parity"""
    if re.search(r"\$(?:\\\n)+['\"]", src):
        return True
    if "$'" not in src and '$"' not in src:
        return False
    local_vars = {k: v for k, v in seeds.items() if k not in untracked}
    for cmd in commands:
        for w in [*cmd.words, *(r.target for r in cmd.redirects)]:
            if (not w.raw and w.text) or _word_has_dollar_quote(w.raw):
                return True
            if w.raw.startswith('"') and f"${w.raw}" in src:
                return True
            if w.raw and not w.elements:
                # `hook_shell` sets `word_start` after a leading `$'...'` segment, so `w.raw`
                # drops that prefix and no longer re-parses to `w.text`
                try:
                    reparsed = parse(w.raw, local_vars, untracked)
                except (ParseError, ZshSyntax):
                    return True
                if (len(reparsed.commands) != 1 or len(reparsed.commands[0].words) != 1
                        or reparsed.commands[0].words[0].text != w.text):
                    return True
        if cmd.words and all(assignment(w.text) for w in cmd.words):
            for w in cmd.words:
                name, value = assignment(w.text) or ("", "")
                if OPAQUE in value or name in untracked:
                    local_vars.pop(name, None)
                else:
                    local_vars[name] = value
    return False


_ENV_S_MAP = {"n": "\n", "r": "\r", "t": "\t", "f": "\f", "v": "\v", "_": " ",
              "#": "#", "$": "$", "'": "'", '"': '"', "\\": "\\"}


def _split_env_s(s: str) -> list[Word] | None:
    """Split BSD/GNU `env -S` string `s` into its argv words, decoding `\\n`, `\\"`, `\\'`,
    `\\_`, `\\c` and marking `${...}` as OPAQUE; None on an unclosed quote or `${`"""
    words: list[Word] = []
    buf: list[str] = []
    started = False
    i, n = 0, len(s)

    def flush() -> None:
        nonlocal started
        if started:
            text = "".join(buf)
            raw = text if OPAQUE in text else "'" + text.replace("'", "'\"'\"'") + "'"
            words.append(Word(text, raw, live="" if OPAQUE not in text else None))
            buf.clear()
            started = False

    while i < n:
        c = s[i]
        if c in " \t\n\r\f\v":
            flush()
            i += 1
        elif c == "#" and not started:
            break
        elif c == "'":
            started = True
            i += 1
            while i < n and s[i] != "'":
                if s[i] == "\\" and i + 1 < n and s[i + 1] in ("'", "\\"):
                    buf.append(s[i + 1])
                    i += 2
                else:
                    buf.append(s[i])
                    i += 1
            if i >= n:
                return None
            i += 1
        elif c == '"':
            started = True
            i += 1
            while i < n and s[i] != '"':
                if s[i] == "\\" and i + 1 < n:
                    e = s[i + 1]
                    if e == "c":
                        flush()
                        return words
                    buf.append(_ENV_S_MAP.get(e, e))
                    i += 2
                elif s.startswith("${", i):
                    end = s.find("}", i + 2)
                    if end < 0:
                        return None
                    buf.append(OPAQUE)
                    i = end + 1
                else:
                    buf.append(s[i])
                    i += 1
            if i >= n:
                return None
            i += 1
        elif c == "\\" and i + 1 < n:
            e = s[i + 1]
            if e == "_":
                flush()
            elif e == "c":
                flush()
                return words
            else:
                started = True
                buf.append(_ENV_S_MAP.get(e, e))
            i += 2
        elif s.startswith("${", i):
            end = s.find("}", i + 2)
            if end < 0:
                return None
            started = True
            buf.append(OPAQUE)
            i = end + 1
        else:
            started = True
            buf.append(c)
            i += 1
    flush()
    return words


#: A single double-quoted word with no `@` expansion (`"$@"`, `"${a[@]}"`): always exactly
#: one argv word in POSIX sh, bash and zsh (never elides to 0 words or splits into 2+)
_SINGLE_QUOTED_ARG = re.compile(r'"(?:[^"\\@]|\\.)*"')


def _xargs_arg_err(opt: str, words: list[Word], next_i: int, *,
                   require_literal: bool = False) -> str | None:
    """Error message if the separate-word argument `words[next_i]` to `xargs` option `opt` is
    missing, or can expand to 0 or multiple argv words (or, for `-I`/`-J`, is opaque)."""
    if next_i >= len(words):
        return f"missing argument for xargs {opt}"
    arg = words[next_i]
    if brace_expansion(arg.raw):
        return f"brace expansion as argument to xargs {opt} ({arg.raw[:40]})"
    if arg.glob:
        return f"glob as argument to xargs {opt} ({arg.raw[:40]})"
    if arg.opaque:
        if require_literal:
            return f"opaque placeholder for xargs {opt}"
        if not _SINGLE_QUOTED_ARG.fullmatch(arg.raw):
            return f"opaque argument for xargs {opt} ({arg.raw[:40]})"
    elif any(c in arg.expanding for c in "$`") and not _SINGLE_QUOTED_ARG.fullmatch(arg.raw):
        return f"unquoted expansion as argument to xargs {opt} ({arg.raw[:40]})"
    return None


def _scan_xargs_opts(words: list[Word]) -> tuple[int, list[str], str | None]:
    """Scan `xargs` options from `words[0]`, returning `(cmd_index, placeholders, error)`.
    Handles GNU, BSD/macOS and BusyBox short and long options, including optional-attached-value
    options (`-e`, `-i`, `-l`, `--eof`, `--replace`, `--max-lines`) that never consume the next
    word. Fails closed on any opaque/glob/brace/unquoted-expanding option or option argument,
    unknown option letter or name, ambiguous long-option abbreviation, unexpected `=` on a
    no-arg long option, missing required argument, or opaque replacement placeholder."""
    placeholders: list[str] = []
    i = 0
    while i < len(words):
        w = words[i]
        t = w.text
        if t == "--":
            return i + 1, placeholders, None
        if not t.startswith("-") or t == "-":
            return i, placeholders, None
        if w.opaque:
            return i, placeholders, f"opaque xargs option ({w.raw[:40]})"
        if brace_expansion(w.raw):
            return i, placeholders, f"brace expansion in xargs option ({w.raw[:40]})"
        if w.glob:
            return i, placeholders, f"glob in xargs option ({w.raw[:40]})"
        if any(c in w.expanding for c in "$`") and not _SINGLE_QUOTED_ARG.fullmatch(w.raw):
            return i, placeholders, f"unquoted expansion in xargs option ({w.raw[:40]})"
        if t.startswith("--"):
            name, has_eq, val = t.partition("=")
            if len(name) < 3:
                return i, placeholders, f"unreadable xargs option ({t[:40]})"
            matches = [o for o in _XARGS_LONG_ALL if o.startswith(name)]
            if name in matches:
                opt = name
            elif len(matches) == 1:
                opt = matches[0]
            else:
                return i, placeholders, f"unknown or ambiguous xargs option ({name[:40]})"
            if opt in _XARGS_LONG_NO_ARG:
                if has_eq:
                    return i, placeholders, f"unexpected argument on xargs {opt}"
                i += 1
            elif opt in _XARGS_LONG_REQ_ARG:
                if has_eq:
                    i += 1
                else:
                    err = _xargs_arg_err(opt, words, i + 1)
                    if err is not None:
                        return i, placeholders, err
                    i += 2
            else:  # _XARGS_LONG_OPT_ARG: --eof, --replace, --max-lines
                if opt == "--replace":
                    placeholders.append((val or "{}") if has_eq else "{}")
                i += 1
            continue
        consumed_next = False
        for k, ch in enumerate(t[1:], 1):
            if ch in _XARGS_SHORT_NO_ARG:
                continue
            if ch in _XARGS_SHORT_REQ_ARG:
                if k + 1 < len(t):
                    val = t[k + 1:]
                    if ch in ("I", "J") and val:
                        placeholders.append(val)
                else:
                    consumed_next = True
                    err = _xargs_arg_err(f"-{ch}", words, i + 1,
                                         require_literal=ch in ("I", "J"))
                    if err is not None:
                        return i, placeholders, err
                    if ch in ("I", "J") and words[i + 1].text:
                        placeholders.append(words[i + 1].text)
                break
            if ch in _XARGS_SHORT_OPT_ARG:
                val = t[k + 1:]
                if ch == "i":
                    placeholders.append(val or "{}")
                break
            return i, placeholders, f"unknown xargs option (-{ch} in {t[:40]})"
        i += 2 if consumed_next else 1
    return i, placeholders, None


def _xargs_has_replace(opts: list[Word]) -> bool:
    """Whether validated `xargs` options (`args[:j]` from `_scan_xargs_opts`) include any
    replace-string option (`-I`, `-J`, `-i`, `--replace`, including empty `-I ''`)"""
    i = 0
    while i < len(opts):
        t = opts[i].text
        if t == "--":
            break
        if t.startswith("--"):
            name, has_eq, _ = t.partition("=")
            matches = [o for o in _XARGS_LONG_ALL if o.startswith(name)]
            opt = name if name in matches else (matches[0] if len(matches) == 1 else "")
            if opt == "--replace":
                return True
            i += 2 if (opt in _XARGS_LONG_REQ_ARG and not has_eq) else 1
            continue
        if t.startswith("-") and len(t) > 1:
            consumed_next = False
            for k, ch in enumerate(t[1:], 1):
                if ch in ("I", "J", "i"):
                    return True
                if ch in _XARGS_SHORT_REQ_ARG:
                    consumed_next = k + 1 == len(t)
                    break
                if ch in _XARGS_SHORT_OPT_ARG:
                    break
            i += 2 if consumed_next else 1
            continue
        i += 1
    return False


def _xargs_placeholders(opts: list[Word]) -> list[str]:
    """Replacement placeholder strings active on `xargs` (`-I`, `-J`, `-i`, `--replace`,
    including bundled short flags such as `-0I` and `-0i`)"""
    return _scan_xargs_opts(opts)[1]


def _text_arg(prog: str, args: list[Word], j: int) -> bool:
    """`args[j]` is the bare word naming a vendor CLI (`agy`, `codex`) where the unknown
    program `prog` reads it as text, by that vendor's `harness.VendorFacts.text_args`
    (`pytest -k agy`): the only place an unknown program's CLI word is not run. Fail closed:
    a list of the programs that run it could never be whole"""
    w = args[j]
    facts = None if w.opaque else harness.VENDOR_FACTS.get(_fold(w.text))
    if facts is None or not facts.text_args:
        return False
    if not all(_plain(a) for a in args):
        return False  # `make * agy`: a file named `SHELL=agy` makes make run it
    options = dict(facts.text_args).get(prog, ())
    return "" in options or (j > 0 and args[j - 1].text in options)


def _module_rule(module: str) -> Refusal | None:
    """A module `python -m` must not run: `cluster`, `jarvis`, an attach tool or debugger"""
    name = module.split(".")[0].replace("-", "_").casefold()
    if name == "cluster":
        return Refusal("cluster_not_simple", f"python -m {module}")
    if name == "jarvis":
        return Refusal("jarvis")
    if name in _ATTACH_MODULES:
        # attaches to a running process or runs a debugger's command language (pdb: `-p` on
        # Python 3.14, stdin, `.pdbrc`)
        return Refusal("process_attach", f"python -m {module}")
    return None


#: Programs that fetch and run a tool named by a package spec, where a URL or VCS spec is
#: refused on top of the name check every program's later words get
_LAUNCHERS = frozenset({"uv", "uvx", "pipx", "npx", "bunx", "bun", "pnpm", "pnpx", "npm", "yarn"})


def _spec_name(text: str, launcher: bool) -> str | None:
    """A later word as the tool a package spec names: the leading name, casefolded, `_` and
    `.` read as `-`. After a launcher any word (and an `--opt=` value) gives its leading name,
    and OPAQUE when no plain name can be read from it: an aliased or bare-`@` npm spec, a
    `npm:`/`github:`/`file:`/URL/VCS form, a tarball. After any other program only a word whose
    name is followed by a spec (`@`, `[`, `(`, `==`, `;`, `,`...) or by nothing is read
    (`pnpx memray@1`, `poetry run Py_Spy`; not `gdb.sh`, `perf/x.py`). A scoped npm name
    (`@scope/name`) gives the name after the scope"""
    value = (text.split("=", 1)[1] if launcher and text.startswith("--") and "=" in text
             else text)
    if launcher:
        # a scoped npm name (`@types/node`, `@scope/x@1`) is judged by the name after the scope
        value = re.sub(r"^\s*@[A-Za-z0-9._-]+/(?=[A-Za-z0-9._-])", "", value)
    if launcher and re.search(
            r"^\s*@|(?:^|@)\s*(?:[a-z]+\+)?(?:npm|github|gitlab|bitbucket|gist|file|link|"
            r"workspace|git|https?|ssh):|://|\.t(?:ar\.)?gz$", value, re.I):
        return OPAQUE
    if re.match(r"\s*[A-Za-z_][A-Za-z0-9_]*=(?!=)", value):
        return None  # an environment assignment (`uv run GIT_DIR=x git`): judged as one
    m = re.match(r"\s*([A-Za-z0-9._-]+)" + ("" if launcher else r"(?=$|==|[@\[(<>~!;,])"), value)
    if not m:
        return None
    name = m.group(1).casefold().replace("_", "-")
    dotted = name.replace(".", "-")
    # `.` is `-` in a package name (`Py.Spy`), but only to reach a listed name: a file name
    # (`gdb.sh`) is no debugger family
    name = dotted if dotted in _GUARDED_PROGRAMS else name
    # `_` read as `-` must not make a `git-` program of another word (`GIT_LFS`)
    return None if name.startswith("git-") and "_" in m.group(1) else name


def _guarded_program(text: str) -> bool:
    if OPAQUE in text:
        return False
    text = _fold(text)
    b = posixpath.basename(text)
    return (b in _GUARDED_PROGRAMS or _attach_program(b) or b.startswith("git-")
            or "claude/versions/" in text or "@anthropic-ai/claude-code" in text)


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
    b = posixpath.basename(text)
    return b in _RULED or bool(_INTERPRETERS.fullmatch(b))


_ESCAPE = re.compile(r"\\(x[0-9A-Fa-f]{1,2}|u[0-9A-Fa-f]{1,4}|U[0-9A-Fa-f]{1,8}|0?[0-7]{1,3}"
                     r"|[abcefnrtv\\'\"])")
#: Bash `echo -e`, zsh `echo`/`echo -e`, and POSIX `printf %b` require a leading `0` on octal
_OCTAL_ZERO_ESCAPE = re.compile(r"\\(x[0-9A-Fa-f]{1,2}|u[0-9A-Fa-f]{1,4}|U[0-9A-Fa-f]{1,8}|"
                                r"0[0-7]{1,3}|[abcefnrtv\\'\"])")
#: In a `printf` format string, octal escapes take at most 3 digits (`\0120` is `\n` + `0`),
#: and zsh builtin `printf` treats `\c` as early-stop (refused via `stopped` in `_printf`)
_PRINTF_ESCAPE = re.compile(r"\\(x[0-9A-Fa-f]{1,2}|u[0-9A-Fa-f]{1,4}|U[0-9A-Fa-f]{1,8}|[0-7]{1,3}"
                            r"|[abcefnrtv\\'\"])")
_SIMPLE_ESCAPES = {"a": "\a", "b": "\b", "e": "\x1b", "f": "\f", "n": "\n", "r": "\r",
                   "t": "\t", "v": "\v", "\\": "\\", "'": "'", '"': '"'}


def _decode_escapes_inner(text: str, *, printf_fmt: bool = False,
                          octal_zero: bool = False) -> tuple[str, bool]:
    """Decode printf / `echo -e` escapes into (text, stopped_by_backslash_c). Octal wraps mod
    256 (matching `ansi_c` and POSIX/bash/zsh `printf`), and NUL or raw non-ASCII bytes
    (`>= 0x80`) or invalid `\\u`/`\\U` code points become `OPAQUE`"""
    rx = _PRINTF_ESCAPE if printf_fmt else (_OCTAL_ZERO_ESCAPE if octal_zero else _ESCAPE)
    out: list[str] = []
    pos = 0
    stopped = False
    for m in rx.finditer(text):
        if m.start() > pos:
            out.append(text[pos:m.start()])
        e = m.group(1)
        if e == "c":
            stopped = True
            pos = len(text)
            break
        if e[0] == "x":
            v = int(e[1:], 16)
            out.append(chr(v) if 0 < v < 0x80 else OPAQUE)
        elif e[0] in "uU":
            v = int(e[1:], 16)
            out.append(chr(v) if 0 < v <= 0x10FFFF and not (0xD800 <= v <= 0xDFFF) else OPAQUE)
        elif e[0] in "01234567":
            v = int(e, 8) & 0xFF
            out.append(chr(v) if 0 < v < 0x80 else OPAQUE)
        else:
            out.append(_SIMPLE_ESCAPES[e])
        pos = m.end()
    if pos < len(text):
        out.append(text[pos:])
    return "".join(out), stopped


def decode_escapes(text: str, *, printf_fmt: bool = False) -> str:
    """What printf, `echo -e` and `$'...'` make of `\\x67`, `\\165`, `\\u0067`, `\\n`: octal
    wraps mod 256, and NUL or raw non-ASCII bytes (`>= 0x80`) become `OPAQUE`"""
    return _decode_escapes_inner(text, printf_fmt=printf_fmt)[0]


_FMT_SPEC = re.compile(r"%(%|([-+ #0]*)(\*|\d*)(?:\.(\*|\d*))?([sdbqcixXu])|.)")


def _parse_printf_int(value: str) -> int | None:
    """POSIX `printf` integer argument: decimal, `0`-octal, `0x`-hex, or `'c`/`\"c` char code"""
    s = value.strip()
    if not s:
        return 0
    if len(s) >= 2 and s[0] in ("'", '"'):
        return ord(s[1])
    try:
        return int(s, 0)
    except ValueError:
        return None


_MAX_PRINTF_OUT = 65536


def _printf(fmt: str, args: list[str], *, octal_zero: bool = True) -> str | None:
    """What `printf fmt args...` prints, repeating `fmt` for excess args and modelling field
    widths, `%c`, `%q`, `%.Ns`, `%b` `\\c` stop, and integer `%d`/`%i`/`%u`/`%x`/`%X`; None on
    dynamic `*`, positional `%n$`, `\\c` in format, precision on `%b`/`%c`/`%q`, control chars
    in `%q`, unsupported `%` specifiers, or output exceeding `_MAX_PRINTF_OUT`"""
    decoded, fmt_stopped = _decode_escapes_inner(fmt, printf_fmt=True)
    if fmt_stopped or OPAQUE in decoded or re.search(r"%[1-9]\d*\$", decoded):
        return None
    matches = list(_FMT_SPEC.finditer(decoded))
    has_conv = any(m.group(1) != "%" for m in matches)
    out: list[str] = []
    total_len = 0
    k = 0
    while True:
        start_k = k
        pos = 0
        stopped = False
        for m in matches:
            if m.start() > pos:
                chunk = decoded[pos:m.start()]
                total_len += len(chunk)
                if total_len > _MAX_PRINTF_OUT:
                    return None
                out.append(chunk)
            pos = m.end()
            if m.group(1) == "%":
                total_len += 1
                if total_len > _MAX_PRINTF_OUT:
                    return None
                out.append("%")
                continue
            conv = m.group(5)
            if conv is None or m.group(3) == "*" or m.group(4) == "*":
                return None  # unknown specifier or dynamic `*` width/precision
            flags = m.group(2) or ""
            w_str, p_str = m.group(3), m.group(4)
            if w_str and (len(w_str) > 6 or int(w_str) > _MAX_PRINTF_OUT):
                return None
            if p_str and (len(p_str) > 6 or int(p_str) > _MAX_PRINTF_OUT):
                return None
            width = int(w_str) if w_str else 0
            prec = (int(p_str) if p_str else 0) if p_str is not None else None
            value = args[k] if k < len(args) else ""
            k += 1
            if conv == "b":
                if prec is not None:
                    return None  # bash/zsh ignore precision on %b
                val, stopped = _decode_escapes_inner(value, octal_zero=octal_zero)
                if OPAQUE in val:
                    return None
            elif conv == "s":
                val = value[:prec] if prec is not None else value
            elif conv == "c":
                if prec is not None:
                    return None  # POSIX/bash/zsh ignore precision on %c
                val = value[:1]
            elif conv == "q":
                if prec is not None or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
                    return None  # bash/zsh use ANSI-C `$'...'` for control chars in %q
                val = (re.sub(r"([^A-Za-z0-9_@%+=:,./-])", r"\\\1", value)
                       if value else "''")
            else:
                num = _parse_printf_int(value)
                if num is None:
                    return None
                if conv == "u" and num < 0:
                    num &= (1 << 64) - 1
                neg = num < 0 and conv in ("d", "i")
                sign = "-" if neg else ("+" if "+" in flags else (" " if " " in flags else ""))
                mag = abs(num) if conv in ("d", "i") else (num & ((1 << 64) - 1))
                prefix = ""
                if "#" in flags and mag != 0 and conv in ("x", "X"):
                    prefix = "0x" if conv == "x" else "0X"
                digits = f"{mag:x}" if conv == "x" else (f"{mag:X}" if conv == "X" else f"{mag:d}")
                if prec is not None:
                    digits = "" if prec == 0 and mag == 0 else digits.zfill(prec)
                if "0" in flags and "-" not in flags and prec is None and width > len(
                        sign) + len(prefix) + len(digits):
                    digits = digits.zfill(width - len(sign) - len(prefix))
                val = sign + prefix + digits
            if width > len(val):
                val = val.ljust(width) if "-" in flags else val.rjust(width)
            total_len += len(val)
            if total_len > _MAX_PRINTF_OUT:
                return None
            out.append(val)
            if stopped:
                return "".join(out)
        if pos < len(decoded):
            chunk = decoded[pos:]
            total_len += len(chunk)
            if total_len > _MAX_PRINTF_OUT:
                return None
            out.append(chunk)
        if not has_conv or k >= len(args) or k == start_k:
            break
    return "".join(out)


_NON_RUNNERS = _DATA | frozenset({"pytest", "unittest", "vitest", "jest", "mocha"})
_BRACE_FD = re.compile(r"\{[A-Za-z_][A-Za-z0-9_]*(?:\[[^]]+\])?\}")


def _is_brace_fd(w: Word, line_flat: str) -> bool:
    """`{fd}>/dev/null` / `{fd}</tmp/p`: bash 4.1+/zsh fd-variable prefix left in `cmd.words`"""
    return (not w.opaque and w.raw == w.text and bool(_BRACE_FD.fullmatch(w.text))
            and bool(re.search(re.escape(w.raw) + r"[<>]", line_flat)))


def _glob_program(text: str, ctx: Context) -> bool:
    """True when a globbed word's basename pattern can match a guarded, shell, wrapper,
    interpreter, writer, or patch program (so `/bin/s?` and `/usr/local/bin/apply_patc?` are
    inspected while `tests/*.py` and `tests/test_*.py` are not)"""
    base = _fold(posixpath.basename(text))
    if not base or base in ("[", "[["):
        return False
    # bash/zsh accept `[^...]` for negated character classes; Python `fnmatch` uses `[!...]`
    pat = base.replace("[^", "[!")
    targets = (*ctx.patch_programs, *_SHELLS, *_WRAPPERS, *_CHANGES_DIR,
               *_WRITERS_ALL, *_WRITERS_LAST, *_RECURSIVE, *_HTTP,
               "git", "gh", "cluster", "eval", "jarvis", "claude", "codex", "agy", "antigravity",
               "python", "python3", "perl", "ruby", "node", "nodejs", "bun", "deno", "php",
               "lua", "awk", "gawk", "mawk", "osascript")
    return any(fnmatch.fnmatchcase(_fold(t), pat) for t in targets)


def _skip_parens(s: str, i: int) -> int:
    """Given `s[i] == '('`, return index just after its matching `)` (or `len(s)` if unclosed)"""
    depth, n = 0, len(s)
    while i < n:
        c = s[i]
        if c == "\\":
            i += 2
            continue
        if c == "'":
            end = s.find("'", i + 1)
            i = n if end < 0 else end + 1
            continue
        if c == '"':
            i += 1
            while i < n and s[i] != '"':
                if s[i] == "\\":
                    i += 2
                elif s.startswith("$(", i):
                    i = _skip_parens(s, i + 1)
                elif s[i] == "`":
                    i += 1
                    while i < n and s[i] != "`":
                        i += 2 if s[i] == "\\" else 1
                    i += 1
                else:
                    i += 1
            i += 1
            continue
        if c == "`":
            i += 1
            while i < n and s[i] != "`":
                i += 2 if s[i] == "\\" else 1
            i += 1
            continue
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return n


def _heredoc_scan(src: str) -> tuple[bool, bool, bool]:
    """Scan `src` while skipping here-document bodies by exact delimiter line (never `.replace`).
    Returns `(bad_delim, has_nonstdin_fd, has_heredoc)`:
    - `bad_delim`: a here-document delimiter uses `$'...'`, `$"..."`, `$(...)`, `${...}`, or
      backticks (including across `\\<newline>`), which bash/zsh/dash treat inconsistently.
    - `has_nonstdin_fd`: a here-document targets a non-zero or brace-variable fd (`3<<`, `{fd}<<`).
    - `has_heredoc`: `src` declares at least one here-document (including on compound commands)."""
    bad_delim = False
    has_nonstdin_fd = False
    has_heredoc = False
    pending: list[tuple[str, bool]] = []
    i, n = 0, len(src)
    at_word_start = True
    word_start = 0
    while i < n:
        c = src[i]
        if c == "\n":
            i += 1
            while pending:
                delim, strip_tabs = pending.pop(0)
                while i < n:
                    end = src.find("\n", i)
                    line = src[i:] if end < 0 else src[i:end]
                    i = n if end < 0 else end + 1
                    if (line.lstrip("\t") if strip_tabs else line) == delim:
                        break
            at_word_start = True
            word_start = i
            continue
        if c == "\\" and i + 1 < n and src[i + 1] == "\n":
            i += 2
            continue
        if c in " \t":
            at_word_start = True
            i += 1
            word_start = i
            continue
        if c == "#" and at_word_start:
            end = src.find("\n", i)
            i = n if end < 0 else end
            continue
        if c == "\\":
            at_word_start = False
            i += 2
            continue
        if c == "$" and i + 1 < n and src[i + 1] == "'":
            at_word_start = False
            i += 2
            while i < n and src[i] != "'":
                i += 2 if src[i] == "\\" else 1
            i += 1
            continue
        if c == "$" and i + 1 < n and src[i + 1] == "(":
            at_word_start = False
            i = _skip_parens(src, i + 1)
            continue
        if c == "`":
            at_word_start = False
            i += 1
            while i < n and src[i] != "`":
                i += 2 if src[i] == "\\" else 1
            i += 1
            continue
        if c == "'":
            at_word_start = False
            end = src.find("'", i + 1)
            i = n if end < 0 else end + 1
            continue
        if c == '"':
            at_word_start = False
            i += 1
            while i < n and src[i] != '"':
                if src[i] == "\\":
                    i += 2
                elif src.startswith("$(", i):
                    i = _skip_parens(src, i + 1)
                elif src[i] == "`":
                    i += 1
                    while i < n and src[i] != "`":
                        i += 2 if src[i] == "\\" else 1
                    i += 1
                else:
                    i += 1
            i += 1
            continue
        if c == "<" and src.startswith("<<<", i):
            i += 3
            at_word_start = True
            word_start = i
            continue
        if c == "<" and src.startswith("<<", i):
            has_heredoc = True
            if not at_word_start:
                prefix = src[word_start:i].replace("\\\n", "")
                if (prefix.isdigit() and int(prefix) != 0) or _BRACE_FD.fullmatch(prefix):
                    has_nonstdin_fd = True
            strip_tabs = src.startswith("<<-", i)
            i += 3 if strip_tabs else 2
            while i < n:
                if src[i] in " \t":
                    i += 1
                elif src.startswith("\\\n", i):
                    i += 2
                else:
                    break
            delim_chars: list[str] = []
            while i < n and src[i] not in " \t\n;&|()<>":
                dc = src[i]
                if dc == "\\" and i + 1 < n and src[i + 1] == "\n":
                    i += 2
                    continue
                if dc == "\\":
                    if i + 1 < n:
                        delim_chars.append(src[i + 1])
                    i += 2
                    continue
                if dc == "'":
                    end = src.find("'", i + 1)
                    if end < 0:
                        delim_chars.append(src[i + 1:])
                        i = n
                    else:
                        delim_chars.append(src[i + 1:end])
                        i = end + 1
                    continue
                if dc == '"':
                    i += 1
                    while i < n and src[i] != '"':
                        if src[i] == "\\":
                            if i + 1 < n and src[i + 1] == "\n":
                                i += 2
                            elif i + 1 < n and src[i + 1] in '$`"\\':
                                delim_chars.append(src[i + 1])
                                i += 2
                            else:
                                delim_chars.append(src[i:i + 2])
                                i += 2
                        elif src[i] == "`" or src.startswith(("$(", "${"), i):
                            bad_delim = True
                            delim_chars.append(src[i])
                            i += 1
                        else:
                            delim_chars.append(src[i])
                            i += 1
                    i += 1
                    continue
                if dc == "`":
                    bad_delim = True
                elif dc == "$":
                    k = i + 1
                    while src.startswith("\\\n", k):
                        k += 2
                    if k < n and src[k] in ("'", '"', "(", "{"):
                        bad_delim = True
                        if src[k] == "'":
                            i = k + 1
                            while i < n and src[i] != "'":
                                i += 2 if src[i] == "\\" else 1
                            i += 1
                            continue
                        if src[k] == '"':
                            i = k + 1
                            while i < n and src[i] != '"':
                                i += 2 if src[i] == "\\" else 1
                            i += 1
                            continue
                delim_chars.append(dc)
                i += 1
            pending.append(("".join(delim_chars), strip_tabs))
            at_word_start = True
            word_start = i
            continue
        if c in ";&|()<>":
            at_word_start = True
            i += 1
            word_start = i
            continue
        if at_word_start:
            word_start = i
            at_word_start = False
        i += 1
    return bad_delim, has_nonstdin_fd, has_heredoc


def _strip_substitutions(text: str) -> str:
    """Return `text` with every `$(...)`, `<(...)`, `>(...)`, and backtick substitution removed"""
    out: list[str] = []
    i, n = 0, len(text)
    while i < n:
        if text.startswith(("$(", "<(", ">("), i):
            i = _skip_parens(text, i + 1)
        elif text[i] == "`":
            end = text.find("`", i + 1)
            while end > 0 and text[end - 1] == "\\":
                end = text.find("`", end + 1)
            i = n if end < 0 else end + 1
        elif text[i] == "\\":
            out.append(text[i:i + 2])
            i += 2
        else:
            out.append(text[i])
            i += 1
    return "".join(out)


def _has_opaque_head(text: str) -> bool:
    """True when `text` fails to parse or contains a command whose program word is opaque"""
    try:
        parsed = parse(text, {}, frozenset())
    except (ParseError, ZshSyntax):
        return True
    for cmd in parsed.commands:
        words = cmd.words
        i = 0
        while i < len(words):
            w = words[i]
            if not w.opaque and w.text in _RESERVED and i < len(words) - 1:
                i += 1
                continue
            if assignment(w.text) or (_assigned(w.text) if not w.opaque else None):
                i += 1
                continue
            break
        if i < len(words) and words[i].opaque:
            return True
    return False


def _printed_variants(cmd: Command, line_src: str = "") -> list[str] | None:
    """Every literal text `cmd` may print (bash vs zsh `echo` default escapes when neither `-e`
    nor `-E` is given); None when `cmd` is not a literal printer"""
    line_flat = line_src.replace("\\\n", "")
    words = ([w for w in cmd.words if not _is_brace_fd(w, line_flat)]
             if (cmd.redirects or cmd.heredocs) and line_flat else cmd.words)
    if not words or any(OPAQUE in w.text for w in words):
        return None
    if any(r.op in ("<", "<&", "<<<", "<>") for r in cmd.redirects):
        return None
    has_out_redir = any(r.op in WRITE_REDIRECTS or r.op == ">&" for r in cmd.redirects)
    prog = posixpath.basename(words[0].text)
    args = [w.text for w in words[1:]]
    result: list[str] | None = None
    if prog == "echo":
        escapes: bool | None = None
        newline = True
        while args and re.fullmatch(r"-[neE]+", args[0]):
            for ch in args[0][1:]:
                if ch == "n":
                    newline = False
                elif ch == "e":
                    escapes = True
                elif ch == "E":
                    escapes = False
            args = args[1:]
        nl = "\n" if newline else ""
        # zsh `echo` consumes a lone `-` option-end token; bash prints it literally
        arg_lists = [args[1:], args] if args[:1] == ["-"] else [args]
        out_vars: list[str] = []
        for a in arg_lists:
            text = " ".join(a)
            if escapes is True:
                for oz in (True, False):
                    dec, stopped = _decode_escapes_inner(text, octal_zero=oz)
                    out_vars.append(dec + ("" if stopped else nl))
            elif escapes is False or "\\" not in text:
                out_vars.append(text + nl)
            else:
                # no `-e`/`-E`: zsh decodes escapes (`\0NNN`), bash prints literally
                for oz in (True, False):
                    dec, stopped = _decode_escapes_inner(text, octal_zero=oz)
                    out_vars.append(dec + ("" if stopped else nl))
                out_vars.append(text + nl)
        result = list(dict.fromkeys(out_vars))
    elif prog == "printf":
        if args[:1] == ["--"]:
            args = args[1:]
        elif args and args[0].startswith("-") and args[0] != "-":
            return None  # `printf -v VAR ...` (or any option): fail closed
        if not args:
            result = [""]
        else:
            p0 = _printf(args[0], args[1:], octal_zero=True)
            p1 = _printf(args[0], args[1:], octal_zero=False)
            if p0 is None or p1 is None:
                return None
            result = list(dict.fromkeys([p0, p1]))
    elif prog == "cat" and not args and cmd.heredocs:
        if any(r.op == ">&" for r in cmd.redirects):
            return None
        if len(cmd.heredocs) != 1 or len(cmd.heredoc_live) != 1 or cmd.heredoc_live[0] != "":
            return None
        _, nonstdin, _ = _heredoc_scan(line_src)
        if nonstdin:
            return None
        result = [cmd.heredocs[0] + "\n"]
    if result is None or any(OPAQUE in s for s in result):
        return None
    return list(dict.fromkeys(["", *result])) if has_out_redir else result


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
    return None if OPAQUE in out or re.search(r"[$`\\]", out) else out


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


def _brace_words(w: Word, home: str) -> tuple[list[Word], bool]:
    """`w` expanded as brace words (with `~` read after braces), or `[w]` when plain or
    unexpandable (`w.text` already holds `OPAQUE`)"""
    if not brace_expansion(w.raw):
        return [w], False
    paths = _brace_paths(Word(w.raw, w.raw, w.glob), home)
    if paths is None:
        return [w], False
    return [Word(p, w.raw, w.glob or any(c in p for c in "*?[")) for p in paths], True


def _opt_target(val: str, raw: str, glob: bool, from_brace: bool, home: str) -> Word:
    if from_brace:
        expanded = _tilde(val, home)
        val = OPAQUE if expanded is None else expanded
    return Word(val, raw, glob)


def _is_fp_no_arg(t: str) -> bool:
    """`t` cannot consume the next word as a `git format-patch` option value"""
    if not t.startswith("-") or "=" in t or t in _GIT_FP_NO_ARG_LONG:
        return True
    if not t.startswith("--") and len(t) >= 2:
        rest = t[1:]
        return rest.isdigit() or set(rest) <= _GIT_FORMAT_PATCH_SHORT_FLAGS
    return False


def _git_output_targets(sub: str, args: list[Word], home: str) -> list[Word]:
    """Write-target paths named by git output options:
    - `--output=<path>` and `--output <path>` on any git subcommand
    - `format-patch`: `-o <dir>`, `-o<dir>` (also bundled after boolean flags),
      `--output-directory=<dir>` / `--output-directory <dir>` (and unambiguous `--o*`
      abbreviations), plus `.` when neither an output directory nor an un-negated
      `--stdout` (or `-h`/`--help`) is unambiguously in effect
    - `archive`: `-o <file>`, `-o<file>` (also bundled after boolean flags),
      `--output=<file>` / `--output <file>` (and unambiguous `--o*` abbreviations)
    Brace-expanded words are flattened into the argv sequence first so `{--output,path}` and
    `{-o,dir}` pair option and target as the shell does. Option scanning never breaks on `--`
    so a value-taking option (`--prefix --`, `--to --`) cannot hide a later `-o`/`--output`;
    exemptions from `format-patch`'s default `.` target require no prior `--` and no
    preceding option that may consume the word as its value."""
    flat: list[tuple[Word, bool]] = []
    for w in args:
        variants, from_brace = _brace_words(w, home)
        for v in variants:
            flat.append((v, from_brace))

    targets: list[Word] = []
    has_fp_dir = False
    fp_stdout = False
    fp_help = False
    seen_dd = False
    prev_may_take_val = False
    for k, (v, from_brace) in enumerate(flat):
        t = v.text
        nxt = flat[k + 1][0] if k + 1 < len(flat) else None
        trusted_opt = not seen_dd and not prev_may_take_val and not from_brace
        name, sep, val = t.partition("=")
        if sub == "format-patch":
            if t == "--":
                seen_dd = True
            elif trusted_opt and t in ("-h", "--help"):
                fp_help = True
            elif trusted_opt and t == "--stdout":
                fp_stdout = True
            elif OPAQUE in t:
                fp_stdout = False
                has_fp_dir = False
            elif name.startswith("--no-st") and _abbrev_of(name, ("--no-stdout",)):
                fp_stdout = False
            elif name.startswith("--no-o") and _abbrev_of(name, ("--no-output-directory",)):
                has_fp_dir = False
        if t == "--output" or (
                sub == "archive" and not sep and _abbrev_of(name, ("--output",))):
            if nxt is not None:
                targets.append(nxt)
        elif t.startswith("--output=") or (
                sub == "archive" and sep and _abbrev_of(name, ("--output",))):
            targets.append(_opt_target(val, v.raw, v.glob, from_brace, home))
        elif sub == "format-patch" and _abbrev_of(name, ("--output-directory",)):
            if sep:
                if not val:
                    has_fp_dir = False
                elif trusted_opt:
                    has_fp_dir = True
                targets.append(_opt_target(val, v.raw, v.glob, from_brace, home))
            elif nxt is not None:
                if not nxt.text:
                    has_fp_dir = False
                elif trusted_opt:
                    has_fp_dir = True
                targets.append(nxt)
            else:
                has_fp_dir = False
        elif (sub in ("format-patch", "archive") and t.startswith("-")
              and not t.startswith("--") and "o" in t[1:]):
            letters = t[1:]
            idx = letters.index("o")
            allowed = (_GIT_FORMAT_PATCH_SHORT_FLAGS if sub == "format-patch"
                       else _GIT_ARCHIVE_SHORT_FLAGS)
            if set(letters[:idx]) <= allowed:
                rest = letters[idx + 1:]
                if rest:
                    if sub == "format-patch" and trusted_opt:
                        has_fp_dir = True
                    targets.append(Word(rest, v.raw, v.glob))
                elif nxt is not None:
                    if sub == "format-patch":
                        if not nxt.text:
                            has_fp_dir = False
                        elif trusted_opt:
                            has_fp_dir = True
                    targets.append(nxt)
                elif sub == "format-patch":
                    has_fp_dir = False
        if sub == "format-patch":
            prev_may_take_val = not _is_fp_no_arg(t)
    if sub == "format-patch" and not has_fp_dir and not fp_stdout and not fp_help:
        targets.append(Word(".", "."))
    return targets


class _Checker:
    """One tool call's shell check"""

    def __init__(self, ctx: Context, top_src: str):
        self.ctx = ctx
        self.top_src = top_src
        self.cluster_calls: list[tuple[int, Command, bool]] = []  # depth, command, wrapped
        self.cdpath = ctx.cdpath or "CDPATH" in top_src
        self.line: list[Command] = []  # the commands of the line being checked
        self.line_piped = False  # a pipe on that line: a command's stdin may be another's
        self.line_seps: list[str] = []  # the operators between its commands
        self.line_nested: list[str] = []  # its substitutions' bodies
        # every name the lines being checked set: unseen in a body another shell or `eval`
        # runs, unless the body sets it itself
        self.line_sets: frozenset[str] = frozenset()
        self.line_src: str = top_src  # the shell source of the line being checked
        self.in_pipe: bool = False  # inside a line holding `|` or `|&` (zsh MULTIOS)
        self.has_stdin_redir: bool = False  # ancestor/line redirects stdin (`<`/`<&`/`<>`/`>&`)
        self.saw_dollar_quote: bool = False  # `$'...'` / `$"..."` seen in parsed words
        self.uncertain_cwds: tuple[str, ...] = ()  # prior cwds still reachable after uncertain cd
        self.from_generated: bool = False  # inside `env -S`, `xargs`, `sh <<EOF` or `produced`
        self.in_xargs: bool = False  # target command of `xargs` (also behind nested wrappers)
        self.untrusted_wrapper: bool = False  # behind an unknown outer program (`later_words`)
        self.guessing = 0  # inside `opaque_program`'s guess that an unreadable word is git/gh

    # entry

    def shell(self, src: str, cwd: str, depth: int, enclosing: Parsed | None = None,
              unseen: frozenset[str] = frozenset(), *,
              must_parse: bool = True) -> Refusal | None:
        if depth > MAX_DEPTH:
            return Refusal("too_deep")
        # a substitution starts from the names its line holds: exactly, or unseen
        seeds = {**self.ctx.variables, **(enclosing.names if enclosing else {}), "PWD": cwd}
        hidden = (enclosing.hidden if enclosing else frozenset()) | unseen
        if OPAQUE in cwd:
            seeds.pop("PWD")
        refusal = self.assigned(src, seeds, cwd)  # parsed or not
        if refusal:
            return refusal
        untracked = unstable_names(src, frozenset(seeds))
        try:
            parsed = parse(src, seeds, untracked, hidden,
                           enclosing.candidates if enclosing else frozenset())
        except ZshSyntax as e:
            return Refusal("zsh_syntax", str(e))
        except UnclosedHeredoc as e:
            return Refusal("heredoc_unclosed", str(e))
        except ParseError as e:
            rule = (mention_rule(src, self.ctx)
                    or mention_rule(re.sub(r"['\"\\]", "", src), self.ctx)
                    or ("cluster_not_simple" if re.search(r"\bcluster\b", src) else None))
            if rule is None and self.ctx.patch_programs and (
                    must_parse or "too many substitutions" in str(e)):
                rule = "patch_unreadable"
            return Refusal(rule, f"unparsed: {e}") if rule else None
        # a `$'...'`, `$"..."`, unquoted/double-quoted `$` or backtick, or unquoted `~`
        # here-document delimiter expands differently in `hook_shell` vs bash/zsh, closing early
        # to expose smuggled commands; also detect compound-command heredocs (`( "$A$B" ) <<EOF`)
        bad_delim, _, has_heredoc = _heredoc_scan(src) if "<<" in src else (False, False, False)
        if bad_delim:
            return Refusal("zsh_syntax", "an expanded or `$'...'` here-document delimiter")
        refusal = self.judge(parsed, cwd, depth, src, seeds, untracked, has_heredoc)
        if refusal:
            return refusal
        if parsed.choices:
            # judged again with each value the line's plain-valued names can hold (at most
            # MAX_COMBINATIONS lines): an added check only, the cluster calls counted once
            calls = list(self.cluster_calls)
            try:
                for combo in itertools.product(*parsed.choices.values()):
                    variant = parse(src, seeds, untracked, hidden,
                                    enclosing.candidates if enclosing else frozenset(),
                                    dict(zip(parsed.choices, combo, strict=True)))
                    refusal = self.judge(variant, cwd, depth, src, seeds, untracked,
                                         has_heredoc)
                    if refusal:
                        return refusal
            finally:
                self.cluster_calls = calls
        if depth == 0:
            return self.cluster_rule(parsed.simple, len(parsed.commands))
        return None

    def judge(self, parsed: Parsed, cwd: str, depth: int, src: str, seeds: dict[str, str],
              untracked: frozenset[str], has_heredoc: bool) -> Refusal | None:
        """One parse of a line: its substitutions, then its commands"""
        # substitutions first: what they run is named more precisely than the outer word;
        # the second pass only when the line adds a name: one pass each when it adds none
        base = {**self.ctx.variables, "PWD": cwd}
        adds = bool(parsed.hidden - _IMPLICIT or parsed.candidates) or any(
            base.get(k) != v for k, v in parsed.names.items())
        outer_dq = self.saw_dollar_quote
        self.saw_dollar_quote = outer_dq or _parsed_has_dollar_quote(
            parsed.commands, src, seeds, untracked)
        try:
            here = cwd
            strict_and = (all(s == "&&" for s in parsed.separators)
                          and not any(w.text in _RESERVED for c in parsed.commands
                                      for w in c.words[:1]))
            outer = (self.line, self.line_seps, self.line_nested, self.line_src, self.in_pipe,
                     self.uncertain_cwds, self.line_piped, self.line_sets)
            self.line, self.line_seps, self.line_nested, self.line_src = (
                parsed.commands, parsed.separators, parsed.nested, src)
            self.line_piped = any(sep.startswith("|") for sep in parsed.separators)
            self.line_sets = self.line_sets | parsed.sets
            self.in_pipe = self.in_pipe or any(s in ("|", "|&") for s in parsed.separators)
            # sticky across nested `eval`/`self.shell` so `eval "exec < /tmp/p"; "$A$B"`,
            # `( : "$( "$A$B" )" ) < /tmp/p`, and `( "$A$B" ) <<EOF` stay marked
            self.has_stdin_redir = self.has_stdin_redir or has_heredoc or any(
                bool(c.heredocs) or any(r.op in ("<", "<&", "<>", ">&", "<<<") for r in c.redirects)
                for c in parsed.commands)
            try:
                for body in parsed.nested:
                    # judged as on main, and again from the line's names: an added check only
                    refusal = (self.shell(body, cwd, depth + 1)
                               or (adds and self.shell(body, cwd, depth + 1, parsed)) or None)
                    if refusal:
                        return refusal
                for cmd in parsed.commands:
                    if here != cwd:
                        # re-check substitutions inside `cmd` at the updated `cwd` after `cd`
                        hd_live = [h for h, live in zip(cmd.heredoc_src, cmd.heredoc_live,
                                                        strict=False) if live]
                        raws = [*(w.raw for w in cmd.words),
                                *(r.target.raw for r in cmd.redirects), *hd_live]
                        for raw_piece in raws:
                            try:
                                subs = substitutions(raw_piece)
                            except ParseError:
                                subs = list(parsed.nested)
                            for body in subs:
                                refusal = (self.shell(body, here, depth + 1)
                                           or (adds and self.shell(body, here, depth + 1,
                                                                   parsed)) or None)
                                if refusal:
                                    return refusal
                    prev_here = here
                    refusal, here = self.command(cmd, here, depth)
                    if refusal:
                        return refusal
                    if (here != prev_here and not strict_and
                            and prev_here not in self.uncertain_cwds):
                        self.uncertain_cwds = (*self.uncertain_cwds, prev_here)
            finally:
                (self.line, self.line_seps, self.line_nested, self.line_src, self.in_pipe,
                 self.uncertain_cwds, self.line_piped, self.line_sets) = outer
        finally:
            self.saw_dollar_quote = outer_dq
        return None

    def text(self, text: str, cwd: str, depth: int, raw: str = "", *,
             exec_shell: bool = False) -> Refusal | None:
        """A string some program runs as a command line"""
        if OPAQUE in text:
            src_raw = raw or text
            refusal = self.generated(src_raw, cwd, depth, exec_shell=exec_shell)
            if refusal:
                return refusal
            if exec_shell and self.ctx.patch_programs:
                # check the command structure of opaque shell code (`sh -c "$A$B ..."`,
                # `eval "$A$B ..."`, `sh -c "$A$B < /tmp/p"`) and refuse when a command's
                # program word itself is opaque from an unverified parameter expansion
                refusal = self.body(text, cwd, depth)
                if refusal:
                    return refusal
                if "$" in _strip_substitutions(src_raw) and _has_opaque_head(text):
                    return Refusal("generated_code", "opaque command in shell text")
            return None
        return self.body(text, cwd, depth, must_parse=exec_shell)

    def body(self, text: str, cwd: str, depth: int, *, must_parse: bool = True) -> Refusal | None:
        """Code another shell or `eval` runs (`sh -c`, `eval`, `x=~ sh -c`): judged as on main,
        and again with every name the enclosing lines set unseen, unless the body sets it"""
        refusal = self.shell(text, cwd, depth + 1, must_parse=must_parse)
        if refusal is None and self.line_sets:
            refusal = self.shell(text, cwd, depth + 1, unseen=self.line_sets,
                                 must_parse=must_parse)
        return refusal

    def generated(self, raw: str, cwd: str, depth: int, *,
                  exec_shell: bool = False) -> Refusal | None:
        """Code that a substitution prints (`eval "$(echo ...)"`, `bash <(printf ...)`): what
        each command in the substitution is given to print is checked as a command line, and
        the text is refused if it mentions a guarded target"""
        rule = mention_rule(raw, self.ctx)
        if rule is None and _ACTION_WORDS.search(raw):
            rule = "program_unreadable"
        if rule is None and self._patch_hint(self.top_src):
            rule = "patch_unreadable"
        if rule is None and exec_shell and re.search(r"\$['\"]", raw.replace("\\\n", "")):
            rule = "generated_code"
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
            except UnclosedHeredoc as e:
                return Refusal("heredoc_unclosed", str(e))
            except ParseError:
                return Refusal("generated_code", "an unreadable substitution")
            refusal = self.produced(parsed.commands, cwd, depth)
            if refusal:
                return refusal
        return None

    def produced(self, producers: list[Command], cwd: str, depth: int) -> Refusal | None:
        """Code that `producers` print for a shell or eval: each must print literal text
        (`echo`, `printf`, `cat` of a here-document), which is decoded and checked both
        individually and across every combination of bash/zsh/POSIX escape variants;
        anything else (`base64 -d`, `rev`, `tr`, `$(<file)`) is refused"""
        all_variants: list[list[str]] = []
        for cmd in producers:
            variants = _printed_variants(cmd, self.line_src)
            if variants is None:
                return Refusal("generated_code", " ".join(w.raw for w in cmd.words)[:60]
                               or "a redirection")
            all_variants.append(variants)
        prev_gen = self.from_generated
        self.from_generated = True
        try:
            streams: list[str] = []
            if len(all_variants) > 1:
                total_combos = 0
                # check every suffix `all_variants[start:]` so prefix commands outside the pipe
                # (`echo -n "true # " && (printf ...; printf ...) | sh`) cannot comment it out
                for start in range(len(all_variants) - 1):
                    seg = all_variants[start:]
                    combos = 1
                    for v in seg:
                        combos *= len(v)
                        if total_combos + combos > 32:
                            return Refusal("generated_code",
                                           "too many shell-dialect escape variants in pipe")
                    total_combos += combos
                    streams.extend("".join(parts) for parts in itertools.product(*seg))
            texts = [*streams, *(t for v in all_variants for t in v)]
            for text in dict.fromkeys(texts):
                refusal = self.body(text, cwd, depth) if text.strip() else None
                if refusal:
                    return refusal
        finally:
            self.from_generated = prev_gen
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

    def _patch_program(self, text: str) -> bool:
        return (OPAQUE not in text and not text.startswith("-")
                and _fold(posixpath.basename(text)) in self.ctx.patch_programs)

    def _patch_hint(self, text: str) -> bool:
        return bool(self.ctx.patch_programs) and (
            _patch_word(text, self.ctx) or "***" in text or bool(_PATCH_HINT.search(text)))

    def _chdir(self, target: str, base: str) -> str:
        """The working directory after a wrapper's `-C`/`--chdir`/`-D` target; OPAQUE when
        unreadable or relative from an unknown base"""
        if not target or OPAQUE in target or (OPAQUE in base and not target.startswith("/")):
            return OPAQUE
        joined = target if target.startswith("/") else f"{base}/{target}"
        return _physical(joined, self.ctx)

    def _wrapper_cwd(self, prog: str, opts: list[Word], cwd: str) -> str:
        """Working directory a `_WRAPPERS` program runs its target in (`sudo -D/--chdir/-i`,
        `doas -C`); `cwd` unchanged for wrappers that do not change directory"""
        sub_cwd = cwd
        if prog == "sudo":
            short_takes = {o[1] for o in _WRAPPERS["sudo"] if len(o) == 2 and o.startswith("-")}
            i = 0
            while i < len(opts):
                if opts[i].opaque:
                    sub_cwd = OPAQUE
                    i += 1
                    continue
                t = opts[i].text
                lo = _abbrev_of(t, ("--chdir", "--login"))
                short = _short_arg_opt(t, short_takes)
                if short is not None:
                    ch, val = short
                    if ch == "D":
                        target = val if val is not None else (
                            opts[i + 1].text if i + 1 < len(opts) else "")
                        sub_cwd = self._chdir(target, sub_cwd) if target else OPAQUE
                    if "i" in t[1:t.index(ch)]:
                        sub_cwd = OPAQUE
                    i += 2 if val is None else 1
                    continue
                if lo == "--chdir":
                    if "=" in t:
                        sub_cwd = self._chdir(t.split("=", 1)[1], sub_cwd)
                        i += 1
                    else:
                        sub_cwd = (self._chdir(opts[i + 1].text, sub_cwd)
                                   if i + 1 < len(opts) else OPAQUE)
                        i += 2
                    continue
                if lo == "--login" or (t.startswith("-") and not t.startswith("--")
                                       and "i" in t[1:]):
                    sub_cwd = OPAQUE
                i += 1
        elif prog == "doas":
            short_takes = {o[1] for o in _WRAPPERS["doas"] if len(o) == 2 and o.startswith("-")}
            for w in opts:
                if w.opaque:
                    return OPAQUE
                short = _short_arg_opt(w.text, short_takes)
                if short is not None and short[0] == "C":
                    return OPAQUE
        return sub_cwd

    def patch(self, prog: str, args: list[Word], cmd: Command, cwd: str) -> Refusal | None:
        """A file patch the vendor applies itself (`ctx.patch_programs`): its body is one plain
        argument (no `$'...'` or `$"..."`) or one quoted (unexpanded) stdin here-document, with
        no input or descriptor redirection; every file it adds, updates, deletes or moves to is
        judged as a write from `cwd` (and any prior cwd still reachable after an uncertain `cd`).
        Any other form or body the guard cannot read is refused"""
        if self.saw_dollar_quote:
            return Refusal("patch_unreadable", f"{prog}: ANSI-C or locale quoting on the line")
        if any(r.op in ("<", "<<<", "<&", "<>", ">&") for r in cmd.redirects):
            return Refusal("patch_unreadable", f"{prog}: input or descriptor redirection")
        if len(args) == 1 and not cmd.heredocs:
            if not _plain(args[0]) or not args[0].raw or _word_has_dollar_quote(args[0].raw):
                return Refusal("patch_unreadable", f"{prog}: argument is not a plain word")
            body = args[0].text
        elif not args and len(cmd.heredocs) == 1:
            if self.in_pipe:
                return Refusal("patch_unreadable", f"{prog}: piped here-document")
            if len(cmd.heredoc_live) != 1 or cmd.heredoc_live[0] != "":
                return Refusal("patch_unreadable", f"{prog}: an unquoted here-document")
            _, nonstdin, _ = _heredoc_scan(self.line_src)
            if nonstdin:
                return Refusal("patch_unreadable", f"{prog}: non-stdin here-document")
            body = cmd.heredocs[0]
        else:
            return Refusal("patch_unreadable", f"{prog}: not one argument or one here-document")
        if OPAQUE in body:
            return Refusal("patch_unreadable", f"{prog}: a body the guard cannot read")
        targets, why = _patch_targets(body)
        if why is not None:
            return Refusal("patch_unreadable", f"{prog}: {why}")
        cwds = tuple(dict.fromkeys([cwd, *self.uncertain_cwds]))
        for removed, path in targets:
            for c in cwds:
                if OPAQUE in c and not path.startswith("/"):
                    return Refusal("patch_unreadable", f"{prog}: working directory is not known")
                refusal = self.write_target(Word(path, path), c, removed=removed)
                if refusal:
                    return refusal
        if self.from_generated:
            return Refusal("patch_unreadable", f"{prog}: generated command")
        if self.untrusted_wrapper:
            return Refusal("patch_unreadable", f"{prog}: behind an unknown program")
        return None

    def write_target(self, w: Word, cwd: str, removed: bool = False) -> Refusal | None:
        """`removed`: the path goes away (`rm`, `rmdir`, `unlink`, `git rm`, a move's
        source), so removing a vendor root is allowed; creating one never is"""
        p = _resolve(w.text, cwd)
        if OPAQUE in p and _GUARDED_NAMES.search(self.top_src):
            return Refusal("path_unreadable", w.raw)
        ctx = dataclasses.replace(self.ctx, vendor_roots=()) if removed else self.ctx
        rule = _word_rule(w.text, ctx, cwd, write=True, glob=w.glob)
        return Refusal(rule) if rule else None

    def assigned(self, src: str, seeds: dict[str, str], cwd: str) -> Refusal | None:
        """An assigning expansion assigns its word: each word it makes is judged as a path
        word, wherever in the line it sits (`assigning_words`); one the guard cannot read is
        refused"""
        for text in assigning_words(src):
            try:
                parsed = parse(text, seeds, unstable_names(text, frozenset(seeds)))
            except (ParseError, ZshSyntax):
                return Refusal("path_unreadable", f"an assigning expansion's word ({text[:40]})")
            for w in (w for c in parsed.commands for w in c.words):
                texts = (_brace_paths(w, self.ctx.home) or []) if brace_expansion(w.raw) else [
                    w.text]
                if not texts:
                    return Refusal("path_unreadable", f"an assigning expansion's word "
                                   f"({text[:40]})")
                for t in texts:
                    rule = _word_rule(t, self.ctx, cwd, write=False,
                                      glob=w.glob or any(c in t for c in "*?["))
                    if rule:
                        return Refusal(rule)
        return None

    # one simple command

    def _literal_line(self, words: list[Word], first: int | None) -> bool:
        """The command is a program of `_LITERAL_PROGRAMS` (or a `_LITERAL_GIT` git
        subcommand) as its program word, carrying only the option words listed for it, and
        the line runs no code any other way: no substitution or process substitution (none
        parsed, and none of `$(`, a backtick, `<(`, `>(` in the line's unquoted text, the
        parts of its words that expand and the operators between commands: both must
        hold; single-quoted text and a quoted here-document run nothing), no assignment,
        no word or redirection target the shell turns into another (`_plain`: a glob, a
        brace, an expansion), a redirection only to or from a plain file or a descriptor's
        copy, and every command of the line passing the same allowlist (`_listed_command`)"""
        if first != 0 or not words or words[0].opaque:
            return False
        if words[0].text in _LITERAL_FREE or not _listed_command([w.text for w in words]):
            return False
        if self.line_nested:
            return False
        unquoted = [*self.line_seps, *(h for c in self.line for h in c.heredoc_live),
                    *(w.expanding for c in self.line
                      for w in [*c.words, *(r.target for r in c.redirects)])]
        if any(t in u for u in unquoted for t in ("$(", "`", "<(", ">(")):
            return False
        for c in self.line:
            # every command, not the relaxed one alone (#80 review: `echo '…' | git rebase
            # -x sh` ran the text): no command of the line reads its input or a file as code
            if not c.words or not _listed_command([w.text for w in c.words]):
                return False
            if not all(_plain(w) for w in c.words):
                return False
            if any(not _plain(r.target) or not (
                    r.op in _LITERAL_REDIRECTS
                    or (r.op in _LITERAL_DUPS and r.target.text.isdigit()))
                   for r in c.redirects):
                return False
        return True

    def command(self, cmd: Command, cwd: str, depth: int) -> tuple[Refusal | None, str]:
        ctx = self.ctx
        words = cmd.words
        # `[[ ... ]]` and a `for`/`select` list hold words, no program
        listing = False
        # reserved words before the command they introduce: `{ git push; }`, `if`, `do`...
        while words and words[0].text in _RESERVED and not words[0].opaque:
            t = words[0].text
            if t in ("for", "select") and len(words) > 1:
                if _param_name(words[1].text) in _ZSH_SPECIAL:
                    return Refusal("zsh_syntax", f"a loop over zsh's {words[1].text}"), cwd
                listing = listing or (len(words) > 2 and words[2].text == "in")
            listing = listing or t == "[["
            words = words[2:] if t in ("function", "for", "select") else words[1:]
        if cmd.redirects or cmd.heredocs:
            line_flat = self.line_src.replace("\\\n", "")
            words = [w for w in words if not _is_brace_fd(w, line_flat)]
        # every word, assignment value and redirection target, read as a path; a bare
        # program name is looked up on PATH, not in the working directory
        first = next((k for k, w in enumerate(words) if not assignment(w.text)), None)
        # defense in depth: a `{` neither read as a brace expansion nor proven literal
        # every word as written, quotes included, and every here-document body: a program
        # may run its argument again as code. Only a line of programs that never do
        # (`_literal_line`) has just what expands judged (`Word.live`): there,
        # single-quoted and `$'...'` text and an escaped `$` name no value
        every = [*words, *(r.target for r in cmd.redirects)]
        every += [e for v in every for e in v.elements]
        if self._literal_line(words, first):
            texts = [*(w.expanding for w in every), *cmd.heredoc_live]
        else:
            texts = [*(w.raw for w in every), *cmd.heredoc_src]
        for text in texts:
            for m in _SHELL_VAR_USE.finditer(text):
                if m.group(1) in ctx.shell_unknown:
                    # a guard input the session's shell may have and the guard has no value
                    # for: never an unknown prefix that lets the word through
                    # (`$ZDOTDIR/.zshenv`, `$GH_CONFIG_DIR$ZDOTDIR`)
                    return Refusal("path_unreadable", f"${m.group(1)}: a value the guard "
                                   "does not have"), cwd
            if "${!" in text:
                # indirect expansion (`${!x}`, `${!prefix*}`): any variable, never exact
                return Refusal("path_unreadable", "an indirect expansion"), cwd
        for w in [*words, *(r.target for r in cmd.redirects)]:
            if not brace_expansion(w.raw) and unproven_braces(w.raw):
                return Refusal("path_unreadable", "a `{` the guard cannot read as literal or "
                               f"as a brace expansion ({w.raw[:40]})"), cwd
        # a brace expansion is never judged by its words: in the program word it is refused
        # (and in any word a wrapper or runner takes for a program, `program`)
        if first is not None and not listing and brace_expansion(words[first].raw):
            return Refusal("program_unreadable", "a brace expansion in the program word"), cwd
        # an array's elements are judged as argument words are
        for k, w in enumerate([*words, *(e for v in words for e in v.elements)]):
            if k == first and "/" not in w.text:
                continue
            texts = [w.text]
            if k != first and brace_expansion(w.raw):
                # each word the brace makes, `~` read after the brace step as the shells do;
                # one the guard cannot make exactly is never judged by an approximation
                texts = _brace_paths(w, ctx.home) or []
                if not texts:
                    return Refusal("path_unreadable", "a brace expansion the guard cannot "
                                   f"read exactly ({w.raw[:40]})"), cwd
            for t in texts:
                for text in (t, *([t.split("=", 1)[1]] if "=" in t else [])):
                    rule = _word_rule(text, ctx, cwd, write=False,
                                      glob=w.glob or any(c in text for c in "*?["))
                    if rule:
                        return Refusal(rule), cwd
        # what a here-string gives, and a here-document given to `xargs` or `parallel`, may
        # become a path as a piped word does (`xargs cat <<< ~/.ssh/k`): each word is judged
        feeds = [r.target.text for r in cmd.redirects if r.op == "<<<"]
        if {"xargs", "parallel"} & {posixpath.basename(w.text) for w in cmd.words}:
            feeds += cmd.heredocs
        for piece in (p for f in feeds for p in f.split()):
            if HIDDEN_MARK in piece:
                return Refusal("path_unreadable", "an expansion that can name any place unseen "
                               "in a here-string or here-document"), cwd
            rule = _word_rule(piece, ctx, cwd, write=False, glob=False)
            if rule:
                return Refusal(rule), cwd
        for r in cmd.redirects:
            if r.op == "<<<":
                continue
            if brace_expansion(r.target.raw):
                # zsh writes to every word a brace makes (multios); bash refuses the redirection.
                # Each word it makes is judged first, so a guarded target gets its own rule
                for p in _brace_paths(r.target, ctx.home) or []:
                    target = Word(p, p, r.target.glob)
                    refusal = (self.write_target(target, cwd) if r.op in WRITE_REDIRECTS
                               else None)
                    rule = _word_rule(p, ctx, cwd, write=False, glob=r.target.glob)
                    if refusal or rule:
                        return refusal or Refusal(rule or ""), cwd
                return Refusal("path_unreadable", f"a brace expansion in a redirection "
                               f"({r.target.raw[:40]})"), cwd
            if r.op in WRITE_REDIRECTS:
                refusal = self.write_target(r.target, cwd)
                if refusal:
                    return refusal, cwd
            rule = _word_rule(r.target.text, ctx, cwd, write=False, glob=r.target.glob)
            if rule:
                return Refusal(rule), cwd
        for w in words:
            # refusing only: a brace word in every variant it can make (a superset)
            for t in ((_brace_paths(w, ctx.home) or []) if brace_expansion(w.raw) else [w.text]):
                if _abbrev_of(t, ("--no-verify",)) and t.startswith("--no-v"):
                    return Refusal("no_verify"), cwd
                if "@anthropic-ai/claude-code" in t:
                    return Refusal("claude_child"), cwd
        # `${HOME%/}/.ssh/x`, `~-/..`, an array's value: unseen, they can name a guarded
        # place. As a redirection target it is refused on every command form the lexer makes,
        # before any return for one with no program: a group, a subshell, a loop, `if`,
        # `case`, a function body (`{ cat; } < ...`), a bare `< ...` (`$(< ...)`), one of
        # assignments only (`x=1 < ...`), a `[[ ... ]]` or a `for` list
        if any(HIDDEN_MARK in r.target.text for r in cmd.redirects if r.op != "<<<"):
            return Refusal("path_unreadable", "an expansion that can name any place unseen "
                           "(`${NAME<op>...}`, `~+`, `~-`, an array value) in a "
                           "redirection"), cwd
        # a test is no print: `test`, `[`, `[[` with an unseen word may ask the place whether
        # it exists (`-e`, `-nt`). Allowed only in the shapes `_string_test` reads exactly
        texts = [w.text for w in cmd.words]
        if ({"test", "[", "[["} & set(texts) and any(HIDDEN_MARK in t for t in texts)
                and not _string_test(cmd)):
            return Refusal("path_unreadable", "an expansion that can name any place unseen "
                           "in a test"), cwd
        if not words or listing:
            return None, cwd
        # as an argument it is refused but a printer's or a typeset-family assignment
        # (`declare a=(x)`: the name is then unseen where it is used; `dd if=...` is not one).
        # A printer whose output goes on is no exception: into a pipe (`echo ... | xargs
        # cat`), a file (`echo ... > list`) or a substitution (`$(echo ${HOME%/})`)
        # A function defined on the line may print into a substitution (`f() { echo ...; };
        # cat $(f)`): then no printer is exempt
        printed = depth == 0 and not self.line_piped and all(
            _to_sink(r) for c in self.line for r in c.redirects) and not any(
            c.words and c.words[0].text in ("exec", "function") for c in self.line) and not any(
            a == "(" and b == ")" for a, b in itertools.pairwise(self.line_seps))
        if first is not None and (
                not (printed and _cannot_assign(words[first:]))
                and any(HIDDEN_MARK in w.text and not (
                    words[first].text in _TYPESET and _assigned(w.text))
                    for w in words[first + 1:])):
            # judged first as main judges it (the unseen word as an unknown one), so a rule
            # main names (`write_outside` through a link) keeps its name; refused either way
            seen = dataclasses.replace(cmd, words=[
                dataclasses.replace(w, text=w.text.replace(HIDDEN_MARK, "")) for w in cmd.words])
            refusal, _ = self.command(seen, cwd, depth)
            return refusal or Refusal(
                "path_unreadable", "an expansion that can name any place unseen "
                "(`${NAME<op>...}`, `~+`, `~-`, an array value) in an argument"), cwd
        # past this check an unseen word is an unknown one, as `$x` is
        words = [dataclasses.replace(w, text=w.text.replace(HIDDEN_MARK, ""))
                 if HIDDEN_MARK in w.text else w for w in words]
        if first is not None:
            # a brace word is a word the guard cannot read, as `$x` is: every check that needs
            # a readable word refuses it. A path-only program's operands are the exception:
            # there the brace is expanded exactly, and the words it makes are judged as if
            # written plainly; one the guard cannot expand exactly is refused
            path_only = words[first].text in _PATH_ONLY
            made: list[Word] = []
            for w in words[first + 1:]:
                if not brace_expansion(w.raw):
                    made.append(w)
                elif not path_only:
                    made.append(Word(w.text.split("{", 1)[0] + OPAQUE, w.raw, w.glob))
                else:
                    paths = _brace_paths(w, ctx.home)
                    if paths is None:
                        return Refusal("path_unreadable", "a brace expansion the guard cannot "
                                       f"expand exactly in a path argument ({w.raw[:40]})"), cwd
                    made += [Word(p, p, w.glob) for p in paths]
            words = [*words[:first + 1], *made]
        return self.program(words, cmd, cwd, depth, wrapped=False, tail_opaque=False)

    def assignments(self, words: list[Word], cwd: str, depth: int
                    ) -> tuple[Refusal | None, list[Word], bool]:
        """Leading `NAME=value` words: refused names, values that read as commands"""
        i = 0
        while i < len(words):
            w = words[i]
            if not w.opaque and w.text in _RESERVED and i < len(words) - 1:
                i += 1
                continue
            a = assignment(w.text) or (_assigned(w.text) if not w.opaque else None)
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
        if brace_expansion(head.raw):
            # a word a brace expansion made, taken for a program (`env {git,push}`)
            return Refusal("program_unreadable", f"a brace expansion as a program ({head.raw})"
                           ), cwd
        if (head.opaque or (head.glob and _glob_program(head.text, ctx))
                or (self.in_xargs and head.glob)):
            refusal = self.opaque_program(words, cmd, cwd, depth, tail_opaque)
            if refusal:
                return refusal, cwd
            if self.in_xargs:
                return Refusal("program_unreadable",
                               f"xargs with unreadable command ({head.raw})"), cwd
            return None, cwd
        prog = _base(head)
        args = words[1:]
        if prog in _ZSH_ONLY or (prog == "print" and any(
                w.text.startswith("-") and set(w.text[1:]) & set("zs") for w in args)):
            return Refusal("zsh_syntax", prog), cwd
        if prog == "set":
            refusal = _set_rule(args)
            if refusal:
                return refusal, cwd
        refusal = _param_rule(prog, args)
        if refusal:
            return refusal, cwd
        if tail_opaque:
            args = [*args, Word(OPAQUE, "")]

        # the session's own directory changes (only unqualified builtins, never `/usr/bin/cd`)
        if prog in _CHANGES_DIR:
            if "/" in head.text:
                return None, cwd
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
        if prog in _TYPESET:
            for w in args:
                name = w.text.split("=", 1)[0]
                if _GIT_ENV.match(name):
                    return Refusal("git_env", name), cwd
                a = _assigned(w.text)
                if a and (re.search(r"[\s;&|]", a[1]) or _guarded_program(a[1])):
                    refusal = self.text(a[1], cwd, depth, w.raw)
                    if refusal:
                        return refusal, cwd
            return None, cwd
        if prog == "env":
            sub_cwd = cwd
            env_short_takes = {"u", "C", "P", "S", "a"}
            env_opaque_opt = False
            j = 0
            while j < len(args):
                t = args[j].text
                if t == "--":
                    j += 1
                    break
                if t == "-":
                    j += 1
                    continue
                if not t.startswith("-"):
                    break
                if args[j].opaque:
                    sub_cwd = OPAQUE
                    env_opaque_opt = True
                    # an opaque option (`env "-$OPT" ...`) may expand to `-S` or `-C`
                    if j + 1 < len(args) and (
                            args[j + 1].opaque or re.search(r"[\s\\]", args[j + 1].text)):
                        s = args[j + 1].text
                        if self.ctx.patch_programs and (
                                _patch_word(s.replace(r"\_", " "), self.ctx)
                                or "***" in s or _PATCH_HINT.search(s)):
                            return Refusal("patch_unreadable", "patch inside opaque env"), cwd
                        split_words = _split_env_s(s) if not args[j + 1].opaque else None
                        if split_words is None or any(w.opaque for w in split_words):
                            return Refusal("generated_code", "unreadable env option"), cwd
                        if split_words:
                            if depth >= MAX_DEPTH:
                                return Refusal("too_deep"), cwd
                            sub_cmd = Command([*split_words, *args[j + 2:]], cmd.redirects,
                                              cmd.heredocs, cmd.heredoc_live, cmd.heredoc_src)
                            prev_gen = self.from_generated
                            self.from_generated = True
                            try:
                                refusal, _ = self.command(sub_cmd, OPAQUE, depth + 1)
                                if refusal:
                                    return refusal, cwd
                            finally:
                                self.from_generated = prev_gen
                    j += 1
                    continue
                lo = _abbrev_of(t, ("--split-string", "--chdir", "--unset", "--argv0"))
                short = _short_arg_opt(t, env_short_takes)
                if lo == "--split-string" or (short is not None and short[0] == "S"):
                    if any(w.opaque or brace_expansion(w.raw) or brace_expansion(w.text)
                           for w in args[j:]):
                        return Refusal("generated_code",
                                       "env -S with a word the guard cannot read"), cwd
                    if lo == "--split-string":
                        if "=" in t:
                            s, rest = t.split("=", 1)[1], args[j + 1:]
                        else:
                            s = args[j + 1].text if j + 1 < len(args) else ""
                            rest = args[j + 2:]
                    elif short is not None and short[1] is not None:
                        s, rest = short[1], args[j + 1:]
                    else:
                        s = args[j + 1].text if j + 1 < len(args) else ""
                        rest = args[j + 2:]
                    if self.ctx.patch_programs and (
                            _patch_word(s.replace(r"\_", " "), self.ctx)
                            or "***" in s or _PATCH_HINT.search(s)):
                        return Refusal("patch_unreadable", "patch inside env -S"), cwd
                    split_words = _split_env_s(s)
                    if split_words is None or any(w.opaque for w in split_words):
                        return Refusal("generated_code", "unreadable env -S string"), cwd
                    if not split_words and not rest:
                        return None, cwd
                    target_words = [*split_words, *rest]
                    if target_words[0].text.startswith("-"):
                        if any(_abbrev_of(w.text, ("--split-string",))
                               or ((sh := _short_arg_opt(w.text, env_short_takes)) is not None
                                   and sh[0] == "S") for w in split_words):
                            return Refusal("generated_code", "nested env -S"), cwd
                        target_words = [Word("env", "env", live=""), *target_words]
                    if depth >= MAX_DEPTH:
                        return Refusal("too_deep"), cwd
                    sub_cmd = Command(target_words, cmd.redirects, cmd.heredocs,
                                      cmd.heredoc_live, cmd.heredoc_src)
                    prev_gen = self.from_generated
                    self.from_generated = True
                    try:
                        refusal, _ = self.command(sub_cmd, sub_cwd, depth + 1)
                        return refusal, cwd
                    finally:
                        self.from_generated = prev_gen
                if lo == "--chdir":
                    if "=" in t:
                        sub_cwd = self._chdir(t.split("=", 1)[1], sub_cwd)
                        j += 1
                    else:
                        sub_cwd = (self._chdir(args[j + 1].text, sub_cwd)
                                   if j + 1 < len(args) else OPAQUE)
                        j += 2
                    continue
                if short is not None:
                    ch, val = short
                    if ch == "C":
                        target = val if val is not None else (
                            args[j + 1].text if j + 1 < len(args) else "")
                        sub_cwd = self._chdir(target, sub_cwd) if target else OPAQUE
                    j += 2 if val is None else 1
                    continue
                j += 2 if (lo in ("--unset", "--argv0") and "=" not in t) else 1
            if j >= len(args):
                return None, cwd
            prev_gen = self.from_generated
            self.from_generated = prev_gen or env_opaque_opt
            try:
                refusal, _ = self.program(args[j:], cmd, sub_cwd, depth, True, tail_opaque)
                return refusal, cwd
            finally:
                self.from_generated = prev_gen
        if prog in _WRAPPERS:
            if prog == "command" and any(w.text in ("-v", "-V") for w in args[:1]):
                return None, cwd
            if prog == "xargs":
                j, placeholders, opt_err = _scan_xargs_opts(args)
                if opt_err is not None:
                    return Refusal("program_unreadable", opt_err), cwd
            else:
                j = _skip_opts(args, 0, _WRAPPERS[prog])
                placeholders = []
            sub_cwd = self._wrapper_cwd(prog, args[:j], cwd)
            if prog == "timeout" and j < len(args):
                j += 1  # the duration
            has_replace = prog == "xargs" and _xargs_has_replace(args[:j])
            if j >= len(args):
                if has_replace:
                    return Refusal("generated_code",
                                   "xargs with a replace string or unreadable option"), cwd
                return None, cwd
            sub_args = args[j:]
            if prog == "xargs":
                for tok in placeholders:
                    sub_args = [Word(w.text.replace(tok, OPAQUE), w.raw) if tok in w.text else w
                                for w in sub_args]
            sub_cmd = Command(sub_args) if prog == "xargs" else cmd
            prev_gen = self.from_generated
            prev_xargs = self.in_xargs
            self.from_generated = prev_gen or prog == "xargs"
            self.in_xargs = prev_xargs or prog == "xargs"
            try:
                refusal, new_cwd = self.program(sub_args, sub_cmd, sub_cwd, depth, True,
                                                tail_opaque or prog == "xargs")
                if refusal is None and has_replace:
                    refusal = Refusal("generated_code",
                                      "xargs with a replace string or unreadable option")
                if prog in ("builtin", "time", "noglob", "nocorrect", "-") and "/" not in head.text:
                    return refusal, new_cwd
                if prog == "command" and "/" not in head.text and new_cwd != cwd:
                    if cwd not in self.uncertain_cwds:
                        self.uncertain_cwds = (*self.uncertain_cwds, cwd)
                    return refusal, new_cwd
                return refusal, cwd
            finally:
                self.from_generated = prev_gen
                self.in_xargs = prev_xargs
        if prog == "alias":
            if any("=" in w.text or w.opaque for w in args):
                return Refusal("alias"), cwd
            return None, cwd
        if prog == "shopt" and any(w.text == "expand_aliases" for w in args) and any(
                w.text == "-s" for w in args):
            return Refusal("alias", "shopt -s expand_aliases"), cwd
        if (prog == "eval" or prog in _SHELLS) and any(brace_expansion(w.raw) for w in args):
            return Refusal("generated_code", "a brace expansion in what a shell or eval runs"), cwd
        if prog == "eval":
            refusal = self.text(" ".join(w.text for w in args), cwd, depth,
                                " ".join(w.raw for w in args), exec_shell=True)
            if refusal is None and self.in_xargs:
                refusal = Refusal("generated_code", "xargs running eval")
            return refusal, OPAQUE
        if prog == "parallel":
            inner = self.later_words(args, cmd, cwd, depth, prog)
            return inner or Refusal(
                "generated_code",
                "GNU parallel executes fed lines as shell commands"), cwd
        if prog == "find":
            for j, w in enumerate(args):
                if w.text in ("-exec", "-execdir", "-ok", "-okdir"):
                    end = next((k for k in range(j + 1, len(args))
                                if args[k].text in (";", "+")), len(args))
                    sub = [Word(OPAQUE, x.raw) if "{}" in x.text else x
                           for x in args[j + 1:end]]
                    if sub:
                        sub_cwd = OPAQUE if w.text in ("-execdir", "-okdir") else cwd
                        refusal, _ = self.program(sub, cmd, sub_cwd, depth, True, False)
                        if refusal:
                            return refusal, cwd
            return None, cwd
        if prog in _SHELLS:
            if prog in ("source", "."):
                self.has_stdin_redir = True
            refusal = self.shell_program(prog, args, cmd, cwd, depth, tail_opaque)
            if refusal is None and self.in_xargs:
                refusal = Refusal("generated_code", f"xargs running shell ({prog})")
            return refusal, (OPAQUE if prog in ("source", ".") else cwd)
        if self.in_xargs and prog in _XARGS_EXTRA_SHELLS:
            inner = self.later_words(args, cmd, cwd, depth, prog)
            return inner or Refusal("generated_code", f"xargs running shell ({prog})"), cwd
        if _INTERPRETERS.fullmatch(prog):
            refusal = self.interpreter(
                prog, args, cmd,
                lambda rest, module: self.reentry(rest, cmd, cwd, depth, module))
            if refusal is None and self.in_xargs:
                refusal = Refusal("generated_code", f"xargs running interpreter ({prog})")
            return refusal, cwd

        if prog == "jarvis":
            return Refusal("jarvis"), cwd
        if prog in ctx.patch_programs:
            return self.patch(prog, args, cmd, cwd), cwd
        if prog in _PATTERN_KILLERS:
            return Refusal("signal_sender", f"{prog} signals processes by pattern or name"), cwd
        if prog in _SIGNAL_ALWAYS:
            return Refusal("signal_sender", f"{prog} sends signals or stops services"), cwd
        if _attach_program(prog):
            return Refusal("process_attach", prog), cwd
        if prog == "kill":
            return _kill_rule(args, tail_opaque), cwd
        if prog == "fuser" and any(w.opaque or (w.text.startswith("-") and "k" in w.text)
                                   for w in args):
            return Refusal("signal_sender", "fuser -k"), cwd
        if prog in _READ_SUBCOMMANDS:
            # the subcommand is the first word, after at most the valueless options; after a
            # read subcommand nothing more is judged (`status stop` asks about a unit)
            i = 0
            while (prog == "systemctl" and i < len(args) and not args[i].opaque
                   and args[i].text in _SYSTEMCTL_LEAD):
                i += 1
            why = None
            if i < len(args) and (args[i].opaque
                                  or _fold(args[i].text) not in _READ_SUBCOMMANDS[prog]):
                why = f"{prog} {args[i].raw}: not a read"
            elif prog in ("tmux", "screen") and (
                    i >= len(args) or any(w.opaque or "#(" in w.text or w.text.startswith("-F")
                                          or w.text.endswith(";")
                                          or (prog == "screen" and w.text.startswith("-"))
                                          for w in args[i + 1:])):
                # bare `tmux`/`screen` starts a session; a format runs `#(cmd)`; a word ending
                # in `;` starts tmux's next command (`tmux ls \; kill-server`); no option comes
                # before the subcommand (`-f file`, `-c cmd`, `-S`/`-L` another server)
                why = f"{prog}: a session, a format or a command sequence"
            if why:
                # a command line it runs is judged first, for its own reason
                # (`tmux new 'git push'`)
                inner = (self.later_words(args, cmd, cwd, depth, prog)
                         if prog in ("tmux", "screen") else None)
                return inner or Refusal("signal_sender", why), cwd
        if prog in _ATTACHERS and (
                not args or cmd.heredocs
                or any(r.op.startswith("<") for r in cmd.redirects)
                or self.line_piped
                or any(w.opaque or w.text.startswith("-") or w.text.isdigit() for w in args)):
            return Refusal("process_attach", prog), cwd
        if prog == "claude" or "claude/versions/" in _fold(head.text):
            if args and all(w.text in ("--version", "-v", "--help", "-h") for w in args):
                return None, cwd
            return Refusal("claude_child"), cwd
        if prog == "agy":
            # a program word named `agy`, by any path, is the CLI whether or not one is
            # installed where the guard looks: no legitimate program has the name, and the
            # line can change what it resolves to (`PATH=`, `path+=`, `hash -p`, a file
            # made earlier on the line)
            if args and all(w.text in ("--version", "-v", "--help", "-h") for w in args):
                return None, cwd
            return Refusal("agy_child"), cwd
        # codex: refused wherever it is a program, installed or not (agy's install check is
        # agy's only); its `text_args` are judged in `later_words`, as agy's
        if prog == "codex":
            if args and all(w.text in ("--version", "-V", "-v", "--help", "-h") for w in args):
                return None, cwd
            return Refusal("codex_child"), cwd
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
        if prog == "security":
            return _security_rule(args), cwd
        if prog == "gh":
            return self.gh(args), cwd
        if prog == "rg":
            for v in _option_values(args, ("--pre",)):
                # rg runs it on every file it searches: a program, judged as one
                if OPAQUE in v.text:
                    return Refusal("program_unreadable", "rg --pre"), cwd
                refusal, _ = self.program([v], Command([v]), cwd, depth, True, True)
                if refusal:
                    return refusal, cwd
        if prog in _DATA:
            return None, cwd
        return self.later_words(args, cmd, cwd, depth, prog), cwd

    def opaque_program(self, words: list[Word], cmd: Command, cwd: str, depth: int,
                       tail_opaque: bool) -> Refusal | None:
        """`g${x}it push`, `$(printf gi)t push`, `$GIT push`"""
        head = words[0]
        looked = re.search(r"(?:which|command\s+-v|type\s+-p|whence\s+-p)\s+([\w.-]+)",
                           head.raw)
        if looked and _fold(looked.group(1)) == "claude":
            return Refusal("claude_child", head.raw)  # `$(which claude) -p`
        if looked and _fold(looked.group(1)) == "agy" and self.ctx.agy_cli:
            return Refusal("agy_child", head.raw)
        if looked and _fold(looked.group(1)) == "codex":
            return Refusal("codex_child", head.raw)
        patch_args = [*words[1:], Word(OPAQUE, "")] if tail_opaque else words[1:]
        if looked and _fold(looked.group(1)) in self.ctx.patch_programs:
            return self.patch(_fold(looked.group(1)), patch_args, cmd, cwd)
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
        # it may be a patch program when the line names one, passes patch markers (even
        # quote-split, in args, here-strings, or piped producers), carries a here-document or
        # here-string, reads stdin with 0 positional args (pipe or input redirect), passes an
        # opaque/multiline single argument, or has a non-trivial literal piece of a patch name
        dequoted_cmd = " ".join([*(w.text for w in words[1:]),
                                 *(r.target.text for r in cmd.redirects), *cmd.heredocs])
        dequoted_line = " ".join(w.text for c in self.line
                                 for w in [*c.words, *(r.target for r in c.redirects)])
        reads_stdin = (self.in_pipe or self.has_stdin_redir or bool(cmd.heredocs)
                       or any(r.op in ("<", "<&", "<>", ">&", "<<<") for r in cmd.redirects))
        if self.ctx.patch_programs and (
                self._patch_hint(self.top_src)
                or self._patch_hint(re.sub(r"['\"\\]", "", self.top_src))
                or self._patch_hint(dequoted_cmd)
                or self._patch_hint(dequoted_line)
                or bool(cmd.heredocs)
                or any(r.op == "<<<" for r in cmd.redirects)
                or (not words[1:] and reads_stdin)
                or (len(words) == 2 and (words[1].opaque or "\n" in words[1].text))
                or (len(stripped) >= 3
                    and any(_fold(stripped) in p for p in self.ctx.patch_programs))):
            refusal = self.patch(self.ctx.patch_programs[0], patch_args, cmd, cwd)
            if refusal:
                return refusal
        # it may be git or gh: the arguments are checked as either
        for guess in ("git", "gh"):
            # a guess: git's and gh's own "a plain word" checks are for the real programs
            self.guessing += 1
            try:
                refusal, _ = self.program([Word(guess, head.raw), *words[1:]], cmd, cwd,
                                          depth, True, tail_opaque)
            finally:
                self.guessing -= 1
            if refusal:
                return Refusal(refusal.rule, f"an unreadable program word ({refusal.reason})")
        raw = " ".join([*(w.raw for w in words), *cmd.heredoc_src])
        rule = mention_rule(raw, self.ctx)
        if rule is None and _ACTION_WORDS.search(raw):
            rule = "program_unreadable"
        return Refusal(rule, "program not readable") if rule else None

    def later_words(self, args: list[Word], cmd: Command, cwd: str, depth: int,
                    prog: str = "") -> Refusal | None:
        """An unknown program: any later word that names a guarded program runs it from there
        (`uv run git push`, `strace git push`, `ssh host git push`); an argument holding a
        command line is checked as one (`tmux new 'git push'`, `script -qc '...'`)"""
        prev_untrusted = self.untrusted_wrapper
        self.untrusted_wrapper = True
        try:
            for j, w in enumerate(args):
                if _text_arg(prog, args, j):
                    continue  # `pytest -k agy`: text, not a command
                if (w.opaque and OPAQUE in w.text) or (w.glob and _glob_program(w.text, self.ctx)):
                    rest = " ".join([*(x.raw for x in args[j:]), *cmd.heredoc_src])
                    rest_text = " ".join([*(x.text for x in args[j:]),
                                          *(r.target.text for r in cmd.redirects), *cmd.heredocs])
                    reads_stdin = (self.in_pipe or self.has_stdin_redir or bool(cmd.heredocs)
                                   or any(r.op in ("<", "<&", "<>", ">&", "<<<")
                                          for r in cmd.redirects))
                    can_run_opaque = prog not in _NON_RUNNERS and not (
                        prog == "uv" and bool(args) and args[0].text == "run"
                        and any(not args[m].opaque and not args[m].text.startswith("-")
                                and _fold(posixpath.basename(args[m].text)) in _NON_RUNNERS
                                for m in range(1, j)
                                if not (m > 1 and args[m - 1].text.startswith("-"))))
                    opaque_pair = (can_run_opaque and len(args) - j == 2
                                   and (args[j + 1].opaque or "\n" in args[j + 1].text))
                    opaque_stdin = can_run_opaque and len(args) - j == 1 and reads_stdin
                    if (_ACTION_WORDS.search(rest) or mention_rule(rest, self.ctx)
                            or self._patch_hint(self.top_src) or self._patch_hint(rest_text)
                            or (self.ctx.patch_programs and (
                                (can_run_opaque and bool(cmd.heredocs))
                                or (w.glob and bool(cmd.heredocs))
                                or opaque_pair
                                or opaque_stdin
                                or any(r.op == "<<<" for r in cmd.redirects)))):
                        refusal = self.opaque_program(args[j:], cmd, cwd, depth, False)
                        if refusal:
                            return refusal
                    continue
                tool = None if w.opaque else _spec_name(w.text, _fold(prog) in _LAUNCHERS)
                if tool == OPAQUE:
                    return Refusal("program_unreadable", f"{prog}: a package spec with no plain "
                                   "name (a URL, VCS, npm alias or scope)")
                if tool and tool != w.text and _guarded_program(tool):
                    # a package spec names the tool it runs (`uvx memray@1.0`, `uvx 'memray >=1'`,
                    # `pipx run --spec Py_Spy py-spy`): judged as that tool too. An added check
                    # only: the word itself is still judged below, as on main
                    # a word with spaces brings its own words (`npx -c 'claude --version'`)
                    own = [Word(t, t) for t in w.text.split()[1:]]
                    refusal, _ = self.program([Word(tool, w.raw), *own, *args[j + 1:]], cmd, cwd,
                                              depth, True, False)
                    if refusal:
                        return refusal
                if (_guarded_program(w.text) or _ruled_program(w.text)
                        or self._patch_program(w.text)
                        or (not w.opaque and _fold(w.text) in _DATA)):
                    # the command from here on is the known program's: its rules read the rest;
                    # allowed, any later guarded program, shell, wrapper, interpreter, opaque
                    # program or patch-carrying command string is still checked from there
                    # (`direnv exec . git push`, `uv run --color false sh -c ...`,
                    # `tmux new -d -s test "apply_patch ..."`)
                    refusal, _ = self.program(args[j:], cmd, cwd, depth, True, False)
                    if refusal:
                        return refusal
                    j_base = _fold(posixpath.basename(w.text)) if not w.opaque else ""
                    j_interp = bool(_INTERPRETERS.fullmatch(j_base))
                    j_flag_val = j > 0 and args[j - 1].text.startswith("-")
                    for k in range(j + 1, len(args)):
                        ak = args[k]
                        if ((ak.opaque and OPAQUE in ak.text)
                                or (ak.glob and _glob_program(ak.text, self.ctx))):
                            rest = " ".join([*(x.raw for x in args[k:]), *cmd.heredoc_src])
                            rest_text = " ".join([*(x.text for x in args[k:]),
                                                  *(r.target.text for r in cmd.redirects),
                                                  *cmd.heredocs])
                            reads_stdin = (self.in_pipe or self.has_stdin_redir
                                           or bool(cmd.heredocs)
                                           or any(r.op in ("<", "<&", "<>", ">&", "<<<")
                                                  for r in cmd.redirects))
                            in_cmd_pos = j_flag_val and not any(
                                not args[m].opaque and not args[m].text.startswith("-")
                                and not args[m - 1].text.startswith("-")
                                for m in range(j + 1, k))
                            opaque_pair = (in_cmd_pos and len(args) - k == 2
                                           and (args[k + 1].opaque or "\n" in args[k + 1].text))
                            opaque_stdin = in_cmd_pos and len(args) - k == 1 and reads_stdin
                            if (_ACTION_WORDS.search(rest) or mention_rule(rest, self.ctx)
                                    or self._patch_hint(self.top_src)
                                    or self._patch_hint(rest_text)
                                    or (self.ctx.patch_programs and (
                                        (in_cmd_pos and any(cmd.heredoc_live))
                                        or opaque_pair
                                        or opaque_stdin
                                        or (ak.glob and bool(cmd.heredocs))
                                        or any(r.op == "<<<" for r in cmd.redirects)))):
                                refusal = self.opaque_program(args[k:], cmd, cwd, depth, False)
                                if refusal:
                                    return refusal
                            continue
                        b = _fold(posixpath.basename(ak.text)) if not ak.opaque else ""
                        if (_guarded_program(ak.text) or self._patch_program(ak.text)
                                or b in (_SHELLS | frozenset(_WRAPPERS) | {"eval"})
                                or bool(_INTERPRETERS.fullmatch(b))):
                            refusal, _ = self.program(args[k:], cmd, cwd, depth, True, False)
                            if refusal:
                                return refusal
                        elif (not (j_interp and args[k - 1].text in _CODE_FLAGS)
                              and (self._patch_hint(ak.text)
                                   or self._patch_hint(re.sub(r"['\"\\]", "", ak.text))
                                   or (self.ctx.patch_programs
                                       and bool(re.search(
                                           r"\$\(|\$\{?[_A-Za-z0-9@*#?!$-]|`|\\\n", ak.text))))
                              and (re.search(r"[\s;&|`]", ak.text)
                                   or (ak.opaque and "$(" in ak.raw))):
                            refusal = self.text(ak.text, cwd, depth, ak.raw)
                            if refusal:
                                return refusal
                    return None
                elif re.search(r"[\s;&|`]", w.text) or (w.opaque and "$(" in w.raw):
                    refusal = self.text(w.text, cwd, depth, w.raw)
                    if refusal:
                        return refusal
            return None
        finally:
            self.untrusted_wrapper = prev_untrusted

    def cd(self, prog: str, args: list[Word], cwd: str) -> str:
        """The working directory after `cd` / `pushd` / `popd`; OPAQUE when unknown"""
        if prog == "popd":
            return OPAQUE
        targets: list[Word] = []
        physical = False
        after_dd = False
        for w in args:
            t = w.text
            if not after_dd:
                if t == "--":
                    after_dd = True
                    continue
                if re.fullmatch(r"[+-]\d+", t):
                    return OPAQUE  # zsh `cd +1`/`cd -1` and `pushd +1`/`pushd -0` dirstack jump
                if t.startswith("-") and t != "-":
                    if prog == "pushd" and not t.startswith("--") and "n" in t[1:]:
                        return cwd  # `pushd -n`: rotates/pushes stack without changing cwd
                    if not t.startswith("--") and "P" in t[1:]:
                        physical = True
                    continue
            targets.append(w)
        if not targets:
            return self.ctx.home if prog == "cd" else OPAQUE
        if len(targets) >= 2:
            return OPAQUE  # zsh two-arg `cd old new`: substitutes in cwd
        if targets[0].glob:
            return OPAQUE  # glob target (`cd **/**/**/a`): depth/target unknown
        t = targets[0].text
        if t == "-" or OPAQUE in t or (OPAQUE in cwd and not t.startswith("/")):
            return OPAQUE
        if self.cdpath and not t.startswith(("/", ".")):
            return OPAQUE
        joined = t if t.startswith("/") else f"{cwd}/{t}"
        # where the shell really is: `cd lnk` is the link's target; `cd -P d/..` its parent,
        # `cd d/..` (logical) the directory `d` is in
        return _physical(joined if physical else _norm(joined), self.ctx)

    def into_dir(self, prog: str, args: list[Word], cwd: str) -> Refusal | None:
        """A source put in a target that may be a directory lands at `<target>/<its name>`:
        a vendor root made there is `vendor_config` (`mv x/.agents .`, `cp -R x/.agents
        $PWD`, `ln -s ../x/.agents .`). The guard cannot know the target is a directory, so
        it always assumes it may be. A source whose name is a glob, or whose content is
        copied (`x/`, `x/.`, `ditto`), may make any root. A link to a tree's top (`ln -s .
        sub`) is refused: it names the top under another path. Routes no command line shows
        (an archive extracted, a checkout) are the holder's check after every tool call"""
        fctx = _folded(self.ctx)
        if not fctx.vendor_roots:
            return None
        plain = [w for w in args if not w.text.startswith("-")]
        explicit = _option_values(args, ("-t", "--target-directory"))
        if explicit:
            ids = {id(w) for w in explicit}
            sources = [w for w in plain if id(w) not in ids and w.text not in
                       {e.text for e in explicit}]
            targets = explicit
        elif prog in ("ln", "link") and len(plain) == 1:
            sources, targets = plain, [Word(".", ".")]
        elif len(plain) >= 2:
            sources, targets = plain[:-1], plain[-1:]
        else:
            return None
        links = prog in ("ln", "link") or any(
            w.text in ("-s", "-l", "--symbolic-link", "--link") for w in args)
        firsts = {r.split("/")[0]: r for r in fctx.vendor_roots}
        for src in sources:
            text = src.text
            if links and OPAQUE not in text:
                p = _fold(_resolve(text, cwd))
                if _at_or_above_top(p, fctx):
                    return Refusal("vendor_config", f"{prog}: a link to a tree's top")
            name = _fold(posixpath.basename(text.rstrip("/")))
            contents = (prog == "ditto" or (text.endswith("/") and prog != "mv")
                        or name in (".", ""))
            if OPAQUE in name:
                made = list(fctx.vendor_roots)  # unknown: may be any
            elif contents:
                made = list(fctx.vendor_roots)
            elif src.glob or any(c in name for c in "*?["):
                made = [r for f, r in firsts.items() if fnmatch.fnmatchcase(f, name)]
            else:
                made = [name, *([firsts[name]] if name in firsts else [])]
            for t in targets:
                for n in made:
                    w = Word(f"{t.text.rstrip('/') or '/'}/{n}", t.raw)
                    rule = _word_rule(w.text, self.ctx, cwd, write=True)
                    if rule in ("vendor_config", "foreign_root"):
                        return Refusal(rule, f"{prog}: {src.raw} into {t.raw} may make {n}")
        return None

    def writes(self, prog: str, args: list[Word], cwd: str) -> Refusal | None:
        refusal = self.written(prog, args, cwd)
        if refusal is None and prog in _INTO_DIR:
            refusal = self.into_dir(prog, args, cwd)  # after: a named target's rule first
        return refusal

    def written(self, prog: str, args: list[Word], cwd: str) -> Refusal | None:
        targets: list[Word] = []
        removed: list[Word] = []
        plain = [w for w in args if not w.text.startswith("-")]
        if prog in _REMOVERS:
            removed = plain
        elif prog == "mv":
            explicit = _option_values(args, ("-t", "--target-directory"))
            removed, targets = (plain, explicit) if explicit else (plain[:-1], plain[-1:])
        elif prog in _WRITERS_ALL and (prog not in ("sed", "perl") or any(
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
        for w in removed:
            refusal = self.write_target(w, cwd, removed=True)
            if refusal:
                return refusal
        for w in targets:
            refusal = self.write_target(w, cwd)
            if refusal:
                return refusal
        return None

    def recursive_read(self, prog: str, args: list[Word], cwd: str) -> Refusal | None:
        """A tree reader aimed at the transcripts or a login, or a directory above them; one
        that follows links has every link under its roots read by its real path"""
        short = [w.text[1:] for w in args if w.text.startswith("-") and not w.text.startswith(
            "--")]
        letters = set("".join(short))
        if prog in _TARS and args and not args[0].text.startswith("-") and OPAQUE not in (
                args[0].text):
            letters |= set(args[0].text)  # `tar chf o.tar d`: old-style bundled letters
        recursive = prog in _RECURSIVE or (
            prog == "ls" and ("R" in letters or any(w.text == "--recursive" for w in args))
        ) or (
            prog in ("grep", "egrep", "fgrep", "ugrep") and (
                any(w.text in ("--recursive", "--dereference-recursive") for w in args)
                or any("r" in s or "R" in s for s in short))) or (
            prog in ("cp", "scp") and (
                any(w.text in ("--recursive", "--archive") for w in args)
                or any(set(s) & set("rRa") for s in short)))
        if not recursive:
            return None
        paths = [w for w in args if not w.text.startswith("-")]
        if prog in ("rg", "ag", "ack", "grep", "egrep", "fgrep", "rgrep", "ugrep") and paths:
            paths = paths[1:]  # the pattern
        if prog in ("find", "rg", "ag", "ack", "grep", "egrep", "fgrep", "rgrep", "ugrep", "fd",
                    "fdfind", "du", "tree", "ls") and not paths:
            paths = [Word(".", ".")]
        follows = _follows(prog, args, letters)
        for w in paths:
            p = _resolve(w.text, cwd)
            if OPAQUE in p:
                if re.search(r"\.claude|\.gemini|\.codex|projects|~|\bHOME\b", self.top_src):
                    return Refusal("transcripts", f"{prog} on an unreadable path")
                if self.ctx.is_judge and re.search(
                    r"CLUSTER_HOME|clusters|experiments|judge|settings|cluster\.db", self.top_src
                ):
                    return Refusal("cluster_home", f"{prog} on an unreadable path")
                continue
            # as written and where it really is, in the guarded places' names too (a config
            # dir given through a link), compared folded: a deny check
            real = _realpath(p)
            forms = {_fold(x) for x in (p, real, _mapped(real, self.ctx.real_roots),
                                        _mapped(real, self.ctx.guarded_real))}
            for t in _transcripts_folded(self.ctx):
                if any(_under(t, x) or _under(x, t) for x in forms):
                    return Refusal("transcripts", f"{prog} reads {p} whole")
            rule = _root_reached(forms, self.ctx, True)
            if rule:
                return Refusal(rule, f"{prog} reads {p}, at or above a guarded place")
            if self.ctx.is_judge:
                if any(_judge_outside_own(x, self.ctx) for x in forms):
                    return Refusal("cluster_home", f"{prog} reads {p} outside judge workspace")
                if w.glob and any(ch in p for ch in "*?["):
                    cut = min(p.find(c) for c in "*?[" if c in p)
                    gprefix = _norm(p[:cut].rsplit("/", 1)[0] or "/")
                    greal = _realpath(gprefix)
                    gforms = {_fold(x) for x in (gprefix, greal,
                                                 _mapped(greal, self.ctx.real_roots),
                                                 _mapped(greal, self.ctx.guarded_real))}
                    if any(_judge_outside_own(x, self.ctx) for x in gforms):
                        return Refusal("cluster_home", f"{prog} reads {w.raw} outside judge area")
            if w.glob:
                rule = _glob_rule(p, self.ctx, cwd, ancestors=True)
                if rule:
                    return Refusal(rule, f"{prog} reads a directory {w.raw} may match whole")
            if follows and w.glob:
                return Refusal("path_unreadable", f"{prog} follows links under a glob root "
                               f"({w.raw}): name the root explicitly")
            if follows:
                skip = tuple(w.text.split("=", 1)[1] for w in args if w.text.startswith(
                    "--exclude-dir=")) if prog in _GREPS else ()
                try:
                    rule = _followed_rule(p, self.ctx, skip)
                except OverBudget as e:
                    raise OverBudget(
                        f"{prog} follows links under {p}, and {e}: read it without following "
                        "links (grep -r, rg without -L, cp -R, rsync -a without -L), or "
                        "exclude its big directories (grep --exclude-dir=node_modules)") from e
                if rule:
                    return Refusal(rule, f"{prog} follows a link under {p}")
        return None

    def http(self, args: list[Word]) -> Refusal | None:
        """curl / wget / http / xh writing to GitHub's API (and any network call for a blind
        judge, E10)"""
        texts = [w.text for w in args]
        github = any(re.search(r"(api|uploads)\.github\.com", t) for t in texts) or (
            any(OPAQUE in t for t in texts) and "github" in self.top_src)
        if not github:
            if self.ctx.is_judge:
                return Refusal("judge_blind", "network HTTP tool refused in blind judge")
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
        if write:
            return Refusal("gh_api_write", "an HTTP write to GitHub")
        if self.ctx.is_judge:
            return Refusal("judge_blind", "GitHub HTTP read refused in blind judge")
        return None

    def shell_program(self, prog: str, args: list[Word], cmd: Command, cwd: str, depth: int,
                      tail_opaque: bool) -> Refusal | None:
        if prog == "busybox" and args:
            refusal, _ = self.program(args, cmd, cwd, depth, True, tail_opaque)
            return refusal
        j = 0
        from_stdin = False
        from_c = False
        saw_opaque_opt = False
        while prog not in ("source", ".") and j < len(args) and args[j].text.startswith(
                ("-", "+")) and args[j].text != "-":
            t = args[j].text
            if t == "--":
                j += 1
                break
            if args[j].opaque:
                saw_opaque_opt = True
                refusal = self.generated(args[j].raw, cwd, depth, exec_shell=True)
                if refusal:
                    return refusal
                j += 1
                continue
            if t in ("--rcfile", "--init-file"):
                if j + 1 < len(args) and args[j + 1].opaque:
                    refusal = self.generated(args[j + 1].raw, cwd, depth, exec_shell=True)
                    if refusal:
                        return refusal
                j += 2
                continue
            if t.startswith(("--rcfile=", "--init-file=")):
                if args[j].opaque:
                    refusal = self.generated(args[j].raw, cwd, depth, exec_shell=True)
                    if refusal:
                        return refusal
                j += 1
                continue
            if t.startswith("--") and _fold(t[2:]).replace("_", "").replace("-", "") in (
                    "shinstdin", "stdin"):
                from_stdin = True
                j += 1
                continue
            if t == "--command" or (prog == "fish" and t in ("-C", "--init-command")):
                if j + 1 < len(args):
                    refusal = self.text(args[j + 1].text, cwd, depth, args[j + 1].raw,
                                        exec_shell=True)
                    if refusal:
                        return refusal
                    if t == "--command":
                        return None
                    j += 2
                    continue
                return Refusal("too_deep", "shell command option without a command")
            if t.startswith("--command=") or (prog == "fish" and t.startswith("--init-command=")):
                val = t.split("=", 1)[1]
                refusal = self.text(val, cwd, depth, args[j].raw, exec_shell=True)
                if refusal:
                    return refusal
                if t.startswith("--command="):
                    return None
                j += 1
                continue
            if not t.startswith(("--", "++")):
                sign = t[0]
                opt_arg: str | None = None
                took_next = False
                for idx, ch in enumerate(t[1:], 1):
                    if ch in ("o", "O"):
                        if idx + 1 < len(t):
                            opt_arg = t[idx + 1:]
                        else:
                            opt_arg = args[j + 1].text if j + 1 < len(args) else ""
                            took_next = True
                        if ch == "o" and opt_arg:
                            if OPAQUE in opt_arg:
                                from_stdin = True
                                saw_opaque_opt = True
                            else:
                                norm = _fold(opt_arg).replace("_", "").replace("-", "")
                                if (sign == "-" and norm in ("shinstdin", "stdin")) or (
                                        sign == "+" and norm in ("noshinstdin", "nostdin")):
                                    from_stdin = True
                        break
                    if ch == "c":
                        from_c = True
                    elif ch == "s":
                        from_stdin = True
                j += 2 if took_next else 1
                continue
            j += 1
        if from_c:
            if j < len(args):
                return self.text(args[j].text, cwd, depth, args[j].raw, exec_shell=True)
            return Refusal("too_deep", "shell -c without a command")
        if saw_opaque_opt:
            for arg in args[j:]:
                refusal = self.text(arg.text, cwd, depth, arg.raw, exec_shell=True)
                if refusal:
                    return refusal
        script = None if (from_stdin or saw_opaque_opt) else (args[j] if j < len(args) else None)
        if script is not None and not script.opaque and script.text not in (
                "-", "/dev/stdin") and not script.text.startswith(("/dev/fd/", "/proc/self/fd/")):
            return None  # a script file: not readable here (module docstring)
        if script is not None and script.opaque:
            refusal = self.generated(script.raw, cwd, depth, exec_shell=True)
            if refusal:
                return refusal
            # an opaque first word (`sh "$F" "..." </dev/null`) may expand to `-c` / `-s`, so
            # trailing arguments may be executed as shell command strings
            for arg in args[j + 1:]:
                refusal = self.text(arg.text, cwd, depth, arg.raw, exec_shell=True)
                if refusal:
                    return refusal
        for idx, body in enumerate(cmd.heredocs):
            live = idx < len(cmd.heredoc_live) and bool(cmd.heredoc_live[idx])
            prev_gen = self.from_generated
            self.from_generated = self.from_generated or live
            try:
                refusal = self.text(body, cwd, depth, exec_shell=True)
            finally:
                self.from_generated = prev_gen
            if refusal:
                return refusal
        strings = [r.target for r in cmd.redirects if r.op == "<<<"]
        for w in strings:
            refusal = self.text(w.text, cwd, depth, w.raw, exec_shell=True)
            if refusal:
                return refusal
        if cmd.heredocs or strings:
            return None
        if any(r.op in ("<", "<&") for r in cmd.redirects):
            return None  # `bash < file`: a script file (module docstring)
        # reads a pipe: only commands preceding `cmd` on this line can feed its stdin
        cmd_idx = next((k for k, c in enumerate(self.line) if c is cmd), len(self.line))
        producers = self.line[:cmd_idx]
        if producers and not any(OPAQUE in w.text or w.text in _SHELLS for c in producers
                                 for w in c.words[:1]):
            return self.produced(producers, cwd, depth)
        if producers:
            return Refusal("generated_code", f"{prog} reading a pipe")
        rule = mention_rule(self.top_src, self.ctx)
        return Refusal(rule, f"{prog} reading its script from stdin") if rule else None

    def reentry(self, args: list[Word], cmd: Command, cwd: str, depth: int,
                module: str) -> Refusal | None:
        """The words after a module that runs another module, program or code: a word the
        guard cannot read is refused; each word (`-mpdb` and `--module=pdb` too) naming a
        refused module is; code is judged as unparsed code; then as an unknown program's"""
        for w in args:
            if OPAQUE in w.text:
                return Refusal("program_unreadable", f"python -m {module}: a word the guard "
                               "cannot read")
            word = re.sub(r"^(?:-m|--module=)", "", w.text)
            refusal = _module_rule(word)
            if refusal:
                return refusal
            rule = mention_rule(w.text, self.ctx)
            if rule:
                return Refusal(rule, f"python -m {module} code")
        return self.later_words(args, cmd, cwd, depth, module.casefold())

    def interpreter(self, prog: str, args: list[Word], cmd: Command,
                    later: "Callable[[list[Word], str], Refusal | None] | None" = None,
                    ) -> Refusal | None:
        ctx = self.ctx
        if re.fullmatch(r"(python|pypy)[0-9.]*", _fold(prog)):
            target = _python_target(prog, args)
            if target is not None and target[0] == _SCRIPT and re.fullmatch(
                    r"(?:" + "|".join(sorted(_DEBUGGER_FILES)) + r")[0-9.]*\.py",
                    posixpath.basename(target[1]), re.I):
                # a Python debugger module's own file run as the script (`python3 .../pdb.py`),
                # found by the same exact option reader as `-m`; the words after the script
                # are its own arguments, never judged by this rule
                return Refusal("process_attach", target[1])
            found = _python_module(prog, args)
            if found is not None:
                module, after = found
                if OPAQUE in module:
                    return Refusal("program_unreadable", f"{prog}: an option or module the "
                                   "guard cannot read exactly")
                refusal = _module_rule(module)
                if refusal:
                    return refusal
                name = module.split(".")[0]
                if name.casefold() in _REENTRY_MODULES and later is not None:
                    refusal = later(args[after:], name)
                    if refusal:
                        return refusal
        if re.fullmatch(r"node(js)?", _fold(prog)):
            # node's debugger client attaches to a running node (`-p <pid>`, `host:port`). It
            # is the first word that is not an option; an option before it may take a value,
            # so then `inspect` anywhere later is refused (exact or refused)
            first = next((k for k, w in enumerate(args) if not w.text.startswith("-")), None)
            if first is not None and (args[first].opaque or args[first].text == "inspect" or (
                    first > 0 and any(w.text == "inspect" for w in args[first:]))):
                return Refusal("process_attach", f"{prog} inspect")
        is_python = re.fullmatch(r"(python|pypy)[0-9.]*", _fold(prog)) is not None
        is_osascript = _fold(prog) == "osascript"
        code: list[str] = []
        for k, w in enumerate(args[:-1]):
            if w.text in _CODE_FLAGS or (w.text.startswith("-") and not
                                         w.text.startswith("--") and w.text[-1:] in "ce"
                                         and len(w.text) <= 4):
                code.append(args[k + 1].text)
                if args[k + 1].opaque:
                    code.append(args[k + 1].raw)
        for w in args:
            t = w.text
            if t.startswith(("--eval=", "--exec=")):
                code.append(t.split("=", 1)[1])
                if w.opaque:
                    code.append(w.raw)
            elif is_python:
                m = re.match(r"^-[bBdEhiIOPqsSuvVx?]*c(.+)", t, re.S)
                if m:
                    code.append(m.group(1))
                    if w.opaque:
                        code.append(w.raw)
            elif is_osascript and t.startswith("-e") and len(t) > 2:
                code.append(t[2:])
                if w.opaque:
                    code.append(w.raw)
        texts = code + cmd.heredocs + [r.target.text for r in cmd.redirects if r.op == "<<<"]
        if prog in ("awk", "gawk", "mawk", "nawk"):
            texts += [w.text for w in args if not w.text.startswith("-")][:1]
        for text in texts:
            rule = mention_rule(text, ctx)
            if rule:
                return Refusal(rule, f"{prog} code")
            if is_osascript and _OSASCRIPT_SIGNAL.search(text):
                return Refusal("signal_sender", "osascript quit/terminate")
        plain = (args[_skip_opts(args, 0, ("-e", "-l", "-s")):] if is_osascript
                 else [w for w in args if not w.text.startswith("-")])
        if not code and not cmd.heredocs and (
                not plain or plain[0].text in ("-", "/dev/stdin") or plain[0].opaque):
            rule = mention_rule(self.top_src, ctx)
            if rule:
                return Refusal(rule, f"{prog} reading its code from stdin")
            if is_osascript and _OSASCRIPT_SIGNAL.search(self.top_src):
                return Refusal("signal_sender", "osascript reading quit/terminate from stdin")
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
        if not self.guessing and (
                _NOT_LITERAL.search(words[i].raw) or OPAQUE in words[i].text or words[i].glob
                or _brace_expansion(words[i].raw)):
            return Refusal("git_unreadable", "a subcommand that is not a plain word")
        sub = _fold(words[i].text)
        args = words[i + 1:]
        if sub == "credential" or sub.startswith("credential-"):
            return Refusal("credentials", f"git {sub}")
        if ctx.role in READ_ONLY_ROLES:
            refusal = self.read_only_git(sub, args)
            if refusal:
                return refusal
        if ctx.is_judge and sub in ("fetch", "pull", "ls-remote", "remote"):
            return Refusal("judge_blind", f"git {sub}")
        for w in _option_values(args, _GIT_EXEC_OPTS.get(sub, ())):
            if sub in ("fetch", "pull", "ls-remote", "archive"):
                return Refusal("push_plumbing", f"git {sub} with a remote program")
            prev_untrusted = self.untrusted_wrapper
            self.untrusted_wrapper = True
            try:
                refusal = self.text(w.text, here, depth, w.raw, exec_shell=True)
            finally:
                self.untrusted_wrapper = prev_untrusted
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
            prev_untrusted = self.untrusted_wrapper
            self.untrusted_wrapper = True
            try:
                return self.text(" ".join(w.text for w in rest), here, depth,
                                 " ".join(w.raw for w in rest), exec_shell=True)
            finally:
                self.untrusted_wrapper = prev_untrusted
        if sub == "bisect" and args and args[0].text == "run" and len(args) > 1:
            prev_untrusted = self.untrusted_wrapper
            self.untrusted_wrapper = True
            try:
                refusal, _ = self.program(args[1:], Command(args[1:]), here, depth, True, False)
                return refusal
            finally:
                self.untrusted_wrapper = prev_untrusted
        return None

    def git_writes(self, sub: str, args: list[Word], here: str) -> Refusal | None:
        """Files git writes for the session: output-path options (`--output`,
        `format-patch -o`/`--output-directory`, `archive -o`) and the pathspecs of mv,
        checkout, restore and rm are write targets; a patch applied (apply, am) is refused
        when the line names a guarded path; the index and object plumbing that writes files
        from blobs is refused"""
        texts = [w.text for w in args]
        if sub in ("update-index", "read-tree", "checkout-index") or (
                sub == "hash-object" and "-w" in texts):
            return Refusal("git_index_write", f"git {sub}")
        for w in _git_output_targets(sub, args, self.ctx.home):
            refusal = self.write_target(w, here)
            if refusal:
                return refusal
            if OPAQUE in _resolve(w.text, here):
                return Refusal("path_unreadable", w.raw)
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
        if sub == "mv":
            refusal = self.into_dir("mv", targets, here)
            if refusal:
                return refusal
        # `git rm` removes its paths; `git mv` removes all but its last (the destination)
        gone = len(targets) if sub == "rm" else len(targets) - 1 if sub == "mv" else 0
        for k, w in enumerate(targets):
            refusal = self.write_target(w, here, removed=k < gone)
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
        if any(OPAQUE in w.text or "$" in w.expanding or "`" in w.expanding for w in positionals):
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
        if not self.guessing and any(_brace_expansion(w.raw) for w in words):
            return Refusal("gh_unreadable", "a brace expansion in gh's words")
        pos: list[Word] = []
        j = 0
        while j < len(words) and len(pos) < 2:
            t = words[j].text
            # the group and its action must be plain words (`gh $G`, `gh pr $x`, `gh pr m*`);
            # `gh api`'s path is read by `gh_api` (`{owner}` is gh's own placeholder)
            if (not self.guessing and not (pos and _fold(pos[0].text) == "api")
                    and (_NOT_LITERAL.search(words[j].raw) or OPAQUE in t or words[j].glob)):
                return Refusal("gh_unreadable", "gh's command is not a plain word")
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
            if ctx.is_judge:
                return Refusal("judge_blind", f"gh pr {action}".strip())
            return None
        if group == "api":
            refusal = self.gh_api(words[words.index(pos[0]) + 1:])
            if refusal is not None:
                return refusal
            if ctx.is_judge:
                return Refusal("judge_blind", "gh api")
            return None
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
        if ctx.is_judge:
            return Refusal("judge_blind", f"gh {group} {action}".strip())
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
                if j + 1 < len(words) and (_NOT_LITERAL.search(words[j + 1].raw)
                                           or words[j + 1].glob):
                    return Refusal("gh_unreadable", "gh api's method is not a plain word")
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
                if words[j].glob:
                    return Refusal("gh_unreadable", "a glob in gh api's path")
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
    if write:
        # the file tools take `..` lexically (`lnk/../f` is the `f` beside `lnk`); a tool that
        # resolves it after the link (an MCP server) writes where the kernel would. Either
        # reading refusing refuses
        rule = _write_target_rule(p, p, ctx)
        if rule is None and raw != p:
            rule = _write_target_rule(p, raw, ctx)
        return rule
    rule = path_rule(p, ctx, write)
    if rule is None:
        rule = _physical_rule(raw, ctx, write)
    return rule


def _mcp(tool_name: str, tool_input: dict[str, Any], ctx: Context) -> Decision:
    if _MCP_WRITE.search(tool_name):
        return Decision(Refusal("mcp_write", tool_name))
    if ctx.is_judge and tool_name.casefold().startswith("mcp__github"):
        return Decision(Refusal("judge_blind", tool_name))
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
                        "pinned_hooks", "credentials"):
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
    except Unreadable as e:
        return Decision(Refusal("path_unreadable", str(e)))


def _decide(tool_name: Any, tool_input: Any, ctx: Context) -> Decision:
    if not isinstance(tool_name, str) or not tool_name or not isinstance(tool_input, dict):
        return Decision(Refusal("malformed"))
    if ctx.is_child and tool_name in SUBAGENT_SPAWN_TOOLS:
        return Decision(Refusal("subagent_depth_exceeded", tool_name))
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
        glob_base = ctx.cwd
        if tool_name == "Glob":
            bp_raw = tool_input.get("path")
            if isinstance(bp_raw, str) and bp_raw:
                bp = ctx.home + bp_raw[1:] if bp_raw.startswith("~") else bp_raw
                glob_base = _norm(bp if bp.startswith("/") else f"{ctx.cwd}/{bp}")
        for key in ("file_path", "path", "notebook_path", "pattern"):
            value = tool_input.get(key)
            if isinstance(value, str) and value:
                if key == "pattern" and tool_name != "Glob" and not value.startswith(("/", "~")):
                    continue
                if tool_name == "Read" and key == "file_path" and (
                        own_output(value, ctx) or own_prompt(value, ctx)):
                    continue
                candidates = [value]
                if tool_name == "Glob" and key == "pattern":
                    if ctx.is_judge and _judge_glob_braces_unsafe(value):
                        return Decision(Refusal("cluster_home", tool_name))
                    if not value.startswith(("/", "~")):
                        # `**` or `*` before `..` can match 0 levels (`**/../settings/*` ->
                        # `../settings/*`); check the zero-depth variant too so normpath never
                        # cancels `..` against a preceding wildcard component.
                        comps = value.split("/")
                        if ".." in comps:
                            last_up = max(i for i, c in enumerate(comps) if c == "..")
                            if ctx.is_judge and any(
                                any(ch in seg for ch in "*?[{}") for seg in comps[:last_up]
                            ):
                                return Decision(Refusal("cluster_home", tool_name))
                            stripped = "/".join(
                                c for i, c in enumerate(comps)
                                if not (i < last_up and any(ch in c for ch in "*?["))
                            )
                            if stripped and stripped != value:
                                candidates.append(stripped)
                base_dir = glob_base if (tool_name == "Glob" and key == "pattern") else ctx.cwd
                for cand in candidates:
                    cval = ctx.home + cand[1:] if cand.startswith("~") else cand
                    raw = cval if cval.startswith("/") else f"{base_dir}/{cval}"
                    p = _norm(raw)
                    bare = _realpath(raw if not any(c in raw for c in "*?[") else p)
                    # as written, where it really is, and that real path in the rules' names
                    # and in the guarded places' names (a config dir given through a link)
                    forms = (p, _mapped(bare, ctx.real_roots), bare,
                             _mapped(bare, ctx.guarded_real))
                    if any(_credentials(x, ctx) for x in forms):
                        return Decision(Refusal("credentials", tool_name))
                    # a glob reaches whatever lies under its literal prefix (and that prefix's
                    # real path); Grep and Glob recurse, so a directory above the transcripts
                    # reaches them too. Compared folded: a deny check
                    cut = min([p.find(c) for c in "*?[" if c in p] or [len(p)])
                    prefix = (p[:cut].rsplit("/", 1)[0] if cut < len(p) else p) or "/"
                    real_prefix = _realpath(prefix)
                    prefixes = {_fold(x) for x in (prefix, real_prefix,
                                                   _mapped(real_prefix, ctx.real_roots),
                                                   _mapped(real_prefix, ctx.guarded_real))}
                    folded = {_fold(x) for x in forms}
                    recursive = tool_name in ("Grep", "Glob") or cut < len(p)
                    for t in _transcripts_folded(ctx):
                        if (any(_under(x, t) for x in folded)
                                or (recursive and any(_under(t, x) for x in prefixes))):
                            return Decision(Refusal("transcripts", tool_name))
                    rule = _root_reached(forms, ctx, False) or (
                        _root_reached(prefixes, ctx, True) if recursive else None)
                    if rule:
                        return Decision(Refusal(rule, tool_name))
                    ch_rule = path_rule(p, ctx, False) or _real_rule(bare, ctx, False)
                    if ch_rule is None and recursive:
                        ch_rule = path_rule(prefix, ctx, False) or _real_rule(real_prefix, ctx,
                                                                              False)
                    if ch_rule is None and recursive:
                        fch = _folded(ctx).cluster_home
                        fch_real = _fold(_place_realpath(ctx.cluster_home))
                        if any(_under(fch, x) or _under(fch_real, x) for x in prefixes):
                            ch_rule = "cluster_home"
                    if ch_rule:
                        return Decision(Refusal(ch_rule, tool_name))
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
    except Unreadable as e:
        return Decision(Refusal("path_unreadable", str(e)))


def _check_command(command: str, ctx: Context, bash: bool) -> Decision:
    checker = _Checker(ctx, command)
    refusal = checker.shell(command, ctx.cwd, 0)
    if refusal:
        return Decision(refusal)
    if not checker.cluster_calls:
        return Decision()
    if not bash:
        return Decision(Refusal("cluster_not_simple", "only from the Bash tool"))
    words = checker.cluster_calls[0][1].words
    verb = words[1].text if len(words) > 1 else ""
    if not verb or verb in ("--version", "--help", "-h"):
        return Decision()
    if verb in SESSION_READS:
        if ctx.is_judge:
            return Decision(Refusal("judge_blind", f"cluster {verb}"))
    elif ctx.is_child and verb in CHILD_REFUSED_VERBS:
        return Decision(Refusal("subagent_verb_refused", f"subagent may not call {verb}"))
    elif verb not in ROLE_VERBS[ctx.role]:
        return Decision(Refusal("cluster_role", f"{ctx.role} may not call {verb}"))
    if ctx.vendor == "claude" and len(command) > MAX_CLUSTER_COMMAND:
        return Decision(Refusal("cluster_too_long", f"{len(command)} characters, the limit is "
                                                    f"{MAX_CLUSTER_COMMAND}"))
    return Decision(verb=verb if verb in RECORDED_VERBS else None)


#: A bundle's own PreToolUse step, run before the guard: returns the (possibly rewritten)
#: tool input, or a Refusal. The guard always checks what the last step returned.
PreStep = Callable[[str, dict[str, Any]], "dict[str, Any] | Refusal"]

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
