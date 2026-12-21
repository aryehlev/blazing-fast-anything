"""The shared lowering (bfa_lower) with two operations R needs:

    _bfa_nonan(x)        x, a double; the original runs when it is NaN (R
                         compares NaN as NA, and `if (NA)` is an error)
    _bfa_range(x, a, b)  x, an integer; the original runs unless a <= x <= b
                         (R's integers are NA outside [-2^31+1, 2^31-1])

`lower` and `lower_scalar` are bfa_lower's, with this lowerer.
"""

import ast

import bfa_asm as A
import bfa_lower as L
from bfa_asm import F, I


class RLowerer(L.Lowerer):
    def pseudo(self, name, args, e):
        f = self.f
        if name == "_bfa_nonan":
            if len(args) != 1:
                self.fail(e, "_bfa_nonan() takes 1 argument")
            v, ty = self.expr(args[0])
            if ty != L.FLOAT:
                self.fail(e, f"_bfa_nonan() on {ty}")
            f.fbr("uno", v, v, self.fb)
            return v, ty
        if name == "_bfa_range":
            if len(args) != 3:
                self.fail(e, "_bfa_range() takes 3 arguments")
            v, ty = self.as_int(*self.expr(args[0]))
            if ty != L.INT:
                self.fail(e, f"_bfa_range() on {ty}")
            lo, hi = self.int_const(args[1]), self.int_const(args[2])
            if lo is None or hi is None:
                self.fail(e, "_bfa_range() bounds must be integer constants")
            f.bri("lt", v, lo, self.fb)
            f.bri("gt", v, hi, self.fb)
            return v, L.INT
        return super().pseudo(name, args, e)


def _setup(contract, fn_src, consts, target, source, vectors):
    tree = ast.parse(fn_src)
    lw = RLowerer(contract, tree.body[0], consts, target, source)
    lw.vectors = vectors
    sc = lw.scratch = A.Func(A.Module(target), "scratch")
    lw.fb = sc.label()
    for i in lw.params.values():
        if i["seq"]:
            i["ptr"], i["len"] = sc.var(I), sc.var(I)
        else:
            i["v"] = sc.var(F if i["ty"] == L.FLOAT else I)
    lw.infer()
    lw.da = set(lw.vars) - lw.local_names
    return lw


def lower(contract, fn_src, consts, target, source="R"):
    lw = _setup(contract, fn_src, consts, target, source, True)
    try:
        asm = lw.gen()
    except A.VectorSpill:
        if target.avx2:
            raise L.Unsupported("the vector loop needs more registers than there are: no AVX2 version")
        return lower_scalar(contract, fn_src, consts, target, source)
    if target.avx2 and not lw.vectorized:
        raise L.Unsupported("no vector loop here, so nothing for AVX2 to add")
    return asm


def lower_scalar(contract, fn_src, consts, target, source="R"):
    return _setup(contract, fn_src, consts, target, source, False).gen()
