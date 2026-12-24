"""Replay support for the BFA Python adapter.

* a general value codec (str, tuple, dict, set, objects, arrays, ...) for
  capturing real calls and comparing results. An object is rebuilt from its
  class and its own attributes, without running any of its code, and what
  several places of a call share is one thing after a replay too;
* planted bugs: small, seeded AST mutations of a function, used to check that
  a replay corpus, or the project's own checks, can tell a wrong
  implementation from the right one.
"""

import array
import ast
import collections
import enum
import random
import re
import struct
import sys
import types

import bfa_shapes as shapes

MAX_DEPTH = 24
_ADDR = re.compile(r" at 0x[0-9a-fA-F]+")
_LEAVES = {type(None), bool, int, float, str, bytes}
_NAMED = (type, types.FunctionType, types.BuiltinFunctionType, types.ModuleType, enum.Enum)


class NotReplayable(Exception):
    pass


# ------------------------------------------------------------------ codec
def _tyname(v):
    t = type(v)
    return f"{t.__module__}.{t.__qualname__}"


def named(v, names=None):
    """"module:Name" of a class, a function, a module or a member of an enumeration that another process finds by that name.
    `names` maps the names of modules (`__main__`) to those they have when imported."""
    if isinstance(v, types.ModuleType):
        return v.__name__ if sys.modules.get(v.__name__) is v else None
    of = type(v) if isinstance(v, enum.Enum) else v
    module, path = getattr(of, "__module__", None) or "builtins", getattr(of, "__qualname__", "")
    if of is not v:
        path += f".{v.name}"
    x = sys.modules.get(module)
    for name in path.split("."):
        x = getattr(x, name, None)
    return f"{(names or {}).get(module, module)}:{path}" if x is v else None


_rebuilt = {}


def rebuildable(cls):
    """Whether an object of this class can be made of its attributes alone."""
    if cls not in _rebuilt:
        ok = not issubclass(cls, _NAMED) and not hasattr(cls, "__del__") and named(cls) is not None
        try:
            ok = ok and type(object.__new__(cls)) is cls
        except TypeError:       # there is more to it, as with a kind of list
            ok = False
        _rebuilt[cls] = ok
    return _rebuilt[cls]


def _attributes(v):
    """{name: value} of any object, for comparisons; "" is what a kind of list, dict or number has as such."""
    out = None
    if not callable(v):
        attrs, slots = getattr(v, "__dict__", None), getattr(type(v), "__slots__", None)
        if isinstance(attrs, dict):
            out = dict(attrs)
        elif slots:
            out = {n: getattr(v, n, None) for n in ([slots] if isinstance(slots, str) else slots)}
    for base in (dict, list, tuple, set, frozenset, collections.deque, int, float, str, bytes):
        if isinstance(v, base):
            return {**(out or {}), "": list(v) if base is collections.deque else base(v)}
    return out


class Survey:
    """The containers and objects in some values, each with a number. It keeps them, so that no other gets its id."""

    def __init__(self, values):
        self.number, self.met, self.kept = {}, {}, []
        todo = list(reversed(values))
        while todo:
            v = todo.pop()
            t = type(v)
            if t in _LEAVES or isinstance(v, _NAMED):
                continue
            if t is tuple or t is frozenset:
                todo.extend(reversed(tuple(v)))
                continue
            k = id(v)
            self.met[k] = self.met.get(k, 0) + 1
            if self.met[k] > 1:
                continue
            self.number[k] = len(self.number) + 1
            self.kept.append(v)
            if t is list:
                if not set(map(type, v)) <= _LEAVES:
                    todo.extend(reversed(v))
            elif t is dict:
                todo.extend(v.values())
                todo.extend(v)
            elif t is set:
                todo.extend(v)
            elif t is not bytearray and t is not array.array:
                a = _attributes(v)
                self.kept.append(a)
                todo.extend((a or {}).values())


class Encoder:
    """Codes for the values of one call. Values that cannot be rebuilt become {"o"} / {"r"}. A mutable value that is met more
    than once is {"id": n, "v": its code} and then {"ref": n}; `before`: the numbers that values had before the call."""

    def __init__(self, values, names=None, before=None):
        self.values, self.names = values, names
        self.survey = Survey(values)
        first = len(before.number) if before else 0
        self.number = {k: first + n for k, n in self.survey.number.items()}
        if before:
            self.number.update((k, n) for k, n in before.number.items() if k in self.number)
        self.done = set()

    def all(self):
        return [self.code(v) for v in self.values]

    def code(self, v, depth=0):
        t = type(v)
        if v is None or t is bool or t is int or t is str:
            return v
        if t is float:
            return {"f": struct.unpack("<Q", struct.pack("<d", v))[0]}
        if t is bytes:
            return {"b": v.hex()}
        k = id(v)
        if self.survey.met.get(k, 0) < 2:
            return self.once(v, t, depth)
        if k in self.done:
            return {"ref": self.number[k]}
        self.done.add(k)
        return {"id": self.number[k], "v": self.once(v, t, depth)}

    def once(self, v, t, depth):
        if depth > MAX_DEPTH:
            return {"r": "<too deep>", "ty": _tyname(v)}
        d = depth + 1
        if t is bytearray:
            return {"ba": bytes(v).hex()}
        if t is list:
            return [self.code(x, d) for x in v]
        if t is tuple:
            return {"t": [self.code(x, d) for x in v]}
        if t is dict:
            return {"d": [[self.code(k, d), self.code(x, d)] for k, x in v.items()]}
        if t is set:
            return {"set": [self.code(x, d) for x in v]}
        if t is frozenset:
            return {"fset": [self.code(x, d) for x in v]}
        if t is array.array:
            return {"arr": v.typecode, "v": [self.code(x, d) for x in v]}
        if isinstance(v, _NAMED):
            name = named(v, self.names)
            if name:
                return {"at": name}
        else:
            attrs = shapes.attributes(v)
            if attrs is not None and rebuildable(t):
                return {"new": named(t, self.names), "a": [[k, self.code(x, d)] for k, x in attrs.items()]}
            attrs = _attributes(v)
            if attrs is not None:
                return {"o": _tyname(v), "a": [[k, self.code(x, d)] for k, x in sorted(attrs.items())]}
        try:
            r = repr(v)
        except Exception:  # noqa: BLE001
            r = "<unrepresentable>"
        return {"r": _ADDR.sub("", r)[:300], "ty": _tyname(v)}


class Decoder:
    """The values of one call."""

    def __init__(self):
        self.by_id = {}

    def value(self, j, n=None):
        """`n`: the number by which other places refer to this value, itself included."""
        if j is None or isinstance(j, (bool, int, str)):
            return j
        if isinstance(j, list):
            out = self.by_id[n] = []
            out.extend(map(self.value, j))
            return out
        if not isinstance(j, dict):
            raise ValueError(f"cannot decode {j!r}")
        if "f" in j:
            return struct.unpack("<d", struct.pack("<Q", int(j["f"])))[0]
        if "ref" in j:
            return self.by_id.get(j["ref"])
        if "id" in j:
            out = self.value(j["v"], j["id"])
            self.by_id[j["id"]] = out
            return out
        if "b" in j:
            return bytes.fromhex(j["b"])
        if "ba" in j:
            return bytearray.fromhex(j["ba"])
        if "arr" in j:
            try:
                return array.array(j["arr"], [self.value(x) for x in j["v"]])
            except (OverflowError, ValueError, TypeError):      # a number that an edited case has there
                raise NotReplayable("array") from None
        if "t" in j:
            return tuple(map(self.value, j["t"]))
        if "d" in j:
            out = self.by_id[n] = {}
            for k, x in j["d"]:
                k = self.value(k)
                out[k] = self.value(x)
            return out
        if "set" in j:
            return set(map(self.value, j["set"]))
        if "fset" in j:
            return frozenset(map(self.value, j["fset"]))
        if "at" in j or "new" in j:
            try:
                x = shapes.deref(j.get("at") or j["new"])
                if "at" in j:
                    return x
                out = self.by_id[n] = object.__new__(x)
            except (ImportError, AttributeError, TypeError) as e:
                raise NotReplayable(str(e)) from None
            for a, x in j["a"]:
                object.__setattr__(out, a, self.value(x))
            return out
        if "o" in j or "r" in j:
            raise NotReplayable(j.get("o") or j.get("ty"))
        raise ValueError(f"cannot decode {j!r}")


def genc(v, names=None):
    """The code of one value."""
    return Encoder([v], names).all()[0]


def gdec(j):
    return Decoder().value(j)


def decode_case(case):
    """The arguments of one call."""
    d = Decoder()
    return [d.value(j) for j in case]


def replayable(j):
    if isinstance(j, list):
        return all(map(replayable, j))
    if isinstance(j, dict):
        if "o" in j or "r" in j:
            return False
        if "a" in j:
            return all(replayable(x) for _, x in j["a"])
        if "d" in j:
            return all(replayable(k) and replayable(x) for k, x in j["d"])
        for k in ("t", "set", "fset"):
            if k in j:
                return all(map(replayable, j[k]))
        if "id" in j:
            return replayable(j["v"])
    return True


def size_of(v, cap=1 << 20):
    """Rough element count (stops early past cap)."""
    n = 0
    stack, met = [v], set()
    while stack and n <= cap:
        x = stack.pop()
        t = type(x)
        n += 1
        if t in (int, float, bool, type(None)):
            continue
        if t in (str, bytes, bytearray):
            n += len(x) // 8
        elif t is array.array:
            n += len(x)
        elif not isinstance(x, _NAMED):
            if id(x) in met:
                continue
            met.add(id(x))
            if isinstance(x, (list, tuple, set, frozenset)):
                if n + len(x) > cap:
                    return cap + 1
                stack.extend(x)
            elif isinstance(x, dict):
                stack.extend(x.keys())
                stack.extend(x.values())
            else:
                stack.extend((_attributes(x) or {}).values())
    return n


def fresh_args(args):
    """The arguments of a call again, for a function that may change them: nothing mutable in them is the same object, and
    what they share they share again."""
    met = {}

    def copy(v):
        t = type(v)
        if t in _LEAVES or isinstance(v, _NAMED):
            return v
        if t is tuple or t is frozenset:
            return t(map(copy, v))
        if id(v) in met:
            return met[id(v)]
        if t is list:
            if set(map(type, v)) <= _LEAVES:
                out = met[id(v)] = list(v)
                return out
            out = met[id(v)] = []
            out.extend(map(copy, v))
        elif t is dict:
            out = met[id(v)] = {}
            for k, x in v.items():
                k = copy(k)
                out[k] = copy(x)
        elif t in (bytearray, set, array.array):
            out = met[id(v)] = t(map(copy, v)) if t is set else v[:]
        else:
            out = met[id(v)] = object.__new__(t)
            for a, x in (shapes.attributes(v) or {}).items():
                object.__setattr__(out, a, copy(x))
        return out
    return [copy(v) for v in args]


# ---------------------------------------------------------- planted bugs
KINDS = ["boundary", "constant", "off_by_one", "arith", "logic", "drop"]
_FLIP = {ast.Lt: ast.LtE, ast.LtE: ast.Lt, ast.Gt: ast.GtE, ast.GtE: ast.Gt, ast.Eq: ast.NotEq, ast.NotEq: ast.Eq,
         ast.In: ast.NotIn, ast.NotIn: ast.In, ast.Is: ast.IsNot, ast.IsNot: ast.Is}
_ARITH = {ast.Add: ast.Sub, ast.Sub: ast.Add, ast.Mult: ast.Add, ast.FloorDiv: ast.Mult, ast.Mod: ast.FloorDiv,
          ast.BitAnd: ast.BitOr, ast.BitOr: ast.BitAnd, ast.BitXor: ast.BitOr, ast.LShift: ast.RShift,
          ast.RShift: ast.LShift, ast.Div: ast.Mult, ast.Pow: ast.Mult}
_LOG_CALLS = {"print", "log", "debug", "info", "warning", "warn", "error", "exception", "critical"}


def _is_log_call(stmt):
    if not isinstance(stmt, ast.Expr) or not isinstance(stmt.value, ast.Call):
        return False
    f = stmt.value.func
    name = f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else ""
    return name in _LOG_CALLS


def _sites(fn):
    """(kind, path, line, description) for every mutable site in `fn`."""
    sites = []
    for node in ast.walk(fn):
        line = getattr(node, "lineno", fn.lineno)
        if isinstance(node, ast.Compare):
            for i, op in enumerate(node.ops):
                if type(op) in _FLIP:
                    sites.append(("boundary", node, i, line, f"{type(op).__name__} -> {_FLIP[type(op)].__name__}"))
        elif isinstance(node, ast.Constant) and type(node.value) is int and not isinstance(node.value, bool):
            sites.append(("constant", node, None, line, f"{node.value} -> {node.value + 1}"))
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "range" and node.args:
            sites.append(("off_by_one", node, None, line, "range end - 1"))
        elif isinstance(node, (ast.BinOp, ast.AugAssign)) and type(node.op) in _ARITH:
            sites.append(("arith", node, None, line, f"{type(node.op).__name__} -> {_ARITH[type(node.op)].__name__}"))
        elif isinstance(node, ast.BoolOp):
            sites.append(("logic", node, None, line, "and <-> or"))
        elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            sites.append(("logic", node, None, line, "drop `not`"))
    for node in ast.walk(fn):
        for field in ("body", "orelse"):
            stmts = getattr(node, field, None)
            if node is fn or not isinstance(stmts, list):
                continue
            for i, st in enumerate(stmts):
                if isinstance(st, (ast.Assign, ast.AugAssign, ast.Expr)) and not _is_log_call(st) and len(stmts) > 0:
                    sites.append(("drop", node, (field, i), st.lineno, f"drop statement on line {st.lineno}"))
    for i, st in enumerate(fn.body):
        if isinstance(st, (ast.Assign, ast.AugAssign, ast.Expr)) and not _is_log_call(st) \
                and not (isinstance(st, ast.Expr) and isinstance(st.value, ast.Constant)):
            sites.append(("drop", fn, ("body", i), st.lineno, f"drop statement on line {st.lineno}"))
    return sites


def _apply(kind, node, extra):
    if kind == "boundary":
        node.ops[extra] = _FLIP[type(node.ops[extra])]()
    elif kind == "constant":
        node.value = node.value + 1
    elif kind == "off_by_one":
        last = node.args[-1] if len(node.args) <= 2 else node.args[1]
        idx = node.args.index(last)
        node.args[idx] = ast.BinOp(left=last, op=ast.Sub(), right=ast.Constant(1))
    elif kind == "arith":
        node.op = _ARITH[type(node.op)]()
    elif kind == "logic":
        if isinstance(node, ast.BoolOp):
            node.op = ast.Or() if isinstance(node.op, ast.And) else ast.And()
        else:
            return "unary"
    elif kind == "drop":
        field, i = extra
        getattr(node, field)[i] = ast.Pass()


def _unwrap_not(tree, target):
    class T(ast.NodeTransformer):
        def visit_UnaryOp(self, n):
            self.generic_visit(n)
            return n.operand if n is target else n
    return T().visit(tree)


def plant(source, count=3, seed=0, first_line=1):
    """Seeded mutants of the function, whose source begins in `first_line` of
    its file: catalogue order, round-robin over kinds, spread across the
    function, no-op mutants dropped."""
    def parsed():
        tree = ast.parse(source)
        return ast.increment_lineno(tree, first_line - 1)
    base_tree = parsed()
    fn = base_tree.body[0]
    reference = ast.unparse(base_tree)
    rng = random.Random(seed)
    sites = _sites(fn)
    by_kind = {k: [i for i, s in enumerate(sites) if s[0] == k] for k in KINDS}
    for k in by_kind:
        rng.shuffle(by_kind[k])
    chosen_lines = []
    out = []
    rounds = 0
    while len(out) < count and any(by_kind.values()) and rounds < 64:
        rounds += 1
        for kind in KINDS:
            if len(out) >= count:
                break
            cand = by_kind[kind]
            if not cand:
                continue
            # farthest from already chosen lines; seeded ties (shuffled order)
            best = max(cand, key=lambda i: min([abs(sites[i][3] - ln) for ln in chosen_lines] or [1 << 30]))
            cand.remove(best)
            tree = parsed()
            msites = _sites(tree.body[0])
            if best >= len(msites):
                continue
            k, node, extra, line, desc = msites[best]
            if _apply(k, node, extra) == "unary":
                tree = _unwrap_not(tree, node)
            ast.fix_missing_locations(tree)
            try:
                text = ast.unparse(tree)
                compile(text, "<mutant>", "exec")
            except Exception:  # noqa: BLE001
                continue
            if text == reference or any(m["source"] == text for m in out):
                continue
            chosen_lines.append(line)
            out.append({"kind": kind, "line": line, "description": f"{kind}: {desc}", "source": text})
    return out
