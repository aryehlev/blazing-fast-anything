//! Process helpers with timeouts.

use anyhow::{Context, Result};
use std::collections::BTreeMap;
use std::io::Read;
use std::path::Path;
use std::process::{Command, ExitStatus, Stdio};
use std::time::{Duration, Instant};

#[derive(Debug)]
pub struct RunOut {
    pub status: Option<ExitStatus>,
    pub stdout: String,
    pub stderr: String,
    pub timed_out: bool,
    pub elapsed: Duration,
}

impl RunOut {
    pub fn ok(&self) -> bool {
        !self.timed_out && self.status.is_some_and(|s| s.success())
    }

    pub fn describe(&self) -> String {
        if self.timed_out {
            return format!("timed out after {:.1}s", self.elapsed.as_secs_f64());
        }
        match &self.status {
            Some(s) => crate::adapter::describe_status(s),
            None => "did not run".into(),
        }
    }

    /// Last `n` lines of stderr (or stdout when stderr is empty).
    pub fn tail(&self, n: usize) -> String {
        let src = if self.stderr.trim().is_empty() { &self.stdout } else { &self.stderr };
        let lines: Vec<&str> = src.lines().collect();
        lines[lines.len().saturating_sub(n)..].join("\n")
    }
}

pub fn run(mut cmd: Command, timeout: Duration) -> Result<RunOut> {
    cmd.stdin(Stdio::null()).stdout(Stdio::piped()).stderr(Stdio::piped());
    let start = Instant::now();
    let mut child = cmd.spawn().with_context(|| format!("spawning {:?}", cmd.get_program()))?;
    let mut so = child.stdout.take().unwrap();
    let mut se = child.stderr.take().unwrap();
    let t1 = std::thread::spawn(move || {
        let mut s = Vec::new();
        let _ = so.read_to_end(&mut s);
        s
    });
    let t2 = std::thread::spawn(move || {
        let mut s = Vec::new();
        let _ = se.read_to_end(&mut s);
        s
    });
    let mut timed_out = false;
    let status = loop {
        if let Some(s) = child.try_wait()? {
            break Some(s);
        }
        if start.elapsed() > timeout {
            let _ = child.kill();
            timed_out = true;
            break child.wait().ok();
        }
        std::thread::sleep(Duration::from_millis(2));
    };
    let elapsed = start.elapsed();
    let stdout = String::from_utf8_lossy(&t1.join().unwrap_or_default()).into_owned();
    let stderr = String::from_utf8_lossy(&t2.join().unwrap_or_default()).into_owned();
    Ok(RunOut { status, stdout, stderr, timed_out, elapsed })
}

/// Run a shell command line in `cwd` with extra environment variables.
pub fn sh(cmdline: &str, cwd: &Path, env: &BTreeMap<String, String>, timeout: Duration) -> Result<RunOut> {
    let mut c = Command::new("sh");
    c.arg("-c").arg(cmdline).current_dir(cwd);
    for (k, v) in env {
        c.env(k, v);
    }
    run(c, timeout)
}

/// Run and return trimmed stdout if the command succeeds.
pub fn capture(prog: &str, args: &[&str]) -> Option<String> {
    let mut c = Command::new(prog);
    c.args(args);
    let out = run(c, Duration::from_secs(30)).ok()?;
    out.ok().then(|| out.stdout.trim().to_string())
}
