//! End-to-end: run `bfa optimize` on a copy of examples/python-kernels.
//!
//! Needs python3 (with headers) and a C compiler; skipped otherwise.

use serde_json::Value as J;
use std::path::{Path, PathBuf};
use std::process::Command;

fn have(cmd: &str, arg: &str) -> bool {
    Command::new(cmd).arg(arg).output().map(|o| o.status.success()).unwrap_or(false)
}

fn repo() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("../..").canonicalize().unwrap()
}

fn copy_example(name: &str) -> PathBuf {
    let dst = std::env::temp_dir().join(format!("bfa-e2e-{name}-{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&dst);
    std::fs::create_dir_all(dst.join("candidates")).unwrap();
    let src = repo().join("examples/python-kernels");
    for f in ["kernels.py", "workload.py", "test_kernels.py", "candidates/sum_squares_wide.c"] {
        std::fs::copy(src.join(f), dst.join(f)).unwrap();
    }
    dst
}

const FAST: &str = r#"
[verify]
differential_cases = 300
final_cases = 600
edge_cases = 300
fuzz_cases = 100
harness_cases = 100

[bench]
rounds = 7
final_rounds = 11
sample_ms = 5
"#;

fn run(dir: &Path, args: &[&str]) -> (bool, String) {
    let out = Command::new(env!("CARGO_BIN_EXE_bfa")).arg("-C").arg(dir).args(args).output().unwrap();
    let text = format!("{}\n{}", String::from_utf8_lossy(&out.stdout), String::from_utf8_lossy(&out.stderr));
    (out.status.success(), text)
}

fn prerequisites() -> bool {
    let ok = have("python3", "--version") && (have("clang", "--version") || have("cc", "--version"));
    if !ok {
        eprintln!("skipping: python3 and a C compiler are required");
    }
    ok
}

fn report(dir: &Path) -> J {
    serde_json::from_str(&std::fs::read_to_string(dir.join(".bfa/report.json")).unwrap()).unwrap()
}

fn kernel<'a>(r: &'a J, f: &str) -> &'a J {
    r["kernels"].as_array().unwrap().iter().find(|k| k["function"] == f).unwrap()
}

fn gate_status(ev: &J, gate: &str) -> Vec<String> {
    ev["gates"]
        .as_array()
        .unwrap()
        .iter()
        .filter(|g| g["gate"] == gate)
        .map(|g| g["status"].as_str().unwrap().to_string())
        .collect()
}

#[test]
fn optimize_with_ai_feedback_and_proof() {
    if !prerequisites() {
        return;
    }
    let dir = copy_example("ai");
    let state = dir.join("ai-state");
    let mock = repo().join("crates/bfa-cli/tests/mock_ai.py");
    let toml = format!(
        r#"
[project]
name = "e2e"
test_command = "python3 -m unittest -q"
replay_command = "python3 workload.py"

[budget]
generations = 3
beam_width = 2
max_candidates = 14
finalists = 2

[ai]
provider = "command"
command = "python3 '{}' '{}'"
calls_per_kernel = 3

[[kernel]]
function = "kernels.sum_squares"

[[kernel]]
function = "kernels.collatz_steps"
[kernel.domain.n]
min = 1
max = 4096
{FAST}"#,
        mock.display(),
        state.display()
    );
    std::fs::write(dir.join("bfa.toml"), toml).unwrap();
    let (ok, out) = run(&dir, &["optimize"]);
    assert!(ok, "{out}");
    let r = report(&dir);

    let ss = kernel(&r, "kernels.sum_squares");
    assert_eq!(ss["status"], "optimized", "{out}");
    let evals = ss["evaluations"].as_array().unwrap();
    let ai: Vec<&J> = evals.iter().filter(|e| e["candidate"]["origin"].as_str().unwrap().starts_with("ai:")).collect();
    assert_eq!(ai.len(), 3, "{out}");
    // The wrapping candidate is caught by differential testing ...
    assert!(gate_status(ai[0], "differential").contains(&"fail".to_string()), "{}", ai[0]);
    // ... the invented precondition by the assumption audit ...
    assert!(gate_status(ai[1], "assumptions").contains(&"fail".to_string()), "{}", ai[1]);
    // ... and the correct one passes everything it ran.
    assert!(ai[2]["gates"].as_array().unwrap().iter().all(|g| g["status"] != "fail"), "{}", ai[2]);
    // Failures were fed back into the next prompt.
    let p2 = std::fs::read_to_string(state.join("prompt-2.txt")).unwrap();
    assert!(p2.contains("wrong result"), "second prompt lacks the counterexample");
    let p3 = std::fs::read_to_string(state.join("prompt-3.txt")).unwrap();
    assert!(p3.contains("declared assumptions not in the contract"));

    // Finite developer domain => exhaustive proof.
    let cz = kernel(&r, "kernels.collatz_steps");
    assert_eq!(cz["status"], "optimized", "{out}");
    let w = &cz["evaluations"][cz["winner"].as_u64().unwrap() as usize];
    assert_eq!(w["level"], "V5", "{w}");

    // Drop-in module works outside BFA, including fallback for big ints.
    let em = r["emitted"]["module"].as_str().unwrap();
    let out_dir = Path::new(em).parent().unwrap();
    let check = Command::new("python3")
        .current_dir(&dir)
        .env("PYTHONPATH", format!("{}:{}", out_dir.display(), dir.display()))
        .args([
            "-c",
            "import bfa_native, kernels; fns = bfa_native.install_all(); assert len(fns) == 2; \
             assert kernels.sum_squares([3, 4]) == 25; assert kernels.sum_squares([2**40, 2**40]) == 2**81; \
             assert kernels.collatz_steps(27) == 111; assert kernels.collatz_steps(10**6) == 152; print('ok')",
        ])
        .output()
        .unwrap();
    assert!(check.status.success(), "{}", String::from_utf8_lossy(&check.stderr));
    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn verify_rejects_out_of_bounds_reads() {
    if !prerequisites() {
        return;
    }
    let dir = copy_example("oob");
    std::fs::write(dir.join("bfa.toml"), format!("[project]\nname = \"oob\"\n{FAST}")).unwrap();
    // Reads one element past the end: invisible to differential testing on
    // most inputs, caught by the guard-page harness.
    std::fs::write(
        dir.join("candidates/bad.c"),
        "int32_t bfa_kernels_sum_squares(const int64_t* xs, size_t n, int64_t* out) {\n\
         int64_t acc = 0;\n\
         for (size_t i = 0; i < n; i++) { int64_t x = xs[i];\n\
           if (__builtin_mul_overflow(x, x, &x) || __builtin_add_overflow(acc, x, &acc)) return BFA_FALLBACK; }\n\
         if (n > 0) { volatile int64_t peek = xs[n]; (void)peek; } /* BUG: one past the end */\n\
         *out = acc; return BFA_OK; }\n",
    )
    .unwrap();
    let (ok, out) = run(&dir, &["verify", "kernels.sum_squares", &dir.join("candidates/bad.c").display().to_string()]);
    assert!(!ok, "{out}");
    assert!(out.contains("Guard-page memory harness | FAIL"), "{out}");
    let _ = std::fs::remove_dir_all(&dir);
}
