//! PHP: `bfa go --port` on examples/php-kernels reaches V4, the applied port
//! runs natively (and falls back to the PHP code when an argument has another
//! type or lies outside the declared domain), `BFA_DISABLE=1` runs the
//! original, and undo restores the project.

mod common;

use common::*;

#[test]
fn php_port_is_verified_applied_and_undone() {
    if !prerequisites() {
        return;
    }
    if !have("php", "-r exit(PHP_VERSION_ID >= 80200 && !PHP_ZTS && extension_loaded('ffi') ? 0 : 1);") {
        eprintln!("skipping: PHP 8.2+ (non-thread-safe, with the FFI extension) is required (`php` on the PATH)");
        return;
    }
    let _serial = timing();
    let p = Project::new("php-kernels", "php");
    let before = tree(&p.dir);
    let expected = p.run("php", &["workload.php"]);

    let scan = p.expect(&["scan"], "measured");
    let t = text(&scan);
    assert!(t.contains("close_pairs") && t.contains("port (exact lowering)"), "{t}");

    let (ok, go, err) = p.bfa(&["go", "--port", "--focus", "close_pairs"]);
    assert!(ok && go["outcome"] == "verified", "go --port: {}\n{}\n{err}", go["outcome"], text(&go));
    let attempt = go["attempt"].as_str().unwrap().to_string();
    assert!(go["summary"].as_str().unwrap().contains("verified at V4"), "{}", go["summary"]);

    let ctx = p.expect(&["context", "--attempt", &attempt], "ready");
    let t = text(&ctx);
    for needle in [
        "scope",
        "native build",
        "`php bfa_native/build.php`",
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
    assert!(
        patch.contains("bfa_native/kernels.json")
            && patch.contains("\\BfaNative::install(__FILE__);")
            && patch.contains("null !== ($__bfa = \\_bfa_close_pairs($xs, $eps))"),
        "{patch}"
    );
    for f in ["bfa_native/bfa_native.php", "bfa_native/build.php", "bfa_native/kernels/bfa_close_pairs/kernel.s", "bfa_native/kernels/bfa_close_pairs/glue.s"] {
        assert!(patch.contains(&format!("+++ b/{f}")), "{f} missing from the patch:\n{patch}");
    }
    for c in ["kernel.c", "glue.c", "#include", "php.h", "zend_API.h"] {
        assert!(!patch.contains(c), "no C ships ({c}):\n{patch}");
    }
    assert_eq!(tree(&p.dir), before, "verification must not touch the project");

    p.expect(&["apply", "--attempt", &attempt], "applied");
    p.run("php", &["bfa_native/build.php"]);
    assert_eq!(p.run("php", &["workload.php"]), expected, "installed port changed the workload's output");
    assert_eq!(p.run("env", &["BFA_DISABLE=1", "php", "workload.php"]), expected, "BFA_DISABLE=1 runs the original");
    let probe = r#"require 'kernels.php';
$xs = [];
for ($i = 0; $i < 300; $i++) { $xs[] = $i * 0.001; }
$a = close_pairs($xs, 0.0015);
$st = BfaNative::status()['close_pairs'] ?? ['state' => 'none'];
$b = close_pairs([1, 2, 3], 0.5);
$c = close_pairs([0.0, 1.0, 0.0], 2.0);
$after = BfaNative::status()['close_pairs'] ?? ['calls' => '-', 'fallbacks' => '-'];
echo implode(' ', [$a, $b, $c, $st['state'], $after['calls'], $after['fallbacks']]), "\n";"#;
    // Native for lists of floats; a list of ints (floats are declared) runs the PHP code.
    assert_eq!(p.run("php", &["-r", probe]).trim(), "299 0 3 native 3 1");
    assert_eq!(p.run("env", &["BFA_DISABLE=1", "php", "-r", probe]).trim(), "299 0 3 none - -", "BFA_DISABLE=1 leaves the function alone");
    assert_eq!(p.run("php", &["tests/kernels_test.php"]).trim(), "ok");

    p.an_edited_function_runs_its_own_code(["kernels.php", "function close_pairs(", "$c = 0", "$c = 1000"], &expected, |own| {
        p.run_as(own, "php", &["workload.php"])
    });

    p.expect(&["undo", "--attempt", &attempt], "undone");
    assert_eq!(tree(&p.dir), before, "undo must restore the project exactly");
}
