//! The guard harness: memory safety and the calling convention.
//!
//! Before a kernel is ever loaded into the host process it runs here, in a
//! process of its own (`bfa __guard`), over the test corpus:
//!
//! * every sequence ends flush against an unmapped guard page and read-only
//!   inputs are mapped read-only, so a one-element over-read, or a write to
//!   an input, crashes the harness instead of corrupting the host; empty
//!   sequences are passed as NULL, as the ABI allows;
//! * the result is written into a buffer of exactly its size, also against a
//!   guard page; so is the block of arguments of a kernel that gets one;
//! * the kernel is called through an assembly trampoline that puts canaries
//!   in every callee-saved register, then checks that the kernel preserved
//!   them, the stack pointer and the floating-point control state.
//!
//! The trampoline is assembly, like the kernel: it is generated for the
//! target, assembled by the same driver and linked with the kernel's own
//! object, so the instructions checked are the instructions that ship.

use crate::codegen::{assemble_command, link_command, Built};
use crate::proc;
use crate::toolchain::Toolchain;
use bfa_core::gen::Case;
use bfa_core::{AbiRegs, ArgClass, Contract, RetTy, Scalar, Status, Ty, Value};
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::OnceLock;
use std::time::Duration;

/// Encode one value as its ABI bytes; None if not representable.
fn scalar_bytes(s: Scalar, v: &Value, out: &mut Vec<u8>) -> Option<()> {
    match s {
        Scalar::F64 => {
            let Value::Float(f) = v else { return None };
            out.extend(f.to_le_bytes());
        }
        Scalar::F32 => {
            let Value::Float(f) = v else { return None };
            out.extend((*f as f32).to_le_bytes());
        }
        Scalar::Bool => {
            let Value::Bool(b) = v else { return None };
            out.push(*b as u8);
        }
        _ => {
            let x = v.as_i128()?;
            if matches!(v, Value::Bool(_)) {
                return None;
            }
            let (lo, hi) = s.abi_int_range()?;
            if x < lo || x > hi {
                return None;
            }
            match s.abi_size() {
                8 => out.extend((x as i64).to_le_bytes()),
                4 => out.extend((x as i32).to_le_bytes()),
                1 => out.push(x as u8),
                _ => return None,
            }
        }
    }
    Some(())
}

/// Serialize cases the ABI can represent. Format: "BFAC", u32 version,
/// u32 count, then per parameter: scalars as 8 bytes, sequences as
/// u64 length + packed elements.
pub fn encode_corpus(c: &Contract, cases: &[Case]) -> (Vec<u8>, usize) {
    let mut body = Vec::new();
    let mut n = 0u32;
    'case: for case in cases {
        let mut buf = Vec::new();
        for (p, v) in c.params.iter().zip(case) {
            match p.ty {
                Ty::Scalar(s) => {
                    let mut tmp = Vec::new();
                    if scalar_bytes(s, v, &mut tmp).is_none() {
                        continue 'case;
                    }
                    tmp.resize(8, 0);
                    buf.extend(tmp);
                }
                Ty::Slice(s) | Ty::MutSlice(s) => {
                    let mut tmp = Vec::new();
                    let len = match v {
                        Value::Bytes(b) if s == Scalar::U8 => {
                            tmp.extend(b);
                            b.len()
                        }
                        Value::List(items) => {
                            for it in items {
                                if scalar_bytes(s, it, &mut tmp).is_none() {
                                    continue 'case;
                                }
                            }
                            items.len()
                        }
                        _ => continue 'case,
                    };
                    buf.extend((len as u64).to_le_bytes());
                    buf.extend(tmp);
                }
            }
        }
        body.extend(buf);
        n += 1;
    }
    let mut out = b"BFAC".to_vec();
    out.extend(1u32.to_le_bytes());
    out.extend(n.to_le_bytes());
    out.extend(body);
    (out, n as usize)
}

/// Canary values loaded into the callee-saved registers.
const CANARIES: [u64; 19] = [
    0x5bfa_c0de_1901_0001,
    0x5bfa_c0de_2002_0002,
    0x5bfa_c0de_2103_0003,
    0x5bfa_c0de_2204_0004,
    0x5bfa_c0de_2305_0005,
    0x5bfa_c0de_2406_0006,
    0x5bfa_c0de_2507_0007,
    0x5bfa_c0de_2608_0008,
    0x5bfa_c0de_2709_0009,
    0x5bfa_c0de_280a_000a,
    0x5bfa_c0de_290b_000b,
    0x5bfa_c0de_d80c_000c,
    0x5bfa_c0de_d90d_000d,
    0x5bfa_c0de_da0e_000e,
    0x5bfa_c0de_db0f_000f,
    0x5bfa_c0de_dc10_0010,
    0x5bfa_c0de_dd11_0011,
    0x5bfa_c0de_de12_0012,
    0x5bfa_c0de_df13_0013,
];

/// What each bit of the trampoline's report means.
fn report_names(arch: &str) -> Vec<&'static str> {
    if arch == "x86_64" {
        vec!["rbx", "rbp", "r12", "r13", "r14", "r15", "rsp", "MXCSR control bits", "x87 control word", "direction flag"]
    } else {
        vec!["x19", "x20", "x21", "x22", "x23", "x24", "x25", "x26", "x27", "x28", "x29", "d8", "d9", "d10", "d11", "d12", "d13", "d14", "d15", "FPCR", "sp"]
    }
}

/// The trampoline `int32_t bfa_guard_call(kernel, const u64 ints[8],
/// const f64 floats[8], u64* report)`: loads the argument registers, puts
/// canaries in the callee-saved ones, calls the kernel, and writes a bitmask
/// of what the kernel failed to preserve (restoring it) to `*report`.
pub fn trampoline(arch: &str, os: &str) -> Result<String, String> {
    let macho = os == "macos";
    let f = if macho { "_bfa_guard_call" } else { "bfa_guard_call" };
    let mut s = String::new();
    let mut l = |line: &str| {
        s.push_str(line);
        s.push('\n');
    };
    match arch {
        "x86_64" => {
            l("# BFA guard trampoline (x86-64): canaries in rbx, rbp, r12-r15; checks rsp, MXCSR, x87 CW, DF.");
            l("\t.text");
            l(&format!("\t.globl\t{f}"));
            l("\t.p2align\t4");
            l(&format!("{f}:"));
            for r in ["rbp", "rbx", "r12", "r13", "r14", "r15"] {
                l(&format!("\tpushq\t%{r}"));
            }
            l("\tsubq\t$40, %rsp");
            l("\tmovq\t%rcx, 0(%rsp)");
            l("\tmovq\t%rdi, %r11");
            l("\tstmxcsr\t8(%rsp)");
            l("\tfnstcw\t12(%rsp)");
            l("\tmovq\t%rsi, %r10");
            for i in 0..8 {
                l(&format!("\tmovsd\t{}(%rdx), %xmm{i}", i * 8));
            }
            for (i, r) in ["rdi", "rsi", "rdx", "rcx", "r8", "r9"].iter().enumerate() {
                l(&format!("\tmovq\t{}(%r10), %{r}", i * 8));
            }
            let saved = ["rbx", "rbp", "r12", "r13", "r14", "r15"];
            for (i, r) in saved.iter().enumerate() {
                l(&format!("\tmovabsq\t${:#x}, %{r}", CANARIES[i]));
            }
            l("\tmovq\t%rsp, bfa_guard_sp(%rip)");
            l("\tcallq\t*%r11");
            l("\txorl\t%ecx, %ecx");
            l("\tcmpq\tbfa_guard_sp(%rip), %rsp");
            l("\tje\t1f");
            l("\torl\t$64, %ecx");
            l("\tmovq\tbfa_guard_sp(%rip), %rsp");
            l("1:");
            for (i, r) in saved.iter().enumerate() {
                l(&format!("\tmovabsq\t${:#x}, %r10", CANARIES[i]));
                l(&format!("\tcmpq\t%r10, %{r}"));
                l("\tje\t1f");
                l(&format!("\torl\t${}, %ecx", 1u32 << i));
                l("1:");
            }
            l("\tstmxcsr\t16(%rsp)");
            l("\tmovl\t16(%rsp), %r10d");
            l("\txorl\t8(%rsp), %r10d");
            l("\ttestl\t$0xffc0, %r10d");
            l("\tje\t1f");
            l("\torl\t$128, %ecx");
            l("\tldmxcsr\t8(%rsp)");
            l("1:");
            l("\tfnstcw\t20(%rsp)");
            l("\tmovzwl\t20(%rsp), %r10d");
            l("\tmovzwl\t12(%rsp), %r11d");
            l("\tcmpl\t%r10d, %r11d");
            l("\tje\t1f");
            l("\torl\t$256, %ecx");
            l("\tfldcw\t12(%rsp)");
            l("1:");
            l("\tpushfq");
            l("\tpopq\t%r10");
            l("\ttestl\t$0x400, %r10d");
            l("\tje\t1f");
            l("\torl\t$512, %ecx");
            l("\tcld");
            l("1:");
            l("\tmovq\t0(%rsp), %r10");
            l("\tmovq\t%rcx, (%r10)");
            l("\taddq\t$40, %rsp");
            for r in ["r15", "r14", "r13", "r12", "rbx", "rbp"] {
                l(&format!("\tpopq\t%{r}"));
            }
            l("\tretq");
        }
        "aarch64" => {
            l("// BFA guard trampoline (AArch64): canaries in x19-x29 and d8-d15; checks sp and FPCR.");
            let page = |reg: &str| {
                if macho {
                    format!("\tadrp\t{reg}, bfa_guard_sp@PAGE\n\tadd\t{reg}, {reg}, bfa_guard_sp@PAGEOFF")
                } else {
                    format!("\tadrp\t{reg}, bfa_guard_sp\n\tadd\t{reg}, {reg}, :lo12:bfa_guard_sp")
                }
            };
            l("\t.text");
            l(&format!("\t.globl\t{f}"));
            l("\t.p2align\t2");
            l(&format!("{f}:"));
            l("\tstp\tx29, x30, [sp, #-176]!");
            l("\tmov\tx29, sp");
            for (k, pair) in ["x19, x20", "x21, x22", "x23, x24", "x25, x26", "x27, x28", "d8, d9", "d10, d11", "d12, d13", "d14, d15"].iter().enumerate() {
                l(&format!("\tstp\t{pair}, [sp, #{}]", 16 + 16 * k));
            }
            l("\tstr\tx3, [sp, #160]");
            l("\tmrs\tx9, fpcr");
            l("\tstr\tx9, [sp, #168]");
            l("\tmov\tx9, x0");
            l("\tmov\tx10, x1");
            for k in 0..4 {
                l(&format!("\tldp\td{}, d{}, [x2, #{}]", 2 * k, 2 * k + 1, 16 * k));
            }
            l("\tadr\tx11, 9f");
            for (k, pair) in ["x19, x20", "x21, x22", "x23, x24", "x25, x26", "x27, x28"].iter().enumerate() {
                l(&format!("\tldp\t{pair}, [x11, #{}]", 16 * k));
            }
            l("\tldr\tx29, [x11, #80]");
            for (k, pair) in ["d8, d9", "d10, d11", "d12, d13", "d14, d15"].iter().enumerate() {
                l(&format!("\tldp\t{pair}, [x11, #{}]", 88 + 16 * k));
            }
            l(&page("x11"));
            l("\tmov\tx12, sp");
            l("\tstr\tx12, [x11]");
            for k in 0..4 {
                l(&format!("\tldp\tx{}, x{}, [x10, #{}]", 2 * k, 2 * k + 1, 16 * k));
            }
            l("\tblr\tx9");
            l(&page("x11"));
            l("\tldr\tx12, [x11]");
            l("\tmov\tx14, xzr");
            l("\tmov\tx13, sp");
            l("\tcmp\tx13, x12");
            l("\tb.eq\t1f");
            l(&format!("\torr\tx14, x14, #{}", 1u64 << 20));
            l("\tmov\tsp, x12");
            l("1:");
            l("\tadr\tx11, 9f");
            for k in 0..19 {
                l(&format!("\tldr\tx13, [x11, #{}]", 8 * k));
                if k < 11 {
                    l(&format!("\tcmp\tx{}, x13", 19 + k));
                } else {
                    l(&format!("\tfmov\tx12, d{}", k - 3));
                    l("\tcmp\tx12, x13");
                }
                l("\tb.eq\t1f");
                l(&format!("\torr\tx14, x14, #{}", 1u64 << k));
                l("1:");
            }
            l("\tmrs\tx12, fpcr");
            l("\tldr\tx13, [sp, #168]");
            l("\tcmp\tx12, x13");
            l("\tb.eq\t1f");
            l(&format!("\torr\tx14, x14, #{}", 1u64 << 19));
            l("\tmsr\tfpcr, x13");
            l("1:");
            l("\tldr\tx12, [sp, #160]");
            l("\tstr\tx14, [x12]");
            for (k, pair) in ["x19, x20", "x21, x22", "x23, x24", "x25, x26", "x27, x28", "d8, d9", "d10, d11", "d12, d13", "d14, d15"].iter().enumerate() {
                l(&format!("\tldp\t{pair}, [sp, #{}]", 16 + 16 * k));
            }
            l("\tldp\tx29, x30, [sp], #176");
            l("\tret");
            l("\t.p2align\t3");
            l("9:");
            for c in CANARIES {
                l(&format!("\t.quad\t{c:#x}"));
            }
        }
        other => return Err(format!("no guard trampoline for {other}")),
    }
    l("\t.data");
    l("\t.p2align\t3");
    l("bfa_guard_sp:");
    l("\t.quad\t0");
    if !macho {
        l("\t.section\t.note.GNU-stack,\"\",@progbits");
    }
    Ok(s)
}

static GUARD_EXE: OnceLock<PathBuf> = OnceLock::new();

/// This process answers `__guard` (it is the command line tool, whatever its
/// file is called), so it can run the guard child itself.
pub fn guard_with_this_process() {
    if let Ok(me) = std::env::current_exe() {
        let _ = GUARD_EXE.set(me);
    }
}

/// The executable that runs the guard child: `BFA_EXE`, this process when it
/// is `bfa`, or a `bfa` next to it (or one directory up, for test binaries
/// under `target/*/deps`).
fn guard_exe() -> Option<PathBuf> {
    if let Some(p) = std::env::var_os("BFA_EXE") {
        return Some(PathBuf::from(p));
    }
    if let Some(p) = GUARD_EXE.get() {
        return Some(p.clone());
    }
    let me = std::env::current_exe().ok()?;
    let name = format!("bfa{}", std::env::consts::EXE_SUFFIX);
    let dir = me.parent()?;
    [dir.join(&name), dir.parent()?.join(&name)].into_iter().find(|p| p.is_file())
}

/// Run the guard harness over the corpus against the kernel's own object.
pub fn guard_check(c: &Contract, built: &Built, tc: &Toolchain, cases: &[Case]) -> Status {
    if let Err(e) = c.abi_fits(&tc.arch) {
        return Status::Fail(e);
    }
    let (bytes, n) = encode_corpus(c, cases);
    if n == 0 {
        return Status::Skipped("no corpus case is representable at the ABI".into());
    }
    let Some(exe) = guard_exe() else {
        return Status::Skipped("the guard harness runs in a `bfa __guard` child and no bfa executable was found (set BFA_EXE)".into());
    };
    let dir = &built.dir;
    let tramp = match trampoline(&tc.arch, &tc.os) {
        Ok(t) => t,
        Err(e) => return Status::Skipped(e),
    };
    let written = std::fs::write(dir.join("guard.s"), tramp)
        .and_then(|_| std::fs::write(dir.join("corpus.bin"), &bytes))
        .and_then(|_| std::fs::write(dir.join("contract.json"), serde_json::to_vec(c).unwrap_or_default()));
    if let Err(e) = written {
        return Status::Fail(format!("writing the harness: {e}"));
    }
    for cmd in [assemble_command(tc, "guard.s", "guard.o"), link_command(tc, &["guard.o", "kernel.o"], "guard.so", &[])] {
        let (prog, args) = cmd.split_first().unwrap();
        let mut p = Command::new(prog);
        p.args(args).current_dir(dir);
        match proc::run(p, Duration::from_secs(120)) {
            Ok(o) if o.ok() => {}
            Ok(o) => return Status::Fail(format!("the guard harness did not build: {}", o.tail(6))),
            Err(e) => return Status::Fail(format!("the guard harness did not build: {e}")),
        }
    }
    let mut cmd = Command::new(&exe);
    cmd.arg("__guard").arg(dir);
    let what = "guard pages, read-only inputs, callee-saved registers";
    match proc::run(cmd, Duration::from_secs(120)) {
        Ok(o) if o.ok() => Status::Pass(format!("{n} cases clean ({what}); {}", o.stdout.trim())),
        Ok(o) if o.stderr.contains("unrecognized subcommand") => Status::Skipped(format!("{} has no guard runner (stale build?)", exe.display())),
        Ok(o) => {
            let why = o.describe();
            let hint = if why.contains("SIGSEGV") || why.contains("SIGBUS") {
                " — read past the end of an input, wrote to a read-only input or past the result, or dereferenced NULL for an empty sequence"
            } else {
                ""
            };
            Status::Fail(format!("{why}{hint}\n{}", o.tail(12)))
        }
        Err(e) => Status::Fail(format!("the guard harness did not run: {e}")),
    }
}

/// A buffer that ends flush against an unmapped page.
struct GuardBuf {
    base: *mut libc::c_void,
    len: usize,
    data: *mut u8,
}

impl GuardBuf {
    fn new(bytes: &[u8], readonly: bool) -> Result<GuardBuf, String> {
        if bytes.is_empty() {
            return Ok(GuardBuf { base: std::ptr::null_mut(), len: 0, data: std::ptr::null_mut() });
        }
        // SAFETY: plain anonymous mappings owned by this struct; `data` points
        // inside the first `pages` pages, which hold exactly `bytes.len()`
        // bytes before the PROT_NONE page.
        unsafe {
            let pg = libc::sysconf(libc::_SC_PAGESIZE) as usize;
            let pages = bytes.len().div_ceil(pg);
            let len = (pages + 1) * pg;
            let base = libc::mmap(std::ptr::null_mut(), len, libc::PROT_READ | libc::PROT_WRITE, libc::MAP_PRIVATE | libc::MAP_ANON, -1, 0);
            if base == libc::MAP_FAILED {
                return Err("mmap failed".into());
            }
            let guard = (base as *mut u8).add(pages * pg);
            if libc::mprotect(guard as *mut libc::c_void, pg, libc::PROT_NONE) != 0 {
                return Err("mprotect failed".into());
            }
            let data = guard.sub(bytes.len());
            std::ptr::copy_nonoverlapping(bytes.as_ptr(), data, bytes.len());
            if readonly && libc::mprotect(base, pages * pg, libc::PROT_READ) != 0 {
                return Err("mprotect failed".into());
            }
            Ok(GuardBuf { base, len, data })
        }
    }

    fn read(&self, n: usize) -> Vec<u8> {
        if self.data.is_null() {
            return vec![0; n];
        }
        // SAFETY: `data` holds at least `n` readable bytes (the size it was made with).
        unsafe { std::slice::from_raw_parts(self.data, n).to_vec() }
    }
}

impl Drop for GuardBuf {
    fn drop(&mut self) {
        if !self.base.is_null() {
            // SAFETY: unmapping the mapping this struct created.
            unsafe { libc::munmap(self.base, self.len) };
        }
    }
}

type Tramp = unsafe extern "C" fn(*const libc::c_void, *const u64, *const f64, *mut u64) -> i32;

struct Reader<'a>(&'a [u8]);

impl Reader<'_> {
    fn take(&mut self, n: usize) -> Result<&[u8], String> {
        if self.0.len() < n {
            return Err("corrupt corpus".into());
        }
        let (a, b) = self.0.split_at(n);
        self.0 = b;
        Ok(a)
    }
    fn u32(&mut self) -> Result<u32, String> {
        Ok(u32::from_le_bytes(self.take(4)?.try_into().unwrap()))
    }
    fn u64(&mut self) -> Result<u64, String> {
        Ok(u64::from_le_bytes(self.take(8)?.try_into().unwrap()))
    }
}

/// The `bfa __guard <dir>` child: run the kernel in `<dir>/guard.so` over
/// `<dir>/corpus.bin`. Exit status 0 when clean, 5 when the kernel broke the
/// calling convention, 2 on a harness error; a memory error kills it with a
/// signal.
pub fn guard_main(dir: &Path) -> i32 {
    match guard_run(dir) {
        Ok(msg) => {
            println!("{msg}");
            0
        }
        Err((code, msg)) => {
            eprintln!("{msg}");
            code
        }
    }
}

fn guard_run(dir: &Path) -> Result<String, (i32, String)> {
    let err = |m: String| (2, m);
    let c: Contract = serde_json::from_slice(&std::fs::read(dir.join("contract.json")).map_err(|e| err(e.to_string()))?).map_err(|e| err(e.to_string()))?;
    let corpus = std::fs::read(dir.join("corpus.bin")).map_err(|e| err(e.to_string()))?;
    let arch = std::env::consts::ARCH;
    let regs = AbiRegs::of(arch).ok_or_else(|| err(format!("no kernel ABI for {arch}")))?;
    c.abi_fits(arch).map_err(err)?;
    let lib = std::ffi::CString::new(dir.join("guard.so").to_string_lossy().as_bytes()).map_err(|e| err(e.to_string()))?;
    // SAFETY: loading the harness library we just linked and looking up two
    // symbols; the trampoline's signature is the one it was written with.
    let (tramp, kernel) = unsafe {
        let h = libc::dlopen(lib.as_ptr(), libc::RTLD_NOW | libc::RTLD_LOCAL);
        if h.is_null() {
            let e = std::ffi::CStr::from_ptr(libc::dlerror()).to_string_lossy().into_owned();
            return Err(err(format!("dlopen: {e}")));
        }
        let sym = |name: &str| {
            let n = std::ffi::CString::new(name).unwrap();
            libc::dlsym(h, n.as_ptr())
        };
        let (t, k) = (sym("bfa_guard_call"), sym(&c.symbol));
        if t.is_null() || k.is_null() {
            return Err(err(format!("symbol `{}` not found in the kernel", c.symbol)));
        }
        (std::mem::transmute::<*mut libc::c_void, Tramp>(t), k as *const libc::c_void)
    };
    let names = report_names(arch);
    let mut r = Reader(&corpus);
    if r.take(4).map_err(err)? != b"BFAC" || r.u32().map_err(err)? != 1 {
        return Err(err("bad corpus header".into()));
    }
    let n = r.u32().map_err(err)?;
    let mut fallbacks = 0u64;
    for k in 0..n {
        // Every argument in ABI order, as the 8 bytes that hold it.
        let mut args: Vec<(ArgClass, u64)> = vec![];
        let mut bufs = vec![];
        for p in &c.params {
            match p.ty {
                Ty::Scalar(s) => {
                    let raw = r.u64().map_err(err)?;
                    args.push((ArgClass::of(s), if s == Scalar::F32 { raw & 0xffff_ffff } else { raw }));
                }
                Ty::Slice(s) | Ty::MutSlice(s) => {
                    let len = r.u64().map_err(err)? as usize;
                    let bytes = r.take(len * s.abi_size()).map_err(err)?;
                    let b = GuardBuf::new(bytes, !p.ty.is_mut()).map_err(err)?;
                    args.push((ArgClass::Int, b.data as u64));
                    args.push((ArgClass::Int, len as u64));
                    bufs.push(b);
                }
            }
        }
        let out = match c.returns {
            RetTy::Scalar(s) => {
                let b = GuardBuf::new(&vec![0u8; s.abi_size()], false).map_err(err)?;
                args.push((ArgClass::Int, b.data as u64));
                Some(b)
            }
            _ => None,
        };
        if c.block {
            let words: Vec<u8> = args.iter().flat_map(|(_, w)| w.to_le_bytes()).collect();
            let b = GuardBuf::new(&words, true).map_err(err)?;
            args = vec![(ArgClass::Int, b.data as u64)];
            bufs.push(b);
        }
        let of = |class: ArgClass| args.iter().filter(move |a| a.0 == class).map(|a| a.1);
        let mut ints: Vec<u64> = of(ArgClass::Int).collect();
        let mut floats: Vec<f64> = of(ArgClass::Float).map(f64::from_bits).collect();
        debug_assert!(ints.len() <= regs.int.len() && floats.len() <= regs.float.len());
        ints.resize(8, 0);
        floats.resize(8, 0.0);
        let mut report = 0u64;
        // SAFETY: the kernel is called through the trampoline with every
        // argument the ABI defines; the buffers outlive the call.
        let status = unsafe { tramp(kernel, ints.as_ptr(), floats.as_ptr(), &mut report) };
        if report != 0 {
            let broke: Vec<&str> = (0..names.len()).filter(|b| report >> b & 1 == 1).map(|b| names[b]).collect();
            return Err((
                5,
                format!("case {k}: the kernel did not preserve {} (callee-saved in the {} calling convention)", broke.join(", "), regs.convention),
            ));
        }
        if status != 0 {
            fallbacks += 1;
        }
        if let Some(o) = out {
            let _ = o.read(1);
        }
    }
    Ok(format!("cases {n} fallbacks {fallbacks}"))
}

#[cfg(test)]
mod tests {
    use super::*;
    use bfa_core::{ComparePolicy, Param};
    use std::collections::BTreeMap;

    #[test]
    fn corpus_skips_unrepresentable_cases() {
        let mut c = Contract {
            function: "m.f".into(),
            language: "python".into(),
            symbol: "bfa_m_f".into(),
            params: vec![Param { name: "xs".into(), ty: Ty::Slice(Scalar::BigInt) }],
            returns: RetTy::Scalar(Scalar::BigInt),
            facts: vec![],
            domain: BTreeMap::new(),
            equal_len: vec![],
            compare: ComparePolicy::default(),
            block: false,
            structure: BTreeMap::new(),
            sizes: BTreeMap::new(),
            approved: vec![],
            source: String::new(),
            adapter: serde_json::Value::Null,
        };
        c.normalize();
        let cases = vec![vec![Value::List(vec![Value::int(1), Value::int(2)])], vec![Value::List(vec![Value::Int("99999999999999999999999".into())])]];
        let (bytes, n) = encode_corpus(&c, &cases);
        assert_eq!(n, 1);
        assert_eq!(bytes.len(), 12 + 8 + 16);
    }

    /// Runs each trampoline with a freestanding runner (natively, or under
    /// qemu-user for the other architecture): a well-behaved kernel must come
    /// back clean with its result, and kernels that break the calling
    /// convention must be reported, register by register.
    #[test]
    fn trampolines_report_what_kernels_break() {
        let have = |c: &str| proc::capture(c, &["--version"]).is_some();
        if std::env::consts::OS != "linux" || !have("ld.lld") || !have("clang") {
            eprintln!("skipped: needs Linux, ld.lld and clang");
            return;
        }
        type Case = (&'static str, &'static str, u32, u64);
        let x86_runner = "\t.text\n\t.globl\t_start\n_start:\n\tmovq\t$kernel, %rdi\n\tmovq\t$ints, %rsi\n\tmovq\t$floats, %rdx\n\tmovq\t$report, %rcx\n\tcallq\tbfa_guard_call\n\tmovl\t%eax, status\n\tmovl\t$1, %edi\n\tmovq\t$report, %rsi\n\tmovl\t$12, %edx\n\tmovl\t$1, %eax\n\tsyscall\n\txorl\t%edi, %edi\n\tmovl\t$60, %eax\n\tsyscall\n";
        let arm_runner = "\t.text\n\t.globl\t_start\n_start:\n\tldr\tx0, =kernel\n\tldr\tx1, =ints\n\tldr\tx2, =floats\n\tldr\tx3, =report\n\tbl\tbfa_guard_call\n\tldr\tx1, =status\n\tstr\tw0, [x1]\n\tmov\tx0, #1\n\tldr\tx1, =report\n\tmov\tx2, #12\n\tmov\tx8, #64\n\tsvc\t#0\n\tmov\tx0, #0\n\tmov\tx8, #93\n\tsvc\t#0\n\t.ltorg\n";
        let data = "\t.data\n\t.p2align\t3\nints:\n\t.quad\t40, 2, 3, 4, 5, 6, 7, 8\nfloats:\n\t.double\t1.5, 0, 0, 0, 0, 0, 0, 0\nreport:\n\t.quad\t0\nstatus:\n\t.long\t0\n";
        let x86: [Case; 3] = [
            // rdi + rsi + r9 + (int)xmm0 = 40 + 2 + 6 + 1
            ("clean", "\tleaq\t(%rdi,%rsi), %rax\n\taddq\t%r9, %rax\n\tcvttsd2si\t%xmm0, %rcx\n\taddq\t%rcx, %rax\n\tret\n", 49, 0),
            (
                "clobber",
                "\tmovq\t$1, %rbx\n\tmovq\t$2, %r15\n\tstmxcsr\t-8(%rsp)\n\torl\t$0x6000, -8(%rsp)\n\tldmxcsr\t-8(%rsp)\n\tfnstcw\t-16(%rsp)\n\torw\t$0x0c00, -16(%rsp)\n\tfldcw\t-16(%rsp)\n\tstd\n\tmovl\t$1, %eax\n\tret\n",
                1,
                (1 << 0) | (1 << 5) | (1 << 7) | (1 << 8) | (1 << 9),
            ),
            ("stack", "\tpopq\t%rcx\n\tpushq\t%rbp\n\tpushq\t%rcx\n\txorl\t%ebp, %ebp\n\txorl\t%eax, %eax\n\tret\n", 0, (1 << 1) | (1 << 6)),
        ];
        let arm: [Case; 3] = [
            // x0 + x1 + x7 + (int)d0 = 40 + 2 + 8 + 1
            ("clean", "\tadd\tx0, x0, x1\n\tadd\tx0, x0, x7\n\tfcvtzs\tx9, d0\n\tadd\tx0, x0, x9\n\tret\n", 51, 0),
            (
                "clobber",
                "\tmov\tx19, #1\n\tfmov\td9, #1.0\n\tmrs\tx9, fpcr\n\torr\tx9, x9, #0xc00000\n\tmsr\tfpcr, x9\n\tmov\tw0, #1\n\tret\n",
                1,
                (1 << 0) | (1 << 12) | (1 << 19),
            ),
            ("stack", "\tsub\tsp, sp, #32\n\tmov\tx29, #0\n\tmov\tw0, #0\n\tret\n", 0, (1 << 10) | (1 << 20)),
        ];
        for (arch, triple, runner, cases) in [("x86_64", "x86_64-linux-gnu", x86_runner, x86), ("aarch64", "aarch64-linux-gnu", arm_runner, arm)] {
            let qemu = format!("qemu-{arch}");
            let native = arch == std::env::consts::ARCH;
            if !native && !have(&qemu) {
                eprintln!("skipped {arch}: no {qemu}");
                continue;
            }
            let dir = std::env::temp_dir().join(format!("bfa-tramp-run-{arch}-{}", std::process::id()));
            std::fs::create_dir_all(&dir).unwrap();
            let asm = |src: &str| {
                let out = Command::new("clang").args([&format!("--target={triple}"), "-c", src, "-o", &format!("{src}.o")]).current_dir(&dir).output().unwrap();
                assert!(out.status.success(), "{arch} {src}: {}", String::from_utf8_lossy(&out.stderr));
            };
            std::fs::write(dir.join("runner.s"), format!("{runner}{data}")).unwrap();
            std::fs::write(dir.join("tramp.s"), trampoline(arch, "linux").unwrap()).unwrap();
            asm("runner.s");
            asm("tramp.s");
            for (name, body, want_status, want_report) in cases {
                let k = format!("{name}.s");
                std::fs::write(dir.join(&k), format!("\t.text\n\t.globl\tkernel\nkernel:\n{body}")).unwrap();
                asm(&k);
                let out =
                    Command::new("ld.lld").args(["-static", "-o", name, "runner.s.o", "tramp.s.o", &format!("{k}.o")]).current_dir(&dir).output().unwrap();
                assert!(out.status.success(), "{arch} {name}: {}", String::from_utf8_lossy(&out.stderr));
                let out = if native { Command::new(dir.join(name)).output() } else { Command::new(&qemu).arg(dir.join(name)).output() }.unwrap();
                assert!(out.status.success() && out.stdout.len() == 12, "{arch} {name}: {out:?}");
                let report = u64::from_le_bytes(out.stdout[..8].try_into().unwrap());
                let status = u32::from_le_bytes(out.stdout[8..].try_into().unwrap());
                assert_eq!((status, report), (want_status, want_report), "{arch} {name}: status {status}, report {report:#x}");
            }
            let _ = std::fs::remove_dir_all(&dir);
        }
    }

    #[test]
    fn trampolines_assemble_for_every_target() {
        if proc::capture("clang", &["--version"]).is_none() {
            return;
        }
        let dir = std::env::temp_dir().join(format!("bfa-tramp-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        for (arch, os, triple) in [
            ("x86_64", "linux", "x86_64-linux-gnu"),
            ("aarch64", "linux", "aarch64-linux-gnu"),
            ("x86_64", "macos", "x86_64-apple-macos11"),
            ("aarch64", "macos", "arm64-apple-macos11"),
        ] {
            let src = dir.join(format!("{arch}-{os}.s"));
            std::fs::write(&src, trampoline(arch, os).unwrap()).unwrap();
            let out =
                Command::new("clang").arg(format!("--target={triple}")).arg("-c").arg(&src).arg("-o").arg(dir.join(format!("{arch}-{os}.o"))).output().unwrap();
            assert!(out.status.success(), "{arch}-{os}: {}", String::from_utf8_lossy(&out.stderr));
        }
        let _ = std::fs::remove_dir_all(&dir);
    }
}
