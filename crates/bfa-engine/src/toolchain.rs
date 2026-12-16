//! Toolchain and hardware-target detection.
//!
//! A native target is more than an architecture: OS, ABI, CPU model and the
//! instruction-set features actually present all matter. They are recorded in
//! every report and folded into every cache key, so a kernel tuned for one CPU
//! is never silently reused on another.

use crate::config::TargetCfg;
use crate::proc;
use anyhow::{bail, Result};
use serde::Serialize;
use std::path::Path;
use std::process::Command;
use std::time::Duration;

#[derive(Debug, Clone, Serialize)]
pub struct Toolchain {
    pub cc: String,
    pub cc_version: String,
    pub is_clang: bool,
    pub triple: String,
    pub arch: String,
    pub os: String,
    pub cpu_model: String,
    pub cpu_count: usize,
    /// ISA features relevant to vectorization (subset of what the CPU reports).
    pub features: Vec<String>,
    /// Requested target CPU (`native` or a named CPU).
    pub target_cpu: String,
    pub extra_cflags: Vec<String>,
    /// Compiler with a working ASan/UBSan runtime, if any.
    pub sanitizer_cc: Option<String>,
    pub llvm_mca: Option<String>,
}

const X86_FEATURES: &[&str] = &[
    "sse4_1", "sse4_2", "popcnt", "avx", "avx2", "fma", "bmi1", "bmi2", "f16c", "avx512f", "avx512dq",
    "avx512bw", "avx512vl", "avx512_vnni", "avx512_bf16", "avx_vnni", "sha_ni", "vaes", "vpclmulqdq",
];
const ARM_FEATURES: &[&str] = &[
    "asimd", "asimdhp", "asimddp", "sve", "sve2", "sha2", "sha3", "crc32", "atomics", "fphp", "i8mm", "bf16",
];

fn cpu_info() -> (String, Vec<String>) {
    let text = std::fs::read_to_string("/proc/cpuinfo").unwrap_or_default();
    let mut model = String::new();
    let mut flags: Vec<String> = vec![];
    for line in text.lines() {
        let (k, v) = match line.split_once(':') {
            Some((k, v)) => (k.trim(), v.trim()),
            None => continue,
        };
        if model.is_empty() && (k == "model name" || k == "Model" || k == "CPU part") {
            model = v.to_string();
        }
        if flags.is_empty() && (k == "flags" || k == "Features") {
            flags = v.split_whitespace().map(str::to_string).collect();
        }
    }
    if model.is_empty() {
        model = proc::capture("sysctl", &["-n", "machdep.cpu.brand_string"]).unwrap_or_else(|| "unknown".into());
    }
    let wanted: Vec<&str> = X86_FEATURES.iter().chain(ARM_FEATURES).copied().collect();
    let mut feats: Vec<String> = flags.into_iter().filter(|f| wanted.contains(&f.as_str())).collect();
    if feats.is_empty() && std::env::consts::ARCH == "aarch64" {
        feats.push("asimd".into()); // NEON is mandatory on AArch64
    }
    (model, feats)
}

fn probe_sanitizers(cc: &str, dir: &Path) -> bool {
    let src = dir.join("san_probe.c");
    let exe = dir.join("san_probe");
    if std::fs::write(&src, "#include <stdlib.h>\nint main(void){int*p=malloc(8);p[0]=1;int r=p[0]-1;free(p);return r;}\n").is_err() {
        return false;
    }
    let mut c = Command::new(cc);
    c.args(["-fsanitize=address,undefined", "-fno-sanitize-recover=all", "-O1"]).arg(&src).arg("-o").arg(&exe);
    let ok = proc::run(c, Duration::from_secs(60)).is_ok_and(|o| o.ok());
    ok && proc::run(Command::new(&exe), Duration::from_secs(30)).is_ok_and(|o| o.ok())
}

impl Toolchain {
    pub fn detect(cfg: &TargetCfg, work: &Path) -> Result<Toolchain> {
        std::fs::create_dir_all(work)?;
        let mut tried = vec![];
        let mut cc = None;
        for cand in [cfg.compiler.as_str(), "clang", "gcc", "cc"] {
            if cand.is_empty() || tried.contains(&cand) {
                continue;
            }
            tried.push(cand);
            if let Some(v) = proc::capture(cand, &["--version"]) {
                cc = Some((cand.to_string(), v.lines().next().unwrap_or("").to_string()));
                break;
            }
        }
        let Some((cc, cc_version)) = cc else { bail!("no C compiler found (tried {tried:?}); install clang") };
        let is_clang = cc_version.contains("clang");
        let triple = proc::capture(&cc, &["-dumpmachine"]).unwrap_or_else(|| "unknown".into());
        let (cpu_model, features) = cpu_info();
        let sanitizer_cc = [cc.as_str(), "clang", "gcc"]
            .into_iter()
            .find(|c| probe_sanitizers(c, work))
            .map(str::to_string);
        let llvm_mca = ["llvm-mca", "llvm-mca-18", "llvm-mca-17"]
            .into_iter()
            .find(|m| proc::capture(m, &["--version"]).is_some())
            .map(str::to_string);
        Ok(Toolchain {
            cc,
            cc_version,
            is_clang,
            triple,
            arch: std::env::consts::ARCH.to_string(),
            os: std::env::consts::OS.to_string(),
            cpu_model,
            cpu_count: std::thread::available_parallelism().map_or(1, |n| n.get()),
            features,
            target_cpu: cfg.cpu.clone(),
            extra_cflags: cfg.extra_cflags.clone(),
            sanitizer_cc,
            llvm_mca,
        })
    }

    /// Flags selecting the target CPU.
    pub fn target_flags(&self) -> Vec<String> {
        let cpu = &self.target_cpu;
        if self.arch == "x86_64" {
            vec![format!("-march={cpu}")]
        } else {
            vec![format!("-mcpu={cpu}")]
        }
    }

    pub fn fingerprint(&self) -> String {
        format!("{}|{}|{}|{}|{}", self.cc_version, self.triple, self.target_cpu, self.cpu_model, self.features.join(","))
    }

    pub fn describe(&self) -> String {
        format!(
            "{} / {} ({} CPUs, target-cpu={}, features: {})\ncompiler: {} ({}); sanitizers: {}; llvm-mca: {}",
            self.triple,
            self.cpu_model,
            self.cpu_count,
            self.target_cpu,
            if self.features.is_empty() { "-".into() } else { self.features.join(" ") },
            self.cc,
            self.cc_version,
            self.sanitizer_cc.as_deref().unwrap_or("unavailable"),
            self.llvm_mca.as_deref().unwrap_or("unavailable"),
        )
    }
}
