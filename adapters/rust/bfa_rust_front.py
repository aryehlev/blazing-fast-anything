"""Rust front-end: a Rust function to the annotated Python that BFA's
lowering reads, keeping Rust's semantics.

Rust code is read by a small parser for the subset BFA lowers (there is no
`syn` without third-party crates): items (`fn`, `mod`, `const`; anything else
is skipped), and in function bodies `let`, assignment and compound
assignment, `if`/`else`, `while`, `loop`, `for` over ranges and slices,
`break`, `continue`, `return`, arithmetic, comparisons, `as` casts,
indexing, `.len()` and the numeric methods listed below. Types come from the
signature, which Rust always spells out; locals are inferred the way rustc
does it, with integer literals that nothing constrains defaulting to i32.

Types: f64, i64, i32, usize (a value that is never negative), u8 (read from
byte slices), bool; parameters `&[T]` / `&mut [T]` / `&Vec<T>` with T in
f64 i64 i32 u8. How Rust differs from Python, and how it is kept:

* Integer `+ - *` overflow panics in debug builds and wraps in release
  builds: plain arithmetic is checked int64, and every overflow returns
  BFA_FALLBACK, so the original produces whichever the build does. i32, u8
  and usize results are range-checked the same way (`usize` subtraction
  below zero falls back). `wrapping_*` wrap (`_bfa_wrap64` / `_bfa_wrap32`).
* `/` truncates and `%` keeps the dividend's sign (`_bfa_tdiv`, `_bfa_tmod`);
  division by zero and MIN / -1, MIN % -1 panic in every build: fallback.
* f64 `/` is IEEE (`_bfa_fdiv`), `%` is fmod (`_bfa_cfmod`); rustc never
  contracts to FMA or reassociates.
* Indexing out of bounds panics: fallback (`xs[i]` for a range counter,
  `xs[_bfa_ix(e)]` otherwise; indices are usize, never negative).
* `as`: int to f64 rounds to nearest; f64 to int saturates (NaN is 0): the
  kernel falls back wherever the cast would saturate; int to i32 / u8
  truncates (`_bfa_wrap32`, `& 255`); int to usize falls back when negative.
* Methods: f64 abs sqrt floor ceil trunc recip is_nan is_finite
  is_infinite; integer abs pow min max wrapping_add/sub/mul/neg
  rem_euclid (positive constant); slice len is_empty, iter, iter_mut,
  enumerate, zip; ranges rev and step_by. Module `const`s of these types
  and `f64::INFINITY`, `i64::MAX`, `std::f64::consts::PI`, ...

Anything else is declined with a reason and a line number.
"""

import keyword
import math
import re

PY_RESERVED = set(keyword.kwlist) | set(keyword.softkwlist) | {
    "len", "range", "abs", "min", "max", "int", "float", "bool", "sum", "math", "assert"}
INTS = {"i64": (-(1 << 63), (1 << 63) - 1), "i32": (-(1 << 31), (1 << 31) - 1),
        "usize": (0, (1 << 63) - 1), "u8": (0, 255)}
SCALARS = {"f64", "i64", "i32", "usize", "u8", "bool"}
ELEMS = {"f64", "i64", "i32", "u8"}
I64_MIN_PY = "(-9223372036854775807 - 1)"


class Unsupported(Exception):
    pass


# =================================================================== lexer
class Tok:
    __slots__ = ("kind", "text", "line", "pos", "end")

    def __init__(self, kind, text, line, pos, end):
        self.kind, self.text, self.line, self.pos, self.end = kind, text, line, pos, end

    def __repr__(self):
        return f"{self.kind}:{self.text}@{self.line}"


PUNCTS = sorted([">>=", "<<=", "...", "..=", "::", "->", "=>", "==", "!=", "<=", ">=", "&&", "||", "+=", "-=",
                 "*=", "/=", "%=", "^=", "&=", "|=", "<<", ">>", ".."], key=len, reverse=True)
NUM_RE = re.compile(r"0[xX][0-9a-fA-F_]+|0[oO][0-7_]+|0[bB][01_]+|[0-9][0-9_]*")
IDENT_RE = re.compile(r"(r#)?[A-Za-z_][A-Za-z0-9_]*")


def tokenize(src):
    toks = []
    i, n, line = 0, len(src), 1

    def add(kind, start, end):
        toks.append(Tok(kind, src[start:end], line, start, end))

    while i < n:
        c = src[i]
        if c == "\n":
            line += 1
            i += 1
            continue
        if c.isspace():
            i += 1
            continue
        if src.startswith("//", i):
            j = src.find("\n", i)
            i = n if j < 0 else j
            continue
        if src.startswith("/*", i):
            depth, j = 1, i + 2
            while j < n and depth:
                if src.startswith("/*", j):
                    depth, j = depth + 1, j + 2
                elif src.startswith("*/", j):
                    depth, j = depth - 1, j + 2
                else:
                    j += 1
            line += src.count("\n", i, j)
            i = j
            continue
        m = re.match(r'b?r(#*)"', src[i:i + 300]) if c in "rb" else None
        if m:
            close = '"' + m.group(1)
            j = src.find(close, i + len(m.group(0)))
            j = n if j < 0 else j + len(close)
            add("str", i, j)
            line += src.count("\n", i, j)
            i = j
            continue
        if c == '"' or (c == "b" and src.startswith('b"', i)):
            j = i + (2 if c == "b" else 1)
            while j < n and src[j] != '"':
                j += 2 if src[j] == "\\" else 1
            j = min(n, j + 1)
            add("str", i, j)
            line += src.count("\n", i, j)
            i = j
            continue
        if c == "'" or (c == "b" and src.startswith("b'", i)):
            k = i + (2 if c == "b" else 1)
            m = re.match(r"\\(x[0-9a-fA-F]{2}|u\{[0-9a-fA-F_]+\}|.)'|[^\\']'", src[k:k + 16])
            if m:
                add("char", i, k + len(m.group(0)))
                i = k + len(m.group(0))
                continue
            m = IDENT_RE.match(src, k)
            if m and c == "'":
                add("lifetime", i, m.end())
                i = m.end()
                continue
            raise Unsupported(f"line {line}: cannot read a character literal")
        if c.isdigit():
            m = NUM_RE.match(src, i)
            j = m.end()
            kind = "int"
            if not m.group(0)[:2].lower() in ("0x", "0o", "0b"):
                if j < n and src[j] == "." and not (j + 1 < n and (src[j + 1] == "." or src[j + 1] == "_"
                                                                     or src[j + 1].isalpha())):
                    j += 1
                    kind = "float"
                    m2 = re.match(r"[0-9][0-9_]*", src[j:])
                    if m2:
                        j += m2.end()
                m3 = re.match(r"[eE][+-]?[0-9_]+", src[j:])
                if m3:
                    j += m3.end()
                    kind = "float"
            m4 = re.match(r"[A-Za-z_][A-Za-z0-9_]*", src[j:])
            if m4:
                j += m4.end()
                if m4.group(0) in ("f32", "f64"):
                    kind = "float"
            add(kind, i, j)
            i = j
            continue
        m = IDENT_RE.match(src, i)
        if m:
            add("ident", i, m.end())
            i = m.end()
            continue
        p = next((p for p in PUNCTS if src.startswith(p, i)), c)
        add("punct", i, i + len(p))
        i += len(p)
    toks.append(Tok("eof", "", line, n, n))
    return toks


# ================================================================= syntax
class N:
    """An AST node: kind, line and fields."""

    def __init__(self, kind, line, **kw):
        self.kind = kind
        self.line = line
        self.__dict__.update(kw)

    def __repr__(self):
        return f"N({self.kind}@{self.line})"


BIN_PREC = [("||",), ("&&",), ("==", "!=", "<", ">", "<=", ">="), ("|",), ("^",), ("&",), ("<<", ">>"),
            ("+", "-"), ("*", "/", "%")]
ASSIGN_OPS = {"=", "+=", "-=", "*=", "/=", "%=", "^=", "&=", "|=", "<<=", ">>="}
BLOCK_LIKE = {"if", "while", "loop", "for", "block", "unsafe", "match"}


class Parser:
    def __init__(self, toks, i=0, end=None):
        self.t = toks
        self.i = i
        self.end = len(toks) - 1 if end is None else end

    # -- helpers
    def peek(self, k=0):
        j = self.i + k
        return self.t[j] if j < self.end else self.t[-1]

    def at(self, text, k=0):
        tk = self.peek(k)
        return tk.kind in ("punct", "ident") and tk.text == text

    def next(self):
        tk = self.peek()
        if self.i < self.end:
            self.i += 1
        return tk

    def expect(self, text):
        tk = self.next()
        if tk.text != text or tk.kind not in ("punct", "ident"):
            raise Unsupported(f"line {tk.line}: expected `{text}`, found `{tk.text or 'end'}`")
        return tk

    def fail(self, tk, msg):
        raise Unsupported(f"line {tk.line}: {msg}")

    def skip_balanced(self):
        """Skip one token, or a whole (...) [...] {...} group."""
        tk = self.next()
        pairs = {"(": ")", "[": "]", "{": "}"}
        if tk.kind == "punct" and tk.text in pairs:
            depth = 1
            while depth and self.peek().kind != "eof":
                x = self.next()
                if x.kind == "punct" and x.text in pairs:
                    depth += 1
                elif x.kind == "punct" and x.text in pairs.values():
                    depth -= 1
        return tk

    def match_close(self, i):
        """Index of the bracket closing the one at token i."""
        pairs = {"(": ")", "[": "]", "{": "}"}
        depth = 0
        for j in range(i, len(self.t)):
            x = self.t[j]
            if x.kind == "punct" and x.text in pairs:
                depth += 1
            elif x.kind == "punct" and x.text in pairs.values():
                depth -= 1
                if depth == 0:
                    return j
        raise Unsupported(f"line {self.t[i].line}: unbalanced `{self.t[i].text}`")

    # -- types
    def type_(self):
        tk = self.peek()
        if self.at("&"):
            self.next()
            if self.peek().kind == "lifetime":
                self.next()
            mut = False
            if self.at("mut"):
                self.next()
                mut = True
            return ("ref", mut, self.type_())
        if self.at("&&"):
            self.fail(tk, "a reference to a reference")
        if self.at("["):
            self.next()
            inner = self.type_()
            if self.at(";"):
                self.next()
                while not self.at("]") and self.peek().kind != "eof":
                    self.next()
                self.expect("]")
                return ("array", inner)
            self.expect("]")
            return ("slice", inner)
        if self.at("("):
            self.next()
            if self.at(")"):
                self.next()
                return ("unit",)
            depth = 1
            while depth and self.peek().kind != "eof":
                x = self.next()
                depth += {"(": 1, ")": -1}.get(x.text, 0) if x.kind == "punct" else 0
            return ("other", "tuple")
        if tk.kind == "ident":
            path = [self.next().text]
            while self.at("::"):
                self.next()
                path.append(self.next().text)
            name = "::".join(path)
            if self.at("<"):
                self.next()
                args = [self.type_()]
                while self.at(","):
                    self.next()
                    args.append(self.type_())
                if self.at(">>"):  # `Vec<Vec<T>>`: the outer `>` is still due
                    self.t[self.i] = Tok("punct", ">", self.peek().line, self.peek().pos + 1, self.peek().end)
                else:
                    self.expect(">")
                if name in ("Vec", "std::vec::Vec", "alloc::vec::Vec") and len(args) == 1:
                    return ("vec", args[0])
                return ("other", name)
            return ("prim", name) if name in SCALARS | {"f32", "u16", "u32", "u64", "u128", "i8", "i16",
                                                        "i128", "isize", "char", "str"} else ("other", name)
        self.fail(tk, f"cannot read the type at `{tk.text}`")

    # -- patterns
    def pattern(self):
        tk = self.peek()
        if self.at("&"):
            self.next()
            return N("pref", tk.line, inner=self.pattern())
        if self.at("("):
            self.next()
            items = []
            while not self.at(")"):
                items.append(self.pattern())
                if self.at(","):
                    self.next()
            self.expect(")")
            return N("ptuple", tk.line, items=items)
        mut = False
        if self.at("mut"):
            self.next()
            mut = True
        if self.at("ref"):
            self.fail(tk, "`ref` patterns are not supported")
        x = self.next()
        if x.kind != "ident":
            self.fail(x, f"pattern `{x.text}` is not supported")
        if x.text == "_":
            return N("pwild", x.line)
        return N("pident", x.line, name=x.text, mut=mut)

    # -- statements
    def block(self):
        open_ = self.expect("{")
        stmts, tail = [], None
        while not self.at("}"):
            if self.peek().kind == "eof":
                self.fail(open_, "unterminated block")
            if self.at(";"):
                self.next()
                continue
            tk = self.peek()
            if self.at("let"):
                self.next()
                pat = self.pattern()
                ty = None
                if self.at(":"):
                    self.next()
                    ty = self.type_()
                init = None
                if self.at("="):
                    self.next()
                    init = self.expr()
                if self.at("else"):
                    self.fail(tk, "`let ... else` is not supported")
                self.expect(";")
                stmts.append(N("let", tk.line, pat=pat, ty=ty, init=init))
                continue
            if tk.kind == "ident" and tk.text in ("fn", "struct", "enum", "impl", "trait", "mod", "use", "const",
                                                 "static", "type", "macro_rules") or self.at("#"):
                self.fail(tk, "items and attributes inside a function body are not supported")
            e = self.expr_stmt()
            if self.at(";"):
                self.next()
                stmts.append(N("expr", tk.line, e=e, semi=True))
            elif self.at("}"):
                tail = e
            elif e.kind in BLOCK_LIKE:
                stmts.append(N("expr", tk.line, e=e, semi=False))
            else:
                self.fail(self.peek(), f"expected `;`, found `{self.peek().text}`")
        close = self.expect("}")
        return N("block", open_.line, stmts=stmts, tail=tail, close_line=close.line)

    def expr_stmt(self):
        """An expression statement: a block-like expression ends it."""
        tk = self.peek()
        if tk.kind == "ident" and tk.text in ("if", "while", "loop", "for", "match", "unsafe") or self.at("{"):
            e = self.primary()
            if not (self.at(".") or self.at("?")):
                return e
            self.fail(tk, "a method call on a block-like expression")
        lhs = self.expr(no_assign=True)
        if self.peek().kind == "punct" and self.peek().text in ASSIGN_OPS:
            op = self.next().text
            rhs = self.expr()
            return N("assign", tk.line, op=op, target=lhs, value=rhs)
        return lhs

    # -- expressions
    def expr(self, no_assign=False, no_struct=False):
        e = self.range_expr(no_struct)
        if not no_assign and self.peek().kind == "punct" and self.peek().text in ASSIGN_OPS:
            self.fail(self.peek(), "an assignment used as a value")
        return e

    def range_expr(self, no_struct):
        tk = self.peek()
        if self.at("..") or self.at("..="):
            self.fail(tk, "open ranges are not supported")
        lo = self.binary(0, no_struct)
        if self.at("..") or self.at("..="):
            incl = self.next().text == "..="
            if self.at("{") or self.at(")") or self.at("]") or self.at(";") or self.at(","):
                self.fail(tk, "open ranges are not supported")
            hi = self.binary(0, no_struct)
            return N("range", tk.line, lo=lo, hi=hi, incl=incl)
        return lo

    def binary(self, level, no_struct):
        if level == len(BIN_PREC):
            return self.cast(no_struct)
        lhs = self.binary(level + 1, no_struct)
        while self.peek().kind == "punct" and self.peek().text in BIN_PREC[level]:
            op = self.next()
            rhs = self.binary(level + 1, no_struct)
            if level == 2 and self.peek().kind == "punct" and self.peek().text in BIN_PREC[2]:
                self.fail(op, "chained comparisons do not compile in Rust")
            lhs = N("bin", op.line, op=op.text, l=lhs, r=rhs)
        return lhs

    def cast(self, no_struct):
        e = self.unary(no_struct)
        while self.at("as"):
            tk = self.next()
            e = N("cast", tk.line, e=e, ty=self.type_())
        return e

    def unary(self, no_struct):
        tk = self.peek()
        if self.at("-") or self.at("!") or self.at("*"):
            self.next()
            return N("un", tk.line, op=tk.text, e=self.unary(no_struct))
        if self.at("&") or self.at("&&"):
            self.next()
            mut = False
            if self.at("mut"):
                self.next()
                mut = True
            inner = self.unary(no_struct)
            if tk.text == "&&":
                inner = N("ref", tk.line, mut=False, e=inner)
            return N("ref", tk.line, mut=mut, e=inner)
        return self.postfix(no_struct)

    def args(self):
        self.expect("(")
        out = []
        while not self.at(")"):
            out.append(self.expr())
            if not self.at(")"):
                self.expect(",")
        self.expect(")")
        return out

    def postfix(self, no_struct):
        e = self.primary(no_struct)
        while True:
            tk = self.peek()
            if self.at("."):
                self.next()
                name = self.next()
                if name.kind == "int":
                    self.fail(name, "tuple fields are not supported")
                if name.kind != "ident":
                    self.fail(name, f"unexpected `{name.text}` after `.`")
                turbofish = None
                if self.at("::"):
                    self.next()
                    self.expect("<")
                    turbofish = self.type_()
                    self.expect(">")
                if self.at("("):
                    e = N("mcall", tk.line, recv=e, name=name.text, args=self.args(), turbofish=turbofish)
                else:
                    self.fail(name, f"field access `.{name.text}` is not supported")
            elif self.at("["):
                self.next()
                idx = self.expr()
                self.expect("]")
                e = N("index", tk.line, e=e, idx=idx)
            elif self.at("("):
                e = N("call", tk.line, f=e, args=self.args())
            elif self.at("?"):
                self.fail(tk, "`?` is not supported")
            else:
                return e

    def primary(self, no_struct=False):
        tk = self.peek()
        if tk.kind == "int" or tk.kind == "float":
            self.next()
            return N("lit", tk.line, lk=tk.kind, text=tk.text)
        if tk.kind in ("str", "char"):
            self.fail(tk, "string and character literals are not supported")
        if self.at("("):
            self.next()
            if self.at(")"):
                self.next()
                return N("unitlit", tk.line)
            e = self.expr()
            if self.at(","):
                self.fail(tk, "tuples are not supported")
            self.expect(")")
            return N("paren", tk.line, e=e)
        if self.at("{"):
            return self.block()
        if self.at("["):
            self.fail(tk, "array literals are not supported")
        if self.at("|") or self.at("||") or self.at("move"):
            self.fail(tk, "closures are not supported")
        if tk.kind != "ident":
            self.fail(tk, f"unexpected `{tk.text}`")
        w = tk.text
        if w == "true" or w == "false":
            self.next()
            return N("bool", tk.line, value=(w == "true"))
        if w == "if":
            return self.if_()
        if w == "while":
            self.next()
            if self.at("let"):
                self.fail(tk, "`while let` is not supported")
            cond = self.expr(no_struct=True)
            return N("while", tk.line, cond=cond, body=self.block())
        if w == "loop":
            self.next()
            return N("loop", tk.line, body=self.block())
        if w == "for":
            self.next()
            pat = self.pattern()
            self.expect("in")
            it = self.expr(no_struct=True)
            return N("for", tk.line, pat=pat, iter=it, body=self.block())
        if w == "unsafe":
            self.fail(tk, "`unsafe` blocks are not supported")
        if w == "match":
            self.fail(tk, "`match` is not supported")
        if w == "return":
            self.next()
            val = None
            if not (self.at(";") or self.at("}")):
                val = self.expr()
            return N("return", tk.line, e=val)
        if w == "break" or w == "continue":
            self.next()
            if self.peek().kind == "lifetime":
                self.fail(tk, "labelled loops are not supported")
            if w == "break" and not (self.at(";") or self.at("}")):
                self.fail(tk, "`break` with a value is not supported")
            return N(w, tk.line)
        if self.peek(1).kind == "lifetime" or tk.kind == "lifetime":
            self.fail(tk, "labelled loops are not supported")
        # a path
        path = [self.next().text]
        while self.at("::"):
            self.next()
            if self.at("<"):
                self.fail(tk, "generic arguments are not supported")
            path.append(self.next().text)
        if self.at("!"):
            self.fail(tk, f"macro `{path[-1]}!` is not supported")
        return N("path", tk.line, path=path)

    def if_(self):
        tk = self.expect("if")
        if self.at("let"):
            self.fail(tk, "`if let` is not supported")
        cond = self.expr(no_struct=True)
        then = self.block()
        els = None
        if self.at("else"):
            self.next()
            els = self.if_() if self.at("if") else self.block()
        return N("if", tk.line, cond=cond, then=then, els=els)


# ================================================================== items
def parse_items(toks, i=0, end=None):
    """Items of a module body: fns, mods and consts (others skipped).
    Returns (items, inner attribute texts)."""
    p = Parser(toks, i, end)
    items, inner = [], []
    while p.peek().kind != "eof" and p.i < p.end:
        start = p.i
        attrs = []
        while p.at("#"):
            j = p.i
            p.next()
            is_inner = p.at("!")
            if is_inner:
                p.next()
            if not p.at("["):
                break
            close = p.match_close(p.i)
            text = "".join(t.text for t in toks[p.i + 1:close])
            p.i = close + 1
            (inner if is_inner else attrs).append(text)
            _ = j
        if p.i >= p.end or p.peek().kind == "eof":
            break
        first = p.peek()
        vis = None
        if p.at("pub"):
            p.next()
            vis = "pub"
            if p.at("("):
                close = p.match_close(p.i)
                vis = "pub(" + "".join(t.text for t in toks[p.i + 1:close]) + ")"
                p.i = close + 1
        quals = []
        while p.peek().kind == "ident" and p.peek().text in ("const", "async", "unsafe", "extern", "default") \
                and not (p.peek().text == "const" and p.peek(1).kind == "ident" and p.peek(1).text != "fn"
                         and p.peek(2).text == ":"):
            q = p.next().text
            if q == "extern" and p.peek().kind == "str":
                q += " " + p.next().text
            quals.append(q)
        kw = p.peek()
        if kw.kind == "ident" and kw.text == "fn":
            p.next()
            name = p.next()
            generics = False
            if p.at("<"):
                generics = True
                depth = 0
                while True:
                    x = p.next()
                    if x.text == "<":
                        depth += 1
                    elif x.text == ">":
                        depth -= 1
                    elif x.text == ">>":
                        depth -= 2
                    if depth <= 0 or x.kind == "eof":
                        break
            if not p.at("("):
                p.fail(p.peek(), f"cannot read the parameters of `{name.text}`")
            pclose = p.match_close(p.i)
            params_range = (p.i + 1, pclose)
            p.i = pclose + 1
            ret_range = None
            if p.at("->"):
                p.next()
                s = p.i
                while not (p.at("{") or p.at(";") or p.at("where")) and p.peek().kind != "eof":
                    p.skip_balanced()
                ret_range = (s, p.i)
            where = False
            if p.at("where"):
                where = True
                while not (p.at("{") or p.at(";")) and p.peek().kind != "eof":
                    p.skip_balanced()
            body = None
            if p.at("{"):
                bclose = p.match_close(p.i)
                body = (p.i, bclose)
                p.i = bclose + 1
            else:
                p.next()
            items.append({"kind": "fn", "name": name.text, "vis": vis, "quals": quals, "attrs": attrs,
                          "generics": generics or where, "params": params_range, "ret": ret_range, "body": body,
                          "first_tok": start, "fn_tok": first, "line": first.line, "name_line": name.line,
                          "end_line": toks[body[1]].line if body else name.line})
            continue
        if kw.kind == "ident" and kw.text == "mod":
            p.next()
            name = p.next().text
            if p.at(";"):
                p.next()
                items.append({"kind": "mod", "name": name, "vis": vis, "attrs": attrs, "inline": None,
                              "line": kw.line})
            elif p.at("{"):
                close = p.match_close(p.i)
                items.append({"kind": "mod", "name": name, "vis": vis, "attrs": attrs, "inline": (p.i + 1, close),
                              "line": kw.line})
                p.i = close + 1
            continue
        if kw.kind == "ident" and kw.text == "const" and p.peek(1).kind == "ident" and p.peek(2).text == ":":
            p.next()
            name = p.next().text
            p.expect(":")
            ts = p.i
            try:
                ty = p.type_()
            except Unsupported:
                ty = ("other", "?")
            if not p.at("="):
                p.i = ts
                while not p.at("=") and p.peek().kind != "eof":
                    p.skip_balanced()
                ty = ("other", "?")
            p.expect("=")
            es = p.i
            while not p.at(";") and p.peek().kind != "eof":
                p.skip_balanced()
            items.append({"kind": "const", "name": name, "ty": ty, "expr": (es, p.i), "line": kw.line,
                          "attrs": attrs})
            p.next()
            continue
        # anything else: skip to the end of the item
        p.i = max(p.i, start)
        if p.i == start:
            p.next() if not p.peek().text in ("(", "[", "{") else None
        while p.peek().kind != "eof" and p.i < p.end:
            if p.at(";"):
                p.next()
                break
            if p.at("{"):
                p.skip_balanced()
                if p.at(";"):
                    p.next()
                break
            p.skip_balanced()
    return items, inner


# ================================================================== types
class TV:
    """A type variable: union-find, with a literal kind (int / float)."""
    __slots__ = ("parent", "ty", "lit", "where")

    def __init__(self, ty=None, lit=None, where=None):
        self.parent = None
        self.ty = ty
        self.lit = lit
        self.where = where

    def find(self):
        x = self
        while x.parent is not None:
            x = x.parent
        return x


def type_of_rust(t, line, what):
    """Rust type (as parsed) -> BFA scalar or ('slice', elem, mut)."""
    if t[0] == "prim" and t[1] in SCALARS:
        return t[1]
    if t[0] == "ref" and (t[2][0] == "slice" or (t[2][0] == "vec" and not t[1])):
        inner = t[2][1]
        if inner[0] == "prim" and inner[1] in ELEMS:
            return ("slice", inner[1], t[1])
        raise Unsupported(f"line {line}: {what}: slices of {fmt_type(inner)} are not supported "
                          "(f64, i64, i32, u8)")
    if t[0] == "unit":
        return "unit"
    raise Unsupported(f"line {line}: {what}: type `{fmt_type(t)}` is not supported (f64 i64 i32 usize u8 bool, "
                      "&[T] and &mut [T])")


def fmt_type(t):
    if t[0] in ("prim", "other"):
        return t[1]
    if t[0] == "ref":
        return "&" + ("mut " if t[1] else "") + fmt_type(t[2])
    if t[0] == "slice":
        return f"[{fmt_type(t[1])}]"
    if t[0] == "vec":
        return f"Vec<{fmt_type(t[1])}>"
    if t[0] == "array":
        return f"[{fmt_type(t[1])}; N]"
    return "()" if t[0] == "unit" else "?"


def parse_int(text):
    """(value, suffix) of an integer literal token."""
    m = re.fullmatch(r"(0[xX][0-9a-fA-F_]+|0[oO][0-7_]+|0[bB][01_]+|[0-9][0-9_]*)([iu](8|16|32|64|128|size))?",
                     text)
    if not m:
        raise ValueError(text)
    digits = m.group(1).replace("_", "")
    base = {"0x": 16, "0o": 8, "0b": 2}.get(digits[:2].lower(), 10)
    return int(digits[2:] if base != 10 else digits, base), m.group(2)


def parse_float(text):
    m = re.fullmatch(r"([0-9][0-9_]*(\.[0-9_]*)?([eE][+-]?[0-9_]+)?)(f32|f64)?", text)
    if not m:
        raise ValueError(text)
    return float(m.group(1).replace("_", "")), m.group(4)


F64_CONSTS = {"INFINITY": math.inf, "NEG_INFINITY": -math.inf, "MAX": 1.7976931348623157e308,
              "MIN": -1.7976931348623157e308, "MIN_POSITIVE": 2.2250738585072014e-308,
              "EPSILON": 2.220446049250313e-16}
F64_MATH = {"PI": math.pi, "E": math.e, "TAU": math.tau, "SQRT_2": math.sqrt(2.0), "FRAC_PI_2": math.pi / 2,
            "FRAC_PI_4": math.pi / 4}


def assoc_const(path):
    """(type, value) of `f64::MAX`, `i64::MIN`, `std::f64::consts::PI`, ... or None."""
    p = [x for x in path if x not in ("std", "core")]
    if len(p) == 2 and p[0] == "f64" and p[1] in F64_CONSTS:
        return "f64", F64_CONSTS[p[1]]
    if len(p) == 3 and p[0] == "f64" and p[1] == "consts" and p[2] in F64_MATH:
        return "f64", F64_MATH[p[2]]
    if len(p) == 2 and p[0] in INTS and p[1] in ("MAX", "MIN"):
        lo, hi = INTS[p[0]]
        if p[0] == "usize" and p[1] == "MAX":
            return None
        return p[0], (hi if p[1] == "MAX" else lo)
    return None


def py_float(v):
    if math.isinf(v):
        return "1e999" if v > 0 else "(-1e999)"
    r = repr(float(v))
    return f"({r})" if r.startswith("-") else r


def py_int(v):
    if v == -(1 << 63):
        return I64_MIN_PY
    return f"({v})" if v < 0 else str(v)


def eval_const(toks, rng, ty, consts):
    """Value of a module const of a supported type, from literals and other consts."""
    p = Parser(toks, rng[0], rng[1])
    e = p.expr()
    if p.i != rng[1]:
        raise Unsupported("not a literal expression")

    def ev(e):
        if e.kind == "lit":
            if e.lk == "int":
                v, _ = parse_int(e.text)
                return float(v) if ty == "f64" else v
            v, _ = parse_float(e.text)
            return v
        if e.kind == "paren":
            return ev(e.e)
        if e.kind == "un" and e.op == "-":
            return -ev(e.e)
        if e.kind == "path":
            if len(e.path) == 1 and e.path[0] in consts:
                return consts[e.path[0]][1]
            c = assoc_const(e.path)
            if c:
                return c[1]
        if e.kind == "bin" and e.op in ("+", "-", "*") and ty != "f64":
            a, b = ev(e.l), ev(e.r)
            return {"+": a + b, "-": a - b, "*": a * b}[e.op]
        if e.kind == "bin" and e.op in ("|", "&", "^", "<<") and ty != "f64":
            a, b = ev(e.l), ev(e.r)
            return {"|": a | b, "&": a & b, "^": a ^ b, "<<": a << b if 0 <= b < 64 else None}[e.op]
        if e.kind == "bool":
            return e.value
        raise Unsupported("not a literal expression")
    v = ev(e)
    if ty in INTS:
        if not isinstance(v, int) or isinstance(v, bool) or not INTS[ty][0] <= v <= INTS[ty][1]:
            raise Unsupported("value out of range")
    elif ty == "f64":
        v = float(v)
    elif ty == "bool":
        if not isinstance(v, bool):
            raise Unsupported("not a bool")
    return v


# ============================================================= translation
class Ctx:
    """Where an expression is translated: `pre` collects statements to run
    before it (range checks on temporaries); None means inline checks (an
    operand Rust may not evaluate: right of && / ||, an if-expression arm)."""

    def __init__(self, pre):
        self.pre = pre

    def inline(self):
        return Ctx(None)


class Translator:
    def __init__(self, fn, toks, consts, src_lines):
        self.fn = fn
        self.toks = toks
        self.consts = consts               # name -> (type, value)
        self.used_consts = {}              # name -> (type, value)
        self.lines = src_lines
        self.out = []                      # (indent, text, rust line)
        self.names = set()
        self.scopes = [{}]
        self.ntemp = 0
        self.mutated = set()

    def fail(self, node, msg):
        ln = getattr(node, "line", None)
        raise Unsupported(f"line {ln}: {msg}" if ln else msg)

    def emit(self, ind, text, line):
        self.out.append((ind, text, line))

    # ------------------------------------------------------------ names
    def fresh(self, base):
        base = base.lstrip("_") or "v"
        if base.startswith("r#"):
            base = base[2:]
        name = base + "_" if base in PY_RESERVED or base.startswith("bfa") else base
        k = 1
        cand = name
        while cand in self.names:
            k += 1
            cand = f"{name}__{k}"
        self.names.add(cand)
        return cand

    def temp(self):
        self.ntemp += 1
        return self.fresh(f"t__{self.ntemp}")

    def bind(self, name, info):
        self.scopes[-1][name] = info

    def lookup(self, name):
        for sc in reversed(self.scopes):
            if name in sc:
                return sc[name]
        return None

    # --------------------------------------------------------- inference
    def unify(self, a, b, node):
        a, b = a.find(), b.find()
        if a is b:
            return a
        if a.ty and b.ty:
            if a.ty != b.ty:
                self.fail(node, f"cannot follow the types here ({show(a.ty)} and {show(b.ty)})")
            b.parent = a
            return a
        if a.ty is None and b.ty is not None:
            a, b = b, a
        # a may be concrete; b is not
        lit = a.lit or b.lit
        if a.lit and b.lit and a.lit != b.lit:
            self.fail(node, "an integer and a float literal meet")
        if a.ty:
            if lit == "int" and a.ty not in INTS:
                self.fail(node, f"an integer literal used as {show(a.ty)}")
            if lit == "float" and a.ty != "f64":
                self.fail(node, f"a float literal used as {show(a.ty)}")
        b.parent = a
        a.lit = lit
        return a

    def conc(self, ty):
        return TV(ty=ty)

    def infer_fn(self, params, ret):
        self.ret_tv = self.conc(ret)
        self.tv_of = {}
        self.infer_scopes = [dict((n, self.conc(t)) for n, t in params.items())]
        body = self.fn_body
        self.infer_block(body, self.ret_tv)

    def ivar(self, name, node):
        for sc in reversed(self.infer_scopes):
            if name in sc:
                return sc[name]
        if name in self.consts:
            return self.conc(self.consts[name][0])
        self.fail(node, f"`{name}` is not a local variable, parameter or supported constant of this module")

    def infer_block(self, b, want=None):
        self.infer_scopes.append({})
        for s in b.stmts:
            self.infer_stmt(s)
        if b.tail is not None:
            t = self.infer(b.tail)
            if want is not None:
                self.unify(t, want, b.tail)
            res = t
        else:
            res = self.conc("unit")
            last = b.stmts[-1] if b.stmts else None
            diverges = last is not None and last.kind == "expr" and last.e.kind in ("return", "break", "continue")
            if want is not None and want.find().ty != "unit" and not diverges and not self.ends_in_return(b):
                self.fail(b, "the block has no value")
        self.infer_scopes.pop()
        self.tv_of[id(b)] = res
        return res

    @staticmethod
    def ends_in_return(b):
        if not b.stmts or b.tail is not None:
            return False
        last = b.stmts[-1]
        if last.kind != "expr":
            return False
        e = last.e
        if e.kind == "return":
            return True
        if e.kind == "loop":
            return True  # leaves only through return (break values are declined)
        if e.kind == "if" and e.els is not None:
            def arms(x):
                if x.kind == "if":
                    return [x.then] + (arms(x.els) if x.els is not None else [None])
                return [x]
            return all(a is not None and (a.tail is None and Translator.ends_in_return(a)) for a in arms(e))
        return False

    def infer_stmt(self, s):
        if s.kind == "let":
            tv = TV()
            if s.ty is not None:
                t = type_of_rust(s.ty, s.line, "a local")
                if not isinstance(t, str) or t == "unit":
                    self.fail(s, "locals must be numbers or bools")
                tv = self.conc(t)
            if s.init is not None:
                self.unify(tv, self.infer(s.init), s)
            pat = s.pat
            if pat.kind == "pwild":
                self.fail(s, "`let _ = ...` is not supported")
            if pat.kind != "pident":
                self.fail(s, "only `let name` and `let mut name` are supported")
            self.tv_of[id(s)] = tv
            self.infer_scopes[-1][pat.name] = tv
            return
        self.infer(s.e)

    def infer(self, e):
        tv = self._infer(e)
        self.tv_of[id(e)] = tv
        return tv

    def _infer(self, e):
        k = e.kind
        if k == "lit":
            if e.lk == "int":
                try:
                    _, suf = parse_int(e.text)
                except ValueError:
                    self.fail(e, f"cannot read the literal {e.text}")
                if suf:
                    if suf not in INTS:
                        self.fail(e, f"`{suf}` literals are not supported")
                    return self.conc(suf)
                return TV(lit="int")
            try:
                _, suf = parse_float(e.text)
            except ValueError:
                self.fail(e, f"cannot read the literal {e.text}")
            if suf == "f32":
                self.fail(e, "f32 is not supported")
            return self.conc("f64") if suf else TV(lit="float")
        if k == "bool":
            return self.conc("bool")
        if k == "unitlit":
            return self.conc("unit")
        if k == "paren":
            return self.infer(e.e)
        if k == "path":
            if len(e.path) == 1:
                return self.ivar(e.path[0], e)
            c = assoc_const(e.path)
            if c is None:
                self.fail(e, f"`{'::'.join(e.path)}` is not supported")
            return self.conc(c[0])
        if k == "un":
            t = self.infer(e.e)
            if e.op == "-" or e.op == "*":
                return t
            return t  # `!`: bool or integer, same type
        if k == "ref":
            return self.infer(e.e)
        if k == "bin":
            a, b = self.infer(e.l), self.infer(e.r)
            if e.op in ("&&", "||"):
                self.unify(a, self.conc("bool"), e)
                self.unify(b, self.conc("bool"), e)
                return self.conc("bool")
            if e.op in ("==", "!=", "<", ">", "<=", ">="):
                self.unify(a, b, e)
                return self.conc("bool")
            if e.op in ("<<", ">>"):
                return a
            return self.unify(a, b, e)
        if k == "cast":
            self.infer(e.e)
            t = type_of_rust(e.ty, e.line, "a cast")
            if not isinstance(t, str) or t == "unit":
                self.fail(e, "casts to numbers only")
            return self.conc(t)
        if k == "index":
            seq = self.slice_of(e.e)
            if seq is None:
                self.fail(e, "only slice parameters can be indexed")
            if e.idx.kind == "range":
                self.fail(e, "sub-slices are not supported")
            self.unify(self.infer(e.idx), self.conc("usize"), e)
            return self.conc(seq[1])
        if k == "mcall":
            return self.infer_method(e)
        if k == "call":
            self.fail(e, "function calls are not supported (only operators and methods of numbers and slices)")
        if k == "if":
            self.unify(self.infer(e.cond), self.conc("bool"), e.cond)
            t1 = self.infer_block(e.then)
            if e.els is None:
                return self.conc("unit")
            t2 = self.infer(e.els) if e.els.kind == "if" else self.infer_block(e.els)
            if t1.find().ty == "unit" or t2.find().ty == "unit":
                return self.conc("unit")
            if self.ends_in_return(e.then) or self.ends_in_return(e.els) if e.els.kind == "block" else False:
                return t2 if self.ends_in_return(e.then) else t1
            return self.unify(t1, t2, e)
        if k == "block":
            return self.infer_block(e)
        if k == "while":
            self.unify(self.infer(e.cond), self.conc("bool"), e.cond)
            self.infer_block(e.body)
            return self.conc("unit")
        if k == "loop":
            self.infer_block(e.body)
            return self.conc("unit")
        if k == "for":
            return self.infer_for(e)
        if k == "range":
            a, b = self.infer(e.lo), self.infer(e.hi)
            return self.unify(a, b, e)
        if k == "return":
            if e.e is None:
                self.unify(self.conc("unit"), self.ret_tv, e)
            else:
                self.unify(self.infer(e.e), self.ret_tv, e)
            return self.conc("unit")
        if k in ("break", "continue"):
            return self.conc("unit")
        if k == "assign":
            t = self.infer(e.target)
            v = self.infer(e.value)
            if e.op in ("<<=", ">>="):
                return self.conc("unit")
            self.unify(t, v, e)
            return self.conc("unit")
        self.fail(e, f"`{k}` is not supported")

    def slice_of(self, e):
        """(name, elem, mut) when e names a slice parameter."""
        while e.kind in ("paren", "ref") or (e.kind == "un" and e.op == "*"):
            e = e.e
        if e.kind == "path" and len(e.path) == 1:
            info = self.params.get(e.path[0])
            if info and not isinstance(info, str) and self.lookup(e.path[0]) is None or \
                    (info and not isinstance(info, str) and self.lookup(e.path[0]) == ("param", e.path[0])):
                return (e.path[0], info[1], info[2])
        return None

    def infer_method(self, e):
        m = e.name
        seq = self.slice_of(e.recv)
        if seq is not None:
            if m == "len" and not e.args:
                return self.conc("usize")
            if m == "is_empty" and not e.args:
                return self.conc("bool")
            self.fail(e, f"slice method `.{m}()` is not supported here (len, is_empty; iter, iter_mut, "
                         "enumerate and zip in `for` loops)")
        r = self.infer(e.recv)
        args = [self.infer(a) for a in e.args]
        if m in ("abs", "sqrt", "floor", "ceil", "trunc", "recip", "wrapping_neg") and not args:
            return r
        if m in ("is_nan", "is_finite", "is_infinite") and not args:
            self.unify(r, self.conc("f64"), e)
            return self.conc("bool")
        if m in ("wrapping_add", "wrapping_sub", "wrapping_mul", "min", "max", "rem_euclid") and len(args) == 1:
            return self.unify(r, args[0], e)
        if m == "pow" and len(args) == 1:
            return r
        self.fail(e, f"method `.{m}()` is not supported")

    def infer_for(self, e):
        self.infer_scopes.append({})
        it = e.iter
        kind, info = self.for_shape(e)
        if kind == "range":
            t = self.infer(info["range"])
            if info["step"] is not None:
                self.unify(self.infer(info["step"]), self.conc("usize"), e)
            self.bind_pat_infer(e.pat, [t], e)
        elif kind == "seq":
            self.bind_pat_infer(e.pat, [self.conc(info["seq"][1])], e)
        elif kind == "enum":
            self.bind_pat_infer(e.pat, [self.conc("usize"), self.conc(info["seq"][1])], e, tuple_=True)
        elif kind == "zip":
            self.bind_pat_infer(e.pat, [self.conc(info["a"][1]), self.conc(info["b"][1])], e, tuple_=True)
        elif kind == "mut":
            self.bind_pat_infer(e.pat, [self.conc(info["seq"][1])], e)
        _ = it
        self.infer_block(e.body)
        self.infer_scopes.pop()
        return self.conc("unit")

    def bind_pat_infer(self, pat, tvs, node, tuple_=False):
        if tuple_:
            if pat.kind != "ptuple" or len(pat.items) != len(tvs):
                self.fail(node, "expected a pair pattern `(a, b)`")
            pats = pat.items
        else:
            pats = [pat]
        for p, tv in zip(pats, tvs):
            while p.kind == "pref":
                p = p.inner
            if p.kind == "pident":
                self.infer_scopes[-1][p.name] = tv
            elif p.kind != "pwild":
                self.fail(node, "unsupported loop pattern")

    def for_shape(self, e):
        """How a `for` loop iterates: ("range", {range, rev, step}) / ("seq", {seq}) /
        ("enum", {seq}) / ("zip", {a, b}) / ("mut", {seq})."""
        it = e.iter
        while it.kind == "paren":
            it = it.e
        if it.kind == "range":
            return "range", {"range": it, "rev": False, "step": None}
        if it.kind == "mcall":
            base = it.recv
            while base.kind == "paren":
                base = base.e
            if it.name in ("rev", "step_by") and base.kind == "range":
                if it.name == "rev" and not it.args:
                    return "range", {"range": base, "rev": True, "step": None}
                if it.name == "step_by" and len(it.args) == 1:
                    return "range", {"range": base, "rev": False, "step": it.args[0]}
            if it.name in ("iter", "copied") and not it.args:
                inner = base
                if it.name == "copied" and inner.kind == "mcall" and inner.name == "iter" and not inner.args:
                    inner = inner.recv
                s = self.slice_of(inner)
                if s:
                    return "seq", {"seq": s}
            if it.name == "iter_mut" and not it.args:
                s = self.slice_of(base)
                if s and s[2]:
                    return "mut", {"seq": s}
            if it.name == "enumerate" and not it.args and base.kind == "mcall" and base.name == "iter" \
                    and not base.args:
                s = self.slice_of(base.recv)
                if s:
                    return "enum", {"seq": s}
            if it.name == "zip" and len(it.args) == 1 and base.kind == "mcall" and base.name == "iter" \
                    and not base.args:
                a = self.slice_of(base.recv)
                arg = it.args[0]
                if arg.kind == "mcall" and arg.name == "iter" and not arg.args:
                    arg = arg.recv
                b = self.slice_of(arg)
                if a and b:
                    return "zip", {"a": a, "b": b}
        s = self.slice_of(it)
        if s:
            if s[2] and (it.kind == "path" or (it.kind == "ref" and it.mut)):
                if it.kind == "ref" and not it.mut:
                    return "seq", {"seq": s}
                return "mut", {"seq": s}
            return "seq", {"seq": s}
        self.fail(e, "only `for` over ranges, slices, .iter(), .iter_mut(), .iter().enumerate() and "
                     ".iter().zip() is supported")

    def ty(self, node):
        tv = self.tv_of.get(id(node))
        if tv is None:
            self.fail(node, "internal: untyped expression")
        r = tv.find()
        if r.ty:
            return r.ty
        if r.lit == "int":
            r.ty = "i32"  # rustc's default for an unconstrained integer literal
            return "i32"
        if r.lit == "float":
            r.ty = "f64"
            return "f64"
        self.fail(node, "cannot infer a type here")

    # ------------------------------------------------------- translation
    def translate(self, params, ret):
        self.params = params
        self.ret = ret
        for n in params:
            if n in PY_RESERVED or n.startswith(("bfa", "_bfa", "t__", "K__")):
                raise Unsupported(f"parameter name `{n}` is reserved in the lowering")
            self.names.add(n)
            self.bind(n, ("param", n))
        self.infer_fn({n: (t if isinstance(t, str) else "unit") for n, t in params.items()}, ret)
        self.block_stmts(self.fn_body, 1, value="return" if ret != "unit" else None)

    def block_stmts(self, b, ind, value=None):
        """Translate a block's statements; `value`: what to do with its tail
        ("return", or the Python name to assign), or None for a unit block."""
        self.scopes.append({})
        start = len(self.out)
        for s in b.stmts:
            self.stmt(s, ind)
        if b.tail is not None:
            if value is None:
                if self.ty(b.tail) != "unit":
                    self.fail(b.tail, "a value where none is expected")
                self.stmt(N("expr", b.tail.line, e=b.tail, semi=True), ind)
            else:
                self.value_into(b.tail, ind, value)
        if len(self.out) == start:
            self.emit(ind, "pass", b.line)
        self.scopes.pop()

    def value_into(self, e, ind, value):
        """`return e` or `name = e`, with if-expressions as statements."""
        while e.kind == "paren":
            e = e.e
        if e.kind == "if" and e.els is not None:
            self.if_stmt(e, ind, value)
            return
        if e.kind == "block":
            self.block_stmts(e, ind, value)
            return
        if e.kind in ("return", "break", "continue", "loop", "while", "for"):
            self.stmt(N("expr", e.line, e=e, semi=True), ind)
            return
        pre = []
        code = self.expr(e, Ctx(pre))
        for p in pre:
            self.emit(ind, p, e.line)
        if value == "return":
            if self.ty(e) == "unit":
                self.emit(ind, "return", e.line)
            else:
                self.emit(ind, f"return {code}", e.line)
        else:
            self.emit(ind, f"{value} = {code}", e.line)

    def stmt(self, s, ind):
        if s.kind == "let":
            name = s.pat.name
            ty = self.tv_of[id(s)].find()
            t = self.ty(s.init) if s.init is not None else (ty.ty or "i32")
            if t == "unit" or not isinstance(t, str):
                self.fail(s, "locals must be numbers or bools")
            py = self.fresh(name)
            if s.init is not None:
                self.value_into(s.init, ind, py)
            self.bind(name, ("local", py))
            return
        e = s.e
        k = e.kind
        if k == "assign":
            self.assign(e, ind)
        elif k == "if":
            self.if_stmt(e, ind, None)
        elif k == "while":
            pre = []
            cond = self.cond(e.cond, Ctx(pre))
            if pre:
                self.emit(ind, "while True:", e.line)
                for p in pre:
                    self.emit(ind + 1, p, e.line)
                self.emit(ind + 1, f"if not ({cond}):", e.line)
                self.emit(ind + 2, "break", e.line)
            else:
                self.emit(ind, f"while {cond}:", e.line)
            self.block_stmts(e.body, ind + 1)
        elif k == "loop":
            self.emit(ind, "while True:", e.line)
            self.block_stmts(e.body, ind + 1)
        elif k == "for":
            self.for_stmt(e, ind)
        elif k == "return":
            if e.e is None:
                self.emit(ind, "return", e.line)
            else:
                self.value_into(e.e, ind, "return")
        elif k in ("break", "continue"):
            self.emit(ind, k, e.line)
        elif k == "block":
            self.block_stmts(e, ind)
        elif k == "paren":
            self.stmt(N("expr", s.line, e=e.e, semi=True), ind)
        else:
            self.fail(e, "an expression statement without an effect (or a call) is not supported")

    def if_stmt(self, e, ind, value, kw="if"):
        pre = []
        cond = self.cond(e.cond, Ctx(pre))
        if pre and kw == "elif":
            self.emit(ind, "else:", e.line)
            self.if_stmt(e, ind + 1, value)
            return
        for p in pre:
            self.emit(ind, p, e.line)
        self.emit(ind, f"{kw} {cond}:", e.line)
        self.block_stmts(e.then, ind + 1, value)
        if e.els is not None:
            if e.els.kind == "if":
                self.if_stmt(e.els, ind, value, kw="elif")
            else:
                self.emit(ind, "else:", e.els.line)
                self.block_stmts(e.els, ind + 1, value)
        elif value is not None:
            self.fail(e, "an `if` without `else` used as a value")

    def assign(self, e, ind):
        tgt = e.target
        while tgt.kind == "paren":
            tgt = tgt.e
        pre = []
        ctx = Ctx(pre)
        if e.op == "=":
            value = self.expr(e.value, ctx)
        else:
            op = e.op[:-1]
            value = self.binop(op, tgt, e.value, e, ctx, left_ty=self.ty(e.target))
        target = self.lvalue(tgt, ctx, e)
        for p in pre:
            self.emit(ind, p, e.line)
        self.emit(ind, f"{target} = {value}", e.line)

    def lvalue(self, tgt, ctx, node):
        if tgt.kind == "path" and len(tgt.path) == 1:
            info = self.lookup(tgt.path[0])
            if info is None:
                self.fail(node, f"cannot assign to `{tgt.path[0]}`")
            if info[0] == "param" and not isinstance(self.params[info[1]], str):
                self.fail(node, f"rebinding the slice parameter `{info[1]}`")
            if info[0] == "alias":
                self.fail(node, "assigning to the iteration variable itself")
            return info[1]
        if tgt.kind == "index":
            s = self.slice_of(tgt.e)
            if not s or not s[2]:
                self.fail(node, "only elements of `&mut [T]` parameters can be assigned")
            self.mutated.add(s[0])
            return f"{s[0]}[{self.index(tgt.idx, ctx)}]"
        if tgt.kind == "un" and tgt.op == "*":
            inner = tgt.e
            while inner.kind == "paren":
                inner = inner.e
            if inner.kind == "path" and len(inner.path) == 1:
                info = self.lookup(inner.path[0])
                if info and info[0] == "alias":
                    self.mutated.add(info[1])
                    return f"{info[1]}[{info[2]}]"
        self.fail(node, "unsupported assignment target")

    def for_stmt(self, e, ind):
        kind, info = self.for_shape(e)
        pre = []
        ctx = Ctx(pre)
        self.scopes.append({})
        before = []   # statements at the top of the body
        if kind == "range":
            r = info["range"]
            lo = self.expr(r.lo, ctx)
            hi = self.expr(r.hi, ctx)
            if r.incl:
                hi = f"({hi}) + 1"
            pat = e.pat
            while pat.kind == "pref":
                pat = pat.inner
            var = self.fresh(pat.name if pat.kind == "pident" else "k")
            if pat.kind == "pident":
                self.bind(pat.name, ("local", var))
            if info["rev"]:
                header = f"for {var} in range(({hi}) - 1, ({lo}) - 1, -1):"
            elif info["step"] is not None:
                step = self.expr(info["step"], ctx)
                header = f"for {var} in range({lo}, {hi}, {step}):"
            else:
                header = f"for {var} in range({lo}, {hi}):"
        elif kind == "seq":
            pat = e.pat
            while pat.kind == "pref":
                pat = pat.inner
            var = self.fresh(pat.name if pat.kind == "pident" else "x")
            if pat.kind == "pident":
                self.bind(pat.name, ("local", var))
            header = f"for {var} in {info['seq'][0]}:"
        elif kind == "enum":
            pi, px = e.pat.items
            while px.kind == "pref":
                px = px.inner
            k = self.fresh(pi.name if pi.kind == "pident" else "i")
            if pi.kind == "pident":
                self.bind(pi.name, ("local", k))
            header = f"for {k} in range(0, len({info['seq'][0]})):"
            if px.kind == "pident":
                x = self.fresh(px.name)
                self.bind(px.name, ("local", x))
                before.append(f"{x} = {info['seq'][0]}[{k}]")
        elif kind == "zip":
            k = self.fresh("k")
            a, b = info["a"][0], info["b"][0]
            header = f"for {k} in range(0, min(len({a}), len({b}))):"
            for p, s in zip(e.pat.items, (a, b)):
                while p.kind == "pref":
                    p = p.inner
                if p.kind == "pident":
                    x = self.fresh(p.name)
                    self.bind(p.name, ("local", x))
                    before.append(f"{x} = {s}[{k}]")
        else:  # iter_mut
            pat = e.pat
            if pat.kind != "pident":
                self.fail(e, "`for x in xs.iter_mut()` needs a plain name")
            k = self.fresh("k")
            header = f"for {k} in range(0, len({info['seq'][0]})):"
            self.bind(pat.name, ("alias", info["seq"][0], k))
        for p in pre:
            self.emit(ind, p, e.line)
        self.emit(ind, header, e.line)
        for b in before:
            self.emit(ind + 1, b, e.line)
        self.block_stmts(e.body, ind + 1)
        self.scopes.pop()

    # ------------------------------------------------------ expressions
    def cond(self, e, ctx):
        return self.expr(e, ctx)

    def checked(self, py, ty, ctx, lo=None, hi=None):
        """`py` (an int expression) falling back unless it fits `ty`."""
        rlo, rhi = INTS[ty]
        lo = rlo if lo is None else lo
        hi = rhi if hi is None else hi
        if ty == "i64" and lo == rlo and hi == rhi:
            return py
        test = (lambda x: f"{x} >= {lo}") if hi == (1 << 63) - 1 else (lambda x: f"{py_int(lo)} <= {x} <= {hi}")
        if ctx.pre is not None:
            t = self.temp()
            ctx.pre.append(f"{t} = {py}")
            ctx.pre.append(f"assert {test(t)}")
            return t
        return f"({py} if {test(py)} else (0 // 0))"

    def int_lit_value(self, e):
        while e.kind == "paren":
            e = e.e
        if e.kind == "lit" and e.lk == "int":
            return parse_int(e.text)[0]
        if e.kind == "un" and e.op == "-":
            v = self.int_lit_value(e.e)
            return None if v is None else -v
        if e.kind == "path" and len(e.path) == 1 and self.lookup(e.path[0]) is None and e.path[0] in self.consts:
            self.used_consts[e.path[0]] = self.consts[e.path[0]]  # compiled in: the port re-checks it
            v = self.consts[e.path[0]][1]
            return v if isinstance(v, int) and not isinstance(v, bool) else None
        return None

    def index(self, idx, ctx):
        while idx.kind == "paren":
            idx = idx.e
        if idx.kind == "path" and len(idx.path) == 1:
            info = self.lookup(idx.path[0])
            if info and info[0] == "local":
                return info[1]  # usize: never negative, so Python's xs[i] is Rust's
        return f"_bfa_ix({self.expr(idx, ctx, raw_usize=True)})"

    def expr(self, e, ctx, raw_usize=False):
        k = e.kind
        t = self.ty(e) if k not in ("range",) else None
        if k == "lit":
            if e.lk == "int":
                v, _ = parse_int(e.text)
                if t == "f64":
                    self.fail(e, "internal: int literal typed f64")
                lo, hi = INTS[t]
                if not lo <= v <= hi:
                    self.fail(e, "literal out of range")
                return py_int(v)
            v, _ = parse_float(e.text)
            return py_float(v)
        if k == "bool":
            return "True" if e.value else "False"
        if k == "paren":
            return f"({self.expr(e.e, ctx, raw_usize)})"
        if k == "path":
            if len(e.path) == 1:
                name = e.path[0]
                info = self.lookup(name)
                if info is None:
                    if name in self.consts:
                        cty, v = self.consts[name]
                        self.used_consts[name] = (cty, v)
                        return f"K__{name}"
                    self.fail(e, f"unknown name `{name}`")
                if info[0] == "alias":
                    return f"{info[1]}[{info[2]}]"
                if info[0] == "param" and not isinstance(self.params[name], str):
                    self.fail(e, f"slice `{name}` used as a value")
                return info[1]
            c = assoc_const(e.path)
            return py_float(c[1]) if c[0] == "f64" else py_int(c[1])
        if k == "ref":
            return self.expr(e.e, ctx, raw_usize)
        if k == "un":
            if e.op == "*":
                return self.expr(e.e, ctx, raw_usize)
            inner = self.expr(e.e, ctx)
            if e.op == "!":
                if t == "bool":
                    return f"(not {inner})"
                if t in ("i64", "i32"):
                    return f"(~{inner})"
                if t == "u8":
                    return f"((~{inner}) & 255)"
                self.fail(e, f"`!` on {t}")
            # `-`
            if t == "f64":
                return f"(-{inner})"
            if t in ("usize", "u8"):
                self.fail(e, f"negating a {t}")
            v = self.int_lit_value(e)
            if v is not None:
                return py_int(v)
            return self.checked(f"(-{inner})", t, ctx)
        if k == "bin":
            return self.binop(e.op, e.l, e.r, e, ctx)
        if k == "cast":
            return self.cast(e, ctx)
        if k == "index":
            s = self.slice_of(e.e)
            return f"{s[0]}[{self.index(e.idx, ctx)}]"
        if k == "mcall":
            return self.method(e, ctx)
        if k == "if":
            if e.els is None or e.then.stmts or e.then.tail is None or (e.els.kind == "block" and (
                    e.els.stmts or e.els.tail is None)):
                self.fail(e, "an `if` expression with statements inside a larger expression")
            c = self.expr(e.cond, ctx)
            a = self.expr(e.then.tail, ctx.inline())
            b = self.expr(e.els if e.els.kind == "if" else e.els.tail, ctx.inline())
            return f"({a} if {c} else {b})"
        if k == "block":
            if e.stmts or e.tail is None:
                self.fail(e, "a block with statements as a value")
            return self.expr(e.tail, ctx)
        self.fail(e, f"`{k}` is not supported here")

    def binop(self, op, l, r, node, ctx, left_ty=None):
        t = left_ty or self.ty(l)
        if op in ("&&", "||"):
            a = self.expr(l, ctx)
            b = self.expr(r, ctx.inline())
            return f"({a} {'and' if op == '&&' else 'or'} {b})"
        a = self.expr(l, ctx)
        if op in ("<<", ">>"):
            kk = self.int_lit_value(r)
            bits = {"i64": 64, "i32": 32, "usize": 64, "u8": 8}.get(t)
            if kk is None or bits is None or not 0 <= kk < bits:
                self.fail(node, "shifts by a constant in range only")
            if op == ">>":
                return f"({a} >> {kk})"
            if t == "i64":
                return f"_bfa_wrap64({a} << {kk})"
            if t == "i32":
                return f"_bfa_wrap32({a} << {kk})"
            if t == "u8":
                return f"(({a} << {kk}) & 255)"
            return f"({a} << {kk})"  # usize: a result past int64 falls back
        b = self.expr(r, ctx if op not in ("%",) else ctx)
        if op in ("==", "!=", "<", ">", "<=", ">="):
            return f"({a} {op} {b})"
        if t == "bool":
            if op in ("&", "|", "^"):
                return f"({a} {op} {b})"
            self.fail(node, f"`{op}` on bool")
        if t == "f64":
            if op in ("+", "-", "*"):
                return f"({a} {op} {b})"
            if op == "/":
                return f"_bfa_fdiv({a}, {b})"
            if op == "%":
                return f"_bfa_cfmod({a}, {b})"
            self.fail(node, f"`{op}` on f64")
        # integers
        if op in ("&", "|", "^"):
            return f"({a} {op} {b})"
        if op in ("+", "*"):
            if t == "usize":
                return f"({a} {op} {b})"  # both >= 0: only int64 overflow, which falls back anyway
            return self.checked(f"({a} {op} {b})", t, ctx)
        if op == "-":
            return self.checked(f"({a} - {b})", t, ctx)
        if op == "/":
            if t in ("usize", "u8"):
                return f"({a} // {b})"
            return self.checked(f"_bfa_tdiv({a}, {b})", t, ctx)
        if op == "%":
            if t in ("usize", "u8"):
                return f"({a} % {b})"
            c = self.int_lit_value(r)
            if c is not None and c != -1:
                return f"_bfa_tmod({a}, {b})"
            lo = INTS[t][0]
            test = (lambda x, y: f"(({y}) != -1 or ({x}) != {py_int(lo)})")
            if ctx.pre is not None:
                ta, tb = self.temp(), self.temp()
                ctx.pre += [f"{ta} = {a}", f"{tb} = {b}", f"assert {test(ta, tb)}"]
                return f"_bfa_tmod({ta}, {tb})"
            return f"(_bfa_tmod({a}, {b}) if {test(a, b)} else (0 // 0))"
        self.fail(node, f"operator `{op}` is not supported")

    def cast(self, e, ctx):
        src = self.ty(e.e)
        dst = self.ty(e)
        v = self.expr(e.e, ctx)
        if src == dst:
            return v
        if dst == "f64":
            if src == "bool":
                self.fail(e, "bool as f64")
            return f"float({v})"
        if src == "f64":
            tr = f"_bfa_trunc({v})"
            if dst == "i64":
                return tr
            if dst == "bool":
                self.fail(e, "f64 as bool")
            return self.checked(tr, dst, ctx)
        if src == "bool":
            return f"int({v})"
        if dst == "bool":
            self.fail(e, "casts to bool do not compile")
        # integer to integer
        if dst == "i64":
            return v
        if dst == "i32":
            return v if src == "u8" else f"_bfa_wrap32({v})"
        if dst == "u8":
            return f"({v} & 255)"
        if dst == "usize":
            if src == "u8":
                return v
            return self.checked(v, "usize", ctx)
        self.fail(e, f"cast from {src} to {dst}")

    def method(self, e, ctx):
        m = e.name
        s = self.slice_of(e.recv)
        if s is not None:
            if m == "len":
                return f"len({s[0]})"
            if m == "is_empty":
                return f"(len({s[0]}) == 0)"
        t = self.ty(e.recv)
        r = self.expr(e.recv, ctx)
        args = e.args
        if t == "f64":
            simple = {"abs": f"abs({r})", "sqrt": f"math.sqrt({r})", "floor": f"_bfa_ffloor({r})",
                      "ceil": f"_bfa_fceil({r})", "trunc": f"_bfa_ftrunc({r})", "recip": f"_bfa_fdiv(1.0, {r})",
                      "is_nan": f"math.isnan({r})", "is_finite": f"math.isfinite({r})",
                      "is_infinite": f"math.isinf({r})"}
            if m in simple and not args:
                return simple[m]
            if m in ("min", "max"):
                self.fail(e, f"f64::{m} (NaN and signed-zero rules differ from a comparison)")
            self.fail(e, f"f64::{m} is not supported")
        if t in ("i64", "i32", "usize", "u8"):
            if m == "abs" and not args and t in ("i64", "i32"):
                return self.checked(f"abs({r})", t, ctx)
            if m in ("min", "max") and len(args) == 1:
                return f"{m}({r}, {self.expr(args[0], ctx)})"
            if m in ("wrapping_add", "wrapping_sub", "wrapping_mul", "wrapping_neg"):
                if t not in ("i64", "i32"):
                    self.fail(e, f"{t}::{m}")
                wrap = "_bfa_wrap64" if t == "i64" else "_bfa_wrap32"
                if m == "wrapping_neg":
                    return f"{wrap}(-{r})"
                op = {"wrapping_add": "+", "wrapping_sub": "-", "wrapping_mul": "*"}[m]
                return f"{wrap}({r} {op} {self.expr(args[0], ctx)})"
            if m == "pow" and len(args) == 1:
                kk = self.int_lit_value(args[0])
                if kk is None or not 0 <= kk <= 64:
                    self.fail(e, "`.pow()` with a constant exponent in 0..=64 only")
                return self.checked(f"({r} ** {kk})", t, ctx)
            if m == "rem_euclid" and len(args) == 1:
                kk = self.int_lit_value(args[0])
                if kk is None or kk <= 0:
                    self.fail(e, "`.rem_euclid()` by a positive constant only")
                return f"({r} % {kk})"
            self.fail(e, f"{t}::{m} is not supported")
        self.fail(e, f"method `.{m}()` on {t} is not supported")


def show(t):
    return t if isinstance(t, str) else f"&{'mut ' if t[2] else ''}[{t[1]}]"


# ================================================================ entry
def signature(toks, fn):
    """([(name, bfa type, mutable binding)], return type) of a fn item."""
    a, b = fn["params"]
    p = Parser(toks, a, b)
    params = []
    while p.i < b:
        if p.at("self") or p.at("&") and p.peek(1).text in ("self", "mut") and p.peek(2).text == "self" or \
                p.at("&") and p.peek(1).text == "self":
            raise Unsupported(f"line {fn['line']}: methods (`self`) are not supported; use a free function")
        pat = p.pattern()
        if pat.kind != "pident":
            raise Unsupported(f"line {pat.line}: parameter patterns must be plain names")
        p.expect(":")
        t = type_of_rust(p.type_(), pat.line, f"parameter `{pat.name}`")
        if t == "unit":
            raise Unsupported(f"line {pat.line}: a `()` parameter")
        if isinstance(t, str) and t in ("usize", "u8"):
            raise Unsupported(f"line {pat.line}: parameter `{pat.name}`: {t} parameters are not supported "
                              "(f64, i64, i32, bool and slices)")
        params.append((pat.name, t, pat.mut))
        if p.at(","):
            p.next()
        elif p.i < b:
            raise Unsupported(f"line {pat.line}: cannot read the parameters")
    ret = "unit"
    if fn["ret"]:
        p = Parser(toks, *fn["ret"])
        ret = type_of_rust(p.type_(), fn["line"], "the return type")
        if not isinstance(ret, str):
            raise Unsupported(f"line {fn['line']}: returning a slice")
        if ret == "u8":
            raise Unsupported(f"line {fn['line']}: u8 results are not supported")
    return params, ret


CONTRACT_TYPE = {"f64": "f64", "i64": "i64", "i32": "i32", "usize": "i64", "bool": "bool", "unit": "void"}


def contract_type(t):
    if isinstance(t, str):
        return CONTRACT_TYPE[t]
    return ("mut_slice" if t[2] else "slice") + f"<{t[1]}>"


def translate(toks, fn, consts, src_lines):
    """(python source, params [{name, type}], returns, used consts, line_map, info)."""
    if fn["generics"]:
        raise Unsupported(f"line {fn['line']}: generic functions are not supported")
    if fn["quals"]:
        raise Unsupported(f"line {fn['line']}: `{' '.join(fn['quals'])} fn` is not supported")
    if fn["body"] is None:
        raise Unsupported(f"line {fn['line']}: no body")
    for a in fn["attrs"]:
        if a.startswith(("cfg", "target_feature", "naked", "track_caller", "no_mangle", "export_name")):
            raise Unsupported(f"line {fn['line']}: #[{a.split('(')[0]}] functions are not supported")
    params, ret = signature(toks, fn)
    body_open, body_close = fn["body"]
    p = Parser(toks, body_open, body_close + 1)
    body = p.block()
    tr = Translator(fn, toks, consts, src_lines)
    tr.fn_body = body
    pmap = {n: t for n, t, _ in params}
    try:
        tr.translate(pmap, ret)
    except (KeyError, TypeError, IndexError, AttributeError, ValueError, RecursionError) as e:
        raise Unsupported(f"line {fn['line']}: this function uses Rust the translator does not follow "
                          f"({type(e).__name__})")
    for n, t, mut in params:
        if not isinstance(t, str) and t[2] is False and n in tr.mutated:
            raise Unsupported(f"line {fn['line']}: `{n}` is read-only")
    lines = [f"def {fn['name'].replace('r#', '')}({', '.join(n for n, _, _ in params)}):"]
    line_map = {1: fn["line"]}
    for ind, text, ln in tr.out:
        lines.append("    " * ind + text)
        if ln:
            line_map[len(lines)] = ln
    py = "\n".join(lines) + "\n"
    cparams = []
    for n, t, _ in params:
        ct = contract_type(t)
        if not isinstance(t, str) and t[2] and n not in tr.mutated:
            ct = ct  # a `&mut` slice the function only reads is still copied back (unchanged)
        cparams.append({"name": n, "type": ct})
    consts_json = {}
    for name, (cty, v) in tr.used_consts.items():
        consts_json[f"K__{name}"] = {"float": float(v).hex()} if cty == "f64" else (bool(v) if cty == "bool" else v)
    info = {"rust_params": [[n, t if isinstance(t, str) else list(t)] for n, t, _ in params], "rust_ret": ret,
            "const_types": {n: [cty, v if cty != "f64" else float(v).hex()] for n, (cty, v) in
                            sorted(tr.used_consts.items())}}
    return py, cparams, CONTRACT_TYPE[ret], consts_json, line_map, info
