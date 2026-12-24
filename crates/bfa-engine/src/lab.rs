//! The native lab: contract → candidates → gates → search, for one function.
//!
//! ```text
//! contract (adapter facts + bfa.toml) → corpora (edge, lanes, random, fuzz, captured)
//!   → seeds (the adapter's lowering straight to assembly, hand-written
//!     assembly, a model's assembly) → evaluate → beam search
//!       (assembly-level edits of the best kernel, model mutations fed with
//!        failures and the parent's assembly)
//!   → finalists: held-out re-verification, exhaustive proof
//! ```
//!
//! Every candidate is assembly, written directly: nothing is compiled. The
//! object the gates check is assembled from the very file a port ships.
//!
//! The lab runs inside a checkout of the frozen snapshot, never the user's
//! project. Its output is a kernel proposal; whether the kernel ships is
//! decided by patch-level verification (`verify.rs`) in fresh checkouts.

use crate::adapter::{adapter_command, Adapter, RpcError};
use crate::ai::{self, build_prompt, parse_response, PromptContext, Provider};
use crate::codegen::{self, build, Built, Candidate, Glue};
use crate::config::{Config, KernelCfg};
use crate::harness;
use crate::model::Target;
use crate::toolchain::Toolchain;
use anyhow::{anyhow, bail, Context, Result};
use bfa_core::gen::{exhaustive_corpus, Case, Generator, Mode, LANE_LEN, LANE_MAX_LEN};
use bfa_core::level::{any_failed, level_of};
use bfa_core::rng::Rng;
use bfa_core::stats::{compare_rounds, compare_samples, Metric, SpeedupEstimate};
use bfa_core::Ty;
use bfa_core::{compare, Contract, Gate, GateResult, Level, Outcome, Status, Value, Verdict};
use serde::Serialize;
use serde_json::{json, Value as J};
use std::collections::{HashMap, HashSet};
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

pub struct KernelSession {
    pub contract: Contract,
    corpora: HashMap<String, Vec<Case>>,
    loaded: HashMap<String, u64>,
    refs: HashMap<String, Vec<Outcome>>,
    /// Inputs the original did not finish in time, by corpus. They have left
    /// it: they are no evidence either way, and no kernel has to run them.
    unfinished: HashMap<String, usize>,
    pub failures: Vec<String>,
    pub profile_share: Option<f64>,
    pub captured: Vec<Case>,
    /// What generated cases start from, where the kernel's parameters are not the function's own.
    seeds: Vec<Case>,
    /// How long the original ran for generated cases.
    waited: Duration,
}

/// A shared progress sink.
pub type Logger = std::sync::Arc<dyn Fn(&str) + Send + Sync>;

pub struct Lab {
    pub cfg: Config,
    pub root: PathBuf,
    pub state: PathBuf,
    pub tc: Toolchain,
    pub adapter: Adapter,
    pub ai: Option<Box<dyn Provider>>,
    pub verbose: bool,
    /// Where progress goes (default: stderr).
    pub logger: Option<Logger>,
}

/// Lab verification settings gathered from `[proof]` and `[native.lab]`.
#[derive(Clone, Debug)]
struct V {
    seed: u64,
    differential_cases: usize,
    final_cases: usize,
    max_len: usize,
    edge_cases: usize,
    fuzz_cases: usize,
    harness_cases: usize,
    case_timeout_ms: u64,
    exhaustive_limit: u64,
}

/// How much longer than the original's limit another version of a function may take over one input: slow is not wrong.
pub const PATIENCE: u64 = 4;
/// About how long the rounds of one benchmark may take.
const BENCH_NS: f64 = 20e9;
/// How long the original should take for the calls of a benchmark: some of them do where all take longer.
const PASS_NS: f64 = 0.2e9;
/// Once the original has run this long for the corpora, those of the first generation do for the next ones too.
const LONG: Duration = Duration::from_secs(4);
/// The failure of a kernel that is right and of no use.
const HANDS_BACK: &str = "hands every call like the workload's back to the original";
/// Corpora that enumerate a function's whole domain.
const EXHAUSTIVE: &str = "exhaustive-";
/// Corpora of generated cases, by how their names start.
const MADE_UP: [&str; 5] = ["edge", "lanes", "rand-", "fuzz-", "heldout"];
/// The outcome of values that make no arguments of the function: whatever runs them, they show nothing.
const NOT_A_CASE: &str = "BFA:NotACase";
/// Small calls to make from the captured ones.
const SMALL_CALLS: usize = 48;
/// Elements of a corpus that varies whole calls.
const VARIED_ELEMS: usize = 1 << 20;

/// Calls of a function as its kernel sees them.
#[derive(Default)]
pub struct TypedCalls {
    pub calls: Vec<Case>,
    /// Smaller calls made of these, for generated cases to start from.
    pub small: Vec<Case>,
}

/// Does the kernel take other parameters than the function: the numbers in its objects, tuples and nested lists?
fn has_layout(c: &Contract) -> bool {
    c.adapter.get("layout").is_some_and(J::is_object)
}

type Caller<'a> = &'a mut dyn FnMut(&str, J) -> Result<J>;

/// The captured calls that a kernel for the contract could get, with its parameters.
pub fn typed_calls(c: &Contract, captured: Vec<Case>, seed: u64, call: Caller) -> Result<TypedCalls> {
    if !has_layout(c) {
        return Ok(TypedCalls { calls: captured.into_iter().filter(|x| case_fits(c, x)).collect(), small: vec![] });
    }
    let cases: Vec<Vec<J>> = captured.iter().map(|c| c.iter().map(Value::to_json).collect()).collect();
    let r = call("flatten", json!({"contract": c, "cases": cases, "count": SMALL_CALLS, "seed": seed}))?;
    let typed = |key: &str| -> Vec<Case> {
        let of = |case: &J| case.as_array()?.iter().map(|v| Value::from_json(v).ok()).collect::<Option<Case>>();
        r[key].as_array().into_iter().flatten().filter_map(of).filter(|x| case_fits(c, x)).collect()
    };
    let (calls, mut small) = (typed("cases"), typed("small"));
    if small.is_empty() {
        // The smallest that there are.
        small = calls.clone();
        small.sort_by_key(case_elems);
        small.truncate(8);
    }
    Ok(TypedCalls { calls, small })
}

/// Generated inputs in the order of their largest integer argument. Such an
/// argument often bounds a loop, and the original's time for a corpus is
/// limited: it should get to as many inputs as possible.
pub fn quick_first(mut cases: Vec<Case>) -> Vec<Case> {
    cases.sort_by_cached_key(|case| case.iter().filter_map(Value::as_i128).map(i128::unsigned_abs).max().unwrap_or(0));
    cases
}

fn impl_ref(b: &Built) -> J {
    json!({"kind": "native", "lib": b.lib.display().to_string(), "ext": b.ext_name})
}

fn gate(g: Gate, status: Status, start: Instant) -> GateResult {
    GateResult { gate: g, status, millis: start.elapsed().as_millis() as u64 }
}

fn render_case(c: &Contract, case: &Case) -> String {
    c.params.iter().zip(case).map(|(p, v)| format!("{}={}", p.name, v.render(6))).collect::<Vec<_>>().join(", ")
}

impl Lab {
    /// Open a lab rooted at a checkout of the snapshot; `state` holds builds.
    pub fn open(root: &Path, cfg: Config, state: &Path, tc: Option<Toolchain>) -> Result<Lab> {
        let root = root.canonicalize().with_context(|| format!("lab root {}", root.display()))?;
        let state = state.to_path_buf();
        std::fs::create_dir_all(&state)?;
        let tc = match tc {
            Some(t) => t,
            None => Toolchain::detect(&cfg.native.target(), &state.join("probe"))?,
        };
        let pin = cfg.native.bench.cpu.unwrap_or(tc.cpu_count.saturating_sub(1));
        let cmd = adapter_command(&cfg.project.language, &cfg.project.python, &state)?;
        // Every candidate is held against the function's own code, in a ported project too.
        let init = json!({"root": root.display().to_string(), "state_dir": state.display().to_string(), "pin_cpu": pin, "types": cfg.types});
        let adapter = Adapter::start(cmd, &root, init, false, cfg.env())?;
        let ai = ai::provider(&cfg.ai, &state.join("ai"))?;
        Ok(Lab { cfg, root, state, tc, adapter, ai, verbose: true, logger: None })
    }

    fn v(&self) -> V {
        let l = &self.cfg.native.lab;
        V {
            seed: self.cfg.proof.seed,
            differential_cases: l.differential_cases,
            final_cases: l.final_cases,
            max_len: l.max_len,
            edge_cases: l.edge_cases,
            fuzz_cases: l.fuzz_cases,
            harness_cases: l.harness_cases,
            case_timeout_ms: self.cfg.proof.case_timeout_ms,
            exhaustive_limit: l.exhaustive_limit,
        }
    }

    pub fn log(&self, msg: impl AsRef<str>) {
        if !self.verbose {
            return;
        }
        match &self.logger {
            Some(l) => l(msg.as_ref()),
            None => eprintln!("{}", msg.as_ref()),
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

    /// Any adapter call (restarts the adapter after a crash or timeout).
    pub fn call_raw(&mut self, method: &str, params: J, secs: u64) -> Result<J> {
        self.call_ok(method, params, secs)
    }

    // ------------------------------------------------------------ queries
    pub fn discover(&mut self) -> Result<Vec<J>> {
        let r = self.call_ok("discover", json!({}), 300)?;
        Ok(r["functions"].as_array().cloned().unwrap_or_default())
    }

    /// Build the contract: adapter facts + developer configuration.
    pub fn contract(&mut self, function: &str) -> Result<Contract> {
        let r = self.call_ok("inspect", json!({"function": function}), 120)?;
        finish_contract(&self.cfg, function, r)
    }

    // ------------------------------------------------------------ corpora
    fn ensure(&mut self, ks: &mut KernelSession, id: &str) -> Result<(), RpcError> {
        if ks.loaded.get(id) == Some(&self.adapter.generation) {
            return Ok(());
        }
        #[derive(serde::Serialize)]
        struct Params<'a> {
            id: &'a str,
            contract: &'a Contract,
            cases: Vec<Vec<J>>,
        }
        let cases = ks.corpora[id].iter().map(|c| c.iter().map(Value::to_json).collect()).collect();
        self.adapter.call_with("load_corpus", &Params { id, contract: &ks.contract, cases }, Duration::from_secs(300))?;
        ks.loaded.insert(id.to_string(), self.adapter.generation);
        Ok(())
    }

    fn add_corpus(&self, ks: &mut KernelSession, id: &str, cases: Vec<Case>) {
        ks.corpora.insert(id.to_string(), cases);
        ks.loaded.remove(id);
        ks.refs.remove(id);
        ks.unfinished.remove(id);
    }

    /// `limit`: how long the whole corpus may take. The original has one; a
    /// kernel runs every case the original finished, with time to spare.
    fn run_impl(&mut self, ks: &mut KernelSession, id: &str, imp: J, limit: Option<Duration>) -> Result<Vec<Outcome>, RpcError> {
        self.ensure(ks, id)?;
        let n = ks.corpora[id].len() as u64;
        let each = self.v().case_timeout_ms * if limit.is_some() { 1 } else { PATIENCE };
        let mut params = json!({"function": ks.contract.function, "impl": imp, "corpus": id, "timeout_ms": each});
        if let Some(l) = limit {
            params["budget_ms"] = json!(l.as_millis() as u64);
            // There are enough made-up cases: one that takes long is not worth its time.
            params["made_up"] = json!(MADE_UP.iter().any(|m| id.starts_with(m)));
        }
        let r = self.call("execute", params, 60 + n.saturating_mul(each) / 1000)?;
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
        let limit = self.cfg.proof.corpus_timeout.0 * if id.starts_with(EXHAUSTIVE) { 6 } else { 1 };
        let start = Instant::now();
        let outcomes = self.run_impl(ks, id, json!({"kind": "reference"}), Some(limit));
        if MADE_UP.iter().any(|m| id.starts_with(m)) {
            ks.waited += start.elapsed();
        }
        let mut r = match outcomes {
            Ok(r) => r,
            Err(e) => {
                self.adapter.restart()?;
                bail!("reference implementation failed on corpus {id}: {e}");
            }
        };
        let nothing = |o: &Outcome| o.error.as_deref() == Some(NOT_A_CASE);
        if r.iter().any(nothing) {
            let mut real = r.iter().map(|o| !nothing(o));
            ks.corpora.get_mut(id).unwrap().retain(|_| real.next().unwrap_or(false));
            r.retain(|o| !nothing(o));
            ks.loaded.remove(id);
        }
        let unfinished = r.iter().filter(|o| o.timeout).count();
        if unfinished > 0 {
            let mut done = r.iter().map(|o| !o.timeout);
            ks.corpora.get_mut(id).unwrap().retain(|_| done.next().unwrap_or(false));
            r.retain(|o| !o.timeout);
            ks.loaded.remove(id);
            ks.unfinished.insert(id.to_string(), unfinished);
        }
        ks.refs.insert(id.to_string(), r.clone());
        Ok(r)
    }

    /// Differential comparison over several corpora. Returns the status and
    /// the fallback rate observed on the last corpus.
    fn differential(&mut self, ks: &mut KernelSession, built: &Built, ids: &[String]) -> (Status, Option<f64>) {
        let mut compared = 0usize;
        let mut left_out = 0usize;
        let mut fell_back = 0usize;
        let mut last_rate = None;
        for id in ids {
            let reference = match self.reference(ks, id) {
                Ok(r) => r,
                Err(e) => return (Status::Skipped(format!("{e}")), None),
            };
            left_out += ks.unfinished.get(id).copied().unwrap_or(0);
            if reference.is_empty() {
                continue;
            }
            let got = match self.run_impl(ks, id, impl_ref(built), None) {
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
                    Verdict::Inconclusive => left_out += 1,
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
            return (Status::Skipped(format!("no comparable cases (the original finished none of {left_out} in time)")), last_rate);
        }
        let mut msg = format!("{compared} cases identical");
        if fell_back > 0 {
            msg.push_str(&format!(", {fell_back} handled by fallback"));
        }
        if left_out > 0 {
            msg.push_str(&format!(", {left_out} left out (the original did not finish them in time)"));
        }
        (Status::Pass(msg), last_rate)
    }

    fn harness_cases(&self, ks: &KernelSession) -> Vec<Case> {
        let mut cases: Vec<Case> = ks.corpora.get("edge").cloned().unwrap_or_default();
        // every tail length against the guard page: a vector loop's over-read
        if let Some(l) = ks.corpora.get("lanes") {
            cases.extend(l.iter().cloned());
        }
        if let Some(r) = ks.corpora.get("rand-0") {
            let want = self.v().harness_cases.max(1);
            cases.extend(r.iter().step_by(r.len().div_ceil(want).max(1)).cloned());
        }
        if let Some(b) = ks.corpora.get("bench") {
            cases.extend(b.iter().take(8).cloned());
        }
        cases
    }

    // ------------------------------------------------------------ session
    pub fn start_kernel(&mut self, function: &str, profile_share: Option<f64>, captured: Vec<Case>) -> Result<KernelSession> {
        let contract = self.contract(function)?;
        let v = self.v();
        let recorded = captured.len();
        let typed = typed_calls(&contract, captured, v.seed, &mut |method, params| self.call_ok(method, params, 300))?;
        if has_layout(&contract) && typed.small.is_empty() {
            // Made-up numbers alone are hardly ever the arguments of such a function: a kernel would pass on nothing.
            bail!("none of the {recorded} recorded calls can be made again, and a kernel for its arguments is tested with variations of them");
        }
        let mut ks = KernelSession {
            contract,
            corpora: HashMap::new(),
            loaded: HashMap::new(),
            refs: HashMap::new(),
            unfinished: HashMap::new(),
            failures: vec![],
            profile_share,
            captured: within_budget(typed.calls, case_elems, CAPTURED_ELEMS),
            seeds: typed.small,
            waited: Duration::ZERO,
        };
        let c = ks.contract.for_cases();
        let edge = varied(&ks.seeds, Generator::new(&c, v.seed ^ 0xED6E).near(&ks.seeds).edge_corpus(v.edge_cases));
        self.add_corpus(&mut ks, "edge", quick_first(edge));
        let lanes = varied(&ks.seeds, Generator::new(&c, v.seed ^ 0x1A7E).near(&ks.seeds).lane_corpus(v.edge_cases));
        if !lanes.is_empty() {
            self.add_corpus(&mut ks, "lanes", quick_first(lanes));
        }
        // A few captured calls may be the small ones: large arrays are not captured. Made-up ones are no better where
        // they would be variations of these.
        let enough = if ks.seeds.is_empty() && c.params.iter().any(|p| p.ty.is_seq()) { 4 } else { 1 };
        let bench: Vec<Case> = if self.cfg.native.bench.use_captured && ks.captured.len() >= enough {
            ks.captured.clone()
        } else if !ks.seeds.is_empty() {
            ks.seeds.clone()
        } else {
            Generator::new(&c, v.seed ^ 0xBE7C).corpus(self.cfg.native.bench.corpus_cases, Mode::Bench { len: self.cfg.native.bench.len })
        };
        self.add_corpus(&mut ks, "bench", bench);
        if !ks.captured.is_empty() {
            let cap = ks.captured.clone();
            self.add_corpus(&mut ks, "captured", cap);
        }
        Ok(ks)
    }

    fn ensure_generation_corpora(&mut self, ks: &mut KernelSession, g: usize) -> Vec<String> {
        let v = self.v();
        // New cases for every generation, but no hour of the original's time: the winner gets fresh ones in the end anyway.
        let g = if ks.waited > LONG { 0 } else { g };
        let rid = format!("rand-{g}");
        let fid = format!("fuzz-{g}");
        if !ks.corpora.contains_key(&rid) {
            let (c, seeds) = (ks.contract.for_cases(), ks.seeds.clone());
            let mut gen = Generator::new(&c, v.seed.wrapping_add(g as u64 * 0x9E37_79B9)).near(&seeds);
            let rand = varied(&seeds, (0..v.differential_cases).map(|_| gen.case(Mode::Random { max_len: v.max_len })));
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
            let fuzz = varied(&seeds, fuzz);
            self.add_corpus(ks, &rid, quick_first(rand));
            self.add_corpus(ks, &fid, quick_first(fuzz));
        }
        vec![rid, fid]
    }

    fn target(&self) -> J {
        json!({"arch": self.tc.arch, "os": self.tc.os})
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
        let glue = match self.glue(&ks.contract.clone(), &codegen::ext_name(&ev.candidate)) {
            Ok(g) => g,
            Err(e) => {
                ev.failure = Some(format!("glue: {e}"));
                return ev;
            }
        };
        let store = self.state.join("candidates").join(ks.contract.function.replace('.', "_"));
        // The instructions must run on this CPU and be allowed by `[native] cpu`.
        let isa = match self.tc.check_isa(&ev.candidate.source) {
            Ok((_, what)) => what,
            Err(why) => {
                ev.gates.push(gate(Gate::Build, Status::Fail(why.clone()), t));
                ev.failure = Some(format!("not runnable here: {why}"));
                ks.failures.push(format!("[{}] {why}", ev.candidate.origin));
                return self.finish(ev);
            }
        };
        match build(&ev.candidate, &ks.contract, &self.tc, &glue, &store) {
            Ok(b) => {
                ev.gates.push(gate(Gate::Build, Status::Pass(format!("assembled and linked by {}; {isa}", self.tc.cc)), t));
                ev.built = Some(b);
            }
            Err(log) => {
                let tail: Vec<&str> = log.lines().filter(|l| l.contains("error")).take(6).collect();
                let msg = if tail.is_empty() { log.lines().rev().take(6).collect::<Vec<_>>().join("\n") } else { tail.join("\n") };
                ev.gates.push(gate(Gate::Build, Status::Fail(msg.clone()), t));
                ev.failure = Some(format!("does not assemble: {msg}"));
                ks.failures.push(format!("[{}] assembler error: {msg}", ev.candidate.origin));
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
            Status::Fail(format!("unapproved assumptions: unknown {:?}, needs developer approval {:?}", chk.unknown, chk.needs_approval))
        };
        let failed = st.failed();
        ev.gates.push(gate(Gate::Assumptions, st, t));
        if failed {
            ev.failure = Some("relies on unapproved assumptions".into());
            ks.failures.push(format!("[{}] declared assumptions not in the contract: {:?}", ev.candidate.origin, chk.unknown));
            return self.finish(ev);
        }

        // Memory harness first: never load a crashing kernel into the adapter.
        // It runs what the original finished.
        let t = Instant::now();
        let ids = self.ensure_generation_corpora(ks, generation);
        for id in ["edge", "lanes", "rand-0", "bench"] {
            if ks.corpora.contains_key(id) {
                let _ = self.reference(ks, id); // a failure is the differential gate's to report
            }
        }
        let hcases = self.harness_cases(ks);
        let st = harness::guard_check(&ks.contract, &built, &self.tc, &hcases);
        let failed = st.failed();
        if failed {
            ks.failures.push(format!("[{}] guard harness: {}", ev.candidate.origin, st.detail().lines().next().unwrap_or("")));
            ev.failure = Some("memory or calling-convention error in the guard harness".into());
        }
        ev.gates.push(gate(Gate::MemoryGuard, st, t));
        if failed {
            return self.finish(ev);
        }

        // Differential (randomized + captured real inputs + benchmark inputs).
        let t = Instant::now();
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
        if !failed && rate == Some(1.0) {
            // The last corpus is the benchmark's: the calls that count.
            ev.failure = Some(HANDS_BACK.into());
        }
        if failed || rate == Some(1.0) {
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

        // Vector lanes and tails: every length, a special value in every lane.
        let t = Instant::now();
        let st = if ks.corpora.contains_key("lanes") {
            match self.differential(ks, &built, &["lanes".to_string()]).0 {
                Status::Pass(d) => {
                    Status::Pass(format!("every sequence length 0–{LANE_MAX_LEN} and NaN, ±0.0, ±inf and extremes at each of {LANE_LEN} positions: {d}"))
                }
                Status::Fail(why) => {
                    ks.failures.push(format!("[{}] wrong result for one length or lane: {why}", ev.candidate.origin));
                    ev.failure = Some("fails a sequence length or lane position".into());
                    Status::Fail(why)
                }
                other => other,
            }
        } else {
            Status::Skipped("no sequence arguments".into())
        };
        let failed = st.failed();
        ev.gates.push(gate(Gate::Lanes, st, t));
        if failed {
            return self.finish(ev);
        }

        // Short benchmark against the reference.
        match self.benchmark(ks, &built, self.cfg.native.bench.rounds) {
            Ok(s) => ev.speedup = Some(s),
            Err(e) => ev.failure = Some(format!("benchmark failed: {e}")),
        }
        ev.mca = codegen::mca_summary(&self.tc, &built.asm);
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
        let mut t1 = once(self, &reference, 1)?;
        let calls = ks.corpora["bench"].len();
        if t1 > 2.0 * PASS_NS && calls > 1 {
            // Some of the calls, of all sizes. (Every kernel is tested with all of them: they are the captured ones.)
            let keep = ((calls as f64 * PASS_NS / t1) as usize).clamp(1, calls);
            let mut cases = ks.corpora["bench"].clone();
            cases.sort_by_key(case_elems);
            let some = (0..keep).map(|k| cases[(2 * k + 1) * calls / (2 * keep)].clone()).collect();
            self.add_corpus(ks, "bench", some);
            self.ensure(ks, "bench").map_err(|e| anyhow!("{e}"))?;
            t1 = once(self, &reference, 1)?;
        }
        let target_ns = self.cfg.native.bench.sample_ms as f64 * 1e6;
        let inner = ((target_ns / t1.max(1.0)).ceil() as u64).clamp(1, 100_000);
        // The warm-up says how long a round takes: slow ones are repeated less.
        let round = (once(self, &cand, inner)? + once(self, &reference, inner)?) * inner as f64;
        let rounds = rounds.max(7).min(((BENCH_NS / round.max(1.0)) as usize).max(7));
        let mut rng = Rng::derive(self.v().seed, &built.ext_name);
        let (mut a, mut b) = (vec![], vec![]);
        for _ in 0..rounds {
            if rng.chance(0.5) {
                a.push(once(self, &reference, inner)?);
                b.push(once(self, &cand, inner)?);
            } else {
                b.push(once(self, &cand, inner)?);
                a.push(once(self, &reference, inner)?);
            }
        }
        let (metric, confidence) = (self.cfg.native.bench.metric, self.cfg.proof.confidence);
        Ok(match metric {
            Metric::Median => compare_rounds(&a, &b, confidence, rng.next_u64()),
            _ => compare_samples(&a, &b, metric, confidence, rng.next_u64()),
        })
    }

    // ------------------------------------------------------------ final gates
    fn formal(&mut self, ks: &mut KernelSession, built: &Built) -> Status {
        let limit = self.v().exhaustive_limit as u128;
        let Some(size) = bfa_core::gen::domain_size(&ks.contract) else {
            return Status::Skipped("input domain is unbounded (sequences, floats, or unrestricted ints); no proof backend for it yet".into());
        };
        if size > limit {
            return Status::Skipped(format!("domain has {size} points, above exhaustive_limit {limit}"));
        }
        let (cases, desc) = exhaustive_corpus(&ks.contract, limit).unwrap();
        let mut st = Status::Skipped("empty domain".into());
        for (i, chunk) in cases.chunks(20_000).enumerate() {
            let id = format!("{EXHAUSTIVE}{i}");
            self.add_corpus(ks, &id, chunk.to_vec());
            st = self.differential(ks, built, std::slice::from_ref(&id)).0;
            let missing = ks.unfinished.get(&id).copied().unwrap_or(0);
            if matches!(st, Status::Pass(_)) && missing > 0 {
                // Every input, or it is no proof.
                st = Status::Skipped(format!("the original did not finish {missing} of {desc} in time"));
            }
            ks.corpora.remove(&id);
            ks.refs.remove(&id);
            let _ = self.call("drop_corpus", json!({"id": id}), 30);
            if !matches!(st, Status::Pass(_)) {
                break;
            }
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

    /// Expensive gates for a finalist, plus held-out re-verification. The
    /// integration gates (tests, replay) run at patch level in `verify`.
    pub fn finalize(&mut self, ks: &mut KernelSession, ev: &mut Evaluation, bench: bool) {
        let Some(built) = ev.built.clone() else { return };
        ev.finalist = true;
        let v = self.v();
        // Held-out differential: a fresh seed no generator has ever seen.
        if !ks.corpora.contains_key("heldout") {
            let c = ks.contract.for_cases();
            let mut gen = Generator::new(&c, v.seed.rotate_left(29) ^ 0xD1B5_4A32_D192_ED03).near(&ks.seeds);
            let cases = varied(&ks.seeds, (0..v.final_cases).map(|_| gen.case(Mode::Random { max_len: v.max_len * 2 })));
            self.add_corpus(ks, "heldout", quick_first(cases));
        }
        let t = Instant::now();
        let (st, _) = self.differential(ks, &built, &["heldout".to_string()]);
        let st = match st {
            Status::Pass(m) => Status::Pass(format!("held-out re-verification: {m}")),
            other => other,
        };
        ev.gates.push(gate(Gate::Differential, st, t));
        let t = Instant::now();
        let st = self.formal(ks, &built);
        ev.gates.push(gate(Gate::Formal, st, t));
        ev.level = level_of(&ev.gates);
        if !any_failed(&ev.gates) && bench {
            match self.benchmark(ks, &built, self.cfg.native.bench.final_rounds) {
                Ok(s) => ev.speedup = Some(s),
                Err(e) => ev.failure = Some(format!("final benchmark failed: {e}")),
            }
        } else if any_failed(&ev.gates) {
            let first = ev.gates.iter().find(|g| g.status.failed()).map(|g| g.gate.title()).unwrap_or("?");
            ev.failure = Some(format!("failed final gate: {first}"));
        }
    }

    // ------------------------------------------------------------ search
    fn seeds(&mut self, ks: &KernelSession, kc: Option<&KernelCfg>) -> (Vec<Candidate>, Vec<String>) {
        let mut out = vec![];
        let mut notes = vec![];
        if self.adapter.has("lower") {
            // The baseline lowering, and an AVX2 one where kernels may use
            // AVX2: both go through every gate, and the AVX2 kernel ships
            // only if it is clearly faster (see `search`).
            let mut variants = vec![("lowering", self.target())];
            if self.tc.arch == "x86_64" && self.tc.may_use(&["avx", "avx2"]) {
                let mut t = self.target();
                t["simd"] = json!("avx2");
                variants.push(("lowering:avx2", t));
            }
            for (origin, target) in variants {
                let what = if origin == "lowering" { "deterministic lowering" } else { "AVX2 lowering" };
                match self.call_ok("lower", json!({"contract": ks.contract, "target": target}), 60) {
                    Ok(r) => {
                        if r["language"].as_str().is_some_and(|l| l != "asm") {
                            notes.push(format!("the adapter's lowering returned {} instead of assembly", r["language"]));
                        } else if let Some(src) = r["source"].as_str() {
                            let mut c = Candidate::new(&ks.contract, &self.tc, origin, None, src.to_string());
                            c.rationale = r["notes"].as_str().unwrap_or("").to_string();
                            out.push(c);
                        } else if let Some(u) = r["unsupported"].as_str() {
                            notes.push(format!("{what} declined: {u}"));
                        }
                    }
                    Err(e) => notes.push(format!("{what} failed: {e}")),
                }
            }
        }
        for file in kc.map(|k| k.candidates.clone()).unwrap_or_default() {
            let path = self.root.join(&file);
            if !matches!(path.extension().and_then(|e| e.to_str()), Some("s" | "S" | "asm")) {
                notes.push(format!("{file}: hand-written kernels are assembly files (.s)"));
                continue;
            }
            let name = path.file_name().map(|n| n.to_string_lossy().to_string()).unwrap_or_default();
            if let Some(arch) = ["x86_64", "aarch64"].into_iter().find(|a| name.contains(&format!(".{a}."))).filter(|a| *a != self.tc.arch) {
                notes.push(format!("{file}: written for {arch}, this machine is {}", self.tc.arch));
                continue;
            }
            match std::fs::read_to_string(&path) {
                Ok(src) => {
                    let mut c = Candidate::new(&ks.contract, &self.tc, &format!("user:{file}"), None, src.clone());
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
            arch: &self.tc.arch,
            os: &self.tc.os,
            parent_result,
            parent_asm: parent.and_then(|p| p.built.as_ref()).and_then(|b| codegen::asm_listing(&b.asm, 400)),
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
                let mut c = Candidate::new(&ks.contract, &self.tc, &format!("ai:{name}"), parent.map(|e| e.candidate.id.clone()), p.source);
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

    /// Assembly-level edits of a parent's assembly (`crate::asm`).
    fn asm_children(&self, ks: &KernelSession, parent: &Evaluation, n: usize, generation: usize) -> Vec<Candidate> {
        let p = &parent.candidate;
        let mut rng = Rng::derive(self.cfg.proof.seed, &format!("asm/{}/{generation}/{}", ks.contract.function, p.id));
        crate::asm::mutations(&p.source, &self.tc.arch, n, &mut rng)
            .into_iter()
            .map(|(label, asm)| {
                let origin = if p.origin.contains("+asm:") { format!("{}+{label}", p.origin) } else { format!("{}+asm:{label}", p.origin) };
                let mut c = Candidate::new(&ks.contract, &self.tc, &origin, Some(p.id.clone()), asm);
                c.assumptions = p.assumptions.clone();
                c.rationale = p.rationale.clone();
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

    /// Search for the fastest verified kernel for one function.
    pub fn search(&mut self, function: &str, profile_share: Option<f64>, captured: Vec<Case>) -> KernelReport {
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
        let mut ks = match self.start_kernel(function, profile_share, captured) {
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
        let budget = self.cfg.native.search.clone();
        let deadline = t0 + Duration::from_secs(budget.time_limit.0.as_secs());
        let mut ai_calls = self.cfg.ai.calls_per_function;
        let mut tried: HashSet<String> = HashSet::new();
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
        let run = |s: &mut Self, ks: &mut KernelSession, c: Candidate, g: usize, evals: &mut Vec<Evaluation>, tried: &mut HashSet<String>| {
            tried.insert(source_key(&c));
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
                children.extend(self.asm_children(&ks, &evals[p], if rank == 0 { budget.asm_mutations } else { budget.asm_mutations.min(1) }, g));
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
                if tried.contains(&source_key(&c)) {
                    continue;
                }
                run(self, &mut ks, c, g, &mut evals, &mut tried);
            }
        }

        // Finalists: highest quick speedup first; only plausible improvements.
        // Integration evidence (V4+) only exists at patch level.
        let min_level = Level::parse(&self.cfg.native.min_level).unwrap_or(Level::V3).min(Level::V3);
        let min_imp = self.cfg.native.min_kernel_gain;
        // An assembly edit only ships when it is clearly faster than the
        // kernel it edits: otherwise the simpler, unedited kernel is preferred.
        let edit_wins = |i: usize| -> bool {
            let e = &evals[i];
            let Some(pid) = e.candidate.parent.as_ref().filter(|_| e.candidate.origin.contains("+asm:")) else {
                return true;
            };
            let parent = evals.iter().find(|p| &p.candidate.id == pid).and_then(|p| p.speedup.as_ref());
            matches!((e.speedup.as_ref(), parent), (Some(s), Some(ps)) if s.ci_low > ps.speedup)
        };
        let edits: Vec<usize> = (0..evals.len()).filter(|&i| evals[i].candidate.origin.contains("+asm:")).collect();
        if !edits.is_empty() {
            let correct = edits.iter().filter(|&&i| evals[i].correct()).count();
            let wins = edits.iter().filter(|&&i| evals[i].correct() && edit_wins(i)).count();
            self.log(format!("  assembly edits: {} tried, {correct} correct, {wins} clearly faster than the kernel they edit", edits.len()));
        }
        // A kernel needing CPU extensions that another correct kernel does
        // without (AVX2 over SSE2) runs on fewer machines: it only ships when
        // clearly faster than the best of those.
        let needs: Vec<Vec<String>> = evals.iter().map(|e| self.tc.check_isa(&e.candidate.source).map(|(n, _)| n).unwrap_or_default()).collect();
        let broader_best = |i: usize| -> Option<f64> {
            (0..evals.len())
                .filter(|&j| evals[j].correct() && needs[j].len() < needs[i].len() && needs[j].iter().all(|f| needs[i].contains(f)))
                .filter_map(|j| evals[j].speedup.as_ref().map(|s| s.speedup))
                .max_by(f64::total_cmp)
        };
        let narrow_wins = |i: usize| -> bool {
            match (evals[i].speedup.as_ref(), broader_best(i)) {
                (_, None) => true,
                (Some(s), Some(b)) => s.ci_low > b,
                (None, Some(_)) => false,
            }
        };
        let narrow: Vec<usize> = (0..evals.len()).filter(|&i| evals[i].correct() && broader_best(i).is_some()).collect();
        if !narrow.is_empty() {
            let mut extra: Vec<String> = narrow.iter().flat_map(|&i| needs[i].iter().cloned()).collect();
            extra.sort();
            extra.dedup();
            let wins = narrow.iter().filter(|&&i| narrow_wins(i)).count();
            self.log(format!("  kernels needing {}: {} correct, {wins} clearly faster than the best kernel that needs less", extra.join(" "), narrow.len()));
        }
        let mut order: Vec<usize> = (0..evals.len())
            .filter(|&i| evals[i].correct() && evals[i].speedup.as_ref().is_some_and(|s| s.speedup > 1.0 + min_imp) && edit_wins(i) && narrow_wins(i))
            .collect();
        order.sort_by(|&a, &b| evals[b].score().total_cmp(&evals[a].score()));
        for &i in order.iter().take(budget.finalists) {
            let mut ev = evals[i].clone();
            self.finalize(&mut ks, &mut ev, true);
            let ok = ev.level.is_some_and(|l| l >= min_level) && !any_failed(&ev.gates) && ev.speedup.as_ref().is_some_and(|s| s.is_improvement(min_imp));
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
            report.reason = Some(if evals.iter().all(|e| e.failure.as_deref() == Some(HANDS_BACK)) {
                format!("the kernel {HANDS_BACK}, so it would gain nothing")
            } else if order.is_empty() {
                "no correct candidate was measurably faster than the original".into()
            } else {
                // The best one is the first.
                format!("no finalist reached {min_level:?} with a significant speedup: {}", why_not(&evals[order[0]], min_level))
            });
        }
        report.evaluations = evals;
        report.seconds = t0.elapsed().as_secs_f64();
        report
    }

    /// Run every lab gate on one given assembly kernel (used by `verify`
    /// for the `kernel.s` files inside a port patch).
    pub fn check(&mut self, function: &str, asm: &str, captured: Vec<Case>) -> Result<(Contract, Evaluation)> {
        let mut ks = self.start_kernel(function, None, captured)?;
        let mut c = Candidate::new(&ks.contract, &self.tc, "patch", None, asm.to_string());
        c.assumptions = declared_assumptions(asm);
        let mut ev = self.evaluate(&mut ks, c, 0);
        if ev.correct() {
            self.finalize(&mut ks, &mut ev, false);
        }
        Ok((ks.contract, ev))
    }

    /// The adapter's boundary glue for a kernel: assembly for this target.
    pub fn glue(&mut self, contract: &Contract, ext: &str) -> Result<Glue> {
        let (arch, os) = (self.tc.arch.clone(), self.tc.os.clone());
        self.glue_for(contract, ext, &arch, &os)
    }

    /// The boundary glue for any kind of machine (it is only text until it is built).
    pub fn glue_for(&mut self, contract: &Contract, ext: &str, arch: &str, os: &str) -> Result<Glue> {
        let target = json!({"arch": arch, "os": os});
        let r = self.call_ok("glue", json!({"contract": contract, "ext_name": ext, "target": target}), 60)?;
        if r["language"].as_str().is_some_and(|l| l != "asm") {
            bail!("the adapter's glue is {} instead of assembly", r["language"]);
        }
        let ldflags = r["ldflags"].as_array().map(|a| a.iter().filter_map(|x| x.as_str().map(str::to_string)).collect()).unwrap_or_default();
        Ok(Glue { source: r["source"].as_str().unwrap_or_default().to_string(), ldflags })
    }

    /// Native eligibility of a target (fills `native`, `lowerable`, `signature`).
    pub fn eligibility(&mut self, t: &mut Target) {
        if self.cfg.kernel(&t.function).is_some_and(|k| k.skip) {
            t.native = false;
            t.native_reason = Some("skipped in bfa.toml".into());
            return;
        }
        match self.contract(&t.function) {
            Ok(c) => {
                t.native = true;
                // Of a function whose arguments are taken apart, what it is called with.
                let own = c.adapter.get("called_with").and_then(J::as_str);
                t.signature = Some(own.map_or_else(|| c.summary(), |s| format!("{}{s}", c.function)));
                t.lowerable = c.adapter.get("lowerable").and_then(J::as_bool).unwrap_or(false);
                t.ported = crate::port::is_ported(&self.root, &c, &self.tc.arch, &self.tc.os);
                t.native_reason = c.adapter.get("lower_error").and_then(J::as_str).map(str::to_string);
                let worked_in = c.adapter.get("links").and_then(|l| l["functions"].as_array()).into_iter().flatten();
                t.helpers = worked_in.filter_map(|f| Some(format!("{}.{}", f["module"].as_str()?, f["name"].as_str()?))).collect();
            }
            Err(e) => {
                // The adapter's error names the function first.
                let why = format!("{e:#}");
                let own = why.split_once(&format!("{}: ", t.function)).map(|(_, own)| own.to_string());
                t.native = false;
                t.native_reason = Some(own.unwrap_or(why));
            }
        }
    }
}

/// What kept a finalist from winning.
fn why_not(ev: &Evaluation, min_level: Level) -> String {
    let speed = ev.speedup.as_ref().map(|s| s.describe()).unwrap_or_else(|| "not measured".into());
    if let Some(f) = &ev.failure {
        return f.clone();
    }
    if ev.level.is_some_and(|l| l >= min_level) {
        return format!("its speedup is not clear, {speed}");
    }
    let skipped = ev.gates.iter().find(|g| g.gate != Gate::Lanes && matches!(g.status, Status::Skipped(_)));
    let why = skipped.map(|g| format!(", {} skipped ({})", g.gate.title(), g.status.detail())).unwrap_or_default();
    format!("{speed} at {}{why}", ev.level.map(|l| l.to_string()).unwrap_or_else(|| "no level".into()))
}

/// Adapter facts + developer configuration from `[[kernel]]`.
pub fn finish_contract(cfg: &Config, function: &str, raw: J) -> Result<Contract> {
    let mut c: Contract = serde_json::from_value(raw).with_context(|| format!("contract for {function}"))?;
    if let Some(k) = cfg.kernel(function) {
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

/// Typed cases as arguments of the function, for its replay. Where the kernel takes other parameters, the adapter makes
/// them, of the cases that are any.
pub fn cases_to_replay(c: &Contract, cases: Vec<Case>, call: Caller) -> Result<Vec<Vec<J>>> {
    if has_layout(c) {
        let cases: Vec<Vec<J>> = cases.iter().map(|x| x.iter().map(Value::to_json).collect()).collect();
        let mut r = call("unflatten", json!({"contract": c, "cases": cases}))?;
        let J::Array(made) = r["cases"].take() else { return Ok(vec![]) };
        return Ok(made.into_iter().filter_map(|x| if let J::Array(args) = x { Some(args) } else { None }).collect());
    }
    // In-place byte buffers are bytearrays.
    let argument = |(v, p): (&Value, &bfa_core::Param)| match (v, p.ty) {
        (Value::Bytes(b), Ty::MutSlice(_)) => Value::ByteArray(b.clone()).to_json(),
        _ => v.to_json(),
    };
    Ok(cases.iter().map(|case| case.iter().zip(&c.params).map(argument).collect()).collect())
}

/// Generated cases, as many as the time for them allows if they are variations of whole calls.
fn varied(seeds: &[Case], cases: impl IntoIterator<Item = Case>) -> Vec<Case> {
    within_budget(cases, case_elems, if seeds.is_empty() { usize::MAX } else { VARIED_ELEMS })
}

/// Elements of captured calls the lab keeps per kernel, over all arguments.
/// A corpus is held several times over (the cases, their encodings for the
/// adapter, the outcomes of every implementation run on them), so captures
/// of large arrays must be bounded: a few hundred calls of 10,000 floats
/// each took the engine past 5 GB.
const CAPTURED_ELEMS: usize = 1 << 19;
/// Elements of captured calls stored per function for replay.
pub const REPLAY_ELEMS: usize = 1 << 19;
/// Elements of fuzzed variants of captured calls added to a replay.
pub const GENERATED_ELEMS: usize = 1 << 18;
/// Elements of the larger corpus that tells equivalent planted bugs from a
/// thin replay.
pub const PROBE_ELEMS: usize = 1 << 19;

/// Values in a case, counting each element of a sequence and each eight
/// bytes of a byte string.
pub fn case_elems(case: &Case) -> usize {
    fn n(v: &Value) -> usize {
        match v {
            Value::List(xs) | Value::Tuple(xs) | Value::Array { items: xs, .. } => 1 + xs.iter().map(n).sum::<usize>(),
            Value::Bytes(b) | Value::ByteArray(b) => 1 + b.len() / 8,
            Value::New { attrs, .. } => 1 + attrs.iter().map(|(_, v)| n(v)).sum::<usize>(),
            Value::Shared { value, .. } => n(value),
            _ => 1,
        }
    }
    case.iter().map(n).sum()
}

/// `case_elems` for a case in the adapter encoding (each value is a JSON
/// scalar, an array, or a small tagged object such as `{"f": <bits>}` or
/// `{"b": "<hex>"}`).
pub fn json_case_elems(case: &[J]) -> usize {
    fn n(v: &J) -> usize {
        match v {
            J::Array(xs) => 1 + xs.iter().map(n).sum::<usize>(),
            J::Object(m) => m.values().map(n).sum::<usize>().max(1),
            J::String(s) => 1 + s.len() / 16,
            _ => 1,
        }
    }
    case.iter().map(n).sum()
}

/// The items, in order, whose sizes fit in `budget` in total (an item that
/// does not fit is skipped; smaller ones after it may still be kept).
pub fn within_budget<T>(items: impl IntoIterator<Item = T>, size: impl Fn(&T) -> usize, mut budget: usize) -> Vec<T> {
    items
        .into_iter()
        .filter(|c| {
            let n = size(c);
            let keep = n <= budget;
            if keep {
                budget -= n;
            }
            keep
        })
        .collect()
}

/// Captured values usable by the typed lab corpus (contract types only
/// cover scalars, lists and bytes).
fn case_fits(c: &Contract, case: &Case) -> bool {
    fn ok(v: &Value) -> bool {
        match v {
            Value::None | Value::Bool(_) | Value::Int(_) | Value::Float(_) | Value::Bytes(_) | Value::ByteArray(_) => true,
            Value::List(xs) => xs.iter().all(ok),
            _ => false,
        }
    }
    case.len() == c.params.len() && case.iter().all(ok)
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
    use super::*;

    #[test]
    fn parses_declared_assumptions() {
        let src = "/* bfa:assumes dev.domain.xs, inferred.pure */\nint x;\n// bfa:assumes lang.py.floor_div\n";
        assert_eq!(super::declared_assumptions(src), vec!["dev.domain.xs", "inferred.pure", "lang.py.floor_div"]);
    }

    #[test]
    fn captured_cases_are_bounded_by_elements() {
        let case = |n: usize| -> Case { vec![Value::List(vec![Value::Float(1.0); n]), Value::Float(0.5)] };
        assert_eq!(case_elems(&case(10)), 12);
        let kept = within_budget([case(10), case(100), case(5), case(1)], case_elems, 30);
        assert_eq!(kept.iter().map(case_elems).collect::<Vec<_>>(), vec![12, 7, 3]);
        assert!(within_budget([case(1 << 20)], case_elems, CAPTURED_ELEMS).is_empty());
        // The adapter encoding counts the same way.
        let enc = |c: &Case| c.iter().map(Value::to_json).collect::<Vec<J>>();
        for n in [0, 1, 10, 1000] {
            assert_eq!(json_case_elems(&enc(&case(n))), case_elems(&case(n)));
        }
        let bytes: Case = vec![Value::Bytes(vec![7; 800])];
        assert_eq!(json_case_elems(&enc(&bytes)), case_elems(&bytes));
    }
}
