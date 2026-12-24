"""What the arguments of a Python function look like, and the flat arrays a kernel gets for them.

A kernel takes numbers and arrays of numbers. A Python function may take objects, tuples, nested lists and `array`s. Its
*shape* says what every call of the workloads passed, and its *layout* which parts of that a kernel needs, and as which
flat parameters:

    G: Array2D(width: int, height: int, data: array('d'))    ->  G_width: bigint, G_height: bigint, G_data: mut_slice<f64>

Both are JSON, kept in the contract (`adapter.layout`). The boundary glue takes real arguments apart in this way on every
call. Here the same is done in Python, in both directions, so that the engine can test a kernel with flat values: `case`
gives the flat values of real arguments, `build` makes real arguments of flat values, and `after` gives the flat values
again once the function has worked on them.

A shape is one of
    "int" "float" "bool" "none" "str" "bytes" "bytearray"
    ["list", S]              S: the shape of its items (null: never had any)
    ["tuple", [S, ...]]      a tuple of that many items
    ["items", S]             a tuple of any length, of items alike
    ["array", "d"]           array.array, with its type code
    ["object", C, {a: S}]    an object of the class C ("module:Qualified.Name") and its attributes
    ["ref", C]               a function, class or module
    ["any"]                  anything else: a kernel can take it only if the function never looks at it

Lists in lists: every distinct inner list is a *row*. Rows lie one after the other in one array for all of them, and an
outer list holds the numbers of its rows. A list that occurs twice is one row, so that a change made through one place is
seen in the other, as in Python.
"""

import array
import importlib
import json
import sys
import types

MAX_DEPTH = 8
TUPLE_ITEMS = 12        # a longer tuple of numbers is a sequence
NUMBERS = {int: "int", float: "float", bool: "bool"}
SCALARS = {"int": "bigint", "float": "f64", "bool": "bool"}
# type code: (element type at the kernel's boundary, bytes)
CODES = {"d": ("f64", 8), "q": ("i64", 8), "l": ("i64", 8), "i": ("i32", 4), "B": ("u8", 1)}
if array.array("l").itemsize != 8:
    del CODES["l"]
ANY = ["any"]


class NoFit(Exception):
    """A value does not have the shape a kernel is for."""


# --------------------------------------------------------------- shapes
def ref_of(obj, names=None):
    """"module:Qualified.Name" of a class or function, "module" of a module."""
    if isinstance(obj, types.ModuleType):
        return obj.__name__
    module = getattr(obj, "__module__", None) or "builtins"
    return f"{(names or {}).get(module, module)}:{getattr(obj, '__qualname__', getattr(obj, '__name__', '?'))}"


def deref(ref):
    module, _, path = ref.partition(":")
    obj = importlib.import_module(module)
    for name in path.split(".") if path else ():
        obj = getattr(obj, name)
    return obj


def attributes(v):
    """{name: value} of a plain object's own attributes, or None if it is not a plain one."""
    t = type(v)
    if t.__module__ == "builtins" or t.__getattribute__ is not object.__getattribute__ or t.__setattr__ is not object.__setattr__:
        return None
    out = {}
    d = getattr(v, "__dict__", None)
    if isinstance(d, dict):
        out.update((k, x) for k, x in d.items() if type(k) is str)
    slots = False
    for c in t.__mro__:
        names = c.__dict__.get("__slots__", ())
        for n in [names] if isinstance(names, str) else names:
            slots = True
            if n not in ("__dict__", "__weakref__"):
                n = f"_{c.__name__.lstrip('_')}{n}" if n.startswith("__") and not n.endswith("__") else n
                try:
                    out[n] = getattr(v, n)
                except AttributeError:
                    pass
    return out if d is not None or slots else None


def observe(v, names=None, depth=0, seen=None):
    """The shape of a value. `names` maps the names of modules (`__main__`) to those they have when imported."""
    t = type(v)
    if t in NUMBERS:
        return NUMBERS[t]
    if v is None:
        return "none"
    if t in (str, bytes, bytearray):
        return t.__name__
    if depth > MAX_DEPTH:
        return ANY
    seen = {} if seen is None else seen
    key = id(v)
    if key in seen:
        return seen[key]
    seen[key] = ANY         # one that contains itself
    out = ANY
    if t is list or t is tuple:
        kinds = set(map(type, v))
        if len(kinds) == 1 and kinds <= NUMBERS.keys():
            item = NUMBERS[kinds.pop()]
        else:
            item = None
        if t is tuple and len(v) <= TUPLE_ITEMS:
            out = ["tuple", [observe(x, names, depth + 1, seen) for x in v]]
        else:
            if item is None:
                for x in v:
                    s = observe(x, names, depth + 1, seen)
                    item = s if item is None else join(item, s)
                    if item == ANY:
                        break
            out = ["list" if t is list else "items", item]
    elif t is array.array:
        out = ["array", v.typecode]
    elif isinstance(v, (type, types.FunctionType, types.BuiltinFunctionType, types.ModuleType)):
        out = ["ref", ref_of(v, names)]
    else:
        attrs = attributes(v)
        if attrs is not None and len(attrs) <= 64:
            out = ["object", ref_of(t, names), {k: observe(x, names, depth + 1, seen) for k, x in sorted(attrs.items())}]
    seen[key] = out
    return out


def join(a, b):
    """The shape of a place that held a value of shape `a` and one of shape `b`."""
    if a == b:
        return a
    if a is None or b is None:
        return b if a is None else a
    if isinstance(a, list) and isinstance(b, list) and a[0] == b[0]:
        kind = a[0]
        if kind in ("list", "items"):
            return [kind, join(a[1], b[1])]
        if kind == "tuple" and len(a[1]) == len(b[1]):
            return [kind, [join(x, y) for x, y in zip(a[1], b[1])]]
        if kind == "object" and a[1] == b[1]:
            # An attribute that some objects do not have is not one to rely on.
            return [kind, a[1], {k: join(x, b[2][k]) for k, x in a[2].items() if k in b[2]}]
    return ANY


def usable(s):
    """Whether a kernel could use a value of this shape at all."""
    return s is not None and s != ANY


def fits(s, of):
    """Whether every value of the shape `s` also has the shape `of`."""
    return join(s, of) == of


def common(counted):
    """The shape to make a kernel for, of [(shape of a call's argument, how often)]: that of most calls, and whatever goes
    with it. A call with another one runs the original."""
    counted = sorted(counted, key=lambda c: -c[1])
    best = None
    for s, _ in counted:
        j = s if best is None else join(best, s)
        if best is None or spoiled(j) <= spoiled(best):
            best = j
    return best


def spoiled(s):
    """How many places of a shape say nothing."""
    if s == ANY:
        return 1
    if isinstance(s, list) and s[0] in ("list", "items"):
        return spoiled(s[1])
    if isinstance(s, list) and s[0] == "tuple":
        return sum(map(spoiled, s[1]))
    if isinstance(s, list) and s[0] == "object":
        return sum(map(spoiled, s[2].values()))
    return 0


def text(s):
    """A shape for people."""
    if s is None:
        return "?"
    if isinstance(s, str):
        return {"none": "None"}.get(s, s)
    kind = s[0]
    if kind == "list":
        return f"list[{text(s[1])}]" if s[1] is not None else "list"
    if kind == "items":
        return f"tuple[{text(s[1])}, ...]"
    if kind == "tuple":
        return f"tuple[{', '.join(map(text, s[1])) or '()'}]"
    if kind == "array":
        return f"array('{s[1]}')"
    if kind == "object":
        return f"{s[1].rpartition(':')[2]}({', '.join(f'{k}: {text(x)}' for k, x in s[2].items())})"
    if kind == "ref":
        return s[1].rpartition(":")[2] or s[1]
    return "anything"


def dumps(s):
    return json.dumps(s, separators=(",", ":"))


# --------------------------------------------------------------- layouts
def step(v, s):
    """One step into a value: an item of a tuple, or an attribute (".name")."""
    if type(s) is int:
        if type(v) is not tuple or not s < len(v):
            raise NoFit("not a tuple of that length")
        return v[s]
    try:
        return getattr(v, s[1:])
    except AttributeError:
        raise NoFit(f"no attribute {s[1:]}") from None


def exactly(v, shape):
    """`v`, if it is of the kind that the shape says."""
    kind = shape[0] if isinstance(shape, list) else shape
    if kind in ("any", "ref"):
        return v            # that it is there is all that matters
    want = deref(shape[1]) if kind == "object" else {"list": list, "tuple": tuple, "items": tuple, "array": array.array, "int": int,
                                                     "float": float, "bool": bool, "str": str, "bytes": bytes,
                                                     "bytearray": bytearray, "none": type(None)}.get(kind)
    if type(v) is not want or kind == "tuple" and len(v) != len(shape[1]) or kind == "array" and v.typecode != shape[1]:
        raise NoFit(f"{type(v).__name__} is not {text(shape)}")
    return v


def part(v, shape, s):
    """(value, shape) of a part of something that has to be what its shape says."""
    v = step(exactly(v, shape), s)
    return v, shape[1][s] if type(s) is int else shape[2][s[1:]]


def items_of(v, box):
    """The items of a sequence that has to be exactly a `box`: "list", "items" (tuple), "bytes", "bytearray", "array:d"."""
    kind = {"list": list, "items": tuple, "bytes": bytes, "bytearray": bytearray}.get(box, array.array)
    if type(v) is not kind or (kind is array.array and v.typecode != box[6:]):
        raise NoFit(f"{type(v).__name__} is not {box}")
    return v


def numbers(v, box, ty):
    xs = list(items_of(v, box))
    if box in ("list", "items") and any(type(x) is not (float if ty == "f64" else int) for x in xs):
        raise NoFit(f"not only {ty}")
    return xs


def scalar(v, ty):
    if type(v) is not {"bigint": int, "f64": float, "bool": bool}[ty]:
        raise NoFit(f"{type(v).__name__} is not {ty}")
    return v


def make(box, xs):
    if box == "list":
        return list(xs)
    if box == "items":
        return tuple(xs)
    try:
        return bytes(xs) if box == "bytes" else bytearray(xs) if box == "bytearray" else array.array(box[6:], xs)
    except (ValueError, OverflowError):
        raise NoFit("a number that does not fit") from None


class Rows:
    """The numbered inner lists of one kind."""

    def __init__(self, box, ty):
        self.box, self.ty = box, ty
        self.number, self.rows = {}, []

    def of(self, v, new=True):
        k = self.number.get(id(v))
        if k is None:
            if not new:
                raise NoFit("a list that was not there before")
            items_of(v, self.box)
            k = self.number[id(v)] = len(self.rows)
            self.rows.append(v)
        return k


class Layout:
    """The flat parameters of a kernel: `adapter.layout` of its contract.

    {"params": [the function's parameters], "shapes": {place: shape}, "ret": the shape of a result that is not a number,
     "leaves": [leaf, ...]} with one leaf for one or more flat parameters, in their order:

        {"is": "scalar", "at": path, "type": T, "names": [n]}
        {"is": "cell", "at": path, "type": T, "names": [n]}             a number the kernel changes: an array of one
        {"is": "seq", "at": path, "box": B, "type": T, "mut": b, "names": [n]}
        {"is": "table", "at": path, "box": B, "cols": [[path in the item, type or row pool], ...], "mut": [i, f],
         "nodes": [path in the item, ...], "names": [count, whole numbers and rows, floats] (null: none of them)}
                                                                        nodes: parts of that kind, as below
        {"is": "rows", "box": B, "type": T, "mut": b, "names": [places, numbers]}
        {"is": "ret", "type": T, "count": n, "names": [n]}              numbers of a result that is a tuple
        {"is": "node", "at": path, "names": []}                         something of that kind: nothing else of it matters
                                                                        (of "any" kind, or "ref": something is there)
        {"is": "none", "at": path, "names": []}                         None
        {"is": "ref", "at": path, "ref": R, "names": []}                that very function, class or module
        {"is": "class", "at": path, "item": path in an item or null, "class": C, "attrs": [a, ...], "names": []}
                                                                        an object that has these from its class, not itself

    A path begins with a parameter's name, or "@module:name" for a global of a module."""

    def __init__(self, spec):
        self.spec = spec
        self.params = spec["params"]
        self.leaves = spec["leaves"]

    # -- what the engine sees
    def flat(self):
        """[(name, type)] of the kernel's parameters."""
        out = []
        for x in self.leaves:
            kind, names = x["is"], x["names"]
            if kind == "scalar":
                out.append((names[0], x["type"]))
            elif kind in ("cell", "ret"):
                out.append((names[0], f"mut_slice<{x['type']}>"))
            elif kind == "seq":
                out.append((names[0], f"{'mut_' if x['mut'] else ''}slice<{x['type']}>"))
            elif kind == "rows":
                out += [(names[0], "slice<bigint>"), (names[1], f"{'mut_' if x['mut'] else ''}slice<{x['type']}>")]
            elif kind == "table":
                out.append((names[0], "bigint"))
                for n, ty, mut in zip(names[1:], ("bigint", "f64"), x["mut"]):
                    if n:
                        out.append((n, f"{'mut_' if mut else ''}slice<{ty}>"))
        return out

    def about(self):
        """For people: what each parameter, or group of them, is."""
        def at(path):
            first = path[0].rpartition(":")[2] if path[0].startswith("@") else path[0]
            return first + "".join(f"[{p}]" if type(p) is int else p for p in path[1:])

        out = []
        for x in self.leaves:
            kind, names = x["is"], [n and f"`{n}`" for n in x["names"]]
            if kind == "scalar":
                out.append(f"{names[0]} is {at(x['at'])}")
            elif kind == "cell":
                out.append(f"{names[0]} holds one number, {at(x['at'])}")
            elif kind == "seq":
                out.append(f"{names[0]} has the numbers of {at(x['at'])}")
            elif kind == "rows":
                out.append(f"{names[0]} has, for each of the inner lists ({text(['list', None]) if x['box'] == 'list' else x['box']} of "
                           f"{x['type']}), the position of its first number in {names[1]} and how many there are")
            elif kind == "table":
                what = [f"item{''.join(f'[{p}]' if type(p) is int else p for p in sub)}"
                        + ("" if isinstance(ty, str) else " (the number of an inner list)") for sub, ty in x["cols"]]
                ints = [w for w, (_, ty) in zip(what, x["cols"]) if ty != "f64"]
                floats = [w for w, (_, ty) in zip(what, x["cols"]) if ty == "f64"]
                parts = [f"{n} has, item by item, {', '.join(w)}" for n, w in zip(names[1:], (ints, floats)) if n]
                out.append(", ".join([f"{names[0]} is len({at(x['at'])})"] + parts))
            elif kind == "ret":
                out.append(f"{names[0]} gets the {'floats' if x['type'] == 'f64' else 'whole numbers'} of the result, a tuple")
        return out

    def structure(self):
        """The parameters that say how the arguments hang together: other numbers there make no arguments at all, as a
        rule. {name: "all" (its values) or "length"}."""
        out = {}
        for x in self.leaves:
            names = x["names"]
            if x["is"] in ("cell", "ret"):
                out[names[0]] = "length"
            elif x["is"] == "rows":
                out.update({names[0]: "all", names[1]: "length"})
            elif x["is"] == "table":
                out[names[0]] = "all"
                rows = any(ty not in ("bigint", "f64", "bool") for _, ty in x["cols"])
                if names[1]:
                    out[names[1]] = "all" if rows else "length"
                if names[2]:
                    out[names[2]] = "length"
        return out

    # -- real arguments -> flat values
    def place(self, env, path):
        v, shape = env[path[0]], self.spec["shapes"][path[0]]
        for s in path[1:]:
            v, shape = part(v, shape, s)
        return v

    def guard(self, x, env):
        """What the kernel knows of its arguments without a parameter for it."""
        path = x["at"]
        v, shape = self.place(env, path), self.shape_at(path)
        if x["is"] == "none" and v is not None or x["is"] == "ref" and v is not deref(x["ref"]):
            raise NoFit("another object")
        if x["is"] == "node":
            exactly(v, shape)
        if x["is"] == "class":
            for o in [v] if x["item"] is None else items_of(v, "list" if shape[0] == "list" else "items"):
                s = shape if x["item"] is None else shape[1]
                for p in x["item"] or ():
                    o, s = part(o, s, p)
                own = attributes(exactly(o, s)) or {}
                if any(a in own for a in x["attrs"]):
                    raise NoFit("an object with a method or default of its own")

    def flatten(self, env, rows=None):
        """The values of the flat parameters, by name. `rows`: the numbered inner lists as they were before a call."""
        out = {}
        pools = rows or {(x["box"], x["type"]): Rows(x["box"], x["type"]) for x in self.leaves if x["is"] == "rows"}
        new = rows is None
        for x in self.leaves:
            kind, names = x["is"], x["names"]
            if kind == "scalar":
                out[names[0]] = scalar(self.place(env, x["at"]), x["type"])
            elif kind == "cell":
                out[names[0]] = [scalar(self.place(env, x["at"]), x["type"])]
            elif kind == "seq":
                out[names[0]] = numbers(self.place(env, x["at"]), x["box"], x["type"])
            elif kind == "table":
                ints, floats = [], []
                table = items_of(self.place(env, x["at"]), x["box"])
                shape = self.shape_at(x["at"])[1]
                for item in table:
                    for sub in x["nodes"]:
                        v, s = item, shape
                        for p in sub:
                            v, s = part(v, s, p)
                        exactly(v, s)
                    for sub, ty in x["cols"]:
                        v, s = item, shape
                        for p in sub:
                            v, s = part(v, s, p)
                        if ty == "f64":
                            floats.append(scalar(v, ty))
                        elif ty in ("bigint", "bool"):
                            ints.append(int(scalar(v, ty)))
                        else:
                            ints.append(pools[tuple(ty)].of(v, new))
                out[names[0]] = len(table)
                out.update({n: xs for n, xs in zip(names[1:], (ints, floats)) if n})
            elif not names:
                self.guard(x, env)
        for x in self.leaves:
            if x["is"] == "rows":
                places, xs = [], []
                for row in pools[x["box"], x["type"]].rows:
                    places += [len(xs), len(row)]
                    xs += numbers(row, x["box"], x["type"])
                out.update(zip(x["names"], (places, xs)))
        return out, pools

    def case(self, env):
        """The flat values of a call with the arguments `env` ({parameter: value}); of a result they are zeros."""
        out, _ = self.flatten(env)
        for x in self.leaves:
            if x["is"] == "ret":
                out[x["names"][0]] = [0.0 if x["type"] == "f64" else 0] * x["count"]
        return [out[n] for n, _ in self.flat()]

    # -- flat values -> real arguments
    def build(self, values):
        """({place: value}, what `after` needs) for one case of flat values."""
        flat = dict(zip((n for n, _ in self.flat()), values))
        got = {}            # the value of every leaf, by its path
        pools = {}
        for x in self.leaves:
            if x["is"] == "rows":
                places, xs = flat[x["names"][0]], flat[x["names"][1]]
                pool = pools[x["box"], x["type"]] = Rows(x["box"], x["type"])
                at = 0
                if len(places) % 2:
                    raise NoFit("half a row")
                for a, n in zip(places[::2], places[1::2]):
                    if a != at or not 0 <= n <= len(xs) - at:
                        raise NoFit("rows that overlap")
                    pool.of(make(x["box"], xs[at:at + n]))
                    at += n
                if at != len(xs):
                    raise NoFit("numbers of no row")
        for x in self.leaves:
            kind, names = x["is"], x["names"]
            if kind == "ret":
                if len(flat[names[0]]) != x["count"]:
                    raise NoFit("a result of another length")
                continue
            if kind == "rows" or not names:
                continue
            v = flat[names[0]]
            if kind == "cell":
                if len(v) != 1:
                    raise NoFit("one number")
                v = v[0]
            elif kind == "seq":
                v = make(x["box"], v)
            elif kind == "table":
                v = self.table(x, v, flat, pools)
            got[tuple(x["at"])] = v
        env = {p: self.value(self.spec["shapes"].get(p, ANY), (p,), got) for p in self.params}
        env.update({p: self.value(s, (p,), got) for p, s in self.spec["shapes"].items() if p.startswith("@")})
        return env, pools

    def table(self, x, n, flat, pools):
        cols, names = x["cols"], x["names"]
        ints = flat[names[1]] if names[1] else []
        floats = flat[names[2]] if names[2] else []
        ki, kf = sum(ty != "f64" for _, ty in cols), sum(ty == "f64" for _, ty in cols)
        if not 0 <= n <= 1 << 24 or len(ints) != n * ki or len(floats) != n * kf:
            raise NoFit("columns of different lengths")
        ints, floats, out = iter(ints), iter(floats), []
        shape = self.shape_at(x["at"])[1]
        for _ in range(n):
            got = {}
            for sub, ty in cols:
                if ty == "f64":
                    v = next(floats)
                elif ty == "bigint":
                    v = next(ints)
                elif ty == "bool":
                    v = next(ints)
                    if v not in (0, 1):
                        raise NoFit("not a truth value")
                    v = bool(v)
                else:
                    k, rows = next(ints), pools[tuple(ty)].rows
                    if not 0 <= k < len(rows):
                        raise NoFit("no such row")
                    v = rows[k]
                got[tuple(sub)] = v
            out.append(self.value(shape, (), got))
        return make(x["box"], out)

    def shape_at(self, path):
        s = self.spec["shapes"][path[0]]
        for p in path[1:]:
            s = s[1][p] if type(p) is int else s[2][p[1:]]
        return s

    def value(self, s, path, got):
        """A value of the shape `s`, made of the leaves below `path`; None where the kernel looks at nothing."""
        if path in got:
            return got[path]
        kind = s[0] if isinstance(s, list) else s
        if kind == "tuple":
            return tuple(self.value(x, path + (k,), got) for k, x in enumerate(s[1]))
        if kind == "object":
            try:
                out = object.__new__(deref(s[1]))
            except TypeError:
                raise NoFit(f"no plain {s[1]}") from None
            for a, x in s[2].items():
                object.__setattr__(out, a, self.value(x, path + ("." + a,), got))
            return out
        if kind == "ref":
            return deref(s[1])
        if kind == "array":
            return array.array(s[1])
        return {"int": 0, "float": 0.0, "bool": False, "str": "", "bytes": b"", "bytearray": bytearray(), "list": [], "items": ()}.get(kind)

    def after(self, env, pools, result):
        """The values of the parameters a kernel changes, once the original has run on what `build` made."""
        flat, _ = self.flatten(env, pools)
        nums = {"i": [], "f": []}
        if self.spec.get("ret"):
            self.result(self.spec["ret"], result, nums)
        for x in self.leaves:
            if x["is"] == "ret":
                flat[x["names"][0]] = nums["f" if x["type"] == "f64" else "i"]
        return [flat[n] for n, t in self.flat() if t.startswith("mut_")]

    def result(self, s, v, nums):
        if isinstance(s, str) and s in SCALARS:
            nums["f" if s == "float" else "i"].append(scalar(v, SCALARS[s]) + 0)
        elif isinstance(s, list) and s[0] == "tuple":
            if type(v) is not tuple or len(v) != len(s[1]):
                raise NoFit("another result")
            for x, y in zip(s[1], v):
                self.result(x, y, nums)
        elif v is not None:
            raise NoFit("another result")


def global_place(module, name):
    return f"@{module}:{name}"


def bind(fn, a, kw=None):
    """{parameter: value} of a call, with the defaults of those that it did not get; None if it would not run."""
    code = fn.__code__
    names = code.co_varnames[:code.co_argcount]
    if len(a) > len(names):
        return None
    env = dict(zip(names, a))
    for k, v in (kw or {}).items():
        if k in env or k not in names:
            return None
        env[k] = v
    defaults = fn.__defaults__ or ()
    for k, v in zip(names[len(names) - len(defaults):], defaults):
        env.setdefault(k, v)
    return env if len(env) == len(names) else None


def module_of(place):
    """(module, name) of "@module:name"."""
    module, _, name = place[1:].partition(":")
    return sys.modules.get(module) or importlib.import_module(module), name
