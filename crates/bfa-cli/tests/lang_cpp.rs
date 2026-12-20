//! C++: `bfa go --port` on examples/cpp-kernels reaches V4, the applied port
//! (assembly included into kernels.cpp through a generated header) runs
//! natively on a std::vector, falls back to the original C++ outside the
//! kernel's domain, is switched off by BFA_DISABLE=1, and undo restores the
//! project.

mod common;

use common::*;
use std::collections::BTreeMap;
use std::path::Path;
use std::process::Command;

/// The project's files without build output (`make` writes `_build/`, the
/// port build `bfa_native/_build/`).
fn sources(dir: &Path) -> BTreeMap<String, Vec<u8>> {
    tree(dir).into_iter().filter(|(k, _)| !k.split(|c| c == '/' || c == '\\').any(|part| part == "_build")).collect()
}

fn run_env(dir: &Path, cmd: &str, args: &[&str], env: &[(&str, &str)]) -> String {
    let out = Command::new(cmd).args(args).current_dir(dir).envs(env.iter().copied()).output().unwrap();
    assert!(out.status.success(), "{cmd} {args:?}: {}", String::from_utf8_lossy(&out.stderr));
    String::from_utf8_lossy(&out.stdout).to_string()
}

/// The C++ compiler the example is built with. On macOS, Apple clang already
/// vectorizes the example's loops at -O2, leaving no gain to verify, so the
/// test uses Homebrew GCC there (as the CI step does) and skips without it.
fn compiler() -> Option<String> {
    if cfg!(target_os = "macos") {
        return ["15", "14", "13", "12"].iter().map(|v| format!("g++-{v}")).find(|g| have(g, "--version"));
    }
    have("g++", "--version").then(|| "g++".to_string())
}

const PROBE: &str = r#"#include <cstdio>
#include <vector>
#include "kernels.hpp"
extern "C" void bfa_stats_bfa_kernels_kern_close_pairs(long long out[3]);
int main() {
    std::vector<double> xs(300);
    long long st[3];
    for (int i = 0; i < 300; i++) xs[i] = i * 0.001;
    std::size_t a = kern::close_pairs(xs, 0.0015);  // in the domain: the native kernel
    std::size_t b = kern::close_pairs(xs, -1.0);    // eps < 0 is outside it: the original C++
    bfa_stats_bfa_kernels_kern_close_pairs(st);
    std::printf("%zu %zu calls=%lld fallbacks=%lld state=%lld\n", a, b, st[0], st[1], st[2]);
    return 0;
}
"#;

#[test]
fn cpp_port_is_verified_applied_and_undone() {
    if !prerequisites() {
        return;
    }
    for (tool, arg) in [("clang", "--version"), ("make", "--version")] {
        if !have(tool, arg) {
            eprintln!("skipping: {tool} is required (clang parses the C++, make builds it)");
            return;
        }
    }
    let Some(cc) = compiler() else {
        eprintln!("skipping: a C++20 compiler is required (on macOS, Homebrew GCC: g++-12 to g++-15)");
        return;
    };
    // The example's Makefile leaves CXX to make: bfa and make both take it from the environment.
    std::env::set_var("CXX", &cc);
    let _serial = timing();
    let p = Project::new("cpp-kernels", "cpp");
    let before = sources(&p.dir);
    let expected = p.run("make", &["-s", "run"]);
    assert!(expected.starts_with("checksum "), "{expected}");

    let scan = p.expect(&["scan"], "measured");
    let t = text(&scan);
    assert!(t.contains("kernels.kern.close_pairs") && t.contains("port (exact lowering)"), "{t}");

    let (ok, go, err) = p.bfa(&["go", "--port", "--focus", "kernels.kern.close_pairs"]);
    assert!(ok && go["outcome"] == "verified", "go --port: {}\n{}\n{err}", go["outcome"], text(&go));
    let attempt = go["attempt"].as_str().unwrap().to_string();
    assert!(go["summary"].as_str().unwrap().contains("verified at V4"), "{}", go["summary"]);

    let ctx = p.expect(&["context", "--attempt", &attempt], "ready");
    let t = text(&ctx);
    for needle in [
        "scope",
        "native build",
        "`python3 bfa_native/build.py`",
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
    assert!(patch.contains("bfa_native/kernels.json") && patch.contains("--- bfa:native"), "{patch}");
    assert!(patch.contains("__has_include(\"bfa_native/_build/kernels_cpp.h\")"), "{patch}");
    for f in ["bfa_native/build.py", "bfa_native/kernels/bfa_kernels_kern_close_pairs/kernel.s", "bfa_native/kernels/bfa_kernels_kern_close_pairs/glue.s"] {
        assert!(patch.contains(&format!("+++ b/{f}")), "{f} missing from the patch:\n{patch}");
    }
    // The only C++ the port touches is the hook in kernels.cpp: kernels and glue ship as assembly.
    for line in patch.lines().filter(|l| l.starts_with("+++ b/")) {
        let f = &line[6..];
        let ok = f == "kernels.cpp" || (f.starts_with("bfa_native/") && [".s", ".json", ".py", ".gitignore"].iter().any(|e| f.ends_with(e)));
        assert!(ok, "unexpected file in the port: {f}\n{patch}");
    }
    assert_eq!(sources(&p.dir), before, "verification must not touch the project");

    p.expect(&["apply", "--attempt", &attempt], "applied");
    p.run("python3", &["bfa_native/build.py"]);
    assert_eq!(p.run("make", &["-s", "run"]), expected, "installed port changed the workload's output");
    assert_eq!(p.run("make", &["-s", "test"]).trim(), "ok");

    // The native kernel runs in the domain; outside it (eps < 0) the original C++ does.
    let probe_c = p.root.join("probe.cpp");
    let probe = p.root.join("probe");
    std::fs::write(&probe_c, PROBE).unwrap();
    let dir = p.dir.display().to_string();
    p.run(&cc, &["-O2", "-std=c++20", "-I", &dir, "-o", &probe.display().to_string(), &probe_c.display().to_string(), "kernels.cpp"]);
    let exe = probe.display().to_string();
    assert_eq!(p.run(&exe, &[]).trim(), "299 0 calls=2 fallbacks=1 state=1");
    // BFA_DISABLE=1 runs the original for every call.
    assert_eq!(run_env(&p.dir, &exe, &[], &[("BFA_DISABLE", "1")]).trim(), "299 0 calls=0 fallbacks=0 state=2");
    assert_eq!(run_env(&p.dir, "make", &["-s", "run"], &[("BFA_DISABLE", "1")]), expected);

    p.expect(&["undo", "--attempt", &attempt], "undone");
    assert_eq!(sources(&p.dir), before, "undo must restore the project exactly");
}
