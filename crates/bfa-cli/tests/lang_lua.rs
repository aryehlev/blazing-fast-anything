//! Lua: `bfa go --port` on examples/lua-kernels reaches V4, the applied port
//! runs natively (and falls back when a library function it relies on is
//! replaced, or an argument has another subtype), and undo restores the
//! project.

mod common;

use common::*;

#[test]
fn lua_port_is_verified_applied_and_undone() {
    if !prerequisites() {
        return;
    }
    if !have("lua", "-eassert(_VERSION == 'Lua 5.4')") {
        eprintln!("skipping: Lua 5.4 is required (`lua` on the PATH)");
        return;
    }
    let _serial = timing();
    let p = Project::new("lua-kernels", "lua");
    let before = tree(&p.dir);
    let expected = p.run("lua", &["workload.lua"]);

    let scan = p.expect(&["scan"], "measured");
    let t = text(&scan);
    assert!(t.contains("kernels.close_pairs") && t.contains("port (exact lowering)"), "{t}");

    let (ok, go, err) = p.bfa(&["go", "--port", "--focus", "kernels.close_pairs"]);
    assert!(ok && go["outcome"] == "verified", "go --port: {}\n{}\n{err}", go["outcome"], text(&go));
    let attempt = go["attempt"].as_str().unwrap().to_string();
    assert!(go["summary"].as_str().unwrap().contains("verified at V4"), "{}", go["summary"]);

    let ctx = p.expect(&["context", "--attempt", &attempt], "ready");
    let t = text(&ctx);
    for needle in [
        "scope",
        "native build",
        "`lua bfa_native/build.lua`",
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
    assert!(patch.contains("bfa_native/kernels.json") && patch.contains("bfa.install(\"kernels.lua\", M, _ENV)"), "{patch}");
    for f in [
        "bfa_native/init.lua",
        "bfa_native/build.lua",
        "bfa_native/kernels/bfa_kernels_close_pairs/kernel.s",
        "bfa_native/kernels/bfa_kernels_close_pairs/glue.s",
    ] {
        assert!(patch.contains(&format!("+++ b/{f}")), "{f} missing from the patch:\n{patch}");
    }
    for c in ["kernel.c", "glue.c", "#include", "lua.h", "lauxlib.h"] {
        assert!(!patch.contains(c), "no C ships ({c}):\n{patch}");
    }
    assert_eq!(tree(&p.dir), before, "verification must not touch the project");

    p.expect(&["apply", "--attempt", &attempt], "applied");
    assert_eq!(p.run("lua", &["workload.lua"]), expected, "installed port changed the workload's output");
    assert_eq!(p.run("env", &["BFA_DISABLE=1", "lua", "workload.lua"]), expected, "BFA_DISABLE=1 runs the original");
    let probe = r#"package.path = "./?.lua;" .. package.path
local K = require("kernels")
local xs = {}
for i = 1, 300 do xs[i] = (i - 1) * 0.001 end
local a = K.close_pairs(xs, 0.0015)
local st = require("bfa_native").status()["kernels.close_pairs"]
local c = K.close_pairs({1, 2, 3}, 0.5)
math.abs = function(_) return 0.0 end
local b = K.close_pairs(xs, 0.0015)
local after = require("bfa_native").status()["kernels.close_pairs"]
print(a, b, c, st.state, after.calls, after.fallbacks, debug.getinfo(K.close_pairs, "S").what)"#;
    // Native until an argument has another subtype (integers, where floats are declared) or a
    // library function it relies on is replaced; then the original runs, with the new meaning.
    assert_eq!(p.run("lua", &["-e", probe]).trim(), "299\t44850\t0\tnative\t3\t2\tC");
    let off = p.run("env", &["BFA_DISABLE=1", "lua", "-e", probe.replace("st.state", "st").replace("after.calls, after.fallbacks", "after").as_str()]);
    assert_eq!(off.trim(), "299\t44850\t0\tnil\tnil\tLua", "BFA_DISABLE=1 leaves the function alone");
    assert_eq!(p.run("lua", &["test/kernels_test.lua"]).trim(), "ok");

    p.an_edited_function_runs_its_own_code(["kernels.lua", "function M.close_pairs", "n = 0", "n = 1000"], &expected, |own| {
        p.run_as(own, "lua", &["workload.lua"])
    });

    p.expect(&["undo", "--attempt", &attempt], "undone");
    assert_eq!(tree(&p.dir), before, "undo must restore the project exactly");
}
