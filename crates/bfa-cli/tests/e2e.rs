//! End-to-end tests of the `bfa` binary on private copies of the examples.
//!
//! Each test has its own project copy and its own BFA_HOME, so they run in
//! parallel and never touch ~/.bfa. They need python3 (with headers) and a C
//! compiler, and are skipped without them.

use serde_json::{json, Value as J};
use std::collections::BTreeMap;
use std::io::{BufRead, BufReader, Write};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::{Mutex, MutexGuard};

/// Tests that time workloads run one at a time: timing next to another
/// test's lab search is noisy enough to make a real gain inconclusive.
static TIMING: Mutex<()> = Mutex::new(());

fn timing() -> MutexGuard<'static, ()> {
    TIMING.lock().unwrap_or_else(|e| e.into_inner())
}

fn have(cmd: &str, arg: &str) -> bool {
    Command::new(cmd).arg(arg).output().map(|o| o.status.success()).unwrap_or(false)
}

fn prerequisites() -> bool {
    let ok = have("python3", "--version") && (have("clang", "--version") || have("cc", "--version"));
    if !ok {
        eprintln!("skipping: python3 and a C compiler are required");
    }
    ok
}

fn repo() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("../..").canonicalize().unwrap()
}

fn copy_dir(src: &Path, dst: &Path) {
    std::fs::create_dir_all(dst).unwrap();
    for e in std::fs::read_dir(src).unwrap() {
        let e = e.unwrap();
        let name = e.file_name().to_string_lossy().to_string();
        if name == "__pycache__" || name == ".bfa" {
            continue;
        }
        if e.file_type().unwrap().is_dir() {
            copy_dir(&e.path(), &dst.join(&name));
        } else {
            std::fs::copy(e.path(), dst.join(&name)).unwrap();
        }
    }
}

/// Every file under `dir` (except caches) with its bytes.
fn tree(dir: &Path) -> BTreeMap<String, Vec<u8>> {
    fn walk(root: &Path, d: &Path, out: &mut BTreeMap<String, Vec<u8>>) {
        for e in std::fs::read_dir(d).unwrap() {
            let e = e.unwrap();
            let name = e.file_name().to_string_lossy().to_string();
            if name == "__pycache__" {
                continue;
            }
            if e.file_type().unwrap().is_dir() {
                walk(root, &e.path(), out);
            } else {
                out.insert(e.path().strip_prefix(root).unwrap().display().to_string(), std::fs::read(e.path()).unwrap());
            }
        }
    }
    let mut out = BTreeMap::new();
    walk(dir, dir, &mut out);
    out
}

struct Project {
    root: PathBuf,
    dir: PathBuf,
    home: PathBuf,
}

impl Project {
    fn new(example: &str, tag: &str) -> Project {
        let root = std::env::temp_dir().join(format!("bfa-e2e-{tag}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&root);
        let dir = root.join("project");
        copy_dir(&repo().join("examples").join(example), &dir);
        let home = root.join("home");
        std::fs::create_dir_all(&home).unwrap();
        Project { root, dir, home }
    }

    fn command(&self) -> Command {
        let mut c = Command::new(env!("CARGO_BIN_EXE_bfa"));
        c.arg("-C").arg(&self.dir).env("BFA_HOME", &self.home).env("PYTHONDONTWRITEBYTECODE", "1");
        c
    }

    /// Run `bfa --json ARGS`; returns (exit ok, parsed result, stderr).
    fn bfa(&self, args: &[&str]) -> (bool, J, String) {
        let out = self.command().arg("--json").args(args).output().unwrap();
        let stdout = String::from_utf8_lossy(&out.stdout).to_string();
        let stderr = String::from_utf8_lossy(&out.stderr).to_string();
        let v: J = serde_json::from_str(&stdout).unwrap_or_else(|e| panic!("bfa {args:?}: not JSON ({e}):\n{stdout}\n{stderr}"));
        (out.status.success(), v, stderr)
    }

    /// Run and require `outcome`.
    fn expect(&self, args: &[&str], outcome: &str) -> J {
        let (ok, v, err) = self.bfa(args);
        assert!(ok && v["outcome"] == outcome, "bfa {args:?}: expected {outcome}, got {}\n{}\n{err}", v["outcome"], text(&v));
        v
    }

    fn python(&self, args: &[&str]) -> String {
        let out = Command::new("python3").args(args).current_dir(&self.dir).env("PYTHONDONTWRITEBYTECODE", "1").output().unwrap();
        assert!(out.status.success(), "python3 {args:?}: {}", String::from_utf8_lossy(&out.stderr));
        String::from_utf8_lossy(&out.stdout).to_string()
    }
}

impl Drop for Project {
    fn drop(&mut self) {
        if !std::thread::panicking() {
            let _ = std::fs::remove_dir_all(&self.root);
        }
    }
}

fn text(v: &J) -> String {
    v["data"]["text"].as_str().unwrap_or("").to_string()
}

fn attempt_ids(v: &J) -> Vec<(String, String)> {
    v["data"]["attempts"]
        .as_array()
        .map(|a| a.iter().map(|x| (x["id"].as_str().unwrap().to_string(), x["decision"].as_str().unwrap().to_string())).collect())
        .unwrap_or_default()
}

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
    // The search edits the compiled kernel at the assembly level too.
    assert!(err.contains("+asm:") && err.contains("assembly edits:"), "no assembly-level search in the log:\n{err}");

    // The evidence names every layer that ran.
    let ctx = p.expect(&["context", "--attempt", &attempt], "ready");
    let t = text(&ctx);
    for needle in ["scope", "native build", "generated files", "Guard-page memory harness", "tests", "replay", "planted bugs", "workload"] {
        assert!(t.contains(needle), "context lacks {needle:?}:\n{t}");
    }

    let diff = p.expect(&["diff", "--attempt", &attempt], "ready");
    assert_eq!(diff["data"]["draftChanged"], false);
    let patch = text(&diff);
    assert!(patch.contains("bfa_native/kernels.json") && patch.contains("_bfa_native.install"), "{patch}");
    // The kernel ships as the verified assembly; its C origin rides along.
    assert!(patch.contains("+++ b/bfa_native/kernels/bfa_kernels_close_pairs/kernel.s"), "{patch}");
    assert!(patch.contains("+++ b/bfa_native/kernels/bfa_kernels_close_pairs/kernel.c"), "{patch}");
    assert!(patch.contains("+bfa_kernels_close_pairs:"), "kernel.s defines the kernel symbol:\n{patch}");

    // Nothing in the project changes until apply.
    assert_eq!(tree(&p.dir), before, "verification must not touch the project");

    p.expect(&["apply", "--attempt", &attempt], "applied");
    assert_eq!(p.python(&["workload.py"]), expected, "installed port changed the workload's output");
    let status = p.python(&["-c", "import kernels, bfa_native, json; print(json.dumps(bfa_native.status()))"]);
    let status: J = serde_json::from_str(status.trim()).unwrap();
    assert_eq!(status["kernels.close_pairs"]["state"], "native", "{status}");
    let manifest: J = serde_json::from_str(&std::fs::read_to_string(p.dir.join("bfa_native/kernels.json")).unwrap()).unwrap();
    let k = &manifest["kernels"][0];
    assert_eq!((k["source"].as_str(), k["origin"].as_str()), (Some("kernel.s"), Some("kernel.c")), "{k}");
    assert_eq!(k["target"]["arch"], std::env::consts::ARCH, "{k}");
    assert!(k["provenance"].as_str().unwrap().starts_with("compiled from kernel.c"), "{k}");
    // A CPU without a required extension keeps the original Python.
    let check = format!(
        "import bfa_native, json; t = json.loads({:?}); print(json.dumps([bfa_native._missing(t), bfa_native._missing(dict(t, features=t['features'] + ['bfa_no_such_isa'])), bfa_native._missing(dict(t, arch='riscv64'))]))",
        k["target"].to_string()
    );
    let missing: J = serde_json::from_str(p.python(&["-c", &check]).trim()).unwrap();
    assert_eq!(missing[0], json!([]), "this machine runs the kernel it verified: {missing}");
    assert_eq!(missing[1], json!(["bfa_no_such_isa"]), "{missing}");
    assert!(missing[2][0].as_str().unwrap().starts_with("riscv64/"), "{missing}");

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
    assert!(text(&diff).contains("_out_seen"), "{}", text(&diff));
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

#[test]
fn out_of_bounds_kernel_is_rejected_and_cannot_be_applied() {
    if !prerequisites() {
        return;
    }
    let _serial = timing();
    let p = Project::new("python-kernels", "oob");
    p.expect(&["scan"], "measured");
    let prep = p.expect(&["prepare", "--port", "--focus", "kernels.close_pairs"], "needs-edit");
    let ws = PathBuf::from(prep["data"]["workspace"].as_str().unwrap());
    let kdir = ws.join("bfa_native/kernels/bfa_kernels_close_pairs");
    assert!(std::fs::read_to_string(kdir.join("kernel.s")).unwrap().contains("bfa_kernels_close_pairs:"), "the kernel is assembly");
    let kernel = kdir.join("kernel.c");
    assert!(std::fs::read_to_string(&kernel).unwrap().contains("bfa_kernels_close_pairs(const double* xs, size_t xs_len"));
    std::fs::write(
        &kernel,
        r#"#include "bfa_kernel.h"
#include <math.h>

int32_t bfa_kernels_close_pairs(const double* xs, size_t xs_len, double eps, int64_t* out) {
    int64_t n = 0;
    for (size_t i = 0; i < xs_len; i++)
        for (size_t j = i + 1; j <= xs_len; j++)   /* reads one past the end */
            if (fabs(xs[i] - xs[j]) < eps) n++;
    *out = n;
    return BFA_OK;
}
"#,
    )
    .unwrap();

    let diff = p.expect(&["diff"], "ready");
    assert_eq!(diff["data"]["draftChanged"], true);

    // kernel.s still holds the old instructions: the port no longer says
    // what it ships, and verification refuses it.
    let (_, v, err) = p.bfa(&["verify"]);
    assert_eq!(v["outcome"], "rejected", "{}\n{err}", text(&v));
    assert!(v.to_string().contains("build.py --regen"), "{v}");

    // Recompiled to assembly, the out-of-bounds read is caught by the guard pages.
    let out = Command::new("python3").args(["bfa_native/build.py", "--regen", "--quiet"]).current_dir(&ws).output().unwrap();
    assert!(out.status.success(), "{}", String::from_utf8_lossy(&out.stderr));
    assert!(std::fs::read_to_string(kdir.join("kernel.s")).unwrap().contains("regenerated from kernel.c"));
    let (_, v, err) = p.bfa(&["verify"]);
    assert_eq!(v["outcome"], "rejected", "{}\n{err}", text(&v));
    assert!(v["summary"].as_str().unwrap().contains("Guard-page"), "{}", v["summary"]);

    let (ok, v, _) = p.bfa(&["apply"]);
    assert!(!ok, "a rejected attempt must not be applied: {v}");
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
