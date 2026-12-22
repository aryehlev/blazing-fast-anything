"""JavaScript front-end: one function (bfa_js_parse's AST) to the annotated
Python the shared lowering (bfa_lower) reads, keeping JavaScript's semantics
explicit with the lowering's `_bfa_*` pseudo-builtins.

Every JavaScript number is an IEEE double. Inside a kernel a value is typed

* INT: an integer the double holds exactly. Its range is tracked; an INT is
  never -0 and never leaves [-2**53, 2**53] (an operation whose result could
  leave it, or could be -0, is done in floats instead);
* FLOAT: any double, every operation one IEEE operation;
* BOOL.

So `+ - *` on INTs is exact integer arithmetic (the double result would be
the same), `/` is `_bfa_fdiv`, `%` is C's fmod (`_bfa_cfmod`) unless both
sides are known non-negative integers, the bitwise operators apply ToInt32 /
ToUint32 (`_bfa_wrap32`, `_bfa_u32`, `_bfa_trunc`; NaN and Infinity, which
JavaScript maps to 0, fall back instead) and wrap the result to 32 bits.
An index that is not an integer in range falls back (JavaScript would read
`undefined`). A counter that only steps by integer literals (`n++`) stays an
integer: every read checks it is still at most 2**53 in size, where the
double would stop counting exactly.

A variable that holds only INTs whose range settles stays an integer; one
that mixes INT and FLOAT, or whose range keeps growing, is a float.
"""

import keyword
import math
import re

from bfa_js_parse import N, Unsupported, jsdoc_types, number_value, parse_function

EXACT = 1 << 53
SAFE52 = 1 << 52
I32 = (-(1 << 31), (1 << 31) - 1)
U32 = (0, (1 << 32) - 1)
LEN = (0, EXACT - 1)
FAIL = "_bfa_trunc(1e999)"   # always falls back: the original runs
INF = math.inf

# @param types: (contract element or scalar type, representation the glue checks)
SCALARS = {"number": ("f64", "number"), "boolean": ("bool", "boolean")}
ARRAYS = {"Float64Array": "f64", "Int32Array": "i32", "Uint8Array": "u8"}
PLAIN_ARRAY = re.compile(r"^(number\[\]|Array\.?<number>)$")
VOID = {None, "void", "undefined"}

# Math members: constants are non-writable properties of Math (guarded by its identity).
MATH_CONSTS = {"PI": 3.141592653589793, "E": 2.718281828459045, "LN2": 0.6931471805599453,
               "LN10": 2.302585092994046, "LOG2E": 1.4426950408889634, "LOG10E": 0.4342944819032518,
               "SQRT2": 1.4142135623730951, "SQRT1_2": 0.7071067811865476}
MATH_FUNCS = {"abs", "sqrt", "floor", "ceil", "trunc", "min", "max", "imul"}
MATH_DECLINED = {
    "pow": "V8's Math.pow is not bit-identical to the C library's pow",
    "round": "Math.round has no exact counterpart in the lowering",
    "fround": "Math.fround (float32) is not supported",
    "sign": "Math.sign is not supported",
    "random": "Math.random is not deterministic",
    "clz32": "Math.clz32 is not supported",
}
RESERVED = set(keyword.kwlist) | {"len", "range", "float", "int", "abs", "min", "max", "math", "bool", "sum",
                                  "True", "False", "None", "print"}


class _Unknown(Exception):
    """A variable read before its type is known (during inference)."""


class Ty:
    __slots__ = ("k", "lo", "hi")

    def __init__(self, k, lo=None, hi=None):
        self.k, self.lo, self.hi = k, lo, hi

    def __eq__(self, o):
        return isinstance(o, Ty) and (self.k, self.lo, self.hi) == (o.k, o.lo, o.hi)

    def __repr__(self):
        return f"{self.k}[{self.lo},{self.hi}]" if self.k == "int" else self.k

    @property
    def num(self):
        return self.k in ("int", "float")


def tint(lo, hi):
    return Ty("int", lo, hi)


TF, TB = Ty("float"), Ty("bool")


def exact(lo, hi):
    return -EXACT <= lo and hi <= EXACT


def join(a, b, what):
    if a is None:
        return b
    if b is None:
        return a
    if a.k == "int" and b.k == "int":
        return tint(min(a.lo, b.lo), max(a.hi, b.hi))
    if (a.k == "bool") != (b.k == "bool"):
        raise Unsupported(f"{what} holds both a boolean and a number")
    return a if a.k == "bool" else TF


def flit(v):
    """A Python float literal for `v` (exact: repr round-trips)."""
    if v != v:
        raise Unsupported("NaN literal")
    if v in (INF, -INF):
        return "1e999" if v > 0 else "(-1e999)"
    r = repr(float(v))
    return f"({r})" if r.startswith("-") else r


class Binding:
    def __init__(self, name, kind, line):
        self.name, self.kind, self.line = name, kind, line
        self.py = None
        self.declared = kind in ("param", "var")
        self.seq = None          # for array parameters: {"elem", "repr", "ety"}
        self.mut = False
        self.length_read = False
        self.loop = None         # the canonical `for` node whose counter this is
        self.counter = None      # "inc" / "dec" for step counters
        self.resets = []         # integer literals a counter is set to
        self.writes = []         # nodes that write it (outside a canonical loop header)
        self.ty = None

    def __repr__(self):
        return f"<{self.kind} {self.name}>"


def names_in(node):
    """Every `name` node in an expression or statement tree."""
    out = []
    stack = [node]
    while stack:
        x = stack.pop()
        if isinstance(x, N):
            if x.t == "name":
                out.append(x)
            stack.extend(v for v in x.__dict__.values() if isinstance(v, (N, list, tuple)))
        elif isinstance(x, (list, tuple)):
            stack.extend(x)
    return out


class Front:
    def __init__(self, info, consts, module_names):
        self.info = info
        self.module_consts = consts      # name -> int | float
        self.module_names = set(module_names)
        self.used_consts = {}            # python name -> (js name, value)
        self.math = set()                # Math members used
        self.math_funcs = set()          # Math functions used (guarded per call)
        self.out = []                    # (indent, text, js line)
        self.loops = []                  # for `continue`: the update to run first, or None
        self.taken = set(RESERVED)
        self.bindings = []
        self.const_names = {}
        self.strict = False

    # ------------------------------------------------------------ helpers
    def fail(self, node, msg):
        raise Unsupported(f"line {node.line}: {msg}" if node is not None else msg)

    def pyname(self, name):
        base = re.sub(r"[^A-Za-z0-9_]", "_", name)
        if not base or base[0].isdigit() or base.startswith("_bfa") or base.startswith("bfa_"):
            base = "v_" + base
        cand, i = base, 2
        while cand in self.taken:
            cand, i = f"{base}_{i}", i + 1
        self.taken.add(cand)
        return cand

    # ------------------------------------------------------------ scopes
    def resolve(self, params, body):
        fscope = {}
        for n in params:
            b = Binding(n, "param", self.info["line"])
            fscope[n] = b
            self.bindings.append(b)
        for d in self.collect_var(body):
            for name, _init, line in d.decls:
                if name not in fscope:
                    b = Binding(name, "var", line)
                    fscope[name] = b
                    self.bindings.append(b)
        self.scopes = [fscope]
        self.block(body)

    def collect_var(self, stmts):
        out = []
        stack = list(stmts)
        while stack:
            s = stack.pop()
            if not isinstance(s, N):
                continue
            if s.t == "decl" and s.kind == "var":
                out.append(s)
            for k in ("body", "then", "other", "init"):
                v = getattr(s, k, None)
                if isinstance(v, list):
                    stack.extend(v)
                elif isinstance(v, N):
                    stack.append(v)
        return out

    def block(self, stmts):
        scope = {}
        for s in stmts:
            if s.t == "decl" and s.kind in ("let", "const"):
                for name, _init, line in s.decls:
                    if name in scope:
                        self.fail(s, f"`{name}` is declared twice")
                    b = Binding(name, s.kind, line)
                    scope[name] = b
                    self.bindings.append(b)
        self.scopes.append(scope)
        for s in stmts:
            self.stmt(s)
        self.scopes.pop()

    def lookup(self, node):
        for scope in reversed(self.scopes):
            if node.id in scope:
                b = scope[node.id]
                if not b.declared:
                    self.fail(node, f"`{node.id}` is used before its declaration (a ReferenceError in "
                                    "JavaScript)")
                return b
        return None

    def rexpr(self, e):
        for n in names_in(e):
            n.b = self.lookup(n)

    def stmt(self, s):
        t = s.t
        if t == "block":
            self.block(s.body)
        elif t == "decl":
            if s.kind in ("let", "const") and not any(s.decls[0][0] in sc for sc in self.scopes[-1:]):
                self.fail(s, f"a `{s.kind}` declaration must be inside a block")
            s.bs = []
            for name, init, _line in s.decls:
                if init is not None:
                    self.rexpr(init)
                elif s.kind == "const":
                    self.fail(s, "`const` without a value")
                b = self.scopes[-1].get(name) if s.kind != "var" else self.scopes[0][name]
                b.declared = True
                s.bs.append(b)
        elif t == "if":
            self.rexpr(s.test)
            for sub in (s.then, s.other):
                if sub is not None:
                    if sub.t == "decl" and sub.kind != "var":
                        self.fail(sub, f"a `{sub.kind}` declaration must be inside a block")
                    self.block([sub])
        elif t == "while":
            self.rexpr(s.test)
            self.block([s.body])
        elif t == "for":
            self.scopes.append({})
            if s.init is not None:
                if s.init.t == "decl" and s.init.kind != "var":
                    for name, _init, line in s.init.decls:
                        b = Binding(name, s.init.kind, line)
                        self.scopes[-1][name] = b
                        self.bindings.append(b)
                self.stmt(s.init)
            for e in (s.test, s.update):
                if e is not None:
                    self.rexpr(e)
            self.block([s.body])
            self.scopes.pop()
        elif t in ("return", "expr"):
            e = s.value if t == "return" else s.expr
            if e is not None:
                self.rexpr(e)
        elif t in ("break", "continue", "empty"):
            pass
        else:
            self.fail(s, f"unsupported statement `{t}`")

    # ------------------------------------------------------------ writes
    def writes(self, stmts):
        """Record each write to a variable; find canonical counting loops and step counters."""
        def target_of(e):
            return e.target if e.t in ("assign", "update") else None

        def walk(s, in_loop_header=None):
            t = s.t
            if t == "block":
                for x in s.body:
                    walk(x)
            elif t == "decl":
                for b, (_name, init, _line) in zip(s.bs, s.decls):
                    if b is in_loop_header:
                        continue
                    if init is None:
                        if s.kind == "let":
                            b.writes.append(("unset", s))
                    else:
                        b.writes.append(("init", init))
            elif t == "if":
                walk(s.then)
                if s.other is not None:
                    walk(s.other)
            elif t == "while":
                self.no_inner_writes(s.test)
                walk(s.body)
            elif t == "for":
                cb = self.canonical(s)
                if s.init is not None:
                    walk(s.init, cb)
                self.no_inner_writes(s.test)
                if s.update is not None and cb is None:
                    self.write_expr(s.update)
                walk(s.body)
            elif t == "expr":
                self.write_expr(s.expr)
            elif t == "return":
                if s.value is not None:
                    self.no_inner_writes(s.value)

        for s in stmts:
            walk(s)
        for b in self.bindings:
            if b.kind == "param" or b.loop is not None or not b.writes:
                continue
            kinds = set()
            for how, node in b.writes:
                if how == "init" or how == "=":
                    v = self.int_literal(node)
                    if v is None:
                        kinds.add("other")
                    else:
                        b.resets.append(v)
                elif how in ("inc", "dec"):
                    kinds.add(how)
                else:
                    kinds.add("other")
            if b.resets and kinds in ({"inc"}, {"dec"}):
                b.counter = kinds.pop()

    def no_inner_writes(self, e):
        stack = [e]
        while stack:
            x = stack.pop()
            if isinstance(x, N):
                if x.t in ("assign", "update"):
                    self.fail(x, "assignments inside expressions are not supported")
                stack.extend(v for v in x.__dict__.values() if isinstance(v, (N, list)))
            elif isinstance(x, list):
                stack.extend(x)

    def write_expr(self, e):
        if e.t == "assign":
            self.no_inner_writes(e.value)
            tgt = e.target
            if tgt.t == "paren":
                tgt = tgt.e
            if tgt.t == "name":
                b = tgt.b
                if b is None:
                    self.fail(e, f"assignment to `{tgt.id}`, which is not a local variable")
                if b.kind == "const":
                    self.fail(e, f"assignment to constant `{tgt.id}` (a TypeError in JavaScript)")
                step = self.int_literal(e.value)
                if e.op in ("+=", "-=") and step is not None and step > 0:
                    b.writes.append(("inc" if e.op == "+=" else "dec", e))
                else:
                    b.writes.append((e.op, e.value if e.op == "=" else e))
            elif tgt.t == "index":
                self.no_inner_writes(tgt.idx)
                self.elem_target(tgt).mut = True
            else:
                self.fail(e, "only variables and typed-array elements can be assigned")
        elif e.t == "update":
            tgt = e.target
            if tgt.t == "paren":
                tgt = tgt.e
            if tgt.t == "name":
                b = tgt.b
                if b is None:
                    self.fail(e, f"`{tgt.id}` is not a local variable")
                if b.kind == "const":
                    self.fail(e, f"assignment to constant `{tgt.id}` (a TypeError in JavaScript)")
                b.writes.append(("inc" if e.op == "++" else "dec", e))
            elif tgt.t == "index":
                self.no_inner_writes(tgt.idx)
                self.elem_target(tgt).mut = True
            else:
                self.fail(e, "only variables and typed-array elements can be updated")
        else:
            self.fail(e, "an expression statement must be an assignment, `++` or `--` (anything else "
                         "computes a value nobody uses)")

    def elem_target(self, tgt):
        obj = tgt.obj.e if tgt.obj.t == "paren" else tgt.obj
        b = obj.b if obj.t == "name" else None
        if b is None or b.seq is None:
            self.fail(tgt, "only elements of array parameters can be assigned")
        if b.seq["repr"] == "Array":
            self.fail(tgt, f"`{b.name}` is a plain Array: writing its elements is not supported (use a typed "
                           "array such as Float64Array)")
        return b

    @staticmethod
    def int_literal(e):
        while e.t == "paren":
            e = e.e
        neg = False
        if e.t == "unary" and e.op == "-":
            neg, e = True, e.e
        if e.t == "num" and isinstance(e.value, int) and e.value <= EXACT and not (neg and e.value == 0):
            return -e.value if neg else e.value
        if e.t == "num" and isinstance(e.value, float) and e.value.is_integer() and abs(e.value) <= EXACT \
                and not (neg and e.value == 0):
            return -int(e.value) if neg else int(e.value)
        return None

    def canonical(self, s):
        """`for (let i = S; i < B; i++)` with B loop-invariant and i written nowhere else: i's binding."""
        init, test, upd = s.init, s.test, s.update
        if init is None or init.t != "decl" or init.kind != "let" or len(init.decls) != 1 \
                or init.decls[0][1] is None or test is None or upd is None:
            return None
        b = init.bs[0]
        if not self.simple_int(init.decls[0][1]):
            return None
        if test.t != "binary" or test.op not in ("<", "<=", ">", ">=") or test.a.t != "name" or test.a.b is not b:
            return None
        if upd.t == "update" and upd.target.t == "name" and upd.target.b is b:
            step = 1 if upd.op == "++" else -1
        elif upd.t == "assign" and upd.op in ("+=", "-=") and upd.target.t == "name" and upd.target.b is b \
                and (self.int_literal(upd.value) or 0) > 0 and self.int_literal(upd.value) < (1 << 31):
            step = self.int_literal(upd.value) * (1 if upd.op == "+=" else -1)
        else:
            return None
        if (step > 0) != (test.op in ("<", "<=")):
            return None
        bound = test.b
        written = self.written_in(s.body)
        for x in names_in(bound):
            if x.b is b or (x.b is not None and x.b in written):
                return None
        if any(isinstance(x, N) and x.t in ("index", "call") for x in self.nodes(bound)):
            return None
        if b in written:
            return None
        b.loop = s
        s.canon = (b, step, test.op, bound)
        return b

    def simple_int(self, e):
        """An expression that is an integer whatever the types: literals, outer counters, lengths."""
        while e.t == "paren":
            e = e.e
        if self.int_literal(e) is not None:
            return True
        if e.t == "name":
            return e.b is not None and e.b.loop is not None
        if e.t == "member":
            o = e.obj.e if e.obj.t == "paren" else e.obj
            return e.prop == "length" and o.t == "name" and o.b is not None and o.b.seq is not None
        if e.t == "binary" and e.op in ("+", "-"):
            return self.simple_int(e.a) and self.simple_int(e.b)
        return False

    def nodes(self, e):
        out, stack = [], [e]
        while stack:
            x = stack.pop()
            if isinstance(x, N):
                out.append(x)
                stack.extend(v for v in x.__dict__.values() if isinstance(v, (N, list)))
            elif isinstance(x, list):
                stack.extend(x)
        return out

    def written_in(self, node):
        out = set()
        for x in self.nodes(node):
            if x.t in ("assign", "update"):
                tgt = x.target.e if x.target.t == "paren" else x.target
                if tgt.t == "name" and tgt.b is not None:
                    out.add(tgt.b)
            elif x.t == "decl":
                out.update(getattr(x, "bs", []))
        return out

    # ------------------------------------------------------------ expressions
    def ty_of(self, b, node):
        if b.ty is None:
            if self.strict:
                self.fail(node, f"cannot infer the type of `{b.name}`")
            raise _Unknown(b.name)
        return b.ty

    def read(self, node):
        b = node.b
        if b is None:
            return self.free(node)
        if b.seq is not None:
            self.fail(node, f"array `{b.name}` can only be indexed or have its `.length` read")
        ty = self.ty_of(b, node)
        if b.counter == "inc":
            return f"({b.py} if {b.py} <= {EXACT} else {FAIL})", ty
        if b.counter == "dec":
            return f"({b.py} if {b.py} >= {-EXACT} else {FAIL})", ty
        return b.py, ty

    def free(self, node):
        n = node.id
        if n == "Infinity":
            return "1e999", TF
        if n == "NaN":
            self.used_consts["bfa_k_NaN"] = ("NaN", float("nan"))
            return "bfa_k_NaN", TF
        if n in self.module_consts:
            v = self.module_consts[n]
            py = self.const_py(n)
            self.used_consts[py] = (n, v)
            if isinstance(v, int):
                return py, tint(v, v)
            return py, TF
        if n == "undefined":
            self.fail(node, "`undefined` is not supported in a kernel")
        if n in ("Math", "arguments", "this"):
            self.fail(node, f"`{n}` can only be used as Math.<name>(...)" if n == "Math"
                      else f"`{n}` is not supported in a kernel")
        self.fail(node, f"`{n}` is neither a parameter, a local variable nor a numeric module constant "
                        "(`const NAME = <number>` at the top level)")

    def const_py(self, n):
        if n not in self.const_names:
            self.const_names[n] = self.pyname(n)
        return self.const_names[n]

    def num_lit(self, v):
        if isinstance(v, int):
            if abs(v) <= EXACT:
                return str(v), tint(v, v)
            return flit(float(v)), TF
        if v.is_integer() and abs(v) <= EXACT:
            return str(int(v)), tint(int(v), int(v))
        return flit(v), TF

    def fl(self, text, ty):
        """`text` as a float expression."""
        if ty.k == "float":
            return text
        if ty.k == "int":
            if re.fullmatch(r"-?\d+", text):
                return flit(float(int(text)))
            return f"float({text})"
        raise Unsupported("a boolean used as a number")

    def to_i32(self, text, ty, node):
        if ty.k == "int":
            if I32[0] <= ty.lo and ty.hi <= I32[1]:
                return text, ty
            return f"_bfa_wrap32({text})", tint(*I32)
        if ty.k == "float":
            return f"_bfa_wrap32(_bfa_trunc({text}))", tint(*I32)
        self.fail(node, "a bitwise operator on a boolean")

    def to_u32(self, text, ty, node):
        if ty.k == "int":
            if 0 <= ty.lo and ty.hi <= U32[1]:
                return text, ty
            return f"_bfa_u32({text})", tint(*U32)
        if ty.k == "float":
            return f"_bfa_u32(_bfa_trunc({text}))", tint(*U32)
        self.fail(node, "a bitwise operator on a boolean")

    def cond(self, e):
        """A Python condition with JavaScript's truthiness."""
        while e.t == "paren":
            e = e.e
        if e.t == "logical" and e.op in ("&&", "||"):
            return f"({self.cond(e.a)} {'and' if e.op == '&&' else 'or'} {self.cond(e.b)})"
        if e.t == "unary" and e.op == "!":
            return f"(not {self.cond(e.e)})"
        text, ty = self.ex(e)
        if ty.k == "bool":
            return text
        if ty.k == "int":
            return f"({text} != 0)"
        return f"({text} != 0.0 and {text} == {text})"

    def ex(self, e):
        m = getattr(self, "e_" + e.t, None)
        if m is None:
            self.fail(e, f"`{e.t}` expressions are not supported")
        return m(e)

    def e_paren(self, e):
        return self.ex(e.e)

    def e_num(self, e):
        return self.num_lit(e.value)

    def e_bool(self, e):
        return ("True" if e.value else "False"), TB

    def e_name(self, e):
        return self.read(e)

    def e_assign(self, e):
        self.fail(e, "assignments inside expressions are not supported")

    def e_update(self, e):
        self.fail(e, "`++`/`--` inside expressions is not supported")

    def e_unary(self, e):
        op = e.op
        if op == "!":
            return f"(not {self.cond(e.e)})", TB
        inner = e.e
        while inner.t == "paren":
            inner = inner.e
        if op == "-" and inner.t == "num":
            v = inner.value
            if v == 0:
                return "(-0.0)", TF
            return self.num_lit(-v)
        a, ta = self.ex(e.e)
        if not ta.num:
            self.fail(e, f"unary `{op}` on a boolean")
        if op == "+":
            return a, ta
        if op == "-":
            if ta.k == "int" and (ta.lo > 0 or ta.hi < 0):
                return f"(-{a})", tint(-ta.hi, -ta.lo)
            return f"(-{self.fl(a, ta)})", TF
        if op == "~":
            a, _ = self.to_i32(a, ta, e)
            return f"(~{a})", tint(*I32)
        self.fail(e, f"unary `{op}` is not supported")

    def e_logical(self, e):
        if e.op == "??":
            self.fail(e, "`??` is not supported")
        a, ta = self.ex(e.a)
        b, tb = self.ex(e.b)
        if ta.k != "bool" or tb.k != "bool":
            self.fail(e, f"`{e.op}` on numbers yields one of its operands, not a boolean: only supported in "
                         "conditions")
        return f"({a} {'and' if e.op == '&&' else 'or'} {b})", TB

    def e_cond(self, e):
        c = self.cond(e.test)
        a, ta = self.ex(e.a)
        b, tb = self.ex(e.b)
        if ta.k == "bool" or tb.k == "bool":
            if ta.k != tb.k:
                self.fail(e, "`?:` mixing a boolean and a number")
            return f"({a} if {c} else {b})", TB
        if ta.k == "int" and tb.k == "int":
            return f"({a} if {c} else {b})", tint(min(ta.lo, tb.lo), max(ta.hi, tb.hi))
        return f"({self.fl(a, ta)} if {c} else {self.fl(b, tb)})", TF

    def e_binary(self, e):
        op = e.op
        if op in ("instanceof", "in"):
            self.fail(e, f"`{op}` is not supported")
        if op == "**":
            self.fail(e, "`**`: V8's power function is not bit-identical to the C library's pow")
        a, ta = self.ex(e.a)
        b, tb = self.ex(e.b)
        if op in ("===", "!==", "==", "!="):
            if ta.num != tb.num:
                self.fail(e, f"`{op}` between a boolean and a number")
            return f"({a} {'==' if op in ('===', '==') else '!='} {b})", TB
        if not ta.num or not tb.num:
            self.fail(e, f"`{op}` on a boolean (JavaScript converts it to 0 or 1; write that explicitly)")
        if op in ("<", "<=", ">", ">="):
            return f"({a} {op} {b})", TB
        if op in ("+", "-", "*"):
            if ta.k == "int" and tb.k == "int":
                if op == "+":
                    lo, hi = ta.lo + tb.lo, ta.hi + tb.hi
                    ok = True
                elif op == "-":
                    lo, hi = ta.lo - tb.hi, ta.hi - tb.lo
                    ok = True
                else:
                    cs = [x * y for x in (ta.lo, ta.hi) for y in (tb.lo, tb.hi)]
                    lo, hi = min(cs), max(cs)
                    # 0 * negative is -0 in JavaScript
                    ok = not ((ta.lo <= 0 <= ta.hi and tb.lo < 0) or (tb.lo <= 0 <= tb.hi and ta.lo < 0))
                if ok and exact(lo, hi):
                    return f"({a} {op} {b})", tint(lo, hi)
            return f"({self.fl(a, ta)} {op} {self.fl(b, tb)})", TF
        if op == "/":
            return f"_bfa_fdiv({a}, {b})", TF
        if op == "%":
            if ta.k == "int" and tb.k == "int" and ta.lo >= 0 and tb.lo >= 1:
                return f"({a} % {b})", tint(0, min(ta.hi, tb.hi - 1))
            return f"_bfa_cfmod({a}, {b})", TF
        if op in ("&", "|", "^"):
            a, ta = self.to_i32(a, ta, e)
            b, tb = self.to_i32(b, tb, e)
            if op == "&" and (ta.lo >= 0 or tb.lo >= 0):
                hi = min(x.hi for x in (ta, tb) if x.lo >= 0)
                return f"({a} & {b})", tint(0, hi)
            if ta.lo >= 0 and tb.lo >= 0:
                return f"({a} {op} {b})", tint(0, (1 << max(ta.hi, tb.hi).bit_length()) - 1)
            return f"({a} {op} {b})", tint(*I32)
        if op in ("<<", ">>", ">>>"):
            k = self.int_literal(e.b)
            if k is not None:
                k &= 31
                count = str(k)
            else:
                c, _ = self.to_i32(b, tb, e)
                count = f"({c} & 31)"
            if op == ">>>":
                u, tu = self.to_u32(a, ta, e)
                if k == 0:
                    return u, tu
                return f"({u} >> {count})", tint(0, tu.hi >> (k or 0))
            a, ta = self.to_i32(a, ta, e)
            if op == ">>":
                if k == 0:
                    return a, ta
                if ta.lo >= 0:
                    return f"({a} >> {count})", tint(0, ta.hi >> (k or 0))
                return f"({a} >> {count})", tint(*I32)
            if k == 0:
                return a, ta
            return f"_bfa_wrap32({a} << {count})", tint(*I32)
        self.fail(e, f"operator `{op}` is not supported")

    def e_member(self, e):
        obj = e.obj.e if e.obj.t == "paren" else e.obj
        if obj.t == "name" and obj.b is None and obj.id == "Math":
            if e.prop in MATH_CONSTS:
                self.math.add(e.prop)
                return flit(MATH_CONSTS[e.prop]), TF
            self.fail(e, f"`Math.{e.prop}` is not supported here")
        if obj.t == "name" and obj.b is not None and obj.b.seq is not None and e.prop == "length":
            obj.b.length_read = True
            return f"len({obj.b.py})", tint(*LEN)
        self.fail(e, f"property `.{e.prop}` is not supported (only `array.length` and Math constants)")

    def seq_of(self, obj, node):
        obj = obj.e if obj.t == "paren" else obj
        if obj.t != "name" or obj.b is None or obj.b.seq is None:
            self.fail(node, "only array parameters can be indexed")
        return obj.b

    def index_text(self, b, idx):
        i, ti = self.ex(idx)
        if ti.k == "int":
            if ti.lo >= 0:
                return f"{b.py}[{i}]"
            return f"{b.py}[_bfa_ix({i})]"
        if ti.k == "float":
            return f"{b.py}[_bfa_ix(_bfa_trunc({i}) if _bfa_ffloor({i}) == {i} else -1)]"
        self.fail(idx, "a boolean index")

    def e_index(self, e):
        b = self.seq_of(e.obj, e)
        return self.index_text(b, e.idx), b.seq["ety"]

    def e_call(self, e):
        c = e.callee.e if e.callee.t == "paren" else e.callee
        if not (c.t == "member" and c.obj.t == "name" and c.obj.b is None and c.obj.id == "Math"):
            self.fail(e, "only Math functions can be called in a kernel")
        name = c.prop
        if name in MATH_DECLINED:
            self.fail(e, MATH_DECLINED[name])
        if name not in MATH_FUNCS:
            self.fail(e, f"Math.{name} is not supported (V8 has its own implementation; no bit-exact "
                         "counterpart)")
        self.math.add(name)
        self.math_funcs.add(name)
        args = [self.ex(a) for a in e.args]
        if any(not t.num for _, t in args):
            self.fail(e, f"Math.{name} of a boolean")
        if name in ("min", "max"):
            if not args:
                self.fail(e, f"Math.{name}() without arguments")
            if any(t.k != "int" for _, t in args):
                self.fail(e, f"Math.{name} of non-integers (its NaN and -0 rules differ from a plain comparison)")
            lo = (min if name == "min" else max)(t.lo for _, t in args)
            hi = (min if name == "min" else max)(t.hi for _, t in args)
            if len(args) == 1:
                return args[0]
            return f"{name}({', '.join(a for a, _ in args)})", tint(lo, hi)
        if name == "imul":
            if len(args) != 2:
                self.fail(e, "Math.imul takes two arguments")
            a, _ = self.to_i32(*args[0], e)
            b, _ = self.to_i32(*args[1], e)
            return f"_bfa_wrap32({a} * {b})", tint(*I32)
        if len(args) != 1:
            self.fail(e, f"Math.{name} with {len(args)} arguments is not supported")
        a, ta = args[0]
        if name == "abs":
            if ta.k == "int":
                if ta.lo >= 0:
                    return a, ta
                if ta.hi <= 0:
                    return f"(-{a})", tint(-ta.hi, -ta.lo)
                return f"abs({a})", tint(0, max(-ta.lo, ta.hi))
            return f"abs({a})", TF
        if name == "sqrt":
            return f"math.sqrt({self.fl(a, ta)})", TF
        if ta.k == "int":
            return a, ta     # floor/ceil/trunc of an integer
        return f"_bfa_f{name}({a})", TF

    # ------------------------------------------------------------ statements
    def emit(self, ind, text, line):
        self.out.append((ind, text, line))

    def assign_text(self, b, text, ty, node):
        """`b = value` converted to b's type."""
        if b.ty is None:
            self.ty_of(b, node)
        if b.ty.k == "bool":
            if ty.k != "bool":
                self.fail(node, f"`{b.name}` holds both a boolean and a number")
            return text
        if ty.k == "bool":
            self.fail(node, f"`{b.name}` holds both a boolean and a number")
        if b.ty.k == "float":
            return self.fl(text, ty)
        if ty.k != "int":
            self.fail(node, f"internal: `{b.name}` typed int, assigned a float")
        return text

    def note(self, b, ty, node):
        """Inference: b may hold a value of type ty."""
        if b.kind == "param" or b.loop is not None or b.counter:
            if b.kind == "param" and b.ty is not None and ty is not None and (ty.k == "bool") != (b.ty.k == "bool"):
                self.fail(node, f"`{b.name}` holds both a boolean and a number")
            return
        self.seen[b] = join(self.seen.get(b), ty, f"`{b.name}`")

    def value(self, e):
        """(text, type) or, while inferring, None when unknown."""
        if self.strict:
            return self.ex(e)
        try:
            return self.ex(e)
        except (_Unknown, Unsupported):
            return None, None

    def store(self, tgt, e, ind, line):
        b = self.elem_target(tgt)
        r = self.value(e)
        if r[1] is None:
            return
        text, ty = r
        rep = b.seq["repr"]
        if ty.k == "bool":
            self.fail(e, "storing a boolean into a typed array")
        if rep == "Float64Array":
            v = self.fl(text, ty)
        elif rep == "Int32Array":
            v, _ = self.to_i32(text, ty, e)
        else:  # Uint8Array: ToUint8
            if ty.k == "int" and 0 <= ty.lo and ty.hi <= 255:
                v = text
            elif ty.k == "int":
                v = f"({text} & 255)"
            else:
                v = f"(_bfa_trunc({text}) & 255)"
        if self.strict:
            self.emit(ind, f"{self.index_text(b, tgt.idx)} = {v}", line)

    def set_var(self, b, e, ind, line, node):
        r = self.value(e)
        if r[1] is None:
            return
        text, ty = r
        if not self.strict:
            self.note(b, ty, node)
            return
        self.emit(ind, f"{b.py} = {self.assign_text(b, text, ty, node)}", line)

    def compound(self, s, e, ind):
        """`x op= v` / `x++`: the target, and the value it gets as a binary node."""
        if e.t == "update":
            op = "+" if e.op == "++" else "-"
            value = N("binary", e.line, op=op, a=e.target, b=N("num", e.line, value=1, text="1"))
        elif e.op == "=":
            value = e.value
        else:
            op = e.op[:-1]
            if op in ("&&", "||", "??"):
                self.fail(e, f"`{e.op}` is not supported")
            value = N("binary", e.line, op=op, a=e.target, b=e.value)
        tgt = e.target.e if e.target.t == "paren" else e.target
        return tgt, value

    def statements(self, stmts, ind):
        start = len(self.out)
        for s in stmts:
            self.statement(s, ind)
        return len(self.out) > start

    def body(self, s, ind):
        start = len(self.out)
        self.statement(s, ind)
        if len(self.out) == start and self.strict:
            self.emit(ind, "pass", s.line)

    def statement(self, s, ind):
        t = s.t
        ln = s.line
        if t == "block":
            self.statements(s.body, ind)
        elif t == "empty":
            pass
        elif t == "decl":
            for b, (_name, init, line) in zip(s.bs, s.decls):
                if init is None:
                    if s.kind == "let" and self.strict:
                        self.emit(ind, f"_bfa_unset({b.py})", line)
                    continue
                if b.loop is not None and getattr(b.loop, "canon", None) and b.loop.init is s:
                    continue
                self.set_var(b, init, ind, line, s)
        elif t == "expr":
            e = s.expr
            tgt, value = self.compound(s, e, ind)
            if tgt.t == "index":
                self.store(tgt, value, ind, ln)
                return
            b = tgt.b
            step = None
            if b.counter and e.t == "update":
                step = 1
            elif b.counter and e.t == "assign" and e.op in ("+=", "-="):
                step = self.int_literal(e.value)
            if step is not None:
                if self.strict:
                    pyop = "+=" if (e.t == "update" and e.op == "++") or (e.t == "assign" and e.op == "+=") \
                        else "-="
                    self.emit(ind, f"{b.py} {pyop} {step}", ln)
                return
            if b.counter and self.int_literal(value) is not None:
                if self.strict:
                    self.emit(ind, f"{b.py} = {self.int_literal(value)}", ln)
                return
            self.set_var(b, value, ind, ln, s)
        elif t == "if":
            c = self.cond_value(s.test)
            if self.strict:
                self.emit(ind, f"if {c}:", ln)
            self.body(s.then, ind + 1)
            if s.other is not None:
                if self.strict:
                    self.emit(ind, "else:", s.other.line)
                self.body(s.other, ind + 1)
        elif t == "while":
            c = self.cond_value(s.test)
            if self.strict:
                self.emit(ind, f"while {c}:", ln)
            self.loops.append(None)
            self.body(s.body, ind + 1)
            self.loops.pop()
        elif t == "for":
            self.for_stmt(s, ind)
        elif t == "break":
            if self.strict:
                self.emit(ind, "break", ln)
        elif t == "continue":
            upd = self.loops[-1] if self.loops else None
            if upd is not None:
                self.statement(N("expr", ln, expr=upd), ind)
            if self.strict:
                self.emit(ind, "continue", ln)
        elif t == "return":
            self.return_stmt(s, ind)
        else:
            self.fail(s, f"unsupported statement `{t}`")

    def cond_value(self, e):
        if self.strict:
            return self.cond(e)
        try:
            return self.cond(e)
        except (_Unknown, Unsupported):
            return None

    def for_stmt(self, s, ind):
        ln = s.line
        canon = getattr(s, "canon", None)
        if canon:
            b, step, op, bound = canon
            init = s.init.decls[0][1]
            r0 = self.value(init)
            r1 = self.value(bound)
            if r0[1] is not None and r1[1] is not None:
                (st, ts), (bt, tb) = r0, r1
                if ts.k != "int" or not tb.num:
                    if self.strict:
                        self.fail(s, "the loop counter must start at an integer and be compared with a number")
                    return
                if tb.k == "int":
                    stop = {"<": bt, "<=": f"({bt} + 1)", ">": bt, ">=": f"({bt} - 1)"}[op]
                    lo, hi = (ts.lo, max(ts.hi, tb.hi)) if step > 0 else (min(ts.lo, tb.lo), ts.hi)
                else:
                    rnd = {"<": "_bfa_fceil", "<=": "_bfa_ffloor", ">": "_bfa_ffloor", ">=": "_bfa_fceil"}[op]
                    adj = {"<": "", "<=": " + 1", ">": "", ">=": " - 1"}[op]
                    stop = (f"(_bfa_trunc({rnd}({bt})){adj} if ({bt} >= {-float(SAFE52)} and {bt} <= "
                            f"{float(SAFE52)}) else {FAIL})")
                    lo, hi = (ts.lo, max(ts.hi, SAFE52 + 1)) if step > 0 else (min(ts.lo, -SAFE52 - 1), ts.hi)
                if not exact(lo, hi):
                    if self.strict:
                        self.fail(s, "the loop counter's range is too wide to stay an exact integer")
                    return
                if not self.strict:
                    self.seen[b] = join(self.seen.get(b), tint(lo, hi), b.name)
                else:
                    args = f"{st}, {stop}" + (f", {step}" if step != 1 else "")
                    self.emit(ind, f"for {b.py} in range({args}):", ln)
            self.loops.append(None)
            self.body(s.body, ind + 1)
            self.loops.pop()
            return
        if s.init is not None:
            self.statement(s.init, ind)
        c = self.cond_value(s.test) if s.test is not None else "True"
        if self.strict:
            self.emit(ind, f"while {c}:", ln)
        self.loops.append(s.update)
        start = len(self.out)
        self.statement(s.body, ind + 1)
        self.loops.pop()
        if s.update is not None:
            self.statement(N("expr", ln, expr=s.update), ind + 1)
        if self.strict and len(self.out) == start:
            self.emit(ind + 1, "pass", ln)

    def return_stmt(self, s, ind):
        ln = s.line
        if self.ret == "void":
            if s.value is not None:
                self.fail(s, "`return <value>` in a function without `@returns`")
            if self.strict:
                self.emit(ind, "return", ln)
            return
        if s.value is None:
            self.fail(s, "`return;` returns undefined, not the declared type")
        r = self.value(s.value)
        if not self.strict or r[1] is None:
            return
        text, ty = r
        if self.ret == "bool":
            if ty.k != "bool":
                self.fail(s, "returns a number where `@returns {boolean}` is declared")
            self.emit(ind, f"return {text}", ln)
        else:
            if ty.k == "bool":
                self.fail(s, "returns a boolean where `@returns {number}` is declared")
            self.emit(ind, f"return {self.fl(text, ty)}", ln)

    # ------------------------------------------------------------ inference
    def infer(self, body):
        for b in self.bindings:
            if b.counter == "inc":
                b.ty = tint(min(b.resets), EXACT)
            elif b.counter == "dec":
                b.ty = tint(-EXACT, max(b.resets))
        rounds = 0
        while True:
            rounds += 1
            self.seen = {}
            self.strict = False
            self.statements(body, 1)
            self.out = []
            changed = False
            for b, ty in self.seen.items():
                if ty is None:
                    continue
                old = b.ty
                new = join(old, ty, f"`{b.name}`")
                if new.k == "int" and old is not None and old.k == "int" and rounds > 3:
                    # still growing: widen the side that moves
                    lo = -INF if new.lo < old.lo else new.lo
                    hi = INF if new.hi > old.hi else new.hi
                    new = tint(lo, hi)
                if new.k == "int" and not exact(new.lo, new.hi):
                    new = TF
                if new != old:
                    b.ty = new
                    changed = True
            if not changed:
                break
            if rounds > 60:
                raise Unsupported("type inference did not settle")


def module_consts(scan):
    """{name: value} for top-level `const NAME = <number literal>` declared once."""
    out = {}
    for name, inits in scan["consts"].items():
        if len(inits) != 1 or scan["declared"].count(name) != 1:
            continue
        toks = [t for t in inits[0]]
        neg = False
        if toks and toks[0].value == "-":
            neg, toks = True, toks[1:]
        if len(toks) == 1 and toks[0].kind == "num":
            try:
                v = number_value(toks[0].value)
            except Unsupported:
                continue
            if neg:
                v = -v if v != 0 else -0.0
            if isinstance(v, int) and abs(v) > EXACT:
                v = float(v)
            if isinstance(v, float) and v.is_integer() and abs(v) <= EXACT and not (v == 0 and math.copysign(1, v) < 0):
                v = int(v)
            out[name] = v
    return out


def param_type(name, text, line):
    if text is None:
        raise Unsupported(f"line {line}: parameter `{name}` has no JSDoc type (`@param {{number}} {name}`)")
    t = re.sub(r"\s+", "", text)
    if t in SCALARS:
        return SCALARS[t][0], SCALARS[t][1]
    if t in ARRAYS:
        return f"slice<{ARRAYS[t]}>", t
    if PLAIN_ARRAY.match(t):
        return "slice<f64>", "Array"
    raise Unsupported(f"line {line}: parameter `{name}` has type `{text}`; supported: number, boolean, "
                      "Float64Array, Int32Array, Uint8Array, number[]")


def translate(info, scan, export_name):
    """(python source, contract pieces) for one function found by scan_module."""
    if info["async"] or info["generator"]:
        raise Unsupported(f"line {info['line']}: async functions and generators are not supported")
    names, body = parse_function(info)
    ptypes, rtext = jsdoc_types(info["doc"])
    if not info["doc"]:
        raise Unsupported(f"line {info['line']}: no JSDoc comment with the parameter types (`/** @param "
                          "{number} x ... @returns {number} */`)")
    shadowed = {"Math", "Infinity", "NaN", "undefined"} & set(scan["declared"])
    if shadowed:
        raise Unsupported(f"the module declares {', '.join(sorted(shadowed))}, which kernels rely on")
    consts = module_consts(scan)
    fr = Front(info, consts, scan["declared"])
    if len(set(names)) != len(names):
        raise Unsupported(f"line {info['line']}: duplicate parameter names")
    params = []
    reprs = {}
    for n in names:
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", n) or n in RESERVED or n.startswith("bfa_"):
            raise Unsupported(f"line {info['line']}: parameter name `{n}` is reserved in the lowering (rename it)")
        t, rep = param_type(n, ptypes.get(n), info["line"])
        params.append({"name": n, "type": t})
        reprs[n] = rep
        fr.taken.add(n)
    rt = None if rtext is None else re.sub(r"\s+", "", rtext)
    if rt in VOID:
        fr.ret = "void"
    elif rt == "number":
        fr.ret = "f64"
    elif rt == "boolean":
        fr.ret = "bool"
    else:
        raise Unsupported(f"line {info['line']}: return type `{rtext}`; supported: number, boolean, void")
    fr.resolve(names, body)
    by_name = {b.name: b for b in fr.bindings if b.kind == "param"}
    for p in params:
        b = by_name[p["name"]]
        b.py = p["name"]
        if p["type"].startswith("slice<"):
            elem = p["type"][6:-1]
            ety = {"f64": TF, "i32": tint(*I32), "u8": tint(0, 255)}[elem]
            b.seq = {"elem": elem, "repr": reprs[p["name"]], "ety": ety}
        else:
            b.ty = TF if p["type"] == "f64" else TB
    for b in fr.bindings:
        if b.py is None:
            b.py = fr.pyname(b.name)
    fr.writes(body)
    for b in fr.bindings:
        if b.kind == "param" and b.seq is not None and b.writes:
            raise Unsupported(f"array parameter `{b.name}` is reassigned")
    fr.infer(body)
    fr.strict = True
    fr.out = []
    fr.statements(body, 1)
    for p in params:
        b = by_name[p["name"]]
        if b.seq is not None and b.mut:
            p["type"] = "mut_" + p["type"]
    lines = [f"def {re.sub(r'[^A-Za-z0-9_]', '_', export_name)}({', '.join(names)}):"]
    line_map = {1: info["line"]}
    for ind, text, ln in fr.out:
        lines.append("    " * ind + text)
        if ln:
            line_map[len(lines)] = ln
    if len(lines) == 1:
        lines.append("    pass")
    py = "\n".join(lines) + "\n"
    consts_json = {}
    for py_name, (_js, v) in fr.used_consts.items():
        consts_json[py_name] = {"float": float(v).hex()} if isinstance(v, float) else v
    length_read = sorted(b.name for b in fr.bindings if b.kind == "param" and b.length_read)
    return {
        "py": py,
        "params": params,
        "returns": fr.ret,
        "consts": consts_json,
        "const_names": {k: v[0] for k, v in sorted(fr.used_consts.items())},
        "math": sorted(fr.math),
        "guards": sorted(fr.math_funcs),
        "reprs": reprs,
        "length_read": length_read,
        "line_map": line_map,
    }
