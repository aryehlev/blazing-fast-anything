#!/usr/bin/env python3
"""BlazinglyFastAnything language adapter for Python (protocol v1).

Speaks line-delimited JSON-RPC 2.0 over a private copy of stdout; the real
stdout and stderr both go to stderr so user code that prints cannot corrupt
the protocol. See docs/ADAPTER_PROTOCOL.md.
"""

import ast
import copy
import contextlib
import cProfile
import gc
import hashlib
import importlib
import io
import json
import os
import pstats
import random
import runpy
import shutil
import signal
import struct
import sys
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import bfa_analysis  # noqa: E402
import bfa_glue  # noqa: E402
import bfa_lower  # noqa: E402
import bfa_runtime  # noqa: E402

PROTOCOL_VERSION = 1
ADAPTER_VERSION = "0.1.0"

if hasattr(sys, "set_int_max_str_digits"):
    sys.set_int_max_str_digits(0)


# ------------------------------------------------------------------ codec
def encode(v):
    t = type(v)
    if v is None or t is bool or t is int:
        return v
    if t is float:
        return {"f": struct.unpack("<Q", struct.pack("<d", v))[0]}
    if t is bytes or t is bytearray:
        return {"b": bytes(v).hex()}
    if t is list:
        return [encode(x) for x in v]
    raise TypeError(f"unencodable value of type {t.__name__}")


def decode(j):
    if j is None or isinstance(j, (bool, int)):
        return j
    if isinstance(j, list):
        return [decode(x) for x in j]
    if isinstance(j, dict):
        if "f" in j:
            return struct.unpack("<d", struct.pack("<Q", int(j["f"])))[0]
        if "b" in j:
            return bytes.fromhex(j["b"])
    raise ValueError(f"cannot decode {j!r}")


def decode_arg(j, ptype):
    v = decode(j)
    if ptype == "mut_slice<u8>":
        return bytearray(v)
    return v


def fresh(args, mut_idx):
    """Copy only what the callee may mutate."""
    if not mut_idx:
        return args
    out = list(args)
    for i in mut_idx:
        v = out[i]
        out[i] = bytearray(v) if isinstance(v, bytearray) else list(v)
    return out


class _Timeout(BaseException):
    pass


def _on_alarm(signum, frame):
    raise _Timeout()


# ---------------------------------------------------------------- adapter
class Adapter:
    def __init__(self):
        self.root = os.getcwd()
        self.state_dir = None
        self.corpora = {}
        self.impls = {}
        self.originals = {}

    # -- lifecycle
    def initialize(self, root, state_dir=None, pin_cpu=None, **_):
        self.root = os.path.abspath(root)
        self.state_dir = os.path.abspath(state_dir or os.path.join(self.root, ".bfa"))
        os.chdir(self.root)
        if self.root not in sys.path:
            sys.path.insert(0, self.root)
        pinned = None
        if pin_cpu is not None and hasattr(os, "sched_setaffinity"):
            try:
                os.sched_setaffinity(0, {int(pin_cpu)})
                pinned = int(pin_cpu)
            except OSError:
                pinned = None
        signal.signal(signal.SIGALRM, _on_alarm)
        return {
            "protocol": PROTOCOL_VERSION,
            "name": "python",
            "version": ADAPTER_VERSION,
            "language": "python",
            "runtime": sys.version.split()[0],
            "implementation": sys.implementation.name,
            "pinned_cpu": pinned,
            "capabilities": ["discover", "inspect", "lower", "glue", "execute", "bench",
                             "profile", "capture", "test_env", "emit", "domain_guards"],
            "glue": bfa_glue.build_flags(),
        }

    def shutdown(self, **_):
        return {}

    # -- discovery & contracts
    def _resolve(self, function):
        module_name, _, qualname = function.rpartition(".")
        if not module_name:
            raise ValueError(f"expected module.function, got {function!r}")
        module = importlib.import_module(module_name)
        return module, qualname

    def _original(self, function):
        if function not in self.originals:
            module, qualname = self._resolve(function)
            self.originals[function] = getattr(module, qualname)
        return self.originals[function]

    def discover(self, **_):
        out = []
        for f in bfa_analysis.discover(self.root):
            try:
                c = self.inspect(f["function"])
                f["supported"] = True
                f["signature"] = c["signature"]
                f["lowerable"] = c["adapter"]["lowerable"]
                f["reason"] = c["adapter"].get("lower_error")
            except Exception as e:  # noqa: BLE001 - report, don't crash
                f["supported"] = False
                f["reason"] = str(e)
            out.append(f)
        return {"functions": out}

    def inspect(self, function, **_):
        module, qualname = self._resolve(function)
        try:
            c = bfa_analysis.analyze(module, qualname, self.root)
        except bfa_analysis.Unsupported as e:
            raise ValueError(f"{function}: {e}")
        sig = ", ".join(f"{p['name']}: {p['type']}" for p in c["params"])
        c["signature"] = f"({sig}) -> {c['returns']}"
        # Probe the lowering so callers know whether a deterministic seed exists.
        probe = dict(c, params=[dict(p, c_name=p["name"] + "_") for p in c["params"]])
        try:
            bfa_lower.lower(probe, "int32_t probe(void)", c["source"], c["adapter"]["consts"])
            c["adapter"]["lowerable"] = True
        except bfa_lower.Unsupported as e:
            c["adapter"]["lowerable"] = False
            c["adapter"]["lower_error"] = str(e)
        return c

    def lower(self, contract, prototype, **_):
        try:
            src = bfa_lower.lower(contract, prototype, contract["source"], contract["adapter"].get("consts", {}))
        except bfa_lower.Unsupported as e:
            return {"unsupported": str(e)}
        return {"language": "c", "source": src,
                "notes": "Exact lowering: checked int64 arithmetic, Python floor semantics, fallback on raise."}

    def glue(self, contract, ext_name, **_):
        return {"language": "c", "source": bfa_glue.generate(contract, ext_name), "entry": ext_name,
                **bfa_glue.build_flags()}

    # -- implementations
    def _impl(self, function, impl):
        if impl["kind"] == "reference":
            return self._original(function), None
        key = (function, impl["lib"])
        if key not in self.impls:
            module, _ = self._resolve(function)
            ext = bfa_runtime.load_ext(impl["ext"], impl["lib"])
            bfa_runtime.bind(ext, self._original(function), module)
            self.impls[key] = ext
        ext = self.impls[key]
        return ext.call, ext

    def load_corpus(self, id, contract, cases, **_):
        types = [p["type"] for p in contract["params"]]
        mut_idx = [i for i, t in enumerate(types) if t.startswith("mut_slice")]
        decoded = [[decode_arg(a, t) for a, t in zip(case, types)] for case in cases]
        self.corpora[id] = (decoded, mut_idx)
        return {"cases": len(decoded)}

    def drop_corpus(self, id, **_):
        self.corpora.pop(id, None)
        return {}

    def execute(self, function, impl, corpus, timeout_ms=2000, **_):
        fn, ext = self._impl(function, impl)
        cases, mut_idx = self.corpora[corpus]
        out = []
        for args in cases:
            a = fresh(args, mut_idx)
            before = ext.stats()[1] if ext else 0
            rec = {"ret": None, "mut": [], "error": None, "fallback": False, "timeout": False}
            signal.setitimer(signal.ITIMER_REAL, timeout_ms / 1000.0)
            try:
                r = fn(*a)
                signal.setitimer(signal.ITIMER_REAL, 0)
                try:
                    rec["ret"] = encode(r)
                except TypeError as e:
                    rec["error"] = f"BFA:UnencodableResult({e})"
            except _Timeout:
                rec["timeout"] = True
            except RecursionError:
                signal.setitimer(signal.ITIMER_REAL, 0)
                rec["error"] = "RecursionError"
            except Exception as e:  # noqa: BLE001
                signal.setitimer(signal.ITIMER_REAL, 0)
                rec["error"] = type(e).__name__
            finally:
                signal.setitimer(signal.ITIMER_REAL, 0)
            if not rec["timeout"]:
                rec["mut"] = [encode(a[i]) for i in mut_idx]
            if ext:
                rec["fallback"] = ext.stats()[1] > before
            out.append(rec)
        return {"outcomes": out}

    def bench(self, function, impl, corpus, inner=1, **_):
        """Time one pass over the corpus `inner` times; returns total ns."""
        fn, _ext = self._impl(function, impl)
        cases, mut_idx = self.corpora[corpus]
        gc_was = gc.isenabled()
        gc.disable()
        try:
            if mut_idx:
                total = 0
                for _ in range(inner):
                    for args in cases:
                        a = fresh(args, mut_idx)
                        t0 = time.perf_counter_ns()
                        try:
                            fn(*a)
                        except Exception:  # noqa: BLE001
                            pass
                        total += time.perf_counter_ns() - t0
                return {"ns": total}
            t0 = time.perf_counter_ns()
            for _ in range(inner):
                for args in cases:
                    try:
                        fn(*args)
                    except Exception:  # noqa: BLE001
                        pass
            return {"ns": time.perf_counter_ns() - t0}
        finally:
            if gc_was:
                gc.enable()

    # -- workload: profiling & input capture
    def _run_workload(self, script, args):
        path = os.path.join(self.root, script)
        saved_argv = sys.argv
        sys.argv = [path] + list(args or [])
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                runpy.run_path(path, run_name="__main__")
        except SystemExit as e:
            if e.code not in (None, 0):
                raise RuntimeError(f"workload exited with status {e.code}")
        finally:
            sys.argv = saved_argv

    def profile(self, script, args=None, **_):
        prof = cProfile.Profile()
        t0 = time.perf_counter()
        prof.enable()
        try:
            self._run_workload(script, args)
        finally:
            prof.disable()
        wall = time.perf_counter() - t0
        stats = pstats.Stats(prof).stats
        total = sum(tt for (_cc, _nc, tt, _ct, _callers) in stats.values()) or 1e-12
        funcs = []
        for (filename, line, name), (cc, nc, tt, ct, _callers) in stats.items():
            if not filename.startswith(self.root) or "/.bfa/" in filename:
                continue
            mod = bfa_analysis.module_name_for(filename, self.root)
            funcs.append({"function": f"{mod}.{name}", "line": line, "calls": nc,
                          "self_frac": tt / total, "cum_frac": min(1.0, ct / total),
                          "self_s": tt, "cum_s": ct})
        funcs.sort(key=lambda f: -f["cum_frac"])
        return {"wall_s": wall, "profiled_s": total, "functions": funcs}

    def capture(self, script, functions, args=None, limit=64, max_elems=1 << 16, seed=0, **_):
        """Run the workload with recording wrappers; reservoir-sample real
        arguments for each function (encoded immediately)."""
        rng = random.Random(seed)
        samples = {f: [] for f in functions}
        seen = {f: 0 for f in functions}
        restore = []

        def size(v):
            return len(v) if isinstance(v, (list, bytes, bytearray)) else 1

        for f in functions:
            module, qualname = self._resolve(f)
            orig = getattr(module, qualname)

            def wrapper(*a, __f=f, __orig=orig, **kw):
                if not kw and sum(size(x) for x in a) <= max_elems:
                    try:
                        enc = [encode(x) for x in a]
                    except TypeError:
                        enc = None
                    if enc is not None:
                        seen[__f] += 1
                        if len(samples[__f]) < limit:
                            samples[__f].append(enc)
                        else:
                            j = rng.randrange(seen[__f])
                            if j < limit:
                                samples[__f][j] = enc
                return __orig(*a, **kw)

            setattr(module, qualname, wrapper)
            restore.append((module, qualname, orig))
        try:
            self._run_workload(script, args)
        finally:
            for module, qualname, orig in restore:
                setattr(module, qualname, orig)
        return {"samples": samples, "calls": seen}

    # -- integration: tests, replay, emission
    def test_env(self, overrides, **_):
        spec = []
        for o in overrides:
            module, _, qualname = o["function"].rpartition(".")
            spec.append({"module": module, "qualname": qualname, "ext": o["ext"], "lib": o["lib"]})
        payload = json.dumps(spec, sort_keys=True)
        d = os.path.join(self.state_dir, "pyenv", hashlib.sha256(payload.encode()).hexdigest()[:12])
        os.makedirs(d, exist_ok=True)
        shutil.copy(os.path.join(HERE, "bfa_runtime.py"), os.path.join(d, "bfa_runtime.py"))
        with open(os.path.join(d, "sitecustomize.py"), "w") as fh:
            fh.write("# Generated by BFA: installs candidate kernels for a test/replay run.\n"
                     "import bfa_runtime\nbfa_runtime.install_from_env()\n")
        pp = [d, self.root] + ([os.environ["PYTHONPATH"]] if os.environ.get("PYTHONPATH") else [])
        return {"env": {"PYTHONPATH": os.pathsep.join(pp), "BFA_OVERRIDES": payload}}

    def emit(self, kernels, out_dir, **_):
        os.makedirs(out_dir, exist_ok=True)
        entries = []
        for k in kernels:
            module, _, qualname = k["function"].rpartition(".")
            fname = os.path.basename(k["lib"])
            shutil.copy(k["lib"], os.path.join(out_dir, fname))
            entries.append((module, qualname, k["ext"], fname))
        with open(os.path.join(HERE, "bfa_runtime.py")) as fh:
            runtime = fh.read()
        body = runtime.split('"""', 2)[2]  # drop the runtime's module docstring
        names = "\n".join(f"    {m}.{q}" for m, q, _e, _f in entries)
        text = (
            '"""Native kernels generated by BlazinglyFastAnything.\n\n'
            "    import bfa_native; bfa_native.install_all()\n\n"
            "replaces each function below with its verified native kernel. Behaviour is\n"
            "identical for every input: anything a kernel does not handle falls back to the\n"
            "original Python. Set BFA_DISABLE=1 to turn it off without code changes.\n\n"
            + names + '\n"""' + body
            + "\n_HERE = os.path.dirname(os.path.abspath(__file__))\n"
            + f"KERNELS = {entries!r}\n\n\n"
            + "def install_all():\n"
            + "    \"\"\"Install every kernel in KERNELS; returns the native callables.\"\"\"\n"
            + '    if os.environ.get("BFA_DISABLE") == "1":\n'
            + "        return []\n"
            + "    return [install(m, q, e, os.path.join(_HERE, f)) for m, q, e, f in KERNELS]\n"
        )
        path = os.path.join(out_dir, "bfa_native.py")
        with open(path, "w") as fh:
            fh.write(text)
        return {"files": sorted(os.listdir(out_dir)), "module": path,
                "usage": "import bfa_native; bfa_native.install_all()"}


def serve():
    rpc_out = os.fdopen(os.dup(1), "w", buffering=1)
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    adapter = Adapter()
    for line in sys.stdin:
        if not line.strip():
            continue
        req = json.loads(line)
        rid = req.get("id")
        method = req.get("method", "")
        params = req.get("params") or {}
        try:
            fn = getattr(adapter, method, None)
            if fn is None or method.startswith("_"):
                raise AttributeError(f"unknown method {method!r}")
            resp = {"jsonrpc": "2.0", "id": rid, "result": fn(**params)}
        except Exception as e:  # noqa: BLE001
            resp = {"jsonrpc": "2.0", "id": rid, "error": {
                "code": -32000, "message": f"{type(e).__name__}: {e}",
                "data": traceback.format_exc(limit=6)}}
        rpc_out.write(json.dumps(resp) + "\n")
        if method == "shutdown":
            break


if __name__ == "__main__":
    serve()
