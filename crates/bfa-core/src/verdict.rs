//! The verdict: a pure function from evidence to a decision.
//!
//! An attempt is judged on the evidence gathered in fresh checkouts of the
//! frozen snapshot. The rules, in order:
//!
//! 1. Any failed check, or a required check that did not run → **rejected**.
//! 2. Speed: at least one workload must be faster than the bar with
//!    confidence, and no workload may be measurably slower or use more memory
//!    than allowed. A clear miss → **rejected**; a result that cannot be
//!    separated from the bar → **inconclusive**.
//! 3. Thin evidence (an unclear check, planted bugs the replay did not catch,
//!    or no passing correctness check at all) → **inconclusive**.
//! 4. Otherwise → **verified**.
//!
//! The bar is `max(control noise, min_gain)`: the control checkout is the
//! same code as the original, timed in the same interleaved schedule, so the
//! spread between the two is a direct measurement of noise on this machine
//! right now. It also says how to compare (`Way`): run times are judged in the
//! way in which original and control differ less.

use crate::level::{level_of, Gate, GateResult, Level, Status};
use crate::rng::Rng;
use crate::stats::{log_ratios, median, quantile};
use serde::{Deserialize, Serialize};

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum CheckStatus {
    Pass,
    Fail,
    /// Ran, but the result cannot support a decision (e.g. the original
    /// itself fails the test suite, or the output is nondeterministic).
    Unclear,
    NotRun,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct Check {
    pub name: String,
    pub status: CheckStatus,
    pub detail: String,
    /// A required check that did not run rejects the attempt.
    #[serde(default)]
    pub required: bool,
    /// Gate this check provides evidence for (verification level).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub gate: Option<Gate>,
    #[serde(default)]
    pub millis: u64,
}

impl Check {
    pub fn new(name: impl Into<String>, status: CheckStatus, detail: impl Into<String>) -> Check {
        Check { name: name.into(), status, detail: detail.into(), required: false, gate: None, millis: 0 }
    }
    pub fn pass(name: impl Into<String>, detail: impl Into<String>) -> Check {
        Check::new(name, CheckStatus::Pass, detail)
    }
    pub fn fail(name: impl Into<String>, detail: impl Into<String>) -> Check {
        Check::new(name, CheckStatus::Fail, detail)
    }
    pub fn unclear(name: impl Into<String>, detail: impl Into<String>) -> Check {
        Check::new(name, CheckStatus::Unclear, detail)
    }
    pub fn not_run(name: impl Into<String>, detail: impl Into<String>) -> Check {
        Check::new(name, CheckStatus::NotRun, detail)
    }
    pub fn required(mut self) -> Check {
        self.required = true;
        self
    }
    pub fn gate(mut self, g: Gate) -> Check {
        self.gate = Some(g);
        self
    }
    pub fn millis(mut self, ms: u64) -> Check {
        self.millis = ms;
        self
    }
    /// From a lab gate result (native kernels).
    pub fn from_gate(prefix: &str, g: &GateResult) -> Check {
        let status = match &g.status {
            Status::Pass(_) => CheckStatus::Pass,
            Status::Fail(_) => CheckStatus::Fail,
            Status::Skipped(_) => CheckStatus::NotRun,
        };
        Check {
            name: format!("{prefix}{}", g.gate.title()),
            status,
            detail: g.status.detail().to_string(),
            required: false,
            gate: Some(g.gate),
            millis: g.millis,
        }
    }
    pub fn label(&self) -> &'static str {
        match self.status {
            CheckStatus::Pass => "pass",
            CheckStatus::Fail => "FAIL",
            CheckStatus::Unclear => "unclear",
            CheckStatus::NotRun => "not run",
        }
    }
}

/// Planted-bug (mutation) results: can the checks tell a wrong
/// implementation from the right one?
#[derive(Clone, Debug, Default, PartialEq, Serialize, Deserialize)]
pub struct Planted {
    pub planted: usize,
    pub caught: usize,
    pub uncaught: Vec<String>,
    /// Mutants no corpus could distinguish (likely equivalent); replaced by
    /// the next mutant and not counted.
    #[serde(default)]
    pub equivalent: Vec<String>,
    /// Functions whose calls cannot be replayed: their bugs were planted in
    /// the program, for its output and its tests to notice.
    #[serde(default)]
    pub in_program: Vec<String>,
}

/// Interleaved timing of one workload in three fresh checkouts.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct Timing {
    pub workload: String,
    pub runs: usize,
    /// Run times: medians, or the fast ends where those are compared.
    pub original_s: f64,
    pub control_s: f64,
    pub trial_s: f64,
    #[serde(default)]
    pub way: Way,
    /// Relative noise measured as the control/original spread (floored).
    pub noise: f64,
    /// Original and control (their geometric mean) / trial, with a bootstrap CI.
    pub gain: f64,
    pub gain_low: f64,
    pub gain_high: f64,
    /// 1 + max(noise, min_gain).
    pub threshold: f64,
    pub memory_original_kb: Option<u64>,
    pub memory_trial_kb: Option<u64>,
    /// Lower end of the confidence interval of trial / original peak memory.
    #[serde(default)]
    pub memory_low: Option<f64>,
    pub speed: Speed,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Speed {
    /// Lower confidence bound clears the bar.
    Better,
    /// Cannot be separated from the bar either way.
    Unclear,
    /// Upper bound is below the bar: not enough gain to matter.
    Lacking,
    /// Measurably slower than the original.
    Slower,
}

pub const NOISE_FLOOR: f64 = 0.005;

/// How the run times of two checkouts are compared. All that a busy machine
/// can do to a run is to slow it down, for a fraction of a second or for
/// minutes, and each way is steady against one of the two.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Way {
    /// The median of the rounds' own ratios: a machine that is slow for longer
    /// than a round takes slows all of the round.
    #[default]
    Rounds,
    /// The ratio of the fast ends (10th percentiles) of the runs: where some
    /// runs are disturbed and others are not.
    Fastest,
}

impl Way {
    fn time(self, runs: &[f64]) -> f64 {
        match self {
            Way::Rounds => median(runs),
            Way::Fastest => quantile(runs, 0.1),
        }
    }
    /// How much longer the original takes than the control, and the two of
    /// them (their geometric mean) than the trial, by the rounds `drawn`: the
    /// logarithms of the ratios.
    fn compare(self, runs: [&[f64]; 3], drawn: &[usize]) -> (f64, f64) {
        let [o, c, t] = runs.map(|r| drawn.iter().map(|&i| r[i]).collect::<Vec<f64>>());
        match self {
            Way::Rounds => {
                let ratio = |a: &[f64], b: &[f64]| median(&log_ratios(a, b));
                (ratio(&o, &c), (ratio(&o, &t) + ratio(&c, &t)) / 2.0)
            }
            Way::Fastest => {
                let [o, c, t] = [o, c, t].map(|r| self.time(&r).max(f64::MIN_POSITIVE).ln());
                (o - c, (o + c) / 2.0 - t)
            }
        }
    }
    /// The noise between original and control, the gain, and its confidence
    /// interval. Whole rounds are resampled.
    fn judge(self, runs: [&[f64]; 3], confidence: f64, mut rng: Rng) -> (f64, f64, (f64, f64)) {
        let rounds = runs.iter().map(|r| r.len()).min().unwrap_or(0);
        let gain = self.compare(runs, &(0..rounds).collect::<Vec<_>>()).1.exp();
        let (same, gains): (Vec<f64>, Vec<f64>) = (0..if rounds == 0 { 0 } else { 2000 })
            .map(|_| {
                let drawn: Vec<usize> = (0..rounds).map(|_| rng.below(rounds as u64) as usize).collect();
                let (same, gain) = self.compare(runs, &drawn);
                (same.exp(), gain.exp())
            })
            .unzip();
        let alpha = (1.0 - confidence) / 2.0;
        let interval = |v: &[f64]| (quantile(v, alpha), quantile(v, 1.0 - alpha));
        let (low, high) = interval(&same);
        ((1.0 - low).abs().max((high - 1.0).abs()).max(NOISE_FLOOR), gain, interval(&gains))
    }
}

/// The confidence interval of the ratio of two medians.
fn boot_ratio(num: &[f64], den: &[f64], confidence: f64, rng: &mut Rng) -> (f64, f64) {
    let iters = 2000;
    let mut ratios = Vec::with_capacity(iters);
    let mut a = vec![0.0; num.len()];
    let mut b = vec![0.0; den.len()];
    for _ in 0..iters {
        for x in a.iter_mut() {
            *x = num[rng.below(num.len() as u64) as usize];
        }
        for x in b.iter_mut() {
            *x = den[rng.below(den.len() as u64) as usize];
        }
        let d = median(&b);
        if d > 0.0 {
            ratios.push(median(&a) / d);
        }
    }
    if ratios.is_empty() {
        return (f64::NAN, f64::NAN);
    }
    let alpha = (1.0 - confidence) / 2.0;
    (quantile(&ratios, alpha), quantile(&ratios, 1.0 - alpha))
}

impl Timing {
    /// Summarize interleaved samples (seconds) of the original, control and
    /// trial checkouts: the i-th of each are from the same round.
    #[allow(clippy::too_many_arguments)]
    pub fn summarize(
        workload: &str,
        original: &[f64],
        control: &[f64],
        trial: &[f64],
        mem_original: &[u64],
        mem_trial: &[u64],
        min_gain: f64,
        confidence: f64,
        seed: u64,
    ) -> Timing {
        let runs = [original, control, trial];
        let [rounds, fastest] = [Way::Rounds, Way::Fastest].map(|way| way.judge(runs, confidence, Rng::derive(seed, workload)));
        let usual_gain = rounds.1;
        let (way, (noise, gain, (gl, gh))) = if fastest.0 < rounds.0 { (Way::Fastest, fastest) } else { (Way::Rounds, rounds) };
        let threshold = 1.0 + noise.max(min_gain);
        // A gain that only the fastest runs have is none.
        let speed = if gl > threshold && usual_gain > 1.0 + min_gain {
            Speed::Better
        } else if gh < 1.0 / (1.0 + noise) {
            Speed::Slower
        } else if gh < threshold {
            Speed::Lacking
        } else {
            Speed::Unclear
        };
        let med_u = |xs: &[u64]| -> Option<u64> {
            (!xs.is_empty()).then(|| {
                let v: Vec<f64> = xs.iter().map(|&x| x as f64).collect();
                median(&v) as u64
            })
        };
        Timing {
            workload: workload.to_string(),
            runs: trial.len(),
            original_s: way.time(original),
            control_s: way.time(control),
            trial_s: way.time(trial),
            way,
            noise,
            gain,
            gain_low: gl,
            gain_high: gh,
            threshold,
            memory_original_kb: med_u(mem_original),
            memory_trial_kb: med_u(mem_trial),
            memory_low: (!mem_original.is_empty() && !mem_trial.is_empty()).then(|| {
                let f = |xs: &[u64]| xs.iter().map(|&x| x as f64).collect::<Vec<f64>>();
                boot_ratio(&f(mem_trial), &f(mem_original), confidence, &mut Rng::derive(seed, "memory")).0
            }),
            speed,
        }
    }

    pub fn memory_growth(&self) -> Option<f64> {
        match (self.memory_original_kb, self.memory_trial_kb) {
            (Some(a), Some(b)) if a > 0 => Some(b as f64 / a as f64 - 1.0),
            _ => None,
        }
    }

    /// Peak memory the trial used beyond the original's, in KiB (0 when it
    /// used less or was not measured).
    pub fn memory_growth_kb(&self) -> u64 {
        match (self.memory_original_kb, self.memory_trial_kb) {
            (Some(a), Some(b)) => b.saturating_sub(a),
            _ => 0,
        }
    }

    /// How many runs of each checkout the figures are about, and which.
    pub fn runs_text(&self) -> String {
        match self.way {
            Way::Rounds => format!("{} runs", self.runs),
            Way::Fastest => format!("the fastest of {} runs", self.runs),
        }
    }

    pub fn describe(&self) -> String {
        format!(
            "{:.2}x [95% CI {:.2}x–{:.2}x] vs bar {:.2}x (noise {:.1}%), {}: {:.4}s → {:.4}s",
            self.gain,
            self.gain_low,
            self.gain_high,
            self.threshold,
            self.noise * 100.0,
            self.runs_text(),
            (self.original_s + self.control_s) / 2.0,
            self.trial_s
        )
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Decision {
    Verified,
    Rejected,
    Inconclusive,
}

impl Decision {
    pub fn as_str(self) -> &'static str {
        match self {
            Decision::Verified => "verified",
            Decision::Rejected => "rejected",
            Decision::Inconclusive => "inconclusive",
        }
    }
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct Conclusion {
    pub decision: Decision,
    pub reasons: Vec<String>,
    /// Verification level supported by the evidence (independent of speed).
    pub level: Option<Level>,
}

/// Verification level from checks that carry a gate.
pub fn level_from_checks(checks: &[Check]) -> Option<Level> {
    let gates: Vec<GateResult> = checks
        .iter()
        .filter_map(|c| {
            let g = c.gate?;
            let status = match c.status {
                CheckStatus::Pass => Status::Pass(c.detail.clone()),
                CheckStatus::Fail => Status::Fail(c.detail.clone()),
                CheckStatus::Unclear | CheckStatus::NotRun => Status::Skipped(c.detail.clone()),
            };
            Some(GateResult { gate: g, status, millis: c.millis })
        })
        .collect();
    level_of(&gates)
}

/// Memory growth below this many KiB never rejects a change, whatever its
/// share: loading a native library costs a fixed few hundred KiB, which is
/// more than the allowed growth of a small interpreter's peak. Runtimes that
/// choose the size of their heap themselves need more: a program that runs
/// faster allocates faster, and the collector answers with a larger heap.
pub const MEMORY_SLACK_KB: u64 = 2048;

/// What peak memory may grow by.
#[derive(Clone, Copy, Debug)]
pub struct MemoryLimit {
    /// Part of the original's.
    pub growth: f64,
    pub slack_kb: u64,
}

/// The verdict. Pure: the same evidence always gives the same decision.
pub fn conclude(checks: &[Check], planted: Option<&Planted>, timings: &[Timing], memory: MemoryLimit) -> Conclusion {
    let level = level_from_checks(checks);
    let mut reasons = vec![];
    // Rule 1: failures and missing required evidence.
    for c in checks {
        match c.status {
            CheckStatus::Fail => reasons.push(format!("{} failed: {}", c.name, first_line(&c.detail))),
            CheckStatus::NotRun if c.required => reasons.push(format!("required check {} did not run: {}", c.name, first_line(&c.detail))),
            _ => {}
        }
    }
    if !reasons.is_empty() {
        return Conclusion { decision: Decision::Rejected, reasons, level };
    }
    // Rule 2: speed and memory.
    if timings.is_empty() {
        return Conclusion { decision: Decision::Inconclusive, reasons: vec!["no workload was timed".into()], level };
    }
    let mut unclear = vec![];
    let mut notes = vec![];
    for t in timings {
        if t.speed == Speed::Slower {
            reasons.push(format!("workload {} is slower: {}", t.workload, t.describe()));
        }
        if let Some(g) = t.memory_growth().filter(|g| *g > memory.growth) {
            let kb = t.memory_growth_kb();
            let grew = format!("workload {} peak memory grew {:.0}%, by {kb} KiB (limit {:.0}%)", t.workload, g * 100.0, memory.growth * 100.0);
            if kb > memory.slack_kb && t.memory_low.is_none_or(|low| low - 1.0 > memory.growth) {
                reasons.push(grew);
            } else {
                notes.push(format!("{grew}: no more than the memory of such a program varies by"));
            }
        }
        if t.speed == Speed::Unclear {
            unclear.push(format!("workload {} cannot be separated from the bar: {}", t.workload, t.describe()));
        }
    }
    if !reasons.is_empty() {
        return Conclusion { decision: Decision::Rejected, reasons, level };
    }
    if !timings.iter().any(|t| t.speed == Speed::Better) {
        if unclear.is_empty() {
            let best = timings.iter().map(|t| format!("{}: {}", t.workload, t.describe())).collect::<Vec<_>>().join("; ");
            return Conclusion { decision: Decision::Rejected, reasons: vec![format!("not measurably faster than the bar ({best})")], level };
        }
        return Conclusion { decision: Decision::Inconclusive, reasons: unclear, level };
    }
    // Rule 3: thin evidence.
    let mut thin = vec![];
    for c in checks.iter().filter(|c| c.status == CheckStatus::Unclear) {
        thin.push(format!("{} is unclear: {}", c.name, first_line(&c.detail)));
    }
    if let Some(p) = planted {
        if p.caught < p.planted {
            thin.push(format!(
                "the checks noticed only {}/{} planted bugs (missed: {}): their inputs may not exercise the change",
                p.caught,
                p.planted,
                p.uncaught.join("; ")
            ));
        }
    }
    let correctness =
        checks.iter().any(|c| c.status == CheckStatus::Pass && c.gate.is_some_and(|g| matches!(g, Gate::Replay | Gate::ProjectTests | Gate::Differential)));
    if !correctness {
        thin.push("no correctness check passed (no tests, replay, or differential evidence)".into());
    }
    if !thin.is_empty() {
        return Conclusion { decision: Decision::Inconclusive, reasons: thin, level };
    }
    let mut why: Vec<String> = timings.iter().filter(|t| t.speed == Speed::Better).map(|t| format!("{}: {}", t.workload, t.describe())).collect();
    why.extend(unclear);
    why.extend(notes);
    Conclusion { decision: Decision::Verified, reasons: why, level }
}

fn first_line(s: &str) -> &str {
    s.lines().next().unwrap_or("")
}

#[cfg(test)]
mod tests {
    use super::*;

    const LIMIT: MemoryLimit = MemoryLimit { growth: 0.15, slack_kb: MEMORY_SLACK_KB };

    fn timing(gain: f64, noise_sd: f64) -> Timing {
        let mut r = Rng::new(7);
        let mut jitter = |base: f64| base * (1.0 + noise_sd * (r.f64() - 0.5));
        let orig: Vec<f64> = (0..15).map(|_| jitter(1.0)).collect();
        let ctrl: Vec<f64> = (0..15).map(|_| jitter(1.0)).collect();
        let trial: Vec<f64> = (0..15).map(|_| jitter(1.0 / gain)).collect();
        Timing::summarize("w", &orig, &ctrl, &trial, &[1000; 3], &[1010; 3], 0.03, 0.95, 1)
    }

    fn ok_checks() -> Vec<Check> {
        vec![Check::pass("tests", "ok").gate(Gate::ProjectTests).required(), Check::pass("replay", "ok").gate(Gate::Replay)]
    }

    #[test]
    fn clear_gain_is_verified() {
        let t = timing(1.5, 0.02);
        assert_eq!(t.speed, Speed::Better);
        let c = conclude(&ok_checks(), Some(&Planted { planted: 3, caught: 3, ..Default::default() }), &[t], LIMIT);
        assert_eq!(c.decision, Decision::Verified, "{:?}", c.reasons);
    }

    /// A machine that changes between full speed and a slower one, each for
    /// about `phase` runs: how it judges a gain in 21 rounds.
    fn on_a_busy_machine(gain: f64, phase: f64, seed: u64) -> Timing {
        let mut r = Rng::new(seed);
        let (mut speed, mut v) = (1.0, [vec![], vec![], vec![]]);
        for _ in 0..21 {
            let mut order = [0, 1, 2];
            r.shuffle(&mut order);
            for i in order {
                // A run may have a part of either speed.
                let before = speed;
                if r.chance(1.0 / phase) {
                    speed = if speed == 1.0 { 1.3 + r.f64() } else { 1.0 };
                }
                let part = r.f64();
                v[i].push((part * before + (1.0 - part) * speed) * (1.0 + 0.02 * r.f64()) / if i == 2 { gain } else { 1.0 });
            }
        }
        Timing::summarize("w", &v[0], &v[1], &v[2], &[], &[], 0.03, 0.95, seed)
    }

    #[test]
    fn a_busy_machine_hides_no_gain_and_shows_none() {
        let mut fastest = vec![];
        for phase in [3.0, 40.0] {
            let of_100 = |gain: f64| -> Vec<Timing> { (0..100).map(|seed| on_a_busy_machine(gain, phase, seed)).collect() };
            let count = |t: &[Timing], speed: Speed| t.iter().filter(|t| t.speed == speed).count();
            let (none, little) = (of_100(1.0), of_100(1.02));
            let wrong = [count(&none, Speed::Better), count(&little, Speed::Better), count(&none, Speed::Slower)];
            assert!(wrong.iter().all(|&n| n <= 2), "phases of {phase} runs, no gain: {wrong:?}");
            let (some, much) = (of_100(1.3), of_100(1.8));
            let right = [count(&some, Speed::Better), count(&much, Speed::Better)];
            assert!(right[0] > 85 && right[1] > 97, "phases of {phase} runs, a gain: {right:?}");
            fastest.push(some.iter().filter(|t| t.way == Way::Fastest).count());
        }
        assert!(fastest[0] > fastest[1] + 10, "short phases disturb single runs, long ones whole rounds: {fastest:?}");
    }

    #[test]
    fn a_gain_of_the_fastest_runs_alone_is_none() {
        // One run in five of the trial takes a shortcut, the others take as long as the original.
        let same: Vec<f64> = (0..20).map(|i| 1.0 + 0.001 * (i % 7) as f64).collect();
        let trial: Vec<f64> = same.iter().enumerate().map(|(i, t)| if i % 5 == 0 { t / 2.0 } else { *t }).collect();
        let t = Timing::summarize("w", &same, &same, &trial, &[], &[], 0.03, 0.95, 1);
        assert_ne!(t.speed, Speed::Better, "{}", t.describe());
    }

    #[test]
    fn failure_rejects_even_when_fast() {
        let mut checks = ok_checks();
        checks.push(Check::fail("workload output", "line 3 differs"));
        let c = conclude(&checks, None, &[timing(3.0, 0.02)], LIMIT);
        assert_eq!(c.decision, Decision::Rejected);
    }

    #[test]
    fn required_not_run_rejects() {
        let checks = vec![Check::not_run("tests", "no runner").required()];
        assert_eq!(conclude(&checks, None, &[timing(3.0, 0.02)], LIMIT).decision, Decision::Rejected);
    }

    #[test]
    fn no_gain_is_rejected_and_noise_is_inconclusive() {
        let c = conclude(&ok_checks(), None, &[timing(1.0, 0.01)], LIMIT);
        assert_eq!(c.decision, Decision::Rejected, "{:?}", c.reasons);
        let noisy = timing(1.06, 0.6);
        let c = conclude(&ok_checks(), None, &[noisy], LIMIT);
        assert_ne!(c.decision, Decision::Verified, "{:?}", c.reasons);
    }

    #[test]
    fn slower_workload_rejects() {
        let c = conclude(&ok_checks(), None, &[timing(1.5, 0.02), Timing { workload: "b".into(), ..timing(0.5, 0.02) }], LIMIT);
        assert_eq!(c.decision, Decision::Rejected);
    }

    #[test]
    fn uncaught_planted_bugs_are_thin_evidence() {
        let p = Planted { planted: 3, caught: 2, uncaught: vec!["boundary".into()], ..Default::default() };
        let c = conclude(&ok_checks(), Some(&p), &[timing(1.5, 0.02)], LIMIT);
        assert_eq!(c.decision, Decision::Inconclusive);
    }

    #[test]
    fn memory_budget() {
        let with = |original: &[u64], trial: &[u64]| Timing::summarize("w", &[1.0; 9], &[1.0; 9], &[0.5; 9], original, trial, 0.03, 0.95, 1);
        let decide = |t: Timing, limit| conclude(&ok_checks(), None, &[t], limit);
        assert_eq!(decide(with(&[20_000; 9], &[40_000; 9]), LIMIT).decision, Decision::Rejected);
        // A small process: growth over the share but under the slack is allowed.
        let c = decide(with(&[3_500; 9], &[4_100; 9]), LIMIT);
        assert_eq!(c.decision, Decision::Verified);
        assert!(c.reasons.iter().any(|r| r.contains("grew 17%, by 600 KiB")), "{:?}", c.reasons);
        // A runtime that sizes its own heap: more slack.
        let jvm = with(&[60_000; 9], &[80_000; 9]);
        assert_eq!(decide(jvm.clone(), LIMIT).decision, Decision::Rejected);
        assert_eq!(decide(jvm, MemoryLimit { slack_kb: 32 << 10, ..LIMIT }).decision, Decision::Verified);
        // Peaks that vary by more than the growth do not show that it grew.
        let spread = with(&[70_000, 95_000, 80_000, 72_000, 99_000, 76_000, 90_000], &[70_000, 96_000, 99_000, 93_000, 72_000, 98_000, 75_000]);
        assert!(spread.memory_growth().unwrap() > 0.15);
        assert_eq!(decide(spread, LIMIT).decision, Decision::Verified);
    }

    #[test]
    fn level_from_gated_checks() {
        let checks = vec![
            Check::pass("build", "").gate(Gate::Build),
            Check::pass("diff", "").gate(Gate::Differential),
            Check::pass("edge", "").gate(Gate::EdgeFuzz),
            Check::pass("mem", "").gate(Gate::MemoryGuard),
            Check::pass("replay", "").gate(Gate::Replay),
        ];
        assert_eq!(level_from_checks(&checks), Some(Level::V4));
    }
}
