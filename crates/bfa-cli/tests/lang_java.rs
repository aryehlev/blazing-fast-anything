//! Java: `bfa go --port` on examples/java-kernels reaches V4, the applied
//! port runs natively through JNI glue written in assembly (and falls back to
//! the Java code, with Java's own exception, for an input the kernel does not
//! take), BFA_DISABLE=1 keeps everything Java, and undo restores the project.

mod common;

use common::*;
use std::collections::BTreeMap;
use std::process::Command;

/// The project's files, without javac's output (target/ is a build product).
fn sources(dir: &std::path::Path) -> BTreeMap<String, Vec<u8>> {
    tree(dir).into_iter().filter(|(k, _)| !k.starts_with("target/") && !k.starts_with("target\\")).collect()
}

const PROBE: &str = r#"public class Probe {
    public static void main(String[] a) throws Exception {
        double[] xs = {1.0, 1.0005, 2.0, 1.0002};
        System.out.println("pairs " + demo.Kernels.closePairs(xs, 0.001));
        try {
            demo.Kernels.closePairs(null, 0.001);
            System.out.println("no exception");
        } catch (NullPointerException e) {
            System.out.println("null: NullPointerException");
        }
        System.out.println(Class.forName("bfa_native.BfaNative").getMethod("status").invoke(null));
    }
}
"#;

#[test]
fn java_port_is_verified_applied_and_undone() {
    if !prerequisites() {
        return;
    }
    if !have("java", "--version") || !have("javac", "--version") {
        return skip("a JDK (java and javac, 17 or later) is required");
    }
    let _serial = timing();
    let p = Project::new("java-kernels", "java");
    let before = sources(&p.dir);
    let expected = p.run("sh", &["run.sh", "demo.Workload"]);
    assert!(expected.starts_with("checksum "), "{expected}");

    let scan = p.expect(&["scan"], "measured");
    let t = text(&scan);
    assert!(t.contains("demo.Kernels.closePairs") && t.contains("port (exact lowering)"), "{t}");

    let (ok, go, err) = p.bfa(&["go", "--port", "--focus", "demo.Kernels.closePairs"]);
    assert!(ok && go["outcome"] == "verified", "go --port: {}\n{}\n{err}", go["outcome"], text(&go));
    let attempt = go["attempt"].as_str().unwrap().to_string();
    assert!(go["summary"].as_str().unwrap().contains("verified at V4"), "{}", go["summary"]);

    let ctx = p.expect(&["context", "--attempt", &attempt], "ready");
    let t = text(&ctx);
    for needle in [
        "scope",
        "native build",
        "`java bfa_native/Build.java`",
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
    assert!(patch.contains("bfa_native/kernels.json") && patch.contains("BfaKernels.closePairs(xs, eps)"), "{patch}");
    for f in [
        "bfa_native/BfaNative.java",
        "bfa_native/Build.java",
        "bfa_native/kernels/bfa_demo_Kernels_closePairs/kernel.s",
        "bfa_native/kernels/bfa_demo_Kernels_closePairs/glue.s",
    ] {
        assert!(patch.contains(&format!("+++ b/{f}")), "{f} missing from the patch:\n{patch}");
    }
    for c in ["kernel.c", "glue.c", "#include", "jni.h"] {
        assert!(!patch.contains(c), "no C ships ({c}):\n{patch}");
    }
    assert_eq!(sources(&p.dir), before, "verification must not touch the project");

    p.expect(&["apply", "--attempt", &attempt], "applied");
    p.run("java", &["bfa_native/Build.java"]);
    assert_eq!(p.run("sh", &["run.sh", "demo.Workload"]), expected, "installed port changed the workload's output");

    // A probe outside the project: the kernel runs natively; a null array falls back to the
    // Java code, which throws its own exception; BFA_DISABLE=1 keeps everything Java.
    let probe_dir = p.root.join("probe");
    std::fs::create_dir_all(&probe_dir).unwrap();
    std::fs::write(probe_dir.join("Probe.java"), PROBE).unwrap();
    let classes = p.dir.join("target").join("classes");
    let st = Command::new("javac").arg("-cp").arg(&classes).arg("-d").arg(&probe_dir).arg(probe_dir.join("Probe.java")).status().unwrap();
    assert!(st.success(), "compiling the probe");
    let cp = format!("{}:{}", classes.display(), probe_dir.display());
    let probe = |env: &[(&str, &str)]| {
        let mut c = Command::new("java");
        c.args(["-cp", cp.as_str(), "Probe"]).current_dir(&p.dir).env_remove("BFA_DISABLE").envs(env.iter().copied());
        let out = c.output().unwrap();
        assert!(out.status.success(), "probe: {}", String::from_utf8_lossy(&out.stderr));
        String::from_utf8_lossy(&out.stdout).to_string()
    };
    let native = probe(&[]);
    assert_eq!(
        native.trim(),
        "pairs 3\nnull: NullPointerException\n{\"demo.Kernels.closePairs\": {\"state\": \"native\", \"calls\": 2, \"fallbacks\": 1}}",
        "{native}"
    );
    let disabled = probe(&[("BFA_DISABLE", "1")]);
    assert_eq!(disabled.trim(), "pairs 3\nnull: NullPointerException\n{\"demo.Kernels.closePairs\": {\"state\": \"disabled\"}}", "{disabled}");
    // A debugger can replace a method while the program runs (HotSwap): in such a JVM no kernel is used.
    let debug = "-agentlib:jdwp=transport=dt_socket,server=y,suspend=n,quiet=y";
    let debugged = probe(&[("JAVA_TOOL_OPTIONS", debug)]);
    assert!(debugged.contains("pairs 3\nnull: NullPointerException\n") && debugged.contains("a debugger"), "{debugged}");
    let tests = "mkdir -p target/test && javac -nowarn -encoding UTF-8 -d target/test $(find src test bfa_native -name '*.java') \
                 && exec java -cp target/test demo.KernelsTest";
    assert_eq!(p.run("sh", &["-c", tests]).trim(), "ok");

    p.an_edited_function_runs_its_own_code(["src/demo/Kernels.java", "int closePairs(", "n = 0", "n = 1000"], &expected, |own| {
        p.run_as(own, "sh", &["run.sh", "demo.Workload"])
    });

    p.expect(&["undo", "--attempt", &attempt], "undone");
    assert_eq!(sources(&p.dir), before, "undo must restore the project exactly");
}
