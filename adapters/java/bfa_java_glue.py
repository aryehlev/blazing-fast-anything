"""JNI boundary glue for a Java kernel, written as assembly (no C, no headers).

For a ported method `demo.Kernels.f(double[] xs, double k)` the port adds a
nested class `demo.Kernels$BfaKernels` declaring

    static native long f(double[] a0, double a1);     // the kernel call
    static native long f$stats(int which);            // calls (0) / fallbacks (1)

and this glue exports their JNI entry points, `Java_demo_Kernels_00024BfaKernels_f`
and `..._f_00024stats`, plus `JNI_OnLoad`. The JVM resolves those names
itself when the class's methods are first called; nothing is registered.

The JNI function table is reached through small trampolines appended to the
generated assembly (`env->functions[i]`: load the table from the JNIEnv,
jump through slot i), so every call to the JVM is a plain direct call in the
generated code. Slot numbers are fixed by the JNI specification and have
not moved since they were defined; JNI_OnLoad asks for JNI 1.8 through
GetEnv and checks GetVersion, and refuses to load (System.load throws, the
Java code keeps running) on anything older or unexpected.

What the entry point does, in order:

* scalars: `int` is sign-extended (its register's upper half is undefined),
  `boolean` is the low byte; the developer's domain is checked;
* arrays: null falls back (Java then throws its own NullPointerException);
  lengths and declared length/element domains are checked; an array that the
  kernel writes and another argument that is the same object fall back;
* arrays the kernel writes are copied in (GetXArrayRegion) and written back
  (SetXArrayRegion) only when the kernel returns OK, so a fallback after a
  partial update leaves them untouched; arrays it only reads are passed in
  place, between GetPrimitiveArrayCritical and ReleasePrimitiveArrayCritical
  (JNI_ABORT: nothing to copy back), with no other JNI call in between;
* the result goes back in the native method's return value; a fallback is a
  value the hook in the Java method recognises (a NaN with a BFA payload for
  double, a sentinel long for long, a value outside int's range for int, 2
  for boolean, 1 for void), after which the hook runs the original Java code.
  A kernel result that equals a sentinel is reported as a fallback too, so
  Java computes it again: never a wrong answer.
"""

import struct

import bfa_asm as A
import bfa_glue_common as G
from bfa_asm import F, I

# JNINativeInterface_ slots (jni.h order; 8 bytes each on 64-bit targets)
JNI = {"GetVersion": 4, "IsSameObject": 24, "GetArrayLength": 171,
       "GetByteArrayRegion": 200, "GetIntArrayRegion": 203, "GetLongArrayRegion": 204,
       "GetDoubleArrayRegion": 206, "SetByteArrayRegion": 208, "SetIntArrayRegion": 211,
       "SetLongArrayRegion": 212, "SetDoubleArrayRegion": 214,
       "GetPrimitiveArrayCritical": 222, "ReleasePrimitiveArrayCritical": 223}
# JNIInvokeInterface_ slots
VM = {"GetEnv": 6}
JNI_VERSION_1_8 = 0x00010008
JNI_ERR = -1
JNI_ABORT = 2
STACK_BYTES = 512          # arrays the kernel writes up to this size are copied to the stack
SYSCTL_NAME = 128
SYSCTL_BUF = 512

DOUBLE_FALLBACK = 0x7FF8BFA0FA11BAC5
LONG_FALLBACK = 0x8000BFA0FA11BAC5 - (1 << 64)
INT_FALLBACK = LONG_FALLBACK   # outside int's range
BOOL_FALLBACK = 2
VOID_FALLBACK = 1

ELEMS = {"f64": ("Double", 8), "i64": ("Long", 8), "i32": ("Int", 4), "u8": ("Byte", 1)}
LOADS = {"f64": "f64", "i64": "i64", "i32": "i32", "u8": "u8"}


class Unsupported(Exception):
    pass


def jni_mangle(s):
    """A Java name as JNI spells it in a native method's symbol."""
    out = []
    for ch in s:
        if ch == ".":
            out.append("_")
        elif ch == "_":
            out.append("_1")
        elif ch == ";":
            out.append("_2")
        elif ch == "[":
            out.append("_3")
        elif ch.isascii() and ch.isalnum():
            out.append(ch)
        else:
            out.append("_0%04x" % ord(ch))
    return "".join(out)


def jni_symbol(holder, method):
    return "Java_" + jni_mangle(holder) + "_" + jni_mangle(method)


def trampolines(target, names):
    """`env->functions->name(...)` as a tail jump: the arguments stay where the caller put them."""
    out = []
    for name in names:
        if name in VM:
            sym, off = "bfa_vm_" + name, 8 * VM[name]
        else:
            sym, off = "bfa_jni_" + name, 8 * JNI[name]
        label = target.sym(sym)
        if target.arch == "x86_64":
            out += ["\t.p2align\t4", f"{label}:", "\tmovq\t(%rdi), %r11", f"\tjmpq\t*{off}(%r11)"]
        else:
            out += ["\t.p2align\t2", f"{label}:", "\tldr\tx16, [x0]", f"\tldr\tx16, [x16, #{off}]", "\tbr\tx16"]
    return "\n".join(out) + "\n"


class Glue:
    def __init__(self, contract, target):
        self.c = contract
        self.t = target
        a = contract.get("adapter") or {}
        self.holder = a.get("holder")
        self.key = a.get("key")
        if not self.holder or not self.key:
            raise Unsupported("the contract names no holder class or native method")
        self.domain = contract.get("domain") or {}
        self.used = set()
        self.m = A.Module(target, title=(
            f"JNI boundary glue for {contract['function']} (generated by BFA, written as assembly).\n"
            f"Native methods of {self.holder}: {self.key} (the kernel call) and {self.key}$stats.\n"
            "Calls the JVM only through the JNI function table, as the JNI specification lays it out."))
        for name in ("calls", "fallbacks", "ok"):
            self.m.zeros(name, 8)

    def data(self, name):
        return self.f.addr(("data", name))

    def get(self, name):
        return self.f.load("i64", self.data(name))

    def put(self, name, v):
        self.f.store("i64", self.data(name), v)

    def bump(self, name):
        self.put(name, self.f.alui("add", self.get(name), 1))

    def jni(self, name, args, ret=I):
        self.used.add(name)
        return self.f.call("bfa_jni_" + name, args, ret=ret, local=True)

    # ------------------------------------------------------------ entry
    def gen_call(self):
        c = self.c
        params = c["params"]
        ret = c["returns"]
        classes = [I, I] + [F if p["type"] == "f64" else I for p in params]
        if sum(1 for x in classes if x == I) > (6 if self.t.arch == "x86_64" else 8):
            raise Unsupported("too many arguments for the JNI entry point to take in registers")
        ret_cls = F if ret == "f64" else I
        f = self.f = self.m.func(jni_symbol(self.holder, self.key), classes, ret=ret_cls, exported=True)
        env = f.params[0]
        args = f.params[2:]
        fb = f.label()          # fallback, nothing held
        self.bump("calls")
        f.bri("eq", self.get("ok"), 0, fb)
        kargs, lens, arrays, scalars = [], {}, [], []
        for p, v in zip(params, args):
            t = p["type"]
            d = self.domain.get(p["name"])
            if t == "f64":
                G.scalar_guard(f, v, d, True, fb)
                scalars.append(v)
            elif t in ("i32", "i64"):
                if t == "i32":
                    v = G.int32(f, v)
                G.scalar_guard(f, v, d, False, fb)
                scalars.append(v)
            elif t == "bool":
                v = f.seti("ne", f.alui("and", v, 0xFF), 0)
                scalars.append(v)
            elif t.startswith(("slice<", "mut_slice<")):
                elem = t[t.index("<") + 1:-1]
                if elem not in ELEMS:
                    raise Unsupported(f"array element type {elem}")
                f.bri("eq", v, 0, fb)  # null: Java throws NullPointerException
                n = G.int32(f, self.jni("GetArrayLength", [env, v]))
                G.len_guard(f, n, d, fb)
                lens[p["name"]] = n
                arrays.append({"obj": v, "n": n, "elem": elem, "mut": t.startswith("mut"), "d": d,
                               "name": p["name"]})
                scalars.append(None)
            else:
                raise Unsupported(f"parameter type {t}")
        G.equal_len(f, c, lens, fb)
        # an array the kernel writes must not be another argument too
        for i, a in enumerate(arrays):
            for b in arrays[i + 1:]:
                if (a["mut"] or b["mut"]) and a["elem"] == b["elem"]:
                    same = f.alui("and", self.jni("IsSameObject", [env, a["obj"], b["obj"]]), 0xFF)
                    f.bri("ne", same, 0, fb)
        # arrays the kernel writes: copies (stack when small, else malloc)
        frees = []
        fb_free = f.label()
        for a in arrays:
            if a["mut"]:
                a["buf"], a["stack"] = f.var(I, "buf"), f.slot(STACK_BYTES)
                f.mov(a["buf"], a["stack"])
                frees.append(a)
        for a in frees:
            width = ELEMS[a["elem"]][1]
            nbytes = f.shifti("shl", a["n"], width.bit_length() - 1) if width > 1 else a["n"]
            have = f.label()
            f.bri("le", nbytes, STACK_BYTES, have)
            f.mov(a["buf"], f.call("malloc", [nbytes], ret=I))
            f.bri("eq", a["buf"], 0, fb_free)
            f.place(have)
        for a in arrays:
            if a["mut"]:
                self.jni(f"Get{ELEMS[a['elem']][0]}ArrayRegion", [env, a["obj"], f.li(0), a["n"], a["buf"]])
                if G.has_elem_guard(a["d"]):
                    self.elem_guard(a, a["buf"], fb_free)
        # arrays it only reads: in place, inside a critical region
        held = []
        fb_release = f.label()
        for a in arrays:
            if a["mut"]:
                continue
            p = f.var(I, "elems")
            f.mov(p, self.jni("GetPrimitiveArrayCritical", [env, a["obj"], f.li(0)]))
            a["ptr"] = p
            ok = f.label()
            f.bri("ne", p, 0, ok)
            self.release(env, held)
            f.jmp(fb_free)
            f.place(ok)
            held.append(a)
        for a in held:
            if G.has_elem_guard(a["d"]):
                self.elem_guard(a, a["ptr"], fb_release)
        k = 0
        for p, s in zip(params, scalars):
            if s is not None:
                kargs.append(s)
            else:
                a = arrays[k]
                k += 1
                kargs += [a["buf"] if a["mut"] else a["ptr"], a["n"]]
        out = None
        if ret != "void":
            out = f.slot(8)
            f.store("i64", out, f.li(0))
            kargs.append(out)
        st = f.call(c["symbol"], kargs, ret=I)
        self.release(env, held)
        f.bri("ne", f.alui("and", st, 0xFFFFFFFF), 0, fb_free)
        # a result that reads as "fallback" is computed again by Java (before any write-back)
        if ret == "f64":
            f.br("eq", f.load("i64", out), f.li(DOUBLE_FALLBACK - (1 << 64)), fb_free)
        elif ret == "i64":
            f.br("eq", f.load("i64", out), f.li(LONG_FALLBACK), fb_free)
        for a in arrays:
            if a["mut"]:
                self.jni(f"Set{ELEMS[a['elem']][0]}ArrayRegion", [env, a["obj"], f.li(0), a["n"], a["buf"]])
        self.free(frees)
        if ret == "void":
            f.ret(f.li(0))
        elif ret == "f64":
            f.ret(f.load("f64", out))
        elif ret == "i64":
            f.ret(f.load("i64", out))
        elif ret == "i32":
            f.ret(f.load("i32", out))
        elif ret == "bool":
            f.ret(f.seti("ne", f.load("u8", out), 0))
        else:
            raise Unsupported(f"return type {ret}")
        f.place(fb_release)
        self.release(env, held)
        f.place(fb_free)
        self.free(frees)
        f.place(fb)
        self.bump("fallbacks")
        if ret == "f64":
            f.ret(f.ibits(f.li(DOUBLE_FALLBACK - (1 << 64))))
        else:
            f.ret(f.li({"i64": LONG_FALLBACK, "i32": INT_FALLBACK, "bool": BOOL_FALLBACK,
                        "void": VOID_FALLBACK}[ret]))

    def elem_guard(self, a, ptr, fail):
        f = self.f
        kind, width = LOADS[a["elem"]], ELEMS[a["elem"]][1]
        G.loop(f, a["n"], lambda k: G.scalar_guard(f, f.load(kind, ptr, k, width), a["d"], a["elem"] == "f64",
                                                   fail))

    def release(self, env, held):
        for a in reversed(held):
            self.jni("ReleasePrimitiveArrayCritical", [env, a["obj"], a["ptr"], self.f.li(JNI_ABORT)])

    def free(self, bufs):
        f = self.f
        for a in bufs:
            skip = f.label()
            f.br("eq", a["buf"], a["stack"], skip)
            f.call("free", [a["buf"]])
            f.place(skip)

    # ------------------------------------------------------------ stats
    def gen_stats(self):
        f = self.f = self.m.func(jni_symbol(self.holder, self.key + "$stats"), [I, I, I], ret=I, exported=True)
        which = G.int32(f, f.params[2])
        other = f.label()
        f.bri("ne", which, 0, other)
        f.ret(self.get("calls"))
        f.place(other)
        f.ret(self.get("fallbacks"))

    # ------------------------------------------------------------ load
    def gen_onload(self):
        f = self.f = self.m.func("JNI_OnLoad", [I, I], ret=I, exported=True)
        vm = f.params[0]
        bad = f.label()
        slot = f.slot(8)
        f.store("i64", slot, f.li(0))
        self.used.add("GetEnv")
        r = G.int32(f, f.call("bfa_vm_GetEnv", [vm, slot, f.li(JNI_VERSION_1_8)], ret=I, local=True))
        f.bri("ne", r, 0, bad)
        env = f.load("i64", slot)
        f.bri("eq", env, 0, bad)
        v = G.int32(f, self.jni("GetVersion", [env]))
        f.bri("lt", v, JNI_VERSION_1_8, bad)
        self.put("ok", f.li(1))
        f.ret(f.li(JNI_VERSION_1_8))
        f.place(bad)
        f.ret(f.li(JNI_ERR))

    def gen_sysctl(self):
        """macOS: `static native int sysctl0(byte[] name, byte[] out)` of bfa_native.BfaNative:
        sysctlbyname's value copied into out, its length, or -1."""
        f = self.f = self.m.func(jni_symbol("bfa_native.BfaNative", "sysctl0"), [I, I, I, I], ret=I,
                                 exported=True)
        env, _cls, name, out = f.params
        bad = f.label()
        f.bri("eq", name, 0, bad)
        f.bri("eq", out, 0, bad)
        n = G.int32(f, self.jni("GetArrayLength", [env, name]))
        f.bri("ge", n, SYSCTL_NAME, bad)
        nbuf = f.slot(SYSCTL_NAME)
        vbuf = f.slot(SYSCTL_BUF)
        lenp = f.slot(8)
        self.jni("GetByteArrayRegion", [env, name, f.li(0), n, nbuf])
        f.store("u8", nbuf, f.li(0), n, 1)
        f.store("i64", lenp, f.li(SYSCTL_BUF))
        r = G.int32(f, f.call("sysctlbyname", [nbuf, vbuf, lenp, f.li(0), f.li(0)], ret=I))
        f.bri("ne", r, 0, bad)
        got = f.load("i64", lenp)
        room = G.int32(f, self.jni("GetArrayLength", [env, out]))
        fits = f.label()
        f.br("le", got, room, fits)
        f.mov(got, room)
        f.place(fits)
        self.jni("SetByteArrayRegion", [env, out, f.li(0), got, vbuf])
        f.ret(got)
        f.place(bad)
        f.ret(f.li(-1))


def generate(contract, ext_name, target):
    g = Glue(contract, target)
    g.gen_call()
    g.gen_stats()
    g.gen_onload()
    if target.os == "macos":
        g.gen_sysctl()
    for fn in g.m.funcs:
        A.optimize(fn)
    text = g.m.emit()
    stubs = trampolines(target, sorted(g.used))
    head, sep, tail = text.partition("\t.text\n")
    return head + sep + stubs + tail


def double_fallback():
    return struct.unpack("<d", struct.pack("<Q", DOUBLE_FALLBACK))[0]
