//! Language adapter client (BFA adapter protocol v1: line-delimited JSON-RPC
//! 2.0 over the adapter's stdin/stdout).
//!
//! Adapters run candidate code in their own process, so a crashing or hanging
//! candidate is contained: the call times out or reports a crash, the engine
//! records a failed gate, and the adapter is restarted.

use anyhow::{anyhow, Context, Result};
use serde_json::{json, Value as J};
use std::fmt;
use std::io::{BufRead, BufReader, Write};
use std::path::{Path, PathBuf};
use std::process::{Child, ChildStdin, Command, Stdio};
use std::sync::mpsc::{channel, Receiver, RecvTimeoutError};
use std::time::Duration;

pub const PROTOCOL_VERSION: u64 = 1;

/// Python adapter sources, embedded so the `bfa` binary is self-contained.
const PYTHON_ADAPTER: &[(&str, &str)] = &[
    ("bfa_adapter.py", include_str!("../../../adapters/python/bfa_adapter.py")),
    ("bfa_analysis.py", include_str!("../../../adapters/python/bfa_analysis.py")),
    ("bfa_asm.py", include_str!("../../../adapters/python/bfa_asm.py")),
    ("bfa_glue.py", include_str!("../../../adapters/python/bfa_glue.py")),
    ("bfa_lower.py", include_str!("../../../adapters/python/bfa_lower.py")),
    ("bfa_replay.py", include_str!("../../../adapters/python/bfa_replay.py")),
    ("bfa_runtime.py", include_str!("../../../adapters/python/bfa_runtime.py")),
    ("port/__init__.py", include_str!("../../../adapters/python/port/__init__.py")),
    ("port/build.py", include_str!("../../../adapters/python/port/build.py")),
];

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
    child: Option<Child>,
    stdin: Option<ChildStdin>,
    rx: Option<Receiver<String>>,
    next_id: u64,
    /// `initialize` result: capabilities, glue flags, runtime version.
    pub info: J,
    /// Increments every time the process is (re)started; corpora must be reloaded.
    pub generation: u64,
}

/// Resolve the adapter command for a configured adapter name.
pub fn adapter_command(name: &str, python: &str, state_dir: &Path) -> Result<Vec<String>> {
    match name {
        "python" => {
            let dir = state_dir.join("adapters").join("python");
            std::fs::create_dir_all(&dir)?;
            for (file, text) in PYTHON_ADAPTER {
                let p = dir.join(file);
                if let Some(parent) = p.parent() {
                    std::fs::create_dir_all(parent)?;
                }
                if std::fs::read_to_string(&p).ok().as_deref() != Some(*text) {
                    std::fs::write(&p, text).with_context(|| format!("writing {}", p.display()))?;
                }
            }
            Ok(vec![python.to_string(), dir.join("bfa_adapter.py").display().to_string()])
        }
        other => Ok(shell_words(other)),
    }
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
    pub fn start(cmd: Vec<String>, root: &Path, init: J) -> Result<Adapter> {
        let mut a = Adapter { cmd, root: root.to_path_buf(), init, child: None, stdin: None, rx: None, next_id: 0, info: J::Null, generation: 0 };
        a.spawn()?;
        Ok(a)
    }

    fn spawn(&mut self) -> Result<()> {
        self.kill();
        let (prog, args) = self.cmd.split_first().ok_or_else(|| anyhow!("empty adapter command"))?;
        let mut child = Command::new(prog)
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
        if self.child.is_none() {
            return Err(RpcError::Crashed("adapter is not running".into()));
        }
        self.next_id += 1;
        let id = self.next_id;
        let req = json!({"jsonrpc": "2.0", "id": id, "method": method, "params": params});
        let line = serde_json::to_string(&req).expect("request serializes") + "\n";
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
    use super::{shell_words, PYTHON_ADAPTER};

    #[test]
    fn every_adapter_module_is_embedded() {
        let dir = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../../adapters/python");
        for sub in ["", "port"] {
            for e in std::fs::read_dir(dir.join(sub)).unwrap().flatten() {
                let name = e.file_name().to_string_lossy().to_string();
                if name.ends_with(".py") {
                    let rel = if sub.is_empty() { name } else { format!("{sub}/{name}") };
                    assert!(PYTHON_ADAPTER.iter().any(|(n, _)| *n == rel), "{rel} is not embedded in the bfa binary");
                }
            }
        }
    }

    #[test]
    fn splits_like_a_shell() {
        assert_eq!(shell_words("a 'b c' \"d\\\"e\" f\\ g"), vec!["a", "b c", "d\"e", "f g"]);
        assert_eq!(shell_words("  "), Vec::<String>::new());
        assert_eq!(shell_words("x ''"), vec!["x", ""]);
    }
}
