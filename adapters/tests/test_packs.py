#!/usr/bin/env python3
"""Language pack tests: small projects, ported the way the engine ports them
(without its gates), against the same projects as they were written.

    python3 adapters/tests/test_packs.py [LANG…]    # all languages whose tools are here
    python3 adapters/tests/test_packs.py --keep c   # leave the work folder for a look

For each language (cases in pack_cases.py) the project is copied twice, one
copy is ported, and both must print the same:

1. after the port: every listed kernel runs natively, and what must be
   declined is;
2. after each edit, with nothing but the project's own build: an edited
   function (or one that uses an edited constant) runs its own code;
3. after the edit and the port's build step: the same, and every other
   kernel runs;
4. with the edit undone: every kernel runs again;
5. ported again as it is: not one byte changes;
6. ported again after the edits: the kernels run, with the edited meaning.

A language whose tools are missing is skipped; with BFA_REQUIRE_TOOLS set, as
in CI, it fails.
"""

import argparse
import concurrent.futures
import hashlib
import json
import os
import platform
import re
import shlex
import shutil
import struct
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
PACKS = os.environ.get("BFA_ADAPTERS_DIR") or os.path.dirname(HERE)
sys.path.insert(0, HERE)

from pack_cases import CASES  # noqa: E402

SHOWN = 12  # errors per language
MACOS = sys.platform == "darwin"
ARCHS = ("x86_64", "aarch64")
TARGET = {"arch": {"arm64": "aarch64", "AMD64": "x86_64"}.get(platform.machine(), platform.machine()),
          "os": "macos" if MACOS else "linux"}


# What `call_each` passes, by type (three of them for a sequence): the protocol's scalar types.
FLOAT = {"f": struct.unpack("<Q", struct.pack("<d", 1.5))[0]}
SAMPLE = {**{t: 2 for t in ("bigint", "i64", "i32", "u64", "u32", "u8")}, "f64": FLOAT, "f32": FLOAT, "bool": True}


class Failure(Exception):
    pass


class Declined(Failure):
    """The adapter answered with an error."""


# ------------------------------------------------------------ the adapter
class Adapter:
    """A language pack, over JSON-RPC as the engine talks to it."""

    def __init__(self, lang, root, state):
        with open(os.path.join(PACKS, lang, "language.json"), encoding="utf-8") as fh:
            self.conf = json.load(fh)
        self.log = tempfile.TemporaryFile("w+")
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", BFA_DISABLE="1", **QUIET)
        self.p = subprocess.Popen([sys.executable, os.path.join(PACKS, lang, self.conf["script"])], cwd=root, env=env,
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.log, text=True)
        self.n = 0
        self.info = self.call("initialize", root=root, state_dir=state)

    def call(self, method, **params):
        self.n += 1
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self.n, "method": method, "params": params}) + "\n")
        self.p.stdin.flush()
        while True:
            line = self.p.stdout.readline()
            if not line:
                self.log.seek(0)
                raise Failure(f"the adapter died in {method}\n{self.log.read()[-3000:]}")
            m = json.loads(line)
            if m.get("id") == self.n:
                break
        if "error" in m:
            raise Declined(m["error"].get("message") or str(m["error"]))
        return m["result"]

    def functions(self):
        r = self.call("discover")
        return sorted(f["function"] for f in (r["functions"] if isinstance(r, dict) else r))

    def close(self):
        self.p.kill()
        self.p.wait()
        for f in (self.p.stdin, self.p.stdout, self.log):
            f.close()


def call_each(a):
    """Call every function the pack reads once, as written, through its runner: the program that runs a function for
    the lab, built from the project with the project's own tools and settings."""
    for f in a.functions():
        try:
            c = a.call("inspect", function=f)
        except Declined:
            continue
        case = []
        for p in c["params"]:
            of = re.search(r"<(\w+)>", p["type"])
            one = SAMPLE[of[1] if of else p["type"]]
            case.append([one, one, one] if of else one)
        a.call("load_corpus", id=f, contract=c, cases=[case])
        out = a.call("execute", function=f, impl={"kind": "reference"}, corpus=f)["outcomes"]
        if len(out) != 1 or out[0]["timeout"] or out[0]["error"]:
            raise Failure(f"{f}{tuple(case)}, called by the pack's runner: {out}")


def port(lang, root, state):
    """Port every function the pack lowers, as crates/bfa-engine/src/port.rs writes it.
    Returns the ported functions, {declined function: why} and, for each architecture, the functions
    whose kernel the pack writes for this machine but not for that one: {arch: {function: why}}."""
    a = Adapter(lang, root, state)
    try:
        call_each(a)
        files = a.call("port_files")
        native = os.path.join(root, "bfa_native")
        for name, text in files["files"].items():
            write(os.path.join(native, name), text)
        done, declined, entries, elsewhere = [], {}, [], {arch: {} for arch in ARCHS}
        for f in a.functions():
            try:
                c = a.call("inspect", function=f)
                c.setdefault("symbol", "bfa_" + re.sub(r"[^0-9A-Za-z_]", "_", f))
                lows = {arch: a.call("lower", contract=c, target={**TARGET, "arch": arch}) for arch in ARCHS}
                for arch in ARCHS:
                    if "unsupported" in lows[arch]:
                        elsewhere[arch][f] = lows[arch]["unsupported"]
                low = lows[TARGET["arch"]]
                if "unsupported" in low:
                    raise Declined(low["unsupported"])
                glue = a.call("glue", contract=c, ext_name="_" + c["symbol"], target=TARGET)
            except Declined as e:
                declined[f] = str(e)
                continue
            info = c["adapter"]
            file = info.get("file") or info["module"].replace(".", "/") + ".py"
            path = os.path.join(root, file)
            text = read(path)
            if "port_hook" in a.info["capabilities"]:
                r = a.call("port_hook", text=text, hook=files["hook"], contract=c, file=file)
                text, function, more = r["text"], r.get("function", c["source"]), r.get("files") or {}
            else:
                text, function, more = add_hook(text, files["hook"]), c["source"], {}
            write(path, text)
            d = os.path.join(native, "kernels", c["symbol"])
            for name, t in {"kernel.s": low["source"], "glue.s": glue["source"], "function.txt": function,
                            "contract.json": json.dumps(c, indent=2) + "\n", **more}.items():
                write(os.path.join(d, name), t)
            entries.append({
                "function": f, "module": info["module"], "qualname": info["qualname"], "file": file,
                "symbol": c["symbol"], "ext": "_" + c["symbol"], "dir": "kernels/" + c["symbol"], "source": "kernel.s",
                "provenance": "", "target": {**TARGET, "features": []},
                "contract_sha": hashlib.sha256(json.dumps(c, sort_keys=True).encode()).hexdigest()[:16]})
            done.append(f)
        write(os.path.join(native, "kernels.json"), json.dumps({"version": 3, "kernels": entries}, indent=2) + "\n")
        return done, declined, elsewhere
    finally:
        a.close()


def add_hook(text, hook):
    """crates/bfa-engine/src/port.rs `add_hook`, for a pack that does not place its own."""
    if "--- bfa:native" in text:
        return text
    lines = [ln + "\n" for ln in text.split("\n")[:-1]] + [text.rsplit("\n", 1)[-1]]
    at = next((i for i, ln in enumerate(lines) if re.match(r"if __name__ == ['\"]__main__['\"]:", ln)), None)
    if at is not None:
        return "".join(lines[:at]) + hook + "\n" + "".join(lines[at:])
    return text + ("" if text.endswith("\n") or not text else "\n") + "\n" + hook


# -------------------------------------------------------- running a project
def cc(var="CC", default="cc"):
    return shlex.split(os.environ.get(var) or default)


def c_status(kernels):
    """The counters are in the same program, unless the build left their kernels out."""
    names = {k["function"]: "bfa_stats_" + k["ext"].lstrip("_") for k in kernels}
    return "bfa_status();", """#include <stdio.h>
#ifdef __cplusplus
#define BFA_WEAK extern "C" __attribute__((weak))
#else
#define BFA_WEAK extern __attribute__((weak))
#endif
""" + "".join(f"BFA_WEAK void {s}(long long *);\n" for s in names.values()) + """
static void bfa_show(const char *f, void (*stats)(long long *)) {
    long long o[3] = {0, 0, 0};
    if (stats) stats(o);
    printf("BFA %s %lld %lld %s\\n", f, o[0], o[1], !stats ? "its own code" : o[2] == 2 ? "disabled" : "native");
}

static void bfa_status(void) {
""" + "".join(f'    bfa_show("{f}", {s});\n' for f, s in names.items()) + "}\n\n"


def java_run():
    return ["sh", "-c", "rm -rf target && mkdir target && javac -nowarn -encoding UTF-8 -d target "
                        "$(find . -name '*.java' ! -name '*Test.java') && exec java -cp target demo.Main"]


QUIET = {"DOTNET_CLI_TELEMETRY_OPTOUT": "1", "DOTNET_NOLOGO": "1", "MSBUILDDISABLENODEREUSE": "1"}
# lang: (what it needs, how the project runs, what prints the state of its kernels[, code outside of main])
RECIPES = {
    "python": ([sys.executable, "-V"], [sys.executable, "main.py"],
               "import bfa_native\nfor f, s in bfa_native.status().items():\n"
               "    print('BFA', f, s.get('calls', 0), s.get('fallbacks', 0), s['state'])"),
    "ruby": (["ruby", "-v"], ["ruby", "main.rb"],
             'BfaNative.status.each { |f, s| puts "BFA #{f} #{s["calls"].to_i} #{s["fallbacks"].to_i} #{s["state"]}" }'),
    "javascript": (["node", "-v"], ["node", "main.js"],
                   "for (const [f, s] of Object.entries(require('./bfa_native/bfa_native.js').status())) "
                   "console.log('BFA', f, s.calls || 0, s.fallbacks || 0, s.state);"),
    "lua": (["lua", "-v"], ["lua", "main.lua"],
            'for f, s in pairs(require("bfa_native").status()) do '
            'print("BFA " .. f .. " " .. (s.calls or 0) .. " " .. (s.fallbacks or 0) .. " " .. s.state) end'),
    "php": (["php", "-r", "exit(extension_loaded('ffi') ? 0 : 1);"], ["php", "main.php"],
            'foreach (BfaNative::status() as $f => $s) { '
            'echo "BFA $f ", $s["calls"] ?? 0, " ", $s["fallbacks"] ?? 0, " ", $s["state"], "\\n"; }'),
    "r": (["Rscript", "--version"], ["Rscript", "main.R"],
          'st <- getOption("bfa.native")$status_of()\nfor (f in names(st)) { s <- st[[f]]; '
          'cat("BFA", f, max(0, s$calls), max(0, s$fallbacks), s$state, "\\n") }'),
    "go": (["go", "version"], ["go", "run", "."],
           'for f, s := range bfa_native.Status() {\n\t\tfmt.Println("BFA", f, s["calls"], s["fallbacks"], s["state"])\n\t}',
           '\n\t"example.com/packs/bfa_native"'),
    "java": (["javac", "--version"], java_run(),
             'System.out.println("BFA " + bfa_native.BfaNative.status());'),
    "csharp": (["dotnet", "--version"], ["dotnet", "run", "-c", "Release"],
               'Console.WriteLine("BFA " + BfaNative.Runtime.Status());'),
    "c": (["clang", "--version"], None, c_status),
    "cpp": (["clang", "--version"], None, c_status),
    "rust": (["cargo", "--version"], ["cargo", "run", "--release", "--quiet"],
             'for (f, state, calls, fallbacks) in kernels::bfa_native::status() '
             '{ println!("BFA {f} {calls} {fallbacks} {state}"); }'),
}


def run(cmd, cwd, what, env=None):
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", **QUIET, **(env or {}))
    env.pop("BFA_DISABLE", None)
    env.pop("CARGO_TARGET_DIR", None)
    r = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, timeout=600)
    if r.returncode:
        raise Failure(f"{what}: {' '.join(cmd)[:300]}: exit {r.returncode}\n{r.stdout[-1500:]}\n{r.stderr[-3000:]}")
    return r.stdout


def output(lang, root, what, env=None):
    """Build and run the project: (what it prints, {function: (calls, fallbacks, state)})."""
    cmd = RECIPES[lang][1]
    if lang in ("c", "cpp"):
        exe = os.path.join(root, "main.exe")
        ext, comp = ("c", cc()) if lang == "c" else ("cpp", cc("CXX", "c++") + ["-std=c++20"])
        weak = ["-Wl,-undefined,dynamic_lookup"] if MACOS else []
        run(comp + ["-O2", "-o", exe, f"main.{ext}", f"kernels.{ext}", *weak, "-lm"], root, what, env)
        cmd = [exe]
    said, states = [], {}
    for line in run(cmd, root, what, env).splitlines():
        if line.startswith("BFA {"):
            states = {f: (s.get("calls", 0), s.get("fallbacks", 0), s["state"]) for f, s in json.loads(line[4:]).items()}
        elif line.startswith("BFA "):
            _, f, calls, fallbacks, state = line.split(" ", 4)
            states[f] = (*(int(float(x)) if re.fullmatch(r"[\d.e+]+", x) else 0 for x in (calls, fallbacks)),
                         state.strip())
        else:
            said.append(line)
    return said, states


# ------------------------------------------------------------------ files
def read(path):
    with open(path, encoding="utf-8", newline="") as fh:
        return fh.read()


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as fh:
        fh.write(text)


def tree(root):
    out = {}
    for dp, dn, fn in os.walk(root):
        dn[:] = [d for d in dn if d not in ("_build", "target", "bin", "obj", "__pycache__")]
        for f in fn:
            if not f.endswith(".exe"):
                p = os.path.join(dp, f)
                with open(p, "rb") as fh:
                    data = fh.read()
                out[os.path.relpath(p, root)] = without_lines(json.loads(data)) if f.endswith(".json") else data
    return out


def without_lines(v):
    """crates/bfa-engine/src/port.rs `without_lines`: the hooks move what follows them."""
    if isinstance(v, dict):
        return {k: without_lines(x) for k, x in v.items()
                if k not in ("line", "line_map", "contract_sha") and not k.endswith("_line")}
    return [without_lines(x) for x in v] if isinstance(v, list) else v


class Pack:
    def __init__(self, lang, work):
        self.lang, self.case = lang, CASES[lang]
        self.native, self.declined = set(self.case["native"]), dict(self.case.get("declined", {}))
        self.elsewhere = {arch: {} for arch in ARCHS}
        self.decline_on(self.case.get("declined_on", {}))
        self.plain, self.ported = os.path.join(work, "plain"), os.path.join(work, "ported")
        self.state = os.path.join(work, "state")
        self.errors = []

    def decline_on(self, reasons):
        """{arch: {function: why}}: from here on, these are declined on that architecture."""
        for arch in ARCHS:
            self.elsewhere[arch].update(reasons.get(arch, {}))
        here = self.elsewhere[TARGET["arch"]]
        self.native -= set(here)
        self.declined.update(here)

    def check(self, ok, message):
        if not ok:
            self.errors.append(message)

    def materialize(self, root, status="", extra=""):
        """Write the project; with `status`, only the file that prints it."""
        for name, text in self.case["files"].items():
            if status and "@STATUS@" not in text:
                continue
            text = text.replace("@LATIN@", "é, ü, Ω and 𝛑").replace("@FF@", "\f")
            text = text.replace("@STATUS@", status).replace("@EXTRA@", extra)
            write(os.path.join(root, name), text.rstrip("\n") if name == self.case.get("no_final_newline") else text)

    def show_status(self):
        what = RECIPES[self.lang][2:]
        if callable(what[0]):
            what = what[0](json.loads(read(os.path.join(self.ported, "bfa_native", "kernels.json")))["kernels"])
        self.materialize(self.ported, *what)

    def build_step(self):
        # What `bfa apply` runs; Rust and others assemble the kernels in the project's own build.
        cmd = self.case.get("build")
        if cmd:
            run([sys.executable if c == "python3" else c for c in cmd], self.ported, "the port's build step")

    def compare(self, what, own=(), off=False, env=None):
        """Both copies print the same. In the ported one, `own` functions run their own code and the
        others their kernels (`off`: any may run its own code)."""
        want, _ = output(self.lang, self.plain, f"{what} (not ported)", env)
        got, states = output(self.lang, self.ported, what, env)
        for w, g in zip(want, got):
            self.check(w == g, f"{what}: ported prints {g!r}, not ported {w!r}")
        self.check(len(want) == len(got), f"{what}: ported prints {len(got)} lines, not ported {len(want)}")
        for f in sorted(self.native):
            calls, fallbacks, state = states.get(f, (0, 0, "not listed"))
            runs = state == "native" and calls > fallbacks
            if f in own:
                self.check(not runs, f"{what}: {f} still runs its old kernel ({calls} calls, {fallbacks} fallbacks)")
            elif not off:
                self.check(runs, f"{what}: {f} does not run its kernel: {state} ({calls} calls, {fallbacks} fallbacks)")

    def edit(self, e, undo=False):
        for root in (self.plain, self.ported):
            path = os.path.join(root, e["file"])
            text = read(path)
            for old, new in [(b, a) for a, b in reversed(e["texts"])] if undo else e["texts"]:
                if text.count(old) != 1:
                    raise Failure(f"edit {e['what']!r}: {old!r} occurs {text.count(old)} times in {e['file']}")
                text = text.replace(old, new)
            write(path, text)

    def port(self, what):
        done, declined, elsewhere = port(self.lang, self.ported, self.state)
        for f in sorted(self.native - set(done)):
            self.check(False, f"{what}: {f} was declined: {declined.get(f, 'not found')}")
        for f, why in self.declined.items():
            self.check(f in declined, f"{what}: {f} should be declined ({why})")
            self.check(why in declined.get(f, why), f"{what}: {f} is declined for another reason: {declined.get(f)}")
        for f in sorted(set(done) - self.native - set(self.declined)):
            self.check(False, f"{what}: {f} was ported, but the case does not list it")
        for arch in ARCHS:
            for f in self.case["native"]:
                why, said = self.elsewhere[arch].get(f), elsewhere[arch].get(f)
                self.check((why is None) == (said is None) and (why or "") in (said or ""),
                           f"{what}: for {arch}, {f} is {'declined: ' + said if said else 'lowered'}, "
                           f"but should be {f'declined ({why})' if why else 'lowered'}")

    def test(self):
        self.materialize(self.plain)
        self.materialize(self.ported)
        self.port("first port")
        self.show_status()
        self.build_step()
        self.compare("ported")
        for env in self.case.get("environments", []):
            self.compare(f"ported, then built with {env}", off=True, env=env)
        coarse = self.lang in ("c", "cpp")  # an edited file runs no kernel until the build step has seen it
        for e in self.case["edits"]:
            time.sleep(1.1 if coarse else 0)  # __TIMESTAMP__ counts seconds
            self.edit(e)
            own = [f for f in self.native if f in e["own"]]
            self.compare(f"edited: {e['what']}", own, off=coarse)
            self.build_step()
            self.compare(f"edited and built: {e['what']}", own)
            time.sleep(1.1 if coarse else 0)
            self.edit(e, undo=True)
        self.build_step()
        self.compare("edits undone")
        before = tree(self.ported)
        self.port("ported again")
        for name, data in sorted(tree(self.ported).items()):
            if before.pop(name, None) != data:
                self.check(False, f"ported again as it is: {name} changed")
        self.check(not before, f"ported again as it is: {sorted(before)} went away")
        for e in self.case["edits"]:
            self.edit(e)
            self.decline_on(e["declined_on"])
        self.port("ported again after the edits")
        self.build_step()
        self.compare("ported again after the edits")


def test(lang, keep=False):
    """Returns whether the language passed, and what to print."""
    need = RECIPES[lang][0]
    if not shutil.which(need[0]) or subprocess.run(need, capture_output=True).returncode:
        return not os.environ.get("BFA_REQUIRE_TOOLS"), f"{lang}: skipped, `{' '.join(need)}` does not run"
    work = tempfile.mkdtemp(prefix=f"bfa-packs-{lang}-")
    t0 = time.time()
    p = Pack(lang, work)
    try:
        p.test()
    except (Failure, subprocess.TimeoutExpired) as e:
        p.errors.append(str(e))
    said = [f"{lang}: {len(p.native)} kernels, {len(p.case['edits'])} edits, {time.time() - t0:.0f} s: "
            + ("ok" if not p.errors else f"{len(p.errors)} FAILED")]
    said += ["  " + e.replace("\n", "\n    ") for e in p.errors[:SHOWN]]
    if len(p.errors) > SHOWN:
        said.append(f"  … and {len(p.errors) - SHOWN} more")
    if keep:
        said.append(f"  work folder: {work}")
    else:
        shutil.rmtree(work, ignore_errors=True)
    return not p.errors, "\n".join(said)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("lang", nargs="*", help=f"of {', '.join(CASES)}")
    ap.add_argument("--keep", action="store_true", help="keep the work folder")
    ap.add_argument("-j", type=int, default=os.cpu_count(), help="languages at a time (default: one per CPU)")
    args = ap.parse_args()
    ok = True
    with concurrent.futures.ThreadPoolExecutor(args.j) as pool:
        for passed, said in pool.map(lambda lang: test(lang, args.keep), args.lang or CASES):
            print(said, flush=True)
            ok = ok and passed
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
