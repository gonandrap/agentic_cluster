# Probe: long `cluster` commands and Claude Code's permission check

Date: 2026-12-31. Claude Code `2.1.358` on macOS, in a live lead session. Deny rules in force
included `Bash(jarvis:*)` and `Bash(gh pr merge:*)`. Each probe was a `cluster complete --summary`
whose text had a `##` in the middle of a line, which the verb itself always refuses (`bad_args`):
reaching that refusal proves the call passed the permission check, and nothing was applied.

| Command length | A line inside the quotes starts with `jarvis` | Result |
|---|---|---|
| about 130 characters | yes | passed the permission check, reached the verb |
| about 10,400 characters | no | passed the permission check, reached the verb |
| about 10,400 characters | yes (one line; the text otherwise the same) | refused, only `Permission to use Bash with command ... has been denied`; the verb never ran |

## Reading

**Observed:** neither the length alone nor a denied word alone is refused; both together are.

**Inferred, not observed:** past a limit near 10,000 characters Claude Code no longer parses the
quoting of a command, and matches the deny patterns against each line of the text.

**Not measured:** the exact limit. Summaries of 9,570 and 9,630 characters were accepted on
earlier orders.

A here-document or here-string does not help: its body is part of the same Bash command.

## Consequence

Three orders stalled 12 to 24 hours with a lead that could not complete. So:

- The guard refuses a Claude session's `cluster` command over 9,000 characters
  (`guards.MAX_CLUSTER_COMMAND`, rule `cluster_too_long`) and names the way out.
- `cluster draft '<part>'` takes a long text in short commands, and `--draft` hands it to the verb
  (docs/design.md 2.2).

## Where to look

- The deny rules the cluster itself gives a session: `harness.compose` writes them to
  `$CLUSTER_HOME/clusters/<cluster id>/settings/<session id>.json` (`permissions.deny`). A rule
  that is not in that file came from another settings source of the machine.
- The length of a past refused command: the hook stores each `cluster` command it allows in
  `verb_calls` before Claude Code's permission check runs, so the row is there though the verb
  never ran (`consumed_at` stays null):

  ```sql
  SELECT session_id, length(command), created_at FROM verb_calls
   WHERE consumed_at IS NULL ORDER BY created_at DESC;
  ```

  A command the guard refused has no row; its `guard_refused` event carries the rule.
