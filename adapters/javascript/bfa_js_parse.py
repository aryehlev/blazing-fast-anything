"""A JavaScript tokenizer and a parser for the subset BFA lowers.

Node exposes no JavaScript parser to programs, so the pack carries its own:

* `tokenize(src)` reads all of ECMAScript's lexical grammar that a module
  can contain (comments, strings, template literals with nested `${}`,
  regular expressions told apart from division by the previous token,
  numbers with separators, punctuators). It is used on the whole file.
* `scan_module(src)` finds what the adapter needs at the top level of a
  CommonJS module: function declarations (with their JSDoc comment and exact
  source span), `const NAME = <number>` constants, every top-level declared
  name, and exports (`module.exports = { a, b: c }`, `module.exports.a = f`,
  `exports.a = f`). An ES module (`import` / `export`) is reported as such.
* `parse_function(tokens)` parses one function body into a small AST:
  declarations (`let`, `const`, `var`), assignments, `++`/`--`, `if`, `for`,
  `while`, `break`, `continue`, `return`, and expressions over numbers,
  booleans, names, member access, indexing and calls. Anything else raises
  `Unsupported` naming the construct and its line.
"""

import re


class Unsupported(Exception):
    pass


class Tok:
    __slots__ = ("kind", "value", "line", "start", "end", "nl")

    def __init__(self, kind, value, line, start, end, nl):
        self.kind, self.value, self.line, self.start, self.end, self.nl = kind, value, line, start, end, nl

    def __repr__(self):
        return f"{self.kind}:{self.value!r}@{self.line}"


PUNCT = sorted("""
>>>= ... === !== **= <<= >>= >>> &&= ||= ??= => == != <= >= && || ?? ?. ++ -- += -= *= /= %= &= |= ^= ** << >>
{ } ( ) [ ] ; , < > + - * / % & | ^ ! ~ ? : = . @ #
""".split(), key=len, reverse=True)
KEYWORDS = {"break", "case", "catch", "class", "const", "continue", "debugger", "default", "delete", "do", "else",
            "export", "extends", "finally", "for", "function", "if", "import", "in", "instanceof", "new", "return",
            "super", "switch", "this", "throw", "try", "typeof", "var", "void", "while", "with", "yield", "let",
            "static", "await", "async", "of", "true", "false", "null", "undefined"}
# After these, a `/` starts a regular expression rather than a division.
REGEX_AFTER_WORDS = {"return", "typeof", "instanceof", "in", "of", "new", "delete", "void", "throw", "case", "do",
                     "else", "yield", "await"}
NUM_RE = re.compile(r"0[xX][0-9a-fA-F_]+n?|0[oO][0-7_]+n?|0[bB][01_]+n?|"
                    r"(?:\d[\d_]*\.?[\d_]*|\.\d[\d_]*)(?:[eE][+-]?\d[\d_]*)?n?")
ID_START = re.compile(r"[A-Za-z_$\u0080-\uffff]")
ID_PART = re.compile(r"[A-Za-z0-9_$\u0080-\uffff]")


def _skip_string(src, i, q):
    j = i + 1
    n = len(src)
    while j < n and src[j] != q:
        if src[j] == "\\":
            j += 1
        elif src[j] == "\n":
            raise Unsupported(f"unterminated string at offset {i}")
        j += 1
    return j + 1


def _skip_template(src, i):
    """End of the template literal starting at src[i] == '`'."""
    j, n = i + 1, len(src)
    while j < n:
        c = src[j]
        if c == "\\":
            j += 2
            continue
        if c == "`":
            return j + 1
        if c == "$" and j + 1 < n and src[j + 1] == "{":
            j = _skip_code_block(src, j + 2)
            continue
        j += 1
    raise Unsupported("unterminated template literal")


def _skip_code_block(src, j):
    """From just after `${`, the index after the matching `}`."""
    depth, n = 1, len(src)
    prev = None
    while j < n:
        c = src[j]
        if src.startswith("//", j):
            j = src.find("\n", j)
            j = n if j < 0 else j
            continue
        if src.startswith("/*", j):
            k = src.find("*/", j + 2)
            j = n if k < 0 else k + 2
            continue
        if c in "'\"":
            j = _skip_string(src, j, c)
            prev = "str"
            continue
        if c == "`":
            j = _skip_template(src, j)
            prev = "str"
            continue
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return j + 1
        if not c.isspace():
            prev = c
        j += 1
    raise Unsupported("unterminated template substitution")


def _skip_regex(src, i):
    j, n, cls = i + 1, len(src), False
    while j < n:
        c = src[j]
        if c == "\\":
            j += 2
            continue
        if c == "\n":
            raise Unsupported("unterminated regular expression")
        if c == "[":
            cls = True
        elif c == "]":
            cls = False
        elif c == "/" and not cls:
            j += 1
            while j < n and ID_PART.match(src[j]):
                j += 1
            return j
        j += 1
    raise Unsupported("unterminated regular expression")


def _regex_allowed(prev):
    if prev is None:
        return True
    if prev.kind in ("num", "str", "tmpl", "regex"):
        return False
    if prev.kind == "id":
        return prev.value in REGEX_AFTER_WORDS
    return prev.value not in (")", "]", "}", "++", "--")


def tokenize(src):
    """(tokens, comments): comments are Tok('comment') kept apart."""
    toks, comments = [], []
    i, n, line = 0, len(src), 1
    nl = True
    if src.startswith("#!"):
        i = src.find("\n")
        i = n if i < 0 else i
    while i < n:
        c = src[i]
        if c == "\n":
            line += 1
            nl = True
            i += 1
            continue
        if c.isspace() or c == "\ufeff":
            i += 1
            continue
        start = i
        if src.startswith("//", i):
            j = src.find("\n", i)
            j = n if j < 0 else j
            comments.append(Tok("comment", src[i:j], line, i, j, nl))
            i = j
            continue
        if src.startswith("/*", i):
            j = src.find("*/", i + 2)
            if j < 0:
                raise Unsupported("unterminated comment")
            j += 2
            text = src[i:j]
            comments.append(Tok("comment", text, line, i, j, nl))
            line += text.count("\n")
            if "\n" in text:
                nl = True
            i = j
            continue
        prev = toks[-1] if toks else None
        if c in "'\"":
            j = _skip_string(src, i, c)
            kind = "str"
        elif c == "`":
            j = _skip_template(src, i)
            kind = "tmpl"
        elif c.isdigit() or (c == "." and i + 1 < n and src[i + 1].isdigit()):
            m = NUM_RE.match(src, i)
            j = m.end()
            kind = "num"
        elif ID_START.match(c) or c == "\\":
            j = i + 1
            while j < n and (ID_PART.match(src[j]) or src[j] == "\\"):
                j += 1
            kind = "id"
        elif c == "/" and _regex_allowed(prev):
            j = _skip_regex(src, i)
            kind = "regex"
        else:
            op = next((p for p in PUNCT if src.startswith(p, i)), None)
            if op is None:
                raise Unsupported(f"line {line}: unexpected character {c!r}")
            # `?.` followed by a digit is `?` and a number (a ? .5 : b)
            if op == "?." and i + 2 < n and src[i + 2].isdigit():
                op = "?"
            j = i + len(op)
            kind = "punct"
        text = src[start:j]
        toks.append(Tok(kind, text, line, start, j, nl))
        nl = False
        line += text.count("\n")
        i = j
    toks.append(Tok("eof", "", line, n, n, True))
    return toks, comments


# ------------------------------------------------------------------ numbers
def number_value(text):
    """The value of a numeric literal (float or int), or raise for BigInt and
    legacy octal literals."""
    t = text.replace("_", "")
    if t.endswith("n"):
        raise Unsupported(f"BigInt literal {text}")
    low = t.lower()
    if low.startswith("0x"):
        return int(t[2:], 16)
    if low.startswith("0o"):
        return int(t[2:], 8)
    if low.startswith("0b"):
        return int(t[2:], 2)
    if re.fullmatch(r"0\d+", t):
        raise Unsupported(f"legacy octal literal {text}")
    if re.fullmatch(r"\d+", t):
        return int(t)
    return float(t)


# ------------------------------------------------------------------ module scan
STMT_CONT = {"=", "(", "[", ",", ":", "?", "+", "-", "*", "/", "%", "&", "|", "^", "!", "~", "<", ">", "<=",
             ">=", "==", "!=", "===", "!==", "&&", "||", "??", "=>", ".", "?.", "+=", "-=", "*=", "/=", "%=",
             "**", "<<", ">>", ">>>"}


def _stmt_start(prev, tok):
    """Could `tok` start a statement (so `function` there is a declaration)?"""
    if prev is None or prev.value in (";", "}", "{"):
        return True
    if prev.kind == "punct" and prev.value in STMT_CONT:
        return False
    if prev.kind == "id" and prev.value in ("return", "typeof", "void", "new", "delete", "throw", "case",
                                            "export", "default", "async", "await", "yield", "in", "of"):
        return False
    return tok.nl


def _match(toks, k):
    """Index of the bracket closing toks[k]."""
    pairs = {"(": ")", "[": "]", "{": "}"}
    open_, close = toks[k].value, pairs[toks[k].value]
    depth = 0
    for j in range(k, len(toks)):
        v = toks[j].value if toks[j].kind == "punct" else None
        if v == open_:
            depth += 1
        elif v == close:
            depth -= 1
            if depth == 0:
                return j
    raise Unsupported(f"line {toks[k].line}: unbalanced `{open_}`")


def _jsdoc(comments, start, src):
    """The /** */ comment ending right before offset `start` (whitespace between)."""
    best = None
    for c in comments:
        if c.end <= start and c.value.startswith("/**") and src[c.end:start].strip() == "":
            best = c
    return best


def _pattern_names(toks, a, b):
    """Identifiers bound by a destructuring pattern toks[a:b] (approximate:
    names not followed by `:`)."""
    out = []
    for k in range(a, b):
        t = toks[k]
        if t.kind == "id" and t.value not in KEYWORDS:
            nxt = toks[k + 1] if k + 1 < len(toks) else None
            prv = toks[k - 1] if k > 0 else None
            if (nxt is None or nxt.value != ":") and (prv is None or prv.value != "="):
                out.append(t.value)
    return out


def scan_module(src):
    """Top-level facts of a CommonJS module (see the module docstring)."""
    toks, comments = tokenize(src)
    funcs = {}        # name -> info
    consts = {}       # name -> (tokens of the initializer)
    declared = []     # every top-level declared name, in order
    exports = []      # [(export name, local name or None, line)] in order
    esm = False
    k, n = 0, len(toks)
    depth = 0
    prev = None
    while k < n and toks[k].kind != "eof":
        t = toks[k]
        if t.kind == "punct" and t.value in "([{":
            depth += 1
        elif t.kind == "punct" and t.value in ")]}":
            depth -= 1
        if depth != 0 or (t.kind == "punct" and t.value in "([{"):
            prev = t
            k += 1
            continue
        v = t.value if t.kind in ("id", "punct") else None
        if t.kind == "id" and v in ("import", "export") and _stmt_start(prev, t) \
                and not (k + 1 < n and toks[k + 1].value in ("(", ".")):
            esm = True
        if t.kind == "id" and v == "function" and _stmt_start(prev, t):
            is_gen = toks[k + 1].value == "*"
            async_ = prev is not None and prev.value == "async"
            nk = k + (2 if is_gen else 1)
            if toks[nk].kind == "id" and toks[nk + 1].value == "(":
                name = toks[nk].value
                pc = _match(toks, nk + 1)
                if toks[pc + 1].value == "{":
                    bc = _match(toks, pc + 1)
                    declared.append(name)
                    first = toks[k - 1] if async_ else t
                    doc = _jsdoc(comments, first.start, src)
                    funcs.setdefault(name, []).append({
                        "name": name, "line": first.line, "end_line": toks[bc].line,
                        "start": first.start, "end": toks[bc].end, "params": (nk + 2, pc), "body": (pc + 1, bc),
                        "toks": toks, "doc": doc.value if doc else None, "async": async_, "generator": is_gen,
                    })
                    prev = toks[bc]
                    k = bc + 1
                    continue
        if t.kind == "id" and v == "class" and _stmt_start(prev, t) and toks[k + 1].kind == "id":
            declared.append(toks[k + 1].value)
        if t.kind == "id" and v in ("const", "let", "var") and _stmt_start(prev, t):
            j = k + 1
            while True:
                if toks[j].kind == "id":
                    name = toks[j].value
                    declared.append(name)
                    if toks[j + 1].value == "=":
                        a = j + 2
                        b = _expr_end(toks, a)
                        if v == "const":
                            consts.setdefault(name, []).append(toks[a:b])
                        j = b
                    else:
                        j += 1
                elif toks[j].value in ("{", "["):
                    e = _match(toks, j)
                    declared.extend(_pattern_names(toks, j + 1, e))
                    j = e + 1
                    if toks[j].value == "=":
                        j = _expr_end(toks, j + 1)
                else:
                    break
                if toks[j].value == ",":
                    j += 1
                    continue
                break
            prev = toks[j - 1]
            k = j
            continue
        # module.exports = { ... } / module.exports.a = b / exports.a = b
        if t.kind == "id" and v in ("module", "exports") and _stmt_start(prev, t):
            j = k
            if v == "module" and toks[j + 1].value == "." and toks[j + 2].value == "exports":
                j += 2
            elif v == "module":
                j = -1
            if j >= 0:
                if toks[j + 1].value == "=" and toks[j + 2].value == "{" and v == "module":
                    e = _match(toks, j + 2)
                    exports.append(("*reset*", None, t.line))
                    exports.extend(_object_exports(toks, j + 3, e))
                elif toks[j + 1].value == "=" and v == "module":
                    exports.append(("*reset*", None, t.line))
                elif toks[j + 1].value == "." and toks[j + 2].kind == "id" and toks[j + 3].value == "=":
                    name = toks[j + 2].value
                    rhs = toks[j + 4]
                    end = _expr_end(toks, j + 4)
                    local = rhs.value if rhs.kind == "id" and end == j + 5 else None
                    exports.append((name, local, t.line))
        prev = t
        k += 1
    return {"toks": toks, "comments": comments, "functions": funcs, "consts": consts, "declared": declared,
            "exports": exports, "esm": esm}


def _expr_end(toks, a):
    """End (exclusive) of the expression starting at toks[a] at this depth:
    a `,` or `;`, a closing bracket, or a newline where ASI would end it."""
    j = a
    while toks[j].kind != "eof":
        t = toks[j]
        if t.kind == "punct" and t.value in "([{":
            j = _match(toks, j) + 1
            continue
        if t.kind == "punct" and t.value in (",", ";", ")", "]", "}"):
            return j
        if j > a and t.nl:
            p = toks[j - 1]
            if not (p.kind == "punct" and p.value in STMT_CONT) and not (t.kind == "punct" and t.value in STMT_CONT
                                                                       and t.value not in ("(", "[", "+", "-")):
                return j
        j += 1
    return j


def _object_exports(toks, a, b):
    out = []
    j = a
    while j < b:
        t = toks[j]
        if t.kind in ("id", "str") and toks[j + 1].value in (",", "}") and t.kind == "id":
            out.append((t.value, t.value, t.line))
            j += 2
            continue
        if t.kind in ("id", "str", "num") and toks[j + 1].value == ":":
            key = t.value if t.kind == "id" else (t.value[1:-1] if t.kind == "str" else t.value)
            e = _expr_end(toks, j + 2)
            local = toks[j + 2].value if e == j + 3 and toks[j + 2].kind == "id" else None
            out.append((key, local, t.line))
            j = e + 1 if toks[e].value == "," else e
            continue
        # spread, methods, computed keys: the export is not a plain function reference
        e = _expr_end(toks, j)
        if e == j:
            e += 1
        j = e + 1 if e < b and toks[e].value == "," else e
        out.append(("*opaque*", None, t.line))
    return out


def resolve_exports(exports):
    """{export name: local function name or None}: the last assignment wins;
    `module.exports = ...` starts over; an opaque entry makes every name uncertain."""
    out = {}
    for name, local, _ in exports:
        if name == "*reset*":
            out = {}
        elif name == "*opaque*":
            out["*opaque*"] = None
        else:
            out[name] = local
    return out


# ------------------------------------------------------------------ JSDoc
def jsdoc_types(doc):
    """({param: type text}, return type text or None) from a JSDoc comment."""
    params, ret = {}, None
    if not doc:
        return params, ret
    body = doc[3:-2]
    for m in re.finditer(r"@(param|arg|argument)\s+\{([^}]*)\}\s*(\[?[\w$.]+\]?)", body):
        params[m.group(3)] = m.group(2).strip()
    m = re.search(r"@returns?\s+\{([^}]*)\}", body)
    if m:
        ret = m.group(1).strip()
    return params, ret


# ------------------------------------------------------------------ the parser
class N:
    """An AST node: `t` is its type; other fields by type."""

    def __init__(self, t, line, **kw):
        self.t = t
        self.line = line
        self.__dict__.update(kw)

    def __repr__(self):
        fields = ", ".join(f"{k}={v!r}" for k, v in self.__dict__.items() if k not in ("t", "line"))
        return f"{self.t}({fields})"


ASSIGN_OPS = {"=", "+=", "-=", "*=", "/=", "%=", "<<=", ">>=", ">>>=", "&=", "|=", "^=", "**=", "&&=", "||=",
              "??="}
BINARY_PREC = [
    ("??",), ("||",), ("&&",), ("|",), ("^",), ("&",), ("==", "!=", "===", "!=="),
    ("<", ">", "<=", ">=", "instanceof", "in"), ("<<", ">>", ">>>"), ("+", "-"), ("*", "/", "%"),
]


class Parser:
    def __init__(self, toks, a, b):
        self.toks = toks
        self.k = a
        self.end = b   # exclusive

    # -- tokens
    def peek(self, o=0):
        j = self.k + o
        if j < self.end:
            return self.toks[j]
        line = self.toks[self.end].line if self.end < len(self.toks) else 1
        return Tok("eof", "", line, 0, 0, True)

    def at(self, value, o=0):
        t = self.peek(o)
        return t.kind in ("punct", "id") and t.value == value

    def next(self):
        t = self.peek()
        if t.kind == "eof":
            raise Unsupported(f"line {t.line}: unexpected end of the function")
        self.k += 1
        return t

    def expect(self, value):
        t = self.next()
        if t.value != value or t.kind not in ("punct", "id"):
            raise Unsupported(f"line {t.line}: expected `{value}`, found `{t.value}`")
        return t

    def fail(self, t, msg):
        raise Unsupported(f"line {t.line}: {msg}")

    def semicolon(self):
        """`;`, or automatic semicolon insertion before `}`, the end, or a newline."""
        t = self.peek()
        if t.kind == "punct" and t.value == ";":
            self.k += 1
            return
        if t.kind == "eof" or (t.kind == "punct" and t.value == "}") or t.nl:
            return
        self.fail(t, f"expected `;` before `{t.value}`")

    # -- statements
    def statements(self):
        out = []
        while self.peek().kind != "eof" and not self.at("}"):
            out.append(self.statement())
        return out

    def block(self):
        t = self.expect("{")
        body = self.statements()
        self.expect("}")
        return N("block", t.line, body=body)

    def statement(self):
        t = self.peek()
        v = t.value
        if t.kind == "punct" and v == "{":
            return self.block()
        if t.kind == "punct" and v == ";":
            self.k += 1
            return N("empty", t.line)
        if t.kind == "id":
            if v in ("let", "const", "var") and not (v == "let" and self.peek(1).kind == "punct"
                                                     and self.peek(1).value not in ("[", "{")):
                d = self.declaration()
                self.semicolon()
                return d
            if v == "if":
                self.next()
                self.expect("(")
                c = self.expression()
                self.expect(")")
                then = self.statement()
                other = None
                if self.at("else"):
                    self.next()
                    other = self.statement()
                return N("if", t.line, test=c, then=then, other=other)
            if v == "while":
                self.next()
                self.expect("(")
                c = self.expression()
                self.expect(")")
                return N("while", t.line, test=c, body=self.statement())
            if v == "do":
                self.fail(t, "`do ... while` loops are not supported (use `while`)")
            if v == "for":
                return self.for_statement()
            if v in ("break", "continue"):
                self.next()
                if self.peek().kind == "id" and not self.peek().nl:
                    self.fail(t, f"labelled `{v}` is not supported")
                self.semicolon()
                return N(v, t.line)
            if v == "return":
                self.next()
                e = None
                nt = self.peek()
                if not (nt.kind == "eof" or nt.nl or (nt.kind == "punct" and nt.value in (";", "}"))):
                    e = self.expression()
                self.semicolon()
                return N("return", t.line, value=e)
            if v in ("function", "class", "switch", "try", "throw", "with", "debugger", "import", "export",
                     "async", "yield", "await"):
                self.fail(t, f"`{v}` is not supported in a kernel")
            if self.at(":", 1):
                self.fail(t, "labelled statements are not supported")
        e = self.expression(statement=True)
        self.semicolon()
        return N("expr", t.line, expr=e)

    def declaration(self):
        kw = self.next()
        decls = []
        while True:
            name = self.next()
            if name.kind != "id" or name.value in KEYWORDS:
                self.fail(name, "destructuring declarations are not supported")
            init = None
            if self.at("="):
                self.next()
                init = self.assign_expr()
            decls.append((name.value, init, name.line))
            if self.at(","):
                self.next()
                continue
            break
        return N("decl", kw.line, kind=kw.value, decls=decls)

    def for_statement(self):
        t = self.next()
        if self.at("await"):
            self.fail(t, "`for await` is not supported")
        self.expect("(")
        init = None
        if self.at(";"):
            self.next()
        else:
            if self.peek().kind == "id" and self.peek().value in ("let", "const", "var"):
                init = self.declaration()
            else:
                init = N("expr", self.peek().line, expr=self.expression(statement=True))
            if self.at("of") or self.at("in"):
                self.fail(t, f"`for ... {self.peek().value}` is not supported: it uses the iteration protocol "
                             "or property enumeration; index the array with a counter instead")
            self.expect(";")
        test = None if self.at(";") else self.expression()
        self.expect(";")
        update = None if self.at(")") else self.expression(statement=True)
        self.expect(")")
        return N("for", t.line, init=init, test=test, update=update, body=self.statement())

    # -- expressions
    def expression(self, statement=False):
        e = self.assign_expr(statement)
        if self.at(","):
            self.fail(self.peek(), "the comma operator is not supported")
        return e

    def assign_expr(self, statement=False):
        t = self.peek()
        left = self.conditional()
        nt = self.peek()
        if nt.kind == "punct" and nt.value in ASSIGN_OPS:
            self.next()
            right = self.assign_expr()
            return N("assign", t.line, op=nt.value, target=left, value=right)
        if nt.kind == "punct" and nt.value == "=>":
            self.fail(nt, "arrow functions are not supported in a kernel")
        return left

    def conditional(self):
        t = self.peek()
        c = self.binary(0)
        if self.at("?"):
            self.next()
            a = self.assign_expr()
            self.expect(":")
            b = self.assign_expr()
            return N("cond", t.line, test=c, a=a, b=b)
        return c

    def binary(self, level):
        if level == len(BINARY_PREC):
            return self.exponent()
        left = self.binary(level + 1)
        while True:
            t = self.peek()
            if t.kind in ("punct", "id") and t.value in BINARY_PREC[level] and not (t.kind == "id" and t.value
                                                                                    not in ("in", "instanceof")):
                self.next()
                right = self.binary(level + 1)
                kind = "logical" if t.value in ("&&", "||", "??") else "binary"
                left = N(kind, t.line, op=t.value, a=left, b=right)
            else:
                return left

    def exponent(self):
        t = self.peek()
        base = self.unary()
        if self.at("**"):
            if base.t == "unary":
                self.fail(t, "a unary operator before `**` is a syntax error")
            self.next()
            return N("binary", t.line, op="**", a=base, b=self.exponent())
        return base

    def unary(self):
        t = self.peek()
        if t.kind == "punct" and t.value in ("!", "-", "+", "~"):
            self.next()
            return N("unary", t.line, op=t.value, e=self.unary())
        if t.kind == "punct" and t.value in ("++", "--"):
            self.next()
            return N("update", t.line, op=t.value, prefix=True, target=self.unary())
        if t.kind == "id" and t.value in ("typeof", "void", "delete", "await", "new"):
            self.fail(t, f"`{t.value}` is not supported in a kernel")
        e = self.postfix()
        nt = self.peek()
        if nt.kind == "punct" and nt.value in ("++", "--") and not nt.nl:
            self.next()
            return N("update", nt.line, op=nt.value, prefix=False, target=e)
        return e

    def postfix(self):
        e = self.primary()
        while True:
            t = self.peek()
            if t.kind == "punct" and t.value == ".":
                self.next()
                name = self.next()
                if name.kind != "id":
                    self.fail(name, "expected a property name")
                e = N("member", t.line, obj=e, prop=name.value)
            elif t.kind == "punct" and t.value == "?.":
                self.fail(t, "optional chaining is not supported")
            elif t.kind == "punct" and t.value == "[":
                self.next()
                idx = self.expression()
                self.expect("]")
                e = N("index", t.line, obj=e, idx=idx)
            elif t.kind == "punct" and t.value == "(":
                self.next()
                args = []
                while not self.at(")"):
                    if self.at("..."):
                        self.fail(self.peek(), "spread arguments are not supported")
                    args.append(self.assign_expr())
                    if not self.at(")"):
                        self.expect(",")
                self.expect(")")
                e = N("call", t.line, callee=e, args=args)
            elif t.kind == "tmpl":
                self.fail(t, "tagged templates are not supported")
            else:
                return e

    def primary(self):
        t = self.next()
        if t.kind == "num":
            return N("num", t.line, value=number_value(t.value), text=t.value)
        if t.kind == "id":
            if t.value in ("true", "false"):
                return N("bool", t.line, value=t.value == "true")
            if t.value in ("null", "undefined", "this", "arguments", "super", "function", "class", "new",
                           "import", "yield"):
                self.fail(t, f"`{t.value}` is not supported in a kernel")
            return N("name", t.line, id=t.value)
        if t.kind == "punct" and t.value == "(":
            e = self.expression()
            self.expect(")")
            return N("paren", t.line, e=e)
        if t.kind in ("str", "tmpl"):
            self.fail(t, "strings are not supported in a kernel")
        if t.kind == "regex":
            self.fail(t, "regular expressions are not supported in a kernel")
        if t.kind == "punct" and t.value in ("[", "{"):
            self.fail(t, "array and object literals are not supported in a kernel (they allocate)")
        self.fail(t, f"unexpected `{t.value}`")


def parse_function(info):
    """(param names, body statements) of a function found by scan_module."""
    toks = info["toks"]
    a, b = info["params"]
    names = []
    k = a
    while k < b:
        t = toks[k]
        if t.kind != "id" or t.value in KEYWORDS:
            raise Unsupported(f"line {t.line}: only plain parameters are supported (no defaults, rest or "
                              "destructuring)")
        if toks[k + 1].value == "=" and k + 1 < b:
            raise Unsupported(f"line {t.line}: default parameter values are not supported")
        names.append(t.value)
        k += 1
        if k < b:
            if toks[k].value != ",":
                raise Unsupported(f"line {toks[k].line}: only plain parameters are supported (no defaults, rest "
                                  "or destructuring)")
            k += 1
    ba, bb = info["body"]
    p = Parser(toks, ba + 1, bb)
    body = p.statements()
    if p.k != bb:
        raise Unsupported(f"line {toks[p.k].line}: unexpected `{toks[p.k].value}`")
    return names, body
