//! Toolchain and hardware-target detection.
//!
//! A native target is more than an architecture: OS, ABI, CPU model and the
//! instruction-set features actually present all matter. They are recorded in
//! every report and folded into every cache key, so a kernel tuned for one CPU
//! is never silently reused on another.
//!
//! The toolchain is an assembler and linker driver (`cc`/`clang`/`gcc`
//! invoked on `.s` files and objects only): kernels and glue are written as
//! assembly, so nothing is compiled.

use crate::config::TargetCfg;
use crate::isa;
use crate::proc;
use anyhow::{bail, Result};
use serde::Serialize;
use std::path::Path;

#[derive(Debug, Clone, Serialize)]
pub struct Toolchain {
    /// Assembler and linker driver.
    pub cc: String,
    pub cc_version: String,
    pub triple: String,
    pub arch: String,
    pub os: String,
    pub cpu_model: String,
    pub cpu_count: usize,
    /// ISA features relevant to vectorization (subset of what the CPU reports).
    pub features: Vec<String>,
    /// Which extensions kernels may use (`[native] cpu`).
    pub cpu: String,
    pub llvm_mca: Option<String>,
}

/// Instruction-set extensions: the C compiler's predefined macro and the name
/// Linux reports in `/proc/cpuinfo`. The CPU's features are read against these
/// names and [`crate::isa`] maps a kernel's instructions onto them; the macro
/// names only serve the ISA scanner's tests, which use a compiler as an
/// oracle for which instructions each extension adds.
pub const X86_ISA: &[(&str, &str)] = &[
    ("__SSE3__", "pni"),
    ("__SSSE3__", "ssse3"),
    ("__SSE4_1__", "sse4_1"),
    ("__SSE4_2__", "sse4_2"),
    ("__POPCNT__", "popcnt"),
    ("__AVX__", "avx"),
    ("__AVX2__", "avx2"),
    ("__FMA__", "fma"),
    ("__F16C__", "f16c"),
    ("__BMI__", "bmi1"),
    ("__BMI2__", "bmi2"),
    ("__LZCNT__", "abm"),
    ("__MOVBE__", "movbe"),
    ("__AVX512F__", "avx512f"),
    ("__AVX512DQ__", "avx512dq"),
    ("__AVX512BW__", "avx512bw"),
    ("__AVX512VL__", "avx512vl"),
    ("__AVX512CD__", "avx512cd"),
    ("__AVX512IFMA__", "avx512ifma"),
    ("__AVX512VBMI__", "avx512vbmi"),
    ("__AVX512VBMI2__", "avx512_vbmi2"),
    ("__AVX512VNNI__", "avx512_vnni"),
    ("__AVX512BITALG__", "avx512_bitalg"),
    ("__AVX512VPOPCNTDQ__", "avx512_vpopcntdq"),
    ("__AVX512BF16__", "avx512_bf16"),
    ("__AVX512FP16__", "avx512_fp16"),
    ("__AVXVNNI__", "avx_vnni"),
    ("__GFNI__", "gfni"),
    ("__VAES__", "vaes"),
    ("__VPCLMULQDQ__", "vpclmulqdq"),
    ("__AES__", "aes"),
    ("__PCLMUL__", "pclmulqdq"),
    ("__SHA__", "sha_ni"),
    ("__ADX__", "adx"),
    ("__PRFCHW__", "3dnowprefetch"),
    ("__GCC_HAVE_SYNC_COMPARE_AND_SWAP_16", "cx16"),
    ("__LAHF_SAHF__", "lahf_lm"),
    ("__RDRND__", "rdrand"),
    ("__RDSEED__", "rdseed"),
];
pub const ARM_ISA: &[(&str, &str)] = &[
    ("__ARM_FEATURE_SVE", "sve"),
    ("__ARM_FEATURE_SVE2", "sve2"),
    ("__ARM_FEATURE_DOTPROD", "asimddp"),
    ("__ARM_FEATURE_FP16_VECTOR_ARITHMETIC", "asimdhp"),
    ("__ARM_FEATURE_FP16_SCALAR_ARITHMETIC", "fphp"),
    ("__ARM_FEATURE_MATMUL_INT8", "i8mm"),
    ("__ARM_FEATURE_BF16_VECTOR_ARITHMETIC", "bf16"),
    ("__ARM_FEATURE_RDM", "asimdrdm"),
    ("__ARM_FEATURE_CRC32", "crc32"),
    ("__ARM_FEATURE_ATOMICS", "atomics"),
    ("__ARM_FEATURE_AES", "aes"),
    ("__ARM_FEATURE_AES", "pmull"),
    ("__ARM_FEATURE_SHA2", "sha1"),
    ("__ARM_FEATURE_SHA2", "sha2"),
    ("__ARM_FEATURE_RCPC", "lrcpc"),
    ("__ARM_FEATURE_SHA3", "sha3"),
    ("__ARM_FEATURE_SHA512", "sha512"),
    ("__ARM_FEATURE_JCVT", "jscvt"),
    ("__ARM_FEATURE_COMPLEX", "fcma"),
    ("__ARM_FEATURE_FRINT", "frint"),
];

fn isa_table(arch: &str) -> &'static [(&'static str, &'static str)] {
    if arch == "x86_64" {
        X86_ISA
    } else {
        ARM_ISA
    }
}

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
    let wanted: Vec<&str> = isa_table(std::env::consts::ARCH).iter().map(|(_, f)| *f).collect();
    let mut feats: Vec<String> = flags.into_iter().filter(|f| wanted.contains(&f.as_str())).collect();
    feats.sort();
    feats.dedup();
    (model, feats)
}

/// The x86-64 micro-architecture levels, as the extensions each adds.
const X86_V2: &[&str] = &["cx16", "lahf_lm", "pni", "popcnt", "sse4_1", "sse4_2", "ssse3"];
const X86_V3: &[&str] = &["abm", "avx", "avx2", "bmi1", "bmi2", "f16c", "fma", "movbe"];
const X86_V4: &[&str] = &["avx512bw", "avx512cd", "avx512dq", "avx512f", "avx512vl"];

/// The extensions `[native] cpu` allows (None: any this CPU has).
pub fn allowed_features(cpu: &str, arch: &str) -> Result<Option<Vec<String>>> {
    let level = |n: usize| -> Vec<String> { [X86_V2, X86_V3, X86_V4].iter().take(n).flat_map(|l| l.iter().map(|f| f.to_string())).collect() };
    Ok(match (cpu, arch) {
        ("native", _) => None,
        ("baseline", _) | ("x86-64", "x86_64") => Some(vec![]),
        ("x86-64-v2", "x86_64") => Some(level(1)),
        ("x86-64-v3", "x86_64") => Some(level(2)),
        ("x86-64-v4", "x86_64") => Some(level(3)),
        (other, _) => bail!("[native] cpu = {other:?}: expected native, baseline or (on x86-64) x86-64-v2, x86-64-v3, x86-64-v4"),
    })
}

impl Toolchain {
    pub fn detect(cfg: &TargetCfg, work: &Path) -> Result<Toolchain> {
        std::fs::create_dir_all(work)?;
        allowed_features(&cfg.cpu, std::env::consts::ARCH)?;
        let mut tried = vec![];
        let mut cc = None;
        for cand in [cfg.assembler.as_str(), "clang", "gcc", "cc"] {
            if cand.is_empty() || tried.contains(&cand) {
                continue;
            }
            tried.push(cand);
            if let Some(v) = proc::capture(cand, &["--version"]) {
                cc = Some((cand.to_string(), v.lines().next().unwrap_or("").to_string()));
                break;
            }
        }
        let Some((cc, cc_version)) = cc else { bail!("no assembler driver found (tried {tried:?}); install clang or gcc") };
        let triple = proc::capture(&cc, &["-dumpmachine"]).unwrap_or_else(|| "unknown".into());
        let (cpu_model, features) = cpu_info();
        let llvm_mca = ["llvm-mca", "llvm-mca-18", "llvm-mca-17"].into_iter().find(|m| proc::capture(m, &["--version"]).is_some()).map(str::to_string);
        Ok(Toolchain {
            cc,
            cc_version,
            triple,
            arch: std::env::consts::ARCH.to_string(),
            os: std::env::consts::OS.to_string(),
            cpu_model,
            cpu_count: std::thread::available_parallelism().map_or(1, |n| n.get()),
            features,
            cpu: cfg.cpu.clone(),
            llvm_mca,
        })
    }

    /// The extensions a kernel's instructions need (resolved against this
    /// CPU), or why it may not run here: this CPU lacks one of them, or
    /// `[native] cpu` does not allow it.
    pub fn check_isa(&self, asm: &str) -> Result<(Vec<String>, String), String> {
        let used = isa::scan(asm, &self.arch);
        let need = used.resolve(&self.features);
        let what = used.describe(&need);
        let missing: Vec<&String> = need.iter().filter(|f| !self.features.contains(f)).collect();
        if !missing.is_empty() && !self.features.is_empty() {
            return Err(format!("the instructions use {what}; this CPU lacks {missing:?}"));
        }
        if let Ok(Some(allowed)) = allowed_features(&self.cpu, &self.arch) {
            let extra: Vec<&String> = need.iter().filter(|f| !allowed.contains(f)).collect();
            if !extra.is_empty() {
                return Err(format!("the instructions use {what}; [native] cpu = {:?} does not allow {extra:?}", self.cpu));
            }
        }
        Ok((need, what))
    }

    /// True when kernels may use every one of `features` here: this CPU has
    /// them and `[native] cpu` allows them.
    pub fn may_use(&self, features: &[&str]) -> bool {
        let allowed = allowed_features(&self.cpu, &self.arch).ok().flatten();
        features.iter().all(|f| self.features.iter().any(|h| h == f) && allowed.as_ref().is_none_or(|a| a.iter().any(|x| x == f)))
    }

    pub fn fingerprint(&self) -> String {
        format!("{}|{}|{}|{}|{}", self.cc_version, self.triple, self.cpu, self.cpu_model, self.features.join(","))
    }

    pub fn describe(&self) -> String {
        format!(
            "{} / {} ({} CPUs, features: {}; kernels may use: {})\nassembler and linker: {} ({}); llvm-mca: {}",
            self.triple,
            self.cpu_model,
            self.cpu_count,
            if self.features.is_empty() { "-".into() } else { self.features.join(" ") },
            match self.cpu.as_str() {
                "native" => "any extension of this CPU".to_string(),
                "baseline" => "the baseline instruction set".to_string(),
                level => level.to_string(),
            },
            self.cc,
            self.cc_version,
            self.llvm_mca.as_deref().unwrap_or("unavailable"),
        )
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn cpu_levels_are_cumulative() {
        assert_eq!(allowed_features("native", "x86_64").unwrap(), None);
        assert_eq!(allowed_features("baseline", "aarch64").unwrap(), Some(vec![]));
        let v3 = allowed_features("x86-64-v3", "x86_64").unwrap().unwrap();
        assert!(v3.contains(&"sse4_2".to_string()) && v3.contains(&"avx2".to_string()) && !v3.contains(&"avx512f".to_string()));
        assert!(allowed_features("x86-64-v3", "aarch64").is_err());
        assert!(allowed_features("skylake", "x86_64").is_err());
    }

    #[test]
    fn kernels_may_only_use_allowed_extensions() {
        let tc = |cpu: &str, features: &[&str]| Toolchain {
            cc: "cc".into(),
            cc_version: String::new(),
            triple: String::new(),
            arch: "x86_64".into(),
            os: "linux".into(),
            cpu_model: String::new(),
            cpu_count: 1,
            features: features.iter().map(|f| f.to_string()).collect(),
            cpu: cpu.into(),
            llvm_mca: None,
        };
        let avx2 = "\t.text\nf:\n\tvpaddq\t%ymm0, %ymm1, %ymm2\n\tret\n";
        let sse2 = "\t.text\nf:\n\tpaddq\t%xmm0, %xmm1\n\tret\n";
        assert_eq!(tc("native", &["avx", "avx2"]).check_isa(avx2).unwrap().0, vec!["avx".to_string(), "avx2".to_string()]);
        assert!(tc("native", &["avx"]).check_isa(avx2).unwrap_err().contains("this CPU lacks"));
        assert!(tc("x86-64-v2", &["avx", "avx2"]).check_isa(avx2).unwrap_err().contains("does not allow"));
        assert!(tc("baseline", &["avx", "avx2"]).check_isa(sse2).unwrap().0.is_empty());
        assert!(tc("native", &["avx", "avx2"]).may_use(&["avx", "avx2"]));
        assert!(tc("x86-64-v3", &["avx", "avx2"]).may_use(&["avx", "avx2"]));
        assert!(!tc("x86-64-v2", &["avx", "avx2"]).may_use(&["avx", "avx2"]));
        assert!(!tc("native", &["avx"]).may_use(&["avx", "avx2"]));
    }
}
