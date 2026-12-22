//! Language adapter client (BFA adapter protocol v1: line-delimited JSON-RPC
//! 2.0 over the adapter's stdin/stdout).
//!
//! Adapters run candidate code in their own process, so a crashing or hanging
//! candidate is contained: the call times out or reports a crash, the engine
//! records a failed gate, and the adapter is restarted.

use anyhow::{anyhow, Context, Result};
use serde_json::{json, Value as J};
use std::collections::BTreeMap;
use std::fmt;
use std::io::{BufRead, BufReader, Write};
use std::path::{Path, PathBuf};
use std::process::{Child, ChildStdin, Command, Stdio};
use std::sync::mpsc::{channel, Receiver, RecvTimeoutError};
use std::time::Duration;

pub const PROTOCOL_VERSION: u64 = 1;

/// A built-in language adapter: a directory `adapters/<name>/` with a
/// `language.json` describing it. Every one is a Python program that shares
/// `adapters/common/` (the assembly writer and the lowering) and runs the
/// project's own runtime for everything that executes user code.
#[derive(Debug, Clone, serde::Deserialize)]
pub struct Language {
    /// `[project] language` value (and the directory under `adapters/`).
    pub name: String,
    /// For people: "Python", "Ruby", ...
    pub display: String,
    /// Markdown code-fence tag for prompts.
    pub fence: String,
    /// Source file extensions.
    pub exts: Vec<String>,
    /// More extensions, of files whose functions can be edited but not ported.
    #[serde(default)]
    pub edit_exts: Vec<String>,
    /// The adapter program, relative to `adapters/<name>/`.
    pub script: String,
    /// The runtime's command and a flag printing its version (`bfa doctor`).
    pub runtime: Vec<String>,
    /// The command, run in the project root, that assembles the kernels of
    /// a port (`bfa_native/`); empty when the project's own build does.
    #[serde(default)]
    pub port_build: Vec<String>,
    /// `bfa init`: files that look like a workload, and the command that
    /// runs one (`{}` is the file).
    #[serde(default)]
    pub workloads: Vec<String>,
    #[serde(default)]
    pub run: Vec<String>,
    /// `bfa init`: the usual test command, when the project has tests.
    #[serde(default)]
    pub tests: Vec<String>,
    /// `bfa init`: files whose presence says the project is in this language.
    #[serde(default)]
    pub markers: Vec<String>,
    /// `bfa languages`: what the adapter does, one line per topic.
    #[serde(default)]
    pub about: Vec<String>,
    /// What peak memory may always grow by, for runtimes that choose the size
    /// of their heap themselves.
    #[serde(default)]
    pub memory_slack_kb: Option<u64>,
    /// Comment prefix for generated lines in source files (`#`, `//`, `--`).
    #[serde(default = "hash_comment")]
    pub comment: String,
}

fn hash_comment() -> String {
    "#".into()
}

include!(concat!(env!("OUT_DIR"), "/adapter_files.rs"));

/// The adapter sources BFA runs: the copy built into the binary, or, with
/// `BFA_ADAPTERS_DIR` set, the files of that directory (for working on a
/// language pack without rebuilding `bfa`; the same files are skipped as
/// when embedding).
pub fn adapter_files() -> &'static [(String, Vec<u8>)] {
    static FILES: std::sync::OnceLock<Vec<(String, Vec<u8>)>> = std::sync::OnceLock::new();
    FILES.get_or_init(|| match std::env::var_os("BFA_ADAPTERS_DIR") {
        Some(dir) => {
            fn walk(root: &Path, dir: &Path, out: &mut Vec<(String, Vec<u8>)>) {
                let mut entries: Vec<_> = std::fs::read_dir(dir).into_iter().flatten().flatten().collect();
                entries.sort_by_key(|e| e.file_name());
                for e in entries {
                    let name = e.file_name().to_string_lossy().to_string();
                    if name.starts_with('.') || ["__pycache__", "node_modules", "target"].contains(&name.as_str()) {
                        continue;
                    }
                    let p = e.path();
                    if p.is_dir() {
                        if name != "tests" {
                            walk(root, &p, out);
                        }
                    } else if !name.ends_with(".pyc") {
                        if let Ok(bytes) = std::fs::read(&p) {
                            out.push((p.strip_prefix(root).unwrap_or(&p).to_string_lossy().replace('\\', "/"), bytes));
                        }
                    }
                }
            }
            let root = PathBuf::from(dir);
            let mut out = vec![];
            walk(&root, &root, &mut out);
            out
        }
        None => ADAPTER_FILES.iter().map(|(f, b)| (f.to_string(), b.to_vec())).collect(),
    })
}

/// Every built-in language, Python first.
pub fn languages() -> &'static [Language] {
    static LANGS: std::sync::OnceLock<Vec<Language>> = std::sync::OnceLock::new();
    LANGS.get_or_init(|| {
        let mut v: Vec<Language> = adapter_files()
            .iter()
            .filter(|(f, _)| f.ends_with("/language.json") && f.matches('/').count() == 1)
            .map(|(f, text)| serde_json::from_slice(text).unwrap_or_else(|e| panic!("adapters/{f}: {e}")))
            .collect();
        v.sort_by_key(|l| (l.name != "python", l.name.clone()));
        v
    })
}

pub fn language(name: &str) -> Option<&'static Language> {
    languages().iter().find(|l| l.name == name)
}

/// How people call the configured language: its display name for a built-in
/// adapter, else "source".
pub fn display_name(name: &str) -> &'static str {
    language(name).map_or("source", |l| l.display.as_str())
}

/// The code-fence tag for the configured language (empty if unknown).
pub fn fence(name: &str) -> &'static str {
    language(name).map_or("", |l| l.fence.as_str())
}

impl Language {
    pub fn reads(&self, path: &str) -> bool {
        path.rsplit_once('.').is_some_and(|(_, ext)| self.exts.iter().chain(&self.edit_exts).any(|x| x == ext))
    }
}

/// The language whose source files have this extension: the project's own, if it is one of them.
pub fn language_for_file(path: &str, project: &str) -> Option<&'static Language> {
    language(project).filter(|l| l.reads(path)).or_else(|| languages().iter().find(|l| l.reads(path)))
}

/// The command that assembles a port's kernels, with `python3` meaning the
/// configured interpreter; empty when the project's own build does it.
pub fn port_build(language_name: &str, python: &str) -> Vec<String> {
    let l = language(language_name).or_else(|| language("python")).expect("python is built in");
    l.port_build.iter().map(|a| if a == "python3" { python.to_string() } else { a.clone() }).collect()
}

#[derive(Debug)]
pub enum RpcError {
    /// The adapter did not answer in time (it has been killed).
    Timeout(Duration),
    /// The adapter process died (e.g. a candidate segfaulted).
    Crashed(String),
    /// The adapter answered with a JSON-RPC error.
    Remote(String),
}

impl fmt::Display for RpcError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            RpcError::Timeout(d) => write!(f, "adapter timed out after {:.1}s", d.as_secs_f64()),
            RpcError::Crashed(s) => write!(f, "adapter crashed: {s}"),
            RpcError::Remote(s) => write!(f, "{s}"),
        }
    }
}

impl std::error::Error for RpcError {}

pub struct Adapter {
    cmd: Vec<String>,
    root: PathBuf,
    init: J,
    kernels: bool,
    env: BTreeMap<String, String>,
    child: Option<Child>,
    stdin: Option<ChildStdin>,
    rx: Option<Receiver<String>>,
    next_id: u64,
    /// `initialize` result: capabilities, glue flags, runtime version.
    pub info: J,
    /// Increments every time the process is (re)started; corpora must be reloaded.
    pub generation: u64,
}

/// Resolve the adapter command for a configured adapter name: a built-in
/// language, or a command line speaking the protocol.
pub fn adapter_command(name: &str, python: &str, state_dir: &Path) -> Result<Vec<String>> {
    let Some(lang) = language(name) else {
        return Ok(shell_words(name));
    };
    let dir = state_dir.join("adapters");
    let own = format!("{}/", lang.name);
    for (file, bytes) in adapter_files().iter().filter(|(f, _)| f.starts_with("common/") || f.starts_with(&own)) {
        let p = dir.join(file);
        if let Some(parent) = p.parent() {
            std::fs::create_dir_all(parent)?;
        }
        if std::fs::read(&p).ok().as_deref() != Some(bytes.as_slice()) {
            std::fs::write(&p, bytes).with_context(|| format!("writing {}", p.display()))?;
        }
    }
    Ok(vec![python.to_string(), dir.join(&lang.name).join(&lang.script).display().to_string()])
}

/// Minimal shell-like splitting (quotes and backslash escapes).
pub fn shell_words(s: &str) -> Vec<String> {
    let mut out = vec![];
    let mut cur = String::new();
    let mut quote: Option<char> = None;
    let mut any = false;
    let mut chars = s.chars();
    while let Some(c) = chars.next() {
        match (quote, c) {
            (Some(q), c) if c == q => quote = None,
            (Some(_), '\\') => {
                if let Some(n) = chars.next() {
                    cur.push(n)
                }
            }
            (Some(_), c) => cur.push(c),
            (None, '\'' | '"') => {
                quote = Some(c);
                any = true;
            }
            (None, '\\') => {
                if let Some(n) = chars.next() {
                    cur.push(n);
                    any = true;
                }
            }
            (None, c) if c.is_whitespace() => {
                if any || !cur.is_empty() {
                    out.push(std::mem::take(&mut cur));
                    any = false;
                }
            }
            (None, c) => cur.push(c),
        }
    }
    if any || !cur.is_empty() {
        out.push(cur);
    }
    out
}

impl Adapter {
    /// `kernels`: whether functions the project at `root` has kernels for run
    /// them; false: they run their own code, the reference for everything else.
    /// `env`: the workloads' environment, which can decide what the project's
    /// code is (`PYTHONPATH`) and does.
    pub fn start(cmd: Vec<String>, root: &Path, init: J, kernels: bool, env: BTreeMap<String, String>) -> Result<Adapter> {
        let mut a = Adapter { cmd, root: root.to_path_buf(), init, kernels, env, child: None, stdin: None, rx: None, next_id: 0, info: J::Null, generation: 0 };
        a.spawn()?;
        Ok(a)
    }

    /// Continue in the environment of one workload, to run it.
    pub fn use_env(&mut self, env: &BTreeMap<String, String>) -> Result<()> {
        if &self.env != env {
            self.env = env.clone();
            self.spawn()?;
        }
        Ok(())
    }

    fn spawn(&mut self) -> Result<()> {
        self.kill();
        let (prog, args) = self.cmd.split_first().ok_or_else(|| anyhow!("empty adapter command"))?;
        let mut cmd = Command::new(prog);
        cmd.envs(&self.env);
        if self.kernels {
            cmd.env_remove("BFA_DISABLE");
        } else {
            cmd.env("BFA_DISABLE", "1");
        }
        let mut child = cmd
            .args(args)
            .current_dir(&self.root)
            .env("PYTHONHASHSEED", "0")
            .env("PYTHONDONTWRITEBYTECODE", "1")
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::inherit())
            .spawn()
            .with_context(|| format!("starting adapter `{}`", self.cmd.join(" ")))?;
        let stdout = child.stdout.take().unwrap();
        let (tx, rx) = channel();
        std::thread::spawn(move || {
            for line in BufReader::new(stdout).lines() {
                match line {
                    Ok(l) => {
                        if tx.send(l).is_err() {
                            break;
                        }
                    }
                    Err(_) => break,
                }
            }
        });
        self.stdin = child.stdin.take();
        self.child = Some(child);
        self.rx = Some(rx);
        self.generation += 1;
        let info = self.call("initialize", self.init.clone(), Duration::from_secs(60)).map_err(|e| anyhow!("adapter initialize failed: {e}"))?;
        let proto = info.get("protocol").and_then(J::as_u64).unwrap_or(0);
        if proto != PROTOCOL_VERSION {
            return Err(anyhow!("adapter speaks protocol {proto}, engine expects {PROTOCOL_VERSION}"));
        }
        self.info = info;
        Ok(())
    }

    pub fn restart(&mut self) -> Result<()> {
        self.spawn()
    }

    fn kill(&mut self) {
        self.stdin = None;
        if let Some(mut c) = self.child.take() {
            let _ = c.kill();
            let _ = c.wait();
        }
        self.rx = None;
    }

    pub fn alive(&self) -> bool {
        self.child.is_some()
    }

    pub fn has(&self, capability: &str) -> bool {
        self.info["capabilities"].as_array().is_some_and(|a| a.iter().any(|c| c.as_str() == Some(capability)))
    }

    pub fn call(&mut self, method: &str, params: J, timeout: Duration) -> Result<J, RpcError> {
        self.call_with(method, &params, timeout)
    }

    /// `call` with borrowed parameters of any serializable type. Nothing is
    /// copied into an intermediate JSON value on the way out (`json!` copies
    /// what it is given, and a replay corpus of large arrays is big).
    pub fn call_with<P: serde::Serialize>(&mut self, method: &str, params: &P, timeout: Duration) -> Result<J, RpcError> {
        #[derive(serde::Serialize)]
        struct Request<'a, P> {
            jsonrpc: &'static str,
            id: u64,
            method: &'a str,
            params: &'a P,
        }
        if self.child.is_none() {
            return Err(RpcError::Crashed("adapter is not running".into()));
        }
        self.next_id += 1;
        let id = self.next_id;
        let line = serde_json::to_string(&Request { jsonrpc: "2.0", id, method, params }).expect("request serializes") + "\n";
        let write_ok = self.stdin.as_mut().is_some_and(|s| s.write_all(line.as_bytes()).and_then(|_| s.flush()).is_ok());
        if !write_ok {
            let status = self.reap();
            return Err(RpcError::Crashed(status));
        }
        let deadline = std::time::Instant::now() + timeout;
        loop {
            let left = deadline.saturating_duration_since(std::time::Instant::now());
            let rx = self.rx.as_ref().unwrap();
            match rx.recv_timeout(left) {
                Ok(l) => {
                    let resp: J = match serde_json::from_str(&l) {
                        Ok(v) => v,
                        Err(_) => continue, // stray output; the protocol fd should prevent this
                    };
                    if resp.get("id").and_then(J::as_u64) != Some(id) {
                        continue;
                    }
                    if let Some(err) = resp.get("error") {
                        let msg = err["message"].as_str().unwrap_or("adapter error").to_string();
                        return Err(RpcError::Remote(msg));
                    }
                    return Ok(resp.get("result").cloned().unwrap_or(J::Null));
                }
                Err(RecvTimeoutError::Timeout) => {
                    self.kill();
                    return Err(RpcError::Timeout(timeout));
                }
                Err(RecvTimeoutError::Disconnected) => {
                    let status = self.reap();
                    return Err(RpcError::Crashed(status));
                }
            }
        }
    }

    fn reap(&mut self) -> String {
        self.stdin = None;
        let status = match self.child.take() {
            Some(mut c) => {
                let _ = c.kill();
                match c.wait() {
                    Ok(s) => describe_status(&s),
                    Err(e) => e.to_string(),
                }
            }
            None => "not running".into(),
        };
        self.rx = None;
        status
    }

    pub fn shutdown(&mut self) {
        if self.child.is_some() {
            let _ = self.call("shutdown", json!({}), Duration::from_secs(5));
        }
        self.kill();
    }
}

impl Drop for Adapter {
    fn drop(&mut self) {
        self.shutdown();
    }
}

pub fn describe_status(s: &std::process::ExitStatus) -> String {
    #[cfg(unix)]
    {
        use std::os::unix::process::ExitStatusExt;
        if let Some(sig) = s.signal() {
            return format!("killed by signal {sig} ({})", signal_name(sig));
        }
    }
    match s.code() {
        Some(c) => format!("exit status {c}"),
        None => "terminated".into(),
    }
}

pub fn signal_name(sig: i32) -> &'static str {
    match sig {
        4 => "SIGILL: illegal instruction (CPU feature not available?)",
        6 => "SIGABRT",
        7 => "SIGBUS",
        8 => "SIGFPE: arithmetic exception",
        9 => "SIGKILL",
        11 => "SIGSEGV: invalid memory access",
        15 => "SIGTERM",
        _ => "signal",
    }
}

#[cfg(test)]
mod tests {
    use super::{languages, shell_words, ADAPTER_FILES};

    /// Every file an adapter needs at run time is in the binary.
    #[test]
    fn every_adapter_file_is_embedded() {
        let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../../adapters");
        fn walk(root: &std::path::Path, dir: &std::path::Path, out: &mut Vec<String>) {
            for e in std::fs::read_dir(dir).unwrap().flatten() {
                let p = e.path();
                let name = e.file_name().to_string_lossy().to_string();
                if name.starts_with('.') || name == "__pycache__" || name == "node_modules" || name == "target" {
                    continue;
                }
                if p.is_dir() {
                    if name != "tests" {
                        walk(root, &p, out);
                    }
                } else if !name.ends_with(".pyc") {
                    out.push(p.strip_prefix(root).unwrap().to_string_lossy().replace('\\', "/"));
                }
            }
        }
        let mut files = vec![];
        walk(&root, &root, &mut files);
        for f in &files {
            assert!(ADAPTER_FILES.iter().any(|(n, _)| n == f), "adapters/{f} is not embedded in the bfa binary");
        }
        assert_eq!(languages()[0].name, "python");
        for l in languages() {
            let script = format!("{}/{}", l.name, l.script);
            assert!(files.contains(&script), "{} has no adapter at adapters/{script}", l.name);
            assert!(!l.exts.is_empty() && !l.runtime.is_empty(), "{}: exts and runtime are required", l.name);
        }
    }

    #[test]
    fn splits_like_a_shell() {
        assert_eq!(shell_words("a 'b c' \"d\\\"e\" f\\ g"), vec!["a", "b c", "d\"e", "f g"]);
        assert_eq!(shell_words("  "), Vec::<String>::new());
        assert_eq!(shell_words("x ''"), vec!["x", ""]);
    }
}
