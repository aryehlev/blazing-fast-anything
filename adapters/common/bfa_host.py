"""Shared machinery for BFA adapters whose user code runs in another runtime.

A language adapter is a Python program (this process): it speaks the BFA
adapter protocol to the engine, analyses functions through a language
front-end, lowers them with the shared lowering (bfa_lower) and writes the
boundary glue as assembly (bfa_asm). Everything that *executes* user code
happens in a runner: a small program in the project's own language, started
by the adapter, that speaks JSON lines.

Runner protocol
---------------
The runner reads requests from one file descriptor and writes responses to
another, named by the environment variable BFA_RUNNER_FDS ("<in>,<out>"), one
JSON object per line, so whatever user code prints (stdout and stderr both go
to the adapter's stderr) cannot corrupt them. Its stdin is /dev/null.

    request   {"id": n, "method": "...", "params": {...}}
    response  {"id": n, "result": {...}}  or  {"id": n, "error": "message"}
    item      {"id": n, "item": {...}}    zero or more, before the response

A response with "last": true is the runner's last one: the program that it ran
ended the process.

`execute` and `run_cases` stream one item (an outcome) per case. The adapter
enforces every timeout: when a case does not finish in time it kills the
runner, records a timeout for that case, starts a new runner, restores the
corpora it holds, and resumes after that case. A runner therefore never has
to interrupt user code, and a crash (a bad kernel, a stack overflow) costs
one case, not the session.

Values cross the runner protocol in a form every JSON parser keeps exact:

    int     JSON number when |v| <= 2**53, else {"i": "<decimal>"}
    float   {"f": "<16 hex digits: the IEEE-754 bit pattern>"}
    bytes   {"b": "<hex>"};  str: JSON string;  true / false / null
    list    JSON array; tuple {"t": [...]}; dict {"d": [[k, v], ...]};
    object  {"o": "Type", "a": [[name, value], ...]}; else {"r": "...", "ty": "Type"}

The engine's own encoding differs only for floats ({"f": <u64 integer>}) and
ints (always a number); to_runner/from_runner convert.

Runner methods (params -> result):

    hello         {root}                        -> {runtime, version}
    load_corpus   {id, function, file, types, cases}   -> {cases}
    drop          {id}                          -> {}
    execute       {id, function, file, impl, start}    -> items: outcomes
    bench         {id, function, file, impl, inner}    -> {ns}
    load_cases    {id, cases}                   -> {cases}
    run_cases     {id, function, file, impl, start, end} -> items: outcomes; {native}
    native_status {}                            -> {present, imported, kernels}

An outcome is {"ret", "mut", "error", "fallback"} as in the adapter
protocol. `impl` is {"kind": "reference"} or {"kind": "native", "lib", "ext"}
for execute/bench, and {"kind": "current"} or {"kind": "source", "source",
"label"} for run_cases. Language adapters may add methods of their own
(e.g. `parse`).

Workloads
---------
A workload is measured in its own processes, started as its user starts it:
`run_probed` runs the command with a probe that the language loads before the
program (RUBYOPT, LUA_INIT, R's start-up file, ...). A pack that can only run
it inside of its runner gives the runner two more methods, which `profile` and
`capture` call:

    profile       {run}                         -> {wall_s, profiled_s, functions}
    capture       {run, functions, limit, seed, max_elems} -> {samples, calls, skipped, distinct}
"""

import json
import os
import queue
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import traceback

import bfa_asm
import bfa_edits
import bfa_lower

PROTOCOL_VERSION = 1
EXACT = 1 << 53


# ------------------------------------------------------------------ values
def f2hex(x):
    return struct.pack(">d", x).hex()


def hex2f(h):
    return struct.unpack(">d", bytes.fromhex(h))[0]


def to_runner(j):
    """Engine JSON -> runner JSON."""
    if isinstance(j, bool) or j is None or isinstance(j, str):
        return j
    if isinstance(j, int):
        return j if -EXACT <= j <= EXACT else {"i": str(j)}
    if isinstance(j, float):
        return {"f": f2hex(j)}
    if isinstance(j, list):
        return [to_runner(x) for x in j]
    if isinstance(j, dict):
        if "f" in j and len(j) == 1:
            return {"f": "%016x" % (int(j["f"]) & ((1 << 64) - 1))}
        out = {}
        for k, v in j.items():
            if k in ("t", "set", "fset"):
                out[k] = [to_runner(x) for x in v]
            elif k == "d":
                out[k] = [[to_runner(a), to_runner(b)] for a, b in v]
            elif k == "a":
                out[k] = [[n, to_runner(x)] for n, x in v]
            else:
                out[k] = v
        return out
    raise ValueError(f"cannot send {j!r} to the runner")


def from_runner(j):
    """Runner JSON -> engine JSON."""
    if isinstance(j, bool) or j is None or isinstance(j, (int, str)):
        return j
    if isinstance(j, float):  # a runner that wrote a plain number for an integral value
        return int(j) if j == int(j) else {"f": struct.unpack("<Q", struct.pack("<d", j))[0]}
    if isinstance(j, list):
        return [from_runner(x) for x in j]
    if isinstance(j, dict):
        if "f" in j and len(j) == 1:
            return {"f": int(j["f"], 16)}
        if "i" in j and len(j) == 1:
            return int(j["i"])
        out = {}
        for k, v in j.items():
            if k in ("t", "set", "fset"):
                out[k] = [from_runner(x) for x in v]
            elif k == "d":
                out[k] = [[from_runner(a), from_runner(b)] for a, b in v]
            elif k == "a":
                out[k] = [[n, from_runner(x)] for n, x in v]
            else:
                out[k] = v
        return out
    raise ValueError(f"cannot read {j!r} from the runner")


def outcome_from_runner(o):
    return {"ret": from_runner(o.get("ret")), "mut": [from_runner(x) for x in o.get("mut") or []],
            "error": o.get("error"), "fallback": bool(o.get("fallback")), "timeout": bool(o.get("timeout"))}


def timeout_outcome():
    return {"ret": None, "mut": [], "error": None, "fallback": False, "timeout": True}


# ------------------------------------------------------------------ runner
def drop_hooks(text, ours):
    """`text` without the bfa:native blocks `ours(block)` picks (each with the blank line before it, as the
    engine strips them): a function ported again gets a new block, for its new contract."""
    lines, out, i = split_lines(text, keepends=True), [], 0
    while i < len(lines):
        if "--- bfa:native" in lines[i]:
            e = next((j for j in range(i, len(lines)) if "--- end bfa:native ---" in lines[j]), None)
            if e is not None:
                block = lines[i:e + 1]
                if not ours("".join(block)):
                    out += block
                elif out and not out[-1].strip():
                    out.pop()
                i = e + 1
                continue
        out.append(lines[i])
        i += 1
    return "".join(out)


def strip_hooks(text):
    """`text` without any bfa:native block: the source the kernels were (or will be) verified against."""
    return drop_hooks(text, lambda block: True) if "--- bfa:native" in text else text


def put_hook(text, block, place):
    """`text` with `block` as its only bfa:native block, above the line `place(lines)` picks (len(lines): at the
    end). One blank line goes before it and nothing else: without both, the file is what it was."""
    lines = split_lines(strip_hooks(text), keepends=True)
    at = place(lines)
    head = "".join(lines[:at])
    if head and not head.endswith("\n"):
        head += "\n"
    return head + "\n" + block + "".join(lines[at:])


def last_match(pattern, lines):
    """The index of the last line `pattern` matches at its start, else len(lines)."""
    return next((i for i in range(len(lines) - 1, -1, -1) if pattern.match(lines[i])), len(lines))


def blank_hooks(text):
    """`text` with its bfa:native blocks turned to spaces: a ported file as it was, for a parser, with everything
    else where the file has it (lines, columns, offsets)."""
    if "--- bfa:native" not in text:
        return text
    lines, i = split_lines(text, keepends=True), 0
    while i < len(lines):
        e = i
        if "--- bfa:native" in lines[i]:
            e = next((j + 1 for j in range(i, len(lines)) if "--- end bfa:native ---" in lines[j]), i)
        for j in range(i, e):
            lines[j] = re.sub(r"[^\r\n]", " ", lines[j])
        i = max(e, i + 1)
    return "".join(lines)


def split_lines(text, keepends=False):
    """The lines of a source file, as compilers and the engine count them: ended by a newline only
    (str.splitlines also splits at form feeds and other separators, which shifts every line after)."""
    lines = text.split("\n")
    last = lines.pop()
    if keepends:
        return [ln + "\n" for ln in lines] + ([last] if last else [])
    return [ln[:-1] if ln.endswith("\r") else ln for ln in lines + ([last] if last else [])]


class RunnerError(Exception):
    """The runner answered with an error."""


class RunnerDied(Exception):
    """The runner exited or was killed (timeout)."""


class Runner:
    """A runner process (see the module docstring) with crash containment."""

    def __init__(self, argv, cwd, env=None):
        self.argv = list(argv)
        self.cwd = cwd
        self.env = env
        self.proc = None
        self.seq = 0
        self.state = {}   # key -> (method, params): replayed into a fresh runner
        self.hello = None

    def _start(self):
        req_r, req_w = os.pipe()
        resp_r, resp_w = os.pipe()
        env = dict(os.environ if self.env is None else self.env)
        env["BFA_RUNNER_FDS"] = f"{req_r},{resp_w}"
        self.proc = subprocess.Popen(self.argv, cwd=self.cwd, env=env, stdin=subprocess.DEVNULL,
                                     stdout=sys.stderr, stderr=sys.stderr, close_fds=True,
                                     pass_fds=(req_r, resp_w))
        os.close(req_r)
        os.close(resp_w)
        self.wfile = os.fdopen(req_w, "w", buffering=1)
        self.q = queue.Queue()
        rfile = os.fdopen(resp_r, "rb")
        proc = self.proc

        def reader():
            try:
                for line in rfile:
                    self.q.put(line)
            finally:
                self.q.put(None)
                rfile.close()
                proc.poll()

        threading.Thread(target=reader, daemon=True).start()
        self.hello = self._call("hello", {"root": self.cwd}, 120)
        for method, params in list(self.state.values()):
            self._call(method, params, 600)

    def alive(self):
        return self.proc is not None and self.proc.poll() is None

    def kill(self):
        if self.proc is not None:
            try:
                self.proc.kill()
                self.proc.wait(timeout=10)
            except (OSError, subprocess.TimeoutExpired):
                pass
            try:
                self.wfile.close()
            except OSError:
                pass
        self.proc = None

    def ensure(self):
        if not self.alive():
            self.kill()
            self._start()

    def remember(self, key, method, params):
        """Send a stateful request now and again to every future runner."""
        self.state[key] = (method, params)
        self.call(method, params, 600)

    def forget(self, key, method=None, params=None):
        self.state.pop(key, None)
        if method and self.alive():
            try:
                self._call(method, params or {}, 60)
            except (RunnerError, RunnerDied):
                pass

    def call(self, method, params, timeout=600, on_item=None, item_timeout=None):
        self.ensure()
        return self._call(method, params, timeout, on_item, item_timeout)

    def _call(self, method, params, timeout, on_item=None, item_timeout=None):
        self.seq += 1
        rid = self.seq
        try:
            self.wfile.write(json.dumps({"id": rid, "method": method, "params": params}) + "\n")
            self.wfile.flush()
        except (BrokenPipeError, OSError) as e:
            self.kill()
            raise RunnerDied(f"runner gone: {e}")
        deadline = time.monotonic() + timeout
        while True:
            wait = deadline - time.monotonic()
            if item_timeout is not None:
                wait = min(wait, item_timeout)
            try:
                line = self.q.get(timeout=max(0.0, wait))
            except queue.Empty:
                self.kill()
                raise RunnerDied(f"runner timed out in {method}")
            if line is None:
                code = self.proc.poll() if self.proc else None
                self.kill()
                raise RunnerDied(f"runner exited ({code}) in {method}")
            msg = json.loads(line)
            if msg.get("id") != rid:
                continue
            if "item" in msg:
                if on_item:
                    on_item(msg["item"])
                continue
            if msg.get("last"):
                self.kill()
            if "error" in msg:
                raise RunnerError(str(msg["error"]))
            return msg.get("result") or {}

    budget_ms = None  # how long all the cases of the request being served may take (see `serve`)

    def stream(self, method, params, n, item_timeout_ms, stop_on_timeout=False):
        """Outcomes of a streaming call over cases [start, n): a case that
        times out or crashes the runner gets a timeout outcome, and the
        call resumes after it in a fresh runner (or, with stop_on_timeout,
        ends at the first timeout). The cases not reached within `budget_ms`
        count as timed out."""
        out = []
        start = params.get("start", 0)
        last = {}
        self.ensure()
        total = (self.budget_ms or 60000 + (n - start) * (item_timeout_ms + 1000)) / 1000.0
        end = time.monotonic() + total
        while start < n:
            left = end - time.monotonic()
            if left <= 0:
                out.extend({"timeout": True} for _ in range(n - start))
                break
            p = dict(params, start=start)
            got = []
            try:
                last = self.call(method, p, timeout=left, on_item=got.append, item_timeout=item_timeout_ms / 1000.0 + 5.0)
                out.extend(got)
                break
            except RunnerDied as e:
                out.extend(got)
                # the case in flight hung (killed) or crashed the runner
                timed_out = "timed out" in str(e)
                out.append({"timeout": True} if timed_out else {"error": "BFA:RunnerCrashed"})
                if timed_out and stop_on_timeout:
                    break
                start = start + len(got) + 1
        return out[: n - params.get("start", 0)], last


# ------------------------------------------------------------------ protocol
def machine_target(target=None):
    """bfa_asm.Target for {"arch", "os", "simd"} (default: this machine, baseline)."""
    t = target or {}
    m = os.uname().machine.lower() if hasattr(os, "uname") else ""
    arch = t.get("arch") or {"amd64": "x86_64", "arm64": "aarch64"}.get(m, m)
    osname = t.get("os") or {"darwin": "macos"}.get(sys.platform, sys.platform)
    return bfa_asm.Target(arch, osname, t.get("simd"))


def link_flags():
    return {"ldflags": ["-undefined", "dynamic_lookup"] if sys.platform == "darwin" else []}


def run_probed(root, run, what, plan, env, argv=None):
    """Run a workload as its user starts it, with a probe in every process of its language: at the top level of its own
    process, with its own arguments.

    `env(folder)` are the variables that make the language load the probe. `plan` is the text of the file `plan` in that
    folder, and each process leaves a file `<what>-...` there. `argv` is the command where it has to differ from `run`.
    Returns the texts of those files, and the seconds the command took.
    """
    if not run:
        raise ValueError("no workload command")
    d = tempfile.mkdtemp(prefix="bfa-probe-")
    try:
        with open(os.path.join(d, "plan"), "w", encoding="utf-8") as fh:
            fh.write(plan)
        t0 = time.monotonic()
        r = subprocess.run(argv or run, cwd=root, env={**os.environ, **env(d)}, stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=3600)
        wall = time.monotonic() - t0
        if r.returncode != 0:
            tail = "\n".join(r.stderr.decode("utf-8", "replace").splitlines()[-12:])
            raise RuntimeError(f"workload {' '.join(run)} exited with {r.returncode}:\n{tail}")
        texts = []
        for name in sorted(os.listdir(d)):
            if name.startswith(what + "-"):
                with open(os.path.join(d, name), encoding="utf-8", errors="replace") as fh:
                    texts.append(fh.read())
        if not texts:
            raise RuntimeError(f"nothing was measured in the workload {' '.join(run)}: none of its processes loaded what "
                               f"{' and '.join(k for k in env(d) if not k.startswith('BFA_'))} asks for, or ran to its end")
        return texts, wall
    finally:
        shutil.rmtree(d, ignore_errors=True)


def merge_captured(texts, functions, limit, name=lambda f: f):
    """What the processes of a workload captured, as one: `name(function)` is what they call a function."""
    out = {"samples": {f: [] for f in functions}}
    for key in ("calls", "skipped", "distinct"):
        out[key] = {f: 0 for f in functions}
    for text in texts:
        r = json.loads(text)
        for f in functions:
            out["samples"][f] += [[from_runner(a) for a in case] for case in (r["samples"] or {}).get(name(f)) or []]
            for key in ("calls", "skipped", "distinct"):
                out[key][f] += int((r[key] or {}).get(name(f)) or 0)
    for f in functions:
        del out["samples"][f][limit:]
    return out


class HostAdapter(bfa_edits.Edits):
    """The adapter protocol, for a language whose code runs in a runner.

    A language subclasses this and provides:

    * NAME, DISPLAY, CAPABILITIES;
    * runner_argv(): the command that starts the runner;
    * front-end: functions() -> [{function, file, line}], and
      analyze(function) -> a contract whose "adapter" holds at least
      "file", "py" (the function as the annotated Python the lowering
      reads), "consts" and "line_map";
    * make_glue(contract, ext_name, target) -> assembly text;
    * port_files() and, with the "port_hook" capability, port_hook().
    """

    NAME = "?"
    DISPLAY = "?"
    VERSION = "0.1.0"
    CAPABILITIES = ["discover", "inspect", "lower", "glue", "execute", "bench", "domain_guards", "port"]

    def __init__(self):
        self.root = os.getcwd()
        self.state_dir = None
        self.runner = None
        self.contracts = {}
        self.corpus_len = {}
        self.case_len = {}

    # -- to provide
    def runner_argv(self):
        raise NotImplementedError

    def functions(self):
        raise NotImplementedError

    def analyze(self, function):
        raise NotImplementedError

    def make_glue(self, contract, ext_name, target):
        raise NotImplementedError

    def runtime_version(self):
        return (self.runner.hello or {}).get("version", "?")

    def glue_flags(self):
        """Link flags for kernel + glue libraries."""
        return link_flags()

    # -- lifecycle
    def initialize(self, root, state_dir=None, pin_cpu=None, **_):
        self.root = os.path.realpath(root)
        self.state_dir = os.path.abspath(state_dir or os.path.join(self.root, ".bfa"))
        os.chdir(self.root)
        pinned = None
        if pin_cpu is not None and hasattr(os, "sched_setaffinity"):
            try:
                os.sched_setaffinity(0, {int(pin_cpu)})  # inherited by the runner
                pinned = int(pin_cpu)
            except OSError:
                pinned = None
        self.runner = Runner(self.runner_argv(), self.root)
        self.runner.ensure()
        return {
            "protocol": PROTOCOL_VERSION,
            "name": self.NAME,
            "version": self.VERSION,
            "language": self.NAME,
            "runtime": self.runtime_version(),
            "pinned_cpu": pinned,
            "capabilities": self.CAPABILITIES + self.EDIT_CAPABILITIES,
            "glue": self.glue_flags(),
        }

    def shutdown(self, **_):
        if self.runner:
            self.runner.kill()
        return {}

    # -- discovery & contracts
    def discover(self, **_):
        out = []
        for f in self.functions():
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
        c = self.analyze(function)
        sig = ", ".join(f"{p['name']}: {p['type']}" for p in c["params"])
        c["signature"] = f"({sig}) -> {c['returns']}"
        try:
            self._lower(dict(c, symbol="probe"), machine_target(None))
            c["adapter"]["lowerable"] = True
        except (bfa_lower.Unsupported, ValueError) as e:
            c["adapter"]["lowerable"] = False
            c["adapter"]["lower_error"] = str(e)
        self.contracts[function] = c
        return c

    def _lower(self, contract, target):
        a = contract["adapter"]
        try:
            return bfa_lower.lower(contract, a["py"], a.get("consts", {}), target, source=self.DISPLAY)
        except bfa_lower.Unsupported as e:
            raise bfa_lower.Unsupported(self._map_lines(str(e), a.get("line_map") or {}))

    @staticmethod
    def _map_lines(msg, line_map):
        """`line N:` of the generated Python -> the line of the original source."""
        if msg.startswith("line ") and ":" in msg:
            head, _, rest = msg.partition(":")
            n = head[5:].strip()
            if n.isdigit() and str(n) in line_map:
                return f"line {line_map[str(n)]}:{rest}"
            if n.isdigit() and int(n) in line_map:
                return f"line {line_map[int(n)]}:{rest}"
        return msg

    def lower(self, contract, target=None, **_):
        try:
            asm = self._lower(contract, machine_target(target))
        except (bfa_lower.Unsupported, ValueError) as e:
            return {"unsupported": str(e)}
        isa = ("AVX2: four f64 lanes per vector instruction, every SSE instruction in its VEX form"
               if (target or {}).get("simd") == "avx2" else "baseline instruction set only")
        return {"language": "asm", "source": asm,
                "notes": f"Exact lowering of the {self.DISPLAY} function, written straight to assembly: "
                         f"checked int64 arithmetic, fallback wherever {self.DISPLAY} would need a bignum "
                         f"or raise; {isa}."}

    def glue(self, contract, ext_name, target=None, **_):
        try:
            asm = self.make_glue(contract, ext_name, machine_target(target))
        except (bfa_lower.Unsupported, ValueError, KeyError) as e:
            raise ValueError(f"no boundary glue for {contract.get('function')}: {e}")
        return {"language": "asm", "source": asm, "entry": ext_name, **self.glue_flags()}

    def _file_of(self, function):
        c = self.contracts.get(function)
        if c is None:
            for f in self.functions():
                if f["function"] == function:
                    return f["file"]
            raise ValueError(f"unknown function {function!r}")
        return c["adapter"]["file"]

    # -- kernels: corpora, execution, timing
    def load_corpus(self, id, contract, cases, **_):
        types = [p["type"] for p in contract["params"]]
        fn = contract["function"]
        params = {"id": id, "function": fn, "file": contract["adapter"]["file"], "types": types,
                  "cases": [[to_runner(a) for a in case] for case in cases]}
        self.contracts.setdefault(fn, contract)
        self.runner.remember(("corpus", id), "load_corpus", params)
        self.corpus_len[id] = len(cases)
        return {"cases": len(cases)}

    def drop_corpus(self, id, **_):
        self.corpus_len.pop(id, None)
        self.case_len.pop(id, None)
        self.runner.forget(("corpus", id), "drop", {"id": id})
        self.runner.forget(("cases", id))
        return {}

    def execute(self, function, impl, corpus, timeout_ms=2000, **_):
        n = self.corpus_len[corpus]
        items, _ = self.runner.stream("execute", {"id": corpus, "function": function,
                                                  "file": self._file_of(function), "impl": impl},
                                      n, timeout_ms)
        return {"outcomes": [outcome_from_runner(o) for o in items]}

    def bench(self, function, impl, corpus, inner=1, **_):
        r = self.runner.call("bench", {"id": corpus, "function": function, "file": self._file_of(function),
                                       "impl": impl, "inner": inner}, timeout=3600)
        return {"ns": int(r["ns"])}

    # -- workloads
    def profile(self, run=None, **_):
        r = self.runner.call("profile", {"run": run or []}, timeout=3600)
        return r

    def capture(self, functions, run=None, limit=160, max_elems=1 << 16, seed=0, **_):
        r = self.runner.call("capture", {"run": run or [], "functions": functions, "limit": limit,
                                         "max_elems": max_elems, "seed": seed}, timeout=3600)
        r["samples"] = {f: [[from_runner(a) for a in case] for case in cases]
                        for f, cases in (r.get("samples") or {}).items()}
        return r

    # -- replay
    def load_cases(self, id, cases, **_):
        self.runner.remember(("cases", id), "load_cases", {"id": id, "cases": [[to_runner(a) for a in c]
                                                                               for c in cases]})
        self.case_len[id] = len(cases)
        return {"cases": len(cases)}

    def run_cases(self, function, id, impl=None, timeout_ms=2000, start=0, count=None, stop_on_timeout=False, **_):
        n = self.case_len[id] if count is None else min(self.case_len[id], start + count)
        params = {"id": id, "function": function, "file": self._file_of(function),
                  "impl": impl or {"kind": "current"}, "start": start, "end": n}
        items, last = self.runner.stream("run_cases", params, n, timeout_ms, stop_on_timeout=stop_on_timeout)
        native = last.get("native") if isinstance(last, dict) else None
        if native is None:
            try:
                native = self.native_status().get("kernels", {}).get(function)
            except (RunnerError, RunnerDied):
                native = None
        return {"outcomes": [outcome_from_runner(o) for o in items], "native": native}

    def native_status(self, **_):
        return self.runner.call("native_status", {}, timeout=120)

    def function_source(self, function, file=None, line=None, **_):
        function = self.own_id(function, file)
        try:
            c = self.contracts.get(function) or self.analyze(function)
        except Exception as e:  # noqa: BLE001 - not one the pack can port: its text can still be read and edited
            try:
                return self.edit_source(function, file, line)
            except (OSError, ValueError, bfa_edits.Unreadable):
                raise e from None
        a = c["adapter"]
        return {"function": function, "source": c["source"], "file": a["file"], "line": a.get("line", 1),
                "end_line": a.get("end_line", a.get("line", 1))}


def serve(adapter):
    """Line-delimited JSON-RPC 2.0 on stdin/stdout."""
    rpc_out = os.fdopen(os.dup(1), "w", buffering=1)
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    for line in sys.stdin:
        if not line.strip():
            continue
        req = json.loads(line)
        rid = req.get("id")
        method = req.get("method", "")
        params = req.get("params") or {}
        Runner.budget_ms = params.get("budget_ms")
        try:
            fn = getattr(adapter, method, None)
            if fn is None or method.startswith("_") or not callable(fn):
                raise AttributeError(f"unknown method {method!r}")
            resp = {"jsonrpc": "2.0", "id": rid, "result": fn(**params)}
        except Exception as e:  # noqa: BLE001
            resp = {"jsonrpc": "2.0", "id": rid, "error": {
                "code": -32000, "message": f"{type(e).__name__}: {e}",
                "data": traceback.format_exc(limit=6)}}
        rpc_out.write(json.dumps(resp) + "\n")
        if method == "shutdown":
            break
