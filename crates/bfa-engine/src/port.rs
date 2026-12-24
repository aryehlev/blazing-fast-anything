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
//!     function.txt         the function as it read then (with its hook block, if that is inside it)
//! <module>.py              + a marked hook block calling bfa_native.install
//! ```
//!
//! A kernel stands for one text of its function. Every runtime compares the
//! function it is about to replace with that text (or with what it compiled
//! to), so a function edited after the port runs its own code until it is
//! ported again.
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
use std::collections::BTreeMap;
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

/// The `bfa:native` hook blocks of a file, without their indentation.
pub fn hook_blocks(text: &str) -> Vec<String> {
    let mut out: Vec<String> = vec![];
    let mut open = false;
    for l in text.lines() {
        if !open && l.contains(HOOK_BEGIN) {
            open = true;
            out.push(String::new());
        }
        if open {
            let block = out.last_mut().expect("a block is open");
            block.push_str(l.trim());
            block.push('\n');
            open = !l.contains(HOOK_END);
        }
    }
    out.sort();
    out
}

/// Is `new` the file `old` with nothing but hook blocks added? A hook at the
/// end of a file that had no final newline has to end its last line first.
pub fn only_adds_hooks(old: &str, new: &str) -> bool {
    let (old, new) = (strip_hook(old), strip_hook(new));
    new == old || (!old.is_empty() && !old.ends_with('\n') && new.strip_suffix('\n') == Some(old.as_str()))
}
/// Manifest version 5: kernels and glue are assembly, `function.txt` says
/// which text of the function each kernel stands for, and `contract.json` what
/// else it takes for granted. What the runtime files and the glue ask of each
/// other belongs to the version too.
pub const VERSION: u32 = 5;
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

impl Kernel {
    /// The manifest is a file of the project: nothing it names is outside of
    /// the project.
    fn has_plain_names(&self) -> bool {
        [&self.file, &self.dir, &self.source].iter().all(|p| Path::new(p).components().all(|c| matches!(c, std::path::Component::Normal(_))))
    }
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
    let file = c.adapter.get("file").and_then(|m| m.as_str()).ok_or_else(|| anyhow!("contract has no file"))?.to_string();
    Ok((module, qualname, file))
}

/// Is this Python's `if __name__ == "__main__":`? What is below it runs only in the script that is started
/// (bfa_capture.py uses the same rule).
fn starts_program(line: &str) -> bool {
    let words: String = line.split_whitespace().collect();
    line.starts_with("if")
        && ["if", "if("].iter().any(|open| {
            ["\"", "'"].iter().any(|q| {
                let close = if open.len() > 2 { ")" } else { "" };
                words.starts_with(&format!("{open}__name__=={q}__main__{q}{close}:"))
            })
        })
}

/// Insert the hook block into a module's source (idempotent).
pub fn add_hook(text: &str, hook: &str) -> String {
    if text.contains(HOOK_BEGIN) {
        return text.to_string();
    }
    let lines: Vec<&str> = text.split_inclusive('\n').collect();
    let main = lines.iter().rposition(|l| starts_program(l));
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

/// One ported function in its file.
struct Hooked {
    /// The file with the function's hook.
    text: String,
    /// The function as it reads there (`function.txt`).
    function: String,
    /// More files for the kernel's directory: how the port recognizes the
    /// function's compiled code (`code.txt`), where it cannot read its text.
    files: BTreeMap<String, String>,
}

fn place_hook(lab: &mut Lab, text: &str, hook: &str, contract: &Contract, kernel: &Kernel) -> Result<Hooked> {
    // An adapter that places its own hook (or edits the module in another
    // way) says so; Python's goes before `if __name__ == "__main__":`.
    if !lab.adapter.has("port_hook") {
        let up = "../".repeat(kernel.file.matches('/').count());
        let text = add_hook(&strip_hook(text), &hook.replace("{up}", &up));
        return Ok(Hooked { text, function: contract.source.clone(), files: BTreeMap::new() });
    }
    let args = serde_json::json!({"text": text, "hook": hook, "contract": contract, "file": kernel.file, "target": kernel.target});
    let r = lab.call_raw("port_hook", args, 900)?;
    Ok(Hooked {
        text: r["text"].as_str().ok_or_else(|| anyhow!("port_hook returned no text"))?.to_string(),
        function: r["function"].as_str().unwrap_or(&contract.source).to_string(),
        files: serde_json::from_value(r["files"].clone()).unwrap_or_default(),
    })
}

/// Does this line of a kernel make `symbol` visible to the linker? Where a
/// port is assembled into the user's own program (the `static_kernel`
/// capability: Rust), its kernel does not: only the glue next to it calls it,
/// and the program may hold another version of the same function's kernel.
fn exports(line: &str, symbol: &str) -> bool {
    let mut words = line.split_whitespace();
    matches!(words.next(), Some(".globl" | ".global")) && words.next().is_some_and(|w| w.strip_prefix('_').unwrap_or(w) == symbol)
}

/// A contract as JSON without the places in the file its adapter notes
/// (`line`, `end_line`, `line_map`, ...): an edit above a function moves it
/// without changing it.
fn without_lines(text: &str) -> Option<serde_json::Value> {
    fn drop_lines(v: &mut serde_json::Value) {
        match v {
            serde_json::Value::Object(m) => {
                m.retain(|k, _| k != "line" && k != "line_map" && !k.ends_with("_line"));
                m.values_mut().for_each(drop_lines);
            }
            serde_json::Value::Array(xs) => xs.iter_mut().for_each(drop_lines),
            _ => {}
        }
    }
    let mut v = serde_json::from_str(text).ok()?;
    drop_lines(&mut v);
    Some(v)
}

/// Does the kernel in `base` (`bfa_native/kernels/<symbol>`) stand for the
/// function as it is now, constants included?
fn is_current(base: &Path, now: &Contract) -> bool {
    let read = |f: &str| std::fs::read_to_string(base.join(f)).unwrap_or_default();
    let want = serde_json::to_string(now).unwrap_or_default();
    strip_hook(&read("function.txt")) == now.source && without_lines(&read("contract.json")) == without_lines(&want)
}

/// Does the project at `root` run a kernel for the function already, on this
/// kind of machine and as the function is now?
pub fn is_ported(root: &Path, now: &Contract, arch: &str, os: &str) -> bool {
    read_manifest(root).filter(|m| m.version == VERSION).is_some_and(|m| {
        let ours = |k: &&Kernel| k.function == now.function && (k.target.arch.as_str(), k.target.os.as_str()) == (arch, os);
        m.kernels.iter().find(ours).is_some_and(|k| is_current(&root.join(DIR).join(&k.dir), now))
    })
}

/// Remove the hooks from the files of these kernels. Another version's hooks
/// may not fit this version's runtime; kernels that stay get new ones.
fn unhook(ws: &Path, kernels: &[Kernel]) -> Result<()> {
    for k in kernels.iter().filter(|k| k.has_plain_names()) {
        let path = ws.join(&k.file);
        if let Ok(text) = std::fs::read_to_string(&path) {
            std::fs::write(path, strip_hook(&text))?;
        }
    }
    Ok(())
}

/// Write (or update) `bfa_native/` and the hooks in a workspace. Kernels
/// ported earlier stay: one whose function is as it was gets the glue and hook
/// of this version, one whose function changed is left alone (the function
/// runs its own code). Returns notes about the kernels that had to go.
pub fn write(ws: &Path, lab: &mut Lab, kernels: &[(Contract, Candidate)]) -> Result<Vec<String>> {
    let files = lab.call_raw("port_files", serde_json::json!({}), 60)?;
    let hook = files["hook"].as_str().ok_or_else(|| anyhow!("adapter has no port hook"))?.to_string();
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
    std::fs::write(dir.join(".gitignore"), "_build/\n__pycache__/\n")?;
    let (mut jobs, mut notes) = (vec![], vec![]);
    let mut manifest = Manifest { version: VERSION, kernels: vec![] };
    for (contract, cand) in kernels {
        let (module, qualname, file) = module_and_file(contract)?;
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
        let entry = Kernel {
            function: contract.function.clone(),
            file,
            module,
            qualname,
            symbol: contract.symbol.clone(),
            ext: ext_for(contract),
            dir: format!("kernels/{}", contract.symbol),
            source: "kernel.s".into(),
            provenance,
            target: Target { arch: lab.tc.arch.clone(), os: lab.tc.os.clone(), features },
            contract_sha: contract.hash(),
        };
        let private = lab.adapter.has("static_kernel");
        let asm: String = asm.split_inclusive('\n').filter(|l| !private || !exports(l, &contract.symbol)).collect();
        jobs.push((contract.clone(), entry, header + &asm));
    }
    let earlier = read_manifest(ws).unwrap_or(Manifest { version: VERSION, kernels: vec![] });
    let shas: BTreeMap<String, String> = earlier.kernels.iter().map(|k| (k.function.clone(), k.contract_sha.clone())).collect();
    if earlier.version != VERSION {
        unhook(ws, &earlier.kernels)?;
    }
    for k in earlier.kernels {
        if !k.has_plain_names() {
            continue;
        }
        let base = dir.join(&k.dir);
        if let Some((_, new, _)) = jobs.iter().find(|(c, _, _)| c.function == k.function) {
            if new.dir != k.dir {
                let _ = std::fs::remove_dir_all(&base); // its symbol names what the function was
            }
            continue;
        }
        let read = |f: &str| std::fs::read_to_string(base.join(f)).unwrap_or_default();
        let contract = lab.contract(&k.function).ok();
        // Another version of BFA wrote its own kind of contract: the
        // function's text says whether the kernel is still for it.
        let source = |text: &str| serde_json::from_str::<serde_json::Value>(text).ok().and_then(|v| v["source"].as_str().map(str::to_string));
        let current = contract.filter(|c| match earlier.version {
            VERSION => is_current(&base, c),
            _ => k.symbol == c.symbol && k.source == "kernel.s" && source(&read("contract.json")).as_ref() == Some(&c.source),
        });
        let here = (k.target.arch.as_str(), k.target.os.as_str()) == (lab.tc.arch.as_str(), lab.tc.os.as_str());
        match current {
            // A kernel for another kind of machine cannot be verified with other glue here.
            Some(c) if here || lab.glue_for(&c, &k.ext, &k.target.arch, &k.target.os).is_ok_and(|g| g.source == read("glue.s")) => {
                let kernel = read("kernel.s");
                jobs.push((c.clone(), Kernel { contract_sha: c.hash(), ..k }, kernel));
            }
            None if earlier.version == VERSION => manifest.kernels.push(k),
            _ => {
                notes.push(format!(
                    "{}: its kernel was made by another version of BFA and cannot be kept: port it again{}",
                    k.function,
                    if here { String::new() } else { format!(" on {}/{}", k.target.arch, k.target.os) }
                ));
                let _ = std::fs::remove_dir_all(&base);
            }
        }
    }
    // The audit places the hooks again, in this order.
    jobs.sort_by(|a, b| a.0.function.cmp(&b.0.function));
    for (contract, mut k, kernel) in jobs {
        let abs = dir.join(&k.dir);
        std::fs::create_dir_all(&abs)?;
        std::fs::write(abs.join("kernel.s"), kernel)?;
        for stale in NOT_PORT_FILES {
            let _ = std::fs::remove_file(abs.join(stale));
        }
        std::fs::write(abs.join("glue.s"), lab.glue_for(&contract, &k.ext, &k.target.arch, &k.target.os)?.source)?;
        // A contract that differs only in line numbers stays as it was: hooks move what follows
        // them, and porting again should change nothing that is the same.
        let text = serde_json::to_string_pretty(&contract)? + "\n";
        let was = std::fs::read_to_string(abs.join("contract.json")).unwrap_or_default();
        match shas.get(&k.function) {
            Some(sha) if without_lines(&was) == without_lines(&text) => k.contract_sha = sha.clone(),
            _ => std::fs::write(abs.join("contract.json"), text)?,
        }
        let path = ws.join(&k.file);
        let text = std::fs::read_to_string(&path).with_context(|| format!("reading {}", path.display()))?;
        let hooked = place_hook(lab, &text, &hook, &contract, &k)?;
        std::fs::write(&path, hooked.text)?;
        std::fs::write(abs.join("function.txt"), hooked.function)?;
        for (name, text) in &hooked.files {
            std::fs::write(abs.join(name), text)?;
        }
        manifest.kernels.push(k);
    }
    manifest.kernels.sort_by(|a, b| a.function.cmp(&b.function));
    std::fs::write(dir.join("kernels.json"), serde_json::to_string_pretty(&manifest)? + "\n")?;
    Ok(notes)
}

/// A kernel taken from a port patch, ready for the lab gates.
pub struct Audited {
    pub kernel: Kernel,
    /// The assembly of `kernel.s`.
    pub source: String,
}

/// Do two directories hold the same files?
fn same_files(a: &Path, b: &Path) -> bool {
    let list = |d: &Path| -> Option<BTreeMap<std::ffi::OsString, Vec<u8>>> {
        std::fs::read_dir(d).ok()?.map(|e| e.ok().and_then(|e| Some((e.file_name(), std::fs::read(e.path()).ok()?)))).collect()
    };
    list(a).is_some_and(|x| Some(x) == list(b))
}

/// Check that a port's generated files and hooks are exactly what BFA
/// generates for the snapshot's current contracts. `lab` must be rooted at
/// the original, `orig`; `focus` are the functions this port is about. The
/// manifest may list others, ported earlier: their files are checked the same
/// way, and the gates run again for a kernel the patch changes.
pub fn audit(orig: &Path, trial: &Path, lab: &mut Lab, focus: &[String]) -> Result<(Vec<Check>, Vec<Audited>)> {
    let Some(m) = read_manifest(trial) else {
        bail!("{DIR}/kernels.json is missing or invalid");
    };
    if m.version != VERSION {
        bail!("{DIR}/kernels.json is version {}; this BFA writes version {VERSION}: port the functions again", m.version);
    }
    let before = read_manifest(orig).map(|m| m.kernels).unwrap_or_default();
    let mut checks = vec![];
    let mut out = vec![];
    let mut hooked: BTreeMap<String, Vec<(Contract, &Kernel)>> = BTreeMap::new();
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
        let (base, old) = (trial.join(DIR).join(&k.dir), orig.join(DIR).join(&k.dir));
        let read = |f: &str| std::fs::read_to_string(base.join(f)).unwrap_or_default();
        let new = focus.contains(&k.function);
        let contract = match lab.contract(&k.function) {
            Ok(c) if new || is_current(&base, &c) => c,
            Err(e) if new => {
                checks.push(Check::fail(name, format!("no contract for {}: {e:#}", k.function)));
                continue;
            }
            _ => {
                // Ported earlier; the function (or a constant it uses) changed or went since.
                checks.push(if before.contains(k) && same_files(&old, &base) {
                    Check::pass(name, "the function changed after its kernel was verified: it runs its own code until it is ported again")
                } else {
                    Check::fail(name, "the kernel is not for the function as it is now, and the function is not in focus: port it with --focus")
                });
                continue;
            }
        };
        let mut problems = vec![];
        let ext = ext_for(&contract);
        if k.ext != ext || k.symbol != contract.symbol || k.dir != format!("kernels/{}", contract.symbol) {
            problems.push(format!("names do not match the contract (expected ext {ext})"));
        }
        if let Ok((module, qualname, file)) = module_and_file(&contract) {
            if k.module != module || k.qualname != qualname || k.file != file {
                problems.push("module/file/qualname do not match the function".into());
            }
        }
        // What the runtimes hold a function against before they replace it.
        if !is_current(&base, &contract) {
            problems.push("contract.json and function.txt are not the function's current contract and source".into());
        }
        match lab.glue_for(&contract, &ext, &k.target.arch, &k.target.os) {
            Ok(g) if read("glue.s") == g.source => {}
            Ok(_) => problems.push("glue.s differs from the generated boundary glue".into()),
            Err(e) => problems.push(format!("cannot regenerate glue: {e:#}")),
        }
        let mut source = read(&k.source);
        if k.source != "kernel.s" || source.is_empty() {
            problems.push(format!("the kernel must be assembly, kernel.s (found {:?}): assembly is what is verified and shipped", k.source));
        }
        for other in NOT_PORT_FILES {
            if base.join(other).exists() {
                problems.push(format!("{other} is not part of a port: the kernel and the glue are assembly (kernel.s, glue.s); edit kernel.s directly"));
            }
        }
        // Verified when it was ported, and the same since: no need to again.
        let same = |f: &str| std::fs::read(old.join(f)).ok().is_some_and(|b| Some(b) == std::fs::read(base.join(f)).ok());
        let verified = !new && same("kernel.s") && same("glue.s");
        let here = (k.target.arch.as_str(), k.target.os.as_str()) == (lab.tc.arch.as_str(), lab.tc.os.as_str());
        let uses = if !here {
            if !verified {
                problems.push(format!(
                    "kernel.s is for {}/{} but this machine is {}/{}: assembly can only be verified on the platform it is for",
                    k.target.arch, k.target.os, lab.tc.arch, lab.tc.os
                ));
            }
            "the instructions it was verified with there".to_string()
        } else {
            match lab.tc.check_isa(&source) {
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
            }
        };
        if lab.adapter.has("static_kernel") {
            if source.lines().any(|l| exports(l, &contract.symbol)) {
                problems.push(format!("kernel.s must not export {} (.globl): only the glue in the same program calls it", contract.symbol));
            }
            // The lab loads it as a library of its own.
            source = format!("\t.globl\t{}{}\n{source}", if k.target.os == "macos" { "_" } else { "" }, contract.symbol);
        }
        hooked.entry(k.file.clone()).or_default().push((contract, k));
        if problems.is_empty() && !verified {
            out.push(Audited { kernel: k.clone(), source });
        }
        checks.push(if problems.is_empty() {
            Check::pass(
                name,
                format!(
                    "glue.s and the names match what BFA generates{}; the instructions of kernel.s use {uses}; it runs on {}/{} CPUs with {}",
                    if verified { "; kernel.s is as it was when it was verified" } else { "" },
                    k.target.arch,
                    k.target.os,
                    if k.target.features.is_empty() { "the baseline ISA".to_string() } else { k.target.features.join(" ") }
                ),
            )
        } else {
            if !new {
                problems.push(format!("it was ported earlier: port it again (--focus {})", k.function));
            }
            Check::fail(name, problems.join("; "))
        });
    }
    // In a compiled language the hook holds checks of its own (casts, the function's text).
    let hook = files["hook"].as_str().unwrap_or_default();
    for (file, kernels) in &hooked {
        let old = std::fs::read_to_string(orig.join(file)).unwrap_or_default();
        let new = std::fs::read_to_string(trial.join(file)).unwrap_or_default();
        let mut want = if only_adds_hooks(&old, &new) { old } else { strip_hook(&new) };
        let mut differ = vec![];
        for (contract, k) in kernels {
            let h = place_hook(lab, &want, hook, contract, k)?;
            want = h.text;
            let base = trial.join(DIR).join(&k.dir);
            let is = |f: &str, text: &str| std::fs::read_to_string(base.join(f)).is_ok_and(|t| t == text);
            if !is("function.txt", &h.function) || !h.files.iter().all(|(f, text)| is(f, text)) {
                differ.push(format!("function.txt{} of {}", h.files.keys().map(|f| format!(" or {f}")).collect::<String>(), contract.function));
            }
        }
        if hook_blocks(&want) != hook_blocks(&new) {
            differ.push("the bfa:native blocks".into());
        }
        let name = format!("hooks in {file}");
        checks.push(if differ.is_empty() {
            Check::pass(name, "the bfa:native blocks are what BFA generates")
        } else {
            Check::fail(name, format!("{} are not what BFA generates: only kernel.s may be edited", differ.join(", ")))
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
    fn the_line_that_starts_a_program_is_found_however_it_is_written() {
        for line in [
            "if __name__ == \"__main__\":\n",
            "if __name__=='__main__': main()\n",
            "if (__name__ == \"__main__\"):  # start\n",
            "if(__name__==\"__main__\"):\r\n",
            "if  __name__  ==  '__main__' :\n",
        ] {
            assert!(starts_program(line), "{line:?}");
            let text = format!("def f():\n    pass\n\n{line}    f()\n");
            let out = add_hook(&text, "# --- bfa:native x\n# --- end bfa:native ---\n");
            assert!(out.ends_with(&format!("# --- end bfa:native ---\n\n{line}    f()\n")), "{out}");
        }
        for line in
            ["    if __name__ == \"__main__\":\n", "# if __name__ == \"__main__\":\n", "if __name__ == \"__mp_main__\":\n", "if name == \"__main__\":\n"]
        {
            assert!(!starts_program(line), "{line:?}");
        }
    }

    #[test]
    fn a_contract_is_compared_without_its_lines() {
        let a = r#"{"source": "f", "adapter": {"line": 3, "end_line": 9, "line_map": {"1": 3}, "c": [{"body_line": 4, "x": 1}]}}"#;
        let b = r#"{"source": "f", "adapter": {"line": 5, "end_line": 11, "line_map": {"1": 5}, "c": [{"body_line": 6, "x": 1}]}}"#;
        assert_eq!(without_lines(a), without_lines(b));
        assert_ne!(without_lines(a), without_lines(&b.replace("\"x\": 1", "\"x\": 2")));
        assert_ne!(without_lines(a), without_lines(&b.replace("\"f\"", "\"g\"")));
    }

    #[test]
    fn hook_blocks_are_compared_without_indentation_and_order() {
        let a = "x\n  // --- bfa:native f\n  if f2() {\n  // --- end bfa:native ---\ny\n// --- bfa:native g\n// --- end bfa:native ---\n";
        let b = "// --- bfa:native g\n// --- end bfa:native ---\n// --- bfa:native f\nif f2() {\n// --- end bfa:native ---\n";
        assert_eq!(hook_blocks(a), hook_blocks(b));
        assert_eq!(hook_blocks(a).len(), 2);
        assert_ne!(hook_blocks(a), hook_blocks(&b.replace("f2()", "f3()")));
    }

    #[test]
    fn hooks_of_another_version_are_removed_inside_the_project_only() {
        let dir = std::env::temp_dir().join(format!("bfa-unhook-{}", std::process::id()));
        std::fs::create_dir_all(dir.join("ws")).unwrap();
        let hooked = "f()\n\n# --- bfa:native x\nold()\n# --- end bfa:native ---\n";
        let kernel = |file: &str| Kernel {
            function: "k.f".into(),
            module: "k".into(),
            qualname: "f".into(),
            file: file.into(),
            symbol: "bfa_k_f".into(),
            ext: "_bfa_k_f".into(),
            dir: "kernels/bfa_k_f".into(),
            source: "kernel.s".into(),
            provenance: String::new(),
            target: Target::default(),
            contract_sha: String::new(),
        };
        for f in ["ws/k.py", "outside.py"] {
            std::fs::write(dir.join(f), hooked).unwrap();
        }
        unhook(&dir.join("ws"), &[kernel("k.py"), kernel("../outside.py"), kernel("gone.py")]).unwrap();
        assert_eq!(std::fs::read_to_string(dir.join("ws/k.py")).unwrap(), "f()\n");
        assert_eq!(std::fs::read_to_string(dir.join("outside.py")).unwrap(), hooked);
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn the_line_that_exports_a_kernel_is_found() {
        assert!(exports("\t.globl\tbfa_f", "bfa_f") && exports(".global _bfa_f # macOS", "bfa_f"));
        assert!(!exports("\t.globl\tbfa_f2", "bfa_f") && !exports("bfa_f:", "bfa_f"));
    }

    #[test]
    fn every_hook_block_is_stripped() {
        let orig = "import x\n\nfn f() {\n    body\n}\n";
        let hooked = "import x\n\n// --- bfa:native decl\nextern f2;\n// --- end bfa:native ---\n\nfn f() {\n\n    // --- bfa:native call\n    if f2() { return }\n    // --- end bfa:native ---\n    body\n}\n";
        assert_eq!(strip_hook(hooked), orig);
        // An unterminated block is left alone.
        let open = "a\n// --- bfa:native\nb\n";
        assert_eq!(strip_hook(open), open);
        assert!(only_adds_hooks(orig, hooked));
        // A hook after a last line without a newline had to end that line.
        assert!(only_adds_hooks("f()", "f()\n\n# --- bfa:native x\n# --- end bfa:native ---\n"));
        assert!(!only_adds_hooks("f()\n", "f()\n\n"));
        assert!(!only_adds_hooks("f()", "g()\n\n# --- bfa:native x\n# --- end bfa:native ---\n"));
        // A body edit is still a difference.
        assert_ne!(strip_hook(&hooked.replace("body", "other")), orig);
    }
}
