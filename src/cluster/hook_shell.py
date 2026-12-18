# cluster hook protocol 1
"""A small POSIX-shell lexer for the PreToolUse guard (design 3.7)

It does what the guard needs and no more: split a Bash tool command into simple commands at
`;`, `&`, `&&`, `||`, `|`, `|&`, newlines, `(`, `)`; dequote words (single, double and `$'...'`
quotes, backslashes, line continuations); collect redirections and here-documents; and hand
back every nested command string (`$(...)`, backticks, `<(...)`, `>(...)`) for the guard to
check in turn. `shlex` alone does not see command substitutions or redirections, so this is a
character-level lexer with the same quoting rules.

Expansions are resolved only where the value is known: `~`, and `$NAME` / `${NAME}` for the
variables the caller passes plus any `NAME=value` assigned earlier in the same command line.
Everything else (`$1`, `${x:-y}`, `$(...)`, arithmetic, an unknown variable) leaves OPAQUE in
the word, so the guard can tell "this word is not what it looks like" from a literal.
Unbalanced quotes or parentheses raise ParseError; the guard then falls back to a mention scan.

zsh (the shell Codex and Claude Code run on macOS) reads some text differently from bash in ways
that run code or name a program: parameter flags `${(e)...}`, `${~x}`, `${=x}`, `$~x`, nested
`${${x}}`, `$[...]`, `=prog` at a word's start, a glob qualifier or `=(...)` (a `(` that
continues a word, or opens one inside a command's words), and the `>!` redirection. These
raise ZshSyntax, which the guard refuses (`zsh_syntax`) whatever the vendor: agents write
plain POSIX sh. A bash array assignment `x=(a b)` makes `x` unknown.
"""

import dataclasses
import math
import re
from collections import Counter
from dataclasses import dataclass, field

#: Stands in a word for an expansion whose value the lexer cannot know
OPAQUE = "\x00"
#: Follows OPAQUE for an expansion that can reach any place, `$HOME` included, unseen:
#: `${NAME<op>...}` (`${HOME%/}`, `${HOME:+$HOME}`), `~+`/`~-`, an array's value and any
#: variable assigned one of these. The guard refuses it in a program's arguments
HIDDEN_MARK = "\x01"
HIDDEN = OPAQUE + HIDDEN_MARK
#: The use of a name the line sets more than once, each time to a value the guard judged (or a
#: loop variable over judged words): as a whole word it is one of them, unknown which (OPAQUE);
#: as part of a word (`$x/.ssh`) it is unseen (HIDDEN)
CANDIDATE = OPAQUE + "\x03"
_TYPESET_WORDS = frozenset({"export", "declare", "typeset", "local", "readonly", "integer",
                            "float"})

_OPERATORS = ("&&", "||", ";;", "|&", "&>>", "&>", ">>", ">|", ">&", "<<<", "<<-", "<<", "<>",
              "<&", "<(", ">(", ";", "&", "|", "(", ")", "<", ">")
_SEPARATORS = frozenset({"&&", "||", ";;", "|&", ";", "&", "|", "(", ")", "\n"})
#: Redirections whose target is written to
WRITE_REDIRECTS = frozenset({">", ">>", ">|", "&>", "&>>", "<>"})
_REDIRECTS = WRITE_REDIRECTS | {"<", "<<<", ">&", "<&"}
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_ASSIGNMENT = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)\+?=(.*)", re.S)
#: The start of an array assignment, `NAME=(` / `NAME+=(`
_ARRAY = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)\+?=")
#: A word so far that ends where an assignment value, or one of its `:` elements, starts
_VALUE_ELEMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\[[^\]]*\])?\+?=(?:.*:)?", re.S)
#: What may follow a `~` that names the home directory
_TILDE_END = frozenset({"", "/", " ", "\t", "\n", ";", "&", "|", ")", ":", "<", ">"})
#: In an array's body: an element that starts with zsh's `=prog` or a `~name`
_ARRAY_ZSH = re.compile(r"(?:^|[\s(:])(?:=[\w./(-]|~(?![/\s:)]|$|[+-](?:[/\s:)]|$)))")
_ANSI = {"n": "\n", "t": "\t", "r": "\r", "a": "\a", "b": "\b", "e": "\x1b", "E": "\x1b",
         "f": "\f", "v": "\v", "\\": "\\", "'": "'", '"': '"', "?": "?"}
MAX_NESTED = 64


class ParseError(ValueError):
    """A command line the lexer cannot split with confidence"""


class UnclosedHeredoc(ParseError):
    """A here-document the text never closes: bash and zsh read its body to the end of the
    text and run the line (a terminator line that differs, `EOF x`, or none at all). Refused,
    never a mention scan"""


class ZshSyntax(ParseError):
    """A construct zsh reads differently from POSIX sh, in a way that can run code or name a
    program (module docstring): refused, never a mention scan"""


_INT = re.compile(r"-?[0-9]+")
#: Commands that assign no name their words hold (an attributed name in them is no setter;
#: `let`, `[[` and the tests check their names as arithmetic; `for` / `select` are read)
_NO_ASSIGN = frozenset({"let", "[[", "test", "[", "for", "select", "unset", "echo", ":",
                        "true", "false"})
#: bash and zsh builtins and keywords that may assign a name their words hold, or run code
#: that does (`eval`, `trap`, `emulate -c`, `sched`); an external program cannot
_ASSIGNING_BUILTINS = frozenset({
    "read", "mapfile", "readarray", "printf", "print", "getopts", "wait", "eval", "source",
    ".", "trap", "set", "fc", "compgen", "complete", "bind", "enable", "coproc", "alias",
    "vared", "zparseopts", "sysread", "sysopen", "zstat", "stat", "strftime", "zformat",
    "zregexparse", "zle", "compadd", "compset", "zstyle", "zmodload", "emulate", "sched",
    "autoload", "functions", "getln", "ztcp", "zsocket", "zselect", "zpty", "zsystem",
    "pcre_match", "zcurses", "zgetattr", "private", "repeat", "caller",
    "shift", "popd", "pushd", "dirs", "hash", "ulimit", "umask", "zcompile", "zargs"})


#: Words that run code the guard does not read in this shell: on a line with an arithmetic
#: name, refused (`source /dev/stdin <<< 'y=$x'`, `eval "$(cat f)"`)
_RUNS_CODE = frozenset({"source", ".", "eval", "trap", "emulate", "sched", "fc", "bind",
                        "coproc", "zargs", "zpty", "autoload"})
#: Names builtins write without naming them: `read` / `select` REPLY (zsh `read -A` reply),
#: `getopts` OPTARG and OPTIND, `mapfile` / `readarray` MAPFILE
_IMPLICIT_TARGETS = frozenset({"REPLY", "reply", "OPTARG", "OPTIND", "MAPFILE"})


def _defined_functions(src: str) -> set[str]:
    """The function names a line defines (`f() {...}`, `function f {...}`): a call may assign"""
    return set(re.findall(r"(?:^|[\s;&|(])(?:function\s+)?([\w.:-]+)\s*\(\s*\)", src)) | set(
        re.findall(r"(?:^|[\s;&|(])function\s+([\w.:-]+)", src))


#: The `${x@op}` transforms that run nothing (`@P` expands a prompt: it runs `$(...)`)
_SAFE_TRANSFORMS = frozenset({"@Q", "@U", "@u", "@L", "@a", "@K", "@k", "@E", "@A"})
#: The `[[` operators that evaluate their operands as arithmetic in bash
_ARITH_TESTS = frozenset({"-eq", "-ne", "-lt", "-le", "-gt", "-ge"})
#: What an arithmetic body may hold once its substitutions are taken out; two operands side by
#: side (`git push`) are no arithmetic, and a shell may then run the body as a command
_ARITH = re.compile(r"[\w\s+\-*/%<>=!&|^~?:,()\[\].#$@]*")
_ARITH_SIDE = re.compile(r"[\w\].$@#]\s+[\w$@#]")
#: A name in an arithmetic body: not the digits of a number (`0x1f`, `16#ff`, `1.5`)
_ARITH_NAME = re.compile(r"(?<![0-9A-Za-z_#.])[A-Za-z_][A-Za-z0-9_]*")
#: After a name in arithmetic: a plain assignment (`x=1`), which writes it without reading it
_ARITH_WRITE = re.compile(r"\s*(?:\[[^]]*\]\s*)?=(?!=)")
#: After a name in arithmetic: an update (`x+=1`, `x++`), which reads and writes it
_ARITH_UPDATE = re.compile(r"\s*(?:\[[^]]*\]\s*)?(?:[-+*/%&|^]|<<|>>)=|\s*(?:\+\+|--)")
#: Names the shell itself keeps as integers: one the line never sets is a number
_SHELL_INTEGERS = frozenset({"RANDOM", "SRANDOM", "SECONDS", "EPOCHSECONDS", "LINENO", "PPID",
                             "UID", "EUID", "BASHPID", "BASH_ARGC"})
#: Options of a typeset-family word that make its names evaluate their values as arithmetic
#: (bash `-i`; zsh `-i`, `-E`, `-F`)
_ARITH_ATTRIBUTE = re.compile(r"[-+][A-Za-z]*[iEF][A-Za-z]*")
#: Builtin options that take a value (the next word, or the rest of the word); `a` (`read`)
#: and `v` (`printf`, `print`, `wait -p` aside) take a name
_NAME_OPTION_VALUES = {"read": "dinNptu", "mapfile": "dnOsuCc", "readarray": "dnOsuCc"}


#: Reserved words after which a `(` opens a subshell (`time` is one in bash and zsh)
_SUBSHELL_AFTER = frozenset({"if", "then", "else", "elif", "while", "until", "do", "!", "{",
                             "time"})

#: zsh's expansions that bash has not: flags, `~`/`=`/`^`/`+` forms, nested, `$[...]`
ZSH_DOLLAR = re.compile(r"\$\{[(~=^+$]|\$[~=^+][A-Za-z_{(]|\$\[")


@dataclass
class Word:
    text: str  # dequoted, known expansions applied, OPAQUE where unknown
    raw: str   # the source text of the word
    glob: bool = False  # an unquoted `*`, `?` or `[`: the shell expands it
    # an array assignment's elements (`a=(x y)`): each is judged as a path word, the name
    # itself stays unknown
    elements: tuple["Word", ...] = ()
    # the source text of the word's parts that expand (`$...` and backticks, unquoted or in
    # double quotes, never single-quoted or `$'...'` text or an escaped `$`); None for a word
    # the guard made itself: then `raw`, all of it, counts
    live: str | None = None

    @property
    def expanding(self) -> str:
        return self.raw if self.live is None else self.live

    @property
    def opaque(self) -> bool:
        return OPAQUE in self.text


@dataclass
class Redirect:
    op: str
    target: Word


@dataclass
class Command:
    """One simple command: its words, redirections and here-document bodies"""

    words: list[Word] = field(default_factory=list)
    redirects: list[Redirect] = field(default_factory=list)
    # each body as the command reads it: an unquoted delimiter's body after the shell's
    # backslash step (`\$` is `$`); its expansions stay as written
    heredocs: list[str] = field(default_factory=list)
    # the source text of each body that expands (an unquoted delimiter), escapes removed;
    # "" for a quoted delimiter's body, which expands nothing
    heredoc_live: list[str] = field(default_factory=list)
    # each body as written, whatever its delimiter
    heredoc_src: list[str] = field(default_factory=list)


@dataclass
class Parsed:
    commands: list[Command]
    nested: list[str]          # command strings inside substitutions, to check in turn
    separators: list[str]      # operators seen between commands, in order
    # what a substitution in the line starts from: the names the line holds exactly, and
    # the names it holds unseen
    names: dict[str, str] = field(default_factory=dict)
    hidden: frozenset[str] = frozenset()
    candidates: frozenset[str] = frozenset()
    # names the line sets several times, each to a known plain value: the values each can
    # hold, judged one at a time (`for f in a b`, `n=1; n=2`)
    choices: dict[str, tuple[str, ...]] = field(default_factory=dict)
    # every name the line sets, in any way: a body another shell or `eval` runs does not see
    # their values exactly
    sets: frozenset[str] = frozenset()
    # a name in an arithmetic context whose value may be no number (bash evaluates a value
    # as arithmetic, and runs any `$(...)` in it: `x='a[$(cmd)]'; (( x ))`), or None
    arith: str | None = None

    @property
    def simple(self) -> bool:
        """Exactly one command: no operator, substitution, redirection or here-document"""
        return (len(self.commands) == 1 and not self.nested
                and not [s for s in self.separators if s != "\n"]
                and not self.commands[0].redirects and not self.commands[0].heredocs)


def assignment(text: str) -> tuple[str, str] | None:
    """`NAME=value` as (name, value), else None"""
    m = _ASSIGNMENT.fullmatch(text)
    return (m.group(1), m.group(2)) if m else None


_LOOP = "\x02"  # the value of a `for` variable over readable words: one of them, not known
_RESERVED_LEAD = frozenset({"if", "then", "else", "elif", "do", "while", "until", "!", "{",
                            "time"})
_ASSIGN_NAME = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)(?:\[[^]]*\])?\+?=(.*)", re.S)


def prefix_assigns(words: list[Word]) -> list[str]:
    """Names set for one command only: `NAME=value` words before its program, and after `env`
    and its options; they leave the shell's variables as they were"""
    i = 0
    while i < len(words) and words[i].text in _RESERVED_LEAD:
        i += 1
    names = []
    while i < len(words) and assignment(words[i].text):
        names.append((assignment(words[i].text) or ("", ""))[0])
        i += 1
    if i == len(words):
        return []  # all assignments: `assigns` sets them in the shell
    if words[i].text == "env":
        i += 1
        while i < len(words) and (words[i].text.startswith("-") or assignment(words[i].text)):
            m = assignment(words[i].text)
            if m:
                names.append(m[0])
            i += 1
    return names


def assigns(words: list[Word]) -> list[tuple[str, str]]:
    """The names a simple command sets and the values it sets them to, in the two shapes the
    lexer follows: `NAME=value ...` alone or after a typeset-family word (`export`, `local`...),
    and `for NAME in words` (value `_LOOP`, or OPAQUE when a word is unreadable). Any other way
    to set a name (`read`, `printf -v`, `${x:=y}`, `mapfile`, `getopts`...) is found by
    `unseen_names` instead, and makes the name unseen for the whole line"""
    i = 0
    while i < len(words) and words[i].text in _RESERVED_LEAD:
        i += 1
    words = words[i:]
    if not words:
        return []
    if (words[0].text == "for" and len(words) >= 3 and words[2].text == "in"
            and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", words[1].text)):
        unreadable = any(OPAQUE in w.text for w in words[3:])
        return [(words[1].text, OPAQUE if unreadable else _LOOP)]
    if words[0].text in _TYPESET_WORDS:
        # an option (`-i`, `-a`, `-u`, `-l`, zsh's `-Z`/`-L`/`-R`...) changes what the value
        # becomes: every name of the command is unseen
        optioned = any(w.text.startswith(("-", "+")) for w in words[1:])
        return [(m.group(1), OPAQUE if optioned else _exact(w.text, m.group(2) or ""))
                for w in words[1:] if (m := _ASSIGN_NAME.fullmatch(w.text))]
    if all(assignment(w.text) for w in words):
        return [(a[0], _exact(w.text, a[1])) for w in words if (a := assignment(w.text))]
    return []


def _exact(text: str, value: str) -> str:
    """An assignment's value, or OPAQUE for an append (`x+=v`) or an element (`a[1]=v`): the
    name's value is then more than the word shows"""
    return OPAQUE if re.match(r"[A-Za-z_][A-Za-z0-9_]*(?:\[|\+=)", text) else value


class _Lexer:
    def __init__(self, src: str, variables: dict[str, str], untracked: frozenset[str],
                 hidden: frozenset[str] = frozenset(),
                 candidates: frozenset[str] = frozenset(),
                 fixed: dict[str, str] | None = None,
                 integers: frozenset[str] | None = None,
                 attributed: frozenset[str] = frozenset(),
                 line_names: frozenset[str] = frozenset()):
        self.s = src
        self.n = len(src)
        self.i = 0
        # a name `fixed` holds one of its values for the whole line: no assignment changes it
        self.fixed = fixed or {}
        self.vars = {k: v for k, v in variables.items() if k not in untracked} | self.fixed
        self.untracked = untracked
        # names whose value is unseen: assigned a word the lexer cannot read, or set in a way
        # it cannot follow (`unseen_names`); a use of one is HIDDEN
        self.hidden: set[str] = set(hidden) | _IMPLICIT
        self.ever_hidden: set[str] = set(hidden)
        self.candidates = candidates
        self.unseen: frozenset[str] = frozenset()
        self.assigned: Counter[str] = Counter()  # how often `assigns` saw each name set
        self.prefixed: Counter[str] = Counter()  # of those, for one command only
        self.steering: set[str] = set()  # names set to a value that can steer a path
        self.values: dict[str, list[str]] = {}  # every value each name is set to
        # names the line holds as numbers (`integer_names`), None in a first pass, which does
        # not know them yet; `line_names`: every name the line sets in a way the lexer follows
        self.integers = integers
        self.line_names = line_names
        # for `integer_names`: per name, whether each value `assigns` saw is an integer (a
        # literal, or exactly one `$((...))`); how often arithmetic writes it (always a
        # number); how often `${x:=<integer>}` sets it
        self.int_shapes: dict[str, list[bool]] = {}
        self.arith_sets: Counter[str] = Counter()
        self.int_defaults: Counter[str] = Counter()
        # names with an arithmetic attribute (`declare -i`, `integer`, zsh `float`): every
        # value given to one is evaluated as arithmetic
        self.attributed: set[str] = set(attributed)
        # inside `[[ ... ]]` across the commands the lexer splits it into (`&&`, `(`)
        self.dbracket = False
        # what an arithmetic context may run code from: a name whose value may be no number,
        # a substitution or positional operand, or a name argument the lexer cannot read
        self.arith: str | None = None
        self.starts: dict[int, int] = {}  # where each command word starts in the source
        self.commands: list[Command] = []
        self.nested: list[str] = []
        self.separators: list[str] = []
        self.cmd = Command()
        self.buf: list[str] = []
        self.started = False
        self.word_start = 0
        self.pending_redirect: str | None = None
        self.pending_heredoc: str | None = None   # "<<" or "<<-": the next word is a delimiter
        self.heredocs: list[tuple[str, bool, bool, Command]] = []  # delim, strip, expand, cmd
        self.quoted_in_word = False
        self.glob_in_word = False
        self.elements: list[Word] = []  # of the array assigned in the word being made
        self.live: list[str] = []  # the expanding parts of the word being made (`Word.live`)

    # -- words

    def add(self, text: str, quoted: bool = False) -> None:
        if not self.started:
            self.started = True
            self.word_start = self.i
        self.buf.append(text)
        self.quoted_in_word = self.quoted_in_word or quoted

    def value_element(self) -> bool:
        """At the start of an assignment value or of one of its `:`-separated elements
        (`X=`, `X+=`, `a[1]=`, `PATH=a:`): zsh applies `~` and `=` expansion there, in a
        prefix assignment as in a typeset-family argument"""
        return self.started and bool(_VALUE_ELEMENT.fullmatch("".join(self.buf)))

    def end_word(self) -> None:
        if not self.started:
            return
        text = "".join(self.buf)
        if CANDIDATE in text:
            text = OPAQUE if text == CANDIDATE else text.replace(CANDIDATE, HIDDEN)
        word = Word(text, self.s[self.word_start:self.i], self.glob_in_word,
                    tuple(self.elements), "".join(self.live))
        self.buf, self.started, self.quoted_in_word = [], False, False
        self.live = []
        self.glob_in_word = False
        self.elements = []
        if self.pending_heredoc is not None:
            strip = self.pending_heredoc == "<<-"
            self.pending_heredoc = None
            delim, hquoted = _heredoc_delim(word.raw)
            self.heredocs.append((delim, strip, not hquoted, self.cmd))
        elif self.pending_redirect is not None:
            self.cmd.redirects.append(Redirect(self.pending_redirect, word))
            self.pending_redirect = None
        else:
            self.cmd.words.append(word)
            self.starts[id(word)] = self.word_start

    def end_command(self, sep: str) -> None:
        self.end_word()
        if self.pending_redirect is not None or self.pending_heredoc is not None:
            raise ParseError("redirection without a target")
        cmd = self.cmd
        if cmd.words or cmd.redirects or cmd.heredocs:
            self.commands.append(cmd)
            self.arithmetic_words(cmd.words)
            for name, ok in _int_shapes(cmd.words):
                self.int_shapes.setdefault(name, []).append(ok)
            for name in prefix_assigns(cmd.words):
                self.assigned[name] += 1  # `X=1 cmd`, `env X=1 cmd`: the command's only
                self.prefixed[name] += 1
            for name, value in _kept_prefixes(cmd.words):
                # POSIX keeps a prefix assignment on a special builtin (`x=~ :`): a name
                # given another value this way is unseen from here on
                if name not in self.fixed and self.vars.get(name) != value:
                    self.hidden.add(name)
                    self.vars.pop(name, None)
            for name, value in assigns(cmd.words):
                self.assigned[name] += 1
                texts = [value]
                if value == _LOOP:
                    words = [w.text for w in cmd.words]
                    texts = words[words.index("in") + 1:] if "in" in words else [OPAQUE]
                if not all(_PLAIN.fullmatch(t) for t in texts):
                    self.steering.add(name)
                self.values.setdefault(name, []).extend(texts)
                if name in self.fixed:
                    continue
                self.hidden.discard(name)
                if OPAQUE in value or name in self.unseen:
                    self.hidden.add(name)  # `x=$(...)`, `x=${HOME%/}`, `for x in $(...)`
                    self.ever_hidden.add(name)
                    self.vars.pop(name, None)
                elif name in self.untracked or value == _LOOP:
                    self.vars.pop(name, None)
                else:
                    self.vars[name] = value
        self.cmd = Command()
        self.separators.append(sep)

    # -- the scan

    def run(self) -> Parsed:
        s, n = self.s, self.n
        while self.i < n:
            c = s[self.i]
            if c == "\\":
                if self.i + 1 < n and s[self.i + 1] == "\n":
                    self.i += 2
                    continue
                self.add(s[self.i + 1] if self.i + 1 < n else "", quoted=True)
                self.i += 2
            elif c in " \t":
                self.end_word()
                self.i += 1
            elif c == "\n":
                self.end_command("\n")
                self.i += 1
                self.read_heredocs()
            elif c == "#" and not self.started:
                end = s.find("\n", self.i)
                self.i = n if end < 0 else end
            elif c == "'":
                end = s.find("'", self.i + 1)
                if end < 0:
                    raise ParseError("unclosed single quote")
                self.add(s[self.i + 1:end], quoted=True)
                self.i = end + 1
            elif c == '"':
                self.double_quoted()
            elif c == "$":
                self.dollar(in_dq=False)
            elif c == "`":
                self.backtick()
            elif c == "~" and (not self.started or (self.buf and self.buf[-1].endswith("="))
                               or self.value_element()):
                nxt = s[self.i + 1] if self.i + 1 < n else ""
                after = s[self.i + 2] if self.i + 2 < n else ""
                if nxt in _TILDE_END:
                    self.add(self.vars.get("HOME", HIDDEN if "HOME" in self.hidden
                                           else OPAQUE))
                elif nxt in "+-" and after in _TILDE_END:
                    # `~+` / `~-`: the working directory, the previous one; unseen, as the
                    # line may change directory before the word is read
                    self.add(HIDDEN)
                    self.i += 1
                else:
                    # `~name`: another user's home, or a zsh named directory (`d=...; ~d`),
                    # `~+1` a directory stack entry, `~$x` one named after expansion
                    raise ZshSyntax("`~name` (another user's home or a zsh named directory)")
                self.i += 1
            elif c in ";&|()<>":
                self.operator()
            elif c == "=" and (not self.started or self.value_element()) and re.match(
                    r"=[\w./(-]", s[self.i:]):
                raise ZshSyntax("`=prog` at a word's or an assignment value's start (zsh's "
                                "program path expansion)")
            else:
                self.add(c)
                self.glob_in_word = self.glob_in_word or c in "*?["
                self.i += 1
        self.end_command("\n")
        if self.heredocs:
            raise UnclosedHeredoc("here-document without a body")
        if self.pending_heredoc is not None:
            raise ParseError("here-document without a delimiter")
        return Parsed(self.commands, self.nested, [x for x in self.separators[:-1]],
                      dict(self.vars), frozenset(self.hidden | self.ever_hidden),
                      self.candidates, {},
                      frozenset(self.assigned) | frozenset(self.hidden - _IMPLICIT), self.arith)

    def unreadable(self, what: str) -> None:
        self.arith = self.arith or what

    def integer(self, name: str) -> bool:
        """The name holds a number wherever the line reads it. A name the line sets: one
        `integer_names` proves, whose value here (if the lexer sees one) is an integer; in a
        first pass, none. A name it does not set: the session's value, if an integer, or a
        name the shell keeps as a number. Any other name comes from the environment: unseen"""
        if name in self.fixed:
            return bool(_INT.fullmatch(self.fixed[name]))
        if name in self.vars and not _INT.fullmatch(self.vars[name]):
            return False
        if self.integers is None or name in self.line_names or name in self.assigned:
            return self.integers is not None and name in self.integers
        return name in self.vars or (name in _SHELL_INTEGERS and name not in self.ever_hidden)

    def arith_names(self, text: str) -> None:
        """Check the names of an arithmetic text (`$(( ))`, `(( ))`, `let`, `[[ -eq ]]`, an
        array subscript, a `${x:off}` offset, an attributed name's value): each one read must be
        a known integer (`integer`), since bash evaluates a name's value as arithmetic and runs
        any `$(...)` in it. A plain assignment (`x=1`) only writes its name; every write and
        update is counted for `integer_names` (arithmetic only ever stores a number)"""
        for m in _ARITH_NAME.finditer(text):
            name, rest = m.group(0), text[m.end():]
            if _ARITH_WRITE.match(rest):
                self.arith_sets[name] += 1
                continue
            if _ARITH_UPDATE.match(rest) or re.search(r"(?:\+\+|--)\s*$", text[:m.start()]):
                self.arith_sets[name] += 1
            if not self.integer(name):
                self.unreadable(name)

    def arith_text(self, text: str) -> None:
        """An arithmetic text the lexer has already scanned (a word's raw or text): its
        substitutions were nested when it was scanned; here they are only unseen operands"""
        self.arithmetic(text, nest=False)

    def param_arith(self, inner: str) -> None:
        """The arithmetic in a `${...}` body: a subscript, an offset and length, an
        indirection. The parameter and subscript are read first, whatever follows; what
        follows must be an operator this reads (`:off`, `:-`, `-`, `#`, `%`, `/`, `^`, `,`,
        `@`) or nothing, else the form is refused once it has a subscript, `!`, or a `:`"""
        m = re.match(r"([#!]?)([A-Za-z_][A-Za-z0-9_]*|[0-9]+|[@*#?$!-])(?:\[([^]]*)\])?",
                     inner)
        if m is None:
            if "[" in inner or inner.startswith("!") or ":" in inner:
                self.unreadable("${" + inner + "}")
            return
        bang, name, subscript = m.groups()
        rest = inner[m.end():]
        if (subscript is not None and "[" in subscript) or "]" in rest:
            # a nested subscript (`${a[b[x]]}`): its real end is not the first `]`
            self.unreadable("${" + inner + "}")
            return
        if "{" in (subscript or "") or (rest.startswith(":") and "{" in rest
                                         and rest[1:2] not in ("-", "=", "+", "?")):
            if "${" not in rest or not rest.endswith("}"):
                self.unreadable("${" + inner + "}")
                return
        if rest.startswith("@") and rest not in _SAFE_TRANSFORMS:
            # `${x@P}` expands the value as a prompt, running any `$(...)` in it
            self.unreadable("${" + inner + "}")
            return
        if subscript is not None and subscript not in ("@", "*"):
            self.arith_text(subscript)
        if bang == "!" and subscript is None and rest in ("*", "@"):
            return  # `${!prefix*}`: the names that start with `prefix`
        if bang == "!" and subscript not in ("@", "*") and not (
                subscript is None and _NAME.fullmatch(self.vars.get(name, ""))):
            self.unreadable("${" + inner + "}")
        if not rest:
            return
        if rest.startswith(":") and rest[1:2] not in ("-", "=", "+", "?"):
            self.arith_text(rest[1:])  # an offset and a length
        elif bang == "#" or not re.match(r":?[-=+?]|[#%/^,@]", rest):
            self.unreadable("${" + inner + "}")

    def name_argument(self, text: str, raw: str) -> None:
        """A word a builtin takes as a name (`unset`, `read`, `printf -v`, `[[ -v ]]`...): bash
        evaluates a subscript in it as arithmetic. One the lexer cannot read is refused"""
        if any(c in text for c in (OPAQUE, HIDDEN, CANDIDATE)) or "$" in raw or "`" in raw:
            self.unreadable(f"the name argument {raw}")
            return
        m = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*)\[(.*)\]", text, re.S)
        if m:
            self.arith_text(m.group(2))
        elif not _NAME.fullmatch(text):
            self.unreadable(f"the name argument {raw}")

    def arithmetic_words(self, words: list[Word]) -> None:
        """The words of a simple command that bash evaluates as arithmetic or as a name: the
        subscript of an assignment (`a[$x]=1`), `let`'s arguments, the operands of `[[ -eq ]]`,
        a value given to an attributed name, and the name arguments of the builtins that take
        one (`unset`, `read`, `mapfile`, `printf -v`, `getopts`, `wait -p`, `-v` tests, the
        typeset family)"""
        texts = [w.text for w in words]
        i = 0
        while i < len(words) and texts[i] in _RESERVED_LEAD:
            i += 1
        lead = i
        while i < len(words) and re.match(r"[A-Za-z_][A-Za-z0-9_]*(?:\[.*\])?\+?=", texts[i],
                                          re.S):
            i += 1
        prog = texts[i] if i < len(words) else ""
        args = words[i + 1:]
        typeset = prog in _TYPESET_WORDS
        if typeset:
            options = [w.text for w in args if w.text.startswith(("-", "+"))]
            if prog in ("integer", "float") or any(_ARITH_ATTRIBUTE.fullmatch(o)
                                                   for o in options):
                self.attributed |= {re.split(r"[\[+=]", w.text, maxsplit=1)[0] for w in args
                                    if not w.text.startswith(("-", "+"))}
            if prog != "export" and any(re.fullmatch(r"-[A-Za-z]*n[A-Za-z]*", o)
                                        for o in options):  # bash `export -n` un-exports
                # a nameref (`declare -n r=x`, `local -n r=$1`): reading `r` reads the name
                # it holds, subscript included, so its value is a name argument; one with no
                # value takes its target from a later assignment the guard does not follow
                for w in args:
                    if w.text.startswith(("-", "+")):
                        continue
                    a = assignment(w.text)
                    if a is None:
                        self.unreadable(f"the nameref {w.raw} with no target")
                    else:
                        value_raw = w.raw.split("=", 1)[1] if "=" in w.raw else w.raw
                        self.name_argument(a[1], value_raw)
        for k, w in enumerate(words):
            setting = lead <= k < i or (typeset and k > i)
            m = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*)\[(.*?)\]\+?=(.*)", w.text, re.S)
            if setting and m:
                self.arith_text(m.group(2))  # `a[$x]=1`
            a = _ASSIGN_NAME.fullmatch(w.text)
            if (setting and a and a.group(1) in self.attributed
                    and not re.match(r"[A-Za-z_][A-Za-z0-9_]*\+?=\(", w.raw)):
                # `declare -i y=x`, `y=$x` once `y` is; `y=(...)`: `array` reads each element.
                # The raw value: `rc=$?` is a number, `y=$x` checks `x`, `y=$(...)` is unseen
                raw = w.raw.rstrip(_WORD_END)
                self.arith_text(raw.split("=", 1)[1] if "=" in raw else a.group(2))
        if prog == "let":
            for w in args:
                self.arith_text(w.raw)  # `let "y=x"`
        # a `[[` ends only at an unquoted `]]` that is the last word of a piece (`[[ "]]" ==
        # x && X -eq 1 ]]`: the quoted `]]` ends nothing); a quoted `[[` starting one only
        # checks more
        in_test = self.dbracket or "[[" in texts
        if words and words[-1].raw.rstrip(_WORD_END) == "]]":
            self.dbracket = False
        elif "[[" in texts:
            self.dbracket = True
        if in_test:
            for k, w in enumerate(words):
                if w.text in _ARITH_TESTS:
                    for o in (k - 1, k + 1):
                        if 0 <= o < len(words):
                            self.arith_text(words[o].raw)
        if prog in ("[[", "test", "["):
            for k, w in enumerate(words[:-1]):
                if w.text == "-v":
                    self.name_argument(words[k + 1].text, words[k + 1].raw)
        names: list[tuple[str, str]] = []
        if prog == "unset":
            names = [(w.text, w.raw) for w in args if not w.text.startswith("-")]
        elif prog in _NAME_OPTION_VALUES or prog in ("printf", "print", "wait", "getopts"):
            takes = _NAME_OPTION_VALUES.get(prog, "")
            name_opts = {"read": "a", "printf": "v", "print": "v", "wait": "p"}.get(prog, "")
            plain: list[tuple[str, str]] = []
            k = 0
            while k < len(args):
                t = args[k].text
                if t == "--":
                    plain += [(w.text, w.raw) for w in args[k + 1:]]
                    break
                if t.startswith("-") and len(t) > 1:
                    for j, c in enumerate(t[1:], 1):
                        if c in takes or c in name_opts:
                            value = t[j + 1:]
                            if not value and k + 1 < len(args):
                                k += 1
                                value = args[k].text
                                if c in name_opts:
                                    names.append((value, args[k].raw))
                            elif c in name_opts:
                                names.append((value, args[k].raw))
                            break
                else:
                    plain.append((t, args[k].raw))
                k += 1
            if prog in ("read", "mapfile", "readarray"):
                names += plain
            elif prog == "getopts":
                names += plain[1:2]
        elif typeset:
            # a subscript in a name is evaluated (bash `declare`, `typeset`, `local`; zsh
            # `export` too), and a name the lexer cannot read may hold one: `declare "$x"=1`,
            # `export $(grep -v '^#' .env | xargs)` are refused
            for w in args:
                if w.text.startswith(("-", "+")):
                    continue
                text = re.split(r"\+?=", w.text, maxsplit=1)[0]
                if any(c in text for c in (OPAQUE, HIDDEN, CANDIDATE)):
                    self.unreadable(f"the name argument {w.raw}")
                    continue
                m = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*)\[(.*)\]", text, re.S)
                if m:
                    self.arith_text(m.group(2))
        if prog in ("for", "select") and len(texts) > i + 1 and texts[i + 1] in self.attributed:
            loop = words[i + 3:] if texts[i + 2:i + 3] == ["in"] else []
            if prog == "select" or not loop or not all(
                    w.raw.rstrip(_WORD_END) == w.text and _INT.fullmatch(w.text) for w in loop):
                names.append((texts[i + 1], words[i + 1].raw))  # `for i in 1 2 3`: integers
        elif self.attributed and not typeset and prog not in _NO_ASSIGN and self.may_assign(
                words[i:]):
            # a builtin, a function or eval-like word whose words hold an attributed name may
            # assign it (zsh `vared`, `zparseopts -Ay`, `read -ry`, `eval y=...`); an external
            # program cannot. In an option word anywhere (`-Ay`), elsewhere as an identifier
            for w in words[i:]:
                if any(name in w.text if w.text.startswith("-") else re.search(
                        rf"(?<![A-Za-z0-9_]){re.escape(name)}(?![A-Za-z0-9_])", w.text)
                       for name in self.attributed):
                    self.unreadable(f"{w.raw}, which may assign the arithmetic name")
                    break
        if self.attributed:
            target = self.program(words[i:])
            if target is None or target in _RUNS_CODE:
                # code the guard does not read (`source`, `.`, `eval`, `trap`...) or a program
                # word it cannot read may assign an attributed name
                self.unreadable(f"{prog} on a line with an arithmetic name")
            elif (self.attributed & _IMPLICIT_TARGETS and (
                    target in _ASSIGNING_BUILTINS or target == "select")):
                # a bare `read` / `select` writes REPLY, `getopts` OPTARG and OPTIND,
                # `mapfile` MAPFILE, zsh `read` REPLY or reply
                written = sorted(self.attributed & _IMPLICIT_TARGETS)
                self.unreadable(f"{target}, which may write {written}")
        for text, raw in names:
            self.name_argument(text, raw)
            if re.split(r"\[", text, maxsplit=1)[0] in self.attributed:
                # `declare -i y; read y`: the value read is evaluated as arithmetic
                self.unreadable(f"a value read into {raw}, which evaluates it as arithmetic")

    def operator(self) -> None:
        s = self.s
        op = next(o for o in _OPERATORS if s.startswith(o, self.i))
        if op == "(" and self.started and _ARRAY.fullmatch("".join(self.buf)):
            self.array()
            return
        if op == "(" and not self.started and s.startswith("((", self.i) and (
                [w.text for w in self.cmd.words] in ([], ["for"]) or self.after_keywords()):
            end = _balanced(s, self.i)
            if _balanced(s, self.i + 1) == end - 1:
                # `(( ... ))` and `for (( ...; ...; ... ))`: arithmetic, one word of no program
                body = s[self.i + 2:end - 1]
                if self.arithmetic(body, loop=[w.text for w in self.cmd.words] == ["for"]):
                    self.add("((" + OPAQUE + "))", quoted=True)
                    self.i = end + 1
                    self.end_word()
                    return
        if (op == "(" and (self.started or self.cmd.words) and not self.after_keywords()
                and not self.function_parens()):
            raise ZshSyntax("a `(` inside a command's words (a zsh glob qualifier or `=(...)`)")
        if op in (">", ">>", "&>", "&>>") and s.startswith("!", self.i + len(op)):
            raise ZshSyntax("the `>!` redirection")
        if op in ("<(", ">("):
            end = _balanced(s, self.i + 1)
            self.nest(s[self.i + 2:end])
            self.add(OPAQUE)
            self.i = end + 1
            return
        if op in _REDIRECTS or op in ("<<", "<<-"):
            # `2>` / `2>&1`: digits right before the operator name a descriptor, not a word
            if self.started and "".join(self.buf).isdigit() and self.i == self.word_start + len(
                    "".join(self.buf)):
                self.buf, self.started = [], False
            self.end_word()
            if op in ("<<", "<<-"):
                self.pending_heredoc = op
            else:
                self.pending_redirect = op
            self.i += len(op)
            return
        self.end_command(op)
        self.i += len(op)

    def after_keywords(self) -> bool:
        """A `(` that starts a command after reserved words only (`if (`, `while (`, `! (`,
        `time (`, `{ (`, `then (`...): a subshell, as bash and zsh read it, never a glob"""
        words = self.cmd.words
        return not self.started and all(
            w.raw == w.text and (w.text in _SUBSHELL_AFTER or (
                w.text == "-p" and k and words[k - 1].text == "time"))
            for k, w in enumerate(words))

    def function_parens(self) -> bool:
        """`name()` / `name ()` / `function name ()` opening a function definition, or a `(`
        inside `[[ ... ]]` or a `case` pattern: not a zsh glob"""
        words = [w.text for w in self.cmd.words]
        if words[:1] == ["[["] or (words[:1] == ["case"] and "in" in words):
            return not self.started
        name = "".join(self.buf) if self.started else (words[-1] if words else "")
        before = words if not self.started else [*words, name]
        if not (_NAME.fullmatch(name) or re.fullmatch(r"[\w.:-]+", name)):
            return False
        if len(before) not in (1, 2) or (len(before) == 2 and before[0] != "function"):
            return False
        return bool(re.match(r"\(\s*\)", self.s[self.i:]))

    def array(self) -> None:
        """`NAME=(...)`: a bash or zsh array; its elements are words the guard does not
        follow, so the name becomes unknown (OPAQUE); substitutions in it are still checked"""
        s = self.s
        end = _balanced(s, self.i)
        body = s[self.i + 1:end]
        for sub in substitutions(body):
            self.nest(sub)
        if ZSH_DOLLAR.search(body):
            raise ZshSyntax("a zsh expansion in an array")
        if _ARRAY_ZSH.search(re.sub(r"'[^']*'|\"(?:[^\"\\]|\\.)*\"|\\.", "", body)):
            raise ZshSyntax("`=prog` or `~name` in an array")
        elements = self.words_of(body)
        target = re.split(r"\+?=", "".join(self.buf), maxsplit=1)[0]
        if target in self.attributed:
            # `declare -ai y; y=(x)`: every element is evaluated as arithmetic
            for w in elements:
                self.arith_text(w.raw)
        for w in elements:
            # `a=([k]=v)`: the subscript is arithmetic (bash and zsh), unless `a` is associative
            # (not read from the line: every subscript is checked)
            m = re.match(r"\[(.*?)\]\+?=", w.text, re.S)
            if m and "[" in m.group(1):
                self.unreadable(f"the element {w.raw}")
            elif m:
                self.arith_text(m.group(1))
            elif w.raw.startswith("[") and "]=" in w.raw:
                self.unreadable(f"the element {w.raw}")
        self.elements += elements
        self.add(HIDDEN)  # the name: its value is unseen at every use
        self.i = end + 1

    def words_of(self, src: str) -> list[Word]:
        """`src` read as the words of a command line, as argument words are (`~`, known
        variables, quotes); what is in a substitution is checked on its own"""
        parsed = _Lexer(src, self.vars, self.untracked).run()
        return [dataclasses.replace(w, text=w.text.replace(HIDDEN_MARK, ""))
                for c in parsed.commands for w in (*c.words, *(r.target for r in c.redirects))]

    def double_quoted(self) -> None:
        s, n = self.s, self.n
        self.add("", quoted=True)
        self.i += 1
        while True:
            if self.i >= n:
                raise ParseError("unclosed double quote")
            c = s[self.i]
            if c == '"':
                self.i += 1
                return
            if c == "\\" and self.i + 1 < n and s[self.i + 1] in '$`"\\\n':
                if s[self.i + 1] != "\n":
                    self.add(s[self.i + 1], quoted=True)
                self.i += 2
            elif c == "$":
                self.dollar(in_dq=True)
            elif c == "`":
                self.backtick()
            else:
                self.add(c, quoted=True)
                self.i += 1

    def dollar(self, in_dq: bool) -> None:
        start = self.i
        quoting = self.s[start + 1:start + 2] in ("'", '"') and not in_dq
        self._dollar(in_dq)
        if not quoting:  # `$'...'` expands nothing; `$"..."` records its own `$`s
            self.live.append(self.s[start:self.i])

    def _dollar(self, in_dq: bool) -> None:
        s, n, i = self.s, self.n, self.i
        nxt = s[i + 1] if i + 1 < n else ""
        if ZSH_DOLLAR.match(s, i):
            raise ZshSyntax(f"the zsh expansion {s[i:i + 3]!r}")
        if nxt == "(":
            end = _balanced(s, i + 1)
            body = s[i + 2:end]
            if body.startswith("(") and body.endswith(")") and _balanced(s, i + 2) == end - 1:
                self.arithmetic(body[1:-1])  # $(( arithmetic )): may still hold a $(...)
            else:
                self.nest(body)
            self.add(OPAQUE, quoted=in_dq)
            self.i = end + 1
            self.zsh_subscripts(self.i)  # `$(cmd)[x]`, `$((1))[x]`: checked, fail closed
        elif nxt == "{":
            end = s.find("}", i + 2)
            if end < 0:
                raise ParseError("unclosed ${")
            inner = s[i + 2:end]
            if "${" in inner:
                # a nested `${...}` (`${a:${x}}`, `${x:-${y}}`): what follows the parameter
                # is read to its real end; a subscript or offset in it is arithmetic
                depth, k = 0, i + 2
                while k < n and not (s[k] == "}" and depth == 0):
                    if s.startswith("${", k):
                        depth += 1
                        k += 1
                    elif s[k] == "}":
                        depth -= 1
                    k += 1
                if k >= n:
                    raise ParseError("unclosed ${")
                self.param_arith(s[i + 2:k])
                self.zsh_subscripts(k + 1)  # `${a:-${b}}[x]`: after the real end
            # a subscript and an offset are arithmetic (`${a[i]}`, `${x:off}`, `${a[i]:o:n}`,
            # `${1:o:n}`, `${@:o}`), whatever operator follows (`${a[i]-d}`, `${a[i]#p}`);
            # an indirection (`${!x}`) reads the name `x` holds, subscript included. A form
            # with a subscript, an offset or an indirection that is not read here is refused
            self.param_arith(inner)
            if re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*):?=.*", inner, re.S):
                d = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*):?=(-?[0-9]+)", inner)
                if d:
                    self.int_defaults[d.group(1)] += 1  # `${n:=1}`
                else:
                    target = inner.split(":")[0].split("=")[0]
                    self.int_shapes.setdefault(target, []).append(False)
                    if target in self.attributed:
                        self.unreadable("${" + inner + "}")
            if _NAME.fullmatch(inner) and inner in self.vars:
                self.add(self.vars[inner], quoted=in_dq)
            elif inner in self.candidates and inner not in self.hidden:
                self.add(CANDIDATE, quoted=in_dq)
            else:
                if "$" in inner or "`" in inner:
                    self.nest(inner)
                # `${x}` unknown, `${#x}` a length: unknown; `${x%/}`, `${x:-y}`, `${a[1]}`
                # and a hidden name: what they make can reach anything
                plain = _NAME.fullmatch(inner.removeprefix("#")) and inner not in self.hidden
                self.add(OPAQUE if plain else HIDDEN, quoted=in_dq)
            self.i = end + 1
            self.zsh_subscripts(self.i)  # zsh `${a}[x]`, `${a[1]}[x]`
        elif nxt == "'" and not in_dq:
            self.add("", quoted=True)
            self.i = i + 2
            self.add(self.ansi_c(), quoted=True)
        elif nxt == '"' and not in_dq:
            self.add("", quoted=True)
            self.i = i + 1
            self.double_quoted()
        else:
            m = _NAME.match(s, i + 1)
            if m:
                self.zsh_subscripts(m.end())
            elif nxt == "#" and (length := _NAME.match(s, i + 2)):
                self.zsh_subscripts(length.end())  # `$#a[x]`
            elif nxt and (nxt.isdigit() or nxt in "@*#?$!-"):
                self.zsh_subscripts(i + 2)  # `$1[x]`, `$@[x]`, `$?[x]`, `$#[x]`
            if m:
                name = m.group(0)
                self.add(self.vars[name] if name in self.vars else
                         HIDDEN if name in self.hidden else
                         CANDIDATE if name in self.candidates else OPAQUE, quoted=in_dq)
                self.i = m.end()
            elif nxt and (nxt.isdigit() or nxt in "@*#?$!-"):
                # a positional parameter (`$1`, `$@`, `$*`, and `$0`, which `sh -c 'body' x`
                # sets): `set --`, `shift`, a function call or `getopts` sets it, never
                # followed; `$#`, `$?`, `$$`, `$!`, `$-` are no path the session chooses
                positional = nxt in "@*" or nxt in "0123456789"
                self.add(HIDDEN if positional else OPAQUE, quoted=in_dq)
                self.i = i + 2
            else:
                self.add("$", quoted=in_dq)
                self.i = i + 1

    def program(self, words: list[Word]) -> str | None:
        """The word a command runs, past `command`, `builtin`, `exec`, `noglob`, `nocorrect`
        and `time`; None when the lexer cannot read it; "" when there is none"""
        k = 0
        while k < len(words):
            w = words[k]
            if w.raw.rstrip(_WORD_END) != w.text or any(
                    c in w.text for c in (OPAQUE, HIDDEN, CANDIDATE)):
                return None
            if w.text in ("command", "builtin", "exec", "noglob", "nocorrect", "time", "-"):
                k += 1
                while k < len(words) and words[k].text.startswith("-"):
                    k += 2 if words[k].text == "-a" else 1
                continue
            return w.text
        return ""

    def may_assign(self, words: list[Word]) -> bool:
        """The command can assign a shell name: a builtin or keyword that may
        (`_ASSIGNING_BUILTINS`), a function the line defines, or a program word the lexer
        cannot read (`$r`, `"read"`, `\\read`). `command`, `builtin`, `exec`, `noglob`,
        `nocorrect` and `time` count as the word they run"""
        k = 0
        while k < len(words):
            w = words[k]
            if w.raw.rstrip(_WORD_END) != w.text or any(
                    c in w.text for c in (OPAQUE, HIDDEN, CANDIDATE)):
                return True
            if w.text in ("command", "builtin", "exec", "noglob", "nocorrect", "time", "-"):
                k += 1
                while k < len(words) and words[k].text.startswith("-"):
                    k += 2 if words[k].text == "-a" else 1  # `exec -a name`
                continue
            return w.text in _ASSIGNING_BUILTINS or w.text in _defined_functions(self.s)
        return False

    def zsh_subscripts(self, pos: int) -> None:
        """zsh reads every `[...]` right after a parameter (`$a[x]`, `$a[1][x]`, `$a[1,2][x]`,
        `$1[x]`, `${a}[x]`) as a subscript, arithmetic; bash a literal `[`. Each one is
        checked; one with a `[` inside is refused"""
        s = self.s
        while pos < self.n and s[pos] == "[":
            close = s.find("]", pos)
            if close < 0:
                return
            if "[" in s[pos + 1:close]:
                self.unreadable(s[pos:close + 1])
                return
            self.arith_text(s[pos + 1:close])
            pos = close + 1

    def ansi_c(self) -> str:
        s, n = self.s, self.n
        out: list[str] = []
        while True:
            if self.i >= n:
                raise ParseError("unclosed $'")
            c = s[self.i]
            if c == "'":
                self.i += 1
                return "".join(out)
            if c == "\\" and self.i + 1 < n:
                e = s[self.i + 1]
                m = (re.match(r"x([0-9a-fA-F]{1,2})", s[self.i + 1:])
                     or re.match(r"([0-7]{1,3})", s[self.i + 1:]))
                if e in _ANSI:
                    out.append(_ANSI[e])
                    self.i += 2
                elif m:
                    v = int(m.group(1), 16 if e == "x" else 8) & 0xFF
                    out.append(chr(v) if 0 < v < 0x80 else OPAQUE)
                    self.i += 1 + len(m.group(0))
                else:
                    out.append(OPAQUE)  # \u, \c...: not worth decoding; unknown
                    self.i += 2
            else:
                out.append(c)
                self.i += 1

    def backtick(self) -> None:
        s, n = self.s, self.n
        j = self.i + 1
        body: list[str] = []
        while j < n and s[j] != "`":
            if s[j] == "\\" and j + 1 < n:
                body.append(s[j + 1] if s[j + 1] in "`$\\" else s[j:j + 2])
                j += 2
            else:
                body.append(s[j])
                j += 1
        if j >= n:
            raise ParseError("unclosed backtick")
        self.nest("".join(body))
        self.add(OPAQUE)
        self.live.append(s[self.i:j + 1])  # it expands, unquoted or in double quotes
        self.i = j + 1

    def arithmetic(self, body: str, loop: bool = False, nest: bool = True) -> bool:
        """An arithmetic body (`$(( ))`, `(( ))`, `for (( ))`) is not shell source: only the
        substitutions in it run, and those are nested. A body that cannot be arithmetic (two
        operands side by side, `;`, a quote: `$((git push))`) is one bash and zsh may run as a
        command instead, so it is nested whole as shell source, as before. True if arithmetic.
        Every operand must be a number the guard can see: a substitution, a positional, or a
        `${...}` other than a name, a length or a name with an integer default is unseen (bash
        evaluates what it gives as arithmetic). `nest=False`: a text the lexer has already
        scanned, whose substitutions are nested already"""
        subs: list[str] = []
        flat: list[str] = []
        unseen: str | None = None
        j, n = 0, len(body)
        while j < n:
            c = body[j]
            if c == "$" and ZSH_DOLLAR.match(body, j):
                raise ZshSyntax(f"the zsh expansion {body[j:j + 3]!r}")
            if body.startswith("$((", j) and _balanced(body, j + 2) == _balanced(body, j + 1) - 1:
                end = _balanced(body, j + 1)
                if nest:
                    self.arithmetic(body[j + 3:end - 1])  # nested: its own substitutions
                flat.append("0")
                j = end + 1
            elif body.startswith("$(", j):
                end = _balanced(body, j + 1)
                subs.append(body[j + 2:end])
                unseen = unseen or "$(" + body[j + 2:end] + ")"
                flat.append("0")
                j = end + 1
            elif c == "`":
                end = body.find("`", j + 1)
                while end > 0 and body[end - 1] == "\\":
                    end = body.find("`", end + 1)
                if end < 0:
                    raise ParseError("unclosed backquote")
                subs.append(body[j + 1:end])
                unseen = unseen or body[j:end + 1]
                flat.append("0")
                j = end + 1
            elif body.startswith("${", j):
                end = body.find("}", j + 2)
                if end < 0:
                    raise ParseError("unclosed ${")
                inner = body[j + 2:end]
                if "$" in inner or "`" in inner:
                    subs.append(inner)
                d = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*)(:?[-=])-?[0-9]+", inner)
                if re.fullmatch(r"#(?:[A-Za-z_][A-Za-z0-9_]*(?:\[[@*]\])?|[0-9@*#?$!]?)", inner):
                    flat.append(" 0 ")  # a length: a number
                elif _NAME.fullmatch(inner) or re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*\[[^]]*\]",
                                                            inner):
                    flat.append(" " + inner + " ")
                elif d:
                    if d.group(2).endswith("="):
                        self.int_defaults[d.group(1)] += 1  # `${n:=1}`
                    flat.append(" " + d.group(1) + " ")
                else:
                    unseen = unseen or "${" + inner + "}"
                    flat.append(" 0 ")
                j = end + 1
            elif c == "$" and j + 1 < n and body[j + 1] in "0123456789@*-":
                unseen = unseen or body[j:j + 2]  # a positional (or `$-`): unseen
                flat.append(" 0 ")
                j += 2
            elif c == "$" and j + 1 < n and body[j + 1] in "#?$!":
                flat.append(" 0 ")  # `$#`, `$?`, `$$`, `$!`: numbers
                j += 2
            elif c == OPAQUE:  # OPAQUE, HIDDEN and CANDIDATE all start with it
                unseen = unseen or "an expansion"  # a word's text: a value the lexer cannot see
                flat.append(" 0 ")
                j += 1
            else:
                flat.append(c)
                j += 1
        text = "".join(flat)
        if not nest:
            # a word's raw text: its quotes and escapes are the word's own (`let "y=x"`)
            text = re.sub(r"""['"\\]""", " ", text)
        pieces = text.split(";") if loop else [text]
        arith = len(pieces) in (1, 3) and all(
            _ARITH.fullmatch(t) and not _ARITH_SIDE.search(t) for t in pieces)
        if not arith:
            # a body that is no plain arithmetic: a quote (`(( "$x" ))`, `(( a['x'] ))`), an
            # escape (`(( a\[x] ))`) or a command (`((echo x))`); bash may still evaluate it
            # as arithmetic, or run it as a command: refused either way
            self.unreadable(f"(( {body} ))")
        if arith or not nest:
            self.arith_names(text)
            if unseen:
                self.unreadable(unseen)
        if nest:
            for sub in (subs if arith else [body]):
                self.nest(sub)
        return arith

    def nest(self, body: str) -> None:
        if len(self.nested) >= MAX_NESTED:
            raise ParseError("too many substitutions")
        self.nested.append(body)

    def read_heredocs(self) -> None:
        """Here-document bodies follow the line that declared them"""
        while self.heredocs:
            delim, strip, expand, cmd = self.heredocs.pop(0)
            lines: list[str] = []
            src_lines: list[str] = []
            found = False
            split_delim = False
            while self.i < self.n:
                start = self.i
                end = self.s.find("\n", self.i)
                seg = self.s[self.i:] if end < 0 else self.s[self.i:end]
                self.i = self.n if end < 0 else end + 1
                parts = [seg]
                # an unquoted body joins `\<newline>` in bash and zsh, not in dash: a terminator
                # split or prefixed across `\<newline>`, or a tab after `\<newline>` under `<<-`,
                # reads differently across shells and is refused
                while expand and end >= 0 and (len(seg) - len(seg.rstrip("\\"))) % 2 == 1:
                    parts[-1] = seg[:-1]
                    if self.i >= self.n:
                        end = -1
                        break
                    end = self.s.find("\n", self.i)
                    seg = self.s[self.i:] if end < 0 else self.s[self.i:end]
                    self.i = self.n if end < 0 else end + 1
                    parts.append(seg)
                if len(parts) > 1:
                    if strip and (any(p.startswith("\t") for p in parts[1:])
                                  or (parts[0].startswith("\t") and not parts[0].lstrip("\t"))):
                        raise ZshSyntax("a tab at a line continuation in `<<-`")
                    logical = "".join(parts)
                    if delim in (logical, logical.lstrip("\t") if strip else logical,
                                 "".join(p.lstrip("\t") for p in parts) if strip else logical):
                        raise ZshSyntax("a line continuation in a here-document terminator")
                    if (parts[-1].lstrip("\t") if strip else parts[-1]) == delim:
                        split_delim = True
                elif (seg.lstrip("\t") if strip else seg) == delim:
                    found = True
                    break
                raw_line = self.s[start:self.i - (1 if end >= 0 else 0)]
                src_lines.append(raw_line)
                lines.append(raw_line.lstrip("\t") if strip else raw_line)
            if not found:
                raise UnclosedHeredoc(f"here-document not closed by {delim!r}")
            if split_delim:
                raise ZshSyntax("a here-document terminator after a line continuation")
            body = "\n".join(lines)
            # the shell's backslash step in an unquoted delimiter's body: `\$`, `\``, `\\`
            # and a line continuation
            cmd.heredocs.append(re.sub(r"\\([$`\\])|\\\n", lambda m: m.group(1) or "", body)
                                if expand else body)
            cmd.heredoc_live.append(re.sub(r"\\.", "", body, flags=re.S) if expand else "")
            cmd.heredoc_src.append("\n".join(src_lines))
            # `\$[` is a literal `$[` in an unquoted here-document; `\\$[` is not
            if expand and ZSH_DOLLAR.search(re.sub(r"\\.", "", body, flags=re.S)):
                raise ZshSyntax("a zsh expansion in a here-document")
            if expand:
                for sub in substitutions(body):
                    self.nest(sub)
                self.heredoc_arith(body)

    def heredoc_arith(self, body: str) -> None:
        """An unquoted here-document expands as double-quoted text does: `$((x))`, `${a[x]}`
        and zsh `$a[x]` in it are arithmetic. Its body is read as one double-quoted word (a
        `"` in it is literal: it is read as `'`) for that alone; its substitutions are nested
        already. One the lexer cannot read is refused"""
        sub = _Lexer('"' + body.replace('"', "'") + '"', self.vars, self.untracked,
                     frozenset(self.hidden), self.candidates, self.fixed, self.integers,
                     frozenset(self.attributed), self.line_names)
        try:
            sub.run()
        except ParseError:
            self.unreadable("a here-document body")
            return
        for name, n in sub.arith_sets.items():
            self.arith_sets[name] += n
        if sub.arith:
            self.unreadable(sub.arith)


def _heredoc_delim(raw: str) -> tuple[str, bool]:
    """Quote removal on a here-document delimiter word: sh, bash and zsh run neither
    parameter, command nor tilde expansion there; `$"..."` is `...` in bash and `$...` in zsh"""
    out: list[str] = []
    quoted = False
    i, n = 0, len(raw)
    while i < n:
        c = raw[i]
        if c == "\\":
            if i + 1 < n and raw[i + 1] == "\n":
                i += 2
                continue
            out.append(raw[i + 1] if i + 1 < n else "")
            quoted = True
            i += 2
        elif c == "'":
            end = raw.index("'", i + 1)
            out.append(raw[i + 1:end])
            quoted = True
            i = end + 1
        elif c == '"':
            quoted = True
            i += 1
            while raw[i] != '"':
                if raw[i] == "\\" and i + 1 < n and raw[i + 1] in '$`"\\\n':
                    if raw[i + 1] != "\n":
                        out.append(raw[i + 1])
                    i += 2
                elif raw.startswith(("$(", "${"), i) or raw[i] == "`":
                    raise ZshSyntax("a substitution in a here-document delimiter")
                else:
                    out.append(raw[i])
                    i += 1
            i += 1
        elif raw.startswith(("$'", '$"', "$(", "${"), i) or c == "`":
            raise ZshSyntax("a substitution or `$'...'` / `$\"...\"` in a here-document delimiter")
        else:
            out.append(c)
            i += 1
    return "".join(out), quoted


def _balanced(s: str, i: int) -> int:
    """Index of the `)` closing the `(` at s[i], skipping quotes and escapes"""
    depth, j, n = 0, i, len(s)
    while j < n:
        c = s[j]
        if c == "\\":
            j += 2
            continue
        if c == "'":
            end = s.find("'", j + 1)
            if end < 0:
                raise ParseError("unclosed single quote")
            j = end + 1
            continue
        if c == '"':
            j += 1
            while j < n and s[j] != '"':
                j += 2 if s[j] == "\\" else 1
            if j >= n:
                raise ParseError("unclosed double quote")
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return j
        j += 1
    raise ParseError("unbalanced parentheses")


_ASSIGNING = re.compile(r"\$\{[A-Za-z_][A-Za-z0-9_]*(?:\[[^]]*\])?(?:::?=|=)")


def assigning_words(src: str) -> list[str]:
    """The word of every assigning expansion (`${x:=word}`, `${x=word}`, `${x::=word}`,
    `${a[1]:=word}`) anywhere in `src`, whatever quotes, here-document or operator word it
    sits in: one scan, no context, so no expanded span is missed. A nested one
    (`${y:-${x:=w}}`) is found on its own too"""
    out = []
    for m in _ASSIGNING.finditer(src):
        depth, j = 1, m.end()
        while j < len(src) and depth:
            if src.startswith("${", j):
                depth, j = depth + 1, j + 2
                continue
            depth -= src[j] == "}"
            j += 1
        out.append(src[m.end():j - 1] if depth == 0 else src[m.end():])
    return out


def substitutions(text: str) -> list[str]:
    """The `$(...)`, `<(...)`, `>(...)` and backtick bodies in a text"""
    out: list[str] = []
    i, n = 0, len(text)
    while i < n:
        if text.startswith(("$(", "<(", ">("), i):
            end = _balanced(text, i + 1)
            out.append(text[i + 2:end])
            i = end + 1
        elif text[i] == "`":
            end = text.find("`", i + 1)
            if end < 0:
                raise ParseError("unclosed backtick")
            out.append(text[i + 1:end])
            i = end + 1
        elif text[i] == "\\":
            i += 2
        else:
            i += 1
    return out


#: The most values one name, and the most combinations a line's names, are judged with;
#: past either, the names are unseen inside a word
MAX_CHOICES = 24
MAX_COMBINATIONS = 32


def parse(src: str, variables: dict[str, str] | None = None,
          untracked: frozenset[str] = frozenset(),
          hidden: frozenset[str] = frozenset(),
          outer_candidates: frozenset[str] = frozenset(),
          fixed: dict[str, str] | None = None,
          outer_attributed: frozenset[str] = frozenset()) -> Parsed:
    """Split a command line; ParseError when it cannot be split with confidence. A name in
    `untracked` never expands to a value: the line may set it in a way the lexer cannot follow
    (a loop, `read`, `export`, a second assignment). A name the line sets to a value it cannot
    see is HIDDEN everywhere on the line, before its assignment too (a loop runs it again)"""
    fixed = fixed or {}
    lexer = _Lexer(src, variables or {}, untracked, hidden, outer_candidates, fixed,
                   attributed=outer_attributed)
    parsed = lexer.run()
    printed = frozenset((lexer.starts[id(w)], w.raw) for c in parsed.commands
                        if _printer(c.words) for w in c.words[1:] if id(w) in lexer.starts)
    integers = integer_names(src, lexer, printed)
    attributed = frozenset(lexer.attributed)
    line_names = frozenset(set(lexer.int_shapes) | set(lexer.arith_sets) | set(lexer.int_defaults)
                           | set(lexer.assigned))
    unseen, candidates = unseen_names(src, untracked, lexer.assigned, lexer.prefixed, printed)
    # a name whose every value is a known plain word (`for f in a b`, `n=1; n=2`) stays
    # unknown (OPAQUE) here, as on main, and the caller judges the line again once per value
    # (`choices`): `cat ~/.$f/id_ed25519` with `ssh` among them is the key. A name with a
    # value that can steer a path, or too many values, is unseen inside a word
    choices: dict[str, tuple[str, ...]] = {}
    for name in sorted(candidates - lexer.steering - frozenset(fixed)):
        values = tuple(dict.fromkeys(lexer.values.get(name, [OPAQUE])))
        if OPAQUE in values or _LOOP in values or len(values) > MAX_CHOICES:
            lexer.steering.add(name)
        else:
            choices[name] = values
    if math.prod(len(v) for v in choices.values()) > MAX_COMBINATIONS:
        lexer.steering |= set(choices)
        choices = {}
    candidates = ((candidates & frozenset(lexer.steering)) | outer_candidates) - frozenset(fixed)
    if any(_resets_names(c.words) for c in parsed.commands):
        unseen |= frozenset(re.findall(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)", src))
    # `$PWD` is always unseen: a command before the use may change the directory by
    # spellings no reader follows (`c\d`, `c''d`, `eval "c""d ~"`, a function). On the real
    # commands this costs 2 more than leaving it seen on a line of one simple command
    unseen |= frozenset({"PWD"})
    untracked = untracked | {"PWD"}
    unseen -= frozenset(fixed)
    sets = parsed.sets | unseen
    # the first pass knew neither which names are integers nor which are attributed: a line
    # with an arithmetic context is read again with both
    if lexer.ever_hidden or unseen or hidden or candidates or parsed.arith or attributed:
        lexer = _Lexer(src, variables or {}, untracked,
                       frozenset(lexer.ever_hidden | unseen | hidden), candidates, fixed,
                       integers, attributed, line_names)
        lexer.unseen = unseen
        parsed = lexer.run()
    parsed.choices = choices
    parsed.sets = parsed.sets | sets
    if attributed and parsed.arith is None:
        # a subshell, `$(...)`, a backquote, `<(...)` keep the line's arithmetic attributes:
        # each nested body is read again knowing them (`declare -i y; x=$(read y)`)
        for body in parsed.nested:
            try:
                sub = parse(body, variables, untracked, outer_attributed=attributed)
            except ParseError:
                continue  # the caller judges the body on its own and refuses what fails
            if sub.arith:
                parsed.arith = sub.arith
                break
    return parsed


#: What a span read from the raw source may not hold: a quote, an escape, a separator, a brace
#: outside a `${...}`. A match over such text may not be a real expansion (`echo '(('; read i;
#: echo '))'`), and a mention inside a span counts as a read, not a setter
_SPAN_BREAK = re.compile(r"""['"\\`;&|\n{}]""")


def _real_spans(src: str, pattern: str) -> list[tuple[int, int]]:
    """The matches of `pattern` that can only be an expansion: no `_SPAN_BREAK` inside (once
    any plain `${...}` in it is taken out), and not after a backslash. Fail closed: a span
    dropped here only makes a name's mentions count as setters"""
    out = []
    for m in re.finditer(pattern, src):
        body = m.group(0)
        inner = re.sub(r"\$\{[^{}'\"\\`;&|\n]*\}", "", body[2:-1] if body.startswith("${")
                       else body)
        if body.startswith("((") and re.search(r"(?:^|[\s;&|(])for\s*$", src[:m.start()]):
            inner = inner.replace(";", "")  # `for ((i=0; i<3; i++))`: elsewhere a parse error
        if (m.start() and src[m.start() - 1] == "\\") or _SPAN_BREAK.search(inner):
            continue
        out.append((m.start(), m.end()))
    return out


def _arith_spans(src: str) -> list[tuple[int, int]]:
    """Where the arithmetic bodies `((...))` and `$((...))` of a line are"""
    return _real_spans(src, r"\(\((?:[^()]|\([^()]*\))*\)\)")


_WORD_END = " \t\n;&|"


def _int_value(w: Word) -> bool:
    """An assignment word whose value is an integer: the lexer's value is a literal integer,
    or the raw value is exactly one `$((...))` (bare or double-quoted), nothing else"""
    m = re.match(r"[A-Za-z_][A-Za-z0-9_]*=", w.raw)
    a = assignment(w.text)
    if not m or not a:
        return False  # an append (`x+=`), an element (`a[1]=`), a quoted name
    if _INT.fullmatch(a[1]):
        return True
    raw = w.raw[m.end():].rstrip(_WORD_END)  # a word's raw runs to its separator
    if len(raw) > 1 and raw[0] == raw[-1] == '"':
        raw = raw[1:-1]
    return (raw.startswith("$((") and _balanced(raw, 1) == len(raw) - 1
            and _balanced(raw, 2) == len(raw) - 2)


def _int_shapes(words: list[Word]) -> list[tuple[str, bool]]:
    """For each name `assigns` sees set, whether the value is an integer (`_int_value`; a `for`
    over literal integers or a numeric brace range)"""
    pairs = assigns(words)
    texts = [w.text for w in words]
    if len(pairs) == 1 and "for" in texts and texts[texts.index("for") + 2:][:1] == ["in"]:
        loop = words[texts.index("for") + 3:]
        return [(pairs[0][0], bool(loop) and all(
            _INT.fullmatch(w.text) or (w.raw.rstrip(_WORD_END) == w.text and re.fullmatch(
                r"\{-?[0-9]+\.\.-?[0-9]+(?:\.\.-?[0-9]+)?\}", w.text)) for w in loop))]
    names = {name for name, _ in pairs}
    return [(a.group(1), _int_value(w)) for w in words
            if (a := _ASSIGN_NAME.fullmatch(w.text)) and a.group(1) in names]


def _setters(name: str, masked: str, spans: list[tuple[int, int]]) -> int:
    """Every place the line may set `name`: each mention of it that is no read (`$x`, `${x}`,
    a read inside an arithmetic body, an option letter: `sed -n`), and each option word it ends
    (`printf -vx`, `read -ax`)"""
    e = re.escape(name)
    count = len(re.findall(rf"(?<=\s)-[A-Za-z]+{e}(?![A-Za-z0-9_])", masked))
    for m in re.finditer(rf"(?<![A-Za-z0-9_]){e}(?![A-Za-z0-9_])", masked):
        before, after = masked[:m.start()], masked[m.end():]
        if before.endswith(("$", "-")):
            continue
        if re.search(r"\$\{[#!]?$", before):
            count += bool(re.match(r":?=", after))  # `${x:=1}` sets it; any other form reads
            continue
        if any(a <= m.start() < b for a, b in spans) and not (
                _ARITH_WRITE.match(after) or _ARITH_UPDATE.match(after)
                or re.search(r"(?:\+\+|--)\s*$", before)):
            continue
        count += 1
    return count


def integer_names(src: str, lexer: _Lexer, printed: frozenset[tuple[int, str]]
                  ) -> frozenset[str]:
    """Names the line holds as numbers, from the lexer's own words: every value `assigns` saw
    is an integer (`_int_shapes`), every `${x:=...}` default is one, and no other place on the
    line may set the name (`_setters` counts no more than the lexer followed: those, the writes
    of arithmetic, which store numbers only, and the defaults)"""
    masked = _masked(src, printed)
    # a subscript or offset in `${...}` (`${a[i]}`, `${x:n:2}`) reads a name like arithmetic
    spans = _arith_spans(src) + [(m.start(), m.end()) for m in re.finditer(
        r"(?:(?<=^)|(?<=[\s;&|(]))let\s[^;&|\n)]*", src)] + [
        *_real_spans(src, r"\$\{[^{}]*\}")]
    out = set()
    for name in set(lexer.int_shapes) | set(lexer.arith_sets) | set(lexer.int_defaults):
        shapes = lexer.int_shapes.get(name, [])
        followed = len(shapes) + lexer.arith_sets[name] + lexer.int_defaults[name]
        if all(shapes) and _setters(name, masked, spans) <= followed:
            out.add(name)
    return frozenset(out)


def _kept_prefixes(words: list[Word]) -> list[tuple[str, str]]:
    """The `NAME=value` words before a command's program (not after `env`): a special
    builtin keeps them in the shell"""
    i = 0
    while i < len(words) and words[i].text in _RESERVED_LEAD:
        i += 1
    out = []
    while i < len(words) and (a := assignment(words[i].text)):
        out.append((a[0], _exact(words[i].text, a[1])))
        i += 1
    return out if i < len(words) else []


#: A value that cannot steer a path at a part of a word: no `/`, `~`, expansion or glob, and no
#: leading `.` (`a`, `test_agy`, `x.py`, `74`)
_PLAIN = re.compile(r"[A-Za-z0-9_,:+=@%-][A-Za-z0-9_,:+=@%.-]*")
#: Names a command sets without `NAME=`, never followed: their value is unseen at every use.
#: The shell sets some of them to a previous word or a path: `_` (bash and zsh: the last
#: argument of the previous command, `: ~; cat $_/x`), `OLDPWD` (the directory before a `cd`,
#: or the one the session inherited; `PWD` is unseen too, in `parse`), the directory stack
#: (`DIRSTACK`, zsh `dirstack`), and
#: the files and commands being run (`BASH_SOURCE`, `BASH_COMMAND`, `BASH_ARGV0`,
#: `ZSH_SCRIPT`, `ZSH_ARGZERO`, `funcfiletrace`, `funcsourcetrace`). History expansion
#: (`!$`, `!!`) is off in a non-interactive bash or zsh, which the tool shells are
_IMPLICIT = frozenset({"BASH_REMATCH", "MATCH", "match", "MBEGIN", "MEND", "mbegin", "mend",
                       "REPLY", "reply", "OPTARG", "BASH_ARGV", "BASH_ARGC", "argv", "_",
                       "OLDPWD", "DIRSTACK", "dirstack", "BASH_SOURCE", "BASH_COMMAND",
                       "BASH_ARGV0", "ZSH_SCRIPT", "ZSH_ARGZERO", "funcfiletrace",
                       "funcsourcetrace"})
#: Commands after which any name may hold anything: they run a string or a file in this
#: shell (`source`, `.`, `eval`, `trap`, `fc`, `bind -x`, `complete -C`), define what a word
#: runs (`alias`, `enable`, `builtin`, `command`), or change how every expansion splits or
#: globs (`shopt`, `setopt`, `unsetopt`, `emulate`)
_RESETS = frozenset({"source", ".", "eval", "trap", "fc", "bind", "complete", "compctl",
                     "shopt", "setopt", "unsetopt", "emulate", "enable", "builtin", "command",
                     "alias"})


def _printer(words: list[Word]) -> bool:
    """A command that only prints its words and sets no name: `echo`, `printf` without `-v`,
    `print` without `-v`, `-z` or `-s`, as the first word"""
    if not words or words[0].text not in ("echo", "printf", "print"):
        return False
    return not any(re.fullmatch(r"-[A-Za-z]*[vzs][A-Za-z]*", w.text) for w in words[1:]
                   if words[0].text != "echo")


def _resets_names(words: list[Word]) -> bool:
    """The command makes every name of the line unseen: one of `_RESETS`, a nameref
    (`declare -n`, `typeset -n`, `local -n`), or a change to `IFS`"""
    texts = [w.text for w in words]
    while texts and texts[0] in _RESERVED_LEAD:
        texts = texts[1:]
    if any(re.match(r"IFS\+?=", t) for t in texts):
        return True
    while texts and assignment(texts[0]):
        texts = texts[1:]
    if not texts:
        return False
    if texts[0] in _RESETS or (OPAQUE in texts[0] and not texts[0].startswith("((")):
        return True
    return texts[0] in _TYPESET_WORDS and any(
        re.fullmatch(r"[-+][A-Za-z]*n[A-Za-z]*", t) for t in texts[1:])


def _masked(src: str, printed: frozenset[tuple[int, str]]) -> str:
    """The line with each quoted word a printer prints (`echo "n jobs"`) blanked: it sets no
    name. Any other quoted string may be run in this shell (`trap 'x=~' EXIT`) and still counts"""
    chars = list(src)
    for start, raw in printed:
        for m in re.finditer(r"""(["'])(?:(?!\1)[^\\]|\\.)*\1""", raw):
            if "$" not in m.group(0) and "`" not in m.group(0) and src.startswith(
                    m.group(0), start + m.start()):
                chars[start + m.start():start + m.end()] = " " * len(m.group(0))
    return "".join(chars)


def unseen_names(src: str, untracked: frozenset[str], assigned: Counter[str],
                 prefixed: Counter[str] | None = None,
                 printed: frozenset[tuple[int, str]] = frozenset()
                 ) -> tuple[frozenset[str], frozenset[str]]:
    """Names the line expands that appear bare more often than `assigns` saw them set (or at
    all, when seeded and `untracked`): the rest may set them in a way the lexer does not follow
    (`read NAME`, `printf -v NAME`, `${NAME:=x}`, `mapfile NAME`, `getopts o NAME`,
    `eval NAME=...`, a mention in a string). Their value is unseen"""
    out: set[str] = set()
    maybe: set[str] = set()
    masked = _masked(src, printed)
    spans = _arith_spans(src)
    for name in set(re.findall(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)", src)) | untracked:
        e = re.escape(name)
        # where a name can be set: a whole word, quoted or not (`read x`, `getopts o 'x'`),
        # before `=`, `+=` or `[` (`x=`, `eval x=`, `((x=1))`), or `${x:=` / `${x=`
        # inside an arithmetic body only an assignment sets it (`((x=1))`, `((x++))`), not a
        # read (`(( x > 1 ))`)
        settable = sum(
            1 for m in re.finditer(rf"(?:(?<=^)|(?<=[\s;&|(`'\"\\])){e}(?=$|[\s;&|)`'\"=+\[])",
                                   masked)
            if not any(a <= m.start() < b for a, b in spans)
            or re.match(r"\s*(?:\[[^]]*\]\s*)?(?:[-+*/%&|^]|<<|>>)?=(?!=)|\s*(?:\+\+|--)",
                        masked[m.end():])
            or re.search(r"(?:\+\+|--)\s*$", masked[:m.start()])) + len(
                re.findall(rf"\$\{{{e}:?=", src))
        # more setters than `assigns` followed: its value is unseen. Every setter followed but
        # the lexer cannot tell which one holds (set twice, in a branch, a subshell, a
        # loop): a candidate, one of the values the guard judged
        if settable > assigned[name]:
            out.add(name)
        elif name in untracked and settable > (prefixed or Counter())[name]:
            maybe.add(name)  # a prefix assignment (`env -i HOME=$HOME cmd`) leaves the name
    return frozenset(out), frozenset(maybe)


def unstable_names(src: str, seeded: frozenset[str] = frozenset()) -> frozenset[str]:
    """Names the line expands whose value the lexer cannot follow: any name that appears
    bare (not as `$NAME` / `${NAME}`) more than once, a seeded name that appears bare at all,
    and a name whose one bare appearance is not a `NAME=value` assignment (`for NAME in`,
    `read NAME`, `export NAME=`, `${NAME:=x}`...)"""
    names = set(re.findall(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)", src))
    if "~" in src:
        names.add("HOME")
    out = set()
    for name in names:
        e = re.escape(name)
        total = len(re.findall(rf"(?<![A-Za-z0-9_]){e}(?![A-Za-z0-9_])", src))
        refs = len(re.findall(rf"\$(?:{e}(?![A-Za-z0-9_])|\{{{e}\}})", src))
        bare = total - refs
        if bare == 0:
            continue
        simple = re.findall(rf"(?:^|[\s;&|(]){e}\+?=", src)
        if name in seeded or bare > 1 or len(simple) != 1:
            out.add(name)
    return frozenset(out)


def _brace_scan(raw: str):
    """The unquoted, unescaped `{` and `}` of a word's source, with for each `{` whether an
    unescaped, unquoted `$` right before it opens a parameter (`${x}`), and the unquoted `,` and
    `..`. Quotes, escapes, `$(...)`, `$((...))` and backquotes are skipped: what is inside a
    substitution is a command of its own, checked on its own. Yields (index, char, param)"""
    i, n = 0, len(raw)
    escaped_at = -2  # index of the last character an escape consumed
    while i < n:
        c = raw[i]
        if c == "\\":
            escaped_at = i + 1
            i += 2
            continue
        if c == "'":
            end = raw.find("'", i + 1)
            i = n if end < 0 else end + 1
            continue
        if c == '"':
            i += 1
            while i < n and raw[i] != '"':
                i += 2 if raw[i] == "\\" else 1
            i += 1
            continue
        if c == "`":
            j = i + 1
            while j < n and raw[j] != "`":
                j += 2 if raw[j] == "\\" else 1
            i = j + 1
            continue
        if c == "$" and raw.startswith("(", i + 1):
            depth, j = 0, i + 1
            while j < n:
                if raw[j] == "\\":
                    j += 2
                    continue
                depth += (raw[j] == "(") - (raw[j] == ")")
                if depth == 0:
                    break
                j += 1
            i = j + 1
            continue
        if c in "{},.":
            param = (c == "{" and i > 0 and raw[i - 1] == "$" and escaped_at != i - 1)
            yield i, c, param
        i += 1


def brace_expansion(raw: str) -> bool:
    """Whether a word's source holds a brace expansion the shell performs: an unquoted `{`
    with an unquoted `,` or `..` before its `}` (`{a,b}`, `{1..3}`); `${x,,}` and gh's
    placeholders (`{owner}`) are none, while `\\${a,b}` (a literal `$`) is one. One pass"""
    frames: list[list[bool]] = []  # [opens a parameter, holds a separator]
    last_dot = -2
    for i, c, param in _brace_scan(raw):
        if c == "{":
            frames.append([param, False])
        elif c == "}" and frames:
            is_param, sep = frames.pop()
            if sep and not is_param:
                return True
        elif frames and (c == "," or (c == "." and last_dot == i - 1)):
            frames[-1][1] = True
        if c == ".":
            last_dot = i
    return False


def unproven_braces(raw: str) -> bool:
    """A second, cruder reading for defense in depth: an unquoted, unescaped `{` that opens no
    parameter and is not proven literal. Proven literal, as bash and zsh both read it: a `{`
    with no unquoted `}` after it (`{a,b`), and a group holding no `,` and no `..` anywhere in
    its source, quoted or not (`{}`, `{a}`, `{owner}`)"""
    marks = list(_brace_scan(raw))
    for k, (i, c, param) in enumerate(marks):
        if c != "{" or param:
            continue
        depth = 0
        for j, d, _ in marks[k:]:
            depth += (d == "{") - (d == "}")
            if depth == 0:
                group = raw[i:j + 1]
                if "," in group or ".." in group:
                    return True
                break
    return False

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
