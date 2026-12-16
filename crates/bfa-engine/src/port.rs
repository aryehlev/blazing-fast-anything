//! Port packaging: a verified kernel ships as the assembly that was verified.
//!
//! ```text
//! bfa_native/
//!   __init__.py            runtime: checks the CPU, loads _build/<ext>, binds the original
//!   build.py               assembles every kernel (python3 bfa_native/build.py [--regen])
//!   kernels.json           manifest: flags, provenance, target (arch + ISA extensions)
//!   kernels/<symbol>/
//!     kernel.s             the kernel: the exact assembly that was verified, and what is built
//!     kernel.c | kernel.ll its origin when it was compiled (not built: `build.py --regen`
//!                          recompiles it to kernel.s after an edit)
//!     bfa_kernel.h         generated from the contract
//!     glue.c               generated boundary glue (type checks, guards, fallback)
//!     contract.json        the contract the kernel was verified against
//! <module>.py              + a marked hook block calling bfa_native.install
//! ```
//!
//! Generated files are regenerated during verification and must match, so an
//! edit can never weaken the glue's guards: only the kernel and its flags
//! are free. The target is recomputed from the assembly too: a port can
//! never claim to need fewer CPU features than its instructions may use.

use crate::codegen::{self, kernel_flags, Candidate, SourceLang, Upstream};
use crate::lab::{declared_assumptions, Lab};
use anyhow::{anyhow, bail, Context, Result};
use bfa_core::{Check, Contract};
use serde::{Deserialize, Serialize};
use std::path::Path;

pub const DIR: &str = "bfa_native";
pub const HOOK_BEGIN: &str = "# --- bfa:native";

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq)]
pub struct Manifest {
    pub version: u32,
    pub kernels: Vec<Kernel>,
}

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq)]
pub struct Kernel {
    pub function: String,
    pub module: String,
    pub qualname: String,
    /// Source file of the function, relative to the project root.
    pub file: String,
    pub symbol: String,
    /// Extension module name (`_` + symbol).
    pub ext: String,
    /// `kernels/<symbol>`
    pub dir: String,
    /// `kernel.s`: the kernel that is built and run.
    pub source: String,
    /// `kernel.c` or `kernel.ll` when `kernel.s` was compiled from one.
    #[serde(default)]
    pub origin: Option<String>,
    /// Where the assembly came from.
    #[serde(default)]
    pub provenance: String,
    /// Optimization flags chosen by the lab.
    pub flags: Vec<String>,
    /// Exact kernel compile flags (derived from `flags`; checked at verify).
    pub cflags: Vec<String>,
    /// The CPUs the kernel may run on; on any other the original runs.
    #[serde(default)]
    pub target: Target,
    pub contract_sha: String,
}

#[derive(Clone, Debug, Default, Serialize, Deserialize, PartialEq)]
pub struct Target {
    pub arch: String,
    /// `linux` or `macos`: assembly directives and symbol names differ.
    pub os: String,
    /// Instruction-set extensions the assembly may use (cpuinfo names).
    pub features: Vec<String>,
}

pub fn ext_for(c: &Contract) -> String {
    format!("_{}", c.symbol)
}

pub fn read_manifest(root: &Path) -> Option<Manifest> {
    serde_json::from_str(&std::fs::read_to_string(root.join(DIR).join("kernels.json")).ok()?).ok()
}

fn module_and_file(c: &Contract) -> Result<(String, String, String)> {
    let module = c.adapter.get("module").and_then(|m| m.as_str()).ok_or_else(|| anyhow!("contract has no module"))?.to_string();
    let qualname = c.adapter.get("qualname").and_then(|m| m.as_str()).ok_or_else(|| anyhow!("contract has no qualname"))?.to_string();
    Ok((module.clone(), qualname, module_file(&module)))
}

/// `pkg.mod` → `pkg/mod.py` (packages: `pkg/__init__.py` handled by caller).
pub fn module_file(module: &str) -> String {
    format!("{}.py", module.replace('.', "/"))
}

fn resolve_file(root: &Path, module: &str) -> String {
    let f = module_file(module);
    if root.join(&f).exists() {
        return f;
    }
    format!("{}/__init__.py", module.replace('.', "/"))
}

/// The ISA extensions `asm` may use, and how it relates to its origin.
/// Assembly that is the compiler's output for its origin (or the same
/// instructions reordered/realigned) needs what the flags enable; anything
/// else may use every extension of the CPU it was verified on.
pub fn requirements(lab: &Lab, contract: &Contract, asm: &str, origin: Option<&Upstream>, scratch: &Path) -> Result<(Vec<String>, String)> {
    let tc = &lab.tc;
    let Some(up) = origin else {
        return Ok((tc.features.clone(), "written as assembly, so it may use every extension this CPU has".into()));
    };
    let file = format!("kernel.{}", up.lang.ext());
    let compiled = codegen::compile_to_asm(up, contract, tc, scratch)
        .map_err(|log| anyhow!("{file} does not compile: {}", log.lines().filter(|l| l.contains("error")).take(3).collect::<Vec<_>>().join(" | ")))?;
    let by_flags = tc.required_features(&codegen::cflags(&up.flags, contract, tc))?;
    let body = crate::asm::strip_comment_header(asm);
    if body == compiled {
        Ok((by_flags, format!("the compiler's output for {file}")))
    } else if crate::asm::same_instructions(body, &compiled) {
        Ok((by_flags, format!("the compiler's output for {file} with instructions reordered or realigned")))
    } else {
        let mut all = by_flags;
        all.extend(tc.features.iter().cloned());
        all.sort();
        all.dedup();
        Ok((
            all,
            format!(
                "not the compiler's output for {file} (edited by hand, or {file} changed without `python3 {DIR}/build.py --regen`), so it may use every extension this CPU has"
            ),
        ))
    }
}

/// Insert the hook block into a module's source (idempotent).
pub fn add_hook(text: &str, hook: &str) -> String {
    if text.contains(HOOK_BEGIN) {
        return text.to_string();
    }
    let lines: Vec<&str> = text.split_inclusive('\n').collect();
    let main = lines.iter().rposition(|l| {
        let t = l.trim_end();
        t == "if __name__ == \"__main__\":" || t == "if __name__ == '__main__':"
    });
    let mut out = String::new();
    match main {
        Some(i) => {
            out.extend(lines[..i].iter().copied());
            out.push_str(hook);
            out.push('\n');
            out.extend(lines[i..].iter().copied());
        }
        None => {
            out.push_str(text);
            if !text.ends_with('\n') && !text.is_empty() {
                out.push('\n');
            }
            out.push('\n');
            out.push_str(hook);
        }
    }
    out
}

/// Write (or update) `bfa_native/` and the module hooks in a workspace.
pub fn write(ws: &Path, lab: &mut Lab, kernels: &[(Contract, Candidate)]) -> Result<Vec<String>> {
    let files = lab.call_raw("port_files", serde_json::json!({}), 60)?;
    let hook = files["hook"].as_str().ok_or_else(|| anyhow!("adapter has no port hook"))?.to_string();
    let dir = ws.join(DIR);
    std::fs::create_dir_all(&dir)?;
    for name in ["__init__.py", "build.py"] {
        let text = files["files"][name].as_str().ok_or_else(|| anyhow!("adapter port file {name} missing"))?;
        std::fs::write(dir.join(name), text)?;
    }
    std::fs::write(dir.join(".gitignore"), "_build/\n")?;
    let mut manifest = read_manifest(ws).unwrap_or(Manifest { version: 1, kernels: vec![] });
    let mut touched = vec![];
    for (contract, cand) in kernels {
        let (module, qualname, _) = module_and_file(contract)?;
        let file = resolve_file(ws, &module);
        let ext = ext_for(contract);
        let kdir = format!("kernels/{}", contract.symbol);
        let abs = dir.join(&kdir);
        std::fs::create_dir_all(&abs)?;
        // The kernel is the assembly the lab built and verified, byte for byte.
        let asm = lab.assembly(contract, cand)?;
        let origin = cand.compiled_from();
        let scratch = lab.state.join("port").join(&contract.symbol);
        let (features, _) = requirements(lab, contract, &asm, origin.as_ref(), &scratch)?;
        let provenance = cand.provenance(&lab.tc);
        let c = crate::asm::comment(&lab.tc.arch);
        let mut header = format!(
            "{c} bfa: the kernel for {} on {} ({}). This file is what was verified and what\n{c} bfa: bfa_native/build.py assembles. {provenance}.\n",
            contract.function,
            lab.tc.arch,
            if features.is_empty() { "baseline ISA".to_string() } else { features.join(" ") },
        );
        let declared = declared_assumptions(&asm);
        let undeclared: Vec<&String> = cand.assumptions.iter().filter(|a| !declared.contains(a)).collect();
        if !undeclared.is_empty() {
            header.push_str(&format!("{c} bfa:assumes {}\n", undeclared.iter().map(|s| s.as_str()).collect::<Vec<_>>().join(", ")));
        }
        std::fs::write(abs.join("kernel.s"), header + &asm)?;
        for stale in ["kernel.c", "kernel.ll"] {
            let _ = std::fs::remove_file(abs.join(stale));
        }
        let origin_name = origin.as_ref().map(|up| format!("kernel.{}", up.lang.ext()));
        if let (Some(up), Some(name)) = (&origin, &origin_name) {
            std::fs::write(abs.join(name), codegen::with_header(up.lang, &up.source))?;
        }
        std::fs::write(abs.join("bfa_kernel.h"), contract.header())?;
        std::fs::write(abs.join("glue.c"), lab.glue(contract, &ext)?.source)?;
        std::fs::write(abs.join("contract.json"), serde_json::to_string_pretty(contract)? + "\n")?;
        let entry = Kernel {
            function: contract.function.clone(),
            module,
            qualname,
            file: file.clone(),
            symbol: contract.symbol.clone(),
            ext,
            dir: kdir,
            source: "kernel.s".into(),
            origin: origin_name,
            provenance,
            flags: cand.flags.clone(),
            cflags: kernel_flags(cand, contract, &lab.tc),
            target: Target { arch: lab.tc.arch.clone(), os: lab.tc.os.clone(), features },
            contract_sha: contract.hash(),
        };
        manifest.kernels.retain(|k| k.function != entry.function);
        manifest.kernels.push(entry);
        let path = ws.join(&file);
        let text = std::fs::read_to_string(&path).with_context(|| format!("reading {}", path.display()))?;
        std::fs::write(&path, add_hook(&text, &hook))?;
        touched.push(file);
    }
    manifest.kernels.sort_by(|a, b| a.function.cmp(&b.function));
    std::fs::write(dir.join("kernels.json"), serde_json::to_string_pretty(&manifest)? + "\n")?;
    Ok(touched)
}

/// A kernel taken from a port patch, ready for the lab gates.
pub struct Audited {
    pub kernel: Kernel,
    pub lang: SourceLang,
    pub source: String,
    /// The C/IR `kernel.s` was compiled from, if the port has one.
    pub origin: Option<Upstream>,
}

/// Check that a port's generated files are exactly what BFA generates for
/// the snapshot's current contracts. `lab` must be rooted at the original.
pub fn audit(trial: &Path, lab: &mut Lab) -> Result<(Vec<Check>, Vec<Audited>)> {
    let Some(m) = read_manifest(trial) else {
        bail!("{DIR}/kernels.json is missing or invalid");
    };
    let mut checks = vec![];
    let mut out = vec![];
    for k in &m.kernels {
        let name = format!("kernel {} generated files", k.function);
        let mut problems = vec![];
        let contract = match lab.contract(&k.function) {
            Ok(c) => c,
            Err(e) => {
                checks.push(Check::fail(name, format!("no contract for {}: {e:#}", k.function)));
                continue;
            }
        };
        let base = trial.join(DIR).join(&k.dir);
        let read = |f: &str| std::fs::read_to_string(base.join(f)).unwrap_or_default();
        let ext = ext_for(&contract);
        if k.ext != ext || k.symbol != contract.symbol || k.dir != format!("kernels/{}", contract.symbol) {
            problems.push(format!("names do not match the contract (expected ext {ext})"));
        }
        if let Ok((module, qualname, _)) = module_and_file(&contract) {
            if k.module != module || k.qualname != qualname || k.file != resolve_file(trial, &module) {
                problems.push("module/file/qualname do not match the function".into());
            }
        }
        if read("bfa_kernel.h") != contract.header() {
            problems.push("bfa_kernel.h differs from the contract header".into());
        }
        match lab.glue(&contract, &ext) {
            Ok(g) if read("glue.c") == g.source => {}
            Ok(_) => problems.push("glue.c differs from the generated boundary glue".into()),
            Err(e) => problems.push(format!("cannot regenerate glue: {e:#}")),
        }
        let source = read(&k.source);
        if k.source != "kernel.s" || source.is_empty() {
            problems.push(format!(
                "the kernel must be assembly, kernel.s (found {:?}): assembly is what is verified and shipped; keep C as the origin and run `python3 {DIR}/build.py --regen`",
                k.source
            ));
        }
        let origin = match &k.origin {
            None => None,
            Some(f) => match SourceLang::from_path(Path::new(f)) {
                Some(lang @ (SourceLang::C | SourceLang::LlvmIr)) if !read(f).is_empty() => {
                    Some(Upstream { lang, source: read(f), flags: k.flags.clone(), origin: format!("patch:{f}") })
                }
                _ => {
                    problems.push(format!("origin {f} is missing or not .c/.ll"));
                    None
                }
            },
        };
        let cand = Candidate::new(&contract, &lab.tc, "patch", None, SourceLang::Asm, source.clone(), k.flags.clone());
        if kernel_flags(&cand, &contract, &lab.tc) != k.cflags {
            problems
                .push(format!("cflags differ from the flags BFA derives from {:?} (unsafe flags are removed unless a float tolerance is approved)", k.flags));
        }
        if (k.target.arch.as_str(), k.target.os.as_str()) != (lab.tc.arch.as_str(), lab.tc.os.as_str()) {
            problems.push(format!(
                "kernel.s is for {}/{} but this machine is {}/{}: assembly can only be verified on the platform it is for",
                k.target.arch, k.target.os, lab.tc.arch, lab.tc.os
            ));
        }
        let mut relation = String::new();
        if problems.is_empty() {
            let scratch = lab.state.join("port-audit").join(&contract.symbol);
            match requirements(lab, &contract, &source, origin.as_ref(), &scratch) {
                Ok((need, rel)) => {
                    let missing: Vec<&String> = need.iter().filter(|f| !k.target.features.contains(f)).collect();
                    if !missing.is_empty() {
                        problems.push(format!("target.features must include {missing:?}: kernel.s is {rel}"));
                    }
                    relation = rel;
                }
                Err(e) => problems.push(format!("{e:#}")),
            }
        }
        if problems.is_empty() {
            out.push(Audited { kernel: k.clone(), lang: SourceLang::Asm, source, origin });
        }
        checks.push(if problems.is_empty() {
            Check::pass(
                name,
                format!(
                    "header, glue, names and flags match what BFA generates; kernel.s is {relation}; runs on {}/{} CPUs with {}",
                    k.target.arch,
                    k.target.os,
                    if k.target.features.is_empty() { "the baseline ISA".to_string() } else { k.target.features.join(" ") }
                ),
            )
        } else {
            Check::fail(name, problems.join("; "))
        });
    }
    Ok((checks, out))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn hook_goes_before_main_guard() {
        let t = "def f():\n    pass\n\nif __name__ == \"__main__\":\n    f()\n";
        let out = add_hook(t, "# --- bfa:native x\n# --- end bfa:native ---\n");
        let hook = out.find("bfa:native").unwrap();
        assert!(hook < out.find("if __name__").unwrap());
        assert_eq!(add_hook(&out, "# --- bfa:native y\n"), out);
        let t2 = "def f():\n    pass";
        assert!(add_hook(t2, "# --- bfa:native x\n").ends_with("# --- bfa:native x\n"));
    }
}
