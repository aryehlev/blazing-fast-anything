//! The optimization loop.
//!
//! ```text
//! profile → pick hot kernels (Amdahl gate) → contract → capture real inputs
//!   → seeds (lowering, hand-written, AI) → evaluate → beam search
//!       (compiler-flag mutations, AI mutations fed with failures)
//!   → finalists: full verification + held-out re-verification + final benchmark
//!   → winner (or the original, if nothing is both correct and faster)
//!   → emit drop-in module + artifacts + report
//! ```
//!
//! Evaluation is progressive: every candidate gets the cheap gates (build,
//! assumption audit, guard-page harness, differential, edge/fuzz) and a short
//! benchmark; only finalists pay for sanitizers, the project test suite,
//! application replay, proofs, and a long benchmark.

use crate::adapter::{adapter_command, Adapter, RpcError};
use crate::ai::{self, build_prompt, parse_response, PromptContext, Provider};
use crate::codegen::{self, build, expand_flags, Built, Candidate, Glue, SourceLang, FLAG_SPACE, TOLERANT_FLAG_SPACE};
use crate::config::{Config, KernelCfg};
use crate::harness;
use crate::proc;
use crate::toolchain::Toolchain;
use anyhow::{anyhow, bail, Context, Result};
use bfa_core::gen::{exhaustive_corpus, Case, Generator, Mode};
use bfa_core::level::{any_failed, level_of};
use bfa_core::rng::Rng;
use bfa_core::stats::{compare_samples, SpeedupEstimate};
use bfa_core::{compare, Contract, Gate, GateResult, Level, Outcome, Status, Value, Verdict};
use serde::Serialize;
use serde_json::{json, Value as J};
use std::collections::{BTreeMap, HashMap, HashSet};
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};

#[derive(Clone, Debug, Serialize)]
pub struct Evaluation {
    pub candidate: Candidate,
    pub generation: usize,
    pub built: Option<Built>,
    pub gates: Vec<GateResult>,
    pub level: Option<Level>,
    pub speedup: Option<SpeedupEstimate>,
    pub fallback_rate: Option<f64>,
    pub mca: Option<String>,
    pub failure: Option<String>,
    pub finalist: bool,
}

impl Evaluation {
    pub fn correct(&self) -> bool {
        self.built.is_some() && !any_failed(&self.gates) && self.level.is_some_and(|l| l >= Level::V2)
    }
    fn score(&self) -> f64 {
        self.speedup.as_ref().map_or(0.0, |s| s.speedup)
    }
}

#[derive(Clone, Debug, Serialize)]
pub struct KernelReport {
    pub function: String,
    pub signature: String,
    pub status: String,
    pub reason: Option<String>,
    pub profile_share: Option<f64>,
    pub contract: Option<Contract>,
    pub winner: Option<usize>,
    pub evaluations: Vec<Evaluation>,
    pub artifacts: Vec<String>,
    pub captured_inputs: usize,
    pub seconds: f64,
}

#[derive(Clone, Debug, Serialize)]
pub struct RunReport {
    pub project: String,
    pub target: Toolchain,
    pub adapter: J,
    pub kernels: Vec<KernelReport>,
    pub emitted: Option<J>,
    pub integration: Vec<GateResult>,
    pub end_to_end: Option<(f64, f64)>,
    pub profile_wall_s: Option<f64>,
}

pub struct KernelSession {
    pub contract: Contract,
    corpora: HashMap<String, Vec<Case>>,
    loaded: HashMap<String, u64>,
    refs: HashMap<String, Vec<Outcome>>,
    pub failures: Vec<String>,
    pub profile_share: Option<f64>,
    pub captured: Vec<Case>,
}

pub struct Engine {
    pub cfg: Config,
    pub root: PathBuf,
    pub state: PathBuf,
    pub tc: Toolchain,
    pub adapter: Adapter,
    pub ai: Option<Box<dyn Provider>>,
    pub verbose: bool,
    test_baseline: Option<Result<(), String>>,
    replay_baseline: Option<Result<(String, f64), String>>,
}

fn impl_ref(b: &Built) -> J {
    json!({"kind": "native", "lib": b.lib.display().to_string(), "ext": b.ext_name})
}

fn gate(g: Gate, status: Status, start: Instant) -> GateResult {
    GateResult { gate: g, status, millis: start.elapsed().as_millis() as u64 }
}

fn render_case(c: &Contract, case: &Case) -> String {
    c.params
        .iter()
        .zip(case)
        .map(|(p, v)| format!("{}={}", p.name, v.render(6)))
        .collect::<Vec<_>>()
        .join(", ")
}

impl Engine {
    pub fn open(root: &Path, cfg: Config) -> Result<Engine> {
        let root = root.canonicalize().with_context(|| format!("project root {}", root.display()))?;
        let state = root.join(".bfa");
        std::fs::create_dir_all(&state)?;
        let tc = Toolchain::detect(&cfg.target, &state.join("probe"))?;
        let pin = cfg.bench.cpu.unwrap_or(tc.cpu_count.saturating_sub(1));
        let cmd = adapter_command(&cfg.project.adapter, &cfg.project.python, &state)?;
        let adapter = Adapter::start(
            cmd,
            &root,
            json!({"root": root.display().to_string(), "state_dir": state.display().to_string(), "pin_cpu": pin}),
        )?;
        let ai = ai::provider(&cfg.ai, &state.join("ai"))?;
        Ok(Engine { cfg, root, state, tc, adapter, ai, verbose: true, test_baseline: None, replay_baseline: None })
    }

    pub fn log(&self, msg: impl AsRef<str>) {
        if self.verbose {
            eprintln!("{}", msg.as_ref());
        }
    }

    fn call(&mut self, method: &str, params: J, secs: u64) -> Result<J, RpcError> {
        self.adapter.call(method, params, Duration::from_secs(secs))
    }

    fn call_ok(&mut self, method: &str, params: J, secs: u64) -> Result<J> {
        let r = self.call(method, params, secs);
        if matches!(r, Err(RpcError::Crashed(_)) | Err(RpcError::Timeout(_))) {
            self.adapter.restart()?;
        }
        r.map_err(|e| anyhow!("{method}: {e}"))
    }

    // ------------------------------------------------------------ queries
    pub fn discover(&mut self) -> Result<Vec<J>> {
        let r = self.call_ok("discover", json!({}), 300)?;
        Ok(r["functions"].as_array().cloned().unwrap_or_default())
    }

    /// Build the contract: adapter facts + developer configuration.
    pub fn contract(&mut self, function: &str) -> Result<Contract> {
        let r = self.call_ok("inspect", json!({"function": function}), 120)?;
        let mut c: Contract = serde_json::from_value(r.clone()).with_context(|| format!("contract for {function}"))?;
        if let Some(k) = self.cfg.kernel(function) {
            c.domain = k.domain.clone();
            c.equal_len = k.equal_len.clone();
            if let Some(p) = k.compare {
                c.compare = p;
            }
            c.approved = k.approve.clone();
        }
        for name in c.domain.keys() {
            if !c.params.iter().any(|p| &p.name == name) {
                bail!("bfa.toml: domain for unknown parameter `{name}` of {function}");
            }
        }
        c.normalize();
        Ok(c)
    }

    pub fn profile(&mut self) -> Result<J> {
        let script = self
            .cfg
            .project
            .workload
            .clone()
            .ok_or_else(|| anyhow!("set [project] workload = \"script\" to profile"))?;
        self.call_ok("profile", json!({"script": script, "args": self.cfg.project.workload_args}), 3600)
    }

    // ------------------------------------------------------------ corpora
    fn ensure(&mut self, ks: &mut KernelSession, id: &str) -> Result<(), RpcError> {
        if ks.loaded.get(id) == Some(&self.adapter.generation) {
            return Ok(());
        }
        let cases: Vec<J> = ks.corpora[id].iter().map(|c| J::Array(c.iter().map(Value::to_json).collect())).collect();
        let params = json!({"id": id, "contract": ks.contract, "cases": cases});
        self.call("load_corpus", params, 300)?;
        ks.loaded.insert(id.to_string(), self.adapter.generation);
        Ok(())
    }

    fn add_corpus(&self, ks: &mut KernelSession, id: &str, cases: Vec<Case>) {
        ks.corpora.insert(id.to_string(), cases);
        ks.loaded.remove(id);
        ks.refs.remove(id);
    }

    fn run_impl(&mut self, ks: &mut KernelSession, id: &str, imp: J) -> Result<Vec<Outcome>, RpcError> {
        self.ensure(ks, id)?;
        let n = ks.corpora[id].len() as u64;
        let budget = 60 + n.saturating_mul(self.cfg.verify.case_timeout_ms) / 1000;
        let r = self.call(
            "execute",
            json!({"function": ks.contract.function, "impl": imp, "corpus": id, "timeout_ms": self.cfg.verify.case_timeout_ms}),
            budget,
        )?;
        r["outcomes"]
            .as_array()
            .ok_or_else(|| RpcError::Remote("execute: missing outcomes".into()))?
            .iter()
            .map(|o| Outcome::from_json(o).map_err(|e| RpcError::Remote(e.to_string())))
            .collect()
    }

    fn reference(&mut self, ks: &mut KernelSession, id: &str) -> Result<Vec<Outcome>> {
        if let Some(r) = ks.refs.get(id) {
            return Ok(r.clone());
        }
        let r = match self.run_impl(ks, id, json!({"kind": "reference"})) {
            Ok(r) => r,
            Err(e) => {
                self.adapter.restart()?;
                bail!("reference implementation failed on corpus {id}: {e}");
            }
        };
        ks.refs.insert(id.to_string(), r.clone());
        Ok(r)
    }

    /// Differential comparison over several corpora. Returns the status and
    /// the fallback rate observed on the last corpus.
    fn differential(&mut self, ks: &mut KernelSession, built: &Built, ids: &[String]) -> (Status, Option<f64>) {
        let mut compared = 0usize;
        let mut inconclusive = 0usize;
        let mut fell_back = 0usize;
        let mut last_rate = None;
        for id in ids {
            let reference = match self.reference(ks, id) {
                Ok(r) => r,
                Err(e) => return (Status::Skipped(format!("{e}")), None),
            };
            let got = match self.run_impl(ks, id, impl_ref(built)) {
                Ok(g) => g,
                Err(e) => {
                    let _ = self.adapter.restart();
                    return (Status::Fail(format!("candidate {e} on corpus `{id}`")), None);
                }
            };
            let mut fb_here = 0;
            for (k, (r, g)) in reference.iter().zip(&got).enumerate() {
                match compare(r, g, &ks.contract.compare) {
                    Verdict::Match => compared += 1,
                    Verdict::Inconclusive => inconclusive += 1,
                    Verdict::Mismatch(why) => {
                        let input = render_case(&ks.contract, &ks.corpora[id][k]);
                        return (Status::Fail(format!("corpus `{id}` case {k}: input ({input}): {why}")), None);
                    }
                }
                if g.fallback {
                    fb_here += 1;
                }
            }
            fell_back += fb_here;
            if !got.is_empty() {
                last_rate = Some(fb_here as f64 / got.len() as f64);
            }
        }
        if compared == 0 {
            return (Status::Skipped(format!("no comparable cases ({inconclusive} reference timeouts)")), last_rate);
        }
        let mut msg = format!("{compared} cases identical");
        if fell_back > 0 {
            msg.push_str(&format!(", {fell_back} handled by fallback"));
        }
        if inconclusive > 0 {
            msg.push_str(&format!(", {inconclusive} skipped (reference timed out)"));
        }
        (Status::Pass(msg), last_rate)
    }

    fn harness_cases(&self, ks: &KernelSession) -> Vec<Case> {
        let mut cases: Vec<Case> = ks.corpora.get("edge").cloned().unwrap_or_default();
        if let Some(r) = ks.corpora.get("rand-0") {
            cases.extend(r.iter().take(self.cfg.verify.harness_cases).cloned());
        }
        if let Some(b) = ks.corpora.get("bench") {
            cases.extend(b.iter().take(8).cloned());
        }
        cases
    }

    // ------------------------------------------------------------ session
    pub fn start_kernel(&mut self, function: &str, profile_share: Option<f64>) -> Result<KernelSession> {
        let contract = self.contract(function)?;
        let mut ks = KernelSession {
            contract,
            corpora: HashMap::new(),
            loaded: HashMap::new(),
            refs: HashMap::new(),
            failures: vec![],
            profile_share,
            captured: vec![],
        };
        let v = self.cfg.verify.clone();
        let c = ks.contract.clone();
        let edge = Generator::new(&c, v.seed ^ 0xED6E).edge_corpus(v.edge_cases);
        self.add_corpus(&mut ks, "edge", edge);
        // Real inputs from the workload, if any.
        if let (Some(script), true) = (self.cfg.project.workload.clone(), self.adapter.has("capture")) {
            let r = self.call_ok(
                "capture",
                json!({"script": script, "args": self.cfg.project.workload_args, "functions": [function], "limit": 64}),
                3600,
            );
            match r {
                Ok(r) => {
                    let samples = r["samples"][function].as_array().cloned().unwrap_or_default();
                    ks.captured = samples
                        .iter()
                        .filter_map(|s| s.as_array().and_then(|a| a.iter().map(|x| Value::from_json(x).ok()).collect()))
                        .collect();
                }
                Err(e) => self.log(format!("  capture failed: {e}")),
            }
        }
        let bench: Vec<Case> = if self.cfg.bench.use_captured && ks.captured.len() >= 4 {
            ks.captured.clone()
        } else {
            Generator::new(&c, v.seed ^ 0xBE7C).corpus(self.cfg.bench.corpus_cases, Mode::Bench { len: self.cfg.bench.len })
        };
        self.add_corpus(&mut ks, "bench", bench);
        if !ks.captured.is_empty() {
            let cap = ks.captured.clone();
            self.add_corpus(&mut ks, "captured", cap);
        }
        Ok(ks)
    }

    fn ensure_generation_corpora(&mut self, ks: &mut KernelSession, g: usize) -> Vec<String> {
        let v = self.cfg.verify.clone();
        let rid = format!("rand-{g}");
        let fid = format!("fuzz-{g}");
        if !ks.corpora.contains_key(&rid) {
            let c = ks.contract.clone();
            let mut gen = Generator::new(&c, v.seed.wrapping_add(g as u64 * 0x9E37_79B9));
            let rand = gen.corpus(v.differential_cases, Mode::Random { max_len: v.max_len });
            let mut fuzz = vec![];
            for k in 0..v.fuzz_cases {
                let base = if k % 2 == 0 && !ks.corpora["edge"].is_empty() {
                    ks.corpora["edge"][k % ks.corpora["edge"].len()].clone()
                } else {
                    rand[k % rand.len().max(1)].clone()
                };
                let mut m = gen.mutate(&base);
                if k % 3 == 0 {
                    m = gen.mutate(&m);
                }
                fuzz.push(m);
            }
            self.add_corpus(ks, &rid, rand);
            self.add_corpus(ks, &fid, fuzz);
        }
        vec![rid, fid]
    }

    fn glue_for(&mut self, ks: &KernelSession, cand: &Candidate) -> Result<Glue> {
        let r = self.call_ok("glue", json!({"contract": ks.contract, "ext_name": codegen::ext_name(cand)}), 60)?;
        let strs = |k: &str| -> Vec<String> {
            r[k].as_array().map(|a| a.iter().filter_map(|x| x.as_str().map(str::to_string)).collect()).unwrap_or_default()
        };
        Ok(Glue { source: r["source"].as_str().unwrap_or_default().to_string(), cflags: strs("cflags"), ldflags: strs("ldflags") })
    }

    // ------------------------------------------------------------ evaluate
    pub fn evaluate(&mut self, ks: &mut KernelSession, cand: Candidate, generation: usize) -> Evaluation {
        let mut ev = Evaluation {
            candidate: cand,
            generation,
            built: None,
            gates: vec![],
            level: None,
            speedup: None,
            fallback_rate: None,
            mca: None,
            failure: None,
            finalist: false,
        };
        let t = Instant::now();
        let glue = match self.glue_for(ks, &ev.candidate) {
            Ok(g) => g,
            Err(e) => {
                ev.failure = Some(format!("glue: {e}"));
                return ev;
            }
        };
        let store = self.state.join("candidates").join(ks.contract.function.replace('.', "_"));
        match build(&ev.candidate, &ks.contract, &self.tc, &glue, &store) {
            Ok(b) => {
                ev.gates.push(gate(Gate::Build, Status::Pass(format!("{} {}", self.tc.cc, ev.candidate.flags.join(" "))), t));
                ev.built = Some(b);
            }
            Err(log) => {
                let tail: Vec<&str> = log.lines().filter(|l| l.contains("error")).take(6).collect();
                let msg = if tail.is_empty() { log.lines().rev().take(6).collect::<Vec<_>>().join("\n") } else { tail.join("\n") };
                ev.gates.push(gate(Gate::Build, Status::Fail(msg.clone()), t));
                ev.failure = Some(format!("does not compile: {msg}"));
                ks.failures.push(format!("[{}] compile error: {msg}", ev.candidate.origin));
                return ev;
            }
        }
        let built = ev.built.clone().unwrap();

        // Assumption audit.
        let t = Instant::now();
        let chk = ks.contract.check_assumptions(&ev.candidate.assumptions);
        let st = if chk.ok() {
            Status::Pass(if chk.approved.is_empty() {
                "relies only on language semantics".into()
            } else {
                format!("relies on {}", chk.approved.iter().map(|(i, p)| format!("{i} ({p:?})")).collect::<Vec<_>>().join(", "))
            })
        } else {
            Status::Fail(format!(
                "unapproved assumptions: unknown {:?}, needs developer approval {:?}",
                chk.unknown, chk.needs_approval
            ))
        };
        let failed = st.failed();
        ev.gates.push(gate(Gate::Assumptions, st, t));
        if failed {
            ev.failure = Some("relies on unapproved assumptions".into());
            ks.failures.push(format!("[{}] declared assumptions not in the contract: {:?}", ev.candidate.origin, chk.unknown));
            return self.finish(ev);
        }

        // Memory harness first: never load a crashing kernel into the adapter.
        let t = Instant::now();
        let hcases = self.harness_cases(ks);
        let st = harness::guard_check(&ks.contract, &built, &self.tc, &hcases);
        let failed = st.failed();
        if failed {
            ks.failures.push(format!("[{}] memory error: {}", ev.candidate.origin, st.detail().lines().next().unwrap_or("")));
            ev.failure = Some("memory error in guard-page harness".into());
        }
        ev.gates.push(gate(Gate::MemoryGuard, st, t));
        if failed {
            return self.finish(ev);
        }

        // Differential (randomized + captured real inputs + benchmark inputs).
        let t = Instant::now();
        let ids = self.ensure_generation_corpora(ks, generation);
        let mut diff_ids = vec![ids[0].clone(), "bench".to_string()];
        if ks.corpora.contains_key("captured") {
            diff_ids.insert(1, "captured".into());
        }
        let (st, rate) = self.differential(ks, &built, &diff_ids);
        ev.fallback_rate = rate;
        if let Status::Fail(why) = &st {
            ks.failures.push(format!("[{}] wrong result: {why}", ev.candidate.origin));
            ev.failure = Some("differs from the reference".into());
        }
        let failed = st.failed();
        ev.gates.push(gate(Gate::Differential, st, t));
        if failed {
            return self.finish(ev);
        }

        // Edge cases + mutation fuzzing.
        let t = Instant::now();
        let (st, _) = self.differential(ks, &built, &["edge".to_string(), ids[1].clone()]);
        if let Status::Fail(why) = &st {
            ks.failures.push(format!("[{}] wrong result on an edge case: {why}", ev.candidate.origin));
            ev.failure = Some("fails edge cases".into());
        }
        let failed = st.failed();
        ev.gates.push(gate(Gate::EdgeFuzz, st, t));
        if failed {
            return self.finish(ev);
        }

        // Short benchmark against the reference.
        match self.benchmark(ks, &built, self.cfg.bench.rounds) {
            Ok(s) => ev.speedup = Some(s),
            Err(e) => ev.failure = Some(format!("benchmark failed: {e}")),
        }
        if let Some(asm) = &built.asm {
            ev.mca = codegen::mca_summary(&self.tc, asm);
        }
        self.finish(ev)
    }

    fn finish(&self, mut ev: Evaluation) -> Evaluation {
        ev.level = level_of(&ev.gates);
        ev
    }

    /// Interleaved, randomized-order benchmark of the candidate against the
    /// original implementation through the full call path (including the
    /// language boundary).
    pub fn benchmark(&mut self, ks: &mut KernelSession, built: &Built, rounds: usize) -> Result<SpeedupEstimate> {
        self.ensure(ks, "bench").map_err(|e| anyhow!("{e}"))?;
        let f = ks.contract.function.clone();
        let reference = json!({"kind": "reference"});
        let cand = impl_ref(built);
        let once = |s: &mut Self, imp: &J, inner: u64| -> Result<f64> {
            let r = s.call("bench", json!({"function": f, "impl": imp, "corpus": "bench", "inner": inner}), 600);
            match r {
                Ok(v) => Ok(v["ns"].as_f64().unwrap_or(f64::NAN) / inner as f64),
                Err(e) => {
                    let _ = s.adapter.restart();
                    Err(anyhow!("{e}"))
                }
            }
        };
        let t1 = once(self, &reference, 1)?;
        let target_ns = self.cfg.bench.sample_ms as f64 * 1e6;
        let inner = ((target_ns / t1.max(1.0)).ceil() as u64).clamp(1, 100_000);
        once(self, &cand, inner)?; // warm-up
        once(self, &reference, inner)?;
        let mut rng = Rng::derive(self.cfg.verify.seed, &built.ext_name);
        let (mut a, mut b) = (vec![], vec![]);
        for _ in 0..rounds.max(5) {
            if rng.chance(0.5) {
                a.push(once(self, &reference, inner)?);
                b.push(once(self, &cand, inner)?);
            } else {
                b.push(once(self, &cand, inner)?);
                a.push(once(self, &reference, inner)?);
            }
        }
        Ok(compare_samples(&a, &b, self.cfg.objective.metric, self.cfg.objective.confidence, rng.next_u64()))
    }

    // ------------------------------------------------------------ full gates
    fn overrides(&self, ks: &KernelSession, built: &Built) -> J {
        json!([{"function": ks.contract.function, "ext": built.ext_name, "lib": built.lib.display().to_string()}])
    }

    pub fn project_tests(&mut self, overrides: J) -> Status {
        let Some(cmd) = self.cfg.project.test_command.clone() else {
            return Status::Skipped("no [project] test_command configured".into());
        };
        if self.test_baseline.is_none() {
            let out = proc::sh(&cmd, &self.root, &BTreeMap::new(), Duration::from_secs(1800));
            self.test_baseline = Some(match out {
                Ok(o) if o.ok() => Ok(()),
                Ok(o) => Err(format!("{}: {}", o.describe(), o.tail(3))),
                Err(e) => Err(e.to_string()),
            });
        }
        if let Some(Err(e)) = &self.test_baseline {
            return Status::Skipped(format!("the test suite already fails on the original code ({e})"));
        }
        let env = match self.call_ok("test_env", json!({"overrides": overrides}), 60) {
            Ok(r) => serde_json::from_value::<BTreeMap<String, String>>(r["env"].clone()).unwrap_or_default(),
            Err(e) => return Status::Skipped(format!("adapter cannot inject candidates: {e}")),
        };
        match proc::sh(&cmd, &self.root, &env, Duration::from_secs(1800)) {
            Ok(o) if o.ok() => Status::Pass(format!("`{cmd}` passed with the native kernel(s) installed")),
            Ok(o) => Status::Fail(format!("`{cmd}` {}:\n{}", o.describe(), o.tail(15))),
            Err(e) => Status::Fail(e.to_string()),
        }
    }

    fn replay_once(&mut self, env: &BTreeMap<String, String>) -> Result<(String, f64), String> {
        let cmd = self.cfg.project.replay_command.clone().unwrap();
        match proc::sh(&cmd, &self.root, env, Duration::from_secs(3600)) {
            Ok(o) if o.ok() => Ok((o.stdout, o.elapsed.as_secs_f64())),
            Ok(o) => Err(format!("{}: {}", o.describe(), o.tail(5))),
            Err(e) => Err(e.to_string()),
        }
    }

    pub fn replay(&mut self, overrides: J) -> Status {
        let Some(cmd) = self.cfg.project.replay_command.clone() else {
            return Status::Skipped("no [project] replay_command configured".into());
        };
        if self.replay_baseline.is_none() {
            self.replay_baseline = Some(self.replay_once(&BTreeMap::new()));
        }
        let base = match self.replay_baseline.clone().unwrap() {
            Ok(b) => b,
            Err(e) => return Status::Skipped(format!("replay fails on the original code: {e}")),
        };
        let env = match self.call_ok("test_env", json!({"overrides": overrides}), 60) {
            Ok(r) => serde_json::from_value::<BTreeMap<String, String>>(r["env"].clone()).unwrap_or_default(),
            Err(e) => return Status::Skipped(format!("adapter cannot inject candidates: {e}")),
        };
        match self.replay_once(&env) {
            Ok((out, _)) if out == base.0 => Status::Pass(format!("`{cmd}` output identical ({} bytes)", out.len())),
            Ok((out, _)) => {
                let diff = base.0.lines().zip(out.lines()).position(|(a, b)| a != b).unwrap_or(0);
                Status::Fail(format!(
                    "output differs at line {}: expected {:?}, got {:?}",
                    diff + 1,
                    base.0.lines().nth(diff).unwrap_or(""),
                    out.lines().nth(diff).unwrap_or("")
                ))
            }
            Err(e) => Status::Fail(e),
        }
    }

    /// Interleaved end-to-end timing of the replay command.
    pub fn end_to_end(&mut self, overrides: J, runs: usize) -> Option<(f64, f64)> {
        self.cfg.project.replay_command.as_ref()?;
        let env = self.call_ok("test_env", json!({"overrides": overrides}), 60).ok()?;
        let env: BTreeMap<String, String> = serde_json::from_value(env["env"].clone()).ok()?;
        let (mut a, mut b) = (vec![], vec![]);
        for _ in 0..runs {
            a.push(self.replay_once(&BTreeMap::new()).ok()?.1);
            b.push(self.replay_once(&env).ok()?.1);
        }
        Some((bfa_core::stats::median(&a), bfa_core::stats::median(&b)))
    }

    fn formal(&mut self, ks: &mut KernelSession, built: &Built) -> Status {
        let limit = self.cfg.verify.exhaustive_limit as u128;
        let Some(size) = bfa_core::gen::domain_size(&ks.contract) else {
            return Status::Skipped(
                "input domain is unbounded (sequences, floats, or unrestricted ints); no proof backend for it yet".into(),
            );
        };
        if size > limit {
            return Status::Skipped(format!("domain has {size} points, above exhaustive_limit {limit}"));
        }
        let (cases, desc) = exhaustive_corpus(&ks.contract, limit).unwrap();
        let mut ids = vec![];
        for (i, chunk) in cases.chunks(20_000).enumerate() {
            let id = format!("exhaustive-{i}");
            self.add_corpus(ks, &id, chunk.to_vec());
            ids.push(id);
        }
        let (st, _) = self.differential(ks, built, &ids);
        for id in &ids {
            ks.corpora.remove(id);
            ks.refs.remove(id);
            let _ = self.call("drop_corpus", json!({"id": id}), 30);
        }
        let outside = if self.adapter.has("domain_guards") {
            "inputs outside it are routed to the original by the boundary guard"
        } else {
            "inputs outside it are NOT guarded by this adapter"
        };
        match st {
            Status::Pass(_) => Status::Pass(format!(
                "equivalent on every input in the declared domain — exhaustive enumeration of {desc}; {outside} (assumes purity and determinism)"
            )),
            other => other,
        }
    }

    /// Expensive gates for a finalist, plus held-out re-verification.
    pub fn finalize(&mut self, ks: &mut KernelSession, ev: &mut Evaluation) {
        let Some(built) = ev.built.clone() else { return };
        ev.finalist = true;
        let v = self.cfg.verify.clone();
        // Held-out differential: a fresh seed no generator has ever seen.
        if !ks.corpora.contains_key("heldout") {
            let c = ks.contract.clone();
            let cases = Generator::new(&c, v.seed.rotate_left(29) ^ 0xD1B5_4A32_D192_ED03).corpus(v.final_cases, Mode::Random { max_len: v.max_len * 2 });
            self.add_corpus(ks, "heldout", cases);
        }
        let t = Instant::now();
        let (st, _) = self.differential(ks, &built, &["heldout".to_string()]);
        let st = match st {
            Status::Pass(m) => Status::Pass(format!("held-out re-verification: {m}")),
            other => other,
        };
        ev.gates.push(gate(Gate::Differential, st, t));
        let t = Instant::now();
        let hcases = self.harness_cases(ks);
        let st = harness::sanitizer_check(&ks.contract, &ev.candidate, &built, &self.tc, &hcases);
        ev.gates.push(gate(Gate::Sanitizers, st, t));
        let ov = self.overrides(ks, &built);
        let t = Instant::now();
        let st = self.project_tests(ov.clone());
        ev.gates.push(gate(Gate::ProjectTests, st, t));
        let t = Instant::now();
        let st = self.replay(ov);
        ev.gates.push(gate(Gate::Replay, st, t));
        let t = Instant::now();
        let st = self.formal(ks, &built);
        ev.gates.push(gate(Gate::Formal, st, t));
        ev.level = level_of(&ev.gates);
        if !any_failed(&ev.gates) {
            match self.benchmark(ks, &built, self.cfg.bench.final_rounds) {
                Ok(s) => ev.speedup = Some(s),
                Err(e) => ev.failure = Some(format!("final benchmark failed: {e}")),
            }
        } else {
            let first = ev.gates.iter().find(|g| g.status.failed()).map(|g| g.gate.title()).unwrap_or("?");
            ev.failure = Some(format!("failed final gate: {first}"));
        }
    }

    // ------------------------------------------------------------ search
    fn seeds(&mut self, ks: &KernelSession, kc: Option<&KernelCfg>) -> (Vec<Candidate>, Vec<String>) {
        let mut out = vec![];
        let mut notes = vec![];
        let base_flags = vec!["-O2".to_string()];
        if self.adapter.has("lower") {
            match self.call_ok("lower", json!({"contract": ks.contract, "prototype": ks.contract.c_prototype()}), 60) {
                Ok(r) => {
                    if let Some(src) = r["source"].as_str() {
                        let mut c = Candidate::new(&ks.contract, &self.tc, "lowering", None, SourceLang::C, src.to_string(), base_flags.clone());
                        c.rationale = r["notes"].as_str().unwrap_or("").to_string();
                        out.push(c);
                    } else if let Some(u) = r["unsupported"].as_str() {
                        notes.push(format!("deterministic lowering declined: {u}"));
                    }
                }
                Err(e) => notes.push(format!("lowering failed: {e}")),
            }
        }
        for file in kc.map(|k| k.candidates.clone()).unwrap_or_default() {
            let path = self.root.join(&file);
            let Some(lang) = SourceLang::from_path(&path) else {
                notes.push(format!("{file}: unknown candidate type (use .c, .s or .ll)"));
                continue;
            };
            match std::fs::read_to_string(&path) {
                Ok(src) => {
                    let mut c = Candidate::new(&ks.contract, &self.tc, &format!("user:{file}"), None, lang, src.clone(), base_flags.clone());
                    c.assumptions = declared_assumptions(&src);
                    out.push(c);
                }
                Err(e) => notes.push(format!("{file}: {e}")),
            }
        }
        (out, notes)
    }

    fn ai_candidate(&mut self, ks: &mut KernelSession, parent: Option<&Evaluation>, calls: &mut usize) -> Option<Candidate> {
        if self.ai.is_none() || *calls == 0 {
            return None;
        }
        *calls -= 1;
        let parent_result = parent.map(|p| {
            format!(
                "Verified at {}; {}.",
                p.level.map_or("-".into(), |l| l.to_string()),
                p.speedup.as_ref().map_or("not benchmarked".into(), |s| format!("{} vs the original", s.describe()))
            )
        });
        let prompt = build_prompt(&PromptContext {
            contract: &ks.contract,
            target: self.tc.describe(),
            parent_source: parent.map(|p| p.candidate.source.as_str()),
            parent_result,
            asm_excerpt: parent.and_then(|p| p.built.as_ref()).and_then(|b| b.asm.as_ref()).and_then(|a| codegen::asm_excerpt(a, 60)),
            mca: parent.and_then(|p| p.mca.clone()),
            failures: &ks.failures,
            profile_share: ks.profile_share,
        });
        let provider = self.ai.as_ref().unwrap();
        let name = provider.name();
        self.log(format!("  asking {name} for a candidate…"));
        let text = match provider.complete(ai::SYSTEM_PROMPT, &prompt) {
            Ok(t) => t,
            Err(e) => {
                self.log(format!("  AI provider error: {e}"));
                return None;
            }
        };
        match parse_response(&text) {
            Ok(p) => {
                let flags = parent.map_or(vec!["-O3".to_string()], |e| e.candidate.flags.clone());
                let mut c = Candidate::new(&ks.contract, &self.tc, &format!("ai:{name}"), parent.map(|e| e.candidate.id.clone()), p.lang, p.source, flags);
                c.assumptions = p.assumptions;
                c.rationale = p.rationale;
                Some(c)
            }
            Err(e) => {
                ks.failures.push(format!("[ai] unusable response: {e}"));
                self.log(format!("  AI response unusable: {e}"));
                None
            }
        }
    }

    fn flag_children(&self, ks: &KernelSession, parent: &Evaluation, tried: &HashSet<(String, String)>, n: usize) -> Vec<Candidate> {
        let mut space: Vec<&[&str]> = FLAG_SPACE.to_vec();
        if !ks.contract.compare.is_exact() {
            space.extend(TOLERANT_FLAG_SPACE.iter().copied());
        }
        let src_key = source_key(&parent.candidate);
        space
            .iter()
            .map(|s| expand_flags(s, &self.tc))
            .filter(|f| !tried.contains(&(src_key.clone(), f.join(" "))))
            .take(n)
            .map(|f| {
                let mut c = Candidate::new(
                    &ks.contract,
                    &self.tc,
                    &format!("{}+flags", parent.candidate.origin.trim_end_matches("+flags")),
                    Some(parent.candidate.id.clone()),
                    parent.candidate.lang,
                    parent.candidate.source.clone(),
                    f,
                );
                c.assumptions = parent.candidate.assumptions.clone();
                c.rationale = parent.candidate.rationale.clone();
                c
            })
            .collect()
    }

    fn describe_eval(e: &Evaluation) -> String {
        let lvl = e.level.map_or("✗".to_string(), |l| format!("{l:?}"));
        let speed = e.speedup.as_ref().map_or(String::new(), |s| format!(" {}", s.describe()));
        let fb = e.fallback_rate.filter(|r| *r > 0.0).map_or(String::new(), |r| format!(" fallback {:.0}%", r * 100.0));
        let why = e.failure.as_ref().map_or(String::new(), |f| format!(" — {f}"));
        format!("{lvl}{speed}{fb}{why}")
    }

    pub fn optimize_kernel(&mut self, function: &str, profile_share: Option<f64>) -> KernelReport {
        let t0 = Instant::now();
        let mut report = KernelReport {
            function: function.to_string(),
            signature: String::new(),
            status: "skipped".into(),
            reason: None,
            profile_share,
            contract: None,
            winner: None,
            evaluations: vec![],
            artifacts: vec![],
            captured_inputs: 0,
            seconds: 0.0,
        };
        self.log(format!("\n▶ {function}"));
        let mut ks = match self.start_kernel(function, profile_share) {
            Ok(k) => k,
            Err(e) => {
                report.reason = Some(format!("{e:#}"));
                self.log(format!("  skipped: {e:#}"));
                return report;
            }
        };
        report.signature = ks.contract.summary();
        report.contract = Some(ks.contract.clone());
        report.captured_inputs = ks.captured.len();
        let kc = self.cfg.kernel(function).cloned();
        let budget = self.cfg.budget.clone();
        let deadline = t0 + Duration::from_secs(budget.time_limit_secs);
        let mut ai_calls = self.cfg.ai.calls_per_kernel;
        let mut tried: HashSet<(String, String)> = HashSet::new();
        let mut evals: Vec<Evaluation> = vec![];

        let (mut seeds, notes) = self.seeds(&ks, kc.as_ref());
        for n in &notes {
            self.log(format!("  {n}"));
        }
        if seeds.is_empty() {
            if let Some(c) = self.ai_candidate(&mut ks, None, &mut ai_calls) {
                seeds.push(c);
            }
        }
        if seeds.is_empty() {
            report.reason = Some(if notes.is_empty() { "no candidate generator applies".into() } else { notes.join("; ") });
            self.log("  no candidates: keeping the original");
            report.seconds = t0.elapsed().as_secs_f64();
            return report;
        }
        let run = |s: &mut Self, ks: &mut KernelSession, c: Candidate, g: usize, evals: &mut Vec<Evaluation>, tried: &mut HashSet<(String, String)>| {
            tried.insert((source_key(&c), c.flags.join(" ")));
            let e = s.evaluate(ks, c, g);
            s.log(format!("  gen{g} {:<44} {}", e.candidate.label(), Self::describe_eval(&e)));
            evals.push(e);
        };
        for c in seeds {
            run(self, &mut ks, c, 0, &mut evals, &mut tried);
        }
        for g in 1..=budget.generations {
            if Instant::now() > deadline || evals.len() >= budget.max_candidates {
                break;
            }
            let mut parents: Vec<usize> = (0..evals.len()).filter(|&i| evals[i].correct()).collect();
            parents.sort_by(|&a, &b| evals[b].score().total_cmp(&evals[a].score()));
            parents.truncate(budget.beam_width);
            if parents.is_empty() {
                // Nothing correct yet: let the AI try to repair from failures.
                if let Some(c) = self.ai_candidate(&mut ks, None, &mut ai_calls) {
                    run(self, &mut ks, c, g, &mut evals, &mut tried);
                    continue;
                }
                break;
            }
            let mut children = vec![];
            for (rank, &p) in parents.iter().enumerate() {
                children.extend(self.flag_children(&ks, &evals[p], &tried, if rank == 0 { 2 } else { 1 }));
                if rank == 0 {
                    let parent = evals[p].clone();
                    if let Some(c) = self.ai_candidate(&mut ks, Some(&parent), &mut ai_calls) {
                        children.push(c);
                    }
                }
            }
            if children.is_empty() {
                break;
            }
            for c in children {
                if Instant::now() > deadline || evals.len() >= budget.max_candidates {
                    break;
                }
                let key = (source_key(&c), c.flags.join(" "));
                if tried.contains(&key) {
                    continue;
                }
                run(self, &mut ks, c, g, &mut evals, &mut tried);
            }
        }

        // Finalists: highest quick speedup first; only plausible improvements.
        let min_level = Level::parse(&self.cfg.objective.min_level).unwrap_or(Level::V3);
        let min_imp = self.cfg.objective.min_improvement;
        let mut order: Vec<usize> = (0..evals.len())
            .filter(|&i| evals[i].correct() && evals[i].speedup.as_ref().is_some_and(|s| s.speedup > 1.0 + min_imp))
            .collect();
        order.sort_by(|&a, &b| evals[b].score().total_cmp(&evals[a].score()));
        for &i in order.iter().take(budget.finalists) {
            let mut ev = evals[i].clone();
            self.finalize(&mut ks, &mut ev);
            let ok = ev.level.is_some_and(|l| l >= min_level)
                && !any_failed(&ev.gates)
                && ev.speedup.as_ref().is_some_and(|s| s.is_improvement(min_imp));
            self.log(format!("  final {:<43} {}", ev.candidate.label(), Self::describe_eval(&ev)));
            evals[i] = ev;
            if ok {
                report.winner = Some(i);
                break;
            }
        }
        report.status = match report.winner {
            Some(_) => "optimized".into(),
            None => "baseline".into(),
        };
        if report.winner.is_none() {
            report.reason = Some(if order.is_empty() {
                "no correct candidate was measurably faster than the original".into()
            } else {
                format!("no finalist reached {min_level:?} with a significant speedup")
            });
        }
        if let Some(w) = report.winner {
            report.artifacts = self.export_artifacts(&ks, &evals[w]);
        }
        report.evaluations = evals;
        report.seconds = t0.elapsed().as_secs_f64();
        report
    }

    fn export_artifacts(&self, ks: &KernelSession, ev: &Evaluation) -> Vec<String> {
        let Some(b) = &ev.built else { return vec![] };
        let dir = self.state.join("out").join(ks.contract.function.replace('.', "_"));
        let _ = std::fs::create_dir_all(&dir);
        let mut out = vec![];
        let mut copy = |src: &Path, name: &str| {
            if src.exists() && std::fs::copy(src, dir.join(name)).is_ok() {
                out.push(dir.join(name).display().to_string());
            }
        };
        copy(&b.kernel_src, b.kernel_src.file_name().unwrap().to_str().unwrap());
        copy(&b.dir.join("bfa_kernel.h"), "bfa_kernel.h");
        if let Some(a) = &b.asm {
            copy(a, "kernel.s");
        }
        if let Some(i) = &b.ir {
            copy(i, "kernel.ll");
        }
        copy(&b.lib, &format!("{}.so", b.ext_name));
        let _ = std::fs::write(dir.join("contract.json"), serde_json::to_string_pretty(&ks.contract).unwrap_or_default());
        out.push(dir.join("contract.json").display().to_string());
        out
    }

    /// Optimize the given functions (or pick them from discovery + profile).
    pub fn optimize(&mut self, only: &[String]) -> Result<RunReport> {
        let mut shares: HashMap<String, f64> = HashMap::new();
        let mut profile_wall = None;
        if self.cfg.project.workload.is_some() && self.adapter.has("profile") {
            self.log("profiling workload…");
            match self.profile() {
                Ok(p) => {
                    profile_wall = p["wall_s"].as_f64();
                    for f in p["functions"].as_array().cloned().unwrap_or_default() {
                        if let (Some(n), Some(s)) = (f["function"].as_str(), f["cum_frac"].as_f64()) {
                            shares.insert(n.to_string(), s);
                        }
                    }
                }
                Err(e) => self.log(format!("profiling failed: {e:#}")),
            }
        }
        let mut targets: Vec<String> = if !only.is_empty() {
            only.to_vec()
        } else if !self.cfg.kernels.is_empty() {
            self.cfg.kernels.iter().filter(|k| !k.skip).map(|k| k.function.clone()).collect()
        } else {
            let found = self.discover()?;
            found
                .iter()
                .filter(|f| f["supported"].as_bool() == Some(true))
                .filter_map(|f| f["function"].as_str().map(str::to_string))
                .filter(|f| shares.is_empty() || shares.get(f).copied().unwrap_or(0.0) >= self.cfg.project.min_profile_share)
                .collect()
        };
        if !shares.is_empty() {
            targets.sort_by(|a, b| shares.get(b).unwrap_or(&0.0).total_cmp(shares.get(a).unwrap_or(&0.0)));
        }
        if targets.is_empty() {
            bail!("nothing to optimize: no [[kernel]] configured and no supported hot function found");
        }
        let mut kernels = vec![];
        for f in &targets {
            let share = shares.get(f).copied();
            kernels.push(self.optimize_kernel(f, share));
        }
        // Integration: all winners installed together.
        let winners: Vec<J> = kernels
            .iter()
            .filter_map(|k| {
                let e = &k.evaluations[k.winner?];
                let b = e.built.as_ref()?;
                Some(json!({"function": k.function, "ext": b.ext_name, "lib": b.lib.display().to_string()}))
            })
            .collect();
        let mut integration = vec![];
        let mut emitted = None;
        let mut e2e = None;
        if !winners.is_empty() {
            self.log("\nintegration: all optimized kernels installed together");
            let ov = J::Array(winners.clone());
            let t = Instant::now();
            let st = self.project_tests(ov.clone());
            integration.push(gate(Gate::ProjectTests, st, t));
            let t = Instant::now();
            let st = self.replay(ov.clone());
            integration.push(gate(Gate::Replay, st, t));
            for g in &integration {
                self.log(format!("  {:<22} {} {}", g.gate.title(), g.status.label(), g.status.detail().lines().next().unwrap_or("")));
            }
            if !any_failed(&integration) {
                e2e = self.end_to_end(ov, 5);
                let out_dir = self.state.join("out").join(&self.cfg.project.adapter);
                match self.call_ok("emit", json!({"kernels": winners, "out_dir": out_dir.display().to_string()}), 120) {
                    Ok(r) => emitted = Some(r),
                    Err(e) => self.log(format!("emit failed: {e}")),
                }
            }
        }
        Ok(RunReport {
            project: self.cfg.project.name.clone(),
            target: self.tc.clone(),
            adapter: self.adapter.info.clone(),
            kernels,
            emitted,
            integration,
            end_to_end: e2e,
            profile_wall_s: profile_wall,
        })
    }

    /// Verify (and benchmark) a single hand-written candidate end to end.
    pub fn verify_file(&mut self, function: &str, file: &Path, flags: Vec<String>) -> Result<Evaluation> {
        let mut ks = self.start_kernel(function, None)?;
        let src = std::fs::read_to_string(file).with_context(|| format!("reading {}", file.display()))?;
        let lang = SourceLang::from_path(file).ok_or_else(|| anyhow!("candidate must be .c, .s or .ll"))?;
        let mut c = Candidate::new(&ks.contract, &self.tc, &format!("user:{}", file.display()), None, lang, src.clone(), flags);
        c.assumptions = declared_assumptions(&src);
        let mut ev = self.evaluate(&mut ks, c, 0);
        if ev.correct() {
            self.finalize(&mut ks, &mut ev);
        }
        Ok(ev)
    }
}

/// Search dedup key: same code and same declared assumptions (assumptions
/// change whether a candidate is acceptable, so they are part of identity).
fn source_key(c: &Candidate) -> String {
    bfa_core::hash::hash_parts([c.source.as_bytes(), c.assumptions.join(",").as_bytes()])
}

/// Hand-written candidates declare assumptions in a comment:
/// `// bfa:assumes dev.domain.xs, inferred.pure`
pub fn declared_assumptions(src: &str) -> Vec<String> {
    src.lines()
        .filter_map(|l| l.split_once("bfa:assumes").map(|(_, r)| r))
        .flat_map(|r| r.split([',', ' ']).map(|s| s.trim().trim_end_matches("*/").trim().to_string()))
        .filter(|s| !s.is_empty())
        .collect()
}

#[cfg(test)]
mod tests {
    #[test]
    fn parses_declared_assumptions() {
        let src = "/* bfa:assumes dev.domain.xs, inferred.pure */\nint x;\n// bfa:assumes lang.py.floor_div\n";
        assert_eq!(super::declared_assumptions(src), vec!["dev.domain.xs", "inferred.pure", "lang.py.floor_div"]);
    }
}
