"""Lower Python functions that work with objects, tuples, nested lists and arrays, and call other functions.

The lowering of `bfa_lower` knows numbers and flat lists of them. This one runs a function in the abstract instead: names
stand for values of any kind (a number in a register, a tuple of values, an object with a register for each attribute, a
list in memory, a class, a function), calls of the project's own functions and methods are worked out in place, and what is
known beforehand (`isinstance`, a default argument, a class attribute) leaves no code at all. What remains are loops over
numbers and arrays of numbers, written to the same assembly IR with the same exact arithmetic: anything that would raise,
or that needs a bigint, returns BFA_FALLBACK, and the original runs.

What the arguments look like is given by their shapes (`bfa_shapes`), seen in the calls of the workloads. The parts of them
that the code touches become the kernel's flat parameters; the `layout` says which. Everything else the kernel builds on is
noted in `assumes`: the functions worked in place, with their text, and what global names and class attributes stood for.
The boundary glue checks all of it before every call.

Types come from running the function again and again, until nothing new is learned of any variable; the code of the last run
is the kernel. A variable that holds a whole number first and floats later (`total = 0`, then `total += x`) is a float with
a mark that says it is still the whole number; where that makes a difference, the kernel falls back.
"""

import array
import ast
import builtins
import collections.abc
import contextlib
import functools
import importlib.util
import inspect
import math
import numbers
import operator
import os
import re
import sys
import textwrap
import types

import bfa_asm as A
import bfa_shapes as shapes
from bfa_analysis import imports_of
from bfa_asm import F, I
from bfa_lower import (BOOL, CMP, EXACT53, FLOAT, INT, INT64_MAX, INT64_MIN, MAX_INT_ARGS, SWAP, WIDTH, Lowerer, Unsupported,
                       _Unknown, _stores)

MIX = "int or float"        # (a float, whether it is still an int)
NUMBERS = (INT, FLOAT, BOOL, MIX)
OPTIONAL = NUMBERS + tuple(("opt", t) for t in NUMBERS)
NONE = ("none",)
SCALAR_TYPE = {INT: "bigint", FLOAT: "f64", BOOL: "bool"}
SHAPE_TYPE = {"int": INT, "float": FLOAT, "bool": BOOL}
CELL = {INT: "i64", FLOAT: "f64", BOOL: "i64"}
MAX_PASSES = 60
MAX_DEPTH = 24
MAX_CODE = 60000            # instructions
MAX_UNROLL = 32
STACK_BYTES = 4096
ALWAYS, NEVER = "always", "never"

COMPARE = {"Eq": operator.eq, "NotEq": operator.ne, "Lt": operator.lt, "LtE": operator.le, "Gt": operator.gt, "GtE": operator.ge}
BITS = {"BitAnd": "and", "BitOr": "or", "BitXor": "xor"}
METHODS = {"Add": "add", "Sub": "sub", "Mult": "mul", "Div": "truediv", "FloorDiv": "floordiv", "Mod": "mod", "Pow": "pow",
           "MatMult": "matmul", "LShift": "lshift", "RShift": "rshift", "BitAnd": "and", "BitOr": "or", "BitXor": "xor"}
RICH = {"Eq": "__eq__", "NotEq": "__ne__", "Lt": "__lt__", "LtE": "__le__", "Gt": "__gt__", "GtE": "__ge__"}
FOLD = {"Add": operator.add, "Sub": operator.sub, "Mult": operator.mul, "Div": operator.truediv, "FloorDiv": operator.floordiv,
        "Mod": operator.mod, "LShift": operator.lshift, "RShift": operator.rshift, "BitAnd": operator.and_,
        "BitOr": operator.or_, "BitXor": operator.xor}
KINDS = {"int": int, "float": float, "bool": bool, "none": type(None), "str": str, "bytes": bytes, "bytearray": bytearray,
         "list": list, "tuple": tuple, "items": tuple, "array": array.array}
# what the kernel can do itself: the method `b_<name>`
INTRINSICS = {len: "len", abs: "abs", min: "min", max: "max", sum: "sum", range: "range", enumerate: "enumerate", zip: "zip",
              reversed: "reversed", isinstance: "isinstance", type: "type", int: "int", float: "float", bool: "bool",
              divmod: "divmod", pow: "pow", round: "round", list: "list", array.array: "array", bytearray: "bytearray",
              math.sqrt: "sqrt", math.fabs: "fabs", math.floor: "floor", math.ceil: "ceil", math.trunc: "trunc",
              math.isnan: "isnan", math.isinf: "isinf", math.isfinite: "isfinite", math.radians: "radians",
              math.degrees: "degrees", math.log: "log", math.log2: "log", math.log10: "log", math.log1p: "libm",
              math.pow: "libm2", math.atan2: "libm2",
              **{getattr(math, f): "libm" for f in ("sin", "cos", "tan", "asin", "acos", "atan", "sinh", "cosh", "tanh", "asinh",
                                                    "acosh", "atanh", "exp", "expm1")}}


OWN = {f.__module__.partition(".")[0] for f in INTRINSICS}          # Python's own modules, whose functions kernels know


def folded(op, x, y):
    """x op y for two constants, unless it raises, is no int64, or differs between machines."""
    if op == "Pow" and not (type(x) is type(y) is int and 0 <= y <= 64) or op == "LShift" and not 0 <= y <= 64:
        return None
    try:
        z = x ** y if op == "Pow" else FOLD[op](x, y)
    except ArithmeticError:
        return None
    return z if type(z) is not int or INT64_MIN <= z <= INT64_MAX else None


def same(a, b):
    """Whether two numbers are the same one."""
    return type(a) is type(b) and a == b and (type(a) is not float or math.copysign(1.0, a) == math.copysign(1.0, b))


def runtime():
    """The runtime that ports ship with (port/__init__.py), under a name of its own."""
    if "bfa_lab" not in sys.modules:
        here = os.path.join(os.path.dirname(os.path.abspath(__file__)), "port")
        spec = importlib.util.spec_from_file_location("bfa_lab", os.path.join(here, "__init__.py"),
                                                      submodule_search_locations=[here])
        sys.modules["bfa_lab"] = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sys.modules["bfa_lab"])
    return sys.modules["bfa_lab"]


def plural(n, what):
    return f"{n} {what}{'' if n == 1 else 's'}"


class Fn:
    """A Python function whose code can be worked in place."""

    def __init__(self, obj):
        self.obj = obj
        self.name = obj.__qualname__
        self.globals = obj.__globals__
        try:
            self.text = inspect.getsource(obj)
        except (OSError, TypeError):
            raise Unsupported(f"the source of {self.name}() is not available") from None
        # `self.__x` in a method of C is `self._C__x`
        owner = self.name.split(".")[-2] if "." in self.name else ""
        self.owner = owner if owner and owner != "<locals>" else None
        self.mangle = "_" + owner.lstrip("_") if self.owner and owner.strip("_") else None
        try:
            node = ast.parse(textwrap.dedent(self.text)).body[0]
        except (SyntaxError, IndexError):
            node = None
        if isinstance(node, ast.AsyncFunctionDef):
            raise Unsupported(f"{self.name}() is asynchronous")
        if not isinstance(node, ast.FunctionDef):
            raise Unsupported(f"{self.name} is not an ordinary function")
        if node.decorator_list and not (len(node.decorator_list) == 1 and isinstance(node.decorator_list[0], ast.Name)
                                        and node.decorator_list[0].id in ("staticmethod", "classmethod", "property")):
            raise Unsupported(f"{self.name}() is decorated")
        if obj.__closure__:
            raise Unsupported(f"{self.name}() uses variables of the function it is written in")
        self.imports = imports_of(obj).get("imports", [])
        if not runtime().unedited(obj, self.text, self.owner, self.imports):
            raise Unsupported(f"{self.name}() is not what its source says: the file changed, or something replaced it")
        self.node = node
        a = node.args
        if a.vararg or a.kwarg:
            raise Unsupported(f"{self.name}() takes any number of arguments")
        self.params = [x.arg for x in a.posonlyargs + a.args]
        self.kwonly = [x.arg for x in a.kwonlyargs]
        self.stores = _stores([node])
        self.reads = set()
        self.returns = 0
        for n in self.walk():
            if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load):
                self.reads.add(n.id)
            if isinstance(n, ast.AugAssign) and isinstance(n.target, ast.Name):
                self.reads.add(n.target.id)
            if isinstance(n, (ast.Import, ast.ImportFrom)):
                raise Unsupported(f"{self.name}() imports in its body")
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                raise Unsupported(f"{self.name}() defines a function or class in its body")
            if isinstance(n, (ast.Global, ast.Nonlocal)):
                raise Unsupported(f"{self.name}() changes global variables")
            if isinstance(n, (ast.Yield, ast.YieldFrom)):
                raise Unsupported(f"{self.name}() is a generator")
            if isinstance(n, ast.Await):
                raise Unsupported(f"{self.name}() is asynchronous")
            self.returns += isinstance(n, ast.Return)
        body = node.body
        if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
            body = body[1:]
        self.body = body

    def walk(self):
        """The nodes of its body, without functions in it."""
        todo = list(self.node.body)
        while todo:
            n = todo.pop()
            yield n
            if not isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
                todo.extend(ast.iter_child_nodes(n))

    def attr(self, name):
        return self.mangle + name if self.mangle and name.startswith("__") and not name.endswith("__") else name


class Var:
    """A variable or an attribute: its type over all runs, and its registers in this one."""
    __slots__ = ("name", "ty", "checked", "regs", "flag", "run", "const", "nonneg", "passing", "attribute")

    def __init__(self, name, passing=False, attribute=False):
        self.name = name
        self.passing = passing      # of an expression: read at once, and never again
        self.attribute = attribute  # a call may change it
        self.ty = None
        self.checked = False        # may be read before it is set
        self.regs = self.flag = None
        self.run = -1
        # Taken for true until something else is stored in it, and then never again:
        self.const = ()             # (value,): it always holds that number
        self.nonneg = True          # an int that is never negative


class Scope:
    """One function being worked in place."""

    def __init__(self, fn, info, depth):
        self.fn, self.info, self.depth = fn, info, depth
        self.vars = info["vars"]
        self.bind = {}
        self.end = None
        self.value = None
        self.da = None
        self.in_loop = False        # the call is in a loop
        self.tail = False           # its value goes straight to a variable
        self.reached = False        # it comes to an end
        self.broken = False         # some of it could not be worked yet


class Seq:
    """A sequence of numbers in memory. `root`: where it comes from; `row`: its number, for one that lies in a list."""
    __slots__ = ("root", "ptr", "len", "row")

    def __init__(self, root, ptr, len_, row=None):
        self.root, self.ptr, self.len, self.row = root, ptr, len_, row


class Root:
    """Where sequences come from: a parameter, the rows of a kind, or a place in the code that makes one."""

    def __init__(self, box, ty, elem, width, at=None, pool=False):
        self.box, self.ty, self.elem, self.width, self.at, self.pool = box, ty, elem, width, at, pool
        self.written = False
        self.ptr = self.len = None
        self.count = None       # of a pool: how many rows
        self.places = None      # of a pool: where each row is, and its length

    def size(self):
        """Bytes of an item."""
        return 16 if self.elem == MIX else self.width[1] if self.width else 8

    @property
    def fixed(self):
        return self.box in ("items", "bytes")


class Table:
    """A list whose items are not numbers: columns of what the kernel uses of them."""

    def __init__(self, box, at, shape):
        self.box, self.at, self.shape = box, at, shape
        self.cols = []              # [(path in the item, type or pool key)]
        self.nodes = []             # paths of what the kernel gets, whose kind the glue checks
        self.mut = [False, False]
        self.n = self.i = self.f = None


class Obj:
    """An object: of a parameter (`at`), or made by the kernel."""

    def __init__(self, cls, at=None, shape=None):
        self.cls, self.at, self.shape = cls, at, shape
        self.vars = {}


class Lazy:
    """A part of an argument that nothing has looked at yet."""
    __slots__ = ("shape", "at")

    def __init__(self, shape, at):
        self.shape, self.at = shape, at


class Item:
    """An item of a table (or a part of it): its row in the columns."""
    __slots__ = ("table", "k", "ki", "kf", "sub")

    def __init__(self, table, k, ki, kf, sub=()):
        self.table, self.k, self.ki, self.kf, self.sub = table, k, ki, kf, sub


class Loop:
    """What a `for` runs over: how often, and the value of the k-th time."""

    def __init__(self, n, at):
        self.n, self.at = n, at


class Made:
    """[x, ...], or [x, ...] * n, or an array of such a list, as long as nothing needs it in memory."""

    def __init__(self, node, box, items, n=None):
        self.node, self.box, self.items, self.n = node, box, items, n


class Range:
    """range(start, stop, step)"""

    def __init__(self, start, stop, step):
        self.start, self.stop, self.step = start, stop, step


class TooLong(Unsupported):
    """More code than a kernel should have."""


MISSING = object()           # what a class does not have
LAZY = ("lazy",)
LOOP = ("loop",)
MADE = ("made",)


class StructLowerer(Lowerer):
    def __init__(self, fobj, arg_shapes, target, symbol, function, names=None):
        self.source = "Python"
        self.t = target
        self.symbol, self.function = symbol, function
        self.names = names or {}
        self.root = Fn(fobj)
        if self.root.kwonly:
            raise Unsupported("it has keyword-only parameters")
        self.shapes = {p: arg_shapes.get(p, shapes.ANY) for p in self.root.params}
        self.fns = {fobj: self.root}
        self.used_fns = [self.root]
        self.found = {}             # how each function, class and global was found: see `assumes`
        self.infos = {}             # what is known of each place in the code, over all runs
        self.leaves = {}            # path -> ("scalar" | "cell", type) | Root | Table | ("none",) | ("ref", obj)
        self.pools = {}             # (box, type) -> Root
        self.inherits = {}          # (path of an object, path in a table's item or None) -> {attribute of its class: class}
        self.keep = []              # objects whose id is in a type
        self.ret_ty = None
        self.result = None          # the type of the function's value
        self.run = 0
        self.consts, self.params, self.local_names = {}, {}, set()
        self.vectors = self.vectorized = self.dry = self.ret_i32 = False
        self.layout = None

    def fail(self, node, msg):
        where = f"in {self.scopes[-1].fn.name}(), " if len(self.scopes) > 1 else ""
        raise Unsupported(f"{where}line {getattr(node, 'lineno', '?')}: {msg}")

    # ------------------------------------------------------------ runs
    def analyse(self):
        """Run the function until nothing new is learned of it."""
        for _ in range(MAX_PASSES):
            self.changed = False
            self.once()
            if not self.changed:
                break
        else:
            raise Unsupported("the types of its variables do not settle")
        if self.failed:
            raise self.failed
        if self.unknown:
            raise Unsupported(self.unknown)
        # what only an earlier run looked at, with less known, is not needed
        self.leaves = {at: x for at, x in self.leaves.items() if at in self.touched}
        for x in self.leaves.values():
            if isinstance(x, Table):
                x.cols = [c for c in x.cols if (id(x), c) in self.touched]
                x.nodes = [c for c in x.nodes if (id(x), c, "node") in self.touched]
        self.pools = {k: r for k, r in self.pools.items() if k in self.touched}
        self.inherits = {k: {n: c for n, c in names.items() if (k, n) in self.touched} for k, names in self.inherits.items()}
        self.layout = self.make_layout()
        return self

    def emit(self):
        """The kernel for the parameters that `analyse` found."""
        self.changed = False
        self.once()
        if self.changed or self.failed or self.unknown:
            raise self.failed or Unsupported("the types of its variables do not settle")
        args = flat_args(self.layout, self.result in NUMBERS)
        self.sizes, self.kept = Sizes(self.f, [n for _, n in args], self.block_args).of([n for n, _ in shapes.Layout(self.layout).flat()])
        A.optimize(self.f)
        return self.m.emit()

    def once(self):
        self.run += 1
        self.unknown = self.failed = None
        self.touched = set()
        for x in [*self.leaves.values(), *self.pools.values(), *self.infos.values()]:       # registers are those of one run
            if isinstance(x, Root):
                x.ptr = x.len = x.count = x.places = None
            elif isinstance(x, Table):
                x.n = x.i = x.f = None
        m = self.m = A.Module(self.t, title=(
            f"Kernel for {self.function}, lowered from Python by BFA's assembly writer:\n"
            "exact semantics, checked int64 arithmetic, status 1 (BFA_FALLBACK) wherever\n"
            "Python would raise or need a bigint."))
        args = flat_args(self.layout, self.result in NUMBERS) if self.layout else []
        self.block_args = in_block(args)
        f = self.f = m.func(self.symbol, [I] if self.block_args or not args else [c for c, _ in args], ret=I, exported=True)
        self.fb, self.ok = f.label(), f.label()
        self.loops = []
        self.da = set()
        self.known = {}             # register number -> the number in it
        self.varregs = set()        # registers of variables
        self.slotregs = set()       # ... of attributes, which a call may change
        self.nonneg = set()         # registers whose number is never negative
        self.below = {}             # register -> registers whose numbers are greater: the counters of loops
        self.copied = {}            # register of a variable -> the one it was set from last
        self.scopes = []
        self.site = ()
        self.values = {}            # leaf -> its value in this run
        self.stack = 0              # bytes of the kernel's own sequences
        self.buffers = []           # registers with the addresses of those that are in memory from malloc
        self.tail = set()           # expressions whose value goes straight to a variable
        self.iterated = []          # the kernel's own sequences that a loop runs over
        self.looped = {}            # what the kernel makes in a loop -> whether that goes straight to a variable
        self.holders = {}           # ... -> the variables that refer to it
        self.enter(args)
        for path, leaf in self.leaves.items():
            if type(leaf) is tuple and leaf[0] == "cell":
                var = self.registers(self.cell_var(path))
                if self.layout:
                    f.load(CELL[leaf[1]], self.values[path], d=var.regs[0])
                self.da.add(var)
        scope = self.scope(self.root, "main")
        for p in self.root.params:
            scope.bind[p] = (Lazy(self.shapes[p], (p,)), LAZY)
        try:
            self.work(scope)
        except _Unknown:
            pass
        f.place(self.ok)
        for path, leaf in self.leaves.items():
            if type(leaf) is tuple and leaf[0] == "cell" and self.layout:
                f.store(CELL[leaf[1]], self.values[path], self.registers(self.cell_var(path)).regs[0])
        for status, label in ((0, None), (1, self.fb)):
            if label:
                f.place(label)
            for p in self.buffers:
                f.call("free", [p])
            f.ret(f.li(status))
        f.code[:0] = [("li", p, 0) for p in self.buffers]
        for x, straight in self.looped.items():
            holders = self.holders.get(x, ())
            if len(holders) > 1 or holders and not straight:
                what = "list" if isinstance(x, Root) else x.cls.__name__
                self.failed = self.failed or Unsupported(f"it keeps more than one {what} that a loop makes")

    def learn(self, what=True):
        if what:
            self.changed = True

    def info(self, node, kind, make):
        key = (self.site, kind, id(node) if isinstance(node, ast.AST) else node)
        if key not in self.infos:
            self.infos[key] = make()
        return self.infos[key]

    # ------------------------------------------------------ parameters
    def enter(self, args):
        """Fetch the kernel's parameters: from their registers, or from the block they come in."""
        f = self.f
        got = {}
        if self.block_args:
            for k, (cls, name) in enumerate(args):
                got[name] = f.load("f64" if cls == F else "i64", f.params[0], disp=8 * k)
        else:
            got = dict(zip((n for _, n in args), f.params))
        self.out = got.get("out")
        if not self.layout:
            return
        for x in self.layout["leaves"]:
            kind, names = x["is"], x["names"]
            path = tuple(x.get("at", ()))
            if kind == "scalar":
                v = got[names[0]]
                self.values[path] = f.alui("and", v, 0xFF) if x["type"] == "bool" else v
            elif kind == "cell":
                f.bri("ne", got[names[0] + "_len"], 1, self.fb)
                self.values[path] = got[names[0]]
            elif kind == "seq":
                r = self.leaves[path]
                r.ptr, r.len = got[names[0]], got[names[0] + "_len"]
            elif kind == "ret":
                f.bri("ne", got[names[0] + "_len"], x["count"], self.fb)
                self.values["ret", x["type"]] = got[names[0]]
        # Rows and the numbers of rows: whatever stands there, no access goes astray.
        for x in self.layout["leaves"]:
            if x["is"] == "rows":
                r = self.pools[x["box"], x["type"]]
                r.places, r.ptr, r.len = got[x["names"][0]], got[x["names"][1]], got[x["names"][1] + "_len"]
                two = got[x["names"][0] + "_len"]
                f.bri("ne", f.alui("and", two, 1), 0, self.fb)
                r.count = f.shifti("shr", two, 1)

                def check(k, r=r):
                    at = f.shifti("shl", k, 1)
                    a, n = f.load("i64", r.places, at, 8), f.load("i64", r.places, at, 8, 8)
                    f.br("ugt", a, r.len, self.fb)
                    f.br("ugt", n, f.alu("sub", r.len, a), self.fb)
                self.count_loop(r.count, check)
        for x in self.layout["leaves"]:
            if x["is"] == "table":
                t = self.leaves[tuple(x["at"])]
                n, i, fl = x["names"]
                t.n = got[n]
                f.bri("ugt", t.n, 1 << 40, self.fb)
                ks = self.strides(t)
                for name, k in ((i, ks[0]), (fl, ks[1])):
                    if name:
                        f.br("ne", got[name + "_len"], f.alui("mul", t.n, k), self.fb)
                t.i, t.f = got.get(i), got.get(fl)
                rows = [(j, ty) for j, ty in enumerate(ty for _, ty in t.cols if ty != FLOAT) if ty not in NUMBERS]
                bools = [j for j, ty in enumerate(ty for _, ty in t.cols if ty != FLOAT) if ty == BOOL]
                if rows or bools:
                    def check(k, t=t, rows=rows, bools=bools, stride=ks[0]):
                        at = f.alui("mul", k, stride)
                        for j, key in rows:
                            f.br("uge", f.load("i64", t.i, at, 8, 8 * j), self.pools[key].count, self.fb)
                        for j in bools:
                            f.bri("ugt", f.load("i64", t.i, at, 8, 8 * j), 1, self.fb)
                    self.count_loop(t.n, check)

    def count_loop(self, n, body):
        f = self.f
        k = f.var(I, "k")
        top, end = f.label(), f.label()
        f.li(0, d=k)
        f.bri("eq", n, 0, end)
        f.place(top)
        body(k)
        f.alui("add", k, 1, d=k)
        f.br("ult", k, n, top)
        f.place(end)

    @staticmethod
    def strides(t):
        """How many whole numbers and how many floats an item of a table has."""
        kf = sum(ty == FLOAT for _, ty in t.cols)
        return len(t.cols) - kf, kf

    def cell_var(self, path):
        return self.objects[path[:-1]].vars[path[-1][1:]]

    def nodes(self, table):
        """The parts of a table's items whose kind the glue has to check: not those that it goes through to reach others."""
        deeper = [sub for sub, _ in table.cols] + table.nodes
        deeper += [sub for (at, sub), names in self.inherits.items() if at == table.at and sub is not None and names]
        return [list(sub) for sub in table.nodes if not any(len(p) > len(sub) and p[:len(sub)] == sub for p in deeper)]

    def make_layout(self):
        """What the kernel takes: the parts of the arguments that the last run looked at, in the order of the shapes."""
        order = {}

        def visit(s, path):
            order[path] = len(order)
            if isinstance(s, list) and s[0] == "tuple":
                for k, x in enumerate(s[1]):
                    visit(x, path + (k,))
            elif isinstance(s, list) and s[0] == "object":
                for a, x in s[2].items():
                    visit(x, path + ("." + a,))
        for place, s in self.shapes.items():
            visit(s, (place,))
        taken = set()

        def name(path, end=""):
            words = [re.sub(r"\W", "_", str(p).rpartition(":")[2].lstrip(".")) for p in path]
            n = base = "_".join(words) + end
            k = 1
            while n in taken or n + "_len" in taken or n == "out":
                k += 1
                n = f"{base}_{k}"
            taken.update((n, n + "_len"))
            return n
        out = []
        for path, leaf in sorted(self.leaves.items(), key=lambda x: order[x[0]]):
            if isinstance(leaf, Root):
                out.append({"is": "seq", "at": list(path), "box": leaf.box, "type": leaf.ty, "mut": leaf.written, "names": [name(path)]})
            elif isinstance(leaf, Table):
                ki, kf = self.strides(leaf)
                out.append({"is": "table", "at": list(path), "box": leaf.box,
                            "cols": [[list(sub), SCALAR_TYPE.get(ty) or list(ty)] for sub, ty in leaf.cols],
                            "nodes": self.nodes(leaf), "mut": list(leaf.mut),
                            "names": [name(path, "_n"), name(path, "_i") if ki else None, name(path, "_f") if kf else None]})
            elif leaf[0] in ("scalar", "cell"):
                out.append({"is": leaf[0], "at": list(path), "type": SCALAR_TYPE[leaf[1]], "names": [name(path)]})
            elif leaf[0] == "ref":
                out.append({"is": "ref", "at": list(path), "ref": leaf[2], "names": []})
            else:
                out.append({"is": leaf[0], "at": list(path), "names": []})
        for (at, item), names in self.inherits.items():
            if names:
                out.append({"is": "class", "at": list(at), "item": None if item is None else list(item),
                            "class": shapes.ref_of(next(iter(names.values())), self.names), "attrs": sorted(names), "names": []})
        for (box, ty), r in self.pools.items():
            word = re.sub(r"\W", "_", box)
            out.append({"is": "rows", "box": box, "type": ty, "mut": r.written,
                        "names": [name((f"{word}_rows",)), name((f"{word}_{ty}",))]})
        ret = None
        if self.result not in (None, NONE) and self.result not in NUMBERS:
            nums = {"bigint": 0, "f64": 0}
            ret = self.result_shape(self.result, nums)
            for ty, n in nums.items():
                if n:
                    out.append({"is": "ret", "type": ty, "count": n, "names": [name((f"ret_{'f' if ty == 'f64' else 'i'}",))]})
        return {"params": self.root.params, "shapes": self.shapes, "ret": ret, "leaves": out}

    def result_shape(self, ty, nums):
        if ty in (INT, BOOL):
            nums["bigint"] += 1
            return "int" if ty == INT else "bool"
        if ty in (FLOAT, MIX):
            nums["f64"] += 1
            return "float"
        if ty == NONE:
            return "none"
        if ty[0] == "tuple":
            return ["tuple", [self.result_shape(x, nums) for x in ty[1]]]
        raise Unsupported(f"it returns {self.say(ty)}")

    def returns(self):
        """The contract's result type."""
        if self.result in (None, NONE) or self.result not in NUMBERS:
            return "void"
        return {INT: "bigint", BOOL: "bool"}.get(self.result, "f64")

    # ------------------------------------------- what the kernel builds on
    def links(self):
        """What the kernel takes for granted besides its arguments, for the runtime to find and check: `adapter.links` of
        the contract. See port/_links.py."""
        order = {id(fn.obj): k for k, fn in enumerate(self.used_fns)}
        classes, names, places = {}, {}, []

        def found(x):
            """The name of a class, function or module, by which it can be found."""
            ref = shapes.ref_of(x, self.names)
            with contextlib.suppress(ImportError, AttributeError):
                if shapes.deref(ref) is x:
                    return ref
            return None

        def thing(x):
            """What a name stood for, as JSON."""
            if type(x) in (int, float):
                return [type(x).__name__, x.hex() if type(x) is float else str(x)]
            if type(x) in (bool, str):
                return [type(x).__name__, x]
            if x is None:
                return ["none"]
            if type(x) is tuple:
                return ["tuple", [thing(y) for y in x]]
            if id(x) in order:
                return ["function", order[id(x)]]
            if type(x) in (staticmethod, classmethod):
                return [type(x).__name__, thing(x.__func__)]
            if type(x) is property:
                return ["property", thing(x.fget)]
            if isinstance(x, types.BuiltinFunctionType) or type(x) is type and x.__module__ in OWN:
                own = [str(x.__module__).partition(".")[0], x.__name__]
                if own[0] in OWN and runtime().genuine(x, *own):
                    return ["own", *own]
            if isinstance(x, (type, types.FunctionType, types.BuiltinFunctionType, types.ModuleType, types.WrapperDescriptorType)):
                ref = found(x)
                if ref is not None and isinstance(x, type):
                    return ["class", ref, shapes.ref_of(type(x), self.names),
                            [[shapes.ref_of(c, self.names), found(c) is not None] for c in x.__mro__]]
                if ref is not None:
                    return ["module" if isinstance(x, types.ModuleType) else "ref", ref]
                if not isinstance(x, types.FunctionType):
                    raise Unsupported(f"`{shapes.ref_of(x, self.names)}` cannot be found by its name")
            return ["a", shapes.ref_of(type(x), self.names)]        # not used, but not of a kind that would matter

        def class_of(cls):
            ref = found(cls)
            if ref is None:
                raise Unsupported(f"the class {shapes.ref_of(cls, self.names)} cannot be found by its name")
            return classes.setdefault(ref, {"ref": ref, "is": thing(cls), "attributes": {}})
        for kind, *what in self.found.values():
            if kind == "class":
                class_of(what[0])
            elif kind == "attribute":
                cls, name, x = what
                class_of(cls)["attributes"][name] = None if x is MISSING else thing(x)
            else:
                (where, name, x), builtin = what, False
                if kind == "global":
                    builtin, where = name not in where.globals, where.globals["__name__"]
                else:
                    where = where.__name__
                where = self.names.get(where, where)
                names[where, name] = {"module": where, "name": name, "is": thing(x), "builtin": builtin}
        strings, things, inherited = set(self.root.params), [], []
        for x in self.layout["leaves"]:
            if x["is"] == "ref" and x["ref"] not in things:
                things.append(x["ref"])
            if x["is"] == "class":
                strings.update(x["attrs"])
                inherited += [[x["class"], a] for a in x["attrs"] if [x["class"], a] not in inherited]
            if "at" in x and x["at"][0].startswith("@") and x["at"][0] not in places:
                places.append(x["at"][0])
            for path in [x.get("at", [])[1:], x.get("item") or ()] + [p for p, _ in x.get("cols", ())] + x.get("nodes", []):
                strings.update(p[1:] for p in path if type(p) is str)
        functions = []
        for fn in self.used_fns[1:]:
            module = fn.globals["__name__"]
            functions.append({"module": self.names.get(module, module), "name": fn.name, "owner": fn.owner, "imports": fn.imports,
                              "text": fn.text,
                              "defaults": [thing(x) for x in fn.obj.__defaults__ or ()],
                              "keywords": {k: thing(x) for k, x in (fn.obj.__kwdefaults__ or {}).items()}})
        module = self.root.globals["__name__"]
        return {"module": self.names.get(module, module), "functions": functions,
                "names": [names[k] for k in sorted(names)], "classes": [classes[k] for k in sorted(classes)],
                "things": [[ref, thing(shapes.deref(ref))] for ref in things], "inherited": inherited, "places": places,
                "strings": sorted(strings)}

    # ----------------------------------------------------------- types
    def say(self, ty):
        """A type for people."""
        if ty in NUMBERS:
            return {INT: "an int", FLOAT: "a float", BOOL: "a bool", MIX: "an int or a float"}[ty]
        kind = ty[0]
        if kind == "tuple":
            return "a tuple"
        if kind == "static":
            obj = self.object(ty)
            return repr(obj) if isinstance(obj, str) else f"{type(obj).__name__} `{getattr(obj, '__name__', obj)}`"
        if kind == "object":
            return f"a {ty[1].cls.__name__}"
        if kind == "seq":
            r = next(iter(ty[1]))
            return {"list": "a list", "items": "a tuple", "bytes": "bytes", "bytearray": "a bytearray"}.get(r.box, "an array")
        return {"none": "None", "row": "a list", "table": "a list", "item": "an item of a list", "opt": "None or something else",
                "loop": "an iterator"}.get(kind, kind)

    def static(self, obj):
        self.keep.append(obj)
        return obj, ("static", id(obj))

    def object(self, ty):
        for o in self.keep:
            if id(o) == ty[1]:
                return o
        raise AssertionError(ty)

    def joined(self, a, b, node, what):
        """The type of a variable that holds an `a` at one time and a `b` at another."""
        if a is None or a == b:
            return b
        if {a, b} <= {INT, FLOAT, MIX}:
            return MIX
        if a == NONE and b in NUMBERS or b == NONE and a in NUMBERS:
            return ("opt", b if a == NONE else a)
        if a[0] == "opt" or b[0] == "opt":
            x, y = a[1] if a[0] == "opt" else a, b[1] if b[0] == "opt" else b
            return ("opt", x if y == NONE else y if x == NONE else self.joined(x, y, node, what))
        if a[0] == b[0] == "tuple" and len(a[1]) == len(b[1]):
            return ("tuple", tuple(self.joined(x, y, node, what) for x, y in zip(a[1], b[1])))
        if a[0] == b[0] == "seq":
            ra, rb = next(iter(a[1])), next(iter(b[1]))
            if (ra.box, ra.ty) == (rb.box, rb.ty):
                return ("seq", a[1] | b[1])
        self.fail(node, f"{what} holds {self.say(a)} at one time and {self.say(b)} at another")

    def classes(self, ty):
        """The registers a value of the type needs."""
        if ty in (INT, BOOL):
            return [I]
        if ty == FLOAT:
            return [F]
        if ty == MIX:
            return [F, I]
        kind = ty[0]
        if kind == "tuple":
            return [c for x in ty[1] for c in self.classes(x)]
        if kind == "opt":
            return [I] + self.classes(ty[1])
        if kind == "seq":
            return [I, I] if len(ty[1]) > 1 else []
        if kind in ("row", "item"):
            return [I, I, I]
        return []

    def regs_of(self, v, ty):
        """The registers of a value, in the order of `classes`."""
        if ty in (INT, BOOL, FLOAT):
            return [v]
        if ty == MIX:
            return list(v)
        kind = ty[0]
        if kind == "tuple":
            return [r for x, t in v for r in self.regs_of(x, t)]
        if kind == "opt":
            return [v[0]] + self.regs_of(*v[1])
        if kind == "seq":
            return [v.ptr, v.len] if len(ty[1]) > 1 else []
        if kind == "row":
            return [v.row, v.ptr, v.len]
        if kind == "item":
            return [v.k, v.ki, v.kf]
        return []

    def of_regs(self, regs, ty):
        """The value of type `ty` in these registers (an iterator)."""
        if ty in (INT, BOOL, FLOAT):
            return next(regs), ty
        if ty == MIX:
            return (next(regs), next(regs)), ty
        kind = ty[0]
        if kind == "tuple":
            return [self.of_regs(regs, t) for t in ty[1]], ty
        if kind == "opt":
            return (next(regs), self.of_regs(regs, ty[1])), ty
        if kind == "seq":
            r = self.anchor(next(iter(ty[1])))
            return (Seq(r, next(regs), next(regs)) if len(ty[1]) > 1 else Seq(r, r.ptr, r.len)), ty
        if kind == "row":
            row, ptr, n = next(regs), next(regs), next(regs)
            return Seq(self.pools[ty[1]], ptr, n, row), ty
        if kind == "item":
            return Item(ty[1], next(regs), next(regs), next(regs), ty[2]), ty
        if kind == "static":
            return self.object(ty), ty
        if kind in ("object", "table"):
            return ty[1], ty
        return None, ty

    def convert(self, v, ty, to, node):
        """A value of type `ty` as one of the wider type `to`."""
        f = self.f
        if ty == to:
            return v
        if to == MIX:
            if ty == FLOAT:
                return v, f.li(0)
            return self.exact_float(v), f.li(1)
        if to[0] == "opt":
            if ty == NONE:
                return f.li(1), self.blank(to[1])
            if ty[0] == "opt":
                return v[0], (self.convert(v[1][0], v[1][1], to[1], node), to[1])
            return f.li(0), (self.convert(v, ty, to[1], node), to[1])
        if to[0] == "tuple":
            return [(self.convert(x, t, u, node), u) for (x, t), u in zip(v, to[1])]
        if to[0] == "seq":
            return v
        raise AssertionError((ty, to))

    def blank(self, ty):
        f = self.f
        return self.of_regs(iter([f.li(0) if c == I else f.lf(0.0) for c in self.classes(ty)]), ty)

    # ------------------------------------------------------- variables
    def registers(self, var):
        if var.run != self.run:
            f = self.f
            var.run = self.run
            var.regs = [f.var(c, var.name) for c in self.classes(var.ty)]
            var.flag = f.var(I, var.name + "_set") if var.checked else None
            self.varregs.update(r.n for r in var.regs)
            if var.ty == INT and var.nonneg:
                self.nonneg.add(var.regs[0].n)
            if var.attribute:
                self.slotregs.update(r.n for r in var.regs)
        return var

    def set_var(self, var, value, node, what):
        v, ty = self.force(value, node)
        if ty == LOOP:
            self.fail(node, f"{what} holds an iterator")
        to = self.joined(var.ty, ty, node, what)
        if to != var.ty:
            var.ty = to
            var.run = -1
            self.learn()
        if var.const is not None:
            is_known, c = self.value_known((v, ty))
            if not is_known or to != ty or (var.const and not same(var.const[0], c)):
                var.const = None
                self.learn()
            elif not var.const:
                var.const = (c,)
                self.learn()
        if to == INT and var.nonneg and v.n not in self.nonneg:
            var.nonneg = False
            self.learn()
        self.registers(var)
        f = self.f
        for d, s in zip(var.regs, self.regs_of(self.convert(v, ty, to, node), to)):
            f.mov(d, s)
        if to == INT:
            self.copied[var.regs[0].n] = v.n
        if not var.passing:
            for x in self.made_in(to):
                self.holders.setdefault(x, set()).add(var)
        if var.checked:
            f.li(1, d=var.flag)
        self.da.add(var)

    def get_var(self, var, node):
        if var.ty is None:
            raise _Unknown(var.name)
        if var not in self.da and not (self.unknown or self.failed):
            if not var.checked:
                var.checked = True
                var.run = -1
                self.learn()
            self.registers(var)
            self.f.bri("eq", var.flag, 0, self.fb)      # not set yet: raises
        self.registers(var)
        if var.const:
            return self.number(var.const[0], node)
        return self.of_regs(iter(var.regs), var.ty)

    def unset(self, var):
        """The variable is new: nothing has been stored in it."""
        self.da.discard(var)
        if var.checked and var.ty is not None:
            self.registers(var)
            self.f.li(0, d=var.flag)

    def fresh(self, value, any_=False):
        """A value that later changes of variables (`any_`), or of attributes, do not touch."""
        v, ty = value
        if ty == LAZY:
            return value
        if ty[0] == "tuple":
            return [self.fresh(x, any_) for x in v], ty
        regs = self.regs_of(v, ty)
        old = self.varregs if any_ else self.slotregs
        if not any(r.n in old for r in regs):
            return value
        return self.of_regs(iter([self.f.copy(r) if r.n in old else r for r in regs]), ty)

    def hold(self, value, *later):
        """`value`, read before the expressions `later` are."""
        kinds = {self.effects(n) for n in later if n is not None}
        return self.fresh(value, "all" in kinds) if kinds - {None} else value

    def effects(self, node):
        """What evaluating it may change: "all" kinds of variables, "attributes", or None."""
        out = None
        for n in ast.walk(node):
            if isinstance(n, ast.NamedExpr):
                return "all"
            if isinstance(n, (ast.Call, ast.Subscript, ast.Attribute, ast.BinOp, ast.Compare)):
                out = "attributes"
        return out

    # ------------------------------------------------------- arguments
    def force(self, value, node):
        """The value of a part of an argument: the kernel takes it as a parameter from now on."""
        v, ty = value
        if ty[0] == "tuple" and self.waits(ty):
            v = [self.force(x, node) for x in v]
            return v, ("tuple", tuple(t for _, t in v))
        if ty[0] == "item" and self.item_shape(v) == "none":
            self.got(value)
            return None, NONE
        if ty == MADE:
            return self.stored(v)
        if ty != LAZY:
            return value
        s, at = v.shape, v.at
        kind = s[0] if isinstance(s, list) else s
        if kind in SHAPE_TYPE:
            ty = SHAPE_TYPE[kind]
            self.leaf(at, lambda: ("scalar", ty))
            if at not in self.values:
                self.values[at] = self.f.var(F if ty == FLOAT else I, "arg")
            return self.values[at], ty
        if kind == "none":
            self.leaf(at, lambda: ("none",))
            return None, NONE
        if kind == "ref":
            obj = shapes.deref(s[1])
            self.leaf(at, lambda: ("ref", obj, s[1]))
            return self.static(obj)
        if kind == "tuple":
            self.leaf(at, lambda: ("node",))
            items = [self.force((Lazy(x, at + (k,)), LAZY), node) for k, x in enumerate(s[1])]
            return items, ("tuple", tuple(t for _, t in items))
        if kind == "object":
            obj = self.param_object(s, at)
            return obj, ("object", obj)
        if kind in ("list", "items", "array", "bytes", "bytearray"):
            box = f"array:{s[1]}" if kind == "array" else kind
            elem = s[1] if kind in ("list", "items") else None
            if elem is None and kind in ("list", "items"):
                self.fail(node, f"nothing is known of the items of `{self.at(at)}`: it was always empty")
            if kind in ("list", "items") and elem not in ("int", "float"):
                t = self.leaf(at, lambda: Table(box, at, elem))
                if t.n is None:
                    t.n = self.f.var(I, "n")
                return t, ("table", t)
            r = self.anchor(self.leaf(at, lambda: self.new_root(box, elem, at, node)))
            return Seq(r, r.ptr, r.len), ("seq", frozenset([r]))
        self.fail(node, f"`{self.at(at)}` is {'a str' if kind == 'str' else 'not the same kind of value in every call'}")

    @staticmethod
    def waits(ty):
        """Whether some of a value of this type is still to be looked at."""
        return ty in (LAZY, MADE) or ty[0] == "tuple" and any(map(StructLowerer.waits, ty[1]))

    @staticmethod
    def at(path):
        out = path[0].rpartition(":")[2]
        for p in path[1:]:
            out += f"[{p}]" if type(p) is int else p
        return out

    def leaf(self, at, make):
        self.touched.add(at)
        if self.leaves.get(at, ("node",)) == ("node",):         # so far only what it is mattered
            new = make()
            if self.leaves.get(at) != new:
                self.leaves[at] = new
                self.learn()
        return self.leaves[at]

    def got(self, value):
        """The code gets this part of the arguments (LAZY, or an item of a table): the glue sees to it that it is there, and of
        the same kind as in the recorded calls, if it was the same in all of them. Its shape."""
        v, ty = value
        s = v.shape if ty == LAZY else self.item_shape(v)
        if isinstance(s, list) and s[0] == "object":
            self.plain_class(shapes.deref(s[1]))
        if ty == LAZY:
            self.leaf(v.at, lambda: ("node",))
        else:
            self.touched.add((id(v.table), v.sub, "node"))
            if v.sub not in v.table.nodes:
                v.table.nodes.append(v.sub)
                self.learn()
        return s

    def kind_of(self, value, node):
        """What a part of the arguments is, as the first word of its shape: something is decided by it."""
        v, ty = value
        s = self.got(value)
        kind = s[0] if isinstance(s, list) else s
        if ty == LAZY and kind in ("any", "none", "ref"):
            self.force(value, node)         # exactly that one, or it fails
        elif kind in ("any", "ref"):
            what = "not the same kind of value in every item" if kind == "any" else "a function, class or module"
            self.fail(node, f"`{self.at(v.table.at + ('[...]',) + v.sub)}` is {what}")
        return kind

    def new_root(self, box, elem, at, node):
        if box in ("list", "items"):
            return Root(box, {"int": "bigint", "float": "f64", "bool": "bool"}[elem], SHAPE_TYPE[elem],
                        ("u8", 1, (0, 1)) if elem == "bool" else None, at)
        code = {"bytes": "B", "bytearray": "B"}.get(box, box[6:])
        if code not in shapes.CODES:
            self.fail(node, f"an array of type code '{code}' is not supported")
        ty, _ = shapes.CODES[code]
        return Root(box, ty, FLOAT if ty == "f64" else INT, WIDTH.get(ty), at)

    def pool(self, box, ty, elem, width):
        if (box, ty) not in self.pools:
            self.pools[box, ty] = Root(box, ty, elem, width, pool=True)
            self.learn()
        r = self.pools[box, ty]
        self.touched.add((box, ty))
        if r.ptr is None:
            f = self.f
            r.ptr, r.len, r.count, r.places = (f.var(I, x) for x in ("pool", "len", "rows", "places"))
        return r

    # -- objects
    @property
    def objects(self):
        return self.infos.setdefault("objects", {})

    def param_object(self, s, at):
        """The object at a place of the arguments."""
        obj = self.objects.get(at)
        if obj is None:
            obj = self.objects[at] = Obj(self.plain_class(shapes.deref(s[1])), at, s)
        self.leaf(at, lambda: ("node",))
        return obj

    def plain_class(self, cls):
        """A class whose objects are what their attributes say, and nothing more."""
        if cls.__getattribute__ is not object.__getattribute__ or cls.__setattr__ is not object.__setattr__ \
                or hasattr(cls, "__getattr__"):
            raise Unsupported(f"{cls.__name__} has its own way to look up attributes")
        self.note("class", cls)
        return cls

    def note(self, kind, *what):
        """Remember what the kernel builds on, once."""
        key = (kind,) + tuple(id(x) if not isinstance(x, (str, int)) else x for x in what)
        if key not in self.found:
            self.found[key] = (kind,) + what

    def class_value(self, cls, name, node):
        """What a class and those it is made of have under a name: (True, value) or (False, None)."""
        for c in cls.__mro__:
            if name in c.__dict__:
                v = c.__dict__[name]
                self.note("attribute", cls, name, v)
                return True, v
        self.note("attribute", cls, name, MISSING)
        return False, None

    def of_class(self, cls, name, node):
        """What `cls.name` is, as in `class_value`, if that is not for the class of the class to say."""
        meta = type(cls)
        if meta is not type:
            if meta.__getattribute__ is not type.__getattribute__ or meta.__setattr__ is not type.__setattr__ \
                    or hasattr(meta, "__getattr__"):
                self.fail(node, f"{meta.__name__}, the class of {cls.__name__}, has its own way to look up attributes")
            has, x = self.class_value(meta, name, node)
            if has and (hasattr(type(x), "__set__") or hasattr(type(x), "__delete__")):
                self.fail(node, f"{cls.__name__}.{name} is a {type(x).__name__} of {meta.__name__}")
        return self.class_value(cls, name, node)

    def unbound(self, x, node, what):
        """The value that a class has for its objects."""
        if isinstance(x, (types.FunctionType, classmethod)):
            self.fail(node, f"{what} is a method that is not called at once")
        return self.python_value(x, node, what)

    def described(self, cls, name, node):
        """The same for an attribute of the class's objects: what is there must not have a way of its own to be read."""
        has, x = self.class_value(cls, name, node)
        if has and (hasattr(type(x), "__get__") or hasattr(type(x), "__set__")) \
                and not isinstance(x, (types.FunctionType, property, staticmethod, classmethod, types.MemberDescriptorType)):
            self.fail(node, f"{cls.__name__}.{name} is a {type(x).__name__}")
        return has, x

    def inherited(self, value, cls, name):
        """The kernel takes `name` from the class: an argument of that class must not have its own."""
        v, ty = value
        if cls.__dictoffset__ and (ty[0] == "item" or v.at is not None):
            key = (v.table.at, v.sub) if ty[0] == "item" else (v.at, None)
            self.touched.add((key, name))
            if name not in self.inherits.setdefault(key, {}):
                self.inherits[key][name] = cls
                self.learn()

    def get_attr(self, value, name, node):
        """value.name"""
        v, ty = value
        if ty == LAZY:
            s, at = v.shape, v.at
            if isinstance(s, list) and s[0] == "object":
                v = self.param_object(s, at)
                ty = ("object", v)
            else:
                v, ty = self.force(value, node)
        if ty[0] == "object":
            cls = v.cls
            has, x = self.described(cls, name, node)
            if has and isinstance(x, property):
                return self.call_function(x.fget, [(v, ty)], {}, node, self_of=cls)
            if name in v.vars:
                if v.at is not None:
                    self.touched.add(v.at + ("." + name,))
                return self.get_var(v.vars[name], node)
            if v.shape is not None and name in v.shape[2]:
                part = Lazy(v.shape[2][name], v.at + ("." + name,)), LAZY
                self.got(part)
                return part
            if has:
                self.inherited((v, ty), cls, name)
                return self.unbound(x, node, f"{cls.__name__}.{name}")
            if v.at is None:
                raise _Unknown(name)
            self.fail(node, f"`{ast.unparse(node)}`: not every {cls.__name__} has it")
        if ty[0] == "item":
            return self.item_part(v, "." + name, node)
        if ty[0] == "static":
            obj = v
            if isinstance(obj, types.ModuleType):
                if type(obj) is not types.ModuleType:
                    self.fail(node, f"the module {obj.__name__} is a {type(obj).__name__}")
                if name not in obj.__dict__:
                    self.fail(node, f"`{ast.unparse(node)}` does not exist")
                x = obj.__dict__[name]
                self.note("module", obj, name, x)
                return self.python_value(x, node, f"{obj.__name__}.{name}")
            if isinstance(obj, type):
                has, x = self.of_class(obj, name, node)
                if has:
                    return self.python_value(x, node, f"{obj.__name__}.{name}")
        self.fail(node, f"`{ast.unparse(node)}`: attribute of {self.say(ty)}")

    def set_attr(self, value, name, x, node):
        v, ty = value
        if ty == LAZY and isinstance(v.shape, list) and v.shape[0] == "object":
            v = self.param_object(v.shape, v.at)
            ty = ("object", v)
        else:
            v, ty = self.force(value, node)
        if ty[0] == "item":
            return self.set_item_part(v, "." + name, x, node)
        if ty[0] != "object":
            self.fail(node, f"sets an attribute of {self.say(ty)}")
        has, c = self.described(v.cls, name, node)
        if has and isinstance(c, property):
            self.fail(node, f"{v.cls.__name__}.{name} is a property")
        if not v.cls.__dictoffset__ and not isinstance(c, types.MemberDescriptorType):
            self.fail(node, f"a {v.cls.__name__} has no place for `{name}`")
        if name not in v.vars:
            var = v.vars[name] = Var(f"{v.cls.__name__}_{name}", attribute=True)
            self.learn()
            if v.at is not None:
                s = v.shape[2].get(name)
                if not isinstance(s, str) or s not in SHAPE_TYPE:
                    self.fail(node, f"stores to `{self.at(v.at)}.{name}`, which is not a number")
                var.ty, var.const, var.nonneg = SHAPE_TYPE[s], None, False
                self.leaves[v.at + ("." + name,)] = ("cell", var.ty)
                raise _Unknown(name)
        var = v.vars[name]
        if v.at is not None:
            self.touched.add(v.at + ("." + name,))
        x = self.force(x, node)
        if v.at is not None and x[1] != var.ty:
            self.fail(node, f"stores {self.say(x[1])} to `{self.at(v.at)}.{name}`, which held {self.say(var.ty)}")
        self.set_var(var, x, node, f"`{v.cls.__name__}.{name}`")

    def python_value(self, x, node, what):
        """An object that is there before the kernel runs, as a value."""
        if type(x) in (int, float, bool):
            return self.number(x, node)
        if x is None:
            return None, NONE
        if type(x) is tuple and len(x) <= MAX_UNROLL:
            items = [self.python_value(y, node, what) for y in x]
            return items, ("tuple", tuple(t for _, t in items))
        if isinstance(x, (staticmethod, classmethod)):
            if isinstance(x, classmethod):
                self.fail(node, f"{what} is a class method")
            x = x.__func__
        if isinstance(x, (str, type, types.ModuleType, types.FunctionType, types.BuiltinFunctionType, types.BuiltinMethodType,
                          types.MethodDescriptorType)):
            return self.static(x)
        self.fail(node, f"{what} is a {type(x).__name__}")

    def number(self, x, node):
        """A constant."""
        v, ty = self.const(x, node)
        self.known[v.n] = x
        if ty == INT and x >= 0:
            self.nonneg.add(v.n)
        return v, ty

    def value_known(self, value):
        """(True, number) if the value is a constant."""
        v, ty = value
        if ty in (INT, FLOAT, BOOL) and v.n in self.known:
            return True, {INT: int, FLOAT: float, BOOL: bool}[ty](self.known[v.n])      # int(True) is in the register of True
        return False, None

    # -- tables: lists of things that are not numbers
    def column(self, t, sub, ty):
        """The place of a part of a table's items: (whether a float, position)."""
        if (sub, ty) not in t.cols:
            t.cols.append((sub, ty))
            t.cols.sort(key=lambda c: [str(p) for p in c[0]])
            self.learn()
        self.touched.add((id(t), (sub, ty)))
        same = [c for c in t.cols if (c[1] == FLOAT) == (ty == FLOAT)]
        return ty == FLOAT, same.index((sub, ty))

    def table_item(self, t, k):
        f = self.f
        ki, kf = self.strides(t)
        if k.n in self.varregs:
            k = f.copy(k)
        item = Item(t, k, f.alui("mul", k, ki) if ki > 1 else k, f.alui("mul", k, kf) if kf > 1 else k)
        return self.item_value(item, t.shape)

    def item_value(self, item, shape):
        """The value of an item of a table, or of a part of it: numbers are read, everything else waits."""
        f, t = self.f, item.table
        kind = shape[0] if isinstance(shape, list) else shape
        if kind in SHAPE_TYPE:
            ty = SHAPE_TYPE[kind]
            is_f, j = self.column(t, item.sub, ty)
            if is_f:
                return f.load("f64", self.floats(t), item.kf, 8, 8 * j), FLOAT
            return f.load("i64", self.ints(t), item.ki, 8, 8 * j), ty
        if kind in ("list", "items", "array", "bytes", "bytearray"):
            box = f"array:{shape[1]}" if kind == "array" else kind
            elem = shape[1] if kind in ("list", "items") else None
            if kind in ("list", "items") and elem not in ("int", "float"):
                raise Unsupported("a list in a list in a list" if elem is not None else "a list of empty lists")
            r = self.new_root(box, elem, None, None)
            self.pool(box, r.ty, r.elem, r.width)
            _, j = self.column(t, item.sub, (box, r.ty))
            return self.row((box, r.ty), f.load("i64", self.ints(t), item.ki, 8, 8 * j))
        return item, ("item", t, item.sub)

    def ints(self, t):
        t.i = t.i or self.f.var(I, "ints")
        return t.i

    def floats(self, t):
        t.f = t.f or self.f.var(I, "floats")
        return t.f

    def row(self, key, k):
        """The inner list with the number `k`."""
        f, r = self.f, self.pools[key]
        at = f.shifti("shl", k, 1)
        a, n = f.load("i64", r.places, at, 8), f.load("i64", r.places, at, 8, 8)
        size = r.width[1] if r.width else 8
        ptr = f.alu("add", r.ptr, f.shifti("shl", a, size.bit_length() - 1) if size > 1 else a)
        return Seq(r, ptr, n, k), ("row", key)

    def item_shape(self, item):
        s = item.table.shape
        for p in item.sub:
            s = s[1][p] if type(p) is int else s[2][p[1:]]
        return s

    def item_part(self, item, part, node):
        """item[part] of a tuple, or item.part."""
        s = self.item_shape(item)
        if type(part) is int:
            if not isinstance(s, list) or s[0] != "tuple":
                self.fail(node, "indexes an item of a list that is not a tuple")
            s = s[1][part]
        else:
            if not isinstance(s, list) or s[0] != "object":
                self.fail(node, f"`{part[1:]}` of an item of a list that is not an object")
            whole = item, ("item", item.table, item.sub)
            self.got(whole)
            cls = shapes.deref(s[1])
            has, x = self.described(cls, part[1:], node)
            if has and isinstance(x, property):
                return self.call_function(x.fget, [whole], {}, node, self_of=cls)
            if part[1:] not in s[2]:
                if has:
                    self.inherited(whole, cls, part[1:])
                    return self.unbound(x, node, f"{cls.__name__}{part}")
                self.fail(node, f"not every {cls.__name__} has `{part[1:]}`")
            s = s[2][part[1:]]
        value = self.item_value(Item(item.table, item.k, item.ki, item.kf, item.sub + (part,)), s)
        if type(part) is str and value[1][0] == "item":
            self.got(value)
        return value

    def set_item_part(self, item, part, x, node):
        s = self.item_shape(item)
        cls = self.plain_class(shapes.deref(s[1]))
        has, c = self.described(cls, part[1:], node)
        if has and isinstance(c, property):
            self.fail(node, f"{cls.__name__}{part} is a property")
        want = SHAPE_TYPE.get(s[2].get(part[1:]) if isinstance(s[2].get(part[1:]), str) else None)
        v, ty = self.force(x, node)
        if want is None or ty != want:
            self.fail(node, f"stores {self.say(ty)} to `{part[1:]}` of an object in a list")
        t, f = item.table, self.f
        is_f, j = self.column(t, item.sub + (part,), ty)
        if not t.mut[is_f]:
            t.mut[is_f] = True
            self.learn()
        if is_f:
            f.store("f64", self.floats(t), v, item.kf, 8, 8 * j)
        else:
            f.store("i64", self.ints(t), v, item.ki, 8, 8 * j)

    # --------------------------------------------------------- calls
    def scope(self, fn, node):
        info = self.info(node, "call", lambda: {"vars": {}, "ret": Var(fn.name, True), "several": fn.returns != 1})
        return Scope(fn, info, len(self.scopes))

    def work(self, scope):
        """Run the body of a function; its value is that of the call."""
        f = self.f
        for var in scope.vars.values():
            self.unset(var)
        scope.end = f.label()
        outer = self.loops, self.site
        scope.in_loop = bool(self.loops) or bool(self.scopes and self.scopes[-1].in_loop)
        self.loops = []
        self.scopes.append(scope)
        if len(self.scopes) > 1:
            self.site = self.site + (id(scope.info),)
        ret = scope.info["ret"]
        try:
            for p in scope.fn.params + scope.fn.kwonly:
                if p in scope.fn.stores:        # it is a variable like any other
                    self.set_name(p, scope.bind.pop(p), scope.fn.node)
            self.unset(ret)
            self.block(scope.fn.body)
            if self.da is not None:
                if scope.broken:
                    raise _Unknown(scope.fn.name)
                self.give_back((None, NONE), scope.fn.node)
            if not scope.reached and scope.broken:
                raise _Unknown(scope.fn.name)
        finally:
            self.loops, self.site = outer
            self.scopes.pop()
        f.place(scope.end)
        if not scope.reached:
            self.da = None
            return None, NONE
        self.da = scope.da
        if not self.scopes:
            return None, NONE
        return self.get_var(ret, scope.fn.node) if scope.info["several"] else scope.value

    def give_back(self, value, node):
        """`return value` of the function being worked."""
        scope, f = self.scopes[-1], self.f
        value = self.force(value, node)
        if len(self.scopes) == 1:
            self.finish(value, node)
        elif scope.info["several"]:
            self.set_var(scope.info["ret"], value, node, f"the result of {scope.fn.name}()")
            f.jmp(scope.end)
        elif scope.reached:             # also falls off its end
            scope.info["several"] = True
            self.learn()
        else:
            scope.value = value
            f.jmp(scope.end)
        scope.da = self._meet(scope.da, self.da) if scope.reached else self.da
        scope.reached = True
        self.da = None

    def finish(self, value, node):
        """The kernel's own result."""
        f = self.f
        v, ty = value
        to = self.joined(self.result, ty, node, "its result")
        if to != self.result:
            self.result = to
            self.learn()
        v = self.convert(v, ty, to, node)
        if to == NONE:
            pass
        elif to in NUMBERS:
            if to == MIX:
                f.bri("ne", v[1], 0, self.fb)       # an int here, a float elsewhere
                v = v[0]
            f.store({INT: "i64", BOOL: "u8"}.get(to, "f64"), self.out or f.var(I), v)
        else:
            self.put_result(v, to, {"i": 0, "f": 0}, node)
        f.jmp(self.ok)

    def put_result(self, v, ty, at, node):
        f = self.f
        if ty == MIX:
            f.bri("ne", v[1], 0, self.fb)
            v, ty = v[0], FLOAT
        if ty == FLOAT:
            f.store("f64", self.values.get(("ret", "f64")) or f.var(I), v, disp=8 * at["f"])
            at["f"] += 1
        elif ty in (INT, BOOL):
            f.store("i64", self.values.get(("ret", "bigint")) or f.var(I), v, disp=8 * at["i"])
            at["i"] += 1
        elif ty[0] == "tuple":
            for x, t in v:
                self.put_result(x, t, at, node)
        elif ty != NONE:
            self.fail(node, f"returns {self.say(ty)}")

    def fn_of(self, obj):
        fn = self.fns.get(obj)
        if fn is None:
            fn = self.fns[obj] = Fn(obj)
            self.used_fns.append(fn)
        return fn

    def call_function(self, obj, args, kwargs, node, self_of=None):
        """Work a call of a Python function in place."""
        fn = self.fn_of(obj)
        if any(s.fn is fn for s in self.scopes):
            self.fail(node, f"{fn.name}() calls itself")
        if len(self.scopes) > MAX_DEPTH:
            self.fail(node, "its calls are too deep")
        scope = self.scope(fn, node)
        scope.tail = id(node) in self.tail
        names = fn.params + fn.kwonly
        if len(args) > len(fn.params):
            self.fail(node, f"{fn.name}() gets {plural(len(args), 'argument')}")
        for name, x in list(zip(fn.params, args)) + list(kwargs.items()):
            if name not in names or name in scope.bind:
                self.fail(node, f"{fn.name}() has no use for the argument `{name}`")
            scope.bind[name] = self.fresh(self.force(x, node) if x[1] == MADE else x)
        defaults = obj.__defaults__ or ()
        given = dict(zip(fn.params[len(fn.params) - len(defaults):], defaults))
        given.update(obj.__kwdefaults__ or {})
        for name in names:
            if name not in scope.bind:
                if name not in given:
                    self.fail(node, f"{fn.name}() gets no `{name}`")
                scope.bind[name] = self.python_value(given[name], node, f"the default of `{name}`")
        return self.work(scope)

    def make_object(self, cls, args, kwargs, node):
        """cls(...)"""
        self.plain_class(cls)
        if type(cls) is not type:
            self.fail(node, f"{cls.__name__} makes its objects in its own way")
        for name in ("__new__", "__del__"):
            has, x = self.class_value(cls, name, node)
            if has and x is not object.__new__:
                self.fail(node, f"{cls.__name__} has a `{name}`")
        obj = self.info(node, "object", lambda: Obj(cls))
        if any(obj in self.made_in(t) for _, t in args + list(kwargs.values())):
            self.fail(node, f"makes a new {cls.__name__} from the one before")
        self.created(obj, node)
        for name, var in obj.vars.items():
            self.unset(var)
            has, x = self.class_value(cls, name, node)
            if has and type(x) in (int, float, bool):       # what it has until it gets its own
                self.set_var(var, self.number(x, node), node, f"`{cls.__name__}.{name}`")
        value = (obj, ("object", obj))
        has, init = self.class_value(cls, "__init__", node)
        if init is not object.__init__:
            if not isinstance(init, types.FunctionType):
                self.fail(node, f"{cls.__name__}.__init__ is not an ordinary function")
            if self.call_function(init, [value] + args, kwargs, node, self_of=cls)[1] != NONE:
                self.fail(node, f"{cls.__name__}.__init__ returns something")
        elif args or kwargs:
            self.fail(node, f"{cls.__name__}() takes no arguments")
        return value

    # -------------------------------------------------------- statements
    def block(self, stmts):
        for s in stmts:
            if self.da is None:
                break       # unreachable
            if len(self.f.code) > MAX_CODE:
                raise TooLong("it is too long once every call in it is worked in place")
            before = set(self.da)
            try:
                meth = getattr(self, "s_" + type(s).__name__, None)
                if meth is None:
                    self.fail(s, f"`{type(s).__name__.lower()}` statements are not supported")
                meth(s)
            except TooLong:
                raise
            except (_Unknown, Unsupported) as e:
                # This run teaches what it can; the next one knows more.
                if isinstance(e, _Unknown):
                    self.unknown = self.unknown or f"line {s.lineno}: `{e}` never gets a value"
                else:
                    self.failed = self.failed or e
                self.scopes[-1].broken = True
                self.da = before

    def s_Expr(self, s):
        if not isinstance(s.value, ast.Constant):
            self.value(s.value)

    def s_Assert(self, s):
        if self.branch(s.test, False, self.fb) == ALWAYS:
            self.da = None

    def s_Return(self, s):
        with self.last(s.value if self.scopes[-1].tail else None):
            value = (None, NONE) if s.value is None else self.value(s.value)
        self.give_back(value, s)

    @contextlib.contextmanager
    def last(self, node):
        """While the value of `node` is worked out: nothing looks at the variable it is for before it gets it."""
        self.tail.add(id(node))
        try:
            yield
        finally:
            self.tail.discard(id(node))

    def s_Break(self, s):
        loop = self.loops[-1]
        self.f.jmp(loop[1])
        loop[2].append(self.da)
        self.da = None

    def s_Continue(self, s):
        loop = self.loops[-1]
        self.f.jmp(loop[0])
        loop[3].append(self.da)
        self.da = None

    def s_Try(self, s):
        # Whatever raises makes the original run, handlers and all.
        if s.finalbody:
            self.fail(s, "`try ... finally` is not supported")
        self.block(s.body)
        if self.da is not None:
            self.block(s.orelse)

    def s_Assign(self, s):
        t = s.targets[0]
        with self.last(s.value if len(s.targets) == 1 and (isinstance(t, ast.Name) or isinstance(t, ast.Attribute)
                                                          and isinstance(t.value, ast.Name)) else None):
            value = self.value(s.value)
            if value[1] == MADE and isinstance(t, (ast.Name, ast.Attribute)):
                value = self.force(value, s)
        if len(s.targets) > 1:
            value = self.fresh(self.force(value, s), True)
        for t in s.targets:
            self.assign(t, value, s)

    def s_AnnAssign(self, s):
        if s.value is not None:
            self.assign(s.target, self.value(s.value), s)

    def s_AugAssign(self, s):
        op, t = type(s.op).__name__, s.target
        if isinstance(t, ast.Name):
            left = self.hold(self.need(self.lookup(t.id, t), t), s.value)
            self.set_name(t.id, self.updated(op, left, self.expr(s.value), s.value, s), s)
        elif isinstance(t, ast.Attribute):
            base, name = self.value(t.value), self.scopes[-1].fn.attr(t.attr)
            left = self.hold(self.need(self.get_attr(base, name, t), t), s.value)
            self.set_attr(base, name, self.updated(op, left, self.expr(s.value), s.value, s), s)
        elif isinstance(t, ast.Subscript) and not isinstance(t.slice, ast.Slice):
            base = self.hold(self.value(t.value), t.slice, s.value)
            key = self.hold(self.value(t.slice), s.value)
            v, ty = self.opened(base, t)
            if ty[0] in ("seq", "row"):
                at = self.position(v.len, key, s)
                left = self.element(v, at)
                self.set_element(v, at, self.binop(op, left, self.expr(s.value), s.value, s), s)
            else:
                left = self.hold(self.need(self.get_item((v, ty), key, t), t), s.value)
                self.set_item((v, ty), key, self.updated(op, left, self.expr(s.value), s.value, s), s)
        else:
            self.fail(s, "unsupported target of an assignment")

    def assign(self, t, value, node):
        if isinstance(t, ast.Name):
            self.set_name(t.id, value, node)
        elif isinstance(t, (ast.Tuple, ast.List)):
            if any(isinstance(x, ast.Starred) for x in t.elts):
                self.fail(node, "a starred target is not supported")
            items = self.items(value, node, len(t.elts))
            if len(items) != len(t.elts):
                self.fail(node, f"{plural(len(items), 'value')} for {plural(len(t.elts), 'target')}")
            for x, v in zip(t.elts, [self.fresh(v, True) for v in items]):
                self.assign(x, v, node)
        elif isinstance(t, ast.Attribute):
            self.set_attr(self.value(t.value), self.scopes[-1].fn.attr(t.attr), value, node)
        elif isinstance(t, ast.Subscript) and not isinstance(t.slice, ast.Slice):
            value = self.hold(value, t)
            base = self.hold(self.value(t.value), t.slice)
            self.set_item(base, self.value(t.slice), value, node)
        else:
            self.fail(node, "unsupported target of an assignment")

    def s_If(self, s):
        f = self.f
        else_l, end = f.label(), f.label()
        known = self.branch(s.test, False, else_l)
        before, body, orelse = set(self.da), None, None
        if known != ALWAYS:
            self.block(s.body)
            body = self.da
            if body is not None and s.orelse and known is None:
                f.jmp(end)
        f.place(else_l)
        if known != NEVER:
            self.da = set(before)
            self.block(s.orelse)
            orelse = self.da
        f.place(end)
        self.da = self._meet(body, orelse)

    def looping(self, body, cont, out):
        """Run the body of a loop: what is set at its end, and at each `break`."""
        self.loops.append((cont, out, [], []))
        self.block(body)
        _, _, breaks, continues = self.loops.pop()
        for da in continues:
            self.da = self._meet(self.da, da)
        self.f.place(cont)
        return breaks

    def after_loop(self, s, da, breaks, end, out):
        """What follows a loop: `else` if it came to its end (with `da` set), and where a `break` goes."""
        self.f.place(end)
        self.da = da
        if da is not None:
            self.block(s.orelse)
        for b in breaks:
            self.da = self._meet(self.da, b)
        self.f.place(out)

    def s_While(self, s):
        f = self.f
        top, cont, end, out = f.label(), f.label(), f.label(), f.label()
        # rotated: the test before the first iteration, then at the bottom
        first = self.branch(s.test, False, end)
        before = set(self.da)
        breaks, last = [], NEVER
        if first != ALWAYS:
            f.place(top)
            breaks = self.looping(s.body, cont, out)
            if self.da is not None:
                last = self.branch(s.test, True, top)
        self.after_loop(s, None if first == NEVER and last == ALWAYS else before, breaks, end, out)

    def s_For(self, s):
        v, ty = self.opened(self.value(s.iter), s.iter)
        if ty[0] == "tuple":
            return self.unroll(s, v)
        f = self.f
        top, cont, end, out = f.label(), f.label(), f.label(), f.label()
        if ty == LOOP and isinstance(v, Range) and self.counted(s, v, top, cont, end, out):
            return
        loop = self.loop_over((v, ty), s.iter)
        k = f.var(I, "k")
        f.li(0, d=k)
        self.nonneg.add(k.n)
        self.below[k.n] = {loop.n.n}
        self.empty(loop.n, end)
        before = set(self.da)
        f.place(top)
        facts = self.assign_each(s.target, loop.at(k), s)
        over = self.made_in(ty)
        self.iterated += over
        breaks = self.looping(s.body, cont, out)
        del self.iterated[len(self.iterated) - len(over):]
        f.alui("add", k, 1, d=k)
        f.br("ult", k, loop.n, top)
        for n in facts:
            self.below.pop(n, None)
        self.after_loop(s, before, breaks, end, out)

    def empty(self, n, end):
        """Jump to `end` if there is nothing to loop over."""
        known, c = self.value_known((n, INT))
        if known and c <= 0:
            self.f.jmp(end)
        elif not known:
            self.f.bri("eq", n, 0, end)

    def assign_each(self, target, value, s):
        """Set the variables of a loop. What is known of a counter holds for a variable with its number as long as
        the loop's body does not set it."""
        self.assign(target, value, s)
        facts = []
        for name in _stores([target]) - _stores(s.body):
            var = self.scopes[-1].vars.get(name)
            if var is not None and var.ty == INT and var.run == self.run:
                n = var.regs[0].n
                if self.copied.get(n) in self.below:
                    self.below[n] = self.below[self.copied[n]]
                    facts.append(n)
        return facts

    def counted(self, s, r, top, cont, end, out):
        """`for i in range(...)`, with the variable itself (or a copy of it) as the counter."""
        f = self.f
        start, stop, step = r.start, r.stop, r.step
        known, c = self.value_known((step, INT))
        if known and c == 0:
            self.fail(s, "range() with a step of 0")
        up = c > 0 if known else True if step.n in self.nonneg else None
        if not known:
            f.bri("eq", step, 0, self.fb)       # ValueError
        name = s.target.id if isinstance(s.target, ast.Name) else None
        if name is None:
            return False
        read = name in self.scopes[-1].fn.reads
        var = self.var(name) if read else None
        direct = read and known and c == 1 and name not in _stores(s.body) and var.ty in (None, INT)
        cond = {True: ("ge", "lt"), False: ("le", "gt"), None: (None, None)}[up]
        neg, go = f.label(), f.label()
        done, a = self.value_known((start, INT))
        done2, b = self.value_known((stop, INT))
        if done and done2 and known:
            if not range(a, b, c):
                f.jmp(end)
        elif up is None:
            f.bri("lt", step, 0, neg)
            f.br("ge", start, stop, end)
            f.jmp(go)
            f.place(neg)
            f.br("le", start, stop, end)
            f.place(go)
        else:
            f.br(cond[0], start, stop, end)
        before = set(self.da)
        if direct:
            self.set_name(name, (start, INT), s)
            if var.const is not None:
                var.const = None
                self.learn()
            k = var.regs[0]
            self.da.add(var)
        else:
            k = f.var(I, "k")
            f.mov(k, start)
            if start.n in self.nonneg and up:
                self.nonneg.add(k.n)
            elif up is False and done2 and b >= -1:
                self.nonneg.add(k.n)
        self.below[k.n] = {stop.n} if up else set()
        f.place(top)
        facts = [k.n]
        if not direct and read:
            facts += self.assign_each(s.target, (k, INT), s)
        breaks = self.looping(s.body, cont, out)
        if known and c == 1:
            f.alui("add", k, 1, d=k)            # k < stop: no overflow
            f.br("lt", k, stop, top)
            if direct:
                f.alui("sub", k, 1, d=k)        # Python leaves it at the last value
        elif up is None:
            neg = f.label()
            f.ovf("add", k, step, end, d=k)     # past the last one that fits is past the end
            f.bri("lt", step, 0, neg)
            f.br("lt", k, stop, top)
            f.jmp(end)
            f.place(neg)
            f.br("gt", k, stop, top)
        else:
            f.ovf("add", k, step, end, d=k)
            f.br(cond[1], k, stop, top)
        for n in facts:
            self.below.pop(n, None)
        self.after_loop(s, before, breaks, end, out)
        return True

    def unroll(self, s, items):
        """A loop over a tuple: its body once for every item."""
        if len(items) > MAX_UNROLL:
            self.fail(s, f"loops over a tuple of {len(items)} items")
        f = self.f
        out, end, breaks = f.label(), f.label(), []
        for x in [self.fresh(x, True) for x in items]:
            if self.da is None:
                break
            self.assign(s.target, x, s)
            breaks += self.looping(s.body, f.label(), out)
        self.after_loop(s, self.da, breaks, end, out)

    def loop_over(self, value, node):
        """The Loop of anything that can be iterated."""
        f = self.f
        v, ty = self.opened(value, node)
        if ty == LOOP and isinstance(v, Loop):
            return v
        if ty == LOOP:
            start, stop, step = v.start, v.stop, v.step
            known, c = self.value_known((step, INT))
            if known and c == 1:
                a_known, a = self.value_known((start, INT))
                n = f.var(I, "n")
                done = f.label()
                f.li(0, d=n)
                f.br("ge", start, stop, done)
                f.alu("sub", stop, start, d=n)  # may not fit in an int64, but does in an unsigned one
                f.place(done)

                def at(k):
                    if a_known and a == 0:
                        return k, INT
                    x = f.alu("add", start, k)
                    if start.n in self.nonneg:
                        self.nonneg.add(x.n)
                    return x, INT
                return Loop(n, at)
            if not known:
                f.bri("eq", step, 0, self.fb)
            n = self.range_len(start, stop, step)
            return Loop(n, lambda k: (f.alu("add", start, f.alu("mul", k, step)), INT))
        if ty[0] in ("seq", "row"):
            return Loop(v.len, lambda k: self.element(v, k))
        if ty[0] == "table":
            return Loop(v.n, lambda k: self.table_item(v, k))
        self.fail(node, f"iterates over {self.say(ty)}")

    # -------------------------------------------------------- conditions
    def branch(self, node, when, L):
        """Jump to L when the truth of `node` equals `when`: ALWAYS or NEVER if that is known beforehand, else None."""
        f = self.f
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            return self.branch(node.operand, not when, L)
        if isinstance(node, ast.BoolOp):
            out, first = NEVER, None
            skip = f.label()
            for k, v in enumerate(node.values):
                last = k == len(node.values) - 1
                if isinstance(node.op, ast.And) != when:    # one of them decides
                    known = self.branch(v, when, L)
                    if known == ALWAYS:
                        out = ALWAYS if out == NEVER or last else None
                        break
                    out = None if known is None else out
                else:                                       # it takes all of them
                    known = self.branch(v, when if last else not when, L if last else skip)
                    if last:
                        out = known if out == NEVER or known == NEVER else None
                    elif known == ALWAYS:
                        out = NEVER
                        break
                    elif known is None:
                        out = None
                first = first or set(self.da)
            f.place(skip)
            self.da = first or self.da
            return out
        if isinstance(node, ast.Compare):
            left = self.value(node.left)
            skip, out = f.label(), NEVER
            for k, (op, right) in enumerate(zip(node.ops, node.comparators)):
                left = self.hold(left, right)
                right = self.value(right)
                if k == len(node.ops) - 1:
                    known = self.compare_jump(type(op).__name__, left, right, when, L, node)
                    out = known if out == NEVER or known == (NEVER if when else ALWAYS) else None
                    break
                right = self.fresh(self.force(right, node), True)
                known = self.compare_jump(type(op).__name__, left, right, False, skip if when else L, node)
                if known == ALWAYS:
                    out = (NEVER if when else ALWAYS) if out == NEVER else None if not when else NEVER
                    break
                out = None if known is None else out
                left = right
            f.place(skip)
            return out
        return self.truth_jump(self.value(node), when, L, node)

    def jump(self, truth, when, L):
        """Jump to L if `truth`, a bool or the register of one, equals `when`."""
        if type(truth) is not bool:
            self.f.bri("ne" if when else "eq", truth, 0, L)
            return None
        if truth != when:
            return NEVER
        self.f.jmp(L)
        return ALWAYS

    def truth_jump(self, value, when, L, node):
        f = self.f
        v, ty = self.opened(value, node)
        known, c = self.value_known((v, ty))
        if known:
            return self.jump(bool(c), when, L)
        if ty in (FLOAT, MIX):
            f.fbr("ne" if when else "eq", v if ty == FLOAT else v[0], f.lf(0.0), L)     # a nan is true
            return None
        if ty in (INT, BOOL):
            return self.jump(v, when, L)
        kind = ty[0]
        if kind == "none":
            return self.jump(False, when, L)
        if kind == "static":
            return self.jump(bool(v) if isinstance(v, str) else True, when, L)
        if kind == "tuple":
            return self.jump(bool(v), when, L)
        if kind in ("seq", "row"):
            return self.jump(v.len, when, L)
        if kind == "table":
            return self.jump(v.n, when, L)
        if kind == "opt":
            skip = f.label()
            f.bri("ne", v[0], 0, skip if when else L)
            self.truth_jump(v[1], when, L, node)
            f.place(skip)
            return None
        cls = self.class_of((v, ty), node)
        if self.class_value(cls, "__bool__", node)[0]:
            return self.jump(self.told((v, ty), "__bool__", [], node), when, L)
        if self.class_value(cls, "__len__", node)[0]:
            return self.truth_jump(self.length((v, ty), node), when, L, node)
        return self.jump(True, when, L)

    def compare_jump(self, op, left, right, when, L, node):
        """Jump to L when `left op right` is `when`."""
        f = self.f
        if op in CMP:
            pair = self.numbers(left, right, node)
            if pair is not None:
                (a, ta), (b, tb) = pair
                (ka, x), (kb, y) = self.value_known((a, ta)), self.value_known((b, tb))
                if ka and kb:
                    return self.jump(COMPARE[op](x, y), when, L)
                cond = CMP[op]
                if ta in (INT, BOOL) and tb in (INT, BOOL):
                    if ka:
                        a, b, cond, kb, y = b, a, SWAP[cond], True, x
                    if kb:
                        f.bri(cond if when else A.NEG_INT[cond], a, int(y), L)
                    else:
                        f.br(cond if when else A.NEG_INT[cond], a, b, L)
                else:
                    a, b = self.compared(a, ta), self.compared(b, tb)
                    f.fbr(cond if when else A.neg_fcond(cond), a, b, L)
                return None
        return self.jump(self.compare(op, left, right, node), when, L)

    def compared(self, v, ty):
        """A number as the float to compare: exactly, or the kernel falls back."""
        return v if ty == FLOAT else v[0] if ty == MIX else self.exact_float(v)

    def numbers(self, left, right, node):
        """The two values if both are numbers, else None."""
        left, right = self.opened(left, node), self.opened(right, node)
        if left[1] in OPTIONAL and right[1] in OPTIONAL:
            return self.need(left, node), self.need(right, node)
        return None

    def compare(self, op, left, right, node):
        """`left op right`: a bool, or the register of one."""
        f = self.f
        if op in ("Is", "IsNot"):
            t = self.identical(left, right, node)
            return self.negated(t) if op == "IsNot" else t
        if op in ("In", "NotIn"):
            t = self.contains(right, left, node)
            return self.negated(t) if op == "NotIn" else t
        if op not in CMP:
            self.fail(node, f"comparison `{op}` is not supported")
        pair = self.numbers(left, right, node)
        if pair is not None:
            (a, ta), (b, tb) = pair
            (ka, x), (kb, y) = self.value_known((a, ta)), self.value_known((b, tb))
            if ka and kb:
                return COMPARE[op](x, y)
            if ta in (INT, BOOL) and tb in (INT, BOOL):
                return f.seti(CMP[op], a, int(y)) if kb else f.set(CMP[op], a, b)
            return f.fset(CMP[op], self.compared(a, ta), self.compared(b, tb))
        (a, ta), (b, tb) = self.opened(left, node), self.opened(right, node)
        if op in ("Eq", "NotEq"):
            t = None
            if ta[0] == tb[0] == "tuple":
                t = len(a) == len(b)
                for x, y in zip(a, b):
                    t = t and self.both(t, self.same_item(x, y, node))
            elif NONE in (ta, tb) and not {ta[0], tb[0]} & {"object", "item"}:
                t = self.identical((a, ta), (b, tb), node)
            elif ta[0] == tb[0] == "static":
                t = a == b
            if t is not None:
                return self.negated(t) if op == "NotEq" else t
        if ta[0] in ("object", "item"):
            name, cls = RICH[op], self.class_of((a, ta), node)
            other = self.class_of((b, tb), node) if tb[0] in ("object", "item") else None
            if other not in (None, cls) and issubclass(other, cls):     # Python asks the more special one first
                self.fail(node, f"compares a {cls.__name__} with a {other.__name__}, which is one, too")
            _, x = self.class_value(cls, name, node)
            if isinstance(x, types.FunctionType):
                return self.told((a, ta), name, [(b, tb)], node)
            if op == "NotEq" and x is object.__ne__ and self.class_value(cls, "__eq__", node)[1] is not object.__eq__:
                return self.negated(self.told((a, ta), "__eq__", [(b, tb)], node))
            if op in ("Eq", "NotEq") and x is getattr(object, name) and tb == NONE:
                return op == "NotEq"
        self.fail(node, f"compares {self.say(ta)} with {self.say(tb)}")

    def told(self, value, name, args, node):
        """What a method says that has to answer with a bool: one, or the register of one."""
        v, ty = self.need(self.call_method(value, name, args, node), node)
        if ty != BOOL:
            self.fail(node, f"a `{name}` that gives {self.say(ty)}")
        known, c = self.value_known((v, ty))
        return c if known else v

    def length(self, value, node):
        """len() of an object."""
        v, ty = self.as_int(*self.need(self.call_method(value, "__len__", [], node), node))
        if ty != INT:
            self.fail(node, f"a `__len__` that gives {self.say(ty)}")
        if v.n not in self.nonneg:
            v = self.f.copy(v)
            self.f.bri("lt", v, 0, self.fb)         # ValueError
            self.nonneg.add(v.n)
        return v, INT

    def same_item(self, x, y, node):
        """`x is y or x == y`, as sequences compare their items: a nan may be the same object, which only Python knows."""
        x, y = self.force(x, node), self.force(y, node)
        for _, ty in (x, y):
            if ty[0] in ("object", "item"):
                self.fail(node, f"looks for or compares {self.say(ty)} in a sequence")
        if x[1] in (FLOAT, MIX) and y[1] in (FLOAT, MIX):
            v = x[0] if x[1] == FLOAT else x[0][0]
            if not self.value_known((v, FLOAT))[0]:
                self.f.fbr("uno", v, v, self.fb)
        return self.compare("Eq", x, y, node)

    def negated(self, t):
        return (not t) if type(t) is bool else self.f.alui("xor", t, 1)

    def both(self, a, b):
        if type(a) is bool:
            return b if a else False
        if type(b) is bool:
            return a if b else False
        return self.f.alu("and", a, b)

    def identical(self, left, right, node):
        """`left is right`"""
        for x, y in ((left, right), (right, left)):
            if self.nothing(y):
                self.force(y, node)
                return self.absent(x, node)
        (a, ta), (b, tb) = self.opened(left, node), self.opened(right, node)
        if ta[0] == tb[0] == "static" and not isinstance(a, str) and not isinstance(b, str):
            return a is b
        if ta[0] == tb[0] == "object" and a is b:
            return True
        if BOOL in (ta, tb) and ta in NUMBERS and tb in NUMBERS and MIX not in (ta, tb):
            return ta == tb and self.compare("Eq", (a, ta), (b, tb), node)
        self.fail(node, f"`is` with {self.say(ta)} and {self.say(tb)}")

    def nothing(self, value):
        """Whether a value was None in every call."""
        v, ty = value
        return ty == NONE or ty == LAZY and v.shape == "none" or ty[0] == "item" and self.item_shape(v) == "none"

    def absent(self, value, node):
        """`value is None`: a bool, or the register of one."""
        v, ty = value
        if ty == LAZY or ty[0] == "item":
            return self.kind_of(value, node) == "none"
        return v[0] if ty[0] == "opt" else ty == NONE

    def contains(self, seq, x, node):
        """`x in seq`"""
        f = self.f
        v, ty = self.opened(seq, node)
        if ty[0] == "tuple":
            x = self.force(x, node)
            found = False
            for y in v:
                t = self.same_item(x, y, node)
                if t is True:
                    return True
                if t is not False:
                    found = t if found is False else f.alu("or", found, t)
            return found
        if ty[0] == "static" and isinstance(v, str):
            y, ty = self.force(x, node)
            if ty[0] == "static" and isinstance(y, str):
                return y in v
        if ty[0] in ("seq", "row"):
            x = self.need(x, node)
            of_bytes = self.box_of(ty) in ("bytes", "bytearray")
            if of_bytes:
                x = self.as_int(*x)
            if x[1] not in NUMBERS or of_bytes and x[1] != INT:
                self.fail(node, f"looks for {self.say(x[1])} in {self.say(ty)}")
            if of_bytes:
                f.bri("ugt", x[0], 255, self.fb)        # Python raises an exception
            t, k = f.var(I, "found"), f.var(I, "k")
            top, end = f.label(), f.label()
            f.li(0, d=t)
            f.li(0, d=k)
            f.bri("eq", v.len, 0, end)
            f.place(top)
            t2 = self.same_item(x, self.element(v, k), node)
            f.mov(t, f.li(int(t2)) if type(t2) is bool else t2)
            f.bri("ne", t, 0, end)
            f.alui("add", k, 1, d=k)
            f.br("ult", k, v.len, top)
            f.place(end)
            return t
        if ty[0] in ("object", "item") and self.class_value(self.class_of((v, ty), node), "__contains__", node)[0]:
            return self.truth(self.call_method((v, ty), "__contains__", [x], node), node)
        self.fail(node, f"looks for something in {self.say(ty)}")

    def truth(self, value, node):
        """Whether a value is true: a bool, or the register of one."""
        v, ty = self.opened(value, node)
        if ty == BOOL:
            known, c = self.value_known((v, ty))
            return c if known else v
        return self.settle(lambda L: self.truth_jump((v, ty), False, L, node))

    def settle(self, jump):
        """1 if `jump` does not jump to the label it gets, else 0."""
        f = self.f
        t, done = f.var(I, "truth"), f.label()
        f.li(0, d=t)
        known = jump(done)
        if known is None:
            f.li(1, d=t)
        f.place(done)
        return t if known is None else known == NEVER

    def bool_value(self, t, node):
        return self.number(t, node) if type(t) is bool else (t, BOOL)

    # ------------------------------------------------------- expressions
    def value(self, e):
        """The value of an expression; of a part of an argument that nothing has looked at yet, only where it is."""
        meth = getattr(self, "e_" + type(e).__name__, None)
        if meth is None:
            self.fail(e, f"expression `{type(e).__name__}` is not supported")
        return meth(e)

    def expr(self, e):
        return self.need(self.value(e), e)

    def opened(self, value, node):
        """A value, with a part of an argument taken as a parameter as far as its kind needs: an object, or a tuple's
        items, still wait to be looked at."""
        v, ty = value
        if ty == MADE and v.n is None and v.box == "list":
            return v.items, ("tuple", tuple(t for _, t in v.items))
        if ty == LAZY and isinstance(v.shape, list):
            if v.shape[0] == "object":
                obj = self.param_object(v.shape, v.at)
                return obj, ("object", obj)
            if v.shape[0] == "tuple":
                self.leaf(v.at, lambda: ("node",))
                items = [(Lazy(x, v.at + (k,)), LAZY) for k, x in enumerate(v.shape[1])]
                return items, ("tuple", (LAZY,) * len(items))
        if ty[0] == "item":
            s = self.item_shape(v)
            if s[0] == "tuple":
                self.got(value)
                items = [self.item_part(v, k, node) for k in range(len(s[1]))]
                return items, ("tuple", tuple(t for _, t in items))
        return (v, ty) if ty[0] == "tuple" else self.force((v, ty), node)

    def need(self, value, node):
        """A value that is not None."""
        v, ty = self.force(value, node)
        if ty[0] == "opt":
            self.f.bri("ne", v[0], 0, self.fb)      # None: raises
            return v[1]
        return v, ty

    def items(self, value, node, count):
        """The items of a value that is taken apart into `count` ones."""
        v, ty = self.opened(value, node)
        if ty[0] == "opt":
            v, ty = self.need((v, ty), node)
        if ty[0] == "tuple":
            return v
        if ty[0] in ("seq", "row"):
            self.f.bri("ne", v.len, count, self.fb)
            return [self.element(v, None, k) for k in range(count)]
        if ty[0] == "table":
            self.f.bri("ne", v.n, count, self.fb)
            return [self.table_item(v, self.f.li(k)) for k in range(count)]
        self.fail(node, f"takes {self.say(ty)} apart")

    def e_Constant(self, e):
        return self.python_value(e.value, e, "the constant")

    def e_Name(self, e):
        return self.lookup(e.id, e)

    def e_Attribute(self, e):
        return self.get_attr(self.value(e.value), self.scopes[-1].fn.attr(e.attr), e)

    def e_Tuple(self, e):
        items = []
        for k, x in enumerate(e.elts):
            if isinstance(x, ast.Starred):
                self.fail(e, "`*` in a tuple is not supported")
            x = self.value(x)
            items.append(self.hold(self.force(x, e) if x[1] == MADE else x, *e.elts[k + 1:]))
        return items, ("tuple", tuple(t for _, t in items))

    def e_List(self, e):
        return Made(e, "list", self.e_Tuple(e)[0]), MADE

    def e_NamedExpr(self, e):
        value = self.force(self.value(e.value), e)
        self.assign(e.target, value, e)
        return value

    def e_Subscript(self, e):
        base = self.hold(self.value(e.value), e.slice)
        if isinstance(e.slice, ast.Slice):
            self.fail(e, "slices are not supported")
        return self.get_item(base, self.value(e.slice), e)

    def e_Compare(self, e):
        if len(e.ops) > 1:
            return self.bool_value(self.settle(lambda L: self.branch(e, False, L)), e)
        left = self.hold(self.value(e.left), e.comparators[0])
        return self.bool_value(self.compare(type(e.ops[0]).__name__, left, self.value(e.comparators[0]), e), e)

    def e_UnaryOp(self, e):
        f = self.f
        if isinstance(e.op, ast.Not):
            return self.bool_value(self.settle(lambda L: self.branch(e, False, L)), e)
        v, ty = self.expr(e.operand)
        if isinstance(e.op, ast.Invert) and ty == BOOL:
            self.fail(e, "`~` of a bool: Python warns about it")
        v, ty = self.as_int(v, ty)
        known, c = self.value_known((v, ty))
        if ty in NUMBERS and isinstance(e.op, ast.UAdd):
            return v, ty
        if isinstance(e.op, ast.USub):
            if known and c != INT64_MIN:
                return self.number(-c, e)
            if ty == INT:
                return f.neg_ovf(v, self.fb), INT
            if ty == MIX:
                f.bri("ne", v[1], 0, self.fb)       # -0 is 0, -0.0 is not 0.0
                v = v[0]
            if ty in (FLOAT, MIX):
                return f.fun("neg", v), FLOAT
        if isinstance(e.op, ast.Invert) and ty == INT:
            return (self.number(~c, e) if known else (f.not_(v), INT))
        self.fail(e, f"unary operator on {self.say(ty)}")

    def e_BinOp(self, e):
        masked = self.masked(e)
        if masked is not None:
            self.nonneg.add(masked.n)
            return masked, INT
        left = self.hold(self.value(e.left), e.right)
        right = self.value(e.right)
        if isinstance(e.op, ast.Mult) and MADE in (left[1], right[1]):
            return self.repeated(left[0], right, e) if left[1] == MADE else self.repeated(right[0], left, e)
        return self.binop(type(e.op).__name__, left, right, e.right, e)

    def e_BoolOp(self, e):
        if self.peek(e) == BOOL:
            return self.bool_value(self.settle(lambda L: self.branch(e, False, L)), e)
        f = self.f
        is_and, done = isinstance(e.op, ast.And), f.label()
        var = self.info(e, "either", lambda: Var("either", True))
        used, first = False, None
        for k, node in enumerate(e.values):
            x = self.force(self.value(node), node)
            known = None
            if k < len(e.values) - 1:
                known = self.truth_known(x, node)
                if known == is_and:
                    continue            # it is not this one
            if not used and (known is not None or k == len(e.values) - 1):
                return x
            self.set_var(var, x, e, "the value")
            used, first = True, first or set(self.da)
            if known is not None or k == len(e.values) - 1:
                break
            self.truth_jump(x, not is_and, done, node)
        f.place(done)
        self.da = first
        return self.get_var(var, e)

    def truth_known(self, value, node):
        """Whether a value is true, if that is known beforehand."""
        v, ty = value
        known, c = self.value_known(value)
        if known:
            return bool(c)
        if ty in NUMBERS or ty[0] in ("seq", "row", "table", "opt", "object", "item"):
            return None
        return ty != NONE and (bool(v) if isinstance(v, (str, list)) else True)

    def e_IfExp(self, e):
        f = self.f
        other, done = f.label(), f.label()
        known = self.branch(e.test, False, other)
        if known is not None:
            f.place(other)
            return self.value(e.body if known == NEVER else e.orelse)
        var = self.info(e, "either", lambda: Var("either", True))
        before = set(self.da)
        self.set_var(var, self.value(e.body), e, "the value")
        f.jmp(done)
        body, self.da = self.da, before
        f.place(other)
        self.set_var(var, self.value(e.orelse), e, "the value")
        f.place(done)
        self.da = self._meet(body, self.da)
        return self.get_var(var, e)

    # -- names
    def var(self, name):
        vs = self.scopes[-1].vars
        if name not in vs:
            vs[name] = Var(name)
        return vs[name]

    def set_name(self, name, value, node):
        if name in self.scopes[-1].fn.reads:
            self.set_var(self.var(name), value, node, f"`{name}`")

    def lookup(self, name, node):
        scope = self.scopes[-1]
        if name in scope.bind:
            return scope.bind[name]
        if name in scope.fn.stores:
            return self.get_var(self.var(name), node)
        return self.global_value(scope.fn, name, node)

    def global_value(self, fn, name, node):
        where = fn.globals
        if name not in where:
            where = where.get("__builtins__", builtins)
            where = where if isinstance(where, dict) else where.__dict__
            if name not in where:
                self.fail(node, f"unknown name `{name}`")
        x = where[name]
        if type(x) in (list, array.array, bytes, bytearray) or type(x) is tuple and len(x) > shapes.TUPLE_ITEMS \
                or not isinstance(x, (type, types.ModuleType, types.FunctionType)) and shapes.attributes(x) is not None:
            place = shapes.global_place(fn.globals["__name__"], name)
            if place not in self.shapes:
                self.shapes[place] = shapes.observe(x, self.names)
            part = Lazy(self.shapes[place], (place,)), LAZY
            self.got(part)
            return part
        self.note("global", fn, name, x)
        return self.python_value(x, node, f"`{name}`")

    # -- items
    def position(self, n, key, node, k=None):
        """The place in a sequence of length `n` that an index stands for; k: a constant one."""
        f = self.f
        if k is None:
            v, ty = self.as_int(*self.need(key, node))
            if ty == MIX:
                f.bri("eq", v[1], 0, self.fb)       # a float is no index
                v, ty = f.f2i(v[0]), INT
            if ty != INT:
                self.fail(node, f"indexes with {self.say(ty)}")
            known, k = self.value_known((v, ty))
            if not known:
                k = None
        n_known, c = self.value_known((n, INT))
        if k is not None:
            if n_known and not -c <= k < c:
                self.fail(node, "an index that is always out of range")
            if not n_known:
                f.bri("ule" if k >= 0 else "ult", n, k if k >= 0 else -k, self.fb)      # IndexError
            return self.number(k if k >= 0 else c + k, node)[0] if k >= 0 or n_known else f.alui("sub", n, -k)
        if v.n in self.nonneg:
            if any(b == n.n or n_known and self.known.get(b, math.inf) <= c for b in self.below.get(v.n, ())):
                return v
            f.br("uge", v, n, self.fb)
            return v
        t, ok = f.copy(v), f.label()
        f.br("ult", t, n, ok)
        f.alu("add", t, n, d=t)
        f.br("uge", t, n, self.fb)                  # negative after wrapping, too
        f.place(ok)
        self.nonneg.add(t.n)
        return t

    def element(self, seq, k, at=None):
        """The item of a sequence of numbers at a checked place (`at`: a constant one)."""
        f, r = self.f, seq.root
        if r.elem == MIX:
            k = self.number(2 * at, None)[0] if at is not None else f.alui("mul", k, 2)
            return (f.load("f64", seq.ptr, k, 8), f.load("i64", seq.ptr, k, 8, 8)), MIX
        kind, size = (r.width[0], r.width[1]) if r.width else ("f64" if r.elem == FLOAT else "i64", 8)
        v = f.load(kind, seq.ptr, disp=at * size) if at is not None else f.load(kind, seq.ptr, k, size)
        if r.ty == "u8":
            self.nonneg.add(v.n)
        return v, r.elem

    def set_element(self, seq, k, value, node):
        f, r = self.f, seq.root
        if r.fixed:
            self.fail(node, "stores to a tuple or bytes, which cannot change")
        v, ty = self.need(value, node)
        if r.box.startswith("array") or r.box == "bytearray":
            v, ty = self.as_int(v, ty)
            if r.elem == FLOAT and ty in (INT, MIX):
                v, ty = (f.i2f(v) if ty == INT else v[0]), FLOAT
        if r.at is None and r.box == "list" and not r.pool:         # its own list: it may hold ints and floats
            to = self.joined(r.elem, ty, node, "a list")
            if to != r.elem:
                r.elem, r.width = to, None
                self.learn()
            v, ty = self.convert(v, ty, to, node), to
        if ty == MIX and r.elem == MIX:
            k = f.alui("mul", k, 2)
            f.store("f64", seq.ptr, v[0], k, 8)
            f.store("i64", seq.ptr, v[1], k, 8, 8)
            return
        if ty == MIX:
            f.bri("ne", v[1], 0, self.fb)           # an int in a list of floats
            v, ty = v[0], FLOAT
        if ty != r.elem:
            self.fail(node, f"stores {self.say(ty)} in {self.say(('seq', (r,)))} of {'floats' if r.elem == FLOAT else 'ints'}")
        if not r.written:
            r.written = True
            self.learn()
        if r.width:
            kind, size, rng = r.width
            self._fits(v, rng)                      # it would raise
            f.store(kind, seq.ptr, v, k, size)
        else:
            f.store("f64" if ty == FLOAT else "i64", seq.ptr, v, k, 8)

    def get_item(self, base, key, node):
        """base[key]"""
        v, ty = self.opened(base, node)
        if ty[0] == "opt":
            v, ty = self.need((v, ty), node)
        if ty[0] == "tuple":
            known, k = self.value_known(self.as_int(*self.need(key, node)))
            if not known:
                return self.choose(v, key, node)
            if not -len(v) <= k < len(v):
                self.fail(node, "an index that is always out of range")
            return v[k]
        if ty[0] in ("seq", "row"):
            return self.element(v, self.position(v.len, key, node))
        if ty[0] == "table":
            return self.table_item(v, self.position(v.n, key, node))
        if ty[0] in ("object", "item"):
            return self.call_method((v, ty), "__getitem__", [key], node)
        self.fail(node, f"indexes {self.say(ty)}")

    def choose(self, items, key, node):
        """An item of a tuple, by an index that is only known when it runs."""
        f = self.f
        if len(items) > shapes.TUPLE_ITEMS:
            self.fail(node, "an index into a long tuple")
        n = self.number(len(items), node)[0]
        k = self.position(n, key, node)
        var, done = self.info(node, "either", lambda: Var("either", True)), f.label()
        for j, x in enumerate(items):
            skip = f.label()
            if j < len(items) - 1:
                f.bri("ne", k, j, skip)
            self.set_var(var, x, node, "an item of the tuple")
            f.jmp(done)
            f.place(skip)
        f.place(done)
        return self.get_var(var, node)

    def set_item(self, base, key, value, node):
        """base[key] = value"""
        v, ty = self.opened(base, node)
        if ty[0] == "opt":
            v, ty = self.need((v, ty), node)
        if ty[0] in ("seq", "row"):
            self.set_element(v, self.position(v.len, key, node), value, node)
        elif ty[0] == "table":
            x, tx = self.force(value, node)
            key_of = next((c[1] for c in v.cols if c[0] == ()), None)
            if v.box != "list" or tx[0] != "row" or key_of != tx[1]:
                self.fail(node, f"stores {self.say(tx)} in a list of lists or tuples")
            k = self.position(v.n, key, node)
            _, j = self.column(v, (), key_of)
            if not v.mut[0]:
                v.mut[0] = True
                self.learn()
            self.f.store("i64", self.ints(v), x.row, k, 8, 8 * j)
        elif ty[0] in ("object", "item"):
            self.call_method((v, ty), "__setitem__", [key, value], node)
        else:
            self.fail(node, f"stores an item of {self.say(ty)}")

    # -------------------------------------------------------- arithmetic
    def binop(self, op, left, right, right_node, node):
        left, right = self.need(left, node), self.need(right, node)
        (a, ta), (b, tb) = left, right
        if ta in NUMBERS and tb in NUMBERS:
            return self.power(left, right, node) if op == "Pow" else self.arithmetic(op, left, right, node)
        if op == "Add" and ta[0] == tb[0] == "tuple":
            return a + b, ("tuple", ta[1] + tb[1])
        c, d = (self.class_of(x, node) if x[1][0] in ("object", "item") else None for x in (left, right))
        name, back = f"__{METHODS[op]}__", f"__r{METHODS[op]}__"
        first = c is not None and self.class_value(c, name, node)[0]
        second = d not in (None, c) and self.class_value(d, back, node)[0]
        if first and second and issubclass(d, c) and self.class_value(d, back, node)[1] is not self.class_value(c, back, node)[1]:
            first = False           # Python asks the more special one first, if it has its own way
        if first or second:
            return self.call_method(left, name, [right], node) if first else self.call_method(right, back, [left], node)
        self.fail(node, f"operator {op} on {self.say(ta)} and {self.say(tb)}")

    def updated(self, op, left, right, right_node, node):
        """What `left op= right` puts in left's place."""
        if left[1][0] in ("object", "item"):
            cls, name = self.class_of(left, node), f"__i{METHODS[op]}__"
            if self.class_value(cls, name, node)[0]:
                self.fail(node, f"{cls.__name__} has a `{name}`")
        return self.binop(op, left, right, right_node, node)

    def arithmetic(self, op, left, right, node):
        """a op b for two numbers"""
        f = self.f
        (a, ta), (b, tb) = left, right
        (ka, x), (kb, y) = self.value_known(left), self.value_known(right)
        if ka and kb:
            z = folded(op, x, y)
            if z is not None:
                return self.number(z, node)
        if op in BITS and ta == tb == BOOL:
            return f.alu(BITS[op], a, b), BOOL
        a, ta = self.as_int(a, ta)
        b, tb = self.as_int(b, tb)
        if ta == tb == INT:
            return self.integers(op, a, b, y if kb else None, node)
        if MIX in (ta, tb):
            if FLOAT not in (ta, tb) and op != "Div":
                flags = [v[1] for v, t in ((a, ta), (b, tb)) if t == MIX]
                f.bri("ne", flags[0] if len(flags) == 1 else f.alu("and", *flags), 0, self.fb)      # two ints
            a, b = self.compared(a, ta), self.compared(b, tb)
        else:
            a, b = self.to_float(a, ta), self.to_float(b, tb)
        if op in ("Add", "Sub", "Mult"):
            return f.fop({"Add": "add", "Sub": "sub", "Mult": "mul"}[op], a, b), FLOAT
        if op in ("Div", "FloorDiv", "Mod"):
            if not (kb and y):
                f.fbr("eq", b, f.lf(0.0), self.fb)      # ZeroDivisionError
            return (f.fop("div", a, b) if op == "Div" else self.ffloordiv(a, b) if op == "FloorDiv" else self.fmod(a, b)), FLOAT
        self.fail(node, f"operator {op} on floats")

    def integers(self, op, a, b, c, node):
        """a op b for two ints; c: b's value when it is a constant"""
        f = self.f
        up = a.n in self.nonneg, b.n in self.nonneg
        if op in ("Add", "Sub", "Mult"):
            r, nonneg = f.ovf({"Add": "add", "Sub": "sub", "Mult": "mul"}[op], a, b, self.fb), all(up) and op != "Sub"
        elif op == "FloorDiv":
            r, nonneg = self.floordiv(a, b, c), all(up)
        elif op == "Mod":
            r, nonneg = self.mod(a, b, c), up[1]
        elif op == "Div":
            for v, x in ((a, None), (b, c)):
                if x is None or abs(x) > EXACT53:
                    f.bri("gt", v, EXACT53, self.fb)
                    f.bri("lt", v, -EXACT53, self.fb)
            if not c:
                f.bri("eq", b, 0, self.fb)              # ZeroDivisionError
            return f.fop("div", f.i2f(a), f.i2f(b)), FLOAT
        elif op == "LShift" and c is not None and 0 <= c < 63:
            r, nonneg = f.shifti("shl", a, c), up[0]
            f.br("ne", f.shifti("sar", r, c), a, self.fb)
        elif op == "RShift" and c is not None and c >= 0:
            r, nonneg = f.shifti("sar", a, min(c, 63)), up[0]
        elif op in ("LShift", "RShift"):
            r, nonneg = (self.lshift if op == "LShift" else self.rshift)(a, b), up[0]
        elif op in BITS:
            r, nonneg = f.alu(BITS[op], a, b), any(up) if op == "BitAnd" else all(up)
        else:
            self.fail(node, f"operator {op} on ints")
        if nonneg:
            self.nonneg.add(r.n)
        return r, INT

    def power(self, left, right, node):
        """a ** b"""
        f = self.f
        (a, ta), (b, tb) = left, right
        a, ta = self.as_int(a, ta)
        b, tb = self.as_int(b, tb)
        (ka, x), (kb, y) = self.value_known((a, ta)), self.value_known((b, tb))
        if ta == INT and tb == INT:
            if ka and kb and folded("Pow", x, y) is not None:
                return self.number(folded("Pow", x, y), node)
            if kb and 0 <= y <= 64:
                v, _ = self.pow_op((a, INT), ast.Constant(value=y), node)
                if a.n in self.nonneg or y % 2 == 0:
                    self.nonneg.add(v.n)
                return v, INT
            if ka and x == 2:
                return self.integers("LShift", self.number(1, node)[0], b, None, node)
            self.fail(node, "`**` of two ints that are not constants")
        if MIX in (ta, tb) and FLOAT not in (ta, tb):
            flags = [v[1] for v, t in ((a, ta), (b, tb)) if t == MIX]
            f.bri("ne", flags[0] if len(flags) == 1 else f.alu("and", *flags), 0, self.fb)          # two ints
        a, b = (v if t == FLOAT else self.compared(v, t) for v, t in ((a, ta), (b, tb)))
        if not kb:
            f.fbr("not_lt", f.fun("abs", b), f.lf(math.inf), self.fb)
        elif y == 0:
            return self.number(1.0, node)
        elif not math.isfinite(y):
            self.fail(node, "`**` with an infinite exponent")
        if not kb or y != int(y):
            f.fbr("not_ge", a, f.lf(0.0), self.fb)      # a complex number
        r, ok, inf = f.call("pow", [a, b], ret=F), f.label(), f.lf(math.inf)
        f.fbr("ne", f.fun("abs", r), inf, ok)
        f.fbr("lt", f.fun("abs", a), inf, self.fb)      # OverflowError, or 0.0 to a negative power
        f.place(ok)
        return r, FLOAT

    # Arithmetic with a mask, as in bfa_lower: it asks for types and constants by syntax.
    def int_const(self, node):
        if isinstance(node, ast.Constant):
            return node.value if type(node.value) is int else None
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
            v = self.int_const(node.operand)
            return None if v is None else -v
        if isinstance(node, ast.Name):
            scope = self.scopes[-1]
            if node.id in scope.bind:
                known, c = self.value_known(scope.bind[node.id])
                return c if known and type(c) is int else None
            if node.id not in scope.fn.stores and type(scope.fn.globals.get(node.id)) is int:
                self.note("global", scope.fn, node.id, scope.fn.globals[node.id])
                return scope.fn.globals[node.id]
        return None

    def type_only(self, node):
        ty = self.peek(node)
        if ty is None:
            raise _Unknown("?")
        return ty

    def peek(self, node):
        """The type of an expression, if that is easy to tell."""
        if isinstance(node, ast.Constant):
            return {int: INT, float: FLOAT, bool: BOOL}.get(type(node.value))
        if isinstance(node, ast.Compare) or isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            return BOOL
        if isinstance(node, ast.UnaryOp):
            return self.peek(node.operand)
        if isinstance(node, ast.BoolOp):
            kinds = {self.peek(x) for x in node.values}
            return kinds.pop() if len(kinds) == 1 else None
        if isinstance(node, ast.BinOp):
            kinds = {self.peek(node.left), self.peek(node.right)}
            return INT if kinds <= {INT, BOOL} and not isinstance(node.op, (ast.Div, ast.Pow)) else None
        if isinstance(node, ast.Call):
            return INT if isinstance(node.func, ast.Name) and node.func.id in ("len", "ord") else None
        v, ty = self.peek_value(node) or (None, None)
        return SHAPE_TYPE.get(v.shape if isinstance(v.shape, str) else None) if ty == LAZY else ty if ty in NUMBERS else None

    def peek_value(self, node):
        """A name's or an attribute's value, or an item's type, without any code."""
        scope = self.scopes[-1]
        if isinstance(node, ast.Name):
            if node.id in scope.bind:
                return scope.bind[node.id]
            if node.id in scope.fn.stores:
                var = scope.vars.get(node.id)
                return None if var is None or var.ty is None else (var, var.ty)
            x = scope.fn.globals.get(node.id)
            return (x, {int: INT, float: FLOAT, bool: BOOL}[type(x)]) if type(x) in (int, float, bool) else None
        if isinstance(node, ast.Attribute):
            v, ty = self.peek_value(node.value) or (None, None)
            obj, shape, at = None, None, None
            if ty == LAZY and v.shape[0] == "object":
                obj, shape, at = self.objects.get(v.at), v.shape, v.at
            elif ty is not None and ty[0] == "object":
                obj, shape, at = ty[1], ty[1].shape, ty[1].at
            name = scope.fn.attr(node.attr)
            if obj is not None and name in obj.vars:
                return (obj.vars[name], obj.vars[name].ty) if obj.vars[name].ty is not None else None
            if shape is not None and name in shape[2]:
                return Lazy(shape[2][name], at + ("." + name,)), LAZY
        if isinstance(node, ast.Subscript) and not isinstance(node.slice, ast.Slice):
            v, ty = self.peek_value(node.value) or (None, None)
            if ty == LAZY and v.shape[0] in ("list", "items") and v.shape[1] in ("int", "float"):
                return None, SHAPE_TYPE[v.shape[1]]
            if ty == LAZY and (v.shape in ("bytes", "bytearray") or v.shape[0] == "array" and v.shape[1] in shapes.CODES):
                return None, FLOAT if v.shape[0] == "array" and v.shape[1] == "d" else INT
            if ty is not None and ty[0] == "seq":
                return None, next(iter(ty[1])).elem
            if ty is not None and ty[0] == "row":
                return None, self.pools[ty[1]].elem
        return None

    # -------------------------------------------------------- calling
    def class_of(self, value, node):
        """The class of a value."""
        v, ty = value
        if ty == MADE:
            return KINDS[v.box.partition(":")[0]]
        if ty == LAZY or ty[0] == "item":
            s, kind = v.shape if ty == LAZY else self.item_shape(v), self.kind_of(value, node)
            if kind == "ref":
                return type(shapes.deref(s[1]))
            return shapes.deref(s[1]) if kind == "object" else KINDS[kind]
        if ty[0] == "object":
            return v.cls
        if ty[0] == "static":
            return type(v)
        if ty[0] in ("seq", "row", "table"):
            return KINDS[(self.box_of(ty) or v.box).partition(":")[0]]
        out = tuple if ty[0] == "tuple" else {INT: int, FLOAT: float, BOOL: bool, NONE: type(None)}.get(ty)
        if out is None:
            self.fail(node, f"the class of {self.say(ty)}")
        return out

    def box_of(self, ty):
        """The kind of a sequence of numbers: "list", "tuple", "bytes", "bytearray" or "array:<type code>"; else None."""
        return next(iter(ty[1])).box if ty[0] == "seq" else self.pools[ty[1]].box if ty[0] == "row" else None

    def method(self, base, name, node):
        """What `base.name(...)` calls, and what it gets as its first argument, or None."""
        base = self.opened(base, node)
        v, ty = base
        if ty[0] in ("object", "item"):
            cls = self.class_of(base, node)
            shape = v.shape if ty[0] == "object" else self.item_shape(v)
            own = ty[0] == "object" and name in v.vars or shape is not None and name in shape[2]
            has, x = self.described(cls, name, node)
            if has and not own and isinstance(x, (types.FunctionType, staticmethod, classmethod)):
                self.inherited(base, cls, name)
                if isinstance(x, staticmethod):
                    return self.static(x.__func__), None
                if isinstance(x, classmethod):
                    return self.static(x.__func__), self.static(cls)
                return self.static(x), base
        elif ty[0] == "static" and isinstance(v, type):
            has, x = self.of_class(v, name, node)
            if has and isinstance(x, classmethod):
                return self.static(x.__func__), base
        elif ty[0] != "static":
            self.fail(node, f"calls `{name}` of {self.say(ty)}")
        return self.get_attr(base, name, node), None

    def call_method(self, base, name, args, node):
        """base.name(*args), looked up in the class as Python does for its operators."""
        cls = self.class_of(base, node)
        has, x = self.class_value(cls, name, node)
        if not has or not isinstance(x, types.FunctionType):
            self.fail(node, f"{cls.__name__} has no ordinary `{name}`")
        return self.call_function(x, [base] + args, {}, node, self_of=cls)

    def e_Call(self, e):
        if any(isinstance(a, ast.Starred) for a in e.args) or any(k.arg is None for k in e.keywords):
            self.fail(e, "`*` or `**` in a call is not supported")
        first = None
        if isinstance(e.func, ast.Attribute):
            target, first = self.method(self.value(e.func.value), self.scopes[-1].fn.attr(e.func.attr), e.func)
        else:
            target = self.value(e.func)
        nodes = e.args + [k.value for k in e.keywords]
        vals = [self.hold(self.value(a), *nodes[k + 1:]) for k, a in enumerate(nodes)]
        args = ([first] if first is not None else []) + vals[:len(e.args)]
        return self.call(target, args, dict(zip((k.arg for k in e.keywords), vals[len(e.args):])), e)

    def call(self, target, args, kwargs, node):
        v, ty = self.force(target, node)
        if ty[0] != "static":
            self.fail(node, f"calls {self.say(ty)}")
        if isinstance(v, types.FunctionType):
            return self.call_function(v, args, kwargs, node)
        name = INTRINSICS.get(v)
        if name is not None:
            return getattr(self, "b_" + name)(args, kwargs, node)
        if isinstance(v, type) and v.__module__ != "builtins":
            return self.make_object(v, args, kwargs, node)
        self.fail(node, f"call to `{ast.unparse(node.func) if isinstance(node, ast.Call) else v}` is not supported")

    def only(self, args, kwargs, node, *counts):
        if kwargs or len(args) not in counts:
            self.fail(node, f"`{ast.unparse(node)}`: these arguments are not supported")
        return args

    def a_float(self, value, node):
        """The float a function of the math module takes a number for."""
        v, ty = self.as_int(*self.need(value, node))
        if ty not in NUMBERS:
            self.fail(node, f"a function of numbers gets {self.say(ty)}")
        return self.compared(v, ty)

    # -- builtin functions
    def b_len(self, args, kwargs, node):
        value, = self.only(args, kwargs, node, 1)
        v, ty = self.opened(value, node)
        if ty[0] == "tuple" or ty[0] == "static" and isinstance(v, str):
            return self.number(len(v), node)
        if ty[0] in ("seq", "row", "table"):
            n = v.n if ty[0] == "table" else v.len
            if any(r in self.looped for r in self.made_in(ty)):
                n = self.f.copy(n)
            self.nonneg.add(n.n)
            return n, INT
        if ty[0] in ("object", "item"):
            return self.length((v, ty), node)
        self.fail(node, f"len() of {self.say(ty)}")

    def b_abs(self, args, kwargs, node):
        value, = self.only(args, kwargs, node, 1)
        f = self.f
        v, ty = self.as_int(*self.need(value, node))
        if ty == FLOAT:
            return f.fun("abs", v), FLOAT
        if ty == MIX:
            return (f.fun("abs", v[0]), v[1]), MIX
        if ty != INT:
            self.fail(node, f"abs() of {self.say(ty)}")
        if v.n in self.nonneg:
            return v, INT
        t, done = f.copy(v), f.label()
        f.bri("ge", t, 0, done)
        f.neg_ovf(t, self.fb, d=t)
        f.place(done)
        self.nonneg.add(t.n)
        return t, INT

    def b_min(self, args, kwargs, node, fn="min"):
        f = self.f
        if kwargs or not args:
            self.fail(node, f"{fn}() with these arguments is not supported")
        if len(args) == 1:
            v, ty = self.opened(args[0], node)
            if ty[0] in ("seq", "row") and v.root.elem != MIX:
                r = v.root
                return self.reduce_seq(fn, {"ptr": v.ptr, "len": v.len, "elem": r.elem, "width": r.width}, node)
            if ty[0] != "tuple" or not v:
                mixed = ty[0] in ("seq", "row")
                self.fail(node, f"{fn}() of {'a list of ints and floats' if mixed else self.say(ty)}")
            args = v
        vals = [self.need(a, node) for a in args]
        if any(t not in NUMBERS or t == BOOL for _, t in vals):
            self.fail(node, f"{fn}() of these values is not supported")
        ty = INT if {t for _, t in vals} == {INT} else FLOAT if {t for _, t in vals} == {FLOAT} else MIX
        vals = [(self.convert(v, t, ty, node), ty) for v, t in vals]
        best = [f.var(r.cls, fn) for r in self.regs_of(*vals[0])]
        for d, s in zip(best, self.regs_of(*vals[0])):
            f.mov(d, s)
        cond = "lt" if fn == "min" else "gt"
        for x in vals[1:]:
            skip, regs = f.label(), self.regs_of(*x)
            if ty == INT:
                f.br(A.NEG_INT[cond], regs[0], best[0], skip)
            else:
                f.fbr(A.neg_fcond(cond), regs[0], best[0], skip)
            for d, s in zip(best, regs):
                f.mov(d, s)
            f.place(skip)
        if ty == INT and (all if fn == "min" else any)(v.n in self.nonneg for v, _ in vals):
            self.nonneg.add(best[0].n)
        return self.of_regs(iter(best), ty)

    def b_max(self, args, kwargs, node):
        return self.b_min(args, kwargs, node, "max")

    def b_sum(self, args, kwargs, node):
        args = self.only(args, kwargs, node, 1, 2)
        loop = self.loop_over(args[0], node)
        f = self.f
        t, k = f.var(I, "sum"), f.var(I, "k")
        start, ty = self.as_int(*self.need(args[1], node)) if len(args) == 2 else self.number(0, node)
        top, end = f.label(), f.label()
        f.li(0, d=k)
        if ty != INT:
            self.fail(node, "sum() of floats: CPython adds them in its own way")
        f.mov(t, start)
        f.bri("eq", loop.n, 0, end)
        f.place(top)
        x, tx = self.as_int(*self.need(loop.at(k), node))
        if tx != INT:
            self.fail(node, "sum() of floats: CPython adds them in its own way")
        f.ovf("add", t, x, self.fb, d=t)
        f.alui("add", k, 1, d=k)
        f.br("ult", k, loop.n, top)
        f.place(end)
        return t, INT

    def b_range(self, args, kwargs, node):
        vals = []
        for a in self.only(args, kwargs, node, 1, 2, 3):
            v, ty = self.as_int(*self.fresh(self.need(a, node), True))
            if ty != INT:
                self.fail(node, f"range() of {self.say(ty)}")
            vals.append(v)
        if len(vals) == 1:
            vals.insert(0, self.number(0, node)[0])
        if len(vals) == 2:
            vals.append(self.number(1, node)[0])
        return Range(*vals), LOOP

    def b_enumerate(self, args, kwargs, node):
        start = kwargs.pop("start", None)
        args = self.only(args, kwargs, node, 1, 2)
        loop = self.loop_over(args[0], node)
        start = args[1] if len(args) == 2 else start
        if start is None:
            return Loop(loop.n, lambda k: self.tupled((k, INT), loop.at(k))), LOOP
        start = self.fresh(self.need(start, node), True)
        return Loop(loop.n, lambda k: self.tupled(self.arithmetic("Add", start, (k, INT), node), loop.at(k))), LOOP

    @staticmethod
    def tupled(*items):
        return list(items), ("tuple", tuple(t for _, t in items))

    def b_zip(self, args, kwargs, node):
        if kwargs or not args:
            self.fail(node, "zip() with these arguments is not supported")
        loops = [self.loop_over(a, node) for a in args]
        n = loops[0].n
        for loop in loops[1:]:
            if loop.n is not n:
                f = self.f
                m, skip = f.copy(n), f.label()
                f.br("ule", m, loop.n, skip)
                f.mov(m, loop.n)
                f.place(skip)
                n = m
        return Loop(n, lambda k: self.tupled(*[loop.at(k) for loop in loops])), LOOP

    def b_reversed(self, args, kwargs, node):
        value, = self.only(args, kwargs, node, 1)
        f = self.f
        v, ty = self.opened(value, node)
        if ty == LOOP and not isinstance(v, Range):
            self.fail(node, "reversed() of an iterator")
        if ty[0] == "tuple":
            return v[::-1], (ty[0], ty[1][::-1])
        loop = self.loop_over((v, ty), node)

        def at(k):
            j = f.alui("sub", f.alu("sub", loop.n, k), 1)
            self.nonneg.add(j.n)
            return loop.at(j)
        return Loop(loop.n, at), LOOP

    def b_isinstance(self, args, kwargs, node):
        value, (cls, tc) = self.only(args, kwargs, node, 2)
        classes = [c for c, _ in cls] if tc[0] == "tuple" else [cls]
        for c in classes:
            if not isinstance(c, type):
                self.fail(node, "isinstance() with something that is not a class")
            if type(c) is not type and c.__module__ not in (numbers.__name__, collections.abc.__name__):
                self.fail(node, f"isinstance() with {c.__name__}, which decides itself what is one")
        v, ty = value
        if ty in (MIX,) or ty[0] == "opt":
            v, ty = self.force(value, node)
            if ty[0] == "opt":
                self.fail(node, "isinstance() of something that may be None")
            whole, part = (issubclass(t, tuple(classes)) for t in (int, float))
            return self.number(whole, node) if whole == part else (v[1] if whole else self.negated(v[1]), BOOL)
        cls = self.class_of(value, node)
        if cls.__module__ != "builtins":
            if self.class_value(cls, "__class__", node)[1] is not object.__dict__["__class__"]:
                self.fail(node, f"{cls.__name__} has its own `__class__`")
            for c in classes:
                if type(c) is not type:
                    self.fail(node, f"isinstance() of a {cls.__name__} with {c.__name__}, which decides itself what is one")
        return self.number(issubclass(cls, tuple(classes)), node)

    def b_type(self, args, kwargs, node):
        value, = self.only(args, kwargs, node, 1)
        return self.static(self.class_of(value if value[1] == LAZY else self.need(value, node), node))

    def b_int(self, args, kwargs, node):
        value, = self.only(args, kwargs, node, 1)
        v, ty = self.as_int(*self.need(value, node))
        if ty == INT:
            return v, INT
        if ty not in NUMBERS:
            self.fail(node, f"int() of {self.say(ty)}")
        return self.f2i(v if ty == FLOAT else v[0]), INT

    def b_float(self, args, kwargs, node):
        value, = self.only(args, kwargs, node, 1)
        v, ty = self.as_int(*self.need(value, node))
        known, c = self.value_known((v, ty))
        if known:
            return self.number(float(c), node)
        if ty not in NUMBERS:
            self.fail(node, f"float() of {self.say(ty)}")
        return (v[0] if ty == MIX else self.to_float(v, ty)), FLOAT

    def b_bool(self, args, kwargs, node):
        value, = self.only(args, kwargs, node, 1)
        return self.bool_value(self.truth(value, node), node)

    def b_divmod(self, args, kwargs, node):
        a, b = (self.need(x, node) for x in self.only(args, kwargs, node, 2))
        if a[1] not in NUMBERS or b[1] not in NUMBERS:
            self.fail(node, "divmod() of these values is not supported")
        return self.tupled(self.arithmetic("FloorDiv", a, b, node), self.arithmetic("Mod", a, b, node))

    def b_pow(self, args, kwargs, node):
        a, b = self.only(args, kwargs, node, 2)
        return self.binop("Pow", a, b, None, node)

    def b_round(self, args, kwargs, node):
        value, = self.only(args, kwargs, node, 1)
        v, ty = self.as_int(*self.need(value, node))
        if ty == INT:
            return v, INT
        return self.f2i(self.f.call("rint", [self.a_float((v, ty), node)], ret=F)), INT

    # -- the math module
    def b_sqrt(self, args, kwargs, node):
        x = self.a_float(*self.only(args, kwargs, node, 1), node)
        self.f.fbr("lt", x, self.f.lf(0.0), self.fb)    # ValueError
        return self.f.fun("sqrt", x), FLOAT

    def b_fabs(self, args, kwargs, node):
        return self.f.fun("abs", self.a_float(*self.only(args, kwargs, node, 1), node)), FLOAT

    def b_floor(self, args, kwargs, node, fn="floor"):
        v, ty = self.as_int(*self.need(*self.only(args, kwargs, node, 1), node))
        if ty == INT:
            return v, INT
        x = self.a_float((v, ty), node)
        return self.f2i(x if fn == "trunc" else self.f.call(fn, [x], ret=F)), INT

    def b_ceil(self, args, kwargs, node):
        return self.b_floor(args, kwargs, node, "ceil")

    def b_trunc(self, args, kwargs, node):
        return self.b_floor(args, kwargs, node, "trunc")

    def b_isnan(self, args, kwargs, node):
        x = self.a_float(*self.only(args, kwargs, node, 1), node)
        return self.f.fset("uno", x, x), BOOL

    def b_isinf(self, args, kwargs, node):
        x = self.a_float(*self.only(args, kwargs, node, 1), node)
        return self.f.fset("eq", self.f.fun("abs", x), self.f.lf(math.inf)), BOOL

    def b_isfinite(self, args, kwargs, node):
        x = self.a_float(*self.only(args, kwargs, node, 1), node)
        return self.f.fset("lt", self.f.fun("abs", x), self.f.lf(math.inf)), BOOL

    def b_radians(self, args, kwargs, node):
        x = self.a_float(*self.only(args, kwargs, node, 1), node)
        return self.f.fop("mul", x, self.f.lf(math.pi / 180.0)), FLOAT

    def b_degrees(self, args, kwargs, node):
        x = self.a_float(*self.only(args, kwargs, node, 1), node)
        return self.f.fop("mul", x, self.f.lf(180.0 / math.pi)), FLOAT

    def libm(self, name, args, node):
        """A function of the C library, for finite arguments; without a finite result, the original decides."""
        f = self.f
        inf = f.lf(math.inf)
        for x in args:
            f.fbr("not_lt", f.fun("abs", x), inf, self.fb)
        r = f.call(name, args, ret=F)
        f.fbr("not_lt", f.fun("abs", r), inf, self.fb)
        return r, FLOAT

    def b_libm(self, args, kwargs, node):
        self.only(args, kwargs, node, 1)
        return self.libm(self.called(node), [self.a_float(args[0], node)], node)

    def b_log(self, args, kwargs, node):
        self.only(args, kwargs, node, 1)
        x = self.a_float(args[0], node)
        self.f.fbr("not_gt", x, self.f.lf(0.0), self.fb)
        return self.libm(self.called(node), [x], node)

    def b_libm2(self, args, kwargs, node):
        self.only(args, kwargs, node, 2)
        return self.libm(self.called(node), [self.a_float(a, node) for a in args], node)

    def called(self, node):
        """The name of the function that a call calls."""
        v, _ = self.value(node.func)
        return v.__name__

    # -- what the kernel makes for itself
    def b_array(self, args, kwargs, node):
        args = self.only(args, kwargs, node, 1, 2)
        code, tc = self.force(args[0], node)
        if tc[0] != "static" or code not in shapes.CODES:
            self.fail(node, "an array of this type code is not supported")
        v, ty = args[1] if len(args) == 2 else (Made(node, "list", []), MADE)
        if ty == MADE and v.n is None:
            return Made(node, f"array:{code}", v.items), MADE
        return self.copy_of((v, ty), f"array:{code}", node)

    def b_list(self, args, kwargs, node, box="list"):
        value, = self.only(args, kwargs, node, 1)
        return self.copy_of(value, box, node)

    def b_bytearray(self, args, kwargs, node):
        value, = self.only(args, kwargs, node, 1)
        v, ty = self.as_int(*self.need(value, node)) if value[1] != MADE else value
        if ty == INT:
            if v.n not in self.nonneg:
                self.f.bri("lt", v, 0, self.fb)         # unlike [0] * n
            return self.repeated(Made(node, "bytearray", [self.number(0, node)]), (v, ty), node)
        return self.copy_of(value, "bytearray", node)

    def copy_of(self, value, box, node):
        """A new sequence with the items of another."""
        v, ty = self.opened(value, node)
        boxes = {box, self.box_of(ty) or ""}
        if boxes & {"bytes", "bytearray"} and any(b.startswith("array:") and b != "array:B" for b in boxes):
            self.fail(node, f"{box.partition(':')[0]}() of {self.say(ty)} copies its bytes, not its items")
        loop = self.loop_over((v, ty), node)
        seq = self.memory(node, box, v.root.elem if ty[0] in ("seq", "row") else None, loop.n, ty)
        self.count_loop(seq[0].len, lambda k: self.set_element(seq[0], k, loop.at(k), node))
        return seq

    def repeated(self, made, n, node):
        """made * n"""
        n, ty = self.as_int(*self.need(n, node))
        if ty != INT or made.n is not None:
            self.fail(node, "a list times something else than an int")
        return Made(node, made.box, made.items, n), MADE

    def stored(self, made):
        """What [x, ...] or [x, ...] * n makes, in memory."""
        f, node = self.f, made.node
        items = [self.need(x, node) for x in made.items]
        if any(t not in NUMBERS for _, t in items):
            self.fail(node, "a list of things that are not numbers")
        n = made.n if made.n is not None else self.number(1, node)[0]
        count = self.arithmetic("Mult", (n, INT), self.number(len(items), node), node)[0] if len(items) != 1 else n
        ty = None
        for _, t in items:
            ty = self.joined(ty, t, node, "a list")
        seq = self.memory(node, made.box, ty, count)
        v, _ = seq
        if made.n is None:
            for k, x in enumerate(items):
                self.set_element(v, self.number(k, node)[0], x, node)
        elif len(items) == 1:
            self.count_loop(v.len, lambda k: self.set_element(v, k, items[0], node))
        elif items:
            def fill(k):
                k = f.alui("mul", k, len(items))
                for j, x in enumerate(items):
                    self.set_element(v, f.alui("add", k, j), x, node)
            self.count_loop(n, fill)
        return seq

    def memory(self, node, box, elem, n, of=NONE):
        """A new sequence of n numbers (none if it is negative): on the stack if they are few, else from malloc. `of`: the
        type of the value whose items it gets."""
        f = self.f
        if elem == MIX:
            elem = FLOAT
        r = self.info(node, "seq", lambda: self.new_root(box, {FLOAT: "float", BOOL: "bool"}.get(elem, "int"), None, node))
        if r in self.made_in(of):
            self.fail(node, "makes a new list from the one before")
        self.created(r, node)
        self.anchor(r)
        known, c = self.value_known((n, INT))
        size = r.size()
        if known and self.stack + c * size <= STACK_BYTES:
            c = max(c, 0)
            self.stack += c * size + 16
            f.mov(r.ptr, f.slot(max(c * size, 8), 16))
            f.li(c, d=r.len)
            self.known[r.len.n] = c
        else:
            f.mov(r.len, n)
            if n.n not in self.nonneg:
                some = f.label()
                f.bri("ge", r.len, 0, some)
                f.li(0, d=r.len)
                f.place(some)
            f.bri("gt", r.len, 1 << 40, self.fb)
            if r.ptr not in self.buffers:
                self.buffers.append(r.ptr)
            if r in self.looped:
                f.call("free", [r.ptr])
                f.li(0, d=r.ptr)
            f.mov(r.ptr, f.call("malloc", [f.alui("add", f.alui("mul", r.len, size), 16)], ret=I))
            f.bri("eq", r.ptr, 0, self.fb)
        self.nonneg.add(r.len.n)
        return Seq(r, r.ptr, r.len), ("seq", frozenset([r]))

    def created(self, x, node):
        """`node` makes x, a sequence or an object. In a loop it takes the place of the one made there before, which must
        not be in use any more: see `once`."""
        if self.loops or self.scopes[-1].in_loop:
            if x in self.iterated:
                self.fail(node, "makes a new list in a loop over the one before")
            self.looped[x] = id(node) in self.tail

    def anchor(self, r):
        """The registers of a sequence's address and length."""
        if r.ptr is None:
            r.ptr, r.len = self.f.var(I, "ptr"), self.f.var(I, "len")
            if r.at is None:
                self.slotregs.update((r.ptr.n, r.len.n))
        return r

    @staticmethod
    def made_in(ty):
        """What the kernel has made among the things a value of this type refers to."""
        if type(ty) is not tuple:
            return []
        if ty[0] == "tuple":
            return [x for t in ty[1] for x in StructLowerer.made_in(t)]
        if ty[0] == "opt":
            return StructLowerer.made_in(ty[1])
        if ty[0] == "seq":
            return [r for r in ty[1] if r.at is None]
        return [ty[1]] if ty[0] == "object" and ty[1].at is None else []


class Sizes:
    """What decides how much memory a kernel makes. The original makes as much, and more: with any number a test may make up,
    that would be gigabytes."""
    MOST, EXPONENT = 64, 12         # made-up numbers may be as large: for n and n ** 3 numbers, and for 1 << n
    POWER, LESS = 1, 2              # how a value goes into another: as an exponent, so that less of it is left
    NEAR = 1 << 15                  # a division by less leaves enough of a huge number
    STEADY = {"mov", "neg", "not", "neg_ovf", "i2f", "f2i", "fbits", "ibits", "fun", "set", "seti", "fset", "divmod", "load",
              "and", "or", "xor", "shr", "sar"}

    def __init__(self, f, names, block):
        self.f, self.block, self.names = f, block, names
        self.given = {} if block else {v.n: n for v, n in zip(f.params, names)}
        self.defs, self.stores, self.places, self.far = {}, [], {}, {}
        for k, ins in enumerate(f.code):
            for v in A.defs_uses(ins)[0]:
                self.defs.setdefault(v.n, []).append((k, ins))
            if ins[0] == "store":
                self.stores.append(ins)
            elif ins[0] == "label":
                self.places[ins[1].n] = k

    def argument(self, ins):
        """The name of the kernel's argument that an instruction loads from the block, if it does."""
        return self.names[ins[6] // 8] if self.block and ins[0] == "load" and ins[3].n == self.f.params[0].n else None

    def owners(self, v, seen=None):
        """Whose memory an address is in: arguments, or "" for the kernel's own."""
        seen = set() if seen is None else seen
        out = {self.given[v.n]} if v.n in self.given else set()
        if v.n not in seen:
            seen.add(v.n)
            for _, ins in self.defs.get(v.n, ()):
                if ins[0] in ("slot", "call"):
                    out.add("")
                elif self.argument(ins):
                    out.add(self.argument(ins))
                elif ins[0] != "load":
                    for x in A.defs_uses(ins)[1]:
                        out |= self.owners(x, seen)
        return out

    def small(self, v):
        """Whether a value is a small constant: a huge number divided by it is still huge, and what is left over is small."""
        return all(ins[0] == "li" and 0 < ins[2] < self.NEAR for _, ins in self.defs.get(v.n, [(0, ("none",))]))

    def parts(self, v):
        """[(where, instruction, [(what goes into the value, how)], arguments it comes from)]"""
        out = [(-1, ("param",), [], [self.given[v.n]])] if v.n in self.given else []
        for k, ins in self.defs.get(v.n, ()):
            op, how, names = ins[0], 0, []
            uses = A.defs_uses(ins)[1]
            if self.argument(ins):
                uses, names = [], [self.argument(ins)]
            elif op == "load":
                at = self.owners(ins[3])
                uses, names = [s[6] for s in self.stores if self.owners(s[2]) & at], [n for n in at if n]
            elif op == "call":
                how = self.POWER
            elif op == "shifti" and ins[1] != "shl" and 1 << ins[4] >= self.NEAR \
                    or op == "alui" and ins[1] == "and" and not 0 <= ins[4] < self.NEAR \
                    or op == "alu" and ins[1] == "and" and not (self.small(ins[3]) or self.small(ins[4])) \
                    or op == "divmod" and not self.small(ins[5]):
                how = self.LESS
            uses = [(u, how) for u in uses]
            if op == "shift":
                uses = [(ins[3], 0), (ins[4], self.POWER)] if ins[1] == "shl" else [(ins[3], self.LESS), (ins[4], 0)]
            out.append((k, ins, uses, names))
        return out

    def reach(self, v):
        """{the values that go into this one: how}, and {argument: how}."""
        if v.n not in self.far:
            values, names, todo = {}, {}, [(v, 0)]
            while todo:
                x, how = todo.pop()
                if x.n in values and values[x.n] | how == values[x.n]:
                    continue
                how = values[x.n] = values.get(x.n, 0) | how
                for _, _, uses, of in self.parts(x):
                    todo += [(u, how | more) for u, more in uses]
                    for n in of:
                        names[n] = names.get(n, 0) | how
            self.far[v.n] = values, names
        return self.far[v.n]

    def grows(self, v):
        """Where in the code a value is made of itself so that it grows with every round of a loop, and not by a step."""
        out = []
        for k, ins, uses, _ in self.parts(v):
            again = [u for u, _ in uses if v.n in self.reach(u)[0]]
            kind = ins[1] if ins[0] in ("alu", "alui", "shift", "shifti", "ovf", "ovfi", "fop") else ins[0]
            if again and kind not in self.STEADY and not (kind in ("add", "sub") and len(again) == 1):
                out.append(k)
        return out

    def of(self, params):
        """({parameter: how large made-up numbers for it may be}, {parameter: "all" of it, or its "length", stays as in real
        calls})"""
        code, found, kept = self.f.code, {}, {}
        jumps = [(self.places[L.n], k) for k, ins in enumerate(code) for L in A.targets(ins) if self.places[L.n] < k]
        for ins in code:
            if ins[0] != "call" or ins[1][0] != "malloc":
                continue
            values, names = self.reach(ins[3][0])
            for n, how in names.items():
                found[n] = found.get(n, 0) | how
            for n in values:
                v = A.V(I, n)
                for k in self.grows(v):
                    kept.update(self.reach(v)[1])
                    for x in [x for top, end in jumps if top <= k <= end for x in code[top:end + 1]]:
                        if x[0] in ("br", "bri", "fbr"):
                            for u in A.defs_uses(x)[1]:
                                kept.update(self.reach(u)[1])
        stay = {p: "all" if p in kept else "length" for p in params if p in kept or p + "_len" in kept}
        sizes = {p: {"most": self.EXPONENT if found[p] & self.POWER else self.MOST, "huge": not found[p] & self.LESS}
                 for p in params if p in found and stay.get(p) != "all"}
        return sizes, stay


def in_block(args):
    """Whether a kernel takes its arguments in a block in memory: there are too many for the registers of some machine."""
    return sum(c == I for c, _ in args) > min(MAX_INT_ARGS.values()) or sum(c == F for c, _ in args) > 8


def flat_args(layout, out_too):
    """The kernel's arguments in ABI order: [(class, name)]; `out_too`: with the place for its result."""
    out = []
    for name, ty in shapes.Layout(layout).flat():
        if ty in ("bigint", "f64", "bool"):
            out.append((F if ty == "f64" else I, name))
        else:
            out += [(I, name), (I, name + "_len")]
    if out_too:
        out.append((I, "out"))
    return out
