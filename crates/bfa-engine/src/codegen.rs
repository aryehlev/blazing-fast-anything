//! Candidates and native builds.
//!
//! Assembly is the artifact and the only kernel language. A candidate is an
//! assembly file (`kernel.s`): BFA's own lowering writes one directly, a
//! developer or a model writes one by hand, and assembly-level search
//! (`crate::asm`) edits one. A build assembles it, assembles the adapter's
//! boundary glue (also assembly) and links the two into one shared library
//! that the adapter loads in place of the original. The toolchain only
//! assembles and links: nothing is compiled, and the instructions the lab
//! measures and verifies are exactly the instructions a port ships.

use crate::proc;
use crate::toolchain::Toolchain;
use bfa_core::hash::hash_parts;
use bfa_core::Contract;
use serde::{Deserialize, Serialize};
use std::path::{Path, PathBuf};
use std::process::Command;
use std::time::Duration;

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct Candidate {
    pub id: String,
    /// Who wrote it: `lowering`, `stub`, `user:<file>`, `ai:<model>`, `patch`,
    /// or `<origin>+asm:<edit>` for an assembly-level edit.
    pub origin: String,
    pub parent: Option<String>,
    /// The assembly.
    pub source: String,
    /// Contract fact ids the candidate declares it relies on.
    pub assumptions: Vec<String>,
    pub rationale: String,
}

impl Candidate {
    pub fn new(contract: &Contract, tc: &Toolchain, origin: &str, parent: Option<String>, source: String) -> Candidate {
        let id = hash_parts([contract.hash().as_bytes(), tc.fingerprint().as_bytes(), source.as_bytes()]);
        Candidate { id, origin: origin.into(), parent, source, assumptions: vec![], rationale: String::new() }
    }

    /// One line on who wrote the assembly; `lang` names the source language ("Python").
    pub fn provenance(&self, lang: &str) -> String {
        let (seed, edit) = match self.origin.split_once("+asm:") {
            Some((s, e)) => (s, Some(e)),
            None => (self.origin.as_str(), None),
        };
        let who = match seed {
            "lowering" => format!("Written by BFA's lowering of the {lang} function, straight to assembly"),
            "lowering:avx2" => format!("Written by BFA's lowering of the {lang} function, straight to AVX2 assembly"),
            "stub" => format!("A stub that hands every call back to {lang} (BFA_FALLBACK)"),
            "patch" => "Written as assembly".to_string(),
            o => match (o.strip_prefix("user:"), o.strip_prefix("ai:")) {
                (Some(file), _) => format!("Written by hand ({file})"),
                (_, Some(model)) => format!("Written by {model}"),
                _ => format!("Written as assembly ({o})"),
            },
        };
        match edit {
            Some(e) => format!("{who}, then edited at the assembly level ({e})"),
            None => who,
        }
    }

    pub fn short(&self) -> &str {
        &self.id[..8]
    }

    pub fn label(&self) -> String {
        format!("{} {}", self.short(), self.origin)
    }
}

/// A kernel that hands every call back to the original (BFA_FALLBACK): the
/// starting point for writing one by hand.
pub fn stub(contract: &Contract, arch: &str, os: &str) -> Result<String, anyhow::Error> {
    let macho = os == "macos";
    let sym = if macho { format!("_{}", contract.symbol) } else { contract.symbol.clone() };
    let (c, body) = match arch {
        "x86_64" => ("#", "\tmovl\t$1, %eax\n\tretq\n"),
        "aarch64" => ("//", "\tmov\tw0, #1\n\tret\n"),
        other => anyhow::bail!("no kernel ABI for {other}"),
    };
    let mut s = format!("{c} Write the kernel for {} here. It returns BFA_FALLBACK (1) for now, so the original always runs.\n", contract.function);
    s.push_str(&format!("\t.text\n\t.globl\t{sym}\n\t.p2align\t4\n"));
    if !macho {
        s.push_str(&format!("\t.type\t{sym},@function\n"));
    }
    s.push_str(&format!("{sym}:\n{body}"));
    if !macho {
        s.push_str(&format!("\t.size\t{sym}, .-{sym}\n\t.section\t.note.GNU-stack,\"\",@progbits\n"));
    }
    Ok(s)
}

/// Boundary glue supplied by the adapter: assembly, plus link flags.
#[derive(Clone, Debug, Default)]
pub struct Glue {
    pub source: String,
    pub ldflags: Vec<String>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct Built {
    pub dir: PathBuf,
    /// The extension: kernel + glue.
    pub lib: PathBuf,
    pub ext_name: String,
    /// The kernel alone, for the guard-page harness.
    pub kernel_lib: PathBuf,
    /// The assembly the kernel was assembled from.
    pub asm: PathBuf,
}

pub fn ext_name(c: &Candidate) -> String {
    format!("bfa_ext_{}", &c.id[..12])
}

fn step(cmd: &[String], cwd: &Path, log: &mut String) -> bool {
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

/// The command that assembles `file` into an object: the driver with no
/// flags, exactly as `bfa_native/build.py` runs it. A kernel that needs an
/// extension the assembler does not enable by default says so itself
/// (`.arch` / `.arch_extension` directives).
pub fn assemble_command(tc: &Toolchain, file: &str, out: &str) -> Vec<String> {
    vec![tc.cc.clone(), "-c".into(), file.into(), "-o".into(), out.into()]
}

/// The command that links objects into a shared library.
pub fn link_command(tc: &Toolchain, objs: &[&str], out: &str, ldflags: &[String]) -> Vec<String> {
    let mut cmd = vec![tc.cc.clone(), "-shared".into()];
    cmd.extend(objs.iter().map(|o| o.to_string()));
    cmd.extend(["-o".into(), out.into(), "-lm".into()]);
    cmd.extend(ldflags.iter().cloned());
    cmd
}

/// Build a candidate into `<store>/<id>/`. Returns the build log on failure.
pub fn build(c: &Candidate, contract: &Contract, tc: &Toolchain, glue: &Glue, store: &Path) -> Result<Built, String> {
    let dir = store.join(&c.id);
    let name = ext_name(c);
    let built =
        Built { dir: dir.clone(), lib: dir.join(format!("{name}.so")), ext_name: name.clone(), kernel_lib: dir.join("kernel.so"), asm: dir.join("kernel.s") };
    if dir.join("BUILD_OK").exists() && built.lib.exists() && built.kernel_lib.exists() {
        return Ok(built);
    }
    let _ = std::fs::create_dir_all(&dir);
    let mut log = String::new();
    let write = |p: &Path, s: &str| std::fs::write(p, s).map_err(|e| format!("writing {}: {e}", p.display()));
    write(&built.asm, &c.source)?;
    write(&dir.join("glue.s"), &glue.source)?;
    let lib = format!("{name}.so");
    let steps = [
        assemble_command(tc, "kernel.s", "kernel.o"),
        assemble_command(tc, "glue.s", "glue.o"),
        link_command(tc, &["kernel.o", "glue.o"], &lib, &glue.ldflags),
        link_command(tc, &["kernel.o"], "kernel.so", &[]),
    ];
    for cmd in &steps {
        if !step(cmd, &dir, &mut log) {
            return Err(log);
        }
    }
    // ABI check: the kernel symbol is defined and exported.
    match proc::capture("nm", &["-D", "--defined-only", &built.kernel_lib.display().to_string()]) {
        Some(syms)
            if !syms.lines().any(|l| l.split_whitespace().last().map(|s| s.trim_start_matches('_')) == Some(contract.symbol.trim_start_matches('_'))) =>
        {
            return Err(format!("{log}\nABI check failed: kernel.s does not define and export `{}`", contract.symbol));
        }
        _ => {}
    }
    let _ = std::fs::write(dir.join("build.log"), &log);
    let _ = std::fs::write(dir.join("BUILD_OK"), "");
    Ok(built)
}

/// Static throughput estimate from llvm-mca. Advisory only: hardware
/// measurements decide.
pub fn mca_summary(tc: &Toolchain, asm: &Path) -> Option<String> {
    let mca = tc.llvm_mca.as_ref()?;
    let mut c = Command::new(mca);
    c.arg("-mcpu=native").arg("-iterations=100").arg(asm);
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

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn provenance_names_who_wrote_the_assembly() {
        let c = |origin: &str| Candidate {
            id: "0".repeat(16),
            origin: origin.into(),
            parent: None,
            source: String::new(),
            assumptions: vec![],
            rationale: String::new(),
        };
        assert_eq!(c("lowering").provenance("Python"), "Written by BFA's lowering of the Python function, straight to assembly");
        assert_eq!(c("user:k.x86_64.s").provenance("Python"), "Written by hand (k.x86_64.s)");
        assert_eq!(
            c("lowering+asm:align-loops").provenance("Python"),
            "Written by BFA's lowering of the Python function, straight to assembly, then edited at the assembly level (align-loops)"
        );
        assert_eq!(c("ai:claude+asm:a+b").provenance("Python"), "Written by claude, then edited at the assembly level (a+b)");
    }
}
