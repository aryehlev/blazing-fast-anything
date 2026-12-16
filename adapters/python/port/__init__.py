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
`target`). Otherwise, or if a kernel is not built or fails to load, the
function stays Python.
"""

import importlib.machinery
import importlib.util
import json
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
_BUILD = os.path.join(_HERE, "_build")
_status = {}
_exts = {}
_bound = {}


_ARCH = {"x86_64": "x86_64", "amd64": "x86_64", "aarch64": "aarch64", "arm64": "aarch64"}
_OS = {"linux": "linux", "darwin": "macos"}
# macOS reports CPU features through sysctl, under other names.
_DARWIN_ARM = {"asimddp": "FEAT_DotProd", "asimdhp": "FEAT_FP16", "fphp": "FEAT_FP16", "i8mm": "FEAT_I8MM",
               "bf16": "FEAT_BF16", "asimdrdm": "FEAT_RDM", "crc32": "FEAT_CRC32", "atomics": "FEAT_LSE",
               "aes": "FEAT_AES", "sha2": "FEAT_SHA256", "sha3": "FEAT_SHA3", "sha512": "FEAT_SHA512",
               "jscvt": "FEAT_JSCVT", "fcma": "FEAT_FCMA", "frint": "FEAT_FRINTTS"}
_DARWIN_X86 = {"pni": "SSE3", "ssse3": "SSSE3", "sse4_1": "SSE4.1", "sse4_2": "SSE4.2", "popcnt": "POPCNT",
               "avx": "AVX1.0", "avx2": "AVX2", "fma": "FMA", "f16c": "F16C", "bmi1": "BMI1", "bmi2": "BMI2",
               "abm": "LZCNT", "movbe": "MOVBE", "avx512f": "AVX512F", "avx512dq": "AVX512DQ",
               "avx512bw": "AVX512BW", "avx512vl": "AVX512VL", "avx512cd": "AVX512CD", "avx512ifma": "AVX512IFMA",
               "avx512vbmi": "AVX512VBMI", "aes": "AES", "pclmulqdq": "PCLMULQDQ", "sha_ni": "SHA", "adx": "ADX",
               "3dnowprefetch": "PREFETCHW"}
_machine_cache = []


def _sysctl(name):
    import subprocess  # macOS only; kept out of every import of this module

    try:
        return subprocess.run(["sysctl", "-n", name], capture_output=True, text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _machine():
    """(arch, os, ISA extensions in Linux /proc/cpuinfo spelling) of this machine."""
    if _machine_cache:
        return _machine_cache[0]
    m = os.uname().machine.lower() if hasattr(os, "uname") else ""
    arch, osname = _ARCH.get(m, m), _OS.get(sys.platform, sys.platform)
    feats = set()
    try:
        with open("/proc/cpuinfo", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                key, _, value = line.partition(":")
                if key.strip() in ("flags", "Features"):
                    feats.update(value.split())
                    break
    except OSError:
        if osname == "macos" and arch == "aarch64":
            feats = {f for f, key in _DARWIN_ARM.items() if _sysctl("hw.optional.arm." + key) == "1"}
        elif osname == "macos":
            have = set(" ".join(_sysctl(k) for k in ("machdep.cpu.features", "machdep.cpu.leaf7_features",
                                                     "machdep.cpu.extfeatures")).split())
            feats = {f for f, key in _DARWIN_X86.items() if key in have}
    _machine_cache.append((arch, osname, feats))
    return _machine_cache[0]


def _missing(target):
    """What this machine lacks to run a kernel built for `target` (empty: nothing)."""
    if not target:
        return []
    arch, osname, feats = _machine()
    if (target.get("arch"), target.get("os")) != (arch, osname):
        return [f"{target.get('arch')}/{target.get('os')} (this is {arch}/{osname})"]
    return [f for f in target.get("features", []) if f not in feats]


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
        missing = _missing(k.get("target"))
        if missing:
            # Never run instructions this CPU may not have: keep the original.
            _status[fn] = {"state": "unsupported-cpu", "missing": missing}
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
