//! Helpers shared by the end-to-end tests: a private copy of an example
//! with its own BFA_HOME, and the `bfa` binary run on it. Each language pack
//! has its own test file (`lang_<name>.rs`) using these.
#![allow(dead_code)]

use serde_json::Value as J;
use std::collections::BTreeMap;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::{Mutex, MutexGuard};

/// Tests that time workloads run one at a time: timing next to another
/// test's lab search is noisy enough to make a real gain inconclusive.
pub static TIMING: Mutex<()> = Mutex::new(());

pub fn timing() -> MutexGuard<'static, ()> {
    TIMING.lock().unwrap_or_else(|e| e.into_inner())
}

pub fn have(cmd: &str, arg: &str) -> bool {
    Command::new(cmd).arg(arg).output().map(|o| o.status.success()).unwrap_or(false)
}

pub fn prerequisites() -> bool {
    let ok = have("python3", "--version") && (have("clang", "--version") || have("cc", "--version"));
    if !ok {
        eprintln!("skipping: python3 and an assembler driver (clang or cc) are required");
    }
    ok
}

pub fn repo() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("../..").canonicalize().unwrap()
}

pub fn copy_dir(src: &Path, dst: &Path) {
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
pub fn tree(dir: &Path) -> BTreeMap<String, Vec<u8>> {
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

pub struct Project {
    pub root: PathBuf,
    pub dir: PathBuf,
    pub home: PathBuf,
}

impl Project {
    pub fn new(example: &str, tag: &str) -> Project {
        let root = std::env::temp_dir().join(format!("bfa-e2e-{tag}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&root);
        let dir = root.join("project");
        copy_dir(&repo().join("examples").join(example), &dir);
        // Named like the default home (~/.bfa): every checkout BFA runs lies
        // below a `.bfa` directory, which must not hide the project's files.
        let home = root.join(".bfa");
        std::fs::create_dir_all(&home).unwrap();
        Project { root, dir, home }
    }

    pub fn command(&self) -> Command {
        let mut c = Command::new(env!("CARGO_BIN_EXE_bfa"));
        c.arg("-C").arg(&self.dir).env("BFA_HOME", &self.home).env("PYTHONDONTWRITEBYTECODE", "1");
        c
    }

    /// Run `bfa --json ARGS`; returns (exit ok, parsed result, stderr).
    pub fn bfa(&self, args: &[&str]) -> (bool, J, String) {
        let out = self.command().arg("--json").args(args).output().unwrap();
        let stdout = String::from_utf8_lossy(&out.stdout).to_string();
        let stderr = String::from_utf8_lossy(&out.stderr).to_string();
        let v: J = serde_json::from_str(&stdout).unwrap_or_else(|e| panic!("bfa {args:?}: not JSON ({e}):\n{stdout}\n{stderr}"));
        (out.status.success(), v, stderr)
    }

    /// Run and require `outcome`.
    pub fn expect(&self, args: &[&str], outcome: &str) -> J {
        let (ok, v, err) = self.bfa(args);
        assert!(ok && v["outcome"] == outcome, "bfa {args:?}: expected {outcome}, got {}: {}\n{}\n{err}", v["outcome"], v["summary"], text(&v));
        v
    }

    pub fn python(&self, args: &[&str]) -> String {
        self.run("python3", args)
    }

    /// Run a program in the project; returns its stdout (it must succeed).
    pub fn run(&self, cmd: &str, args: &[&str]) -> String {
        let out = Command::new(cmd).args(args).current_dir(&self.dir).env("PYTHONDONTWRITEBYTECODE", "1").output().unwrap();
        assert!(out.status.success(), "{cmd} {args:?}: {}", String::from_utf8_lossy(&out.stderr));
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

pub fn text(v: &J) -> String {
    v["data"]["text"].as_str().unwrap_or("").to_string()
}

pub fn attempt_ids(v: &J) -> Vec<(String, String)> {
    v["data"]["attempts"]
        .as_array()
        .map(|a| a.iter().map(|x| (x["id"].as_str().unwrap().to_string(), x["decision"].as_str().unwrap().to_string())).collect())
        .unwrap_or_default()
}

/// On AArch64 the optimizer of a compiled language (LLVM for Rust, C2 for
/// Java) vectorizes the examples' counting loop much as the native kernel
/// does, so the lab can honestly find nothing faster; bfa must then install
/// nothing. True when `go` is that outcome on such a CPU (the caller checks
/// the project is untouched), false when the test should go on as usual.
pub fn compiler_already_as_fast(go: &J) -> bool {
    let t = text(go);
    let same = cfg!(target_arch = "aarch64")
        && go["outcome"] == "needs-input"
        && go.get("attempt").is_none_or(J::is_null)
        && t.contains("no correct candidate was measurably faster than the original");
    if same {
        eprintln!("on this CPU the compiler's own code is as fast as the native kernel; nothing was installed:\n{t}");
    }
    same
}
