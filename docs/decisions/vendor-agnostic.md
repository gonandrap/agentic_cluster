# Decisions: the vendor option

The decisions in force for the `vendor` option ([vendors.md](../vendors.md)), by topic. Each says
what holds now and why.

## The option

**V1. The option is called `vendor`; one vendor per order; the default is `claude`.** Every role
of the order runs on it, so a session never has to talk to a session of another CLI. An order that
names none behaves as before.

**V2. `CONTRACT` stays 1.** The flag is optional and its default is the Claude behaviour, so every
existing client and order file keeps working. New refusals (`unknown_vendor`, `bad_effort`) are
only reachable by a client that names a vendor or an effort the vendor does not take.

**V3. `vendor` is in `args_hash` only when it is not `claude`.** A replay of a push from before the
option existed hashes as it did, and naming the default is the same push as leaving it out.

**V4. The effort is checked at push against the order's vendor (`bad_effort`).** Before, a bad
effort was accepted at push and failed later at composition. `task new --effort` and a session's
start check against the order's vendor too, with their existing `bad_args`.

## The store

**V5. Schema version 2 adds `orders.vendor` and `sessions.vendor`, `TEXT NOT NULL DEFAULT
'claude'`.** Added by `ALTER TABLE`, so a version-1 store migrates in place and every old row is
Claude's. A fresh store runs both migrations and ends with the same shape. A session copies its
order's vendor at insert. Readers of a store that may not be migrated (the UI opens it read-only)
treat a missing column as `claude`.

**V6. `sessions.claude_session_id` keeps its name.** Renaming a column costs a table rebuild and
touches every reader; it holds the CLI's own session id.

**V7. A schema bump is never rolled back by `cluster upgrade`.** The new code migrates the
store on its first open, and the previous code refuses a newer store. So when the store's
schema went up during an upgrade whose verify then fails, the rollback is refused and says so;
the new code stays installed and running, with the commands to go back by hand. The store is
copied with SQLite's backup API before the new code starts, but not restored automatically:
between its start and the failed verify the new supervisor may have spawned sessions, merged or
pushed, and a restored store would not know them.

## The interface

**V8. Claude's shapes are the internal formats; an adapter translates at the edge.** The roster
row, the hook payload and exit protocol and the transcript stay as they are, so the guards, the
supervisor, the merge queue and telemetry do not branch on the vendor.

**V9. The interface holds only what the core calls and the Claude adapter does now.** No member
exists for a vendor that is not here yet, and none that nothing reads. A later adapter adds what it
needs together with its first caller. The Claude adapter calls the code that did the job before
(`sessions`, `roster`, `harness`, `trust`), so argv, settings files and trust writes are unchanged
and the Claude goldens stay byte-identical.

**V10. One effort rule.** `vendors.effort_refusal` gives the one message ("<vendor> takes
effort ...") for push (`bad_effort`), `task new --effort` and a session's start (`bad_args`).

**V11. Trust goes through a neutral `trust_store`.** The interface takes the place where the
CLI keeps its trusted directories, resolved by the adapter; Claude's is `~/.claude.json`, as
before.

**V12. `doctor` looks for every known CLI and runs only one this install uses.** Each known
vendor's CLI is looked up on `PATH` (found, path); only an available vendor's `--version` is
run, with the scrubbed environment and a 3 s timeout. `cluster upgrade`'s polls pass
`--no-vendors` (falling back without it for a commit from before the flag).

**V13. The registry is a name-to-adapter table; `codex` is known but not registered.**
`vendors.KNOWN` names every vendor the design knows; `vendors.REGISTERED` the ones this install can
run. A known name without an adapter is refused as `unknown_vendor` with "not available yet", so a
client learns it is a phase not landed rather than a typo.

**V14. Teardown never needs the adapter to exist.** Stop, remove, untrust, the retry of an
abandoned row, cleanup and the supervisor's lead replacement use `vendors.for_teardown`, which
returns None instead of raising: nothing of a vendor this install cannot run is running here, so
the step is skipped and the row still ends. A start or resume of such a row loses it
(`unknown_vendor`) instead of raising out of reconcile.

**V15. The supervisor reads the roster of every vendor this install runs, once per tick.** With
Claude only, that is the same single `claude agents` call as before.

## The guards

The PreToolUse guard (`guards.py`, `hook_shell.py`, `hook.py`) and the session pre-push hook.
These hold for every vendor; nothing in them names one but Claude.

**V16. Shell syntax only zsh reads is refused (`zsh_syntax`), in shell source only.** Claude Code
runs Bash tool calls in zsh on macOS, and the guard reads them as POSIX sh: a parameter flag
(`${(e)...}`), `$[...]`, `=prog`, a glob qualifier, `=(...)`, `>!`, zsh-only builtins, an
assignment to a zsh special parameter or `set -o` with a zsh option would run what the guard did
not read. The check runs in the shell lexer on what the shell expands, an unquoted here-document's
body included. It never runs on a quoted here-document or on `-c`/`-e` interpreter code, which zsh
hands over untouched (a Python regex `$[0-9]`, a JS template `${(a+1)}`). A `(` that starts a
command after reserved words only (`if (`, `while (`, `until (`, `! (`, `time (`, `{ (`, after
`then`, `do`, `else`, `elif`) is a subshell, as both shells read it.

**V17. git's and gh's verb must be a literal word.** `git $x`, `git p*`, `git {push,x}`, an
expansion among git's options and an expansion before gh's command are refused (`git_unreadable`,
`gh_unreadable`): the guard decides by the verb and cannot read one the shell makes up. For gh,
both the group and its action are checked (`gh pr $x`, `gh pr m*`), and `gh api`'s method and a
glob in its path too. An unquoted brace expansion (`{a,b}`, `{1..3}`) in any of gh's words or in
git's subcommand is refused outright, with no per-variant expansion; only a placeholder with
neither a comma nor `..` (gh's own `{owner}`, `{repo}`, `{branch}`) stays allowed. A leading `~`
counts; the `=~` of a `[[ ]]` does not.

**V18. Paths are decided where they really are.** The working directory, a `cd` (`-P` physical),
a `git -C` and every target are resolved through links and read back in the names the rules use
(`/private/tmp` is `/tmp`), then checked both as named and as they really are: a link never turns
a guarded place into an allowed name, and a link to another task's tree is that tree. `$TMPDIR` is
a write area only when it is the user's own private directory (no link, the user's, writable by no
one else) outside the session's places and the cluster home. A temporary root never covers the
cluster home: one made under `/tmp` (Linux) keeps its trees apart. The test suite keeps pytest's
temp root out of `/tmp` on Linux, so the tests see the same split as on macOS.

**V19. A recursive reader that follows links has every link under its roots read by its real
path.** `grep -R`, `rg -L`, `find -L`, `ls -RL`, `du -L`, `tar -h`, `cp -L`, `rsync -L`, `zip`,
`scp -r`: a link in the tree to the transcripts or a login is refused. Such a reader with a glob
in a root is refused (`path_unreadable`: name the root explicitly). Any recursive reader whose
root, or a glob root's literal prefix, is at, above or under the transcripts, a login dir or a
vendor dir is refused, each side as named and by its real path; a glob whose leading components
match one of them names it, whatever follows. The walk skips only the real git directory of the session's own places and
of its cluster's clone, so a `.git` planted anywhere else is walked like any directory, all within
the entry budget. `ls -R` is a recursive reader.

**V20. The logins are a fixed list.** `~/.config/gh`, `~/.ssh`, `~/.git-credentials`, `~/.netrc`,
git's `credentials`, each Claude dir's `.credentials.json`, a `.env` in a Claude dir and any
`mcp-oauth-tokens.json`, read by any tool, also through a link.

**V21. Case folding and NFC only where a match refuses.** macOS volumes take `.Claude` for
`.claude`, so guarded names, program names, the transcripts, the logins and the cluster home are
compared folded. The session's own tree and its write area are compared exactly: folding there
would let `~/.PROBECH/clusters/<id>/wt/<task>/x` or `.../wt/<TASK>/x` count as the session's own.

**V22. Only `claude` is a guarded child CLI, and only where it runs.** It is refused as a program,
behind a wrapper or a runner (`env`, `timeout`, `xargs`, `uv run`, `npx`), by its looked-up path
(`$(which claude)`), and as a word anywhere in text the guard cannot parse (interpreter code, an
unparsed line). A data program's argument is a word, as on main: `grep -r claude src`, `rg
claude`, `git log --grep=claude`. pytest has no rule of its own and is judged as on main (`pytest
-k claude` stays refused, as a later `claude` word behind an unknown program): a pytest-specific
allowance was tried and dropped, as each closed form of it opened another hole. `agy` is a
guarded child program under the same rule (`agy_child`): command position, wrappers and
runners, unparsed code (also by a path ending in `/agy`), not plain arguments of a parsed
command. `codex` is not a guarded name in this phase.

**V23. Checks have budgets; the hook has a hard deadline of 8 s.** One call's checks have a time
limit and a count of links resolved and directory entries walked; the mention scan has a size.
Over any of them the call is refused (`over_budget`). A watchdog thread, not SIGALRM, holds the
hook's deadline (`guards.HOOK_DEADLINE_S`): it writes the refusal and exits 2 even when the
decision is stuck in a system call no signal interrupts (a hung network mount).

**V24. A task worktree pushes only its own branch.** The session pre-push hook takes the task from
the worktree's own git dir by real path (`<clone>/.git/worktrees/<task>`) and lets it push only
`work/<cluster>/<task>` or a reopened `<task>-r<n>`. The clone itself keeps the `work/<cluster>/*`
rule.

## agy

**V25. agy sessions run on agy's own long-lived mode, `agy acp`, held by one thin process per
session.** agy has no daemon and ACP is stdio, so something must hold each session's stdin and
stdout. The holder (`cluster agy-holder`) does only that. It runs one `agy acp`, turns inbox files
into prompts, answers permission requests, writes the transcript and ends turns. It does not host
several sessions, restart agy, snapshot process trees or read `ps`. Liveness is the flock on the
session's lock file, held by the holder for its whole life. When a holder dies, the next resume
starts a new one, which loads the conversation (`session/load`).

**V26. Two gates, the same guard in both.** The hook answers `deny` or `force_ask`, never allow.
`force_ask` makes agy send a permission request for the call, and the holder answers it with the
guard's decision in-process, allowing only an explicit allow. agy fails open when the hook fails,
so the permission request is the gate that holds. For the tools that do not ask without the hook
(in-workspace reads, web search and the other non-shell tools), a per-turn check pauses the order
when a call ran without the holder's allow or without a hook entry
(`agy_unguarded_tool_call`, `agy_hook_missing`). That check is after the fact; vendors.md 4.2
lists what is fail-closed and what is not.

**V27. No `--sandbox`.** Under ACP on agy 1.5.27, `--sandbox` refuses shell writes into the
session's own tree. This held with the tree given as `/var` or `/private/var`, with `--add-dir` for
the tree, the clone's `.git` and the store, with `additionalDirectories` and
`_meta.additionalRoots` on `session/new`, with `trustedWorkspaces` and with `write_file(..)` allow
rules. A worker could not commit (`index.lock` in the clone's `.git/worktrees`). Only `$TMPDIR` was
writable, and the sandbox log showed `workspaceDirs=[]`. Read confinement therefore rests on the
guard and on the ask rules, which make reads outside the workspace ask even when the hook fails.

**V28. The cluster owns agy's whole configuration dir.** Each session's `--gemini-dir` is in its
session directory, outside every tree. It holds the hook and the permission rules, and nothing of
the user's `~/.gemini` (the login comes from the keyring). The guard refuses every read and write
of these dirs and of `~/.gemini` (`vendor_dir`), and writes under agy's in-tree customization roots
(`vendor_config`). A tree that already has one of those roots is refused at start
(`vendor_files_in_tree`), so agy never loads hooks, MCP servers or agents from a tree. There is no
tamper check: nothing the session can write is ever loaded as configuration.

**V29. A version the self-test has not passed blocks turns.** agy updates itself (the cluster
disables that for its own runs, but the user's agy updates). The self-test runs the gates through
the real `agy acp` once per version, two small model turns, and caches the verdict in the cluster
home. A version that failed, or whose self-test could not run, blocks turns (`agy_unverified`)
rather than warning: a release that stopped loading the hook would otherwise run unguarded.
`verified_version` is the version the facts were checked on. It is shown, not enforced; the
self-test is the gate.

**V30. A lead on agy ends its turns and is woken; it never waits in the background.** agy runs no
background command, and a lead looping on `cluster wait` would spend a turn per poll. The role
prompt gets a short note for agy. The supervisor wakes an idle agy lead with waiting items at once
(`background_wait` False), and a resume of a live idle agy session only adds to its inbox
(`live_resume` True), so a wake does not restart agy.

**V31. Usage is per turn, in Claude's transcript shape.** agy answers each prompt with that
prompt's usage. The holder sums one turn's answers into one assistant entry with Claude's usage
fields, so `transcript.usage` and telemetry read agy sessions unchanged. agy's `outputTokens`
already includes thought tokens and its `inputTokens` excludes cached reads, matching Claude's
fields. The transcript is kept when the session directory is removed.
