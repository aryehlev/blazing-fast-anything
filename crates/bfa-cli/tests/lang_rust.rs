//! Rust: `bfa go --port` on examples/rust-kernels reaches V4; the applied
//! port (kernel and glue assembled into the crate by `global_asm!`) runs
//! natively, falls back outside the declared domain and runs only the Rust
//! code with BFA_DISABLE=1; undo restores the project.

mod common;

use common::*;
use std::path::Path;
use std::process::Command;

/// `cargo ARGS` in the project, building into `target` (outside the
/// project, whose tree the test compares); returns stdout.
fn cargo(p: &Project, target: &Path, args: &[&str], env: &[(&str, &str)]) -> String {
    let out = Command::new("cargo").args(args).current_dir(&p.dir).env("CARGO_TARGET_DIR", target).envs(env.iter().copied()).output().unwrap();
    assert!(out.status.success(), "cargo {args:?}: {}", String::from_utf8_lossy(&out.stderr));
    String::from_utf8_lossy(&out.stdout).to_string()
}

/// On AArch64, LLVM compiles the example's pair loop to the two-lane loop the
/// kernel has (fabd, fcmgt, sub), so the lab can honestly find nothing faster
/// than the Rust code; bfa must then install nothing. True when `go` is that
/// outcome on such a CPU, false when the test should go on as usual.
fn as_fast_as_it_gets(go: &serde_json::Value) -> bool {
    let t = text(go);
    let same = cfg!(target_arch = "aarch64")
        && go["outcome"] == "needs-input"
        && go.get("attempt").is_none_or(serde_json::Value::is_null)
        && t.contains("no correct candidate was measurably faster than the original");
    if same {
        eprintln!("on this CPU rustc's code is as fast as the native kernel; nothing was installed:\n{t}");
    }
    same
}

const PROBE: &str = r#"use rust_kernels::kernels;

fn main() {
    let xs: Vec<f64> = (0..300).map(|i| i as f64 * 0.001).collect();
    let inside = kernels::close_pairs(&xs, 0.0015);
    let outside = kernels::close_pairs(&xs, -1.0); // eps outside the declared domain: the Rust code runs
    for (f, state, calls, fallbacks) in kernels::bfa_native::status() {
        if f == "kernels.close_pairs" {
            println!("{} {} {} {} {}", inside, outside, state, calls, fallbacks);
        }
    }
}
"#;

#[test]
fn rust_port_is_verified_applied_and_undone() {
    if !prerequisites() {
        return;
    }
    if !have("cargo", "--version") || !have("rustc", "--version") {
        eprintln!("skipping: cargo and rustc are required");
        return;
    }
    let _serial = timing();
    // A shared target directory would let the original's and the trial's builds overwrite each other.
    std::env::remove_var("CARGO_TARGET_DIR");
    let p = Project::new("rust-kernels", "rust");
    let target = p.root.join("cargo-target");
    let before = tree(&p.dir);
    let expected = cargo(&p, &target, &["run", "--release", "--quiet"], &[]);
    assert!(expected.starts_with("checksum "), "{expected}");

    let scan = p.expect(&["scan"], "measured");
    let t = text(&scan);
    assert!(t.contains("kernels.close_pairs") && t.contains("port (exact lowering)"), "{t}");

    let (ok, go, err) = p.bfa(&["go", "--port", "--focus", "kernels.close_pairs"]);
    if as_fast_as_it_gets(&go) {
        assert_eq!(tree(&p.dir), before, "a run that found nothing faster changed the project");
        return;
    }
    assert!(ok && go["outcome"] == "verified", "go --port: {}\n{}\n{err}", go["outcome"], text(&go));
    let attempt = go["attempt"].as_str().unwrap().to_string();
    assert!(go["summary"].as_str().unwrap().contains("verified at V4"), "{}", go["summary"]);

    let ctx = p.expect(&["context", "--attempt", &attempt], "ready");
    let t = text(&ctx);
    for needle in [
        "scope",
        "native build",
        "`cargo build --release`",
        "generated files",
        "Guard-page harness",
        "Vector lanes & tails",
        "tests",
        "replay",
        "planted bugs",
        "workload",
    ] {
        assert!(t.contains(needle), "context lacks {needle:?}:\n{t}");
    }
    assert!(t.contains("native kernel handled"), "the trial's replay ran the native kernel:\n{t}");

    let diff = p.expect(&["diff", "--attempt", &attempt], "ready");
    let patch = text(&diff);
    for s in ["+++ b/bfa_native/kernels.json", "+++ b/bfa_native/bfa_native.rs", "global_asm!(include_str!(", "pub mod bfa_native;"] {
        assert!(patch.contains(s), "{s} missing from the patch:\n{patch}");
    }
    for f in ["kernel.s", "glue.s"] {
        let ok = patch.lines().any(|l| l.starts_with("+++ b/bfa_native/kernels/bfa_kernels__close_pairs_") && l.ends_with(f));
        assert!(ok, "{f} missing from the patch:\n{patch}");
    }
    for c in ["kernel.c", "glue.c", "#include", "build.rs", "extern crate"] {
        assert!(!patch.contains(c), "no C or build script ships ({c}):\n{patch}");
    }
    assert_eq!(tree(&p.dir), before, "verification must not touch the project");

    // `bfa apply` runs `cargo build --release` in the project: build outside it.
    let out = p.command().env("CARGO_TARGET_DIR", &target).args(["--json", "apply", "--attempt", &attempt]).output().unwrap();
    let v: serde_json::Value = serde_json::from_slice(&out.stdout).unwrap();
    assert!(v["outcome"] == "applied", "apply: {}\n{}", text(&v), String::from_utf8_lossy(&out.stderr));
    assert_eq!(cargo(&p, &target, &["run", "--release", "--quiet"], &[]), expected, "the installed port changed the workload's output");

    // Native inside the domain, the Rust code outside it; only the Rust code with BFA_DISABLE=1.
    let examples = p.dir.join("examples");
    std::fs::create_dir_all(&examples).unwrap();
    std::fs::write(examples.join("bfa_probe.rs"), PROBE).unwrap();
    let probe = |env: &[(&str, &str)]| cargo(&p, &target, &["run", "--release", "--quiet", "--example", "bfa_probe"], env);
    assert_eq!(probe(&[]).trim(), "299 0 native 2 1");
    assert_eq!(probe(&[("BFA_DISABLE", "1")]).trim(), "299 0 disabled (BFA_DISABLE=1) 0 0");
    std::fs::remove_dir_all(&examples).unwrap();
    cargo(&p, &target, &["test", "--quiet"], &[]);

    p.an_edited_function_runs_its_own_code(["src/kernels.rs", "pub fn close_pairs(", "n = 0", "n = 1000"], &expected, |own| {
        cargo(&p, &target, &["run", "--release", "--quiet"], if own { &[("BFA_DISABLE", "1")] } else { &[] })
    });

    p.expect(&["undo", "--attempt", &attempt], "undone");
    assert_eq!(tree(&p.dir), before, "undo must restore the project exactly");
}
