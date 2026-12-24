#!/usr/bin/env python3
"""BlazinglyFastAnything language adapter for Python (protocol v1).

Speaks line-delimited JSON-RPC 2.0 over a private copy of stdout; the real
stdout and stderr both go to stderr so user code that prints cannot corrupt
the protocol. See docs/ADAPTER_PROTOCOL.md.
"""

import contextlib
import copy
import cProfile
import inspect
import gc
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
import sys
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "common"))  # the assembly writer and the lowering
sys.path.insert(0, HERE)

import bfa_analysis  # noqa: E402
import bfa_asm  # noqa: E402
import bfa_calls  # noqa: E402
import bfa_capture  # noqa: E402
import bfa_edits  # noqa: E402
import bfa_glue  # noqa: E402
import bfa_layout_glue  # noqa: E402
import bfa_lower  # noqa: E402
import bfa_pyedits  # noqa: E402
import bfa_pyprofile  # noqa: E402
import bfa_replay  # noqa: E402
import bfa_shapes as shapes  # noqa: E402
import bfa_small  # noqa: E402
import bfa_struct  # noqa: E402

PROTOCOL_VERSION = 1
ADAPTER_VERSION = "0.2.0"

if hasattr(sys, "set_int_max_str_digits"):
    sys.set_int_max_str_digits(0)


LOWERING_S = 40         # seconds to work a function out in the abstract


class _Timeout(BaseException):
    pass


def _on_alarm(signum, frame):
    raise _Timeout()


@contextlib.contextmanager
def _limit(seconds):
    """Raises _Timeout in what takes longer."""
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)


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
        self.contracts = {}
        self.lowered = {}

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
            "capabilities": ["discover", "inspect", "lower", "glue", "execute", "bench", "flatten",
                             "profile", "capture", "domain_guards", "replay", "plant",
                             "port"] + self.EDIT_CAPABILITIES,
            "glue": bfa_glue.build_flags(),
        }

    def shutdown(self, **_):
        return {}

    # -- discovery & contracts
    def _resolve(self, function):
        module_name, qualname = self._split(function)
        if "." in qualname:
            raise bfa_analysis.Unsupported("it is a method: a kernel can take the place of a module's own functions only "
                                           "(one of those that calls it may be portable)")
        return self._import(module_name), qualname

    def _import(self, name):
        """A module of the project. A script finds its neighbours in its own folder, wherever it is started from."""
        try:
            return importlib.import_module(name)
        except ModuleNotFoundError:
            spec = importlib.util.find_spec(name)
            if spec is None or not spec.origin:
                raise
            here = os.path.dirname(spec.origin)
            sys.path.append(here)
            try:
                return importlib.import_module(name)
            finally:
                sys.path.remove(here)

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
        key = function, json.dumps(self.types.get(function), sort_keys=True)
        if key not in self.contracts:
            self.contracts[key] = self._contract(function)
        c = self.contracts[key]
        if isinstance(c, str):
            raise ValueError(f"{function}: {c}")
        return copy.deepcopy(c)

    def _contract(self, function):
        """The contract of a function, or why it has none. One that works on numbers and flat lists of them goes the way that
        makes vector code. If it cannot, and the workloads showed what its arguments look like, there is another one."""
        plain, why = None, None
        try:
            try:
                plain = self._plain(function)
            except bfa_analysis.NoReturnType:
                # Its code says it: the lowering of a return is exact, so it accepts at most one of these.
                for returns in ("None", "int", "float", "bool"):
                    c = self._plain(function, returns)
                    if c["adapter"]["lowerable"]:
                        return c
                raise
            if plain["adapter"]["lowerable"]:
                return plain
        except bfa_analysis.Unsupported as e:
            why = str(e)
        given = bfa_analysis.argument_shapes(self._original(function), self.types.get(function))
        if given is not None:
            try:
                lw, _ = self._structured(function, given)
                c = bfa_analysis.structured(lw, self._resolve(function)[0], self.root)
                bfa_layout_glue.generate(c, "probe", self._target(None))
                return c
            except (bfa_lower.Unsupported, bfa_glue.Unsupported, bfa_analysis.Unsupported) as e:
                why = str(e)
            except Exception as e:  # noqa: BLE001 - whatever it is, the function has no kernel
                traceback.print_exc()
                why = f"BFA cannot lower it: {type(e).__name__}: {e}"
        if plain is None:
            return why
        plain["adapter"]["lower_error"] = why or plain["adapter"]["lower_error"]
        return plain

    def _plain(self, function, returns=None):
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

    def _structured(self, function, given, target=None):
        """(the lowering of a function whose arguments have these shapes, its kernel), made once for each."""
        t = self._target(target)
        key = function, json.dumps(given, sort_keys=True), t.arch, t.os
        if key not in self.lowered:
            try:
                with _limit(LOWERING_S):
                    lw = bfa_struct.StructLowerer(self._original(function), given, t, bfa_analysis.symbol_for(function), function)
                    self.lowered[key] = lw.analyse(), lw.emit()
            except _Timeout:
                raise bfa_lower.Unsupported(f"working it out takes more than {LOWERING_S} s") from None
        return self.lowered[key]

    @staticmethod
    def _target(target):
        """bfa_asm.Target for {"arch", "os", "simd"} (default: this machine, baseline)."""
        t = target or {}
        m = os.uname().machine.lower() if hasattr(os, "uname") else ""
        arch = t.get("arch") or {"amd64": "x86_64", "arm64": "aarch64"}.get(m, m)
        osname = t.get("os") or {"darwin": "macos"}.get(sys.platform, sys.platform)
        return bfa_asm.Target(arch, osname, t.get("simd"))

    def lower(self, contract, target=None, **_):
        spec = contract["adapter"].get("layout")
        if spec:
            if (target or {}).get("simd"):
                return {"unsupported": "kernels for objects, tuples and nested lists use no vector instructions"}
            lw, asm = self._structured(contract["function"], {p: spec["shapes"][p] for p in spec["params"]}, target)
            if json.loads(json.dumps(lw.layout)) != spec or lw.symbol != contract["symbol"]:
                raise ValueError(f"{contract['function']} is not what its contract says: scan again")
            return {"language": "asm", "source": asm,
                    "notes": "Exact lowering, written straight to assembly, of the function with what it calls worked in place: "
                             "checked int64 arithmetic, Python floor semantics, fallback on raise; baseline instruction set only."}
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
            made_by = bfa_layout_glue if contract["adapter"].get("layout") else bfa_glue
            asm = made_by.generate(contract, ext_name, self._target(target))
        except (bfa_glue.Unsupported, ValueError) as e:
            raise ValueError(f"no boundary glue for {contract.get('function')}: {e}")
        return {"language": "asm", "source": asm, "entry": ext_name, **bfa_glue.build_flags()}

    # -- the calls of a corpus
    def flatten(self, contract, cases, count=48, seed=0, budget_s=20, **_):
        """Recorded calls as the kernel gets them (null: it does not), and small calls made of them, most of which the
        function takes."""
        calls, fn = bfa_calls.BuiltCalls(contract), self._original(contract["function"])
        flat, envs = [], []
        for case in cases:
            try:
                env = shapes.bind(fn, bfa_replay.decode_case(case))
                if env is None:
                    raise shapes.NoFit("another number of arguments")
                env.update(calls.live())
                flat.append(calls.coded(calls.layout.case(env)))
                envs.append(env)
            except (shapes.NoFit, bfa_replay.NotReplayable, TypeError):
                flat.append(None)
        end = time.monotonic() + budget_s

        def run(values):
            """What the function makes of them, and how long that takes."""
            try:
                args, kept = calls.built(values)
            except shapes.NoFit:
                return None, 0
            start = time.perf_counter()
            try:
                with _limit(0.2):
                    fn(*args)
                return "ok", time.perf_counter() - start
            except _Timeout:
                return None, 0
            except Exception:  # noqa: BLE001
                return "raises", time.perf_counter() - start
            finally:
                calls.let(kept)
        small = bfa_small.calls(calls.layout, envs, count, random.Random(seed), run, lambda: time.monotonic() < end)
        return {"cases": flat, "small": [calls.coded(v) for v in small]}

    def unflatten(self, contract, cases, **_):
        """The other way: arguments for a replay of the function (null: these values are none)."""
        calls = bfa_calls.BuiltCalls(contract)
        out = []
        for case in cases:
            try:
                env, _ = calls.layout.build(list(map(bfa_calls.decode, case)))
                e = bfa_replay.Encoder([env[p] for p in calls.layout.params]).all()
            except shapes.NoFit:
                e = None
            out.append(e if e is not None and bfa_replay.replayable(e) else None)
        return {"cases": out}

    def _impl(self, function, impl, links=None):
        if impl["kind"] == "reference":
            return self._original(function), None
        key = (function, impl["lib"])
        if key not in self.impls:
            runtime = bfa_struct.runtime()      # as a port does it
            ext = runtime._load(impl["ext"], impl["lib"])
            self.impls[key] = (runtime.bind(ext, self._original(function), self._resolve(function)[0].__dict__, links), ext)
        return self.impls[key]

    def load_corpus(self, id, contract, cases, **_):
        self.corpora[id] = bfa_calls.of(contract, cases)
        return {"cases": len(cases)}

    def drop_corpus(self, id, **_):
        self.corpora.pop(id, None)
        self.cases.pop(id, None)
        return {}

    def execute(self, function, impl, corpus, timeout_ms=2000, budget_ms=None, made_up=False, **_):
        calls = self.corpora[corpus]
        fn, ext = self._impl(function, impl, calls.links)
        out = []
        end = time.monotonic() + budget_ms / 1000.0 if budget_ms else math.inf
        if made_up:
            timeout_ms = min(timeout_ms, 250)
        for k in range(len(calls.cases)):
            if time.monotonic() > end:
                out.append({"timeout": True})
                continue
            try:
                args, state = calls.arguments(k)
            except shapes.NoFit:
                out.append({"error": bfa_calls.NOT_A_CASE})
                continue
            before = ext.stats()[1] if ext else 0
            rec = {"ret": None, "mut": [], "error": None, "fallback": False, "timeout": False}
            r = self._call(fn, args, timeout_ms, rec)
            if not rec["timeout"]:
                calls.after(args, state, r, not rec["error"], rec)
            elif made_up:       # and there are more like this one
                timeout_ms = max(10, timeout_ms / 4)
            calls.done(state)
            if ext:
                rec["fallback"] = ext.stats()[1] > before
            out.append(rec)
        return {"outcomes": out}

    @staticmethod
    def _call(fn, args, timeout_ms, rec):
        """What the function returns. If it does not, `rec` says why."""
        signal.setitimer(signal.ITIMER_REAL, timeout_ms / 1000.0)
        try:
            r = fn(*args)
            signal.setitimer(signal.ITIMER_REAL, 0)
            return r
        except _Timeout:
            rec["timeout"] = True
        except Exception as e:  # noqa: BLE001
            signal.setitimer(signal.ITIMER_REAL, 0)
            rec["error"] = type(e).__name__
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)

    def bench(self, function, impl, corpus, inner=1, **_):
        """Time one pass over the corpus `inner` times; returns total ns."""
        calls = self.corpora[corpus]
        fn, _ext = self._impl(function, impl, calls.links)
        cases = range(len(calls.cases))
        gc_was = gc.isenabled()
        gc.disable()
        try:
            if calls.fresh():
                total = 0
                for _ in range(inner):
                    for k in cases:
                        try:
                            args, state = calls.arguments(k)
                        except shapes.NoFit:
                            continue
                        t0 = time.perf_counter_ns()
                        try:
                            fn(*args)
                        except Exception:  # noqa: BLE001
                            pass
                        total += time.perf_counter_ns() - t0
                        calls.done(state)
                return {"ns": total}
            made = []
            for k in cases:
                with contextlib.suppress(shapes.NoFit):
                    made.append(calls.arguments(k)[0])
            t0 = time.perf_counter_ns()
            for _ in range(inner):
                for args in made:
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
        """`before` is called once the workload's import path is in place. It may return what to do when functions of the
        script are defined (see bfa_capture.run_main)."""
        saved = sys.argv, list(sys.path)
        try:
            if script:
                sys.path.insert(0, os.path.dirname(os.path.join(self.root, script)))
            defined = before() if before else None
            with contextlib.redirect_stdout(io.StringIO()):
                if defined:
                    path = self._entry_file(script, module)
                    sys.argv = [path] + list(args or [])
                    bfa_capture.run_main(path, module, defined)
                elif module:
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
                                        "self": 0.0, "total": 0.0, "from": {}})
            row["why"] = self._no_port(filename, fid, entry)
            row["portable"] = row["why"] is None
            row["self"] += tt
            row["total"] = max(row["total"], ct, row["self"])
            row["calls"] += nc if own else 0
            for c, (_, _, _, seconds) in callers.items() if own else ():
                by = self._profiled(*c)[0] if c[0].startswith(self.root + os.sep) else ""
                if by != fid:
                    row["from"][by] = row["from"].get(by, 0.0) + seconds
        for row in rows.values():
            called = sum(row["from"].values())
            row.update(self_frac=row["self"] / total, cum_frac=min(1.0, row["total"] / total),
                       **{"from": {c: s / called for c, s in row["from"].items() if c and called}})
        return {"wall_s": wall, "profiled_s": total, "functions": sorted(rows.values(), key=lambda f: -f["self"])}

    def _no_port(self, filename, fid, entry):
        """Why no kernel can take the place of a function of the profile, or None."""
        base = os.path.basename(filename)
        qualname = fid[len(bfa_analysis.module_name_for(filename, self.root)) + 1:]
        if qualname.startswith("<"):
            return "it is the module's own code, not a function"
        if "." in qualname:
            return "it is a method or a local function, and only a module's own functions can be replaced (one that calls it may be portable)"
        if base.startswith("test_") or base.endswith("_test.py"):
            return "it is in a test"
        if os.path.abspath(filename) == entry and not bfa_capture.has_guard(filename):
            return ('it is in the script that is started, which has no line `if __name__ == "__main__":`. Importing it to test a kernel '
                    "would run the whole program: put what starts the program below such a line, or the function into a module")
        return None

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

    def capture(self, functions, script=None, module=None, args=None, limit=160, max_elems=1 << 16, seed=0, types=None, **_):
        """Run the workload with functions that record their calls (see bfa_capture)."""
        rng = random.Random(seed)
        entry = self._entry_file(script, module)
        main = bfa_analysis.module_name_for(entry, self.root) if entry and entry.startswith(self.root + os.sep) else None
        names = {"__main__": main} if main else {}
        recorders, restore, defined, failed = {}, [], {}, []

        def recorder(f):
            def make(fn):
                if f not in recorders:
                    recorders[f] = bfa_capture.Recorder(fn, limit, max_elems, rng, names)
                return recorders[f].wrapper(fn)
            return make

        def record(f, module, qualname):
            owner, attr, _ = self._member(module, qualname)
            restore.append((owner, attr, bfa_capture.replace(owner, attr, recorder(f))))

        def as_defined(f, qualname):
            def put(running):
                try:
                    record(f, running, qualname)
                except Exception as e:  # noqa: BLE001 - the program has to go on
                    failed.append(e)
            return put

        def record_all():
            for f in functions:
                try:
                    name, qualname = self._split(f)
                    spec = importlib.util.find_spec(name)
                    if entry and spec.origin and os.path.realpath(spec.origin) == os.path.realpath(entry):
                        defined.setdefault(qualname.partition(".")[0], []).append(as_defined(f, qualname))
                        if name not in sys.modules:
                            continue
                    module = importlib.import_module(name)
                    record(f, module, qualname)
                except Exception as e:  # noqa: BLE001 - another workload's, perhaps
                    failed.append(e)
                    continue
                # A script imports what is next to it by another name: that is another copy of the module.
                here = bfa_analysis.module_name_for(module.__file__, self.root)
                if here != name:
                    with contextlib.suppress(Exception):
                        record(f, importlib.import_module(here), qualname)
            if failed and not restore and not defined:
                raise failed[0]
            return defined

        try:
            self._run_workload(script, module, args, record_all)
        finally:
            for owner, attr, kept in reversed(restore):
                setattr(owner, attr, kept)

        def each(get, none=0):
            return {f: get(recorders[f]) if f in recorders else none for f in functions}
        return {"samples": each(lambda r: r.samples, []), "calls": each(lambda r: r.calls), "skipped": each(lambda r: r.skipped),
                "distinct": each(lambda r: len(r.distinct)),
                "types": {f: r.types((types or {}).get(f)) for f, r in recorders.items()}}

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
        self.cases[id] = [bfa_replay.decode_case(case) for case in cases]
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
            before = bfa_replay.Survey(a)
            rec = {"ret": None, "mut": [], "error": None, "fallback": False, "timeout": False}
            r = self._call(fn, a, timeout_ms, rec)
            if not rec["timeout"]:
                rec["ret"], *rec["mut"] = bfa_replay.Encoder([r] + a, before=before).all()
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
        for name in ("__init__.py", "_links.py", "build.py"):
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
