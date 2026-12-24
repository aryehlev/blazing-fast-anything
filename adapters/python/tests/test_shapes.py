"""Tests of the kernels for functions over objects, tuples, nested lists and arrays, of their glue, and of recorded calls.

    python3 adapters/python/tests/test_shapes.py [-v] [Class[.test]]

For every function in shaped.py: watch its calls, make its contract from what they looked like, lower it for all four
targets, assemble those (with clang), and run the kernel for this machine the way a port does, through its glue: on the
calls, on small ones made of them and on hundreds of variations. The results, every number in the arguments and which of
their parts are the same objects have to be what Python makes of them, and most calls must not fall back. With
qemu-aarch64, ld.lld and the AArch64 C runtime the AArch64 kernels run too.

Then what a kernel takes for granted changes: helpers, methods, constants, built-in names, defaults, the classes of
arguments. The original must run from that moment on. And something else is put in every place of the arguments: None, other
numbers, another class, a longer tuple. Whatever a kernel decides by the kind of a thing, its glue has to have looked at.

BFA_CASES (60) variations of each function; BFA_NO_QEMU=1 leaves out the AArch64 runs.
"""

import array
import builtins
import contextlib
import copy
import ctypes
import enum
import functools
import gc
import json
import math
import os
import random
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(HERE)), "common"))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

import bfa_adapter  # noqa: E402
import bfa_analysis  # noqa: E402
import bfa_calls  # noqa: E402
import bfa_capture  # noqa: E402
import bfa_replay  # noqa: E402
import bfa_shapes as shapes  # noqa: E402
import bfa_small  # noqa: E402
import bfa_struct  # noqa: E402
import kinds  # noqa: E402
import shaped  # noqa: E402
import sized  # noqa: E402
from test_lowering import ARCH, CLANG_TARGETS, HOST, LANE_F, OS, Kernel, QemuKernel, build, qemu_ready  # noqa: E402

CASES = int(os.environ.get("BFA_CASES", "60"))
QEMU = bool(qemu_ready()) and os.environ.get("BFA_NO_QEMU") != "1"
SEED = 20240


def watched(module, calls):
    """{function id: types} and {function id: recorded calls} of running `calls` ({name: [arguments]}) of a module."""
    kinds, samples = {}, {}
    for name, cases in calls.items():
        fn = getattr(module, name)
        r = bfa_capture.Recorder(fn, 100, 1 << 16, random.Random(SEED), {})
        recorded = r.wrapper(fn)
        for args in cases:
            try:
                recorded(*args)
            except (ValueError, IndexError, ZeroDivisionError, OverflowError):
                pass
        kinds[f"{module.__name__}.{name}"] = json.loads(json.dumps(r.types()))
        samples[f"{module.__name__}.{name}"] = json.loads(json.dumps(r.samples))
    return kinds, samples


def normal(code):
    """An outcome's values with one NaN: which of them an operation gives is not said."""
    if isinstance(code, dict):
        if "f" in code and math.isnan(struct.unpack("<d", struct.pack("<Q", int(code["f"])))[0]):
            return "nan"
        return {k: normal(x) for k, x in code.items()}
    return [normal(x) for x in code] if isinstance(code, list) else code


def variation(contract, seeds, rng):
    """Flat values like those of a small call, with other contents, and sometimes another number."""
    fixed = contract["structure"]
    out = []
    for p, v in zip(contract["params"], rng.choice(seeds)):
        name, ty = p["name"], p["type"]
        if fixed.get(name) == "all":
            pass
        elif isinstance(v, list) and "f64" in ty:
            v = [{"f": struct.unpack("<Q", struct.pack("<d", rng.choice(LANE_F) if rng.random() < 0.1 else rng.uniform(-20, 20)))[0]} for _ in v]
        elif isinstance(v, list) and rng.random() < 0.8:
            wide = rng.choice([9, 60, 1 << 31, 1 << 62]) if rng.random() < 0.2 else 9
            v = [x if type(x) is bool else rng.randint(-wide, wide) for x in v]
        elif isinstance(v, dict) and "b" in v:
            v = {"b": bytes(rng.randrange(256) for _ in range(len(v["b"]) // 2)).hex()}
        elif isinstance(v, dict) and rng.random() < 0.7:
            v = {"f": struct.unpack("<Q", struct.pack("<d", rng.choice(LANE_F) if rng.random() < 0.2 else rng.uniform(-9, 9)))[0]}
        elif type(v) is int and rng.random() < 0.25:
            v = rng.choice([v + 1, v - 1, 0, 1, 2, 3, -1, 7, 1 << 40])
        elif type(v) is bool:
            v = rng.random() < 0.5
        out.append(v)
    return out


class Lab:
    """The Python adapter at work on the modules in this folder."""

    def __init__(self, module, calls, tmp):
        self.module, self.tmp = module, tmp
        self.types, self.samples = watched(module, calls)
        self.adapter = bfa_adapter.Adapter()
        self.adapter.initialize(HERE, types=self.types)
        self.count = 0

    def contract(self, name):
        return json.loads(json.dumps(self.adapter.inspect(f"{self.module.__name__}.{name}")))

    def kernel(self, name, contract=None, target=None):
        """(contract, path of its kernel's assembly) for this machine, or another."""
        c = contract or self.contract(name)
        r = self.adapter.lower(c, target)
        assert "source" in r, r
        self.count += 1
        path = os.path.join(self.tmp, f"{name}_{self.count}.s")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(r["source"])
        return c, path

    def native(self, name, contract=None):
        """(contract, the implementation for `execute`: kernel and glue, built)."""
        c, kernel = self.kernel(name, contract)
        ext = f"_bfa_test_{name}_{self.count}"
        glue = self.adapter.glue(c, ext)
        assert "source" in glue, glue
        path = os.path.join(self.tmp, ext + "_glue.s")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(glue["source"])
        lib = os.path.join(self.tmp, ext + ".so")
        build([kernel, path], lib, [] if OS == "macos" else ["-Wl,-Bsymbolic"])
        return c, {"kind": "native", "lib": lib, "ext": ext}

    def bound(self, name):
        """(the native function, its extension, the original), as an installed port has them."""
        c, impl = self.native(name)
        fn = getattr(self.module, name)
        native, ext = self.adapter._impl(c["function"], impl, c["adapter"])
        return native, ext, fn


def setUpModule():
    global TMP, LAB
    TMP = tempfile.TemporaryDirectory()
    LAB = Lab(shaped, shaped.calls(random.Random(SEED)), TMP.name)


def tearDownModule():
    TMP.cleanup()


def graph(v, seen=None):
    """A value as text: numbers bit by bit, and which places hold the same object."""
    seen = {} if seen is None else seen
    t = type(v)
    if t is float:
        return "nan" if v != v else ("f", struct.pack("<d", v))
    if v is None or t in (int, bool, str, bytes):
        return t.__name__, v
    if callable(v) or isinstance(v, types.ModuleType):
        return "ref", id(v)
    if id(v) in seen:
        return "again", seen[id(v)]
    seen[id(v)] = len(seen)
    if t in (list, tuple):
        return t.__name__, [graph(x, seen) for x in v]
    if t is array.array:
        return "array", v.typecode, v.tolist() if v.typecode != "d" else [graph(x) for x in v]
    if t is bytearray:
        return "bytearray", bytes(v)
    if t is dict:
        return "dict", [(graph(k, seen), graph(x, seen)) for k, x in v.items()]
    return t.__qualname__, [(k, graph(x, seen)) for k, x in sorted((shapes.attributes(v) or {}).items())]


def outcome(fn, args, kw=None):
    """What a call returns or raises, and its arguments after it."""
    try:
        r = "ok", fn(*args, **(kw or {}))
    except Exception as e:  # noqa: BLE001
        r = type(e).__name__, str(e)
    return graph([r, list(args), sorted((kw or {}).items())])


class Kernels(unittest.TestCase):
    maxDiff = None

    def test_every_function(self):
        for name in shaped.NAMES:
            with self.subTest(function=name):
                self.function(name)

    def function(self, name):
        fid = f"shaped.{name}"
        c, impl = LAB.native(name)
        self.assertTrue(c["adapter"]["lowerable"], c["adapter"].get("lower_error"))
        self.assertEqual(c, LAB.contract(name))
        a = LAB.adapter
        calls = a.flatten(c, LAB.samples[fid], seed=1) if "layout" in c["adapter"] else None
        if calls is None:       # its parameters are flat already: test_lowering.py has more of these
            return
        captured = [x for x in calls["cases"] if x is not None]
        self.assertTrue(captured)
        self.assertGreaterEqual(len(calls["small"]), min(4, len(captured)))
        rng = random.Random(SEED)
        varied = [variation(c, calls["small"], rng) for _ in range(CASES)]
        found = {}
        for corpus, cases in (("captured", captured), ("small", calls["small"]), ("varied", varied)):
            a.load_corpus(corpus, c, cases)
            want = a.execute(fid, {"kind": "reference"}, corpus, made_up=True)["outcomes"]
            done = [k for k, w in enumerate(want) if not w.get("timeout")]      # in a kernel nothing stops an endless loop
            cases, want = [cases[k] for k in done], [want[k] for k in done]
            a.load_corpus(corpus, c, cases)
            got = a.execute(fid, impl, corpus)["outcomes"]
            native = 0
            self.assertEqual(len(want), len(got))
            for case, w, g in zip(cases, want, got):
                if w.get("error") == bfa_calls.NOT_A_CASE:
                    self.assertEqual(g.get("error"), bfa_calls.NOT_A_CASE)
                    continue
                native += not g.pop("fallback") and w["error"] is None
                w.pop("fallback")
                self.assertEqual(normal(w), normal(g), f"{name}, {corpus} case {case}")
            ok = sum(w.get("error") is None for w in want)
            found[corpus] = native, ok
            if corpus == "varied":
                varied = cases
        self.assertGreater(found["captured"][0], 0.5 * found["captured"][1], found)
        self.assertGreater(found["varied"][0], 0.4 * found["varied"][1], found)
        self.assertGreater(found["varied"][1], 0.1 * CASES, found)
        self.back_and_forth(c, calls["small"] + captured)
        self.targets(name, c)
        flat = [[bfa_calls.decode(v) for v in case] for case in captured + calls["small"][:12] + varied[:12]]
        _, path = LAB.kernel(name, c)
        lib = os.path.join(TMP.name, f"{name}_bare.so")
        build([path], lib)
        k = Kernel(ctypes.CDLL(lib), c)
        self.bare(name, c, flat, [k(case) for case in flat], "the kernel")
        if QEMU:
            source = a.lower(c, {"arch": "aarch64", "os": "linux"})["source"]
            with tempfile.TemporaryDirectory() as tmp:
                self.bare(name, c, flat, QemuKernel(c, source, tmp).run(flat), "the AArch64 kernel")

    def bare(self, name, c, cases, results, who):
        """The kernel without its glue: the numbers it leaves in its arrays are those of the arguments after a call."""
        layout, fn, answered = shapes.Layout(c["adapter"]["layout"]), getattr(shaped, name), 0
        for case, r in zip(cases, results):
            try:
                env, pools = layout.build([bytes(v) if t.endswith("<u8>") else v for v, (_, t) in zip(case, layout.flat())])
            except shapes.NoFit:
                continue
            status, value, arrays = r
            self.assertIn(status, (0, 1), who)
            if status:
                continue
            answered += 1
            places = {p: getattr(*shapes.module_of(p)) for p in env if p.startswith("@")}
            try:
                for p in places:
                    setattr(*shapes.module_of(p), env[p])
                result = fn(*[env[p] for p in layout.params])       # it must not raise
            finally:
                for p, v in places.items():
                    setattr(*shapes.module_of(p), v)
            if c["returns"] != "void":
                value = bool(value) if c["returns"] == "bool" else value
                self.assertEqual(graph(value), graph(result), (who, name, case))
            self.assertEqual(graph(arrays), graph([list(x) for x in layout.after(env, pools, result)]), (who, name, case))
        self.assertGreater(answered, 0, who)

    def back_and_forth(self, c, cases):
        """Flat values, made arguments, encoded for a replay, decoded and taken apart again are the same values. Only a global
        is not one of the arguments."""
        names = LAB.adapter.unflatten(c, cases)["cases"]
        again = LAB.adapter.flatten(c, [x for x in names if x is not None], count=0)["cases"]
        own = {n for x in c["adapter"]["layout"]["leaves"] if x["is"] == "rows" or not str(x.get("at", [""])[0]).startswith("@")
               for n in x["names"]}

        def arguments(cases):
            return [[v for p, v in zip(c["params"], case) if p["name"] in own] for case in cases]
        self.assertEqual(arguments(x for x, n in zip(cases, names) if n is not None), arguments(again))

    def targets(self, name, c):
        for (arch, osn), triple in CLANG_TARGETS.items():
            source = LAB.adapter.lower(c, {"arch": arch, "os": osn})["source"]
            glue = LAB.adapter.glue(c, "_x", {"arch": arch, "os": osn})["source"]
            for text in (source, glue) if shutil.which("clang") else ():
                p = subprocess.run(["clang", f"--target={triple}", "-c", "-x", "assembler", "-", "-o", os.devnull], input=text, text=True,
                                   capture_output=True)
                self.assertEqual(p.returncode, 0, f"{name} for {arch}/{osn}: {p.stderr}")

    def test_vectors_are_declined(self):
        r = LAB.adapter.lower(LAB.contract("smooth"), {"arch": "x86_64", "os": "linux", "simd": "avx2"})
        self.assertIn("no vector", r["unsupported"])

    def test_contract(self):
        c = LAB.contract("smooth")
        self.assertEqual([(p["name"], p["type"]) for p in c["params"]],
                         [("grid_cells", "mut_slice<f64>"), ("grid_height", "bigint"), ("grid_width", "bigint"), ("rounds", "bigint")])
        self.assertEqual(c["adapter"]["signature"], "grid, rounds=2")
        self.assertIn("Grid.__getitem__", next(f["text"] for f in c["facts"] if f["id"] == "inferred.helpers"))
        self.assertIn("math", LAB.contract("butterflies")["adapter"]["imports"])

    def test_edited(self):
        c = LAB.contract("smooth")
        c["adapter"]["layout"]["params"] = ["grid"]
        with self.assertRaises((ValueError, bfa_struct.Unsupported)):
            LAB.adapter.lower(c, None)


class Boundary(unittest.TestCase):
    """The glue with a program's own objects."""

    @classmethod
    def setUpClass(cls):
        cls.made = {}

    def bound(self, name):
        if name not in self.made:
            self.made[name] = LAB.bound(name)
        return self.made[name]

    def alike(self, name, make, fell=None, kw=None):
        """The native function and the original do the same with what `make` makes. `fell`: whether the original ran."""
        native, ext, fn = self.bound(name)
        before = ext.stats()[1]
        got = outcome(native, make(), kw and kw())
        shaped.with_default.__defaults__[0][:] = [0, 2]
        self.assertEqual(got, outcome(fn, make(), kw and kw()), name)
        shaped.with_default.__defaults__[0][:] = [0, 2]
        if fell is not None:
            self.assertEqual(ext.stats()[1] - before, fell, f"{name}: fell back")

    def test_real_calls(self):
        for name in shaped.NAMES:
            for k in range(len(shaped.calls(random.Random(SEED))[name])):
                with self.subTest(function=name, call=k):
                    self.alike(name, lambda name=name, k=k: shaped.calls(random.Random(SEED))[name][k])

    def test_what_needs_no_original(self):
        """Declining is safe, but it is not the way to get negative indexes, or a remainder, right."""
        for name, args in (("neighbours", ([(1.0, 2.0)], [1.5, -2.5, 3.5, 0.25])), ("after_loops", ([[1, 2, 3], [4, 5]], -1)),
                           ("ratios", ([(7, -2), (-9, 4)],)), ("eliminate", ([[0.0, 2.0], [3.0, 4.0]],)), ("limits", ([3.0, -0.0, 7.5],)),
                           ("zipped", ([1, 2], [(3, 4), (5, -6)], -2.0)), ("search", ([[1, -2, 3], [4]], 3)), ("small_ints", (
                               array.array("i", [1, 2]), array.array("i", [3, -4]))), ("weighted", ([(1, 2.5, True), (2, 0.5, False)],))):
            with self.subTest(function=name):
                self.alike(name, lambda args=args: copy.deepcopy(args), 0)

    def test_keywords_and_defaults(self):
        def grid():
            return shaped.Grid(4, 4, [float(i) for i in range(16)])
        self.alike("smooth", lambda: (grid(),), 0)
        self.alike("smooth", lambda: (), kw=lambda: {"grid": grid(), "rounds": 1})
        self.alike("smooth", lambda: (grid(),), kw=lambda: {"rounds": 3})
        self.alike("smooth", lambda: (grid(), 1, 2), 1)
        self.alike("smooth", lambda: (), 1)
        self.alike("smooth", lambda: (grid(),), 1, lambda: {"turns": 3})
        self.alike("smooth", lambda: (grid(),), 1, lambda: {"grid": grid()})
        self.alike("smooth", lambda: (grid(), 1), 1, lambda: {"rounds": 2})
        for args, kw in (((), {}), ((5.0,), {}), ((), {"height": 7.0}), ((5.0,), {"height": 7.0}), ((), {"height": 7.0, "width": 9.0})):
            self.alike("area", lambda args=args: ((0.5, 1.5), *args), 0, lambda kw=kw: dict(kw))
        self.alike("area", lambda: (), 0, lambda: {"width": 4.0, "corner": (1.0, 0.0)})
        self.alike("area", lambda: (), 1, lambda: {"width": 4.0})

    def test_other_kinds_of_arguments(self):
        class Wider(shaped.Grid):
            def at(self, x, y):
                return 0
        cells = [float(i) for i in range(16)]

        def own_method():
            g = shaped.Grid(4, 4, cells)
            g.at = lambda x, y: 1
            return (g,)

        def changed(**attrs):
            g = shaped.Grid(4, 4, cells)
            for k, v in attrs.items():
                setattr(g, k, v)
            return (g,)
        for make in (lambda: (Wider(4, 4, cells),), own_method, lambda: changed(width=4.0), lambda: changed(width=True),
                     lambda: changed(cells=list(cells)), lambda: changed(cells=array.array("f", cells)), lambda: changed(cells=None),
                     lambda: (None,), lambda: (shaped.Grid(4, 4, cells), 1.0), lambda: changed(width=1 << 70)):
            self.alike("smooth", make, 1)
        # Another attribute is nothing to the kernel.
        self.alike("smooth", lambda: changed(name="a"), 0)
        for xs in ([1, 2.0], [1.0, 2], [True, 1.5], ["a"], (1.0, 2.0), None, [1.0, float("nan")]):
            self.alike("globals_used", lambda xs=xs: (xs, 1.5))
        self.alike("weighted", lambda: ([(1, 2.0, True), (2, 3.0, 1)],), 1)
        self.alike("weighted", lambda: ([(1, 2.0, True), (2, 3.0)],), 1)
        self.alike("rows_total", lambda: ([[1, 2], (3, 4)],), 1)
        self.alike("small_ints", lambda: (array.array("i", [1 << 30]), array.array("i", [1 << 30])), 1)

    def test_one_object_in_several_places(self):
        def twice():
            p = shaped.Particle(1.0, 2.0, 3.0)
            return [p, shaped.Particle(0.0, 1.0, 1.0), p], 0.5, 1.2
        self.alike("move", twice)
        for which in ([0, 0], [0, 1, 0], [0] * 5, [1, 0, 0, 1]):
            def rows(which=which):
                own = [[1, 2], [3]]
                return [own[k] for k in which], 3
            self.alike("bump_rows", rows, 0)

        def one_array():
            a = array.array("i", [1, 2, 3])
            return a, a
        self.alike("small_ints", one_array)

        def row_and_list():
            r = [1, 2, 3]
            return [[4, 5], r, [6, 7, 8]], r, 2
        self.alike("add_to_rows", row_and_list, 1)

        def one_row():
            r = [1.0, 2.0]
            return ([r, r],)
        self.alike("eliminate", one_row)

        def shared():
            p, v = [1.0, 2.0], [3.0, 4.0]
            return [(p, v, 1.0), (v, p, 2.0)], [((p, v, 1.0), (v, p, 2.0))], 0.1
        self.alike("pull", shared)

    def test_unchanged_things_stay_the_same_objects(self):
        native, ext, _ = self.bound("bump_rows")
        numbers = [1000 + k for k in range(3)]
        kept, rows = list(numbers), [numbers, [5000]]
        native(rows, 0)
        self.assertTrue(rows[0] is numbers and all(x is y for x, y in zip(numbers, kept)))
        p = shaped.Particle(1000.0 + len(rows), 0.0, 1.0)
        x = p.x
        self.bound("move")[0]([p], 0.5, 9999.0)
        self.assertIs(p.x, x)
        native, ext, _ = self.bound("eliminate")
        a, b = [0.0, 1.0], [2.0, 3.0]
        m = [a, b]
        native(m)
        self.assertTrue(m[0] is b and m[1] is a, "the rows changed places")

    def test_writes_before_an_exception(self):
        self.alike("ramp", lambda: (shaped.Grid(3, 1), 7.0, 9), 1)
        self.alike("small_ints", lambda: (array.array("i", [1, 1 << 30, 5]), array.array("i", [1, 2, 3])), 1)
        self.alike("butterflies", lambda: (0, array.array("d"), 1), 1)

    def test_what_the_kernel_takes_for_granted_changes(self):
        grid = (lambda: (shaped.Grid(4, 4, [float(i) * i for i in range(16)]), 1))
        numbers = (lambda: ([1.0, 2.0, 3.0], 2.75))
        points = (lambda: ([(0.0, 1.0), (1.0, 5.0), (2.0, 2.0)],))

        def at(self, x, y):
            return x

        def other(a, b):
            return a

        def halves(n):
            return 1

        def squares():
            return [square(1.5), square(-20.0)], 0.5
        square, same_name = shaped.Square, type("Shape", (), {"__module__": "shaped"})
        cases = [
            ("smooth", grid, shaped.Grid, "at", at), ("smooth", grid, shaped.Grid, "mix", staticmethod(other)),
            ("smooth", grid, shaped.Grid, "size", property(lambda self: 7)), ("smooth", grid, shaped, "STEP", 0.5),
            ("smooth", grid, shaped, "range", lambda a, b=None: [1]), ("smooth", grid, shaped.Grid, "__getitem__", lambda self, xy: 1.0),
            ("smooth", grid, shaped.Grid, "__getattribute__", lambda self, name: object.__getattribute__(self, name)),
            ("draw", lambda: (shaped.Lcg(5), 9), shaped.Lcg, "MODULUS", 1000), ("draw", lambda: (shaped.Lcg(5), 9), shaped, "SCALE", 2),
            ("inside_circle", lambda: (50,), shaped, "Lcg", type("Lcg", (shaped.Lcg,), {"FACTOR": 3})),
            ("globals_used", numbers, shaped, "WEIGHTS", [1.0]), ("globals_used", numbers, shaped, "WEIGHTS", [1, 2]),
            ("globals_used", numbers, shaped, "SCALE", 3.0), ("globals_used", numbers, shaped, "CORNERS", ((0.0, 1.0), (9.0, 0.5))),
            ("globals_used", numbers, shaped, "down", math.ceil), ("globals_used", numbers, shaped, "len", lambda xs: 1),
            ("path_length", points, shaped, "distance", lambda p, q: 1.0), ("path_length", points, shaped, "math", types.SimpleNamespace(sqrt=abs)),
            ("path_length", points, shaped.path_length, "__defaults__", (False,)),
            ("butterflies", lambda: (4, array.array("d", [1.0, 2.0, 3.0, 4.0]), 1), shaped, "halves", halves),
            ("butterflies", lambda: (4, array.array("d", [1.0, 2.0, 3.0, 4.0]), 1), shaped.halves, "__code__", halves.__code__),
            ("by_name", squares, builtins, "abs", lambda x: 1.0), ("by_name", squares, shaped, "abs", lambda x: 1.0),
            ("by_name", squares, math, "sqrt", lambda x: 1.0), ("by_name", squares, shaped, "math", types.SimpleNamespace(sqrt=float)),
            ("by_name", squares, shaped, "Shape", shaped.Tag), ("by_name", squares, shaped, "Shape", same_name),
            ("by_name", squares, shaped, "Shape", mock.MagicMock()), ("by_name", squares, shaped, "one_way", shaped.other_way),
            ("by_name", squares, shaped.clamp, "__kwdefaults__", {"low": -4.0, "high": 5.0}),
            ("by_name", squares, shaped.clamp.__kwdefaults__, "low", -5.0), ("by_name", squares, shaped.clamp.__kwdefaults__, "high", 0),
        ]
        for name, make, owner, attr, new in cases:
            with self.subTest(function=name, changed=f"{getattr(owner, '__name__', owner)}.{attr}", to=new):
                self.made[name] = LAB.bound(name)       # one that has not seen a change yet
                self.alike(name, make, 0)
                there = owner if isinstance(owner, dict) else vars(owner)
                was = there.get(attr, owner) if attr not in ("__defaults__", "__kwdefaults__", "__code__") else getattr(owner, attr)
                put = owner.__setitem__ if isinstance(owner, dict) else functools.partial(setattr, owner)
                put(attr, new)
                try:
                    self.alike(name, make)
                    self.alike(name, make)
                finally:
                    delattr(owner, attr) if was is owner else put(attr, was)
                self.alike(name, make, 0)
                self.alike(name, make, 0)

    def test_a_helper_from_elsewhere(self):
        """The same text, but other globals."""
        self.made["path_length"] = LAB.bound("path_length")

        def make():
            return ([(0.0, 1.0), (1.0, 5.0), (2.0, 2.0)],)
        self.alike("path_length", make, 0)
        own = shaped.distance
        shaped.distance = types.FunctionType(own.__code__, {"math": types.SimpleNamespace(sqrt=lambda x: x)}, own.__name__)
        shaped.distance.__module__, shaped.distance.__qualname__ = own.__module__, own.__qualname__
        try:
            self.alike("path_length", make, 1)
        finally:
            shaped.distance = own
        self.alike("path_length", make, 0)

    def test_calls_in_calls(self):
        """An object that goes away calls the function, wherever that is just then."""
        native, ext, fn = self.bound("limits")
        want, seen = fn([3.0, 1.0, 2.0]), []

        class Garbage:
            def __init__(self):
                self.me = self

            def __del__(self):
                seen.append(native([3.0, 1.0, 2.0]))
        was = gc.get_threshold()
        gc.set_threshold(1)
        try:
            for _ in range(500):
                Garbage()
                self.assertEqual(native([3.0, 1.0, 2.0]), want)
        finally:
            gc.set_threshold(*was)
        gc.collect()
        self.assertEqual(seen, [want] * 500)

    def test_what_keeps_changing_is_left_to_python(self):
        """Looking at everything again costs more than a small call: after some changes the original runs for good."""
        self.made["draw"] = _, ext, _ = LAB.bound("draw")
        step = shaped.Lcg.FACTOR
        try:
            for k in range(100):
                shaped.Lcg.FACTOR = step + k % 2
                self.alike("draw", lambda: (shaped.Lcg(5), 9))
            calls, fell = ext.stats()
            self.assertTrue(calls == 100 and 50 < fell < 100, (calls, fell))
        finally:
            shaped.Lcg.FACTOR = step
            del self.made["draw"]

    def test_a_global_list_is_read_as_it_is(self):
        def make():
            return [1.0, 2.0, 3.0], 2.75
        self.alike("globals_used", make, 0)
        shaped.WEIGHTS[1] = 100.0
        try:
            self.alike("globals_used", make, 0)
            shaped.WEIGHTS.append(3.0)
            self.alike("globals_used", make, 0)
        finally:
            shaped.WEIGHTS[:] = [0.5, 1.5, -2.0, 4.0]

    def test_a_default_that_calls_change(self):
        native, ext, fn = self.bound("with_default")
        state = fn.__defaults__[0]
        state[:] = [0, 2]
        self.assertEqual([native([1.0]), native([1.0, 2.0]), fn([1.0]), native([])], [2, 6, 8, 8])
        self.assertEqual(state, [4, 2])
        self.assertEqual(ext.stats()[1], 0)

    def test_helper_with_a_kernel_of_its_own(self):
        native, ext, fn = LAB.bound("butterflies")
        helper, helper_ext, original = LAB.bound("halves") if "shaped.halves" in LAB.types else (None, None, shaped.halves)
        if helper is None:
            more = Lab(shaped, {"halves": [(8,), (5,), (1,)]}, TMP.name)
            helper, helper_ext, original = more.bound("halves")

        def make():
            return 8, array.array("d", range(8)), 1
        shaped.halves = helper
        try:
            before = outcome(fn, make())
            self.assertEqual(outcome(native, make()), before)
            self.assertEqual(ext.stats(), (1, 0), "a helper that has a kernel is still that helper")
        finally:
            shaped.halves = original
        self.assertEqual(outcome(native, make()), before)
        self.assertEqual(ext.stats(), (2, 0))

    def test_references(self):
        for name, cases in shaped.calls(random.Random(SEED)).items():
            native, ext, fn = self.bound(name)
            for args in cases:
                args = list(args)
                try:
                    native(*args)       # leaves numbers as they are from now on, or nearly
                except (ValueError, IndexError, ZeroDivisionError, OverflowError):
                    continue
                with self.subTest(function=name):
                    held = self.objects(args)
                    before = [sys.getrefcount(x) for x in held]
                    gc.collect()
                    blocks = sys.getallocatedblocks()
                    for _ in range(300):
                        try:
                            native(*args)
                        except (ValueError, IndexError, ZeroDivisionError, OverflowError):
                            pass
                    gc.collect()
                    self.assertLess(sys.getallocatedblocks() - blocks, 100, f"{name} leaks")
                    self.assertEqual([sys.getrefcount(x) for x in held], before, f"{name}: references")

    def objects(self, v, seen=None):
        """The containers and objects in the arguments, but no numbers: calls exchange those."""
        seen = {} if seen is None else seen
        if id(v) in seen or v is None or type(v) in (int, float, bool, str):
            return list(seen.values())
        seen[id(v)] = v
        for x in v if type(v) in (list, tuple) else (shapes.attributes(v) or {}).values() if not isinstance(v, (bytes, bytearray, array.array)) else ():
            self.objects(x, seen)
        return list(seen.values())


class Other:
    """Something else, with any attributes."""

    def __init__(self, **attrs):
        self.__dict__.update(attrs)


class Items(list):
    pass


class Few(tuple):
    pass


class Whole(int):
    pass


class Real(float):
    pass


def alternatives(v):
    """What to put in the place of v: something of every kind, and what is nearly the same."""
    out = [None, 0, 1, 3, True, 0.0, 1.5, math.nan, "a", b"a", (), (1, 2), (1.0, 2.0), (None, None), [], [1], [2.5], [[1]], [None],
           Other(), len, int]
    t = type(v)
    if t in (tuple, list):
        out += [v[:-1], v + v[-1:], v + t([None]), (list if t is tuple else tuple)(v), (Few if t is tuple else Items)(v)]
    elif t in (int, bool):
        out += [-v, v + 1, bool(v), int(v), Whole(v), v * 1.0]
    elif t is float:
        out += [-v, v + 1, Real(v), int(v) if math.isfinite(v) else 0]
    elif t is array.array:
        out += [array.array({"d": "f"}.get(v.typecode, "h"), [1, 2, 3]), v[:-1], list(v)]
    elif t in (bytes, bytearray):
        out += [bytearray(v) if t is bytes else bytes(v), v[:-1], list(v)]
    elif not callable(v) and shapes.attributes(v):
        attrs = shapes.attributes(v)

        def made(cls, attrs):
            x = object.__new__(cls)
            for a, y in attrs.items():
                object.__setattr__(x, a, y)
            return x
        out += [made(type(t.__name__, (t,), {}), attrs), Other(**attrs)]
        out += [made(t, {a: y for a, y in attrs.items() if a != one}) for one in attrs]
    return out


def places(v, path=(), depth=4):
    """The ways to every place in a value; of a list, to its first and last item."""
    if path:
        yield path
    if depth and type(v) in (tuple, list):
        for k in range(len(v)) if type(v) is tuple or not path else sorted({0, len(v) - 1} if v else ()):
            yield from places(v[k], path + (k,), depth - 1)
    elif depth and v is not None and not callable(v) and type(v).__module__ != "builtins" and not isinstance(v, array.array):
        for a, x in (shapes.attributes(v) or {}).items():
            yield from places(x, path + (a,), depth - 1)


def put(v, path, change):
    """v, with something else in the place that the path leads to."""
    if not path:
        return change(v)
    step, rest = path[0], path[1:]
    if isinstance(step, str):
        object.__setattr__(v, step, put(getattr(v, step), rest, change))
        return v
    if type(v) is tuple:
        return v[:step] + (put(v[step], rest, change),) + v[step + 1:]
    v[step] = put(v[step], rest, change)
    return v


class Slow(BaseException):
    pass


@contextlib.contextmanager
def at_most(seconds):
    """Stop Python code that takes longer."""
    def stop(*_):
        raise Slow
    was = signal.signal(signal.SIGALRM, stop)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, was)


class Kinds(unittest.TestCase):
    """What a kernel decides by the kinds of things, its glue looks at in every call."""

    def test_small_functions(self):
        self.small_functions(kinds)

    def test_sizes(self):
        """What says how much memory a function takes is no number to make up."""
        lab = self.small_functions(sized)
        self.assertEqual(set(sized.SIZES), set(sized.CASES))
        for name, (sizes, kept) in sized.SIZES.items():
            with self.subTest(function=name):
                c = lab.contract(name)
                self.assertEqual({n: (x["most"], x["huge"]) for n, x in c.get("sizes", {}).items()}, sizes)
                self.assertEqual(c["structure"], kept)

    def small_functions(self, module):
        lab = Lab(module, {n: [copy.deepcopy(a) for a in c[0]] for n, c in module.CASES.items()}, TMP.name)
        self.assertEqual(sorted(module.CASES), sorted(n for n, f in vars(module).items() if isinstance(f, types.FunctionType) and n != "fun"))
        for name, (seen, others, has) in module.CASES.items():
            with self.subTest(function=name):
                try:
                    native, ext, fn = lab.bound(name)
                except ValueError as e:
                    self.assertFalse(has, e)
                    self.assertRegex(str(e), r"line \d+: ")        # a reason, not an error in the lowering
                    continue
                self.assertTrue(has)
                for k, args in enumerate(seen + others):
                    want = outcome(fn, copy.deepcopy(args))
                    self.assertEqual(outcome(native, copy.deepcopy(args)), want, f"call {k}")
                    if k < len(seen):
                        self.assertEqual(ext.stats(), (k + 1, 0), f"call {k}")
                self.in_every_place(native, fn, seen[0])
        return lab

    def test_other_kinds_in_every_place(self):
        calls = shaped.calls(random.Random(SEED))
        for name in shaped.NAMES:
            with self.subTest(function=name):
                native, ext, fn = LAB.bound(name)
                before = ext.stats()[0]
                self.in_every_place(native, fn, max(calls[name][:3], key=lambda args: len(list(places(args)))))
                self.assertGreater(ext.stats()[0], before + 20)

    def in_every_place(self, native, fn, args):
        for path in places(args):
            def at(k, path=path):
                return put(copy.deepcopy(tuple(args)), path, lambda v: alternatives(v)[k])
            holds = args
            for step in path:
                holds = getattr(holds, step) if isinstance(step, str) else holds[step]
            for k in range(len(alternatives(holds))):
                try:
                    with at_most(0.5):
                        want = outcome(fn, at(k))
                except Slow:
                    continue
                self.reset()
                got = outcome(native, at(k))
                self.reset()
                self.assertEqual(got, want, f"{fn.__name__}: at {path}, {alternatives(holds)[k]!r}")

    def reset(self):
        shaped.with_default.__defaults__[0][:] = [0, 2]


class Color(enum.Enum):
    RED = 1


class Plain:
    def __init__(self, **attrs):
        self.__dict__.update(attrs)


class Slots:
    __slots__ = ("a", "__b")

    def __init__(self, a, b):
        self.a, self.__b = a, b


class Numbers(list):
    pass


class Codec(unittest.TestCase):
    """Arguments on their way to another process and back."""

    def there(self, *values):
        code = json.loads(json.dumps(bfa_replay.Encoder(list(values)).all()))
        self.assertTrue(all(map(bfa_replay.replayable, code)), code)
        return bfa_replay.decode_case(code)

    def test_values(self):
        values = [None, True, 5, -(1 << 90), 0.1, float("inf"), -0.0, "text\u2014", b"\x00\xff", bytearray(b"ab"), [1, [2.5, None]],
                  (1, (2,), ()), {"a": [1], 2: (3,)}, {1, 2}, frozenset({3}), array.array("d", [1.0, -0.0]), array.array("q", [1 << 60]),
                  Plain(x=1, y=[2]), Slots(1, [2]), Color.RED, math.sin, shaped.smooth, shaped.Grid, math]
        for v, w in zip(values, self.there(*values)):
            self.assertEqual(type(v), type(w))
            self.assertEqual(graph(v), graph(w))
        self.assertTrue(math.isnan(self.there(float("nan"))[0]))

    def test_one_object_stays_one(self):
        row = [1, 2]
        grid = Plain(rows=[row, row])
        rows, g, direct = self.there([row, [row]], grid, row)
        self.assertIs(rows[0], rows[1][0])
        self.assertIs(rows[0], g.rows[0])
        self.assertIs(rows[0], g.rows[1])
        self.assertIs(rows[0], direct)

    def test_cycles(self):
        a = Plain(value=1)
        a.me = a
        loop = [1]
        loop.append(loop)
        b, again = self.there(a, loop)
        self.assertIs(b.me, b)
        self.assertIs(again[1], again)

    def test_fresh_arguments(self):
        row = [1, 2]
        args = [[row, row], Plain(r=row), 5]
        a, b, five = bfa_replay.fresh_args(args)
        self.assertIsNot(a[0], row)
        self.assertIs(a[0], a[1])
        self.assertIs(b.r, a[0])
        self.assertEqual(five, 5)

    def test_what_cannot_be_replayed(self):
        def local():
            pass
        for v in (local, open, (x for x in [1]), sys.stdout, lambda: 1):
            if v is open:
                continue        # a built-in function has a name
            with self.subTest(value=repr(v)):
                self.assertFalse(all(map(bfa_replay.replayable, bfa_replay.Encoder([v]).all())))

    def test_changes_show(self):
        """What a function did to its arguments is in the codes made after the call, wherever it did it."""
        def codes(change):
            row = [1, 2]
            args = [[row, row], Plain(a=1, r=row), Numbers([1])]
            before = bfa_replay.Survey(args)
            change(args)
            return bfa_replay.Encoder(args, before=before).all()
        same = codes(lambda a: None)
        self.assertEqual(same, codes(lambda a: None))
        for change in (lambda a: a[0][0].append(3), lambda a: a[0].__setitem__(1, [1, 2]), lambda a: setattr(a[1], "a", 2),
                       lambda a: setattr(a[1], "r", [1, 2]), lambda a: a[2].append(1), lambda a: setattr(a[2], "x", 1),
                       lambda a: a[0].append(a[0][0])):
            self.assertNotEqual(same, codes(change))


class Recording(unittest.TestCase):
    def recorder(self, fn, limit=10, **kw):
        r = bfa_capture.Recorder(fn, limit, kw.pop("max_elems", 1 << 16), random.Random(3), {})
        return r, r.wrapper(fn)

    def test_every_call_counts_the_same(self):
        def f(i):
            return i
        kept = [0] * 10
        for seed in range(200):
            r = bfa_capture.Recorder(f, 10, 1 << 16, random.Random(seed), {})
            g = r.wrapper(f)
            for i in range(1000):
                self.assertEqual(g(i), i)
            self.assertEqual((r.calls, len(r.samples), r.skipped), (1000, 10, 0))
            for (i,) in r.samples:
                kept[i // 100] += 1
        self.assertTrue(all(140 < n < 260 for n in kept), kept)

    def test_arguments_are_kept_as_they_were(self):
        def f(xs, by=2):
            xs.append(by)
            return len(xs)
        r, g = self.recorder(f)
        g([1])
        g([1, 2], 5)
        g(by=7, xs=[3])
        g([1], by=2)
        self.assertEqual(r.samples, [[[1]], [[1, 2], 5], [[3], 7], [[1], 2]])
        self.assertEqual(r.types(), {"xs": "list[int]", "by": "int"})
        self.assertEqual((f.__name__, g.__name__), ("f", "f"))

    def test_a_default_that_changes_is_an_argument(self):
        def f(x, seen=[]):      # noqa: B006
            seen.append(x)
            return len(seen)
        r, g = self.recorder(f)
        self.assertEqual([g(1), g(2)], [1, 2])
        self.assertEqual(r.samples, [[1, []], [2, [1]]])

    def test_the_most_common_shape_wins(self):
        def f(x):
            return x
        r, g = self.recorder(f)
        for x in (1.5, 2.5, "a", 3.5):
            g(x)
        self.assertEqual(r.types(), {"x": "float"})
        self.assertEqual(r.types({"x": "float"}), {"x": "float"})
        r, g = self.recorder(f)
        g((1, [2.0]))
        g((1, []))
        self.assertEqual(r.types(), {"x": bfa_analysis.hint_of(["tuple", ["int", ["list", "float"]]])})

    def test_what_cannot_be_kept_costs_little(self):
        def f(x, n):
            return n
        r, g = self.recorder(f)
        bad = (x for x in [1])
        for n in range(3000):
            self.assertEqual(g(bad, n), n)
        self.assertEqual((r.calls, r.samples), (3000, []))
        self.assertLess(r.skipped, 200)
        r, g = self.recorder(f, max_elems=100)
        g([1] * 101, 0)
        g([1] * 90, 1)
        self.assertEqual((len(r.samples), r.skipped), (1, 1))

    def test_a_script_that_is_started(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "script.py")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("import sys\n\nif sys:\n    def f(x):\n        return x + 1\n\nclass C:\n    def m(self):\n        return f(1)\n\n"
                         "table = {'f': f}\n\nif __name__ == \"__main__\":\n    print(table['f'](1), C().m())\n    seen = [f, __file__]\n")
            seen = []

            def put(main):
                bfa_capture.replace(main, "f", lambda fn: lambda x: seen.append(x) or fn(x))
            kept = sys.modules["__main__"]
            out, sys.stdout = sys.stdout, open(os.devnull, "w", encoding="utf-8")
            try:
                bfa_capture.run_main(path, None, {"f": [put]})
            finally:
                sys.stdout.close()
                sys.stdout = out
            self.assertEqual(seen, [1, 1])
            self.assertIs(sys.modules["__main__"], kept)
            self.assertTrue(bfa_capture.has_guard(path))


class Small(unittest.TestCase):
    """Small calls made of large ones."""

    def test_sizes_that_belong_together_stay_together(self):
        name = "smooth"
        calls = {name: [(shaped.Grid(40, 30, [1.5] * 1200), 4)]}
        lab = Lab(shaped, calls, TMP.name)
        c = lab.contract(name)
        r = lab.adapter.flatten(c, lab.samples["shaped." + name], count=30, seed=4)
        cells, height, width = (next(i for i, p in enumerate(c["params"]) if p["name"] == n) for n in ("grid_cells", "grid_height", "grid_width"))
        fit = [s for s in r["small"] if len(s[cells]) == s[width] * s[height]]
        self.assertGreater(len(fit), 20, [(len(s[cells]), s[width], s[height]) for s in r["small"]])
        self.assertTrue(all(len(s[cells]) <= 20 * bfa_small.ITEMS for s in r["small"]))
        lab.adapter.load_corpus("small", c, r["small"])
        done = [o["error"] is None for o in lab.adapter.execute("shaped." + name, {"kind": "reference"}, "small")["outcomes"]]
        self.assertGreater(sum(done), 0.7 * len(done))


class Hints(unittest.TestCase):
    def test_hints_and_shapes(self):
        for hint, shape in (("int", "int"), ("list[float]", ["list", "float"]), ("bytes", "bytes")):
            self.assertEqual(bfa_analysis.shape_of(hint), shape)
            self.assertEqual(bfa_analysis.hint_of(shape), hint)
        deep = ["list", ["tuple", ["int", ["object", "shaped:Lcg", {"state": "int"}]]]]
        self.assertEqual(bfa_analysis.shape_of(json.loads(json.dumps(bfa_analysis.hint_of(deep)))), deep)
        self.assertIsNone(bfa_analysis.hint_of(["any"]))

    def test_plain_kernels_name_the_modules_they_use(self):
        """CPython compiles `math.sqrt(x)` in another way where the file imports `math`: the runtime of a port must know."""
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "waves.py"), "w", encoding="utf-8") as fh:
                fh.write("import math\n\ndef wave(xs: list[float]) -> float:\n    t = 0.0\n    for x in xs:\n        t += math.sqrt(x)\n    return t\n")
            sys.path.insert(0, tmp)
            try:
                import waves
                c = bfa_analysis.analyze(waves, "wave", tmp)
                self.assertEqual(c["adapter"]["imports"], ["math"])
                runtime = bfa_struct.runtime()
                self.assertTrue(runtime.unedited(waves.wave, c["source"], None, c["adapter"]["imports"]))
            finally:
                sys.path.remove(tmp)
                sys.modules.pop("waves", None)


if __name__ == "__main__":
    print(f"kernels run on {ARCH}/{OS}" + (", and for AArch64 under qemu" if QEMU else "") + f"; {HOST}")
    unittest.main()
