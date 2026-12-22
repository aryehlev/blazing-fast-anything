"""The C-family language adapter (protocol v1), shared by the C pack
(adapters/c) and the C++ pack (adapters/cpp): each is a subclass of
CFamilyAdapter that sets its name, extensions and compiler.

Parsing is clang's (bfa_c_front: a JSON AST of one function at a time),
build settings are the project's own (bfa_c_project: compile_commands.json,
the Makefile, or CC/CFLAGS and CXX/CXXFLAGS), the kernel is the shared
lowering's assembly and the boundary glue is assembly too (bfa_c_glue). The
reference is the project's code compiled by the project's compiler at the
project's flags: the runner (runner.py, a Python harness program, never
shipped) compiles a small trampoline unit that #includes the source file into
a shared library and calls the function through ctypes.

Function ids: `<path without extension, / as .>.<namespaces>.<name>`, e.g.
`kernels.close_pairs` for close_pairs in kernels.c, `src.geo.mesh.area` for
geo::mesh::area in src/geo.cpp.

A port adds two kinds of `bfa:native` blocks to the source file, nothing
else: one after the file's #includes that includes
`bfa_native/_build/<file>.h` when it exists (`__has_include`), and one at
the top of each ported function that calls the kernel through its glue and
returns on success. `python3 bfa_native/build.py` (port/build.py) writes
that header: the verified kernel and glue assembly as a top-level `__asm__`
block plus their prototypes, so the kernel is compiled into the project's
own build without touching its build files. Without the header (not built,
another platform, -DBFA_DISABLE, BFA_DISABLE=1 at run time, or a CPU without
the kernel's extensions) the function runs its own code.

So does an edited function: build.py leaves out the kernel of a function that
no longer reads as it did when it was verified, and a source file edited
after build.py ran (its __TIMESTAMP__ says so) uses no kernel until build.py
has looked at it again. What a kernel has built in from elsewhere, the
project's macros and typedefs, the hook compares at compile time.
"""

import hashlib
import json
import os
import re
import subprocess
import sys
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))  # adapters/common
sys.path.insert(0, HERE)

import bfa_edits  # noqa: E402
import bfa_host  # noqa: E402
import bfa_mutate  # noqa: E402
import bfa_c_front as front  # noqa: E402
import bfa_c_glue  # noqa: E402
import bfa_c_project  # noqa: E402

SKIP_DIRS = {".git", ".bfa", "bfa_native", "node_modules", "build", "_build", "target", "test", "tests", "vendor",
             "third_party", "external", "deps", ".cache", "CMakeFiles", "dist", "out", "bench", "benchmarks",
             "examples"}

# Short comment lines: clang-format wraps long ones, and leaves what is between its two marks alone.
DECL_BEGIN = "--- bfa:native (BFA: the native kernels of this file) ---"
DECL_ABOUT = ["The verified kernels, as bfa_native/build.py writes them. Run that again after",
              "editing this file: until then its functions run their own code. Delete this",
              "block and the ones in the functions to stop using the kernels."]
FN_BEGIN = "--- bfa:native (BFA: run the native kernel) ---"
FN_ABOUT = ["An edited function runs its own code until it is ported again."]
END = "--- end bfa:native ---"


def blank_hooks(text):
    """The text with every bfa:native block blanked (newlines kept): what the function was."""
    lines = text.split("\n")
    i = 0
    while i < len(lines):
        if "--- bfa:native" in lines[i]:
            j = i
            while j < len(lines) and END not in lines[j]:
                j += 1
            if j < len(lines):
                for k in range(i, j + 1):
                    lines[k] = ""
                i = j
        i += 1
    return "\n".join(lines)


def first_branches(text):
    """The text with the other branches of every #if blanked out: the braces of one branch match."""
    out, open_ifs = [], []      # of each: whether its branch is blanked out, and whether the next ones are
    for line in text.splitlines(keepends=True):
        m = re.match(r"\s*#\s*(ifn?(?:def)?|elif(?:n?def)?|else|endif)\b\s*(0?)", line)
        word = m[1] if m else ""
        if word.startswith("if"):
            open_ifs.append([m[2] == "0", m[2] != "0"])
        elif word == "endif":
            del open_ifs[-1:]
        elif word and open_ifs:
            open_ifs[-1][0] = open_ifs[-1][1]
        out.append(line if m or not any(x[0] for x in open_ifs) else re.sub(r"[^\r\n]", " ", line))
    return "".join(out)


def lambda_bodies(t, f):
    """Where the bodies of the lambdas in the function `f` of a text begin."""
    k, end, out = f.body[0], f.body[1], []
    while k < end:
        k += 1
        if t.text(k) != "[":
            continue
        last = t.text(k - 1)
        if t.text(k + 1) == "[":        # an attribute
            k = t.mate[k]
        elif not (t.is_word(k - 1) and last not in ("return", "co_return", "co_yield", "co_await", "else", "do")
                  or last in (")", "]", ">") or last in ("&", "&&") and t.text(k - 2) == "auto"):
            j = t.mate[k] + 1
            words = set()
            while j < end and t.text(j) not in ("{", "}", ")", "]", ";", ","):
                words.add(t.text(j))
                j = t.mate.get(j, j) + 1
            if t.text(j) == "{" and not words & {"constexpr", "consteval"}:
                out.append(t.toks[j].start)
    return out


def source_id(contract):
    """Ties a hook to the kernel of the function it was made for: _build may still hold an older one
    (port/build.py computes the same number from contract.json)."""
    c = (contract.get("adapter") or {}).get("c", {})
    text = contract["source"] + json.dumps([c.get("macros") or {}, c.get("types") or {}], sort_keys=True)
    return f"0x{zlib.crc32(text.encode('utf-8', 'replace')):08x}u"


def header_key(rel):
    """Names the header of a source file: _build/<key>.h (port/build.py does the same)."""
    return re.sub(r"[^A-Za-z0-9_]", "_", rel.replace(os.sep, "/"))


def symbol_for(function_id):
    s = re.sub(r"[^0-9A-Za-z_]", "_", function_id)
    if s != function_id.replace(".", "_"):
        s += "_" + hashlib.sha1(function_id.encode()).hexdigest()[:6]
    return "bfa_" + s


class CFamilyAdapter(bfa_host.HostAdapter):
    """Subclasses set NAME, DISPLAY, CXX (C++ semantics, clang++ and CXX/CXXFLAGS) and EXTS."""
    NAME = "c"
    DISPLAY = "C"
    VERSION = "0.1.0"
    CXX = False
    EXTS = (".c",)
    CAPABILITIES = ["discover", "inspect", "lower", "glue", "execute", "bench", "domain_guards", "port",
                    "port_hook", "replay", "plant", "profile", "capture"]

    def __init__(self):
        super().__init__()
        self.project = None
        self.scanned = {}   # rel -> (mtime, size, text, [defs])
        self.index = {}     # function id -> (rel, def)
        self.dumps = {}     # (rel, digest, qual) -> decl

    # -- language settings (C++ overrides)
    def comment(self, s):
        return f"/* {s} */"

    def clang(self):
        return [os.environ.get("BFA_CLANG", "clang")]

    def runner_argv(self):
        return [sys.executable, os.path.join(HERE, "runner.py")]

    def initialize(self, root, state_dir=None, pin_cpu=None, **kw):
        self.project = bfa_c_project.Project(os.path.realpath(root), self.CXX)
        os.environ["BFA_C_STATE"] = os.path.join(os.path.abspath(state_dir or os.path.join(root, ".bfa")),
                                                 "c-harness")
        os.environ["BFA_C_LANG"] = "c++" if self.CXX else "c"
        return super().initialize(root, state_dir, pin_cpu, **kw)

    def glue_flags(self):
        if sys.platform == "darwin":
            return {"ldflags": []}
        return {"ldflags": ["-Wl,-Bsymbolic"]}

    # -- source
    def _files(self):
        for dirpath, dirnames, filenames in os.walk(self.root):
            dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")
                                 and not d.startswith("cmake-build"))
            for name in sorted(filenames):
                if name.endswith(self.EXTS) and not name.startswith("test_") and "_test." not in name:
                    yield os.path.relpath(os.path.join(dirpath, name), self.root)

    def _scan(self, rel):
        path = os.path.join(self.root, rel)
        st = os.stat(path)
        hit = self.scanned.get(rel)
        if hit and hit[0] == st.st_mtime_ns and hit[1] == st.st_size:
            return hit
        with open(path, encoding="utf-8", errors="replace") as fh:
            text = blank_hooks(fh.read())
        hit = (st.st_mtime_ns, st.st_size, text, front.scan_functions(text))
        self.scanned[rel] = hit
        return hit

    @staticmethod
    def module_of(rel):
        return os.path.splitext(rel)[0].replace(os.sep, "/").replace("/", ".")

    def functions(self):
        out = []
        self.index = {}
        for rel in self._files():
            try:
                _, _, _, defs = self._scan(rel)
            except (OSError, UnicodeDecodeError):
                continue
            for d in defs:
                fid = ".".join([self.module_of(rel)] + d["ns"] + [d["name"]])
                if fid in self.index:
                    continue
                self.index[fid] = (rel, d)
                out.append({"function": fid, "file": rel, "line": d["line"]})
        return out

    def _find(self, function):
        if function not in self.index:
            self.functions()
        if function not in self.index:
            raise ValueError(f"no function {function!r} in the project (ids: <file path without extension, "
                             "/ as .>.<namespaces>.<name>, e.g. kernels.dot)")
        rel, _ = self.index[function]
        _, _, text, defs = self._scan(rel)
        want = function.split(".")[-1]
        for d in defs:
            if ".".join([self.module_of(rel)] + d["ns"] + [d["name"]]) == function:
                if sum(1 for x in defs if x["qual"] == d["qual"]) > 1:
                    raise ValueError(f"{function}: overloaded ({sum(1 for x in defs if x['qual'] == d['qual'])} "
                                     "definitions); not supported")
                return rel, text, d
        raise ValueError(f"{want} is no longer defined in {rel}")

    def build_settings(self, rel):
        cc, flags, origin = self.project.settings(rel)
        return cc, flags, origin

    def _decl(self, rel, text, d, cc, flags):
        key = (rel, bfa_c_project.digest(text, cc, flags), d["qual"])
        if key not in self.dumps:
            objs = front.run_clang(self.clang(), self.project.parse_flags(flags), os.path.join(self.root, rel),
                                   d["qual"], self.root, self.CXX, text=text)
            found = None
            for o in objs:
                if o.get("kind") not in ("FunctionDecl",) or o.get("name") != d["name"]:
                    continue
                if not any(k.get("kind") == "CompoundStmt" for k in front.kids(o)):
                    continue
                loc = o.get("loc") or {}
                loc = loc.get("expansionLoc", loc)
                if "includedFrom" in loc or loc.get("file", "<stdin>") != "<stdin>":
                    continue  # a definition in a header this file includes
                at = loc.get("offset")
                if at is not None and text[at:at + len(d["name"])] == d["name"]:
                    found = o
            if found is None:
                raise front.Unsupported(f"clang found no definition of {d['qual']} in {rel} (a macro, or code "
                                        "the preprocessor skips?)")
            self.dumps[key] = found
        return self.dumps[key]

    def preprocess(self, rel, text, cc, flags, *options):
        """What the project's own preprocessor makes of `text`, read as the file `rel`."""
        cmd = list(cc) + self.project.parse_flags(flags) + [
            "-iquote", os.path.dirname(os.path.join(self.root, rel)), "-E", *options, "-x", "c++" if self.CXX else "c",
            "-"]
        try:
            r = subprocess.run(cmd, input=text, capture_output=True, encoding="utf-8", errors="replace", timeout=120,
                               cwd=self.root)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise front.Unsupported(f"cannot read the macros it uses: {e}")
        if r.returncode != 0:
            raise front.Unsupported(f"cannot read the macros it uses: {r.stderr[-300:]}")
        return r.stdout

    def macro_checks(self, rel, text, start, code, cc, flags):
        """{use: its expansion} for the project's macros the function uses: the kernel has them built in, so
        the hook compares them (in the project's own compiler) with these. A macro with parameters is used
        with names nothing else has: `SQUARE(bfa_a)`."""
        used = set(re.findall(r"[A-Za-z_]\w*", code))
        before, after = text[:start], text[start:]
        macros, system = {}, False
        for line in self.preprocess(rel, f"{before}\nbfa_here\n{after}", cc, flags, "-dD").split("\n"):
            if line == "bfa_here":
                break
            m = re.match(r'#(?:line)? \d+ "(.*)"([ \d]*)$', line)
            if m:
                system = m.group(1) == "<built-in>" or "3" in m.group(2).split()
            m = re.match(r"#\s*(define|undef)\s+(\w+)(\([^)]*\))?", line)
            if m and m.group(1) == "define" and m.group(2) in used and not system:
                macros[m.group(2)] = m.group(3)
            elif m:
                macros.pop(m.group(2), None)
        uses = []
        for name, params in sorted(macros.items()):
            n = len([p for p in params[1:-1].split(",") if p.strip()]) if params else 0
            uses.append(name + (f"({', '.join('bfa_' + chr(97 + i % 26) for i in range(n))})" if params else ""))
        if not uses:
            return {}
        probe = ("#define BFA_STR_(...) #__VA_ARGS__\n#define BFA_STR(...) BFA_STR_(__VA_ARGS__)\n"
                 + "".join(f"bfa_macro_{i} BFA_STR({u})\n" for i, u in enumerate(uses)))
        out = self.preprocess(rel, f"{before}\n{probe}{after}", cc, flags, "-P")
        got = dict(re.findall(r'bfa_macro_(\d+)\s+("(?:[^"\\\n]|\\.)*")', out))
        if len(got) != len(uses):
            raise front.Unsupported("cannot read the macros it uses")
        return {u: got[str(i)] for i, u in enumerate(uses)}

    # -- contracts
    def analyze(self, function):
        rel, text, d = self._find(function)
        cc, flags, origin = self.build_settings(rel)
        end_line = text.count("\n", 0, d["close"]) + 1
        with open(os.path.join(self.root, rel), encoding="utf-8", errors="replace") as fh:
            real = bfa_host.split_lines(fh.read(), keepends=True)
        source = bfa_host.strip_hooks("".join(real[d["line"] - 1:end_line]))
        try:
            open_line = text.count("\n", 0, d["open"])
            rest = front.blank_code(text)[d["open"] + 1:].split("\n", 1)[0]
            if rest.strip():
                raise front.Unsupported("the body's `{` is not the last thing on its line, so the port cannot "
                                        "insert its hook there (move the first statement to the next line)")
            decl = self._decl(rel, text, d, cc, flags)
            sem = self.project.semantics(cc, flags)
            code = front.blank_code(text)[d["start"]:d["close"]]
            py, line_map, params, cparams, returns, extra = front.analyze(decl, text, code, sem, self.CXX, d["line"])
            macros = self.macro_checks(rel, text, d["start"], code, cc, flags)
        except front.Unsupported as e:
            raise ValueError(f"{function}: {e}")
        groups = []
        for p in params:
            if p["role"] == "len" and len(p["group"]) > 1:
                groups.append([q["py"] for q in params if q["role"] == "slice" and q.get("group_first") ==
                               p["group_first"]])
        # Arrays indexed by a loop over another array's length: one length group (their own lengths
        # stay separate parameters; the glue and the harness compare them).
        seqs = [p["py"] for p in params if p["role"] == "slice"]
        grouped = {n for g in groups for n in g}
        coupled = [g for g in front.coupled_lengths(py, seqs) if not set(g) <= grouped]
        sym = symbol_for(function)
        facts = self.language_facts(params, returns, extra, cc, flags, origin, sem)
        for g in coupled:
            facts.append({
                "id": "inferred.c.coupled_length." + "_".join(g), "provenance": "inferred", "precondition": True,
                "text": f"{', '.join(g)} are indexed by the same loop counter, bounded by one of their lengths: "
                        f"the {self.DISPLAY} function is only defined when the others are at least that long, so "
                        "the kernel is used when they have equal length and the original runs otherwise."})
        mut = [p["py"] for p in params if p["role"] == "slice" and p["mut"]]
        facts.append({
            "id": "inferred.pure", "provenance": "inferred", "precondition": True,
            "text": "Reads only its parameters and locals (no globals, no calls except sqrt/fabs/floor/ceil/trunc/"
                    "fmod/abs); " + (f"writes only elements of {mut}" if mut else "writes nothing")
                    + "; performs no I/O and keeps no state between calls."})
        seq_doc = [f"`{p['name']}` with length `{next(q['name'] for q in params if q['role'] == 'len' and q['group_first'] == p['group_first'])}`"
                   for p in params if p["role"] == "slice" and "cxx" not in p]
        if seq_doc:
            facts.append({
                "id": "inferred.c.array_length", "provenance": "inferred", "precondition": True,
                "text": "Array convention: " + ", ".join(seq_doc) + " — each pointer addresses that many elements "
                        "(the original reads the same ones; the glue checks the length is in [0, 2**56) and the "
                        "pointer is not NULL unless the length is 0)."})
        return {
            "function": function,
            "language": self.NAME,
            "symbol": sym,
            "params": cparams,
            "returns": returns,
            "facts": facts,
            "equal_len": groups + coupled,
            "source": source,
            "adapter": {
                "file": rel,
                "module": self.module_of(rel),
                "qualname": d["qual"].replace("::", "."),
                "py": py,
                "consts": {},
                "line_map": {str(k): v for k, v in line_map.items()},
                "line": d["line"],
                "end_line": end_line,
                "c_groups": groups + coupled,
                "c_coupled": coupled,
                "c": {
                    "name": d["name"],
                    "call": d["qual"],
                    "ret_kind": extra["ret_kind"],
                    "params": [{k: v for k, v in p.items() if k not in ("id", "group_first")} |
                               ({"group_first": next(q["name"] for q in params if q["id"] == p["group_first"])}
                                if "group_first" in p else {}) for p in params],
                    "open_line": open_line + 1,
                    "macros": macros,
                    "types": extra["types"],
                    "cc": cc,
                    "cflags": flags,
                    "flags_from": origin,
                },
            },
        }

    def language_facts(self, params, returns, extra, cc, flags, origin, sem):
        facts = []

        def add(i, text):
            facts.append({"id": i, "provenance": "language", "text": text})
        kinds = {p.get("kind") or p.get("elem") for p in params} | {extra["ret_kind"]}
        lang = self.DISPLAY
        add(f"lang.{self.NAME}.ub_fallback",
            f"Signed overflow, division by zero, INT_MIN / -1, shifts by the width or more and indexing outside "
            f"an array are undefined behaviour in {lang}: the kernel returns BFA_FALLBACK wherever the original "
            "would reach one, so the original decides what happens.")
        if kinds & {"i32", "i64", "u32", "u64", "u8"}:
            add(f"lang.{self.NAME}.int_semantics",
                "int is 32 bits and long 64 (LP64); `/` and `%` truncate toward zero; unsigned int wraps modulo "
                "2**32; size_t / unsigned long values stay exact below 2**63 and fall back above; conversions to "
                "int wrap (as GCC and clang define them); float-to-integer conversions truncate and fall back "
                "out of range.")
        if "f64" in kinds or extra.get("float_ops"):
            add(f"lang.{self.NAME}.float_binary64",
                f"double is IEEE-754 binary64 with FLT_EVAL_METHOD 0: one rounding per operation, no "
                f"reassociation, no flush-to-zero. The project's compiler ({' '.join(cc)} {' '.join(flags)}, from "
                f"{origin}) {sem['probe'] or 'is not asked about contraction (-ffp-contract=off)'}; the kernel never "
                "fuses. Results must be bit-identical, including -0.0 and NaN.")
        if any(p["role"] == "slice" for p in params):
            add(f"lang.{self.NAME}.aliasing",
                f"Arrays may alias in {lang}: the glue runs the original when an array the kernel writes overlaps "
                "another array argument.")
        if any(p["role"] == "slice" and p.get("mut") for p in params):
            add(f"lang.{self.NAME}.fallback_transactional",
                "The glue copies the arrays the kernel writes before calling it and copies them back when it "
                "returns BFA_FALLBACK, so the original always starts from the untouched arguments.")
        return facts

    def make_glue(self, contract, ext_name, target):
        return bfa_c_glue.generate(contract, ext_name, target)

    # -- harness (runner side): trampolines in the kernel ABI around the C function
    def harness(self, contract):
        """C (or C++) text appended to `#include "<the source file>"`: bfa_h_ref_<sym> and
        bfa_h_nat_<sym> call the function (the latter through the glue first, exactly as the
        port's hook does) with arguments in the kernel ABI, bfa_h_bench_<sym> times calls."""
        c = contract["adapter"]["c"]
        sym = contract["symbol"]
        cxx = self.CXX
        params = c["params"]
        abi, gl, prep, call, hook, after, checks, restore = [], [], [], [], [], [], [], []
        by_name = {p["name"]: p for p in params}
        for p in params:
            py = p["py"]
            if p["role"] == "slice":
                s_, n_ = f"s_{py}", f"n_{py}"
                abi += [("const void *", s_), ("long long", n_)]
                gl += ["const void *", "long long"]
                cont = p.get("cxx")
                if cont in ("vector", "span"):
                    t = p["ctype"].replace("&", "").strip()
                    if t.startswith("const "):
                        t = t[6:]
                    et = re.sub(r"^.*?(vector|span)<\s*", "", t).rsplit(">", 1)[0]
                    et = re.sub(r",.*$", "", et).strip()
                    raw = et if et.startswith("const ") or not p["mut"] and cont == "span" else et
                    if cont == "vector":
                        prep.append(f"std::vector<{et}> c_{py}((const {et} *){s_}, (const {et} *){s_} + {n_});")
                        if p["mut"]:
                            after.append(f"if ({n_}) memcpy((void *){s_}, c_{py}.data(), (size_t){n_} * sizeof({et}));")
                            restore.append((f"(void *)c_{py}.data()", n_, et))
                    else:
                        prep.append(f"{t} c_{py}(({raw} *){s_}, (size_t){n_});")
                        if p["mut"]:
                            restore.append((f"(void *){s_}", n_, et))
                    call.append(f"c_{py}")
                    hook += [f"c_{py}.data()", f"(long long)c_{py}.size()"]
                else:
                    prep.append(f"{p['ctype']} c_{py} = ({p['ctype']}){s_};")
                    if p["mut"]:
                        et = {"f64": "double", "i32": "int", "i64": "long long", "u8": "unsigned char"}[p["elem"]]
                        restore.append((f"(void *){s_}", n_, et))
                    call.append(f"c_{py}")
                    ln = next(q for q in params if q["role"] == "len" and q["group_first"] == p["group_first"])
                    hook += [f"c_{py}", f"(long long)c_{ln['name']}"]
            elif p["role"] == "len":
                first = by_name[p["group_first"]]
                prep.append(f"{p['ctype']} c_{p['name']} = ({p['ctype']})n_{first['py']};")
                for q in params:
                    if q["role"] == "slice" and q.get("group_first") == p["group_first"] and q is not first:
                        checks.append(f"if (n_{q['py']} != n_{first['py']}) return 2;")
                call.append(f"c_{p['name']}")
            else:
                k = p["kind"]
                abi.append(("unsigned char" if k == "bool" else front.ABI_C[k], f"v_{py}"))
                gl.append(front.ABI_C[k])
                prep.append(f"{p['ctype']} c_{py} = ({p['ctype']})v_{py};")
                call.append(f"c_{py}")
                hook.append(f"c_{py}" if k in ("f64", "i32") else f"(int)c_{py}" if k == "bool"
                            else f"(long long)c_{py}")
        for g in contract["adapter"].get("c_coupled") or []:
            checks += [f"if (n_{b} != n_{g[0]}) return 2;" for b in g[1:]]
        rk = c["ret_kind"]
        if rk:
            abi.append(("void *", "out"))
            gl.append("void *")
        fp = f"bfa_h_fp_{sym}"
        qual = c["call"]
        fpdecl = (f"static decltype(&{qual}) volatile {fp} = &{qual};" if cxx
                  else f"static __typeof__({qual}) *volatile {fp} = {qual};")
        args = ", ".join(call)
        if rk:
            oc = front.OUT_C[rk]
            store = ("*(unsigned char *)out = (unsigned char)(bfa_v ? 1 : 0);" if rk == "bool"
                     else f"*({oc} *)out = ({oc})bfa_v;")
            ret_t = f"decltype({fp}({args}))" if cxx else f"__typeof__({fp}({args}))"
            run_ref = f"{{ {ret_t} bfa_v = {fp}({args}); {store} }}"
            run_nat = (f"{{ {oc} bfa_r; if (((bfa_h_glue_{sym})g)({', '.join(hook + ['&bfa_r'])}) == 0) "
                       f"{{ {ret_t} bfa_v = ({ret_t})bfa_r; {store} bfa_ok = 1; }} }}")
        else:
            run_ref = f"{fp}({args});"
            run_nat = f"{{ if (((bfa_h_glue_{sym})g)({', '.join(hook)}) == 0) bfa_ok = 1; }}"
        run = f"bfa_ok = 0; if (g) {run_nat} if (!bfa_ok) {run_ref}"
        decl = ", ".join(f"{t} {n}" if not t.endswith("*") else f"{t}{n}" for t, n in abi)
        names = ", ".join(n for _, n in abi)
        ext = 'extern "C" ' if cxx else ""
        vis = '__attribute__((visibility("default"))) '
        pre = "\n    ".join(checks + prep)
        aft = "\n    ".join(after)
        if restore:
            bk = "\n    ".join(f"size_t bfa_sz{i} = (size_t){n} * sizeof({et}); void *bfa_bk{i} = malloc(bfa_sz{i} + 1);"
                              f" if (bfa_sz{i}) memcpy(bfa_bk{i}, {ptr}, bfa_sz{i});"
                              for i, (ptr, n, et) in enumerate(restore))
            rs = " ".join(f"if (bfa_sz{i}) memcpy({ptr}, bfa_bk{i}, bfa_sz{i});" for i, (ptr, n, et) in enumerate(restore))
            loop = (f"for (it = 0; it < inner; it++) {{ {rs} t0 = bfa_h_now_ns(); {run} t1 = bfa_h_now_ns(); "
                    f"total += t1 - t0; }}\n    {rs}\n    " + " ".join(f"free(bfa_bk{i});" for i in range(len(restore))))
        else:
            bk = ""
            loop = (f"t0 = bfa_h_now_ns();\n    for (it = 0; it < inner; it++) {{ {run} __asm__ __volatile__(\"\" ::: \"memory\"); }}"
                    f"\n    total = bfa_h_now_ns() - t0;")
        return f"""
/* ---- BFA harness for {contract['function']} (test scaffolding, never shipped) ---- */
typedef int (*bfa_h_glue_{sym})({', '.join(gl) or 'void'});
{fpdecl}
static int bfa_h_call_{sym}(void *g{', ' + decl if decl else ''}) {{
    int bfa_ok = 0;
    {pre}
    {run}
    {aft}
    return g && !bfa_ok ? 1 : 0;
}}
{ext}{vis}int bfa_h_ref_{sym}({decl or 'void'}) {{
    return bfa_h_call_{sym}(0{', ' + names if names else ''});
}}
{ext}{vis}int bfa_h_nat_{sym}(void *g{', ' + decl if decl else ''}) {{
    return bfa_h_call_{sym}(g{', ' + names if names else ''});
}}
{ext}{vis}long long bfa_h_bench_{sym}(void *g, long long inner{', ' + decl if decl else ''}) {{
    long long total = 0, it, t0, t1;
    int bfa_ok = 0;
    {pre}
    {bk}
    {loop}
    (void)t1; (void)bfa_ok;
    return total;
}}
"""

    def _spec(self, function, impl):
        c = self.contracts.get(function) or self.inspect(function)
        a = c["adapter"]
        impl = dict(impl or {})
        impl.update({"harness": self.harness(c), "symbol": c["symbol"], "file": a["file"],
                     "cc": a["c"]["cc"], "cflags": a["c"]["cflags"], "cxx": self.CXX,
                     "types": [p["type"] for p in c["params"]], "returns": c["returns"],
                     "line": a["line"], "end_line": a["end_line"]})
        if impl.get("kind") == "native":
            impl["glue"] = bfa_c_glue.entry_symbol(impl.get("ext", ""))
        return impl

    def _prepare(self, function, impl):
        self.runner.call("prepare", {"impl": impl}, timeout=900)

    def execute(self, function, impl, corpus, timeout_ms=2000, **kw):
        impl = self._spec(function, impl)
        self._prepare(function, impl)
        return super().execute(function, impl, corpus, timeout_ms, **kw)

    def bench(self, function, impl, corpus, inner=1, **kw):
        impl = self._spec(function, impl)
        self._prepare(function, impl)
        return super().bench(function, impl, corpus, inner, **kw)

    def run_cases(self, function, id, impl=None, timeout_ms=2000, start=0, count=None, stop_on_timeout=False, **kw):
        impl = self._spec(function, impl or {"kind": "current"})
        try:
            self._prepare(function, impl)
        except bfa_host.RunnerError:
            pass  # a mutant that does not compile: every case reports the error
        return super().run_cases(function, id, impl, timeout_ms, start, count, stop_on_timeout, **kw)

    # -- replay
    def plant(self, function, count=3, seed=0, **_):
        src = self.function_source(function)
        return {"mutants": bfa_mutate.plant(src["source"], bfa_mutate.C_LIKE, count, seed, first_line=src["line"])}

    # -- profile and capture: an instrumented copy of the project runs the workload
    def profile(self, run=None, build=None, **_):
        return self.runner.call("profile", {"run": run or [], "build": build, "plan": self._probe_plan(None)}, timeout=3600)

    def capture(self, functions, run=None, build=None, limit=160, max_elems=1 << 16, seed=0, **_):
        r = self.runner.call("capture", {"run": run or [], "build": build, "plan": self._probe_plan(functions), "limit": limit,
                                         "max_elems": max_elems, "seed": seed}, timeout=3600)
        r["samples"] = {f: [[bfa_host.from_runner(x) for x in case] for case in (r.get("samples") or {}).get(f) or []]
                        for f in functions}
        return r

    def _bodies(self, rel):
        """[(name, line, where the body begins, those of the lambdas in it, id, whether a probe may be put there,
        whether it takes next to no time)] of a file's functions, methods and templates too. Files are read as bytes."""
        with open(os.path.join(self.root, rel), encoding="latin-1", newline="") as fh:
            text = fh.read()
        try:
            t = self.SOURCE(text, self._reads_as(rel))
            found = [(bfa_edits.last_name(f.name), t.name_line(f), t.toks[f.body[0]].start,
                      lambda_bodies(t, f) if self.CXX else [], self.edit_id(rel, t, f), t.code(f.first, f.body[0]),
                      t.code(*f.body)) for f in t.functions if t.text(f.body[0]) == "{"]
        except bfa_edits.Unreadable:        # `{` in both branches of an #if, say
            found = [(d["name"], d["line"], d["open"], [], ".".join([self.module_of(rel)] + d["ns"] + [d["name"]]),
                      text[d["start"]:d["open"]], text[d["open"]:d["close"]])
                     for d in front.scan_functions(first_branches(text))]
        for name, line, at, lambdas, fid, head, body in found:
            words = set(re.findall(r"\w+", head))
            fine = not (words & {"constexpr", "consteval", "naked", "__naked__"} or name.startswith("bfa_")
                        or re.search(r"\bco_(?:await|yield|return)\b", body)
                        # an `inline` function of C that is not static must not use what is
                        or not self.CXX and words & {"inline", "__inline", "__inline__"} and "static" not in words)
            yield name, line, at, lambdas, fid, fine, name != "main" and bfa_edits.trivial(body)

    def _probe_plan(self, functions):
        """What to instrument: every function (profile), or the analyzable ones named (capture)."""
        plan, own = [], {}
        for f in self.functions():
            own.setdefault((f["file"], f["line"], bfa_edits.last_name(f["function"])), f["function"])
        for rel in sorted({*self._files(), *self.edit_files()}):
            try:
                bodies = list(self._bodies(rel))
            except (OSError, ValueError):
                continue
            for name, line, at, lambdas, fid, fine, quick in bodies:
                mine = own.get((rel, line, name))
                fid = mine or fid
                if not fine or (quick if functions is None else fid not in functions):
                    continue
                item = {"function": fid, "file": rel, "line": line, "open": at, "lambdas": lambdas, "plain": bool(mine),
                        "portable": False}
                try:
                    if mine and name != "main":
                        c = self.contracts.get(fid) or self.inspect(fid)
                        item.update(portable=True, c=c["adapter"]["c"])
                except (ValueError, front.Unsupported):
                    pass
                if functions is None or "c" in item:
                    plan.append(item)
        return plan

    # -- port
    def port_files(self, **_):
        with open(os.path.join(HERE, "port", "build.py"), encoding="utf-8") as fh:
            build = fh.read()
        return {"files": {"build.py": build}, "hook": self.decl_block("bfa_native/_build", "<file>"),
                "build": "build.py"}

    def decl_block(self, build_dir, key):
        inc = f"{build_dir}/{key}.h"
        return (self.comment(DECL_BEGIN) + "\n" + self.comment("clang-format off") + "\n" +
                "".join(self.comment(x) + "\n" for x in DECL_ABOUT) +
                "#if defined(__has_include) && !defined(BFA_DISABLE)\n"
                f"#if __has_include(\"{inc}\")\n"
                f"#include \"{inc}\"\n"
                "#pragma GCC diagnostic push\n"
                "#pragma GCC diagnostic ignored \"-Wdate-time\"\n"
                f"static const int BFA_CURRENT_{key} __attribute__((unused)) =\n"
                f"    __builtin_strcmp(__TIMESTAMP__, BFA_BUILT_FOR_{key}) == 0;\n"
                "#pragma GCC diagnostic pop\n"
                "#endif\n"
                "#endif\n" + self.comment("clang-format on") + "\n" + self.comment(END) + "\n")

    def cast(self, ctype, x):
        return f"static_cast<{ctype}>({x})" if self.CXX else f"({ctype}){x}"

    def fn_block(self, contract, indent):
        c = contract["adapter"]["c"]
        sym = contract["symbol"]
        glue = bfa_c_glue.entry_symbol("_" + sym)

        def passed(p):  # casts only where a strict compiler would warn (-Wconversion, -Wuseless-cast)
            return self.cast("long long", p["name"]) if p["kind"] == "u64" else p["name"]
        args = []
        for p in c["params"]:
            if p["role"] == "slice":
                if p.get("cxx"):
                    args += [f"{p['name']}.data()", self.cast("long long", f"{p['name']}.size()")]
                else:
                    args += [p["name"], passed(next(q for q in c["params"] if q["role"] == "len"
                                                    and q["group_first"] == p["group_first"]))]
            elif p["role"] == "scalar":
                args.append(passed(p))
        checks = "".join([f" && __builtin_strcmp(BFA_STR({n}), {s}) == 0"
                          for n, s in sorted((c.get("macros") or {}).items())]
                         + [f" && BFA_SAME_TYPE({n}, {t})" for n, t in sorted((c.get("types") or {}).items())])
        rk = c["ret_kind"]
        i1, i2 = indent, indent + "    "
        if rk:
            out = {"u8": "unsigned char", "u32": "unsigned int", "u64": "unsigned long long"}.get(rk)
            result = self.cast(out, "bfa_r") if out else "bfa_r"
            call = (f"{i1}{{\n{i2}{front.OUT_C[rk]} bfa_r;\n"
                    f"{i2}if (BFA_NATIVE_{sym}{checks} && {glue}({', '.join(args + ['&bfa_r'])}) == 0)\n"
                    f"{i2}    return {result};\n{i1}}}\n")
        else:
            call = (f"{i1}if (BFA_NATIVE_{sym}{checks} && {glue}({', '.join(args)}) == 0)\n"
                    f"{i1}    return;\n")
        return (f"{i1}{self.comment(FN_BEGIN)}\n{i1}{self.comment('clang-format off')}\n"
                + "".join(f"{i1}{self.comment(x)}\n" for x in FN_ABOUT) +
                f"#if defined(BFA_NATIVE_{sym}) && BFA_SOURCE_{sym} == {source_id(contract)}\n{call}#endif\n"
                f"{i1}{self.comment('clang-format on')}\n{i1}{self.comment(END)}\n")

    def port_hook(self, text, hook=None, contract=None, file=None, **_):
        """A declaration block after the file's #includes, and a block at the top of the function."""
        rel = file or contract["adapter"]["file"]
        sym = contract["symbol"]
        text = bfa_host.drop_hooks(text, lambda b: re.search(rf"\bBFA_NATIVE_{sym}\b", b))
        lines = bfa_host.split_lines(text, keepends=True)
        want = contract["adapter"]["c"]["call"]
        defs = [d for d in front.scan_functions(text) if d["qual"] == want]
        if not defs:
            raise ValueError(f"cannot find {want} in {rel} to add its hook")
        d = defs[0]
        at = text.count("\n", 0, d["open"]) + 1  # the line after the body's `{`
        nxt = lines[at] if at < len(lines) else ""
        indent = re.match(r"[ \t]*", nxt).group(0) if nxt.strip() and not nxt.lstrip().startswith("}") else "    "
        block = bfa_host.split_lines(self.fn_block(contract, indent), keepends=True)
        end_line = text.count("\n", 0, d["close"]) + 1
        function = "".join(lines[d["line"] - 1:at] + block + lines[at:end_line]).replace("\r\n", "\n")
        lines[at:at] = block
        if not any(DECL_BEGIN in ln for ln in lines):
            depth = 0
            first_def = min([text.count("\n", 0, d["start"]) for d in front.scan_functions("".join(lines))] or [0])
            at = 0
            for i, ln in enumerate(lines[:first_def]):
                s = ln.strip()
                if re.match(r"#\s*(if|ifdef|ifndef)\b", s):
                    depth += 1
                elif re.match(r"#\s*endif\b", s):
                    depth -= 1
                elif depth == 0 and re.match(r"#\s*include\b", s):
                    at = i + 1
            up = os.path.relpath(".", os.path.dirname(rel) or ".").replace(os.sep, "/")
            build_dir = ("" if up == "." else up + "/") + "bfa_native/_build"
            lines[at:at] = ["\n"] + bfa_host.split_lines(self.decl_block(build_dir, header_key(rel)), keepends=True)
        return {"text": "".join(lines), "function": function}
