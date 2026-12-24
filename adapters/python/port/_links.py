"""What a kernel takes for granted besides its arguments, found again in the running program.

A kernel may have other functions of the project built in, the methods of a class, numbers that global names stood for.
kernels.json says what (`links`), each with the text or the value the kernel was verified with. The glue asks for the live
objects at the function's first call, and again whenever one of them is not what it was; in between it only compares
pointers. If anything is different from what was verified, the answer is None, and the original function runs.
"""

import builtins
import sys

from . import genuine, originals, unedited


class Changed(Exception):
    pass


def finder(links, g, ext, original):
    """The function that the glue calls. Its answer is one flat tuple, in the order of `links_at` in the glue's generator;
    NotImplemented stands for "nothing"."""
    module, functions = links["module"], links["functions"]

    def globals_of(name):
        if name == module:
            return g            # which may be the script that was started, `__main__`
        return sys.modules[name].__dict__

    def at(ref):
        """The object with the name "module:Qualified.Name"."""
        name, _, path = ref.partition(":")
        if not path:
            return sys.modules[name]
        first, *rest = path.split(".")
        x = globals_of(name)[first]
        for a in rest:
            x = getattr(x, a)
        return x

    def named(x):
        """The name that a class or function has for itself, whatever else it is known by."""
        home = getattr(x, "__module__", None) or "builtins"
        return f"{module if home == g['__name__'] else home}:{x.__qualname__}"

    def looked_up(cls, name):
        for c in cls.__mro__:
            if name in c.__dict__:
                return c.__dict__[name]
        return None

    def find():
        live = [None] * (len(functions) + 1)
        live[0] = original
        guards, classes = [], []        # (a namespace, a name, what it means there or NotImplemented); classes

        def check(x, what):
            """x, if it is what the kernel was verified with."""
            kind = what[0]
            if kind == "function":
                k = what[1]
                own = originals.get(x, x)       # it may have a kernel itself
                if live[k] is None:
                    f = functions[k - 1]
                    if not unedited(own, f["text"], f["owner"], f["imports"]) or own.__globals__ is not globals_of(f["module"]) \
                            or own.__builtins__ is not builtins.__dict__:
                        raise Changed(f["name"])
                    given, words = own.__defaults__ or (), own.__kwdefaults__ or {}
                    if len(given) != len(f["defaults"]) or words.keys() != f["keywords"].keys():
                        raise Changed(f["name"])
                    live[k] = own
                    for y, w in zip(given, f["defaults"]):
                        check(y, w)
                    for name, w in f["keywords"].items():
                        guards.extend((words, sys.intern(name), check(words[name], w)))
                same = live[k] is own
            elif kind == "ref":
                same = x is at(what[1]) and named(x) == what[1]
            elif kind == "own":
                same = genuine(x, what[1], what[2])
            elif kind == "module":
                same = type(x) is type(sys) and x is sys.modules[what[1]]
            elif kind == "class":       # what it is made of decides `isinstance`
                bases = x.__mro__
                same = x is at(what[1]) and named(type(x)) == what[2] and len(bases) == len(what[3]) \
                    and all(named(c) == ref and (not there or c is at(ref)) for c, (ref, there) in zip(bases, what[3]))
            elif kind == "a":
                same = type(x) is at(what[1]) if what[1].partition(":")[0] != "builtins" else type(x).__name__ == what[1][9:]
            elif kind == "none":
                same = x is None
            elif kind == "tuple":
                same = type(x) is tuple and len(x) == len(what[1])
                for y, w in zip(x, what[1]) if same else ():
                    check(y, w)
            elif kind in ("staticmethod", "classmethod"):
                same = type(x).__name__ == kind
                check(x.__func__, what[1])
            elif kind == "property":
                same = type(x) is property
                check(x.fget, what[1])
            else:       # a number, a truth value, a text
                same = type(x).__name__ == kind and (x.hex() if kind == "float" else str(x) if kind == "int" else x) == what[1]
            if not same:
                raise Changed(what)
            return x

        if original.__builtins__ is not builtins.__dict__:
            raise Changed("the builtins")
        for n in links["names"]:
            space, name = globals_of(n["module"]), sys.intern(n["name"])
            if n["builtin"]:
                if name in space:
                    raise Changed(name)
                guards.extend((space, name, NotImplemented))
                space = builtins.__dict__
            guards.extend((space, name, check(space[name], n["is"])))
        for c in links["classes"]:
            cls = check(at(c["ref"]), c["is"])
            plain = type if issubclass(cls, type) else object
            if cls.__getattribute__ is not plain.__getattribute__ or cls.__setattr__ is not plain.__setattr__ \
                    or looked_up(cls, "__getattr__") is not None:
                raise Changed(c["ref"])
            for name, what in c["attributes"].items():
                there = [x.__dict__[name] for x in cls.__mro__ if name in x.__dict__]
                if what is None and there or what is not None and not there:
                    raise Changed(name)
                if there:
                    check(there[0], what)
            classes.append(versioned(cls, ext))
        things = [check(at(ref), what) for ref, what in links["things"]]
        inherited = []
        for ref, name in links["inherited"]:
            x = looked_up(at(ref), name)
            inherited.append(x.__func__ if type(x) in (staticmethod, classmethod) else x)
        if None in live:
            raise Changed("a function that nothing refers to")
        out = guards
        for fn in live[1:]:
            words = fn.__kwdefaults__
            out += [fn, fn.__code__, NotImplemented if fn.__defaults__ is None else fn.__defaults__,
                    NotImplemented if words is None else words]
        out += classes + things + inherited + [sys.intern(s) for s in links["strings"]]
        for place in links["places"]:
            name, _, word = place[1:].partition(":")
            out += [globals_of(name), sys.intern(word)]
        out.append(sys.modules["array"].array if "array" in sys.modules else NotImplemented)
        return tuple(out)

    def prepare():
        try:
            return find()
        except (Changed, LookupError, AttributeError, TypeError, ValueError, SyntaxError):
            return None
    return prepare


def versioned(cls, ext):
    """`cls`, if the glue sees in its version whether it changed: CPython gives a class a new one with every change, and a
    lookup gives it one if it has none. That is where the glue reads it only if a class of ours shows it."""
    if not ext.tag(cls):
        cls.__init__            # a lookup
        if not ext.tag(cls):
            raise Changed("a class without a version")
    if "tag" not in _seen:
        class Probe:
            x = 1
        first = Probe().x, ext.tag(Probe)
        again = Probe().x, ext.tag(Probe)
        Probe.x = 2
        second = Probe().x, ext.tag(Probe)
        _seen["tag"] = first[1] != 0 and first == again and second[1] != 0 and second[1] != first[1] \
            and first[0] == 1 and second[0] == 2
    if not _seen["tag"]:
        raise Changed("classes without versions")
    return cls


_seen = {}
