"""Static analysis for the BFA Python adapter.

Maps annotated Python functions onto BFA portable types, infers purity and
module-constant dependencies, and states the language facts a native
implementation must respect. Everything here is conservative: when in doubt a
function is reported unsupported with a reason rather than guessed at.
"""

import ast
import builtins
import functools
import inspect
import json
import math
import os
import re
import sys
import textwrap

import bfa_shapes as shapes

# Builtins a kernel may call. Each is pure and has well-defined semantics the
# lowering (or an AI candidate) can reproduce exactly.
PURE_BUILTINS = {"len", "range", "abs", "min", "max", "int", "float", "bool", "sum"}
PURE_MATH = {"sqrt", "fabs", "isnan", "isinf", "isfinite", "floor", "ceil"}
MUTATING_METHODS = {
    "append", "extend", "insert", "pop", "remove", "clear", "sort", "reverse",
    "__setitem__", "__delitem__", "__iadd__",
}


class Unsupported(Exception):
    pass


class NoReturnType(Unsupported):
    """Its hints do not say what it returns."""


_HINTS = {"int": "int", "float": "float", "bool": "bool", "bytes": "bytes", "bytearray": "bytearray", "list": ["list", None],
          "list[int]": ["list", "int"], "list[float]": ["list", "float"]}


def hint_of(shape):
    """What calls passed, as the engine keeps it: the type hint that says it, else the shape as JSON; None if there is
    nothing that a kernel could rely on."""
    for hint, s in _HINTS.items():
        if s == shape:
            return hint
    return shapes.dumps(shape) if shapes.usable(shape) else None


def shape_of(hint):
    """The shape that `hint_of` says."""
    if hint is None:
        return shapes.ANY
    return _HINTS[hint] if hint in _HINTS else json.loads(hint)


def is_hint(text):
    """Whether it is a hint that the lowering of numbers and flat lists knows."""
    return text in _HINTS and text != "list"


def _hints(fn_obj):
    """[(parameter, its type hint if a kernel can use it, else None)], or None without the source."""
    try:
        fn = ast.parse(textwrap.dedent(inspect.getsource(fn_obj))).body[0]
        params = fn.args.posonlyargs + fn.args.args
    except (OSError, TypeError, SyntaxError, AttributeError, IndexError):
        return None
    out = []
    for a in params:
        try:
            out.append((a.arg, _ann_to_type(a.annotation)[1]))
        except Unsupported:
            out.append((a.arg, None))
    return out


def untyped(fn_obj):
    """The parameters of a function whose hints a kernel cannot use, as (position, name)."""
    return [(i, name) for i, (name, hint) in enumerate(_hints(fn_obj) or ()) if hint is None]


def argument_shapes(fn_obj, types):
    """{parameter: shape}, from its hint or what the workloads passed; None if neither says anything of one of them."""
    out = {}
    for name, hint in _hints(fn_obj) or [("", None)]:
        if hint is None and name not in (types or {}):
            return None
        out[name] = shape_of(hint or types[name])
    return out


def _ann_to_type(ann):
    """Annotation AST -> (bfa type string, python kind) or raise Unsupported."""
    if ann is None:
        raise Unsupported("missing type annotation")
    if isinstance(ann, ast.Constant) and isinstance(ann.value, str):
        ann = ast.parse(ann.value, mode="eval").body
    if isinstance(ann, ast.Name):
        simple = {
            "int": ("bigint", "int"),
            "float": ("f64", "float"),
            "bool": ("bool", "bool"),
            "bytes": ("slice<u8>", "bytes"),
            "bytearray": ("mut_slice<u8>", "bytearray"),
        }
        if ann.id in simple:
            return simple[ann.id]
        raise Unsupported(f"unsupported annotation `{ann.id}`")
    if isinstance(ann, ast.Subscript) and isinstance(ann.value, ast.Name) and ann.value.id in ("list", "List"):
        inner = ann.slice
        if isinstance(inner, ast.Index):  # pragma: no cover (py<3.9)
            inner = inner.value
        if isinstance(inner, ast.Name) and inner.id == "int":
            return ("slice<bigint>", "list[int]")
        if isinstance(inner, ast.Name) and inner.id == "float":
            return ("slice<f64>", "list[float]")
    raise Unsupported(f"unsupported annotation `{ast.unparse(ann)}`")


def _ret_type(ann):
    if ann is None:
        raise NoReturnType("missing return annotation")
    if isinstance(ann, ast.Constant) and ann.value is None:
        return "void"
    if isinstance(ann, ast.Name) and ann.id == "None":
        return "void"
    t, kind = _ann_to_type(ann)
    if t.startswith(("slice", "mut_slice")):
        raise Unsupported("returning sequences is not supported yet (use an in-place list parameter)")
    return t


def module_name_for(path, root):
    """The module's name where the workload runs: its path in the deepest folder Python imports from
    (`PYTHONPATH = "src"`: `src/pkg/mod.py` is `pkg.mod`)."""
    rel = os.path.relpath(path, max((p for p in (root, *map(os.path.abspath, sys.path)) if path.startswith(p + os.sep)),
                                    key=len, default=root))
    parts = rel[:-3].split(os.sep)
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def symbol_for(function_id):
    return "bfa_" + re.sub(r"[^0-9A-Za-z_]", "_", function_id)


def _mutated_params(fn, params):
    """Parameters the function mutates through subscripts; raise if mutated in
    ways the native ABI cannot express (length changes, rebinding)."""
    mutated = set()
    for node in ast.walk(fn):
        targets = []
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, (ast.AugAssign, ast.AnnAssign)):
            targets = [node.target]
        elif isinstance(node, ast.Delete):
            for t in node.targets:
                if isinstance(t, ast.Subscript) and isinstance(t.value, ast.Name) and t.value.id in params:
                    raise Unsupported(f"`del {ast.unparse(t)}` changes the length of a parameter")
        elif isinstance(node, (ast.For, ast.comprehension)):
            targets = [node.target]
        for t in targets:
            for sub in ast.walk(t):
                if isinstance(sub, ast.Subscript) and isinstance(sub.value, ast.Name) and sub.value.id in params:
                    if isinstance(sub.slice, ast.Slice):
                        raise Unsupported("slice assignment to a parameter is not supported")
                    mutated.add(sub.value.id)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            base = node.func.value
            if isinstance(base, ast.Name) and base.id in params and node.func.attr in MUTATING_METHODS:
                raise Unsupported(f"`{base.id}.{node.func.attr}()` mutates a parameter's length or order")
    return mutated


def _body_nodes(fn):
    """All AST nodes of the function body (annotations excluded)."""
    for stmt in fn.body:
        yield from ast.walk(stmt)


def _local_names(fn):
    names = set()
    for node in ast.walk(fn):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            names.add(node.id)
    return names


def analyze(module, qualname, root, types=None, returns=None):
    """Build a draft contract for `module.qualname`. `types` has the hints to use for parameters whose own hint is
    missing or says nothing a kernel can use, and `returns` the one for its result."""
    fn_obj = getattr(module, qualname, None)
    if fn_obj is None or not inspect.isfunction(fn_obj):
        raise Unsupported(f"`{module.__name__}.{qualname}` is not a plain Python function")
    if "." in qualname or "<locals>" in fn_obj.__qualname__:
        raise Unsupported("only module-level functions are supported")
    if fn_obj.__globals__ is not module.__dict__:
        raise Unsupported(f"defined in another module, as {fn_obj.__module__}.{fn_obj.__qualname__}")
    if vars(fn_obj):
        raise Unsupported(f"it has attributes, which a native function cannot have: {', '.join(vars(fn_obj))}")
    try:
        src = textwrap.dedent(inspect.getsource(fn_obj))
    except (OSError, TypeError) as e:
        raise Unsupported(f"source unavailable: {e}")
    tree = ast.parse(src)
    fn = tree.body[0]
    if isinstance(fn, ast.AsyncFunctionDef):
        raise Unsupported("async functions are not supported")
    if not isinstance(fn, ast.FunctionDef):
        raise Unsupported("not a function definition")
    if fn.decorator_list:
        raise Unsupported("decorated functions are not supported")
    a = fn.args
    if a.vararg or a.kwarg or a.kwonlyargs or a.posonlyargs or a.defaults or a.kw_defaults:
        raise Unsupported("only plain positional parameters without defaults are supported")
    for node in ast.walk(fn):
        if isinstance(node, (ast.Global, ast.Nonlocal)):
            raise Unsupported("`global`/`nonlocal` make the function impure")
        if isinstance(node, (ast.Yield, ast.YieldFrom, ast.Await)):
            raise Unsupported("generators/coroutines are not supported")
        if isinstance(node, (ast.FunctionDef, ast.Lambda, ast.ClassDef)) and node is not fn:
            raise Unsupported("nested functions/lambdas/classes are not supported")

    params = []
    kinds = {}
    observed = {}
    for arg in a.args:
        try:
            t, kind = _ann_to_type(arg.annotation)
        except Unsupported as e:
            seen = (types or {}).get(arg.arg)
            if not seen:
                raise Unsupported(f"{e} on `{arg.arg}`" if arg.annotation is None else str(e))
            if not is_hint(seen):
                raise Unsupported(f"`{arg.arg}` is {shapes.text(shape_of(seen))}")
            observed[arg.arg] = types[arg.arg]
            t, kind = _ann_to_type(ast.parse(types[arg.arg], mode="eval").body)
        params.append({"name": arg.arg, "type": t})
        kinds[arg.arg] = kind
    try:
        returns = _ret_type(fn.returns)
    except NoReturnType:
        if returns is None:
            raise
        returns = _ret_type(ast.parse(returns, mode="eval").body)
    pnames = set(kinds)

    mutated = _mutated_params(fn, pnames)
    for p in params:
        if p["name"] in mutated:
            if p["type"] == "slice<u8>":
                raise Unsupported(f"`{p['name']}` is bytes (immutable) but is assigned to")
            p["type"] = p["type"].replace("slice<", "mut_slice<", 1) if p["type"].startswith("slice<") else p["type"]
    for p in params:
        if p["type"].startswith("mut_slice") and p["name"] not in mutated:
            p["type"] = p["type"].replace("mut_slice<", "slice<", 1)

    # Free names: everything loaded that is not a parameter or local.
    locals_ = _local_names(fn) - pnames
    consts = {}
    used_builtins = set()
    used_math = {}          # what the module calls `math` -> the functions of it
    impure = []
    for node in _body_nodes(fn):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            n = node.id
            if n in pnames or n in locals_:
                continue
            if n in module.__dict__:
                v = module.__dict__[n]
                if v is math:
                    continue
                if type(v) in (int, float, bool):
                    consts[n] = v
                    continue
                impure.append(f"reads module global `{n}` of type {type(v).__name__}")
            elif hasattr(builtins, n):
                if n in PURE_BUILTINS or n in ("True", "False", "None"):
                    used_builtins.add(n)
                else:
                    impure.append(f"calls builtin `{n}`")
            else:
                impure.append(f"unknown name `{n}`")
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            base = node.value.id
            if base not in pnames and base not in locals_ and module.__dict__.get(base) is math:
                if node.attr not in PURE_MATH:
                    impure.append(f"uses math.{node.attr}")
                used_math.setdefault(base, set()).add(node.attr)
            elif base in pnames and isinstance(node.ctx, ast.Load):
                pass
            elif base not in pnames and base not in locals_:
                impure.append(f"accesses attribute `{base}.{node.attr}`")
        if isinstance(node, ast.Call):
            f = node.func
            ok = (isinstance(f, ast.Name) and f.id in PURE_BUILTINS) or (
                isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name)
                and module.__dict__.get(f.value.id) is math and f.attr in PURE_MATH
            )
            if not ok:
                impure.append(f"calls `{ast.unparse(f)}`")
    if impure:
        raise Unsupported("not provably pure: " + "; ".join(sorted(set(impure))[:4]))

    fid = f"{module.__name__}.{qualname}"
    facts = language_facts(params, returns)
    mut_names = [p["name"] for p in params if p["type"].startswith("mut_slice")]
    facts.append({
        "id": "inferred.pure",
        "provenance": "inferred",
        "precondition": True,
        "text": "Reads only its parameters, locals, pure builtins"
        + (f" and module constants {sorted(consts)}" if consts else "")
        + "; " + (f"writes only elements of {mut_names}" if mut_names else "writes nothing")
        + "; performs no I/O and keeps no state between calls.",
    })
    if observed:
        seen = ", ".join(f"`{n}`: {t}" for n, t in observed.items())
        facts.append({
            "id": "inferred.types",
            "provenance": "inferred",
            "guarded": True,
            "text": f"No type hint says it, but every call of the workloads passed {seen}. The boundary glue checks "
                    "this on every call; the reference runs for anything else.",
        })
    own = sorted(used_builtins - {"True", "False", "None"})
    if own or used_math:
        called = [f"`{n}`" for n in own] + [f"`{m}.{n}`" for m in sorted(used_math) for n in sorted(used_math[m])]
        facts.append({
            "id": "inferred.names",
            "provenance": "inferred",
            "guarded": True,
            "text": f"These are Python's own (re-checked on every call by the boundary glue; the reference runs if one is "
                    f"replaced): {', '.join(called)}.",
        })
    for name, value in sorted(consts.items()):
        facts.append({
            "id": f"inferred.const.{name}",
            "provenance": "inferred",
            "guarded": True,
            "text": f"Module global `{name}` == {value!r} (re-checked on every call by the boundary glue; "
                    "the reference runs if it changes).",
        })
    return {
        "function": fid,
        "language": "python",
        "symbol": symbol_for(fid),
        "params": params,
        "returns": returns,
        "facts": facts,
        "source": src,
        "adapter": {
            "module": module.__name__,
            "qualname": qualname,
            "file": os.path.relpath(module.__file__, root),
            "kinds": kinds,
            "consts": {k: _const_json(v) for k, v in consts.items()},
            "builtins": own,
            "math": {m: sorted(x) for m, x in sorted(used_math.items())},
            **imports_of(fn_obj),
        },
    }


def imports_of(fn_obj):
    """{"imports": names in the function that its file imports}: CPython compiles calls of what they have in another way, and
    the runtime of a port compares code (port/__init__.py)."""
    code = fn_obj.__code__
    names = sorted(imported(code.co_filename) & set(code.co_names))
    return {"imports": names} if names else {}


@functools.lru_cache(maxsize=None)
def imported(path):
    """The names that a file imports for all of it."""
    try:
        with open(path, "rb") as fh:
            todo = [ast.parse(fh.read())]
    except (OSError, SyntaxError, ValueError):
        return frozenset()
    out = set()
    while todo:
        n = todo.pop()
        if isinstance(n, (ast.Import, ast.ImportFrom)):
            out.update((a.asname or a.name).partition(".")[0] for a in n.names)
        elif not isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda, ast.expr)):
            todo.extend(ast.iter_child_nodes(n))
    return frozenset(out)


def structured(lw, module, root):
    """The contract of a function that `bfa_struct` lowered: its kernel takes parts of the arguments (see bfa_shapes)."""
    fn_obj, spec = lw.root.obj, lw.layout
    if fn_obj is not getattr(module, lw.root.name, None):
        raise Unsupported(f"`{module.__name__}.{lw.root.name}` is another function")
    if fn_obj.__globals__ is not module.__dict__:
        raise Unsupported(f"defined in another module, as {fn_obj.__module__}.{fn_obj.__qualname__}")
    if vars(fn_obj):
        raise Unsupported(f"it has attributes, which a native function cannot have: {', '.join(vars(fn_obj))}")
    layout = shapes.Layout(spec)
    params = [{"name": n, "type": t} for n, t in layout.flat()]
    returns = lw.returns()
    links = lw.links()
    seen = "; ".join(f"`{p}`: {shapes.text(s)}" for p, s in spec["shapes"].items())
    taken = ", ".join(f"{p}: {shapes.text(spec['shapes'][p])}" for p in spec["params"])
    helpers = [f["name"] for f in links["functions"]]
    facts = language_facts(params, returns)
    facts += [{
        "id": "inferred.types",
        "provenance": "inferred",
        "guarded": True,
        "text": f"What the calls of the workloads passed, or the type hints say: {seen}. The boundary glue checks on every call "
                "what the kernel uses of it; the reference runs for anything else.",
    }, {
        "id": "inferred.layout",
        "provenance": "inferred",
        "guarded": True,
        "text": "The kernel's parameters are parts of the function's arguments, which the glue takes apart and, on BFA_OK, "
                "updates: " + "; ".join(layout.about()) + ".",
    }]
    if helpers:
        facts.append({
            "id": "inferred.helpers",
            "provenance": "inferred",
            "guarded": True,
            "text": f"The kernel has what it calls built in, as that was when it was verified: {', '.join(helpers)}. The "
                    "reference runs if any of it changes.",
        })
    fid = f"{module.__name__}.{lw.root.name}"
    returned = shapes.text(spec["ret"]) if spec["ret"] else {"void": "None", "bigint": "int", "f64": "float"}.get(returns, returns)
    called_with = f"({taken}) -> {returned}"
    return {
        "function": fid,
        "language": "python",
        "symbol": lw.symbol,
        "params": params,
        "returns": returns,
        "facts": facts,
        "signature": called_with,
        "block": lw.block_args,
        "structure": {**lw.kept, **{n: "all" if lw.kept.get(n) == "all" else how for n, how in layout.structure().items()}},
        **({"sizes": lw.sizes} if lw.sizes else {}),
        "source": textwrap.dedent(lw.root.text),
        "adapter": {
            "module": module.__name__,
            "qualname": lw.root.name,
            "file": os.path.relpath(module.__file__, root),
            "signature": _signature(fn_obj),
            "called_with": called_with,
            "lowerable": True,
            "layout": spec,
            "links": links,
            **imports_of(fn_obj),
        },
    }


def _signature(fn_obj):
    """Its parameters as `inspect` reads them from a docstring. A default that no literal says is `...` there."""
    code, given = fn_obj.__code__, fn_obj.__defaults__ or ()
    names = code.co_varnames[:code.co_argcount]
    out = []
    for k, name in enumerate(names):
        j = k - (len(names) - len(given))
        if j >= 0:
            v = given[j]
            plain = v is None or type(v) in (bool, int, str) or type(v) is float and math.isfinite(v)
            name += f"={v!r}" if plain else "=..."
        out.append(name)
        if k + 1 == code.co_posonlyargcount:
            out.append("/")
    return ", ".join(out)


def _const_json(v):
    if type(v) is float:
        return {"float": v.hex()}
    return v


def language_facts(params, returns):
    types = {p["type"] for p in params} | {returns}
    facts = []

    def add(i, text):
        facts.append({"id": i, "provenance": "language", "text": text})

    if any("bigint" in t for t in types):
        add("lang.py.int_unbounded",
            "Python int has arbitrary precision. Native code works on int64_t and must return BFA_FALLBACK "
            "whenever the exact mathematical result does not fit (e.g. on any intermediate overflow).")
        add("lang.py.floor_div",
            "Integer `//` and `%` round toward negative infinity (C truncates toward zero); "
            "`x % y` has the sign of y.")
    if any("f64" in t for t in types):
        add("lang.py.float_binary64",
            "Python float is IEEE-754 binary64. Expressions are evaluated left-to-right with one rounding per "
            "operation: no FMA contraction, no reassociation, no flush-to-zero. Results must be bit-identical, "
            "including -0.0 and NaN propagation.")
    add("lang.py.zero_division",
        "Division or modulo by zero raises ZeroDivisionError; native code must return BFA_FALLBACK instead.")
    if any(t.startswith(("slice", "mut_slice")) for t in types):
        add("lang.py.index_error",
            "Out-of-range indexing raises IndexError; negative indices count from the end. Native code must "
            "return BFA_FALLBACK for any access the reference would reject.")
        add("lang.py.exact_types",
            "Arguments are dynamically typed. The boundary glue accepts only exact list/int/float/bytes objects "
            "(no subclasses, no bools inside int lists) and runs the reference for anything else.")
    add("lang.py.fallback_transactional",
        "Mutable arguments are copied in and written back only on BFA_OK, so returning BFA_FALLBACK after a "
        "partial update is always safe.")
    return facts


def discover(root):
    """List top-level functions in the project with native eligibility."""
    out = []
    skip_dirs = {".git", ".bfa", "bfa_native", "__pycache__", "venv", ".venv", "node_modules", "build", "dist"}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in skip_dirs and not d.startswith("."))
        for fname in sorted(filenames):
            if not fname.endswith(".py") or fname.startswith("test_") or fname.endswith("_test.py") \
                    or fname in ("setup.py", "conftest.py"):
                continue
            path = os.path.join(dirpath, fname)
            try:
                with open(path, encoding="utf-8") as fh:
                    tree = ast.parse(fh.read())
            except (SyntaxError, UnicodeDecodeError):
                continue
            mod = module_name_for(path, root)
            for node in tree.body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name != "_bfa_native":
                    out.append({"function": f"{mod}.{node.name}", "file": os.path.relpath(path, root),
                                "line": node.lineno})
    return out
