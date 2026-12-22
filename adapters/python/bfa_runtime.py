"""BlazinglyFastAnything Python runtime.

Loads native kernels built by BFA and installs them in place of the original
Python functions. Each native kernel is a CPython extension module whose
entry point (written in assembly) checks argument types exactly,
converts them, runs the kernel and, whenever the kernel declines an input
(`BFA_FALLBACK`), calls the original Python function with the untouched
arguments. Behaviour is therefore identical to the original for every input;
only speed changes.

This file is self-contained (stdlib only) so it can be shipped next to the
generated libraries.
"""

import importlib
import importlib.machinery
import importlib.util
import sys

_installed = {}


def load_ext(ext_name, path):
    """Load a BFA extension module from an explicit file path."""
    loader = importlib.machinery.ExtensionFileLoader(ext_name, path)
    spec = importlib.util.spec_from_file_location(ext_name, path, loader=loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def bind(ext, original, module):
    """The native function, with the reference implementation and its module
    globals attached (used for fallback and for the constant /
    builtin-shadowing guards)."""
    return ext.bind(original, module.__dict__)


def install(module_name, qualname, ext_name, path):
    """Replace `module_name.qualname` with the native kernel. Idempotent."""
    key = (module_name, qualname)
    if key in _installed:
        return _installed[key][1]
    module = importlib.import_module(module_name)
    original = getattr(module, qualname)
    native = bind(load_ext(ext_name, path), original, module)
    setattr(module, qualname, native)
    _installed[key] = (original, native, ext_name)
    return native


def uninstall_all():
    for (module_name, qualname), (original, _native, _ext) in list(_installed.items()):
        setattr(importlib.import_module(module_name), qualname, original)
        del _installed[(module_name, qualname)]


def stats():
    """{function: (calls, fallbacks)} for installed kernels."""
    out = {}
    for (module_name, qualname), (_o, _n, ext_name) in _installed.items():
        ext = sys.modules.get(ext_name)
        if ext is not None:
            out[module_name + "." + qualname] = ext.stats()
    return out
