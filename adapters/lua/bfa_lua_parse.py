"""A lexer and parser for the whole Lua 5.4 language, and a name resolver.

Lua gives programs no syntax tree, so BFA's Lua front-end parses source
itself. The parser accepts the complete grammar of the Lua 5.4 manual (the
front-end translates only a subset of it, and declines the rest with a
reason); a file it cannot parse is reported as such, never guessed at.

Nodes are `Node` objects: `k` is the kind, `line` the line of the first
token, other fields per kind:

    statements  Local(names, attribs, exprs)  LocalFunction(name, func)
                FunctionStat(path, method, func)  Assign(targets, exprs)
                CallStat(call)  Do(body)  While(cond, body)  Repeat(body, cond)
                If(conds, bodies, orelse)  NumFor(var, start, stop, step, body)
                GenFor(names, exprs, body)  Return(exprs)  Break  Goto(name)
                Label(name)
    expressions Nil True False Number(value) String(value: bytes) Vararg
                Function(params, vararg, body, end_line)  Table(items)
                Name(name)  Index(obj, key)  Call(func, args)
                Method(obj, name, args)  BinOp(op, left, right)
                UnOp(op, operand)  Paren(expr)

Every statement also has `pos` and `end` (character offsets of its text).
`resolve(chunk)` then binds every Name to its declaration (`node.var`, None
for a global) and records which locals are ever assigned.
"""

import re

KEYWORDS = {"and", "break", "do", "else", "elseif", "end", "false", "for", "function", "goto", "if", "in",
            "local", "nil", "not", "or", "repeat", "return", "then", "true", "until", "while"}
OPS = ["...", "..", "==", "~=", "<=", ">=", "<<", ">>", "//", "::",
       "+", "-", "*", "/", "%", "^", "#", "&", "~", "|", "<", ">", "=", "(", ")", "{", "}", "[", "]", ";",
       ":", ",", "."]
# Lua's own operator priorities (lparser.c): (left, right)
BINARY = {"+": (10, 10), "-": (10, 10), "*": (11, 11), "%": (11, 11), "^": (14, 13), "/": (11, 11),
          "//": (11, 11), "&": (6, 6), "|": (4, 4), "~": (5, 5), "<<": (7, 7), ">>": (7, 7), "..": (9, 8),
          "==": (3, 3), "<": (3, 3), "<=": (3, 3), "~=": (3, 3), ">": (3, 3), ">=": (3, 3),
          "and": (2, 2), "or": (1, 1)}
UNARY_PRIORITY = 12
INT64 = 1 << 64


class LuaSyntaxError(Exception):
    pass


class Tok:
    __slots__ = ("k", "v", "line", "pos", "end")

    def __init__(self, k, v, line, pos, end):
        self.k, self.v, self.line, self.pos, self.end = k, v, line, pos, end

    def __repr__(self):
        return f"{self.k}:{self.v!r}@{self.line}"


class Node:
    def __init__(self, k, line, **kw):
        self.k = k
        self.line = line
        self.__dict__.update(kw)

    def __repr__(self):
        fields = ", ".join(f"{a}={b!r}" for a, b in self.__dict__.items() if a not in ("k", "line"))
        return f"{self.k}({fields})"


# ------------------------------------------------------------------ lexer
def _long_bracket(src, i):
    """At `[`: the level of a long bracket `[==[` starting here, else None."""
    j = i + 1
    while j < len(src) and src[j] == "=":
        j += 1
    if j < len(src) and src[j] == "[":
        return j - i - 1
    return None


def _read_long(src, i, level, line):
    """Text of the long string/comment whose opening bracket starts at i."""
    start = i + level + 2
    close = "]" + "=" * level + "]"
    j = src.find(close, start)
    if j < 0:
        raise LuaSyntaxError(f"line {line}: unfinished long string or comment")
    body = src[start:j]
    if body.startswith("\r\n") or body.startswith("\n\r"):
        body = body[2:]
    elif body.startswith("\n") or body.startswith("\r"):
        body = body[1:]
    return body, j + len(close)


def to_int64(v):
    v %= INT64
    return v - INT64 if v >= 1 << 63 else v


def number_value(text, line):
    """A Lua numeral: int (fitting int64, or any hexadecimal: it wraps) or float."""
    t = text.lower()
    try:
        if t.startswith("0x"):
            if "." in t or "p" in t:
                body = t if "p" in t else t + "p0"
                return float.fromhex(body)
            return to_int64(int(t[2:], 16))
        if "." in t or "e" in t or t in ("inf", "nan"):
            return float(t)
        v = int(t, 10)
        return v if -(1 << 63) <= v < (1 << 63) else float(t)
    except (ValueError, OverflowError):
        raise LuaSyntaxError(f"line {line}: malformed number near '{text}'")


def _escape(src, i, line, out):
    """Decode the escape sequence after the backslash at src[i-1]; returns the new index."""
    c = src[i] if i < len(src) else ""
    simple = {"a": 7, "b": 8, "f": 12, "n": 10, "r": 13, "t": 9, "v": 11, "\\": 92, '"': 34, "'": 39}
    if c in simple:
        out.append(simple[c])
        return i + 1
    if c == "\n" or c == "\r":
        out.append(10)
        j = i + 1
        if j < len(src) and src[j] in "\r\n" and src[j] != c:
            j += 1
        return j
    if c == "x":
        h = src[i + 1:i + 3]
        if not re.fullmatch(r"[0-9a-fA-F]{2}", h):
            raise LuaSyntaxError(f"line {line}: hexadecimal digit expected")
        out.append(int(h, 16))
        return i + 3
    if c == "z":
        j = i + 1
        while j < len(src) and src[j] in " \t\r\n\f\v":
            j += 1
        return j
    if c.isdigit():
        m = re.match(r"\d{1,3}", src[i:])
        v = int(m.group(0))
        if v > 255:
            raise LuaSyntaxError(f"line {line}: decimal escape too large")
        out.append(v)
        return i + len(m.group(0))
    if c == "u":
        m = re.match(r"u\{([0-9a-fA-F]+)\}", src[i:])
        if not m:
            raise LuaSyntaxError(f"line {line}: malformed \\u escape")
        cp = int(m.group(1), 16)
        if cp >= 1 << 31:
            raise LuaSyntaxError(f"line {line}: UTF-8 value too large")
        out.extend(_utf8(cp))
        return i + len(m.group(0))
    raise LuaSyntaxError(f"line {line}: invalid escape sequence '\\{c}'")


def _utf8(cp):
    """Lua's luaO_utf8esc: up to 6 bytes (values up to 2^31)."""
    if cp < 0x80:
        return [cp]
    buf = []
    mfb = 0x3F
    while True:
        buf.insert(0, 0x80 | (cp & 0x3F))
        cp >>= 6
        mfb >>= 1
        if cp <= mfb:
            break
    buf.insert(0, ((~mfb << 1) & 0xFF) | cp)
    return buf


def lex(src):
    toks = []
    i, n, line = 0, len(src), 1
    if src.startswith("#"):  # a first line starting with '#' is skipped (shebang)
        j = src.find("\n")
        i = n if j < 0 else j
    while True:
        while i < n:
            c = src[i]
            if c == "\n":
                line += 1
                i += 1
            elif c in " \t\r\f\v":
                i += 1
            elif src.startswith("--", i):
                if i + 2 < n and src[i + 2] == "[" and _long_bracket(src, i + 2) is not None:
                    body, j = _read_long(src, i + 2, _long_bracket(src, i + 2), line)
                    line += src[i:j].count("\n")
                    i = j
                else:
                    j = src.find("\n", i)
                    i = n if j < 0 else j
            else:
                break
        if i >= n:
            toks.append(Tok("eof", None, line, n, n))
            return toks
        c = src[i]
        start = i
        if c == "_" or c.isascii() and c.isalpha():
            m = re.match(r"[A-Za-z_][A-Za-z0-9_]*", src[i:])
            w = m.group(0)
            i += len(w)
            toks.append(Tok("kw" if w in KEYWORDS else "name", w, line, start, i))
        elif c in "0123456789" or (c == "." and i + 1 < n and src[i + 1] in "0123456789"):
            if src.startswith(("0x", "0X"), i):
                m = re.match(r"0[xX](?:[0-9a-fA-F]*\.?[0-9a-fA-F]*)(?:[pP][+-]?[0-9]+)?", src[i:])
            else:
                m = re.match(r"(?:[0-9]*\.?[0-9]*)(?:[eE][+-]?[0-9]+)?", src[i:])
            text = m.group(0)
            j = i + len(text)
            if j < n and (src[j].isalnum() or src[j] == "_" or src[j] == "."):
                raise LuaSyntaxError(f"line {line}: malformed number near '{src[i:j + 1]}'")
            toks.append(Tok("num", number_value(text, line), line, start, j))
            i = j
        elif c in "\"'":
            out = bytearray()
            j = i + 1
            while True:
                if j >= n or src[j] in "\r\n":
                    raise LuaSyntaxError(f"line {line}: unfinished string")
                ch = src[j]
                if ch == c:
                    j += 1
                    break
                if ch == "\\":
                    k = _escape(src, j + 1, line, out)
                    line += src[j:k].count("\n")
                    j = k
                    continue
                out.extend(ch.encode("utf-8"))
                j += 1
            toks.append(Tok("str", bytes(out), line, start, j))
            i = j
        elif c == "[" and _long_bracket(src, i) is not None:
            body, j = _read_long(src, i, _long_bracket(src, i), line)
            toks.append(Tok("str", body.encode("utf-8"), line, start, j))
            line += src[i:j].count("\n")
            i = j
        else:
            op = next((o for o in OPS if src.startswith(o, i)), None)
            if op is None:
                raise LuaSyntaxError(f"line {line}: unexpected symbol near '{c}'")
            i += len(op)
            toks.append(Tok("op", op, line, start, i))


# ------------------------------------------------------------------ parser
class Parser:
    def __init__(self, src):
        self.src = src
        self.toks = lex(src)
        self.i = 0

    @property
    def t(self):
        return self.toks[self.i]

    def peek(self, k=1):
        return self.toks[min(self.i + k, len(self.toks) - 1)]

    def next(self):
        t = self.toks[self.i]
        if self.i < len(self.toks) - 1:
            self.i += 1
        return t

    def check(self, v):
        t = self.t
        return t.k in ("op", "kw") and t.v == v

    def accept(self, v):
        if self.check(v):
            return self.next()
        return None

    def expect(self, v, opener=None):
        if self.check(v):
            return self.next()
        what = "<eof>" if self.t.k == "eof" else repr(self.t.v if not isinstance(self.t.v, bytes) else "string")
        extra = f" (to close '{opener[0]}' at line {opener[1]})" if opener and opener[1] != self.t.line else ""
        raise LuaSyntaxError(f"line {self.t.line}: '{v}' expected{extra} near {what}")

    def name(self):
        if self.t.k != "name":
            raise LuaSyntaxError(f"line {self.t.line}: <name> expected near {self.t.v!r}")
        return self.next().v

    # -- blocks
    def chunk(self):
        body = self.block()
        if self.t.k != "eof":
            raise LuaSyntaxError(f"line {self.t.line}: '<eof>' expected near {self.t.v!r}")
        return Node("Chunk", 1, body=body)

    def block_follow(self, with_until=True):
        t = self.t
        if t.k == "eof":
            return True
        return t.k == "kw" and t.v in (("else", "elseif", "end", "until") if with_until else ("else", "elseif", "end"))

    def block(self):
        stats = []
        while not self.block_follow():
            if self.check("return"):
                stats.append(self.retstat())
                break
            s = self.statement()
            if s is not None:
                stats.append(s)
        return stats

    def retstat(self):
        t = self.next()
        exprs = []
        if not self.block_follow() and not self.check(";"):
            exprs = self.exprlist()
        self.accept(";")
        return self._stat(Node("Return", t.line, exprs=exprs), t)

    def _stat(self, node, first):
        node.pos = first.pos
        node.end = self.toks[self.i - 1].end
        return node

    def statement(self):
        t = self.t
        if self.accept(";"):
            return None
        if t.k == "kw":
            v = t.v
            if v == "if":
                return self._stat(self.ifstat(), t)
            if v == "while":
                self.next()
                cond = self.expr()
                self.expect("do")
                body = self.block()
                self.expect("end", ("while", t.line))
                return self._stat(Node("While", t.line, cond=cond, body=body), t)
            if v == "do":
                self.next()
                body = self.block()
                self.expect("end", ("do", t.line))
                return self._stat(Node("Do", t.line, body=body), t)
            if v == "for":
                return self._stat(self.forstat(), t)
            if v == "repeat":
                self.next()
                body = self.block()
                self.expect("until", ("repeat", t.line))
                cond = self.expr()
                return self._stat(Node("Repeat", t.line, body=body, cond=cond), t)
            if v == "function":
                self.next()
                path = [self.name()]
                method = None
                while self.accept("."):
                    path.append(self.name())
                if self.accept(":"):
                    method = self.name()
                func = self.body(t.line, method is not None)
                return self._stat(Node("FunctionStat", t.line, path=path, method=method, func=func), t)
            if v == "local":
                self.next()
                if self.accept("function"):
                    name = self.name()
                    func = self.body(t.line, False)
                    return self._stat(Node("LocalFunction", t.line, name=name, func=func), t)
                names, attribs = [], []
                while True:
                    names.append(self.name())
                    if self.accept("<"):
                        a = self.name()
                        if a not in ("const", "close"):
                            raise LuaSyntaxError(f"line {t.line}: unknown attribute '{a}'")
                        attribs.append(a)
                        self.expect(">")
                    else:
                        attribs.append(None)
                    if not self.accept(","):
                        break
                exprs = self.exprlist() if self.accept("=") else []
                return self._stat(Node("Local", t.line, names=names, attribs=attribs, exprs=exprs), t)
            if v == "return":
                raise LuaSyntaxError(f"line {t.line}: 'return' must be the last statement of a block")
            if v == "break":
                self.next()
                return self._stat(Node("Break", t.line), t)
            if v == "goto":
                self.next()
                return self._stat(Node("Goto", t.line, name=self.name()), t)
        if self.accept("::"):
            name = self.name()
            self.expect("::")
            return self._stat(Node("Label", t.line, name=name), t)
        e = self.suffixedexp()
        if self.check("=") or self.check(","):
            targets = [e]
            while self.accept(","):
                targets.append(self.suffixedexp())
            self.expect("=")
            exprs = self.exprlist()
            for x in targets:
                if x.k not in ("Name", "Index"):
                    raise LuaSyntaxError(f"line {x.line}: syntax error near '='")
            return self._stat(Node("Assign", t.line, targets=targets, exprs=exprs), t)
        if e.k not in ("Call", "Method"):
            raise LuaSyntaxError(f"line {t.line}: syntax error (an expression is not a statement)")
        return self._stat(Node("CallStat", t.line, call=e), t)

    def ifstat(self):
        t = self.next()
        conds, bodies = [], []
        conds.append(self.expr())
        self.expect("then")
        bodies.append(self.block())
        orelse = None
        while True:
            if self.accept("elseif"):
                conds.append(self.expr())
                self.expect("then")
                bodies.append(self.block())
            elif self.accept("else"):
                orelse = self.block()
                self.expect("end", ("if", t.line))
                break
            else:
                self.expect("end", ("if", t.line))
                break
        return Node("If", t.line, conds=conds, bodies=bodies, orelse=orelse)

    def forstat(self):
        t = self.next()
        n1 = self.name()
        if self.accept("="):
            start = self.expr()
            self.expect(",")
            stop = self.expr()
            step = self.expr() if self.accept(",") else None
            self.expect("do")
            body = self.block()
            self.expect("end", ("for", t.line))
            return Node("NumFor", t.line, var=n1, start=start, stop=stop, step=step, body=body)
        names = [n1]
        while self.accept(","):
            names.append(self.name())
        self.expect("in")
        exprs = self.exprlist()
        self.expect("do")
        body = self.block()
        self.expect("end", ("for", t.line))
        return Node("GenFor", t.line, names=names, exprs=exprs, body=body)

    def body(self, line, is_method):
        self.expect("(")
        params, vararg = (["self"] if is_method else []), False
        if not self.check(")"):
            while True:
                if self.accept("..."):
                    vararg = True
                    break
                params.append(self.name())
                if not self.accept(","):
                    break
        self.expect(")")
        body = self.block()
        end = self.expect("end", ("function", line))
        return Node("Function", line, params=params, vararg=vararg, body=body, end_line=end.line)

    # -- expressions
    def exprlist(self):
        out = [self.expr()]
        while self.accept(","):
            out.append(self.expr())
        return out

    def expr(self, limit=0):
        t = self.t
        if (t.k == "kw" and t.v == "not") or (t.k == "op" and t.v in ("-", "#", "~")):
            self.next()
            operand = self.expr(UNARY_PRIORITY)
            left = Node("UnOp", t.line, op=t.v, operand=operand)
        else:
            left = self.simpleexp()
        while True:
            op = self.t
            if op.k not in ("op", "kw") or op.v not in BINARY or BINARY[op.v][0] <= limit:
                break
            self.next()
            right = self.expr(BINARY[op.v][1])
            left = Node("BinOp", op.line, op=op.v, left=left, right=right)
        return left

    def simpleexp(self):
        t = self.t
        if t.k == "num":
            self.next()
            return Node("Number", t.line, value=t.v)
        if t.k == "str":
            self.next()
            return Node("String", t.line, value=t.v)
        if t.k == "kw":
            if t.v == "nil":
                self.next()
                return Node("Nil", t.line)
            if t.v == "true":
                self.next()
                return Node("True", t.line)
            if t.v == "false":
                self.next()
                return Node("False", t.line)
            if t.v == "function":
                self.next()
                return self.body(t.line, False)
        if self.check("..."):
            self.next()
            return Node("Vararg", t.line)
        if self.check("{"):
            return self.constructor()
        return self.suffixedexp()

    def primaryexp(self):
        t = self.t
        if t.k == "name":
            self.next()
            return Node("Name", t.line, name=t.v)
        if self.accept("("):
            e = self.expr()
            self.expect(")", ("(", t.line))
            return Node("Paren", t.line, expr=e)
        raise LuaSyntaxError(f"line {t.line}: unexpected symbol near {t.v!r}")

    def suffixedexp(self):
        e = self.primaryexp()
        while True:
            t = self.t
            if self.accept("."):
                n = self.name()
                e = Node("Index", t.line, obj=e, key=Node("String", t.line, value=n.encode()))
            elif self.accept("["):
                k = self.expr()
                self.expect("]")
                e = Node("Index", t.line, obj=e, key=k)
            elif self.accept(":"):
                n = self.name()
                e = Node("Method", t.line, obj=e, name=n, args=self.funcargs())
            elif self.check("(") or self.check("{") or t.k == "str":
                e = Node("Call", t.line, func=e, args=self.funcargs())
            else:
                return e

    def funcargs(self):
        t = self.t
        if t.k == "str":
            self.next()
            return [Node("String", t.line, value=t.v)]
        if self.check("{"):
            return [self.constructor()]
        self.expect("(")
        args = [] if self.check(")") else self.exprlist()
        self.expect(")", ("(", t.line))
        return args

    def constructor(self):
        t = self.expect("{")
        items = []
        while not self.check("}"):
            if self.check("["):
                self.next()
                k = self.expr()
                self.expect("]")
                self.expect("=")
                items.append(("keyed", k, self.expr()))
            elif self.t.k == "name" and self.peek().k == "op" and self.peek().v == "=":
                n = self.next().v
                self.next()
                items.append(("named", n, self.expr()))
            else:
                items.append(("pos", None, self.expr()))
            if not (self.accept(",") or self.accept(";")):
                break
        self.expect("}", ("{", t.line))
        return Node("Table", t.line, items=items)


def parse(src):
    return Parser(src).chunk()


# ------------------------------------------------------------------ names
class Var:
    """A local variable (or parameter, or loop variable)."""

    def __init__(self, name, kind, fn, decl, attrib=None):
        self.name, self.kind, self.fn, self.decl, self.attrib = name, kind, fn, decl, attrib
        self.assigned = False   # assigned anywhere after its declaration
        self.captured = False   # read or written from a nested function

    def __repr__(self):
        return f"Var({self.name}, {self.kind})"


def resolve(chunk):
    """Bind every Name node to its Var (`node.var`, None: a global) and mark
    the locals that are assigned. Returns the set of names declared local
    anywhere (to tell `_ENV` tricks apart)."""
    declared = set()

    def walk_block(stats, scope, fn):
        scope = dict(scope)
        for s in stats:
            scope = walk_stat(s, scope, fn)

    def use(node, scope, fn, store=False):
        v = scope.get(node.name)
        node.var = v
        if v is not None:
            if v.fn is not fn:
                v.captured = True
            if store:
                v.assigned = True

    def walk_expr(e, scope, fn):
        if e is None:
            return
        k = e.k
        if k == "Name":
            use(e, scope, fn)
        elif k == "Index":
            walk_expr(e.obj, scope, fn)
            walk_expr(e.key, scope, fn)
        elif k == "Call":
            walk_expr(e.func, scope, fn)
            for a in e.args:
                walk_expr(a, scope, fn)
        elif k == "Method":
            walk_expr(e.obj, scope, fn)
            for a in e.args:
                walk_expr(a, scope, fn)
        elif k == "BinOp":
            walk_expr(e.left, scope, fn)
            walk_expr(e.right, scope, fn)
        elif k == "UnOp":
            walk_expr(e.operand, scope, fn)
        elif k == "Paren":
            walk_expr(e.expr, scope, fn)
        elif k == "Table":
            for kind, key, val in e.items:
                if kind == "keyed":
                    walk_expr(key, scope, fn)
                walk_expr(val, scope, fn)
        elif k == "Function":
            walk_function(e, scope)

    def walk_function(f, scope):
        inner = dict(scope)
        f.param_vars = []
        for p in f.params:
            v = Var(p, "param", f, f)
            inner[p] = v
            f.param_vars.append(v)
            declared.add(p)
        walk_block(f.body, inner, f)

    def walk_stat(s, scope, fn):
        k = s.k
        if k == "Local":
            for e in s.exprs:
                walk_expr(e, scope, fn)
            scope = dict(scope)
            s.vars = []
            for name, attrib in zip(s.names, s.attribs):
                v = Var(name, "local", fn, s, attrib)
                scope[name] = v
                s.vars.append(v)
                declared.add(name)
            return scope
        if k == "LocalFunction":
            scope = dict(scope)
            v = Var(s.name, "local", fn, s)
            scope[s.name] = v
            s.var = v
            declared.add(s.name)
            walk_function(s.func, scope)
            return scope
        if k == "FunctionStat":
            root = Node("Name", s.line, name=s.path[0])
            use(root, scope, fn, store=len(s.path) == 1 and s.method is None)
            s.root = root
            walk_function(s.func, scope)
            return scope
        if k == "Assign":
            for e in s.exprs:
                walk_expr(e, scope, fn)
            for tgt in s.targets:
                if tgt.k == "Name":
                    use(tgt, scope, fn, store=True)
                else:
                    walk_expr(tgt, scope, fn)
            return scope
        if k == "CallStat":
            walk_expr(s.call, scope, fn)
        elif k == "Do":
            walk_block(s.body, scope, fn)
        elif k == "While":
            walk_expr(s.cond, scope, fn)
            walk_block(s.body, scope, fn)
        elif k == "Repeat":
            inner = dict(scope)
            for st in s.body:
                inner = walk_stat(st, inner, fn)
            walk_expr(s.cond, inner, fn)
        elif k == "If":
            for c, b in zip(s.conds, s.bodies):
                walk_expr(c, scope, fn)
                walk_block(b, scope, fn)
            if s.orelse is not None:
                walk_block(s.orelse, scope, fn)
        elif k == "NumFor":
            for e in (s.start, s.stop, s.step):
                walk_expr(e, scope, fn)
            inner = dict(scope)
            s.loop_var = Var(s.var, "for", fn, s)
            inner[s.var] = s.loop_var
            declared.add(s.var)
            walk_block(s.body, inner, fn)
        elif k == "GenFor":
            for e in s.exprs:
                walk_expr(e, scope, fn)
            inner = dict(scope)
            s.loop_vars = []
            for name in s.names:
                v = Var(name, "for", fn, s)
                inner[name] = v
                s.loop_vars.append(v)
                declared.add(name)
            walk_block(s.body, inner, fn)
        elif k == "Return":
            for e in s.exprs:
                walk_expr(e, scope, fn)
        return scope

    walk_block(chunk.body, {}, None)
    return declared


def assigned_in(stats, var):
    """Is `var` assigned by any statement in `stats` (nested blocks included)?"""
    found = []

    def ex(e):
        return

    def st(s):
        if s.k == "Assign":
            if any(t.k == "Name" and getattr(t, "var", None) is var for t in s.targets):
                found.append(s)
        elif s.k == "FunctionStat" and getattr(s.root, "var", None) is var and len(s.path) == 1:
            found.append(s)
        for b in _sub_blocks(s):
            for x in b:
                st(x)

    for s in stats:
        st(s)
    return bool(found)


def _sub_blocks(s):
    k = s.k
    if k in ("Do", "While", "Repeat", "NumFor", "GenFor"):
        return [s.body]
    if k == "If":
        return list(s.bodies) + ([s.orelse] if s.orelse is not None else [])
    return []
