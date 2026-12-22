//! Go: `bfa go --port` on examples/go-kernels reaches V4, the applied port
//! runs natively (and runs the Go code for an argument outside the declared
//! domain, or with BFA_DISABLE=1), and undo restores the project.

mod common;

use common::*;
use std::process::Command;

const PROBE: &str = r#"package main

import (
	"fmt"

	"example.com/gokernels/bfa_native"
	"example.com/gokernels/kernels"
)

func main() {
	xs := make([]float64, 300)
	for i := range xs {
		xs[i] = float64(i) * 0.001
	}
	a := kernels.ClosePairs(xs, 0.0015) // native
	b := kernels.ClosePairs(xs, -1)     // eps outside the declared domain: the Go code runs
	st := bfa_native.Status()["kernels.ClosePairs"]
	fmt.Println(a, b, st["state"], st["calls"], st["fallbacks"])
}
"#;

#[test]
fn go_port_is_verified_applied_and_undone() {
    if !prerequisites() {
        return;
    }
    if !have("go", "version") {
        eprintln!("skipping: go is required");
        return;
    }
    let _serial = timing();
    let p = Project::new("go-kernels", "go");
    let before = tree(&p.dir);
    let expected = p.run("go", &["run", "."]);

    let scan = p.expect(&["scan"], "measured");
    let t = text(&scan);
    assert!(t.contains("kernels.ClosePairs") && t.contains("port (exact lowering)"), "{t}");

    let (ok, go, err) = p.bfa(&["go", "--port", "--focus", "kernels.ClosePairs"]);
    assert!(ok && go["outcome"] == "verified", "go --port: {}\n{}\n{err}", go["outcome"], text(&go));
    let attempt = go["attempt"].as_str().unwrap().to_string();
    assert!(go["summary"].as_str().unwrap().contains("verified at V4"), "{}", go["summary"]);

    let ctx = p.expect(&["context", "--attempt", &attempt], "ready");
    let t = text(&ctx);
    for needle in [
        "scope",
        "native build",
        "`go run bfa_native/build.go`",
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
    assert!(patch.contains("bfa_native/kernels.json") && patch.contains(r#"bfa_native.Load("kernels.ClosePairs""#), "{patch}");
    for f in [
        "bfa_native/bfa_native.go",
        "bfa_native/build.go",
        "bfa_native/call_amd64.s",
        "bfa_native/call_arm64.s",
        "bfa_native/kernels/bfa_kernels_ClosePairs/kernel.s",
        "bfa_native/kernels/bfa_kernels_ClosePairs/glue.s",
    ] {
        assert!(patch.contains(&format!("+++ b/{f}")), "{f} missing from the patch:\n{patch}");
    }
    for c in ["kernel.c", "glue.c", "import \"C\"", "#include <"] {
        assert!(!patch.contains(c), "no C and no cgo ship ({c}):\n{patch}");
    }
    assert_eq!(tree(&p.dir), before, "verification must not touch the project");

    p.expect(&["apply", "--attempt", &attempt], "applied");
    assert_eq!(p.run("go", &["run", "."]), expected, "installed port changed the workload's output");
    assert!(p.run("go", &["test", "./..."]).contains("ok"));

    // Native, then the Go code for an eps outside [kernel.domain.eps]; with
    // BFA_DISABLE=1 the Go code for both.
    let probe_dir = p.dir.join("zz_probe");
    std::fs::create_dir_all(&probe_dir).unwrap();
    std::fs::write(probe_dir.join("main.go"), PROBE).unwrap();
    let run_probe = |disable: bool| {
        let mut c = Command::new("go");
        c.args(["run", "./zz_probe"]).current_dir(&p.dir);
        if disable {
            c.env("BFA_DISABLE", "1");
        }
        let out = c.output().unwrap();
        assert!(out.status.success(), "probe: {}", String::from_utf8_lossy(&out.stderr));
        String::from_utf8_lossy(&out.stdout).trim().to_string()
    };
    let native = run_probe(false);
    let disabled = run_probe(true);
    std::fs::remove_dir_all(&probe_dir).unwrap();
    assert_eq!(native, "299 0 native 2 1");
    assert_eq!(disabled, "299 0 disabled (BFA_DISABLE=1) <nil> <nil>");

    p.an_edited_function_runs_its_own_code(["kernels/kernels.go", "func ClosePairs(", "n := 0", "n := 1000"], &expected, |own| {
        p.run_as(own, "go", &["run", "."])
    });

    p.expect(&["undo", "--attempt", &attempt], "undone");
    assert_eq!(tree(&p.dir), before, "undo must restore the project exactly");
}
