//! Port packaging: a verified kernel ships as the assembly that was verified.
//!
//! ```text
//! bfa_native/
//!   __init__.py            runtime: checks the CPU, loads _build/<ext>, binds the original
//!   build.py               assembles every kernel (python3 bfa_native/build.py)
//!   kernels.json           manifest: provenance, target (arch, OS, ISA extensions)
//!   kernels/<symbol>/
//!     kernel.s             the kernel: the exact assembly that was verified, and what is built
//!     glue.s               generated boundary glue, also assembly (type checks, guards, fallback)
//!     contract.json        the contract the kernel was verified against
//! <module>.py              + a marked hook block calling bfa_native.install
//! ```
//!
//! There is no C anywhere in a port: both files are assembly, and building
//! one is two `cc -c` calls and a link. The glue is regenerated during
//! verification and must match, so an edit can never weaken its guards: only
//! `kernel.s` is free. The target is recomputed from the assembly's own
//! instructions too: a port can never claim to need fewer CPU features than
//! it uses.

use crate::codegen::Candidate;
use crate::lab::{declared_assumptions, Lab};
use anyhow::{anyhow, bail, Context, Result};
use bfa_core::{Check, Contract};
use serde::{Deserialize, Serialize};
use std::path::Path;

pub const DIR: &str = "bfa_native";
/// Hooks are delimited by these markers, whatever the comment syntax.
pub const HOOK_BEGIN: &str = "--- bfa:native";
pub const HOOK_END: &str = "--- end bfa:native ---";

/// The text without its `bfa:native` hook blocks (each with the blank line
/// before it), so a file that differs only by hooks compares equal. A
/// language whose functions cannot be replaced from outside puts one block
/// in each ported function and one where declarations go; the others use a
/// single block.
pub fn strip_hook(text: &str) -> String {
    let lines: Vec<&str> = text.split_inclusive('\n').collect();
    let mut out = String::with_capacity(text.len());
    let mut i = 0;
    while i < lines.len() {
        let end = lines[i].contains(HOOK_BEGIN).then(|| lines[i..].iter().position(|l| l.contains(HOOK_END)).map(|e| e + i)).flatten();
        match end {
            Some(e) => {
                if i > 0 && lines[i - 1].trim().is_empty() && out.ends_with(lines[i - 1]) {
                    out.truncate(out.len() - lines[i - 1].len());
                }
                i = e + 1;
            }
            None => {
                out.push_str(lines[i]);
                i += 1;
            }
        }
    }
    out
}
/// Manifest version 2: kernels and glue are both assembly.
pub const VERSION: u32 = 2;
/// The runtime files of `bfa_native/` the adapter ships (unchanged), and the
/// one that builds the kernels.
fn runtime_files(files: &serde_json::Value) -> (Vec<(String, String)>, String) {
    let list = files["files"].as_object().map(|m| m.iter().filter_map(|(k, v)| Some((k.clone(), v.as_str()?.to_string()))).collect()).unwrap_or_default();
    (list, files["build"].as_str().unwrap_or("build.py").to_string())
}
/// Files an earlier port layout had and this one must not.
const NOT_PORT_FILES: [&str; 4] = ["kernel.c", "kernel.ll", "glue.c", "bfa_kernel.h"];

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
    /// Where the assembly came from.
    #[serde(default)]
    pub provenance: String,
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
    /// Instruction-set extensions the assembly uses (cpuinfo names): read
    /// from its instructions, see [`crate::isa`].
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
    // Adapters other than Python's name the file themselves.
    let file = c.adapter.get("file").and_then(|f| f.as_str()).map_or_else(|| module_file(&module), str::to_string);
    Ok((module.clone(), qualname, file))
}

/// `pkg.mod` → `pkg/mod.py` (packages: `pkg/__init__.py` handled by caller).
pub fn module_file(module: &str) -> String {
    format!("{}.py", module.replace('.', "/"))
}

fn resolve_file(root: &Path, module: &str, file: &str) -> String {
    if !file.ends_with(".py") || root.join(file).exists() {
        return file.to_string();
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
    // An adapter that places its own hook (or edits the module in another
    // way) says so; Python's goes before `if __name__ == "__main__":`.
    let adapter_hook = lab.adapter.info["capabilities"].as_array().is_some_and(|c| c.iter().any(|x| x == "port_hook"));
    let dir = ws.join(DIR);
    std::fs::create_dir_all(&dir)?;
    let (runtime, build) = runtime_files(&files);
    if runtime.is_empty() {
        bail!("the adapter ships no port runtime");
    }
    for (name, text) in &runtime {
        let p = dir.join(name);
        if let Some(parent) = p.parent() {
            std::fs::create_dir_all(parent)?;
        }
        std::fs::write(p, text)?;
    }
    std::fs::write(dir.join(".gitignore"), "_build/\n")?;
    let mut manifest = read_manifest(ws).filter(|m| m.version == VERSION).unwrap_or(Manifest { version: VERSION, kernels: vec![] });
    let mut touched = vec![];
    for (contract, cand) in kernels {
        let (module, qualname, file) = module_and_file(contract)?;
        let file = resolve_file(ws, &module, &file);
        let ext = ext_for(contract);
        let kdir = format!("kernels/{}", contract.symbol);
        let abs = dir.join(&kdir);
        std::fs::create_dir_all(&abs)?;
        // The kernel is the assembly the lab verified, byte for byte.
        let asm = &cand.source;
        let (features, _) = lab.tc.check_isa(asm).map_err(|e| anyhow!("{}: {e}", contract.function))?;
        let provenance = cand.provenance(crate::adapter::display_name(&contract.language));
        let c = crate::asm::comment(&lab.tc.arch);
        let mut header = format!(
            "{c} bfa: the kernel for {} on {}/{}, needing {}.\n{c} bfa: This file is what was verified and what bfa_native/{build} assembles.\n{c} bfa: {provenance}.\n",
            contract.function,
            lab.tc.arch,
            lab.tc.os,
            if features.is_empty() { "only the baseline instruction set".to_string() } else { features.join(" ") },
        );
        for line in contract.abi(&lab.tc.arch, &lab.tc.os).lines() {
            header.push_str(&format!("{c} {line}\n"));
        }
        let declared = declared_assumptions(asm);
        let undeclared: Vec<&String> = cand.assumptions.iter().filter(|a| !declared.contains(a)).collect();
        if !undeclared.is_empty() {
            header.push_str(&format!("{c} bfa:assumes {}\n", undeclared.iter().map(|s| s.as_str()).collect::<Vec<_>>().join(", ")));
        }
        std::fs::write(abs.join("kernel.s"), header + asm)?;
        for stale in NOT_PORT_FILES {
            let _ = std::fs::remove_file(abs.join(stale));
        }
        std::fs::write(abs.join("glue.s"), lab.glue(contract, &ext)?.source)?;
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
            provenance,
            target: Target { arch: lab.tc.arch.clone(), os: lab.tc.os.clone(), features },
            contract_sha: contract.hash(),
        };
        manifest.kernels.retain(|k| k.function != entry.function);
        manifest.kernels.push(entry);
        let path = ws.join(&file);
        let text = std::fs::read_to_string(&path).with_context(|| format!("reading {}", path.display()))?;
        let hooked = if adapter_hook {
            let r = lab.call_raw("port_hook", serde_json::json!({"text": text, "hook": hook, "contract": contract, "file": file}), 60)?;
            r["text"].as_str().ok_or_else(|| anyhow!("port_hook returned no text"))?.to_string()
        } else {
            add_hook(&text, &hook)
        };
        std::fs::write(&path, hooked)?;
        touched.push(file);
    }
    manifest.kernels.sort_by(|a, b| a.function.cmp(&b.function));
    std::fs::write(dir.join("kernels.json"), serde_json::to_string_pretty(&manifest)? + "\n")?;
    Ok(touched)
}

/// A kernel taken from a port patch, ready for the lab gates.
pub struct Audited {
    pub kernel: Kernel,
    /// The assembly of `kernel.s`.
    pub source: String,
}

/// Check that a port's generated files are exactly what BFA generates for
/// the snapshot's current contracts. `lab` must be rooted at the original.
pub fn audit(trial: &Path, lab: &mut Lab) -> Result<(Vec<Check>, Vec<Audited>)> {
    let Some(m) = read_manifest(trial) else {
        bail!("{DIR}/kernels.json is missing or invalid");
    };
    if m.version != VERSION {
        bail!("{DIR}/kernels.json is version {}; this BFA writes version {VERSION} (assembly kernel and glue): regenerate the port", m.version);
    }
    let mut checks = vec![];
    let mut out = vec![];
    // The runtime decides which CPUs run a kernel: it must be BFA's.
    let files = lab.call_raw("port_files", serde_json::json!({}), 60)?;
    let (runtime, _) = runtime_files(&files);
    let mut problems = vec![];
    for (name, want) in &runtime {
        if std::fs::read_to_string(trial.join(DIR).join(name)).unwrap_or_default() != *want {
            problems.push(format!("{name} differs from the runtime BFA generates"));
        }
    }
    checks.push(if problems.is_empty() {
        Check::pass("port runtime", format!("{} are what BFA generates", runtime.iter().map(|(n, _)| n.as_str()).collect::<Vec<_>>().join(" and ")))
    } else {
        Check::fail("port runtime", problems.join("; "))
    });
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
        if let Ok((module, qualname, file)) = module_and_file(&contract) {
            if k.module != module || k.qualname != qualname || k.file != resolve_file(trial, &module, &file) {
                problems.push("module/file/qualname do not match the function".into());
            }
        }
        match lab.glue(&contract, &ext) {
            Ok(g) if read("glue.s") == g.source => {}
            Ok(_) => problems.push("glue.s differs from the generated boundary glue".into()),
            Err(e) => problems.push(format!("cannot regenerate glue: {e:#}")),
        }
        let source = read(&k.source);
        if k.source != "kernel.s" || source.is_empty() {
            problems.push(format!("the kernel must be assembly, kernel.s (found {:?}): assembly is what is verified and shipped", k.source));
        }
        for other in NOT_PORT_FILES {
            if base.join(other).exists() {
                problems.push(format!("{other} is not part of a port: the kernel and the glue are assembly (kernel.s, glue.s); edit kernel.s directly"));
            }
        }
        if (k.target.arch.as_str(), k.target.os.as_str()) != (lab.tc.arch.as_str(), lab.tc.os.as_str()) {
            problems.push(format!(
                "kernel.s is for {}/{} but this machine is {}/{}: assembly can only be verified on the platform it is for",
                k.target.arch, k.target.os, lab.tc.arch, lab.tc.os
            ));
        }
        let uses = match lab.tc.check_isa(&source) {
            Ok((need, uses)) => {
                let missing: Vec<&String> = need.iter().filter(|f| !k.target.features.contains(f)).collect();
                if !missing.is_empty() {
                    problems.push(format!("target.features must include {missing:?}: the instructions of kernel.s use {uses}"));
                }
                uses
            }
            Err(why) => {
                problems.push(format!("kernel.s cannot run here: {why}"));
                String::new()
            }
        };
        if problems.is_empty() {
            out.push(Audited { kernel: k.clone(), source });
        }
        checks.push(if problems.is_empty() {
            Check::pass(
                name,
                format!(
                    "glue.s and the names match what BFA generates; the instructions of kernel.s use {uses}; it runs on {}/{} CPUs with {}",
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

    #[test]
    fn every_hook_block_is_stripped() {
        let orig = "import x\n\nfn f() {\n    body\n}\n";
        let hooked = "import x\n\n// --- bfa:native decl\nextern f2;\n// --- end bfa:native ---\n\nfn f() {\n\n    // --- bfa:native call\n    if f2() { return }\n    // --- end bfa:native ---\n    body\n}\n";
        assert_eq!(strip_hook(hooked), orig);
        // An unterminated block is left alone.
        let open = "a\n// --- bfa:native\nb\n";
        assert_eq!(strip_hook(open), open);
        // A body edit is still a difference.
        assert_ne!(strip_hook(&hooked.replace("body", "other")), orig);
    }
}
