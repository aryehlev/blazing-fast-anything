#!/usr/bin/env python3
"""BFA runner for C and C++ (test scaffolding: never part of a port).

Speaks the runner protocol of adapters/common/bfa_host.py on the file
descriptors in BFA_RUNNER_FDS. The project's code runs as the project's
compiler builds it: for each function, the adapter sends trampolines
(`harness`), this runner compiles

    #include "<the source file>"
    <trampolines in the kernel ABI>

with the project's compiler and flags into a shared library (cached by
content), and calls the trampolines through ctypes. Native candidates are
shared libraries the engine built (kernel + glue): the trampoline calls the
glue exactly as the port's hook would, and the original when it falls back.

profile and capture build an instrumented copy of the project (each
function renamed and wrapped, in that copy only) and run the workload there.
"""

import ctypes
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))  # adapters/common
sys.path.insert(0, HERE)

import bfa_c_project  # noqa: E402

EXACT = 1 << 53
SKIP = {".git", ".bfa", "node_modules", "target", "_build", "build", ".cache", "CMakeFiles"}
TIME_SRC = """
#define _POSIX_C_SOURCE 200809L
#include <time.h>
#ifdef __cplusplus
extern "C"
#endif
__attribute__((visibility("hidden"))) long long bfa_h_now_ns(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (long long)t.tv_sec * 1000000000LL + (long long)t.tv_nsec;
}
"""
PREAMBLE = """
#include <string.h>
#include <stdlib.h>
#ifdef __cplusplus
extern "C" long long bfa_h_now_ns(void);
#else
long long bfa_h_now_ns(void);
#endif
"""


class CompileError(Exception):
    pass


def f2hex(x):
    return struct.pack(">d", x).hex()


def enc_int(v):
    return v if -EXACT <= v <= EXACT else {"i": str(v)}


def dec_int(j):
    if isinstance(j, bool):
        return int(j)
    if isinstance(j, int):
        return j
    if isinstance(j, float) and j == int(j):
        return int(j)
    if isinstance(j, dict) and "i" in j:
        return int(j["i"])
    raise ValueError(f"not an integer: {j!r}")


def dec_float(j):
    if isinstance(j, dict) and "f" in j:
        return struct.unpack(">d", bytes.fromhex(j["f"]))[0]
    if isinstance(j, (int, float)) and not isinstance(j, bool):
        return float(j)
    raise ValueError(f"not a float: {j!r}")


ELEM = {"f64": ("d", 8), "i32": ("i", 4), "i64": ("q", 8), "u8": ("B", 1)}
RANGE = {"i32": (-(1 << 31), (1 << 31) - 1), "i64": (-(1 << 63), (1 << 63) - 1), "u8": (0, 255)}


def elem_of(t):
    return t[t.index("<") + 1:-1]


class Arg:
    """One argument of a case, in kernel-ABI form."""

    def __init__(self, t, j):
        self.t = t
        self.j = j
        if t.startswith(("slice<", "mut_slice<")):
            e = elem_of(t)
            code, size = ELEM[e]
            if e == "u8" and isinstance(j, dict) and ("b" in j or "ba" in j):
                data = bytes.fromhex(j.get("b", j.get("ba", "")))
                self.form = "b" if "b" in j else "ba"
            else:
                if not isinstance(j, list):
                    raise ValueError(f"{t} argument is not a list")
                vals = [dec_float(x) for x in j] if e == "f64" else [dec_int(x) for x in j]
                if e != "f64":
                    lo, hi = RANGE[e]
                    if any(not lo <= v <= hi for v in vals):
                        raise ValueError(f"{t} element out of range")
                data = struct.pack(f"<{len(vals)}{code}", *vals)
                self.form = "list"
            self.n = len(data) // size
            self.buf = ctypes.create_string_buffer(data, len(data) + 8)
            self.e, self.code, self.size = e, code, size
        elif t == "f64":
            self.v = dec_float(j)
        elif t == "bool":
            if not isinstance(j, bool):
                raise ValueError("bool argument is not a bool")
            self.v = 1 if j else 0
        else:
            v = dec_int(j)
            lo, hi = RANGE["i32" if t == "i32" else "i64"]
            if not lo <= v <= hi:
                raise ValueError(f"{t} argument out of range")
            self.v = v

    def ctypes_args(self):
        if self.t.startswith(("slice<", "mut_slice<")):
            return [ctypes.cast(self.buf, ctypes.c_void_p), ctypes.c_longlong(self.n)]
        if self.t == "f64":
            return [ctypes.c_double(self.v)]
        if self.t == "i32":
            return [ctypes.c_int(self.v)]
        if self.t == "bool":
            return [ctypes.c_ubyte(self.v)]
        return [ctypes.c_longlong(self.v)]

    def value(self):
        """The argument now (after a call), in runner encoding."""
        if not self.t.startswith(("slice<", "mut_slice<")):
            return self.j
        raw = self.buf.raw[:self.n * self.size]
        if self.e == "u8" and self.form != "list":
            return {self.form: raw.hex()}
        vals = struct.unpack(f"<{self.n}{self.code}", raw)
        if self.e == "f64":
            return [{"f": f2hex(v)} for v in vals]
        return [enc_int(v) for v in vals]


def argtypes(types, returns):
    out = []
    for t in types:
        if t.startswith(("slice<", "mut_slice<")):
            out += [ctypes.c_void_p, ctypes.c_longlong]
        elif t == "f64":
            out.append(ctypes.c_double)
        elif t == "i32":
            out.append(ctypes.c_int)
        elif t == "bool":
            out.append(ctypes.c_ubyte)
        else:
            out.append(ctypes.c_longlong)
    if returns != "void":
        out.append(ctypes.c_void_p)
    return out


def read_ret(out, returns):
    raw = out.raw
    if returns == "void":
        return None
    if returns == "f64":
        return {"f": raw[:8][::-1].hex()}
    if returns == "i32":
        return enc_int(struct.unpack("<i", raw[:4])[0])
    if returns == "bool":
        return raw[0] != 0
    return enc_int(struct.unpack("<q", raw[:8])[0])


class CRunner:
    def __init__(self):
        self.root = os.getcwd()
        self.lang = os.environ.get("BFA_C_LANG", "c")
        self.cache = os.environ.get("BFA_C_STATE") or os.path.join(tempfile.gettempdir(), "bfa-c-harness")
        os.makedirs(self.cache, exist_ok=True)
        # The project's functions are to run their own code. Candidates still run (their glue reads the variable
        # too), so the project is compiled without its kernels instead.
        self.own_code = os.environ.pop("BFA_DISABLE", None) == "1"
        self.corpora = {}
        self.cases = {}
        self.libs = {}        # .so path -> CDLL
        self.native = {}      # lib path -> CDLL
        self.current = {}     # (file, symbol) -> CDLL of the latest "current" harness
        self.project = None

    # ------------------------------------------------------------ protocol
    def m_hello(self, p):
        self.root = p.get("root") or self.root
        self.project = bfa_c_project.Project(self.root, self.lang == "c++")
        cc, flags, _ = self.project.settings(None)
        return {"runtime": f"{'C++' if self.lang == 'c++' else 'C'} ({' '.join(cc)})",
                "version": self.project.version(cc)}

    def m_load_corpus(self, p):
        self.corpora[p["id"]] = (p["types"], p["cases"])
        return {"cases": len(p["cases"])}

    def m_drop(self, p):
        self.corpora.pop(p["id"], None)
        self.cases.pop(p["id"], None)
        return {}

    def m_load_cases(self, p):
        self.cases[p["id"]] = p["cases"]
        return {"cases": len(p["cases"])}

    def m_prepare(self, p):
        self.lib_for(p["impl"])
        return {}

    # ------------------------------------------------------------ building
    def tree_stamp(self):
        """What a harness unit may include (its cache key): it is only `#include "<file>"`, so the
        sources count too, or an edited file would run the library built before the edit."""
        out = []
        for dp, dn, fn in os.walk(self.root):
            dn[:] = sorted(d for d in dn if d not in SKIP and not d.startswith("."))
            for f in sorted(fn):
                if f.endswith((".h", ".hpp", ".hh", ".hxx", ".inc", ".def", ".ipp", ".tpp", ".tcc", ".c", ".cc",
                               ".cpp", ".cxx")):
                    p = os.path.join(dp, f)
                    try:
                        st = os.stat(p)
                    except OSError:
                        continue
                    out.append(f"{p}:{st.st_size}:{st.st_mtime_ns}")
        b = os.path.join(self.root, "bfa_native", "_build")
        if os.path.isdir(b):
            for f in sorted(os.listdir(b)):
                with open(os.path.join(b, f), "rb") as fh:
                    out.append(f + ":" + bfa_c_project.digest(fh.read()))
        return "\n".join(out)

    def compile(self, unit, cc, flags, extra_inc=(), tag="h"):
        cxx = self.lang == "c++"
        keep = []
        skip = False
        for a in flags:
            if skip:
                skip = False
                continue
            if a in ("-o", "-MF", "-MT", "-MQ"):
                skip = True
                continue
            if a in ("-c", "-MD", "-MMD", "-MP", "-shared", "-static") or a.startswith(("-fsanitize", "-flto",
                                                                                            "-fprofile", "-Werror")):
                continue
            keep.append(a)
        if self.own_code:
            keep.append("-DBFA_DISABLE")
        key = bfa_c_project.digest(unit, cc, keep, extra_inc, self.tree_stamp(), sys.platform)
        so = os.path.join(self.cache, f"{tag}-{key[:24]}.so")
        if os.path.exists(so):
            return so
        ext = ".cpp" if cxx else ".c"
        d = tempfile.mkdtemp(prefix="bfa-c-", dir=self.cache)
        try:
            src = os.path.join(d, "unit" + ext)
            tsrc = os.path.join(d, "now" + ext)
            with open(src, "w") as fh:
                fh.write(unit)
            with open(tsrc, "w") as fh:
                fh.write(TIME_SRC)
            link = (["-Wl,-dead_strip", "-undefined", "dynamic_lookup"] if sys.platform == "darwin"
                    else ["-Wl,--gc-sections"])
            cmd = (cc + keep + ["-w", "-fPIC", "-shared", "-ffunction-sections", "-fdata-sections",
                                "-fvisibility=hidden"] + [x for i in extra_inc for x in ("-iquote", i)] +
                   ["-o", os.path.join(d, "out.so"), src, tsrc] + link + ["-lm"])
            r = subprocess.run(cmd, cwd=self.root, capture_output=True, text=True, errors="replace", timeout=600)
            if r.returncode != 0:
                raise CompileError(f"compiling the harness failed ({' '.join(cc + keep)}):\n{r.stderr[-1500:]}")
            os.replace(os.path.join(d, "out.so"), so)
        finally:
            shutil.rmtree(d, ignore_errors=True)
        return so

    def status_code(self, file):
        kj = os.path.join(self.root, "bfa_native", "kernels.json")
        out = []
        try:
            with open(kj) as fh:
                ks = json.load(fh).get("kernels") or []
        except (OSError, ValueError):
            ks = []
        ext = 'extern "C" ' if self.lang == "c++" else ""
        key = re.sub(r"[^A-Za-z0-9_]", "_", file.replace(os.sep, "/"))
        for k in ks:
            if k.get("file") != file:
                continue
            sym = k["symbol"]
            stats = "bfa_stats_" + k["ext"].lstrip("_")
            out.append(f"""
{ext}__attribute__((visibility("default"))) int bfa_h_status_{sym}(long long *o) {{
#ifdef BFA_NATIVE_{sym}
    if (!BFA_CURRENT_{key}) {{ o[0] = 3; return 0; }}
    if (!(BFA_NATIVE_{sym})) {{ o[0] = 2; return 0; }}
    {stats}(o + 1);
    o[0] = 1;
#else
    o[0] = 0;
#endif
    return 0;
}}
""")
        return "".join(out)

    def lib_for(self, impl, harness=True):
        """The harness library for impl (reference / native / current: the file as it is; source: a variant)."""
        file = impl["file"]
        path = os.path.join(self.root, file)
        extra = ()
        if impl.get("kind") == "source":
            with open(path, encoding="utf-8", errors="replace") as fh:
                lines = re.findall(r"[^\n]*\n|[^\n]+", fh.read())
            a, b = impl["line"], impl["end_line"]
            src = impl["source"]
            if not src.endswith("\n"):
                src += "\n"
            text = "".join(lines[:a - 1]) + src + "".join(lines[b:])
            d = os.path.join(self.cache, "variants")
            os.makedirs(d, exist_ok=True)
            vpath = os.path.join(d, bfa_c_project.digest(text, path)[:20] + "_" + os.path.basename(file))
            with open(vpath, "w") as fh:
                fh.write(text)
            include, extra = vpath, (os.path.dirname(path),)
        else:
            include = path
        unit = f'#include "{include}"\n' + PREAMBLE + (impl.get("harness") or "") + self.status_code(file)
        so = self.compile(unit, impl["cc"], impl["cflags"], extra)
        if so not in self.libs:
            self.libs[so] = ctypes.CDLL(so)
        lib = self.libs[so]
        if impl.get("kind") in ("current", "source"):
            self.current[file] = lib
        return lib

    def glue_for(self, impl):
        lib = impl["lib"]
        if lib not in self.native:
            self.native[lib] = ctypes.CDLL(lib)
        return ctypes.cast(getattr(self.native[lib], impl["glue"]), ctypes.c_void_p).value

    # ------------------------------------------------------------ running
    def call(self, lib, impl, types, case, glue=None):
        """One call: (outcome, args)."""
        returns = impl["returns"]
        sym = impl["symbol"]
        try:
            args = [Arg(t, j) for t, j in zip(types, case)]
            if len(case) != len(types):
                raise ValueError("wrong number of arguments")
        except (ValueError, KeyError, struct.error) as e:
            return {"ret": None, "mut": [], "error": "ValueError", "fallback": False, "detail": str(e)}, None
        out = ctypes.create_string_buffer(16)
        cargs = [a for x in args for a in x.ctypes_args()] + ([ctypes.cast(out, ctypes.c_void_p)]
                                                             if returns != "void" else [])
        if glue is not None:
            fn = getattr(lib, f"bfa_h_nat_{sym}")
            fn.argtypes = [ctypes.c_void_p] + argtypes(types, returns)
            fn.restype = ctypes.c_int
            st = fn(ctypes.c_void_p(glue), *cargs)
        else:
            fn = getattr(lib, f"bfa_h_ref_{sym}")
            fn.argtypes = argtypes(types, returns)
            fn.restype = ctypes.c_int
            st = fn(*cargs)
        if st == 2:
            return {"ret": None, "mut": [], "error": "ValueError", "fallback": False}, args
        return {"ret": read_ret(out, returns), "mut": [], "error": None, "fallback": st == 1}, args

    def m_execute(self, p, item):
        impl = p["impl"]
        types, cases = self.corpora[p["id"]]
        lib = self.lib_for(impl)
        glue = self.glue_for(impl) if impl.get("kind") == "native" else None
        for i in range(p.get("start") or 0, len(cases)):
            o, args = self.call(lib, impl, types, cases[i], glue)
            if args is not None:
                o["mut"] = [a.value() for a in args if a.t.startswith("mut_")]
            item(o)
        return {}

    def m_bench(self, p):
        impl = p["impl"]
        types, cases = self.corpora[p["id"]]
        lib = self.lib_for(impl)
        glue = self.glue_for(impl) if impl.get("kind") == "native" else None
        sym, returns = impl["symbol"], impl["returns"]
        fn = getattr(lib, f"bfa_h_bench_{sym}")
        fn.argtypes = [ctypes.c_void_p, ctypes.c_longlong] + argtypes(types, returns)
        fn.restype = ctypes.c_longlong
        inner = int(p.get("inner") or 1)
        total = 0
        for case in cases:
            try:
                args = [Arg(t, j) for t, j in zip(types, case)]
            except (ValueError, KeyError, struct.error):
                continue
            out = ctypes.create_string_buffer(16)
            cargs = [a for x in args for a in x.ctypes_args()] + ([ctypes.cast(out, ctypes.c_void_p)]
                                                                 if returns != "void" else [])
            total += fn(ctypes.c_void_p(glue) if glue else None, inner, *cargs)
        return {"ns": total}

    def stats(self, lib, sym):
        fn = getattr(lib, f"bfa_h_status_{sym}", None)
        if fn is None:
            return None
        o = (ctypes.c_longlong * 4)()
        fn.argtypes = [ctypes.c_void_p]
        fn(ctypes.cast(o, ctypes.c_void_p))
        return list(o)

    def m_run_cases(self, p, item):
        impl = p["impl"]
        cases = self.cases[p["id"]]
        types = impl["types"]
        sym = impl["symbol"]
        try:
            lib = self.lib_for(impl)
        except CompileError as e:
            for _ in range(p.get("start") or 0, min(p.get("end") or len(cases), len(cases))):
                item({"ret": None, "mut": [], "error": "CompileError", "fallback": False, "detail": str(e)[:300]})
            return {"native": None}
        for i in range(p.get("start") or 0, min(p.get("end") or len(cases), len(cases))):
            before = self.stats(lib, sym)
            o, args = self.call(lib, impl, types, cases[i])
            after = self.stats(lib, sym)
            if before and after and before[0] == 1:
                o["fallback"] = after[2] > before[2]
            o["mut"] = [a.value() for a in args] if args is not None else list(cases[i])
            item(o)
        return {"native": self.kernel_status(sym, lib)}

    def kernel_status(self, sym, lib):
        st = self.stats(lib, sym) if lib is not None else None
        if st is None:
            return {"state": "not imported", "calls": 0, "fallbacks": 0}
        state = {0: "not built, or edited since its kernel was verified", 2: "unsupported-cpu",
                 3: "edited since bfa_native/build.py ran"}.get(st[0])
        if state is None:
            state = "disabled" if st[3] == 2 else "native"
        return {"state": state, "calls": st[1], "fallbacks": st[2]}

    def m_native_status(self, p):
        kj = os.path.join(self.root, "bfa_native", "kernels.json")
        if not os.path.exists(kj):
            return {"present": False, "imported": False, "kernels": {}}
        with open(kj) as fh:
            ks = json.load(fh).get("kernels") or []
        out = {}
        for k in ks:
            lib = self.current.get(k["file"])
            if lib is None:
                try:
                    spec = self.spec_for(k)
                    lib = self.lib_for(spec) if spec else None
                except CompileError:
                    lib = None
            out[k["function"]] = self.kernel_status(k["symbol"], lib)
        return {"present": True, "imported": bool(self.current), "kernels": out}

    def spec_for(self, k):
        cj = os.path.join(self.root, "bfa_native", k["dir"], "contract.json")
        try:
            with open(cj) as fh:
                c = json.load(fh)
        except (OSError, ValueError):
            return None
        a = c.get("adapter") or {}
        return {"kind": "current", "file": k["file"], "cc": a["c"]["cc"], "cflags": a["c"]["cflags"],
                "harness": "", "symbol": k["symbol"]}

    # ------------------------------------------------------------ workloads
    def m_profile(self, p):
        import bfa_c_probe
        return bfa_c_probe.profile(self, p)

    def m_capture(self, p):
        import bfa_c_probe
        return bfa_c_probe.capture(self, p)


def main():
    fds = os.environ.get("BFA_RUNNER_FDS")
    if fds:
        rfd, wfd = (int(x) for x in fds.split(","))
        rin = os.fdopen(rfd, "r")
        wout = os.fdopen(wfd, "w", buffering=1)
    else:
        rin, wout = sys.stdin, sys.stdout
    os.dup2(2, 1)
    r = CRunner()
    for line in rin:
        if not line.strip():
            continue
        req = json.loads(line)
        rid = req.get("id")
        method = req.get("method", "")
        params = req.get("params") or {}

        def item(x, rid=rid):
            wout.write(json.dumps({"id": rid, "item": x}) + "\n")
        try:
            fn = getattr(r, "m_" + method, None)
            if fn is None:
                raise AttributeError(f"unknown method {method!r}")
            res = fn(params, item) if method in ("execute", "run_cases") else fn(params)
            wout.write(json.dumps({"id": rid, "result": res}) + "\n")
        except Exception as e:  # noqa: BLE001
            wout.write(json.dumps({"id": rid, "error": f"{type(e).__name__}: {e}"}) + "\n")
            traceback.print_exc(file=sys.stderr)
        wout.flush()


if __name__ == "__main__":
    main()
