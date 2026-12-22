//! R: `bfa go --port` on examples/r-kernels reaches V4, the applied port
//! runs natively (and runs the original when an argument has another type
//! or a base function it relies on is masked), and undo restores the
//! project.

mod common;

use common::*;

#[test]
fn r_port_is_verified_applied_and_undone() {
    if !prerequisites() {
        return;
    }
    if !have("Rscript", "--version") {
        return skip("R is required (`Rscript` on the PATH)");
    }
    let _serial = timing();
    let p = Project::new("r-kernels", "r");
    let before = tree(&p.dir);
    let expected = p.run("Rscript", &["workload.R"]);

    let scan = p.expect(&["scan"], "measured");
    let t = text(&scan);
    assert!(t.contains("close_pairs") && t.contains("port (exact lowering)"), "{t}");

    let (ok, go, err) = p.bfa(&["go", "--port", "--focus", "kernels.close_pairs"]);
    assert!(ok && go["outcome"] == "verified", "go --port: {}\n{}\n{err}", go["outcome"], text(&go));
    let attempt = go["attempt"].as_str().unwrap().to_string();
    assert!(go["summary"].as_str().unwrap().contains("verified at V4"), "{}", go["summary"]);

    let ctx = p.expect(&["context", "--attempt", &attempt], "ready");
    let t = text(&ctx);
    for needle in [
        "scope",
        "native build",
        "`Rscript bfa_native/build.R`",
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
    assert!(patch.contains("bfa_native/kernels.json") && patch.contains("rt$install(\"kernels.R\", parent.env(environment()))"), "{patch}");
    for f in [
        "bfa_native/bfa_native.R",
        "bfa_native/build.R",
        "bfa_native/kernels/bfa_kernels_close_pairs/kernel.s",
        "bfa_native/kernels/bfa_kernels_close_pairs/glue.s",
    ] {
        assert!(patch.contains(&format!("+++ b/{f}")), "{f} missing from the patch:\n{patch}");
    }
    for c in ["kernel.c", "glue.c", "#include", "Rinternals.h"] {
        assert!(!patch.contains(c), "no C ships ({c}):\n{patch}");
    }
    assert_eq!(tree(&p.dir), before, "verification must not touch the project");

    p.expect(&["apply", "--attempt", &attempt], "applied");
    p.run("Rscript", &["bfa_native/build.R"]);
    assert_eq!(p.run("Rscript", &["workload.R"]), expected, "installed port changed the workload's output");
    assert_eq!(p.run("env", &["BFA_DISABLE=1", "Rscript", "workload.R"]), expected, "BFA_DISABLE=1 runs the original");
    let probe = r#"source("kernels.R")
rt <- getOption("bfa.native")
xs <- (0:299) * 0.001
a <- close_pairs(xs, 0.0015)
st <- if (is.environment(rt)) rt$status_of()[["kernels.close_pairs"]]$state else "none"
c <- tryCatch(close_pairs(1:3, 0.5), error = function(e) "error")
abs <- function(x) 0
b <- close_pairs(xs, 0.0015)
after <- if (is.environment(rt)) rt$status_of()[["kernels.close_pairs"]] else list(calls = "-", fallbacks = "-")
cat(a, b, c, st, after$calls, after$fallbacks, is.environment(rt) && !is.null(rt$original("kernels.close_pairs")), sep = "\t")
cat("\n")"#;
    // Native until an argument has another type (integers, where doubles are declared) or a base
    // function it relies on is masked; then the original runs, with the new meaning (the byte
    // compiler, off here, would inline base `abs` in the original too).
    // (A file: `Rscript -e` of older versions on macOS changes the backslashes in its argument.)
    let file = p.root.join("probe.R");
    std::fs::write(&file, probe).unwrap();
    let probe = file.to_str().unwrap();
    assert_eq!(p.run("env", &["R_ENABLE_JIT=0", "Rscript", probe]).trim(), "299\t44850\terror\tnative\t3\t2\tTRUE");
    let off = p.run("env", &["BFA_DISABLE=1", "R_ENABLE_JIT=0", "Rscript", probe]);
    assert_eq!(off.trim(), "299\t44850\terror\tnone\t-\t-\tFALSE", "BFA_DISABLE=1 leaves the function alone");
    assert_eq!(p.run("Rscript", &["test/test_kernels.R"]).trim(), "ok");

    p.an_edited_function_runs_its_own_code(["kernels.R", "close_pairs <- function", "count <- 0L", "count <- 1000L"], &expected, |own| {
        p.run_as(own, "Rscript", &["workload.R"])
    });

    p.expect(&["undo", "--attempt", &attempt], "undone");
    assert_eq!(tree(&p.dir), before, "undo must restore the project exactly");
}
