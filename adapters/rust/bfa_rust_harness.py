"""Rust programs BFA's Rust adapter generates and builds with cargo: test
scaffolding, never part of a port.

* The runner (`harness`): a binary crate that depends on the user's crates by
  path and speaks the runner protocol (bfa_host.Runner) on the two file
  descriptors in BFA_RUNNER_FDS. It calls the crates' functions as Rust code
  (the reference), or a lab build of a kernel and its glue through
  dlopen/dlsym, the way a port's hook does: the kernel's result when it
  returns BFA_OK, the Rust function otherwise.
* The probe (`probe_module`, `wrapper`): instrumentation added to a copy of
  the project to profile a workload and capture the arguments of real calls.

Values on the wire are the runner encoding of bfa_host: integers as JSON
numbers (or {"i": "decimal"}), floats {"f": "16 hex digits"}, bytes
{"b": "hex"}, lists as arrays.
"""

import json
import os

# A parameter's Rust type, as the front-end reports it: "f64" | "i64" | "i32"
# | "bool" | ["slice", elem, mutable]; a return type adds "usize" and "unit".
VARIANT = {"f64": "FS", "i64": "IS", "i32": "I32S", "u8": "U8S"}
CTYPE = {"f64": "f64", "i64": "i64", "i32": "i32", "u8": "u8", "bool": "bool"}


def contract_type(t):
    if isinstance(t, str):
        return t
    return ("mut_slice" if t[2] else "slice") + f"<{t[1]}>"


def _bind(params):
    """Rust lines taking each argument out of `a: &mut [V]`."""
    out = ["    let mut it = a.iter_mut();"]
    for k, (_, t) in enumerate(params):
        if isinstance(t, str):
            var = {"f64": "F", "i64": "I", "i32": "I32", "bool": "B"}[t]
            out.append(f"    let p{k}: {CTYPE[t]} = match it.next() {{ Some(V::{var}(x)) => *x, _ => panic!(\"bfa: argument {k + 1}\") }};")
        else:
            var = VARIANT[t[1]]
            if t[2]:
                out.append(f"    let p{k}: &mut [{t[1]}] = match it.next() {{ Some(V::{var}(v)) => &mut v[..], "
                           f"_ => panic!(\"bfa: argument {k + 1}\") }};")
            else:
                out.append(f"    let p{k}: &Vec<{t[1]}> = match it.next() {{ Some(V::{var}(v)) => &*v, "
                           f"_ => panic!(\"bfa: argument {k + 1}\") }};")
    return out


def _enc_ret(ret, r):
    return {"f64": f"enc_f({r})", "i64": f"enc_i({r} as i128)", "i32": f"enc_i({r} as i128)",
            "usize": f"enc_i({r} as i128)", "bool": f"J::Bool({r})", "unit": "J::Null"}[ret]


def _args(params):
    return ", ".join(f"p{k}" for k in range(len(params)))


def _ffi(params, ret):
    """The glue's signature and the arguments passing p0.. to it."""
    tys, args = [], []
    for k, (_, t) in enumerate(params):
        if isinstance(t, str):
            tys.append(CTYPE[t])
            args.append(f"p{k}")
        else:
            tys += [f"*{'mut' if t[2] else 'const'} {t[1]}", "usize"]
            args += [f"p{k}.{'as_mut_ptr' if t[2] else 'as_ptr'}()", f"p{k}.len()"]
    out_ty = {"f64": "f64", "i64": "i64", "i32": "i32", "usize": "i64", "bool": "u8"}.get(ret)
    if out_ty:
        tys.append(f"*mut {out_ty}")
        args.append("&mut out")
    return tys, args, out_ty


def entry_code(k, e):
    """ref_k and nat_k for one function: e = {key, path, params, ret}."""
    params, ret, path = e["params"], e["ret"], e["path"]
    lines = [f"// {e['key']}", f"fn ref_{k}(a: &mut [V]) -> J {{"]
    lines += _bind(params)
    lines.append(f"    let r = black_box({path}({_args(params)}));")
    lines.append(f"    {_enc_ret(ret, 'r')}")
    lines.append("}")
    tys, args, out_ty = _ffi(params, ret)
    lines.append(f"fn nat_{k}(a: &mut [V], f: *mut c_void) -> (J, bool) {{")
    lines += _bind(params)
    lines.append(f"    let cf: unsafe extern \"C\" fn({', '.join(tys)}) -> u32 = unsafe {{ std::mem::transmute(f) }};")
    if out_ty:
        lines.append(f"    let mut out: {out_ty} = Default::default();")
    lines.append(f"    let st = unsafe {{ cf({', '.join(args)}) }};")
    ok = {"usize": "st == 0 && out >= 0", "bool": "st == 0"}.get(ret, "st == 0")
    native = {"usize": "out as usize", "bool": "out != 0"}.get(ret, "out")
    if out_ty:
        lines.append(f"    if {ok} {{ let r = {native}; return ({_enc_ret(ret, 'r')}, false); }}")
    else:
        lines.append("    if st == 0 { return (J::Null, false); }")
    lines.append(f"    let r = black_box({path}({_args(params)}));")
    lines.append(f"    ({_enc_ret(ret, 'r')}, true)")
    lines.append("}")
    return "\n".join(lines)


def harness_source(entries, status_paths):
    """main.rs of the runner. entries: [{key, path, params, ret}];
    status_paths: Rust paths of the crates' `bfa_native` modules."""
    parts = [RUNNER_RS]
    parts.append("const KEYS: &[&str] = &[" + ", ".join(json.dumps(e["key"]) for e in entries) + "];")
    parts.append("const TYPES: &[&[&str]] = &[" + ", ".join(
        "&[" + ", ".join(json.dumps(contract_type(t)) for _, t in e["params"]) + "]" for e in entries) + "];")
    for k, e in enumerate(entries):
        parts.append(entry_code(k, e))
    parts.append("fn run_ref(e: usize, a: &mut [V]) -> J {\n    match e {\n" + "".join(
        f"        {k} => ref_{k}(a),\n" for k in range(len(entries))) + "        _ => panic!(\"bfa: no such function\"),\n    }\n}")
    parts.append("fn run_nat(e: usize, a: &mut [V], f: *mut c_void) -> (J, bool) {\n    match e {\n" + "".join(
        f"        {k} => nat_{k}(a, f),\n" for k in range(len(entries)))
        + "        _ => panic!(\"bfa: no such function\"),\n    }\n}")
    body = "".join(f"    v.extend({p}::status());\n" for p in status_paths)
    parts.append("fn native_kernels() -> Option<Vec<(String, String, u64, u64)>> {\n"
                 + ("    let mut v = Vec::new();\n" + body + "    Some(v)\n" if status_paths else "    None\n") + "}")
    return "\n\n".join(parts) + "\n"


def toml_value(v):
    if isinstance(v, dict):
        return "{ " + ", ".join(f"{toml_value(k)} = {toml_value(x)}" for k, x in v.items()) + " }"
    if isinstance(v, list):
        return "[" + ", ".join(map(toml_value, v)) + "]"
    return json.dumps(v, ensure_ascii=False)


def harness_manifest(crates, root, root_toml):
    """`crates`: the project's crates the runner calls, {name in the runner: (folder, package)}. `root_toml`: the
    manifest at the project's root. The parts of it that count only in the root of a build are taken over: patches,
    and what changes the code of a function in the release profile."""
    more = ""
    release = (root_toml.get("profile") or {}).get("release") or {}
    for k in ("opt-level", "codegen-units", "overflow-checks", "debug-assertions"):
        if k in release:
            more += f"{k} = {toml_value(release[k])}\n"
    if more:
        more = f"\n[profile.release]\n{more}"
    for source, patched in (root_toml.get("patch") or {}).items():
        more += f"\n[patch.{toml_value(source)}]\n"
        for name, dep in patched.items():
            if isinstance(dep, dict) and "path" in dep:
                dep = dict(dep, path=os.path.join(root, dep["path"]))
            more += f"{toml_value(name)} = {toml_value(dep)}\n"
    return (
        "# Generated by BlazinglyFastAnything: the runner for the crates below (test scaffolding).\n"
        "[package]\nname = \"bfa-harness\"\nversion = \"0.0.0\"\nedition = \"2021\"\npublish = false\n\n"
        "[[bin]]\nname = \"bfa-harness\"\npath = \"src/main.rs\"\n\n"
        "[dependencies]\n" + "".join(f"{alias} = {{ path = {toml_value(path)}, package = {toml_value(package)} }}\n"
                                      for alias, (path, package) in crates.items())
        + "\n[workspace]\n" + more)


RUNNER_RS = r'''// BFA runner for a Rust crate (generated by BlazinglyFastAnything; test scaffolding,
// never part of a port). Protocol: JSON lines on the descriptors in BFA_RUNNER_FDS.
#![allow(unused, clippy::all)]
use std::collections::HashMap;
use std::ffi::{c_void, CString};
use std::fs::File;
use std::hint::black_box;
use std::io::{BufRead, BufReader, Write};
use std::os::raw::{c_char, c_int};
use std::os::unix::io::FromRawFd;
use std::panic::{catch_unwind, AssertUnwindSafe};
use std::time::Instant;

#[derive(Clone, Debug)]
enum J {
    Null,
    Bool(bool),
    Num(String),
    Str(String),
    Arr(Vec<J>),
    Obj(Vec<(String, J)>),
}

impl J {
    fn get(&self, k: &str) -> Option<&J> {
        match self {
            J::Obj(v) => v.iter().find(|(a, _)| a == k).map(|(_, b)| b),
            _ => None,
        }
    }
    fn s(&self, k: &str) -> Result<String, String> {
        match self.get(k) {
            Some(J::Str(s)) => Ok(s.clone()),
            _ => Err(format!("missing string {}", k)),
        }
    }
    fn n(&self, k: &str) -> Option<i64> {
        match self.get(k) {
            Some(J::Num(s)) => s.parse::<f64>().ok().map(|x| x as i64),
            _ => None,
        }
    }
    fn obj(items: Vec<(&str, J)>) -> J {
        J::Obj(items.into_iter().map(|(k, v)| (k.to_string(), v)).collect())
    }
}

struct P<'a> {
    s: &'a [u8],
    i: usize,
}

impl<'a> P<'a> {
    fn ws(&mut self) {
        while self.i < self.s.len() && (self.s[self.i] as char).is_ascii_whitespace() {
            self.i += 1;
        }
    }
    fn peek(&mut self) -> Result<u8, String> {
        self.ws();
        self.s.get(self.i).cloned().ok_or_else(|| "truncated JSON".to_string())
    }
    fn value(&mut self) -> Result<J, String> {
        match self.peek()? {
            b'{' => {
                self.i += 1;
                let mut v = Vec::new();
                if self.peek()? == b'}' {
                    self.i += 1;
                    return Ok(J::Obj(v));
                }
                loop {
                    let k = self.string()?;
                    if self.peek()? != b':' {
                        return Err("bad JSON object".into());
                    }
                    self.i += 1;
                    let x = self.value()?;
                    v.push((k, x));
                    match self.peek()? {
                        b',' => self.i += 1,
                        b'}' => {
                            self.i += 1;
                            return Ok(J::Obj(v));
                        }
                        _ => return Err("bad JSON object".into()),
                    }
                }
            }
            b'[' => {
                self.i += 1;
                let mut v = Vec::new();
                if self.peek()? == b']' {
                    self.i += 1;
                    return Ok(J::Arr(v));
                }
                loop {
                    v.push(self.value()?);
                    match self.peek()? {
                        b',' => self.i += 1,
                        b']' => {
                            self.i += 1;
                            return Ok(J::Arr(v));
                        }
                        _ => return Err("bad JSON array".into()),
                    }
                }
            }
            b'"' => Ok(J::Str(self.string()?)),
            b't' => {
                self.i += 4;
                Ok(J::Bool(true))
            }
            b'f' => {
                self.i += 5;
                Ok(J::Bool(false))
            }
            b'n' => {
                self.i += 4;
                Ok(J::Null)
            }
            _ => {
                let st = self.i;
                while self.i < self.s.len() && b"+-.0123456789eE".contains(&self.s[self.i]) {
                    self.i += 1;
                }
                if st == self.i {
                    return Err("bad JSON value".into());
                }
                Ok(J::Num(String::from_utf8_lossy(&self.s[st..self.i]).into_owned()))
            }
        }
    }
    fn string(&mut self) -> Result<String, String> {
        if self.peek()? != b'"' {
            return Err("expected a JSON string".into());
        }
        self.i += 1;
        let mut out: Vec<u8> = Vec::new();
        loop {
            let c = *self.s.get(self.i).ok_or("truncated string")?;
            self.i += 1;
            match c {
                b'"' => return Ok(String::from_utf8_lossy(&out).into_owned()),
                b'\\' => {
                    let e = *self.s.get(self.i).ok_or("truncated string")?;
                    self.i += 1;
                    match e {
                        b'n' => out.push(b'\n'),
                        b't' => out.push(b'\t'),
                        b'r' => out.push(b'\r'),
                        b'b' => out.push(8),
                        b'f' => out.push(12),
                        b'u' => {
                            let h = std::str::from_utf8(self.s.get(self.i..self.i + 4).ok_or("bad escape")?)
                                .map_err(|_| "bad escape")?;
                            self.i += 4;
                            let mut cp = u32::from_str_radix(h, 16).map_err(|_| "bad escape")?;
                            if (0xD800..0xDC00).contains(&cp) && self.s.get(self.i) == Some(&b'\\') {
                                let h2 = std::str::from_utf8(self.s.get(self.i + 2..self.i + 6).ok_or("bad escape")?)
                                    .map_err(|_| "bad escape")?;
                                let lo = u32::from_str_radix(h2, 16).map_err(|_| "bad escape")?;
                                self.i += 6;
                                cp = 0x10000 + ((cp - 0xD800) << 10) + (lo - 0xDC00);
                            }
                            let ch = std::char::from_u32(cp).unwrap_or('\u{fffd}');
                            let mut b = [0u8; 4];
                            out.extend_from_slice(ch.encode_utf8(&mut b).as_bytes());
                        }
                        x => out.push(x),
                    }
                }
                x => out.push(x),
            }
        }
    }
}

fn parse(s: &str) -> Result<J, String> {
    P { s: s.as_bytes(), i: 0 }.value()
}

fn dump(j: &J, o: &mut String) {
    match j {
        J::Null => o.push_str("null"),
        J::Bool(b) => o.push_str(if *b { "true" } else { "false" }),
        J::Num(s) => o.push_str(s),
        J::Str(s) => {
            o.push('"');
            for ch in s.chars() {
                match ch {
                    '"' => o.push_str("\\\""),
                    '\\' => o.push_str("\\\\"),
                    '\n' => o.push_str("\\n"),
                    '\r' => o.push_str("\\r"),
                    '\t' => o.push_str("\\t"),
                    c if (c as u32) < 0x20 => o.push_str(&format!("\\u{:04x}", c as u32)),
                    c => o.push(c),
                }
            }
            o.push('"');
        }
        J::Arr(v) => {
            o.push('[');
            for (k, x) in v.iter().enumerate() {
                if k > 0 {
                    o.push(',');
                }
                dump(x, o);
            }
            o.push(']');
        }
        J::Obj(v) => {
            o.push('{');
            for (k, (a, x)) in v.iter().enumerate() {
                if k > 0 {
                    o.push(',');
                }
                dump(&J::Str(a.clone()), o);
                o.push(':');
                dump(x, o);
            }
            o.push('}');
        }
    }
}

// ------------------------------------------------------------------ values
#[derive(Clone, Debug)]
enum V {
    F(f64),
    I(i64),
    I32(i32),
    B(bool),
    FS(Vec<f64>),
    IS(Vec<i64>),
    I32S(Vec<i32>),
    U8S(Vec<u8>),
}

fn dec_i(j: &J) -> Result<i64, String> {
    match j {
        J::Num(s) => s.parse::<i64>().map_err(|_| format!("not an i64: {}", s)),
        J::Obj(_) => match j.get("i") {
            Some(J::Str(s)) => s.parse::<i64>().map_err(|_| format!("not an i64: {}", s)),
            _ => Err("not an integer".into()),
        },
        _ => Err("not an integer".into()),
    }
}

fn dec_f(j: &J) -> Result<f64, String> {
    match j {
        J::Obj(_) => match j.get("f") {
            Some(J::Str(h)) => u64::from_str_radix(h, 16).map(f64::from_bits).map_err(|_| "bad float".to_string()),
            _ => Err("not a float".into()),
        },
        J::Num(s) => s.parse::<f64>().map_err(|_| "bad float".to_string()),
        _ => Err("not a float".into()),
    }
}

fn hex(b: &[u8]) -> String {
    let mut s = String::with_capacity(b.len() * 2);
    for x in b {
        s.push_str(&format!("{:02x}", x));
    }
    s
}

fn dec(j: &J, ty: &str) -> Result<V, String> {
    let list = || match j {
        J::Arr(v) => Ok(v),
        _ => Err(format!("expected a list for {}", ty)),
    };
    Ok(match ty {
        "f64" => V::F(dec_f(j)?),
        "i64" => V::I(dec_i(j)?),
        "i32" => V::I32(i32::try_from(dec_i(j)?).map_err(|_| "i32 out of range")?),
        "bool" => match j {
            J::Bool(b) => V::B(*b),
            _ => return Err("not a bool".into()),
        },
        "slice<f64>" | "mut_slice<f64>" => V::FS(list()?.iter().map(dec_f).collect::<Result<_, _>>()?),
        "slice<i64>" | "mut_slice<i64>" => V::IS(list()?.iter().map(dec_i).collect::<Result<_, _>>()?),
        "slice<i32>" | "mut_slice<i32>" => V::I32S(
            list()?.iter().map(|x| dec_i(x).and_then(|v| i32::try_from(v).map_err(|_| "i32 out of range".to_string())))
                .collect::<Result<_, _>>()?,
        ),
        "slice<u8>" | "mut_slice<u8>" => match j {
            J::Obj(_) => match j.get("b").or_else(|| j.get("ba")) {
                Some(J::Str(h)) => V::U8S(
                    (0..h.len() / 2).map(|k| u8::from_str_radix(&h[2 * k..2 * k + 2], 16).map_err(|_| "bad hex".to_string()))
                        .collect::<Result<_, _>>()?,
                ),
                _ => return Err("not bytes".into()),
            },
            J::Str(s) => V::U8S(s.as_bytes().to_vec()),
            J::Arr(v) => V::U8S(
                v.iter().map(|x| dec_i(x).and_then(|v| u8::try_from(v).map_err(|_| "u8 out of range".to_string())))
                    .collect::<Result<_, _>>()?,
            ),
            _ => return Err("not bytes".into()),
        },
        _ => return Err(format!("unsupported type {}", ty)),
    })
}

fn enc_i(v: i128) -> J {
    if v.abs() <= (1i128 << 53) {
        J::Num(v.to_string())
    } else {
        J::obj(vec![("i", J::Str(v.to_string()))])
    }
}

fn enc_f(x: f64) -> J {
    J::obj(vec![("f", J::Str(format!("{:016x}", x.to_bits())))])
}

fn enc(v: &V) -> J {
    match v {
        V::F(x) => enc_f(*x),
        V::I(x) => enc_i(*x as i128),
        V::I32(x) => enc_i(*x as i128),
        V::B(b) => J::Bool(*b),
        V::FS(v) => J::Arr(v.iter().map(|x| enc_f(*x)).collect()),
        V::IS(v) => J::Arr(v.iter().map(|x| enc_i(*x as i128)).collect()),
        V::I32S(v) => J::Arr(v.iter().map(|x| enc_i(*x as i128)).collect()),
        V::U8S(v) => J::obj(vec![("b", J::Str(hex(v)))]),
    }
}

// ------------------------------------------------------------- natives
#[cfg_attr(target_os = "linux", link(name = "dl"))]
extern "C" {
    fn dlopen(path: *const c_char, flags: c_int) -> *mut c_void;
    fn dlsym(handle: *mut c_void, name: *const c_char) -> *mut c_void;
    fn dlerror() -> *const c_char;
}

#[cfg(target_os = "macos")]
const RTLD_LOCAL: c_int = 4;
#[cfg(not(target_os = "macos"))]
const RTLD_LOCAL: c_int = 0;
const RTLD_NOW: c_int = 2;

fn sym(h: *mut c_void, name: &str) -> Result<*mut c_void, String> {
    let c = CString::new(name).unwrap();
    let p = unsafe { dlsym(h, c.as_ptr()) };
    if p.is_null() {
        Err(format!("{} not found in the native library", name))
    } else {
        Ok(p)
    }
}

// ----------------------------------------------------------------- state
struct Corpus {
    entry: usize,
    cases: Vec<Vec<V>>,
    muts: Vec<usize>,
}

#[derive(Default)]
struct St {
    corpora: HashMap<String, Corpus>,
    cases: HashMap<String, Vec<Vec<J>>>,
    natives: HashMap<String, (*mut c_void, *mut c_void)>,
}

enum Impl {
    Ref,
    Native(*mut c_void, *mut c_void),
}

fn entry(name: &str) -> Result<usize, String> {
    KEYS.iter().position(|k| *k == name).ok_or_else(|| format!("{} is not in this runner", name))
}

impl St {
    fn imp(&mut self, p: &J) -> Result<Impl, String> {
        let imp = p.get("impl").cloned().unwrap_or(J::Null);
        let kind = imp.s("kind").unwrap_or_else(|_| "reference".into());
        match kind.as_str() {
            "reference" | "current" => Ok(Impl::Ref),
            "native" => {
                let lib = imp.s("lib")?;
                let ext = imp.s("ext")?;
                let key = format!("{}\u{0}{}", lib, ext);
                if let Some((c, s)) = self.natives.get(&key) {
                    return Ok(Impl::Native(*c, *s));
                }
                let path = CString::new(lib.clone()).map_err(|_| "bad path")?;
                let h = unsafe { dlopen(path.as_ptr(), RTLD_NOW | RTLD_LOCAL) };
                if h.is_null() {
                    let e = unsafe { dlerror() };
                    let msg = if e.is_null() {
                        String::new()
                    } else {
                        unsafe { std::ffi::CStr::from_ptr(e) }.to_string_lossy().into_owned()
                    };
                    return Err(format!("cannot load {}: {}", lib, msg));
                }
                let c = sym(h, &format!("{}_call", ext))?;
                let s = sym(h, &format!("{}_stats", ext))?;
                self.natives.insert(key, (c, s));
                Ok(Impl::Native(c, s))
            }
            other => Err(format!("unknown implementation {}", other)),
        }
    }
}

/// One call: (ret, error, fallback).
fn run_one(e: usize, imp: &Impl, args: &mut [V]) -> (J, J, bool) {
    let r = catch_unwind(AssertUnwindSafe(|| match imp {
        Impl::Ref => (run_ref(e, args), false),
        Impl::Native(f, _) => run_nat(e, args, *f),
    }));
    match r {
        Ok((ret, fb)) => (ret, J::Null, fb),
        Err(_) => (J::Null, J::Str("panic".into()), false),
    }
}

fn outcome(ret: J, err: J, fb: bool, muts: J) -> J {
    J::obj(vec![("ret", ret), ("mut", muts), ("error", err), ("fallback", J::Bool(fb))])
}

fn emit(out: &mut dyn Write, id: &J, key: &str, v: J) {
    let mut s = String::new();
    dump(&J::obj(vec![("id", id.clone()), (key, v)]), &mut s);
    s.push('\n');
    let _ = out.write_all(s.as_bytes());
    let _ = out.flush();
}

fn handle(st: &mut St, method: &str, p: &J, out: &mut dyn Write, id: &J) -> Result<J, String> {
    match method {
        "hello" => Ok(J::obj(vec![("runtime", J::Str("rust".into()))])),
        "load_corpus" => {
            let e = entry(&p.s("function")?)?;
            let types: Vec<String> = match p.get("types") {
                Some(J::Arr(v)) => v.iter().map(|t| if let J::Str(s) = t { s.clone() } else { String::new() }).collect(),
                _ => TYPES[e].iter().map(|s| s.to_string()).collect(),
            };
            let mut cases = Vec::new();
            if let Some(J::Arr(cs)) = p.get("cases") {
                for c in cs {
                    let c = match c {
                        J::Arr(v) => v,
                        _ => return Err("a case is not a list".into()),
                    };
                    if c.len() != types.len() {
                        return Err("wrong number of arguments in a case".into());
                    }
                    cases.push(c.iter().zip(&types).map(|(x, t)| dec(x, t)).collect::<Result<Vec<V>, String>>()?);
                }
            }
            let muts = types.iter().enumerate().filter(|(_, t)| t.starts_with("mut_")).map(|(k, _)| k).collect();
            let n = cases.len();
            st.corpora.insert(p.s("id")?, Corpus { entry: e, cases, muts });
            Ok(J::obj(vec![("cases", J::Num(n.to_string()))]))
        }
        "drop" => {
            let id = p.s("id")?;
            st.corpora.remove(&id);
            st.cases.remove(&id);
            Ok(J::obj(vec![]))
        }
        "execute" => {
            let e = entry(&p.s("function")?)?;
            let imp = st.imp(p)?;
            let c = st.corpora.get(&p.s("id")?).ok_or("no such corpus")?;
            let start = p.n("start").unwrap_or(0).max(0) as usize;
            for case in c.cases.iter().skip(start) {
                let mut args = case.clone();
                let (ret, err, fb) = run_one(e, &imp, &mut args);
                let muts = J::Arr(c.muts.iter().map(|&k| enc(&args[k])).collect());
                emit(out, id, "item", outcome(ret, err, fb, muts));
            }
            Ok(J::obj(vec![]))
        }
        "bench" => {
            let e = entry(&p.s("function")?)?;
            let imp = st.imp(p)?;
            let c = st.corpora.get(&p.s("id")?).ok_or("no such corpus")?;
            let inner = p.n("inner").unwrap_or(1).max(1);
            let mut total: u128 = 0;
            if c.muts.is_empty() {
                let mut cases = c.cases.clone();
                let t0 = Instant::now();
                for _ in 0..inner {
                    for a in cases.iter_mut() {
                        black_box(run_one(e, &imp, a));
                    }
                }
                total = t0.elapsed().as_nanos();
            } else {
                for _ in 0..inner {
                    for a in &c.cases {
                        let mut args = a.clone();
                        let t0 = Instant::now();
                        black_box(run_one(e, &imp, &mut args));
                        total += t0.elapsed().as_nanos();
                    }
                }
            }
            Ok(J::obj(vec![("ns", J::Num(total.to_string()))]))
        }
        "load_cases" => {
            let cs = match p.get("cases") {
                Some(J::Arr(v)) => v.iter().map(|c| if let J::Arr(x) = c { x.clone() } else { vec![] }).collect(),
                _ => vec![],
            };
            let n: usize = match p.get("cases") {
                Some(J::Arr(v)) => v.len(),
                _ => 0,
            };
            st.cases.insert(p.s("id")?, cs);
            Ok(J::obj(vec![("cases", J::Num(n.to_string()))]))
        }
        "run_cases" => {
            let e = entry(&p.s("function")?)?;
            let types: Vec<String> = TYPES[e].iter().map(|s| s.to_string()).collect();
            let imp = Impl::Ref;
            let cases = st.cases.get(&p.s("id")?).ok_or("no such case set")?;
            let start = p.n("start").unwrap_or(0).max(0) as usize;
            let end = (p.n("end").unwrap_or(cases.len() as i64).max(0) as usize).min(cases.len());
            for k in start..end.max(start) {
                let c = &cases[k];
                let decoded: Result<Vec<V>, String> = if c.len() == types.len() {
                    c.iter().zip(&types).map(|(x, t)| dec(x, t)).collect()
                } else {
                    Err("wrong number of arguments".into())
                };
                let rec = match decoded {
                    Ok(mut args) => {
                        let (ret, err, _) = run_one(e, &imp, &mut args);
                        let muts = J::Arr(args.iter().map(enc).collect());
                        outcome(ret, err, false, muts)
                    }
                    Err(m) => outcome(J::Null, J::Str(format!("BFA:BadCase {}", m)), false, J::Arr(vec![])),
                };
                emit(out, id, "item", rec);
            }
            let fname = p.s("function")?;
            let nat = status_json().get("kernels").and_then(|k| k.get(&fname)).cloned().unwrap_or(J::Null);
            Ok(J::obj(vec![("native", nat)]))
        }
        "native_status" => Ok(status_json()),
        other => Err(format!("unknown method {}", other)),
    }
}

fn status_json() -> J {
    match native_kernels() {
        None => J::obj(vec![("present", J::Bool(false)), ("kernels", J::obj(vec![]))]),
        Some(list) => J::obj(vec![
            ("present", J::Bool(true)),
            ("imported", J::Bool(true)),
            (
                "kernels",
                J::Obj(
                    list.into_iter()
                        .map(|(f, s, c, fb)| {
                            (f, J::obj(vec![("state", J::Str(s)), ("calls", J::Num(c.to_string())),
                                            ("fallbacks", J::Num(fb.to_string()))]))
                        })
                        .collect(),
                ),
            ),
        ]),
    }
}

fn main() {
    std::panic::set_hook(Box::new(|_| {}));
    let fds = std::env::var("BFA_RUNNER_FDS").expect("BFA_RUNNER_FDS");
    let mut it = fds.split(',').map(|x| x.trim().parse::<i32>().expect("BFA_RUNNER_FDS"));
    let (rfd, wfd) = (it.next().unwrap(), it.next().unwrap());
    let input = BufReader::new(unsafe { File::from_raw_fd(rfd) });
    let mut out = std::io::BufWriter::new(unsafe { File::from_raw_fd(wfd) });
    let mut st = St::default();
    for line in input.lines() {
        let line = match line {
            Ok(l) => l,
            Err(_) => break,
        };
        if line.trim().is_empty() {
            continue;
        }
        let req = match parse(&line) {
            Ok(r) => r,
            Err(e) => {
                emit(&mut out, &J::Null, "error", J::Str(e));
                continue;
            }
        };
        let id = req.get("id").cloned().unwrap_or(J::Null);
        let method = req.s("method").unwrap_or_default();
        let params = req.get("params").cloned().unwrap_or(J::obj(vec![]));
        let r = catch_unwind(AssertUnwindSafe(|| handle(&mut st, &method, &params, &mut out, &id)));
        match r {
            Ok(Ok(v)) => emit(&mut out, &id, "result", v),
            Ok(Err(e)) => emit(&mut out, &id, "error", J::Str(e)),
            Err(_) => emit(&mut out, &id, "error", J::Str("panic in the runner".into())),
        }
    }
}
'''


# ------------------------------------------------------------------ probe
def wrapper(k, name, vis, params_text, ret_text, params):
    """A function named `name` that records the call `k` and calls
    `__bfa_inner_<name>` (the original body)."""
    names = [f"bfa_a{i}" for i in range(len(params))]
    sig = ", ".join(f"{n}: {t}" for n, t in zip(names, params_text))
    hashes, sizes, encs = [], [], []
    for n, (_, t) in zip(names, params):
        if isinstance(t, str):
            hashes.append({"f64": f"h.write_u64({n}.to_bits());", "bool": f"h.write_u8({n} as u8);"}.get(
                t, f"h.write_i64({n} as i64);"))
            sizes.append("1")
            encs.append({"f64": f"crate::__bfa_probe::ef({n})", "bool": f"crate::__bfa_probe::eb({n})"}.get(
                t, f"crate::__bfa_probe::ei({n} as i64)"))
        else:
            el = t[1]
            hashes.append(f"h.write_usize({n}.len()); for x in {n}.iter() {{ "
                          + {"f64": "h.write_u64(x.to_bits());", "u8": "h.write_u8(*x);"}.get(el, "h.write_i64(*x as i64);")
                          + " }")
            sizes.append(f"{n}.len()")
            encs.append({"f64": f"crate::__bfa_probe::efs(&{n}[..])", "u8": f"crate::__bfa_probe::eus(&{n}[..])"}.get(
                el, f"crate::__bfa_probe::eis({n}.iter().map(|x| *x as i64))"))
    enc = " + \",\" + &".join(encs) if encs else "String::new()"
    ret = f" -> {ret_text}" if ret_text else ""
    lines = [
        f"#[allow(warnings)] {vis}fn {name}({sig}){ret} {{",
        f"    if crate::__bfa_probe::capturing({k}) {{",
        "        use std::hash::Hasher;",
        "        let mut h = std::collections::hash_map::DefaultHasher::new();",
    ]
    lines += [f"        {x}" for x in hashes]
    lines.append(f"        crate::__bfa_probe::capture({k}, h.finish(), {' + '.join(sizes) or '0'}, "
                 f"&|| format!(\"[{{}}]\", {enc}));")
    lines.append("    }")
    lines.append(f"    let _bfa_guard = crate::__bfa_probe::enter({k});")
    lines.append(f"    __bfa_inner_{name}({', '.join(names)})")
    lines.append("}")
    return "\n".join(lines) + "\n"


def probe_module(ids):
    n = len(ids)
    return PROBE_RS.replace("@N@", str(max(n, 1))).replace(
        "@IDS@", ", ".join(json.dumps(i) for i in ids) or "\"\"")


PROBE_RS = r'''// Profiling and argument capture for BFA (generated; test scaffolding in a copy of the project).
#![allow(warnings)]
use std::cell::RefCell;
use std::collections::HashSet;
use std::io::Write;
use std::sync::atomic::{AtomicU64, AtomicU8, Ordering::Relaxed};
use std::sync::{Mutex, Once};
use std::time::Instant;

pub const IDS: [&str; @N@] = [@IDS@];
const Z: AtomicU64 = AtomicU64::new(0);
static CALLS: [AtomicU64; @N@] = [Z; @N@];
static SELF_NS: [AtomicU64; @N@] = [Z; @N@];
static TOTAL_NS: [AtomicU64; @N@] = [Z; @N@];
static MODE: AtomicU8 = AtomicU8::new(0); // 1 profile, 2 capture
static INIT: Once = Once::new();

struct Cap {
    want: Vec<bool>,
    limit: usize,
    max: usize,
    rng: u64,
    seen: Vec<u64>,
    skipped: Vec<u64>,
    distinct: Vec<HashSet<u64>>,
    samples: Vec<Vec<String>>,
}

static CAP: Mutex<Option<Cap>> = Mutex::new(None);

thread_local! {
    static STACK: RefCell<Vec<(usize, Instant, u64)>> = RefCell::new(Vec::new());
    static DEPTH: RefCell<Vec<u32>> = RefCell::new(vec![0; @N@]);
}

extern "C" {
    fn atexit(f: extern "C" fn()) -> i32;
}

fn init() {
    INIT.call_once(|| {
        if std::env::var_os("BFA_PROFILE_OUT").is_some() {
            MODE.store(1, Relaxed);
        } else if std::env::var_os("BFA_CAPTURE_OUT").is_some() {
            let ids: Vec<String> = std::env::var("BFA_CAPTURE_IDS").unwrap_or_default().split('\n').map(|s| s.to_string()).collect();
            let num = |k: &str, d: u64| std::env::var(k).ok().and_then(|v| v.parse::<u64>().ok()).unwrap_or(d);
            *CAP.lock().unwrap() = Some(Cap {
                want: IDS.iter().map(|i| ids.iter().any(|x| x == i)).collect(),
                limit: num("BFA_CAPTURE_LIMIT", 160) as usize,
                max: num("BFA_CAPTURE_MAX", 1 << 16) as usize,
                rng: num("BFA_CAPTURE_SEED", 0) ^ 0x9E37_79B9_7F4A_7C15,
                seen: vec![0; @N@],
                skipped: vec![0; @N@],
                distinct: (0..@N@).map(|_| HashSet::new()).collect(),
                samples: vec![Vec::new(); @N@],
            });
            MODE.store(2, Relaxed);
        } else {
            return;
        }
        unsafe {
            atexit(dump);
        }
    });
}

pub struct Guard {
    on: bool,
}

#[inline]
pub fn enter(k: usize) -> Guard {
    init();
    if MODE.load(Relaxed) != 1 {
        return Guard { on: false };
    }
    CALLS[k].fetch_add(1, Relaxed);
    DEPTH.with(|d| d.borrow_mut()[k] += 1);
    STACK.with(|s| s.borrow_mut().push((k, Instant::now(), 0)));
    Guard { on: true }
}

impl Drop for Guard {
    fn drop(&mut self) {
        if !self.on {
            return;
        }
        let now = Instant::now();
        STACK.with(|s| {
            let mut s = s.borrow_mut();
            if let Some((k, t0, child)) = s.pop() {
                let el = now.duration_since(t0).as_nanos() as u64;
                SELF_NS[k].fetch_add(el.saturating_sub(child), Relaxed);
                let outer = DEPTH.with(|d| {
                    let mut d = d.borrow_mut();
                    d[k] -= 1;
                    d[k] == 0
                });
                if outer {
                    TOTAL_NS[k].fetch_add(el, Relaxed);
                }
                if let Some(top) = s.last_mut() {
                    top.2 += el;
                }
            }
        });
    }
}

#[inline]
pub fn capturing(k: usize) -> bool {
    init();
    MODE.load(Relaxed) == 2
}

pub fn capture(k: usize, hash: u64, size: usize, enc: &dyn Fn() -> String) {
    let mut g = CAP.lock().unwrap_or_else(|e| e.into_inner());
    let c = match g.as_mut() {
        Some(c) => c,
        None => return,
    };
    if !c.want[k] {
        return;
    }
    if size > c.max {
        c.skipped[k] += 1;
        return;
    }
    c.seen[k] += 1;
    if c.distinct[k].len() < 100_000 {
        c.distinct[k].insert(hash);
    }
    if c.samples[k].len() < c.limit {
        c.samples[k].push(enc());
    } else {
        c.rng ^= c.rng << 13;
        c.rng ^= c.rng >> 7;
        c.rng ^= c.rng << 17;
        let j = (c.rng % c.seen[k]) as usize;
        if j < c.limit {
            c.samples[k][j] = enc();
        }
    }
}

pub fn ef(x: f64) -> String {
    format!("{{\"f\":\"{:016x}\"}}", x.to_bits())
}
pub fn eb(x: bool) -> String {
    (if x { "true" } else { "false" }).to_string()
}
pub fn ei(x: i64) -> String {
    if (x as i128).abs() <= (1i128 << 53) {
        x.to_string()
    } else {
        format!("{{\"i\":\"{}\"}}", x)
    }
}
pub fn efs(v: &[f64]) -> String {
    format!("[{}]", v.iter().map(|x| ef(*x)).collect::<Vec<_>>().join(","))
}
pub fn eis<I: Iterator<Item = i64>>(v: I) -> String {
    format!("[{}]", v.map(ei).collect::<Vec<_>>().join(","))
}
pub fn eus(v: &[u8]) -> String {
    format!("{{\"b\":\"{}\"}}", v.iter().map(|x| format!("{:02x}", x)).collect::<String>())
}

extern "C" fn dump() {
    let q = |s: &str| format!("\"{}\"", s.replace('\\', "\\\\").replace('"', "\\\""));
    if MODE.load(Relaxed) == 1 {
        let path = match std::env::var_os("BFA_PROFILE_OUT") {
            Some(p) => p,
            None => return,
        };
        let mut s = String::from("{\"functions\":[");
        for k in 0..IDS.len() {
            if k > 0 {
                s.push(',');
            }
            s.push_str(&format!(
                "{{\"function\":{},\"calls\":{},\"self_ns\":{},\"total_ns\":{}}}",
                q(IDS[k]),
                CALLS[k].load(Relaxed),
                SELF_NS[k].load(Relaxed),
                TOTAL_NS[k].load(Relaxed)
            ));
        }
        s.push_str("]}");
        let _ = std::fs::write(path, s);
    } else if MODE.load(Relaxed) == 2 {
        let path = match std::env::var_os("BFA_CAPTURE_OUT") {
            Some(p) => p,
            None => return,
        };
        let g = CAP.lock().unwrap_or_else(|e| e.into_inner());
        let c = match g.as_ref() {
            Some(c) => c,
            None => return,
        };
        let mut s = String::from("{\"functions\":[");
        let mut first = true;
        for k in 0..IDS.len() {
            if !c.want[k] {
                continue;
            }
            if !first {
                s.push(',');
            }
            first = false;
            s.push_str(&format!(
                "{{\"function\":{},\"calls\":{},\"skipped\":{},\"distinct\":{},\"samples\":[{}]}}",
                q(IDS[k]),
                c.seen[k],
                c.skipped[k],
                c.distinct[k].len(),
                c.samples[k].join(",")
            ));
        }
        s.push_str("]}");
        let _ = std::fs::write(path, s);
    }
}
'''
