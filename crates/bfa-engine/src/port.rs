//! Port packaging: a verified kernel becomes reviewable source in the patch.
//!
//! ```text
//! bfa_native/
//!   __init__.py            runtime: loads _build/<ext>, binds the original
//!   build.py               compiles every kernel (python3 bfa_native/build.py)
//!   kernels.json           manifest
//!   kernels/<symbol>/
//!     kernel.c | .s | .ll  the kernel (the only hand-editable file)
//!     bfa_kernel.h         generated from the contract
//!     glue.c               generated boundary glue (type checks, guards, fallback)
//!     contract.json        the contract the kernel was verified against
//! <module>.py              + a marked hook block calling bfa_native.install
//! ```
//!
//! Generated files are regenerated during verification and must match, so an
//! edit can never weaken the glue's guards: only the kernel and its flags
//! are free.

use crate::codegen::{kernel_flags, Candidate, SourceLang};
use crate::lab::Lab;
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
    /// `kernel.c`, `kernel.s` or `kernel.ll`
    pub source: String,
    /// Optimization flags chosen by the lab.
    pub flags: Vec<String>,
    /// Exact kernel compile flags (derived from `flags`; checked at verify).
    pub cflags: Vec<String>,
    pub contract_sha: String,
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
        let src_name = format!("kernel.{}", cand.lang.ext());
        let abs = dir.join(&kdir);
        std::fs::create_dir_all(&abs)?;
        let mut src = cand.source.clone();
        if cand.lang == SourceLang::C && !src.contains("bfa_kernel.h") {
            src = format!("#include \"bfa_kernel.h\"\n{src}");
        }
        std::fs::write(abs.join(&src_name), src)?;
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
            source: src_name,
            flags: cand.flags.clone(),
            cflags: kernel_flags(cand, contract, &lab.tc),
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
        let lang = SourceLang::from_path(Path::new(&k.source));
        let source = read(&k.source);
        match lang {
            Some(l) if !source.is_empty() => {
                let cand = Candidate::new(&contract, &lab.tc, "patch", None, l, source.clone(), k.flags.clone());
                if kernel_flags(&cand, &contract, &lab.tc) != k.cflags {
                    problems.push(format!(
                        "cflags differ from the flags BFA derives from {:?} (unsafe flags are removed unless a float tolerance is approved)",
                        k.flags
                    ));
                }
                if problems.is_empty() {
                    out.push(Audited { kernel: k.clone(), lang: l, source });
                }
            }
            _ => problems.push(format!("kernel source {} is missing or not .c/.s/.ll", k.source)),
        }
        checks.push(if problems.is_empty() {
            Check::pass(name, "header, glue, names and flags match what BFA generates")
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
