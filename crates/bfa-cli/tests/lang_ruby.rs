//! Ruby: `bfa go --port` on examples/ruby-kernels reaches V4, the applied
//! port runs natively (and falls back when a core method it relies on is
//! redefined), and undo restores the project.

mod common;

use common::*;

#[test]
fn ruby_port_is_verified_applied_and_undone() {
    if !prerequisites() {
        return;
    }
    if !have("ruby", "-e1") {
        eprintln!("skipping: ruby is required");
        return;
    }
    let _serial = timing();
    let p = Project::new("ruby-kernels", "ruby");
    let before = tree(&p.dir);
    let expected = p.run("ruby", &["workload.rb"]);

    let scan = p.expect(&["scan"], "measured");
    let t = text(&scan);
    assert!(t.contains("Kernels.close_pairs") && t.contains("port (exact lowering)"), "{t}");

    let (ok, go, err) = p.bfa(&["go", "--port", "--focus", "Kernels.close_pairs"]);
    assert!(ok && go["outcome"] == "verified", "go --port: {}\n{}\n{err}", go["outcome"], text(&go));
    let attempt = go["attempt"].as_str().unwrap().to_string();
    assert!(go["summary"].as_str().unwrap().contains("verified at V4"), "{}", go["summary"]);

    let ctx = p.expect(&["context", "--attempt", &attempt], "ready");
    let t = text(&ctx);
    for needle in [
        "scope",
        "native build",
        "`ruby bfa_native/build.rb`",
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
    assert!(patch.contains("bfa_native/kernels.json") && patch.contains("BfaNative.install(__FILE__)"), "{patch}");
    for f in [
        "bfa_native/bfa_native.rb",
        "bfa_native/build.rb",
        "bfa_native/kernels/bfa_Kernels_s_close_pairs/kernel.s",
        "bfa_native/kernels/bfa_Kernels_s_close_pairs/glue.s",
    ] {
        assert!(patch.contains(&format!("+++ b/{f}")), "{f} missing from the patch:\n{patch}");
    }
    for c in ["kernel.c", "glue.c", "#include", "ruby.h"] {
        assert!(!patch.contains(c), "no C ships ({c}):\n{patch}");
    }
    assert_eq!(tree(&p.dir), before, "verification must not touch the project");

    p.expect(&["apply", "--attempt", &attempt], "applied");
    assert_eq!(p.run("ruby", &["workload.rb"]), expected, "installed port changed the workload's output");
    let probe = r#"require_relative "kernels"
xs = Array.new(300) { |i| i * 0.001 }
a = Kernels.close_pairs(xs, 0.0015)
st = BfaNative.status["Kernels.close_pairs"]
class Float; def -(_o) = 0.0; end
b = Kernels.close_pairs(xs, 0.0015)
puts [a, b, st["state"], BfaNative.status["Kernels.close_pairs"]["fallbacks"], $LOADED_FEATURES.grep(/json|fiddle/).size].join(" ")"#;
    // Native until a core method it relies on is redefined; then the method runs, with the new meaning.
    assert_eq!(p.run("ruby", &["-e", probe]).trim(), "299 44850 native 1 0");
    assert_eq!(p.run("ruby", &["test/kernels_test.rb"]).trim(), "ok");

    p.an_edited_function_runs_its_own_code(["kernels.rb", "def self.close_pairs", "n = 0", "n = 1000"], &expected, |own| {
        p.run_as(own, "ruby", &["workload.rb"])
    });

    p.expect(&["undo", "--attempt", &attempt], "undone");
    assert_eq!(tree(&p.dir), before, "undo must restore the project exactly");
}
