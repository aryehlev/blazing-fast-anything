"""The CPython boundary of a kernel whose arguments are objects, tuples, nested lists or arrays, as assembly.

It takes the arguments of a call apart as the contract's layout says (see `bfa_shapes`), into flat arrays that belong to
this extension, runs the kernel on them, and on BFA_OK puts what changed back where it came from: only numbers and list
items that are different, so that everything else stays the very same object. Whatever does not have the shape the kernel
is for, or a kernel that hands back its input, runs the original function with the untouched arguments.

The kernel has other things built in: functions it worked in place, what global names stood for, methods and other
attributes of classes. `links` in the contract lists them. At the first call the glue asks the runtime for the live objects
(`prepare`, see port/__init__.py, which also checks that they are what the kernel was verified with) and keeps them; every
call then checks that the names still mean those objects, that the functions still have that code, and that no class was
changed since (`tp_version_tag`, which CPython renews whenever a class or one of its bases changes).

The flat arrays are kept for the next call. A call that arrives while one is under way (from a `__del__`, say) runs the
original.
"""

import bfa_shapes as shapes
from bfa_asm import F, I
from bfa_glue import METH_O, Glue, Unsupported
from bfa_struct import flat_args, in_block

TAG = 384               # offset of tp_version_tag in a type object; `prepare` checks it
VIEW = 80               # sizeof(Py_buffer): buf 0, obj 8, len 16, itemsize 24, format 40
KEEP = 1 << 20          # a larger array is not kept for the next call
MAX_TRIES = 16          # how often `prepare` is asked again after something changed
KIND = {"f64": ("f64", 8), "bigint": ("i64", 8), "i64": ("i64", 8), "i32": ("i32", 4), "u8": ("u8", 1)}


class LayoutGlue(Glue):
    def __init__(self, contract, ext_name, target):
        super().__init__(contract, ext_name, target)
        self.layout = self.adapter["layout"]
        self.links = self.adapter["links"]
        self.leaves = [x for x in self.layout["leaves"] if x["is"] != "class"]
        self.classes = {(tuple(x["at"]), None if x["item"] is None else tuple(x["item"])): x
                        for x in self.layout["leaves"] if x["is"] == "class"}
        self.slots = {}             # name of an array -> its place in `buffers`
        self.where = links_at(self.links)
        m = self.m
        m.zeros("refs", 8 * self.where["count"])
        m.zeros("tags", 8 * max(1, len(self.links["classes"])))
        for name in ("held", "prepare", "ready", "tries", "busy", "tuple_items", "big"):
            m.zeros(name, 8)

    # -- small things
    def ref(self, k):
        """An object that `prepare` found."""
        return self.f.load("i64", self.data("refs"), disp=8 * k)

    def buffer(self, name, size, fail):
        """The address of an array of `size` bytes."""
        k = self.slots.setdefault(name, len(self.slots))
        f = self.f
        p = f.call("bfa_glue_grow", [f.alui("add", self.data("buffers"), 16 * k), size], ret=I, local=True)
        f.bri("eq", p, 0, fail)
        return p

    def items(self, o, box):
        """The address of a list's or tuple's items."""
        f = self.f
        return f.load("i64", o, disp=24) if box == "list" else f.alu("add", o, f.load("i64", self.data("tuple_items")))

    def type_of(self, box):
        if box.startswith("array"):
            return self.ref(self.where["array"])
        return self.ext_obj({"list": "PyList_Type", "items": "PyTuple_Type", "tuple": "PyTuple_Type", "bytes": "PyBytes_Type",
                             "bytearray": "PyByteArray_Type", "int": "PyLong_Type", "float": "PyFloat_Type",
                             "bool": "PyBool_Type", "str": "PyUnicode_Type"}[box])

    def number(self, o, ty, fail):
        """The number in an object, for the kernel."""
        f = self.f
        if ty == "f64":
            self.exact_type(o, self.ext_obj("PyFloat_Type"), fail)
            return f.load("f64", o, disp=16)
        if ty == "bigint":
            self.exact_type(o, self.ext_obj("PyLong_Type"), fail)
            return self.as_int64(o, self.ovf, fail)
        yes = f.set("eq", o, self.ext_obj("_Py_TrueStruct"))
        ok = f.label()
        f.bri("ne", yes, 0, ok)
        f.br("ne", o, self.ext_obj("_Py_FalseStruct"), fail)
        f.place(ok)
        return yes

    def boxed(self, v, ty, fail):
        """A new object of a number."""
        f = self.f
        o = f.call(*{"f64": ("PyFloat_FromDouble", [v]), "bool": ("PyBool_FromLong", [v])}.get(ty, ("PyLong_FromLongLong", [v])), ret=I)
        f.bri("eq", o, 0, fail)
        return o

    def own(self, o):
        """Keep a new reference until the end of the call, or until the same place in a loop gets the next one."""
        f = self.f
        k = self.owned
        self.owned += 1
        old = f.load("i64", self.owns, disp=8 * k)
        f.store("i64", self.owns, o, disp=8 * k)
        f.call("Py_DecRef", [old])
        return o

    def of_kind(self, o, shape, fail):
        """`o` must be of the kind that the shape says. What is in it is another matter: see `parts`."""
        kind = shape if isinstance(shape, str) else shape[0]
        if kind == "none":
            self.f.br("ne", o, self.ext_obj("_Py_NoneStruct"), fail)
        elif kind == "object":
            self.exact_type(o, self.ref(self.where["classes"] + self.where["class"][shape[1]]), fail)
        elif kind not in ("any", "ref"):        # the kernel only has to know that these are there
            self.exact_type(o, self.type_of(kind), fail)

    def attribute(self, o, name, fail):
        f = self.f
        v = f.call("PyObject_GetAttr", [o, self.ref(self.where["names"][name])], ret=I)
        f.bri("eq", v, 0, fail)
        return self.own(v)

    # -- taking the arguments apart
    def visit(self, path, shape, o, fail):
        """Everything at and below a place of the arguments that the kernel uses."""
        f = self.f
        leaf = self.at.get(path)
        kind = leaf["is"] if leaf else None
        if kind == "scalar":
            v = self.number(o, leaf["type"], fail)
            self.scalar_guard(v, self.domain.get(leaf["names"][0]), leaf["type"] == "f64", fail)
            self.args[leaf["names"][0]] = v
        elif kind == "cell":
            slot = f.slot(8)
            v = self.number(o, leaf["type"], fail)
            f.store("f64" if leaf["type"] == "f64" else "i64", slot, v)
            old = f.slot(8)
            f.store("i64", old, f.load("i64", slot))
            self.args[leaf["names"][0]] = slot
            self.args[leaf["names"][0] + "_len"] = f.li(1)
            self.cells.append((path, leaf, slot, old))
        elif kind == "seq":
            self.sequence(path, leaf, o, fail)
        elif kind == "table":
            self.exact_type(o, self.type_of(leaf["box"]), fail)
            self.tables.append((leaf, o, f.load("i64", o, disp=16)))
        elif kind == "ref":
            f.br("ne", o, self.ref(self.where["things"][leaf["ref"]]), fail)
        elif kind in ("node", "none"):
            self.of_kind(o, shape, fail)
        if (path, None) in self.classes:
            self.of_kind(o, shape, fail)
            self.from_class(self.classes[path, None], o, fail)
        if isinstance(shape, list) and shape[0] in ("tuple", "object") and any(p[:len(path)] == path for p in self.at):
            self.objects[path] = o
            for step, sub, x in self.parts(path, shape, o, {p[len(path)] for p in self.at if len(p) > len(path)
                                                            and p[:len(path)] == path}, fail):
                self.visit(path + (step,), sub, x, fail)

    def parts(self, path, shape, o, wanted, fail):
        """(step, shape, object) of the wanted items of a tuple, or attributes of an object, whose kind is checked."""
        f = self.f
        if shape[0] == "tuple":
            self.exact_type(o, self.ext_obj("PyTuple_Type"), fail)
            f.bri("ne", f.load("i64", o, disp=16), len(shape[1]), fail)
            items = self.items(o, "items") if wanted else None
            for k, s in enumerate(shape[1]):
                if k in wanted:
                    yield k, s, f.load("i64", items, disp=8 * k)
        else:
            self.of_kind(o, shape, fail)
            for name, s in shape[2].items():
                if "." + name in wanted:
                    yield "." + name, s, self.attribute(o, name, fail)

    def from_class(self, leaf, o, fail):
        """`o` must have these attributes from its class."""
        f = self.f
        attributes = next(c["attributes"] for c in self.links["classes"] if c["ref"] == leaf["class"])
        for name in leaf["attrs"]:
            v, want = self.attribute(o, name, fail), self.ref(self.where["inherited"][leaf["class"], name])
            kind = attributes[name][0]
            if kind in ("function", "classmethod"):
                self.exact_type(v, self.ext_obj("PyMethod_Type"), fail)
                f.br("ne", f.call("PyMethod_Function", [v], ret=I), want, fail)
                if kind == "function":
                    f.br("ne", f.call("PyMethod_Self", [v], ret=I), o, fail)
            else:
                f.br("ne", v, want, fail)

    def sequence(self, path, leaf, o, fail):
        f = self.f
        name, box, ty = leaf["names"][0], leaf["box"], leaf["type"]
        kind, size = KIND[ty]
        self.exact_type(o, self.type_of(box), fail)
        view = None
        if box in ("list", "items"):
            n = f.load("i64", o, disp=16)
            p = self.buffer(name, f.alui("add", f.shifti("shl", n, 3), 8), fail)
            f.bri("ne", f.call("bfa_glue_" + ("floats" if ty == "f64" else "ints"), [self.items(o, box), p, n], ret=I, local=True), 0,
                  fail)
        else:
            view = self.view(o, box, leaf["mut"], fail)
            n = f.load("i64", view, disp=16)
            if size > 1:
                n = f.shifti("shr", n, size.bit_length() - 1)
            p = f.load("i64", view)
            if leaf["mut"]:
                p = self.buffer(name, f.alui("add", f.load("i64", view, disp=16), 8), fail)
                f.call("memcpy", [p, f.load("i64", view), f.load("i64", view, disp=16)])
        d = self.domain.get(name)
        self.len_guard(n, d, fail)
        if self.has_elem_guard(d):
            self.loop(n, lambda k: self.scalar_guard(f.load(kind, p, k, size), d, ty == "f64", fail))
        self.args[name], self.args[name + "_len"] = p, n
        self.seqs.append((path, leaf, o, p, n, view))

    def view(self, o, box, write, fail):
        """A Py_buffer of an array, bytes or bytearray; released at the end of the call."""
        f = self.f
        view = f.alui("add", self.views, VIEW * self.viewed)
        self.viewed += 1
        self.see(o, view, box, write, fail)
        return view

    def see(self, o, view, box, write, fail):
        f = self.f
        got = self.int32(f.call("PyObject_GetBuffer", [o, view, f.li(0x4 | 0x8 | (0x1 if write else 0))], ret=I))
        f.bri("ne", got, 0, fail)
        if box.startswith("array"):         # a pointer to its type code, as a string
            code = f.load("i64", view, disp=40)
            f.bri("ne", f.load("u8", code), ord(box[6:]), fail)
            f.bri("ne", f.load("u8", code, disp=1), 0, fail)

    def table(self, leaf, o, n, fail):
        """The columns of a list of tuples, objects or lists."""
        f = self.f
        cols = [(tuple(p), ty) for p, ty in leaf["cols"]]
        shape = self.shape_at(leaf["at"])[1]
        ints, floats = [ty for _, ty in cols if ty != "f64"], [ty for _, ty in cols if ty == "f64"]
        arrays = {}
        for name, some in ((leaf["names"][1], ints), (leaf["names"][2], floats)):
            if name:
                arrays[some is floats] = p = self.buffer(name, f.alui("add", f.alui("mul", n, 8 * len(some)), 8), fail)
                self.args[name], self.args[name + "_len"] = p, f.alui("mul", n, len(some))
        self.args[leaf["names"][0]] = n
        items = self.items(o, leaf["box"])
        place = {}
        for k, (p, ty) in enumerate(cols):
            place[p] = (ty == "f64", sum(1 for _, t in cols[:k] if (t == "f64") == (ty == "f64")), ty)
        inside = {item: x for (at, item), x in self.classes.items() if at == tuple(leaf["at"]) and item is not None}
        nodes = {tuple(p) for p in leaf["nodes"]}
        wanted = {*place, *inside, *nodes}

        def one(k):
            at = {False: f.alui("mul", k, len(ints)), True: f.alui("mul", k, len(floats))}

            def go(path, shape, o):
                if path in place:
                    is_f, j, ty = place[path]
                    if isinstance(ty, list):
                        v = self.row_number(tuple(ty), o, fail)
                    else:
                        v = self.number(o, ty, fail)
                    f.store("f64" if is_f else "i64", arrays[is_f], v, at[is_f], 8, 8 * j)
                    return
                if isinstance(shape, str) or shape[0] not in ("tuple", "object"):
                    return self.of_kind(o, shape, fail)
                for step, sub, x in self.parts(path, shape, o, {p[len(path)] for p in wanted if len(p) > len(path)
                                                                and p[:len(path)] == path}, fail):
                    go(path + (step,), sub, x)
                if path in inside:
                    self.from_class(inside[path], o, fail)
                if shape[0] == "object" and shape[1] in self.changed:
                    self.once(o, fail)
            go((), shape, f.load("i64", items, k, 8))
        if wanted:
            self.loop(n, one)
        return arrays, place

    def shape_at(self, path):
        return shapes.Layout(self.layout).shape_at(path)

    # -- the inner lists, numbered by their address
    def numbered(self, name, most, fail):
        """An empty table of numbers for up to `most` objects: [how many, mask, entries, objects]."""
        f = self.f
        t = f.slot(32)
        size = f.var(I, "size")
        f.li(8, d=size)
        top, done = f.label(), f.label()
        f.place(top)
        f.br("ugt", f.shifti("shr", size, 1), most, done)
        f.shifti("shl", size, 1, d=size)
        f.jmp(top)
        f.place(done)
        entries = self.buffer(name + "_numbers", f.shifti("shl", size, 4), fail)
        f.call("memset", [entries, f.li(0), f.shifti("shl", size, 4)])
        f.store("i64", t, f.li(0))
        f.store("i64", t, f.alui("sub", size, 1), disp=8)
        f.store("i64", t, entries, disp=16)
        f.store("i64", t, self.buffer(name + "_objects", f.alui("add", f.shifti("shl", most, 3), 8), fail), disp=24)
        return t

    def row_number(self, key, o, fail):
        f = self.f
        self.exact_type(o, self.type_of(key[0]), fail)
        return f.call("bfa_glue_number", [self.pools[key]["numbers"], o], ret=I, local=True)

    def once(self, o, fail):
        """An object whose attributes the kernel changes must be in one place of the arguments only."""
        f = self.f
        before = f.load("i64", self.distinct)
        f.call("bfa_glue_number", [self.distinct, o], ret=I, local=True)
        f.br("eq", f.load("i64", self.distinct), before, fail)

    def rows(self, leaf, fail):
        """The arrays of a pool: where each row is, and all their numbers."""
        f = self.f
        box, ty = leaf["box"], leaf["type"]
        q = self.pools[box, ty]
        kind, size = KIND[ty]
        numbers = q["numbers"]
        count, objects = f.load("i64", numbers), f.load("i64", numbers, disp=24)
        places = self.buffer(leaf["names"][0], f.alui("add", f.shifti("shl", count, 4), 8), fail)
        total = f.var(I, "total")
        f.li(0, d=total)

        def length(k):
            o = f.load("i64", objects, k, 8)
            n = f.load("i64", o, disp=16) if box in ("list", "items") else f.call("PyObject_Size", [o], ret=I)
            f.bri("lt", n, 0, fail)
            at = f.shifti("shl", k, 1)
            f.store("i64", places, total, at, 8)
            f.store("i64", places, n, at, 8, 8)
            f.alu("add", total, n, d=total)
        self.loop(count, length)
        pool = self.buffer(leaf["names"][1], f.alui("add", f.alui("mul", total, size), 8), fail)

        def fill(k):
            o, at = f.load("i64", objects, k, 8), f.shifti("shl", k, 1)
            a, n = f.load("i64", places, at, 8), f.load("i64", places, at, 8, 8)
            p = f.alu("add", pool, f.alui("mul", a, size))
            if box in ("list", "items"):
                f.bri("ne", f.call("bfa_glue_" + ("floats" if ty == "f64" else "ints"), [self.items(o, box), p, n], ret=I, local=True),
                      0, fail)
            else:
                self.copied(o, box, p, n, size, False, fail)
        self.loop(count, fill)
        for name, p, n in ((leaf["names"][0], places, f.shifti("shl", count, 1)), (leaf["names"][1], pool, total)):
            self.args[name], self.args[name + "_len"] = p, n
        q.update(count=count, objects=objects, places=places, pool=pool)

    def copied(self, o, box, p, n, size, back, fail):
        """Copy an array's items to or from flat memory."""
        f = self.f
        view = f.alui("add", self.views, VIEW * self.viewed)
        self.most_views = max(self.most_views, self.viewed + 1)
        self.see(o, view, box, back, fail)
        there, bytes_ = f.load("i64", view), f.load("i64", view, disp=16)
        f.br("ne", bytes_, f.alui("mul", n, size), fail)
        f.call("memcpy", [there, p, bytes_] if back else [p, there, bytes_])
        f.call("PyBuffer_Release", [view])

    def aliases(self, fail):
        """The kernel works on copies: a list in two places of the arguments would not see the changes made through the
        other one."""
        f = self.f
        for a in range(len(self.seqs)):
            _, x, o, *_ = self.seqs[a]
            for _, y, p, *_ in self.seqs[a + 1:]:
                if x["box"] == y["box"] and (x["mut"] or y["mut"]):
                    f.br("eq", o, p, fail)
            for (box, ty), q in self.pools.items():
                if box == x["box"] and (x["mut"] or q["leaf"]["mut"]):
                    before = f.load("i64", q["numbers"])
                    f.br("ult", f.call("bfa_glue_number", [q["numbers"], o], ret=I, local=True), before, fail)
                    f.store("i64", q["numbers"], before)        # not one of the rows, whose arrays are done
        for a, (x, o, _) in enumerate(self.tables):
            for y, p, _ in self.tables[a + 1:]:
                if x["box"] == y["box"] == "list" and (x["mut"][0] or y["mut"][0]):
                    f.br("eq", o, p, fail)

    # -- putting it back
    def put_back(self, fail):
        f = self.f
        for path, leaf, o, p, n, view in self.seqs:
            if not leaf["mut"]:
                continue
            if view is None:
                f.bri("ne", f.call("bfa_glue_put_" + ("floats" if leaf["type"] == "f64" else "ints"), [o, p, n], ret=I, local=True), 0,
                      fail)
            else:
                f.call("memcpy", [f.load("i64", view), p, f.load("i64", view, disp=16)])
        for (box, ty), q in self.pools.items():
            if q["leaf"]["mut"]:
                def back(k, box=box, ty=ty, q=q):
                    o, at = f.load("i64", q["objects"], k, 8), f.shifti("shl", k, 1)
                    a, n = f.load("i64", q["places"], at, 8), f.load("i64", q["places"], at, 8, 8)
                    p = f.alu("add", q["pool"], f.alui("mul", a, KIND[ty][1]))
                    if box == "list":
                        f.bri("ne", f.call("bfa_glue_put_" + ("floats" if ty == "f64" else "ints"), [o, p, n], ret=I, local=True), 0,
                              fail)
                    else:
                        self.copied(o, box, p, n, KIND[ty][1], True, fail)
                self.loop(q["count"], back)
        for path, leaf, slot, old in self.cells:
            same = f.label()
            f.br("eq", f.load("i64", slot), f.load("i64", old), same)
            v = f.load("f64" if leaf["type"] == "f64" else "i64", slot)
            self.set_attribute(self.objects[path[:-1]], path[-1][1:], v, leaf["type"], fail)
            f.place(same)
        for leaf, o, n, arrays, place in self.filled:
            if not any(leaf["mut"]):
                continue
            items = self.items(o, leaf["box"])
            strides = {is_f: sum(1 for x in place.values() if x[0] == is_f) for is_f in (False, True)}
            for path, (is_f, j, ty) in place.items():
                if not leaf["mut"][is_f]:
                    continue
                if isinstance(ty, list):
                    self.put_rows(o, n, arrays[False], strides[False], j, self.pools[tuple(ty)], items)
                elif isinstance(path[-1] if path else None, str):
                    def back(k, path=path, is_f=is_f, j=j, ty=ty):
                        x, shape = f.load("i64", items, k, 8), self.shape_at(leaf["at"])[1]
                        for depth, step in enumerate(path[:-1]):
                            (_, shape, x), = self.parts(path[:depth], shape, x, {step}, fail)
                        kind = "f64" if is_f else "i64"
                        v = f.load(kind, arrays[is_f], f.alui("mul", k, strides[is_f]), 8, 8 * j)
                        o = self.attribute(x, path[-1][1:], fail)
                        same = f.label()
                        w = self.number(o, ty, fail)
                        if is_f:
                            f.br("eq", f.fbits(v), f.fbits(w), same)
                        else:
                            f.br("eq", v, w, same)
                        self.set_attribute(x, path[-1][1:], v, ty, fail)
                        f.place(same)
                    self.loop(n, back)

    def set_attribute(self, o, name, v, ty, fail):
        f = self.f
        new = self.boxed(v, ty, fail)
        r = self.int32(f.call("PyObject_SetAttr", [o, self.ref(self.where["names"][name]), new], ret=I))
        f.call("Py_DecRef", [new])
        f.bri("ne", r, 0, fail)

    def put_rows(self, o, n, ints, stride, j, q, items):
        """The items of a list of lists that are others now. All get their new reference before any loses its old one."""
        f = self.f

        def new(k):
            r = f.load("i64", ints, f.alui("mul", k, stride), 8, 8 * j)
            return f.load("i64", q["objects"], r, 8)
        self.loop(n, lambda k: f.call("Py_IncRef", [new(k)]))
        self.loop(n, lambda k: f.call("PyList_SetItem", [o, k, new(k)]))

    # -- the functions
    def gen_call(self):
        self.gen_helpers()
        f = self.f = self.m.func("bfa_glue_call", [I, I, I, I], ret=I)
        _self, args, nargs, kwnames = f.params
        fb, fail, error, out = f.label(), f.label(), f.label(), f.label()
        self.bump("calls")
        busy = self.data("busy")
        f.bri("ne", f.load("i64", busy), 0, fb)
        f.bri("ne", f.call("bfa_glue_check", [], ret=I, local=True), 0, fb)
        argv = self.arguments(args, nargs, kwnames, fb)
        f.store("i64", busy, f.li(1))
        self.ovf = f.slot(8)
        # `own`: new references; `views`: buffers of arrays. Both are given back at the end, however it comes.
        self.owns = f.slot(8)           # its size is set below
        self.views = f.slot(8)
        self.owned = self.viewed = self.most_views = 0
        zero = len(f.code)
        self.args, self.cells, self.seqs, self.tables, self.filled, self.objects, self.pools = {}, [], [], [], [], {}, {}
        self.at = {tuple(x["at"]): x for x in self.leaves if "at" in x}
        self.changed = self.changed_classes()
        params = self.layout["params"]
        for place, shape in self.layout["shapes"].items():
            if any(p[0] == place for p in self.at):
                if place in params:
                    o = f.load("i64", argv, disp=8 * params.index(place))
                else:
                    k = self.where["places"][place]
                    o = f.call("PyDict_GetItem", [self.ref(k), self.ref(k + 1)], ret=I)
                    f.bri("eq", o, 0, fail)
                self.visit((place,), shape, o, fail)
        self.distinct = None
        if self.changed:
            most = f.li(len(self.objects))
            for leaf, _, n in self.tables:
                most = f.alu("add", most, f.alui("mul", n, self.count_changed(self.shape_at(leaf["at"])[1])))
            self.distinct = self.numbered("changed", most, fail)
            for path, o in self.objects.items():
                shape = self.shape_at(path)
                if shape[0] == "object" and shape[1] in self.changed:
                    self.once(o, fail)
        for leaf in self.leaves:
            if leaf["is"] == "rows":
                most = f.li(1)
                for t, _, n in self.tables:
                    cols = sum(1 for _, ty in t["cols"] if ty == [leaf["box"], leaf["type"]])
                    if cols:
                        most = f.alu("add", most, f.alui("mul", n, cols))
                self.pools[leaf["box"], leaf["type"]] = {"leaf": leaf, "numbers": self.numbered(leaf["names"][0], most, fail)}
        for leaf, o, n in self.tables:
            self.filled.append((leaf, o, n, *self.table(leaf, o, n, fail)))
        for q in self.pools.values():
            self.rows(q["leaf"], fail)
        self.aliases(fail)
        for x in self.leaves:
            if x["is"] == "ret":
                self.args[x["names"][0]], self.args[x["names"][0] + "_len"] = f.slot(8 * x["count"]), f.li(x["count"])
        if self.c["returns"] != "void":
            self.args["out"] = f.slot(8)
            f.store("i64", self.args["out"], f.li(0))
        kargs = flat_args(self.layout, self.c["returns"] != "void")
        st = f.call(self.c["symbol"], self.passed(kargs), ret=I)
        f.bri("ne", f.alui("and", st, 0xFFFFFFFF), 0, fail)
        self.put_back(error)
        result = f.var(I, "result")
        f.mov(result, self.result(error))
        f.place(out)
        self.release()
        f.ret(result)
        f.place(error)
        f.li(0, d=result)
        f.jmp(out)
        f.place(fail)
        f.call("PyErr_Clear")
        self.release()
        f.place(fb)
        self.bump("fallbacks")
        orig = f.load("i64", self.data("original"))
        unbound = f.label()
        f.bri("eq", orig, 0, unbound)
        f.ret(f.call("PyObject_Vectorcall", [orig, args, nargs, kwnames], ret=I))
        f.place(unbound)
        self.raise_("PyExc_RuntimeError", "BFA kernel not bound")
        # now their sizes are known
        owns, views = self.owned, max(self.most_views, self.viewed)
        f.slots[self.owns.n] = (8 * max(owns, 1), 8)
        f.slots[self.views.n] = (VIEW * max(views, 1), 8)
        for k, ins in enumerate(f.code):
            if ins[0] == "owned":
                f.code[k:k + 1] = self.releases(owns, views)
                break
        for k, ins in enumerate(f.code):
            if ins[0] == "owned":
                f.code[k:k + 1] = self.releases(owns, views)
                break
        f.code[zero:zero] = self.recorded(lambda: self.clear(owns, views))
        self.m.zeros("buffers", 16 * max(1, len(self.slots)))
        self.gen_rest()

    def recorded(self, make):
        """The instructions that `make` writes."""
        code, self.f.code = self.f.code, []
        make()
        code, self.f.code = self.f.code, code
        return code

    def clear(self, owns, views):
        f = self.f
        zero = f.li(0)
        for k in range(owns):
            f.store("i64", self.owns, zero, disp=8 * k)
        for k in range(views):
            f.store("i64", self.views, zero, disp=VIEW * k + 8)     # its `obj`

    def release(self):
        self.f.emit("owned")

    def releases(self, owns, views):
        def make():
            f = self.f
            for k in range(views):
                f.call("PyBuffer_Release", [f.alui("add", self.views, VIEW * k)])
            for k in range(owns):
                f.call("Py_DecRef", [f.load("i64", self.owns, disp=8 * k)])
            small = f.label()
            f.bri("eq", f.load("i64", self.data("big")), 0, small)
            f.call("bfa_glue_rest", local=True)
            f.place(small)
            f.store("i64", self.data("busy"), f.li(0))
        return self.recorded(make)

    def changed_classes(self):
        """The classes of objects that the kernel sets attributes of."""
        out = set()
        for x in self.leaves:
            if x["is"] == "cell":
                out.add(self.shape_at(x["at"][:-1])[1])
            elif x["is"] == "table":
                for sub, ty in x["cols"]:
                    if not isinstance(ty, list) and x["mut"][ty == "f64"] and sub and isinstance(sub[-1], str):
                        s = self.shape_at(x["at"])[1]
                        for p in sub[:-1]:
                            s = s[1][p] if type(p) is int else s[2][p[1:]]
                        out.add(s[1])
        return out

    def count_changed(self, shape):
        """How many objects of such a class an item of a table has."""
        if not isinstance(shape, list):
            return 0
        if shape[0] == "tuple":
            return sum(map(self.count_changed, shape[1]))
        if shape[0] == "object":
            return (shape[1] in self.changed) + sum(map(self.count_changed, shape[2].values()))
        return 0

    def arguments(self, args, nargs, kwnames, fb):
        """The arguments by position, with keywords and defaults put in place."""
        f = self.f
        params = self.layout["params"]
        n = len(params)
        plain, ready = f.label(), f.label()
        argv = f.var(I, "argv")
        f.mov(argv, args)
        f.bri("ne", kwnames, 0, plain)
        f.bri("eq", nargs, n, ready)
        f.place(plain)
        slots = f.slot(8 * max(n, 1))
        f.bri("ugt", nargs, n, fb)
        for k in range(n):
            missing, have = f.label(), f.label()
            f.bri("ule", nargs, k, missing)
            f.store("i64", slots, f.load("i64", args, disp=8 * k), disp=8 * k)
            f.jmp(have)
            f.place(missing)
            f.store("i64", slots, f.li(0), disp=8 * k)
            f.place(have)
        no_names = f.label()
        f.bri("eq", kwnames, 0, no_names)
        names = self.items(kwnames, "items")

        def keyword(k):
            name, value = f.load("i64", names, k, 8), f.load("i64", args, f.alu("add", nargs, k), 8)
            done = f.label()
            for j, p in enumerate(params):
                other = f.label()
                f.br("ne", name, self.ref(self.where["names"][p]), other)
                f.bri("ne", f.load("i64", slots, disp=8 * j), 0, fb)
                f.store("i64", slots, value, disp=8 * j)
                f.jmp(done)
                f.place(other)
            f.jmp(fb)
            f.place(done)
        self.loop(f.load("i64", kwnames, disp=16), keyword)
        f.place(no_names)
        orig = f.load("i64", self.data("original"))
        f.bri("eq", orig, 0, fb)
        full = f.label()
        for k in range(n):
            f.bri("eq", f.load("i64", slots, disp=8 * k), 0, full)
        done = f.label()
        f.jmp(done)
        f.place(full)
        defaults = f.call("PyFunction_GetDefaults", [orig], ret=I)
        f.bri("eq", defaults, 0, fb)
        have, items = f.load("i64", defaults, disp=16), self.items(defaults, "items")
        for k in range(n):
            given = f.label()
            f.bri("ne", f.load("i64", slots, disp=8 * k), 0, given)
            j = f.alui("sub", have, n - k)              # the last parameters have the defaults
            f.bri("lt", j, 0, fb)
            f.store("i64", slots, f.load("i64", items, j, 8), disp=8 * k)
            f.place(given)
        f.place(done)
        f.mov(argv, slots)
        f.place(ready)
        return argv

    def passed(self, kargs):
        """The kernel's arguments: in registers, or in a block."""
        f = self.f
        if not in_block(kargs):
            return [self.args[name] for _, name in kargs]
        block = f.slot(8 * len(kargs))
        for k, (cls, name) in enumerate(kargs):
            f.store("f64" if cls == F else "i64", block, self.args[name], disp=8 * k)
        return [block]

    def result(self, fail):
        f = self.f
        ret = self.c["returns"]
        if ret != "void":
            v = f.load({"f64": "f64", "bool": "u8"}.get(ret, "i64"), self.args["out"])
            return self.boxed(v, ret, fail)
        shape = self.layout["ret"]
        if not shape:
            return self.none()
        at = {"f64": 0, "bigint": 0}
        names = {x["type"]: x["names"][0] for x in self.leaves if x["is"] == "ret"}

        def make(s, fail):
            if s == "none":
                return self.none()
            if isinstance(s, str):
                ty = shapes.SCALARS[s]
                flat = "f64" if ty == "f64" else "bigint"
                v = f.load("f64" if ty == "f64" else "i64", self.args[names[flat]], disp=8 * at[flat])
                at[flat] += 1
                return self.boxed(v, ty, fail)
            t = f.call("PyTuple_New", [f.li(len(s[1]))], ret=I)
            f.bri("eq", t, 0, fail)
            drop, done = f.label(), f.label()
            for k, x in enumerate(s[1]):
                f.call("PyTuple_SetItem", [t, f.li(k), make(x, drop)])
            f.jmp(done)
            f.place(drop)
            f.call("Py_DecRef", [t])
            f.jmp(fail)
            f.place(done)
            return t
        return make(shape, fail)

    def gen_helpers(self):
        """Functions that `call` uses more than once."""
        m = self.m
        # grow(slot, size): the address of an array of at least `size` bytes, or 0
        f = self.f = m.func("bfa_glue_grow", [I, I], ret=I)
        slot, size = f.params
        more, no = f.label(), f.label()
        f.br("ugt", size, f.load("i64", slot, disp=8), more)
        f.ret(f.load("i64", slot))
        f.place(more)
        f.call("PyMem_Free", [f.load("i64", slot)])
        f.store("i64", slot, f.li(0))
        f.store("i64", slot, f.li(0), disp=8)
        size = f.alui("add", size, 64)
        p = f.call("PyMem_Malloc", [size], ret=I)
        f.bri("eq", p, 0, no)
        f.store("i64", slot, p)
        f.store("i64", slot, size, disp=8)
        small = f.label()
        f.bri("le", size, KEEP, small)
        f.store("i64", self.data("big"), f.li(1))
        f.place(small)
        f.ret(p)
        f.place(no)
        f.ret(f.li(0))
        for ty, name in (("f64", "floats"), ("bigint", "ints")):
            # floats(items, to, n): the numbers of n objects; 1 if one is something else
            f = self.f = m.func("bfa_glue_" + name, [I, I, I], ret=I)
            items, to, n = f.params
            bad = f.label()
            self.ovf = f.slot(8)
            self.loop(n, lambda k: f.store("f64" if ty == "f64" else "i64", to, self.number(f.load("i64", items, k, 8), ty, bad), k, 8))
            f.ret(f.li(0))
            f.place(bad)
            f.ret(f.li(1))
            # put_floats(list, from, n): the items that are others now
            f = self.f = m.func("bfa_glue_put_" + name, [I, I, I], ret=I)
            lst, there, n = f.params
            bad = f.label()
            self.ovf = f.slot(8)

            def put(k):
                same = f.label()
                o = f.load("i64", f.load("i64", lst, disp=24), k, 8)
                bits = f.load("i64", there, k, 8)
                f.br("eq", bits, f.load("i64", o, disp=16) if ty == "f64" else self.as_int64(o, self.ovf, bad), same)
                v = self.boxed(f.load("f64" if ty == "f64" else "i64", there, k, 8), ty, bad)
                f.call("PyList_SetItem", [lst, k, v])
                f.place(same)
            self.loop(n, put)
            f.ret(f.li(0))
            f.place(bad)
            f.ret(f.li(1))
        # number(table, object): the object's number, a new one if it has none
        f = self.f = m.func("bfa_glue_number", [I, I], ret=I)
        t, o = f.params
        mask, entries = f.load("i64", t, disp=8), f.load("i64", t, disp=16)
        k = f.var(I, "k")
        f.alu("and", f.alu("xor", f.shifti("shr", o, 4), f.shifti("shr", o, 11)), mask, d=k)
        top, new, found = f.label(), f.label(), f.label()
        f.place(top)
        e = f.alu("add", entries, f.shifti("shl", k, 4))
        x = f.load("i64", e)
        f.br("eq", x, o, found)
        f.bri("eq", x, 0, new)
        f.alu("and", f.alui("add", k, 1), mask, d=k)
        f.jmp(top)
        f.place(found)
        f.ret(f.load("i64", e, disp=8))
        f.place(new)
        n = f.load("i64", t)
        f.store("i64", e, o)
        f.store("i64", e, n, disp=8)
        f.store("i64", f.load("i64", t, disp=24), o, n, 8)
        f.store("i64", t, f.alui("add", n, 1))
        f.ret(n)
        self.gen_check()

    def gen_rest(self):
        """rest(): give large arrays back to the system."""
        f = self.f = self.m.func("bfa_glue_rest", [])
        for k in range(len(self.slots)):
            slot, small = f.alui("add", self.data("buffers"), 16 * k), f.label()
            f.bri("le", f.load("i64", slot, disp=8), KEEP, small)
            f.call("PyMem_Free", [f.load("i64", slot)])
            f.store("i64", slot, f.li(0))
            f.store("i64", slot, f.li(0), disp=8)
            f.place(small)
        f.store("i64", self.data("big"), f.li(0))
        f.ret()

    def gen_check(self):
        """check(): 0 if everything the kernel builds on is still as it was, asking `prepare` first if need be."""
        links, where = self.links, self.where
        f = self.f = self.m.func("bfa_glue_check", [], ret=I)
        again, no = f.label(), f.label()
        refs = self.data("refs")
        f.bri("eq", f.load("i64", self.data("ready")), 0, again)
        top = f.label()
        f.place(top)
        if links["names"]:
            at = f.alui("add", refs, 8 * where["guards"])

            def same(k):
                p = f.alu("add", at, f.alui("mul", k, 24))
                f.br("ne", f.call("PyDict_GetItem", [f.load("i64", p), f.load("i64", p, disp=8)], ret=I),
                     f.load("i64", p, disp=16), again)
            self.loop(f.li(len(links["names"])), same)
        for k in range(len(links["functions"])):
            at = where["functions"] + 4 * k
            fn = self.ref(at)
            for j, get in enumerate(("PyFunction_GetCode", "PyFunction_GetDefaults", "PyFunction_GetKwDefaults")):
                f.br("ne", f.call(get, [fn], ret=I), self.ref(at + 1 + j), again)
        for k in range(len(links["classes"])):
            f.br("ne", f.load("u32", self.ref(where["classes"] + k), disp=TAG), f.load("i64", self.data("tags"), disp=8 * k), again)
        f.ret(f.li(0))
        f.place(again)
        tries = f.load("i64", self.data("tries"))
        f.store("i64", self.data("ready"), f.li(0))
        f.bri("uge", tries, MAX_TRIES, no)
        f.store("i64", self.data("tries"), f.alui("add", tries, 1))
        prepare = f.load("i64", self.data("prepare"))
        f.bri("eq", prepare, 0, no)
        f.store("i64", self.data("busy"), f.li(1))      # it runs Python code, which may call this function
        t = f.call("PyObject_CallObject", [prepare, f.li(0)], ret=I)
        f.store("i64", self.data("busy"), f.li(0))
        got, drop = f.label(), f.label()
        f.bri("ne", t, 0, got)
        f.call("PyErr_Clear")
        f.jmp(no)
        f.place(got)
        f.br("ne", f.load("i64", t, disp=8), self.ext_obj("PyTuple_Type"), drop)
        f.bri("ne", f.load("i64", t, disp=16), where["count"], drop)
        items, missing = self.items(t, "items"), self.ext_obj("_Py_NotImplementedStruct")

        def take(k):
            v, some = f.var(I, "v"), f.label()
            f.load("i64", items, k, 8, d=v)
            f.br("ne", v, missing, some)                # stands for: there is none
            f.li(0, d=v)
            f.place(some)
            f.store("i64", refs, v, k, 8)
        self.loop(f.li(where["count"]), take)
        for k in range(len(links["classes"])):
            tag = f.load("u32", self.ref(where["classes"] + k), disp=TAG)
            f.bri("eq", tag, 0, drop)
            f.store("i64", self.data("tags"), tag, disp=8 * k)
        old = f.load("i64", self.data("held"))
        f.store("i64", self.data("held"), t)
        f.call("Py_DecRef", [old])
        f.store("i64", self.data("ready"), f.li(1))
        f.jmp(top)
        f.place(drop)
        f.call("Py_DecRef", [t])
        f.place(no)
        f.ret(f.li(1))

    def gen_bind(self):
        """bind(original, module_globals, prepare)"""
        f = self.f = self.m.func("bfa_glue_bind", [I, I, I], ret=I)
        _self, args, nargs = f.params
        bad, free = f.label(), f.label()
        f.bri("ne", nargs, 3, bad)
        orig, g, prepare = (f.load("i64", args, disp=8 * k) for k in range(3))
        self.exact_type(orig, self.ext_obj("PyFunction_Type"), bad)
        self.exact_type(g, self.ext_obj("PyDict_Type"), bad)
        bound = f.load("i64", self.data("globals"))
        f.bri("eq", bound, 0, free)
        f.br("eq", bound, g, free)
        self.raise_("PyExc_RuntimeError", "another copy of this module has the kernel")
        f.place(free)
        f.store("i64", self.data("ready"), f.li(0))
        f.store("i64", self.data("tries"), f.li(0))
        f.ret(self.installed(orig, g, [("original", 0, orig), ("globals", 0, g), ("prepare", 0, prepare)]))
        f.place(bad)
        self.raise_("PyExc_TypeError", "bind(original, module_globals, prepare): expected a function, a dict and a function")

    def more_methods(self):
        self.gen_tag()
        return [("tag", "bfa_glue_tag", METH_O, "tag(cls) -> int")]

    def gen_tag(self):
        """tag(cls): its version tag, for `prepare` to see that it is one."""
        f = self.f = self.m.func("bfa_glue_tag", [I, I], ret=I)
        f.ret(f.call("PyLong_FromUnsignedLongLong", [f.load("u32", f.params[1], disp=TAG)], ret=I))

    def probe(self, bad):
        """Where a tuple has its items: since 3.14 there is something before them."""
        f = self.f
        t = f.call("PyTuple_New", [f.li(1)], ret=I)
        f.bri("eq", t, 0, bad)
        f.call("PyTuple_SetItem", [t, f.li(0), self.none()])
        at, found = f.var(I, "at"), f.label()
        f.li(24, d=at)
        f.br("eq", f.load("i64", t, disp=24), self.ext_obj("_Py_NoneStruct"), found)
        f.li(32, d=at)
        f.br("eq", f.load("i64", t, disp=32), self.ext_obj("_Py_NoneStruct"), found)
        f.li(0, d=at)
        f.place(found)
        f.store("i64", self.data("tuple_items"), at)
        f.call("Py_DecRef", [t])
        f.bri("eq", at, 0, bad)


def links_at(links):
    """Where `prepare` puts each object in its answer: see port/__init__.py. {kind: position or {what: position}}, and the
    count of them all."""
    out, k = {}, 0
    out["guards"] = k
    k += 3 * len(links["names"])            # (a module's globals, a name, what it means or none)
    out["functions"] = k
    k += 4 * len(links["functions"])        # (function, its code, its defaults and those of its keywords, or none)
    out["classes"] = k
    out["class"] = {c["ref"]: j for j, c in enumerate(links["classes"])}
    k += len(links["classes"])
    out["things"] = {ref: k + j for j, (ref, _) in enumerate(links["things"])}  # functions and classes among the arguments
    k += len(links["things"])
    out["inherited"] = {tuple(x): k + j for j, x in enumerate(links["inherited"])}      # (class, attribute)
    k += len(links["inherited"])
    out["names"] = {n: k + j for j, n in enumerate(links["strings"])}           # attributes and parameters
    k += len(links["strings"])
    out["places"] = {p: k + 2 * j for j, p in enumerate(links["places"])}       # (a module's globals, a name) read as data
    k += 2 * len(links["places"])
    out["array"] = k                        # array.array
    out["count"] = k + 1
    return out


def generate(contract, ext_name, target):
    if contract.get("equal_len"):
        raise Unsupported("equal_len is not supported for these arguments")
    return LayoutGlue(contract, ext_name, target).write()
