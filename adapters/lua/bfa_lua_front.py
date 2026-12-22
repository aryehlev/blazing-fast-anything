"""Lua front-end: a Lua 5.4 function to the annotated Python that BFA's
lowering reads, keeping Lua's semantics exactly (or declining with a reason).

Types come from LuaLS annotations above the function:

    ---@param xs number[]
    ---@param floor number
    ---@return integer
    function M.count_above(xs, floor)

`integer` is a Lua integer (`i64`, two's-complement wraparound), `number`
a Lua float (`f64`: the glue runs the original for an integer argument,
since `3 // 2` and `3.0 // 2` differ), `boolean`, `string` (read-only bytes:
`#s`, `s:byte(i)`, `string.byte(s, i)`), and arrays `number[]` /
`integer[]` (proper sequences without a metatable; mutable when the function
assigns elements). No `---@return` means the function returns nothing.

How Lua differs from Python, and how the translation keeps Lua's meaning:

* integer `+ - *` and unary minus wrap around (`_bfa_wrap64`); `x + c` with
  a small constant is checked instead (an overflow runs the original), and
  inside `& mask` the lowering wraps on its own;
* `/` is always float division, x/0 is inf or nan (`_bfa_fdiv`); `//` and `%`
  floor on integers (the original runs for a zero divisor); float `//` is
  floor(a/b) (`_bfa_ffloor`); float `%` is not lowered;
* `^` is float `pow`, `x ^ 2` is `x * x` (Lua's own special case);
* `>>` is a logical shift; shift counts must be constants;
* integer/float comparisons are exact (the lowering falls back past 2^53);
* only nil and false are false (`_bfa_truthy`); `and`/`or`/`not` on booleans;
* indices are 1-based and out-of-range reads run the original
  (`xs[_bfa_ix(i - 1)]`); `for i = 1, #xs` becomes a 0-based counter so the
  lowering can vectorize it; `ipairs` over an array parameter;
* locals are block scoped (renamed) and fresh each iteration; a local that
  changes subtype (integer, then float) is declined;
* math.abs floor ceil sqrt max min fmod huge pi maxinteger mininteger, and
  module-level locals holding numbers or those functions: each is re-checked
  by the boundary glue on every call (a reassigned `math.sqrt` runs the
  original).

Anything else (strings beyond bytes, tables, closures, calls to other
functions, varargs, goto, metatables, ...) is declined with a reason.
"""

import keyword
import math
import os
import re

import bfa_host
import bfa_lua_parse as P

INT, FLOAT, BOOL = "int", "float", "bool"
PY_RESERVED = set(keyword.kwlist) | {"len", "range", "abs", "min", "max", "int", "float", "bool", "sum", "math",
                                     "print", "None", "True", "False"}
SMALL = 1 << 31
MATH_FUNCS = {"abs", "floor", "ceil", "sqrt", "max", "min", "fmod"}
MATH_CONSTS = {"huge": float("inf"), "pi": math.pi, "maxinteger": (1 << 63) - 1, "mininteger": -(1 << 63)}


class Unsupported(Exception):
    pass


# ------------------------------------------------------------------ files
class FuncDef:
    def __init__(self, function, install, func, stat, name):
        self.function = function   # the id: kernels.dot, Kernels.dot, dot
        self.install = install     # {"kind": "field"|"global", "path": [...]}
        self.func = func           # the Function node
        self.stat = stat           # the statement that defines it (comments sit above it)
        self.name = name           # its last name, for the generated Python
        self.line = stat.line
        self.end_line = func.end_line


class FileInfo:
    def __init__(self, rel, src):
        self.rel = rel
        self.src = src
        self.lines = bfa_host.split_lines(src)
        self.chunk = P.parse(src)
        self.declared = P.resolve(self.chunk)
        self.modname = module_name(rel)
        body = self.chunk.body
        self.module_var = None
        if body and body[-1].k == "Return" and len(body[-1].exprs) == 1 and body[-1].exprs[0].k == "Name":
            v = getattr(body[-1].exprs[0], "var", None)
            if v is not None and v.fn is None:
                self.module_var = v
        self.final_return = body[-1] if body and body[-1].k == "Return" else None
        self.defs = self._defs()

    def _defs(self):
        out, seen, local_fns = [], set(), {}

        def add(path, root_var, func, stat):
            if root_var is not None and root_var is self.module_var and len(path) >= 2:
                fid = self.modname + "." + ".".join(path[1:])
                install = {"kind": "field", "path": path[1:]}
            elif root_var is None:
                fid = ".".join(path)
                install = {"kind": "global", "path": path}
            else:
                return
            if fid not in seen:
                seen.add(fid)
                out.append(FuncDef(fid, install, func, stat, path[-1]))

        for s in self.chunk.body:
            if s.k == "LocalFunction":
                local_fns[s.var] = s
            elif s.k == "FunctionStat" and s.method is None:
                add(s.path, s.root.var, s.func, s)
            elif s.k == "Assign" and len(s.targets) == 1 and len(s.exprs) == 1:
                path = index_path(s.targets[0])
                if not path:
                    continue
                names, root = path
                e = s.exprs[0]
                if e.k == "Function":
                    add(names, root, e, s)
                elif e.k == "Name" and getattr(e, "var", None) in local_fns:
                    lf = local_fns[e.var]
                    add(names, root, lf.func, lf)
        return out

    def named(self):
        """[(line, name, line of the function that has the name)] of every function. One without a name goes by that of
        the function around it."""
        out = []

        def walk(x, name, around):      # name: of what the expression is stored in
            if isinstance(x, (list, tuple)):
                for y in x:
                    walk(y, None, around)
            elif not isinstance(x, P.Node):
                return
            elif x.k == "Function":
                around = (name, x.line) if name else around
                if around:
                    out.append((x.line, *around))
                walk(x.body, None, around)
            elif x.k == "LocalFunction":
                walk(x.func, x.name, around)
            elif x.k == "FunctionStat":
                walk(x.func, ".".join([*x.path, *([x.method] if x.method else [])]), around)
            elif x.k in ("Local", "Assign"):
                names = x.names if x.k == "Local" else [".".join((index_path(t) or [[getattr(t, "name", "")]])[0])
                                                        for t in x.targets]
                for k, e in enumerate(x.exprs):
                    walk(e, names[k] if k < len(names) else None, around)
            elif x.k == "Table":
                for kind, key, e in x.items:
                    walk(key if kind == "keyed" else None, None, around)
                    walk(e, f"{name}.{key}" if name and kind == "named" else None, around)
            else:
                for v in vars(x).values():
                    walk(v, None, around)

        walk(self.chunk.body, None, None)
        own = self.module_var.name + "." if self.module_var else ""
        return [(line, name.removeprefix(own) or name, at) for line, name, at in out]


def index_path(e):
    """`a.b.c` (string keys only) -> (["a", "b", "c"], var of a), else None."""
    names = []
    while e.k == "Index":
        if e.key.k != "String":
            return None
        try:
            names.insert(0, e.key.value.decode("ascii"))
        except UnicodeDecodeError:
            return None
        e = e.obj
    if e.k != "Name" or not names:
        return None
    return [e.name] + names, getattr(e, "var", None)


def module_name(rel):
    """kernels.lua -> kernels; lib/util.lua -> lib.util; pkg/init.lua -> pkg."""
    p = rel[:-4] if rel.endswith(".lua") else rel
    p = p.replace(os.sep, "/")
    if p.endswith("/init"):
        p = p[:-5]
    return p.replace("/", ".")


# ------------------------------------------------------------ annotations
def lua_type(t, line):
    t = t.strip()
    simple = {"number": "f64", "integer": "i64", "boolean": "bool", "string": "slice<u8>"}
    if t in simple:
        return simple[t]
    m = re.fullmatch(r"(number|integer)\[\]|table<\s*integer\s*,\s*(number|integer)\s*>", t)
    if m:
        elem = m.group(1) or m.group(2)
        return "slice<f64>" if elem == "number" else "slice<i64>"
    raise Unsupported(f"line {line}: type `{t}` is not supported (number, integer, boolean, string, number[], "
                      "integer[])")


def annotations(lines, def_line, names):
    """(param types, return type) from the LuaLS comment block above line `def_line`."""
    block = []
    i = def_line - 2
    while i >= 0 and lines[i].strip().startswith("--"):
        block.insert(0, (i + 1, lines[i].strip()))
        i -= 1
    params, ret, nret = {}, None, 0
    for ln, text in block:
        m = re.match(r"---\s*@param\s+([A-Za-z_][A-Za-z0-9_]*)(\??)\s+(.*)", text)
        if m:
            if m.group(2):
                raise Unsupported(f"line {ln}: optional parameter `{m.group(1)}?` (it may be nil)")
            ty = type_token(m.group(3))
            if ty.endswith("?") or "|" in ty:
                raise Unsupported(f"line {ln}: `{ty}` may be nil or of several types")
            params[m.group(1)] = lua_type(ty, ln)
            continue
        m = re.match(r"---\s*@return\s+(.*)", text)
        if m:
            nret += 1
            ty = type_token(m.group(1))
            if ty.endswith("?") or "|" in ty:
                raise Unsupported(f"line {ln}: return type `{ty}` may be nil or of several types")
            ret = "void" if ty == "nil" else lua_type(ty, ln)
            if ret.startswith("slice"):
                raise Unsupported(f"line {ln}: returning a table or string is not supported")
            continue
        if re.match(r"---\s*@(vararg|overload|generic)\b", text):
            raise Unsupported(f"line {ln}: `{text}` is not supported")
    if nret > 1:
        raise Unsupported("the function returns several values")
    if not params and ret is None and names:
        raise Unsupported("no LuaLS annotations: add `---@param name type` for each parameter and `---@return type` "
                          "above the function")
    missing = [n for n in names if n not in params]
    if missing:
        raise Unsupported(f"no `---@param` type for {', '.join(missing)}")
    return [params[n] for n in names], ret or "void"


def type_token(text):
    """The type at the start of an annotation's text (`table<integer, number>` has spaces)."""
    text = text.strip()
    depth, i = 0, 0
    while i < len(text):
        c = text[i]
        if c in "<(":
            depth += 1
        elif c in ">)":
            depth -= 1
        elif c.isspace() and depth == 0:
            break
        i += 1
    return text[:i]


# ------------------------------------------------------------- translation
class E:
    """A translated expression: Python source, type, and for integers an
    optional linear form base + off (base a Python expression) used to
    write 0-based indices without arithmetic."""

    def __init__(self, src, ty, base=None, off=0, nonneg=False, const=None):
        self.src, self.ty = src, ty
        self.base, self.off = (base, off) if base is not None or const is None else (None, const)
        self.nonneg = nonneg       # base >= 0 known (or, without base, the value >= 0)
        self.const = const

    def minus1(self):
        """(python source of value - 1, known >= 0)."""
        if self.const is not None and type(self.const) is int:
            return str(self.const - 1), self.const >= 1
        if self.base is not None:
            off = self.off - 1
            return lin_src(self.base, off), self.nonneg and off >= 0
        return f"({self.src} - 1)", False


def lin_src(base, off):
    if base is None:
        return str(off)
    if off == 0:
        return base
    return f"({base} + {off})" if off > 0 else f"({base} - {-off})"


def int_lit(v):
    return str(v) if v >= -(1 << 63) + 1 else f"({v + 1} - 1)"


def float_lit(v):
    if math.isnan(v):
        raise Unsupported("a NaN literal")
    if math.isinf(v):
        return "1e999" if v > 0 else "(-1e999)"
    return repr(v)


class Translator:
    def __init__(self, fi, fd, names, types, ret):
        self.fi, self.fd = fi, fd
        self.ret = ret
        self.out = []                  # (indent, text, lua line)
        self.used = set()
        self.py = {}                   # Var -> python name
        self.ty = {}                   # Var -> INT/FLOAT/BOOL, or ("arr", elem) / ("str",)
        self.loopv = {}                # Var -> (i0 python name, counter nonneg) for shifted loop variables
        self.consts = {}               # python name -> value
        self.const_names = {}          # python name -> Lua name
        self.const_py = {}             # Var -> python name
        self.guards = {}               # key -> guard spec
        self.mutated = set()
        self.loops = 0
        self.params = names
        for v, n, t in zip(fd.func.param_vars, names, types):
            if keyword.iskeyword(n) or n.startswith("_bfa"):
                raise Unsupported(f"parameter name `{n}` is reserved in the lowering; rename it")
            self.py[v] = n
            self.used.add(n)
            if t == "f64":
                self.ty[v] = FLOAT
            elif t == "i64":
                self.ty[v] = INT
            elif t == "bool":
                self.ty[v] = BOOL
            elif t == "slice<u8>":
                self.ty[v] = ("str",)
            else:
                self.ty[v] = ("arr", FLOAT if t == "slice<f64>" else INT)

    def fail(self, node, msg):
        ln = getattr(node, "line", None)
        raise Unsupported(f"line {ln}: {msg}" if ln else msg)

    def emit(self, ind, text, line):
        self.out.append((ind, text, line))

    def fresh(self, name):
        base = name + "_" if name in PY_RESERVED or name.startswith("_bfa") or keyword.iskeyword(name) else name
        cand, k = base, 1
        while cand in self.used:
            k += 1
            cand = f"{name}__{k}"
        self.used.add(cand)
        return cand

    def declare(self, v):
        self.py[v] = self.fresh(v.name)
        return self.py[v]

    # -- guards (re-checked by the glue on every call)
    def guard(self, root, path, expect):
        key = (root, tuple(path))
        self.guards[key] = {"root": root[0], "name": root[1] if len(root) > 1 else None, "path": list(path),
                            "expect": expect}

    # -- statements
    def block(self, stats, ind):
        if not stats:
            self.emit(ind, "pass", None)
            return
        for s in stats:
            self.stat(s, ind)

    def stat(self, s, ind):
        k = s.k
        meth = getattr(self, "s_" + k, None)
        if meth is None:
            self.fail(s, {"Goto": "`goto` is not supported", "Label": "labels are not supported",
                          "LocalFunction": "a nested function is not supported",
                          "FunctionStat": "a nested function definition is not supported",
                          "CallStat": "a call as a statement is not supported (kernels compute a value)"}
                      .get(k, f"`{k}` is not supported"))
        meth(s, ind)

    def s_Local(self, s, ind):
        if any(a == "close" for a in s.attribs):
            self.fail(s, "`<close>` variables are not supported")
        if len(s.exprs) > len(s.names):
            self.fail(s, "more values than names in a local declaration")
        vals = [self.expr(e) for e in s.exprs]
        for e, x in zip(s.exprs, vals):
            if x.ty not in (INT, FLOAT, BOOL):
                self.fail(e, "only numbers and booleans can be stored in locals")
        names = []
        for v in s.vars:
            names.append(self.declare(v))
        for v, x in zip(s.vars, vals):
            self.ty[v] = x.ty
        if len(vals) == 1:
            self.emit(ind, f"{names[0]} = {vals[0].src}", s.line)
        elif vals:
            self.emit(ind, f"{', '.join(names[:len(vals)])} = ({', '.join(x.src for x in vals)})", s.line)
        rest = [n for v, n in zip(s.vars[len(vals):], names[len(vals):]) if P.assigned_in(self.fd.func.body, v)]
        if rest:
            # `local x` is nil until assigned: unassigned again, every time this runs
            self.emit(ind, f"_bfa_unset({', '.join(rest)})", s.line)

    def target(self, t):
        if t.k == "Name":
            v = getattr(t, "var", None)
            if v is None:
                self.fail(t, f"assigns the global `{t.name}`")
            if v not in self.py:
                self.fail(t, f"assigns `{t.name}`, a variable outside the function")
            if v in self.loopv:
                self.fail(t, f"assigns the loop variable `{t.name}`")
            if isinstance(self.ty.get(v), tuple):
                self.fail(t, f"rebinds the {'string' if self.ty[v][0] == 'str' else 'array'} parameter `{t.name}`")
            return ("var", v)
        if t.k == "Index":
            arr = self.array_of(t.obj)
            if arr is None or self.ty[arr][0] != "arr":
                self.fail(t, "only elements of array parameters can be assigned")
            self.mutated.add(arr)
            return ("elem", arr, self.index(arr, t.key))
        self.fail(t, "unsupported assignment target")

    def s_Assign(self, s, ind):
        if len(s.targets) != len(s.exprs):
            self.fail(s, "the numbers of targets and values differ")
        if len(s.targets) > 1 and any(t.k != "Name" for t in s.targets):
            self.fail(s, "a multiple assignment to table elements (Lua leaves the order undefined)")
        vals = [self.expr(e) for e in s.exprs]
        tgts = [self.target(t) for t in s.targets]
        srcs = []
        for t, x, node in zip(tgts, vals, s.targets):
            if t[0] == "var":
                v = t[1]
                if x.ty not in (INT, FLOAT, BOOL):
                    self.fail(node, "only numbers and booleans can be stored in locals")
                have = self.ty.get(v)
                if have is None:
                    self.ty[v] = x.ty
                elif have != x.ty:
                    self.fail(node, f"`{v.name}` holds {lua_tyname(have)} and is assigned {lua_tyname(x.ty)} (Lua "
                                    f"changes its subtype at run time; initialise it as {lua_tyname(x.ty)})")
                srcs.append(self.py[v])
            else:
                _, arr, idx = t
                elem = self.ty[arr][1]
                if x.ty != elem:
                    self.fail(node, f"stores {lua_tyname(x.ty)} into an array of {lua_tyname(elem)}s (the glue would "
                                    "no longer see a uniform array)")
                srcs.append(f"{self.py[arr]}[{idx}]")
        if len(srcs) == 1:
            self.emit(ind, f"{srcs[0]} = {vals[0].src}", s.line)
        else:
            self.emit(ind, f"{', '.join(srcs)} = ({', '.join(x.src for x in vals)})", s.line)

    def s_Do(self, s, ind):
        self.block(s.body, ind)

    def s_If(self, s, ind):
        for i, (c, b) in enumerate(zip(s.conds, s.bodies)):
            self.emit(ind, f"{'if' if i == 0 else 'elif'} {self.cond(c)}:", c.line)
            self.block(b, ind + 1)
        if s.orelse is not None:
            self.emit(ind, "else:", s.line)
            self.block(s.orelse, ind + 1)

    def s_While(self, s, ind):
        self.emit(ind, f"while {self.cond(s.cond)}:", s.line)
        self.loop(s.body, ind + 1)

    def s_Repeat(self, s, ind):
        self.emit(ind, "while True:", s.line)
        self.loops += 1
        try:
            self.block(s.body, ind + 1)
            self.emit(ind + 1, f"if {self.cond(s.cond)}:", s.cond.line)
            self.emit(ind + 2, "break", s.cond.line)
        finally:
            self.loops -= 1

    def loop(self, body, ind):
        self.loops += 1
        try:
            self.block(body, ind)
        finally:
            self.loops -= 1

    def s_Break(self, s, ind):
        if not self.loops:
            self.fail(s, "`break` outside a loop")
        self.emit(ind, "break", s.line)

    def s_Return(self, s, ind):
        if not s.exprs:
            if self.ret != "void":
                self.fail(s, "returns nothing, but the annotation names a return type")
            self.emit(ind, "return", s.line)
            return
        if len(s.exprs) > 1:
            self.fail(s, "returns several values")
        if self.ret == "void":
            self.fail(s, "returns a value, but there is no `---@return` annotation")
        x = self.expr(s.exprs[0])
        want = {"i64": INT, "f64": FLOAT, "bool": BOOL}[self.ret]
        if x.ty != want:
            self.fail(s, f"returns {lua_tyname(x.ty)}, but the annotation says {lua_tyname(want)} (Lua does not "
                         "convert)")
        self.emit(ind, f"return {x.src}", s.line)

    def s_NumFor(self, s, ind):
        v = s.loop_var
        start, stop = self.expr(s.start), self.expr(s.stop)
        step = self.expr(s.step) if s.step is not None else None
        for x, node in ((start, s.start), (stop, s.stop), (step, s.step)):
            if x is not None and x.ty != INT:
                self.fail(node, "a numeric `for` over non-integer bounds (a float loop) is not supported")
        if step is not None and (step.const is None or type(step.const) is not int):
            self.fail(s.step, "a `for` step must be an integer constant")
        c = 1 if step is None else step.const
        assigned = P.assigned_in(s.body, v)
        if assigned:
            self.fail(s, f"assigns the loop variable `{s.var}` inside the loop")
        # for v = a, b, c  ==  for v0 in range(a - 1, b [- 2 if c < 0], c) with v = v0 + 1
        i0 = self.fresh(s.var)
        lo, lo_nonneg = start.minus1()
        if c > 0:
            hi = stop.src
        elif stop.base is not None or stop.const is not None:
            hi = lin_src(stop.base, stop.off - 2)
        else:
            hi = f"({stop.src} - 2)"
        rng = f"range({lo}, {hi})" if c == 1 else f"range({lo}, {hi}, {c})"
        self.py[v] = None
        self.loopv[v] = (i0, lo_nonneg and c > 0)
        self.ty[v] = INT
        self.emit(ind, f"for {i0} in {rng}:", s.line)
        self.loop(s.body, ind + 1)

    def s_GenFor(self, s, ind):
        if len(s.exprs) != 1 or s.exprs[0].k != "Call" or s.exprs[0].func.k != "Name" \
                or s.exprs[0].func.name != "ipairs" or len(s.exprs[0].args) != 1:
            self.fail(s, "only `for i, x in ipairs(array)` is supported (pairs and other iterators visit keys in "
                         "an order of their own)")
        call = s.exprs[0]
        self.global_func(call.func, "_G", "ipairs")
        arr = self.array_of(call.args[0])
        if arr is None or self.ty[arr][0] != "arr":
            self.fail(s, "ipairs over something other than an array parameter")
        if len(s.names) > 2:
            self.fail(s, "ipairs yields two values")
        a = self.py[arr]
        iv = s.loop_vars[0]
        xv = s.loop_vars[1] if len(s.names) == 2 else None
        for lv in s.loop_vars:
            if P.assigned_in(s.body, lv):
                self.fail(s, f"assigns the loop variable `{lv.name}` inside the loop")
        uses_i = uses_var(s.body, iv)
        elem = self.ty[arr][1]
        if xv is not None and not uses_i:
            # every element of a proper sequence, in order
            x = self.declare(xv)
            self.ty[xv] = elem
            self.emit(ind, f"for {x} in {a}:", s.line)
            self.loop(s.body, ind + 1)
            return
        i0 = self.fresh(iv.name)
        self.py[iv] = None
        self.loopv[iv] = (i0, True)
        self.ty[iv] = INT
        self.emit(ind, f"for {i0} in range(0, len({a})):", s.line)
        self.loops += 1
        try:
            if xv is not None:
                x = self.declare(xv)
                self.ty[xv] = elem
                self.emit(ind + 1, f"{x} = {a}[{i0}]", s.line)
            self.block(s.body, ind + 1)
        finally:
            self.loops -= 1

    # -- expressions
    def cond(self, e):
        x = self.expr(e)
        if x.ty == BOOL:
            return x.src
        if x.ty in (INT, FLOAT):
            return f"_bfa_truthy({x.src})"
        self.fail(e, "a table or string as a condition")

    def array_of(self, e):
        """The Var of an array or string parameter named by `e`, else None."""
        while e.k == "Paren":
            e = e.expr
        if e.k == "Name":
            v = getattr(e, "var", None)
            if v is not None and isinstance(self.ty.get(v), tuple):
                return v
        return None

    def index(self, arr, key):
        k = self.expr(key)
        if k.ty != INT:
            self.fail(key, "an index that is not an integer (Lua converts float keys; not supported)")
        src, nonneg = k.minus1()
        return src if nonneg else f"_bfa_ix({src})"

    def expr(self, e):
        meth = getattr(self, "e_" + e.k, None)
        if meth is None:
            self.fail(e, {"Nil": "`nil` is not supported in a kernel", "String": "strings are not supported in a kernel",
                          "Vararg": "`...` is not supported", "Function": "closures are not supported",
                          "Table": "table constructors are not supported (kernels allocate nothing)"}
                      .get(e.k, f"`{e.k}` is not supported"))
        return meth(e)

    def e_Paren(self, e):
        x = self.expr(e.expr)
        return E(f"({x.src})", x.ty, x.base, x.off, x.nonneg, x.const)

    def e_True(self, e):
        return E("True", BOOL)

    def e_False(self, e):
        return E("False", BOOL)

    def e_Number(self, e):
        v = e.value
        if type(v) is int:
            return E(int_lit(v), INT, nonneg=v >= 0, const=v)
        return E(float_lit(v), FLOAT, const=v)

    def e_Name(self, e):
        v = getattr(e, "var", None)
        if v is None:
            self.fail(e, f"reads the global `{e.name}` (only math functions and ipairs are supported)")
        if v in self.loopv:
            i0, nonneg = self.loopv[v]
            return E(f"({i0} + 1)", INT, base=i0, off=1, nonneg=nonneg)
        if v in self.py:
            t = self.ty.get(v)
            if t is None:
                self.fail(e, f"`{e.name}` is read before it holds a value (it is nil)")
            if isinstance(t, tuple):
                self.fail(e, f"the {'string' if t[0] == 'str' else 'array'} `{e.name}` can only be indexed, "
                             f"measured with # or iterated")
            return E(self.py[v], t)
        return self.upvalue(e, v)

    def upvalue(self, e, v):
        """A local of the enclosing chunk: a number constant (re-checked on every call)."""
        if v.fn is not None:
            self.fail(e, f"reads `{e.name}`, a local of an enclosing function")
        init = module_init(v)
        if init is None:
            self.fail(e, f"reads the upvalue `{e.name}`, which is not a local initialised with a number")
        kind, val = init
        if kind != "num":
            self.fail(e, f"`{e.name}` holds {val} and can only be called")
        if v.attrib != "const":
            exp = {"int": val} if type(val) is int else {"float": val.hex()}
            self.guard(("upvalue", v.name), [], exp)
        if v not in self.const_py:
            self.const_py[v] = self.fresh("C_" + v.name)
        py = self.const_py[v]
        self.consts[py] = {"float": val.hex()} if type(val) is float else val
        self.const_names[py] = v.name
        if type(val) is int:
            return E(py, INT, nonneg=val >= 0, const=val)
        return E(py, FLOAT, const=val)

    def global_func(self, node, lib, name):
        """`node` names the pristine `lib.name` (a global path or a module-level alias)."""
        exp = {"cfunc": [lib, name]}
        if node.k == "Name":
            v = getattr(node, "var", None)
            if v is None:
                if lib != "_G" or node.name != name:
                    self.fail(node, f"`{node.name}` is not `{name}`")
                self.guard(("env",), [name], exp)
                return
            init = module_init(v) if v.fn is None else None
            if init != ("func", f"{lib}.{name}" if lib != "_G" else name):
                self.fail(node, f"`{node.name}` is not known to be {name}")
            self.guard(("upvalue", v.name), [], exp)
            return
        path = index_path(node)
        if not path:
            self.fail(node, "unsupported call")
        names, root = path
        if root is None:
            self.guard(("env",), names, exp)
        else:
            init = module_init(root) if root.fn is None else None
            if init != ("lib", lib) or len(names) != 2:
                self.fail(node, f"`{names[0]}` is a local that is not known to be the {lib} library")
            self.guard(("upvalue", root.name), names[1:], exp)

    def callee(self, f):
        """(lib, name) for a call target that is a known library function, else None."""
        if f.k == "Name":
            v = getattr(f, "var", None)
            if v is None:
                return ("_G", f.name) if f.name == "ipairs" else None
            init = module_init(v) if v.fn is None else None
            if init and init[0] == "func":
                lib, _, name = init[1].rpartition(".")
                return (lib or "_G", name)
            return None
        path = index_path(f)
        if path and len(path[0]) == 2:
            names, root = path
            if root is None:
                return names[0], names[1]
            init = module_init(root) if root.fn is None else None
            if init and init[0] == "lib":
                return init[1], names[1]
        return None

    def e_Index(self, e):
        arr = self.array_of(e.obj)
        if arr is not None:
            t = self.ty[arr]
            if t[0] == "str":
                self.fail(e, "indexing a string gives a string method; use s:byte(i)")
            return E(f"{self.py[arr]}[{self.index(arr, e.key)}]", t[1])
        path = index_path(e)
        if path and len(path[0]) == 2 and path[0][1] in MATH_CONSTS:
            names, root = path
            if root is None and names[0] == "math" or (root is not None and root.fn is None
                                                       and module_init(root) == ("lib", "math")):
                val = MATH_CONSTS[names[1]]
                exp = {"int": val} if type(val) is int else {"float": val.hex()}
                if root is None:
                    self.guard(("env",), names, exp)
                else:
                    self.guard(("upvalue", root.name), names[1:], exp)
                if type(val) is int:
                    return E(int_lit(val), INT, nonneg=val >= 0, const=val)
                return E(float_lit(val), FLOAT, const=val)
        self.fail(e, "indexing anything but an array parameter (or math constants)")

    def e_Method(self, e):
        s = self.array_of(e.obj)
        if s is not None and self.ty[s][0] == "str" and e.name == "byte":
            self.guard(("strmeta",), ["__index", "byte"], {"cfunc": ["string", "byte"]})
            return self.byte(s, e.args, e)
        self.fail(e, f"method call `:{e.name}` (only s:byte(i) on a string parameter)")

    def byte(self, s, args, e):
        if len(args) > 1:
            self.fail(e, "string.byte with a range returns several values")
        if not args:
            return E(f"{self.py[s]}[_bfa_ix(0)]", INT)
        return E(f"{self.py[s]}[{self.index(s, args[0])}]", INT)

    def e_Call(self, e):
        c = self.callee(e.func)
        if c is None:
            what = e.func.name if e.func.k == "Name" else (".".join(index_path(e.func)[0]) if index_path(e.func) else "?")
            self.fail(e, f"calls `{what}` (only math.abs floor ceil sqrt max min fmod and string.byte; inline other "
                         "functions)")
        lib, name = c
        if lib == "string" and name == "byte":
            if not e.args:
                self.fail(e, "string.byte without a string")
            s = self.array_of(e.args[0])
            if s is None or self.ty[s][0] != "str":
                self.fail(e, "string.byte on something other than a string parameter")
            self.global_func(e.func, lib, name)
            return self.byte(s, e.args[1:], e)
        if lib != "math" or name not in MATH_FUNCS:
            self.fail(e, f"calls `{lib}.{name}`" if lib != "_G" else f"calls `{name}` outside a for loop")
        self.global_func(e.func, lib, name)
        args = [self.expr(a) for a in e.args]
        for a, node in zip(args, e.args):
            if a.ty not in (INT, FLOAT):
                self.fail(node, f"math.{name} of a {lua_tyname(a.ty)}")
        if name in ("max", "min"):
            if not args:
                self.fail(e, f"math.{name}() without arguments raises")
            if len({a.ty for a in args}) > 1:
                self.fail(e, f"math.{name} of integers and floats returns one of them unchanged (its subtype "
                             "depends on the values)")
            if len(args) == 1:
                return args[0]
            return E(f"{name}({', '.join(a.src for a in args)})", args[0].ty)
        if name == "fmod":
            if len(args) != 2:
                self.fail(e, "math.fmod takes two arguments")
            a, b = args
            if a.ty == INT and b.ty == INT:
                return E(f"_bfa_tmod({a.src}, {b.src})", INT)
            return E(f"_bfa_cfmod({a.src}, {b.src})", FLOAT)
        if len(args) != 1:
            self.fail(e, f"math.{name} takes one argument")
        x = args[0]
        if name == "abs":
            return E(f"abs({x.src})", x.ty)
        if name in ("floor", "ceil"):
            if x.ty == INT:
                return x
            # math.floor gives an integer when the result fits (else a float: the original runs)
            return E(f"math.{name}({x.src})", INT)
        return E(f"math.sqrt({x.src})", FLOAT)

    def e_UnOp(self, e):
        op = e.op
        if op == "#":
            arr = self.array_of(e.operand)
            if arr is None:
                self.fail(e, "`#` of something other than an array or string parameter")
            n = f"len({self.py[arr]})"
            return E(n, INT, base=n, off=0, nonneg=True)
        x = self.expr(e.operand)
        if op == "not":
            if x.ty == BOOL:
                return E(f"(not {x.src})", BOOL)
            if x.ty in (INT, FLOAT):
                return E(f"(not _bfa_truthy({x.src}))", BOOL)
            self.fail(e, "`not` of a table or string")
        if op == "-":
            if x.ty == FLOAT:
                if x.const is not None:
                    return E(float_lit(-x.const), FLOAT, const=-x.const)
                return E(f"(-{x.src})", FLOAT)
            if x.ty == INT:
                if x.const is not None:
                    v = P.to_int64(-x.const)
                    return E(int_lit(v), INT, nonneg=v >= 0, const=v)
                return E(f"_bfa_wrap64(-{x.src})", INT)
        if op == "~" and x.ty == INT:
            return E(f"(~{x.src})", INT)
        self.fail(e, f"unary `{op}` on a {lua_tyname(x.ty)}")

    def e_BinOp(self, e, masked=False):
        op = e.op
        if op in ("and", "or"):
            a, b = self.expr(e.left), self.expr(e.right)
            if a.ty != BOOL or b.ty != BOOL:
                self.fail(e, f"`{op}` on values that may not be booleans (Lua returns an operand)")
            return E(f"({a.src} {op} {b.src})", BOOL)
        if op == "..":
            self.fail(e, "string concatenation is not supported")
        # the low bits of + - * & | ~ depend only on the operands' low bits: under a
        # constant mask the lowering computes them wrapping, so they need no wrap here
        sub_masked = (op == "&" and (self.const_int(e.right) is not None and self.const_int(e.right) >= 0
                                     or self.const_int(e.left) is not None and self.const_int(e.left) >= 0)) \
            or (masked and op in ("+", "-", "*", "&", "|", "~"))
        a = self.operand(e.left, sub_masked)
        b = self.operand(e.right, sub_masked)
        for x, node in ((a, e.left), (b, e.right)):
            if x.ty not in (INT, FLOAT, BOOL):
                self.fail(node, "arithmetic on a table or string")
        if op in ("==", "~=", "<", "<=", ">", ">="):
            py = {"~=": "!="}.get(op, op)
            if a.ty == BOOL or b.ty == BOOL:
                if not (a.ty == BOOL and b.ty == BOOL and op in ("==", "~=")):
                    self.fail(e, f"`{op}` between a boolean and {'a number' if a.ty != b.ty else 'a boolean'}")
            return E(f"({a.src} {py} {b.src})", BOOL)
        if a.ty == BOOL or b.ty == BOOL:
            self.fail(e, f"`{op}` on a boolean raises in Lua")
        if op in ("+", "-", "*"):
            if a.ty == INT and b.ty == INT:
                c = b.const if op != "*" else None
                if c is not None and abs(c) < SMALL and a.const is None:
                    off = c if op == "+" else -c
                    if a.base is not None:
                        return E(lin_src(a.base, a.off + off), INT, base=a.base, off=a.off + off, nonneg=a.nonneg)
                    return E(lin_src(a.src, off), INT, base=a.src, off=off, nonneg=a.nonneg)
                if a.const is not None and b.const is not None:
                    v = P.to_int64({"+": a.const + b.const, "-": a.const - b.const, "*": a.const * b.const}[op])
                    return E(int_lit(v), INT, nonneg=v >= 0, const=v)
                if op == "+" and a.const is not None and abs(a.const) < SMALL:
                    return E(f"({a.src} + {b.src})", INT, base=b.base if b.base is not None else b.src,
                             off=(b.off if b.base is not None else 0) + a.const, nonneg=b.nonneg)
                inner = f"{a.src} {op} {b.src}"
                if masked:
                    return E(f"({inner})", INT)
                return E(f"_bfa_wrap64({inner})", INT)
            return E(f"({self.flt(a)} {op} {self.flt(b)})", FLOAT)
        if op == "/":
            return E(f"_bfa_fdiv({a.src}, {b.src})", FLOAT)
        if op == "//":
            if a.ty == INT and b.ty == INT:
                return E(f"({a.src} // {b.src})", INT)
            return E(f"_bfa_ffloor(_bfa_fdiv({a.src}, {b.src}))", FLOAT)
        if op == "%":
            if a.ty == INT and b.ty == INT:
                return E(f"({a.src} % {b.src})", INT)
            self.fail(e, "float `%` is not lowered (Lua's rule for the sign of a zero remainder differs from "
                         "Python's)")
        if op == "^":
            k = b.const
            if k is None or not math.isfinite(k) or float(k) != int(k) or not 0 <= k <= 64:
                self.fail(e, "`^` only with a constant integral exponent in [0, 64]")
            base = self.flt(a)
            if int(k) == 2:
                return E(f"({base} * {base})", FLOAT)  # Lua: (b == 2) ? a*a : pow(a, b)
            return E(f"({base} ** {int(k)})", FLOAT)
        if op in ("&", "|", "~"):
            if a.ty != INT or b.ty != INT:
                self.fail(e, f"bitwise `{op}` on a float (Lua converts or raises)")
            return E(f"({a.src} {'^' if op == '~' else op} {b.src})", INT)
        if op in ("<<", ">>"):
            if a.ty != INT or b.ty != INT:
                self.fail(e, f"`{op}` on a float")
            k = b.const
            if k is None:
                self.fail(e, f"`{op}` by a variable count is not supported (use a constant)")
            if op == ">>":
                k = -k
            if k <= -64 or k >= 64:
                return E("0", INT, nonneg=True, const=0)
            if k == 0:
                return a
            if k > 0:
                return E(f"_bfa_wrap64({a.src} << {k})", INT)
            k = -k
            # a logical shift: the arithmetic one, without the copies of the sign bit
            return E(f"(({a.src} >> {k}) & {(1 << (64 - k)) - 1})", INT, nonneg=True)
        self.fail(e, f"operator `{op}` is not supported")

    def operand(self, e, masked):
        if masked and e.k == "BinOp":
            return self.e_BinOp(e, masked=True)
        if masked and e.k == "Paren" and e.expr.k == "BinOp":
            x = self.e_BinOp(e.expr, masked=True)
            return E(f"({x.src})", x.ty)
        return self.expr(e)

    def const_int(self, e):
        while e.k == "Paren":
            e = e.expr
        if e.k == "Number" and type(e.value) is int:
            return e.value
        if e.k == "Name" and getattr(e, "var", None) is not None and e.var.fn is None and e.var not in self.py:
            init = module_init(e.var)
            if init and init[0] == "num" and type(init[1]) is int:
                return init[1]
        return None

    @staticmethod
    def flt(x):
        if x.ty == FLOAT:
            return x.src
        if x.const is not None and abs(x.const) <= 1 << 53:
            return float_lit(float(x.const))
        return f"float({x.src})"


def lua_tyname(t):
    return {INT: "an integer", FLOAT: "a float", BOOL: "a boolean"}.get(t, "a table")


def uses_var(stats, var):
    found = []

    def ex(e):
        if e is None or found:
            return
        if e.k == "Name" and getattr(e, "var", None) is var:
            found.append(e)
        for f in ("obj", "key", "func", "left", "right", "operand", "expr"):
            x = getattr(e, f, None)
            if isinstance(x, P.Node):
                ex(x)
        for f in ("args",):
            for x in getattr(e, f, None) or []:
                ex(x)

    def st(s):
        for f in ("cond", "start", "stop", "step", "call"):
            x = getattr(s, f, None)
            if isinstance(x, P.Node):
                ex(x)
        for f in ("exprs", "targets", "conds"):
            for x in getattr(s, f, None) or []:
                ex(x)
        for b in P._sub_blocks(s):
            for x in b:
                st(x)

    for s in stats:
        st(s)
    return bool(found)


def module_init(v):
    """What a chunk-level local holds for good: ("num", value), ("func", "math.sqrt"),
    ("lib", "math"), or None. The glue re-checks the value on every call."""
    d = v.decl
    if d is None or d.k != "Local" or v.attrib == "close":
        return None
    try:
        i = d.vars.index(v)
    except (AttributeError, ValueError):
        return None
    if i >= len(d.exprs):
        return None
    e = d.exprs[i]
    num = const_number(e)
    if num is not None:
        return ("num", num)
    if e.k == "Name" and getattr(e, "var", None) is None:
        if e.name == "ipairs":
            return ("func", "ipairs")
        if e.name in ("math", "string"):
            return ("lib", e.name)
        return None
    path = index_path(e)
    if path and path[1] is None and len(path[0]) == 2:
        lib, name = path[0]
        if lib == "math" and name in MATH_FUNCS or (lib == "string" and name == "byte"):
            return ("func", f"{lib}.{name}")
        if lib == "math" and name in MATH_CONSTS:
            return ("num", MATH_CONSTS[name])
    return None


def const_number(e):
    """A numeric literal, possibly negated (Lua folds these the same way)."""
    neg = False
    while e.k in ("UnOp", "Paren"):
        if e.k == "Paren":
            e = e.expr
            continue
        if e.op != "-":
            return None
        neg = not neg
        e = e.operand
    if e.k != "Number":
        return None
    v = e.value
    if neg:
        v = P.to_int64(-v) if type(v) is int else -v
    return v


def translate(fi, fd):
    """(python source, params, return type, consts, const names, guards, line map)."""
    f = fd.func
    if f.vararg:
        raise Unsupported(f"line {fd.line}: varargs (`...`) are not supported")
    if "_ENV" in fi.declared:
        raise Unsupported(f"{fi.rel} declares `_ENV`, which changes what globals mean")
    names = list(f.params)
    types, ret = annotations(fi.lines, fd.stat.line, names)
    tr = Translator(fi, fd, names, types, ret)
    tr.block(f.body, 1)
    params = []
    for v, n, t in zip(f.param_vars, names, types):
        if t.startswith("slice<") and v in tr.mutated:
            t = "mut_" + t
        params.append({"name": n, "type": t})
    pyname = re.sub(r"[^A-Za-z0-9_]", "_", fd.name)
    if keyword.iskeyword(pyname):
        pyname += "_"
    lines = [f"def {pyname}({', '.join(names)}):"]
    line_map = {1: fd.line}
    for ind, text, ln in tr.out:
        lines.append("    " * ind + text)
        if ln:
            line_map[len(lines)] = ln
    py = "\n".join(lines) + "\n"
    guards = sorted(tr.guards.values(), key=lambda g: (g["root"], g["name"] or "", g["path"]))
    return py, params, ret, tr.consts, tr.const_names, guards, line_map
