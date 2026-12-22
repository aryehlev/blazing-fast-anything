"""Go front-end: a Go function (its typed syntax tree, from goparse.go) to the
annotated Python that BFA's lowering reads, keeping Go's semantics.

Types are Go's own, read with go/types: int and int64 are `i64`, int32 is
`i32`, float64 `f64`, bool, and []float64, []int, []int64, []int32, []byte
and string are slices (mutable when the function assigns elements; Go
slices share their backing array, so writes are visible to the caller).

How Go differs from Python where it matters, and what the translation does:

* int arithmetic wraps (two's complement). An expression that mixes bits
  (`*`, `<<`, `&`, `|`, `^`, `&^`, unary `^`) is wrapped as a whole
  (`_bfa_wrap64`); `+` and `-` alone are checked, so an overflow returns
  BFA_FALLBACK and the original Go wraps. Both are exact, and the checked
  form keeps counters and indices visible to the lowering's analyses (loop
  bounds, vector loops). int32 wraps at every operation (`_bfa_wrap32`).
* `/` and `%` truncate (`_bfa_tdiv`, `_bfa_tmod`); a zero divisor panics in
  Go, so the kernel falls back. MinInt64 / -1 wraps in Go: the kernel
  falls back there too.
* float64 `/` is IEEE (x/0 is ±Inf or NaN): `_bfa_fdiv`. On arm64, and on
  amd64 with GOAMD64=v3 or later (since Go 1.25), the Go compiler fuses
  `x*y + z` into one FMA instruction (one rounding), also when the product
  went through a variable or a slice element first; a function where a
  product flows into an addition is not lowered there.
* An index outside the slice panics: `xs[_bfa_ix(i)]` falls back; a loop
  counter known to lie in range indexes directly.
* Shifts: `x << k` wraps (constant k) or falls back when bits are lost; a
  negative count panics (fallback); `>>` is arithmetic and saturates.
* float64 -> int truncates; NaN, Inf and out-of-range values are
  implementation-defined in Go, so the kernel falls back for them.
* Loops: `for i := range xs`, `for i, x := range xs`, `for _, x := range xs`,
  `for i := range n`, three-clause loops (counting loops become ranges,
  others `while` loops with the post statement repeated before `continue`),
  `for cond`, `for`. switch without fallthrough. Variables are block
  scoped in Go: each gets its own Python name.
* Calls: len, min/max of ints, math.Abs, math.Sqrt, math.IsNaN, math.IsInf,
  math.Inf, conversions between int types and float64, panic.

Anything else is declined with a reason (the line is the Go source's).
"""

import keyword
import math
import re

RESERVED = set(keyword.kwlist) | {"len", "range", "abs", "min", "max", "int", "float", "bool", "sum", "math",
                                  "True", "False", "None", "print"}
INT64 = ("int", "int64")
INT32 = ("int32",)
INTS = INT64 + INT32
SCALAR = {"int": "i64", "int64": "i64", "int32": "i32", "float64": "f64", "bool": "bool"}
SLICE = {"[]float64": "f64", "[]int": "i64", "[]int64": "i64", "[]int32": "i32", "[]byte": "u8", "[]uint8": "u8",
         "string": "u8"}
MIXING = {"*", "<<", "&", "|", "^", "&^"}
CMP = {"==", "!=", "<", "<=", ">", ">="}
INT64_MIN, INT64_MAX = -(1 << 63), (1 << 63) - 1


class Unsupported(Exception):
    pass


def contract_type(go_type, what):
    if go_type in SCALAR:
        return SCALAR[go_type]
    if go_type in SLICE:
        return f"slice<{SLICE[go_type]}>"
    raise Unsupported(f"{what} has type {go_type}: supported are int, int64, int32, float64, bool, []float64, "
                      "[]int, []int64, []int32, []byte and string")


def elem_type(go_type):
    """The Go type of an element of a slice or string type."""
    return {"[]float64": "float64", "[]int": "int", "[]int64": "int64", "[]int32": "int32", "[]byte": "byte",
            "[]uint8": "byte", "string": "byte"}[go_type]


def walk(n):
    """Every node (dict) below n, n included."""
    stack = [n]
    while stack:
        x = stack.pop()
        if isinstance(x, dict):
            yield x
            stack.extend(v for v in x.values() if isinstance(v, (dict, list)))
        elif isinstance(x, list):
            stack.extend(x)


def unparen(e):
    while e and e.get("k") == "ParenExpr":
        e = e["x"]
    return e


def is_var(e, ident=None):
    e = unparen(e)
    if not e or e.get("k") != "Ident" or (e.get("obj") or {}).get("kind") != "var":
        return False
    return ident is None or e["obj"].get("id") == ident


def assigned_ids(stmts):
    """Ids of variables assigned (=, :=, op=, ++, range targets) anywhere in stmts."""
    out = set()
    for n in walk(stmts):
        k = n.get("k")
        targets = []
        if k == "AssignStmt":
            targets = n["lhs"]
        elif k == "IncDecStmt":
            targets = [n["x"]]
        elif k == "RangeStmt":
            targets = [n.get("key"), n.get("value")]
        elif k == "UnaryExpr" and n.get("op") == "&":
            targets = [n["x"]]
        for t in targets:
            t = unparen(t)
            if t and t.get("k") == "Ident" and (t.get("obj") or {}).get("id"):
                out.add(t["obj"]["id"])
    return out


def stores_elements(stmts):
    """Does anything in stmts assign an element (xs[i] = , op=, ++, a range target)?"""
    for n in walk(stmts):
        k = n.get("k")
        targets = n["lhs"] if k == "AssignStmt" else [n["x"]] if k == "IncDecStmt" \
            else [n.get("key"), n.get("value")] if k == "RangeStmt" else []
        if any((unparen(t) or {}).get("k") == "IndexExpr" for t in targets):
            return True
    return False


class Translator:
    def __init__(self, fn, gotypes):
        self.fn = fn
        self.out = []            # (indent, text, go line)
        self.names = {}          # var id -> python name
        self.used = set()
        self.params = {}         # go name -> go type
        self.param_ids = {}      # var id -> go name
        self.mutated = set()
        self.counter = 0
        self.loops = []          # [(post lines or None, is_switch)]
        self.nonneg = set()      # var ids of loop counters known to be >= 0
        self.fusable = []        # lines where a float product flows into + or -
        self.gotypes = gotypes

    def fail(self, node, msg):
        line = node.get("l") if isinstance(node, dict) else None
        raise Unsupported(f"line {line}: {msg}" if line else msg)

    def emit(self, ind, text, line):
        self.out.append((ind, text, line))

    # -- names
    def pyname(self, ident_node):
        o = ident_node["obj"]
        vid = o.get("id")
        if vid in self.names:
            return self.names[vid]
        if o.get("global"):
            self.fail(ident_node, f"`{ident_node['name']}` is a package-level variable: state outside the function")
        self.fail(ident_node, f"`{ident_node['name']}` is not a local variable of the function")

    def declare(self, ident_node):
        """A new local (`:=`, `var`, range): its own Python name."""
        o = ident_node.get("obj") or {}
        vid = o.get("id")
        if not vid:
            self.fail(ident_node, "unexpected declaration")
        if vid in self.names:
            return self.names[vid]
        t = o.get("type") or ident_node.get("t")
        if t not in SCALAR and t not in ("byte", "uint8"):
            self.fail(ident_node, f"local `{ident_node['name']}` has type {t}: locals must be int, int64, int32, "
                                  "float64, bool or byte")
        self.gotypes[vid] = t
        base = ident_node["name"]
        name = base if base not in RESERVED and not base.startswith("_bfa") and base != "_" else base + "_v"
        while name in self.used:
            self.counter += 1
            name = f"{base}_{self.counter}"
        self.used.add(name)
        self.names[vid] = name
        return name

    def fresh(self, base):
        self.counter += 1
        name = f"{base}__{self.counter}"
        self.used.add(name)
        return name

    # -- types
    def gotype(self, e):
        t = e.get("t") or (e.get("obj") or {}).get("type")
        if not t:
            self.fail(e, "an expression without a type")
        return "byte" if t == "uint8" else t

    # -- expressions: (python source, go type)
    def const(self, e):
        c = e["c"]
        t = self.gotype(e)
        if c["kind"] == "bool":
            return ("True" if c["v"] else "False"), "bool"
        if c["kind"] == "int" and (t in INTS or t == "byte"):
            v = int(c["v"])
            return (str(v) if v >= 0 else f"({v})"), t
        if c["kind"] in ("int", "float") and t == "float64":
            v = float.fromhex(c["v"]) if c["kind"] == "float" else float(int(c["v"]))
            return (repr(v) if v >= 0 or math.isnan(v) else f"({v!r})"), t
        self.fail(e, f"constant of type {t}")

    def ex(self, e, wrap=False):
        """Python source for expression e; `wrap`: inside a _bfa_wrap64 tree."""
        if e is None:
            self.fail({}, "missing expression")
        if "c" in e:
            return self.const(e)
        k = e["k"]
        if k == "ParenExpr":
            s, t = self.ex(e["x"], wrap)
            return f"({s})", t
        if k == "Ident":
            o = e.get("obj") or {}
            if o.get("kind") == "var":
                t = self.gotype(e)
                if t == "uint8":
                    t = "byte"
                if t not in SCALAR and t != "byte":
                    self.fail(e, f"`{e['name']}` ({t}) can only be indexed, ranged over or passed to len")
                return self.pyname(e), t
            if o.get("kind") == "nil":
                self.fail(e, "nil")
            self.fail(e, f"`{e['name']}` is not supported in a kernel")
        if k == "BinaryExpr":
            return self.binary(e, wrap)
        if k == "UnaryExpr":
            return self.unary(e, wrap)
        if k == "IndexExpr":
            return self.index_expr(e)
        if k == "CallExpr":
            return self.call(e)
        if k == "SelectorExpr":
            self.fail(e, f"`{e.get('sel')}` is not supported (package-level state or a non-constant selector)")
        self.fail(e, f"`{k}` is not supported in a kernel")

    def mixing_tree(self, e):
        """An int64 arithmetic tree with an operation that mixes bits: wrap it whole."""
        e = unparen(e)
        if not e or "c" in e or e.get("t") not in INT64:
            return False
        if e["k"] == "BinaryExpr" and e["op"] in MIXING:
            return True
        if e["k"] == "UnaryExpr" and e["op"] == "^":
            return True
        if e["k"] == "BinaryExpr" and e["op"] in ("+", "-"):
            return self.mixing_tree(e["x"]) or self.mixing_tree(e["y"])
        if e["k"] == "UnaryExpr" and e["op"] in ("-", "+"):
            return self.mixing_tree(e["x"])
        return False

    def binary(self, e, wrap):
        op = e["op"]
        tx, ty = self.gotype(e["x"]), self.gotype(e["y"])
        t = self.gotype(e)
        if op in ("&&", "||"):
            a, _ = self.ex(e["x"])
            b, _ = self.ex(e["y"])
            return f"({a} {'and' if op == '&&' else 'or'} {b})", "bool"
        if op in CMP:
            if tx not in SCALAR and tx != "byte" or ty not in SCALAR and ty != "byte":
                self.fail(e, f"comparison of {tx} and {ty}")
            a, _ = self.ex(e["x"])
            b, _ = self.ex(e["y"])
            return f"({a} {op} {b})", "bool"
        if t == "float64":
            a, _ = self.ex(e["x"])
            b, _ = self.ex(e["y"])
            if op in ("+", "-"):
                for side in (e["x"], e["y"]):
                    if self.is_product(side):
                        self.fusable.append(e.get("l"))
            if op in ("+", "-", "*"):
                return f"({a} {op} {b})", t
            if op == "/":
                return f"_bfa_fdiv({a}, {b})", t
            self.fail(e, f"operator {op} on float64")
        if t in INT64:
            if not wrap and self.mixing_tree(e):
                s, _ = self.ex(e, True)
                return f"_bfa_wrap64({s})", t
            if op in ("<<", ">>"):
                return self.shift(e, wrap)
            a, _ = self.ex(e["x"], wrap)
            b, _ = self.ex(e["y"], wrap)
            if op in ("+", "-", "*", "&", "|", "^"):
                return f"({a} {op} {b})", t
            if op == "&^":
                return f"({a} & ~{b})", t
            if op == "/":
                return f"_bfa_tdiv({a}, {b})", t
            if op == "%":
                return f"_bfa_tmod({a}, {b})", t
            self.fail(e, f"operator {op} on {t}")
        if t in INT32:
            if op in ("<<", ">>"):
                s, _ = self.shift(e, False)
                return (f"_bfa_wrap32({s})" if op == "<<" else s), t
            a, _ = self.ex(e["x"])
            b, _ = self.ex(e["y"])
            if op in ("+", "-", "*", "&", "|", "^"):
                return f"_bfa_wrap32({a} {op} {b})", t
            if op == "&^":
                return f"_bfa_wrap32({a} & ~{b})", t
            if op == "/":
                return f"_bfa_wrap32(_bfa_tdiv({a}, {b}))", t
            if op == "%":
                return f"_bfa_tmod({a}, {b})", t
            self.fail(e, f"operator {op} on int32")
        if t == "byte":
            self.fail(e, "byte arithmetic wraps at 8 bits; convert to int first (int(b))")
        self.fail(e, f"operator {op} on {t}")

    def shift(self, e, wrap):
        cnt = e["y"]
        ct = self.gotype(cnt)
        if "c" not in cnt and ct not in INTS:
            self.fail(e, f"shift count of type {ct} (use a signed int count)")
        a, _ = self.ex(e["x"], wrap)
        b, _ = self.ex(cnt)
        return f"({a} {e['op']} {b})", self.gotype(e)

    def unary(self, e, wrap):
        op, t = e["op"], self.gotype(e)
        if op == "!":
            a, _ = self.ex(e["x"])
            return f"(not {a})", "bool"
        if op == "+":
            return self.ex(e["x"], wrap)
        if op == "-":
            if t == "float64":
                a, _ = self.ex(e["x"])
                return f"(-{a})", t
            if t in INT64:
                if not wrap and self.mixing_tree(e):
                    s, _ = self.ex(e, True)
                    return f"_bfa_wrap64({s})", t
                a, _ = self.ex(e["x"], wrap)
                return f"(-{a})", t
            if t in INT32:
                a, _ = self.ex(e["x"])
                return f"_bfa_wrap32(-{a})", t
        if op == "^" and t in INTS:
            if t in INT64 and not wrap:
                s, _ = self.ex(e, True)
                return f"_bfa_wrap64({s})", t
            a, _ = self.ex(e["x"], wrap)
            return f"(~{a})", t
        self.fail(e, f"unary {op} on {t}")

    def find_products(self, body):
        """The variables that may hold a product, however it reaches them (`p := a * b`, `var p = a * b`,
        `p *= a`, `p = -q`, `p = q`), and the elements (`xs[i] = a * b`, `xs[i] *= a`): Go fuses across
        statements, so the fusion check follows them."""
        self.locate(body)
        pairs = []      # (a variable's id or an IndexExpr, what is assigned; None: a product)
        for n in walk(body):
            k = n.get("k")
            if k == "AssignStmt" and n["tok"] in ("=", ":=") and len(n["lhs"]) == len(n["rhs"]):
                pairs += [(self.holder(t), r) for t, r in zip(n["lhs"], n["rhs"])]
            elif k == "AssignStmt" and n["tok"] == "*=" and self.gotype(n["lhs"][0]) == "float64":
                pairs.append((self.holder(n["lhs"][0]), None))
            elif k == "ValueSpec" and len(n.get("values") or []) == len(n["names"]):
                pairs += [(nm["id"], r) for nm, r in zip(n["names"], n["values"])]
        while True:
            new = {h for h, r in pairs if h and h not in self.products and (r is None or self.is_product(r))}
            if not new:
                return
            self.products |= new

    def locate(self, body):
        """For each IndexExpr: the innermost loop it is in, and the number of its statement in the order they run.
        A value stored in an element reaches a later read of it only within one pass of that loop."""
        count = 0

        def visit(n, loop, stmt):
            nonlocal count
            if isinstance(n, list):
                for x in n:
                    visit(x, loop, stmt)
            elif isinstance(n, dict):
                k = n.get("k") or ""
                if k.endswith("Stmt"):
                    count += 1
                    stmt = count
                if k == "IndexExpr":
                    self.places[id(n)] = (loop, stmt)
                inner = id(n) if k in ("ForStmt", "RangeStmt") else loop
                for key in sorted(n, key=lambda key: {"init": 0, "post": 2}.get(key, 1)):
                    visit(n[key], loop if key == "init" else inner, stmt)
        visit(body, None, 0)

    def holder(self, e):
        """What an assignment to e fills: a variable's id, or (slice, loop, statement) for an element."""
        e = unparen(e)
        if e.get("k") == "IndexExpr" and self.seq_param(e["x"]):
            return self.seq_param(e["x"]), *self.places[id(e)]
        return (e.get("obj") or {}).get("id") if e.get("k") == "Ident" else None

    def is_product(self, e):
        e = unparen(e)
        if not e:
            return False
        if e["k"] == "BinaryExpr" and e["op"] == "*" and e.get("t") == "float64" and "c" not in e:
            return True
        if e["k"] == "UnaryExpr" and e["op"] == "-":
            return self.is_product(e["x"])
        if e["k"] == "IndexExpr" and self.seq_param(e["x"]):
            name, loop, stmt = self.holder(e)
            return any(isinstance(p, tuple) and p[:2] == (name, loop) and p[2] < stmt for p in self.products)
        return e["k"] == "Ident" and self.holder(e) in self.products

    def seq_param(self, e):
        e = unparen(e)
        if e and e.get("k") == "Ident" and (e.get("obj") or {}).get("id") in self.param_ids:
            name = self.param_ids[e["obj"]["id"]]
            if self.params[name] in SLICE:
                return name
        return None

    def index_expr(self, e):
        p = self.seq_param(e["x"])
        if p is None:
            self.fail(e, "only slice and string parameters can be indexed")
        return f"{p}[{self.index(e['index'], p)}]", elem_type(self.params[p])

    def index(self, idx, p):
        it = self.gotype(idx)
        if it not in INTS and "c" not in idx:
            self.fail(idx, f"index of type {it}")
        u = unparen(idx)
        if u.get("k") == "Ident" and (u.get("obj") or {}).get("id") in self.nonneg:
            return self.pyname(u)  # a counter in range: Python's and Go's indexing agree
        s, _ = self.ex(idx)
        return f"_bfa_ix({s})"

    def call(self, e):
        fun = e["fun"]
        args = e["args"]
        if e.get("ellipsis"):
            self.fail(e, "variadic call")
        if fun.get("istype"):
            return self.conversion(e, fun.get("t"), args)
        o = fun.get("obj") or {}
        if fun["k"] == "Ident" and o.get("kind") == "builtin":
            name = fun["name"]
            if name == "len" and len(args) == 1:
                p = self.seq_param(args[0])
                if p is None:
                    self.fail(e, "len() of something other than a slice or string parameter")
                return f"len({p})", "int"
            if name in ("min", "max") and args:
                t = self.gotype(e)
                if t not in INTS:
                    self.fail(e, f"{name}() of {t} (Go's float min/max treat NaN and -0.0 specially)")
                vals = [self.ex(a)[0] for a in args]
                return (f"{name}({', '.join(vals)})" if len(vals) > 1 else vals[0]), t
            self.fail(e, f"builtin {name}() is not supported")
        if fun["k"] == "SelectorExpr" and fun.get("pkg") == "math":
            name = fun["sel"]
            vals = [self.ex(a)[0] for a in args]
            if name == "Abs" and len(vals) == 1:
                return f"abs({vals[0]})", "float64"
            if name == "Sqrt" and len(vals) == 1:
                return f"math.sqrt({vals[0]})", "float64"
            if name == "IsNaN" and len(vals) == 1:
                return f"math.isnan({vals[0]})", "bool"
            if name == "IsInf" and len(vals) == 2 and "c" in args[1]:
                sign = int(args[1]["c"]["v"])
                if sign == 0:
                    return f"math.isinf({vals[0]})", "bool"
                return f"({vals[0]} == {'1e999' if sign > 0 else '(-1e999)'})", "bool"
            if name == "Inf" and len(vals) == 1 and "c" in args[0]:
                return ("1e999" if int(args[0]["c"]["v"]) >= 0 else "(-1e999)"), "float64"
            self.fail(e, f"math.{name} is not supported (Abs, Sqrt, IsNaN, IsInf, Inf)")
        name = fun.get("name") or fun.get("sel") or fun["k"]
        self.fail(e, f"call to `{name}`: only builtins and math functions are lowered")

    def conversion(self, e, to, args):
        if len(args) != 1:
            self.fail(e, "conversion with more than one argument")
        a = args[0]
        frm = self.gotype(a)
        s, _ = self.ex(a)
        if to == "float64":
            if frm == "float64":
                return f"({s})", to   # an explicit conversion rounds: no fusion across it
            if frm in INTS or frm == "byte":
                return f"float({s})", to
        if to in INT64:
            if frm in INTS or frm == "byte":
                return s, to
            if frm == "float64":
                return f"_bfa_trunc({s})", to
        if to in INT32:
            if frm in INT32:
                return s, to
            if frm in INT64:
                return f"_bfa_wrap32({s})", to
            if frm == "byte":
                return s, to
        self.fail(e, f"conversion from {frm} to {to}")

    # -- statements
    def block(self, stmts, ind):
        if not stmts:
            self.emit(ind, "pass", None)
        for s in stmts:
            self.stmt(s, ind)

    def stmt(self, s, ind):
        k = s["k"]
        ln = s.get("l")
        if k == "AssignStmt":
            return self.assign(s, ind)
        if k == "IncDecStmt":
            one = {"k": "BasicLit", "c": {"kind": "int", "v": "1"}, "t": s["x"].get("t"), "l": ln}
            op = "+" if s["tok"] == "++" else "-"
            return self.assign({"k": "AssignStmt", "l": ln, "tok": op + "=", "lhs": [s["x"]], "rhs": [one]}, ind)
        if k == "DeclStmt":
            if s.get("tok") == "const":
                return
            if s.get("tok") != "var":
                self.fail(s, f"`{s.get('tok')}` declarations are not supported in a kernel")
            for spec in s["specs"]:
                if spec.get("k") != "ValueSpec":
                    self.fail(s, "unsupported declaration")
                names = spec["names"]
                vals = spec.get("values") or []
                if vals and len(vals) != len(names):
                    self.fail(s, "a declaration of several variables from one value")
                for i, nm in enumerate(names):
                    obj = {"kind": "var", "id": nm["id"], "type": nm.get("type")}
                    ident = {"k": "Ident", "name": nm["name"], "obj": obj, "t": nm.get("type"), "l": ln}
                    if nm["name"] == "_":
                        continue
                    py = self.declare(ident)
                    if vals:
                        v, _ = self.ex(vals[i])
                    else:
                        v = {"float64": "0.0", "bool": "False"}.get(nm.get("type"), "0")
                    self.emit(ind, f"{py} = {v}", ln)
            return
        if k == "ReturnStmt":
            res = s.get("results") or []
            if not res:
                if self.named_result:
                    self.emit(ind, f"return {self.named_result}", ln)
                else:
                    self.emit(ind, "return", ln)
                return
            if len(res) != 1:
                self.fail(s, "returning several values")
            v, _ = self.ex(res[0])
            self.emit(ind, f"return {v}", ln)
            return
        if k == "IfStmt":
            return self.if_stmt(s, ind, "if")
        if k == "ForStmt":
            return self.for_stmt(s, ind)
        if k == "RangeStmt":
            return self.range_stmt(s, ind)
        if k == "BlockStmt":
            return self.block(s["list"], ind) if s["list"] else None
        if k == "BranchStmt":
            if s.get("label"):
                self.fail(s, "labeled break/continue is not supported")
            tok = s["tok"]
            if tok == "break":
                if self.loops and self.loops[-1][1]:
                    self.fail(s, "`break` inside a switch is not supported")
                if not self.loops:
                    self.fail(s, "`break` outside a loop")
                self.emit(ind, "break", ln)
                return
            if tok == "continue":
                loop = next((x for x in reversed(self.loops) if not x[1]), None)
                if loop is None:
                    self.fail(s, "`continue` outside a loop")
                for post in loop[0] or []:
                    post(ind)
                self.emit(ind, "continue", ln)
                return
            self.fail(s, f"`{tok}` is not supported")
        if k == "SwitchStmt":
            return self.switch(s, ind)
        if k == "ExprStmt":
            x = unparen(s["x"])
            if x.get("k") == "CallExpr" and x["fun"].get("k") == "Ident" and x["fun"].get("name") == "panic" \
                    and (x["fun"].get("obj") or {}).get("kind") == "builtin":
                self.emit(ind, "raise ValueError", ln)
                return
            self.fail(s, "expression statements (calls) are not supported in a kernel")
        if k == "EmptyStmt":
            self.emit(ind, "pass", ln)
            return
        names = {"GoStmt": "go statements", "DeferStmt": "defer", "SelectStmt": "select",
                 "LabeledStmt": "labels", "TypeSwitchStmt": "type switches", "SendStmt": "channel sends"}
        self.fail(s, f"{names.get(k, k)} are not supported in a kernel")

    def target(self, t, node):
        """Assignment target: (python source, go type)."""
        t = unparen(t)
        if t["k"] == "Ident":
            o = t.get("obj") or {}
            if o.get("kind") != "var":
                self.fail(node, f"cannot assign to {t['name']}")
            if o.get("id") in self.param_ids and self.params[self.param_ids[o["id"]]] in SLICE:
                self.fail(node, f"rebinding the slice parameter `{t['name']}`")
            return self.pyname(t), self.gotype(t)
        if t["k"] == "IndexExpr":
            p = self.seq_param(t["x"])
            if p is None or self.params[p] == "string":
                self.fail(node, "only elements of slice parameters can be assigned")
            self.mutated.add(p)
            return f"{p}[{self.index(t['index'], p)}]", elem_type(self.params[p])
        self.fail(node, "unsupported assignment target")

    def check_target_order(self, s, lhs):
        """Go evaluates every index on the left before it assigns anything; the
        lowering evaluates each target's index as it stores, left to right."""
        changed, stored = set(), False
        for t in map(unparen, lhs):
            if t.get("k") == "Ident":
                changed.add((t.get("obj") or {}).get("id"))
            elif t.get("k") == "IndexExpr":
                for n in walk(t["index"]):
                    if n.get("k") == "Ident" and (n.get("obj") or {}).get("id") in changed \
                            or stored and n.get("k") == "IndexExpr":
                        self.fail(s, "an assignment that changes a value its own left side then indexes with: "
                                     "write it as separate statements")
                stored = True

    def assign(self, s, ind):
        ln = s.get("l")
        tok = s["tok"]
        lhs, rhs = s["lhs"], s["rhs"]
        if len(lhs) != len(rhs):
            self.fail(s, "assigning the results of a multi-value call")
        if tok in ("=", ":="):
            vals = [self.ex(r)[0] for r in rhs]
            targets = []
            if len(lhs) > 1:
                self.check_target_order(s, lhs)
            for t in lhs:
                u = unparen(t)
                if u.get("k") == "Ident" and u["name"] == "_":
                    targets.append(None)
                    continue
                if tok == ":=" and u.get("k") == "Ident" and (u.get("obj") or {}).get("id") not in self.names:
                    targets.append(self.declare(u))
                else:
                    targets.append(self.target(u, s)[0])
            pairs = [(t, v) for t, v in zip(targets, vals) if t is not None]
            if not pairs:
                return
            if len(pairs) == 1:
                self.emit(ind, f"{pairs[0][0]} = {pairs[0][1]}", ln)
            else:
                self.emit(ind, f"{', '.join(p[0] for p in pairs)} = {', '.join(p[1] for p in pairs)}", ln)
            return
        op = tok[:-1]
        if len(lhs) != 1:
            self.fail(s, f"`{tok}` with several targets")
        t = lhs[0]
        tsrc, ttype = self.target(t, s)
        expr = {"k": "BinaryExpr", "op": op, "x": t, "y": rhs[0], "t": ttype, "l": ln}
        if ttype in INT64 and op in ("+", "-") and not self.mixing_tree(rhs[0]) \
                and unparen(t).get("k") == "Ident":
            v, _ = self.ex(rhs[0])
            self.emit(ind, f"{tsrc} {op}= {v}", ln)   # checked: `n += 1` is what count loops look like
            return
        v, _ = self.ex(expr)
        self.emit(ind, f"{tsrc} = {v}", ln)

    def if_stmt(self, s, ind, kw):
        ln = s.get("l")
        if s.get("init"):
            if kw == "elif":
                self.emit(ind, "else:", ln)
                ind += 1
                kw = "if"
            self.stmt(s["init"], ind)
        c, t = self.ex(s["cond"])
        self.emit(ind, f"{kw} {c}:", ln)
        self.block(s["body"], ind + 1)
        e = s.get("else")
        if e is None:
            return
        if e["k"] == "IfStmt":
            if e.get("init"):
                self.emit(ind, "else:", e.get("l"))
                self.if_stmt(e, ind + 1, "if")
            else:
                self.if_stmt(e, ind, "elif")
        else:
            self.emit(ind, "else:", e.get("l"))
            self.block(e["list"], ind + 1)

    def switch(self, s, ind):
        ln = s.get("l")
        for n in walk(s["clauses"]):
            if n.get("k") == "BranchStmt" and n.get("tok") == "fallthrough":
                self.fail(n, "fallthrough is not supported")
        if s.get("init"):
            self.stmt(s["init"], ind)
        tag = None
        if s.get("tag"):
            tv, tt = self.ex(s["tag"])
            if tt not in SCALAR:
                self.fail(s, f"switch on {tt}")
            tag = self.fresh("sw")
            self.emit(ind, f"{tag} = {tv}", ln)
        kw = "if"
        default = None
        self.loops.append((None, True))
        try:
            for cl in s["clauses"]:
                if cl["default"]:
                    default = cl
                    continue
                conds = []
                for x in cl["list"]:
                    v, _ = self.ex(x)
                    conds.append(f"({tag} == {v})" if tag else v)
                self.emit(ind, f"{kw} {' or '.join(conds)}:", cl.get("l"))
                self.block(cl["body"], ind + 1)
                kw = "elif"
            if default is not None:
                if kw == "if":
                    self.block(default["body"], ind)
                else:
                    self.emit(ind, "else:", default.get("l"))
                    self.block(default["body"], ind + 1)
        finally:
            self.loops.pop()

    def nonneg_expr(self, e):
        """e is a non-negative int (if it evaluates at all): a constant, len(), a
        non-negative counter, or a checked sum of those."""
        e = unparen(e)
        if "c" in e:
            return e["c"]["kind"] == "int" and int(e["c"]["v"]) >= 0
        if e["k"] == "Ident":
            return (e.get("obj") or {}).get("id") in self.nonneg
        if e["k"] == "CallExpr" and e["fun"].get("name") == "len":
            return True
        if e["k"] == "BinaryExpr" and e["op"] == "+" and e.get("t") in INT64 and not self.mixing_tree(e):
            return self.nonneg_expr(e["x"]) and self.nonneg_expr(e["y"])
        return False

    def invariant(self, e, body):
        """Free of calls (but len), of variables the body assigns and, when the
        body stores to any slice, of elements (slices may share memory)."""
        changed = assigned_ids(body)
        stores = stores_elements(body)
        for n in walk(e):
            if stores and n.get("k") == "IndexExpr":
                return False
            if n.get("k") == "CallExpr" and not (n["fun"].get("name") == "len"
                                                 and (n["fun"].get("obj") or {}).get("kind") == "builtin"):
                return False
            if n.get("k") == "Ident" and (n.get("obj") or {}).get("id") in changed:
                return False
        return True

    def counting(self, s):
        """`for i := a; i < b; i++` (or <=, or downward) as range(...) bounds, else None."""
        init, cond, post = s.get("init"), s.get("cond"), s.get("post")
        if not (init and cond and post) or init["k"] != "AssignStmt" or init["tok"] != ":=" \
                or len(init["lhs"]) != 1 or unparen(init["lhs"][0]).get("k") != "Ident":
            return None
        var = unparen(init["lhs"][0])
        vid = (var.get("obj") or {}).get("id")
        if (var.get("t") or (var.get("obj") or {}).get("type")) not in INT64:
            return None
        cond = unparen(cond)
        if cond.get("k") != "BinaryExpr" or not is_var(cond["x"], vid):
            return None
        step = None
        if post["k"] == "IncDecStmt" and is_var(post["x"], vid):
            step = 1 if post["tok"] == "++" else -1
        elif post["k"] == "AssignStmt" and post["tok"] in ("+=", "-=") and is_var(post["lhs"][0], vid) \
                and "c" in post["rhs"][0] and int(post["rhs"][0]["c"]["v"]) == 1:
            step = 1 if post["tok"] == "+=" else -1
        if step is None or vid in assigned_ids(s["body"]) or not self.invariant(cond["y"], s["body"]) \
                or any(is_var(n, vid) for n in walk(cond["y"])):
            return None
        op = cond["op"]
        if (step == 1 and op not in ("<", "<=")) or (step == -1 and op not in (">", ">=")):
            return None
        return var, init["rhs"][0], cond["y"], op, step

    def loop_body(self, body, ind, post=None):
        self.loops.append((post, False))
        try:
            self.block(body, ind)
        finally:
            self.loops.pop()

    def for_stmt(self, s, ind):
        ln = s.get("l")
        cnt = self.counting(s)
        if cnt:
            var, start, stop, op, step = cnt
            name = self.declare(var)
            a, _ = self.ex(start)
            b, _ = self.ex(stop)
            if step == 1:
                hi = b if op == "<" else f"{b} + 1"
                self.emit(ind, f"for {name} in range({a}, {hi}):", ln)
                if self.nonneg_expr(start):
                    self.nonneg.add(var["obj"]["id"])
            else:
                lo = b if op == ">" else f"{b} - 1"
                self.emit(ind, f"for {name} in range({a}, {lo}, -1):", ln)
            self.loop_body(s["body"], ind + 1)
            self.nonneg.discard(var["obj"]["id"])
            return
        if s.get("init"):
            self.stmt(s["init"], ind)
        cond = self.ex(s["cond"])[0] if s.get("cond") else "True"
        self.emit(ind, f"while {cond}:", ln)
        posts = []
        if s.get("post"):
            p = s["post"]
            posts.append(lambda i, p=p: self.stmt(p, i))
        self.loop_body(s["body"], ind + 1, posts)
        for p in posts:
            p(ind + 1)

    def range_stmt(self, s, ind):
        ln = s.get("l")
        x = s["x"]
        xt = self.gotype(x)
        key, val = s.get("key"), s.get("value")
        key = None if key is None or (unparen(key).get("k") == "Ident" and unparen(key)["name"] == "_") else key
        val = None if val is None or (unparen(val).get("k") == "Ident" and unparen(val)["name"] == "_") else val

        def bind(t):
            u = unparen(t)
            if s["tok"] == ":=":
                return self.declare(u)
            return self.target(u, s)[0]

        if xt in INTS or (xt == "untyped int"):
            if val is not None:
                self.fail(s, "range over an int has one variable")
            n, _ = self.ex(x)
            name = bind(key) if key is not None else self.fresh("r")
            self.emit(ind, f"for {name} in range({n}):", ln)
            if key is not None and s["tok"] == ":=" and unparen(key)["obj"]["id"] not in assigned_ids(s["body"]):
                self.nonneg.add(unparen(key)["obj"]["id"])
            self.loop_body(s["body"], ind + 1)
            if key is not None:
                self.nonneg.discard(unparen(key)["obj"]["id"])
            return
        p = self.seq_param(x)
        if p is None or self.params[p] not in SLICE:
            self.fail(s, f"range over {xt}: only slice parameters and ints")
        if self.params[p] == "string":
            self.fail(s, "range over a string decodes UTF-8 runes; index the bytes instead")
        if key is None and val is not None:
            name = bind(val)
            self.emit(ind, f"for {name} in {p}:", ln)
            self.loop_body(s["body"], ind + 1)
            return
        name = bind(key) if key is not None else self.fresh("r")
        self.emit(ind, f"for {name} in range(len({p})):", ln)
        kid = unparen(key)["obj"]["id"] if key is not None else None
        if kid is not None and s["tok"] == ":=" and kid not in assigned_ids(s["body"]):
            self.nonneg.add(kid)
        if val is not None:
            v = bind(val)
            self.emit(ind + 1, f"{v} = {p}[{name if kid in self.nonneg else '_bfa_ix(' + name + ')'}]", ln)
        self.loop_body(s["body"], ind + 1)
        if kid is not None:
            self.nonneg.discard(kid)


def translate(fn):
    """(python source, params, returns, line_map, info) for one function node."""
    if fn.get("recv"):
        raise Unsupported("methods are not supported (only functions)")
    if fn.get("generic"):
        raise Unsupported("generic functions are not supported")
    params = []
    gotypes = {}
    tr = Translator(fn, gotypes)
    tr.products, tr.places = set(), {}
    for p in fn.get("params") or []:
        if not p["name"] or p["name"] == "_":
            raise Unsupported("unnamed parameters are not supported")
        if p["name"] in RESERVED or p["name"].startswith("_bfa"):
            raise Unsupported(f"parameter name `{p['name']}` is reserved in the lowering")
        t = contract_type(p["type"], f"parameter `{p['name']}`")
        params.append({"name": p["name"], "type": t, "go": p["type"]})
        tr.params[p["name"]] = p["type"]
        tr.param_ids[p["id"]] = p["name"]
        tr.names[p["id"]] = p["name"]
        tr.used.add(p["name"])
        gotypes[p["id"]] = p["type"]
    results = fn.get("results") or []
    if len(results) > 1:
        raise Unsupported("functions with several results are not supported")
    ret, ret_go = "void", None
    tr.named_result = None
    if results:
        ret_go = results[0]["type"]
        if ret_go not in SCALAR:
            raise Unsupported(f"the result has type {ret_go}: supported are int, int64, int32, float64 and bool")
        ret = SCALAR[ret_go]
    tr.find_products(fn["body"])
    if results and results[0]["name"] and results[0]["name"] != "_":
        ident = {"k": "Ident", "name": results[0]["name"], "obj": {"kind": "var", "id": results[0]["id"],
                                                                   "type": ret_go}, "t": ret_go}
        tr.named_result = tr.declare(ident)
        tr.emit(1, f"{tr.named_result} = {({'float64': '0.0', 'bool': 'False'}).get(ret_go, '0')}", fn["line"])
    tr.block(fn["body"], 1)
    if ret != "void":
        # Go rejects a function that can fall off its end without a return.
        pass
    for p in params:
        if p["type"].startswith("slice<") and p["name"] in tr.mutated:
            p["type"] = "mut_" + p["type"]
    pyname = re.sub(r"[^A-Za-z0-9_]", "_", fn["name"])
    lines = [f"def {pyname}({', '.join(p['name'] for p in params)}):"]
    line_map = {1: fn["line"]}
    for ind, text, ln in tr.out:
        lines.append("    " * ind + text)
        if ln:
            line_map[len(lines)] = ln
    py = "\n".join(lines) + "\n"
    info = {"fused_line": sorted({x for x in tr.fusable if x}), "ret_go": ret_go,
            "go_params": [p.pop("go") for p in params]}
    return py, params, ret, line_map, info
