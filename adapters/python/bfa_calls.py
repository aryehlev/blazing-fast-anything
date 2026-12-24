"""The calls of a corpus: what the engine sends for them, the arguments of the function, and what can be observed after it.

Where the kernel's parameters are the function's own, the values are the arguments. Else the contract has a layout (see
bfa_shapes), and the arguments are built of the flat values the kernel gets; not all of those are any (`NoFit`).
"""

import struct

import bfa_replay
import bfa_shapes as shapes

NOT_A_CASE = "BFA:NotACase"         # the engine knows it (lab.rs)


def encode(v):
    t = type(v)
    if v is None or t is bool or t is int:
        return v
    if t is float:
        return {"f": struct.unpack("<Q", struct.pack("<d", v))[0]}
    if t is bytes or t is bytearray:
        return {"b": bytes(v).hex()}
    if t is list:
        return [encode(x) for x in v]
    raise TypeError(f"unencodable value of type {t.__name__}")


def decode(j):
    if j is None or isinstance(j, (bool, int)):
        return j
    if isinstance(j, list):
        return [decode(x) for x in j]
    if isinstance(j, dict):
        if "f" in j:
            return struct.unpack("<d", struct.pack("<Q", int(j["f"])))[0]
        if "b" in j:
            return bytes.fromhex(j["b"])
    raise ValueError(f"cannot decode {j!r}")


class Calls:
    """Calls whose arguments are the kernel's parameters."""

    def __init__(self, contract, cases=()):
        self.takes = contract["adapter"]        # what the kernel takes for granted: see `bind` in port/__init__.py
        types = [p["type"] for p in contract["params"]]
        self.changing = [i for i, t in enumerate(types) if t.startswith("mut_slice")]
        self.cases = [[bytearray(decode(a)) if t == "mut_slice<u8>" else decode(a) for a, t in zip(case, types)] for case in cases]

    def fresh(self):
        """Whether every call needs arguments of its own."""
        return bool(self.changing)

    def arguments(self, k):
        """The arguments of a call, and what `after` needs. Only what the function may change is copied."""
        args = self.cases[k]
        if self.changing:
            args = list(args)
            for i in self.changing:
                args[i] = args[i][:]
        return args, None

    def done(self, _):
        """Call this after every call."""

    def after(self, args, _, r, ok, rec):
        """Put into `rec` what the function returned and what its arguments are now."""
        if ok:
            try:
                rec["ret"] = encode(r)
            except TypeError as e:
                rec["error"] = f"BFA:UnencodableResult({e})"
        rec["mut"] = [encode(args[i]) for i in self.changing]


class BuiltCalls(Calls):
    """Calls whose arguments are made of the kernel's parameters."""

    def __init__(self, contract, cases=()):
        self.takes = contract["adapter"]
        self.layout = shapes.Layout(self.takes["layout"])
        self.types = [t for _, t in self.layout.flat()]
        self.changing = any(t.startswith("mut_") for t in self.types)
        self.places = [p for p in self.layout.spec["shapes"] if p.startswith("@")]
        self.cases = [list(map(decode, case)) for case in cases]

    def coded(self, values):
        """Flat values for the engine."""
        return [{"b": bytes(v).hex()} if t.endswith("<u8>") else encode(v) for v, t in zip(values, self.types)]

    def live(self):
        """What the global names that the kernel takes as arguments stand for now."""
        return {p: getattr(*shapes.module_of(p)) for p in self.places}

    @staticmethod
    def let(values):
        for p, v in values.items():
            setattr(*shapes.module_of(p), v)

    def built(self, values):
        """The function's arguments; the values of the globals it reads are put in place, those that were there returned."""
        env, _ = self.layout.build(values)
        kept = self.live()
        self.let({p: env[p] for p in self.places})
        return [env[p] for p in self.layout.params], kept

    def fresh(self):
        return self.changing or bool(self.places)

    def arguments(self, k):
        args, kept = self.built(self.cases[k])
        return args, (kept, bfa_replay.Survey(args + list(self.live().values())))

    def done(self, state):
        self.let(state[0])

    def after(self, args, state, r, ok, rec):
        codes = bfa_replay.Encoder([r if ok else None] + args + list(self.live().values()), before=state[1]).all()
        rec["ret"], rec["mut"] = codes[0], codes[1:]


def of(contract, cases=()):
    return (BuiltCalls if contract["adapter"].get("layout") else Calls)(contract, cases)
