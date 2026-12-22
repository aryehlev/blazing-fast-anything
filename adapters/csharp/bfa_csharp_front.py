"""C# front-end: a C# method (its typed operation tree, from the C# compiler
through runner/BfaRunner.cs) to the annotated Python that BFA's lowering
reads, keeping C#'s semantics.

The tree is the compiler's own (Roslyn's IOperation): every type is exact,
every implicit conversion is explicit, and each operation says whether it is
checked. Supported: static methods with parameters of type int, long,
double, bool and arrays of double, long, int and byte (an array the method
writes is a mut_slice), returning one of int, long, uint, double, bool or
void; locals of those types and uint and byte.

How C# differs from Python where it matters, and what the translation does:

* int, uint and long arithmetic wraps in an unchecked context (the default).
  An operation whose exact result provably fits its type (a simple interval
  analysis: constants, array lengths, loop counters, bytes, masks) is written
  plainly. Otherwise a tree of + - * & | ^ ~ unary - and << by a constant is
  wrapped as a whole (`_bfa_wrap32`, `_bfa_u32`, `_bfa_wrap64`): wrapping is
  exact through those operations. A long `+` or `-` alone is checked (an
  overflow falls back and C# wraps). In a checked context the kernel falls
  back wherever C# throws OverflowException.
* An int or uint local that a loop only changes by `++`, `--`, `+=` and `-=`
  (and does not otherwise read) is counted exactly in 64 bits and checked to
  fit when the loop ends: C# wraps modulo 2**32, so a final count that fits
  is the count C# has.
* `/` and `%` truncate (`_bfa_tdiv`, `_bfa_tmod`); a zero divisor and
  MinValue / -1 (and % -1) throw in C#, so the kernel falls back. Shift counts
  are masked (& 31, & 63) as C# does.
* double `/` is IEEE (`_bfa_fdiv`), `%` is C's fmod (`_bfa_cfmod`).
* Casts: double to int/long truncate, and fall back outside the target's
  range (C#'s results there depend on the runtime and CPU); long to int and
  int to uint wrap; to byte masks.
* An index outside the array throws: `xs[_bfa_ix(i)]` falls back; a loop
  counter known to lie in range indexes directly.
* Loops: `for (int i = a; i < b; i++)` with an invariant bound becomes a
  `range`; other `for` loops and `do`/`while` become `while` loops (the
  iterator statements, or the `do` condition, repeated before `continue`);
  `foreach` over an array parameter. Each local gets its own Python name.
* Calls: Math.Sqrt, Math.Abs, Math.Floor, Math.Ceiling, Math.Truncate,
  Math.Min and Math.Max of integers, double.IsNaN, double.IsInfinity,
  double.IsFinite. `throw` falls back.

Anything else is declined with a reason (the line is the C# source's).
"""

import keyword
import math
import re
import struct

I32 = (-(1 << 31), (1 << 31) - 1)
I64 = (-(1 << 63), (1 << 63) - 1)
U32 = (0, (1 << 32) - 1)
U8 = (0, 255)
RANGE = {"int": I32, "long": I64, "uint": U32, "byte": U8}
WRAP = {"int": "_bfa_wrap32", "long": "_bfa_wrap64", "uint": "_bfa_u32"}
PARAM = {"int": "i32", "long": "i64", "double": "f64", "bool": "bool"}
ARRAY = {"double[]": "f64", "long[]": "i64", "int[]": "i32", "byte[]": "u8"}
ELEM = {"double[]": "double", "long[]": "long", "int[]": "int", "byte[]": "byte"}
RETURNS = {"int": "i32", "long": "i64", "double": "f64", "bool": "bool", "uint": "i64", "void": "void"}
LOCALS = {"int", "long", "uint", "double", "bool", "byte"}
RESERVED = set(keyword.kwlist) | {"len", "range", "abs", "min", "max", "int", "float", "bool", "sum", "math",
                                  "True", "False", "None", "print", "self", "exec", "nonlocal", "match", "case"}
ARITH = {"Add": "+", "Subtract": "-", "Multiply": "*"}
BITS = {"And": "&", "Or": "|", "ExclusiveOr": "^"}
CMP = {"Equals": "==", "NotEquals": "!=", "LessThan": "<", "LessThanOrEqual": "<=", "GreaterThan": ">",
       "GreaterThanOrEqual": ">="}
FAIL = "_bfa_tdiv(0, 0)"   # evaluates to BFA_FALLBACK (a zero divisor)
MATH = "global::System.Math"


class Unsupported(Exception):
    pass


def lit(v):
    if v == I64[0]:
        return "(-9223372036854775807 - 1)"
    return f"({v})" if v < 0 else str(v)


def fits(iv, rng):
    return iv is not None and rng[0] <= iv[0] and iv[1] <= rng[1]


def clamp(iv, rng):
    if iv is None:
        return rng
    lo, hi = max(iv[0], rng[0]), min(iv[1], rng[1])
    return (lo, hi) if lo <= hi else rng


class E:
    """A translated expression: Python text, C# type, interval of an integer
    value, and (for a wrap-exact operation tree) the text without its wrap."""
    __slots__ = ("text", "t", "iv", "raw")

    def __init__(self, text, t, iv=None, raw=None):
        self.text, self.t, self.iv, self.raw = text, t, iv, raw


def walk(n):
    stack = [n]
    while stack:
        x = stack.pop()
        if isinstance(x, dict):
            yield x
            stack.extend(v for v in x.values() if isinstance(v, (dict, list)))
        elif isinstance(x, list):
            stack.extend(x)


def written(ops):
    """Locals (ids) and parameters (names) the operations assign or declare."""
    out = set()
    for n in walk(ops):
        k = n.get("k")
        if k in ("SimpleAssignment", "CompoundAssignment", "Increment", "Decrement", "DeconstructionAssignment"):
            t = n.get("target") or {}
            if t.get("k") == "LocalReference":
                out.add(("l", t["local"]))
            elif t.get("k") == "ParameterReference":
                out.add(("p", t["name"]))
        elif k == "VariableDeclarationGroup":
            for d in n.get("decls") or []:
                out.add(("l", d["local"]))
        elif k == "LocalReference" and n.get("decl"):
            out.add(("l", n["local"]))
        elif k == "Loop" and n.get("var"):
            out.add(("l", n["var"]))
    return out


def stores_elements(ops):
    """Does anything in the operations assign an array element?"""
    return any(n.get("k") in ("SimpleAssignment", "CompoundAssignment", "Increment", "Decrement")
               and (n.get("target") or {}).get("k") == "ArrayElementReference" for n in walk(ops))


def declared(ops):
    """Locals (ids) declared inside the operations."""
    out = set()
    for n in walk(ops):
        k = n.get("k")
        if k == "VariableDeclarationGroup":
            out.update(d["local"] for d in n.get("decls") or [])
        elif k == "LocalReference" and n.get("decl"):
            out.add(n["local"])
        elif k == "Loop" and n.get("var"):
            out.add(n["var"])
    return out


def refs(op):
    out = set()
    for n in walk(op):
        if n.get("k") == "LocalReference":
            out.add(("l", n["local"]))
        elif n.get("k") == "ParameterReference":
            out.add(("p", n["name"]))
    return out


def unconv(op):
    while op and op.get("k") == "Conversion" and (op.get("conv") or {}).get("identity"):
        op = op["x"]
    return op


class Translator:
    def __init__(self, m):
        self.m = m
        self.lines = []          # (indent, text, C# line)
        self.names = {}          # local id -> Python name
        self.ltypes = {}         # local id -> C# type
        self.used = set()
        self.consts = {}
        self.params = {}         # name -> {"t": C# type, ...}
        self.loops = []          # innermost last
        self.counters = {}       # local id -> interval (range-loop counters)
        self.inbounds = {}       # local id -> array parameter name it indexes in range
        self.deferred = {}       # local id -> C# type (deferred wrap counters)
        self.line = m.get("line", 0)

    def fail(self, node, msg):
        line = (node or {}).get("line", self.line) if isinstance(node, dict) else self.line
        raise Unsupported(f"line {line}: {msg}")

    def emit(self, ind, text, node):
        line = node.get("line", self.line) if isinstance(node, dict) else self.line
        self.lines.append((ind, text, line))

    # ------------------------------------------------------------ names
    def declare(self, local, name, t, node):
        if t not in LOCALS:
            self.fail(node, f"local `{name}` has type {t}: supported are int, long, uint, double, bool and byte")
        base = re.sub(r"[^0-9A-Za-z_]", "_", name) or "v"
        if base in RESERVED or base.startswith("_bfa") or base in self.params:
            base = "l_" + base
        py, k = base, 1
        while py in self.used or py in self.params:
            k += 1
            py = f"{base}_{k}"
        self.used.add(py)
        self.names[local] = py
        self.ltypes[local] = t
        return py

    def fconst(self, x):
        if math.isnan(x):
            raise Unsupported("a NaN constant (its bit pattern is not portable): compute it, e.g. 0.0 / 0.0")
        if math.isinf(x) or (x == 0 and math.copysign(1, x) < 0):
            name = f"_bfa_k{len(self.consts)}"
            for k, v in self.consts.items():
                if v == {"float": x.hex()}:
                    return k
            self.consts[name] = {"float": x.hex()}
            return name
        return repr(x) if x >= 0 else f"({repr(x)})"

    def const(self, c, t, node):
        if isinstance(c, bool):
            return E("True" if c else "False", "bool")
        if isinstance(c, dict) and "i" in c:
            v = int(c["i"])
            if t not in RANGE and t not in ("double",):
                self.fail(node, f"a constant of type {t}")
            if t == "double":
                return E(self.fconst(float(v)), "double")
            return E(lit(v), t, (v, v))
        if isinstance(c, dict) and "f" in c:
            x = struct.unpack("<d", struct.pack("<Q", int(c["f"], 16)))[0]
            try:
                return E(self.fconst(x), "double")
            except Unsupported as e:
                self.fail(node, str(e))
        self.fail(node, f"a constant of type {t} ({c})")

    # ------------------------------------------------------------ expressions
    def ex(self, op):
        if op is None:
            self.fail(None, "missing expression")
        t = op.get("t")
        if "c" in op and t in ("int", "long", "uint", "byte", "double", "bool"):
            return self.const(op["c"], t, op)
        if op.get("unsupported"):
            self.fail(op, op["unsupported"])
        k = op["k"]
        fn = getattr(self, "x_" + k, None)
        if fn is None:
            what = op.get("text") or k
            self.fail(op, f"`{what}` ({k}) is not supported")
        return fn(op)

    def x_Literal(self, op):
        self.fail(op, f"a literal of type {op.get('t')}")

    def x_LocalReference(self, op):
        lid = op["local"]
        if lid not in self.names:
            self.fail(op, f"`{op['name']}` is not a local this translation knows")
        t = self.ltypes[lid]
        iv = self.counters.get(lid) or RANGE.get(t)
        return E(self.names[lid], t, iv)

    def x_ParameterReference(self, op):
        p = self.params.get(op["name"])
        if p is None:
            self.fail(op, f"unknown parameter `{op['name']}`")
        if p["array"]:
            self.fail(op, f"array `{op['name']}` can only be indexed, iterated with foreach, or asked its Length")
        return E(op["name"], p["t"], RANGE.get(p["t"]))

    def array_param(self, op):
        op = unconv(op)
        if not op or op.get("k") != "ParameterReference" or not self.params.get(op["name"], {}).get("array"):
            self.fail(op, "only array parameters can be indexed or iterated")
        return op["name"]

    def x_PropertyReference(self, op):
        if op.get("name") in ("Length", "LongLength") and op.get("owner") == "global::System.Array" and op.get("inst"):
            name = self.array_param(op["inst"])
            t = "int" if op["name"] == "Length" else "long"
            return E(f"len({name})", t, (0, I32[1]))
        self.fail(op, f"property `{op.get('name')}` of {op.get('owner')}")

    def x_FieldReference(self, op):
        self.fail(op, f"field `{op.get('name')}`: only constants (const) are read; a static field may change "
                      "between calls")

    def x_ArrayElementReference(self, op):
        name = self.array_param(op["arr"])
        if len(op.get("idx") or []) != 1:
            self.fail(op, "multi-dimensional arrays are not supported")
        idx_op = op["idx"][0]
        p = self.params[name]
        et = ELEM[p["t"]]
        ui = unconv(idx_op)
        if ui.get("k") == "LocalReference" and self.inbounds.get(ui["local"]) == name:
            return E(f"{name}[{self.names[ui['local']]}]", et, RANGE.get(et))
        i = self.ex(idx_op)
        if i.t not in ("int", "long", "uint"):
            self.fail(op, f"an index of type {i.t}")
        return E(f"{name}[_bfa_ix({i.text})]", et, RANGE.get(et))

    def guard(self, text, rng):
        return f"({text} if {lit(rng[0])} <= {text} <= {lit(rng[1])} else {FAIL})"

    def int_result(self, raw, t, iv, checked, op, wrap_children):
        """The text for integer operation `raw` of type t whose exact result lies in iv (when
        `wrap_children`, once the parts of `raw` left unwrapped are wrapped)."""
        rng = RANGE[t]
        if fits(iv, rng) and not wrap_children:
            return E(raw, t, iv, raw)
        if checked:
            if t == "long":
                return E(raw, t, rng)   # the lowering's own overflow check
            return E(self.guard(raw, rng), t, rng)
        if t == "long" and op in ("Add", "Subtract") and not wrap_children:
            return E(raw, t, rng, raw)  # checked: an overflow falls back and C# wraps
        return E(f"{WRAP[t]}({raw})", t, iv if fits(iv, rng) else rng, raw)

    @staticmethod
    def part(e, t):
        """A child of a wrap-exact tree of type t: its unwrapped form when it has one."""
        if e.raw is not None and e.t == t:
            return e.raw, e.text != e.raw
        return e.text, False

    def x_BinaryOperator(self, op):
        if op.get("user") or op.get("lifted"):
            self.fail(op, "user-defined or nullable operators are not supported")
        kind = op["op"]
        if kind in ("ConditionalAnd", "ConditionalOr"):
            a, b = self.ex(op["l"]), self.ex(op["r"])
            return E(f"({a.text} {'and' if kind == 'ConditionalAnd' else 'or'} {b.text})", "bool")
        a, b = self.ex(op["l"]), self.ex(op["r"])
        return self.binary(kind, a, b, op.get("t"), op.get("checked"), op)

    def binary(self, kind, a, b, t, checked, op):
        if kind in CMP:
            if a.t != b.t and not (a.t in RANGE and b.t in RANGE):
                self.fail(op, f"comparing {a.t} with {b.t}")
            return E(f"({a.text} {CMP[kind]} {b.text})", "bool")
        if t == "bool":
            if kind in BITS:
                if kind == "ExclusiveOr":
                    return E(f"({a.text} != {b.text})", "bool")
                return E(f"({a.text} {BITS[kind]} {b.text})", "bool")
            self.fail(op, f"operator {kind} on bool")
        if t == "double":
            if a.t != "double" or b.t != "double":
                self.fail(op, f"{kind} of {a.t} and {b.t}")
            if kind in ARITH:
                return E(f"({a.text} {ARITH[kind]} {b.text})", "double")
            if kind == "Divide":
                return E(f"_bfa_fdiv({a.text}, {b.text})", "double")
            if kind == "Remainder":
                return E(f"_bfa_cfmod({a.text}, {b.text})", "double")
            self.fail(op, f"operator {kind} on double")
        if t not in WRAP:
            self.fail(op, f"arithmetic on {t} (supported: int, uint, long, double)")
        rng = RANGE[t]
        if kind in ("LeftShift", "RightShift", "UnsignedRightShift"):
            return self.shift(kind, a, b, t, op)
        if a.t != t or b.t != t:
            self.fail(op, f"{kind} of {a.t} and {b.t} as {t}")
        ai, bi = a.iv or rng, b.iv or rng
        if kind in ARITH or kind in BITS:
            sym = ARITH.get(kind) or BITS[kind]
            # checked: C# checks this operation on operands already wrapped
            (ra, wa), (rb, wb) = ((a.text, False), (b.text, False)) if checked else (self.part(a, t), self.part(b, t))
            raw = f"({ra} {sym} {rb})"
            if kind == "Add":
                iv = (ai[0] + bi[0], ai[1] + bi[1])
            elif kind == "Subtract":
                iv = (ai[0] - bi[1], ai[1] - bi[0])
            elif kind == "Multiply":
                c = [x * y for x in ai for y in bi]
                iv = (min(c), max(c))
            elif kind == "And":
                if ai[0] >= 0 and bi[0] >= 0:
                    iv = (0, min(ai[1], bi[1]))
                elif ai[0] >= 0:
                    iv = (0, ai[1])
                elif bi[0] >= 0:
                    iv = (0, bi[1])
                else:
                    iv = rng
            else:
                if ai[0] >= 0 and bi[0] >= 0:
                    iv = (0, (1 << max(ai[1], bi[1]).bit_length()) - 1)
                else:
                    iv = rng
            if kind in BITS:
                return E(raw if not (wa or wb) else f"{WRAP[t]}({raw})", t, clamp(iv, rng), raw)
            return self.int_result(raw, t, iv, checked, kind, wa or wb)
        if kind == "Divide":
            text = f"_bfa_tdiv({a.text}, {b.text})"
            iv = (0, ai[1]) if ai[0] >= 0 and bi[0] >= 0 else rng
            if t == "long" or ai[0] > rng[0] or bi[0] > -1 or bi[1] < -1:
                return E(text, t, iv)   # only MinValue / -1 overflows (long: the lowering falls back)
            return E(self.guard(text, rng), t, rng)
        if kind == "Remainder":
            text = f"_bfa_tmod({a.text}, {b.text})"
            m = max(abs(bi[0]), abs(bi[1]))
            iv = (0 if ai[0] >= 0 else -(m - 1), 0 if ai[1] <= 0 else m - 1)
            if bi[0] > -1 or bi[1] < -1 or ai[0] > rng[0]:
                return E(text, t, clamp(iv, rng))
            # x % -1 is 0 in C# except MinValue % -1, which throws: fall back for any % -1
            return E(f"({text} if {b.text} != -1 else {FAIL})", t, clamp(iv, rng))
        self.fail(op, f"operator {kind}")

    def shift(self, kind, a, b, t, op):
        bits = 64 if t == "long" else 32
        if b.t not in ("int",):
            self.fail(op, f"a shift count of type {b.t}")
        if kind == "UnsignedRightShift" and t != "uint":
            self.fail(op, "`>>>` on a signed type is not supported")
        if a.t != t:
            self.fail(op, f"shifting {a.t} as {t}")
        rng = RANGE[t]
        ai = a.iv or rng
        if b.iv is not None and b.iv[0] == b.iv[1]:
            k = b.iv[0] & (bits - 1)
            if kind == "LeftShift":
                ra, wa = self.part(a, t)
                raw = f"({ra} << {k})"
                return self.int_result(raw, t, (ai[0] << k, ai[1] << k), False, "LeftShift", wa)
            return E(f"({a.text} >> {k})", t, (ai[0] >> k, ai[1] >> k))
        cnt = f"({b.text} & {bits - 1})"
        if kind == "LeftShift":
            # a variable count: exact, falls back when bits are lost (C# drops them)
            return E(f"{WRAP[t]}(({a.text} << {cnt}))", t, rng)
        iv = (min(ai[0], 0), max(ai[1], 0))
        return E(f"({a.text} >> {cnt})", t, iv)

    def x_UnaryOperator(self, op):
        if op.get("user") or op.get("lifted"):
            self.fail(op, "user-defined or nullable operators are not supported")
        kind = op["op"]
        x = self.ex(op["x"])
        t = op.get("t")
        if kind == "Not":
            return E(f"(not {x.text})", "bool")
        if kind == "Plus":
            return x
        if t == "double":
            if kind == "Minus":
                return E(f"(-{x.text})", "double")
            self.fail(op, f"unary {kind} on double")
        if t not in WRAP or x.t != t:
            self.fail(op, f"unary {kind} on {x.t}")
        rng = RANGE[t]
        xi = x.iv or rng
        rx, wx = (x.text, False) if op.get("checked") else self.part(x, t)
        if kind == "Minus":
            raw = f"(-{rx})"
            iv = (-xi[1], -xi[0])
            if fits(iv, rng) and not wx:
                return E(raw, t, iv, raw)
            if op.get("checked"):
                return E(raw if t == "long" else self.guard(raw, rng), t, rng)
            if t == "long" and not wx:
                return E(raw, t, rng, raw)   # -MinValue: falls back, C# wraps
            return E(f"{WRAP[t]}({raw})", t, rng, raw)
        if kind == "BitwiseNegation":
            raw = f"(~{rx})"
            if t == "uint":
                return E(f"_bfa_u32({raw})", t, rng, raw)
            return E(raw if not wx else f"{WRAP[t]}({raw})", t, (~xi[1], ~xi[0]), raw)
        self.fail(op, f"unary {kind}")

    def x_Conversion(self, op):
        cv = op.get("conv") or {}
        if cv.get("user"):
            self.fail(op, "user-defined conversions are not supported")
        to, frm = op.get("t"), op.get("from")
        x = self.ex(op["x"])
        if cv.get("identity") or to == x.t:
            return x
        if to == "double":
            if x.t in RANGE:
                return E(f"float({x.text})", "double")
            self.fail(op, f"conversion from {x.t} to double")
        if x.t == "double":
            if to == "long":
                return E(f"_bfa_trunc({x.text})", "long", I64)
            if to == "int":
                return E(self.guard(f"_bfa_trunc({x.text})", I32), "int", I32)
            self.fail(op, f"conversion from double to {to}: only to int and long")
        if x.t in RANGE and to in RANGE:
            rng = RANGE[to]
            if fits(x.iv or RANGE[x.t], rng):
                return E(x.text, to, x.iv or RANGE[x.t])
            if op.get("checked"):
                return E(self.guard(x.text, rng), to, rng)
            if to == "byte":
                return E(f"({x.text} & 255)", "byte", U8)
            inner = x.raw if (x.raw is not None and x.t in WRAP) else x.text
            return E(f"{WRAP[to]}({inner})", to, rng, inner if to in WRAP else None)
        self.fail(op, f"conversion from {frm or x.t} to {to}")

    def x_Conditional(self, op):
        if op.get("isref"):
            self.fail(op, "ref conditional expressions")
        c, a, b = self.ex(op["cond"]), self.ex(op["then"]), self.ex(op["else"])
        if a.t != b.t:
            self.fail(op, f"conditional with branches of {a.t} and {b.t}")
        iv = None
        if a.iv is not None and b.iv is not None:
            iv = (min(a.iv[0], b.iv[0]), max(a.iv[1], b.iv[1]))
        return E(f"({a.text} if {c.text} else {b.text})", a.t, iv)

    def x_Invocation(self, op):
        owner, name = op.get("owner"), op.get("name")
        args = [self.ex(a) for a in op.get("args") or []]
        if op.get("inst") is not None or not op.get("static"):
            self.fail(op, f"calls `{name}` on an object: only Math and double methods are translated")
        ptypes = op.get("ptypes") or []
        if owner == MATH:
            if name == "Sqrt" and len(args) == 1:
                return E(f"math.sqrt({args[0].text})", "double")
            if name == "Abs" and len(args) == 1:
                x = args[0]
                if x.t == "double" and ptypes == ["double"]:
                    return E(f"abs({x.text})", "double")
                if x.t in ("int", "long") and ptypes == [x.t]:
                    rng = RANGE[x.t]
                    xi = x.iv or rng
                    iv = (0 if xi[0] <= 0 <= xi[1] else min(abs(xi[0]), abs(xi[1])), max(abs(xi[0]), abs(xi[1])))
                    if x.t == "long" or fits(iv, rng):
                        return E(f"abs({x.text})", x.t, clamp(iv, rng))
                    return E(self.guard(f"abs({x.text})", rng), x.t, rng)   # Abs(MinValue) throws
            if name in ("Floor", "Ceiling", "Truncate") and ptypes == ["double"]:
                fnn = {"Floor": "_bfa_ffloor", "Ceiling": "_bfa_fceil", "Truncate": "_bfa_ftrunc"}[name]
                return E(f"{fnn}({args[0].text})", "double")
            if name in ("Min", "Max") and len(args) == 2:
                a, b = args
                if a.t in ("int", "long", "uint") and a.t == b.t and ptypes == [a.t, a.t]:
                    ai, bi = a.iv or RANGE[a.t], b.iv or RANGE[a.t]
                    f = min if name == "Min" else max
                    iv = (f(ai[0], bi[0]), f(ai[1], bi[1]))
                    return E(f"{name.lower()}({a.text}, {b.text})", a.t, iv)
                self.fail(op, f"Math.{name} of {a.t}: for doubles it differs from a comparison on NaN and -0.0; "
                              "write the comparison")
            self.fail(op, f"Math.{name}({', '.join(ptypes)}) is not translated")
        if owner == "double" and len(args) == 1 and ptypes == ["double"]:
            m = {"IsNaN": "math.isnan", "IsInfinity": "math.isinf", "IsFinite": "math.isfinite"}.get(name)
            if m:
                return E(f"{m}({args[0].text})", "bool")
        self.fail(op, f"calls {owner}.{name}: only Math and double methods are translated")

    # side effects in expressions
    def x_SimpleAssignment(self, op):
        self.fail(op, "an assignment inside an expression: write it as a statement")

    x_CompoundAssignment = x_SimpleAssignment

    def x_Increment(self, op):
        self.fail(op, "`++`/`--` inside an expression: write it as a statement")

    x_Decrement = x_Increment

    # ------------------------------------------------------------ statements
    def block(self, op, ind):
        n = len(self.lines)
        if op is None:
            pass
        elif op.get("k") == "Block":
            for s in op.get("ops") or []:
                self.stmt(s, ind)
        else:
            self.stmt(op, ind)
        if len(self.lines) == n:
            self.emit(ind, "pass", op or {})

    def stmt(self, s, ind):
        if s.get("unsupported"):
            self.fail(s, s["unsupported"])
        k = s["k"]
        fn = getattr(self, "s_" + k, None)
        if fn is None:
            what = s.get("text") or k
            self.fail(s, f"statement `{what.splitlines()[0] if what else k}` ({k}) is not supported")
        fn(s, ind)

    def s_Block(self, s, ind):
        for x in s.get("ops") or []:
            self.stmt(x, ind)

    def s_Empty(self, s, ind):
        pass

    def s_VariableDeclarationGroup(self, s, ind):
        for d in s.get("decls") or []:
            if d.get("ref") not in (None, "None"):
                self.fail(s, "ref locals are not supported")
            py = self.declare(d["local"], d["name"], d["t"], s)
            if d.get("init") is not None:
                v = self.ex(d["init"])
                if v.t != d["t"]:
                    self.fail(s, f"`{d['name']}` is {d['t']} but is initialized with {v.t}")
                self.emit(ind, f"{py} = {v.text}", s)

    def s_ExpressionStatement(self, s, ind):
        x = s["x"]
        k = x.get("k")
        if k == "SimpleAssignment":
            if x.get("isref"):
                self.fail(x, "ref assignment")
            v = self.ex(x["value"])
            self.assign(x["target"], v, ind, x)
        elif k == "CompoundAssignment":
            self.compound(x, x["op"], x["value"], ind)
        elif k in ("Increment", "Decrement"):
            self.compound(x, "Add" if k == "Increment" else "Subtract", None, ind)
        elif k == "Invocation":
            self.fail(x, f"a call to {x.get('owner')}.{x.get('name')} as a statement: the kernel calls nothing")
        else:
            self.fail(x, f"expression statement `{x.get('text') or k}`")

    def target(self, t, node):
        """(Python target text, C# type, element array or None, index text or None)."""
        k = t.get("k")
        if k == "LocalReference":
            if t["local"] not in self.names:
                self.fail(node, f"`{t['name']}` is not a local this translation knows")
            return self.names[t["local"]], self.ltypes[t["local"]], None, None
        if k == "ParameterReference":
            p = self.params.get(t["name"])
            if p is None or p["array"]:
                self.fail(node, f"assigning the array parameter `{t['name']}`")
            return t["name"], p["t"], None, None
        if k == "ArrayElementReference":
            e = self.x_ArrayElementReference(t)
            name = self.array_param(t["arr"])
            return e.text, e.t, name, e.text[len(name):]
        self.fail(node, f"assigning to {k}")

    def assign(self, tgt, v, ind, node):
        text, t, _, _ = self.target(tgt, node)
        if v.t != t:
            self.fail(node, f"assigning {v.t} to {t}")
        if tgt.get("k") == "LocalReference" and tgt["local"] in self.deferred:
            self.fail(node, "internal: a deferred counter is assigned")
        self.emit(ind, f"{text} = {v.text}", node)

    def compound(self, x, kind, value_op, ind):
        if x.get("user"):
            self.fail(x, "user-defined operators are not supported")
        tgt = x["target"]
        text, t, arr, _ = self.target(tgt, x)
        checked = x.get("checked")
        if value_op is None:
            one = "1.0" if t == "double" else "1"
            value = E(one, "double" if t == "double" else ("int" if t == "byte" else t), (1, 1))
        else:
            value = self.ex(value_op)
        # deferred counters: n += v without wrapping, checked when the loop ends
        if tgt.get("k") == "LocalReference" and tgt["local"] in self.deferred and kind in ("Add", "Subtract"):
            sym = "+=" if kind == "Add" else "-="
            self.emit(ind, f"{text} {sym} {value.text}", x)
            return
        cur = E(text, t, RANGE.get(t))
        if tgt.get("k") == "LocalReference" and tgt["local"] in self.counters:
            cur.iv = self.counters[tgt["local"]]
        if arr is not None:
            cur.iv = RANGE.get(t)
        if t == "double":
            if value.t != "double":
                self.fail(x, f"{kind} of double and {value.t}")
            if kind in ARITH:
                self.emit(ind, f"{text} {ARITH[kind]}= {value.text}", x)
                return
            r = self.binary(kind, cur, value, "double", checked, x)
            self.emit(ind, f"{text} = {r.text}", x)
            return
        if t == "bool":
            if kind not in BITS:
                self.fail(x, f"{kind}= on bool")
            r = self.binary(kind, cur, value, "bool", checked, x)
            self.emit(ind, f"{text} = {r.text}", x)
            return
        if t not in RANGE:
            self.fail(x, f"{kind}= on {t}")
        optype = "int" if t == "byte" else t
        if kind in ("LeftShift", "RightShift", "UnsignedRightShift"):
            r = self.shift(kind, E(cur.text, optype, cur.iv), value, optype, x)
        else:
            if value.t != optype:
                self.fail(x, f"{kind}= of {t} with {value.t}")
            r = self.binary(kind, E(cur.text, optype, cur.iv), value, optype, checked, x)
        if t == "byte":
            r = E(f"({r.text} & 255)" if not checked else self.guard(r.text, U8), "byte", U8)
        self.emit(ind, f"{text} = {r.text}", x)

    def s_Return(self, s, ind):
        if s.get("x") is None:
            self.emit(ind, "return", s)
            return
        v = self.ex(s["x"])
        if v.t != self.ret_cs:
            self.fail(s, f"returns {v.t} from a method declared {self.ret_cs}")
        self.emit(ind, f"return {v.text}", s)

    def s_Throw(self, s, ind):
        self.emit(ind, "raise", s)

    def s_Conditional(self, s, ind):
        c = self.ex(s["cond"])
        if c.t != "bool":
            self.fail(s, "a condition that is not bool")
        self.emit(ind, f"if {c.text}:", s)
        self.block(s.get("then"), ind + 1)
        if s.get("else") is not None:
            self.emit(ind, "else:", s["else"])
            self.block(s["else"], ind + 1)

    def s_Branch(self, s, ind):
        kind = s.get("branch")
        if not self.loops:
            self.fail(s, f"`{kind.lower()}` outside a loop")
        loop = self.loops[-1]
        if kind == "Break":
            if s.get("target") != loop["exit"]:
                self.fail(s, "`break` out of a switch or to another loop")
            self.emit(ind, "break", s)
            return
        if kind == "Continue":
            if s.get("target") != loop["cont"]:
                self.fail(s, "`continue` to another loop")
            for st in loop.get("step") or []:
                self.stmt(st, ind)
            if loop.get("until") is not None:
                self.emit(ind, f"if not {loop['until']}:", s)
                self.emit(ind + 1, "break", s)
            self.emit(ind, "continue", s)
            return
        self.fail(s, f"`{kind}` (goto) is not supported")

    # loops
    def s_Loop(self, s, ind):
        if s.get("unsupported"):
            self.fail(s, s["unsupported"])
        fresh = self.defer(s)
        if "coll" in s:
            self.foreach(s, ind)
        elif "before" in s:
            self.for_loop(s, ind)
        elif "top" in s:
            self.while_loop(s, ind)
        else:
            self.fail(s, "this kind of loop is not supported")
        for lid in fresh:
            del self.deferred[lid]
            lo, hi = RANGE[self.ltypes[lid]]
            self.emit(ind, f"assert {lit(lo)} <= {self.names[lid]} <= {lit(hi)}", s)

    def defer(self, loop):
        """int/uint locals this loop only counts with ++ -- += -=: counted exactly, checked at the end."""
        uses = {}
        for n in walk(loop):
            if n.get("k") != "ExpressionStatement":
                continue
            x = n.get("x") or {}
            if x.get("k") in ("Increment", "Decrement", "CompoundAssignment") and not x.get("checked") \
                    and not x.get("user") and (x.get("target") or {}).get("k") == "LocalReference":
                if x["k"] == "CompoundAssignment" and x.get("op") not in ("Add", "Subtract"):
                    continue
                if x["k"] == "CompoundAssignment" and not (x.get("inconv") or {}).get("identity"):
                    continue
                lid = x["target"]["local"]
                uses[lid] = uses.get(lid, 0) + 1
        if not uses:
            return []
        total = {}
        for n in walk(loop):
            if n.get("k") == "LocalReference":
                total[n["local"]] = total.get(n["local"], 0) + 1
        decl = declared([loop])
        out = []
        for lid, c in uses.items():
            if lid in self.deferred or lid not in self.ltypes or self.ltypes[lid] not in ("int", "uint"):
                continue
            if total.get(lid) != c or lid in decl or lid in self.counters:
                continue
            self.deferred[lid] = self.ltypes[lid]
            out.append(lid)
        return out

    def push(self, s, **kw):
        d = {"cont": s.get("cont"), "exit": s.get("exit")}
        d.update(kw)
        self.loops.append(d)

    def foreach(self, s, ind):
        if s.get("async"):
            self.fail(s, "await foreach")
        coll = s["coll"]
        if coll.get("k") == "Conversion" and (coll.get("from") or "").endswith("[]") \
                and not (coll.get("conv") or {}).get("user"):
            coll = coll["x"]   # the array as IEnumerable: C# iterates the array itself
        name = self.array_param(coll)
        et = ELEM[self.params[name]["t"]]
        vt = s.get("vt")
        if vt != et and not (et in ("int", "byte") and vt in ("int", "long") and RANGE[vt][0] <= RANGE[et][0]):
            self.fail(s, f"foreach of {vt} over {self.params[name]['t']}")
        py = self.declare(s["var"], s["name"], vt, s)
        self.emit(ind, f"for {py} in {name}:", s)
        self.push(s)
        self.block(s.get("body"), ind + 1)
        self.loops.pop()

    def canonical(self, s):
        """(counter local, start op, bound op, inclusive) for `for (T i = a; i < b; i++)` with an invariant b."""
        before, cond, at_end = s.get("before") or [], s.get("cond"), s.get("atEnd") or []
        if len(before) != 1 or before[0].get("k") != "VariableDeclarationGroup" or len(before[0]["decls"]) != 1:
            return None
        d = before[0]["decls"][0]
        if d["t"] not in ("int", "long") or d.get("init") is None:
            return None
        if not cond or cond.get("k") != "BinaryOperator" or cond.get("op") not in ("LessThan", "LessThanOrEqual") \
                or cond.get("user"):
            return None
        left = unconv(cond["l"])
        if left.get("k") != "LocalReference" or left["local"] != d["local"] or cond["l"].get("t") != d["t"]:
            return None
        if len(at_end) != 1 or at_end[0].get("k") != "ExpressionStatement":
            return None
        x = at_end[0]["x"]
        tgt = x.get("target") or {}
        if tgt.get("k") != "LocalReference" or tgt["local"] != d["local"]:
            return None
        if not (x.get("k") == "Increment" or (x.get("k") == "CompoundAssignment" and x.get("op") == "Add"
                                               and (x.get("value") or {}).get("c") in ({"i": "1"},))):
            return None
        body_w = written([s.get("body")])
        if ("l", d["local"]) in body_w:
            return None
        bound = cond["r"]
        if refs(bound) & body_w:
            return None
        if any(n.get("k") == "ArrayElementReference" for n in walk(bound)) and stores_elements(s.get("body")):
            return None   # an element bound: read again on every iteration
        for n in walk(bound):
            if n.get("k") in ("Invocation", "FieldReference") and "c" not in n:
                return None
        return d, d["init"], bound, cond["op"] == "LessThanOrEqual"

    def for_loop(self, s, ind):
        can = self.canonical(s)
        if can:
            d, start_op, bound_op, inclusive = can
            start, bound = self.ex(start_op), self.ex(bound_op)
            t = d["t"]
            if start.t != t or bound.t != t:
                can = None
        if can:
            py = self.declare(d["local"], d["name"], t, s)
            rng = RANGE[t]
            si, bi = start.iv or rng, bound.iv or rng
            stop = bound.text
            if inclusive:
                self.emit(ind, f"assert {bound.text} != {lit(rng[1])}", s)  # i <= MaxValue never ends in C#
                stop = f"({bound.text} + 1)"
            hi = bi[1] if inclusive else bi[1] - 1
            self.counters[d["local"]] = (si[0], max(si[0], hi))
            ub = unconv(bound_op)
            if not inclusive and si[0] >= 0 and ub.get("k") == "PropertyReference" and ub.get("name") == "Length":
                self.inbounds[d["local"]] = self.array_param(ub["inst"])
            self.emit(ind, f"for {py} in range({start.text}, {stop}):", s)
            self.push(s)
            self.block(s.get("body"), ind + 1)
            self.loops.pop()
            self.counters.pop(d["local"], None)
            self.inbounds.pop(d["local"], None)
            return
        for b in s.get("before") or []:
            self.stmt(b, ind)
        cond = "True"
        if s.get("cond") is not None:
            c = self.ex(s["cond"])
            cond = c.text
        self.emit(ind, f"while {cond}:", s)
        self.push(s, step=s.get("atEnd") or [])
        n = len(self.lines)
        self.block(s.get("body"), ind + 1)
        for st in s.get("atEnd") or []:
            self.stmt(st, ind + 1)
        if len(self.lines) == n:
            self.emit(ind + 1, "pass", s)
        self.loops.pop()

    def while_loop(self, s, ind):
        c = self.ex(s["cond"]) if s.get("cond") is not None else E("True", "bool")
        text = f"(not {c.text})" if s.get("until") else c.text
        if s.get("top"):
            self.emit(ind, f"while {text}:", s)
            self.push(s)
            self.block(s.get("body"), ind + 1)
            self.loops.pop()
            return
        # do { body } while (cond);
        self.emit(ind, "while True:", s)
        self.push(s, until=text)
        self.block(s.get("body"), ind + 1)
        self.loops.pop()
        self.emit(ind + 1, f"if not {text}:", s)
        self.emit(ind + 2, "break", s)

    # ------------------------------------------------------------ the method
    def run(self):
        m = self.m
        params = []
        cs_params = []
        body = m.get("body")
        if m.get("body_error"):
            raise Unsupported(f"no typed tree: {m['body_error']}")
        all_written = written([body]) if body else set()
        for p in m.get("params") or []:
            name, t = p["name"], p["t"]
            if p.get("ref") not in (None, "None") or p.get("params"):
                raise Unsupported(f"parameter `{name}` is ref/out/in/params: not ported")
            if name in RESERVED or name.startswith(("_bfa", "__bfa", "bfa_")):
                raise Unsupported(f"parameter `{name}`: the name is reserved in BFA's lowering; rename it")
            if t in PARAM:
                ct = PARAM[t]
                self.params[name] = {"t": t, "array": False}
            elif t in ARRAY:
                mut = any(n.get("k") in ("SimpleAssignment", "CompoundAssignment", "Increment", "Decrement")
                          and (n.get("target") or {}).get("k") == "ArrayElementReference"
                          and unconv(n["target"]["arr"]).get("name") == name for n in walk(body))
                ct = ("mut_slice<" if mut else "slice<") + ARRAY[t] + ">"
                self.params[name] = {"t": t, "array": True}
                if ("p", name) in all_written:
                    raise Unsupported(f"array parameter `{name}` is reassigned")
            else:
                raise Unsupported(f"parameter `{name}` has type {t}: supported are int, long, double, bool, "
                                  "double[], long[], int[] and byte[]")
            params.append({"name": name, "type": ct})
            cs_params.append(t)
            self.used.add(name)
        ret_cs = m.get("ret")
        if ret_cs not in RETURNS:
            raise Unsupported(f"returns {ret_cs}: supported are int, long, uint, double, bool and void")
        if m.get("ret_ref") not in (None, "None"):
            raise Unsupported("returns by reference")
        if body is None:
            raise Unsupported("no typed tree for the body")
        self.ret_cs = ret_cs
        self.block(body, 1)
        pyname = re.sub(r"[^0-9A-Za-z_]", "_", m["name"])
        if pyname in RESERVED:
            pyname = "f_" + pyname
        out = [f"def {pyname}({', '.join(p['name'] for p in params)}):"]
        line_map = {1: m.get("line", 1)}
        for ind, text, line in self.lines:
            out.append("    " * ind + text)
            line_map[len(out)] = line
        return "\n".join(out) + "\n", params, RETURNS[ret_cs], line_map, {
            "cs_params": cs_params, "ret_cs": ret_cs, "consts": self.consts}


def translate(m):
    """(Python source, contract params, contract return type, line map, info) for a method dump."""
    return Translator(m).run()
