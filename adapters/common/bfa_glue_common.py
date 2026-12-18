"""Pieces every language's boundary glue shares, written with bfa_asm.

A glue converts a host runtime's values to the kernel ABI, enforces the
developer-declared input domain (contract["domain"]: ranges, lengths,
NaN/inf), checks equal-length groups, and calls the kernel. These helpers
emit those checks; the runtime-specific parts (type tests, element access,
building results, fallback) stay in each language's glue.

Kernel ABI (see the lowering): scalars in order, a slice as (pointer,
length), and for a non-void function a final pointer to an 8-byte result
slot. The kernel returns 0 (OK) or 1 (FALLBACK) in the low 32 bits.
"""

import math

from bfa_asm import I

INT64_MIN, INT64_MAX = -(1 << 63), (1 << 63) - 1
SLICES = ("slice<bigint>", "slice<f64>", "slice<u8>", "mut_slice<bigint>", "mut_slice<f64>", "mut_slice<u8>")


def int32(f, v):
    """Sign-extend a C `int` (the upper half of the register is undefined)."""
    return f.shifti("sar", f.shifti("shl", v, 32), 32)


def scalar_guard(f, v, d, is_float, fail):
    """Branch to `fail` unless v is inside the declared domain `d`."""
    if not d:
        return
    lo, hi = d.get("min"), d.get("max")
    if is_float:
        if lo is not None and math.isfinite(float(lo)):
            f.fbr("not_ge", v, f.lf(float(lo)), fail)
        if hi is not None and math.isfinite(float(hi)):
            f.fbr("not_le", v, f.lf(float(hi)), fail)
        if d.get("allow_nan") is False:
            f.fbr("uno", v, v, fail)
        if d.get("allow_inf") is False:
            f.fbr("eq", f.fun("abs", v), f.lf(float("inf")), fail)
    else:
        if lo is not None:
            lo = math.ceil(lo)
            if lo > INT64_MAX:
                f.jmp(fail)
            elif lo > INT64_MIN:
                f.bri("lt", v, lo, fail)
        if hi is not None:
            hi = math.floor(hi)
            if hi < INT64_MIN:
                f.jmp(fail)
            elif hi < INT64_MAX:
                f.bri("gt", v, hi, fail)


def has_elem_guard(d):
    return bool(d) and (d.get("min") is not None or d.get("max") is not None
                        or d.get("allow_nan") is False or d.get("allow_inf") is False)


def len_guard(f, n, d, fail):
    if d and d.get("min_len") is not None:
        f.bri("lt", n, int(d["min_len"]), fail)
    if d and d.get("max_len") is not None:
        f.bri("gt", n, int(d["max_len"]), fail)


def loop(f, n, body):
    """for k in range(n): body(k)."""
    k = f.var(I, "k")
    top, end = f.label(), f.label()
    f.li(0, d=k)
    f.place(top)
    f.br("uge", k, n, end)
    body(k)
    f.alui("add", k, 1, d=k)
    f.jmp(top)
    f.place(end)


def equal_len(f, contract, lens, fail):
    """The developer's equal-length groups (contract["equal_len"])."""
    for group in contract.get("equal_len") or []:
        ns = [lens[g] for g in group if g in lens]
        for other in ns[1:]:
            f.br("ne", ns[0], other, fail)


def no_alias(f, params, objs, fail):
    """A sequence passed twice, once to be mutated, would not see its own
    writes the way the source language does: the kernel works on copies."""
    seqs = [(i, p["type"]) for i, p in enumerate(params) if p["type"] in SLICES and p["type"] != "slice<u8>"]
    for a in range(len(seqs)):
        for b in range(a + 1, len(seqs)):
            (i, ti), (j, tj) = seqs[a], seqs[b]
            if ti.startswith("mut") or tj.startswith("mut"):
                f.br("eq", objs[i], objs[j], fail)


def fits(value, bits):
    return -(1 << (bits - 1)) <= value < (1 << (bits - 1))
