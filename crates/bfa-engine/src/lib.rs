//! # bfa-engine
//!
//! Everything around the trusted core: language adapters, the native lab
//! (codegen, memory harness, search), sessions and snapshots, patch-level
//! verification, the commands shared by the CLI and the MCP server, and
//! build-flag tuning.

pub mod adapter;
pub mod ai;
pub mod asm;
pub mod choose;
pub mod codegen;
pub mod config;
pub mod go;
pub mod harness;
pub mod isa;
pub mod lab;
pub mod mcp;
pub mod model;
pub mod ops;
pub mod port;
pub mod proc;
pub mod report;
pub mod store;
pub mod toolchain;
pub mod tune;
pub mod verify;
