//! Verification gates and levels.
//!
//! Gates are the independent checks a candidate goes through; levels summarize
//! how much evidence exists. A level is reached only when every gate it and the
//! levels below it require has passed — evidence is cumulative.
//!
//! | Level | Name         | Requires                                                    |
//! |-------|--------------|-------------------------------------------------------------|
//! | V0    | Builds       | assembles, exports the kernel symbol, runs on this CPU      |
//! | V1    | Differential | matches the reference on held-out randomized inputs         |
//! | V2    | Hardened     | + edge cases, every lane and tail length, mutation fuzzing  |
//! | V3    | Memory-safe  | + guard-page harness (bounds, read-only inputs, registers)  |
//! | V4    | Integrated   | + project test suite and/or application replay              |
//! | V5    | Proven       | + equivalence proven over the stated domain                 |

use serde::{Deserialize, Serialize};
use std::fmt;

#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
pub enum Level {
    V0,
    V1,
    V2,
    V3,
    V4,
    V5,
}

impl Level {
    pub fn name(self) -> &'static str {
        match self {
            Level::V0 => "Builds",
            Level::V1 => "Differential",
            Level::V2 => "Hardened",
            Level::V3 => "Memory-safe",
            Level::V4 => "Integrated",
            Level::V5 => "Proven",
        }
    }

    pub fn parse(s: &str) -> Option<Level> {
        Some(match s.trim().to_ascii_uppercase().as_str() {
            "V0" => Level::V0,
            "V1" => Level::V1,
            "V2" => Level::V2,
            "V3" => Level::V3,
            "V4" => Level::V4,
            "V5" => Level::V5,
            _ => return None,
        })
    }
}

impl fmt::Display for Level {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{:?} {}", self, self.name())
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Gate {
    Build,
    Assumptions,
    Differential,
    EdgeFuzz,
    /// Every sequence length 0..=33 and special values at every element
    /// position: where vector lanes and the scalar tail after a vector loop
    /// go wrong. Skipped for kernels without sequence arguments.
    Lanes,
    MemoryGuard,
    ProjectTests,
    Replay,
    Formal,
}

impl Gate {
    pub fn title(self) -> &'static str {
        match self {
            Gate::Build => "Assembly & ABI",
            Gate::Assumptions => "Assumption audit",
            Gate::Differential => "Differential testing",
            Gate::EdgeFuzz => "Edge cases & fuzzing",
            Gate::Lanes => "Vector lanes & tails",
            Gate::MemoryGuard => "Guard-page harness",
            Gate::ProjectTests => "Project test suite",
            Gate::Replay => "Application replay",
            Gate::Formal => "Formal / exhaustive proof",
        }
    }
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(tag = "status", content = "detail", rename_all = "lowercase")]
pub enum Status {
    Pass(String),
    Fail(String),
    Skipped(String),
}

impl Status {
    pub fn passed(&self) -> bool {
        matches!(self, Status::Pass(_))
    }
    pub fn failed(&self) -> bool {
        matches!(self, Status::Fail(_))
    }
    pub fn detail(&self) -> &str {
        match self {
            Status::Pass(d) | Status::Fail(d) | Status::Skipped(d) => d,
        }
    }
    pub fn label(&self) -> &'static str {
        match self {
            Status::Pass(_) => "pass",
            Status::Fail(_) => "FAIL",
            Status::Skipped(_) => "skipped",
        }
    }
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct GateResult {
    pub gate: Gate,
    #[serde(flatten)]
    pub status: Status,
    #[serde(default)]
    pub millis: u64,
}

fn status_of(gates: &[GateResult], g: Gate) -> Option<&Status> {
    gates.iter().rev().find(|r| r.gate == g).map(|r| &r.status)
}

fn passed(gates: &[GateResult], g: Gate) -> bool {
    status_of(gates, g).is_some_and(Status::passed)
}

fn not_failed(gates: &[GateResult], g: Gate) -> bool {
    !status_of(gates, g).is_some_and(Status::failed)
}

/// Highest level supported by the evidence, or `None` if the candidate does
/// not even build. Any failed gate anywhere disqualifies levels above it.
pub fn level_of(gates: &[GateResult]) -> Option<Level> {
    if !passed(gates, Gate::Build) || !not_failed(gates, Gate::Assumptions) {
        return None;
    }
    let mut lvl = Level::V0;
    if !passed(gates, Gate::Differential) {
        return Some(lvl);
    }
    lvl = Level::V1;
    if !passed(gates, Gate::EdgeFuzz) || !not_failed(gates, Gate::Lanes) {
        return Some(lvl);
    }
    lvl = Level::V2;
    if !passed(gates, Gate::MemoryGuard) {
        return Some(lvl);
    }
    lvl = Level::V3;
    let integ = [Gate::ProjectTests, Gate::Replay];
    if !integ.iter().all(|g| not_failed(gates, *g)) || !integ.iter().any(|g| passed(gates, *g)) {
        return Some(lvl);
    }
    lvl = Level::V4;
    if passed(gates, Gate::Formal) {
        lvl = Level::V5;
    }
    Some(lvl)
}

/// True if any gate failed (the candidate is incorrect or unsafe).
pub fn any_failed(gates: &[GateResult]) -> bool {
    gates.iter().any(|g| g.status.failed())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn g(gate: Gate, s: Status) -> GateResult {
        GateResult { gate, status: s, millis: 0 }
    }
    fn pass(gate: Gate) -> GateResult {
        g(gate, Status::Pass(String::new()))
    }

    #[test]
    fn ladder() {
        assert_eq!(level_of(&[]), None);
        let mut v = vec![pass(Gate::Build)];
        assert_eq!(level_of(&v), Some(Level::V0));
        v.push(pass(Gate::Differential));
        v.push(pass(Gate::EdgeFuzz));
        assert_eq!(level_of(&v), Some(Level::V2));
        v.push(g(Gate::Lanes, Status::Fail("length 7".into())));
        assert_eq!(level_of(&v), Some(Level::V1));
        v.push(pass(Gate::Lanes));
        v.push(pass(Gate::MemoryGuard));
        assert_eq!(level_of(&v), Some(Level::V3));
        v.push(g(Gate::ProjectTests, Status::Skipped("not configured".into())));
        assert_eq!(level_of(&v), Some(Level::V3));
        v.push(pass(Gate::Replay));
        assert_eq!(level_of(&v), Some(Level::V4));
        v.push(pass(Gate::Formal));
        assert_eq!(level_of(&v), Some(Level::V5));
        v.push(g(Gate::MemoryGuard, Status::Fail("SIGSEGV".into())));
        assert_eq!(level_of(&v), Some(Level::V2));
    }

    #[test]
    fn unapproved_assumptions_disqualify() {
        let v = vec![pass(Gate::Build), g(Gate::Assumptions, Status::Fail("x".into())), pass(Gate::Differential)];
        assert_eq!(level_of(&v), None);
    }
}
