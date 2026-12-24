"""BFA's assembly writer.

The kernel lowering and the CPython boundary glue are both built as programs
over a small typed instruction set with virtual registers, and written out as
GNU-syntax assembly for:

* x86-64 (AT&T syntax, System V calling convention) and AArch64 (AAPCS64);
* Linux (ELF) and macOS (Mach-O).

There is no C compiler anywhere: this module allocates registers (linear
scan over live intervals, extended across loops), lays out the stack frame,
resolves parallel moves for parameters and calls, and prints instructions.
By default only the baseline instruction set of each architecture is used
(SSE2 on x86-64, ARMv8.0 on AArch64): vectors are 128 bits, two f64 or int64
lanes. An x86-64 target with ``simd="avx2"`` makes vectors 256 bits (four
lanes, ymm registers) and writes every SSE instruction in its VEX form, so
the code never mixes legacy SSE with dirty upper halves; ``vzeroupper``
precedes every call and return.

Values are 64-bit integers or pointers (class ``I``) or IEEE doubles
(class ``F``). Comparisons and branches are fused; floating-point
comparisons are false when unordered (NaN), except ``ne`` and the negated
``not_*`` forms, exactly as in Python.
"""

import struct

I, F = "i", "f"

INT_CONDS = ("eq", "ne", "lt", "le", "gt", "ge", "ult", "ule", "ugt", "uge")
NEG_INT = {"eq": "ne", "ne": "eq", "lt": "ge", "ge": "lt", "le": "gt", "gt": "le",
           "ult": "uge", "uge": "ult", "ule": "ugt", "ugt": "ule"}
FLOAT_CONDS = ("lt", "le", "gt", "ge", "eq", "ne", "uno")


def neg_fcond(c):
    """The float condition true exactly when `c` is false (NaN included)."""
    return c[4:] if c.startswith("not_") else "not_" + c


def float_bits(x):
    return struct.unpack("<q", struct.pack("<d", float(x)))[0]


def u64(v):
    return v & 0xFFFFFFFFFFFFFFFF


def s64(v):
    v = u64(v)
    return v - (1 << 64) if v >> 63 else v


class V:
    """A virtual register."""
    __slots__ = ("cls", "n", "hint", "wide")

    def __init__(self, cls, n, hint="", wide=False):
        self.cls, self.n, self.hint, self.wide = cls, n, hint, wide

    def __repr__(self):
        return f"%{self.cls}{self.n}" + (f"<{self.hint}>" if self.hint else "")


class VectorSpill(Exception):
    """Vector code needs more registers than there are: write it scalar."""


class Label:
    __slots__ = ("n",)

    def __init__(self, n):
        self.n = n

    def __repr__(self):
        return f"L{self.n}"


class Target:
    def __init__(self, arch, os, simd=None):
        if arch not in ("x86_64", "aarch64"):
            raise ValueError(f"no assembly writer for {arch}")
        if os not in ("linux", "macos"):
            raise ValueError(f"no assembly writer for {os}")
        if simd not in (None, "baseline", "avx2") or (simd == "avx2" and arch != "x86_64"):
            raise ValueError(f"no {simd} vectors on {arch}")
        self.arch, self.os = arch, os
        self.simd = simd if simd != "baseline" else None

    @property
    def avx2(self):
        return self.simd == "avx2"

    @property
    def lanes(self):
        """f64 or int64 lanes per vector register."""
        return 4 if self.avx2 else 2

    @property
    def unroll(self):
        """Vector registers a vector loop works on per iteration. AArch64 has
        32 of them (x86-64 has 16), so it runs four independent lanes groups
        where x86-64 runs two."""
        return 4 if self.arch == "aarch64" else 2

    @property
    def macho(self):
        return self.os == "macos"

    def sym(self, name):
        return "_" + name if self.macho else name

    @property
    def comment(self):
        return "#" if self.arch == "x86_64" else "//"

    def __repr__(self):
        return f"{self.arch}-{self.os}" + (f"-{self.simd}" if self.simd else "")


# --------------------------------------------------------------------- IR

# Operand roles per opcode: which fields are defined (written) and used.
# Every instruction is a tuple whose first item is the opcode.
def _defs_uses(ins):
    op = ins[0]
    if op in ("li", "lf"):
        return [ins[1]], []
    if op == "fun":  # x86 abs/neg may carry their mask as a fourth operand
        return [ins[2]], list(ins[3:])
    if op in ("mov", "neg", "not", "i2f", "f2i", "fbits", "ibits"):
        return [ins[1]], [ins[2]]
    if op == "fmask":
        return [ins[2]], []
    # 128-bit vectors: two f64 lanes, or two int64 lanes (masks and counters)
    if op == "vld":
        return [ins[1]], [ins[2], ins[3]]
    if op == "vst":
        return [], [ins[1], ins[2], ins[3]]
    if op in ("vsplat", "vnot", "vhsum"):
        return [ins[1]], [ins[2]]
    if op == "vzero":
        return [ins[1]], []
    if op in ("vfop", "vcmp", "vbit", "vint"):
        return [ins[2]], [ins[3], ins[4]]
    if op == "vfun":
        return [ins[2]], list(ins[3:])
    if op in ("alu", "shift", "fop"):
        return [ins[2]], [ins[3], ins[4]]
    if op in ("alui", "shifti", "ovfi"):
        return [ins[2]], [ins[3]]
    if op == "ovf":
        return [ins[2]], [ins[3], ins[4]]
    if op == "neg_ovf":
        return [ins[1]], [ins[2]]
    if op == "divmod":
        return [v for v in (ins[2], ins[3]) if v is not None], [ins[4], ins[5]]
    if op in ("br", "fbr"):
        return [], [ins[2], ins[3]]
    if op == "bri":
        return [], [ins[2]]
    if op in ("set", "fset"):
        return [ins[2]], [ins[3], ins[4]]
    if op == "seti":
        return [ins[2]], [ins[3]]
    if op in ("jmp", "label"):
        return [], []
    if op == "load":
        return [ins[2]], [v for v in (ins[3], ins[4]) if v is not None]
    if op == "store":
        return [], [v for v in (ins[2], ins[3], ins[6]) if v is not None]
    if op in ("addr", "slot"):
        return [ins[1]], []
    if op == "call":
        return ([ins[2]] if ins[2] is not None else []), list(ins[3])
    if op == "ret":
        return [], ([ins[1]] if ins[1] is not None else [])
    raise ValueError(f"unknown opcode {op}")


def _targets(ins):
    op = ins[0]
    if op == "jmp":
        return [ins[1]]
    if op in ("br", "fbr", "bri"):
        return [ins[4]]
    if op in ("ovf", "ovfi"):
        return [ins[5]]
    if op == "neg_ovf":
        return [ins[3]]
    return []


class Func:
    """One function: virtual registers, labels and instructions."""

    def __init__(self, module, name, params=(), ret=None, exported=False, doc=""):
        self.m = module
        self.name = name
        self.exported = exported
        self.doc = doc
        self.code = []
        self.nv = 0
        self.nl = 0
        self.ret_cls = ret
        self.slots = {}
        self.params = [self.var(c, f"arg{k}") for k, c in enumerate(params)]

    # -- values and labels
    def var(self, cls, hint=""):
        assert cls in (I, F)
        v = V(cls, self.nv, hint)
        self.nv += 1
        return v

    def label(self):
        L = Label(self.nl)
        self.nl += 1
        return L

    def _d(self, d, cls):
        return d if d is not None else self.var(cls)

    def emit(self, *ins):
        self.code.append(ins)

    # -- instructions (each returns its destination)
    def li(self, imm, d=None):
        d = self._d(d, I)
        self.emit("li", d, s64(int(imm)))
        return d

    def lf(self, x, d=None):
        d = self._d(d, F)
        self.emit("lf", d, float(x))
        return d

    def mov(self, d, s):
        assert d.cls == s.cls
        if d is not s:
            self.emit("mov", d, s)
        return d

    def copy(self, s):
        return self.mov(self.var(s.cls), s)

    def alu(self, kind, a, b, d=None):
        """add, sub, mul (wrapping), and, or, xor; mul32 is the low 32 bits
        of the product, zero-extended."""
        assert kind in ("add", "sub", "mul", "mul32", "and", "or", "xor") and a.cls == b.cls == I
        d = self._d(d, I)
        self.emit("alu", kind, d, a, b)
        return d

    def alui(self, kind, a, imm, d=None):
        assert kind in ("add", "sub", "mul", "mul32", "and", "or", "xor") and a.cls == I
        d = self._d(d, I)
        self.emit("alui", kind, d, a, s64(int(imm)))
        return d

    def shift(self, kind, a, b, d=None):
        assert kind in ("shl", "sar", "shr")
        d = self._d(d, I)
        self.emit("shift", kind, d, a, b)
        return d

    def shifti(self, kind, a, imm, d=None):
        assert kind in ("shl", "sar", "shr") and 0 <= imm < 64
        d = self._d(d, I)
        self.emit("shifti", kind, d, a, int(imm))
        return d

    def ovf(self, kind, a, b, fail, d=None):
        """d = a <kind> b, jumping to `fail` on signed 64-bit overflow."""
        assert kind in ("add", "sub", "mul")
        d = self._d(d, I)
        self.emit("ovf", kind, d, a, b, fail)
        return d

    def ovfi(self, kind, a, imm, fail, d=None):
        """d = a <kind> imm, jumping to `fail` on signed 64-bit overflow."""
        assert kind in ("add", "sub", "mul")
        d = self._d(d, I)
        self.emit("ovfi", kind, d, a, s64(int(imm)), fail)
        return d

    def neg_ovf(self, a, fail, d=None):
        d = self._d(d, I)
        self.emit("neg_ovf", d, a, fail)
        return d

    def neg(self, a, d=None):
        d = self._d(d, I)
        self.emit("neg", d, a)
        return d

    def not_(self, a, d=None):
        d = self._d(d, I)
        self.emit("not", d, a)
        return d

    def divmod(self, a, b, signed=True, q=None, r=None):
        """Truncating division. The caller excludes b == 0 and MIN / -1."""
        self.emit("divmod", signed, q, r, a, b)
        return q, r

    def fop(self, kind, a, b, d=None):
        assert kind in ("add", "sub", "mul", "div") and a.cls == b.cls == F
        d = self._d(d, F)
        self.emit("fop", kind, d, a, b)
        return d

    def fun(self, kind, a, d=None):
        assert kind in ("neg", "abs", "sqrt") and a.cls == F
        d = self._d(d, F)
        self.emit("fun", kind, d, a)
        return d

    # -- vectors: SSE2 / Advanced SIMD (both the architecture's baseline), or
    # AVX2 on an x86-64 target that asks for it; `Target.lanes` per register
    def vvar(self, hint=""):
        v = self.var(F, hint)
        v.wide = True
        return v

    def vld(self, base, index, disp=0, d=None):
        """`lanes` f64 at base + 8*index + disp (no alignment needed)."""
        d = d or self.vvar()
        self.emit("vld", d, base, index, disp)
        return d

    def vst(self, base, index, src, disp=0):
        self.emit("vst", base, index, src, disp)

    def vsplat(self, a, d=None):
        assert a.cls == F and not a.wide
        d = d or self.vvar()
        self.emit("vsplat", d, a)
        return d

    def vzero(self, d=None):
        d = d or self.vvar()
        self.emit("vzero", d)
        return d

    def vfop(self, kind, a, b, d=None):
        assert kind in ("add", "sub", "mul", "div") and a.wide and b.wide
        d = d or self.vvar()
        self.emit("vfop", kind, d, a, b)
        return d

    def vfun(self, kind, a, d=None):
        assert kind in ("abs", "neg") and a.wide
        d = d or self.vvar()
        self.emit("vfun", kind, d, a)
        return d

    def vcmp(self, cond, a, b, d=None):
        """Per lane: all ones where `a cond b` holds (Python's NaN rules), else zero."""
        assert cond in ("lt", "le", "gt", "ge", "eq", "ne") and a.wide and b.wide
        d = d or self.vvar()
        self.emit("vcmp", cond, d, a, b)
        return d

    def vbit(self, kind, a, b, d=None):
        assert kind in ("and", "or")
        d = d or self.vvar()
        self.emit("vbit", kind, d, a, b)
        return d

    def vnot(self, a, d=None):
        d = d or self.vvar()
        self.emit("vnot", d, a)
        return d

    def vint(self, kind, a, b, d=None):
        """int64 lanes: add or sub (a mask is -1 where true, so sub counts)."""
        assert kind in ("add", "sub")
        d = d or self.vvar()
        self.emit("vint", kind, d, a, b)
        return d

    def vhsum(self, a, d=None):
        """The sum of the two int64 lanes, as an integer."""
        d = self._d(d, I)
        self.emit("vhsum", d, a)
        return d

    def i2f(self, a, d=None):
        d = self._d(d, F)
        self.emit("i2f", d, a)
        return d

    def f2i(self, a, d=None):
        """Truncation toward zero. The caller excludes NaN and out-of-range values."""
        d = self._d(d, I)
        self.emit("f2i", d, a)
        return d

    def fbits(self, a, d=None):
        d = self._d(d, I)
        self.emit("fbits", d, a)
        return d

    def ibits(self, a, d=None):
        d = self._d(d, F)
        self.emit("ibits", d, a)
        return d

    def br(self, cond, a, b, L):
        assert cond in INT_CONDS and a.cls == b.cls == I
        self.emit("br", cond, a, b, L)

    def bri(self, cond, a, imm, L):
        assert cond in INT_CONDS and a.cls == I
        self.emit("bri", cond, a, s64(int(imm)), L)

    def fbr(self, cond, a, b, L):
        assert neg_fcond(neg_fcond(cond)) == cond and cond.replace("not_", "") in FLOAT_CONDS
        self.emit("fbr", cond, a, b, L)

    def set(self, cond, a, b, d=None):
        d = self._d(d, I)
        self.emit("set", cond, d, a, b)
        return d

    def seti(self, cond, a, imm, d=None):
        d = self._d(d, I)
        self.emit("seti", cond, d, a, s64(int(imm)))
        return d

    def fset(self, cond, a, b, d=None):
        d = self._d(d, I)
        self.emit("fset", cond, d, a, b)
        return d

    def jmp(self, L):
        self.emit("jmp", L)

    def place(self, L):
        self.emit("label", L)

    def load(self, kind, base, index=None, scale=1, disp=0, d=None):
        """kind: i64, i32 (sign-extended), u32, u8, f64."""
        assert kind in ("i64", "i32", "u32", "u8", "f64") and scale in (1, 2, 4, 8)
        d = self._d(d, F if kind == "f64" else I)
        self.emit("load", kind, d, base, index, scale, int(disp))
        return d

    def store(self, kind, base, src, index=None, scale=1, disp=0):
        assert kind in ("i64", "i32", "u8", "f64") and scale in (1, 2, 4, 8)
        self.emit("store", kind, base, index, scale, int(disp), src)

    def addr(self, ref, d=None):
        """ref: ("ext", symbol) for external data, ("data", name) for this
        module's data, ("func", name) for one of its functions."""
        d = self._d(d, I)
        self.emit("addr", d, ref)
        return d

    def call(self, sym, args=(), ret=None, local=False):
        """Call `sym` with the C calling convention; ret: None, I or F."""
        d = self.var(ret) if ret else None
        self.emit("call", (sym, local), d, tuple(args))
        return d

    def ret(self, v=None):
        self.emit("ret", v)

    def slot(self, size, align=8):
        """The address of `size` bytes in this function's stack frame."""
        d = self.var(I, "slot")
        self.slots[d.n] = (size, align)
        self.emit("slot", d)
        return d


# --------------------------------------------------------------- clean-up

VECTOR = {"vld", "vsplat", "vzero", "vfop", "vfun", "vcmp", "vbit", "vnot", "vint", "vhsum"}
PURE = {"li", "lf", "fmask", "mov", "alu", "alui", "shift", "shifti", "fop", "fun", "i2f", "fbits", "ibits",
        "set", "seti", "fset", "load", "addr", "slot", "neg", "not"} | VECTOR
# Pure and unable to trap wherever they run: free to move out of a loop.
HOISTABLE = PURE - {"load", "vld"}
WRITES = {"store", "vst", "call"}


def optimize(f):
    """Use immediates for operands that are constants, drop dead definitions,
    fold `t = op(...); v = t` into `v = op(...)`, and move loop-invariant
    work out of loops."""
    if f.m.t.arch == "aarch64":
        # |a - b| is one instruction, FABD, which the architecture defines as
        # FPAbs(FPSub(a, b)): the same single rounding, so the same bits.
        defs, uses = {}, {}
        for ins in f.code:
            d, u = _defs_uses(ins)
            for v in d:
                defs[v.n] = defs.get(v.n, 0) + 1
            for v in u:
                if isinstance(v, V):
                    uses[v.n] = uses.get(v.n, 0) + 1
        code = []
        for ins in f.code:
            prev = code[-1] if code else None
            if ins[0] in ("fun", "vfun") and ins[1] == "abs" and len(ins) == 4 and prev is not None \
                    and prev[0] == ("fop" if ins[0] == "fun" else "vfop") and prev[1] == "sub" \
                    and prev[2].n == ins[3].n and defs.get(prev[2].n) == 1 and uses.get(prev[2].n) == 1:
                code[-1] = (prev[0], "abd", ins[2], prev[3], prev[4])
                continue
            code.append(ins)
        f.code = code
    if f.m.t.arch == "x86_64":
        # abs/neg are a bitwise and/xor with a sign mask: make the mask its
        # own value so that a loop computes it once
        code = []
        for ins in f.code:
            if ins[0] in ("fun", "vfun") and ins[1] in ("abs", "neg") and len(ins) == 4:
                m = f.vvar("mask") if ins[0] == "vfun" else f.var(F, "mask")  # a vector's mask never spills
                code.append(("fmask", ins[1], m))
                ins = ins + (m,)
            code.append(ins)
        f.code = code
    consts, ndefs = {}, {}
    for ins in f.code:
        for v in _defs_uses(ins)[0]:
            ndefs[v.n] = ndefs.get(v.n, 0) + 1
        if ins[0] == "li":
            consts[ins[1].n] = ins[2]
    imm = {n: x for n, x in consts.items() if ndefs.get(n) == 1}
    code = []
    for ins in f.code:
        op = ins[0]
        if op in ("alu", "ovf") and ins[1] in ("add", "sub", "mul", "mul32", "and", "or", "xor"):
            kind, d, a, b = ins[1], ins[2], ins[3], ins[4]
            if b.n not in imm and a.n in imm and kind != "sub":
                a, b = b, a
            # AArch64 encodes only small add/sub immediates; any other constant
            # stays in a register, where a loop can keep it
            cheap = f.m.t.arch == "x86_64" or (kind in ("add", "sub") and b.n in imm and -4095 <= imm[b.n] <= 4095)
            if b.n in imm and cheap and (op == "alu" or kind in ("add", "sub", "mul")):
                ins = ("alui", kind, d, a, imm[b.n]) if op == "alu" else ("ovfi", kind, d, a, imm[b.n], ins[5])
        code.append(ins)
    f.code = code
    while True:
        uses = {}
        for ins in f.code:
            for v in _defs_uses(ins)[1]:
                uses[v.n] = uses.get(v.n, 0) + 1
        before = len(f.code)
        f.code = [ins for ins in f.code
                  if not (ins[0] in PURE and all(uses.get(v.n, 0) == 0 for v in _defs_uses(ins)[0]))]
        if len(f.code) == before:
            break
    defs = {}
    for ins in f.code:
        for v in _defs_uses(ins)[0]:
            defs[v.n] = defs.get(v.n, 0) + 1
    uses = {}
    for ins in f.code:
        for v in _defs_uses(ins)[1]:
            uses[v.n] = uses.get(v.n, 0) + 1
    out = []
    for ins in f.code:
        if ins[0] == "mov" and out:
            d, s = ins[1], ins[2]
            prev = out[-1]
            pd = _defs_uses(prev)[0]
            if (len(pd) == 1 and pd[0] is s and defs.get(s.n) == 1 and uses.get(s.n) == 1
                    and prev[0] not in ("divmod", "slot") and s.cls == d.cls and s.wide == d.wide):
                out[-1] = _redirect(prev, s, d)
                continue
        out.append(ins)
    f.code = out
    _hoist(f)


def _hoist(f):
    """Loop-invariant code motion. A loop is a label and the last branch back
    to it, entered only by falling into the label. An instruction in it moves
    to just before the label when its result is defined nowhere else and no
    operand is written in the loop. Arithmetic cannot trap, so it may move
    from anywhere in the loop. A load moves only from a loop that stores and
    calls nothing, and only if the first iteration reaches it before any
    branch: the code before the label runs only when that iteration does."""
    code = f.code
    ndefs = {v.n: 1 for v in f.params}
    for ins in code:
        for v in _defs_uses(ins)[0]:
            ndefs[v.n] = ndefs.get(v.n, 0) + 1
    moved = True
    while moved:
        moved = False
        where = {ins[1].n: i for i, ins in enumerate(code) if ins[0] == "label"}
        loops = {}
        for i, ins in enumerate(code):
            for L in _targets(ins):
                if where[L.n] <= i:
                    loops[where[L.n]] = max(loops.get(where[L.n], i), i)
        for h, e in sorted(loops.items(), key=lambda he: he[1] - he[0]):  # innermost first
            if any(h <= where[L.n] <= e for i, ins in enumerate(code) if not h <= i <= e
                   for L in _targets(ins)):
                continue  # entered by a jump
            inside = {v.n for ins in code[h:e + 1] for v in _defs_uses(ins)[0]}
            writes = any(ins[0] in WRITES for ins in code[h:e + 1])
            straight = True
            i = h + 1
            while i <= e:
                ins = code[i]
                d, u = _defs_uses(ins)
                if ((ins[0] in HOISTABLE or (ins[0] == "load" and straight and not writes))
                        and len(d) == 1 and ndefs[d[0].n] == 1 and all(v.n not in inside for v in u)):
                    code.insert(h, code.pop(i))
                    h += 1
                    inside.discard(d[0].n)
                    moved = True
                elif _targets(ins) or ins[0] in ("ret", "call"):
                    straight = False
                i += 1
            if moved:
                break


def _redirect(ins, old, new):
    return tuple(new if x is old else x for x in ins)



class Module:
    """Functions and data making one assembly file."""

    def __init__(self, target, title=""):
        self.t = target
        self.title = title
        self.funcs = []
        self.data = []
        self._strings = {}

    def func(self, name, params=(), ret=None, exported=False, doc=""):
        f = Func(self, name, params, ret, exported, doc)
        self.funcs.append(f)
        return f

    def zeros(self, name, size):
        self.data.append((name, [("space", size)]))
        return name

    def table(self, name, items):
        """items: ("quad", int) | ("long", int) | ("space", n) | ("addr", ref)."""
        self.data.append((name, items))
        return name

    def cstring(self, s):
        if s not in self._strings:
            name = f"str{len(self._strings)}"
            self._strings[s] = name
            self.data.append((name, [("asciz", s)]))
        return self._strings[s]

    def emit(self):
        w = _X86 if self.t.arch == "x86_64" else _ARM
        c = self.t.comment
        out = []
        if self.title:
            out += [f"{c} {line}".rstrip() for line in self.title.splitlines()]
        out.append("\t.text")
        for f in self.funcs:
            out += w(self.t, f).emit()
        if self.data:
            out.append("\t.data")
            for name, items in self.data:
                out.append("\t.p2align\t3")
                out.append(f"{self.data_sym(name)}:")
                for it in items:
                    out.append(self._item(it))
        if not self.t.macho:
            out.append('\t.section\t.note.GNU-stack,"",@progbits')
        return "\n".join(out) + "\n"

    def data_sym(self, name):
        return self.t.sym(f"bfa_d_{name}")

    def func_sym(self, name):
        return self.t.sym(name)

    def ref(self, r):
        kind, name = r
        if kind == "data":
            return self.data_sym(name)
        if kind == "func":
            return self.func_sym(name)
        return self.t.sym(name)

    def _item(self, it):
        k = it[0]
        if k == "quad":
            return f"\t.quad\t{s64(it[1])}"
        if k == "long":
            return f"\t.long\t{it[1]}"
        if k == "space":
            return f"\t.space\t{it[1]}"
        if k == "addr":
            return f"\t.quad\t{self.ref(it[1])}"
        if k == "asciz":
            esc = "".join(ch if 32 <= ord(ch) < 127 and ch not in '"\\' else f"\\{ord(ch):03o}"
                          for ch in it[1].encode("utf-8").decode("latin-1"))
            return f'\t.asciz\t"{esc}"'
        raise ValueError(it)


# ---------------------------------------------------------- allocation

class _Alloc:
    """Linear-scan register allocation over live intervals."""

    def __init__(self, f, pools, arg_regs, clobbers=None):
        self.f = f
        code = f.code
        defs, uses = {}, {}
        vregs = {}
        labels = {}
        for i, ins in enumerate(code):
            if ins[0] == "label":
                labels[ins[1].n] = i
            d, u = _defs_uses(ins)
            for v in d:
                defs.setdefault(v.n, []).append(i)
                vregs[v.n] = v
            for v in u:
                uses.setdefault(v.n, []).append(i)
                vregs[v.n] = v
        for v in f.params:
            defs.setdefault(v.n, []).insert(0, -1)
            vregs[v.n] = v
        for n in uses:
            if n not in defs:
                raise AssertionError(f"{f.name}: {vregs[n]} is used but never defined")
        back = []
        for i, ins in enumerate(code):
            for L in _targets(ins):
                if L.n not in labels:
                    raise AssertionError(f"{f.name}: label {L} is never placed")
                if labels[L.n] <= i:
                    back.append((labels[L.n], i))
        iv = {}
        for n, v in vregs.items():
            ps = defs.get(n, []) + uses.get(n, [])
            d = defs.get(n, [])
            temp = len(d) == 1 and d[0] >= 0 and all(u > d[0] for u in uses.get(n, []))
            iv[n] = [min(ps), max(ps), temp]
        changed = True
        while changed:
            changed = False
            for h, j in back:
                for n, (s, e, temp) in iv.items():
                    if e < h or s > j:
                        continue
                    if temp and s > h and e <= j:
                        continue
                    ns, ne = min(s, h), max(e, j)
                    if (ns, ne) != (s, e):
                        iv[n] = [ns, ne, temp]
                        changed = True
        self.calls = [i for i, ins in enumerate(code) if ins[0] == "call"]
        # registers an instruction uses implicitly: no value read or written
        # there, or live across it, may be kept in them
        special = [(i, clobbers[ins[0]]) for i, ins in enumerate(code) if clobbers and ins[0] in clobbers]
        self.iv = iv
        self.vregs = vregs
        self.loc = {}
        self.spills = 0
        self.used_callee = set()
        hint = {}
        counts = {I: 0, F: 0}
        for v in f.params:
            regs = arg_regs[v.cls]
            if counts[v.cls] < len(regs):
                hint[v.n] = regs[counts[v.cls]]
            counts[v.cls] += 1
        active = []
        free = {cls: list(p["caller"]) + list(p["callee"]) for cls, p in pools.items()}
        for n in sorted(iv, key=lambda n: (iv[n][0], n)):
            s, e, _ = iv[n]
            v = vregs[n]
            dying = set()
            for item in list(active):
                # A value last read here may share its register with the value
                # defined here: every instruction reads its operands first.
                if item[0] < s or (item[0] == s and item[2] < s):
                    active.remove(item)
                    if not isinstance(self.loc[item[1]], tuple):
                        free[vregs[item[1]].cls].append(self.loc[item[1]])
                        if item[0] == s:
                            dying.add(self.loc[item[1]])
            # x86 is two-address: the result is best in its first operand's
            # register and worst in another operand's
            first = None
            if 0 <= s < len(code):
                u = _defs_uses(code[s])[1]
                if u and u[0].n in self.loc:
                    first = self.loc[u[0].n]
            crosses = any(s < c < e for c in self.calls)
            if v.wide and crosses:
                # AAPCS64 preserves only the low half of v8-v15 across a call
                raise VectorSpill(f"{f.name}: a vector would live across a call")
            pool = pools[v.cls]
            ok = pool["callee"] if crosses else list(pool["caller"]) + list(pool["callee"])
            banned = set()
            for c, regs in special:
                if s <= c <= e:
                    banned |= regs
            ok = [r for r in ok if r not in banned]
            cands = [r for r in ok if r in free[v.cls]]
            if not crosses and hint.get(n) in cands:
                reg = hint[n]
            elif not crosses:
                cands.sort(key=lambda r: (r in pool["callee"], r != first, r in dying, ok.index(r)))
                reg = cands[0] if cands else None
            else:
                reg = cands[0] if cands else None
            if reg is None:
                if v.wide:
                    raise VectorSpill(f"{f.name}: not enough registers for the vectors")
                self.loc[n] = ("slot", self.spills)
                self.spills += 1
                continue
            free[v.cls].remove(reg)
            self.loc[n] = reg
            if reg in pool["callee"]:
                self.used_callee.add(reg)
            active.append((e, n, s))


def _parallel_move(moves, emit_move, scratch_for):
    """moves: [(dst, src)] where each is a register name or ("slot", k)
    and destinations are distinct. Emits moves so every destination gets its
    source's original value; cycles are broken with a scratch register."""
    pending = [(d, s) for d, s in moves if d != s]
    while pending:
        srcs = [s for _, s in pending]
        for k, (d, s) in enumerate(pending):
            if d not in srcs:
                emit_move(d, s)
                pending.pop(k)
                break
        else:
            d, s = pending[0]
            tmp = scratch_for(d)
            emit_move(tmp, d)
            pending = [(dd, tmp if ss == d else ss) for dd, ss in pending]


# ----------------------------------------------------------------- x86-64

X86_R32 = {"rax": "eax", "rbx": "ebx", "rcx": "ecx", "rdx": "edx", "rsi": "esi", "rdi": "edi",
           "rbp": "ebp", "rsp": "esp", **{f"r{k}": f"r{k}d" for k in range(8, 16)}}
X86_R8 = {"rax": "al", "rbx": "bl", "rcx": "cl", "rdx": "dl", "rsi": "sil", "rdi": "dil",
          "rbp": "bpl", **{f"r{k}": f"r{k}b" for k in range(8, 16)}}
X86_JCC = {"eq": "e", "ne": "ne", "lt": "l", "le": "le", "gt": "g", "ge": "ge",
           "ult": "b", "ule": "be", "ugt": "a", "uge": "ae"}


class _Writer:
    def __init__(self, t, f):
        self.t = t
        self.f = f
        self.m = f.m
        self.out = []
        self.labels = {}

    def lab(self, L):
        pre = "L" if self.t.macho else ".L"
        return f"{pre}{self.f.name}_{L.n}" if isinstance(L, Label) else f"{pre}{self.f.name}_{L}"

    def w(self, s):
        self.out.append("\t" + s)

    def header(self, align):
        f, t = self.f, self.t
        sym = self.m.func_sym(f.name)
        out = []
        if f.doc:
            out += [f"{t.comment} {line}".rstrip() for line in f.doc.splitlines()]
        if f.exported == "weak":  # a program may hold it more than once: the linker keeps one
            out += [f"\t.globl\t{sym}", f"\t.weak_definition\t{sym}"] if t.macho else [f"\t.weak\t{sym}"]
        elif f.exported:
            out.append(f"\t.globl\t{sym}")
        if not t.macho:
            out.append(f"\t.type\t{sym},@function")
        out.append(f"\t.p2align\t{align}")
        out.append(f"{sym}:")
        return out

    def footer(self):
        if self.t.macho:
            return []
        sym = self.m.func_sym(self.f.name)
        return [f"\t.size\t{sym}, .-{sym}"]


# Every SSE instruction the x86-64 writer uses, for AVX targets: True if its
# legacy form reads and writes its last operand, which the VEX form takes
# twice (as first source and destination). Register-only, all of them.
SSE_VEX = {"addsd": True, "subsd": True, "mulsd": True, "divsd": True, "sqrtsd": True, "andpd": True,
           "orpd": True, "xorpd": True, "xorps": True, "unpcklpd": True, "pcmpeqd": True, "psllq": True,
           "psrlq": True, "paddq": True, "psubq": True, "cmppd": True, "cvtsi2sdq": True,
           "movsd": False, "movapd": False, "movupd": False, "movq": False, "ucomisd": False,
           "cvttsd2siq": False, "pshufd": False}


def _vex(line):
    """The VEX form of one SSE instruction (other instructions unchanged)."""
    mn, _, rest = line.partition("\t")
    if mn not in SSE_VEX or (mn == "movq" and "%xmm" not in rest):
        if "%xmm" in rest and not mn.startswith("v"):
            raise AssertionError(f"no VEX form for {line!r}")
        return line
    if SSE_VEX[mn]:
        ops = rest.split(", ")
        assert all(o.startswith(("%", "$")) for o in ops), line
        rest = ", ".join(ops + [ops[-1]])
    elif mn == "movsd":
        assert "(" in rest, line  # register-to-register moves are movapd
    return f"v{mn}\t{rest}"


def _y(r):
    return "ymm" + r[3:]


class _X86(_Writer):
    INT = {"caller": ["rsi", "rdi", "r8", "r9", "rdx", "rcx"], "callee": ["rbx", "r12", "r13", "r14", "r15", "rbp"]}
    # divide uses rdx:rax, variable shifts take their count in cl
    CLOBBERS = {"divmod": {"rdx"}, "shift": {"rcx"}}
    FLT = {"caller": [f"xmm{k}" for k in range(13)], "callee": []}
    ARGS = {I: ["rdi", "rsi", "rdx", "rcx", "r8", "r9"], F: [f"xmm{k}" for k in range(8)]}

    def w(self, s):
        s = s.replace(",\t", ", ")  # an immediate written as part of the mnemonic
        self.out.append("\t" + (_vex(s) if self.t.avx2 else s))

    def emit(self):
        f = self.f
        a = _Alloc(f, {I: self.INT, F: self.FLT}, self.ARGS, self.CLOBBERS)
        self.a = a
        # 256-bit code leaves the upper halves dirty: clean them before any
        # code that may use legacy SSE (a callee, or the caller on return)
        self.vzu = self.t.avx2 and any(ins[0] in VECTOR for ins in f.code)
        # frame: [rsp+0 .. spills*8) spill slots, then local slots
        off = a.spills * 8
        self.slot_off = {}
        for n, (size, align) in sorted(f.slots.items()):
            off = (off + align - 1) // align * align
            self.slot_off[n] = off
            off += size
        pushes = [r for r in ["rbx", "rbp", "r12", "r13", "r14", "r15"] if r in a.used_callee]
        frame = (off + 15) // 16 * 16
        if a.calls or frame:
            if (len(pushes) * 8 + frame) % 16 != 8:
                frame += 8
        self.frame, self.pushes = frame, pushes
        self.epi = self.lab("epilogue")
        body = self.out
        for r in pushes:
            self.w(f"pushq\t%{r}")
        if frame:
            self.w(f"subq\t${frame}, %rsp")
        # parameters: incoming registers -> allocated locations
        moves, counts = [], {I: 0, F: 0}
        for v in f.params:
            regs = self.ARGS[v.cls]
            k = counts[v.cls]
            counts[v.cls] += 1
            if k >= len(regs):
                raise ValueError(f"{f.name}: too many {v.cls} parameters")
            if v.n in a.loc:
                moves.append((a.loc[v.n], regs[k]))
        _parallel_move(moves, self.move_loc, lambda d: "r11" if not str(d).startswith("xmm") else "xmm15")
        for ins in f.code:
            getattr(self, "op_" + ins[0])(*ins[1:])
        self.out.append(f"{self.epi}:")
        if self.vzu:
            self.w("vzeroupper")
        if frame:
            self.w(f"addq\t${frame}, %rsp")
        for r in reversed(pushes):
            self.w(f"popq\t%{r}")
        self.w("ret")
        return self.header(4) + body + self.footer()

    # -- locations
    def slot_mem(self, k):
        return f"{k * 8}(%rsp)" if k else "(%rsp)"

    def is_x(self, r):
        return isinstance(r, str) and r.startswith("xmm")

    def move_loc(self, d, s):
        """Move between registers and spill slots (never memory to memory)."""
        if d == s:
            return
        if isinstance(d, tuple):
            src = s
            self.w(f"movsd\t%{src}, {self.slot_mem(d[1])}" if self.is_x(src) else f"movq\t%{src}, {self.slot_mem(d[1])}")
        elif isinstance(s, tuple):
            self.w(f"movsd\t{self.slot_mem(s[1])}, %{d}" if self.is_x(d) else f"movq\t{self.slot_mem(s[1])}, %{d}")
        elif self.is_x(d):
            self.w(f"movapd\t%{s}, %{d}")
        else:
            self.w(f"movq\t%{s}, %{d}")

    def src(self, v, scratch):
        loc = self.a.loc[v.n]
        if isinstance(loc, tuple):
            self.move_loc(scratch, loc)
            return scratch
        return loc

    def dst(self, v, scratch):
        loc = self.a.loc[v.n]
        return scratch if isinstance(loc, tuple) else loc

    def done(self, v, reg):
        loc = self.a.loc[v.n]
        if isinstance(loc, tuple):
            self.move_loc(loc, reg)

    def imm32(self, x):
        return -(1 << 31) <= x < (1 << 31)

    def load_imm(self, reg, x):
        if x == 0:
            self.w(f"xorl\t%{X86_R32[reg]}, %{X86_R32[reg]}")
        elif self.imm32(x):
            self.w(f"movq\t${x}, %{reg}")
        elif 0 <= x < (1 << 32):
            self.w(f"movl\t${x}, %{X86_R32[reg]}")
        else:
            self.w(f"movabsq\t${x}, %{reg}")

    # -- ops
    def op_li(self, d, x):
        r = self.dst(d, "rax")
        self.load_imm(r, x)
        self.done(d, r)

    def op_lf(self, d, x):
        r = self.dst(d, "xmm13")
        bits = float_bits(x)
        if bits == 0:
            self.w(f"xorpd\t%{r}, %{r}")
        else:
            self.load_imm("rax", bits)
            self.w(f"movq\t%rax, %{r}")
        self.done(d, r)

    def op_mov(self, d, s):
        ld, ls = self.a.loc[d.n], self.a.loc[s.n]
        if d.wide and self.t.avx2:  # vectors never spill
            if ld != ls:
                self.w(f"vmovapd\t%{_y(ls)}, %{_y(ld)}")
        elif isinstance(ld, tuple) and isinstance(ls, tuple):
            t = "xmm13" if d.cls == F else "rax"
            self.move_loc(t, ls)
            self.move_loc(ld, t)
        else:
            self.move_loc(ld, ls)

    def two(self, op, d, a, b, commutative, fl=False):
        """d = a op b with the two-operand form `op b, d`."""
        mv = "movapd" if fl else "movq"
        ra = self.src(a, "xmm14" if fl else "r10")
        rb = self.src(b, "xmm15" if fl else "r11")
        rd = self.dst(d, "xmm14" if fl else "rax")
        if fl and self.t.avx2 and SSE_VEX.get(op):  # VEX has a separate destination
            self.out.append(f"\tv{op}\t%{rb}, %{ra}, %{rd}")
        elif rd != rb:
            if rd != ra:
                self.w(f"{mv}\t%{ra}, %{rd}")
            self.w(f"{op}\t%{rb}, %{rd}")
        elif commutative:
            self.w(f"{op}\t%{ra}, %{rd}")
        else:
            t = "xmm13" if fl else "rax"
            self.w(f"{mv}\t%{ra}, %{t}")
            self.w(f"{op}\t%{rb}, %{t}")
            self.w(f"{mv}\t%{t}, %{rd}")
        self.done(d, rd)

    ALU = {"add": ("addq", True), "sub": ("subq", False), "mul": ("imulq", True),
           "and": ("andq", True), "or": ("orq", True), "xor": ("xorq", True)}

    def op_alu(self, kind, d, a, b):
        if kind == "mul32":
            ra, rb = self.src(a, "r10"), self.src(b, "r11")
            rd = self.dst(d, "rax")
            if rd == rb:
                self.w(f"imull\t%{X86_R32[ra]}, %{X86_R32[rd]}")
            else:
                if rd != ra:
                    self.w(f"movl\t%{X86_R32[ra]}, %{X86_R32[rd]}")
                self.w(f"imull\t%{X86_R32[rb]}, %{X86_R32[rd]}")
            self.done(d, rd)
            return
        op, comm = self.ALU[kind]
        self.two(op, d, a, b, comm)

    def op_alui(self, kind, d, a, x):
        ra = self.src(a, "r10")
        rd = self.dst(d, "rax")
        if kind == "mul32":  # the low 32 bits of the product, zero-extended
            u = x & 0xFFFFFFFF  # only the low 32 bits matter; the immediate is signed
            x32 = u - (1 << 32) if u >= 1 << 31 else u
            self.w(f"imull\t${x32}, %{X86_R32[ra]}, %{X86_R32[rd]}")
            self.done(d, rd)
            return
        op, _ = self.ALU[kind]
        if kind == "and" and x == 0xFFFFFFFF:
            self.w(f"movl\t%{X86_R32[ra]}, %{X86_R32[rd]}")  # zero-extends
        elif not self.imm32(x):
            self.load_imm("r11", x)
            if rd != ra:
                self.w(f"movq\t%{ra}, %{rd}")
            self.w(f"{op}\t%r11, %{rd}")
        elif kind == "mul":
            self.w(f"imulq\t${x}, %{ra}, %{rd}")
        else:
            if rd != ra:
                self.w(f"movq\t%{ra}, %{rd}")
            self.w(f"{op}\t${x}, %{rd}")
        self.done(d, rd)

    SH = {"shl": "shlq", "sar": "sarq", "shr": "shrq"}

    def op_shift(self, kind, d, a, b):
        rb = self.src(b, "rcx")
        if rb != "rcx":
            self.w(f"movq\t%{rb}, %rcx")
        ra = self.src(a, "r10")
        rd = self.dst(d, "rax")
        if rd != ra:
            self.w(f"movq\t%{ra}, %{rd}")
        self.w(f"{self.SH[kind]}\t%cl, %{rd}")
        self.done(d, rd)

    def op_shifti(self, kind, d, a, k):
        ra = self.src(a, "r10")
        rd = self.dst(d, "rax")
        if rd != ra:
            self.w(f"movq\t%{ra}, %{rd}")
        if k:
            self.w(f"{self.SH[kind]}\t${k}, %{rd}")
        self.done(d, rd)

    def op_ovf(self, kind, d, a, b, L):
        op, comm = self.ALU[kind]
        self.two(op, d, a, b, comm)
        # mov/store after the operation leave the flags alone
        self.w(f"jo\t{self.lab(L)}")

    def op_ovfi(self, kind, d, a, x, L):
        ra = self.src(a, "r10")
        rd = self.dst(d, "rax")
        if not self.imm32(x):
            self.load_imm("r11", x)
            if rd != ra:
                self.w(f"movq\t%{ra}, %{rd}")
            self.w(f"{self.ALU[kind][0]}\t%r11, %{rd}")
        elif kind == "mul":
            self.w(f"imulq\t${x}, %{ra}, %{rd}")
        else:
            if rd != ra:
                self.w(f"movq\t%{ra}, %{rd}")
            self.w(f"{self.ALU[kind][0]}\t${x}, %{rd}")
        self.done(d, rd)
        self.w(f"jo\t{self.lab(L)}")

    def op_neg_ovf(self, d, a, L):
        ra = self.src(a, "r10")
        rd = self.dst(d, "rax")
        if rd != ra:
            self.w(f"movq\t%{ra}, %{rd}")
        self.w(f"negq\t%{rd}")
        self.done(d, rd)
        self.w(f"jo\t{self.lab(L)}")

    def op_neg(self, d, a):
        ra = self.src(a, "r10")
        rd = self.dst(d, "rax")
        if rd != ra:
            self.w(f"movq\t%{ra}, %{rd}")
        self.w(f"negq\t%{rd}")
        self.done(d, rd)

    def op_not(self, d, a):
        ra = self.src(a, "r10")
        rd = self.dst(d, "rax")
        if rd != ra:
            self.w(f"movq\t%{ra}, %{rd}")
        self.w(f"notq\t%{rd}")
        self.done(d, rd)

    def op_divmod(self, signed, q, r, a, b):
        ra = self.src(a, "rax")
        if ra != "rax":
            self.w(f"movq\t%{ra}, %rax")
        rb = self.src(b, "r10")
        if signed:
            self.w("cqto")
            self.w(f"idivq\t%{rb}")
        else:
            self.w("xorl\t%edx, %edx")
            self.w(f"divq\t%{rb}")
        if r is not None:
            self.move_loc(self.a.loc[r.n], "rdx")
        if q is not None:
            self.move_loc(self.a.loc[q.n], "rax")

    FOP = {"add": ("addsd", True), "sub": ("subsd", False), "mul": ("mulsd", True), "div": ("divsd", False)}

    def op_fop(self, kind, d, a, b):
        op, comm = self.FOP[kind]
        self.two(op, d, a, b, comm, fl=True)

    def op_fmask(self, kind, d):
        r = self.dst(d, "xmm13")
        self.sign_mask(kind, r, d.wide)
        self.done(d, r)

    def sign_mask(self, kind, r, wide=False):
        # the sign bit (neg) or every other bit (abs), made without memory
        if wide and self.t.avx2:
            y = _y(r)
            self.w(f"vpcmpeqd\t%{y}, %{y}, %{y}")
            self.w(f"vpsllq\t$63, %{y}, %{y}" if kind == "neg" else f"vpsrlq\t$1, %{y}, %{y}")
            return
        self.w(f"pcmpeqd\t%{r}, %{r}")
        self.w(f"psllq\t$63, %{r}" if kind == "neg" else f"psrlq\t$1, %{r}")

    def op_fun(self, kind, d, a, m=None):
        ra = self.src(a, "xmm14")
        rd = self.dst(d, "xmm14")
        if kind == "sqrt":
            self.w(f"sqrtsd\t%{ra}, %{rd}")
        else:
            op = "xorpd" if kind == "neg" else "andpd"
            if m is None:
                rm = "xmm13"
                self.sign_mask(kind, rm)
            else:
                rm = self.src(m, "xmm13")
            if rd == rm:  # the mask's last use: the result may take its register
                self.w(f"{op}\t%{ra}, %{rd}")
            else:
                if rd != ra:
                    self.w(f"movapd\t%{ra}, %{rd}")
                self.w(f"{op}\t%{rm}, %{rd}")
        self.done(d, rd)

    # -- vectors: SSE2, two f64 or int64 lanes per xmm register; with AVX2,
    # four per ymm register, in three-operand form
    VFOP = {"add": ("addpd", True), "sub": ("subpd", False), "mul": ("mulpd", True), "div": ("divpd", False)}
    # cmppd predicates; gt/ge swap the operands. NEQ is true on NaN, as `!=` is.
    VCMP = {"lt": (1, False), "le": (2, False), "gt": (1, True), "ge": (2, True), "eq": (0, False), "ne": (4, False)}

    def three(self, op, d, a, b):
        """AVX2: d = a op b on ymm registers (`op b, a, d`)."""
        rd, ra, rb = (_y(self.a.loc[v.n]) for v in (d, a, b))
        self.w(f"{op}\t%{rb}, %{ra}, %{rd}")

    def op_vld(self, d, base, index, disp):
        rd = self.dst(d, None)
        if self.t.avx2:
            self.w(f"vmovupd\t{self.mem(base, index, 8, disp)}, %{_y(rd)}")
            return
        self.w(f"movupd\t{self.mem(base, index, 8, disp)}, %{rd}")

    def op_vst(self, base, index, src, disp):
        rs = self.src(src, None)
        if self.t.avx2:
            self.w(f"vmovupd\t%{_y(rs)}, {self.mem(base, index, 8, disp)}")
            return
        self.w(f"movupd\t%{rs}, {self.mem(base, index, 8, disp)}")

    def op_vsplat(self, d, a):
        ra = self.src(a, "xmm14")
        rd = self.dst(d, None)
        if self.t.avx2:
            self.w(f"vbroadcastsd\t%{ra}, %{_y(rd)}")
            return
        if rd != ra:
            self.w(f"movapd\t%{ra}, %{rd}")
        self.w(f"unpcklpd\t%{rd}, %{rd}")

    def op_vzero(self, d):
        rd = self.dst(d, None)
        if self.t.avx2:
            self.w(f"vxorpd\t%{_y(rd)}, %{_y(rd)}, %{_y(rd)}")
            return
        self.w(f"xorpd\t%{rd}, %{rd}")

    def op_vfop(self, kind, d, a, b):
        op, comm = self.VFOP[kind]
        if self.t.avx2:
            return self.three("v" + op, d, a, b)
        self.two(op, d, a, b, comm, fl=True)

    def op_vfun(self, kind, d, a, m=None):
        if self.t.avx2:
            if m is None:
                self.sign_mask(kind, "xmm13", True)
                rm = "ymm13"
            else:
                rm = _y(self.a.loc[m.n])
            ra, rd = _y(self.a.loc[a.n]), _y(self.a.loc[d.n])
            self.w(f"{'vxorpd' if kind == 'neg' else 'vandpd'}\t%{rm}, %{ra}, %{rd}")
            return
        self.op_fun(kind, d, a, m)  # and/xor with the sign mask works on every lane

    def op_vcmp(self, cond, d, a, b):
        imm, swap = self.VCMP[cond]
        if swap:
            a, b = b, a
        if self.t.avx2:
            return self.three(f"vcmppd\t${imm},", d, a, b)
        self.two(f"cmppd\t${imm},", d, a, b, cond in ("eq", "ne"), fl=True)

    def op_vbit(self, kind, d, a, b):
        if self.t.avx2:
            return self.three({"and": "vandpd", "or": "vorpd"}[kind], d, a, b)
        self.two({"and": "andpd", "or": "orpd"}[kind], d, a, b, True, fl=True)

    def op_vnot(self, d, a):
        ra = self.src(a, None)
        rd = self.dst(d, None)
        if self.t.avx2:
            self.w("vpcmpeqd\t%ymm13, %ymm13, %ymm13")
            self.w(f"vxorpd\t%ymm13, %{_y(ra)}, %{_y(rd)}")
            return
        self.w("pcmpeqd\t%xmm13, %xmm13")
        if rd != ra:
            self.w(f"movapd\t%{ra}, %{rd}")
        self.w(f"xorpd\t%xmm13, %{rd}")

    def op_vint(self, kind, d, a, b):
        if self.t.avx2:
            return self.three({"add": "vpaddq", "sub": "vpsubq"}[kind], d, a, b)
        self.two({"add": "paddq", "sub": "psubq"}[kind], d, a, b, kind == "add", fl=True)

    def op_vhsum(self, d, a):
        ra = self.src(a, None)
        rd = self.dst(d, "rax")
        if self.t.avx2:
            # fold the upper 128 bits onto the lower, then the two lanes left
            self.w(f"vextracti128\t$1, %{_y(ra)}, %xmm13")
            self.w(f"vpaddq\t%{ra}, %xmm13, %xmm13")
            ra = "xmm13"
        self.w(f"pshufd\t$0x4e, %{ra}, %xmm14")
        self.w(f"movq\t%{ra}, %{rd}")
        self.w("movq\t%xmm14, %r11")
        self.w(f"addq\t%r11, %{rd}")
        self.done(d, rd)

    def op_i2f(self, d, a):
        ra = self.src(a, "r10")
        rd = self.dst(d, "xmm14")
        self.w(f"xorps\t%{rd}, %{rd}")
        self.w(f"cvtsi2sdq\t%{ra}, %{rd}")
        self.done(d, rd)

    def op_f2i(self, d, a):
        ra = self.src(a, "xmm14")
        rd = self.dst(d, "rax")
        self.w(f"cvttsd2siq\t%{ra}, %{rd}")
        self.done(d, rd)

    def op_fbits(self, d, a):
        ra = self.src(a, "xmm14")
        rd = self.dst(d, "rax")
        self.w(f"movq\t%{ra}, %{rd}")
        self.done(d, rd)

    def op_ibits(self, d, a):
        ra = self.src(a, "r10")
        rd = self.dst(d, "xmm14")
        self.w(f"movq\t%{ra}, %{rd}")
        self.done(d, rd)

    def cmp(self, a, b):
        ra = self.src(a, "r10")
        rb = self.src(b, "r11")
        self.w(f"cmpq\t%{rb}, %{ra}")

    def cmpi(self, a, x):
        ra = self.src(a, "r10")
        if self.imm32(x):
            self.w(f"cmpq\t${x}, %{ra}")
        else:
            self.load_imm("r11", x)
            self.w(f"cmpq\t%r11, %{ra}")

    def op_br(self, cond, a, b, L):
        self.cmp(a, b)
        self.w(f"j{X86_JCC[cond]}\t{self.lab(L)}")

    def op_bri(self, cond, a, x, L):
        self.cmpi(a, x)
        self.w(f"j{X86_JCC[cond]}\t{self.lab(L)}")

    def fcmp(self, cond, a, b):
        """ucomisd so that the condition reads as `above`/`above-or-equal`."""
        base = cond.replace("not_", "")
        ra = self.src(a, "xmm14")
        rb = self.src(b, "xmm15")
        if base in ("lt", "le"):
            self.w(f"ucomisd\t%{ra}, %{rb}")
        elif base == "uno":
            self.w(f"ucomisd\t%{ra}, %{ra}")
        else:
            self.w(f"ucomisd\t%{rb}, %{ra}")

    def op_fbr(self, cond, a, b, L):
        self.fcmp(cond, a, b)
        t = self.lab(L)
        jcc = {"gt": "ja", "ge": "jae", "lt": "ja", "le": "jae", "not_gt": "jbe", "not_ge": "jb",
               "not_lt": "jbe", "not_le": "jb", "uno": "jp", "not_uno": "jnp"}
        if cond in jcc:
            self.w(f"{jcc[cond]}\t{t}")
        elif cond in ("eq", "not_ne"):
            skip = self.lab(f"s{len(self.out)}")
            self.w(f"jp\t{skip}")
            self.w(f"je\t{t}")
            self.out.append(f"{skip}:")
        else:  # ne, not_eq: unequal or unordered
            self.w(f"jp\t{t}")
            self.w(f"jne\t{t}")

    def setcc(self, cc, d):
        rd = self.dst(d, "rax")
        self.w(f"set{cc}\t%{X86_R8[rd]}")
        self.w(f"movzbl\t%{X86_R8[rd]}, %{X86_R32[rd]}")
        self.done(d, rd)

    def op_set(self, cond, d, a, b):
        self.cmp(a, b)
        self.setcc(X86_JCC[cond], d)

    def op_seti(self, cond, d, a, x):
        self.cmpi(a, x)
        self.setcc(X86_JCC[cond], d)

    def op_fset(self, cond, d, a, b):
        self.fcmp(cond, a, b)
        base = cond.replace("not_", "")
        rd = self.dst(d, "rax")
        if base in ("eq", "ne"):
            if base == "eq":
                self.w("sete\t%al")
                self.w("setnp\t%r11b")
                self.w("andb\t%r11b, %al")
            else:
                self.w("setne\t%al")
                self.w("setp\t%r11b")
                self.w("orb\t%r11b, %al")
            self.w(f"movzbl\t%al, %{X86_R32[rd]}")
        else:
            cc = {"gt": "a", "ge": "ae", "lt": "a", "le": "ae", "uno": "p"}[base]
            self.w(f"set{cc}\t%{X86_R8[rd]}")
            self.w(f"movzbl\t%{X86_R8[rd]}, %{X86_R32[rd]}")
        if cond.startswith("not_"):
            self.w(f"xorl\t$1, %{X86_R32[rd]}")
        self.done(d, rd)

    def op_jmp(self, L):
        self.w(f"jmp\t{self.lab(L)}")

    def op_label(self, L):
        self.out.append(f"{self.lab(L)}:")

    def mem(self, base, index, scale, disp, sb="r10", si="r11"):
        rb = self.src(base, sb)
        d = str(disp) if disp else ""
        if index is None:
            return f"{d}(%{rb})"
        ri = self.src(index, si)
        return f"{d}(%{rb},%{ri},{scale})"

    def op_load(self, kind, d, base, index, scale, disp):
        m = self.mem(base, index, scale, disp)
        if kind == "f64":
            rd = self.dst(d, "xmm14")
            self.w(f"movsd\t{m}, %{rd}")
        else:
            rd = self.dst(d, "rax")
            ins = {"i64": f"movq\t{m}, %{rd}", "i32": f"movslq\t{m}, %{rd}",
                   "u32": f"movl\t{m}, %{X86_R32[rd]}", "u8": f"movzbl\t{m}, %{X86_R32[rd]}"}[kind]
            self.w(ins)
        self.done(d, rd)

    def op_store(self, kind, base, index, scale, disp, src):
        m = self.mem(base, index, scale, disp)
        if kind == "f64":
            rs = self.src(src, "xmm14")
            self.w(f"movsd\t%{rs}, {m}")
        else:
            rs = self.src(src, "rax")
            ins = {"i64": f"movq\t%{rs}, {m}", "i32": f"movl\t%{X86_R32[rs]}, {m}",
                   "u8": f"movb\t%{X86_R8[rs]}, {m}"}[kind]
            self.w(ins)

    def op_addr(self, d, ref):
        rd = self.dst(d, "rax")
        sym = self.m.ref(ref)
        if ref[0] == "ext":
            self.w(f"movq\t{sym}@GOTPCREL(%rip), %{rd}")
        else:
            self.w(f"leaq\t{sym}(%rip), %{rd}")
        self.done(d, rd)

    def op_slot(self, d):
        rd = self.dst(d, "rax")
        off = self.slot_off[d.n]
        self.w(f"leaq\t{off}(%rsp), %{rd}" if off else f"movq\t%rsp, %{rd}")
        self.done(d, rd)

    def op_call(self, target, d, args):
        sym, local = target
        moves, counts = [], {I: 0, F: 0}
        for v in args:
            regs = self.ARGS[v.cls]
            k = counts[v.cls]
            counts[v.cls] += 1
            if k >= len(regs):
                raise ValueError(f"call to {sym}: too many {v.cls} arguments")
            moves.append((regs[k], self.a.loc[v.n]))
        _parallel_move(moves, self.move_loc, lambda r: "xmm15" if self.is_x(r) else "r11")
        name = self.m.func_sym(sym) if local else self.t.sym(sym)
        if not local and not self.t.macho:
            name += "@PLT"
        if self.vzu:
            self.w("vzeroupper")  # no vector is live across a call
        self.w(f"call\t{name}")
        if d is not None:
            self.move_loc(self.a.loc[d.n], "xmm0" if d.cls == F else "rax")

    def op_ret(self, v):
        if v is not None:
            self.move_loc("xmm0" if v.cls == F else "rax", self.a.loc[v.n])
        self.w(f"jmp\t{self.epi}")


# ----------------------------------------------------------------- AArch64

ARM_CC = {"eq": "eq", "ne": "ne", "lt": "lt", "le": "le", "gt": "gt", "ge": "ge",
          "ult": "lo", "ule": "ls", "ugt": "hi", "uge": "hs"}
ARM_FCC = {"gt": "gt", "ge": "ge", "lt": "mi", "le": "ls", "eq": "eq", "ne": "ne", "uno": "vs",
           "not_gt": "le", "not_ge": "lt", "not_lt": "pl", "not_le": "hi", "not_eq": "ne",
           "not_ne": "eq", "not_uno": "vc"}


class _ARM(_Writer):
    INT = {"caller": [f"x{k}" for k in range(15)], "callee": [f"x{k}" for k in range(19, 29)]}
    FLT = {"caller": [f"d{k}" for k in list(range(8)) + list(range(16, 29))], "callee": [f"d{k}" for k in range(8, 16)]}
    ARGS = {I: [f"x{k}" for k in range(8)], F: [f"d{k}" for k in range(8)]}

    def emit(self):
        f = self.f
        a = _Alloc(f, {I: self.INT, F: self.FLT}, self.ARGS)
        self.a = a
        saves = sorted(a.used_callee, key=lambda r: (r[0], int(r[1:])))
        off = len(saves) * 8
        self.spill_base = off
        off += a.spills * 8
        self.slot_off = {}
        for n, (size, align) in sorted(f.slots.items()):
            off = (off + align - 1) // align * align
            self.slot_off[n] = off
            off += size
        frame = (off + 15) // 16 * 16
        self.has_frame = bool(a.calls or frame)
        self.frame, self.saves = frame, saves
        self.epi = self.lab("epilogue")
        if self.has_frame:
            self.w("stp\tx29, x30, [sp, #-16]!")
            self.w("mov\tx29, sp")
            if frame:
                self.sp_adjust("sub", frame)
            for k, r in enumerate(saves):
                self.w(f"str\t{r}, [sp, #{k * 8}]")
        moves, counts = [], {I: 0, F: 0}
        for v in f.params:
            regs = self.ARGS[v.cls]
            k = counts[v.cls]
            counts[v.cls] += 1
            if k >= len(regs):
                raise ValueError(f"{f.name}: too many {v.cls} parameters")
            if v.n in a.loc:
                moves.append((a.loc[v.n], regs[k]))
        _parallel_move(moves, self.move_loc, lambda d: "d31" if str(d).startswith("d") else "x17")
        for ins in f.code:
            getattr(self, "op_" + ins[0])(*ins[1:])
        self.out.append(f"{self.epi}:")
        if self.has_frame:
            for k, r in enumerate(saves):
                self.w(f"ldr\t{r}, [sp, #{k * 8}]")
            self.w("mov\tsp, x29")
            self.w("ldp\tx29, x30, [sp], #16")
        self.w("ret")
        return self.header(2) + self.out + self.footer()

    def sp_adjust(self, op, n):
        if n < 4096:
            self.w(f"{op}\tsp, sp, #{n}")
        else:
            self.load_imm("x16", n)
            self.w(f"{op}\tsp, sp, x16")

    def is_d(self, r):
        return isinstance(r, str) and r.startswith("d")

    def slot_addr(self, k):
        return self.spill_base + k * 8

    def move_loc(self, d, s):
        if d == s:
            return
        if isinstance(d, tuple):
            self.w(f"str\t{s}, [sp, #{self.slot_addr(d[1])}]")
        elif isinstance(s, tuple):
            self.w(f"ldr\t{d}, [sp, #{self.slot_addr(s[1])}]")
        elif self.is_d(d) and self.is_d(s):
            self.w(f"fmov\t{d}, {s}")
        elif not self.is_d(d) and not self.is_d(s):
            self.w(f"mov\t{d}, {s}")
        else:
            self.w(f"fmov\t{d}, {s}")

    def src(self, v, scratch):
        loc = self.a.loc[v.n]
        if isinstance(loc, tuple):
            self.move_loc(scratch, loc)
            return scratch
        return loc

    def dst(self, v, scratch):
        loc = self.a.loc[v.n]
        return scratch if isinstance(loc, tuple) else loc

    def done(self, v, reg):
        loc = self.a.loc[v.n]
        if isinstance(loc, tuple):
            self.move_loc(loc, reg)

    def load_imm(self, reg, x):
        x = u64(x)
        if x == 0:
            self.w(f"mov\t{reg}, #0")
            return
        halves = [(x >> (16 * k)) & 0xFFFF for k in range(4)]
        if halves.count(0xFFFF) > halves.count(0):
            first = True
            for k, h in enumerate(halves):
                if h == 0xFFFF:
                    continue
                if first:
                    self.w(f"movn\t{reg}, #{(~h) & 0xFFFF}, lsl #{16 * k}")
                    first = False
                else:
                    self.w(f"movk\t{reg}, #{h}, lsl #{16 * k}")
            if first:
                self.w(f"movn\t{reg}, #0")
        else:
            first = True
            for k, h in enumerate(halves):
                if h == 0:
                    continue
                self.w(f"{'movz' if first else 'movk'}\t{reg}, #{h}, lsl #{16 * k}")
                first = False

    def op_li(self, d, x):
        r = self.dst(d, "x15")
        self.load_imm(r, x)
        self.done(d, r)

    def op_lf(self, d, x):
        r = self.dst(d, "d29")
        bits = float_bits(x)
        if bits == 0:
            self.w(f"fmov\t{r}, xzr")
        else:
            self.load_imm("x16", bits)
            self.w(f"fmov\t{r}, x16")
        self.done(d, r)

    def op_mov(self, d, s):
        ld, ls = self.a.loc[d.n], self.a.loc[s.n]
        if d.wide:
            if ld != ls:
                self.w(f"mov\t{self.b16(ld)}, {self.b16(ls)}")
            return
        if isinstance(ld, tuple) and isinstance(ls, tuple):
            t = "d29" if d.cls == F else "x15"
            self.move_loc(t, ls)
            self.move_loc(ld, t)
        else:
            self.move_loc(ld, ls)

    ALU = {"add": "add", "sub": "sub", "mul": "mul", "and": "and", "or": "orr", "xor": "eor"}

    def op_alu(self, kind, d, a, b):
        ra, rb = self.src(a, "x16"), self.src(b, "x17")
        rd = self.dst(d, "x15")
        if kind == "mul32":  # writing a w register zero-extends
            self.w(f"mul\tw{rd[1:]}, w{ra[1:]}, w{rb[1:]}")
        else:
            self.w(f"{self.ALU[kind]}\t{rd}, {ra}, {rb}")
        self.done(d, rd)

    def op_alui(self, kind, d, a, x):
        ra = self.src(a, "x16")
        rd = self.dst(d, "x15")
        if kind in ("add", "sub") and -4095 <= x <= 4095:
            op = kind if x >= 0 else ("sub" if kind == "add" else "add")
            self.w(f"{op}\t{rd}, {ra}, #{abs(x)}")
        elif kind == "mul32":
            self.load_imm("x17", x & 0xFFFFFFFF)
            self.w(f"mul\tw{rd[1:]}, w{ra[1:]}, w17")
        else:
            self.load_imm("x17", x)
            self.w(f"{self.ALU[kind]}\t{rd}, {ra}, x17")
        self.done(d, rd)

    SH = {"shl": "lsl", "sar": "asr", "shr": "lsr"}

    def op_shift(self, kind, d, a, b):
        ra, rb = self.src(a, "x16"), self.src(b, "x17")
        rd = self.dst(d, "x15")
        self.w(f"{self.SH[kind]}\t{rd}, {ra}, {rb}")
        self.done(d, rd)

    def op_shifti(self, kind, d, a, k):
        ra = self.src(a, "x16")
        rd = self.dst(d, "x15")
        if k:
            self.w(f"{self.SH[kind]}\t{rd}, {ra}, #{k}")
        elif rd != ra:
            self.w(f"mov\t{rd}, {ra}")
        self.done(d, rd)

    def op_ovf(self, kind, d, a, b, L):
        ra, rb = self.src(a, "x16"), self.src(b, "x17")
        rd = self.dst(d, "x15")
        t = self.lab(L)
        if kind == "mul":
            lo = rd if rd not in (ra, rb) else "x15"
            self.w(f"mul\t{lo}, {ra}, {rb}")
            self.w(f"smulh\tx17, {ra}, {rb}")
            self.w(f"cmp\tx17, {lo}, asr #63")
            self.w(f"b.ne\t{t}")
            if rd != lo:
                self.w(f"mov\t{rd}, {lo}")
        else:
            self.w(f"{kind}s\t{rd}, {ra}, {rb}")
            self.w(f"b.vs\t{t}")
        self.done(d, rd)

    def op_ovfi(self, kind, d, a, x, L):
        if kind in ("add", "sub") and -4095 <= x <= 4095:
            ra = self.src(a, "x16")
            rd = self.dst(d, "x15")
            op = kind if x >= 0 else ("sub" if kind == "add" else "add")
            self.w(f"{op}s\t{rd}, {ra}, #{abs(x)}")
            self.w(f"b.vs\t{self.lab(L)}")
            self.done(d, rd)
            return
        ra = self.src(a, "x16")
        rd = self.dst(d, "x15")
        self.load_imm("x17", x)
        t = self.lab(L)
        if kind == "mul":
            lo = "x15" if rd == ra else rd
            self.w(f"mul\t{lo}, {ra}, x17")
            self.w(f"smulh\tx17, {ra}, x17")
            self.w(f"cmp\tx17, {lo}, asr #63")
            self.w(f"b.ne\t{t}")
            if rd != lo:
                self.w(f"mov\t{rd}, {lo}")
        else:
            self.w(f"{kind}s\t{rd}, {ra}, x17")
            self.w(f"b.vs\t{t}")
        self.done(d, rd)

    def op_neg_ovf(self, d, a, L):
        ra = self.src(a, "x16")
        rd = self.dst(d, "x15")
        self.w(f"negs\t{rd}, {ra}")
        self.w(f"b.vs\t{self.lab(L)}")
        self.done(d, rd)

    def op_neg(self, d, a):
        ra = self.src(a, "x16")
        rd = self.dst(d, "x15")
        self.w(f"neg\t{rd}, {ra}")
        self.done(d, rd)

    def op_not(self, d, a):
        ra = self.src(a, "x16")
        rd = self.dst(d, "x15")
        self.w(f"mvn\t{rd}, {ra}")
        self.done(d, rd)

    def op_divmod(self, signed, q, r, a, b):
        ra, rb = self.src(a, "x16"), self.src(b, "x17")
        if ra != "x16":
            self.w(f"mov\tx16, {ra}")
        if rb != "x17":
            self.w(f"mov\tx17, {rb}")
        self.w(f"{'sdiv' if signed else 'udiv'}\tx15, x16, x17")
        self.w("msub\tx16, x15, x17, x16")
        if q is not None:
            self.move_loc(self.a.loc[q.n], "x15")
        if r is not None:
            self.move_loc(self.a.loc[r.n], "x16")

    def op_fop(self, kind, d, a, b):
        ra, rb = self.src(a, "d30"), self.src(b, "d31")
        rd = self.dst(d, "d29")
        self.w(f"f{kind}\t{rd}, {ra}, {rb}")
        self.done(d, rd)

    # -- vectors: Advanced SIMD, two f64 or int64 lanes per v register
    @staticmethod
    def v(r):
        return "v" + r[1:] + ".2d"

    @staticmethod
    def b16(r):
        return "v" + r[1:] + ".16b"

    # x16 = base + 8*index, kept while nothing could have changed it: the
    # loads of one unrolled vector iteration share it.
    addr = None

    def w(self, s):
        # Only an instruction whose first operand is a SIMD&FP register
        # (and that does not write back an address) leaves x0-x30 as they were.
        first = s.partition("\t")[2].split(",")[0].strip()
        if not (first[:1] in ("v", "q", "d") and first[1:2].isdigit()) or "!" in s or "]," in s:
            self.addr = None
        self.out.append("\t" + s)

    def vaddr(self, base, index, disp):
        rb, ri = self.src(base, "x16"), self.src(index, "x17")
        if self.addr != (rb, ri):
            self.w(f"add\tx16, {rb}, {ri}, lsl #3")
            self.addr = (rb, ri) if "x16" not in (rb, ri) else None
        return f"[x16, #{disp}]" if disp else "[x16]"

    def op_vld(self, d, base, index, disp):
        rd = self.dst(d, None)
        self.w(f"ldr\tq{rd[1:]}, {self.vaddr(base, index, disp)}")

    def op_vst(self, base, index, src, disp):
        rs = self.src(src, None)
        self.w(f"str\tq{rs[1:]}, {self.vaddr(base, index, disp)}")

    def op_vsplat(self, d, a):
        ra = self.src(a, "d30")
        rd = self.dst(d, None)
        self.w(f"dup\t{self.v(rd)}, v{ra[1:]}.d[0]")

    def op_vzero(self, d):
        rd = self.dst(d, None)
        self.w(f"movi\t{self.v(rd)}, #0")

    def op_vfop(self, kind, d, a, b):
        ra, rb, rd = self.src(a, None), self.src(b, None), self.dst(d, None)
        self.w(f"f{kind}\t{self.v(rd)}, {self.v(ra)}, {self.v(rb)}")

    def op_vfun(self, kind, d, a):
        ra, rd = self.src(a, None), self.dst(d, None)
        self.w(f"f{kind}\t{self.v(rd)}, {self.v(ra)}")

    def op_vcmp(self, cond, d, a, b):
        ra, rb, rd = self.src(a, None), self.src(b, None), self.dst(d, None)
        # fcmgt/fcmge/fcmeq are false on NaN; `!=` is their complement
        op, x, y = {"gt": ("fcmgt", ra, rb), "ge": ("fcmge", ra, rb), "lt": ("fcmgt", rb, ra),
                    "le": ("fcmge", rb, ra), "eq": ("fcmeq", ra, rb), "ne": ("fcmeq", ra, rb)}[cond]
        self.w(f"{op}\t{self.v(rd)}, {self.v(x)}, {self.v(y)}")
        if cond == "ne":
            self.w(f"mvn\t{self.b16(rd)}, {self.b16(rd)}")

    def op_vbit(self, kind, d, a, b):
        ra, rb, rd = self.src(a, None), self.src(b, None), self.dst(d, None)
        self.w(f"{'and' if kind == 'and' else 'orr'}\t{self.b16(rd)}, {self.b16(ra)}, {self.b16(rb)}")

    def op_vnot(self, d, a):
        ra, rd = self.src(a, None), self.dst(d, None)
        self.w(f"mvn\t{self.b16(rd)}, {self.b16(ra)}")

    def op_vint(self, kind, d, a, b):
        ra, rb, rd = self.src(a, None), self.src(b, None), self.dst(d, None)
        self.w(f"{kind}\t{self.v(rd)}, {self.v(ra)}, {self.v(rb)}")

    def op_vhsum(self, d, a):
        ra = self.src(a, None)
        rd = self.dst(d, "x15")
        self.w(f"addp\td31, {self.v(ra)}")
        self.w(f"fmov\t{rd}, d31")
        self.done(d, rd)

    def op_fun(self, kind, d, a):
        ra = self.src(a, "d30")
        rd = self.dst(d, "d29")
        self.w(f"f{kind}\t{rd}, {ra}")
        self.done(d, rd)

    def op_i2f(self, d, a):
        ra = self.src(a, "x16")
        rd = self.dst(d, "d29")
        self.w(f"scvtf\t{rd}, {ra}")
        self.done(d, rd)

    def op_f2i(self, d, a):
        ra = self.src(a, "d30")
        rd = self.dst(d, "x15")
        self.w(f"fcvtzs\t{rd}, {ra}")
        self.done(d, rd)

    def op_fbits(self, d, a):
        ra = self.src(a, "d30")
        rd = self.dst(d, "x15")
        self.w(f"fmov\t{rd}, {ra}")
        self.done(d, rd)

    def op_ibits(self, d, a):
        ra = self.src(a, "x16")
        rd = self.dst(d, "d29")
        self.w(f"fmov\t{rd}, {ra}")
        self.done(d, rd)

    def cmp(self, a, b):
        ra, rb = self.src(a, "x16"), self.src(b, "x17")
        self.w(f"cmp\t{ra}, {rb}")

    def cmpi(self, a, x):
        ra = self.src(a, "x16")
        if 0 <= x <= 4095:
            self.w(f"cmp\t{ra}, #{x}")
        elif -4095 <= x < 0:
            self.w(f"cmn\t{ra}, #{-x}")
        else:
            self.load_imm("x17", x)
            self.w(f"cmp\t{ra}, x17")

    def op_br(self, cond, a, b, L):
        self.cmp(a, b)
        self.w(f"b.{ARM_CC[cond]}\t{self.lab(L)}")

    def op_bri(self, cond, a, x, L):
        self.cmpi(a, x)
        self.w(f"b.{ARM_CC[cond]}\t{self.lab(L)}")

    def fcmp(self, a, b):
        ra, rb = self.src(a, "d30"), self.src(b, "d31")
        self.w(f"fcmp\t{ra}, {rb}")

    def op_fbr(self, cond, a, b, L):
        self.fcmp(a, b)
        self.w(f"b.{ARM_FCC[cond]}\t{self.lab(L)}")

    def op_set(self, cond, d, a, b):
        self.cmp(a, b)
        rd = self.dst(d, "x15")
        self.w(f"cset\t{rd}, {ARM_CC[cond]}")
        self.done(d, rd)

    def op_seti(self, cond, d, a, x):
        self.cmpi(a, x)
        rd = self.dst(d, "x15")
        self.w(f"cset\t{rd}, {ARM_CC[cond]}")
        self.done(d, rd)

    def op_fset(self, cond, d, a, b):
        self.fcmp(a, b)
        rd = self.dst(d, "x15")
        self.w(f"cset\t{rd}, {ARM_FCC[cond]}")
        self.done(d, rd)

    def op_jmp(self, L):
        self.w(f"b\t{self.lab(L)}")

    def op_label(self, L):
        self.addr = None
        self.out.append(f"{self.lab(L)}:")

    SIZE = {"i64": 8, "u32": 4, "i32": 4, "u8": 1, "f64": 8}

    def mem(self, kind, base, index, scale, disp):
        size = self.SIZE[kind]
        rb = self.src(base, "x16")
        if index is not None:
            ri = self.src(index, "x17")
            sh = {1: 0, 2: 1, 4: 2, 8: 3}[scale]
            if disp == 0 and sh in (0, {8: 3, 4: 2, 1: 0}[size]):
                return f"[{rb}, {ri}" + (f", lsl #{sh}]" if sh else "]")
            self.w(f"add\tx16, {rb}, {ri}" + (f", lsl #{sh}" if sh else ""))
            rb = "x16"
        if disp == 0:
            return f"[{rb}]"
        if 0 < disp and disp % size == 0 and disp // size < 4096:
            return f"[{rb}, #{disp}]"
        if -256 <= disp < 256:
            return f"[{rb}, #{disp}]"
        self.load_imm("x17", disp)
        self.w(f"add\tx16, {rb}, x17")
        return "[x16]"

    def op_load(self, kind, d, base, index, scale, disp):
        m = self.mem(kind, base, index, scale, disp)
        unscaled = "[" in m and "#" in m and int(m.split("#")[1].rstrip("]")) < 0
        if kind == "f64":
            rd = self.dst(d, "d29")
            self.w(f"{'ldur' if unscaled else 'ldr'}\t{rd}, {m}")
        else:
            rd = self.dst(d, "x15")
            w = "w" + rd[1:]
            op = {"i64": ("ldr", rd), "i32": ("ldrsw", rd), "u32": ("ldr", w), "u8": ("ldrb", w)}[kind]
            name = op[0] if not unscaled else {"ldr": "ldur", "ldrsw": "ldursw", "ldrb": "ldurb"}[op[0]]
            self.w(f"{name}\t{op[1]}, {m}")
        self.done(d, rd)

    def op_store(self, kind, base, index, scale, disp, src):
        rs = self.src(src, "d29" if kind == "f64" else "x15")
        m = self.mem(kind, base, index, scale, disp)
        unscaled = "#" in m and int(m.split("#")[1].rstrip("]")) < 0
        if kind in ("f64", "i64"):
            self.w(f"{'stur' if unscaled else 'str'}\t{rs}, {m}")
        else:
            w = "w" + rs[1:]
            op = {"i32": "str", "u8": "strb"}[kind]
            if unscaled:
                op = {"str": "stur", "strb": "sturb"}[op]
            self.w(f"{op}\t{w}, {m}")

    def op_addr(self, d, ref):
        rd = self.dst(d, "x15")
        sym = self.m.ref(ref)
        if ref[0] == "ext":
            if self.t.macho:
                self.w(f"adrp\t{rd}, {sym}@GOTPAGE")
                self.w(f"ldr\t{rd}, [{rd}, {sym}@GOTPAGEOFF]")
            else:
                self.w(f"adrp\t{rd}, :got:{sym}")
                self.w(f"ldr\t{rd}, [{rd}, :got_lo12:{sym}]")
        elif self.t.macho:
            self.w(f"adrp\t{rd}, {sym}@PAGE")
            self.w(f"add\t{rd}, {rd}, {sym}@PAGEOFF")
        else:
            self.w(f"adrp\t{rd}, {sym}")
            self.w(f"add\t{rd}, {rd}, :lo12:{sym}")
        self.done(d, rd)

    def op_slot(self, d):
        rd = self.dst(d, "x15")
        off = self.slot_off[d.n]
        if off < 4096:
            self.w(f"add\t{rd}, sp, #{off}")
        else:
            self.load_imm("x17", off)
            self.w(f"add\t{rd}, sp, x17")
        self.done(d, rd)

    def op_call(self, target, d, args):
        sym, local = target
        moves, counts = [], {I: 0, F: 0}
        for v in args:
            regs = self.ARGS[v.cls]
            k = counts[v.cls]
            counts[v.cls] += 1
            if k >= len(regs):
                raise ValueError(f"call to {sym}: too many {v.cls} arguments")
            moves.append((regs[k], self.a.loc[v.n]))
        _parallel_move(moves, self.move_loc, lambda r: "d31" if self.is_d(r) else "x17")
        name = self.m.func_sym(sym) if local else self.t.sym(sym)
        self.w(f"bl\t{name}")
        if d is not None:
            self.move_loc(self.a.loc[d.n], "d0" if d.cls == F else "x0")

    def op_ret(self, v):
        if v is not None:
            self.move_loc("d0" if v.cls == F else "x0", self.a.loc[v.n])
        self.w(f"b\t{self.epi}")
