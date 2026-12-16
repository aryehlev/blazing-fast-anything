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

/// Instruction-set extensions: the compiler's macro and the name Linux
/// reports in `/proc/cpuinfo`. The CPU's features are read against these
/// names; [`crate::isa`] maps a kernel's instructions onto them.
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
        let sanitizer_cc = [cc.as_str(), "clang", "gcc"].into_iter().find(|c| probe_sanitizers(c, work)).map(str::to_string);
        let llvm_mca = ["llvm-mca", "llvm-mca-18", "llvm-mca-17"].into_iter().find(|m| proc::capture(m, &["--version"]).is_some()).map(str::to_string);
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

    /// The instruction-set extensions code compiled with `flags` may use,
    /// beyond the architecture's baseline, as cpuinfo names (sorted). Read
    /// from the compiler's predefined macros, so it follows `-march`,
    /// `-mcpu`, `-mavx2`, `-mattr` and friends exactly as the compiler does.
    pub fn required_features(&self, flags: &[String]) -> Result<Vec<String>> {
        let macros = |extra: &[String]| -> Result<std::collections::BTreeSet<String>> {
            let mut c = Command::new(&self.cc);
            c.args(extra).args(["-dM", "-E", "-x", "c", "-"]);
            let out = proc::run(c, Duration::from_secs(30))?;
            if !out.ok() {
                bail!("{} rejected the flags {:?}: {}", self.cc, extra, out.tail(3));
            }
            Ok(out.stdout.lines().filter_map(|l| l.strip_prefix("#define ")).filter_map(|l| l.split_whitespace().next()).map(str::to_string).collect())
        };
        let base = macros(&[])?;
        let with = macros(flags)?;
        let mut out: Vec<String> = isa_table(&self.arch).iter().filter(|(m, _)| with.contains(*m) && !base.contains(*m)).map(|(_, f)| f.to_string()).collect();
        out.sort();
        out.dedup();
        Ok(out)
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

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn feature_requirements_follow_the_flags() {
        let dir = std::env::temp_dir().join(format!("bfa-tc-{}", std::process::id()));
        let Ok(tc) = Toolchain::detect(&TargetCfg::default(), &dir) else {
            return; // no compiler on this machine
        };
        let _ = std::fs::remove_dir_all(&dir);
        assert!(tc.required_features(&["-O3".into()]).unwrap().is_empty(), "plain -O3 targets the baseline");
        let native = tc.required_features(&["-O2".into(), "-march=native".into()]).unwrap();
        if tc.arch == "x86_64" && tc.os == "linux" && tc.target_cpu == "native" {
            // Every extension the compiler may use for this CPU is one Linux reports for it,
            // so the runtime check accepts a kernel on the machine that verified it.
            for f in &native {
                assert!(tc.features.contains(f), "{f} is enabled by -march=native but not reported in /proc/cpuinfo");
            }
            if tc.features.iter().any(|f| f == "avx2") {
                assert!(native.contains(&"avx2".to_string()));
                assert!(tc.required_features(&["-mavx2".into()]).unwrap().contains(&"avx2".to_string()));
            }
        }
    }
}
