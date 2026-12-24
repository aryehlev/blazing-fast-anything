"""Lower a restricted, annotated subset of Python straight to assembly.

The function's AST is translated to BFA's assembly IR (bfa_asm) and written
out as x86-64 or AArch64 assembly; no other language sits in between. The
output reproduces Python semantics *exactly* or declines the input:

* ints are int64 with overflow checks; any overflow returns BFA_FALLBACK so the
  original (arbitrary-precision) Python code produces the result;
* `//` and `%` round toward negative infinity, for ints and floats (the float
  versions are CPython's own algorithms, calling the C library's fmod and
  floor exactly where CPython does);
* floats are evaluated one IEEE operation at a time, never fused or
  reassociated;
* anything that would raise (IndexError, ZeroDivisionError, ValueError,
  OverflowError, UnboundLocalError, a failing assert) returns BFA_FALLBACK.

By default only the baseline instruction set is used (SSE2 on x86-64,
ARMv8.0 with Advanced SIMD on AArch64). Loops that count the elements of a
float list meeting a condition, or that rewrite each element of a float list
from itself and loop-invariant values, run two lanes per instruction (four
for an AVX2 target): each lane is the same IEEE operation the scalar code
would do on that element, and the count is exact integer arithmetic, so the
result is identical. Leftover elements run through the scalar loop. An AVX2
lowering is only made for a function with such a loop: anywhere else it
would be the baseline code needing a newer CPU. `if test: n += c` adds the truth of
the test instead of branching on it. The lowering is *not* trusted: its output is just another
candidate and goes through the same differential, fuzzing and memory gates as
AI output.

Other languages reach the lowering through a front-end that rewrites their
function as this annotated Python, keeping its own semantics explicit with
pseudo-builtins where they differ from Python's (all named `_bfa_*`):

    _bfa_truthy(x)     a condition in a language where only nil/false are false
                       (Ruby, Lua): True for any int or float, x for a bool
    _bfa_fdiv(a, b)    IEEE division: a / b as floats, x/0 gives inf or nan
    _bfa_tdiv(a, b)    integer division truncating toward zero (C, Go, Java, ...)
    _bfa_tmod(a, b)    the remainder of _bfa_tdiv (sign of a)
    _bfa_cfmod(a, b)   C's fmod(a, b)
    _bfa_ffloor(x), _bfa_fceil(x), _bfa_ftrunc(x)   rounding that stays a float
    _bfa_trunc(x)      float to int, toward zero (fallback for nan, inf, overflow)
    _bfa_wrap64(e)     e with two's-complement int64 wraparound instead of a
                       fallback on overflow (+ - * & | ^ ~ << by a constant)
    _bfa_wrap32(e)     e wrapped to int32, sign-extended
    _bfa_u32(e)        e wrapped to uint32
    _bfa_div(a, b)     ints: a // b (floor); otherwise _bfa_fdiv (Ruby's `/`)
    _bfa_imod(a, b)    ints only: a % b (floor), declined for floats
    _bfa_int(x), _bfa_float(x)   x, declined unless it has that type
    _bfa_unset(x, ...) (a statement) the variables are unassigned again
    xs[_bfa_ix(i)]     an index that must lie in 0 <= i < len(xs) (no Python-style
                       negative indices): anything else falls back

Parameter and result types: bigint (checked int64, fallback on overflow),
i64 and i32 (fixed width: wrap explicitly with _bfa_wrap64/_bfa_wrap32
where the source wraps; a result or element store that does not fit falls
back), f64, bool, and slice<T>/mut_slice<T> of bigint, i64, i32, f64, u8.

Anything that would fail in the source language still returns BFA_FALLBACK,
so the original produces the result or the error.
"""

import ast

import bfa_asm as A
from bfa_asm import F, I

INT, FLOAT, BOOL = "int", "float", "bool"
SCALAR = {"bigint": INT, "i64": INT, "i32": INT, "f64": FLOAT, "bool": BOOL}
SEQ = {"bigint": INT, "i64": INT, "i32": INT, "f64": FLOAT, "u8": INT}
# Fixed-width element and result types: (load/store kind, bytes, range or None).
WIDTH = {"u8": ("u8", 1, (0, 255)), "i32": ("i32", 4, (-(1 << 31), (1 << 31) - 1))}
EXACT53 = 1 << 53
INT64_MIN, INT64_MAX = -(1 << 63), (1 << 63) - 1
SIGN = 1 << 63
MAX_INT_ARGS = {"x86_64": 6, "aarch64": 8}
WRAP = {ast.Add: "add", ast.Sub: "sub", ast.Mult: "mul", ast.BitAnd: "and", ast.BitOr: "or", ast.BitXor: "xor"}

CMP = {"Eq": "eq", "NotEq": "ne", "Lt": "lt", "LtE": "le", "Gt": "gt", "GtE": "ge"}
SWAP = {"eq": "eq", "ne": "ne", "lt": "gt", "le": "ge", "gt": "lt", "ge": "le"}


class Unsupported(Exception):
    pass


def _names(node):
    return {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}


def _is_fdiv(node):
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "_bfa_fdiv" \
        and len(node.args) == 2 and not node.keywords


def _increment(st):
    """`n += c` or `n = n + c` with an int literal c: (n, c), else None."""
    if isinstance(st, ast.AugAssign) and isinstance(st.op, ast.Add) and isinstance(st.target, ast.Name):
        n, v = st.target.id, st.value
    elif isinstance(st, ast.Assign) and len(st.targets) == 1 and isinstance(st.targets[0], ast.Name) \
            and isinstance(st.value, ast.BinOp) and isinstance(st.value.op, ast.Add) \
            and isinstance(st.value.left, ast.Name) and st.value.left.id == st.targets[0].id:
        n, v = st.targets[0].id, st.value.right
    else:
        return None
    if isinstance(v, ast.Constant) and type(v.value) is int and -(1 << 31) <= v.value < (1 << 31) and v.value:
        return n, v.value
    return None


class _VLoop:
    """What a vectorizable loop reads and writes."""

    def __init__(self, var, counter, sp):
        self.var = var          # `for var in sp` (sequence form) ...
        self.counter = counter  # ... or `for counter in range(...)`, elements as seq[counter]
        self.sp = sp
        self.assigned = set()   # names the body assigns
        self.written = None     # the sequence a map loop rewrites
        self.seqs = {}          # sequences read at the counter
        self.count = None       # (n, c) for a counting loop
        self.target = None      # map loop: the expression stored at xs[counter]


class _Unknown(Exception):
    """Dry run met a variable whose type is not inferred yet."""


def abi_args(contract):
    """The kernel's arguments in ABI order: [(class, what)]."""
    out = []
    for p in contract["params"]:
        t = p["type"]
        if t in SCALAR:
            out.append((F if t == "f64" else I, p["name"]))
        else:
            out += [(I, p["name"]), (I, p["name"] + "_len")]
    if contract["returns"] != "void":
        out.append((I, "out"))
    return out


def check_abi(contract, arch):
    """Kernels take their arguments in registers only."""
    args = abi_args(contract)
    ni = sum(1 for c, _ in args if c == I)
    nf = sum(1 for c, _ in args if c == F)
    if ni > MAX_INT_ARGS[arch] or nf > 8:
        raise Unsupported(
            f"the kernel would take {ni} integer and {nf} float arguments; the kernel ABI passes at most "
            f"{MAX_INT_ARGS[arch]} integer and 8 float arguments, all in registers")


def _names(node):
    return {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}


def _stores(nodes):
    out = set()
    for s in nodes:
        for n in ast.walk(s):
            if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
                out.add(n.id)
    return out


class Lowerer:
    def __init__(self, contract, fn, consts, target, source="Python"):
        self.source = source
        self.fn = fn
        self.consts = consts
        self.t = target
        self.params = {}
        for p in contract["params"]:
            t = p["type"]
            info = {"name": p["name"]}
            if t in SCALAR:
                info.update(seq=False, ty=SCALAR[t], i32=(t == "i32"))
            elif t.startswith(("slice<", "mut_slice<")):
                elem = t[t.index("<") + 1:-1]
                if elem not in SEQ:
                    raise Unsupported(f"sequence element type {elem}")
                info.update(seq=True, elem=SEQ[elem], mut=t.startswith("mut"), u8=(elem == "u8"),
                            width=WIDTH.get(elem))
            else:
                raise Unsupported(f"parameter type {t}")
            self.params[p["name"]] = info
        r = contract["returns"]
        if r != "void" and r not in SCALAR:
            raise Unsupported(f"return type {r}")
        self.ret_ty = None if r == "void" else SCALAR[r]
        self.ret_i32 = r == "i32"
        check_abi(contract, target.arch)
        self.args = abi_args(contract)
        self.vars = {n: i["ty"] for n, i in self.params.items() if not i["seq"]}
        self.local_names = _stores([fn]) - set(self.params)
        self.reassigned = _stores([fn]) & set(self.params)
        self.dry = False
        self.vectors = True
        self.vectorized = False
        self.da = set(self.vars)
        self.loops = []
        self.nonneg = set()   # loop counters known to be >= 0
        self.inbounds = {}    # loop counter -> sequences it indexes in bounds
        self.symbol = contract["symbol"]
        self.function = contract["function"]

    # ---------------------------------------------------------------- utils
    def fail(self, node, msg):
        line = getattr(node, "lineno", "?")
        raise Unsupported(f"line {line}: {msg}")

    def type_only(self, node):
        saved = (self.dry, self.f, set(self.da) if self.da is not None else None)
        self.dry, self.f = True, self.scratch
        try:
            return self.expr(node)[1]
        finally:
            self.dry, self.f, self.da = saved

    def seq_param(self, node):
        if isinstance(node, ast.Name) and node.id in self.params and self.params[node.id]["seq"]:
            return self.params[node.id]
        return None

    def as_int(self, v, ty):
        """bool is an int subclass in Python: widen it (already 0/1)."""
        return (v, INT) if ty == BOOL else (v, ty)

    def to_float(self, v, ty):
        return v if ty == FLOAT else self.f.i2f(v)

    # -------------------------------------------------------- type inference
    def infer(self):
        self.dry = True
        self.f = self.scratch
        try:
            for _ in range(len(self.local_names) + 3):
                progress = False
                for node in ast.walk(self.fn):
                    for name, ty in self._assignments(node):
                        if name in self.params and self.params[name]["seq"]:
                            self.fail(node, f"rebinding sequence parameter `{name}`")
                        old = self.vars.get(name)
                        if old is None:
                            self.vars[name] = ty
                            progress = True
                        elif old != ty:
                            self.fail(node, f"`{name}` holds both {old} and {ty}; Python would change its "
                                            f"type at runtime (initialise it with the right type, e.g. 0.0)")
                if not progress:
                    break
        finally:
            self.dry = False
        missing = sorted(n for n in self.local_names if n not in self.vars)
        if missing:
            raise Unsupported(f"cannot infer the type of {', '.join(missing)}")

    def _try_type(self, node):
        try:
            self.da = set(self.vars) | self.local_names
            return self.expr(node)[1]
        except _Unknown:
            return None

    def _assignments(self, node):
        out = []
        if isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name):
                    ty = self._try_type(node.value)
                    if ty:
                        out.append((t.id, ty))
                elif isinstance(t, ast.Tuple) and isinstance(node.value, ast.Tuple) \
                        and len(t.elts) == len(node.value.elts):
                    for tt, vv in zip(t.elts, node.value.elts):
                        if isinstance(tt, ast.Name):
                            ty = self._try_type(vv)
                            if ty:
                                out.append((tt.id, ty))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            ty = self._try_type(node.value)
            if ty:
                out.append((node.target.id, ty))
        elif isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Name):
            if node.target.id in self.vars:
                ty = self._try_type(ast.BinOp(left=ast.Name(id=node.target.id, ctx=ast.Load()),
                                              op=node.op, right=node.value))
                if ty:
                    out.append((node.target.id, ty))
        elif isinstance(node, ast.For) and isinstance(node.target, ast.Name):
            it = node.iter
            sp = self.seq_param(it)
            if sp:
                out.append((node.target.id, sp["elem"]))
            elif isinstance(it, ast.Call) and isinstance(it.func, ast.Name) and it.func.id == "range":
                out.append((node.target.id, INT))
        return out

    # ------------------------------------------------------------ generation
    def gen(self):
        m = A.Module(self.t, title=(
            f"Kernel for {self.function}, lowered from {self.source} by BFA's assembly writer:\n"
            "exact semantics, checked int64 arithmetic, status 1 (BFA_FALLBACK) wherever\n"
            f"{self.source} would raise or need a bigint."))
        self.m = m
        args = self.args
        f = m.func(self.symbol, [c for c, _ in args], ret=I, exported=True)
        self.f = f
        self.scratch = A.Func(m, "scratch")
        self.fb = f.label()
        pv = dict(zip([w for _, w in args], f.params))
        for n, i in self.params.items():
            if i["seq"]:
                i["ptr"], i["len"] = pv[n], pv[n + "_len"]
            else:
                v = pv[n]
                if i["ty"] == BOOL:
                    v = f.alui("and", v, 0xFF)  # only the low byte of a bool argument is defined
                elif i.get("i32"):
                    v = f.shifti("sar", f.shifti("shl", v, 32), 32)  # only the low 32 bits are defined
                if n in self.reassigned:
                    v = f.copy(v)  # an assigned parameter is an ordinary variable
                i["v"] = v
        self.out = pv.get("out")
        self.locals = {n: f.var(F if self.vars[n] == FLOAT else I, n) for n in sorted(self.local_names)}
        self.flags = {n: f.var(I, n + "_set") for n in sorted(self.local_names)}
        for n in sorted(self.local_names):
            f.li(0, d=self.flags[n])
        body = self.fn.body
        if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) \
                and isinstance(body[0].value.value, str):
            body = body[1:]
        self.block(body)
        if self.da is not None:
            if self.ret_ty is None:
                f.ret(f.li(0))
            else:
                f.jmp(self.fb)  # falls off the end: Python returns None
        f.place(self.fb)
        f.ret(f.li(1))
        A.optimize(f)
        return m.emit()

    def block(self, stmts):
        for s in stmts:
            if self.da is None:
                break  # unreachable
            meth = getattr(self, "s_" + type(s).__name__, None)
            if meth is None:
                self.fail(s, f"statement `{type(s).__name__}` is not supported")
            meth(s)

    @staticmethod
    def _meet(a, b):
        if a is None:
            return b
        if b is None:
            return a
        return a & b

    # ------------------------------------------------------------ statements
    def s_Expr(self, s):
        if isinstance(s.value, ast.Constant) and isinstance(s.value.value, str):
            return
        v = s.value
        if isinstance(v, ast.Call) and isinstance(v.func, ast.Name) and v.func.id == "_bfa_unset":
            # a variable that is fresh again (Ruby block-locals, each iteration)
            for a in v.args:
                if not (isinstance(a, ast.Name) and a.id in self.local_names):
                    self.fail(s, "_bfa_unset() takes local variable names")
                if not self.dry:
                    self.f.li(0, d=self.flags[a.id])
                if self.da is not None:
                    self.da.discard(a.id)
            return
        self.fail(s, "expression statements with effects are not supported")

    def s_Pass(self, s):
        pass

    def s_Assert(self, s):
        self.branch(s.test, False, self.fb)  # AssertionError

    def s_Raise(self, s):
        self.f.jmp(self.fb)
        self.da = None

    def s_Return(self, s):
        f = self.f
        if s.value is None or (isinstance(s.value, ast.Constant) and s.value.value is None):
            if self.ret_ty is None:
                f.ret(f.li(0))
            else:
                f.jmp(self.fb)  # returns None
        else:
            if self.ret_ty is None:
                self.fail(s, "returns a value but is annotated -> None")
            v, ty = self.expr(s.value)
            if ty != self.ret_ty:
                self.fail(s, f"returns {ty} but the annotation says {self.ret_ty}; Python does not convert")
            kind = {INT: "i64", FLOAT: "f64", BOOL: "u8"}[ty]
            if self.ret_i32:
                kind = "i32"
                self._fits(v, WIDTH["i32"][2])
            f.store(kind, self.out, v)
            f.ret(f.li(0))
        self.da = None

    def s_Break(self, s):
        if not self.loops:
            self.fail(s, "`break` outside a loop")
        self.f.jmp(self.loops[-1][1])
        self.da = None

    def s_Continue(self, s):
        if not self.loops:
            self.fail(s, "`continue` outside a loop")
        self.f.jmp(self.loops[-1][0])
        self.da = None

    def assign_name(self, name, v, ty, node):
        if name in self.params and self.params[name]["seq"]:
            self.fail(node, f"rebinding sequence parameter `{name}`")
        if self.vars[name] != ty:
            self.fail(node, f"`{name}` is {self.vars[name]} but is assigned {ty}")
        if self.dry:
            return
        if name in self.params:
            self.f.mov(self.params[name]["v"], v)
        else:
            self.f.mov(self.locals[name], v)
            self.f.li(1, d=self.flags[name])
        self.da.add(name)

    def index(self, p, node):
        f = self.f
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "_bfa_ix":
            if len(node.args) != 1 or node.keywords:
                self.fail(node, "_bfa_ix takes one index")
            node = node.args[0]
            if not (isinstance(node, ast.Name) and p["name"] in self.inbounds.get(node.id, ())):
                v, ty = self.as_int(*self.expr(node))
                if ty != INT:
                    self.fail(node, "indices must be integers")
                if not self.dry:
                    f.br("uge", v, p["len"], self.fb)  # out of range, negative included
                return v
        if isinstance(node, ast.Name) and p["name"] in self.inbounds.get(node.id, ()):
            v, ty = self.expr(node)
            return v  # loop counter of range(..., len(p)) from a non-negative start
        v, ty = self.as_int(*self.expr(node))
        if ty != INT:
            self.fail(node, "list indices must be integers")
        if self.dry:
            return v
        if isinstance(node, ast.Name) and node.id in self.nonneg:
            f.br("uge", v, p["len"], self.fb)  # IndexError
            return v
        if isinstance(node, ast.Constant) and type(node.value) is int and node.value >= 0:
            f.br("uge", v, p["len"], self.fb)
            return v
        t = f.copy(v)
        ok = f.label()
        f.bri("ge", t, 0, ok)
        f.alu("add", t, p["len"], d=t)
        f.place(ok)
        f.br("uge", t, p["len"], self.fb)  # IndexError (negative after wrapping too)
        return t

    def _fits(self, v, rng):
        """Fall back unless lo <= v <= hi (a value the source could not store)."""
        f = self.f
        lo, hi = rng
        if lo == 0:
            f.br("ugt", v, f.li(hi), self.fb)
        else:
            f.br("lt", v, f.li(lo), self.fb)
            f.br("gt", v, f.li(hi), self.fb)

    def load_elem(self, p, idx):
        f = self.f
        if p.get("width"):
            kind, size, _ = p["width"]
            return f.load(kind, p["ptr"], idx, size), INT
        return f.load("f64" if p["elem"] == FLOAT else "i64", p["ptr"], idx, 8), p["elem"]

    def store_elem(self, p, idx, v, ty, node):
        if ty != p["elem"]:
            self.fail(node, f"storing {ty} into a list of {p['elem']} changes element types in Python")
        f = self.f
        if p.get("width"):
            kind, size, rng = p["width"]
            self._fits(v, rng)  # u8: ValueError (byte must be in range(0, 256)); i32: not representable
            f.store(kind, p["ptr"], v, idx, size)
        else:
            f.store("f64" if ty == FLOAT else "i64", p["ptr"], v, idx, 8)

    def store(self, target, v, ty, node):
        if isinstance(target, ast.Name):
            self.assign_name(target.id, v, ty, node)
        elif isinstance(target, ast.Subscript):
            p = self.seq_param(target.value)
            if not p or not p["mut"]:
                self.fail(node, "item assignment only to mutable sequence parameters")
            if isinstance(target.slice, ast.Slice):
                self.fail(node, "slice assignment is not supported")
            if ty != p["elem"]:
                self.fail(node, f"storing {ty} into a list of {p['elem']} changes element types in Python")
            idx = self.index(p, target.slice)
            if not self.dry:
                self.store_elem(p, idx, v, ty, node)
        else:
            self.fail(node, "unsupported assignment target")

    def s_Assign(self, s):
        if len(s.targets) == 1 and isinstance(s.targets[0], ast.Tuple):
            t = s.targets[0]
            if not isinstance(s.value, ast.Tuple) or len(t.elts) != len(s.value.elts):
                self.fail(s, "tuple assignment needs a tuple of the same length on the right")
            vals = []
            for v in s.value.elts:
                val, ty = self.expr(v)
                vals.append((self.f.copy(val), ty))
            for tgt, (val, ty) in zip(t.elts, vals):
                self.store(tgt, val, ty, s)
            return
        v, ty = self.expr(s.value)
        if len(s.targets) > 1:
            v = self.f.copy(v)
        for tgt in s.targets:
            self.store(tgt, v, ty, s)

    def s_AnnAssign(self, s):
        if s.value is None:
            return
        v, ty = self.expr(s.value)
        self.store(s.target, v, ty, s)

    def s_AugAssign(self, s):
        tgt = s.target
        if isinstance(tgt, ast.Name):
            cur = self.expr(ast.Name(id=tgt.id, ctx=ast.Load(), lineno=s.lineno))
            rhs = self.expr(s.value)
            v, ty = self.binop(type(s.op).__name__, cur, rhs, s.value, s)
            self.assign_name(tgt.id, v, ty, s)
        elif isinstance(tgt, ast.Subscript):
            p = self.seq_param(tgt.value)
            if not p or not p["mut"]:
                self.fail(s, "item assignment only to mutable sequence parameters")
            idx = self.index(p, tgt.slice)
            cur = self.load_elem(p, idx)
            rhs = self.expr(s.value)
            v, ty = self.binop(type(s.op).__name__, cur, rhs, s.value, s)
            if ty != p["elem"]:
                self.fail(s, f"storing {ty} into a list of {p['elem']}")
            self.store_elem(p, idx, v, ty, s)
        else:
            self.fail(s, "unsupported augmented assignment target")

    def s_If(self, s):
        if self.flag_increment(s):
            return
        f = self.f
        before = set(self.da)
        else_l, end = f.label(), f.label()
        self.branch(s.test, False, else_l)
        self.block(s.body)
        after_body = self.da
        if after_body is not None and s.orelse:
            f.jmp(end)
        f.place(else_l)
        self.da = set(before)
        if s.orelse:
            self.block(s.orelse)
        after_else = self.da
        f.place(end)
        self.da = self._meet(after_body, after_else)

    def s_While(self, s):
        if s.orelse:
            self.fail(s, "`while ... else` is not supported")
        f = self.f
        before = set(self.da)
        top, cont, end = f.label(), f.label(), f.label()
        # rotated: the test before the first iteration, then at the bottom
        self.branch(s.test, False, end)
        f.place(top)
        self.loops.append((cont, end))
        self.block(s.body)
        self.loops.pop()
        f.place(cont)
        self.da = set(before)
        self.branch(s.test, True, top)
        f.place(end)
        self.da = before

    def s_For(self, s):
        if s.orelse:
            self.fail(s, "`for ... else` is not supported")
        if not isinstance(s.target, ast.Name):
            self.fail(s, "loop target must be a simple name")
        f = self.f
        name = s.target.id
        before = set(self.da)
        sp = self.seq_param(s.iter)
        top, step_l, end = f.label(), f.label(), f.label()
        assigned_in_body = name in _stores(s.body)
        if sp:
            ty = sp["elem"]
            k = f.li(0)
            if self.vector_loop(s, k, sp["len"], sp, None):
                f.br("uge", k, sp["len"], end)
            else:
                f.bri("eq", sp["len"], 0, end)
            f.place(top)
            self.da = set(before)
            self.assign_name(name, self.load_elem(sp, k)[0], ty, s)
            self._body(s, top, step_l, end)
            f.place(step_l)
            f.alui("add", k, 1, d=k)
            f.br("ult", k, sp["len"], top)
        elif isinstance(s.iter, ast.Call) and isinstance(s.iter.func, ast.Name) and s.iter.func.id == "range":
            args = s.iter.args
            if s.iter.keywords or not 1 <= len(args) <= 3:
                self.fail(s, "range() takes 1 to 3 positional arguments")
            vals = []
            for a in args:
                v, ty = self.as_int(*self.expr(a))
                if ty != INT:
                    self.fail(s, "range() arguments must be integers")
                vals.append(f.copy(v))
            if len(vals) == 1:
                start, stop, step = None, vals[0], None
            else:
                start, stop, step = vals[0], vals[1], vals[2] if len(vals) == 3 else None
            literal_one = len(args) < 3 or (isinstance(args[2], ast.Constant) and args[2].value == 1)
            start_node = None if len(args) == 1 else args[0]
            nonneg_start = start_node is None or self.nonneg_expr(start_node)
            if literal_one:
                k = f.li(0) if start is None else start
                if nonneg_start:
                    self.vector_loop(s, k, stop, None, name)
                f.br("ge", k, stop, end)
                # When nothing in the body assigns the loop variable it can be
                # the counter itself (stepped back once on a normal exit, where
                # Python leaves it at the last value); otherwise each iteration
                # copies the counter into it.
                direct = not assigned_in_body and name not in self.params
                self.da = set(before)
                if direct:
                    self.assign_name(name, k, INT, s)
                    k = self.locals[name]
                    f.place(top)
                else:
                    f.place(top)
                    self.assign_name(name, k, INT, s)
                saved = (set(self.nonneg), dict(self.inbounds))
                if nonneg_start and not assigned_in_body:
                    self.nonneg.add(name)
                    stop_node = args[0] if len(args) == 1 else args[1]
                    if isinstance(stop_node, ast.Call) and isinstance(stop_node.func, ast.Name) \
                            and stop_node.func.id == "len" and len(stop_node.args) == 1 \
                            and self.seq_param(stop_node.args[0]):
                        self.inbounds[name] = {stop_node.args[0].id}
                    else:
                        self.inbounds.pop(name, None)
                else:
                    self.nonneg.discard(name)
                    self.inbounds.pop(name, None)
                self._body(s, top, step_l, end)
                self.nonneg, self.inbounds = saved
                f.place(step_l)
                f.alui("add", k, 1, d=k)  # k < stop <= INT64_MAX: cannot overflow
                f.br("lt", k, stop, top)
                if direct:
                    f.alui("sub", k, 1, d=k)  # k == stop > start: cannot overflow
            else:
                f.bri("eq", step, 0, self.fb)  # ValueError: range() arg 3 must not be zero
                n = self.range_len(start, stop, step)
                cur = start
                f.bri("eq", n, 0, end)
                f.place(top)
                self.da = set(before)
                self.assign_name(name, cur, INT, s)
                saved = (set(self.nonneg), dict(self.inbounds))
                self.nonneg.discard(name)
                self.inbounds.pop(name, None)
                self._body(s, top, step_l, end)
                self.nonneg, self.inbounds = saved
                f.place(step_l)
                f.alu("add", cur, step, d=cur)  # wraps only after the last iteration
                f.alui("sub", n, 1, d=n)
                f.bri("ne", n, 0, top)
        else:
            self.fail(s, "only `for x in <sequence parameter>` and `for i in range(...)` are supported")
        f.place(end)
        self.da = before

    # ---------------------------------------------------------- branchless
    def flag_increment(self, s):
        """`if test: n += c` (no else) as `n += c * test`: the same additions,
        with nothing to mispredict."""
        if s.orelse or len(s.body) != 1:
            return False
        inc = _increment(s.body[0])
        if not inc:
            return False
        n, c = inc
        if self.vars.get(n) != INT or n not in self.da or not self.flag_ok(s.test, False):
            return False
        f = self.f
        t = self.flag(s.test)
        if c != 1:
            t = f.alui("mul", t, c)  # 0 or c
        cur, _ = self.expr(ast.Name(id=n, ctx=ast.Load(), lineno=s.lineno))
        self.assign_name(n, f.ovf("add", cur, t, self.fb), INT, s)
        return True

    def safe_value(self, node):
        """Evaluates without any path to BFA_FALLBACK: may run where Python's
        short-circuit would not have run it."""
        if isinstance(node, ast.Constant):
            return type(node.value) in (int, float, bool) and (type(node.value) is not int
                                                               or INT64_MIN <= node.value <= INT64_MAX)
        if isinstance(node, ast.Name):
            n = node.id
            if n in self.params:
                return not self.params[n]["seq"]
            if n in self.local_names:
                return n in self.da
            return n in self.consts
        if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Name):
            p = self.seq_param(node.value)
            return bool(p) and p["name"] in self.inbounds.get(node.slice.id, ())
        try:
            ty = self.type_only(node)
        except (Unsupported, _Unknown):
            return False
        if ty != FLOAT:
            return False
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Sub, ast.Mult)):
            return all(self.safe_value(x) and self.type_only(x) == FLOAT for x in (node.left, node.right))
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
            return self.safe_value(node.operand)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "abs" \
                and len(node.args) == 1 and not node.keywords:
            return self.safe_value(node.args[0])
        return False

    def flag_ok(self, node, eager):
        """Whether the truth of `node` can be computed as 0/1 without a
        branch. `eager`: Python might not have evaluated it at all."""
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            return self.flag_ok(node.operand, eager)
        if isinstance(node, ast.BoolOp):
            return self.flag_ok(node.values[0], eager) and all(self.flag_ok(v, True) for v in node.values[1:])
        if isinstance(node, ast.Compare) and len(node.ops) == 1 and type(node.ops[0]).__name__ in CMP:
            operands = (node.left, node.comparators[0])
            try:
                types = [self.type_only(x) for x in operands]
            except (Unsupported, _Unknown):
                return False
            if FLOAT in types and set(types) != {FLOAT}:
                return False  # mixed int/float: the exactness check may fall back
            return not eager or all(self.safe_value(x) for x in operands)
        if isinstance(node, ast.Name):
            try:
                return self.type_only(node) == BOOL and (not eager or self.safe_value(node))
            except (Unsupported, _Unknown):
                return False
        return False

    def flag(self, node):
        f = self.f
        if isinstance(node, ast.UnaryOp):
            return f.alui("xor", self.flag(node.operand), 1)
        if isinstance(node, ast.BoolOp):
            t = self.flag(node.values[0])
            for v in node.values[1:]:
                t = f.alu("and" if isinstance(node.op, ast.And) else "or", t, self.flag(v))
            return t
        if isinstance(node, ast.Name):
            return self.expr(node)[0]
        cond = CMP[type(node.ops[0]).__name__]
        a, ta = self.expr(node.left)
        right = node.comparators[0]
        if ta in (INT, BOOL) and isinstance(right, ast.Constant) and type(right.value) in (int, bool):
            return f.seti(cond, a, int(right.value))
        b, tb = self.expr(right)
        a, b, kind = self.compare_operands(a, ta, b, tb)
        return f.fset(cond, a, b) if kind == FLOAT else f.set(cond, a, b)

    # ------------------------------------------------------------- vectors
    def vector_shape(self, s, sp, counter):
        """A _VLoop when loop `s` can run several f64 lanes at a time, else None."""
        if not self.vectors or self.dry or len(s.body) != 1:
            return None
        name = s.target.id
        if name in self.params:
            return None
        # Reads of the loop variable elsewhere would see the last element. A
        # later `for` over the same name rebinds it before its body runs.
        inside = {id(x) for loop in ast.walk(self.fn)
                  if loop is s or (isinstance(loop, ast.For) and isinstance(loop.target, ast.Name)
                                   and loop.target.id == name)
                  for x in ast.walk(loop)}
        if any(isinstance(x, ast.Name) and x.id == name and id(x) not in inside for x in ast.walk(self.fn)):
            return None
        if sp is not None and (sp["elem"] != FLOAT or sp["u8"]):
            return None
        L = _VLoop(name if sp is not None else None, counter, sp)
        st = s.body[0]
        if isinstance(st, ast.If) and not st.orelse and len(st.body) == 1 and _increment(st.body[0]):
            n, c = _increment(st.body[0])
            if c != 1 or n == name or self.vars.get(n) != INT or n not in self.da:
                return None
            L.count, L.assigned = (n, c), {n}
            return L if self.vpred_ok(st.test, L) else None
        if counter is None:
            return None
        if isinstance(st, ast.Assign) and len(st.targets) == 1:
            tgt, value = st.targets[0], st.value
        elif isinstance(st, ast.AugAssign) and isinstance(st.op, (ast.Add, ast.Sub, ast.Mult, ast.Div)):
            tgt, value = st.target, ast.BinOp(left=st.target, op=st.op, right=st.value)
        else:
            return None
        if not (isinstance(tgt, ast.Subscript) and isinstance(tgt.slice, ast.Name) and tgt.slice.id == counter):
            return None
        p = self.seq_param(tgt.value)
        if not p or not p["mut"] or p["elem"] != FLOAT or p["u8"]:
            return None
        L.written = p["name"]
        if self.vclass(value, L) is None:
            return None
        L.seqs[p["name"]] = p
        L.target = value
        return L

    def is_elem(self, node, L):
        if L.var is not None:
            return isinstance(node, ast.Name) and node.id == L.var
        if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Name) and node.slice.id == L.counter:
            p = self.seq_param(node.value)
            if p and p["elem"] == FLOAT and not p["u8"]:
                L.seqs[p["name"]] = p
                return True
        return False

    def vclass(self, node, L, compare=False):
        """'e' for a value that differs per element, 'i' for one the loop
        does not change (computed once), None when not vectorizable."""
        if self.is_elem(node, L):
            return "e"
        names = _names(node)
        if {L.var, L.counter} & names or L.assigned & names or (L.written and L.written in names):
            if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Sub, ast.Mult, ast.Div)):
                a, b = self.vclass(node.left, L), self.vclass(node.right, L)
                if a is None or b is None or (isinstance(node.op, ast.Div) and b != "i"):
                    return None
                return "e"
            if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
                return "e" if self.vclass(node.operand, L) else None
            if _is_fdiv(node):
                a, b = self.vclass(node.args[0], L), self.vclass(node.args[1], L)
                return "e" if a is not None and b is not None else None
            if isinstance(node, ast.Call) and len(node.args) == 1 and not node.keywords and (
                    (isinstance(node.func, ast.Name) and node.func.id == "abs")
                    or (isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name)
                        and node.func.value.id == "math" and node.func.attr == "fabs")):
                return "e" if self.vclass(node.args[0], L) else None
            return None
        try:
            ty = self.type_only(node)
        except (Unsupported, _Unknown):
            return None
        if ty == FLOAT:
            return "i"
        c = self.int_const(node)
        if c is not None and abs(c) <= EXACT53:
            return "i"  # an int literal is converted exactly
        if compare and ty in (INT, BOOL):
            return "i"  # compared exactly, as the scalar code does
        return None

    def vpred_ok(self, node, L):
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            return self.vpred_ok(node.operand, L)
        if isinstance(node, ast.BoolOp):
            return all(self.vpred_ok(v, L) for v in node.values)
        if isinstance(node, ast.Compare):
            if not all(type(op).__name__ in CMP for op in node.ops):
                return False
            cls = [self.vclass(x, L, compare=True) for x in [node.left] + node.comparators]
            return None not in cls and "e" in cls
        return self.vclass(node, L) == "e"  # a float's truth: != 0.0

    def vinvariants(self, node, L, compare=False):
        """Evaluate every invariant part once, before the loop (only when the
        loop runs, so an exception it raises is one Python raises too, unless
        a short-circuit would have skipped it: then this falls back)."""
        f = self.f
        if self.vclass(node, L, compare) == "i":
            if id(node) not in self.vinv:
                c = self.int_const(node)
                if c is not None and self.type_only(node) != FLOAT:
                    v = f.lf(float(c))  # |c| <= 2**53: exact
                else:
                    v, ty = self.expr(node)
                    if ty != FLOAT:
                        v = self.exact_float(self.as_int(v, ty)[0])
                self.vinv_scalar[id(node)] = v
                self.vinv[id(node)] = f.vsplat(v)
            return
        if isinstance(node, ast.BinOp):
            self.vinvariants(node.left, L)
            self.vinvariants(node.right, L)
            if isinstance(node.op, ast.Div):
                # an invariant divisor of 0.0: ZeroDivisionError on the first element
                f.fbr("eq", self.vinv_scalar[id(node.right)], f.lf(0.0), self.fb)
        elif isinstance(node, ast.UnaryOp):
            self.vinvariants(node.operand, L)
        elif _is_fdiv(node):
            self.vinvariants(node.args[0], L)
            self.vinvariants(node.args[1], L)
        elif isinstance(node, ast.Call):
            self.vinvariants(node.args[0], L)
        elif isinstance(node, ast.BoolOp):
            for v in node.values:
                self.vinvariants(v, L)
        elif isinstance(node, ast.Compare):
            for x in [node.left] + node.comparators:
                self.vinvariants(x, L, True)

    def vexpr(self, node, L, k, lane, loads):
        f = self.f
        if id(node) in self.vinv:
            return self.vinv[id(node)]
        if self.is_elem(node, L):
            p = L.sp if L.var is not None else self.seq_param(node.value)
            if p["name"] not in loads:
                loads[p["name"]] = f.vld(p["ptr"], k, 8 * self.t.lanes * lane)
            return loads[p["name"]]
        if isinstance(node, ast.BinOp):
            op = {ast.Add: "add", ast.Sub: "sub", ast.Mult: "mul", ast.Div: "div"}[type(node.op)]
            return f.vfop(op, self.vexpr(node.left, L, k, lane, loads), self.vexpr(node.right, L, k, lane, loads))
        if isinstance(node, ast.UnaryOp):
            v = self.vexpr(node.operand, L, k, lane, loads)
            return f.vfun("neg", v) if isinstance(node.op, ast.USub) else v
        if _is_fdiv(node):
            return f.vfop("div", self.vexpr(node.args[0], L, k, lane, loads),
                          self.vexpr(node.args[1], L, k, lane, loads))
        return f.vfun("abs", self.vexpr(node.args[0], L, k, lane, loads))

    def vpred(self, node, L, k, lane, loads):
        f = self.f
        if isinstance(node, ast.UnaryOp):
            return f.vnot(self.vpred(node.operand, L, k, lane, loads))
        if isinstance(node, ast.BoolOp):
            m = self.vpred(node.values[0], L, k, lane, loads)
            for v in node.values[1:]:
                m = f.vbit("and" if isinstance(node.op, ast.And) else "or", m, self.vpred(v, L, k, lane, loads))
            return m
        if isinstance(node, ast.Compare):
            vals = [self.vexpr(x, L, k, lane, loads) for x in [node.left] + node.comparators]
            m = None
            for op, a, b in zip(node.ops, vals, vals[1:]):
                c = f.vcmp(CMP[type(op).__name__], a, b)
                m = c if m is None else f.vbit("and", m, c)
            return m
        return f.vcmp("ne", self.vexpr(node, L, k, lane, loads), f.vzero())

    def vector_loop(self, s, k, hi, sp, counter):
        """Run the loop's first elements, `Target.unroll` vector registers at a time,
        advancing the counter k; the scalar loop that follows does the rest.
        False (and nothing emitted) when the loop is not of a supported form."""
        L = self.vector_shape(s, sp, counter)
        if L is None:
            return False
        f = self.f
        width = self.t.lanes
        step = self.t.unroll * width
        skip = f.label()
        if sp is None:
            f.bri("lt", hi, 0, skip)  # k >= 0: the loop does not run
        f.bri("lt", f.alu("sub", hi, k), step, skip)
        for p in L.seqs.values():
            if p is not sp:
                f.br("ult", p["len"], hi, self.fb)  # IndexError before the end
        self.vinv, self.vinv_scalar = {}, {}
        body = s.body[0]
        if L.count:
            self.vinvariants(body.test, L)
        else:
            self.vinvariants(L.target, L)
        lim = f.alui("sub", hi, step)
        acc = [f.vzero() for _ in range(self.t.unroll)] if L.count else None
        top = f.label()
        f.place(top)
        for lane in range(self.t.unroll):  # one vector register of `width` elements each
            loads = {}
            if L.count:
                f.vint("sub", acc[lane], self.vpred(body.test, L, k, lane, loads), d=acc[lane])
            else:
                v = self.vexpr(L.target, L, k, lane, loads)
                f.vst(self.params[L.written]["ptr"], k, v, 8 * width * lane)
        f.alui("add", k, step, d=k)
        f.br("le", k, lim, top)
        self.vectorized = True
        if L.count:
            n = L.count[0]
            total = acc[0]
            for a in acc[1:]:
                total = f.vint("add", total, a)
            c = f.vhsum(total)
            cur, _ = self.expr(ast.Name(id=n, ctx=ast.Load(), lineno=s.lineno))
            self.assign_name(n, f.ovf("add", cur, c, self.fb), INT, s)
        f.place(skip)
        return True

    def nonneg_expr(self, node):
        """True when `node`, if it evaluates at all, is a non-negative int:
        a constant, a loop counter known to be >= 0, len(), or a checked
        sum or product of those (an overflow falls back before the value is
        used)."""
        if isinstance(node, ast.Constant):
            return type(node.value) is int and node.value >= 0
        if isinstance(node, ast.Name):
            return node.id in self.nonneg or (node.id in self.consts and node.id not in self.locals
                                              and type(self.consts[node.id]) is int and self.consts[node.id] >= 0)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "len":
            return True
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Mult)):
            return self.nonneg_expr(node.left) and self.nonneg_expr(node.right)
        return False

    def int_const(self, node):
        """The value of an int literal or module constant, else None."""
        if isinstance(node, ast.Constant) and type(node.value) is int:
            return node.value
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
            v = self.int_const(node.operand)
            return None if v is None else -v
        if isinstance(node, ast.Name) and node.id in self.consts and node.id not in self.local_names \
                and type(self.consts[node.id]) is int:
            return self.consts[node.id]
        return None

    def _body(self, s, top, step_l, end):
        self.loops.append((step_l, end))
        self.block(s.body)
        self.loops.pop()

    def range_len(self, lo, hi, step):
        """Number of iterations of range(lo, hi, step), step != 0 (unsigned)."""
        f = self.f
        n = f.var(I, "n")
        neg, zero, done = f.label(), f.label(), f.label()
        f.bri("lt", step, 0, neg)
        f.br("ge", lo, hi, zero)
        d = f.alu("sub", hi, lo)
        d = f.alui("sub", d, 1)
        q, _ = f.divmod(d, step, signed=False, q=f.var(I))
        f.alui("add", q, 1, d=n)
        f.jmp(done)
        f.place(neg)
        f.br("le", lo, hi, zero)
        d = f.alu("sub", lo, hi)
        d = f.alui("sub", d, 1)
        ns = f.neg(step)
        q, _ = f.divmod(d, ns, signed=False, q=f.var(I))
        f.alui("add", q, 1, d=n)
        f.jmp(done)
        f.place(zero)
        f.li(0, d=n)
        f.place(done)
        return n

    # ----------------------------------------------------------- conditions
    def branch(self, node, when, L):
        """Jump to L when the truth of `node` equals `when`."""
        f = self.f
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            return self.branch(node.operand, not when, L)
        if isinstance(node, ast.BoolOp):
            is_and = isinstance(node.op, ast.And)
            # `a and b` is false if any operand is false; `a or b` is true if any is true.
            if is_and != when:
                for v in node.values:
                    self.branch(v, when, L)
            else:
                skip = f.label()
                for v in node.values[:-1]:
                    self.branch(v, not when, skip)
                self.branch(node.values[-1], when, L)
                f.place(skip)
            return
        if isinstance(node, ast.Compare):
            left = self.expr(node.left)
            if len(node.ops) == 1:
                self.compare_branch(type(node.ops[0]).__name__, left, node.comparators[0], when, L, node)
                return
            skip = f.label()
            for k, (op, comp) in enumerate(zip(node.ops, node.comparators)):
                right = self.expr(comp)
                right = (f.copy(right[0]), right[1])
                last = k == len(node.ops) - 1
                if last:
                    self.compare_branch(type(op).__name__, left, right, when, L, node)
                else:
                    # chain continues only while true
                    self.compare_branch(type(op).__name__, left, right, False, L if not when else skip, node)
                left = right
            f.place(skip)
            return
        if isinstance(node, ast.Constant) and type(node.value) in (bool, int):
            if bool(node.value) == when:
                f.jmp(L)
            return
        sp = self.seq_param(node)
        if sp:
            f.bri("ne" if when else "eq", sp["len"], 0, L)
            return
        v, ty = self.expr(node)
        if ty == FLOAT:
            f.fbr("ne" if when else "eq", v, f.lf(0.0), L)  # NaN is true
        else:
            f.bri("ne" if when else "eq", v, 0, L)

    def compare_branch(self, op, left, right, when, L, node):
        """right is an AST node or an evaluated (vreg, type) pair."""
        f = self.f
        if op not in CMP:
            self.fail(node, f"comparison `{op}` is not supported")
        cond = CMP[op]
        a, ta = left
        if isinstance(right, ast.AST):
            if ta in (INT, BOOL) and isinstance(right, ast.Constant) and type(right.value) in (int, bool) \
                    and INT64_MIN <= int(right.value) <= INT64_MAX:
                if self.dry:
                    return
                f.bri(cond if when else A.NEG_INT[cond], a, int(right.value), L)
                return
            right = self.expr(right)
        b, tb = right
        a, b, kind = self.compare_operands(a, ta, b, tb)
        if self.dry:
            return
        if kind == FLOAT:
            f.fbr(cond if when else A.neg_fcond(cond), a, b, L)
        else:
            f.br(cond if when else A.NEG_INT[cond], a, b, L)

    def compare_operands(self, a, ta, b, tb):
        if ta == BOOL and tb == BOOL:
            return a, b, INT
        a, ta = self.as_int(a, ta)
        b, tb = self.as_int(b, tb)
        if ta == INT and tb == INT:
            return a, b, INT
        if ta == INT:
            a = self.exact_float(a)
        if tb == INT:
            b = self.exact_float(b)
        return a, b, FLOAT

    def exact_float(self, v):
        """An int compared with a float: exact only when |v| <= 2**53."""
        f = self.f
        f.bri("gt", v, EXACT53, self.fb)
        f.bri("lt", v, -EXACT53, self.fb)
        return f.i2f(v)

    def truth(self, node):
        f = self.f
        t, done = f.var(I), f.label()
        f.li(0, d=t)
        self.branch(node, False, done)
        f.li(1, d=t)
        f.place(done)
        return t

    # ----------------------------------------------------------- expressions
    def expr(self, e):
        meth = getattr(self, "e_" + type(e).__name__, None)
        if meth is None:
            self.fail(e, f"expression `{type(e).__name__}` is not supported")
        return meth(e)

    def const(self, v, e):
        f = self.f
        if type(v) is bool:
            return f.li(int(v)), BOOL
        if type(v) is int:
            if not INT64_MIN <= v <= INT64_MAX:
                self.fail(e, f"integer literal {v} does not fit in int64")
            return f.li(v), INT
        if type(v) is float:
            return f.lf(v), FLOAT
        self.fail(e, f"constant of type {type(v).__name__}")

    def e_Constant(self, e):
        return self.const(e.value, e)

    def e_Name(self, e):
        n = e.id
        f = self.f
        if n in self.params:
            p = self.params[n]
            if p["seq"]:
                self.fail(e, f"sequence `{n}` can only be indexed, iterated, or passed to len/min/max/sum")
            return (p["v"] if not self.dry else f.var(I if p["ty"] != FLOAT else F)), p["ty"]
        if n in self.local_names:
            if n not in self.vars:
                raise _Unknown(n)
            ty = self.vars[n]
            if self.dry:
                return f.var(F if ty == FLOAT else I), ty
            if n not in self.da:
                f.bri("eq", self.flags[n], 0, self.fb)  # UnboundLocalError
            return self.locals[n], ty
        if n in self.consts:
            v = self.consts[n]
            if isinstance(v, dict) and "float" in v:
                return f.lf(float.fromhex(v["float"])), FLOAT
            return self.const(v, e)
        self.fail(e, f"unknown name `{n}`")

    def e_UnaryOp(self, e):
        f = self.f
        op = type(e.op).__name__
        if op == "Not":
            return self.truth(e), BOOL
        v, ty = self.expr(e.operand)
        if op == "Invert" and ty == BOOL:
            self.fail(e, "`~` of a bool: Python warns about it")
        v, ty = self.as_int(v, ty)
        if op == "UAdd":
            return v, ty
        if op == "USub":
            if ty == FLOAT:
                return f.fun("neg", v), FLOAT
            return f.neg_ovf(v, self.fb), INT
        if op == "Invert" and ty == INT:
            return f.not_(v), INT
        self.fail(e, f"unary {op} on {ty}")

    def pow_op(self, left, k, node):
        if not (isinstance(k, ast.Constant) and type(k.value) is int and 0 <= k.value <= 64):
            self.fail(node, "`**` is supported only with a constant integer exponent in [0, 64]")
        f = self.f
        k = k.value
        v, ty = self.as_int(*left)
        if ty == INT:
            # square-and-multiply: every partial product divides a**k, so an
            # overflow anywhere means a**k itself needs a bigint
            if k == 0:
                return f.li(1), INT
            acc, base = None, v
            while True:
                if k & 1:
                    acc = base if acc is None else f.ovf("mul", acc, base, self.fb)
                k >>= 1
                if not k:
                    return acc, INT
                base = f.ovf("mul", base, base, self.fb)
        if k == 0:
            return f.lf(1.0), FLOAT
        r = f.call("pow", [v, f.lf(float(k))], ret=F)
        # OverflowError: an infinite result from a finite base
        ok = f.label()
        inf = f.lf(float("inf"))
        f.fbr("ne", f.fun("abs", r), inf, ok)
        f.fbr("not_lt", f.fun("abs", v), inf, ok)
        f.jmp(self.fb)
        f.place(ok)
        return r, FLOAT

    def e_BinOp(self, e):
        op = type(e.op).__name__
        masked = self.masked(e)
        if masked is not None:
            return masked, INT
        left = self.expr(e.left)
        if op == "Pow":
            return self.pow_op(left, e.right, e)
        right = self.expr(e.right)
        return self.binop(op, left, right, e.right, e)

    def binop(self, op, left, right, right_node, node):
        f = self.f
        (a, ta), (b, tb) = left, right
        if op in ("BitAnd", "BitOr", "BitXor") and ta == BOOL and tb == BOOL:
            return f.alu({"BitAnd": "and", "BitOr": "or", "BitXor": "xor"}[op], a, b), BOOL
        a, ta = self.as_int(a, ta)
        b, tb = self.as_int(b, tb)
        if op == "Pow":
            return self.pow_op(left, right_node, node)
        if ta == INT and tb == INT:
            if op in ("Add", "Sub", "Mult"):
                return f.ovf({"Add": "add", "Sub": "sub", "Mult": "mul"}[op], a, b, self.fb), INT
            if op == "FloorDiv":
                return self.floordiv(a, b, self.int_const(right_node)), INT
            if op == "Mod":
                return self.mod(a, b, self.int_const(right_node)), INT
            if op == "LShift":
                return self.lshift(a, b), INT
            if op == "RShift":
                return self.rshift(a, b), INT
            if op == "Div":
                for v in (a, b):
                    f.bri("gt", v, EXACT53, self.fb)
                    f.bri("lt", v, -EXACT53, self.fb)
                f.bri("eq", b, 0, self.fb)  # ZeroDivisionError
                return f.fop("div", f.i2f(a), f.i2f(b)), FLOAT
            if op in ("BitAnd", "BitOr", "BitXor"):
                return f.alu({"BitAnd": "and", "BitOr": "or", "BitXor": "xor"}[op], a, b), INT
            self.fail(node, f"operator {op} on ints")
        if ta in (INT, FLOAT) and tb in (INT, FLOAT):
            a, b = self.to_float(a, ta), self.to_float(b, tb)
            if op in ("Add", "Sub", "Mult"):
                return f.fop({"Add": "add", "Sub": "sub", "Mult": "mul"}[op], a, b), FLOAT
            if op in ("Div", "FloorDiv", "Mod"):
                f.fbr("eq", b, f.lf(0.0), self.fb)  # ZeroDivisionError
                if op == "Div":
                    return f.fop("div", a, b), FLOAT
                return (self.ffloordiv(a, b) if op == "FloorDiv" else self.fmod(a, b)), FLOAT
            self.fail(node, f"operator {op} on floats")
        self.fail(node, f"operator {op} on {ta} and {tb}")

    # Masked arithmetic: `E & M` (M a constant, 0 <= M < 2**63) and
    # `E % 2**k` need only the low bits of E, and the low bits of Python's
    # exact +, -, *, &, |, ^, ~, unary - and << by a constant depend only on
    # the low bits of their operands. So E is computed with wrapping int64
    # arithmetic and no overflow checks: the result is still exact, and E
    # may exceed int64 without a fallback. Below 2**32, products are 32-bit
    # multiplies, which zero-extend and need no mask.
    def masked(self, e):
        if self.dry:
            return None
        if isinstance(e.op, ast.BitAnd):
            pairs = ((e.right, e.left), (e.left, e.right))
            masks = [(self.int_const(m), x) for m, x in pairs]
            masks = [(m, x) for m, x in masks if m is not None and 0 <= m <= INT64_MAX]
        elif isinstance(e.op, ast.Mod):
            c = self.int_const(e.right)
            masks = [(c - 1, e.left)] if c is not None and 1 < c <= INT64_MAX and c & (c - 1) == 0 else []
        else:
            return None
        for m, x in masks:
            if self.wrap_ok(x):
                bits32 = m <= 0xFFFFFFFF
                v = self.wrapped(x, bits32)
                top_mul32 = bits32 and isinstance(x, ast.BinOp) and isinstance(x.op, ast.Mult)
                return v if top_mul32 and m == 0xFFFFFFFF else self.f.alui("and", v, m)
        return None

    def wrap_ok(self, node):
        if isinstance(node, ast.BinOp):
            if type(node.op) in WRAP:
                operands = (node.left, node.right)
            elif isinstance(node.op, ast.LShift) and self.int_const(node.right) is not None \
                    and 0 <= self.int_const(node.right) < 64:
                operands = (node.left,)
            else:
                return False
        elif isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.Invert)):
            operands = (node.operand,)
        else:
            return False
        try:
            return all(self.type_only(x) in (INT, BOOL) for x in operands)
        except (Unsupported, _Unknown):
            return False

    def wrapped(self, node, bits32):
        f = self.f

        def sub(x):
            return self.wrapped(x, bits32) if self.wrap_ok(x) else self.as_int(*self.expr(x))[0]
        if isinstance(node, ast.UnaryOp):
            v = sub(node.operand)
            return f.neg(v) if isinstance(node.op, ast.USub) else f.not_(v)
        if isinstance(node.op, ast.LShift):
            return f.shifti("shl", sub(node.left), self.int_const(node.right))
        kind = WRAP[type(node.op)]
        if kind == "mul" and bits32:
            kind = "mul32"
        return f.alu(kind, sub(node.left), sub(node.right))

    # Python's integer operators, exactly
    def floordiv(self, a, b, c=None):
        """a // b, rounding toward negative infinity; c: b's value when it is a constant."""
        f = self.f
        if c is not None and 0 < c < (1 << 62) and c & (c - 1) == 0:
            return f.shifti("sar", a, c.bit_length() - 1)  # an arithmetic shift floors
        if c is None or c in (0, -1):
            f.bri("eq", b, 0, self.fb)  # ZeroDivisionError
            ok = f.label()
            f.bri("ne", b, -1, ok)
            f.bri("eq", a, INT64_MIN, self.fb)  # the quotient needs a bigint
            f.place(ok)
        q, r = f.var(I, "q"), f.var(I)
        f.divmod(a, b, q=q, r=r)
        done = f.label()
        f.bri("eq", r, 0, done)
        f.bri("ge", f.alu("xor", r, b), 0, done)
        f.alui("sub", q, 1, d=q)
        f.place(done)
        return q

    def mod(self, a, b, c=None):
        """a % b with the sign of b; c: b's value when it is a constant."""
        f = self.f
        if c is not None and 0 < c < (1 << 62) and c & (c - 1) == 0:
            return f.alui("and", a, c - 1)  # two's complement: the non-negative residue
        r = f.var(I, "r")
        minus_one, done = f.label(), f.label()
        if c is None or c in (0, -1):
            f.bri("eq", b, 0, self.fb)  # ZeroDivisionError
            f.bri("eq", b, -1, minus_one)
        f.divmod(a, b, r=r)
        f.bri("eq", r, 0, done)
        f.bri("ge", f.alu("xor", r, b), 0, done)
        f.alu("add", r, b, d=r)
        f.jmp(done)
        f.place(minus_one)
        f.li(0, d=r)
        f.place(done)
        return r

    def lshift(self, a, k):
        f = self.f
        f.bri("lt", k, 0, self.fb)  # ValueError: negative shift count
        r = f.var(I, "shl")
        zero, done = f.label(), f.label()
        f.bri("eq", a, 0, zero)
        f.bri("ge", k, 63, self.fb)
        f.shift("shl", a, k, d=r)
        f.br("ne", f.shift("sar", r, k), a, self.fb)  # the result needs a bigint
        f.jmp(done)
        f.place(zero)
        f.li(0, d=r)
        f.place(done)
        return r

    def rshift(self, a, k):
        f = self.f
        f.bri("lt", k, 0, self.fb)  # ValueError: negative shift count
        kk = f.copy(k)
        ok = f.label()
        f.bri("le", kk, 63, ok)
        f.li(63, d=kk)  # a >> 63 is already -1 or 0
        f.place(ok)
        return f.shift("sar", a, kk)

    # CPython's float_rem and _float_div_mod, operation for operation
    def _sign_differs(self, x, y, L):
        """Jump to L when (x < 0) != (y < 0)."""
        f = self.f
        z = f.lf(0.0)
        f.br("ne", f.fset("lt", x, z), f.fset("lt", y, z), L)

    def _copysign0(self, s, d):
        f = self.f
        bits = f.alui("and", f.fbits(s), A.s64(SIGN))
        f.ibits(bits, d=d)

    def fmod(self, vx, wx):
        f = self.f
        mod = f.var(F, "mod")
        f.mov(mod, f.call("fmod", [vx, wx], ret=F))
        zero, done, adjust = f.label(), f.label(), f.label()
        f.fbr("eq", mod, f.lf(0.0), zero)
        self._sign_differs(wx, mod, adjust)
        f.jmp(done)
        f.place(adjust)
        f.fop("add", mod, wx, d=mod)
        f.jmp(done)
        f.place(zero)
        self._copysign0(wx, mod)
        f.place(done)
        return mod

    def ffloordiv(self, vx, wx):
        f = self.f
        mod = f.var(F, "mod")
        f.mov(mod, f.call("fmod", [vx, wx], ret=F))
        div = f.var(F, "div")
        f.fop("div", f.fop("sub", vx, mod), wx, d=div)
        nz_done, adjust = f.label(), f.label()
        f.fbr("eq", mod, f.lf(0.0), nz_done)
        self._sign_differs(wx, mod, adjust)
        f.jmp(nz_done)
        f.place(adjust)
        f.fop("add", mod, wx, d=mod)
        f.fop("sub", div, f.lf(1.0), d=div)
        f.place(nz_done)
        fd = f.var(F, "floordiv")
        zero, done = f.label(), f.label()
        f.fbr("eq", div, f.lf(0.0), zero)
        f.mov(fd, f.call("floor", [div], ret=F))
        f.fbr("not_gt", f.fop("sub", div, fd), f.lf(0.5), done)
        f.fop("add", fd, f.lf(1.0), d=fd)
        f.jmp(done)
        f.place(zero)
        self._copysign0(f.fop("div", vx, wx), fd)
        f.place(done)
        return fd

    def f2i(self, x):
        """int(x) for a float: ValueError/OverflowError or a bigint -> fallback."""
        f = self.f
        f.fbr("not_ge", x, f.lf(-2.0 ** 63), self.fb)
        f.fbr("not_lt", x, f.lf(2.0 ** 63), self.fb)
        return f.f2i(x)

    def e_BoolOp(self, e):
        f = self.f
        is_and = isinstance(e.op, ast.And)
        t = f.var(I, "boolop")
        done = f.label()
        for k, v in enumerate(e.values):
            val, ty = self.expr(v)
            if ty != BOOL:
                self.fail(e, "`and`/`or` are supported only on bool operands (Python returns an operand)")
            f.mov(t, val)
            if k < len(e.values) - 1:
                f.bri("eq" if is_and else "ne", t, 0, done)
        f.place(done)
        return t, BOOL

    def e_Compare(self, e):
        return self.truth(e), BOOL

    def e_IfExp(self, e):
        f = self.f
        tb, to = self.type_only(e.body), self.type_only(e.orelse)
        if tb != to:
            self.fail(e, f"conditional expression branches have different types ({tb}, {to})")
        t = f.var(F if tb == FLOAT else I, "ifexp")
        other, done = f.label(), f.label()
        self.branch(e.test, False, other)
        f.mov(t, self.expr(e.body)[0])
        f.jmp(done)
        f.place(other)
        f.mov(t, self.expr(e.orelse)[0])
        f.place(done)
        return t, tb

    def e_Subscript(self, e):
        p = self.seq_param(e.value)
        if not p:
            self.fail(e, "only sequence parameters can be indexed")
        if isinstance(e.slice, ast.Slice):
            self.fail(e, "slicing is not supported")
        idx = self.index(p, e.slice)
        if self.dry:
            return self.f.var(F if p["elem"] == FLOAT else I), p["elem"]
        return self.load_elem(p, idx)

    def reduce_seq(self, fn, p, e):
        f = self.f
        if self.dry:
            if fn == "sum" and p["elem"] != INT:
                self.fail(e, "sum() over floats uses compensated summation in CPython; not lowered")
            return f.var(F if p["elem"] == FLOAT else I), p["elem"]
        k = f.var(I, "k")
        top, end = f.label(), f.label()
        if fn == "sum":
            if p["elem"] != INT:
                self.fail(e, "sum() over floats uses compensated summation in CPython; not lowered")
            t = f.var(I, "sum")
            f.li(0, d=t)
            f.li(0, d=k)
            f.place(top)
            f.br("uge", k, p["len"], end)
            f.ovf("add", t, self.load_elem(p, k)[0], self.fb, d=t)
            f.alui("add", k, 1, d=k)
            f.jmp(top)
            f.place(end)
            return t, INT
        f.bri("eq", p["len"], 0, self.fb)  # ValueError: empty sequence
        t = f.var(F if p["elem"] == FLOAT else I, fn)
        f.mov(t, self.load_elem(p, f.li(0))[0])
        f.li(1, d=k)
        f.place(top)
        f.br("uge", k, p["len"], end)
        x = self.load_elem(p, k)[0]
        skip = f.label()
        self._min_max_step(fn, x, t, p["elem"], skip)
        f.place(skip)
        f.alui("add", k, 1, d=k)
        f.jmp(top)
        f.place(end)
        return t, p["elem"]

    def _min_max_step(self, fn, x, t, ty, skip):
        """t = x if x < t (min) / x > t (max), as Python compares."""
        f = self.f
        cond = "lt" if fn == "min" else "gt"
        if ty == FLOAT:
            f.fbr(A.neg_fcond(cond), x, t, skip)
        else:
            f.br(A.NEG_INT[cond], x, t, skip)
        f.mov(t, x)

    # ------------------------------------------- other languages' operations
    def pseudo(self, name, args, e):
        """The `_bfa_*` operations front-ends use (see the module docstring)."""
        f = self.f

        def operands(k):
            if len(args) != k:
                self.fail(e, f"{name}() takes {k} argument(s)")
            return [self.as_int(*self.expr(a)) for a in args]

        def need(ty, *ok):
            if ty not in ok:
                self.fail(e, f"{name}() on {ty}")

        if name in ("_bfa_int", "_bfa_float"):
            (v, ty), = [self.expr(a) for a in args] if len(args) == 1 else operands(1)
            need(ty, INT if name == "_bfa_int" else FLOAT)
            return v, ty
        if name == "_bfa_div":
            (a, ta), (b, tb) = operands(2)
            need(ta, INT, FLOAT)
            need(tb, INT, FLOAT)
            if ta == INT and tb == INT:
                return self.floordiv(a, b, self.int_const(args[1])), INT
            return f.fop("div", self.to_float(a, ta), self.to_float(b, tb)), FLOAT
        if name == "_bfa_imod":
            (a, ta), (b, tb) = operands(2)
            need(ta, INT)
            need(tb, INT)
            return self.mod(a, b, self.int_const(args[1])), INT
        if name == "_bfa_truthy":
            (v, ty), = [self.expr(a) for a in args] if len(args) == 1 else operands(1)
            return (v, BOOL) if ty == BOOL else (f.li(1), BOOL)
        if name in ("_bfa_fdiv", "_bfa_cfmod"):
            (a, ta), (b, tb) = operands(2)
            need(ta, INT, FLOAT)
            need(tb, INT, FLOAT)
            a, b = self.to_float(a, ta), self.to_float(b, tb)
            if name == "_bfa_fdiv":
                return f.fop("div", a, b), FLOAT
            return f.call("fmod", [a, b], ret=F), FLOAT
        if name in ("_bfa_tdiv", "_bfa_tmod"):
            (a, ta), (b, tb) = operands(2)
            need(ta, INT)
            need(tb, INT)
            f.bri("eq", b, 0, self.fb)  # division by zero raises (or is undefined)
            if name == "_bfa_tdiv":
                ok = f.label()
                f.bri("ne", b, -1, ok)
                f.bri("eq", a, INT64_MIN, self.fb)  # the quotient overflows
                f.place(ok)
                q = f.var(I, "q")
                f.divmod(a, b, q=q, r=f.var(I))
                return q, INT
            r = f.var(I, "r")
            minus_one, done = f.label(), f.label()
            f.bri("eq", b, -1, minus_one)
            f.divmod(a, b, q=f.var(I), r=r)
            f.jmp(done)
            f.place(minus_one)
            f.li(0, d=r)
            f.place(done)
            return r, INT
        if name in ("_bfa_ffloor", "_bfa_fceil", "_bfa_ftrunc"):
            (x, tx), = operands(1)
            need(tx, INT, FLOAT)
            libm = {"_bfa_ffloor": "floor", "_bfa_fceil": "ceil", "_bfa_ftrunc": "trunc"}[name]
            return f.call(libm, [self.to_float(x, tx)], ret=F), FLOAT
        if name == "_bfa_trunc":
            (x, tx), = operands(1)
            need(tx, INT, FLOAT)
            return (x if tx == INT else self.f2i(x)), INT
        if name in ("_bfa_wrap64", "_bfa_wrap32", "_bfa_u32"):
            if len(args) != 1:
                self.fail(e, f"{name}() takes 1 argument")
            x = args[0]
            bits32 = name != "_bfa_wrap64"
            if not self.dry and self.wrap_ok(x):
                v = self.wrapped(x, bits32)
            else:
                v, ty = self.as_int(*self.expr(x))
                need(ty, INT)
            if name == "_bfa_wrap32":
                v = f.shifti("sar", f.shifti("shl", v, 32), 32)
            elif name == "_bfa_u32":
                v = f.alui("and", v, 0xFFFFFFFF)
            return v, INT
        self.fail(e, f"unknown operation {name}")

    def e_Call(self, e):
        if e.keywords:
            self.fail(e, "keyword arguments are not supported")
        f = self.f
        fn = e.func
        args = e.args
        if isinstance(fn, ast.Name) and fn.id.startswith("_bfa_"):
            return self.pseudo(fn.id, args, e)
        if isinstance(fn, ast.Name):
            n = fn.id
            if n == "len" and len(args) == 1 and self.seq_param(args[0]):
                return self.seq_param(args[0])["len"], INT
            if n in ("min", "max", "sum") and len(args) == 1 and self.seq_param(args[0]):
                return self.reduce_seq(n, self.seq_param(args[0]), e)
            if n in ("min", "max") and len(args) >= 2:
                vals = [self.expr(a) for a in args]
                ty = vals[0][1]
                if any(v[1] != ty for v in vals) or ty == BOOL:
                    self.fail(e, f"{n}() of mixed or bool types returns one of the original objects; not lowered")
                if self.dry:
                    return f.var(F if ty == FLOAT else I), ty
                t = f.var(F if ty == FLOAT else I, n)
                f.mov(t, vals[0][0])
                for v, _ in vals[1:]:
                    skip = f.label()
                    self._min_max_step(n, v, t, ty, skip)
                    f.place(skip)
                return t, ty
            if len(args) != 1:
                self.fail(e, f"{n}() with {len(args)} arguments is not supported")
            if n == "abs":
                v, ty = self.as_int(*self.expr(args[0]))
                if ty == FLOAT:
                    return f.fun("abs", v), FLOAT
                t = f.copy(v)
                done = f.label()
                f.bri("ge", t, 0, done)
                f.neg_ovf(t, self.fb, d=t)
                f.place(done)
                return t, INT
            if n == "int":
                v, ty = self.as_int(*self.expr(args[0]))
                return (v if ty == INT else self.f2i(v)), INT
            if n == "float":
                v, ty = self.as_int(*self.expr(args[0]))
                return self.to_float(v, ty), FLOAT
            if n == "bool":
                return self.truth(args[0]), BOOL
            self.fail(e, f"call to `{n}` is not supported")
        if isinstance(fn, ast.Attribute) and isinstance(fn.value, ast.Name) and len(args) == 1:
            # the analysis admits only attributes of the math module here
            name = fn.attr
            v, ty = self.as_int(*self.expr(args[0]))
            if name in ("floor", "ceil") and ty == INT:
                return v, INT
            x = self.to_float(v, ty)
            if name == "sqrt":
                f.fbr("lt", x, f.lf(0.0), self.fb)  # ValueError: math domain error
                return f.fun("sqrt", x), FLOAT
            if name == "fabs":
                return f.fun("abs", x), FLOAT
            if name == "isnan":
                return f.fset("uno", x, x), BOOL
            if name == "isinf":
                return f.fset("eq", f.fun("abs", x), f.lf(float("inf"))), BOOL
            if name == "isfinite":
                return f.fset("lt", f.fun("abs", x), f.lf(float("inf"))), BOOL
            if name in ("floor", "ceil"):
                return self.f2i(f.call(name, [x], ret=F)), INT
        self.fail(e, f"call to `{ast.unparse(fn)}` is not supported")


def lower(contract, fn_src, consts, target, source="Python"):
    """Assembly text of the kernel for `contract` on `target` (a bfa_asm.Target);
    `source` names the language the function was written in."""
    tree = ast.parse(fn_src)
    fn = tree.body[0]
    lw = Lowerer(contract, fn, consts, target, source)
    sc = lw.scratch = A.Func(A.Module(target), "scratch")
    lw.fb = sc.label()
    for i in lw.params.values():
        if i["seq"]:
            i["ptr"], i["len"] = sc.var(I), sc.var(I)
        else:
            i["v"] = sc.var(F if i["ty"] == FLOAT else I)
    lw.infer()
    lw.da = set(lw.vars) - lw.local_names
    try:
        asm = lw.gen()
    except A.VectorSpill:
        if target.avx2:
            raise Unsupported("the vector loop needs more registers than there are: no AVX2 version")
        return lower_scalar(contract, fn_src, consts, target, source)
    if target.avx2 and not lw.vectorized:
        raise Unsupported("no vector loop here, so nothing for AVX2 to add")
    return asm


def lower_scalar(contract, fn_src, consts, target, source="Python"):
    """The same kernel without vector code."""
    tree = ast.parse(fn_src)
    lw = Lowerer(contract, tree.body[0], consts, target, source)
    lw.vectors = False
    sc = lw.scratch = A.Func(A.Module(target), "scratch")
    lw.fb = sc.label()
    for i in lw.params.values():
        if i["seq"]:
            i["ptr"], i["len"] = sc.var(I), sc.var(I)
        else:
            i["v"] = sc.var(F if i["ty"] == FLOAT else I)
    lw.infer()
    lw.da = set(lw.vars) - lw.local_names
    return lw.gen()
