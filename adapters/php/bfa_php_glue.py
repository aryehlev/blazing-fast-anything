"""Generate the PHP boundary glue for a BFA kernel, as assembly.

The glue is a PHP extension written directly in assembly (through bfa_asm):
no C source, no PHP headers. It defines three internal functions,

    <ext>(args...)      the kernel: its result, or NULL when the original
                        must run (a void kernel returns true)
    <ext>_stats()       [calls, fallbacks]
    <ext>_probe(...)    a self-test of every layout the glue reads, run by
                        the port runtime (and the runner) before the kernel
                        is used

and two ways to load them:

* `<ext>_register(path, PHP_VERSION_ID)`, exported for FFI: registers the
  functions with the running engine (zend_register_functions, as a
  temporary module) and pins the library with dlopen. This is how the port
  runtime loads a kernel from inside `php script.php` (dl() is never used);
* `get_module()`, so the same library is a regular extension for
  `php -d extension=/abs/path.so` or an `extension=` line in php.ini
  (php-fpm, or wherever FFI is disabled).

What the glue reads of PHP's memory is the engine's ABI, which depends on
the PHP version: the extension API number and build id come from the PHP
that runs the analysis (`phpinfo()`), and the layouts below were checked
against the headers of PHP 8.2 to 8.6 (zval, zend_array, zend_string,
zend_reference, zend_execute_data, zend_internal_arg_info and
zend_module_entry are the same; zend_function_entry grows from 32 to 48
bytes in 8.4, by two pointers, and to 56 in 8.6, whose flags are 64 bits
wide). Any other API, a thread-safe (ZTS) or a debug build is declined.
`<ext>_register` refuses another PHP minor version, PHP itself refuses a
module with another API number or build id, and the probe checks
the layouts on live values before the kernel is enabled.

Each call:

1. takes exactly the declared number of arguments (else NULL: the original
   runs);
2. re-checks what the kernel compiled in: user constants (still defined,
   same type and value) and, in a namespace, that no namespaced function or
   constant shadows a builtin the kernel inlined;
3. checks every argument's exact type (int, float, bool, string, or an
   array that is a packed list of ints or floats, read in place), the
   declared input domain and equal-length groups, copying arrays into
   native buffers;
4. calls the kernel; on OK writes by-reference arrays back (separating a
   shared array first, as PHP does) and returns the result, otherwise
   returns NULL with nothing written.
"""

import struct
import zlib

import bfa_asm as A
import bfa_glue_common as G
from bfa_asm import F, I

STACK_ELEMS = 64
MAX_ELEMS = 1 << 28
# zval: value at 0, u1.type_info at 8 (type in the low byte)
IS_NULL, IS_FALSE, IS_TRUE, IS_LONG, IS_DOUBLE, IS_STRING, IS_ARRAY, IS_REFERENCE = 1, 2, 3, 4, 5, 6, 7, 10
IS_ARRAY_EX = 0x307                  # IS_ARRAY | refcounted | collectable
GC_IMMUTABLE = 1 << 6                # in the refcounted header's type_info (offset 4)
HASH_FLAG_PACKED = 1 << 2
ARG0 = 80                            # sizeof(zend_execute_data): the first argument's zval
NUM_ARGS = 44                        # This.u2.num_args
HT_FLAGS, HT_DATA, HT_USED, HT_COUNT = 8, 16, 24, 28
STR_LEN, STR_VAL = 16, 24
REF_VAL = 8
SEND_BY_REF = 1 << 25                # _ZEND_SEND_MODE_SHIFT
MODULE_TEMPORARY = 2
RTLD_LAZY = 1
MODULE_ENTRY_SIZE = 168
API_MIN, API_LAST = 20220829, 20261112   # PHP 8.2 .. 8.6
API_FE48 = 20240924                      # 8.4: zend_function_entry gained two pointers
API_FE56 = 20261112                      # 8.6: its flags became 64 bits wide

ARRAYS = ("slice<i64>", "slice<f64>", "mut_slice<i64>", "mut_slice<f64>")
SCALARS = ("i64", "f64", "bool", "slice<u8>")


class Unsupported(Exception):
    pass


def f64_bits(x):
    return struct.unpack("<q", struct.pack("<d", x))[0]


def profile_of(contract):
    """The PHP ABI the glue is written for: {api, build, minor}, checked."""
    php = (contract.get("adapter") or {}).get("php") or {}
    api, build, minor = php.get("api"), php.get("build"), php.get("minor")
    if not isinstance(api, int) or not build or not isinstance(minor, int):
        raise Unsupported("the contract does not record the PHP extension API (re-run the analysis)")
    if not API_MIN <= api <= API_LAST:
        raise Unsupported(f"PHP extension API {api}: the glue knows the engine layouts of PHP 8.2 to 8.6 "
                          f"(APIs {API_MIN} to {API_LAST})")
    if build != f"API{api},NTS":
        raise Unsupported(f"PHP build {build}: the glue supports non-thread-safe, non-debug builds only")
    return api, build, minor


class Glue:
    def __init__(self, contract, ext_name, target):
        self.c = contract
        self.ext = ext_name
        self.t = target
        self.api, self.build, self.minor = profile_of(contract)
        self.fe_size = 56 if self.api >= API_FE56 else 48 if self.api >= API_FE48 else 32
        a = contract.get("adapter") or {}
        self.guards = a.get("guards") or []
        self.domain = contract.get("domain") or {}
        for p in contract["params"]:
            if p["type"] not in ARRAYS + SCALARS:
                raise Unsupported(f"parameter type {p['type']}")
        if contract["returns"] not in ("i64", "f64", "bool", "void"):
            raise Unsupported(f"return type {contract['returns']}")
        for g in self.guards:
            if g["kind"] not in ("const", "no_function", "no_const"):
                raise Unsupported(f"guard {g['kind']}")
        self.m = A.Module(target, title=(
            f"PHP boundary glue for {contract['function']} (generated by BFA, written as assembly).\n"
            f"A PHP extension for the engine ABI of extension API {self.api} ({self.build}); it uses\n"
            "the Zend API and libc only, and its probe checks the layouts it reads before use."))
        for name in ("calls", "fallbacks", "registered"):
            self.m.zeros(name, 8)

    # -- helpers on the current function
    def data(self, name):
        return self.f.addr(("data", name))

    def get(self, name):
        return self.f.load("i64", self.data(name))

    def put(self, name, v):
        self.f.store("i64", self.data(name), v)

    def bump(self, name):
        self.put(name, self.f.alui("add", self.get(name), 1))

    def cstr(self, s):
        return self.f.addr(("data", self.m.cstring(s)))

    def set_type(self, zv, ty):
        self.f.store("i32", zv, self.f.li(ty), disp=8)

    def arg(self, ex, i):
        return self.f.alui("add", ex, ARG0 + 16 * i)

    # -- argument readers (shared by the kernel's handler and the probe)
    def read_array(self, zv, mut, elem_float, d, fail, fail_free, buf_slots):
        """A packed list of ints or floats -> (array zval, element count, native buffer).

        `zv` is the argument's zval; a mutable argument is a reference."""
        f = self.f
        if mut:
            f.bri("ne", f.load("u8", zv, disp=8), IS_REFERENCE, fail)
            zv = f.alui("add", f.load("i64", zv), REF_VAL)
        zv = f.copy(zv)
        f.bri("ne", f.load("u8", zv, disp=8), IS_ARRAY, fail)
        arr = f.copy(f.load("i64", zv))
        n = f.copy(f.load("u32", arr, disp=HT_COUNT))
        f.bri("gt", n, MAX_ELEMS, fail)
        G.len_guard(f, n, d, fail)
        buf, stack = buf_slots
        empty, small, have, done = f.label(), f.label(), f.label(), f.label()
        f.bri("eq", n, 0, empty)
        # a list: packed, without holes (keys 0 .. n-1)
        f.bri("eq", f.alui("and", f.load("u32", arr, disp=HT_FLAGS), HASH_FLAG_PACKED), 0, fail)
        f.br("ne", f.load("u32", arr, disp=HT_USED), n, fail)
        f.bri("le", n, STACK_ELEMS, small)
        f.mov(buf, f.call("malloc", [f.shifti("shl", n, 3)], ret=I))
        f.bri("eq", buf, 0, fail)
        f.jmp(have)
        f.place(small)
        f.mov(buf, stack)
        f.place(have)
        data = f.copy(f.load("i64", arr, disp=HT_DATA))
        kind = "f64" if elem_float else "i64"

        def elem(k):
            at = f.alu("add", data, f.shifti("shl", k, 4))
            f.bri("ne", f.load("u8", at, disp=8), IS_DOUBLE if elem_float else IS_LONG, fail_free)
            v = f.load(kind, at)
            if G.has_elem_guard(d):
                G.scalar_guard(f, v, d, elem_float, fail_free)
            f.store(kind, buf, v, k, 8)
        G.loop(f, n, elem)
        f.jmp(done)
        f.place(empty)
        f.li(0, d=buf)
        f.place(done)
        return zv, n, buf

    def separate(self, zv):
        """SEPARATE_ARRAY(zv): the array this zval may write to, duplicated if shared."""
        f = self.f
        arr = f.copy(f.load("i64", zv))
        own = f.label()
        f.bri("le", f.load("u32", arr), 1, own)
        dup = f.call("zend_array_dup", [arr], ret=I)
        f.store("i64", zv, dup)
        self.set_type(zv, IS_ARRAY_EX)
        keep = f.label()
        f.bri("ne", f.alui("and", f.load("u32", arr, disp=4), GC_IMMUTABLE), 0, keep)
        f.store("i32", arr, f.alui("sub", f.load("u32", arr), 1))
        f.place(keep)
        f.mov(arr, dup)
        f.place(own)
        return arr

    def frees(self, bufs):
        f = self.f
        for b in bufs:
            if b is None:
                continue
            buf, stack = b
            skip = f.label()
            f.bri("eq", buf, 0, skip)
            f.br("eq", buf, stack, skip)
            f.call("free", [buf])
            f.place(skip)

    # -- guards (re-checked on every call)
    def gen_guards(self, fail):
        f = self.f
        for g in self.guards:
            name = g["name"]
            n = len(name.encode("utf-8"))
            if g["kind"] == "no_function":
                f.bri("ne", f.call("zend_fetch_function_str", [self.cstr(name), f.li(n)], ret=I), 0, fail)
                continue
            zv = f.copy(f.call("zend_get_constant_str", [self.cstr(name), f.li(n)], ret=I))
            if g["kind"] == "no_const":
                f.bri("ne", zv, 0, fail)
                continue
            f.bri("eq", zv, 0, fail)
            e = g["expect"]
            ty = f.load("u8", zv, disp=8)
            if "int" in e:
                f.bri("ne", ty, IS_LONG, fail)
                f.bri("ne", f.load("i64", zv), int(e["int"]), fail)
            elif "float" in e:
                f.bri("ne", ty, IS_DOUBLE, fail)
                f.bri("ne", f.fbits(f.load("f64", zv)), f64_bits(float.fromhex(e["float"])), fail)
            else:
                f.bri("ne", ty, IS_TRUE if e["bool"] else IS_FALSE, fail)

    # -- the kernel's handler
    def gen_call(self):
        c = self.c
        params = c["params"]
        ret = c["returns"]
        f = self.f = self.m.func("bfa_glue_call", [I, I])
        ex, rv = f.params
        fb, fb_free = f.label(), f.label()
        self.bump("calls")
        f.bri("ne", f.load("u32", ex, disp=NUM_ARGS), len(params), fb)
        self.gen_guards(fb)
        bufs = []
        for i, p in enumerate(params):
            if p["type"] in ARRAYS:
                buf = f.var(I, f"buf{i}")
                f.li(0, d=buf)
                bufs.append((buf, f.slot(8 * STACK_ELEMS)))
            else:
                bufs.append(None)
        kargs, lens, refs, writeback = [], {}, {}, []
        for i, p in enumerate(params):
            t = p["type"]
            d = self.domain.get(p["name"])
            zv = f.copy(self.arg(ex, i))
            ty = f.load("u8", zv, disp=8)
            if t == "i64":
                f.bri("ne", ty, IS_LONG, fb_free)
                v = f.copy(f.load("i64", zv))
                G.scalar_guard(f, v, d, False, fb_free)
                kargs.append(v)
            elif t == "f64":
                f.bri("ne", ty, IS_DOUBLE, fb_free)
                v = f.copy(f.load("f64", zv))
                G.scalar_guard(f, v, d, True, fb_free)
                kargs.append(v)
            elif t == "bool":
                tt = f.copy(ty)
                ok = f.label()
                f.bri("eq", tt, IS_TRUE, ok)
                f.bri("ne", tt, IS_FALSE, fb_free)
                f.place(ok)
                kargs.append(f.copy(f.seti("eq", tt, IS_TRUE)))
            elif t == "slice<u8>":
                f.bri("ne", ty, IS_STRING, fb_free)
                s = f.copy(f.load("i64", zv))
                n = f.copy(f.load("i64", s, disp=STR_LEN))
                ptr = f.copy(f.alui("add", s, STR_VAL))
                G.len_guard(f, n, d, fb_free)
                if G.has_elem_guard(d):
                    G.loop(f, n, lambda k, ptr=ptr, d=d: G.scalar_guard(f, f.load("u8", ptr, k, 1), d, False,
                                                                          fb_free))
                kargs += [ptr, n]
                lens[p["name"]] = n
            else:
                mut = t.startswith("mut")
                if mut:
                    refs[i] = f.copy(f.load("i64", zv))
                azv, n, buf = self.read_array(zv, mut, t.endswith("<f64>"), d, fb_free, fb_free, bufs[i])
                kargs += [buf, n]
                lens[p["name"]] = n
                if mut:
                    writeback.append((azv, n, buf, t.endswith("<f64>")))
        # the same reference passed twice would see its own writes in PHP
        mr = sorted(refs)
        for x in range(len(mr)):
            for y in range(x + 1, len(mr)):
                f.br("eq", refs[mr[x]], refs[mr[y]], fb_free)
        G.equal_len(f, c, lens, fb_free)
        out = None
        if ret != "void":
            out = f.slot(8)
            f.store("i64", out, f.li(0))
            kargs.append(out)
        st = f.call(c["symbol"], kargs, ret=I)
        f.bri("ne", f.alui("and", st, 0xFFFFFFFF), 0, fb_free)
        for azv, n, buf, elem_float in writeback:
            skip = f.label()
            f.bri("eq", n, 0, skip)
            arr = self.separate(azv)
            data = f.copy(f.load("i64", arr, disp=HT_DATA))
            kind = "f64" if elem_float else "i64"
            # every element already holds this type: only the values change
            G.loop(f, n, lambda k, data=data, buf=buf, kind=kind:
                   f.store(kind, f.alu("add", data, f.shifti("shl", k, 4)), f.load(kind, buf, k, 8)))
            f.place(skip)
        self.frees(bufs)
        if ret == "f64":
            f.store("f64", rv, f.load("f64", out))
            self.set_type(rv, IS_DOUBLE)
        elif ret == "i64":
            f.store("i64", rv, f.load("i64", out))
            self.set_type(rv, IS_LONG)
        elif ret == "bool":
            b = f.load("u8", out)
            f.store("i32", rv, f.alu("add", f.seti("ne", b, 0), f.li(IS_FALSE)), disp=8)
        else:
            self.set_type(rv, IS_TRUE)
        f.ret()
        f.place(fb_free)
        self.frees(bufs)
        f.place(fb)
        self.bump("fallbacks")
        self.set_type(rv, IS_NULL)
        f.ret()

    def gen_stats(self):
        f = self.f = self.m.func("bfa_glue_stats", [I, I])
        _, rv = f.params
        ht = f.call("_zend_new_array_0", [], ret=I)
        f.store("i64", rv, ht)
        self.set_type(rv, IS_ARRAY_EX)
        for name in ("calls", "fallbacks"):
            f.call("add_next_index_long", [rv, self.get(name)], ret=I)
        f.ret()

    def gen_probe(self):
        """probe(1.5, 7, true, "ab", [2.5, -3], &[0.5, 7]): 42 when every layout
        the glue reads is as expected (the by-reference array gets 4.25 at 0,
        separated from its other copy), else the number of the failed check.
        Above the 42 is the CRC-32 of the function this library was built for:
        one that PHP loaded at startup may be older than the deployed code."""
        f = self.f = self.m.func("bfa_glue_probe", [I, I])
        ex, rv = f.params
        code = f.var(I, "code")
        done = f.label()
        checks = iter(range(1, 100))

        def step():
            f.li(next(checks), d=code)
        step()
        f.bri("ne", f.load("u32", ex, disp=NUM_ARGS), 6, done)
        a = [f.copy(self.arg(ex, i)) for i in range(6)]
        step()
        f.bri("ne", f.load("u8", a[0], disp=8), IS_DOUBLE, done)
        f.bri("ne", f.fbits(f.load("f64", a[0])), f64_bits(1.5), done)
        step()
        f.bri("ne", f.load("u8", a[1], disp=8), IS_LONG, done)
        f.bri("ne", f.load("i64", a[1]), 7, done)
        step()
        f.bri("ne", f.load("u8", a[2], disp=8), IS_TRUE, done)
        step()
        f.bri("ne", f.load("u8", a[3], disp=8), IS_STRING, done)
        s = f.copy(f.load("i64", a[3]))
        f.bri("ne", f.load("i64", s, disp=STR_LEN), 2, done)
        f.bri("ne", f.load("u8", s, disp=STR_VAL), ord("a"), done)
        f.bri("ne", f.load("u8", s, disp=STR_VAL + 1), ord("b"), done)
        step()
        f.bri("ne", f.load("u8", a[4], disp=8), IS_ARRAY, done)
        arr = f.copy(f.load("i64", a[4]))
        f.bri("ne", f.load("u32", arr, disp=HT_COUNT), 2, done)
        f.bri("ne", f.load("u32", arr, disp=HT_USED), 2, done)
        f.bri("eq", f.alui("and", f.load("u32", arr, disp=HT_FLAGS), HASH_FLAG_PACKED), 0, done)
        data = f.copy(f.load("i64", arr, disp=HT_DATA))
        f.bri("ne", f.load("u8", data, disp=8), IS_DOUBLE, done)
        f.bri("ne", f.fbits(f.load("f64", data)), f64_bits(2.5), done)
        f.bri("ne", f.load("u8", data, disp=24), IS_LONG, done)
        f.bri("ne", f.load("i64", data, disp=16), -3, done)
        step()
        f.bri("ne", f.load("u8", a[5], disp=8), IS_REFERENCE, done)
        zv = f.copy(f.alui("add", f.load("i64", a[5]), REF_VAL))
        f.bri("ne", f.load("u8", zv, disp=8), IS_ARRAY, done)
        arr = f.copy(f.load("i64", zv))
        f.bri("ne", f.load("u32", arr, disp=HT_COUNT), 2, done)
        f.bri("ne", f.load("u32", arr, disp=HT_USED), 2, done)
        data = f.copy(f.load("i64", arr, disp=HT_DATA))
        f.bri("ne", f.load("u8", data, disp=8), IS_DOUBLE, done)
        f.bri("ne", f.fbits(f.load("f64", data)), f64_bits(0.5), done)
        step()
        # the caller keeps a copy: the array is shared and must be separated
        f.bri("le", f.load("u32", arr), 1, done)
        arr2 = self.separate(zv)
        f.br("eq", arr2, arr, done)
        f.store("f64", f.load("i64", arr2, disp=HT_DATA), f.lf(4.25))
        f.li(zlib.crc32(self.c["source"].encode()) << 8 | 42, d=code)
        f.place(done)
        f.store("i64", rv, code)
        self.set_type(rv, IS_LONG)
        f.ret()

    # -- tables and loading
    def arginfo(self, name, params):
        """zend_internal_arg_info[]: the return info, then one entry per argument."""
        items = [("quad", len(params)), ("quad", 0), ("long", 0), ("long", 0), ("quad", 0)]
        for pname, byref in params:
            items += [("addr", ("data", self.m.cstring(pname))), ("quad", 0),
                      ("long", SEND_BY_REF if byref else 0), ("long", 0), ("quad", 0)]
        self.m.table(name, items)

    def tables(self):
        m = self.m
        params = [(p["name"], p["type"].startswith("mut")) for p in self.c["params"]]
        self.arginfo("ai_call", params)
        self.arginfo("ai_stats", [])
        self.arginfo("ai_probe", [("a", False), ("b", False), ("c", False), ("s", False), ("xs", False),
                                  ("ys", True)])
        fe = []
        for fname, handler, ai, n in ((self.ext, "bfa_glue_call", "ai_call", len(params)),
                                      (self.ext + "_stats", "bfa_glue_stats", "ai_stats", 0),
                                      (self.ext + "_probe", "bfa_glue_probe", "ai_probe", 6)):
            # name, handler, argument info, their number; then only zeros: flags, and since 8.4 two pointers
            fe += [("addr", ("data", m.cstring(fname))), ("addr", ("func", handler)), ("addr", ("data", ai)),
                   ("quad", n), ("space", self.fe_size - 32)]
        fe.append(("space", self.fe_size))
        m.table("functions", fe)
        m.table("module", [
            ("quad", MODULE_ENTRY_SIZE | (self.api << 32)),      # size, zend_api
            ("quad", 0),                                          # zend_debug, zts
            ("quad", 0), ("quad", 0),                             # ini_entry, deps
            ("addr", ("data", m.cstring(self.ext))),              # name
            ("addr", ("data", "functions")),
            ("space", 8 * 5),                                     # startup .. info hooks
            ("addr", ("data", m.cstring("bfa-1"))),               # version
            ("quad", 0), ("quad", 0),                             # globals_size, globals_ptr
            ("space", 8 * 3),                                     # globals ctor/dtor, post_deactivate
            ("quad", 0),                                          # module_started, type
            ("quad", 0),                                          # handle
            ("quad", 0),                                          # module_number
            ("addr", ("data", m.cstring(self.build))),            # build_id
        ])

    def gen_register(self):
        f = self.f = self.m.func(self.ext + "_register", [I, I], ret=I, exported=True)
        path, version = f.params
        wrong, failed, done = f.label(), f.label(), f.label()
        # PHP_VERSION_ID / 100: the minor version the layouts were checked for
        lo, hi = self.minor * 100, self.minor * 100 + 99
        f.bri("lt", version, lo, wrong)
        f.bri("gt", version, hi, wrong)
        f.bri("ne", self.get("registered"), 0, done)
        h = f.call("dlopen", [path, f.li(RTLD_LAZY)], ret=I)
        bad_lib = f.label()
        f.bri("eq", h, 0, bad_lib)
        r = G.int32(f, f.call("zend_register_functions", [f.li(0), self.data("functions"), f.li(0),
                                                           f.li(MODULE_TEMPORARY)], ret=I))
        f.bri("ne", r, 0, failed)
        self.put("registered", f.li(1))
        f.place(done)
        f.ret(f.li(0))
        f.place(wrong)
        f.ret(f.li(1))
        f.place(bad_lib)
        f.ret(f.li(2))
        f.place(failed)
        f.ret(f.li(3))

    def gen_get_module(self):
        f = self.f = self.m.func("get_module", [], ret=I, exported=True)
        f.ret(self.data("module"))


def generate(contract, ext_name, target):
    g = Glue(contract, ext_name, target)
    g.gen_call()
    g.gen_stats()
    g.gen_probe()
    g.gen_register()
    g.gen_get_module()
    g.tables()
    for fn in g.m.funcs:
        A.optimize(fn)
    return g.m.emit()
