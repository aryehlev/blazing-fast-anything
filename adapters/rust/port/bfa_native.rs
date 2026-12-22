//! BlazinglyFastAnything native kernels: the runtime side of a port
//! (generated; do not edit).
//!
//! A ported Rust function starts with a `bfa:native` block. That block
//! assembles the function's kernel and boundary glue into the crate
//! (`global_asm!` with the files under `bfa_native/kernels/`) and asks
//! [`ready`] whether the kernel may run. The first call of each kernel
//! decides, once: it runs only if the environment variable `BFA_DISABLE` is
//! not `1` and this CPU has every instruction-set extension `kernels.json`
//! lists for it. Otherwise, and whenever the glue declines a call
//! (BFA_FALLBACK), the function's own Rust code runs. [`status`] reports
//! what each kernel did.
//!
//! A kernel stands for one text of its function (`function.txt`). The
//! compiler compares the two ([`unedited`], a constant: neither text is in
//! the program), so an edited function runs its own code until it is ported
//! again.
//!
//! To remove the port: delete every `bfa:native` block and this directory.
#![allow(dead_code, unknown_lints, long_running_const_eval)]

use std::sync::atomic::{AtomicU8, Ordering};
use std::sync::Mutex;

const MANIFEST: &str = include_str!("kernels.json");

/// The glue's counters: writes calls to `out[0]` and fallbacks to `out[1]`.
pub type Stats = unsafe extern "C" fn(*mut u64);

struct Entry {
    function: &'static str,
    state: String,
    stats: Option<Stats>,
}

static KERNELS: Mutex<Vec<Entry>> = Mutex::new(Vec::new());

/// Does the function with a hook at `line` of the file `source` still read as
/// `function`, whose line `above` (from 0) that line of the hook is?
pub const fn unedited(source: &str, line: u32, function: &str, above: u32) -> bool {
    let (s, f) = (source.as_bytes(), function.as_bytes());
    let (mut i, mut n) = (0, 1);
    while n + above < line {
        if i == s.len() {
            return false;
        }
        if s[i] == b'\n' {
            n += 1;
        }
        i += 1;
    }
    let mut j = 0;
    while j < f.len() {
        if i < s.len() && s[i] == b'\r' {
            i += 1; // function.txt has \n line ends
        }
        if i == s.len() {
            return j + 1 == f.len(); // the file's last line may lack its newline
        }
        if s[i] != f[j] {
            return false;
        }
        i += 1;
        j += 1;
    }
    true
}

/// May the native kernel of `function` run? `state` is the hook's own
/// cache (0: not decided yet, 1: native, 2: Rust).
#[inline]
pub fn ready(function: &'static str, state: &AtomicU8, stats: Stats, unedited: bool) -> bool {
    match state.load(Ordering::Relaxed) {
        1 => true,
        2 => false,
        _ => decide(function, state, stats, unedited),
    }
}

#[cold]
#[inline(never)]
fn decide(function: &'static str, state: &AtomicU8, stats: Stats, unedited: bool) -> bool {
    let verdict = if unedited { check(function) } else { "edited since its kernel was verified: runs as Rust".to_string() };
    let native = verdict == "native";
    let mut list = KERNELS.lock().unwrap_or_else(|e| e.into_inner());
    if !list.iter().any(|e| e.function == function) {
        list.push(Entry { function, state: verdict, stats: if native { Some(stats) } else { None } });
    }
    state.store(if native { 1 } else { 2 }, Ordering::Relaxed);
    native
}

fn check(function: &str) -> String {
    if std::env::var("BFA_DISABLE").ok().as_deref() == Some("1") {
        return "disabled (BFA_DISABLE=1)".to_string();
    }
    let features = match features_of(function) {
        Some(f) => f,
        None => return "not in bfa_native/kernels.json".to_string(),
    };
    let missing: Vec<String> = features.into_iter().filter(|f| !has(f)).collect();
    if missing.is_empty() {
        "native".to_string()
    } else {
        format!("unsupported-cpu (missing {})", missing.join(" "))
    }
}

/// Every kernel called so far: (function, state, calls, fallbacks). The
/// state is `native` when the kernel runs.
pub fn status() -> Vec<(String, String, u64, u64)> {
    let list = KERNELS.lock().unwrap_or_else(|e| e.into_inner());
    list.iter()
        .map(|e| {
            let mut c = [0u64; 2];
            if let Some(stats) = e.stats {
                unsafe { stats(c.as_mut_ptr()) }
            }
            (e.function.to_string(), e.state.clone(), c[0], c[1])
        })
        .collect()
}

// ------------------------------------------------------------ CPU features
// Names are Linux /proc/cpuinfo's, as kernels.json lists them; one this
// runtime does not know counts as missing.
#[cfg(target_arch = "x86_64")]
fn has(feature: &str) -> bool {
    match feature {
        "sse2" => is_x86_feature_detected!("sse2"),
        "sse3" | "pni" => is_x86_feature_detected!("sse3"),
        "ssse3" => is_x86_feature_detected!("ssse3"),
        "sse4_1" => is_x86_feature_detected!("sse4.1"),
        "sse4_2" => is_x86_feature_detected!("sse4.2"),
        "popcnt" => is_x86_feature_detected!("popcnt"),
        "abm" | "lzcnt" => is_x86_feature_detected!("lzcnt"),
        "avx" => is_x86_feature_detected!("avx"),
        "avx2" => is_x86_feature_detected!("avx2"),
        "fma" => is_x86_feature_detected!("fma"),
        "f16c" => is_x86_feature_detected!("f16c"),
        "bmi1" => is_x86_feature_detected!("bmi1"),
        "bmi2" => is_x86_feature_detected!("bmi2"),
        "avx512f" => is_x86_feature_detected!("avx512f"),
        _ => false,
    }
}

#[cfg(target_arch = "aarch64")]
fn has(feature: &str) -> bool {
    match feature {
        "fp" | "asimd" => ::std::arch::is_aarch64_feature_detected!("neon"),
        "asimdhp" | "fphp" => ::std::arch::is_aarch64_feature_detected!("fp16"),
        "asimddp" => ::std::arch::is_aarch64_feature_detected!("dotprod"),
        "asimdrdm" => ::std::arch::is_aarch64_feature_detected!("rdm"),
        "aes" | "pmull" => ::std::arch::is_aarch64_feature_detected!("aes"),
        "sha1" | "sha2" => ::std::arch::is_aarch64_feature_detected!("sha2"),
        "sha3" | "sha512" => ::std::arch::is_aarch64_feature_detected!("sha3"),
        "crc32" => ::std::arch::is_aarch64_feature_detected!("crc"),
        "atomics" => ::std::arch::is_aarch64_feature_detected!("lse"),
        "lrcpc" => ::std::arch::is_aarch64_feature_detected!("rcpc"),
        "fcma" => ::std::arch::is_aarch64_feature_detected!("fcma"),
        "jscvt" => ::std::arch::is_aarch64_feature_detected!("jsconv"),
        "frint" => ::std::arch::is_aarch64_feature_detected!("frintts"),
        "i8mm" => ::std::arch::is_aarch64_feature_detected!("i8mm"),
        "bf16" => ::std::arch::is_aarch64_feature_detected!("bf16"),
        _ => false,
    }
}

#[cfg(not(any(target_arch = "x86_64", target_arch = "aarch64")))]
fn has(_feature: &str) -> bool {
    false
}

// ------------------------------------------------------- kernels.json
enum Json {
    Other,
    Str(String),
    Arr(Vec<Json>),
    Obj(Vec<(String, Json)>),
}

impl Json {
    fn get(&self, key: &str) -> Option<&Json> {
        match self {
            Json::Obj(items) => items.iter().find(|(k, _)| k == key).map(|(_, v)| v),
            _ => None,
        }
    }
}

/// The CPU extensions kernels.json lists for `function`.
fn features_of(function: &str) -> Option<Vec<String>> {
    let mut p = Parser { s: MANIFEST.as_bytes(), i: 0 };
    let doc = p.value()?;
    let kernels = match doc.get("kernels")? {
        Json::Arr(list) => list,
        _ => return None,
    };
    for k in kernels {
        if let Some(Json::Str(f)) = k.get("function") {
            if f == function {
                return match k.get("target")?.get("features")? {
                    Json::Arr(list) => Some(
                        list.iter()
                            .map(|x| match x {
                                Json::Str(s) => s.clone(),
                                _ => "?".to_string(),
                            })
                            .collect(),
                    ),
                    _ => None,
                };
            }
        }
    }
    None
}

struct Parser<'a> {
    s: &'a [u8],
    i: usize,
}

impl<'a> Parser<'a> {
    fn ws(&mut self) {
        while self.i < self.s.len() && (self.s[self.i] as char).is_ascii_whitespace() {
            self.i += 1;
        }
    }

    fn peek(&mut self) -> Option<u8> {
        self.ws();
        self.s.get(self.i).cloned()
    }

    fn value(&mut self) -> Option<Json> {
        match self.peek()? {
            b'{' => {
                self.i += 1;
                let mut items = Vec::new();
                if self.peek()? == b'}' {
                    self.i += 1;
                    return Some(Json::Obj(items));
                }
                loop {
                    let k = self.string()?;
                    if self.peek()? != b':' {
                        return None;
                    }
                    self.i += 1;
                    let v = self.value()?;
                    items.push((k, v));
                    match self.peek()? {
                        b',' => self.i += 1,
                        b'}' => {
                            self.i += 1;
                            return Some(Json::Obj(items));
                        }
                        _ => return None,
                    }
                }
            }
            b'[' => {
                self.i += 1;
                let mut items = Vec::new();
                if self.peek()? == b']' {
                    self.i += 1;
                    return Some(Json::Arr(items));
                }
                loop {
                    items.push(self.value()?);
                    match self.peek()? {
                        b',' => self.i += 1,
                        b']' => {
                            self.i += 1;
                            return Some(Json::Arr(items));
                        }
                        _ => return None,
                    }
                }
            }
            b'"' => self.string().map(Json::Str),
            _ => {
                let start = self.i;
                while self.i < self.s.len() && (self.s[self.i] as char).is_ascii_alphanumeric()
                    || self.i < self.s.len() && b"+-.".contains(&self.s[self.i])
                {
                    self.i += 1;
                }
                if self.i == start {
                    None
                } else {
                    Some(Json::Other)
                }
            }
        }
    }

    fn string(&mut self) -> Option<String> {
        if self.peek()? != b'"' {
            return None;
        }
        self.i += 1;
        let mut out = Vec::new();
        loop {
            let c = *self.s.get(self.i)?;
            self.i += 1;
            match c {
                b'"' => return String::from_utf8(out).ok(),
                b'\\' => {
                    let e = *self.s.get(self.i)?;
                    self.i += 1;
                    match e {
                        b'n' => out.push(b'\n'),
                        b't' => out.push(b'\t'),
                        b'r' => out.push(b'\r'),
                        b'b' => out.push(8),
                        b'f' => out.push(12),
                        b'u' => {
                            let hex = std::str::from_utf8(self.s.get(self.i..self.i + 4)?).ok()?;
                            self.i += 4;
                            let ch = std::char::from_u32(u32::from_str_radix(hex, 16).ok()?).unwrap_or('?');
                            let mut buf = [0u8; 4];
                            out.extend_from_slice(ch.encode_utf8(&mut buf).as_bytes());
                        }
                        other => out.push(other),
                    }
                }
                _ => out.push(c),
            }
        }
    }
}
