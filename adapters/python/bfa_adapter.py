#!/usr/bin/env python3
"""BlazinglyFastAnything language adapter for Python (protocol v1).

Speaks line-delimited JSON-RPC 2.0 over a private copy of stdout; the real
stdout and stderr both go to stderr so user code that prints cannot corrupt
the protocol. See docs/ADAPTER_PROTOCOL.md.
"""

import contextlib
import cProfile
import functools
import inspect
import gc
import hashlib
import importlib
import importlib.util
import io
import json
import math
import os
import pstats
import random
import runpy
import signal
import struct
import sys
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "common"))  # the assembly writer and the lowering
sys.path.insert(0, HERE)

import bfa_analysis  # noqa: E402
import bfa_asm  # noqa: E402
import bfa_edits  # noqa: E402
import bfa_glue  # noqa: E402
import bfa_lower  # noqa: E402
import bfa_pyedits  # noqa: E402
import bfa_pyprofile  # noqa: E402
import bfa_replay  # noqa: E402
import bfa_runtime  # noqa: E402

PROTOCOL_VERSION = 1
ADAPTER_VERSION = "0.2.0"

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
class Adapter(bfa_edits.Edits):
    NAME, DISPLAY, SOURCE = "python", "Python", bfa_pyedits.PySource

    def __init__(self):
        self.root = os.getcwd()
        self.state_dir = None
        self.corpora = {}
        self.impls = {}
        self.originals = {}
        self.cases = {}
        self.types = {}

    # -- lifecycle
    def initialize(self, root, state_dir=None, pin_cpu=None, types=None, **_):
        self.root = os.path.realpath(root)
        self.types = types or {}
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
                             "profile", "capture", "domain_guards", "replay", "plant",
                             "port"] + self.EDIT_CAPABILITIES,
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
        try:
            try:
                return self._contract(function)
            except bfa_analysis.NoReturnType:
                # Its code says it: the lowering of a return is exact, so it accepts at most one of these.
                for returns in ("None", "int", "float", "bool"):
                    c = self._contract(function, returns)
                    if c["adapter"]["lowerable"]:
                        return c
                raise
        except bfa_analysis.Unsupported as e:
            raise ValueError(f"{function}: {e}")

    def _contract(self, function, returns=None):
        module, qualname = self._resolve(function)
        c = bfa_analysis.analyze(module, qualname, self.root, self.types.get(function), returns)
        sig = ", ".join(f"{p['name']}: {p['type']}" for p in c["params"])
        c["signature"] = f"({sig}) -> {c['returns']}"
        # Probe the lowering so callers know whether a deterministic seed exists.
        try:
            bfa_lower.lower(dict(c, symbol="probe"), c["source"], c["adapter"]["consts"], self._target(None))
            c["adapter"]["lowerable"] = True
        except (bfa_lower.Unsupported, ValueError) as e:
            c["adapter"]["lowerable"] = False
            c["adapter"]["lower_error"] = str(e)
        return c

    @staticmethod
    def _target(target):
        """bfa_asm.Target for {"arch", "os", "simd"} (default: this machine, baseline)."""
        t = target or {}
        m = os.uname().machine.lower() if hasattr(os, "uname") else ""
        arch = t.get("arch") or {"amd64": "x86_64", "arm64": "aarch64"}.get(m, m)
        osname = t.get("os") or {"darwin": "macos"}.get(sys.platform, sys.platform)
        return bfa_asm.Target(arch, osname, t.get("simd"))

    def lower(self, contract, target=None, **_):
        try:
            asm = bfa_lower.lower(contract, contract["source"], contract["adapter"].get("consts", {}),
                                  self._target(target))
        except (bfa_lower.Unsupported, ValueError) as e:
            return {"unsupported": str(e)}
        isa = ("AVX2: four f64 lanes per vector instruction, every SSE instruction in its VEX form"
               if (target or {}).get("simd") == "avx2" else "baseline instruction set only")
        return {"language": "asm", "source": asm,
                "notes": "Exact lowering, written straight to assembly: checked int64 arithmetic, Python floor "
                         f"semantics, fallback on raise; {isa}."}

    def glue(self, contract, ext_name, target=None, **_):
        try:
            asm = bfa_glue.generate(contract, ext_name, self._target(target))
        except (bfa_glue.Unsupported, ValueError) as e:
            raise ValueError(f"no boundary glue for {contract.get('function')}: {e}")
        return {"language": "asm", "source": asm, "entry": ext_name, **bfa_glue.build_flags()}

    # -- implementations
    def _impl(self, function, impl):
        if impl["kind"] == "reference":
            return self._original(function), None
        key = (function, impl["lib"])
        if key not in self.impls:
            module, _ = self._resolve(function)
            ext = bfa_runtime.load_ext(impl["ext"], impl["lib"])
            self.impls[key] = (bfa_runtime.bind(ext, self._original(function), module), ext)
        return self.impls[key]

    def load_corpus(self, id, contract, cases, **_):
        types = [p["type"] for p in contract["params"]]
        mut_idx = [i for i, t in enumerate(types) if t.startswith("mut_slice")]
        decoded = [[decode_arg(a, t) for a, t in zip(case, types)] for case in cases]
        self.corpora[id] = (decoded, mut_idx)
        return {"cases": len(decoded)}

    def drop_corpus(self, id, **_):
        self.corpora.pop(id, None)
        self.cases.pop(id, None)
        return {}

    def execute(self, function, impl, corpus, timeout_ms=2000, budget_ms=None, **_):
        fn, ext = self._impl(function, impl)
        cases, mut_idx = self.corpora[corpus]
        out = []
        end = time.monotonic() + budget_ms / 1000.0 if budget_ms else math.inf
        for args in cases:
            if time.monotonic() > end:
                out.append({"timeout": True})
                continue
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
    def _run_workload(self, script=None, module=None, args=None, before=None):
        """`before` is called once the workload's import path is in place."""
        saved = sys.argv, list(sys.path)
        try:
            if script:
                sys.path.insert(0, os.path.dirname(os.path.join(self.root, script)))
            if before:
                before()
            with contextlib.redirect_stdout(io.StringIO()):
                if module:
                    sys.argv = [module] + list(args or [])
                    runpy.run_module(module, run_name="__main__", alter_sys=True)
                else:
                    path = os.path.join(self.root, script)
                    sys.argv = [path] + list(args or [])
                    runpy.run_path(path, run_name="__main__")
        except SystemExit as e:
            if e.code not in (None, 0):
                raise RuntimeError(f"workload exited with status {e.code}")
        finally:
            sys.argv, sys.path[:] = saved

    def _entry_file(self, script, module):
        if script:
            return os.path.abspath(os.path.join(self.root, script))
        try:
            spec = importlib.util.find_spec(module)
            return os.path.abspath(spec.origin) if spec and spec.origin else None
        except (ImportError, ValueError):
            return None

    def profile(self, script=None, module=None, args=None, **_):
        entry = self._entry_file(script, module)
        before = bfa_pyprofile.costs()
        prof = cProfile.Profile()
        t0 = time.perf_counter()
        prof.enable()
        try:
            self._run_workload(script, module, args)
        finally:
            prof.disable()
        wall = time.perf_counter() - t0
        stats = pstats.Stats(prof).stats
        everything = sum(x[2] for x in stats.values())
        stats = bfa_pyprofile.settled(stats, bfa_pyprofile.least(before, bfa_pyprofile.costs()))
        total = sum(x[2] for x in stats.values()) or 1e-12
        wall = max(total, wall - (everything - total))
        rows = {}
        for (filename, line, name), (_cc, nc, tt, ct, callers) in stats.items():
            if not filename.startswith(self.root + os.sep):
                continue
            rel = os.path.relpath(filename, self.root)
            # only below the project root: the checkout itself may live in ~/.bfa
            if {".bfa", "bfa_native"} & set(rel.split(os.sep)[:-1]):
                continue
            base = os.path.basename(filename)
            fid, first, own = self._profiled(filename, line, name)
            row = rows.setdefault(fid, {"function": fid, "file": rel, "name": fid.rpartition(".")[2], "line": first, "calls": 0,
                                        "self": 0.0, "total": 0.0, "callers": set()})
            row["portable"] = (os.path.abspath(filename) != entry and not base.startswith("test_")
                               and not base.endswith("_test.py") and not fid.endswith(">") and name != "_bfa_native")
            row["self"] += tt
            row["total"] = max(row["total"], ct, row["self"])
            row["calls"] += nc if own else 0
            row["callers"] |= {self._profiled(*c)[0] for c in callers if c[0].startswith(self.root + os.sep)} - {fid}
        for row in rows.values():
            row.update(self_frac=row["self"] / total, cum_frac=min(1.0, row["total"] / total), callers=sorted(row["callers"])[:8])
        return {"wall_s": wall, "profiled_s": total, "functions": sorted(rows.values(), key=lambda f: -f["self"])}

    def _profiled(self, filename, line, name):
        """(id, line, whether it is this function) of the function that a row of the profile belongs to: a comprehension
        or a lambda is part of the function it is written in."""
        rel = os.path.relpath(filename, self.root)
        with contextlib.suppress(OSError, ValueError):      # else a file that was edited or removed since
            t = self._text(rel)
            f = t.at_line(line) if name.startswith("<") and name != "<module>" else \
                next((f for f in t.functions if f.name == name and t.first_line(f) == line), None)
            if f:
                return self.edit_id(rel, t, f), t.first_line(f), f.name == name
        return f"{bfa_analysis.module_name_for(filename, self.root)}.{name}", line, True

    def capture(self, functions, script=None, module=None, args=None, limit=160, max_elems=1 << 16, seed=0,
                general=False, **_):
        """Run the workload with recording wrappers; reservoir-sample real
        arguments for each function (encoded immediately, before the call can
        mutate them). `general` uses the replay codec (any type). `types`
        says what all calls passed for the parameters without a usable hint."""
        rng = random.Random(seed)
        types = {}
        samples = {f: [] for f in functions}
        seen = {f: 0 for f in functions}
        skipped = {f: 0 for f in functions}
        distinct = {f: set() for f in functions}
        restore = []
        enc = bfa_replay.genc if general else encode

        def size(v):
            return bfa_replay.size_of(v, max_elems + 1) if general else \
                (len(v) if isinstance(v, (list, bytes, bytearray)) else 1)

        def record(f, owner, attr, orig):
            untyped = bfa_analysis.untyped(orig)
            got = types.setdefault(f, {})

            def wrapper(*a, **kw):
                for i, name in untyped:
                    t = bfa_analysis.type_of(a[i] if i < len(a) else kw.get(name))
                    if name not in got:
                        got[name] = t
                    elif t != got[name]:
                        got[name] = bfa_analysis.same_type(got[name], t)
                ok = not kw and sum(size(x) for x in a) <= max_elems
                e = None
                if ok:
                    try:
                        e = [enc(x) for x in a]
                    except (TypeError, RecursionError):
                        e = None
                    if e is not None and general and not bfa_replay.replayable(e):
                        e = None
                if e is None:
                    skipped[f] += 1
                else:
                    seen[f] += 1
                    if len(distinct[f]) < 100000:
                        distinct[f].add(hashlib.sha1(json.dumps(e, sort_keys=True).encode()).digest())
                    if len(samples[f]) < limit:
                        samples[f].append(e)
                    else:
                        j = rng.randrange(seen[f])
                        if j < limit:
                            samples[f][j] = e
                return orig(*a, **kw)

            functools.update_wrapper(wrapper, orig)
            kept = vars(owner)[attr]
            if isinstance(kept, staticmethod):
                wrapper = staticmethod(wrapper)
            elif kept is not orig:
                raise ValueError(f"{f}: a {type(kept).__name__} can't be replayed")
            setattr(owner, attr, wrapper)
            restore.append((owner, attr, kept))

        def record_all():
            failed = None
            for f in functions:
                try:
                    name, qualname = self._split(f)
                    module = importlib.import_module(name)
                    record(f, *self._member(module, qualname))
                except Exception as e:  # noqa: BLE001 - another workload's, perhaps
                    failed = e
                    continue
                # A script imports what is next to it by another name: that is another copy of the module.
                here = bfa_analysis.module_name_for(module.__file__, self.root)
                if here != name:
                    with contextlib.suppress(Exception):
                        record(f, *self._member(importlib.import_module(here), qualname))
            if failed and not restore:
                raise failed

        try:
            self._run_workload(script, module, args, record_all)
        finally:
            for owner, attr, orig in reversed(restore):
                setattr(owner, attr, orig)
        return {"samples": samples, "calls": seen, "skipped": skipped,
                "distinct": {f: len(d) for f, d in distinct.items()}, "types": types}

    # -- replay (general values, black-box implementations)
    def _lookup(self, function):
        """(owner, attribute, current value) for module.qualname, where the
        qualname may be Class.method."""
        module_name, qualname = self._split(function)
        return self._member(importlib.import_module(module_name), qualname)

    @staticmethod
    def _member(owner, qualname):
        *classes, name = qualname.split(".")
        for c in classes:
            owner = getattr(owner, c)
        return owner, name, getattr(owner, name)

    def _split(self, function):
        """Longest importable module prefix of a dotted function id."""
        parts = function.split(".")
        for i in range(len(parts) - 1, 0, -1):
            mod = ".".join(parts[:i])
            try:
                if importlib.util.find_spec(mod) is not None:
                    return mod, ".".join(parts[i:])
            except (ImportError, ValueError):
                continue
        raise ValueError(f"cannot resolve {function!r} to module.function")

    # -- its text (bfa_edits)
    def functions(self):
        return bfa_analysis.discover(self.root)

    def edit_id(self, rel, t, f):
        mod = bfa_analysis.module_name_for(os.path.join(self.root, rel), self.root)
        return f"{mod}.{f.qual}" + (f"#{f.nth + 1}" if f.nth else "")

    def _file_of(self, function):
        spec = importlib.util.find_spec(self._split(function)[0])
        rel = os.path.relpath(os.path.realpath(spec.origin or ""), self.root)
        if rel.startswith("..") or not rel.endswith(".py"):
            raise ValueError(f"{function} is not in the project")
        return rel

    def function_source(self, function, file=None, line=None, **_):
        function = self.own_id(function, file)
        try:
            return self.edit_source(function, file, line)
        except (OSError, ValueError):
            if file:
                raise
        fn = inspect.unwrap(self._lookup(function)[2])      # the module has it from another one
        return self.edit_source(function, os.path.relpath(inspect.getsourcefile(fn), self.root), inspect.getsourcelines(fn)[1])

    def load_cases(self, id, cases, **_):
        self.cases[id] = [[bfa_replay.gdec(a) for a in case] for case in cases]
        return {"cases": len(self.cases[id])}

    def _replay_impl(self, function, impl):
        kind = (impl or {}).get("kind", "current")
        if kind == "current":
            return self._lookup(function)[2]
        if kind == "source":
            module_name, qualname = self._split(function)
            module = importlib.import_module(module_name)
            ns = dict(module.__dict__)
            exec(compile(impl["source"], f"<bfa:{impl.get('label', 'mutant')}>", "exec"), ns)
            return ns[qualname.split(".")[-1]]
        raise ValueError(f"unknown replay implementation {kind!r}")

    def run_cases(self, function, id, impl=None, timeout_ms=2000, budget_ms=None, start=0, count=None, stop_on_timeout=False,
                  **_):
        fn = self._replay_impl(function, impl)
        cases = self.cases[id]
        end = len(cases) if count is None else min(len(cases), start + count)
        out = []
        until = time.monotonic() + budget_ms / 1000.0 if budget_ms else math.inf
        for args in cases[start:end]:
            if time.monotonic() > until:
                out.append({"timeout": True})
                continue
            a = bfa_replay.fresh_args(args)
            rec = {"ret": None, "mut": [], "error": None, "fallback": False, "timeout": False}
            signal.setitimer(signal.ITIMER_REAL, timeout_ms / 1000.0)
            try:
                r = fn(*a)
                signal.setitimer(signal.ITIMER_REAL, 0)
                rec["ret"] = bfa_replay.genc(r)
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
                rec["mut"] = [bfa_replay.genc(x) for x in a]
            out.append(rec)
            if rec["timeout"] and stop_on_timeout:
                break
        return {"outcomes": out, "native": self.native_status().get("kernels", {}).get(function)}

    def native_status(self, **_):
        mod = sys.modules.get("bfa:" + self.root.replace(".", ":") + ".bfa_native")
        return {"present": os.path.exists(os.path.join(self.root, "bfa_native", "kernels.json")),
                "imported": mod is not None, "kernels": mod.status() if mod else {}}

    def plant(self, function, count=3, seed=0, **_):
        src = self.function_source(function)
        _rel, t, f = self._place(function, src["file"], src["line"])
        return {"mutants": bfa_replay.plant(src["source"], count, seed, t.first_line(f))}

    def port_files(self, **_):
        """Runtime and build script shipped in bfa_native/ of a port patch."""
        d = os.path.join(HERE, "port")
        out = {}
        for name in ("__init__.py", "build.py"):
            with open(os.path.join(d, name), encoding="utf-8") as fh:
                out[name] = fh.read()
        return {"files": out, "hook": PORT_HOOK}


# The runtime is imported from this project's bfa_native/, wherever Python imports the module from, and as a
# submodule of a package named after the project (one word: a dot would name another package): a program may
# use several ported projects.
PORT_HOOK = '''\
# --- bfa:native (generated by BlazinglyFastAnything; delete this block to stop using native kernels) ---
def _bfa_native():
    import importlib
    import os
    import sys
    try:
        root = os.path.abspath(os.path.join(os.path.dirname(__file__), "{up}"))
        port = type(sys)("bfa:" + root.replace(".", ":"))
        port.__path__ = [root]
        sys.modules.setdefault(port.__name__, port)
        importlib.import_module(port.__name__ + ".bfa_native").install(__file__, globals())
    except Exception:
        pass  # the functions stay Python


_bfa_native()
# --- end bfa:native ---
'''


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
