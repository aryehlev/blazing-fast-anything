//! BFA engine: everything outside the trusted core.
//!
//! Adapters, compilers, AI providers and candidates are untrusted producers
//! of evidence; `bfa-core` decides what the evidence proves.

pub mod adapter;
pub mod ai;
pub mod codegen;
pub mod config;
pub mod engine;
pub mod harness;
pub mod proc;
pub mod report;
pub mod toolchain;
pub mod tune;
