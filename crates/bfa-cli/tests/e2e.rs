//! End-to-end tests of the `bfa` binary on private copies of the examples.
//!
//! Each test has its own project copy and its own BFA_HOME, so they run in
//! parallel and never touch ~/.bfa. They need python3 and an assembler driver
//! (clang or cc: kernels and glue are assembly, so nothing is compiled), and
//! are skipped without them.

mod common;

use common::*;
use serde_json::{json, Value as J};
use std::io::{BufRead, BufReader, Write};
use std::path::{Path, PathBuf};
use std::process::Stdio;

#[test]
fn native_port_is_verified_applied_and_undone() {
    if !prerequisites() {
        return;
    }
    let _serial = timing();
    let p = Project::new("python-kernels", "port");
    let before = tree(&p.dir);
    let expected = p.python(&["workload.py"]);

    let scan = p.expect(&["scan"], "measured");
    assert!(text(&scan).contains("kernels.close_pairs"), "{}", text(&scan));

    let (ok, go, err) = p.bfa(&["go", "--port"]);
    assert!(ok && go["outcome"] == "verified", "go --port: {}\n{}\n{err}", go["outcome"], text(&go));
    let attempt = go["attempt"].as_str().unwrap().to_string();
    assert!(go["summary"].as_str().unwrap().contains("verified at V4"), "{}", go["summary"]);
    // The search edits the lowered kernel at the assembly level too.
    assert!(err.contains("+asm:") && err.contains("assembly edits:"), "no assembly-level search in the log:\n{err}");
    // Where kernels may use AVX2, its four-lane lowering is a candidate too.
    let avx2 = std::env::consts::ARCH == "x86_64" && bfa_engine::toolchain::host_features().iter().any(|f| f == "avx2");
    if avx2 {
        assert!(err.contains("lowering:avx2"), "no AVX2 lowering in the search:\n{err}");
    }

    // The evidence names every layer that ran.
    let ctx = p.expect(&["context", "--attempt", &attempt], "ready");
    let t = text(&ctx);
    for needle in [
        "scope",
        "native build",
        "generated files",
        "Guard-page harness",
        "Vector lanes & tails",
        "every sequence length 0–33",
        "tests",
        "replay",
        "planted bugs",
        "workload",
    ] {
        assert!(t.contains(needle), "context lacks {needle:?}:\n{t}");
    }

    let diff = p.expect(&["diff", "--attempt", &attempt], "ready");
    assert_eq!(diff["data"]["draftChanged"], false);
    let patch = text(&diff);
    assert!(patch.contains("bfa_native/kernels.json") && patch.contains(".bfa_native\").install("), "{patch}");
    // The kernel ships as the verified assembly, and nothing else.
    assert!(patch.contains("+++ b/bfa_native/kernels/bfa_kernels_close_pairs/kernel.s"), "{patch}");
    assert!(patch.contains("+++ b/bfa_native/kernels/bfa_kernels_close_pairs/glue.s"), "the glue is assembly too:\n{patch}");
    for c in ["kernel.c", "kernel.ll", "glue.c", "bfa_kernel.h", "#include"] {
        assert!(!patch.contains(c), "no C ships ({c}):\n{patch}");
    }
    let sym = if std::env::consts::OS == "macos" { "+_bfa_kernels_close_pairs:" } else { "+bfa_kernels_close_pairs:" };
    assert!(patch.contains(sym), "kernel.s defines the kernel symbol:\n{patch}");

    // Nothing in the project changes until apply.
    assert_eq!(tree(&p.dir), before, "verification must not touch the project");

    p.expect(&["apply", "--attempt", &attempt], "applied");
    assert_eq!(p.python(&["workload.py"]), expected, "installed port changed the workload's output");
    let status = p.python(&["-c", "import kernels, bfa_native, json; print(json.dumps(bfa_native.status()))"]);
    let status: J = serde_json::from_str(status.trim()).unwrap();
    assert_eq!(status["kernels.close_pairs"]["state"], "native", "{status}");
    // Importing a port parses no JSON, starts no process and loads no FFI.
    let heavy = p.python(&["-c", "import sys, kernels; print([m for m in ('json', 're', 'subprocess', 'ctypes', 'importlib.util') if m in sys.modules])"]);
    assert_eq!(heavy.trim(), "[]", "the port runtime imported more than it needs");
    let manifest: J = serde_json::from_str(&std::fs::read_to_string(p.dir.join("bfa_native/kernels.json")).unwrap()).unwrap();
    let k = &manifest["kernels"][0];
    assert_eq!(k["source"], "kernel.s", "{k}");
    assert!(k.get("origin").is_none(), "{k}");
    assert_eq!(k["target"]["arch"], std::env::consts::ARCH, "{k}");
    assert!(k["provenance"].as_str().unwrap().starts_with("Written by BFA's lowering of the Python function, straight to"), "{k}");
    // An AVX2 kernel ships only where it was clearly faster, and says what it needs.
    let features: Vec<&str> = k["target"]["features"].as_array().unwrap().iter().map(|f| f.as_str().unwrap()).collect();
    assert!(features.is_empty() || features == ["avx", "avx2"], "{k}");
    assert_eq!(features.contains(&"avx2"), k["provenance"].as_str().unwrap().contains("AVX2"), "{k}");
    assert!(k.get("flags").is_none() && k.get("cflags").is_none(), "nothing is compiled, so there are no flags: {k}");
    assert_eq!(manifest["version"], bfa_engine::port::VERSION, "{manifest}");
    // A CPU without a required extension keeps the original Python.
    let check = format!(
        "import kernels, bfa_native, json; t = json.loads({:?}); print(json.dumps([bfa_native._missing(t), bfa_native._missing(dict(t, features=t['features'] + ['bfa_no_such_isa'])), bfa_native._missing(dict(t, arch='riscv64'))]))",
        k["target"].to_string()
    );
    let missing: J = serde_json::from_str(p.python(&["-c", &check]).trim()).unwrap();
    assert_eq!(missing[0], json!([]), "this machine runs the kernel it verified: {missing}");
    assert_eq!(missing[1], json!(["bfa_no_such_isa"]), "{missing}");
    assert!(missing[2][0].as_str().unwrap().starts_with("riscv64/"), "{missing}");

    p.an_edited_function_runs_its_own_code(["kernels.py", "def close_pairs(", "n = 0", "n = 1000"], &expected, |own| {
        p.run_as(own, "python3", &["workload.py"])
    });

    // A second apply would overwrite installed files; it is refused.
    let (ok, again, _) = p.bfa(&["apply", "--attempt", &attempt]);
    assert!(!ok, "second apply should fail: {again}");

    p.expect(&["undo", "--attempt", &attempt], "undone");
    assert_eq!(tree(&p.dir), before, "undo must restore the project exactly");
}

#[test]
fn same_language_recipe_is_verified() {
    if !prerequisites() {
        return;
    }
    let _serial = timing();
    let p = Project::new("python-dedupe", "recipe");
    p.expect(&["scan"], "measured");
    let go = p.expect(&["go", "--same", "--focus", "catalog.unique_tags"], "verified");
    let attempt = go["attempt"].as_str().unwrap();
    let diff = p.expect(&["diff", "--attempt", attempt], "ready");
    assert!(text(&diff).contains("known = t in out_set or t in out_rest"), "{}", text(&diff));
    let ctx = p.expect(&["context", "--attempt", attempt], "ready");
    assert!(text(&ctx).contains("3/3"), "planted bugs should all be caught:\n{}", text(&ctx));
}

#[test]
fn agent_gets_feedback_and_its_second_edit_is_verified() {
    if !prerequisites() {
        return;
    }
    let _serial = timing();
    let p = Project::new("python-dedupe", "agent");
    let state = p.root.join("agent-state");
    let agent = format!("python3 {} {}", repo().join("crates/bfa-cli/tests/mock_agent.py").display(), state.display());
    p.expect(&["scan"], "measured");
    let go = p.expect(&["go", "--same", "--no-recipes", "--focus", "catalog.unique_tags", "--agent", &agent, "--rounds", "2"], "verified");

    let rounds = attempt_ids(&go);
    assert_eq!(rounds.len(), 2, "two verifications of one attempt: {rounds:?}");
    assert_eq!(rounds[0].1, "rejected", "dict.fromkeys breaks unhashable tags");
    assert_eq!(rounds[1].1, "verified");
    assert_eq!(rounds[0].0, rounds[1].0, "both rounds belong to the same attempt");

    let first = std::fs::read_to_string(state.join("brief-1.md")).unwrap();
    let second = std::fs::read_to_string(state.join("brief-2.md")).unwrap();
    assert!(first.contains("catalog.unique_tags") && !first.contains("Feedback"), "{first}");
    assert!(second.contains("Feedback from the last verification") && second.contains("tests"), "{second}");
}

/// A hand-written x86-64 kernel with an off-by-one: the inner loop runs to
/// `j <= len`, so it reads one element past the end of `xs`.
const OOB_KERNEL: &str = r#"# close_pairs, by hand: rdi = xs, rsi = len, xmm0 = eps, rdx = out
	.text
	.globl	bfa_kernels_close_pairs
	.type	bfa_kernels_close_pairs,@function
bfa_kernels_close_pairs:
	xorl	%eax, %eax
	xorl	%ecx, %ecx
.Louter:
	cmpq	%rsi, %rcx
	jae	.Ldone
	vmovsd	(%rdi,%rcx,8), %xmm1
	leaq	1(%rcx), %r8
.Linner:
	cmpq	%rsi, %r8
	ja	.Lnext                      # BUG: should be jae
	vsubsd	(%rdi,%r8,8), %xmm1, %xmm2
	vandpd	.Lmask(%rip), %xmm2, %xmm2
	vucomisd	%xmm2, %xmm0
	jbe	.Lskip
	incq	%rax
.Lskip:
	incq	%r8
	jmp	.Linner
.Lnext:
	incq	%rcx
	jmp	.Louter
.Ldone:
	movq	%rax, (%rdx)
	xorl	%eax, %eax
	ret
	.size	bfa_kernels_close_pairs, .-bfa_kernels_close_pairs
	.section	.rodata.cst16,"aM",@progbits,16
	.p2align	4
.Lmask:
	.quad	0x7fffffffffffffff
	.quad	0x7fffffffffffffff
	.section	.note.GNU-stack,"",@progbits
"#;

#[test]
fn out_of_bounds_kernel_is_rejected_and_cannot_be_applied() {
    if !prerequisites() {
        return;
    }
    let avx = bfa_engine::toolchain::host_features().iter().any(|f| f == "avx");
    if (std::env::consts::ARCH, std::env::consts::OS) != ("x86_64", "linux") || !avx {
        eprintln!("skipped: the hand-written kernel is x86-64 Linux assembly with AVX");
        return;
    }
    let _serial = timing();
    let p = Project::new("python-kernels", "oob");
    p.expect(&["scan"], "measured");
    let prep = p.expect(&["prepare", "--port", "--focus", "kernels.close_pairs"], "needs-edit");
    let ws = PathBuf::from(prep["data"]["workspace"].as_str().unwrap());
    let kdir = ws.join("bfa_native/kernels/bfa_kernels_close_pairs");
    let kernel = kdir.join("kernel.s");
    assert!(std::fs::read_to_string(&kernel).unwrap().contains("bfa_kernels_close_pairs:"), "the kernel is assembly");
    for c in ["kernel.c", "glue.c", "bfa_kernel.h"] {
        assert!(!kdir.join(c).exists(), "the port has no C ({c})");
    }
    assert!(std::fs::read_to_string(kdir.join("glue.s")).unwrap().contains("PyInit__bfa_kernels_close_pairs"), "the glue is assembly");
    std::fs::write(&kernel, OOB_KERNEL).unwrap();

    let diff = p.expect(&["diff"], "ready");
    assert_eq!(diff["data"]["draftChanged"], true);

    // The instructions are AVX (VEX-encoded) but the manifest claims the
    // baseline: verify reads the instructions and refuses the port.
    let (_, v, err) = p.bfa(&["verify"]);
    assert_eq!(v["outcome"], "rejected", "{}\n{err}", text(&v));
    let why = text(&v) + &v.to_string();
    assert!(why.contains("target.features must include") && why.contains("avx"), "{why}");

    // Declared, the kernel runs, and the guard pages catch the over-read.
    let manifest = ws.join("bfa_native/kernels.json");
    let mut m: J = serde_json::from_str(&std::fs::read_to_string(&manifest).unwrap()).unwrap();
    m["kernels"][0]["target"]["features"] = json!(["avx"]);
    std::fs::write(&manifest, serde_json::to_string_pretty(&m).unwrap() + "\n").unwrap();
    let (_, v, err) = p.bfa(&["verify"]);
    assert_eq!(v["outcome"], "rejected", "{}\n{err}", text(&v));
    assert!(v["summary"].as_str().unwrap().contains("Guard-page"), "{}", v["summary"]);
    assert!((text(&v) + &v.to_string()).contains("SIGSEGV"), "{}", text(&v));

    // In bounds, but counting in rbx, which the caller owns: the guard
    // harness's trampoline sees the callee-saved register change.
    let clobber = OOB_KERNEL
        .replace("ja\t.Lnext                      # BUG: should be jae", "jae\t.Lnext")
        .replace("%eax, %eax\n\txorl\t%ecx", "%ebx, %ebx\n\txorl\t%ecx")
        .replace("incq\t%rax", "incq\t%rbx")
        .replace("movq\t%rax, (%rdx)", "movq\t%rbx, (%rdx)");
    assert!(clobber.contains("incq\t%rbx") && !clobber.contains("BUG"), "{clobber}");
    std::fs::write(&kernel, &clobber).unwrap();
    let (_, v, err) = p.bfa(&["verify"]);
    assert_eq!(v["outcome"], "rejected", "{}\n{err}", text(&v));
    let why = text(&v) + &v.to_string();
    assert!(why.contains("did not preserve rbx"), "{why}");

    let (ok, v, _) = p.bfa(&["apply"]);
    assert!(!ok, "a rejected attempt must not be applied: {v}");
}

/// The paths a patch touches.
fn touched(patch: &str) -> Vec<&str> {
    patch.lines().filter_map(|l| l.strip_prefix("diff --git a/")?.split(" b/").next()).collect()
}

#[test]
fn a_ported_project_can_be_ported_again() {
    if !prerequisites() {
        return;
    }
    let _serial = timing();
    let p = Project::new("python-kernels", "again");
    let prepare = |f: &str| {
        let prep = p.expect(&["prepare", "--port", "--focus", f], "needs-edit");
        (PathBuf::from(prep["data"]["workspace"].as_str().unwrap()), text(&p.expect(&["diff"], "ready")))
    };
    let kernels = |root: &Path| -> Vec<String> {
        let m: J = serde_json::from_str(&std::fs::read_to_string(root.join("bfa_native/kernels.json")).unwrap()).unwrap();
        assert_eq!(m["version"], bfa_engine::port::VERSION, "{m}");
        m["kernels"].as_array().unwrap().iter().map(|k| k["function"].as_str().unwrap().to_string()).collect()
    };
    p.expect(&["scan"], "measured");
    prepare("kernels.close_pairs");
    let v = p.expect(&["verify"], "verified");
    p.expect(&["apply", "--attempt", v["attempt"].as_str().unwrap()], "applied");

    // As it is, there is nothing to change.
    p.expect(&["scan", "--quick"], "measured");
    let (_, patch) = prepare("kernels.close_pairs");
    assert_eq!(touched(&patch), Vec::<&str>::new(), "{patch}");

    // A second function: the first keeps its kernel, and nothing of it changes.
    let (ws, patch) = prepare("kernels.dot");
    let files = touched(&patch);
    assert!(files.contains(&"bfa_native/kernels.json") && files.iter().all(|f| !f.contains("close_pairs") && *f != "kernels.py"), "{files:?}");
    assert_eq!(kernels(&ws), ["kernels.close_pairs", "kernels.dot"]);

    // The kernel of a function that is not in focus is verified all the same once it is edited:
    // this one says there are no pairs, whatever it is given.
    let kernel = ws.join("bfa_native/kernels/bfa_kernels_close_pairs/kernel.s");
    let s = std::fs::read_to_string(&kernel).unwrap();
    let label = if std::env::consts::OS == "macos" { "\n_bfa_kernels_close_pairs:\n" } else { "\nbfa_kernels_close_pairs:\n" };
    let none = match std::env::consts::ARCH {
        "x86_64" => "\tmovq\t$0, (%rdx)\n\txorl\t%eax, %eax\n\tret\n",
        _ => "\tstr\txzr, [x2]\n\tmov\tw0, #0\n\tret\n",
    };
    assert_eq!(s.matches(label).count(), 1, "{s}");
    std::fs::write(&kernel, s.replace(label, &format!("{label}{none}"))).unwrap();
    let (_, v, err) = p.bfa(&["verify"]);
    assert_eq!(v["outcome"], "rejected", "{}\n{err}", text(&v));
    assert!(v["summary"].as_str().unwrap().contains("kernels.close_pairs"), "{}", v["summary"]);

    // The first function is edited (it computes the same): its kernel is out of use, but still there.
    p.edit("kernels.py", "def close_pairs(", "n = 0", "n = 0 * 1");
    p.expect(&["scan", "--quick"], "measured");
    let (ws, _) = prepare("kernels.dot");
    assert_eq!(kernels(&ws), ["kernels.close_pairs", "kernels.dot"]);
    let (_, v, err) = p.bfa(&["verify"]);
    let t = text(&p.expect(&["context", "--attempt", v["attempt"].as_str().unwrap()], "ready"));
    // The second is a small part of the workload: every check passes, whatever the timing says.
    assert!(!t.lines().any(|l| l.trim_start().starts_with("FAIL")) && t.contains("native kernels.dot: V3"), "{t}\n{err}");
    assert!(t.contains("the function changed after its kernel was verified"), "{t}");
    p.edit("kernels.py", "def close_pairs(", "n = 0 * 1", "n = 0");

    // A port of an earlier version of BFA, which did not write down the function's text.
    let manifest = p.dir.join("bfa_native/kernels.json");
    let current = std::fs::read_to_string(&manifest).unwrap();
    let old = current.replace(&format!("\"version\": {}", bfa_engine::port::VERSION), "\"version\": 2");
    assert_ne!(old, current);
    std::fs::write(&manifest, old).unwrap();
    std::fs::remove_file(p.dir.join("bfa_native/kernels/bfa_kernels_close_pairs/function.txt")).unwrap();
    p.expect(&["scan", "--quick"], "measured");
    let (ws, _) = prepare("kernels.dot");
    assert_eq!(kernels(&ws), ["kernels.close_pairs", "kernels.dot"]);
    assert!(ws.join("bfa_native/kernels/bfa_kernels_close_pairs/function.txt").exists());
}

/// No type hints: the calls of the workload say what `steps` takes, and its
/// code what it returns. `n` bounds a loop, so the original cannot finish most
/// of the inputs an int can be: they are left out, not waited for.
#[test]
fn a_function_without_type_hints_is_ported_as_it_is_called() {
    if !prerequisites() {
        return;
    }
    let _serial = timing();
    let p = Project::empty("untyped");
    p.write("steps.py", "def steps(n, k):\n    total = 0\n    for i in range(n):\n        total += (i ^ k) % 7\n    return total\n");
    p.write("main.py", "from steps import steps\n\nprint(sum(steps(400000 + i, 3) for i in range(8)))\n");
    p.write(
        "bfa.toml",
        "[project]\nname = \"untyped\"\nlanguage = \"python\"\n\n[[workload]]\nname = \"main\"\nrun = [\"python3\", \"main.py\"]\n\n[native.search]\ngenerations = 0\n\n[ai]\nprovider = \"none\"\n",
    );
    let expected = p.python(&["main.py"]);
    // Without the calls there is no telling.
    let quick = p.expect(&["scan", "--quick"], "measured");
    assert!(quick["data"]["targets"][0]["native_reason"].as_str().unwrap().contains("missing type annotation on `n`"), "{quick}");
    let scan = p.expect(&["scan"], "measured");
    assert_eq!(scan["data"]["targets"][0]["signature"], "steps.steps(n: bigint, k: bigint) -> bigint", "{}", text(&scan));
    let contract = text(&p.expect(&["contract", "steps.steps"], "ready"));
    assert!(contract.contains("every call of the workloads passed `n`: int, `k`: int"), "{contract}");

    let started = std::time::Instant::now();
    let go = p.expect(&["go", "--port"], "verified");
    assert!(started.elapsed().as_secs() < 300, "the original's unfinished inputs were waited for: {:?}", started.elapsed());
    let t = text(&p.expect(&["context", "--attempt", go["attempt"].as_str().unwrap()], "ready"));
    assert!(t.contains("left out (the original did not finish them in time)"), "{t}");
    p.expect(&["apply"], "applied");
    assert_eq!(p.python(&["main.py"]), expected);
    // Called with anything else, it is the original.
    let calls = "import steps\nprint(steps.steps(10, 1), steps.steps(True, 2))\ntry:\n    steps.steps(2.5, 1)\nexcept TypeError as e:\n    print(e)\n";
    let own = p.run_env("python3", &["-c", calls], &[("BFA_DISABLE", "1")]);
    let status = "import bfa_native\nst = bfa_native.status()['steps.steps']\nprint(st['state'], st['calls'], st['fallbacks'])\n";
    let probe = format!("{calls}{status}");
    assert_eq!(p.python(&["-c", &probe]), format!("{own}native 3 2\n"));
}

/// Everything in the file that is started: an object, a list of tuples, a method and a helper. The kernel gets their
/// numbers in flat arrays, so many of them that they come in one block.
#[test]
fn a_program_of_one_file_with_objects_is_ported() {
    if !prerequisites() {
        return;
    }
    let _serial = timing();
    let p = Project::empty("shapes");
    let program = r#"import sys


class Plate:
    def __init__(self, width, height):
        self.width, self.height, self.steps = width, height, 0
        self.cells = [float((7 * i) % 5) for i in range(width * height)]

    def at(self, x, y):
        return y * self.width + x


def flow(a, b, k):
    return (a - b) * k


def spread(plate, sources, k, rounds=4):
    cells = plate.cells
    for _ in range(rounds):
        for y in range(1, plate.height - 1):
            for x in range(1, plate.width - 1):
                here = cells[plate.at(x, y)]
                gone = flow(here, cells[plate.at(x - 1, y)], k) + flow(here, cells[plate.at(x + 1, y)], k)
                gone += flow(here, cells[plate.at(x, y - 1)], k) + flow(here, cells[plate.at(x, y + 1)], k)
                cells[plate.at(x, y)] = here - gone
        for (x, y), heat in sources:
            cells[plate.at(x, y)] += heat
        plate.steps += 1
    return cells[plate.at(1, 1)]


def main():
    plate, corner = Plate(40, 30), 0.0
    for n in range(40):
        corner += spread(plate, [((5, 5), 3.0), ((20, 10), 1.0 + n)], 0.2)
    print(plate.steps, corner, sum(plate.cells))


if __name__ == "__main__":
    main()
    if "status" in sys.argv:
        import bfa_native
        s = bfa_native.status()["plate.spread"]
        print(s["state"], s["calls"], s["fallbacks"])
"#;
    p.write("plate.py", program);
    p.write(
        "bfa.toml",
        "[project]\nname = \"shapes\"\nlanguage = \"python\"\n\n[[workload]]\nname = \"main\"\nrun = [\"python3\", \"plate.py\"]\n\n[native.search]\ngenerations = 0\n\n[ai]\nprovider = \"none\"\n",
    );
    let before = tree(&p.dir);
    let expected = p.python(&["plate.py"]);

    // Without the line that keeps `import` from starting the program there is no port, and the scan says why.
    p.write("plate.py", &program.replace("if __name__ == \"__main__\":\n    main()\n    if", "main()\nif True:\n    if"));
    let scan = p.expect(&["scan"], "measured");
    assert!(text(&scan).contains("in the script that is started, which has no line `if __name__ == \"__main__\":`"), "{}", text(&scan));
    p.write("plate.py", program);

    let scan = p.expect(&["scan"], "measured");
    let targets = scan["data"]["targets"].as_array().unwrap();
    let t = targets.iter().find(|t| t["function"] == "plate.spread").unwrap_or_else(|| panic!("no target: {}", text(&scan)));
    assert_eq!(t["lowerable"], true, "{t}");
    assert!(t["signature"].as_str().unwrap().starts_with("plate.spread(plate: Plate("), "{t}");
    // `flow` is hot, too, but goes with the function that calls it.
    let inner = targets.iter().find(|t| t["function"] == "plate.flow").map(|t| t["within"].clone());
    assert!(inner.is_none() || inner == Some(json!(["plate.spread"])), "{inner:?}: {}", text(&scan));

    let (ok, go, err) = p.bfa(&["go", "--port"]);
    assert!(ok && go["outcome"] == "verified", "go --port: {}\n{}\n{err}", go["outcome"], text(&go));
    let attempt = go["attempt"].as_str().unwrap();
    let context = text(&p.expect(&["context", "--attempt", attempt], "ready"));
    for needle in ["Guard-page harness", "replay", "planted bugs"] {
        assert!(context.contains(needle), "context lacks {needle:?}:\n{context}");
    }
    // Shown for a test that passes, too: how far this platform is from the limit.
    let memory = context.lines().find(|l| l.contains("peak memory")).unwrap_or_else(|| panic!("no peak memory:\n{context}"));
    writeln!(std::io::stderr(), "a small Python program: {memory}").unwrap();
    let contract = p.expect(&["contract", "plate.spread"], "ready");
    assert_eq!(contract["data"]["contract"]["block"], true, "{contract}");
    for needle in ["Plate.at, flow", "`plate_cells` has the numbers of plate.cells", "arguments come in a block"] {
        assert!(text(&contract).contains(needle), "the contract lacks {needle:?}: {}", text(&contract));
    }

    p.expect(&["apply"], "applied");
    let native = p.python(&["plate.py", "status"]);
    assert_eq!(native, format!("{expected}native 40 0\n"));
    // An edit of the helper is an edit of what the kernel does.
    p.an_edited_function_runs_its_own_code(["plate.py", "def flow(", "* k", "* k * 0.5"], &expected, |own| p.run_as(own, "python3", &["plate.py"]));
    // Imported, it is the same port under another name.
    let imported = "import plate, bfa_native; plate.main(); s = bfa_native.status()['plate.spread']; print(s['state'], s['calls'], s['fallbacks'])";
    assert_eq!(p.python(&["-c", imported]), native);
    p.expect(&["undo", "--attempt", attempt], "undone");
    assert_eq!(tree(&p.dir), before, "undo must restore the project exactly");
}

#[test]
fn a_package_below_src_is_ported() {
    if !prerequisites() {
        return;
    }
    let _serial = timing();
    let p = Project::new("python-kernels", "src");
    let write = |f: &str, text: &str| {
        std::fs::create_dir_all(p.dir.join(f).parent().unwrap()).unwrap();
        std::fs::write(p.dir.join(f), text).unwrap();
    };
    write("src/pkg/__init__.py", "");
    std::fs::rename(p.dir.join("kernels.py"), p.dir.join("src/pkg/kernels.py")).unwrap();
    write("bench/shares.py", "def share(xs: list[float], top: float) -> float:\n    acc = 0.0\n    for x in xs:\n        acc += x / top\n    return acc\n");
    let workload = std::fs::read_to_string(p.dir.join("workload.py")).unwrap();
    std::fs::remove_file(p.dir.join("workload.py")).unwrap();
    // `shares` is found next to the script, `pkg` by the variable: BFA has to run the workload with both.
    write(
        "bench/workload.py",
        &workload.replace("import kernels", "import shares\nfrom pkg import kernels").replace(
            "    print(\"checksum\", total)",
            "    shared = sum(shares.share([float(i)] * 2000, 7.0) for i in range(300))\n    print(\"checksum\", total, shared)",
        ),
    );
    let toml = std::fs::read_to_string(p.dir.join("bfa.toml")).unwrap();
    let (head, _) = toml.split_once("[ai]").unwrap();
    write(
        "bfa.toml",
        &head
            .replace("[\"python3\", \"workload.py\"]", "[\"python3\", \"bench/workload.py\"]\nenv = { PYTHONPATH = \"src\" }")
            .replace("test = [\"python3\", \"-m\", \"unittest\", \"-q\"]", ""),
    );
    std::fs::remove_file(p.dir.join("test_kernels.py")).unwrap();
    let expected = p.run_env("python3", &["bench/workload.py"], &[("PYTHONPATH", "src")]);

    let scan = p.expect(&["scan"], "measured");
    let calls = |f: &str| scan["data"]["targets"].as_array().unwrap().iter().find(|t| t["function"] == f).map_or(0, |t| t["captured"].as_u64().unwrap());
    assert!(calls("pkg.kernels.close_pairs") > 0 && calls("bench.shares.share") > 0, "{}", text(&scan));
    let (ok, go, err) = p.bfa(&["go", "--port", "--focus", "pkg.kernels.close_pairs"]);
    assert!(ok && go["outcome"] == "verified", "go --port: {}\n{}\n{err}", go["outcome"], text(&go));
    p.expect(&["apply"], "applied");
    // Started elsewhere, with only `src` to import from: `import bfa_native` would find nothing.
    let status = "import sys, workload; workload.main(); print(sys.modules['bfa_native'].status()['pkg.kernels.close_pairs']['state'])";
    let (src, bench) = (p.dir.join("src"), p.dir.join("bench"));
    let out = std::process::Command::new("python3")
        .args(["-c", status])
        .current_dir(&p.root)
        .env("PYTHONPATH", format!("{}:{}", src.display(), bench.display()))
        .output()
        .unwrap();
    assert_eq!(String::from_utf8_lossy(&out.stdout), format!("{expected}native\n"), "{}", String::from_utf8_lossy(&out.stderr));
}

#[test]
fn mcp_server_lists_tools_and_answers_calls() {
    if !prerequisites() {
        return;
    }
    let _serial = timing();
    let p = Project::new("python-dedupe", "mcp");
    let mut child = p.command().arg("mcp").stdin(Stdio::piped()).stdout(Stdio::piped()).stderr(Stdio::null()).spawn().unwrap();
    let mut stdin = child.stdin.take().unwrap();
    let mut lines = BufReader::new(child.stdout.take().unwrap()).lines();
    // Returns the response and the notifications that arrived before it.
    let mut call = |id: u64, method: &str, params: J| -> (J, Vec<J>) {
        writeln!(stdin, "{}", json!({"jsonrpc": "2.0", "id": id, "method": method, "params": params})).unwrap();
        stdin.flush().unwrap();
        let mut notes = vec![];
        loop {
            let v: J = serde_json::from_str(&lines.next().unwrap().unwrap()).unwrap();
            if v.get("id").is_none() {
                notes.push(v);
                continue;
            }
            assert_eq!(v["id"], id, "{v}");
            return (v, notes);
        }
    };

    let (init, _) = call(1, "initialize", json!({"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "e2e", "version": "0"}}));
    assert_eq!(init["result"]["protocolVersion"], "2025-06-18");

    let (list, _) = call(2, "tools/list", json!({}));
    let all = list["result"]["tools"].as_array().unwrap();
    let tools: Vec<&str> = all.iter().map(|t| t["name"].as_str().unwrap()).collect();
    for t in ["bfa_inspect", "bfa_scan", "bfa_go", "bfa_prepare", "bfa_verify", "bfa_diff", "bfa_apply", "bfa_undo"] {
        assert!(tools.contains(&t), "missing {t}: {tools:?}");
    }
    for t in all {
        let props = &t["inputSchema"]["properties"];
        // Bound to one project; never launches a second editor.
        assert!(props.get("project").is_none() && props.get("agent").is_none(), "{t}");
        assert!(props.get("compact").is_some(), "{t}");
    }
    let apply = all.iter().find(|t| t["name"] == "bfa_apply").unwrap();
    assert_eq!(apply["annotations"]["destructiveHint"], true);

    let (r, _) = call(3, "tools/call", json!({"name": "bfa_inspect", "arguments": {}}));
    let sc = &r["result"]["structuredContent"];
    assert_eq!(sc["action"], "inspect", "{r}");
    assert_eq!(sc["outcome"], "ready", "{r}");
    assert!(sc["actions"].as_array().is_some_and(|a| !a.is_empty()), "{r}");

    // A long call with a progress token reports progress before its result.
    let (r, notes) = call(4, "tools/call", json!({"name": "bfa_scan", "arguments": {"quick": true, "compact": true}, "_meta": {"progressToken": "scan-1"}}));
    assert_eq!(r["result"]["structuredContent"]["outcome"], "measured", "{r}");
    assert!(r["result"]["structuredContent"]["data"].get("text").is_none(), "compact drops the text: {r}");
    let progress: Vec<&J> = notes.iter().filter(|n| n["method"] == "notifications/progress").collect();
    assert!(!progress.is_empty(), "no progress notifications: {notes:?}");
    assert!(progress.iter().all(|n| n["params"]["progressToken"] == "scan-1"));
    let steps: Vec<u64> = progress.iter().map(|n| n["params"]["progress"].as_u64().unwrap()).collect();
    assert!(steps.windows(2).all(|w| w[0] < w[1]), "progress must increase: {steps:?}");

    let (bad, _) = call(5, "tools/call", json!({"name": "bfa_nope", "arguments": {}}));
    assert!(bad.get("error").is_some() || bad["result"]["isError"] == true, "{bad}");

    drop(stdin);
    assert!(child.wait().unwrap().success());

    // A client configuration pinned to this binary and project.
    let out = p.command().args(["mcp", "--print-config", "json"]).output().unwrap();
    let cfg: J = serde_json::from_slice(&out.stdout).unwrap();
    let server = &cfg["mcpServers"]["bfa"];
    assert!(Path::new(server["command"].as_str().unwrap()).is_absolute(), "{cfg}");
    let args: Vec<&str> = server["args"].as_array().unwrap().iter().map(|a| a.as_str().unwrap()).collect();
    assert_eq!(args, ["-C", p.dir.canonicalize().unwrap().to_str().unwrap(), "mcp"]);
}

#[test]
fn plugin_manifest_lists_skills_and_server() {
    let root = repo();
    let plugin: J = serde_json::from_str(&std::fs::read_to_string(root.join(".claude-plugin/plugin.json")).unwrap()).unwrap();
    let market: J = serde_json::from_str(&std::fs::read_to_string(root.join(".claude-plugin/marketplace.json")).unwrap()).unwrap();
    let mcp: J = serde_json::from_str(&std::fs::read_to_string(root.join(".mcp.json")).unwrap()).unwrap();
    assert_eq!(plugin["name"], "bfa");
    assert_eq!(plugin["version"], env!("CARGO_PKG_VERSION"), "plugin.json version follows the crate version");
    assert_eq!(market["plugins"][0]["name"], plugin["name"]);
    assert_eq!(mcp["mcpServers"]["bfa"]["args"], json!(["mcp"]));
    for skill in ["profile", "optimize", "port", "verify"] {
        let text = std::fs::read_to_string(root.join("skills").join(skill).join("SKILL.md")).unwrap();
        assert!(text.starts_with(&format!("---\nname: {skill}\ndescription: ")), "{skill}: bad front matter");
        // Every tool a skill names exists.
        let names = text.split('`').skip(1).step_by(2).filter(|w| w.starts_with("bfa_") && w.chars().all(|c| c.is_ascii_lowercase() || c == '_'));
        for word in names.filter(|w| *w != "bfa_native") {
            assert!(bfa_engine::mcp::tools().iter().any(|t| t.0 == word), "{skill} names unknown tool {word}");
        }
    }
}
