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
option existed hashes as it did, and naming the default is the same push as leaving it out. The
per-role values (`--role-model`, `--role-effort`) follow the same rule: in `args_hash` only when
given, so a push without them hashes as it did before they existed.

**V4. The effort is checked at push against the order's vendor (`bad_effort`).** Before, a bad
effort was accepted at push and failed later at composition. `task new --effort` and a session's
start check against the order's vendor too, with their existing `bad_args`. A per-role value
(`--role-model`, `--role-effort`) is checked at push the same way: its effort with
`effort_refusal` (`bad_effort`), its model with the vendor's `check_model` (`bad_args`), so an
order that would not start is refused before it is held.

## The store

**V5. Schema version 2 adds `orders.vendor` and `sessions.vendor`, `TEXT NOT NULL DEFAULT
'claude'`.** Added by `ALTER TABLE`, so a version-1 store migrates in place and every old row is
Claude's. A fresh store runs both migrations and ends with the same shape. A session copies its
order's vendor at insert. Readers of a store that may not be migrated (the UI opens it read-only)
treat a missing column as `claude`.

**V6. `sessions.claude_session_id` keeps its name.** Renaming a column costs a table rebuild and
touches every reader; it holds the CLI's own session id.

**V7. A schema bump is rolled back by `cluster upgrade` only when asked for and with a copy.**
The new code migrates the store on its first open, and the previous code refuses a newer store.
The store is copied with SQLite's backup API before the new code starts. A commit that raises
the schema runs only with `--wait-quiet` or `--allow-schema-change`. With either flag and the
copy present, when the store's schema went up and the verify then fails, the rollback switches
back to the previous code and then restores the copy (`restored`); what the new code wrote since
its start (sessions spawned, merges, pushes) is lost, and the report says so. Without either flag
or without the copy, the rollback is refused (`schema_moved`): the new code stays installed and
running, with the commands to go back by hand.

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

**V13. The registry is a name-to-adapter table; `codex` and `agy` are known but not registered.**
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
runs Bash tool calls in zsh on macOS, and the guard reads them as POSIX sh, so whatever zsh
would read differently is refused:
- a parameter flag (`${(e)...}`), `$[...]`, a glob qualifier, `=(...)`, `>!` and the zsh-only
  builtins (`setopt`, `emulate`, `zmodload`...);
- `=prog` at the start of a word, and at the start of an assignment value or of one of its
  `:` elements (`G==git`, `X=a:=git`, `export H==ls`, `a=(=git)`): zsh puts a program's path
  there;
- `~name`: anything but `~`, `~/...`, `~+` and `~-`. That covers another user's home, a zsh
  named directory (`d=~/.claude; cat ~d/...`), a directory stack entry (`~+1`) and `~$x`.
- a write to a zsh special parameter (`functions`, `aliases`, `options`, `fpath`, `ZDOTDIR`...),
  whichever builtin makes it. One reading of "the parameter this word sets" (`name`,
  `name[key]`, each with `=`, `+=` or neither) serves the prefix assignment, the typeset family
  (`typeset`, `declare`, `local`, `export`, `readonly`, `integer`, `float`, a `-n` target, a
  `-T` tie), `read`, `getopts`, `printf -v`, `print -v` and a `for` variable. A name the
  guard cannot read (`export $(grep -v '^#' .env | xargs)`) is not refused: it is data from
  a file or the environment, as a sourced file is, which the guard never reads.
- `set` with anything but the letters `e`, `u`, `x`, `v` (a cluster such as `-euT` included):
  zsh reads every other letter as an option of its own (`-T` makes `cd d` enter `$d`). Also
  `set -o name` / `-oname` with a name bash lacks, and an argument the guard cannot read
  before `--` (zsh does not split `$x`, so its value can be one option word).

The check runs in the shell lexer on what the shell expands, an unquoted here-document's body
included (`\$[` there is a literal `$[`). It never runs on a quoted here-document or on
`-c`/`-e` interpreter code, which zsh hands over untouched (a Python regex `$[0-9]`, a JS
template `${(a+1)}`). A `(` that starts a command after reserved words only (`if (`, `while (`,
`until (`, `! (`, `time (`, `{ (`, after `then`, `do`, `else`, `elif`) is a subshell, as both
shells read it.

An arithmetic body (`$(( ))`, `(( ))` as a command, `for (( ; ; ))`) is not shell source: no
glob, paren or word check runs on it (`$(( 3*(1+2) ))`). Only what runs in it is read: each
`$(...)`, backquote and `${...}` holding one is judged as a command, and a zsh `$` form
(`$[...]`, `${(e)...}`) is refused. A body that cannot be arithmetic (two operands side by side,
`;` outside a `for`, a quote: `$((git push))`) may run as a command in bash and zsh, so it is
read as shell source, as before.

A here-document the text never closes is refused (`heredoc_unclosed`): its terminator line
differs (`EOF x`, `  EOF` after `<<-`, which strips tabs only) or is missing, or the line ends
right after `<<EOF`. bash and zsh read its body to the end of the text and run the line, so a
mention scan of the unparsed text (what such a line got before) let a write through to a target
it could not read (`cat > ${X:-.claude}/settings.json <<EOF ... EOF x`). The delimiter gets
quote removal only (no parameter, command or tilde expansion; `$'...'`, `$"..."` and
substitutions in it are refused as `zsh_syntax`), `<<-` strips leading tabs on body lines as
fed to a nested command, and a terminator split or prefixed across `\<newline>` in an unquoted
body (or a tab at `\<newline>` under `<<-`) is refused (`zsh_syntax`), where bash, zsh and
dash diverge. `$'...'` octal escapes mask to 8 bits and raw hex/octal bytes `0` or `>= 0x80`
become unknown (`OPAQUE`). This is the same at any depth (`bash -c '...'`). A here-string
(`<<<`) is not a here-document.

**V17. git's and gh's verb must be a literal word.** `git $x`, `git p*`, an expansion among git's
options and an expansion before gh's command are refused (`git_unreadable`, `gh_unreadable`): the
guard decides by the verb and cannot read one the shell makes up. For gh, both the group and its
action are checked (`gh pr $x`, `gh pr m*`), and `gh api`'s method and a glob in its path too.
A leading `~` counts; the `=~` of a `[[ ]]` does not. These checks are for the real git and gh.
When the program word itself is unreadable (`$EDITOR *.txt`, `$PY x.py --out=$OUT`), the guard
reads the arguments as git's and as gh's to find a push or a merge, and that guess is judged as on
main. `[[ ... ]]` is a test and a `for`/`select` list is a list of words: neither has a program,
and their substitutions are checked as commands.

**V18. A brace expansion is judged only where the guard makes it exactly.** Whether a word
holds one is read from its source as the shell quotes it, in one pass: an unquoted `{` with an
unquoted `,` or `..` before its `}` (`{a,b}`, `{1..3}`). Only an unescaped, unquoted `$` right
before a `{` opens a parameter (`${x,,}` is none, `\${a,b}` is one: bash and zsh print `$a $b`).
What is inside `$(...)`, `$((...))` or backquotes is a command of its own, checked on its own.
A quoted or escaped brace or comma, gh's own `{owner}`, awk's `'{print $1}'` and find's `{}` are
none. As defense in depth, a word with an unquoted, unescaped `{` that is neither a brace
expansion nor proven literal is refused (`path_unreadable`). Proven literal, as checked in bash
3.2 and `zsh -f`: a `{` with no unquoted `}` after it (`{a,b`), and a group with no `,` and no
`..` anywhere in its source, quoted or not (`{}`, `{a}`, `{owner}`). So `{a','b}` is refused
though both shells print `{a,b}`. Emulating the shell
where it cannot be done exactly is where guard and shell disagree. The guard expands a brace
only from plain source: no quote, escape, `$` or backquote, balanced braces nested at most 8
deep. It handles `,` lists and `a..b` sequences of numbers or letters, reads a group with
neither as literal, and makes at most 1,024 words. A step (`{1..5..2}`) or zero padding
(`{01..03}`) is refused: bash 3.2 leaves them literal and zsh makes them. `~` is read in each word
after the brace step, as bash and zsh do (`{~/x,y}` is `$HOME/x` and `y`). `~name`, `~+` and
`~-` there are not read. A brace it cannot make exactly is never judged by an approximation.
Then:
- In the program word, and in any word a wrapper or runner takes for a program, a brace is
  refused (`program_unreadable`). In what a shell `-c`, `eval` or `env -S` runs, it is refused
  too (`generated_code`).
- Every word is read as a path in each word its brace makes, for any program. So
  `cat {~/.claude/.credentials.json,x}` and `grep -h . {~/.ssh/id_ed25519,/dev/null}` are
  refused (`credentials`). A word whose brace the guard cannot make exactly is refused for any
  program (`path_unreadable`): `cat {~/.ssh/id_ed25519,"x,y"}`, `cat {$HOME/x,y}`,
  `cp f {a\,b}`, `cat {x{a,b}`. A printer's too (`echo {a..e..2}`): its output can feed a
  reader (`cat $(echo {...})`, `| xargs cat`).
- A brace in a redirection target is refused: zsh writes to every word it makes (multios), and
  bash refuses the redirection.
- A path-only program's operands (`cp`, `mv`, `mkdir`, `touch`, `rm`, `ls`, `cat`, `head`...)
  are replaced by the words the brace makes, and each is judged as if written plainly: option,
  read and write alike (`rm {-rf,/}` is `rm -rf /`).
- Elsewhere a brace word is a word the guard cannot read, as `$x` is. Its text keeps only the
  literal part before the first `{` (`--no-{verify,x}` is `--no-` and something unknown).
  Every check that needs a readable word then applies: git's and gh's verbs, push refs
  (`push_unreadable`), `security`'s command, option words. Refusing checks also try every
  word the brace makes (`--no-{verify,x}` is `no_verify`). Such a word gets its `$x` form's
  verdict: `git add src/{a,b}.py` is allowed, as `git add $x` is on main, and its paths are
  judged as above.

An array's elements are judged as path words where the array is assigned, and the array is
never followed after that. This covers `a=(...)`, `a+=(...)`, the same after `declare`,
`typeset`, `local`, `export` or `readonly`, and `set -A a ...`. Each element is read as an
argument word (`~`, known variables, quotes, globs, braces made exactly or refused). An element
that reaches a guarded place refuses the line with that place's rule:
`a=(~/.ssh/id_ed25519)` is `credentials`. At every use the name stays unknown, as a scalar's
unknown value is. So `a=($(cat list)); cat $a` is as unknown as `x=$(cat list); cat $x`. The
word of an assigning expansion (`${x:=word}`, `${x=word}`, `${a[1]:=word}`, `${x::=word}`)
is judged the same way, wherever it sits. One scan of the whole line finds every one: in
quotes, a here-document, a here-string, `$((...))`, another expansion's word, an assignment, a
redirection, `[[ ]]` or a case pattern, and in a line the guard cannot parse. A word it cannot
read is refused (`path_unreadable`). The scan does not know quotes, so `'${x:=~/.ssh/x}'`
in single quotes is judged too.

**V19. Paths are decided where they really are.** The working directory, a `cd` (`-P` physical),
a `git -C` and every target are resolved through links and read back in the names the rules use
(`/private/tmp` is `/tmp`), then checked both as named and as they really are: a link never turns
a guarded place into an allowed name, and a link to another task's tree is that tree. The guarded
places are also compared by their own real paths, for refusing only, so a home reached through a
link keeps its guards. A write target is also judged with only its parent resolved, plus its last
name, whatever the name as written gives: `mv`, `ln -sf` and `rm` act on the last component
itself. So with `/tmp/o -> ~` and `~/.bashrc -> /tmp/t`, `mv /tmp/a /tmp/o/.bashrc` is the home's
`.bashrc` (`write_outside`), not the temp file it points to; the same through `<worktree>/o -> ~`
or a write glob or expansion after a link (`<area>/[o]/.bashrc`, `<area>/**/.bashrc`,
`<area>/o/${X:-.zshrc}`). `$TMPDIR` is a write area only when it is the user's own private
directory (no link, the user's, writable by no one else) outside the session's places and the
cluster home. A temporary root never covers the cluster home: one made under `/tmp` (Linux) keeps
its trees apart. The test suite keeps pytest's temp root out of `/tmp` on Linux, so the tests see
the same split as on macOS.

An expansion that can reach any place, `$HOME` included, without the guard seeing where is refused
(`path_unreadable`). That covers:
- `${NAME<op>...}`: `${HOME%/}`, `${HOME:+$HOME}`, `${x:-y}`, `${a[1]}`, `${!x}`;
- `~+` and `~-`, which follow every `cd`, `pushd` and `popd` on the line;
- an array's value;
- any name the line sets to a value the guard cannot see.

A name counts as set unseen when it is assigned a word the guard cannot read (`x=$(...)`,
`x=$y`, `x=${HOME%/}`, `export x=...`, `for x in $(...)`). It also counts when the line can set
it in a way the lexer does not follow. That means the name appears where a name can be set (a
whole word, before `=`, `+=` or `[`, or in `${x:=` / `${x=`) more often than the line's plain
assignments and `for x in` explain it. `read x`, `printf -v x`, `print -v x`, `mapfile x`,
`getopts o x`, `eval x=...`, `: ${x:=...}`, `let x`, `((x=1))`, `wait -p x`, `coproc x` and a
mention in a quoted string all count. Only a quoted word that a printer prints (`echo`,
`printf` without `-v`, `print` without `-v`/`-z`/`-s`) is skipped (`n=5; echo "n jobs"; seq
$n`): any other quoted string may be run in this shell (`trap 'x=~' EXIT`). Such a name is unseen on the whole line, before its assignment too,
because a loop runs it again. `env X=1 cmd` sets nothing in the shell. `X=1 cmd` may (POSIX
keeps it on a special builtin: `x=~ :`): a name given another value this way is unseen from
there on.

The lexer never holds a wrong value: what it cannot hold exactly is unseen.
- An append (`x+=v`), an element (`a[1]=v`) and a typeset-family word with any option
  (`declare -i`, `-u`, `-l`, zsh's `-Z`...) make the name unseen.
- A name set more than once, or in a way whose order the lexer does not follow (a branch, a
  subshell, a pipeline, a function body), and a `for` variable, is judged in one of two ways:
  - When every value it can hold on the line is known and plain (no `/`, `~`, expansion, glob or
    leading `.`), the line is judged once more for each value, substituted as an exact value:
    `for f in ssh x; do cat ~/.$f/id_ed25519; done` is judged as `cat ~/.ssh/id_ed25519` (refused)
    and as `cat ~/.x/id_ed25519`, and every one must pass. This is an added check: the line is
    also judged with the name unknown, as on main. At most 24 values a name and 32 combinations a
    line (`MAX_CHOICES`, `MAX_COMBINATIONS`).
  - Otherwise (a value that is not plain or not known, or past either cap) it is unknown as a
    whole word and unseen at a part of a word (`$x/.ssh`).
- Positional parameters (`$0`...`$9`, `${10}`, `$@`, `$*`) are always unseen: `set --`,
  `shift`, a function call, `getopts` and `sh -c 'body' x` set them, and the guard follows none.
- Names a command sets without `NAME=` are always unseen: `BASH_REMATCH`, `MATCH`, `match`,
  `mbegin`/`mend`, `REPLY`/`reply`, `OPTARG`, `argv`.
- After `source`, `.`, `eval`, `trap`, `fc`, `bind`, `complete`, `compctl`, `shopt`, `setopt`,
  `unsetopt`, `emulate`, `enable`, `builtin`, `command`, `alias`, a nameref (`declare -n`, `typeset -n`, `local -n`), an `IFS` change or a
  program word the guard cannot read, every name on the line is unseen.
- A substitution starts from the names its line holds: exactly (`x=~; y=$(cat $x/.ssh/k)` is
  refused as credentials), or unseen. It is judged a second time this way only when the line
  holds a name main's seeds do not: with none, the second pass would equal the first.
- A body another shell or `eval` runs (`sh -c`, `bash -c`, `zsh -c`, `eval`, `find -exec sh -c`,
  printed code) is judged as on main, and again with every name the enclosing lines set, export
  or prefix-assign unseen, unless the body sets it itself (`x=~ sh -c 'cat $x/.ssh/k'` is
  refused).

These words are refused in the arguments of any program but a printer that cannot assign, and in
any redirection target, on every command form (a group, a subshell, a loop, `if`, `case`, a
function body, `$(< ...)`, a command of assignments only). The printers are `echo`, `printf`,
`print`, `:`, `true` and `false`. A printer is exempt only on a line whose output goes nowhere:
no pipe, no `exec`, and no output redirection or fd duplication on any command of the line
(groups, subshells and loops included) other than to `/dev/null`, a standard stream, `>&2` or
`2>&1`, not inside a substitution (`cat $(echo ${HOME%/})/.ssh/k`), and on no line that defines
a function (`f() { echo ...; }; cat $(f)`). A here-string's words, and a here-document's given to
`xargs` or `parallel`, are judged as paths, as a piped word is (`xargs cat <<< ~/.ssh/k`). `test`,
`[` and `[[` are no printers. An unseen word is allowed in them only in shapes read exactly:
- `test` and `[`: an unseen value may itself be an operator or change the argument count, so
  only `-z "<w>"`, `-n "<w>"` and `"<w>" <op> <w>` with `=`, `==` or `!=`, optionally after
  `!`. Each unseen word must be one double-quoted word, and every other word seen.
- `[[`: its operators are syntax, so an unseen word is only an operand. Allowed when every
  operator is `-z`, `-n`, `=`, `==`, `!=`, `&&`, `||`, `!` or a parenthesis; `=~`, `<`, `>`,
  the file operators and the arithmetic ones are refused.

No other operator is on either list: a test with an unseen operand and a number comparison
(`[ "$n" -gt 0 ]` after `n=$(...)`, `[[ ${a:-} -eq 0 ]]`) is refused, as it was before this
allowance.

So `[ -z "${CI:-}" ]` and `[[ -n ${VIRTUAL_ENV:-} ]]` are allowed, and `test ${HOME%/}/.ssh/k -nt
x`, `[ -z ${CI:-} ]`, `[ "$a" "$b" "$c" ]` and `test -d "${OUT:-build}"` are refused
(`${OUT:-build}` is the unseen form this PR refuses in any argument, and `-d` a file operator).

Not covered: arithmetic evaluation of a value that is not a number runs any command substitution in
it, in bash. Main, f41a347 and this PR all allow `x='a[$(cmd)]'; (( x ))`, `(( $x ))` and
`$(( x ))` with `x=$(...)`, `[[ $x -eq 0 ]]` with a session-set `x`, `declare -i n=$x`, `a[$x]=1`,
`${a[$x]}`, `${v:$x}`, `declare -n r=x; echo $r`, and `unset`, `read` or `printf -v` of `'a[$x]'`.
This is open on main, not a regression of this PR. This PR (like f41a347) refuses an unseen word in
a test (`[[ $x -eq 0 ]]`, `[ "$x" -eq 0 ]`, `[[ -v a[$x] ]]` with `x=$(...)`), in `let "x=$y"`, and
an indirection `${!x}`. A rule for the rest is work in progress on the branch `guard-arith-wip` and
is not in this PR.

A printer
can assign with `printf -v` / `print -v` (an option cluster too), an unreadable first argument,
or an assigning expansion (`${x:=y}`, `${x=y}`, `$((x=1))`). `print -z` / `-s` are refused as
zsh. So `cat ${HOME%/}/.ssh/id_ed25519`, `a=(~/.ssh/id_ed25519); cat $a` and
`printf -v x %s ${HOME%/}/.ssh/id_ed25519; cat $x` are refused. `echo ${x:-default}` and
`: "${FOO:?missing}"` stay allowed. `cd ~-` is refused while `cd -` is allowed: `~-` is an
unseen word wherever it appears, and `cd -` is a directory change the guard cannot read.

A plain `$x` or `$(...)` whose value is unknown stays as on main when nothing on the line sets
it: allowed as a read, refused as a write target on a line naming a guarded place. The same holds
for relative paths and `$PWD` after a directory change the guard cannot read (`cd $x`). Refusing
those reads too was measured on 17,017 Bash commands from local transcripts: 876 (5.1%) read
through such a word. That choice is open.

**V20. A recursive reader that follows links has every link under its roots read by its real
path.** The readers known to follow are:
- `grep -R`/`-S` (BSD grep's `-S`, macOS's default) and the same in `egrep`, `fgrep`, `rgrep`
  and `ugrep`;
- `rg -L`, `ag -f`, `fd -L`, `find -L`/`-follow`, `ls -RL`, `du -L`, `tree -l`, `cpio -L`,
  `pax -L`;
- `tar -h`/`-L`, `bsdtar -h`/`-L` and `gtar -h`, including tar's dashless bundled first word
  (`tar chf o.tar d`);
- `cp -L`, `rsync -L`/`-k`, and any of the `--follow`/`--dereference`/`--copy-links` words;
- `zip` and `scp -r` always, and `7z`/`7za`/`7zr` unless `-snl`.

A link in the tree to the transcripts or a login is refused. A program not known as such a reader
is not walked: it is taken to read only the paths it is given, and those are checked as paths.
A reader that does not follow links is never walked either: it cannot leave its tree through a
link.

The walk takes one `scandir` per directory and no `stat` per entry: about 0.05 s for 25,000
entries and 0.5 s for 200,000 on a warm macOS disk. It may visit 1,000,000 entries within the
5 s check deadline; past either limit the call is refused (`over_budget`), with the advice to read
without following (`grep -r`, `rg` without `-L`, `cp -R`, `rsync -a` without `-L`) or to
exclude big directories. grep's own `--exclude-dir` directories are not entered, since grep does
not enter them either; links are checked whatever their name. The walk skips only the real git
directory of the session's own places and of its cluster's clone, so a `.git` planted anywhere
else is walked like any directory. `ls -R` is a recursive reader. A following reader with a glob
in a root is refused (`path_unreadable`: name the root explicitly). Any recursive reader is
refused when a glob root can match a directory above the transcripts or a login.

**V21. The logins are a fixed list, and a glob is read by what it can match.** The logins are
`~/.config/gh`, `~/.ssh`, `~/.git-credentials`, `~/.netrc`, git's `credentials`, each Claude
dir's `.credentials.json`, a `.env`/`.env.*` in a Claude dir and any `mcp-oauth-tokens.json`.
They are guarded when read by any tool, also through a link.

A glob is checked in two ways:
- **By pattern**, against the transcripts and the fixed logins, as written and with its literal
  prefix resolved through links. Under a Claude dir, any glob whose last part can match a
  dotfile counts as a login. zsh's `**` and `***` count as any number of directories.
- **By what it matches on disk now**, listed as the shell does and paid from the walk budget.
  Each match is read by its real path, which is also how an `mcp-oauth-tokens.json` anywhere is
  found.

The concrete probes stay as a second net.

On macOS, Claude Code keeps its login in the Keychain. `security` is a guarded program, in command
position and behind wrappers and runners. Its commands that print a secret or the keychain
(`find-generic-password`, `find-internet-password`, `dump-keychain`, `export`) are refused
(`credentials`). So are its interactive mode (`-i`, `-p`), which reads commands from stdin, and a
command word that is not a plain word. Those names are also refused in text the guard cannot
parse.

**V22. Case folding and NFC only where a match refuses.** macOS volumes take `.Claude` for
`.claude`, so guarded names, program names, the transcripts, the logins and the cluster home are
compared folded. The session's own tree and its write area are compared exactly: folding there
would let `~/.PROBECH/clusters/<id>/wt/<task>/x` or `.../wt/<TASK>/x` count as the session's own.

**V23. `claude` and `agy` are the guarded child CLIs, and only where they run.** It is refused as a program,
behind a wrapper or a runner (`env`, `timeout`, `xargs`, `uv run`, `npx`), by its looked-up path
(`$(which claude)`), and as a word anywhere in text the guard cannot parse (interpreter code, an
unparsed line). A data program's argument is a word, as on main: `grep -r claude src`, `rg
claude`, `git log --grep=claude`. pytest has no rule of its own and is judged as on main (`pytest
-k claude` stays refused, as a later `claude` word behind an unknown program): a pytest-specific
allowance was tried and dropped, as each closed form of it opened another hole. `agy` is a
guarded child program (`agy_child`), closed: a program word named `agy` by any path, and a
path-qualified `agy` argument, are refused whether or not agy is installed, whatever the line
does to PATH. A bare `agy` argument of an unknown program is a word only where
`VendorFacts.text_args` says (`pytest -k agy`, `make agy`), installed or not; behind a runner
it is run (`uv run pytest -k agy` is refused, V34). Unparsed code is the one rule that depends
on agy being installed. `codex` is not a guarded name in this phase.

**V34. agy's tree rules apply only where agy can run; dirs and logins always.** `agy_child` in
unparsed code and `vendor_config` need agy installed (`harness.cli_installed`), or an agy
session. Without agy, `agy` names nothing that can start an unharnessed session, and a root in
a tree is loaded by nothing, so refusing them only blocks ordinary work (`pytest -k agy`, a
package named `_agent`). `agy_child` for a parsed line is not one of them: it is closed,
installed or not (V23), with its cost (`nice agy`, `uv run pytest -k agy`). The trees stay safe if agy is installed later: the holder checks
every tree for a root at start, before each prompt, after each tool call's result and at
each turn's end, and pauses the order (`vendor_files_in_tree`). `~/.gemini`, the agy state
and agy's logins hold a user's credentials whether or not agy is installed, so `vendor_dir`
and `credentials` stay unconditional. `vendor_config` is the holder's own declaration
(`agy.LOADED_ROOTS`, at a tree's top level only) and never refuses a removal: deleting a root
is how its pause is cleared.

Both rules fail closed. An unknown program's bare `agy` is run unless `VendorFacts.text_args`
names the position as text, installed or not: a list of the programs that run their arguments
could never be whole (`nice`, `sudo`, `xargs`, `uv run`, ...), and a line can make a CLI the
install switch did not see run (`PATH=/x nice agy`, `hash -p`). A writer with a target that may be a directory has each source judged at
`<target>/<its name>`. Where the guard cannot judge a route at all (an archive, a checkout),
the holder's check after each tool call is the control, and the guard refuses the obvious
forms only. The cost: `python3 -c 'print("agy")'` is refused where agy is installed;
`nice agy` everywhere; and so is a runner's or task tool's `agy`, in every session, installed
or not: `uv run pytest -k 'agy and not slow'`, `uvx pytest -k agy`, `tox -e agy`, `just agy`.
No runner is named as text, since a runner runs its argument (`uv run agy`). The way around is
`pytest -k agy` directly, or a keyword that is not the vendor's name. Installed means `harness.cli_installed` (the hook's PATH or the install dirs), one
function. The skill roots other vendors own (`.claude/skills`, ...) are refused to agy sessions
only; a repository that tracks one is refused by the agy holder instead.

**V24. Checks have budgets; the hook has a hard deadline of 8 s.** One call's checks have a time
limit (5 s) and a count of links resolved and directory entries listed (V20); the mention scan
has a size. Over any of them the call is refused (`over_budget`). A watchdog thread, not SIGALRM,
holds the hook's deadline (`guards.HOOK_DEADLINE_S`): it writes the refusal and exits 2 even when
the decision is stuck in a system call no signal interrupts (a hung network mount, an automount
listed by a glob such as `/*/*`).

The upgrade swap hold (#67: the hook command waits, at most 15 s, while `upgrade.swap` is present)
is a shell prefix that runs before the hook process starts. The watchdog starts inside
`hook.main`, so the hold never counts against the deadline. A call held longer than 8 s is
decided normally once the new package is in place. The hold does not lift the deadline either:
the guard's own run still has its full 8 s. The watchdog's refusal exits 2, which the
allow-exit protocol (`CLUSTER_HOOK_ALLOW_EXIT`) reads as a refusal.

**V25. A task worktree pushes only its own branch.** The session pre-push hook takes the task from
the worktree's real path (`git rev-parse --show-toplevel`, then `pwd -P`: `<clusters>/<id>/wt/
<task>`). It does not use the name of git's admin dir, which gets a number (`t-abc1`) when a stale
one of that name is left. The git dir must still be one of the clone's worktrees. The task's tree
may push only `work/<cluster>/<task>` or a reopened `<task>-r<n>`. The clone itself keeps the
`work/<cluster>/*` rule.

**V35. A session signals only processes it started, and attaches to none.** A CLI fails open
when its hook process dies by a signal: agy lets the call run on a hook error or timeout. Claude
Code blocks only on exit 2. The cluster's PreToolUse wrapper turns a killed hook into exit 2.
But a kill of the wrapper shell itself (`pkill -f 'cluster hook'` matches its command line)
leaves no exit 2, and Claude Code documents any other end as a non-blocking error. So:
- `pkill`, `killall`, `killall5`, `xkill`, `skill`, `snice` and `fuser -k` are refused whatever
  their arguments: a pattern or a name cannot be judged (`signal_sender`). So are `dbus-send`
  and `gdbus`: a bus message can stop a unit.
- `kill` is allowed only for a job (`%1`, `%+`, `%name`), `$!`, or a literal pid this session
  started. That pid must be a descendant of the session's CLI process. The CLI is the first
  ancestor of the hook process that is neither a shell nor the hook's interpreter. All the pids
  of one `kill` are judged on one process snapshot, and the check stops at the first pid outside
  the session. The snapshot comes from `ps -ww` run by an absolute path (`/bin/ps`, else
  `/usr/bin/ps`), never from the hook's PATH: the hook runs in the session's tree, and a planted
  `ps` could make any pid look like the session's. `-ww` keeps procps from cutting the command
  line at `$COLUMNS`. The pid must also not be one of the hook's own ancestors, nor a hook run
  of any vendor (`cluster hook`, `cluster agy-hook`, any `cluster <name>-hook` on its command
  line: the vendor facts carry no hook command, so the verb's shape is matched). When the CLI
  process cannot be found, a literal pid is refused. Refused too: `0`, `1`, a negative pid,
  `$PPID`, `$$`, any word the guard cannot read, and targets from stdin
  (`pgrep x | xargs kill`).
- `systemctl`, `launchctl`, `loginctl`, `busctl`, `tmux` and `screen` are allowed only when
  their first argument is a subcommand that reads, from a fixed set, never a pattern:
  - `systemctl`: `status`, `show`, `cat`, `show-environment`, `--version`, and from its man page
    every `is-*` verb (`is-active`, `is-enabled`, `is-failed`, `is-system-running`) and every
    `list-*` verb (`list-units`, `list-unit-files`, `list-timers`, `list-dependencies`,
    `list-jobs`, `list-sockets`, `list-automounts`, `list-paths`, `list-machines`). Only
    `--user`, `--system` and `--no-pager` may come before it: they take no value, so they cannot
    shift the subcommand.
  - `launchctl`: `list`, `print`, `print-disabled`, `blame`, `version`, `help`.
  - `loginctl`: `list-sessions`, `session-status`, `show-session`, `list-users`, `user-status`,
    `show-user`, `list-seats`, `seat-status`, `show-seat`, `--version`.
  - `busctl`: `list`, `status`, `tree`, `introspect`, `get-property`, `--version`.
  - `tmux`: `ls`, `list-sessions`, `list-windows`, `list-panes`, `list-clients`,
    `has-session`, as the first word (no global option before it: `-f file`, `-c cmd`, `-S`/`-L`
    another server). After it: no format (`-F`; `#(...)` runs a command, nested in `#{...}` too)
    and no word ending in `;` (tmux's next command: `tmux ls \; kill-server`). `screen`: `-ls`,
    `-list`, `-v`, with no other option.

  After a read subcommand nothing more is judged (`status stop` asks about a unit). Any other
  subcommand may stop, restart or signal a service (the supervisor may run as one), kill a
  user's processes, or type into or run a command in another session's pane
  (`tmux send-keys`, `tmux new 'cmd'`, `screen -X stuff`). `tmux new` is refused whatever it
  runs: a session it starts outlives the tool call and can type into another pane. The cost is
  small: 4 of 24,104 real commands run `tmux` or `screen`, and 1 of them is newly refused.
- Debuggers, injectors, attach tools and kernel tracers are refused outright
  (`process_attach`), by any path or wrapper, from one list (`_ATTACH_ALWAYS`) and the
  debugger families (`_ATTACH_FAMILY`: any `*-gdb`, `gdb-*`, `*-lldb`, `lldb-*`, `pdb3`,
  `pdb3.12`, `ipdb3`, `pudb3`, so `rust-gdb`, `rust-lldb`, `arm-none-eabi-gdb`, `gdb-15`,
  `lldb-18`, plus `gdbtui` and `ggdb`), and a Python debugger module's file run as the script
  (`python3 .../pdb.py`, `bdb.py`, `ipdb.py`, `pudb.py`, `debugpy`, `pydevd`, `pyrasite`,
  `frida_tools`). The script word is found by the same exact option reader as `-m`
  (`python3 -bW ignore .../pdb.py` is refused, an unknown option is `program_unreadable`; after
  `--` the next word is the script; a lone `-` runs the program from stdin, which the guard
  does not parse, by design); the
  words after it are its own arguments, and a tree file named after another tool (`./gdb.py`)
  is the session's own code, so `python3 x.py pdb.py` and `python3 gdb.py` are allowed:
  `gdb` and its front ends and server (`gdbserver`, `cgdb`, `ddd`, `pwndbg`, `gef`, `udb`),
  `lldb` and its servers (`lldb-server`, `lldb-dap`, `debugserver`), `rr`, `dlv`,
  `radare2`/`r2`, `frida` and its tools, `jdb` and the JVM attach tools (`jcmd`, `jstack`,
  `jmap`, `jinfo`, `jhsdb`), `pyrasite`, `memray`, `reptyr`, `gcore`, `py-spy`, `austin`,
  `dtrace`, `bpftrace`, `perf`, `sample` and `spindump`. Also `node inspect`, and as
  `python -m` every name of that list (`-` read as `_`: `-m py_spy`) and the debuggers that
  are modules only (`pdb`, `bdb`, `ipdb`, `pudb`, `debugpy`, `pydevd`, `frida_tools`).
  `-m` is read exactly as CPython 3.12 reads it (`-mpdb`, `-Im pdb`, after `-W`/`-X` values;
  `-c`, a script, `-` or `--` ends the options), from the options its `python3 --help-all`
  lists (a test compares). Exact or refused: an option outside that table, a letter of a short
  group outside it, an option word the guard cannot read, and any PyPy option (no table) are
  refused (`program_unreadable`). A module that runs another module, program or code (`runpy`,
  `cProfile`, `profile`, `trace`, `timeit`, `coverage`, `kernprof`, `IPython`, `code`, `pipx`,
  `uv`) has every later word judged, with no parser for each: a refused module name (`-mpdb`,
  `--module=pdb` too), code by the unparsed-code rule, a word the guard cannot read, then a
  guarded program name. `python -m pytest --pdb` stays allowed. It gives nothing a test file
  does not already give: pytest runs the project's own code (tests, `conftest.py`, `-p`
  plugins, `--pdbcls`), and the session can write that code and feed pdb its own stdin
  (`< cmds`). Code in files the session writes and then runs is not judged by the command guard
  (see "Not covered"). Any program's later word that is a package spec is judged as the tool it
  names (`pnpx memray@1`, `poetry run Py_Spy`; after a launcher `--from=memray` too): the leading name, casefolded,
  `_` and `.` read as `-`. After a launcher (`uv`, `uvx`, `pipx`, `npx`, `bunx`, `bun`, `pnpm`,
  `npm`, `yarn`) every word is read for its leading name, and a spec with no plain name (a
  URL, VCS, `npm:`/`github:`/`file:` form, an npm alias, a tarball) is refused. A scoped npm
  name is read by the name after the scope (`@types/node` is `node`, `@x/gdb` is `gdb`).
  The same reading now applies to
  `python -m cluster` and `python -m jarvis` (`python -Im cluster`, `python -mcluster` were
  allowed on main). `inspect` is node's first word that is not an option; with an option before
  it, `inspect` anywhere later is refused. Each attaches to a running process or runs commands from a
  command language the guard cannot see. `gdb` and `lldb` read commands from any stdin (an
  enclosing redirection: `{ lldb x; } < c`, `exec < c`, a loop's `done < c`) and from init files
  under `$HOME` or `$XDG_CONFIG_HOME`; their `shell` and `platform shell` then run anything.
  `dtrace` runs commands with `-c` and `system()`, `bpftrace` with `system()`, and `perf script`
  runs scripts. In code the guard cannot parse, every name of the list and of the families is
  refused as a whole word (`x.gdb(1)` too: an over-refusal, harmless), and so are `remote_exec`
  (Python 3.14's `sys.remote_exec`), `_debugProcess` (node) and `ptrace`. The generic names
  `sample`, `perf`, `rr` and `gef` count only inside a quoted string (a string prefix allowed:
  `f"rr replay"`), at its start, after a path (`"/usr/bin/sample 1"`) or after a space or
  separator (`"x; sample 1"`). So `random.sample(...)` and `console.log(perf)` stay allowed.
- `strace`, `ltrace` and `dtruss` keep a plain form, `<tool> <program> [plain words]`, and the
  program is judged as a command (`strace pkill x` is refused). None of them reads commands:
  `strace` and `dtruss` read no init file, and `ltrace`'s config (`-F`, `~/.ltrace.conf`)
  declares prototypes only. Each of these refuses them: an option word (`-p`, `-e inject`,
  `-F`); an unreadable word; an all-digit word (a pid); an input redirection or here-document; a
  pipe on the line; no argument at all.
- In code the guard cannot parse (`python -c`, `sh -c` it cannot read, a piped heredoc), the
  whole words `kill`, `killpg`, `pkill`, `killall`, `killall5`, `xkill`, `skill` and `snice` are
  refused, whatever follows. A call shape is too easy to respell
  (`subprocess.run(["kill", ...])`, `kill -- -1`). In a command the guard parses, the word as a
  plain argument stays allowed (`grep -r kill src`, `git commit -m "kill the flaky test"`).
- The hook itself runs `git` (the touched paths after a call) only from an absolute PATH
  directory no session writes: not the write area, the cluster home or a temporary root.

This rule hardens the obvious spellings; it is not a boundary. Not covered:
- code in files the session writes and then runs: script files (`sh /tmp/k.sh`,
  `python3 k.py`, a file an interpreter reads on stdin), test files, `conftest.py` and
  plugins (`pytest`, `pytest --pdb < cmds`). The command guard does not judge it, and nothing
  else in the guard does either. If such code kills the hook process, the result is the
  Claude Code residual named above: a killed wrapper is a non-blocking error;
- packages a launcher fetches and runs (`uvx`, `npx`, `pipx run`...): a package named
  anything can attach or signal. The name check stops only the direct, named use;
- `make` and other build tools running recipes;
- `at`, `batch` and `crontab`;
- `os.kill`, `signal` or `psutil` APIs in a script file, and `os.system` with a computed string;
- `npx kill-port`;
- `osascript` quitting an app;
- `launchctl` through another program;
- `node --inspect` and its kin, which open a debugger port on the session's own program;
- `ctypes` calls of ptrace under another name, and other attach APIs reached without the
  words above.

The boundary is structural. For agy, the holder cancels the turn at the first tool call that
lacks its hook entry, and gate 2 still asks for shell and writes with the hook dead. For Claude
Code, a killed wrapper is the open issue named above.

## agy

**V26. agy sessions run on agy's own long-lived mode, `agy acp`, held by one thin process per
session.** agy has no daemon and ACP is stdio, so something must hold each session's stdin and
stdout. The holder (`cluster agy-holder`) does only that. It runs one `agy acp`, turns inbox files
into prompts, answers permission requests, writes the transcript, ends turns and cancels a
silent one (V35). It does not host several sessions, restart agy or snapshot process trees;
it reads `ps` only for the start time of the one agy it recorded. Liveness is the flock on the
session's lock file, held by the holder and never passed to agy: agy hands the fds it
inherits to its tools, which could then hold or release the lock. A holder that died may leave
its agy running; the next holder ends that agy's process group (recorded with its leader's
start time) before it starts one, so one gemini dir never has two agy. When a holder dies, the
next resume starts a new one, which loads the conversation (`session/load`).

**V27. Two gates, the same guard in both.** The hook answers `deny` or `force_ask`, never allow.
`force_ask` makes agy send a permission request for the call, and the holder answers it with the
guard's decision in-process, allowing only an explicit allow. agy fails open when the hook fails,
so the permission request is the gate that holds. The hook is kept from failing open by timing
out: its `/bin/sh` wrapper has its own deadline, counted from its own start, under agy's hook
timeout, and denies when the deadline passes. A slow Python start cannot use up agy's 30 s
before the guard's 8 s deadline even starts. A call the wrapper denied by itself is recorded as
the hook's deny (`hooks.denied/`, taken into `hooks.log`), so it does not pause the order. For the tools that do not ask without the hook
(in-workspace reads, web search and the other non-shell tools), a per-turn check pauses the order
when a call ran without the holder's allow or without the hook's `force_ask` entry
(`agy_unguarded_tool_call`, `agy_hook_missing`). An allow holds for one turn, one call id and
one tool. A call counts as stopped by a gate only when agy also reports it did not run, in
agy's own words for that gate, never by its status alone. The check runs on each call as its
result arrives, so agy is killed after the first unguarded call rather than at the turn's
end; vendors.md 4.2 lists what is fail-closed and what is not.

**V28. Usage is per turn, in Claude's transcript shape.** agy answers each prompt with that
prompt's usage. The holder sums one turn's answers into one assistant entry with Claude's usage
fields, so `transcript.usage` and telemetry read agy sessions unchanged. agy's `outputTokens`
already includes thought tokens and its `inputTokens` excludes cached reads, matching Claude's
fields. A turn cut short (a failure, a pause, a stop) still writes its entry, with the usage
agy reported before it ended; none reported, no entry. Only agy's answers are read: the running
prompt of an agy that was killed is lost, never estimated (vendors.md 4.3). The transcript is
kept when the session directory is removed.

**V29. One failure path, first failure wins, the pause is separate.** Every exit path of the
holder (a turn's end, a call as it arrives, a late call, a malformed request, a root or a
config file that changed, agy's exit, an error, a stop) records its failure through one
function that never replaces an earlier failure, then kills agy's process group, then pauses
the order. The pause is retried; one that still fails is left in `state.json` for the
supervisor, and never rewrites the recorded failure. A verdict is therefore never lost to the
order of events (a stop during the turn's end, a busy store, agy exiting mid-turn).

**V30. No `--sandbox`.** Under ACP on agy 1.5.27, `--sandbox` refuses shell writes into the
session's own tree. This held with the tree given as `/var` or `/private/var`, with `--add-dir` for
the tree, the clone's `.git` and the store, with `additionalDirectories` and
`_meta.additionalRoots` on `session/new`, with `trustedWorkspaces` and with `write_file(..)` allow
rules. A worker could not commit (`index.lock` in the clone's `.git/worktrees`). Only `$TMPDIR` was
writable, and the sandbox log showed `workspaceDirs=[]`. Read confinement therefore rests on the
guard and on the ask rules, which make reads outside the workspace ask even when the hook fails.

**V31. The cluster owns agy's whole configuration dir, and no session reaches any vendor's.**
Each session's `--gemini-dir` is in its session directory under the cluster home, outside every
tree. It holds the hook and the permission rules, and nothing of the user's `~/.gemini` (the
login comes from the keyring). Each adapter declares its directories, its in-tree configuration
roots, its login files and its configuration dirs (Claude: `~/.claude` and the configured
config dir), and every session gets the union, whatever its own vendor. The supervisor's
guard inputs (`CLAUDE_CONFIG_DIR`, `CLUSTER_CONFIG_DIR`, `GH_CONFIG_DIR`, `XDG_CONFIG_HOME`)
are read once, from its environment, when it composes a session, and ride in every vendor's
session identity, never in what a hook inherits: a Claude
session in the same cluster cannot read `~/.gemini`, nor plant `.agents/` where agy is
installed (`vendor_config`, V34); where it is not, the agy holder's own check finds a root
before agy loads it. The agy state lives in the cluster home so that no new guarded root is needed beside it. A
tree that already has a customization root is refused at start, and the holder checks again
before every prompt and at every turn's end (a checkout or merge brings files no hook sees). A
repository that tracks one cannot run on agy; there is no allowance. AGENTS.md and GEMINI.md
are instructions, as CLAUDE.md is for Claude, and are not refused. There is no tamper check:
nothing a session can write is ever loaded as configuration.

**V36. An agy session may Read its own saved tool output, and nothing else under the agy
state.** agy cuts a long tool result short and saves the whole of it in the session's own
gemini dir (`.../brain/<conversation>/.system_generated/steps/<N>/output.txt`); `vendor_dir`
refused the model's `read_file` of it, so a worker never saw the full output of a large
command and re-ran it in slices. Two ways were weighed, in this order. (A) Stop agy cutting, or
make it cut later: agy has no setting, flag or variable for it (vendors.md 4.4), so this is not
possible; it would also put every large output whole into the context. (B), taken: one exact
allowance (`guards.own_output`, declared as data in `VendorFacts.saved_output`): Read only,
of exactly that file, under the session's own state dir as its identity names it, by its exact
spelling, with no link below the cluster home and one hard link (vendors.md 4.5 lists the
conditions and what stays refused). It exposes nothing new: the file is the output of a call
both gates allowed, whose preview the model already got. No session can write into the state
dir; code the guard cannot read could swap in a link between the check and the read, and such
code can read that link's target itself. A shell read of the file (`cat`, `sed -n`) stays
refused: the guard would have to parse the path out of every reader, and `read_file` pages it.

**V32. A version the self-test has not passed pauses the order.** agy updates itself (the
cluster disables that for its own runs, but the user's agy updates). The self-test runs the gates
through the real `agy acp`, three small model turns: hook on, cancel and load, then hook off to
prove gate 2 alone declines. It runs once per agy version and guard hash, outside any session's
start (the supervisor starts it in the background and the order waits), and keeps the verdict in
the cluster home, which no session can write. A version that failed, or whose `initialize`
reports another version than the verdict's, pauses the order (`agy_unverified`) rather than
warning: a release that stopped loading the hook would otherwise run unguarded. A run that
says nothing about the gates (an error, a timeout, a model that did not follow the prompt) is
inconclusive: kept apart from a failure, so one flaky model turn never blocks a version for 15
minutes; the order waits and the run is retried after 5, with nothing started before then. A
hook deny that agy ignored (it asked permission for the denied call) is a failure, not a model
that did not follow the prompt: gate 1 is broken whatever gate 2 did. Three inconclusive runs in
a row count as a failure and pause the order (`agy_unverified`): a cause that does not clear (no
login, no quota) must not leave an order waiting for good. A running order whose verdict goes
missing (a guard change, an agy update) is paused by its next session start, where the holder
reads the verdict (`agy_unverified`); the supervisor, which alone starts the self-test, turns
that pause into one it lifts (`agy_verifying`) while the verdict is to come, starts the test,
and resumes the order on a pass. The holder stays as it is: it is guard code (a change would be
another guard hash), and its pause stops every session of the order: no session starts on that
guard before a pass.
`verified_version` is the version the facts were checked on. It is shown, not enforced; the
self-test is the gate.

**V33. A lead on agy ends its turns and is woken; it never waits in the background.** agy runs no
background command, and a lead looping on `cluster wait` would spend a turn per poll. The role
prompt gets a short note for agy. The supervisor wakes an idle agy lead with waiting items after
`lead_wake_floor_s` (30 s; `background_wait` False), not after `lead_unread_s`. A wake that left
the same items unread (the lead's digest cursor did not move) doubles that wait, up to
`lead_unread_s`; reading them starts over. So a lead that ignores its items costs a turn per
30 s, 60 s, 120 s, ... instead of one per tick. A resume of a live idle agy session only adds to
its inbox (`live_resume` True), so a wake does not restart agy.

**V35. A silent turn is cancelled through ACP and continued; only an agy that ignores the cancel
is ended.** agy's model request has no deadline, and agy offers none to set. A network drop
left a turn `busy` for 2 hours with nothing on the ACP stream, and the stall nudge, being mail,
only queued into that turn. The holder watches each turn: a prompt pending and no progress from
agy (text, a thought, a plan, a tool call, a permission request; never `usage_update` or a
prompt's answer, which agy sends with its request hung) for `turn_silence_s` (default 10 min) is
a silent turn; with a tool call of the turn not ended, for `turn_tool_silence_s` (60 min). It
sends `session/cancel` first, which agy answers at once even with its request hung (probe, agy
1.5.28) and which keeps the conversation, then records the recovery (the event waits at most
2 s for the store), and on agy's `cancelled` prompts the session to continue. Each recovery
of the same silence doubles the limit up to 60 min; agy's progress resets it. agy that does not
answer the cancel in `turn_cancel_wait_s` (30 s) is ended (`agy_unresponsive`), and the
supervisor resumes the session as after any agy exit.

Why cancel-and-continue and not a restart, nor waiting for the network: a cancel is agy's own
mechanism and costs only the model request in flight, so a session that would recover by
itself (as the hung one did, 2 minutes after the network came back) loses nothing it would
have kept. A restart while the network is down risks the new holder's start (`session/load`,
under `SETUP_TIMEOUT_S`) and a respawn of the role's few; it is kept for an agy that no longer
answers the protocol. Waiting while the network is known to be down needs a network probe of
the holder's own, and the supervisor's `queue_error` fetch failures are another host's view:
the backoff bounds the cost of an outage instead (one cancel per hour). A continue sent while
the network is still down does not make it worse: agy keeps it pending and answers once the
network is back, and never answers it with an error (probe), so no recovery pauses the order.
A tool call not ended gets the hour, not the 10 minutes: agy runs a call past 10 s in the
background and the model waits on it in silence (142 s for a 150 s `sleep`, probe), so a long
build or test run is never taken for a hang; the cost is that a hang during such a call, or a
call announced and never run, is caught at the hour.
