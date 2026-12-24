//! # bfa-core
//!
//! The trusted core of BlazinglyFastAnything. Everything that decides whether
//! a candidate is *correct* or *faster* lives here, is deterministic, has no
//! I/O, and is unit tested. AI models, compilers and language adapters are
//! all treated as untrusted producers of evidence; this crate is the judge.

pub mod amdahl;
pub mod contract;
pub mod gen;
pub mod hash;
pub mod level;
pub mod rng;
pub mod stats;
pub mod types;
pub mod value;
pub mod verdict;

pub use contract::{AbiArg, AbiRegs, ArgClass, AssumptionCheck, Contract, Fact, Fixed, Num, Param, ParamDomain, Provenance};
pub use level::{level_of, Gate, GateResult, Level, Status};
pub use types::{RetTy, Scalar, Ty};
pub use value::{compare, ComparePolicy, Outcome, Value, Verdict};
pub use verdict::{conclude, Check, CheckStatus, Conclusion, Decision, Planted, Speed, Timing};
