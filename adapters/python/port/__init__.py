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
_machine_cache = []


def _sysctl(*args):
    import subprocess  # macOS only; kept out of every import of this module

    try:
        return subprocess.run(["sysctl", *args], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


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
        if osname == "macos" and arch == "x86_64":
            feats = _darwin_features(arch, _sysctl("-n", "machdep.cpu.features", "machdep.cpu.leaf7_features",
                                                   "machdep.cpu.extfeatures"))
        elif osname == "macos":
            feats = _darwin_features(arch, _sysctl("hw.optional"))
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
