//! JavaScript: `bfa go --port` on examples/javascript-kernels reaches V4, the
//! applied port runs natively (and falls back for an argument of another type
//! or when a Math function it relies on is reassigned), BFA_DISABLE=1 keeps the
//! original, and undo restores the project.

mod common;

use common::*;

#[test]
fn javascript_port_is_verified_applied_and_undone() {
    if !prerequisites() {
        return;
    }
    if !have("node", "--version") {
        eprintln!("skipping: node (Node.js 18 or later) is required");
        return;
    }
    let _serial = timing();
    let p = Project::new("javascript-kernels", "javascript");
    let before = tree(&p.dir);
    let expected = p.run("node", &["workload.js"]);

    let scan = p.expect(&["scan"], "measured");
    let t = text(&scan);
    assert!(t.contains("kernels.closePairs") && t.contains("port (exact lowering)"), "{t}");

    let (ok, go, err) = p.bfa(&["go", "--port", "--focus", "kernels.closePairs"]);
    assert!(ok && go["outcome"] == "verified", "go --port: {}\n{}\n{err}", go["outcome"], text(&go));
    let attempt = go["attempt"].as_str().unwrap().to_string();
    assert!(go["summary"].as_str().unwrap().contains("verified at V4"), "{}", go["summary"]);

    let ctx = p.expect(&["context", "--attempt", &attempt], "ready");
    let t = text(&ctx);
    for needle in [
        "scope",
        "native build",
        "`node bfa_native/build.js`",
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
    assert!(patch.contains("bfa_native/kernels.json") && patch.contains("install(module, __filename)"), "{patch}");
    for f in [
        "bfa_native/bfa_native.js",
        "bfa_native/build.js",
        "bfa_native/kernels/bfa_kernels_closePairs/kernel.s",
        "bfa_native/kernels/bfa_kernels_closePairs/glue.s",
    ] {
        assert!(patch.contains(&format!("+++ b/{f}")), "{f} missing from the patch:\n{patch}");
    }
    for c in ["kernel.c", "glue.c", "#include", "node_api.h", "binding.gyp", "node-gyp"] {
        assert!(!patch.contains(c), "no C ships ({c}):\n{patch}");
    }
    assert_eq!(tree(&p.dir), before, "verification must not touch the project");

    p.expect(&["apply", "--attempt", &attempt], "applied");
    p.run("node", &["bfa_native/build.js"]);
    assert_eq!(p.run("node", &["workload.js"]), expected, "installed port changed the workload's output");
    let probe = r#"const K = require('./kernels');
const st = () => require('./bfa_native/bfa_native.js').status()['kernels.closePairs'];
const xs = Float64Array.from({ length: 300 }, (_, i) => i * 0.001);
const a = K.closePairs(xs, 0.0015);
const state = st().state;
const c = K.closePairs(Array.from(xs), 0.0015);
const abs = Math.abs;
Math.abs = (x) => 0;
const b = K.closePairs(xs, 0.0015);
Math.abs = abs;
console.log([a, b, c, state, st().calls, st().fallbacks].join(' '));"#;
    // Native for a Float64Array; the original for a plain Array and, with its new
    // meaning, once Math.abs is reassigned.
    assert_eq!(p.run("node", &["-e", probe]).trim(), "299 44850 299 native 3 2");
    let disabled = r#"process.env.BFA_DISABLE = '1';
const K = require('./kernels');
const st = require('./bfa_native/bfa_native.js').status();
console.log(Object.keys(st).length, K.closePairs.toString().startsWith('function closePairs('));"#;
    assert_eq!(p.run("node", &["-e", disabled]).trim(), "0 true", "BFA_DISABLE=1 keeps the original");
    assert_eq!(p.run("node", &["test/kernels.test.js"]).trim(), "ok");

    p.an_edited_function_runs_its_own_code(["kernels.js", "function closePairs(", "n = 0", "n = 1000"], &expected, |own| {
        p.run_as(own, "node", &["workload.js"])
    });

    p.expect(&["undo", "--attempt", &attempt], "undone");
    assert_eq!(tree(&p.dir), before, "undo must restore the project exactly");
}
