//! Language-independent memory-safety harness.
//!
//! A generated C driver reads a binary corpus and calls the kernel directly,
//! in its own process, before the kernel is ever loaded into the adapter:
//!
//! * **guard mode** (any candidate, including assembly): every sequence is
//!   placed flush against an inaccessible guard page and read-only inputs are
//!   `mprotect`ed read-only, so a one-element over-read or a write to an input
//!   crashes the harness instead of corrupting the host process;
//! * **sanitizer mode** (C candidates): the kernel source is rebuilt with
//!   AddressSanitizer + UndefinedBehaviorSanitizer.
//!
//! Empty sequences are passed as NULL, as the ABI allows.

use crate::codegen::{Built, Candidate, SourceLang};
use crate::proc;
use crate::toolchain::Toolchain;
use bfa_core::gen::Case;
use bfa_core::{Contract, RetTy, Scalar, Status, Ty, Value};
use std::fmt::Write as _;
use std::path::Path;
use std::process::Command;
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

pub fn harness_source(c: &Contract) -> String {
    let mut s = String::new();
    s.push_str(
        r#"/* BFA memory harness (generated). */
#define _GNU_SOURCE
#include "bfa_kernel.h"
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <unistd.h>
static FILE* in;
static void rd(void* p, size_t n) { if (n && fread(p, 1, n, in) != n) { fprintf(stderr, "corrupt corpus\n"); exit(3); } }
typedef struct { void* base; size_t len; char* data; size_t pages; } buf_t;
static size_t PG;
static buf_t alloc_buf(size_t bytes) {
    buf_t b = {0};
    if (bytes == 0) return b;
#ifdef BFA_SANITIZE
    b.data = malloc(bytes);
    if (!b.data) exit(4);
#else
    size_t pages = (bytes + PG - 1) / PG;
    b.len = (pages + 1) * PG;
    b.base = mmap(NULL, b.len, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (b.base == MAP_FAILED) exit(4);
    mprotect((char*)b.base + pages * PG, PG, PROT_NONE);
    b.data = (char*)b.base + pages * PG - bytes; /* flush against the guard page */
    b.pages = pages;
#endif
    return b;
}
static void make_readonly(buf_t* b) {
#ifndef BFA_SANITIZE
    if (b->base) mprotect(b->base, b->pages * PG, PROT_READ);
#else
    (void)b;
#endif
}
static void free_buf(buf_t* b) {
#ifdef BFA_SANITIZE
    free(b->data);
#else
    if (b->base) munmap(b->base, b->len);
#endif
}
int main(int argc, char** argv) {
    PG = (size_t)sysconf(_SC_PAGESIZE);
    if (argc < 2 || !(in = fopen(argv[1], "rb"))) { fprintf(stderr, "usage: harness corpus\n"); return 2; }
    char magic[4]; unsigned v, n; rd(magic, 4); rd(&v, 4); rd(&n, 4);
    if (memcmp(magic, "BFAC", 4) || v != 1) { fprintf(stderr, "bad corpus header\n"); return 2; }
    unsigned long long fallbacks = 0;
    for (unsigned k = 0; k < n; k++) {
"#,
    );
    let mut args = vec![];
    let mut frees = vec![];
    for (i, p) in c.params.iter().enumerate() {
        let ct = p.ty.elem().c_type();
        match p.ty {
            Ty::Scalar(sc) => {
                let _ = writeln!(s, "        unsigned char raw{i}[8]; rd(raw{i}, 8); {ct} a{i};");
                let _ = writeln!(s, "        memcpy(&a{i}, raw{i}, sizeof a{i});");
                let _ = sc;
                args.push(format!("a{i}"));
            }
            Ty::Slice(_) | Ty::MutSlice(_) => {
                let _ = writeln!(s, "        unsigned long long n{i}; rd(&n{i}, 8);");
                let _ = writeln!(s, "        buf_t b{i} = alloc_buf((size_t)n{i} * sizeof({ct}));");
                let _ = writeln!(s, "        rd(b{i}.data, (size_t)n{i} * sizeof({ct}));");
                if !p.ty.is_mut() {
                    let _ = writeln!(s, "        make_readonly(&b{i});");
                }
                let q = if p.ty.is_mut() { "" } else { "const " };
                args.push(format!("({q}{ct}*)(n{i} ? (void*)b{i}.data : NULL)"));
                args.push(format!("(size_t)n{i}"));
                frees.push(format!("free_buf(&b{i});"));
            }
        }
    }
    if let RetTy::Scalar(r) = c.returns {
        let _ = writeln!(s, "        {} out; memset(&out, 0, sizeof out);", r.c_type());
        args.push("&out".into());
    }
    let _ = writeln!(s, "        int32_t st = {}({});", c.symbol, args.join(", "));
    let _ = writeln!(s, "        if (st != BFA_OK) fallbacks++;");
    for f in frees {
        let _ = writeln!(s, "        {f}");
    }
    s.push_str("    }\n    printf(\"cases %u fallbacks %llu\\n\", n, fallbacks);\n    return 0;\n}\n");
    s
}

/// Run the guard-page harness against the candidate's own optimized object.
pub fn guard_check(c: &Contract, built: &Built, tc: &Toolchain, cases: &[Case]) -> Status {
    let dir = &built.dir;
    let (bytes, n) = encode_corpus(c, cases);
    if n == 0 {
        return Status::Skipped("no corpus case is representable at the ABI".into());
    }
    let _ = std::fs::write(dir.join("harness.c"), harness_source(c));
    let _ = std::fs::write(dir.join("corpus.bin"), &bytes);
    let mut cc = Command::new(&tc.cc);
    cc.current_dir(dir).args(["-std=gnu11", "-O1", "-g", "-I.", "harness.c", "kernel.o", "-o", "harness_guard", "-lm"]);
    match proc::run(cc, Duration::from_secs(120)) {
        Ok(o) if o.ok() => {}
        Ok(o) => return Status::Fail(format!("harness failed to link: {}", o.tail(6))),
        Err(e) => return Status::Fail(format!("harness failed to build: {e}")),
    }
    run_harness(dir, "./harness_guard", n, "guard pages + read-only inputs")
}

/// Rebuild the C kernel with ASan+UBSan and run the harness. For an
/// assembly edit of compiled C this checks the C it was compiled from; the
/// edited instructions themselves are covered by the guard-page harness.
pub fn sanitizer_check(c: &Contract, cand: &Candidate, built: &Built, tc: &Toolchain, cases: &[Case]) -> Status {
    let Some(scc) = &tc.sanitizer_cc else {
        return Status::Skipped("no compiler with a working ASan/UBSan runtime was found".into());
    };
    let (kfile, scope) = match (cand.lang, cand.upstream.as_ref().map(|u| u.lang)) {
        (SourceLang::C, _) => (built.kernel_src.file_name().unwrap().to_string_lossy().to_string(), String::new()),
        (SourceLang::Asm, Some(SourceLang::C)) => ("origin.c".to_string(), " on the C origin".to_string()),
        _ => return Status::Skipped("sanitizers need C source; assembly/IR candidates rely on the guard-page harness".into()),
    };
    let dir = &built.dir;
    let (bytes, n) = encode_corpus(c, cases);
    if n == 0 {
        return Status::Skipped("no corpus case is representable at the ABI".into());
    }
    let _ = std::fs::write(dir.join("harness.c"), harness_source(c));
    let _ = std::fs::write(dir.join("corpus.bin"), &bytes);
    let mut cmd = Command::new(scc);
    cmd.current_dir(dir).args([
        "-std=gnu11",
        "-O1",
        "-g",
        "-fno-omit-frame-pointer",
        "-fsanitize=address,undefined",
        "-fno-sanitize-recover=all",
        "-DBFA_SANITIZE",
        "-I.",
        "harness.c",
        &kfile,
        "-o",
        "harness_san",
        "-lm",
    ]);
    match proc::run(cmd, Duration::from_secs(180)) {
        Ok(o) if o.ok() => {}
        Ok(o) => return Status::Skipped(format!("kernel does not build with {scc} for sanitizers (compiler-specific code?): {}", o.tail(3))),
        Err(e) => return Status::Skipped(format!("sanitizer build failed: {e}")),
    }
    run_harness(dir, "./harness_san", n, &format!("ASan+UBSan via {scc}{scope}"))
}

fn run_harness(dir: &Path, exe: &str, n: usize, what: &str) -> Status {
    let mut cmd = Command::new(exe);
    cmd.current_dir(dir).arg("corpus.bin").env("ASAN_OPTIONS", "detect_leaks=0:abort_on_error=0");
    match proc::run(cmd, Duration::from_secs(120)) {
        Ok(o) if o.ok() => Status::Pass(format!("{n} cases clean ({what}); {}", o.stdout.trim())),
        Ok(o) => {
            let why = o.describe();
            let hint = if why.contains("SIGSEGV") || why.contains("SIGBUS") {
                " — read past the end of an input, wrote to a read-only input, or dereferenced NULL for an empty sequence"
            } else {
                ""
            };
            Status::Fail(format!("{why}{hint} ({what})\n{}", o.tail(12)))
        }
        Err(e) => Status::Fail(format!("harness did not run: {e}")),
    }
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
            params: vec![Param { name: "xs".into(), ty: Ty::Slice(Scalar::BigInt), c_name: String::new() }],
            returns: RetTy::Scalar(Scalar::BigInt),
            facts: vec![],
            domain: BTreeMap::new(),
            equal_len: vec![],
            compare: ComparePolicy::default(),
            approved: vec![],
            source: String::new(),
            adapter: serde_json::Value::Null,
        };
        c.normalize();
        let cases = vec![vec![Value::List(vec![Value::int(1), Value::int(2)])], vec![Value::List(vec![Value::Int("99999999999999999999999".into())])]];
        let (bytes, n) = encode_corpus(&c, &cases);
        assert_eq!(n, 1);
        assert_eq!(bytes.len(), 12 + 8 + 16);
        assert!(harness_source(&c).contains("bfa_m_f((const int64_t*)"));
    }
}
