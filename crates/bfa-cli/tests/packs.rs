//! The language packs by themselves (adapters/tests/test_packs.py): what a
//! ported project prints after edits of its functions, constants, macros and
//! types, and after porting again, against the same project without a port. A
//! language whose tools are missing here is skipped.

mod common;

use common::*;
use std::process::Command;

fn pack(lang: &str) {
    if !prerequisites() {
        return;
    }
    let script = repo().join("adapters/tests/test_packs.py");
    let out = Command::new("python3").arg(script).arg(lang).env("PYTHONDONTWRITEBYTECODE", "1").output().unwrap();
    let said = String::from_utf8_lossy(&out.stdout);
    eprint!("{said}");
    assert!(out.status.success(), "{said}{}", String::from_utf8_lossy(&out.stderr));
}

macro_rules! packs {
    ($($name:ident)*) => { $(#[test] fn $name() { pack(stringify!($name)); })* };
}

packs! { python ruby javascript lua php r go java csharp c cpp rust }
