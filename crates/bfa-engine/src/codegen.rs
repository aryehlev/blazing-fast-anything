//! Candidates and native code generation.
//!
//! BFA does not ship its own compiler backend: candidates are C, LLVM IR or
//! assembly, and the system compiler/assembler turns them into machine code.
//! Each candidate is linked together with the adapter's boundary glue into a
//! single shared library that the adapter loads in place of the original.

use crate::proc;
use crate::toolchain::Toolchain;
use bfa_core::hash::hash_parts;
use bfa_core::Contract;
use serde::{Deserialize, Serialize};
use std::path::{Path, PathBuf};
use std::process::Command;
use std::time::Duration;

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum SourceLang {
    C,
    Asm,
    #[serde(rename = "llvm-ir")]
    LlvmIr,
}

impl SourceLang {
    pub fn ext(self) -> &'static str {
        match self {
            SourceLang::C => "c",
            SourceLang::Asm => "s",
            SourceLang::LlvmIr => "ll",
        }
    }

    pub fn from_path(p: &Path) -> Option<SourceLang> {
        match p.extension()?.to_str()? {
            "c" | "h" => Some(SourceLang::C),
            "s" | "S" | "asm" => Some(SourceLang::Asm),
            "ll" => Some(SourceLang::LlvmIr),
            _ => None,
        }
    }
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct Candidate {
    pub id: String,
    /// Which generator produced it: `lowering`, `user:<file>`, `ai:<model>`, `flags`.
    pub origin: String,
    pub parent: Option<String>,
    pub lang: SourceLang,
    pub source: String,
    pub flags: Vec<String>,
    /// Contract fact ids the candidate declares it relies on.
    pub assumptions: Vec<String>,
    pub rationale: String,
}

impl Candidate {
    pub fn new(
        contract: &Contract,
        tc: &Toolchain,
        origin: &str,
        parent: Option<String>,
        lang: SourceLang,
        source: String,
        flags: Vec<String>,
    ) -> Candidate {
        let id = hash_parts([
            contract.hash().as_bytes(),
            tc.fingerprint().as_bytes(),
            format!("{lang:?}").as_bytes(),
            source.as_bytes(),
            flags.join(" ").as_bytes(),
        ]);
        Candidate { id, origin: origin.into(), parent, lang, source, flags, assumptions: vec![], rationale: String::new() }
    }

    pub fn short(&self) -> &str {
        &self.id[..8]
    }

    pub fn label(&self) -> String {
        format!("{} {} [{}]", self.short(), self.origin, self.flags.join(" "))
    }
}

/// Flags that change floating-point or overflow semantics. They are only
/// allowed when the developer approved a float tolerance in the contract.
pub const UNSAFE_FLAGS: &[&str] = &[
    "-ffast-math", "-Ofast", "-fassociative-math", "-freciprocal-math", "-funsafe-math-optimizations",
    "-ffinite-math-only", "-fno-signed-zeros", "-ffp-contract=fast", "-ffp-contract=on", "-fwrapv",
    "-fno-trapping-math",
];

/// The compiler-optimizer search space, cheapest and safest first. Each entry
/// replaces the candidate's flags; `{target}` expands to the target-CPU flags.
pub const FLAG_SPACE: &[&[&str]] = &[
    &["-O2"],
    &["-O3"],
    &["-O2", "{target}"],
    &["-O3", "{target}"],
    &["-O3", "{target}", "-funroll-loops"],
    &["-O3", "{target}", "-fno-math-errno"],
    &["-O3", "{target}", "-funroll-loops", "-fno-math-errno", "-fomit-frame-pointer"],
];

/// Extra entries considered only with a developer-approved float tolerance.
pub const TOLERANT_FLAG_SPACE: &[&[&str]] = &[&["-O3", "{target}", "-ffp-contract=fast", "-fassociative-math", "-fno-signed-zeros", "-fno-trapping-math"]];

pub fn expand_flags(set: &[&str], tc: &Toolchain) -> Vec<String> {
    let mut out = vec![];
    for f in set {
        if *f == "{target}" {
            out.extend(tc.target_flags());
        } else {
            out.push(f.to_string());
        }
    }
    out
}

/// Remove semantics-changing flags unless the contract allows tolerance.
pub fn sanitize_flags(flags: &[String], contract: &Contract) -> Vec<String> {
    if !contract.compare.is_exact() {
        return flags.to_vec();
    }
    flags.iter().filter(|f| !UNSAFE_FLAGS.contains(&f.as_str())).cloned().collect()
}

/// Boundary glue supplied by the adapter.
#[derive(Clone, Debug, Default)]
pub struct Glue {
    pub source: String,
    pub cflags: Vec<String>,
    pub ldflags: Vec<String>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct Built {
    pub dir: PathBuf,
    pub lib: PathBuf,
    pub ext_name: String,
    pub kernel_src: PathBuf,
    pub kernel_obj: PathBuf,
    pub asm: Option<PathBuf>,
    pub ir: Option<PathBuf>,
}

pub fn ext_name(c: &Candidate) -> String {
    format!("bfa_ext_{}", &c.id[..12])
}

fn compile(cmd: &[String], cwd: &Path, log: &mut String) -> bool {
    let (prog, args) = cmd.split_first().unwrap();
    let mut c = Command::new(prog);
    c.args(args).current_dir(cwd);
    log.push_str(&format!("$ {}\n", cmd.join(" ")));
    match proc::run(c, Duration::from_secs(180)) {
        Ok(out) => {
            log.push_str(&out.stderr);
            out.ok()
        }
        Err(e) => {
            log.push_str(&format!("{e}\n"));
            false
        }
    }
}

/// Kernel compile flags: candidate flags, then the non-negotiable ones.
pub fn kernel_flags(c: &Candidate, contract: &Contract, tc: &Toolchain) -> Vec<String> {
    let mut f = vec!["-fPIC".to_string(), "-fvisibility=hidden".into(), "-g".into()];
    f.extend(sanitize_flags(&c.flags, contract));
    f.extend(tc.extra_cflags.iter().cloned());
    if contract.compare.is_exact() {
        f.push("-ffp-contract=off".into());
    }
    f
}

/// Build a candidate into `<store>/<id>/`. Returns the build log on failure.
pub fn build(c: &Candidate, contract: &Contract, tc: &Toolchain, glue: &Glue, store: &Path) -> Result<Built, String> {
    let dir = store.join(&c.id);
    let name = ext_name(c);
    let lib = dir.join(format!("{name}.so"));
    let kernel_src = dir.join(format!("kernel.{}", c.lang.ext()));
    let kernel_obj = dir.join("kernel.o");
    let asm = dir.join("kernel.s");
    let ir = dir.join("kernel.ll");
    let built = Built {
        dir: dir.clone(),
        lib: lib.clone(),
        ext_name: name.clone(),
        kernel_src: kernel_src.clone(),
        kernel_obj: kernel_obj.clone(),
        asm: Some(asm.clone()),
        ir: (c.lang != SourceLang::Asm).then(|| ir.clone()),
    };
    if dir.join("BUILD_OK").exists() && lib.exists() {
        return Ok(fixup(built));
    }
    let _ = std::fs::create_dir_all(&dir);
    let mut log = String::new();
    let write = |p: &Path, s: &str| std::fs::write(p, s).map_err(|e| format!("writing {}: {e}", p.display()));
    write(&dir.join("bfa_kernel.h"), &contract.header())?;
    let mut src = c.source.clone();
    if c.lang == SourceLang::C && !src.contains("bfa_kernel.h") {
        src = format!("#include \"bfa_kernel.h\"\n{src}");
    }
    write(&kernel_src, &src)?;
    write(&dir.join("glue.c"), &glue.source)?;
    let kflags = kernel_flags(c, contract, tc);
    let kfile = kernel_src.file_name().unwrap().to_string_lossy().to_string();

    // 1. kernel object (compile errors here include prototype mismatches: ABI check #1)
    let mut cmd = vec![tc.cc.clone()];
    if c.lang == SourceLang::C {
        cmd.push("-std=gnu11".into());
    }
    if c.lang == SourceLang::LlvmIr && !tc.is_clang {
        return Err("LLVM IR candidates need clang".into());
    }
    cmd.extend(kflags.iter().cloned());
    cmd.extend(["-I.".into(), "-c".into(), kfile.clone(), "-o".into(), "kernel.o".into()]);
    if !compile(&cmd, &dir, &mut log) {
        return Err(log);
    }
    // 2. glue object
    let mut cmd = vec![tc.cc.clone(), "-std=gnu11".into(), "-O2".into(), "-fPIC".into(), "-fvisibility=hidden".into(), "-I.".into()];
    cmd.extend(glue.cflags.iter().cloned());
    cmd.extend(["-c".into(), "glue.c".into(), "-o".into(), "glue.o".into()]);
    if !compile(&cmd, &dir, &mut log) {
        return Err(log);
    }
    // 3. link
    let mut cmd = vec![tc.cc.clone(), "-shared".into(), "kernel.o".into(), "glue.o".into(), "-o".into(), format!("{name}.so"), "-lm".into()];
    cmd.extend(glue.ldflags.iter().cloned());
    if !compile(&cmd, &dir, &mut log) {
        return Err(log);
    }
    // 4. ABI check #2: the kernel symbol is exported.
    match proc::capture("nm", &["-D", "--defined-only", &lib.display().to_string()]) {
        Some(syms) if !syms.lines().any(|l| l.split_whitespace().last() == Some(contract.symbol.as_str())) => {
            return Err(format!("{log}\nABI check failed: `{}` is not exported by the library", contract.symbol));
        }
        _ => {}
    }
    // 5. human/AI-readable artifacts
    if c.lang == SourceLang::C {
        let mut s = vec![tc.cc.clone(), "-std=gnu11".into()];
        s.extend(kflags.iter().filter(|f| *f != "-g").cloned());
        s.extend(["-I.".into(), "-S".into(), kfile.clone(), "-o".into(), "kernel.s".into(), "-fno-asynchronous-unwind-tables".into()]);
        let mut scratch = String::new();
        compile(&s, &dir, &mut scratch);
        if tc.is_clang {
            let mut s = vec![tc.cc.clone(), "-std=gnu11".into()];
            s.extend(kflags.iter().filter(|f| *f != "-g").cloned());
            s.extend(["-I.".into(), "-S".into(), "-emit-llvm".into(), kfile, "-o".into(), "kernel.ll".into()]);
            compile(&s, &dir, &mut scratch);
        }
    }
    let _ = std::fs::write(dir.join("build.log"), &log);
    let _ = std::fs::write(dir.join("BUILD_OK"), "");
    Ok(fixup(built))
}

fn fixup(mut b: Built) -> Built {
    b.asm = b.asm.filter(|p| p.exists());
    b.ir = b.ir.filter(|p| p.exists());
    b
}

/// Static throughput estimate from llvm-mca. Advisory only: hardware
/// measurements decide.
pub fn mca_summary(tc: &Toolchain, asm: &Path) -> Option<String> {
    let mca = tc.llvm_mca.as_ref()?;
    let cpu = if tc.target_cpu == "native" { "native".to_string() } else { tc.target_cpu.clone() };
    let mut c = Command::new(mca);
    c.arg(format!("-mcpu={cpu}")).arg("-iterations=100").arg(asm);
    let out = proc::run(c, Duration::from_secs(30)).ok()?;
    if !out.ok() {
        return None;
    }
    let pick = |key: &str| {
        out.stdout.lines().find(|l| l.trim_start().starts_with(key)).map(|l| l.trim().to_string())
    };
    let parts: Vec<String> = ["Instructions:", "Total Cycles:", "IPC:", "Block RThroughput:"]
        .iter()
        .filter_map(|k| pick(k))
        .collect();
    (!parts.is_empty()).then(|| parts.join(", "))
}

/// Short assembly excerpt (the kernel's own instructions, no directives).
pub fn asm_excerpt(asm: &Path, max_lines: usize) -> Option<String> {
    let text = std::fs::read_to_string(asm).ok()?;
    let lines: Vec<&str> = text
        .lines()
        .filter(|l| {
            let t = l.trim_start();
            !(t.starts_with('.') && !t.contains(':')) && !t.starts_with('#') && !t.is_empty()
        })
        .collect();
    let mut s = lines.iter().take(max_lines).copied().collect::<Vec<_>>().join("\n");
    if lines.len() > max_lines {
        s.push_str(&format!("\n… ({} more lines)", lines.len() - max_lines));
    }
    Some(s)
}
