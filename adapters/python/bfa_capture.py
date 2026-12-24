"""Record the calls of some functions while a workload runs: a sample of them as replay arguments, and what they looked like.

Recording costs little however often a function is called. Which calls are kept is decided before they are encoded, and the
arguments of the first calls are looked at closely, later ones ever more rarely.

Functions of the script that is started do not exist before it runs, and its code uses them at once. There the script's
syntax tree gets one statement after each such definition, which puts the recording function in its place.
"""

import ast
import builtins
import functools
import hashlib
import importlib.util
import json
import math
import re
import sys
import time
import types

import bfa_analysis
import bfa_replay
import bfa_shapes as shapes

ROOM = 1 << 19          # elements of all the calls that are kept
CLOSE = 64              # calls that are looked at one by one
PATIENCE = 0.5          # seconds for that
VARARGS = 0x04 | 0x08   # CO_VARARGS, CO_VARKEYWORDS


class Recorder:
    """The calls of one function: `limit` of them, each as likely as any other."""

    def __init__(self, fn, limit, max_elems, rng, names):
        self.fn, self.limit, self.max_elems, self.rng, self.names = fn, limit, max_elems, rng, names
        code = fn.__code__
        self.params = code.co_varnames[:code.co_argcount]
        self.fixed = not code.co_flags & VARARGS and not code.co_kwonlyargcount
        self.untyped = [name for _, name in bfa_analysis.untyped(fn)] if self.fixed else []
        # A default that a call can change is an argument like the others.
        self.state = self.fixed and bool(bfa_replay.Survey(list(fn.__defaults__ or ())).number)
        self.samples, self.sizes = [], []
        self.skipped = self.failures = 0
        self.until = self.pause = 0     # the calls before the next one to look at, and how many of them are still to come
        self.look = 0 if self.untyped else math.inf
        self.sample = 0 if limit else math.inf
        self.looked = 0.0
        self.distinct = set()
        self.seen = {name: {} for name in self.untyped}

    @property
    def calls(self):
        return self.until - self.pause

    def wrapper(self, orig):
        """`orig`, the function or another copy of it, with its calls recorded."""
        @functools.wraps(orig)
        def recorded(*a, **kw):
            if self.pause:
                self.pause -= 1
            else:
                self.record(a, kw)
            return orig(*a, **kw)
        return recorded

    def record(self, a, kw):
        n = self.until                  # calls before this one
        try:
            if n >= self.look:
                self.observe(n, a, kw)
            if n >= self.sample:
                self.keep(n, a, kw)
        except Exception:  # noqa: BLE001 - the program has to go on
            self.skipped += 1
            self.look, self.sample = max(self.look, n + 1), max(self.sample, n + 1)
        self.until = min(self.look, self.sample, n + (1 << 30))
        self.pause = self.until - n - 1

    def observe(self, n, a, kw):
        self.look = n + 1 if n < CLOSE and self.looked < PATIENCE else n + 1 + n // (16 if self.looked < PATIENCE else 2)
        t = time.perf_counter()
        env = shapes.bind(self.fn, a, kw) or {}
        for name in self.untyped if env else ():
            s = shapes.observe(env[name], self.names)
            self.seen[name].setdefault(shapes.dumps(s), [s, 0])[1] += 1
        self.looked += time.perf_counter() - t

    def keep(self, n, a, kw):
        e = self.encoded(a, kw)
        if e is None:
            self.skipped += 1
            self.failures += 1
            self.sample = n + 1 + (n // 16 if self.failures >= CLOSE else 0)
            return
        self.failures = 0
        code, size = e
        self.distinct.add(hashlib.sha1(json.dumps(code, sort_keys=True).encode()).digest())
        if len(self.samples) < self.limit:
            self.samples.append(code)
            self.sizes.append(size)
        else:
            k = self.rng.randrange(self.limit)
            self.samples[k], self.sizes[k] = code, size
        while len(self.samples) > 4 and sum(self.sizes) > ROOM:
            j = self.rng.randrange(len(self.samples))
            del self.samples[j], self.sizes[j]
            self.limit = len(self.samples)
        # The call after t others takes the place of one of `limit` kept ones with the chance limit / (t + 1). This is how many
        # calls go by until one does.
        full = len(self.samples) == self.limit
        self.sample = n + 1 + (int((n + 1) * ((1.0 - self.rng.random()) ** (-1 / self.limit) - 1)) if full else 0)

    def encoded(self, a, kw):
        """(the arguments by position, encoded; their size), or None if they cannot be replayed."""
        choices = [list(a)] if not kw else []
        env = shapes.bind(self.fn, a, kw) if self.fixed else None
        if env:
            given = max([len(a)] + [self.params.index(k) + 1 for k in kw])
            choices = [[env[p] for p in self.params[:given]]]
            if self.state:
                choices.insert(0, [env[p] for p in self.params])
        for args in choices:
            size = 0
            for x in args:
                size += bfa_replay.size_of(x, self.max_elems + 1)
            if size > self.max_elems:
                continue
            try:
                e = bfa_replay.Encoder(args, self.names).all()
            except (TypeError, RecursionError):
                continue
            if bfa_replay.replayable(e):
                return e, size
        return None

    def types(self, known=None):
        """What a kernel should take for the parameters without a usable hint: `hint_of` their most common shape. `known`:
        what earlier workloads said."""
        out = {}
        for name, seen in self.seen.items():
            counted = [tuple(c) for c in seen.values()]
            if name in (known or {}):
                s = bfa_analysis.shape_of(known[name])
                best = shapes.common(counted) if counted else None
                joined = shapes.join(s, best)
                out[name] = known[name] if best is None or shapes.spoiled(joined) > shapes.spoiled(s) \
                    else bfa_analysis.hint_of(joined)
            elif counted:
                out[name] = bfa_analysis.hint_of(shapes.common(counted))
        return out


def replace(owner, attr, make):
    """Put `make(the function)` where it stands; returns what stood there."""
    kept = vars(owner)[attr]
    fn = kept.__func__ if isinstance(kept, staticmethod) else kept
    if not isinstance(fn, types.FunctionType):
        raise ValueError(f"a {type(kept).__name__} can't be replayed")
    setattr(owner, attr, staticmethod(make(fn)) if isinstance(kept, staticmethod) else make(fn))
    return kept


# --------------------------------------------------- the script that is started
GUARD = re.compile(r"""if\s*\(?\s*__name__\s*==\s*(["'])__main__\1\s*\)?\s*:""")      # as in port.rs, which puts a port's hook above it


@functools.lru_cache(maxsize=None)
def has_guard(path):
    """Whether a script tells being started from being imported."""
    with open(path, encoding="utf-8", errors="replace") as fh:
        return any(map(GUARD.match, fh))


def _with_calls(stmts, wanted):
    """The statements of a module, with `_bfa_defined("f")` after the definition of every wanted `f`."""
    out = []
    for s in stmts:
        out.append(s)
        if isinstance(s, (ast.FunctionDef, ast.ClassDef)):
            if s.name in wanted:
                call = ast.Expr(ast.Call(ast.Name("_bfa_defined", ast.Load()), [ast.Constant(s.name)], []))
                for n in ast.walk(call):
                    ast.copy_location(n, s)
                out.append(call)
            continue
        for field in ("body", "orelse", "finalbody"):
            if isinstance(getattr(s, field, None), list):
                setattr(s, field, _with_calls(getattr(s, field), wanted))
        for h in getattr(s, "handlers", ()):
            h.body = _with_calls(h.body, wanted)
    return out


def run_main(path, module, defined):
    """Run a file as `__main__`, as `python path` does, or `python -m module`. `defined`: {name of a function or class of it:
    [function(the running module) to call as soon as it is defined]}."""
    with open(path, "rb") as fh:
        tree = ast.parse(fh.read(), path)
    tree.body = _with_calls(tree.body, set(defined))
    code = compile(tree, path, "exec", dont_inherit=True)
    main = types.ModuleType("__main__")
    spec = importlib.util.find_spec(module) if module else None
    if spec and spec.submodule_search_locations is not None:
        spec = importlib.util.find_spec(module + ".__main__")
    main.__dict__.update(__file__=path, __cached__=None, __builtins__=builtins, __spec__=spec, __loader__=spec and spec.loader,
                         __package__=spec.parent if spec else None, _bfa_defined=lambda name: [f(main) for f in defined[name]])
    kept = sys.modules["__main__"]
    sys.modules["__main__"] = main
    try:
        exec(code, main.__dict__)
    finally:
        sys.modules["__main__"] = kept
