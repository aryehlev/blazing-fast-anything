"""Every operator, built-in function and use of a sequence that the kernels know, with edge values of every kind, against Python.

    python3 adapters/python/tests/test_tables.py [part/parts]

Each line of the tables below becomes small functions, one for every kind of its names: `A // B` one of two ints, one of an int
and a float, and so on. Names in capitals are attributes of an object in one version of the function and plain parameters in
another, because those go through different code (bfa_struct.py and bfa_lower.py). Of every function one call is recorded, and
its kernel is built with its glue. Then the native function and the original get every combination of the values here: both have
to return the same, raise the same and leave the same in their arguments. What BFA declines is left out, and counted.

Without an argument all parts run, one for each processor.
"""

import array
import copy
import importlib
import itertools
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import warnings

os.environ["BFA_NO_QEMU"] = "1"
import test_shapes as shapes_test  # noqa: E402

LOWERED = 2900          # of the functions here, at least so many are not declined
nan, inf, A = math.nan, math.inf, array.array
TOP = (1 << 63) - 1

# The first value is the recorded one.
NUMBERS = {
    "int": [5, 0, 1, -1, 2, -2, 3, 7, -7, 10, 31, 63, 64, 65, 255, -256, (1 << 31) - 1, 1 << 31, -(1 << 31), (1 << 53) + 1, -(1 << 53) - 1,
            3037000499, 3037000500, 1 << 62, TOP, -TOP - 1, -TOP, TOP + 1, -TOP - 2, 1 << 64, 10 ** 30],
    "float": [1.25, 0.0, -0.0, 1.0, -1.0, 0.5, -0.5, 1.5, 2.5, -2.5, 3.7, -3.7, 0.1, 1e-310, 5e-324, 2.0 ** 53, 2.0 ** 53 + 2, 9.2e18, 2.0 ** 63,
              -2.0 ** 63, 1e300, 1.7976931348623157e308, -1.7976931348623157e308, inf, -inf, nan, 700.0, 710.0, -745.2, 0.9999999999999999, 2.675],
    "bool": [True, False],
}
SEQUENCES = {
    "ints": [[3, 1, 2], [], [5], [-1, 0, 1], [1 << 62, 1 << 62], [1 << 63], [255, 256], [7] * 9],
    "floats": [[3.5, 1.0, 2.0], [], [nan], [nan, 1.0], [1.0, nan], [0.0, -0.0], [-0.0, 0.0], [inf, -inf], [1e308, 1e308, -1e308]],
    "bools": [[True, False, True], [], [False]],
    "tuple": [(3, 1, 2), (5, 5, 5), (-1, 0, 1)],
    "pair": [(3, 1.5), (0, nan), (-1, -0.0)],
    "array d": [A("d", [3.5, 1.0, 2.0]), A("d"), A("d", [nan, 1.0]), A("d", [0.0, -0.0])],
    "array q": [A("q", [3, 1, 2]), A("q"), A("q", [1 << 62, 1 << 62]), A("q", [-(1 << 63)])],
    "array i": [A("i", [3, 1, 2]), A("i"), A("i", [(1 << 31) - 1] * 3), A("i", [-(1 << 31)])],
    "array B": [A("B", [3, 1, 2]), A("B"), A("B", [255, 0])],
    "bytes": [bytes(range(24)), b"", b"abc", b"\xff\x00"],
    "bytearray": [bytearray(range(24)), bytearray(), bytearray(b"\xff\x00")],
}
PAIRED = [k for k in SEQUENCES if k not in ("bools", "pair", "array q")]
INDEX = [1, 0, 2, 3, -1, -2, -3, -4, 8, 1 << 31, TOP, -TOP - 1, TOP + 1, -(1 << 64)]
VALUES = {"int": [7, 0, -1, 255, 256, (1 << 31) - 1, 1 << 31, 1 << 62, TOP, -TOP - 1, TOP + 1], "float": [1.25, 0.0, -0.0, nan, inf, 3.0, 1e300], "bool": [True, False]}
BOUNDS = [5, 0, 1, -1, -7, TOP, -TOP - 1, TOP - 1, 1 << 62, TOP + 1, -TOP - 2]

ONE = """-A; +A; ~A; not A; abs(A); round(A); round(A, 2); int(A); float(A); bool(A); A if A else 3; A and 4; A or 4
A ** 2; A ** 3; A ** -1; A ** 0.5; A ** 0; A * 2; A / 3; A // 3; A % 3; A // -4; A % -4; A // 8; A % 8; A << 3; A >> 3; A >> 70; A & 255; A | 6; A ^ 5
3 - A; 7 // A; 7 % A; 7.5 // A; 7.5 % A; 1 / A; 2 ** A; 2.0 ** A; 0 < A < 10; 0 < A <= 2.5; A == 0; A != 0.0; A > 9007199254740993; A == 9007199254740993.0
divmod(A, 3); divmod(A, -2.5); max(A, 2); min(A, 2.5); min(3, A, 1); A is None; A is not None; isinstance(A, int); isinstance(A, (float, bool)); type(A) is int
sum([A, 1, 2.5]); sum([A, A]); sum([A], 2.5); sum(range(A % 50)); len([A] * 3); [A, 2][0]; [A, 2.5][0]; [A, 2.5][1]; (A, 1)[0]; [1, 2, 3][A]; (1, 2.5, True)[A]
max([A, 1]); min([A, 1.5]); bytearray([A, 1])[0]; [A, 1] == [1, 1]; (A, 1) == (1, 1); (A, 1) < (1, 2); A in (1, 2, 3); A not in (1, 2.5); A in [1, 2.5]"""
MATH = "sqrt fabs floor ceil trunc isnan isinf isfinite radians degrees exp sin cos tan asin acos atan sinh cosh tanh log log2 log10 log1p expm1 cbrt exp2"
TWO = """A + B; A - B; A * B; A / B; A // B; A % B; A ** B; A << B; A >> B; A & B; A | B; A ^ B; divmod(A, B); pow(A, B); round(A, B)
A < B; A <= B; A > B; A >= B; A == B; A != B; A is B; A and B; A or B; A if B else B; min(A, B); max(A, B); min(A, B, 1); max(0.5, A, B)
math.pow(A, B); math.atan2(A, B); math.hypot(A, B); math.fmod(A, B); math.copysign(A, B); min([A, B]); max([A, B, A]); sum([A, B])
A < B < 3; A <= B == A; A != B > A; (A, B) == (B, A); (A, B) < (B, A); [A, B] == [B, A]; [A, B][0]; [A, B][1]; A in (B, 1); A in [B, 1]
abs(A - B); not (A < B); -A * B; A * A - B * B; int(A) // 2 + int(B); (A or B) + 1; (A and B) + 1; (A if A < B else B) * 2"""
SEQUENCE = """return XS[n]; return XS[-n]; return XS[n - 1] + 1; return len(XS) + n; return 1 if XS else n; return XS[len(XS) - n]; return n in XS; return XS == XS; return XS is XS
ys = list(XS) | return ys[n]; ys = list(reversed(XS)) | return ys[n]; ys = XS | return ys[n] + ys[0]; ys = XS[:] | return len(ys) + n; ys = XS * n | return len(ys)
return sum(XS) + n; return min(XS); return max(XS) * 1; ys = [XS[0], XS[1]] | return ys[n]; ys = [XS[0], n] | return ys[n]
t = 0 | for x in XS: |     t += x | return t; t = 0 | for x in reversed(XS): |     t = t * 2 + x | return t; x = 0 | for x in XS: |     pass | return x
t = 0 | for i, x in enumerate(XS): |     t += i * x | return t; t = 0 | for i, x in enumerate(XS, n): |     t += i | return t; t = 0 | for x, y in zip(XS, XS): |     t += x * y | return t
t = 0 | for i in range(len(XS)): |     t += XS[i] | return t; t = 0 | for i in range(len(XS) - 1, -1, -1): |     t = t * 3 + XS[i] | return t
t = 0 | for i in range(n, len(XS) - 1): |     t += XS[i + 1] - XS[i] | return t; for i in range(len(XS)): |     if XS[i] == n: |         return i | return -1
i = 0 | for x in XS: |     if x == n: |         break |     i += 1 | else: |     i = -1 | return i; for i in range(len(XS) - 1): |     XS[i] = XS[i + 1]"""
COPIES = ("bytearray(XS)", "tuple(XS)", "bytes(XS)", *(f"array.array('{code}', XS)" for code in "dqliB"))
CHANGE = """XS[n] = v; XS[-1] = v; XS[n] += v; XS[n] -= v; XS[n] *= v; XS[n] = v | XS[0] = XS[n]; XS[n] = v | return XS[n]; ys = list(XS) | ys[n] = v | return ys[0]
for i in range(len(XS)): |     XS[i] = v; XS[0], XS[n] = XS[n], XS[0]"""
NEW = """ys = [v] * n | return len(ys); ys = [v] * n | t = 0 | for y in ys: |     t += y | return t; ys = [0] * 4 | ys[n] = v | return ys[1]; ys = [0.0] * 4 | ys[n] = v | return ys[1]
ys = bytearray(4) | ys[n] = v | return ys[1]; ys = array.array('i', [0]) * 4 | ys[n] = v | return ys[1]; ys = bytearray(n) | return len(ys) + v"""
TOGETHER = """return XS == YS; return XS != YS; return XS < YS; return XS is YS; zs = XS or YS | return len(zs); zs = XS and YS | return len(zs); zs = XS if n else YS | return zs[1]
zs = XS + YS | return zs[1]; t = 0 | for x, y in zip(XS, YS): |     t += x * y | return t; for i in range(len(XS)): |     XS[i] = YS[i]; for i in range(len(XS)): |     XS[i] += YS[i]
XS, YS = YS, XS | return XS[0]; return XS[0] in YS; return XS[0] == YS[0]; return XS[int(YS[0])]; zs = [XS[0], YS[1]] | return zs[n]"""
RANGES = """range(A); range(A, B); range(A, B, 3); range(A, B, -3); range(A, B, D); reversed(range(A, B)); reversed(range(A, B, D)); range(0, A, B)"""
POWER, SIZE = re.compile(r"\*\*|<<|pow\("), re.compile(r"\* n|\(n\)")


def lines(table):
    return [x.strip() for x in table.replace("\n", ";").split(";")]


def written():
    """(body, {name: values}) of every function."""
    numbers = list(NUMBERS)
    for e in lines(ONE) + [f"math.{f}(A)" for f in MATH.split()]:
        for a in numbers:
            yield "return " + e, {"A": NUMBERS[a]}
    for e in lines(TWO):
        for a, b in itertools.product(numbers, numbers):
            yield "return " + e, {"A": NUMBERS[a], "B": NUMBERS[b]}
    for xs in SEQUENCES.values():
        for body in lines(SEQUENCE):
            yield body, {"XS": xs, "n": INDEX}
        for e in COPIES:
            yield f"ys = {e} | return ys[n]", {"XS": xs, "n": INDEX}
            yield f"ys = {e} | t = len(ys) * 1000 | for y in ys: |     t += y | return t", {"XS": xs}
        for body, v in itertools.product(lines(CHANGE), VALUES.values()):
            yield body, {"XS": xs, "n": INDEX, "v": v}
    for body, v in itertools.product(lines(NEW), VALUES.values()):
        yield body, {"n": INDEX, "v": v}
    for r in lines(RANGES):
        for end in ("return t * 32 + k", "return i"):
            yield f"i = t = k = 0 | for i in {r}: |     k += 1 |     t += i |     if k > 20: |         break | {end}", dict.fromkeys("ABD", BOUNDS)
    for a, b in itertools.product(PAIRED, PAIRED):
        for body in lines(TOGETHER):
            yield body, {"XS": SEQUENCES[a][:4], "YS": SEQUENCES[b][:4], "n": INDEX[:4]}


def functions():
    """(source, values of its parameters, how many of them make the object) of every function, in both versions."""
    seen = set()
    for body, values in written():
        names = [n for n in values if re.search(rf"\b{n}\b", body)]
        own = [n for n in names if n.isupper()]
        for wrapped in (True, False) if own else (False,):
            params = ["c"] * wrapped + [n.lower() for n in names if not (wrapped and n in own)]
            text = re.sub(r"\b(A|B|D|XS|YS)\b", lambda m: "c." * wrapped + m[0].lower(), body)
            source = f"({', '.join(params)}):\n    " + "\n    ".join(x.rstrip() for x in text.split("| ")) + "\n"
            kinds = str([[type(values[n][0]).__name__, repr(values[n][0])] for n in names])
            if (source, kinds) not in seen:
                seen.add((source, kinds))
                yield source, {n.lower(): values[n] for n in own + [n for n in names if n not in own]}, len(own) * wrapped


HEAD = '''import array
import math


class C:
    def __init__(self, **values):
        self.__dict__.update(values)


'''


def one_part(part, parts):
    warnings.simplefilter("ignore")
    found = {"functions": 0, "lowered": 0, "calls": 0, "native": 0, "wrong": []}
    todo = {f"f{k}": x for k, x in enumerate(functions()) if k % parts == part}
    with tempfile.TemporaryDirectory() as tmp:
        shapes_test.HERE = tmp
        sys.path.insert(0, tmp)
        with open(os.path.join(tmp, f"bfa_tables_{part}.py"), "w", encoding="utf-8") as fh:
            fh.write(HEAD + "\n\n".join(f"def {name}{source}" for name, (source, _, _) in todo.items()))
        module = importlib.import_module(f"bfa_tables_{part}")

        def arguments(name, values):
            _, names, own = todo[name]
            given = copy.deepcopy(dict(zip(names, values)))
            return (*([module.C(**dict(itertools.islice(given.items(), own)))] if own else []), *itertools.islice(given.values(), own, None))
        recorded = {}
        for name, (source, values, _) in todo.items():
            try:
                getattr(module, name)(*arguments(name, [v[0] for v in values.values()]))
                recorded[name] = [arguments(name, [v[0] for v in values.values()]) for _ in range(2)]
            except (TypeError, ValueError, IndexError, OverflowError, AttributeError):      # Python has no such operation
                delattr(module, name)
        lab = shapes_test.Lab(module, recorded, tmp)
        for name in recorded:
            source, values, own = todo[name]
            found["functions"] += 1
            try:
                native, ext, original = lab.bound(name)
            except ValueError as e:
                if "BFA cannot lower" in str(e):        # an exception nobody expected
                    found["wrong"].append(f"{source}{e}")
                continue
            found["lowered"] += 1
            for given in itertools.product(*values.values()):
                if any(type(x) is int and abs(x) > 200 for x in given) and (POWER.search(source) or 1 << 31 in given and SIZE.search(source)):
                    continue        # Python would work on it for a long time, or need gigabytes
                want = shapes_test.outcome(original, arguments(name, given))
                got = shapes_test.outcome(native, arguments(name, given))
                found["calls"] += 1
                if got != want:
                    found["wrong"].append(f"{source}  with {dict(zip(values, given))}{' in an object' if own else ''}\n  native   {got}\n  original {want}")
                    break
            found["native"] += ext.stats()[0] - ext.stats()[1]
    return found


def main():
    if len(sys.argv) > 1:
        part, parts = map(int, sys.argv[1].split("/"))
        print(json.dumps(one_part(part, parts)))
        return 0
    parts = os.cpu_count() or 1
    running = [subprocess.Popen([sys.executable, os.path.abspath(__file__), f"{k}/{parts}"], stdout=subprocess.PIPE, text=True) for k in range(parts)]
    found = [json.loads(p.communicate()[0] or '{"wrong": ["a part ended without a result"]}') for p in running]
    count = {k: sum(f.get(k, 0) for f in found) for k in ("functions", "lowered", "calls", "native")}
    wrong = [w for f in found for w in f["wrong"]]
    print(*wrong[:40], sep="\n")
    print(", ".join(f"{v} {k}" for k, v in count.items()) + f", {len(wrong)} wrong")
    if count["lowered"] < LOWERED:
        print(f"fewer than {LOWERED} functions were lowered: more is declined than before")
    return 1 if wrong or count["lowered"] < LOWERED else 0


if __name__ == "__main__":
    sys.exit(main())
