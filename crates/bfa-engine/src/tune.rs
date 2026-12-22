//! Mode A — "Optimize": keep the language, tune how it is built and run.
//!
//! Works for any project with a build, test and benchmark command. Each
//! variant is a set of environment variables (compiler flags, LTO, target CPU,
//! runtime knobs). A variant wins only if the project's tests still pass with
//! it and it is measurably faster than the baseline under the same
//! statistical rules as native kernels.
//!
//! If the build command writes to `$BFA_OUT`, every variant gets its own
//! output directory and benchmark runs are interleaved across variants (best);
//! otherwise variants are measured one after another and the baseline is
//! re-measured at the end to detect drift.

use crate::config::{TuneCfg, TuneVariant};
use crate::proc;
use anyhow::{bail, Result};
use bfa_core::rng::Rng;
use bfa_core::stats::Metric;
use bfa_core::stats::{compare_rounds, compare_samples, median, SpeedupEstimate};
use serde::Serialize;
use std::collections::BTreeMap;
use std::path::Path;
use std::time::Duration;

fn v(name: &str, env: &[(&str, &str)]) -> TuneVariant {
    TuneVariant { name: name.into(), env: env.iter().map(|(k, v)| (k.to_string(), v.to_string())).collect() }
}

/// Built-in variant sets. Semantics-changing options (fast-math, panic=abort,
/// GOGC=off, …) are deliberately absent: Mode A must not change behaviour.
pub fn preset(name: &str, arch: &str) -> Result<Vec<TuneVariant>> {
    let native = if arch == "x86_64" { "-march=native" } else { "-mcpu=native" };
    Ok(match name {
        "c" | "cpp" | "c++" => vec![
            v("O3", &[("CFLAGS", "-O3"), ("CXXFLAGS", "-O3")]),
            v("O2-native", &[("CFLAGS", &format!("-O2 {native}")), ("CXXFLAGS", &format!("-O2 {native}"))]),
            v("O3-native", &[("CFLAGS", &format!("-O3 {native}")), ("CXXFLAGS", &format!("-O3 {native}"))]),
            v("O3-native-lto", &[("CFLAGS", &format!("-O3 {native} -flto")), ("CXXFLAGS", &format!("-O3 {native} -flto")), ("LDFLAGS", "-flto")]),
        ],
        "rust" => vec![
            v("target-cpu-native", &[("RUSTFLAGS", "-C target-cpu=native")]),
            v("lto-fat-cgu1", &[("CARGO_PROFILE_RELEASE_LTO", "fat"), ("CARGO_PROFILE_RELEASE_CODEGEN_UNITS", "1")]),
            v("native-lto-cgu1", &[("RUSTFLAGS", "-C target-cpu=native"), ("CARGO_PROFILE_RELEASE_LTO", "fat"), ("CARGO_PROFILE_RELEASE_CODEGEN_UNITS", "1")]),
        ],
        "go" => {
            let mut out = vec![v("gogc-200", &[("GOGC", "200")]), v("gogc-400", &[("GOGC", "400")])];
            if arch == "x86_64" {
                out.insert(0, v("goamd64-v3", &[("GOAMD64", "v3")]));
            }
            out
        }
        other => bail!("unknown tune preset `{other}` (known: c, rust, go)"),
    })
}

#[derive(Debug, Clone, Serialize)]
pub struct VariantResult {
    pub name: String,
    pub env: BTreeMap<String, String>,
    pub build: Option<String>,
    pub test: Option<String>,
    pub speedup: Option<SpeedupEstimate>,
    pub accepted: bool,
}

#[derive(Debug, Clone, Serialize)]
pub struct TuneReport {
    pub interleaved: bool,
    pub baseline_s: f64,
    pub drift: Option<f64>,
    pub variants: Vec<VariantResult>,
    pub best: Option<usize>,
}

/// A benchmark sample: the bench command's `bfa-metric: <value>` line if it
/// prints one (lower is better), else its wall time.
fn measure(cmd: &str, root: &Path, env: &BTreeMap<String, String>) -> Result<f64> {
    let out = proc::sh(cmd, root, env, Duration::from_secs(3600))?;
    if !out.ok() {
        bail!("`{cmd}` {}: {}", out.describe(), out.tail(5));
    }
    for line in out.stdout.lines().rev() {
        if let Some(v) = line.trim().strip_prefix("bfa-metric:") {
            if let Ok(x) = v.trim().parse::<f64>() {
                return Ok(x);
            }
        }
    }
    Ok(out.elapsed.as_secs_f64())
}

fn run_step(cmd: &Option<String>, root: &Path, env: &BTreeMap<String, String>) -> Option<String> {
    let cmd = cmd.as_ref()?;
    Some(match proc::sh(cmd, root, env, Duration::from_secs(3600)) {
        Ok(o) if o.ok() => "ok".into(),
        Ok(o) => format!("failed: {}: {}", o.describe(), o.tail(5)),
        Err(e) => format!("failed: {e}"),
    })
}

/// What a variant must beat: `min_gain` with `confidence` on `metric`.
#[derive(Clone, Copy, Debug)]
pub struct Bar {
    pub metric: Metric,
    pub min_gain: f64,
    pub confidence: f64,
}

pub fn tune(root: &Path, state: &Path, t: &TuneCfg, obj: &Bar, arch: &str, seed: u64, log: &dyn Fn(String)) -> Result<TuneReport> {
    if t.bench.trim().is_empty() {
        bail!("[tune] bench = \"command\" is required");
    }
    let mut variants = vec![TuneVariant { name: "baseline".into(), env: BTreeMap::new() }];
    if let Some(p) = &t.preset {
        variants.extend(preset(p, arch)?);
    }
    variants.extend(t.variants.iter().cloned());
    if variants.len() == 1 {
        bail!("[tune] needs a preset or at least one [[tune.variant]]");
    }
    let interleaved = t.build.as_deref().is_none_or(|b| b.contains("BFA_OUT"));
    let rounds = if t.rounds == 0 { 7 } else { t.rounds };
    let mut results: Vec<VariantResult> = vec![];
    let mut envs = vec![];
    for var in &variants {
        let mut env = var.env.clone();
        let out = state.join("tune").join(&var.name);
        std::fs::create_dir_all(&out)?;
        env.insert("BFA_OUT".into(), out.display().to_string());
        env.insert("BFA_VARIANT".into(), var.name.clone());
        envs.push(env);
        results.push(VariantResult { name: var.name.clone(), env: var.env.clone(), build: None, test: None, speedup: None, accepted: false });
    }
    let mut samples: Vec<Vec<f64>> = vec![vec![]; variants.len()];
    let mut rng = Rng::derive(seed, "tune");
    let build_and_test = |i: usize, results: &mut Vec<VariantResult>| -> bool {
        log(format!("  building {}", variants[i].name));
        results[i].build = run_step(&t.build, root, &envs[i]);
        if results[i].build.as_deref().is_some_and(|b| b != "ok") {
            return false;
        }
        results[i].test = run_step(&t.test, root, &envs[i]);
        !results[i].test.as_deref().is_some_and(|s| s != "ok")
    };
    let mut drift = None;
    if interleaved {
        let ok: Vec<bool> = (0..variants.len()).map(|i| build_and_test(i, &mut results)).collect();
        if !ok[0] {
            bail!("the baseline does not build or pass its tests: {:?} {:?}", results[0].build, results[0].test);
        }
        let live: Vec<usize> = (0..variants.len()).filter(|&i| ok[i]).collect();
        for &i in &live {
            measure(&t.bench, root, &envs[i])?; // warm caches
        }
        for r in 0..rounds {
            let mut order = live.clone();
            rng.shuffle(&mut order);
            log(format!("  round {}/{rounds}", r + 1));
            for i in order {
                samples[i].push(measure(&t.bench, root, &envs[i])?);
            }
        }
    } else {
        log("  build command does not use $BFA_OUT: measuring variants sequentially".into());
        let order: Vec<usize> = (0..variants.len()).chain(std::iter::once(0)).collect();
        let mut extra_baseline = vec![];
        for (step, &i) in order.iter().enumerate() {
            if !build_and_test(i, &mut results) {
                if i == 0 {
                    bail!("the baseline does not build or pass its tests: {:?} {:?}", results[0].build, results[0].test);
                }
                continue;
            }
            measure(&t.bench, root, &envs[i])?;
            let target = if step > 0 && i == 0 { &mut extra_baseline } else { &mut samples[i] };
            for _ in 0..rounds {
                target.push(measure(&t.bench, root, &envs[i])?);
            }
        }
        let (a, b) = (median(&samples[0]), median(&extra_baseline));
        drift = Some((b - a) / a);
        samples[0].extend(extra_baseline);
    }
    let base = median(&samples[0]);
    let mut best: Option<usize> = None;
    for i in 1..variants.len() {
        if samples[i].len() < 3 {
            continue;
        }
        // Fewer rounds than six cannot be told from chance by themselves.
        let est = if interleaved && obj.metric == Metric::Median && rounds >= 6 {
            compare_rounds(&samples[0], &samples[i], obj.confidence, rng.next_u64())
        } else {
            compare_samples(&samples[0], &samples[i], obj.metric, obj.confidence, rng.next_u64())
        };
        let mut ok = est.is_improvement(obj.min_gain);
        if let Some(d) = drift {
            ok &= est.ci_low - 1.0 > d.abs();
        }
        results[i].accepted = ok;
        if ok && best.is_none_or(|b| results[b].speedup.as_ref().unwrap().speedup < est.speedup) {
            best = Some(i);
        }
        results[i].speedup = Some(est);
    }
    Ok(TuneReport { interleaved, baseline_s: base, drift, variants: results, best })
}

pub fn markdown(r: &TuneReport) -> String {
    let mut s = String::from("# BFA tune report (Mode A)\n\n");
    s.push_str(&format!(
        "Measurement: {}; baseline median {:.4}\n\n",
        if r.interleaved { "interleaved, randomized order" } else { "sequential blocks with baseline re-measured" },
        r.baseline_s
    ));
    if let Some(d) = r.drift {
        s.push_str(&format!("Baseline drift between first and last block: {:+.1}%\n\n", d * 100.0));
    }
    s.push_str("| Variant | Env | Build | Tests | Speedup | Accepted |\n|---|---|---|---|---|---|\n");
    for (i, v) in r.variants.iter().enumerate() {
        let env = v.env.iter().map(|(k, v)| format!("{k}={v}")).collect::<Vec<_>>().join(" ");
        s.push_str(&format!(
            "| {}{} | `{}` | {} | {} | {} | {} |\n",
            v.name,
            if Some(i) == r.best { " ★" } else { "" },
            env,
            v.build.as_deref().map_or("—", |b| if b == "ok" { "ok" } else { "FAIL" }),
            v.test.as_deref().map_or("—", |b| if b == "ok" { "ok" } else { "FAIL" }),
            v.speedup.as_ref().map_or("—".into(), |e| e.describe()),
            if v.accepted { "yes" } else { "no" }
        ));
    }
    s
}

#[cfg(test)]
mod tests {
    #[test]
    fn presets_exist_and_are_semantics_preserving() {
        for p in ["c", "rust", "go"] {
            let vs = super::preset(p, "x86_64").unwrap();
            assert!(!vs.is_empty());
            for v in vs {
                for val in v.env.values() {
                    assert!(!val.contains("fast-math") && !val.contains("panic=abort") && val != "off", "{val}");
                }
            }
        }
        assert!(super::preset("cobol", "x86_64").is_err());
    }
}
