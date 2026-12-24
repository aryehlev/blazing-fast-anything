//! Patch-level verification.
//!
//! The attempt's patch is reconstructed in a fresh **trial** checkout of the
//! frozen snapshot, next to a fresh **original** and a **control** (the same
//! code as the original). Every check compares trial against original; the
//! control measures what "the same" looks like on this machine right now
//! (nondeterministic output, timing noise).
//!
//! 1. scope: only the focus functions (and `bfa_native/`) may change.
//! 2. build: the kernels of every checkout that has some, then `[checks] build`.
//! 3. native: generated files audited; every lab gate on each kernel.
//! 4. tests: `[checks] test` must pass on the original and the trial.
//! 5. replay: captured calls (visible + held out) and generated cases,
//!    original vs trial, nondeterminism removed via control; planted bugs
//!    must be caught by the same cases. The original runs its own code, also
//!    where it has kernels from an earlier port.
//! 6. workloads: exit status, stdout, declared outputs, state, undeclared
//!    file changes.
//! 7. timing: interleaved original/control/trial rounds, peak memory,
//!    extended once when close.
//! 8. the program: bugs planted in edited functions whose calls cannot be
//!    replayed must change what the workloads or the tests say.
//! 9. verdict: `bfa_core::conclude`.

use crate::adapter::{adapter_command, Adapter, RpcError};
use crate::config::{Config, Workload};
use crate::lab::{case_elems, cases_to_replay, finish_contract, quick_first, typed_calls, Lab, GENERATED_ELEMS, PATIENCE, PROBE_ELEMS};
use crate::model::{now, Attempt, Evidence, NativeEvidence, Session, Strategy};
use crate::port;
use crate::proc::{self, RunOut};
use crate::store::{tree_state, Store};
use anyhow::{anyhow, bail, Context, Result};
use bfa_core::gen::{mutate_case, Generator, Mode};
use bfa_core::hash::sha256_hex;
use bfa_core::level::level_of;
use bfa_core::rng::Rng;
use bfa_core::{compare, conclude, Check, CheckStatus, ComparePolicy, Gate, GateResult, Level, Outcome, Planted, Status, Timing, Value, Verdict};
use serde_json::{json, Value as J};
use std::collections::{BTreeMap, BTreeSet};
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant, SystemTime};

pub struct Options {
    pub runs: Option<usize>,
    pub log: Box<dyn Fn(&str)>,
}

/// A replay adapter rooted in one checkout.
pub struct Replayer {
    pub adapter: Adapter,
}

impl Replayer {
    /// `kernels`: whether ported functions run their kernels or their own code.
    pub fn start(store: &Store, cfg: &Config, root: &Path, kernels: bool) -> Result<Replayer> {
        let cmd = adapter_command(&cfg.project.language, &cfg.project.python, &store.dir)?;
        let state = store.dir.join("adapter-state");
        let init = json!({"root": root.display().to_string(), "state_dir": state.display().to_string(), "types": cfg.types});
        Ok(Replayer { adapter: Adapter::start(cmd, root, init, kernels, cfg.env())? })
    }

    pub fn call(&mut self, method: &str, params: J, secs: u64) -> Result<J> {
        self.call_with(method, &params, secs)
    }

    fn call_with<P: serde::Serialize>(&mut self, method: &str, params: &P, secs: u64) -> Result<J> {
        let r = self.adapter.call_with(method, params, Duration::from_secs(secs)).map_err(|e| anyhow!("{method}: {e}"));
        if r.is_err() && !self.adapter.alive() {
            let _ = self.adapter.restart();
        }
        r
    }

    /// Loads a replay corpus without copying it.
    pub fn load_cases(&mut self, id: &str, cases: &[Vec<J>]) -> Result<J> {
        #[derive(serde::Serialize)]
        struct Params<'a> {
            id: &'a str,
            cases: &'a [Vec<J>],
        }
        self.call_with("load_cases", &Params { id, cases }, 300)
    }

    /// `limit`: how long all the cases may take; the rest count as timed out.
    pub fn run(&mut self, function: &str, id: &str, n: usize, timeout_ms: u64, limit: Option<Duration>) -> Result<(Vec<Outcome>, J)> {
        let mut params = json!({"function": function, "id": id, "impl": {"kind": "current"}, "timeout_ms": timeout_ms});
        if let Some(l) = limit {
            params["budget_ms"] = json!(l.as_millis() as u64);
        }
        let r = self.call("run_cases", params, 60 + (n as u64).saturating_mul(timeout_ms) / 1000)?;
        let outs = r["outcomes"].as_array().ok_or_else(|| anyhow!("run_cases: no outcomes"))?.iter().map(Outcome::from_json).collect::<Result<Vec<_>>>()?;
        Ok((outs, r["native"].clone()))
    }

    /// Loads `cases` and runs the function on them as it is. The cases it does
    /// not finish in time are dropped, with their `kinds`: they say nothing
    /// about another version of it, and that one need not wait for them.
    fn reference(&mut self, function: &str, id: &str, cases: &mut Vec<Vec<J>>, kinds: &mut Vec<&str>, cfg: &Config) -> Result<Vec<Outcome>> {
        self.load_cases(id, cases)?;
        let (mut outs, _) = self.run(function, id, cases.len(), cfg.proof.case_timeout_ms, Some(cfg.proof.corpus_timeout.0))?;
        if outs.iter().any(|o| o.timeout) || outs.len() < cases.len() {
            let done: Vec<bool> = (0..cases.len()).map(|i| outs.get(i).is_some_and(|o| !o.timeout)).collect();
            let mut it = done.iter();
            cases.retain(|_| *it.next().unwrap());
            let mut it = done.iter();
            kinds.retain(|_| it.next().copied().unwrap_or(true));
            outs.retain(|o| !o.timeout);
            self.load_cases(id, cases)?;
        }
        Ok(outs)
    }
}

/// One of each kind in turn. The original's time for the cases is limited, and
/// what it does not get to is left out: not all of one kind, then.
fn take_turns<T>(kinds: Vec<Vec<T>>) -> Vec<T> {
    let mut left: Vec<_> = kinds.into_iter().map(Vec::into_iter).collect();
    std::iter::from_fn(|| Some(left.iter_mut().filter_map(Iterator::next).collect::<Vec<_>>())).take_while(|round| !round.is_empty()).flatten().collect()
}

fn argv_for(cfg: &Config, argv: &[String]) -> Vec<String> {
    // `python` / `python3` in configs means the configured interpreter.
    let mut v = argv.to_vec();
    if let Some(first) = v.first_mut() {
        if (first == "python" || first == "python3") && cfg.project.python != "python3" {
            *first = cfg.project.python.clone();
        }
    }
    v
}

pub fn run_argv(cfg: &Config, argv: &[String], dir: &Path, env: &BTreeMap<String, String>, timeout: Duration) -> Result<RunOut> {
    proc::run_measured(&argv_for(cfg, argv), dir, env, None, timeout)
}

/// Build the kernels of the project in `dir` (their `_build/` is never part
/// of a checkout); `None` when it has none.
pub fn build_kernels(cfg: &Config, dir: &Path) -> Result<Option<RunOut>> {
    let mut argv = crate::adapter::port_build(&cfg.project.language, &cfg.project.python);
    if argv.is_empty() || !dir.join(port::DIR).join("kernels.json").exists() {
        return Ok(None);
    }
    argv.push("--quiet".into());
    proc::run_measured(&argv, dir, &BTreeMap::new(), None, cfg.checks.timeout.0).map(Some)
}

/// `[checks] build` in `dir`; `None` when there is none.
pub fn build_project(cfg: &Config, dir: &Path) -> Result<Option<RunOut>> {
    if cfg.checks.build.is_empty() {
        return Ok(None);
    }
    run_argv(cfg, &cfg.checks.build, dir, &BTreeMap::new(), cfg.checks.timeout.0).map(Some)
}

/// What a program printed, byte for byte, without the lines that `ignore_lines` names.
pub fn filtered(printed: &[u8], ignore: &[regex::Regex]) -> Vec<u8> {
    let kept = printed.split_inclusive(|b| *b == b'\n').filter(|l| {
        let text = String::from_utf8_lossy(l);
        !ignore.iter().any(|r| r.is_match(text.trim_end_matches(['\n', '\r'])))
    });
    kept.flatten().copied().collect()
}

fn first_difference(a: &[u8], b: &[u8]) -> String {
    let lines = |x: &[u8]| x.split_inclusive(|b| *b == b'\n').map(<[u8]>::to_vec).collect::<Vec<_>>();
    let (la, lb) = (lines(a), lines(b));
    let i = la.iter().zip(&lb).position(|(x, y)| x != y).unwrap_or(la.len().min(lb.len()));
    let (x, y) = (la.get(i), lb.get(i));
    // The part of a long line around the first byte that differs.
    let at = x.zip(y).map_or(0, |(x, y)| x.iter().zip(y).position(|(p, q)| p != q).unwrap_or(x.len().min(y.len())));
    let show = |l: Option<&Vec<u8>>| match l {
        None => "<end>".to_string(),
        Some(l) => {
            let (from, to) = (if at > 100 { at - 40 } else { 0 }, l.len().min(at + 100));
            let part = &l[from.min(to)..to];
            let text =
                std::str::from_utf8(part).map_or_else(|_| format!("\"{}\"", part.escape_ascii()), |t| format!("{:?}", t.strip_suffix('\n').unwrap_or(t)));
            format!("{}{text}{}", if from > 0 { "…" } else { "" }, if to < l.len() { "…" } else { "" })
        }
    };
    if show(x) == show(y) {
        return format!("line {}: only one of them ends in a newline", i + 1);
    }
    format!("line {}: expected {}, got {}", i + 1, show(x), show(y))
}

fn exit_label(o: &RunOut) -> String {
    if o.timed_out {
        "timeout".into()
    } else {
        o.status.map(|s| crate::adapter::describe_status(&s)).unwrap_or_else(|| "?".into())
    }
}

struct WorkloadRun {
    exit: String,
    stdout: Vec<u8>,
    outputs: BTreeMap<String, Option<String>>,
    state: Option<(String, Vec<u8>)>,
    changed: BTreeSet<String>,
    out: RunOut,
}

fn run_workload_once(cfg: &Config, w: &Workload, dir: &Path, ignore: &[regex::Regex]) -> Result<WorkloadRun> {
    let before = tree_state(dir);
    let out = run_argv(cfg, &w.run, dir, &w.env, w.timeout.0)?;
    let after = tree_state(dir);
    let mut changed = BTreeSet::new();
    for (k, v) in &after {
        if before.get(k) != Some(v) {
            changed.insert(k.clone());
        }
    }
    for k in before.keys() {
        if !after.contains_key(k) {
            changed.insert(k.clone());
        }
    }
    let outputs = w.outputs.iter().map(|p| (p.clone(), std::fs::read(dir.join(p)).ok().map(|b| sha256_hex(&b)))).collect();
    let state = if w.state.is_empty() {
        None
    } else {
        let s = run_argv(cfg, &w.state, dir, &w.env, w.timeout.0)?;
        Some((exit_label(&s), filtered(&s.bytes, ignore)))
    };
    Ok(WorkloadRun { exit: exit_label(&out), stdout: filtered(&out.bytes, ignore), outputs, state, changed, out })
}

/// A finished run of the original: a later one is allowed ten times as long.
fn patience(original: &RunOut, limit: Duration) -> Duration {
    limit.min(Duration::from_secs_f64(original.elapsed.as_secs_f64() * 10.0 + 5.0))
}

/// The original's code, built, with what its workloads and tests do: tells
/// whether they notice when that code is changed.
struct Program<'a> {
    cfg: &'a Config,
    dir: &'a Path,
    workloads: Vec<(Workload, Vec<regex::Regex>, WorkloadRun)>,
    /// How long the tests may take; `None` when they say nothing.
    tests: Option<Duration>,
    /// Later than every file a build made so far.
    stamp: SystemTime,
}

impl Program<'_> {
    /// Writes a source file so that builds see it as changed, also those that
    /// compare whole seconds.
    fn write(&mut self, file: &str, text: &str) -> Result<()> {
        let path = self.dir.join(file);
        std::fs::write(&path, text).with_context(|| format!("writing {}", path.display()))?;
        self.stamp = self.stamp.max(SystemTime::now()) + Duration::from_secs(2);
        std::fs::File::options().write(true).open(&path)?.set_modified(self.stamp)?;
        Ok(())
    }

    /// Whether the checks tell the code as it is now from the original;
    /// `None` when that code does not compile. (`compiled`: it may not.)
    fn notices(&self, compiled: bool) -> Result<Option<bool>> {
        let built = match build_project(self.cfg, self.dir)? {
            Some(o) if !o.ok() => return Ok(None),
            o => o.is_some(),
        };
        for (w, ignore, seen) in &self.workloads {
            let r = run_workload_once(self.cfg, w, self.dir, ignore)?;
            if r.out.timed_out || r.exit == seen.exit && (r.stdout != seen.stdout || r.outputs != seen.outputs || r.state != seen.state) {
                return Ok(Some(true));
            }
            if r.exit != seen.exit {
                return Ok((built || !compiled).then_some(true));
            }
        }
        match self.tests {
            Some(limit) => Ok(Some(!run_argv(self.cfg, &self.cfg.checks.test, self.dir, &BTreeMap::new(), limit)?.ok())),
            None => Ok(Some(false)),
        }
    }
}

/// Bugs planted in a function of the program, until `need` were noticed:
/// each with whether it was.
fn plant_in_program(rep: &mut Replayer, program: &mut Program, place: J, need: usize, seed: u64) -> Result<Vec<(String, bool)>> {
    let mut p = place;
    p["count"] = json!(need + 4);
    p["seed"] = json!(seed);
    let r = rep.call("plant_in_file", p, 120)?;
    let file = r["file"].as_str().ok_or_else(|| anyhow!("plant_in_file: no file"))?.to_string();
    let compiled = r["compiled"].as_bool().unwrap_or(true);
    let original = std::fs::read_to_string(program.dir.join(&file))?;
    let mut tried: Vec<(String, bool)> = vec![];
    for m in r["mutants"].as_array().into_iter().flatten() {
        program.write(&file, m["text"].as_str().unwrap_or_default())?;
        if let Some(noticed) = program.notices(compiled)? {
            tried.push((format!("{} line {}", m["description"].as_str().unwrap_or("?"), m["line"]), noticed));
        }
        if tried.iter().filter(|t| t.1).count() == need {
            break;
        }
    }
    program.write(&file, &original)?;
    Ok(tried)
}

pub fn verify(store: &Store, cfg: &Config, session: &mut Session, attempt: &mut Attempt, opts: &Options) -> Result<Evidence> {
    let t0 = Instant::now();
    let log = &opts.log;
    let sid = session.id.clone();
    let cfg = &cfg.typed(&session.targets);
    // ---------------------------------------------------------------- patch
    let (patch, changed) = if store.workspace(&sid, &attempt.id).exists() {
        store.draft_patch(&sid, &attempt.id)?
    } else {
        let p = store.saved_patch(&sid, &attempt.id).ok_or_else(|| anyhow!("attempt {} has neither a workspace nor a patch", attempt.id))?;
        let c = store.patch_paths(&sid, &p)?;
        (p, c)
    };
    if patch.is_empty() {
        bail!("nothing to verify: attempt {} has no changes (edit {} first)", attempt.id, store.workspace(&sid, &attempt.id).display());
    }
    let patch_sha = sha256_hex(&patch);
    std::fs::write(store.attempt_dir(&sid, &attempt.id).join("patch.diff"), &patch)?;
    attempt.patch_sha = Some(patch_sha.clone());
    let vid = format!("v{}", attempt.verifications.len() + 1);
    let mut checks: Vec<Check> = vec![];
    let mut native_ev: Vec<NativeEvidence> = vec![];
    let mut kernel_gates: BTreeMap<String, Vec<GateResult>> = BTreeMap::new();
    let mut planted = Planted::default();
    let mut planted_ran = false;

    // ---------------------------------------------------------------- checkouts
    let runs_dir = store.attempt_dir(&sid, &attempt.id).join("runs").join(&vid);
    let orig = runs_dir.join("original");
    let ctrl = runs_dir.join("control");
    let trial = runs_dir.join("trial");
    log(&format!("verifying {} ({} changed file(s)) in fresh checkouts", attempt.id, changed.len()));
    let cleanup = |store: &Store| {
        for d in [&orig, &ctrl, &trial] {
            let _ = store.remove_checkout(&sid, d);
        }
        let _ = std::fs::remove_dir_all(&runs_dir);
    };
    let made = [&orig, &ctrl, &trial].into_iter().try_for_each(|d| {
        store.checkout(&sid, d)?;
        store.furnish(&sid, d, &cfg.project.needs)
    });
    let patched = made.and_then(|()| store.apply_patch(&trial, &patch).map_err(|e| anyhow!("the patch does not apply to the snapshot: {e:#}")));
    if let Err(e) = patched {
        cleanup(store);
        return Err(e);
    }

    let result = (|| -> Result<Evidence> {
        // ------------------------------------------------------------ scope
        let is_port_file = |p: &str| p.starts_with(&format!("{}/", port::DIR));
        let has_port = changed.iter().any(|p| is_port_file(p));
        let mut scope_problems = vec![];
        // The focus functions this patch edits in their own language.
        let mut edited: BTreeSet<String> = BTreeSet::new();
        let mut orig_rep = Replayer::start(store, cfg, &orig, false)?;
        for p in &changed {
            if is_port_file(p) {
                continue;
            }
            if !attempt.scope.iter().any(|s| s == p) {
                // A port also brings the hooks of kernels ported earlier up to date (audited below).
                let read = |d: &Path| std::fs::read_to_string(d.join(p)).ok();
                if !has_port || !read(&orig).zip(read(&trial)).is_some_and(|(old, new)| port::only_adds_hooks(&old, &new)) {
                    scope_problems.push(format!("{p} is outside the attempt's scope ({})", attempt.scope.join(", ")));
                }
                continue;
            }
            let read = |d: &Path| std::fs::read_to_string(d.join(p)).unwrap_or_default();
            let (old, new) = (read(&orig), read(&trial));
            if !has_port && port::hook_blocks(&old) != port::hook_blocks(&new) {
                scope_problems.push(format!("{p}: changes a bfa:native hook but the patch has no {}/", port::DIR));
            }
            if port::only_adds_hooks(&old, &new) {
                continue;
            }
            let known = crate::adapter::language_for_file(p, &cfg.project.language);
            if !orig_rep.adapter.has("scope") || known.is_some_and(|l| l.name != cfg.project.language) {
                scope_problems.push(format!(
                    "{p}: changes more than the bfa:native hook, and the {} adapter cannot tell which functions changed",
                    crate::adapter::display_name(&cfg.project.language)
                ));
                continue;
            }
            let focus: Vec<J> = attempt.focus.iter().map(|f| session.place(f)).collect();
            let d = orig_rep.call("diff_scope", json!({"old": port::strip_hook(&old), "new": port::strip_hook(&new), "file": p, "focus": focus}), 60)?;
            if let Some(e) = d["error"].as_str() {
                scope_problems.push(format!("{p}: {e}"));
                continue;
            }
            let names = |key: &str| d[key].as_array().into_iter().flatten().filter_map(J::as_str).map(str::to_string).collect::<Vec<_>>();
            for q in names("changed") {
                if attempt.focus.contains(&q) {
                    edited.insert(q);
                } else {
                    scope_problems.push(format!("{p}: changes `{q}`, which is not in focus (re-plan with --also)"));
                }
            }
            for q in names("removed") {
                scope_problems.push(format!("{p}: removes `{q}`"));
            }
            for q in names("added") {
                scope_problems.push(format!("{p}: adds `{q}`, which other files can use (new helpers must be private, as by the name `_{q}`)"));
            }
            if d["module_changed"].as_bool() == Some(true) {
                scope_problems.push(format!("{p}: changes code outside of functions"));
            }
        }
        checks.push(if scope_problems.is_empty() {
            Check::pass("scope", format!("changes stay within {}", attempt.focus.join(", "))).required()
        } else {
            Check::fail("scope", scope_problems.join("; ")).required()
        });

        // ------------------------------------------------------------ build
        // Kernels first: some languages compile them into the project. The
        // original gets its own from earlier ports, so that this patch is
        // timed against the project as it is.
        let t = Instant::now();
        let native = build_kernels(cfg, &trial)?;
        let had = build_kernels(cfg, &orig)?;
        let _ = build_kernels(cfg, &ctrl)?;
        if let Some(o) = native {
            let build = crate::adapter::port_build(&cfg.project.language, &cfg.project.python).join(" ");
            let broken = had.is_some_and(|h| !h.ok());
            let check = if o.ok() {
                let was = if broken { "; the kernels the project has now do not build here, so the original is measured without them" } else { "" };
                Check::pass("native build", format!("`{build}` assembled every kernel{was}")).required()
            } else if broken && !has_port {
                // Not this patch's doing.
                Check::not_run("native build", format!("the project's own kernels do not build here, measured without them: {}", o.tail(4)))
            } else {
                Check::fail("native build", format!("{}: {}", o.describe(), o.tail(10))).required()
            };
            checks.push(check.millis(t.elapsed().as_millis() as u64));
        }
        let t = Instant::now();
        if let (Some(o), Some(tr)) = (build_project(cfg, &orig)?, build_project(cfg, &trial)?) {
            let _ = build_project(cfg, &ctrl)?;
            checks.push(
                match (o.ok(), tr.ok()) {
                    (_, false) => Check::fail("build", format!("{}: {}", tr.describe(), tr.tail(8))),
                    (false, true) => Check::unclear("build", format!("the original does not build: {}", o.tail(4))),
                    (true, true) => Check::pass("build", "builds"),
                }
                .gate(Gate::Build)
                .required()
                .millis(t.elapsed().as_millis() as u64),
            );
        }

        // ------------------------------------------------------------ native gates
        if has_port {
            log("  native: auditing generated files and running lab gates on each kernel");
            let lab_state = store.attempt_dir(&sid, &attempt.id).join("lab");
            let mut lab = Lab::open(&orig, cfg.clone(), &lab_state, None)?;
            lab.verbose = false;
            let (audit_checks, kernels) = port::audit(&orig, &trial, &mut lab, &attempt.focus)?;
            checks.extend(audit_checks.into_iter().map(Check::required));
            for k in kernels {
                let captured = store.load_cases(&sid, &k.kernel.function).map(|c| decode_cases(&c.visible)).unwrap_or_default();
                let (_contract, ev) = lab.check(&k.kernel.function, &k.source, captured)?;
                for g in &ev.gates {
                    let mut c = Check::from_gate(&format!("kernel {}: ", k.kernel.function), g);
                    c.gate = None; // levels are computed per kernel below
                    checks.push(c);
                }
                if ev.gates.is_empty() {
                    checks.push(Check::fail(format!("kernel {}", k.kernel.function), ev.failure.clone().unwrap_or_else(|| "did not build".into())));
                }
                kernel_gates.insert(k.kernel.function.clone(), ev.gates.clone());
                native_ev.push(NativeEvidence {
                    function: k.kernel.function.clone(),
                    level: ev.level,
                    calls: None,
                    fallbacks: None,
                    kernel_speedup: ev.speedup.as_ref().map(|s| s.describe()),
                });
            }
        }

        // ------------------------------------------------------------ tests
        let mut test_limit = None;
        if !cfg.checks.test.is_empty() {
            log("  tests: original, then trial");
            let t = Instant::now();
            let o = run_argv(cfg, &cfg.checks.test, &orig, &BTreeMap::new(), cfg.checks.timeout.0)?;
            let c = if !o.ok() {
                Check::unclear("tests", format!("the test suite fails on the original snapshot ({}): {}", o.describe(), o.tail(4)))
            } else {
                test_limit = Some(patience(&o, cfg.checks.timeout.0));
                let tr = run_argv(cfg, &cfg.checks.test, &trial, &BTreeMap::new(), cfg.checks.timeout.0)?;
                if tr.ok() {
                    Check::pass("tests", format!("`{}` passes on original and trial", cfg.checks.test.join(" ")))
                } else {
                    Check::fail("tests", format!("{}:\n{}", tr.describe(), tr.tail(15)))
                }
            };
            checks.push(c.gate(Gate::ProjectTests).required().millis(t.elapsed().as_millis() as u64));
        } else {
            checks.push(Check::not_run("tests", "no [checks] test configured"));
        }

        // ------------------------------------------------------------ replay
        let failed_so_far = checks.iter().any(|c| c.status == CheckStatus::Fail);
        if !failed_so_far && !orig_rep.adapter.has("replay") {
            for function in &attempt.focus {
                checks.push(Check::not_run(
                    format!("replay {function}"),
                    format!("the {} adapter cannot replay calls; the workloads and tests stand in", crate::adapter::display_name(&cfg.project.language)),
                ));
            }
        } else if !failed_so_far {
            let mut ctrl_rep = Replayer::start(store, cfg, &ctrl, false)?;
            let mut trial_rep = Replayer::start(store, cfg, &trial, true)?;
            let manifest = port::read_manifest(&trial);
            for function in &attempt.focus {
                let t = Instant::now();
                let cases = store.load_cases(&sid, function).unwrap_or_default();
                let mut seeds = decode_cases(&cases.visible);
                seeds.extend(decode_cases(&cases.held_out));
                let contract = orig_rep.call("inspect", json!({"function": function}), 120).ok().and_then(|raw| finish_contract(cfg, function, raw).ok());
                let mut rng = Rng::derive(cfg.proof.seed, function);
                let mut generated = vec![];
                if !seeds.is_empty() {
                    let mut budget = GENERATED_ELEMS;
                    for i in 0..cfg.proof.fuzz {
                        let m = mutate_case(&seeds[i % seeds.len()], &mut rng, any_number(contract.as_ref()));
                        let n = case_elems(&m);
                        if n <= budget {
                            budget -= n;
                            generated.push(m.iter().map(Value::to_json).collect::<Vec<J>>());
                        }
                    }
                }
                // Contract-typed edge and random cases, when the function has a
                // contract: boundaries real workloads rarely reach.
                let mut typed = vec![];
                let mut small = vec![];
                if let Some(c) = &contract {
                    let mut call = |method: &str, params: J| orig_rep.call(method, params, 300);
                    small = typed_calls(c, seeds.clone(), cfg.proof.seed, &mut call)?.small;
                    let kept = c.for_cases();
                    let mut g = Generator::new(&kept, cfg.proof.seed ^ 0x7E57).near(&small);
                    let mut v = g.edge_corpus(cfg.native.lab.edge_cases.min(400));
                    v.extend(g.corpus(200, Mode::Random { max_len: cfg.native.lab.max_len }));
                    typed = cases_to_replay(c, quick_first(v), &mut call)?;
                }
                let of_kind = |kind: &'static str, cases: Vec<Vec<J>>| cases.into_iter().map(|c| (kind, c)).collect::<Vec<_>>();
                let (mut kinds, mut all): (Vec<&str>, Vec<Vec<J>>) = take_turns(vec![
                    of_kind("captured", cases.visible),
                    of_kind("held-out", cases.held_out),
                    of_kind("generated", generated),
                    of_kind("contract edge", typed),
                ])
                .into_iter()
                .unzip();
                if all.is_empty() {
                    checks.push(Check::not_run(format!("replay {function}"), "no replayable calls were captured and the function has no contract"));
                    continue;
                }
                let id = format!("replay-{}", &sha256_hex(function.as_bytes())[..12]);
                // The original first: cases where it does not finish are dropped.
                let asked = all.len();
                let o = orig_rep.reference(function, &id, &mut all, &mut kinds, cfg)?;
                let hung = asked - all.len();
                for r in [&mut ctrl_rep, &mut trial_rep] {
                    r.load_cases(&id, &all)?;
                }
                let tmo = cfg.proof.case_timeout_ms * PATIENCE;
                let (c, _) = ctrl_rep.run(function, &id, all.len(), tmo, None)?;
                let (tr, native) = match trial_rep.run(function, &id, all.len(), tmo, None) {
                    Ok(x) => x,
                    Err(e) => {
                        checks.push(Check::fail(format!("replay {function}"), format!("the trial crashed or hung: {e:#}")).gate(Gate::Replay));
                        continue;
                    }
                };
                let policy = cfg.kernel(function).and_then(|k| k.compare).unwrap_or_default();
                let det = ComparePolicy::default();
                let stable: Vec<bool> = o.iter().zip(&c).map(|(a, b)| compare(a, b, &det) == Verdict::Match).collect();
                let unstable = stable.iter().filter(|s| !**s).count();
                let mut mismatch = None;
                let mut compared = 0;
                for (i, (a, b)) in o.iter().zip(&tr).enumerate() {
                    if !stable[i] {
                        continue;
                    }
                    match compare(a, b, &policy) {
                        Verdict::Match => compared += 1,
                        Verdict::Inconclusive => {}
                        Verdict::Mismatch(why) => {
                            let args = decode_case(&all[i]).iter().map(|v| v.render(6)).collect::<Vec<_>>().join(", ");
                            mismatch = Some(format!("{} case {i} ({function}({args})): {why}", kinds[i]));
                            break;
                        }
                    }
                }
                let of = |kind: &str| kinds.iter().filter(|k| **k == kind).count();
                let mut detail = format!(
                    "{compared} cases identical ({} captured, {} held out, {} generated, {} contract edge)",
                    of("captured"),
                    of("held-out"),
                    of("generated"),
                    of("contract edge")
                );
                // (A same-language edit of a ported function turns its kernel off.)
                let is_ported = has_port && manifest.as_ref().is_some_and(|m| m.kernels.iter().any(|k| &k.function == function));
                let mut native_problem = None;
                if is_ported {
                    let state = native["state"].as_str().unwrap_or("not imported");
                    let (calls, fb) = (native["calls"].as_u64(), native["fallbacks"].as_u64());
                    if state != "native" {
                        native_problem = Some(format!("the native kernel was not used ({state}); the patch would run the original"));
                    } else if let (Some(cl), Some(f)) = (calls, fb) {
                        detail.push_str(&format!("; native kernel handled {}/{} calls", cl - f.min(cl), cl));
                    }
                    if let Some(n) = native_ev.iter_mut().find(|n| &n.function == function) {
                        n.calls = calls;
                        n.fallbacks = fb;
                    }
                }
                if unstable > 0 {
                    detail.push_str(&format!("; {unstable} nondeterministic cases skipped"));
                }
                if hung > 0 {
                    detail.push_str(&format!("; {hung} cases left out (the original did not finish them in time)"));
                }
                let check = if let Some(m) = mismatch {
                    Check::fail(format!("replay {function}"), m)
                } else if let Some(p) = native_problem {
                    Check::fail(format!("replay {function}"), p)
                } else if compared == 0 {
                    Check::unclear(format!("replay {function}"), format!("no comparable cases ({unstable} nondeterministic, {hung} not finished in time)"))
                } else if unstable * 5 > all.len() {
                    Check::unclear(format!("replay {function}"), format!("{unstable}/{} cases are nondeterministic", all.len()))
                } else {
                    Check::pass(format!("replay {function}"), detail)
                };
                let failed = check.status == CheckStatus::Fail;
                checks.push(check.gate(Gate::Replay).millis(t.elapsed().as_millis() as u64));
                // Planted bugs: can these cases tell a wrong implementation apart?
                if !failed && cfg.proof.planted_bugs > 0 && orig_rep.adapter.has("plant") {
                    planted_ran = true;
                    let want = cfg.proof.planted_bugs;
                    let m = orig_rep.call("plant", json!({"function": function, "count": want + 4, "seed": cfg.proof.seed}), 120)?;
                    let mut probe: Option<(String, Vec<Vec<J>>, Vec<Outcome>)> = None;
                    let mut counted = 0;
                    for mutant in m["mutants"].as_array().cloned().unwrap_or_default() {
                        if counted == want {
                            break;
                        }
                        let label = format!("{} line {}", mutant["description"].as_str().unwrap_or("?"), mutant["line"]);
                        let mut loaded = vec![(id.as_str(), all.as_slice())];
                        if let Some((pid, cases, _)) = &probe {
                            loaded.insert(0, (pid, cases));
                        }
                        match try_mutant(&mut orig_rep, function, &loaded, &o, Some(&stable), &mutant, tmo)? {
                            Tried::Caught => {
                                counted += 1;
                                planted.planted += 1;
                                planted.caught += 1;
                                continue;
                            }
                            Tried::Unusable => continue,
                            Tried::Survived => {}
                        }
                        // Survived the replay: is the replay thin, or is the mutant equivalent?
                        if probe.is_none() {
                            let mut cases = probe_cases(cfg, function, contract.as_ref(), &seeds, &small, &mut orig_rep)?;
                            let pid = format!("{id}-probe");
                            let po = orig_rep.reference(function, &pid, &mut cases, &mut vec![], cfg)?;
                            probe = Some((pid, cases, po));
                        }
                        let (pid, cases, po) = probe.as_ref().unwrap();
                        let loaded = [(id.as_str(), all.as_slice()), (pid, cases)];
                        match try_mutant(&mut orig_rep, function, &loaded, po, None, &mutant, tmo)? {
                            Tried::Caught => {
                                counted += 1;
                                planted.planted += 1;
                                planted.uncaught.push(label);
                            }
                            Tried::Unusable => {}
                            Tried::Survived => planted.equivalent.push(label),
                        }
                    }
                    if let Some((pid, ..)) = probe {
                        let _ = orig_rep.call("drop_corpus", json!({"id": pid}), 30);
                    }
                }
                for r in [&mut orig_rep, &mut ctrl_rep, &mut trial_rep] {
                    let _ = r.call("drop_corpus", json!({"id": id}), 30);
                }
            }
        }

        // ------------------------------------------------------------ workloads
        let mut timings = vec![];
        let mut ran = vec![];
        if !checks.iter().any(|c| c.status == CheckStatus::Fail) {
            for w in &cfg.workloads {
                let t = Instant::now();
                let ignore: Vec<regex::Regex> = w.ignore_lines.iter().filter_map(|r| regex::Regex::new(r).ok()).collect();
                log(&format!("  workload {}: output check", w.name));
                let ro = run_workload_once(cfg, w, &orig, &ignore)?;
                let rc = run_workload_once(cfg, w, &ctrl, &ignore)?;
                let rt = run_workload_once(cfg, w, &trial, &ignore)?;
                let name = format!("workload {}", w.name);
                let declared: BTreeSet<&String> = w.outputs.iter().collect();
                let undeclared: Vec<&String> = rt.changed.iter().filter(|p| !declared.contains(p) && !ro.changed.contains(*p)).collect();
                let check = if !ro.out.ok() && ro.exit != rt.exit {
                    Check::fail(&name, format!("exit status changed: original {}, trial {}", ro.exit, rt.exit))
                } else if !rt.out.ok() && !ro.out.ok() {
                    Check::unclear(&name, format!("the workload fails on the original too ({})", ro.exit))
                } else if !rt.out.ok() {
                    Check::fail(&name, format!("the trial {}: {}", rt.exit, rt.out.tail(6)))
                } else if ro.stdout != rt.stdout {
                    if ro.stdout != rc.stdout {
                        Check::unclear(
                            &name,
                            format!(
                                "stdout is nondeterministic (control differs from original: {}); add ignore_lines",
                                first_difference(&ro.stdout, &rc.stdout)
                            ),
                        )
                    } else {
                        Check::fail(&name, format!("stdout differs: {}", first_difference(&ro.stdout, &rt.stdout)))
                    }
                } else if let Some((p, _)) = ro.outputs.iter().find(|(p, h)| rt.outputs.get(*p) != Some(h)) {
                    if ro.outputs.get(p) != rc.outputs.get(p) {
                        Check::unclear(&name, format!("declared output {p} is nondeterministic"))
                    } else {
                        Check::fail(&name, format!("declared output {p} differs"))
                    }
                } else if !undeclared.is_empty() {
                    Check::fail(
                        &name,
                        format!("undeclared output file(s) written by the trial: {}", undeclared.iter().map(|s| s.as_str()).collect::<Vec<_>>().join(", ")),
                    )
                } else if ro.state != rt.state {
                    Check::fail(&name, "state command output differs".to_string())
                } else if ro.stdout != rc.stdout {
                    Check::unclear(&name, "stdout is nondeterministic (control differs); add ignore_lines")
                } else {
                    Check::pass(
                        &name,
                        format!(
                            "{}, stdout identical ({} lines), {} declared output(s) identical, no undeclared files",
                            rt.exit,
                            rt.stdout.split_inclusive(|b| *b == b'\n').count(),
                            w.outputs.len()
                        ),
                    )
                };
                if check.status == CheckStatus::Pass {
                    let w = Workload { timeout: crate::config::Dur(patience(&ro.out, w.timeout.0)), ..w.clone() };
                    ran.push((w, ignore, ro));
                }
                checks.push(check.gate(Gate::Replay).required().millis(t.elapsed().as_millis() as u64));
            }
            // -------------------------------------------------------- timing
            if !checks.iter().any(|c| c.status == CheckStatus::Fail) {
                for w in &cfg.workloads {
                    timings.push(time_workload(cfg, w, [&orig, &ctrl, &trial], opts.runs.unwrap_or(cfg.proof.runs), log)?);
                }
            }
        }

        // ------------------------------------------------------------ the program
        // Functions edited in their own language whose calls cannot be
        // replayed: only what the whole program does speaks for them, so it
        // has to depend on them. The control's checkout is free now.
        let memory = bfa_core::verdict::MemoryLimit {
            growth: cfg.proof.max_memory_growth.0,
            slack_kb: crate::adapter::language(&cfg.project.language).and_then(|l| l.memory_slack_kb).unwrap_or(bfa_core::verdict::MEMORY_SLACK_KB),
        };
        let replayed = |checks: &[Check], f: &str| checks.iter().any(|c| c.status == CheckStatus::Pass && c.name == format!("replay {f}"));
        let alone: Vec<String> = edited.iter().filter(|f| !replayed(&checks, f)).cloned().collect();
        let gained = conclude(&checks, planted_ran.then_some(&planted), &timings, memory).decision == bfa_core::Decision::Verified;
        if gained && cfg.proof.planted_bugs > 0 && orig_rep.adapter.has("edits") {
            let mut program = Program { cfg, dir: &ctrl, workloads: ran, tests: test_limit, stamp: SystemTime::now() };
            // A recipe is right by its construction: one bug shows that the output depends on the function.
            let need = if attempt.strategy == Strategy::SameRecipe { 1 } else { cfg.proof.planted_bugs };
            for f in &alone {
                log(&format!("  planting bugs in {f}: does the program's output tell?"));
                let t = Instant::now();
                let tried = match plant_in_program(&mut orig_rep, &mut program, session.place(f), need, cfg.proof.seed) {
                    Ok(tried) if !tried.is_empty() => tried,
                    r => {
                        let why = r.err().map_or("none that the program runs with".to_string(), |e| format!("{e:#}"));
                        checks.push(Check::unclear(format!("planted bugs {f}"), why).millis(t.elapsed().as_millis() as u64));
                        continue;
                    }
                };
                planted_ran = true;
                planted.in_program.push(f.clone());
                let (noticed, missed): (Vec<_>, Vec<_>) = tried.into_iter().partition(|t| t.1);
                let missed = missed.into_iter().map(|t| t.0);
                planted.caught += noticed.len();
                planted.planted += noticed.len();
                if noticed.len() >= need {
                    planted.equivalent.extend(missed);
                } else {
                    planted.planted += missed.len();
                    planted.uncaught.extend(missed);
                }
            }
        }

        // ------------------------------------------------------------ verdict
        let planted_ref = planted_ran.then_some(&planted);
        let mut conclusion = conclude(&checks, planted_ref, &timings, memory);
        if !alone.is_empty() && conclusion.decision != bfa_core::Decision::Rejected {
            conclusion
                .reasons
                .push(format!("no verification level: the calls of {} cannot be replayed, so the evidence is what the whole program does", alone.join(", ")));
        }
        // Levels: same-language edits are memory-safe by construction;
        // ports take the weakest kernel's level with patch-level evidence.
        let integration: Vec<GateResult> = checks
            .iter()
            .filter(|c| matches!(c.gate, Some(Gate::ProjectTests | Gate::Replay)))
            .map(|c| GateResult { gate: c.gate.unwrap(), status: to_status(c), millis: c.millis })
            .collect();
        conclusion.level = if has_port {
            kernel_gates
                .values()
                .map(|g| {
                    let mut all = g.clone();
                    all.extend(integration.iter().cloned());
                    level_of(&all)
                })
                .min()
                .flatten()
        } else if !alone.is_empty() || checks.iter().any(|c| c.status == CheckStatus::Fail) {
            None
        } else {
            let pass = |gate: Gate, why: &str| GateResult { gate, status: Status::Pass(why.into()), millis: 0 };
            let mut all = vec![
                pass(Gate::Build, "same language"),
                pass(Gate::Assumptions, "same language"),
                pass(Gate::Differential, "replay"),
                pass(Gate::EdgeFuzz, "generated cases"),
            ];
            if !["c", "cpp"].contains(&cfg.project.language.as_str()) {
                all.push(pass(Gate::MemoryGuard, "memory-safe language"));
            }
            all.extend(integration.iter().cloned());
            level_of(&all)
        };
        if let (Some(min), Some(l)) = (Level::parse(&cfg.native.min_level), conclusion.level) {
            if has_port && l < min && conclusion.decision == bfa_core::Decision::Verified {
                conclusion.decision = bfa_core::Decision::Inconclusive;
                conclusion.reasons.insert(0, format!("kernel verification reached {l} but [native] min_level is {min}"));
            }
        }
        Ok(Evidence {
            id: vid.clone(),
            attempt: attempt.id.clone(),
            at: now(),
            patch_sha: patch_sha.clone(),
            changed: changed.clone(),
            checks: checks.clone(),
            planted: planted_ran.then(|| planted.clone()),
            timings,
            native: native_ev.clone(),
            conclusion,
            seconds: t0.elapsed().as_secs_f64(),
        })
    })();
    cleanup(store);
    let ev = result?;
    store.save_evidence(&sid, &ev)?;
    attempt.verifications.push(ev.id.clone());
    attempt.state = ev.conclusion.decision.as_str().to_string();
    store.save_attempt(&sid, attempt)?;
    Ok(ev)
}

/// Run a planted mutant over a loaded case set; true if any stable case
/// differs from the reference (a hang or crash also counts).
/// What became of a planted bug.
#[derive(Debug, PartialEq)]
enum Tried {
    Caught,
    Survived,
    /// It is no program of its language, or the pack cannot run it: it shows nothing.
    Unusable,
}

/// Runs a function with a planted bug on the last of the `loaded` sets of cases, all of which the function itself
/// finished.
fn try_mutant(
    rep: &mut Replayer,
    function: &str,
    loaded: &[(&str, &[Vec<J>])],
    reference: &[Outcome],
    stable: Option<&[bool]>,
    mutant: &J,
    tmo: u64,
) -> Result<Tried> {
    let imp = json!({"kind": "source", "source": mutant["source"], "label": mutant["kind"]});
    let id = loaded.last().map_or("", |l| l.0);
    let params = json!({"function": function, "id": id, "impl": imp, "timeout_ms": tmo, "stop_on_timeout": true});
    let outs: Vec<Outcome> = match rep.adapter.call("run_cases", params, Duration::from_secs(120 + 2 * tmo / 1000)) {
        Ok(r) => r["outcomes"].as_array().into_iter().flatten().filter_map(|x| Outcome::from_json(x).ok()).collect(),
        Err(RpcError::Remote(_)) => return Ok(Tried::Unusable),
        // It hung or crashed beyond what the adapter can contain. The next one needs the cases again.
        Err(_) => {
            rep.adapter.restart()?;
            for (id, cases) in loaded {
                rep.load_cases(id, cases)?;
            }
            return Ok(Tried::Caught);
        }
    };
    if !outs.is_empty() && outs.iter().all(|o| o.error.as_deref() == Some("CompileError")) {
        return Ok(Tried::Unusable);
    }
    let det = ComparePolicy::default();
    let differs = |(i, (got, want)): (usize, (&Outcome, &Outcome))| {
        stable.is_none_or(|s| s[i]) && (got.timeout || matches!(compare(want, got, &det), Verdict::Mismatch(_)))
    };
    let caught = outs.len() < reference.len() || outs.iter().zip(reference).enumerate().any(differs);
    Ok(if caught { Tried::Caught } else { Tried::Survived })
}

/// Whether any number will do as an argument, for all that is known: none is the size of a list that takes all memory.
fn any_number(contract: Option<&bfa_core::Contract>) -> bool {
    contract.is_some_and(|c| c.sizes.is_empty() && !c.makes_memory())
}

/// A much larger corpus used only to tell equivalent mutants from a thin
/// replay: contract-typed random and edge cases, or heavy fuzzing of the
/// captured calls when there is no contract.
fn probe_cases(
    cfg: &Config,
    function: &str,
    contract: Option<&bfa_core::Contract>,
    seeds: &[Vec<Value>],
    small: &[Vec<Value>],
    rep: &mut Replayer,
) -> Result<Vec<Vec<J>>> {
    let (mut typed, mut mutated) = (vec![], vec![]);
    let mut rng = Rng::derive(cfg.proof.seed ^ 0x9B0B, function);
    if let Some(c) = contract {
        let kept = c.for_cases();
        let mut g = Generator::new(&kept, cfg.proof.seed ^ 0x9B0B).near(small);
        let mut v = g.edge_corpus(cfg.native.lab.edge_cases);
        v.extend(g.corpus(cfg.native.lab.differential_cases.max(1000), Mode::Random { max_len: cfg.native.lab.max_len }));
        typed = cases_to_replay(c, quick_first(v), &mut |method, params| rep.call(method, params, 300))?;
    }
    if !seeds.is_empty() {
        let mut budget = PROBE_ELEMS;
        for i in 0..(cfg.proof.fuzz * 8).max(256) {
            let mut m = mutate_case(&seeds[i % seeds.len()], &mut rng, any_number(contract));
            if i % 3 == 0 {
                m = mutate_case(&m, &mut rng, any_number(contract));
            }
            let n = case_elems(&m);
            if n <= budget {
                budget -= n;
                mutated.push(m.iter().map(Value::to_json).collect());
            }
        }
    }
    Ok(take_turns(vec![typed, mutated]))
}

fn to_status(c: &Check) -> Status {
    match c.status {
        CheckStatus::Pass => Status::Pass(c.detail.clone()),
        CheckStatus::Fail => Status::Fail(c.detail.clone()),
        _ => Status::Skipped(c.detail.clone()),
    }
}

pub fn decode_case(c: &[J]) -> Vec<Value> {
    c.iter().filter_map(|v| Value::from_json(v).ok()).collect()
}

pub fn decode_cases(cs: &[Vec<J>]) -> Vec<Vec<Value>> {
    cs.iter().map(|c| decode_case(c)).filter(|c| !c.is_empty()).collect()
}

/// Interleaved timing: every round runs original, control and trial in a
/// random order; extended once to `max_runs` when the result is unclear.
fn time_workload(cfg: &Config, w: &Workload, dirs: [&PathBuf; 3], runs: usize, log: &dyn Fn(&str)) -> Result<Timing> {
    let mut rng = Rng::derive(cfg.proof.seed, &format!("timing:{}", w.name));
    for _ in 0..w.warmup {
        for d in dirs {
            run_argv(cfg, &w.run, d, &w.env, w.timeout.0)?;
        }
    }
    let mut secs: [Vec<f64>; 3] = [vec![], vec![], vec![]];
    let mut mem: [Vec<u64>; 3] = [vec![], vec![], vec![]];
    let mut round = |n: usize, secs: &mut [Vec<f64>; 3], mem: &mut [Vec<u64>; 3]| -> Result<()> {
        for _ in 0..n {
            let mut order = [0usize, 1, 2];
            rng.shuffle(&mut order);
            for i in order {
                let o = run_argv(cfg, &w.run, dirs[i], &w.env, w.timeout.0)?;
                if !o.ok() {
                    bail!("workload {} {} during timing in the {} checkout", w.name, o.describe(), ["original", "control", "trial"][i]);
                }
                secs[i].push(o.elapsed.as_secs_f64());
                if let Some(k) = o.peak_kb {
                    mem[i].push(k);
                }
            }
        }
        Ok(())
    };
    log(&format!("  workload {}: timing {runs} interleaved rounds", w.name));
    round(runs, &mut secs, &mut mem)?;
    let summarize = |secs: &[Vec<f64>; 3], mem: &[Vec<u64>; 3]| {
        let original = [mem[0].as_slice(), &mem[1]].concat();
        Timing::summarize(&w.name, &secs[0], &secs[1], &secs[2], &original, &mem[2], cfg.proof.min_gain.0, cfg.proof.confidence, cfg.proof.seed)
    };
    let mut t = summarize(&secs, &mem);
    if t.speed == bfa_core::Speed::Unclear && runs < cfg.proof.max_runs {
        let more = cfg.proof.max_runs - runs;
        log(&format!("  workload {}: close to the bar ({}); extending by {more} rounds", w.name, t.describe()));
        round(more, &mut secs, &mut mem).context("extended timing")?;
        t = summarize(&secs, &mem);
    }
    log(&format!("  workload {}: {}", w.name, t.describe()));
    Ok(t)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn output_is_compared_byte_for_byte() {
        let ignore = [regex::Regex::new("^took ").unwrap()];
        assert_eq!(filtered(b"a\ntook 3 ms\nb", &ignore), b"a\nb");
        assert_eq!(filtered(b"took 3 ms\r\n\xff\xd8\n", &ignore), b"\xff\xd8\n");
        // As text, both are "\u{fffd}\n": an image or an archive on stdout must not pass for another one.
        assert_ne!(filtered(b"\xff\n", &[]), filtered(b"\xfe\n", &[]));
        assert_eq!(first_difference(b"a\n\xff\n", b"a\n\xfe\n"), r#"line 2: expected "\xff\n", got "\xfe\n""#);
        assert_eq!(first_difference(b"a\nb\n", b"a\nc\n"), r#"line 2: expected "b", got "c""#);
        assert_eq!(first_difference(b"a\n", b""), r#"line 1: expected "a", got <end>"#);
        assert_eq!(first_difference(b"a\n", b"a"), "line 1: only one of them ends in a newline");
        let long = [vec![b'x'; 5000], b"1234\n".to_vec()].concat();
        let other = [vec![b'x'; 5000], b"1235\n".to_vec()].concat();
        let said = first_difference(&long, &other);
        assert!(said.len() < 300 && said.contains("1234") && said.contains("1235"), "{said}");
    }
}
