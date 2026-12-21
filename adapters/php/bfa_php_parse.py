"""A PHP 8 reader for BFA's PHP adapter.

Tokens come from PHP itself (`PhpToken::tokenize`, through the runner's
`tokens` method), so lexing is exactly PHP's. This module finds the
declarations of a file (namespaces, `use` imports, functions, classes with
their constants and methods, top-level `const` and `define`) and parses a
function body into a small syntax tree: the statements and expressions a
kernel can be made of. Anything else in a body raises Unsupported with the
construct and its line, so the adapter can say why a function is not ported.

Source text is handled as latin-1 (one character per byte), so token
offsets, which PHP gives in bytes, index the text directly.
"""

SKIP = {"T_COMMENT", "T_DOC_COMMENT", "T_OPEN_TAG", "T_CLOSE_TAG", "T_INLINE_HTML", "T_OPEN_TAG_WITH_ECHO"}
NAME_TOKENS = {"T_STRING", "T_NAME_QUALIFIED", "T_NAME_FULLY_QUALIFIED", "T_NAME_RELATIVE"}
MODIFIERS = {"T_PUBLIC", "T_PROTECTED", "T_PRIVATE", "T_STATIC", "T_ABSTRACT", "T_FINAL", "T_READONLY", "T_VAR"}
OPEN = {"{", "T_CURLY_OPEN", "T_DOLLAR_OPEN_CURLY_BRACES"}
AMP = {"&", "T_AMPERSAND_FOLLOWED_BY_VAR_OR_VARARG", "T_AMPERSAND_NOT_FOLLOWED_BY_VAR_OR_VARARG"}
CASTS = {"T_INT_CAST": "int", "T_DOUBLE_CAST": "float", "T_BOOL_CAST": "bool", "T_STRING_CAST": "string",
         "T_ARRAY_CAST": "array", "T_OBJECT_CAST": "object", "T_UNSET_CAST": "unset"}
ASSIGN_OPS = {"=": "=", "T_PLUS_EQUAL": "+=", "T_MINUS_EQUAL": "-=", "T_MUL_EQUAL": "*=", "T_DIV_EQUAL": "/=",
              "T_MOD_EQUAL": "%=", "T_POW_EQUAL": "**=", "T_SL_EQUAL": "<<=", "T_SR_EQUAL": ">>=",
              "T_AND_EQUAL": "&=", "T_OR_EQUAL": "|=", "T_XOR_EQUAL": "^=", "T_CONCAT_EQUAL": ".=",
              "T_COALESCE_EQUAL": "??="}
# binary operators by precedence level (low to high), PHP's table
BINARY = [
    ({"T_LOGICAL_OR": "or"}, "left"),
    ({"T_LOGICAL_XOR": "xor"}, "left"),
    ({"T_LOGICAL_AND": "and"}, "left"),
    # assignment, ternary and ?? are handled separately
    ({"T_BOOLEAN_OR": "||"}, "left"),
    ({"T_BOOLEAN_AND": "&&"}, "left"),
    ({"|": "|"}, "left"),
    ({"^": "^"}, "left"),
    ({"T_AMPERSAND_NOT_FOLLOWED_BY_VAR_OR_VARARG": "&", "T_AMPERSAND_FOLLOWED_BY_VAR_OR_VARARG": "&", "&": "&"},
     "left"),
    ({"T_IS_EQUAL": "==", "T_IS_NOT_EQUAL": "!=", "T_IS_IDENTICAL": "===", "T_IS_NOT_IDENTICAL": "!==",
      "T_SPACESHIP": "<=>"}, "none"),
    ({"<": "<", "T_IS_SMALLER_OR_EQUAL": "<=", ">": ">", "T_IS_GREATER_OR_EQUAL": ">="}, "none"),
    ({".": "."}, "left"),
    ({"T_SL": "<<", "T_SR": ">>"}, "left"),
    ({"+": "+", "-": "-"}, "left"),
    ({"*": "*", "/": "/", "%": "%"}, "left"),
    ({"T_INSTANCEOF": "instanceof"}, "left"),
]
LOW_LOGIC = 3  # BINARY[:3] bind looser than assignment


class Unsupported(Exception):
    pass


class Tok:
    __slots__ = ("k", "text", "pos", "end", "line")

    def __init__(self, k, text, pos, end, line):
        self.k, self.text, self.pos, self.end, self.line = k, text, pos, end, line

    def __repr__(self):
        return f"{self.k}({self.text!r}@{self.line})"


def make_tokens(raw, src):
    """Runner tokens [name, offset, length, line] -> Tok list over `src` (latin-1 text)."""
    return [Tok(k, src[p:p + n], p, p + n, ln) for k, p, n, ln in raw]


class Node:
    def __init__(self, k, line, **kw):
        self.k = k
        self.line = line
        self.__dict__.update(kw)

    def __repr__(self):
        fields = ", ".join(f"{k}={v!r}" for k, v in self.__dict__.items() if k not in ("k", "line"))
        return f"{self.k}({fields})"


# ------------------------------------------------------------------ declarations
class Param:
    def __init__(self, name, type_, byref, default, variadic, line, promoted):
        self.name, self.type, self.byref, self.default = name, type_, byref, default
        self.variadic, self.line, self.promoted = variadic, line, promoted


class FuncDecl:
    """A named function or a method with a body."""

    def __init__(self):
        self.function = None     # id: name, Ns\\name, Cls::m, Ns\\Cls::m
        self.kind = None         # "function" | "method"
        self.name = None
        self.ns = ""
        self.cls = None          # ClassDecl for a method
        self.modifiers = set()
        self.byref_return = False
        self.params = []
        self.ret_type = None
        self.doc = None
        self.start = None        # token index of the first token (attributes, modifiers)
        self.fn_tok = None       # token index of `function`
        self.body_open = None    # token index of `{`
        self.body_close = None   # token index of `}`
        self.uses = None         # the import table in force
        self.line = None
        self.end_line = None


class ClassDecl:
    def __init__(self, name, fq, kind, modifiers, ns):
        self.name, self.fq, self.kind, self.modifiers, self.ns = name, fq, kind, modifiers, ns
        self.consts = {}         # name -> (expr tokens, line, final/visibility modifiers)
        self.methods = {}
        self.extends = None


class Uses:
    def __init__(self):
        self.cls, self.fn, self.const = {}, {}, {}

    def copy(self):
        u = Uses()
        u.cls, u.fn, u.const = dict(self.cls), dict(self.fn), dict(self.const)
        return u


class FileDecls:
    def __init__(self, src, toks):
        self.src = src
        self.toks = toks                  # all tokens, comments included
        self.code = [i for i, t in enumerate(toks) if t.k not in SKIP]
        self.funcs = []
        self.classes = {}                 # fq lowercase -> ClassDecl
        self.consts = {}                  # fq name -> (expr tokens, line)  (top-level const / define)
        self.namespaces = set()
        self.has_namespace_braces = False
        self.strict_types = False
        self._scan()

    # -- helpers over code tokens (index into self.code)
    def t(self, j):
        return self.toks[self.code[j]] if 0 <= j < len(self.code) else Tok("EOF", "", len(self.src),
                                                                             len(self.src), 0)

    def match_close(self, j, open_k="(", close_k=")"):
        depth = 0
        while j < len(self.code):
            k = self.t(j).k
            if k == open_k or (open_k == "{" and k in OPEN) or (open_k == "[" and k == "T_ATTRIBUTE"):
                depth += 1
            elif k == close_k:
                depth -= 1
                if depth == 0:
                    return j
            j += 1
        raise Unsupported("unbalanced brackets")

    def doc_before(self, j):
        """The doc comment right before code token j (only comments between)."""
        i = self.code[j] - 1
        while i >= 0 and self.toks[i].k in ("T_COMMENT", "T_DOC_COMMENT"):
            if self.toks[i].k == "T_DOC_COMMENT":
                return self.toks[i].text
            i -= 1
        return None

    def decl_start(self, j):
        """Back from token j over modifiers and attributes: the first token of the declaration."""
        while j > 0:
            p = self.t(j - 1)
            if p.k in MODIFIERS:
                j -= 1
            elif p.k == "]":
                # an attribute group `#[...]` ends here
                depth, k = 0, j - 1
                while k >= 0:
                    kk = self.t(k).k
                    if kk == "]":
                        depth += 1
                    elif kk in ("[", "T_ATTRIBUTE"):
                        depth -= 1
                        if depth == 0:
                            break
                    k -= 1
                if k >= 0 and self.t(k).k == "T_ATTRIBUTE":
                    j = k
                else:
                    break
            else:
                break
        return j

    def qualify(self, ns, name):
        return f"{ns}\\{name}" if ns else name

    # -- the scan
    def _scan(self):
        ns = ""
        uses = Uses()
        stack = []      # "ns" or "x" per open brace
        j = 0
        n = len(self.code)
        while j < n:
            t = self.t(j)
            k = t.k
            top = all(s == "ns" for s in stack)
            if k == "T_DECLARE" and top:
                close = self.match_close(j + 1)
                inner = " ".join(self.t(x).text for x in range(j + 2, close)).lower().replace(" ", "")
                if inner == "strict_types=1":
                    self.strict_types = True
                j = close + 1
                continue
            if k == "T_NAMESPACE" and top and self.t(j + 1).k in NAME_TOKENS | {"{"}:
                if self.t(j + 1).k == "{":
                    ns = ""
                    stack.append("ns")
                    self.has_namespace_braces = True
                    j += 2
                else:
                    ns = self.t(j + 1).text
                    if self.t(j + 2).k == "{":
                        stack.append("ns")
                        self.has_namespace_braces = True
                        j += 3
                    else:
                        j += 3
                uses = Uses()
                self.namespaces.add(ns)
                continue
            if k == "T_USE" and top:
                j = self.parse_use(j, uses)
                continue
            if k == "T_FUNCTION" and top:
                q = j + 1
                byref = False
                if self.t(q).k in AMP:
                    byref, q = True, q + 1
                if self.t(q).k == "T_STRING" and self.t(q + 1).k == "(":
                    f = self.parse_function(j, q, ns, uses, None)
                    f.byref_return = byref
                    f.function = self.qualify(ns, f.name)
                    f.kind = "function"
                    self.funcs.append(f)
                    j = f.body_close + 1 if f.body_close is not None else f.end_j
                    continue
            if k in ("T_CLASS", "T_INTERFACE", "T_TRAIT", "T_ENUM") and top and self.t(j - 1).k not in (
                    "T_DOUBLE_COLON", "T_NEW") and self.t(j + 1).k == "T_STRING":
                j = self.parse_class(j, ns, uses)
                continue
            if k == "T_CONST" and top:
                j = self.parse_consts(j + 1, ns, self.consts)
                continue
            if k == "T_STRING" and t.text.lower() == "define" and top and self.t(j + 1).k == "(" \
                    and self.t(j - 1).k in (";", "{", "}", "T_OPEN_TAG", "EOF"):
                close = self.match_close(j + 1)
                name = self.t(j + 2)
                if name.k == "T_CONSTANT_ENCAPSED_STRING" and self.t(j + 3).k == "," and close > j + 4:
                    lit = name.text[1:-1]
                    if "\\" not in lit or name.text[0] == "'":
                        self.consts.setdefault(lit.lstrip("\\"), ([self.code[x] for x in range(j + 4, close)],
                                                                  t.line))
                j = close + 1
                continue
            if k in OPEN:
                stack.append("x")
            elif k == "}":
                if stack:
                    if stack.pop() == "ns":
                        ns, uses = "", Uses()
            j += 1

    def parse_use(self, j, uses):
        """`use A\\B [as C], ...;`, `use function ...`, `use const ...`, group uses."""
        end = j
        while self.t(end).k not in (";", "EOF"):
            end += 1
        q = j + 1
        kind = "cls"
        if self.t(q).k == "T_FUNCTION":
            kind, q = "fn", q + 1
        elif self.t(q).k == "T_CONST":
            kind, q = "const", q + 1
        toks = [self.t(x) for x in range(q, end)]
        # group use: Prefix\{A, B as C}
        prefix = ""
        if any(x.k == "{" for x in toks):
            b = next(i for i, x in enumerate(toks) if x.k == "{")
            prefix = "".join(x.text for x in toks[:b]).strip("\\") + "\\"
            prefix = prefix.lstrip("\\")
            toks = toks[b + 1:-1] if toks and toks[-1].k == "}" else toks[b + 1:]
        items, cur = [], []
        for x in toks:
            if x.k == ",":
                items.append(cur)
                cur = []
            else:
                cur.append(x)
        if cur:
            items.append(cur)
        for it in items:
            ik = kind
            if it and it[0].k == "T_FUNCTION":
                ik, it = "fn", it[1:]
            elif it and it[0].k == "T_CONST":
                ik, it = "const", it[1:]
            if not it:
                continue
            full = (prefix + it[0].text.lstrip("\\")) if prefix else it[0].text.lstrip("\\")
            alias = it[2].text if len(it) >= 3 and it[1].k == "T_AS" else full.rsplit("\\", 1)[-1]
            table = {"cls": uses.cls, "fn": uses.fn, "const": uses.const}[ik]
            table[alias if ik == "const" else alias.lower()] = full
        return end + 1

    def parse_consts(self, j, ns, table, cls=None):
        """`const A = expr, B = expr;` -> table[name] = (token indices, line)."""
        # typed class constants (PHP 8.3): `const int A = 1;` -- skip the type
        while self.t(j).k != "EOF":
            if self.t(j + 1).k == "=" and self.t(j).k in ("T_STRING",) or self.t(j + 1).k == "=":
                break
            j += 1
        while True:
            name = self.t(j)
            if self.t(j + 1).k != "=":
                break
            q = j + 2
            depth = 0
            while True:
                kk = self.t(q).k
                if kk in ("(", "[") or kk in OPEN:
                    depth += 1
                elif kk in (")", "]", "}"):
                    depth -= 1
                elif depth == 0 and kk in (",", ";", "EOF"):
                    break
                q += 1
            key = name.text if cls is not None else self.qualify(ns, name.text)
            table[key] = ([self.code[x] for x in range(j + 2, q)], name.line)
            if self.t(q).k != ",":
                return q + 1
            j = q + 1
        while self.t(j).k not in (";", "EOF"):
            j += 1
        return j + 1

    def parse_class(self, j, ns, uses):
        kind = self.t(j).k[2:].lower()
        start = self.decl_start(j)
        mods = {self.t(x).k for x in range(start, j)}
        name = self.t(j + 1).text
        c = ClassDecl(name, self.qualify(ns, name), kind, mods, ns)
        q = j + 2
        while self.t(q).k not in ("{", "EOF"):
            if self.t(q).k == "T_EXTENDS" and c.extends is None:
                c.extends = self.t(q + 1).text
            q += 1
        close = self.match_close(q, "{", "}")
        self.classes[c.fq.lower()] = c
        m = q + 1
        while m < close:
            t = self.t(m)
            if t.k == "T_FUNCTION":
                r = m + 1
                byref = False
                if self.t(r).k in AMP:
                    byref, r = True, r + 1
                f = self.parse_function(m, r, ns, uses, c)
                f.byref_return = byref
                f.kind = "method"
                f.function = f"{c.fq}::{f.name}"
                c.methods[f.name.lower()] = f
                if f.body_close is not None:
                    self.funcs.append(f)
                    m = f.body_close + 1
                else:
                    m = f.end_j
                continue
            if t.k == "T_CONST":
                mods = {self.t(x).k for x in range(self.decl_start(m), m)}
                consts = {}
                m = self.parse_consts(m + 1, ns, consts, cls=c)
                for cname, v in consts.items():
                    c.consts[cname] = (v[0], v[1], mods)
                continue
            if t.k in OPEN:
                m = self.match_close(m, "{", "}") + 1
                continue
            m += 1
        return close + 1

    def parse_function(self, fn_j, name_j, ns, uses, cls):
        f = FuncDecl()
        f.ns = ns
        f.uses = uses.copy()
        f.cls = cls
        f.fn_tok = fn_j
        f.start = self.decl_start(fn_j)
        f.modifiers = {self.t(x).k for x in range(f.start, fn_j) if self.t(x).k in MODIFIERS}
        f.name = self.t(name_j).text
        f.doc = self.doc_before(f.start)
        f.line = self.t(f.start).line
        open_p = name_j + 1
        close_p = self.match_close(open_p)
        f.params = self.parse_params(open_p + 1, close_p)
        q = close_p + 1
        if self.t(q).k == ":":
            r = q + 1
            while self.t(r).k not in ("{", ";", "EOF"):
                r += 1
            f.ret_type = "".join(self.t(x).text for x in range(q + 1, r))
            q = r
        if self.t(q).k == "{":
            f.body_open = q
            f.body_close = self.match_close(q, "{", "}")
            f.end_line = self.t(f.body_close).line
        else:
            f.end_j = q + 1
            f.end_line = self.t(q).line
        return f

    def parse_params(self, a, b):
        out, cur = [], []
        depth = 0
        for x in range(a, b):
            t = self.t(x)
            if t.k in ("(", "[") or t.k in OPEN or t.k == "T_ATTRIBUTE":
                depth += 1
            elif t.k in (")", "]", "}"):
                depth -= 1
            if t.k == "," and depth == 0:
                out.append(cur)
                cur = []
            else:
                cur.append(x)
        if cur:
            out.append(cur)
        params = []
        for p in out:
            toks = [self.t(x) for x in p]
            # attributes
            while toks and toks[0].k == "T_ATTRIBUTE":
                d, i = 0, 0
                for i, x in enumerate(toks):
                    if x.k in ("T_ATTRIBUTE", "["):
                        d += 1
                    elif x.k == "]":
                        d -= 1
                        if d == 0:
                            break
                toks = toks[i + 1:]
            promoted = False
            while toks and toks[0].k in MODIFIERS:
                promoted = True
                toks = toks[1:]
            vi = next((i for i, x in enumerate(toks) if x.k == "T_VARIABLE"), None)
            if vi is None:
                raise Unsupported(f"line {toks[0].line if toks else '?'}: cannot read a parameter")
            pre = toks[:vi]
            byref = variadic = False
            while pre and pre[-1].k in AMP | {"T_ELLIPSIS"}:
                if pre[-1].k == "T_ELLIPSIS":
                    variadic = True
                else:
                    byref = True
                pre = pre[:-1]
            type_ = "".join(x.text for x in pre) or None
            default = len(toks) > vi + 1 and toks[vi + 1].k == "="
            params.append(Param(toks[vi].text[1:], type_, byref, default, variadic, toks[vi].line, promoted))
        return params


# ------------------------------------------------------------------ bodies
class BodyParser:
    """Statements and expressions of one function body (code tokens only)."""

    def __init__(self, decls, a, b):
        self.d = decls
        self.toks = [decls.t(x) for x in range(a, b)]
        self.i = 0

    def peek(self, o=0):
        j = self.i + o
        return self.toks[j] if j < len(self.toks) else Tok("EOF", "", 0, 0, self.toks[-1].line if self.toks else 0)

    def next(self):
        t = self.peek()
        self.i += 1
        return t

    def expect(self, k):
        t = self.next()
        if t.k != k:
            raise Unsupported(f"line {t.line}: expected `{k}`, found `{t.text}`")
        return t

    def unsupported(self, t, what):
        raise Unsupported(f"line {t.line}: {what} is not supported")

    def parse(self):
        out = []
        while self.peek().k != "EOF":
            out.append(self.stmt())
        return out

    def block_or_stmt(self):
        t = self.peek()
        if t.k == ":":
            self.unsupported(t, "the alternative syntax (`:` ... `endif;`)")
        if t.k == "{":
            self.next()
            body = []
            while self.peek().k != "}":
                if self.peek().k == "EOF":
                    raise Unsupported(f"line {t.line}: unterminated block")
                body.append(self.stmt())
            self.next()
            return body
        return [self.stmt()]

    def stmt(self):
        t = self.peek()
        k = t.k
        if k == "{":
            return Node("Block", t.line, body=self.block_or_stmt())
        if k == ";":
            self.next()
            return Node("Block", t.line, body=[])
        if k == "T_IF":
            self.next()
            arms = []
            cond = self.paren_expr()
            arms.append((cond, self.block_or_stmt()))
            orelse = None
            while True:
                n = self.peek()
                if n.k == "T_ELSEIF":
                    self.next()
                    c = self.paren_expr()
                    arms.append((c, self.block_or_stmt()))
                elif n.k == "T_ELSE":
                    self.next()
                    if self.peek().k == "T_IF":
                        orelse = [self.stmt()]
                    else:
                        orelse = self.block_or_stmt()
                    break
                else:
                    break
            return Node("If", t.line, arms=arms, orelse=orelse)
        if k == "T_WHILE":
            self.next()
            cond = self.paren_expr()
            return Node("While", t.line, cond=cond, body=self.block_or_stmt())
        if k == "T_DO":
            self.next()
            body = self.block_or_stmt()
            self.expect("T_WHILE")
            cond = self.paren_expr()
            self.expect(";")
            return Node("DoWhile", t.line, cond=cond, body=body)
        if k == "T_FOR":
            self.next()
            self.expect("(")
            parts = []
            for end in (";", ";", ")"):
                exprs = []
                while self.peek().k != end:
                    exprs.append(self.expr())
                    if self.peek().k == ",":
                        self.next()
                    elif self.peek().k != end:
                        raise Unsupported(f"line {self.peek().line}: unexpected `{self.peek().text}` in `for`")
                self.next()
                parts.append(exprs)
            return Node("For", t.line, init=parts[0], cond=parts[1], update=parts[2], body=self.block_or_stmt())
        if k == "T_FOREACH":
            self.next()
            self.expect("(")
            arr = self.expr()
            self.expect("T_AS")
            first_ref = False
            if self.peek().k in AMP:
                self.next()
                first_ref = True
            first = self.expr_noassign()
            key, val, byref = None, first, first_ref
            if self.peek().k == "T_DOUBLE_ARROW":
                self.next()
                key = first
                if first_ref:
                    self.unsupported(t, "a by-reference key")
                byref = False
                if self.peek().k in AMP:
                    self.next()
                    byref = True
                val = self.expr_noassign()
            self.expect(")")
            return Node("Foreach", t.line, arr=arr, key=key, val=val, byref=byref, body=self.block_or_stmt())
        if k in ("T_BREAK", "T_CONTINUE"):
            self.next()
            level = 1
            if self.peek().k == "T_LNUMBER":
                level = int(self.next().text)
            self.expect(";")
            return Node("Break" if k == "T_BREAK" else "Continue", t.line, level=level)
        if k == "T_RETURN":
            self.next()
            if self.peek().k == ";":
                self.next()
                return Node("Return", t.line, value=None)
            v = self.expr()
            self.expect(";")
            return Node("Return", t.line, value=v)
        names = {"T_SWITCH": "`switch`", "T_ECHO": "`echo`", "T_PRINT": "`print`", "T_GLOBAL": "`global`",
                 "T_STATIC": "a `static` variable", "T_UNSET": "`unset`", "T_TRY": "`try`",
                 "T_THROW": "`throw`", "T_GOTO": "`goto`", "T_FUNCTION": "a nested function",
                 "T_FN": "an arrow function", "T_CLASS": "a nested class", "T_YIELD": "`yield`",
                 "T_YIELD_FROM": "`yield from`", "T_INCLUDE": "`include`", "T_REQUIRE": "`require`",
                 "T_INCLUDE_ONCE": "`include_once`", "T_REQUIRE_ONCE": "`require_once`", "T_LIST": "`list()`",
                 "T_ISSET": "`isset`", "T_EMPTY": "`empty`", "T_EXIT": "`exit`", "T_INLINE_HTML": "inline HTML",
                 "T_CLOSE_TAG": "`?>`", "T_DECLARE": "`declare`", "T_MATCH": "`match`", "T_EVAL": "`eval`"}
        if k in names and not (k == "T_STATIC" and self.peek(1).k == "T_DOUBLE_COLON"):
            self.unsupported(t, names[k])
        e = self.expr()
        self.expect(";")
        return Node("Expr", t.line, expr=e)

    def paren_expr(self):
        self.expect("(")
        e = self.expr()
        self.expect(")")
        return e

    # -- expressions (PHP precedence)
    def expr(self):
        return self.binary(0)

    def expr_noassign(self):
        return self.unary()

    def binary(self, level):
        if level == LOW_LOGIC:
            return self.assignment()
        if level == len(BINARY):
            return self.unary()
        ops, assoc = BINARY[level]
        left = self.binary(level + 1)
        while self.peek().k in ops:
            t = self.next()
            right = self.binary(level + 1)
            if assoc == "none" and self.peek().k in ops:
                raise Unsupported(f"line {t.line}: chained comparison")
            left = Node("Bin", t.line, op=ops[t.k], left=left, right=right)
        return left

    def assignment(self):
        start = self.i
        t = self.peek()
        if t.k == "T_VARIABLE" or (t.k == "T_STATIC" and False):
            target = self.postfix(self.primary())
            if self.peek().k in ASSIGN_OPS:
                op = self.next()
                if self.peek().k in AMP:
                    self.unsupported(op, "assignment by reference")
                value = self.assignment()
                return Node("Assign", op.line, target=target, op=ASSIGN_OPS[op.k], value=value)
            self.i = start
        return self.ternary()

    def ternary(self):
        cond = self.coalesce()
        if self.peek().k == "?":
            t = self.next()
            if self.peek().k == ":":
                self.next()
                other = self.assignment()
                return Node("Ternary", t.line, cond=cond, then=None, orelse=other)
            then = self.assignment()
            self.expect(":")
            orelse = self.assignment()
            if self.peek().k == "?":
                raise Unsupported(f"line {t.line}: nested ternary without parentheses")
            return Node("Ternary", t.line, cond=cond, then=then, orelse=orelse)
        return cond

    def coalesce(self):
        left = self.binary(LOW_LOGIC + 1)
        if self.peek().k == "T_COALESCE":
            t = self.next()
            right = self.coalesce()
            return Node("Bin", t.line, op="??", left=left, right=right)
        return left

    def unary(self):
        t = self.peek()
        if t.k in ("-", "+", "!", "~"):
            self.next()
            return Node("Un", t.line, op=t.k, operand=self.unary())
        if t.k in CASTS:
            self.next()
            return Node("Cast", t.line, to=CASTS[t.k], operand=self.unary())
        if t.k in ("T_INC", "T_DEC"):
            self.next()
            target = self.postfix(self.primary())
            return Node("IncDec", t.line, op="++" if t.k == "T_INC" else "--", prefix=True, target=target)
        if t.k == "@":
            self.unsupported(t, "the `@` operator")
        if t.k in ("T_NEW", "T_CLONE", "T_PRINT", "T_INCLUDE", "T_REQUIRE", "T_THROW", "T_YIELD",
                   "T_FUNCTION", "T_FN", "T_STATIC", "T_MATCH", "T_ISSET", "T_EMPTY", "T_EVAL", "T_EXIT",
                   "T_LIST", "T_ARRAY") and not (t.k == "T_STATIC" and self.peek(1).k == "T_DOUBLE_COLON"):
            self.unsupported(t, f"`{t.text}`")
        base = self.postfix(self.primary())
        if self.peek().k == "T_POW":
            op = self.next()
            return Node("Bin", op.line, op="**", left=base, right=self.unary())
        if self.peek().k in ("T_INC", "T_DEC"):
            op = self.next()
            return Node("IncDec", op.line, op="++" if op.k == "T_INC" else "--", prefix=False, target=base)
        if self.peek().k == "T_INSTANCEOF":
            self.unsupported(self.peek(), "`instanceof`")
        return base

    def primary(self):
        t = self.next()
        k = t.k
        if k == "T_VARIABLE":
            if t.text == "$this":
                self.unsupported(t, "`$this`")
            return Node("Var", t.line, name=t.text[1:])
        if k == "T_LNUMBER":
            return Node("Num", t.line, value=int_literal(t), text=t.text)
        if k == "T_DNUMBER":
            return Node("Num", t.line, value=float_literal(t), text=t.text)
        if k == "(":
            e = self.expr()
            self.expect(")")
            return Node("Paren", t.line, expr=e)
        if k in NAME_TOKENS or k in ("T_STATIC",):
            name = t.text
            if self.peek().k == "(":
                self.next()
                args = []
                while self.peek().k != ")":
                    if self.peek().k == "T_ELLIPSIS":
                        self.unsupported(self.peek(), "argument unpacking or a first-class callable")
                    if self.peek().k == "T_STRING" and self.peek(1).k == ":" and self.peek(2).k != ":":
                        self.unsupported(self.peek(), "a named argument")
                    args.append(self.expr())
                    if self.peek().k == ",":
                        self.next()
                    elif self.peek().k != ")":
                        raise Unsupported(f"line {self.peek().line}: unexpected `{self.peek().text}` in a call")
                self.next()
                return Node("Call", t.line, name=name, kind=k, args=args)
            if self.peek().k == "T_DOUBLE_COLON":
                self.next()
                m = self.next()
                if m.k == "T_VARIABLE":
                    self.unsupported(m, "a static property")
                if m.k == "T_CLASS":
                    self.unsupported(m, "`::class`")
                if self.peek().k == "(":
                    self.unsupported(m, "a static method call")
                return Node("ClassConst", t.line, cls=name, kind=k, name=m.text)
            low = name.lower()
            if k == "T_STRING" and low in ("true", "false"):
                return Node("Bool", t.line, value=low == "true")
            if k == "T_STRING" and low == "null":
                return Node("Null", t.line)
            return Node("Const", t.line, name=name, kind=k)
        if k in ("T_CONSTANT_ENCAPSED_STRING", "\"", "T_START_HEREDOC"):
            self.unsupported(t, "a string literal")
        if k in ("[", "T_ARRAY"):
            self.unsupported(t, "an array literal")
        if k in ("T_LINE",):
            return Node("Num", t.line, value=t.line, text=str(t.line))
        if k in ("T_FILE", "T_DIR", "T_FUNC_C", "T_CLASS_C", "T_METHOD_C", "T_NS_C", "T_TRAIT_C"):
            self.unsupported(t, f"`{t.text}`")
        if k == "$":
            self.unsupported(t, "a variable variable")
        raise Unsupported(f"line {t.line}: unexpected `{t.text}`")

    def postfix(self, e):
        while True:
            t = self.peek()
            if t.k == "[":
                self.next()
                if self.peek().k == "]":
                    self.next()
                    e = Node("Index", t.line, base=e, index=None)
                    continue
                idx = self.expr()
                self.expect("]")
                e = Node("Index", t.line, base=e, index=idx)
            elif t.k == "{":
                self.unsupported(t, "`$s{...}`")
            elif t.k in ("T_OBJECT_OPERATOR", "T_NULLSAFE_OBJECT_OPERATOR"):
                self.unsupported(t, "an object property or method")
            elif t.k == "(" and e.k in ("Var", "Index"):
                self.unsupported(t, "a call through a variable")
            elif t.k == "T_DOUBLE_COLON":
                self.unsupported(t, "`::` on an expression")
            else:
                return e


def int_literal(t):
    s = t.text.replace("_", "").lower()
    if s.startswith("0x"):
        v = int(s[2:], 16)
    elif s.startswith("0b"):
        v = int(s[2:], 2)
    elif s.startswith("0o"):
        v = int(s[2:], 8)
    elif len(s) > 1 and s.startswith("0"):
        v = int(s[1:], 8)
    else:
        v = int(s)
    if v > (1 << 63) - 1:
        raise Unsupported(f"line {t.line}: the literal {t.text} does not fit an int (PHP makes it a float)")
    return v


def float_literal(t):
    s = t.text.replace("_", "").lower()
    if s.startswith(("0x", "0b", "0o")) or (len(s) > 1 and s[0] == "0" and s.isdigit()):
        raise Unsupported(f"line {t.line}: the literal {t.text} overflows an int and becomes a float")
    if s.isdigit():
        # a decimal integer literal past PHP_INT_MAX: PHP reads it as a float (correctly rounded)
        return float(int(s))
    return float(s)


def parse_body(decls, f):
    """The statements of a function body."""
    return BodyParser(decls, f.body_open + 1, f.body_close).parse()


def literal_value(decls, tok_indices):
    """A constant's initializer when it is a numeric/bool literal, possibly negated: value or None."""
    toks = [decls.toks[i] for i in tok_indices if decls.toks[i].k not in SKIP]
    neg = False
    while toks and toks[0].k in ("-", "+"):
        if toks[0].k == "-":
            neg = not neg
        toks = toks[1:]
    if len(toks) != 1:
        return None
    t = toks[0]
    try:
        if t.k == "T_LNUMBER":
            v = int_literal(t)
        elif t.k == "T_DNUMBER":
            v = float_literal(t)
        elif t.k == "T_STRING" and t.text.lower() in ("true", "false"):
            return None if neg else t.text.lower() == "true"
        else:
            return None
    except Unsupported:
        return None
    if neg:
        if type(v) is int:
            return -v
        return -v
    return v
