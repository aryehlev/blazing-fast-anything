"""PHP front-end: a PHP 8 function to the annotated Python that BFA's
lowering reads, keeping PHP's semantics exactly (or declining with a reason).

Parameter types come from declarations, completed by the docblock:

    /**
     * @param float[] $xs        (also list<float>, array<int, float>)
     */
    function count_above(array $xs, float $floor): int

`int` is `i64`, `float` is `f64` (PHP converts an int argument to a declared
float before the body runs; an undeclared parameter typed only by the
docblock gets exactly that type or the original runs), `bool`, `string`
(read-only bytes: `strlen($s)`, `ord($s[$i])`), and arrays of ints or
floats, which must be lists (packed, keys 0..n-1). An array taken by
reference (`array &$xs`) may have its elements assigned; the glue writes
them back only when the kernel succeeds. The result type is the declared
one, else what the `return` statements give.

How PHP differs from Python, and how the translation keeps PHP's meaning:

* int `+ - * **` and unary minus overflow into a float: the lowering's
  checked arithmetic falls back on overflow, so the original computes the
  float; `<<` wraps (`_bfa_wrap64`); `>>` is arithmetic;
* int `/` gives an int or a float depending on the values: declined (use
  intdiv() or a float operand); float `/` by zero throws: fallback;
* `%` truncates (`_bfa_tmod`, ints only), intdiv() (`_bfa_tdiv`), fmod()
  (`_bfa_cfmod`), fdiv() (`_bfa_fdiv`);
* unary minus on a float is `x * -1` in PHP (a NaN keeps its sign), and is
  translated that way;
* `& | ^` on ints whose operands could overflow are kept checked
  (`_bfa_int(...)`), since PHP would have turned them into floats;
* comparisons of an int with a float convert the int to a float (exact up
  to 2**53, beyond which the lowering falls back); comparisons mixing bools
  with numbers, `===` across types and `<=>` are declined;
* only `false`, 0, 0.0 and -0.0 are false here; `&&`, `||`, `!` give bools;
* array reads outside the list (`$xs[-1]`, `$xs[count($xs)]`) are warnings
  in PHP and fall back here; `ord($s[$i])` follows PHP's string offsets
  (negative ones count from the end);
* a local that holds an int and later a float (`$sum = 0; ... $sum +=
  $x;`) is kept as a float when that cannot be told apart: it starts from
  an int literal and is only combined with floats, compared with floats or
  returned as a declared float;
* builtins abs, sqrt, floor, ceil, fmod, intdiv, fdiv, min, max (two
  arguments of one type), count, strlen, ord, is_nan, is_finite,
  is_infinite, intval, floatval, boolval, pi and constants such as
  PHP_INT_MAX, M_PI, INF; in a namespace the glue re-checks on every call
  that no namespaced function or constant shadows them; constants of the
  file (`const`, `define`) are re-checked by value; class constants
  (`self::X`) are fixed.

Anything else (strings beyond bytes, objects, closures, calls to other
user functions, static variables, references, `switch`, exceptions, ...)
is declined with a reason.
"""

import keyword
import math
import re

import bfa_php_parse as P

INT, FLOAT, BOOL = "int", "float", "bool"
PY_RESERVED = set(keyword.kwlist) | {"len", "range", "abs", "min", "max", "int", "float", "bool", "sum", "math",
                                     "print", "None", "True", "False"}
BUILTIN_CONSTS = {
    "PHP_INT_MAX": (1 << 63) - 1, "PHP_INT_MIN": -(1 << 63), "PHP_INT_SIZE": 8,
    "PHP_FLOAT_EPSILON": 2.220446049250313e-16, "PHP_FLOAT_MAX": 1.7976931348623157e+308,
    "PHP_FLOAT_MIN": 2.2250738585072014e-308, "PHP_FLOAT_DIG": 15,
    "M_PI": math.pi, "M_E": math.e, "M_SQRT2": math.sqrt(2.0), "INF": math.inf,
}
BUILTIN_FUNCS = {"abs", "sqrt", "floor", "ceil", "fmod", "intdiv", "fdiv", "min", "max", "count", "sizeof",
                 "strlen", "ord", "is_nan", "is_finite", "is_infinite", "intval", "floatval", "boolval", "pi"}
SCALAR_DECL = {"int": "i64", "float": "f64", "bool": "bool", "string": "slice<u8>"}


class Unsupported(Exception):
    pass


class Widen(Exception):
    """A local holds an int and later a float: try again keeping it a float."""


# ------------------------------------------------------------ types
def doc_tags(doc):
    """{"params": {name: type text}, "return": type text or None} from a docblock."""
    out = {"params": {}, "return": None}
    if not doc:
        return out
    for line in doc.splitlines():
        line = line.strip().lstrip("/*").strip()
        m = re.match(r"@(?:phpstan-|psalm-)?param\s+(.+?)\s+&?(?:\.\.\.)?\$([A-Za-z_]\w*)", line)
        if m:
            out["params"][m.group(2)] = m.group(1).replace(" ", "")
            continue
        m = re.match(r"@(?:phpstan-|psalm-)?return\s+(\S+)", line)
        if m:
            out["return"] = m.group(1)
    return out


def array_elem(t):
    """`float[]`, `list<float>`, `array<int, float>`, `array<float>` -> "f64"/"i64", else None."""
    if t is None:
        return None
    m = re.fullmatch(r"(int|float)\[\]|(?:non-empty-)?(?:list|array)<(?:int,)?(int|float)>", t)
    if not m:
        return None
    return "f64" if (m.group(1) or m.group(2)) == "float" else "i64"


def param_type(p, doc_type, line):
    decl = (p.type or "").lstrip("\\").lower() or None
    if p.variadic:
        raise Unsupported(f"line {line}: variadic parameter ${p.name}")
    if p.default:
        raise Unsupported(f"line {line}: parameter ${p.name} has a default value")
    if p.promoted:
        raise Unsupported(f"line {line}: promoted constructor parameter ${p.name}")
    if decl is not None:
        if decl in SCALAR_DECL:
            if p.byref:
                raise Unsupported(f"line {line}: scalar parameter ${p.name} is taken by reference")
            return SCALAR_DECL[decl]
        if decl == "array":
            elem = array_elem(doc_type)
            if elem is None:
                raise Unsupported(f"line {line}: say what array ${p.name} holds in the docblock "
                                  f"(`@param float[] ${p.name}` or `@param int[] ${p.name}`)")
            return f"slice<{elem}>"
        raise Unsupported(f"line {line}: parameter type `{p.type}` of ${p.name} is not supported (int, float, "
                          "bool, string, array)")
    if doc_type is None:
        raise Unsupported(f"line {line}: parameter ${p.name} has no type (declare it, or add `@param`)")
    d = doc_type.lstrip("\\").lower()
    if d in SCALAR_DECL and not p.byref:
        return SCALAR_DECL[d]
    elem = array_elem(d)
    if elem is not None:
        return f"slice<{elem}>"
    raise Unsupported(f"line {line}: `@param {doc_type} ${p.name}` is not a supported type")


def float_lit(v):
    if math.isnan(v):
        raise Unsupported("a NaN constant")
    if math.isinf(v):
        return "1e999" if v > 0 else "(-1e999)"
    return repr(v)


def int_lit(v):
    return str(v) if v >= -(1 << 63) + 1 else f"({v + 1} - 1)"


class E:
    """A translated expression: Python source and type (INT, FLOAT, BOOL,
    ("arr", INT|FLOAT) or ("str",)); for ints, whether the value is known
    to be >= 0; `widened` marks a local kept as a float (see the module
    docstring)."""

    def __init__(self, src, ty, const=None, nonneg=False, widened=False):
        self.src, self.ty, self.const, self.nonneg, self.widened = src, ty, const, nonneg, widened


def tyname(t):
    return {INT: "an int", FLOAT: "a float", BOOL: "a bool"}.get(t, "an array" if isinstance(t, tuple) and
                                                                 t[0] == "arr" else "a string")


# ------------------------------------------------------------ helpers over the tree
def walk_stmts(stmts):
    for s in stmts:
        yield s
        for b in sub_blocks(s):
            yield from walk_stmts(b)


def sub_blocks(s):
    if s.k == "Block":
        return [s.body]
    if s.k == "If":
        return [b for _, b in s.arms] + ([s.orelse] if s.orelse else [])
    if s.k in ("While", "DoWhile", "For", "Foreach"):
        return [s.body]
    return []


def stmt_exprs(s):
    if s.k == "Expr":
        return [s.expr]
    if s.k == "If":
        return [c for c, _ in s.arms]
    if s.k in ("While", "DoWhile"):
        return [s.cond]
    if s.k == "For":
        return s.init + s.cond + s.update
    if s.k == "Foreach":
        return [s.arr, s.val] + ([s.key] if s.key is not None else [])
    if s.k == "Return":
        return [s.value] if s.value is not None else []
    return []


def walk_expr(e):
    if e is None:
        return
    yield e
    for f in ("left", "right", "operand", "expr", "base", "index", "cond", "then", "orelse", "target", "value"):
        x = getattr(e, f, None)
        if isinstance(x, P.Node):
            yield from walk_expr(x)
    for x in getattr(e, "args", None) or []:
        yield from walk_expr(x)


def stores_elements(stmts):
    """Whether the statements write to an element of an array."""
    return any(x.k in ("Assign", "IncDec") and x.target.k == "Index"
               for st in walk_stmts(stmts) for e in stmt_exprs(st) for x in walk_expr(e))


def assigned_vars(stmts):
    """name -> [assignment nodes] for every variable written (=, op=, ++, foreach, for)."""
    out = {}
    for s in walk_stmts(stmts):
        for e in stmt_exprs(s):
            for x in walk_expr(e):
                if x.k in ("Assign", "IncDec") and x.target.k == "Var":
                    out.setdefault(x.target.name, []).append(x)
        if s.k == "Foreach":
            for v in (s.key, s.val):
                if v is not None and v.k == "Var":
                    out.setdefault(v.name, []).append(s)
    return out


def var_uses(stmts, name):
    """Every statement (outermost first) whose own expressions mention $name."""
    out = []
    for s in walk_stmts(stmts):
        if any(x.k == "Var" and x.name == name for e in stmt_exprs(s) for x in walk_expr(e)):
            out.append(s)
    return out


def contains(stmts, kinds):
    return any(s.k in kinds for s in walk_stmts(stmts))


def loop_control(stmts, kind):
    """`break`/`continue` statements of this loop level (not of nested loops)."""
    out = []
    for s in stmts:
        if s.k == kind:
            out.append(s)
        elif s.k in ("While", "DoWhile", "For", "Foreach"):
            continue
        else:
            for b in sub_blocks(s):
                out += loop_control(b, kind)
    return out


# ------------------------------------------------------------ translation
class Translator:
    def __init__(self, decls, fd, widen):
        self.d = decls
        self.fd = fd
        self.widen = widen
        self.out = []                  # (indent, text, php line)
        self.used = set()
        self.py = {}                   # PHP variable -> Python name
        self.ty = {}                   # PHP variable -> type
        self.consts = {}               # python name -> value
        self.const_src = {}            # key -> python name
        self.guards = {}               # key -> guard
        self.mutated = set()
        self.loops = []                # stack: list of update statements to run before `continue`
        self.ret = None                # the result type found so far
        self.rets = 0
        self.tags = doc_tags(fd.doc)
        self.body = P.parse_body(decls, fd)
        self.assigned = assigned_vars(self.body)
        self.params = []
        self.counters = []             # (PHP variable, known >= 0) of the enclosing counted loops
        self.cur_ind = 1
        decl_ret = (fd.ret_type or "").lstrip("\\").lower() or None
        if fd.byref_return:
            raise Unsupported(f"line {fd.line}: the function returns by reference")
        if decl_ret is not None and decl_ret not in ("int", "float", "bool", "void"):
            raise Unsupported(f"line {fd.line}: return type `{fd.ret_type}` is not supported (int, float, bool, "
                              "void)")
        self.decl_ret = {"int": "i64", "float": "f64", "bool": "bool", "void": "void", None: None}[decl_ret]
        for p in fd.params:
            t = param_type(p, self.tags["params"].get(p.name), p.line)
            n = p.name
            if n in PY_RESERVED or n.startswith("_bfa") or not n.isascii() or not n.isidentifier():
                raise Unsupported(f"line {p.line}: parameter name ${n} is reserved in the lowering; rename it")
            if n in self.assigned:
                raise Unsupported(f"line {p.line}: assigns to the parameter ${n} (copy it to a local first)")
            self.py[n] = n
            self.used.add(n)
            self.ty[n] = {"i64": INT, "f64": FLOAT, "bool": BOOL, "slice<u8>": ("str",)}.get(
                t, ("arr", FLOAT if t == "slice<f64>" else INT))
            self.params.append({"name": n, "type": t, "byref": p.byref})
        self.byref = {p["name"] for p in self.params if p["byref"]}

    # -- output
    def fail(self, node, msg):
        ln = getattr(node, "line", None)
        raise Unsupported(f"line {ln}: {msg}" if ln else msg)

    def emit(self, ind, text, line):
        self.out.append((ind, text, line))

    def fresh(self, name):
        base = name + "_" if name in PY_RESERVED or name.startswith("_bfa") or keyword.iskeyword(name) else name
        if not base.isascii() or not base.isidentifier():
            base = "v_" + re.sub(r"\W", "_", base.encode("ascii", "backslashreplace").decode())
        cand, k = base, 1
        while cand in self.used:
            k += 1
            cand = f"{base}__{k}"
        self.used.add(cand)
        return cand

    # -- names: builtins and constants as PHP resolves them at run time
    def resolve(self, node, name, kind, table):
        """(global name, guard key or None) for a function/constant name as written.
        table: "fn" or "const". None when it may name something of the user's."""
        ns = self.fd.ns
        uses = self.fd.uses
        if kind == "T_NAME_FULLY_QUALIFIED":
            n = name[1:]
            return (n if "\\" not in n else None), None
        if kind != "T_STRING":
            return None, None
        imported = (uses.fn.get(name.lower()) if table == "fn" else uses.const.get(name))
        if imported is not None:
            return (imported if "\\" not in imported else None), None
        if not ns:
            return name, None
        return name, f"{ns.lower()}\\{name.lower() if table == 'fn' else name}"

    def no_shadow(self, kind, key):
        if key is not None:
            g = {"kind": "no_function" if kind == "fn" else "no_const", "name": key}
            self.guards[(g["kind"], key)] = g

    def const_ref(self, key, value, check=None):
        """A Python name holding a constant value; `check`: re-checked PHP constant name."""
        if key not in self.const_src:
            py = self.fresh("C_" + re.sub(r"\W", "_", key.split("\\")[-1].replace("::", "_")))
            self.const_src[key] = py
            self.consts[py] = {"float": value.hex()} if type(value) is float else value
        if check is not None:
            exp = {"bool": value} if type(value) is bool else {"int": value} if type(value) is int else \
                {"float": value.hex()}
            self.guards[("const", check)] = {"kind": "const", "name": check, "expect": exp}
        py = self.const_src[key]
        if type(value) is bool:
            return E(py, BOOL, const=value)
        if type(value) is int:
            return E(py, INT, const=value, nonneg=value >= 0)
        return E(py, FLOAT, const=value)

    # -- statements
    def block(self, stmts, ind):
        n = len(self.out)
        for s in stmts:
            self.stmt(s, ind)
        if len(self.out) == n:
            self.emit(ind, "pass", None)

    def stmt(self, s, ind):
        getattr(self, "s_" + s.k)(s, ind)

    def s_Block(self, s, ind):
        for x in s.body:
            self.stmt(x, ind)

    def s_Expr(self, s, ind):
        e = s.expr
        if e.k == "Assign":
            self.assign(e, ind)
        elif e.k == "IncDec":
            self.incdec(e, ind)
        else:
            self.fail(s, "an expression statement other than an assignment or ++/-- (it has no effect on the "
                         "result)")

    def assign(self, e, ind):
        t = e.target
        if e.op in (".=", "??="):
            self.fail(e, f"`{e.op}` is not supported")
        if t.k == "Var":
            name = t.name
            if name in self.py and isinstance(self.ty.get(name), tuple):
                self.fail(e, f"assigns to the parameter ${name}")
            if e.op == "=":
                v = self.ex(e.value)
            else:
                v = self.binop(e.op[:-1], t, e.value, e)
            self.set_var(name, v, e, ind)
            return
        if t.k == "Index":
            arr = self.array_param(t.base)
            if arr is None:
                self.fail(e, "assigns to an element of something other than an array parameter")
            if t.index is None:
                self.fail(e, "appends to an array (`$xs[] = ...`)")
            if arr not in self.byref:
                self.fail(e, f"assigns to an element of ${arr}, which is passed by value (PHP changes a local copy)")
            elem = self.ty[arr][1]
            ix = self.index_src(arr, t.index)
            v = self.ex(e.value) if e.op == "=" else self.binop(e.op[:-1], t, e.value, e)
            self.plain(v, e)
            if v.ty != elem:
                self.fail(e, f"stores {tyname(v.ty)} into ${arr}, a list of {elem}s (the element would change type)")
            self.mutated.add(arr)
            self.emit(ind, f"{arr}[{ix}] = {v.src}", e.line)
            return
        self.fail(e, "assigns to something other than a variable or an array element")

    def set_var(self, name, v, node, ind=None):
        if not isinstance(v.ty, str):
            self.fail(node, f"assigns {tyname(v.ty)} to ${name} (only ints, floats and bools are local values)")
        src = v.src
        if name in self.widen:
            if v.ty == INT:
                if v.const is None:
                    self.fail(node, f"${name} holds an int and a float at different times: initialise it with a "
                                    "float")
                src = float_lit(float(v.const))
            elif v.ty != FLOAT:
                self.fail(node, f"${name} holds {tyname(v.ty)} and a float")
            ty = FLOAT
        else:
            ty = v.ty
            self.plain(v, node)
            old = self.ty.get(name)
            if old is not None and old != ty:
                if old == INT and ty == FLOAT and name not in self.py_params():
                    raise Widen(name)
                self.fail(node, f"${name} holds {tyname(old)} and later {tyname(ty)}")
        if name not in self.py:
            self.py[name] = self.fresh(name)
        self.ty[name] = ty
        self.emit(ind if ind is not None else self.cur_ind, f"{self.py[name]} = {src}", node.line)

    def py_params(self):
        return {p["name"] for p in self.params}

    def incdec(self, e, ind):
        t = e.target
        op = "+" if e.op == "++" else "-"
        if t.k == "Var":
            x = self.var(t)
            if x.widened:
                self.fail(e, f"`{e.op}` on ${t.name}, which holds an int and later a float")
            if x.ty == INT:
                self.emit(ind, f"{x.src} {op}= 1", e.line)
            elif x.ty == FLOAT:
                self.emit(ind, f"{x.src} {op}= 1.0", e.line)
            else:
                self.fail(e, f"`{e.op}` on {tyname(x.ty)}")
            return
        if t.k == "Index":
            arr = self.array_param(t.base)
            if arr is None or arr not in self.byref or t.index is None:
                self.fail(e, f"`{e.op}` on an element of something other than an array taken by reference")
            ix = self.index_src(arr, t.index)
            one = "1" if self.ty[arr][1] == INT else "1.0"
            self.mutated.add(arr)
            self.emit(ind, f"{arr}[{ix}] = ({arr}[{ix}] {op} {one})", e.line)
            return
        self.fail(e, f"`{e.op}` on something other than a variable")

    def s_If(self, s, ind):
        for k, (c, body) in enumerate(s.arms):
            self.emit(ind, f"{'if' if k == 0 else 'elif'} {self.cond(c)}:", c.line)
            self.with_ind(ind + 1, lambda body=body: self.block(body, ind + 1))
        if s.orelse is not None:
            self.emit(ind, "else:", s.line)
            self.with_ind(ind + 1, lambda: self.block(s.orelse, ind + 1))

    def with_ind(self, ind, fn):
        saved = getattr(self, "cur_ind", 1)
        self.cur_ind = ind
        try:
            fn()
        finally:
            self.cur_ind = saved

    def loop_body(self, body, ind, update=()):
        self.loops.append(list(update))
        try:
            self.with_ind(ind, lambda: self.block(body, ind))
        finally:
            self.loops.pop()

    def s_While(self, s, ind):
        self.emit(ind, f"while {self.cond(s.cond)}:", s.line)
        self.loop_body(s.body, ind + 1)

    def s_DoWhile(self, s, ind):
        if loop_control(s.body, "Continue"):
            self.fail(s, "`continue` in a do-while loop")
        self.emit(ind, "while True:", s.line)
        self.loop_body(s.body, ind + 1)
        self.emit(ind + 1, f"if not {self.cond(s.cond)}:", s.cond.line)
        self.emit(ind + 2, "break", s.cond.line)

    def s_Break(self, s, ind):
        if not self.loops:
            self.fail(s, "`break` outside a loop")
        if s.level != 1:
            self.fail(s, f"`break {s.level}`")
        self.emit(ind, "break", s.line)

    def s_Continue(self, s, ind):
        if not self.loops:
            self.fail(s, "`continue` outside a loop")
        if s.level != 1:
            self.fail(s, f"`continue {s.level}`")
        for u in self.loops[-1]:
            self.update_stmt(u, ind)
        self.emit(ind, "continue", s.line)

    def update_stmt(self, u, ind):
        self.with_ind(ind, lambda: self.s_Expr(P.Node("Expr", u.line, expr=u), ind))

    def s_Return(self, s, ind):
        want = self.decl_ret
        if s.value is None:
            if want not in (None, "void"):
                self.fail(s, "returns nothing from a function with a result type")
            self.note_ret("void", s)
            self.emit(ind, "return", s.line)
            return
        if want == "void":
            self.fail(s, "returns a value from a void function")
        x = self.ex(s.value)
        src = x.src
        if want is None:
            if x.widened:
                self.fail(s, "returns a local that holds an int or a float: declare the return type `: float`")
            if x.ty not in (INT, FLOAT, BOOL):
                self.fail(s, f"returns {tyname(x.ty)}")
            self.note_ret({INT: "i64", FLOAT: "f64", BOOL: "bool"}[x.ty], s)
        else:
            if want == "f64" and x.ty == INT:
                src = f"float({x.src})"     # PHP converts an int to a declared float result
            elif want == "f64" and x.ty == FLOAT:
                pass
            elif want == "i64" and x.ty == INT and not x.widened:
                pass
            elif want == "bool" and x.ty == BOOL:
                pass
            else:
                self.fail(s, f"returns {tyname(x.ty)} where the declared result is {want} (PHP would convert or "
                             "throw)")
            self.note_ret(want, s)
        self.emit(ind, f"return {src}", s.line)

    def note_ret(self, t, s):
        self.rets += 1
        if self.ret is None:
            self.ret = t
        elif self.ret != t:
            self.fail(s, f"returns {t} here and {self.ret} elsewhere")

    # -- loops
    def s_For(self, s, ind):
        rng = self.range_form(s)
        if rng is not None:
            var, start, stop, step, pre = rng
            for a in pre:
                self.assign(a, ind)
            st = self.ex(start)
            if st.ty != INT:
                self.fail(s, "a `for` counter that is not an int")
            hi = self.ex(stop.right)
            if hi.ty != INT or hi.widened:
                self.fail(s, "a `for` bound that is not an int")
            if stop.op == "<=":
                hi_src = str(hi.const + 1) if hi.const is not None and hi.const < (1 << 63) - 1 \
                    else f"({hi.src} + 1)"
            else:
                hi_src = hi.src
            old = self.ty.get(var)
            if old is not None and old != INT:
                self.fail(s, f"${var} holds {tyname(old)} and is also a loop counter")
            if var not in self.py:
                self.py[var] = self.fresh(var)
            self.ty[var] = INT
            py = self.py[var]
            nonneg = st.nonneg and step > 0
            r = f"range({st.src}, {hi_src})" if step == 1 else f"range({st.src}, {hi_src}, {step})"
            self.emit(ind, f"for {py} in {r}:", s.line)
            self.counters.append((var, nonneg))
            try:
                self.loop_body(s.body, ind + 1)
            finally:
                self.counters.pop()
            return
        for a in s.init:
            if a.k == "Assign":
                self.assign(a, ind)
            elif a.k == "IncDec":
                self.incdec(a, ind)
            else:
                self.fail(s, "a `for` initialiser other than an assignment")
        if len(s.cond) > 1:
            self.fail(s, "a `for` condition with several expressions")
        cond = self.cond(s.cond[0]) if s.cond else "True"
        for u in s.update:
            if u.k not in ("Assign", "IncDec"):
                self.fail(s, "a `for` update other than an assignment or ++/--")
        self.emit(ind, f"while {cond}:", s.line)
        self.loop_body(s.body, ind + 1, s.update)
        for u in s.update:
            self.update_stmt(u, ind + 1)

    def range_form(self, s):
        """(var, start, cond, step, other inits) when `for` is a counted loop Python's range() gives exactly."""
        if len(s.cond) != 1 or len(s.update) != 1 or not s.init:
            return None
        c = s.cond[0]
        if c.k != "Bin" or c.op not in ("<", "<=") or c.left.k != "Var":
            return None
        var = c.left.name
        inits = [a for a in s.init if a.k == "Assign" and a.target.k == "Var" and a.target.name == var]
        if len(inits) != 1 or inits[0].op != "=":
            return None
        u = s.update[0]
        if u.k == "IncDec" and u.op == "++" and u.target.k == "Var" and u.target.name == var:
            step = 1
        elif u.k == "Assign" and u.op == "+=" and u.target.k == "Var" and u.target.name == var \
                and u.value.k == "Num" and type(u.value.value) is int and 0 < u.value.value < (1 << 31):
            step = u.value.value
        else:
            return None
        # the bound is evaluated once by range(), on every iteration by PHP: it must not change
        bound_vars = {x.name for x in P_walk(c.right) if x.k == "Var"}
        if var in bound_vars:
            return None
        body_assigned = assigned_vars(s.body)
        if bound_vars & set(body_assigned) or var in body_assigned:
            return None
        if any(x.k in ("Assign", "IncDec") for x in P_walk(c.right)):
            return None
        if any(x.k == "Index" for x in P_walk(c.right)) and stores_elements(s.body):
            return None
        others = [a for a in s.init if a is not inits[0]]
        if any(a.k != "Assign" or a.target.k != "Var" or a.target.name == var for a in others):
            return None
        if s.init.index(inits[0]) != len(s.init) - 1 and any(
                x.k == "Var" and x.name == var for a in others for x in P_walk(a.value)):
            return None
        # range() leaves the counter at its last value, PHP one step further:
        # the counter must not be used outside loops that own it
        if not self.counter_private(var):
            return None
        return var, inits[0].value, c, step, others

    def counter_private(self, var):
        """$var appears only in `for` statements whose counter it is."""
        def owned(stmts):
            for st in stmts:
                if st.k == "For" and any(a.k == "Assign" and a.target.k == "Var" and a.target.name == var
                                         for a in st.init):
                    continue
                if any(x.k == "Var" and x.name == var for e in stmt_exprs(st) for x in walk_expr(e)):
                    return False
                if not all(owned(b) for b in sub_blocks(st)):
                    return False
            return True
        return owned(self.body)

    def s_Foreach(self, s, ind):
        if s.byref:
            self.fail(s, "`foreach` by reference")
        arr = self.array_param(s.arr)
        if arr is None or self.ty[arr][0] != "arr":
            self.fail(s, "`foreach` over something other than an array parameter")
        if arr in assigned_vars(s.body) or any(
                x.k in ("Assign", "IncDec") and x.target.k == "Index" and x.target.base.k == "Var"
                and x.target.base.name == arr for st in walk_stmts(s.body) for e in stmt_exprs(st)
                for x in walk_expr(e)):
            self.fail(s, f"changes ${arr} while iterating over it (PHP iterates over a copy)")
        elem = self.ty[arr][1]
        for v in (s.key, s.val):
            if v is not None and v.k != "Var":
                self.fail(s, "`foreach` into something other than a variable")
        names = [v.name for v in (s.key, s.val) if v is not None]
        if len(set(names)) != len(names):
            self.fail(s, "`foreach` with the same variable as key and value")
        body_assigned = assigned_vars(s.body)
        for n in names:
            if n in self.py_params():
                self.fail(s, f"`foreach` assigns to the parameter ${n}")
            if n in body_assigned:
                self.fail(s, f"assigns to the loop variable ${n} inside the loop")
        val = s.val.name
        if s.key is None:
            self.declare(val, elem, s)
            self.emit(ind, f"for {self.py[val]} in {arr}:", s.line)
            self.loop_body(s.body, ind + 1)
            return
        key = s.key.name
        self.declare(key, INT, s)
        self.declare(val, elem, s)
        k = self.py[key]
        self.emit(ind, f"for {k} in range(0, len({arr})):", s.line)
        self.counters.append((key, True))
        try:
            self.emit(ind + 1, f"{self.py[val]} = {arr}[{k}]", s.line)
            self.loop_body(s.body, ind + 1)
        finally:
            self.counters.pop()

    def declare(self, name, ty, node):
        old = self.ty.get(name)
        if name in self.widen or (old is not None and old != ty):
            self.fail(node, f"${name} holds {tyname(old or FLOAT)} and later {tyname(ty)}")
        if name not in self.py:
            self.py[name] = self.fresh(name)
        self.ty[name] = ty

    # -- expressions
    def plain(self, x, node):
        if x.widened:
            self.fail(node, "a local that holds an int and later a float is used where the two differ "
                            "(initialise it with a float)")
        return x

    def cond(self, e):
        x = self.plain(self.ex(e), e)
        if x.ty == BOOL:
            return x.src
        if x.ty in (INT, FLOAT):
            return f"bool({x.src})"
        self.fail(e, f"{tyname(x.ty)} as a condition")

    def array_param(self, e):
        while e.k == "Paren":
            e = e.expr
        if e.k == "Var" and isinstance(self.ty.get(e.name), tuple) and e.name in self.py_params():
            return e.name
        return None

    def index_src(self, arr, idx):
        i = self.plain(self.ex(idx), idx)
        if i.ty != INT:
            self.fail(idx, f"an index that is {tyname(i.ty)} (PHP would convert it to an int key)")
        if i.nonneg or (i.const is not None and i.const >= 0):
            return i.src      # Python reads xs[i] for 0 <= i < len exactly as PHP; past the end both fail
        return f"_bfa_ix({i.src})"

    def var(self, e):
        name = e.name
        t = self.ty.get(name)
        if t is None:
            if name in self.assigned:
                self.fail(e, f"reads ${name} before it is assigned (PHP reads null)")
            self.fail(e, f"reads ${name}, which is never assigned")
        nonneg = any(c == name and nn for c, nn in self.counters)
        return E(self.py[name], t, nonneg=nonneg, widened=name in self.widen)

    def ex(self, e):
        meth = getattr(self, "e_" + e.k, None)
        if meth is None:
            self.fail(e, f"{e.k.lower()} is not supported")
        return meth(e)

    def e_Paren(self, e):
        x = self.ex(e.expr)
        return E(f"({x.src})", x.ty, x.const, x.nonneg, x.widened)

    def e_Num(self, e):
        v = e.value
        if type(v) is int:
            return E(int_lit(v), INT, const=v, nonneg=v >= 0)
        return E(float_lit(v), FLOAT, const=v)

    def e_Bool(self, e):
        return E("True" if e.value else "False", BOOL, const=e.value)

    def e_Null(self, e):
        self.fail(e, "`null`")

    def e_Var(self, e):
        return self.var(e)

    def e_Assign(self, e):
        self.fail(e, "an assignment inside an expression")

    def e_IncDec(self, e):
        self.fail(e, f"`{e.op}` inside an expression")

    def e_Index(self, e):
        arr = self.array_param(e.base)
        if arr is None:
            self.fail(e, "indexes something other than an array parameter")
        if e.index is None:
            self.fail(e, "`[]` outside an assignment")
        if self.ty[arr][0] == "str":
            self.fail(e, "a string offset outside ord() (it is a one-byte string)")
        return E(f"{arr}[{self.index_src(arr, e.index)}]", self.ty[arr][1])

    def e_Ternary(self, e):
        if e.then is None:
            self.fail(e, "the short ternary `?:`")
        c = self.cond(e.cond)
        a, b = self.plain(self.ex(e.then), e), self.plain(self.ex(e.orelse), e)
        if a.ty != b.ty or not isinstance(a.ty, str):
            self.fail(e, f"a ternary choosing between {tyname(a.ty)} and {tyname(b.ty)}")
        return E(f"({a.src} if {c} else {b.src})", a.ty)

    def e_Cast(self, e):
        x = self.plain(self.ex(e.operand), e)
        if e.to == "int":
            if x.ty == INT:
                return x
            if x.ty == FLOAT:
                return E(f"_bfa_trunc({x.src})", INT)
        elif e.to == "float":
            if x.ty == FLOAT:
                return x
            if x.ty == INT:
                return E(self.flt(x), FLOAT)
        elif e.to == "bool":
            if x.ty == BOOL:
                return x
            if x.ty in (INT, FLOAT):
                return E(f"bool({x.src})", BOOL)
        self.fail(e, f"the cast ({e.to}) of {tyname(x.ty)}")

    @staticmethod
    def flt(x):
        if x.ty == FLOAT:
            return x.src
        if x.const is not None and abs(x.const) <= 1 << 53:
            return float_lit(float(x.const))
        return f"float({x.src})"

    def e_Un(self, e):
        if e.op == "!":
            return E(f"(not {self.cond(e.operand)})", BOOL)
        x = self.plain(self.ex(e.operand), e)
        if x.ty not in (INT, FLOAT):
            self.fail(e, f"unary `{e.op}` on {tyname(x.ty)}")
        if e.op == "+":
            return x
        if e.op == "~":
            if x.ty != INT:
                self.fail(e, "`~` on a float")
            return E(f"(~{x.src})", INT)
        # PHP compiles -x as x * -1
        if x.const is not None:
            v = -x.const if x.ty == FLOAT or x.const != -(1 << 63) else None
            if v is not None:
                return self.e_Num(P.Node("Num", e.line, value=v, text=""))
        if x.ty == INT:
            return E(f"(-{x.src})", INT)
        return E(f"({x.src} * -1.0)", FLOAT)

    def e_Bin(self, e):
        return self.binop(e.op, e.left, e.right, e)

    def binop(self, op, ln, rn, node):
        if op in ("&&", "||", "and", "or", "xor"):
            a, b = self.cond(ln), self.cond(rn)
            if op == "xor":
                return E(f"({a} != {b})", BOOL)
            return E(f"({a} {'and' if op in ('&&', 'and') else 'or'} {b})", BOOL)
        if op in ("??", ".", "instanceof", "<=>"):
            self.fail(node, f"`{op}` is not supported")
        a, b = self.ex(ln), self.ex(rn)
        for x in (a, b):
            if not isinstance(x.ty, str):
                self.fail(node, f"`{op}` on {tyname(x.ty)}")
        if a.widened or b.widened:
            other = b if a.widened else a
            if op not in ("+", "-", "*", "/", "<", "<=", ">", ">=", "==", "!=") or other.widened \
                    or other.ty != FLOAT:
                self.fail(node, "a local that holds an int and later a float is combined with something other "
                                "than a float (initialise it with a float)")
        if op in ("==", "!=", "<", "<=", ">", ">=", "===", "!=="):
            if (a.ty == BOOL) != (b.ty == BOOL):
                self.fail(node, f"compares a bool with a number (PHP converts the number to a bool)")
            if op in ("===", "!=="):
                if a.ty != b.ty:
                    self.fail(node, f"`{op}` between {tyname(a.ty)} and {tyname(b.ty)}")
                op = op[:2]
            if a.ty == BOOL and op not in ("==", "!="):
                self.fail(node, "orders bools")
            return E(f"({a.src} {op} {b.src})", BOOL)
        if BOOL in (a.ty, b.ty):
            self.fail(node, f"`{op}` on a bool (PHP converts it to an int)")
        both_int = a.ty == INT and b.ty == INT
        if op in ("+", "-", "*"):
            return E(f"({a.src} {op} {b.src})", INT if both_int else FLOAT,
                     nonneg=both_int and a.nonneg and b.nonneg and op != "-")
        if op == "/":
            if both_int:
                self.fail(node, "`/` on two ints gives an int or a float depending on the values: use intdiv(), "
                                "or make an operand a float")
            return E(f"({a.src} / {b.src})", FLOAT)
        if op == "%":
            if not both_int:
                self.fail(node, "`%` on a float (PHP truncates it to an int first)")
            return E(f"_bfa_tmod({a.src}, {b.src})", INT)
        if op == "**":
            if b.ty != INT or b.const is None or not 0 <= b.const <= 64 or rn.k != "Num":
                self.fail(node, "`**` is supported with an integer literal exponent in [0, 64]")
            return E(f"({a.src} ** {b.const})", a.ty, nonneg=a.nonneg)
        if not both_int:
            self.fail(node, f"`{op}` on a float (PHP converts it to an int first)")
        if op == "<<":
            if b.const is None or not 0 <= b.const < 64:
                self.fail(node, "`<<` by something other than a constant in [0, 63]")
            return E(f"_bfa_wrap64({self.checked(a, ln)} << {b.const})", INT)
        if op == ">>":
            return E(f"({a.src} >> {b.src})", INT, nonneg=a.nonneg)
        if op in ("&", "|", "^"):
            return E(f"({self.checked(a, ln)} {op} {self.checked(b, rn)})", INT,
                     nonneg=op == "&" and (a.nonneg or b.nonneg) or op != "&" and a.nonneg and b.nonneg)
        self.fail(node, f"`{op}` is not supported")

    @staticmethod
    def checked(x, node):
        """An operand of a bitwise operator: arithmetic in it stays checked (PHP's overflow makes a float)."""
        n = node
        while n.k == "Paren":
            n = n.expr
        if n.k in ("Bin", "Un") and not x.src.startswith("_bfa_"):
            return f"_bfa_int({x.src})"
        return x.src

    # -- names
    def e_Const(self, e):
        name, key = self.resolve(e, e.name, e.kind, "const")
        own = self.file_const(e)
        if own is not None:
            return own
        if name is None or name not in BUILTIN_CONSTS:
            self.fail(e, f"reads the constant {e.name}, which is not a literal constant of this file or a known "
                         "builtin")
        self.no_shadow("const", key)
        v = BUILTIN_CONSTS[name]
        if type(v) is int:
            return E(int_lit(v), INT, const=v, nonneg=v >= 0)
        return E(float_lit(v), FLOAT, const=v)

    def file_const(self, e):
        """A `const`/`define` of this file with a literal value, re-checked on every call."""
        if e.kind not in ("T_STRING", "T_NAME_FULLY_QUALIFIED", "T_NAME_QUALIFIED"):
            return None
        ns = self.fd.ns
        if e.kind == "T_NAME_FULLY_QUALIFIED":
            cands = [e.name[1:]]
        elif e.kind == "T_NAME_QUALIFIED":
            cands = [f"{ns}\\{e.name}" if ns else e.name]
        else:
            if e.name in self.fd.uses.const:
                cands = [self.fd.uses.const[e.name]]
            else:
                cands = [f"{ns}\\{e.name}" if ns else e.name]
        for full in cands:
            hit = self.d.consts.get(full)
            if hit is None:
                continue
            v = P.literal_value(self.d, hit[0])
            if v is None or (type(v) is float and math.isnan(v)):
                self.fail(e, f"the constant {e.name} is not an int, float or bool literal")
            if "\\" in full:
                nsp, _, base = full.rpartition("\\")
                check = f"{nsp.lower()}\\{base}"
            else:
                check = full
            return self.const_ref("const:" + full, v, check=check)
        return None

    def e_ClassConst(self, e):
        c = self.fd.cls
        low = e.cls.lower()
        target = None
        if e.kind == "T_STATIC" or low in ("static", "parent"):
            self.fail(e, f"`{e.cls}::{e.name}` (late static binding or a parent's constant)")
        if low == "self":
            target = c
            if c is None:
                self.fail(e, "`self::` outside a class")
            if c.kind == "trait":
                self.fail(e, "`self::` in a trait means the using class")
        else:
            fq = None
            if e.kind == "T_NAME_FULLY_QUALIFIED":
                fq = e.cls[1:]
            elif e.kind == "T_STRING":
                imported = self.fd.uses.cls.get(low)
                fq = imported if imported else (f"{self.fd.ns}\\{e.cls}" if self.fd.ns else e.cls)
            elif e.kind == "T_NAME_QUALIFIED":
                fq = f"{self.fd.ns}\\{e.cls}" if self.fd.ns else e.cls
            target = self.d.classes.get((fq or "").lower())
            if target is None:
                self.fail(e, f"`{e.cls}::{e.name}` names a class that is not declared in this file")
        hit = target.consts.get(e.name)
        if hit is None:
            self.fail(e, f"`{e.cls}::{e.name}` is not declared in {target.fq} itself")
        v = P.literal_value(self.d, hit[0])
        if v is None or (type(v) is float and math.isnan(v)):
            self.fail(e, f"`{e.cls}::{e.name}` is not an int, float or bool literal")
        return self.const_ref(f"class:{target.fq}::{e.name}", v)

    def e_Call(self, e):
        name, key = self.resolve(e, e.name, e.kind, "fn")
        low = (name or "").lower()
        if low not in BUILTIN_FUNCS:
            self.fail(e, f"calls {e.name}() (only the builtins listed in the PHP pack are lowered; other "
                         "functions run as PHP)")
        self.no_shadow("fn", key)
        args = e.args
        n = len(args)

        def need(k):
            if n != k:
                self.fail(e, f"{low}() with {n} arguments")

        if low == "pi":
            need(0)
            return E(float_lit(math.pi), FLOAT, const=math.pi)
        if low in ("count", "sizeof", "strlen"):
            need(1)
            arr = self.array_param(args[0])
            if arr is None or (low == "strlen") != (self.ty[arr][0] == "str"):
                self.fail(e, f"{low}() of something other than {'a string' if low == 'strlen' else 'an array'} "
                             "parameter")
            return E(f"len({arr})", INT, nonneg=True)
        if low == "ord":
            need(1)
            a = args[0]
            while a.k == "Paren":
                a = a.expr
            if a.k != "Index" or a.index is None or self.array_param(a.base) is None \
                    or self.ty[self.array_param(a.base)][0] != "str":
                self.fail(e, "ord() of something other than `$s[$i]` for a string parameter $s")
            s = self.array_param(a.base)
            i = self.plain(self.ex(a.index), a)
            if i.ty != INT:
                self.fail(e, "a string offset that is not an int")
            # PHP string offsets: negative ones count from the end, like Python's
            return E(f"{s}[{i.src}]", INT, nonneg=True)
        xs = [self.plain(self.ex(a), e) for a in args]
        for x in xs:
            if x.ty not in (INT, FLOAT, BOOL):
                self.fail(e, f"{low}() of {tyname(x.ty)}")
        if low in ("intval", "floatval", "boolval"):
            need(1)
            to = {"intval": "int", "floatval": "float", "boolval": "bool"}[low]
            return self.e_Cast(P.Node("Cast", e.line, to=to, operand=args[0]))
        if any(x.ty == BOOL for x in xs):
            self.fail(e, f"{low}() of a bool")
        if low == "abs":
            need(1)
            return E(f"abs({xs[0].src})", xs[0].ty, nonneg=xs[0].ty == INT)
        if low == "sqrt":
            need(1)
            return E(f"math.sqrt({self.flt(xs[0])})", FLOAT)
        if low in ("floor", "ceil"):
            need(1)
            return E(f"_bfa_f{low}({self.flt(xs[0])})", FLOAT)
        if low in ("fmod", "fdiv"):
            need(2)
            pseudo = "_bfa_cfmod" if low == "fmod" else "_bfa_fdiv"
            return E(f"{pseudo}({self.flt(xs[0])}, {self.flt(xs[1])})", FLOAT)
        if low == "intdiv":
            need(2)
            if xs[0].ty != INT or xs[1].ty != INT:
                self.fail(e, "intdiv() of a float")
            return E(f"_bfa_tdiv({xs[0].src}, {xs[1].src})", INT)
        if low in ("min", "max"):
            need(2)
            if xs[0].ty != xs[1].ty:
                self.fail(e, f"{low}() of an int and a float (PHP returns one of them, unconverted)")
            return E(f"{low}({xs[0].src}, {xs[1].src})", xs[0].ty)
        if low in ("is_nan", "is_finite", "is_infinite"):
            need(1)
            if xs[0].ty != FLOAT:
                self.fail(e, f"{low}() of an int")
            fn = {"is_nan": "isnan", "is_finite": "isfinite", "is_infinite": "isinf"}[low]
            return E(f"math.{fn}({xs[0].src})", BOOL)
        self.fail(e, f"{low}() is not supported")


def P_walk(e):
    return walk_expr(e)


def ends_with_return(stmts):
    if not stmts:
        return False
    last = stmts[-1]
    if last.k == "Return":
        return True
    if last.k == "Block":
        return ends_with_return(last.body)
    if last.k == "If" and last.orelse is not None:
        return all(ends_with_return(b) for _, b in last.arms) and ends_with_return(last.orelse)
    return False


def translate(decls, fd):
    """(python source, params, return type, consts, guards, line map, mutated)."""
    widen = set()
    for _ in range(16):
        tr = Translator(decls, fd, widen)
        try:
            tr.block(tr.body, 1)
        except Widen as w:
            if str(w) in widen:
                raise Unsupported(f"${w} holds an int and a float")
            widen.add(str(w))
            continue
        break
    else:
        raise Unsupported("too many locals change from int to float")
    ret = tr.decl_ret or tr.ret or "void"
    if tr.decl_ret == "void" or (tr.decl_ret is None and tr.ret in (None, "void")):
        ret = "void"
    if ret != "void" and not ends_with_return(tr.body):
        # PHP returns null (or throws for a declared type) at the end: the original decides
        tr.emit(1, "assert False", fd.end_line)
    params = []
    for p in tr.params:
        t = p["type"]
        if t.startswith("slice<") and t != "slice<u8>" and p["name"] in tr.mutated:
            t = "mut_" + t
        params.append({"name": p["name"], "type": t})
    pyname = re.sub(r"\W", "_", fd.name)
    if keyword.iskeyword(pyname) or pyname in PY_RESERVED:
        pyname += "_"
    lines = [f"def {pyname}({', '.join(p['name'] for p in params)}):"]
    line_map = {1: fd.line}
    for ind, text, ln in tr.out:
        lines.append("    " * ind + text)
        if ln:
            line_map[len(lines)] = ln
    py = "\n".join(lines) + "\n"
    guards = sorted(tr.guards.values(), key=lambda g: (g["kind"], g["name"]))
    byref = [p["name"] for p in tr.params if p["byref"]]
    return py, params, ret, tr.consts, guards, line_map, byref, sorted(widen)
