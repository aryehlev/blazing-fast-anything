"""How a C or C++ project is built, and what that means for exactness.

The reference for every kernel is the project's own code compiled by the
project's own compiler at the project's own flags, so this module finds
those, in order:

1. `BFA_CC` / `BFA_CFLAGS` (C++: `BFA_CXX` / `BFA_CXXFLAGS`) in the
   environment: an explicit override;
2. `compile_commands.json` in the project root or `build/`: the entry for
   the file;
3. simple assignments in the root `Makefile` (`CFLAGS ?= -O2`, `CFLAGS = -O2`,
   `CFLAGS += ...`, also CPPFLAGS), with the environment overriding `?=` and
   make's own defaults for CC (cc) and CXX (g++), as make does;
4. `CC` / `CFLAGS` from the environment, else `cc -O2` (`c++ -O2`).

It also reads what the flags do to semantics: -ffast-math and friends
(floating-point results are then not defined by IEEE arithmetic: float
functions are declined), -fwrapv (declined for now), x87 math (declined),
and whether the compiler contracts `a*b+c` into a fused multiply-add at
those flags, which is found out by compiling two probe functions and
reading their assembly (the kernel never fuses, so code the compiler
would fuse is declined).
"""

import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile

FAST_MATH = ("-ffast-math", "-Ofast", "-funsafe-math-optimizations", "-fassociative-math", "-freciprocal-math",
             "-ffinite-math-only", "-fno-signed-zeros", "-ffp-model=fast", "-ffp-model=aggressive",
             "-fapprox-func")
WRAPV = ("-fwrapv", "-fno-strict-overflow", "-ftrapv")
X87 = ("-m32", "-mx32", "-mfpmath=387", "-mfpmath=sse,387", "-mfpmath=both", "-m16")
# Flags kept when clang parses the file (preprocessor and language mode).
PARSE_WITH_ARG = ("-I", "-D", "-U", "-include", "-isystem", "-iquote", "-idirafter", "-imacros")
PARSE_PREFIX = ("-I", "-D", "-U", "-std=", "-isystem", "-iquote", "-idirafter", "-funsigned-char", "-fsigned-char",
                "-ansi", "-fno-exceptions", "-fno-rtti", "-pthread")
FMA = re.compile(r"\b(v?fn?m(add|sub)[0-9]*[a-z]*|fml[as])\b")


def _split(s):
    try:
        return shlex.split(s)
    except ValueError:
        return s.split()


# Variables GNU make defines itself (`make -p`): a Makefile's `CXX ?= c++` keeps g++.
MAKE_DEFAULTS = {"CC": "cc", "CXX": "g++"}


def _make_vars(path):
    """Variable assignments of a Makefile: {name: (op, value)} in order (later ones win, += appends)."""
    out = {}
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            text = fh.read().replace("\\\n", " ")
    except OSError:
        return out
    for line in text.splitlines():
        if line.startswith("\t") or line.lstrip().startswith("#"):
            continue
        m = re.match(r"^\s*(?:override\s+|export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*(\?=|:=|::=|\+=|=)\s*(.*)$", line)
        if not m:
            continue
        name, op, value = m.group(1), m.group(2), m.group(3).split("#")[0].strip()
        if op == "+=" and name in out:
            out[name] = (out[name][0], (out[name][1] + " " + value).strip())
        elif op == "?=" and name in out:
            continue
        else:
            out[name] = (op, value)
    return out


def _expand(value, lookup, depth=0):
    if depth > 8:
        return value
    return re.sub(r"\$[({]([A-Za-z_][A-Za-z0-9_]*)[)}]", lambda m: _expand(lookup(m.group(1)), lookup, depth + 1), value)


class Project:
    def __init__(self, root, cxx=False):
        self.root = root
        self.cxx = cxx
        self._probe = {}
        self._cc_db = None

    # ------------------------------------------------------------ settings
    def _compile_db(self):
        if self._cc_db is None:
            self._cc_db = []
            for d in ("", "build"):
                p = os.path.join(self.root, d, "compile_commands.json")
                if os.path.exists(p):
                    try:
                        with open(p, encoding="utf-8") as fh:
                            self._cc_db = json.load(fh)
                    except (OSError, ValueError):
                        self._cc_db = []
                    break
        return self._cc_db

    def settings(self, rel=None):
        """(compiler argv, flags, where they came from) for one file of the project."""
        cc_var, fl_var = ("CXX", "CXXFLAGS") if self.cxx else ("CC", "CFLAGS")
        env = os.environ
        if env.get("BFA_" + cc_var) or env.get("BFA_" + fl_var):
            return (_split(env.get("BFA_" + cc_var) or ("c++" if self.cxx else "cc")),
                    _split(env.get("BFA_" + fl_var, "")), f"BFA_{cc_var} / BFA_{fl_var}")
        if rel:
            want = os.path.realpath(os.path.join(self.root, rel))
            for e in self._compile_db():
                d = e.get("directory") or self.root
                f = e.get("file") or ""
                if os.path.realpath(os.path.join(d, f)) != want:
                    continue
                args = e.get("arguments") or _split(e.get("command") or "")
                if not args:
                    continue
                cc, flags = [args[0]], []
                skip = False
                for a in args[1:]:
                    if skip:
                        skip = False
                        continue
                    if a in ("-c", "-MD", "-MMD", "-MP", "-M", "-MM"):
                        continue
                    if a in ("-o", "-MF", "-MT", "-MQ"):
                        skip = True
                        continue
                    if os.path.realpath(os.path.join(d, a)) == want:
                        continue
                    if a.startswith("-I") and len(a) > 2 and not os.path.isabs(a[2:]):
                        a = "-I" + os.path.normpath(os.path.join(d, a[2:]))
                    flags.append(a)
                return cc, flags, "compile_commands.json"
        mk = None
        for name in ("GNUmakefile", "makefile", "Makefile"):
            if os.path.exists(os.path.join(self.root, name)):
                mk = os.path.join(self.root, name)
                break
        if mk:
            mv = _make_vars(mk)

            def lookup(n):
                if n in mv:
                    op, v = mv[n]
                    if op == "?=" and n in env:
                        return env[n]
                    if op == "?=" and n in MAKE_DEFAULTS:
                        return MAKE_DEFAULTS[n]  # already defined by make itself: `?=` changes nothing
                    return v
                return env.get(n, MAKE_DEFAULTS.get(n, ""))
            if cc_var in mv or fl_var in mv:
                cc = _expand(lookup(cc_var), lookup) or ("c++" if self.cxx else "cc")
                flags = _expand(lookup("CPPFLAGS"), lookup) + " " + _expand(lookup(fl_var), lookup)
                return _split(cc), _split(flags), os.path.basename(mk)
        cc = env.get(cc_var) or ("c++" if self.cxx else "cc")
        flags = env.get(fl_var)
        return _split(cc), (_split(flags) if flags is not None else ["-O2"]), \
            ("the environment" if flags is not None else "the default (-O2)")

    def parse_flags(self, flags):
        out, take = [], False
        for a in flags:
            if take:
                out.append(a)
                take = False
            elif a in PARSE_WITH_ARG:
                out.append(a)
                take = True
            elif a.startswith(PARSE_PREFIX):
                out.append(a)
        return out

    # ------------------------------------------------------------ semantics
    def semantics(self, cc, flags):
        """{"float": None | reason float code is declined, "int": None | reason, "contract": none|expr|cross}."""
        fs = set(flags)
        out = {"float": None, "int": None, "contract": "none", "probe": ""}
        bad = [f for f in flags if f in FAST_MATH or f.startswith("-ffp-model=fast")]
        if bad:
            out["float"] = f"the project compiles with {' '.join(bad)}, so floating-point results are not IEEE arithmetic"
        x87 = [f for f in flags if f in X87]
        if x87:
            out["float"] = out["int"] = f"the project compiles with {' '.join(x87)} (not the 64-bit ABI the kernels use)"
        wv = [f for f in flags if f in WRAPV]
        if wv:
            out["int"] = f"the project compiles with {' '.join(wv)}, which changes signed overflow (not supported yet)"
        if any(f.startswith("-ffp-contract=off") for f in fs):
            return out
        out["contract"], out["probe"] = self.contraction(cc, flags)
        return out

    def contraction(self, cc, flags):
        key = json.dumps([cc, flags])
        if key in self._probe:
            return self._probe[key]
        src = ("#ifdef __cplusplus\nextern \"C\" {\n#endif\n"
               "double bfa_probe_expr(double a, double b, double c) { return a * b + c; }\n"
               "double bfa_probe_cross(double a, double b, double c) { double t = a * b; return t + c; }\n"
               "#ifdef __cplusplus\n}\n#endif\n")
        keep = [f for f in flags if not f.startswith(("-fsanitize", "-flto", "-g", "-W", "-o", "-c"))]
        with tempfile.TemporaryDirectory(prefix="bfa-c-probe-") as d:
            p = os.path.join(d, "probe.cpp" if self.cxx else "probe.c")
            with open(p, "w") as fh:
                fh.write(src)
            try:
                r = subprocess.run(cc + keep + ["-S", "-o", "-", p], capture_output=True, text=True, errors="replace", timeout=120,
                                   cwd=self.root)
                asm = r.stdout if r.returncode == 0 else ""
            except (OSError, subprocess.TimeoutExpired):
                asm = ""
        if not asm:
            res = ("unknown", "could not compile the contraction probe")
        else:
            parts = re.split(r"^_?bfa_probe_cross:", asm, flags=re.M)
            first = parts[0]
            second = parts[1] if len(parts) > 1 else ""
            if FMA.search(second):
                res = ("cross", "fuses `t = a*b; t + c` into one FMA")
            elif FMA.search(first):
                res = ("expr", "fuses `a*b + c` within an expression into one FMA")
            else:
                res = ("none", "keeps `a*b + c` as two roundings")
        self._probe[key] = res
        return res

    def version(self, cc):
        try:
            r = subprocess.run(cc + ["--version"], capture_output=True, text=True, errors="replace", timeout=60)
            return (r.stdout or r.stderr).splitlines()[0].strip()
        except (OSError, subprocess.TimeoutExpired, IndexError):
            return "?"


def digest(*parts):
    h = hashlib.sha256()
    for p in parts:
        h.update(p if isinstance(p, bytes) else str(p).encode())
        h.update(b"\0")
    return h.hexdigest()


def is_macos():
    return sys.platform == "darwin"
