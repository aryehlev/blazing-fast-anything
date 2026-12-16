//! `bfa` — BlazinglyFastAnything command-line interface.

use anyhow::{bail, Context, Result};
use bfa_core::amdahl::{cpu_reduction, overall_speedup};
use bfa_engine::config::{Config, TEMPLATE};
use bfa_engine::engine::Engine;
use bfa_engine::{report, toolchain::Toolchain, tune};
use clap::{Parser, Subcommand};
use std::path::PathBuf;

#[derive(Parser)]
#[command(name = "bfa", version, about = "Make existing code faster, with evidence: verified native kernels and build tuning.")]
struct Cli {
    /// Project directory (contains bfa.toml).
    #[arg(short = 'C', long = "project", default_value = ".", global = true)]
    project: PathBuf,
    /// Configuration file (default: <project>/bfa.toml).
    #[arg(long, global = true)]
    config: Option<PathBuf>,
    /// Less progress output.
    #[arg(short, long, global = true)]
    quiet: bool,
    #[command(subcommand)]
    cmd: Cmd,
}

#[derive(Subcommand)]
enum Cmd {
    /// Write a commented bfa.toml into the project directory.
    Init,
    /// Show the detected toolchain and hardware target.
    Target,
    /// List functions the adapter can see, and whether they can go native.
    Discover,
    /// Print the behavioral contract the engine would verify against.
    Contract { function: String },
    /// Profile the configured workload and estimate what native kernels could buy (Amdahl).
    Profile {
        /// Hypothetical kernel speedup used for the estimate column.
        #[arg(long, default_value_t = 4.0)]
        assume: f64,
    },
    /// Search, verify and benchmark native kernels; emit a drop-in module and a report.
    Optimize {
        /// Only these functions (module.function); default: [[kernel]] entries or profile-selected.
        #[arg(short, long = "kernel")]
        kernels: Vec<String>,
        /// Discard cached builds and outputs first.
        #[arg(long)]
        fresh: bool,
    },
    /// Verify and benchmark one hand-written candidate (.c, .s, .ll) for a function.
    Verify {
        function: String,
        candidate: PathBuf,
        /// Compiler flags for the candidate (use --flags="-O3 -march=native").
        #[arg(long, default_value = "-O2", allow_hyphen_values = true)]
        flags: String,
    },
    /// Print the last optimize report.
    Report {
        #[arg(long)]
        json: bool,
    },
    /// Amdahl's law: whole-program speedup from optimizing a fraction of the runtime.
    Amdahl {
        #[arg(long)]
        fraction: f64,
        #[arg(long)]
        speedup: f64,
    },
    /// Mode A: tune build/runtime settings for any project ([tune] section).
    Tune,
}

fn load(cli: &Cli) -> Result<(PathBuf, Config)> {
    let root = cli.project.canonicalize().with_context(|| format!("project directory {}", cli.project.display()))?;
    let path = cli.config.clone().unwrap_or_else(|| root.join("bfa.toml"));
    let cfg = if path.exists() {
        Config::load(&path)?
    } else if cli.config.is_some() {
        bail!("{} does not exist", path.display());
    } else {
        eprintln!("note: no bfa.toml in {}; using defaults (run `bfa init`)", root.display());
        Config::default()
    };
    Ok((root, cfg))
}

fn open(cli: &Cli) -> Result<Engine> {
    let (root, cfg) = load(cli)?;
    let mut e = Engine::open(&root, cfg)?;
    e.verbose = !cli.quiet;
    Ok(e)
}

fn main() {
    let cli = Cli::parse();
    if let Err(e) = run(&cli) {
        eprintln!("error: {e:#}");
        std::process::exit(1);
    }
}

fn run(cli: &Cli) -> Result<()> {
    match &cli.cmd {
        Cmd::Init => {
            let path = cli.project.join("bfa.toml");
            if path.exists() {
                bail!("{} already exists", path.display());
            }
            std::fs::write(&path, TEMPLATE)?;
            println!("wrote {}", path.display());
        }
        Cmd::Target => {
            let (root, cfg) = load(cli)?;
            let tc = Toolchain::detect(&cfg.target, &root.join(".bfa").join("probe"))?;
            println!("{}", tc.describe());
            println!("target flags: {}", tc.target_flags().join(" "));
            println!("cache key:    {}", tc.fingerprint());
        }
        Cmd::Discover => {
            let mut e = open(cli)?;
            let fs = e.discover()?;
            println!("{:<40} {:<10} {:<9} SIGNATURE / REASON", "FUNCTION", "SUPPORTED", "LOWERING");
            for f in fs {
                let sup = f["supported"].as_bool() == Some(true);
                let low = f["lowerable"].as_bool() == Some(true);
                let detail = if sup {
                    let mut s = f["signature"].as_str().unwrap_or("").to_string();
                    if !low {
                        s.push_str(&format!("  — {}", f["reason"].as_str().unwrap_or("")));
                    }
                    s
                } else {
                    f["reason"].as_str().unwrap_or("").to_string()
                };
                println!(
                    "{:<40} {:<10} {:<9} {}",
                    f["function"].as_str().unwrap_or("?"),
                    if sup { "yes" } else { "no" },
                    if !sup { "-" } else if low { "exact" } else { "no" },
                    detail
                );
            }
        }
        Cmd::Contract { function } => {
            let mut e = open(cli)?;
            let c = e.contract(function)?;
            println!("{}\n", c.summary());
            println!("ABI v1 prototype:\n  {};\n", c.c_prototype());
            for f in &c.facts {
                let tag = match (&f.provenance, f.guarded, f.precondition) {
                    (bfa_core::Provenance::Inferred, true, _) => "inferred/guarded".to_string(),
                    (bfa_core::Provenance::Inferred, _, true) => "inferred/precondition".to_string(),
                    (p, _, _) => format!("{p:?}").to_lowercase(),
                };
                println!("  {:<34} {:<22} {}", f.id, tag, f.text);
            }
            if !c.compare.is_exact() {
                println!("\ncomparison: {:?}", c.compare);
            }
        }
        Cmd::Profile { assume } => {
            let mut e = open(cli)?;
            let p = e.profile()?;
            println!("wall time {:.3}s (under cProfile)\n", p["wall_s"].as_f64().unwrap_or(0.0));
            println!("{:<44} {:>8} {:>8} {:>10} {:>14}", "FUNCTION", "SELF", "CUM", "CALLS", format!("IF {assume}x"));
            for f in p["functions"].as_array().cloned().unwrap_or_default().iter().take(25) {
                let cum = f["cum_frac"].as_f64().unwrap_or(0.0);
                let overall = overall_speedup(cum, *assume);
                println!(
                    "{:<44} {:>7.1}% {:>7.1}% {:>10} {:>8.2}x ({:>3.0}%)",
                    f["function"].as_str().unwrap_or("?"),
                    f["self_frac"].as_f64().unwrap_or(0.0) * 100.0,
                    cum * 100.0,
                    f["calls"],
                    overall,
                    cpu_reduction(overall) * 100.0
                );
            }
            println!("\nThe last column is the whole-program speedup (and CPU-time reduction) if that function alone became {assume}x faster.");
        }
        Cmd::Optimize { kernels, fresh } => {
            let (root, _) = load(cli)?;
            if *fresh {
                for d in ["candidates", "out", "pyenv"] {
                    let _ = std::fs::remove_dir_all(root.join(".bfa").join(d));
                }
            }
            let mut e = open(cli)?;
            e.log(format!("target: {}", e.tc.describe()));
            if let Some(ai) = &e.ai {
                e.log(format!("AI provider: {}", ai.name()));
            }
            let r = e.optimize(kernels)?;
            let (md, js) = report::write(&r, &e.state)?;
            println!();
            for k in &r.kernels {
                let w = k.winner.and_then(|w| k.evaluations.get(w));
                println!(
                    "{:<40} {:<10} {:<4} {}",
                    k.function,
                    k.status,
                    w.and_then(|w| w.level).map_or("-".into(), |l| format!("{l:?}")),
                    w.and_then(|w| w.speedup.as_ref()).map_or(k.reason.clone().unwrap_or_default(), |s| s.describe())
                );
            }
            if let Some((overall, _)) = report::amdahl_estimate(&r) {
                println!("\nAmdahl estimate for the workload: {overall:.2}x ({:.0}% less CPU)", cpu_reduction(overall) * 100.0);
            }
            if let Some((a, b)) = r.end_to_end {
                println!("measured end to end: {a:.3}s → {b:.3}s ({:.2}x)", a / b);
            }
            if let Some(em) = &r.emitted {
                println!("\ndrop-in module: {}\n  {}", em["module"].as_str().unwrap_or("?"), em["usage"].as_str().unwrap_or(""));
            }
            println!("\nreport: {}\n        {}", md.display(), js.display());
        }
        Cmd::Verify { function, candidate, flags } => {
            let mut e = open(cli)?;
            let path = if candidate.is_absolute() { candidate.clone() } else { std::env::current_dir()?.join(candidate) };
            let flags: Vec<String> = flags.split_whitespace().map(str::to_string).collect();
            let ev = e.verify_file(function, &path, flags)?;
            let mut out = String::new();
            report::gate_table(&mut out, &ev.gates);
            println!("{out}");
            println!("level:   {}", ev.level.map_or("none (does not build)".into(), |l| format!("{l:?} {}", l.name())));
            if let Some(s) = &ev.speedup {
                println!("speedup: {}", s.describe());
            }
            if let Some(f) = &ev.failure {
                println!("problem: {f}");
                std::process::exit(2);
            }
        }
        Cmd::Report { json } => {
            let root = cli.project.canonicalize()?;
            let p = root.join(".bfa").join(if *json { "report.json" } else { "report.md" });
            let text = std::fs::read_to_string(&p).with_context(|| format!("{} (run `bfa optimize` first)", p.display()))?;
            print!("{text}");
        }
        Cmd::Amdahl { fraction, speedup } => {
            if !(0.0..=1.0).contains(fraction) || *speedup <= 0.0 {
                bail!("--fraction must be in [0, 1] and --speedup > 0");
            }
            let o = overall_speedup(*fraction, *speedup);
            println!(
                "{:.0}% of runtime made {speedup}x faster → {o:.2}x overall, {:.0}% less CPU time (ceiling {:.2}x even if infinitely fast)",
                fraction * 100.0,
                cpu_reduction(o) * 100.0,
                1.0 / (1.0 - fraction).max(1e-12)
            );
        }
        Cmd::Tune => {
            let (root, cfg) = load(cli)?;
            let t = cfg.tune.clone().context("bfa.toml has no [tune] section")?;
            let state = root.join(".bfa");
            let arch = std::env::consts::ARCH;
            let quiet = cli.quiet;
            let log = move |m: String| {
                if !quiet {
                    eprintln!("{m}");
                }
            };
            let r = tune::tune(&root, &state, &t, &cfg.objective, arch, cfg.verify.seed, &log)?;
            let md = tune::markdown(&r);
            std::fs::create_dir_all(&state)?;
            std::fs::write(state.join("tune.md"), &md)?;
            std::fs::write(state.join("tune.json"), serde_json::to_string_pretty(&r)?)?;
            println!("{md}");
            match r.best {
                Some(b) => println!(
                    "best: {} — {}",
                    r.variants[b].name,
                    r.variants[b].env.iter().map(|(k, v)| format!("{k}={v:?}")).collect::<Vec<_>>().join(" ")
                ),
                None => println!("no variant was both correct and significantly faster; keep the current build"),
            }
        }
    }
    Ok(())
}

