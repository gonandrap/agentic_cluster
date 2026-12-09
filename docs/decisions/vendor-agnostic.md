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

## agy

**V16. agy sessions run on agy's own long-lived mode, `agy acp`, held by one thin process per
session.** agy has no daemon and ACP is stdio, so something must hold each session's stdin and
stdout. The holder (`cluster agy-holder`) does only that. It runs one `agy acp`, turns inbox files
into prompts, answers permission requests, writes the transcript and ends turns. It does not host
several sessions, restart agy, snapshot process trees or read `ps`. Liveness is the flock on the
session's lock file, held by the holder for its whole life. When a holder dies, the next resume
starts a new one, which loads the conversation (`session/load`).

**V17. Two gates, the same guard in both.** The hook answers `deny` or `force_ask`, never allow.
`force_ask` makes agy send a permission request for the call, and the holder answers it with the
guard's decision in-process, allowing only an explicit allow. agy fails open when the hook fails,
so the permission request is the gate that holds. For the tools that do not ask without the hook
(in-workspace reads, web search and the other non-shell tools), a per-turn check pauses the order
when a call ran without the holder's allow or without a hook entry
(`agy_unguarded_tool_call`, `agy_hook_missing`). That check is after the fact; vendors.md 4.2
lists what is fail-closed and what is not.

**V18. No `--sandbox`.** Under ACP on agy 1.5.27, `--sandbox` refuses shell writes into the
session's own tree. This held with the tree given as `/var` or `/private/var`, with `--add-dir` for
the tree, the clone's `.git` and the store, with `additionalDirectories` and
`_meta.additionalRoots` on `session/new`, with `trustedWorkspaces` and with `write_file(..)` allow
rules. A worker could not commit (`index.lock` in the clone's `.git/worktrees`). Only `$TMPDIR` was
writable, and the sandbox log showed `workspaceDirs=[]`. Read confinement therefore rests on the
guard and on the ask rules, which make reads outside the workspace ask even when the hook fails.
**V19. The cluster owns agy's whole configuration dir.** Each session's `--gemini-dir` is in its
session directory, outside every tree. It holds the hook and the permission rules, and nothing of
the user's `~/.gemini` (the login comes from the keyring). The guard refuses every read and write
of these dirs and of `~/.gemini` (`vendor_dir`), and writes under agy's in-tree customization roots
(`vendor_config`). A tree that already has one of those roots is refused at start
(`vendor_files_in_tree`), so agy never loads hooks, MCP servers or agents from a tree. There is no
tamper check: nothing the session can write is ever loaded as configuration.

**V20. A version the self-test has not passed blocks turns.** agy updates itself (the cluster
disables that for its own runs, but the user's agy updates). The self-test runs the gates through
the real `agy acp` once per version, two small model turns, and caches the verdict in the cluster
home. A version that failed, or whose self-test could not run, blocks turns (`agy_unverified`)
rather than warning: a release that stopped loading the hook would otherwise run unguarded.
`verified_version` is the version the facts were checked on. It is shown, not enforced; the
self-test is the gate.

**V21. A lead on agy ends its turns and is woken; it never waits in the background.** agy runs no
background command, and a lead looping on `cluster wait` would spend a turn per poll. The role
prompt gets a short note for agy. The supervisor wakes an idle agy lead with waiting items at once
(`background_wait` False), and a resume of a live idle agy session only adds to its inbox
(`live_resume` True), so a wake does not restart agy.

**V22. Usage is per turn, in Claude's transcript shape.** agy answers each prompt with that
prompt's usage. The holder sums one turn's answers into one assistant entry with Claude's usage
fields, so `transcript.usage` and telemetry read agy sessions unchanged. agy's `outputTokens`
already includes thought tokens and its `inputTokens` excludes cached reads, matching Claude's
fields. The transcript is kept when the session directory is removed.
