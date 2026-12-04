"""The PreToolUse guard (design 3.7, 6): what a cluster session may not do, decided from the tool
call and the hook's own environment, before any database is touched.

Refused, for every tool call of every cluster session (subagents included):

- `git push` except by a worker or integrator, naming exactly its own `CLUSTER_BRANCH` as the
  destination (`<b>`, `HEAD:<b>`, `HEAD:refs/heads/<b>`, `+<b>`); never `--all`, `--mirror`,
  `--branches`, `--tags`, `--delete`/`-d`, `--prune`, a `:ref` deletion, a wildcard, a push
  with no refspec (it would follow `push.default`), a destination other than the remote named
  `origin` (a URL or path), `--receive-pack`/`--exec`, or a refspec the guard cannot read.
  The project's default branch is refused because it is not the session's own branch, and the
  check compares exact refs, so `work/k-1/t-maintain` is not `main`. `git send-pack` and
  `git http-push` (they run no pre-push hook) are refused outright, as are `git clone` (a
  fresh clone has no pinned hooks), `git worktree add|move|repair` (only the supervisor makes
  worktrees), `git remote add|set-url|rename`, and `git update-ref` / `git symbolic-ref`
  writing any ref but `refs/heads/<own branch>`. This holds through `git -C`, `--git-dir`, `command
  git`, `/usr/bin/git`, `env`, `sudo`, `nohup`, `timeout`, `xargs` (whose appended arguments
  the guard cannot see), `find -exec`, `bash -c`, `eval`, `$(...)`, backticks, subshells and
  every quoting and line-continuation spelling the lexer (`hook_shell`) reads.
- `--no-verify` anywhere, and any unambiguous abbreviation of it (git accepts `--no-verif`).
- `git -c`, `git --config-env` or `git config` (anything but a read: `--get*`, `--list`, `get`,
  `list`) on a key matched case-insensitively against `core.hookspath`, `core.sshcommand`,
  `extensions.worktreeconfig`, `alias.*`, `credential.*`, `url.*` (insteadOf,
  pushInsteadOf), `include.*`, `includeif.*`, `remote.*` (pushurl), in any scope (`--file`,
  `--worktree`, `--global`); `git config --edit`; an assignment or `export` of
  `GIT_CONFIG_COUNT`, `GIT_CONFIG_KEY_*`, `GIT_CONFIG_VALUE_*`, `GIT_CONFIG_PARAMETERS`,
  `GIT_CONFIG_GLOBAL`, `GIT_CONFIG_SYSTEM`, `GIT_DIR`, `GIT_WORK_TREE`, `GIT_SSH`,
  `GIT_SSH_COMMAND`.
- `gh pr merge`; `gh pr create` whose `--base` is not `cluster/<cluster_id>` (no `--base` is
  the repository's default branch, so it is refused too); `gh pr edit --base` to anything else;
  `gh api` unless a read (no `-f`, `-F`, `--field`, `--raw-field`, `--input`, no method but
  GET, not `graphql`); `gh alias set|import`; `gh repo edit --default-branch`, `gh repo
  delete|rename|archive`.
- An MCP tool (`mcp__*`) whose name matches merge, push, update_ref, delete_ref, create_ref,
  create_or_update_file, delete_file or protection; any MCP call naming a guarded path.
- Edit, Write, MultiEdit, NotebookEdit, or a Bash command naming the path (any word, a
  redirection target, a glob or brace expansion that can match it, a path reached by `cd`):
  `.claude/settings*`, `.git/config*`, `.git/hooks`, `.git/worktrees/*/config*`, the pinned
  hooks `$CLUSTER_HOME/hooks`, and anything in `$CLUSTER_HOME` outside the session's own area
  (a worker's or integrator's worktree `clusters/<id>/wt/<task>`, the lead's clone, the
  reviewer's clone and worktrees). Writes (a write tool, `>`, `tee`, `cp`, `mv`, `rm`, `ln`,
  `sed -i`, `dd of=`...) also to `.git` itself or anything under it, and to `.claude`.
- Reading the transcripts directory (`~/.claude/projects`, `$CLAUDE_CONFIG_DIR/projects`) with
  any tool, Bash included.
- `jarvis`, in any position; starting `claude` (anything but `--version`/`--help`), or
  `@anthropic-ai/claude-code` through `npx` and the like: an unharnessed child session.
- Role rules: the lead and the reviewer edit nothing (no write tool, no `git commit`, `merge`,
  `rebase`, `cherry-pick`, `revert`, `am`, `apply`, `pull`, no `gh pr create|edit|close|
  reopen|ready|review|comment`); only workers and integrators push; a `cluster` command must
  be one simple command (no operator, redirection, substitution, assignment or wrapper) whose
  verb the role may call (2.2).
- A one-liner in an interpreter (`python -c`, `node -e`, `perl -e`, `ruby -e`, ...), a shell
  or interpreter reading a here-document or a pipe, a command whose program is a `$variable`,
  or a command line the lexer cannot split: refused if its text mentions any guarded target
  (git and push, gh with merge or api, a guarded path, hooksPath, `--no-verify`,
  `GIT_CONFIG_*`, jarvis, claude); otherwise allowed.

What this cannot stop (design 6), and does not pretend to: a script file, Makefile, test or
package script that pushes or merges (`bash push.sh`, `make release`, `npm test`), since only
the command line is read, not the files it runs; a git or gh alias already in the user's
global config; a variable or file built in one tool call and used in another; Python or curl
using `gh auth token`; anything a program decides at run time. The pre-push hooks, the
supervisor as sole merger and (where the plan allows) a ruleset on `main` are the other layers.
"""

import os
import posixpath
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from .hook_shell import OPAQUE, WRITE_REDIRECTS, Command, ParseError, Word, assignment, parse
from .hook_shell import expand_braces as _braces

ROLES = ("lead", "worker", "reviewer", "integrator")
PUSHERS = ("worker", "integrator")
READ_ONLY_ROLES = ("lead", "reviewer")

#: Who may call which `cluster` verb from a session (2.2); `status` is a read every role may
#: run and needs no verb record
ROLE_VERBS: dict[str, frozenset[str]] = {
    "lead": frozenset({"task", "edge", "complete", "wait", "ask", "claim", "answer",
                       "escalate", "learning", "status"}),
    "worker": frozenset({"ask", "delivered", "learning", "status"}),
    "integrator": frozenset({"ask", "delivered", "learning", "status"}),
    "reviewer": frozenset({"review", "learning", "status"}),
}
#: Verbs whose call PreToolUse records in `verb_calls` (the verb takes identity from it)
RECORDED_VERBS = frozenset({"task", "edge", "complete", "wait", "ask", "claim", "answer",
                            "escalate", "learning", "delivered", "review"})

#: Every rule the guard refuses by, as `guard_refused.rule` carries it
RULES: dict[str, str] = {
    "malformed": "the tool call is not what the hook expects",
    "push_role": "only a worker or integrator pushes",
    "push_other_branch": "a session pushes only its own branch",
    "push_needs_refspec": "name the branch: git push origin <your branch>",
    "push_delete": "deleting a remote ref",
    "push_all": "--all, --mirror, --branches, --tags or --prune",
    "push_unreadable": "a push whose arguments the guard cannot read",
    "push_plumbing": "git send-pack / http-push / --receive-pack / --exec run no pre-push hook",
    "push_remote": "a session pushes only to the remote named origin",
    "git_ref_write": "git update-ref / symbolic-ref outside the session's own branch",
    "git_clone": "git clone",
    "git_worktree": "only the supervisor makes worktrees",
    "git_remote": "git remote add / set-url / rename",
    "no_verify": "--no-verify skips the hooks",
    "git_config_override": "a git config key that reroutes hooks, aliases, credentials or remotes",
    "git_config_edit": "git config --edit",
    "git_env": "GIT_CONFIG_* or GIT_DIR in the environment",
    "gh_pr_merge": "only the supervisor merges",
    "gh_pr_base": "a PR's base must be the cluster branch",
    "gh_api_write": "gh api is read-only here",
    "gh_alias": "gh aliases",
    "gh_repo_admin": "repository settings",
    "gh_unreadable": "a gh command the guard cannot read",
    "mcp_write": "an MCP tool that pushes, merges or writes refs or files",
    "claude_settings": ".claude/settings*",
    "git_config": ".git/config",
    "git_hooks": ".git/hooks",
    "git_dir": "writing inside .git",
    "pinned_hooks": "the cluster's pinned hooks",
    "cluster_home": "the cluster home outside the session's own area",
    "transcripts": "the transcripts directory",
    "jarvis": "the cluster never calls jarvis",
    "claude_child": "an unharnessed claude session",
    "role_no_edit": "this role edits nothing",
    "role_no_pr_write": "this role opens, edits and reviews no PRs",
    "cluster_not_simple": "a cluster command must be one simple command",
    "cluster_role": "this role may not call that verb",
    "git_unreadable": "a git command the guard cannot read",
    "too_deep": "nested too deeply to check",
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
        return f"{text} ({self.detail})" if self.detail else text


@dataclass(frozen=True)
class Decision:
    refusal: Refusal | None = None
    #: A session verb (2.2) the Bash call runs: PreToolUse records it before allowing
    verb: str | None = None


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
    own: tuple[str, ...]
    transcripts: tuple[str, ...]

    @property
    def variables(self) -> dict[str, str]:
        return {"HOME": self.home, "CLUSTER_HOME": self.cluster_home, "PWD": self.cwd,
                "CLUSTER_BRANCH": self.branch, "CLUSTER_ROLE": self.role,
                "CLUSTER_SESSION": self.session}


def _norm(path: str) -> str:
    p = posixpath.normpath(path)
    return "/" + p.lstrip("/") if p.startswith("//") else p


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
        cluster_id, task_id = parts[1], parts[2]
    else:
        if len(parts) < 2 or parts[0] not in ("cluster", "work") or not all(parts):
            raise IdentityError(f"no cluster id in {branch!r}")
        cluster_id, task_id = parts[1], None
    ch = _norm(home_dir)
    base = f"{ch}/clusters/{cluster_id}"
    if role in PUSHERS:
        own: tuple[str, ...] = (f"{base}/wt/{task_id}",)
    elif role == "lead":
        own = (f"{base}/clone",)
    else:
        own = (f"{base}/clone", f"{base}/wt")
    user_home = _norm(env.get("HOME") or os.path.expanduser("~"))
    transcripts = [f"{user_home}/.claude/projects"]
    if env.get("CLAUDE_CONFIG_DIR", "").startswith("/"):
        transcripts.append(_norm(env["CLAUDE_CONFIG_DIR"]) + "/projects")
    here = _norm(cwd) if isinstance(cwd, str) and cwd.startswith("/") else own[0]
    return Context(role, session, branch, ch, user_home, here, cluster_id, task_id, own,
                   tuple(dict.fromkeys(transcripts)))


# -- paths


def _under(p: str, root: str) -> bool:
    return p == root or p.startswith(root.rstrip("/") + "/")


def path_rule(p: str, ctx: Context, write: bool) -> str | None:
    """The rule an absolute (or opaque-prefixed) path breaks, if any"""
    for t in ctx.transcripts:
        if _under(p, t):
            return "transcripts"
    comps = p.split("/")
    for i, c in enumerate(comps):
        rest = comps[i + 1:]
        if c == ".claude":
            if rest and rest[0].startswith("settings"):
                return "claude_settings"
            if write and (not rest or rest == [""]):
                return "claude_settings"
        elif c == ".git":
            if rest and rest[0].startswith("config"):
                return "git_config"
            if rest and rest[0] == "hooks":
                return "git_hooks"
            if len(rest) >= 3 and rest[0] == "worktrees" and rest[2].startswith("config"):
                return "git_config"
            if write:
                return "git_dir"
    if _under(p, ctx.cluster_home):
        if _under(p, ctx.cluster_home + "/hooks"):
            return "pinned_hooks"
        if not any(_under(p, o) for o in ctx.own):
            return "cluster_home"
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
    return re.compile("/".join(out))


def _probes(ctx: Context, cwd: str) -> list[str]:
    """Concrete guarded paths a glob is tested against"""
    roots = dict.fromkeys([cwd, *ctx.own, f"{ctx.cluster_home}/clusters/{ctx.cluster_id}/clone"])
    out = [f"{ctx.cluster_home}/cluster.db", f"{ctx.cluster_home}/hooks/session/pre-push",
           f"{ctx.cluster_home}/hooks", f"{ctx.home}/.claude/settings.json",
           *(t + "/x" for t in ctx.transcripts), *ctx.transcripts]
    for r in roots:
        out += [f"{r}/.git", f"{r}/.git/config", f"{r}/.git/hooks", f"{r}/.git/hooks/pre-push",
                f"{r}/.claude", f"{r}/.claude/settings.json", f"{r}/.claude/settings.local.json"]
    return out


def _word_rule(text: str, ctx: Context, cwd: str, write: bool, glob: bool = True
               ) -> str | None:
    """The rule a shell word breaks when read as a path (relative to `cwd`)"""
    if not text or "\n" in text or len(text) > 4096:
        return None
    for variant in (_braces(text) if "{" in text else [text]):
        if variant.startswith(OPAQUE):
            p = variant  # unknown prefix: the component rules still apply
        else:
            p = _norm(variant if variant.startswith("/") else f"{cwd}/{variant}")
        if glob and any(ch in p for ch in "*?["):
            rx = _glob_regex(p.replace(OPAQUE, "*"))
            for probe in _probes(ctx, cwd):
                if rx.fullmatch(probe):
                    rule = path_rule(probe, ctx, write)
                    if rule:
                        return rule
            continue
        rule = path_rule(p, ctx, write)
        if rule:
            return rule
    return None


# -- mention scan: text the guard cannot parse as commands

_MENTIONS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("claude_settings", re.compile(r"\.claude[/\\]+settings")),
    ("git_config", re.compile(r"\.git[/\\]+(config|worktrees)")),
    ("git_hooks", re.compile(r"\.git[/\\]+hooks")),
    ("transcripts", re.compile(r"\.claude[/\\]+projects")),
    ("cluster_home", re.compile(r"CLUSTER_HOME|cluster\.db")),
    ("git_config_override", re.compile(r"hookspath|sshcommand", re.I)),
    ("no_verify", re.compile(r"--no-verif|no_verify", re.I)),
    ("git_env", re.compile(r"GIT_CONFIG_|GIT_DIR|GIT_WORK_TREE|GIT_SSH")),
    ("push_plumbing", re.compile(r"send-pack|http-push")),
    ("jarvis", re.compile(r"\bjarvis\b", re.I)),
    ("claude_child", re.compile(r"(?<![\w./-])claude(?![\w.-])|claude-code")),
)
_GIT = re.compile(r"\bgit\b", re.I)
_PUSH = re.compile(r"\bpush\b", re.I)
_GH = re.compile(r"\bgh\b", re.I)
_GH_WRITE = re.compile(r"\bmerge\b|\bapi\b")
_API_WRITE = re.compile(r"/merges?\b|/protection\b|/git/refs\b|graphql")


def mention_rule(text: str, ctx: Context) -> str | None:
    """A rule the text names, for text that is not checked as commands"""
    for rule, rx in _MENTIONS:
        if rx.search(text):
            return rule
    if ctx.cluster_home in text:
        return "cluster_home"
    if _GIT.search(text) and _PUSH.search(text):
        return "push_unreadable"
    if _GH.search(text) and _GH_WRITE.search(text):
        return "gh_unreadable"
    if _API_WRITE.search(text):
        return "gh_api_write"
    return None


# -- commands


def _base(word: Word) -> str:
    return posixpath.basename(word.text) if not word.opaque else word.text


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
    "nice": ("-n", "--adjustment"), "ionice": ("-c", "-n", "-p", "-t"), "setsid": ("",),
    "stdbuf": ("-i", "-o", "-e"), "chronic": ("",), "unbuffer": ("",), "caffeinate": ("",),
    "timeout": ("-s", "-k", "--signal", "--kill-after"), "taskset": ("",), "chrt": ("",),
    "xargs": ("-I", "-n", "-P", "-L", "-d", "-E", "-s", "-a", "--arg-file", "--delimiter",
              "--max-args", "--max-procs", "--max-lines", "--eof", "--max-chars",
              "--replace", "-e", "-l"),
}
_SHELLS = frozenset({"bash", "sh", "zsh", "dash", "ksh", "mksh", "fish", "ash", "busybox"})
_INTERPRETERS = re.compile(r"(python|pypy)[0-9.]*|node(js)?|bun|deno|perl[0-9.]*|ruby|php|lua"
                           r"[0-9.]*|osascript|Rscript|tclsh|awk|gawk|mawk")
_CODE_FLAGS = ("-c", "-e", "-E", "--eval", "-p", "--print", "-r", "--exec")
_CHANGES_DIR = frozenset({"cd", "pushd", "popd"})
_WRITERS_ALL = frozenset({"tee", "mv", "rm", "rmdir", "unlink", "shred", "truncate", "touch",
                          "chmod", "chown", "chgrp", "mkdir", "mkfifo", "sed", "perl"})
_WRITERS_LAST = frozenset({"cp", "install", "ln", "rsync", "scp"})
_GIT_ENV = re.compile(r"(GIT_CONFIG_(COUNT|KEY_\w*|VALUE_\w*|PARAMETERS|GLOBAL|SYSTEM)|GIT_DIR"
                      r"|GIT_WORK_TREE|GIT_SSH_COMMAND|GIT_SSH)$")
_DANGEROUS_KEY_EXACT = frozenset({"core.hookspath", "core.sshcommand", "extensions.worktreeconfig"})
_DANGEROUS_KEY_PREFIX = ("alias.", "credential.", "url.", "include.", "includeif.", "remote.")
_DANGEROUS_SECTIONS = frozenset({"alias", "credential", "url", "include", "includeif", "remote"})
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
_LEAD_GIT_REFUSED = frozenset({"commit", "merge", "rebase", "cherry-pick", "revert", "am",
                               "apply", "pull"})
_LEAD_GH_PR_REFUSED = frozenset({"create", "edit", "close", "reopen", "ready", "review",
                                 "comment", "merge"})
MAX_DEPTH = 8
_RESERVED = frozenset({"{", "}", "!", "if", "then", "else", "elif", "fi", "do", "done", "while",
                       "until", "function", "coproc", "[[", "]]"})


def _dangerous_key(key: str) -> bool:
    k = key.casefold()
    return (k in _DANGEROUS_KEY_EXACT or k.startswith(_DANGEROUS_KEY_PREFIX)
            or k in _DANGEROUS_SECTIONS)


def _abbrev_of(token: str, options: Iterable[str]) -> str | None:
    """The option `token` names, exactly or as git's unambiguous-prefix abbreviation"""
    name = token.split("=", 1)[0]
    if len(name) < 3 or not name.startswith("--"):
        return None
    return next((o for o in options if o.startswith(name)), None)


def _current_branch(cwd: str, git_dir: str | None) -> str | None:
    """The branch HEAD names, read from the files (no git process)"""
    try:
        if git_dir is None:
            d = cwd
            while True:
                dot = f"{d}/.git"
                if os.path.isdir(dot):
                    git_dir = dot
                    break
                if os.path.isfile(dot):
                    with open(dot) as f:
                        line = f.read(4096).strip()
                    if not line.startswith("gitdir:"):
                        return None
                    target = line[7:].strip()
                    git_dir = _norm(target if target.startswith("/") else f"{d}/{target}")
                    break
                if d in ("/", ""):
                    return None
                d = posixpath.dirname(d)
        with open(f"{git_dir}/HEAD") as f:
            head = f.read(4096).strip()
    except OSError:
        return None
    return head[16:] if head.startswith("ref: refs/heads/") else None


class _Checker:
    """One tool call's shell check; `first` is the first refusal found"""

    def __init__(self, ctx: Context, top_src: str):
        self.ctx = ctx
        self.top_src = top_src
        self.cluster_calls: list[tuple[int, Command, bool]] = []  # depth, command, wrapped

    # entry

    def shell(self, src: str, cwd: str, depth: int) -> Refusal | None:
        if depth > MAX_DEPTH:
            return Refusal("too_deep")
        try:
            parsed = parse(src, {**self.ctx.variables, "PWD": cwd})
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
        for cmd in parsed.commands:
            refusal, here = self.command(cmd, here, depth, src)
            if refusal:
                return refusal
        if depth == 0:
            return self.cluster_rule(parsed.simple, len(parsed.commands))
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

    # one simple command

    def command(self, cmd: Command, cwd: str, depth: int, src: str
                ) -> tuple[Refusal | None, str]:
        ctx = self.ctx
        words = cmd.words
        # reserved words before the command they introduce: `{ git push; }`, `if`, `do`...
        while words and words[0].text in _RESERVED and not words[0].opaque:
            words = words[2:] if words[0].text == "function" else words[1:]
        # every word, assignment value and redirection target, read as a path; a bare
        # program name is looked up on PATH, not in the working directory
        first = next((k for k, w in enumerate(words) if not assignment(w.text)), None)
        for k, w in enumerate(words):
            if k == first and "/" not in w.text:
                continue
            for text in (w.text, *([w.text.split("=", 1)[1]] if "=" in w.text else [])):
                rule = _word_rule(text, ctx, cwd, write=False, glob=w.glob)
                if rule:
                    return Refusal(rule), cwd
        for r in cmd.redirects:
            rule = _word_rule(r.target.text, ctx, cwd, write=r.op in WRITE_REDIRECTS,
                              glob=r.target.glob)
            if rule:
                return Refusal(rule), cwd
        for w in words:
            if _abbrev_of(w.text, ("--no-verify",)) and w.text.startswith("--no-v"):
                return Refusal("no_verify"), cwd
            if "@anthropic-ai/claude-code" in w.text:
                return Refusal("claude_child"), cwd
        # leading assignments: `X=y cmd`
        i = 0
        while i < len(words) and (a := assignment(words[i].text)):
            if _GIT_ENV.match(a[0]):
                return Refusal("git_env", a[0]), cwd
            i += 1
        rest = words[i:]
        if not rest:
            return None, cwd
        return self.program(rest, cmd, cwd, depth, src, wrapped=i > 0, tail_opaque=False)

    def program(self, words: list[Word], cmd: Command, cwd: str, depth: int, src: str,
                wrapped: bool, tail_opaque: bool) -> tuple[Refusal | None, str]:
        ctx = self.ctx
        # after a wrapper: `sudo VAR=x cmd`, and reserved words in odd places
        while len(words) > 1 and not words[0].opaque and (
                words[0].text in _RESERVED or assignment(words[0].text)):
            a = assignment(words[0].text)
            if a and _GIT_ENV.match(a[0]):
                return Refusal("git_env", a[0]), cwd
            words = words[1:]
        head = words[0]
        if head.opaque:
            rule = mention_rule(" ".join(w.raw for w in words), ctx)
            return (Refusal(rule, "program not readable") if rule else None), cwd
        prog = _base(head)
        args = words[1:]
        if tail_opaque:
            args = [*args, Word(OPAQUE, "")]

        # the session's own directory changes
        if prog in _CHANGES_DIR:
            if not args or args[0].text == "~":
                return None, ctx.home
            target = args[0].text
            if prog == "popd" or target == "-" or OPAQUE in target:
                return None, cwd
            return None, _norm(target if target.startswith("/") else f"{cwd}/{target}")
        cwd_rule = path_rule(cwd, ctx, write=False)
        if cwd_rule:
            return Refusal(cwd_rule, "the working directory"), cwd

        # writes to `.git` / `.claude` themselves
        targets: list[Word] = []
        if prog in _WRITERS_ALL and (prog not in ("sed", "perl") or any(
                w.text.startswith(("-i", "--in-place")) for w in args)):
            targets = [w for w in args if not w.text.startswith("-")]
        elif prog in _WRITERS_LAST:
            plain = [w for w in args if not w.text.startswith("-")]
            targets = plain[-1:]
        elif prog == "dd":
            targets = [Word(w.text[3:], w.raw) for w in args if w.text.startswith("of=")]
        for w in targets:
            rule = _word_rule(w.text, ctx, cwd, write=True, glob=w.glob)
            if rule:
                return Refusal(rule), cwd

        # wrappers: the command they run
        if prog in ("export", "declare", "typeset", "local", "readonly"):
            for w in args:
                name = w.text.split("=", 1)[0]
                if _GIT_ENV.match(name):
                    return Refusal("git_env", name), cwd
            return None, cwd
        if prog == "env":
            j = 0
            while j < len(args):
                t = args[j].text
                if t in ("-S", "--split-string") or t.startswith(("-S", "--split-string=")):
                    s = args[j + 1].text if t in ("-S", "--split-string") and j + 1 < len(
                        args) else t.split("=", 1)[1] if "=" in t else t[2:]
                    return self.shell(s + " " + " ".join(w.text for w in args[j + 2:]), cwd,
                                      depth + 1), cwd
                if t.startswith("-") and t != "-":
                    j += 2 if t in _WRAPPERS["env"] else 1
                    continue
                a = assignment(t)
                if a:
                    if _GIT_ENV.match(a[0]):
                        return Refusal("git_env", a[0]), cwd
                    j += 1
                    continue
                break
            if j >= len(args):
                return None, cwd
            return self.program(args[j:], cmd, cwd, depth, src, True, tail_opaque)
        if prog in _WRAPPERS:
            if prog == "command" and any(w.text in ("-v", "-V") for w in args[:1]):
                return None, cwd
            j = _skip_opts(args, 0, _WRAPPERS[prog])
            if prog == "timeout" and j < len(args):
                j += 1  # the duration
            if j >= len(args):
                return None, cwd
            return self.program(args[j:], cmd, cwd, depth, src, True,
                                tail_opaque or prog == "xargs")
        if prog in ("watch", "eval"):
            j = _skip_opts(args, 0, ("-n", "--interval", "-d")) if prog == "watch" else 0
            return self.inline(args[j:], cwd, depth), cwd
        if prog in ("su", "script", "flock", "ssh"):
            if prog == "ssh":
                return None, cwd  # a remote host's shell, not this one
            for j, w in enumerate(args):
                if w.text in ("-c", "--command") and j + 1 < len(args):
                    return self.inline(args[j + 1:j + 2], cwd, depth), cwd
            if prog == "flock":
                j = _skip_opts(args, 0, ("-w", "--timeout", "-E", "--conflict-exit-code"))
                if j + 1 < len(args):
                    return self.program(args[j + 1:], cmd, cwd, depth, src, True, tail_opaque)
            return None, cwd
        if prog == "find":
            for j, w in enumerate(args):
                if w.text in ("-exec", "-execdir", "-ok", "-okdir"):
                    end = next((k for k in range(j + 1, len(args))
                                if args[k].text in (";", "+")), len(args))
                    sub = [Word(OPAQUE, x.raw) if "{}" in x.text else x
                           for x in args[j + 1:end]]
                    if sub:
                        refusal, _ = self.program(sub, cmd, cwd, depth, src, True, False)
                        if refusal:
                            return refusal, cwd
            return None, cwd
        if prog in _SHELLS:
            if prog == "busybox" and args:
                return self.program(args, cmd, cwd, depth, src, True, tail_opaque)
            j = 0
            while j < len(args) and args[j].text.startswith("-") and args[j].text != "-":
                t = args[j].text
                if t == "--":
                    j += 1
                    break
                if t in ("-o", "+o", "-O", "+O", "--rcfile", "--init-file"):
                    j += 2
                    continue
                if not t.startswith("--") and "c" in t[1:]:
                    if j + 1 < len(args):
                        return self.inline(args[j + 1:j + 2], cwd, depth), cwd
                    return Refusal("too_deep", "shell -c without a command"), cwd
                j += 1
            if j < len(args):
                return None, cwd  # a script file: not readable here (module docstring)
            for body in cmd.heredocs:
                refusal = self.shell(body, cwd, depth + 1)
                if refusal:
                    return refusal, cwd
            if not cmd.heredocs:  # reads a pipe: whatever produced it is in this line
                rule = mention_rule(self.top_src, ctx)
                if rule:
                    return Refusal(rule, "a shell reading a pipe"), cwd
            return None, cwd
        if _INTERPRETERS.fullmatch(prog):
            if prog.startswith(("python", "pypy")) and any(
                    w.text == "-m" and k + 1 < len(args) and args[k + 1].text == "cluster"
                    for k, w in enumerate(args)):
                return Refusal("cluster_not_simple", "python -m cluster"), cwd
            code = [args[k + 1].text for k, w in enumerate(args[:-1])
                    if w.text in _CODE_FLAGS or (w.text.startswith("-") and not
                                                 w.text.startswith("--") and w.text[-1:] in "ce"
                                                 and len(w.text) <= 4)]
            texts = code + cmd.heredocs
            if prog in ("awk", "gawk", "mawk"):
                texts += [w.text for w in args if not w.text.startswith("-")][:1]
            for text in texts:
                rule = mention_rule(text, ctx)
                if rule:
                    return Refusal(rule, f"{prog} code"), cwd
            if not code and not cmd.heredocs and not [w for w in args
                                                      if not w.text.startswith("-")]:
                rule = mention_rule(self.top_src, ctx)
                if rule:
                    return Refusal(rule, f"{prog} reading a pipe"), cwd
            return None, cwd

        if prog == "jarvis":
            return Refusal("jarvis"), cwd
        if prog == "claude":
            if args and all(w.text in ("--version", "-v", "--help", "-h") for w in args):
                return None, cwd
            return Refusal("claude_child"), cwd
        if prog == "cluster":
            self.cluster_calls.append((depth, Command(words, cmd.redirects, cmd.heredocs),
                                       wrapped or tail_opaque))
            return None, cwd
        if prog == "git":
            return self.git(args, cwd, depth), cwd
        if prog == "gh":
            return self.gh(args), cwd
        return None, cwd

    def inline(self, words: list[Word], cwd: str, depth: int) -> Refusal | None:
        """Words that a wrapper runs as a shell command string"""
        if any(w.opaque for w in words):
            rule = mention_rule(" ".join(w.raw for w in words), self.ctx)
            return Refusal(rule, "command not readable") if rule else None
        return self.shell(" ".join(w.text for w in words), cwd, depth + 1)

    # git

    def git(self, words: list[Word], cwd: str, depth: int) -> Refusal | None:
        ctx = self.ctx
        i, here, git_dir = 0, cwd, None
        while i < len(words) and words[i].text.startswith("-"):
            t = words[i].text
            nxt = words[i + 1] if i + 1 < len(words) else None
            if t == "-C" or (t.startswith("-C") and len(t) > 2):
                value = nxt.text if t == "-C" and nxt else t[2:]
                if OPAQUE in value:
                    return Refusal("git_unreadable", "git -C")
                here = _norm(value if value.startswith("/") else f"{here}/{value}")
                i += 2 if t == "-C" else 1
            elif t == "-c" or (t.startswith("-c") and len(t) > 2):
                value = nxt.text if t == "-c" and nxt else t[2:]
                if OPAQUE in value or _dangerous_key(value.split("=", 1)[0]):
                    return Refusal("git_config_override", value.split("=", 1)[0])
                i += 2 if t == "-c" else 1
            elif t.startswith("--config-env"):
                value = t.split("=", 1)[1] if "=" in t else (nxt.text if nxt else "")
                if OPAQUE in value or _dangerous_key(value.split("=", 1)[0]):
                    return Refusal("git_config_override", value.split("=", 1)[0])
                i += 1 if "=" in t else 2
            elif t.split("=", 1)[0] in _GIT_VALUE_GLOBALS:
                name, _, value = t.partition("=")
                if not value:
                    value = nxt.text if nxt else ""
                    i += 1
                if name == "--git-dir":
                    git_dir = _norm(value if value.startswith("/") else f"{here}/{value}")
                i += 1
            else:
                i += 1
        if i >= len(words):
            return None
        sub = words[i].text
        args = words[i + 1:]
        if OPAQUE in sub:
            return Refusal("git_unreadable", "subcommand")
        if ctx.role in READ_ONLY_ROLES and sub in _LEAD_GIT_REFUSED:
            return Refusal("role_no_edit", f"git {sub}")
        if sub == "push":
            return self.push(args, here, git_dir)
        if sub in ("send-pack", "http-push", "receive-pack"):
            return Refusal("push_plumbing")
        if sub in ("update-ref", "symbolic-ref"):
            return self.ref_write(sub, args)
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
            return self.inline(rest, here, depth)
        if sub == "rebase":
            for k, w in enumerate(args):
                if w.text in ("-x", "--exec") and k + 1 < len(args):
                    return self.inline(args[k + 1:k + 2], here, depth)
                if w.text.startswith("--exec="):
                    return self.inline([Word(w.text[7:], w.raw)], here, depth)
        if sub == "bisect" and args and args[0].text == "run" and len(args) > 1:
            refusal, _ = self.program(args[1:], Command(args[1:]), here, depth, "", True, False)
            return refusal
        return None

    def push(self, args: list[Word], cwd: str, git_dir: str | None) -> Refusal | None:
        ctx = self.ctx
        if ctx.role not in PUSHERS:
            return Refusal("push_role", ctx.role)
        positionals: list[str] = []
        remote_given = False
        j = 0
        while j < len(args):
            t = args[j].text
            if OPAQUE in t:
                return Refusal("push_unreadable")
            if t == "--":
                positionals += [w.text for w in args[j + 1:]]
                if any(OPAQUE in w.text for w in args[j + 1:]):
                    return Refusal("push_unreadable")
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
            positionals.append(t)
            j += 1
        refspecs = positionals if remote_given else positionals[1:]
        if not remote_given and positionals and positionals[0] != "origin":
            return Refusal("push_remote", positionals[0])
        if not refspecs:
            return Refusal("push_needs_refspec")
        for spec in refspecs:
            refusal = self.refspec(spec, cwd, git_dir)
            if refusal:
                return refusal
        return None

    def refspec(self, spec: str, cwd: str, git_dir: str | None) -> Refusal | None:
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
            current = _current_branch(cwd, git_dir)
            if current is None:
                return Refusal("push_unreadable", "HEAD is not on a branch the guard can read")
            dst = current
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
        skip_next = False
        for t in texts:
            if skip_next:
                skip_next = False
                continue
            if t in ("-f", "--file", "--blob", "--type", "--default", "--comment"):
                skip_next = True
                continue
            if t.startswith("-"):
                continue
            if _dangerous_key(t.split("=", 1)[0]) or _dangerous_key(t.split(".", 1)[0]):
                return Refusal("git_config_override", t)
        return None

    # gh

    def gh(self, words: list[Word]) -> Refusal | None:
        ctx = self.ctx
        pos: list[Word] = []
        j = 0
        while j < len(words) and len(pos) < 2:
            t = words[j].text
            if t.startswith("-") and t != "-":
                j += 2 if t in _GH_VALUE_OPTS else 1
                continue
            pos.append(words[j])
            j += 1
        if not pos:
            return None
        group = pos[0].text
        action = pos[1].text if len(pos) > 1 else ""
        if OPAQUE in group or (group in ("pr", "alias", "repo") and OPAQUE in action):
            return Refusal("gh_unreadable")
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
        if group == "alias" and action in ("set", "import"):
            return Refusal("gh_alias")
        if group == "repo":
            if action in ("delete", "rename", "archive"):
                return Refusal("gh_repo_admin", f"gh repo {action}")
            if action == "edit" and any(w.text.startswith("--default-branch") for w in words):
                return Refusal("gh_repo_admin", "--default-branch")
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
                bases.append(t[2:])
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
            if t.startswith("--method="):
                method = t.split("=", 1)[1]
            elif t.startswith("-X") and len(t) > 2:
                method = t[2:]
            elif (t in ("-f", "-F", "--field", "--raw-field", "--input")
                  or t.startswith(("--field=", "--raw-field=", "--input="))
                  or (t[:2] in ("-f", "-F") and len(t) > 2)):
                return Refusal("gh_api_write", "fields make a write")
            elif t.startswith("-") and t != "-":
                j += 2 if t in _GH_VALUE_OPTS else 1
                continue
            elif not endpoint:
                endpoint = t
            j += 1
        if method.upper() != "GET":
            return Refusal("gh_api_write", f"method {method}")
        if endpoint.strip("/").split("/")[-1:] == ["graphql"] or endpoint == "graphql":
            return Refusal("gh_api_write", "graphql")
        return None


# -- tools

WRITE_TOOLS = frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit"})
READ_TOOLS = frozenset({"Read", "Grep", "Glob", "LS", "NotebookRead"})
_MCP_WRITE = re.compile(r"merge|push|update_ref|delete_ref|create_ref|create_or_update_file"
                        r"|delete_file|protection", re.I)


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
    p = _norm(path if path.startswith("/") else f"{ctx.cwd}/{path}")
    rule = path_rule(p, ctx, write)
    if rule is None:
        real = os.path.realpath(p)
        if real != p:
            rule = path_rule(real, ctx, write)
    return rule


def decide(tool_name: Any, tool_input: Any, ctx: Context) -> Decision:
    """Allow, allow with a verb record, or refuse; pure but for reading a few files
    (HEAD, a symlink's target)"""
    if not isinstance(tool_name, str) or not tool_name or not isinstance(tool_input, dict):
        return Decision(Refusal("malformed"))
    if tool_name.startswith("mcp__"):
        if _MCP_WRITE.search(tool_name):
            return Decision(Refusal("mcp_write", tool_name))
        for s in _strings(tool_input):
            if "/" in s:
                rule = mention_rule(s, ctx) if " " in s else _tool_path_rule(s, ctx, False)
                if rule in ("claude_settings", "git_config", "git_hooks", "transcripts",
                            "cluster_home", "pinned_hooks"):
                    return Decision(Refusal(rule, tool_name))
        return Decision()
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
                p = _norm(value if value.startswith("/") else f"{ctx.cwd}/{value}")
                # a glob reaches whatever lies under its literal prefix; Grep and Glob
                # recurse, so a directory above the transcripts reaches them too
                cut = min([p.find(c) for c in "*?[" if c in p] or [len(p)])
                prefix = p[:cut].rsplit("/", 1)[0] if cut < len(p) else p
                recursive = tool_name in ("Grep", "Glob") or cut < len(p)
                for t in ctx.transcripts:
                    if (_under(p, t) or _under(os.path.realpath(p), t)
                            or (recursive and _under(t, prefix or "/"))):
                        return Decision(Refusal("transcripts", tool_name))
        return Decision()
    command = tool_input.get("command")
    if "command" in tool_input:
        if not isinstance(command, str):
            return Decision(Refusal("malformed", "command is not a string"))
        return check_command(command, ctx, bash=tool_name == "Bash")
    return Decision()


def check_command(command: str, ctx: Context, bash: bool = True) -> Decision:
    """A Bash (or Monitor) command: refused, or allowed with the session verb it runs"""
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
    if verb not in ROLE_VERBS[ctx.role]:
        return Decision(Refusal("cluster_role", f"{ctx.role} may not call {verb}"))
    return Decision(verb=verb if verb in RECORDED_VERBS else None)


#: A bundle's own PreToolUse step, run before the guard: returns the (possibly rewritten)
#: tool input, or a Refusal. The guard always checks what the last step returned.
PreStep = Callable[[str, dict[str, Any]], "dict[str, Any] | Refusal"]
