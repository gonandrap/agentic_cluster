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

import re
from dataclasses import dataclass, field

#: Stands in a word for an expansion whose value the lexer cannot know
OPAQUE = "\x00"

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


class ZshSyntax(ParseError):
    """A construct zsh reads differently from POSIX sh, in a way that can run code or name a
    program (module docstring): refused, never a mention scan"""


#: Reserved words after which a `(` opens a subshell (`time` is one in bash and zsh)
#: What an arithmetic body may hold once its substitutions are taken out; two operands side by
#: side (`git push`) are no arithmetic, and a shell may then run the body as a command
_ARITH = re.compile(r"[\w\s+\-*/%<>=!&|^~?:,()\[\].#$@]*")
_ARITH_SIDE = re.compile(r"[\w\].$@#]\s+[\w$@#]")


_SUBSHELL_AFTER = frozenset({"if", "then", "else", "elif", "while", "until", "do", "!", "{",
                             "time"})

#: zsh's expansions that bash has not: flags, `~`/`=`/`^`/`+` forms, nested, `$[...]`
ZSH_DOLLAR = re.compile(r"\$\{[(~=^+$]|\$[~=^+][A-Za-z_{(]|\$\[")


@dataclass
class Word:
    text: str  # dequoted, known expansions applied, OPAQUE where unknown
    raw: str   # the source text of the word
    glob: bool = False  # an unquoted `*`, `?` or `[`: the shell expands it
    # an array assignment's elements (`a=(x y)`), each judged as a path word
    elements: tuple["Word", ...] = ()
    # an array the guard cannot read element by element (`read -a`, an element it cannot
    # make exactly): refused where a path must be judged
    unseen: bool = False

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
    heredocs: list[str] = field(default_factory=list)


@dataclass
class Parsed:
    commands: list[Command]
    nested: list[str]          # command strings inside substitutions, to check in turn
    separators: list[str]      # operators seen between commands, in order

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


#: A use of an array as a whole word whose words the guard can make exactly: `"${a[@]}"`,
#: `${a[@]}`, `$a`, `${a}` (every element: zsh's `$a`, a superset of bash's), `${a[N]}`
_ARRAY_USE = re.compile(r'(?P<q>"?)\$(?:\{(?P<n>[A-Za-z_]\w*)(?:\[(?P<i>@|\d+)\])?\}|'
                        r'(?P<m>[A-Za-z_]\w*))(?P=q)')
#: An element the guard reads exactly: a plain path word, `~` only as `~` or `~/...`
_PLAIN_ELEMENT = re.compile(r"(?:~(?=/|$))?[\w./@%+,:=-]*")


class _Lexer:
    def __init__(self, src: str, variables: dict[str, str], untracked: frozenset[str]):
        self.s = src
        self.n = len(src)
        self.i = 0
        self.vars = {k: v for k, v in variables.items() if k not in untracked}
        self.untracked = untracked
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
        # name: its elements, or None when the guard cannot read them exactly
        self.arrays: dict[str, tuple[Word, ...] | None] = {}
        self.array_parts: list[str] = []  # names of arrays the word being made uses
        self.elements: tuple[Word, ...] = ()  # of the array assignment in this word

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
        word = Word("".join(self.buf), self.s[self.word_start:self.i], self.glob_in_word,
                    self.elements)
        words = self.array_words(word)
        quoted = self.quoted_in_word
        self.buf, self.started, self.quoted_in_word = [], False, False
        self.glob_in_word = False
        self.array_parts, self.elements = [], ()
        if self.pending_heredoc is None and self.pending_redirect is None and words:
            self.cmd.words.extend(words)
            return
        if words is not None and len(words) != 1:
            word.unseen = True  # a redirection to several words, or to none
        elif words:
            word = words[0]
        if self.pending_heredoc is not None:
            strip = self.pending_heredoc == "<<-"
            self.pending_heredoc = None
            self.heredocs.append((word.text, strip, not quoted, self.cmd))
        elif self.pending_redirect is not None:
            self.cmd.redirects.append(Redirect(self.pending_redirect, word))
            self.pending_redirect = None
        else:
            self.cmd.words.append(word)

    def array_words(self, word: Word) -> list[Word] | None:
        """The words a word using an array makes; None when it uses none. Only a whole-word
        use in an exact shape (`_ARRAY_USE`) of an array known exactly makes its elements
        (`${a[N]}` only of a one-element array: bash and zsh number them apart); any other is
        one word marked `unseen`"""
        if not self.array_parts:
            return None
        m = _ARRAY_USE.fullmatch(word.raw)
        name = m and (m.group("n") or m.group("m"))
        els = self.arrays.get(name) if name and self.array_parts == [name] else None
        if m is None or els is None or (m.group("i") or "@").isdigit() and len(els) != 1:
            return [Word(word.text, word.raw, word.glob, unseen=True)]
        return [Word(e.text, word.raw) for e in els]

    def end_command(self, sep: str) -> None:
        self.end_word()
        if self.pending_redirect is not None or self.pending_heredoc is not None:
            raise ParseError("redirection without a target")
        cmd = self.cmd
        if cmd.words or cmd.redirects or cmd.heredocs:
            self.commands.append(cmd)
            # `NAME=value` alone sets a shell variable later words may expand
            if cmd.words and all(assignment(w.text) for w in cmd.words):
                for w in cmd.words:
                    name, value = assignment(w.text) or ("", "")
                    if OPAQUE in value or name in self.untracked:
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
                    self.add(self.vars.get("HOME", OPAQUE))
                elif nxt in "+-" and after in _TILDE_END:
                    self.add(OPAQUE)  # `~+` / `~-`: the working directory, the previous one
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
            raise ParseError("here-document without a body")
        if self.pending_heredoc is not None:
            raise ParseError("here-document without a delimiter")
        return Parsed(self.commands, self.nested, [x for x in self.separators[:-1]])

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
        self.i += len(op)
        self.end_command(op)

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
        # the elements, read as the words of a command line: `~`, variables, quotes as an
        # argument word has them; braces and globs are left to the guard, as for an argument
        inner = _Lexer(body, self.vars, self.untracked)
        inner.arrays = self.arrays
        parsed = inner.run()
        if any(c.redirects or c.heredocs for c in parsed.commands):
            raise ParseError("a redirection in an array")
        elements = tuple(w for c in parsed.commands for w in c.words)
        # known only when the line sets the name in no other way (`untracked`: a second
        # assignment, `a[1]=`, `a+=`, `read -a`, `for a`, `unset a`...) and every element is a
        # plain path word
        m = _ARRAY.fullmatch("".join(self.buf))
        name = m.group(1) if m else ""
        exact = "+=" not in (m.group(0) if m else "+=") and name not in self.untracked and all(
            OPAQUE not in w.text and _PLAIN_ELEMENT.fullmatch(w.raw) for w in elements)
        self.arrays[name] = elements if exact else None
        self.elements = elements
        self.add(OPAQUE)
        self.i = end + 1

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
        elif nxt == "{":
            end = s.find("}", i + 2)
            if end < 0:
                raise ParseError("unclosed ${")
            inner = s[i + 2:end]
            use = re.match(r"([A-Za-z_][A-Za-z0-9_]*)(\[)?", inner)
            if use and (use.group(1) in self.arrays or use.group(2)):
                # an array, or a subscript: what it makes is judged in `array_words`
                self.array_parts.append(use.group(1))
                if "$" in inner or "`" in inner:
                    self.nest(inner)
                self.add(OPAQUE, quoted=in_dq)
            elif _NAME.fullmatch(inner) and inner in self.vars:
                self.add(self.vars[inner], quoted=in_dq)
            else:
                if "$" in inner or "`" in inner:
                    self.nest(inner)
                self.add(OPAQUE, quoted=in_dq)
            self.i = end + 1
        elif nxt == "'" and not in_dq:
            self.i = i + 2
            self.add(self.ansi_c(), quoted=True)
        elif nxt == '"' and not in_dq:
            self.i = i + 1
            self.double_quoted()
        else:
            m = _NAME.match(s, i + 1)
            if m:
                name = m.group(0)
                if name in self.arrays:
                    self.array_parts.append(name)
                    self.add(OPAQUE, quoted=in_dq)
                else:
                    self.add(self.vars[name] if name in self.vars else OPAQUE, quoted=in_dq)
                self.i = m.end()
            elif nxt and (nxt.isdigit() or nxt in "@*#?$!-"):
                self.add(OPAQUE, quoted=in_dq)
                self.i = i + 2
            else:
                self.add("$", quoted=in_dq)
                self.i = i + 1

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
                elif m and e == "x":
                    out.append(chr(int(m.group(1), 16)))
                    self.i += 1 + len(m.group(0))
                elif m:
                    out.append(chr(int(m.group(1), 8)))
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
        self.i = j + 1

    def arithmetic(self, body: str, loop: bool = False) -> bool:
        """An arithmetic body (`$(( ))`, `(( ))`, `for (( ))`) is not shell source: only the
        substitutions in it run, and those are nested. A body that cannot be arithmetic (two
        operands side by side, `;`, a quote: `$((git push))`) is one bash and zsh may run as a
        command instead, so it is nested whole as shell source, as before. True if arithmetic"""
        subs: list[str] = []
        flat: list[str] = []
        j, n = 0, len(body)
        while j < n:
            c = body[j]
            if c == "$" and ZSH_DOLLAR.match(body, j):
                raise ZshSyntax(f"the zsh expansion {body[j:j + 3]!r}")
            if body.startswith("$((", j) and _balanced(body, j + 2) == _balanced(body, j + 1) - 1:
                end = _balanced(body, j + 1)
                self.arithmetic(body[j + 3:end - 1])  # nested: its own substitutions
                flat.append("0")
                j = end + 1
            elif body.startswith("$(", j):
                end = _balanced(body, j + 1)
                subs.append(body[j + 2:end])
                flat.append("0")
                j = end + 1
            elif c == "`":
                end = body.find("`", j + 1)
                while end > 0 and body[end - 1] == "\\":
                    end = body.find("`", end + 1)
                if end < 0:
                    raise ParseError("unclosed backquote")
                subs.append(body[j + 1:end])
                flat.append("0")
                j = end + 1
            elif body.startswith("${", j):
                end = body.find("}", j + 2)
                if end < 0:
                    raise ParseError("unclosed ${")
                inner = body[j + 2:end]
                if "$" in inner or "`" in inner:
                    subs.append(inner)
                flat.append("0")
                j = end + 1
            else:
                flat.append(c)
                j += 1
        pieces = "".join(flat).split(";") if loop else ["".join(flat)]
        arith = len(pieces) in (1, 3) and all(
            _ARITH.fullmatch(t) and not _ARITH_SIDE.search(t) for t in pieces)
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
            found = False
            while self.i < self.n:
                end = self.s.find("\n", self.i)
                line = self.s[self.i:] if end < 0 else self.s[self.i:end]
                self.i = self.n if end < 0 else end + 1
                if (line.lstrip("\t") if strip else line) == delim:
                    found = True
                    break
                lines.append(line)
            if not found:
                raise ParseError(f"here-document not closed by {delim!r}")
            body = "\n".join(lines)
            cmd.heredocs.append(body)
            # `\$[` is a literal `$[` in an unquoted here-document; `\\$[` is not
            if expand and ZSH_DOLLAR.search(re.sub(r"\\.", "", body, flags=re.S)):
                raise ZshSyntax("a zsh expansion in a here-document")
            if expand:
                for sub in substitutions(body):
                    self.nest(sub)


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


def parse(src: str, variables: dict[str, str] | None = None,
          untracked: frozenset[str] = frozenset()) -> Parsed:
    """Split a command line; ParseError when it cannot be split with confidence. A name in
    `untracked` never expands to a value: the line may set it in a way the lexer cannot follow
    (a loop, `read`, `export`, a second assignment)"""
    return _Lexer(src, variables or {}, untracked).run()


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
        # a use: `$a`, `${a}`, `${a[...]}`, `${#a}`, `${#a[...]}` sets nothing
        refs = len(re.findall(rf"\$(?:{e}(?![A-Za-z0-9_])|\{{#?{e}[}}\[])", src))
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
