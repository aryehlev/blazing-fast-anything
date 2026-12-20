"""Java front-end: a static method, as javac parsed and attributed it, to the
annotated Python the shared lowering (bfa_lower) reads.

The runner parses the file with javac's own tree API (com.sun.source) and
attributes it, so every expression arrives with its Java type and every name
with what it refers to (local, parameter, constant field). This module
translates that tree, keeping Java's semantics explicit:

* `int` arithmetic wraps at 32 bits (`_bfa_wrap32`), `long` at 64 bits
  (`_bfa_wrap64`); where interval analysis shows an operation cannot wrap,
  the plain (checked) operation is kept. An `int` or `long` local that is
  only ever incremented and finally returned is summed exactly and wrapped
  once when returned: the same value modulo 2^32 or 2^64.
* `/` and `%` on integers truncate (`_bfa_tdiv`, `_bfa_tmod`); division by
  zero falls back, so Java throws its own ArithmeticException.
* doubles are IEEE binary64, one rounding per operation; `/` is `_bfa_fdiv`,
  `%` is C's fmod (Java's remainder), conversions are written out.
* an array index outside the array falls back (`xs[_bfa_ix(i)]`), so Java
  throws its own ArrayIndexOutOfBoundsException; plain `xs[i]` is used only
  for loop counters known to be non-negative.
* `byte` elements are loaded as 0..255 and sign-extended where Java reads
  them as signed; `b & 0xFF` reads the unsigned value directly.
* casts saturate the way Java's do ((int) of a double), or fall back.

Anything else (calls to other methods, strings, objects, fields that are not
compile-time constants, switch, try, labels, float/short/char arrays, ...) is
declined with the line and the reason.
"""

import keyword
import struct

I32 = (-(1 << 31), (1 << 31) - 1)
I64 = (-(1 << 63), (1 << 63) - 1)
RANGE = {"int": I32, "long": I64, "byte": (-128, 127), "short": (-(1 << 15), (1 << 15) - 1), "char": (0, 0xFFFF),
         "boolean": (0, 1)}
INTEGRAL = ("int", "long", "byte", "short", "char")
SCALARS = {"int": "i32", "long": "i64", "double": "f64", "boolean": "bool"}
ARRAYS = {"double[]": "f64", "long[]": "i64", "int[]": "i32", "byte[]": "u8"}
RETURNS = {"int": "i32", "long": "i64", "double": "f64", "boolean": "bool", "void": "void"}
MAX_LEN = (1 << 31) - 1
# Names the translation itself uses: a Java variable with one of them is renamed.
RESERVED = set(keyword.kwlist) | {"len", "range", "abs", "min", "max", "int", "float", "bool", "math", "sum",
                                  "True", "False", "None", "print"}
WRAP_KINDS = {"PLUS": "+", "MINUS": "-", "MULTIPLY": "*"}
BIT_KINDS = {"AND": "&", "OR": "|", "XOR": "^"}
CMP_KINDS = {"LESS_THAN": "<", "LESS_THAN_EQUAL": "<=", "GREATER_THAN": ">", "GREATER_THAN_EQUAL": ">=",
             "EQUAL_TO": "==", "NOT_EQUAL_TO": "!="}
COMPOUND = {"PLUS_ASSIGNMENT": "PLUS", "MINUS_ASSIGNMENT": "MINUS", "MULTIPLY_ASSIGNMENT": "MULTIPLY",
            "DIVIDE_ASSIGNMENT": "DIVIDE", "REMAINDER_ASSIGNMENT": "REMAINDER", "AND_ASSIGNMENT": "AND",
            "OR_ASSIGNMENT": "OR", "XOR_ASSIGNMENT": "XOR", "LEFT_SHIFT_ASSIGNMENT": "LEFT_SHIFT",
            "RIGHT_SHIFT_ASSIGNMENT": "RIGHT_SHIFT", "UNSIGNED_RIGHT_SHIFT_ASSIGNMENT": "UNSIGNED_RIGHT_SHIFT"}
INCDEC = {"PREFIX_INCREMENT": 1, "POSTFIX_INCREMENT": 1, "PREFIX_DECREMENT": -1, "POSTFIX_DECREMENT": -1}
MATH_OWNERS = ("java.lang.Math", "java.lang.StrictMath")


class Unsupported(Exception):
    pass


def bits_to_float(h):
    return struct.unpack("<d", struct.pack("<Q", int(h, 16)))[0]


def promote(*types):
    """Binary numeric promotion."""
    if "double" in types or "float" in types:
        return "double"
    if "long" in types:
        return "long"
    return "int"


def hull(a, b):
    return (min(a[0], b[0]), max(a[1], b[1]))


def fits(iv, t):
    lo, hi = RANGE[t]
    return iv is not None and lo <= iv[0] and iv[1] <= hi


class Var:
    def __init__(self, py, t, param=False):
        self.py = py
        self.t = t
        self.param = param
        self.u8raw = False      # holds a byte as 0..255 (Java reads it signed)
        self.acc = False        # summed exactly, wrapped once when returned
        self.counter = False    # a range() loop counter (never negative)
        self.iv = RANGE.get(t)


class Translator:
    def __init__(self, method, owner, lines):
        self.m = method
        self.owner = owner          # binary name of the declaring class
        self.lines = lines
        self.out = []               # (indent, text, java line)
        self.scopes = [{}]
        self.taken = set()
        self.loops = []             # [{"update": [nodes] or None, "kind": ...}]
        self.consts_used = {}       # "Owner.NAME" -> value
        self.special = {}           # py const name -> {"float": hex}
        self.mut = set()
        self.acc_names = set()
        self.ret = method["ret"]

    # ------------------------------------------------------------ utils
    def fail(self, node, msg):
        line = node.get("l") if isinstance(node, dict) else None
        raise Unsupported(f"line {line or self.m['line']}: {msg}")

    def emit(self, depth, text, node):
        self.out.append((depth, text, node.get("l") or self.m["line"]))

    def fresh(self, name):
        base = name if name not in RESERVED and not name.startswith("_bfa") else name + "_"
        py, k = base, 1
        while py in self.taken:
            py = f"{base}_{k}"
            k += 1
        self.taken.add(py)
        return py

    def declare(self, name, t, node, param=False):
        if any(name in s for s in self.scopes):
            self.fail(node, f"`{name}` shadows another variable")
        v = Var(self.fresh(name), t, param)
        v.acc = name in self.acc_names and not param and t in ("int", "long")
        self.scopes[-1][name] = v
        return v

    def lookup(self, name):
        for s in reversed(self.scopes):
            if name in s:
                return s[name]
        return None

    # ------------------------------------------------------- analysis
    def pre(self):
        """Which arrays are written, and which integer locals are accumulators: written only by
        `v = e`, `v += e`, `v -= e`, `v++`, `v--` statements (e integral, not reading v) and
        read only by `return v`."""
        cands, bad = set(), set()

        def walk(n, parent=None, ret=False):
            if isinstance(n, list):
                for x in n:
                    walk(x, parent)
                return
            if not isinstance(n, dict) or "k" not in n:
                return
            k = n["k"]
            if k == "ASSIGNMENT" or k in COMPOUND or k in INCDEC:
                tgt = n["e"] if k in INCDEC else n["var"]
                rhs = None if k in INCDEC else n["e"]
                while tgt["k"] == "PARENTHESIZED":
                    tgt = tgt["e"]
                if tgt["k"] == "ARRAY_ACCESS":
                    a = tgt["e"]
                    while a["k"] == "PARENTHESIZED":
                        a = a["e"]
                    if a["k"] == "IDENTIFIER":
                        self.mut.add(a["name"])
                    walk(tgt, k)
                elif tgt["k"] == "IDENTIFIER" and tgt.get("sym") == "LOCAL_VARIABLE":
                    nm = tgt["name"]
                    ok = parent == "EXPRESSION_STATEMENT" and (
                        k in ("ASSIGNMENT", "PLUS_ASSIGNMENT", "MINUS_ASSIGNMENT") or k in INCDEC)
                    if rhs is not None and (mentions(rhs, nm) or rhs.get("t") not in INTEGRAL):
                        ok = False
                    if not ok:
                        bad.add(nm)
                else:
                    walk(tgt, k)
                if rhs is not None:
                    walk(rhs, k)
                return
            if k == "IDENTIFIER":
                if n.get("sym") == "LOCAL_VARIABLE" and not ret:
                    bad.add(n["name"])
                return
            if k == "RETURN" and n.get("e") is not None:
                e = n["e"]
                while e["k"] == "PARENTHESIZED":
                    e = e["e"]
                walk(e, k, ret=True)
                return
            if k == "VARIABLE":
                (cands if n.get("t") in ("int", "long") else bad).add(n["name"])
            for key, x in n.items():
                if key not in ("k", "l", "t") and isinstance(x, (dict, list)):
                    walk(x, k)

        walk(self.m["body"])
        self.acc_names = cands - bad

    def interval(self, e):
        k = e["k"]
        t = e.get("t")
        if k == "PARENTHESIZED":
            return self.interval(e["e"])
        if k in ("INT_LITERAL", "LONG_LITERAL", "CHAR_LITERAL"):
            return (e["v"], e["v"])
        c = self.const_of(e)
        if c is not None and isinstance(c, int) and not isinstance(c, bool):
            return (c, c)
        if k == "IDENTIFIER":
            v = self.lookup(e["name"])
            if v is not None and v.iv is not None and not v.acc:
                return v.iv
        if k == "MEMBER_SELECT" and e["name"] == "length" and e["e"].get("t", "").endswith("[]"):
            return (0, MAX_LEN)
        if k == "ARRAY_ACCESS" and t in RANGE:
            return RANGE[t]
        if k == "TYPE_CAST" and t in ("long", "int") and e["e"].get("t") in INTEGRAL:
            iv = self.interval(e["e"])
            return iv if fits(iv, t) else RANGE[t]
        if k in ("PLUS", "MINUS", "MULTIPLY") and t in ("int", "long"):
            a, b = self.interval(e["a"]), self.interval(e["b"])
            if k == "PLUS":
                r = (a[0] + b[0], a[1] + b[1])
            elif k == "MINUS":
                r = (a[0] - b[1], a[1] - b[0])
            else:
                ps = [a[0] * b[0], a[0] * b[1], a[1] * b[0], a[1] * b[1]]
                r = (min(ps), max(ps))
            return r if fits(r, t) else RANGE[t]
        if k == "AND" and t in ("int", "long"):
            for x, y in ((e["a"], e["b"]), (e["b"], e["a"])):
                c = self.int_value(x)
                if c is not None and c >= 0:
                    return (0, c)
        if k == "REMAINDER" and t in ("int", "long"):
            c = self.int_value(e["b"])
            a = self.interval(e["a"])
            if c is not None and c != 0:
                m = abs(c) - 1
                return (0 if a[0] >= 0 else -m, m if a[1] > 0 else 0)
        return RANGE.get(t, (None, None)) if t in RANGE else None

    def int_value(self, e):
        while e["k"] == "PARENTHESIZED":
            e = e["e"]
        if e["k"] in ("INT_LITERAL", "LONG_LITERAL", "CHAR_LITERAL"):
            return e["v"]
        c = self.const_of(e)
        return c if isinstance(c, int) and not isinstance(c, bool) else None

    def const_of(self, e):
        """The value of a compile-time constant field, or None."""
        if e["k"] in ("IDENTIFIER", "MEMBER_SELECT") and e.get("const") is not None:
            c = e["const"]
            if c["t"] == "double":
                return bits_to_float(c["v"])
            if c["t"] in ("float", "java.lang.String"):
                return None
            return c["v"]
        return None

    # ---------------------------------------------------- expressions
    def lit_float(self, x):
        if x != x:
            name = "_bfa_c_nan"
            self.special[name] = {"float": "nan"}
            return name
        if x in (float("inf"), float("-inf")):
            return "1e309" if x > 0 else "(-1e309)"
        r = repr(x)
        return f"({r})" if r.startswith("-") else r

    def lit_int(self, v):
        if v == I64[0]:
            return "(-9223372036854775807 - 1)"
        return f"({v})" if v < 0 else str(v)

    def ex(self, e, wrap=None):
        """(python, java type) for the value of e. wrap: the width ("int"/"long") an enclosing
        wrapping operation already reduces to; e's own + - * may then skip their wrap."""
        k = e["k"]
        t = e.get("t")
        if k == "PARENTHESIZED":
            return self.ex(e["e"], wrap)
        h = getattr(self, "x_" + k, None)
        if k.endswith("_LITERAL"):
            return self.literal(e)
        c = self.const_of(e)
        if c is not None:
            owner = e.get("owner", "")
            self.consts_used[f"{owner}.{e['name']}"] = c
            return (self.lit_float(c) if isinstance(c, float) else ("True" if c is True else "False")
                    if isinstance(c, bool) else self.lit_int(c)), e["const"]["t"]
        if k in WRAP_KINDS or k in ("DIVIDE", "REMAINDER") or k in BIT_KINDS or k in CMP_KINDS \
                or k in ("LEFT_SHIFT", "RIGHT_SHIFT", "UNSIGNED_RIGHT_SHIFT", "CONDITIONAL_AND", "CONDITIONAL_OR"):
            return self.binary(e, wrap)
        if h is None:
            self.fail(e, f"{k.lower().replace('_', ' ')} is not supported")
        return h(e, wrap) if k in ("UNARY_MINUS",) else h(e)

    def literal(self, e):
        k = e["k"]
        if k in ("INT_LITERAL", "LONG_LITERAL"):
            return self.lit_int(e["v"]), "int" if k == "INT_LITERAL" else "long"
        if k == "CHAR_LITERAL":
            return str(e["v"]), "char"
        if k == "DOUBLE_LITERAL":
            return self.lit_float(bits_to_float(e["v"])), "double"
        if k == "BOOLEAN_LITERAL":
            return ("True" if e["v"] else "False"), "boolean"
        self.fail(e, f"{k.lower().replace('_', ' ')} (only int, long, double, char and boolean values)")

    def conv(self, py, src, dst, node):
        """Java's widening (or explicit narrowing) conversion of a value."""
        if src == dst:
            return py
        if src == "boolean" or dst == "boolean":
            self.fail(node, f"conversion from {src} to {dst}")
        if dst == "double":
            if src in INTEGRAL:
                try:
                    v = int(py.strip("()"))
                    return self.lit_float(float(v))
                except ValueError:
                    return f"float({py})"
            self.fail(node, f"{src} values (only int, long, double, byte and boolean)")
        if src == "double":
            if dst == "long":
                return f"int({py})"     # exact, or a fallback where Java would saturate
            if dst == "int":
                return f"max(-2147483648, min(2147483647, int({py})))"
            if dst in ("byte", "short", "char"):
                return self.conv(self.conv(py, "double", "int", node), "int", dst, node)
            self.fail(node, f"conversion to {dst}")
        if src not in INTEGRAL or dst not in INTEGRAL:
            self.fail(node, f"conversion from {src} to {dst}")
        if dst == "long" or (dst == "int" and src in ("byte", "short", "char")):
            return py
        if dst == "int":
            return f"_bfa_wrap32({py})"
        if dst == "byte":
            return f"(((({py}) & 255) ^ 128) - 128)"
        if dst == "short":
            return f"(((({py}) & 65535) ^ 32768) - 32768)"
        if dst == "char":
            return f"(({py}) & 65535)"
        self.fail(node, f"conversion from {src} to {dst}")

    def num(self, e, t, wrap=None):
        py, st = self.ex(e, wrap if e.get("t") == t else None)
        return self.conv(py, st, t, e)

    def x_IDENTIFIER(self, e):
        v = self.lookup(e["name"])
        if v is None:
            sym = e.get("sym")
            what = "field" if sym == "FIELD" else (sym or "name").lower()
            self.fail(e, f"reads {what} `{e['name']}` (only parameters, locals and compile-time constants)")
        if v.t.endswith("[]"):
            self.fail(e, f"uses array `{e['name']}` as a value (only indexing, .length and for-each)")
        if v.u8raw:
            return f"(({v.py} ^ 128) - 128)", "byte"
        return v.py, v.t

    def x_MEMBER_SELECT(self, e):
        if e["name"] == "length" and e["e"].get("t", "").endswith("[]"):
            return f"len({self.array(e['e'])['py']})", "int"
        self.fail(e, f"reads `{e['name']}` of an object (only array .length and compile-time constants)")

    def array(self, e):
        while e["k"] == "PARENTHESIZED":
            e = e["e"]
        if e["k"] != "IDENTIFIER":
            self.fail(e, "an array that is not a parameter")
        v = self.lookup(e["name"])
        if v is None or not v.param or not v.t.endswith("[]"):
            self.fail(e, f"array `{e['name']}` is not a parameter")
        return {"py": v.py, "t": v.t, "elem": v.t[:-2], "name": e["name"]}

    def index(self, e):
        while e["k"] == "PARENTHESIZED":
            e = e["e"]
        if e["k"] == "IDENTIFIER":
            v = self.lookup(e["name"])
            if v is not None and v.counter:
                return v.py
        py, t = self.ex(e)
        if t not in ("int", "short", "char", "byte"):
            self.fail(e, f"index of type {t}")
        return f"_bfa_ix({py})"

    def element(self, e):
        a = self.array(e["e"])
        return f"{a['py']}[{self.index(e['i'])}]", a

    def x_ARRAY_ACCESS(self, e):
        py, a = self.element(e)
        if a["elem"] == "byte":
            return f"(({py} ^ 128) - 128)", "byte"
        return py, a["elem"]

    def unsigned_byte(self, e):
        """`x & 0xFF` where x is a byte read: the raw 0..255 value, or None."""
        for x, y in ((e["a"], e["b"]), (e["b"], e["a"])):
            if self.int_value(y) == 0xFF:
                while x["k"] == "PARENTHESIZED":
                    x = x["e"]
                if x["k"] == "IDENTIFIER":
                    v = self.lookup(x["name"])
                    if v is not None and v.u8raw:
                        return v.py
                if x["k"] == "ARRAY_ACCESS" and x.get("t") == "byte":
                    return self.element(x)[0]
        return None

    def binary(self, e, wrap=None):
        k, t = e["k"], e["t"]
        a, b = e["a"], e["b"]
        ta, tb = a.get("t"), b.get("t")
        if k in ("CONDITIONAL_AND", "CONDITIONAL_OR"):
            op = "and" if k == "CONDITIONAL_AND" else "or"
            return f"({self.num(a, 'boolean')} {op} {self.num(b, 'boolean')})", "boolean"
        if k in CMP_KINDS:
            if ta == "boolean" and tb == "boolean":
                return f"({self.num(a, 'boolean')} {CMP_KINDS[k]} {self.num(b, 'boolean')})", "boolean"
            if ta not in INTEGRAL + ("double",) or tb not in INTEGRAL + ("double",):
                self.fail(e, f"comparison of {ta} and {tb}")
            p = promote(ta, tb)
            return f"({self.num(a, p)} {CMP_KINDS[k]} {self.num(b, p)})", "boolean"
        if t == "boolean":
            if k in BIT_KINDS:
                return f"({self.num(a, 'boolean')} {BIT_KINDS[k]} {self.num(b, 'boolean')})", "boolean"
            self.fail(e, f"operator {k.lower()} on booleans")
        if t not in ("int", "long", "double"):
            self.fail(e, f"{k.lower().replace('_', ' ')} producing {t} (only int, long and double arithmetic)")
        if k in ("LEFT_SHIFT", "RIGHT_SHIFT", "UNSIGNED_RIGHT_SHIFT"):
            return self.shift(e), t
        if t == "double":
            x, y = self.num(a, "double"), self.num(b, "double")
            if k in WRAP_KINDS:
                return f"({x} {WRAP_KINDS[k]} {y})", t
            if k == "DIVIDE":
                return f"_bfa_fdiv({x}, {y})", t
            if k == "REMAINDER":
                return f"_bfa_cfmod({x}, {y})", t
            self.fail(e, f"operator {k.lower()} on doubles")
        if k in BIT_KINDS:
            if k == "AND":
                raw = self.unsigned_byte(e)
                if raw is not None:
                    return raw, t
            return f"({self.num(a, t)} {BIT_KINDS[k]} {self.num(b, t)})", t
        if k in WRAP_KINDS:
            if fits(self.raw_interval(e), t):
                return f"({self.num(a, t)} {WRAP_KINDS[k]} {self.num(b, t)})", t
            # the enclosing wrap (or this one) reduces the whole tree: operands may skip theirs
            inner = f"({self.num(a, t, t)} {WRAP_KINDS[k]} {self.num(b, t, t)})"
            return (inner if wrap == t else f"_bfa_wrap{32 if t == 'int' else 64}({inner})"), t
        c = self.int_value(b)
        if k in ("DIVIDE", "REMAINDER") and c is not None and c > 1 and c & (c - 1) == 0:
            # by a power of two: round toward zero with a shift (exact; no division instruction)
            x, sh = self.num(a, t), c.bit_length() - 1
            q = f"(({x} + (({x} >> 63) & {c - 1})) >> {sh})"
            return (q if k == "DIVIDE" else f"({x} - ({q} << {sh}))"), t
        if k == "DIVIDE":
            q = f"_bfa_tdiv({self.num(a, t)}, {self.num(b, t)})"
            if t == "int" and self.interval(a)[0] <= I32[0] and self.interval(b)[0] <= -1 <= self.interval(b)[1]:
                return f"_bfa_wrap32({q})", t
            return q, t
        if k == "REMAINDER":
            return f"_bfa_tmod({self.num(a, t)}, {self.num(b, t)})", t
        self.fail(e, f"operator {k.lower()}")

    def raw_interval(self, e):
        """The exact range of a + - * before any wrap."""
        a, b = self.interval(e["a"]), self.interval(e["b"])
        if a is None or b is None or a[0] is None or b[0] is None:
            return None
        k = e["k"]
        if k == "PLUS":
            return (a[0] + b[0], a[1] + b[1])
        if k == "MINUS":
            return (a[0] - b[1], a[1] - b[0])
        ps = [a[0] * b[0], a[0] * b[1], a[1] * b[0], a[1] * b[1]]
        return (min(ps), max(ps))

    def shift(self, e):
        k, t = e["k"], e["t"]
        bits = 32 if t == "int" else 64
        x = self.num(e["a"], t)
        c = self.int_value(e["b"])
        if c is not None:
            n = c & (bits - 1)
            s = str(n)
        else:
            n = None
            s = f"({self.num(e['b'], promote(e['b'].get('t')))} & {bits - 1})"
        if k == "RIGHT_SHIFT":
            return f"({x} >> {s})" if n != 0 else x
        if k == "LEFT_SHIFT":
            if n == 0:
                return x
            return f"_bfa_wrap{bits}(({x} << {s}))"
        # >>>
        if t == "int":
            return f"_bfa_wrap32((({x} & 4294967295) >> {s}))"
        if n is None:
            self.fail(e, "`>>>` on long by a variable amount")
        if n == 0:
            return x
        return f"(({x} >> {n}) & {(1 << (64 - n)) - 1})"

    def x_UNARY_MINUS(self, e, wrap=None):
        t = e["t"]
        if t == "double":
            return f"(-{self.num(e['e'], t)})", t
        if t not in ("int", "long"):
            self.fail(e, f"negation of {t}")
        iv = self.interval(e["e"])
        if iv is not None and iv[0] is not None and fits((-iv[1], -iv[0]), t) or wrap == t:
            return f"(-{self.num(e['e'], t, t if wrap == t else None)})", t
        return f"_bfa_wrap{32 if t == 'int' else 64}((-{self.num(e['e'], t, t)}))", t

    def x_UNARY_PLUS(self, e):
        return self.num(e["e"], e["t"]), e["t"]

    def x_BITWISE_COMPLEMENT(self, e):
        if e["t"] not in ("int", "long"):
            self.fail(e, f"~ on {e['t']}")
        return f"(~{self.num(e['e'], e['t'])})", e["t"]

    def x_LOGICAL_COMPLEMENT(self, e):
        return f"(not {self.num(e['e'], 'boolean')})", "boolean"

    def x_CONDITIONAL_EXPRESSION(self, e):
        t = e["t"]
        if t not in SCALARS and t not in ("byte", "short", "char"):
            self.fail(e, f"conditional expression of type {t}")
        return f"({self.num(e['a'], t)} if {self.num(e['c'], 'boolean')} else {self.num(e['b'], t)})", t

    def x_TYPE_CAST(self, e):
        dst = e["t"]
        py, src = self.ex(e["e"])
        if dst == "float" or src == "float":
            self.fail(e, "float (single precision) values")
        return self.conv(py, src, dst, e), dst

    def x_METHOD_INVOCATION(self, e):
        owner, name, sig = e.get("owner"), e.get("name"), e.get("sig") or []
        args = e.get("args") or []
        t = e.get("t")
        if owner in MATH_OWNERS:
            if name == "abs" and len(args) == 1 and t in ("int", "long", "double"):
                v = self.num(args[0], t)
                return (f"_bfa_wrap32(abs({v}))" if t == "int" else f"abs({v})"), t
            if name == "sqrt" and t == "double":
                return f"math.sqrt({self.num(args[0], 'double')})", t
            if name in ("min", "max") and t in ("int", "long") and len(args) == 2:
                return f"{name}({self.num(args[0], t)}, {self.num(args[1], t)})", t
            if name == "floor" and t == "double":
                return f"_bfa_ffloor({self.num(args[0], 'double')})", t
            if name == "ceil" and t == "double":
                return f"_bfa_fceil({self.num(args[0], 'double')})", t
            if name in ("min", "max") and t == "double":
                self.fail(e, f"Math.{name} on doubles (NaN and -0.0 rules differ from a plain comparison)")
        if owner == "java.lang.Double" and name in ("isNaN", "isInfinite", "isFinite") and sig == ["double"]:
            fn = {"isNaN": "isnan", "isInfinite": "isinf", "isFinite": "isfinite"}[name]
            return f"math.{fn}({self.num(args[0], 'double')})", "boolean"
        where = f"{owner.rsplit('.', 1)[-1]}." if owner else ""
        self.fail(e, f"calls {where}{name}() (only Math.abs/sqrt/floor/ceil, Math.min/max on integers and "
                     "Double.isNaN/isInfinite/isFinite)")

    # ----------------------------------------------------- statements
    def block(self, stmts, depth):
        n0 = len(self.out)
        self.scopes.append({})
        for s in stmts:
            self.stmt(s, depth)
        self.scopes.pop()
        if len(self.out) == n0:
            self.out.append((depth, "pass", self.out[-1][2] if self.out else self.m["line"]))

    def body_of(self, s):
        return s["s"] if s["k"] == "BLOCK" else [s]

    def stmt(self, s, depth):
        k = s["k"]
        h = getattr(self, "s_" + k, None)
        if h is None:
            self.fail(s, f"{k.lower().replace('_', ' ')} statements are not supported")
        h(s, depth)

    def s_BLOCK(self, s, depth):
        if s.get("static"):
            self.fail(s, "static block")
        self.scopes.append({})
        for x in s["s"]:
            self.stmt(x, depth)
        self.scopes.pop()

    def s_EMPTY_STATEMENT(self, s, depth):
        pass

    def s_VARIABLE(self, s, depth):
        t = s["t"]
        if t not in SCALARS and t not in ("byte", "short", "char"):
            self.fail(s, f"local `{s['name']}` of type {t} (only int, long, double, boolean, byte, short, char)")
        init = s.get("init")
        py = self.num(init, t) if init is not None else None
        v = self.declare(s["name"], t, s)
        if py is not None:
            self.emit(depth, f"{v.py} = {py}", s)

    def s_EXPRESSION_STATEMENT(self, s, depth):
        e = s["e"]
        k = e["k"]
        if k == "ASSIGNMENT":
            self.assign(e["var"], e["e"], depth, s)
        elif k in COMPOUND:
            self.compound(e["var"], COMPOUND[k], e["e"], depth, s)
        elif k in INCDEC:
            one = {"k": "INT_LITERAL", "l": e["l"], "t": "int", "v": 1}
            self.compound(e["e"], "PLUS" if INCDEC[k] > 0 else "MINUS", one, depth, s)
        elif k == "METHOD_INVOCATION":
            self.fail(s, f"calls {e.get('name')}() as a statement (only side-effect-free arithmetic is lowered)")
        else:
            self.fail(s, f"expression statement {k.lower()}")

    def target(self, v_node):
        while v_node["k"] == "PARENTHESIZED":
            v_node = v_node["e"]
        if v_node["k"] == "IDENTIFIER":
            v = self.lookup(v_node["name"])
            if v is None:
                self.fail(v_node, f"assigns `{v_node['name']}`, which is not a local or parameter")
            if v.t.endswith("[]"):
                self.fail(v_node, f"reassigns array `{v_node['name']}`")
            if v.u8raw:
                self.fail(v_node, f"assigns the for-each variable `{v_node['name']}`")
            return v, None
        if v_node["k"] == "ARRAY_ACCESS":
            py, a = self.element(v_node)
            return None, (py, a)
        self.fail(v_node, "assignment to something other than a local or an array element")

    def store_value(self, py, elem):
        return f"({py} & 255)" if elem == "byte" else py

    def assign(self, var, e, depth, s):
        v, el = self.target(var)
        if v is not None:
            self.emit(depth, f"{v.py} = {self.num(e, v.t)}", s)
        else:
            py, a = el
            self.emit(depth, f"{py} = {self.store_value(self.num(e, a['elem']), a['elem'])}", s)

    def compound(self, var, op, e, depth, s):
        v, el = self.target(var)
        vt = v.t if v is not None else el[1]["elem"]
        et = e.get("t")
        if v is not None and v.acc and op in ("PLUS", "MINUS"):
            self.emit(depth, f"{v.py} {WRAP_KINDS[op]}= {self.num(e, promote(et))}", s)
            return
        if vt == "boolean" or et == "boolean":
            if not (vt == et == "boolean" and op in BIT_KINDS):
                self.fail(s, "compound assignment on booleans")
            pt = "boolean"
        elif op in ("LEFT_SHIFT", "RIGHT_SHIFT", "UNSIGNED_RIGHT_SHIFT"):
            pt = promote(vt)
        else:
            pt = promote(vt, et)
        if vt == "double" and op in WRAP_KINDS:
            # `x op= e` on doubles: one IEEE operation (and the form vector map loops recognise)
            dst = v.py if v is not None else el[0]
            self.emit(depth, f"{dst} {WRAP_KINDS[op]}= {self.num(e, 'double')}", s)
            return
        node = {"k": op, "l": s["l"], "t": pt, "a": dict(var, t=vt), "b": e}
        py, t = self.binary(node)
        value = self.conv(py, t, vt, s)
        if v is not None:
            self.emit(depth, f"{v.py} = {value}", s)
        else:
            self.emit(depth, f"{el[0]} = {self.store_value(value, vt)}", s)

    def s_IF(self, s, depth):
        self.emit(depth, f"if {self.num(s['c'], 'boolean')}:", s)
        self.block(self.body_of(s["then"]), depth + 1)
        if s.get("else") is not None:
            self.emit(depth, "else:", s["else"])
            self.block(self.body_of(s["else"]), depth + 1)

    def s_WHILE_LOOP(self, s, depth):
        self.emit(depth, f"while {self.num(s['c'], 'boolean')}:", s)
        self.loops.append({"kind": "while", "update": None})
        self.block(self.body_of(s["body"]), depth + 1)
        self.loops.pop()

    def s_DO_WHILE_LOOP(self, s, depth):
        self.emit(depth, "while True:", s)
        self.loops.append({"kind": "do", "update": None})
        self.scopes.append({})
        for x in self.body_of(s["body"]):
            self.stmt(x, depth + 1)
        self.scopes.pop()
        self.loops.pop()
        self.emit(depth + 1, f"if not {self.num(s['c'], 'boolean')}:", s)
        self.emit(depth + 2, "break", s)

    def s_BREAK(self, s, depth):
        if s.get("label"):
            self.fail(s, "labelled break")
        self.emit(depth, "break", s)

    def s_CONTINUE(self, s, depth):
        if s.get("label"):
            self.fail(s, "labelled continue")
        if not self.loops:
            self.fail(s, "continue outside a loop")
        loop = self.loops[-1]
        if loop["kind"] == "do":
            self.fail(s, "continue in a do-while loop")
        for u in loop["update"] or []:
            self.s_EXPRESSION_STATEMENT({"k": "EXPRESSION_STATEMENT", "l": s["l"], "e": u}, depth)
        self.emit(depth, "continue", s)

    def s_THROW(self, s, depth):
        self.emit(depth, "raise ValueError", s)

    def s_RETURN(self, s, depth):
        e = s.get("e")
        if e is None:
            self.emit(depth, "return", s)
            return
        x = e
        while x["k"] == "PARENTHESIZED":
            x = x["e"]
        if x["k"] == "IDENTIFIER":
            v = self.lookup(x["name"])
            if v is not None and v.acc:
                # the exact sum, reduced once: Java's wrapped value
                py = f"_bfa_wrap32({v.py})" if v.t == "int" else v.py
                self.emit(depth, f"return {self.conv(py, v.t, self.ret, s)}", s)
                return
        self.emit(depth, f"return {self.num(e, self.ret)}", s)

    def s_ENHANCED_FOR_LOOP(self, s, depth):
        a = self.array(s["e"])
        var = s["var"]
        vt, et = var["t"], a["elem"]
        self.scopes.append({})
        v = self.declare(var["name"], vt, var)
        if vt == et and et != "byte":
            self.emit(depth, f"for {v.py} in {a['py']}:", s)
            v.iv = RANGE.get(vt)
        elif vt == et == "byte":
            self.emit(depth, f"for {v.py} in {a['py']}:", s)
            v.u8raw = True
            v.iv = (-128, 127)
        else:
            raw = self.fresh("_e" + var["name"])
            self.emit(depth, f"for {raw} in {a['py']}:", s)
            val = f"(({raw} ^ 128) - 128)" if et == "byte" else raw
            self.emit(depth + 1, f"{v.py} = {self.conv(val, et, vt, s)}", s)
        self.loops.append({"kind": "for", "update": None})
        self.block(self.body_of(s["body"]), depth + 1)
        self.loops.pop()
        self.scopes.pop()

    def s_FOR_LOOP(self, s, depth):
        self.scopes.append({})
        if self.range_for(s, depth):
            self.scopes.pop()
            return
        for x in s.get("init") or []:
            self.stmt(x, depth)
        c = s.get("c")
        self.emit(depth, f"while {self.num(c, 'boolean') if c is not None else 'True'}:", s)
        updates = [u["e"] for u in s.get("update") or []]
        self.loops.append({"kind": "for", "update": updates})
        self.scopes.append({})
        n0 = len(self.out)
        for x in self.body_of(s["body"]):
            self.stmt(x, depth + 1)
        self.scopes.pop()
        self.loops.pop()
        for u in updates:
            self.s_EXPRESSION_STATEMENT({"k": "EXPRESSION_STATEMENT", "l": u["l"], "e": u}, depth + 1)
        if len(self.out) == n0:
            self.emit(depth + 1, "pass", s)
        self.scopes.pop()

    def range_for(self, s, depth):
        """`for (int i = a; i < b; i++)` and its relatives as range(): i is not assigned in the
        body and b does not change, so the loop runs exactly over range's values."""
        init, c, upd = s.get("init") or [], s.get("c"), s.get("update") or []
        if len(init) != 1 or init[0]["k"] != "VARIABLE" or init[0].get("init") is None or c is None \
                or len(upd) != 1:
            return False
        iv = init[0]
        name, t = iv["name"], iv["t"]
        if t not in ("int", "long"):
            return False
        while c["k"] == "PARENTHESIZED":
            c = c["e"]
        if c["k"] not in CMP_KINDS or c["k"] in ("EQUAL_TO", "NOT_EQUAL_TO"):
            return False
        lhs, rhs, op = c["a"], c["b"], c["k"]
        if not (lhs["k"] == "IDENTIFIER" and lhs["name"] == name):
            return False
        u = upd[0]["e"]
        step = None
        if u["k"] in INCDEC and u["e"]["k"] == "IDENTIFIER" and u["e"]["name"] == name:
            step = INCDEC[u["k"]]
        elif u["k"] in ("PLUS_ASSIGNMENT", "MINUS_ASSIGNMENT") and u["var"]["k"] == "IDENTIFIER" \
                and u["var"]["name"] == name:
            cv = self.int_value(u["e"])
            if cv is None or cv == 0:
                return False
            step = cv if u["k"] == "PLUS_ASSIGNMENT" else -cv
        if step is None or step == 0:
            return False
        if assigns(s["body"], name) or rhs.get("t") not in INTEGRAL:
            return False
        if not self.invariant(rhs, s["body"]):
            return False
        lim = self.interval(rhs)
        lo_t, hi_t = RANGE[t]
        if step > 0 and op in ("LESS_THAN", "LESS_THAN_EQUAL"):
            # i += step never wraps before the test fails
            top = lim[1] + (1 if op == "LESS_THAN_EQUAL" else 0)
            if top - 1 + step > hi_t:
                return False
            stop = self.num(rhs, t) if op == "LESS_THAN" else f"({self.num(rhs, t)} + 1)"
        elif step < 0 and op in ("GREATER_THAN", "GREATER_THAN_EQUAL"):
            bottom = lim[0] - (1 if op == "GREATER_THAN_EQUAL" else 0)
            if bottom + 1 + step < lo_t:
                return False
            stop = self.num(rhs, t) if op == "GREATER_THAN" else f"({self.num(rhs, t)} - 1)"
        else:
            return False
        start = self.num(iv["init"], t)
        a_iv = self.interval(iv["init"])
        v = self.declare(name, t, iv)
        # the values the counter takes (when the loop runs at all)
        if step > 0:
            v.iv = (a_iv[0], lim[1] - (1 if op == "LESS_THAN" else 0))
        else:
            v.iv = (lim[0] + (1 if op == "GREATER_THAN" else 0), a_iv[1])
        v.counter = v.iv[0] >= 0
        if step == 1:
            self.emit(depth, f"for {v.py} in range({start}, {stop}):", s)
        else:
            self.emit(depth, f"for {v.py} in range({start}, {stop}, {self.lit_int(step)}):", s)
        self.loops.append({"kind": "for", "update": None})
        self.block(self.body_of(s["body"]), depth + 1)
        self.loops.pop()
        return True

    def invariant(self, e, body):
        """Does e have the same value on every iteration of body?"""
        ok = True

        def walk(x):
            nonlocal ok
            if isinstance(x, list):
                for y in x:
                    walk(y)
                return
            if not isinstance(x, dict) or "k" not in x:
                return
            k = x["k"]
            if k == "IDENTIFIER" and x.get("sym") in ("LOCAL_VARIABLE", "PARAMETER") and assigns(body, x["name"]):
                ok = False
            elif k == "ARRAY_ACCESS" or k == "METHOD_INVOCATION":
                ok = False
            for key, y in x.items():
                if key not in ("k", "l", "t") and isinstance(y, (dict, list)):
                    walk(y)
        walk(e)
        return ok

    # ----------------------------------------------------------- driver
    def translate(self):
        m = self.m
        params = []
        for p in m["params"]:
            t = p["t"]
            if t in SCALARS:
                ty = SCALARS[t]
            elif t in ARRAYS:
                ty = "slice<" + ARRAYS[t] + ">"
            else:
                self.fail(m, f"parameter `{p['name']}` has type {t} (int, long, double, boolean, or an array of "
                             "double, long, int or byte)")
            if p["name"] in RESERVED or p["name"].startswith("_bfa"):
                self.fail(m, f"parameter name `{p['name']}` is reserved in the translation; rename it")
            params.append({"name": p["name"], "type": ty, "t": t})
        if m["ret"] not in RETURNS:
            self.fail(m, f"returns {m['ret']} (int, long, double, boolean or void)")
        self.pre()
        for p in params:
            if p["t"] in ARRAYS and p["name"] in self.mut:
                p["type"] = "mut_" + p["type"]
            v = self.declare(p["name"], p["t"], m, param=True)
            v.acc = False
        self.block(m["body"]["s"], 1)
        names = ", ".join(self.lookup(p["name"]).py for p in params)
        lines = [f"def kernel({names}):"]
        line_map = {1: m["line"]}
        for depth, text, jl in self.out:
            lines.append("    " * depth + text)
            line_map[len(lines)] = jl
        py = "\n".join(lines) + "\n"
        return py, [{"name": p["name"], "type": p["type"]} for p in params], RETURNS[m["ret"]], line_map


def mentions(node, name):
    found = False

    def walk(x):
        nonlocal found
        if isinstance(x, list):
            for y in x:
                walk(y)
        elif isinstance(x, dict):
            if x.get("k") == "IDENTIFIER" and x.get("name") == name and x.get("sym") == "LOCAL_VARIABLE":
                found = True
            for key, y in x.items():
                if key not in ("k", "l", "t") and isinstance(y, (dict, list)):
                    walk(y)
    walk(node)
    return found


def assigns(node, name):
    """Is the local or parameter `name` written anywhere in node?"""
    found = False

    def walk(x):
        nonlocal found
        if isinstance(x, list):
            for y in x:
                walk(y)
        elif isinstance(x, dict):
            k = x.get("k")
            tgt = None
            if k == "ASSIGNMENT" or k in COMPOUND:
                tgt = x.get("var")
            elif k in INCDEC:
                tgt = x.get("e")
            while tgt is not None and tgt.get("k") == "PARENTHESIZED":
                tgt = tgt["e"]
            if tgt is not None and tgt.get("k") == "IDENTIFIER" and tgt.get("name") == name:
                found = True
            for key, y in x.items():
                if key not in ("k", "l", "t") and isinstance(y, (dict, list)):
                    walk(y)
    walk(node)
    return found


def translate(method, owner, lines):
    """(py, params, returns, consts, line_map, used constants, mutated arrays)."""
    tr = Translator(method, owner, lines)
    py, params, ret, line_map = tr.translate()
    return {"py": py, "params": params, "returns": ret, "consts": dict(tr.special), "line_map": line_map,
            "used": dict(tr.consts_used), "mut": sorted(tr.mut & {p["name"] for p in params})}
