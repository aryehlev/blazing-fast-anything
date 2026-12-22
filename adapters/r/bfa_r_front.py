"""R front-end: an R function to the annotated Python that BFA's lowering
reads, keeping R's semantics exactly (or declining with a reason).

The runner parses the file with R's own parser (runner.R, method `parse`)
and sends the expressions as JSON; nothing here re-implements R's grammar.

Types come from a leading `stopifnot()` that tests every parameter, in the
order of the formals (it is also what forces R's lazy arguments, so the
boundary glue forces them in that same order):

    count_above <- function(xs, floor) {
      stopifnot(is.double(xs), is.double(floor), length(floor) == 1L)
      ...

`is.double` / `is.integer` / `is.logical` / `is.raw`, with `length(p) ==
1L` for a scalar: double -> f64, integer -> i32 (R's 32-bit integers),
logical -> bool (scalars only), double and integer vectors -> slice<f64> and
slice<i32>, raw vectors -> slice<u8>. `!anyNA(p)` and `length(p) ==
length(q)` may appear too. The glue runs the original for any argument with
attributes (names, dim, class, ...), an NA or NaN, a vector longer than
2^31 - 1 elements, or one R has not laid out in memory (a compact `1:n`, for
which the glue would have to make R allocate; `1:n + 0L` is an ordinary
vector): inside the kernel numbers are plain values.

How R differs from Python, and how the translation keeps R's meaning:

* `5` is a double and `5L` an integer; integer `+ - *` give NA (with a
  warning) outside [-2^31+1, 2^31-1]: each result is range-checked
  (`_bfa_range`) and the original runs instead. A counter (`n <- 0L` once,
  then only `n <- n + 1L`) is checked where it is read, so a counting loop
  stays vectorizable;
* `/` is always double division (`_bfa_fdiv`); integer `%/%` and `%%` floor
  (a zero divisor gives NA: the original runs); double `%%` and `%/%` are
  not lowered; `x^2` is `x * x` as doubles (R's own special case), other
  powers are not lowered;
* a comparison with a NaN gives NA and `if (NA)` is an error: comparisons of
  doubles that may be NaN go through `_bfa_nonan` (the original runs);
  arguments are NaN-free (the glue checks);
* indices are 1-based: `x[i]` is `x[_bfa_ix(i - 1)]`, and anything outside
  1..length(x) (where R gives NA or drops elements) runs the original; a
  double index is truncated as R does. `for (i in seq_along(x))`,
  `seq_len(n)` and `1:n` become 0-based counters (vectorizable when they
  run over x); `a:b` falls back when it would count down (`1:0` is c(1, 0));
* the loop variable of an empty loop is NULL afterwards: reading it after
  the loop is declined;
* `&&`, `||`, `!` on logicals; `if` on a number tests it against zero;
* the value of the function is its last expression (or `return(x)`); a
  function that ends with an assignment or a loop (an invisible value or
  NULL) is declined;
* abs, sqrt, floor, ceiling, trunc, min, max, length, is.na, as.integer,
  as.double / as.numeric, bitwAnd / bitwOr / bitwXor / bitwNot, bitwShiftL /
  bitwShiftR by a constant, and top-level numeric constants of the same file
  (compiled in, re-checked by the glue on every call). Every function the
  original calls, operators and `{`, `for`, `if`, `<-` included, must still
  be base R's on every call (the glue checks; the original runs otherwise).

Anything else (vectors built or modified in the function, strings, lists,
calls to other functions, `...`, default arguments, `<<-`, `sum` and
`mean` of doubles (R accumulates in long double), `round`, ...) is declined
with a reason.
"""

import ast
import keyword
import math
import re
import struct

import bfa_host

INT, DBL, LGL, RAW = "int", "float", "bool", "raw"
RNAME = {INT: "integer", DBL: "double", LGL: "logical", RAW: "raw"}
PY_RESERVED = set(keyword.kwlist) | {"len", "range", "abs", "min", "max", "int", "float", "bool", "sum", "math",
                                     "print", "None", "True", "False", "assert"}
LO, HI = -(1 << 31) + 1, (1 << 31) - 1
RNG = f"{LO}, {HI}"
TYPE_TESTS = {"is.double": DBL, "is.integer": INT, "is.logical": LGL, "is.raw": RAW}
# Base functions a kernel may use (the glue checks they are still base R's).
BASE_OK = {"{", "(", "<-", "=", "if", "for", "while", "repeat", "break", "next", "return", "+", "-", "*", "/",
           "^", "%/%", "%%", "<", ">", "<=", ">=", "==", "!=", "!", "&&", "||", "[", "[[", "length", "seq_along",
           "seq_len", ":", "abs", "sqrt", "floor", "ceiling", "trunc", "min", "max", "is.na", "as.integer",
           "as.double", "as.numeric", "bitwAnd", "bitwOr", "bitwXor", "bitwNot", "bitwShiftL", "bitwShiftR",
           "stopifnot", "is.double", "is.integer", "is.logical", "is.raw", "anyNA", "sum"}


class Unsupported(Exception):
    pass


# ------------------------------------------------------------------ AST
def head(n):
    c = n.get("c") if isinstance(n, dict) else None
    if c and isinstance(c[0], dict) and "s" in c[0]:
        return c[0]["s"]
    return None


def args(n):
    return n["c"][1:]


def argnames(n):
    nm = n.get("n")
    return nm[1:] if nm else [""] * (len(n["c"]) - 1)


def sym(n):
    return n.get("s") if isinstance(n, dict) else None


def line(n, default=None):
    return n.get("l", default) if isinstance(n, dict) else default


def dbl(n):
    if isinstance(n, dict) and "d" in n:
        return struct.unpack(">d", bytes.fromhex(n["d"]))[0]
    return None


def literal(n):
    """(value, R type) of a numeric or logical constant, unary minus included."""
    if not isinstance(n, dict):
        return None
    if "d" in n:
        return dbl(n), DBL
    if "i" in n and n["i"] is not None:
        return int(n["i"]), INT
    if head(n) == "-" and len(args(n)) == 1:
        inner = literal(args(n)[0])
        if inner and inner[1] in (INT, DBL):
            return -inner[0], inner[1]
    return None


def walk(n):
    if isinstance(n, dict):
        yield n
        for x in n.get("c") or []:
            yield from walk(x)
        for _, d in n.get("fl") or []:
            yield from walk(d)


def float_lit(v):
    if math.isnan(v):
        raise Unsupported("a NaN constant (R's NaN and NA_real_ are not lowered)")
    if math.isinf(v):
        return "1e999" if v > 0 else "(-1e999)"
    if v == 0 and math.copysign(1, v) < 0:
        return "(-0.0)"
    return repr(float(v))


# ------------------------------------------------------------------ files
class FuncDef:
    def __init__(self, name, fn, line, end):
        self.name = name
        self.fn = fn          # the `function` call node
        self.line = line
        self.end_line = end


class FileInfo:
    """A parsed R file: its top-level function definitions and constants."""

    def __init__(self, rel, parsed, text):
        self.rel = rel
        self.lines = bfa_host.split_lines(text)
        self.defs = []
        self.consts = {}
        counts = {}
        for e in parsed["exprs"]:
            n = e["node"]
            h = head(n)
            if h in ("<-", "=") and len(args(n)) == 2 and sym(args(n)[0]):
                name, value = sym(args(n)[0]), args(n)[1]
                counts[name] = counts.get(name, 0) + 1
                if head(value) == "function":
                    self.defs.append(FuncDef(name, value, e["line"], e["end"]))
                else:
                    lit = literal(value)
                    if lit and lit[1] in (INT, DBL):
                        self.consts[name] = lit
        for name, k in counts.items():
            if k > 1:
                self.consts.pop(name, None)
        self.dups = {name for name, k in counts.items() if k > 1}


# ------------------------------------------------------------------ translation
class X:
    """A translated expression: Python source and R type. `lin`, for an
    integer, is an exact (base, offset) form for indexing (no range checks
    needed: anything out of range runs the original); `nonan` says a double
    cannot be NaN; `simple` that evaluating it twice is harmless."""

    def __init__(self, src, ty, lin=None, nonan=False, simple=False, const=None, length_of=None):
        self.src, self.ty, self.lin = src, ty, lin
        self.nonan, self.simple, self.const = nonan, simple, const
        self.length_of = length_of  # `length(v)`: the vector


def lin_src(base, off):
    if base is None:
        return str(off)
    if off == 0:
        return base
    return f"({base} + {off})" if off > 0 else f"({base} - {-off})"


# Calls that are statements, signatures or loop forms, never values.
NOT_IN_EXPRESSIONS = frozenset(("stopifnot", "is.double", "is.integer", "is.logical", "is.raw", "anyNA",
                                "{", "<-", "=", "if", "for", "while", "repeat", "break", "next",
                                "return", "seq_along", "seq_len", ":"))


class Translator:
    def __init__(self, fi, d):
        self.fi, self.d = fi, d
        self.out = []
        self.used = set()
        self.vars = {}        # R name -> {"py", "ty"} for params and locals
        self.vecs = {}        # R name -> element type, for vector parameters
        self.loopidx = {}     # R name -> (python counter, set of vectors it is in bounds for): value counter + 1
        self.counters = set()
        self.consts = {}      # python name -> value
        self.const_names = {}
        self.const_types = {}
        self.deps = set()
        self.temps = 0
        self.ret = None
        self.loop_depth = 0
        self.params = set()

    def fail(self, node, msg):
        ln = line(node)
        raise Unsupported(f"line {ln}: {msg}" if ln else msg)

    def emit(self, ind, text, ln):
        self.out.append((ind, text, ln))

    def fresh(self, name):
        base = re.sub(r"\W", "_", name)
        if base in PY_RESERVED or base.startswith("_bfa") or not base or base[0].isdigit():
            base = "r_" + base
        cand, k = base, 1
        while cand in self.used:
            k += 1
            cand = f"{base}__{k}"
        self.used.add(cand)
        return cand

    def temp(self):
        self.temps += 1
        return self.fresh(f"_t{self.temps}")

    # -- the leading stopifnot()
    def signature(self, formals, first):
        names = [n for n, _ in formals]
        for n, default in formals:
            if n == "...":
                raise Unsupported("`...` is not supported")
            if default.get("m") != 1:
                raise Unsupported(f"parameter `{n}` has a default value (the wrapper could not keep R's "
                                  "missing-argument semantics)")
        if not names:
            raise Unsupported("a function without parameters has nothing to lower")
        if first is None or head(first) != "stopifnot":
            raise Unsupported("the body must start with stopifnot(...) testing every parameter's type, in the order "
                              "of the formals: e.g. stopifnot(is.double(xs), is.double(floor), length(floor) == 1L)")
        if any(argnames(first)):
            raise Unsupported(f"line {line(first)}: stopifnot() with named arguments")
        index = {n: k for k, n in enumerate(names)}
        conds, types, scalar = [], {}, set()

        def param(node):
            n = sym(node)
            if n not in index:
                self.fail(first, "stopifnot() may only test parameters, one condition at a time")
            return n

        for c in args(first):
            h = head(c)
            if h in TYPE_TESTS and len(args(c)) == 1:
                p = param(args(c)[0])
                if p in types:
                    self.fail(c, f"`{p}` is tested twice")
                types[p] = TYPE_TESTS[h]
                conds.append({"kind": RNAME[TYPE_TESTS[h]], "params": [index[p]]})
            elif h == "==" and len(args(c)) == 2 and head(args(c)[0]) == "length":
                a, b = args(c)
                pa = param(args(a)[0])
                lit = literal(b)
                if lit and lit[0] == 1 and lit[1] in (INT, DBL):
                    scalar.add(pa)
                    conds.append({"kind": "len1", "params": [index[pa]]})
                elif head(b) == "length" and len(args(b)) == 1:
                    pb = param(args(b)[0])
                    conds.append({"kind": "eqlen", "params": [index[pa], index[pb]]})
                else:
                    self.fail(c, "the only length tests are length(p) == 1L and length(p) == length(q)")
            elif h == "!" and len(args(c)) == 1 and head(args(c)[0]) in ("anyNA", "is.na") \
                    and len(args(args(c)[0])) == 1:
                p = param(args(args(c)[0])[0])
                conds.append({"kind": "nona", "params": [index[p]]})
            elif h == "is.numeric":
                self.fail(c, "is.numeric() admits integers and doubles, which R computes with differently: use "
                             "is.double() or is.integer()")
            else:
                self.fail(c, "stopifnot() conditions must be is.double/is.integer/is.logical/is.raw(p), "
                             "length(p) == 1L, length(p) == length(q) or !anyNA(p)")
        forced = []
        for c in conds:
            for k in c["params"]:
                if k not in forced:
                    if any(k2 not in forced and k2 < k for k2 in range(len(names))):
                        raise Unsupported(f"line {line(first)}: stopifnot() must reach the parameters in the order "
                                          f"of the formals ({', '.join(names)}): it forces R's lazy arguments, "
                                          "and the native call forces them in that order")
                    forced.append(k)
        missing = [n for n in names if n not in types]
        if missing:
            raise Unsupported(f"line {line(first)}: stopifnot() gives no type for {', '.join(missing)}")
        params = []
        for n in names:
            t = types[n]
            if n in scalar:
                if t == RAW:
                    raise Unsupported(f"a raw scalar parameter (`{n}`) is not supported")
                pt = {DBL: "f64", INT: "i32", LGL: "bool"}[t]
            else:
                if t == LGL:
                    raise Unsupported(f"a logical vector parameter (`{n}`) is not supported")
                pt = {DBL: "slice<f64>", INT: "slice<i32>", RAW: "slice<u8>"}[t]
            if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", n) or n in PY_RESERVED or keyword.iskeyword(n) \
                    or n.startswith("_bfa"):
                raise Unsupported(f"parameter name `{n}` cannot be a name in the lowering; rename it")
            self.used.add(n)
            if pt.startswith("slice"):
                self.vecs[n] = t
            else:
                self.vars[n] = {"py": n, "ty": t}
            params.append({"name": n, "type": pt})
        return params, conds

    # -- program analysis
    def analyse(self, body):
        """Locals, loop variables and counters."""
        assigns = {}
        loops = []

        def visit(n, top, in_loop):
            h = head(n)
            if h in ("<-", "=") and len(args(n)) == 2:
                t = args(n)[0]
                if not sym(t):
                    self.fail(n, "only assignments to plain variables are supported (R would copy the vector)")
                assigns.setdefault(sym(t), []).append((n, top))
            if h in ("<<-", "->>"):
                self.fail(n, "`<<-` assigns outside the function")
            if h == "for":
                loops.append(n)
            if h == "function":
                self.fail(n, "a nested function is not supported")
            for k, x in enumerate((n.get("c") or [])[1:]):
                if isinstance(x, dict):
                    child_top = top and h == "{"
                    visit(x, child_top, in_loop or h in ("for", "while", "repeat"))

        for s in body:
            visit(s, True, False)
        for v in self.vecs:
            if v in assigns:
                self.fail(assigns[v][0][0], f"assigns the vector parameter `{v}`")
        for name, lst in assigns.items():
            if len(lst) < 2 or name in self.vecs:
                continue
            inits = [(n, top) for n, top in lst if not self.is_increment(n, name)]
            if len(inits) == 1 and inits[0][1] and name not in self.vars:
                lit = literal(args(inits[0][0])[1])
                if lit and lit[1] == INT and lit[0] >= 0:
                    self.counters.add(name)
        # loop variables: fresh at the loop, read only inside it
        for lp in loops:
            v = sym(args(lp)[0])
            if v in self.vars or v in self.vecs:
                self.fail(lp, f"a parameter (`{v}`) as loop variable")
            if v in assigns:
                self.fail(lp, f"`{v}` is a loop variable and also assigned")
            if sum(1 for x in loops if sym(args(x)[0]) == v) > 1:
                self.fail(lp, f"two loops use `{v}`: rename one (R keeps the last value after a loop, and NULL "
                              "after an empty one)")
            inside = {id(x) for x in walk(args(lp)[2])}
            for s in body:
                for x in walk(s):
                    if sym(x) == v and id(x) not in inside and x is not args(lp)[0]:
                        self.fail(lp, f"`{v}` is read after its loop (R leaves it NULL after an empty loop)")
        self.assigned = set(assigns)

    @staticmethod
    def is_increment(n, name):
        v = args(n)[1]
        if head(v) != "+" or len(args(v)) != 2 or sym(args(v)[0]) != name:
            return False
        lit = literal(args(v)[1])
        return bool(lit) and lit[1] == INT and 0 < lit[0] <= HI

    # -- statements
    def block(self, stmts, ind, tail):
        if not stmts:
            if tail:
                raise Unsupported("an empty block's value is NULL")
            self.emit(ind, "pass", None)
            return
        for k, s in enumerate(stmts):
            self.stmt(s, ind, tail and k == len(stmts) - 1)

    def body_of(self, n):
        """The statements of a `{` block, or the one statement."""
        if head(n) == "{":
            self.deps.add("{")
            return args(n)
        return [n]

    def stmt(self, s, ind, tail):
        h = head(s)
        ln = line(s)
        if h == "{":
            self.deps.add("{")
            self.block(args(s), ind, tail)
            return
        if h in ("<-", "="):
            if tail:
                self.fail(s, "the function ends with an assignment, whose value R returns invisibly: end with "
                             "the variable instead")
            self.deps.add(h)
            self.assign(s, ind)
            return
        if h == "if":
            self.deps.add("if")
            a = args(s)
            if tail and len(a) < 3:
                self.fail(s, "the function ends with an `if` without `else` (its value may be NULL)")
            self.emit(ind, f"if {self.cond(a[0])}:", ln)
            self.block(self.body_of(a[1]), ind + 1, tail)
            if len(a) == 3:
                if head(a[2]) == "if" and not tail:
                    self.emit(ind, "else:", ln)
                    self.stmt(a[2], ind + 1, tail)
                else:
                    self.emit(ind, "else:", ln)
                    self.block(self.body_of(a[2]), ind + 1, tail)
            return
        if h in ("for", "while", "repeat"):
            if tail:
                self.fail(s, f"the function ends with a `{h}` loop, whose value is NULL")
            self.deps.add(h)
            getattr(self, "s_" + h)(s, ind)
            return
        if h == "return":
            self.deps.add("return")
            if len(args(s)) != 1:
                self.fail(s, "return() without a value returns NULL")
            self.ret_expr(args(s)[0], ind, ln)
            return
        if h in ("break", "next"):
            if not self.loop_depth:
                self.fail(s, f"`{h}` outside a loop")
            self.deps.add(h)
            self.emit(ind, "break" if h == "break" else "continue", ln)
            return
        if h == "stopifnot":
            self.fail(s, "stopifnot() is only supported as the first statement")
        if tail:
            self.ret_expr(s, ind, ln)
            return
        self.fail(s, "an expression whose value is not used")

    def ret_expr(self, e, ind, ln):
        x = self.expr(e)
        if x.ty == RAW:
            self.fail(e, "returning a raw value is not supported")
        if x.ty not in (INT, DBL, LGL):
            self.fail(e, "only a number or a logical can be returned")
        if self.ret is None:
            self.ret = x.ty
        elif self.ret != x.ty:
            self.fail(e, f"returns both {RNAME[self.ret]} and {RNAME[x.ty]} values")
        self.emit(ind, f"return {x.src}", ln)

    def assign(self, s, ind):
        name = sym(args(s)[0])
        if name in self.loopidx:
            self.fail(s, f"assigns the loop variable `{name}`")
        v = self.vars.get(name)
        if name in self.counters and self.is_increment(s, name):
            if v is None:
                self.fail(s, f"`{name}` is read before it is assigned")
            inc = literal(args(args(s)[1])[1])[0]
            self.deps.add("+")
            self.emit(ind, f"{v['py']} = {v['py']} + {inc}", line(s))
            return
        x = self.expr(args(s)[1])
        if x.ty not in (INT, DBL, LGL, RAW):
            self.fail(s, "only numbers and logicals can be assigned")
        if v is None:
            v = self.vars[name] = {"py": self.fresh(name), "ty": x.ty}
        elif v["ty"] != x.ty:
            self.fail(s, f"`{name}` holds both {RNAME[v['ty']]} and {RNAME[x.ty]} values")
        self.emit(ind, f"{v['py']} = {x.src}", line(s))

    def s_while(self, s, ind):
        a = args(s)
        self.emit(ind, f"while {self.cond(a[0])}:", line(s))
        self.loop(self.body_of(a[1]), ind + 1)

    def s_repeat(self, s, ind):
        self.emit(ind, "while True:", line(s))
        self.loop(self.body_of(args(s)[0]), ind + 1)

    def loop(self, stmts, ind):
        self.loop_depth += 1
        try:
            self.block(stmts, ind, False)
        finally:
            self.loop_depth -= 1

    def s_for(self, s, ind):
        var, seq, body = args(s)
        v = sym(var)
        ln = line(s)
        h = head(seq)
        if sym(seq) in self.vecs:
            # every element, in order
            py = self.fresh(v)
            self.vars[v] = {"py": py, "ty": self.vecs[sym(seq)]}
            self.emit(ind, f"for {py} in {sym(seq)}:", ln)
            self.loop(self.body_of(body), ind + 1)
            return
        i0 = self.fresh(v + "0")
        if h == "seq_along" and len(args(seq)) == 1 and sym(args(seq)[0]) in self.vecs:
            self.deps.add(h)
            xs = sym(args(seq)[0])
            self.loopidx[v] = (i0, {xs})
            self.emit(ind, f"for {i0} in range(0, len({xs})):", ln)
        elif h == "seq_len" and len(args(seq)) == 1 and not any(argnames(seq)):
            self.deps.add(h)
            n = self.expr(args(seq)[0])
            if n.ty != INT:
                self.fail(seq, "seq_len() of something other than an integer")
            stop = self.once(n, ind, ln)
            if n.length_of is None:
                self.emit(ind, f"assert {stop} >= 0", ln)  # seq_len(-1) is an error
            self.loopidx[v] = (i0, {n.length_of} if n.length_of else set())
            self.emit(ind, f"for {i0} in range(0, {stop}):", ln)
        elif h == ":" and len(args(seq)) == 2:
            self.deps.add(":")
            a, b = args(seq)
            lit = literal(a)
            hi = self.expr(b)
            if hi.ty != INT:
                self.fail(seq, "`a:b` with a non-integer end (declare it an integer, or use seq_len())")
            if lit and lit[0] == 1:
                stop = self.once(hi, ind, ln)
                self.emit(ind, f"assert 1 <= {stop}", ln)  # 1:0 counts down
                self.loopidx[v] = (i0, {hi.length_of} if hi.length_of else set())
                self.emit(ind, f"for {i0} in range(0, {stop}):", ln)
            else:
                lo = self.expr(a)
                if lo.ty != INT and not (lit and lit[1] == DBL and lit[0] == int(lit[0]) and LO <= lit[0] <= HI):
                    self.fail(seq, "`a:b` with a non-integer start")
                lo_src = str(int(lit[0])) if lit else self.once(lo, ind, ln)
                stop = self.once(hi, ind, ln)
                self.emit(ind, f"assert {lo_src} <= {stop}", ln)  # a:b counts down when a > b
                py = self.fresh(v)
                self.vars[v] = {"py": py, "ty": INT}
                self.emit(ind, f"for {py} in range({lo_src}, {stop} + 1):", ln)
                self.loop(self.body_of(body), ind + 1)
                return
        else:
            self.fail(s, "only `for (x in v)`, `for (i in seq_along(v))`, `for (i in seq_len(n))` and "
                         "`for (i in a:b)` are supported")
        self.loop(self.body_of(body), ind + 1)

    def once(self, x, ind, ln):
        """A name for x's value, computed once."""
        if x.simple or x.length_of:
            return x.src
        t = self.temp()
        self.emit(ind, f"{t} = {x.src}", ln)
        return t

    # -- conditions
    def cond(self, e):
        x = self.expr(e)
        return self.truth(x, e)

    def truth(self, x, e):
        if x.ty == LGL:
            return x.src
        if x.ty == INT:
            return f"({x.src} != 0)"
        if x.ty == DBL:
            return f"({self.nonan(x)} != 0.0)"
        self.fail(e, "a condition must be a logical or a number")

    @staticmethod
    def nonan(x):
        return x.src if x.nonan else f"_bfa_nonan({x.src})"

    # -- expressions
    def expr(self, e):
        if not isinstance(e, dict):
            raise Unsupported("unexpected expression")
        if "d" in e:
            v = dbl(e)
            return X(float_lit(v), DBL, nonan=True, simple=True, const=v)
        if "i" in e:
            if e["i"] is None:
                self.fail(e, "NA_integer_ is not supported")
            v = int(e["i"])
            return X(str(v), INT, lin=(None, v), simple=True, const=v)
        if "lg" in e:
            if e["lg"] is None:
                self.fail(e, "NA is not supported")
            return X("True" if e["lg"] else "False", LGL, simple=True, const=bool(e["lg"]))
        if "s" in e:
            return self.name(e)
        if "c" in e:
            h = head(e)
            if h is None:
                self.fail(e, "calling something other than a named function")
            if any(argnames(e)):
                self.fail(e, f"named arguments in a call to `{h}`")
            if h not in BASE_OK or h in NOT_IN_EXPRESSIONS:
                self.fail(e, f"`{h}` is not supported here" if h in BASE_OK else
                          f"call to `{h}` is not supported (kernels use base arithmetic only)")
            self.deps.add(h)
            return self.call(h, args(e), e)
        if "str" in e:
            self.fail(e, "strings are not supported")
        if "null" in e:
            self.fail(e, "NULL is not supported")
        self.fail(e, "unsupported expression")

    def name(self, e):
        n = e["s"]
        if n in self.loopidx:
            i0, _ = self.loopidx[n]
            return X(f"({i0} + 1)", INT, lin=(i0, 1))
        if n in self.vecs:
            self.fail(e, f"the vector `{n}` used as a value (only its elements and length are supported)")
        v = self.vars.get(n)
        if v is not None:
            if n in self.counters:
                return X(f"_bfa_range({v['py']}, {RNG})", INT, lin=(v["py"], 0))
            return X(v["py"], v["ty"], lin=(v["py"], 0) if v["ty"] == INT else None,
                     nonan=(v["ty"] == DBL and n not in self.assigned and n in self.params), simple=True)
        if n in self.assigned:
            self.fail(e, f"`{n}` is read before it is assigned")
        if n in ("T", "F"):
            self.fail(e, f"`{n}` is a variable in R (it can be reassigned): write {'TRUE' if n == 'T' else 'FALSE'}")
        if n in self.fi.consts:
            value, ty = self.fi.consts[n]
            py = "_bfa_c_" + re.sub(r"\W", "_", n)
            self.consts[py] = float(value) if ty == DBL else int(value)
            self.const_names[py] = n
            self.const_types[py] = RNAME[ty]
            if ty == INT and not LO <= value <= HI:
                self.fail(e, f"constant `{n}` is not an R integer")
            return X(py, ty, lin=(py, 0) if ty == INT else None, nonan=(ty == DBL and not math.isnan(value)),
                     simple=True)
        self.fail(e, f"`{n}` is neither a parameter, a local nor a numeric constant defined at the top level of "
                     f"{self.fi.rel}")

    def num(self, x, e):
        """A number in arithmetic: logicals count as integers (TRUE is 1L)."""
        if x.ty == LGL:
            return X(f"int({x.src})", INT)
        if x.ty not in (INT, DBL):
            self.fail(e, f"arithmetic on a {RNAME.get(x.ty, x.ty)} value")
        return x

    def call(self, h, a, e):
        if h == "(":
            return self.expr(a[0])
        if h in ("+", "-") and len(a) == 1:
            x = self.num(self.expr(a[0]), e)
            if h == "+":
                return x
            if x.ty == INT:
                return X(f"(-{x.src})", INT)  # cannot overflow: x is never NA (-2^31)
            return X(f"(-{x.src})", DBL, nonan=x.nonan)
        if h in ("+", "-", "*"):
            x, y = (self.num(self.expr(v), e) for v in a)
            if x.ty == INT and y.ty == INT:
                if h in ("+", "-") and x.lin and y.const is not None:
                    off = y.const if h == "+" else -y.const
                    lin = (x.lin[0], x.lin[1] + off)
                else:
                    lin = None
                return X(f"_bfa_range({x.src} {h} {y.src}, {RNG})", INT, lin=lin)
            return X(f"({self.f(x)} {h} {self.f(y)})", DBL)
        if h == "/":
            x, y = (self.num(self.expr(v), e) for v in a)
            return X(f"_bfa_fdiv({self.f(x)}, {self.f(y)})", DBL)
        if h == "^":
            x, y = (self.num(self.expr(v), e) for v in a)
            if y.const != 2:
                self.fail(e, "only `x^2` is lowered (R computes it as x * x; other powers call pow())")
            if not x.simple:
                self.fail(e, "`(...)^2` of an expression: assign it to a variable first")
            return X(f"({self.f(x)} * {self.f(x)})", DBL)
        if h in ("%/%", "%%"):
            x, y = (self.num(self.expr(v), e) for v in a)
            if x.ty != INT or y.ty != INT:
                self.fail(e, f"`{h}` on doubles is not lowered (R's algorithm differs from floor division)")
            # a zero divisor gives NA in R: the lowering falls back
            return X(f"({x.src} {'//' if h == '%/%' else '%'} {y.src})", INT)
        if h in ("<", ">", "<=", ">=", "==", "!="):
            x, y = (self.expr(v) for v in a)
            for v, node in ((x, a[0]), (y, a[1])):
                if v.ty not in (INT, DBL, LGL):
                    self.fail(node, f"comparison of a {RNAME.get(v.ty, v.ty)} value")
            if DBL in (x.ty, y.ty):
                xs, ys = self.f(x, nan_check=True), self.f(y, nan_check=True)
            else:
                xs, ys = x.src, y.src
            return X(f"({xs} {h} {ys})", LGL)
        if h == "!":
            x = self.expr(a[0])
            if x.ty == LGL:
                return X(f"(not {x.src})", LGL)
            return X(f"(not {self.truth(x, e)})", LGL)
        if h in ("&&", "||"):
            x, y = (self.truth(self.expr(v), v) for v in a)
            return X(f"({x} {'and' if h == '&&' else 'or'} {y})", LGL)
        if h in ("[", "[["):
            return self.index(a, e)
        if h == "length":
            if len(a) != 1:
                self.fail(e, "length() takes one argument")
            n = sym(a[0])
            if n in self.vecs:
                return X(f"len({n})", INT, lin=(f"len({n})", 0), simple=True, length_of=n)
            if n in self.vars and n in self.params:
                return X("1", INT, lin=(None, 1), simple=True, const=1)
            self.fail(e, "length() of something other than a parameter")
        if h in ("abs", "sqrt", "floor", "ceiling", "trunc", "is.na", "as.integer", "as.double", "as.numeric",
                 "bitwNot"):
            if len(a) != 1:
                self.fail(e, f"{h}() takes one argument here")
            x = self.expr(a[0])
            return self.unary(h, x, e)
        if h in ("min", "max"):
            if len(a) == 1 and sym(a[0]) in self.vecs:
                el = self.vecs[sym(a[0])]
                if el == RAW:
                    self.fail(e, f"{h}() of a raw vector is an error in R")
                return X(f"{h}({sym(a[0])})", el, nonan=True)
            if len(a) < 2:
                self.fail(e, f"{h}() of one value")
            xs = [self.num(self.expr(v), e) for v in a]
            if all(x.ty == INT for x in xs):
                return X(f"{h}({', '.join(x.src for x in xs)})", INT)
            return X(f"{h}({', '.join(self.f(x, nan_check=True) for x in xs)})", DBL, nonan=True)
        if h == "sum":
            if len(a) == 1 and sym(a[0]) in self.vecs and self.vecs[sym(a[0])] == INT:
                return X(f"_bfa_range(sum({sym(a[0])}), {RNG})", INT)
            self.fail(e, "sum() is lowered only for an integer vector (R adds doubles in long double)")
        if h in ("bitwAnd", "bitwOr", "bitwXor"):
            if len(a) != 2:
                self.fail(e, f"{h}() takes two arguments")
            x, y = (self.expr(v) for v in a)
            if x.ty != INT or y.ty != INT:
                self.fail(e, f"{h}() of something other than integers")
            op = {"bitwAnd": "&", "bitwOr": "|", "bitwXor": "^"}[h]
            return X(f"_bfa_range({x.src} {op} {y.src}, {RNG})", INT)  # -2^31 is NA
        if h in ("bitwShiftL", "bitwShiftR"):
            if len(a) != 2:
                self.fail(e, f"{h}() takes two arguments")
            x, n = self.expr(a[0]), literal(a[1])
            if x.ty != INT:
                self.fail(e, f"{h}() of something other than an integer")
            if not n or n[1] != INT or not 0 <= n[0] <= 31:
                self.fail(e, f"{h}() by something other than an integer constant 0L..31L")
            if h == "bitwShiftL":
                return X(f"_bfa_range(_bfa_wrap32(_bfa_u32({x.src}) << {n[0]}), {RNG})", INT)
            return X(f"_bfa_range(_bfa_wrap32(_bfa_u32({x.src}) >> {n[0]}), {RNG})", INT)
        self.fail(e, f"`{h}` is not supported here")

    def unary(self, h, x, e):
        if h == "abs":
            x = self.num(x, e)
            if x.ty == INT:
                return X(f"abs({x.src})", INT)
            return X(f"abs({x.src})", DBL, nonan=x.nonan)
        if h == "sqrt":
            x = self.num(x, e)
            return X(f"math.sqrt({self.f(x)})", DBL)  # sqrt(-1) warns in R: the lowering falls back
        if h in ("floor", "ceiling", "trunc"):
            x = self.num(x, e)
            if x.ty == INT:
                return X(self.f(x), DBL, nonan=True)
            fn = {"floor": "_bfa_ffloor", "ceiling": "_bfa_fceil", "trunc": "_bfa_ftrunc"}[h]
            return X(f"{fn}({x.src})", DBL, nonan=x.nonan)
        if h == "is.na":
            if x.ty == DBL:
                return X(f"math.isnan({x.src})", LGL)
            if x.ty in (INT, LGL):
                return X("False", LGL)
            self.fail(e, "is.na() of a raw value")
        if h == "as.integer":
            if x.ty in (INT, RAW):
                return X(x.src, INT, lin=x.lin, simple=x.simple)
            if x.ty == LGL:
                return X(f"int({x.src})", INT)
            # truncation; NaN, and anything outside the integers, is NA in R
            return X(f"_bfa_range(_bfa_trunc({x.src}), {RNG})", INT)
        if h in ("as.double", "as.numeric"):
            if x.ty == LGL:
                return X(f"float(int({x.src}))", DBL, nonan=True)
            if x.ty == RAW:
                return X(f"float({x.src})", DBL, nonan=True)
            return X(self.f(x), DBL, nonan=x.nonan or x.ty == INT, simple=x.simple)
        if h == "bitwNot":
            if x.ty != INT:
                self.fail(e, "bitwNot() of something other than an integer")
            return X(f"_bfa_range(~{x.src}, {RNG})", INT)
        self.fail(e, f"`{h}` is not supported")

    def f(self, x, nan_check=False):
        """x as a Python float expression (R converts integers exactly)."""
        if x.ty == DBL:
            return self.nonan(x) if nan_check else x.src
        if x.ty == LGL:
            return f"float(int({x.src}))"
        if x.ty == INT:
            return f"float({x.src})"
        raise Unsupported(f"arithmetic on a {RNAME.get(x.ty, x.ty)} value")

    def index(self, a, e):
        if len(a) != 2:
            self.fail(e, "only one index is supported")
        v = sym(a[0])
        if v not in self.vecs:
            self.fail(e, "indexing something other than a vector parameter")
        el = self.vecs[v]
        k = a[1]
        if sym(k) in self.loopidx:
            i0, inb = self.loopidx[sym(k)]
            if v in inb:
                return X(f"{v}[{i0}]", el, nonan=True)
            return X(f"{v}[_bfa_ix({i0})]", el, nonan=True)
        x = self.expr(k)
        if x.ty == INT:
            if x.lin is not None:
                src = lin_src(x.lin[0], x.lin[1] - 1)
            else:
                src = f"({x.src} - 1)"
        elif x.ty == DBL:
            src = f"(_bfa_trunc({x.src}) - 1)"  # R truncates a double index
        else:
            self.fail(k, "an index must be a number (a logical index selects elements)")
        return X(f"{v}[_bfa_ix({src})]", el, nonan=True)


def translate(fi, d):
    """(python source, params, return type, extra contract fields, line map)."""
    fn = d.fn
    formals = fn["c"][1].get("fl") or []
    body_node = fn["c"][2]
    body = args(body_node) if head(body_node) == "{" else [body_node]
    if d.name in fi.dups:
        raise Unsupported(f"{d.name} is defined more than once in {fi.rel}")
    first = body[0] if body else None

    tr = Translator(fi, d)
    params, conds = tr.signature(formals, first)
    tr.params = {p["name"] for p in params}
    tr.deps.update({"stopifnot", "{"} if head(body_node) == "{" else {"stopifnot"})
    for c in args(first):
        for x in walk(c):
            if head(x):
                tr.deps.add(head(x))
    tr.analyse(body[1:])
    tr.block(body[1:], 1, True)
    pyname = re.sub(r"\W", "_", d.name)
    if keyword.iskeyword(pyname) or pyname[0].isdigit():
        pyname = "f_" + pyname
    lines = [f"def {pyname}({', '.join(p['name'] for p in params)}):"]
    line_map = {1: d.line}
    for ind, text, ln in tr.out:
        lines.append("    " * ind + text)
        if ln:
            line_map[len(lines)] = ln
    py = "\n".join(lines) + "\n"
    ast.parse(py)
    ret = {INT: "i32", DBL: "f64", LGL: "bool"}[tr.ret]
    extra = {"deps": sorted(tr.deps), "conds": [[c["kind"], c["params"]] for c in conds], "consts": tr.consts,
             "const_names": tr.const_names, "const_types": tr.const_types}
    return py, params, ret, extra, line_map
