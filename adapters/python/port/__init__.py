"""Native kernels for this project, generated and verified by BlazinglyFastAnything.

Each kernel in kernels.json replaces one Python function. The boundary glue
checks argument types exactly, converts them at C speed and, for any input the
kernel does not handle, calls the original Python function with the untouched
arguments. Behaviour is unchanged; only speed differs.

    python3 bfa_native/build.py      # compile the kernels (needs a C compiler)
    BFA_DISABLE=1                    # run the original Python everywhere

If the kernels are not built, or fail to load, every function stays Python.
"""

import importlib.machinery
import importlib.util
import json
import os

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
_BUILD = os.path.join(_HERE, "_build")
_status = {}
_exts = {}
_bound = {}


def _manifest():
    with open(os.path.join(_HERE, "kernels.json"), encoding="utf-8") as fh:
        return json.load(fh)["kernels"]


def _load(name, path):
    loader = importlib.machinery.ExtensionFileLoader(name, path)
    spec = importlib.util.spec_from_file_location(name, path, loader=loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def library_path(ext):
    return os.path.join(_BUILD, ext + importlib.machinery.EXTENSION_SUFFIXES[0])


def install(module_file, g):
    """Replace the ported functions defined in `module_file` inside its
    globals `g`. Called from the hook block at the end of each ported module."""
    if os.environ.get("BFA_DISABLE") == "1":
        return
    try:
        rel = os.path.relpath(os.path.abspath(module_file), _ROOT).replace(os.sep, "/")
        kernels = _manifest()
    except (ValueError, OSError):
        return
    for k in kernels:
        if k["file"] != rel:
            continue
        fn, name = k["function"], k["qualname"]
        original = g.get(name)
        if original is None:
            _status[fn] = {"state": "missing"}
            continue
        if _bound.get(k["ext"]) not in (None, id(g)):
            # Same file imported twice (e.g. as __main__ and as a module):
            # one extension holds one binding, so the second copy stays Python.
            continue
        path = library_path(k["ext"])
        if not os.path.exists(path):
            _status[fn] = {"state": "not built", "ext": k["ext"]}
            continue
        try:
            ext = _exts.get(k["ext"]) or _load(k["ext"], path)
            ext.bind(original, g)
        except Exception as e:  # noqa: BLE001 - keep the original on any load problem
            _status[fn] = {"state": f"load failed: {e}", "ext": k["ext"]}
            continue
        _exts[k["ext"]] = ext
        _bound[k["ext"]] = id(g)
        g[name] = ext.call
        _status[fn] = {"state": "native", "ext": k["ext"]}


def status():
    """{function: {"state", "calls", "fallbacks"}} for every manifest entry
    whose module has been imported."""
    out = {}
    for fn, st in _status.items():
        d = dict(st)
        ext = _exts.get(st.get("ext"))
        if ext is not None and st.get("state") == "native":
            d["calls"], d["fallbacks"] = ext.stats()
        out[fn] = d
    return out
