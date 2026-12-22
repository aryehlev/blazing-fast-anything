//! `bfa.toml` — project configuration.
//!
//! ```toml
//! [project]                 # what the project is
//! [[workload]]              # how to run it: timed, output-checked, profiled
//! [checks]                  # build and test commands (argv arrays)
//! [proof]                   # what counts as evidence
//! [native]                  # the native port strategy (assembly kernels)
//! [ai]                      # optional model for candidates and edits
//! [[kernel]]                # per-function contract restrictions for ports
//! [tune]                    # build-flag tuning (compiled projects)
//! ```

use anyhow::{bail, Context, Result};
use bfa_core::stats::Metric;
use bfa_core::{ComparePolicy, ParamDomain};
use serde::{Deserialize, Deserializer};
use std::collections::BTreeMap;
use std::path::Path;
use std::time::Duration;

/// A fraction written as `"3%"` or `0.03`.
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct Pct(pub f64);

impl<'de> Deserialize<'de> for Pct {
    fn deserialize<D: Deserializer<'de>>(d: D) -> Result<Pct, D::Error> {
        #[derive(Deserialize)]
        #[serde(untagged)]
        enum R {
            N(f64),
            S(String),
        }
        match R::deserialize(d)? {
            R::N(x) => Ok(Pct(x)),
            R::S(s) => parse_pct(&s).map(Pct).map_err(serde::de::Error::custom),
        }
    }
}

pub fn parse_pct(s: &str) -> Result<f64, String> {
    let t = s.trim();
    match t.strip_suffix('%') {
        Some(n) => n.trim().parse::<f64>().map(|x| x / 100.0).map_err(|e| format!("bad percentage {s:?}: {e}")),
        None => t.parse::<f64>().map_err(|e| format!("bad fraction {s:?}: {e}")),
    }
}

/// A duration written as `"90s"`, `"5m"`, `"250ms"`, `"1h"` or seconds.
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct Dur(pub Duration);

impl<'de> Deserialize<'de> for Dur {
    fn deserialize<D: Deserializer<'de>>(d: D) -> Result<Dur, D::Error> {
        #[derive(Deserialize)]
        #[serde(untagged)]
        enum R {
            N(f64),
            S(String),
        }
        match R::deserialize(d)? {
            R::N(x) => Ok(Dur(Duration::from_secs_f64(x))),
            R::S(s) => parse_duration(&s).map(Dur).map_err(serde::de::Error::custom),
        }
    }
}

pub fn parse_duration(s: &str) -> Result<Duration, String> {
    let t = s.trim();
    let (num, mul) = if let Some(n) = t.strip_suffix("ms") {
        (n, 0.001)
    } else if let Some(n) = t.strip_suffix('s') {
        (n, 1.0)
    } else if let Some(n) = t.strip_suffix('m') {
        (n, 60.0)
    } else if let Some(n) = t.strip_suffix('h') {
        (n, 3600.0)
    } else {
        (t, 1.0)
    };
    num.trim().parse::<f64>().map(|x| Duration::from_secs_f64(x * mul)).map_err(|e| format!("bad duration {s:?}: {e}"))
}

#[derive(Debug, Clone, Deserialize, Default)]
#[serde(default, deny_unknown_fields)]
pub struct Config {
    pub project: Project,
    #[serde(rename = "workload")]
    pub workloads: Vec<Workload>,
    pub checks: Checks,
    pub proof: Proof,
    pub native: Native,
    pub ai: AiCfg,
    #[serde(rename = "kernel")]
    pub kernels: Vec<KernelCfg>,
    pub tune: Option<TuneCfg>,
    /// The types that every call of the workloads passed, by function and
    /// parameter, where the source gives none. From the session, never from
    /// the file (see `typed`).
    #[serde(skip)]
    pub types: BTreeMap<String, BTreeMap<String, String>>,
}

#[derive(Debug, Clone, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct Project {
    pub name: String,
    /// Language adapter: `python`, or a command line speaking the BFA adapter protocol.
    pub language: String,
    /// The Python that runs the adapters; `python3` in a command means it too.
    /// A path is relative to the configuration file.
    pub python: String,
    /// Only plan functions with at least this share of profiled time.
    pub min_share: Pct,
    /// Extra paths (globs relative to the root) excluded from the snapshot.
    pub exclude: Vec<String>,
    /// Files and folders that git ignores but the program needs (data, generated code): every copy gets them.
    pub needs: Vec<String>,
}

impl Default for Project {
    fn default() -> Self {
        Project {
            name: "project".into(),
            language: "python".into(),
            python: std::env::var("BFA_PYTHON").unwrap_or_else(|_| "python3".into()),
            min_share: Pct(0.01),
            exclude: vec![],
            needs: vec![],
        }
    }
}

#[derive(Debug, Clone, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct Workload {
    pub name: String,
    /// argv, run from the project root of each checkout.
    pub run: Vec<String>,
    /// Untimed runs before measuring.
    pub warmup: usize,
    pub timeout: Dur,
    /// Regexes: matching stdout lines are ignored when comparing output
    /// (timestamps, durations).
    pub ignore_lines: Vec<String>,
    /// Files the workload writes; compared between original and trial.
    /// Any other file it creates or changes is an undeclared output.
    pub outputs: Vec<String>,
    /// Optional argv run after the workload; its stdout must match too.
    pub state: Vec<String>,
    pub env: BTreeMap<String, String>,
}

impl Default for Workload {
    fn default() -> Self {
        Workload {
            name: "main".into(),
            run: vec![],
            warmup: 1,
            timeout: Dur(Duration::from_secs(120)),
            ignore_lines: vec![],
            outputs: vec![],
            state: vec![],
            env: BTreeMap::new(),
        }
    }
}

#[derive(Debug, Clone, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct Checks {
    pub build: Vec<String>,
    pub test: Vec<String>,
    pub timeout: Dur,
}

impl Default for Checks {
    fn default() -> Self {
        Checks { build: vec![], test: vec![], timeout: Dur(Duration::from_secs(900)) }
    }
}

#[derive(Debug, Clone, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct Proof {
    /// Interleaved timing rounds (original, control, trial each round).
    pub runs: usize,
    /// Rounds are extended once up to this when the result is close.
    pub max_runs: usize,
    /// Minimum gain worth keeping; the bar is max(control noise, min_gain).
    pub min_gain: Pct,
    pub max_memory_growth: Pct,
    pub confidence: f64,
    /// Generated (mutated) replay cases per function.
    pub fuzz: usize,
    /// Planted bugs the replay must catch per function.
    pub planted_bugs: usize,
    /// Captured calls kept per function.
    pub replay_limit: usize,
    /// Share of captured calls held out from briefs and the lab.
    pub held_out: Pct,
    /// How long the original may take over one input, and over one set of
    /// inputs: what it does not finish by then is left out, and counted.
    pub case_timeout_ms: u64,
    pub corpus_timeout: Dur,
    pub seed: u64,
}

impl Default for Proof {
    fn default() -> Self {
        Proof {
            runs: 7,
            max_runs: 21,
            min_gain: Pct(0.03),
            max_memory_growth: Pct(0.15),
            confidence: 0.95,
            fuzz: 64,
            planted_bugs: 3,
            replay_limit: 160,
            held_out: Pct(0.2),
            case_timeout_ms: 2000,
            corpus_timeout: Dur(Duration::from_secs(5)),
            seed: 0x00BF_A5EE_D000_0001,
        }
    }
}

#[derive(Debug, Clone, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct Native {
    /// Allow the native port strategy.
    pub enabled: bool,
    /// The instruction-set extensions a kernel may use: `native` (any this
    /// CPU has), `baseline` (none: SSE2 on x86-64, ARMv8.0 on AArch64), or an
    /// x86-64 level (`x86-64-v2`, `x86-64-v3`, `x86-64-v4`). Read from the
    /// kernel's instructions, never from flags.
    pub cpu: String,
    /// Preferred assembler and linker driver (`clang`, `gcc` or `cc`). It
    /// only assembles and links: nothing is compiled.
    #[serde(alias = "compiler")]
    pub assembler: String,
    /// Minimum kernel verification level for a port.
    pub min_level: String,
    /// Minimum per-function gain (lab microbenchmark) before a kernel is
    /// proposed; the workload verdict decides.
    pub min_kernel_gain: f64,
    pub search: Search,
    pub lab: Lab,
    pub bench: Bench,
}

impl Default for Native {
    fn default() -> Self {
        Native {
            enabled: true,
            cpu: "native".into(),
            assembler: "clang".into(),
            min_level: "V3".into(),
            min_kernel_gain: 0.10,
            search: Search::default(),
            lab: Lab::default(),
            bench: Bench::default(),
        }
    }
}

impl Native {
    pub fn target(&self) -> TargetCfg {
        TargetCfg { cpu: self.cpu.clone(), assembler: self.assembler.clone() }
    }
}

#[derive(Debug, Clone)]
pub struct TargetCfg {
    pub cpu: String,
    pub assembler: String,
}

impl Default for TargetCfg {
    fn default() -> Self {
        Native::default().target()
    }
}

#[derive(Debug, Clone, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct Search {
    pub generations: usize,
    pub beam_width: usize,
    pub max_candidates: usize,
    pub time_limit: Dur,
    pub finalists: usize,
    /// Assembly-level edits of the best kernel per generation (0 disables).
    pub asm_mutations: usize,
}

impl Default for Search {
    fn default() -> Self {
        Search { generations: 3, beam_width: 3, max_candidates: 24, time_limit: Dur(Duration::from_secs(900)), finalists: 3, asm_mutations: 3 }
    }
}

#[derive(Debug, Clone, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct Lab {
    pub differential_cases: usize,
    pub final_cases: usize,
    pub max_len: usize,
    pub edge_cases: usize,
    pub fuzz_cases: usize,
    pub harness_cases: usize,
    pub exhaustive_limit: u64,
}

impl Default for Lab {
    fn default() -> Self {
        Lab { differential_cases: 1000, final_cases: 4000, max_len: 64, edge_cases: 800, fuzz_cases: 400, harness_cases: 400, exhaustive_limit: 1 << 18 }
    }
}

#[derive(Debug, Clone, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct Bench {
    pub len: usize,
    pub corpus_cases: usize,
    pub rounds: usize,
    pub final_rounds: usize,
    pub sample_ms: u64,
    pub cpu: Option<usize>,
    pub use_captured: bool,
    pub metric: Metric,
}

impl Default for Bench {
    fn default() -> Self {
        Bench { len: 1024, corpus_cases: 32, rounds: 15, final_rounds: 31, sample_ms: 15, cpu: None, use_captured: true, metric: Metric::Median }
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
    /// Model calls allowed per function (lab candidates or same-language edits).
    pub calls_per_function: usize,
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
            calls_per_function: 4,
            timeout_secs: 600,
        }
    }
}

#[derive(Debug, Clone, Deserialize, Default)]
#[serde(default, deny_unknown_fields)]
pub struct KernelCfg {
    pub function: String,
    /// Inferred contract facts the developer approves kernels to rely on.
    pub approve: Vec<String>,
    /// Hand-written assembly kernels (`.s`), relative to the project root. A
    /// name containing `.x86_64.` or `.aarch64.` is skipped on other machines.
    pub candidates: Vec<String>,
    pub domain: BTreeMap<String, ParamDomain>,
    pub equal_len: Vec<Vec<String>>,
    pub compare: Option<ComparePolicy>,
    /// Never port this function.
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
        let mut cfg = Config::parse(&text).with_context(|| format!("parsing {}", path.display()))?;
        // The project's own `.venv/bin/python` is not in the checkouts it runs in.
        if cfg.project.python.contains('/') {
            cfg.project.python = path.parent().unwrap_or(Path::new("")).join(&cfg.project.python).display().to_string();
        }
        Ok(cfg)
    }

    pub fn parse(text: &str) -> Result<Config> {
        let cfg: Config = toml::from_str(text)?;
        cfg.validate()?;
        Ok(cfg)
    }

    fn validate(&self) -> Result<()> {
        let mut names = std::collections::HashSet::new();
        for w in &self.workloads {
            if w.run.is_empty() {
                bail!("[[workload]] {:?}: `run` must be a non-empty argv array", w.name);
            }
            if !names.insert(w.name.clone()) {
                bail!("[[workload]] name {:?} is used twice", w.name);
            }
            for r in &w.ignore_lines {
                regex::Regex::new(r).with_context(|| format!("[[workload]] {:?}: ignore_lines {r:?}", w.name))?;
            }
        }
        if self.proof.runs < 3 {
            bail!("[proof] runs must be at least 3");
        }
        if self.proof.max_runs < self.proof.runs {
            bail!("[proof] max_runs must be >= runs");
        }
        Ok(())
    }

    /// The configuration for work on a session's functions, or on `targets` it is about to get.
    pub fn typed<'a>(&self, targets: impl IntoIterator<Item = &'a crate::model::Target>) -> Config {
        let mut c = self.clone();
        for t in targets {
            let known: BTreeMap<String, String> = t.types.iter().filter_map(|(p, ty)| Some((p.clone(), ty.clone()?))).collect();
            if !known.is_empty() {
                c.types.insert(t.function.clone(), known);
            }
        }
        c
    }

    pub fn kernel(&self, function: &str) -> Option<&KernelCfg> {
        self.kernels.iter().find(|k| k.function == function)
    }

    /// The variables the workloads run with (where two differ, the first one's).
    pub fn env(&self) -> BTreeMap<String, String> {
        self.workloads.iter().rev().flat_map(|w| w.env.clone()).collect()
    }

    pub fn workload(&self, name: &str) -> Option<&Workload> {
        self.workloads.iter().find(|w| w.name == name)
    }
}

/// A starter `bfa.toml`, filled in from what `bfa init` found.
pub fn template(name: &str, language: &str, workload: Option<Vec<String>>, test: Option<Vec<String>>) -> String {
    let argv = |v: &[String]| format!("[{}]", v.iter().map(|s| format!("{s:?}")).collect::<Vec<_>>().join(", "));
    let lang = crate::adapter::language(language).or_else(|| crate::adapter::language("python")).expect("python is built in");
    let example = |file: &str| lang.run.iter().map(|a| a.replace("{}", file)).collect::<Vec<_>>();
    let wl = match workload {
        Some(w) => format!("[[workload]]\nname = \"main\"\nrun = {}\n", argv(&w)),
        None => format!(
            "[[workload]]\nname = \"main\"\nrun = {}   # a representative run of your program\n",
            argv(&example(lang.workloads.first().map_or("workload", String::as_str)))
        ),
    };
    let tests = match test {
        Some(t) => format!("test = {}\n", argv(&t)),
        None if lang.tests.is_empty() => "# test = [\"make\", \"test\"]\n".into(),
        None => format!("# test = {}\n", argv(&lang.tests.iter().map(|s| s.to_string()).collect::<Vec<_>>())),
    };
    format!(
        r#"# BlazinglyFastAnything project configuration.
[project]
name = "{name}"
language = "{language}"

{wl}warmup = 1
timeout = "120s"
# ignore_lines = ["^elapsed"]       # stdout lines that legitimately change between runs
# outputs = ["out/result.json"]     # files the workload writes (compared; anything else is an error)

[checks]
{tests}
[proof]
runs = 7                           # interleaved original/control/trial rounds
max_runs = 21                      # extended once when the result is close
min_gain = "3%"                    # the bar is max(control noise, min_gain)
max_memory_growth = "15%"
planted_bugs = 3                   # the replay must catch these, or the evidence is thin

[native]
enabled = true                     # allow porting hot functions to verified assembly kernels
cpu = "native"                     # extensions kernels may use: native | baseline | x86-64-v2/v3/v4
min_level = "V3"

[ai]
provider = "none"                  # none | anthropic | openai | command

# [[kernel]]                       # developer-approved restrictions for a port
# function = "module.function"
# [kernel.domain.n]
# min = 0
# max = 1000000
"#
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn template_parses() {
        let c = Config::parse(&template("x", "python", Some(vec!["python3".into(), "w.py".into()]), None)).unwrap();
        assert_eq!(c.workloads[0].run, vec!["python3", "w.py"]);
        assert_eq!(c.proof.min_gain, Pct(0.03));
        assert_eq!(c.native.min_level, "V3");
    }

    #[test]
    fn units() {
        assert_eq!(parse_pct("15%").unwrap(), 0.15);
        assert_eq!(parse_pct("0.2").unwrap(), 0.2);
        assert_eq!(parse_duration("90s").unwrap(), Duration::from_secs(90));
        assert_eq!(parse_duration("250ms").unwrap(), Duration::from_millis(250));
        assert_eq!(parse_duration("2m").unwrap(), Duration::from_secs(120));
    }

    #[test]
    fn kernel_domain_parses() {
        let c = Config::parse(
            r#"
[[workload]]
name = "w"
run = ["python3", "w.py"]
timeout = 30
ignore_lines = ["^took"]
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
        assert_eq!(c.workloads[0].timeout, Dur(Duration::from_secs(30)));
    }

    #[test]
    fn the_adapter_runs_with_the_workloads_variables() {
        let toml = "[[workload]]\nname = \"a\"\nrun = [\"x\"]\nenv = { N = \"1\" }\n[[workload]]\nname = \"b\"\nrun = [\"x\"]\nenv = { N = \"2\", PYTHONPATH = \"src\" }\n";
        let env = Config::parse(toml).unwrap().env();
        assert_eq!(env.into_iter().collect::<Vec<_>>(), [("N".to_string(), "1".to_string()), ("PYTHONPATH".into(), "src".into())]);
    }

    #[test]
    fn a_python_in_the_project_is_found_from_every_checkout() {
        let dir = std::env::temp_dir().join(format!("bfa-config-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let python = |v: &str| {
            std::fs::write(dir.join("bfa.toml"), format!("[project]\npython = {v:?}\n")).unwrap();
            Config::load(&dir.join("bfa.toml")).unwrap().project.python
        };
        assert_eq!(python(".venv/bin/python"), dir.join(".venv/bin/python").display().to_string());
        assert_eq!((python("python3.12"), python("/opt/py/bin/python3")), ("python3.12".into(), "/opt/py/bin/python3".into()));
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn rejects_bad_workloads() {
        assert!(Config::parse("[[workload]]\nname = \"a\"\nrun = []\n").is_err());
        assert!(Config::parse("[[workload]]\nname = \"a\"\nrun = [\"x\"]\nignore_lines = [\"(\"]\n").is_err());
    }
}
