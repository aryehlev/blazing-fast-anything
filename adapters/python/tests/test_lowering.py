"""Differential tests of the assembly lowering and the assembly glue.

    python3 adapters/python/tests/test_lowering.py [-v] [--cases N] [--no-glue] [--no-qemu] [name ...]

For every function in samples.py: lower it to assembly for this machine,
assemble and link it, then call the kernel (through ctypes) and the glue
(through a real import) on random inputs and compare with Python. A kernel
may decline any input (status 1), but when it answers it must agree with
Python exactly, and it must decline whenever Python raises. The kernels are
also assembled for the other supported targets. When this machine is not
AArch64 but has qemu-aarch64, ld.lld and the AArch64 C runtime
(/usr/aarch64-linux-gnu, for libm), the AArch64 Linux kernels are run too:
a freestanding runner, itself assembly, calls the kernel on the same cases
and dumps the results, which are compared the same way. On x86-64 the AVX2
lowering (four lanes per vector) is made too wherever there is a vector loop,
assembled for Linux and macOS, and run on the same cases when this CPU has
AVX2. Besides random inputs, every function gets the lane cases: every
sequence length from 0 to 33 and special values (NaN, -0.0, inf, extremes) at
every position of a 19-element sequence, which is where vector loops and
their scalar tails go wrong.

Needs a C compiler driver (cc/clang) only as assembler and linker.
"""

import builtins
import ctypes
import importlib
import inspect
import math
import os
import pickle
import random
import shutil
import struct
import subprocess
import sys
import tempfile
import types

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(HERE)), "common"))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

import bfa_analysis  # noqa: E402
import bfa_asm  # noqa: E402
import bfa_glue  # noqa: E402
import bfa_lower  # noqa: E402
import samples  # noqa: E402

ARCH = {"x86_64": "x86_64", "amd64": "x86_64", "aarch64": "aarch64", "arm64": "aarch64"}[os.uname().machine.lower()]
OS = {"linux": "linux", "darwin": "macos"}[sys.platform]
HOST = bfa_asm.Target(ARCH, OS)
CLANG_TARGETS = {("x86_64", "linux"): "x86_64-linux-gnu", ("aarch64", "linux"): "aarch64-linux-gnu",
                 ("x86_64", "macos"): "x86_64-apple-macos11", ("aarch64", "macos"): "arm64-apple-macos11"}

SPECIAL_F = [0.0, -0.0, 1.0, -1.0, 0.5, -2.5, 3.0, 1e300, -1e300, 1e-310, float("inf"), float("-inf"), float("nan"),
             2.0 ** 53, 2.0 ** 63, -2.0 ** 63, 7.25, 100.0, 101.0]
SPECIAL_I = [0, 1, -1, 2, -2, 3, 7, 63, 64, 100, 255, 256, -(1 << 63), (1 << 63) - 1, 1 << 53, -(1 << 53) - 1,
             1 << 32, 12345, -9999, 1 << 62]


LANE_F = [float("nan"), -0.0, 0.0, float("inf"), float("-inf"), 1e300, -1e300, 5e-324, 2.0 ** 53]
LANE_I = [0, -1, 1, (1 << 63) - 1, -(1 << 63), 1 << 62]


def host_has(feature):
    """Whether this CPU has `feature` (Linux /proc/cpuinfo spelling): /proc/cpuinfo on
    Linux, the `sysctl` command on macOS (the runtime's own way is tested in runtime_cpu)."""
    return feature in sysctl_features() if OS == "macos" else feature in _runtime()._features()


def sysctl_features():
    if ARCH == "x86_64":
        names = ["machdep.cpu.features", "machdep.cpu.leaf7_features", "machdep.cpu.extfeatures"]
        out = " ".join(subprocess.run(["sysctl", "-n", n], capture_output=True, text=True).stdout for n in names)
    else:
        out = subprocess.run(["sysctl", "hw.optional"], capture_output=True, text=True).stdout
    return _runtime()._darwin_features(ARCH, out)


def _runtime():
    import importlib.util

    if "bfa_port_runtime" not in sys.modules:
        spec = importlib.util.spec_from_file_location("bfa_port_runtime", os.path.join(HERE, "..", "port", "__init__.py"))
        mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = mod  # as an import does it
        spec.loader.exec_module(mod)
    return sys.modules["bfa_port_runtime"]


AVX2 = bfa_asm.Target(ARCH, OS, "avx2") if ARCH == "x86_64" else None
RUN_AVX2 = AVX2 is not None and host_has("avx2")


def cc():
    for c in (os.environ.get("CC"), "clang", "cc", "gcc"):
        if c and shutil.which(c):
            return c
    raise SystemExit("no assembler driver (clang, cc or gcc) found")


def contract_for(name):
    c = bfa_analysis.analyze(samples, name, HERE)
    c["symbol"] = "bfa_t_" + name
    return c


def rand_int(rng):
    r = rng.random()
    if r < 0.25:
        return rng.choice(SPECIAL_I)
    if r < 0.7:
        return rng.randint(-20, 20)
    if r < 0.9:
        return rng.randint(-10 ** 6, 10 ** 6)
    return rng.randint(-(1 << 64), 1 << 64)


def rand_float(rng):
    r = rng.random()
    if r < 0.3:
        return rng.choice(SPECIAL_F)
    if r < 0.8:
        return rng.uniform(-20, 20)
    return rng.uniform(-1e6, 1e6)


def rand_value(ty, rng):
    if ty == "bigint":
        return rand_int(rng)
    if ty == "f64":
        return rand_float(rng)
    if ty == "bool":
        return rng.random() < 0.5
    n = rng.choice([0, 1, 2, 3, 5, 8, 17, 70])
    elem = ty[ty.index("<") + 1:-1]
    if elem == "u8":
        data = bytes(rng.randrange(256) for _ in range(n))
        return bytearray(data) if ty.startswith("mut") else data
    if elem == "bigint":
        return [rng.randint(-50, 50) if rng.random() < 0.9 else rand_int(rng) for _ in range(n)]
    return [rand_float(rng) if rng.random() < 0.3 else rng.uniform(-50, 50) for _ in range(n)]


def lane_cases(types, rng):
    """Every sequence length 0..33, and each special value at every position
    of a 19-element sequence (two iterations of eight lanes, and a tail)."""
    seqs = [i for i, t in enumerate(types) if "<" in t]
    if not seqs:
        return []

    def base(n):
        args = [rand_value(t, rng) for t in types]
        for i in seqs:
            t = types[i]
            elem = t[t.index("<") + 1:-1]
            if elem == "u8":
                data = bytes(rng.randrange(256) for _ in range(n))
                args[i] = bytearray(data) if t.startswith("mut") else data
            elif elem == "bigint":
                args[i] = [rng.randint(-50, 50) for _ in range(n)]
            else:
                args[i] = [rng.uniform(-50, 50) for _ in range(n)]
        return args

    out = [base(n) for n in range(34)]
    for i in seqs:
        t = types[i]
        elem = t[t.index("<") + 1:-1]
        specials = LANE_F if elem == "f64" else [0, 255] if elem == "u8" else LANE_I
        for v in specials:
            for pos in range(19):
                args = base(19)
                seq = list(args[i])
                seq[pos] = v
                args[i] = type(args[i])(seq) if elem == "u8" else seq
                out.append(args)
    return out


def build(asm_files, out, extra=()):
    with tempfile.TemporaryDirectory() as tmp:
        objs = []
        for k, path in enumerate(asm_files):
            o = os.path.join(tmp, f"{k}.o")
            subprocess.run([cc(), "-c", path, "-o", o], check=True, capture_output=True, text=True)
            objs.append(o)
        ld = ["-undefined", "dynamic_lookup"] if OS == "macos" else []
        subprocess.run([cc(), "-shared", *objs, "-o", out, "-lm", *ld, *extra], check=True,
                       capture_output=True, text=True)


class Kernel:
    """Calls a kernel through ctypes with the kernel ABI."""

    CT = {"bigint": ctypes.c_int64, "f64": ctypes.c_double, "bool": ctypes.c_bool}
    ELEM = {"bigint": ctypes.c_int64, "i64": ctypes.c_int64, "i32": ctypes.c_int32, "f64": ctypes.c_double, "u8": ctypes.c_uint8,
            "bool": ctypes.c_bool}

    def __init__(self, lib, contract):
        self.c = contract
        self.fn = getattr(lib, contract["symbol"])
        self.fn.restype = ctypes.c_int32
        argt = []
        for p in contract["params"]:
            t = p["type"]
            if t in self.CT:
                argt.append(self.CT[t])
            else:
                argt += [ctypes.c_void_p, ctypes.c_size_t]
        if contract["returns"] != "void":
            argt.append(ctypes.c_void_p)
        self.fn.argtypes = [ctypes.c_void_p] if contract.get("block") else argt

    def __call__(self, args):
        """(status, result, mutated sequences) or None when an argument does not fit the ABI."""
        cargs, keep, bufs = [], [], []
        for p, v in zip(self.c["params"], args):
            t = p["type"]
            if t == "bigint":
                if not -(1 << 63) <= v < (1 << 63):
                    return None
                cargs.append(v)
            elif t in ("f64", "bool"):
                cargs.append(v)
            else:
                elem = t[t.index("<") + 1:-1]
                if elem == "bigint" and any(not -(1 << 63) <= x < (1 << 63) for x in v):
                    return None
                arr = (self.ELEM[elem] * max(1, len(v)))(*v)
                keep.append(arr)
                bufs.append((t, arr, len(v)))
                cargs += [ctypes.cast(arr, ctypes.c_void_p), len(v)]
        ret = self.c["returns"]
        out = None
        if ret != "void":
            out = (self.CT[ret])()
            cargs.append(ctypes.cast(ctypes.byref(out), ctypes.c_void_p))
        if self.c.get("block"):         # one array has them all
            words = [struct.unpack("<Q", struct.pack("<d", v))[0] if isinstance(v, float) else (v or 0) & ((1 << 64) - 1)
                     for v in (x.value if isinstance(x, ctypes.c_void_p) else x for x in cargs)]
            block = (ctypes.c_uint64 * len(words))(*words)
            cargs = [ctypes.addressof(block)]
        st = self.fn(*cargs)
        res = out.value if out is not None else None
        muts = [list(arr[:n]) for t, arr, n in bufs if t.startswith("mut")]
        return st, res, muts


QEMU_ROOT = "/usr/aarch64-linux-gnu"


def qemu_ready():
    return (ARCH != "aarch64" and shutil.which("qemu-aarch64") and shutil.which("ld.lld") and shutil.which("clang")
            and os.path.exists(os.path.join(QEMU_ROOT, "lib", "libm.so.6")))


class QemuKernel:
    """Runs an AArch64 Linux kernel under qemu-user on a batch of cases.

    The runner is generated assembly with its own _start; the C library is there
    for what kernels call. A table holds each case's x0-x7 and d0-d7, a loop loads them, calls the
    kernel and stores the status, and the statuses, results and mutated
    buffers are written to stdout with one write system call."""

    def __init__(self, contract, asm, tmp):
        self.c, self.asm, self.tmp = contract, asm, tmp

    def run(self, cases):
        c = self.c
        sym = c["symbol"]
        ret = c["returns"]
        n = len(cases)
        data, results = [], []
        rows = []          # per case: (x values, d values) as assembler expressions
        layout = []        # per case: (out offset, [(mut offset, elem, len)])
        size = 4 * n       # statuses first
        size = (size + 7) & ~7
        fits = []
        for k, args in enumerate(cases):
            xs, ds, muts, ok = [], [], [], True
            for p, v in zip(c["params"], args):
                t = p["type"]
                if t == "bigint":
                    ok &= -(1 << 63) <= v < (1 << 63)
                    xs.append(str(v & ((1 << 64) - 1)))
                elif t == "bool":
                    xs.append(str(int(v)))
                elif t == "f64":
                    ds.append(hex(struct.unpack("<Q", struct.pack("<d", v))[0]))
                    if c.get("block"):
                        xs.append(ds.pop())
                else:
                    elem = t[t.index("<") + 1:-1]
                    if elem in ("bigint", "i64"):
                        ok &= all(-(1 << 63) <= x < (1 << 63) for x in v)
                        items = [f"\t.quad\t{x & ((1 << 64) - 1)}" for x in v]
                        width = 8
                    elif elem == "i32":
                        items = [f"\t.long\t{x & 0xFFFFFFFF}" for x in v]
                        width = 4
                    elif elem == "f64":
                        items = [f"\t.quad\t{hex(struct.unpack('<Q', struct.pack('<d', x))[0])}" for x in v]
                        width = 8
                    else:
                        items = [f"\t.byte\t{int(x)}" for x in v]
                        width = 1
                    if not v:
                        xs += ["0", "0"]
                        if t.startswith("mut"):
                            muts.append((None, elem, 0))
                        continue
                    if t.startswith("mut"):
                        results.append(f"\t.p2align\t3\nM{k}_{len(muts)}:")
                        results += items
                        muts.append((size, elem, len(v)))
                        size += (len(v) * width + 7) & ~7
                        results.append("\t.p2align\t3")
                        xs += [f"M{k}_{len(muts) - 1}", str(len(v))]
                    else:
                        lab = f"I{k}_{len(data)}"
                        data += [f"\t.p2align\t3\n{lab}:", *items]
                        xs += [lab, str(len(v))]
            out = None
            if ret != "void":
                out = size
                results.append(f"\t.p2align\t3\nO{k}:\n\t.quad\t0")
                size += 8
                xs.append(f"O{k}")
            fits.append(ok)
            if c.get("block"):
                data += [f"\t.p2align\t3\nB{k}:", *(f"\t.quad\t{x}" for x in xs)]
                xs = [f"B{k}"]
            rows.append((xs + ["0"] * (8 - len(xs)), ds + ["0"] * (8 - len(ds))))
            layout.append((out, muts))
        if any(len(x) > 8 for x, _ in rows):
            raise AssertionError("more than 8 integer arguments")
        a = ["\t.text", "\t.globl\t_start", "_start:",
             "\tldr\tx19, =cases", f"\tldr\tx20, ={n}", "\tldr\tx21, =results",
             "1:", "\tcbz\tx20, 2f"]
        for i in range(4):
            a.append(f"\tldp\tx{2 * i}, x{2 * i + 1}, [x19, #{16 * i}]")
        for i in range(4):
            a.append(f"\tldp\td{2 * i}, d{2 * i + 1}, [x19, #{64 + 16 * i}]")
        a += [f"\tbl\t{sym}", "\tstr\tw0, [x21], #4", "\tadd\tx19, x19, #128", "\tsub\tx20, x20, #1", "\tb\t1b",
              "2:", "\tmov\tx0, #1", "\tldr\tx1, =results", f"\tldr\tx2, ={size}", "\tmov\tx8, #64", "\tsvc\t#0",
              "\tmov\tx0, #0", "\tmov\tx8, #93", "\tsvc\t#0", "\t.ltorg",
              "\t.data", "\t.p2align\t4", "cases:"]
        for xs, ds in rows:
            a += [f"\t.quad\t{v}" for v in xs + ds]
        a += data
        a += ["\t.p2align\t3", "results:", f"\t.zero\t{(4 * n + 7) & ~7}"] + results
        a.append("\t.section\t.note.GNU-stack,\"\",@progbits")
        rs, ks, exe = (os.path.join(self.tmp, f) for f in ("runner.s", "k_qemu.s", "runner"))
        with open(rs, "w") as fh:
            fh.write("\n".join(a) + "\n")
        with open(ks, "w") as fh:
            fh.write(self.asm)
        objs = []
        for src in (rs, ks):
            subprocess.run(["clang", "--target=aarch64-linux-gnu", "-c", src, "-o", src + ".o"], check=True,
                           capture_output=True, text=True)
            objs.append(src + ".o")
        lib = os.path.join(QEMU_ROOT, "lib")
        subprocess.run(["ld.lld", "-o", exe, *objs, "-dynamic-linker", "/lib/ld-linux-aarch64.so.1", "-L", lib,
                        "-l:libm.so.6", "-l:libc.so.6"], check=True, capture_output=True, text=True)
        p = subprocess.run(["qemu-aarch64", "-L", QEMU_ROOT, exe], capture_output=True, timeout=600)
        if p.returncode != 0 or len(p.stdout) != size:
            raise AssertionError(f"AArch64 runner failed (exit {p.returncode}, {len(p.stdout)}/{size} bytes): "
                                 f"{p.stderr.decode(errors='replace')[-400:]}")
        buf = p.stdout
        out = []
        for k in range(n):
            if not fits[k]:
                out.append(None)
                continue
            st = struct.unpack_from("<i", buf, 4 * k)[0]
            off, muts = layout[k]
            res = None
            if off is not None:
                raw = buf[off:off + 8]
                res = {"bigint": lambda b: struct.unpack("<q", b)[0], "f64": lambda b: struct.unpack("<d", b)[0],
                       "bool": lambda b: bool(b[0])}[ret](raw)
            mv = []
            for moff, elem, ln in muts:
                if moff is None:
                    mv.append([])
                elif elem in ("bigint", "i64", "i32"):
                    mv.append(list(struct.unpack_from(f"<{ln}{'i' if elem == 'i32' else 'q'}", buf, moff)))
                elif elem == "f64":
                    mv.append(list(struct.unpack_from(f"<{ln}d", buf, moff)))
                else:
                    mv.append([bool(x) if elem == "bool" else x for x in buf[moff:moff + ln]])
            out.append((st, res, mv))
        return out


def same(a, b, any_nan=False):
    """Bit-for-bit equality; with any_nan, every NaN equals every NaN (BFA's
    comparison policy, needed across architectures: the default NaN an
    invalid operation makes is negative on x86-64 and positive on AArch64)."""
    if type(a) is not type(b):
        return False
    if isinstance(a, float):
        if any_nan and math.isnan(a) and math.isnan(b):
            return True
        return struct.pack("<d", a) == struct.pack("<d", b)
    if isinstance(a, (list, bytearray)):
        return len(a) == len(b) and all(same(x, y, any_nan) for x, y in zip(a, b))
    return a == b


def run_python(fn, args):
    try:
        r = fn(*args)
        return True, r
    except Exception as e:  # noqa: BLE001
        return False, e


def check(name, cases, rng, verbose, glue_too=True, qemu=False):
    c = contract_for(name)
    fn = getattr(samples, name)
    consts = c["adapter"]["consts"]
    asm = bfa_lower.lower(c, c["source"], consts, HOST)
    with tempfile.TemporaryDirectory() as tmp:
        ks = os.path.join(tmp, "kernel.s")
        with open(ks, "w") as fh:
            fh.write(asm)
        for (arch, osn), triple in CLANG_TARGETS.items():
            if shutil.which("clang"):
                other = bfa_lower.lower(c, c["source"], consts, bfa_asm.Target(arch, osn))
                op = os.path.join(tmp, f"k_{arch}_{osn}.s")
                with open(op, "w") as fh:
                    fh.write(other)
                p = subprocess.run(["clang", f"--target={triple}", "-c", op, "-o", op + ".o"],
                                   capture_output=True, text=True)
                if p.returncode:
                    raise AssertionError(f"{name}: assembling for {arch}/{osn} failed:\n{p.stderr}")
        avx2 = None
        if AVX2 is not None:
            try:
                avx2 = bfa_lower.lower(c, c["source"], consts, AVX2)
            except bfa_lower.Unsupported:
                pass
        if avx2 is not None:
            for osn in ("linux", "macos"):
                text = avx2 if osn == OS else bfa_lower.lower(c, c["source"], consts, bfa_asm.Target(ARCH, osn, "avx2"))
                if "ymm" not in text or "vzeroupper" not in text:
                    raise AssertionError(f"{name}: the AVX2 lowering has no 256-bit code")
                if shutil.which("clang"):
                    op = os.path.join(tmp, f"k_avx2_{osn}.s")
                    with open(op, "w") as fh:
                        fh.write(text)
                    p = subprocess.run(["clang", f"--target={CLANG_TARGETS[(ARCH, osn)]}", "-c", op, "-o", op + ".o"],
                                       capture_output=True, text=True)
                    if p.returncode:
                        raise AssertionError(f"{name}: assembling the AVX2 kernel for {osn} failed:\n{p.stderr}")
        lib_path = os.path.join(tmp, "k.so")
        build([ks], lib_path)
        lib = ctypes.CDLL(lib_path)
        kern = Kernel(lib, c)
        ext = None
        if glue_too:
            ext = load_glue(c, name, fn, ks, tmp)
        answered = declined = 0
        types = [p["type"] for p in c["params"]]
        tally = {"answered": 0, "declined": 0}

        def judge(where, args, py_args, ok, want, r, cross=False):
            if r is None:
                return
            st, res, muts = r
            if st not in (0, 1):
                raise AssertionError(f"{name}{tuple(args)}{where}: status {st}")
            if st == 1:
                tally["declined"] += 1
                return
            tally["answered"] += 1
            if not ok:
                raise AssertionError(f"{name}{tuple(args)}{where}: Python raised {want!r}, kernel answered {res!r}")
            if c["returns"] == "bool":
                res = bool(res)
            if not same(want, res, cross):
                raise AssertionError(f"{name}{tuple(args)}{where}: Python {want!r}, kernel {res!r}")
            pm = [list(a) for a, t in zip(py_args, types) if t.startswith("mut")]
            if not same([list(x) for x in pm], muts, cross):
                raise AssertionError(f"{name}{tuple(args)}{where}: Python mutated to {pm}, kernel to {muts}")

        record = []
        inputs = [[rand_value(t, rng) for t in types] for _ in range(cases)] + lane_cases(types, rng)
        for args in inputs:
            # Python on copies (it may mutate)
            py_args = [type(a)(a) if isinstance(a, (list, bytearray)) else a for a in args]
            ok, want = run_python(fn, py_args)
            record.append((args, py_args, ok, want))
            k_args = [type(a)(a) if isinstance(a, (list, bytearray)) else a for a in args]
            judge("", args, py_args, ok, want, kern(k_args))
            if ext is None:
                continue
            # the glue: must behave exactly like Python, including exceptions
            g_args = [type(a)(a) if isinstance(a, (list, bytearray)) else a for a in args]
            gok, got = run_python(ext.call, g_args)
            if gok != ok or (ok and not same(want, got)) or (not ok and type(got) is not type(want)):
                raise AssertionError(f"{name}{tuple(args)} through the glue: Python {want!r}, glue {got!r}")
            if not same([a for a in py_args if isinstance(a, (list, bytearray))],
                        [a for a in g_args if isinstance(a, (list, bytearray))]):
                raise AssertionError(f"{name}{tuple(args)} through the glue: mutation differs")
        answered, declined = tally["answered"], tally["declined"]
        q = ""
        if avx2 is not None and RUN_AVX2:
            tally["answered"] = tally["declined"] = 0
            ka = os.path.join(tmp, "kernel_avx2.s")
            with open(ka, "w") as fh:
                fh.write(avx2)
            build([ka], os.path.join(tmp, "k_avx2.so"))
            kavx = Kernel(ctypes.CDLL(os.path.join(tmp, "k_avx2.so")), c)
            for args, py_args, ok, want in record:
                k_args = [type(a)(a) if isinstance(a, (list, bytearray)) else a for a in args]
                judge(" with AVX2", args, py_args, ok, want, kavx(k_args))
            q += f"; AVX2 {tally['answered']} answered, {tally['declined']} declined"
            if tally["answered"] == 0:
                raise AssertionError(f"{name}: the AVX2 kernel never answered")
        elif avx2 is not None:
            q += "; AVX2 assembled only (this CPU has no AVX2)"
        if qemu:
            tally["answered"] = tally["declined"] = 0
            arm = bfa_lower.lower(c, c["source"], consts, bfa_asm.Target("aarch64", "linux"))
            got = QemuKernel(c, arm, tmp).run([args for args, *_ in record])
            for (args, py_args, ok, want), r in zip(record, got):
                judge(" on AArch64", args, py_args, ok, want, r, cross=True)
            q += f"; AArch64 (qemu) {tally['answered']} answered, {tally['declined']} declined"
            if tally["answered"] == 0:
                raise AssertionError(f"{name}: the AArch64 kernel never answered")
        if verbose:
            g = ""
            if ext is not None:
                calls, fallbacks = ext.stats()
                g = f"; glue {calls} calls, {fallbacks} fallbacks"
            print(f"  {name}: {answered} answered, {declined} declined{g}{q}")
        if answered == 0:
            raise AssertionError(f"{name}: the kernel never answered")
        return answered, declined, avx2 is not None


def load_glue(c, name, fn, ks, tmp, bind=True, tag=""):
        import importlib.machinery
        import importlib.util
        ext_name = "bfa_t_" + name + "_ext" + tag
        glue = bfa_glue.generate(c, ext_name, HOST)
        gs = os.path.join(tmp, "glue.s")
        with open(gs, "w") as fh:
            fh.write(glue)
        ext_path = os.path.join(tmp, ext_name + importlib.machinery.EXTENSION_SUFFIXES[0])
        build([ks, gs], ext_path)
        loader = importlib.machinery.ExtensionFileLoader(ext_name, ext_path)
        spec = importlib.util.spec_from_file_location(ext_name, ext_path, loader=loader)
        ext = importlib.util.module_from_spec(spec)
        loader.exec_module(ext)
        ext.takes = c["adapter"]
        if bind:
            bound(ext, fn)
        return ext


def bound(ext, fn):
    """The native function for `fn`, as the runtime of a port makes it."""
    return ext.bind(fn, samples.__dict__, _runtime().names(ext.takes, fn, samples.__dict__))


BUILT = [0]


def built(name, tmp, tweak=None, bind=True):
    BUILT[0] += 1
    c = contract_for(name)
    if tweak:
        tweak(c)
    asm = bfa_lower.lower(c, c["source"], c["adapter"]["consts"], HOST)
    ks = os.path.join(tmp, name + ".s")
    with open(ks, "w") as fh:
        fh.write(asm)
    # a fresh extension name each time: CPython caches loaded extension modules
    return load_glue(c, name, getattr(samples, name), ks, tmp, bind, tag=str(BUILT[0]))


def expect(cond, what):
    if not cond:
        raise AssertionError(what)


def glue_guards():
    """The boundary glue's guards, one by one."""
    with tempfile.TemporaryDirectory() as tmp:
        # Not bound yet: a clear error, not a crash.
        ext = built("sum_squares", tmp, bind=False)
        try:
            ext.call([1, 2])
            raise AssertionError("unbound call did not raise")
        except RuntimeError:
            pass
        bound(ext, samples.sum_squares)
        expect(ext.call([1, 2, 3]) == 14, "sum_squares")
        # keyword arguments and wrong arity go to Python, which decides
        expect(ext.call(xs=[3]) == 9, "keyword call")
        for bad in ((), ([1], [2])):
            try:
                ext.call(*bad)
                raise AssertionError("wrong arity accepted")
            except TypeError:
                pass
        # subclasses and bools are not exact ints: Python handles them
        class MyInt(int):
            pass
        expect(ext.call([MyInt(2), True]) == 5, "int subclass / bool element")
        fn, g, other = samples.reductions, samples.__dict__, built("reductions", tmp, bind=False)
        names = _runtime().names(other.takes, fn, g)
        for k, wrong in enumerate(((fn, []), (fn, [], names), (fn, g), (fn, g, list(names)), (fn, g, names + (1,)), (fn, g, names[1:]),
                                   (fn, g, None))):
            try:
                other.bind(*wrong)
                raise AssertionError(f"bind accepted wrong arguments: {k}")
            except TypeError:
                pass
        fn = samples.sum_squares
        # What `bind` returns is the original to whoever asks: name, module, parameters, docstring.
        counts = sys.getrefcount(fn), sys.getrefcount(samples.__dict__)
        for doc in (None, "", "Squares, \u2014 summed.\n\n>>> 1\n", *["again"] * 100):
            fn.__doc__ = doc
            f = bound(ext, fn)
            expect(f([1, 2, 3]) == 14 and f.__doc__ == (doc or None), f"docstring {doc!r}: {f.__doc__!r}")
        fn.__doc__ = "\ud800"
        try:
            bound(ext, fn)
            raise AssertionError("bind accepted a docstring that is not text")
        except UnicodeEncodeError:
            pass
        fn.__doc__ = None
        expect((sys.getrefcount(fn), sys.getrefcount(samples.__dict__)) == counts, "bind leaks references")
        expect((f.__name__, f.__qualname__, f.__module__) == ("sum_squares", "sum_squares", "samples"), "its names")
        expect(f.__doc__ == "again" and list(inspect.signature(f).parameters) == ["xs"], "its signature")
        samples.sum_squares = f
        try:
            expect(pickle.loads(pickle.dumps(f)) is f, "pickled by its name")
        finally:
            samples.sum_squares = fn
        # A module constant that changes: the reference runs with the new value.
        ext = built("int_ops", tmp)
        before = ext.stats()
        old = samples.K
        try:
            samples.K = 4
            expect(ext.call(7, 3) == samples.int_ops(7, 3), "constant changed")
            samples.K = 3.0  # Python now raises TypeError, and so must the glue
            ok, got = run_python(ext.call, (7, 3))
            expect(not ok and isinstance(got, TypeError), "constant changed type")
        finally:
            samples.K = old
        expect(ext.stats()[1] == before[1] + 2, "constant guard did not fall back")
        expect(ext.call(7, 3) == samples.int_ops(7, 3), "constant restored")
        expect(ext.stats()[1] == before[1] + 2, "fell back with the original constant")
        # A constant that already is another one when the kernel is bound (an edited module).
        ext = built("int_ops", tmp, bind=False)
        for other in (4, 3.0, True, 1 << 70):
            samples.K = other
            try:
                bound(ext, samples.int_ops)
                raise AssertionError(f"bind accepted K = {other!r}")
            except RuntimeError as e:
                expect("`K` changed" in str(e), str(e))
            finally:
                samples.K = old
        bound(ext, samples.int_ops)
        expect(ext.call(7, 3) == samples.int_ops(7, 3) and ext.stats() == (1, 0), "bound with its constant")
        # What the kernel relies on by name, replaced while the program runs: in the module, in the builtins, in `math`.
        fake = types.SimpleNamespace(**{n: getattr(math, n) for n in ("sqrt", "fabs", "floor", "ceil", "isnan", "isinf", "isfinite")})
        fake.sqrt = lambda x: 1000.0
        for name, args, owner, attr, new in (
                ("reductions", ([1, 2], [0.5]), samples, "min", lambda xs: 1000), ("reductions", ([1, 2], [0.5]), builtins, "min", lambda xs: 1000),
                ("neg_and_abs", (3, -2.5), builtins, "abs", lambda x: 7), ("math_funcs", (2.5, 3), math, "sqrt", lambda x: 1000.0),
                ("math_funcs", (2.5, 3), samples, "math", fake), ("math_funcs", (2.5, 3), samples, "math", None),
                ("math_funcs", (2.5, 3), builtins, "float", lambda x: 0.5), ("math_funcs", (2.5, 3), math, "ceil", math.floor)):
            what, fn = f"{getattr(owner, '__name__', owner)}.{attr} replaced under {name}", getattr(samples, name)
            ext, later = built(name, tmp), built(name, tmp, bind=False)
            there, was = attr in vars(owner), vars(owner).get(attr)
            expect(same(ext.call(*args), fn(*args)) and ext.stats() == (1, 0), what)
            setattr(owner, attr, new)
            try:
                got, want = run_python(ext.call, args), run_python(fn, args)
                refused = None
                try:
                    bound(later, fn)
                except RuntimeError as e:
                    refused = str(e)
                shadowed = same(later.call(*args), want[1]) if refused is None else False
            finally:
                setattr(owner, attr, was) if there else delattr(owner, attr)
            expect(got[0] == want[0] and (same(got[1], want[1]) if got[0] else type(got[1]) is type(want[1])), f"{what}: {got}, not {want}")
            expect(ext.stats() == (2, 1), f"{what}: {ext.stats()}")
            expect(shadowed if owner is samples and attr == "min" else refused is not None and "is not Python's own" in refused, f"{what}: bound, {refused}")
            expect(same(ext.call(*args), fn(*args)) and ext.stats() == (3, 1), f"{what}, and put back: {ext.stats()}")
        # Domain and equal lengths declared by the developer.

        def tweak(c):
            c["domain"] = {"xs": {"max_len": 4, "allow_nan": False, "min": -10.0}}
            c["equal_len"] = [["xs", "ys"]]
        ext = built("dot", tmp, tweak)
        cases = [([1.0, 2.0], [3.0, 4.0], 0), ([1.0] * 5, [1.0] * 5, 1), ([float("nan")], [1.0], 1),
                 ([-11.0], [1.0], 1), ([1.0, 2.0], [1.0, 2.0, 3.0], 1), ([], [], 0)]
        for xs, ys, fell in cases:
            n = ext.stats()[1]
            got, want = ext.call(xs, ys), samples.dot(xs, ys)
            expect(same(got, want), f"dot{xs, ys}: {got} != {want}")
            expect(ext.stats()[1] - n == fell, f"dot{xs, ys}: fallback {ext.stats()[1] - n}, expected {fell}")
        # A list passed twice, once to be mutated: the reference sees aliasing.
        ext = built("histogram", tmp)
        a, b = [0, 1, 2, 3], [0, 1, 2, 3]
        n = ext.stats()[1]
        ext.call(a, a)
        samples.histogram(b, b)
        expect(a == b and ext.stats()[1] == n + 1, f"aliased lists: {a} != {b}")
        # References: nothing leaks, nothing is released twice.
        ext = built("scale_inplace", tmp)
        xs = [float(i) + 0.5 for i in range(100)]
        r0 = sys.getrefcount(xs)
        for _ in range(2000):
            ext.call(xs, 1.0)
        expect(sys.getrefcount(xs) == r0, "list refcount changed")
        k = 2.5
        rk = sys.getrefcount(k)
        for _ in range(2000):
            ext.call([1.0], k)
        expect(sys.getrefcount(k) == rk, "float refcount changed")
        ext = built("dot", tmp)
        xs = [1.5] * 70  # beyond the stack buffer
        for _ in range(2000):
            ext.call(xs, xs)
        expect(sys.getrefcount(xs) == r0, "list refcount changed (heap buffer)")
        calls, fallbacks = ext.stats()
        expect(calls == 2000 and fallbacks == 0, f"stats {calls, fallbacks}")


NAMES = [n for n, v in vars(samples).items() if callable(v) and getattr(v, "__module__", "") == "samples"]


def runtime_cpu():
    """A port's runtime reads this machine, and both kinds of Mac, the way BFA's engine does."""
    rt = _runtime()
    assert rt._machine() == (ARCH, OS), rt._machine()
    intel = ("FPU SSE SSE2 SSE3 PCLMULQDQ SSSE3 FMA CX16 SSE4.1 SSE4.2 MOVBE POPCNT AES AVX1.0 RDRAND F16C\n"
             "RDWRFSGS BMI1 AVX2 BMI2 ERMS RDSEED ADX\nSYSCALL XD EM64T LAHF LZCNT PREFETCHW RDTSCP")
    got = rt._darwin_features("x86_64", intel)
    want = {"pni", "ssse3", "fma", "cx16", "sse4_1", "sse4_2", "movbe", "popcnt", "aes", "avx", "rdrand", "f16c",
            "bmi1", "avx2", "bmi2", "rdseed", "adx", "lahf_lm", "abm", "3dnowprefetch", "pclmulqdq"}
    assert got == want, got ^ want
    m1 = ("hw.optional.arm.FEAT_DotProd: 1\nhw.optional.arm.FEAT_FP16: 1\nhw.optional.arm.FEAT_LSE: 1\n"
          "hw.optional.arm.FEAT_SVE: 0\nhw.optional.armv8_crc32: 1\nhw.optional.floatingpoint: 1")
    assert rt._darwin_features("aarch64", m1) == {"asimddp", "asimdhp", "fphp", "atomics", "crc32"}
    # This machine, read through a real glue module the way a port reads it.
    with tempfile.TemporaryDirectory() as tmp:
        ext = built("sum_squares", tmp, bind=False)
        rt._cache.clear()
        feats = rt._features(ext)
        if OS == "macos":
            ncpu = ext.sysctl(b"hw.ncpu")
            assert int.from_bytes(ncpu, "little") == os.cpu_count(), ncpu
            assert ext.sysctl(b"bfa.no.such.name") is None
            try:
                ext.sysctl("hw.ncpu")
                raise AssertionError("sysctl took a str")
            except TypeError:
                pass
            assert feats == sysctl_features(), feats ^ sysctl_features()
            assert ARCH != "aarch64" or {"asimddp", "atomics", "crc32"} <= feats, feats  # every Apple core has these
        else:
            assert not hasattr(ext, "sysctl")
        if ARCH == "x86_64":
            assert {"pni", "ssse3"} <= feats, feats
    return feats


def main(argv):
    verbose = "-v" in argv
    cases = 3000
    if "--cases" in argv:
        cases = int(argv[argv.index("--cases") + 1])
    names = [a for a in argv if a in NAMES] or NAMES
    rng = random.Random(1234)
    qemu = "--no-qemu" not in argv and bool(qemu_ready())
    if qemu:
        print("AArch64 kernels also run under qemu-user")
    elif ARCH != "aarch64":
        why = "--no-qemu" if "--no-qemu" in argv else "needs qemu-aarch64, ld.lld, clang and " + QEMU_ROOT
        print(f"AArch64 kernels are assembled only ({why})")
    if AVX2 is not None:
        print("AVX2 kernels " + ("also run" if RUN_AVX2 else "are assembled only (this CPU has no AVX2)"))
    failed, vector = [], []
    for n in names:
        try:
            if check(n, cases, rng, verbose, "--no-glue" not in argv, qemu)[2]:
                vector.append(n)
        except Exception as e:  # noqa: BLE001
            failed.append(n)
            print(f"FAIL {n}: {e}")
    print(f"{len(names) - len(failed)}/{len(names)} lowered functions agree with Python")
    if AVX2 is not None:
        print(f"{len(vector)} have an AVX2 version: {', '.join(vector)}")
    try:
        rt, feats = _runtime(), runtime_cpu()
        known = {f for f, _ in rt._DARWIN_X86 + rt._DARWIN_ARM} & feats
        print(f"runtime CPU check: ok ({ARCH}/{OS}: {' '.join(sorted(known)) or 'baseline only'})")
    except Exception as e:  # noqa: BLE001
        failed.append("runtime CPU check")
        print(f"FAIL runtime CPU check: {e!r}")
    if "--no-glue" not in argv:
        try:
            glue_guards()
            print("glue guards: ok")
        except Exception as e:  # noqa: BLE001
            failed.append("glue guards")
            print(f"FAIL glue guards: {e}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
