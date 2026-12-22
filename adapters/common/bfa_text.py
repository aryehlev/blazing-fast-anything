"""The source text of a program, read just far enough to edit it safely.

One reader for every language but Python (which has `ast`): it knows the
language's comments, strings, regular expressions and brackets, and finds the
functions of a file, where they begin and end, and their statements. It does
not understand expressions, and it does not guess: text it cannot read with
certainty raises `Unreadable`, and nothing is changed then.

    t = Text(source, "go")
    t.functions            [Fn], in the order of the file, nested ones included
    diff(old, new, lang)   which functions two versions of a file differ in
    replace(t, fn, new)    the file with another definition of `fn`
"""

import bisect
import re


class Unreadable(ValueError):
    """Text this reader does not understand."""


class Tok:
    """kind: word, num, str, op, pp (a preprocessor line) or html (outside of <?php ?>)."""
    __slots__ = ("kind", "text", "start", "end", "line", "nl")

    def __init__(self, kind, text, start, end, line, nl):
        self.kind, self.text, self.start, self.end, self.line = kind, text, start, end, line
        self.nl = nl  # the first token of its line

    def __repr__(self):
        return f"{self.kind}:{self.text!r}@{self.line}"


OPEN = {"(": ")", "[": "]", "{": "}"}
CLOSE = {v: k for k, v in OPEN.items()}
_WORD = r"[^\W\d]\w*"
_NUM = (r"(?:0[xX][\da-fA-F_]+(?:\.[\da-fA-F_]+)?(?:[pP][+-]?\d+)?"
        r"|\d[\d_]*(?:\.(?:\d[\d_]*|(?![\w.])))?(?:[eE][+-]?\d[\d_]*)?|\.\d[\d_]*(?:[eE][+-]?\d[\d_]*)?)\w*")
_OPS = ["<<=", ">>=", "...", "&&", "||", "==", "!=", "<=", ">=", "++", "--", "+=", "-=", "*=", "/=", "%=", "&=", "|=",
        "^=", "<<", ">>", "::", "->"]


class Syntax:
    comment = r"//[^\n]*|/\*.*?\*/"
    strings = r'"(?:[^"\\\n]|\\.)*"'
    word = _WORD
    num = _NUM
    ops = ()
    nested_comments = False
    newline = False         # a newline can end a statement,
    open_words = set()      # but not after these words
    preprocessor = False
    member = {"."}          # what stands before the name of a member
    control = {"if", "for", "while", "switch", "catch", "else", "do", "try", "finally", "return"}
    loops = {"for", "while"}

    def __init__(self, name):
        self.name = name
        ops = sorted(set(_OPS) | set(self.ops), key=len, reverse=True)
        self.master = re.compile(
            rf"(?P<ws>(?:\s|\\\r?\n)+)|(?P<comment>{self.comment})|(?P<str>{self.strings})|(?P<num>{self.num})"
            rf"|(?P<word>{self.word})|(?P<op>{'|'.join(map(re.escape, ops))}|[^\w\s\"'`])", re.S)

    def special(self, s, i, r):
        """(kind, end) of something the regular expressions do not cover at `i`, or None. `r`: the Reader."""
        return None


class JavaScript(Syntax):
    strings = r'"(?:[^"\\\n]|\\.)*"|' r"'(?:[^'\\\n]|\\.)*'"
    word = r"#?(?:[^\W\d]|\$)[\w$]*"
    ops = ("===", "!==", "**", "**=", "=>", "?.", "??", "??=", "&&=", "||=", ">>>", ">>>=")
    newline = True
    open_words = {"in", "of", "instanceof", "new", "typeof", "extends", "const", "let", "var", "function", "else", "do", "case",
                  "await", "delete", "void", "import", "export", "as", "async", "class"}
    member = {".", "?."}
    regex = re.compile(r"/(?![*/])(?:[^/\\\n\[]|\\.|\[(?:[^\]\\\n]|\\.)*\])+/[a-z]*")
    before_operand = {"return", "typeof", "case", "in", "of", "delete", "void", "throw", "new", "else", "do", "instanceof",
                      "yield", "await", "extends", "default"}

    def special(self, s, i, r):
        c = s[i]
        if c == "`":
            return "str", r.quoted(i + 1, "`", "${")
        if c == "/" and not s.startswith(("//", "/*"), i) and self.operand(r):
            m = self.regex.match(s, i)
            if not m:
                raise Unreadable(f"line {r.line}: a regular expression that does not end")
            return "str", m.end()
        if i == 0 and s.startswith("#!"):
            return "comment", (s.find("\n") + len(s)) % len(s) if "\n" in s else len(s)
        if c == "<" and self.name == "javascript" and self.operand(r) and re.match(r"<(?:[A-Za-z]|>)", s[i:i + 2]):
            raise Unreadable(f"line {r.line}: JSX")
        return None

    def operand(self, r):
        """Whether an expression can begin here (then `/` begins a regular expression)."""
        if not r.toks:
            return True
        t = r.toks[-1]
        if t.kind == "word":
            return t.text in self.before_operand and not (len(r.toks) > 1 and r.toks[-2].text in (".", "?."))
        if t.kind != "op":
            return False
        if t.text == ")":
            before = r.before_pair(len(r.toks) - 1)
            return before is not None and before.text in ("if", "while", "for", "with")
        if t.text == "}":
            before = r.before_pair(len(r.toks) - 1)
            return before is None or before.text not in ("=", "(", ",", ":", "return", "[", "?")
        return t.text not in ("]", "++", "--")


class Php(Syntax):
    comment = r"(?://|#(?!\[))(?:(?!\?>)[^\n])*|/\*.*?\*/"
    strings = r"'(?:[^'\\]|\\.)*'"
    word = r"\$?" + _WORD
    ops = ("===", "!==", "<=>", "**", "**=", "=>", "?->", "??", "??=", ".=", "<>")
    member = {"->", "?->", "::"}
    control = Syntax.control | {"foreach", "elseif", "declare"}
    loops = {"for", "while", "foreach"}

    def special(self, s, i, r):
        if i == 0 or s.startswith("?>", i):
            m = re.compile(r"<\?(?:php\b|=)", re.I).search(s, i)
            return "html", m.end() if m else len(s)
        if s[i] in '"`':
            return "str", r.quoted(i + 1, s[i], "{$")
        m = re.compile(r"<<<[ \t]*(\"|'|)(\w+)\1\r?\n").match(s, i)
        if m:
            end = re.compile(rf"^[ \t]*{m[2]}\b", re.M).search(s, m.end())
            if not end:
                raise Unreadable(f"line {r.line}: a heredoc that does not end")
            return "str", end.end()
        return None


class Go(Syntax):
    strings = r'"(?:[^"\\\n]|\\.)*"|`[^`]*`|' r"'(?:[^'\\\n]|\\[^\n][^'\n]*)'"
    ops = (":=", "<-", "&^", "&^=")
    newline = True
    open_words = {"func", "if", "for", "switch", "select", "case", "default", "else", "go", "defer", "range", "import", "package",
                  "var", "const", "type", "struct", "interface", "map", "chan"}
    control = {"if", "for", "switch", "select", "else", "return", "go", "defer"}
    loops = {"for"}


class Java(Syntax):
    strings = r'"""(?:[^\\]|\\.)*?"""|"(?:[^"\\\n]|\\.)*"|' r"'(?:[^'\\\n]|\\[^\n][^'\n]*)'"
    word = r"(?:[^\W\d]|\$)[\w$]*"
    ops = (">>>", ">>>=")
    control = Syntax.control | {"synchronized"}


class CSharp(Syntax):
    strings = r"'(?:[^'\\\n]|\\[^\n][^'\n]*)'"
    word = r"@?" + _WORD
    ops = ("=>", "?.", "??", "??=", "..", ">>>")
    member = {".", "?.", "::"}
    preprocessor = True
    control = Syntax.control | {"foreach", "using", "lock", "fixed", "checked", "unchecked", "unsafe"}
    loops = {"for", "while", "foreach"}

    def special(self, s, i, r):
        m = re.compile(r'(\$*)(@?)(\$?)("+)').match(s, i)
        if not m or s[i] == "@" and not m[4]:
            return None
        dollars, verbatim, quotes = len(m[1] + m[3]), bool(m[2]), len(m[4])
        if quotes >= 3 and not verbatim:
            end = s.find('"' * quotes, m.end())
            if end < 0:
                raise Unreadable(f"line {r.line}: a string that does not end")
            while s.startswith('"', end + quotes):
                end += 1
            return "str", end + quotes
        i = m.start(4) + 1
        if dollars:
            return "str", r.quoted(i, '"', "{", doubled="{", verbatim=verbatim)
        end = re.compile(r'(?:[^"]|"")*"(?!")' if verbatim else r'(?:[^"\\\n]|\\.)*"', re.S).match(s, i)
        if not end:
            raise Unreadable(f"line {r.line}: a string that does not end")
        return "str", end.end()


class C(Syntax):
    strings = r"""(?:u8|[uUL])?"(?:[^"\\\n]|\\.)*"|(?:u8|[uUL])?'(?:[^'\\\n]|\\[^\n][^'\n]*)'"""
    num = r"\.?\d(?:'?\w|\.(?=\w)|(?<=[eEpP])[+-])*"
    member = {".", "->", "::"}
    preprocessor = True


class Cpp(C):
    strings = r"""(?:u8|[uUL])?R"(?P<raw>[^\s()\\]{0,16})\(.*?\)(?P=raw)"|""" + C.strings
    ops = ("<=>", "->*", ".*")


class Rust(Syntax):
    comment = r"//[^\n]*"
    strings = (r"""(?:br|cr|r)(?P<raw>#*)".*?"(?P=raw)|(?:b|c)?"(?:[^"\\]|\\.)*"|"""
               r"""b?'(?:[^'\\\n]|\\(?:x[\da-fA-F]{2}|u\{[^}]*\}|.))'""")
    word = r"(?:r#)?" + _WORD
    ops = ("=>", "..", "..=", "->")
    member = {".", "::"}
    control = {"if", "for", "while", "loop", "match", "else", "unsafe", "return"}
    loops = {"for", "while", "loop"}

    def special(self, s, i, r):
        if s.startswith("/*", i):
            depth, k = 0, i
            for m in re.compile(r"/\*|\*/").finditer(s, i):
                depth, k = depth + (1 if m[0] == "/*" else -1), m.end()
                if not depth:
                    return "comment", k
            raise Unreadable(f"line {r.line}: a comment that does not end")
        if s[i] == "'":
            m = re.compile(rf"'{_WORD}(?!')").match(s, i)
            if m:
                return "op", m.end()  # a lifetime or a label
        return None


class R(Syntax):
    comment = r"#[^\n]*"
    strings = r'"(?:[^"\\]|\\.)*"|' r"'(?:[^'\\]|\\.)*'"
    word = r"(?:[^\W\d_]|\.(?!\d))[\w.]*|`(?:[^`\\]|\\.)*`"
    ops = ("<-", "<<-", "->>", "|>", ":=", ":::")
    member = {"$", "@", "::", ":::"}
    newline = True
    open_words = {"function", "else", "in", "repeat"}
    control = {"if", "for", "while", "repeat", "else", "function", "return"}
    loops = {"for", "while", "repeat"}

    def special(self, s, i, r):
        m = re.compile(r"[rR](\"|')(-*)([(\[{])").match(s, i)
        if m:
            end = s.find({"(": ")", "[": "]", "{": "}"}[m[3]] + m[2] + m[1], m.end())
            if end < 0:
                raise Unreadable(f"line {r.line}: a string that does not end")
            return "str", end + 2 + len(m[2])
        m = re.compile(r"%[^%\n]*%").match(s, i)
        return ("op", m.end()) if m else None


class Lua(Syntax):
    comment = r"--(?!\[=*\[)[^\n]*"
    strings = r'"(?:[^"\\\n]|\\.)*"|' r"'(?:[^'\\\n]|\\.)*'"
    ops = ("~=", "..", "//")
    member = {".", ":"}
    newline = True
    open_words = {"and", "or", "not", "in", "local", "function", "then", "else", "do", "repeat"}
    control = {"if", "for", "while", "repeat", "else", "elseif", "do", "return", "until", "then"}
    loops = {"for", "while", "repeat"}

    def special(self, s, i, r):
        m = re.compile(r"(--)?\[(=*)\[").match(s, i)
        if not m:
            return ("comment", (s.find("\n") + len(s)) % len(s)) if i == 0 and s[0] == "#" and "\n" in s else None
        end = s.find(f"]{m[2]}]", m.end())
        if end < 0:
            raise Unreadable(f"line {r.line}: a long bracket that does not end")
        return "comment" if m[1] else "str", end + 2 + len(m[2])


class Ruby(Syntax):
    comment = r"#[^\n]*"
    strings = r"'(?:[^'\\]|\\.)*'"
    word = r"(?:@@?|\$)?" + _WORD + r"(?:[?!](?![=~])|[?!](?===|=~|=>))?|\$(?:\d+|-\w|[^\w\s])"
    ops = ("===", "**", "**=", "=>", "&.", "&&=", "||=", "<=>", "=~", "!~", "..")
    member = {".", "&.", "::"}
    newline = True
    open_words = {"and", "or", "not", "in", "if", "unless", "while", "until", "then", "else", "do", "when"}
    control = {"if", "unless", "while", "until", "for", "case", "begin", "else", "elsif", "ensure", "rescue", "return",
               "when", "in", "then", "do"}
    loops = {"while", "until", "for"}
    before_operand = {"return", "if", "unless", "while", "until", "and", "or", "not", "when", "in", "case", "then", "else",
                      "elsif", "do", "begin", "yield", "break", "next", "ensure", "rescue"}
    pairs = {"(": ")", "[": "]", "{": "}", "<": ">"}
    # What `def` can define: a name, one that ends in `=`, or an operator.
    defined = re.compile(rf"{_WORD}(?:[?!](?!=)|=(?![=~>]))?|\[\]=?|\*\*|<=>|===?|=~|![=~]?|<<|>>|<=|>=|[+\-~]@?|[*/%<>&|^`]")
    char = re.compile(r"\?(?:\\(?:u\{[^}]*\}|u[\da-fA-F]{4}|x[\da-fA-F]{1,2}|[0-7]{1,3}|(?:[CM]-|c)+\\?.|.)|[^\s\\](?!\w))")

    def special(self, s, i, r):
        c = s[i]
        if r.toks and (r.toks[-1].text == "def" and not (len(r.toks) > 1 and r.toks[-2].text == ".")
                       or r.toks[-1].text in (".", "::") and len(r.toks) > 2 and r.toks[-3].text == "def"
                       and r.toks[-1].start == r.toks[-2].end):
            m = self.defined.match(s, i)
            if m:
                return "word", m.end()
        at_line = i == 0 or s[i - 1] == "\n"
        if at_line and re.compile(r"__END__(?:\r?\n|$)").match(s, i):
            return "comment", len(s)
        if at_line and s.startswith("=begin", i):
            m = re.compile(r"^=end\b[^\n]*", re.M).search(s, i)
            if not m:
                raise Unreadable(f"line {r.line}: a comment that does not end")
            return "comment", m.end()
        if c in '"`':
            return "str", r.quoted(i + 1, c, "#{")
        if c == ":" and s.startswith(':"', i) and (not r.toks or r.toks[-1].text != "?" or self.space(s, i)):
            return "str", r.quoted(i + 2, '"', "#{")
        if c == ":" and not s.startswith("::", i):
            m = re.compile(rf":(?:{_WORD}[?!=]?(?![=~>])|{_WORD}[?!]?|\[\]=?|\*\*|<=>|===?|=~|!=|![~]?|<<|>>|<=|>=|[+\-~]@?|[*/%<>&|^`]"
                           rf"|@@?{_WORD}|\${_WORD})").match(s, i)
            if m and not (i and (s[i - 1].isalnum() or s[i - 1] in "_?!)]}\"'")):
                return "str", m.end()
        m = re.compile(rf"{_WORD}[?!]?:(?!:)").match(s, i)
        if m and not (i and s[i - 1] in ".@$") and not (r.toks and r.toks[-1].text == "?" and not m[0][:-1] in ("if", "end")):
            return "str", m.end()  # a label: `key: value`
        operand = self.operand(s, i, r)
        if c == "?" and operand:
            m = self.char.match(s, i)
            if m:
                return "str", m.end()
        if c == "/" and operand:
            return "str", re.compile(r"[a-z]*").match(s, r.quoted(i + 1, "/", "#{")).end()
        if c == "%" and operand:
            m = re.compile(r"%([qQwWiIrsx]?)([^\w\s=])").match(s, i) or re.compile(r"%([qQwWiIrsx])([^\w\s])").match(s, i)
            if m:
                close = self.pairs.get(m[2], m[2])
                end = r.quoted(m.end(), close, None if m[1] in tuple("qwis") else "#{", nest=m[2] if m[2] != close else None)
                return "str", re.compile(r"[a-z]*" if m[1] == "r" else "").match(s, end).end()
        if c == "<":
            m = re.compile(r"<<([~-]?)(?:([\"'`])([^\n]+?)\2|([^\W\d]\w*))").match(s, i)
            if m and (operand or m[1] and not self.space(s, m.end() - 1)) and (m[1] or m[2] or m[4].isupper()) \
                    and not (r.toks and r.toks[-1].text == "class"):
                r.heredocs.append((m[3] or m[4], bool(m[1])))
                return "str", m.end()
        return None

    @staticmethod
    def space(s, i):
        return i > 0 and s[i - 1].isspace()

    def operand(self, s, i, r):
        """Whether an operand can begin here, as Ruby itself guesses from the spaces around."""
        if not r.toks:
            return True
        t = r.toks[-1]
        if "\n" in s[t.end:i]:
            return True
        if t.kind == "word":
            if len(r.toks) > 1 and r.toks[-2].text in (".", "&.", "def"):
                return self.space(s, i) and i + 1 < len(s) and not s[i + 1].isspace()
            if t.text in self.before_operand:
                return True
            return self.space(s, i) and i + 1 < len(s) and not s[i + 1].isspace() and t.text[0] not in "@$" \
                and not r.known_local(t.text)
        if t.kind == "str" and t.text.endswith(":"):
            return True
        return t.kind == "op" and t.text not in (")", "]", "}")


class Reader:
    def __init__(self, src, syntax, i=0, line=1, hole=False):
        self.s, self.syntax, self.toks, self.line = src, syntax, [], line
        self.stack = []     # [index of an open bracket]
        self.mate = {}
        self.heredocs = []
        self.end = self.run(i, hole)

    def before_pair(self, k):
        """The token before the bracket that token `k` closes."""
        o = self.mate.get(k)
        return self.toks[o - 1] if o else None

    def known_local(self, name):
        return any(t.text == name and k + 1 < len(self.toks) and self.toks[k + 1].text == "="
                   for k, t in enumerate(self.toks[-400:], max(0, len(self.toks) - 400)))

    def quoted(self, i, close, hole, doubled=None, verbatim=False, nest=None):
        """The end of the string whose text begins at `i`; a `hole` holds code, up to its `}`."""
        s, n, depth = self.s, len(self.s), 0
        line = self.line + s.count("\n", self.at, i)
        while i < n:
            c = s[i]
            if c == "\\" and not verbatim:
                i += 2
                continue
            if doubled and s.startswith(doubled * 2, i):
                i += 2
                continue
            if hole and s.startswith(hole, i):
                j = i + len(hole) - (1 if hole == "{$" else 0)
                i = Reader(s, self.syntax, j, line + s.count("\n", self.at, i), True).end
                continue
            if nest and c == nest:
                depth += 1
            elif s.startswith(close, i):
                if verbatim and s.startswith(close * 2, i):
                    i += 2
                    continue
                if not depth:
                    return i + len(close)
                depth -= 1
            i += 1
        raise Unreadable(f"line {self.line}: a string that does not end")

    def run(self, i, hole):
        s, n, syntax, toks, stack = self.s, len(self.s), self.syntax, self.toks, self.stack
        match, special = syntax.master.match, type(syntax).special is not Syntax.special
        nl = True
        while i < n:
            self.at = i
            got = syntax.special(s, i, self) if special and not s[i].isspace() else None
            if got:
                kind, j = got
            else:
                m = match(s, i)
                if not m:
                    raise Unreadable(f"line {self.line}: {s[i:i + 20]!r}")
                kind, j = m.lastgroup if m.lastgroup != "raw" else "str", m.end()
            text = s[i:j]
            lines = text.count("\n")
            if kind == "ws" or kind == "comment":
                if lines and kind == "ws":
                    nl = nl or "\n" in re.sub(r"\\\r?\n", "", text)
                    if self.heredocs:
                        i, line = self.bodies(i + text.index("\n") + 1)
                        self.line += line + text[:text.index("\n") + 1].count("\n")
                        continue
                self.line += lines
                i = j
                continue
            if syntax.preprocessor and text == "#" and nl:
                j = re.compile(r"(?:[^\n\\]|\\(?:\r?\n|.)?)*").match(s, i).end()
                kind, text = "pp", s[i:j]
                lines = text.count("\n")
            if kind == "op" and text in OPEN:
                stack.append(len(toks))
            elif kind == "op" and text in CLOSE:
                if not stack:
                    if hole and text == "}":
                        return j
                    raise Unreadable(f"line {self.line}: {text} closes nothing")
                o = stack.pop()
                if toks[o].text != CLOSE[text]:
                    raise Unreadable(f"line {self.line}: {text} closes the {toks[o].text} of line {toks[o].line}")
                self.mate[o], self.mate[len(toks)] = len(toks), o
            toks.append(Tok(kind, text, i, j, self.line, nl))
            self.line += lines
            nl, i = False, j
        if hole:
            raise Unreadable(f"line {self.line}: a string that does not end")
        if stack:
            raise Unreadable(f"line {toks[stack[-1]].line}: {toks[stack[-1]].text} is not closed")
        return n

    def bodies(self, i):
        """Skip the bodies of the heredocs that the line before `i` began."""
        start = i
        for name, indented in self.heredocs:
            m = re.compile(("^[ \\t]*" if indented else "^") + re.escape(name) + r"\r?$", re.M).search(self.s, i)
            if not m:
                raise Unreadable(f"line {self.line}: a heredoc that does not end")
            i = min(len(self.s), m.end())
        self.heredocs = []
        return i, self.s.count("\n", start, i)


SYNTAX = {name: cls(name) for name, cls in [
    ("javascript", JavaScript), ("typescript", JavaScript), ("php", Php), ("go", Go), ("java", Java), ("csharp", CSharp),
    ("c", C), ("cpp", Cpp), ("rust", Rust), ("ruby", Ruby), ("lua", Lua), ("r", R)]}


class Fn:
    """A function with a body: tokens [first, last] are its whole definition, `name` the one with its name,
    `params` the brackets around its parameters (or None), `body` those around its body: the tokens between
    are its own (an arrow function's expression has none: `body` is then the token before and the one after)."""

    def __init__(self, name, qual, first, last, params, body, up=None):
        self.name, self.qual, self.first, self.last = name, qual, first, last
        self.params, self.body, self.up = params, body, up

    def __repr__(self):
        return self.qual


class Text:
    def __init__(self, src, lang):
        self.src, self.lang, self.syntax = src, lang, SYNTAX[lang]
        r = Reader(src, self.syntax)
        self.toks, self.mate = r.toks, r.mate   # mate: a bracket or block keyword -> the one it belongs to
        if lang in ("ruby", "lua"):
            self.keyword_blocks()
        self.up = []        # the innermost bracket or keyword around each token, or -1
        stack = [-1]
        for k in range(len(self.toks)):
            m = self.mate.get(k, k)
            if m < k:
                stack.pop()
            self.up.append(stack[-1])
            if m > k:
                stack.append(k)
        self.functions = []
        self.outline()

    # -- small questions about tokens
    def text(self, i):
        return self.toks[i].text if 0 <= i < len(self.toks) else ""

    def is_word(self, i):
        return 0 <= i < len(self.toks) and self.toks[i].kind == "word"

    def join(self, a, b):
        """Tokens [a, b) with one space between."""
        return " ".join(t.text for t in self.toks[a:b])

    def code(self, a, b):
        """The text of tokens [a, b) as it is in the file."""
        return self.src[self.toks[a].start:self.toks[b - 1].end] if b > a else ""

    def is_member(self, i):
        """Whether word `i` is a member of something: `x.word`."""
        return i > 0 and self.toks[i - 1].kind == "op" and self.text(i - 1) in self.syntax.member

    def pairs_around(self, i, above=-1):
        """The bracket pairs (and keyword blocks) around token `i` that begin after `above`, outermost first."""
        out = []
        while self.up[i] > above:
            i = self.up[i]
            out.append((i, self.mate[i]))
        return out[::-1]

    def token_at_line(self, line):
        """The first token at or after the start of `line`."""
        return next((k for k, t in enumerate(self.toks) if t.line >= line), len(self.toks))

    # -- Ruby and Lua: blocks between keywords
    def keyword_blocks(self):
        stack, toks, ruby = [], self.toks, self.lang == "ruby"
        self.endless = []
        want_do = None      # (bracket depth, index): the `do` of a loop's header is no block of its own
        depth = 0
        k = 0
        while k < len(toks):
            t = toks[k]
            if t.kind == "op":
                depth += (t.text in OPEN) - (t.text in CLOSE)
            w = t.text if t.kind == "word" and not self.is_member(k) else None
            if ruby and w == "def" and not (k and toks[k - 1].text == "."):
                name = self._ruby_name(k + 1)
                p = name + 1
                if self.text(p) == "(" and p in self.mate and not toks[p].nl:
                    p = self.mate[p] + 1
                if self.text(p) == "=":
                    self.endless.append((k, name, p))   # `def f(x) = expression` has no end
                    k = name + 1
                    continue
                stack.append(k)
                k = name + 1
                continue
            if ruby and w in ("class", "module", "begin", "case") or not ruby and w in ("function", "if", "repeat"):
                stack.append(k)
            elif ruby and w in ("if", "unless", "while", "until", "for"):
                if self._ruby_statement(k):
                    stack.append(k)
                    if w in ("while", "until", "for"):
                        want_do = (depth, k)
            elif w == "do":
                if ruby and want_do and want_do[0] == depth:
                    want_do = None
                else:
                    stack.append(k)
            elif w == "end" or not ruby and w == "until":
                if not stack:
                    raise Unreadable(f"line {t.line}: {w} ends nothing")
                o = stack.pop()
                if not ruby and (toks[o].text == "repeat") != (w == "until"):
                    raise Unreadable(f"line {t.line}: {w} does not end the {toks[o].text} of line {toks[o].line}")
                self.mate[o], self.mate[k] = k, o
            if ruby and want_do and (t.text == ";" or k + 1 < len(toks) and toks[k + 1].nl and depth == want_do[0]
                                     and not (t.kind == "op" and t.text not in (")", "]", "}"))):
                want_do = None
            k += 1
        if stack:
            raise Unreadable(f"line {toks[stack[-1]].line}: {toks[stack[-1]].text} has no end")

    def _ruby_name(self, k):
        """The token with the name after `def`."""
        return k + 2 if self.text(k + 1) in (".", "::") and self.toks[k + 1].start == self.toks[k].end else k

    def _ruby_statement(self, k):
        """Whether the `if` (unless, while, until) at `k` begins a statement: a modifier has no end."""
        if not k or self.toks[k].nl:
            return not k or not (self.toks[k - 1].kind == "op" and self.text(k - 1) == ".")
        t = self.toks[k - 1]
        if t.kind == "op":
            return t.text not in (")", "]", "}")
        return t.kind == "word" and t.text in ("then", "else", "do", "and", "or", "not", "begin", "ensure", "elsif", "when",
                                               "in", "rescue") and not self.is_member(k - 1) or \
            t.kind == "str" and t.text.endswith(":") and t.text[0] not in "\"'"

    # -- newlines that end a statement
    def ends(self, k):
        """Whether a newline after token `k` can end a statement."""
        t = self.toks[k]
        if t.kind in ("num", "str"):
            return not (self.lang == "ruby" and t.kind == "str" and t.text.endswith(":") and t.text[0] not in "\"'")
        if t.kind == "word":
            return t.text not in self.syntax.open_words or self.is_member(k)
        if self.lang == "ruby" and (t.text == "|" or self.text(k - 1) == "."):
            return True     # `do |x|`, `a.+`
        return t.text in (")", "]", "}", "++", "--")

    def begins(self, k):
        """Whether a statement can begin with token `k` after a newline (else the one before goes on)."""
        t = self.toks[k]
        if self.lang in ("go", "r"):
            return True
        if t.kind == "op":
            if self.lang in ("javascript", "typescript"):
                return t.text in ("{", "}", "!", "~", "++", "--", "@", "...")
            return t.text not in (".", "&.", "?", ":", "&&", "||", ")", "]", "}")
        if self.lang in ("javascript", "typescript"):
            return not (t.kind == "word" and t.text in ("in", "instanceof", "of", "as", "satisfies", "extends")
                        or t.kind == "str" and t.text[0] == "`")
        return not (t.kind == "word" and t.text in ("and", "or", "then", "do")) or self.lang == "lua"

    def breaks(self, k):
        """Whether the line break before token `k` ends a statement."""
        return self.syntax.newline and self.toks[k].nl and self.ends(k - 1) and self.begins(k)

    # -- the outline
    def outline(self):
        found = getattr(self, "_find_" + {"typescript": "javascript", "cpp": "c", "csharp": "java"}.get(self.lang, self.lang))
        self.containers = {}    # index of the `{` or keyword that opens a class or namespace -> its name
        self.space = ""         # C#: the namespace of the whole file
        fns = sorted(found(), key=lambda f: (f.first, -f.last))
        around = []
        for f in fns:
            while around and around[-1].last < f.last:
                around.pop()
            f.up = around[-1] if around else None
            around.append(f)
            names = [self.containers[o] for o, _ in self.pairs_around(f.name_at, f.up.first if f.up else -1)
                     if self.containers.get(o)]
            top = [f.up.qual] if f.up else [self.space] if self.space else []
            f.qual = ".".join(top + names + [f.name])
        seen = {}
        for f in fns:       # two of one name (overloads, a redefinition) are told apart by their order
            f.nth = seen.setdefault(f.qual, 0)
            seen[f.qual] += 1
        self.functions = fns

    def fn(self, name_at, first, last, params, body, name=None):
        f = Fn(name or self.toks[name_at].text, None, first, last, params, body)
        f.name_at = name_at
        return f

    def angles(self, i):
        """The index after `<…>` at `i`, or `i`."""
        if self.text(i) != "<":
            return i
        depth, k = 0, i
        while k < len(self.toks):
            t = self.toks[k].text
            if k in self.mate and self.mate[k] > k:
                k = self.mate[k] + 1
                continue
            depth += {"<": 1, "<<": 2, ">": -1, ">>": -2, ">>>": -3}.get(t, 0) if self.toks[k].kind == "op" else 0
            if depth <= 0:
                return k + 1
            if t in (";", "{", "}", ")"):
                return i
            k += 1
        return i

    def angles_back(self, i):
        """The index of the `<` that the `>` at `i` closes."""
        depth = 1
        while i > 0 and depth > 0:
            i -= 1
            if self.mate.get(i, i) < i:
                i = self.mate[i]
            depth += {">": 1, ">>": 2, "<": -1, "<<": -2}.get(self.text(i), 0) if self.toks[i].kind == "op" else 0
        return i

    def back(self, i, words=(), brackets=False):
        """The first token of what begins before `i` with any of `words` (and `[…]`/`@name(…)` groups)."""
        while i > 0:
            if self.is_word(i - 1) and self.text(i - 1) in words and not self.is_member(i - 1):
                i -= 1
            elif brackets and self.text(i - 1) == "]" and self.text(self.mate[i - 1] - 1) == "#":
                i = self.mate[i - 1] - 1
            elif self.text(i - 1) == ")" and self.text(self.mate[i - 1] - 1) in words:
                i = self.mate[i - 1] - 1
            elif self.toks[i - 1].kind == "str" and self.text(i - 2) == "extern":
                i -= 2
            else:
                break
        return i

    # JavaScript and TypeScript
    def _type_end(self, k, function=True):
        """TypeScript: the index after the return type that begins at `k` (`function`: of a function with a body
        in braces, so that a `=>` is part of the type)."""
        prev = ":"
        while k < len(self.toks):
            t = self.toks[k]
            if t.text == "{" and prev not in (":", "|", "&", "=>", "<", ",", "is", "keyof", "extends"):
                return k
            if t.text == "=>" and prev == ")" and not function or t.text in (";", "=", ")", "]", "}") or t.text == "," or \
                    t.nl and t.kind == "word" and prev not in (":", "|", "&", "=>", "<", ","):
                return k
            prev = t.text
            if t.text == "<":
                e = self.angles(k)
                k, prev = (e, ">") if e > k else (k + 1, "<")
            else:
                k = self.mate[k] + 1 if self.mate.get(k, -1) > k else k + 1
                prev = self.text(k - 1)
        return k

    def _find_javascript(self):
        toks, mate, out = self.toks, self.mate, []
        decl = {"export", "default", "async", "declare"}
        member = {"static", "async", "get", "set", "public", "private", "protected", "override", "readonly", "abstract", "accessor"}
        literals = set()
        for k, t in enumerate(toks):
            if t.kind == "word" and t.text == "class" and not self.is_member(k) and self.text(k + 1) not in (":", ",", ")", "="):
                o = next((j for j in range(k + 1, len(toks)) if toks[j].text in ("{", ";")), None)
                if o is not None and toks[o].text == "{":
                    self.containers[o] = toks[k + 1].text if self.is_word(k + 1) and self.text(k + 1) != "extends" else ""
            elif t.text == "{" and t.kind == "op" and self.text(k - 1) in ("=", "(", ",", ":", "return", "[", "?", "=>", "default"):
                literals.add(k)

        def in_members(k):
            """Whether token `k` is directly in a class body or an object literal."""
            return self.up[k] in self.containers or self.up[k] in literals

        def named(first, params, body, last):
            """A function without a name of its own that something is set to."""
            first = self.back(first, {"async"})
            before = self.text(first - 1)
            if before == "=":
                n = first - 2
                e = n
                while n > 0 and toks[n].text not in (";", "{", "}", ",", "const", "let", "var") and not (toks[n].nl and self.is_word(n)):
                    n = mate[n] - 1 if n in mate and mate[n] < n else n - 1
                if toks[n].text in ("const", "let", "var"):
                    n += 1
                elif not self.is_word(n):
                    n += 1
                while self.text(n) in member | decl and self.is_word(n + 1):
                    n += 1
                if not self.is_word(n):
                    return
                name = n
                while self.text(name + 1) == "." and name + 2 <= e:
                    name += 2
                if name != e and self.text(name + 1) != ":":
                    return
                start = self.back(n, {"const", "let", "var"} | decl | member)
                if self.text(start - 1) in ("const", "let", "var"):
                    start -= 1
                f = self.fn(name, start, last, params, body, self.join(n, name + 1).replace(" ", ""))
            elif before == ":" and toks[first - 2].kind in ("word", "str") and in_members(first - 2):
                f = self.fn(first - 2, first - 2, last, params, body, toks[first - 2].text.strip("'\""))
            else:
                return
            out.append(f)

        for k, t in enumerate(toks):
            if t.kind == "word" and t.text == "function" and not self.is_member(k) and self.text(k + 1) not in (":", ",", ")", "="):
                n = k + 1 + (self.text(k + 1) == "*")
                has_name = self.is_word(n)
                p = self.angles(n + has_name)
                if self.text(p) != "(":
                    continue
                b = mate[p] + 1
                if self.text(b) == ":":
                    b = self._type_end(b + 1)
                if self.text(b) != "{":
                    continue
                params, body = (p, mate[p]), (b, mate[b])
                first = self.back(k, decl)
                if has_name and self.text(first - 1) not in ("=", "(", ",", ":", "return", "=>", "?", "&&", "||", "!", "new"):
                    out.append(self.fn(n, first, mate[b], params, body))
                elif self.text(first - 1) == "default" or toks[first].text == "export":
                    out.append(self.fn(k, first, mate[b], params, body, "default"))
                else:
                    named(k, params, body, mate[b])
            elif t.text == "=>" and t.kind == "op":
                e = k - 1
                if self.text(e) != ")" and not (self.is_word(e) and self.text(e - 1) not in (":", "is", ".", "|", "&")):
                    j = e
                    while j > 0 and not (toks[j].text == ":" and self.text(j - 1) == ")"):
                        if toks[j].text in (";", ",", "=", "{", "(", "["):
                            j = 0
                            break
                        j = mate[j] - 1 if j in mate and mate[j] < j else j - 1
                    if not j:
                        continue
                    e = j - 1
                elif self.text(e) == ")" and self.text(mate[e] - 1) == ":" and self.text(mate[e] - 2) == ")":
                    e = mate[e] - 2
                params = (mate[e], e) if self.text(e) == ")" else None
                first = mate[e] if params else e
                if self.text(first - 1) == ">":
                    j = first - 1
                    while j > 0 and self.text(j) != "<":
                        j -= 1
                    first = j
                if self.text(k + 1) == "{":
                    named(first, params or (first - 1, first + 1), (k + 1, mate[k + 1]), mate[k + 1])
                else:
                    j = k + 1
                    while j < len(toks) and toks[j].text not in (",", ";", ")", "]", "}") and \
                            not (j > k + 1 and self.breaks(j)):
                        j = mate[j] + 1 if mate.get(j, -1) > j else j + 1
                    named(first, params or (first - 1, first + 1), (k, j), j - 1)
            elif t.kind in ("word", "str") and self.text(self.angles(k + 1)) == "(" and in_members(k) and \
                    (self.up[k] in self.containers or t.text not in (
                        "if", "for", "while", "switch", "catch", "with", "function", "return", "await", "super", "new")) and \
                    (self.text(k - 1) in ("{", "}", ";", ",", "*") or self.text(k - 1) in member or t.nl):
                p = self.angles(k + 1)
                b = mate[p] + 1
                if self.text(b) == ":":
                    b = self._type_end(b + 1)
                if self.text(b) == "{":
                    first = self.back(k - (self.text(k - 1) == "*"), member)
                    out.append(self.fn(k, first, mate[b], (p, mate[p]), (b, mate[b]), t.text.strip("'\"")))
        return out

    def _find_php(self):
        toks, mate, out = self.toks, self.mate, []
        for k, t in enumerate(toks):
            if t.kind != "word" or self.is_member(k):
                continue
            w = t.text.lower()
            if w in ("class", "interface", "trait", "enum") and (self.is_word(k + 1) or self.text(k - 1).lower() == "new"):
                o = next((j for j in range(k + 1, len(toks)) if toks[j].text in ("{", ";", "=") and self.up[j] == self.up[k]), None)
                if o is not None and toks[o].text == "{":
                    self.containers[o] = toks[k + 1].text if self.is_word(k + 1) and self.text(k - 1).lower() != "new" else "class"
            elif w == "function":
                n = k + 1 + (self.text(k + 1) == "&")
                if not self.is_word(n) or self.text(n + 1) != "(":
                    continue
                b = mate[n + 1] + 1
                while b < len(toks) and toks[b].text not in ("{", ";"):
                    b += 1
                if self.text(b) == "{":
                    first = self.back(k, {"public", "protected", "private", "static", "final", "abstract", "readonly"}, True)
                    out.append(self.fn(n, first, mate[b], (n + 1, mate[n + 1]), (b, mate[b])))
        return out

    def _find_go(self):
        toks, mate, out = self.toks, self.mate, []
        k = 0
        while k < len(toks):
            if toks[k].text == "func" and toks[k].kind == "word" and toks[k].nl:
                n, of = k + 1, ""
                if self.text(n) == "(":
                    of = ([toks[j].text for j in range(n + 1, mate[n]) if self.is_word(j) and self.up[j] == n] or [""])[-1]
                    n = mate[n] + 1
                p = mate[n + 1] + 1 if self.text(n + 1) == "[" else n + 1
                b = mate[p] + 1
                while b < len(toks) and not toks[b].nl and (toks[b].text != "{" or self.text(b - 1) in ("interface", "struct")):
                    b = mate[b] + 1 if mate.get(b, -1) > b else b + 1
                if self.text(b) == "{" and not toks[b].nl:
                    out.append(self.fn(n, k, mate[b], (p, mate[p]), (b, mate[b]), (of + "." if of else "") + toks[n].text))
                    k = mate[b]
            k = mate[k] + 1 if mate.get(k, -1) > k else k + 1
        return out

    def _find_rust(self):
        toks, mate, out = self.toks, self.mate, []
        words = {"pub", "async", "const", "unsafe", "extern", "default"}
        for k, t in enumerate(toks):
            if t.kind != "word" or t.text not in ("fn", "impl", "trait", "mod") or self.text(k + 1) in ("(", "!"):
                continue
            o = k + 1
            while o < len(toks) and toks[o].text not in ("{", ";"):
                o = mate[o] + 1 if mate.get(o, -1) > o else o + 1
            if self.text(o) != "{" or t.text == "impl" and self.text(k - 1) not in ("", ";", "}", "{", "]", "unsafe"):
                continue
            if t.text == "fn":
                p = self.angles(k + 2)
                if self.text(p) == "(":
                    out.append(self.fn(k + 1, self.back(k, words, True), mate[o], (p, mate[p]), (o, mate[o])))
            elif t.text == "impl":
                a = self.angles(k + 1)
                b = next((j for j in range(a, o) if toks[j].text == "where"), o)
                a = next((j + 1 for j in range(a, b) if toks[j].text == "for"), a)
                b = next((j for j in range(a, b) if toks[j].text == "<"), b)
                self.containers[o] = next((toks[j].text for j in range(b - 1, a - 1, -1) if self.is_word(j)), "impl")
            else:
                self.containers[o] = toks[k + 1].text
        return out

    def _find_java(self):
        """Java and C#."""
        toks, mate, out = self.toks, self.mate, []
        cs = self.lang == "csharp"
        no_type = {"new", "return", "throw", "else", "case", "yield", "do", "goto"} | (
            {"await", "in", "is", "as", "and", "or", "not", "when", "using", "out", "ref", "base", "nameof", "typeof", "sizeof"}
            if cs else {"instanceof", "assert", "import", "package"})
        kinds = {"class", "interface", "enum", "record", "struct", "namespace"}
        for k, t in enumerate(toks):
            if t.kind == "word" and t.text in kinds and self.is_word(k + 1) and not self.is_member(k) and \
                    (self.text(k - 1) in ("", ";", "{", "}", ")", "]", "@", ">") or self.is_word(k - 1) or toks[k].nl):
                n = k + 1 + (toks[k + 1].text in ("struct", "class") and self.is_word(k + 2))
                e = n
                while self.text(e + 1) == ".":
                    e += 2
                o = e + 1
                while o < len(toks) and toks[o].text not in ("{", ";", "="):
                    o = mate[o] + 1 if mate.get(o, -1) > o else o + 1
                if self.text(o) == "{":
                    self.containers[o] = self.join(n, e + 1).replace(" ", "")
                elif t.text == "namespace" and self.text(o) == ";":
                    self.space = self.join(n, e + 1).replace(" ", "")
        control = self.syntax.control | no_type | {"default", "this", "super"}
        for k, t in enumerate(toks):
            if t.kind != "word" or t.text in control or self.is_member(k) and not cs:
                continue
            p = self.angles(k + 1)
            if self.text(p) != "(":
                continue
            q = k       # C#: `void IList<T>.Insert(...)`
            while self.text(q - 1) == ".":
                q -= 2
                if self.text(q) == ">":
                    q = self.angles_back(q) - 1
            if self.text(q - 1) in no_type | kinds:
                continue
            before = toks[q - 1] if q > 0 else None
            typed = before and (before.kind == "word" and before.text not in self.syntax.control or
                                before.text in (">", "]", "?", "*", ">>", ">>>") or before.text == ")" and cs and
                                self.text(mate[q - 1] - 1) not in self.syntax.control and self.text(mate[q - 1] - 1) in
                                ("", ";", "{", "}", "]", "public", "private", "internal", "protected", "static", "async"))
            if not typed:
                of = self.containers.get(self.up[k], "").split(".")[-1]
                if of != t.text or not (before is None or before.text in (";", "{", "}", ")", "]", "~")):
                    continue
            b = mate[p] + 1
            while b < len(toks) and toks[b].text not in ("{", ";", "=>", ",", ")", "}", "->", "=", "?", "&&", "||", "=="):
                b = mate[b] + 1 if mate.get(b, -1) > b else b + 1
                if self.text(b) == "," and any(x.text in ("throws", ":", "where") for x in toks[mate[p] + 1:b]):
                    b += 1
            first = q
            while first > 0 and toks[first - 1].text not in (";", "{", "}") and toks[first - 1].kind != "pp" and \
                    not (toks[first - 1].text == ":" and self.text(first - 2) in ("default",)):
                first = mate[first - 1] if first - 1 in mate and mate[first - 1] < first - 1 else first - 1
            if self.text(b) == "{":
                out.append(self.fn(k, first, mate[b], (p, mate[p]), (b, mate[b])))
            elif cs and self.text(b) == "=>" and typed:
                e = b + 1
                while e < len(toks) and toks[e].text != ";":
                    e = mate[e] + 1 if mate.get(e, -1) > e else e + 1
                if e < len(toks):
                    out.append(self.fn(k, first, e, (p, mate[p]), (b, e)))
        return out

    def _find_c(self):
        """C and C++."""
        toks, mate, out = self.toks, self.mate, []
        not_name = self.syntax.control | {"sizeof", "alignas", "decltype", "noexcept", "__attribute__", "requires", "throw", "new",
                                          "delete", "alignof", "static_assert", "defined", "typeof", "asm", "__asm__", "void", "operator"}

        def walk(lo, hi):
            k = lo
            start = lo
            while k < hi:
                t = toks[k]
                if t.kind == "pp" or t.text == ";" or t.text == ":" and self.text(k - 1) in ("public", "private", "protected"):
                    start = k = k + 1
                    continue
                if t.text != "{":
                    k = mate[k] + 1 if mate.get(k, -1) > k else k + 1
                    continue
                head = [j for j in self._level(start, k)]
                words = [toks[j].text for j in head]
                what = next((w for w in ("namespace", "class", "struct", "union", "enum", "extern") if w in words), None)
                params = next((j for j in head if toks[j].text == "(" and (self.is_word(j - 1) and self.text(j - 1) not in not_name
                               or self._operator(start, j) and not (self.text(j - 1) == "operator" and self.text(j + 2) == "("))), None)
                if params is not None and what != "namespace" and not self._is_value(start, head, params):
                    n = params - 1
                    while n > start and self.toks[n].kind == "op" and "operator" in self._before(head, params) and self.text(n) != "operator":
                        n -= 1
                    q = n
                    while self.text(q - 1) == "::" and (self.is_word(q - 2) or self.text(q - 2) == ">") or self.text(q - 1) == "~":
                        q -= 2 if self.text(q - 1) == "::" else 1
                        if self.text(q) == ">":
                            q = self.angles_back(q) - 1
                    name = self.join(q, params).replace(" ", "")
                    body = k
                    while toks[mate[body]].text == "}" and self.text(mate[body] + 1) in (",", "{") and ":" in words:
                        body = next(j for j in range(mate[body] + 1, hi) if toks[j].text == "{")   # Foo() : a{1}, b{2} {
                    out.append(self.fn(n, start, mate[body], (params, mate[params]), (body, mate[body]), name))
                    start = k = mate[body] + 1
                    continue
                if what and what != "enum":
                    i = words.index(what)
                    names = [toks[j].text for j in head[i + 1:] if toks[j].kind == "word" and toks[j].text not in ("final", "alignas")]
                    cut = words.index(":") if ":" in words else len(words)
                    names = [toks[j].text for j in head[i + 1:cut] if toks[j].kind == "word" and toks[j].text != "final"]
                    self.containers[k] = ".".join(names[-1:] if what != "namespace" else names) if what != "extern" else ""
                    walk(k + 1, mate[k])
                k = mate[k] + 1
                if self.text(k) not in (";", ",", "=", "{", "(", "[", ".", "->", ":") and what not in ("class", "struct", "union", "enum"):
                    start = k
        walk(0, len(toks))
        return out

    def _is_value(self, start, head, params):
        """C++: whether the declaration that begins at `start` sets something to the block it holds."""
        while self.text(start) == "template" and self.text(start + 1) == "<":
            start = self.angles(start + 1)
        return any(self.text(j) == "=" and self.text(j - 1) != "operator" for j in head if start <= j < params)

    def _level(self, a, b):
        """The tokens of [a, b) that are in no brackets; an opening bracket stands for its pair."""
        while a < b:
            yield a
            a = self.mate[a] + 1 if self.mate.get(a, -1) > a else a + 1

    def _before(self, head, at):
        return [self.text(j) for j in head if j < at]

    def _operator(self, start, j):
        """C++: whether an operator's name stands before token `j`."""
        while j > start and self.toks[j - 1].kind == "op":
            j -= 1
        return self.text(j - 1) == "operator"

    def _find_ruby(self):
        toks, mate, out = self.toks, self.mate, []
        for k, t in enumerate(toks):
            if t.kind != "word" or k not in mate or mate[k] < k:
                continue
            if t.text in ("class", "module"):
                e = k + 1
                while self.text(e + 1) == "::":
                    e += 2
                self.containers[k] = "self" if self.text(k + 1) == "<<" else self.join(k + 1, e + 1).replace(" ", "")
            elif t.text == "def":
                n = self._ruby_name(k + 1)
                p = n + 1 if self.text(n + 1) == "(" and not toks[n + 1].nl else None
                first = k
                while first > 0 and not toks[first].nl and self.is_word(first - 1):
                    first -= 1
                if p:
                    params = (p, mate[p])
                else:
                    e = n + 1
                    while e < mate[k] and not toks[e].nl and toks[e].text != ";":
                        e += 1
                    params = (n, e)
                f = self.fn(n, first, mate[k], params, (params[1] if p else params[1] - 1, mate[k]),
                            self.join(k + 1, n + 1).replace(" ", ""))
                out.append(f)
        for k, n, eq in self.endless:
            end = eq + 1
            while end < len(toks) and toks[end].text != ";" and not self.breaks(end):
                end = mate[end] + 1 if mate.get(end, -1) > end else end + 1
            out.append(self.fn(n, k, end - 1, (n + 1, eq - 1) if eq > n + 1 else (n, n + 1), (eq, end),
                               self.join(k + 1, n + 1).replace(" ", "")))
        return out

    def _find_lua(self):
        toks, mate, out = self.toks, self.mate, []
        for k, t in enumerate(toks):
            if t.kind != "word" or t.text != "function" or k not in mate:
                continue
            p = next(j for j in range(k + 1, len(toks)) if toks[j].text == "(")
            if p > k + 1:
                first = k - (self.text(k - 1) == "local")
                out.append(self.fn(p - 1, first, mate[k], (p, mate[p]), (mate[p], mate[k]), self.join(k + 1, p).replace(" ", "")))
            elif self.text(k - 1) == "=" and self.is_word(k - 2):
                a = k - 2
                while self.text(a - 1) == ".":
                    a -= 2
                first = a - (self.text(a - 1) == "local")
                out.append(self.fn(k - 2, first, mate[k], (p, mate[p]), (mate[p], mate[k]), self.join(a, k - 1).replace(" ", "")))
        return out

    def _find_r(self):
        toks, mate, out = self.toks, self.mate, []
        for k, t in enumerate(toks):
            if t.text == "function" and t.kind == "word" and self.text(k + 1) == "(" and self.text(k - 1) in ("<-", "=", "<<-") \
                    and self.is_word(k - 2):
                p = k + 1
                b = mate[p] + 1
                if self.text(b) == "{":
                    out.append(self.fn(k - 2, k - 2, mate[b], (p, mate[p]), (b, mate[b]), toks[k - 2].text.strip("`")))
        return out

    # -- functions and lines
    def at_line(self, line):
        """The innermost function whose definition holds `line`, or None."""
        return next((f for f in reversed(self.functions) if self.toks[f.first].line <= line <= self.last_line(f)), None)

    def last_line(self, f):
        t = self.toks[f.last]
        return t.line + t.text.count("\n")

    def lines(self, f):
        """(first, last) line of a definition that shares its lines with nothing else."""
        first = f.first
        last = f.last
        while last + 1 < len(self.toks) and not self.toks[last + 1].nl and self.text(last + 1) in (";", ","):
            last += 1
        if not self.toks[first].nl or last + 1 < len(self.toks) and not self.toks[last + 1].nl:
            raise Unreadable(f"{f.qual} shares a line with other code")
        return self.toks[first].line, self.toks[last].line + self.toks[last].text.count("\n")


def split_lines(text):
    return re.findall(r"[^\n]*\n|[^\n]+", text)


def source_of(t, f):
    a, b = t.lines(f)
    return "".join(split_lines(t.src)[a - 1:b])


def dedent(text):
    """(text without the white space all its lines begin with, that white space)."""
    lines = [ln for ln in split_lines(text) if ln.strip()]
    pre = re.match(r"[ \t]*", lines[0]).group(0) if lines else ""
    while pre and not all(ln.startswith(pre) for ln in lines):
        pre = pre[:-1]
    return "".join(ln[len(pre):] if ln.strip() else ln for ln in split_lines(text)), pre


def replace(t, f, source):
    """The file with `source` in the place of `f`'s definition, at its indentation."""
    a, b = t.lines(f)
    lines = split_lines(t.src)
    _, indent = dedent(lines[a - 1])
    new, _ = dedent(source.strip("\n") + "\n")
    new = "".join(indent + ln if ln.strip() else ln for ln in split_lines(new))
    if b == len(lines) and not lines[-1].endswith("\n"):
        new = new.rstrip("\n")
    return "".join(lines[:a - 1]) + new + "".join(lines[b:])


# Statements that make more of the standard library available: an edit may add them.
IMPORTS = {
    "javascript": r"import [^;]*?from ['\"]node:[^'\"]*['\"];?",
    "cpp": r"#[ \t]*include[ \t]*<[\w/.]+>[^\n]*", "c": r"#[ \t]*include[ \t]*<[\w/.]+>[^\n]*",
    "java": r"import (?:static )?java\.[\w.*]+;", "csharp": r"using System(?:\.\w+)*;",
    "rust": r"use (?:::)?(?:std|core|alloc)::[^;]*;", "ruby": r"require ['\"](?:set|bigdecimal)['\"]",
    "go": r"(?:import )?\"[a-z0-9]+(?:/[a-z0-9]+)*\"",
}
IMPORTS["typescript"] = IMPORTS["javascript"]


def _parts(src, lang):
    """({(function, nth): its own tokens}, {(function, nth): the functions around}, the other tokens, imports)."""
    t = Text(src, lang)
    toks, fns = t.toks, t.functions
    owner = [None] * len(toks)
    for f in fns:           # outer ones come first
        for k in range(f.first, f.last + 1):
            owner[k] = f
    own = {(f.qual, f.nth): [] for f in fns}
    rest, imports = [], []
    k = 0
    spans = [m.span() for m in re.compile(IMPORTS[lang]).finditer(src)] if lang in IMPORTS else []
    begins = [a for a, _ in spans]
    while k < len(toks):
        f = owner[k]
        if f is None:
            j = bisect.bisect_left(begins, toks[k].start)
            if j < len(spans) and spans[j][0] == toks[k].start and (toks[k].nl or lang == "go") and \
                    (lang != "go" or _go_import(t, k)):
                imports.append(re.sub(r"\s+", " ", src[slice(*spans[j])]))
                while k < len(toks) and toks[k].start < spans[j][1]:
                    k += 1
                continue
            rest.append(toks[k].text)
        else:
            own[f.qual, f.nth].append(toks[k].text)
        k += 1
    around = {}
    for f in fns:
        g, up = f.up, []
        while g:
            up.append((g.qual, g.nth))
            g = g.up
        around[f.qual, f.nth] = up
    return own, around, rest, imports


def _go_import(t, k):
    if t.text(k) == "import":
        return True
    around = t.pairs_around(k)
    return len(around) == 1 and t.text(around[0][0] - 1) == "import"


def diff(old, new, lang):
    """Which functions two versions of a file differ in: {changed, added, removed: [(function, nth)],
    module_changed: whether anything outside of functions differs (but for imports of the standard library)}."""
    a, up_a, rest_a, imp_a = _parts(old, lang)
    b, up_b, rest_b, imp_b = _parts(new, lang)
    inside = lambda k, up, ks: any(x in ks for x in up[k])   # noqa: E731 - a part of a function that is itself new
    gone = sorted(set(a) - set(b))
    came = sorted(set(b) - set(a))
    lost = [x for x in imp_a if x not in imp_b]
    return {"changed": sorted(k for k in set(a) & set(b) if a[k] != b[k]),
            "added": [k for k in came if not inside(k, up_b, came)],
            "removed": [k for k in gone if not inside(k, up_a, gone)],
            "around": {**up_a, **up_b},
            "module_changed": rest_a != rest_b or bool(lost) and lang != "go"}
