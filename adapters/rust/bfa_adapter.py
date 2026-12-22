#!/usr/bin/env python3
"""BlazinglyFastAnything language adapter for Rust (protocol v1).

This process speaks the adapter protocol (docs/ADAPTER_PROTOCOL.md). Rust
code runs in a runner that BFA generates and builds with cargo: a small
binary crate that depends on the project's crate by path and calls its
functions (bfa_rust_harness). A function's source is read by a parser for
the Rust subset BFA lowers and translated to the annotated Python the shared
lowering reads (bfa_rust_front), lowered straight to assembly, and wrapped
in boundary glue that is also assembly (bfa_rust_glue). A port adds the
kernel to the crate itself: a block at the top of the function assembles
kernel and glue with `global_asm!` and calls them (no C, no build script,
no extra crate).

The functions BFA can call are the library target's (src/lib.rs, or
[lib] path): a project whose code is all in src/main.rs moves it into a
library first. Function ids are Rust paths inside the crate, written with
`.` for `::` (the separator BFA's --focus reads): `kernels.close_pairs` for
`crate::kernels::close_pairs`, or `dot` for a function in src/lib.rs. At a
workspace's root they are the functions of every member with a library, and
their ids start with its name: `fast.kernels.dot` for `fast::kernels::dot`.
The profile also has methods, generic functions and those of programs.
"""

import hashlib
import json
import os
import re
import shlex
import shutil
import struct
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "common"))
sys.path.insert(0, HERE)

import bfa_edits  # noqa: E402
import bfa_host  # noqa: E402
import bfa_mutate  # noqa: E402
import bfa_profile  # noqa: E402
import bfa_rust_front as front  # noqa: E402
import bfa_rust_glue  # noqa: E402
import bfa_rust_harness as harness  # noqa: E402

try:
    import tomllib
except ImportError:  # Python < 3.11
    tomllib = None

COPY_SKIP = {"target", ".git", ".bfa", "node_modules", ".hg", ".svn"}
PROBE = "bfa-probe"     # the profiler, a crate of the instrumented copy
RUNTIME_BEGIN = "--- bfa:native runtime"
# Generated code passes in a project that denies every lint (groups first, then lints that belong to none).
ALLOW = ("unknown_lints, warnings, unused, nonstandard_style, future_incompatible, rust_2018_idioms, "
         "rust_2024_compatibility, unsafe_code, unused_qualifications, deprecated_in_future, long_running_const_eval, "
         "clippy::all, clippy::pedantic, clippy::nursery, clippy::restriction")


def cargo():
    return os.environ.get("BFA_CARGO", "cargo")


def read_toml(path):
    with open(path, "rb") as fh:
        data = fh.read()
    if tomllib is not None:
        return tomllib.loads(data.decode("utf-8"))
    # a fallback for the few keys BFA reads: [package] name / edition, [lib] name / path
    out, table = {}, None
    for line in data.decode("utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        m = re.match(r"^\[([A-Za-z0-9_.\-]+)\]$", line)
        if m:
            table = out.setdefault(m.group(1), {})
            continue
        m = re.match(r'^([A-Za-z0-9_\-]+)\s*=\s*"([^"]*)"$', line)
        if m and table is not None:
            table[m.group(1)] = m.group(2)
    return out


def symbol_for(lib, function_id, *meaning):
    """The kernel's name in the program it is linked into, which may hold two versions of this crate: kernels
    share a name only if their functions do the same."""
    base = re.sub(r"[^0-9A-Za-z_]", "_", function_id.replace(".", "__"))
    text = json.dumps([lib, function_id, *meaning], sort_keys=True)
    return f"bfa_{base}_{hashlib.sha256(text.encode()).hexdigest()[:10]}"


def language_facts(params, returns, rust_ret):
    types = {p["type"] for p in params} | {returns}
    facts = []

    def add(i, text):
        facts.append({"id": i, "provenance": "language", "text": text})

    if any(t in ("i64", "i32") or t.endswith(("<i64>", "<i32>", "<u8>")) for t in types) or rust_ret == "usize":
        add("lang.rs.int_overflow",
            "Integer `+ - *` overflow panics in debug builds and wraps in release builds (as `overflow-checks` "
            "says). The kernel computes in checked int64 and returns BFA_FALLBACK on any overflow or on an i32, "
            "u8 or usize result out of range, so the Rust code decides; `wrapping_*` methods wrap exactly.")
        add("lang.rs.int_division",
            "Integer `/` truncates toward zero and `%` takes the dividend's sign. Division by zero and MIN / -1 "
            "panic in every build: the kernel returns BFA_FALLBACK and the Rust code panics.")
        add("lang.rs.casts",
            "`as` casts: int to f64 rounds to nearest; f64 to int truncates and saturates (NaN is 0): the "
            "kernel falls back wherever the cast would saturate; int to i32 or u8 keeps the low bits.")
    if rust_ret == "usize" or "usize" in types:
        add("lang.rs.usize",
            "usize is unsigned and 64 bits wide; the kernel keeps usize values in int64 (never negative) and "
            "falls back on a value of 2^63 or more and on a subtraction below zero (a panic or wrap in Rust).")
    if any("f64" in t for t in types):
        add("lang.rs.f64_strict",
            "f64 is IEEE-754 binary64; rustc evaluates each operation with one rounding, left to right: no FMA "
            "contraction, no reassociation, no flush-to-zero. Division by zero is inf or NaN, `%` is fmod. "
            "Results must be bit-identical, including -0.0; the sign and payload of a NaN result are "
            "unspecified in Rust (LLVM may commute operands), so any NaN matches any NaN.")
    if any(t.startswith(("slice", "mut_slice")) for t in types):
        add("lang.rs.bounds",
            "Indexing out of bounds panics: the kernel checks every index and returns BFA_FALLBACK, and the "
            "Rust code panics the same way.")
    if any(t.startswith("mut_slice") for t in types):
        add("lang.rs.mut_slice",
            "A `&mut [T]` cannot alias another argument (borrow rules). The glue copies it in and back only on "
            "BFA_OK, so a fallback after a partial update leaves the caller's slice untouched.")
    return facts


# ===================================================================== crate
class ModFile:
    def __init__(self, rel, text, modpath, pub, child_dir):
        self.rel = rel
        self.raw = text
        self.text = bfa_host.blank_hooks(text)
        self.lines = bfa_host.split_lines(self.text)
        self.toks = front.tokenize(self.text)
        self.items, self.inner = front.parse_items(self.toks)
        self.modpath = modpath          # Rust path of the file's module
        self.pub = pub                  # reachable from outside the crate
        self.child_dir = child_dir


class Crate:
    """A package's library target and its module tree. Paths are relative to the project's root."""

    def __init__(self, root, manifest, package, lints, program=None):
        """`package` is `cargo metadata`'s, `lints` the [lints] that hold for it. Of a `program` (one of its other
        targets), which nothing outside of it can call, only the files are of interest."""
        self.root = root
        self.error = None
        self.manifest = manifest
        self.package = package["name"]
        self.files = []     # ModFile
        self.fns = {}       # id -> (ModFile, item, inline modpath within the file, reachable)
        self.consts = {}    # module path tuple -> {name: (type, value)}
        libs = [program] if program else [t for t in package["targets"] if any(k.endswith("lib") for k in t["kind"])]
        self.lib = libs[0]["name"].replace("-", "_") if libs else self.package.replace("-", "_")
        self.alias = "user_" + self.lib     # the crate's name in BFA's runner
        self.prefix = "" if manifest == "Cargo.toml" else self.lib + "."    # of its functions' ids
        self.edition = libs[0]["edition"] if libs else package["edition"]
        self.lib_path = inside(root, libs[0]["src_path"]) if libs else None
        if self.lib_path is None:
            self.error = (f"the crate {self.package} has no library target: BFA calls functions from outside the "
                          "crate, so they must live in a library (move them from src/main.rs into src/lib.rs and "
                          "`use` them from main)")
            return
        if program:
            self._walk(self.lib_path, [], False, os.path.dirname(self.lib_path))
            return
        if not {"lib", "rlib", "dylib"} & set(libs[0]["kind"]):
            self.error = (f"the library of {self.package} is a {' and '.join(libs[0]['kind'])}: for BFA to call it "
                          "from Rust, its crate-type must also list \"rlib\"")
            return
        self._walk(self.lib_path, [], True, os.path.dirname(self.lib_path))
        refused = []    # lint settings a port does not compile under
        for a in self.files[0].inner if self.files else []:
            if a == "no_std":
                self.error = f"the crate {self.package} is #![no_std]: a port needs std"
            elif re.match(r"forbid *\(|deny *\(.*\bunsafe_code\b", a):
                refused.append(f"#![{a}]")
        for tool, levels in lints.items():
            for lint, level in levels.items() if isinstance(levels, dict) else []:
                level = level.get("level") if isinstance(level, dict) else level
                if level == "forbid" or level == "deny" and lint == "unsafe_code":
                    refused.append(f"{lint} = \"{level}\" ([lints.{tool}])")
        if refused:
            self.error = (f"the crate {self.package} has {', '.join(refused)}: a port needs `unsafe` blocks, and to "
                          "allow lints in the code it adds (which `deny` permits and `forbid` does not)")

    def _walk(self, rel, modpath, pub, child_dir):
        path = os.path.join(self.root, rel)
        try:
            with open(path, encoding="utf-8") as fh:
                text = fh.read()
            mf = ModFile(rel, text, modpath, pub, child_dir)
        except (OSError, UnicodeDecodeError, front.Unsupported):
            return
        self.files.append(mf)
        self._items(mf, mf.items, modpath, [], pub, child_dir)

    def _items(self, mf, items, modpath, inline, pub, child_dir):
        consts = self.consts.setdefault(tuple(modpath), {})
        for it in items:
            if it["kind"] != "const":
                continue
            try:
                t = front.type_of_rust(it["ty"], it["line"], "const")
                if isinstance(t, str) and t != "unit":
                    consts[it["name"]] = (t, front.eval_const(mf.toks, it["expr"], t, consts))
            except (front.Unsupported, ValueError, TypeError, ZeroDivisionError):
                pass
        for it in items:
            attrs = [a.replace(" ", "") for a in it.get("attrs", [])]
            if any(a.startswith("cfg(") or a == "test" for a in attrs):
                continue
            name = it["name"][2:] if it["name"].startswith("r#") else it["name"]
            if it["kind"] == "fn":
                fid = self.prefix + ".".join(modpath + [name])
                if fid not in self.fns:
                    self.fns[fid] = (mf, it, inline, pub and it["vis"] == "pub")
            elif it["kind"] == "mod":
                if any(a.startswith("path") for a in attrs):
                    continue
                sub_pub = pub and it["vis"] == "pub"
                if it["inline"] is not None:
                    a, b = it["inline"]
                    try:
                        sub, _ = front.parse_items(mf.toks, a, b)
                    except front.Unsupported:
                        continue
                    self._items(mf, sub, modpath + [name], inline + [name], sub_pub,
                                os.path.join(child_dir, name))
                elif not inline:
                    for cand in (os.path.join(child_dir, name + ".rs"), os.path.join(child_dir, name, "mod.rs")):
                        if os.path.exists(os.path.join(self.root, cand)):
                            self._walk(os.path.normpath(cand), modpath + [name], sub_pub,
                                       os.path.join(child_dir, name))
                            break


def inside(root, path):
    """`path` relative to `root`, or None when it is not below it."""
    for r, p in ((root, path), (os.path.realpath(root), os.path.realpath(path))):
        rel = os.path.relpath(p, r)
        if rel.split(os.sep)[0] != os.pardir:
            return rel
    return None


class Project:
    """The package at the project's root and the members of its workspace, those with a library target. `programs` are
    the crates of their executables."""

    def __init__(self, root):
        self.root = root
        path = os.path.join(root, "Cargo.toml")
        if not os.path.exists(path):
            raise ValueError("the project has no Cargo.toml: BFA replays and ports functions of Cargo packages; those of "
                             "others it can edit, and judge the edit by the whole program")
        r = subprocess.run([cargo(), "metadata", "--no-deps", "--format-version=1", "--manifest-path", path], cwd=root,
                           env=dict(os.environ, CARGO_TERM_COLOR="never"), capture_output=True, text=True, errors="replace", timeout=300)
        if r.returncode != 0:
            raise ValueError(f"cannot read the project's Cargo.toml:\n{r.stderr[-3000:]}")
        self.toml = read_toml(path)
        self.crates = []
        self.programs = []
        self.fns = {}       # id -> (Crate, ModFile, item, inline modpath within the file, reachable)
        without = []
        for package in json.loads(r.stdout)["packages"]:
            manifest = inside(root, package["manifest_path"])
            if manifest is None:
                continue    # the project's root is itself a member of a larger workspace
            lints = read_toml(os.path.join(root, manifest)).get("lints") or {}
            if lints.get("workspace"):
                lints = (self.toml.get("workspace") or {}).get("lints") or {}
            crate = Crate(root, manifest, package, lints)
            (self.crates if crate.files else without).append(crate)
            for target in package["targets"]:
                if {"bin", "example", "bench"} & set(target["kind"]) and inside(root, target["src_path"]) is not None:
                    self.programs.append(Crate(root, manifest, package, lints, target))
        self.crates.sort(key=lambda c: (c.prefix != "", c.manifest))
        for c in self.crates:
            for fid, found in c.fns.items():
                self.fns.setdefault(fid, (c, *found))
        self.error = without[0].error if without and not self.crates else None

    def find(self, function):
        if function not in self.fns:
            if self.error:
                raise ValueError(f"{function}: {self.error}")
            names = " or ".join([f"`{c.prefix}…`" for c in self.crates if c.prefix][:3])
            raise ValueError(f"no function {function!r} in the project's libraries (ids are Rust paths with `.` for "
                             "`::`, like kernels.dot" + (f"; those of a workspace's members start with {names}" if names
                                                         else "") + ")")
        return self.fns[function]


# ==================================================================== runner
class HarnessRunner(bfa_host.Runner):
    """A runner that is (re)built with cargo before it starts."""

    def __init__(self, adapter, crate_root, entries_fn, tag):
        super().__init__([], crate_root)
        self.adapter = adapter
        self.crate_root = crate_root
        self.entries_fn = entries_fn
        self.tag = tag

    def _start(self):
        self.argv = [self.adapter.build_harness(self.crate_root, self.entries_fn(), self.tag)]
        super()._start()


# =================================================================== adapter
class RustAdapter(bfa_host.HostAdapter):
    NAME = "rust"
    DISPLAY = "Rust"
    VERSION = "0.1.0"
    CAPABILITIES = ["discover", "inspect", "lower", "glue", "execute", "bench", "domain_guards", "port", "static_kernel",
                    "port_hook", "profile", "capture", "replay", "plant"]

    def __init__(self):
        super().__init__()
        self.project = None
        self.project_key = None
        self.wanted = set()     # the crates the runner is built with
        self.raw_cases = {}
        self.variants = {}      # mutant source -> (runner, dispatch key)
        self.variant_runner = None
        self._rustc = None

    # -- lifecycle: the runner is built on first use (a first build can take a while)
    def initialize(self, root, state_dir=None, pin_cpu=None, **_):
        self.root = os.path.realpath(root)
        self.state_dir = os.path.abspath(state_dir or os.path.join(self.root, ".bfa"))
        os.chdir(self.root)
        pinned = None
        if pin_cpu is not None and hasattr(os, "sched_setaffinity"):
            try:
                os.sched_setaffinity(0, {int(pin_cpu)})
                pinned = int(pin_cpu)
            except OSError:
                pinned = None
        self.runner = HarnessRunner(self, self.root, self.harness_entries, "main")
        return {
            "protocol": bfa_host.PROTOCOL_VERSION,
            "name": self.NAME,
            "version": self.VERSION,
            "language": self.NAME,
            "runtime": self.runtime_version(),
            "pinned_cpu": pinned,
            "capabilities": self.CAPABILITIES + self.EDIT_CAPABILITIES,
            "glue": self.glue_flags(),
        }

    def shutdown(self, **_):
        for r in [self.runner, self.variant_runner]:
            if r:
                r.kill()
        return {}

    def runtime_version(self):
        if self._rustc is None:
            try:
                self._rustc = subprocess.run([os.environ.get("BFA_RUSTC", "rustc"), "--version"], capture_output=True,
                                             text=True, errors="replace", timeout=60).stdout.strip() or "?"
            except (OSError, subprocess.TimeoutExpired):
                self._rustc = "?"
        return self._rustc

    def runner_argv(self):
        return []

    def glue_flags(self):
        if sys.platform == "darwin":
            return {"ldflags": []}
        # the harness opens lab libraries RTLD_LOCAL; each glue must still call its own kernel
        return {"ldflags": ["-Wl,-Bsymbolic"]}

    # -- source
    def _project(self):
        sig = []
        for dirpath, dirnames, filenames in os.walk(self.root):
            dirnames[:] = sorted(d for d in dirnames if d not in COPY_SKIP and d != "bfa_native"
                                 and not d.startswith("."))
            for n in sorted(filenames):
                if n.endswith(".rs") or n == "Cargo.toml":
                    p = os.path.join(dirpath, n)
                    try:
                        sig.append((p, os.stat(p).st_mtime_ns))
                    except OSError:
                        pass
        key = hash(tuple(sig))
        if self.project is None or key != self.project_key:
            self.project = Project(self.root)
            self.project_key = key
        return self.project

    def functions(self):
        p = self._project()
        if p.error:
            raise ValueError(p.error)
        return [{"function": fid, "file": mf.rel, "line": it["line"]} for fid, (_, mf, it, _, _) in p.fns.items()]

    def _consts(self, c, mf, inline):
        return dict(c.consts.get(tuple(mf.modpath + inline), {}))

    # -- contracts
    def analyze(self, function):
        c, mf, it, inline, reachable = self._project().find(function)
        if c.error:
            raise ValueError(f"{function}: {c.error}")
        if not reachable:
            raise ValueError(f"{function}: not public (`pub fn` in `pub mod`s): BFA's runner calls it from "
                             "outside the crate")
        try:
            py, params, ret, consts_json, line_map, info = front.translate(mf.toks, it, self._consts(c, mf, inline),
                                                                           mf.lines)
        except front.Unsupported as e:
            raise ValueError(f"{function}: {e}")
        ob, cb = it["body"]
        if mf.toks[ob + 1].line == mf.toks[ob].line or mf.toks[cb].line == mf.toks[ob].line:
            raise ValueError(f"{function}: line {mf.toks[ob].line}: the body's `{{` must end its line (the port "
                             "adds its block on the next line); reformat with rustfmt")
        if mf.toks[ob + 1].text == "#":
            raise ValueError(f"{function}: inner attributes in the body are not supported")
        line, end_line = it["line"], it["end_line"]
        source = bfa_host.strip_hooks("\n".join(bfa_host.split_lines(mf.raw)[line - 1:end_line]) + "\n")
        facts = language_facts(params, ret, info["rust_ret"])
        mut = [p["name"] for p in params if p["type"].startswith("mut_")]
        used = sorted(info["const_types"])
        facts.append({
            "id": "inferred.pure", "provenance": "inferred", "precondition": True,
            "text": "Reads only its parameters, locals" + (f" and constants {used}" if used else "")
            + "; " + (f"writes only elements of {mut}" if mut else "writes nothing")
            + "; calls no functions, performs no I/O and keeps no state between calls."})
        for name in used:
            facts.append({"id": f"inferred.const.{name}", "provenance": "inferred", "guarded": True,
                          "text": f"Constant `{name}` == {info['const_types'][name][1]} (compiled into the kernel; the "
                                  "port's block re-checks it, so the Rust code runs if the constant changes)."})
        return {
            "function": function,
            "language": "rust",
            "symbol": symbol_for(c.lib, function, source, params, ret, consts_json, info),
            "params": params,
            "returns": ret,
            "facts": facts,
            "source": source,
            "adapter": {
                "file": mf.rel,
                "module": "::".join(mf.modpath + inline),
                "qualname": it["name"],
                "file_module": "::".join(mf.modpath),
                "inline": inline,
                "consts": consts_json,
                "py": py,
                "line_map": {str(k): v for k, v in line_map.items()},
                "line": line,
                "end_line": end_line,
                "rust": info,
                "edition": c.edition,
            },
        }

    def make_glue(self, contract, ext_name, target):
        try:
            return bfa_rust_glue.generate(contract, ext_name, target)
        except bfa_rust_glue.Unsupported as e:
            raise ValueError(str(e))

    # -- the runner
    def _signature_entries(self, project, wanted):
        """What the runner needs to know of the functions `wanted(function, crate)` picks."""
        out = []
        for fid, (c, mf, it, inline, reachable) in project.fns.items():
            if not reachable or c.error or not wanted(fid, c):
                continue
            if it["generics"] or it["quals"] or it["body"] is None:
                continue
            try:
                params, ret = front.signature(mf.toks, it)
            except front.Unsupported:
                continue
            out.append({"key": fid, "crate": c.manifest,
                        "path": "::".join([c.alias] + mf.modpath + inline + [it["name"]]),
                        "params": [(n, t if isinstance(t, str) else list(t)) for n, t, _ in params], "ret": ret})
        return out

    def harness_entries(self):
        project = self._project()
        if len(project.crates) == 1:
            self.wanted.add(project.crates[0].manifest)
        return self._signature_entries(project, lambda _, c: c.manifest in self.wanted)

    def _want(self, function):
        """Have the runner include the crate of `function`: a workspace can hold crates that do not build here."""
        crate = self._project().find(function)[0]
        if crate.manifest not in self.wanted:
            self.wanted.add(crate.manifest)
            self.runner.kill()      # the next call starts it again, with this crate and all it was told

    def build_harness(self, crate_root, entries, tag):
        project = self._project() if crate_root == self.root else Project(crate_root)
        status = [(c, "::".join([c.alias] + mf.modpath + ["bfa_native"])) for c in project.crates for mf in c.files
                  if RUNTIME_BEGIN in mf.raw and mf.pub]
        used = {e["crate"] for e in entries} | {c.manifest for c, _ in status}
        deps = {c.alias: (os.path.join(crate_root, os.path.dirname(c.manifest)), c.package)
                for c in project.crates if c.manifest in used}
        key = hashlib.sha1(f"{crate_root}|{tag}".encode()).hexdigest()[:16]
        hdir = os.path.join(self.state_dir, "rust", key)
        os.makedirs(os.path.join(hdir, "src"), exist_ok=True)
        files = {"Cargo.toml": harness.harness_manifest(deps, crate_root, project.toml),
                 "src/main.rs": harness.harness_source(entries, [path for _, path in status])}
        try:
            with open(os.path.join(crate_root, "Cargo.lock"), encoding="utf-8") as fh:
                files["Cargo.lock"] = fh.read()     # the crate's versions of its dependencies
        except OSError:
            pass
        for name, text in files.items():
            p = os.path.join(hdir, name)
            try:
                with open(p, encoding="utf-8") as fh:
                    same = fh.read() == text
            except OSError:
                same = False
            if not same:
                with open(p, "w", encoding="utf-8") as fh:
                    fh.write(text)
        env = dict(os.environ, CARGO_TARGET_DIR=os.path.join(hdir, "target"), CARGO_TERM_COLOR="never")
        # In the crate's folder, whose rust-toolchain.toml and .cargo/config.toml then count as in its own builds.
        r = subprocess.run([cargo(), "build", "--release", "--quiet", "--message-format=json-render-diagnostics",
                            "--manifest-path", os.path.join(hdir, "Cargo.toml")], cwd=crate_root, env=env,
                           capture_output=True, text=True, errors="replace", timeout=1800)
        if r.returncode != 0:
            raise bfa_host.RunnerError("building BFA's runner for the crate failed:\n" + r.stderr[-4000:])
        built = [json.loads(line).get("executable") for line in r.stdout.splitlines() if line.startswith("{")]
        return next(exe for exe in reversed(built) if exe)

    # -- kernels
    def load_corpus(self, id, contract, cases, **kw):
        self._want(contract["function"])
        return super().load_corpus(id, contract, cases, **kw)

    def load_cases(self, id, cases, **kw):
        self.raw_cases[id] = [[bfa_host.to_runner(a) for a in c] for c in cases]
        return super().load_cases(id, cases, **kw)

    def drop_corpus(self, id, **kw):
        self.raw_cases.pop(id, None)
        if self.variant_runner is not None:
            self.variant_runner.forget(("cases", id), "drop", {"id": id})
        return super().drop_corpus(id, **kw)

    def run_cases(self, function, id, impl=None, timeout_ms=2000, start=0, count=None, stop_on_timeout=False, **kw):
        impl = impl or {"kind": "current"}
        if impl.get("kind") != "source":
            self._want(function)
            return super().run_cases(function, id, impl, timeout_ms, start, count, stop_on_timeout, **kw)
        var = self.variants.get(impl.get("source"))
        if var is None:
            raise ValueError("only the mutants plant() returned can run as source variants")
        runner, key = var
        if ("cases", id) not in runner.state:
            runner.remember(("cases", id), "load_cases", {"id": id, "cases": self.raw_cases[id]})
        n = self.case_len[id] if count is None else min(self.case_len[id], start + count)
        params = {"id": id, "function": key, "impl": {"kind": "current"}, "start": start, "end": n}
        items, _ = runner.stream("run_cases", params, n, timeout_ms, stop_on_timeout=stop_on_timeout)
        return {"outcomes": [bfa_host.outcome_from_runner(o) for o in items], "native": None}

    # -- planted bugs
    def _mutant_py(self, text, function):
        c, mf, it, inline, _ = self._project().find(function)
        toks = front.tokenize(text)
        items, _ = front.parse_items(toks)
        fns = [x for x in items if x["kind"] == "fn"]
        if len(fns) != 1:
            raise front.Unsupported("not one function")
        py = front.translate(toks, fns[0], self._consts(c, mf, inline), bfa_host.split_lines(text))[0]
        return py

    def plant(self, function, count=3, seed=0, **_):
        c = self.contracts.get(function) or self.inspect(function)
        a = c["adapter"]
        name = a["qualname"]
        cands = bfa_mutate.plant(c["source"], bfa_mutate.RUST, count * 4, seed, first_line=a["line"])
        ok = []
        for m in cands:
            try:
                py = self._mutant_py(m["source"], function)
            except (front.Unsupported, ValueError, KeyError, IndexError):
                continue
            if py != a["py"]:
                ok.append(m)
        ok = ok[:count * 2]
        if self.variant_runner is not None:
            self.variant_runner.kill()
            self.variant_runner = None
        self.variants = {}
        for _ in range(4):
            if not ok:
                break
            vroot = os.path.join(self.state_dir, "rust", "variant-" + hashlib.sha1(self.root.encode()).hexdigest()[:12])
            croot = os.path.join(vroot, "crate")
            if os.path.isdir(croot):
                shutil.rmtree(croot)
            copy_crate(self.root, croot, self.state_dir)
            path = os.path.join(croot, a["file"])
            with open(path, encoding="utf-8") as fh:
                lines = fh.read().split("\n")
            insert, ranges, at = [], [], a["end_line"] + 1
            for k, m in enumerate(ok):
                text, n = re.subn(r"\bfn\s+" + re.escape(name) + r"\b", f"fn __bfa_mut_{k}", m["source"], count=1)
                body = ["#[allow(warnings, missing_docs)] #[doc(hidden)]"] + text.rstrip("\n").split("\n")
                ranges.append((at, at + len(body) - 1))
                at += len(body)
                insert += body
            lines[a["end_line"]:a["end_line"]] = insert
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("\n".join(lines))
            entries = self._signature_entries(Project(croot), lambda fid, _: fid == function)
            if not entries:
                return {"mutants": []}
            base = entries[0]
            for k in range(len(ok)):
                entries.append(dict(base, key=f"{function}#mut{k}",
                                    path=base["path"].rsplit("::", 1)[0] + f"::__bfa_mut_{k}"))
            runner = HarnessRunner(self, croot, lambda e=entries: e, "variant")
            try:
                runner.ensure()
            except bfa_host.RunnerError as e:
                bad = set()
                for m in re.finditer(r"-->\s*(\S+?):(\d+):\d+", str(e)):
                    # rustc names a path dependency's files by absolute (possibly resolved) path
                    hit = os.path.normpath(m.group(1)).replace(os.sep, "/")
                    if hit == a["file"] or hit.endswith("/" + a["file"]):
                        ln = int(m.group(2))
                        bad |= {k for k, (lo, hi) in enumerate(ranges) if lo <= ln <= hi}
                if not bad:
                    return {"mutants": []}
                ok = [m for k, m in enumerate(ok) if k not in bad]
                continue
            self.variant_runner = runner
            for k, m in enumerate(ok):
                self.variants[m["source"]] = (runner, f"{function}#mut{k}")
            return {"mutants": ok[:count]}
        return {"mutants": []}

    # -- workloads: profile and capture run an instrumented copy of the crate
    def _guarded(self, c):
        """Of a crate's files, [(row of the profile, file, where its body begins)] of the functions that take any time:
        methods and generic ones too."""
        own = {(mf.rel, it["line"], it["name"]): (fid, reachable)
               for fid, (_, mf, it, _, reachable) in (self.project.fns if self.project else {}).items()}
        for rel in dict.fromkeys(mf.rel for mf in c.files):
            try:
                t = self._text(rel)
            except (OSError, ValueError):
                continue
            # What a macro is given is not always code of this crate.
            macros = [(k + 1, t.mate[k + 1]) for k in range(1, len(t.toks) - 1) if t.text(k) == "!" and t.is_word(k - 1)
                      and k + 1 in t.mate]
            macros += [(k + 3, t.mate[k + 3]) for k in range(len(t.toks) - 3) if t.text(k) == "macro_rules" and k + 3 in t.mate]
            for f in t.functions:
                a, b = f.body
                before = {t.text(k) for k in range(f.first, next((k for k in range(f.first, a) if t.text(k) == "fn"), a))}
                if t.text(a) != "{" or t.text(a + 1) == "#" or {"const", "async"} & before \
                        or any(x < a < y for x, y in macros):
                    continue
                name = bfa_edits.last_name(f.name)
                if name != "main" and bfa_edits.trivial(t.code(a, b)):
                    continue
                fid, reachable = own.get((rel, t.name_line(f), name)) or (self.edit_id(rel, t, f), False)
                yield {"function": fid, "file": rel, "name": name, "line": t.name_line(f), "portable": reachable}, rel, t.toks[a].end

    def _wrapped(self, functions):
        """({file: its text with a function around each of those named that records its arguments}, their ids)"""
        ids, edits = [], {}
        for fid in functions:
            c, mf, it, _, _ = self.project.fns.get(fid) or (None,) * 5
            if c is None or c.error or it["generics"] or it["quals"] or it["body"] is None or it["name"] == "main":
                continue
            if any(x.replace(" ", "").startswith(("no_mangle", "export_name", "target_feature", "track_caller"))
                   for x in it["attrs"]):
                continue
            try:
                params, ret = front.signature(mf.toks, it)
            except front.Unsupported:
                continue
            k = len(ids)
            ids.append(fid)
            toks = mf.toks
            a, b = it["params"]
            texts, start, depth = [], a, 0
            for j in range(a, b + 1):
                t = toks[j]
                if j == b or (t.kind == "punct" and t.text == "," and depth == 0):
                    if j > start:
                        seg = mf.text[toks[start].pos:toks[j - 1].end]
                        texts.append(seg.split(":", 1)[1].strip())
                    start = j + 1
                elif t.kind == "punct" and t.text in "([{<":
                    depth += 1
                elif t.kind == "punct" and t.text in ")]}>":
                    depth -= 1
            ret_text = mf.text[toks[it["ret"][0]].pos:toks[it["ret"][1] - 1].end] if it["ret"] else ""
            vis = (it["vis"] + " ") if it["vis"] else ""
            name = it["name"]
            w = harness.wrapper(k, name, vis, texts, ret_text,
                                [(n, t if isinstance(t, str) else list(t)) for n, t, _ in params])
            name_tok = next(t for t in toks[it["first_tok"]:it["params"][0]] if t.kind == "ident" and t.text == name)
            ed = edits.setdefault(mf.rel, (mf.raw, []))[1]
            ed.append((toks[it["first_tok"]].pos, toks[it["first_tok"]].pos, w))
            ed.append((name_tok.pos, name_tok.end, f"__bfa_inner_{name}"))
        out = {}
        for rel, (text, ed) in edits.items():
            for s, e, rep in sorted(ed, key=lambda x: (x[0], x[1]), reverse=True):
                text = text[:s] + rep + text[e:]
            out[rel] = text
        return out, ids

    def _probe(self, run, build=None, functions=None, without=()):
        """A copy of the project, built, that measures all functions but those `without` (their places among all), or
        records the arguments of `functions`."""
        try:
            project = self._project()
            crates = [c for c in project.crates if not c.error]
            crates += [] if functions else [c for c in project.crates if c.error and c.lib_path] + project.programs
        except ValueError:
            # Programs that rustc builds: the commands name the files that their crates begin with.
            roots = [os.path.normpath(x) for x in [*(build or []), *(run or [])]
                     if x.endswith(".rs") and os.path.isfile(os.path.join(self.root, x))]
            if functions or not roots:
                raise
            project = self.project = None
            crates = [Crate(self.root, None, {"name": x}, {}, {"name": "", "edition": "", "kind": ["bin"],
                                                              "src_path": os.path.join(self.root, x)}) for x in roots]
        pdir = os.path.join(self.state_dir, "rust", "probe-" + hashlib.sha1(self.root.encode()).hexdigest()[:12])
        croot = os.path.join(pdir, "crate")
        if os.path.isdir(croot):
            shutil.rmtree(croot)
        copy_crate(self.root, croot, self.state_dir)
        if functions:
            texts, rows = self._wrapped(functions)
        else:
            texts, rows, begins = {}, [], {}
            for c in crates:
                for row, rel, at in self._guarded(c):
                    if at not in begins.setdefault(rel, {}):
                        begins[rel][at] = len(rows)
                        rows.append(row)
            for rel, at in begins.items():
                text = self._text(rel).src
                for k in sorted(at, reverse=True):
                    if at[k] not in without:
                        text = text[:k] + f" let _bfa_guard = crate::__bfa_probe::enter({at[k]});" + text[k:]
                texts[rel] = text
        if not rows:
            raise ValueError(project.error if project and project.error else "no function of the project can be instrumented")
        for rel, text in texts.items():
            with open(os.path.join(croot, rel), "w", encoding="utf-8", newline="") as fh:
                fh.write(text)
        module = harness.probe_module(rows if functions else [""] * len(rows))
        if not project:         # where the crate forbids unsafe code, nothing may be allowed again
            module = module.replace("#![allow(warnings)]\n", "", 1)
        probe = os.path.join(croot, PROBE)
        os.makedirs(os.path.join(probe, "src"))
        with open(os.path.join(probe, "Cargo.toml"), "w", encoding="utf-8") as fh:
            fh.write(f"[package]\nname = \"{PROBE}\"\nversion = \"0.0.0\"\nedition = \"2021\"\npublish = false\n")
        with open(os.path.join(probe, "src", "lib.rs"), "w", encoding="utf-8") as fh:
            fh.write(module)
        for manifest in dict.fromkeys(c.manifest for c in crates if project):
            with open(os.path.join(croot, manifest), "a", encoding="utf-8") as fh:
                fh.write(f"\n[dependencies.{PROBE}]\npath = {harness.toml_value(probe)}\n")
        for root in dict.fromkeys(c.lib_path for c in crates):
            with open(os.path.join(croot, root), "a", encoding="utf-8") as fh:
                fh.write("\n// BFA's profiler (in a copy of the project made for profiling).\n" + (
                    f"extern crate {PROBE.replace('-', '_')} as __bfa_probe;\n" if project else
                    f"mod __bfa_probe {{\n{module}}}\n"))
        argv = list(run or [])
        if not argv:
            raise ValueError("no workload command")
        # No lint of the project is about the guards.
        rustc = os.path.join(pdir, "rustc.sh")
        with open(rustc, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\nexec " + shlex.quote(os.environ.get("RUSTC_WORKSPACE_WRAPPER") or "env")
                     + ' "$@" --cap-lints=warn\n')
        os.chmod(rustc, 0o755)
        env = dict(os.environ, CARGO_TARGET_DIR=os.path.join(pdir, "target"), CARGO_TERM_COLOR="never",
                   RUSTC_WORKSPACE_WRAPPER=rustc)

        def unlocked(argv):
            """The copy has one crate more than its lock file."""
            cut = argv.index("--") if "--" in argv else len(argv)
            return [x for x in argv[:cut] if x not in ("--locked", "--frozen")] + argv[cut:]
        build = list(build or [])
        if os.path.basename(argv[0]) == "cargo" and "run" in argv:
            argv = unlocked(argv)
            build = argv[:argv.index("--") if "--" in argv else len(argv)]
            build[build.index("run")] = "build"
        elif build:
            # Its products go where the workload's command looks for them, and are kept for the next time.
            made = os.path.normpath(os.path.join(croot, os.environ.get("CARGO_TARGET_DIR") or "target"))
            env["CARGO_TARGET_DIR"] = made
            if made.startswith(croot + os.sep) and not os.path.lexists(made):
                os.makedirs(os.path.join(pdir, "target"), exist_ok=True)
                os.makedirs(os.path.dirname(made), exist_ok=True)
                os.symlink(os.path.join(pdir, "target"), made)
            build = unlocked(build)
            if os.path.basename(build[0]) == "rustc":
                build.append("--cap-lints=warn")
        if build:
            if os.path.basename(build[0]) == "cargo":
                build[0] = cargo()
            r = subprocess.run(build, cwd=croot, env=env, capture_output=True, text=True, errors="replace", timeout=3600)
            if r.returncode != 0:
                raise ValueError("building the instrumented copy failed:\n" + r.stderr[-3000:])
        return croot, env, argv, rows

    def _run_probe(self, croot, env, argv):
        t0 = time.monotonic()
        r = subprocess.run(argv, cwd=croot, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, errors="replace",
                           timeout=3600)
        wall = time.monotonic() - t0
        if r.returncode != 0:
            raise ValueError(f"the workload failed ({r.returncode}):\n" + (r.stderr or "")[-3000:])
        return wall

    def profile(self, run=None, build=None, **_):
        rows = []

        def measure(without):
            croot, env, argv, rows[:] = self._probe(run, build, without=without)
            fd, out = tempfile.mkstemp(prefix="bfa-prof-", suffix=".json")
            os.close(fd)
            try:
                env["BFA_PROFILE_OUT"] = out
                wall = self._run_probe(croot, env, argv)
                with open(out, encoding="utf-8") as fh:
                    runs = [json.loads(line) for line in fh]
            finally:
                os.unlink(out)
            if not runs:
                raise ValueError("the instrumented program wrote no profile: the workload must run what its own command or "
                                 "`[checks] build` builds, and end with a return from main or std::process::exit")
            seen = {}
            for k in range(len(rows)):
                calls, self_ns, total_ns = (sum(x["functions"][k][key] for x in runs) for key in ("calls", "self_ns", "total_ns"))
                if calls:
                    seen[k] = {"calls": calls, "self": self_ns / 1e9, "total": total_ns / 1e9, "callers": {}}
            for k, up, n in (pair for x in runs for pair in x["pairs"]):
                by, up = seen[k]["callers"], up - 1 if up else None
                by[up] = by.get(up, 0) + n
            wall = max(wall - sum(x["lost_ns"] for x in runs) / 1e9, 1e-9)      # without what the measuring took
            return {"wall_s": wall, "profiled_s": wall, "timer_s": max(x["timer_ns"] for x in runs) / 1e9,
                    "call_s": max(x["call_ns"] for x in runs) / 1e9, "functions": seen}
        return bfa_profile.profile(measure, lambda k: rows[k])

    def capture(self, functions, run=None, limit=160, max_elems=1 << 16, seed=0, build=None, **_):
        samples = {f: [] for f in functions}
        calls = {f: 0 for f in functions}
        skipped = {f: 0 for f in functions}
        distinct = {f: 0 for f in functions}
        self._project()
        if not self._wrapped(functions)[1]:
            return {"samples": samples, "calls": calls, "skipped": skipped, "distinct": distinct}
        croot, env, argv, _ids = self._probe(run, build, functions)
        fd, out = tempfile.mkstemp(prefix="bfa-capture-", suffix=".json")
        os.close(fd)
        try:
            env.update(BFA_CAPTURE_OUT=out, BFA_CAPTURE_IDS="\n".join(functions), BFA_CAPTURE_LIMIT=str(limit),
                       BFA_CAPTURE_MAX=str(max_elems), BFA_CAPTURE_SEED=str(seed))
            self._run_probe(croot, env, argv)
            with open(out, encoding="utf-8") as fh:
                data = json.load(fh) if os.path.getsize(out) else {"functions": []}
        finally:
            os.unlink(out)
        for f in data.get("functions", []):
            fid = f["function"]
            samples[fid] = [[bfa_host.from_runner(x) for x in case] for case in f["samples"]]
            calls[fid], skipped[fid], distinct[fid] = f["calls"], f["skipped"], f["distinct"]
        return {"samples": samples, "calls": calls, "skipped": skipped, "distinct": distinct}

    # -- port
    def port_files(self, **_):
        with open(os.path.join(HERE, "port", "bfa_native.rs"), encoding="utf-8") as fh:
            runtime = fh.read()
        return {"files": {"bfa_native.rs": runtime}, "hook": runtime_block("../"), "build": "bfa_native.rs"}

    def port_hook(self, text, hook=None, contract=None, file=None, target=None, **_):
        """The function's block after its opening line, and the runtime
        module's declaration at the end of the file (once)."""
        a = contract["adapter"]
        function = contract["function"]
        rel = os.path.relpath(".", os.path.dirname(file or ".") or ".").replace(os.sep, "/")
        up = "" if rel == "." else rel + "/"
        marker = f"--- bfa:native {function} "
        text = bfa_host.drop_hooks(text, lambda b: marker in b)
        toks = front.tokenize(text)
        items, _ = front.parse_items(toks)
        for name in a.get("inline") or []:
            mod = next((x for x in items if x["kind"] == "mod" and x["name"] == name and x["inline"]), None)
            if mod is None:
                raise ValueError(f"module {name} not found in {file}")
            items, _ = front.parse_items(toks, *mod["inline"])
        it = next((x for x in items if x["kind"] == "fn" and x["name"] == a["qualname"] and x["body"]), None)
        if it is None:
            raise ValueError(f"{function} not found in {file}")
        lines = bfa_host.split_lines(text, keepends=True)
        open_line = toks[it["body"][0]].line
        block = function_block(contract, up, target, os.path.basename(file or a["file"]), open_line - it["line"] + 1)
        function = "".join(lines[it["line"] - 1:open_line] + [block] + lines[open_line:it["end_line"]])
        lines[open_line:open_line] = [block]
        out = "".join(lines)
        if RUNTIME_BEGIN not in out:
            if out and not out.endswith("\n"):
                out += "\n"
            out += "\n" + runtime_block(up)
        return {"text": out, "function": function.replace("\r\n", "\n").rstrip("\n") + "\n"}


def copy_crate(src, dst, state_dir=None):
    """A copy of the crate without build products, VCS data and BFA's state."""
    skip = {os.path.realpath(x) for x in (dst, state_dir) if x}

    def ignore(d, names):
        return [n for n in names if n in COPY_SKIP or os.path.realpath(os.path.join(d, n)) in skip]
    shutil.copytree(src, dst, ignore=ignore, symlinks=True)


def runtime_block(up):
    return (
        f"// {RUNTIME_BEGIN} (generated by BlazinglyFastAnything; delete this block, the bfa:native blocks in "
        "functions and bfa_native/ to remove the port) ---\n"
        "/// BlazinglyFastAnything's native kernels: CPU checks and status (generated).\n"
        "#[doc(hidden)]\n"
        f"#[allow({ALLOW})]\n"
        "#[rustfmt::skip]\n"
        f"#[path = \"{up}bfa_native/bfa_native.rs\"]\n"
        "pub mod bfa_native;\n"
        "// --- end bfa:native ---\n")


OUT_TYPE = {"f64": "f64", "i64": "i64", "i32": "i32", "usize": "i64", "bool": "u8"}


def function_block(contract, up, target, base, above):
    """The block for a function of the file `base`, its first line `above` lines below the function's.

    `.ifndef`, `.weak` and `<symbol>_needs`: the program may hold another version of this crate with the same
    kernel, as one assembly (link-time optimization) or as two; the one that is kept says what CPU it needs."""
    a = contract["adapter"]
    info = a["rust"]
    function = contract["function"]
    sym = contract["symbol"]
    ext = "_" + sym
    arch, osname = target["arch"], target["os"]
    pre = "_" if osname == "macos" else ""
    needs = f"{pre}{sym}_needs"
    linkage = f".globl {needs}\\n.weak_definition {needs}" if pre else f".weak {needs}"
    opts = "options(att_syntax, raw)" if arch == "x86_64" else "options(raw)"
    ext_kw = "unsafe extern \"C\"" if a.get("edition") == "2024" else "extern \"C\""
    params = info["rust_params"]
    decl, call = [], []
    for name, t in params:
        if isinstance(t, str):
            decl.append(f"{name}: {t}")
            call.append(name)
        else:
            _, elem, mut = t
            decl += [f"{name}: *{'mut' if mut else 'const'} {elem}", f"{name}_len: usize"]
            call += [f"{name}.{'as_mut_ptr' if mut else 'as_ptr'}()", f"{name}.len()"]
    ret = info["rust_ret"]
    out_ty = OUT_TYPE.get(ret)
    if out_ty:
        decl.append(f"out: *mut {out_ty}")
        call.append("&mut bfa_out")
    guards = ""
    for name, (cty, v) in sorted(info["const_types"].items()):
        if cty == "f64":
            bits = struct.unpack("<Q", struct.pack("<d", float.fromhex(v)))[0]
            guards += f" && {name}.to_bits() == 0x{bits:016x}"
        elif cty == "bool":
            guards += f" && {name} == {'true' if v else 'false'}"
        else:
            lo = front.INTS[cty][0]
            guards += f" && {name} == {cty + '::MIN' if v == lo and lo < 0 else v}"
    ind = "    "
    runtime = f"crate::{a['file_module'] + '::' if a['file_module'] else ''}bfa_native"
    body = [
        f"{ind}// --- bfa:native {function} (generated by BlazinglyFastAnything: runs the verified native kernel; "
        "an edited function runs its own code until it is ported again; delete this block to run only the Rust code "
        "below) ---",
        f"{ind}#[cfg(all(target_arch = \"{arch}\", target_os = \"{osname}\"))]",
        f"{ind}#[allow({ALLOW})]",
        f"{ind}#[rustfmt::skip]",
        f"{ind}let _: () = {{",
        f"{ind}    mod bfa_kernel {{",
        f"{ind}        ::std::arch::global_asm!(",
        f"{ind}            \".ifndef {pre}{sym}\",",
        f"{ind}            include_str!(\"{up}bfa_native/kernels/{sym}/kernel.s\"),",
        f"{ind}            include_str!(\"{up}bfa_native/kernels/{sym}/glue.s\"),",
        f"{ind}            \".text\\n{linkage}\\n{needs}: .asciz \\\"{' '.join(target['features'])}\\\"\\n.endif\",",
        f"{ind}            {opts});",
        f"{ind}    }}",
        f"{ind}    {ext_kw} {{",
        f"{ind}        fn {ext}_call({', '.join(decl)}) -> u32;",
        f"{ind}        fn {ext}_stats(out: *mut u64);",
        f"{ind}        static {sym}_needs: u8;",
        f"{ind}    }}",
        f"{ind}    static BFA_STATE: ::std::sync::atomic::AtomicU8 = ::std::sync::atomic::AtomicU8::new(0);",
        f"{ind}    const BFA_UNEDITED: bool = {runtime}::unedited(include_str!({json.dumps(base)}), line!(),",
        f"{ind}        include_str!(\"{up}bfa_native/kernels/{sym}/function.txt\"), @above@);",
        f"{ind}    if {runtime}::ready(\"{function}\", &BFA_STATE, {ext}_stats, unsafe {{ &{sym}_needs }}, "
        f"BFA_UNEDITED){guards} {{",
    ]
    k = next(i for i, x in enumerate(body) if "line!()" in x)
    body[k + 1] = body[k + 1].replace("@above@", str(above + k))
    if out_ty:
        body.append(f"{ind}        let mut bfa_out: {out_ty} = 0{'.0' if out_ty == 'f64' else ''};")
        ok = " && bfa_out >= 0" if ret == "usize" else ""
        value = {"usize": "bfa_out as usize", "bool": "bfa_out != 0"}.get(ret, "bfa_out")
        body.append(f"{ind}        if unsafe {{ {ext}_call({', '.join(call)}) }} == 0{ok} {{")
        body.append(f"{ind}            return {value};")
    else:
        body.append(f"{ind}        if unsafe {{ {ext}_call({', '.join(call)}) }} == 0 {{")
        body.append(f"{ind}            return;")
    body += [f"{ind}        }}", f"{ind}    }}", f"{ind}}};", f"{ind}// --- end bfa:native ---"]
    return "\n".join(body) + "\n"


if __name__ == "__main__":
    bfa_host.serve(RustAdapter())
