//! Human-readable (Markdown) and machine-readable (JSON) run reports.
//!
//! The report is the product as much as the binary is: it must say what was
//! verified, how, under which assumptions, and how sure the speedup is.

use crate::engine::{Evaluation, KernelReport, RunReport};
use bfa_core::amdahl::{cpu_reduction, overall_speedup_multi};
use bfa_core::{GateResult, Provenance};
use std::fmt::Write as _;
use std::path::{Path, PathBuf};

fn esc(s: &str) -> String {
    s.replace('|', "\\|").replace('\n', " ")
}

fn first_line(s: &str, max: usize) -> String {
    let l = s.lines().next().unwrap_or("");
    if l.chars().count() > max {
        format!("{}…", l.chars().take(max).collect::<String>())
    } else {
        l.to_string()
    }
}

pub fn gate_table(out: &mut String, gates: &[GateResult]) {
    let _ = writeln!(out, "| Gate | Result | Detail | Time |\n|---|---|---|---|");
    for g in gates {
        let _ = writeln!(
            out,
            "| {} | {} | {} | {:.1}s |",
            g.gate.title(),
            g.status.label(),
            esc(&first_line(g.status.detail(), 160)),
            g.millis as f64 / 1000.0
        );
    }
}

fn level_str(e: &Evaluation) -> String {
    e.level.map_or("—".into(), |l| format!("{l:?} {}", l.name()))
}

/// (function, profile share, kernel speedup) for each optimized kernel.
pub type AmdahlParts = Vec<(String, f64, f64)>;

/// Overall speedup estimate from profile shares (Amdahl).
pub fn amdahl_estimate(r: &RunReport) -> Option<(f64, AmdahlParts)> {
    let parts: Vec<(String, f64, f64)> = r
        .kernels
        .iter()
        .filter_map(|k| {
            let share = k.profile_share?;
            let s = k.evaluations.get(k.winner?)?.speedup.as_ref()?.speedup;
            Some((k.function.clone(), share, s))
        })
        .collect();
    if parts.is_empty() {
        return None;
    }
    let pairs: Vec<(f64, f64)> = parts.iter().map(|(_, f, s)| (*f, *s)).collect();
    Some((overall_speedup_multi(&pairs), parts))
}

fn kernel_section(out: &mut String, k: &KernelReport) {
    let _ = writeln!(out, "\n## `{}`\n", k.function);
    if !k.signature.is_empty() {
        let _ = writeln!(out, "`{}`\n", k.signature);
    }
    let status = match k.status.as_str() {
        "optimized" => "**optimized**",
        "baseline" => "kept the original (no verified improvement)",
        _ => "skipped",
    };
    let _ = writeln!(out, "- Status: {status}");
    if let Some(r) = &k.reason {
        let _ = writeln!(out, "- Reason: {}", esc(r));
    }
    if let Some(s) = k.profile_share {
        let _ = writeln!(out, "- Share of profiled time (cumulative, cProfile): {:.1}%", s * 100.0);
    }
    if k.captured_inputs > 0 {
        let _ = writeln!(out, "- Real inputs captured from the workload: {} (used for benchmarking and differential testing)", k.captured_inputs);
    }
    let _ = writeln!(out, "- Search time: {:.1}s, candidates evaluated: {}", k.seconds, k.evaluations.len());

    if let Some(w) = k.winner.and_then(|w| k.evaluations.get(w)) {
        let _ = writeln!(out, "\n### Winner `{}` — {}\n", w.candidate.short(), level_str(w));
        let _ = writeln!(out, "- Origin: {}; flags: `{}`", w.candidate.origin, w.candidate.flags.join(" "));
        if let Some(s) = &w.speedup {
            let _ = writeln!(out, "- Kernel speedup through the full call path: {}", s.describe());
            let _ = writeln!(
                out,
                "- Median time per benchmark pass: {:.1} µs → {:.1} µs ({} interleaved samples each)",
                s.baseline / 1000.0,
                s.candidate / 1000.0,
                s.samples
            );
        }
        if let Some(fb) = w.fallback_rate {
            let _ = writeln!(out, "- Fallback rate on the benchmark inputs: {:.1}%", fb * 100.0);
        }
        if !w.candidate.rationale.is_empty() {
            let _ = writeln!(out, "- Rationale: {}", esc(&first_line(&w.candidate.rationale, 300)));
        }
        let _ = writeln!(out);
        gate_table(out, &w.gates);
        if let Some(m) = &w.mca {
            let _ = writeln!(out, "\nStatic throughput estimate (llvm-mca): {}", esc(m));
        }
        if !k.artifacts.is_empty() {
            let _ = writeln!(out, "\nArtifacts:\n");
            for a in &k.artifacts {
                let _ = writeln!(out, "- `{a}`");
            }
        }
    }

    if let Some(c) = &k.contract {
        let _ = writeln!(out, "\n### Behavioral contract\n");
        let _ = writeln!(out, "| Fact | Source | Statement |\n|---|---|---|");
        for f in &c.facts {
            let src = match f.provenance {
                Provenance::Language => "language",
                Provenance::Developer => "developer",
                Provenance::Inferred if f.guarded => "inferred, runtime-guarded",
                Provenance::Inferred if f.precondition => "inferred, precondition of the method",
                Provenance::Inferred => "inferred (needs approval)",
            };
            let _ = writeln!(out, "| `{}` | {} | {} |", f.id, src, esc(&f.text));
        }
        if let Some(w) = k.winner.and_then(|w| k.evaluations.get(w)) {
            if !w.candidate.assumptions.is_empty() {
                let _ = writeln!(out, "\nThe winner declares that it relies on: {}", w.candidate.assumptions.iter().map(|a| format!("`{a}`")).collect::<Vec<_>>().join(", "));
            }
        }
    }

    if !k.evaluations.is_empty() {
        let _ = writeln!(out, "\n### Candidates\n");
        let _ = writeln!(out, "| # | Id | Gen | Origin | Flags | Level | Speedup | Note |\n|---|---|---|---|---|---|---|---|");
        for (i, e) in k.evaluations.iter().enumerate() {
            let mark = if Some(i) == k.winner { " ★" } else if e.finalist { " (finalist)" } else { "" };
            let _ = writeln!(
                out,
                "| {i}{mark} | `{}` | {} | {} | `{}` | {} | {} | {} |",
                e.candidate.short(),
                e.generation,
                esc(&e.candidate.origin),
                e.candidate.flags.join(" "),
                level_str(e),
                e.speedup.as_ref().map_or("—".into(), |s| format!("{:.2}x [{:.2}–{:.2}]", s.speedup, s.ci_low, s.ci_high)),
                esc(&first_line(e.failure.as_deref().unwrap_or(""), 120)),
            );
        }
    }
}

pub fn markdown(r: &RunReport) -> String {
    let mut out = String::new();
    let _ = writeln!(out, "# BFA report — {}\n", r.project);
    let _ = writeln!(out, "Target: {}  ", r.target.describe());
    let _ = writeln!(
        out,
        "Adapter: {} ({})\n",
        r.adapter["name"].as_str().unwrap_or("?"),
        r.adapter["runtime"].as_str().unwrap_or("?")
    );
    let _ = writeln!(out, "| Function | Profile share | Result | Level | Kernel speedup |\n|---|---|---|---|---|");
    for k in &r.kernels {
        let w = k.winner.and_then(|w| k.evaluations.get(w));
        let _ = writeln!(
            out,
            "| `{}` | {} | {} | {} | {} |",
            k.function,
            k.profile_share.map_or("—".into(), |s| format!("{:.1}%", s * 100.0)),
            k.status,
            w.map_or("—".into(), level_str),
            w.and_then(|w| w.speedup.as_ref()).map_or("—".into(), |s| format!("{:.2}x (CI {:.2}x–{:.2}x)", s.speedup, s.ci_low, s.ci_high))
        );
    }
    if let Some((overall, parts)) = amdahl_estimate(r) {
        let _ = writeln!(
            out,
            "\nAmdahl estimate for the whole workload: **{:.2}x** ({:.0}% less CPU time), from {}.",
            overall,
            cpu_reduction(overall) * 100.0,
            parts.iter().map(|(f, s, x)| format!("`{f}` {:.1}% × {x:.2}x", s * 100.0)).collect::<Vec<_>>().join(", ")
        );
        let _ = writeln!(out, "Profile shares come from cProfile, which inflates the cost of call-heavy Python code; treat this as an upper bound.");
    }
    if let Some((a, b)) = r.end_to_end {
        let _ = writeln!(
            out,
            "\nMeasured end to end (replay command, median of interleaved runs, includes interpreter start-up): {:.3}s → {:.3}s = **{:.2}x**.",
            a,
            b,
            a / b
        );
    }
    if !r.integration.is_empty() {
        let _ = writeln!(out, "\n### Integration (all optimized kernels installed together)\n");
        gate_table(&mut out, &r.integration);
    }
    if let Some(e) = &r.emitted {
        let _ = writeln!(out, "\n### Drop-in module\n");
        let _ = writeln!(out, "`{}` — usage: `{}`", e["module"].as_str().unwrap_or("?"), e["usage"].as_str().unwrap_or(""));
        let _ = writeln!(out, "\nEvery native kernel keeps the original function as its fallback: inputs outside the verified envelope (types, ranges, overflow, exceptions) run the original code.");
    }
    for k in &r.kernels {
        kernel_section(&mut out, k);
    }
    let _ = writeln!(out, "\n---\nLevels: V0 builds · V1 differential · V2 edge cases + fuzzing · V3 memory-checked · V4 project tests / replay · V5 proven over the declared domain.");
    out
}

/// Write `report.md` and `report.json` into `dir`.
pub fn write(r: &RunReport, dir: &Path) -> anyhow::Result<(PathBuf, PathBuf)> {
    std::fs::create_dir_all(dir)?;
    let md = dir.join("report.md");
    let js = dir.join("report.json");
    std::fs::write(&md, markdown(r))?;
    std::fs::write(&js, serde_json::to_string_pretty(r)?)?;
    Ok((md, js))
}
