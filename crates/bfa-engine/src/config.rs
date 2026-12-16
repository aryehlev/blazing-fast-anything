//! `bfa.toml` — project configuration.

use anyhow::{Context, Result};
use bfa_core::stats::Metric;
use bfa_core::{ComparePolicy, ParamDomain};
use serde::Deserialize;
use std::collections::BTreeMap;
use std::path::Path;

#[derive(Debug, Clone, Deserialize, Default)]
#[serde(default, deny_unknown_fields)]
pub struct Config {
    pub project: Project,
    pub target: TargetCfg,
    pub objective: Objective,
    pub budget: Budget,
    pub verify: VerifyCfg,
    pub bench: BenchCfg,
    pub ai: AiCfg,
    #[serde(rename = "kernel")]
    pub kernels: Vec<KernelCfg>,
    pub tune: Option<TuneCfg>,
}

#[derive(Debug, Clone, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct Project {
    pub name: String,
    /// Language adapter: a built-in name (`python`) or a command line.
    pub adapter: String,
    /// Interpreter for the built-in Python adapter.
    pub python: String,
    /// Project test suite, run with each finalist installed (gate V4).
    pub test_command: Option<String>,
    /// Application run whose stdout must not change (gate V4, end-to-end timing).
    pub replay_command: Option<String>,
    /// Workload script the adapter runs in-process for profiling and capture.
    pub workload: Option<String>,
    pub workload_args: Vec<String>,
    /// Only optimize functions with at least this share of profiled time.
    pub min_profile_share: f64,
}

impl Default for Project {
    fn default() -> Self {
        Project {
            name: "project".into(),
            adapter: "python".into(),
            python: std::env::var("BFA_PYTHON").unwrap_or_else(|_| "python3".into()),
            test_command: None,
            replay_command: None,
            workload: None,
            workload_args: vec![],
            min_profile_share: 0.01,
        }
    }
}

#[derive(Debug, Clone, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct TargetCfg {
    /// `native`, or a CPU name understood by the compiler (e.g. `x86-64-v3`, `neoverse-n1`).
    pub cpu: String,
    /// Preferred C compiler (`clang` recommended: it can also build LLVM IR candidates).
    pub compiler: String,
    pub extra_cflags: Vec<String>,
}

impl Default for TargetCfg {
    fn default() -> Self {
        TargetCfg { cpu: "native".into(), compiler: "clang".into(), extra_cflags: vec![] }
    }
}

#[derive(Debug, Clone, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct Objective {
    pub metric: Metric,
    /// Minimum relative improvement worth shipping (also floored by measured noise).
    pub min_improvement: f64,
    pub confidence: f64,
    /// Minimum verification level a winner must reach.
    pub min_level: String,
}

impl Default for Objective {
    fn default() -> Self {
        Objective { metric: Metric::Median, min_improvement: 0.10, confidence: 0.95, min_level: "V3".into() }
    }
}

#[derive(Debug, Clone, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct Budget {
    pub generations: usize,
    pub beam_width: usize,
    pub max_candidates: usize,
    pub time_limit_secs: u64,
    pub finalists: usize,
}

impl Default for Budget {
    fn default() -> Self {
        Budget { generations: 3, beam_width: 3, max_candidates: 24, time_limit_secs: 900, finalists: 3 }
    }
}

#[derive(Debug, Clone, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct VerifyCfg {
    pub seed: u64,
    pub differential_cases: usize,
    pub final_cases: usize,
    pub max_len: usize,
    pub edge_cases: usize,
    pub fuzz_cases: usize,
    pub harness_cases: usize,
    pub case_timeout_ms: u64,
    pub exhaustive_limit: u64,
}

impl Default for VerifyCfg {
    fn default() -> Self {
        VerifyCfg {
            seed: 0x00BF_A5EE_D000_0001,
            differential_cases: 1000,
            final_cases: 4000,
            max_len: 64,
            edge_cases: 800,
            fuzz_cases: 400,
            harness_cases: 400,
            case_timeout_ms: 2000,
            exhaustive_limit: 1 << 18,
        }
    }
}

#[derive(Debug, Clone, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct BenchCfg {
    /// Sequence length for synthetic benchmark inputs.
    pub len: usize,
    pub corpus_cases: usize,
    pub rounds: usize,
    pub final_rounds: usize,
    /// Target duration of one timing sample.
    pub sample_ms: u64,
    /// CPU to pin the adapter to (default: the last CPU).
    pub cpu: Option<usize>,
    /// Prefer real inputs captured from the workload over synthetic ones.
    pub use_captured: bool,
}

impl Default for BenchCfg {
    fn default() -> Self {
        BenchCfg { len: 1024, corpus_cases: 32, rounds: 15, final_rounds: 31, sample_ms: 15, cpu: None, use_captured: true }
    }
}

#[derive(Debug, Clone, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct AiCfg {
    /// `none`, `anthropic`, `openai` (any OpenAI-compatible endpoint) or `command`.
    pub provider: String,
    pub model: Option<String>,
    /// For `command`: shell command reading the prompt on stdin, answering on stdout.
    pub command: Option<String>,
    pub base_url: Option<String>,
    pub api_key_env: Option<String>,
    /// Anthropic `output_config.effort` (low|medium|high|xhigh|max).
    pub effort: Option<String>,
    pub max_tokens: u32,
    /// AI calls allowed per kernel.
    pub calls_per_kernel: usize,
    pub timeout_secs: u64,
}

impl Default for AiCfg {
    fn default() -> Self {
        AiCfg {
            provider: "none".into(),
            model: None,
            command: None,
            base_url: None,
            api_key_env: None,
            effort: None,
            max_tokens: 16000,
            calls_per_kernel: 4,
            timeout_secs: 600,
        }
    }
}

#[derive(Debug, Clone, Deserialize, Default)]
#[serde(default, deny_unknown_fields)]
pub struct KernelCfg {
    pub function: String,
    /// Inferred contract facts the developer approves candidates to rely on.
    pub approve: Vec<String>,
    /// Hand-written candidate files (.c, .s, .ll), relative to the project root.
    pub candidates: Vec<String>,
    pub domain: BTreeMap<String, ParamDomain>,
    pub equal_len: Vec<Vec<String>>,
    pub compare: Option<ComparePolicy>,
    pub skip: bool,
}

#[derive(Debug, Clone, Deserialize, Default)]
#[serde(default, deny_unknown_fields)]
pub struct TuneCfg {
    /// Preset variant set: `c`, `rust`, `go` (or none for custom variants only).
    pub preset: Option<String>,
    pub build: Option<String>,
    pub test: Option<String>,
    pub bench: String,
    pub rounds: usize,
    #[serde(rename = "variant")]
    pub variants: Vec<TuneVariant>,
}

#[derive(Debug, Clone, Deserialize, Default)]
#[serde(default, deny_unknown_fields)]
pub struct TuneVariant {
    pub name: String,
    pub env: BTreeMap<String, String>,
}

impl Config {
    pub fn load(path: &Path) -> Result<Config> {
        let text = std::fs::read_to_string(path).with_context(|| format!("reading {}", path.display()))?;
        let cfg: Config = toml::from_str(&text).with_context(|| format!("parsing {}", path.display()))?;
        Ok(cfg)
    }

    pub fn kernel(&self, function: &str) -> Option<&KernelCfg> {
        self.kernels.iter().find(|k| k.function == function)
    }
}

pub const TEMPLATE: &str = r#"# BlazinglyFastAnything project configuration.
[project]
name = "my-project"
adapter = "python"                 # built-in adapter, or a command speaking the BFA adapter protocol
# test_command = "python3 -m pytest -q"     # V4: run with each finalist installed
# replay_command = "python3 workload.py"    # V4: stdout must be identical; also timed end to end
# workload = "workload.py"                  # profiled in-process; real inputs are captured from it

[target]
cpu = "native"                     # or e.g. "x86-64-v3", "neoverse-v2"

[objective]
metric = "Median"                  # Median | P90 | Mean
min_improvement = 0.10             # ship only if ≥10% faster with confidence
confidence = 0.95
min_level = "V3"                   # minimum verification level for a winner

[budget]
generations = 3
beam_width = 3
max_candidates = 24

[ai]
provider = "none"                  # none | anthropic | openai | command

# [[kernel]]
# function = "module.function"
# candidates = ["candidates/function_simd.c"]
# [kernel.domain.xs]               # developer-approved input restrictions
# min = -1000000
# max = 1000000
# max_len = 100000
"#;

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn template_parses() {
        let c: Config = toml::from_str(TEMPLATE).unwrap();
        assert_eq!(c.project.adapter, "python");
        assert_eq!(c.objective.min_level, "V3");
    }

    #[test]
    fn kernel_domain_parses() {
        let c: Config = toml::from_str(
            r#"
[[kernel]]
function = "k.f"
approve = ["inferred.pure"]
[kernel.domain.n]
min = 1
max = 65536
[kernel.compare]
float_ulps = 4
"#,
        )
        .unwrap();
        let k = c.kernel("k.f").unwrap();
        assert_eq!(k.domain["n"].max.unwrap().as_i128_floor(), 65536);
        assert_eq!(k.compare.unwrap().float_ulps, 4);
    }
}
