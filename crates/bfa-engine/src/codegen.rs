//! Candidates and native code generation.
//!
//! Assembly is the artifact. A candidate is written as C, LLVM IR or
//! assembly; C and IR are compiled to assembly (`kernel.s`) first, and the
//! kernel object is always assembled from that file. So the instructions the
//! lab measures and verifies are exactly the instructions a port ships, and
//! assembly-level search (`crate::asm`) edits the same file. Each candidate
//! is linked with the adapter's boundary glue into one shared library that
//! the adapter loads in place of the original.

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
    /// Which generator produced it: `lowering`, `user:<file>`, `ai:<model>`,
    /// `flags`, or `<origin>+asm:<edit>` for an assembly-level edit.
    pub origin: String,
    pub parent: Option<String>,
    pub lang: SourceLang,
    pub source: String,
    pub flags: Vec<String>,
    /// Contract fact ids the candidate declares it relies on.
    pub assumptions: Vec<String>,
    pub rationale: String,
    /// For assembly derived from compiler output: the C/IR it was compiled from.
    #[serde(default)]
    pub upstream: Option<Upstream>,
}

/// The C or LLVM IR an assembly candidate was compiled from, before edits.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct Upstream {
    pub lang: SourceLang,
    pub source: String,
    pub flags: Vec<String>,
    pub origin: String,
}

impl Candidate {
    pub fn new(contract: &Contract, tc: &Toolchain, origin: &str, parent: Option<String>, lang: SourceLang, source: String, flags: Vec<String>) -> Candidate {
        let id = hash_parts([
            contract.hash().as_bytes(),
            tc.fingerprint().as_bytes(),
            format!("{lang:?}").as_bytes(),
            source.as_bytes(),
            flags.join(" ").as_bytes(),
        ]);
        Candidate { id, origin: origin.into(), parent, lang, source, flags, assumptions: vec![], rationale: String::new(), upstream: None }
    }

    /// The C/IR this candidate's assembly is compiled from: itself, or the
    /// upstream of an assembly edit. `None` for assembly written by hand or
    /// by a model.
    pub fn compiled_from(&self) -> Option<Upstream> {
        match self.lang {
            SourceLang::Asm => self.upstream.clone(),
            lang => Some(Upstream { lang, source: self.source.clone(), flags: self.flags.clone(), origin: self.origin.clone() }),
        }
    }

    /// One line on where the assembly came from.
    pub fn provenance(&self, tc: &Toolchain) -> String {
        match (self.lang, &self.upstream) {
            (SourceLang::Asm, Some(up)) => format!(
                "compiled from kernel.{} by {} with `{}`, then edited at the assembly level ({})",
                up.lang.ext(),
                tc.cc_version,
                up.flags.join(" "),
                self.origin.split_once("+asm:").map_or(self.origin.as_str(), |(_, e)| e)
            ),
            (SourceLang::Asm, None) => format!("written as assembly ({})", self.origin),
            (lang, _) => format!("compiled from kernel.{} by {} with `{}`", lang.ext(), tc.cc_version, self.flags.join(" ")),
        }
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
    "-ffast-math",
    "-Ofast",
    "-fassociative-math",
    "-freciprocal-math",
    "-funsafe-math-optimizations",
    "-ffinite-math-only",
    "-fno-signed-zeros",
    "-ffp-contract=fast",
    "-ffp-contract=on",
    "-fwrapv",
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
    /// The assembly the object was assembled from.
    pub asm: Option<PathBuf>,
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
    cflags(&c.flags, contract, tc)
}

/// Exact compile flags for optimization flags `flags`.
pub fn cflags(flags: &[String], contract: &Contract, tc: &Toolchain) -> Vec<String> {
    let mut f = vec!["-fPIC".to_string(), "-fvisibility=hidden".into()];
    f.extend(sanitize_flags(flags, contract));
    f.extend(tc.extra_cflags.iter().cloned());
    if contract.compare.is_exact() {
        f.push("-ffp-contract=off".into());
    }
    f
}

/// The compiler command that turns `file` (C or LLVM IR) into `out` assembly.
pub fn to_asm_command(tc: &Toolchain, lang: SourceLang, cflags: &[String], file: &str, out: &str) -> Vec<String> {
    let mut cmd = vec![tc.cc.clone()];
    if lang == SourceLang::C {
        cmd.push("-std=gnu11".into());
    }
    cmd.extend(cflags.iter().cloned());
    cmd.extend(["-fno-asynchronous-unwind-tables".into(), "-I.".into(), "-S".into(), file.into(), "-o".into(), out.into()]);
    cmd
}

/// The flags that matter when assembling: target selection (`-march`,
/// `-mcpu`, `-mavx2`, `--target`, ...). AArch64 assemblers reject
/// instructions the selected architecture lacks; the rest are C-only.
pub fn assembler_flags(cflags: &[String]) -> Vec<String> {
    cflags.iter().filter(|f| f.starts_with("-m") || f.starts_with("--target")).cloned().collect()
}

/// The command that assembles `file` into an object. `bfa_native/build.py`
/// runs the same command.
pub fn assemble_command(tc: &Toolchain, cflags: &[String], file: &str, out: &str) -> Vec<String> {
    let mut cmd = vec![tc.cc.clone()];
    cmd.extend(assembler_flags(cflags));
    cmd.extend(["-c".into(), file.into(), "-o".into(), out.into()]);
    cmd
}

/// Compile C or LLVM IR to assembly text in `dir` (a scratch directory: the
/// kernel header and source are written there). A port's audit uses it to
/// tell whether `kernel.s` is the compiler's output for its origin.
pub fn compile_to_asm(up: &Upstream, contract: &Contract, tc: &Toolchain, dir: &Path) -> Result<String, String> {
    if up.lang == SourceLang::Asm {
        return Ok(up.source.clone());
    }
    if up.lang == SourceLang::LlvmIr && !tc.is_clang {
        return Err("LLVM IR candidates need clang".into());
    }
    let _ = std::fs::create_dir_all(dir);
    std::fs::write(dir.join("bfa_kernel.h"), contract.header()).map_err(|e| e.to_string())?;
    // The same file names as a build, so the output is byte-identical.
    let file = format!("kernel.{}", up.lang.ext());
    std::fs::write(dir.join(&file), with_header(up.lang, &up.source)).map_err(|e| e.to_string())?;
    let mut log = String::new();
    let cmd = to_asm_command(tc, up.lang, &cflags(&up.flags, contract, tc), &file, "kernel.s");
    if !compile(&cmd, dir, &mut log) {
        return Err(log);
    }
    std::fs::read_to_string(dir.join("kernel.s")).map_err(|e| e.to_string())
}

pub fn with_header(lang: SourceLang, src: &str) -> String {
    if lang == SourceLang::C && !src.contains("bfa_kernel.h") {
        format!("#include \"bfa_kernel.h\"\n{src}")
    } else {
        src.to_string()
    }
}

/// Build a candidate into `<store>/<id>/`. Returns the build log on failure.
pub fn build(c: &Candidate, contract: &Contract, tc: &Toolchain, glue: &Glue, store: &Path) -> Result<Built, String> {
    let dir = store.join(&c.id);
    let name = ext_name(c);
    let lib = dir.join(format!("{name}.so"));
    let kernel_src = dir.join(format!("kernel.{}", c.lang.ext()));
    let kernel_obj = dir.join("kernel.o");
    let asm = dir.join("kernel.s");
    let built = Built {
        dir: dir.clone(),
        lib: lib.clone(),
        ext_name: name.clone(),
        kernel_src: kernel_src.clone(),
        kernel_obj: kernel_obj.clone(),
        asm: Some(asm.clone()),
    };
    if dir.join("BUILD_OK").exists() && lib.exists() {
        return Ok(fixup(built));
    }
    let _ = std::fs::create_dir_all(&dir);
    let mut log = String::new();
    let write = |p: &Path, s: &str| std::fs::write(p, s).map_err(|e| format!("writing {}: {e}", p.display()));
    write(&dir.join("bfa_kernel.h"), &contract.header())?;
    write(&kernel_src, &with_header(c.lang, &c.source))?;
    if let Some(up) = c.upstream.as_ref().filter(|_| c.lang == SourceLang::Asm) {
        // Kept beside the assembly: the sanitizer gate runs on it.
        write(&dir.join(format!("origin.{}", up.lang.ext())), &with_header(up.lang, &up.source))?;
    }
    write(&dir.join("glue.c"), &glue.source)?;
    let kflags = kernel_flags(c, contract, tc);
    let kfile = kernel_src.file_name().unwrap().to_string_lossy().to_string();

    // 1. assembly: the artifact (compile errors here include prototype mismatches: ABI check #1)
    if c.lang != SourceLang::Asm {
        if c.lang == SourceLang::LlvmIr && !tc.is_clang {
            return Err("LLVM IR candidates need clang".into());
        }
        if !compile(&to_asm_command(tc, c.lang, &kflags, &kfile, "kernel.s"), &dir, &mut log) {
            return Err(log);
        }
    }
    // 2. kernel object, assembled from kernel.s and nothing else
    if !compile(&assemble_command(tc, &kflags, "kernel.s", "kernel.o"), &dir, &mut log) {
        return Err(log);
    }
    // 3. glue object
    let mut cmd = vec![tc.cc.clone(), "-std=gnu11".into(), "-O2".into(), "-fPIC".into(), "-fvisibility=hidden".into(), "-I.".into()];
    cmd.extend(glue.cflags.iter().cloned());
    cmd.extend(["-c".into(), "glue.c".into(), "-o".into(), "glue.o".into()]);
    if !compile(&cmd, &dir, &mut log) {
        return Err(log);
    }
    // 4. link
    let mut cmd = vec![tc.cc.clone(), "-shared".into(), "kernel.o".into(), "glue.o".into(), "-o".into(), format!("{name}.so"), "-lm".into()];
    cmd.extend(glue.ldflags.iter().cloned());
    if !compile(&cmd, &dir, &mut log) {
        return Err(log);
    }
    // 5. ABI check #2: the kernel symbol is exported.
    match proc::capture("nm", &["-D", "--defined-only", &lib.display().to_string()]) {
        Some(syms) if !syms.lines().any(|l| l.split_whitespace().last() == Some(contract.symbol.as_str())) => {
            return Err(format!("{log}\nABI check failed: `{}` is not exported by the library", contract.symbol));
        }
        _ => {}
    }
    let _ = std::fs::write(dir.join("build.log"), &log);
    let _ = std::fs::write(dir.join("BUILD_OK"), "");
    Ok(fixup(built))
}

fn fixup(mut b: Built) -> Built {
    b.asm = b.asm.filter(|p| p.exists());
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
    let pick = |key: &str| out.stdout.lines().find(|l| l.trim_start().starts_with(key)).map(|l| l.trim().to_string());
    let parts: Vec<String> = ["Instructions:", "Total Cycles:", "IPC:", "Block RThroughput:"].iter().filter_map(|k| pick(k)).collect();
    (!parts.is_empty()).then(|| parts.join(", "))
}

/// The assembly file for a model prompt: whole when it fits in `max_lines`,
/// otherwise an excerpt of its instructions.
pub fn asm_listing(asm: &Path, max_lines: usize) -> Option<String> {
    let text = std::fs::read_to_string(asm).ok()?;
    if text.lines().count() <= max_lines {
        return Some(text.trim_end().to_string());
    }
    asm_excerpt(asm, max_lines)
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
