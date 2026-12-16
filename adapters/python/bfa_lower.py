"""Lower a restricted, annotated subset of Python to a BFA C kernel.

The output reproduces Python semantics *exactly* or declines the input:

* ints are int64 with overflow checks; any overflow returns BFA_FALLBACK so the
  original (arbitrary-precision) Python code produces the result;
* `//` and `%` round toward negative infinity, for ints and floats (the float
  versions are CPython's own algorithms);
* floats are evaluated one operation at a time (the build uses
  -ffp-contract=off), never reassociated;
* anything that would raise (IndexError, ZeroDivisionError, ValueError,
  OverflowError, UnboundLocalError, a failing assert) returns BFA_FALLBACK.

The lowering is *not* trusted: its output is just another candidate and goes
through the same differential, fuzzing and memory gates as AI output.
"""

import ast

INT, FLOAT, BOOL = "int", "float", "bool"
CTYPE = {INT: "int64_t", FLOAT: "double", BOOL: "bool"}
SCALAR = {"bigint": INT, "f64": FLOAT, "bool": BOOL}
SEQ = {"bigint": INT, "f64": FLOAT, "u8": INT}
EXACT53 = "INT64_C(9007199254740992)"


class Unsupported(Exception):
    pass


class _Unknown(Exception):
    """Dry run met a variable whose type is not inferred yet."""


HELPERS = r"""
#include <math.h>
#define BFA_UNUSED __attribute__((unused))
static inline BFA_UNUSED int bfa_floordiv(int64_t a, int64_t b, int64_t* r) {
    if (b == 0 || (a == INT64_MIN && b == -1)) return 1;
    int64_t q = a / b;
    if ((a % b != 0) && ((a < 0) != (b < 0))) q -= 1;
    *r = q; return 0;
}
static inline BFA_UNUSED int bfa_mod(int64_t a, int64_t b, int64_t* r) {
    if (b == 0) return 1;
    if (b == -1) { *r = 0; return 0; }
    int64_t m = a % b;
    if (m != 0 && ((m < 0) != (b < 0))) m += b;
    *r = m; return 0;
}
static inline BFA_UNUSED int bfa_truediv(int64_t a, int64_t b, double* r) {
    const int64_t L = INT64_C(9007199254740992);
    if (b == 0 || a > L || a < -L || b > L || b < -L) return 1;
    *r = (double)a / (double)b; return 0;
}
static inline BFA_UNUSED int bfa_ipow(int64_t a, int64_t k, int64_t* r) {
    int64_t acc = 1;
    for (int64_t i = 0; i < k; i++) if (__builtin_mul_overflow(acc, a, &acc)) return 1;
    *r = acc; return 0;
}
static inline BFA_UNUSED int bfa_lshift(int64_t a, int64_t k, int64_t* r) {
    if (k < 0) return 1;
    if (a == 0) { *r = 0; return 0; }
    if (k >= 63) return 1;
    int64_t v = (int64_t)((uint64_t)a << k);
    if ((v >> k) != a) return 1;
    *r = v; return 0;
}
static inline BFA_UNUSED int bfa_rshift(int64_t a, int64_t k, int64_t* r) {
    if (k < 0) return 1;
    *r = k >= 64 ? (a < 0 ? -1 : 0) : (a >> k); return 0;
}
/* CPython float_rem */
static inline BFA_UNUSED double bfa_fmod_py(double vx, double wx) {
    double mod = fmod(vx, wx);
    if (mod) { if ((wx < 0) != (mod < 0)) mod += wx; }
    else { mod = copysign(0.0, wx); }
    return mod;
}
/* CPython _float_div_mod (floor division part) */
static inline BFA_UNUSED double bfa_ffloordiv_py(double vx, double wx) {
    double mod = fmod(vx, wx);
    double div = (vx - mod) / wx;
    if (mod) { if ((wx < 0) != (mod < 0)) { mod += wx; div -= 1.0; } }
    double fd;
    if (div) { fd = floor(div); if (div - fd > 0.5) fd += 1.0; }
    else { fd = copysign(0.0, vx / wx); }
    return fd;
}
static inline BFA_UNUSED int bfa_fpow(double x, int64_t k, double* r) {
    if (k == 0) { *r = 1.0; return 0; }
    double v = pow(x, (double)k);
    if (isinf(v) && isfinite(x)) return 1; /* OverflowError */
    *r = v; return 0;
}
static inline BFA_UNUSED int bfa_f2i(double x, int64_t* r) {
    if (!(x >= -0x1p63 && x < 0x1p63)) return 1; /* nan, inf or out of int64 range */
    *r = (int64_t)x; return 0;
}
static inline BFA_UNUSED uint64_t bfa_range_len(int64_t lo, int64_t hi, int64_t step) {
    if (step > 0) {
        if (lo >= hi) return 0;
        return (uint64_t)(((unsigned __int128)((__int128)hi - lo) - 1) / (unsigned __int128)step + 1);
    }
    if (lo <= hi) return 0;
    return (uint64_t)(((unsigned __int128)((__int128)lo - hi) - 1) / (unsigned __int128)(-(__int128)step) + 1);
}
"""

BIN_SYM = {
    "Add": "+", "Sub": "-", "Mult": "*", "Div": "/", "BitAnd": "&", "BitOr": "|", "BitXor": "^",
}
CHECKED = {"Add": "add", "Sub": "sub", "Mult": "mul"}
CMP_SYM = {"Eq": "==", "NotEq": "!=", "Lt": "<", "LtE": "<=", "Gt": ">", "GtE": ">="}


def int_lit(v):
    if not (-(2 ** 63) <= v < 2 ** 63):
        raise Unsupported(f"integer literal {v} does not fit in int64")
    if v == -(2 ** 63):
        return "INT64_MIN"
    return f"INT64_C({v})"


def float_lit(v):
    if v != v:
        return "NAN"
    if v in (float("inf"), float("-inf")):
        return "INFINITY" if v > 0 else "(-INFINITY)"
    h = v.hex()
    return f"({h})" if h.startswith("-") else h


class Lowerer:
    def __init__(self, contract, fn, consts):
        self.fn = fn
        self.consts = consts
        self.params = {}
        for p in contract["params"]:
            t = p["type"]
            info = {"c": p["c_name"]}
            if t in SCALAR:
                info.update(seq=False, ty=SCALAR[t])
            elif t.startswith(("slice<", "mut_slice<")):
                elem = t[t.index("<") + 1:-1]
                if elem not in SEQ:
                    raise Unsupported(f"sequence element type {elem}")
                info.update(seq=True, elem=SEQ[elem], mut=t.startswith("mut"), u8=(elem == "u8"))
            else:
                raise Unsupported(f"parameter type {t}")
            self.params[p["name"]] = info
        r = contract["returns"]
        if r != "void" and r not in SCALAR:
            raise Unsupported(f"return type {r}")
        self.ret_ty = None if r == "void" else SCALAR[r]
        self.vars = {n: i["ty"] for n, i in self.params.items() if not i["seq"]}
        self.local_names = {
            n.id for n in ast.walk(fn) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)
        } - set(self.params)
        self.lines = []
        self.ind = 1
        self.ntmp = 0
        self.dry = False
        self.da = set(self.vars)

    # ---------------------------------------------------------------- utils
    def emit(self, line):
        if not self.dry:
            self.lines.append("    " * self.ind + line)

    def tmp(self, ty):
        self.ntmp += 1
        name = f"t{self.ntmp}"
        self.emit(f"{CTYPE[ty]} {name};")
        return name

    def cname(self, name):
        if name in self.params:
            return self.params[name]["c"]
        return "v_" + name

    def fail(self, node, msg):
        line = getattr(node, "lineno", "?")
        raise Unsupported(f"line {line}: {msg}")

    def check(self, cond):
        self.emit(f"if ({cond}) return BFA_FALLBACK;")

    def type_only(self, node):
        saved = (self.dry, self.ntmp)
        self.dry = True
        try:
            return self.expr(node)[1]
        finally:
            self.dry, self.ntmp = saved

    def seq_param(self, node):
        if isinstance(node, ast.Name) and node.id in self.params and self.params[node.id]["seq"]:
            return self.params[node.id]
        return None

    # -------------------------------------------------------- type inference
    def infer(self):
        self.dry = True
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

    # ------------------------------------------------------------ statements
    def gen(self, prototype):
        body = self.fn.body
        if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) \
                and isinstance(body[0].value.value, str):
            body = body[1:]
        self.block(body)
        if self.da is not None:
            if self.ret_ty is None:
                self.emit("return BFA_OK;")
            else:
                self.emit("return BFA_FALLBACK; /* falls off the end: Python returns None */")
        decls = []
        for name in sorted(self.local_names):
            ty = self.vars[name]
            decls.append(f"    {CTYPE[ty]} v_{name} = 0; bool v_{name}__set = 0; (void)v_{name}__set;")
        return (
            "/* Lowered from Python by the BFA Python adapter: exact semantics, checked int64\n"
            " * arithmetic, BFA_FALLBACK wherever Python would raise or need a bigint. */\n"
            '#include "bfa_kernel.h"\n' + HELPERS + "\n" + prototype + " {\n"
            + "\n".join(decls + self.lines) + "\n}\n"
        )

    def block(self, stmts):
        for s in stmts:
            if self.da is None:
                break  # unreachable
            m = getattr(self, "s_" + type(s).__name__, None)
            if m is None:
                self.fail(s, f"statement `{type(s).__name__}` is not supported")
            m(s)

    @staticmethod
    def _meet(a, b):
        if a is None:
            return b
        if b is None:
            return a
        return a & b

    def s_Expr(self, s):
        if isinstance(s.value, ast.Constant) and isinstance(s.value.value, str):
            return
        self.fail(s, "expression statements with effects are not supported")

    def s_Pass(self, s):
        pass

    def s_Assert(self, s):
        c = self.truth(s.test)
        self.emit(f"if (!({c})) return BFA_FALLBACK; /* AssertionError */")

    def s_Raise(self, s):
        self.emit("return BFA_FALLBACK; /* raise */")
        self.da = None

    def s_Return(self, s):
        if s.value is None or (isinstance(s.value, ast.Constant) and s.value.value is None):
            self.emit("return BFA_OK;" if self.ret_ty is None else "return BFA_FALLBACK; /* returns None */")
        else:
            if self.ret_ty is None:
                self.fail(s, "returns a value but is annotated -> None")
            code, ty = self.expr(s.value)
            if ty != self.ret_ty:
                self.fail(s, f"returns {ty} but the annotation says {self.ret_ty}; Python does not convert")
            self.emit(f"*out = {code}; return BFA_OK;")
        self.da = None

    def s_Break(self, s):
        self.emit("break;")
        self.da = None

    def s_Continue(self, s):
        self.emit("continue;")
        self.da = None

    def assign_name(self, name, code, ty, node):
        if name in self.params and self.params[name]["seq"]:
            self.fail(node, f"rebinding sequence parameter `{name}`")
        if self.vars[name] != ty:
            self.fail(node, f"`{name}` is {self.vars[name]} but is assigned {ty}")
        c = self.cname(name)
        self.emit(f"{c} = {code};")
        if name in self.local_names:
            self.emit(f"{c}__set = 1;")
        self.da.add(name)

    def index(self, p, node):
        code, ty = self.expr(node)
        if ty == BOOL:
            code, ty = f"(int64_t)({code})", INT
        if ty != INT:
            self.fail(node, "list indices must be integers")
        t = self.tmp(INT)
        c = p["c"]
        self.emit(f"{t} = {code};")
        self.emit(f"if ({t} < 0) {t} += (int64_t){c}_len;")
        self.check(f"{t} < 0 || {t} >= (int64_t){c}_len")
        return t

    def load_elem(self, p, idx):
        c = p["c"]
        return (f"((int64_t){c}[{idx}])" if p["u8"] else f"{c}[{idx}]"), p["elem"]

    def store(self, target, code, ty, node):
        if isinstance(target, ast.Name):
            self.assign_name(target.id, code, ty, node)
        elif isinstance(target, ast.Subscript):
            p = self.seq_param(target.value)
            if not p or not p["mut"]:
                self.fail(node, "item assignment only to mutable sequence parameters")
            if isinstance(target.slice, ast.Slice):
                self.fail(node, "slice assignment is not supported")
            if ty != p["elem"]:
                self.fail(node, f"storing {ty} into a list of {p['elem']} changes element types in Python")
            if p["u8"]:
                v = self.tmp(INT)
                self.emit(f"{v} = {code};")
                self.check(f"{v} < 0 || {v} > 255")
                code = v
            idx = self.index(p, target.slice)
            self.emit(f"{p['c']}[{idx}] = {code};")
        else:
            self.fail(node, "unsupported assignment target")

    def s_Assign(self, s):
        if len(s.targets) == 1 and isinstance(s.targets[0], ast.Tuple):
            t = s.targets[0]
            if not isinstance(s.value, ast.Tuple) or len(t.elts) != len(s.value.elts):
                self.fail(s, "tuple assignment needs a tuple of the same length on the right")
            vals = []
            for v in s.value.elts:
                code, ty = self.expr(v)
                tv = self.tmp(ty)
                self.emit(f"{tv} = {code};")
                vals.append((tv, ty))
            for tgt, (code, ty) in zip(t.elts, vals):
                self.store(tgt, code, ty, s)
            return
        code, ty = self.expr(s.value)
        if len(s.targets) > 1:
            tv = self.tmp(ty)
            self.emit(f"{tv} = {code};")
            code = tv
        for tgt in s.targets:
            self.store(tgt, code, ty, s)

    def s_AnnAssign(self, s):
        if s.value is None:
            return
        code, ty = self.expr(s.value)
        self.store(s.target, code, ty, s)

    def s_AugAssign(self, s):
        tgt = s.target
        if isinstance(tgt, ast.Name):
            cur = self.expr(ast.Name(id=tgt.id, ctx=ast.Load(), lineno=s.lineno))
            rhs = self.expr(s.value)
            code, ty = self.binop(type(s.op).__name__, cur, rhs, s.value, s)
            self.assign_name(tgt.id, code, ty, s)
        elif isinstance(tgt, ast.Subscript):
            p = self.seq_param(tgt.value)
            if not p or not p["mut"]:
                self.fail(s, "item assignment only to mutable sequence parameters")
            idx = self.index(p, tgt.slice)
            cur = self.load_elem(p, idx)
            rhs = self.expr(s.value)
            code, ty = self.binop(type(s.op).__name__, cur, rhs, s.value, s)
            if ty != p["elem"]:
                self.fail(s, f"storing {ty} into a list of {p['elem']}")
            if p["u8"]:
                self.check(f"({code}) < 0 || ({code}) > 255")
            self.emit(f"{p['c']}[{idx}] = {code};")
        else:
            self.fail(s, "unsupported augmented assignment target")

    def s_If(self, s):
        c = self.truth(s.test)
        before = set(self.da)
        self.emit(f"if ({c}) {{")
        self.ind += 1
        self.block(s.body)
        after_body = self.da
        self.ind -= 1
        self.da = set(before)
        if s.orelse:
            self.emit("} else {")
            self.ind += 1
            self.block(s.orelse)
            self.ind -= 1
        after_else = self.da
        self.emit("}")
        meet = self._meet(after_body, after_else)
        self.da = meet if meet is not None else None

    def s_While(self, s):
        if s.orelse:
            self.fail(s, "`while ... else` is not supported")
        before = set(self.da)
        self.emit("for (;;) {")
        self.ind += 1
        c = self.truth(s.test)
        self.emit(f"if (!({c})) break;")
        self.block(s.body)
        self.ind -= 1
        self.emit("}")
        self.da = before

    def s_For(self, s):
        if s.orelse:
            self.fail(s, "`for ... else` is not supported")
        if not isinstance(s.target, ast.Name):
            self.fail(s, "loop target must be a simple name")
        name = s.target.id
        before = set(self.da)
        sp = self.seq_param(s.iter)
        self.ntmp += 1
        k = f"r{self.ntmp}"
        if sp:
            ty = sp["elem"]
            self.emit(f"for (size_t {k} = 0; {k} < {sp['c']}_len; {k}++) {{")
            self.ind += 1
            self.da = set(before)
            self.assign_name(name, self.load_elem(sp, k)[0], ty, s)
        elif isinstance(s.iter, ast.Call) and isinstance(s.iter.func, ast.Name) and s.iter.func.id == "range":
            args = s.iter.args
            if s.iter.keywords or not 1 <= len(args) <= 3:
                self.fail(s, "range() takes 1 to 3 positional arguments")
            vals = []
            for a in args:
                code, ty = self.expr(a)
                if ty == BOOL:
                    code, ty = f"(int64_t)({code})", INT
                if ty != INT:
                    self.fail(s, "range() arguments must be integers")
                tv = self.tmp(INT)
                self.emit(f"{tv} = {code};")
                vals.append(tv)
            start, stop, step = ("INT64_C(0)", vals[0], None) if len(vals) == 1 else (vals[0], vals[1], vals[2] if len(vals) == 3 else None)
            literal_one = len(args) < 3 or (isinstance(args[2], ast.Constant) and args[2].value == 1)
            if literal_one:
                self.emit(f"for (int64_t {k} = {start}; {k} < {stop}; {k}++) {{")
                self.ind += 1
                self.da = set(before)
                self.assign_name(name, k, INT, s)
            else:
                self.check(f"{step} == 0 /* ValueError */")
                self.emit(f"for (uint64_t {k} = 0, {k}_n = bfa_range_len({start}, {stop}, {step}); {k} < {k}_n; {k}++) {{")
                self.ind += 1
                self.da = set(before)
                self.assign_name(name, f"(int64_t)((uint64_t){start} + {k} * (uint64_t){step})", INT, s)
        else:
            self.fail(s, "only `for x in <sequence parameter>` and `for i in range(...)` are supported")
        self.block(s.body)
        self.ind -= 1
        self.emit("}")
        self.da = before

    # ----------------------------------------------------------- expressions
    def expr(self, e):
        m = getattr(self, "e_" + type(e).__name__, None)
        if m is None:
            self.fail(e, f"expression `{type(e).__name__}` is not supported")
        return m(e)

    def truth(self, node):
        sp = self.seq_param(node)
        if sp:
            return f"({sp['c']}_len != 0)"
        code, ty = self.expr(node)
        return self.truth_of(code, ty)

    @staticmethod
    def truth_of(code, ty):
        if ty == BOOL:
            return code
        if ty == INT:
            return f"({code} != 0)"
        return f"({code} != 0.0)"

    def e_Constant(self, e):
        v = e.value
        if type(v) is bool:
            return ("true" if v else "false"), BOOL
        if type(v) is int:
            return int_lit(v), INT
        if type(v) is float:
            return float_lit(v), FLOAT
        self.fail(e, f"constant of type {type(v).__name__}")

    def e_Name(self, e):
        n = e.id
        if n in self.params:
            p = self.params[n]
            if p["seq"]:
                self.fail(e, f"sequence `{n}` can only be indexed, iterated, or passed to len/min/max/sum")
            return p["c"], p["ty"]
        if n in self.local_names:
            if n not in self.vars:
                raise _Unknown(n)
            if n not in self.da:
                self.emit(f"if (!v_{n}__set) return BFA_FALLBACK; /* UnboundLocalError */")
            return "v_" + n, self.vars[n]
        if n in self.consts:
            v = self.consts[n]
            if isinstance(v, dict) and "float" in v:
                return float_lit(float.fromhex(v["float"])), FLOAT
            if type(v) is bool:
                return ("true" if v else "false"), BOOL
            return int_lit(v), INT
        self.fail(e, f"unknown name `{n}`")

    def e_UnaryOp(self, e):
        op = type(e.op).__name__
        if op == "Not":
            return f"(!{self.truth(e.operand)})", BOOL
        code, ty = self.expr(e.operand)
        if ty == BOOL:
            code, ty = f"(int64_t)({code})", INT
        if op == "UAdd":
            return code, ty
        if op == "USub":
            if ty == FLOAT:
                return f"(-({code}))", FLOAT
            t = self.tmp(INT)
            self.check(f"__builtin_sub_overflow((int64_t)0, (int64_t)({code}), &{t})")
            return t, INT
        if op == "Invert" and ty == INT:
            return f"(~({code}))", INT
        self.fail(e, f"unary {op} on {ty}")

    def pow_op(self, left, k, node):
        if not (isinstance(k, ast.Constant) and type(k.value) is int and 0 <= k.value <= 64):
            self.fail(node, "`**` is supported only with a constant integer exponent in [0, 64]")
        code, ty = left
        if ty == BOOL:
            code, ty = f"(int64_t)({code})", INT
        if ty == INT:
            t = self.tmp(INT)
            self.check(f"bfa_ipow({code}, {k.value}, &{t})")
            return t, INT
        t = self.tmp(FLOAT)
        self.check(f"bfa_fpow({code}, {k.value}, &{t})")
        return t, FLOAT

    def e_BinOp(self, e):
        op = type(e.op).__name__
        left = self.expr(e.left)
        if op == "Pow":
            return self.pow_op(left, e.right, e)
        right = self.expr(e.right)
        return self.binop(op, left, right, e.right, e)

    def binop(self, op, left, right, right_node, node):
        (a, ta), (b, tb) = left, right
        if op in ("BitAnd", "BitOr", "BitXor") and ta == BOOL and tb == BOOL:
            return f"({a} {BIN_SYM[op]} {b})", BOOL
        if ta == BOOL:
            a, ta = f"(int64_t)({a})", INT
        if tb == BOOL:
            b, tb = f"(int64_t)({b})", INT
        if op == "Pow":
            return self.pow_op(left, right_node, node)
        if ta == INT and tb == INT:
            if op in CHECKED:
                t = self.tmp(INT)
                self.check(f"__builtin_{CHECKED[op]}_overflow((int64_t)({a}), (int64_t)({b}), &{t})")
                return t, INT
            helper = {"FloorDiv": "bfa_floordiv", "Mod": "bfa_mod", "LShift": "bfa_lshift", "RShift": "bfa_rshift"}
            if op in helper:
                t = self.tmp(INT)
                self.check(f"{helper[op]}({a}, {b}, &{t})")
                return t, INT
            if op == "Div":
                t = self.tmp(FLOAT)
                self.check(f"bfa_truediv({a}, {b}, &{t})")
                return t, FLOAT
            if op in ("BitAnd", "BitOr", "BitXor"):
                return f"({a} {BIN_SYM[op]} {b})", INT
            self.fail(node, f"operator {op} on ints")
        if ta in (INT, FLOAT) and tb in (INT, FLOAT):
            a = f"(double)({a})" if ta == INT else a
            b = f"(double)({b})" if tb == INT else b
            if op in ("Add", "Sub", "Mult"):
                return f"({a} {BIN_SYM[op]} {b})", FLOAT
            if op in ("Div", "FloorDiv", "Mod"):
                d = self.tmp(FLOAT)
                self.emit(f"{d} = {b};")
                self.check(f"{d} == 0.0 /* ZeroDivisionError */")
                if op == "Div":
                    return f"({a} / {d})", FLOAT
                fn = "bfa_ffloordiv_py" if op == "FloorDiv" else "bfa_fmod_py"
                return f"{fn}({a}, {d})", FLOAT
            self.fail(node, f"operator {op} on floats")
        self.fail(node, f"operator {op} on {ta} and {tb}")

    def e_BoolOp(self, e):
        is_and = isinstance(e.op, ast.And)
        t = self.tmp(BOOL)
        code, ty = self.expr(e.values[0])
        if ty != BOOL:
            self.fail(e, "`and`/`or` are supported only on bool operands (Python returns an operand)")
        self.emit(f"{t} = {code};")
        for v in e.values[1:]:
            self.emit(f"if ({t if is_and else '!' + t}) {{")
            self.ind += 1
            code, ty = self.expr(v)
            if ty != BOOL:
                self.fail(e, "`and`/`or` are supported only on bool operands (Python returns an operand)")
            self.emit(f"{t} = {code};")
            self.ind -= 1
            self.emit("}")
        return t, BOOL

    def compare_pair(self, op, left, right, node):
        if op not in CMP_SYM:
            self.fail(node, f"comparison `{op}` is not supported")
        (a, ta), (b, tb) = left, right
        if ta == BOOL and tb != BOOL:
            a, ta = f"(int64_t)({a})", INT
        if tb == BOOL and ta != BOOL:
            b, tb = f"(int64_t)({b})", INT
        if ta == INT and tb == FLOAT:
            ti = self.tmp(INT)
            self.emit(f"{ti} = {a};")
            self.check(f"{ti} > {EXACT53} || {ti} < -{EXACT53} /* exact int/float compare */")
            a = f"(double){ti}"
        elif ta == FLOAT and tb == INT:
            ti = self.tmp(INT)
            self.emit(f"{ti} = {b};")
            self.check(f"{ti} > {EXACT53} || {ti} < -{EXACT53} /* exact int/float compare */")
            b = f"(double){ti}"
        return f"({a} {CMP_SYM[op]} {b})"

    def e_Compare(self, e):
        left = self.expr(e.left)
        if len(e.ops) == 1:
            return self.compare_pair(type(e.ops[0]).__name__, left, self.expr(e.comparators[0]), e), BOOL
        t = self.tmp(BOOL)
        self.emit(f"{t} = true;")
        depth = 0
        for op, comp in zip(e.ops, e.comparators):
            right = self.expr(comp)
            rt = self.tmp(right[1])
            self.emit(f"{rt} = {right[0]};")
            right = (rt, right[1])
            self.emit(f"{t} = {self.compare_pair(type(op).__name__, left, right, e)};")
            self.emit(f"if ({t}) {{")
            self.ind += 1
            depth += 1
            left = right
        for _ in range(depth):
            self.ind -= 1
            self.emit("}")
        return t, BOOL

    def e_IfExp(self, e):
        tb, to = self.type_only(e.body), self.type_only(e.orelse)
        if tb != to:
            self.fail(e, f"conditional expression branches have different types ({tb}, {to})")
        c = self.truth(e.test)
        t = self.tmp(tb)
        self.emit(f"if ({c}) {{")
        self.ind += 1
        code, _ = self.expr(e.body)
        self.emit(f"{t} = {code};")
        self.ind -= 1
        self.emit("} else {")
        self.ind += 1
        code, _ = self.expr(e.orelse)
        self.emit(f"{t} = {code};")
        self.ind -= 1
        self.emit("}")
        return t, tb

    def e_Subscript(self, e):
        p = self.seq_param(e.value)
        if not p:
            self.fail(e, "only sequence parameters can be indexed")
        if isinstance(e.slice, ast.Slice):
            self.fail(e, "slicing is not supported")
        idx = self.index(p, e.slice)
        return self.load_elem(p, idx)

    def reduce_seq(self, fn, p, e):
        c = p["c"]
        t = self.tmp(p["elem"])
        if fn == "sum":
            if p["elem"] != INT:
                self.fail(e, "sum() over floats uses compensated summation in CPython; not lowered")
            self.emit(f"{t} = 0;")
            self.ntmp += 1
            k = f"r{self.ntmp}"
            self.emit(f"for (size_t {k} = 0; {k} < {c}_len; {k}++) "
                      f"if (__builtin_add_overflow({t}, {self.load_elem(p, k)[0]}, &{t})) return BFA_FALLBACK;")
            return t, INT
        self.check(f"{c}_len == 0 /* ValueError: empty sequence */")
        self.emit(f"{t} = {self.load_elem(p, '0')[0]};")
        self.ntmp += 1
        k = f"r{self.ntmp}"
        cmp = "<" if fn == "min" else ">"
        self.emit(f"for (size_t {k} = 1; {k} < {c}_len; {k}++) {{ {CTYPE[p['elem']]} e_ = {self.load_elem(p, k)[0]}; "
                  f"if (e_ {cmp} {t}) {t} = e_; }}")
        return t, p["elem"]

    def e_Call(self, e):
        if e.keywords:
            self.fail(e, "keyword arguments are not supported")
        f = e.func
        args = e.args
        if isinstance(f, ast.Name):
            n = f.id
            if n == "len" and len(args) == 1 and self.seq_param(args[0]):
                return f"((int64_t){self.seq_param(args[0])['c']}_len)", INT
            if n in ("min", "max", "sum") and len(args) == 1 and self.seq_param(args[0]):
                return self.reduce_seq(n, self.seq_param(args[0]), e)
            if n in ("min", "max") and len(args) >= 2:
                vals = [self.expr(a) for a in args]
                ty = vals[0][1]
                if any(v[1] != ty for v in vals) or ty == BOOL:
                    self.fail(e, f"{n}() of mixed or bool types returns one of the original objects; not lowered")
                t = self.tmp(ty)
                self.emit(f"{t} = {vals[0][0]};")
                cmp = "<" if n == "min" else ">"
                for code, _ in vals[1:]:
                    v = self.tmp(ty)
                    self.emit(f"{v} = {code};")
                    self.emit(f"if ({v} {cmp} {t}) {t} = {v};")
                return t, ty
            if len(args) != 1:
                self.fail(e, f"{n}() with {len(args)} arguments is not supported")
            if n == "abs":
                code, ty = self.expr(args[0])
                if ty == FLOAT:
                    return f"fabs({code})", FLOAT
                if ty == BOOL:
                    code = f"(int64_t)({code})"
                t = self.tmp(INT)
                self.emit(f"{t} = {code};")
                self.emit(f"if ({t} < 0 && __builtin_sub_overflow((int64_t)0, {t}, &{t})) return BFA_FALLBACK;")
                return t, INT
            if n == "int":
                code, ty = self.expr(args[0])
                if ty == INT:
                    return code, INT
                if ty == BOOL:
                    return f"(int64_t)({code})", INT
                t = self.tmp(INT)
                self.check(f"bfa_f2i({code}, &{t})")
                return t, INT
            if n == "float":
                code, ty = self.expr(args[0])
                return (code if ty == FLOAT else f"(double)({code})"), FLOAT
            if n == "bool":
                return self.truth(args[0]), BOOL
            self.fail(e, f"call to `{n}` is not supported")
        if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and len(args) == 1:
            fn = f.attr
            code, ty = self.expr(args[0])
            if ty == BOOL:
                code, ty = f"(int64_t)({code})", INT
            x = code if ty == FLOAT else f"(double)({code})"
            if fn == "sqrt":
                d = self.tmp(FLOAT)
                self.emit(f"{d} = {x};")
                self.check(f"{d} < 0.0 /* ValueError: math domain error */")
                return f"sqrt({d})", FLOAT
            if fn == "fabs":
                return f"fabs({x})", FLOAT
            if fn in ("isnan", "isinf", "isfinite"):
                return f"({fn}({x}) != 0)", BOOL
            if fn in ("floor", "ceil"):
                if ty == INT:
                    return code, INT
                t = self.tmp(INT)
                self.check(f"bfa_f2i({fn}({x}), &{t})")
                return t, INT
        self.fail(e, f"call to `{ast.unparse(f)}` is not supported")


def lower(contract, prototype, fn_src, consts):
    tree = ast.parse(fn_src)
    fn = tree.body[0]
    lw = Lowerer(contract, fn, consts)
    lw.infer()
    return lw.gen(prototype)
