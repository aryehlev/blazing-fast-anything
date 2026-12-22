"""C and C++ front-end: a function, as clang parses it, rewritten as the
annotated Python the shared lowering (bfa_lower) reads.

clang does the parsing (`-Xclang -ast-dump=json`, filtered to one function),
so types, implicit conversions, integer promotions and the usual arithmetic
conversions all come from the compiler, explicitly, in the tree. The
translation keeps C's meaning with checks and pseudo-builtins wherever it
differs from Python's, and declines everything else:

* `int` (32 bits) and `long` / `long long` (64 bits) are signed: overflow is
  undefined behaviour, so any operation whose exact result does not fit its
  type falls back to the original (the lowering's checked int64 arithmetic
  covers 64 bits; 32-bit results get an explicit range check);
* `unsigned int` wraps modulo 2**32 (`_bfa_u32`). `size_t` / `unsigned long`
  values are kept exact below 2**63: a result that would wrap or reach 2**63
  falls back (such programs are rare, and the original handles them);
* `/` and `%` truncate toward zero (`_bfa_tdiv`, `_bfa_tmod`); division by
  zero, INT_MIN / -1 and shifts by the width or more are undefined: fallback;
* conversions follow C: narrowing to `int` wraps (as GCC and clang define
  it), float to integer truncates and falls back when out of range;
* `double` is IEEE binary64 evaluated one operation at a time
  (FLT_EVAL_METHOD 0). A compiler may contract `a*b + c` into a fused
  multiply-add, which rounds once: the project's compiler is probed at the
  project's flags, and functions it would contract are declined;
  -ffast-math and friends decline floating point altogether;
* `sqrt`, `fabs` and `abs` are exact; `floor`, `ceil`, `trunc` and `fmod`
  call the same C library function the original calls;
* an index outside [0, n) (undefined behaviour) falls back.

Arrays follow one convention: a pointer parameter, or a run of them,
followed by an integer parameter: the length of each (`const double *xs,
size_t n`; `const double *xs, const double *ys, size_t n`). A pointer to
const is a `slice<T>`, a pointer the function writes through is a
`mut_slice<T>`; T is `double`, `int`, `long` / `long long` / `int64_t` or
`unsigned char` / `uint8_t`. In C++, `std::span<T>` and
`std::vector<T>` (by const reference or reference, never resized) are
slices too, with `.size()` their length. T may be spelled through the
project's own typedefs.
"""

import bisect
import json
import keyword
import math
import os
import re
import subprocess
import ast as pyast

INT_KINDS = ("i32", "i64", "u32", "u64", "u8")
SIGNED = ("i32", "i64")
RANGES = {"i32": (-(1 << 31), (1 << 31) - 1), "u32": (0, (1 << 32) - 1), "u8": (0, 255), "u64": (0, (1 << 63) - 1),
          "i64": (-(1 << 63), (1 << 63) - 1)}
WIDTH = {"i32": 32, "u32": 32, "i64": 64, "u64": 64, "u8": 8}
SCALARS = {"double": "f64", "int": "i32", "long": "i64", "long long": "i64", "unsigned int": "u32",
           "unsigned long": "u64", "unsigned long long": "u64", "_Bool": "bool", "bool": "bool",
           "unsigned char": "u8"}
TYPEDEFS = {"size_t": "unsigned long", "uint32_t": "unsigned int", "int32_t": "int", "int64_t": "long",
            "uint64_t": "unsigned long", "ssize_t": "long", "ptrdiff_t": "long", "uint8_t": "unsigned char",
            "intptr_t": "long", "uintptr_t": "unsigned long", "std::size_t": "unsigned long",
            "std::uint32_t": "unsigned int", "std::int32_t": "int", "std::int64_t": "long",
            "std::uint64_t": "unsigned long", "std::uint8_t": "unsigned char", "std::ptrdiff_t": "long"}
# Element types of slices, and the portable type each crosses the ABI as.
ELEMS = {"double": "f64", "int": "i32", "long": "i64", "long long": "i64", "unsigned char": "u8"}
ELEM_SIZE = {"f64": 8, "i32": 4, "i64": 8, "u8": 1}
# Portable contract type of a scalar kind.
CONTRACT = {"f64": "f64", "i32": "i32", "i64": "i64", "u32": "i64", "u64": "i64", "bool": "bool", "u8": "i64"}
# The C type the kernel ABI uses for a scalar kind (hook, trampolines).
ABI_C = {"f64": "double", "i32": "int", "i64": "long long", "u32": "long long", "u64": "long long",
         "bool": "int", "u8": "long long"}
# The C type of the result slot the kernel stores to.
OUT_C = {"f64": "double", "i32": "int", "i64": "long long", "u32": "long long", "u64": "long long",
         "bool": "unsigned char", "u8": "long long"}
PY_RESERVED = set(keyword.kwlist) | {"len", "range", "abs", "min", "max", "int", "float", "bool", "sum", "math",
                                     "True", "False", "None", "print", "match", "case", "type"}
FAIL = "_bfa_tdiv(0, 0)"  # an int expression that always falls back
MATH_CALLS = {"sqrt": "math.sqrt", "fabs": "abs", "floor": "_bfa_ffloor", "ceil": "_bfa_fceil",
              "trunc": "_bfa_ftrunc", "fmod": "_bfa_cfmod"}
INT_ABS = ("abs", "labs", "llabs")
CMP_OPS = {"<", "<=", ">", ">=", "==", "!="}


class Unsupported(Exception):
    pass


# ============================================================ source scanning
def blank_code(text):
    """The text with comments, string/char literals and preprocessor lines
    replaced by spaces (offsets and newlines kept)."""
    out = list(text)
    i, n = 0, len(text)
    bol = True
    while i < n:
        c = text[i]
        if bol and c in " \t":
            i += 1
            continue
        if bol and c == "#":
            j = i
            while j < n and text[j] != "\n":
                if text[j] == "\\" and j + 1 < n and text[j + 1] == "\n":
                    j += 2
                    continue
                j += 1
            for k in range(i, j):
                if out[k] != "\n":
                    out[k] = " "
            i = j
            continue
        bol = False
        if c == "\n":
            bol = True
            i += 1
        elif text.startswith("//", i):
            j = text.find("\n", i)
            j = n if j < 0 else j
            for k in range(i, j):
                out[k] = " "
            i = j
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            j = n if j < 0 else j + 2
            for k in range(i, j):
                if out[k] != "\n":
                    out[k] = " "
            i = j
        elif c in "\"'":
            j = i + 1
            while j < n and text[j] != c and text[j] != "\n":
                j += 2 if text[j] == "\\" else 1
            j = min(j + 1, n)
            for k in range(i + 1, j - 1):
                out[k] = " "
            i = j
        else:
            i += 1
    return "".join(out)


def _match_brace(code, i):
    depth = 0
    for j in range(i, len(code)):
        if code[j] == "{":
            depth += 1
        elif code[j] == "}":
            depth -= 1
            if depth == 0:
                return j
    return len(code) - 1


FUNC_HEAD = re.compile(r"([A-Za-z_]\w*)\s*\(((?:[^()]|\([^()]*\))*)\)\s*((?:const|noexcept|override|final|"
                       r"__attribute__\s*\(\(.*?\)\)|\s)*)(?:->\s*[\w:<>,\s*&]+)?$", re.S)
NOT_FUNCS = {"if", "for", "while", "switch", "return", "sizeof", "do", "else", "catch", "defined", "alignof",
             "_Alignof", "decltype", "static_assert", "_Static_assert"}


def scan_functions(text):
    """Function definitions at namespace scope: [{name, qual, line, start, open}]."""
    code = blank_code(text)
    starts = [0] + [m.end() for m in re.finditer("\n", text)]
    out = []
    ns = []
    i, stmt = 0, 0
    n = len(code)
    while i < n:
        c = code[i]
        if c in ";":
            stmt = i + 1
        elif c == "}":
            if ns:
                ns.pop()
            stmt = i + 1
        elif c == "{":
            head = code[stmt:i]
            m_ns = re.search(r"\bnamespace\s*([\w:]*)\s*$", head)
            if m_ns or re.search(r"\bextern\s*$", head):
                ns.append(m_ns.group(1) if m_ns else None)
                stmt = i + 1
                i += 1
                continue
            end = _match_brace(code, i)
            m = FUNC_HEAD.search(head)
            if m and m.group(1) not in NOT_FUNCS and "=" not in head[:m.start()] \
                    and not re.search(r"\b(struct|class|union|enum|template|operator)\b", head[:m.start() + 1]) \
                    and not head[:m.start()].rstrip().endswith("::"):
                name = m.group(1)
                pos = stmt + m.start(1)
                parts = [p for x in ns if x for p in x.split("::")]
                lead = len(head) - len(head.lstrip())
                out.append({"name": name, "qual": "::".join(parts + [name]), "ns": parts,
                            "line": bisect.bisect_right(starts, pos), "start": stmt + lead, "open": i, "close": end,
                            "name_pos": pos})
            i = end + 1
            stmt = i
            continue
        i += 1
    return out


# ============================================================ clang AST
def run_clang(clang, flags, path, name, cwd, cxx, text=None):
    """The JSON decls clang dumps for `name` (a substring filter on qualified names). With `text`,
    clang reads that (the file as it was before a port added its hooks) instead of the file."""
    cmd = list(clang) + ["-fsyntax-only", "-w", "-fno-color-diagnostics", "-Xclang", "-ast-dump=json",
                         "-Xclang", "-ast-dump-filter", "-Xclang", name] + flags + \
        ["-iquote", os.path.dirname(path), "-x", "c++" if cxx else "c", "-" if text is not None else path]
    try:
        r = subprocess.run(cmd, capture_output=True, encoding="utf-8", errors="replace", timeout=300, cwd=cwd,
                           input=text)
    except FileNotFoundError:
        raise Unsupported(f"`{clang[0]}` is not installed: the {'C++' if cxx else 'C'} front-end parses with clang "
                          "(set BFA_CLANG to another clang)")
    except subprocess.TimeoutExpired:
        raise Unsupported("clang timed out parsing the file")
    if r.returncode != 0:
        err = "; ".join(l for l in r.stderr.splitlines() if "error" in l)[:400]
        raise Unsupported(f"clang could not parse the file: {err or r.stderr[:400]}")
    s, dec, i, objs = r.stdout, json.JSONDecoder(), 0, []
    while i < len(s):
        while i < len(s) and s[i].isspace():
            i += 1
        if i >= len(s):
            break
        o, i = dec.raw_decode(s, i)
        objs.append(o)
    if text is not None and not text.isascii():
        char_offsets(objs, text)
    return objs


def char_offsets(objs, text):
    """clang counts bytes; the rest of the front-end indexes `text`: convert every offset in place."""
    at = []
    for i, ch in enumerate(text):
        at += [i] * len(ch.encode("utf-8", "surrogatepass"))
    at.append(len(text))
    stack = list(objs)
    while stack:
        x = stack.pop()
        if isinstance(x, dict):
            o = x.get("offset")
            if isinstance(o, int):
                x["offset"] = at[min(o, len(at) - 1)]
            stack.extend(x.values())
        elif isinstance(x, list):
            stack.extend(x)


def kids(n):
    return [k for k in n.get("inner") or [] if k]


def off(loc):
    if not loc:
        return None
    if "expansionLoc" in loc:
        loc = loc["expansionLoc"]
    return loc.get("offset")


def qtype(t):
    return (t or {}).get("desugaredQualType") or (t or {}).get("qualType") or ""


def bare(t):
    t = re.sub(r"\b(const|restrict|__restrict__|__restrict)\b", " ", t)
    t = " ".join(t.split())
    return t.replace("long int", "long").replace("unsigned long long", "unsigned long long")


def scalar_kind(t):
    s = bare(qtype(t))
    if "volatile" in s:
        return None
    return SCALARS.get(s)


def pointee(t):
    """(T, const?) of `T *`, else None."""
    m = re.match(r"^(.*?)\s*\*\s*((?:const|restrict|__restrict__|__restrict|\s)*)$", qtype(t).strip())
    if not m or "*" in m.group(1) or "(" in m.group(1) or "volatile" in m.group(1):
        return None
    return bare(m.group(1)), bool(re.search(r"\bconst\b", m.group(1)))


CXX_SEQ = re.compile(r"^(const\s+)?std::(?:__\w+::)?(span|vector)<\s*(const\s+)?([\w :]+?)\s*(?:,[^<>]*(?:<[^<>]*>)?[^<>]*)?>"
                     r"\s*(&)?\s*$")


def cxx_seq(t, names):
    """(T, const?, container, by reference?) for std::span<T> / std::vector<T> [&], else None."""
    written = (t or {}).get("qualType") or ""
    alias = re.match(r"^(const\s+)?([\w:]+)(\s*&)?$", written)
    seen_through = f"{alias.group(1) or ''}{names.get(alias.group(2), '')}{alias.group(3) or ''}" if alias else ""
    for s in (qtype(t), written, seen_through):
        m = CXX_SEQ.match(s.strip())
        if m:
            const = m.group(3) if m.group(2) == "span" else m.group(1)
            return bare(m.group(4)), bool(const), m.group(2), bool(m.group(5))
    return None


def aliases(decl):
    """{name: the type it stands for} for the typedefs and aliases of the function's scalars and arrays."""
    out = {}
    stack = [decl]
    while stack:
        x = stack.pop()
        if isinstance(x, dict):
            real = x.get("desugaredQualType")
            if real:
                out[bare(x["qualType"])] = \
                    re.sub(r"\s*\b(const|restrict|__restrict)$", "", real) if "*" in real else bare(real)
            stack.extend(x.values())
        elif isinstance(x, list):
            stack.extend(x)
    return out


def element(t, decl, pid, names):
    """The type of an array's elements, seen through typedefs: `t` as the parameter `pid` spells it."""
    if t in ELEMS:
        return t
    indexed = ""
    stack = [decl]
    while stack and not indexed:
        x = stack.pop()
        if x.get("kind") in ("ArraySubscriptExpr", "CXXOperatorCallExpr") and len(kids(x)) > 1:
            base = kids(x)[-2]
            while base.get("kind") in ("ImplicitCastExpr", "ParenExpr") and kids(base):
                base = kids(base)[0]
            if (base.get("referencedDecl") or {}).get("id") == pid:
                indexed = bare(qtype(x.get("type")))
        stack.extend(kids(x))
    return next((r for r in (names.get(t), indexed, TYPEDEFS.get(t)) if r in ELEMS), t)


# ============================================================ translation
class Fn:
    """One function definition -> annotated Python + contract pieces."""

    def __init__(self, decl, text, sem, cxx, info):
        self.d = decl
        self.text = text
        self.sem = sem
        self.cxx = cxx
        self.info = info
        self.starts = [0] + [m.end() for m in re.finditer("\n", text)]
        self.out = []          # (indent, text, c line)
        self.names = {}        # decl id -> python name
        self.kinds = {}        # decl id -> scalar kind
        self.used = set()
        self.slices = {}       # decl id -> slice info
        self.lens = {}         # decl id -> (slice python name, kind) for length parameters
        self.len_local = set()  # length parameters that are assigned: read as locals
        self.monotonic = set()  # 32-bit counters that only grow: range-checked when read
        self.nonneg = []       # stack of sets: python names of range counters known >= 0
        self.loops = []        # stack of (kind, inc lines)
        self.pre = None        # statements to emit before the current one (None: use IfExp checks)
        self.cline = info["line"]
        self.tmp = 0
        self.float_mul_add = False
        self.has_mul = self.has_addsub = False

    # ------------------------------------------------------------ helpers
    def line(self, n):
        o = off((n.get("range") or {}).get("begin")) or off(n.get("loc"))
        return bisect.bisect_right(self.starts, o) if o is not None else self.cline

    def fail(self, n, msg):
        raise Unsupported(f"line {self.line(n) if n else self.cline}: {msg}")

    def src(self, n):
        r = n.get("range") or {}
        a, b = off(r.get("begin")), r.get("end")
        if a is None or not b:
            return n.get("kind", "?")
        e = off(b) + ((b.get("expansionLoc") or b).get("tokLen") or 1)
        s = " ".join(self.text[a:e].split())
        return s if len(s) < 60 else s[:57] + "..."

    def pyname(self, decl_id, cname):
        if decl_id in self.names:
            return self.names[decl_id]
        base = cname if cname.isidentifier() and cname not in PY_RESERVED and not cname.startswith("_bfa") \
            else cname + "_"
        name, k = base, 2
        while name in self.used:
            name, k = f"{base}_{k}", k + 1
        self.used.add(name)
        self.names[decl_id] = name
        return name

    def temp(self):
        while True:
            self.tmp += 1
            t = f"bfa_t{self.tmp}"
            if t not in self.used:
                self.used.add(t)
                return t

    def emit(self, ind, s, n=None):
        self.out.append((ind, s, self.line(n) if n else self.cline))

    def check(self, py, k, lo=None, hi=None):
        """py, falling back unless lo <= py <= hi (default: the range of kind k)."""
        if k is not None:
            lo, hi = RANGES[k]
        if lo is not None and hi is not None:
            test = f"{lo} <= {{v}} <= {hi}"
        elif lo is not None:
            test = f"{{v}} >= {lo}"
        else:
            test = f"{{v}} <= {hi}"
        if self.pre is not None:
            if not re.fullmatch(r"\w+", py):
                t = self.temp()
                self.pre.append(f"{t} = {py}")
                py = t
            self.pre.append("assert " + test.format(v=py))
            return py
        return f"({py} if {test.format(v=py)} else {FAIL})"

    @staticmethod
    def nonneg_py(py):
        return bool(re.fullmatch(r"\(?\d+\)?|len\(\w+\)", py))

    # ------------------------------------------------------------ conversions
    def conv(self, py, kf, kt, n=None):
        """C's conversion of a value of kind kf to kind kt."""
        if kf == kt:
            return py
        if kt == "bool":
            if kf == "f64":
                return f"({py} != 0.0)"
            return f"({py} != 0)"
        if kf == "bool":
            if kt == "f64":
                return f"float({py})"
            return f"int({py})"
        if kt == "f64":
            if kf not in INT_KINDS:
                self.fail(n, f"conversion from {kf} to double")
            return f"float({py})"
        if kf == "f64":
            # float -> integer: truncate; out of range is undefined: fall back
            v = f"_bfa_trunc({py})"
            if kt == "i64":
                return v
            lo, hi = RANGES[kt]
            return self.check(v, None, lo, hi)
        if re.fullmatch(r"\d+", py) and RANGES[kt][0] <= int(py) <= RANGES[kt][1]:
            return py
        if kt == "i64":
            return py  # from i32, u32, u8, and u64 below 2**63: the same value
        if kt == "i32":
            return py if kf == "u8" else f"_bfa_wrap32({py})"
        if kt == "u32":
            return py if kf == "u8" else f"_bfa_u32({py})"
        if kt == "u8":
            return f"({py} & 255)"
        if kt == "u64":
            if kf in ("u32", "u8") or self.nonneg_py(py):
                return py
            return self.check(py, None, 0, None)  # a negative value wraps to 2**64 - x
        self.fail(n, f"conversion from {kf} to {kt}")

    def val(self, n, k):
        py, kf = self.ex(n)
        return self.conv(py, kf, k, n)

    def truth(self, n):
        py, k = self.ex(n)
        return self.conv(py, k, "bool", n)

    def kind_of(self, n):
        t = n.get("type")
        k = scalar_kind(t)
        if k is None:
            self.fail(n, f"`{self.src(n)}` has type {qtype(t) or '?'}, which the kernel does not handle")
        if k == "f64" and self.sem["float"]:
            self.fail(n, self.sem["float"])
        if k in INT_KINDS and self.sem["int"]:
            self.fail(n, self.sem["int"])
        return k

    # ------------------------------------------------------------ expressions
    def strip(self, n):
        while True:
            k = n.get("kind")
            if k in ("ParenExpr", "ExprWithCleanups", "ConstantExpr", "MaterializeTemporaryExpr",
                     "CXXBindTemporaryExpr", "FullExpr") and kids(n):
                n = kids(n)[0]
            elif k == "ImplicitCastExpr" and n.get("castKind") in ("LValueToRValue", "NoOp") and kids(n):
                n = kids(n)[0]
            else:
                return n

    def ex(self, n):
        k = n.get("kind")
        h = getattr(self, "e_" + k, None)
        if h is None:
            self.fail(n, f"`{self.src(n)}` ({k}) is not supported")
        return h(n)

    def e_ParenExpr(self, n):
        return self.ex(kids(n)[0])

    e_ConstantExpr = e_ExprWithCleanups = e_ParenExpr

    def e_IntegerLiteral(self, n):
        k = self.kind_of(n)
        v = int(n["value"])
        if v > RANGES[k][1]:
            self.fail(n, f"the constant {v} does not fit the kernel's exact range for {k}")
        return str(v), k

    def e_CharacterLiteral(self, n):
        v = int(n["value"])
        if bare(qtype(n.get("type"))) == "char":  # C++; in C it is an int
            if v > 127:
                self.fail(n, f"`{self.src(n)}`, a character outside ASCII (its sign depends on the platform)")
            return str(v), "u8"
        k = self.kind_of(n)
        if k in SIGNED and v > RANGES[k][1]:
            v -= 1 << 32  # clang prints '\xff' (an int of value -1) unsigned
        return (f"({v})" if v < 0 else str(v)), k

    def e_CXXBoolLiteralExpr(self, n):
        return ("True" if n.get("value") else "False"), "bool"

    def e_FloatingLiteral(self, n):
        if bare(qtype(n.get("type"))) != "double":
            self.fail(n, f"`{self.src(n)}` is a {qtype(n.get('type'))} literal; only double is supported")
        self.kind_of(n)
        x = float(n["value"])
        if not math.isfinite(x):
            self.fail(n, "infinite literal")
        return repr(x), "f64"

    def e_DeclRefExpr(self, n):
        r = n.get("referencedDecl") or {}
        rid, rk = r.get("id"), r.get("kind")
        if rid in self.lens:
            if rid in self.len_local:
                return self.names[rid], self.kinds[rid]
            first, lk = self.lens[rid]
            return f"len({first})", lk
        if rid in self.slices:
            self.fail(n, f"`{r.get('name')}` is used other than by indexing it (`{r.get('name')}[i]`)")
        if rid in self.kinds:
            py, k = self.names[rid], self.kinds[rid]
            if rid in self.monotonic and self.pre is not None:
                return self.check(py, None, None, RANGES[k][1]), k
            if rid in self.monotonic:
                return f"({py} if {py} <= {RANGES[k][1]} else {FAIL})", k
            return py, k
        if rk == "EnumConstantDecl":
            self.fail(n, f"enum constant `{r.get('name')}` (use a #define or a literal)")
        if rk in ("VarDecl",):
            self.fail(n, f"reads `{r.get('name')}`, which is not a parameter or a local of the function")
        self.fail(n, f"`{r.get('name')}` ({rk}) is not supported")

    def cast(self, n):
        ck = n.get("castKind")
        c = kids(n)[0]
        if ck in ("LValueToRValue", "NoOp"):
            return self.ex(c)
        if ck in ("IntegralCast", "IntegralToBoolean", "IntegralToFloating", "FloatingToIntegral",
                  "FloatingToBoolean", "FloatingCast", "BooleanToSignedIntegral"):
            if ck == "BooleanToSignedIntegral":
                self.fail(n, "bool to signed integral (vector extension)")
            kt = self.kind_of(n)
            py, kf = self.ex(c)
            return self.conv(py, kf, kt, n), kt
        if ck == "ToVoid":
            self.fail(n, "a cast to void")
        self.fail(n, f"`{self.src(n)}` ({ck} conversion) is not supported")

    e_ImplicitCastExpr = e_CStyleCastExpr = e_CXXStaticCastExpr = e_CXXFunctionalCastExpr = cast

    def e_UnaryOperator(self, n):
        op = n.get("opcode")
        c = kids(n)[0]
        if op == "!":
            return f"(not {self.truth(c)})", "bool"
        if op in ("++", "--"):
            self.fail(n, f"`{op}` inside an expression (write it as its own statement)")
        if op in ("*", "&"):
            self.fail(n, f"`{op}` on pointers (index the array instead)")
        k = self.kind_of(n)
        py = self.val(c, k)
        if op == "+":
            return py, k
        if op == "-":
            if k == "f64":
                return f"(-{py})", k
            if k == "i32":
                return self.check(f"(-{py})", "i32"), k
            if k == "i64":
                return f"(-{py})", k
            if k == "u32":
                return f"_bfa_u32(-{py})", k
            self.fail(n, "negating an unsigned 64-bit value (it wraps)")
        if op == "~":
            if k in SIGNED:
                return f"(~{py})", k
            if k == "u32":
                return f"_bfa_u32(~{py})", k
            self.fail(n, "`~` on an unsigned 64-bit value")
        self.fail(n, f"unary `{op}`")

    def note_float(self, op, n):
        if op == "*":
            self.has_mul = True
        if op in ("+", "-"):
            self.has_addsub = True
            for c in kids(n):
                s = self.strip(c)
                if s.get("kind") == "UnaryOperator" and s.get("opcode") == "-":
                    s = self.strip(kids(s)[0])
                if s.get("kind") == "BinaryOperator" and s.get("opcode") == "*" and scalar_kind(s.get("type")) == "f64":
                    self.float_mul_add = True

    def arith(self, op, a, b, k, n, bnode=None):
        """a op b in kind k (both operands already of kind k, except shift counts)."""
        if k == "f64":
            if op in "+-*":
                self.note_float(op, n)
                return f"({a} {op} {b})"
            if op == "/":
                return f"_bfa_fdiv({a}, {b})"
            self.fail(n, f"`{op}` on doubles")
        if op in ("<<", ">>"):
            w = WIDTH[k]
            cb = self.const_of(bnode) if bnode is not None else None
            if cb is None:
                b = self.check(b, None, 0, w - 1)
            elif not 0 <= cb < w:
                self.fail(n, f"shift by {cb} (the type has {w} bits)")
            if op == ">>":
                return f"({a} >> {b})"
            if k in SIGNED:
                a = self.check(a, None, 0, None)  # left shift of a negative value
                r = f"({a} << {b})"
                return self.check(r, "i32") if k == "i32" else r
            if k == "u32":
                return f"_bfa_u32({a} << {b})"
            return f"({a} << {b})"  # u64: checked, falls back at 2**63
        if op in "&|^":
            return f"({a} {op} {b})"
        if op in "+-*":
            if k == "i32":
                return self.check(f"({a} {op} {b})", "i32")
            if k == "i64":
                return f"({a} {op} {b})"
            if k == "u32":
                return f"_bfa_u32({a} {op} {b})"
            if k == "u64":
                r = f"({a} {op} {b})"
                return self.check(r, None, 0, None) if op == "-" else r
        if op in "/%":
            if k in ("u32", "u64"):
                return f"({a} {'//' if op == '/' else '%'} {b})"
            if op == "/":
                r = f"_bfa_tdiv({a}, {b})"
                return self.check(r, "i32") if k == "i32" else r
            cb = self.const_of(bnode) if bnode is not None else None
            if cb is None:
                guard = f"_bfa_tmod({a}, {b})"
                # INT_MIN % -1 is undefined (and traps on x86): fall back for any -1 divisor
                if self.pre is not None:
                    self.pre.append(f"assert {b} != -1")
                    return guard
                return f"({guard} if {b} != -1 else {FAIL})"
            if cb == -1:
                self.fail(n, "`% -1`")
            return f"_bfa_tmod({a}, {b})"
        self.fail(n, f"`{op}` on {k}")

    def const_of(self, n):
        s = self.strip(n)
        if s.get("kind") == "ImplicitCastExpr" and s.get("castKind") == "IntegralCast":
            s = self.strip(kids(s)[0])
        if s.get("kind") == "IntegerLiteral":
            return int(s["value"])
        return None

    def e_BinaryOperator(self, n):
        op = n.get("opcode")
        a, b = kids(n)
        if op in ("&&", "||"):
            ta = self.truth(a)
            saved, self.pre = self.pre, None  # the right operand runs only sometimes
            try:
                tb = self.truth(b)
            finally:
                self.pre = saved
            return f"({ta} {'and' if op == '&&' else 'or'} {tb})", "bool"
        if op in CMP_OPS:
            ka = self.operand_kind(a)
            kb = self.operand_kind(b)
            if ka != kb:
                self.fail(n, f"comparison of {ka} and {kb}")
            return f"({self.val(a, ka)} {op} {self.val(b, kb)})", "bool"
        if op in ("=", ",") or op.endswith("="):
            self.fail(n, f"`{op}` inside an expression (assign in its own statement)")
        k = self.kind_of(n)
        if op in ("<<", ">>"):
            ka = k
            kb = self.operand_kind(b)
            return self.arith(op, self.val(a, ka), self.val(b, kb), k, n, b), k
        return self.arith(op, self.val(a, k), self.val(b, k), k, n, b), k

    def operand_kind(self, n):
        s = n
        while s.get("kind") in ("ParenExpr",):
            s = kids(s)[0]
        if s.get("kind") == "BinaryOperator" and s.get("opcode") in CMP_OPS | {"&&", "||"} \
                or s.get("kind") == "UnaryOperator" and s.get("opcode") == "!":
            return scalar_kind(n.get("type")) or "bool"
        return self.kind_of(n)

    def e_ConditionalOperator(self, n):
        c, a, b = kids(n)
        k = self.kind_of(n)
        t = self.truth(c)
        saved, self.pre = self.pre, None
        try:
            pa, pb = self.val(a, k), self.val(b, k)
        finally:
            self.pre = saved
        return f"({pa} if {t} else {pb})", k

    def callee(self, n):
        c = kids(n)[0]
        s = c
        while s.get("kind") in ("ImplicitCastExpr", "ParenExpr") and kids(s):
            s = kids(s)[0]
        if s.get("kind") != "DeclRefExpr":
            self.fail(n, f"call of `{self.src(c)}`")
        r = s.get("referencedDecl") or {}
        return r.get("name") or "?", kids(n)[1:]

    def e_CallExpr(self, n):
        name, args = self.callee(n)
        name = name[len("__builtin_"):] if name.startswith("__builtin_") else name
        k = self.kind_of(n)
        if name in MATH_CALLS and k == "f64" and len(args) == (2 if name == "fmod" else 1):
            vals = [self.val(a, "f64") for a in args]
            return f"{MATH_CALLS[name]}({', '.join(vals)})", "f64"
        if (name in INT_ABS or (self.cxx and name == "abs")) and k in SIGNED and len(args) == 1:
            v = f"abs({self.val(args[0], k)})"
            return (self.check(v, "i32") if k == "i32" else v), k
        if self.cxx and name == "abs" and k == "f64" and len(args) == 1:
            return f"abs({self.val(args[0], 'f64')})", "f64"
        self.fail(n, f"calls `{name}` (only sqrt, fabs, floor, ceil, trunc, fmod and abs are lowered)")

    def seq_of(self, base):
        s = self.strip(base)
        while s.get("kind") == "ImplicitCastExpr" and s.get("castKind") in ("ArrayToPointerDecay", "NoOp",
                                                                            "LValueToRValue"):
            s = self.strip(kids(s)[0])
        if s.get("kind") == "DeclRefExpr":
            rid = (s.get("referencedDecl") or {}).get("id")
            if rid in self.slices:
                return self.slices[rid]
        self.fail(base, f"`{self.src(base)}` is not an array parameter")

    def index_py(self, sl, idx_node):
        py, k = self.ex(idx_node)
        if k not in INT_KINDS:
            self.fail(idx_node, "index is not an integer")
        if re.fullmatch(r"\w+", py) and any(py in s for s in self.nonneg):
            return f"{sl['py']}[{py}]"
        if re.fullmatch(r"\d+", py):
            return f"{sl['py']}[{py}]"
        return f"{sl['py']}[_bfa_ix({py})]"

    def e_ArraySubscriptExpr(self, n):
        base, idx = kids(n)
        sl = self.seq_of(base)
        return self.index_py(sl, idx), sl["kind"]

    # C++ containers: v[i], v.size(), v.empty()
    def e_CXXOperatorCallExpr(self, n):
        ks = kids(n)
        callee = ks[0] if ks else {}
        while callee.get("kind") == "ImplicitCastExpr" and kids(callee):
            callee = kids(callee)[0]
        if (callee.get("referencedDecl") or {}).get("name") == "operator[]" and len(ks) == 3:
            sl = self.seq_of(ks[1])
            return self.index_py(sl, ks[2]), sl["kind"]
        self.fail(n, f"`{self.src(n)}` (overloaded operator)")

    def e_CXXMemberCallExpr(self, n):
        m = kids(n)[0] if kids(n) else {}
        if m.get("kind") == "MemberExpr" and m.get("name") in ("size", "empty") and not kids(n)[1:]:
            length = f"len({self.seq_of(kids(m)[0])['py']})"
            return (length if m["name"] == "size" else f"({length} == 0)"), self.kind_of(n)
        self.fail(n, f"`{self.src(n)}` (only .size() and .empty() of a span or vector are supported)")

    # ------------------------------------------------------------ statements
    def stmts(self, n, ind):
        k = n.get("kind")
        if k == "CompoundStmt":
            for c in kids(n):
                self.stmt(c, ind)
        else:
            self.stmt(n, ind)

    def block(self, n, ind):
        before = len(self.out)
        if n:
            self.stmts(n, ind)
        if len(self.out) == before:
            self.emit(ind, "pass", n)

    def flush(self, ind, n, line):
        for p in self.pre or []:
            self.emit(ind, p, n)
        self.pre = None
        self.emit(ind, line, n)

    def stmt(self, n, ind):
        k = n.get("kind")
        self.pre = []
        h = getattr(self, "s_" + k, None)
        if h is None:
            self.fail(n, f"`{self.src(n)}` ({k}) is not supported")
        h(n, ind)
        self.pre = None

    def s_CompoundStmt(self, n, ind):
        for c in kids(n):
            self.stmt(c, ind)

    def s_NullStmt(self, n, ind):
        pass

    def s_DeclStmt(self, n, ind):
        for v in kids(n):
            if v.get("kind") != "VarDecl":
                self.fail(n, f"declaration of a {v.get('kind')}")
            if v.get("storageClass") in ("static", "extern"):
                self.fail(v, f"`{v.get('storageClass')}` local `{v.get('name')}` (state kept between calls)")
            k = scalar_kind(v.get("type"))
            if k is None:
                self.fail(v, f"local `{v.get('name')}` has type {qtype(v.get('type'))}")
            self.kind_of(v)
            name = self.pyname(v["id"], v["name"])
            self.kinds[v["id"]] = k
            init = kids(v)
            if init and v.get("init"):
                self.pre = []
                py = self.val(init[-1], k)
                self.flush(ind, v, f"{name} = {py}")

    def lvalue(self, n):
        """(target python text, kind, decl id or None) of an assignable expression."""
        s = self.strip(n)
        if s.get("kind") == "DeclRefExpr":
            r = s.get("referencedDecl") or {}
            rid = r.get("id")
            if rid in self.lens and rid not in self.len_local:
                self.fail(n, f"assigns the length parameter `{r.get('name')}`")
            if rid in self.kinds:
                return self.names[rid], self.kinds[rid], rid
            self.fail(n, f"assigns `{r.get('name')}`, which is not a local or a scalar parameter")
        if s.get("kind") in ("ArraySubscriptExpr", "CXXOperatorCallExpr"):
            if s["kind"] == "ArraySubscriptExpr":
                base, idx = kids(s)
            else:
                ks = kids(s)
                base, idx = ks[1], ks[2]
            sl = self.seq_of(base)
            if not sl["mut"]:
                self.fail(n, f"writes `{sl['c']}`, which is not a writable array")
            return self.index_py(sl, idx), sl["kind"], None
        self.fail(n, f"assignment to `{self.src(n)}`")

    def assign(self, n, ind, target, rhs_py, kind, rid):
        if target.endswith("]") and kind == "u8":
            rhs_py = rhs_py  # already converted to u8 (0..255): the lowering's store check passes
        self.flush(ind, n, f"{target} = {rhs_py}")

    def s_BinaryOperator(self, n, ind):
        op = n.get("opcode")
        if op == ",":
            for c in kids(n):
                self.stmt(c, ind)
            return
        if op != "=":
            self.s_Expr(n, ind)
            return
        lhs, rhs = kids(n)
        target, k, rid = self.lvalue(lhs)
        if rid in self.monotonic:
            self.monotonic.discard(rid)  # (decided before translation: cannot happen)
        py = self.val(rhs, k)
        self.assign(n, ind, target, py, k, rid)

    def s_CompoundAssignOperator(self, n, ind):
        op = n.get("opcode")[:-1]
        lhs, rhs = kids(n)
        target, k, rid = self.lvalue(lhs)
        kc = scalar_kind(n.get("computeLHSType")) or k
        kr = scalar_kind(n.get("computeResultType")) or kc
        if rid in self.monotonic and op == "+":
            c = self.const_of(rhs)
            self.flush(ind, n, f"{target} += {c}")
            return
        cur = target
        if rid in self.monotonic:
            cur = self.check(target, None, None, RANGES[k][1]) if self.pre is not None else cur
        if op in ("<<", ">>"):
            r = self.arith(op, self.conv(cur, k, kc, n), self.val(rhs, self.operand_kind(rhs)), kr, n, rhs)
        else:
            r = self.arith(op, self.conv(cur, k, kc, n), self.val(rhs, kc), kr, n, rhs)
        self.assign(n, ind, target, self.conv(r, kr, k, n), k, rid)

    def s_UnaryOperator(self, n, ind):
        op = n.get("opcode")
        if op not in ("++", "--"):
            self.s_Expr(n, ind)
            return
        target, k, rid = self.lvalue(kids(n)[0])
        if rid in self.monotonic and op == "++":
            self.flush(ind, n, f"{target} += 1")
            return
        if k == "f64":
            r = f"({target} {op[0]} 1.0)"
        elif k == "bool":
            self.fail(n, f"`{op}` on a bool")
        else:
            r = self.arith(op[0], target, "1", "i64" if k == "u8" else k, n)
            if k == "u8":
                r = f"({r} & 255)"
        self.flush(ind, n, f"{target} = {r}")

    def s_Expr(self, n, ind):
        s = self.strip(n)
        if s.get("kind") in ("DeclRefExpr", "IntegerLiteral", "FloatingLiteral"):
            return  # a statement without effect
        if s.get("kind") == "CStyleCastExpr" and s.get("castKind") == "ToVoid":
            return
        self.fail(n, f"`{self.src(n)}` as a statement")

    s_CallExpr = s_CStyleCastExpr = s_ImplicitCastExpr = s_DeclRefExpr = s_ParenExpr = s_Expr

    def s_ReturnStmt(self, n, ind):
        c = kids(n)
        if not c:
            self.flush(ind, n, "return")
            return
        rk = self.info["ret_kind"]
        py = self.val(c[0], rk)
        self.flush(ind, n, f"return {py}")

    def s_IfStmt(self, n, ind):
        if n.get("hasInit") or n.get("hasVar") or n.get("isConstexpr") or n.get("isConsteval"):
            self.fail(n, "`if` with an initializer, a declaration or constexpr")
        ks = kids(n)
        cond, then = ks[0], ks[1]
        other = ks[2] if n.get("hasElse") and len(ks) > 2 else None
        t = self.truth(cond)
        self.flush(ind, n, f"if {t}:")
        self.block(then, ind + 1)
        while other is not None:
            if other.get("kind") == "IfStmt" and not (other.get("hasInit") or other.get("hasVar")):
                oks = kids(other)
                self.pre = []
                t = self.truth(oks[0])
                if self.pre:
                    break  # an `elif` cannot run statements first: nest it in the `else`
                self.pre = None
                self.emit(ind, f"elif {t}:", other)
                self.block(oks[1], ind + 1)
                other = oks[2] if other.get("hasElse") and len(oks) > 2 else None
                continue
            break
        if other is not None:
            self.emit(ind, "else:", other)
            self.block(other, ind + 1)

    def assigned_in(self, n):
        """Decl ids assigned anywhere in n."""
        out = set()
        stack = [n]
        while stack:
            x = stack.pop()
            if not isinstance(x, dict):
                continue
            k = x.get("kind")
            if k in ("BinaryOperator", "CompoundAssignOperator") and (x.get("opcode") == "=" or k ==
                                                                      "CompoundAssignOperator"):
                t = self.strip(kids(x)[0])
                if t.get("kind") == "DeclRefExpr":
                    out.add((t.get("referencedDecl") or {}).get("id"))
            if k == "UnaryOperator" and x.get("opcode") in ("++", "--", "&"):
                t = self.strip(kids(x)[0])
                if t.get("kind") == "DeclRefExpr":
                    out.add((t.get("referencedDecl") or {}).get("id"))
            if k == "VarDecl":
                out.add(x.get("id"))
            stack.extend(kids(x))
        return out

    def refs(self, n):
        out = set()
        stack = [n]
        while stack:
            x = stack.pop()
            if isinstance(x, dict):
                if x.get("kind") == "DeclRefExpr":
                    out.add((x.get("referencedDecl") or {}).get("id"))
                if x.get("kind") in ("ArraySubscriptExpr", "CallExpr", "CXXOperatorCallExpr", "CXXMemberCallExpr",
                                     "UnaryOperator") and not (x.get("kind") == "UnaryOperator" and
                                                               x.get("opcode") in ("-", "+", "~", "!")):
                    out.add("<side>")
                stack.extend(kids(x))
        return out

    def canonical_for(self, n):
        """(var decl, start node, stop node) when the loop is `for (T i = a; i < b; i++)` with b invariant."""
        init, _cv, cond, inc, body = (list(n.get("inner") or []) + [{}] * 5)[:5]
        if not (init and cond and inc) or init.get("kind") != "DeclStmt" or len(kids(init)) != 1:
            return None
        v = kids(init)[0]
        if v.get("kind") != "VarDecl" or not v.get("init") or scalar_kind(v.get("type")) not in INT_KINDS[:4]:
            return None
        vid = v["id"]
        if cond.get("kind") != "BinaryOperator" or cond.get("opcode") != "<":
            return None
        lhs = self.strip(kids(cond)[0])
        if lhs.get("kind") == "ImplicitCastExpr" and lhs.get("castKind") == "IntegralCast":
            lhs = self.strip(kids(lhs)[0])
        if lhs.get("kind") != "DeclRefExpr" or (lhs.get("referencedDecl") or {}).get("id") != vid:
            return None
        ok_inc = False
        if inc.get("kind") == "UnaryOperator" and inc.get("opcode") == "++":
            ok_inc = True
        elif inc.get("kind") == "CompoundAssignOperator" and inc.get("opcode") == "+=" and self.const_of(kids(inc)[1]) == 1:
            ok_inc = True
        if not ok_inc:
            return None
        t = self.strip(kids(inc)[0])
        if t.get("kind") != "DeclRefExpr" or (t.get("referencedDecl") or {}).get("id") != vid:
            return None
        if vid in self.assigned_in(body):
            return None
        stop = kids(cond)[1]
        changed = self.assigned_in(body) | {vid}
        r = self.refs(stop)
        if r & changed or "<side>" in r and not self.size_only(stop):
            return None
        return v, kids(v)[-1], stop

    def size_only(self, n):
        """Only .size() calls and lengths: invariant as long as nothing resizes (nothing can)."""
        stack = [n]
        while stack:
            x = stack.pop()
            if x.get("kind") in ("ArraySubscriptExpr", "CallExpr", "CXXOperatorCallExpr"):
                return False
            if x.get("kind") == "CXXMemberCallExpr":
                m = kids(x)[0] if kids(x) else {}
                if m.get("name") != "size":
                    return False
            stack.extend(kids(x))
        return True

    def nonneg_expr(self, py):
        """bfa_lower's rule for a range start that is >= 0 (indices need no negative check)."""
        try:
            node = pyast.parse(py, mode="eval").body
        except SyntaxError:
            return False

        def nn(x):
            if isinstance(x, pyast.Constant):
                return type(x.value) is int and x.value >= 0
            if isinstance(x, pyast.Name):
                return any(x.id in s for s in self.nonneg)
            if isinstance(x, pyast.Call) and isinstance(x.func, pyast.Name) and x.func.id == "len":
                return True
            if isinstance(x, pyast.BinOp) and isinstance(x.op, (pyast.Add, pyast.Mult)):
                return nn(x.left) and nn(x.right)
            return False
        return nn(node)

    def s_ForStmt(self, n, ind):
        init, _cv, cond, inc, body = (list(n.get("inner") or []) + [{}] * 5)[:5]
        canon = self.canonical_for(n)
        if canon:
            v, start, stop = canon
            self.monotonic.discard(v["id"])
            k = scalar_kind(v.get("type"))
            self.kind_of(v)
            name = self.pyname(v["id"], v["name"])
            self.kinds[v["id"]] = k
            a = self.val(start, k)
            ck = self.operand_kind(kids(cond)[0])
            b = self.val(stop, ck)
            if ck != k:
                # i is compared as ck: the values i takes must convert to ck unchanged...
                if ck in ("u32", "u64") and k in SIGNED and not self.nonneg_py(a):
                    a = self.check(a, None, 0, None)
                # ...and i must be able to reach b without overflowing (or wrapping) its own type
                if RANGES[ck][1] > RANGES[k][1]:
                    b = self.check(b, None, None, RANGES[k][1])
            if not re.fullmatch(r"\w+|len\(\w+\)|\d+", b):
                t = self.temp()
                self.pre.append(f"{t} = {b}")
                b = t
            nonneg = self.nonneg_expr(a)
            self.flush(ind, n, f"for {name} in range({a}, {b}):")
            self.nonneg.append({name} if nonneg else set())
            self.loops.append(("range", []))
            self.block(body, ind + 1)
            self.loops.pop()
            self.nonneg.pop()
            return
        if init:
            self.stmt(init, ind)
        inc_lines = []
        if inc:
            saved = self.out
            self.out = []
            self.stmt(inc, 0)
            inc_lines = self.out
            self.out = saved
        self.pre = None
        t = self.truth(cond) if cond else "True"
        self.emit(ind, f"while {t}:", n)
        self.loops.append(("while", inc_lines))
        self.nonneg.append(set())
        before = len(self.out)
        if body:
            self.stmts(body, ind + 1)
        for (i, s, ln) in inc_lines:
            self.out.append((ind + 1 + i, s, ln))
        if len(self.out) == before:
            self.emit(ind + 1, "pass", n)
        self.nonneg.pop()
        self.loops.pop()

    def s_WhileStmt(self, n, ind):
        if n.get("hasVar"):
            self.fail(n, "a declaration in a `while` condition")
        cond, body = kids(n)[0], (kids(n)[1] if len(kids(n)) > 1 else None)
        self.pre = None
        t = self.truth(cond)
        self.emit(ind, f"while {t}:", n)
        self.loops.append(("while", []))
        self.nonneg.append(set())
        self.block(body, ind + 1)
        self.nonneg.pop()
        self.loops.pop()

    def s_DoStmt(self, n, ind):
        body, cond = kids(n)
        if self.has_continue(body):
            self.fail(n, "`continue` in a do-while loop")
        self.emit(ind, "while True:", n)
        self.loops.append(("do", []))
        self.nonneg.append(set())
        self.block(body, ind + 1)
        self.pre = None
        t = self.truth(cond)
        self.emit(ind + 1, f"if not {t}:", cond)
        self.emit(ind + 2, "break", cond)
        self.nonneg.pop()
        self.loops.pop()

    def has_continue(self, n):
        stack = [n]
        while stack:
            x = stack.pop()
            k = x.get("kind")
            if k == "ContinueStmt":
                return True
            if k in ("ForStmt", "WhileStmt", "DoStmt", "CXXForRangeStmt"):
                continue
            stack.extend(kids(x))
        return False

    def s_BreakStmt(self, n, ind):
        if not self.loops:
            self.fail(n, "`break` outside a loop (switch is not supported)")
        self.emit(ind, "break", n)

    def s_ContinueStmt(self, n, ind):
        kind, inc = self.loops[-1]
        for (i, s, ln) in inc:
            self.out.append((ind + i, s, ln))
        self.emit(ind, "continue", n)

    def s_CXXForRangeStmt(self, n, ind):
        # for (T x : xs) / for (const T &x : xs) over a span or vector parameter
        ks = list(n.get("inner") or [])
        rng = [k for k in ks if k and k.get("kind") == "DeclStmt"]
        var = None
        for k in ks:
            if k and k.get("kind") == "DeclStmt":
                for v in kids(k):
                    if v.get("kind") == "VarDecl" and not v.get("isImplicit") and not v.get("name", "").startswith("__"):
                        var = v
        body = ks[-1]
        if not rng or var is None:
            self.fail(n, "range-for form")
        range_init = None
        for v in kids(rng[0]):
            if v.get("name", "").startswith("__range"):
                range_init = kids(v)[-1] if kids(v) else None
        if range_init is None:
            self.fail(n, "range-for form")
        sl = self.seq_of(range_init)
        vt = qtype(var.get("type"))
        if "&" in vt and not re.search(r"\bconst\b", vt):
            self.fail(n, "a range-for that writes through a reference")
        k = scalar_kind({"qualType": vt.replace("&", "").strip()})
        if k != sl["kind"]:
            self.fail(n, f"range-for variable of type {vt} over elements of {sl['kind']}")
        name = self.pyname(var["id"], var["name"])
        self.kinds[var["id"]] = k
        if var["id"] in self.assigned_in(body):
            self.fail(n, "assigns the range-for variable")
        self.flush(ind, n, f"for {name} in {sl['py']}:")
        self.loops.append(("range", []))
        self.nonneg.append(set())
        self.block(body, ind + 1)
        self.nonneg.pop()
        self.loops.pop()

    # ------------------------------------------------------------ driver
    def monotonic_counters(self, body):
        """32-bit locals changed only by `x = <expr>` and `x += c` / `x++` with c > 0 constants (as
        statements): their value only grows between assignments, so a range check where they
        are read covers every overflow that could matter, and `if (t) n++;` stays branch-free."""
        cands, bad, stmt_pos = set(), set(), set()
        stack = [body]
        while stack:
            x = stack.pop()
            k = x.get("kind")
            ks = kids(x)
            if k == "CompoundStmt":
                stmt_pos.update(id(c) for c in ks)
            elif k == "IfStmt":
                stmt_pos.update(id(c) for c in ks[1:])
            elif k == "ForStmt":
                raw = (list(x.get("inner") or []) + [{}] * 5)[:5]
                stmt_pos.update(id(raw[i]) for i in (0, 3, 4))
            elif k == "WhileStmt" and len(ks) > 1:
                stmt_pos.add(id(ks[1]))
            elif k == "DoStmt" and ks:
                stmt_pos.add(id(ks[0]))
            elif k == "CXXForRangeStmt" and ks:
                stmt_pos.add(id(ks[-1]))
            if k == "VarDecl" and scalar_kind(x.get("type")) in ("i32", "u32"):
                cands.add(x["id"])
            if k == "CompoundAssignOperator" or (k == "UnaryOperator" and x.get("opcode") in ("++", "--", "&")):
                t = self.strip(ks[0])
                if t.get("kind") == "DeclRefExpr":
                    rid = (t.get("referencedDecl") or {}).get("id")
                    c = self.const_of(ks[1]) if k == "CompoundAssignOperator" else None
                    good = id(x) in stmt_pos and ((k == "UnaryOperator" and x.get("opcode") == "++")
                                                  or (x.get("opcode") == "+=" and c is not None and 0 < c < (1 << 31)))
                    if not good:
                        bad.add(rid)
            stack.extend(ks)
        return cands - bad

    def translate(self):
        d = self.d
        info = self.info
        params = info["params"]
        for p in params:
            pid = p["id"]
            if p["role"] == "slice":
                self.slices[pid] = {"py": self.pyname(pid, p["name"]), "kind": p["elem"], "mut": p["mut"],
                                    "c": p["name"]}
        for p in params:
            if p["role"] == "len":
                first = self.slices[p["group_first"]]["py"]
                self.lens[p["id"]] = (first, p["kind"])
            elif p["role"] == "scalar":
                self.kinds[p["id"]] = p["kind"]
                self.pyname(p["id"], p["name"])
        body = [k for k in kids(d) if k.get("kind") == "CompoundStmt"][-1]
        assigned = self.assigned_in(body)
        head = []
        for p in params:
            if p["role"] == "len" and p["id"] in assigned:
                self.len_local.add(p["id"])
                self.kinds[p["id"]] = p["kind"]
                name = self.pyname(p["id"], p["name"])
                head.append(f"{name} = len({self.lens[p['id']][0]})")
        self.monotonic = self.monotonic_counters(body)
        for p in params:
            if p["role"] == "scalar" and p["kind"] in ("u64", "u32"):
                # the kernel keeps unsigned values exact: the boundary passes them zero-extended,
                # so a u64 at or above 2**63 arrives negative and falls back
                head.append(f"assert 0 <= {self.names[p['id']]} <= {RANGES[p['kind']][1]}")
        for h in head:
            self.emit(1, h, d)
        self.nonneg.append(set())
        self.block(body, 1)
        args = [self.names[p["id"]] for p in params if p["role"] != "len"]
        lines = [f"def {re.sub(r'[^A-Za-z0-9_]', '_', d.get('name', 'f'))}({', '.join(args)}):"]
        line_map = {1: info["line"]}
        for ind, s, ln in self.out:
            lines.append("    " * ind + s)
            line_map[len(lines)] = ln
        if self.sem["contract"] == "expr" and self.float_mul_add:
            raise Unsupported(f"the project's compiler {self.sem['probe']} at these flags, which the kernel never "
                              "does (it rounds after each operation): declined to stay bit-identical")
        if self.sem["contract"] == "cross" and self.has_mul and self.has_addsub:
            raise Unsupported(f"the project's compiler {self.sem['probe']} at these flags, which the kernel never "
                              "does (it rounds after each operation): declined to stay bit-identical")
        if self.sem["contract"] == "unknown" and self.has_mul and self.has_addsub:
            raise Unsupported("could not find out whether the project's compiler fuses a*b + c (probe failed)")
        return "\n".join(lines) + "\n", line_map


def signature_return(decl):
    """The type the function returns, seen through a typedef."""
    ret_t = qtype(decl.get("type")).split("(")[0].strip()
    if bare(ret_t) not in SCALARS and bare(ret_t) != "void":
        # its canonical type is on the value a return statement converts
        stack = [decl]
        while stack:
            x = stack.pop()
            if x.get("kind") == "ReturnStmt" and kids(x):
                t = kids(x)[0].get("type") or {}
                if (t.get("qualType") or "").strip() == ret_t and t.get("desugaredQualType"):
                    return t["desugaredQualType"]
            stack.extend(kids(x))
    return TYPEDEFS.get(bare(ret_t), ret_t)


def signature(decl, cxx):
    """Parameters with their roles (slice / len / scalar), the result's kind and type, and what the
    typedefs of the function stand for."""
    fn_type = qtype(decl.get("type"))
    if "..." in fn_type:
        raise Unsupported("variadic function")
    if decl.get("variadic"):
        raise Unsupported("variadic function")
    ret_t = signature_return(decl)
    ret_kind = None if bare(ret_t) == "void" else SCALARS.get(bare(ret_t))
    if ret_kind is None and bare(ret_t) != "void":
        raise Unsupported(f"returns {ret_t}; the kernel returns void, double, bool or a 32/64-bit integer")
    names = aliases(decl)
    params = []
    plist = [k for k in kids(decl) if k.get("kind") == "ParmVarDecl"]
    run = []
    for p in plist:
        name = p.get("name")
        if not name:
            raise Unsupported("an unnamed parameter")
        t = p.get("type")
        cs = cxx_seq(t, names) if cxx else None
        pe = pointee(t) if not cs else None
        if cs or pe:
            spelled, const = (cs or pe)[:2]
            e = element(spelled, decl, p["id"], names)
            if cs and cs[2] == "vector" and not cs[3]:
                raise Unsupported(f"`{name}` is a std::vector passed by value (pass a const reference or a span)")
            if e not in ELEMS:
                raise Unsupported(f"`{name}` {'holds' if cs else 'points to'} {e}; arrays of double, int, long and "
                                  "unsigned char are supported")
            q = {"id": p["id"], "name": name, "role": "slice" if cs else "ptr", "elem": ELEMS[e], "const": const}
            names[spelled] = e
            c = "const " if const else ""
            if not cs:
                run.append(dict(q, ctype=f"{c}{e} *"))
                params.append(run[-1])
            elif cs[2] == "vector":
                params.append(dict(q, cxx="vector", ctype=f"{c}std::vector<{e}> &"))
            else:
                params.append(dict(q, cxx="span", ctype=f"std::span<{c}{e}>"))
            continue
        k = scalar_kind(t)
        if k is None:
            raise Unsupported(f"parameter `{name}` has type {qtype(t)}")
        if run:
            if k not in ("i32", "i64", "u32", "u64"):
                raise Unsupported(f"pointer parameter `{run[0]['name']}` is not followed by an integer length "
                                  "(the array convention is `T *p, ..., size_t n`)")
            for q in run:
                q["role"] = "slice"
                q["group_first"] = run[0]["id"]
            params.append({"id": p["id"], "name": name, "role": "len", "kind": k, "ctype": bare(qtype(t)),
                           "group_first": run[0]["id"], "group": [q["name"] for q in run]})
            run = []
            continue
        params.append({"id": p["id"], "name": name, "role": "scalar", "kind": k, "ctype": bare(qtype(t))})
    if run:
        raise Unsupported(f"pointer parameter `{run[0]['name']}` is not followed by an integer length "
                          "(the array convention is `T *p, ..., size_t n`)")
    for p in params:
        if p["role"] == "slice" and "group_first" not in p:
            p["group_first"] = p["id"]
    names[bare(qtype(decl.get("type")).split("(")[0])] = bare(ret_t)
    return params, ret_kind, ret_t, names


def writes(decl):
    """Ids of slice parameters written through (p[i] = ..., p[i] += ..., ++p[i])."""
    out = set()
    stack = [decl]

    def target_id(t):
        while t.get("kind") in ("ParenExpr", "ImplicitCastExpr") and kids(t):
            t = kids(t)[0]
        if t.get("kind") == "ArraySubscriptExpr":
            b = kids(t)[0]
        elif t.get("kind") == "CXXOperatorCallExpr" and len(kids(t)) >= 3:
            b = kids(t)[1]
        else:
            return None
        while b.get("kind") in ("ParenExpr", "ImplicitCastExpr") and kids(b):
            b = kids(b)[0]
        return (b.get("referencedDecl") or {}).get("id") if b.get("kind") == "DeclRefExpr" else None
    while stack:
        x = stack.pop()
        k = x.get("kind")
        if (k == "BinaryOperator" and x.get("opcode") == "=") or k == "CompoundAssignOperator" or \
                (k == "UnaryOperator" and x.get("opcode") in ("++", "--")):
            t = target_id(kids(x)[0])
            if t:
                out.add(t)
        if k == "CXXOperatorCallExpr" and x.get("operatorName") == "=" or \
                (k == "CXXOperatorCallExpr" and kids(x) and re.search(r"operator(\+|-|\*|/)?=", json.dumps(
                    (kids(x)[0].get("referencedDecl") or {}).get("name", "")))):
            t = target_id(kids(x)[1]) if len(kids(x)) > 1 else None
            if t:
                out.add(t)
        stack.extend(kids(x))
    return out


def coupled_lengths(py, seqs):
    """Groups of arrays the function indexes with the counter of a loop bounded by another array's
    length (`for i < xs.size(): ... ys[i]`): it is only defined when ys is at least that long, so the
    kernel is used when they have equal length and the original runs otherwise."""
    tree = pyast.parse(py)
    parent = {s: s for s in seqs}

    def find(a):
        while parent[a] != a:
            a = parent[a]
        return a

    def len_of(e):
        if (isinstance(e, pyast.Call) and isinstance(e.func, pyast.Name) and e.func.id == "len" and len(e.args) == 1
                and isinstance(e.args[0], pyast.Name) and e.args[0].id in parent):
            return e.args[0].id
        return None

    def index_var(e):
        if isinstance(e, pyast.Call) and isinstance(e.func, pyast.Name) and e.func.id == "_bfa_ix" and e.args:
            e = e.args[0]
        return e.id if isinstance(e, pyast.Name) else None

    for node in pyast.walk(tree):
        var = bound = None
        if (isinstance(node, pyast.For) and isinstance(node.target, pyast.Name) and isinstance(node.iter, pyast.Call)
                and isinstance(node.iter.func, pyast.Name) and node.iter.func.id == "range" and node.iter.args):
            var, bound = node.target.id, len_of(node.iter.args[-1] if len(node.iter.args) > 1 else node.iter.args[0])
        elif (isinstance(node, pyast.While) and isinstance(node.test, pyast.Compare) and len(node.test.ops) == 1
              and isinstance(node.test.ops[0], pyast.Lt) and isinstance(node.test.left, pyast.Name)):
            var, bound = node.test.left.id, len_of(node.test.comparators[0])
        if not var or not bound:
            continue
        for sub in pyast.walk(node):
            if (isinstance(sub, pyast.Subscript) and isinstance(sub.value, pyast.Name) and sub.value.id in parent
                    and sub.value.id != bound and index_var(sub.slice) == var):
                parent[find(sub.value.id)] = find(bound)
    groups = {}
    for name in seqs:
        groups.setdefault(find(name), []).append(name)
    return [g for g in groups.values() if len(g) > 1]


def analyze(decl, text, code, sem, cxx, line):
    """(python source, line map, params, contract param list, returns, info). `code` is the function's own
    text, without comments and literals."""
    params, ret_kind, ret_t, names = signature(decl, cxx)
    w = writes(decl)
    for p in params:
        if p["role"] in ("slice", "ptr"):
            p["role"] = "slice"
            p["mut"] = p["id"] in w
            if p["mut"] and p["const"]:
                raise Unsupported(f"writes through `{p['name']}`, a pointer to const")
    info = {"params": params, "ret_kind": ret_kind, "line": line}
    fn = Fn(decl, text, sem, cxx, info)
    if ret_kind:
        fn.kind_of({"type": {"qualType": ret_t}, "kind": "return"})
    py, line_map = fn.translate()
    cparams = []
    for p in params:
        if p["role"] == "slice":
            cparams.append({"name": fn.names[p["id"]],
                            "type": f"{'mut_slice' if p['mut'] else 'slice'}<{p['elem']}>"})
        elif p["role"] == "scalar":
            cparams.append({"name": fn.names[p["id"]], "type": CONTRACT[p["kind"]]})
    returns = "void" if ret_kind is None else CONTRACT[ret_kind]
    for p in params:
        p["py"] = fn.names.get(p["id"], p["name"])
    # The project's own type names in the function: the kernel is for what they stand for.
    own = set(re.findall(r"[A-Za-z_][\w:]*", code)) - set(TYPEDEFS) - set(SCALARS)
    return py, line_map, params, cparams, returns, {"ret_kind": ret_kind, "float_ops": fn.has_mul or fn.has_addsub,
                                                     "types": {n: t for n, t in names.items() if n in own and n != t}}
