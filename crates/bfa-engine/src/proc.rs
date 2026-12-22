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
    /// Stdout as text, for reading; two outputs are the same only if their `bytes` are.
    pub stdout: String,
    pub bytes: Vec<u8>,
    pub stderr: String,
    pub timed_out: bool,
    pub elapsed: Duration,
    /// Peak resident set size of the process tree, in KiB (measured runs only).
    pub peak_kb: Option<u64>,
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
    let bytes = t1.join().unwrap_or_default();
    let stdout = String::from_utf8_lossy(&bytes).into_owned();
    let stderr = String::from_utf8_lossy(&t2.join().unwrap_or_default()).into_owned();
    Ok(RunOut { status, stdout, bytes, stderr, timed_out, elapsed, peak_kb: None })
}

fn vm_hwm(path: &str) -> Option<u64> {
    let s = std::fs::read_to_string(path).ok()?;
    let line = s.lines().find(|l| l.starts_with("VmHWM:"))?;
    line.split_whitespace().nth(1)?.parse().ok()
}

/// Run an argv in its own process group with a timeout, measuring wall time
/// and peak memory (`wait4`). On timeout the whole group is killed.
pub fn run_measured(argv: &[String], cwd: &Path, env: &BTreeMap<String, String>, stdin: Option<Vec<u8>>, timeout: Duration) -> Result<RunOut> {
    use std::io::Write;
    use std::os::unix::process::{CommandExt, ExitStatusExt};
    let (prog, args) = argv.split_first().context("empty command")?;
    let mut cmd = Command::new(prog);
    cmd.args(args).current_dir(cwd).envs(env).process_group(0);
    cmd.stdin(if stdin.is_some() { Stdio::piped() } else { Stdio::null() }).stdout(Stdio::piped()).stderr(Stdio::piped());
    let start = Instant::now();
    let mut child = cmd.spawn().with_context(|| format!("running {}", argv.join(" ")))?;
    let pid = child.id() as libc::pid_t;
    let feeder = match (stdin, child.stdin.take()) {
        (Some(data), Some(mut si)) => Some(std::thread::spawn(move || {
            let _ = si.write_all(&data);
        })),
        _ => None,
    };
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
    let mut hwm: Option<u64> = None;
    let status_path = format!("/proc/{pid}/status");
    let mut raw: libc::c_int = 0;
    // SAFETY: rusage is plain old data; wait4 fills it in.
    let mut ru: libc::rusage = unsafe { std::mem::zeroed() };
    loop {
        // SAFETY: pid is our own child; status and rusage are valid pointers.
        let r = unsafe { libc::wait4(pid, &mut raw, libc::WNOHANG, &mut ru) };
        if r == pid {
            break;
        }
        if r < 0 {
            let e = std::io::Error::last_os_error();
            if e.kind() == std::io::ErrorKind::Interrupted {
                continue;
            }
            anyhow::bail!("wait4: {e}");
        }
        // Peak RSS of the child's own address space. (`ru_maxrss` would
        // include the parent's high-water mark inherited across fork/exec.)
        if let Some(k) = vm_hwm(&status_path) {
            hwm = Some(hwm.map_or(k, |h: u64| h.max(k)));
        }
        if start.elapsed() > timeout {
            timed_out = true;
            // SAFETY: signalling our own process group.
            unsafe {
                libc::kill(-pid, libc::SIGKILL);
                libc::wait4(pid, &mut raw, 0, &mut ru);
            }
            break;
        }
        std::thread::sleep(Duration::from_micros(500));
    }
    let elapsed = start.elapsed();
    // Grandchildren may still hold the pipes; make sure the group is gone.
    // SAFETY: as above.
    unsafe {
        libc::kill(-pid, libc::SIGKILL);
    }
    if let Some(f) = feeder {
        let _ = f.join();
    }
    let bytes = t1.join().unwrap_or_default();
    let stdout = String::from_utf8_lossy(&bytes).into_owned();
    let stderr = String::from_utf8_lossy(&t2.join().unwrap_or_default()).into_owned();
    let maxrss = ru.ru_maxrss as u64;
    let peak_kb = if cfg!(target_os = "macos") { maxrss / 1024 } else { hwm.unwrap_or(maxrss) };
    Ok(RunOut { status: Some(ExitStatus::from_raw(raw)), stdout, bytes, stderr, timed_out, elapsed, peak_kb: Some(peak_kb) })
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
