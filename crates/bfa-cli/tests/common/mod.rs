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

/// A test whose tools are missing here is skipped. With BFA_REQUIRE_TOOLS set,
/// as in CI, where nothing would tell a skipped test from a passed one, it fails.
pub fn skip(why: &str) {
    assert!(std::env::var("BFA_REQUIRE_TOOLS").unwrap_or_default().is_empty(), "{why}");
    eprintln!("skipping: {why}");
}

pub fn prerequisites() -> bool {
    let ok = have("python3", "--version") && (have("clang", "--version") || have("cc", "--version"));
    if !ok {
        skip("python3 and an assembler driver (clang or cc) are required");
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
        let p = Project::empty(tag);
        copy_dir(&repo().join("examples").join(example), &p.dir);
        p
    }

    /// A project without files: the test writes them.
    pub fn empty(tag: &str) -> Project {
        let root = std::env::temp_dir().join(format!("bfa-e2e-{tag}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&root);
        let dir = root.join("project");
        std::fs::create_dir_all(&dir).unwrap();
        // Named like the default home (~/.bfa): every checkout BFA runs lies
        // below a `.bfa` directory, which must not hide the project's files.
        let home = root.join(".bfa");
        std::fs::create_dir_all(&home).unwrap();
        Project { root, dir, home }
    }

    pub fn write(&self, file: &str, text: &str) {
        let path = self.dir.join(file);
        std::fs::create_dir_all(path.parent().unwrap()).unwrap();
        std::fs::write(path, text).unwrap();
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
        self.run_env(cmd, args, &[])
    }

    pub fn run_env(&self, cmd: &str, args: &[&str], env: &[(&str, &str)]) -> String {
        let mut c = Command::new(cmd);
        c.args(args).current_dir(&self.dir).env("PYTHONDONTWRITEBYTECODE", "1").envs(env.iter().copied());
        let out = c.output().unwrap();
        assert!(out.status.success(), "{cmd} {args:?}: {}", String::from_utf8_lossy(&out.stderr));
        String::from_utf8_lossy(&out.stdout).to_string()
    }

    /// `run`, with the project's own code instead of its kernels if `own`.
    pub fn run_as(&self, own: bool, cmd: &str, args: &[&str]) -> String {
        self.run_env(cmd, args, if own { &[("BFA_DISABLE", "1")] } else { &[] })
    }

    /// Change `from`, the first after `start` in `file`, to `to`; returns the text as it was.
    pub fn edit(&self, file: &str, start: &str, from: &str, to: &str) -> String {
        let path = self.dir.join(file);
        let text = std::fs::read_to_string(&path).unwrap();
        let at = text.find(start).unwrap_or_else(|| panic!("no {start:?} in {file}"));
        let i = at + text[at..].find(from).unwrap_or_else(|| panic!("no {from:?} after {start:?} in {file}"));
        std::fs::write(&path, format!("{}{to}{}", &text[..i], &text[i + from.len()..])).unwrap();
        text
    }

    /// A kernel stands for one text of its function: edited after the port
    /// (as `edit` does), the function runs its own code, with nothing but the
    /// project's own build. `run(own)` builds and runs the workload, which
    /// printed `expected` before; `own`: with BFA_DISABLE=1.
    pub fn an_edited_function_runs_its_own_code(&self, edit: [&str; 4], expected: &str, run: impl Fn(bool) -> String) {
        let [file, start, from, to] = edit;
        // `make` may know a file only by its time stamp in whole seconds.
        let next_second = || std::thread::sleep(std::time::Duration::from_millis(1100));
        next_second();
        let text = self.edit(file, start, from, to);
        let own = run(true);
        assert_ne!(own, expected, "the edit of {file} does not show in the output");
        assert_eq!(run(false), own, "an edited function still runs its old kernel");
        next_second();
        std::fs::write(self.dir.join(file), text).unwrap();
        assert_eq!(run(false), expected, "with the edit undone");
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
