//! Persistent records: sessions, attempts and verification evidence.
//!
//! A **session** owns a frozen snapshot of the project, the baseline runs, the
//! profile, the ranked targets and the captured replay cases. An **attempt**
//! owns one change: its focus functions, strategy, workspace, patch and the
//! evidence of every verification run.

use bfa_core::{Check, Conclusion, Planted, Timing};
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;

pub const SESSION_SCHEMA: &str = "bfa-session/1";

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct Session {
    pub schema: String,
    pub id: String,
    pub created: u64,
    pub root: String,
    pub base_commit: String,
    /// Snapshot contents: path → sha256 of the bytes frozen in the session.
    pub files: BTreeMap<String, String>,
    pub config_sha: String,
    pub quick: bool,
    pub whole: bool,
    pub baselines: Vec<Baseline>,
    pub profile: Vec<Profiled>,
    pub targets: Vec<Target>,
    pub notes: Vec<String>,
    pub attempts: Vec<String>,
}

/// One clean run of a workload in the snapshot.
#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct Baseline {
    pub workload: String,
    /// `replay` (calls can be captured and replayed), `profile` (functions
    /// can be ranked but not replayed) or `workload` (timing and output only).
    pub observability: String,
    pub seconds: f64,
    /// The seconds of these in which the program itself runs, if they are the smaller part: `dotnet run`, say, takes
    /// longer to start a program than many a program runs.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub own_s: Option<f64>,
    pub peak_kb: Option<u64>,
    pub stdout_sha: String,
    pub exit: String,
}

impl Baseline {
    /// What a person can do about a command that takes most of its time before the program runs.
    pub fn slow_start(&self) -> Option<String> {
        let own = self.own_s?;
        Some(format!(
            "workload {}: the program itself runs for {own:.2} s of the command's {:.2} s. The rest is starting or building it, which no edit makes faster: \
             let `run` start the built program, and name what builds it in `[checks] build`",
            self.workload, self.seconds
        ))
    }
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct Profiled {
    pub function: String,
    pub file: String,
    pub line: u64,
    pub self_s: f64,
    pub total_s: f64,
    pub calls: u64,
    /// Share of profiled time spent in the function itself.
    pub share: f64,
    /// Share including callees.
    pub total_share: f64,
    /// The part of the command's time in which the program does not run (`Baseline::own_s`).
    #[serde(default)]
    pub outside: f64,
    pub portable: bool,
    /// Why no port can replace it, where the adapter says so.
    #[serde(default)]
    pub why: Option<String>,
    /// The part of its time that each of its callers in the project caused, where the adapter says so.
    #[serde(default)]
    pub callers: std::collections::BTreeMap<String, f64>,
    pub workload: String,
}

#[derive(Clone, Debug, Default, Serialize, Deserialize)]
pub struct Target {
    pub function: String,
    pub file: String,
    pub line: u64,
    pub share: f64,
    pub total_share: f64,
    /// The part of the command's time in which the program does not run: the shares are of the rest.
    #[serde(default)]
    pub outside: f64,
    pub calls: u64,
    /// Captured calls (visible to briefs and the lab).
    pub captured: usize,
    /// Captured calls held out for verification only.
    pub held_out: usize,
    pub distinct: usize,
    /// Calls whose arguments could not be captured for replay.
    pub unreplayable: usize,
    /// Native port eligibility (contract could be built).
    pub native: bool,
    pub native_reason: Option<String>,
    pub lowerable: bool,
    pub signature: Option<String>,
    /// For parameters without a type in the source: the type that every call
    /// of the workloads passed, or none when they passed different ones.
    #[serde(default)]
    pub types: std::collections::BTreeMap<String, Option<String>>,
    /// Functions of the project that its kernel has worked in.
    #[serde(default)]
    pub helpers: Vec<String>,
    /// The targets whose kernels leave nothing to gain here (see `choose`).
    #[serde(default)]
    pub within: Vec<String>,
    /// What the targets are ordered by.
    #[serde(default)]
    pub worth: f64,
    /// The project has a kernel for the function as it is now.
    #[serde(default)]
    pub ported: bool,
    /// What the built-in same-language recipes would change in it.
    #[serde(default)]
    pub recipe: Option<String>,
    /// No profile says how much time it takes: its shares are not known.
    #[serde(default)]
    pub unprofiled: bool,
}

impl Session {
    /// What an adapter needs to find a function: its id, and where it is as far as the scan knows.
    pub fn place(&self, function: &str) -> serde_json::Value {
        let target = self.targets.iter().find(|t| t.function == function).map(|t| (&t.file, t.line));
        let (file, line) = target
            .or_else(|| self.profile.iter().find(|p| p.function == function).map(|p| (&p.file, p.line)))
            .map_or((None, None), |(f, l)| (Some(f), (l > 0).then_some(l)));
        serde_json::json!({"function": function, "file": file, "line": line})
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Strategy {
    /// Native kernel from the exact deterministic lowering (+ lab search).
    PortLowering,
    /// Native kernel from the lab search with a model.
    PortSearch,
    /// Built-in same-language recipe.
    SameRecipe,
    /// Same-language edit by the configured model.
    SameEditor,
    /// Same-language edit by an external agent program.
    SameAgent,
    /// The user (or their agent) edits the workspace by hand.
    Manual,
}

impl Strategy {
    pub fn as_str(self) -> &'static str {
        match self {
            Strategy::PortLowering => "port:lowering",
            Strategy::PortSearch => "port:search",
            Strategy::SameRecipe => "same:recipe",
            Strategy::SameEditor => "same:editor",
            Strategy::SameAgent => "same:agent",
            Strategy::Manual => "manual",
        }
    }
    pub fn is_port(self) -> bool {
        matches!(self, Strategy::PortLowering | Strategy::PortSearch)
    }
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct Attempt {
    pub id: String,
    pub created: u64,
    pub strategy: Strategy,
    /// `module.function` ids this attempt may change.
    pub focus: Vec<String>,
    /// Files the attempt may change (the focus functions' files, plus
    /// `bfa_native/` for ports).
    pub scope: Vec<String>,
    /// Language of the change: `python`, or `asm` for a port (whose kernels
    /// are assembly; sessions from before that say `c`).
    pub language: String,
    /// prepared | draft | verified | rejected | inconclusive | applied | undone
    pub state: String,
    pub patch_sha: Option<String>,
    pub notes: Vec<String>,
    pub verifications: Vec<String>,
    pub applied: Option<Applied>,
}

impl Attempt {
    /// Does this attempt ship native kernels?
    pub fn port(&self) -> bool {
        self.language == "asm"
    }
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct Applied {
    pub at: u64,
    pub patch_sha: String,
    /// Installed path → sha256 of the bytes written (None: file deleted).
    pub installed: BTreeMap<String, Option<String>>,
    /// Paths that did not exist before apply.
    pub created: Vec<String>,
    pub built: bool,
}

/// One verification run of an attempt's patch.
#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct Evidence {
    pub id: String,
    pub attempt: String,
    pub at: u64,
    pub patch_sha: String,
    pub changed: Vec<String>,
    pub checks: Vec<Check>,
    pub planted: Option<Planted>,
    pub timings: Vec<Timing>,
    pub native: Vec<NativeEvidence>,
    pub conclusion: Conclusion,
    pub seconds: f64,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct NativeEvidence {
    pub function: String,
    pub level: Option<bfa_core::Level>,
    pub calls: Option<u64>,
    pub fallbacks: Option<u64>,
    pub kernel_speedup: Option<String>,
}

/// One captured replay case set for a function.
#[derive(Clone, Debug, Default, Serialize, Deserialize)]
pub struct Cases {
    pub function: String,
    /// Encoded argument lists (see `bfa_core::Value`).
    pub visible: Vec<Vec<serde_json::Value>>,
    pub held_out: Vec<Vec<serde_json::Value>>,
}

pub fn now() -> u64 {
    std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).map(|d| d.as_secs()).unwrap_or(0)
}
