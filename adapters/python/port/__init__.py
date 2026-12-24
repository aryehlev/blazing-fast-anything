"""Native kernels for this project, generated and verified by BlazinglyFastAnything.

Each kernel in kernels.json replaces one Python function. The kernel is the
verified assembly in kernels/<symbol>/kernel.s; the boundary glue (glue.s,
also assembly) checks argument types exactly, converts them and, for any
input the kernel does not handle, calls the original Python function with the
untouched arguments. Behaviour is unchanged; only speed differs.

    python3 bfa_native/build.py      # assemble and link (clang, cc or gcc as driver)
    BFA_DISABLE=1                    # run the original Python everywhere

A kernel runs only on the platform it was verified for, and only if this CPU
has every instruction-set extension its assembly may use (kernels.json
`target`). It replaces only the function it was verified for: one edited
since compiles to other code, and runs that code until it is ported again.
In either case, or if a kernel is not built or fails to load, the function
stays Python.

Each ported project has a runtime of its own, even where one program uses
several; `import bfa_native` gives the one it finds first.

Importing this costs next to nothing: it imports only importlib.machinery,
reads the manifest from _build/_kernels.py (written by build.py, used only
while kernels.json is byte-for-byte what it was built from), and asks for the
CPU's extensions only when a kernel needs some: from /proc/cpuinfo on Linux,
and on macOS from sysctl through the kernel's own glue, without starting a
process.
"""

import importlib.machinery
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
_BUILD = os.path.join(_HERE, "_build")
_status = {}
_exts = {}
_bound = {}
originals = {}          # native function -> the function it stands for


_BUILTIN = type([].append)


_ARCH = {"x86_64": "x86_64", "amd64": "x86_64", "aarch64": "aarch64", "arm64": "aarch64"}
_OS = {"linux": "linux", "darwin": "macos"}
# macOS reports CPU features through sysctl, under other names: (cpuinfo name, macOS name).
# x86-64 names are words of machdep.cpu.{features,leaf7_features,extfeatures}; AArch64 names
# are hw.optional.<name> keys set to 1. BFA's engine (toolchain.rs) uses the same tables.
_DARWIN_X86 = (
    ("pni", "SSE3"), ("ssse3", "SSSE3"), ("sse4_1", "SSE4.1"), ("sse4_2", "SSE4.2"),
    ("popcnt", "POPCNT"), ("cx16", "CX16"), ("lahf_lm", "LAHF"), ("movbe", "MOVBE"), ("avx", "AVX1.0"),
    ("avx2", "AVX2"), ("fma", "FMA"), ("f16c", "F16C"), ("bmi1", "BMI1"), ("bmi2", "BMI2"),
    ("abm", "LZCNT"), ("avx512f", "AVX512F"), ("avx512dq", "AVX512DQ"), ("avx512bw", "AVX512BW"),
    ("avx512vl", "AVX512VL"), ("avx512cd", "AVX512CD"), ("avx512ifma", "AVX512IFMA"),
    ("avx512vbmi", "AVX512VBMI"), ("aes", "AES"), ("pclmulqdq", "PCLMULQDQ"), ("sha_ni", "SHA"),
    ("adx", "ADX"), ("rdrand", "RDRAND"), ("rdseed", "RDSEED"), ("3dnowprefetch", "PREFETCHW")
)
_DARWIN_ARM = (
    ("asimddp", "arm.FEAT_DotProd"), ("asimdhp", "arm.FEAT_FP16"), ("fphp", "arm.FEAT_FP16"),
    ("i8mm", "arm.FEAT_I8MM"), ("bf16", "arm.FEAT_BF16"), ("asimdrdm", "arm.FEAT_RDM"),
    ("crc32", "armv8_crc32"), ("crc32", "arm.FEAT_CRC32"), ("atomics", "arm.FEAT_LSE"),
    ("atomics", "armv8_1_atomics"), ("aes", "arm.FEAT_AES"), ("pmull", "arm.FEAT_PMULL"),
    ("sha1", "arm.FEAT_SHA1"), ("sha2", "arm.FEAT_SHA256"), ("lrcpc", "arm.FEAT_LRCPC"),
    ("sha3", "arm.FEAT_SHA3"), ("sha3", "armv8_2_sha3"), ("sha512", "arm.FEAT_SHA512"),
    ("sha512", "armv8_2_sha512"), ("jscvt", "arm.FEAT_JSCVT"), ("fcma", "arm.FEAT_FCMA"),
    ("fcma", "armv8_3_compnum"), ("frint", "arm.FEAT_FRINTTS"), ("sve", "arm.FEAT_SVE"),
    ("sve2", "arm.FEAT_SVE2")
)
_cache = {}


def _sysctl_text(ext, arch):
    """macOS sysctl output, as `sysctl` would print it, read through the glue's sysctl()."""
    get = getattr(ext, "sysctl", None)
    if get is None:
        return ""
    if arch == "x86_64":
        names = ("machdep.cpu.features", "machdep.cpu.leaf7_features", "machdep.cpu.extfeatures")
        return " ".join((get(n.encode()) or b"").split(b"\0")[0].decode("ascii", "replace") for n in names)
    lines = []
    for _, key in _DARWIN_ARM:
        v = get(("hw.optional." + key).encode())
        if v:
            lines.append(f"hw.optional.{key}: {int.from_bytes(v, 'little')}")
    return "\n".join(lines)


def _darwin_features(arch, out):
    """The extensions (cpuinfo names) in macOS sysctl output: for x86-64, `sysctl -n
    machdep.cpu.features machdep.cpu.leaf7_features machdep.cpu.extfeatures`; for AArch64,
    `sysctl hw.optional`."""
    if arch == "x86_64":
        words = set(out.upper().split())
        return {f for f, key in _DARWIN_X86 if key in words}
    on = set()
    for line in out.splitlines():
        key, _, value = line.partition(":")
        if value.strip() == "1" and key.strip().startswith("hw.optional."):
            on.add(key.strip()[len("hw.optional."):])
    return {f for f, key in _DARWIN_ARM if key in on}


def _machine():
    """(arch, os) of this machine, in kernels.json spelling."""
    m = os.uname().machine.lower() if hasattr(os, "uname") else ""
    return _ARCH.get(m, m), _OS.get(sys.platform, sys.platform)


def _features(ext=None):
    """ISA extensions of this CPU, in Linux /proc/cpuinfo spelling. On macOS
    they come from sysctl through a loaded glue module (`ext`, else any)."""
    if "features" in _cache:
        return _cache["features"]
    feats = None
    try:
        with open("/proc/cpuinfo", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                key, _, value = line.partition(":")
                if key.strip() in ("flags", "Features"):
                    feats = set(value.split())
                    break
    except OSError:
        arch, osname = _machine()
        ext = ext or next(iter(_exts.values()), None)
        if osname == "macos" and ext is not None:
            feats = _darwin_features(arch, _sysctl_text(ext, arch))
    if feats is not None or ext is not None:
        _cache["features"] = feats or set()
    return feats or set()


def _manifest():
    """(the kernels, whether _build/ was made from this kernels.json)."""
    with open(os.path.join(_HERE, "kernels.json"), "rb") as fh:
        text = fh.read()
    try:
        from ._build._kernels import KERNELS, SOURCE

        if SOURCE == text:
            return KERNELS, True
    except ImportError:
        pass
    import json

    return json.loads(text)["kernels"], False


def _code(code, doc):
    """What a code object does: all of it but its name, its place in the file and its docstring."""
    consts = code.co_consts[1:] if doc else code.co_consts
    return (code.co_code, code.co_names, code.co_varnames, code.co_cellvars, code.co_freevars, code.co_argcount,
            getattr(code, "co_posonlyargcount", 0), code.co_kwonlyargcount, code.co_flags & 0xFF,
            getattr(code, "co_exceptiontable", b""),
            [_code(c, None) if hasattr(c, "co_code") else (type(c), repr(c)) for c in consts])


def unedited(fn, text, owner=None, imports=()):
    """Whether `fn` compiles to the same code as `text`, the function its kernel was verified for. `text` may be indented as
    it stands in its class, `owner`. `imports`: names in it that the module imports, whose functions are called with other
    instructions."""
    if type(fn) is not type(unedited):
        return False
    here, doc = fn.__code__, fn.__doc__
    if text[:1] in " \t":
        text = (f"class {owner}:\n" if owner else "if 1:\n") + text
    if imports:
        text = "import " + ", ".join(f"_ as {name}" for name in imports) + "\n" + text
    codes = [compile(text, "<verified>", "exec", dont_inherit=True)]
    for code in codes:
        for c in code.co_consts:
            if hasattr(c, "co_code"):
                if c.co_name == here.co_name:
                    return _code(here, doc) == _code(c, doc and c.co_consts and type(c.co_consts[0]) is str)
                codes.append(c)
    return False


def _missing(target, ext=None):
    """What this machine lacks to run a kernel built for `target` (empty: nothing).
    On macOS the extensions are read through `ext`, a loaded glue module."""
    target = target or {}
    here = _machine()
    if (target.get("arch"), target.get("os")) != here:
        return [f"{target.get('arch')}/{target.get('os')} (this is {here[0]}/{here[1]})"]
    need = target.get("features") or []
    return [f for f in need if f not in _features(ext)] if need else []


def _load(name, path):
    loader = importlib.machinery.ExtensionFileLoader(name, path)
    mod = loader.create_module(importlib.machinery.ModuleSpec(name, loader, origin=path))
    loader.exec_module(mod)
    return mod


def genuine(x, module, name):
    """Whether `x` is what Python itself has under a name in one of its modules, and not what a program has put there."""
    return type(x) in (_BUILTIN, type) and x.__name__ == name and str(x.__module__).partition(".")[0] == module


def names(k, original, g):
    """What the names in a function meant when its kernel was verified, for the glue to compare on every call: (namespace,
    name, what it has there or NotImplemented for nothing) for each, in one flat tuple, and then the names of its constants,
    whose values the glue knows."""
    own, out = original.__builtins__, []
    for name in map(sys.intern, k.get("builtins") or ()):
        if not genuine(own.get(name), "builtins", name):
            raise RuntimeError(f"`{name}` is not Python's own")
        out += [g, name, NotImplemented, own, name, own[name]]
    for name, used in (k.get("math") or {}).items():
        module = g.get(name)
        space = module.__dict__ if type(module) is type(sys) else {}
        out += [g, sys.intern(name), module]
        for x in map(sys.intern, used):
            if not genuine(space.get(x), "math", x):
                raise RuntimeError(f"`{name}.{x}` is not Python's own")
            out += [space, x, space[x]]
    return tuple(out + [sys.intern(name) for name in sorted(k.get("consts") or ())])


def bind(ext, original, g, k):
    """The native function for `original`, a function of the module with the globals `g`. `k` says what its kernel takes for
    granted besides the arguments: `links`, or names of builtins, functions of `math` and constants."""
    if k.get("links"):
        from . import _links

        native = ext.bind(original, g, _links.finder(k["links"], g, ext, original))
    else:
        native = ext.bind(original, g, names(k, original, g))
    originals[native] = original
    return native


def library_path(ext):
    return os.path.join(_BUILD, ext + importlib.machinery.EXTENSION_SUFFIXES[0])


def install(module_file, g):
    """Replace the ported functions defined in `module_file` inside its
    globals `g`. Called from the hook block at the end of each ported module."""
    if os.environ.get("BFA_DISABLE") == "1":
        return
    try:
        rel = os.path.relpath(os.path.abspath(module_file), _ROOT).replace(os.sep, "/")
        kernels, current = _manifest()
    except (ValueError, OSError, ImportError):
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
        target = k.get("target") or {}
        missing = _missing(dict(target, features=[]))
        if missing:
            _status[fn] = {"state": "unsupported-cpu", "missing": missing}
            continue
        path = library_path(k["ext"])
        if not current or not os.path.exists(path):
            _status[fn] = {"state": "not built (run python3 bfa_native/build.py)", "ext": k["ext"]}
            continue
        if not unedited(original, k["text"], None, k.get("imports") or ()):
            _status[fn] = {"state": "edited since its kernel was verified: runs as Python"}
            continue
        if original.__dict__:
            _status[fn] = {"state": "has attributes, which a native function cannot have: runs as Python"}
            continue
        try:
            # Loading runs only the glue's init, which uses the baseline ISA.
            ext = _exts.get(k["ext"]) or _load(k["ext"], path)
        except Exception as e:  # noqa: BLE001 - keep the original on any load problem
            _status[fn] = {"state": f"load failed: {e}", "ext": k["ext"]}
            continue
        missing = _missing(target, ext)
        if missing:
            # Never run instructions this CPU may not have: keep the original.
            _status[fn] = {"state": "unsupported-cpu", "missing": missing}
            continue
        try:
            native = bind(ext, original, g, k)
        except RuntimeError as e:  # a constant or a builtin the kernel has built in
            _status[fn] = {"state": f"{e}: runs as Python"}
            continue
        except Exception as e:  # noqa: BLE001
            _status[fn] = {"state": f"load failed: {e}", "ext": k["ext"]}
            continue
        _exts[k["ext"]] = ext
        _bound[k["ext"]] = id(g)
        g[name] = native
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


# The hooks import this module by the project's folder, others as bfa_native: both get one runtime. BFA's own lab, which
# binds kernels the way a port does, is neither.
if __name__ != "bfa_lab":
    for _name in ("bfa_native", "bfa:" + _ROOT.replace(".", ":") + ".bfa_native"):
        sys.modules.setdefault(_name, sys.modules[__name__])
